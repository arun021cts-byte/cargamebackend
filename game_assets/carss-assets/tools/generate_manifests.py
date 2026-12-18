#!/usr/bin/env python3
"""Generate manifest/cars.json, manifest/tracks.json, and update manifest_version.json from reports/asset_inventory.json."""

from __future__ import annotations

import argparse
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_ASSETS_ROOT = Path("F:/carss-assets")
DEFAULT_VERSION = "1.0.0"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def find_thumbnail(assets_root: Path, rel_candidates: list[str]) -> str | None:
    for rel in rel_candidates:
        if (assets_root / rel).is_file():
            return rel
    return None


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate UTF-8 JSON manifests from verified asset inventory.")
    parser.add_argument("--assets-root", type=Path, default=DEFAULT_ASSETS_ROOT, help="Target carss-assets root")
    args = parser.parse_args()

    assets_root: Path = args.assets_root
    inv_path = assets_root / "reports" / "asset_inventory.json"
    if not inv_path.exists():
        raise FileNotFoundError(f"Inventory not found at {inv_path}. Run scan_assets.py first.")

    inventory = json.loads(inv_path.read_text(encoding="utf-8"))
    manifest_dir = assets_root / "manifest"
    manifest_dir.mkdir(parents=True, exist_ok=True)

    seen_car_ids: set[str] = set()
    cars_manifest: list[dict[str, Any]] = []
    for c in inventory["cars"]:
        cid = c["id"]
        if cid in seen_car_ids:
            raise ValueError(f"Duplicate car ID detected: {cid}")
        seen_car_ids.add(cid)

        cat = c["category"]
        pkg_rel = f"packages/cars/{cat}/{cid}.zip"
        pkg_path = assets_root / pkg_rel
        pkg_exists = pkg_path.is_file()

        thumb_rel = find_thumbnail(
            assets_root,
            [
                f"thumbnails/cars/{cat}/{cid}.png",
                f"thumbnails/cars/{cat}/{cid}.jpg",
                f"thumbnails/cars/{cat}/{cid}.webp",
            ],
        )

        cars_manifest.append({
            "id": cid,
            "name": c["name"],
            "category": cat,
            "version": DEFAULT_VERSION,
            "playable": bool(c["playable"]),
            "enabled": True,
            "source_folder": c["source_folder"],
            "entry_model": c["scan"]["entry_model"],
            "package": pkg_rel,
            "package_size_bytes": pkg_path.stat().st_size if pkg_exists else None,
            "model_size_bytes": c["scan"]["model_size_bytes"],
            "download_url": "",
            "thumbnail": thumb_rel,
            "sha256": sha256_file(pkg_path) if pkg_exists else None,
        })

    seen_track_ids: set[str] = set()
    tracks_manifest: list[dict[str, Any]] = []
    for t in inventory["tracks"]:
        tid = t["id"]
        if tid in seen_track_ids:
            raise ValueError(f"Duplicate track ID detected: {tid}")
        seen_track_ids.add(tid)

        pkg_rel = f"packages/tracks/playable/{tid}.zip"
        pkg_path = assets_root / pkg_rel
        pkg_exists = pkg_path.is_file()

        thumb_rel = find_thumbnail(
            assets_root,
            [
                f"thumbnails/tracks/playable/{tid}.png",
                f"thumbnails/tracks/playable/{tid}.jpg",
                f"thumbnails/tracks/playable/{tid}.webp",
            ],
        )

        tracks_manifest.append({
            "id": tid,
            "name": t["name"],
            "version": DEFAULT_VERSION,
            "playable": bool(t["playable"]),
            "enabled": True,
            "length_m": t["length_m"],
            "source_folder": t["source_folder"],
            "entry_model": t["scan"]["entry_model"],
            "package": pkg_rel,
            "package_size_bytes": pkg_path.stat().st_size if pkg_exists else None,
            "model_size_bytes": t["scan"]["model_size_bytes"],
            "download_url": "",
            "thumbnail": thumb_rel,
            "sha256": sha256_file(pkg_path) if pkg_exists else None,
        })

    (manifest_dir / "cars.json").write_text(
        json.dumps(cars_manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    (manifest_dir / "tracks.json").write_text(
        json.dumps(tracks_manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    version_path = manifest_dir / "manifest_version.json"
    version_data = json.loads(version_path.read_text(encoding="utf-8")) if version_path.exists() else {}
    version_data.update({
        "schema_version": "1.0.0",
        "manifest_version": DEFAULT_VERSION,
        "repository_name": "cargameassets",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "cars_count": len(cars_manifest),
        "tracks_count": len(tracks_manifest),
        "cars_manifest": "manifest/cars.json",
        "tracks_manifest": "manifest/tracks.json",
        "release_base_url": version_data.get("release_base_url", ""),
    })
    version_path.write_text(json.dumps(version_data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Generated manifests: {len(cars_manifest)} cars, {len(tracks_manifest)} tracks.")


if __name__ == "__main__":
    main()
