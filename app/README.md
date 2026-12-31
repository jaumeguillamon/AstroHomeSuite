# AstroHome Suite (AHS) V 2.0 — Windows Python Suite

Zero-dependency Python 3.10+ suite exported directly from your AstroHome Suite (AHS) workspace.

## Included Modules

- `win_paths.py` — Automatic `\\?\` (Windows long paths > 260 chars) and `\\?\UNC\` (NAS/network shares) path normalization.
- `sync_engine.py` — Uncompressed incremental backup & restore using `shutil.copy2`, safe `_archive` quarantine, preservation of destination directories absent from source, and CSV/JSON failure logs.
- `wbpp_engine.py` — ASIAIR `Autorun`/`Plan`/`Live` to PixInsight WBPP keyword folder rebuilder (`Object\\FrameType\\FILTER_x\\EXPOSURE_ys`).
- `dso_library.py` — Unified Images root manager where each immediate subfolder is an astronomical object (Images, planetary nebulae, planets, galaxies, star clusters), storing generated per-object `_AstroHomeSuite_Data\\dso_manifest_<folder_name>.csv`, `dso_metadata.json`, `dso_thumbnail_<folder_name>.jpg`, and `dso_zoom_<folder_name>.jpg` plus master `dso_library_index.csv`.
- `cli_runner.py` & `config.json` — Pre-configured CLI runner and Windows batch launcher (`run_astrohomesuite.bat`).

## Quick Start (Windows 10 / 11)

```powershell
# Preview all operations safely without modifying files
python cli_runner.py --task all --dry-run

# Execute Backup Images only
python cli_runner.py --task backup

# Execute ASIAIR -> WBPP Rebuilder only
python cli_runner.py --task wbpp

# Sync AstroImages Library folders & CSV manifests
python cli_runner.py --task dso
```
