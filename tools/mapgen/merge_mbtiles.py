#!/usr/bin/env python3
"""Merges a disjoint overlay MBTiles vector layer into a base MBTiles database in place."""

from __future__ import annotations

import argparse
import gzip
import json
import sqlite3
from pathlib import Path

GZIP_MAGIC = b"\x1f\x8b"


def gunzip_if_needed(blob: bytes) -> bytes:
    if blob[:2] == GZIP_MAGIC:
        return gzip.decompress(blob)
    return blob


def ensure_gzipped(raw_mvt: bytes) -> bytes:
    if raw_mvt[:2] == GZIP_MAGIC:
        return raw_mvt
    return gzip.compress(raw_mvt, compresslevel=6)


def merge_vector_layers_metadata(base_conn: sqlite3.Connection, overlay_conn: sqlite3.Connection) -> list[str]:
    base_row = base_conn.execute("SELECT value FROM metadata WHERE name = 'json'").fetchone()
    overlay_row = overlay_conn.execute("SELECT value FROM metadata WHERE name = 'json'").fetchone()
    if base_row is None or overlay_row is None:
        return []

    base_meta = json.loads(base_row[0])
    overlay_meta = json.loads(overlay_row[0])

    base_layers = base_meta.get("vector_layers", [])
    existing_ids = {layer.get("id") for layer in base_layers if isinstance(layer, dict)}
    added_ids: list[str] = []

    for layer in overlay_meta.get("vector_layers", []):
        if isinstance(layer, dict) and layer.get("id") and layer["id"] not in existing_ids:
            base_layers.append(layer)
            existing_ids.add(layer["id"])
            added_ids.append(layer["id"])

    base_meta["vector_layers"] = base_layers
    base_conn.execute(
        "UPDATE metadata SET value = ? WHERE name = 'json'",
        (json.dumps(base_meta, separators=(",", ":"), ensure_ascii=False),),
    )
    return added_ids


def merge_mbtiles(base_path: Path, overlay_path: Path) -> None:
    base_conn = sqlite3.connect(str(base_path))
    overlay_conn = sqlite3.connect(str(overlay_path))
    merged_count = 0
    inserted_count = 0

    try:
        added_layers = merge_vector_layers_metadata(base_conn, overlay_conn)

        overlay_cursor = overlay_conn.execute(
            "SELECT zoom_level, tile_column, tile_row, tile_data FROM tiles"
        )
        for z, x, y, overlay_blob in overlay_cursor:
            overlay_raw = gunzip_if_needed(bytes(overlay_blob))
            existing_row = base_conn.execute(
                "SELECT tile_data FROM tiles WHERE zoom_level = ? AND tile_column = ? AND tile_row = ?",
                (z, x, y),
            ).fetchone()

            if existing_row is not None:
                base_raw = gunzip_if_needed(bytes(existing_row[0]))
                combined = ensure_gzipped(base_raw + overlay_raw)
                base_conn.execute(
                    "UPDATE tiles SET tile_data = ? WHERE zoom_level = ? AND tile_column = ? AND tile_row = ?",
                    (combined, z, x, y),
                )
                merged_count += 1
            else:
                base_conn.execute(
                    "INSERT INTO tiles (zoom_level, tile_column, tile_row, tile_data) VALUES (?, ?, ?, ?)",
                    (z, x, y, ensure_gzipped(overlay_raw)),
                )
                inserted_count += 1

        base_conn.commit()
    finally:
        overlay_conn.close()
        base_conn.close()

    print(
        f"Merged overlay layers {added_layers}: updated {merged_count} tiles, "
        f"inserted {inserted_count} tiles into {base_path.name}."
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Merge disjoint MVT layer from overlay MBTiles into base MBTiles")
    parser.add_argument("--base", type=Path, required=True)
    parser.add_argument("--overlay", type=Path, required=True)
    args = parser.parse_args()
    merge_mbtiles(args.base, args.overlay)
