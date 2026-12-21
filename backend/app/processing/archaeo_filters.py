from __future__ import annotations

import numpy as np
from scipy.ndimage import uniform_filter


def _matching_arrays(*arrays: np.ndarray) -> tuple[np.ndarray, ...]:
    converted = tuple(np.asarray(array, dtype=np.float32) for array in arrays)
    if not converted or any(array.ndim != 2 for array in converted):
        raise ValueError("Each input must be a two-dimensional raster band.")
    if any(array.shape != converted[0].shape for array in converted[1:]):
        raise ValueError("All input raster bands must have matching shapes.")
    return converted


def _safe_ratio(numerator: np.ndarray, denominator: np.ndarray) -> np.ndarray:
    numerator, denominator = _matching_arrays(numerator, denominator)
    result = np.full(numerator.shape, np.nan, dtype=np.float32)
    valid = (
        np.isfinite(numerator)
        & np.isfinite(denominator)
        & (denominator > np.finfo(np.float32).eps)
    )
    np.divide(numerator, denominator, out=result, where=valid)
    return result


def ferrous_minerals_ratio(swir1: np.ndarray, nir: np.ndarray) -> np.ndarray:
    """Return the requested SWIR1/NIR reflectance ratio; it is a proxy, not a mineral identification."""
    return _safe_ratio(swir1, nir)


def clay_minerals_ratio(swir1: np.ndarray, swir2: np.ndarray) -> np.ndarray:
    """Return the requested SWIR1/SWIR2 reflectance ratio; it is not clay mineral confirmation."""
    return _safe_ratio(swir1, swir2)


def savi(
    nir: np.ndarray, red: np.ndarray, soil_adjustment: float = 0.5
) -> np.ndarray:
    """Calculate SAVI from calibrated surface reflectance using (NIR-Red)/(NIR+Red+L)*(1+L)."""
    nir, red = _matching_arrays(nir, red)
    if not np.isfinite(soil_adjustment) or soil_adjustment < 0:
        raise ValueError("soil_adjustment must be finite and non-negative.")
    denominator = nir + red + np.float32(soil_adjustment)
    result = np.full(nir.shape, np.nan, dtype=np.float32)
    valid = (
        np.isfinite(nir)
        & np.isfinite(red)
        & (denominator > np.finfo(np.float32).eps)
    )
    np.divide(
        (nir - red) * np.float32(1.0 + soil_adjustment),
        denominator,
        out=result,
        where=valid,
    )
    return result


def lee_speckle_filter(
    image: np.ndarray,
    window_size: int = 5,
    noise_variance: float | None = None,
) -> tuple[np.ndarray, float]:
    """Apply a local-statistics Lee filter to linear SAR power and return its noise variance."""
    (image,) = _matching_arrays(image)
    if window_size < 3 or window_size % 2 == 0:
        raise ValueError("window_size must be an odd integer of at least 3.")
    if noise_variance is not None and (
        not np.isfinite(noise_variance) or noise_variance < 0
    ):
        raise ValueError("noise_variance must be finite and non-negative.")

    valid = np.isfinite(image) & (image > 0)
    if not np.any(valid):
        raise ValueError("The SAR band contains no finite positive power values.")

    valid_float = valid.astype(np.float32)
    safe_values = np.where(valid, image, 0.0).astype(np.float32)
    local_weight = uniform_filter(valid_float, size=window_size, mode="reflect")
    safe_weight = np.maximum(local_weight, np.finfo(np.float32).eps)
    local_mean = uniform_filter(safe_values, size=window_size, mode="reflect") / safe_weight
    local_second_moment = (
        uniform_filter(safe_values * safe_values, size=window_size, mode="reflect")
        / safe_weight
    )
    local_variance = np.maximum(local_second_moment - local_mean * local_mean, 0.0)

    if noise_variance is None:
        noise_estimate = float(np.percentile(local_variance[valid], 10.0))
    else:
        noise_estimate = float(noise_variance)

    gain = np.zeros(image.shape, dtype=np.float32)
    nonzero_variance = valid & (local_variance > np.finfo(np.float32).eps)
    gain[nonzero_variance] = np.clip(
        (local_variance[nonzero_variance] - noise_estimate)
        / local_variance[nonzero_variance],
        0.0,
        1.0,
    )
    filtered = np.full(image.shape, np.nan, dtype=np.float32)
    filtered[valid] = (
        local_mean[valid] + gain[valid] * (image[valid] - local_mean[valid])
    )
    return filtered, noise_estimate


def vv_vh_ratio(vv: np.ndarray, vh: np.ndarray) -> np.ndarray:
    """Return the linear-power VV/VH ratio after suitable SAR speckle filtering."""
    return _safe_ratio(vv, vh)


def hh_hv_ratio(hh: np.ndarray, hv: np.ndarray) -> np.ndarray:
    """Return the linear-power HH/HV ratio for L-band subsurface analysis.

    Over arid and sandy terrain the co-polarized HH channel is dominated by
    surface roughness while the cross-polarized HV channel carries stronger
    volume/subsurface dielectric contributions, so the HH/HV ratio suppresses
    surface-roughness clutter and enhances subsurface structural dielectric
    contrast. Apply a speckle filter to both bands before calling this.
    """
    return _safe_ratio(hh, hv)


def robust_zscore(values: np.ndarray) -> np.ndarray:
    """Return a two-sided median/MAD robust z-score field.

    Uses the same 0.6745 * (x - median) / MAD convention as the pipeline
    statistics so the anomaly field and the reported statistics agree. A
    degenerate (zero-MAD) field yields an all-zero anomaly field instead of
    dividing by zero.
    """
    (values,) = _matching_arrays(values)
    valid = np.isfinite(values)
    if not np.any(valid):
        raise ValueError("The raster band contains no finite values.")
    valid_values = values[valid]
    median = float(np.median(valid_values))
    mad = float(np.median(np.abs(valid_values - median)))
    result = np.full(values.shape, np.nan, dtype=np.float32)
    if mad > np.finfo(np.float32).eps:
        scale = np.float32(0.6744897501960817 / mad)
        result[valid] = (values[valid] - np.float32(median)) * scale
    else:
        result[valid] = np.float32(0.0)
    return result


def subsurface_hv_anomaly(hv_power: np.ndarray) -> np.ndarray:
    """Return the subsurface dielectric & moisture anomaly field.

    The input must already be Lee-filtered linear HV cross-pol power. Over
    bare/arid surfaces the HV channel is dominated by volume scattering from
    subsurface dielectric contrasts (buried moisture, paleochannels,
    structures), so its robust z-score highlights local dielectric and
    moisture anomalies without assuming any surface origin.
    """
    return robust_zscore(hv_power)


def pband_deep_structural_index(
    filtered_power: np.ndarray, background_window: int = 15
) -> np.ndarray:
    """Return the P-band deep subsurface structural index.

    Normalizes Lee-filtered linear power by a NaN-safe local background mean
    (uniform window) so large-scale topographic/vegetation trends are removed
    and localized deep-penetration structural returns are emphasized. The
    input must already be speckle filtered; P-band (~435 MHz) backscatter can
    penetrate dense canopy and dry subsurface layers.
    """
    (power,) = _matching_arrays(filtered_power)
    if background_window < 3 or background_window % 2 == 0:
        raise ValueError("background_window must be an odd integer of at least 3.")
    valid = np.isfinite(power) & (power > 0)
    if not np.any(valid):
        raise ValueError("The P-band band contains no finite positive power values.")

    valid_float = valid.astype(np.float32)
    safe_values = np.where(valid, power, 0.0).astype(np.float32)
    weight = uniform_filter(valid_float, size=background_window, mode="reflect")
    weight = np.maximum(weight, np.finfo(np.float32).eps)
    local_mean = (
        uniform_filter(safe_values, size=background_window, mode="reflect") / weight
    )

    result = np.full(power.shape, np.nan, dtype=np.float32)
    ok = valid & (local_mean > np.finfo(np.float32).eps)
    np.divide(power, local_mean, out=result, where=ok)
    return result


def brightness_temperature(
    radiance: np.ndarray, k1_constant: float, k2_constant: float
) -> np.ndarray:
    """Convert calibrated at-sensor thermal radiance to brightness temperature in kelvin."""
    (radiance,) = _matching_arrays(radiance)
    if (
        not np.isfinite(k1_constant)
        or not np.isfinite(k2_constant)
        or k1_constant <= 0
        or k2_constant <= 0
    ):
        raise ValueError("K1 and K2 constants must be finite and positive.")

    valid = np.isfinite(radiance) & (radiance > 0)
    result = np.full(radiance.shape, np.nan, dtype=np.float32)
    with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
        result[valid] = (
            np.float32(k2_constant)
            / np.log(np.float32(k1_constant) / radiance[valid] + 1.0)
        )
    result[~np.isfinite(result)] = np.nan
    return result
