"""
cli_runner.py — AstroHome Suite (AHS) Windows Automation Entrypoint
Executes Block 1 (Incremental Backup & Restore), Block 2 (ASIAIR -> WBPP Rebuilder),
and AstroImages Library CSV Manifest synchronization from config.json.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys

from dso_library import discover_dso_from_root, format_precise_duration, sync_dso_library_to_disk
from sync_engine import IncrementalSyncEngine
from wbpp_engine import build_wbpp_plan, execute_wbpp_plan
from win_paths import is_google_drive_uri, normalize_win_path, to_display_path


CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")


def load_config() -> dict:
    with open(CONFIG_PATH, "r", encoding="utf-8-sig") as fh:
        return json.load(fh)


def save_config(cfg: dict) -> None:
    with open(CONFIG_PATH, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=2)


def path_exists_on_disk(raw_path: str) -> bool:
    if not str(raw_path or "").strip():
        return False
    try:
        return os.path.exists(normalize_win_path(raw_path))
    except Exception:
        return False


def dir_exists_on_disk(raw_path: str) -> bool:
    if not str(raw_path or "").strip() or is_google_drive_uri(raw_path):
        return False
    try:
        return os.path.isdir(normalize_win_path(raw_path))
    except Exception:
        return False


def run_backup_jobs(cfg: dict, dry_run: bool = False) -> list[str]:
    warnings: list[str] = []
    for job in cfg.get("backup_jobs", []):
        dest_path = str(job.get("destination_path", ""))
        src_path = str(job.get("source_path", ""))
        if dest_path.lower().startswith(("gdrive://", "google-drive://", "https://drive.google.com/")):
            print(
                f"\n[Backup Images] Skipping local shutil sync for cloud Google Drive destination '{job['name']}' "
                f"({dest_path}). Sync via the AstroHomeSuite web console or mount Google Drive for Desktop (e.g. G:\\My Drive\\...)."
            )
            continue

        is_restore = job.get("mode") == "restore_from_archive"
        src_ok = dir_exists_on_disk(src_path)
        dst_ok = dir_exists_on_disk(dest_path)
        if not src_ok or not dst_ok:
            missing_msgs: list[str] = []
            if not src_ok:
                lbl = "Restore target" if is_restore else "Source"
                missing_msgs.append(f"{lbl} directory does not exist: {src_path or '(empty)'}")
            if not dst_ok:
                lbl = "Backup archive" if is_restore else "Destination"
                missing_msgs.append(f"{lbl} directory does not exist: {dest_path or '(empty)'}")
            msg = f"Backup '{job['name']}' cancelled: " + " | ".join(missing_msgs)
            warnings.append(msg)
            print(f"\n[Backup Images] CANCELLED '{job['name']}' (dry_run={dry_run})")
            for m_item in missing_msgs:
                print(f"  {m_item}")
            print("  Tip: Attach/create the folder, edit config.json, or run Browse-Paths-AstroHomeSuite.cmd (--browse).")
            continue

        print(f"\n[Backup Images] Running '{job['name']}' (dry_run={dry_run})")
        engine = IncrementalSyncEngine(
            mtime_tolerance_sec=job.get("mtime_tolerance_sec", 2.0),
            exclude_patterns=job.get("exclude_patterns", []),
            blacklist=job.get("blacklist", []),
        )
        try:
            if is_restore:
                stats = engine.restore_from_backup(
                    backup_dir=dest_path,
                    restore_target_dir=src_path,
                    dry_run=dry_run,
                )
            else:
                stats = engine.sync_incremental(
                    source_dir=src_path,
                    dest_dir=dest_path,
                    dry_run=dry_run,
                )
            print(
                f"  Scanned: {stats.files_scanned} | Copied: {stats.files_copied} | "
                f"Skipped: {stats.files_skipped} | Archived: {stats.files_archived} | "
                f"Failed: {stats.files_failed} | Elapsed Time: {format_precise_duration(stats.duration_seconds)}"
            )
            if stats.error_log_csv:
                print(f"  Failure Log CSV: {stats.error_log_csv}")
        except (FileNotFoundError, OSError, ValueError) as exc:
            msg = f"Backup '{job['name']}' error: {exc}"
            warnings.append(msg)
            print(f"  [WARNING] {msg}")
    return warnings


def run_wbpp_rebuilder(cfg: dict, dry_run: bool = False) -> list[str]:
    warnings: list[str] = []
    wbpp = cfg.get("wbpp_config", {})
    asiair_src = str(wbpp.get("asiair_source_root", ""))
    wbpp_out = str(wbpp.get("wbpp_output_root", ""))
    if not path_exists_on_disk(asiair_src):
        msg = f"WBPP Rebuilder: ASIAIR source folder not found ({asiair_src})"
        warnings.append(msg)
        print(f"\n[ASIAIR WBPP Block] SKIPPED (dry_run={dry_run})")
        print(f"  ASIAIR source directory does not exist on this PC: {asiair_src}")
        print("  Tip: Attach the drive or run Browse-Paths-AstroHomeSuite.cmd (--browse) to select your ASIAIR folder.")
        return warnings

    print(f"\n[ASIAIR WBPP Block] Scanning {asiair_src}")
    try:
        plan = build_wbpp_plan(
            asiair_source_root=asiair_src,
            wbpp_output_root=wbpp_out,
            default_object_override=wbpp.get("default_object_override", ""),
            map_bias_to_darkflat=wbpp.get("map_bias_to_darkflat", True),
        )
        print(f"  Planned frames: {len(plan)}")
        for item in plan[:5]:
            print(f"    -> {item.object_name}\\{item.frame_type}\\{item.filter_token}\\{item.exposure_token}")
        result = execute_wbpp_plan(plan, operation_mode=wbpp.get("operation_mode", "copy_preserve"), dry_run=dry_run)
        print(f"  Result: {result}")
    except (FileNotFoundError, OSError, ValueError) as exc:
        msg = f"WBPP Rebuilder error: {exc}"
        warnings.append(msg)
        print(f"  [WARNING] {msg}")
    return warnings


def run_dso_sync(cfg: dict, dry_run: bool = False) -> list[str]:
    warnings: list[str] = []
    dso_root = str(cfg.get("dso_library_root", ""))
    if not dso_root.strip():
        return ["AstroImages Library: No dso_library_root configured."]
    if dry_run and not path_exists_on_disk(dso_root):
        msg = f"AstroImages Library: Root directory not found ({dso_root})"
        warnings.append(msg)
        print(f"\n[AstroImages Library] SKIPPED (dry_run=True)")
        print(f"  Images root directory does not exist on this PC: {dso_root}")
        print("  Tip: Create/attach the folder or run Browse-Paths-AstroHomeSuite.cmd (--browse) to select your Images root.")
        return warnings

    print(f"\n[AstroImages Library] Scanning subdirectories (lights\\flats\\darks\\darkflats + .tif/.jpg) under {dso_root}")
    try:
        discovered = discover_dso_from_root(dso_root, cfg.get("dso_objects", []))
        if dry_run:
            print(f"  Dry-run preview: {len(discovered)} object(s) indexed under {dso_root}")
        else:
            res = sync_dso_library_to_disk(dso_root, discovered, preserve_existing_rotation=True)
            print(f"  Master index written: {to_display_path(res['master_index_csv'])} ({res['objects_written']} objects)")
        for obj in discovered:
            ct = obj.get("capture_totals", {})
            if ct.get("totalFrames", 0) > 0:
                print(
                    f"  - {obj['folder_name']}: Lights={ct['lights']['count']} ({ct['lights']['totalSeconds']}s), "
                    f"Flats={ct['flats']['count']} ({ct['flats']['totalSeconds']}s), "
                    f"Darks={ct['darks']['count']} ({ct['darks']['totalSeconds']}s), "
                    f"DarkFlats={ct['darkflats']['count']} ({ct['darkflats']['totalSeconds']}s)"
                )
    except (FileNotFoundError, OSError, ValueError) as exc:
        msg = f"AstroImages Library error: {exc}"
        warnings.append(msg)
        print(f"  [WARNING] {msg}")
    return warnings


def browse_windows_directory(prompt_title: str, initial_dir: str = "") -> str:
    """Open native Windows Explorer folder picker via tkinter or PowerShell WinForms fallback."""
    try:
        from tkinter import Tk, filedialog
        root = Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        chosen = filedialog.askdirectory(title=prompt_title, initialdir=initial_dir or None)
        root.destroy()
        return chosen.replace("/", "\\") if os.name == "nt" and chosen else chosen
    except Exception:
        if os.name == "nt":
            try:
                ps_script = (
                    "Add-Type -AssemblyName System.Windows.Forms; "
                    "$dlg = New-Object System.Windows.Forms.FolderBrowserDialog; "
                    "$dlg.Description = $env:ASTROHOMESUITE_BROWSE_TITLE; "
                    "if ($env:ASTROHOMESUITE_BROWSE_INIT -and (Test-Path -LiteralPath $env:ASTROHOMESUITE_BROWSE_INIT)) { "
                    "  $dlg.SelectedPath = $env:ASTROHOMESUITE_BROWSE_INIT "
                    "}; "
                    "$dlg.ShowNewFolderButton = $true; "
                    "if ($dlg.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { "
                    "  Write-Output $dlg.SelectedPath "
                    "}"
                )
                env = os.environ.copy()
                env["ASTROHOMESUITE_BROWSE_TITLE"] = str(prompt_title or "Select Folder")
                env["ASTROHOMESUITE_BROWSE_INIT"] = str(initial_dir or "")
                proc = subprocess.run(
                    ["powershell", "-NoProfile", "-STA", "-Command", ps_script],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=120,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    return proc.stdout.strip().splitlines()[-1].strip()
            except Exception:
                pass
        print(f"Explorer dialog unavailable; enter path manually:")
        return input(f"{prompt_title}: ").strip()


def interactive_browse_paths(cfg: dict) -> dict:
    """Let user pick Backup, ASIAIR/WBPP, and Images Root folders via Windows Explorer and save config.json."""
    for job in cfg.get("backup_jobs", []):
        print(f"\nConfiguring Backup Profile: {job['name']}")
        src = browse_windows_directory(f"Select Source Folder ({job['name']})", job.get("source_path", ""))
        if src:
            job["source_path"] = src
        curr_dst = str(job.get("destination_path", ""))
        if curr_dst.lower().startswith(("gdrive://", "google-drive://", "https://drive.google.com/")):
            print(f"  Keeping cloud Google Drive destination: {curr_dst}")
        else:
            dst = browse_windows_directory(f"Select Destination Folder ({job['name']})", curr_dst)
            if dst:
                job["destination_path"] = dst

    wbpp = cfg.get("wbpp_config", {})
    asiair_src = browse_windows_directory("Select ASIAIR Source Root", wbpp.get("asiair_source_root", ""))
    if asiair_src:
        wbpp["asiair_source_root"] = asiair_src
    wbpp_out = browse_windows_directory("Select WBPP Output Root", wbpp.get("wbpp_output_root", ""))
    if wbpp_out:
        wbpp["wbpp_output_root"] = wbpp_out

    dso_root = browse_windows_directory("Select Single AstroImages Library Root", cfg.get("dso_library_root", ""))
    if dso_root:
        cfg["dso_library_root"] = dso_root

    save_config(cfg)
    print(f"\nUpdated paths saved to {CONFIG_PATH}")
    return cfg


def main() -> int:
    parser = argparse.ArgumentParser(description="AstroHome Suite (AHS) Windows Backup, ASIAIR WBPP & AstroImages Library Suite")
    parser.add_argument("--task", choices=["all", "backup", "wbpp", "dso"], default="all")
    parser.add_argument("--dry-run", action="store_true", help="Preview file operations without modifying disk")
    parser.add_argument("--browse", action="store_true", help="Pick directories via native Windows Explorer before running")
    args = parser.parse_args()

    cfg = load_config()
    if args.browse:
        cfg = interactive_browse_paths(cfg)

    warnings: list[str] = []
    if args.task in ("all", "backup"):
        warnings.extend(run_backup_jobs(cfg, dry_run=args.dry_run))
    if args.task in ("all", "wbpp"):
        warnings.extend(run_wbpp_rebuilder(cfg, dry_run=args.dry_run))
    if args.task in ("all", "dso"):
        warnings.extend(run_dso_sync(cfg, dry_run=args.dry_run))

    if warnings:
        print(f"\n[Summary] Completed with {len(warnings)} skipped/missing path warning(s).")
        print("Run 'Browse-Paths-AstroHomeSuite.cmd' or 'astrohomesuite --browse --dry-run' to pick your local/NAS folders.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
