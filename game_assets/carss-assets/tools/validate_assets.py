#!/usr/bin/env python3
"""Validate manifest/cars.json and manifest/tracks.json against source assets and package integrity."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

DEFAULT_SOURCE_ROOT = Path("F:/carss")
DEFAULT_ASSETS_ROOT = Path("F:/carss-assets")

REQUIRED_CAR_FIELDS = {
    "id", "name", "category", "version", "playable", "enabled",
    "source_folder", "entry_model", "package", "package_size_bytes",
    "model_size_bytes", "download_url", "thumbnail", "sha256",
}
REQUIRED_TRACK_FIELDS = {
    "id", "name", "version", "playable", "enabled", "length_m",
    "source_folder", "entry_model", "package", "package_size_bytes",
    "model_size_bytes", "download_url", "thumbnail", "sha256",
}
SHA256_RE = re.compile(r"^[a-f0-9]{64}$")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def validate_entries(
    entries: list[dict[str, Any]],
    required_fields: set[str],
    kind: str,
    source_root: Path,
    assets_root: Path,
) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    seen_ids: set[str] = set()

    for idx, entry in enumerate(entries):
        eid = entry.get("id", f"<missing_id_{idx}>")
        missing_fields = required_fields - set(entry.keys())
        if missing_fields:
            errors.append(f"[{kind}:{eid}] Missing required fields: {sorted(missing_fields)}")
            continue

        if eid in seen_ids:
            errors.append(f"[{kind}:{eid}] Duplicate ID")
        seen_ids.add(eid)

        src_folder = source_root / entry["source_folder"]
        if not src_folder.is_dir():
            errors.append(f"[{kind}:{eid}] Source folder does not exist: {src_folder}")
        else:
            model_rel = entry["entry_model"]
            if not model_rel:
                errors.append(f"[{kind}:{eid}] entry_model is null/empty")
            else:
                model_path = src_folder / model_rel
                if not model_path.is_file():
                    errors.append(f"[{kind}:{eid}] entry_model missing on disk: {model_path}")
                elif entry["model_size_bytes"] != model_path.stat().st_size:
                    errors.append(
                        f"[{kind}:{eid}] model_size_bytes mismatch: manifest={entry['model_size_bytes']} actual={model_path.stat().st_size}"
                    )

        pkg_path = assets_root / entry["package"]
        if pkg_path.is_file():
            actual_size = pkg_path.stat().st_size
            actual_sha = sha256_file(pkg_path)
            if entry["package_size_bytes"] != actual_size:
                errors.append(f"[{kind}:{eid}] package_size_bytes mismatch: manifest={entry['package_size_bytes']} actual={actual_size}")
            if entry["sha256"] != actual_sha:
                errors.append(f"[{kind}:{eid}] sha256 mismatch for existing package {entry['package']}")
        else:
            if entry["package_size_bytes"] is not None or entry["sha256"] is not None:
                errors.append(f"[{kind}:{eid}] package_size_bytes/sha256 is set but package file does not exist: {pkg_path}")
            else:
                warnings.append(f"[{kind}:{eid}] Package not yet generated: {entry['package']}")

        if entry["sha256"] is not None and not SHA256_RE.match(str(entry["sha256"])):
            errors.append(f"[{kind}:{eid}] Invalid sha256 format")

        if entry["thumbnail"] is not None and not (assets_root / entry["thumbnail"]).is_file():
            errors.append(f"[{kind}:{eid}] Thumbnail path set but file missing: {entry['thumbnail']}")

    return errors, warnings


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate manifests, source models, and packages.")
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE_ROOT)
    parser.add_argument("--assets-root", type=Path, default=DEFAULT_ASSETS_ROOT)
    args = parser.parse_args()

    cars_path = args.assets_root / "manifest" / "cars.json"
    tracks_path = args.assets_root / "manifest" / "tracks.json"
    if not cars_path.is_file() or not tracks_path.is_file():
        print("ERROR: Manifest files missing. Run generate_manifests.py first.", file=sys.stderr)
        return 1

    cars = json.loads(cars_path.read_text(encoding="utf-8"))
    tracks = json.loads(tracks_path.read_text(encoding="utf-8"))

    errors: list[str] = []
    warnings: list[str] = []

    c_err, c_warn = validate_entries(cars, REQUIRED_CAR_FIELDS, "car", args.source, args.assets_root)
    t_err, t_warn = validate_entries(tracks, REQUIRED_TRACK_FIELDS, "track", args.source, args.assets_root)
    errors.extend(c_err + t_err)
    warnings.extend(c_warn + t_warn)

    playable_cars = sum(1 for c in cars if c.get("playable") is True)
    ai_cars = sum(1 for c in cars if c.get("playable") is False)
    playable_tracks = sum(1 for t in tracks if t.get("playable") is True)

    if playable_cars != 22:
        errors.append(f"Expected 22 playable cars, found {playable_cars}")
    if ai_cars != 1:
        errors.append(f"Expected 1 AI car, found {ai_cars}")
    if playable_tracks != 11:
        errors.append(f"Expected 11 playable tracks, found {playable_tracks}")

    print(f"Validated {len(cars)} cars ({playable_cars} playable, {ai_cars} AI) and {len(tracks)} playable tracks.")
    print(f"Errors: {len(errors)}, Warnings: {len(warnings)}")
    for w in warnings[:10]:
        print(f"  WARN: {w}")
    if len(warnings) > 10:
        print(f"  ... and {len(warnings) - 10} more warnings (unpackaged ZIPs).")
    for e in errors:
        print(f"  ERROR: {e}", file=sys.stderr)

    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
