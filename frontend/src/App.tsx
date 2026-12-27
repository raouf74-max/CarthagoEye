import {
  Fragment,
  Suspense,
  lazy,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import type * as maplibregl from "maplibre-gl";
import type {
  Feature,
  FeatureCollection,
  Geometry,
  Position,
} from "geojson";
import {
  apiUrl,
  executeRunner,
  getRunnerStatus,
  inspectPoint,
  prepareRunner,
  requestElevationGrid,
  runFullPackageAnalysis,
  searchCatalog,
  type AnalysisAssetInput,
  type AnalysisFilter,
  type AnalysisResponse,
  type AnalysisStatistics,
  type CatalogAsset,
  type CatalogItem,
  type CatalogProvider,
  type ElevationGridResponse,
  type PointInspectionResponse,
  type PolygonGeometry,
  type RasterBandMetadata,
  type RunnerEngine,
  type RunnerExecuteResponse,
  type RunnerPrepareResponse,
  type RunnerStatusResponse,
  type SatelliteDataset,
} from "./api";
import {
  createAnomalyExtrusions,
  renderGeoTiff,
  renderValuesToPngBlob,
  type RenderedRaster,
} from "./geoTiffRenderer";
import {
  buildStandaloneRunnerReport,
  computeQgisStages,
  computeSnapStages,
  computeSurferStages,
  readRunnerRaster,
  RUNNER_ENGINE_INFO,
  type RunnerStageLayer,
} from "./runnerStages";
import type { StageRasterSource } from "./components/Subsurface3DViewer";

const RUNNER_ENGINES: readonly RunnerEngine[] = ["surfer", "snap", "qgis"];

/** The 3D subsurface viewer pulls in three.js; load it only on demand. */
const Subsurface3DViewer = lazy(() => import("./components/Subsurface3DViewer"));

type MapPosition = [number, number];

interface CalibrationValues {
  scale: string;
  offset: string;
  nodata: string;
  units: string;
  noiseVariance: string;
}

interface AssetBinding {
  role: string;
  assetName: string;
  asset: CatalogAsset;
  metadata: RasterBandMetadata | null;
}

interface DisplayedAnalysis {
  response: AnalysisResponse;
  raster: RenderedRaster;
  filter: AnalysisFilter;
}

const openProviderOptions: Array<{ value: CatalogProvider; label: string }> = [
  { value: "earth_search", label: "Earth Search · مفتوح" },
  { value: "planetary_computer", label: "Microsoft Planetary Computer · مفتوح" },
  { value: "aws_open_data", label: "AWS Open Data · مفتوح" },
  { value: "umbra_open_data", label: "Umbra Open Data · رادار SAR" },
  { value: "wyvern_open_data", label: "Wyvern Open Data · طيفي" },
  {
    value: "nasa_asf",
    label: "NASA Earthdata / ASF · مفتوح · L-band SAR (ALOS / NISAR)",
  },
  { value: "esa_cdse", label: "ESA Copernicus Data Space (CDSE) · مفتوح" },
];

const commercialProviderOptions: Array<{
  value: CatalogProvider;
  label: string;
}> = [
  { value: "planet", label: "Planet Labs · تجاري" },
  { value: "capella", label: "Capella Space · تجاري SAR" },
  { value: "maxar", label: "Maxar / Vantor · تجاري" },
  { value: "umbra", label: "Umbra Space API · تجاري SAR" },
  { value: "synspective", label: "Synspective API · تجاري InSAR" },
  { value: "pixxel", label: "Pixxel Aurora API · تجاري فائق الطيفية" },
  { value: "nasa_earthdata", label: "NASA Earthdata / NISAR · علمي" },
  { value: "cosmo_skymed", label: "COSMO-SkyMed (ESA/ASI) · رادار X-band SAR" },
  { value: "prisma", label: "PRISMA (ASI) · تصوير فائق الطيفية" },
  { value: "saocom", label: "SAOCOM (ESA/SIASGE) · رادار L-band SAR" },
  {
    value: "jaxa_conae",
    label: "JAXA G-Portal / CONAE · L-band SAR (ALOS-2) · رمز مطلوب",
  },
];

const providerOptions = [...openProviderOptions, ...commercialProviderOptions];

const datasetOptions: Array<{ value: SatelliteDataset; label: string }> = [
  { value: "sentinel-2", label: "Sentinel-2 · بصري" },
  { value: "sentinel-1", label: "Sentinel-1 · SAR" },
  { value: "landsat", label: "Landsat · بصري / حراري" },
  { value: "emit", label: "NASA EMIT · فائق الطيفية للمعادن" },
  { value: "dem", label: "Copernicus DEM GLO-30 · تضاريس" },
  { value: "nasadem", label: "NASADEM · تضاريس" },
  { value: "icesat2", label: "ICESat-2 · ليدار وارتفاعات" },
  { value: "umbra-sar", label: "Umbra SAR · رادار عالي الدقة" },
  { value: "wyvern-dragon", label: "Wyvern DragonSat · تصوير طيفي" },
  {
    value: "alos-palsar",
    label: "ALOS PALSAR · L-Band SAR (أرشيف ASF المفتوح · اختراق التربة الجافة)",
  },
  {
    value: "alos2-palsar2",
    label: "ALOS-2 PALSAR-2 · L-Band SAR (اختراق التربة الجافة)",
  },
  {
    value: "nisar",
    label: "NISAR · L/S-Band SAR (رادار اختراق باطن السطح)",
  },
  {
    value: "saocom",
    label: "SAOCOM · L-Band SAR (اختراق التربة والرطوبة العميقة)",
  },
  {
    value: "biomass",
    label: "BIOMASS · P-Band SAR (اختراق الغطاء النباتي والطبقات العميقة)",
  },
];

const filterOptions: Array<{
  value: AnalysisFilter;
  label: string;
  description: string;
  datasets: SatelliteDataset[];
}> = [
  {
    value: "ferrous_minerals_ratio",
    label: "نسبة SWIR1 / NIR",
    description:
      "مؤشر انعكاس طيفي استكشافي، وليس تحديداً معدنياً أو دليلاً على جسم مدفون.",
    datasets: ["sentinel-2", "landsat"],
  },
  {
    value: "clay_minerals_ratio",
    label: "نسبة SWIR1 / SWIR2",
    description:
      "نسبة نطاقات طيفية قد تساعد في فحص اختلاف السطح؛ لا تؤكد وجود طين أو فخار.",
    datasets: ["sentinel-2", "landsat"],
  },
  {
    value: "savi",
    label: "SAVI",
    description:
      "مؤشر نبات/تربة من الانعكاس السطحي؛ لا يكشف بنية تحت سطحية بمفرده.",
    datasets: ["sentinel-2", "landsat"],
  },
  {
    value: "sar_vv_vh_ratio",
    label: "SAR · Lee + VV/VH",
    description:
      "يتطلب Gamma-naught RTC معايراً. Sentinel-1 C-band محدود الاختراق؛ لحساب الاختراق تحت السطح تُستخدم مستشعرات L/P-band مثل NISAR وALOS-2 وBIOMASS وSAOCOM.",
    datasets: ["sentinel-1"],
  },
  {
    value: "brightness_temperature",
    label: "الحرارة الساطعة · TIR",
    description:
      "يتطلب DN حرارياً من Level-1 ومعايرة إشعاعية وثوابتي K1/K2 للمشهد.",
    datasets: ["landsat"],
  },
  {
    value: "lband_hh_hv_ratio",
    label: "L-Band · نسبة HH/HV للاختراق تحت السطح",
    description:
      "نسبة قدرة HH إلى HV بعد مرشح Lee: تكبح تأثير خشونة السطح وتبرز التباين في العزل الكهربائي للبنية تحت السطح في الأراضي الجافة والرملية. تتطلب مستشعرات L-band معايرة (ALOS PALSAR / ALOS-2 / NISAR / SAOCOM).",
    datasets: ["alos-palsar", "alos2-palsar2", "nisar", "saocom"],
  },
  {
    value: "subsurface_hv_anomaly",
    label: "شذوذ العزل الكهربائي والرطوبة تحت السطح · HV",
    description:
      "درجة شذوذ متينة (وسيط/MAD) لقوة الاستقطاب المتقاطع HV بعد مرشح Lee: ترصد الرطوبة المدفونة والشذوذات الجيولوجية والإنشائية تحت السطح. ليست تأكيداً لوجود آثار مدفونة.",
    datasets: ["alos-palsar", "alos2-palsar2", "nisar", "saocom", "biomass"],
  },
  {
    value: "pband_structural_index",
    label: "P-Band · مؤشر البنية تحت السطح العميقة",
    description:
      "قدرة HH بعد مرشح Lee مقسومة على متوسط محلي 15×15 بكسل: تطبيع للاختراق العميق يزيل اتجاهات التضاريس والغطاء النباتي ويبرز الانعكاسات البنيوية العميقة. مخصص لمستشعر BIOMASS P-band.",
    datasets: ["biomass"],
  },
];

const candidateAssets: Record<string, string[]> = {
  red: ["red", "B04", "SR_B4"],
  nir: ["nir", "B08", "SR_B5"],
  swir1: ["swir16", "B11", "SR_B6"],
  swir2: ["swir22", "B12", "SR_B7"],
  hh: ["hh", "HH"],
  hv: ["hv", "HV"],
  vv: ["vv", "VV"],
  vh: ["vh", "VH"],
  thermal: ["lwir11", "ST_B10", "B10"],
};

const requiredRoles: Record<AnalysisFilter, string[]> = {
  ferrous_minerals_ratio: ["swir1", "nir"],
  clay_minerals_ratio: ["swir1", "swir2"],
  savi: ["nir", "red"],
  sar_vv_vh_ratio: ["vv", "vh"],
  brightness_temperature: ["thermal"],
  lband_hh_hv_ratio: ["hh", "hv"],
  subsurface_hv_anomaly: ["hv"],
  pband_structural_index: ["hh"],
};

const roleLabels: Record<string, string> = {
  red: "الأحمر",
  nir: "الأشعة تحت الحمراء القريبة",
  swir1: "SWIR1",
  swir2: "SWIR2",
  hh: "استقطاب HH",
  hv: "استقطاب HV",
  vv: "استقطاب VV",
  vh: "استقطاب VH",
  thermal: "النطاق الحراري",
};

/** SAR filters whose assets must declare calibrated linear power or dB. */
const sarPowerFilters: AnalysisFilter[] = [
  "sar_vv_vh_ratio",
  "lband_hh_hv_ratio",
  "subsurface_hv_anomaly",
  "pband_structural_index",
];

function requiresSarPowerUnits(filter: AnalysisFilter): boolean {
  return sarPowerFilters.includes(filter);
}

/** SAR / DEM / altimetry datasets for which a cloud-cover filter is meaningless. */
const sarSearchDatasets: SatelliteDataset[] = [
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

/** Providers whose backend contract rejects a cloud-cover filter (SAR-only). */
const sarCloudExcludedProviders: CatalogProvider[] = [
  "capella",
  "cosmo_skymed",
  "saocom",
  "jaxa_conae",
];

/**
 * Real polarization bands each SAR / subsurface-penetrating sensor provides.
 * Mirrors the backend GET /catalog/sensor-profiles metadata so the band
 * selector only ever matches actual STAC asset polarizations (HH/HV/VV/VH).
 */
const datasetPolarizations: Partial<Record<SatelliteDataset, string[]>> = {
  "sentinel-1": ["VV", "VH"],
  "alos-palsar": ["HH", "HV"],
  "alos2-palsar2": ["HH", "HV"],
  nisar: ["HH", "HV"],
  saocom: ["HH", "HV", "VV", "VH"],
  biomass: ["HH", "HV", "VV", "VH"],
};

const initialDate = new Date();
const defaultEndDate = initialDate.toISOString().slice(0, 10);
initialDate.setUTCDate(initialDate.getUTCDate() - 30);
const defaultStartDate = initialDate.toISOString().slice(0, 10);

function emptyFeatureCollection(): FeatureCollection {
  return { type: "FeatureCollection", features: [] };
}

function getBandMetadata(asset: CatalogAsset): RasterBandMetadata | null {
  const metadata = asset.band_metadata;
  if (Array.isArray(metadata)) {
    return metadata[0] ?? null;
  }
  return metadata ?? null;
}

function resolveBindings(
  item: CatalogItem,
  filter: AnalysisFilter,
): AssetBinding[] {
  const assets = item.assets ?? {};
  return requiredRoles[filter].flatMap((role) => {
    const names = candidateAssets[role];
    const match = names.find((name) => assets[name]);
    if (!match) {
      return [];
    }
    const asset = assets[match];
    return [
      {
        role,
        assetName: match,
        asset,
        metadata: getBandMetadata(asset),
      },
    ];
  });
}

function flattenPositions(value: unknown, result: MapPosition[] = []): MapPosition[] {
  if (
    Array.isArray(value) &&
    value.length >= 2 &&
    typeof value[0] === "number" &&
    typeof value[1] === "number"
  ) {
    result.push([value[0], value[1]]);
  } else if (Array.isArray(value)) {
    value.forEach((child) => flattenPositions(child, result));
  }
  return result;
}

function makePolygonFeature(geometry: PolygonGeometry): Feature<Geometry> {
  return {
    type: "Feature",
    properties: { role: "study-area" },
    geometry,
  };
}

function updateStudySource(
  map: maplibregl.Map,
  geometry: PolygonGeometry | null,
  points: MapPosition[],
): void {
  const source = map.getSource("study-area") as maplibregl.GeoJSONSource | undefined;
  if (!source) {
    return;
  }
  const features: Feature<Geometry>[] = [];
  if (geometry) {
    features.push(makePolygonFeature(geometry));
  } else if (points.length > 0) {
    if (points.length > 1) {
      features.push({
        type: "Feature",
        properties: { role: "draft-line" },
        geometry: { type: "LineString", coordinates: points as Position[] },
      });
    }
    points.forEach((coordinates) => {
      features.push({
        type: "Feature",
        properties: { role: "draft-point" },
        geometry: { type: "Point", coordinates },
      });
    });
  }
  source.setData({ type: "FeatureCollection", features });
}

function applyFeatureCollection(
  map: maplibregl.Map,
  geometry: PolygonGeometry | null,
): void {
  const source = map.getSource("study-area") as maplibregl.GeoJSONSource | undefined;
  if (!source) {
    return;
  }
  const features = geometry ? [makePolygonFeature(geometry)] : [];
  source.setData({ type: "FeatureCollection", features });
}

function clearRasterSource(map: maplibregl.Map): void {
  if (map.getLayer("analysis-raster-layer")) {
    map.removeLayer("analysis-raster-layer");
  }
  if (map.getSource("analysis-raster")) {
    map.removeSource("analysis-raster");
  }
}

function runnerStageSourceId(engine: RunnerEngine): string {
  return `runner-stage-${engine}`;
}

function runnerStageLayerId(engine: RunnerEngine): string {
  return `runner-stage-${engine}-layer`;
}

/** Removes one engine's stage preview layer; engines never share overlays. */
function removeRunnerStageOverlay(map: maplibregl.Map, engine: RunnerEngine): void {
  const layerId = runnerStageLayerId(engine);
  const sourceId = runnerStageSourceId(engine);
  if (map.getLayer(layerId)) {
    map.removeLayer(layerId);
  }
  if (map.getSource(sourceId)) {
    map.removeSource(sourceId);
  }
}

function clearTerrainSources(map: maplibregl.Map): void {
  if (!map.isStyleLoaded()) {
    return;
  }
  map.setTerrain(null);
  if (map.getLayer("analysis-anomaly-extrusions")) {
    map.removeLayer("analysis-anomaly-extrusions");
  }
  if (map.getSource("analysis-anomaly-extrusions")) {
    map.removeSource("analysis-anomaly-extrusions");
  }
  if (map.getSource("copernicus-dem")) {
    map.removeSource("copernicus-dem");
  }
  map.setPitch(0);
}

function metadataText(value: unknown): string {
  if (typeof value === "string" || typeof value === "number") {
    return String(value);
  }
  if (Array.isArray(value)) {
    return value.join(", ");
  }
  return JSON.stringify(value);
}

function isPolygonGeometry(value: unknown): value is PolygonGeometry {
  if (typeof value !== "object" || value === null || !("type" in value)) {
    return false;
  }
  const geometryType = (value as { type: unknown }).type;
  return (
    (geometryType === "Polygon" || geometryType === "MultiPolygon") &&
    "coordinates" in value
  );
}

function getCloudCover(item: CatalogItem): string {
  const metadata = item.metadata ?? {};
  const value = metadata["eo:cloud_cover"] ?? metadata.cloud_cover;
  return typeof value === "number" ? `${value.toFixed(1)}%` : "غير متاح";
}

function isCommercial(provider: CatalogProvider): boolean {
  return (
    provider === "planet" ||
    provider === "capella" ||
    provider === "maxar" ||
    provider === "umbra" ||
    provider === "synspective" ||
    provider === "pixxel" ||
    provider === "nasa_earthdata" ||
    provider === "cosmo_skymed" ||
    provider === "prisma" ||
    provider === "saocom" ||
    provider === "jaxa_conae"
  );
}

function App() {
  const mapContainerRef = useRef<HTMLDivElement | null>(null);
  const mapRef = useRef<maplibregl.Map | null>(null);
  const mapReadyRef = useRef(false);
  const drawingRef = useRef(false);
  const drawingPointsRef = useRef<MapPosition[]>([]);
  const analysisRef = useRef<DisplayedAnalysis | null>(null);
  const inspectPointRef = useRef<(position: MapPosition) => void>(() => undefined);
  const inspectionRequestRef = useRef(0);
  const rasterObjectUrlRef = useRef<string | null>(null);
  const downloadObjectUrlRef = useRef<string | null>(null);

  const [mapReady, setMapReady] = useState(false);
  const [mapError, setMapError] = useState("");
  const [provider, setProvider] = useState<CatalogProvider>("earth_search");
  const [dataset, setDataset] = useState<SatelliteDataset>("sentinel-2");
  const [startDate, setStartDate] = useState(defaultStartDate);
  const [endDate, setEndDate] = useState(defaultEndDate);
  const [cloudCover, setCloudCover] = useState(30);
  const [geometry, setGeometry] = useState<PolygonGeometry | null>(null);
  const [manualGeoJson, setManualGeoJson] = useState("");
  const [drawingPoints, setDrawingPoints] = useState<MapPosition[]>([]);
  const [isDrawing, setIsDrawing] = useState(false);
  const [providerMessage, setProviderMessage] = useState("");
  const [items, setItems] = useState<CatalogItem[]>([]);
  const [selectedItem, setSelectedItem] = useState<CatalogItem | null>(null);
  const [filter, setFilter] = useState<AnalysisFilter>("savi");
  const [calibrations, setCalibrations] = useState<Record<string, CalibrationValues>>(
    {},
  );
  const [resolution, setResolution] = useState("20");
  const [saviL, setSaviL] = useState("0.5");
  const [k1Constant, setK1Constant] = useState("");
  const [k2Constant, setK2Constant] = useState("");
  const [opacity, setOpacity] = useState(0.82);
  const [searchBusy, setSearchBusy] = useState(false);
  const [analysisBusy, setAnalysisBusy] = useState(false);
  const [searchError, setSearchError] = useState("");
  const [analysisError, setAnalysisError] = useState("");
  const [analysis, setAnalysis] = useState<DisplayedAnalysis | null>(null);
  const [inspection, setInspection] = useState<PointInspectionResponse | null>(null);
  const [inspectionBusy, setInspectionBusy] = useState(false);
  const [inspectionError, setInspectionError] = useState("");
  const [inspectionActionMessage, setInspectionActionMessage] = useState("");
  const [elevationGrid, setElevationGrid] = useState<ElevationGridResponse | null>(
    null,
  );
  const [threeDActive, setThreeDActive] = useState(false);
  const [subsurface3DActive, setSubsurface3DActive] = useState(false);
  const [subsurface3DError, setSubsurface3DError] = useState("");
  const [terrainBusy, setTerrainBusy] = useState(false);
  const [terrainError, setTerrainError] = useState("");
  const [geometryError, setGeometryError] = useState("");
  /** Active basemap: high-resolution Esri satellite imagery by default. */
  const [basemap, setBasemap] = useState<"satellite" | "map">("satellite");

  // ---- Silent subsurface runners (Surfer / ESA SNAP 14 / QGIS 3.44 LTR) ----
  const [runnerStatus, setRunnerStatus] = useState<RunnerStatusResponse | null>(
    null,
  );
  const [runnerStatusError, setRunnerStatusError] = useState("");
  const [runnerStatusBusy, setRunnerStatusBusy] = useState(false);
  const [runnerBusyEngine, setRunnerBusyEngine] = useState<RunnerEngine | null>(
    null,
  );
  const [runnerError, setRunnerError] = useState("");
  const [runnerMessage, setRunnerMessage] = useState("");
  const [permissionRequest, setPermissionRequest] = useState<{
    engine: RunnerEngine;
    prepare: RunnerPrepareResponse;
  } | null>(null);
  /** Independent per-engine execute results; never merged across engines. */
  const [runnerResults, setRunnerResults] = useState<
    Partial<Record<RunnerEngine, RunnerExecuteResponse>>
  >({});
  const [runnerStageIndex, setRunnerStageIndex] = useState<
    Record<RunnerEngine, number>
  >({ surfer: 0, snap: 0, qgis: 0 });
  const [runnerStageCache, setRunnerStageCache] = useState<
    Partial<Record<RunnerEngine, RunnerStageLayer[]>>
  >({});
  const [runnerStageBusy, setRunnerStageBusy] = useState<RunnerEngine | null>(
    null,
  );
  const [runnerStageError, setRunnerStageError] = useState("");
  const [runner3D, setRunner3D] = useState<{
    engine: RunnerEngine;
    stageIndex: number;
  } | null>(null);
  const runnerStageUrlsRef = useRef<Partial<Record<RunnerEngine, string>>>({});
  const runnerStageCacheRef = useRef<
    Partial<Record<RunnerEngine, RunnerStageLayer[]>>
  >({});

  const loadRunnerStatus = useCallback(async () => {
    setRunnerStatusBusy(true);
    setRunnerStatusError("");
    try {
      const status = await getRunnerStatus();
      setRunnerStatus(status);
    } catch (error) {
      setRunnerStatus(null);
      setRunnerStatusError(
        error instanceof Error
          ? error.message
          : "تعذر الوصول إلى المشغّلات الصامتة عبر الخادم.",
      );
    } finally {
      setRunnerStatusBusy(false);
    }
  }, []);

  useEffect(() => {
    void loadRunnerStatus();
  }, [loadRunnerStatus]);

  const bindings = useMemo(
    () => (selectedItem ? resolveBindings(selectedItem, filter) : []),
    [selectedItem, filter],
  );
  const commercial = isCommercial(provider);
  const cloudFilterDisabled =
    (sarSearchDatasets.includes(dataset) && !commercial) ||
    sarCloudExcludedProviders.includes(provider);
  const selectedPolarizations = datasetPolarizations[dataset] ?? null;
  const thermalMetadata = selectedItem
    ? Object.entries(selectedItem.assets ?? {}).find(([name]) =>
        candidateAssets.thermal.some(
          (candidate) => candidate.toLowerCase() === name.toLowerCase(),
        ),
      )?.[1]
    : undefined;
  const thermalIsLevelTwo =
    selectedItem?.collection?.toLowerCase().includes("l2") === true ||
    getBandMetadata(thermalMetadata ?? {})?.unit?.toLowerCase() === "kelvin";
  const selectedFilterDescription =
    filterOptions.find((option) => option.value === filter)?.description ?? "";

  useEffect(() => {
    let cancelled = false;
    let initializedMap: maplibregl.Map | null = null;
    const initializeMap = async () => {
      const maplibre = await import("maplibre-gl");
      if (cancelled || !mapContainerRef.current || mapRef.current) {
        return;
      }
      const map = new maplibre.default.Map({
        container: mapContainerRef.current,
        style: {
          version: 8,
          sources: {
            esriWorldImagery: {
              type: "raster",
              tiles: [
                "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
              ],
              tileSize: 256,
              attribution: "Esri World Imagery",
              maxzoom: 19,
            },
            openstreetmap: {
              type: "raster",
              tiles: ["https://tile.openstreetmap.org/{z}/{x}/{y}.png"],
              tileSize: 256,
              attribution: "© OpenStreetMap contributors",
            },
          },
          layers: [
            {
              id: "esri-world-imagery-layer",
              type: "raster",
              source: "esriWorldImagery",
            },
            {
              id: "openstreetmap-layer",
              type: "raster",
              source: "openstreetmap",
              // OSM stays available as an option; satellite is the default.
              layout: { visibility: "none" },
            },
          ],
        },
        center: [15, 29],
        zoom: 3.8,
        minZoom: 2,
        maxZoom: 18,
        attributionControl: false,
        cooperativeGestures: true,
      });
      initializedMap = map;
      mapRef.current = map;
      map.addControl(new maplibre.default.NavigationControl(), "top-right");
      map.addControl(
        new maplibre.default.AttributionControl({ compact: true }),
        "bottom-right",
      );

      map.on("load", () => {
        if (cancelled) {
          return;
        }
        map.addSource("study-area", {
          type: "geojson",
          data: emptyFeatureCollection(),
        });
        map.addLayer({
          id: "study-area-fill",
          type: "fill",
          source: "study-area",
          filter: ["==", ["geometry-type"], "Polygon"],
          paint: {
            "fill-color": "#31c48d",
            "fill-opacity": 0.18,
          },
        });
        map.addLayer({
          id: "study-area-line",
          type: "line",
          source: "study-area",
          filter: [
            "any",
            ["==", ["geometry-type"], "Polygon"],
            ["==", ["geometry-type"], "MultiPolygon"],
            ["==", ["geometry-type"], "LineString"],
          ],
          paint: {
            "line-color": "#27d6a0",
            "line-width": 2.5,
            "line-dasharray": [2, 1],
          },
        });
        map.addLayer({
          id: "study-area-points",
          type: "circle",
          source: "study-area",
          filter: ["==", ["geometry-type"], "Point"],
          paint: {
            "circle-radius": 5,
            "circle-color": "#f0bd4b",
            "circle-stroke-color": "#17222b",
            "circle-stroke-width": 1.5,
          },
        });
        mapReadyRef.current = true;
        setMapReady(true);
      });

      map.on("click", (event) => {
        if (!drawingRef.current) {
          inspectPointRef.current([event.lngLat.lng, event.lngLat.lat]);
          return;
        }
        const next = [
          ...drawingPointsRef.current,
          [event.lngLat.lng, event.lngLat.lat] as MapPosition,
        ];
        drawingPointsRef.current = next;
        setDrawingPoints(next);
        updateStudySource(map, null, next);
      });
      map.on("mousemove", () => {
        map.getCanvas().style.cursor = drawingRef.current
          ? "crosshair"
          : analysisRef.current
            ? "crosshair"
            : "";
      });
    };
    void initializeMap().catch((error: unknown) => {
      if (!cancelled) {
        setMapError(
          error instanceof Error ? error.message : "تعذر تحميل مكتبة الخريطة.",
        );
      }
    });

    return () => {
      cancelled = true;
      mapReadyRef.current = false;
      if (rasterObjectUrlRef.current) {
        URL.revokeObjectURL(rasterObjectUrlRef.current);
        rasterObjectUrlRef.current = null;
      }
      if (downloadObjectUrlRef.current) {
        URL.revokeObjectURL(downloadObjectUrlRef.current);
        downloadObjectUrlRef.current = null;
      }
      Object.values(runnerStageUrlsRef.current).forEach((url) => {
        if (url) {
          URL.revokeObjectURL(url);
        }
      });
      runnerStageUrlsRef.current = {};
      initializedMap?.remove();
      if (mapRef.current === initializedMap) {
        mapRef.current = null;
      }
    };
  }, []);

  useEffect(() => {
    const map = mapRef.current;
    if (mapReady && map) {
      updateStudySource(map, geometry, drawingPoints);
    }
  }, [drawingPoints, geometry, mapReady]);

  // Basemap toggle: only one basemap layer is visible at a time; both
  // sources stay loaded so switching is instant.
  useEffect(() => {
    const map = mapRef.current;
    if (!mapReady || !map) {
      return;
    }
    if (map.getLayer("esri-world-imagery-layer")) {
      map.setLayoutProperty(
        "esri-world-imagery-layer",
        "visibility",
        basemap === "satellite" ? "visible" : "none",
      );
    }
    if (map.getLayer("openstreetmap-layer")) {
      map.setLayoutProperty(
        "openstreetmap-layer",
        "visibility",
        basemap === "map" ? "visible" : "none",
      );
    }
  }, [basemap, mapReady]);

  useEffect(() => {
    if (!mapReady || !selectedItem) {
      setCalibrations({});
      return;
    }
    const initial: Record<string, CalibrationValues> = {};
    for (const binding of bindings) {
      const metadata = binding.metadata;
      initial[binding.role] = {
        scale:
          typeof metadata?.scale === "number" ? String(metadata.scale) : "",
        offset:
          typeof metadata?.offset === "number" ? String(metadata.offset) : "",
        nodata:
          typeof metadata?.nodata === "number" ? String(metadata.nodata) : "",
        units: requiresSarPowerUnits(filter)
          ? ""
          : filter === "brightness_temperature"
            ? "radiance_dn"
            : "reflectance",
        noiseVariance: "",
      };
    }
    setCalibrations(initial);
  }, [bindings, filter, mapReady, selectedItem]);

  useEffect(() => {
    if (!mapReady || !mapRef.current || !analysis) {
      return;
    }
    const layer = mapRef.current.getLayer("analysis-raster-layer");
    if (layer) {
      mapRef.current.setPaintProperty(
        "analysis-raster-layer",
        "raster-opacity",
        opacity,
      );
    }
    if (mapRef.current.getLayer("analysis-anomaly-extrusions")) {
      mapRef.current.setPaintProperty(
        "analysis-anomaly-extrusions",
        "fill-extrusion-opacity",
        opacity,
      );
    }
  }, [analysis, mapReady, opacity]);

  useEffect(() => {
    analysisRef.current = analysis;
  }, [analysis]);

  useEffect(() => {
    if (dataset === "sentinel-1") {
      setFilter("sar_vv_vh_ratio");
    } else if (
      dataset === "alos-palsar" ||
      dataset === "alos2-palsar2" ||
      dataset === "nisar" ||
      dataset === "saocom"
    ) {
      setFilter("lband_hh_hv_ratio");
    } else if (dataset === "biomass") {
      setFilter("pband_structural_index");
    } else if (requiresSarPowerUnits(filter)) {
      setFilter("savi");
    }
  }, [dataset, filter]);

  const clearAnalysisOverlay = useCallback(() => {
    const map = mapRef.current;
    if (map) {
      clearRasterSource(map);
      clearTerrainSources(map);
      RUNNER_ENGINES.forEach((engine) => removeRunnerStageOverlay(map, engine));
    }
    Object.values(runnerStageUrlsRef.current).forEach((url) => {
      if (url) {
        URL.revokeObjectURL(url);
      }
    });
    runnerStageUrlsRef.current = {};
    runnerStageCacheRef.current = {};
    analysisRef.current = null;
    inspectionRequestRef.current += 1;
    if (rasterObjectUrlRef.current) {
      URL.revokeObjectURL(rasterObjectUrlRef.current);
      rasterObjectUrlRef.current = null;
    }
    setAnalysis(null);
    setInspection(null);
    setInspectionBusy(false);
    setInspectionError("");
    setInspectionActionMessage("");
    setElevationGrid(null);
    setThreeDActive(false);
    setSubsurface3DActive(false);
    setSubsurface3DError("");
    setTerrainError("");
    setRunnerResults({});
    setRunnerStageCache({});
    setRunnerStageIndex({ surfer: 0, snap: 0, qgis: 0 });
    setRunnerStageError("");
    setRunner3D(null);
    setPermissionRequest(null);
    setRunnerError("");
    setRunnerMessage("");
  }, []);

  const handleInspectPoint = useCallback(async (position: MapPosition) => {
    const currentAnalysis = analysisRef.current;
    if (!currentAnalysis) {
      return;
    }
    const requestId = inspectionRequestRef.current + 1;
    inspectionRequestRef.current = requestId;
    setInspectionBusy(true);
    setInspectionError("");
    setInspectionActionMessage("");
    try {
      const result = await inspectPoint(
        position[0],
        position[1],
        currentAnalysis.response.blob,
      );
      if (
        inspectionRequestRef.current !== requestId ||
        analysisRef.current !== currentAnalysis
      ) {
        return;
      }
      setInspection(result);
    } catch (error) {
      if (inspectionRequestRef.current !== requestId) {
        return;
      }
      setInspection(null);
      setInspectionError(
        error instanceof Error ? error.message : "تعذر فحص النقطة المحددة.",
      );
    } finally {
      if (inspectionRequestRef.current === requestId) {
        setInspectionBusy(false);
      }
    }
  }, []);

  useEffect(() => {
    inspectPointRef.current = handleInspectPoint;
  }, [handleInspectPoint]);

  const handleToggleThreeD = async () => {
    const map = mapRef.current;
    if (threeDActive) {
      if (map) {
        clearTerrainSources(map);
      }
      setThreeDActive(false);
      setTerrainError("");
      return;
    }

    const currentAnalysis = analysisRef.current;
    if (!map || !currentAnalysis || !geometry || !mapReadyRef.current) {
      setTerrainError("شغّل التحليل وحدد مضلعاً قبل تفعيل التضاريس ثلاثية الأبعاد.");
      return;
    }
    setTerrainBusy(true);
    setTerrainError("");
    try {
      const grid =
        elevationGrid ?? (await requestElevationGrid(geometry, 30));
      const features = await createAnomalyExtrusions(
        currentAnalysis.response.blob,
        currentAnalysis.response.crs,
        currentAnalysis.response.statistics,
      );
      if (
        analysisRef.current !== currentAnalysis ||
        mapRef.current !== map ||
        !mapReadyRef.current
      ) {
        throw new Error("تغيرت طبقة التحليل أثناء إعداد العرض ثلاثي الأبعاد.");
      }
      if (map.getSource("copernicus-dem")) {
        clearTerrainSources(map);
      }
      map.addSource("copernicus-dem", {
        type: "raster-dem",
        tiles: [apiUrl(grid.tile_template)],
        bounds: grid.bounds,
        tileSize: 256,
        encoding: "terrarium",
        maxzoom: grid.max_zoom,
      });
      map.setTerrain({ source: "copernicus-dem", exaggeration: 1 });
      map.addSource("analysis-anomaly-extrusions", {
        type: "geojson",
        data: features,
      });
      map.addLayer({
        id: "analysis-anomaly-extrusions",
        type: "fill-extrusion",
        source: "analysis-anomaly-extrusions",
        paint: {
          "fill-extrusion-color": [
            "interpolate",
            ["linear"],
            ["get", "z_score"],
            -3,
            "#4169a1",
            0,
            "#58636b",
            3,
            "#e9aa45",
            6,
            "#d84b43",
          ],
          "fill-extrusion-height": ["get", "display_height_m"],
          "fill-extrusion-base": 0,
          "fill-extrusion-opacity": opacity,
          "fill-extrusion-vertical-gradient": true,
        },
      });
      map.fitBounds(
        [
          [grid.bounds[0], grid.bounds[1]],
          [grid.bounds[2], grid.bounds[3]],
        ],
        { padding: 48, maxZoom: 12, pitch: 60, duration: 700 },
      );
      map.setPitch(60);
      setElevationGrid(grid);
      setThreeDActive(true);
    } catch (error) {
      if (mapRef.current === map) {
        clearTerrainSources(map);
      }
      setThreeDActive(false);
      setTerrainError(
        error instanceof Error
          ? error.message
          : "تعذر تحميل تضاريس Copernicus DEM الحقيقية.",
      );
    } finally {
      setTerrainBusy(false);
    }
  };

  const handleToggleSubsurface3D = async () => {
    if (subsurface3DActive) {
      setSubsurface3DActive(false);
      return;
    }
    const currentAnalysis = analysisRef.current;
    if (!currentAnalysis || !geometry) {
      setSubsurface3DError(
        "شغّل التحليل وحدد مضلعاً قبل تفعيل العرض ثلاثي الأبعاد تحت السطح.",
      );
      return;
    }
    setSubsurface3DError("");
    try {
      if (!elevationGrid) {
        const grid = await requestElevationGrid(geometry, 30);
        setElevationGrid(grid);
      }
    } catch (error) {
      setSubsurface3DError(
        error instanceof Error
          ? error.message
          : "تعذر تحميل شبكة الارتفاع الحقيقية.",
      );
      return;
    }
    setSubsurface3DActive(true);
  };

  const copyInspectedCoordinates = async () => {
    if (!inspection) {
      return;
    }
    try {
      await navigator.clipboard.writeText(
        `${inspection.longitude.toFixed(6)}, ${inspection.latitude.toFixed(6)}`,
      );
      setInspectionActionMessage("تم نسخ الإحداثيات بصيغة longitude, latitude.");
    } catch {
      setInspectionActionMessage("تعذر نسخ الإحداثيات؛ استخدم التصدير بصيغة GeoJSON.");
    }
  };

  const exportInspectedPoint = () => {
    if (!inspection) {
      return;
    }
    const feature = {
      type: "Feature",
      properties: {
        title: "CarthagoEye inspected target",
        pixel_value: inspection.pixel_value,
        units: inspection.units,
        local_mean: inspection.local_mean,
        local_standard_deviation: inspection.local_standard_deviation,
        anomaly_z_score: inspection.anomaly_z_score,
        elevation_m: inspection.elevation_m,
        elevation_source: inspection.elevation_source,
        surface_model: inspection.surface_model,
        vertical_reference: inspection.vertical_reference,
        stac_item_id: inspection.stac_item_id,
        scientific_note: inspection.scientific_note,
      },
      geometry: {
        type: "Point",
        coordinates: [inspection.longitude, inspection.latitude],
      },
    };
    const url = URL.createObjectURL(
      new Blob([JSON.stringify(feature, null, 2)], {
        type: "application/geo+json",
      }),
    );
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = "carthagoeye-inspected-point.geojson";
    anchor.click();
    URL.revokeObjectURL(url);
  };

  const downloadElevationGrid = () => {
    if (!elevationGrid) {
      return;
    }
    const anchor = document.createElement("a");
    anchor.href = apiUrl(elevationGrid.grid_download_url);
    anchor.download = "copernicus-dem-glo-30-study-area.tif";
    anchor.click();
  };

  const clearCatalogResults = () => {
    setItems([]);
    setSelectedItem(null);
    setProviderMessage("");
    setSearchError("");
    clearAnalysisOverlay();
  };

  const fitGeometry = useCallback((value: PolygonGeometry) => {
    const map = mapRef.current;
    if (!map) {
      return;
    }
    const positions = flattenPositions(value.coordinates);
    if (positions.length === 0) {
      return;
    }
    const longitudes = positions.map(([longitude]) => longitude);
    const latitudes = positions.map(([, latitude]) => latitude);
    map.fitBounds(
      [
        [Math.min(...longitudes), Math.min(...latitudes)],
        [Math.max(...longitudes), Math.max(...latitudes)],
      ],
      { padding: 48, maxZoom: 13, duration: 700 },
    );
  }, []);

  const startDrawing = () => {
    drawingRef.current = true;
    drawingPointsRef.current = [];
    setDrawingPoints([]);
    setGeometry(null);
    setIsDrawing(true);
    setGeometryError("");
    setManualGeoJson("");
    clearCatalogResults();
    mapRef.current?.doubleClickZoom.disable();
    if (mapRef.current) {
      updateStudySource(mapRef.current, null, []);
      mapRef.current.getCanvas().style.cursor = "crosshair";
    }
  };

  const finishDrawing = () => {
    const points = drawingPointsRef.current;
    if (points.length < 3) {
      setGeometryError("أضف ثلاث نقاط على الأقل لإغلاق مضلع البحث.");
      return;
    }
    const coordinates = [...points, points[0]];
    const nextGeometry: PolygonGeometry = {
      type: "Polygon",
      coordinates: [coordinates],
    };
    drawingRef.current = false;
    setIsDrawing(false);
    setGeometry(nextGeometry);
    setManualGeoJson(JSON.stringify(nextGeometry, null, 2));
    setGeometryError("");
    mapRef.current?.doubleClickZoom.enable();
    if (mapRef.current) {
      mapRef.current.getCanvas().style.cursor = "";
      applyFeatureCollection(mapRef.current, nextGeometry);
    }
    fitGeometry(nextGeometry);
  };

  const clearGeometry = () => {
    drawingRef.current = false;
    drawingPointsRef.current = [];
    setDrawingPoints([]);
    setGeometry(null);
    setIsDrawing(false);
    setManualGeoJson("");
    setGeometryError("");
    mapRef.current?.doubleClickZoom.enable();
    if (mapRef.current) {
      mapRef.current.getCanvas().style.cursor = "";
      applyFeatureCollection(mapRef.current, null);
    }
    clearCatalogResults();
  };

  const applyManualGeometry = () => {
    try {
      const parsed: unknown = JSON.parse(manualGeoJson);
      const value =
        typeof parsed === "object" && parsed !== null && "type" in parsed
          ? (parsed as { type: string; geometry?: unknown })
          : null;
      const candidate =
        value?.type === "Feature" ? value.geometry : parsed;
      if (!isPolygonGeometry(candidate)) {
        throw new Error("يجب أن يكون GeoJSON من نوع Polygon أو MultiPolygon.");
      }
      drawingRef.current = false;
      drawingPointsRef.current = [];
      setDrawingPoints([]);
      setIsDrawing(false);
      setGeometry(candidate);
      setGeometryError("");
      mapRef.current?.doubleClickZoom.enable();
      if (mapRef.current) {
        mapRef.current.getCanvas().style.cursor = "";
        applyFeatureCollection(mapRef.current, candidate);
      }
      clearCatalogResults();
      fitGeometry(candidate);
    } catch (error) {
      setGeometryError(
        error instanceof Error ? error.message : "تعذر قراءة GeoJSON.",
      );
    }
  };

  const handleSearch = async () => {
    if (!geometry) {
      setSearchError("ارسم مضلعاً أو أدخل GeoJSON صالحاً قبل البحث.");
      return;
    }
    setSearchBusy(true);
    clearCatalogResults();
    try {
      const result = await searchCatalog({
        provider,
        dataset,
        geometry,
        startDate,
        endDate,
        cloudCover: cloudFilterDisabled ? null : cloudCover,
        limit: 15,
      });
      setItems(result.items);
      setProviderMessage(
        result.items.length
          ? `استُرجع ${result.items.length} مشهداً من ${providerOptions.find((option) => option.value === provider)?.label}.`
          : "لم يُرجع المصدر مشاهد ضمن المنطقة والتواريخ المحددة.",
      );
    } catch (error) {
      setSearchError(
        error instanceof Error ? error.message : "تعذر الاتصال بكتالوج البيانات.",
      );
      setProviderMessage("");
    } finally {
      setSearchBusy(false);
    }
  };

  const updateCalibration = (
    role: string,
    field: keyof CalibrationValues,
    value: string,
  ) => {
    setCalibrations((current) => {
      const previous = current[role] ?? {
        scale: "",
        offset: "",
        nodata: "",
        units: "",
        noiseVariance: "",
      };
      return {
        ...current,
        [role]: { ...previous, [field]: value },
      };
    });
  };

  const unsupportedAnalysisReason = useMemo(() => {
    if (!selectedItem) {
      return "اختر مشهداً من نتائج البحث أولاً.";
    }
    if (!geometry) {
      return "حدد مضلع الدراسة أولاً.";
    }
    if (commercial) {
      return "نتائج الموصل التجاري بيانات وصفية؛ تحليل الراستر الحالي يقتصر على أصول COG العامة المسموح بها.";
    }
    if (
      filter === "sar_vv_vh_ratio" &&
      provider === "earth_search"
    ) {
      return "أصول Earth Search Sentinel-1 هي GRD وليست RTC Gamma-naught معايرة. استخدم Sentinel-1 RTC من Planetary Computer مع صلاحية وصول.";
    }
    if (filter === "brightness_temperature" && thermalIsLevelTwo) {
      return "مشاهد Landsat المتاحة هنا Level-2؛ نطاق ST_B10 درجة حرارة سطح وليست إشعاعاً حرارياً. يلزم أصل Level-1 DN ومعايرة المشهد.";
    }
    if (!filterOptions.find((option) => option.value === filter)?.datasets.includes(dataset)) {
      return "هذا الفلتر لا يطابق القمر الصناعي المحدد.";
    }
    if (bindings.length !== requiredRoles[filter].length) {
      return "المشهد لا يحتوي جميع النطاقات المطلوبة لهذا الفلتر.";
    }
    if (
      bindings.some(
        ({ asset }) => !asset.href || asset.is_cog !== true,
      )
    ) {
      return "الأصل المطلوب غير معلن كـ Cloud-Optimized GeoTIFF.";
    }
    for (const binding of bindings) {
      const values = calibrations[binding.role];
      if (!values || values.scale.trim() === "" || values.offset.trim() === "") {
        return `أدخل معايرة scale/offset الموثقة لنطاق ${roleLabels[binding.role]}.`;
      }
      if (
        !Number.isFinite(Number(values.scale)) ||
        Number(values.scale) <= 0 ||
        !Number.isFinite(Number(values.offset))
      ) {
        return `قيم المعايرة غير صالحة لنطاق ${roleLabels[binding.role]}.`;
      }
      if (requiresSarPowerUnits(filter) && !values.units) {
        return `حدّد وحدة القدرة الموثقة لنطاق ${roleLabels[binding.role]}.`;
      }
    }
    if (
      filter === "brightness_temperature" &&
      (!Number.isFinite(Number(k1Constant)) ||
        Number(k1Constant) <= 0 ||
        !Number.isFinite(Number(k2Constant)) ||
        Number(k2Constant) <= 0)
    ) {
      return "أدخل ثوابتي K1 وK2 الرسميتين للمشهد الحراري.";
    }
    if (!Number.isFinite(Number(resolution)) || Number(resolution) <= 0) {
      return "أدخل دقة إخراج صالحة بالمتر.";
    }
    return "";
  }, [
    bindings,
    calibrations,
    commercial,
    dataset,
    filter,
    geometry,
    k1Constant,
    k2Constant,
    provider,
    resolution,
    selectedItem,
    thermalIsLevelTwo,
  ]);

  const handleAnalysis = async () => {
    if (!selectedItem || !geometry || unsupportedAnalysisReason) {
      setAnalysisError(unsupportedAnalysisReason || "تعذر بدء التحليل.");
      return;
    }
    setAnalysisBusy(true);
    setAnalysisError("");
    clearAnalysisOverlay();
    try {
      const assets: Record<string, AnalysisAssetInput> = {};
      for (const binding of bindings) {
        const values = calibrations[binding.role];
        const inputUnits = requiresSarPowerUnits(filter)
          ? (values.units as AnalysisAssetInput["input_units"])
          : filter === "brightness_temperature"
            ? "radiance_dn"
            : "reflectance";
        const assetInput: AnalysisAssetInput = {
          href: binding.asset.href as string,
          band_index: 1,
          scale: Number(values.scale),
          offset: Number(values.offset),
          input_units: inputUnits,
        };
        if (values.nodata.trim() !== "") {
          assetInput.nodata = Number(values.nodata);
        }
        if (values.noiseVariance.trim() !== "") {
          assetInput.noise_variance = Number(values.noiseVariance);
        }
        assets[binding.role] = assetInput;
      }

      const response = await runFullPackageAnalysis({
        filter,
        geometry,
        assets,
        resolution_m: Number(resolution),
        savi_l: Number(saviL),
        lee_window_size: 5,
        ...(filter === "brightness_temperature"
          ? {
              k1_constant: Number(k1Constant),
              k2_constant: Number(k2Constant),
            }
          : {}),
      });
      const raster = await renderGeoTiff(response.blob, response.crs);
      const map = mapRef.current;
      if (!map || !mapReadyRef.current) {
        URL.revokeObjectURL(raster.imageUrl);
        throw new Error("الخريطة غير جاهزة لعرض طبقة التحليل.");
      }
      clearRasterSource(map);
      if (rasterObjectUrlRef.current) {
        URL.revokeObjectURL(rasterObjectUrlRef.current);
      }
      rasterObjectUrlRef.current = raster.imageUrl;
      map.addSource("analysis-raster", {
        type: "image",
        url: raster.imageUrl,
        coordinates: raster.coordinates,
      });
      map.addLayer(
        {
          id: "analysis-raster-layer",
          type: "raster",
          source: "analysis-raster",
          paint: {
            "raster-opacity": opacity,
            "raster-resampling": "nearest",
          },
        },
        "study-area-fill",
      );
      const displayedAnalysis = { response, raster, filter };
      analysisRef.current = displayedAnalysis;
      setAnalysis(displayedAnalysis);
    } catch (error) {
      setAnalysisError(
        error instanceof Error ? error.message : "تعذر إكمال التحليل.",
      );
    } finally {
      setAnalysisBusy(false);
    }
  };

  const selectItem = (item: CatalogItem) => {
    setSelectedItem(item);
    setK1Constant("");
    setK2Constant("");
    setAnalysisError("");
    clearAnalysisOverlay();
  };

  const exportGeoJson = () => {
    if (!geometry) {
      return;
    }
    const content = JSON.stringify(
      {
        type: "Feature",
        properties: {
          title: "Research study area",
          coordinate_reference_system: "OGC:CRS84",
        },
        geometry,
      },
      null,
      2,
    );
    const url = URL.createObjectURL(
      new Blob([content], { type: "application/geo+json" }),
    );
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = "study-area.geojson";
    anchor.click();
    URL.revokeObjectURL(url);
  };

  const downloadGeoTiff = () => {
    if (!analysis) {
      return;
    }
    if (downloadObjectUrlRef.current) {
      URL.revokeObjectURL(downloadObjectUrlRef.current);
    }
    const url = URL.createObjectURL(analysis.response.blob);
    downloadObjectUrlRef.current = url;
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = `analysis-${analysis.filter}.tif`;
    anchor.click();
  };

  // ---- Silent runner handlers: prepare → permission gate → execute ----

  const MAX_RUNNER_INPUT_BYTES = 64 * 1024 * 1024;

  const handleRunnerRequest = async (engine: RunnerEngine) => {
    const currentAnalysis = analysisRef.current;
    if (!currentAnalysis) {
      setRunnerError("شغّل التحليل الفيزيائي أولاً لتجهيز شبكة تحت السطح.");
      return;
    }
    if (currentAnalysis.response.blob.size > MAX_RUNNER_INPUT_BYTES) {
      setRunnerError("حجم GeoTIFF يتجاوز حد 64 MiB المفروض على المشغّلات الصامتة.");
      return;
    }
    setRunnerBusyEngine(engine);
    setRunnerError("");
    setRunnerMessage("");
    try {
      const prepare = await prepareRunner(
        engine,
        currentAnalysis.response.blob,
        currentAnalysis.filter,
      );
      setPermissionRequest({ engine, prepare });
    } catch (error) {
      setRunnerError(
        error instanceof Error
          ? error.message
          : "تعذر تجهيز مهمة المشغّل الصامت.",
      );
    } finally {
      setRunnerBusyEngine(null);
    }
  };

  const handleRunnerPermissionConfirm = async () => {
    if (!permissionRequest) {
      return;
    }
    const { engine } = permissionRequest;
    const currentAnalysis = analysisRef.current;
    if (!currentAnalysis) {
      setPermissionRequest(null);
      setRunnerError(
        "انتهت صلاحية طبقة التحليل المصدر؛ أعد تشغيل التحليل الفيزيائي ثم حاول التشغيل الصامت مجدداً.",
      );
      return;
    }
    setRunnerBusyEngine(engine);
    setRunnerError("");
    setRunnerMessage("");
    try {
      // The strict execute-once gate rejects any job that already left
      // awaiting_permission with 409 Conflict. Every press of this button
      // stages a brand-new job (fresh job_id in awaiting_permission) and
      // executes exactly that job, so a retry can never hit 409.
      const prepare = await prepareRunner(
        engine,
        currentAnalysis.response.blob,
        currentAnalysis.filter,
      );
      setPermissionRequest({ engine, prepare });
      const response = await executeRunner(engine, prepare.job_id);
      setRunnerResults((current) => ({ ...current, [engine]: response }));
      setRunnerMessage(
        `اكتمل التحليل الصامت لمحرك ${RUNNER_ENGINE_INFO[engine].engine.toUpperCase()} · مهمة ${response.job_id.slice(0, 8)}… · البصمات المعدنية من المشغّل: ${response.result.metallic_spike_count ?? 0}`,
      );
      setPermissionRequest(null);
    } catch (error) {
      // Surface the real server/bridge failure message verbatim — it renders
      // inside this still-open permission overlay so the user actually sees
      // it, and the overlay stays up so they can retry with a fresh job.
      setRunnerError(
        error instanceof Error
          ? error.message
          : "فشل تشغيل المشغّل الصامت؛ راجع حالة المحرك وأعد المحاولة.",
      );
    } finally {
      setRunnerBusyEngine(null);
    }
  };

  const handleRunnerPermissionCancel = () => {
    if (!permissionRequest) {
      return;
    }
    setPermissionRequest(null);
    setRunnerMessage(
      "أُلغي إذن التشغيل الصامت؛ بقيت المهمة مرحّلة في حالة awaiting_permission دون أي تنفيذ.",
    );
  };

  /** Computes (once per engine) the client-side stage previews from the real raster. */
  const ensureRunnerStages = async (
    engine: RunnerEngine,
  ): Promise<RunnerStageLayer[] | null> => {
    const currentAnalysis = analysisRef.current;
    if (!currentAnalysis) {
      setRunnerStageError("لا توجد طبقة تحليل لحساب معاينة المراحل.");
      return null;
    }
    const cached = runnerStageCacheRef.current[engine];
    if (cached) {
      return cached;
    }
    setRunnerStageBusy(engine);
    setRunnerStageError("");
    try {
      // Yield a frame so the busy indicator paints before synchronous math.
      await new Promise((resolve) => setTimeout(resolve, 30));
      const raster = await readRunnerRaster(currentAnalysis.response.blob);
      const layers =
        engine === "surfer"
          ? computeSurferStages(raster, currentAnalysis.response.units)
          : engine === "snap"
            ? computeSnapStages(raster)
            : computeQgisStages(raster, currentAnalysis.response.units);
      runnerStageCacheRef.current = {
        ...runnerStageCacheRef.current,
        [engine]: layers,
      };
      setRunnerStageCache(runnerStageCacheRef.current);
      return layers;
    } catch (error) {
      setRunnerStageError(
        error instanceof Error
          ? error.message
          : "تعذر حساب معاينة المراحل من الراستر الحقيقي.",
      );
      return null;
    } finally {
      setRunnerStageBusy(null);
    }
  };

  /** Loads one engine stage independently into the 2D map view. */
  const showRunnerStageOverlay = async (
    engine: RunnerEngine,
    layer: RunnerStageLayer,
  ) => {
    const map = mapRef.current;
    const currentAnalysis = analysisRef.current;
    if (!map || !currentAnalysis || !mapReadyRef.current) {
      setRunnerStageError("الخريطة غير جاهزة أو لا توجد طبقة تحليل للعرض.");
      return;
    }
    try {
      const pngBlob = await renderValuesToPngBlob(
        layer.values,
        layer.geometry.width,
        layer.geometry.height,
      );
      const url = URL.createObjectURL(pngBlob);
      const previousUrl = runnerStageUrlsRef.current[engine];
      if (previousUrl) {
        URL.revokeObjectURL(previousUrl);
      }
      runnerStageUrlsRef.current[engine] = url;
      // Engines never merge: only one engine preview may sit on the map.
      RUNNER_ENGINES.forEach((other) => {
        if (other !== engine) {
          removeRunnerStageOverlay(map, other);
          const otherUrl = runnerStageUrlsRef.current[other];
          if (otherUrl) {
            URL.revokeObjectURL(otherUrl);
            delete runnerStageUrlsRef.current[other];
          }
        }
      });
      removeRunnerStageOverlay(map, engine);
      map.addSource(runnerStageSourceId(engine), {
        type: "image",
        url,
        coordinates: currentAnalysis.raster.coordinates,
      });
      map.addLayer(
        {
          id: runnerStageLayerId(engine),
          type: "raster",
          source: runnerStageSourceId(engine),
          paint: {
            "raster-opacity": 0.85,
            "raster-resampling": "nearest",
          },
        },
        "study-area-fill",
      );
      setRunnerStageError("");
    } catch (error) {
      setRunnerStageError(
        error instanceof Error
          ? error.message
          : "تعذر عرض معاينة المرحلة على الخريطة.",
      );
    }
  };

  const selectRunnerStage = async (engine: RunnerEngine, index: number) => {
    setRunnerStageIndex((current) => ({ ...current, [engine]: index }));
    const layers = await ensureRunnerStages(engine);
    const layer = layers?.[index];
    if (!layer) {
      return;
    }
    await showRunnerStageOverlay(engine, layer);
  };

  /** Loads the selected stage of one engine into the 3D subsurface view. */
  const openRunner3D = async (engine: RunnerEngine, index: number) => {
    if (!geometry) {
      setRunnerStageError(
        "حدد مضلع الدراسة أولاً لعرض النموذج ثلاثي الأبعاد تحت السطح.",
      );
      return;
    }
    const layers = await ensureRunnerStages(engine);
    if (!layers?.[index]) {
      return;
    }
    try {
      if (!elevationGrid) {
        const grid = await requestElevationGrid(geometry, 30);
        setElevationGrid(grid);
      }
    } catch (error) {
      setRunnerStageError(
        error instanceof Error
          ? error.message
          : "تعذر تحميل شبكة الارتفاع الحقيقية.",
      );
      return;
    }
    setRunnerStageIndex((current) => ({ ...current, [engine]: index }));
    setRunner3D({ engine, stageIndex: index });
  };

  const downloadRunnerReport = (engine: RunnerEngine) => {
    const response = runnerResults[engine];
    if (!response) {
      return;
    }
    const html = buildStandaloneRunnerReport(
      RUNNER_ENGINE_INFO[engine],
      response,
    );
    const blob = new Blob([html], { type: "text/html;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = `carthagoeye-${engine}-subsurface-report.html`;
    anchor.click();
    URL.revokeObjectURL(url);
  };

  const runnerStageRasterSource = useMemo<StageRasterSource | null>(() => {
    if (!runner3D) {
      return null;
    }
    const layer = runnerStageCache[runner3D.engine]?.[runner3D.stageIndex];
    if (!layer) {
      return null;
    }
    return {
      values: layer.values,
      width: layer.geometry.width,
      height: layer.geometry.height,
      originX: layer.geometry.originX,
      originY: layer.geometry.originY,
      resolutionX: layer.geometry.resolutionX,
      resolutionY: layer.geometry.resolutionY,
    };
  }, [runner3D, runnerStageCache]);

  const runnerStageStatistics = useMemo<AnalysisStatistics | null>(() => {
    if (!runner3D) {
      return null;
    }
    const layer = runnerStageCache[runner3D.engine]?.[runner3D.stageIndex];
    if (!layer) {
      return null;
    }
    return {
      valid_pixel_count: layer.statistics.count,
      min: layer.statistics.min,
      max: layer.statistics.max,
      mean: layer.statistics.mean,
      median: layer.statistics.mean,
      standard_deviation: layer.statistics.std,
      robust_outlier_pixels: 0,
      robust_outlier_fraction: 0,
      outlier_method: "معاينة حاسوبية محلية لإحصاءات مرحلة المشغّل",
    };
  }, [runner3D, runnerStageCache]);

  const showCommercialKeyNotice = commercial;
  const cloudLabel = cloudFilterDisabled
    ? provider === "capella"
      ? "غير مدعوم من واجهة Capella"
      : sarCloudExcludedProviders.includes(provider)
        ? "غير مطبق على رادار SAR"
        : "غير مطبق على مستشعرات SAR"
    : `${cloudCover}%`;

  return (
    <main className="app-shell" dir="rtl">
      <header className="app-header">
        <div className="brand-lockup">
          <div className="brand-mark" aria-hidden="true">⌖</div>
          <div>
            <p className="eyebrow">منصة المسح الفيزيائي والأثري · شمال أفريقيا</p>
            <h1>CarthagoEye</h1>
          </div>
        </div>
        <div className="header-status">
          <span className="status-dot" />
          <span>الكتالوجات الحقيقية · لا بيانات تجريبية</span>
          <a href={`${(import.meta.env.VITE_API_BASE_URL ?? "http://localhost:18000").replace(/\/+$/, "")}/docs`} target="_blank" rel="noreferrer">
            توثيق API
          </a>
        </div>
      </header>

      <div className="workspace-grid">
        <aside className="control-panel" aria-label="لوحة تحكم الباحث">
          <section className="panel-section">
            <div className="section-heading">
              <span className="step-number">01</span>
              <div>
                <h2>منطقة الدراسة</h2>
                <p>ارسم مضلعاً على الخريطة أو أدخل GeoJSON يدوياً.</p>
              </div>
            </div>
            <div className="geometry-actions">
              {!isDrawing ? (
                <button className="button button-secondary" onClick={startDrawing}>
                  ارسم على الخريطة
                </button>
              ) : (
                <>
                  <button className="button button-primary" onClick={finishDrawing}>
                    إنهاء المضلع ({drawingPoints.length})
                  </button>
                  <button className="button button-quiet" onClick={clearGeometry}>
                    إلغاء
                  </button>
                </>
              )}
              {geometry && (
                <button className="button button-quiet" onClick={clearGeometry}>
                  مسح المنطقة
                </button>
              )}
            </div>
            {isDrawing && (
              <p className="inline-hint">انقر على الخريطة لإضافة نقاط، ثم أنهِ المضلع.</p>
            )}
            <label className="field-label" htmlFor="geometry-json">
              إحداثيات GeoJSON · WGS 84
            </label>
            <textarea
              id="geometry-json"
              className="geojson-input"
              value={manualGeoJson}
              onChange={(event) => setManualGeoJson(event.target.value)}
              placeholder='{"type":"Polygon","coordinates":[[[...]]]}'
              spellCheck={false}
              rows={4}
            />
            <div className="geometry-actions">
              <button
                className="button button-secondary"
                onClick={applyManualGeometry}
                disabled={!manualGeoJson.trim()}
              >
                تطبيق الإحداثيات
              </button>
              <button
                className="button button-quiet"
                onClick={exportGeoJson}
                disabled={!geometry}
              >
                تصدير GeoJSON
              </button>
            </div>
            {geometryError && <p className="message message-error">{geometryError}</p>}
            <div className="geometry-summary">
              <span className={geometry ? "summary-indicator ready" : "summary-indicator"} />
              {geometry
                ? `${geometry.type} محدد وجاهز للاستعلام`
                : "لم تُحدد منطقة دراسة"}
            </div>
          </section>

          <section className="panel-section">
            <div className="section-heading">
              <span className="step-number">02</span>
              <div>
                <h2>مصدر الصور والمعايير</h2>
                <p>البحث يرسل طلباً حقيقياً إلى موصل المصدر المختار.</p>
              </div>
            </div>
            <label className="field-label" htmlFor="provider-select">مزود البيانات</label>
            <select
              id="provider-select"
              className="form-control"
              value={provider}
              onChange={(event) => {
                setProvider(event.target.value as CatalogProvider);
                clearCatalogResults();
              }}
            >
              <optgroup label="كتالوجات مفتوحة">
                {openProviderOptions.map((option) => (
                  <option value={option.value} key={option.value}>{option.label}</option>
                ))}
              </optgroup>
              <optgroup label="موصلات تجارية / رمز مطلوب">
                {commercialProviderOptions.map((option) => (
                  <option value={option.value} key={option.value}>{option.label}</option>
                ))}
              </optgroup>
            </select>

            {showCommercialKeyNotice && (
              <div className="notice notice-warning">
                <strong>يلزم مفتاح الاعتماد على الخادم.</strong>
                <span>
                  أضف متغير {
                    provider === "planet" ? "PLANET_API_KEY" :
                    provider === "capella" ? "CAPELLA_API_KEY" :
                    provider === "maxar" ? "MAXAR_API_KEY" :
                    provider === "umbra" ? "UMBRA_API_KEY" :
                    provider === "synspective" ? "SYNSPECTIVE_API_KEY" :
                    provider === "pixxel" ? "PIXXEL_API_KEY" :
                    provider === "nasa_earthdata" ? "NASA_EARTHDATA_TOKEN" :
                    provider === "cosmo_skymed" || provider === "saocom" ? "ESA_EO_TOKEN" :
                    provider === "prisma" ? "ASI_PRISMA_TOKEN" :
                    provider === "jaxa_conae" ? "JAXA_GPORTAL_TOKEN + JAXA_CONAE_CATALOG_URL" : "API_KEY"
                  } إلى ملف backend `.env`. لا يُرسل أي مفتاح من المتصفح.
                </span>
              </div>
            )}
            {provider === "planetary_computer" && (
              <div className="notice notice-neutral">
                بعض المجموعات تتطلب `PC_SDK_SUBSCRIPTION_KEY` في بيئة الخادم.
              </div>
            )}
            {provider === "nasa_asf" && (
              <div className="notice notice-neutral">
                بحث ASF عبر NASA CMR STAC مفتوح؛ تنزيل بعض الحبيبات قد يتطلب تسجيل
                Earthdata (`NASA_EARTHDATA_TOKEN` اختياري على الخادم).
              </div>
            )}
            {provider === "esa_cdse" && (
              <div className="notice notice-neutral">
                بحث CDSE مفتوح؛ تنزيل الأصول عبر S3 يتطلب حساب Copernicus Data
                Space (`COPERNICUS_CLIENT_ID` / `COPERNICUS_CLIENT_SECRET`).
              </div>
            )}

            <label className="field-label" htmlFor="dataset-select">المستشعر / مجموعة البيانات</label>
            <select
              id="dataset-select"
              className="form-control"
              value={dataset}
              disabled={commercial}
              onChange={(event) => {
                setDataset(event.target.value as SatelliteDataset);
                clearCatalogResults();
              }}
            >
              {datasetOptions.map((option) => (
                <option value={option.value} key={option.value}>{option.label}</option>
              ))}
            </select>
            {commercial && (
              <p className="field-note">
                موصلات المزود التجاري تبحث منتجاتها الموثقة؛ لا يمرر API الحالي مرشح مستشعر إلى تلك الموصلات.
              </p>
            )}
            {selectedPolarizations && (
              <p className="field-note">
                الاستقطابات الرادارية الحقيقية لهذا المستشعر:{" "}
                {selectedPolarizations.join(" · ")} — تُطابق الواجهة أسماء أصول
                STAC الفعلية فقط دون تخمين نطاقات مفقودة.
              </p>
            )}
            {dataset === "biomass" && (
              <div className="notice notice-warning">
                <strong>أرشيف BIOMASS P-band غير منشور علناً بعد.</strong>
                <span>
                  سيرفض البحث بصدق بدل إرجاع مشاهد وهمية؛ مرشح البنية العميقة
                  P-band يظل جاهزاً لتحليل منتجات BIOMASS المرخصة بصيغة COG.
                </span>
              </div>
            )}

            <div className="date-grid">
              <div>
                <label className="field-label" htmlFor="start-date">من</label>
                <input
                  id="start-date"
                  className="form-control"
                  type="date"
                  value={startDate}
                  max={endDate}
                  onChange={(event) => {
                    setStartDate(event.target.value);
                    clearCatalogResults();
                  }}
                />
              </div>
              <div>
                <label className="field-label" htmlFor="end-date">إلى</label>
                <input
                  id="end-date"
                  className="form-control"
                  type="date"
                  value={endDate}
                  min={startDate}
                  onChange={(event) => {
                    setEndDate(event.target.value);
                    clearCatalogResults();
                  }}
                />
              </div>
            </div>

            <div className={`range-field ${cloudFilterDisabled ? "is-disabled" : ""}`}>
              <div className="range-label">
                <label className="field-label" htmlFor="cloud-cover">الغيوم القصوى</label>
                <span>{cloudLabel}</span>
              </div>
              <input
                id="cloud-cover"
                type="range"
                min="0"
                max="100"
                step="5"
                value={cloudCover}
                disabled={cloudFilterDisabled}
                onChange={(event) => {
                  setCloudCover(Number(event.target.value));
                  clearCatalogResults();
                }}
              />
            </div>

            <button
              className="button button-primary button-wide"
              onClick={handleSearch}
              disabled={!geometry || searchBusy || !startDate || !endDate}
            >
              {searchBusy ? <><span className="spinner" /> جارٍ البحث في الكتالوج...</> : "بحث عن مشاهد حقيقية"}
            </button>
            {searchError && <p className="message message-error">{searchError}</p>}
            {providerMessage && <p className="message message-success">{providerMessage}</p>}
          </section>

          <section className="panel-section results-section">
            <div className="section-heading">
              <span className="step-number">03</span>
              <div>
                <h2>المشاهد المسترجعة</h2>
                <p>{items.length ? `${items.length} نتيجة من المصدر` : "تظهر النتائج بعد البحث"}</p>
              </div>
            </div>
            {items.length > 0 ? (
              <div className="scene-list">
                {items.map((item, index) => {
                  const selected = selectedItem?.id === item.id;
                  return (
                    <article
                      className={`scene-card ${selected ? "is-selected" : ""}`}
                      key={`${item.collection ?? provider}-${item.id}-${index}`}
                    >
                      <button
                        className="scene-select"
                        onClick={() => selectItem(item)}
                        aria-pressed={selected}
                      >
                        <span className="scene-card-top">
                          <strong>{item.id}</strong>
                          <span>{getCloudCover(item)}</span>
                        </span>
                        <span className="scene-card-meta">
                          {item.datetime ? new Date(item.datetime).toLocaleString("ar", { dateStyle: "medium", timeStyle: "short", timeZone: "UTC" }) : "تاريخ غير متاح"}
                          {item.collection ? ` · ${item.collection}` : ""}
                        </span>
                      </button>
                      {selected && (
                        <div className="scene-details">
                          <div className="asset-chips">
                            {Object.entries(item.assets ?? {}).map(([name, asset]) => (
                              <span className={`asset-chip ${asset.is_cog ? "asset-chip-cog" : ""}`} key={name}>
                                {name}{asset.is_cog ? " · COG" : ""}
                              </span>
                            ))}
                          </div>
                          <details>
                            <summary>بيانات وصفية من المصدر</summary>
                            <dl className="metadata-list">
                              {Object.entries(item.metadata ?? {})
                                .filter(([, value]) => value !== null && value !== undefined)
                                .slice(0, 10)
                                .map(([key, value]) => (
                                  <div key={key}>
                                    <dt>{key}</dt>
                                    <dd>{metadataText(value)}</dd>
                                  </div>
                                ))}
                            </dl>
                          </details>
                        </div>
                      )}
                    </article>
                  );
                })}
              </div>
            ) : (
              <div className="empty-state">
                <span className="empty-icon" aria-hidden="true">◌</span>
                <p>لا توجد نتائج محملة.</p>
                <small>لا تعرض الواجهة بيانات ثابتة أو نتائج مولدة.</small>
              </div>
            )}
          </section>

          <section className="panel-section">
            <div className="section-heading">
              <span className="step-number">04</span>
              <div>
                <h2>التحليل الفيزيائي</h2>
                <p>يُشغّل الفلتر على نطاقات المشهد المحدد فقط.</p>
              </div>
            </div>
            <label className="field-label" htmlFor="filter-select">الفلتر</label>
            <select
              id="filter-select"
              className="form-control"
              value={filter}
              onChange={(event) => {
                setFilter(event.target.value as AnalysisFilter);
                setAnalysisError("");
              }}
            >
              {filterOptions.map((option) => {
                const availableForDataset = option.datasets.includes(dataset);
                const isUnavailableThermal =
                  option.value === "brightness_temperature" && thermalIsLevelTwo;
                return (
                  <option
                    value={option.value}
                    key={option.value}
                    disabled={!availableForDataset || isUnavailableThermal}
                  >
                    {option.label}{isUnavailableThermal ? " · يحتاج Level-1" : ""}
                  </option>
                );
              })}
            </select>
            <p className="scientific-note">{selectedFilterDescription}</p>

            {filter === "savi" && (
              <div className="compact-field">
                <label className="field-label" htmlFor="savi-l">معامل التربة L</label>
                <input
                  id="savi-l"
                  className="form-control"
                  type="number"
                  min="0"
                  max="1"
                  step="0.1"
                  value={saviL}
                  onChange={(event) => setSaviL(event.target.value)}
                />
                <p className="field-note">القيمة الافتراضية 0.5؛ يمكن تعديلها وفق تصميم الدراسة.</p>
              </div>
            )}

            {requiresSarPowerUnits(filter) && (
              <div className="notice notice-neutral">
                استخدم قيماً موثقة كوحدات قدرة خطية أو dB من منتج SAR معاير
                (RTC أو gamma-naught). يقدّر Lee ضجيجاً محلياً إذا لم تُدخل
                تباين الضجيج.
              </div>
            )}

            {filter === "brightness_temperature" && (
              <div className="date-grid">
                <div>
                  <label className="field-label" htmlFor="k1">K1 للمشهد</label>
                  <input id="k1" className="form-control" type="number" value={k1Constant} onChange={(event) => setK1Constant(event.target.value)} />
                </div>
                <div>
                  <label className="field-label" htmlFor="k2">K2 للمشهد</label>
                  <input id="k2" className="form-control" type="number" value={k2Constant} onChange={(event) => setK2Constant(event.target.value)} />
                </div>
              </div>
            )}

            {selectedItem && bindings.length > 0 && (
              <div className="calibration-panel">
                <div className="calibration-heading">
                  <strong>المعايرة المرسلة إلى الخادم</strong>
                  <span>لا تُخمن القيم غير الموجودة في STAC</span>
                </div>
                {bindings.map((binding) => {
                  const values = calibrations[binding.role] ?? {
                    scale: "",
                    offset: "",
                    nodata: "",
                    units: "",
                    noiseVariance: "",
                  };
                  const metadata = binding.metadata;
                  return (
                    <fieldset className="calibration-card" key={binding.role}>
                      <legend>{roleLabels[binding.role]} · {binding.assetName}</legend>
                      <p className="band-source">
                        {metadata?.data_type ?? "نوع البيانات غير موضح"}
                        {typeof metadata?.spatial_resolution === "number" ? ` · ${metadata.spatial_resolution} م` : ""}
                        {metadata?.unit ? ` · ${metadata.unit}` : ""}
                      </p>
                      <div className="calibration-grid">
                        <label>
                          <span>Scale</span>
                          <input
                            className="form-control"
                            type="number"
                            step="any"
                            value={values.scale}
                            onChange={(event) => updateCalibration(binding.role, "scale", event.target.value)}
                            aria-label={`Scale ${roleLabels[binding.role]}`}
                          />
                        </label>
                        <label>
                          <span>Offset</span>
                          <input
                            className="form-control"
                            type="number"
                            step="any"
                            value={values.offset}
                            onChange={(event) => updateCalibration(binding.role, "offset", event.target.value)}
                            aria-label={`Offset ${roleLabels[binding.role]}`}
                          />
                        </label>
                      </div>
                      {requiresSarPowerUnits(filter) && (
                        <>
                          <label className="field-label" htmlFor={`units-${binding.role}`}>وحدة SAR الموثقة</label>
                          <select
                            id={`units-${binding.role}`}
                            className="form-control"
                            value={values.units}
                            onChange={(event) => updateCalibration(binding.role, "units", event.target.value)}
                          >
                            <option value="">اختر الوحدة</option>
                            <option value="linear_power">قدرة خطية</option>
                            <option value="decibel">ديسيبل (dB)</option>
                          </select>
                          <label className="field-label" htmlFor={`noise-${binding.role}`}>تباين ضجيج اختياري · قدرة خطية</label>
                          <input
                            id={`noise-${binding.role}`}
                            className="form-control"
                            type="number"
                            min="0"
                            step="any"
                            value={values.noiseVariance}
                            onChange={(event) => updateCalibration(binding.role, "noiseVariance", event.target.value)}
                            placeholder="يقدّره المرشح إن تُرك فارغاً"
                          />
                        </>
                      )}
                      <div className="metadata-calibration">
                        STAC nodata: {metadata?.nodata ?? "غير متاح"}
                        {values.units === "reflectance" ? " · الوحدة: انعكاس سطحي" : ""}
                        {values.units === "radiance_dn" ? " · DN إشعاعي (تأكد من المنتج)" : ""}
                      </div>
                    </fieldset>
                  );
                })}
              </div>
            )}

            {unsupportedAnalysisReason && (
              <div className="notice notice-warning analysis-reason">
                <strong>متطلبات تشغيل التحليل</strong>
                <span>{unsupportedAnalysisReason}</span>
              </div>
            )}
            {analysisError && <p className="message message-error">{analysisError}</p>}
            <div className="analysis-actions">
              <label className="compact-field">
                <span className="field-label">دقة الإخراج · متر</span>
                <input
                  className="form-control"
                  type="number"
                  min="0.5"
                  max="1000"
                  step="any"
                  value={resolution}
                  onChange={(event) => setResolution(event.target.value)}
                />
              </label>
              <button
                className="button button-primary button-wide"
                onClick={handleAnalysis}
                disabled={Boolean(unsupportedAnalysisReason) || analysisBusy}
              >
                {analysisBusy ? <><span className="spinner" /> جارٍ قصّ وتحليل الراستر...</> : "تشغيل التحليل"}
              </button>
            </div>
          </section>

          {analysis && (
            <section className="panel-section analysis-result">
              <div className="section-heading">
                <span className="step-number step-complete">✓</span>
                <div>
                  <h2>نتيجة التحليل</h2>
                  <p>{analysis.response.width} × {analysis.response.height} بكسل · {analysis.response.crs}</p>
                </div>
              </div>
              <div className="raster-legend">
                <div className="legend-ramp" />
                <div className="legend-values">
                  <span>{analysis.raster.low.toPrecision(4)}</span>
                  <span>نطاق عرض 2–98%</span>
                  <span>{analysis.raster.high.toPrecision(4)} {analysis.response.units}</span>
                </div>
              </div>
              <button
                className="button button-secondary button-wide"
                onClick={handleToggleThreeD}
                disabled={!geometry || !mapReady || terrainBusy}
                aria-pressed={threeDActive}
              >
                {terrainBusy ? (
                  <><span className="spinner" /> جارٍ تحميل DEM الحقيقي...</>
                ) : threeDActive ? (
                  "إيقاف العرض ثلاثي الأبعاد"
                ) : (
                  "عرض ثلاثي الأبعاد (3D View)"
                )}
              </button>
              <button
                className="button button-secondary button-wide"
                onClick={() => void handleToggleSubsurface3D()}
                disabled={!geometry}
                aria-pressed={subsurface3DActive}
              >
                {subsurface3DActive
                  ? "إيقاف العرض ثلاثي الأبعاد تحت السطح"
                  : "عرض ثلاثي الأبعاد تحت السطح · 3D Subsurface View"}
              </button>
              {subsurface3DError && (
                <p className="message message-error" role="alert">
                  {subsurface3DError}
                </p>
              )}
              {terrainError && <p className="message message-error" role="alert">{terrainError}</p>}
              {elevationGrid && (
                <div className="terrain-details">
                  <p>
                    التضاريس: {elevationGrid.source} · دقة الشبكة{" "}
                    {elevationGrid.resolution_m} م
                  </p>
                  <p>
                    تمثيل الشذوذ ثلاثي الأبعاد ديناميكي غير محدود يتبع Z-score
                    وحساس المصدر: نماذج الأسطح، ورادارات L/P-band penetrative
                    (NISAR، ALOS-2، BIOMASS، SAOCOM)، وشبكات الأعماق
                    الجيوفيزيائية بعمق يتحكم به النطاق الترددي والحساس.
                  </p>
                  <p>
                    الترخيص: {elevationGrid.license} · المرجع الرأسي:{" "}
                    {elevationGrid.vertical_reference}
                  </p>
                  <button
                    className="button button-quiet button-wide"
                    onClick={downloadElevationGrid}
                  >
                    تنزيل شبكة الارتفاع GeoTIFF
                  </button>
                </div>
              )}
              <label className="opacity-control" htmlFor="layer-opacity">
                <span>شفافية طبقة التحليل</span>
                <strong>{Math.round(opacity * 100)}%</strong>
              </label>
              <input
                id="layer-opacity"
                type="range"
                min="0"
                max="1"
                step="0.01"
                value={opacity}
                onChange={(event) => setOpacity(Number(event.target.value))}
              />
              <div className="formula-card">
                <span>المعادلة</span>
                <code>{analysis.response.formula}</code>
              </div>
              <div className="statistics-grid">
                <div><span>بكسلات صالحة</span><strong>{analysis.response.statistics.valid_pixel_count.toLocaleString("ar")}</strong></div>
                <div><span>متوسط</span><strong>{analysis.response.statistics.mean.toPrecision(4)}</strong></div>
                <div><span>وسيط</span><strong>{analysis.response.statistics.median.toPrecision(4)}</strong></div>
                <div><span>انحراف معياري</span><strong>{analysis.response.statistics.standard_deviation.toPrecision(4)}</strong></div>
                <div><span>حد أدنى / أعلى</span><strong>{analysis.response.statistics.min.toPrecision(4)} / {analysis.response.statistics.max.toPrecision(4)}</strong></div>
                <div><span>شذوذ MAD إحصائي</span><strong>{analysis.response.statistics.robust_outlier_pixels.toLocaleString("ar")} ({(analysis.response.statistics.robust_outlier_fraction * 100).toFixed(2)}%)</strong></div>
              </div>
              <p className="scientific-note">
                {analysis.response.statistics.outlier_method}. الشذوذ الإحصائي ليس اكتشافاً أثرياً أو عسكرياً.
              </p>
              <button className="button button-secondary button-wide" onClick={downloadGeoTiff}>
                تنزيل GeoTIFF الأصلي
              </button>
            </section>
          )}

          {analysis && (
            <section
              className="panel-section runner-panel"
              aria-label="المشغّلات الصامتة تحت السطح"
            >
              <div className="section-heading">
                <span className="step-number">05</span>
                <div>
                  <h2>المشغّلات الصامتة تحت السطح</h2>
                  <p>
                    ثلاثة مشغّلات مستقلة (Surfer · ESA SNAP 14 · QGIS 3.44 LTR)
                    تعمل صامتة على جهاز Windows بدون أي نافذة؛ كل تحليل يُجهّز
                    أولاً في حالة awaiting_permission ثم يُنفّذ مرة واحدة فقط
                    بإذنك الصريح. لا تُدمج مخرجات المحركات مع بعضها أبداً.
                  </p>
                </div>
              </div>

              <div className="runner-engine-status">
                {RUNNER_ENGINES.map((engine) => {
                  const info = RUNNER_ENGINE_INFO[engine];
                  const detection = runnerStatus?.engines[engine];
                  return (
                    <div className="runner-engine-row" key={engine}>
                      <span
                        className={`runner-engine-dot ${
                          detection
                            ? detection.installed
                              ? "dot-ok"
                              : "dot-missing"
                            : "dot-unknown"
                        }`}
                        aria-hidden="true"
                      />
                      <div>
                        <strong>{info.engine.toUpperCase()}</strong>
                        <p>
                          {detection
                            ? detection.detail
                            : runnerStatusError
                              ? "حالة المحرك غير متاحة."
                              : "جارٍ فحص المحركات..."}
                        </p>
                        {detection?.executable && (
                          <code>{detection.executable}</code>
                        )}
                      </div>
                    </div>
                  );
                })}
                <button
                  className="button button-quiet button-wide"
                  onClick={() => void loadRunnerStatus()}
                  disabled={runnerStatusBusy}
                >
                  {runnerStatusBusy
                    ? "جارٍ فحص المحركات..."
                    : "إعادة فحص المحركات والصورة"}
                </button>
              </div>
              {runnerStatusError && (
                <p className="message message-error" role="alert">
                  {runnerStatusError}
                </p>
              )}
              {!runnerStatus && !runnerStatusBusy && (
                <div className="notice notice-warning">
                  <strong>المشغّلات الصامتة غير متاحة حالياً</strong>
                  <span>
                    شغّل <code>start-bridge.bat</code> على جهاز Windows ثم أعد
                    الفحص. التجهيز (prepare) يرحّل الشبكة فقط ولا يشغّل أي
                    برنامج قبل إذنك الصريح في نافذة طلب الإذن.
                  </span>
                </div>
              )}

              <div className="runner-actions">
                {RUNNER_ENGINES.map((engine) => (
                  <button
                    key={engine}
                    className="button button-primary button-wide"
                    onClick={() => void handleRunnerRequest(engine)}
                    disabled={runnerBusyEngine !== null}
                  >
                    {runnerBusyEngine === engine ? (
                      <>
                        <span className="spinner" /> جارٍ التجهيز وطلب الإذن...
                      </>
                    ) : (
                      RUNNER_ENGINE_INFO[engine].title
                    )}
                  </button>
                ))}
              </div>
              {runnerError && (
                <p className="message message-error" role="alert">
                  {runnerError}
                </p>
              )}
              {runnerMessage && (
                <p className="message message-success" role="status">
                  {runnerMessage}
                </p>
              )}
              {runnerStageError && (
                <p className="message message-error" role="alert">
                  {runnerStageError}
                </p>
              )}
              {RUNNER_ENGINES.map((engine) => {
                const response = runnerResults[engine];
                if (!response) {
                  return null;
                }
                const info = RUNNER_ENGINE_INFO[engine];
                const layers = runnerStageCache[engine];
                const stageIndex = runnerStageIndex[engine];
                const selected = layers?.[stageIndex] ?? null;
                return (
                  <article
                    className={`runner-result-card runner-result-${engine}`}
                    key={engine}
                  >
                    <header>
                      <strong>{info.nameAr}</strong>
                      <span className="runner-job-id">
                        مهمة {response.job_id.slice(0, 12)}…
                      </span>
                    </header>
                    <dl className="runner-facts">
                      <div>
                        <dt>الحالة</dt>
                        <dd>{response.status}</dd>
                      </div>
                      <div>
                        <dt>فلتر التحليل</dt>
                        <dd>{response.analysis_filter ?? "—"}</dd>
                      </div>
                      <div>
                        <dt>البصمات المعدنية (من المشغّل)</dt>
                        <dd>{response.result.metallic_spike_count ?? 0}</dd>
                      </div>
                      <div>
                        <dt>مجلد المشغّلات</dt>
                        <dd>
                          <code>
                            {response.result.workspaces_dir ??
                              response.workspaces_dir}
                          </code>
                        </dd>
                      </div>
                    </dl>
                    {engine === "surfer" && response.result.surfer_com && (
                      <p className="runner-tool-detail">
                        Surfer COM:{" "}
                        {response.result.surfer_com.ok ? "نجح" : "لم ينجح"} ·
                        فُتحت مخفية{" "}
                        {response.result.surfer_com.grids_opened ?? 0} شبكات ·
                        خرائط كانتر{" "}
                        {response.result.surfer_com.contour_maps_added ?? 0} ·{" "}
                        {response.result.surfer_com.detail}
                      </p>
                    )}
                    {engine === "snap" && response.result.snap && (
                      <p className="runner-tool-detail">
                        gpt.exe: {response.result.snap.executable} · كود الخروج{" "}
                        {response.result.snap.exit_code}
                      </p>
                    )}
                    {engine === "qgis" && response.result.qgis && (
                      <p className="runner-tool-detail">
                        qgis_process: {response.result.qgis.executable} · كود
                        الخروج {response.result.qgis.exit_code}
                      </p>
                    )}
                    <p className="runner-outputs">
                      المخرجات الرسمية:{" "}
                      {(response.result.outputs ?? []).join(" · ") || "—"}
                    </p>

                    <div
                      className="runner-stage-switcher"
                      role="group"
                      aria-label={`مراحل ومخرجات محرك ${info.engine.toUpperCase()}`}
                    >
                      {info.stageLabels.map((label, index) => (
                        <Fragment key={label}>
                          {index > 0 && engine === "surfer" && (
                            <span
                              className="runner-stage-arrow"
                              aria-hidden="true"
                            >
                              ←
                            </span>
                          )}
                          <button
                            className={`button ${
                              index === stageIndex
                                ? "runner-stage-button-active"
                                : "button-quiet"
                            }`}
                            onClick={() => void selectRunnerStage(engine, index)}
                            disabled={runnerStageBusy === engine}
                            aria-pressed={index === stageIndex}
                          >
                            {label}
                          </button>
                        </Fragment>
                      ))}
                    </div>
                    {!layers && runnerStageBusy !== engine && (
                      <p className="inline-hint">
                        اختر مرحلة لتُحسب معاينتها من الراستر الحقيقي وتُحمّل
                        مستقلاً في عرض 2D على الخريطة.
                      </p>
                    )}
                    {runnerStageBusy === engine && (
                      <p className="inline-hint">
                        <span className="spinner" /> جارٍ حساب معاينة المراحل
                        من الراستر الحقيقي...
                      </p>
                    )}
                    {selected && (
                      <div className="runner-stage-details">
                        <p className="runner-stage-label">
                          <strong>{selected.label}</strong> —{" "}
                          {selected.description}
                        </p>
                        <div className="statistics-grid">
                          <div>
                            <span>بكسلات صالحة</span>
                            <strong>
                              {selected.statistics.count.toLocaleString("ar")}
                            </strong>
                          </div>
                          <div>
                            <span>أدنى / أعلى</span>
                            <strong>
                              {selected.statistics.min.toPrecision(4)} /{" "}
                              {selected.statistics.max.toPrecision(4)}
                            </strong>
                          </div>
                          <div>
                            <span>المتوسط</span>
                            <strong>
                              {selected.statistics.mean.toPrecision(4)}
                            </strong>
                          </div>
                          <div>
                            <span>انحراف معياري</span>
                            <strong>
                              {selected.statistics.std.toPrecision(4)}
                            </strong>
                          </div>
                        </div>
                        <p className="scientific-note">
                          {selected.previewNote}
                        </p>
                        <p className="field-note">
                          تُعرض معاينة 2D الحالية على الخريطة (محرك واحد فقط في
                          كل مرة — لا تُدمج مخرجات المحركات مع بعضها).
                        </p>
                        <button
                          className="button button-secondary button-wide"
                          onClick={() => void openRunner3D(engine, stageIndex)}
                          disabled={runnerStageBusy === engine}
                        >
                          {runnerStageBusy === engine ? (
                            <>
                              <span className="spinner" /> جارٍ الحساب...
                            </>
                          ) : (
                            `3D Subsurface View · ${info.stageLabels[stageIndex]}`
                          )}
                        </button>
                      </div>
                    )}
                    <button
                      className="button button-secondary button-wide"
                      onClick={() => downloadRunnerReport(engine)}
                    >
                      {info.reportLabel}
                    </button>
                  </article>
                );
              })}
            </section>
          )}

          {(inspectionBusy || inspectionError || inspection) && (
            <section className="panel-section target-inspection" aria-live="polite">
              <div className="section-heading">
                <span className="step-number">◎</span>
                <div>
                  <h2>بطاقة فحص الهدف</h2>
                  <p>قراءة قيمة البيكسل والارتفاع الحقيقي عند النقطة المختارة</p>
                </div>
              </div>
              {inspectionBusy && (
                <p className="inline-hint"><span className="spinner" /> جارٍ فحص GeoTIFF وCopernicus DEM...</p>
              )}
              {inspectionError && (
                <p className="message message-error" role="alert">{inspectionError}</p>
              )}
              {inspection && (
                <>
                  <div className="statistics-grid">
                    <div>
                      <span>خط الطول</span>
                      <strong>{inspection.longitude.toFixed(6)}</strong>
                    </div>
                    <div>
                      <span>خط العرض</span>
                      <strong>{inspection.latitude.toFixed(6)}</strong>
                    </div>
                    <div>
                      <span>قيمة البيكسل الفيزيائية</span>
                      <strong>{inspection.pixel_value.toPrecision(6)} {inspection.units}</strong>
                    </div>
                    <div>
                      <span>متوسط الجوار ({inspection.valid_neighbor_pixels} بيكسل)</span>
                      <strong>
                        {inspection.local_mean === null
                          ? "غير متاح"
                          : inspection.local_mean.toPrecision(6)}
                      </strong>
                    </div>
                    <div>
                      <span>الانحراف المعياري المحلي</span>
                      <strong>
                        {inspection.local_standard_deviation === null
                          ? "غير متاح"
                          : inspection.local_standard_deviation.toPrecision(5)}
                      </strong>
                    </div>
                    <div>
                      <span>Anomaly Z-Score</span>
                      <strong>
                        {inspection.anomaly_z_score === null
                          ? "غير متاح"
                          : inspection.anomaly_z_score.toFixed(3)}
                      </strong>
                    </div>
                    <div>
                      <span>ارتفاع Copernicus DEM GLO-30</span>
                      <strong>{inspection.elevation_m.toFixed(2)} {inspection.elevation_unit}</strong>
                    </div>
                    <div>
                      <span>مرجع الارتفاع الرأسي</span>
                      <strong>{inspection.vertical_reference}</strong>
                    </div>
                  </div>
                  <p className="scientific-note">
                    {inspection.z_score_method}. مصدر الارتفاع: {inspection.elevation_source} ({inspection.stac_item_id}).
                    يدعم نموذج البيانات تكامل أسطح DSM مع محصولات الاختراق تحت السطح
                    لرادارات L/P-band (NISAR، ALOS-2، BIOMASS) وشبكات الأعماق
                    الجيوفيزيائية، بعمق ديناميكي يتبع النطاق الترددي وحساس المصدر.
                    الترخيص: {inspection.license}.
                  </p>
                  <p className="scientific-note">{inspection.scientific_note}</p>
                  <div className="geometry-actions">
                    <button className="button button-secondary" onClick={copyInspectedCoordinates}>
                      نسخ الإحداثيات
                    </button>
                    <button className="button button-quiet" onClick={exportInspectedPoint}>
                      تصدير النقطة GeoJSON
                    </button>
                  </div>
                  {inspectionActionMessage && (
                    <p className="message message-success" role="status">{inspectionActionMessage}</p>
                  )}
                </>
              )}
            </section>
          )}
        </aside>

        <section className="map-workspace" aria-label="خريطة منطقة الدراسة">
          <div className="map-toolbar">
            <div>
              <span className="map-kicker">خريطة أساس حقيقية</span>
              <h2>شمال أفريقيا</h2>
            </div>
            <div className="map-toolbar-actions">
              <div className="basemap-toggle" role="group" aria-label="طبقة الأساس">
                <button
                  type="button"
                  className={
                    basemap === "satellite"
                      ? "basemap-toggle-button is-active"
                      : "basemap-toggle-button"
                  }
                  onClick={() => setBasemap("satellite")}
                  aria-pressed={basemap === "satellite"}
                >
                  🛰️ قمر صناعي
                </button>
                <button
                  type="button"
                  className={
                    basemap === "map"
                      ? "basemap-toggle-button is-active"
                      : "basemap-toggle-button"
                  }
                  onClick={() => setBasemap("map")}
                  aria-pressed={basemap === "map"}
                >
                  🗺️ خريطة
                </button>
              </div>
              {geometry && (
                <span className="map-state"><span className="status-dot" /> منطقة الدراسة جاهزة</span>
              )}
              {analysis && (
                <button className="map-clear-button" onClick={clearAnalysisOverlay}>
                  إخفاء طبقة التحليل
                </button>
              )}
            </div>
          </div>
          <div className="map-frame">
            <div ref={mapContainerRef} className="map-canvas" />
            {!mapReady && !mapError && <div className="map-loading"><span className="spinner" /> تحميل خريطة الأساس...</div>}
            {mapError && <div className="map-loading" role="alert">{mapError}</div>}
            <div className="map-guidance">
              {isDrawing
                ? "انقر لإضافة رؤوس المضلع"
                : analysis
                  ? "انقر على طبقة التحليل لفحص قيمة البيكسل والارتفاع"
                  : "استخدم أدوات التكبير والتحريك أو ابدأ برسم منطقة"}
            </div>
            {analysis && (
              <div className="map-legend-card">
                <span>تدرج متصل · Viridis</span>
                <div className="legend-ramp" />
                <small>الشفافية قابلة للتعديل من لوحة النتائج</small>
              </div>
            )}
            {subsurface3DActive && analysis && elevationGrid && (
              <Suspense
                fallback={
                  <div className="map-loading">
                    <span className="spinner" /> تحميل محرك العرض ثلاثي الأبعاد…
                  </div>
                }
              >
                <Subsurface3DViewer
                  analysisBlob={analysis.response.blob}
                  crs={analysis.response.crs}
                  statistics={analysis.response.statistics}
                  units={analysis.response.units}
                  analysisLabel={analysis.response.formula}
                  elevationGrid={elevationGrid}
                  onClose={() => setSubsurface3DActive(false)}
                />
              </Suspense>
            )}
            {runner3D &&
              analysis &&
              elevationGrid &&
              runnerStageRasterSource &&
              runnerStageStatistics && (
                <Suspense
                  fallback={
                    <div className="map-loading">
                      <span className="spinner" /> جارٍ تحميل عارض 3D تحت
                      السطح لمحرك {runner3D.engine.toUpperCase()}...
                    </div>
                  }
                >
                  <Subsurface3DViewer
                    stageRaster={runnerStageRasterSource}
                    crs={analysis.response.crs}
                    statistics={runnerStageStatistics}
                    units={
                      runnerStageCache[runner3D.engine]?.[runner3D.stageIndex]
                        ?.units ?? analysis.response.units
                    }
                    analysisLabel={`${RUNNER_ENGINE_INFO[runner3D.engine].nameAr} · ${
                      runnerStageCache[runner3D.engine]?.[runner3D.stageIndex]
                        ?.label ?? "مرحلة المشغّل"
                    }`}
                    elevationGrid={elevationGrid}
                    onClose={() => setRunner3D(null)}
                  />
                </Suspense>
              )}
          </div>
          <div className="map-footer">
            <span>
              {basemap === "satellite"
                ? "Esri World Imagery · طبقة الأساس عالية الدقة من أقمار الصناعية"
                : "© OpenStreetMap contributors · طبقة الأساس من خوادم OSM"}
            </span>
            <span>
              {threeDActive
                ? "التضاريس: Copernicus DEM GLO-30 · ارتفاع حقيقي مع دعم محصولات الاختراق تحت السطح"
                : `التحليل: ${analysis ? "GeoTIFF حقيقي من واجهة المعالجة" : "لم تُحمّل طبقة تحليل"}`}
            </span>
          </div>
          <div className="research-disclaimer">
            <strong>الشفافية العلمية</strong>
            <p>
              النسب الطيفية وSAVI تصف انعكاس السطح الطيفي؛ تتيح رادارات L-band وP-band
              (NISAR، ALOS-2، BIOMASS، SAOCOM) فحص ما تحت السطح بعمق ديناميكي يتبع
              النطاق الترددي وتركيب الوسط، بينما يظل رادار C-band محدود الاختراق؛
              وتستلزم جميع التفسيرات معايرة المشهد وسياقاً متعدد الأزمنة وتحققاً ميدانياً.
            </p>
          </div>
        </section>
      </div>

      {permissionRequest && (
        <div
          className="permission-overlay"
          role="presentation"
          onClick={handleRunnerPermissionCancel}
        >
          <div
            className="permission-modal"
            role="dialog"
            aria-modal="true"
            aria-labelledby="permission-modal-title"
            onClick={(event) => event.stopPropagation()}
          >
            <h3 id="permission-modal-title">طلب إذن التشغيل الصامت</h3>
            <p className="permission-subtitle">
              {RUNNER_ENGINE_INFO[permissionRequest.engine].nameAr} — المحرك{" "}
              <code>{permissionRequest.engine}</code>
            </p>

            <section>
              <h4>حالة الملف القابل للتنفيذ المكتشفة</h4>
              {(() => {
                const detection =
                  runnerStatus?.engines[permissionRequest.engine];
                if (!detection) {
                  return (
                    <p className="runner-tool-detail">
                      حالة المحرك غير متاحة حالياً؛ شغّل{" "}
                      <code>start-bridge.bat</code> على جهاز Windows ثم أعد
                      الفحص قبل منح الإذن.
                    </p>
                  );
                }
                return (
                  <div className="runner-engine-row">
                    <span
                      className={`runner-engine-dot ${
                        detection.installed ? "dot-ok" : "dot-missing"
                      }`}
                      aria-hidden="true"
                    />
                    <div>
                      <strong>
                        {detection.installed
                          ? "البرنامج مكتشف وجاهز"
                          : "البرنامج غير مكتشف"}
                      </strong>
                      <p>{detection.detail}</p>
                      {detection.executable && (
                        <code>{detection.executable}</code>
                      )}
                    </div>
                  </div>
                );
              })()}
              {runnerStatus?.engines[permissionRequest.engine] &&
                !runnerStatus.engines[permissionRequest.engine]?.installed && (
                  <div className="notice notice-warning">
                    <strong>تحذير</strong>
                    <span>
                      البرنامج غير مكتشف على هذا الجهاز؛ سيُرفض التشغيل الصامت
                      عند المنح (خطأ 503). التجهيز نفسه آمن ولن يشغّل أي شيء.
                    </span>
                  </div>
                )}
            </section>
            <section>
              <h4>الشبكة تحت السطح المرحّلة (prepare)</h4>
              <dl>
                <dt>job_id</dt>
                <dd>
                  <code>{permissionRequest.prepare.job_id}</code>
                </dd>
                <dt>engine</dt>
                <dd>
                  <code>{permissionRequest.prepare.engine}</code>
                </dd>
                <dt>الحالة</dt>
                <dd>
                  <code>{permissionRequest.prepare.status}</code> — لن يُنفَّذ
                  شيء قبل موافقتك
                </dd>
                <dt>فلتر التحليل</dt>
                <dd>
                  <code>{permissionRequest.prepare.analysis_filter ?? "—"}</code>
                </dd>
                <dt>المدخل</dt>
                <dd>
                  <code>input.tif</code> — راستر التحليل الحقيقي نفسه (حتى 64
                  MiB)
                </dd>
                <dt>مجلد المشغّلات</dt>
                <dd>
                  <code>{permissionRequest.prepare.workspaces_dir}</code>
                </dd>
              </dl>
              <p className="permission-note">
                {permissionRequest.prepare.message}
              </p>
            </section>

            <section>
              <h4>المرشحات الدقيقة التي ستُنفَّذ</h4>
              <ul>
                {RUNNER_ENGINE_INFO[permissionRequest.engine].pipeline.map(
                  (line) => (
                    <li key={line}>{line}</li>
                  ),
                )}
              </ul>
              <p className="permission-note">
                يُرسل فلتر التحليل الأساسي في ترويسة X-Analysis-Filter؛
                المعاينات اللاحقة في 2D/3D تُحسب محلياً من الراستر نفسه وفق
                خوارزميات المشغّل، والتقرير المستقل يُولَّد من استجابة التشغيل
                الحقيقية.
              </p>
            </section>

            {runnerError && (
              <p className="message message-error" role="alert">
                {runnerError}
              </p>
            )}
            <div className="permission-actions">
              <button
                className="button button-primary"
                onClick={() => void handleRunnerPermissionConfirm()}
                disabled={runnerBusyEngine !== null}
              >
                {runnerBusyEngine === permissionRequest.engine ? (
                  <>
                    <span className="spinner" /> جارٍ التشغيل الصامت...
                  </>
                ) : (
                  "موافق · بدء التحليل الصامت"
                )}
              </button>
              <button
                className="button button-quiet"
                onClick={handleRunnerPermissionCancel}
              >
                إلغاء
              </button>
            </div>
          </div>
        </div>
      )}
    </main>
  );
}

export default App;
