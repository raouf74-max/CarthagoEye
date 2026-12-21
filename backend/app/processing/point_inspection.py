from __future__ import annotations

from typing import Any

import numpy as np
import rasterio
from rasterio.errors import RasterioError
from rasterio.io import MemoryFile
from rasterio.warp import transform
from rasterio.windows import Window

from app.processing.raster_pipeline import MAX_ANALYSIS_PIXELS

NEIGHBORHOOD_SIZE = 5


class PointInspectionError(ValueError):
    pass


def inspect_analysis_geotiff(
    content: bytes,
    longitude: float,
    latitude: float,
) -> dict[str, Any]:
    if not content:
        raise PointInspectionError("The uploaded analysis GeoTIFF is empty.")

    try:
        with MemoryFile(content) as memory_file:
            with memory_file.open() as dataset:
                if dataset.count != 1:
                    raise PointInspectionError(
                        "The analysis layer must contain exactly one raster band."
                    )
                if dataset.width * dataset.height > MAX_ANALYSIS_PIXELS:
                    raise PointInspectionError(
                        f"The analysis layer exceeds the {MAX_ANALYSIS_PIXELS:,}-pixel limit."
                    )
                if dataset.crs is None:
                    raise PointInspectionError(
                        "The analysis layer does not define a coordinate reference system."
                    )

                x_values, y_values = transform(
                    "EPSG:4326",
                    dataset.crs,
                    [longitude],
                    [latitude],
                )
                x = float(x_values[0])
                y = float(y_values[0])
                row, column = dataset.index(x, y)
                if not (0 <= row < dataset.height and 0 <= column < dataset.width):
                    raise PointInspectionError(
                        "The clicked point is outside the analysis layer."
                    )

                center = dataset.read(
                    1,
                    window=Window(column, row, 1, 1),
                    masked=True,
                    out_dtype="float32",
                )
                center_value = float(center.data[0, 0])
                center_mask = bool(np.ma.getmaskarray(center)[0, 0])
                if center_mask or not np.isfinite(center_value):
                    raise PointInspectionError(
                        "The clicked pixel contains no valid analysis value."
                    )

                radius = NEIGHBORHOOD_SIZE // 2
                row_start = max(0, row - radius)
                row_stop = min(dataset.height, row + radius + 1)
                column_start = max(0, column - radius)
                column_stop = min(dataset.width, column + radius + 1)
                neighborhood = dataset.read(
                    1,
                    window=Window(
                        column_start,
                        row_start,
                        column_stop - column_start,
                        row_stop - row_start,
                    ),
                    masked=True,
                    out_dtype="float32",
                )
                neighborhood_values = np.asarray(
                    neighborhood.data, dtype=np.float64
                )
                valid = ~np.ma.getmaskarray(neighborhood) & np.isfinite(
                    neighborhood_values
                )
                valid[row - row_start, column - column_start] = False
                surrounding_values = neighborhood_values[valid]

                if surrounding_values.size:
                    local_mean = float(np.mean(surrounding_values, dtype=np.float64))
                    local_standard_deviation = (
                        float(np.std(surrounding_values, ddof=1, dtype=np.float64))
                        if surrounding_values.size >= 2
                        else None
                    )
                else:
                    local_mean = None
                    local_standard_deviation = None

                z_score = None
                if (
                    local_mean is not None
                    and local_standard_deviation is not None
                    and local_standard_deviation > np.finfo(np.float64).eps
                ):
                    z_score = (
                        center_value - local_mean
                    ) / local_standard_deviation

                tags = dataset.tags(1)
                return {
                    "longitude": float(longitude),
                    "latitude": float(latitude),
                    "pixel_value": center_value,
                    "units": tags.get("units", "unspecified"),
                    "local_mean": local_mean,
                    "local_standard_deviation": local_standard_deviation,
                    "anomaly_z_score": z_score,
                    "neighborhood_size_pixels": NEIGHBORHOOD_SIZE,
                    "valid_neighbor_pixels": int(surrounding_values.size),
                    "z_score_method": (
                        "pixel minus mean of valid surrounding pixels, divided by "
                        "their sample standard deviation; center pixel excluded"
                    ),
                    "crs": dataset.crs.to_string(),
                }
    except PointInspectionError:
        raise
    except (RasterioError, OSError, ValueError, IndexError) as exc:
        raise PointInspectionError(
            "The uploaded file is not a readable, georeferenced analysis GeoTIFF."
        ) from exc
