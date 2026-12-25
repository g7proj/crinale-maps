"""Tests for the IGN RGE ALTI native-tile source."""

import math
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_bounds

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ign_rge_alti as ign  # noqa: E402


def _xyz(lon: float, lat: float) -> tuple[int, int]:
    n = 1 << 13
    return (
        math.floor((lon + 180.0) / 360.0 * n),
        math.floor((1.0 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2.0 * n),
    )


def test_source_request_is_numeric_bounded_and_native_resolution() -> None:
    cells = ign._source_cells((6.50, 45.50, 7.50, 46.28))
    assert 1 < len(cells) <= ign.MAX_SOURCE_CELLS
    assert len(set(cells)) == len(cells)
    url = urlparse(ign._cell_url(cells[0]))
    assert (url.scheme, url.netloc, url.path) == ("https", "data.geopf.fr", "/wms-r/wms")
    query = parse_qs(url.query)
    assert query["LAYERS"] == ["ELEVATION.ELEVATIONGRIDCOVERAGE.HIGHRES"]
    assert query["FORMAT"] == ["image/geotiff"]
    assert query["CRS"] == ["EPSG:2154"]
    west, south, east, north = map(float, query["BBOX"][0].split(","))
    assert (east - west) / int(query["WIDTH"][0]) == 10
    assert (north - south) / int(query["HEIGHT"][0]) == 10
    with pytest.raises(ValueError, match="cells"):
        ign._source_cells((0.0, 40.0, 10.0, 50.0))


def test_native_sampling_cache_and_missing_coverage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Reduce fixture raster size while preserving the 10 m native grid and seam padding.
    monkeypatch.setattr(ign, "CELL_METERS", 5_000)
    monkeypatch.setattr(ign, "RASTER_SIDE", 504)
    monkeypatch.setattr(ign.time, "sleep", lambda seconds: None)
    downloads = []

    def fake_download(url: str, target: Path, limit: int) -> None:
        downloads.append(url)
        query = parse_qs(urlparse(url).query)
        bounds = tuple(map(float, query["BBOX"][0].split(",")))
        values = np.full((ign.RASTER_SIDE, ign.RASTER_SIDE), 1234.5, dtype=np.float32)
        with rasterio.open(
            target, "w", driver="GTiff", count=1, dtype="float32",
            width=ign.RASTER_SIDE, height=ign.RASTER_SIDE, crs="EPSG:2154",
            transform=from_bounds(*bounds, ign.RASTER_SIDE, ign.RASTER_SIDE), nodata=ign.NODATA,
        ) as dataset:
            dataset.write(values, 1)

    monkeypatch.setattr(ign, "_download", fake_download)
    bounds = (6.80, 45.86, 6.92, 45.98)
    sample_x, sample_y = _xyz(6.86, 45.92)
    with ign.IgnRgeAltiTerrain(tmp_path, bounds) as terrain:
        sample = terrain.sample(sample_x, sample_y)
        assert sample is not None and sample.shape == (256, 256)
        assert np.allclose(sample, 1234.5)
        assert terrain.sample(*_xyz(8.0, 46.5)) is None
        assert len(terrain.fingerprints) == len(downloads)
        assert all(len(value) == 64 for value in terrain.fingerprints.values())
    count = len(downloads)
    with ign.IgnRgeAltiTerrain(tmp_path, bounds) as terrain:
        assert terrain.sample(sample_x, sample_y) is not None
    assert len(downloads) == count

    # Simulate incomplete source coverage even though the tile intersects the raster grid.
    for path in tmp_path.glob("*.tif"):
        with rasterio.open(path, "r+") as dataset:
            dataset.write(np.full((ign.RASTER_SIDE, ign.RASTER_SIDE), ign.NODATA, dtype=np.float32), 1)
    with ign.IgnRgeAltiTerrain(tmp_path, bounds) as terrain:
        assert terrain.sample(sample_x, sample_y) is None
