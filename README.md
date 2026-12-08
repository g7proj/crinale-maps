# Crinale Offline Maps

Public offline `.pmtiles` regional vector map packages and `catalog.json` manifest for **Crinale**.

## Automated Map Generation
The GitHub Actions workflow [`.github/workflows/build-maps.yml`](.github/workflows/build-maps.yml) uses [Planetiler](https://github.com/onthegomap/planetiler), `pyosmium`, GDAL, and Geofabrik OpenStreetMap extracts to generate regional OpenMapTiles `.pmtiles` archives enriched with:
- a dedicated `hiking_trails` vector layer (CAI/SAC grades `T`, `E`, `EE`, `EEA` and trail `ref` numbers),
- a `contour` vector layer ([`tools/mapgen/build_contours.py`](tools/mapgen/build_contours.py), 25 m minor / 100 m index elevation contours from SRTM),
- an offline `<region>-places.json` search index,
- a routable `<region>-graph.sqlite` trail graph ([`tools/mapgen/build_trail_graph.py`](tools/mapgen/build_trail_graph.py), schema documented in the script header; elevations from SRTM/AWS Terrain Tiles), and
- an optional `<region>-terrain.pmtiles` Terrarium `raster-dem` package (`z8..z12`, [`tools/mapgen/build_terrain.py`](tools/mapgen/build_terrain.py)),

computes SHA-256 checksums via [`tools/mapgen/generate_catalog.py`](tools/mapgen/generate_catalog.py), and publishes them to the [`maps-latest`](https://github.com/g7proj/crinale-maps/releases/tag/maps-latest) GitHub Release.

### Included Regions
- `friuli-venezia-giulia` — Friuli-Venezia Giulia (Alpi Carniche, Giulie & Dolomiti Friulane)
- `dolomiti-bellunesi` — Dolomiti & Bellunese (Veneto / Trentino-Alto Adige)

### Tooling tests
```bash
pip install osmium numpy pillow pytest
python3 -m pytest tools/mapgen/tests
```
