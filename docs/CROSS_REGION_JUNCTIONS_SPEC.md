# Versioned Cross-Region Junctions Specification (Extension v1)

**Status:** Generator implemented (`P2-02`), Android reader and independent graph updates complete (`P2-03`, `P2-04`), CI verification and content-addressed graph URLs complete (`P2-05`, `P2-06`). `emit_junctions` is now enabled by default in CI and live-published for the 7 `northeast` sectors on `maps-latest` (run `51942123400`, 2026-12-26, following verified dry run `51935433955`); pass `emit_junctions=false` on `workflow_dispatch` for plain-v1 rollback.  
**Applies to:** `<region>-graph.sqlite` (core schema version `1`) produced by `tools/mapgen/build_trail_graph.py` and consumed by Crinale (`:data` / `:domain`).

---

## 1. Purpose, Scope & Core v1 Preservation

This document specifies an **additive, versioned extension** embedded inside each regional `<region>-graph.sqlite` package so independently built regions can join cross-border trails by **exact 64-bit OpenStreetMap (OSM) node ID** instead of heuristic 15 m proximity matching.

Design guarantees:

- **Single verified artifact per region:** Each region stores its own half of every shared OSM node inside its own `<region>-graph.sqlite`. No pairwise inter-region files are generated or published. The existing catalog `graphSha256` checksum covers both core topology and the junction extension.
- **Core v1 schema preserved:** Existing tables (`meta`, `nodes`, `edges`, `edge_cells`, `pois`), `meta.schema_version = "1"`, and existing `catalog.json` fields (`graphUrl`, `graphSha256`, `graphSizeBytes`, `graphSchemaVersion = 1`) remain unchanged. Older clients continue downloading, verifying, and routing without updates.
- **Reader compatibility constraints verified against Crinale:**
  - `GraphInventoryReader.kt` queries `meta` using a whitelisted `WHERE key IN (...)` clause and enforces `MAX_META_VALUE_LENGTH = 256` bytes. Unknown keys are safely ignored by v1 clients.
  - `OfflineTrailGraphRepository.kt` opens databases with `OPEN_READONLY` (never mutates files on corruption), enforces dense 1-based integer primary keys for `nodes` (`1..node_count`) and `edges` (`1..edge_count`), `MAX_GRAPH_BYTES = 60 MiB`, and `MAX_NODE_COUNT = 1_500_000`.
  - `RegionDownloadWorker.kt` requires `SUPPORTED_GRAPH_SCHEMA_VERSION = 1` and caps graph downloads at `MAX_GRAPH_BYTES = 60 MiB` (`62,914,560` bytes).
- **Zero proximity leaks between indexed networks:** When two compatible regions both carry a valid, complete v1 junction index covering each other, proximity alone **never** creates a cross-region edge.

---

## 2. Additive Metadata (`meta` Table Extensions)

When the extension is emitted (opt-in flag in P2-02), the generator writes the following additional key/value rows into the existing `meta(key, value)` table. All values are UTF-8 strings of at most **256 bytes** (`GraphInventoryReader.MAX_META_VALUE_LENGTH`). On plain v1 builds or rollbacks, **all** of these keys are omitted.

| Key | Format / Allowed Values | Purpose |
| --- | --- | --- |
| `junction_ext_version` | `"1"` (positive base-10 integer) | Version of this additive extension, independent of `meta.schema_version` (`"1"`). |
| `junction_source_snapshot` | ASCII `^[a-z0-9][a-z0-9:._-]{0,127}$` (`<= 128` bytes) | Provenance identifier: `osm:<osm_timestamp>` (lowercased) when the assembled PBF header has a valid `osmosis_replication_timestamp`; otherwise `pbf-sha256:<64-char-hex>` of the assembled input PBF. Generators may accept an explicit override for coordinated CI builds. Differing snapshots across regions do **not** prevent joining during partial builds. |
| `junction_coverage_fingerprint` | 64-char lowercase hex SHA-256 (`^[0-9a-f]{64}$`) | Digest of the canonical UTF-8 coverage payload defined below. Detects stale or tampered `junction_coverage` rows. |
| `junction_overlap_buffer_deg` | `"0.005"` (decimal degrees, `buffer_e6 = 5000`) | Symmetric buffer (~555.98 m latitude / ~386.21 m longitude at 46°N) used to identify overlap neighbors and overlap zones. |
| `junction_completeness` | `"complete"` | Declares whether all neighbors and boundary-straddling vertices were processed. Only `"complete"` qualifies a region for exact-only joining; any other value is treated as `INCOMPLETE_V1`. |
| `junction_count` | Non-negative base-10 integer | Exact row count of `shared_junctions` (`SELECT COUNT(*) FROM shared_junctions`). `"0"` is valid for isolated regions or empty overlaps. |

### 2.1 Canonical `junction_coverage_fingerprint` Payload

The fingerprint is the lowercase hex SHA-256 of the exact UTF-8 byte sequence (Unix `\n` line endings, trailing `\n` included, no extra whitespace):

```text
crinale-junction-coverage-v1\n
self:<region_id>:<min_lon_e6>,<min_lat_e6>,<max_lon_e6>,<max_lat_e6>\n
buffer_e6:<overlap_buffer_e6>\n
neighbor:<neighbor_id_1>:<min_lon_e6>,<min_lat_e6>,<max_lon_e6>,<max_lat_e6>\n
neighbor:<neighbor_id_2>:<min_lon_e6>,<min_lat_e6>,<max_lon_e6>,<max_lat_e6>\n
```

Rules:

- Coordinates are microdegree integers computed with `round(deg * 1_000_000)` from the region's configured `bounds` (`[min_lon, min_lat, max_lon, max_lat]`).
- `buffer_e6` is `round(overlap_buffer_deg * 1_000_000)` (`5000` for `"0.005"`).
- `neighbor:` lines match the exact rows of `junction_coverage`, sorted strictly ascending by UTF-8/ASCII byte order of `neighbor_region_id`, with no duplicates and never listing `self`.
- Isolated regions (no intersecting neighbor in `regions.json`, such as `mount-rainier` or `chamonix-mont-blanc`) emit zero `neighbor:` lines.

---

## 3. Additive Tables, Integrity & Lookup Indexes

### 3.1 `junction_coverage`

Records the exact neighbor regions and microdegree bounds against which this graph's junction index was built.

```sql
CREATE TABLE junction_coverage (
    neighbor_region_id TEXT PRIMARY KEY NOT NULL,
    min_lon_e6 INTEGER NOT NULL,
    min_lat_e6 INTEGER NOT NULL,
    max_lon_e6 INTEGER NOT NULL,
    max_lat_e6 INTEGER NOT NULL,
    CHECK (min_lon_e6 >= -180000000 AND max_lon_e6 <= 180000000 AND min_lon_e6 < max_lon_e6),
    CHECK (min_lat_e6 >= -90000000 AND max_lat_e6 <= 90000000 AND min_lat_e6 < max_lat_e6)
) WITHOUT ROWID;
```

Constraints:

- `neighbor_region_id` must match `^[a-z0-9_-]+$`, be at most 64 UTF-8 bytes, and must differ from `meta.region_id`.
- Rows are inserted sorted ascending by `neighbor_region_id`.

### 3.2 `shared_junctions`

Maps each surviving cross-region candidate graph node to its global 64-bit signed positive OSM node ID and microdegree coordinates.

`shared_junctions` is intentionally a **regular rowid table** (not `WITHOUT ROWID`) so `osm_node_id INTEGER PRIMARY KEY` aliases the 64-bit SQLite rowid directly, avoiding duplicate key storage and avoiding redundant SQLite autoindexes. Do **not** add an inline `UNIQUE` keyword on `node_id` alongside the explicit covering unique index.

```sql
CREATE TABLE shared_junctions (
    osm_node_id INTEGER PRIMARY KEY NOT NULL,
    node_id INTEGER NOT NULL,
    lat_e6 INTEGER NOT NULL,
    lon_e6 INTEGER NOT NULL,
    CHECK (osm_node_id > 0),
    CHECK (node_id > 0),
    CHECK (lat_e6 BETWEEN -90000000 AND 90000000),
    CHECK (lon_e6 BETWEEN -180000000 AND 180000000),
    FOREIGN KEY (node_id) REFERENCES nodes(id)
);

CREATE UNIQUE INDEX idx_shared_junctions_node_id
    ON shared_junctions (node_id);
```

### 3.3 Uniqueness, Referential Integrity & Determinism

- **Strict 1-to-1 bijection:** `osm_node_id` is unique via `PRIMARY KEY`; `node_id` is unique via `idx_shared_junctions_node_id`. Each local node maps to at most one OSM node ID and vice versa.
- **64-bit OSM node IDs:** SQLite `INTEGER` stores signed 64-bit integers (`1 .. 9223372036854775807`), handling current OSM node IDs exceeding `2^32`.
- **Intra-graph coordinate equality:** Every row must satisfy `shared_junctions.lat_e6 = nodes.lat_e6` and `shared_junctions.lon_e6 = nodes.lon_e6` for its referenced `node_id`.
- **Build-time checks (P2-02):** Enable `PRAGMA foreign_keys = ON` during insertion; insert `shared_junctions` rows sorted ascending by `osm_node_id` and `junction_coverage` rows sorted ascending by `neighbor_region_id`; run `PRAGMA foreign_key_check` (must return zero rows) and `PRAGMA integrity_check` (must return `"ok"`) before `VACUUM`.
- **Deterministic metadata:** `meta.generated_at` defaults to `meta.osm_timestamp` (overridable via `--generated-at`) and CI omits per-run `ci-run:<run_id>` snapshot overrides so rebuilding unchanged OSM inputs yields byte-identical SQLite packages and SHA-256 digests.

### 3.4 Lookup Indexes & Verified Query Plans

Both lookup directions use parameterized `IN (...)` batches capped at `QUERY_BATCH_SIZE = 500` (matching `GraphInventoryReader.QUERY_BATCH_SIZE`).

| Direction | Query | Expected SQLite Plan |
| --- | --- | --- |
| `node_id -> osm_node_id` | `SELECT osm_node_id FROM shared_junctions WHERE node_id IN (?, ...)` | `SEARCH shared_junctions USING COVERING INDEX idx_shared_junctions_node_id (node_id=?)` |
| `osm_node_id -> (node_id, lat_e6, lon_e6)` | `SELECT node_id, lat_e6, lon_e6 FROM shared_junctions WHERE osm_node_id IN (?, ...)` | `SEARCH shared_junctions USING INTEGER PRIMARY KEY (rowid=?)` |

Elevations (`nodes.ele`) are fetched on demand from `nodes` via primary key lookup only for matched `node_id`s.

---

## 4. Maximum Sizes & Reader Safety Limits

| Limit | Value | Alignment |
| --- | --- | --- |
| `MAX_GRAPH_BYTES` | `62,914,560` bytes (`60 MiB`) | Matches `build_trail_graph.py`, `OfflineTrailGraphRepository.kt`, and `RegionDownloadWorker.kt`. |
| `MAX_JUNCTION_ROWS` | `500,000` rows (and `<= node_count`) | Prevents oversized tables or memory pressure; `node_count <= 1,500,000`. |
| `MAX_JUNCTION_NEIGHBORS` | `64` rows | Bounds `junction_coverage` reads and fingerprint verification. |
| `MAX_META_VALUE_LENGTH` | `256` UTF-8 bytes | Matches `GraphInventoryReader.MAX_META_VALUE_LENGTH`. |
| `MAX_SOURCE_SNAPSHOT_LENGTH` | `128` ASCII bytes | Fits comfortably inside `meta` value limit. |
| `MAX_REGION_ID_LENGTH` | `64` ASCII bytes | Matches `^[a-z0-9_-]+$` safe identifier rules. |
| `QUERY_BATCH_SIZE` | `500` parameters | Matches `GraphInventoryReader.QUERY_BATCH_SIZE`. |

Any generated artifact exceeding `MAX_GRAPH_BYTES` or any table cap must fail the build before publication.

---

## 5. Overlap Derivation & Boundary-Crossing Promotion (Generator Contract)

1. **Complete configuration required:** Always derive overlap neighbors from the **complete** `regions.json` configuration, even during a single-region build.
2. **Symmetric neighbor predicate:** All overlap and boundary comparisons use exact integer microdegree (`e6`) arithmetic (`round(deg * 1_000_000)`). Region `Q != R` is an overlap neighbor of `R` if and only if `expand(B_R, OVERLAP_BUFFER_DEG)` intersects `B_Q` (closed intervals, `OVERLAP_BUFFER_DEG = 0.005`), where `expand([min_lon, min_lat, max_lon, max_lat], b) = [min_lon - b, min_lat - b, max_lon + b, max_lat + b]`.
3. **Symmetric overlap zone:** For each neighbor `Q`, define:
   ```text
   Z(R, Q) = expand(B_R, OVERLAP_BUFFER_DEG) ∩ expand(B_Q, OVERLAP_BUFFER_DEG)
   ```
   Because `Z(R, Q) == Z(Q, R)`, both sides evaluate the exact same geographic box independently.
4. **Boundary-crossing vertex promotion:** Before `simplify_polyline`, for every walkable way `W = [n_0, ..., n_k]` in `R`, promote both endpoints of any consecutive vertex pair `(n_{i-1}, n_i)` that straddles a closed neighbor boundary `B_Q` (`Q ∈ neighbors(R)`), or that straddles the closed self boundary `B_R` while the segment bounding box intersects `expand(B_Q, OVERLAP_BUFFER_DEG)` for at least one neighbor `Q`. Scoping self-boundary promotion preserves symmetry while leaving unrelated outer edges and isolated regions untouched. Because `simplify_polyline` preserves segment endpoints, promoted vertices survive simplification with their exact OSM coordinates.
5. **Identity retention through pruning and remapping:** Carry each node's 64-bit `osm_node_id` through `split_ways`, `simplify_polyline`, `prune_far_roads`, `MIN_COMPONENT_LENGTH_M` filtering, and dense 1-based `node_id` remapping.
6. **Emission rule:** Emit a row in `shared_junctions` for every surviving graph node `v` in `nodes` that either:
   - lies inside the closed box `Z(R, Q)` for at least one neighbor `Q ∈ neighbors(R)`, **or**
   - was promoted as a boundary-straddling endpoint for at least one box in `{B_R} ∪ {B_Q : Q ∈ neighbors(R)}`.
7. **Core graph invariance:** Unrelated interior trails, lengths, elevations, grades, `ref` labels, names, and POIs must remain unchanged.

---

## 6. Join Eligibility, Validation & Deduplication (Reader Contract)

### 6.1 Per-Region Extension Classification

On inventory load (or before first cross-region query for a generation), classify each installed graph strictly read-only:

| Classification | Condition |
| --- | --- |
| `ABSENT` | Neither `junction_ext_version` in `meta` nor `shared_junctions` / `junction_coverage` tables exist. Plain legacy v1 graph. |
| `VALID_V1` | `junction_ext_version == "1"`, `junction_completeness == "complete"`, valid `junction_source_snapshot`, valid `junction_overlap_buffer_deg`, `junction_coverage` and `shared_junctions` tables and `idx_shared_junctions_node_id` exist with required columns, row counts within caps, `junction_count == COUNT(*)`, recomputed `junction_coverage_fingerprint` matches `meta`, and all rows pass range, uniqueness, FK, and coordinate-equality checks. |
| `INCOMPLETE_V1` | Structurally valid v1 extension, but `junction_completeness != "complete"`. |
| `UNSUPPORTED_FUTURE` | `junction_ext_version` is a valid positive integer `> 1` and core v1 tables remain valid. Reader ignores extension tables and falls back to legacy v1 routing. |
| `INVALID` | Malformed/non-positive `junction_ext_version`; extension tables present without `junction_ext_version`; missing required table/column/index; fingerprint mismatch; `junction_count` mismatch; row/neighbor cap exceeded; invalid `region_id` or self-reference; out-of-range `osm_node_id` / `node_id` / coordinates; duplicate keys; orphan `node_id`; or `shared_junctions.(lat_e6, lon_e6) != nodes.(lat_e6, lon_e6)`. |

### 6.2 Pairwise Lookup Strategy Selection

For any distinct pair of regions `(A, B)`:

1. **`INVALID_EXTENSION`** — If either `A` or `B` is `INVALID`:
   - Reject the corrupted extension and report the affected region coverage explicitly.
   - **Never** trust corrupted junction mappings and **never** silently reconnect via proximity fallback.
2. **`MUTUALLY_INDEXED`** — If both `A` and `B` are `VALID_V1`, `A.junction_coverage` lists `B` with `e6` bounds matching `B.meta.bbox`, and `B.junction_coverage` lists `A` with `e6` bounds matching `A.meta.bbox`:
   - Use **exact `osm_node_id` lookup only**.
   - An exact lookup miss means **no crossing** at that node. **Proximity alone MUST NEVER create a junction between two mutually indexed networks.**
   - Differing `junction_source_snapshot` values are permitted so single-region partial builds remain joinable.
3. **`LEGACY_FALLBACK`** — If neither side is `INVALID`, and either side is `ABSENT`, `INCOMPLETE_V1`, `UNSUPPORTED_FUTURE`, **or** the two `VALID_V1` regions have a **coverage mismatch** (one side omits the other in `junction_coverage` or records stale bounds after a `regions.json` change):
   - Use the P1-05 on-demand 15 m proximity lookup.

### 6.3 Coordinate Agreement & Rejection Thresholds

- **Runtime reader threshold (cross-snapshot / partial builds):** `MAX_JOIN_COORDINATE_DELTA_M = 5.0` m (geodesic Haversine distance between `A.(lat_e6, lon_e6)` and `B.(lat_e6, lon_e6)` for the same `osm_node_id`).
  - `distance <= 5.0 m`: emit canonical undirected `TrailEdgeRef.Bridge.between(nodeA, nodeB)` with `lengthMeters = distance`, elevation gain/loss from `nodes.ele`, `grade = UNKNOWN`, `surface = PATH`, `ref = ""`, `name = ""`.
  - `distance > 5.0 m`: **reject** that individual junction (do **not** fall back to proximity for that node).
- **CI same-snapshot gate (P2-05):** When both regions share the exact same `junction_source_snapshot`, matching `osm_node_id`s must agree within `<= 0.5 m` (expected `0.0 m`).

### 6.4 Multi-Region Overlaps, Deduplication & Cycle Avoidance

- `TrailEdgeRef.Bridge.between(first, second)` canonically orders endpoints by `(regionId, generation, localId)`, deduplicating `(A, B)` and `(B, A)` and prohibiting self-loops.
- In 3+ region overlaps sharing one OSM node, each region stores exactly one `shared_junctions` row for that `osm_node_id`. Pairs resolve independently via `MUTUALLY_INDEXED` or `LEGACY_FALLBACK`.
- Router expansion and suggestion walking must avoid zero-distance bridge cycles (`A -> B -> A`) and deduplicate equivalent outgoing branches.
- Bridge cache keys include `(sourceNodeRef, neighborRegionId, neighborGeneration)` so hits and misses invalidate automatically whenever either region's generation changes.

---

## 7. Compatibility Table & Rollback

### 7.1 Client × Package Compatibility Matrix

| Installed Pair `(A, B)` | Old Client (P1-08, v1 only) | New Client (P2-03+) |
| --- | --- | --- |
| Legacy + Legacy | P1-05 lazy 15 m proximity | `LEGACY_FALLBACK` (P1-05 lazy 15 m proximity) |
| Indexed v1 + Indexed v1 (same snapshot, matching coverage) | Opens core v1; ignores ext; P1-05 proximity | `MUTUALLY_INDEXED` (exact `osm_node_id`, `<= 5.0 m` runtime / `<= 0.5 m` CI) |
| Indexed v1 + Indexed v1 (different snapshots / partial build, matching coverage) | Opens core v1; ignores ext; P1-05 proximity | `MUTUALLY_INDEXED` (exact `osm_node_id`, `<= 5.0 m` drift guard) |
| Indexed v1 + Legacy (mixed rollout) | Opens core v1; ignores ext; P1-05 proximity | `LEGACY_FALLBACK` (P1-05 lazy 15 m proximity) |
| Indexed v1 + Indexed v1 (coverage mismatch / stale `regions.json` bounds) | Opens core v1; ignores ext; P1-05 proximity | `LEGACY_FALLBACK` (P1-05 lazy 15 m proximity) |
| Indexed v1 + Incomplete (`junction_completeness != "complete"`) | Opens core v1; ignores ext; P1-05 proximity | `LEGACY_FALLBACK` (P1-05 lazy 15 m proximity) |
| Indexed v1 + Future (`junction_ext_version > 1`) | Opens core v1; ignores ext; P1-05 proximity | `LEGACY_FALLBACK` (ignores unknown ext; uses core v1) |
| Any pair containing Corrupt / `INVALID` ext | Opens core v1 if SQLite intact | `INVALID_EXTENSION` (rejects corrupt ext, reports affected coverage, no proximity bypass) |

### 7.2 Explicit Rollback to Plain Schema v1

Rollback requires **zero app update** and **zero base-map or terrain re-download**:

1. **Generator rollback:** Disable/omit the opt-in junction emission flag (introduced in P2-02) in `build_trail_graph.py` / `.github/workflows/build-maps.yml`. Outputs revert to plain schema v1 with all `junction_*` meta keys and tables omitted.
2. **Catalog & release asset rollback:** Restore the previous `catalog.json` snapshot pointing to preserved plain-v1 `<region>-graph.sqlite` assets. Because `graphSchemaVersion` remains `"1"`, both old and new clients accept the rolled-back catalog immediately.
3. **Client runtime behavior:** When a rolled-back plain-v1 package replaces an indexed package, the content-derived generation SHA-256 changes, invalidating cached topology, bridge hits, and bridge misses. Pairs involving the rolled-back region classify as `ABSENT` and transparently use `LEGACY_FALLBACK` (P1-05).

### 7.3 Content-Addressed Publishing, Retention & Dry-Run Verification (P2-05)

- **Content-addressed graph URLs:** `tools/mapgen/generate_catalog.py` publishes each graph package under `<region>-graph-<sha256>.sqlite` with matching `graphSha256`, `graphSizeBytes`, and `graphSchemaVersion = 1` (the client continues storing each installed graph locally under `<region>-graph.sqlite`).
- **Two-phase pre-switch verification:** `tools/mapgen/graph_release.py` uploads all staged assets before modifying `catalog.json`, verifies every uploaded asset's status, size, and SHA-256, checks the remote catalog snapshot against concurrent drift, backs up `catalog-previous.json`, and restores `catalog-previous.json` automatically if the switch or readback verification fails.
- **Partial rebuild verification:** For partial builds, adjacent overlapping neighbors derived from the full `regions.json` are fetched and verified against `existing-catalog.json` checksums. Pairs are checked for mutual coverage compatibility, coordinate deltas (`<= 0.5 m` same snapshot / `<= 5.0 m` cross snapshot), shared-junction counts, bidirectional reachability, and rejected proximity false matches, while untouched catalog entries remain identical.
- **Rollback-safe asset retention:** Full-build cleanup (`compute_obsolete_assets`) retains `catalog.json`, `catalog-previous.json`, all assets referenced by the new catalog, and the previous catalog's `graphUrl` and `terrainUrl` assets so rolling back to the previous catalog always resolves its graph URLs.
- **Dry-run staging:** Running `.github/workflows/build-maps.yml` with `dry_run=true` (or `graph_release.py dry-run`) stages `candidate-manifest.json`, `verification-report.json`, and `dry-run-summary.json`, simulates failure between asset upload and catalog switch, and verifies rollback without modifying `maps-latest`.

---

## 8. Contract Source Fixtures & Expected Results

All fixtures below use:

- **64-bit OSM node IDs** (`>= 12000000001`, exceeding `2^32`).
- **Component lengths `>= 450 m`** so no test component is dropped by `MIN_COMPONENT_LENGTH_M = 200.0`.
- **Constant elevation function** (e.g., `0.0 m`) unless testing elevation delta.
- `OVERLAP_BUFFER_DEG = 0.005`.
- Closed bounding boxes `[min_lon, min_lat, max_lon, max_lat]`.

### 8.1 Fixture 1 — `shared_junction`

**Scenario:** A 3-way trail junction (`12000000003`) sits inside the overlap between `region-a` and `region-b`, with a north spur (`W102`) branching off it.

- `region-a` bounds: `[13.0000, 46.0000, 13.0120, 46.0200]`
- `region-b` bounds: `[13.0080, 46.0000, 13.0200, 46.0200]`
- Overlap zone `Z(A, B)`: `[13.0030, 45.9950, 13.0170, 46.0250]`
- Source XML (identical input for both regions):

```xml
<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="crinale-fixture">
  <node id="12000000001" lat="46.010000" lon="13.002000"/>
  <node id="12000000002" lat="46.010000" lon="13.007000"/>
  <node id="12000000003" lat="46.010000" lon="13.010000"/>
  <node id="12000000004" lat="46.010000" lon="13.013000"/>
  <node id="12000000005" lat="46.010000" lon="13.018000"/>
  <node id="12000000006" lat="46.013000" lon="13.010000"/>
  <way id="101">
    <nd ref="12000000001"/><nd ref="12000000002"/><nd ref="12000000003"/><nd ref="12000000004"/><nd ref="12000000005"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/><tag k="ref" v="101"/>
  </way>
  <way id="102">
    <nd ref="12000000003"/><nd ref="12000000006"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="mountain_hiking"/><tag k="ref" v="102"/>
  </way>
</osm>
```

**Expected results:**

- `region-a.junction_coverage`: `region-b` (`13008000,46000000,13020000,46020000`).
- `region-b.junction_coverage`: `region-a` (`13000000,46000000,13012000,46020000`).
- Promoted boundary-straddling nodes (both sides): `{12000000002, 12000000003, 12000000004}`.
- `region-a.shared_junctions`: `{12000000002, 12000000003, 12000000004, 12000000006}` (`12000000001` and `12000000005` are outside `Z(A, B)` and not promoted).
- `region-b.shared_junctions`: `{12000000002, 12000000003, 12000000004, 12000000006}`.
- Shared join keys (all `0.00 m` delta): `{12000000002, 12000000003, 12000000004, 12000000006}`.
- Bidirectional routing: `A:12000000001 ↔ B:12000000005` is `Found` (`1235.66 m`); `A:12000000001 ↔ B:12000000006` is `Found` via `12000000003` (`951.41 m`).
- Legacy v1 vs Indexed v1: Identical reachability and optimal cost; Indexed v1 eliminates proximity lookup and preserves exact 64-bit identity.

### 8.2 Fixture 2 — `different_clipping`

**Scenario:** `region-a` and `region-b` receive **asymmetric clipped extracts** of the same way `W201`: `region-a` stops at `12000000104` and `region-b` starts at `12000000103`. No interior junction exists.

- `region-a` bounds: `[13.0000, 46.0000, 13.0160, 46.0200]`
- `region-b` bounds: `[13.0080, 46.0000, 13.0240, 46.0200]`
- Overlap zone `Z(A, B)`: `[13.0030, 45.9950, 13.0210, 46.0250]`

`region-a` source XML:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="crinale-fixture">
  <node id="12000000101" lat="46.010000" lon="13.002000"/>
  <node id="12000000102" lat="46.010000" lon="13.006500"/>
  <node id="12000000103" lat="46.010000" lon="13.010000"/>
  <node id="12000000104" lat="46.010000" lon="13.014000"/>
  <way id="201">
    <nd ref="12000000101"/><nd ref="12000000102"/><nd ref="12000000103"/><nd ref="12000000104"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/><tag k="ref" v="201"/>
  </way>
</osm>
```

`region-b` source XML:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="crinale-fixture">
  <node id="12000000103" lat="46.010000" lon="13.010000"/>
  <node id="12000000104" lat="46.010000" lon="13.014000"/>
  <node id="12000000105" lat="46.010000" lon="13.017500"/>
  <node id="12000000106" lat="46.010000" lon="13.022000"/>
  <way id="201">
    <nd ref="12000000103"/><nd ref="12000000104"/><nd ref="12000000105"/><nd ref="12000000106"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/><tag k="ref" v="201"/>
  </way>
</osm>
```

**Expected results:**

- Without boundary-straddling promotion, `12000000103` would be simplified away inside `region-a` and `12000000104` would be simplified away inside `region-b`, leaving zero shared graph nodes.
- With promotion:
  - `region-a` promotes `{12000000102, 12000000103}` (crossing `B_B.min_lon = 13.0080`); `12000000104` is an endpoint.
  - `region-b` promotes `{12000000104, 12000000105}` (crossing `B_A.max_lon = 13.0160`); `12000000103` is an endpoint.
- `region-a.shared_junctions`: `{12000000102, 12000000103, 12000000104}`.
- `region-b.shared_junctions`: `{12000000103, 12000000104, 12000000105}`.
- Shared join keys (all `0.00 m` delta): `{12000000103, 12000000104}`.
- Bidirectional routing: `A:12000000101 ↔ B:12000000106` is `Found` (`1544.57 m`); component lengths are `926.74 m` (A) and `926.74 m` (B), both well above `200 m`.

### 8.3 Fixture 3 — `overpass`

**Scenario:** Grade-separated trail `W301` (`layer=1`, `bridge=yes`) crosses from `region-a` to `region-b` directly over underpass trail `W302` (`layer=0`) and its junction `12000000212` (created by `W303`) inside `region-b`. `12000000203` (overpass) and `12000000212` (underpass) share the exact same horizontal coordinate (`0.00 m` apart), and `12000000202` is `6.18 m` west of `12000000212` — both well inside legacy v1's 15 m tolerance.

- `region-a` bounds: `[13.0000, 46.0000, 13.0100, 46.0200]`
- `region-b` bounds: `[13.0100, 46.0000, 13.0200, 46.0200]`
- Overlap zone `Z(A, B)`: `[13.0050, 45.9950, 13.0150, 46.0250]`

`region-a` source XML:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="crinale-fixture">
  <node id="12000000201" lat="46.010000" lon="13.004000"/>
  <node id="12000000202" lat="46.010000" lon="13.009960"/>
  <node id="12000000203" lat="46.010000" lon="13.010040"/>
  <way id="301">
    <nd ref="12000000201"/><nd ref="12000000202"/><nd ref="12000000203"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/><tag k="layer" v="1"/><tag k="bridge" v="yes"/><tag k="ref" v="301"/>
  </way>
</osm>
```

`region-b` source XML:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="crinale-fixture">
  <node id="12000000202" lat="46.010000" lon="13.009960"/>
  <node id="12000000203" lat="46.010000" lon="13.010040"/>
  <node id="12000000204" lat="46.010000" lon="13.016000"/>
  <node id="12000000211" lat="46.007000" lon="13.010040"/>
  <node id="12000000212" lat="46.010000" lon="13.010040"/>
  <node id="12000000213" lat="46.013000" lon="13.010040"/>
  <node id="12000000214" lat="46.010000" lon="13.014000"/>
  <way id="301">
    <nd ref="12000000202"/><nd ref="12000000203"/><nd ref="12000000204"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/><tag k="layer" v="1"/><tag k="bridge" v="yes"/><tag k="ref" v="301"/>
  </way>
  <way id="302">
    <nd ref="12000000211"/><nd ref="12000000212"/><nd ref="12000000213"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/><tag k="layer" v="0"/><tag k="ref" v="302"/>
  </way>
  <way id="303">
    <nd ref="12000000212"/><nd ref="12000000214"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/><tag k="layer" v="0"/><tag k="ref" v="303"/>
  </way>
</osm>
```

**Expected results:**

- `region-a.shared_junctions`: `{12000000202, 12000000203}`.
- `region-b.shared_junctions`: `{12000000202, 12000000203, 12000000211, 12000000212, 12000000213, 12000000214}`.
- Shared join keys (exact OSM match, `0.00 m` delta): `{12000000202, 12000000203}`.
- Component lengths: `W301` in A = `466.46 m`, `W301` in B = `466.46 m`, `W302` = `667.17 m`, `W303` = `305.83 m`.
- **Indexed v1:** `A:12000000201 ↔ B:12000000204` is `Found` (`926.74 m`). `A:12000000201 ↔ B:12000000211` / `B:12000000213` / `B:12000000214` is **`NotFound`**.
- **Legacy v1 (contrast):** Falsely bridges `A:12000000203 ↔ B:12000000212` (`0.00 m`) and `A:12000000202 ↔ B:12000000212` (`6.18 m`), creating an illegal grade-separated shortcut onto `W302`/`W303`.

### 8.4 Fixture 4 — `close_parallel_trails`

**Scenario:** Two continuous parallel trails — `W401` (`T`, `lat=46.010000`) and `W405` (`E`, `lat=46.009920`) — cross from `region-a` to `region-b` only **8.90 m** apart (`< 15 m`). A third trail `W402` (`EE`, `lat=46.010080`) exists strictly in `region-b`, starting at `12000000311` (**8.90 m** north of `W401`'s `12000000303`).

- `region-a` bounds: `[13.0000, 46.0000, 13.0100, 46.0200]`
- `region-b` bounds: `[13.0100, 46.0000, 13.0200, 46.0200]`
- Overlap zone `Z(A, B)`: `[13.0050, 45.9950, 13.0150, 46.0250]`

`region-a` source XML:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="crinale-fixture">
  <node id="12000000301" lat="46.010000" lon="13.004000"/>
  <node id="12000000302" lat="46.010000" lon="13.009950"/>
  <node id="12000000303" lat="46.010000" lon="13.010050"/>
  <node id="12000000321" lat="46.009920" lon="13.004000"/>
  <node id="12000000322" lat="46.009920" lon="13.009950"/>
  <node id="12000000323" lat="46.009920" lon="13.010050"/>
  <way id="401">
    <nd ref="12000000301"/><nd ref="12000000302"/><nd ref="12000000303"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/><tag k="ref" v="401"/>
  </way>
  <way id="405">
    <nd ref="12000000321"/><nd ref="12000000322"/><nd ref="12000000323"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="mountain_hiking"/><tag k="ref" v="405"/>
  </way>
</osm>
```

`region-b` source XML:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="crinale-fixture">
  <node id="12000000302" lat="46.010000" lon="13.009950"/>
  <node id="12000000303" lat="46.010000" lon="13.010050"/>
  <node id="12000000304" lat="46.010000" lon="13.016000"/>
  <node id="12000000311" lat="46.010080" lon="13.010050"/>
  <node id="12000000312" lat="46.010080" lon="13.016000"/>
  <node id="12000000322" lat="46.009920" lon="13.009950"/>
  <node id="12000000323" lat="46.009920" lon="13.010050"/>
  <node id="12000000324" lat="46.009920" lon="13.016000"/>
  <way id="401">
    <nd ref="12000000302"/><nd ref="12000000303"/><nd ref="12000000304"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/><tag k="ref" v="401"/>
  </way>
  <way id="402">
    <nd ref="12000000311"/><nd ref="12000000312"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="demanding_mountain_hiking"/><tag k="ref" v="402"/>
  </way>
  <way id="405">
    <nd ref="12000000322"/><nd ref="12000000323"/><nd ref="12000000324"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="mountain_hiking"/><tag k="ref" v="405"/>
  </way>
</osm>
```

**Expected results:**

- `region-a.shared_junctions`: `{12000000302, 12000000303, 12000000322, 12000000323}`.
- `region-b.shared_junctions`: `{12000000302, 12000000303, 12000000311, 12000000322, 12000000323}`.
- Shared join keys (exact OSM match, `0.00 m` delta): `{12000000302, 12000000303, 12000000322, 12000000323}`.
- Component lengths: `W401` A/B = `467.23 m` each, `W405` A/B = `467.23 m` each, `W402` = `459.51 m`.
- **Indexed v1:**
  - `A:12000000301 ↔ B:12000000304` (`W401`): `Found` (`926.74 m`).
  - `A:12000000321 ↔ B:12000000324` (`W405`): `Found` (`926.74 m`).
  - `W401 ↔ W402`, `W401 ↔ W405`, and `W405 ↔ W402`: all strictly **`NotFound`**.
- **Legacy v1 (contrast):** Falsely bridges `A:303 ↔ B:311` (`8.90 m`), `A:303 ↔ B:323` (`8.90 m`), and `A:302 ↔ B:322` (`8.90 m`), jumping across distinct trails.

### 8.5 Fixture 5 — `asymmetric_way_split`

**Scenario:** Abutting regions share a border at `lon=13.0100`. Side trail `W502` splits `W501` at `12000000402` **only in `region-a`**, and side trail `W503` splits `W501` at `12000000405` **only in `region-b`**. The two extracts clip `W501` asymmetrically (`region-a`: `401..404`; `region-b`: `403..406`), with `403` and `404` `15.45 m` apart (just outside the legacy 15 m tolerance).

- `region-a` bounds: `[13.0000, 46.0000, 13.0100, 46.0200]`
- `region-b` bounds: `[13.0100, 46.0000, 13.0200, 46.0200]`
- Overlap zone `Z(A, B)`: `[13.0050, 45.9950, 13.0150, 46.0250]`

`region-a` source XML:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="crinale-fixture">
  <node id="12000000401" lat="46.010000" lon="13.003000"/>
  <node id="12000000402" lat="46.010000" lon="13.006500"/>
  <node id="12000000403" lat="46.010000" lon="13.009900"/>
  <node id="12000000404" lat="46.010000" lon="13.010100"/>
  <node id="12000000407" lat="46.013000" lon="13.006500"/>
  <way id="501">
    <nd ref="12000000401"/><nd ref="12000000402"/><nd ref="12000000403"/><nd ref="12000000404"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/><tag k="ref" v="501"/>
  </way>
  <way id="502">
    <nd ref="12000000402"/><nd ref="12000000407"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/><tag k="ref" v="502"/>
  </way>
</osm>
```

`region-b` source XML:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="crinale-fixture">
  <node id="12000000403" lat="46.010000" lon="13.009900"/>
  <node id="12000000404" lat="46.010000" lon="13.010100"/>
  <node id="12000000405" lat="46.010000" lon="13.013500"/>
  <node id="12000000406" lat="46.010000" lon="13.017000"/>
  <node id="12000000408" lat="46.007000" lon="13.013500"/>
  <way id="501">
    <nd ref="12000000403"/><nd ref="12000000404"/><nd ref="12000000405"/><nd ref="12000000406"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/><tag k="ref" v="501"/>
  </way>
  <way id="503">
    <nd ref="12000000405"/><nd ref="12000000408"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/><tag k="ref" v="503"/>
  </way>
</osm>
```

**Expected results:**

- Both sides promote the boundary-straddling pair `{12000000403, 12000000404}` across `lon=13.0100`.
- `region-a.shared_junctions`: `{12000000402, 12000000403, 12000000404, 12000000407}` (`401` is outside `Z(A, B)` and not promoted).
- `region-b.shared_junctions`: `{12000000403, 12000000404, 12000000405, 12000000408}` (`406` is outside `Z(A, B)` and not promoted).
- Shared join keys (exact OSM match, `0.00 m` delta): `{12000000403, 12000000404}`.
- Unmatched `12000000402` and `12000000405` never trigger proximity joins.
- Bidirectional routing: `A:12000000407 ↔ B:12000000408` is `Found` (`1207.77 m`: `333.59 + 540.60 + 333.59 m`).
- Legacy v1 (contrast): Because `403` and `404` are `15.45 m` apart and naive splitting drops `403` in A and `404` in B, legacy v1 fails to connect `A:12000000407 ↔ B:12000000408`.

---

## 9. Validation & Reader Edge-Case Checklist (P2-02 / P2-03)

- **Same-snapshot vs partial-build drift:** Matching `osm_node_id` with `distance = 2.0 m` joins across differing `junction_source_snapshot`s; `distance = 6.0 m` (`> 5.0 m`) rejects that node without proximity fallback; same-snapshot CI builds enforce `<= 0.5 m`.
- **Three-region one-to-many overlap:** Three regions sharing one `osm_node_id` store one row each in `shared_junctions`, resolve per pair without duplicate bridges or self-loops, and avoid `A -> B -> A` zero-distance cycles.
- **Isolated region:** Zero rows in `junction_coverage`, zero rows in `shared_junctions`, `junction_count = "0"`, valid `junction_coverage_fingerprint` containing only header + `self:` + `buffer_e6:`.
- **Corrupt / rejected extensions:** Altered `junction_coverage_fingerprint`, orphan `node_id`, `shared_junctions` coordinate differing from `nodes`, `junction_count` mismatch, duplicate/negative `osm_node_id`, or extension tables without `junction_ext_version` must classify as `INVALID` and report affected coverage without proximity bypass.
- **Unsupported future version:** `junction_ext_version = "2"` with valid core v1 tables classifies as `UNSUPPORTED_FUTURE` and falls back to `LEGACY_FALLBACK`.
- **Independent rebuilds:** Rebuilding either side of any fixture independently with the full `regions.json` emits the exact same logical join keys.
