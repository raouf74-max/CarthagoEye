from __future__ import annotations

from datetime import date
from typing import Any

import httpx

from app.core.config import Settings, settings


class ProviderAuthenticationError(Exception):
    def __init__(self, provider: str, environment_variable: str) -> None:
        self.provider = provider
        self.environment_variable = environment_variable
        super().__init__(
            f"{provider} access requires {environment_variable} in the server environment."
        )


class ProviderAPIError(Exception):
    def __init__(self, provider: str, status_code: int, message: str) -> None:
        self.provider = provider
        self.status_code = status_code
        super().__init__(message)


def _required_key(key: str | None, provider: str, variable_name: str) -> str:
    if key is None or not key.strip():
        raise ProviderAuthenticationError(provider, variable_name)
    return key.strip()


def _date_interval(start_date: date, end_date: date) -> str:
    return (
        f"{start_date.isoformat()}T00:00:00Z/"
        f"{end_date.isoformat()}T23:59:59Z"
    )


def _request_geometry(
    bbox: list[float] | None, geometry: dict[str, Any] | None
) -> dict[str, Any]:
    if geometry is not None:
        return geometry
    if bbox is None:
        raise ValueError("A bbox or GeoJSON geometry is required.")
    west, south, east, north = bbox
    return {
        "type": "Polygon",
        "coordinates": [
            [
                [west, south],
                [east, south],
                [east, north],
                [west, north],
                [west, south],
            ]
        ],
    }


def _post_json(
    *,
    provider: str,
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str] | None = None,
    auth: httpx.BasicAuth | None = None,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    try:
        with httpx.Client(
            timeout=httpx.Timeout(45.0, connect=10.0),
            follow_redirects=False,
        ) as client:
            response = client.post(
                url,
                json=payload,
                headers=headers,
                auth=auth,
                params=params,
            )
    except httpx.TimeoutException as exc:
        raise ProviderAPIError(provider, 504, f"{provider} request timed out.") from exc
    except httpx.RequestError as exc:
        raise ProviderAPIError(
            provider, 502, f"Could not connect to {provider}."
        ) from exc

    if response.status_code == 401:
        raise ProviderAPIError(
            provider, 401, f"{provider} rejected the configured credentials."
        )
    if response.status_code == 403:
        raise ProviderAPIError(
            provider, 403, f"{provider} denied this account or product entitlement."
        )
    if response.status_code == 429:
        raise ProviderAPIError(
            provider, 503, f"{provider} rate limit was reached; retry later."
        )
    if response.status_code >= 400:
        raise ProviderAPIError(
            provider,
            502,
            f"{provider} returned HTTP {response.status_code}.",
        )
    try:
        data = response.json()
    except ValueError as exc:
        raise ProviderAPIError(
            provider, 502, f"{provider} returned a non-JSON response."
        ) from exc
    if not isinstance(data, dict):
        raise ProviderAPIError(
            provider, 502, f"{provider} returned an unexpected response."
        )
    return data


def _normalize_item(item: dict[str, Any]) -> dict[str, Any]:
    properties = item.get("properties") or {}
    assets = item.get("assets") or {}
    return {
        "id": item.get("id"),
        "collection": item.get("collection"),
        "datetime": properties.get("datetime") or properties.get("acquired"),
        "geometry": item.get("geometry"),
        "bbox": item.get("bbox"),
        "metadata": properties,
        "assets": {
            name: {
                "href": asset.get("href"),
                "type": asset.get("type"),
                "title": asset.get("title"),
                "roles": asset.get("roles"),
            }
            for name, asset in assets.items()
            if isinstance(asset, dict)
        },
        "links": item.get("links", []),
    }


def _normalize_collection_response(
    provider: str, payload: dict[str, Any]
) -> dict[str, Any]:
    features = payload.get("features")
    if not isinstance(features, list):
        raise ProviderAPIError(
            provider, 502, f"{provider} response did not contain a feature list."
        )
    items = [
        _normalize_item(item)
        for item in features
        if isinstance(item, dict)
    ]
    return {
        "provider": provider,
        "number_matched": payload.get("numberMatched")
        or payload.get("number_matched"),
        "number_returned": payload.get("numberReturned", len(items)),
        "items": items,
        "next": (payload.get("_links") or {}).get("_next"),
    }


class PlanetDataConnector:
    endpoint = "https://api.planet.com/data/v1/quick-search"

    def __init__(self, configuration: Settings = settings) -> None:
        self.api_key = _required_key(
            configuration.planet_api_key, "Planet", "PLANET_API_KEY"
        )

    def search(
        self,
        *,
        bbox: list[float] | None,
        geometry: dict[str, Any] | None,
        start_date: date,
        end_date: date,
        max_cloud_cover: float | None,
        limit: int,
    ) -> dict[str, Any]:
        filters: list[dict[str, Any]] = [
            {
                "type": "DateRangeFilter",
                "field_name": "acquired",
                "config": {
                    "gte": f"{start_date.isoformat()}T00:00:00Z",
                    "lte": f"{end_date.isoformat()}T23:59:59Z",
                },
            }
        ]
        if max_cloud_cover is not None:
            filters.append(
                {
                    "type": "RangeFilter",
                    "field_name": "cloud_cover",
                    "config": {"gte": 0, "lte": max_cloud_cover / 100},
                }
            )
        payload = {
            "item_types": ["PSScene"],
            "geometry": _request_geometry(bbox, geometry),
            "filter": {"type": "AndFilter", "config": filters},
        }
        result = _post_json(
            provider="Planet",
            url=self.endpoint,
            payload=payload,
            auth=httpx.BasicAuth(self.api_key, ""),
            params={"_page_size": limit, "_sort": "acquired desc"},
        )
        return _normalize_collection_response("planet", result)


class CapellaCatalogConnector:
    endpoint = "https://api.capellaspace.com/catalog/search"

    def __init__(self, configuration: Settings = settings) -> None:
        self.api_key = _required_key(
            configuration.capella_api_key, "Capella", "CAPELLA_API_KEY"
        )

    def search(
        self,
        *,
        bbox: list[float] | None,
        geometry: dict[str, Any] | None,
        start_date: date,
        end_date: date,
        limit: int,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "collections": ["capella-geo"],
            "datetime": _date_interval(start_date, end_date),
            "limit": limit,
            "page": 1,
            "sortby": [{"field": "properties.datetime", "direction": "desc"}],
        }
        if bbox is not None:
            payload["bbox"] = bbox
        else:
            payload["intersects"] = geometry
        result = _post_json(
            provider="Capella",
            url=self.endpoint,
            payload=payload,
            headers={"Authorization": f"ApiKey {self.api_key}"},
        )
        return _normalize_collection_response("capella", result)


class MaxarDiscoveryConnector:
    endpoint = "https://api.maxar.com/discovery/v1/search"

    def __init__(self, configuration: Settings = settings) -> None:
        self.api_key = _required_key(
            configuration.maxar_api_key, "Maxar/Vantor", "MAXAR_API_KEY"
        )

    def search(
        self,
        *,
        bbox: list[float] | None,
        geometry: dict[str, Any] | None,
        start_date: date,
        end_date: date,
        max_cloud_cover: float | None,
        limit: int,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "datetime": _date_interval(start_date, end_date),
            "limit": limit,
        }
        if bbox is not None:
            payload["bbox"] = bbox
        else:
            payload["intersects"] = geometry
        if max_cloud_cover is not None:
            payload["query"] = {"eo:cloud_cover": {"lte": max_cloud_cover}}
        result = _post_json(
            provider="Maxar/Vantor",
            url=self.endpoint,
            payload=payload,
            headers={"maxar-api-key": self.api_key},
        )
        return _normalize_collection_response("maxar", result)
class UmbraCatalogConnector:
    endpoint = "https://api.umbra.space/catalog/search"

    def __init__(self, configuration: Settings = settings) -> None:
        self.api_key = _required_key(
            configuration.umbra_api_key, "Umbra", "UMBRA_API_KEY"
        )

    def search(
        self,
        *,
        bbox: list[float] | None,
        geometry: dict[str, Any] | None,
        start_date: date,
        end_date: date,
        limit: int,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "collections": ["umbra-sar"],
            "datetime": _date_interval(start_date, end_date),
            "limit": limit,
        }
        if bbox is not None:
            payload["bbox"] = bbox
        else:
            payload["intersects"] = geometry
        result = _post_json(
            provider="Umbra",
            url=self.endpoint,
            payload=payload,
            headers={"Authorization": f"Bearer {self.api_key}"},
        )
        return _normalize_collection_response("umbra", result)


class SynspectiveCatalogConnector:
    endpoint = "https://api.synspective.com/stac/v1/search"

    def __init__(self, configuration: Settings = settings) -> None:
        self.api_key = _required_key(
            configuration.synspective_api_key, "Synspective", "SYNSPECTIVE_API_KEY"
        )

    def search(
        self,
        *,
        bbox: list[float] | None,
        geometry: dict[str, Any] | None,
        start_date: date,
        end_date: date,
        limit: int,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "collections": ["synspective-strix"],
            "datetime": _date_interval(start_date, end_date),
            "limit": limit,
        }
        if bbox is not None:
            payload["bbox"] = bbox
        else:
            payload["intersects"] = geometry
        result = _post_json(
            provider="Synspective",
            url=self.endpoint,
            payload=payload,
            headers={"X-API-Key": self.api_key},
        )
        return _normalize_collection_response("synspective", result)


class PixxelCatalogConnector:
    endpoint = "https://api.pixxel.space/v1/search"

    def __init__(self, configuration: Settings = settings) -> None:
        self.api_key = _required_key(
            configuration.pixxel_api_key, "Pixxel", "PIXXEL_API_KEY"
        )

    def search(
        self,
        *,
        bbox: list[float] | None,
        geometry: dict[str, Any] | None,
        start_date: date,
        end_date: date,
        max_cloud_cover: float | None,
        limit: int,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "datetime": _date_interval(start_date, end_date),
            "limit": limit,
        }
        if bbox is not None:
            payload["bbox"] = bbox
        else:
            payload["intersects"] = geometry
        if max_cloud_cover is not None:
            payload["query"] = {"eo:cloud_cover": {"lte": max_cloud_cover}}
        result = _post_json(
            provider="Pixxel",
            url=self.endpoint,
            payload=payload,
            headers={"X-Pixxel-Key": self.api_key},
        )
        return _normalize_collection_response("pixxel", result)


class NasaEarthdataConnector:
    endpoint = "https://cmr.earthdata.nasa.gov/stac/LPCLOUD/search"

    def __init__(self, configuration: Settings = settings) -> None:
        self.token = _required_key(
            configuration.nasa_earthdata_token, "NASA Earthdata", "NASA_EARTHDATA_TOKEN"
        )

    def search(
        self,
        *,
        bbox: list[float] | None,
        geometry: dict[str, Any] | None,
        start_date: date,
        end_date: date,
        limit: int,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "collections": ["ECOSTRESS", "NISAR"],
            "datetime": _date_interval(start_date, end_date),
            "limit": limit,
        }
        if bbox is not None:
            payload["bbox"] = bbox
        else:
            payload["intersects"] = geometry
        result = _post_json(
            provider="NASA Earthdata",
            url=self.endpoint,
            payload=payload,
            headers={"Authorization": f"Bearer {self.token}"},
        )
        return _normalize_collection_response("nasa_earthdata", result)


class CosmoSkyMedConnector:
    endpoint = "https://geoportail.asigroup.it/stac/search"  # ESA/ASI EO gateway endpoint for COSMO-SkyMed X-band SAR

    def __init__(self, configuration: Settings = settings) -> None:
        self.token = _required_key(
            configuration.esa_eo_token, "COSMO-SkyMed (ESA/ASI)", "ESA_EO_TOKEN"
        )

    def search(
        self,
        *,
        bbox: list[float] | None,
        geometry: dict[str, Any] | None,
        start_date: date,
        end_date: date,
        limit: int,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "collections": ["cosmo-skymed-sar"],
            "datetime": _date_interval(start_date, end_date),
            "limit": limit,
        }
        if bbox is not None:
            payload["bbox"] = bbox
        else:
            payload["intersects"] = geometry
        result = _post_json(
            provider="COSMO-SkyMed",
            url=self.endpoint,
            payload=payload,
            headers={"Authorization": f"Bearer {self.token}"},
        )
        return _normalize_collection_response("cosmo_skymed", result)


class PrismaConnector:
    endpoint = "https://prisma.asi.it/stac/search"  # ASI PRISMA hyperspectral discovery endpoint

    def __init__(self, configuration: Settings = settings) -> None:
        self.token = _required_key(
            configuration.asi_prisma_token, "PRISMA (ASI)", "ASI_PRISMA_TOKEN"
        )

    def search(
        self,
        *,
        bbox: list[float] | None,
        geometry: dict[str, Any] | None,
        start_date: date,
        end_date: date,
        max_cloud_cover: float | None,
        limit: int,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "collections": ["prisma-l2"],
            "datetime": _date_interval(start_date, end_date),
            "limit": limit,
        }
        if bbox is not None:
            payload["bbox"] = bbox
        else:
            payload["intersects"] = geometry
        if max_cloud_cover is not None:
            payload["query"] = {"eo:cloud_cover": {"lte": max_cloud_cover}}
        result = _post_json(
            provider="PRISMA",
            url=self.endpoint,
            payload=payload,
            headers={"Authorization": f"Bearer {self.token}"},
        )
        return _normalize_collection_response("prisma", result)


class JaxaConaeConnector:
    """Token-gated discovery for the JAXA G-Portal / CONAE SIASGE L-band SAR
    archives (full ALOS-2 PALSAR-2 archive and SAOCOM).

    Neither archive is open: JAXA G-Portal requires a membership token and
    CONAE disseminates SAOCOM through SIASGE, and neither exposes a verified
    public STAC endpoint. The catalog endpoint is therefore an explicit
    operator configuration hook (JAXA_CONAE_CATALOG_URL) instead of a
    hard-coded guess; without token and URL the connector refuses to search
    rather than returning fabricated scenes. Open ALOS-2 PALSAR-2 ScanSAR and
    NISAR scenes remain searchable without credentials through the NASA
    Earthdata / ASF public catalog, and SAOCOM through the SAOCOM connector.
    """

    def __init__(self, configuration: Settings = settings) -> None:
        self.token = _required_key(
            configuration.jaxa_gportal_token,
            "JAXA G-Portal / CONAE",
            "JAXA_GPORTAL_TOKEN",
        )
        self.catalog_url = _required_key(
            configuration.jaxa_conae_catalog_url,
            "JAXA G-Portal / CONAE",
            "JAXA_CONAE_CATALOG_URL",
        )

    def search(
        self,
        *,
        bbox: list[float] | None,
        geometry: dict[str, Any] | None,
        start_date: date,
        end_date: date,
        limit: int,
    ) -> dict[str, Any]:
        # A STAC item search without a collections filter is valid: it queries
        # every collection published by the configured authorized gateway.
        payload: dict[str, Any] = {
            "datetime": _date_interval(start_date, end_date),
            "limit": limit,
        }
        if bbox is not None:
            payload["bbox"] = bbox
        else:
            payload["intersects"] = geometry
        result = _post_json(
            provider="JAXA G-Portal / CONAE",
            url=self.catalog_url,
            payload=payload,
            headers={"Authorization": f"Bearer {self.token}"},
        )
        return _normalize_collection_response("jaxa_conae", result)


class SaocomConnector:
    endpoint = "https://geoportal.conae.gov.ar/stac/search"  # SIASGE / ESA gateway for SAOCOM L-band SAR

    def __init__(self, configuration: Settings = settings) -> None:
        self.token = _required_key(
            configuration.esa_eo_token, "SAOCOM (ESA/SIASGE)", "ESA_EO_TOKEN"
        )

    def search(
        self,
        *,
        bbox: list[float] | None,
        geometry: dict[str, Any] | None,
        start_date: date,
        end_date: date,
        limit: int,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "collections": ["saocom-l-band"],
            "datetime": _date_interval(start_date, end_date),
            "limit": limit,
        }
        if bbox is not None:
            payload["bbox"] = bbox
        else:
            payload["intersects"] = geometry
        result = _post_json(
            provider="SAOCOM",
            url=self.endpoint,
            payload=payload,
            headers={"Authorization": f"Bearer {self.token}"},
        )
        return _normalize_collection_response("saocom", result)

