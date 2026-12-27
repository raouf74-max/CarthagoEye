import { fromArrayBuffer } from "geotiff";
import type { RunnerEngine, RunnerExecuteResponse } from "./api";

/**
 * Client-side preview machinery for the three independent silent subsurface
 * runners (Surfer / ESA SNAP 14 / QGIS 3.44 LTR).
 *
 * The runner output files live in the shared Windows workspaces and are not
 * served over HTTP, so the UI rebuilds each stage layer from the SAME real
 * analysis raster using the runners' documented algorithms:
 *
 * - Surfer stages are an exact numerical port of `desktop_bridge/surfer_runner.py`
 *   + `runner_common.py` (moving-average background, 1VD, tilt, robust-z spikes).
 * - SNAP previews the BandMaths dB conversion (10·log10) and the documented
 *   residual / robust-z spike stages; the Lee Speckle filter itself only
 *   runs inside gpt.exe on the Windows host, so the preview is explicitly
 *   labelled.
 * - QGIS previews a Gaussian high-pass approximation of the TPI anomaly plus
 *   the exact robust-z spike isolation; the official outputs stay in the
 *   runner workspaces.
 *
 * Nothing here fabricates satellite data: every value derives from the real
 * uploaded analysis GeoTIFF.
 */

/** Finite no-data sentinels mirrored from the Python runners. */
export const SURFER_NODATA_VALUE = 1.70141e38;
export const SPIKE_TIF_NODATA = -9999;

export interface RunnerRasterRead {
  /** Raw band values; NaN wherever the raster is nodata. */
  values: Float64Array;
  width: number;
  height: number;
  originX: number;
  originY: number;
  /** geotiff.js convention: positive eastward, negative southward (north-up). */
  resolutionX: number;
  resolutionY: number;
  dx: number;
  dy: number;
}

export interface RunnerStageGeometry {
  width: number;
  height: number;
  originX: number;
  originY: number;
  resolutionX: number;
  resolutionY: number;
}

export interface RunnerStageStatistics {
  count: number;
  min: number;
  max: number;
  mean: number;
  std: number;
}

export interface RunnerStageLayer {
  key: string;
  /** Rich Arabic label shown under the switcher. */
  label: string;
  /** Runner stage name (matches the Python runners). */
  stageName: string;
  description: string;
  /** Stage values; NaN wherever the layer is invalid. */
  values: Float64Array;
  valid: Uint8Array;
  statistics: RunnerStageStatistics;
  units: string;
  geometry: RunnerStageGeometry;
  /** Honesty note describing exactly what this preview is. */
  previewNote: string;
}

export interface RunnerEngineInfo {
  engine: RunnerEngine;
  /** The exact action-button label required by the UI contract. */
  title: string;
  nameAr: string;
  /** Exact filter/pipeline lines shown in the permission modal. */
  pipeline: string[];
  /** Switcher button labels (one per stage/output layer). */
  stageLabels: string[];
  /** Standalone report button label. */
  reportLabel: string;
}

export const RUNNER_ENGINE_INFO: Record<RunnerEngine, RunnerEngineInfo> = {
  surfer: {
    engine: "surfer",
    title: "تحليل صامت تحت سطحي · Surfer",
    nameAr: "Surfer — أتمتة COM صامتة (Visible = False، بدون نافذة)",
    pipeline: [
      "المرحلة 1 · Sanitized: شبكة مدخلات منقّاة للقيم المنتهية فقط مع Sentinel بلا بيانات Surfer خارج المضلع.",
      "المرحلة 2 · Residual: إزالة الخلفية الإقليمية (متوسط متحرك 21×21 مرجّح) لعزل الشذوذ تحت السطح المحلي.",
      "المرحلة 3 · 1VD: المشتقة الرأسية الأولى |d²Z/dx² + d²Z/dy²| لإبراز حواف الأجسام.",
      "المرحلة 4 · Tilt: مشتقة الميل atan(VD / THG) بالدرجات لرصد الحدود البنيوية.",
      "المرحلة 5: البصمة المعدنية Metallic Spike: عزل قمم الموصلية العالية (robust z > 3 على المتبقي).",
      "الإخراج: خمس شبكات Surfer DSAA (.grd + .prj) + مشروع كانتر مخفي + تقرير JSON/HTML مستقل.",
    ],
    stageLabels: [
      "المرحلة 1",
      "المرحلة 2",
      "المرحلة 3",
      "المرحلة 4",
      "المرحلة 5: البصمة المعدنية",
    ],
    reportLabel: "تحميل تقرير Surfer المستقل",
  },
  snap: {
    engine: "snap",
    title: "تحليل راداري صامت · ESA SNAP",
    nameAr: "ESA SNAP 14 — سلسلة gpt.exe صامتة (ملف graph، بدون نافذة)",
    pipeline: [
      "Read (GeoTIFF) ← Speckle-Filter (Lee 5×5) ← BandMaths (10·log₁₀) ← Write (GeoTIFF dB).",
      "متبقي Residual: إزالة الخلفية الإقليمية (متوسط متحرك 21×21) على مخرج dB لعزل الشذوذ تحت السطح.",
      "البصمة المعدنية Metallic Spike: عزل قمم الموصلية العالية (robust z > 3) كملف GeoTIFF مستقل.",
      "الإخراج: snap-dB.tif + metallic-spikes.tif + تقرير JSON/HTML مستقل.",
    ],
    stageLabels: ["مخرج dB", "المتبقي", "البصمة المعدنية"],
    reportLabel: "تحميل التقرير المستقل",
  },
  qgis: {
    engine: "qgis",
    title: "تحليل شبكي صامت · QGIS",
    nameAr: "QGIS 3.44 LTR — qgis_process run gdal:tpitopographicpositionindex (بدون نافذة)",
    pipeline: [
      "gdal:tpitopographicpositionindex (Topographic Position Index) لعزل الشذوذ المحلي تحت السطح.",
      "البصمة المعدنية Metallic Spike: عزل قمم الموصلية العالية (robust z > 3) كملف GeoTIFF مستقل.",
      "الإخراج: subsurface-local-anomaly.tif + metallic-spikes.tif + تقرير JSON/HTML مستقل.",
    ],
    stageLabels: ["الشذوذ المحلي", "البصمة المعدنية"],
    reportLabel: "تحميل التقرير المستقل",
  },
};

/** Reads the real analysis GeoTIFF band into a float64 working array. */
export async function readRunnerRaster(blob: Blob): Promise<RunnerRasterRead> {
  const tiff = await fromArrayBuffer(await blob.arrayBuffer());
  const image = await tiff.getImage();
  const width = image.getWidth();
  const height = image.getHeight();
  const raster = await image.readRasters({ samples: [0] });
  const source = raster[0];
  const [originX, originY] = image.getOrigin();
  const [resolutionX, resolutionY] = image.getResolution();
  const values = new Float64Array(source.length);
  for (let index = 0; index < source.length; index += 1) {
    const value = Number(source[index]);
    values[index] = Number.isFinite(value) ? value : Number.NaN;
  }
  return {
    values,
    width,
    height,
    originX,
    originY,
    resolutionX,
    resolutionY,
    dx: Math.abs(resolutionX) || 1,
    dy: Math.abs(resolutionY) || 1,
  };
}

/**
 * Exact port of `runner_common.moving_average_background`: two sequential
 * weighted box averages (rows then columns) where out-of-window values are
 * edge-replicated in the numerator but carry zero weight in the denominator,
 * dividing by max(total_weight, 1).
 */
function edgePaddedBoxAverage(
  input: Float64Array,
  weights: Float64Array,
  width: number,
  height: number,
  radius: number,
  axis: 0 | 1,
): Float64Array {
  const output = new Float64Array(input.length);
  if (axis === 0) {
    for (let column = 0; column < width; column += 1) {
      const prefix = new Float64Array(height + 1);
      const prefixWeight = new Float64Array(height + 1);
      for (let row = 0; row < height; row += 1) {
        const index = row * width + column;
        prefix[row + 1] = prefix[row] + input[index];
        prefixWeight[row + 1] = prefixWeight[row] + weights[index];
      }
      const edgeLow = input[column];
      const edgeHigh = input[(height - 1) * width + column];
      for (let row = 0; row < height; row += 1) {
        const low = Math.max(0, row - radius);
        const high = Math.min(height, row + radius + 1);
        const padLow = Math.max(0, radius - row);
        const padHigh = Math.max(0, row + radius - (height - 1));
        const numerator =
          prefix[high] - prefix[low] + padLow * edgeLow + padHigh * edgeHigh;
        const denominator = prefixWeight[high] - prefixWeight[low];
        output[row * width + column] = numerator / Math.max(denominator, 1);
      }
    }
  } else {
    for (let row = 0; row < height; row += 1) {
      const offset = row * width;
      const prefix = new Float64Array(width + 1);
      const prefixWeight = new Float64Array(width + 1);
      for (let column = 0; column < width; column += 1) {
        prefix[column + 1] = prefix[column] + input[offset + column];
        prefixWeight[column + 1] =
          prefixWeight[column] + weights[offset + column];
      }
      const edgeLow = input[offset];
      const edgeHigh = input[offset + width - 1];
      for (let column = 0; column < width; column += 1) {
        const low = Math.max(0, column - radius);
        const high = Math.min(width, column + radius + 1);
        const padLow = Math.max(0, radius - column);
        const padHigh = Math.max(0, column + radius - (width - 1));
        const numerator =
          prefix[high] - prefix[low] + padLow * edgeLow + padHigh * edgeHigh;
        const denominator = prefixWeight[high] - prefixWeight[low];
        output[offset + column] = numerator / Math.max(denominator, 1);
      }
    }
  }
  return output;
}

export function movingAverageBackground(
  values: Float64Array,
  valid: Uint8Array,
  width: number,
  height: number,
  radius: number,
): Float64Array {
  const filled = new Float64Array(values.length);
  const weights = new Float64Array(values.length);
  for (let index = 0; index < values.length; index += 1) {
    if (valid[index] === 1) {
      filled[index] = values[index];
      weights[index] = 1;
    }
  }
  const rowPass = edgePaddedBoxAverage(filled, weights, width, height, radius, 0);
  return edgePaddedBoxAverage(rowPass, weights, width, height, radius, 1);
}

/** `runner_common.residual_grid`: values minus the regional background. */
export function residualGrid(
  values: Float64Array,
  valid: Uint8Array,
  width: number,
  height: number,
  radius = 10,
): Float64Array {
  const background = movingAverageBackground(values, valid, width, height, radius);
  const residual = new Float64Array(values.length);
  for (let index = 0; index < values.length; index += 1) {
    residual[index] =
      valid[index] === 1 ? values[index] - background[index] : Number.NaN;
  }
  return residual;
}

/** np.gradient edge semantics (edge_order=1) along one axis. */
function gradientAxis(
  input: Float64Array,
  width: number,
  height: number,
  spacing: number,
  axis: 0 | 1,
): Float64Array {
  const output = new Float64Array(input.length);
  const twoSpacing = 2 * spacing;
  if (axis === 0) {
    for (let row = 0; row < height; row += 1) {
      const offset = row * width;
      for (let column = 0; column < width; column += 1) {
        const index = offset + column;
        let value: number;
        if (row === 0) {
          value = (input[index + width] - input[index]) / spacing;
        } else if (row === height - 1) {
          value = (input[index] - input[index - width]) / spacing;
        } else {
          value = (input[index + width] - input[index - width]) / twoSpacing;
        }
        output[index] = value;
      }
    }
  } else {
    for (let row = 0; row < height; row += 1) {
      const offset = row * width;
      for (let column = 0; column < width; column += 1) {
        const index = offset + column;
        let value: number;
        if (column === 0) {
          value = (input[index + 1] - input[index]) / spacing;
        } else if (column === width - 1) {
          value = (input[index] - input[index - 1]) / spacing;
        } else {
          value = (input[index + 1] - input[index - 1]) / twoSpacing;
        }
        output[index] = value;
      }
    }
  }
  return output;
}

function whereValid(
  values: Float64Array,
  valid: Uint8Array,
  fill: number,
): Float64Array {
  const output = new Float64Array(values.length);
  for (let index = 0; index < values.length; index += 1) {
    output[index] = valid[index] === 1 ? values[index] : fill;
  }
  return output;
}

/** `surfer_runner._first_vertical_derivative` on the residual-filled grid. */
export function firstVerticalDerivative(
  residualFilled: Float64Array,
  width: number,
  height: number,
  dx: number,
  dy: number,
): Float64Array {
  const gradY = gradientAxis(residualFilled, width, height, dy, 0);
  const gradX = gradientAxis(residualFilled, width, height, dx, 1);
  const gradXX = gradientAxis(gradX, width, height, dx, 1);
  const gradYY = gradientAxis(gradY, width, height, dy, 0);
  const output = new Float64Array(residualFilled.length);
  for (let index = 0; index < output.length; index += 1) {
    output[index] = Math.abs(gradXX[index] + gradYY[index]);
  }
  return output;
}

/** `surfer_runner._tilt_derivative` in degrees. */
export function tiltDerivative(
  vertical: Float64Array,
  residualFilled: Float64Array,
  width: number,
  height: number,
  dx: number,
  dy: number,
): Float64Array {
  const gradY = gradientAxis(residualFilled, width, height, dy, 0);
  const gradX = gradientAxis(residualFilled, width, height, dx, 1);
  const output = new Float64Array(vertical.length);
  for (let index = 0; index < output.length; index += 1) {
    const totalHorizontalGradient = Math.hypot(gradX[index], gradY[index]);
    output[index] =
      (Math.atan2(vertical[index], totalHorizontalGradient + 1e-30) * 180) /
      Math.PI;
  }
  return output;
}

function medianOfSorted(sorted: number[]): number {
  const middle = Math.floor(sorted.length / 2);
  return sorted.length % 2 === 1
    ? sorted[middle]
    : (sorted[middle - 1] + sorted[middle]) / 2;
}

export interface MetallicSpikeDetection {
  mask: Uint8Array;
  count: number;
}

/**
 * `runner_common.detect_metallic_spikes`: robust median/MAD z-score > 3 on
 * the valid residual pixels (high-conductivity metallic target candidates).
 */
export function detectMetallicSpikes(
  residual: Float64Array,
  valid: Uint8Array,
  zThreshold = 3,
): MetallicSpikeDetection {
  const mask = new Uint8Array(residual.length);
  const validValues: number[] = [];
  for (let index = 0; index < residual.length; index += 1) {
    if (valid[index] === 1) {
      validValues.push(residual[index]);
    }
  }
  if (validValues.length === 0) {
    return { mask, count: 0 };
  }
  const sorted = [...validValues].sort((left, right) => left - right);
  const median = medianOfSorted(sorted);
  const absoluteDeviations = sorted
    .map((value) => Math.abs(value - median))
    .sort((left, right) => left - right);
  const mad = medianOfSorted(absoluteDeviations) * 1.4826;
  const mean =
    validValues.reduce((total, value) => total + value, 0) / validValues.length;
  const variance =
    validValues.reduce(
      (total, value) => total + (value - mean) * (value - mean),
      0,
    ) / validValues.length;
  const standardDeviation = Math.sqrt(variance);
  const scale = mad > 1e-12 ? mad : standardDeviation || 1e-12;
  let count = 0;
  for (let index = 0; index < residual.length; index += 1) {
    if (valid[index] !== 1) {
      continue;
    }
    if ((residual[index] - median) / scale > zThreshold) {
      mask[index] = 1;
      count += 1;
    }
  }
  return { mask, count };
}

/** `runner_common.array_statistics` over the valid pixels of a stage. */
export function arrayStatistics(
  values: Float64Array,
  valid: Uint8Array,
): RunnerStageStatistics {
  let count = 0;
  let min = Number.POSITIVE_INFINITY;
  let max = Number.NEGATIVE_INFINITY;
  let sum = 0;
  for (let index = 0; index < values.length; index += 1) {
    if (valid[index] !== 1 || !Number.isFinite(values[index])) {
      continue;
    }
    const value = values[index];
    count += 1;
    sum += value;
    if (value < min) {
      min = value;
    }
    if (value > max) {
      max = value;
    }
  }
  if (count === 0) {
    return { count: 0, min: 0, max: 0, mean: 0, std: 0 };
  }
  const mean = sum / count;
  let variance = 0;
  for (let index = 0; index < values.length; index += 1) {
    if (valid[index] !== 1 || !Number.isFinite(values[index])) {
      continue;
    }
    const value = values[index];
    variance += (value - mean) * (value - mean);
  }
  return { count, min, max, mean, std: Math.sqrt(variance / count) };
}

function validityOf(values: Float64Array): Uint8Array {
  const valid = new Uint8Array(values.length);
  for (let index = 0; index < values.length; index += 1) {
    valid[index] = Number.isFinite(values[index]) ? 1 : 0;
  }
  return valid;
}

function geometryOf(raster: RunnerRasterRead): RunnerStageGeometry {
  return {
    width: raster.width,
    height: raster.height,
    originX: raster.originX,
    originY: raster.originY,
    resolutionX: raster.resolutionX,
    resolutionY: raster.resolutionY,
  };
}

const SURFER_PREVIEW_NOTE =
  "مطابقة حاسوبية من الراستر الحقيقي نفسه بنفس خوارزميات مشغّل Surfer الصامت (متوسط متحرك 21×21، مشتقات مركزية، robust z > 3)؛ ملفات .grd الرسمية تُحفظ في مجلد المشغّلات على جهاز Windows.";

/** The five documented Surfer subsurface stages, computed client-side. */
export function computeSurferStages(
  raster: RunnerRasterRead,
  baseUnits: string,
): RunnerStageLayer[] {
  const { values, width, height, dx, dy } = raster;
  const valid = validityOf(values);
  const geometry = geometryOf(raster);

  const sanitized = new Float64Array(values.length);
  for (let index = 0; index < values.length; index += 1) {
    sanitized[index] = valid[index] === 1 ? values[index] : SURFER_NODATA_VALUE;
  }
  const sanitizedValid = new Uint8Array(valid);

  const residual = residualGrid(values, valid, width, height, 10);
  const residualValid = validityOf(residual);
  const residualFilled = whereValid(residual, valid, 0);

  const vertical = firstVerticalDerivative(residualFilled, width, height, dx, dy);
  const verticalValid = new Uint8Array(valid);

  const tilt = tiltDerivative(vertical, residualFilled, width, height, dx, dy);
  const tiltValid = new Uint8Array(valid);

  const spikeDetection = detectMetallicSpikes(residual, valid, 3);
  const metallic = new Float64Array(values.length);
  const metallicValid = new Uint8Array(values.length);
  for (let index = 0; index < values.length; index += 1) {
    if (spikeDetection.mask[index] === 1 && valid[index] === 1) {
      metallic[index] = residual[index];
      metallicValid[index] = 1;
    } else {
      metallic[index] = valid[index] === 1 ? 0 : SURFER_NODATA_VALUE;
    }
  }

  return [
    {
      key: "sanitized",
      label: "المرحلة 1 · شبكة منقّاة (Sanitized)",
      stageName: "Sanitized",
      description:
        "شبكة مدخلات منقّاة للقيم المنتهية فقط؛ قيم بلا بيانات Surfer خارج المضلع.",
      values: sanitized,
      valid: sanitizedValid,
      statistics: arrayStatistics(sanitized, sanitizedValid),
      units: baseUnits,
      geometry,
      previewNote: SURFER_PREVIEW_NOTE,
    },
    {
      key: "residual",
      label: "المرحلة 2 · متبقي إقليمي (Residual)",
      stageName: "Residual",
      description:
        "إزالة الخلفية الإقليمية (متوسط متحرك 21×21 مرجّح) لعزل الشذوذ تحت السطح المحلي.",
      values: residual,
      valid: residualValid,
      statistics: arrayStatistics(residual, residualValid),
      units: baseUnits,
      geometry,
      previewNote: SURFER_PREVIEW_NOTE,
    },
    {
      key: "1vd",
      label: "المرحلة 3 · المشتقة الرأسية الأولى (1VD)",
      stageName: "1VD",
      description: "|d²Z/dx² + d²Z/dy²| على المتبقي لإبراز حواف الأجسام المدفونة.",
      values: vertical,
      valid: verticalValid,
      statistics: arrayStatistics(vertical, verticalValid),
      units: `${baseUnits} / م`,
      geometry,
      previewNote: SURFER_PREVIEW_NOTE,
    },
    {
      key: "tilt",
      label: "المرحلة 4 · مشتقة الميل (Tilt، درجات)",
      stageName: "Tilt",
      description: "atan(VD / THG) بالدرجات لرصد الحدود البنيوية تحت السطح.",
      values: tilt,
      valid: tiltValid,
      statistics: arrayStatistics(tilt, tiltValid),
      units: "درجة",
      geometry,
      previewNote: SURFER_PREVIEW_NOTE,
    },
    {
      key: "metallic-spike",
      label: "المرحلة 5: البصمة المعدنية (Metallic Spike)",
      stageName: "Metallic Spike",
      description:
        "عزل قمم الموصلية العالية (robust z > 3 على المتبقي) كمرشّح أهداف معدنية مدفونة.",
      values: metallic,
      valid: metallicValid,
      statistics: arrayStatistics(metallic, metallicValid),
      units: baseUnits,
      geometry,
      previewNote: SURFER_PREVIEW_NOTE,
    },
  ];
}

const SNAP_PREVIEW_NOTE =
  "معاينة حاسوبية من الراستر الحقيقي نفسه: تحويل BandMaths إلى ديسيبل (10·log₁₀) ثم متبقي 21×21 وبصمات robust z > 3؛ مرشح Speckle Lee يُطبّق فقط داخل gpt.exe على جهاز Windows ولا يُحاكى هنا.";

/** SNAP dB conversion + documented residual / spike stages (preview). */
export function computeSnapStages(raster: RunnerRasterRead): RunnerStageLayer[] {
  const { values, width, height } = raster;
  const geometry = geometryOf(raster);

  const decibels = new Float64Array(values.length);
  for (let index = 0; index < values.length; index += 1) {
    decibels[index] =
      Number.isFinite(values[index]) && values[index] > 0
        ? 10 * Math.log10(values[index])
        : Number.NaN;
  }
  const decibelValid = validityOf(decibels);

  const residual = residualGrid(decibels, decibelValid, width, height, 10);
  const residualValid = validityOf(residual);

  const spikeDetection = detectMetallicSpikes(residual, decibelValid, 3);
  const spikeValues = new Float64Array(values.length);
  const spikeValid = new Uint8Array(values.length);
  for (let index = 0; index < values.length; index += 1) {
    if (spikeDetection.mask[index] === 1 && decibelValid[index] === 1) {
      spikeValues[index] = residual[index];
      spikeValid[index] = 1;
    } else {
      spikeValues[index] = SPIKE_TIF_NODATA;
    }
  }

  return [
    {
      key: "snap-db",
      label: "مخرج dB · BandMaths",
      stageName: "SNAP dB",
      description:
        "تحويل القدرة الخطية إلى ديسيبل (10·log₁₀) كما في سلسلة gpt.exe الصامتة.",
      values: decibels,
      valid: decibelValid,
      statistics: arrayStatistics(decibels, decibelValid),
      units: "dB",
      geometry,
      previewNote: SNAP_PREVIEW_NOTE,
    },
    {
      key: "snap-residual",
      label: "المتبقي تحت السطح · Residual",
      stageName: "Residual",
      description:
        "إزالة الخلفية الإقليمية (متوسط متحرك 21×21) من مخرج dB لعزل الشذوذ المحلي.",
      values: residual,
      valid: residualValid,
      statistics: arrayStatistics(residual, residualValid),
      units: "dB",
      geometry,
      previewNote: SNAP_PREVIEW_NOTE,
    },
    {
      key: "snap-metallic-spike",
      label: "البصمة المعدنية · Metallic Spike",
      stageName: "Metallic Spike",
      description:
        "عزل قمم الموصلية العالية (robust z > 3) على متبقي dB كملف GeoTIFF مستقل.",
      values: spikeValues,
      valid: spikeValid,
      statistics: arrayStatistics(spikeValues, spikeValid),
      units: "dB",
      geometry,
      previewNote: SNAP_PREVIEW_NOTE,
    },
  ];
}

/** Separable Gaussian blur with edge clamping (QGIS high-pass approximation). */
function gaussianSmooth(
  input: Float64Array,
  width: number,
  height: number,
  radius: number,
): Float64Array {
  const sigma = Math.max(radius / 3, 0.5);
  const kernel: number[] = [];
  let kernelSum = 0;
  for (let offset = -radius; offset <= radius; offset += 1) {
    const weight = Math.exp(-(offset * offset) / (2 * sigma * sigma));
    kernel.push(weight);
    kernelSum += weight;
  }
  for (let index = 0; index < kernel.length; index += 1) {
    kernel[index] /= kernelSum;
  }

  const horizontal = new Float64Array(input.length);
  for (let row = 0; row < height; row += 1) {
    const offset = row * width;
    for (let column = 0; column < width; column += 1) {
      let total = 0;
      for (let kernelIndex = 0; kernelIndex < kernel.length; kernelIndex += 1) {
        const sourceColumn = Math.min(
          width - 1,
          Math.max(0, column + kernelIndex - radius),
        );
        total += input[offset + sourceColumn] * kernel[kernelIndex];
      }
      horizontal[offset + column] = total;
    }
  }

  const output = new Float64Array(input.length);
  for (let row = 0; row < height; row += 1) {
    for (let column = 0; column < width; column += 1) {
      let total = 0;
      for (let kernelIndex = 0; kernelIndex < kernel.length; kernelIndex += 1) {
        const sourceRow = Math.min(
          height - 1,
          Math.max(0, row + kernelIndex - radius),
        );
        total += horizontal[sourceRow * width + column] * kernel[kernelIndex];
      }
      output[row * width + column] = total;
    }
  }
  return output;
}

const QGIS_PREVIEW_NOTE =
  "معاينة حاسوبية تقريبية من الراستر الحقيقي نفسه (high-pass Gaussian بنصف قطر 10) مع عزل robust z > 3؛ المخرجات الرسمية من qgis_process gdal:tpitopographicpositionindex تُحفظ في مجلد المشغّلات على جهاز Windows.";

/** QGIS high-pass approximation + exact robust-z spike isolation (preview). */
export function computeQgisStages(
  raster: RunnerRasterRead,
  baseUnits: string,
): RunnerStageLayer[] {
  const { values, width, height } = raster;
  const geometry = geometryOf(raster);
  const valid = validityOf(values);

  const filled = whereValid(values, valid, 0);
  const weights = new Float64Array(values.length);
  for (let index = 0; index < values.length; index += 1) {
    weights[index] = valid[index] === 1 ? 1 : 0;
  }
  const smoothValues = gaussianSmooth(filled, width, height, 10);
  const smoothWeights = gaussianSmooth(weights, width, height, 10);
  const anomaly = new Float64Array(values.length);
  for (let index = 0; index < values.length; index += 1) {
    anomaly[index] =
      valid[index] === 1
        ? values[index] -
          smoothValues[index] / Math.max(smoothWeights[index], 1e-12)
        : Number.NaN;
  }
  const anomalyValid = validityOf(anomaly);

  const spikeDetection = detectMetallicSpikes(anomaly, valid, 3);
  const spikeValues = new Float64Array(values.length);
  const spikeValid = new Uint8Array(values.length);
  for (let index = 0; index < values.length; index += 1) {
    if (spikeDetection.mask[index] === 1 && valid[index] === 1) {
      spikeValues[index] = anomaly[index];
      spikeValid[index] = 1;
    } else {
      spikeValues[index] = SPIKE_TIF_NODATA;
    }
  }

  return [
    {
      key: "qgis-anomaly",
      label: "الشذوذ المحلي · High-pass",
      stageName: "Subsurface Local Anomaly",
      description:
        "مرشح Gaussian عالي التمرير (تقريب حوسبي لـ native:highpass، نصف قطر 10) لعزل الشذوذ تحت السطح المحلي.",
      values: anomaly,
      valid: anomalyValid,
      statistics: arrayStatistics(anomaly, anomalyValid),
      units: baseUnits,
      geometry,
      previewNote: QGIS_PREVIEW_NOTE,
    },
    {
      key: "qgis-metallic-spike",
      label: "البصمة المعدنية · Metallic Spike",
      stageName: "Metallic Spike",
      description:
        "عزل قمم الموصلية العالية (robust z > 3) على مخرج high-pass كملف GeoTIFF مستقل.",
      values: spikeValues,
      valid: spikeValid,
      statistics: arrayStatistics(spikeValues, spikeValid),
      units: baseUnits,
      geometry,
      previewNote: QGIS_PREVIEW_NOTE,
    },
  ];
}

function escapeHtml(value: string): string {
  return value
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function listItems(items: string[]): string {
  if (items.length === 0) {
    return "<li>لا توجد عناصر مسجلة.</li>";
  }
  return items.map((item) => `<li>${escapeHtml(item)}</li>`).join("");
}

/**
 * Builds a fully standalone (no external assets) HTML report from the REAL
 * /execute response so each engine keeps its own independent deliverable.
 */
export function buildStandaloneRunnerReport(
  info: RunnerEngineInfo,
  response: RunnerExecuteResponse,
): string {
  const result = response.result;
  const generatedAt = new Date().toISOString();
  const engineLabel = info.engine.toUpperCase();

  const toolDetailRows: string[] = [];
  if (info.engine === "surfer" && result.surfer_com) {
    const com = result.surfer_com;
    toolDetailRows.push(
      `<tr><td>Surfer COM attempted</td><td>${com.attempted ? "نعم" : "لا"}</td></tr>`,
      `<tr><td>Surfer COM ok</td><td>${com.ok ? "نعم" : "لا"}</td></tr>`,
      `<tr><td>Grids opened hidden</td><td>${com.grids_opened ?? 0}</td></tr>`,
      `<tr><td>Contour maps added</td><td>${com.contour_maps_added ?? 0}</td></tr>`,
      `<tr><td>Project saved</td><td>${com.project_saved ? `نعم · ${escapeHtml(com.project_file ?? "")}` : "لا"}</td></tr>`,
      `<tr><td>COM detail</td><td>${escapeHtml(com.detail ?? "—")}</td></tr>`,
    );
  }
  const toolResult =
    info.engine === "snap" || info.engine === "qgis"
      ? result[info.engine]
      : undefined;
  if (toolResult) {
    toolDetailRows.push(
      `<tr><td>Executable</td><td>${escapeHtml(toolResult.executable ?? "—")}</td></tr>`,
      `<tr><td>Exit code</td><td>${toolResult.exit_code ?? "—"}</td></tr>`,
    );
  }

  const notes = [
    "نموذج التنفيذ: التجهيز (prepare) يرحّل الشبكة في حالة awaiting_permission، والتشغيل الصامت (execute) يمر مرة واحدة فقط بإذن صريح — بدون أي نافذة برنامج (CREATE_NO_WINDOW / Visible = False).",
    "المعاينات ثنائية/ثلاثية الأبعاد في الواجهة تُحسب حاسوبياً من الراستر الحقيقي نفسه وفق خوارزميات المشغّل الموثقة؛ الملفات الرسمية للمخرجات موجودة في مجلد المشغّلات أعلاه.",
    "البصمات المعدنية مرشّح إحصائي (robust z > 3) وليست تأكيداً لوجود جسم مدفون؛ التفسير يتطلب سياقاً جيولوجياً وأثرياً وتحققاً ميدانياً.",
  ];

  return `<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>CarthagoEye · تقرير مستقل — محرك ${escapeHtml(engineLabel)}</title>
<style>
  body { font-family: "Segoe UI", Tahoma, Arial, sans-serif; margin: 2rem auto; max-width: 900px; background: #0f172a; color: #e2e8f0; line-height: 1.7; }
  h1 { font-size: 1.35rem; color: #7dd3fc; }
  h2 { font-size: 1.05rem; margin-top: 2rem; color: #a5f3fc; border-bottom: 1px solid #334155; padding-bottom: 4px; }
  table { border-collapse: collapse; width: 100%; margin-top: 0.5rem; }
  th, td { border: 1px solid #334155; padding: 6px 10px; text-align: right; font-size: 0.85rem; }
  th { background: #1e293b; }
  code { direction: ltr; unicode-bidi: embed; color: #86efac; overflow-wrap: anywhere; }
  .meta { color: #94a3b8; font-size: 0.85rem; }
  .status { color: #4ade80; font-weight: 700; }
  ul { padding-inline-start: 1.4rem; }
  li { margin: 4px 0; font-size: 0.87rem; }
</style>
</head>
<body>
<h1>CarthagoEye · تقرير مستقل — التحليل الصامت تحت السطح · محرك ${escapeHtml(engineLabel)}</h1>
<p class="meta">
  المحرك: <strong>${escapeHtml(info.nameAr)}</strong> ·
  الحالة: <span class="status">${escapeHtml(response.status)}</span> ·
  أُنشئ في: <code>${escapeHtml(generatedAt)}</code>
</p>

<h2>بيانات المهمة (من استجابة /execute الحقيقية)</h2>
<table>
  <tr><th>الحقل</th><th>القيمة</th></tr>
  <tr><td>معرّف المهمة job_id</td><td><code>${escapeHtml(response.job_id)}</code></td></tr>
  <tr><td>المحرك engine</td><td><code>${escapeHtml(response.engine)}</code></td></tr>
  <tr><td>فلتر التحليل analysis_filter</td><td><code>${escapeHtml(response.analysis_filter ?? "—")}</code></td></tr>
  <tr><td>عدد البصمات المعدنية (من المشغّل)</td><td>${result.metallic_spike_count ?? 0}</td></tr>
  <tr><td>مجلد المشغّلات workspaces_dir</td><td><code>${escapeHtml(result.workspaces_dir ?? response.workspaces_dir)}</code></td></tr>
  <tr><td>تقرير المشغّل report.json</td><td><code>${escapeHtml(result.reports?.report_json ?? "—")}</code></td></tr>
  <tr><td>تقرير المشغّل report.html</td><td><code>${escapeHtml(result.reports?.report_html ?? "—")}</code></td></tr>
</table>

<h2>مراحل التحليل المسجلة من المشغّل</h2>
<ul>${listItems(result.stages ?? [])}</ul>

<h2>الملفات المخرجة (في مجلد المشغّلات)</h2>
<ul>${listItems(result.outputs ?? [])}</ul>

${
  toolDetailRows.length > 0
    ? `<h2>تفاصيل أداة المحرك</h2>
<table>
  <tr><th>البند</th><th>القيمة</th></tr>
  ${toolDetailRows.join("")}
</table>`
    : ""
}

<h2>المرشحات الدقيقة التي نُفّذت</h2>
<ul>${listItems(info.pipeline)}</ul>

<h2>إفصاح علمي</h2>
<ul>${listItems(notes)}</ul>

<p class="meta">
  للتقارير الكاملة بالإحصاءات لكل مرحلة انظر report.json الرسمي في مجلد المشغّلات؛
  هذا التقرير مستقل تماماً (بدون أصول خارجية) ويولَّد من استجابة التشغيل الحقيقية.
</p>
</body>
</html>
`;
}
