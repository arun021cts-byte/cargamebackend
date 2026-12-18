# cargameassets

External downloadable car and track asset repository for the Godot 4 NFS-style racing game.

> **Important:** This repository (`F:/carss-assets`) is **completely separate** from the original Godot game project (`F:/carss`). The Godot project is treated as read-only when scanning and packaging assets.

---

## 1. Project Purpose

This repository decouples large 3D car and track assets (`.glb`, textures, and materials) from the main Godot 4 game repository so that:

1. The core game repository stays lightweight.
2. Cars and tracks are versioned, hashed (SHA-256), and distributed as individual `.zip` packages via **GitHub Releases**.
3. The Godot 4 client can fetch `manifest/cars.json` and `manifest/tracks.json` at runtime and download/verify only the assets the player needs.

---

## 2. Folder Structure

```text
F:/carss-assets/
├── README.md
├── .gitignore
├── LICENSES.md
├── manifest/
│   ├── cars.json
│   ├── tracks.json
│   ├── manifest_version.json
│   └── schema/
│       ├── car_schema.json
│       └── track_schema.json
├── packages/
│   ├── cars/{standard,reward,ai}/
│   └── tracks/{playable,unregistered}/
├── source_assets/
│   ├── cars/{standard,reward,ai}/
│   └── tracks/{playable,unregistered}/
├── thumbnails/
│   ├── cars/{standard,reward,ai}/
│   └── tracks/{playable,unregistered}/
├── tools/
│   ├── scan_assets.py
│   ├── generate_manifests.py
│   ├── validate_assets.py
│   └── package_assets.py
└── reports/
    ├── asset_inventory.json
    ├── asset_inventory.md
    └── missing_assets.md
```

---

## 3. How Cars and Tracks Are Registered

- **Cars (23 total):**
  - **Standard (3 playable):** `tata_nano`, `maruti_800_ac`, `suzuki_s_presso`
  - **Reward (19 playable):** `tata_tiago`, `toyota_yaris_sedan`, and 17 additional reward vehicles from `F:/carss/reward cars/`
  - **AI-only (1 non-playable):** `mitsubishi_lancer_police` (`playable: false`)
- **Tracks (11 playable + 3 unregistered folders):**
  - **Playable (11):** Verified against `track_presets` in `F:/carss/scripts/main_menu/menu_data.gd` with exact IDs and `length_m`.
  - **Unregistered:** `chennai_street_circuit` (Blender source only, no `.glb`), `barrigaurd and gas station` (prop pack), and `previews` (2D map PNGs & `bounds.json`).

---

## 4. How Manifests Work

- `manifest/cars.json` and `manifest/tracks.json` follow `manifest/schema/car_schema.json` and `manifest/schema/track_schema.json`.
- `manifest/manifest_version.json` tracks the schema version, manifest version, and generation timestamp.
- Until ZIP packages are generated and uploaded to GitHub Releases:
  - `download_url` is `""`
  - `package_size_bytes` and `sha256` are `null` (never fabricated).
- Once packages are built in `packages/`, re-running `generate_manifests.py` automatically populates `package_size_bytes` and `sha256` from the actual `.zip` files.

---

## 5. Tooling Workflow

All scripts live in `tools/` and treat `F:/carss` as **read-only**.

### Scan Source Assets
```bash
python tools/scan_assets.py
```
Scans `F:/carss/cars/`, `F:/carss/reward cars/`, and `F:/carss/tracks/`, inspects `.glb` JSON chunks for external dependencies, and writes `reports/asset_inventory.json`, `reports/asset_inventory.md`, and `reports/missing_assets.md`.

### Generate Manifests
```bash
python tools/generate_manifests.py
```
Reads `reports/asset_inventory.json` and generates `manifest/cars.json`, `manifest/tracks.json`, and `manifest/manifest_version.json`.

### Validate Manifests & Assets
```bash
python tools/validate_assets.py
```
Checks required fields, duplicate IDs, expected counts (22 playable cars, 1 AI car, 11 playable tracks), source model existence/sizes, and SHA-256 hashes of any generated ZIP packages.

### Package Individual Assets
Preview without writing ZIPs:
```bash
python tools/package_assets.py --dry-run
```
Build ZIP packages in `packages/`:
```bash
python tools/package_assets.py
```
- Preserves `<asset_id>/...` relative folder structure inside each ZIP.
- Excludes `.import`, `.uid`, `.blend`, `.blend1`, and `.gdignore`.
- Never overwrites an existing `.zip` unless `--force` is passed.
- After packaging, re-run `python tools/generate_manifests.py` and `python tools/validate_assets.py` to record `package_size_bytes` and `sha256`.

---

## 6. Uploading Packages via GitHub Releases

Intended pipeline:

```text
source_assets -> packages -> GitHub Releases -> Godot Asset Manager
```

1. Run `python tools/package_assets.py` to build `.zip` files under `packages/`.
2. Create a GitHub Release (e.g., tag `v1.0.0`) in the `cargameassets` repository and attach the `.zip` files from `packages/`.
3. Update `download_url` in `manifest/cars.json` and `manifest/tracks.json` to each release asset's HTTPS URL, then re-run `python tools/validate_assets.py`.
4. Commit and push the updated manifests.

---

## 7. How Godot Downloads Models from Manifest URLs

1. The Godot 4 game client fetches `manifest/manifest_version.json`, `manifest/cars.json`, and `manifest/tracks.json` from GitHub Raw.
2. When a player selects an undownloaded car or track, Godot downloads the `.zip` from `download_url` via `HTTPRequest`.
3. Godot verifies the downloaded file against `sha256` and `package_size_bytes`.
4. Godot extracts the `.zip` into `user://assets/...` and loads the `.glb` at runtime using `GLTFDocument` / `GLTFState`.
