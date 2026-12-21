import unittest

import numpy as np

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


class ArchaeoFilterTests(unittest.TestCase):
    def test_spectral_ratios_mask_invalid_denominators(self) -> None:
        swir1 = np.array([[0.4, 0.2]], dtype=np.float32)
        nir = np.array([[0.2, 0.0]], dtype=np.float32)
        swir2 = np.array([[0.1, 0.1]], dtype=np.float32)

        ferrous = ferrous_minerals_ratio(swir1, nir)
        clay = clay_minerals_ratio(swir1, swir2)

        self.assertAlmostEqual(float(ferrous[0, 0]), 2.0)
        self.assertTrue(np.isnan(ferrous[0, 1]))
        np.testing.assert_allclose(clay, np.array([[4.0, 2.0]], dtype=np.float32))

    def test_savi_uses_soil_adjustment(self) -> None:
        result = savi(
            np.array([[0.6]], dtype=np.float32),
            np.array([[0.2]], dtype=np.float32),
            soil_adjustment=0.5,
        )

        self.assertAlmostEqual(float(result[0, 0]), (0.4 / 1.3) * 1.5, places=6)

    def test_lee_filter_preserves_invalid_pixels_and_reduces_local_impulse(self) -> None:
        values = np.ones((9, 9), dtype=np.float32)
        values[4, 4] = 100.0
        values[0, 0] = np.nan

        filtered, noise_variance = lee_speckle_filter(
            values, window_size=3, noise_variance=10_000.0
        )

        self.assertEqual(noise_variance, 10_000.0)
        self.assertTrue(np.isnan(filtered[0, 0]))
        self.assertLess(float(filtered[4, 4]), float(values[4, 4]))

    def test_vv_vh_ratio_uses_linear_power(self) -> None:
        ratio = vv_vh_ratio(
            np.array([[4.0, 1.0]], dtype=np.float32),
            np.array([[2.0, 0.0]], dtype=np.float32),
        )

        self.assertEqual(float(ratio[0, 0]), 2.0)
        self.assertTrue(np.isnan(ratio[0, 1]))

    def test_brightness_temperature_uses_planck_constants(self) -> None:
        radiance = np.array([[10.0]], dtype=np.float32)
        k1 = 774.89
        k2 = 1321.08

        result = brightness_temperature(radiance, k1, k2)

        self.assertAlmostEqual(
            float(result[0, 0]), k2 / np.log(k1 / 10.0 + 1.0), places=4
        )

    def test_lee_filter_rejects_even_window(self) -> None:
        with self.assertRaises(ValueError):
            lee_speckle_filter(np.ones((3, 3), dtype=np.float32), window_size=4)

    def test_hh_hv_ratio_masks_invalid_denominators(self) -> None:
        hh = np.array([[8.0, 1.0]], dtype=np.float32)
        hv = np.array([[2.0, 0.0]], dtype=np.float32)

        ratio = hh_hv_ratio(hh, hv)

        self.assertEqual(float(ratio[0, 0]), 4.0)
        self.assertTrue(np.isnan(ratio[0, 1]))

    def test_subsurface_hv_anomaly_uses_robust_zscore(self) -> None:
        values = np.array([[1.0, 2.0, 3.0, 2.0, 1.0]], dtype=np.float32)

        anomaly = subsurface_hv_anomaly(values)

        self.assertTrue(np.all(np.isfinite(anomaly)))
        self.assertAlmostEqual(float(np.median(anomaly)), 0.0, places=5)
        self.assertGreater(float(np.max(anomaly)), 0.0)
        self.assertLess(float(np.min(anomaly)), 0.0)

    def test_subsurface_hv_anomaly_constant_field_is_zero(self) -> None:
        anomaly = subsurface_hv_anomaly(np.full((1, 4), 3.0, dtype=np.float32))

        np.testing.assert_allclose(anomaly, np.zeros((1, 4), dtype=np.float32))

    def test_subsurface_hv_anomaly_preserves_nan_positions(self) -> None:
        values = np.array([[np.nan, 1.0, 2.0, 3.0]], dtype=np.float32)

        anomaly = subsurface_hv_anomaly(values)

        self.assertTrue(np.isnan(anomaly[0, 0]))
        self.assertTrue(np.all(np.isfinite(anomaly[0, 1:])))

    def test_pband_structural_index_uniform_field_is_one(self) -> None:
        field = np.full((9, 9), 2.5, dtype=np.float32)

        index = pband_deep_structural_index(field, background_window=5)

        np.testing.assert_allclose(
            index, np.ones((9, 9), dtype=np.float32), rtol=1e-5
        )

    def test_pband_structural_index_highlights_local_high_power(self) -> None:
        field = np.full((9, 9), 1.0, dtype=np.float32)
        field[4, 4] = 6.0

        index = pband_deep_structural_index(field, background_window=5)

        self.assertGreater(float(index[4, 4]), 2.0)
        self.assertAlmostEqual(float(index[0, 0]), 1.0, places=4)

    def test_pband_structural_index_rejects_even_window(self) -> None:
        with self.assertRaises(ValueError):
            pband_deep_structural_index(
                np.ones((5, 5), dtype=np.float32), background_window=4
            )


if __name__ == "__main__":
    unittest.main()
