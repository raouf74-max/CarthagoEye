import unittest

import numpy as np
import rasterio
from rasterio.io import MemoryFile
from rasterio.transform import from_origin
from rasterio.warp import transform

from app.processing.point_inspection import (
    PointInspectionError,
    inspect_analysis_geotiff,
)


class PointInspectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.values = np.arange(25, dtype=np.float32).reshape((5, 5))
        self.values[2, 2] = 40
        self.transform = from_origin(500_000, 4_000_000, 10, 10)
        x = self.transform.c + 2.5 * self.transform.a
        y = self.transform.f - 2.5 * abs(self.transform.e)
        longitude, latitude = transform(
            "EPSG:32632",
            "EPSG:4326",
            [x],
            [y],
        )
        self.longitude = longitude[0]
        self.latitude = latitude[0]

    def _geotiff_bytes(self, values: np.ndarray) -> bytes:
        with MemoryFile() as memory_file:
            with memory_file.open(
                driver="GTiff",
                width=5,
                height=5,
                count=1,
                dtype="float32",
                crs="EPSG:32632",
                transform=self.transform,
                nodata=np.nan,
            ) as dataset:
                dataset.write(values, 1)
                dataset.update_tags(1, units="dimensionless")
            return memory_file.read()

    def test_computes_pixel_value_and_neighbor_z_score(self) -> None:
        result = inspect_analysis_geotiff(
            self._geotiff_bytes(self.values),
            self.longitude,
            self.latitude,
        )
        neighbors = np.delete(self.values.flatten(), 12).astype(np.float64)
        expected_mean = float(np.mean(neighbors))
        expected_std = float(np.std(neighbors, ddof=1))

        self.assertEqual(result["pixel_value"], 40)
        self.assertEqual(result["valid_neighbor_pixels"], 24)
        self.assertAlmostEqual(result["local_mean"], expected_mean)
        self.assertAlmostEqual(result["local_standard_deviation"], expected_std)
        self.assertAlmostEqual(
            result["anomaly_z_score"],
            (40 - expected_mean) / expected_std,
        )
        self.assertEqual(result["units"], "dimensionless")

    def test_rejects_points_outside_analysis_grid(self) -> None:
        with self.assertRaisesRegex(PointInspectionError, "outside"):
            inspect_analysis_geotiff(
                self._geotiff_bytes(self.values),
                15,
                0,
            )

    def test_rejects_nodata_center_pixel(self) -> None:
        values = self.values.copy()
        values[2, 2] = np.nan
        with self.assertRaisesRegex(PointInspectionError, "no valid"):
            inspect_analysis_geotiff(
                self._geotiff_bytes(values),
                self.longitude,
                self.latitude,
            )


if __name__ == "__main__":
    unittest.main()
