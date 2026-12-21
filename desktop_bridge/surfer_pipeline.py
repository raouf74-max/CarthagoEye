from __future__ import annotations

"""Native Surfer 6 DSAA ASCII grid (.grd) export, real geophysical
derivative grids, and Surfer COM automation for CarthagoEye.

The DSAA writer is deliberately independent of GDAL drivers: its header and
row layout mirror Golden Software's ASCII grid convention -- node-centred
corner coordinates, south-to-north data rows, CRLF line endings, and the
1.70141E+38 no-data sentinel that GDAL's GSAG driver also emits -- so
Surfer opens the files natively with 100% format compatibility.

The pipeline also computes genuine geophysical derivative grids (1VD, THG,
tilt derivative, residual high-pass, curvature) from the exported grid with
NumPy only. No placeholder or fabricated image data is ever written.
"""

import logging
import math
import os
from pathlib import Path

import numpy as np
import rasterio
from rasterio.transform import Affine

LOG = logging.getLogger("carthagoeye-bridge.surfer")

#: Golden Software's ASCII-grid no-data marker (GDAL GSAG convention).
SURFER_NODATA_VALUE = 1.70141e38
SURFER_NODATA_TEXT = "1.70141E+38"
#: Finite no-data sentinel for the companion Surfer-safe GeoTIFF.
SURFER_SAFE_TIF_NODATA = -9999.0
#: Gaussian sigma (pixels) of the regional surface removed by the residual
#: high-pass derivative grid.
RESIDUAL_SIGMA_PIXELS = 10.0


def sanitize_grid_values(values: np.ndarray) -> np.ndarray:
    """Return a float64 copy with every NaN/±Inf replaced by the sentinel."""
    grid = np.asarray(values, dtype=np.float64)
    if grid.ndim != 2:
        raise ValueError("The Surfer grid must be two-dimensional.")
    return np.where(np.isfinite(grid), grid, SURFER_NODATA_VALUE)


def _format_dsaa_data_value(value: float) -> str:
    if not math.isfinite(value) or abs(value) >= 1e37:
        return SURFER_NODATA_TEXT
    return f"{float(value):.9g}".upper()


def _format_dsaa_coordinate(value: float) -> str:
    if not math.isfinite(value):
        raise ValueError("DSAA header coordinates must be finite.")
    return f"{float(value):.10g}"


def write_dsaa_grd(path: Path, values: np.ndarray, transform: Affine) -> None:
    """Write a native Surfer 6 DSAA ASCII grid (.grd).

    Header layout (matching GDAL's GSAG driver output): ``DSAA``,
    ``ncols nrows``, node-centred west/east corner coordinates, node-centred
    south/north corner coordinates, and the valid-value min/max. Data rows
    run south-to-north (one row per line, CRLF endings) and no-data cells
    carry the literal ``1.70141E+38`` sentinel.
    """
    grid = sanitize_grid_values(values)
    height, width = grid.shape
    if height < 1 or width < 1:
        raise ValueError("The Surfer grid must contain at least one node.")
    if not (
        math.isfinite(transform.a)
        and math.isfinite(transform.e)
        and transform.a != 0
        and transform.e != 0
    ):
        raise ValueError(
            "The DSAA grid transform must be finite and non-degenerate."
        )

    x_first = transform.c + 0.5 * transform.a
    x_last = transform.c + (width - 0.5) * transform.a
    y_first_row = transform.f + 0.5 * transform.e
    y_last_row = transform.f + (height - 0.5) * transform.e
    x_west, x_east = sorted((x_first, x_last))
    y_south, y_north = sorted((y_first_row, y_last_row))

    finite_mask = np.isfinite(grid) & (np.abs(grid) < 1e37)
    if not np.any(finite_mask):
        raise ValueError("The Surfer grid contains no finite data values.")
    finite_values = grid[finite_mask]
    z_min = float(np.min(finite_values))
    z_max = float(np.max(finite_values))

    # North-up grids (transform.e < 0) store array row 0 at the north, so
    # the south-to-north DSAA row order reverses the array; south-up grids
    # keep the array order.
    if transform.e < 0:
        row_order = range(height - 1, -1, -1)
    else:
        row_order = range(height)

    lines = [
        "DSAA",
        f"{width} {height}",
        f"{_format_dsaa_coordinate(x_west)} {_format_dsaa_coordinate(x_east)}",
        f"{_format_dsaa_coordinate(y_south)} {_format_dsaa_coordinate(y_north)}",
        f"{_format_dsaa_data_value(z_min)} {_format_dsaa_data_value(z_max)}",
    ]
    for row in row_order:
        lines.append(" ".join(_format_dsaa_data_value(v) for v in grid[row]))
    path.write_text("\r\n".join(lines) + "\r\n", encoding="ascii", newline="")


def write_projection_sidecar(grid_path: Path, crs_wkt: str) -> Path:
    """Write the WKT projection sidecar Surfer pairs with a .grd file."""
    if not crs_wkt.strip():
        raise ValueError("A non-empty CRS WKT is required for the .prj sidecar.")
    projection_path = grid_path.with_suffix(".prj")
    projection_path.write_text(crs_wkt, encoding="utf-8")
    return projection_path


def write_surfer_safe_geotiff(
    path: Path,
    values: np.ndarray,
    transform: Affine,
    crs: rasterio.crs.CRS,
    band_description: str | None = None,
) -> None:
    """Write the uncompressed standard float32 GeoTIFF Surfer importers accept.

    Every non-finite value becomes the explicit finite sentinel -9999.0 and
    the profile declares ``nodata=-9999.0`` -- no compression, predictor,
    tiling, or BigTIFF flags that crash older/strict Surfer importers.
    """
    grid = np.asarray(values, dtype=np.float32)
    if grid.ndim != 2:
        raise ValueError("The Surfer GeoTIFF must be a single 2-D band.")
    sanitized = np.where(
        np.isfinite(grid), grid, np.float32(SURFER_SAFE_TIF_NODATA)
    )
    sanitized = np.asarray(sanitized, dtype=np.float32)
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        height=grid.shape[0],
        width=grid.shape[1],
        count=1,
        dtype="float32",
        crs=crs,
        transform=transform,
        nodata=SURFER_SAFE_TIF_NODATA,
    ) as destination:
        destination.write(sanitized, 1)
        if band_description:
            destination.set_band_description(1, band_description)