#!/usr/bin/env python3
"""Merges a disjoint overlay MBTiles vector layer with a base MBTiles into a new output MBTiles."""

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


def copy_and_merge_metadata(
    base_conn: sqlite3.Connection,
    overlay_conn: sqlite3.Connection,
    out_conn: sqlite3.Connection,
) -> list[str]:
    overlay_row = overlay_conn.execute("SELECT value FROM metadata WHERE name = 'json'").fetchone()
    overlay_meta = json.loads(overlay_row[0]) if overlay_row is not None else {}
    overlay_layers = overlay_meta.get("vector_layers", [])

    added_ids: list[str] = []
    saw_json = False

    for name, value in base_conn.execute("SELECT name, value FROM metadata"):
        final_value = value
        if name == "json":
            saw_json = True
            base_meta = json.loads(value)
            base_layers = base_meta.get("vector_layers", [])
            existing_ids = {layer.get("id") for layer in base_layers if isinstance(layer, dict)}
            for layer in overlay_layers:
                if isinstance(layer, dict) and layer.get("id") and layer["id"] not in existing_ids:
                    base_layers.append(layer)
                    existing_ids.add(layer["id"])
                    added_ids.append(layer["id"])
            base_meta["vector_layers"] = base_layers
            final_value = json.dumps(base_meta, separators=(",", ":"), ensure_ascii=False)
        out_conn.execute("INSERT INTO metadata (name, value) VALUES (?, ?)", (name, final_value))

    if not saw_json and overlay_row is not None:
        out_conn.execute("INSERT INTO metadata (name, value) VALUES ('json', ?)", (overlay_row[0],))
        for layer in overlay_layers:
            if isinstance(layer, dict) and layer.get("id"):
                added_ids.append(layer["id"])

    return added_ids


def merge_mbtiles(base_path: Path, overlay_path: Path, output_path: Path) -> None:
    if output_path.exists():
        output_path.unlink()
    output_path.parent.mkdir(parents=True, exist_ok=True)

    base_conn = sqlite3.connect(f"{base_path.resolve().as_uri()}?mode=ro", uri=True)
    overlay_conn = sqlite3.connect(f"{overlay_path.resolve().as_uri()}?mode=ro", uri=True)
    out_conn = sqlite3.connect(str(output_path))

    merged_count = 0
    copied_base_count = 0
    inserted_overlay_count = 0

    try:
        out_conn.execute("PRAGMA journal_mode = OFF")
        out_conn.execute("PRAGMA synchronous = OFF")
        out_conn.execute("CREATE TABLE metadata (name TEXT, value TEXT)")
        out_conn.execute(
            "CREATE TABLE tiles (zoom_level INTEGER, tile_column INTEGER, tile_row INTEGER, tile_data BLOB)"
        )

        added_layers = copy_and_merge_metadata(base_conn, overlay_conn, out_conn)

        overlay_tiles: dict[tuple[int, int, int], bytes] = {}
        for z, x, y, blob in overlay_conn.execute(
            "SELECT zoom_level, tile_column, tile_row, tile_data FROM tiles"
        ):
            overlay_tiles[(z, x, y)] = bytes(blob)

        for z, x, y, base_blob in base_conn.execute(
            "SELECT zoom_level, tile_column, tile_row, tile_data FROM tiles"
        ):
            overlay_blob = overlay_tiles.pop((z, x, y), None)
            if overlay_blob is not None:
                combined = ensure_gzipped(gunzip_if_needed(bytes(base_blob)) + gunzip_if_needed(overlay_blob))
                out_conn.execute(
                    "INSERT INTO tiles (zoom_level, tile_column, tile_row, tile_data) VALUES (?, ?, ?, ?)",
                    (z, x, y, combined),
                )
                merged_count += 1
            else:
                out_conn.execute(
                    "INSERT INTO tiles (zoom_level, tile_column, tile_row, tile_data) VALUES (?, ?, ?, ?)",
                    (z, x, y, bytes(base_blob)),
                )
                copied_base_count += 1

        for (z, x, y), overlay_blob in overlay_tiles.items():
            out_conn.execute(
                "INSERT INTO tiles (zoom_level, tile_column, tile_row, tile_data) VALUES (?, ?, ?, ?)",
                (z, x, y, ensure_gzipped(overlay_blob)),
            )
            inserted_overlay_count += 1

        out_conn.execute("CREATE UNIQUE INDEX tile_index ON tiles (zoom_level, tile_column, tile_row)")
        out_conn.commit()
    finally:
        out_conn.close()
        overlay_conn.close()
        base_conn.close()

    print(
        f"Merged overlay layers {added_layers}: merged {merged_count} tiles, "
        f"copied {copied_base_count} base tiles, inserted {inserted_overlay_count} overlay-only tiles "
        f"into {output_path.name}."
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Merge disjoint MVT layer from overlay MBTiles and base MBTiles into a new MBTiles output"
    )
    parser.add_argument("--base", type=Path, required=True)
    parser.add_argument("--overlay", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    merge_mbtiles(args.base, args.overlay, args.output)
