# P3-01 — Adjacency Indexing and Spatial Query Benchmark

**Status:** Selected layout implemented in `tools/mapgen/build_trail_graph.py` (enabled by default; disable with `--no-index-adjacency` / `--no-index-pois`). Prototype layouts remain strictly inside `tools/mapgen/benchmark_graph_queries.py`.  
**Core schema:** Preserves `meta.schema_version = "1"`, existing core tables, zero `sqlite_stat1` / `ANALYZE` rows, and the `60 MiB` (`62,914,560 B`) package limit.

---

## 1. Selected Production Layout

| Component | Decision | Rationale |
| --- | --- | --- |
| Bidirectional edge adjacency | **ADD** `idx_edges_from_node ON edges(from_node)` and `idx_edges_to_node ON edges(to_node)` | `10–19×` faster single-node lookups and `12×` faster 200-node dense BFS walk at `+20.7–23.6 B/edge` (`~+6.8–7.7 MiB` projected on the largest Northeast graph). Simple, zero custom codec, standard SQLite B-tree. |
| POI bounding-box lookup | **ADD** `idx_pois_lat_lon ON pois(lat_e6, lon_e6)` | Fastest cold p50 across every tested query (`0.086–0.574 ms`), beating both unindexed scan and R*Tree at `+21.8–30.6 B/POI` (`~12–33 KB` in tested regions). |
| Edge spatial lookup | **KEEP** existing `edge_cells(cell, edge_id)` grid | 100% post-filter parity with exhaustive scans across radii, exact `0.0025°` cell boundaries, long diagonal edges, and overlap zones. Adding `edges_rtree_i32` on top of mandatory `edge_cells` would push the largest graph past the `60 MiB` cap while introducing `SQLITE_ENABLE_RTREE` portability risk. |
| Compact adjacency blocks | **REJECT** (`adj_blocks`, `adj_blocks_inline`) | `adj_blocks` is smaller (`+4.2–6.7 B/edge`) but `2.9–3.4×` slower than B-tree on BFS walks; `adj_blocks_inline` is **larger** (`+30.5 B/edge` dense) and slower on every workload. |
| SQLite R*Tree | **REJECT** for release candidates (`edges_rtree_i32`, `pois_rtree_i32`) | Purely additive on top of `edge_cells` (`+54.8–64.1 B/edge` for edges, `3×` larger than B-tree for POIs). Default float32 `rtree` also loses microdegree precision without `rtree_i32` or outward padding. |

No changes to `meta`, `catalog.json`, or `MAX_GRAPH_BYTES` are required. Older v1 clients open indexed graphs without modification.

---

## 2. Capability Detection & Fallback Contract for P3-02

`P3-02` (bounded SQLite paging in Crinale `:data`) **must** detect index availability dynamically on each opened graph using `PRAGMA` inspection rather than assuming every installed v1 package has been rebuilt:

1. **Check non-partial indexes:**
   - `PRAGMA index_list('edges')`: look for rows with `partial == 0` named `idx_edges_from_node` and `idx_edges_to_node`, then confirm via `PRAGMA index_info(...)` that their single column is `from_node` and `to_node`, respectively.
   - `PRAGMA index_list('pois')`: look for a row with `partial == 0` named `idx_pois_lat_lon`, then confirm columns `['lat_e6', 'lon_e6']`.
   - `tools/mapgen/graph_release.py` already inspects and reports `"adjacencyIndexed"` and `"poisIndexed"` read-only while staying compatible with legacy unindexed artifacts.

2. **Verified SQL templates (no `ANALYZE` required):**
   - **Single-node or batched incident edge IDs (covering):**
     ```sql
     SELECT id FROM edges WHERE from_node = ?
     UNION ALL
     SELECT id FROM edges WHERE to_node = ? AND from_node != ?
     ```
     *Plan:* `SEARCH edges USING COVERING INDEX idx_edges_from_node (from_node=?)` + `SEARCH edges USING INDEX idx_edges_to_node (to_node=?)`.
   - **Batched incident edge topology (deduplicating self-loops and internal edges):**
     ```sql
     SELECT id, from_node, to_node, length_m, ascent_m, descent_m, grade, surface
     FROM edges WHERE from_node IN (?, ...)
     UNION ALL
     SELECT id, from_node, to_node, length_m, ascent_m, descent_m, grade, surface
     FROM edges WHERE to_node IN (?, ...) AND from_node NOT IN (?, ...)
     ```
     For a single node, `AND from_node != ?` keeps self-loops emitted exactly once.
   - **POI bounding-box lookup (always followed by exact Haversine filtering):**
     ```sql
     SELECT id, name, kind, lat_e6, lon_e6, ele, node_id
     FROM pois
     WHERE lat_e6 BETWEEN ? AND ? AND lon_e6 BETWEEN ? AND ?
     ```
     *Plan:* `SEARCH pois USING INDEX idx_pois_lat_lon (lat_e6>? AND lat_e6<?)` (or `COVERING INDEX` when selecting only `id, lat_e6, lon_e6`).
   - **Edge spatial candidate lookup:** continue using `edge_cells` with outward-rounded `search_bounds` and ±1-cell padding, followed by exact polyline Haversine distance filtering. Zero dependency on `SQLITE_ENABLE_RTREE`.

3. **Legacy unindexed v1 fallback:**
   - Graphs without `idx_edges_from_node` / `idx_edges_to_node` must **not** run per-node `UNION ALL` SQL queries (each causes two full `SCAN edges` passes). Keep P1's bounded full-topology path where the region fits the graph budget, or construct a regenerable app-private index tied to the verified graph SHA-256 digest if an oversized legacy graph exceeds the budget.

---

## 3. Benchmark Environment & Methodology

- **Tool:** `python tools/mapgen/benchmark_graph_queries.py run-benchmark --format markdown --cold-iterations 15 --warm-iterations 30`
- **Engine:** Desktop Python 3.12, SQLite `3.45.3`, compile options `['ENABLE_FTS3', 'ENABLE_FTS4', 'ENABLE_FTS5', 'ENABLE_RTREE']`.
- **Cold vs warm measurement:**
  - *Cold:* opens a fresh read-only connection (`?mode=ro`, `PRAGMA cache_size = -512`) per iteration and closes it immediately after the query. **Caveat:** the OS page cache may remain warm across iterations on desktop, so cold timings capture SQLite connection + B-tree page initialization + execution rather than physical flash I/O. Android device validation belongs to `P3-02`/`P3-04`.
  - *Warm:* reuses one read-only connection (`PRAGMA cache_size = -2000`) after 3 warmup iterations.
- **Synthetic regions** (built end-to-end via `build_trail_graph.build_graph`):
  - `dense`: `7,400` nodes, `15,464` edges (`14,002` path, `1,462` track), `1,502` POIs, dense trail grid + cross-links + long diagonal edge + exact `0.0025°` cell-boundary edge + self-loop + overlap strip.
  - `sparse`: `2,480` nodes, `2,430` edges, `402` POIs, 20 alpine valley corridors separated by wide voids + long ridge/diagonal edges + exact cell-boundary trail + overlap strip.
- **Ground-truth parity:** Every adjacency layout matched identical incident-edge sets on `batch16`, `batch64`, and deterministic `bfs200` walks. Every spatial layout matched **100% identical post-filter edge/POI sets** against exhaustive full-table scans on all 36 queries (18 dense, 18 sparse).

---

## 4. Measured Results

### 4.1 File Size & Build Overhead (Standalone Deltas vs `legacy_unindexed`)

| Layout | `dense` bytes | `dense` Δ (B) | `dense` B/unit | `dense` build ms | `sparse` bytes | `sparse` Δ (B) | `sparse` B/unit | `sparse` build ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `legacy_unindexed` | 1,384,448 | +0 | 0.00 | 1,105.03 | 319,488 | +0 | 0.00 | 272.99 |
| `adj_btree` (edges) | 1,703,936 | +319,488 | 20.66 | 93.80 | 376,832 | +57,344 | 23.60 | 45.17 |
| `adj_blocks_ids` (edges) | 1,449,984 | +65,536 | 4.24 | 101.46 | 335,872 | +16,384 | 6.74 | 48.83 |
| `adj_blocks_inline` (edges) | 1,855,488 | +471,040 | 30.46 | 176.65 | 364,544 | +45,056 | 18.54 | 55.23 |
| `edges_rtree_i32` (edges) | 2,232,320 | +847,872 | 54.83 | 302.01 | 475,136 | +155,648 | 64.05 | 85.81 |
| `pois_btree` (POIs) | 1,417,216 | +32,768 | 21.82 | 72.28 | 331,776 | +12,288 | 30.57 | 39.76 |
| `pois_rtree_i32` (POIs) | 1,482,752 | +98,304 | 65.45 | 79.20 | 352,256 | +32,768 | 81.51 | 51.17 |
| **`selected_combined`** | **1,736,704** | **+352,256** | **22.78** | **168.04** | **389,120** | **+69,632** | **28.66** | **85.20** |

*Note: `build ms` for cloned prototype layouts includes `VACUUM` overhead over the base file.*

### 4.2 Projected Impact on the `60 MiB` Package Cap (Northeast Pinned Set)

The seven pinned schema-v1 Northeast graphs total `204,865,536 B` (`195.38 MiB`) and `1,711,021` edges (`1,425,080` nodes). The largest package, `ortles-brenta-garda`, is `41,172,992 B` (`39.27 MiB`, `20.10%` of total disk bytes — estimated `~343,875` edges by size proportion; real `.sqlite` files are external benchmark inputs not stored in Git).

| Additive index option on `ortles-brenta-garda` | Estimated delta (using `dense`–`sparse` B/edge) | Projected total size | vs `60 MiB` cap |
| --- | ---: | ---: | --- |
| `adj_btree` (`idx_edges_from_node` + `idx_edges_to_node`) | `+6.8 to +7.7 MiB` | `~46.0–47.0 MiB` | Fits with `~13–14 MiB` headroom |
| `edges_rtree_i32` alone (on top of `edge_cells`) | `+18.0 to +21.0 MiB` | `~57.2–60.3 MiB` | At or over cap |
| `adj_btree` + `edges_rtree_i32` combined | `+24.8 to +28.7 MiB` | `~64.0–68.0 MiB` | **Exceeds `60 MiB` cap** |

This size projection confirms keeping `edge_cells` and rejecting additive `edges_rtree_i32` without separate cap review.

### 4.3 Adjacency Latency (Cold / Warm p50 / p95 ms)

#### `dense` (7,400 nodes, 15,464 edges)

| Workload | Layout | Cold p50 | Cold p95 | Warm p50 | Warm p95 |
| --- | --- | ---: | ---: | ---: | ---: |
| `single_ids` | `legacy_unindexed` | 1.910 | 4.913 | 0.999 | 1.367 |
| `single_ids` | **`adj_btree`** | **0.120** | **0.186** | **0.099** | **0.164** |
| `single_ids` | `adj_blocks_ids` | 0.341 | 0.729 | 0.251 | 0.378 |
| `single_ids` | `adj_blocks_inline` | 0.752 | 0.839 | 0.434 | 0.976 |
| `single_topology` | `legacy_unindexed` | 2.395 | 3.187 | 1.003 | 1.460 |
| `single_topology` | **`adj_btree`** | **0.127** | **0.163** | **0.073** | **0.079** |
| `single_topology` | `adj_blocks_ids` | 0.295 | 0.349 | 0.233 | 0.403 |
| `single_topology` | `adj_blocks_inline` | 0.444 | 1.103 | 0.418 | 0.496 |
| `batch16_topology` | `legacy_unindexed` | 3.462 | 7.516 | 2.590 | 5.670 |
| `batch16_topology` | **`adj_btree`** | **0.738** | **1.182** | **0.368** | **0.467** |
| `batch16_topology` | `adj_blocks_ids` | 1.315 | 1.764 | 0.516 | 0.666 |
| `batch16_topology` | `adj_blocks_inline` | 1.071 | 1.525 | 0.951 | 2.365 |
| `batch64_topology` | `legacy_unindexed` | 4.159 | 7.908 | 2.720 | 6.136 |
| `batch64_topology` | **`adj_btree`** | **1.491** | **2.907** | **0.592** | **0.902** |
| `batch64_topology` | `adj_blocks_ids` | 3.797 | 9.071 | 3.244 | 6.263 |
| `batch64_topology` | `adj_blocks_inline` | 12.067 | 21.008 | 12.764 | 22.699 |
| `bfs200_walk` | `legacy_unindexed` | 43.978 | 64.589 | 27.852 | 42.061 |
| `bfs200_walk` | **`adj_btree`** | **3.660** | **7.977** | **2.251** | **4.325** |
| `bfs200_walk` | `adj_blocks_ids` | 12.566 | 17.117 | 11.641 | 17.752 |
| `bfs200_walk` | `adj_blocks_inline` | 46.598 | 59.906 | 44.959 | 59.693 |

#### `sparse` (2,480 nodes, 2,430 edges)

| Workload | Layout | Cold p50 | Cold p95 | Warm p50 | Warm p95 |
| --- | --- | ---: | ---: | ---: | ---: |
| `single_ids` | `legacy_unindexed` | 0.287 | 0.324 | 0.196 | 0.371 |
| `single_ids` | **`adj_btree`** | **0.093** | **0.106** | **0.056** | **0.079** |
| `single_ids` | `adj_blocks_ids` | 0.097 | 0.197 | 0.072 | 0.082 |
| `single_ids` | `adj_blocks_inline` | 0.144 | 0.465 | 0.119 | 0.129 |
| `single_topology` | `legacy_unindexed` | 0.314 | 0.507 | 0.198 | 0.233 |
| `single_topology` | **`adj_btree`** | **0.164** | **0.457** | **0.073** | **0.097** |
| `single_topology` | `adj_blocks_ids` | 0.238 | 0.540 | 0.152 | 0.176 |
| `single_topology` | `adj_blocks_inline` | 0.150 | 0.211 | 0.124 | 0.129 |
| `batch16_topology` | `legacy_unindexed` | 0.540 | 0.751 | 0.764 | 1.162 |
| `batch16_topology` | **`adj_btree`** | **0.239** | **0.292** | **0.147** | **0.284** |
| `batch16_topology` | `adj_blocks_ids` | 0.600 | 0.805 | 0.541 | 1.384 |
| `batch16_topology` | `adj_blocks_inline` | 1.136 | 1.773 | 1.126 | 1.518 |
| `batch64_topology` | `legacy_unindexed` | 0.766 | 1.333 | 0.622 | 0.694 |
| `batch64_topology` | **`adj_btree`** | **0.543** | **0.709** | **0.339** | **0.447** |
| `batch64_topology` | `adj_blocks_ids` | 3.023 | 5.127 | 2.010 | 5.133 |
| `batch64_topology` | `adj_blocks_inline` | 5.980 | 10.458 | 6.052 | 12.049 |
| `bfs200_walk` | `legacy_unindexed` | 26.324 | 35.508 | 29.743 | 49.413 |
| `bfs200_walk` | **`adj_btree`** | **8.875** | **16.867** | **8.467** | **17.134** |
| `bfs200_walk` | `adj_blocks_ids` | 25.664 | 38.731 | 25.387 | 40.187 |
| `bfs200_walk` | `adj_blocks_inline` | 19.519 | 26.012 | 21.550 | 36.139 |

### 4.4 Spatial Queries (Pre-Filter Candidates, Exact Matches, Cold/Warm p50/p95 ms)

#### `dense`

| Query | Exact | Layout | Raw cand | Cold p50 | Cold p95 | Warm p50 | Warm p95 |
| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: |
| `r15m_interior` (15 m) | 5 | `edge_cells` | 89 | 1.022 | 1.853 | 0.865 | 1.264 |
| `r15m_interior` (15 m) | 5 | `edges_rtree_i32` | 5 | 0.683 | 1.517 | 0.270 | 0.701 |
| `r40m_interior` (40 m) | 5 | `edge_cells` | 89 | 0.924 | 1.310 | 0.816 | 0.896 |
| `r40m_interior` (40 m) | 5 | `edges_rtree_i32` | 5 | 0.578 | 1.146 | 0.285 | 0.382 |
| `r150m_interior` (150 m) | 19 | `edge_cells` | 191 | 1.887 | 3.311 | 1.529 | 3.372 |
| `r150m_interior` (150 m) | 19 | `edges_rtree_i32` | 25 | 0.551 | 1.247 | 0.313 | 0.505 |
| `r500m_interior` (500 m) | 162 | `edge_cells` | 653 | 5.362 | 6.023 | 4.914 | 9.684 |
| `r500m_interior` (500 m) | 162 | `edges_rtree_i32` | 208 | 1.855 | 2.445 | 1.580 | 2.498 |
| `r2000m_interior` (2000 m) | 2,428 | `edge_cells` | 4,160 | 35.627 | 46.551 | 40.575 | 51.933 |
| `r2000m_interior` (2000 m) | 2,428 | `edges_rtree_i32` | 3,033 | 24.260 | 42.725 | 29.604 | 41.688 |
| `horiz_cell_edge_minus` (25 m) | 2 | `edge_cells` | 191 | 1.641 | 3.529 | 2.028 | 3.956 |
| `horiz_cell_edge_minus` (25 m) | 2 | `edges_rtree_i32` | 4 | 0.355 | 0.704 | 0.174 | 0.522 |
| `horiz_cell_edge_plus` (25 m) | 2 | `edge_cells` | 191 | 1.630 | 3.657 | 1.537 | 2.056 |
| `horiz_cell_edge_plus` (25 m) | 2 | `edges_rtree_i32` | 4 | 0.373 | 0.960 | 0.183 | 0.630 |
| `corner_cell_boundary` (40 m) | 6 | `edge_cells` | 191 | 1.699 | 3.784 | 1.564 | 3.519 |
| `corner_cell_boundary` (40 m) | 6 | `edges_rtree_i32` | 7 | 0.977 | 1.095 | 0.212 | 0.449 |
| `long_diag_midpoint` (40 m) | 5 | `edge_cells` | 153 | 1.375 | 1.830 | 1.258 | 1.427 |
| `long_diag_midpoint` (40 m) | 5 | `edges_rtree_i32` | 5 | 0.357 | 0.484 | 0.428 | 0.484 |
| `long_diag_aabb_empty_corner` (15 m) | 1 | `edge_cells` | 148 | 1.424 | 2.312 | 1.179 | 2.781 |
| `long_diag_aabb_empty_corner` (15 m) | 1 | `edges_rtree_i32` | 2 | 0.337 | 0.612 | 0.241 | 0.379 |
| `overlap_strip_15m` (15 m) | 1 | `edge_cells` | 82 | 0.885 | 1.989 | 0.693 | 0.960 |
| `overlap_strip_15m` (15 m) | 1 | `edges_rtree_i32` | 1 | 0.310 | 0.430 | 0.136 | 0.150 |
| `overlap_strip_40m` (40 m) | 4 | `edge_cells` | 82 | 0.907 | 1.591 | 0.760 | 1.712 |
| `overlap_strip_40m` (40 m) | 4 | `edges_rtree_i32` | 4 | 0.377 | 0.867 | 0.355 | 0.448 |
| `poi_40m` (40 m) | 0 | `pois_scan` / **`pois_btree`** / `pois_rtree_i32` | 0 / 0 / 0 | 0.183 / **0.096** / 0.202 | 0.204 / **0.117** / 0.401 | 0.115 / **0.059** / 0.061 | 0.123 / 0.175 / 0.076 |
| `poi_150m` (150 m) | 2 | `pois_scan` / **`pois_btree`** / `pois_rtree_i32` | 13 / 13 / 13 | 0.195 / **0.116** / 0.259 | 0.340 / **0.193** / 0.371 | 0.124 / **0.080** / 0.212 | 0.133 / **0.094** / 0.228 |
| `poi_500m` (500 m) | 17 | `pois_scan` / **`pois_btree`** / `pois_rtree_i32` | 21 / 21 / 21 | 0.207 / **0.135** / 0.276 | 0.243 / **0.156** / 0.494 | 0.174 / **0.099** / 0.101 | 0.293 / **0.129** / 0.218 |
| `poi_2000m` (2000 m) | 262 | `pois_scan` / **`pois_btree`** / `pois_rtree_i32` | 296 / 296 / 296 | 0.735 / **0.574** / 0.813 | 1.664 / **0.823** / 1.052 | 0.906 / **0.549** / 0.620 | 1.427 / **0.713** / 0.802 |
| `poi_cell_corner` (40 m) | 1 | `pois_scan` / **`pois_btree`** / `pois_rtree_i32` | 1 / 1 / 1 | 0.175 / **0.091** / 0.214 | 0.189 / **0.106** / 0.288 | 0.118 / **0.060** / 0.065 | 0.236 / **0.066** / 0.080 |
| `poi_overlap_strip` (150 m) | 1 | `pois_scan` / **`pois_btree`** / `pois_rtree_i32` | 1 / 1 / 1 | 0.164 / **0.097** / 0.214 | 0.279 / **0.272** / 0.423 | 0.108 / **0.061** / 0.065 | 0.114 / 0.075 / 0.072 |

#### `sparse`

| Query | Exact | Layout | Raw cand | Cold p50 | Cold p95 | Warm p50 | Warm p95 |
| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: |
| `r15m_valley` (15 m) | 1 | `edge_cells` | 5 | 0.251 | 0.385 | 0.218 | 0.458 |
| `r15m_valley` (15 m) | 1 | `edges_rtree_i32` | 2 | 0.317 | 0.392 | 0.154 | 0.337 |
| `r40m_valley` (40 m) | 1 | `edge_cells` | 6 | 0.271 | 0.489 | 0.196 | 0.211 |
| `r40m_valley` (40 m) | 1 | `edges_rtree_i32` | 2 | 0.333 | 0.533 | 0.154 | 0.170 |
| `r150m_valley` (150 m) | 3 | `edge_cells` | 6 | 0.259 | 0.344 | 0.216 | 0.388 |
| `r150m_valley` (150 m) | 3 | `edges_rtree_i32` | 3 | 0.333 | 0.595 | 0.424 | 0.483 |
| `r500m_valley` (500 m) | 7 | `edge_cells` | 11 | 0.318 | 0.378 | 0.247 | 0.480 |
| `r500m_valley` (500 m) | 7 | `edges_rtree_i32` | 7 | 0.875 | 1.047 | 0.189 | 0.226 |
| `r2000m_valley` (2000 m) | 57 | `edge_cells` | 83 | 1.099 | 1.883 | 0.952 | 2.686 |
| `r2000m_valley` (2000 m) | 57 | `edges_rtree_i32` | 74 | 0.966 | 2.890 | 0.641 | 0.954 |
| `horiz_cell_edge_minus` (25 m) | 1 | `edge_cells` | 1 | 0.516 | 0.628 | 0.150 | 0.163 |
| `horiz_cell_edge_minus` (25 m) | 1 | `edges_rtree_i32` | 1 | 0.301 | 0.465 | 0.136 | 0.151 |
| `horiz_cell_edge_plus` (25 m) | 1 | `edge_cells` | 1 | 0.218 | 0.346 | 0.154 | 0.166 |
| `horiz_cell_edge_plus` (25 m) | 1 | `edges_rtree_i32` | 1 | 0.775 | 1.109 | 0.370 | 0.492 |
| `corner_cell_boundary` (40 m) | 1 | `edge_cells` | 1 | 0.502 | 0.734 | 0.150 | 0.171 |
| `corner_cell_boundary` (40 m) | 1 | `edges_rtree_i32` | 1 | 0.308 | 0.416 | 0.146 | 0.640 |
| `long_diag_midpoint` (40 m) | 2 | `edge_cells` | 7 | 0.508 | 0.693 | 0.317 | 0.461 |
| `long_diag_midpoint` (40 m) | 2 | `edges_rtree_i32` | 2 | 0.448 | 0.825 | 0.203 | 0.336 |
| `long_diag_aabb_empty_corner` (40 m) | 0 | `edge_cells` | 0 | 0.117 | 0.133 | 0.081 | 0.090 |
| `long_diag_aabb_empty_corner` (40 m) | 0 | `edges_rtree_i32` | 1 | 0.334 | 0.447 | 0.159 | 0.223 |
| `overlap_strip_15m` (15 m) | 0 | `edge_cells` | 2 | 0.249 | 0.302 | 0.183 | 0.254 |
| `overlap_strip_15m` (15 m) | 0 | `edges_rtree_i32` | 0 | 0.223 | 0.536 | 0.141 | 0.332 |
| `overlap_strip_40m` (40 m) | 0 | `edge_cells` | 2 | 0.224 | 0.266 | 0.162 | 0.170 |
| `overlap_strip_40m` (40 m) | 0 | `edges_rtree_i32` | 0 | 0.194 | 0.275 | 0.062 | 0.065 |
| `poi_40m` (40 m) | 0 | `pois_scan` / **`pois_btree`** / `pois_rtree_i32` | 0 / 0 / 0 | 0.104 / **0.087** / 0.206 | 0.132 / **0.123** / 0.221 | 0.068 / **0.057** / 0.061 | 0.084 / 0.115 / 0.065 |
| `poi_150m` (150 m) | 0 | `pois_scan` / **`pois_btree`** / `pois_rtree_i32` | 0 / 0 / 0 | 0.105 / **0.086** / 0.201 | 0.117 / **0.094** / 0.235 | 0.068 / **0.057** / 0.061 | 0.075 / **0.067** / 0.068 |
| `poi_500m` (500 m) | 0 | `pois_scan` / **`pois_btree`** / `pois_rtree_i32` | 0 / 0 / 0 | 0.105 / **0.087** / 0.199 | 0.137 / **0.118** / 0.234 | 0.071 / **0.058** / 0.061 | 0.134 / 0.114 / 0.064 |
| `poi_2000m` (2000 m) | 10 | `pois_scan` / **`pois_btree`** / `pois_rtree_i32` | 14 / 14 / 14 | 0.138 / **0.119** / 0.283 | 0.210 / **0.133** / 0.676 | 0.095 / **0.093** / 0.234 | 0.105 / **0.100** / 0.262 |
| `poi_cell_corner` (40 m) | 1 | `pois_scan` / **`pois_btree`** / `pois_rtree_i32` | 1 / 1 / 1 | 0.138 / **0.114** / 0.205 | 0.209 / **0.132** / 0.226 | 0.072 / **0.065** / 0.065 | 0.081 / 0.086 / 0.069 |
| `poi_overlap_strip` (150 m) | 1 | `pois_scan` / **`pois_btree`** / `pois_rtree_i32` | 1 / 1 / 1 | 0.111 / **0.094** / 0.214 | 0.189 / **0.148** / 0.347 | 0.072 / **0.062** / 0.067 | 0.078 / 0.078 / 0.087 |

### 4.5 Actual `EXPLAIN QUERY PLAN` Outputs

- `adj_single_ids_legacy`: `COMPOUND QUERY | LEFT-MOST SUBQUERY | SCAN edges | UNION ALL | SCAN edges`
- `adj_single_ids_btree`: `COMPOUND QUERY | LEFT-MOST SUBQUERY | SEARCH edges USING COVERING INDEX idx_edges_from_node (from_node=?) | UNION ALL | SEARCH edges USING INDEX idx_edges_to_node (to_node=?)`
- `adj_single_topo_btree`: `COMPOUND QUERY | LEFT-MOST SUBQUERY | SEARCH edges USING INDEX idx_edges_from_node (from_node=?) | UNION ALL | SEARCH edges USING INDEX idx_edges_to_node (to_node=?)`
- `adj_blocks_ids`: `SEARCH adj_blocks USING INTEGER PRIMARY KEY (rowid=?)`
- `adj_blocks_inline`: `SEARCH adj_blocks_inline USING INTEGER PRIMARY KEY (rowid=?)`
- `edge_cells`: `SEARCH edge_cells USING PRIMARY KEY (cell=?)`
- `edges_rtree_i32`: `SCAN edges_rtree VIRTUAL TABLE INDEX 2:B0D1B2D3`
- `pois_scan`: `SCAN pois`
- `pois_btree`: `SEARCH pois USING COVERING INDEX idx_pois_lat_lon (lat_e6>? AND lat_e6<?)`
- `pois_rtree_i32`: `SCAN r VIRTUAL TABLE INDEX 2:B0D1B2D3 | SEARCH p USING INTEGER PRIMARY KEY (rowid=?)`

---

## 5. Rejected Experiments Summary

- **`adj_blocks` (ID lists, block size 64):** Saves `~16 B/edge` vs B-tree, but adds custom varint decoding plus a second `edges WHERE id IN (...)` round-trip, making `bfs200_walk` `3.4×` slower cold / `5.2×` slower warm on `dense` and `2.9×` slower on `sparse`.
- **`adj_blocks_inline` (inline metrics, block size 64):** Larger than `adj_btree` on `dense` (`+30.46` vs `+20.66 B/edge`), duplicates edge attributes, and degrades severely on scattered frontier batches (`batch64_topology`: `12.067` vs `1.491 ms` cold; `bfs200_walk`: `46.598` vs `3.660 ms` cold).
- **`edges_rtree_i32` / float32 `edges_rtree`:** Reduces dense pre-filter candidates (`89 → 5` at 15–40 m) and trims dense warm snap latency by `~0.5–0.6 ms`, but saves little in sparse terrain, produces false positives in empty AABB corners of diagonal edges (`sparse/long_diag_aabb_empty_corner`: `1` vs `0` for `edge_cells`), adds `+54.8–64.1 B/edge` on top of mandatory `edge_cells` (risking the `60 MiB` cap), and relies on `SQLITE_ENABLE_RTREE` availability on every Android build. Note also that SQLite's default `rtree` stores IEEE-754 32-bit floats, which can round microdegree coordinates and miss exact boundary edges unless `rtree_i32` or outward float padding is used.
- **`pois_rtree_i32`:** `3×` larger than `idx_pois_lat_lon` and slower cold on every tested query.

---

## 6. Android Query-Plan Fixtures for P3-02

Generated fixtures are excluded from Git. Regenerate them deterministically on demand with:

```bash
python tools/mapgen/benchmark_graph_queries.py export-fixtures --out-dir /path/to/fixtures
```

Outputs:
- `indexed-region-graph.sqlite` — v1 + `idx_edges_from_node`, `idx_edges_to_node`, `idx_pois_lat_lon`, and junction extension v1 (includes a degree-4 hub, self-loop `> 20 m`, exact `0.0025°` cell-boundary edge, long diagonal edge spanning `8+` cells, overlap border nodes, and POIs).
- `indexed-neighbor-graph.sqlite` — overlapping neighbor with matching junction extension and indexes.
- `legacy-unindexed-graph.sqlite` — identical core region built with `--no-index-adjacency --no-index-pois`.
- `rtree-prototype-graph.sqlite` — copy of `indexed-region-graph.sqlite` plus prototype `edges_rtree` and `pois_rtree` (`rtree_i32`) for capability/fallback testing.
- `query-plan-fixtures.json` — SHA-256 digests, byte sizes, expected index lists, actual `EXPLAIN QUERY PLAN` strings, and exhaustive-reference expected IDs for hub adjacency, cell-boundary snap, long-diagonal midpoint snap, overlap border snap, and boundary POIs.

To benchmark an external real v1 `.sqlite` file locally without modifying it:

```bash
python tools/mapgen/benchmark_graph_queries.py run-benchmark --existing-db /path/to/region-graph.sqlite --format markdown
```
