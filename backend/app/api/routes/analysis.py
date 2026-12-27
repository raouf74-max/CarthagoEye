from __future__ import annotations

import json
import math
import tempfile
import threading
from enum import Enum
from pathlib import Path
from typing import Any, BinaryIO, Literal

import numpy as np
import rasterio
from fastapi import APIRouter, File, Form, HTTPException, Response, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.background import BackgroundTask

from app.core.geojson import validate_geojson_geometry
from app.processing.point_inspection import (
    PointInspectionError,
    inspect_analysis_geotiff,
)
from app.processing.raster_pipeline import (
    RasterAnalysisError,
    RasterAsset,
    analyze_polygon,
)
from app.services.copernicus_dem import (
    CopernicusDEMError,
    create_elevation_grid,
    fetch_dem_matrix,
    get_cached_grid,
    grid_response,
    read_elevation_at,
    render_terrain_tile,
)


router = APIRouter(prefix="/analysis", tags=["analysis"])
_ANALYSIS_SLOT = threading.BoundedSemaphore(value=1)
_MAX_INSPECTION_UPLOAD_BYTES = 64 * 1024 * 1024

#: Finite no-data sentinel for exported analysis GeoTIFFs. Strict and older
#: Golden Software Surfer GeoTIFF importers mishandle NaN nodata, so every
#: non-finite value is replaced with this explicit finite sentinel and the
#: rasterio profile declares ``nodata=-9999.0`` on an uncompressed,
#: standard float32 grid with a valid CRS and affine transform.
SURFER_SAFE_NODATA = -9999.0


def _sanitize_for_export(values: np.ndarray) -> np.ndarray:
    """Replace NaN/±Inf with the explicit finite export no-data sentinel."""
    return np.asarray(
        np.where(np.isfinite(values), values, SURFER_SAFE_NODATA),
        dtype=np.float32,
    )


class AnalysisFilter(str, Enum):
    ferrous_minerals_ratio = "ferrous_minerals_ratio"
    clay_minerals_ratio = "clay_minerals_ratio"
    savi = "savi"
    sar_vv_vh_ratio = "sar_vv_vh_ratio"
    brightness_temperature = "brightness_temperature"
    lband_hh_hv_ratio = "lband_hh_hv_ratio"
    subsurface_hv_anomaly = "subsurface_hv_anomaly"
    pband_structural_index = "pband_structural_index"
    first_vertical_derivative = "first_vertical_derivative"
    total_horizontal_gradient = "total_horizontal_gradient"
    tilt_derivative = "tilt_derivative"
    residual_high_pass = "residual_high_pass"


class RasterAssetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    href: str = Field(min_length=1, max_length=8192)
    band_index: int = Field(default=1, ge=1)
    scale: float = Field(allow_inf_nan=False, gt=0, le=1_000_000)
    offset: float = Field(allow_inf_nan=False, ge=-1_000_000, le=1_000_000)
    input_units: Literal[
        "reflectance", "linear_power", "decibel", "radiance_dn"
    ]
    nodata: float | None = Field(default=None, allow_inf_nan=False)
    noise_variance: float | None = Field(
        default=None, ge=0, allow_inf_nan=False
    )


class AnalysisRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    filter: AnalysisFilter
    geometry: dict[str, Any]
    assets: dict[str, RasterAssetRequest]
    resolution_m: float = Field(ge=0.5, le=1000, allow_inf_nan=False)
    savi_l: float = Field(default=0.5, ge=0, le=1, allow_inf_nan=False)
    lee_window_size: int = Field(default=5, ge=3, le=15)
    k1_constant: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    k2_constant: float | None = Field(default=None, gt=0, allow_inf_nan=False)

    @field_validator("geometry")
    @classmethod
    def validate_geometry(cls, geometry: dict[str, Any]) -> dict[str, Any]:
        return validate_geojson_geometry(geometry)

    @field_validator("assets")
    @classmethod
    def validate_asset_count(
        cls, assets: dict[str, RasterAssetRequest]
    ) -> dict[str, RasterAssetRequest]:
        if not 1 <= len(assets) <= 4:
            raise ValueError("Provide between one and four raster assets.")
        return assets

    @field_validator("lee_window_size")
    @classmethod
    def validate_lee_window(cls, value: int) -> int:
        if value % 2 == 0:
            raise ValueError("lee_window_size must be an odd integer.")
        return value

    @field_validator("savi_l")
    @classmethod
    def validate_savi_parameter(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("savi_l must be finite.")
        return value


class FullPackageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    filter: AnalysisFilter
    geometry: dict[str, Any]
    assets: dict[str, RasterAssetRequest]
    resolution_m: float = Field(ge=0.5, le=1000, allow_inf_nan=False)
    savi_l: float = Field(default=0.5, ge=0, le=1, allow_inf_nan=False)
    lee_window_size: int = Field(default=5, ge=3, le=15)
    k1_constant: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    k2_constant: float | None = Field(default=None, gt=0, allow_inf_nan=False)

    @field_validator("geometry")
    @classmethod
    def validate_geometry(cls, geometry: dict[str, Any]) -> dict[str, Any]:
        return validate_geojson_geometry(geometry)

    @field_validator("assets")
    @classmethod
    def validate_asset_count(
        cls, assets: dict[str, RasterAssetRequest]
    ) -> dict[str, RasterAssetRequest]:
        if not 1 <= len(assets) <= 4:
            raise ValueError("Provide between one and four raster assets.")
        return assets

    @field_validator("lee_window_size")
    @classmethod
    def validate_lee_window(cls, value: int) -> int:
        if value % 2 == 0:
            raise ValueError("lee_window_size must be an odd integer.")
        return value

    @field_validator("savi_l")
    @classmethod
    def validate_savi_parameter(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("savi_l must be finite.")
        return value


class ElevationGridRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    geometry: dict[str, Any]
    resolution_m: float = Field(default=30.0, ge=30, le=120, allow_inf_nan=False)

    @field_validator("geometry")
    @classmethod
    def validate_geometry(cls, geometry: dict[str, Any]) -> dict[str, Any]:
        return validate_geojson_geometry(geometry)


def _remove_output(file_handle: BinaryIO, path: str) -> None:
    file_handle.close()
    Path(path).unlink(missing_ok=True)


@router.post("/full-package")
def run_full_package_analysis(request: FullPackageRequest) -> Response:
    if not _ANALYSIS_SLOT.acquire(blocking=False):
        raise HTTPException(
            status_code=429,
            detail="A raster analysis is already running; retry after it completes.",
        )
    try:
        result = analyze_polygon(
            filter_name=request.filter.value,
            assets={
                name: RasterAsset(
                    href=asset.href,
                    band_index=asset.band_index,
                    scale=asset.scale,
                    offset=asset.offset,
                    input_units=asset.input_units,
                    nodata=asset.nodata,
                    noise_variance=asset.noise_variance,
                )
                for name, asset in request.assets.items()
            },
            geometry=request.geometry,
            resolution_m=request.resolution_m,
            savi_l=request.savi_l,
            lee_window_size=request.lee_window_size,
            k1_constant=request.k1_constant,
            k2_constant=request.k2_constant,
        )

        try:
            dem_elevations, dem_license, dem_item_ids = fetch_dem_matrix(
                request.geometry, result.crs, result.transform, result.values.shape[1], result.values.shape[0]
            )
        except CopernicusDEMError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

        temporary = tempfile.NamedTemporaryFile(
            prefix="carthagoeye-full-package-",
            suffix=".tif",
            delete=False,
        )
        package_path = temporary.name
        temporary.close()

        with rasterio.open(
            package_path,
            "w",
            driver="GTiff",
            height=result.values.shape[0],
            width=result.values.shape[1],
            count=2,
            dtype="float32",
            crs=result.crs,
            transform=result.transform,
            nodata=SURFER_SAFE_NODATA,
        ) as dst:
            dst.write(_sanitize_for_export(result.values), 1)
            dst.set_band_description(1, result.filter_name)
            dst.write(_sanitize_for_export(dem_elevations), 2)
            dst.set_band_description(2, "Copernicus DEM GLO-30 elevation")
            dst.update_tags(
                1,
                formula=result.formula,
                units=result.output_units,
                interpretation="Physical analysis index layer",
            )
            dst.update_tags(
                2,
                source="Copernicus DEM GLO-30",
                collection="cop-dem-glo-30",
                license=dem_license,
                stac_item_ids=",".join(dem_item_ids),
                interpretation="Real Copernicus DEM digital surface model matching analysis grid",
            )

        file_handle = open(package_path, "rb")
        headers = {
            "Cache-Control": "no-store",
            "Content-Disposition": f'attachment; filename="carthagoeye-full-package-{request.filter.value}.tif"',
            "X-Analysis-Statistics": json.dumps(
                result.statistics, separators=(",", ":"), allow_nan=False
            ),
            "X-Analysis-Formula": result.formula,
            "X-Analysis-Units": result.output_units,
            "X-Geo-Bounds": json.dumps(
                result.bounds_wgs84, separators=(",", ":"), allow_nan=False
            ),
            "X-Output-CRS": result.crs.to_string(),
            "X-Image-Width": str(result.values.shape[1]),
            "X-Image-Height": str(result.values.shape[0]),
            "X-DEM-Source": "Copernicus DEM GLO-30",
            "X-DEM-License": dem_license,
        }
        return StreamingResponse(
            file_handle,
            media_type="image/tiff",
            headers=headers,
            background=BackgroundTask(_remove_output, file_handle, package_path),
        )
    except RasterAnalysisError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except (ValueError, rasterio.errors.RasterioError) as exc:
        raise HTTPException(
            status_code=422,
            detail="The requested full package analysis could not be calculated from the supplied data.",
        ) from exc
    finally:
        _ANALYSIS_SLOT.release()

@router.post("/run")
def run_analysis(request: AnalysisRequest) -> Response:
    if not _ANALYSIS_SLOT.acquire(blocking=False):
        raise HTTPException(
            status_code=429,
            detail="A raster analysis is already running; retry after it completes.",
        )
    try:
        return _create_analysis_response(request)
    finally:
        _ANALYSIS_SLOT.release()


def _create_analysis_response(request: AnalysisRequest) -> Response:
    try:
        result = analyze_polygon(
            filter_name=request.filter.value,
            assets={
                name: RasterAsset(
                    href=asset.href,
                    band_index=asset.band_index,
                    scale=asset.scale,
                    offset=asset.offset,
                    input_units=asset.input_units,
                    nodata=asset.nodata,
                    noise_variance=asset.noise_variance,
                )
                for name, asset in request.assets.items()
            },
            geometry=request.geometry,
            resolution_m=request.resolution_m,
            savi_l=request.savi_l,
            lee_window_size=request.lee_window_size,
            k1_constant=request.k1_constant,
            k2_constant=request.k2_constant,
        )
    except RasterAnalysisError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except (ValueError, rasterio.errors.RasterioError) as exc:
        raise HTTPException(
            status_code=422,
            detail="The requested raster analysis could not be calculated from the supplied data.",
        ) from exc

    temporary = tempfile.NamedTemporaryFile(
        prefix="north-africa-analysis-",
        suffix=".tif",
        delete=False,
    )
    output_path = temporary.name
    temporary.close()
    try:
        with rasterio.open(
            output_path,
            "w",
            driver="GTiff",
            height=result.values.shape[0],
            width=result.values.shape[1],
            count=1,
            dtype="float32",
            crs=result.crs,
            transform=result.transform,
            nodata=SURFER_SAFE_NODATA,
        ) as destination:
            destination.write(_sanitize_for_export(result.values), 1)
            destination.set_band_description(1, result.filter_name)
            destination.update_tags(
                1,
                formula=result.formula,
                units=result.output_units,
                interpretation=(
                    "Statistical spectral/backscatter/thermal anomaly layer; "
                    "integrate with subsurface-penetrating L-band/P-band SAR "
                    "products (NISAR, ALOS-2, BIOMASS) and geophysical depth "
                    "grids for subsurface depth analysis."
                ),
            )
    except (OSError, rasterio.errors.RasterioError) as exc:
        Path(output_path).unlink(missing_ok=True)
        raise HTTPException(
            status_code=500, detail="Unable to create the analysis GeoTIFF."
        ) from exc

    file_handle = open(output_path, "rb")
    headers = {
        "Cache-Control": "no-store",
        "Content-Disposition": f'attachment; filename="analysis-{request.filter.value}.tif"',
        "X-Analysis-Statistics": json.dumps(
            result.statistics, separators=(",", ":"), allow_nan=False
        ),
        "X-Analysis-Formula": result.formula,
        "X-Analysis-Units": result.output_units,
        "X-Geo-Bounds": json.dumps(
            result.bounds_wgs84, separators=(",", ":"), allow_nan=False
        ),
        "X-Output-CRS": result.crs.to_string(),
        "X-Image-Width": str(result.values.shape[1]),
        "X-Image-Height": str(result.values.shape[0]),
    }
    return StreamingResponse(
        file_handle,
        media_type="image/tiff",
        headers=headers,
        background=BackgroundTask(_remove_output, file_handle, output_path),
    )


@router.post("/inspect-point")
def inspect_point(
    lon: float = Form(..., ge=-180, le=180),
    lat: float = Form(..., ge=-90, le=90),
    analysis_layer: UploadFile = File(...),
) -> dict[str, Any]:
    if not math.isfinite(lon) or not math.isfinite(lat):
        raise HTTPException(status_code=422, detail="Point coordinates must be finite.")
    if (
        analysis_layer.size is not None
        and analysis_layer.size > _MAX_INSPECTION_UPLOAD_BYTES
    ):
        analysis_layer.file.close()
        raise HTTPException(
            status_code=413,
            detail="The uploaded analysis GeoTIFF exceeds the 64 MiB limit.",
        )
    try:
        content = analysis_layer.file.read(_MAX_INSPECTION_UPLOAD_BYTES + 1)
    finally:
        analysis_layer.file.close()
    if len(content) > _MAX_INSPECTION_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail="The uploaded analysis GeoTIFF exceeds the 64 MiB limit.",
        )
    try:
        result = inspect_analysis_geotiff(content, lon, lat)
        elevation = read_elevation_at(lon, lat)
    except PointInspectionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except CopernicusDEMError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return {**result, **elevation}


@router.post("/elevation-grid")
def create_elevation_grid_endpoint(
    request: ElevationGridRequest,
) -> dict[str, Any]:
    try:
        grid = create_elevation_grid(request.geometry, request.resolution_m)
    except CopernicusDEMError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return grid_response(grid)


@router.get("/dem-grids/{grid_id}/tiles/{zoom}/{tile_x}/{tile_y}.png")
def get_dem_terrain_tile(
    grid_id: str,
    zoom: int,
    tile_x: int,
    tile_y: int,
) -> Response:
    try:
        png = render_terrain_tile(grid_id, zoom, tile_x, tile_y)
    except CopernicusDEMError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return Response(
        content=png,
        media_type="image/png",
        headers={"Cache-Control": "private, max-age=300"},
    )


@router.get("/dem-grids/{grid_id}/grid.tif")
def download_dem_grid(grid_id: str) -> FileResponse:
    grid = get_cached_grid(grid_id)
    if grid is None:
        raise HTTPException(
            status_code=404,
            detail="This DEM grid has expired; request a new elevation grid.",
        )
    return FileResponse(
        grid.path,
        media_type="image/tiff",
        filename="copernicus-dem-glo-30-study-area.tif",
        headers={"Cache-Control": "private, max-age=300"},
    )
