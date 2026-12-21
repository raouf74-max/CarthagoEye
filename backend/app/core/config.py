from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "North Africa Remote Sensing Platform API"
    app_env: str = "development"
    database_url: str
    # Dockerized web serves on the mapped FRONTEND_PORT (15173); a native
    # `npm run dev` client uses Vite's default 5173. Both are allowed by
    # default; docker-compose.yml pins the exact origin explicitly.
    cors_origins: str = "http://localhost:15173,http://localhost:5173"
    planet_api_key: str | None = None
    capella_api_key: str | None = None
    maxar_api_key: str | None = None
    pc_sdk_subscription_key: str | None = None
    umbra_api_key: str | None = None
    pixxel_api_key: str | None = None
    synspective_api_key: str | None = None
    iceye_api_key: str | None = None
    wyvern_api_key: str | None = None
    satvu_api_key: str | None = None
    copernicus_client_id: str | None = None
    copernicus_client_secret: str | None = None
    nasa_earthdata_token: str | None = None
    jaxa_gportal_token: str | None = None
    jaxa_conae_catalog_url: str | None = None
    opentopography_api_key: str | None = None
    esa_eo_token: str | None = None
    asi_prisma_token: str | None = None

    # Windows desktop bridge (silent subsurface runners: Surfer / SNAP / QGIS).
    # Inside Docker the host bridge is reachable at host.docker.internal; when
    # the backend runs natively on Windows the client falls back to 127.0.0.1.
    desktop_bridge_url: str = "http://host.docker.internal:8765"
    runner_bridge_token: str | None = None
    runner_workspaces_dir: str | None = None

    model_config = SettingsConfigDict(
        case_sensitive=False,
        env_file=Path(__file__).resolve().parents[3] / ".env",
        extra="ignore",
    )

    @property
    def cors_origin_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def runner_workspaces_path(self) -> Path:
        """Shared job workspaces, visible to both the container and the host bridge."""
        if self.runner_workspaces_dir:
            return Path(self.runner_workspaces_dir)
        return Path(__file__).resolve().parents[3] / "workspaces" / "runners"


settings = Settings()
