import type { MultiPolygon, Polygon } from "geojson";

export type CatalogProvider =
  | "earth_search"
  | "planetary_computer"
  | "aws_open_data"
  | "umbra_open_data"
  | "wyvern_open_data"
  | "nasa_asf"
  | "esa_cdse"
  | "planet"
  | "capella"
  | "maxar"
  | "umbra"
  | "synspective"
  | "pixxel"
  | "nasa_earthdata"
  | "cosmo_skymed"
  | "prisma"
  | "saocom"
  | "jaxa_conae";

export type SatelliteDataset =
  | "sentinel-1"
  | "sentinel-2"
  | "landsat"
  | "emit"
  | "dem"
  | "nasadem"
  | "icesat2"
  | "umbra-sar"
  | "wyvern-dragon"
  | "alos-palsar"
  | "alos2-palsar2"
  | "nisar"
  | "saocom"
  | "biomass";

export type AnalysisFilter =
  | "ferrous_minerals_ratio"
  | "clay_minerals_ratio"
  | "savi"
  | "sar_vv_vh_ratio"
  | "brightness_temperature"
  | "lband_hh_hv_ratio"
  | "subsurface_hv_anomaly"
  | "pband_structural_index";

export type PolygonGeometry = Polygon | MultiPolygon;

export interface RasterBandMetadata {
  data_type?: string;
  nodata?: number;
  offset?: number;
  scale?: number;
  spatial_resolution?: number;
  unit?: string;
}

export interface CatalogAsset {
  href?: string;
  type?: string;
  title?: string;
  roles?: string[];
  is_cog?: boolean;
  band_metadata?: RasterBandMetadata | RasterBandMetadata[] | null;
}

export interface CatalogItem {
  id: string;
  collection?: string | null;
  datetime?: string | null;
  geometry?: PolygonGeometry | null;
  bbox?: number[] | null;
  metadata?: Record<string, unknown>;
  assets?: Record<string, CatalogAsset>;
  links?: Array<{ rel?: string; href?: string; type?: string }>;
}

export interface CatalogSearchRequest {
  provider: CatalogProvider;
  dataset: SatelliteDataset;
  geometry: PolygonGeometry;
  startDate: string;
  endDate: string;
  cloudCover: number | null;
  limit?: number;
}

export interface CatalogSearchResult {
  provider?: string;
  catalog?: string;
  collection?: string;
  number_returned?: number;
  number_matched?: number | string | null;
  items: CatalogItem[];
}

export interface AnalysisAssetInput {
  href: string;
  band_index: number;
  scale: number;
  offset: number;
  input_units: "reflectance" | "linear_power" | "decibel" | "radiance_dn";
  nodata?: number;
  noise_variance?: number;
}

export interface AnalysisRequest {
  filter: AnalysisFilter;
  geometry: PolygonGeometry;
  assets: Record<string, AnalysisAssetInput>;
  resolution_m: number;
  savi_l?: number;
  lee_window_size?: number;
  k1_constant?: number;
  k2_constant?: number;
}

export interface AnalysisStatistics {
  valid_pixel_count: number;
  min: number;
  max: number;
  mean: number;
  median: number;
  standard_deviation: number;
  robust_outlier_pixels: number;
  robust_outlier_fraction: number;
  outlier_method: string;
  lee_noise_variance_vv?: number;
  lee_noise_variance_vh?: number;
  lee_noise_variance_hh?: number;
  lee_noise_variance_hv?: number;
}

export interface AnalysisResponse {
  blob: Blob;
  statistics: AnalysisStatistics;
  formula: string;
  units: string;
  crs: string;
  bounds: [number, number, number, number];
  width: number;
  height: number;
}

export interface PointInspectionResponse {
  longitude: number;
  latitude: number;
  pixel_value: number;
  units: string;
  local_mean: number | null;
  local_standard_deviation: number | null;
  anomaly_z_score: number | null;
  neighborhood_size_pixels: number;
  valid_neighbor_pixels: number;
  z_score_method: string;
  crs: string;
  elevation_m: number;
  elevation_unit: string;
  elevation_source: string;
  /** Model kind reported by the source: "DSM" for surface models, or a
   *  subsurface/geophysical depth model when a penetrating sensor product
   *  (L-band/P-band SAR, geophysical depth grid) is integrated. */
  surface_model: string;
  vertical_reference: string;
  license: string;
  stac_item_id: string;
  scientific_note: string;
}

export interface ElevationGridResponse {
  grid_id: string;
  source: string;
  collection: string;
  /** Model kind reported by the source: "DSM" for surface models, or a
   *  subsurface/geophysical depth model when a penetrating sensor product
   *  is integrated. */
  surface_model: string;
  bounds: [number, number, number, number];
  width: number;
  height: number;
  resolution_m: number;
  elevation_unit: string;
  vertical_reference: string;
  license: string;
  scientific_note: string;
  tile_template: string;
  grid_download_url: string;
  expires_in_seconds: number;
  encoding: "terrarium";
  max_zoom: number;
}

/** The three independent silent subsurface runner engines. */
export type RunnerEngine = "surfer" | "snap" | "qgis";

export interface RunnerEngineStatus {
  engine: string;
  installed: boolean;
  detail: string;
  executable?: string | null;
}

export interface RunnerStatusResponse {
  status: string;
  service: string;
  engines: Partial<Record<RunnerEngine, RunnerEngineStatus>>;
  workspaces_dir: string;
  execution_model: string;
}

export interface RunnerPrepareResponse {
  job_id: string;
  engine: RunnerEngine;
  status: string;
  analysis_filter: string | null;
  workspaces_dir: string;
  message: string;
}

export interface RunnerSurferComResult {
  attempted?: boolean;
  ok?: boolean;
  detail?: string;
  grids_opened?: number;
  contour_maps_added?: number;
  project_saved?: boolean;
  project_file?: string | null;
}

export interface RunnerToolResult {
  executable?: string;
  exit_code?: number;
}

export interface RunnerResult {
  status?: string;
  engine?: string;
  job_id?: string;
  outputs?: string[];
  stages?: string[];
  metallic_spike_count?: number;
  reports?: { report_json?: string; report_html?: string };
  surfer_com?: RunnerSurferComResult;
  snap?: RunnerToolResult;
  qgis?: RunnerToolResult;
  workspaces_dir?: string;
}

export interface RunnerExecuteResponse {
  job_id: string;
  engine: RunnerEngine;
  status: string;
  analysis_filter: string | null;
  workspaces_dir: string;
  result: RunnerResult;
}

export const API_BASE_URL = (
  import.meta.env.VITE_API_BASE_URL ?? "http://localhost:18000"
)
  .replace(/\/+$/, "");

export function apiUrl(path: string): string {
  return `${API_BASE_URL}${path.startsWith("/") ? "" : "/"}${path}`;
}

async function responseError(response: Response): Promise<Error> {
  let detail = `HTTP ${response.status} ${response.statusText}`;
  try {
    const body: unknown = await response.json();
    if (
      typeof body === "object" &&
      body !== null &&
      "detail" in body
    ) {
      const value = (body as { detail: unknown }).detail;
      detail = typeof value === "string" ? value : JSON.stringify(value);
    }
  } catch {
    // Keep the HTTP status when the server does not return JSON.
  }
  return new Error(detail);
}

const RUNNER_ENGINES: readonly RunnerEngine[] = ["surfer", "snap", "qgis"];

const JOB_ID_PATTERN = /^[0-9a-f]{32}$/;

/** GET /api/runners/status — per-engine detection on the Windows host. */
export async function getRunnerStatus(
  signal?: AbortSignal,
): Promise<RunnerStatusResponse> {
  const response = await fetch(apiUrl("/api/runners/status"), {
    method: "GET",
    cache: "no-store",
    signal,
  });
  if (!response.ok) {
    throw await responseError(response);
  }
  const payload = (await response.json()) as RunnerStatusResponse;
  if (
    payload.status !== "ok" ||
    typeof payload.engines !== "object" ||
    payload.engines === null
  ) {
    throw new Error("استجابة حالة المشغّلات الصامتة غير صالحة.");
  }
  return payload;
}

/**
 * POST /api/runners/{engine}/prepare — stages the real analysis GeoTIFF in
 * the shared workspaces and enters the strict `awaiting_permission` state.
 * Nothing is ever launched by this call.
 */
export async function prepareRunner(
  engine: RunnerEngine,
  geoTiff: Blob,
  analysisFilter: string,
): Promise<RunnerPrepareResponse> {
  if (!RUNNER_ENGINES.includes(engine)) {
    throw new Error("محرك مشغّل غير معروف.");
  }
  const response = await fetch(apiUrl(`/api/runners/${engine}/prepare`), {
    method: "POST",
    headers: {
      "Content-Type": "application/octet-stream",
      "X-Analysis-Filter": analysisFilter,
    },
    body: geoTiff,
  });
  if (!response.ok) {
    throw await responseError(response);
  }
  const payload = (await response.json()) as RunnerPrepareResponse;
  if (
    typeof payload.job_id !== "string" ||
    !JOB_ID_PATTERN.test(payload.job_id) ||
    payload.status !== "awaiting_permission"
  ) {
    throw new Error("استجابة التجهيز لا تؤكد حالة awaiting_permission الصارمة.");
  }
  return payload;
}

/**
 * POST /api/runners/{engine}/execute — the only path into silent execution,
 * allowed exactly once per prepared job.
 */
export async function executeRunner(
  engine: RunnerEngine,
  jobId: string,
): Promise<RunnerExecuteResponse> {
  if (!RUNNER_ENGINES.includes(engine)) {
    throw new Error("محرك مشغّل غير معروف.");
  }
  const response = await fetch(apiUrl(`/api/runners/${engine}/execute`), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ job_id: jobId }),
  });
  if (!response.ok) {
    throw await responseError(response);
  }
  const payload = (await response.json()) as RunnerExecuteResponse;
  if (
    typeof payload.job_id !== "string" ||
    typeof payload.result !== "object" ||
    payload.result === null
  ) {
    throw new Error("استجابة تنفيذ المشغّل لا تحتوي نتيجة صالحة.");
  }
  return payload;
}

/** Providers whose backend contract rejects a cloud-cover filter (SAR-only). */
const NO_CLOUD_FILTER_PROVIDERS: CatalogProvider[] = [
  "capella",
  "cosmo_skymed",
  "saocom",
  "jaxa_conae",
];

/** Datasets for which a cloud-cover filter is meaningless (SAR/DEM/altimetry). */
const SAR_SEARCH_DATASETS: SatelliteDataset[] = [
  "sentinel-1",
  "alos-palsar",
  "alos2-palsar2",
  "nisar",
  "saocom",
  "biomass",
  "dem",
  "nasadem",
  "icesat2",
  "umbra-sar",
];

export async function searchCatalog(
  request: CatalogSearchRequest,
): Promise<CatalogSearchResult> {
  const isPublicCatalog =
    request.provider === "earth_search" ||
    request.provider === "planetary_computer" ||
    request.provider === "nasa_asf" ||
    request.provider === "esa_cdse";
  const path = isPublicCatalog
    ? "/api/v1/catalog/search"
    : `/api/v1/catalog/commercial/${request.provider}/search`;
  const body: Record<string, unknown> = {
    geometry: request.geometry,
    start_date: request.startDate,
    end_date: request.endDate,
    limit: request.limit ?? 10,
  };

  if (isPublicCatalog) {
    body.catalog = request.provider;
    body.dataset = request.dataset;
  }
  const cloudFilterApplies =
    !NO_CLOUD_FILTER_PROVIDERS.includes(request.provider) &&
    !(isPublicCatalog && SAR_SEARCH_DATASETS.includes(request.dataset));
  // Always send the field: null for SAR/DEM datasets so the backend simply
  // ignores it instead of failing validation.
  body.max_cloud_cover = cloudFilterApplies ? request.cloudCover : null;

  const response = await fetch(apiUrl(path), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!response.ok) {
    throw await responseError(response);
  }

  const result = (await response.json()) as CatalogSearchResult;
  if (!Array.isArray(result.items)) {
    throw new Error("استجابة الكتالوج لا تحتوي قائمة مشاهد صالحة.");
  }
  return result;
}

export async function runFullPackageAnalysis(
  request: AnalysisRequest,
): Promise<AnalysisResponse> {
  const response = await fetch(apiUrl("/api/v1/analysis/full-package"), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(request),
  });
  if (!response.ok) {
    throw await responseError(response);
  }

  const statistics = response.headers.get("X-Analysis-Statistics");
  const bounds = response.headers.get("X-Geo-Bounds");
  const width = Number(response.headers.get("X-Image-Width"));
  const height = Number(response.headers.get("X-Image-Height"));
  if (!statistics || !bounds || !Number.isFinite(width) || !Number.isFinite(height)) {
    throw new Error("استجابة التحليل المتكامل لا تحتوي بيانات GeoTIFF الوصفية المطلوبة.");
  }

  return {
    blob: await response.blob(),
    statistics: JSON.parse(statistics) as AnalysisStatistics,
    formula: response.headers.get("X-Analysis-Formula") ?? "",
    units: response.headers.get("X-Analysis-Units") ?? "",
    crs: response.headers.get("X-Output-CRS") ?? "",
    bounds: JSON.parse(bounds) as [number, number, number, number],
    width,
    height,
  };
}


export async function inspectPoint(
  longitude: number,
  latitude: number,
  analysisLayer: Blob,
): Promise<PointInspectionResponse> {
  const form = new FormData();
  form.append("lon", String(longitude));
  form.append("lat", String(latitude));
  form.append("analysis_layer", analysisLayer, "analysis-layer.tif");
  const response = await fetch(apiUrl("/api/v1/analysis/inspect-point"), {
    method: "POST",
    body: form,
  });
  if (!response.ok) {
    throw await responseError(response);
  }
  return (await response.json()) as PointInspectionResponse;
}

export async function requestElevationGrid(
  geometry: PolygonGeometry,
  resolutionM = 30,
): Promise<ElevationGridResponse> {
  const response = await fetch(apiUrl("/api/v1/analysis/elevation-grid"), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ geometry, resolution_m: resolutionM }),
  });
  if (!response.ok) {
    throw await responseError(response);
  }
  return (await response.json()) as ElevationGridResponse;
}
