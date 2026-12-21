from __future__ import annotations

import math
import secrets
import struct
import threading
import time
import zlib
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

import numpy as np
import planetary_computer
import rasterio
import requests
from pystac import Item
from pystac_client import Client
from pystac_client.exceptions import APIError
from pystac_client.stac_api_io import StacApiIO
from rasterio.enums import Resampling
from rasterio.errors import RasterioError
from rasterio.transform import from_bounds
from rasterio.warp import reproject, transform, transform_bounds

from app.core.config import settings
from app.processing.raster_pipeline import (
    RasterAnalysisError,
    RasterAsset,
    _output_grid,
    _read_reprojected_band,
    _validated_vsi_href,
)

STAC_URL = "https://planetarycomputer.microsoft.com/api/stac/v1"
COLLECTION_ID = "cop-dem-glo-30"
DEM_SOURCE_NAME = "Copernicus DEM GLO-30"
MAX_DEM_PIXELS = 2_000_000
MAX_COLLECTION_ITEMS = 100
GRID_CACHE_TTL_SECONDS = 30 * 60
MAX_CACHED_GRIDS = 3
MAX_TILE_ZOOM = 18
TILE_SIZE = 256
WEB_MERCATOR_LIMIT = 20_037_508.342789244
_GRID_CACHE: OrderedDict[str, CachedDEMGrid] = OrderedDict()
_GRID_CACHE_LOCK = threading.RLock()
_GRID_BUILD_SLOT = threading.BoundedSemaphore(value=1)


class CopernicusDEMError(Exception):
    def __init__(self, message: str, status_code: int = 502) -> None:
        self.status_code = status_code
        super().__init__(message)


@dataclass(frozen=True)
class CachedDEMGrid:
    grid_id: str
    path: Path
    bounds_wgs84: tuple[float, float, float, float]
    width: int
    height: int
    resolution_m: float
    license: str
    vertical_reference: str
    elevation_unit: str
    expires_at: float


def _search_dem_items(
    geometry: dict[str, Any],
    limit: int,
) -> tuple[list[Item], str]:
    try:
        catalog = Client.open(
            STAC_URL,
            stac_io=StacApiIO(timeout=(5, 45), max_retries=2),
        )
        collection = catalog.get_collection(COLLECTION_ID)
        search = catalog.search(
            collections=[COLLECTION_ID],
            intersects=geometry,
            limit=min(limit, MAX_COLLECTION_ITEMS),
            max_items=min(limit, MAX_COLLECTION_ITEMS),
        )
        items = list(search.items())
        if limit >= MAX_COLLECTION_ITEMS and len(items) >= MAX_COLLECTION_ITEMS:
            raise CopernicusDEMError(
                "The DEM search reaches the 100-item limit; reduce the study area.",
                status_code=413,
            )
        if settings.pc_sdk_subscription_key:
            planetary_computer.settings.set_subscription_key(
                settings.pc_sdk_subscription_key
            )
        for item in items:
            planetary_computer.sign_inplace(item)
        return items, collection.license or "unspecified"
    except APIError as exc:
        status = getattr(exc, "status_code", None)
        detail = f"Copernicus DEM STAC request failed"
        if status:
            detail += f" (HTTP {status})"
        raise CopernicusDEMError(detail) from exc
    except requests.RequestException as exc:
        raise CopernicusDEMError(
            "Unable to reach the Microsoft Planetary Computer STAC service."
        ) from exc
    except (ValueError, KeyError) as exc:
        raise CopernicusDEMError(
            "The Copernicus DEM STAC response was incomplete or invalid."
        ) from exc


def _data_asset(item: Item) -> tuple[str, float | None]:
    asset = item.assets.get("data")
    if asset is None or not asset.href:
        raise CopernicusDEMError(
            f"Copernicus DEM item '{item.id}' has no readable data asset."
        )
    try:
        href, _ = _validated_vsi_href(asset.href)
    except RasterAnalysisError as exc:
        raise CopernicusDEMError(str(exc), exc.status_code) from exc

    band_metadata = asset.extra_fields.get("raster:bands")
    nodata: float | None = None
    if isinstance(band_metadata, list) and band_metadata:
        value = band_metadata[0].get("nodata")
        if isinstance(value, (int, float)) and math.isfinite(float(value)):
            nodata = float(value)
    return asset.href, nodata


def _remove_cached_grid(grid: CachedDEMGrid) -> None:
    grid.path.unlink(missing_ok=True)


def _prune_grid_cache(now: float) -> None:
    expired = [
        grid_id
        for grid_id, grid in _GRID_CACHE.items()
        if grid.expires_at <= now or not grid.path.is_file()
    ]
    for grid_id in expired:
        grid = _GRID_CACHE.pop(grid_id)
        _remove_cached_grid(grid)
    while len(_GRID_CACHE) > MAX_CACHED_GRIDS:
        _, grid = _GRID_CACHE.popitem(last=False)
        _remove_cached_grid(grid)


def get_cached_grid(grid_id: str) -> CachedDEMGrid | None:
    now = time.time()
    with _GRID_CACHE_LOCK:
        _prune_grid_cache(now)
        grid = _GRID_CACHE.get(grid_id)
        if grid is None:
            return None
        _GRID_CACHE.move_to_end(grid_id)
        return grid


def fetch_dem_matrix(
    geometry: dict[str, Any],
    target_crs: CRS,
    target_transform: Affine,
    width: int,
    height: int,
) -> tuple[np.ndarray, str, list[str]]:
    items, license_name = _search_dem_items(geometry, MAX_COLLECTION_ITEMS)
    if not items:
        raise CopernicusDEMError(
            "Copernicus DEM GLO-30 has no STAC items intersecting this area.",
            status_code=404,
        )

    elevations = np.full((height, width), np.nan, dtype=np.float32)
    source_item_ids: list[str] = []
    for item in items:
        href, nodata = _data_asset(item)
        asset = RasterAsset(
            href=href,
            band_index=1,
            scale=1.0,
            offset=0.0,
            input_units="reflectance",
            nodata=nodata,
        )
        try:
            tile = _read_reprojected_band(
                asset,
                geometry,
                target_crs,
                target_transform,
                width,
                height,
            )
        except RasterAnalysisError as exc:
            if exc.status_code == 422 and "does not overlap" in str(exc):
                continue
            raise CopernicusDEMError(str(exc), exc.status_code) from exc
        fill = ~np.isfinite(elevations) & np.isfinite(tile)
        elevations[fill] = tile[fill]
        source_item_ids.append(item.id)

    valid = np.isfinite(elevations)
    if not np.any(valid):
        raise CopernicusDEMError(
            "No valid Copernicus DEM elevation pixels overlap the requested area.",
            status_code=404,
        )

    return elevations, license_name, source_item_ids


def create_elevation_grid(
    geometry: dict[str, Any],
    resolution_m: float = 30.0,
) -> CachedDEMGrid:
    if resolution_m < 30 or resolution_m > 120:
        raise CopernicusDEMError(
            "DEM output resolution must be between 30 and 120 metres.",
            status_code=422,
        )
    if not _GRID_BUILD_SLOT.acquire(blocking=False):
        raise CopernicusDEMError(
            "A Copernicus DEM grid is already being prepared; retry shortly.",
            status_code=429,
        )

    output_path: Path | None = None
    try:
        try:
            (
                target_crs,
                target_transform,
                width,
                height,
                _,
                bounds_wgs84,
            ) = _output_grid(geometry, resolution_m)
        except RasterAnalysisError as exc:
            raise CopernicusDEMError(str(exc), exc.status_code) from exc

        if width * height > MAX_DEM_PIXELS:
            raise CopernicusDEMError(
                f"Requested elevation grid exceeds the {MAX_DEM_PIXELS:,}-pixel limit.",
                status_code=413,
            )

        elevations, license_name, source_item_ids = fetch_dem_matrix(
            geometry, target_crs, target_transform, width, height
        )

        temporary = NamedTemporaryFile(
            prefix="carthagoeye-copernicus-dem-",
            suffix=".tif",
            delete=False,
        )
        output_path = Path(temporary.name)
        temporary.close()
        with rasterio.open(
            output_path,
            "w",
            driver="GTiff",
            height=height,
            width=width,
            count=1,
            dtype="float32",
            crs=target_crs,
            transform=target_transform,
            nodata=np.nan,
            compress="deflate",
            predictor=3,
            tiled=True,
            blockxsize=256,
            blockysize=256,
            BIGTIFF="IF_SAFER",
        ) as destination:
            destination.write(elevations, 1)
            destination.set_band_description(1, "Copernicus DEM GLO-30 elevation")
            destination.update_tags(
                source=DEM_SOURCE_NAME,
                collection=COLLECTION_ID,
                product_type="digital surface model",
                source_stac_item_ids=",".join(source_item_ids),
                license=license_name,
                scientific_note=(
                    "DSM surface elevation; buildings and vegetation may contribute. "
                    "Integrate with subsurface-penetrating L-band/P-band SAR products "
                    "(NISAR, ALOS-2, BIOMASS, SAOCOM) or geophysical depth grids for "
                    "dynamic, band-driven subsurface depth analysis."
                ),
            )

        vertical_reference = "Not declared in the source COG metadata."
        elevation_unit = "metres"
        with rasterio.open(output_path) as dataset:
            dataset_tags = dataset.tags()
            band_tags = dataset.tags(1)
            vertical_reference = (
                dataset_tags.get("VERTICAL_DATUM")
                or dataset_tags.get("vertical_datum")
                or vertical_reference
            )
            elevation_unit = (
                dataset.units[0]
                if dataset.units and dataset.units[0]
                else band_tags.get("units", elevation_unit)
            )

        bounds_tuple = tuple(float(value) for value in bounds_wgs84)
        grid_id = secrets.token_urlsafe(24)
        cached = CachedDEMGrid(
            grid_id=grid_id,
            path=output_path,
            bounds_wgs84=bounds_tuple,
            width=width,
            height=height,
            resolution_m=resolution_m,
            license=license_name,
            vertical_reference=vertical_reference,
            elevation_unit=elevation_unit,
            expires_at=time.time() + GRID_CACHE_TTL_SECONDS,
        )
        with _GRID_CACHE_LOCK:
            _GRID_CACHE[grid_id] = cached
            _GRID_CACHE.move_to_end(grid_id)
            _prune_grid_cache(time.time())
        return cached
    except (RasterioError, OSError, ValueError) as exc:
        if output_path is not None:
            output_path.unlink(missing_ok=True)
        raise CopernicusDEMError(
            "Unable to create the requested Copernicus DEM GeoTIFF."
        ) from exc
    finally:
        _GRID_BUILD_SLOT.release()


def read_elevation_at(longitude: float, latitude: float) -> dict[str, Any]:
    point = {
        "type": "Point",
        "coordinates": [longitude, latitude],
    }
    items, license_name = _search_dem_items(point, 4)
    if not items:
        raise CopernicusDEMError(
            "Copernicus DEM GLO-30 has no elevation data at the clicked point.",
            status_code=404,
        )

    last_read_error: Exception | None = None
    for item in items:
        href, _ = _data_asset(item)
        try:
            vsi_href, is_s3 = _validated_vsi_href(href)
            with rasterio.Env(
                GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR",
                CPL_VSIL_CURL_ALLOWED_EXTENSIONS=".tif,.tiff",
                GDAL_HTTP_MAX_RETRY="2",
                GDAL_HTTP_RETRY_DELAY="1",
                GDAL_HTTP_TIMEOUT="30",
                GDAL_CACHEMAX=64_000_000,
                AWS_NO_SIGN_REQUEST="YES" if is_s3 else "NO",
            ):
                with rasterio.open(vsi_href) as source:
                    if source.crs is None:
                        raise CopernicusDEMError(
                            "The Copernicus DEM COG has no coordinate reference system."
                        )
                    x_values, y_values = transform(
                        "EPSG:4326",
                        source.crs,
                        [longitude],
                        [latitude],
                    )
                    x, y = float(x_values[0]), float(y_values[0])
                    sample = next(
                        source.sample([(x, y)], indexes=1, masked=True)
                    )
                    if bool(np.ma.getmaskarray(sample)[0]):
                        continue
                    value = float(sample[0])
                    if not math.isfinite(value):
                        continue
                    unit = (
                        source.units[0]
                        if source.units and source.units[0]
                        else "metres"
                    )
                    tags = source.tags()
                    vertical_reference = (
                        tags.get("VERTICAL_DATUM")
                        or tags.get("vertical_datum")
                        or "Not declared in the source COG metadata."
                    )
                    return {
                        "elevation_m": value,
                        "elevation_unit": unit,
                        "elevation_source": DEM_SOURCE_NAME,
                        "surface_model": "DSM",
                        "vertical_reference": vertical_reference,
                        "license": license_name,
                        "stac_item_id": item.id,
                        "scientific_note": (
                            "Copernicus DEM GLO-30 is a digital surface model; "
                            "buildings and vegetation may contribute. Subsurface "
                            "penetration analysis is supported by integrating "
                            "L-band/P-band SAR products (NISAR, ALOS-2, BIOMASS) "
                            "and geophysical depth grids."
                        ),
                    }
        except CopernicusDEMError:
            raise
        except (RasterioError, OSError, ValueError) as exc:
            last_read_error = exc
    if last_read_error is not None:
        raise CopernicusDEMError(
            "Unable to read the Copernicus DEM COG for the clicked point."
        ) from last_read_error
    raise CopernicusDEMError(
        "The clicked point does not contain a valid Copernicus DEM elevation.",
        status_code=404,
    )


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    chunk = chunk_type + data
    return (
        struct.pack(">I", len(data))
        + chunk
        + struct.pack(">I", zlib.crc32(chunk) & 0xFFFFFFFF)
    )


def _encode_rgba_png(pixels: np.ndarray) -> bytes:
    height, width, channels = pixels.shape
    if channels != 4:
        raise ValueError("PNG terrain tiles must contain RGBA pixels.")
    raw = b"".join(
        b"\x00" + pixels[row].tobytes()
        for row in range(height)
    )
    header = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", header)
        + _png_chunk(b"IDAT", zlib.compress(raw, level=6))
        + _png_chunk(b"IEND", b"")
    )


def render_terrain_tile(
    grid_id: str,
    zoom: int,
    tile_x: int,
    tile_y: int,
) -> bytes:
    if not 0 <= zoom <= MAX_TILE_ZOOM:
        raise CopernicusDEMError(
            f"Terrain tile zoom must be between 0 and {MAX_TILE_ZOOM}.",
            status_code=404,
        )
    tile_count = 1 << zoom
    if not 0 <= tile_x < tile_count or not 0 <= tile_y < tile_count:
        raise CopernicusDEMError("The requested terrain tile is outside the tile matrix.", 404)
    grid = get_cached_grid(grid_id)
    if grid is None:
        raise CopernicusDEMError(
            "This DEM grid has expired; request a new elevation grid.",
            status_code=404,
        )

    tile_span = (2 * WEB_MERCATOR_LIMIT) / tile_count
    west = -WEB_MERCATOR_LIMIT + tile_x * tile_span
    east = west + tile_span
    north = WEB_MERCATOR_LIMIT - tile_y * tile_span
    south = north - tile_span
    destination_transform = from_bounds(
        west,
        south,
        east,
        north,
        TILE_SIZE,
        TILE_SIZE,
    )
    elevations = np.full(
        (TILE_SIZE, TILE_SIZE), np.nan, dtype=np.float32
    )
    try:
        with rasterio.open(grid.path) as source:
            reproject(
                source=rasterio.band(source, 1),
                destination=elevations,
                src_transform=source.transform,
                src_crs=source.crs,
                src_nodata=source.nodata,
                dst_transform=destination_transform,
                dst_crs="EPSG:3857",
                dst_nodata=np.nan,
                resampling=Resampling.bilinear,
                init_dest_nodata=True,
            )
    except (RasterioError, OSError, ValueError) as exc:
        raise CopernicusDEMError("Unable to render a Copernicus DEM terrain tile.") from exc

    valid = np.isfinite(elevations)
    encoded = np.zeros((TILE_SIZE, TILE_SIZE, 4), dtype=np.uint8)
    terrarium_values = np.clip(
        np.rint((np.where(valid, elevations, 0.0) + 32768.0) * 256.0),
        0,
        16_777_215,
    ).astype(np.uint32)
    encoded[:, :, 0] = ((terrarium_values >> 16) & 255).astype(np.uint8)
    encoded[:, :, 1] = ((terrarium_values >> 8) & 255).astype(np.uint8)
    encoded[:, :, 2] = (terrarium_values & 255).astype(np.uint8)
    encoded[:, :, 3] = np.where(valid, 255, 0).astype(np.uint8)
    return _encode_rgba_png(encoded)


def grid_response(grid: CachedDEMGrid) -> dict[str, Any]:
    base = f"/api/v1/analysis/dem-grids/{grid.grid_id}"
    return {
        "grid_id": grid.grid_id,
        "source": DEM_SOURCE_NAME,
        "collection": COLLECTION_ID,
        "surface_model": "DSM",
        "bounds": list(grid.bounds_wgs84),
        "width": grid.width,
        "height": grid.height,
        "resolution_m": grid.resolution_m,
        "elevation_unit": grid.elevation_unit,
        "vertical_reference": grid.vertical_reference,
        "license": grid.license,
        "scientific_note": (
            "The source is a digital surface model; buildings and vegetation may "
            "contribute. Below-surface analysis integrates subsurface-penetrating "
            "L-band/P-band SAR datasets and geophysical depth grids with dynamic, "
            "sensor-driven depth scaling."
        ),
        "tile_template": f"{base}/tiles/{{z}}/{{x}}/{{y}}.png",
        "grid_download_url": f"{base}/grid.tif",
        "expires_in_seconds": GRID_CACHE_TTL_SECONDS,
        "encoding": "terrarium",
        "max_zoom": MAX_TILE_ZOOM,
    }
