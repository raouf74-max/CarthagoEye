# CarthagoEye

**CarthagoEye** منصة المسح الفيزيائي والأثري عبر الأقمار الصناعية لشمال أفريقيا. تتصل بكتالوجات STAC العامة وواجهات البحث التجارية الموثقة، وتنفذ مؤشرات طيفية ورادارية وحرارية على نوافذ من أصول COG حقيقية. النتائج مؤشرات استكشافية وليست إثباتاً لوجود بنية مدفونة أو موقع أثري.

## Architectural Decisions

- **Frontend — React + TypeScript + Vite + MapLibre GL JS:** مساحة GIS للباحث مع خريطة أساس من OpenStreetMap، رسم GeoJSON، استدعاء STAC/analysis، وعرض GeoTIFF باستخدام `geotiff` و`proj4`. تعرض الواجهة إسناد OSM؛ يجب الالتزام بسياسة خوادم tiles وشروط المصدر عند النشر.
- **Backend — Python + FastAPI:** واجهة REST موثقة تلقائياً، تستخدم `pystac-client` وواجهات HTTP موثقة للبحث المكاني والزمني، مع فصل بيانات الاعتماد عن الواجهة.
- **Spatial DB — PostgreSQL + PostGIS:** تخزين واستعلام مكاني قياسي للحدود ومناطق الدراسة والنتائج الوصفية، مع دعم نظم الإحداثيات والتحويلات المكانية. لا تُخزن rasters الكبيرة داخل قاعدة البيانات افتراضياً.
- **Cloud Processing — قراءة COG بنوافذ مكانية داخل خدمة Python، مع Google Earth Engine اختيارياً:** تستخدم المعالجة الحالية Rasterio/GDAL لقراءة نافذة محدودة من COG عبر HTTP Range أو S3، ثم تعيد إسقاطها وقصها إلى مضلع الدراسة دون تنزيل المشهد كاملاً. يمكن إضافة Earth Engine عبر واجهته الرسمية لمعالجة أوسع؛ يتطلب مشروعاً ومصادقة وصلاحيات مناسبة.

الاتصال الحالي يقتصر على بحث metadata في كتالوجات Earth Search وMicrosoft Planetary Computer، وعلى نقاط البحث الموثقة لدى Planet وCapella وMaxar/Vantor عند تهيئة مفاتيح صالحة. لا يعني ظهور عنصر أن المستخدم يملك حق تنزيل الأصل أو أن كل أصل COG. LiDAR وSAR وTIR وNDVI ليست مصادر موحدة بحد ذاتها؛ الإتاحة والدقة والترخيص تتوقف على المنتج والمستشعر ومصدر البيانات. لا تُعد نتائج المؤشرات الطيفية دليلاً أثرياً دون تحقق ميداني وسياق علمي.

## Repository structure

```text
.
├── backend/
│   ├── app/
│   │   ├── __init__.py
│   │   ├── api/
│   │   │   ├── __init__.py
│   │   │   └── routes/
│   │   │       ├── __init__.py
│   │   │       ├── analysis.py
│   │   │       ├── catalog.py
│   │   │       ├── health.py
│   │   │       └── runners.py
│   │   ├── core/
│   │   │   ├── __init__.py
│   │   │   ├── config.py
│   │   │   └── geojson.py
│   │   ├── processing/
│   │   │   ├── __init__.py
│   │   │   ├── archaeo_filters.py
│   │   │   ├── geophysical_filters.py
│   │   │   ├── point_inspection.py
│   │   │   └── raster_pipeline.py
│   │   ├── runners/
│   │   │   ├── __init__.py
│   │   │   ├── bridge_client.py
│   │   │   └── jobs.py
│   │   ├── services/
│   │   │   ├── __init__.py
│   │   │   ├── commercial_connectors.py
│   │   │   ├── copernicus_dem.py
│   │   │   └── stac_client.py
│   │   └── main.py
│   ├── tests/
│   │   ├── test_archaeo_filters.py
│   │   ├── test_geophysical_filters.py
│   │   ├── test_point_inspection.py
│   │   ├── test_raster_pipeline.py
│   │   └── test_runners_routes.py
│   ├── Dockerfile
│   ├── requirements-geospatial.txt
│   └── requirements.txt
├── desktop_bridge/
│   ├── bridge_server.py
│   ├── qgis_runner.py
│   ├── runner_common.py
│   ├── snap_runner.py
│   ├── surfer_pipeline.py
│   ├── surfer_runner.py
│   ├── tests/
│   │   └── test_runners.py
│   └── requirements.txt
├── docs/
│   └── data-sources.md
├── frontend/
│   ├── src/
│   │   ├── components/
│   │   │   └── Subsurface3DViewer.tsx
│   │   ├── App.tsx
│   │   ├── api.ts
│   │   ├── geoTiffRenderer.ts
│   │   ├── main.tsx
│   │   ├── runnerStages.ts
│   │   └── style.css
│   ├── public/
│   │   └── favicon.svg
│   ├── Dockerfile
│   ├── index.html
│   ├── package-lock.json
│   ├── package.json
│   ├── tsconfig.json
│   └── vite.config.ts
├── scripts/
│   └── gsag_experiment.py
├── start-bridge.bat
├── start-carthago.bat
├── stop-carthago.bat
├── .env.example
├── .gitignore
└── docker-compose.yml
```

## Local development

Requirements: Docker Compose v2. Create local configuration and start the services:

```powershell
Copy-Item .env.example .env
docker compose up --build
```

Edit `.env` before startup to replace the local database password and, only when authorized by the provider, add commercial/API credentials:

```dotenv
PLANET_API_KEY=
CAPELLA_API_KEY=
MAXAR_API_KEY=
PC_SDK_SUBSCRIPTION_KEY=
```

Keep these values server-side; never put credentials in frontend variables because Vite variables prefixed with `VITE_` are public in browser assets. After changing API credentials while containers are running, recreate the API service with `docker compose up -d --force-recreate api`.

The API health endpoint is `http://localhost:18000/api/v1/health`; the web client is `http://localhost:15173`. PostGIS is exposed on `localhost:15432` for local development. Change `POSTGRES_PORT`, `API_PORT`, or `FRONTEND_PORT` in `.env` if you prefer other available ports. The example database password is for local development only; replace it before sharing or deploying. Never commit `.env`.

On Windows, `start-carthago.bat` starts Compose, waits four seconds, and opens the web client. If `.env` is absent, it uses `.env.example` for local-only defaults without creating or overwriting `.env`. `stop-carthago.bat` runs Compose down; it stops containers but preserves the PostGIS volume. Desktop shortcuts target these project-local scripts.

The initial health endpoint confirms the API process is serving requests; it does not yet test database connectivity. Add authentication, authorization, migrations, observability, durable object storage, and production secrets management before deployment.

The API image installs pinned NumPy, SciPy, Rasterio, and pyproj dependencies because the analysis route uses them. `requirements-geospatial.txt` holds the optional Earth Engine client; use its official authentication flow for your authorized project. Native setups on other operating systems or Python versions may require a compatible GDAL/Rasterio build.

## Windows desktop bridge

The optional `desktop_bridge` runs outside Docker on Windows. Install Python 3.14, then run `start-bridge.bat` from the project root; it creates a private virtual environment and installs the pinned NumPy, pywin32, and Rasterio dependencies on first launch. Keep its console open while using the desktop buttons. Golden Software Surfer, ESA SNAP 14, and QGIS 3.44 LTR are separate desktop applications and must already be installed on that Windows machine; the bridge auto-detects them (Surfer COM registration, `gpt.exe`, `qgis_process.exe`) or accepts `SNAP_GPT_EXE` / `QGIS_PROCESS_EXE` overrides.

The service binds only to `127.0.0.1:8765`, accepts requests only from the local web-app origins on ports 15173 or 5173, rejects other Host/Origin values, and limits uploads to 64 MiB and 16 million pixels. It accepts a single-band projected GeoTIFF in a metre-based EPSG CRS, with a north-up, unrotated grid. The browser sends the current analysis GeoTIFF directly; the bridge does not fetch or fabricate satellite data. Generated files are saved under `%LOCALAPPDATA%\CarthagoEye\exports`.

For Surfer, GDAL's [GSAG driver](https://gdal.org/en/stable/drivers/raster/gsag.html) creates a Surfer ASCII grid and a WKT projection sidecar; the COM automation creates a contour map with `Shapes.AddContourMap` and a surface with the documented `Shapes.AddSurface` method (not `AddSurfaceMap`). The installed Surfer version must register `Surfer.Application` and expose these COM members.

### Silent subsurface runners (Surfer / SNAP / QGIS)

The bridge also exposes three independent silent headless subsurface runners, focused on subsurface analysis including high-conductivity metallic target detection. The Dockerized backend never launches desktop software itself: it stages jobs in the shared `workspaces/` volume and forwards them to the bridge over HTTP (`DESKTOP_BRIDGE_URL`, default `http://host.docker.internal:8765`; a native Windows backend falls back to `http://127.0.0.1:8765`).

- `GET /api/v1/runners/status` (bridge) / `GET /api/runners/status` (backend): per-engine detection.
- `POST /api/v1/runners/{engine}/prepare` and `POST /api/runners/{engine}/prepare`: stage a job; it enters the strict `awaiting_permission` state. Nothing runs at this point.
- `POST /api/v1/runners/{engine}/execute` and `POST /api/runners/{engine}/execute`: the only path into execution, allowed exactly once per job and only while `awaiting_permission`; any other state is rejected with 409.

Engines (`engine` in `["surfer", "snap", "qgis"]`):

1. **surfer** — silent COM automation (`Visible = False`) producing five sequential subsurface stages (`Sanitized`, `Residual`, `1VD`, `Tilt`, `Metallic Spike`) as native DSAA `.grd` files, plus a standalone JSON/HTML report.
2. **snap** — silent `gpt.exe` batch (`Read -> Speckle-Filter -> LinearToFromdB -> Write`, `-nosnapshot`, `CREATE_NO_WINDOW`) with metallic spike isolation on the dB residual, plus a standalone report.
3. **qgis** — silent `qgis_process run native:highpass` for subsurface local anomaly isolation plus metallic spike isolation, plus a standalone report.

All runner subprocesses are launched with `CREATE_NO_WINDOW` and no shell; `RUNNER_BRIDGE_TOKEN` (optional) gates the runner endpoints with an `X-Bridge-Token` header.

If the bridge is not running, start `start-bridge.bat` and use **إعادة فحص الجسر المحلي** in the web panel. If the bridge or target application is unavailable, download **GeoTIFF الأصلي** and import that real analysis layer manually. The API accepts only local web origins; remote-hosted web apps are not allowed by default. Local outputs, virtual environments, and generated grid files are excluded from Git.

## Phase 2 catalog API

`POST /api/v1/catalog/search` queries one real public STAC catalog per request. `catalog` is `earth_search` (default) or `planetary_computer`; `dataset` is `sentinel-1`, `sentinel-2` (default), or `landsat`. Send exactly one of `bbox` (WGS 84 `[west, south, east, north]`) or a GeoJSON Polygon/MultiPolygon `geometry`, plus ISO dates. `max_cloud_cover` is a percentage from 0 to 100 and applies to optical imagery, not Sentinel-1 SAR. The response includes source metadata, asset metadata, and a `cog_urls` map only for assets whose STAC media type declares Cloud-Optimized GeoTIFF.

Example request for a real Earth Search Sentinel-2 query:

```json
{
  "catalog": "earth_search",
  "dataset": "sentinel-2",
  "bbox": [10.0, 35.0, 11.0, 36.0],
  "start_date": "2025-01-01",
  "end_date": "2025-01-10",
  "max_cloud_cover": 30,
  "limit": 5
}
```

Commercial discovery uses `POST /api/v1/catalog/commercial/{planet|capella|maxar}/search` with the same area/date fields. Configure `PLANET_API_KEY`, `CAPELLA_API_KEY`, or `MAXAR_API_KEY` in the untracked server-side `.env`; missing keys return HTTP 401 and upstream credential rejection returns HTTP 401/403. The connectors use provider-documented search endpoints and auth schemes; commercial access still requires valid account entitlements. Capella's documented catalog collection is `capella-geo`; its catalog API does not document a cloud-cover filter. Maxar's current developer portal is branded Vantor Hub, while its documented Discovery endpoint remains under `api.maxar.com`.

Planetary Computer signs returned asset URLs through its official signing library. Some collections, including Sentinel-1 RTC, require a Planetary Computer account/subscription key; set `PC_SDK_SUBSCRIPTION_KEY` if the catalog reports an access/signing failure. Signed asset URLs are temporary credentials, so responses set `Cache-Control: no-store`; do not log or publish those URLs.

## Phase 3 raster analysis

`POST /api/v1/analysis/run` accepts a WGS 84 GeoJSON Polygon/MultiPolygon, a filter, a target pixel size in metres, and one to four real COG assets. It returns a single-band float32 GeoTIFF with its CRS/transform, NaN nodata outside the exact polygon, and statistics in `X-Analysis-Statistics`. The API explicitly exposes the required analysis metadata headers to configured browser origins through CORS. The spatial window is read from the remote source, aligned to a local UTM grid, and masked to polygon pixel centres; output is limited to 8,000,000 result pixels and 16,000,000 source-window pixels. The API processes one raster request at a time and returns HTTP 429 while another is active. Only HTTPS COGs on verified Earth Search/Planetary Computer storage hosts and public S3 assets from configured USGS Landsat/Earth Search buckets are accepted. Temporary Planetary Computer signed URLs must be used promptly.

Each asset requires `href`, a one-based `band_index` (default 1), `scale`, `offset`, and correct `input_units`; `nodata` can be passed from STAC `raster:bands`. Use the asset's `band_metadata` from `/api/v1/catalog/search` for calibration. Earth Search Sentinel-2 uses `red` (B04), `nir` (B08), `swir16` (SWIR1/B11), and `swir22` (SWIR2/B12); the analysis request's asset-map keys are `red`, `nir`, `swir1`, and `swir2`. Its Sentinel-2 L2A metadata includes the reflectance scale/offset and nodata values. The output grid should normally use at least the coarsest input resolution (for example 20 m when using Sentinel-2 SWIR bands).

Available filters are `ferrous_minerals_ratio` (SWIR1/NIR), `clay_minerals_ratio` (SWIR1/SWIR2), `savi` (surface-reflectance SAVI, default L=0.5), `sar_vv_vh_ratio` (Lee-filtered VV/VH), and `brightness_temperature` (Planck equation from at-sensor thermal radiance). SAR input must already be radiometrically calibrated to linear power or dB; declare those units accurately, and provide optional per-band `noise_variance` in linear-power units. The Lee filter otherwise estimates a noise floor from the lower decile of local variance. Earth Search's Sentinel-1 GRD measurement assets are not the calibrated RTC gamma-naught product and are rejected; use an authorized Sentinel-1 RTC COG. Thermal input must be raw thermal DN whose scale/offset yield at-sensor radiance, plus the scene-specific K1/K2 constants; do not use a Landsat Level-2 `ST_B10` surface-temperature band as radiance.

| Filter | Input/calibration | Scientific limitation |
|---|---|---|
| Ferrous Minerals Ratio (SWIR1/NIR) | Calibrated surface reflectance in SWIR1 and NIR | A surface spectral ratio only; it cannot identify buried metal or distinguish war materiel from naturally occurring minerals, soil moisture, or surface materials. |
| Clay Minerals Ratio (SWIR1/SWIR2) | Calibrated surface reflectance in both SWIR bands | Indicates surface spectral differences, not clay objects, adobe, pottery, or buried walls; geology, soil moisture, and mixed pixels affect the response. |
| SAVI | Calibrated red and NIR surface reflectance; documented L parameter | Measures vegetation/soil-adjusted surface response. It is not a direct measure of subsurface moisture or proof of buried structures. |
| SAR Lee + VV/VH | Radiometrically calibrated Sentinel-1 RTC Gamma-naught; verified linear-power or dB units | Lee filtering reduces speckle; VV/VH remains sensitive to roughness, moisture, incidence geometry, and land cover. Sentinel-1 C-band is not ground-penetrating radar and does not reliably see through sand to locate archaeology. |
| Brightness Temperature (TIR) | At-sensor thermal radiance from appropriate Level-1 data and scene-specific K1/K2 | Brightness temperature alone is not thermal inertia or a buried-object detector; emissivity, atmosphere, acquisition time, and surface conditions affect it. Landsat Level-2 `ST_B10` is surface temperature, not the radiance input this filter requires. |

These are screening layers, not validated archaeological detectors. No filter can establish a buried object from these inputs alone. Interpret candidates with acquisition/calibration metadata, multi-temporal context, geological and archaeological expertise, and field validation where lawful.

On PowerShell, run deterministic filter tests from the repository root with `$env:PYTHONPATH='backend'; python -m unittest discover -s backend/tests`. Exercise the analysis endpoint against an actual COG returned by the catalog route; the service does not generate synthetic imagery.

## Data access and responsible use

- Use documented STAC API and OGC interfaces where provided; verify collection metadata, spatial/temporal coverage, resolution, licensing, and attribution before use.
- Google Earth Engine requires its official account/project authorization flow; do not place service-account keys in the repository or browser bundle.
- Commercial imagery providers (including Maxar, Planet, and Capella Space) require provider-approved access and may incur costs. Configure credentials server-side only after reviewing the provider's current documentation and contract.
- Archaeological coordinates and sensitive cultural heritage data should be access-controlled and generalized where disclosure could put sites at risk. Follow applicable national laws, permits, data licenses, and research ethics.

See [docs/data-sources.md](docs/data-sources.md) for the verified source endpoints, collection IDs, and authentication methods.

## Phase 4 researcher GIS workspace

The web app defaults to a real OpenStreetMap raster basemap centered on North Africa, with visible attribution. Draw a Polygon by clicking map vertices, finish it from the side panel, or paste a WGS 84 GeoJSON Polygon/MultiPolygon. Catalog searches post to the public STAC or documented commercial endpoints and show returned item metadata; commercial credentials stay in the backend `.env`, and missing/invalid credentials appear as provider errors.

Selecting a scene exposes its reported bands and calibration metadata. Analysis submits the selected COG hrefs and researcher-verified scale/offset/unit values to `POST /api/v1/analysis/run`; unknown calibration values remain blank rather than being guessed. The backend returns a GeoTIFF that the browser reads with `geotiff`, reprojects its UTM corners with `proj4`, and displays with a Viridis-style ramp normalized to the result's sampled 2nd–98th percentile. The opacity control only affects the display layer; the downloaded GeoTIFF remains unchanged. Export the drawn study boundary as GeoJSON or download the original analysis GeoTIFF.

The current analysis endpoint intentionally does not process commercial-provider assets, raw Earth Search Sentinel-1 GRD as RTC, or Landsat Level-2 surface temperature as at-sensor radiance. The UI disables or explains these unsupported cases instead of presenting misleading results. Sentinel-1 RTC access/calibration and thermal Level-1 radiance/K1/K2 require product-specific authorization and metadata.

## Phase 5 terrain and point inspection

With an analysis GeoTIFF visible, clicking the map posts the current real GeoTIFF and clicked WGS 84 coordinates to `POST /api/v1/analysis/inspect-point`. The API reads the clicked raster pixel and a bounded 5×5 window, excludes the center pixel when computing the surrounding mean and sample standard deviation, and returns a local Z-score only when enough valid neighbors and nonzero variance exist. The uploaded file is limited to 64 MiB and is processed in memory; no analysis layer is retained by this endpoint.

The point response also reads the actual `cop-dem-glo-30` item from the Microsoft Planetary Computer STAC API and returns the sampled elevation plus STAC item ID, unit, license and any vertical reference declared by the COG. `POST /api/v1/analysis/elevation-grid` searches the same real collection for a requested WGS 84 polygon, mosaics the source COG pixels onto a 30 m UTM grid, and returns temporary Terrarium terrain tiles and a GeoTIFF download link. The grid is limited to 2,000,000 pixels, served from a local cache for up to 30 minutes, and may be requested again after expiry. `cop-dem-glo-30` is described as a **digital surface model (DSM)**, not a bare-earth terrain model; buildings and vegetation can affect samples. The service reports the collection's current STAC license and does not infer a vertical datum when the COG metadata does not declare one. Review the current source terms before reuse or redistribution.

The 3D terrain surface uses those real elevation tiles. The analysis layer's extrusions are a **display-only visualization**: absolute Z-score multiplied by 30 m and capped at 120 m. That scale is not measured feature height, burial depth, or archaeological evidence. Point elevations and spectral/radar/thermal pixel values are reported as measured raster quantities; none is interpreted as subsurface depth.

## GitHub setup and publishing

The configured destination is the private repository [`raouf74-max/CarthagoEye`](https://github.com/raouf74-max/CarthagoEye). From the project root, the initial setup and push commands are:

```powershell
gh auth login
git init -b main
git add .
git status
git commit -m "Initial production release of CarthagoEye platform"
git remote add origin https://github.com/raouf74-max/CarthagoEye.git
git push -u origin main
```

Before staging, create `.env` from `.env.example`, replace the local database password, and verify `git status` does not list `.env`, credentials, signed asset URLs, or sensitive archaeological coordinates. `.gitignore` excludes `.env`, generated rasters, local data, dependencies, caches, and temporary browser-test artifacts; do not override these exclusions for secrets or protected site data.
