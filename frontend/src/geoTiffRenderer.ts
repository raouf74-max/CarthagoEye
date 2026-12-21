import type { Feature, FeatureCollection, Polygon } from "geojson";
import { fromArrayBuffer } from "geotiff";
import proj4 from "proj4";
import type { AnalysisStatistics } from "./api";

export type RasterCoordinates = [
  [number, number],
  [number, number],
  [number, number],
  [number, number],
];

export interface RenderedRaster {
  imageUrl: string;
  coordinates: RasterCoordinates;
  low: number;
  high: number;
  width: number;
  height: number;
}

export interface AnomalyCellProperties {
  mean_value: number;
  z_score: number;
  display_height_m: number;
  valid_pixel_count: number;
}

const colorStops = [
  [68, 1, 84],
  [59, 82, 139],
  [33, 145, 140],
  [94, 201, 98],
  [253, 231, 37],
] as const;

export function getUtmDefinition(crs: string): string {
  const match = /^EPSG:(326|327)(\d{2})$/i.exec(crs.trim());
  if (!match) {
    throw new Error(`نظام الإحداثيات ${crs || "غير المعروف"} ليس UTM صالحاً للعرض.`);
  }
  const south = match[1] === "327" ? " +south" : "";
  return `+proj=utm +zone=${Number(match[2])}${south} +datum=WGS84 +units=m +no_defs +type=crs`;
}

function quantile(sorted: number[], fraction: number): number {
  const position = (sorted.length - 1) * fraction;
  const lower = Math.floor(position);
  const upper = Math.ceil(position);
  const weight = position - lower;
  return sorted[lower] * (1 - weight) + sorted[upper] * weight;
}

function interpolateColor(value: number): [number, number, number] {
  const scaled = Math.min(1, Math.max(0, value)) * (colorStops.length - 1);
  const start = Math.floor(scaled);
  const end = Math.min(start + 1, colorStops.length - 1);
  const fraction = scaled - start;
  return [0, 1, 2].map((channel) =>
    Math.round(
      colorStops[start][channel] * (1 - fraction) +
        colorStops[end][channel] * fraction,
    ),
  ) as [number, number, number];
}

function toBlob(canvas: HTMLCanvasElement): Promise<Blob> {
  return new Promise((resolve, reject) => {
    canvas.toBlob((blob) => {
      if (blob) {
        resolve(blob);
      } else {
        reject(new Error("تعذر تحويل طبقة GeoTIFF إلى صورة للعرض."));
      }
    }, "image/png");
  });
}

export async function renderGeoTiff(
  blob: Blob,
  crs: string,
): Promise<RenderedRaster> {
  const tiff = await fromArrayBuffer(await blob.arrayBuffer());
  const image = await tiff.getImage();
  const width = image.getWidth();
  const height = image.getHeight();
  const raster = await image.readRasters({ samples: [0] });
  const values = raster[0];

  const sampleStride = Math.max(1, Math.floor(values.length / 50_000));
  const sample: number[] = [];
  for (let index = 0; index < values.length; index += sampleStride) {
    const value = Number(values[index]);
    if (Number.isFinite(value)) {
      sample.push(value);
    }
  }
  if (sample.length === 0) {
    throw new Error("لا تحتوي طبقة التحليل على بكسلات صالحة للعرض.");
  }
  sample.sort((left, right) => left - right);
  const low = quantile(sample, 0.02);
  const high = quantile(sample, 0.98);
  const range = high > low ? high - low : 1;

  const canvas = document.createElement("canvas");
  canvas.width = width;
  canvas.height = height;
  const context = canvas.getContext("2d");
  if (!context) {
    throw new Error("تعذر تهيئة سطح الرسم لطبقة التحليل.");
  }
  const imageData = context.createImageData(width, height);
  for (let index = 0; index < values.length; index += 1) {
    const value = Number(values[index]);
    if (!Number.isFinite(value)) {
      continue;
    }
    const [red, green, blue] = interpolateColor((value - low) / range);
    const offset = index * 4;
    imageData.data[offset] = red;
    imageData.data[offset + 1] = green;
    imageData.data[offset + 2] = blue;
    imageData.data[offset + 3] = 235;
  }
  context.putImageData(imageData, 0, 0);
  const imageBlob = await toBlob(canvas);
  const imageUrl = URL.createObjectURL(imageBlob);

  const [minX, minY, maxX, maxY] = image.getBoundingBox();
  const utmDefinition = getUtmDefinition(crs);
  const toLngLat = (point: [number, number]): [number, number] => {
    const projected = proj4(utmDefinition, "EPSG:4326", point);
    return [projected[0], projected[1]];
  };
  const coordinates: RasterCoordinates = [
    toLngLat([minX, maxY]),
    toLngLat([maxX, maxY]),
    toLngLat([maxX, minY]),
    toLngLat([minX, minY]),
  ];

  return { imageUrl, coordinates, low, high, width, height };
}

/**
 * Renders a raw single-band stage array (NaN = invalid) to a PNG blob using
 * the same 2–98% stretch and color ramp as `renderGeoTiff`, so runner stage
 * previews stay visually consistent with the main analysis layer.
 */
export async function renderValuesToPngBlob(
  values: ArrayLike<number>,
  width: number,
  height: number,
): Promise<Blob> {
  const sampleStride = Math.max(1, Math.floor(values.length / 50_000));
  const sample: number[] = [];
  for (let index = 0; index < values.length; index += sampleStride) {
    const value = Number(values[index]);
    if (Number.isFinite(value)) {
      sample.push(value);
    }
  }
  if (sample.length === 0) {
    throw new Error("لا تحتوي طبقة المرحلة على بكسلات صالحة للعرض.");
  }
  sample.sort((left, right) => left - right);
  const low = quantile(sample, 0.02);
  const high = quantile(sample, 0.98);
  const range = high > low ? high - low : 1;

  const canvas = document.createElement("canvas");
  canvas.width = width;
  canvas.height = height;
  const context = canvas.getContext("2d");
  if (!context) {
    throw new Error("تعذر تهيئة سطح الرسم لمعاينة مرحلة المشغّل.");
  }
  const imageData = context.createImageData(width, height);
  for (let index = 0; index < values.length; index += 1) {
    const value = Number(values[index]);
    if (!Number.isFinite(value)) {
      continue;
    }
    const [red, green, blue] = interpolateColor((value - low) / range);
    const offset = index * 4;
    imageData.data[offset] = red;
    imageData.data[offset + 1] = green;
    imageData.data[offset + 2] = blue;
    imageData.data[offset + 3] = 235;
  }
  context.putImageData(imageData, 0, 0);
  return toBlob(canvas);
}

export async function createAnomalyExtrusions(
  blob: Blob,
  crs: string,
  statistics: AnalysisStatistics,
): Promise<FeatureCollection<Polygon, AnomalyCellProperties>> {
  const tiff = await fromArrayBuffer(await blob.arrayBuffer());
  const image = await tiff.getImage();
  const width = image.getWidth();
  const height = image.getHeight();
  const raster = await image.readRasters({ samples: [0] });
  const values = raster[0];
  const maxCells = 2500;
  const stride = Math.max(1, Math.ceil(Math.sqrt((width * height) / maxCells)));
  const [originX, originY] = image.getOrigin();
  const [resolutionX, resolutionY] = image.getResolution();
  const utmDefinition = getUtmDefinition(crs);
  const toLngLat = (point: [number, number]): [number, number] => {
    const projected = proj4(utmDefinition, "EPSG:4326", point);
    return [projected[0], projected[1]];
  };
  const standardDeviation = statistics.standard_deviation;
  const features: Array<Feature<Polygon, AnomalyCellProperties>> = [];

  for (let rowStart = 0; rowStart < height; rowStart += stride) {
    const rowEnd = Math.min(rowStart + stride, height);
    for (let columnStart = 0; columnStart < width; columnStart += stride) {
      const columnEnd = Math.min(columnStart + stride, width);
      let sum = 0;
      let validPixelCount = 0;
      for (let row = rowStart; row < rowEnd; row += 1) {
        const rowOffset = row * width;
        for (let column = columnStart; column < columnEnd; column += 1) {
          const value = Number(values[rowOffset + column]);
          if (Number.isFinite(value)) {
            sum += value;
            validPixelCount += 1;
          }
        }
      }
      if (validPixelCount === 0) {
        continue;
      }

      const meanValue = sum / validPixelCount;
      const zScore =
        Number.isFinite(standardDeviation) && standardDeviation > 0
          ? (meanValue - statistics.mean) / standardDeviation
          : 0;
      // Unbounded, sensor-driven vertical scale: 30 m per |Z-score| with no
      // artificial ceiling, so penetrating-sensor (L/P-band SAR) and
      // geophysical depth grids can drive full dynamic depth rendering.
      const displayHeight = Math.abs(zScore) * 30;
      const upperLeft: [number, number] = [
        originX + columnStart * resolutionX,
        originY + rowStart * resolutionY,
      ];
      const upperRight: [number, number] = [
        originX + columnEnd * resolutionX,
        originY + rowStart * resolutionY,
      ];
      const lowerRight: [number, number] = [
        originX + columnEnd * resolutionX,
        originY + rowEnd * resolutionY,
      ];
      const lowerLeft: [number, number] = [
        originX + columnStart * resolutionX,
        originY + rowEnd * resolutionY,
      ];
      const ring = [
        toLngLat(upperLeft),
        toLngLat(upperRight),
        toLngLat(lowerRight),
        toLngLat(lowerLeft),
        toLngLat(upperLeft),
      ];
      features.push({
        type: "Feature",
        properties: {
          mean_value: meanValue,
          z_score: zScore,
          display_height_m: displayHeight,
          valid_pixel_count: validPixelCount,
        },
        geometry: { type: "Polygon", coordinates: [ring] },
      });
    }
  }

  return { type: "FeatureCollection", features };
}
