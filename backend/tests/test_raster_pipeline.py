import unittest

from app.processing.raster_pipeline import (
    RasterAnalysisError,
    RasterAsset,
    analyze_polygon,
    _validated_vsi_href,
)


class RasterSourceValidationTests(unittest.TestCase):
    def test_accepts_verified_https_catalog_cog_host(self) -> None:
        path, is_s3 = _validated_vsi_href(
            "https://e84-earth-search-sentinel-data.s3.us-west-2.amazonaws.com/"
            "sentinel-2-c1-l2a/item/B04.tif"
        )

        self.assertTrue(path.startswith("/vsicurl/https://"))
        self.assertFalse(is_s3)

    def test_accepts_configured_public_s3_asset(self) -> None:
        path, is_s3 = _validated_vsi_href(
            "s3://sentinel-s1-l1c/GRD/scene/measurement/iw-vv.tiff"
        )

        self.assertEqual(
            path, "/vsis3/sentinel-s1-l1c/GRD/scene/measurement/iw-vv.tiff"
        )
        self.assertTrue(is_s3)

    def test_rejects_untrusted_hosts_and_non_geotiff_urls(self) -> None:
        for href in (
            "https://127.0.0.1/private.tif",
            "https://example.com/image.tif",
            "https://sentinel2l2a01.blob.core.windows.net/container/file.jp2",
            "s3://unapproved-bucket/scene/image.tif",
        ):
            with self.subTest(href=href), self.assertRaises(RasterAnalysisError):
                _validated_vsi_href(href)

    def test_rejects_uncalibrated_sentinel_one_grd_before_reading(self) -> None:
        assets = {
            polarization: RasterAsset(
                href=f"s3://sentinel-s1-l1c/GRD/scene/measurement/iw-{polarization}.tiff",
                band_index=1,
                scale=1,
                offset=0,
                input_units="linear_power",
            )
            for polarization in ("vv", "vh")
        }
        geometry = {
            "type": "Polygon",
            "coordinates": [
                [[10, 35], [10.01, 35], [10.01, 35.01], [10, 35.01], [10, 35]]
            ],
        }

        with self.assertRaisesRegex(RasterAnalysisError, "calibrated RTC"):
            analyze_polygon(
                filter_name="sar_vv_vh_ratio",
                assets=assets,
                geometry=geometry,
                resolution_m=10,
            )

    def test_rejects_landsat_level_two_temperature_as_radiance(self) -> None:
        geometry = {
            "type": "Polygon",
            "coordinates": [
                [[10, 35], [10.01, 35], [10.01, 35.01], [10, 35.01], [10, 35]]
            ],
        }

        with self.assertRaisesRegex(RasterAnalysisError, "surface-temperature"):
            analyze_polygon(
                filter_name="brightness_temperature",
                assets={
                    "thermal": RasterAsset(
                        href=(
                            "s3://usgs-landsat/collection02/level-2/scene/"
                            "LC08_ST_B10.TIF"
                        ),
                        band_index=1,
                        scale=0.00341802,
                        offset=149,
                        input_units="radiance_dn",
                    )
                },
                geometry=geometry,
                resolution_m=30,
                k1_constant=774.89,
                k2_constant=1321.08,
            )


if __name__ == "__main__":
    unittest.main()
