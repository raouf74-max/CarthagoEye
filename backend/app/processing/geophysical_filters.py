from __future__ import annotations

"""Surfer-style geophysical grid filters for the Physical Analysis pipeline.

Genuine mathematical grid filters inspired by Golden Software Surfer's
Grid Math / filter toolbox, implemented with NumPy only (no SciPy) so the
same module runs in every CarthagoEye environment:

* ``first_vertical_derivative`` -- 1VD via the Fourier radial-wavenumber
  method (``F^-1[ |k| * F(z) ]``), sharpening shallow source edges (buried
  walls, foundations, structural boundaries) while suppressing deep
  regional trends.
* ``total_horizontal_gradient`` -- ``sqrt((dZ/dx)^2 + (dZ/dy)^2)`` central
  differences, pinpointing the exact lateral borders of anomalies.
* ``tilt_derivative`` -- ``arctan(1VD / THG)`` in radians, equalizing weak
  deep anomalies and strong shallow anomalies on one scale.
* ``residual_high_pass`` -- subtracts a Gaussian low-pass regional surface
  to isolate shallow archaeological/structural anomalies from the natural
  terrain slope.

Every filter preserves the input no-data pattern: pixels that are NaN or
non-finite in the input stay NaN in the output. For the Fourier-based
filters the invalid pixels are first filled with the mean of the valid
pixels (a documented edge treatment, because the DFT assumes a complete
periodic domain); the output is then re-masked so no filled value leaks.
"""

import math

import numpy as np

GEOPHYSICAL_GRID_FILTERS = frozenset(
    {
        "first_vertical_derivative",
        "total_horizontal_gradient",
        "tilt_derivative",
        "residual_high_pass",
    }
)

#: Default Gaussian sigma (in pixels) of the regional surface removed by
#: ``residual_high_pass``. At typical 10-20 m analysis resolutions this
#: separates terrain-scale regional trends from local structural anomalies.
RESIDUAL_REGIONAL_SIGMA_PIXELS = 10.0


def _validated_grid(values: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Return (grid, valid mask, mean-filled grid) for a 2-D input."""
    grid = np.asarray(values, dtype=np.float32)
    if grid.ndim != 2:
        raise ValueError("The geophysical filter input must be a two-dimensional grid.")
    valid = np.isfinite(grid)
    if not np.any(valid):
        raise ValueError("The geophysical filter input contains no finite values.")
    filled = grid.copy()
    filled[~valid] = np.float32(float(np.mean(grid[valid], dtype=np.float64)))
    return grid, valid, filled


def _validated_pixel_size(pixel_size_m: float) -> float:
    size = float(pixel_size_m)
    if not math.isfinite(size) or size <= 0:
        raise ValueError("pixel_size_m must be a finite positive metre value.")
    return size


def first_vertical_derivative(
    values: np.ndarray, pixel_size_m: float
) -> np.ndarray:
    """First vertical derivative (1VD) of a 2-D grid, in input units/metre.

    Uses the standard potential-field formulation: the grid spectrum is
    weighted by the radial wavenumber ``|k| = sqrt(kx^2 + ky^2)`` (radians
    per metre) and transformed back. A constant or purely linear regional
    trend maps to (near) zero, while shallow edges are amplified.
    """
    _, valid, filled = _validated_grid(values)
    size = _validated_pixel_size(pixel_size_m)
    height, width = filled.shape
    # rfft2 keeps the half spectrum along the last (x) axis, so the
    # wavenumber grids must use rfftfreq for x and fftfreq for y.
    kx = 2.0 * math.pi * np.fft.rfftfreq(width, d=size)
    ky = 2.0 * math.pi * np.fft.fftfreq(height, d=size)
    k_grid_x, k_grid_y = np.meshgrid(kx, ky)
    radial_wavenumber = np.hypot(k_grid_x, k_grid_y)
    spectrum = np.fft.rfft2(filled.astype(np.float64))
    derivative = np.fft.irfft2(spectrum * radial_wavenumber, s=(height, width))
    result = np.full(filled.shape, np.nan, dtype=np.float32)
    result[valid] = derivative[valid]
    return result


def total_horizontal_gradient(values: np.ndarray, pixel_size_m: float) -> np.ndarray:
    """Total horizontal gradient (THG) of a 2-D grid, in input units/metre.

    ``sqrt((dZ/dx)^2 + (dZ/dy)^2)`` with second-order central differences
    (one-sided at the borders). THG peaks exactly over the lateral borders
    of buried anomalies.
    """
    _, valid, filled = _validated_grid(values)
    size = _validated_pixel_size(pixel_size_m)
    grad_y, grad_x = np.gradient(filled.astype(np.float64), size, size)
    gradient = np.hypot(grad_y, grad_x)
    result = np.full(filled.shape, np.nan, dtype=np.float32)
    result[valid] = gradient[valid]
    return result


def tilt_derivative(values: np.ndarray, pixel_size_m: float) -> np.ndarray:
    """Tilt derivative ``arctan(1VD / THG)`` of a 2-D grid, in radians.

    THG is a non-negative magnitude, so ``arctan2(1VD, THG)`` stays within
    [-pi/2, pi/2] and degrades gracefully where THG vanishes. The tilt
    derivative equalizes weak deep and strong shallow anomalies on one
    scale; its zero contour traces structural boundaries.
    """
    vertical = first_vertical_derivative(values, pixel_size_m)
    horizontal = total_horizontal_gradient(values, pixel_size_m)
    valid = np.isfinite(vertical) & np.isfinite(horizontal)
    result = np.full(vertical.shape, np.nan, dtype=np.float32)
    result[valid] = np.arctan2(vertical[valid], horizontal[valid])
    return result


def residual_high_pass(
    values: np.ndarray,
    regional_sigma_pixels: float = RESIDUAL_REGIONAL_SIGMA_PIXELS,
) -> np.ndarray:
    """Residual high-pass: the grid minus a Gaussian low-pass regional surface.

    The regional surface is a separable Gaussian smoother evaluated in the
    Fourier domain (transfer ``exp(-2 (pi sigma)^2 k^2)`` with ``k`` in
    cycles/pixel). Subtracting it removes the natural terrain/regional
    slope and keeps the shallow local anomalies. The input no-data pattern
    is preserved in the output.
    """
    _, valid, filled = _validated_grid(values)
    sigma = float(regional_sigma_pixels)
    if not math.isfinite(sigma) or sigma <= 0:
        raise ValueError("regional_sigma_pixels must be a finite positive value.")
    height, width = filled.shape
    # Match the rfft2 half-spectrum layout (x: rfftfreq, y: fftfreq).
    kx = np.fft.rfftfreq(width)
    ky = np.fft.fftfreq(height)
    squared_frequency = kx[None, :] ** 2 + ky[:, None] ** 2
    transfer = np.exp(-2.0 * (math.pi * sigma) ** 2 * squared_frequency)
    spectrum = np.fft.rfft2(filled.astype(np.float64))
    regional = np.fft.irfft2(spectrum * transfer, s=(height, width))
    residual = filled.astype(np.float64) - regional
    result = np.full(filled.shape, np.nan, dtype=np.float32)
    result[valid] = residual[valid]
    return result


def apply_geophysical_filter(
    filter_name: str,
    values: np.ndarray,
    pixel_size_m: float,
    regional_sigma_pixels: float = RESIDUAL_REGIONAL_SIGMA_PIXELS,
) -> np.ndarray:
    """Dispatch one of the supported Surfer-style geophysical grid filters."""
    if filter_name == "first_vertical_derivative":
        return first_vertical_derivative(values, pixel_size_m)
    if filter_name == "total_horizontal_gradient":
        return total_horizontal_gradient(values, pixel_size_m)
    if filter_name == "tilt_derivative":
        return tilt_derivative(values, pixel_size_m)
    if filter_name == "residual_high_pass":
        return residual_high_pass(values, regional_sigma_pixels)
    raise ValueError(f"Unsupported geophysical grid filter '{filter_name}'.")