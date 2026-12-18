#!/usr/bin/env python3
"""Package individual cars and tracks from F:/carss (read-only) into ZIPs under packages/."""

from __future__ import annotations

import argparse
import json
import zipfile
from pathlib import Path
from typing import Any

DEFAULT_SOURCE_ROOT = Path("F:/carss")
DEFAULT_ASSETS_ROOT = Path("F:/carss-assets")

EXCLUDED_EXTS = {".import", ".uid", ".blend", ".blend1", ".gdignore"}
RUNTIME_EXTS = {".glb", ".gltf", ".bin", ".png", ".jpg", ".jpeg", ".webp", ".tga", ".bmp", ".dds", ".tres", ".material", ".tscn", ".scn"}


def collect_package_files(folder: Path, entry_model: str, glb_inspection: dict[str, Any] | None) -> tuple[list[Path], str | None]:
    """Collect runtime model and dependency files; skip if dependencies are missing or uncertain."""
    if not folder.is_dir() or not entry_model:
        return [], "Missing source folder or entry_model"
    if not (folder / entry_model).is_file():
        return [], f"Entry model not found: {entry_model}"
    if glb_inspection and not glb_inspection.get("valid_glb", False):
        return [], f"Invalid GLB header: {glb_inspection.get('error')}"
    if glb_inspection and glb_inspection.get("missing_external_uris"):
        return [], f"Missing external GLB dependencies: {glb_inspection['missing_external_uris']}"

    files: list[Path] = []
    for p in sorted(folder.rglob("*")):
        if not p.is_file():
            continue
        if p.suffix.lower() in EXCLUDED_EXTS or p.name in EXCLUDED_EXTS:
            continue
        if p.suffix.lower() in RUNTIME_EXTS:
            files.append(p)
    return files, None


def create_zip(
    asset_id: str,
    src_folder: Path,
    files: list[Path],
    dest_zip: Path,
    force: bool,
    dry_run: bool,
) -> str:
    if dest_zip.exists() and not force:
        return f"SKIP (exists): {dest_zip}"
    if dry_run:
        total = sum(f.stat().st_size for f in files)
        return f"DRY-RUN: would create {dest_zip} ({len(files)} files, {total / (1024 ** 2):.2f} MB uncompressed)"

    dest_zip.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dest_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for f in files:
            arcname = f"{asset_id}/{f.relative_to(src_folder).as_posix()}"
            zf.write(f, arcname=arcname)
    return f"CREATED: {dest_zip} ({dest_zip.stat().st_size / (1024 ** 2):.2f} MB)"


def main() -> None:
    parser = argparse.ArgumentParser(description="Package verified cars and tracks into individual ZIPs.")
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE_ROOT)
    parser.add_argument("--assets-root", type=Path, default=DEFAULT_ASSETS_ROOT)
    parser.add_argument("--only", type=str, default=None, help="Package only 'cars', 'tracks', or a specific asset ID")
    parser.add_argument("--force", action="store_true", help="Overwrite existing ZIP packages")
    parser.add_argument("--dry-run", action="store_true", help="Preview packaging without writing ZIP files")
    args = parser.parse_args()

    inv_path = args.assets_root / "reports" / "asset_inventory.json"
    if not inv_path.is_file():
        raise FileNotFoundError(f"Inventory not found at {inv_path}. Run scan_assets.py first.")

    inv = json.loads(inv_path.read_text(encoding="utf-8"))

    if args.only in (None, "cars") or (args.only not in ("tracks",)):
        for c in inv["cars"]:
            if args.only and args.only not in ("cars", c["id"]):
                continue
            src_folder = args.source / c["source_folder"]
            files, err = collect_package_files(src_folder, c["scan"]["entry_model"], c["scan"].get("glb_inspection"))
            if err:
                print(f"SKIP [car:{c['id']}]: {err}")
                continue
            dest = args.assets_root / "packages" / "cars" / c["category"] / f"{c['id']}.zip"
            print(create_zip(c["id"], src_folder, files, dest, args.force, args.dry_run))

    if args.only in (None, "tracks") or (args.only not in ("cars",)):
        for t in inv["tracks"]:
            if args.only and args.only not in ("tracks", t["id"]):
                continue
            src_folder = args.source / t["source_folder"]
            files, err = collect_package_files(src_folder, t["scan"]["entry_model"], t["scan"].get("glb_inspection"))
            if err:
                print(f"SKIP [track:{t['id']}]: {err}")
                continue
            dest = args.assets_root / "packages" / "tracks" / "playable" / f"{t['id']}.zip"
            print(create_zip(t["id"], src_folder, files, dest, args.force, args.dry_run))


if __name__ == "__main__":
    main()
