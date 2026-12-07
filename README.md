# Crinale Offline Maps

Public offline `.pmtiles` regional vector map packages and `catalog.json` manifest for **Crinale**.

## Automated Map Generation
The GitHub Actions workflow [`.github/workflows/build-maps.yml`](.github/workflows/build-maps.yml) uses [Planetiler](https://github.com/onthegomap/planetiler), `pyosmium`, and Geofabrik OpenStreetMap extracts to generate regional OpenMapTiles `.pmtiles` archives enriched with a dedicated `hiking_trails` vector layer (CAI/SAC grades `T`, `E`, `EE`, `EEA` and trail `ref` numbers) plus an offline `<region>-places.json` search index, computes SHA-256 checksums via [`tools/mapgen/generate_catalog.py`](tools/mapgen/generate_catalog.py), and publishes them to the [`maps-latest`](https://github.com/g7proj/crinale-maps/releases/tag/maps-latest) GitHub Release.

### Included Regions
- `friuli-venezia-giulia` — Friuli-Venezia Giulia (Alpi Carniche, Giulie & Dolomiti Friulane)
- `dolomiti-bellunesi` — Dolomiti & Bellunese (Veneto / Trentino-Alto Adige)
