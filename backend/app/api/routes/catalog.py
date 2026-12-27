from __future__ import annotations

import math
from datetime import date
from enum import Enum
from typing import Any

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.geojson import validate_geojson_geometry
from app.services.commercial_connectors import (
    CapellaCatalogConnector,
    CosmoSkyMedConnector,
    JaxaConaeConnector,
    MaxarDiscoveryConnector,
    NasaEarthdataConnector,
    PixxelCatalogConnector,
    PlanetDataConnector,
    PrismaConnector,
    ProviderAPIError,
    ProviderAuthenticationError,
    SaocomConnector,
    SynspectiveCatalogConnector,
    UmbraCatalogConnector,
)
from app.services.stac_client import (
    SUBSURFACE_SENSOR_PROFILES,
    CatalogDatasetUnavailableError,
    CatalogUpstreamError,
    search_public_catalog,
)

router = APIRouter(prefix="/catalog", tags=["catalog"])


class PublicCatalog(str, Enum):
    earth_search = "earth_search"
    planetary_computer = "planetary_computer"
    aws_open_data = "aws_open_data"
    umbra_open_data = "umbra_open_data"
    wyvern_open_data = "wyvern_open_data"
    nasa_asf = "nasa_asf"
    esa_cdse = "esa_cdse"


class SatelliteDataset(str, Enum):
    sentinel_1 = "sentinel-1"
    sentinel_2 = "sentinel-2"
    landsat = "landsat"
    emit = "emit"
    dem = "dem"
    nasadem = "nasadem"
    icesat2 = "icesat2"
    umbra_sar = "umbra-sar"
    wyvern_dragon = "wyvern-dragon"
    alos_palsar = "alos-palsar"
    alos2_palsar2 = "alos2-palsar2"
    nisar = "nisar"
    saocom = "saocom"
    biomass = "biomass"


# SAR / altimetry / DEM datasets for which a cloud-cover filter is meaningless.
NON_OPTICAL_DATASETS = {
    SatelliteDataset.sentinel_1,
    SatelliteDataset.alos_palsar,
    SatelliteDataset.alos2_palsar2,
    SatelliteDataset.nisar,
    SatelliteDataset.saocom,
    SatelliteDataset.biomass,
    SatelliteDataset.dem,
    SatelliteDataset.nasadem,
    SatelliteDataset.icesat2,
    SatelliteDataset.umbra_sar,
}


class CommercialProvider(str, Enum):
    planet = "planet"
    capella = "capella"
    maxar = "maxar"
    umbra = "umbra"
    synspective = "synspective"
    pixxel = "pixxel"
    nasa_earthdata = "nasa_earthdata"
    cosmo_skymed = "cosmo_skymed"
    prisma = "prisma"
    saocom = "saocom"
    jaxa_conae = "jaxa_conae"
    # Open Umbra SAR STAC archive. Routed through the public STAC client so the
    # frontend "Umbra Open Data" option works without a commercial API key.
    umbra_open_data = "umbra_open_data"


class AreaTimeSearch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bbox: list[float] | None = None
    geometry: dict[str, Any] | None = None
    start_date: date
    end_date: date
    max_cloud_cover: float | None = Field(default=None, ge=0, le=100)
    limit: int = Field(default=20, ge=1, le=100)

    @field_validator("bbox")
    @classmethod
    def validate_bbox(cls, bbox: list[float] | None) -> list[float] | None:
        if bbox is None:
            return None
        if len(bbox) != 4 or not all(math.isfinite(value) for value in bbox):
            raise ValueError("bbox must contain four finite WGS 84 coordinates.")
        west, south, east, north = bbox
        if not (-180 <= west < east <= 180 and -90 <= south < north <= 90):
            raise ValueError(
                "bbox must be ordered [west, south, east, north] within WGS 84 bounds."
            )
        return bbox

    @field_validator("geometry")
    @classmethod
    def validate_geojson_geometry(
        cls, geometry: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        return validate_geojson_geometry(geometry) if geometry is not None else None

    @model_validator(mode="after")
    def validate_search(self) -> AreaTimeSearch:
        if (self.bbox is None) == (self.geometry is None):
            raise ValueError("Provide exactly one of bbox or geometry.")
        if self.end_date < self.start_date:
            raise ValueError("end_date must be on or after start_date.")
        return self


class PublicCatalogSearch(AreaTimeSearch):
    catalog: PublicCatalog = PublicCatalog.earth_search
    dataset: SatelliteDataset = SatelliteDataset.sentinel_2

    @model_validator(mode="after")
    def validate_cloud_filter(self) -> PublicCatalogSearch:
        # Cloud cover is meaningless for SAR/DEM/altimetry datasets: silently
        # ignore the value instead of rejecting the request with a 422 error.
        if self.dataset in NON_OPTICAL_DATASETS:
            self.max_cloud_cover = None
        return self


@router.get("/sensor-profiles")
def get_sensor_profiles() -> dict[str, Any]:
    """Return the real sensor/polarization metadata for SAR and
    subsurface-penetrating datasets so clients map exact polarization bands."""
    return {"sensors": SUBSURFACE_SENSOR_PROFILES}


@router.post("/search")
def search_catalog(
    request: PublicCatalogSearch, response: Response
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    try:
        return search_public_catalog(
            catalog=request.catalog.value,
            dataset=request.dataset.value,
            bbox=request.bbox,
            geometry=request.geometry,
            start_date=request.start_date,
            end_date=request.end_date,
            max_cloud_cover=request.max_cloud_cover,
            limit=request.limit,
        )
    except CatalogDatasetUnavailableError as exc:
        raise HTTPException(status_code=501, detail=str(exc)) from exc
    except CatalogUpstreamError as exc:
        raise HTTPException(
            status_code=502,
            detail=(
                f"Catalog '{exc.catalog}' failed"
                + (
                    f" with upstream HTTP {exc.upstream_status}."
                    if exc.upstream_status
                    else "."
                )
            ),
        ) from exc


@router.post("/commercial/{provider}/search")
def search_commercial_catalog(
    provider: CommercialProvider,
    request: AreaTimeSearch,
    response: Response,
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    if provider == CommercialProvider.capella and request.max_cloud_cover is not None:
        raise HTTPException(
            status_code=422,
            detail="Capella SAR catalog search does not document a cloud-cover filter.",
        )
    if provider == CommercialProvider.cosmo_skymed and request.max_cloud_cover is not None:
        raise HTTPException(
            status_code=422,
            detail="COSMO-SkyMed X-band SAR catalog search does not document a cloud-cover filter.",
        )
    if provider == CommercialProvider.saocom and request.max_cloud_cover is not None:
        raise HTTPException(
            status_code=422,
            detail="SAOCOM L-band SAR catalog search does not document a cloud-cover filter.",
        )
    if provider == CommercialProvider.jaxa_conae and request.max_cloud_cover is not None:
        raise HTTPException(
            status_code=422,
            detail="JAXA G-Portal / CONAE L-band SAR catalog search does not document a cloud-cover filter.",
        )

    connectors = {
        CommercialProvider.planet: PlanetDataConnector,
        CommercialProvider.capella: CapellaCatalogConnector,
        CommercialProvider.maxar: MaxarDiscoveryConnector,
        CommercialProvider.umbra: UmbraCatalogConnector,
        CommercialProvider.synspective: SynspectiveCatalogConnector,
        CommercialProvider.pixxel: PixxelCatalogConnector,
        CommercialProvider.nasa_earthdata: NasaEarthdataConnector,
        CommercialProvider.cosmo_skymed: CosmoSkyMedConnector,
        CommercialProvider.prisma: PrismaConnector,
        CommercialProvider.saocom: SaocomConnector,
        CommercialProvider.jaxa_conae: JaxaConaeConnector,
    }
    try:
        if provider == CommercialProvider.umbra_open_data:
            # Open Umbra SAR archive: query the public STAC catalog directly
            # with the umbra-sar collection instead of the keyed commercial
            # connector. Cloud cover is meaningless for SAR, so ignore it.
            return search_public_catalog(
                catalog=CommercialProvider.umbra_open_data.value,
                dataset=SatelliteDataset.umbra_sar.value,
                bbox=request.bbox,
                geometry=request.geometry,
                start_date=request.start_date,
                end_date=request.end_date,
                max_cloud_cover=None,
                limit=request.limit,
            )
        connector = connectors[provider]()
        arguments = {
            "bbox": request.bbox,
            "geometry": request.geometry,
            "start_date": request.start_date,
            "end_date": request.end_date,
            "limit": request.limit,
        }
        if provider in {CommercialProvider.planet, CommercialProvider.maxar, CommercialProvider.pixxel, CommercialProvider.prisma}:
            return connector.search(
                **arguments, max_cloud_cover=request.max_cloud_cover
            )
        return connector.search(**arguments)
    except ProviderAuthenticationError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except ProviderAPIError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except CatalogDatasetUnavailableError as exc:
        raise HTTPException(status_code=501, detail=str(exc)) from exc
    except CatalogUpstreamError as exc:
        raise HTTPException(
            status_code=502,
            detail=(
                f"Catalog '{exc.catalog}' failed"
                + (
                    f" with upstream HTTP {exc.upstream_status}."
                    if exc.upstream_status
                    else "."
                )
            ),
        ) from exc
