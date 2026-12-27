import { useCallback, useEffect, useRef, useState } from "react";
import * as THREE from "three";
import { OrbitControls } from "three/examples/jsm/controls/OrbitControls.js";
import { fromArrayBuffer } from "geotiff";
import proj4 from "proj4";
import { apiUrl } from "../api";
import type { AnalysisStatistics, ElevationGridResponse } from "../api";
import { getUtmDefinition } from "../geoTiffRenderer";

export type SubsurfaceColormap = "viridis" | "inferno" | "turbo";

export interface SubsurfaceNodeReadout {
  longitude: number;
  latitude: number;
  elevationM: number | null;
  anomalyValue: number | null;
  zScore: number | null;
  depthM: number | null;
  units: string;
}

/**
 * A precomputed stage raster (client-side runner preview) handed directly to
 * the viewer instead of a GeoTIFF blob. Geometry follows the geotiff.js
 * convention: `resolutionY` is negative for north-up rasters.
 */
export interface StageRasterSource {
  values: Float64Array;
  width: number;
  height: number;
  originX: number;
  originY: number;
  resolutionX: number;
  resolutionY: number;
}

export interface Subsurface3DViewerProps {
  /** The real analysis GeoTIFF; omit when rendering a `stageRaster` preview. */
  analysisBlob?: Blob;
  /** An independent runner stage layer; takes precedence over `analysisBlob`. */
  stageRaster?: StageRasterSource;
  crs: string;
  statistics: AnalysisStatistics;
  units: string;
  analysisLabel: string;
  elevationGrid: ElevationGridResponse;
  onClose: () => void;
}

/** Depth convention shared with the 2D anomaly extrusions in geoTiffRenderer:
 *  30 metres of estimated penetration per |Z-score| unit. Relative estimate
 *  driven by the loaded raster only — never a fabricated depth. */
const METRES_PER_Z_UNIT = 30;

/** Horizontal scene half-extent in world units (real metres are normalised
 *  onto this fixed span; only the vertical axis is exaggerated). */
const SCENE_HALF_EXTENT = 50;

const COLOR_STOPS: Record<SubsurfaceColormap, string[]> = {
  viridis: [
    "#440154", "#482878", "#3e4989", "#31688e", "#26828e",
    "#1f9e89", "#35b779", "#6ece58", "#b5de2b", "#fde725",
  ],
  inferno: [
    "#000004", "#1b0c41", "#4a0c6b", "#781c6d", "#a52c60",
    "#cf4446", "#ed6925", "#fb9a06", "#f7d03c", "#fcffa4",
  ],
  turbo: [
    "#30123b", "#4457cd", "#3599f2", "#1fc9a9", "#5fe44d",
    "#b3df20", "#f9d423", "#f98e2b", "#e05038", "#7a0403",
  ],
};

function hexToRgb(hex: string): [number, number, number] {
  const value = Number.parseInt(hex.slice(1), 16);
  return [(value >> 16) & 255, (value >> 8) & 255, value & 255];
}

function buildColorLut(stops: string[]): Uint8Array {
  const rgb = stops.map(hexToRgb);
  const lut = new Uint8Array(256 * 3);
  for (let index = 0; index < 256; index += 1) {
    const scaled = (index / 255) * (rgb.length - 1);
    const start = Math.floor(scaled);
    const end = Math.min(start + 1, rgb.length - 1);
    const fraction = scaled - start;
    for (let channel = 0; channel < 3; channel += 1) {
      lut[index * 3 + channel] = Math.round(
        rgb[start][channel] * (1 - fraction) + rgb[end][channel] * fraction,
      );
    }
  }
  return lut;
}

const COLOR_LUTS: Record<SubsurfaceColormap, Uint8Array> = {
  viridis: buildColorLut(COLOR_STOPS.viridis),
  inferno: buildColorLut(COLOR_STOPS.inferno),
  turbo: buildColorLut(COLOR_STOPS.turbo),
};

interface GridData {
  nodesPerSide: number;
  /** Node world positions (X east / Z south, centred on the AOI). */
  worldX: Float32Array;
  worldZ: Float32Array;
  /** Node coordinates in the analysis raster CRS (UTM metres). */
  utmX: Float64Array;
  utmY: Float64Array;
  elevation: Float64Array;
  anomalyValue: Float64Array;
  zScore: Float64Array;
  depthM: Float64Array;
  /** Normalised colour parameters per node (0..1). */
  tSurface: Float32Array;
  tAnomaly: Float32Array;
  validSurface: Uint8Array;
  validAnomaly: Uint8Array;
  elevationMin: number;
  elevationMax: number;
  depthMax: number;
}

interface LoadedRasters {
  grid: GridData;
  utmDefinition: string;
  /** Normalized raster drape texture (row 0 = north = texture v=0). */
  dataTexture: THREE.DataTexture;
}

/** Earth-surface sanity bounds for Copernicus GLO-30-style DEM values;
 *  anything outside (e.g. -32768 nodata sentinels) is treated as a hole. */
const DEM_MIN_METRES = -1000;
const DEM_MAX_METRES = 9000;

async function loadGridData(
  blob: Blob | null,
  stageRaster: StageRasterSource | null,
  crs: string,
  statistics: AnalysisStatistics,
  elevationGrid: ElevationGridResponse,
): Promise<LoadedRasters> {
  const utmDefinition = getUtmDefinition(crs);

  let rasterWidth: number;
  let rasterHeight: number;
  let values: ArrayLike<number>;
  let originX: number;
  let originY: number;
  let resolutionX: number;
  let resolutionY: number;

  if (stageRaster) {
    // Independent runner stage preview: geometry and values come precomputed.
    rasterWidth = stageRaster.width;
    rasterHeight = stageRaster.height;
    values = stageRaster.values;
    originX = stageRaster.originX;
    originY = stageRaster.originY;
    resolutionX = stageRaster.resolutionX;
    resolutionY = stageRaster.resolutionY;
  } else if (blob) {
    const tiff = await fromArrayBuffer(await blob.arrayBuffer());
    const image = await tiff.getImage();
    rasterWidth = image.getWidth();
    rasterHeight = image.getHeight();
    const raster = await image.readRasters({ samples: [0] });
    values = raster[0];
    [originX, originY] = image.getOrigin();
    [resolutionX, resolutionY] = image.getResolution();
  } else {
    throw new Error("لا توجد شبكة راستر لبناء النموذج ثلاثي الأبعاد.");
  }

  const demResponse = await fetch(apiUrl(elevationGrid.grid_download_url));
  if (!demResponse.ok) {
    throw new Error(
      `تعذر تنزيل شبكة الارتفاع الحقيقية (HTTP ${demResponse.status}).`,
    );
  }
  const demTiff = await fromArrayBuffer(await demResponse.arrayBuffer());
  const demImage = await demTiff.getImage();
  const demRaster = await demImage.readRasters({ samples: [0] });
  const demValues = demRaster[0];
  const demWidth = demImage.getWidth();
  const demHeight = demImage.getHeight();
  const [demOriginX, demOriginY] = demImage.getOrigin();
  const [demResolutionX, demResolutionY] = demImage.getResolution();

  const nodesPerSide = Math.max(
    24,
    Math.min(
      200,
      Math.floor(Math.sqrt(Math.min(rasterWidth * rasterHeight, 40000))),
    ),
  );

  const nodeCount = nodesPerSide * nodesPerSide;
  const grid: GridData = {
    nodesPerSide,
    worldX: new Float32Array(nodeCount),
    worldZ: new Float32Array(nodeCount),
    utmX: new Float64Array(nodeCount),
    utmY: new Float64Array(nodeCount),
    elevation: new Float64Array(nodeCount),
    anomalyValue: new Float64Array(nodeCount),
    zScore: new Float64Array(nodeCount),
    depthM: new Float64Array(nodeCount),
    tSurface: new Float32Array(nodeCount),
    tAnomaly: new Float32Array(nodeCount),
    validSurface: new Uint8Array(nodeCount),
    validAnomaly: new Uint8Array(nodeCount),
    elevationMin: Number.POSITIVE_INFINITY,
    elevationMax: Number.NEGATIVE_INFINITY,
    depthMax: 0,
  };

  const standardDeviation = statistics.standard_deviation;
  let anomalyLow = Number.POSITIVE_INFINITY;
  let anomalyHigh = Number.NEGATIVE_INFINITY;

  for (let row = 0; row < nodesPerSide; row += 1) {
    const sourceRow = Math.min(
      rasterHeight - 1,
      Math.floor(((row + 0.5) * rasterHeight) / nodesPerSide),
    );
    for (let column = 0; column < nodesPerSide; column += 1) {
      const node = row * nodesPerSide + column;
      const sourceColumn = Math.min(
        rasterWidth - 1,
        Math.floor(((column + 0.5) * rasterWidth) / nodesPerSide),
      );
      const utmX = originX + (sourceColumn + 0.5) * resolutionX;
      const utmY = originY + (sourceRow + 0.5) * resolutionY;
      grid.utmX[node] = utmX;
      grid.utmY[node] = utmY;

      const anomaly = Number(values[sourceRow * rasterWidth + sourceColumn]);
      if (Number.isFinite(anomaly)) {
        grid.validAnomaly[node] = 1;
        grid.anomalyValue[node] = anomaly;
        const zScore =
          Number.isFinite(standardDeviation) && standardDeviation > 0
            ? (anomaly - statistics.mean) / standardDeviation
            : 0;
        grid.zScore[node] = zScore;
        grid.depthM[node] = Math.abs(zScore) * METRES_PER_Z_UNIT;
        grid.depthMax = Math.max(grid.depthMax, grid.depthM[node]);
        anomalyLow = Math.min(anomalyLow, anomaly);
        anomalyHigh = Math.max(anomalyHigh, anomaly);
      } else {
        grid.anomalyValue[node] = Number.NaN;
      }

      const demColumn = Math.floor((utmX - demOriginX) / demResolutionX);
      const demRow = Math.floor((utmY - demOriginY) / demResolutionY);
      if (
        demColumn >= 0 &&
        demColumn < demWidth &&
        demRow >= 0 &&
        demRow < demHeight
      ) {
        const elevation = Number(demValues[demRow * demWidth + demColumn]);
        if (
          Number.isFinite(elevation) &&
          elevation >= DEM_MIN_METRES &&
          elevation <= DEM_MAX_METRES
        ) {
          grid.validSurface[node] = 1;
          grid.elevation[node] = elevation;
          grid.elevationMin = Math.min(grid.elevationMin, elevation);
          grid.elevationMax = Math.max(grid.elevationMax, elevation);
        } else {
          grid.elevation[node] = Number.NaN;
        }
      } else {
        grid.elevation[node] = Number.NaN;
      }
    }
  }

  if (!Number.isFinite(grid.elevationMin)) {
    throw new Error("شبكة الارتفاع لا تحتوي بكسلات صالحة داخل منطقة الدراسة.");
  }
  const elevationSpan = grid.elevationMax - grid.elevationMin;
  const anomalySpan = anomalyHigh > anomalyLow ? anomalyHigh - anomalyLow : 1;
  for (let node = 0; node < nodeCount; node += 1) {
    if (grid.validSurface[node] === 1) {
      grid.tSurface[node] =
        elevationSpan > 0
          ? (grid.elevation[node] - grid.elevationMin) / elevationSpan
          : 0.5;
    }
    if (grid.validAnomaly[node] === 1) {
      grid.tAnomaly[node] = (grid.anomalyValue[node] - anomalyLow) / anomalySpan;
    }
  }

  // World placement: centre on the AOI, normalise the larger horizontal span
  // onto the fixed scene extent; keep true east/north orientation.
  const centreX = originX + (rasterWidth / 2) * resolutionX;
  const centreY = originY + (rasterHeight / 2) * resolutionY;
  const spanX = Math.abs(rasterWidth * resolutionX);
  const spanY = Math.abs(rasterHeight * resolutionY);
  const horizontalScale =
    (SCENE_HALF_EXTENT * 2) / Math.max(spanX, spanY, 1e-6);
  for (let node = 0; node < nodeCount; node += 1) {
    grid.worldX[node] = (grid.utmX[node] - centreX) * horizontalScale;
    grid.worldZ[node] = -(grid.utmY[node] - centreY) * horizontalScale;
  }

  // Drape texture: the raw analysis GeoTIFF / runner stage raster normalized
  // to 0..1 over its valid value range, resampled to at most 512 px per side.
  // DataTexture rows are unflipped, so raster row 0 (north, top) maps to
  // texture v=0 exactly like the grid UVs built in makeLayerGeometry.
  const textureStride = Math.max(
    1,
    Math.ceil(Math.max(rasterWidth, rasterHeight) / 512),
  );
  const textureWidth = Math.max(1, Math.ceil(rasterWidth / textureStride));
  const textureHeight = Math.max(1, Math.ceil(rasterHeight / textureStride));
  const textureData = new Uint8Array(textureWidth * textureHeight * 4);
  const textureRange = anomalyHigh > anomalyLow ? anomalyHigh - anomalyLow : 1;
  for (let textureRow = 0; textureRow < textureHeight; textureRow += 1) {
    const sourceRow = Math.min(rasterHeight - 1, textureRow * textureStride);
    for (
      let textureColumn = 0;
      textureColumn < textureWidth;
      textureColumn += 1
    ) {
      const sourceColumn = Math.min(
        rasterWidth - 1,
        textureColumn * textureStride,
      );
      const value = Number(values[sourceRow * rasterWidth + sourceColumn]);
      const offset = (textureRow * textureWidth + textureColumn) * 4;
      if (Number.isFinite(value) && Number.isFinite(anomalyLow)) {
        const normalized = Math.min(
          1,
          Math.max(0, (value - anomalyLow) / textureRange),
        );
        textureData[offset] = Math.round(normalized * 255);
        textureData[offset + 3] = 255;
      }
    }
  }
  const dataTexture = new THREE.DataTexture(
    textureData,
    textureWidth,
    textureHeight,
    THREE.RGBAFormat,
  );
  dataTexture.magFilter = THREE.LinearFilter;
  dataTexture.minFilter = THREE.LinearFilter;
  dataTexture.needsUpdate = true;

  return { grid, utmDefinition, dataTexture };
}

const LAYER_VERTEX_SHADER = /* glsl */ `
attribute vec3 aColor;
attribute float aAlpha;
varying vec3 vColor;
varying float vAlpha;
varying vec3 vNormalWorld;
varying vec3 vWorldPos;
varying vec2 vUv;
void main() {
  vColor = aColor;
  vAlpha = aAlpha;
  vNormalWorld = normalize(mat3(modelMatrix) * normal);
  vec4 worldPosition = modelMatrix * vec4(position, 1.0);
  vWorldPos = worldPosition.xyz;
  vUv = uv;
  gl_Position = projectionMatrix * viewMatrix * worldPosition;
}
`;

const LAYER_FRAGMENT_SHADER = /* glsl */ `
uniform float uOpacity;
uniform sampler2D uDataTex;
uniform sampler2D uLutTex;
uniform float uUseTexture;
varying vec3 vColor;
varying float vAlpha;
varying vec3 vNormalWorld;
varying vec3 vWorldPos;
varying vec2 vUv;
void main() {
  if (vAlpha < 0.02) discard;
  vec3 normalDirection = normalize(vNormalWorld);
  // Realistic directional sun light.
  vec3 lightDirection = normalize(vec3(0.45, 0.85, 0.35));
  float diffuse = max(dot(normalDirection, lightDirection), 0.0);
  // Hemisphere sky/ground ambient bounce for believable relief shading.
  float hemisphereMix = 0.5 + 0.5 * normalDirection.y;
  vec3 ambient = mix(vec3(0.17, 0.14, 0.11), vec3(0.42, 0.50, 0.62), hemisphereMix);
  // Soft Blinn-Phong sheen so elevation relief reads clearly.
  vec3 viewDirection = normalize(cameraPosition - vWorldPos);
  vec3 halfDirection = normalize(lightDirection + viewDirection);
  float specular = pow(max(dot(normalDirection, halfDirection), 0.0), 32.0) * 0.16;
  // Raster texture drape: normalized stage/GeoTIFF values through the
  // active colormap LUT, blended with the vertex colormap when disabled.
  float dataValue = texture2D(uDataTex, vUv).r;
  vec3 textureColor = texture2D(uLutTex, vec2(dataValue, 0.5)).rgb;
  vec3 baseColor = mix(vColor, textureColor, uUseTexture);
  vec3 color = baseColor * (ambient + 0.85 * diffuse) + vec3(specular);
  gl_FragColor = vec4(color, vAlpha * uOpacity);
}
`;

interface ViewerScene {
  renderer: THREE.WebGLRenderer;
  scene: THREE.Scene;
  camera: THREE.PerspectiveCamera;
  controls: OrbitControls;
  surfaceGeometry: THREE.BufferGeometry;
  subsurfaceGeometry: THREE.BufferGeometry;
  surfaceMaterial: THREE.ShaderMaterial;
  subsurfaceMaterial: THREE.ShaderMaterial;
  surfaceMesh: THREE.Mesh;
  subsurfaceMesh: THREE.Mesh;
  dataTexture: THREE.DataTexture;
  lutTexture: THREE.DataTexture;
  marker: THREE.Mesh;
  markerGeometry: THREE.SphereGeometry;
  markerMaterial: THREE.MeshBasicMaterial;
  positionSurface: THREE.BufferAttribute;
  positionSubsurface: THREE.BufferAttribute;
  alphaSurface: THREE.BufferAttribute;
  alphaSubsurface: THREE.BufferAttribute;
  colorSurface: THREE.BufferAttribute;
  colorSubsurface: THREE.BufferAttribute;
  vertexNode: Int32Array;
  grid: GridData;
  utmDefinition: string;
  units: string;
  viewTopY: number;
  viewBottomY: number;
}

function makeLayerGeometry(grid: GridData): {
  geometry: THREE.BufferGeometry;
  vertexNode: Int32Array;
} {
  const nodeCount = grid.nodesPerSide * grid.nodesPerSide;
  const positions = new Float32Array(nodeCount * 3);
  const colors = new Float32Array(nodeCount * 3);
  const alphas = new Float32Array(nodeCount);
  const uvs = new Float32Array(nodeCount * 2);

  for (let node = 0; node < nodeCount; node += 1) {
    positions[node * 3] = grid.worldX[node];
    positions[node * 3 + 1] = 0;
    positions[node * 3 + 2] = grid.worldZ[node];
    const row = Math.floor(node / grid.nodesPerSide);
    const column = node % grid.nodesPerSide;
    // Raster UV: row 0 (north, raster top) → v=0 matches the unflipped
    // DataTexture rows produced in loadGridData.
    uvs[node * 2] = column / (grid.nodesPerSide - 1);
    uvs[node * 2 + 1] = row / (grid.nodesPerSide - 1);
  }

  const cellsPerSide = grid.nodesPerSide - 1;
  const indices = new Uint32Array(cellsPerSide * cellsPerSide * 6);
  let index = 0;
  for (let row = 0; row < cellsPerSide; row += 1) {
    for (let column = 0; column < cellsPerSide; column += 1) {
      const northWest = row * grid.nodesPerSide + column;
      const northEast = northWest + 1;
      const southWest = northWest + grid.nodesPerSide;
      const southEast = southWest + 1;
      indices[index] = northWest;
      indices[index + 1] = southWest;
      indices[index + 2] = northEast;
      indices[index + 3] = northEast;
      indices[index + 4] = southWest;
      indices[index + 5] = southEast;
      index += 6;
    }
  }

  const geometry = new THREE.BufferGeometry();
  geometry.setAttribute("position", new THREE.BufferAttribute(positions, 3));
  geometry.setAttribute("aColor", new THREE.BufferAttribute(colors, 3));
  geometry.setAttribute("aAlpha", new THREE.BufferAttribute(alphas, 1));
  geometry.setAttribute("uv", new THREE.BufferAttribute(uvs, 2));
  geometry.setIndex(new THREE.BufferAttribute(indices, 1));
  // Indexed topology → computeVertexNormals averages the shared corners,
  // giving smooth per-vertex normals across the relief instead of flat
  // per-facet shading.
  geometry.computeVertexNormals();

  const vertexNode = new Int32Array(nodeCount);
  for (let node = 0; node < nodeCount; node += 1) {
    vertexNode[node] = node;
  }
  return { geometry, vertexNode };
}

function disposeScene(viewer: ViewerScene | null): void {
  if (!viewer) {
    return;
  }
  viewer.controls.dispose();
  viewer.surfaceGeometry.dispose();
  viewer.subsurfaceGeometry.dispose();
  viewer.surfaceMaterial.dispose();
  viewer.subsurfaceMaterial.dispose();
  viewer.dataTexture.dispose();
  viewer.lutTexture.dispose();
  viewer.markerGeometry.dispose();
  viewer.markerMaterial.dispose();
  viewer.renderer.dispose();
  viewer.renderer.domElement.remove();
}

export default function Subsurface3DViewer({
  analysisBlob,
  stageRaster,
  crs,
  statistics,
  units,
  analysisLabel,
  elevationGrid,
  onClose,
}: Subsurface3DViewerProps) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const sceneRef = useRef<ViewerScene | null>(null);
  const pinnedNodeRef = useRef<number | null>(null);
  const hoverNodeRef = useRef<number | null>(null);

  const [status, setStatus] = useState<"loading" | "ready" | "error">("loading");
  const [errorMessage, setErrorMessage] = useState("");
  const [surfaceOpacityPct, setSurfaceOpacityPct] = useState(60);
  const [anomalyOpacityPct, setAnomalyOpacityPct] = useState(100);
  const [showSurface, setShowSurface] = useState(true);
  const [showAnomaly, setShowAnomaly] = useState(true);
  const [textureDrape, setTextureDrape] = useState(true);
  const [threshold, setThreshold] = useState(1);
  const [exaggeration, setExaggeration] = useState(3);
  const [colormap, setColormap] = useState<SubsurfaceColormap>("viridis");
  const [readout, setReadout] = useState<SubsurfaceNodeReadout | null>(null);
  const [pinned, setPinned] = useState(false);

  // Refs mirroring control state so the scene build always applies the latest
  // slider values without re-running the (expensive) build on every change.
  const exaggerationRef = useRef(exaggeration);
  const thresholdRef = useRef(threshold);
  const colormapRef = useRef(colormap);
  const surfaceOpacityRef = useRef(surfaceOpacityPct);
  const anomalyOpacityRef = useRef(anomalyOpacityPct);
  const showSurfaceRef = useRef(showSurface);
  const showAnomalyRef = useRef(showAnomaly);
  const textureDrapeRef = useRef(textureDrape);

  const applyVerticalScale = useCallback((value: number) => {
    const viewer = sceneRef.current;
    if (!viewer) {
      return;
    }
    const { grid } = viewer;
    const span =
      grid.elevationMax - grid.elevationMin + Math.max(grid.depthMax, 1);
    const verticalScale = (26 / Math.max(20, span)) * value;
    const surfacePositions = viewer.positionSurface.array as Float32Array;
    const subsurfacePositions = viewer.positionSubsurface.array as Float32Array;
    const { vertexNode } = viewer;
    let topY = 0;
    let bottomY = 0;
    for (let vertex = 0; vertex < vertexNode.length; vertex += 1) {
      const node = vertexNode[vertex];
      const surfaceY =
        grid.validSurface[node] === 1
          ? (grid.elevation[node] - grid.elevationMin) * verticalScale
          : 0;
      const baseElevation =
        grid.validSurface[node] === 1 ? grid.elevation[node] : grid.elevationMin;
      const subsurfaceY =
        grid.validAnomaly[node] === 1
          ? (baseElevation - grid.elevationMin - grid.depthM[node]) *
            verticalScale
          : 0;
      surfacePositions[vertex * 3 + 1] = surfaceY;
      subsurfacePositions[vertex * 3 + 1] = subsurfaceY;
      topY = Math.max(topY, surfaceY);
      bottomY = Math.min(bottomY, subsurfaceY);
    }
    viewer.positionSurface.needsUpdate = true;
    viewer.positionSubsurface.needsUpdate = true;
    viewer.surfaceGeometry.computeVertexNormals();
    viewer.subsurfaceGeometry.computeVertexNormals();
    (viewer.surfaceGeometry.attributes.normal as THREE.BufferAttribute).needsUpdate =
      true;
    (
      viewer.subsurfaceGeometry.attributes.normal as THREE.BufferAttribute
    ).needsUpdate = true;
    viewer.viewTopY = topY;
    viewer.viewBottomY = bottomY;
  }, []);

  const applyThreshold = useCallback((value: number) => {
    const viewer = sceneRef.current;
    if (!viewer) {
      return;
    }
    const { grid } = viewer;
    const alphas = viewer.alphaSubsurface.array as Float32Array;
    const { vertexNode } = viewer;
    for (let vertex = 0; vertex < vertexNode.length; vertex += 1) {
      const node = vertexNode[vertex];
      const passes =
        grid.validAnomaly[node] === 1 && Math.abs(grid.zScore[node]) >= value;
      alphas[vertex] = passes ? 1 : 0;
    }
    viewer.alphaSubsurface.needsUpdate = true;
  }, []);

  const applyColormap = useCallback((name: SubsurfaceColormap) => {
    const viewer = sceneRef.current;
    if (!viewer) {
      return;
    }
    const lut = COLOR_LUTS[name];
    const { grid } = viewer;
    const { vertexNode } = viewer;
    const surfaceColors = viewer.colorSurface.array as Float32Array;
    const subsurfaceColors = viewer.colorSubsurface.array as Float32Array;
    for (let vertex = 0; vertex < vertexNode.length; vertex += 1) {
      const node = vertexNode[vertex];
      const surfaceIndex = Math.round(
        Math.min(1, Math.max(0, grid.tSurface[node])) * 255,
      );
      const anomalyIndex = Math.round(
        Math.min(1, Math.max(0, grid.tAnomaly[node])) * 255,
      );
      for (let channel = 0; channel < 3; channel += 1) {
        surfaceColors[vertex * 3 + channel] =
          lut[surfaceIndex * 3 + channel] / 255;
        subsurfaceColors[vertex * 3 + channel] =
          lut[anomalyIndex * 3 + channel] / 255;
      }
    }
    viewer.colorSurface.needsUpdate = true;
    viewer.colorSubsurface.needsUpdate = true;
    // Refresh the 256×1 colormap LUT texture used by the shader's texture
    // drape so both rendering paths always share the same active colormap.
    const lutData = (viewer.lutTexture.image as { data: Uint8Array }).data;
    for (let lutIndex = 0; lutIndex < 256; lutIndex += 1) {
      lutData[lutIndex * 4] = lut[lutIndex * 3];
      lutData[lutIndex * 4 + 1] = lut[lutIndex * 3 + 1];
      lutData[lutIndex * 4 + 2] = lut[lutIndex * 3 + 2];
      lutData[lutIndex * 4 + 3] = 255;
    }
    viewer.lutTexture.needsUpdate = true;
  }, []);

  const applySurfaceOpacity = useCallback((percent: number) => {
    const viewer = sceneRef.current;
    if (!viewer) {
      return;
    }
    viewer.surfaceMaterial.uniforms.uOpacity.value = percent / 100;
  }, []);

  const applyAnomalyOpacity = useCallback((percent: number) => {
    const viewer = sceneRef.current;
    if (!viewer) {
      return;
    }
    viewer.subsurfaceMaterial.uniforms.uOpacity.value = percent / 100;
  }, []);

  const applyLayerVisibility = useCallback(
    (surfaceVisible: boolean, anomalyVisible: boolean) => {
      const viewer = sceneRef.current;
      if (!viewer) {
        return;
      }
      viewer.surfaceMesh.visible = surfaceVisible;
      viewer.subsurfaceMesh.visible = anomalyVisible;
    },
    [],
  );

  const applyTextureDrape = useCallback((enabled: boolean) => {
    const viewer = sceneRef.current;
    if (!viewer) {
      return;
    }
    const value = enabled ? 1 : 0;
    viewer.surfaceMaterial.uniforms.uUseTexture.value = value;
    viewer.subsurfaceMaterial.uniforms.uUseTexture.value = value;
  }, []);

  const applyPreset = useCallback((preset: "top" | "side" | "isometric") => {
    const viewer = sceneRef.current;
    if (!viewer) {
      return;
    }
    const targetY = (viewer.viewTopY + viewer.viewBottomY) / 2;
    if (preset === "top") {
      viewer.camera.position.set(0, SCENE_HALF_EXTENT * 2.4, 0.001);
      viewer.controls.target.set(0, 0, 0);
    } else if (preset === "side") {
      viewer.camera.position.set(SCENE_HALF_EXTENT * 2.2, targetY + 2, 0);
      viewer.controls.target.set(0, targetY, 0);
    } else {
      viewer.camera.position.set(
        SCENE_HALF_EXTENT * 1.7,
        SCENE_HALF_EXTENT * 1.35,
        SCENE_HALF_EXTENT * 1.7,
      );
      viewer.controls.target.set(0, targetY * 0.5, 0);
    }
    viewer.controls.update();
  }, []);

  useEffect(() => {
    exaggerationRef.current = exaggeration;
    applyVerticalScale(exaggeration);
  }, [exaggeration, applyVerticalScale]);

  useEffect(() => {
    thresholdRef.current = threshold;
    applyThreshold(threshold);
  }, [threshold, applyThreshold]);

  useEffect(() => {
    colormapRef.current = colormap;
    applyColormap(colormap);
  }, [colormap, applyColormap]);

  useEffect(() => {
    surfaceOpacityRef.current = surfaceOpacityPct;
    applySurfaceOpacity(surfaceOpacityPct);
  }, [surfaceOpacityPct, applySurfaceOpacity]);

  useEffect(() => {
    anomalyOpacityRef.current = anomalyOpacityPct;
    applyAnomalyOpacity(anomalyOpacityPct);
  }, [anomalyOpacityPct, applyAnomalyOpacity]);

  useEffect(() => {
    showSurfaceRef.current = showSurface;
    showAnomalyRef.current = showAnomaly;
    applyLayerVisibility(showSurface, showAnomaly);
  }, [showSurface, showAnomaly, applyLayerVisibility]);

  useEffect(() => {
    textureDrapeRef.current = textureDrape;
    applyTextureDrape(textureDrape);
  }, [textureDrape, applyTextureDrape]);

  useEffect(() => {
    let cancelled = false;
    let animationFrame = 0;
    let resizeObserver: ResizeObserver | null = null;
    const container = containerRef.current;
    setStatus("loading");
    setErrorMessage("");
    setReadout(null);
    pinnedNodeRef.current = null;
    hoverNodeRef.current = null;
    setPinned(false);

    const build = async () => {
      if (!container) {
        return;
      }
      const { grid, utmDefinition, dataTexture } = await loadGridData(
        analysisBlob ?? null,
        stageRaster ?? null,
        crs,
        statistics,
        elevationGrid,
      );

      const renderer = new THREE.WebGLRenderer({ antialias: true });
      renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
      renderer.setSize(container.clientWidth || 1, container.clientHeight || 1);

      const scene = new THREE.Scene();
      scene.background = new THREE.Color(0x0d161d);

      const camera = new THREE.PerspectiveCamera(
        52,
        (container.clientWidth || 1) / (container.clientHeight || 1),
        0.1,
        4000,
      );
      camera.position.set(85, 70, 85);

      const controls = new OrbitControls(camera, renderer.domElement);
      controls.enableDamping = true;
      controls.dampingFactor = 0.08;
      controls.target.set(0, 6, 0);
      controls.minDistance = 8;
      controls.maxDistance = 700;

      const surfaceLayer = makeLayerGeometry(grid);
      const subsurfaceLayer = makeLayerGeometry(grid);

      // 256×1 colormap LUT texture; filled by applyColormap on every change
      // so the shader's texture drape always matches the active colormap.
      const lutTexture = new THREE.DataTexture(
        new Uint8Array(256 * 4),
        256,
        1,
        THREE.RGBAFormat,
      );
      lutTexture.magFilter = THREE.LinearFilter;
      lutTexture.minFilter = THREE.LinearFilter;
      lutTexture.needsUpdate = true;

      const surfaceMaterial = new THREE.ShaderMaterial({
        vertexShader: LAYER_VERTEX_SHADER,
        fragmentShader: LAYER_FRAGMENT_SHADER,
        uniforms: {
          uOpacity: { value: 0.6 },
          uDataTex: { value: dataTexture },
          uLutTex: { value: lutTexture },
          uUseTexture: { value: 1 },
        },
        transparent: true,
        depthWrite: false,
        side: THREE.DoubleSide,
      });
      const subsurfaceMaterial = new THREE.ShaderMaterial({
        vertexShader: LAYER_VERTEX_SHADER,
        fragmentShader: LAYER_FRAGMENT_SHADER,
        uniforms: {
          uOpacity: { value: 1 },
          uDataTex: { value: dataTexture },
          uLutTex: { value: lutTexture },
          uUseTexture: { value: 1 },
        },
        transparent: true,
        depthWrite: true,
        side: THREE.DoubleSide,
      });

      const surfaceMesh = new THREE.Mesh(surfaceLayer.geometry, surfaceMaterial);
      surfaceMesh.renderOrder = 2;
      const subsurfaceMesh = new THREE.Mesh(
        subsurfaceLayer.geometry,
        subsurfaceMaterial,
      );
      subsurfaceMesh.renderOrder = 1;
      scene.add(subsurfaceMesh, surfaceMesh);

      const markerGeometry = new THREE.SphereGeometry(0.9, 16, 12);
      const markerMaterial = new THREE.MeshBasicMaterial({ color: 0xe6bd69 });
      const marker = new THREE.Mesh(markerGeometry, markerMaterial);
      marker.visible = false;
      scene.add(marker);

      const surfaceAlpha = surfaceLayer.geometry.getAttribute(
        "aAlpha",
      ) as THREE.BufferAttribute;
      const surfaceAlphas = surfaceAlpha.array as Float32Array;
      for (let vertex = 0; vertex < surfaceLayer.vertexNode.length; vertex += 1) {
        surfaceAlphas[vertex] =
          grid.validSurface[surfaceLayer.vertexNode[vertex]] === 1 ? 1 : 0;
      }
      surfaceAlpha.needsUpdate = true;

      const viewer: ViewerScene = {
        renderer,
        scene,
        camera,
        controls,
        surfaceGeometry: surfaceLayer.geometry,
        subsurfaceGeometry: subsurfaceLayer.geometry,
        surfaceMaterial,
        subsurfaceMaterial,
        surfaceMesh,
        subsurfaceMesh,
        dataTexture,
        lutTexture,
        marker,
        markerGeometry,
        markerMaterial,
        positionSurface: surfaceLayer.geometry.getAttribute(
          "position",
        ) as THREE.BufferAttribute,
        positionSubsurface: subsurfaceLayer.geometry.getAttribute(
          "position",
        ) as THREE.BufferAttribute,
        alphaSurface: surfaceAlpha,
        alphaSubsurface: subsurfaceLayer.geometry.getAttribute(
          "aAlpha",
        ) as THREE.BufferAttribute,
        colorSurface: surfaceLayer.geometry.getAttribute(
          "aColor",
        ) as THREE.BufferAttribute,
        colorSubsurface: subsurfaceLayer.geometry.getAttribute(
          "aColor",
        ) as THREE.BufferAttribute,
        vertexNode: surfaceLayer.vertexNode,
        grid,
        utmDefinition,
        units,
        viewTopY: 0,
        viewBottomY: 0,
      };

      sceneRef.current = viewer;

      // Apply the current control state to the freshly built scene.
      applyVerticalScale(exaggerationRef.current);
      applyThreshold(thresholdRef.current);
      applyColormap(colormapRef.current);
      applySurfaceOpacity(surfaceOpacityRef.current);
      applyAnomalyOpacity(anomalyOpacityRef.current);
      applyLayerVisibility(showSurfaceRef.current, showAnomalyRef.current);
      applyTextureDrape(textureDrapeRef.current);

      const raycaster = new THREE.Raycaster();
      const pointer = new THREE.Vector2();

      const nodeReadout = (node: number): SubsurfaceNodeReadout => {
        const [longitude, latitude] = proj4(
          utmDefinition,
          "EPSG:4326",
          [grid.utmX[node], grid.utmY[node]],
        );
        return {
          longitude,
          latitude,
          elevationM:
            grid.validSurface[node] === 1 ? grid.elevation[node] : null,
          anomalyValue:
            grid.validAnomaly[node] === 1 ? grid.anomalyValue[node] : null,
          zScore: grid.validAnomaly[node] === 1 ? grid.zScore[node] : null,
          depthM: grid.validAnomaly[node] === 1 ? grid.depthM[node] : null,
          units,
        };
      };

      const pickNode = (event: PointerEvent | MouseEvent): number | null => {
        const bounds = renderer.domElement.getBoundingClientRect();
        if (bounds.width === 0 || bounds.height === 0) {
          return null;
        }
        pointer.x = ((event.clientX - bounds.left) / bounds.width) * 2 - 1;
        pointer.y = -((event.clientY - bounds.top) / bounds.height) * 2 + 1;
        raycaster.setFromCamera(pointer, camera);
        const intersections = raycaster.intersectObjects(
          [surfaceMesh, subsurfaceMesh],
          false,
        );
        for (const intersection of intersections) {
          if (!intersection.object.visible) {
            continue;
          }
          const face = intersection.face;
          if (!face) {
            continue;
          }
          const vertex = face.a;
          const node = surfaceLayer.vertexNode[vertex];
          const alphaAttribute =
            intersection.object === surfaceMesh
              ? surfaceAlpha
              : (subsurfaceLayer.geometry.getAttribute(
                  "aAlpha",
                ) as THREE.BufferAttribute);
          const alphaArray = alphaAttribute.array as Float32Array;
          if (alphaArray[vertex] < 0.5) {
            continue;
          }
          return node;
        }
        return null;
      };

      const handlePointerMove = (event: PointerEvent) => {
        if (pinnedNodeRef.current !== null) {
          return;
        }
        const node = pickNode(event);
        if (node === hoverNodeRef.current) {
          return;
        }
        hoverNodeRef.current = node;
        if (node === null) {
          setReadout(null);
          marker.visible = false;
          return;
        }
        setReadout(nodeReadout(node));
        const span =
          grid.elevationMax - grid.elevationMin + Math.max(grid.depthMax, 1);
        const verticalScale = (26 / Math.max(20, span)) * exaggerationRef.current;
        const surfaceY =
          grid.validSurface[node] === 1
            ? (grid.elevation[node] - grid.elevationMin) * verticalScale
            : 0;
        marker.position.set(grid.worldX[node], surfaceY + 0.6, grid.worldZ[node]);
        marker.visible = true;
      };

      const handlePointerLeave = () => {
        if (pinnedNodeRef.current !== null) {
          return;
        }
        hoverNodeRef.current = null;
        setReadout(null);
        marker.visible = false;
      };

      const handleClick = (event: MouseEvent) => {
        if (pinnedNodeRef.current !== null) {
          pinnedNodeRef.current = null;
          setPinned(false);
          return;
        }
        const node = pickNode(event);
        if (node === null) {
          return;
        }
        pinnedNodeRef.current = node;
        setPinned(true);
        setReadout(nodeReadout(node));
      };

      renderer.domElement.addEventListener("pointermove", handlePointerMove);
      renderer.domElement.addEventListener("pointerleave", handlePointerLeave);
      renderer.domElement.addEventListener("click", handleClick);

      resizeObserver = new ResizeObserver(() => {
        const width = container.clientWidth || 1;
        const height = container.clientHeight || 1;
        camera.aspect = width / height;
        camera.updateProjectionMatrix();
        renderer.setSize(width, height);
      });
      resizeObserver.observe(container);

      container.appendChild(renderer.domElement);

      const animate = () => {
        animationFrame = window.requestAnimationFrame(animate);
        controls.update();
        renderer.render(scene, camera);
      };
      animate();

      if (!cancelled) {
        setStatus("ready");
      }
    };

    void build().catch((error: unknown) => {
      if (!cancelled) {
        setStatus("error");
        setErrorMessage(
          error instanceof Error
            ? error.message
            : "تعذر بناء النموذج ثلاثي الأبعاد من البيانات المحملة.",
        );
      }
    });

    return () => {
      cancelled = true;
      window.cancelAnimationFrame(animationFrame);
      resizeObserver?.disconnect();
      disposeScene(sceneRef.current);
      sceneRef.current = null;
    };
  }, [
    analysisBlob,
    stageRaster,
    crs,
    statistics,
    elevationGrid,
    units,
    applySurfaceOpacity,
    applyAnomalyOpacity,
    applyLayerVisibility,
    applyTextureDrape,
    applyThreshold,
    applyColormap,
    applyVerticalScale,
  ]);

  return (
    <div className="subsurface3d-panel" dir="rtl">
      <div className="subsurface3d-toolbar">
        <button className="button button-quiet" onClick={onClose}>
          إغلاق · Close
        </button>
        <label className="subsurface3d-slider">
          <span>
            شفافية السطح · Surface Opacity <strong>{surfaceOpacityPct}%</strong>
          </span>
          <input
            type="range"
            min="0"
            max="100"
            step="1"
            value={surfaceOpacityPct}
            onChange={(event) => setSurfaceOpacityPct(Number(event.target.value))}
          />
        </label>
        <label className="subsurface3d-slider">
          <span>
            شفافية طبقة الشذوذ · Anomaly Opacity{" "}
            <strong>{anomalyOpacityPct}%</strong>
          </span>
          <input
            type="range"
            min="0"
            max="100"
            step="1"
            value={anomalyOpacityPct}
            onChange={(event) => setAnomalyOpacityPct(Number(event.target.value))}
          />
        </label>
        <label className="subsurface3d-checkbox">
          <input
            type="checkbox"
            checked={showSurface}
            onChange={(event) => setShowSurface(event.target.checked)}
          />
          <span>طبقة التضاريس · Terrain Surface</span>
        </label>
        <label className="subsurface3d-checkbox">
          <input
            type="checkbox"
            checked={showAnomaly}
            onChange={(event) => setShowAnomaly(event.target.checked)}
          />
          <span>طبقة الراستر/الشذوذ · Raster Layer</span>
        </label>
        <label className="subsurface3d-checkbox">
          <input
            type="checkbox"
            checked={textureDrape}
            onChange={(event) => setTextureDrape(event.target.checked)}
          />
          <span>تعميد نسيج الراستر · Texture Drape</span>
        </label>
        <label className="subsurface3d-slider">
          <span>
            عتبة عزل الشذوذ · Anomaly Threshold{" "}
            <strong>|Z| ≥ {threshold.toFixed(1)}</strong>
          </span>
          <input
            type="range"
            min="0"
            max="6"
            step="0.1"
            value={threshold}
            onChange={(event) => setThreshold(Number(event.target.value))}
          />
        </label>
        <label className="subsurface3d-slider">
          <span>
            مبالغة العمق · Vertical Exaggeration{" "}
            <strong>{exaggeration.toFixed(1)}×</strong>
          </span>
          <input
            type="range"
            min="1"
            max="10"
            step="0.5"
            value={exaggeration}
            onChange={(event) => setExaggeration(Number(event.target.value))}
          />
        </label>
        <label className="subsurface3d-slider">
          <span>خريطة الألوان · Colormap</span>
          <select
            className="form-control"
            value={colormap}
            onChange={(event) =>
              setColormap(event.target.value as SubsurfaceColormap)
            }
          >
            <option value="viridis">Viridis</option>
            <option value="inferno">Inferno</option>
            <option value="turbo">Turbo</option>
          </select>
        </label>
        <div className="subsurface3d-presets">
          <button
            className="button button-secondary"
            onClick={() => applyPreset("top")}
          >
            منظور علوي · Top
          </button>
          <button
            className="button button-secondary"
            onClick={() => applyPreset("side")}
          >
            منظور جانبي تحت السطح · Subsurface Side
          </button>
          <button
            className="button button-secondary"
            onClick={() => applyPreset("isometric")}
          >
            منظور مائل · Isometric
          </button>
        </div>
      </div>

      <div className="subsurface3d-stage">
        <div ref={containerRef} className="subsurface3d-canvas" />
        {status === "loading" && (
          <div className="subsurface3d-status">
            <span className="spinner" /> جارٍ تحميل DEM وشبكة الشذوذ الحقيقية…
          </div>
        )}
        {status === "error" && (
          <div className="subsurface3d-status" role="alert">
            {errorMessage}
          </div>
        )}
        {status === "ready" && (
          <div className="subsurface3d-readout" aria-live="polite">
            {readout ? (
              <dl>
                <div>
                  <dt>خط الطول</dt>
                  <dd>{readout.longitude.toFixed(6)}</dd>
                </div>
                <div>
                  <dt>خط العرض</dt>
                  <dd>{readout.latitude.toFixed(6)}</dd>
                </div>
                <div>
                  <dt>الارتفاع (DEM)</dt>
                  <dd>
                    {readout.elevationM === null
                      ? "بكسل غير صالح"
                      : `${readout.elevationM.toFixed(2)} م`}
                  </dd>
                </div>
                <div>
                  <dt>قيمة الشذوذ</dt>
                  <dd>
                    {readout.anomalyValue === null
                      ? "—"
                      : `${readout.anomalyValue.toPrecision(6)} ${readout.units}`}
                  </dd>
                </div>
                <div>
                  <dt>Z-Score</dt>
                  <dd>
                    {readout.zScore === null ? "—" : readout.zScore.toFixed(3)}
                  </dd>
                </div>
                <div>
                  <dt>العمق التقديري</dt>
                  <dd>
                    {readout.depthM === null
                      ? "—"
                      : `${readout.depthM.toFixed(1)} م`}
                  </dd>
                </div>
              </dl>
            ) : (
              <span>
                مرر المؤشر فوق النموذج لقراءة الإحداثيات والعمق · انقر لتثبيت
                النقطة{pinned ? " (مثبتة — انقر مجدداً للتحرر)" : ""}
              </span>
            )}
          </div>
        )}
        {status === "ready" && (
          <div className="subsurface3d-note">
            {analysisLabel || "طبقة التحليل"} · العمق التقديري = |Z-Score| ×{" "}
            {METRES_PER_Z_UNIT} م (اتساقاً مع تمثيل 2D) — تقدير نسبي يتبع
            الراستر المحمل، ليس عمقاً مقاساً.
          </div>
        )}
      </div>
    </div>
  );
}

