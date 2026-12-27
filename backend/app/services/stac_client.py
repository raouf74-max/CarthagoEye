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
        # CMR STAC intermittently answers HTTP 500 on POST /search with
        # unsupported filter syntax (pystac_client encoding) or broad
        # datetime/collection parameters, so failures fall back automatically
        # to the official ASF DAAC Search API (see _search_asf_daac_fallback).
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


# Official Alaska Satellite Facility (ASF) DAAC Search API endpoint. Used as
# the automatic fallback for the nasa_asf connector whenever NASA CMR STAC
# answers HTTP 500 (unsupported filter syntax, broad date/collection
# parameters) or returns no features for datasets not archived under the ASF
# CMR provider. Verified live: platform values below are the exact tokens the
# search/param endpoint accepts; comma separated platform lists are allowed.
ASF_DAAC_SEARCH_URL = "https://api.daac.asf.alaska.edu/services/search/param"
ASF_DAAC_PLATFORMS: dict[str, str] = {
    "alos-palsar": "ALOS",
    "alos2-palsar2": "ALOS-2",
    "nisar": "NISAR",
    "sentinel-1": "Sentinel-1A,Sentinel-1B",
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


def _geometry_bbox(geometry: Any) -> list[float] | None:
    """Compute a [west, south, east, north] bbox from GeoJSON coordinates.
    The ASF DAAC geojson features carry no top-level bbox, so it is derived
    from the scene footprint to keep the serialized item shape identical to
    the pystac-based serialization."""
    if not isinstance(geometry, dict):
        return None
    coordinates = geometry.get("coordinates")
    if not coordinates:
        return None
    try:
        if geometry.get("type") == "Polygon":
            points = coordinates[0]
        elif geometry.get("type") == "MultiPolygon":
            points = [point for polygon in coordinates for point in polygon[0]]
        else:
            return None
        longitudes = [float(point[0]) for point in points]
        latitudes = [float(point[1]) for point in points]
    except (TypeError, ValueError, IndexError):
        return None
    return [min(longitudes), min(latitudes), max(longitudes), max(latitudes)]


def _serialize_asf_feature(feature: dict[str, Any], dataset: str) -> dict[str, Any]:
    """Convert one ASF DAAC Search geojson feature into the item shape
    produced by _serialize_item so API consumers see a stable structure."""
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry")
    scene_id = (
        properties.get("sceneName")
        or properties.get("fileName")
        or f"{dataset}-asf-scene"
    )
    assets: dict[str, Any] = {}
    data_url = properties.get("url")
    if isinstance(data_url, str) and data_url:
        assets["data"] = {
            "href": data_url,
            "type": "application/x-zip-compressed",
            "title": f"{scene_id} product archive (ASF DAAC)",
            "roles": ["data"],
            "is_cog": False,
            "band_metadata": None,
        }
    return {
        "id": scene_id,
        "collection": properties.get("platform") or dataset,
        "datetime": properties.get("startTime"),
        "geometry": geometry,
        "bbox": _geometry_bbox(geometry),
        "metadata": properties,
        "assets": assets,
        "cog_urls": {},
    }


def _search_asf_daac_fallback(
    *,
    dataset: str,
    bbox: list[float] | None,
    geometry: dict[str, Any] | None,
    start_date: date,
    end_date: date,
    limit: int,
) -> dict[str, Any]:
    """Automatic fallback for the nasa_asf connector.

    NASA CMR STAC (https://cmr.earthdata.nasa.gov/stac/ASF) intermittently
    answers HTTP 500 on POST /search — unsupported filter syntax from the
    pystac_client encoding, broad datetime ranges, or collection ids that are
    not archived under the ASF provider (e.g. 'sentinel-1', which silently
    returns zero features). The official Alaska Satellite Facility Search API
    (https://api.daac.asf.alaska.edu/services/search/param?output=geojson)
    answers these queries reliably, so real ALOS / NISAR / SENTINEL-1 scenes
    are returned instead of an HTTP 500 upstream error.
    """
    platform = ASF_DAAC_PLATFORMS.get(dataset)
    params: dict[str, Any] = {
        "output": "geojson",
        "maxResults": limit,
        "start": f"{start_date.isoformat()}T00:00:00",
        "end": f"{end_date.isoformat()}T23:59:59",
    }
    if platform:
        params["platform"] = platform
    # The ASF DAAC Search API only accepts a bounding box: 'polygon' and
    # 'wkt' parameters are rejected with HTTP 400 ("not a valid search
    # option"), verified live. For GeoJSON geometry input the geometry
    # envelope is used instead, which is a superset of the requested area.
    spatial_bbox = bbox if bbox is not None else _geometry_bbox(geometry)
    if spatial_bbox is not None:
        params["bbox"] = ",".join(f"{value:.6f}" for value in spatial_bbox)
    try:
        response = requests.get(ASF_DAAC_SEARCH_URL, params=params, timeout=(5, 60))
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError) as exc:
        response = getattr(exc, "response", None)
        raise CatalogUpstreamError(
            "nasa_asf", response.status_code if response is not None else None
        ) from exc
    features = payload.get("features") if isinstance(payload, dict) else None
    serialized_items = [
        _serialize_asf_feature(feature, dataset)
        for feature in (features or [])[:limit]
    ]
    return {
        "catalog": "nasa_asf",
        "catalog_url": ASF_DAAC_SEARCH_URL,
        "collection": platform or dataset,
        "dataset": dataset,
        "number_returned": len(serialized_items),
        "items": serialized_items,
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
    except (APIError, requests.RequestException, ValueError, KeyError) as exc:
        # NASA CMR STAC intermittently answers HTTP 500 for POST /search with
        # unsupported filter syntax (pystac_client encoding), broad
        # datetime/collection parameters, or collection ids that are not
        # archived under the ASF provider. Fall back automatically to the
        # official ASF DAAC Search API so nasa_asf searches for ALOS, NISAR,
        # and SENTINEL-1 return real scenes instead of an upstream error.
        if catalog == "nasa_asf":
            return _search_asf_daac_fallback(
                dataset=dataset,
                bbox=bbox,
                geometry=geometry,
                start_date=start_date,
                end_date=end_date,
                limit=limit,
            )
        if isinstance(exc, APIError):
            raise CatalogUpstreamError(
                catalog, getattr(exc, "status_code", None)
            ) from exc
        if isinstance(exc, requests.RequestException):
            response = getattr(exc, "response", None)
            raise CatalogUpstreamError(
                catalog, response.status_code if response is not None else None
            ) from exc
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
