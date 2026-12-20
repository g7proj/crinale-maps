#!/usr/bin/env python3
"""Read native USGS 3DEP 1/3 arc-second terrain and resample complete XYZ tiles."""

from __future__ import annotations

import hashlib
import math
import subprocess
from contextlib import ExitStack
from pathlib import Path

import numpy as np
import rasterio
from rasterio.transform import from_bounds
from rasterio.warp import Resampling, reproject, transform_bounds

from tinitaly_hd import TILE_SIDE, _download, _intersects, tile_bounds

SOURCE_URL = (
    "https://prd-tnm.s3.amazonaws.com/StagedProducts/Elevation/13/TIFF/current/"
    "{tile}/USGS_13_{tile}.tif"
)
SOURCE_DOI = "https://data.usgs.gov/datacatalog/data/USGS%3A3a81321b-c153-416f-98b7-cc8e5f0e17c3"
ATTRIBUTION = "U.S. Geological Survey, 3DEP 1/3 arc-second seamless DEM (NAVD88 elevations), public domain"
MAX_SOURCE_BYTES = 1_000_000_000
NATIVE_RESOLUTION_DEG = 1 / 10800
MAX_SOURCE_DIMENSION = 11000


def _source_cells(bounds: tuple[float, ...]) -> list[tuple[str, tuple[int, int, int, int]]]:
    """Find the one-degree cells, identified by their north-west corner."""
    west, south, east, north = bounds
    if not (-180 <= west < east <= 180 and -90 <= south < north <= 90):
        raise ValueError(f"Invalid USGS terrain bounds: {bounds}")
    cells = []
    for cell_north in range(math.floor(south) + 1, math.ceil(north) + 1):
        for cell_west in range(math.floor(west), math.ceil(east)):
            lat = f"{'n' if cell_north >= 0 else 's'}{abs(cell_north):02d}"
            lon = f"{'e' if cell_west >= 0 else 'w'}{abs(cell_west):03d}"
            cells.append((lat + lon, (cell_west, cell_north - 1, cell_west + 1, cell_north)))
    return cells


def _download_if_present(url: str, target: Path) -> bool:
    """Skip definitively missing source cells; propagate transport or integrity failures."""
    try:
        _download(url, target, MAX_SOURCE_BYTES)
    except subprocess.CalledProcessError as error:
        if error.returncode != 22:
            raise
        result = subprocess.run(
            ["curl", "--silent", "--show-error", "--head", "--location", "--proto", "=https",
             "--proto-redir", "=https", "--connect-timeout", "30", "--max-time", "60",
             "--output", "-", "--write-out", "%{http_code}", url],
            capture_output=True, text=True, check=True,
        )
        if result.stdout.endswith(("404", "410")):
            return False
        raise
    return True


def _validate_source(source, name: str, expected_bounds: tuple[int, int, int, int]) -> None:
    if source.crs is None or source.crs.to_epsg() != 4269 or source.count != 1:
        raise ValueError(f"Unexpected USGS 3DEP raster format: {name}")
    if (
        not np.allclose(source.res, (NATIVE_RESOLUTION_DEG, NATIVE_RESOLUTION_DEG), rtol=0.01, atol=1e-10)
        or source.nodata is None
        or not 1 <= source.width <= MAX_SOURCE_DIMENSION
        or not 1 <= source.height <= MAX_SOURCE_DIMENSION
        or not np.allclose(source.bounds, expected_bounds, rtol=0, atol=0.002)
    ):
        raise ValueError(f"Unexpected USGS 3DEP native grid: {name}")


class Usgs3depTerrain:
    """Context-managed set of published 10 m terrain cells with source attribution."""

    def __init__(self, cache: Path, bounds: tuple[float, ...]):
        self.cache = cache
        self.bounds = bounds
        self.sources = []
        self.fingerprints = {}
        self.stack = ExitStack()

    def __enter__(self) -> Usgs3depTerrain:
        try:
            self.cache.mkdir(parents=True, exist_ok=True)
            for name, expected_bounds in _source_cells(self.bounds):
                raster = self.cache / f"USGS_13_{name}.tif"
                if not raster.is_file() and not _download_if_present(SOURCE_URL.format(tile=name), raster):
                    continue
                if not 1 <= raster.stat().st_size <= MAX_SOURCE_BYTES:
                    raise ValueError(f"Invalid USGS 3DEP raster size: {name}")
                with raster.open("rb") as stream:
                    self.fingerprints[name] = hashlib.file_digest(stream, "sha256").hexdigest()
                source = self.stack.enter_context(rasterio.open(raster))
                _validate_source(source, name, expected_bounds)
                self.sources.append((source, transform_bounds(source.crs, "EPSG:3857", *source.bounds)))
            return self
        except BaseException:
            self.stack.close()
            raise

    def __exit__(self, *exc):
        self.stack.close()

    def sample(self, x: int, y: int) -> np.ndarray | None:
        """Return a complete native-resolution resampling, or None for any missing coverage."""
        bounds = tile_bounds(x, y)
        transform = from_bounds(*bounds, TILE_SIDE, TILE_SIDE)
        elevations = np.full((TILE_SIDE, TILE_SIDE), np.nan, dtype=np.float32)
        for source, source_bounds in self.sources:
            if not _intersects(bounds, source_bounds):
                continue
            sampled = np.full_like(elevations, np.nan)
            reproject(
                source=rasterio.band(source, 1), destination=sampled,
                dst_transform=transform, dst_crs="EPSG:3857", src_nodata=source.nodata,
                dst_nodata=np.nan, resampling=Resampling.bilinear,
            )
            valid = np.isfinite(sampled) & (sampled >= -500.0) & (sampled <= 9000.0)
            np.copyto(elevations, sampled, where=valid & ~np.isfinite(elevations))
        return elevations if np.isfinite(elevations).all() else None
