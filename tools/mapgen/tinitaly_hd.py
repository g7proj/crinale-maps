#!/usr/bin/env python3
"""Read native TINITALY 1.1 ten-metre terrain and resample complete XYZ tiles."""

from __future__ import annotations

import hashlib
import math
import re
import shutil
import subprocess
import zipfile
from contextlib import ExitStack
from pathlib import Path

import numpy as np
import rasterio
from rasterio.transform import from_bounds
from rasterio.warp import Resampling, reproject, transform_bounds

INDEX_URL = "https://tinitaly.pi.ingv.it/Download_Area1_1.html"
SOURCE_URL = "https://tinitaly.pi.ingv.it/data_1.1/{tile}/{tile}.zip"
SOURCE_DOI = "https://doi.org/10.13127/tinitaly/1.1"
ATTRIBUTION = "Tarquini, Isola, Favalli, Battistini and Dotta (2023), TINITALY 1.1, INGV, CC BY 4.0"
HD_ZOOM = 13
TILE_SIDE = 256
MERCATOR_HALF_WORLD = 20037508.342789244
SOURCE_CELL_METERS = 50_000
MAX_ARCHIVE_BYTES = 150_000_000
MAX_RASTER_BYTES = 150_000_000
MAX_INDEX_BYTES = 512_000
SOURCE_TILE_RE = re.compile(r'data_1\.1/(w\d{5,6}_s10)/\1\.zip')


def _download(url: str, target: Path, limit: int) -> None:
    temporary = target.with_suffix(target.suffix + ".download")
    try:
        subprocess.run(
            ["curl", "--fail", "--silent", "--show-error", "--location", "--proto", "=https",
             "--proto-redir", "=https", "--retry", "2", "--connect-timeout", "30",
             "--max-time", "600", "--max-filesize", str(limit), "--output", str(temporary), url],
            check=True,
        )
        if not 1 <= temporary.stat().st_size <= limit:
            raise ValueError(f"Unexpected source size: {url}")
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


def _source_names(bounds: tuple[float, ...], available: set[str]) -> list[str]:
    """Find the native 50 km source cells intersecting a WGS84 region."""
    west, south, east, north = transform_bounds("EPSG:4326", "EPSG:32632", *bounds)
    x_start = math.floor(west / SOURCE_CELL_METERS)
    x_end = math.floor(east / SOURCE_CELL_METERS)
    y_start = math.floor(south / SOURCE_CELL_METERS)
    y_end = math.floor(north / SOURCE_CELL_METERS)
    names = [
        f"w{y * 5:03d}{x * 5:02d}_s10"
        for y in range(y_start, y_end + 1)
        for x in range(x_start, x_end + 1)
    ]
    return [name for name in names if name in available]


def _extract(archive: Path, target: Path) -> None:
    if not 1 <= archive.stat().st_size <= MAX_ARCHIVE_BYTES:
        raise ValueError(f"Invalid source archive size: {archive.name}")
    temporary = target.with_suffix(".tif.tmp")
    try:
        with zipfile.ZipFile(archive) as source:
            rasters = [entry for entry in source.infolist() if entry.filename.lower().endswith((".tif", ".tiff"))]
            if len(rasters) != 1 or not 1 <= rasters[0].file_size <= MAX_RASTER_BYTES:
                raise ValueError(f"Expected one bounded GeoTIFF in {archive.name}")
            with source.open(rasters[0]) as stream, temporary.open("wb") as destination:
                shutil.copyfileobj(stream, destination)
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


def tile_bounds(x: int, y: int, zoom: int = HD_ZOOM) -> tuple[float, float, float, float]:
    side = 2 * MERCATOR_HALF_WORLD / (1 << zoom)
    left = -MERCATOR_HALF_WORLD + x * side
    top = MERCATOR_HALF_WORLD - y * side
    return left, top - side, left + side, top


def _intersects(a: tuple[float, ...], b: tuple[float, ...]) -> bool:
    return a[0] < b[2] and a[2] > b[0] and a[1] < b[3] and a[3] > b[1]


class TinitalyTerrain:
    """Context-managed set of published 10 m terrain cells with source attribution."""

    def __init__(self, cache: Path, bounds: tuple[float, ...]):
        self.cache = cache
        self.bounds = bounds
        self.sources = []
        self.fingerprints = {}
        self.stack = ExitStack()

    def __enter__(self) -> TinitalyTerrain:
        try:
            self.cache.mkdir(parents=True, exist_ok=True)
            index = self.cache / "index.html"
            if not index.is_file():
                _download(INDEX_URL, index, MAX_INDEX_BYTES)
            if index.stat().st_size > MAX_INDEX_BYTES:
                raise ValueError("TINITALY source index exceeds expected size")
            available = set(SOURCE_TILE_RE.findall(index.read_text(encoding="utf-8")))
            if not available:
                raise ValueError("No native terrain source tiles in the official index")
            for name in _source_names(self.bounds, available):
                archive = self.cache / f"{name}.zip"
                if not archive.is_file():
                    _download(SOURCE_URL.format(tile=name), archive, MAX_ARCHIVE_BYTES)
                raster = self.cache / f"{name}.tif"
                _extract(archive, raster)
                with archive.open("rb") as stream:
                    self.fingerprints[name] = hashlib.file_digest(stream, "sha256").hexdigest()
                source = self.stack.enter_context(rasterio.open(raster))
                if source.crs is None or source.crs.to_epsg() != 32632 or source.count != 1:
                    raise ValueError(f"Unexpected TINITALY raster format: {name}")
                if not np.allclose(source.res, (10, 10)) or source.nodata is None:
                    raise ValueError(f"Unexpected TINITALY raster grid: {name}")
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
