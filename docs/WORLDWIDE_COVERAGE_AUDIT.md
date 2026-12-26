# Worldwide Coverage Audit — Crinale & `crinale-maps`

**Status:** Completed audit (`Q8-02`); `emit_junctions` enabled by default and live-published for the 7 `northeast` sectors on `maps-latest` (run `51942123400`, 2026-12-26).

This document records the geographic limits, licensing obligations, redistribution rights, update cadence, and hosting-cost analysis for expanding **Crinale** offline terrain and named-place coverage beyond the current 9 regional sectors.

---

## 1. Current Regional Baseline (9 Sectors, 4 Macro-Areas)

- **Alpi Orientali (5 sectors, standard z8–12 + native 10 m TINITALY z13):** `alpi-giulie-carniche`, `dolomiti`, `alto-adige-nord`, `ortles-brenta-garda`, `prealpi-venete`.
- **Colline, Pianura & Costa (2 sectors, standard z8–12):** `carso-pianura-friulana`, `pianura-veneta-colli`.
- **Alpi Occidentali (1 sector, standard z8–12 + IGN RGE ALTI / TINITALY z13):** `chamonix-mont-blanc`.
- **Nord America (1 sector, standard z8–12 + USGS 3DEP z13):** `mount-rainier`.

---

## 2. Elevation & Place Data Sources, Licensing & Redistribution

| Dataset | Coverage | Resolution | License / Redistribution | Attribution Requirement | Notes |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **SRTM 1"/3" / Mapzen Skadi Terrarium** | `60°N – 56°S` | ~30 m / ~90 m | Public domain / AWS Open Data | Credit NASA/USGS SRTM (Mapzen/Terrain Tiles) | Hard latitude ceiling: excludes northern Scandinavia, Iceland, Alaska (`> 60°N`), and southern Patagonia/Antarctica (`< 56°S`). |
| **Copernicus DEM GLO-30** | `85°N – 85°S` | ~30 m | ESA Copernicus License (free worldwide redistribution) | *"Produced using Copernicus WorldDEM-30 © DLR e.V. 2010–2014 and © Airbus Defence and Space GmbH 2014–2018 provided under COPERNICUS by the European Union and ESA."* | Primary recommended global fallback above `60°N` and below `56°S`; includes polar/high-latitude islands and southern Andes. |
| **TINITALY 1.1** *(optional HD z13)* | Italy | 10 m | CC BY 4.0 | Tarquini et al. (2023), INGV, `doi:10.13127/tinitaly/1.1` | Never mandatory; appended as z13 inside standard archives where complete. |
| **USGS 3DEP 1/3"** *(optional HD z13)* | United States | ~10 m | Public domain (U.S. Gov.) | USGS National Map | Never mandatory. |
| **IGN RGE ALTI** *(optional HD z13)* | France | 10 m (resampled) | Licence Ouverte 2.0 | IGN France (`geoservices.ign.fr`) | Never mandatory. |
| **OpenStreetMap (named places & trails)** | Global | Crowdsourced | **ODbL 1.0** | *"© OpenStreetMap contributors"* | Sourced from Geofabrik / OSM.fr regional extracts or weekly planet dumps; redistributed as `-places.json` and `.pmtiles`. |

---

## 3. Geographic Limits & Boundary Edge Cases

1. **High latitudes (`> 60°N` and `< 56°S`):**
   - SRTM contains voids/no data outside `60°N..56°S`. Cells above `60°N` (e.g., Norway, Svalbard, Iceland, Denali) or below `56°S` (e.g., Tierra del Fuego, Antarctica) must use Copernicus DEM GLO-30 or documented regional DEMs.
   - **Web Mercator projection limit:** PMTiles Terrarium XYZ tiles clamp at `±85.05112878°`. `coverage_cells.py` clamps derived cell grids to `[-85°, +85°]`. Polar ice caps beyond `85°` are explicitly out of scope.
2. **Islands & open oceans:**
   - Degree-aligned `1° × 1°` ocean-only cells (zero land elevation and zero named places) should be omitted from manifests rather than generating empty archives.
   - Coastal islands (e.g., Hawaii, Azores, Canary Islands, New Zealand) produce normal single-cell or small-cluster packages without needing bespoke mountain configs.
3. **Cross-border mountain ranges:**
   - Overlapping regional polygons duplicate boundary tiles and place indexes across neighboring downloads.
   - Degree-aligned `1° × 1°` cells (`cell_<n|s>LL_<e|w>LLL`) assign every place using **half-open bounds** (`[min_lon, max_lon)` × `[min_lat, max_lat)` with inclusive upper edge only at `+180°` / `+85°`), guaranteeing **zero duplicate places** and **100% shared-cell reuse** across adjacent areas.
4. **Antimeridian (`±180°`):**
   - Bounding boxes crossing `±180°` (e.g., Fiji, Aleutians, Chukotka) pass `min_lon > max_lon` and are split cleanly into `[min_lon, 180°]` and `[-180°, max_lon]` cell ranges.
   - Existing schema-v1 trail-graph generators still sample raw longitude deltas in `edge_cells`; full trail-graph antimeridian indexing remains a separate follow-up before enabling routing near `±180°`.

---

## 4. Update Frequency, Storage & Hosting Cost Analysis

- **Per-cell standard footprint (z8–12 Terrarium PNG + JSON places, no mandatory HD z13):**
  - Rugged alpine `1° × 1°` cell: `~4–12 MiB` terrain + `~10–120 KiB` places.
  - Low-relief / coastal `1° × 1°` cell: `~0.5–3 MiB` terrain + `~2–40 KiB` places.
  - Global land coverage (~16,000 non-polar `1° × 1°` land cells) would total roughly `~60–120 GiB` compressed at z8–12.
- **GitHub Releases constraints:**
  - Maximum **2 GiB** per single asset; **1,000 assets** per release tag.
  - The current `maps-latest` single release works cleanly for regional packs (~30–60 assets), and is sufficient for a **3-continent pilot** (~10–30 cells).
  - Scaling to global `1° × 1°` cells (> 500 cells) **must** shard releases (e.g., by `10° × 10°` macro-tile or continent release tags) **or** move static object hosting to Cloudflare R2 / Backblaze B2 / S3 (zero-egress R2 free tier covers `10 GiB` storage / `10M` reads/month; beyond free tier `~$0.015/GiB-month` storage, `~$1.50/month` for `100 GiB` with zero egress fees).
- **Recommended update cadence:**
  - Terrain cells (z8–12 Terrarium): **rebuild only on source DEM revision or generator schema bump** (annual / on-demand).
  - Named-place indexes (`-places.json`): **quarterly** incremental rebuild per modified cell (content-addressed SHA-256 filenames allow immutable CDN caching and skip unchanged cells).
  - Regional vector maps & trail graphs: retain monthly scheduled rebuilds via `build-maps.yml`.

---

## 5. `emit_junctions` Production Rollout Gate

**Completed (2026-12-26):** Manual `workflow_dispatch` dry run [`51935433955`](https://github.com/g7proj/crinale-maps/actions/runs/51935433955) succeeded across all `20/20` jobs (`northeast`, all 7 overlapping sectors, `publish-catalog`, `graph-release-report`, and `dry-run-publication`) without modifying `maps-latest`. `emit_junctions` is now **`true` by default** on both `workflow_dispatch` and scheduled builds in `.github/workflows/build-maps.yml`; pass `emit_junctions=false` on `workflow_dispatch` if a plain-v1 rollback build is ever needed.

**Live publication verified (2026-12-26):** Workflow run [`51942123400`](https://github.com/g7proj/crinale-maps/actions/runs/51942123400) promoted the verified `northeast` dry-run artifacts to `maps-latest` (`52` release assets, `9/9` regions intact, `0` missing or mismatched assets, `catalog-previous.json` and previous content-addressed graph assets retained for rollback; `mount-rainier` and `chamonix-mont-blanc` unchanged). Independent download of the live `alto-adige-nord` graph SQLite verified its exact SHA-256 checksum along with `junction_coverage`, `shared_junctions`, and `idx_shared_junctions_node_id`.
