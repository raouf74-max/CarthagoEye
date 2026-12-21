from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urlsplit

import numpy as np
import rasterio
from affine import Affine
from pyproj import CRS
from rasterio.enums import Resampling
from rasterio.errors import RasterioError
from rasterio.features import bounds, geometry_mask, geometry_window
from rasterio.warp import reproject, transform_bounds, transform_geom
from rasterio.windows import Window

from app.processing.archaeo_filters import (
    brightness_temperature,
    clay_minerals_ratio,
    ferrous_minerals_ratio,
    hh_hv_ratio,
    lee_speckle_filter,
    pband_deep_structural_index,
    savi,
    subsurface_hv_anomaly,
    vv_vh_ratio,
)
from app.processing.geophysical_filters import (
    GEOPHYSICAL_GRID_FILTERS,
    RESIDUAL_REGIONAL_SIGMA_PIXELS,
    apply_geophysical_filter,
)

MAX_ANALYSIS_PIXELS = 8_000_000
MAX_SOURCE_WINDOW_PIXELS = 16_000_000
# Local background window (pixels) used to normalize the P-band deep
# subsurface structural index after Lee speckle filtering.
PBAND_BACKGROUND_WINDOW = 15
# SAR filters whose assets must declare calibrated linear power or decibel.
SAR_POWER_FILTERS = {
    "sar_vv_vh_ratio",
    "lband_hh_hv_ratio",
    "subsurface_hv_anomaly",
    "pband_structural_index",
}
ALLOWED_S3_BUCKETS = {"sentinel-s1-l1c", "usgs-landsat"}
ALLOWED_HTTPS_HOSTS = {
    "e84-earth-search-sentinel-data.s3.us-west-2.amazonaws.com",
    "sentinel1euwestrtc.blob.core.windows.net",
    "sentinel2l2a01.blob.core.windows.net",
    "landsateuwest.blob.core.windows.net",
    "elevationeuwest.blob.core.windows.net",
    # NASA Earthdata / ASF open SAR archive file distribution host.
    "datapool.asf.alaska.edu",
    # ESA Copernicus Data Space Ecosystem S3 data platform host.
    "eodata.dataspace.copernicus.eu",
}


class RasterAnalysisError(Exception):
    def __init__(self, message: str, status_code: int = 422) -> None:
        self.status_code = status_code
        super().__init__(message)


@dataclass(frozen=True)
class RasterAsset:
    href: str
    band_index: int
    scale: float
    offset: float
    input_units: str
    nodata: float | None = None
    noise_variance: float | None = None


@dataclass(frozen=True)
class RasterAnalysisResult:
    values: np.ndarray
    transform: Affine
    crs: CRS
    bounds_wgs84: tuple[float, float, float, float]
    statistics: dict[str, Any]
    filter_name: str
    formula: str
    output_units: str


def _validated_vsi_href(href: str) -> tuple[str, bool]:
    parsed = urlsplit(href)
    if parsed.scheme == "https":
        if parsed.username or parsed.password or parsed.fragment:
            raise RasterAnalysisError("COG URLs must not contain user info or fragments.")
        try:
            port = parsed.port
        except ValueError as exc:
            raise RasterAnalysisError("COG URL contains an invalid port.") from exc
        hostname = (parsed.hostname or "").lower()
        trusted_host = hostname in ALLOWED_HTTPS_HOSTS
        if not trusted_host or port not in (None, 443):
            raise RasterAnalysisError(
                "COG HTTPS URLs must come from the configured Earth Search, Planetary Computer, NASA Earthdata/ASF, or Copernicus Data Space storage hosts."
            )
        if not parsed.path.lower().endswith((".tif", ".tiff")):
            raise RasterAnalysisError("The supplied asset URL must point to a GeoTIFF.")
        return f"/vsicurl/{href}", False

    if parsed.scheme == "s3":
        bucket = parsed.netloc.lower()
        key = unquote(parsed.path.lstrip("/"))
        if (
            bucket not in ALLOWED_S3_BUCKETS
            or not key
            or "\\" in key
            or any(part in {".", ".."} for part in key.split("/"))
            or parsed.query
            or parsed.fragment
            or not key.lower().endswith((".tif", ".tiff"))
        ):
            raise RasterAnalysisError(
                "S3 COG URLs are limited to public Earth Search Sentinel-1 and USGS Landsat assets."
            )
        return f"/vsis3/{bucket}/{key}", True

    raise RasterAnalysisError("COG URLs must use HTTPS or an allowed public S3 URI.")


def _target_utm_crs(geometry: dict[str, Any]) -> CRS:
    coordinates: list[tuple[float, float]] = []

    def collect_positions(value: Any) -> None:
        if (
            isinstance(value, list)
            and len(value) >= 2
            and isinstance(value[0], (int, float))
            and isinstance(value[1], (int, float))
        ):
            coordinates.append((float(value[0]), float(value[1])))
            return
        if isinstance(value, list):
            for child in value:
                collect_positions(child)

    collect_positions(geometry.get("coordinates"))
    if not coordinates:
        raise RasterAnalysisError("The GeoJSON geometry has no coordinate positions.")
    center_longitude = (
        min(point[0] for point in coordinates)
        + max(point[0] for point in coordinates)
    ) / 2
    center_latitude = (
        min(point[1] for point in coordinates)
        + max(point[1] for point in coordinates)
    ) / 2
    if not -80 <= center_latitude <= 84:
        raise RasterAnalysisError(
            "Analysis requires an area within the UTM latitude coverage (-80 to 84 degrees)."
        )
    zone = min(60, max(1, math.floor((center_longitude + 180) / 6) + 1))
    epsg = (32600 if center_latitude >= 0 else 32700) + zone
    return CRS.from_epsg(epsg)


def _output_grid(
    geometry: dict[str, Any], resolution_m: float
) -> tuple[CRS, Affine, int, int, dict[str, Any], tuple[float, float, float, float]]:
    target_crs = _target_utm_crs(geometry)
    projected_geometry = transform_geom("EPSG:4326", target_crs, geometry)
    west, south, east, north = bounds(projected_geometry)
    left = math.floor(west / resolution_m) * resolution_m
    top = math.ceil(north / resolution_m) * resolution_m
    width = max(1, math.ceil((east - left) / resolution_m))
    height = max(1, math.ceil((top - south) / resolution_m))
    if width * height > MAX_ANALYSIS_PIXELS:
        raise RasterAnalysisError(
            f"Requested area exceeds the {MAX_ANALYSIS_PIXELS:,}-pixel processing limit.",
            status_code=413,
        )
    transform = Affine(resolution_m, 0.0, left, 0.0, -resolution_m, top)
    bounds_wgs84 = transform_bounds(
        target_crs,
        "EPSG:4326",
        left,
        top - height * resolution_m,
        left + width * resolution_m,
        top,
        densify_pts=21,
    )
    return target_crs, transform, width, height, projected_geometry, bounds_wgs84


def _read_reprojected_band(
    asset: RasterAsset,
    geometry: dict[str, Any],
    target_crs: CRS,
    target_transform: Affine,
    width: int,
    height: int,
) -> np.ndarray:
    vsi_href, is_s3 = _validated_vsi_href(asset.href)
    destination = np.full((height, width), np.nan, dtype=np.float32)
    try:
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
                    raise RasterAnalysisError("The COG does not define a coordinate reference system.")
                if asset.band_index > source.count:
                    raise RasterAnalysisError(
                        f"Requested band {asset.band_index} is not present in the COG."
                    )
                source_geometry = transform_geom(
                    "EPSG:4326", source.crs, geometry, precision=-1
                )
                try:
                    window = geometry_window(
                        source,
                        [source_geometry],
                        pad_x=2,
                        pad_y=2,
                        boundless=False,
                    )
                    window = window.intersection(
                        Window(0, 0, source.width, source.height)
                    )
                except (RasterioError, ValueError) as exc:
                    raise RasterAnalysisError(
                        "The COG does not overlap the requested polygon."
                    ) from exc
                if window.width <= 0 or window.height <= 0:
                    raise RasterAnalysisError(
                        "The COG does not overlap the requested polygon."
                    )
                if window.width * window.height > MAX_SOURCE_WINDOW_PIXELS:
                    raise RasterAnalysisError(
                        f"Source window exceeds the {MAX_SOURCE_WINDOW_PIXELS:,}-pixel read limit.",
                        status_code=413,
                    )

                raw_band = source.read(
                    asset.band_index,
                    window=window,
                    masked=True,
                    out_dtype="float32",
                )
                raw_values = np.asarray(raw_band.data, dtype=np.float32)
                valid = ~np.ma.getmaskarray(raw_band) & np.isfinite(raw_values)
                nodata = asset.nodata if asset.nodata is not None else source.nodata
                if nodata is not None:
                    valid &= raw_values != np.float32(nodata)
                calibrated = (
                    raw_values * np.float32(asset.scale) + np.float32(asset.offset)
                )
                valid &= np.isfinite(calibrated)
                calibrated[~valid] = np.nan
                source_transform = source.window_transform(window)

                source_crs = CRS.from_user_input(source.crs)
                if source_crs.is_projected and source_crs.axis_info:
                    conversion = source_crs.axis_info[0].unit_conversion_factor or 1.0
                    source_resolution_m = max(
                        abs(source.res[0]) * conversion,
                        abs(source.res[1]) * conversion,
                    )
                else:
                    source_resolution_m = 0.0
                resampling = (
                    Resampling.average
                    if source_resolution_m > 0
                    and source_resolution_m < 0.75 * abs(target_transform.a)
                    else Resampling.bilinear
                )
                reproject(
                    source=calibrated,
                    destination=destination,
                    src_transform=source_transform,
                    src_crs=source.crs,
                    src_nodata=np.nan,
                    dst_transform=target_transform,
                    dst_crs=target_crs,
                    dst_nodata=np.nan,
                    resampling=resampling,
                    init_dest_nodata=True,
                )
    except RasterAnalysisError:
        raise
    except (RasterioError, OSError, ValueError) as exc:
        raise RasterAnalysisError(
            "Unable to read the remote COG. Verify that its link is current, accessible, and permitted for this account.",
            status_code=502,
        ) from exc
    return destination


def _linear_power(values: np.ndarray, input_units: str) -> np.ndarray:
    if input_units == "linear_power":
        power = values.copy()
    elif input_units == "decibel":
        with np.errstate(over="ignore", under="ignore", invalid="ignore"):
            power = np.power(np.float32(10.0), values / np.float32(10.0))
    else:
        raise RasterAnalysisError(
            "SAR backscatter bands must declare input_units as linear_power or decibel."
        )
    power[~np.isfinite(power) | (power <= 0)] = np.nan
    return power


def _calculate_statistics(values: np.ndarray) -> dict[str, Any]:
    valid_values = values[np.isfinite(values)]
    if valid_values.size == 0:
        raise RasterAnalysisError(
            "The polygon contains no valid overlapping raster pixels."
        )
    median = float(np.median(valid_values))
    mad = float(np.median(np.abs(valid_values - median)))
    if mad > np.finfo(np.float32).eps:
        robust_z = 0.6744897501960817 * (valid_values - median) / mad
        outlier_count = int(np.count_nonzero(np.abs(robust_z) >= 3.5))
    else:
        outlier_count = int(
            np.count_nonzero(
                ~np.isclose(valid_values, median, rtol=1e-6, atol=1e-7)
            )
        )
    return {
        "valid_pixel_count": int(valid_values.size),
        "min": float(np.min(valid_values)),
        "max": float(np.max(valid_values)),
        "mean": float(np.mean(valid_values, dtype=np.float64)),
        "median": median,
        "standard_deviation": float(np.std(valid_values, dtype=np.float64)),
        "robust_outlier_pixels": outlier_count,
        "robust_outlier_fraction": float(outlier_count / valid_values.size),
        "outlier_method": "two-sided median/MAD robust z-score threshold >= 3.5",
    }


def analyze_polygon(
    *,
    filter_name: str,
    assets: dict[str, RasterAsset],
    geometry: dict[str, Any],
    resolution_m: float,
    savi_l: float = 0.5,
    lee_window_size: int = 5,
    k1_constant: float | None = None,
    k2_constant: float | None = None,
) -> RasterAnalysisResult:
    if filter_name in GEOPHYSICAL_GRID_FILTERS:
        # Surfer-style geophysical grid filters operate on exactly one
        # calibrated input band; the asset key is free-form.
        if len(assets) != 1:
            raise RasterAnalysisError(
                "Geophysical grid filters require exactly one calibrated input band."
            )
        (geophysical_role, geophysical_asset) = next(iter(assets.items()))
    else:
        required_assets: dict[str, set[str]] = {
            "ferrous_minerals_ratio": {"swir1", "nir"},
            "clay_minerals_ratio": {"swir1", "swir2"},
            "savi": {"nir", "red"},
            "sar_vv_vh_ratio": {"vv", "vh"},
            "brightness_temperature": {"thermal"},
            "lband_hh_hv_ratio": {"hh", "hv"},
            "subsurface_hv_anomaly": {"hv"},
            "pband_structural_index": {"hh"},
        }
        if filter_name not in required_assets:
            raise RasterAnalysisError("Unsupported analysis filter.")
        if set(assets) != required_assets[filter_name]:
            required = ", ".join(sorted(required_assets[filter_name]))
            raise RasterAnalysisError(
                f"Filter '{filter_name}' requires exactly these assets: {required}."
            )
    if filter_name in {
        "ferrous_minerals_ratio",
        "clay_minerals_ratio",
        "savi",
    } and any(asset.input_units != "reflectance" for asset in assets.values()):
        raise RasterAnalysisError(
            "Optical ratio and SAVI filters require reflectance-calibrated assets."
        )
    if filter_name in SAR_POWER_FILTERS and any(
        asset.input_units not in {"linear_power", "decibel"}
        for asset in assets.values()
    ):
        raise RasterAnalysisError(
            "SAR backscatter bands must declare input_units as linear_power or decibel."
        )
    if filter_name == "sar_vv_vh_ratio" and any(
        urlsplit(asset.href).scheme == "s3"
        and urlsplit(asset.href).netloc.lower() == "sentinel-s1-l1c"
        for asset in assets.values()
    ):
        raise RasterAnalysisError(
            "Earth Search Sentinel-1 GRD measurement assets are not the calibrated RTC gamma-naught product required here; use a Sentinel-1 RTC COG."
        )
    if filter_name == "brightness_temperature":
        if assets["thermal"].input_units != "radiance_dn":
            raise RasterAnalysisError(
                "Brightness temperature requires at-sensor thermal DN whose scale and offset convert it to radiance; a Level-2 surface-temperature band is not radiance."
            )
        thermal_path = urlsplit(assets["thermal"].href).path.lower()
        if (
            "st_b10" in thermal_path
            or "lwir11" in thermal_path
            or "/level-2/" in thermal_path
        ):
            raise RasterAnalysisError(
                "The supplied Landsat Level-2 thermal asset is a surface-temperature product, not at-sensor radiance; use a calibrated Level-1 thermal DN asset."
            )
        if k1_constant is None or k2_constant is None:
            raise RasterAnalysisError(
                "Brightness temperature requires the scene's sensor-specific K1 and K2 calibration constants."
            )

    (
        target_crs,
        transform,
        width,
        height,
        projected_geometry,
        bounds_wgs84,
    ) = _output_grid(geometry, resolution_m)
    pixel_arrays = {
        name: _read_reprojected_band(
            asset, geometry, target_crs, transform, width, height
        )
        for name, asset in assets.items()
    }
    formula: str
    output_units = "dimensionless"
    if filter_name in GEOPHYSICAL_GRID_FILTERS:
        input_band = pixel_arrays[geophysical_role]
        if geophysical_asset.input_units in {"linear_power", "decibel"}:
            input_band = _linear_power(input_band, geophysical_asset.input_units)
        try:
            values = apply_geophysical_filter(
                filter_name, input_band, float(resolution_m)
            )
        except ValueError as exc:
            raise RasterAnalysisError(str(exc)) from exc
        if filter_name == "first_vertical_derivative":
            formula = (
                "First vertical derivative (1VD): inverse FFT of the grid "
                "spectrum weighted by the radial wavenumber; sharpens "
                "shallow source edges and suppresses regional trends"
            )
            output_units = "input index units per metre"
        elif filter_name == "total_horizontal_gradient":
            formula = (
                "Total horizontal gradient (THG): "
                "sqrt((dZ/dx)^2 + (dZ/dy)^2) second-order central differences"
            )
            output_units = "input index units per metre"
        elif filter_name == "tilt_derivative":
            formula = (
                "Tilt derivative: arctan(1VD / THG) in radians; equalizes "
                "weak deep and strong shallow anomalies on one scale"
            )
            output_units = "radians"
        else:
            formula = (
                "Residual high-pass: grid minus a Gaussian low-pass regional "
                f"surface (sigma = {RESIDUAL_REGIONAL_SIGMA_PIXELS:g} pixels)"
            )
            output_units = "input index units"
    elif filter_name == "ferrous_minerals_ratio":
        values = ferrous_minerals_ratio(pixel_arrays["swir1"], pixel_arrays["nir"])
        formula = "SWIR1 reflectance / NIR reflectance"
    elif filter_name == "clay_minerals_ratio":
        values = clay_minerals_ratio(pixel_arrays["swir1"], pixel_arrays["swir2"])
        formula = "SWIR1 reflectance / SWIR2 reflectance"
    elif filter_name == "savi":
        values = savi(pixel_arrays["nir"], pixel_arrays["red"], savi_l)
        formula = f"(NIR - Red) / (NIR + Red + {savi_l:g}) * (1 + {savi_l:g})"
    elif filter_name == "sar_vv_vh_ratio":
        vv_asset = assets["vv"]
        vh_asset = assets["vh"]
        vv_power = _linear_power(pixel_arrays["vv"], vv_asset.input_units)
        vh_power = _linear_power(pixel_arrays["vh"], vh_asset.input_units)
        vv_filtered, vv_noise = lee_speckle_filter(
            vv_power, lee_window_size, vv_asset.noise_variance
        )
        vh_filtered, vh_noise = lee_speckle_filter(
            vh_power, lee_window_size, vh_asset.noise_variance
        )
        values = vv_vh_ratio(vv_filtered, vh_filtered)
        formula = "Lee-filtered linear VV power / Lee-filtered linear VH power"
        output_units = "dimensionless"
    elif filter_name == "lband_hh_hv_ratio":
        hh_asset = assets["hh"]
        hv_asset = assets["hv"]
        hh_power = _linear_power(pixel_arrays["hh"], hh_asset.input_units)
        hv_power = _linear_power(pixel_arrays["hv"], hv_asset.input_units)
        hh_filtered, hh_noise = lee_speckle_filter(
            hh_power, lee_window_size, hh_asset.noise_variance
        )
        hv_filtered, hv_noise = lee_speckle_filter(
            hv_power, lee_window_size, hv_asset.noise_variance
        )
        values = hh_hv_ratio(hh_filtered, hv_filtered)
        formula = "Lee-filtered linear HH power / Lee-filtered linear HV power"
        output_units = "dimensionless"
    elif filter_name == "subsurface_hv_anomaly":
        hv_asset = assets["hv"]
        hv_power = _linear_power(pixel_arrays["hv"], hv_asset.input_units)
        hv_filtered, hv_noise = lee_speckle_filter(
            hv_power, lee_window_size, hv_asset.noise_variance
        )
        values = subsurface_hv_anomaly(hv_filtered)
        formula = (
            "Robust median/MAD z-score of Lee-filtered linear HV cross-pol power"
        )
        output_units = "dimensionless (robust z-score)"
    elif filter_name == "pband_structural_index":
        hh_asset = assets["hh"]
        hh_power = _linear_power(pixel_arrays["hh"], hh_asset.input_units)
        hh_filtered, hh_noise = lee_speckle_filter(
            hh_power, lee_window_size, hh_asset.noise_variance
        )
        values = pband_deep_structural_index(hh_filtered, PBAND_BACKGROUND_WINDOW)
        formula = (
            f"Lee-filtered linear HH power / "
            f"{PBAND_BACKGROUND_WINDOW}x{PBAND_BACKGROUND_WINDOW} local background mean "
            "of the same filtered power"
        )
        output_units = "dimensionless"
    else:
        if k1_constant is None or k2_constant is None:
            raise RasterAnalysisError(
                "Brightness temperature requires the scene's sensor-specific K1 and K2 calibration constants."
            )
        values = brightness_temperature(
            pixel_arrays["thermal"], k1_constant, k2_constant
        )
        formula = "K2 / ln(K1 / at-sensor radiance + 1)"
        output_units = "kelvin"

    roi_mask = geometry_mask(
        [projected_geometry],
        out_shape=(height, width),
        transform=transform,
        invert=True,
        all_touched=False,
    )
    values[~roi_mask] = np.nan
    statistics = _calculate_statistics(values)
    if filter_name == "sar_vv_vh_ratio":
        statistics["lee_noise_variance_vv"] = vv_noise
        statistics["lee_noise_variance_vh"] = vh_noise
    elif filter_name == "lband_hh_hv_ratio":
        statistics["lee_noise_variance_hh"] = hh_noise
        statistics["lee_noise_variance_hv"] = hv_noise
    elif filter_name == "subsurface_hv_anomaly":
        statistics["lee_noise_variance_hv"] = hv_noise
    elif filter_name == "pband_structural_index":
        statistics["lee_noise_variance_hh"] = hh_noise

    return RasterAnalysisResult(
        values=values,
        transform=transform,
        crs=target_crs,
        bounds_wgs84=tuple(float(value) for value in bounds_wgs84),
        statistics=statistics,
        filter_name=filter_name,
        formula=formula,
        output_units=output_units,
    )
