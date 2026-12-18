#!/usr/bin/env python3
"""Scan F:/carss (read-only) and generate verified asset inventory reports."""

from __future__ import annotations

import argparse
import json
import re
import struct
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_SOURCE_ROOT = Path("F:/carss")
DEFAULT_ASSETS_ROOT = Path("F:/carss-assets")

# Exact expected car registry from project requirements
EXPECTED_CARS: list[dict[str, Any]] = [
    {"id": "tata_nano", "name": "Tata Nano Street", "category": "standard", "playable": True, "source_rel": "cars/tata_nano", "preferred_glb": "tatananorig.glb"},
    {"id": "maruti_800_ac", "name": "Maruti 800 AC", "category": "standard", "playable": True, "source_rel": "cars/maruti_800_ac", "preferred_glb": "maruti_800_ac.glb"},
    {"id": "suzuki_s_presso", "name": "Suzuki S-Presso", "category": "standard", "playable": True, "source_rel": "cars/suzuki_s_presso", "preferred_glb": "suzuki_s-presso.glb"},
    {"id": "tata_tiago", "name": "Tata Tiago", "category": "reward", "playable": True, "source_rel": "reward cars/tata_tiago", "preferred_glb": "tata_tiago.glb"},
    {"id": "toyota_yaris_sedan", "name": "Toyota Yaris Sedan", "category": "reward", "playable": True, "source_rel": "reward cars/toyota_yaris_sedan", "preferred_glb": "toyota_yaris_sedan.glb"},
    {"id": "2005_bmw_m3_e46_gtr_nfs_most_wanted", "name": "2005 BMW M3 E46 GTR", "category": "reward", "playable": True, "source_rel": "reward cars/2005_bmw_m3_e46_gtr_nfs_most_wanted", "preferred_glb": None},
    {"id": "2012_mercedes_benz_ener_g_force_concept", "name": "Mercedes Ener-G-Force", "category": "reward", "playable": True, "source_rel": "reward cars/2012_mercedes_benz_ener_g_force_concept", "preferred_glb": None},
    {"id": "2015_porsche_cayman_gt4", "name": "Porsche Cayman GT4", "category": "reward", "playable": True, "source_rel": "reward cars/2015_porsche_cayman_gt4", "preferred_glb": None},
    {"id": "2018_audi_r8_gt4", "name": "Audi R8 GT4", "category": "reward", "playable": True, "source_rel": "reward cars/2018_audi_r8_gt4", "preferred_glb": None},
    {"id": "2019_volkswagen_golf_r", "name": "Volkswagen Golf R", "category": "reward", "playable": True, "source_rel": "reward cars/2019_volkswagen_golf_r", "preferred_glb": None},
    {"id": "2021_ford_bronco_2_door", "name": "Ford Bronco 2-Door", "category": "reward", "playable": True, "source_rel": "reward cars/2021_ford_bronco_2_door", "preferred_glb": None},
    {"id": "2021_lexus_bev_sport_concept", "name": "Lexus BEV Sport Concept", "category": "reward", "playable": True, "source_rel": "reward cars/2021_lexus_bev_sport_concept", "preferred_glb": None},
    {"id": "2021_volkswagen_tharu_280_tsi", "name": "Volkswagen Tharu", "category": "reward", "playable": True, "source_rel": "reward cars/2021_volkswagen_tharu_280_tsi", "preferred_glb": None},
    {"id": "2022_mercedes_benz_amg_sl63", "name": "Mercedes AMG SL63", "category": "reward", "playable": True, "source_rel": "reward cars/2022_mercedes_benz_amg_sl63", "preferred_glb": None},
    {"id": "bmw_m4_modified_widebody", "name": "BMW M4 Modified Widebody", "category": "reward", "playable": True, "source_rel": "reward cars/bmw_m4_modified_widebody", "preferred_glb": None},
    {"id": "bugatti_veyron_16_4_super_sport_lowpoly", "name": "Bugatti Veyron", "category": "reward", "playable": True, "source_rel": "reward cars/bugatti_veyron_16_4_super_sport_lowpoly", "preferred_glb": None},
    {"id": "ferrari_gtc4_lusso", "name": "Ferrari GTC4 Lusso", "category": "reward", "playable": True, "source_rel": "reward cars/ferrari_gtc4_lusso", "preferred_glb": None},
    {"id": "jaguar_c_x75_concept_2013_www_vecarz_com", "name": "Jaguar C-X75", "category": "reward", "playable": True, "source_rel": "reward cars/jaguar_c_x75_concept_2013_www_vecarz_com", "preferred_glb": None},
    {"id": "kia_sportage_gt_line_2023", "name": "Kia Sportage GT-Line", "category": "reward", "playable": True, "source_rel": "reward cars/kia_sportage_gt_line_2023", "preferred_glb": None},
    {"id": "nissan micra", "name": "Nissan Micra", "category": "reward", "playable": True, "source_rel": "reward cars/nissan micra", "preferred_glb": None},
    {"id": "tesla_cybertruck", "name": "Tesla Cybertruck", "category": "reward", "playable": True, "source_rel": "reward cars/tesla_cybertruck", "preferred_glb": None},
    {"id": "volvo_v60_polestar_2013", "name": "Volvo V60 Polestar", "category": "reward", "playable": True, "source_rel": "reward cars/volvo_v60_polestar_2013", "preferred_glb": None},
    {"id": "mitsubishi_lancer_police", "name": "Mitsubishi Lancer Evolution Police", "category": "ai", "playable": False, "source_rel": "cars/mitsubishi_lancer_police", "preferred_glb": "mitsubishi_lancer_evolution_police_detroit.glb"},
]

EXPECTED_TRACKS: list[dict[str, Any]] = [
    {"id": "gt_racing_2_glen_canyon_dam", "name": "Glen Canyon Dam", "length_m": 3107.5, "playable": True, "source_rel": "tracks/gt_racing_2_glen_canyon_dam"},
    {"id": "mid_field_raceway", "name": "Mid-Field Raceway", "length_m": 3560.6, "playable": True, "source_rel": "tracks/mid_field_raceway"},
    {"id": "trial_mountain_circuit", "name": "Trial Mountain", "length_m": 4025.9, "playable": True, "source_rel": "tracks/trial_mountain_circuit"},
    {"id": "asphalt_8_nevada", "name": "Nevada Canyon", "length_m": 4597.3, "playable": True, "source_rel": "tracks/asphalt_8_nevada"},
    {"id": "burnin_rubber_4_jungle", "name": "Jungle Run", "length_m": 4905.9, "playable": True, "source_rel": "tracks/burnin_rubber_4_jungle"},
    {"id": "nfs_shift_mobile_london", "name": "London Street", "length_m": 5615.5, "playable": True, "source_rel": "tracks/nfs_shift_mobile_london"},
    {"id": "asphalt_injection_monaco", "name": "Monaco Harbor", "length_m": 7249.8, "playable": True, "source_rel": "tracks/asphalt_injection_monaco"},
    {"id": "asphalt_injection_los_angeles", "name": "Los Angeles", "length_m": 7414.8, "playable": True, "source_rel": "tracks/asphalt_injection_los_angeles"},
    {"id": "asphalt_injection_shanghai", "name": "Shanghai Pudong", "length_m": 7560.9, "playable": True, "source_rel": "tracks/asphalt_injection_shanghai"},
    {"id": "sports_car_racing_paris", "name": "Paris Circuit", "length_m": 8575.6, "playable": True, "source_rel": "tracks/sports_car_racing_paris"},
    {"id": "asphalt_injection_tokyo", "name": "Tokyo Night", "length_m": 9596.7, "playable": True, "source_rel": "tracks/asphalt_injection_tokyo"},
]

MODEL_EXTS = {".glb", ".gltf", ".bin"}
TEXTURE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".tga", ".bmp", ".dds"}
MATERIAL_SCENE_EXTS = {".tres", ".material", ".tscn", ".scn"}
SOURCE_3D_EXTS = {".blend", ".blend1", ".fbx", ".obj", ".mtl"}
META_EXTS = {".import", ".uid", ".gdignore"}


def inspect_glb(glb_path: Path) -> dict[str, Any]:
    """Read the glTF JSON chunk from a .glb file to inspect embedded vs external dependencies."""
    info: dict[str, Any] = {
        "valid_glb": False,
        "images_total": 0,
        "images_embedded": 0,
        "external_uris": [],
        "missing_external_uris": [],
        "materials_count": 0,
        "textures_count": 0,
        "error": None,
    }
    try:
        with glb_path.open("rb") as f:
            header = f.read(12)
            if len(header) < 12 or header[:4] != b"glTF":
                info["error"] = "Invalid GLB magic header"
                return info
            chunk_len, chunk_type = struct.unpack("<II", f.read(8))
            if chunk_type != 0x4E4F534A:  # JSON
                info["error"] = "First GLB chunk is not JSON"
                return info
            gltf = json.loads(f.read(chunk_len).decode("utf-8"))
            info["valid_glb"] = True
            images = gltf.get("images", [])
            buffers = gltf.get("buffers", [])
            info["images_total"] = len(images)
            info["materials_count"] = len(gltf.get("materials", []))
            info["textures_count"] = len(gltf.get("textures", []))

            ext_uris: list[str] = []
            for img in images:
                if "uri" in img and not str(img["uri"]).startswith("data:"):
                    ext_uris.append(str(img["uri"]))
                else:
                    info["images_embedded"] += 1
            for buf in buffers:
                if "uri" in buf and not str(buf["uri"]).startswith("data:"):
                    ext_uris.append(str(buf["uri"]))

            info["external_uris"] = ext_uris
            missing: list[str] = []
            for uri in ext_uris:
                if not (glb_path.parent / uri).exists():
                    missing.append(uri)
            info["missing_external_uris"] = missing
    except Exception as exc:  # noqa: BLE001
        info["error"] = str(exc)
    return info


def scan_folder(folder: Path, preferred_glb: str | None = None) -> dict[str, Any]:
    """Scan a single asset folder and classify all files inside it."""
    if not folder.exists() or not folder.is_dir():
        return {
            "exists": False,
            "folder_size_bytes": 0,
            "non_meta_size_bytes": 0,
            "file_count": 0,
            "entry_model": None,
            "model_size_bytes": None,
            "glb_files": [],
            "extra_glbs": [],
            "textures": [],
            "materials_and_scenes": [],
            "source_3d": [],
            "other_files": [],
            "meta_files_count": 0,
            "glb_inspection": None,
        }

    total_size = 0
    non_meta_size = 0
    file_count = 0
    meta_count = 0
    glb_files: list[dict[str, Any]] = []
    textures: list[dict[str, Any]] = []
    materials_and_scenes: list[dict[str, Any]] = []
    source_3d: list[dict[str, Any]] = []
    other_files: list[dict[str, Any]] = []

    for p in sorted(folder.rglob("*")):
        if not p.is_file():
            continue
        size = p.stat().st_size
        rel = p.relative_to(folder).as_posix()
        ext = p.suffix.lower()
        total_size += size
        file_count += 1

        if ext in META_EXTS or p.name in META_EXTS:
            meta_count += 1
            continue

        non_meta_size += size
        rec = {"path": rel, "size_bytes": size}
        if ext in MODEL_EXTS:
            glb_files.append(rec)
        elif ext in TEXTURE_EXTS:
            textures.append(rec)
        elif ext in MATERIAL_SCENE_EXTS:
            materials_and_scenes.append(rec)
        elif ext in SOURCE_3D_EXTS:
            source_3d.append(rec)
        else:
            other_files.append(rec)

    # Determine primary entry model (.glb/.gltf, excluding _tyre/_tire unless only option)
    entry_model: str | None = None
    model_size: int | None = None
    if preferred_glb:
        for g in glb_files:
            if g["path"].lower() == preferred_glb.lower():
                entry_model = g["path"]
                model_size = g["size_bytes"]
                break

    if entry_model is None:
        candidates = [
            g for g in glb_files
            if g["path"].lower().endswith((".glb", ".gltf"))
            and "_tyre." not in g["path"].lower()
            and "_tire." not in g["path"].lower()
        ]
        if candidates:
            entry_model = candidates[0]["path"]
            model_size = candidates[0]["size_bytes"]

    extra_glbs = [g["path"] for g in glb_files if g["path"] != entry_model]
    glb_inspection = inspect_glb(folder / entry_model) if entry_model else None

    return {
        "exists": True,
        "folder_size_bytes": total_size,
        "non_meta_size_bytes": non_meta_size,
        "file_count": file_count,
        "entry_model": entry_model,
        "model_size_bytes": model_size,
        "glb_files": glb_files,
        "extra_glbs": extra_glbs,
        "textures": textures,
        "materials_and_scenes": materials_and_scenes,
        "source_3d": source_3d,
        "other_files": other_files,
        "meta_files_count": meta_count,
        "glb_inspection": glb_inspection,
    }


def parse_menu_data_tracks(menu_data_path: Path) -> dict[str, dict[str, Any]]:
    """Extract track_presets IDs, glb_path, and length_m from F:/carss/scripts/main_menu/menu_data.gd."""
    if not menu_data_path.exists():
        return {}
    text = menu_data_path.read_text(encoding="utf-8")
    m = re.search(r"var\s+track_presets\s*:\s*Array\[Dictionary\]\s*=\s*\[(.*?)\n\]", text, re.S)
    if not m:
        return {}
    block = m.group(1)
    entries: dict[str, dict[str, Any]] = {}
    for item_match in re.finditer(r"\{(.*?)\}", block, re.S):
        body = item_match.group(1)
        id_m = re.search(r'"id"\s*:\s*"([^"]+)"', body)
        name_m = re.search(r'"name"\s*:\s*"([^"]+)"', body)
        glb_m = re.search(r'"glb_path"\s*:\s*"([^"]+)"', body)
        len_m = re.search(r'"length_m"\s*:\s*([0-9.]+)', body)
        if id_m:
            entries[id_m.group(1)] = {
                "id": id_m.group(1),
                "name": name_m.group(1) if name_m else None,
                "glb_path": glb_m.group(1) if glb_m else None,
                "length_m": float(len_m.group(1)) if len_m else None,
            }
    return entries


def main() -> None:
    parser = argparse.ArgumentParser(description="Scan F:/carss (read-only) and build asset inventory reports.")
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE_ROOT, help="Read-only source Godot project root")
    parser.add_argument("--assets-root", type=Path, default=DEFAULT_ASSETS_ROOT, help="Target carss-assets root")
    args = parser.parse_args()

    source_root: Path = args.source
    assets_root: Path = args.assets_root
    reports_dir = assets_root / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)

    menu_tracks = parse_menu_data_tracks(source_root / "scripts" / "main_menu" / "menu_data.gd")

    cars_inventory: list[dict[str, Any]] = []
    missing_items: list[dict[str, str]] = []

    for car in EXPECTED_CARS:
        folder = source_root / car["source_rel"]
        scan = scan_folder(folder, preferred_glb=car["preferred_glb"])
        if not scan["exists"] or scan["entry_model"] is None:
            missing_items.append({"type": "car", "id": car["id"], "issue": "Missing folder or entry GLB model"})
        if scan["glb_inspection"] and scan["glb_inspection"]["missing_external_uris"]:
            missing_items.append({
                "type": "car",
                "id": car["id"],
                "issue": f"Missing external GLB URIs: {', '.join(scan['glb_inspection']['missing_external_uris'])}",
            })
        cars_inventory.append({
            "id": car["id"],
            "name": car["name"],
            "category": car["category"],
            "playable": car["playable"],
            "source_folder": car["source_rel"],
            "scan": scan,
        })

    # Detect any unexpected car folders
    known_car_paths = {(source_root / c["source_rel"]).resolve() for c in EXPECTED_CARS}
    unregistered_assets: list[dict[str, Any]] = []
    for base_rel in ("cars", "reward cars"):
        base_dir = source_root / base_rel
        if base_dir.exists():
            for child in sorted(base_dir.iterdir()):
                if child.is_dir() and not child.name.startswith(".") and child.resolve() not in known_car_paths:
                    unregistered_assets.append({
                        "id": child.name.lower(),
                        "name": child.name,
                        "kind": "car_folder",
                        "playable": False,
                        "source_folder": f"{base_rel}/{child.name}",
                        "scan": scan_folder(child),
                    })

    tracks_inventory: list[dict[str, Any]] = []
    known_track_paths: set[Path] = set()
    for trk in EXPECTED_TRACKS:
        folder = source_root / trk["source_rel"]
        known_track_paths.add(folder.resolve())
        preferred = None
        menu_match = menu_tracks.get(trk["id"])
        if menu_match and menu_match.get("glb_path"):
            preferred = Path(menu_match["glb_path"]).name
        scan = scan_folder(folder, preferred_glb=preferred)
        if not scan["exists"] or scan["entry_model"] is None:
            missing_items.append({"type": "track", "id": trk["id"], "issue": "Missing folder or entry GLB model"})
        if scan["glb_inspection"] and scan["glb_inspection"]["missing_external_uris"]:
            missing_items.append({
                "type": "track",
                "id": trk["id"],
                "issue": f"Missing external GLB URIs: {', '.join(scan['glb_inspection']['missing_external_uris'])}",
            })
        preview_src = source_root / "tracks" / "previews" / f"{trk['id']}.png"
        tracks_inventory.append({
            "id": trk["id"],
            "name": trk["name"],
            "playable": trk["playable"],
            "length_m": trk["length_m"],
            "menu_data_verified": menu_match is not None and menu_match.get("length_m") == trk["length_m"],
            "source_preview_exists": preview_src.exists(),
            "source_folder": trk["source_rel"],
            "scan": scan,
        })

    # Unregistered track folders
    tracks_dir = source_root / "tracks"
    if tracks_dir.exists():
        for child in sorted(tracks_dir.iterdir()):
            if child.is_dir() and not child.name.startswith(".") and child.resolve() not in known_track_paths:
                scan = scan_folder(child)
                if scan["entry_model"] is None and child.name != "previews":
                    missing_items.append({
                        "type": "unregistered_track",
                        "id": child.name,
                        "issue": "No exported .glb/.gltf model found (only Blender/source files)" if scan["source_3d"] else "No model files found",
                    })
                unregistered_assets.append({
                    "id": child.name,
                    "name": child.name.replace("_", " ").title(),
                    "kind": "track_or_prop",
                    "playable": False,
                    "source_folder": f"tracks/{child.name}",
                    "scan": scan,
                })

    total_cars_bytes = sum(c["scan"]["folder_size_bytes"] for c in cars_inventory)
    total_tracks_bytes = sum(t["scan"]["folder_size_bytes"] for t in tracks_inventory)
    total_unreg_bytes = sum(u["scan"]["folder_size_bytes"] for u in unregistered_assets)

    inventory = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "source_root": str(source_root.as_posix()),
        "summary": {
            "total_cars": len(cars_inventory),
            "playable_cars": sum(1 for c in cars_inventory if c["playable"]),
            "ai_cars": sum(1 for c in cars_inventory if not c["playable"]),
            "playable_tracks": len(tracks_inventory),
            "unregistered_assets": len(unregistered_assets),
            "missing_issues_count": len(missing_items),
            "total_cars_size_bytes": total_cars_bytes,
            "total_tracks_size_bytes": total_tracks_bytes,
            "total_unregistered_size_bytes": total_unreg_bytes,
            "total_source_assets_size_bytes": total_cars_bytes + total_tracks_bytes + total_unreg_bytes,
        },
        "cars": cars_inventory,
        "tracks": tracks_inventory,
        "unregistered": unregistered_assets,
        "missing_items": missing_items,
    }

    (reports_dir / "asset_inventory.json").write_text(
        json.dumps(inventory, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    # Write Markdown inventory report
    md_lines = [
        "# Asset Inventory Report",
        "",
        f"- **Generated (UTC):** `{inventory['generated_at_utc']}`",
        f"- **Source Project:** `{source_root.as_posix()}` (read-only)",
        f"- **Cars Discovered:** {inventory['summary']['total_cars']} ({inventory['summary']['playable_cars']} playable, {inventory['summary']['ai_cars']} AI)",
        f"- **Playable Tracks Discovered:** {inventory['summary']['playable_tracks']}",
        f"- **Unregistered Track/Prop Folders:** {inventory['summary']['unregistered_assets']}",
        f"- **Total Source Asset Size:** {inventory['summary']['total_source_assets_size_bytes'] / (1024 ** 2):.2f} MB ({inventory['summary']['total_source_assets_size_bytes']:,} bytes)",
        "",
        "## Cars",
        "",
        "| ID | Name | Category | Playable | Entry Model | Model Size | Folder Size | Textures |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for c in cars_inventory:
        s = c["scan"]
        m_mb = f"{s['model_size_bytes'] / (1024 ** 2):.2f} MB" if s["model_size_bytes"] is not None else "MISSING"
        f_mb = f"{s['folder_size_bytes'] / (1024 ** 2):.2f} MB"
        md_lines.append(
            f"| `{c['id']}` | {c['name']} | {c['category']} | {c['playable']} | `{s['entry_model'] or 'NONE'}` | {m_mb} | {f_mb} | {len(s['textures'])} |"
        )

    md_lines.extend([
        "",
        "## Playable Tracks",
        "",
        "| ID | Name | Length (m) | Entry Model | Model Size | Folder Size | Textures |",
        "|---|---|---|---|---|---|---|",
    ])
    for t in tracks_inventory:
        s = t["scan"]
        m_mb = f"{s['model_size_bytes'] / (1024 ** 2):.2f} MB" if s["model_size_bytes"] is not None else "MISSING"
        f_mb = f"{s['folder_size_bytes'] / (1024 ** 2):.2f} MB"
        md_lines.append(
            f"| `{t['id']}` | {t['name']} | {t['length_m']} | `{s['entry_model'] or 'NONE'}` | {m_mb} | {f_mb} | {len(s['textures'])} |"
        )

    md_lines.extend([
        "",
        "## Unregistered Track & Prop Folders",
        "",
        "| ID | Source Folder | Entry Model | Folder Size | Notes |",
        "|---|---|---|---|---|",
    ])
    for u in unregistered_assets:
        s = u["scan"]
        f_mb = f"{s['folder_size_bytes'] / (1024 ** 2):.2f} MB"
        note = "Source .blend only (no .glb)" if not s["entry_model"] and s["source_3d"] else ("Preview PNGs & bounds.json" if u["id"] == "previews" else "Prop/environment models")
        md_lines.append(
            f"| `{u['id']}` | `{u['source_folder']}` | `{s['entry_model'] or 'NONE'}` | {f_mb} | {note} |"
        )

    (reports_dir / "asset_inventory.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")

    # Write missing_assets.md
    miss_lines = [
        "# Missing Assets & Packaging Notes",
        "",
        f"Generated: `{inventory['generated_at_utc']}`",
        "",
        "## Missing Models or Dependencies",
        "",
    ]
    if missing_items:
        for item in missing_items:
            miss_lines.append(f"- **[{item['type']}] `{item['id']}`**: {item['issue']}")
    else:
        miss_lines.append("- None detected for registered playable cars and tracks.")

    miss_lines.extend([
        "",
        "## Unpackaged / Pending Metadata",
        "",
        "- `download_url`: Empty (`\"\"`) for all entries until GitHub Releases are published.",
        "- `package_size_bytes` and `sha256`: `null` until ZIP packages are generated in `packages/`.",
        "- `thumbnail`: `null` until thumbnails are staged in `thumbnails/`.",
        "- `tracks/chennai_street_circuit`: Contains `gk.blend` (130.48 MB) and `gk.blend1` only — requires Blender export to `.glb` before packaging.",
        "- `tracks/barrigaurd and gas station`: Contains multiple independent prop GLBs (`checkpoint_stop_road_barrier_lowpoly_security.glb`, `gas-station.glb`, `indian_highway_toll_plaza__3d_environment.glb`); kept under `unregistered`.",
    ])
    (reports_dir / "missing_assets.md").write_text("\n".join(miss_lines) + "\n", encoding="utf-8")
    print(f"Scan complete. Reports written to {reports_dir}")


if __name__ == "__main__":
    main()
