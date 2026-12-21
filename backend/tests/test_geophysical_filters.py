import unittest

import numpy as np

from app.processing.geophysical_filters import (
    GEOPHYSICAL_GRID_FILTERS,
    RESIDUAL_REGIONAL_SIGMA_PIXELS,
    apply_geophysical_filter,
    first_vertical_derivative,
    residual_high_pass,
    tilt_derivative,
    total_horizontal_gradient,
)


class GeophysicalFilterContractTests(unittest.TestCase):
    def test_filter_set_matches_pipeline_contract(self) -> None:
        self.assertEqual(
            GEOPHYSICAL_GRID_FILTERS,
            {
                "first_vertical_derivative",
                "total_horizontal_gradient",
                "tilt_derivative",
                "residual_high_pass",
            },
        )
        self.assertGreater(RESIDUAL_REGIONAL_SIGMA_PIXELS, 0.0)


class FirstVerticalDerivativeTests(unittest.TestCase):
    def test_constant_field_maps_to_zero(self) -> None:
        values = np.full((16, 16), 3.5, dtype=np.float32)
        derivative = first_vertical_derivative(values, 10.0)

        np.testing.assert_allclose(derivative, 0.0, atol=1e-4)

    def test_output_dtype_and_shape(self) -> None:
        values = np.random.default_rng(7).standard_normal((24, 30)).astype(
            np.float32
        )
        derivative = first_vertical_derivative(values, 12.5)

        self.assertEqual(derivative.shape, values.shape)
        self.assertEqual(derivative.dtype, np.float32)
        self.assertTrue(np.all(np.isfinite(derivative)))


class TotalHorizontalGradientTests(unittest.TestCase):
    def test_linear_ramp_gradient_equals_true_slope(self) -> None:
        column = np.arange(32, dtype=np.float32)[None, :]
        values = np.repeat(2.0 * column, 32, axis=0)

        gradient = total_horizontal_gradient(values, 10.0)

        # d(2.0 * column)/dx with 10 m pixels is exactly 0.2 per metre and
        # the y-derivative vanishes; central differences are exact on a plane.
        np.testing.assert_allclose(gradient, 0.2, rtol=1e-6)


class TiltDerivativeTests(unittest.TestCase):
    def test_constant_field_maps_to_zero(self) -> None:
        values = np.full((16, 16), -2.25, dtype=np.float32)

        tilt = tilt_derivative(values, 10.0)

        np.testing.assert_allclose(tilt, 0.0, atol=1e-6)

    def test_anomaly_field_stays_within_quarter_turn_bounds(self) -> None:
        grid_y, grid_x = np.mgrid[0:32, 0:32].astype(np.float32)
        values = np.exp(
            -(((grid_x - 16.0) ** 2 + (grid_y - 16.0) ** 2) / 50.0)
        ).astype(np.float32)

        tilt = tilt_derivative(values, 5.0)

        self.assertTrue(np.all(np.isfinite(tilt)))
        self.assertGreaterEqual(float(np.min(tilt)), -np.pi / 2 - 1e-6)
        self.assertLessEqual(float(np.max(tilt)), np.pi / 2 + 1e-6)
        # A symmetric bump produces both polarities around its flanks.
        self.assertTrue(np.any(tilt > 0.0))
        self.assertTrue(np.any(tilt < 0.0))


class ResidualHighPassTests(unittest.TestCase):
    def test_pure_regional_slope_is_removed_in_the_interior(self) -> None:
        grid_y, grid_x = np.mgrid[0:64, 0:64].astype(np.float32)
        regional = 0.05 * grid_x + 0.02 * grid_y

        residual = residual_high_pass(regional, regional_sigma_pixels=6.0)

        # The Gaussian smoother reproduces a plane away from the borders, so
        # the residual collapses to numerical/periodic-wrap ripple that stays
        # far below the 4.4-unit regional amplitude (well under 0.5%).
        interior = residual[18:-18, 18:-18]
        np.testing.assert_allclose(interior, 0.0, atol=1e-2)
        self.assertLess(
            float(np.max(np.abs(interior))), 0.005 * float(np.ptp(regional))
        )

    def test_local_anomaly_survives_regional_subtraction(self) -> None:
        values = np.zeros((64, 64), dtype=np.float32)
        values[32, 32] = 8.0

        residual = residual_high_pass(values, regional_sigma_pixels=6.0)

        self.assertGreater(float(residual[32, 32]), 1.0)
        self.assertLess(float(np.max(np.abs(residual[8, 8]))), 1e-3)


class NoDataAndValidationTests(unittest.TestCase):
    def test_all_filters_preserve_nan_and_inf_pattern(self) -> None:
        values = np.ones((12, 12), dtype=np.float32)
        values[3, 4] = np.nan
        values[5, 5] = np.inf
        valid = np.isfinite(values)

        for name in sorted(GEOPHYSICAL_GRID_FILTERS):
            with self.subTest(filter_name=name):
                result = apply_geophysical_filter(name, values, 10.0)

                self.assertEqual(result.shape, values.shape)
                self.assertTrue(np.isnan(result[3, 4]))
                self.assertTrue(np.isnan(result[5, 5]))
                self.assertTrue(np.all(np.isfinite(result[valid])))

    def test_rejects_invalid_inputs(self) -> None:
        ones = np.ones((4, 4), dtype=np.float32)

        with self.assertRaises(ValueError):
            first_vertical_derivative(
                np.full((4, 4), np.nan, dtype=np.float32), 10.0
            )
        with self.assertRaises(ValueError):
            total_horizontal_gradient(ones, 0.0)
        with self.assertRaises(ValueError):
            residual_high_pass(ones, regional_sigma_pixels=0.0)
        with self.assertRaises(ValueError):
            apply_geophysical_filter("unknown_filter", ones, 10.0)


if __name__ == "__main__":
    unittest.main()