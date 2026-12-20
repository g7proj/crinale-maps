"""Tests for native USGS cell selection, validation and Terrarium sampling."""

from __future__ import annotations

import math
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from rasterio.crs import CRS
from rasterio.io import MemoryFile
from rasterio.transform import from_bounds
from rasterio.warp import transform_bounds

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import usgs_3dep as usgs  # noqa: E402


def test_source_cells_cover_rainier_region() -> None:
    cells = dict(usgs._source_cells((-122.65, 46.13, -120.85, 47.43)))
    assert cells == {
        "n47w123": (-123, 46, -122, 47),
        "n47w122": (-122, 46, -121, 47),
        "n47w121": (-121, 46, -120, 47),
        "n48w123": (-123, 47, -122, 48),
        "n48w122": (-122, 47, -121, 48),
        "n48w121": (-121, 47, -120, 48),
    }
    assert usgs._source_cells((-122, 46, -121, 47)) == [("n47w122", (-122, 46, -121, 47))]


def test_source_grid_requires_native_resolution() -> None:
    bounds = (-122, 46, -121, 47)
    native = SimpleNamespace(
        crs=CRS.from_epsg(4269), count=1, res=(1 / 10800, 1 / 10800),
        nodata=-999999, width=10812, height=10812, bounds=bounds,
    )
    usgs._validate_source(native, "n47w122", bounds)
    native.res = (1 / 3600, 1 / 3600)
    with pytest.raises(ValueError, match="native grid"):
        usgs._validate_source(native, "n47w122", bounds)


def test_missing_source_cell_is_skipped_without_hiding_download_failures(tmp_path: Path, monkeypatch) -> None:
    url = usgs.SOURCE_URL.format(tile="n47w122")
    target = tmp_path / "source.tif"

    def failed_download(*args):
        raise subprocess.CalledProcessError(22, "curl")

    monkeypatch.setattr(usgs, "_download", failed_download)
    monkeypatch.setattr(usgs.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout="HTTP/1.1 404\n404"))
    assert not usgs._download_if_present(url, target)
    monkeypatch.setattr(usgs.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout="HTTP/1.1 500\n500"))
    with pytest.raises(subprocess.CalledProcessError):
        usgs._download_if_present(url, target)


@pytest.mark.parametrize("complete", [True, False])
def test_native_raster_sampling_requires_full_xyz_coverage(tmp_path: Path, complete: bool) -> None:
    lon, lat = -121.73, 46.79
    x = math.floor((lon + 180) / 360 * 8192)
    y = math.floor((1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * 8192)
    west, south, east, north = transform_bounds("EPSG:3857", "EPSG:4269", *usgs.tile_bounds(x, y))
    padding = 0.001
    bounds = (west - padding, south - padding, east + padding, north + padding)
    width = math.ceil((bounds[2] - bounds[0]) / usgs.NATIVE_RESOLUTION_DEG)
    height = math.ceil((bounds[3] - bounds[1]) / usgs.NATIVE_RESOLUTION_DEG)
    nodata = -9999
    elevations = np.full((height, width), 1800, dtype=np.float32)
    if not complete:
        elevations[:, :width // 2] = nodata
    provider = usgs.Usgs3depTerrain(tmp_path, (-122, 46, -121, 47))
    with MemoryFile() as memory:
        with memory.open(
            driver="GTiff", width=width, height=height, count=1, dtype="float32",
            crs="EPSG:4269", transform=from_bounds(*bounds, width, height), nodata=nodata,
        ) as source:
            source.write(elevations, 1)
            provider.sources.append((source, transform_bounds(source.crs, "EPSG:3857", *source.bounds)))
            result = provider.sample(x, y)
            if complete:
                assert result is not None
                assert result.shape == (256, 256)
                assert np.allclose(result, 1800)
            else:
                assert result is None
            assert provider.sample(x + 10, y) is None
