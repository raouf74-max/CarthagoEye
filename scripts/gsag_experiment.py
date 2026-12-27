"""Empirical check of GDAL's GSAG (Surfer ASCII grid) output format.

Run from the repository root or scripts/ folder; the probe writes
gsag_probe.grd / gsag_probe.prj into the current directory (both extensions
are gitignored).
"""
import os
import numpy as np
import rasterio
from rasterio.crs import CRS
from rasterio.shutil import copy as copy_raster
from rasterio.io import MemoryFile
from rasterio.transform import from_origin

NODATA = 1.70141e38
values = np.array(
    [
        [1.0, 2.0, np.nan, 4.0],
        [5.0, np.inf, 7.0, 8.0],
        [9.0, 10.0, 11.0, np.nan],
    ],
    dtype=np.float32,
)
values[~np.isfinite(values)] = NODATA

print("=== DRIVERS ===")
with rasterio.Env() as env:
    drivers = env.drivers()
    print("GSAG available:", "GSAG" in drivers)
    print("GS* drivers:", sorted(d for d in drivers if d.startswith("GS")))

with MemoryFile() as mem:
    with mem.open(
        driver="GTiff",
        height=3,
        width=4,
        count=1,
        dtype="float32",
        crs="EPSG:32632",
        transform=from_origin(500000.0, 4000000.0, 10.0, 10.0),
        nodata=NODATA,
    ) as dst:
        dst.write(values, 1)
    with mem.open() as src:
        copy_raster(src, "gsag_probe.grd", driver="GSAG")

print("=== FILES IN CWD ===")
print([name for name in os.listdir(".") if name.startswith("gsag")])

with open("gsag_probe.grd", "rb") as handle:
    raw = handle.read()
print("=== GSAG OUTPUT (repr) ===")
print(repr(raw))

with rasterio.open("gsag_probe.grd") as grd:
    print("=== READ BACK (no .prj sidecar) ===")
    print("crs:", grd.crs, "| isNone:", grd.crs is None)

with open("gsag_probe.prj", "w", encoding="utf-8") as handle:
    handle.write(CRS.from_epsg(32632).to_wkt())

with rasterio.open("gsag_probe.grd") as grd:
    print("=== READ BACK (with .prj sidecar) ===")
    print("crs:", grd.crs)
    data = grd.read(1, masked=True)
    print("nodata:", grd.nodata)
    print("transform:", grd.transform)
    print("data:\n", np.asarray(data.filled(np.nan)))
