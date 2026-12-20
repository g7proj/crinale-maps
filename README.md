# Crinale Offline Maps

Public offline `.pmtiles` regional vector map packages and `catalog.json` manifest for **Crinale**.

## Automated Map Generation
The GitHub Actions workflow [`.github/workflows/build-maps.yml`](.github/workflows/build-maps.yml) is driven by [`tools/mapgen/regions.json`](tools/mapgen/regions.json) and runs a parallel build matrix over all geographic sectors. For each sector, [`tools/mapgen/prepare_region_pbf.py`](tools/mapgen/prepare_region_pbf.py) clips, merges, and deduplicates the required European OpenStreetMap extracts from [OpenStreetMap France](https://download.openstreetmap.fr/extracts/europe/) and [Geofabrik](https://download.geofabrik.de/europe/) (including cross-border coverage in Austria, Slovenia, Switzerland, and Croatia), and then [Planetiler](https://github.com/onthegomap/planetiler), `pyosmium`, GDAL, and `go-pmtiles` generate:
- a regional OpenMapTiles `.pmtiles` vector archive enriched with:
  - a dedicated `hiking_trails` vector layer (CAI/SAC grades `T`, `E`, `EE`, `EEA` and trail `ref` numbers),
  - a `contour` vector layer ([`tools/mapgen/build_contours.py`](tools/mapgen/build_contours.py), 25 m minor / 100 m index elevation contours from SRTM),
- an offline `<region>-places.json` search index,
- a routable `<region>-graph.sqlite` trail graph ([`tools/mapgen/build_trail_graph.py`](tools/mapgen/build_trail_graph.py), schema documented in the script header; elevations from SRTM/AWS Terrain Tiles), and
- an optional `<region>-terrain.pmtiles` Terrarium `raster-dem` package (standard `z8..z12`, with native `z13` tiles in the five Alpine sectors wherever complete coverage exists, [`tools/mapgen/build_terrain.py`](tools/mapgen/build_terrain.py)).

Finally, [`tools/mapgen/generate_catalog.py`](tools/mapgen/generate_catalog.py) computes SHA-256 checksums, writes `catalog.json` (including `macroArea` and `bounds`), and publishes all assets to the [`maps-latest`](https://github.com/g7proj/crinale-maps/releases/tag/maps-latest) GitHub Release.

### Included Sectors (Northeast Italy & Cross-Border Alps)

#### Alpi Orientali
- `alpi-giulie-carniche` — **Alpi Giulie & Carniche** (Carnia, Giulie, Dolomiti Friulane, Triglav & Carinzia)
- `dolomiti` — **Dolomiti** (Cortina, Bellunese, Sella, Marmolada, Pale, Catinaccio & Pusteria)
- `alto-adige-nord` — **Alto Adige Nord & Alpi di Confine** (Venosta, Tessa, Breonie, Aurine, Tirolo & Val Müstair)
- `ortles-brenta-garda` — **Ortles, Brenta & Garda** (Ortles-Cevedale, Adamello, Dolomiti di Brenta, Trento & Lago di Garda)
- `prealpi-venete` — **Prealpi Venete** (Asiago, Monte Grappa, Pasubio, Lessinia, Cansiglio & Pedemontana)

#### Colline, Pianura & Costa
- `carso-pianura-friulana` — **Carso, Collio & Pianura Friulana** (Carso Triestino e Sloveno, Collio, Udine, Pordenone & Costa)
- `pianura-veneta-colli` — **Pianura Veneta, Euganei & Berici** (Colli Euganei e Berici, Montello, Verona, Vicenza, Padova, Treviso & Venezia)

### Native terrain resolution

The five Alpine sectors use [TINITALY 1.1](https://doi.org/10.13127/tinitaly/1.1), a native 10 m DEM by Tarquini, Isola, Favalli, Battistini and Dotta (INGV, CC BY 4.0). Each region retains one terrain archive. Complete native tiles are appended at zoom 13, with standard coverage retained across the region, including cross-border and incomplete native tiles. Source archive fingerprints and attribution are embedded in the terrain metadata. The catalog reports the actual `terrainMaxZoom`, checksum and byte size. Archives must remain within the application's 250 MiB limit.

Run the manual [Upgrade Native Alpine Terrain workflow](.github/workflows/upgrade-terrain.yml) to upgrade the five published terrain archives independently of the full map build. It verifies the current catalog checksums, preserves the published z8–12 tile payloads, and replaces the native z13 level using `tools/mapgen/upgrade_terrain.py`. All five archives are built and uploaded under content-addressed asset names before the catalog is switched. The catalog update is restricted to their terrain metadata, and the application continues to store each archive under its stable regional filename.

### Tooling tests
```bash
pip install osmium numpy pillow rasterio pmtiles==3.8.2 pytest
python3 -m pytest tools/mapgen/tests
```
