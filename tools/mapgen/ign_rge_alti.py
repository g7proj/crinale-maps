#!/usr/bin/env python3
"""Read the French IGN RGE ALTI open terrain via its numeric GeoTIFF WMS."""

from __future__ import annotations

import hashlib
import math
import time
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import urlencode

import numpy as np
import rasterio
from rasterio.transform import from_bounds
from rasterio.warp import Resampling, reproject, transform_bounds

from tinitaly_hd import TILE_SIDE, _download, _intersects, tile_bounds

SOURCE_DOI = "https://www.data.gouv.fr/datasets/rge-alti-r"
ATTRIBUTION = "IGN, RGE ALTI® (France), Licence Ouverte 2.0"
WMS_URL = "https://data.geopf.fr/wms-r/wms"
LAYER = "ELEVATION.ELEVATIONGRIDCOVERAGE.HIGHRES"
SOURCE_CRS = "EPSG:2154"
SOURCE_RESOLUTION = 10
CELL_METERS = 15_000
PADDING_METERS = 20
RASTER_SIDE = (CELL_METERS + 2 * PADDING_METERS) // SOURCE_RESOLUTION
MAX_SOURCE_CELLS = 180
MAX_RASTER_BYTES = 12_000_000
NODATA = -99999.0
# The official WMS allows 40 requests/s; this generator is serial and deliberately slower.
REQUEST_INTERVAL_SECONDS = 0.1


def _source_cells(bounds: tuple[float, ...]) -> list[tuple[int, int]]:
    """Return a bounded list of Lambert-93 cell origins intersecting the WGS84 region."""
    west, south, east, north = transform_bounds("EPSG:4326", SOURCE_CRS, *bounds)
    x_start, x_stop = math.floor(west / CELL_METERS), math.ceil(east / CELL_METERS)
    y_start, y_stop = math.floor(south / CELL_METERS), math.ceil(north / CELL_METERS)
    count = (x_stop - x_start) * (y_stop - y_start)
    if not 1 <= count <= MAX_SOURCE_CELLS:
        raise ValueError(f"IGN source region requires {count} cells; expected 1–{MAX_SOURCE_CELLS}")
    return [
        (x * CELL_METERS, y * CELL_METERS)
        for y in range(y_start, y_stop)
        for x in range(x_start, x_stop)
    ]


def _cell_bounds(cell: tuple[int, int]) -> tuple[int, int, int, int]:
    """Include a two-pixel overlap so reprojection remains accurate at cell seams."""
    x, y = cell
    return x - PADDING_METERS, y - PADDING_METERS, x + CELL_METERS + PADDING_METERS, y + CELL_METERS + PADDING_METERS


def _cell_url(cell: tuple[int, int]) -> str:
    """Construct an official WMS GetMap request for raw numeric terrain samples."""
    parameters = {
        'SERVICE': 'WMS', 'VERSION': '1.3.0', 'REQUEST': 'GetMap',
        'LAYERS': LAYER, 'STYLES': 'normal', 'FORMAT': 'image/geotiff',
        'CRS': SOURCE_CRS, 'WIDTH': RASTER_SIDE, 'HEIGHT': RASTER_SIDE,
        'BBOX': ','.join(str(value) for value in _cell_bounds(cell)),
    }
    return f"{WMS_URL}?{urlencode(parameters)}"


def _validate_raster(source, cell: tuple[int, int]) -> None:
    """Reject nonnumeric, unexpectedly projected, or misregistered WMS responses."""
    if (
        source.driver != "GTiff" or source.count != 1 or source.dtypes != ("float32",)
        or (source.width, source.height) != (RASTER_SIDE, RASTER_SIDE)
        or source.nodata != NODATA or source.crs is None
    ):
        raise ValueError(f"Unexpected IGN raster format for cell {cell}")
    # IGN returns the Lambert-93 projection parameters without an EPSG authority,
    # and labels the nearly identical ellipsoid as WGS84. Check the parameters
    # explicitly rather than trusting that descriptive label or a missing EPSG code.
    if source.crs.to_epsg() != 2154:
        projection = source.crs.to_dict()
        expected = {
            "proj": "lcc", "lat_0": 46.5, "lon_0": 3, "lat_1": 49, "lat_2": 44,
            "x_0": 700000, "y_0": 6600000, "units": "m",
        }
        if any(projection.get(k) != v for k, v in expected.items()) or projection.get("ellps") not in ("GRS80", "WGS84"):
            raise ValueError(f"Unexpected IGN raster projection for cell {cell}")
    expected_transform = from_bounds(*_cell_bounds(cell), RASTER_SIDE, RASTER_SIDE)
    if not np.allclose(tuple(source.transform), tuple(expected_transform), rtol=0, atol=0.01):
        raise ValueError(f"Unexpected IGN raster grid for cell {cell}")


def _valid_elevations(data: np.ndarray) -> np.ndarray:
    return np.isfinite(data) & (data >= -500.0) & (data <= 9000.0)


class IgnRgeAltiTerrain:
    """Context-managed set of IGN RGE ALTI terrain cells sampled on a 10 m grid."""

    source_url = SOURCE_DOI
    attribution = ATTRIBUTION

    def __init__(self, cache: Path, bounds: tuple[float, ...]):
        self.cache = cache
        self.bounds = bounds
        self.sources = []
        self.fingerprints = {}
        self.stack = ExitStack()

    def __enter__(self) -> IgnRgeAltiTerrain:
        try:
            self.cache.mkdir(parents=True, exist_ok=True)
            for cell in _source_cells(self.bounds):
                name = f"rge-alti-10m-{cell[0]}-{cell[1]}.tif"
                path = self.cache / name
                if not path.is_file():
                    _download(_cell_url(cell), path, MAX_RASTER_BYTES)
                    time.sleep(REQUEST_INTERVAL_SECONDS)
                if not 1 <= path.stat().st_size <= MAX_RASTER_BYTES:
                    raise ValueError(f"Unexpected IGN raster size: {name}")
                with path.open("rb") as stream:
                    self.fingerprints[name] = hashlib.file_digest(stream, "sha256").hexdigest()
                with rasterio.open(path) as source:
                    _validate_raster(source, cell)
                    # The WMS fills areas outside its survey (e.g. Switzerland)
                    # with nodata. Do not retain or repeatedly warp empty rasters.
                    if not _valid_elevations(source.read(1)).any():
                        continue
                source = self.stack.enter_context(rasterio.open(path))
                self.sources.append((source, transform_bounds(SOURCE_CRS, "EPSG:3857", *source.bounds)))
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
                src_crs=SOURCE_CRS, src_transform=source.transform,
                dst_transform=transform, dst_crs="EPSG:3857", src_nodata=NODATA,
                dst_nodata=np.nan, resampling=Resampling.bilinear,
            )
            valid = _valid_elevations(sampled)
            np.copyto(elevations, sampled, where=valid & ~np.isfinite(elevations))
        return elevations if np.isfinite(elevations).all() else None
