# Crinale Offline Maps

Public offline `.pmtiles` regional vector map packages and `catalog.json` manifest for **Crinale**.

## Automated Map Generation
The GitHub Actions workflow [`.github/workflows/build-maps.yml`](.github/workflows/build-maps.yml) is driven by [`tools/mapgen/regions.json`](tools/mapgen/regions.json) and runs a parallel build matrix over all geographic sectors. For each sector, [`tools/mapgen/prepare_region_pbf.py`](tools/mapgen/prepare_region_pbf.py) clips, merges, and deduplicates the required OpenStreetMap extracts from [OpenStreetMap France](https://download.openstreetmap.fr/extracts/europe/) and [Geofabrik](https://download.geofabrik.de/) (including North America and cross-border Alpine regions), and then [Planetiler](https://github.com/onthegomap/planetiler), `pyosmium`, GDAL, and `go-pmtiles` generate:
- a regional OpenMapTiles `.pmtiles` vector archive enriched with:
  - a dedicated `hiking_trails` vector layer (CAI/SAC grades `T`, `E`, `EE`, `EEA` and trail `ref` numbers),
  - a `contour` vector layer ([`tools/mapgen/build_contours.py`](tools/mapgen/build_contours.py), 25 m minor / 100 m index elevation contours from SRTM),
- an offline `<region>-places.json` search index,
- a routable `<region>-graph.sqlite` trail graph ([`tools/mapgen/build_trail_graph.py`](tools/mapgen/build_trail_graph.py), schema documented in the script header; elevations from SRTM/AWS Terrain Tiles; excludes non-hiking urban sidewalks/crossings and prunes roads/footways beyond 1 km and forest tracks beyond 2 km from hiking trails; emits non-breaking v1 lookup indexes `idx_edges_from_node`, `idx_edges_to_node`, and `idx_pois_lat_lon` benchmarked in [`docs/P3_01_INDEXING_AND_SPATIAL_BENCHMARK.md`](docs/P3_01_INDEXING_AND_SPATIAL_BENCHMARK.md)), with an optional versioned cross-region junction extension specified in [`docs/CROSS_REGION_JUNCTIONS_SPEC.md`](docs/CROSS_REGION_JUNCTIONS_SPEC.md) (backward-compatible with schema v1), and
- an optional `<region>-terrain.pmtiles` Terrarium `raster-dem` package (standard `z8..z12`, with native `z13` tiles in configured mountain sectors wherever complete coverage exists, [`tools/mapgen/build_terrain.py`](tools/mapgen/build_terrain.py)).

Finally, [`tools/mapgen/generate_catalog.py`](tools/mapgen/generate_catalog.py) emits content-addressed graph URLs (`<region>-graph-<sha256>.sqlite`) with matching sizes and SHA-256 checksums, while [`tools/mapgen/graph_release.py`](tools/mapgen/graph_release.py) verifies graph integrity, cross-region shared junctions (against pinned adjacent artifacts on partial builds), two-phase pre-switch uploads, rollback-safe asset retention, and `catalog.json` publication to the [`maps-latest`](https://github.com/g7proj/crinale-maps/releases/tag/maps-latest) GitHub Release.

Manual `workflow_dispatch` inputs on `build-maps.yml` include `emit_junctions` (default **`true`** on both manual and scheduled builds following verified real-PBF `northeast` dry run [`51935433955`](https://github.com/g7proj/crinale-maps/actions/runs/51935433955), `20/20` jobs, and live publication [`51942123400`](https://github.com/g7proj/crinale-maps/actions/runs/51942123400) on 2026-12-26; set `false` on `workflow_dispatch` for plain-v1 rollback) and `dry_run` (default `false`; stages `candidate-manifest.json`, `verification-report.json`, and `dry-run-summary.json` without modifying `maps-latest`).

### Included Sectors

#### Alpi Orientali
- `alpi-giulie-carniche` — **Alpi Giulie & Carniche** (Carnia, Giulie, Dolomiti Friulane, Triglav & Carinzia)
- `dolomiti` — **Dolomiti** (Cortina, Bellunese, Sella, Marmolada, Pale, Catinaccio & Pusteria)
- `alto-adige-nord` — **Alto Adige Nord & Alpi di Confine** (Venosta, Tessa, Breonie, Aurine, Tirolo & Val Müstair)
- `ortles-brenta-garda` — **Ortles, Brenta & Garda** (Ortles-Cevedale, Adamello, Dolomiti di Brenta, Trento & Lago di Garda)
- `prealpi-venete` — **Prealpi Venete** (Asiago, Monte Grappa, Pasubio, Lessinia, Cansiglio & Pedemontana)

#### Colline, Pianura & Costa
- `carso-pianura-friulana` — **Carso, Collio & Pianura Friulana** (Carso Triestino e Sloveno, Collio, Udine, Pordenone & Costa)
- `pianura-veneta-colli` — **Pianura Veneta, Euganei & Berici** (Colli Euganei e Berici, Montello, Verona, Vicenza, Padova, Treviso & Venezia)

#### Alpi Occidentali
- `chamonix-mont-blanc` — **Chamonix & Monte Bianco** (Chamonix, Mont Blanc, Courmayeur, western Aosta Valley, Valais)

#### Nord America
- `mount-rainier` — **Mount Rainier** (Mount Rainier National Park, Paradise, Sunrise, adjacent Cascades)

The `northeast` workflow input builds the seven overlapping Northeast Italy/cross-border sectors together as a closed partial-build cluster, and `new-mountain-regions` builds both complete new regions together while preserving the existing catalog entries. Individual regions can also be selected.

### Native terrain resolution

The five Alpine sectors use [TINITALY 1.1](https://doi.org/10.13127/tinitaly/1.1), a native 10 m DEM by Tarquini, Isola, Favalli, Battistini and Dotta (INGV, CC BY 4.0). Each region retains one terrain archive. Complete native tiles are appended at zoom 13, with standard coverage retained across the region, including cross-border and incomplete native tiles. Source archive fingerprints and attribution are embedded in the terrain metadata. The catalog reports the actual `terrainMaxZoom`, checksum and byte size. Archives must remain within the application's 250 MiB limit.

Mount Rainier uses the [USGS 3DEP 1/3 arc-second seamless DEM](https://data.usgs.gov/datacatalog/data/USGS%3A3a81321b-c153-416f-98b7-cc8e5f0e17c3) (approximately 10 m, public domain). Chamonix combines French [IGN RGE ALTI](https://www.data.gouv.fr/datasets/rge-alti-r) numerical GeoTIFF coverage sampled at 10 m (Licence Ouverte 2.0) with native TINITALY coverage in Italy. Standard coverage is retained in Switzerland and at incomplete native tile boundaries. Source fingerprints and attribution are recorded in each archive.

Run the manual [Upgrade Native Alpine Terrain workflow](.github/workflows/upgrade-terrain.yml) to upgrade the five published terrain archives independently of the full map build. It verifies the current catalog checksums, preserves the published z8–12 tile payloads, and replaces the native z13 level using `tools/mapgen/upgrade_terrain.py`. All five archives are built and uploaded under content-addressed asset names before the catalog is switched. The catalog update is restricted to their terrain metadata, and the application continues to store each archive under its stable regional filename.

- `g7proj/crinale-maps` worldwide expansion tooling: [`docs/WORLDWIDE_COVERAGE_AUDIT.md`](docs/WORLDWIDE_COVERAGE_AUDIT.md) documents licensing, latitude/antimeridian limits, and hosting costs; [`tools/mapgen/coverage_cells.py`](tools/mapgen/coverage_cells.py) and [`tools/mapgen/pilot_areas.json`](tools/mapgen/pilot_areas.json) provide repeatable `1° × 1°` degree-aligned cell generation with half-open border partitioning and resumable checksum-verified manifests (validated via [`.github/workflows/build-cells-pilot.yml`](.github/workflows/build-cells-pilot.yml)). `emit_junctions` is enabled by default following verified real-PBF `northeast` dry run `51935433955` and live publication `51942123400` on `maps-latest` (2026-12-26; overridable to `false` for plain-v1 rollback).

### Tooling tests
```bash
pip install osmium numpy pillow rasterio pmtiles==3.8.2 pytest
python3 -m pytest tools/mapgen/tests
```
