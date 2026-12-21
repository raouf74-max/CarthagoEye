from __future__ import annotations

from datetime import date
from typing import Any

import planetary_computer
import requests
from pystac import Item
from pystac_client import Client
from pystac_client.exceptions import APIError
from pystac_client.stac_api_io import StacApiIO

from app.core.config import settings

CATALOGS: dict[str, dict[str, Any]] = {
    "earth_search": {
        "url": "https://earth-search.aws.element84.com/v1",
        "collections": {
            "sentinel-1": "sentinel-1-grd",
            "sentinel-2": "sentinel-2-c1-l2a",
            "landsat": "landsat-c2-l2",
            "emit": "emit-l2a",
        },
        "sign_assets": False,
    },
    "planetary_computer": {
        "url": "https://planetarycomputer.microsoft.com/api/stac/v1",
        "collections": {
            "sentinel-1": "sentinel-1-rtc",
            "sentinel-2": "sentinel-2-l2a",
            "landsat": "landsat-c2-l2",
            "emit": "emit-l2a",
            "nasadem": "nasadem",
            "cop-dem-glo-30": "cop-dem-glo-30",
            "icesat2": "icesat2-l3a",
        },
        "sign_assets": True,
    },
    "aws_open_data": {
        "url": "https://earth-search.aws.element84.com/v1",
        "collections": {
            "sentinel-2": "sentinel-2-c1-l2a",
            "landsat": "landsat-c2-l2",
            "dem": "cop-dem-glo-30",
        },
        "sign_assets": False,
    },
    "umbra_open_data": {
        "url": "https://umbra-open-data-catalog.s3.amazonaws.com/stac/v1",
        "collections": {
            "umbra-sar": "umbra-sar-v2",
        },
        "sign_assets": False,
    },
    "wyvern_open_data": {
        "url": "https://stac.wyvern.space/v1",
        "collections": {
            "wyvern-dragon": "wyvern-dragonsat",
        },
        "sign_assets": False,
    },
    "nasa_asf": {
        # NASA Earthdata CMR STAC provider endpoint for the Alaska Satellite
        # Facility (ASF). Open metadata search for L-band subsurface-penetrating
        # SAR archives: ALOS PALSAR RTC, ALOS-2 PALSAR-2 open ScanSAR, and the
        # provisional NISAR L/S-band geocoded products. CMR STAC collection ids
        # are the CMR short names verified against the live CMR registry.
        "url": "https://cmr.earthdata.nasa.gov/stac/ASF",
        "collections": {
            "alos-palsar": "ALOS_PSR_RTC_HIGH",
            "alos2-palsar2": "ALOS2_L1_PSR2",
            "nisar": "NISAR_L2_GCOV_PROVISIONAL_V1",
        },
        "sign_assets": False,
    },
    "esa_cdse": {
        # ESA Copernicus Data Space Ecosystem (CDSE) STAC API. Search is open;
        # asset downloads use CDSE S3/OIDC credentials (see .env.example).
        "url": "https://stac.dataspace.copernicus.eu/v1",
        "collections": {
            "sentinel-1": "sentinel-1-grd",
            "sentinel-2": "sentinel-2-l2a",
        },
        "sign_assets": False,
    },
}


class CatalogDatasetUnavailableError(Exception):
    """Raised when a configured dataset has no honest public archive yet."""

    def __init__(self, dataset: str, message: str) -> None:
        self.dataset = dataset
        super().__init__(message)


# Datasets whose public archives do not exist yet. The backend refuses to
# query them instead of inventing collection ids or returning fabricated
# scenes; the API answers with an explicit "not yet publicly archived" error.
DATASETS_PENDING_PUBLIC_ARCHIVE: dict[str, str] = {
    "biomass": (
        "ESA's BIOMASS P-band SAR data is not yet publicly archived in the "
        "Copernicus Data Space STAC catalogue (no 'biomass' collection exists), "
        "so no scenes can be returned without fabricating results. The P-band "
        "structural filter remains available for authorized BIOMASS COG "
        "products once the public release occurs."
    ),
}


# Real sensor/polarization metadata for the subsurface-penetrating and SAR
# datasets, exposed through GET /catalog/sensor-profiles so the frontend band
# selector maps the exact polarization bands each sensor actually provides.
SUBSURFACE_SENSOR_PROFILES: dict[str, dict[str, Any]] = {
    "sentinel-1": {
        "frequency_band": "C",
        "center_frequency_ghz": 5.405,
        "polarizations": ["VV", "VH", "HH", "HV"],
        "subsurface_penetrating": False,
        "note": (
            "C-band backscatter is a surface observable; Sentinel-1 is not a "
            "ground-penetrating radar."
        ),
    },
    "alos-palsar": {
        "frequency_band": "L",
        "center_frequency_ghz": 1.27,
        "polarizations": ["HH", "HV"],
        "subsurface_penetrating": True,
        "note": (
            "ALOS (ALOS-1) PALSAR L-band archive (2006-2011) distributed by "
            "NASA Earthdata / ASF as Radiometric Terrain Corrected products; "
            "L-band penetration of dry sand and very dry soil reaches "
            "decimeter-to-meter scale depending on moisture and roughness."
        ),
    },
    "alos2-palsar2": {
        "frequency_band": "L",
        "center_frequency_ghz": 1.2575,
        "polarizations": ["HH", "HV"],
        "full_polarization_option": ["VV", "VH"],
        "subsurface_penetrating": True,
        "note": (
            "ALOS-2 PALSAR-2 L-band SAR at 1257.5 MHz; open-access ScanSAR "
            "collection on NASA Earthdata / ASF plus the membership-based "
            "JAXA G-Portal archive; suitable for dry-soil subsurface contrast "
            "analysis."
        ),
    },
    "nisar": {
        "frequency_band": "L/S",
        "center_frequency_ghz": None,
        "polarizations": ["HH", "HV"],
        "subsurface_penetrating": True,
        "note": (
            "NASA-ISRO dual-frequency SAR: L-band (NASA) and S-band (ISRO) "
            "channels; provisional geocoded polarimetric covariance products "
            "are hosted on NASA Earthdata / ASF; L-band penetrates dry soil "
            "and sparse vegetation to reveal subsurface structure."
        ),
    },
    "saocom": {
        "frequency_band": "L",
        "center_frequency_ghz": 1.275,
        "polarizations": ["HH", "HV", "VV", "VH"],
        "subsurface_penetrating": True,
        "note": (
            "CONAE SAOCOM-1 L-band SAR at 1275 MHz, full-polarization capable; "
            "archived in the ASI/CONAE (SIASGE) dissemination system and "
            "reached through the token-gated connector in this platform."
        ),
    },
    "biomass": {
        "frequency_band": "P",
        "center_frequency_ghz": 0.435,
        "polarizations": ["HH", "HV", "VV", "VH"],
        "subsurface_penetrating": True,
        "note": (
            "ESA BIOMASS P-band SAR (~435 MHz), full-polarization mission for "
            "forest biomass and deep subsurface penetration; public archive "
            "pending mission data release."
        ),
    },
}


class CatalogUpstreamError(Exception):
    def __init__(self, catalog: str, upstream_status: int | None = None) -> None:
        self.catalog = catalog
        self.upstream_status = upstream_status
        status_text = f" (HTTP {upstream_status})" if upstream_status else ""
        super().__init__(f"The {catalog} STAC catalog request failed{status_text}.")


def _datetime_interval(start_date: date, end_date: date) -> str:
    return (
        f"{start_date.isoformat()}T00:00:00Z/"
        f"{end_date.isoformat()}T23:59:59Z"
    )


def _is_cog(asset: Any) -> bool:
    media_type = (asset.media_type or "").lower()
    return "cloud-optimized" in media_type or "cloud_optimized" in media_type


def _serialize_item(item: Item) -> dict[str, Any]:
    assets = {
        name: {
            "href": asset.href,
            "type": asset.media_type,
            "title": asset.title,
            "roles": asset.roles,
            "is_cog": _is_cog(asset),
            "band_metadata": asset.extra_fields.get("raster:bands"),
        }
        for name, asset in item.assets.items()
    }
    return {
        "id": item.id,
        "collection": item.collection_id,
        "datetime": item.datetime.isoformat() if item.datetime else None,
        "geometry": item.geometry,
        "bbox": item.bbox,
        "metadata": item.properties,
        "assets": assets,
        "cog_urls": {
            name: asset["href"]
            for name, asset in assets.items()
            if asset["is_cog"]
        },
    }


def search_public_catalog(
    *,
    catalog: str,
    dataset: str,
    bbox: list[float] | None,
    geometry: dict[str, Any] | None,
    start_date: date,
    end_date: date,
    max_cloud_cover: float | None,
    limit: int,
) -> dict[str, Any]:
    if dataset in DATASETS_PENDING_PUBLIC_ARCHIVE:
        raise CatalogDatasetUnavailableError(
            dataset, DATASETS_PENDING_PUBLIC_ARCHIVE[dataset]
        )
    catalog_config = CATALOGS[catalog]
    collection = catalog_config["collections"].get(dataset, dataset)
    search_arguments: dict[str, Any] = {
        "collections": [collection],
        "datetime": _datetime_interval(start_date, end_date),
        "max_items": limit,
        "limit": limit,
    }
    if bbox is not None:
        search_arguments["bbox"] = bbox
    if geometry is not None:
        search_arguments["intersects"] = geometry
    if max_cloud_cover is not None:
        search_arguments["query"] = {"eo:cloud_cover": {"lte": max_cloud_cover}}

    io = StacApiIO(timeout=(5, 45), max_retries=2)
    try:
        client = Client.open(catalog_config["url"], stac_io=io)
        search = client.search(**search_arguments)
        items = list(search.items())
        if catalog_config["sign_assets"]:
            if settings.pc_sdk_subscription_key:
                planetary_computer.settings.set_subscription_key(
                    settings.pc_sdk_subscription_key
                )
            for item in items:
                planetary_computer.sign_inplace(item)
    except APIError as exc:
        raise CatalogUpstreamError(
            catalog, getattr(exc, "status_code", None)
        ) from exc
    except requests.RequestException as exc:
        response = getattr(exc, "response", None)
        raise CatalogUpstreamError(
            catalog, response.status_code if response is not None else None
        ) from exc
    except (ValueError, KeyError) as exc:
        raise CatalogUpstreamError(catalog) from exc

    serialized_items = [_serialize_item(item) for item in items]
    return {
        "catalog": catalog,
        "catalog_url": catalog_config["url"],
        "collection": collection,
        "dataset": dataset,
        "number_returned": len(serialized_items),
        "items": serialized_items,
    }
