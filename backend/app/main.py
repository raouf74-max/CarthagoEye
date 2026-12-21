from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.routes.analysis import router as analysis_router
from app.api.routes.catalog import router as catalog_router
from app.api.routes.health import router as health_router
from app.api.routes.runners import router as runners_router
from app.core.config import settings

app = FastAPI(title=settings.app_name, version="0.1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
    expose_headers=[
        "Content-Disposition",
        "X-Analysis-Statistics",
        "X-Analysis-Formula",
        "X-Analysis-Units",
        "X-Geo-Bounds",
        "X-Output-CRS",
        "X-Image-Width",
        "X-Image-Height",
    ],
)

app.include_router(health_router, prefix="/api/v1")
app.include_router(catalog_router, prefix="/api/v1")
app.include_router(analysis_router, prefix="/api/v1")
# Runner routes own their full "/api/runners" prefix (strict awaiting_permission gate).
app.include_router(runners_router)
