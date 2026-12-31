"""
desktop_gui.py — AstroHome Suite (AHS) Windows 11 Desktop GUI Server & Launcher (Zero-CMD Mode)
Starts a localhost-only HTTP UI server on 127.0.0.1 and opens a standalone desktop
application window via Microsoft Edge / Chrome --app mode (no CMD window required).
"""

from __future__ import annotations

import base64
import copy
import csv
import ctypes
import hmac
import http.server
import io
import json
import math
import mimetypes
import os
import re
import secrets
import shlex
import shutil
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
import zlib
from datetime import datetime
from typing import Any, Optional

from dso_library import (
    AUTO_FILES_DIR,
    DEFAULT_APERTURE_MM,
    DEFAULT_TELESCOPE,
    _is_zoom_filename,
    calculate_object_subfolder_times,
    compute_fov_arcmin,
    discover_dso_from_root,
    discover_new_dso_objects_only,
    enrich_dso_objects_with_wikipedia,
    ensure_object_root_thumbnail,
    ensure_object_root_zoom_jpg,
    fetch_wikipedia_object_description,
    find_object_root_thumbnail,
    find_object_root_zoom_jpg,
    format_capture_duration,
    generate_all_dso_zoom_files,
    generate_high_quality_zoom_jpeg,
    migrate_object_generated_files_to_auto_dir,
    normalize_default_aperture_mm,
    normalize_default_telescope,
    refresh_single_dso_object,
    review_dso_zoom_from_subdirs,
    sync_dso_library_to_disk,
)
from sync_engine import IncrementalSyncEngine
from wbpp_engine import (
    BIN_RE,
    GAIN_RE,
    build_wbpp_plan,
    detect_camera,
    detect_exposure_token,
    detect_filter_token,
    detect_frame_type,
    detect_object_name,
    detect_rotation_angle,
    execute_wbpp_plan,
)
from win_paths import normalize_win_path, to_display_path, to_windows_rel_path, validate_windows_path
from xisf_reader import decode_xisf_to_png_bytes, inspect_xisf_file, is_xisf_filename


def _resolve_xisf_disk_path(cfg: dict[str, Any], rel_val: str, path_val: str) -> tuple[str, int, str]:
    rel_clean = (rel_val or "").strip()
    path_clean = (path_val or "").strip()
    roots: list[str] = []
    if cfg.get("dso_library_root"):
        roots.append(str(cfg.get("dso_library_root")))
    for entry in cfg.get("dso_library_roots") or []:
        if isinstance(entry, dict) and entry.get("path"):
            roots.append(str(entry.get("path")))
    if rel_clean:
        segs = [s for s in rel_clean.replace("\\", "/").split("/") if s]
        if not segs or not is_xisf_filename(segs[-1]):
            return "", 403, "Only .xisf files are allowed."
        for r in roots:
            base = os.path.abspath(to_display_path(r))
            target = os.path.abspath(os.path.join(base, *segs))
            try:
                rel_chk = os.path.relpath(target, base)
            except ValueError:
                continue
            if rel_chk and not rel_chk.startswith("..") and not os.path.isabs(rel_chk):
                if os.path.isfile(target):
                    return target, 200, ""
        return "", 404, "XISF file not found inside configured library roots."
    if path_clean:
        if not is_xisf_filename(path_clean):
            return "", 400, "Only .xisf files can be inspected."
        target = os.path.abspath(to_display_path(path_clean))
        if not os.path.isfile(target):
            return "", 404, "XISF file not found on disk."
        return target, 200, ""
    return "", 400, "Provide a relative or absolute path to a .xisf file."


APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(APP_DIR, "config.json")
UI_HTML_PATH = os.path.join(APP_DIR, "desktop_ui.html")
ASSETS_IMAGES_DIR = os.path.join(APP_DIR, "assets", "images")
BACKUP_HISTORY_FILES_DIR = os.path.join(APP_DIR, "backup_history_files")
BACKUP_MOD_LOGS_FILE = os.path.join(APP_DIR, "backup_modification_logs.json")
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
PREFERRED_PORT = 47831

SESSION_TOKEN = "av-local-win11-session"
CONFIG_LOCK = threading.RLock()
TASK_LOCK = threading.Lock()
DESKTOP_LAUNCH_LOCK = threading.Lock()
DESKTOP_LAUNCH_TRACKER: dict[str, dict[str, Any]] = {}
BACKUP_PROGRESS_LOCK = threading.Lock()
BACKUP_CANCEL_EVENT = threading.Event()
BACKUP_PROGRESS: dict[str, Any] = {
    "active": False,
    "cancelling": False,
    "phase": "",
    "currentFile": "",
    "filesDone": 0,
    "filesTotal": 0,
    "bytesDone": 0,
    "bytesTotal": 0,
    "pct": 0.0,
    "elapsedSec": 0.0,
    "remainingSec": None,
    "throughputMbps": 0.0,
}
TIFF_CACHE_LOCK = threading.Lock()
TIFF_PREVIEW_CACHE: dict[tuple[str, int, bool], bytes] = {}
SHUTDOWN_TIMER: Optional[threading.Timer] = None
LAST_HEARTBEAT = time.monotonic()
HAS_SEEN_CLIENT = False
ACTIVE_REQUESTS = 0
ACTIVE_REQ_LOCK = threading.Lock()


VALID_DESKTOP_KINDS = {"internal_tab", "application", "url", "folder", "script", "file"}
VALID_DESKTOP_GLYPHS = {
    "app", "telescope", "camera", "aperture", "focus", "crosshair", "bahtinov", "filter_wheel", "eq_mount",
    "galaxy", "observatory", "orbit", "moon", "sun", "eclipse", "star", "sparkles", "satellite", "compass",
    "radar", "waypoints", "layers", "sliders", "contrast", "image", "images", "timer", "eye",
    "hard_drive", "folder", "globe", "terminal", "package", "book", "file",
}
VALID_DESKTOP_ACCENTS = {"amber", "cyan", "emerald", "blue", "rose", "slate"}
VALID_DESKTOP_WALLPAPERS = {"observatory_night", "starfield_grid", "andromeda_m31", "cygnus_ngc7000", "custom"}
DEFAULT_DESKTOP_WALLPAPER_OPACITY = 35


def sanitize_desktop_wallpaper_opacity(raw_val: Any) -> int:
    if raw_val is None or raw_val == "":
        return DEFAULT_DESKTOP_WALLPAPER_OPACITY
    try:
        return max(0, min(100, int(round(float(raw_val)))))
    except Exception:
        return DEFAULT_DESKTOP_WALLPAPER_OPACITY


def sanitize_custom_wallpaper_data_url(raw_val: Any) -> str:
    if not isinstance(raw_val, str):
        return ""
    trimmed = raw_val.strip()
    if not trimmed:
        return ""
    if re.fullmatch(r"/src/assets/images/[A-Za-z0-9_.-]+\.(?:jpg|jpeg|png|webp)", trimmed, flags=re.I):
        return trimmed
    if (
        re.fullmatch(r"data:image/(?:png|jpeg|jpg|webp|gif);base64,[A-Za-z0-9+/=]+", trimmed, flags=re.I)
        and len(trimmed) <= 2600000
    ):
        return trimmed
    return ""


def default_desktop_config(dso_library_root: str = "D:\\Images_Library_Root") -> dict[str, Any]:
    now_iso = datetime.now().isoformat(timespec="seconds")
    root_target = str(dso_library_root or "D:\\Images_Library_Root").replace("/", "\\")
    default_notes = "Session Plan Notes:\n- Check PHD2 calibration before meridian flip\n- Sync ASIAIR captures to NAS after dawn flats\n"
    shortcuts = [
            {
                "id": "desk-backup",
                "name": "Backup Images",
                "kind": "internal_tab",
                "target": "backup",
                "description": "Open incremental shutil.copy2 backup & restore console",
                "glyph": "hard_drive",
                "accent": "amber",
                "col": 0,
                "row": 0,
                "pinnedToStart": True,
                "launchCount": 0,
                "lastLaunchedAt": None,
                "createdAt": now_iso,
                "updatedAt": now_iso,
            },
            {
                "id": "desk-dso-lib",
                "name": "AstroImages Library",
                "kind": "internal_tab",
                "target": "dso",
                "description": "Browse Deep Sky Object catalog & FITS metadata",
                "glyph": "images",
                "accent": "cyan",
                "col": 0,
                "row": 1,
                "pinnedToStart": True,
                "launchCount": 0,
                "lastLaunchedAt": None,
                "createdAt": now_iso,
                "updatedAt": now_iso,
            },
            {
                "id": "desk-config",
                "name": "Configuration",
                "kind": "internal_tab",
                "target": "config",
                "description": "Manage default backup folders and AstroImages Library root",
                "glyph": "package",
                "accent": "emerald",
                "col": 0,
                "row": 2,
                "pinnedToStart": True,
                "launchCount": 0,
                "lastLaunchedAt": None,
                "createdAt": now_iso,
                "updatedAt": now_iso,
            },
            {
                "id": "desk-help",
                "name": "Help & Manual",
                "kind": "internal_tab",
                "target": "help",
                "description": "Operational manual for sync & image library",
                "glyph": "book",
                "accent": "emerald",
                "col": 0,
                "row": 3,
                "pinnedToStart": False,
                "launchCount": 0,
                "lastLaunchedAt": None,
                "createdAt": now_iso,
                "updatedAt": now_iso,
            },
            {
                "id": "desk-pixinsight",
                "name": "PixInsight",
                "kind": "application",
                "target": "C:\\Program Files\\PixInsight\\bin\\PixInsight.exe",
                "description": "Launch PixInsight for WBPP calibration & stacking",
                "glyph": "layers",
                "accent": "amber",
                "customIconDataUrl": "/src/assets/images/astro_icon_nebula_1796661545931.jpg",
                "col": 1,
                "row": 0,
                "pinnedToStart": True,
                "launchCount": 0,
                "lastLaunchedAt": None,
                "createdAt": now_iso,
                "updatedAt": now_iso,
            },
            {
                "id": "desk-nina",
                "name": "N.I.N.A.",
                "kind": "application",
                "target": "C:\\Program Files\\N.I.N.A. - Nighttime Imaging N Astronomy\\NINA.exe",
                "description": "Nighttime Imaging N Astronomy acquisition suite",
                "glyph": "telescope",
                "accent": "cyan",
                "customIconDataUrl": "/src/assets/images/astro_icon_telescope_1796661538729.jpg",
                "col": 1,
                "row": 1,
                "pinnedToStart": True,
                "launchCount": 0,
                "lastLaunchedAt": None,
                "createdAt": now_iso,
                "updatedAt": now_iso,
            },
            {
                "id": "desk-phd2",
                "name": "PHD2 Guiding",
                "kind": "application",
                "target": "C:\\Program Files (x86)\\PHDGuiding2\\phd2.exe",
                "description": "Push Here Dummy autoguiding software",
                "glyph": "crosshair",
                "accent": "blue",
                "customIconDataUrl": "/src/assets/images/astro_icon_bahtinov_1796661538963.jpg",
                "col": 1,
                "row": 2,
                "pinnedToStart": False,
                "launchCount": 0,
                "lastLaunchedAt": None,
                "createdAt": now_iso,
                "updatedAt": now_iso,
            },
            {
                "id": "desk-images-root",
                "name": "Images Root Folder",
                "kind": "folder",
                "target": root_target,
                "description": "Open active AstroImages Library root directory",
                "glyph": "folder",
                "accent": "amber",
                "col": 2,
                "row": 0,
                "pinnedToStart": True,
                "launchCount": 0,
                "lastLaunchedAt": None,
                "createdAt": now_iso,
                "updatedAt": now_iso,
            },
            {
                "id": "desk-stellarium",
                "name": "Stellarium Web",
                "kind": "url",
                "target": "https://stellarium-web.org",
                "description": "Online planetarium & target framing planner",
                "glyph": "orbit",
                "accent": "cyan",
                "customIconDataUrl": "/src/assets/images/astro_icon_planetarium_1796661542495.jpg",
                "col": 2,
                "row": 1,
                "pinnedToStart": True,
                "launchCount": 0,
                "lastLaunchedAt": None,
                "createdAt": now_iso,
                "updatedAt": now_iso,
            },
            {
                "id": "desk-astrometry",
                "name": "Astrometry.net",
                "kind": "url",
                "target": "https://nova.astrometry.net",
                "description": "Plate-solving calibration portal",
                "glyph": "radar",
                "accent": "blue",
                "col": 2,
                "row": 2,
                "pinnedToStart": False,
                "launchCount": 0,
                "lastLaunchedAt": None,
                "createdAt": now_iso,
                "updatedAt": now_iso,
            },
        ]
    primary_page = {
        "id": "desktop-1",
        "name": "Desktop 1",
        "wallpaper": "observatory_night",
        "wallpaperOpacity": DEFAULT_DESKTOP_WALLPAPER_OPACITY,
        "iconSize": "standard",
        "snapToGrid": True,
        "showGridGuides": False,
        "locked": True,
        "notes": default_notes,
        "shortcuts": shortcuts,
    }
    return {
        "wallpaper": primary_page["wallpaper"],
        "wallpaperOpacity": primary_page["wallpaperOpacity"],
        "iconSize": primary_page["iconSize"],
        "snapToGrid": primary_page["snapToGrid"],
        "showGridGuides": primary_page["showGridGuides"],
        "locked": primary_page["locked"],
        "dockOpen": True,
        "notes": primary_page["notes"],
        "shortcuts": primary_page["shortcuts"],
        "activeDesktopId": primary_page["id"],
        "desktops": [primary_page],
    }


def sanitize_desktop_shortcut(raw: dict[str, Any], fallback_col: int = 0, fallback_row: int = 0) -> dict[str, Any]:
    now_iso = datetime.now().isoformat(timespec="seconds")
    kind = str(raw.get("kind") or "application").strip()
    if kind not in VALID_DESKTOP_KINDS:
        kind = "application"
    default_glyph_map = {"url": "globe", "folder": "folder", "script": "terminal", "file": "file"}
    glyph = str(raw.get("glyph") or "").strip()
    if glyph not in VALID_DESKTOP_GLYPHS:
        glyph = default_glyph_map.get(kind, "app")
    accent = str(raw.get("accent") or "cyan").strip()
    if accent not in VALID_DESKTOP_ACCENTS:
        accent = "cyan"
    name = (str(raw.get("name") or "New Shortcut").strip()[:80]) or "New Shortcut"
    target = str(raw.get("target") or "").strip()[:1024]
    raw_icon = str(raw.get("customIconDataUrl") or "").strip()
    is_bundled = bool(re.fullmatch(r"/src/assets/images/[A-Za-z0-9_.-]+\.(?:jpg|jpeg|png|webp)", raw_icon, flags=re.I))
    is_data = bool(
        re.fullmatch(r"data:image/(?:png|jpeg|jpg|webp|gif|svg\+xml);base64,[A-Za-z0-9+/=]+", raw_icon, flags=re.I)
        and len(raw_icon) <= 260000
    )
    try:
        col_val = max(0, min(24, int(raw.get("col") if raw.get("col") is not None else fallback_col)))
    except Exception:
        col_val = fallback_col
    try:
        row_val = max(0, min(24, int(raw.get("row") if raw.get("row") is not None else fallback_row)))
    except Exception:
        row_val = fallback_row
    try:
        launch_count = max(0, int(raw.get("launchCount") or 0))
    except Exception:
        launch_count = 0

    item: dict[str, Any] = {
        "id": str(raw.get("id") or "").strip() or f"desk-{int(time.time() * 1000)}-{secrets.randbelow(9000) + 1000}",
        "name": name,
        "kind": kind,
        "target": target,
        "glyph": glyph,
        "accent": accent,
        "col": col_val,
        "row": row_val,
        "pinnedToStart": bool(raw.get("pinnedToStart")),
        "launchCount": launch_count,
        "lastLaunchedAt": raw.get("lastLaunchedAt") if isinstance(raw.get("lastLaunchedAt"), str) else None,
        "createdAt": raw.get("createdAt") if isinstance(raw.get("createdAt"), str) and raw.get("createdAt") else now_iso,
        "updatedAt": raw.get("updatedAt") if isinstance(raw.get("updatedAt"), str) and raw.get("updatedAt") else now_iso,
    }
    if raw.get("arguments"):
        item["arguments"] = str(raw.get("arguments")).strip()[:512]
    if raw.get("workingDir"):
        item["workingDir"] = str(raw.get("workingDir")).strip()[:512]
    if raw.get("description"):
        item["description"] = str(raw.get("description")).strip()[:240]
    if is_bundled or is_data:
        item["customIconDataUrl"] = raw_icon
    return item


DEFAULT_DESKTOP_NOTES = "Session Plan Notes:\n- Check PHD2 calibration before meridian flip\n- Sync ASIAIR captures to NAS after dawn flats\n"


def sanitize_desktop_page(raw: dict[str, Any], fallback_idx: int = 0) -> dict[str, Any]:
    page_id = str(raw.get("id") or "").strip() or f"desktop-{fallback_idx + 1}"
    name = (str(raw.get("name") or f"Desktop {fallback_idx + 1}").strip()[:48]) or f"Desktop {fallback_idx + 1}"
    wallpaper = str(raw.get("wallpaper") or "observatory_night")
    if wallpaper not in VALID_DESKTOP_WALLPAPERS:
        wallpaper = "observatory_night"
    custom_wp = sanitize_custom_wallpaper_data_url(raw.get("customWallpaperDataUrl"))
    custom_label = str(raw.get("customWallpaperLabel") or "").strip()[:80]
    wp_opacity = sanitize_desktop_wallpaper_opacity(raw.get("wallpaperOpacity"))
    icon_size = str(raw.get("iconSize") or "standard")
    if icon_size not in ("compact", "standard", "large"):
        icon_size = "standard"
    seen_ids: set[str] = set()
    cleaned_shortcuts: list[dict[str, Any]] = []
    for idx, raw_item in enumerate(raw.get("shortcuts") or []):
        if not isinstance(raw_item, dict):
            continue
        clean = sanitize_desktop_shortcut(raw_item, idx // 6, idx % 6)
        if clean["id"] in seen_ids:
            clean["id"] = f"{clean['id']}-{idx}"
        seen_ids.add(clean["id"])
        cleaned_shortcuts.append(clean)
    locked = raw.get("locked") if isinstance(raw.get("locked"), bool) else True
    raw_notes = raw.get("notes")
    notes = str(raw_notes)[:50000] if isinstance(raw_notes, str) else DEFAULT_DESKTOP_NOTES
    page_obj: dict[str, Any] = {
        "id": page_id,
        "name": name,
        "wallpaper": wallpaper,
        "wallpaperOpacity": wp_opacity,
        "iconSize": icon_size,
        "snapToGrid": raw.get("snapToGrid") is not False,
        "showGridGuides": bool(raw.get("showGridGuides")),
        "locked": locked,
        "notes": notes,
        "shortcuts": cleaned_shortcuts,
    }
    if custom_wp:
        page_obj["customWallpaperDataUrl"] = custom_wp
        if custom_label:
            page_obj["customWallpaperLabel"] = custom_label
    return page_obj


def get_active_desktop_page(desk: dict[str, Any]) -> dict[str, Any]:
    pages = desk.get("desktops") if isinstance(desk.get("desktops"), list) else []
    active_id = str(desk.get("activeDesktopId") or "")
    for p in pages:
        if isinstance(p, dict) and str(p.get("id") or "") == active_id:
            return p
    if pages and isinstance(pages[0], dict):
        return pages[0]
    return sanitize_desktop_page(desk, 0)


def normalize_desktop_config(cfg: dict[str, Any]) -> None:
    dso_root = str(cfg.get("dso_library_root") or "D:\\Images_Library_Root")
    raw_desk = cfg.get("desktop")
    if not isinstance(raw_desk, dict) or (
        not isinstance(raw_desk.get("shortcuts"), list) and not isinstance(raw_desk.get("desktops"), list)
    ):
        cfg["desktop"] = default_desktop_config(dso_root)
        return
    dock_open = raw_desk.get("dockOpen") if isinstance(raw_desk.get("dockOpen"), bool) else True
    raw_pages = raw_desk.get("desktops")
    if not isinstance(raw_pages, list) or len(raw_pages) == 0:
        raw_pages = [
            {
                "id": "desktop-1",
                "name": "Desktop 1",
                "wallpaper": raw_desk.get("wallpaper"),
                "customWallpaperDataUrl": raw_desk.get("customWallpaperDataUrl"),
                "customWallpaperLabel": raw_desk.get("customWallpaperLabel"),
                "wallpaperOpacity": raw_desk.get("wallpaperOpacity"),
                "iconSize": raw_desk.get("iconSize"),
                "snapToGrid": raw_desk.get("snapToGrid"),
                "showGridGuides": raw_desk.get("showGridGuides"),
                "locked": raw_desk.get("locked"),
                "notes": raw_desk.get("notes"),
                "shortcuts": raw_desk.get("shortcuts") or [],
            }
        ]
    seen_page_ids: set[str] = set()
    desktops: list[dict[str, Any]] = []
    for idx, rp in enumerate(raw_pages):
        if not isinstance(rp, dict):
            continue
        p = sanitize_desktop_page(rp, idx)
        if p["id"] in seen_page_ids:
            p["id"] = f"{p['id']}-{idx + 1}"
        seen_page_ids.add(p["id"])
        desktops.append(p)
    if not desktops:
        cfg["desktop"] = default_desktop_config(dso_root)
        return
    active_id = str(raw_desk.get("activeDesktopId") or "")
    active_page = next((p for p in desktops if p["id"] == active_id), desktops[0])
    desk_out: dict[str, Any] = {
        "wallpaper": active_page["wallpaper"],
        "wallpaperOpacity": sanitize_desktop_wallpaper_opacity(active_page.get("wallpaperOpacity")),
        "iconSize": active_page["iconSize"],
        "snapToGrid": active_page["snapToGrid"],
        "showGridGuides": active_page["showGridGuides"],
        "locked": active_page["locked"],
        "dockOpen": dock_open,
        "notes": active_page["notes"],
        "shortcuts": active_page["shortcuts"],
        "activeDesktopId": active_page["id"],
        "desktops": desktops,
    }
    if active_page.get("customWallpaperDataUrl"):
        desk_out["customWallpaperDataUrl"] = active_page["customWallpaperDataUrl"]
        if active_page.get("customWallpaperLabel"):
            desk_out["customWallpaperLabel"] = active_page["customWallpaperLabel"]
    cfg["desktop"] = desk_out


VALID_STICKY_NOTE_SECTIONS = {"desktop", "dso", "planner", "backup", "motion"}
VALID_STICKY_NOTE_COLORS = {"amber", "cyan", "emerald", "rose", "violet", "orange"}


def sanitize_sticky_notes(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    seen: set[str] = set()
    now_iso = datetime.now().isoformat(timespec="seconds")
    out: list[dict[str, Any]] = []

    def _clamp_int(val: Any, fallback: int, lo: int, hi: int) -> int:
        try:
            n = int(round(float(val)))
        except Exception:
            return fallback
        return max(lo, min(hi, n))

    for idx, item in enumerate(raw):
        if len(out) >= 200:
            break
        if not isinstance(item, dict):
            continue
        sec = str(item.get("section") or "").strip().lower()
        if sec not in VALID_STICKY_NOTE_SECTIONS:
            continue
        col = str(item.get("color") or "amber").strip().lower()
        if col not in VALID_STICKY_NOTE_COLORS:
            col = "amber"
        nid = str(item.get("id") or "").strip()[:80]
        if not nid or nid in seen:
            nid = f"note-{int(time.time() * 1000)}-{idx}"
        seen.add(nid)
        created = str(item.get("createdAt") or "").strip() or now_iso
        updated = str(item.get("updatedAt") or "").strip() or now_iso
        out.append({
            "id": nid,
            "section": sec,
            "color": col,
            "title": str(item.get("title") or "")[:120],
            "content": str(item.get("content") or "")[:10000],
            "x": _clamp_int(item.get("x"), 80 + (idx % 6) * 28, 0, 4000),
            "y": _clamp_int(item.get("y"), 90 + (idx % 6) * 28, 56, 3000),
            "width": _clamp_int(item.get("width"), 270, 200, 620),
            "height": _clamp_int(item.get("height"), 210, 140, 620),
            "minimized": bool(item.get("minimized", False)),
            "zIndex": _clamp_int(item.get("zIndex"), idx + 1, 1, 100000),
            "createdAt": created,
            "updatedAt": updated,
        })
    return out


VALID_APP_SKINS = (
    "observatory_dark",
    "night_vision_red",
    "deep_space_oled",
    "nordic_slate",
    "daylight_light",
    "nebula_violet",
)


def sanitize_app_skin(raw: Any) -> str:
    val = str(raw or "").strip()
    return val if val in VALID_APP_SKINS else "observatory_dark"


def sanitize_left_menu_color_mode(raw: Any) -> str:
    return "single" if str(raw or "").strip().lower() == "single" else "multi"


def sanitize_hex_color(raw: Any, fallback: str = "#f59e0b") -> str:
    s = str(raw or "").strip()
    if len(s) == 7 and s.startswith("#"):
        try:
            int(s[1:], 16)
            return s.lower()
        except ValueError:
            pass
    if len(s) == 4 and s.startswith("#"):
        try:
            int(s[1:], 16)
            return ("#" + s[1] * 2 + s[2] * 2 + s[3] * 2).lower()
        except ValueError:
            pass
    return fallback


def default_config() -> dict[str, Any]:
    return {
        "version": "2.0.0",
        "initial_config_completed": False,
        "maximize_on_startup": False,
        "app_skin": "observatory_dark",
        "left_menu_color_mode": "multi",
        "left_menu_single_color": "#f59e0b",
        "sticky_notes": [],
        "default_backup_source": "D:\\ASIAIR_Captures",
        "default_backup_destination": "E:\\Astrophotography_Backup",
        "default_backup_destination_type": "local_directory",
        "dso_library_root": "D:\\Images_Library_Root",
        "dso_library_root_type": "local_directory",
        "dso_library_roots": [
            {
                "id": "dso-root-1",
                "path": "D:\\Images_Library_Root",
                "type": "local_directory",
            }
        ],
        "active_dso_root_id": "dso-root-1",
        "backup_jobs": [],
        "backup_history": [],
        "wbpp_config": {
            "asiair_source_root": "",
            "wbpp_output_root": "",
            "operation_mode": "copy_preserve",
            "default_object_override": "",
            "map_bias_to_darkflat": True,
            "group_shared_calibrations_by_temp_gain": True,
            "last_organized_at": None,
            "sample_files": [],
        },
        "dso_objects": [],
        "last_backup_paths": {},
        "equipment_catalog": {
            "mounts": list(SP_DEFAULT_MOUNTS),
            "telescopes": ["Askar FRA500 Quintuplet APO", "William Optics RedCat 71 WIFD", "SVBONY SV503 102ED"],
            "cameras": ["ZWO ASI2600MM Pro", "ZWO ASI2600MC Pro", "ZWO ASI533MC Pro", "ZWO ASI178MC"],
        },
        "desktop": default_desktop_config("D:\\Images_Library_Root"),
        "dso_ui_prefs": {
            "objects_per_page": 10,
            "current_page": 1,
            "sort_by": "name_asc",
            "category_tab": "All",
            "type_filter": "All",
            "search_query": "",
            "updated_at": "",
        },
        "dso_changes": [],
        "dso_auto_search_cache": None,
        "activity_logs": [],
    }


def _dso_root_key(raw_path: str) -> str:
    p = str(raw_path or "").strip().replace("/", "\\")
    if not p:
        return ""
    if re.match(r"^[A-Za-z]:\\?$", p):
        return p[0].lower() + ":\\"
    return p.rstrip("\\/").lower()


def normalize_dso_roots(cfg: dict[str, Any]) -> None:
    has_list_key = "dso_library_roots" in cfg and isinstance(cfg.get("dso_library_roots"), list)
    raw_list = cfg.get("dso_library_roots") if has_list_key else []
    cleaned: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for idx, item in enumerate(raw_list or []):
        if not isinstance(item, dict):
            continue
        rpath = str(item.get("path") or "").strip()
        rkey = _dso_root_key(rpath)
        if not rpath or not rkey or rkey in seen_keys:
            continue
        seen_keys.add(rkey)
        rid = str(item.get("id") or f"dso-root-{idx + 1}").strip() or f"dso-root-{idx + 1}"
        rtype = str(item.get("type") or "local_directory").strip() or "local_directory"
        entry: dict[str, Any] = {"id": rid, "path": rpath, "type": rtype}
        if item.get("added_at"):
            entry["added_at"] = item["added_at"]
        if item.get("last_scanned_at"):
            entry["last_scanned_at"] = item["last_scanned_at"]
        cleaned.append(entry)

    cur_root = str(cfg.get("dso_library_root") or "").strip()
    cur_key = _dso_root_key(cur_root)
    cur_type = str(cfg.get("dso_library_root_type") or "local_directory").strip() or "local_directory"
    if not cleaned and cur_root and cur_key:
        cleaned.append({"id": "dso-root-1", "path": cur_root, "type": cur_type})
    elif cur_root and cur_key and cur_key not in seen_keys and not has_list_key:
        cleaned.insert(0, {"id": "dso-root-1", "path": cur_root, "type": cur_type})

    cfg["dso_library_roots"] = cleaned
    if cleaned:
        active_id = str(cfg.get("active_dso_root_id") or "").strip()
        active_entry = next((r for r in cleaned if r["id"] == active_id), None)
        if not active_entry and cur_key:
            active_entry = next((r for r in cleaned if _dso_root_key(r["path"]) == cur_key), None)
        if not active_entry:
            active_entry = cleaned[0]
        cfg["active_dso_root_id"] = active_entry["id"]
        cfg["dso_library_root"] = active_entry["path"]
        cfg["dso_library_root_type"] = active_entry.get("type") or "local_directory"
    else:
        cfg["active_dso_root_id"] = ""
        cfg["dso_library_root"] = ""


def upsert_dso_root(cfg: dict[str, Any], raw_path: str, raw_type: str = "", activate: bool = True) -> Optional[dict[str, Any]]:
    normalize_dso_roots(cfg)
    clean_path = str(raw_path or "").strip()
    rkey = _dso_root_key(clean_path)
    if not clean_path or not rkey:
        return None
    roots = cfg.setdefault("dso_library_roots", [])
    existing = next((r for r in roots if _dso_root_key(r["path"]) == rkey), None)
    rtype = str(raw_type or "").strip() or (existing.get("type") if existing else "") or "local_directory"
    if existing:
        existing["path"] = clean_path
        existing["type"] = rtype
        target = existing
    else:
        target = {
            "id": f"dso-root-{int(time.time() * 1000)}-{len(roots) + 1}",
            "path": clean_path,
            "type": rtype,
            "added_at": datetime.now().isoformat(timespec="seconds"),
        }
        roots.append(target)
    if activate:
        cfg["active_dso_root_id"] = target["id"]
        cfg["dso_library_root"] = target["path"]
        cfg["dso_library_root_type"] = target["type"]
    return target


def update_dso_root_by_id(cfg: dict[str, Any], root_id: str, raw_path: str, raw_type: str = "") -> tuple[Optional[dict[str, Any]], str]:
    normalize_dso_roots(cfg)
    roots = cfg.setdefault("dso_library_roots", [])
    target = next((r for r in roots if r["id"] == root_id), None)
    if not target:
        return None, "Root path entry not found."
    clean_path = str(raw_path or "").strip()
    rkey = _dso_root_key(clean_path)
    if not clean_path or not rkey:
        return None, "Absolute Root Path cannot be empty."
    dup = next((r for r in roots if r["id"] != root_id and _dso_root_key(r["path"]) == rkey), None)
    if dup:
        return None, f"Root path '{clean_path}' is already saved in your library list."
    target["path"] = clean_path
    if str(raw_type or "").strip():
        target["type"] = str(raw_type).strip()
    if cfg.get("active_dso_root_id") == target["id"]:
        cfg["dso_library_root"] = target["path"]
        cfg["dso_library_root_type"] = target.get("type") or "local_directory"
    return target, ""


def activate_dso_root_by_id(cfg: dict[str, Any], root_id: str) -> Optional[dict[str, Any]]:
    normalize_dso_roots(cfg)
    roots = cfg.setdefault("dso_library_roots", [])
    target = next((r for r in roots if r["id"] == root_id), None)
    if not target:
        return None
    cfg["active_dso_root_id"] = target["id"]
    cfg["dso_library_root"] = target["path"]
    cfg["dso_library_root_type"] = target.get("type") or "local_directory"
    return target


def delete_dso_root_by_id(cfg: dict[str, Any], root_id: str) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    normalize_dso_roots(cfg)
    roots = cfg.setdefault("dso_library_roots", [])
    idx = next((i for i, r in enumerate(roots) if r["id"] == root_id), -1)
    if idx < 0:
        return None, None
    if len(roots) <= 1:
        return None, "At least one root path must remain defined. Modify it instead of deleting."
    removed = roots.pop(idx)
    if roots:
        if cfg.get("active_dso_root_id") == removed["id"]:
            next_entry = roots[min(idx, len(roots) - 1)]
            cfg["active_dso_root_id"] = next_entry["id"]
            cfg["dso_library_root"] = next_entry["path"]
            cfg["dso_library_root_type"] = next_entry.get("type") or "local_directory"
    else:
        cfg["active_dso_root_id"] = ""
        cfg["dso_library_root"] = ""
        cfg["dso_library_root_type"] = "local_directory"
    return removed, None



SP_DEFAULT_MOUNTS: list[str] = json.loads("[\"ZWO AM5\",\"ZWO AM5N\",\"ZWO AM3\",\"Sky-Watcher EQ6-R Pro\",\"Sky-Watcher HEQ5 Pro\",\"Sky-Watcher AZ-EQ6 Pro\",\"Sky-Watcher AZ-EQ5 GT\",\"Sky-Watcher EQ8-R Pro\",\"Sky-Watcher EQ8-Rh Pro\",\"Sky-Watcher Wave 150i\",\"Sky-Watcher Wave 100i\",\"Sky-Watcher CQ350 Pro\",\"Sky-Watcher EQM-35 Pro\",\"Sky-Watcher EQ5 Pro SynScan\",\"Sky-Watcher EQ3 Pro SynScan\",\"Sky-Watcher Star Adventurer GTi\",\"Sky-Watcher Star Adventurer 2i Pro\",\"iOptron CEM26\",\"iOptron CEM40\",\"iOptron CEM70\",\"iOptron CEM70G\",\"iOptron CEM120\",\"iOptron GEM28\",\"iOptron GEM45\",\"iOptron HEM15\",\"iOptron HEM27\",\"iOptron HEM44\",\"iOptron HAE29\",\"iOptron HAE43\",\"iOptron HAE69\",\"iOptron SkyGuider Pro\",\"Celestron Advanced VX (AVX)\",\"Celestron CGEM II\",\"Celestron CGX\",\"Celestron CGX-L\",\"RainbowAstro RST-135\",\"RainbowAstro RST-135E\",\"RainbowAstro RST-300\",\"Pegasus Astro NYX-101\",\"Pegasus Astro NYX-88\",\"WarpAstron WD-20\",\"WarpAstron WD-17\",\"Proxisky UMi 17\",\"Proxisky UMi 17 Lite\",\"Proxisky Ragdoll 17\",\"Proxisky Ragdoll 20\",\"Losmandy G11G\",\"Losmandy GM811G\",\"Losmandy GM8G\",\"Astro-Physics Mach2GTO\",\"Astro-Physics 1100GTO\",\"Astro-Physics 1600GTO\",\"Software Bisque Paramount MYT\",\"Software Bisque Paramount MX+\",\"Software Bisque Paramount ME II\",\"10Micron GM1000 HPS\",\"10Micron GM2000 HPS II\",\"Takahashi EM-200 Temma 2M\",\"Takahashi EM-400 Temma 2M\",\"Avalon Linear Fast Reverse\",\"Avalon M-Uno\",\"Planewave L-350\",\"Vixen SXD2\",\"Vixen SXP2\",\"Fornax Mounts LighTrack II\"]")
SP_DEFAULT_TELESCOPES: list[dict[str, Any]] = json.loads("[{\"id\":\"tel-askar-fra500\",\"name\":\"Askar FRA500 Quintuplet APO\",\"apertureMm\":90,\"focalLengthMm\":500,\"reducerFactor\":1,\"notes\":\"90mm f/5.6 Petzval Quintuplet\"},{\"id\":\"tel-wo-redcat51\",\"name\":\"Askar FRA500 + 0.7x Reducer\",\"apertureMm\":90,\"focalLengthMm\":500,\"reducerFactor\":0.7,\"notes\":\"90mm f/3.9 reduced astrograph\"},{\"id\":\"tel-askar-fra300-pro\",\"name\":\"Askar FRA300 Pro\",\"apertureMm\":60,\"focalLengthMm\":300,\"reducerFactor\":1,\"notes\":\"60mm f/5 Petzval Quintuplet\"},{\"id\":\"tel-askar-fra400-quintuplet\",\"name\":\"Askar FRA400 Quintuplet\",\"apertureMm\":72,\"focalLengthMm\":400,\"reducerFactor\":1,\"notes\":\"72mm f/5.6 Petzval Quintuplet\"},{\"id\":\"tel-askar-fra600-quintuplet\",\"name\":\"Askar FRA600 Quintuplet\",\"apertureMm\":108,\"focalLengthMm\":600,\"reducerFactor\":1,\"notes\":\"108mm f/5.6 Petzval Quintuplet\"},{\"id\":\"tel-askar-sqa55-petzval\",\"name\":\"Askar SQA55 Petzval\",\"apertureMm\":55,\"focalLengthMm\":264,\"reducerFactor\":1,\"notes\":\"55mm f/4.8 flat-field Petzval\"},{\"id\":\"tel-askar-sqa85-petzval\",\"name\":\"Askar SQA85 Petzval\",\"apertureMm\":85,\"focalLengthMm\":408,\"reducerFactor\":1,\"notes\":\"85mm f/4.8 flat-field Petzval\"},{\"id\":\"tel-askar-sqa106-petzval\",\"name\":\"Askar SQA106 Petzval\",\"apertureMm\":106,\"focalLengthMm\":509,\"reducerFactor\":1,\"notes\":\"106mm f/4.8 full-frame Petzval\"},{\"id\":\"tel-askar-71f-flat-field\",\"name\":\"Askar 71F Flat-Field\",\"apertureMm\":71,\"focalLengthMm\":490,\"reducerFactor\":1,\"notes\":\"71mm f/6.9 quadruplet\"},{\"id\":\"tel-askar-103apo-0-8x\",\"name\":\"Askar 103APO (0.8x)\",\"apertureMm\":103,\"focalLengthMm\":700,\"reducerFactor\":0.8,\"notes\":\"103mm f/5.4 reduced triplet\"},{\"id\":\"tel-askar-107phq-flatfield\",\"name\":\"Askar 107PHQ Flatfield\",\"apertureMm\":107,\"focalLengthMm\":749,\"reducerFactor\":1,\"notes\":\"107mm f/7 quadruplet astrograph\"},{\"id\":\"tel-askar-120apo-0-8x\",\"name\":\"Askar 120APO (0.8x)\",\"apertureMm\":120,\"focalLengthMm\":840,\"reducerFactor\":0.8,\"notes\":\"120mm f/5.6 triplet APO\"},{\"id\":\"tel-askar-130phq-flatfield\",\"name\":\"Askar 130PHQ Flatfield\",\"apertureMm\":130,\"focalLengthMm\":1000,\"reducerFactor\":1,\"notes\":\"130mm f/7.7 quadruplet\"},{\"id\":\"tel-askar-140apo-0-8x\",\"name\":\"Askar 140APO (0.8x)\",\"apertureMm\":140,\"focalLengthMm\":980,\"reducerFactor\":0.8,\"notes\":\"140mm f/5.6 triplet APO\"},{\"id\":\"tel-askar-151phq-flatfield\",\"name\":\"Askar 151PHQ Flatfield\",\"apertureMm\":151,\"focalLengthMm\":1057,\"reducerFactor\":1,\"notes\":\"151mm f/7 quadruplet\"},{\"id\":\"tel-william-optics-redcat-51\",\"name\":\"William Optics RedCat 51\",\"apertureMm\":51,\"focalLengthMm\":250,\"reducerFactor\":1,\"notes\":\"51mm f/4.9 Petzval widefield\"},{\"id\":\"tel-william-optics-redcat-61-wifd\",\"name\":\"William Optics RedCat 61 WIFD\",\"apertureMm\":61,\"focalLengthMm\":300,\"reducerFactor\":1,\"notes\":\"61mm f/4.9 Petzval\"},{\"id\":\"tel-william-optics-redcat-71-wifd\",\"name\":\"William Optics RedCat 71 WIFD\",\"apertureMm\":71,\"focalLengthMm\":350,\"reducerFactor\":1,\"notes\":\"71mm f/4.9 Petzval\"},{\"id\":\"tel-william-optics-redcat-91-wifd\",\"name\":\"William Optics RedCat 91 WIFD\",\"apertureMm\":91,\"focalLengthMm\":448,\"reducerFactor\":1,\"notes\":\"91mm f/4.9 full-frame Petzval\"},{\"id\":\"tel-william-optics-pleiades-68\",\"name\":\"William Optics Pleiades 68\",\"apertureMm\":68,\"focalLengthMm\":260,\"reducerFactor\":1,\"notes\":\"68mm f/3.8 fast astrograph\"},{\"id\":\"tel-william-optics-gran-turismo-71-0-8x\",\"name\":\"William Optics Gran Turismo 71 (0.8x)\",\"apertureMm\":71,\"focalLengthMm\":420,\"reducerFactor\":0.8,\"notes\":\"71mm f/4.7 triplet\"},{\"id\":\"tel-william-optics-gran-turismo-81-0-8x\",\"name\":\"William Optics Gran Turismo 81 (0.8x)\",\"apertureMm\":81,\"focalLengthMm\":478,\"reducerFactor\":0.8,\"notes\":\"81mm f/4.7 triplet\"},{\"id\":\"tel-william-optics-fluorostar-91-0-8x\",\"name\":\"William Optics Fluorostar 91 (0.8x)\",\"apertureMm\":91,\"focalLengthMm\":540,\"reducerFactor\":0.8,\"notes\":\"91mm f/4.7 triplet APO\"},{\"id\":\"tel-william-optics-fluorostar-120-0-8x\",\"name\":\"William Optics Fluorostar 120 (0.8x)\",\"apertureMm\":120,\"focalLengthMm\":780,\"reducerFactor\":0.8,\"notes\":\"120mm f/5.2 triplet APO\"},{\"id\":\"tel-william-optics-fluorostar-132-0-8x\",\"name\":\"William Optics Fluorostar 132 (0.8x)\",\"apertureMm\":132,\"focalLengthMm\":910,\"reducerFactor\":0.8,\"notes\":\"132mm f/5.5 triplet APO\"},{\"id\":\"tel-sky-watcher-esprit-80ed\",\"name\":\"Sky-Watcher Esprit 80ED\",\"apertureMm\":80,\"focalLengthMm\":400,\"reducerFactor\":1,\"notes\":\"80mm f/5 triplet APO\"},{\"id\":\"tel-sky-watcher-esprit-100ed\",\"name\":\"Sky-Watcher Esprit 100ED\",\"apertureMm\":100,\"focalLengthMm\":550,\"reducerFactor\":1,\"notes\":\"100mm f/5.5 triplet APO\"},{\"id\":\"tel-sky-watcher-esprit-120ed\",\"name\":\"Sky-Watcher Esprit 120ED\",\"apertureMm\":120,\"focalLengthMm\":840,\"reducerFactor\":1,\"notes\":\"120mm f/7 triplet APO\"},{\"id\":\"tel-sky-watcher-esprit-150ed\",\"name\":\"Sky-Watcher Esprit 150ED\",\"apertureMm\":150,\"focalLengthMm\":1050,\"reducerFactor\":1,\"notes\":\"150mm f/7 triplet APO\"},{\"id\":\"tel-sky-watcher-evostar-72ed-0-85x\",\"name\":\"Sky-Watcher Evostar 72ED (0.85x)\",\"apertureMm\":72,\"focalLengthMm\":420,\"reducerFactor\":0.85,\"notes\":\"72mm f/4.9 ED doublet\"},{\"id\":\"tel-sky-watcher-evostar-80ed-0-85x\",\"name\":\"Sky-Watcher Evostar 80ED (0.85x)\",\"apertureMm\":80,\"focalLengthMm\":600,\"reducerFactor\":0.85,\"notes\":\"80mm f/6.4 ED doublet\"},{\"id\":\"tel-sky-watcher-evolux-82ed-0-9x\",\"name\":\"Sky-Watcher Evolux 82ED (0.9x)\",\"apertureMm\":82,\"focalLengthMm\":530,\"reducerFactor\":0.9,\"notes\":\"82mm f/5.8 ED doublet\"},{\"id\":\"tel-sky-watcher-quattro-150p-0-86x\",\"name\":\"Sky-Watcher Quattro 150P (0.86x)\",\"apertureMm\":150,\"focalLengthMm\":600,\"reducerFactor\":0.86,\"notes\":\"150mm f/3.45 fast Newtonian\"},{\"id\":\"tel-sky-watcher-quattro-200p\",\"name\":\"Sky-Watcher Quattro 200P\",\"apertureMm\":200,\"focalLengthMm\":800,\"reducerFactor\":1,\"notes\":\"200mm f/4 Newtonian astrograph\"},{\"id\":\"tel-sky-watcher-quattro-250p\",\"name\":\"Sky-Watcher Quattro 250P\",\"apertureMm\":250,\"focalLengthMm\":1000,\"reducerFactor\":1,\"notes\":\"250mm f/4 carbon Newtonian\"},{\"id\":\"tel-takahashi-fsq-85edx\",\"name\":\"Takahashi FSQ-85EDX\",\"apertureMm\":85,\"focalLengthMm\":450,\"reducerFactor\":1,\"notes\":\"Baby-Q 85mm f/5.3 Petzval\"},{\"id\":\"tel-takahashi-fsq-106edx4\",\"name\":\"Takahashi FSQ-106EDX4\",\"apertureMm\":106,\"focalLengthMm\":530,\"reducerFactor\":1,\"notes\":\"106mm f/5 flagship astrograph\"},{\"id\":\"tel-takahashi-epsilon-130d\",\"name\":\"Takahashi Epsilon-130D\",\"apertureMm\":130,\"focalLengthMm\":430,\"reducerFactor\":1,\"notes\":\"130mm f/3.3 hyperbolic astrograph\"},{\"id\":\"tel-takahashi-epsilon-160ed\",\"name\":\"Takahashi Epsilon-160ED\",\"apertureMm\":160,\"focalLengthMm\":530,\"reducerFactor\":1,\"notes\":\"160mm f/3.3 hyperbolic astrograph\"},{\"id\":\"tel-takahashi-epsilon-180ed\",\"name\":\"Takahashi Epsilon-180ED\",\"apertureMm\":180,\"focalLengthMm\":500,\"reducerFactor\":1,\"notes\":\"180mm f/2.8 ultra-fast astrograph\"},{\"id\":\"tel-takahashi-toa-130nfb\",\"name\":\"Takahashi TOA-130NFB\",\"apertureMm\":130,\"focalLengthMm\":1000,\"reducerFactor\":1,\"notes\":\"130mm f/7.7 orthoscopic triplet\"},{\"id\":\"tel-celestron-rasa-8\",\"name\":\"Celestron RASA 8\",\"apertureMm\":203,\"focalLengthMm\":400,\"reducerFactor\":1,\"notes\":\"203mm f/2 Rowe-Ackermann Schmidt\"},{\"id\":\"tel-celestron-rasa-11-v2\",\"name\":\"Celestron RASA 11 V2\",\"apertureMm\":279,\"focalLengthMm\":620,\"reducerFactor\":1,\"notes\":\"279mm f/2.2 Rowe-Ackermann Schmidt\"},{\"id\":\"tel-celestron-edgehd-8-sct-0-7x\",\"name\":\"Celestron EdgeHD 8\\\" SCT (0.7x)\",\"apertureMm\":203,\"focalLengthMm\":2032,\"reducerFactor\":0.7,\"notes\":\"1422mm f/7 galaxy & planetary SCT\"},{\"id\":\"tel-celestron-edgehd-8-native\",\"name\":\"Celestron EdgeHD 8\\\" Native\",\"apertureMm\":203,\"focalLengthMm\":2032,\"reducerFactor\":1,\"notes\":\"2032mm f/10 aplanatic SCT\"},{\"id\":\"tel-celestron-edgehd-9-25-0-7x\",\"name\":\"Celestron EdgeHD 9.25\\\" (0.7x)\",\"apertureMm\":235,\"focalLengthMm\":2350,\"reducerFactor\":0.7,\"notes\":\"1645mm f/7 aplanatic SCT\"},{\"id\":\"tel-celestron-edgehd-11-0-7x\",\"name\":\"Celestron EdgeHD 11\\\" (0.7x)\",\"apertureMm\":279,\"focalLengthMm\":2800,\"reducerFactor\":0.7,\"notes\":\"1960mm f/7 deep-galaxy SCT\"},{\"id\":\"tel-celestron-edgehd-14-0-7x\",\"name\":\"Celestron EdgeHD 14\\\" (0.7x)\",\"apertureMm\":356,\"focalLengthMm\":3910,\"reducerFactor\":0.7,\"notes\":\"2737mm f/7.7 observatory SCT\"},{\"id\":\"tel-celestron-c8-hyperstar-v4\",\"name\":\"Celestron C8 + HyperStar v4\",\"apertureMm\":203,\"focalLengthMm\":390,\"reducerFactor\":1,\"notes\":\"203mm f/1.9 ultra-fast\"},{\"id\":\"tel-zwo-ff65-apo-quintuplet\",\"name\":\"ZWO FF65 APO Quintuplet\",\"apertureMm\":65,\"focalLengthMm\":416,\"reducerFactor\":1,\"notes\":\"65mm f/6.4 flat-field quintuplet\"},{\"id\":\"tel-zwo-ff80-apo-quadruplet\",\"name\":\"ZWO FF80 APO Quadruplet\",\"apertureMm\":80,\"focalLengthMm\":600,\"reducerFactor\":1,\"notes\":\"80mm f/7.5 flat-field quadruplet\"},{\"id\":\"tel-zwo-ff107-apo-quadruplet\",\"name\":\"ZWO FF107 APO Quadruplet\",\"apertureMm\":107,\"focalLengthMm\":749,\"reducerFactor\":1,\"notes\":\"107mm f/7 flat-field quadruplet\"},{\"id\":\"tel-sharpstar-61edph-iii-0-75x\",\"name\":\"SharpStar 61EDPH III (0.75x)\",\"apertureMm\":61,\"focalLengthMm\":360,\"reducerFactor\":0.75,\"notes\":\"61mm f/4.4 widefield triplet\"},{\"id\":\"tel-sharpstar-76edph-0-8x\",\"name\":\"SharpStar 76EDPH (0.8x)\",\"apertureMm\":76,\"focalLengthMm\":418,\"reducerFactor\":0.8,\"notes\":\"76mm f/4.5 triplet APO\"},{\"id\":\"tel-sharpstar-94edph-0-8x\",\"name\":\"SharpStar 94EDPH (0.8x)\",\"apertureMm\":94,\"focalLengthMm\":517,\"reducerFactor\":0.8,\"notes\":\"94mm f/4.4 triplet APO\"},{\"id\":\"tel-sharpstar-15028hnt-hyperbolic\",\"name\":\"SharpStar 15028HNT Hyperbolic\",\"apertureMm\":150,\"focalLengthMm\":420,\"reducerFactor\":1,\"notes\":\"150mm f/2.8 hyperbolic Newtonian\"},{\"id\":\"tel-svbony-sv503-80ed-0-8x\",\"name\":\"SVBONY SV503 80ED (0.8x)\",\"apertureMm\":80,\"focalLengthMm\":560,\"reducerFactor\":0.8,\"notes\":\"80mm f/5.6 ED doublet\"},{\"id\":\"tel-svbony-sv503-102ed\",\"name\":\"SVBONY SV503 102ED\",\"apertureMm\":102,\"focalLengthMm\":714,\"reducerFactor\":1,\"notes\":\"102mm f/7 ED doublet (714mm; 571mm f/5.6 with 0.8x reducer)\"},{\"id\":\"tel-svbony-sv550-80mm-triplet-0-8x\",\"name\":\"SVBONY SV550 80mm Triplet (0.8x)\",\"apertureMm\":80,\"focalLengthMm\":480,\"reducerFactor\":0.8,\"notes\":\"80mm f/4.8 triplet APO\"},{\"id\":\"tel-svbony-sv550-122mm-triplet-0-8x\",\"name\":\"SVBONY SV550 122mm Triplet (0.8x)\",\"apertureMm\":122,\"focalLengthMm\":854,\"reducerFactor\":0.8,\"notes\":\"122mm f/5.6 triplet APO\"},{\"id\":\"tel-stellarvue-svx102t-r\",\"name\":\"Stellarvue SVX102T-R\",\"apertureMm\":102,\"focalLengthMm\":714,\"reducerFactor\":0.8,\"notes\":\"102mm f/5.6 premier triplet\"},{\"id\":\"tel-gso-apertura-rc8-0-67x\",\"name\":\"GSO / Apertura RC8 (0.67x)\",\"apertureMm\":203,\"focalLengthMm\":1624,\"reducerFactor\":0.67,\"notes\":\"1088mm f/5.4 Ritchey-Chretien\"},{\"id\":\"tel-gso-apertura-rc10-native\",\"name\":\"GSO / Apertura RC10 Native\",\"apertureMm\":254,\"focalLengthMm\":2000,\"reducerFactor\":1,\"notes\":\"2000mm f/8 Ritchey-Chretien\"},{\"id\":\"tel-planewave-cdk12-5\",\"name\":\"PlaneWave CDK12.5\",\"apertureMm\":318,\"focalLengthMm\":2541,\"reducerFactor\":1,\"notes\":\"318mm f/8 Corrected Dall-Kirkham\"},{\"id\":\"tel-samyang-rokinon-135mm-f-2-lens\",\"name\":\"Samyang / Rokinon 135mm f/2 Lens\",\"apertureMm\":67.5,\"focalLengthMm\":135,\"reducerFactor\":1,\"notes\":\"Ultra-widefield 135mm f/2 lens\"},{\"id\":\"tel-canon-ef-200mm-f-2-8l-ii-lens\",\"name\":\"Canon EF 200mm f/2.8L II Lens\",\"apertureMm\":71.4,\"focalLengthMm\":200,\"reducerFactor\":1,\"notes\":\"Widefield telephoto astro lens\"},{\"id\":\"tel-sigma-105mm-f-1-4-dg-hsm-art\",\"name\":\"Sigma 105mm f/1.4 DG HSM Art\",\"apertureMm\":75,\"focalLengthMm\":105,\"reducerFactor\":1,\"notes\":\"Fast 105mm widefield dust lens\"}]")
SP_DEFAULT_CAMERAS: list[dict[str, Any]] = json.loads("[{\"id\":\"cam-asi2600mm\",\"name\":\"ZWO ASI2600MM Pro (APS-C)\",\"sensorWidthPx\":6248,\"sensorHeightPx\":4176,\"pixelSizeUm\":3.76,\"sensorType\":\"Mono\",\"binning\":1},{\"id\":\"cam-asi533mc\",\"name\":\"ZWO ASI2600MC Pro (APS-C)\",\"sensorWidthPx\":6248,\"sensorHeightPx\":4176,\"pixelSizeUm\":3.76,\"sensorType\":\"OSC\",\"binning\":1},{\"id\":\"cam-zwo-asi2600mc-duo-aps-c\",\"name\":\"ZWO ASI2600MC Duo (APS-C)\",\"sensorWidthPx\":6248,\"sensorHeightPx\":4176,\"pixelSizeUm\":3.76,\"sensorType\":\"OSC\",\"binning\":1},{\"id\":\"cam-zwo-asi2600mm-duo-aps-c\",\"name\":\"ZWO ASI2600MM Duo (APS-C)\",\"sensorWidthPx\":6248,\"sensorHeightPx\":4176,\"pixelSizeUm\":3.76,\"sensorType\":\"Mono\",\"binning\":1},{\"id\":\"cam-zwo-asi2600mc-air-aps-c\",\"name\":\"ZWO ASI2600MC Air (APS-C)\",\"sensorWidthPx\":6248,\"sensorHeightPx\":4176,\"pixelSizeUm\":3.76,\"sensorType\":\"OSC\",\"binning\":1},{\"id\":\"cam-zwo-asi6200mm-pro-full-frame\",\"name\":\"ZWO ASI6200MM Pro (Full Frame)\",\"sensorWidthPx\":9576,\"sensorHeightPx\":6388,\"pixelSizeUm\":3.76,\"sensorType\":\"Mono\",\"binning\":1},{\"id\":\"cam-zwo-asi6200mc-pro-full-frame\",\"name\":\"ZWO ASI6200MC Pro (Full Frame)\",\"sensorWidthPx\":9576,\"sensorHeightPx\":6388,\"pixelSizeUm\":3.76,\"sensorType\":\"OSC\",\"binning\":1},{\"id\":\"cam-zwo-asi533mc-pro-1-square\",\"name\":\"ZWO ASI533MC Pro (1\\\" Square)\",\"sensorWidthPx\":3008,\"sensorHeightPx\":3008,\"pixelSizeUm\":3.76,\"sensorType\":\"OSC\",\"binning\":1},{\"id\":\"cam-zwo-asi533mm-pro-1-square\",\"name\":\"ZWO ASI533MM Pro (1\\\" Square)\",\"sensorWidthPx\":3008,\"sensorHeightPx\":3008,\"pixelSizeUm\":3.76,\"sensorType\":\"Mono\",\"binning\":1},{\"id\":\"cam-zwo-asi294mc-pro-4-3\",\"name\":\"ZWO ASI294MC Pro (4/3\\\")\",\"sensorWidthPx\":4144,\"sensorHeightPx\":2822,\"pixelSizeUm\":4.63,\"sensorType\":\"OSC\",\"binning\":1},{\"id\":\"cam-zwo-asi294mm-pro-4-3-bin2\",\"name\":\"ZWO ASI294MM Pro (4/3\\\" Bin2)\",\"sensorWidthPx\":4144,\"sensorHeightPx\":2822,\"pixelSizeUm\":4.63,\"sensorType\":\"Mono\",\"binning\":1},{\"id\":\"cam-zwo-asi2400mc-pro-full-frame\",\"name\":\"ZWO ASI2400MC Pro (Full Frame)\",\"sensorWidthPx\":6072,\"sensorHeightPx\":4042,\"pixelSizeUm\":5.94,\"sensorType\":\"OSC\",\"binning\":1},{\"id\":\"cam-zwo-asi585mc-pro\",\"name\":\"ZWO ASI585MC Pro\",\"sensorWidthPx\":3840,\"sensorHeightPx\":2160,\"pixelSizeUm\":2.9,\"sensorType\":\"OSC\",\"binning\":1},{\"id\":\"cam-zwo-asi585mm-pro\",\"name\":\"ZWO ASI585MM Pro\",\"sensorWidthPx\":3840,\"sensorHeightPx\":2160,\"pixelSizeUm\":2.9,\"sensorType\":\"Mono\",\"binning\":1},{\"id\":\"cam-zwo-asi183mm-pro-1\",\"name\":\"ZWO ASI183MM Pro (1\\\")\",\"sensorWidthPx\":5496,\"sensorHeightPx\":3672,\"pixelSizeUm\":2.4,\"sensorType\":\"Mono\",\"binning\":1},{\"id\":\"cam-zwo-asi183mc-pro-1\",\"name\":\"ZWO ASI183MC Pro (1\\\")\",\"sensorWidthPx\":5496,\"sensorHeightPx\":3672,\"pixelSizeUm\":2.4,\"sensorType\":\"OSC\",\"binning\":1},{\"id\":\"cam-zwo-asi178mc-1-1-8-2-4-m\",\"name\":\"ZWO ASI178MC (1/1.8\\\" 2.4µm)\",\"sensorWidthPx\":3096,\"sensorHeightPx\":2080,\"pixelSizeUm\":2.4,\"sensorType\":\"OSC\",\"binning\":1},{\"id\":\"cam-zwo-asi1600mm-pro-4-3\",\"name\":\"ZWO ASI1600MM Pro (4/3\\\")\",\"sensorWidthPx\":4656,\"sensorHeightPx\":3520,\"pixelSizeUm\":3.8,\"sensorType\":\"Mono\",\"binning\":1},{\"id\":\"cam-zwo-asi071mc-pro-aps-c\",\"name\":\"ZWO ASI071MC Pro (APS-C)\",\"sensorWidthPx\":4944,\"sensorHeightPx\":3284,\"pixelSizeUm\":4.78,\"sensorType\":\"OSC\",\"binning\":1},{\"id\":\"cam-zwo-asi432mm-9-m\",\"name\":\"ZWO ASI432MM (9µm)\",\"sensorWidthPx\":1608,\"sensorHeightPx\":1104,\"pixelSizeUm\":9,\"sensorType\":\"Mono\",\"binning\":1},{\"id\":\"cam-zwo-asi174mm-5-86-m\",\"name\":\"ZWO ASI174MM (5.86µm)\",\"sensorWidthPx\":1936,\"sensorHeightPx\":1216,\"pixelSizeUm\":5.86,\"sensorType\":\"Mono\",\"binning\":1},{\"id\":\"cam-qhy268m-pro-aps-c\",\"name\":\"QHY268M Pro (APS-C)\",\"sensorWidthPx\":6280,\"sensorHeightPx\":4210,\"pixelSizeUm\":3.76,\"sensorType\":\"Mono\",\"binning\":1},{\"id\":\"cam-qhy268c-pro-aps-c\",\"name\":\"QHY268C Pro (APS-C)\",\"sensorWidthPx\":6280,\"sensorHeightPx\":4210,\"pixelSizeUm\":3.76,\"sensorType\":\"OSC\",\"binning\":1},{\"id\":\"cam-qhy600m-pro-full-frame\",\"name\":\"QHY600M Pro (Full Frame)\",\"sensorWidthPx\":9576,\"sensorHeightPx\":6388,\"pixelSizeUm\":3.76,\"sensorType\":\"Mono\",\"binning\":1},{\"id\":\"cam-qhy600c-pro-full-frame\",\"name\":\"QHY600C Pro (Full Frame)\",\"sensorWidthPx\":9576,\"sensorHeightPx\":6388,\"pixelSizeUm\":3.76,\"sensorType\":\"OSC\",\"binning\":1},{\"id\":\"cam-qhy533m-1-square\",\"name\":\"QHY533M (1\\\" Square)\",\"sensorWidthPx\":3008,\"sensorHeightPx\":3008,\"pixelSizeUm\":3.76,\"sensorType\":\"Mono\",\"binning\":1},{\"id\":\"cam-qhy533c-1-square\",\"name\":\"QHY533C (1\\\" Square)\",\"sensorWidthPx\":3008,\"sensorHeightPx\":3008,\"pixelSizeUm\":3.76,\"sensorType\":\"OSC\",\"binning\":1},{\"id\":\"cam-qhy294m-pro-4-3\",\"name\":\"QHY294M Pro (4/3\\\")\",\"sensorWidthPx\":4164,\"sensorHeightPx\":2796,\"pixelSizeUm\":4.63,\"sensorType\":\"Mono\",\"binning\":1},{\"id\":\"cam-qhy294c-pro-4-3\",\"name\":\"QHY294C Pro (4/3\\\")\",\"sensorWidthPx\":4164,\"sensorHeightPx\":2796,\"pixelSizeUm\":4.63,\"sensorType\":\"OSC\",\"binning\":1},{\"id\":\"cam-qhy410c-full-frame-5-94-m\",\"name\":\"QHY410C (Full Frame 5.94µm)\",\"sensorWidthPx\":6072,\"sensorHeightPx\":4042,\"pixelSizeUm\":5.94,\"sensorType\":\"OSC\",\"binning\":1},{\"id\":\"cam-qhy163m-4-3\",\"name\":\"QHY163M (4/3\\\")\",\"sensorWidthPx\":4656,\"sensorHeightPx\":3522,\"pixelSizeUm\":3.8,\"sensorType\":\"Mono\",\"binning\":1},{\"id\":\"cam-qhy183m-1\",\"name\":\"QHY183M (1\\\")\",\"sensorWidthPx\":5544,\"sensorHeightPx\":3684,\"pixelSizeUm\":2.4,\"sensorType\":\"Mono\",\"binning\":1},{\"id\":\"cam-qhy168c-aps-c\",\"name\":\"QHY168C (APS-C)\",\"sensorWidthPx\":4952,\"sensorHeightPx\":3288,\"pixelSizeUm\":4.8,\"sensorType\":\"OSC\",\"binning\":1},{\"id\":\"cam-player-one-poseidon-m-pro-imx571\",\"name\":\"Player One Poseidon-M Pro (IMX571)\",\"sensorWidthPx\":6252,\"sensorHeightPx\":4176,\"pixelSizeUm\":3.76,\"sensorType\":\"Mono\",\"binning\":1},{\"id\":\"cam-player-one-poseidon-c-pro-imx571\",\"name\":\"Player One Poseidon-C Pro (IMX571)\",\"sensorWidthPx\":6252,\"sensorHeightPx\":4176,\"pixelSizeUm\":3.76,\"sensorType\":\"OSC\",\"binning\":1},{\"id\":\"cam-player-one-ares-m-pro-imx533\",\"name\":\"Player One Ares-M Pro (IMX533)\",\"sensorWidthPx\":3008,\"sensorHeightPx\":3008,\"pixelSizeUm\":3.76,\"sensorType\":\"Mono\",\"binning\":1},{\"id\":\"cam-player-one-ares-c-pro-imx533\",\"name\":\"Player One Ares-C Pro (IMX533)\",\"sensorWidthPx\":3008,\"sensorHeightPx\":3008,\"pixelSizeUm\":3.76,\"sensorType\":\"OSC\",\"binning\":1},{\"id\":\"cam-player-one-zeus-455m-pro-full-frame\",\"name\":\"Player One Zeus 455M Pro (Full Frame)\",\"sensorWidthPx\":9576,\"sensorHeightPx\":6388,\"pixelSizeUm\":3.76,\"sensorType\":\"Mono\",\"binning\":1},{\"id\":\"cam-player-one-artemis-c-pro-imx294\",\"name\":\"Player One Artemis-C Pro (IMX294)\",\"sensorWidthPx\":4144,\"sensorHeightPx\":2822,\"pixelSizeUm\":4.63,\"sensorType\":\"OSC\",\"binning\":1},{\"id\":\"cam-player-one-uranus-c-pro-imx585\",\"name\":\"Player One Uranus-C Pro (IMX585)\",\"sensorWidthPx\":3856,\"sensorHeightPx\":2180,\"pixelSizeUm\":2.9,\"sensorType\":\"OSC\",\"binning\":1},{\"id\":\"cam-touptek-atr3cmos26000kma-imx571\",\"name\":\"ToupTek ATR3CMOS26000KMA (IMX571)\",\"sensorWidthPx\":6224,\"sensorHeightPx\":4168,\"pixelSizeUm\":3.76,\"sensorType\":\"Mono\",\"binning\":1},{\"id\":\"cam-touptek-atr3cmos26000kpa-imx571\",\"name\":\"ToupTek ATR3CMOS26000KPA (IMX571)\",\"sensorWidthPx\":6224,\"sensorHeightPx\":4168,\"pixelSizeUm\":3.76,\"sensorType\":\"OSC\",\"binning\":1},{\"id\":\"cam-touptek-atr533c-imx533\",\"name\":\"ToupTek ATR533C (IMX533)\",\"sensorWidthPx\":3008,\"sensorHeightPx\":3008,\"pixelSizeUm\":3.76,\"sensorType\":\"OSC\",\"binning\":1},{\"id\":\"cam-touptek-atr585m-imx585\",\"name\":\"ToupTek ATR585M (IMX585)\",\"sensorWidthPx\":3840,\"sensorHeightPx\":2160,\"pixelSizeUm\":2.9,\"sensorType\":\"Mono\",\"binning\":1},{\"id\":\"cam-ogma-ap26cc-imx571-color\",\"name\":\"OGMA AP26CC (IMX571 Color)\",\"sensorWidthPx\":6224,\"sensorHeightPx\":4168,\"pixelSizeUm\":3.76,\"sensorType\":\"OSC\",\"binning\":1},{\"id\":\"cam-ogma-ap26mc-imx571-mono\",\"name\":\"OGMA AP26MC (IMX571 Mono)\",\"sensorWidthPx\":6224,\"sensorHeightPx\":4168,\"pixelSizeUm\":3.76,\"sensorType\":\"Mono\",\"binning\":1},{\"id\":\"cam-altair-hypercam-26c-imx571\",\"name\":\"Altair Hypercam 26C (IMX571)\",\"sensorWidthPx\":6224,\"sensorHeightPx\":4168,\"pixelSizeUm\":3.76,\"sensorType\":\"OSC\",\"binning\":1},{\"id\":\"cam-altair-hypercam-26m-imx571\",\"name\":\"Altair Hypercam 26M (IMX571)\",\"sensorWidthPx\":6224,\"sensorHeightPx\":4168,\"pixelSizeUm\":3.76,\"sensorType\":\"Mono\",\"binning\":1},{\"id\":\"cam-svbony-sv405cc-imx294\",\"name\":\"SVBONY SV405CC (IMX294)\",\"sensorWidthPx\":4144,\"sensorHeightPx\":2822,\"pixelSizeUm\":4.63,\"sensorType\":\"OSC\",\"binning\":1},{\"id\":\"cam-svbony-sv605cc-imx533\",\"name\":\"SVBONY SV605CC (IMX533)\",\"sensorWidthPx\":3008,\"sensorHeightPx\":3008,\"pixelSizeUm\":3.76,\"sensorType\":\"OSC\",\"binning\":1},{\"id\":\"cam-moravian-c3-61000-pro-full-frame\",\"name\":\"Moravian C3-61000 Pro (Full Frame)\",\"sensorWidthPx\":9576,\"sensorHeightPx\":6388,\"pixelSizeUm\":3.76,\"sensorType\":\"Mono\",\"binning\":1},{\"id\":\"cam-moravian-c1x26000-aps-c\",\"name\":\"Moravian C1x26000 (APS-C)\",\"sensorWidthPx\":6248,\"sensorHeightPx\":4176,\"pixelSizeUm\":3.76,\"sensorType\":\"Mono\",\"binning\":1},{\"id\":\"cam-atik-16200-mono-kaf-16200-ccd\",\"name\":\"Atik 16200 Mono (KAF-16200 CCD)\",\"sensorWidthPx\":4500,\"sensorHeightPx\":3600,\"pixelSizeUm\":6,\"sensorType\":\"Mono\",\"binning\":1},{\"id\":\"cam-canon-eos-ra-full-frame\",\"name\":\"Canon EOS Ra (Full Frame)\",\"sensorWidthPx\":6720,\"sensorHeightPx\":4480,\"pixelSizeUm\":5.36,\"sensorType\":\"OSC\",\"binning\":1},{\"id\":\"cam-canon-eos-r5-full-frame\",\"name\":\"Canon EOS R5 (Full Frame)\",\"sensorWidthPx\":8192,\"sensorHeightPx\":5464,\"pixelSizeUm\":4.39,\"sensorType\":\"OSC\",\"binning\":1},{\"id\":\"cam-canon-eos-r6-full-frame\",\"name\":\"Canon EOS R6 (Full Frame)\",\"sensorWidthPx\":5472,\"sensorHeightPx\":3648,\"pixelSizeUm\":6.56,\"sensorType\":\"OSC\",\"binning\":1},{\"id\":\"cam-canon-eos-6d-astro-mod-ff\",\"name\":\"Canon EOS 6D Astro Mod (FF)\",\"sensorWidthPx\":5472,\"sensorHeightPx\":3648,\"pixelSizeUm\":6.55,\"sensorType\":\"OSC\",\"binning\":1},{\"id\":\"cam-canon-eos-600d-t3i-aps-c\",\"name\":\"Canon EOS 600D / T3i (APS-C)\",\"sensorWidthPx\":5184,\"sensorHeightPx\":3456,\"pixelSizeUm\":4.29,\"sensorType\":\"OSC\",\"binning\":1},{\"id\":\"cam-nikon-d810a-full-frame-astro\",\"name\":\"Nikon D810A (Full Frame Astro)\",\"sensorWidthPx\":7360,\"sensorHeightPx\":4912,\"pixelSizeUm\":4.88,\"sensorType\":\"OSC\",\"binning\":1},{\"id\":\"cam-nikon-z6-z6-ii-full-frame\",\"name\":\"Nikon Z6 / Z6 II (Full Frame)\",\"sensorWidthPx\":6048,\"sensorHeightPx\":4024,\"pixelSizeUm\":5.94,\"sensorType\":\"OSC\",\"binning\":1},{\"id\":\"cam-nikon-d5300-aps-c\",\"name\":\"Nikon D5300 (APS-C)\",\"sensorWidthPx\":6000,\"sensorHeightPx\":4000,\"pixelSizeUm\":3.92,\"sensorType\":\"OSC\",\"binning\":1},{\"id\":\"cam-sony-a7-iv-full-frame\",\"name\":\"Sony A7 IV (Full Frame)\",\"sensorWidthPx\":7008,\"sensorHeightPx\":4672,\"pixelSizeUm\":5.14,\"sensorType\":\"OSC\",\"binning\":1},{\"id\":\"cam-sony-a7-iii-full-frame\",\"name\":\"Sony A7 III (Full Frame)\",\"sensorWidthPx\":6000,\"sensorHeightPx\":4000,\"pixelSizeUm\":5.93,\"sensorType\":\"OSC\",\"binning\":1},{\"id\":\"cam-sony-a7s-iii-full-frame-8-4-m\",\"name\":\"Sony A7S III (Full Frame 8.4µm)\",\"sensorWidthPx\":4240,\"sensorHeightPx\":2832,\"pixelSizeUm\":8.4,\"sensorType\":\"OSC\",\"binning\":1},{\"id\":\"cam-sony-a6400-aps-c\",\"name\":\"Sony A6400 (APS-C)\",\"sensorWidthPx\":6000,\"sensorHeightPx\":4000,\"pixelSizeUm\":3.91,\"sensorType\":\"OSC\",\"binning\":1}]")


def default_session_planner_state() -> dict[str, Any]:
    today_str = datetime.now().strftime("%Y-%m-%d")
    return {
        "sessionDate": today_str,
        "observer": {
            "name": "Dark Sky Observatory (40°N)",
            "latitudeDeg": 40.4168,
            "longitudeDeg": -3.7038,
            "elevationM": 650,
            "minAltitudeDeg": 25,
        },
        "telescopes": [dict(t) for t in SP_DEFAULT_TELESCOPES],
        "cameras": [dict(c) for c in SP_DEFAULT_CAMERAS],
        "activeTelescopeId": "tel-askar-fra500",
        "activeCameraId": "cam-asi2600mm",
        "activeReducerFactor": 1.0,
        "activeRotationDeg": 0,
        "activeFovLabel": "",
        "activeFovVisible": True,
        "activeFovLocked": False,
        "mosaicRows": 1,
        "mosaicCols": 1,
        "mosaicOverlapPct": 15,
        "mosaicFovId": "primary",
        "survey": "dss2_color",
        "lastTargetDesignation": "M31",
        "lastFramingRaDeg": None,
        "lastFramingDecDeg": None,
        "lastViewRaDeg": None,
        "lastViewDecDeg": None,
        "lastSkyFovDeg": None,
        "savedTargetFramings": {},
        "comparisonRigs": [
            {
                "id": "rig-wide-redcat",
                "label": "RedCat 51 + ASI2600MM",
                "telescopeId": "tel-wo-redcat51",
                "cameraId": "cam-asi2600mm",
                "reducerOverride": None,
                "rotationDeg": 0,
                "color": "#06b6d4",
                "visible": True,
                "raDeg": None,
                "decDeg": None,
            },
            {
                "id": "rig-square-533",
                "label": "FRA500 + ASI533MC",
                "telescopeId": "tel-askar-fra500",
                "cameraId": "cam-asi533mc",
                "reducerOverride": None,
                "rotationDeg": 0,
                "color": "#10b981",
                "visible": False,
                "raDeg": None,
                "decDeg": None,
            },
        ],
        "plannedTargets": [],
        "savedPlans": [],
        "activePlanId": None,
        "uiPrefs": {},
    }


def ensure_session_planner_state(cfg: dict[str, Any]) -> dict[str, Any]:
    raw = cfg.get("session_planner")
    if not isinstance(raw, dict):
        sp = default_session_planner_state()
        cfg["session_planner"] = sp
        return sp
    base = default_session_planner_state()
    for k, v in base.items():
        if k not in raw or raw[k] is None:
            raw[k] = v
    tels = raw.get("telescopes")
    existing = [t for t in (tels if isinstance(tels, list) else []) if isinstance(t, dict)]
    existing_ids = {str(t.get("id") or "") for t in existing}
    existing_names = {str(t.get("name") or "").lower() for t in existing}
    for preset in SP_DEFAULT_TELESCOPES:
        if preset["id"] not in existing_ids and preset["name"].lower() not in existing_names:
            existing.append(dict(preset))
    raw["telescopes"] = existing
    cams = raw.get("cameras")
    existing_c = [c for c in (cams if isinstance(cams, list) else []) if isinstance(c, dict)]
    existing_cids = {str(c.get("id") or "") for c in existing_c}
    existing_cnames = {str(c.get("name") or "").lower() for c in existing_c}
    for preset in SP_DEFAULT_CAMERAS:
        if preset["id"] not in existing_cids and preset["name"].lower() not in existing_cnames:
            existing_c.append(dict(preset))
    raw["cameras"] = existing_c
    if not isinstance(raw.get("comparisonRigs"), list):
        raw["comparisonRigs"] = base["comparisonRigs"]
    rig_ids = {str(r.get("id") or "") for r in raw["comparisonRigs"] if isinstance(r, dict)}
    raw_mosaic_fov = str(raw.get("mosaicFovId") or "").strip()
    raw["mosaicFovId"] = raw_mosaic_fov if (raw_mosaic_fov == "primary" or raw_mosaic_fov in rig_ids) else "primary"
    if not isinstance(raw.get("plannedTargets"), list):
        raw["plannedTargets"] = []
    if not isinstance(raw.get("savedPlans"), list):
        raw["savedPlans"] = []
    else:
        raw["savedPlans"] = [sp for sp in raw["savedPlans"] if isinstance(sp, dict)][:200]
    saved_ids = {str(sp.get("id") or "") for sp in raw["savedPlans"]}
    raw_active_plan = str(raw.get("activePlanId") or "").strip()
    raw["activePlanId"] = raw_active_plan if raw_active_plan in saved_ids else None
    cfg["session_planner"] = raw
    sync_equipment_and_planner(cfg)
    return raw


def _eq_base_name(raw_name: Any) -> str:
    s = re.sub(r"\([^)]*\)", " ", str(raw_name or ""))
    s = re.sub(r"\b(native|sct)\b", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"[\x22\x27\x60]", "", s)
    return re.sub(r"\s+", " ", s).strip().lower()


def _eq_alnum_key(raw_name: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", _eq_base_name(raw_name))


def _are_eq_names_equiv(a: Any, b: Any) -> bool:
    ca = str(a or "").strip().lower()
    cb = str(b or "").strip().lower()
    if not ca or not cb:
        return False
    if ca == cb:
        return True
    ba = _eq_base_name(a)
    bb = _eq_base_name(b)
    if ba and bb and ba == bb:
        return True
    ka = _eq_alnum_key(a)
    kb = _eq_alnum_key(b)
    return bool(ka and kb and ka == kb)


def _match_tel_by_name(tels: list[dict[str, Any]], raw_name: Any, pref_red: Any = None) -> dict[str, Any] | None:
    clean = str(raw_name or "").strip()
    if not clean or not tels:
        return None
    low = clean.lower()
    for t in tels:
        if str(t.get("name") or "").strip().lower() == low:
            return t
    bq = _eq_base_name(clean)
    ak = _eq_alnum_key(clean)
    matches = [
        t for t in tels
        if _eq_base_name(t.get("name")) == bq or (len(ak) >= 4 and _eq_alnum_key(t.get("name")) == ak)
    ]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        try:
            pr = float(pref_red) if pref_red is not None else 1.0
        except (TypeError, ValueError):
            pr = 1.0
        matches.sort(key=lambda x: abs(float(x.get("reducerFactor") or 1.0) - pr))
        return matches[0]
    if len(ak) >= 6:
        partials = [
            t for t in tels
            if len(_eq_alnum_key(t.get("name"))) >= 6
            and (_eq_alnum_key(t.get("name")).startswith(ak) or ak.startswith(_eq_alnum_key(t.get("name"))))
        ]
        if partials:
            return partials[0]
    return None


def _match_cam_by_name(cams: list[dict[str, Any]], raw_name: Any) -> dict[str, Any] | None:
    clean = str(raw_name or "").strip()
    if not clean or not cams:
        return None
    low = clean.lower()
    for c in cams:
        if str(c.get("name") or "").strip().lower() == low:
            return c
    bq = _eq_base_name(clean)
    ak = _eq_alnum_key(clean)
    for c in cams:
        if _eq_base_name(c.get("name")) == bq or (len(ak) >= 4 and _eq_alnum_key(c.get("name")) == ak):
            return c
    if len(ak) >= 6:
        for c in cams:
            ck = _eq_alnum_key(c.get("name"))
            if len(ck) >= 6 and (ak in ck or ck in ak):
                return c
    return None


def _upsert_planner_telescope(
    tels: list[dict[str, Any]],
    name: Any,
    aperture_mm: Any = None,
    focal_length_mm: Any = None,
    reducer_factor: Any = None,
    update_existing: bool = False,
) -> dict[str, Any] | None:
    clean = str(name or "").strip()
    if not clean:
        return tels[0] if tels else None
    existing = _match_tel_by_name(tels, clean, reducer_factor)
    preset = _match_tel_by_name(SP_DEFAULT_TELESCOPES, clean, reducer_factor)
    try:
        fl = int(round(float(focal_length_mm))) if focal_length_mm not in (None, "", 0) else int((preset or {}).get("focalLengthMm") or 500)
    except (TypeError, ValueError):
        fl = 500
    try:
        apt = int(round(float(aperture_mm))) if aperture_mm not in (None, "", 0) else int((preset or {}).get("apertureMm") or 90)
    except (TypeError, ValueError):
        apt = 90
    try:
        red = round(float(reducer_factor), 2) if reducer_factor not in (None, "", 0) else float((preset or {}).get("reducerFactor") or 1.0)
    except (TypeError, ValueError):
        red = 1.0
    if existing is not None:
        if update_existing:
            if focal_length_mm not in (None, "", 0):
                existing["focalLengthMm"] = max(24, min(10000, fl))
            if aperture_mm not in (None, "", 0):
                existing["apertureMm"] = max(15, min(2000, apt))
            if reducer_factor not in (None, "", 0):
                existing["reducerFactor"] = max(0.3, min(5.0, red))
        return existing
    slug = re.sub(r"[^a-z0-9]+", "-", clean.lower()).strip("-")[:40] or "custom"
    existing_ids = {str(t.get("id") or "") for t in tels}
    new_id = str(preset["id"]) if (preset and preset.get("id") not in existing_ids) else f"tel-sync-{slug}"
    if new_id in existing_ids:
        new_id = f"{new_id}-{len(tels) + 1}"
    created = {
        "id": new_id,
        "name": clean,
        "apertureMm": max(15, min(2000, apt)),
        "focalLengthMm": max(24, min(10000, fl)),
        "reducerFactor": max(0.3, min(5.0, red)),
    }
    tels.insert(0, created)
    return created


def _upsert_planner_camera(
    cams: list[dict[str, Any]],
    name: Any,
    sensor_w: Any = None,
    sensor_h: Any = None,
    pixel_um: Any = None,
    update_existing: bool = False,
) -> dict[str, Any] | None:
    clean = str(name or "").strip()
    if not clean:
        return cams[0] if cams else None
    existing = _match_cam_by_name(cams, clean)
    preset = _match_cam_by_name(SP_DEFAULT_CAMERAS, clean)
    try:
        sw = int(round(float(sensor_w))) if sensor_w not in (None, "", 0) else int((preset or {}).get("sensorWidthPx") or 6248)
    except (TypeError, ValueError):
        sw = 6248
    try:
        sh = int(round(float(sensor_h))) if sensor_h not in (None, "", 0) else int((preset or {}).get("sensorHeightPx") or 4176)
    except (TypeError, ValueError):
        sh = 4176
    try:
        px = round(float(pixel_um), 2) if pixel_um not in (None, "", 0) else float((preset or {}).get("pixelSizeUm") or 3.76)
    except (TypeError, ValueError):
        px = 3.76
    stype = str((preset or {}).get("sensorType") or ("OSC" if re.search(r"\b(mc|osc|color|dslr|canon|nikon|sony)\b", clean, re.I) and not re.search(r"\b(mm|mono)\b", clean, re.I) else "Mono"))
    if existing is not None:
        if update_existing:
            if sensor_w not in (None, "", 0):
                existing["sensorWidthPx"] = max(200, min(30000, sw))
            if sensor_h not in (None, "", 0):
                existing["sensorHeightPx"] = max(200, min(30000, sh))
            if pixel_um not in (None, "", 0):
                existing["pixelSizeUm"] = max(0.5, min(30.0, px))
        return existing
    slug = re.sub(r"[^a-z0-9]+", "-", clean.lower()).strip("-")[:40] or "custom"
    existing_ids = {str(c.get("id") or "") for c in cams}
    new_id = str(preset["id"]) if (preset and preset.get("id") not in existing_ids) else f"cam-sync-{slug}"
    if new_id in existing_ids:
        new_id = f"{new_id}-{len(cams) + 1}"
    created = {
        "id": new_id,
        "name": clean,
        "sensorWidthPx": max(200, min(30000, sw)),
        "sensorHeightPx": max(200, min(30000, sh)),
        "pixelSizeUm": max(0.5, min(30.0, px)),
        "sensorType": stype,
        "binning": 1,
    }
    cams.insert(0, created)
    return created


def sync_equipment_and_planner(
    cfg: dict[str, Any],
    updated_object: dict[str, Any] | None = None,
    updated_from_planner: bool = False,
    updated_from_catalog: bool = False,
    prev_catalog: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    updated_lib_objs: list[dict[str, Any]] = []
    sp = cfg.get("session_planner")
    if not isinstance(sp, dict):
        return updated_lib_objs
    tels = sp.setdefault("telescopes", [dict(t) for t in SP_DEFAULT_TELESCOPES])
    cams = sp.setdefault("cameras", [dict(c) for c in SP_DEFAULT_CAMERAS])
    objs = cfg.get("dso_objects") if isinstance(cfg.get("dso_objects"), list) else []
    cat = cfg.setdefault("equipment_catalog", {"mounts": [], "telescopes": [], "cameras": []})

    if updated_from_catalog and isinstance(prev_catalog, dict):
        next_tel_set = {str(x).strip().lower() for x in (cat.get("telescopes") or []) if str(x).strip()}
        removed_tels = [
            str(x).strip().lower()
            for x in (prev_catalog.get("telescopes") or [])
            if str(x).strip() and str(x).strip().lower() not in next_tel_set
        ]
        if removed_tels and len(tels) > 1:
            kept_tels = [t for t in tels if str(t.get("name") or "").strip().lower() not in removed_tels]
            if kept_tels:
                tels[:] = kept_tels
                if not any(t.get("id") == sp.get("activeTelescopeId") for t in tels):
                    sp["activeTelescopeId"] = tels[0].get("id")

        next_cam_set = {str(x).strip().lower() for x in (cat.get("cameras") or []) if str(x).strip()}
        removed_cams = [
            str(x).strip().lower()
            for x in (prev_catalog.get("cameras") or [])
            if str(x).strip() and str(x).strip().lower() not in next_cam_set
        ]
        if removed_cams and len(cams) > 1:
            kept_cams = [c for c in cams if str(c.get("name") or "").strip().lower() not in removed_cams]
            if kept_cams:
                cams[:] = kept_cams
                if not any(c.get("id") == sp.get("activeCameraId") for c in cams):
                    sp["activeCameraId"] = cams[0].get("id")

    # 1. Sync AstroImages Library object's telescope & camera into Session Planner lists
    # Skip when update came directly from Session Planner or Equipment Catalog so user renames/deletes stick.
    if not updated_from_planner and not updated_from_catalog:
        for obj in objs:
            if not isinstance(obj, dict):
                continue
            is_upd = bool(updated_object and updated_object.get("id") == obj.get("id"))
            t_name = str(obj.get("telescope") or "").strip()
            if t_name:
                _upsert_planner_telescope(
                    tels,
                    t_name,
                    obj.get("aperture_mm") or obj.get("apertureMm"),
                    obj.get("focal_length_mm") or obj.get("focalLengthMm"),
                    obj.get("reducer_factor") or obj.get("reducerFactor"),
                    update_existing=is_upd,
                )
            c_name = str(obj.get("camera") or "").strip()
            if c_name:
                _upsert_planner_camera(
                    cams,
                    c_name,
                    obj.get("sensor_width_px") or obj.get("sensorWidthPx"),
                    obj.get("sensor_height_px") or obj.get("sensorHeightPx"),
                    obj.get("pixel_size_um") or obj.get("pixelSizeUm"),
                    update_existing=is_upd,
                )

    if not updated_from_planner:
        for tn in (cat.get("telescopes") or []):
            _upsert_planner_telescope(tels, tn)
        for cn in (cat.get("cameras") or []):
            _upsert_planner_camera(cams, cn)

    # 2. Sync equipment_catalog with Session Planner telescopes & cameras + dso_objects
    def _dedup_names(items: list[str]) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for it in items:
            v = str(it or "").strip()
            if not v:
                continue
            k = v.lower()
            if k not in seen:
                seen.add(k)
                out.append(v)
        return out

    if updated_from_catalog:
        cat["mounts"] = _dedup_names(list(cat.get("mounts") or []))
        cat["telescopes"] = _dedup_names(list(cat.get("telescopes") or []))
        cat["cameras"] = _dedup_names(list(cat.get("cameras") or []))
    elif updated_from_planner:
        cat["mounts"] = _dedup_names(
            list(cat.get("mounts") or [])
            + [str(o.get("mount") or "") for o in objs if isinstance(o, dict)]
            + list(SP_DEFAULT_MOUNTS)
        )
        cat["telescopes"] = _dedup_names(
            [str(t.get("name") or "") for t in tels if isinstance(t, dict)]
        )
        cat["cameras"] = _dedup_names(
            [str(c.get("name") or "") for c in cams if isinstance(c, dict)]
        )
    else:
        cat["mounts"] = _dedup_names(
            list(cat.get("mounts") or [])
            + [str(o.get("mount") or "") for o in objs if isinstance(o, dict)]
            + list(SP_DEFAULT_MOUNTS)
        )
        cat["telescopes"] = _dedup_names(
            list(cat.get("telescopes") or [])
            + [str(o.get("telescope") or "") for o in objs if isinstance(o, dict)]
            + [str(t.get("name") or "") for t in tels if isinstance(t, dict)]
        )
        cat["cameras"] = _dedup_names(
            list(cat.get("cameras") or [])
            + [str(o.get("camera") or "") for o in objs if isinstance(o, dict)]
            + [str(c.get("name") or "") for c in cams if isinstance(c, dict)]
        )

    return updated_lib_objs


def planner_fetch_hips_image(ra_deg: float, dec_deg: float, fov_deg: float, survey: str, width: int, height: int) -> tuple[bytes, str]:
    hips_map = {
        "dss2_color": "CDS/P/DSS2/color",
        "dss2_red": "CDS/P/DSS2/red",
        "dss2_blue": "CDS/P/DSS2/blue",
        "twomass": "CDS/P/2MASS/color",
    }
    hips = hips_map.get(survey, "CDS/P/DSS2/color")
    w = max(256, min(1400, int(width)))
    h = max(256, min(1100, int(height)))
    fov = max(0.08, min(55.0, float(fov_deg)))
    ra = float(ra_deg) % 360.0
    dec = max(-89.9, min(89.9, float(dec_deg)))
    params = urllib.parse.urlencode({
        "hips": hips,
        "ra": f"{ra:.6f}",
        "dec": f"{dec:.6f}",
        "fov": f"{fov:.5f}",
        "width": str(w),
        "height": str(h),
        "projection": "TAN",
        "coordsys": "icrs",
        "format": "jpg",
    })
    url = f"https://alasky.cds.unistra.fr/hips-image-services/hips2fits?{params}"
    req = urllib.request.Request(url, headers={"User-Agent": "AstroHomeSuite/1.3"})
    with urllib.request.urlopen(req, timeout=18) as resp:
        data = resp.read()
        ctype = resp.headers.get("Content-Type", "image/jpeg")
        return data, ctype


def planner_resolve_simbad_objects(query_text: str) -> list[dict[str, Any]]:
    q = str(query_text or "").strip()
    if len(q) < 2:
        return []
    upper = q.upper()
    candidates = [q]
    m = re.match(r"^(M|NGC|IC|SH2|SH|LDN|LBN|B|BARNARD|CED|UGC|PGC|ARP|MEL|CR|COLLINDER|ABELL|VDB|PK)\s*[-]?\s*([0-9]+[A-Z]?)$", upper)
    if m:
        prefix, num = m.group(1), m.group(2)
        if prefix in ("SH", "SH2"):
            candidates.extend([f"SH 2-{num}", f"Sh2-{num}", f"Sharpless {num}"])
        elif prefix == "BARNARD":
            candidates.extend([f"B {num}", f"Barnard {num}"])
        elif prefix == "COLLINDER":
            candidates.extend([f"Cr {num}", f"Cl Collinder {num}"])
        elif prefix == "MEL":
            candidates.extend([f"Mel {num}", f"Cl Melotte {num}"])
        else:
            candidates.extend([f"{prefix} {num}", f"{prefix}{num}"])
    seen_c = []
    for c in candidates:
        c_clean = c.replace("'", "''")
        if c_clean not in seen_c:
            seen_c.append(c_clean)
    in_clause = ", ".join(f"'{c}'" for c in seen_c[:8])
    adql = (
        "SELECT TOP 12 b.main_id, b.ra, b.dec, b.otype_txt, b.galdim_majaxis, "
        "b.galdim_minaxis, b.galdim_angle, f.flux "
        "FROM ident AS i "
        "JOIN basic AS b ON i.oidref = b.oid "
        "LEFT JOIN flux AS f ON f.oidref = b.oid AND f.filter = 'V' "
        f"WHERE i.id IN ({in_clause})"
    )
    url = "https://simbad.cfa.harvard.edu/simbad/sim-tap/sync?" + urllib.parse.urlencode({
        "request": "doQuery",
        "lang": "adql",
        "format": "json",
        "query": adql,
    })
    rows: list[Any] = []
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "AstroHomeSuite/1.3"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
            rows = payload.get("data") or []
    except Exception:
        rows = []

    if not rows:
        # Fallback to CDS Sesame name resolver (handles common names like "Whale Galaxy")
        try:
            sesame_url = "https://cds.unistra.fr/cgi-bin/nph-sesame/-ox/SNV?" + urllib.parse.quote(q)
            req = urllib.request.Request(sesame_url, headers={"User-Agent": "AstroHomeSuite/1.3"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                xml_txt = resp.read().decode("utf-8", errors="replace")
            jra = re.search(r"<jradeg>([0-9.\-]+)</jradeg>", xml_txt)
            jdec = re.search(r"<jdedeg>([0-9.\-+]+)</jdedeg>", xml_txt)
            oname = re.search(r"<oname>([^<]+)</oname>", xml_txt)
            otype = re.search(r"<otype>([^<]+)</otype>", xml_txt)
            if jra and jdec:
                rows = [[
                    (oname.group(1).strip() if oname else q),
                    float(jra.group(1)),
                    float(jdec.group(1)),
                    (otype.group(1).strip() if otype else "DSO"),
                    20.0,
                    14.0,
                    0.0,
                    9.5,
                ]]
        except Exception:
            pass

    otype_map = {
        "G": "Spiral Galaxy",
        "GiG": "Spiral Galaxy",
        "GiP": "Spiral Galaxy",
        "IG": "Spiral Galaxy",
        "SyG": "Spiral Galaxy",
        "HII": "Emission Nebula",
        "RNe": "Reflection Nebula",
        "PN": "Planetary Nebula",
        "SNR": "Supernova Remnant",
        "OpC": "Open Cluster",
        "GlC": "Globular Cluster",
        "DNe": "Dark Nebula",
        "GNe": "Emission Nebula",
    }
    results: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for row in rows:
        if not isinstance(row, list) or len(row) < 3:
            continue
        main_id = re.sub(r"\s+", " ", str(row[0] or "")).strip()
        try:
            ra_v = float(row[1])
            dec_v = float(row[2])
        except Exception:
            continue
        if not main_id or main_id.upper() in seen_ids:
            continue
        seen_ids.add(main_id.upper())
        raw_otype = str(row[3] or "").strip() if len(row) > 3 else ""
        maj = float(row[4]) if len(row) > 4 and row[4] is not None else 20.0
        mn = float(row[5]) if len(row) > 5 and row[5] is not None else max(6.0, maj * 0.7)
        has_pa_raw = len(row) > 6 and row[6] is not None
        try:
            pa_num = float(row[6]) if has_pa_raw else 0.0
        except Exception:
            pa_num = 32767.0
        has_pa = has_pa_raw and pa_num != 32767.0 and abs(pa_num) <= 360.0
        pa = ((round(pa_num) % 360) + 360) % 360 if has_pa else 0.0
        mag = float(row[7]) if len(row) > 7 and row[7] is not None else 9.5
        results.append({
            "id": "simbad-" + re.sub(r"[^a-z0-9]+", "-", main_id.lower()).strip("-"),
            "designation": main_id,
            "commonName": q if q.lower() != main_id.lower() else raw_otype or "SIMBAD Object",
            "objectType": otype_map.get(raw_otype, "Emission Nebula" if "Ne" in raw_otype else "Spiral Galaxy" if "G" in raw_otype else "Emission Nebula"),
            "constellation": "SIMBAD",
            "raDeg": ra_v,
            "decDeg": dec_v,
            "majorAxisArcmin": max(2.0, min(300.0, round(maj, 1))),
            "minorAxisArcmin": max(2.0, min(300.0, round(mn, 1))),
            "positionAngleDeg": round(pa, 1),
            "positionAngleFound": bool(has_pa),
            "magnitude": round(mag, 1),
            "source": "SIMBAD TAP",
        })
    results.sort(key=lambda r: -float(r.get("majorAxisArcmin") or 0))
    return results[:12]


def planner_identify_sky_region(
    ra_deg: float,
    dec_deg: float,
    w_deg: float,
    h_deg: float,
    rot_deg: float = 0.0,
) -> dict[str, Any]:
    center_ra = ((float(ra_deg) % 360.0) + 360.0) % 360.0
    center_dec = max(-89.9, min(89.9, float(dec_deg)))
    width_deg = max(0.04, min(8.0, float(w_deg)))
    height_deg = max(0.04, min(8.0, float(h_deg)))
    rotation_deg = ((float(rot_deg or 0.0) % 360.0) + 360.0) % 360.0
    search_radius_deg = min(4.8, max(0.06, (math.hypot(width_deg, height_deg) / 2.0) * 1.18))

    d2r = math.pi / 180.0
    r2d = 180.0 / math.pi
    cos_rot = math.cos(rotation_deg * d2r)
    sin_rot = math.sin(rotation_deg * d2r)
    ra0_rad = center_ra * d2r
    dec0_rad = center_dec * d2r
    sin_dec0 = math.sin(dec0_rad)
    cos_dec0 = math.cos(dec0_rad)

    otype_filter = (
        "'G','GiG','GiP','GiC','IG','BiC','GrG','SyG','Sy1','Sy2','AGN','LIN','LSB',"
        "'HII','RNe','RfN','DNe','GNe','Neb','PN','PN?','SNR','SN?','ISM','Cld','MoC','Glb','Bub','SFR','EmO','HH',"
        "'OpC','GlC','Cl*','As*'"
    )
    adql = (
        "SELECT TOP 300 b.main_id, b.ra, b.dec, b.otype, b.galdim_majaxis, "
        "b.galdim_minaxis, b.galdim_angle, f.V "
        "FROM basic AS b "
        "LEFT JOIN allfluxes AS f ON b.oid = f.oidref "
        f"WHERE CONTAINS(POINT('ICRS', b.ra, b.dec), CIRCLE('ICRS', {center_ra:.5f}, {center_dec:.5f}, {search_radius_deg:.4f})) = 1 "
        f"AND b.otype IN ({otype_filter})"
    )
    adql_idents = (
        "SELECT TOP 140 b.main_id, b.ra, b.dec, b.otype, b.galdim_majaxis, "
        "b.galdim_minaxis, b.galdim_angle, f.V, i.id "
        "FROM basic AS b "
        "JOIN ident AS i ON b.oid = i.oidref "
        "LEFT JOIN allfluxes AS f ON b.oid = f.oidref "
        f"WHERE CONTAINS(POINT('ICRS', b.ra, b.dec), CIRCLE('ICRS', {center_ra:.5f}, {center_dec:.5f}, {search_radius_deg:.4f})) = 1 "
        "AND (i.id LIKE 'VDB %' OR i.id LIKE 'vdB %' OR i.id LIKE 'VdB %' OR i.id LIKE 'Ced %' OR i.id LIKE 'SH 2-%' OR i.id LIKE 'LBN %' OR i.id LIKE 'LDN %' OR i.id LIKE 'GN %' OR i.id LIKE 'DG %')"
    )

    def _run_tap_query(query_txt: str) -> tuple[bool, list[Any], str]:
        q_url = "https://simbad.cfa.harvard.edu/simbad/sim-tap/sync?" + urllib.parse.urlencode({
            "request": "doQuery",
            "lang": "adql",
            "format": "json",
            "query": query_txt,
        })
        try:
            req = urllib.request.Request(q_url, headers={"User-Agent": "AstroHomeSuite/1.3 (Astrophotography Session Planner)"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                payload = json.loads(resp.read().decode("utf-8", errors="replace"))
                return True, (payload.get("data") or []), ""
        except Exception as exc:
            return False, [], f"SIMBAD spatial lookup failed: {exc}"

    ok_otype, otype_rows, err_otype = _run_tap_query(adql)
    ok_ident, ident_rows, err_ident = _run_tap_query(adql_idents)
    tap_ok = ok_otype or ok_ident
    upstream_error = "" if tap_ok else (err_otype or err_ident)

    def _score_ident(ident_id: str) -> int:
        if re.match(r"^vdB\s+\d", ident_id, re.IGNORECASE):
            return 60
        if re.match(r"^SH\s*2-\d", ident_id, re.IGNORECASE):
            return 55
        if re.match(r"^LBN\s+\d+$", ident_id, re.IGNORECASE):
            return 50
        if re.match(r"^LDN\s+\d+$", ident_id, re.IGNORECASE):
            return 48
        if re.match(r"^Ced\s+\d", ident_id, re.IGNORECASE):
            return 45
        if re.match(r"^DG\s+\d", ident_id, re.IGNORECASE):
            return 40
        if re.match(r"^GN\s+", ident_id, re.IGNORECASE):
            return 30
        return 10

    ident_groups: dict[str, dict[str, Any]] = {}
    for row in ident_rows:
        if not isinstance(row, list) or len(row) < 9:
            continue
        raw_main = re.sub(r"\s+", " ", str(row[0] or "")).strip()
        matched_id = re.sub(r"\s+", " ", str(row[8] or "")).strip()
        if not raw_main or not matched_id:
            continue
        mkey = raw_main.upper()
        grp = ident_groups.get(mkey)
        if grp is None:
            ident_groups[mkey] = {"base_row": row, "ident_ids": [matched_id]}
        else:
            if not any(x.upper() == matched_id.upper() for x in grp["ident_ids"]):
                grp["ident_ids"].append(matched_id)

    merged_candidates: list[tuple[list[Any], str | None, list[str]]] = []
    seen_main_ids: set[str] = set()
    keep_main_pat = re.compile(r"^(M\s+\d|NGC\s|IC\s|SH\s*2-|Sh2-|LDN\s+\d+$|LBN\s+\d+$|vdB\s+\d|Abell\s|PK\s|UGC\s|PGC\s)", re.IGNORECASE)

    for mkey, grp in ident_groups.items():
        grp["ident_ids"].sort(key=_score_ident, reverse=True)
        best_ident = grp["ident_ids"][0] if grp["ident_ids"] else None
        raw_main = re.sub(r"\s+", " ", str(grp["base_row"][0] or "")).strip()
        keep_main = bool(keep_main_pat.match(raw_main)) and _score_ident(raw_main) >= _score_ident(best_ident or "")
        primary_ident = None if keep_main else best_ident
        extras = ([raw_main] if primary_ident else []) + [
            x for x in grp["ident_ids"] if x.upper() != (primary_ident or raw_main).upper()
        ]
        seen_main_ids.add(mkey)
        merged_candidates.append((grp["base_row"], primary_ident, extras))

    for row in otype_rows:
        if not isinstance(row, list) or len(row) < 4:
            continue
        raw_main = re.sub(r"\s+", " ", str(row[0] or "")).strip()
        if not raw_main or raw_main.upper() in seen_main_ids:
            continue
        merged_candidates.append((row, None, []))

    def _map_otype(raw_type: str) -> tuple[str, str]:
        t = raw_type.strip().lower()
        if "snr" in t or t == "sn?":
            return "Supernova Remnant", "nebula"
        if t in ("pn", "pn?"):
            return "Planetary Nebula", "nebula"
        if t in ("rne", "rfn"):
            return "Reflection Nebula", "nebula"
        if t in ("dne", "glb"):
            return "Dark Nebula", "nebula"
        if t in ("hii", "emo", "em*", "neb", "gne", "ism", "bub", "cld", "moc", "sfr", "hh"):
            return "Emission Nebula", "nebula"
        if t in ("glc", "gl?"):
            return "Globular Cluster", "cluster"
        if t in ("opc", "cl*", "as*"):
            return "Open Cluster", "cluster"
        if t in ("g", "gig", "gip", "gic", "ig", "bic", "grg", "syg", "sy1", "sy2", "agn", "lin", "lsb") or "gal" in t:
            return "Spiral Galaxy" if t == "g" else "Galaxy", "galaxy"
        return "Deep Sky Object", "other"

    major_pat = re.compile(
        r"^(M\s+\d|NGC\s|IC\s|SH\s*2-|Sh\s*2-|Sh2-|Sharpless|LDN\s|LBN\s|Barnard|B\s+\d|vdB|VdB|Ced\s|Abell\s|ACO\s|Gum\s|RCW\s|PK\s|UGC\s|PGC\s|ESO\s|Arp\s|Mel\s|Cr\s|Collinder|Stock\s|Trumpler|HH\s)",
        re.IGNORECASE,
    )
    dso_otype_pat = re.compile(
        r"^(g|gig|gip|gic|ig|bic|grg|syg|sy1|sy2|agn|lin|lsb|hii|rne|rfn|dne|gne|neb|pn|pn\?|snr|sn\?|ism|cld|moc|glb|bub|sfr|emo|hh|opc|glc|cl\*|as\*)$",
        re.IGNORECASE,
    )

    identified: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    for idx_r, (row, preferred_ident, extra_aliases) in enumerate(merged_candidates):
        if not isinstance(row, list) or len(row) < 4:
            continue
        raw_main = re.sub(r"\s+", " ", str(row[0] or "")).strip()
        try:
            obj_ra = float(row[1])
            obj_dec = float(row[2])
        except Exception:
            continue
        raw_otype = str(row[3] or "").strip()
        if not raw_main or not math.isfinite(obj_ra) or not math.isfinite(obj_dec):
            continue

        ra_rad = obj_ra * d2r
        dec_rad = obj_dec * d2r
        d_ra = ra_rad - ra0_rad
        cos_c = sin_dec0 * math.sin(dec_rad) + cos_dec0 * math.cos(dec_rad) * math.cos(d_ra)
        if cos_c <= 0.1:
            continue
        xi_deg = ((math.cos(dec_rad) * math.sin(d_ra)) / cos_c) * r2d
        eta_deg = ((cos_dec0 * math.sin(dec_rad) - sin_dec0 * math.cos(dec_rad) * math.cos(d_ra)) / cos_c) * r2d

        sx_deg = -xi_deg
        sy_deg = -eta_deg
        lx_deg = sx_deg * cos_rot - sy_deg * sin_rot
        ly_deg = sx_deg * sin_rot + sy_deg * cos_rot

        has_maj = len(row) > 4 and row[4] is not None
        has_min = len(row) > 5 and row[5] is not None
        try:
            maj_raw = float(row[4]) if has_maj else float("nan")
        except Exception:
            maj_raw = float("nan")
        try:
            min_raw = float(row[5]) if has_min else float("nan")
        except Exception:
            min_raw = float("nan")

        has_measured_size = math.isfinite(maj_raw) and maj_raw > 0.0
        border_pad_deg = min(0.12, (maj_raw / 60.0) * 0.35) if has_measured_size else 0.0
        strict_inside = abs(lx_deg) <= (width_deg / 2.0) and abs(ly_deg) <= (height_deg / 2.0)
        if not strict_inside and (abs(lx_deg) > (width_deg / 2.0) + border_pad_deg or abs(ly_deg) > (height_deg / 2.0) + border_pad_deg):
            continue

        is_named = bool(re.match(r"^NAME\s+", raw_main, re.IGNORECASE))
        disp_desig = preferred_ident if preferred_ident else (
            re.sub(r"^NAME\s+", "", raw_main, flags=re.IGNORECASE).strip() if is_named else raw_main
        )
        d_key = disp_desig.upper()
        if d_key in seen_keys:
            continue
        seen_keys.add(d_key)

        mapped_type, cat = _map_otype(raw_otype)
        common_lbl = mapped_type
        has_dso_ot = bool(dso_otype_pat.match(raw_otype))
        if preferred_ident and not has_dso_ot:
            if re.match(r"^(vdB|Ced|DG|GN)\s", preferred_ident, re.IGNORECASE):
                mapped_type, cat = "Reflection Nebula", "nebula"
                common_lbl = f"Reflection Nebula ({raw_main})"
            elif re.match(r"^(SH\s*2-|LBN)\s*", preferred_ident, re.IGNORECASE):
                mapped_type, cat = "Emission Nebula", "nebula"
                common_lbl = f"Emission Nebula ({raw_main})"
            elif re.match(r"^LDN\s", preferred_ident, re.IGNORECASE):
                mapped_type, cat = "Dark Nebula", "nebula"
                common_lbl = f"Dark Nebula ({raw_main})"

        has_pa_raw = len(row) > 6 and row[6] is not None
        try:
            pa_raw = float(row[6]) if has_pa_raw else float("nan")
        except Exception:
            pa_raw = float("nan")
        has_valid_pa = math.isfinite(pa_raw) and pa_raw != 32767.0 and abs(pa_raw) <= 360.0

        has_mag_raw = len(row) > 7 and row[7] is not None
        try:
            mag_raw = float(row[7]) if has_mag_raw else float("nan")
        except Exception:
            mag_raw = float("nan")
        has_mag = math.isfinite(mag_raw)

        maj_arcmin = round(max(0.5, min(480.0, maj_raw)), 1) if has_measured_size else (8.0 if cat == "nebula" else 4.0)
        min_arcmin = round(max(0.5, min(480.0, min_raw)), 1) if (math.isfinite(min_raw) and min_raw > 0.0) else round(maj_arcmin * 0.72, 1)

        low_ot = raw_otype.lower()
        is_major = (
            is_named
            or bool(major_pat.match(disp_desig))
            or low_ot in ("pn", "snr", "glc", "opc")
        )
        comb_aliases = []
        for a in ([raw_main] if is_named else []) + extra_aliases:
            if a and a.upper() != d_key and a not in comb_aliases:
                comb_aliases.append(a)

        identified.append({
            "id": "simbad-reg-" + re.sub(r"[^a-z0-9]+", "-", disp_desig.lower()).strip("-") + f"-{idx_r}",
            "designation": disp_desig,
            "commonName": common_lbl,
            "objectType": mapped_type,
            "category": cat,
            "rawOtype": (f"RNe ({raw_otype})" if (preferred_ident and not has_dso_ot) else raw_otype),
            "constellation": "SIMBAD",
            "raDeg": ((obj_ra % 360.0) + 360.0) % 360.0,
            "decDeg": max(-89.9, min(89.9, obj_dec)),
            "majorAxisArcmin": maj_arcmin,
            "minorAxisArcmin": min_arcmin,
            "hasMeasuredSize": has_measured_size,
            "positionAngleDeg": ((round(pa_raw) % 360) + 360) % 360 if has_valid_pa else 0,
            "positionAngleFound": bool(has_valid_pa),
            "magnitude": round(mag_raw, 1) if has_mag else 12.0,
            "hasMagnitude": has_mag,
            "aliases": comb_aliases,
            "isMajorCatalog": is_major,
            "strictInside": strict_inside,
            "distDeg": round(math.hypot(lx_deg, ly_deg), 4),
            "source": "SIMBAD",
        })

    identified.sort(key=lambda it: (
        0 if it["strictInside"] else 1,
        0 if it["isMajorCatalog"] else 1,
        0 if it["hasMeasuredSize"] else 1,
        -(it["majorAxisArcmin"] if it["hasMeasuredSize"] else 0.0),
        0 if it["hasMagnitude"] else 1,
        it["magnitude"],
        it["distDeg"],
    ))

    res_obj: dict[str, Any] = {
        "centerRaDeg": center_ra,
        "centerDecDeg": center_dec,
        "widthDeg": width_deg,
        "heightDeg": height_deg,
        "rotationDeg": rotation_deg,
        "count": len(identified),
        "tapOk": tap_ok,
        "objects": identified,
    }
    if upstream_error:
        res_obj["error"] = upstream_error
    return res_obj



def ensure_dso_ui_prefs(cfg: dict[str, Any]) -> None:
    raw = cfg.get("dso_ui_prefs")
    src = raw if isinstance(raw, dict) else {}
    try:
        per_page = int(src.get("objects_per_page") or 10)
    except Exception:
        per_page = 10
    per_page = max(1, min(200, per_page))
    try:
        cur_page = int(src.get("current_page") or 1)
    except Exception:
        cur_page = 1
    cur_page = max(1, cur_page)
    sort_by = str(src.get("sort_by") or "name_asc")
    if sort_by not in ("name_asc", "name_desc", "updated_desc", "updated_asc"):
        sort_by = "name_asc"
    category_tab = str(src.get("category_tab") or "All")
    if category_tab not in ("All", "Nebulae", "Galaxies", "Star Clusters", "Planets & Solar", "Images"):
        category_tab = "All"
    type_filter = str(src.get("type_filter") or "All").strip() or "All"
    search_query = str(src.get("search_query") or "")
    updated_at = str(src.get("updated_at") or "").strip()
    cfg["dso_ui_prefs"] = {
        "objects_per_page": per_page,
        "current_page": cur_page,
        "sort_by": sort_by,
        "category_tab": category_tab,
        "type_filter": type_filter,
        "search_query": search_query,
        "updated_at": updated_at,
    }


def ensure_backup_history(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    raw = cfg.get("backup_history")
    if not isinstance(raw, list):
        seeded: list[dict[str, Any]] = []
        for j in (cfg.get("backup_jobs") or []):
            if not isinstance(j, dict):
                continue
            lr = j.get("last_run")
            if not isinstance(lr, dict) or not lr.get("timestamp"):
                continue
            failed = int(lr.get("files_failed") or 0)
            cancelled = bool(lr.get("cancelled", False))
            status = "cancelled" if cancelled else ("errors" if failed > 0 else "ok")
            seeded.append({
                "id": str(lr.get("id") or f"hist-{j.get('id', 'job')}"),
                "job_id": str(j.get("id") or ""),
                "job_name": str(j.get("name") or "Backup Profile"),
                "timestamp": str(lr.get("timestamp") or ""),
                "mode": str(lr.get("mode") or j.get("mode") or "incremental_archive"),
                "dry_run": bool(lr.get("dry_run", False)),
                "cancelled": cancelled,
                "source_path": str(j.get("source_path") or ""),
                "source_type": str(j.get("source_type") or "local_directory"),
                "destination_path": str(j.get("destination_path") or ""),
                "destination_type": str(j.get("destination_type") or "local_directory"),
                "status": status,
                "files_scanned": int(lr.get("files_scanned") or 0),
                "files_copied": int(lr.get("files_copied") or 0),
                "files_skipped": int(lr.get("files_skipped") or 0),
                "files_archived": int(lr.get("files_archived") or 0),
                "files_failed": failed,
                "bytes_transferred": int(lr.get("bytes_transferred") or 0),
                "duration_seconds": float(lr.get("duration_seconds") or 0.0),
                "throughput_mbps": float(lr.get("throughput_mbps") or 0.0),
            })
        seeded.sort(key=lambda r: str(r.get("timestamp") or ""), reverse=True)
        cfg["backup_history"] = seeded[:500]
        return cfg["backup_history"]
    cleaned: list[dict[str, Any]] = []
    for item in raw:
        if isinstance(item, dict) and item.get("timestamp"):
            cleaned.append(item)
    cfg["backup_history"] = cleaned[:500]
    return cfg["backup_history"]


def append_backup_history_entry(cfg: dict[str, Any], entry: dict[str, Any]) -> dict[str, Any]:
    hist = ensure_backup_history(cfg)
    hist.insert(0, entry)
    del hist[500:]
    cfg["backup_history"] = hist
    return entry


def _history_files_path(hist_id: str) -> str:
    safe_id = re.sub(r"[^A-Za-z0-9._-]+", "_", str(hist_id or "")).strip("._") or "unknown"
    return os.path.join(BACKUP_HISTORY_FILES_DIR, f"{safe_id}.json")


def save_history_affected_files(hist_id: str, affected_files: list[dict[str, Any]]) -> None:
    if not hist_id:
        return
    try:
        os.makedirs(BACKUP_HISTORY_FILES_DIR, exist_ok=True)
        fp = _history_files_path(hist_id)
        tmp = fp + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(affected_files, fh)
        os.replace(tmp, fp)
    except Exception:
        pass


def load_history_affected_files(hist_id: str, fallback_entry: Optional[dict[str, Any]] = None) -> list[dict[str, Any]]:
    fp = _history_files_path(hist_id)
    if os.path.isfile(fp):
        try:
            with open(fp, "r", encoding="utf-8") as fh:
                parsed = json.load(fh)
            if isinstance(parsed, list):
                return parsed
        except Exception:
            pass
    if isinstance(fallback_entry, dict) and isinstance(fallback_entry.get("affected_files"), list):
        return fallback_entry.get("affected_files") or []
    return []


def delete_history_affected_files(hist_id: str) -> None:
    try:
        fp = _history_files_path(hist_id)
        if os.path.isfile(fp):
            os.remove(fp)
    except Exception:
        pass


def clear_all_history_affected_files() -> None:
    try:
        if os.path.isdir(BACKUP_HISTORY_FILES_DIR):
            for fname in os.listdir(BACKUP_HISTORY_FILES_DIR):
                fp = os.path.join(BACKUP_HISTORY_FILES_DIR, fname)
                if os.path.isfile(fp):
                    os.remove(fp)
    except Exception:
        pass


def _build_mod_log_entries_from_run(
    history_entry: dict[str, Any],
    affected_files: Optional[list[dict[str, Any]]] = None,
    errors_list: Optional[list[Any]] = None,
) -> list[dict[str, Any]]:
    files = affected_files if isinstance(affected_files, list) else (history_entry.get("affected_files") or [])
    is_restore = history_entry.get("mode") == "restore_from_archive"
    is_dry = bool(history_entry.get("dry_run"))
    op = "dry_run" if is_dry else ("restore" if is_restore else "backup")
    ts = str(history_entry.get("timestamp") or datetime.now().isoformat())
    run_id = str(history_entry.get("id") or f"run-{int(time.time() * 1000)}")
    job_id = str(history_entry.get("job_id") or "")
    job_name = str(history_entry.get("job_name") or "Backup Profile")
    src_root = str(history_entry.get("source_path") or "")
    dst_root = str(history_entry.get("destination_path") or "")
    src_type = str(history_entry.get("source_type") or "local_directory")
    dst_type = str(history_entry.get("destination_type") or "local_directory")
    out: list[dict[str, Any]] = []

    for idx, f in enumerate(files):
        if not isinstance(f, dict):
            continue
        p = str(f.get("path") or "")
        dp = str(f.get("destPath") or f.get("dest_path") or "")
        if not p and not dp:
            continue
        is_mod = f.get("status") == "modified"
        source_path = (dp or src_root) if is_restore else p
        dest_path = p if is_restore else (dp or dst_root)
        arch_path = str(f.get("archivePath") or f.get("archive_path") or "")
        sz = f.get("sizeBytes") if isinstance(f.get("sizeBytes"), (int, float)) else None
        if is_restore:
            out.append({
                "id": f"mod-{run_id}-r-{idx}",
                "timestamp": ts,
                "runId": run_id,
                "jobId": job_id,
                "jobName": job_name,
                "operation": op,
                "action": "restored",
                "affectedSide": "source",
                "sourcePath": source_path,
                "destinationPath": dest_path,
                **({"sizeBytes": int(sz)} if sz is not None else {}),
                "sourceType": src_type,
                "destinationType": dst_type,
                "dryRun": is_dry,
                "note": "Restored file into source from backup" if not is_dry else "Dry run: would restore file into source",
            })
        else:
            if is_mod and not is_dry and arch_path:
                out.append({
                    "id": f"mod-{run_id}-a-{idx}",
                    "timestamp": ts,
                    "runId": run_id,
                    "jobId": job_id,
                    "jobName": job_name,
                    "operation": op,
                    "action": "archived",
                    "affectedSide": "destination",
                    "sourcePath": source_path,
                    "destinationPath": dest_path,
                    "archivePath": arch_path,
                    **({"sizeBytes": int(sz)} if sz is not None else {}),
                    "sourceType": src_type,
                    "destinationType": dst_type,
                    "dryRun": False,
                    "note": "Previous destination version archived safely before overwrite",
                })
            out.append({
                "id": f"mod-{run_id}-b-{idx}",
                "timestamp": ts,
                "runId": run_id,
                "jobId": job_id,
                "jobName": job_name,
                "operation": op,
                "action": "modified" if is_mod else "created",
                "affectedSide": "destination",
                "sourcePath": source_path,
                "destinationPath": dest_path,
                **({"archivePath": arch_path} if arch_path else {}),
                **({"sizeBytes": int(sz)} if sz is not None else {}),
                "sourceType": src_type,
                "destinationType": dst_type,
                "dryRun": is_dry,
                "note": ("Updated modified file in destination" if is_mod else "Copied new file from source to destination") if not is_dry else "Dry run diff preview",
            })

    for idx, err in enumerate(errors_list or []):
        err_dict = err if isinstance(err, dict) else vars(err)
        out.append({
            "id": f"mod-{run_id}-e-{idx}",
            "timestamp": str(err_dict.get("timestamp") or ts),
            "runId": run_id,
            "jobId": job_id,
            "jobName": job_name,
            "operation": op,
            "action": "failed",
            "affectedSide": "source" if is_restore else "destination",
            "sourcePath": str(err_dict.get("source_path") or err_dict.get("sourcePath") or src_root),
            "destinationPath": str(err_dict.get("dest_path") or err_dict.get("destPath") or dst_root),
            "sourceType": src_type,
            "destinationType": dst_type,
            "dryRun": is_dry,
            "note": f"{err_dict.get('error_type') or err_dict.get('errorCode') or 'Error'}: {err_dict.get('message') or 'Operation failed'}",
        })

    if not out and (int(history_entry.get("files_copied") or 0) > 0 or int(history_entry.get("files_archived") or 0) > 0 or int(history_entry.get("files_failed") or 0) > 0):
        out.append({
            "id": f"mod-{run_id}-summary",
            "timestamp": ts,
            "runId": run_id,
            "jobId": job_id,
            "jobName": job_name,
            "operation": op,
            "action": "failed" if int(history_entry.get("files_failed") or 0) > 0 else ("restored" if is_restore else "modified"),
            "affectedSide": "source" if is_restore else "destination",
            "sourcePath": src_root,
            "destinationPath": dst_root,
            "sizeBytes": int(history_entry.get("bytes_transferred") or 0),
            "sourceType": src_type,
            "destinationType": dst_type,
            "dryRun": is_dry,
            "note": str(history_entry.get("note") or ""),
        })
    return out


def save_backup_modification_logs(logs: list[dict[str, Any]]) -> None:
    try:
        os.makedirs(APP_DIR, exist_ok=True)
        sorted_logs = sorted(logs, key=lambda x: str(x.get("timestamp") or ""), reverse=True)[:5000]
        tmp = BACKUP_MOD_LOGS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(sorted_logs, fh)
        os.replace(tmp, BACKUP_MOD_LOGS_FILE)
    except Exception:
        pass


def load_backup_modification_logs(cfg: Optional[dict[str, Any]] = None) -> list[dict[str, Any]]:
    if os.path.isfile(BACKUP_MOD_LOGS_FILE):
        try:
            with open(BACKUP_MOD_LOGS_FILE, "r", encoding="utf-8") as fh:
                parsed = json.load(fh)
            if isinstance(parsed, list):
                return sorted([x for x in parsed if isinstance(x, dict)], key=lambda x: str(x.get("timestamp") or ""), reverse=True)[:5000]
        except Exception:
            pass
    # Backfill once from existing backup_history
    backfilled: list[dict[str, Any]] = []
    hist = ensure_backup_history(cfg) if isinstance(cfg, dict) else []
    for h in hist:
        files_list = load_history_affected_files(str(h.get("id") or ""), h)
        backfilled.extend(_build_mod_log_entries_from_run(h, files_list, []))
    backfilled.sort(key=lambda x: str(x.get("timestamp") or ""), reverse=True)
    if backfilled:
        save_backup_modification_logs(backfilled)
    return backfilled[:5000]


def append_backup_modification_logs(new_entries: list[dict[str, Any]], cfg: Optional[dict[str, Any]] = None) -> list[dict[str, Any]]:
    existing = load_backup_modification_logs(cfg)
    merged = sorted(list(new_entries or []) + existing, key=lambda x: str(x.get("timestamp") or ""), reverse=True)[:5000]
    save_backup_modification_logs(merged)
    return merged


def load_config() -> dict[str, Any]:
    with CONFIG_LOCK:
        base = default_config()
        ensure_session_planner_state(base)
        ensure_dso_ui_prefs(base)
        ensure_backup_history(base)
        if not os.path.isfile(CONFIG_PATH):
            return base
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8-sig") as fh:
                loaded = json.load(fh)
        except Exception:
            return base
        for k, v in base.items():
            if k == "backup_history":
                continue
            loaded.setdefault(k, v)
        if isinstance(loaded.get("wbpp_config"), dict):
            for wk, wv in base["wbpp_config"].items():
                loaded["wbpp_config"].setdefault(wk, wv)
        if isinstance(loaded.get("dso_objects"), list):
            cleaned_objs = []
            for o in loaded["dso_objects"]:
                if str(o.get("image_url") or "").startswith("/src/assets/images/dso_"):
                    continue
                if isinstance(o, dict):
                    o["telescope"] = normalize_default_telescope(o.get("telescope"), o.get("mount"))
                    o["aperture_mm"] = normalize_default_aperture_mm(o.get("aperture_mm"), o.get("focal_length_mm"))
                cleaned_objs.append(o)
            loaded["dso_objects"] = cleaned_objs
        first_job = (loaded.get("backup_jobs") or [{}])[0] if loaded.get("backup_jobs") else {}
        last_bp = loaded.get("last_backup_paths") or {}
        if not loaded.get("default_backup_source"):
            loaded["default_backup_source"] = str(last_bp.get("source_path") or first_job.get("source_path") or "")
        if not loaded.get("default_backup_destination"):
            loaded["default_backup_destination"] = str(last_bp.get("destination_path") or first_job.get("destination_path") or "")
        if not loaded.get("default_backup_destination_type"):
            loaded["default_backup_destination_type"] = str(last_bp.get("destination_type") or first_job.get("destination_type") or "local_directory")
        loaded["maximize_on_startup"] = bool(loaded.get("maximize_on_startup", False))
        loaded["app_skin"] = sanitize_app_skin(loaded.get("app_skin"))
        loaded["left_menu_color_mode"] = sanitize_left_menu_color_mode(loaded.get("left_menu_color_mode"))
        loaded["left_menu_single_color"] = sanitize_hex_color(loaded.get("left_menu_single_color"))
        loaded["sticky_notes"] = sanitize_sticky_notes(loaded.get("sticky_notes"))
        normalize_dso_roots(loaded)
        normalize_desktop_config(loaded)
        ensure_session_planner_state(loaded)
        ensure_dso_ui_prefs(loaded)
        ensure_backup_history(loaded)
        return loaded


def save_config(cfg: dict[str, Any]) -> None:
    with CONFIG_LOCK:
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, indent=2)
        os.replace(tmp, CONFIG_PATH)


MOTION_PROFILE_PREFIX = "motion_profile_"
MOTION_MOVIE_PREFIX = "motion_movie_"
MOTION_OBJECT_CONFIG_PREFIX = "motion_object_"
MOTION_OBJECT_CONFIG_SUFFIX = "_config.json"
MOTION_RECENT_OBJECTS_FILENAME = "motion_recent_objects.json"
MOTION_PLATES_CACHE_DIR = os.path.join(APP_DIR, ".motion_plates_cache")


def _motion_slug(raw: Any, fallback: str = "default") -> str:
    txt = str(raw or "").strip().lower()
    txt = re.sub(r"[^a-z0-9]+", "_", txt).strip("_")[:48]
    return txt or fallback


def _motion_display_name(raw: Any, fallback: str = "Profile") -> str:
    txt = re.sub(r"[\r\n\t\x00]+", " ", str(raw or ""))
    txt = re.sub(r"\s+", " ", txt).strip()[:80]
    return txt or fallback


def _motion_confined_path(base_dir: str, target_path: str) -> str:
    base_real = os.path.realpath(base_dir)
    target_real = os.path.realpath(target_path)
    if not (target_real == base_real or target_real.startswith(base_real + os.sep)):
        raise ValueError("Path escapes configuration directory")
    return target_real


def _motion_profile_path(filename: str) -> str:
    base = os.path.basename(str(filename or "").strip())
    if (
        not base
        or base != filename
        or not base.startswith(MOTION_PROFILE_PREFIX)
        or not base.endswith(".json")
        or not re.match(r"^[A-Za-z0-9_.-]+$", base)
    ):
        raise ValueError("Invalid profile filename")
    return _motion_confined_path(APP_DIR, os.path.join(APP_DIR, base))


def _motion_object_config_path(filename: str) -> str:
    base = os.path.basename(str(filename or "").strip())
    if (
        not base
        or base != filename
        or not base.startswith(MOTION_OBJECT_CONFIG_PREFIX)
        or not base.endswith(MOTION_OBJECT_CONFIG_SUFFIX)
        or not re.match(r"^[A-Za-z0-9_.-]+$", base)
    ):
        raise ValueError("Invalid object configuration filename")
    return _motion_confined_path(APP_DIR, os.path.join(APP_DIR, base))


def _motion_atomic_write_json(target_path: str, payload: Any) -> None:
    tmp = f"{target_path}.{os.getpid()}.{int(time.time() * 1000)}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2)
    os.replace(tmp, target_path)


def _sanitize_profile_settings_dict(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    return {
        k: v
        for k, v in raw.items()
        if k not in ("mergeFadeDurationSec", "mergeTransitionStartPct")
    }


def _sanitize_profile_input_files(raw: Any) -> dict[str, str] | None:
    if not isinstance(raw, dict):
        return None
    limits = (
        ("objectName", 120),
        ("activeLibraryObjectId", 80),
        ("activeLibraryFolderName", 200),
        ("activeRecentObjectId", 80),
        ("starlessFilename", 260),
        ("starsFilename", 260),
        ("starlessPath", 500),
        ("starsPath", 500),
    )
    cleaned: dict[str, str] = {}
    for key, max_len in limits:
        val = raw.get(key)
        if isinstance(val, str) and val.strip():
            cleaned[key] = val.strip()[:max_len]
    return cleaned or None


def list_motion_profiles() -> list[dict[str, Any]]:
    profiles: list[dict[str, Any]] = []
    try:
        for fname in os.listdir(APP_DIR):
            if not (fname.startswith(MOTION_PROFILE_PREFIX) and fname.endswith(".json")):
                continue
            try:
                fpath = _motion_profile_path(fname)
                if not os.path.isfile(fpath):
                    continue
                with open(fpath, "r", encoding="utf-8-sig") as fh:
                    parsed = json.load(fh)
                fallback_name = fname[len(MOTION_PROFILE_PREFIX):-5].replace("_", " ")
                name = _motion_display_name(parsed.get("name") if isinstance(parsed, dict) else "", fallback_name or "Profile")
                raw_settings = parsed.get("settings") if isinstance(parsed, dict) and isinstance(parsed.get("settings"), dict) else (parsed if isinstance(parsed, dict) else {})
                settings = _sanitize_profile_settings_dict(raw_settings)
                input_files = _sanitize_profile_input_files(parsed.get("inputFiles") if isinstance(parsed, dict) else None)
                updated_at = (
                    str(parsed.get("updatedAt"))
                    if isinstance(parsed, dict) and parsed.get("updatedAt")
                    else datetime.fromtimestamp(os.path.getmtime(fpath)).isoformat(timespec="seconds")
                )
                rec: dict[str, Any] = {
                    "id": _motion_slug(fname[:-5], "profile"),
                    "name": name,
                    "filename": fname,
                    "updatedAt": updated_at,
                    "settings": settings,
                }
                if input_files:
                    rec["inputFiles"] = input_files
                profiles.append(rec)
            except Exception:
                continue
    except Exception:
        return []
    profiles.sort(key=lambda p: str(p.get("updatedAt") or ""), reverse=True)
    return profiles


def save_motion_profile(raw_name: str, settings: Any, previous_filename: str = "", raw_input_files: Any = None) -> dict[str, Any]:
    with CONFIG_LOCK:
        name = _motion_display_name(raw_name, "Default Motion Profile")
        filename = f"{MOTION_PROFILE_PREFIX}{_motion_slug(name, 'profile')}.json"
        fpath = _motion_profile_path(filename)
        now_iso = datetime.now().isoformat(timespec="seconds")
        clean_settings = _sanitize_profile_settings_dict(settings)
        clean_input_files = _sanitize_profile_input_files(raw_input_files)
        payload: dict[str, Any] = {
            "version": 1,
            "kind": "aps_motion_profile",
            "name": name,
            "filename": filename,
            "updatedAt": now_iso,
            "settings": clean_settings,
        }
        if clean_input_files:
            payload["inputFiles"] = clean_input_files
        _motion_atomic_write_json(fpath, payload)
        if previous_filename and previous_filename != filename:
            try:
                old_path = _motion_profile_path(previous_filename)
                if os.path.isfile(old_path):
                    os.remove(old_path)
            except Exception:
                pass
        prof_out: dict[str, Any] = {
            "id": _motion_slug(filename[:-5], "profile"),
            "name": name,
            "filename": filename,
            "updatedAt": now_iso,
            "settings": clean_settings,
        }
        if clean_input_files:
            prof_out["inputFiles"] = clean_input_files
        return {
            "profile": prof_out,
            "profiles": list_motion_profiles(),
            "configDir": APP_DIR,
        }


def rename_motion_profile(old_filename: str, raw_new_name: str) -> dict[str, Any]:
    old_path = _motion_profile_path(old_filename)
    if not os.path.isfile(old_path):
        raise FileNotFoundError("Profile not found on disk")
    with open(old_path, "r", encoding="utf-8-sig") as fh:
        existing = json.load(fh)
    settings = existing.get("settings") if isinstance(existing, dict) and isinstance(existing.get("settings"), dict) else (existing if isinstance(existing, dict) else {})
    input_files = existing.get("inputFiles") if isinstance(existing, dict) else None
    return save_motion_profile(raw_new_name, settings, previous_filename=old_filename, raw_input_files=input_files)


def delete_motion_profile(filename: str) -> dict[str, Any]:
    with CONFIG_LOCK:
        fpath = _motion_profile_path(filename)
        if os.path.isfile(fpath):
            os.remove(fpath)
        return {"profiles": list_motion_profiles(), "configDir": APP_DIR}


def _motion_plate_cache_path(obj_id: str, slot: str) -> str:
    safe_id = _motion_slug(obj_id, "obj")
    safe_slot = "stars" if slot == "stars" else "starless"
    return _motion_confined_path(MOTION_PLATES_CACHE_DIR, os.path.join(MOTION_PLATES_CACHE_DIR, f"{safe_id}_{safe_slot}.png"))


def _save_plate_data_url(obj_id: str, slot: str, data_url: Any) -> bool:
    if not isinstance(data_url, str) or not data_url.strip():
        return False
    m = re.match(r"^data:image/(?:png|jpeg|webp);base64,([A-Za-z0-9+/=\s]+)$", data_url.strip())
    if not m:
        return False
    raw_bytes = base64.b64decode(m.group(1))
    if not raw_bytes or len(raw_bytes) > 18 * 1024 * 1024:
        return False
    os.makedirs(MOTION_PLATES_CACHE_DIR, exist_ok=True)
    target = _motion_plate_cache_path(obj_id, slot)
    tmp = f"{target}.{os.getpid()}.{int(time.time() * 1000)}.tmp"
    with open(tmp, "wb") as fh:
        fh.write(raw_bytes)
    os.replace(tmp, target)
    return True


def list_motion_recent_objects() -> list[dict[str, Any]]:
    idx_path = _motion_confined_path(APP_DIR, os.path.join(APP_DIR, MOTION_RECENT_OBJECTS_FILENAME))
    if not os.path.isfile(idx_path):
        return []
    try:
        with open(idx_path, "r", encoding="utf-8-sig") as fh:
            parsed = json.load(fh)
        raw_list = parsed if isinstance(parsed, list) else (parsed.get("objects") if isinstance(parsed, dict) else [])
        if not isinstance(raw_list, list):
            return []
        results: list[dict[str, Any]] = []
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            name = _motion_display_name(item.get("name"), "Untitled Object")
            obj_id = _motion_slug(item.get("id") or name, "obj")
            cfg_fname = str(item.get("configFilename") or f"{MOTION_OBJECT_CONFIG_PREFIX}{_motion_slug(name, 'object')}{MOTION_OBJECT_CONFIG_SUFFIX}")
            cfg_fname = os.path.basename(cfg_fname)
            settings = item.get("settings") if isinstance(item.get("settings"), dict) else {}
            cfg_sl_path = None
            cfg_st_path = None
            cfg_lib_id = None
            cfg_lib_folder = None
            try:
                cpath = _motion_object_config_path(cfg_fname)
                if os.path.isfile(cpath):
                    with open(cpath, "r", encoding="utf-8-sig") as cfh:
                        cjson = json.load(cfh)
                    if isinstance(cjson, dict):
                        if isinstance(cjson.get("settings"), dict):
                            settings = cjson["settings"]
                        if cjson.get("starlessPath"):
                            cfg_sl_path = str(cjson.get("starlessPath"))[:500]
                        if cjson.get("starsPath"):
                            cfg_st_path = str(cjson.get("starsPath"))[:500]
                        if cjson.get("libraryObjectId"):
                            cfg_lib_id = str(cjson.get("libraryObjectId"))[:80]
                        if cjson.get("libraryFolderName"):
                            cfg_lib_folder = str(cjson.get("libraryFolderName"))[:200]
            except Exception:
                pass
            has_cached_sl = os.path.isfile(_motion_plate_cache_path(obj_id, "starless"))
            has_cached_st = os.path.isfile(_motion_plate_cache_path(obj_id, "stars"))
            results.append({
                "id": obj_id,
                "name": name,
                "libraryObjectId": cfg_lib_id or (str(item.get("libraryObjectId") or "")[:80] or None),
                "libraryFolderName": cfg_lib_folder or (str(item.get("libraryFolderName") or "")[:200] or None),
                "starlessFilename": str(item.get("starlessFilename") or "starless.png")[:260],
                "starsFilename": str(item.get("starsFilename") or "stars.png")[:260],
                "starlessPath": cfg_sl_path or (str(item.get("starlessPath") or "")[:500] or None),
                "starsPath": cfg_st_path or (str(item.get("starsPath") or "")[:500] or None),
                "sampleId": str(item.get("sampleId") or "")[:40] or None,
                "starlessWidth": max(1, int(item.get("starlessWidth") or 1280)),
                "starlessHeight": max(1, int(item.get("starlessHeight") or 720)),
                "starsWidth": max(1, int(item.get("starsWidth") or 1280)),
                "starsHeight": max(1, int(item.get("starsHeight") or 720)),
                "configFilename": cfg_fname,
                "profileName": str(item.get("profileName") or "")[:80] or None,
                "settings": settings,
                "savedAt": str(item.get("savedAt") or ""),
                "lastSeenAt": str(item.get("lastSeenAt") or ""),
                "hasCachedStarless": has_cached_sl,
                "hasCachedStars": has_cached_st,
            })
        results.sort(key=lambda o: str(o.get("lastSeenAt") or ""), reverse=True)
        return results
    except Exception:
        return []


def save_motion_recent_object(body: dict[str, Any]) -> dict[str, Any]:
    with CONFIG_LOCK:
        existing = list_motion_recent_objects()
        name = _motion_display_name(body.get("name"), "Untitled Object")
        obj_id = _motion_slug(body.get("id") or name, f"obj_{int(time.time())}")
        cfg_fname = f"{MOTION_OBJECT_CONFIG_PREFIX}{_motion_slug(name, 'object')}{MOTION_OBJECT_CONFIG_SUFFIX}"
        cfg_path = _motion_object_config_path(cfg_fname)
        now_iso = datetime.now().isoformat(timespec="seconds")

        if body.get("clearCachedStarless"):
            try:
                csl = _motion_plate_cache_path(obj_id, "starless")
                if os.path.isfile(csl):
                    os.remove(csl)
            except Exception:
                pass
        if body.get("clearCachedStars"):
            try:
                cst = _motion_plate_cache_path(obj_id, "stars")
                if os.path.isfile(cst):
                    os.remove(cst)
            except Exception:
                pass

        wrote_sl = _save_plate_data_url(obj_id, "starless", body.get("starlessDataUrl"))
        wrote_st = _save_plate_data_url(obj_id, "stars", body.get("starsDataUrl"))
        has_cached_sl = wrote_sl or os.path.isfile(_motion_plate_cache_path(obj_id, "starless"))
        has_cached_st = wrote_st or os.path.isfile(_motion_plate_cache_path(obj_id, "stars"))

        starless_fn = str(body.get("starlessFilename") or "starless.png")[:260]
        stars_fn = str(body.get("starsFilename") or "stars.png")[:260]
        req_lib_id = str(body.get("libraryObjectId") or "").strip()[:80] or None
        req_lib_folder = str(body.get("libraryFolderName") or "").strip()[:200] or None
        prev_match = next(
            (
                o for o in existing
                if o.get("id") == obj_id or (req_lib_id and o.get("libraryObjectId") == req_lib_id)
            ),
            None,
        )
        lib_id = req_lib_id or (prev_match.get("libraryObjectId") if prev_match else None)
        lib_folder = req_lib_folder or (prev_match.get("libraryFolderName") if prev_match else None)
        if "starlessPath" in body:
            starless_path = str(body.get("starlessPath") or "").strip()[:500] or None
        else:
            starless_path = (prev_match.get("starlessPath") if prev_match else None) or None
        if "starsPath" in body:
            stars_path = str(body.get("starsPath") or "").strip()[:500] or None
        else:
            stars_path = (prev_match.get("starsPath") if prev_match else None) or None
        sample_id = str(body.get("sampleId") or "")[:40] or None

        _motion_atomic_write_json(cfg_path, {
            "version": 1,
            "kind": "aps_motion_object_plates",
            "id": obj_id,
            "objectName": name,
            "libraryObjectId": lib_id,
            "libraryFolderName": lib_folder,
            "starlessFilename": starless_fn,
            "starsFilename": stars_fn,
            "starlessPath": starless_path,
            "starsPath": stars_path,
            "sampleId": sample_id,
            "updatedAt": now_iso,
        })

        record = {
            "id": obj_id,
            "name": name,
            "libraryObjectId": lib_id,
            "libraryFolderName": lib_folder,
            "starlessFilename": starless_fn,
            "starsFilename": stars_fn,
            "starlessPath": starless_path,
            "starsPath": stars_path,
            "sampleId": sample_id,
            "starlessWidth": max(1, int(body.get("starlessWidth") or 1280)),
            "starlessHeight": max(1, int(body.get("starlessHeight") or 720)),
            "starsWidth": max(1, int(body.get("starsWidth") or 1280)),
            "starsHeight": max(1, int(body.get("starsHeight") or 720)),
            "configFilename": cfg_fname,
            "savedAt": (prev_match.get("savedAt") if prev_match else None) or now_iso,
            "lastSeenAt": now_iso,
            "hasCachedStarless": has_cached_sl,
            "hasCachedStars": has_cached_st,
        }

        norm_key = f"{name.lower()}::{starless_fn.lower()}::{stars_fn.lower()}"
        filtered = [
            o for o in existing
            if o.get("id") != obj_id
            and not (lib_id and o.get("libraryObjectId") == lib_id)
            and f"{str(o.get('name') or '').lower()}::{str(o.get('starlessFilename') or '').lower()}::{str(o.get('starsFilename') or '').lower()}" != norm_key
        ]
        next_list = [record] + filtered
        next_list = next_list[:25]
        idx_path = _motion_confined_path(APP_DIR, os.path.join(APP_DIR, MOTION_RECENT_OBJECTS_FILENAME))
        _motion_atomic_write_json(idx_path, {"version": 1, "updatedAt": now_iso, "objects": next_list})
        return {"object": record, "objects": next_list, "configDir": APP_DIR}


def touch_motion_recent_object(obj_id: str) -> dict[str, Any]:
    with CONFIG_LOCK:
        existing = list_motion_recent_objects()
        safe_id = _motion_slug(obj_id, "")
        found = next((o for o in existing if o.get("id") in (obj_id, safe_id)), None)
        if not found:
            raise FileNotFoundError("Saved object not found")
        now_iso = datetime.now().isoformat(timespec="seconds")
        updated = dict(found)
        updated["lastSeenAt"] = now_iso
        next_list = [updated] + [o for o in existing if o.get("id") != found.get("id")]
        idx_path = _motion_confined_path(APP_DIR, os.path.join(APP_DIR, MOTION_RECENT_OBJECTS_FILENAME))
        _motion_atomic_write_json(idx_path, {"version": 1, "updatedAt": now_iso, "objects": next_list[:25]})
        return {"object": updated, "objects": next_list[:25], "configDir": APP_DIR}


def delete_motion_recent_object(obj_id: str) -> dict[str, Any]:
    with CONFIG_LOCK:
        existing = list_motion_recent_objects()
        safe_id = _motion_slug(obj_id, "")
        found = next((o for o in existing if o.get("id") in (obj_id, safe_id)), None)
        next_list = [o for o in existing if o.get("id") not in (obj_id, safe_id)]
        if found:
            try:
                cpath = _motion_object_config_path(str(found.get("configFilename") or ""))
                if os.path.isfile(cpath):
                    os.remove(cpath)
            except Exception:
                pass
            for slot in ("starless", "stars"):
                try:
                    p = _motion_plate_cache_path(str(found.get("id") or ""), slot)
                    if os.path.isfile(p):
                        os.remove(p)
                except Exception:
                    pass
        idx_path = _motion_confined_path(APP_DIR, os.path.join(APP_DIR, MOTION_RECENT_OBJECTS_FILENAME))
        _motion_atomic_write_json(idx_path, {"version": 1, "updatedAt": datetime.now().isoformat(timespec="seconds"), "objects": next_list})
        return {"objects": next_list, "configDir": APP_DIR}


MOTION_LAST_CONFIG_FILENAME = "motion_last_config.json"


def load_motion_last_config() -> dict[str, Any] | None:
    p = _motion_confined_path(APP_DIR, os.path.join(APP_DIR, MOTION_LAST_CONFIG_FILENAME))
    if not os.path.isfile(p):
        return None
    try:
        with open(p, "r", encoding="utf-8-sig") as fh:
            parsed = json.load(fh)
        if not isinstance(parsed, dict):
            return None
        settings = parsed.get("settings") if isinstance(parsed.get("settings"), dict) else parsed
        sel_fn = str(parsed.get("selectedProfileFilename") or "").strip()
        if sel_fn and not sel_fn.startswith(MOTION_PROFILE_PREFIX):
            sel_fn = ""
        sel_mv = str(parsed.get("selectedMovieFilename") or "").strip()
        if sel_mv and not (sel_mv.startswith(MOTION_MOVIE_PREFIX) and sel_mv.endswith(".json")):
            sel_mv = ""
        return {
            "settings": settings,
            "profileName": _motion_display_name(parsed.get("profileName"), "") if parsed.get("profileName") else None,
            "selectedProfileFilename": os.path.basename(sel_fn) if sel_fn else None,
            "selectedMovieFilename": os.path.basename(sel_mv) if sel_mv else None,
            "movieName": _motion_display_name(parsed.get("movieName"), "") if parsed.get("movieName") else None,
            "activeRecentObjectId": _motion_slug(parsed.get("activeRecentObjectId"), "") if parsed.get("activeRecentObjectId") else None,
            "activeLibraryObjectId": str(parsed.get("activeLibraryObjectId") or "").strip()[:80] or None,
            "objectName": _motion_display_name(parsed.get("objectName"), "") if parsed.get("objectName") else None,
            "starlessPath": str(parsed.get("starlessPath") or "").strip()[:500] or None,
            "starsPath": str(parsed.get("starsPath") or "").strip()[:500] or None,
            "updatedAt": str(parsed.get("updatedAt") or ""),
        }
    except Exception:
        return None


def save_motion_last_config(body: dict[str, Any]) -> dict[str, Any]:
    with CONFIG_LOCK:
        now_iso = datetime.now().isoformat(timespec="seconds")
        clean_settings = body.get("settings") if isinstance(body.get("settings"), dict) else {}
        sel_fn = str(body.get("selectedProfileFilename") or "").strip()
        if sel_fn and not sel_fn.startswith(MOTION_PROFILE_PREFIX):
            sel_fn = ""
        sel_mv = str(body.get("selectedMovieFilename") or "").strip()
        if sel_mv and not (sel_mv.startswith(MOTION_MOVIE_PREFIX) and sel_mv.endswith(".json")):
            sel_mv = ""
        record = {
            "settings": clean_settings,
            "profileName": _motion_display_name(body.get("profileName"), "") if body.get("profileName") else None,
            "selectedProfileFilename": os.path.basename(sel_fn) if sel_fn else None,
            "selectedMovieFilename": os.path.basename(sel_mv) if sel_mv else None,
            "movieName": _motion_display_name(body.get("movieName"), "") if body.get("movieName") else None,
            "activeRecentObjectId": _motion_slug(body.get("activeRecentObjectId"), "") if body.get("activeRecentObjectId") else None,
            "activeLibraryObjectId": str(body.get("activeLibraryObjectId") or "").strip()[:80] or None,
            "objectName": _motion_display_name(body.get("objectName"), "") if body.get("objectName") else None,
            "starlessPath": str(body.get("starlessPath") or "").strip()[:500] or None,
            "starsPath": str(body.get("starsPath") or "").strip()[:500] or None,
            "updatedAt": now_iso,
        }
        p = _motion_confined_path(APP_DIR, os.path.join(APP_DIR, MOTION_LAST_CONFIG_FILENAME))
        _motion_atomic_write_json(p, {"version": 1, "kind": "aps_motion_last_config", **record})
        return {"lastConfig": record, "configDir": APP_DIR}


def _motion_movie_path(filename: str) -> str:
    base = os.path.basename(str(filename or "").strip())
    if (
        not base
        or base != filename
        or not base.startswith(MOTION_MOVIE_PREFIX)
        or not base.endswith(".json")
        or not re.match(r"^[A-Za-z0-9_.-]+$", base)
    ):
        raise ValueError("Invalid movie filename")
    return _motion_confined_path(APP_DIR, os.path.join(APP_DIR, base))


def _motion_movie_cache_prefix(movie_slug: str) -> str:
    clean_movie = _motion_slug(movie_slug, "movie")[:24]
    return f"mov_{clean_movie}"


def _motion_movie_active_cache_key(movie_slug: str) -> str:
    return f"{_motion_movie_cache_prefix(movie_slug)}_active"[:48]


def _motion_movie_clip_cache_key(movie_slug: str, idx: int, clip_id_or_name: str) -> str:
    prefix = _motion_movie_cache_prefix(movie_slug)
    clip_part = _motion_slug(clip_id_or_name or f"c{idx}", f"c{idx}")[:16]
    return f"{prefix}_c{idx}_{clip_part}"[:48]


def _motion_clamp_float(val: Any, lo: float, hi: float, fallback: float, decimals: int = 3) -> float:
    try:
        n = float(val)
        if not math.isfinite(n):
            return fallback
        return round(max(lo, min(hi, n)), decimals)
    except Exception:
        return fallback


def _motion_clamp_dim(val: Any, fallback: int) -> int:
    try:
        n = int(round(float(val)))
        if n <= 0:
            return fallback
        return max(1, min(16384, n))
    except Exception:
        return fallback


def _motion_decode_plate_data_url(data_url: Any) -> bytes | None:
    if not isinstance(data_url, str) or not data_url.strip():
        return None
    m = re.match(r"^data:image/(?:png|jpeg|webp);base64,([A-Za-z0-9+/=\s]+)$", data_url.strip())
    if not m:
        return None
    try:
        raw_bytes = base64.b64decode(m.group(1))
    except Exception:
        return None
    if not raw_bytes or len(raw_bytes) > 18 * 1024 * 1024:
        return None
    return raw_bytes


def _motion_read_cached_plate_bytes(cache_key: str, slot: str) -> bytes | None:
    if not cache_key:
        return None
    try:
        p = _motion_plate_cache_path(cache_key, slot)
        if os.path.isfile(p):
            with open(p, "rb") as fh:
                return fh.read()
    except Exception:
        pass
    return None


def _motion_plate_cache_exists(cache_key: str | None, recent_obj_id: str | None, slot: str) -> bool:
    for candidate in (cache_key, recent_obj_id):
        if candidate:
            try:
                if os.path.isfile(_motion_plate_cache_path(str(candidate), slot)):
                    return True
            except Exception:
                pass
    return False


def _motion_delete_movie_cache_by_prefix(cache_prefix: str) -> None:
    if not cache_prefix or not os.path.isdir(MOTION_PLATES_CACHE_DIR):
        return
    try:
        for fname in os.listdir(MOTION_PLATES_CACHE_DIR):
            if fname.startswith(f"{cache_prefix}_") and fname.endswith(".png"):
                try:
                    p = _motion_confined_path(MOTION_PLATES_CACHE_DIR, os.path.join(MOTION_PLATES_CACHE_DIR, fname))
                    if os.path.isfile(p):
                        os.remove(p)
                except Exception:
                    pass
    except Exception:
        pass


def _motion_sanitize_movie_active_object(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    name = _motion_display_name(raw.get("name"), "Untitled Object")
    sl_fn = str(raw.get("starlessFilename") or "").strip()[:260]
    st_fn = str(raw.get("starsFilename") or "").strip()[:260]
    sl_path = str(raw.get("starlessPath") or "").strip()[:500] or None
    st_path = str(raw.get("starsPath") or "").strip()[:500] or None
    lib_id = str(raw.get("libraryObjectId") or "").strip()[:80] or None
    lib_folder = str(raw.get("libraryFolderName") or "").strip()[:200] or None
    rec_id = str(raw.get("recentObjectId") or "").strip()[:80] or None
    cache_key = str(raw.get("cacheKey") or "").strip()[:64] or None
    has_content = any([lib_id, rec_id, sl_path, st_path, bool(raw.get("hasCachedStarless")), bool(raw.get("hasCachedStars")), bool(sl_fn), bool(st_fn)])
    if not has_content:
        return None
    out = {
        "name": name,
        "libraryObjectId": lib_id,
        "libraryFolderName": lib_folder,
        "recentObjectId": rec_id,
        "starlessFilename": sl_fn or "starless.png",
        "starsFilename": st_fn or "stars.png",
        "starlessPath": sl_path,
        "starsPath": st_path,
        "starlessWidth": _motion_clamp_dim(raw.get("starlessWidth"), 1280),
        "starlessHeight": _motion_clamp_dim(raw.get("starlessHeight"), 720),
        "starsWidth": _motion_clamp_dim(raw.get("starsWidth"), 1280),
        "starsHeight": _motion_clamp_dim(raw.get("starsHeight"), 720),
        "cacheKey": cache_key,
        "hasCachedStarless": bool(raw.get("hasCachedStarless")),
        "hasCachedStars": bool(raw.get("hasCachedStars")),
    }
    if raw.get("destinationZoom") is not None:
        out["destinationZoom"] = _motion_clamp_float(raw.get("destinationZoom"), 1.0, 12.0, 1.45, 2)
    if raw.get("endCenterX") is not None:
        out["endCenterX"] = _motion_clamp_float(raw.get("endCenterX"), 0.0, 1.0, 0.5, 3)
    if raw.get("endCenterY") is not None:
        out["endCenterY"] = _motion_clamp_float(raw.get("endCenterY"), 0.0, 1.0, 0.5, 3)
    if raw.get("cameraRollDeg") is not None:
        out["cameraRollDeg"] = _motion_clamp_float(raw.get("cameraRollDeg"), -360.0, 360.0, 0.0, 1)
    return out


def _motion_sanitize_movie_clip(raw: Any, settings: dict[str, Any], idx: int = 0) -> dict[str, Any]:
    obj = raw if isinstance(raw, dict) else {}
    def_dur = _motion_clamp_float(settings.get("durationSec"), 1.0, 60.0, 8.0, 1)
    is_crop_end = settings.get("endViewMode") == "target_crop"
    raw_def_zoom = settings.get("nebulaZoom")
    if is_crop_end:
        try:
            cw = float(settings.get("cropWidth") or 0)
            if cw > 0:
                raw_def_zoom = 1.0 / cw
        except Exception:
            pass
    def_zoom = _motion_clamp_float(raw_def_zoom, 1.0, 12.0, 1.45, 2)
    raw_def_cx = settings.get("cropCenterX") if is_crop_end and settings.get("cropCenterX") is not None else settings.get("focalPointX")
    raw_def_cy = settings.get("cropCenterY") if is_crop_end and settings.get("cropCenterY") is not None else settings.get("focalPointY")
    def_cx = _motion_clamp_float(raw_def_cx, 0.0, 1.0, 0.5, 3)
    def_cy = _motion_clamp_float(raw_def_cy, 0.0, 1.0, 0.5, 3)
    def_roll = _motion_clamp_float(settings.get("cameraRollDeg"), -360.0, 360.0, 2.5, 1)
    clip_id = str(obj.get("id") or "").strip()[:80] or f"clip-{idx + 1}"
    def_t_start = _motion_clamp_float(settings.get("mergeTransitionStartPct"), 10.0, 100.0, 85.0, 0)
    raw_t_start = obj.get("transitionStartPct")
    if raw_t_start is not None and str(raw_t_start).strip() != "":
        t_start = int(round(_motion_clamp_float(raw_t_start, 10.0, 100.0, def_t_start, 0)))
    else:
        t_start = int(round(def_t_start))
    def_t_fade_in = max(0.0, min(90.0, 100.0 - float(t_start)))
    raw_t_fade_in = obj.get("transitionFadeInPct")
    if raw_t_fade_in is not None and str(raw_t_fade_in).strip() != "":
        t_fade_in = int(round(_motion_clamp_float(raw_t_fade_in, 0.0, 90.0, def_t_fade_in, 0)))
    else:
        t_fade_in = int(round(def_t_fade_in))
    res = {
        "id": clip_id,
        "name": _motion_display_name(obj.get("name"), f"Object {idx + 1}"),
        "libraryObjectId": str(obj.get("libraryObjectId") or "").strip()[:80] or None,
        "libraryFolderName": str(obj.get("libraryFolderName") or "").strip()[:200] or None,
        "recentObjectId": str(obj.get("recentObjectId") or "").strip()[:80] or None,
        "starlessFilename": str(obj.get("starlessFilename") or "").strip()[:260] or "starless.png",
        "starsFilename": str(obj.get("starsFilename") or "").strip()[:260] or "stars.png",
        "starlessPath": str(obj.get("starlessPath") or "").strip()[:500] or None,
        "starsPath": str(obj.get("starsPath") or "").strip()[:500] or None,
        "starlessWidth": _motion_clamp_dim(obj.get("starlessWidth"), 1280),
        "starlessHeight": _motion_clamp_dim(obj.get("starlessHeight"), 720),
        "starsWidth": _motion_clamp_dim(obj.get("starsWidth"), 1280),
        "starsHeight": _motion_clamp_dim(obj.get("starsHeight"), 720),
        "durationSec": _motion_clamp_float(obj.get("durationSec"), 1.0, 60.0, def_dur, 1),
        "destinationZoom": _motion_clamp_float(obj.get("destinationZoom"), 1.0, 12.0, def_zoom, 2),
        "endCenterX": _motion_clamp_float(obj.get("endCenterX"), 0.0, 1.0, def_cx, 3),
        "endCenterY": _motion_clamp_float(obj.get("endCenterY"), 0.0, 1.0, def_cy, 3),
        "cameraRollDeg": _motion_clamp_float(obj.get("cameraRollDeg"), -360.0, 360.0, def_roll, 1),
        "transitionStartPct": t_start,
        "transitionFadeInPct": t_fade_in,
        "cacheKey": str(obj.get("cacheKey") or "").strip()[:64] or None,
        "hasCachedStarless": bool(obj.get("hasCachedStarless")),
        "hasCachedStars": bool(obj.get("hasCachedStars")),
    }
    return res


def _motion_hydrate_movie_cache_flags(movie: dict[str, Any]) -> dict[str, Any]:
    active_obj = movie.get("activeObject")
    if isinstance(active_obj, dict):
        active_obj = {
            **active_obj,
            "hasCachedStarless": _motion_plate_cache_exists(active_obj.get("cacheKey"), active_obj.get("recentObjectId"), "starless"),
            "hasCachedStars": _motion_plate_cache_exists(active_obj.get("cacheKey"), active_obj.get("recentObjectId"), "stars"),
        }
    clips = []
    for c in (movie.get("clips") or []):
        if not isinstance(c, dict):
            continue
        clips.append({
            **c,
            "hasCachedStarless": _motion_plate_cache_exists(c.get("cacheKey"), c.get("recentObjectId"), "starless"),
            "hasCachedStars": _motion_plate_cache_exists(c.get("cacheKey"), c.get("recentObjectId"), "stars"),
        })
    return {**movie, "activeObject": active_obj, "clips": clips}


def _motion_sanitize_movie_record(raw: Any, filename_override: str = "") -> dict[str, Any]:
    obj = raw if isinstance(raw, dict) else {}
    settings = obj.get("settings") if isinstance(obj.get("settings"), dict) else {}
    raw_fn = str(filename_override or obj.get("filename") or "").strip()[:140]
    fallback_name = ""
    if raw_fn.startswith(MOTION_MOVIE_PREFIX):
        stem = raw_fn[len(MOTION_MOVIE_PREFIX):-5] if raw_fn.endswith(".json") else raw_fn[len(MOTION_MOVIE_PREFIX):]
        fallback_name = stem.replace("_", " ")
    name = _motion_display_name(obj.get("name"), fallback_name or "Untitled Movie")
    filename = raw_fn if (raw_fn.startswith(MOTION_MOVIE_PREFIX) and raw_fn.endswith(".json")) else f"{MOTION_MOVIE_PREFIX}{_motion_slug(name, 'movie')}.json"
    raw_clips = obj.get("clips") if isinstance(obj.get("clips"), list) else []
    clips = [_motion_sanitize_movie_clip(c, settings, idx) for idx, c in enumerate(raw_clips)]
    merge_enabled = bool(obj.get("mergeEnabled")) and len(clips) >= 2
    now_iso = datetime.now().isoformat(timespec="seconds")
    created_at = str(obj.get("createdAt") or obj.get("updatedAt") or now_iso)[:64]
    updated_at = str(obj.get("updatedAt") or now_iso)[:64]
    sel_prof = str(obj.get("selectedProfileFilename") or "").strip()[:140]
    if sel_prof and not sel_prof.startswith(MOTION_PROFILE_PREFIX):
        sel_prof = ""
    return _motion_hydrate_movie_cache_flags({
        "id": _motion_slug(filename[:-5], "movie"),
        "name": name,
        "filename": filename,
        "createdAt": created_at,
        "updatedAt": updated_at,
        "profileName": _motion_display_name(obj.get("profileName"), "") if obj.get("profileName") else None,
        "selectedProfileFilename": os.path.basename(sel_prof) if sel_prof else None,
        "settings": settings,
        "mergeEnabled": merge_enabled,
        "activeObject": _motion_sanitize_movie_active_object(obj.get("activeObject")),
        "clips": clips,
    })


def list_motion_movies() -> list[dict[str, Any]]:
    movies: list[dict[str, Any]] = []
    try:
        for fname in os.listdir(APP_DIR):
            if not (fname.startswith(MOTION_MOVIE_PREFIX) and fname.endswith(".json")):
                continue
            try:
                fpath = _motion_movie_path(fname)
                if not os.path.isfile(fpath):
                    continue
                with open(fpath, "r", encoding="utf-8-sig") as fh:
                    parsed = json.load(fh)
                movies.append(_motion_sanitize_movie_record(parsed, fname))
            except Exception:
                continue
    except Exception:
        return []
    movies.sort(key=lambda m: str(m.get("updatedAt") or ""), reverse=True)
    return movies


def load_motion_movie(filename: str) -> dict[str, Any]:
    fpath = _motion_movie_path(filename)
    if not os.path.isfile(fpath):
        raise FileNotFoundError("Movie not found on disk")
    with open(fpath, "r", encoding="utf-8-sig") as fh:
        parsed = json.load(fh)
    return _motion_sanitize_movie_record(parsed, os.path.basename(fpath))


def save_motion_movie(body: dict[str, Any]) -> dict[str, Any]:
    with CONFIG_LOCK:
        name = _motion_display_name(body.get("name"), "Untitled Movie")
        movie_slug = _motion_slug(name, "movie")
        filename = f"{MOTION_MOVIE_PREFIX}{movie_slug}.json"
        fpath = _motion_movie_path(filename)
        target_prefix = _motion_movie_cache_prefix(movie_slug)
        now_iso = datetime.now().isoformat(timespec="seconds")
        previous_filename = str(body.get("previousFilename") or "").strip()

        created_at = now_iso
        probe_fn = previous_filename if previous_filename else filename
        try:
            probe_path = _motion_movie_path(probe_fn)
            if os.path.isfile(probe_path):
                with open(probe_path, "r", encoding="utf-8-sig") as fh:
                    prev_parsed = json.load(fh)
                if isinstance(prev_parsed, dict) and prev_parsed.get("createdAt"):
                    created_at = str(prev_parsed["createdAt"])[:64]
        except Exception:
            pass

        settings = body.get("settings") if isinstance(body.get("settings"), dict) else {}
        staged_buffers: dict[str, bytes] = {}

        def _read_source_or_data(data_url: Any, src_key: str | None, recent_id: str | None, slot: str) -> bytes | None:
            direct = _motion_decode_plate_data_url(data_url)
            if direct:
                return direct
            if src_key:
                buf = _motion_read_cached_plate_bytes(src_key, slot)
                if buf:
                    return buf
            if recent_id:
                buf = _motion_read_cached_plate_bytes(recent_id, slot)
                if buf:
                    return buf
            return None

        sanitized_active = None
        raw_active = body.get("activeObject")
        if isinstance(raw_active, dict):
            base_active = _motion_sanitize_movie_active_object(raw_active)
            if base_active:
                active_key = _motion_movie_active_cache_key(movie_slug)
                src_key = str(raw_active.get("sourceCacheKey") or base_active.get("cacheKey") or "").strip() or None
                sl_buf = _read_source_or_data(raw_active.get("starlessDataUrl"), src_key, base_active.get("recentObjectId"), "starless")
                st_buf = _read_source_or_data(raw_active.get("starsDataUrl"), src_key, base_active.get("recentObjectId"), "stars")
                if sl_buf:
                    staged_buffers[_motion_plate_cache_path(active_key, "starless")] = sl_buf
                if st_buf:
                    staged_buffers[_motion_plate_cache_path(active_key, "stars")] = st_buf
                sanitized_active = {
                    **base_active,
                    "cacheKey": active_key,
                    "hasCachedStarless": bool(sl_buf),
                    "hasCachedStars": bool(st_buf),
                }

        raw_clips = body.get("clips") if isinstance(body.get("clips"), list) else []
        sanitized_clips: list[dict[str, Any]] = []
        for idx, raw_clip in enumerate(raw_clips):
            base_clip = _motion_sanitize_movie_clip(raw_clip, settings, idx)
            clip_key = _motion_movie_clip_cache_key(movie_slug, idx, str(base_clip.get("id") or base_clip.get("name") or f"c{idx}"))
            src_key = (
                str(raw_clip.get("sourceCacheKey") or "").strip()
                if isinstance(raw_clip, dict) and raw_clip.get("sourceCacheKey")
                else (str(base_clip.get("cacheKey") or "").strip() or None)
            )
            sl_buf = _read_source_or_data(raw_clip.get("starlessDataUrl") if isinstance(raw_clip, dict) else None, src_key, base_clip.get("recentObjectId"), "starless")
            st_buf = _read_source_or_data(raw_clip.get("starsDataUrl") if isinstance(raw_clip, dict) else None, src_key, base_clip.get("recentObjectId"), "stars")
            if sl_buf:
                staged_buffers[_motion_plate_cache_path(clip_key, "starless")] = sl_buf
            if st_buf:
                staged_buffers[_motion_plate_cache_path(clip_key, "stars")] = st_buf
            sanitized_clips.append({
                **base_clip,
                "cacheKey": clip_key,
                "hasCachedStarless": bool(sl_buf),
                "hasCachedStars": bool(st_buf),
            })

        if previous_filename and previous_filename != filename:
            try:
                old_slug = previous_filename[len(MOTION_MOVIE_PREFIX):-5]
                _motion_delete_movie_cache_by_prefix(_motion_movie_cache_prefix(old_slug))
            except Exception:
                pass
        _motion_delete_movie_cache_by_prefix(target_prefix)

        if staged_buffers:
            os.makedirs(MOTION_PLATES_CACHE_DIR, exist_ok=True)
            for dest_path, raw_bytes in staged_buffers.items():
                tmp_path = f"{dest_path}.{os.getpid()}.{int(time.time() * 1000)}.tmp"
                with open(tmp_path, "wb") as fh:
                    fh.write(raw_bytes)
                os.replace(tmp_path, dest_path)

        sel_prof = str(body.get("selectedProfileFilename") or "").strip()[:140]
        if sel_prof and not sel_prof.startswith(MOTION_PROFILE_PREFIX):
            sel_prof = ""
        movie_record = {
            "id": _motion_slug(filename[:-5], "movie"),
            "name": name,
            "filename": filename,
            "createdAt": created_at,
            "updatedAt": now_iso,
            "profileName": _motion_display_name(body.get("profileName"), "") if body.get("profileName") else None,
            "selectedProfileFilename": os.path.basename(sel_prof) if sel_prof else None,
            "settings": settings,
            "mergeEnabled": bool(body.get("mergeEnabled")) and len(sanitized_clips) >= 2,
            "activeObject": sanitized_active,
            "clips": sanitized_clips,
        }
        _motion_atomic_write_json(fpath, {"version": 1, "kind": "aps_motion_movie", **movie_record})
        if previous_filename and previous_filename != filename:
            try:
                old_path = _motion_movie_path(previous_filename)
                if os.path.isfile(old_path):
                    os.remove(old_path)
            except Exception:
                pass
        return {"movie": movie_record, "movies": list_motion_movies(), "configDir": APP_DIR}


def rename_motion_movie(old_filename: str, raw_new_name: str) -> dict[str, Any]:
    with CONFIG_LOCK:
        existing = load_motion_movie(old_filename)
        new_name = _motion_display_name(raw_new_name, "Untitled Movie")
        active_payload = None
        if isinstance(existing.get("activeObject"), dict):
            active_payload = {**existing["activeObject"], "sourceCacheKey": existing["activeObject"].get("cacheKey")}
        clip_payloads = [{**c, "sourceCacheKey": c.get("cacheKey")} for c in (existing.get("clips") or [])]
        return save_motion_movie({
            "name": new_name,
            "previousFilename": old_filename,
            "profileName": existing.get("profileName"),
            "selectedProfileFilename": existing.get("selectedProfileFilename"),
            "settings": existing.get("settings") or {},
            "mergeEnabled": existing.get("mergeEnabled", False),
            "activeObject": active_payload,
            "clips": clip_payloads,
        })


def delete_motion_movie(filename: str) -> dict[str, Any]:
    with CONFIG_LOCK:
        fpath = _motion_movie_path(filename)
        if os.path.isfile(fpath):
            os.remove(fpath)
        base = os.path.basename(fpath)
        if base.startswith(MOTION_MOVIE_PREFIX) and base.endswith(".json"):
            old_slug = base[len(MOTION_MOVIE_PREFIX):-5]
            _motion_delete_movie_cache_by_prefix(_motion_movie_cache_prefix(old_slug))
        return {"movies": list_motion_movies(), "configDir": APP_DIR}


def _classify_motion_plate_name(filename: str) -> str | None:
    base = os.path.basename(str(filename or ""))
    if not re.search(r"\.(png|tiff?|jpe?g|webp|bmp)$", base, re.IGNORECASE):
        return None
    stem = os.path.splitext(base)[0].lower()
    if "starless" in stem or re.search(r"(?:^|[\s._-])(no[\s._-]*stars?|star[\s._-]*free|nebula[\s._-]*only)(?:$|[\s._-])", stem):
        return "starless"
    if (
        "starsonly" in stem
        or "stars_only" in stem
        or re.search(r"(?:^|[\s._-])(stars?[\s._-]*only|star[\s._-]*mask|starmask|stars?[\s._-]*layer|stars?[\s._-]*plate|only[\s._-]*stars?)(?:$|[\s._-])", stem)
        or re.search(r"(?:^|[\s._-])stars$", stem)
    ):
        return "stars"
    return None


def _score_motion_plate_path(fpath: str, slot: str) -> int:
    lower = os.path.basename(fpath).lower()
    score = 0
    if lower.endswith((".tif", ".tiff")):
        score += 30
    elif lower.endswith(".png"):
        score += 25
    elif lower.endswith(".webp"):
        score += 15
    elif lower.endswith((".jpg", ".jpeg")):
        score += 10
    if slot == "starless" and "starless" in lower:
        score += 40
    if slot == "stars" and ("stars_only" in lower or "starsonly" in lower or "star_only" in lower):
        score += 40
    elif slot == "stars" and "stars" in lower:
        score += 25
    depth = len(fpath.replace("\\", "/").split("/"))
    score -= min(20, depth * 2)
    return score


def resolve_motion_library_plates(
    folder_name: str,
    remembered_starless: str = "",
    remembered_stars: str = "",
) -> dict[str, Any]:
    cfg = load_config()
    roots: list[str] = []
    main_root = str(cfg.get("dso_library_root") or "").strip()
    if main_root:
        roots.append(main_root)
    for r in (cfg.get("dso_library_roots") or []):
        rp = str(r.get("path") or "").strip() if isinstance(r, dict) else ""
        if rp and rp not in roots:
            roots.append(rp)

    clean_folder = str(folder_name or "").replace("\\", "/").strip("/")
    object_dir = None
    if clean_folder and ".." not in clean_folder:
        for root in roots:
            norm_root = normalize_win_path(root)
            if not norm_root or not os.path.isdir(norm_root):
                continue
            cand = os.path.abspath(os.path.join(norm_root, clean_folder))
            try:
                real_root = os.path.realpath(norm_root)
                real_cand = os.path.realpath(cand)
                if real_cand.startswith(real_root + os.sep) and os.path.isdir(real_cand):
                    object_dir = to_display_path(real_cand)
                    break
            except Exception:
                continue

    def _check_existing(raw_p: str) -> str | None:
        p_str = str(raw_p or "").strip()
        if not p_str:
            return None
        try:
            np = normalize_win_path(p_str)
            if np and os.path.isfile(np):
                return to_display_path(np)
            dp = os.path.abspath(to_display_path(p_str))
            if dp and os.path.isfile(dp):
                return to_display_path(dp)
        except Exception:
            pass
        return None

    sl_hit = _check_existing(remembered_starless)
    st_hit = _check_existing(remembered_stars)

    if object_dir and (not sl_hit or not st_hit):
        norm_dir = normalize_win_path(object_dir)
        best_sl: tuple[int, str] | None = None
        best_st: tuple[int, str] | None = None
        base_depth = norm_dir.rstrip(os.sep).count(os.sep)
        scanned = 0
        for cur_root, dirs, files in os.walk(norm_dir):
            cur_depth = cur_root.rstrip(os.sep).count(os.sep) - base_depth
            if cur_depth >= 3:
                dirs[:] = []
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for fn in files:
                if fn.startswith("."):
                    continue
                slot = _classify_motion_plate_name(fn)
                if not slot:
                    continue
                full_p = to_display_path(os.path.join(cur_root, fn))
                sc = _score_motion_plate_path(full_p, slot)
                if slot == "starless" and (best_sl is None or sc > best_sl[0]):
                    best_sl = (sc, full_p)
                elif slot == "stars" and (best_st is None or sc > best_st[0]):
                    best_st = (sc, full_p)
                scanned += 1
                if scanned >= 250:
                    break
            if scanned >= 250:
                break
        if not sl_hit and best_sl:
            sl_hit = best_sl[1]
        if not st_hit and best_st:
            st_hit = best_st[1]

    rem_sl = str(remembered_starless or "").strip() or None
    rem_st = str(remembered_stars or "").strip() or None
    final_sl = sl_hit or rem_sl
    final_st = st_hit or rem_st
    return {
        "folderName": clean_folder,
        "objectDir": object_dir,
        "starlessPath": final_sl,
        "starlessFilename": os.path.basename(final_sl) if final_sl else None,
        "starlessExists": bool(sl_hit),
        "starsPath": final_st,
        "starsFilename": os.path.basename(final_st) if final_st else None,
        "starsExists": bool(st_hit),
    }


def append_activity_log(cfg: dict[str, Any], block: str, level: str, title: str, detail: str) -> None:
    logs = cfg.setdefault("activity_logs", [])
    logs.insert(
        0,
        {
            "id": f"act-{int(time.time() * 1000)}",
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            "block": block,
            "level": level,
            "title": title,
            "detail": detail,
        },
    )
    del logs[40:]


def path_exists_safe(raw_path: str) -> bool:
    if not str(raw_path or "").strip():
        return False
    lowered = raw_path.strip().lower()
    if lowered.startswith(("gdrive://", "google-drive://", "https://drive.google.com/")):
        return True
    try:
        return os.path.exists(normalize_win_path(raw_path))
    except Exception:
        return False


def dir_exists_safe(raw_path: str) -> bool:
    if not str(raw_path or "").strip():
        return False
    lowered = raw_path.strip().lower()
    if lowered.startswith(("gdrive://", "google-drive://", "https://drive.google.com/")):
        return False
    try:
        return os.path.isdir(normalize_win_path(raw_path))
    except Exception:
        return False


def check_backup_jobs_directories(jobs_list: list[dict[str, Any]]) -> dict[str, Any]:
    missing: list[dict[str, str]] = []
    for j in jobs_list:
        job_id = str(j.get("id") or "")
        job_name = str(j.get("name") or "Backup Profile")
        mode = str(j.get("mode") or "incremental_archive")
        is_restore = mode == "restore_from_archive"
        src_path = str(j.get("source_path") or "").strip()
        dst_path = str(j.get("destination_path") or "").strip()

        if dst_path.lower().startswith(("gdrive://", "google-drive://", "https://drive.google.com/")):
            missing.append(
                {
                    "jobId": job_id,
                    "jobName": job_name,
                    "role": "destination",
                    "label": "Destination directory",
                    "path": dst_path,
                    "reason": "Cloud Google Drive URIs (gdrive://) sync from the AstroHome Suite (AHS) Web Console or via Google Drive for Desktop mount (e.g. G:\\My Drive\\...).",
                }
            )
            continue

        src_ok = dir_exists_safe(src_path)
        dst_ok = dir_exists_safe(dst_path)
        if not src_ok:
            missing.append(
                {
                    "jobId": job_id,
                    "jobName": job_name,
                    "role": "source",
                    "label": "Restore target directory" if is_restore else "Source directory",
                    "path": src_path or "(empty path)",
                    "reason": f"{'Restore target' if is_restore else 'Source'} directory does not exist: {src_path or '(empty path)'}",
                }
            )
        if not dst_ok:
            missing.append(
                {
                    "jobId": job_id,
                    "jobName": job_name,
                    "role": "destination",
                    "label": "Backup archive directory" if is_restore else "Destination directory",
                    "path": dst_path or "(empty path)",
                    "reason": f"{'Backup archive' if is_restore else 'Destination'} directory does not exist: {dst_path or '(empty path)'}",
                }
            )

    if not missing:
        return {"ok": True, "missing": [], "message": ""}

    if len(jobs_list) <= 1:
        reasons = "; ".join(m["reason"] for m in missing)
        msg = f"Backup cancelled: {reasons}."
    else:
        lines = [f"- [{m['jobName']}] {m['reason']}" for m in missing[:6]]
        if len(missing) > 6:
            lines.append(f"- ...and {len(missing) - 6} more missing directory path(s).")
        msg = "Backup cancelled because one or more directories do not exist:\n" + "\n".join(lines)
    return {"ok": False, "missing": missing, "message": msg}


def _parse_exp_seconds_from_token(exp_token: str) -> float:
    m = re.search(r"(\d+(?:\.\d+)?)s", exp_token or "", re.IGNORECASE)
    return float(m.group(1)) if m else 0.0


def _build_wbpp_report_from_frames(frames: list[dict[str, Any]]) -> dict[str, Any]:
    counts = {"Light": 0, "Dark": 0, "Flat": 0, "DarkFlat": 0}
    objects_set: list[str] = []
    filters_set: list[str] = []
    cal_keys: set[tuple[str, str]] = set()
    flat_filters: set[str] = set()
    has_darkflat = False
    total_bytes = 0

    for fr in frames:
        ft = fr["frameType"]
        counts[ft] = counts.get(ft, 0) + 1
        total_bytes += int(fr.get("fileSizeBytes") or 0)
        obj = fr["objectName"]
        flt = fr["filterName"]
        if obj and obj not in objects_set and ft == "Light":
            objects_set.append(obj)
        if flt and flt != "NONE" and flt not in filters_set:
            filters_set.append(flt)
        if ft == "Dark":
            cal_keys.add(("Dark", f"{fr['exposureSeconds']:g}"))
        elif ft == "Flat":
            flat_filters.add(flt)
        elif ft == "DarkFlat":
            has_darkflat = True

    unmatched_warnings: list[str] = []
    seen_warn: set[str] = set()
    for fr in frames:
        if fr["frameType"] == "Light":
            has_dark = ("Dark", f"{fr['exposureSeconds']:g}") in cal_keys or any(k[0] == "Dark" for k in cal_keys)
            has_flat = fr["filterName"] in flat_filters or bool(flat_filters)
            fr["matchedCalibration"] = has_dark and has_flat
            if not has_dark:
                w = f"Light frames for {fr['objectName']} ({fr['exposureSeconds']}s) have no matching Dark exposure group."
                if w not in seen_warn:
                    seen_warn.add(w)
                    unmatched_warnings.append(w)
            if not has_flat:
                w = f"Light frames using filter {fr['filterName']} have no matching Flat frames."
                if w not in seen_warn:
                    seen_warn.add(w)
                    unmatched_warnings.append(w)
        elif fr["frameType"] == "Flat":
            fr["matchedCalibration"] = has_darkflat or bool(cal_keys)
        else:
            fr["matchedCalibration"] = True

    if counts["Flat"] > 0 and counts["DarkFlat"] == 0:
        unmatched_warnings.append("Flat frames detected without DarkFlat/Bias calibration frames.")

    return {
        "totalFiles": len(frames),
        "totalBytes": total_bytes,
        "countsByType": counts,
        "objectsDetected": objects_set or ["Unassigned"],
        "filtersDetected": filters_set or ["OSC"],
        "unmatchedWarnings": unmatched_warnings,
        "frames": frames,
    }


def analyze_wbpp_workspace(cfg: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
    wbpp = cfg.get("wbpp_config", {})
    src = str(wbpp.get("asiair_source_root") or "").strip()
    out = str(wbpp.get("wbpp_output_root") or "").strip() or "E:\\PixInsight_WBPP_Workspace"
    ovr = str(wbpp.get("default_object_override") or "")
    map_bias = bool(wbpp.get("map_bias_to_darkflat", True))

    frames: list[dict[str, Any]] = []
    if src and path_exists_safe(src):
        plan = build_wbpp_plan(
            asiair_source_root=src,
            wbpp_output_root=out,
            default_object_override=ovr,
            map_bias_to_darkflat=map_bias,
        )
        norm_src = normalize_win_path(src)
        norm_out = normalize_win_path(out)
        for idx, it in enumerate(plan):
            fname = os.path.basename(it.source_file)
            try:
                rel_src = os.path.relpath(it.source_file, norm_src)
            except Exception:
                rel_src = fname
            try:
                rel_tgt = os.path.relpath(it.target_file, norm_out)
            except Exception:
                rel_tgt = to_display_path(it.target_file)
            try:
                fsize = int(os.stat(it.source_file).st_size)
            except OSError:
                fsize = 0
            flt_clean = it.filter_token.replace("FILTER_", "", 1) if it.filter_token.startswith("FILTER_") else it.filter_token
            gain_m = GAIN_RE.search(fname)
            bin_m = BIN_RE.search(fname)
            temp_m = re.search(r"(-?\d+(?:\.\d+)?C)(?:_|$)", fname, re.IGNORECASE)
            frames.append(
                {
                    "id": f"wbpp-disk-{idx}",
                    "filename": fname,
                    "relativeSourcePath": to_windows_rel_path(rel_src),
                    "targetRelativePath": to_windows_rel_path(rel_tgt),
                    "fileSizeBytes": fsize,
                    "objectName": it.object_name,
                    "frameType": it.frame_type,
                    "filterName": flt_clean,
                    "exposureSeconds": _parse_exp_seconds_from_token(it.exposure_token),
                    "gain": gain_m.group(1) if gain_m else "gain100",
                    "binning": bin_m.group(1) if bin_m else "Bin1",
                    "temperatureC": temp_m.group(1).upper() if temp_m else "-10C",
                    "camera": it.camera or "",
                    "rotationAngleDeg": it.rotation_angle_deg,
                    "matchedCalibration": True,
                }
            )
        return True, "", _build_wbpp_report_from_frames(frames)

    # Fallback: parse sample_files stored in config.json so preview tree/table works offline too
    samples = wbpp.get("sample_files") or []
    for idx, sf in enumerate(samples):
        rel = str(sf.get("relative_source_path") or sf.get("relativeSourcePath") or "").strip()
        if not rel:
            continue
        fname = os.path.basename(rel.replace("\\", "/"))
        rel_dir = os.path.dirname(rel.replace("\\", "/"))
        ftype = detect_frame_type(rel_dir, fname, map_bias_to_darkflat=map_bias)
        flt_tok = detect_filter_token(fname, ftype)
        exp_tok = detect_exposure_token(fname)
        obj_name = detect_object_name(
            rel_dir,
            fname,
            default_override=ovr if ftype == "Light" else (ovr or "Shared_Calibrations"),
        )
        flt_clean = flt_tok.replace("FILTER_", "", 1) if flt_tok.startswith("FILTER_") else flt_tok
        gain_m = GAIN_RE.search(fname)
        bin_m = BIN_RE.search(fname)
        temp_m = re.search(r"(-?\d+(?:\.\d+)?C)(?:_|$)", fname, re.IGNORECASE)
        tgt_rel = f"{obj_name}\\{ftype}\\{flt_tok}\\{exp_tok}\\{fname}"
        frames.append(
            {
                "id": str(sf.get("id") or f"wbpp-sample-{idx}"),
                "filename": fname,
                "relativeSourcePath": to_windows_rel_path(rel),
                "targetRelativePath": tgt_rel,
                "fileSizeBytes": int(sf.get("file_size_bytes") or sf.get("fileSizeBytes") or 52428800),
                "objectName": obj_name,
                "frameType": ftype,
                "filterName": flt_clean,
                "exposureSeconds": _parse_exp_seconds_from_token(exp_tok),
                "gain": gain_m.group(1) if gain_m else "gain100",
                "binning": bin_m.group(1) if bin_m else "Bin1",
                "temperatureC": temp_m.group(1).upper() if temp_m else "-10C",
                "camera": detect_camera(fname) or "",
                "rotationAngleDeg": detect_rotation_angle(fname),
                "matchedCalibration": True,
            }
        )
    warn = f"ASIAIR source folder not accessible on this PC ({src}). Showing sample/queued plan." if src else ""
    return False, warn, _build_wbpp_report_from_frames(frames)


def build_dso_csv_row_dict(obj: dict[str, Any], dso_root: str) -> dict[str, Any]:
    ct = obj.get("capture_totals") or {
        "lights": {"count": 0, "totalSeconds": 0},
        "flats": {"count": 0, "totalSeconds": 0},
        "darks": {"count": 0, "totalSeconds": 0},
        "darkflats": {"count": 0, "totalSeconds": 0},
        "totalSecondsAllFrames": 0,
        "subfolders": [],
        "totalFrames": 0,
    }
    inv = obj.get("file_inventory") or {"totalFiles": ct.get("totalFrames", 0), "bySubfolder": {}}
    masters = obj.get("master_files") or []
    folder_on_disk = (obj.get("raw_folder_name") or obj.get("folder_name") or "target").strip()
    win_root = str(dso_root or "").replace("/", "\\").rstrip("\\")
    if ct.get("lights", {}).get("count", 0) > 0 or ct.get("totalFrames", 0) > 0:
        lights_sec = float(ct.get("lights", {}).get("totalSeconds") or 0.0)
    else:
        lights_sec = float(obj.get("total_integration_seconds") or 0.0)
    total_hours = round(lights_sec / 3600.0, 2)
    integrations_summary = "; ".join(
        f"{it.get('filter', 'OSC')}:{it.get('frameCount', 0)}x{it.get('subExposureSec', 0)}s"
        for it in (obj.get("integrations") or [])
    )
    subfolder_summary = "; ".join(
        f"{to_windows_rel_path(sf.get('subfolderPath', ''))}:{sf.get('frameCount', 0)}x={format_capture_duration(sf.get('totalSeconds', 0))}({sf.get('totalSeconds', 0)}s)"
        for sf in ct.get("subfolders", [])
    )
    sub_file_counts = "; ".join(
        f"{to_windows_rel_path(sub)}={cnt}" for sub, cnt in sorted((inv.get("bySubfolder") or {}).items())
    )
    master_summary = "; ".join(
        to_windows_rel_path(m.get("relativePath", "")) for m in masters if m.get("relativePath")
    )
    rot_val = obj.get("rotation_angle_deg")
    ccd_temp_val = obj.get("ccd_temperature_c")
    focal_val = obj.get("focal")
    bortle_val = obj.get("bortle_class")
    return {
        "Root_Directory": win_root,
        "Object_Folder": f"{win_root}\\{folder_on_disk}" if win_root else folder_on_disk,
        "Designation": obj.get("designation", ""),
        "Common_Name": obj.get("common_name", ""),
        "Object_Type": obj.get("object_type", ""),
        "Constellation": obj.get("constellation", ""),
        "RA": obj.get("ra", ""),
        "Dec": obj.get("dec", ""),
        "Mount": obj.get("mount", ""),
        "Telescope": normalize_default_telescope(obj.get("telescope"), obj.get("mount")),
        "Aperture_mm": normalize_default_aperture_mm(obj.get("aperture_mm"), obj.get("focal_length_mm")),
        "Focal_Length_mm": obj.get("focal_length_mm", ""),
        "Focal": "" if focal_val is None else focal_val,
        "Reducer_Factor": obj.get("reducer_factor", ""),
        "Camera": obj.get("camera", ""),
        "Guide_Camera": obj.get("guide_camera", ""),
        "CCD_Temperature_C": "" if ccd_temp_val is None else ccd_temp_val,
        "Pixel_Size_um": obj.get("pixel_size_um", 3.76),
        "FOV_Width_arcmin": obj.get("fov_width_arcmin", ""),
        "FOV_Height_arcmin": obj.get("fov_height_arcmin", ""),
        "Image_Scale_arcsec_px": obj.get("image_scale_arcsec_px", ""),
        "Bortle_Class": 2 if bortle_val in (None, "") else bortle_val,
        "Rotation_Angle_deg": "" if rot_val is None else rot_val,
        "Total_Integration_Hours": total_hours,
        "Lights_Count": ct["lights"]["count"],
        "Lights_Time_Sec": ct["lights"]["totalSeconds"],
        "Lights_Time": format_capture_duration(ct["lights"]["totalSeconds"]),
        "Flats_Count": ct["flats"]["count"],
        "Flats_Time_Sec": ct["flats"]["totalSeconds"],
        "Flats_Time": format_capture_duration(ct["flats"]["totalSeconds"]),
        "Darks_Count": ct["darks"]["count"],
        "Darks_Time_Sec": ct["darks"]["totalSeconds"],
        "Darks_Time": format_capture_duration(ct["darks"]["totalSeconds"]),
        "DarkFlats_Count": ct["darkflats"]["count"],
        "DarkFlats_Time_Sec": ct["darkflats"]["totalSeconds"],
        "DarkFlats_Time": format_capture_duration(ct["darkflats"]["totalSeconds"]),
        "Total_All_Data_Sec": ct.get("totalSecondsAllFrames", 0),
        "Subfolder_Totals": subfolder_summary,
        "Filter_Breakdown": integrations_summary,
        "Session_Dates": ", ".join(obj.get("session_dates") or []),
        "WBPP_Ready": "Yes" if obj.get("wbpp_ready") else "No",
        "Notes": obj.get("notes", ""),
        "Object_Observations": obj.get("object_observations", ""),
        "Total_Subfolder_Files": inv.get("totalFiles", ct.get("totalFrames", 0)),
        "Subfolder_File_Counts": sub_file_counts,
        "Master_Files_Count": len(masters),
        "Master_Files": master_summary,
        "Master_Image_Path": to_windows_rel_path(obj.get("master_image_path", "")),
    }


def rows_to_csv_bytes(rows: list[dict[str, Any]]) -> bytes:
    if not rows:
        return b""
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(rows[0].keys()))
    writer.writeheader()
    for r in rows:
        writer.writerow(r)
    return buf.getvalue().encode("utf-8-sig")


def pick_windows_folder(title: str, initial_dir: str = "") -> str:
    """Open native Windows Explorer folder dialog in front of the desktop app window with zero CMD flash."""
    if os.name == "nt":
        ps_script = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "[System.Windows.Forms.Application]::EnableVisualStyles(); "
            "$owner = New-Object System.Windows.Forms.Form; "
            "$owner.TopMost = $true; $owner.ShowInTaskbar = $false; "
            "$owner.FormBorderStyle = [System.Windows.Forms.FormBorderStyle]::FixedToolWindow; "
            "$owner.StartPosition = [System.Windows.Forms.FormStartPosition]::CenterScreen; "
            "$owner.Width = 1; $owner.Height = 1; $owner.Opacity = 0.01; "
            "$owner.Show(); $owner.Activate(); "
            "$dlg = New-Object System.Windows.Forms.FolderBrowserDialog; "
            "$dlg.Description = $env:ASTROHOMESUITE_BROWSE_TITLE; "
            "if ($env:ASTROHOMESUITE_BROWSE_INIT -and (Test-Path -LiteralPath $env:ASTROHOMESUITE_BROWSE_INIT)) { "
            "  $dlg.SelectedPath = $env:ASTROHOMESUITE_BROWSE_INIT "
            "}; "
            "$dlg.ShowNewFolderButton = $true; "
            "if ($dlg.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) { "
            "  Write-Output $dlg.SelectedPath "
            "}; "
            "$owner.Close(); $owner.Dispose()"
        )
        env = os.environ.copy()
        env["ASTROHOMESUITE_BROWSE_TITLE"] = str(title or "Select Folder")
        env["ASTROHOMESUITE_BROWSE_INIT"] = str(initial_dir or "")
        proc = subprocess.run(
            ["powershell", "-NoLogo", "-NoProfile", "-STA", "-Command", ps_script],
            capture_output=True,
            text=True,
            env=env,
            timeout=180,
            creationflags=CREATE_NO_WINDOW,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip().splitlines()[-1].strip()
        return ""
    try:
        from tkinter import Tk, filedialog

        root = Tk()
        root.withdraw()
        chosen = filedialog.askdirectory(title=title, initialdir=initial_dir or None)
        root.destroy()
        return chosen or ""
    except Exception:
        return ""


def open_in_windows_explorer(target_path: str, launch_id: str = "") -> tuple[bool, str]:
    cleaned = str(target_path or "").strip()
    if not cleaned:
        cleaned = APP_DIR
    if not os.path.exists(cleaned):
        return False, f"Path does not exist: {cleaned}"
    if os.name == "nt":
        snap, fg_hwnd = _win_allow_and_snapshot_foreground()
        si = subprocess.STARTUPINFO()
        si.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 1)
        si.wShowWindow = 1
        proc = subprocess.Popen(["explorer.exe", cleaned], startupinfo=si)
        folder_label = os.path.basename(cleaned.rstrip("\\/")) or cleaned
        _spawn_win_focus_waiter(snap, fg_hwnd, proc.pid, folder_label, cleaned, "folder", launch_id=launch_id)
        return True, cleaned
    return False, "Explorer is only available on Windows."


def pick_windows_file(title: str, initial_dir: str = "") -> str:
    """Open native Windows OpenFileDialog in front of the desktop app window with zero CMD flash."""
    if os.name == "nt":
        ps_script = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "[System.Windows.Forms.Application]::EnableVisualStyles(); "
            "$owner = New-Object System.Windows.Forms.Form; "
            "$owner.TopMost = $true; $owner.ShowInTaskbar = $false; "
            "$owner.FormBorderStyle = [System.Windows.Forms.FormStartStyle]::FixedToolWindow; "
            "$owner.StartPosition = [System.Windows.Forms.FormStartPosition]::CenterScreen; "
            "$owner.Width = 1; $owner.Height = 1; $owner.Opacity = 0.01; "
            "$owner.Show(); $owner.Activate(); "
            "$dlg = New-Object System.Windows.Forms.OpenFileDialog; "
            "$dlg.Title = $env:ASTROHOMESUITE_BROWSE_TITLE; "
            "$dlg.Filter = 'Applications, Scripts & Astro Files (*.exe;*.bat;*.cmd;*.ps1;*.py;*.lnk;*.url;*.fit;*.fits;*.xisf;*.tif;*.jpg)|*.exe;*.bat;*.cmd;*.ps1;*.py;*.lnk;*.url;*.fit;*.fits;*.xisf;*.tif;*.tiff;*.jpg;*.jpeg;*.png|All Files (*.*)|*.*'; "
            "if ($env:ASTROHOMESUITE_BROWSE_INIT -and (Test-Path -LiteralPath $env:ASTROHOMESUITE_BROWSE_INIT)) { "
            "  $dlg.InitialDirectory = $env:ASTROHOMESUITE_BROWSE_INIT "
            "}; "
            "if ($dlg.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) { "
            "  Write-Output $dlg.FileName "
            "}; "
            "$owner.Close(); $owner.Dispose()"
        )
        env = os.environ.copy()
        env["ASTROHOMESUITE_BROWSE_TITLE"] = str(title or "Select File or Application")
        env["ASTROHOMESUITE_BROWSE_INIT"] = str(initial_dir or "")
        proc = subprocess.run(
            ["powershell", "-NoLogo", "-NoProfile", "-STA", "-Command", ps_script],
            capture_output=True,
            text=True,
            env=env,
            timeout=180,
            creationflags=CREATE_NO_WINDOW,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip().splitlines()[-1].strip()
        return ""
    try:
        from tkinter import Tk, filedialog

        root = Tk()
        root.withdraw()
        chosen = filedialog.askopenfilename(title=title, initialdir=initial_dir or None)
        root.destroy()
        return chosen or ""
    except Exception:
        return ""


ALLOWED_VIDEO_EXPORT_PATHS: set[str] = set()
LAST_VIDEO_EXPORT_DIR: str = ""


def _default_video_export_dir() -> str:
    global LAST_VIDEO_EXPORT_DIR
    if LAST_VIDEO_EXPORT_DIR and os.path.isdir(LAST_VIDEO_EXPORT_DIR):
        return LAST_VIDEO_EXPORT_DIR
    try:
        vids = os.path.join(os.path.expanduser("~"), "Videos")
        if os.path.isdir(vids):
            return vids
    except Exception:
        pass
    return APP_DIR


def pick_windows_save_file(
    title: str = "Save Rendered Video As",
    default_filename: str = "motion_video.webm",
    initial_dir: str = "",
    extension: str = "webm",
) -> str:
    """Open native Windows SaveFileDialog in front of the desktop app window with zero CMD flash."""
    clean_ext = re.sub(r"[^a-zA-Z0-9]", "", str(extension or "webm")).lower() or "webm"
    clean_name = os.path.basename(str(default_filename or f"motion_video.{clean_ext}").strip()) or f"motion_video.{clean_ext}"
    if not clean_name.lower().endswith(f".{clean_ext}"):
        clean_name = f"{clean_name}.{clean_ext}"
    resolved_dir = str(initial_dir or "").strip()
    if not resolved_dir or not os.path.isdir(resolved_dir):
        resolved_dir = _default_video_export_dir()

    if clean_ext == "mp4":
        win_filter = "MP4 Video (*.mp4)|*.mp4|WebM Video (*.webm)|*.webm|All Files (*.*)|*.*"
        tk_types = [("MP4 Video", "*.mp4"), ("WebM Video", "*.webm"), ("All Files", "*.*")]
    else:
        win_filter = "WebM Video (*.webm)|*.webm|MP4 Video (*.mp4)|*.mp4|All Files (*.*)|*.*"
        tk_types = [("WebM Video", "*.webm"), ("MP4 Video", "*.mp4"), ("All Files", "*.*")]

    if os.name == "nt":
        ps_script = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "[System.Windows.Forms.Application]::EnableVisualStyles(); "
            "$owner = New-Object System.Windows.Forms.Form; "
            "$owner.TopMost = $true; $owner.ShowInTaskbar = $false; "
            "$owner.FormBorderStyle = [System.Windows.Forms.FormBorderStyle]::FixedToolWindow; "
            "$owner.StartPosition = [System.Windows.Forms.FormStartPosition]::CenterScreen; "
            "$owner.Width = 1; $owner.Height = 1; $owner.Opacity = 0.01; "
            "$owner.Show(); $owner.Activate(); "
            "$dlg = New-Object System.Windows.Forms.SaveFileDialog; "
            "$dlg.Title = $env:ASTROHOMESUITE_SAVE_TITLE; "
            "$dlg.FileName = $env:ASTROHOMESUITE_SAVE_NAME; "
            "$dlg.DefaultExt = $env:ASTROHOMESUITE_SAVE_EXT; "
            "$dlg.AddExtension = $true; "
            "$dlg.OverwritePrompt = $true; "
            "$dlg.Filter = $env:ASTROHOMESUITE_SAVE_FILTER; "
            "if ($env:ASTROHOMESUITE_SAVE_INIT -and (Test-Path -LiteralPath $env:ASTROHOMESUITE_SAVE_INIT)) { "
            "  $dlg.InitialDirectory = $env:ASTROHOMESUITE_SAVE_INIT "
            "}; "
            "if ($dlg.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) { "
            "  Write-Output $dlg.FileName "
            "}; "
            "$owner.Close(); $owner.Dispose()"
        )
        env = os.environ.copy()
        env["ASTROHOMESUITE_SAVE_TITLE"] = str(title or "Save Rendered Video As")
        env["ASTROHOMESUITE_SAVE_NAME"] = clean_name
        env["ASTROHOMESUITE_SAVE_EXT"] = clean_ext
        env["ASTROHOMESUITE_SAVE_FILTER"] = win_filter
        env["ASTROHOMESUITE_SAVE_INIT"] = resolved_dir
        proc = subprocess.run(
            ["powershell", "-NoLogo", "-NoProfile", "-STA", "-Command", ps_script],
            capture_output=True,
            text=True,
            env=env,
            timeout=180,
            creationflags=CREATE_NO_WINDOW,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip().splitlines()[-1].strip()
        return ""
    try:
        from tkinter import Tk, filedialog

        root = Tk()
        root.withdraw()
        chosen = filedialog.asksaveasfilename(
            title=title or "Save Rendered Video As",
            initialdir=resolved_dir or None,
            initialfile=clean_name,
            defaultextension=f".{clean_ext}",
            filetypes=tk_types,
        )
        root.destroy()
        return chosen or ""
    except Exception:
        return ""



def _is_likely_win_or_url_path(val: str) -> bool:
    t = str(val or "").strip()
    if len(t) < 3:
        return False
    return bool(
        re.match(r"^[A-Za-z]:\\", t)
        or t.startswith("\\\\")
        or re.match(r"^https?://", t, flags=re.I)
        or re.match(r"^%[A-Za-z0-9_]+%\\", t)
    )


def _join_win_path(base: str, suffix: str) -> str:
    b = str(base or "").rstrip("\x00").strip()
    s = str(suffix or "").rstrip("\x00").strip()
    if not b:
        return s
    if not s:
        return b
    if b.endswith("\\") and s.startswith("\\"):
        return b + s[1:]
    if not b.endswith("\\") and not s.startswith("\\"):
        return b + "\\" + s
    return b + s


def _read_cstr_ascii(data: bytes, offset: int) -> str:
    if offset <= 0 or offset >= len(data):
        return ""
    end = data.find(b"\x00", offset)
    if end < 0:
        end = len(data)
    return data[offset:end].decode("cp1252", errors="replace").strip()


def _read_cstr_utf16(data: bytes, offset: int) -> str:
    if offset <= 0 or offset + 2 > len(data):
        return ""
    end = offset
    while end + 1 < len(data):
        if data[end] == 0 and data[end + 1] == 0:
            break
        end += 2
    return data[offset:end].decode("utf-16-le", errors="replace").strip()


def parse_windows_lnk_bytes(data: bytes) -> dict[str, str]:
    result = {
        "target": "",
        "workingDir": "",
        "arguments": "",
        "description": "",
        "iconLocation": "",
    }
    if not data or len(data) < 76:
        return result
    header_size = struct.unpack_from("<I", data, 0)[0]
    if header_size != 0x4C:
        return result
    flags = struct.unpack_from("<I", data, 20)[0]
    has_id_list = bool(flags & 0x01)
    has_link_info = bool(flags & 0x02)
    has_name = bool(flags & 0x04)
    has_rel_path = bool(flags & 0x08)
    has_working_dir = bool(flags & 0x10)
    has_args = bool(flags & 0x20)
    has_icon_loc = bool(flags & 0x40)
    is_unicode = bool(flags & 0x80)

    pos = 76
    if has_id_list and pos + 2 <= len(data):
        id_size = struct.unpack_from("<H", data, pos)[0]
        pos += 2 + id_size

    local_target = ""
    net_target = ""
    if has_link_info and pos + 4 <= len(data):
        li_size = struct.unpack_from("<I", data, pos)[0]
        if li_size >= 28 and pos + li_size <= len(data):
            li_hdr = struct.unpack_from("<I", data, pos + 4)[0]
            li_flags = struct.unpack_from("<I", data, pos + 8)[0]
            local_off = struct.unpack_from("<I", data, pos + 16)[0]
            net_off = struct.unpack_from("<I", data, pos + 20)[0]
            suffix_off = struct.unpack_from("<I", data, pos + 24)[0]
            if li_flags & 0x01:
                base_p = ""
                suf_p = ""
                if li_hdr >= 36 and pos + 36 <= len(data):
                    u_base = struct.unpack_from("<I", data, pos + 28)[0]
                    u_suf = struct.unpack_from("<I", data, pos + 32)[0]
                    if u_base > 0:
                        base_p = _read_cstr_utf16(data, pos + u_base)
                    if u_suf > 0:
                        suf_p = _read_cstr_utf16(data, pos + u_suf)
                if not base_p and local_off > 0:
                    base_p = _read_cstr_ascii(data, pos + local_off)
                if not suf_p and suffix_off > 0:
                    suf_p = _read_cstr_ascii(data, pos + suffix_off)
                local_target = _join_win_path(base_p, suf_p)
            if (li_flags & 0x02) and net_off > 0 and pos + net_off + 20 <= len(data):
                n_pos = pos + net_off
                n_name_off = struct.unpack_from("<I", data, n_pos + 8)[0]
                net_name = ""
                if n_name_off > 0x14 and n_pos + 24 <= len(data):
                    u_net = struct.unpack_from("<I", data, n_pos + 20)[0]
                    if u_net > 0:
                        net_name = _read_cstr_utf16(data, n_pos + u_net)
                if not net_name and n_name_off > 0:
                    net_name = _read_cstr_ascii(data, n_pos + n_name_off)
                suf_p = ""
                if li_hdr >= 36 and pos + 36 <= len(data):
                    u_suf = struct.unpack_from("<I", data, pos + 32)[0]
                    if u_suf > 0:
                        suf_p = _read_cstr_utf16(data, pos + u_suf)
                if not suf_p and suffix_off > 0:
                    suf_p = _read_cstr_ascii(data, pos + suffix_off)
                net_target = _join_win_path(net_name, suf_p)
            pos += li_size
        elif li_size > 0:
            pos += li_size

    def read_sdata() -> str:
        nonlocal pos
        if pos + 2 > len(data):
            return ""
        cnt = struct.unpack_from("<H", data, pos)[0]
        pos += 2
        if cnt == 0:
            return ""
        if is_unicode:
            blen = cnt * 2
            if pos + blen > len(data):
                return ""
            val = data[pos:pos + blen].decode("utf-16-le", errors="replace").rstrip("\x00").strip()
            pos += blen
            return val
        if pos + cnt > len(data):
            return ""
        val = data[pos:pos + cnt].decode("cp1252", errors="replace").rstrip("\x00").strip()
        pos += cnt
        return val

    desc_s = read_sdata() if has_name else ""
    _rel_s = read_sdata() if has_rel_path else ""
    work_s = read_sdata() if has_working_dir else ""
    args_s = read_sdata() if has_args else ""
    icon_s = read_sdata() if has_icon_loc else ""

    env_target = ""
    while pos + 8 <= len(data):
        blk_sz = struct.unpack_from("<I", data, pos)[0]
        if blk_sz < 4:
            break
        blk_sig = struct.unpack_from("<I", data, pos + 4)[0]
        if blk_sig == 0xA0000001 and pos + 788 <= len(data):
            uni_env = _read_cstr_utf16(data, pos + 268)
            ansi_env = _read_cstr_ascii(data, pos + 8)
            env_target = uni_env or ansi_env
        pos += blk_sz

    picked = ""
    for cand in (local_target, net_target, env_target):
        if cand and _is_likely_win_or_url_path(cand):
            picked = cand
            break
    if not picked and icon_s:
        ic0 = icon_s.split(",")[0].strip().strip('"')
        if _is_likely_win_or_url_path(ic0) and re.search(r"\.(exe|bat|cmd|ps1|py)$", ic0, flags=re.I):
            picked = ic0
    if not picked:
        utf_text = data.decode("utf-16-le", errors="ignore")
        asc_text = data.decode("cp1252", errors="ignore")
        cands = re.findall(r'[A-Za-z]:\\[^\x00-\x1f"<>|*?\r\n]{3,240}', utf_text) + re.findall(r'[A-Za-z]:\\[^\x00-\x1f"<>|*?\r\n]{3,240}', asc_text)
        cands = [c.strip() for c in cands if len(c.strip()) >= 4]
        if cands:
            cands.sort(key=lambda s: (1 if re.search(r"\.[A-Za-z0-9]{1,6}$", s) else 0, len(s)), reverse=True)
            picked = cands[0]

    result["target"] = os.path.expandvars(picked) if picked else ""
    result["workingDir"] = os.path.expandvars(work_s) if work_s else ""
    result["arguments"] = args_s
    result["description"] = desc_s
    result["iconLocation"] = icon_s
    return result


def _read_lnk_via_windows_shell(lnk_path: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    try:
        with open(lnk_path, "rb") as fh:
            parsed = parse_windows_lnk_bytes(fh.read())
    except Exception:
        parsed = {}
    if os.name != "nt" or not lnk_path or not os.path.isfile(lnk_path):
        return parsed
    ps_script = (
        "$sh = New-Object -ComObject WScript.Shell; "
        "$sc = $sh.CreateShortcut($env:ASTROPIX_LNK_PATH); "
        "$obj = @{ "
        "target = [string]$sc.TargetPath; "
        "arguments = [string]$sc.Arguments; "
        "workingDir = [string]$sc.WorkingDirectory; "
        "description = [string]$sc.Description; "
        "iconLocation = [string]$sc.IconLocation "
        "}; "
        "$obj | ConvertTo-Json -Compress"
    )
    env = os.environ.copy()
    env["ASTROPIX_LNK_PATH"] = lnk_path
    try:
        proc = subprocess.run(
            ["powershell", "-NoLogo", "-NoProfile", "-Command", ps_script],
            capture_output=True,
            text=True,
            env=env,
            timeout=8,
            creationflags=CREATE_NO_WINDOW,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            obj = json.loads(proc.stdout.strip().splitlines()[-1])
            if isinstance(obj, dict):
                w_target = os.path.expandvars(str(obj.get("target") or "").strip())
                w_work = os.path.expandvars(str(obj.get("workingDir") or "").strip())
                w_args = str(obj.get("arguments") or "").strip()
                w_desc = str(obj.get("description") or "").strip()
                w_icon = str(obj.get("iconLocation") or "").strip()
                return {
                    "target": w_target or parsed.get("target", ""),
                    "workingDir": w_work or parsed.get("workingDir", ""),
                    "arguments": w_args or parsed.get("arguments", ""),
                    "description": w_desc or parsed.get("description", ""),
                    "iconLocation": w_icon or parsed.get("iconLocation", ""),
                }
    except Exception:
        pass
    return parsed


def _parse_icon_location_spec(icon_loc: str) -> tuple[str, int]:
    raw = str(icon_loc or "").strip()
    if not raw:
        return "", 0
    m = re.match(r'^"?(.+?)"?\s*,\s*(-?\d+)\s*$', raw)
    if m:
        p = os.path.expandvars(m.group(1).strip().strip('"'))
        try:
            idx = int(m.group(2))
        except Exception:
            idx = 0
        return p, idx
    return os.path.expandvars(raw.strip().strip('"')), 0


def _read_folder_desktop_ini_icon(folder_path: str) -> str:
    ini_path = os.path.join(folder_path, "desktop.ini")
    if not os.path.isfile(ini_path):
        return ""
    for enc in ("utf-16", "utf-8", "cp1252"):
        try:
            with open(ini_path, "r", encoding=enc, errors="ignore") as fh:
                txt = fh.read()
            m_res = re.search(r"^\s*IconResource\s*=\s*(.+)$", txt, flags=re.I | re.M)
            if m_res:
                p, idx = _parse_icon_location_spec(m_res.group(1))
                if p and not os.path.isabs(p):
                    p = os.path.abspath(os.path.join(folder_path, p))
                return f"{p},{idx}" if idx else p
            m_file = re.search(r"^\s*IconFile\s*=\s*(.+)$", txt, flags=re.I | re.M)
            if m_file:
                p = os.path.expandvars(m_file.group(1).strip().strip('"'))
                if p and not os.path.isabs(p):
                    p = os.path.abspath(os.path.join(folder_path, p))
                m_idx = re.search(r"^\s*IconIndex\s*=\s*(-?\d+)", txt, flags=re.I | re.M)
                idx = int(m_idx.group(1)) if m_idx else 0
                return f"{p},{idx}" if idx else p
        except Exception:
            pass
    return ""


def _extract_windows_icon_data_url(icon_loc: str, target_path: str, fallback_path: str = "") -> str:
    if os.name != "nt":
        return ""
    exp_target = os.path.expandvars(str(target_path or "").strip())
    exp_fallback = os.path.expandvars(str(fallback_path or "").strip())
    effective_target = exp_target if (exp_target and os.path.exists(exp_target)) else (exp_fallback if (exp_fallback and os.path.exists(exp_fallback)) else "")

    eff_icon_loc = str(icon_loc or "").strip()
    if not eff_icon_loc and effective_target and os.path.isdir(effective_target):
        eff_icon_loc = _read_folder_desktop_ini_icon(effective_target)

    loc_path, loc_idx = _parse_icon_location_spec(eff_icon_loc)
    if loc_path and not os.path.isfile(loc_path):
        loc_path = ""

    if not loc_path and not effective_target:
        return ""

    cs_def = (
        "using System;\n"
        "using System.Runtime.InteropServices;\n"
        "public class AstroWinIcon {\n"
        '  [DllImport("shell32.dll", CharSet = CharSet.Unicode)]\n'
        "  public static extern uint ExtractIconEx(string lpszFile, int nIconIndex, IntPtr[] phiconLarge, IntPtr[] phiconSmall, uint nIcons);\n"
        '  [DllImport("shell32.dll", CharSet = CharSet.Unicode)]\n'
        "  public static extern IntPtr SHGetFileInfo(string pszPath, uint dwFileAttributes, ref SHFILEINFO psfi, uint cbFileInfo, uint uFlags);\n"
        '  [DllImport("user32.dll")]\n'
        "  public static extern bool DestroyIcon(IntPtr hIcon);\n"
        "  [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]\n"
        "  public struct SHFILEINFO {\n"
        "    public IntPtr hIcon;\n"
        "    public int iIcon;\n"
        "    public uint dwAttributes;\n"
        "    [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 260)]\n"
        "    public string szDisplayName;\n"
        "    [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 80)]\n"
        "    public string szTypeName;\n"
        "  }\n"
        "}\n"
    )
    ps_script = (
        "$ErrorActionPreference = 'SilentlyContinue'; "
        "Add-Type -AssemblyName System.Drawing; "
        "Add-Type -TypeDefinition $env:ASTROPIX_ICON_CS; "
        "$iconFile = $env:ASTROPIX_ICON_FILE; "
        "$iconIdx = 0; [void][int]::TryParse($env:ASTROPIX_ICON_IDX, [ref]$iconIdx); "
        "$tgt = $env:ASTROPIX_ICON_TGT; "
        "$bmp = $null; "
        "if ($iconFile -and (Test-Path -LiteralPath $iconFile -PathType Leaf)) { "
        "  $ext = [System.IO.Path]::GetExtension($iconFile).ToLowerInvariant(); "
        "  if ($ext -in @('.png','.jpg','.jpeg','.webp','.bmp','.gif')) { "
        "    $bmp = New-Object System.Drawing.Bitmap($iconFile); "
        "  } elseif ($ext -eq '.ico') { "
        "    try { $ic = New-Object System.Drawing.Icon($iconFile, 48, 48); $bmp = $ic.ToBitmap(); $ic.Dispose() } catch { try { $ic = New-Object System.Drawing.Icon($iconFile); $bmp = $ic.ToBitmap(); $ic.Dispose() } catch {} } "
        "  } else { "
        "    $lg = New-Object IntPtr[] 1; $sm = New-Object IntPtr[] 1; "
        "    $cnt = [AstroWinIcon]::ExtractIconEx($iconFile, $iconIdx, $lg, $sm, 1); "
        "    $h = if ($cnt -gt 0 -and $lg[0] -ne [IntPtr]::Zero) { $lg[0] } elseif ($cnt -gt 0 -and $sm[0] -ne [IntPtr]::Zero) { $sm[0] } else { [IntPtr]::Zero }; "
        "    if ($h -ne [IntPtr]::Zero) { $ic = [System.Drawing.Icon]::FromHandle($h); $bmp = $ic.ToBitmap(); $ic.Dispose(); [void][AstroWinIcon]::DestroyIcon($h) } "
        "  } "
        "} "
        "if ($null -eq $bmp -and $tgt -and (Test-Path -LiteralPath $tgt -PathType Leaf)) { "
        "  try { $ic = [System.Drawing.Icon]::ExtractAssociatedIcon($tgt); if ($null -ne $ic) { $bmp = $ic.ToBitmap(); $ic.Dispose() } } catch {} "
        "} "
        "if ($null -eq $bmp -and $tgt -and (Test-Path -LiteralPath $tgt)) { "
        "  $shfi = New-Object AstroWinIcon+SHFILEINFO; "
        "  $res = [AstroWinIcon]::SHGetFileInfo($tgt, 0, [ref]$shfi, [uint32][System.Runtime.InteropServices.Marshal]::SizeOf($shfi), 0x100); "
        "  if ($shfi.hIcon -ne [IntPtr]::Zero) { $ic = [System.Drawing.Icon]::FromHandle($shfi.hIcon); $bmp = $ic.ToBitmap(); $ic.Dispose(); [void][AstroWinIcon]::DestroyIcon($shfi.hIcon) } "
        "} "
        "if ($null -ne $bmp) { "
        "  $outBmp = $bmp; "
        "  if ($bmp.Width -gt 64 -or $bmp.Height -gt 64) { "
        "    $scale = [Math]::Min(64.0 / [Math]::Max(1, $bmp.Width), 64.0 / [Math]::Max(1, $bmp.Height)); "
        "    $nw = [Math]::Max(16, [int][Math]::Round($bmp.Width * $scale)); "
        "    $nh = [Math]::Max(16, [int][Math]::Round($bmp.Height * $scale)); "
        "    $outBmp = New-Object System.Drawing.Bitmap($nw, $nh); "
        "    $g = [System.Drawing.Graphics]::FromImage($outBmp); "
        "    $g.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic; "
        "    $g.DrawImage($bmp, 0, 0, $nw, $nh); "
        "    $g.Dispose(); $bmp.Dispose(); "
        "  } "
        "  $ms = New-Object System.IO.MemoryStream; "
        "  $outBmp.Save($ms, [System.Drawing.Imaging.ImageFormat]::Png); "
        "  [Convert]::ToBase64String($ms.ToArray()); "
        "  $ms.Dispose(); $outBmp.Dispose() "
        "}"
    )
    env = os.environ.copy()
    env["ASTROPIX_ICON_CS"] = cs_def
    env["ASTROPIX_ICON_FILE"] = loc_path
    env["ASTROPIX_ICON_IDX"] = str(loc_idx)
    env["ASTROPIX_ICON_TGT"] = effective_target
    try:
        proc = subprocess.run(
            ["powershell", "-NoLogo", "-NoProfile", "-Command", ps_script],
            capture_output=True,
            text=True,
            env=env,
            timeout=8,
            creationflags=CREATE_NO_WINDOW,
        )
        b64 = proc.stdout.strip().splitlines()[-1].strip() if proc.returncode == 0 and proc.stdout.strip() else ""
        if b64 and len(b64) < 180000:
            return f"data:image/png;base64,{b64}"
    except Exception:
        pass
    return ""


def _infer_kind_from_target(target_path: str, fallback_kind: str = "file") -> str:
    t = str(target_path or "").strip()
    if not t:
        return fallback_kind
    if re.match(r"^https?://", t, flags=re.I):
        return "url"
    if os.path.isdir(t) or t.endswith("\\") or t.endswith("/"):
        return "folder"
    last_seg = re.split(r"[\\/]+", t.rstrip("\\/"))[-1].lower()
    if "." not in last_seg and not os.path.isfile(t):
        return "folder"
    if last_seg.endswith(".url"):
        return "url"
    if re.search(r"\.(bat|cmd|ps1|vbs|py|sh)$", last_seg):
        return "script"
    if re.search(r"\.(exe|msi|lnk|appref-ms|com)$", last_seg):
        return "application"
    if re.search(r"\.(fit|fits|xisf|tif|tiff|jpg|jpeg|png|webp|svg|txt|csv|log|pdf)$", last_seg):
        return "file"
    return fallback_kind


def _sanitize_dropped_label(raw_name: str, resolved_target: str = "") -> str:
    stem = re.sub(r"\.(exe|lnk|url|bat|cmd|ps1|vbs|py)$", "", str(raw_name or ""), flags=re.I).strip()
    if stem and not re.match(r"^\.+$", stem):
        return stem
    if resolved_target:
        seg = [s for s in re.split(r"[\\/]+", resolved_target) if s]
        if seg:
            t_stem = re.sub(r"\.(exe|lnk|url|bat|cmd|ps1|vbs|py)$", "", seg[-1], flags=re.I).strip()
            if t_stem and not re.match(r"^\.+$", t_stem):
                return t_stem
    return "Windows Shortcut"


def _find_matching_host_path(filename: str, is_folder: bool, cfg: dict[str, Any]) -> str:
    clean_fn = str(filename or "").strip()
    if not clean_fn or re.match(r"^\.+(?:\.(lnk|url))?$", clean_fn, flags=re.I):
        return ""
    lower_fn = clean_fn.lower()
    home_dir = os.path.expanduser("~")
    dso_root = str(cfg.get("dso_library_root") or "").strip()

    if is_folder:
        candidates = [
            os.path.join(dso_root, clean_fn) if dso_root else "",
            os.path.join(home_dir, "Desktop", clean_fn),
            os.path.join(home_dir, "Documents", clean_fn),
            os.path.join(home_dir, "Downloads", clean_fn),
            os.path.join(home_dir, "Pictures", clean_fn),
            os.path.join(APP_DIR, clean_fn),
            f"C:\\{clean_fn}",
            f"D:\\{clean_fn}",
            f"E:\\{clean_fn}",
        ]
        for c in candidates:
            if c and os.path.isdir(c):
                return c
        return ""

    # Check common Windows shortcut & script/data locations
    shortcut_roots = [
        os.path.join(home_dir, "Desktop"),
        os.path.join(os.environ.get("PUBLIC", "C:\\Users\\Public"), "Desktop"),
        os.path.join(os.environ.get("APPDATA", ""), "Microsoft", "Windows", "Start Menu", "Programs"),
        os.path.join(os.environ.get("ProgramData", "C:\\ProgramData"), "Microsoft", "Windows", "Start Menu", "Programs"),
    ]
    for s_root in shortcut_roots:
        if not s_root or not os.path.isdir(s_root):
            continue
        direct = os.path.join(s_root, clean_fn)
        if os.path.isfile(direct):
            return direct
        if not lower_fn.endswith(".lnk"):
            direct_lnk = os.path.join(s_root, re.sub(r"\.[A-Za-z0-9]{1,6}$", "", clean_fn) + ".lnk")
            if os.path.isfile(direct_lnk):
                return direct_lnk
        try:
            for cur_root, dirs, files in os.walk(s_root):
                rel_depth = os.path.relpath(cur_root, s_root).count(os.sep)
                if rel_depth >= 2:
                    dirs[:] = []
                for f in files:
                    if f.lower() == lower_fn:
                        return os.path.join(cur_root, f)
        except Exception:
            pass

    if lower_fn.endswith((".exe", ".bat", ".cmd", ".com")):
        which_hit = shutil.which(clean_fn)
        if which_hit and os.path.isfile(which_hit):
            return which_hit
        prog_roots = [
            os.environ.get("ProgramFiles", "C:\\Program Files"),
            os.environ.get("ProgramFiles(x86)", "C:\\Program Files (x86)"),
            os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs"),
        ]
        for p_root in prog_roots:
            if not p_root or not os.path.isdir(p_root):
                continue
            try:
                for entry in os.scandir(p_root):
                    if not entry.is_dir():
                        continue
                    cand1 = os.path.join(entry.path, clean_fn)
                    if os.path.isfile(cand1):
                        return cand1
                    cand_bin = os.path.join(entry.path, "bin", clean_fn)
                    if os.path.isfile(cand_bin):
                        return cand_bin
            except Exception:
                pass

    for f_root in (APP_DIR, dso_root, os.path.join(home_dir, "Documents"), os.path.join(home_dir, "Downloads")):
        if f_root and os.path.isdir(f_root):
            cand_f = os.path.join(f_root, clean_fn)
            if os.path.isfile(cand_f):
                return cand_f
    return ""


def resolve_dropped_desktop_item(body: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    filename = str(body.get("filename") or "").strip()
    raw_path = str(body.get("path") or "").strip()
    is_folder = bool(body.get("isDirectory"))
    content_b64 = str(body.get("contentBase64") or "").strip()

    target = ""
    work_dir = ""
    args_str = ""
    desc = ""
    icon_loc = ""
    kind_hint = "folder" if is_folder else "file"

    if raw_path and os.path.exists(os.path.expandvars(raw_path)):
        exp_path = os.path.expandvars(raw_path)
        if exp_path.lower().endswith(".lnk") and os.path.isfile(exp_path):
            lnk_meta = _read_lnk_via_windows_shell(exp_path)
            target = lnk_meta.get("target", "") or exp_path
            work_dir = lnk_meta.get("workingDir", "")
            args_str = lnk_meta.get("arguments", "")
            desc = lnk_meta.get("description", "")
            icon_loc = lnk_meta.get("iconLocation", "")
        elif exp_path.lower().endswith(".url") and os.path.isfile(exp_path):
            try:
                with open(exp_path, "r", encoding="utf-8", errors="ignore") as fh:
                    txt = fh.read()
                m = re.search(r"^\s*URL\s*=\s*(.+)$", txt, flags=re.I | re.M)
                if m:
                    raw_u = m.group(1).strip()
                    if raw_u.lower().startswith("file:///"):
                        raw_u = urllib.parse.unquote(re.sub(r"^file:/+", "", raw_u, flags=re.I)).replace("/", "\\")
                    target = raw_u
                    kind_hint = _infer_kind_from_target(target, "url")
                mi = re.search(r"^\s*IconFile\s*=\s*(.+)$", txt, flags=re.I | re.M)
                midx = re.search(r"^\s*IconIndex\s*=\s*(-?\d+)", txt, flags=re.I | re.M)
                if mi:
                    ic_file = mi.group(1).strip()
                    icon_loc = f"{ic_file},{midx.group(1)}" if (midx and "," not in ic_file) else ic_file
            except Exception:
                target = exp_path
        else:
            target = exp_path

    if not target and content_b64:
        try:
            raw_bytes = base64.b64decode(content_b64)
        except Exception:
            raw_bytes = b""
        if raw_bytes:
            if filename.lower().endswith(".url"):
                txt = raw_bytes.decode("utf-8", errors="ignore")
                m = re.search(r"^\s*URL\s*=\s*(.+)$", txt, flags=re.I | re.M)
                if m:
                    raw_u = m.group(1).strip()
                    if raw_u.lower().startswith("file:///"):
                        raw_u = urllib.parse.unquote(re.sub(r"^file:/+", "", raw_u, flags=re.I)).replace("/", "\\")
                    target = raw_u
                    kind_hint = _infer_kind_from_target(target, "url")
                mi = re.search(r"^\s*IconFile\s*=\s*(.+)$", txt, flags=re.I | re.M)
                midx = re.search(r"^\s*IconIndex\s*=\s*(-?\d+)", txt, flags=re.I | re.M)
                if mi:
                    ic_file = mi.group(1).strip()
                    icon_loc = f"{ic_file},{midx.group(1)}" if (midx and "," not in ic_file) else ic_file
            elif filename.lower().endswith(".lnk"):
                tmp_lnk = ""
                try:
                    fd, tmp_lnk = tempfile.mkstemp(suffix=".lnk", prefix="astropix_drop_")
                    os.write(fd, raw_bytes)
                    os.close(fd)
                    lnk_meta = _read_lnk_via_windows_shell(tmp_lnk)
                except Exception:
                    lnk_meta = parse_windows_lnk_bytes(raw_bytes)
                finally:
                    if tmp_lnk and os.path.exists(tmp_lnk):
                        try:
                            os.remove(tmp_lnk)
                        except Exception:
                            pass
                target = lnk_meta.get("target", "")
                work_dir = lnk_meta.get("workingDir", "")
                args_str = lnk_meta.get("arguments", "")
                desc = lnk_meta.get("description", "")
                icon_loc = lnk_meta.get("iconLocation", "")

    matched = ""
    if not target and filename:
        matched = _find_matching_host_path(filename, is_folder, cfg)
        if matched:
            if matched.lower().endswith(".lnk") and os.path.isfile(matched):
                lnk_meta = _read_lnk_via_windows_shell(matched)
                target = lnk_meta.get("target", "") or matched
                work_dir = lnk_meta.get("workingDir", "")
                args_str = lnk_meta.get("arguments", "")
                desc = lnk_meta.get("description", "")
                icon_loc = lnk_meta.get("iconLocation", "")
            elif matched.lower().endswith(".url") and os.path.isfile(matched):
                try:
                    with open(matched, "r", encoding="utf-8", errors="ignore") as fh:
                        txt = fh.read()
                    m = re.search(r"^\s*URL\s*=\s*(.+)$", txt, flags=re.I | re.M)
                    target = m.group(1).strip() if m else matched
                    mi = re.search(r"^\s*IconFile\s*=\s*(.+)$", txt, flags=re.I | re.M)
                    midx = re.search(r"^\s*IconIndex\s*=\s*(-?\d+)", txt, flags=re.I | re.M)
                    if mi:
                        ic_file = mi.group(1).strip()
                        icon_loc = f"{ic_file},{midx.group(1)}" if (midx and "," not in ic_file) else ic_file
                except Exception:
                    target = matched
            else:
                target = matched

    resolved = bool(target)
    final_kind = _infer_kind_from_target(target, kind_hint) if target else ("folder" if is_folder else _infer_kind_from_target(filename, "application" if filename.lower().endswith((".exe", ".lnk", ".msi")) else "file"))
    clean_label = _sanitize_dropped_label(filename, target)
    icon_data_url = _extract_windows_icon_data_url(icon_loc, target, raw_path or matched) if resolved else ""

    return {
        "resolved": resolved,
        "name": clean_label,
        "kind": final_kind,
        "target": target,
        "arguments": args_str,
        "workingDir": work_dir,
        "description": desc or (f"Shortcut → {target}" if resolved else ""),
        "iconDataUrl": icon_data_url,
    }


def _win_allow_and_snapshot_foreground() -> tuple[dict[int, int], int]:
    if os.name != "nt":
        return {}, 0
    try:
        from ctypes import wintypes

        u32 = ctypes.windll.user32
        u32.AllowSetForegroundWindow(ctypes.c_uint32(0xFFFFFFFF))
        u32.GetForegroundWindow.restype = wintypes.HWND
        fg_hwnd = int(u32.GetForegroundWindow() or 0)
        snap: dict[int, int] = {}

        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        u32.IsWindowVisible.argtypes = [wintypes.HWND]
        u32.IsWindowVisible.restype = wintypes.BOOL
        u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        u32.GetWindowThreadProcessId.restype = wintypes.DWORD

        def _cb(hwnd: int, _lp: int) -> bool:
            try:
                if hwnd and u32.IsWindowVisible(hwnd):
                    pid = wintypes.DWORD(0)
                    u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                    snap[int(hwnd)] = int(pid.value)
            except Exception:
                pass
            return True

        u32.EnumWindows(WNDENUMPROC(_cb), 0)
        return snap, fg_hwnd
    except Exception:
        return {}, 0


def _win_get_hwnd_meta(hwnd: int) -> tuple[int, str, str, str, int, int]:
    """Return (pid, title, class_name, exe_basename_lower, width, height) for an HWND on Windows."""
    try:
        from ctypes import wintypes

        u32 = ctypes.windll.user32
        k32 = ctypes.windll.kernel32
        pid = wintypes.DWORD(0)
        u32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
        tbuf = ctypes.create_unicode_buffer(256)
        u32.GetWindowTextW(wintypes.HWND(hwnd), tbuf, 256)
        cbuf = ctypes.create_unicode_buffer(128)
        u32.GetClassNameW(wintypes.HWND(hwnd), cbuf, 128)
        rect = wintypes.RECT()
        u32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect))
        w = max(0, int(rect.right - rect.left))
        h = max(0, int(rect.bottom - rect.top))
        exe_base = ""
        if pid.value:
            hp = k32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
            if hp:
                try:
                    pbuf = ctypes.create_unicode_buffer(512)
                    plen = wintypes.DWORD(512)
                    if k32.QueryFullProcessImageNameW(hp, 0, pbuf, ctypes.byref(plen)):
                        exe_base = os.path.basename(pbuf.value).lower()
                finally:
                    k32.CloseHandle(hp)
        return int(pid.value), tbuf.value.strip(), cbuf.value.strip(), exe_base, w, h
    except Exception:
        return 0, "", "", "", 0, 0


def _win_force_foreground_hwnd(hwnd: int) -> bool:
    if os.name != "nt" or not hwnd:
        return False
    try:
        from ctypes import wintypes

        u32 = ctypes.windll.user32
        k32 = ctypes.windll.kernel32
        h = wintypes.HWND(hwnd)
        if not u32.IsWindow(h):
            return False

        u32.IsIconic.argtypes = [wintypes.HWND]
        u32.IsIconic.restype = wintypes.BOOL
        u32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        u32.ShowWindow.restype = wintypes.BOOL
        u32.GetForegroundWindow.restype = wintypes.HWND
        u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        u32.GetWindowThreadProcessId.restype = wintypes.DWORD
        k32.GetCurrentThreadId.restype = wintypes.DWORD
        u32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
        u32.AttachThreadInput.restype = wintypes.BOOL
        u32.BringWindowToTop.argtypes = [wintypes.HWND]
        u32.SetForegroundWindow.argtypes = [wintypes.HWND]
        u32.SetForegroundWindow.restype = wintypes.BOOL
        u32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint]
        u32.SwitchToThisWindow.argtypes = [wintypes.HWND, wintypes.BOOL]
        u32.SetActiveWindow.argtypes = [wintypes.HWND]
        u32.SetFocus.argtypes = [wintypes.HWND]

        if u32.IsIconic(h):
            u32.ShowWindow(h, 9)  # SW_RESTORE
        else:
            u32.ShowWindow(h, 5)  # SW_SHOW

        try:
            u32.AllowSetForegroundWindow(ctypes.c_uint32(0xFFFFFFFF))
        except Exception:
            pass

        fg_hwnd = u32.GetForegroundWindow()
        cur_tid = k32.GetCurrentThreadId()
        fg_tid = u32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
        tgt_tid = u32.GetWindowThreadProcessId(h, None)

        attached_fg = False
        attached_tgt = False
        try:
            if fg_tid and fg_tid != cur_tid:
                attached_fg = bool(u32.AttachThreadInput(cur_tid, fg_tid, True))
            if tgt_tid and tgt_tid != cur_tid and tgt_tid != fg_tid:
                attached_tgt = bool(u32.AttachThreadInput(cur_tid, tgt_tid, True))
            u32.BringWindowToTop(h)
            u32.SetForegroundWindow(h)
            u32.SetWindowPos(h, wintypes.HWND(-1), 0, 0, 0, 0, 0x0043)  # HWND_TOPMOST | NOMOVE | NOSIZE | SHOWWINDOW
            u32.SetWindowPos(h, wintypes.HWND(-2), 0, 0, 0, 0, 0x0043)  # HWND_NOTOPMOST
            u32.SwitchToThisWindow(h, True)
            u32.SetActiveWindow(h)
            u32.SetFocus(h)
        finally:
            if attached_tgt:
                u32.AttachThreadInput(cur_tid, tgt_tid, False)
            if attached_fg:
                u32.AttachThreadInput(cur_tid, fg_tid, False)

        return int(u32.GetForegroundWindow() or 0) == int(hwnd)
    except Exception:
        return False


def _set_desktop_launch_status(launch_id: str, status: str, detail: str = "", hwnd: int = 0) -> None:
    if not launch_id:
        return
    now_t = time.monotonic()
    with DESKTOP_LAUNCH_LOCK:
        stale = [k for k, v in DESKTOP_LAUNCH_TRACKER.items() if now_t - float(v.get("startedAt") or 0.0) > 60.0]
        for k in stale:
            DESKTOP_LAUNCH_TRACKER.pop(k, None)
        entry = DESKTOP_LAUNCH_TRACKER.get(launch_id)
        if entry is None:
            entry = {"startedAt": now_t}
            DESKTOP_LAUNCH_TRACKER[launch_id] = entry
        entry["status"] = status
        if detail:
            entry["detail"] = detail
        if hwnd:
            entry["hwnd"] = int(hwnd)
        entry["updatedAt"] = now_t


def _spawn_win_focus_waiter(
    before_snap: dict[int, int],
    launcher_hwnd: int,
    launched_pid: int,
    hint_name: str,
    target_path: str,
    kind: str,
    launch_id: str = "",
) -> None:
    if os.name != "nt":
        _set_desktop_launch_status(launch_id, "focused", hint_name or target_path)
        return

    expected_exe = os.path.basename(str(target_path or "")).lower() if str(target_path or "").lower().endswith((".exe", ".com")) else ""
    expected_stem = re.sub(r"\.(exe|lnk|bat|cmd|ps1|url)$", "", expected_exe or str(hint_name or ""), flags=re.I).lower().strip()
    skip_classes = {"Shell_TrayWnd", "Shell_SecondaryTrayWnd", "Progman", "WorkerW", "tooltips_class32", "IME", "MSCTFIME UI"}

    def _worker() -> None:
        try:
            from ctypes import wintypes

            u32 = ctypes.windll.user32
            WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
            u32.IsWindowVisible.argtypes = [wintypes.HWND]
            u32.IsWindowVisible.restype = wintypes.BOOL
            u32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
            u32.GetWindowLongW.restype = ctypes.c_long

            focused_hwnds: set[int] = set()
            first_focus_at = 0.0
            last_focused_hwnd = 0
            reasserted_focus = False
            start_t = time.monotonic()

            while time.monotonic() - start_t < 20.0:
                time.sleep(0.16)
                elapsed = time.monotonic() - start_t
                visible_now: list[int] = []

                def _enum_cb(hwnd: int, _lp: int) -> bool:
                    try:
                        if hwnd and hwnd != launcher_hwnd and u32.IsWindowVisible(hwnd):
                            ex_style = int(u32.GetWindowLongW(hwnd, -20) or 0)  # GWL_EXSTYLE
                            if not (ex_style & 0x00000080):  # not WS_EX_TOOLWINDOW
                                visible_now.append(int(hwnd))
                    except Exception:
                        pass
                    return True

                u32.EnumWindows(WNDENUMPROC(_enum_cb), 0)

                candidates: list[tuple[int, int, str]] = []
                for hwnd in visible_now:
                    if hwnd in focused_hwnds:
                        continue
                    is_new = hwnd not in before_snap
                    pid, title, cls_name, exe_base, w, h = _win_get_hwnd_meta(hwnd)
                    if cls_name in skip_classes or w < 100 or h < 70:
                        continue
                    if not title and pid != launched_pid:
                        continue

                    score = 0
                    if launched_pid and pid == launched_pid:
                        score = 100 if is_new else 85
                    elif is_new and kind == "folder" and cls_name == "CabinetWClass":
                        score = 95
                    elif is_new and expected_exe and exe_base == expected_exe:
                        score = 92
                    elif is_new and expected_stem and expected_stem in (title.lower() + " " + exe_base):
                        score = 88
                    elif is_new and kind == "url" and exe_base in ("chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe", "vivaldi.exe"):
                        score = 84
                    elif is_new and title and w >= 160 and h >= 100 and elapsed >= 0.25:
                        score = 70
                    elif not is_new and elapsed >= 0.8:
                        if kind == "folder" and cls_name == "CabinetWClass" and expected_stem and expected_stem in title.lower():
                            score = 65
                        elif expected_exe and exe_base == expected_exe and title:
                            score = 62
                        elif expected_stem and len(expected_stem) >= 3 and expected_stem in title.lower():
                            score = 60
                        elif kind == "url" and exe_base in ("chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe", "vivaldi.exe") and title:
                            score = 55

                    if score > 0:
                        candidates.append((score, hwnd, title))

                if candidates:
                    candidates.sort(key=lambda triple: triple[0], reverse=True)
                    best_hwnd = candidates[0][1]
                    best_title = candidates[0][2]
                    _win_force_foreground_hwnd(best_hwnd)
                    focused_hwnds.add(best_hwnd)
                    last_focused_hwnd = best_hwnd
                    if first_focus_at == 0.0:
                        first_focus_at = time.monotonic()
                    _set_desktop_launch_status(launch_id, "focused", best_title or hint_name, best_hwnd)

                if first_focus_at > 0.0 and not reasserted_focus and (time.monotonic() - first_focus_at) >= 0.35:
                    reasserted_focus = True
                    if last_focused_hwnd:
                        _win_force_foreground_hwnd(last_focused_hwnd)

                if first_focus_at > 0.0 and (time.monotonic() - first_focus_at) > 2.4:
                    break

            if first_focus_at == 0.0:
                _set_desktop_launch_status(launch_id, "timeout", hint_name or target_path)
        except Exception:
            _set_desktop_launch_status(launch_id, "timeout", hint_name or target_path)

    threading.Thread(target=_worker, daemon=True).start()


def _win_shell_execute_get_pid(file_path: str, args_str: str = "", cwd: Optional[str] = None) -> tuple[bool, int]:
    """Launch via Win32 ShellExecuteExW(SW_SHOWNORMAL) returning (ok, pid)."""
    if os.name != "nt":
        return False, 0
    try:
        from ctypes import wintypes

        class SHELLEXECUTEINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("fMask", ctypes.c_ulong),
                ("hwnd", wintypes.HWND),
                ("lpVerb", wintypes.LPCWSTR),
                ("lpFile", wintypes.LPCWSTR),
                ("lpParameters", wintypes.LPCWSTR),
                ("lpDirectory", wintypes.LPCWSTR),
                ("nShow", ctypes.c_int),
                ("hInstApp", wintypes.HINSTANCE),
                ("lpIDList", ctypes.c_void_p),
                ("lpClass", wintypes.LPCWSTR),
                ("hkeyClass", wintypes.HKEY),
                ("dwHotKey", wintypes.DWORD),
                ("hIconOrMonitor", wintypes.HANDLE),
                ("hProcess", wintypes.HANDLE),
            ]

        s32 = ctypes.windll.shell32
        k32 = ctypes.windll.kernel32
        s32.ShellExecuteExW.argtypes = [ctypes.POINTER(SHELLEXECUTEINFO)]
        s32.ShellExecuteExW.restype = wintypes.BOOL
        k32.GetProcessId.argtypes = [wintypes.HANDLE]
        k32.GetProcessId.restype = wintypes.DWORD
        k32.CloseHandle.argtypes = [wintypes.HANDLE]

        sei = SHELLEXECUTEINFO()
        sei.cbSize = ctypes.sizeof(SHELLEXECUTEINFO)
        sei.fMask = 0x00000040  # SEE_MASK_NOCLOSEPROCESS
        sei.lpVerb = "open"
        sei.lpFile = file_path
        sei.lpParameters = args_str or None
        sei.lpDirectory = cwd or None
        sei.nShow = 1  # SW_SHOWNORMAL

        ok = bool(s32.ShellExecuteExW(ctypes.byref(sei)))
        pid = 0
        if sei.hProcess:
            pid = int(k32.GetProcessId(sei.hProcess) or 0)
            k32.CloseHandle(sei.hProcess)
        return ok, pid
    except Exception:
        return False, 0


def launch_desktop_shortcut_on_host(shortcut: dict[str, Any], launch_id: str = "") -> tuple[bool, str]:
    kind = str(shortcut.get("kind") or "application")
    target = str(shortcut.get("target") or "").strip().strip('"').strip("'")
    args_str = str(shortcut.get("arguments") or "").strip()
    work_dir = str(shortcut.get("workingDir") or "").strip().strip('"').strip("'")
    shortcut_name = str(shortcut.get("name") or "")

    if kind == "internal_tab":
        _set_desktop_launch_status(launch_id, "focused", shortcut_name or target)
        return True, f"Switched to {shortcut_name or target}"
    if not target:
        _set_desktop_launch_status(launch_id, "error", "Shortcut target path is empty.")
        return False, "Shortcut target path is empty."
    if kind == "url" or re.match(r"^https?://", target, flags=re.I):
        try:
            snap, fg_hwnd = _win_allow_and_snapshot_foreground()
            if os.name == "nt":
                ok_sh, pid_sh = _win_shell_execute_get_pid(target)
                if not ok_sh:
                    webbrowser.open(target, new=2)
                _spawn_win_focus_waiter(snap, fg_hwnd, pid_sh, shortcut_name, target, "url", launch_id=launch_id)
            else:
                webbrowser.open(target, new=2)
                _set_desktop_launch_status(launch_id, "focused", shortcut_name or target)
            return True, f"Opened {target} in default browser."
        except Exception as exc:
            _set_desktop_launch_status(launch_id, "error", str(exc))
            return False, f"Unable to open URL: {exc}"
    if os.name == "nt" and re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]{1,20}:", target) and not re.match(r"^[a-zA-Z]:", target):
        try:
            snap, fg_hwnd = _win_allow_and_snapshot_foreground()
            ok_sh, pid_sh = _win_shell_execute_get_pid(target)
            if not ok_sh:
                os.startfile(target)  # type: ignore[attr-defined]
            _spawn_win_focus_waiter(snap, fg_hwnd, pid_sh, shortcut_name, target, kind, launch_id=launch_id)
            return True, f"Launched {shortcut_name or target} on Windows 11."
        except Exception as exc:
            _set_desktop_launch_status(launch_id, "error", str(exc))
            return False, f"Failed to launch URI: {exc}"
    if kind == "folder":
        ok, detail = open_in_windows_explorer(target, launch_id=launch_id)
        if not ok:
            _set_desktop_launch_status(launch_id, "error", detail)
        return (True, f"Opened folder in Windows Explorer: {detail}") if ok else (False, detail)

    resolved_target = os.path.expanduser(os.path.expandvars(target))
    if not os.path.exists(resolved_target):
        which_hit = shutil.which(resolved_target)
        if which_hit:
            resolved_target = which_hit
        else:
            msg = f"Target not found on this PC: {resolved_target}. Update the path in Properties or use Browse."
            _set_desktop_launch_status(launch_id, "error", msg)
            return False, msg

    resolved_work_dir = os.path.expanduser(os.path.expandvars(work_dir)) if work_dir else ""
    cwd = resolved_work_dir if (resolved_work_dir and os.path.isdir(resolved_work_dir)) else (os.path.dirname(resolved_target) or None)
    try:
        if os.name == "nt":
            snap, fg_hwnd = _win_allow_and_snapshot_foreground()
            launched_pid = 0
            if args_str and resolved_target.lower().endswith((".exe", ".bat", ".cmd", ".com")):
                arg_list = shlex.split(args_str, posix=False)
                si = subprocess.STARTUPINFO()
                si.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 1)
                si.wShowWindow = 1
                new_pg = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                proc = subprocess.Popen([resolved_target, *arg_list], cwd=cwd, startupinfo=si, creationflags=new_pg)
                launched_pid = proc.pid
            else:
                ok_sh, pid_sh = _win_shell_execute_get_pid(resolved_target, args_str, cwd)
                if ok_sh:
                    launched_pid = pid_sh
                else:
                    os.startfile(resolved_target)  # type: ignore[attr-defined]
            _spawn_win_focus_waiter(snap, fg_hwnd, launched_pid, shortcut_name, resolved_target, kind, launch_id=launch_id)
            return True, f"Launched {shortcut_name or resolved_target} on Windows 11."
        subprocess.Popen([resolved_target], cwd=cwd)
        _set_desktop_launch_status(launch_id, "focused", shortcut_name or resolved_target)
        return True, f"Launched {shortcut_name or resolved_target}."
    except Exception as exc:
        _set_desktop_launch_status(launch_id, "error", str(exc))
        return False, f"Failed to launch target: {exc}"


def cancel_pending_shutdown() -> None:
    global SHUTDOWN_TIMER
    if SHUTDOWN_TIMER is not None:
        SHUTDOWN_TIMER.cancel()
        SHUTDOWN_TIMER = None


def schedule_shutdown(server: socketserver.TCPServer, delay_sec: float = 2.5) -> None:
    global SHUTDOWN_TIMER
    cancel_pending_shutdown()

    def _do_shutdown() -> None:
        try:
            server.shutdown()
        except Exception:
            pass

    SHUTDOWN_TIMER = threading.Timer(delay_sec, _do_shutdown)
    SHUTDOWN_TIMER.daemon = True
    SHUTDOWN_TIMER.start()


def _is_path_under_root(target_real: str, root_real: str) -> bool:
    for fn in (os.path.abspath, os.path.realpath):
        try:
            r_clean = os.path.normcase(fn(to_display_path(root_real)))
            t_clean = os.path.normcase(fn(to_display_path(target_real)))
            if os.path.commonpath([r_clean, t_clean]) == r_clean:
                return True
        except ValueError:
            continue
    return False


def _png_chunk(tag: bytes, payload: bytes) -> bytes:
    body = tag + payload
    return struct.pack(">I", len(payload)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)


def _encode_png_bytes(width: int, height: int, rows_rgba_or_rgb: list[bytes], has_alpha: bool = False) -> bytes:
    color_type = 6 if has_alpha else 2
    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    raw_lines = b"".join(b"\x00" + row for row in rows_rgba_or_rgb)
    compressed = zlib.compress(raw_lines, level=4)
    return b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", compressed) + _png_chunk(b"IEND", b"")


def _read_tiff_uint_list(
    fh: Any, ftype: int, count: int, val_off_bytes: bytes, endian: str, is_bigtiff: bool = False
) -> list[int]:
    type_map: dict[int, tuple[int, str]] = {
        1: (1, "B"),
        3: (2, "H"),
        4: (4, "I"),
        6: (1, "b"),
        8: (2, "h"),
        9: (4, "i"),
        16: (8, "Q"),
        17: (8, "q"),
        18: (8, "Q"),
    }
    if ftype not in type_map or count <= 0:
        return []
    tsize, fmt_char = type_map[ftype]
    total = count * tsize
    inline_limit = 8 if is_bigtiff else 4
    if total <= inline_limit:
        raw = val_off_bytes[:total]
    else:
        off = struct.unpack(f"{endian}{'Q' if is_bigtiff else 'I'}", val_off_bytes[:inline_limit])[0]
        fh.seek(off)
        raw = fh.read(total)
    if len(raw) < total:
        return []
    return list(struct.unpack(f"{endian}{count}{fmt_char}", raw))


def _decompress_packbits(data: bytes) -> bytes:
    out = bytearray()
    i = 0
    n = len(data)
    while i < n:
        b = data[i]
        i += 1
        if b < 128:
            cnt = b + 1
            out.extend(data[i : i + cnt])
            i += cnt
        elif b > 128:
            cnt = 257 - b
            if i < n:
                out.extend(bytes([data[i]]) * cnt)
                i += 1
    return bytes(out)


def _decompress_tiff_lzw_variant(data: bytes, early_change: int = 1) -> bytes:
    if not data:
        return b""
    out = bytearray()
    bit_pos = 0
    total_bits = len(data) * 8
    code_size = 9
    table: list[bytes] = [bytes([i]) for i in range(256)] + [b"", b""]
    old_entry = b""

    while bit_pos + code_size <= total_bits:
        byte_idx = bit_pos >> 3
        bit_off = bit_pos & 7
        span = data[byte_idx : byte_idx + 3]
        acc = 0
        for b_v in span:
            acc = (acc << 8) | b_v
        shift = (len(span) * 8) - bit_off - code_size
        if shift < 0:
            break
        code = (acc >> shift) & ((1 << code_size) - 1)
        bit_pos += code_size

        if code == 257:
            break
        if code == 256:
            table = [bytes([i]) for i in range(256)] + [b"", b""]
            code_size = 9
            old_entry = b""
            continue

        t_len = len(table)
        if code < t_len:
            entry = table[code]
        elif code == t_len and old_entry:
            entry = old_entry + old_entry[:1]
        else:
            break

        out.extend(entry)
        if old_entry:
            if t_len < 4096:
                table.append(old_entry + entry[:1])
                new_len = len(table)
                if new_len == (1 << code_size) - early_change and code_size < 12:
                    code_size += 1
        old_entry = entry

    return bytes(out)


def _decompress_tiff_lzw(data: bytes, expected_min_len: int = 0) -> bytes:
    res = _decompress_tiff_lzw_variant(data, early_change=1)
    if expected_min_len > 0 and len(res) < expected_min_len:
        alt = _decompress_tiff_lzw_variant(data, early_change=0)
        if len(alt) > len(res):
            return alt
    return res


def _apply_tiff_predictor(
    raw_buf: bytes,
    predictor: int,
    bps: int,
    stride: int,
    row_pixels: int,
    row_len: int,
    endian: str,
) -> bytes:
    if not raw_buf or predictor not in (2, 3) or row_len <= 0:
        return raw_buf
    n_rows = len(raw_buf) // row_len
    if n_rows <= 0:
        return raw_buf

    if predictor == 2:
        b_arr = bytearray(raw_buf)
        if bps == 8:
            for r_i in range(n_rows):
                r_off = r_i * row_len
                for c_i in range(stride, row_len):
                    b_arr[r_off + c_i] = (b_arr[r_off + c_i] + b_arr[r_off + c_i - stride]) & 0xFF
        elif bps == 16:
            row_u16 = row_pixels * stride
            for r_i in range(n_rows):
                r_off = r_i * row_len
                for c_i in range(stride, row_u16):
                    pos_cur = r_off + c_i * 2
                    pos_prev = r_off + (c_i - stride) * 2
                    if pos_cur + 2 <= len(b_arr):
                        v_cur = struct.unpack_from(f"{endian}H", b_arr, pos_cur)[0]
                        v_prev = struct.unpack_from(f"{endian}H", b_arr, pos_prev)[0]
                        struct.pack_into(f"{endian}H", b_arr, pos_cur, (v_cur + v_prev) & 0xFFFF)
        elif bps == 32:
            row_u32 = row_pixels * stride
            for r_i in range(n_rows):
                r_off = r_i * row_len
                for c_i in range(stride, row_u32):
                    pos_cur = r_off + c_i * 4
                    pos_prev = r_off + (c_i - stride) * 4
                    if pos_cur + 4 <= len(b_arr):
                        v_cur = struct.unpack_from(f"{endian}I", b_arr, pos_cur)[0]
                        v_prev = struct.unpack_from(f"{endian}I", b_arr, pos_prev)[0]
                        struct.pack_into(f"{endian}I", b_arr, pos_cur, (v_cur + v_prev) & 0xFFFFFFFF)
        return bytes(b_arr)

    if predictor == 3 and bps in (16, 32, 64):
        bytes_per_sample = bps // 8
        samples_in_row = row_pixels * stride
        if samples_in_row * bytes_per_sample != row_len:
            return raw_buf
        out_arr = bytearray(len(raw_buf))
        if len(raw_buf) > n_rows * row_len:
            out_arr[n_rows * row_len :] = raw_buf[n_rows * row_len :]
        for r_i in range(n_rows):
            r_off = r_i * row_len
            row_diff = bytearray(raw_buf[r_off : r_off + row_len])
            for c_i in range(stride, row_len):
                row_diff[c_i] = (row_diff[c_i] + row_diff[c_i - stride]) & 0xFF
            for s_i in range(samples_in_row):
                dst_base = r_off + s_i * bytes_per_sample
                for b_plane in range(bytes_per_sample):
                    byte_val = row_diff[b_plane * samples_in_row + s_i]
                    if endian == "<":
                        out_arr[dst_base + (bytes_per_sample - 1 - b_plane)] = byte_val
                    else:
                        out_arr[dst_base + b_plane] = byte_val
        return bytes(out_arr)

    return raw_buf


def _decode_uncompressed_tiff_to_png(file_path: str, max_dim: int) -> Optional[bytes]:
    """Zero-dependency pure Python decoder for Uncompressed, LZW, DEFLATE, and PackBits 8/16/32/64-bit int & float RGB/RGBA/Gray TIFFs."""
    try:
        with open(file_path, "rb") as fh:
            hdr = fh.read(16)
            if len(hdr) < 8:
                return None
            endian = "<" if hdr[:2] == b"II" else (">" if hdr[:2] == b"MM" else "")
            if not endian:
                return None
            magic = struct.unpack(f"{endian}H", hdr[2:4])[0]
            is_bigtiff = magic == 43
            if magic not in (42, 43):
                return None
            if is_bigtiff:
                if len(hdr) < 16:
                    return None
                off_size, zero_pad, first_ifd = struct.unpack(f"{endian}HHQ", hdr[4:16])
                if off_size != 8 or zero_pad != 0:
                    return None
            else:
                first_ifd = struct.unpack(f"{endian}I", hdr[4:8])[0]

            fh.seek(first_ifd)
            if is_bigtiff:
                cnt_raw = fh.read(8)
                if len(cnt_raw) < 8:
                    return None
                entry_count = struct.unpack(f"{endian}Q", cnt_raw)[0]
                entry_size = 20
            else:
                cnt_raw = fh.read(2)
                if len(cnt_raw) < 2:
                    return None
                entry_count = struct.unpack(f"{endian}H", cnt_raw)[0]
                entry_size = 12

            if entry_count <= 0 or entry_count > 4096:
                return None
            entries_raw = fh.read(entry_count * entry_size)
            if len(entries_raw) < entry_count * entry_size:
                return None

            width = 0
            height = 0
            compression = 1
            photometric = 2
            samples_per_pixel = 1
            planar_config = 1
            sample_format = 1
            predictor = 1
            rows_per_strip = 0
            bps_list = [8]
            strip_offsets: list[int] = []
            strip_byte_counts: list[int] = []
            tile_width = 0
            tile_length = 0
            tile_offsets: list[int] = []
            tile_byte_counts: list[int] = []

            wanted_tags = {
                0x0100, 0x0101, 0x0102, 0x0103, 0x0106, 0x0111, 0x0115, 0x0116,
                0x0117, 0x011C, 0x013D, 0x0142, 0x0143, 0x0144, 0x0145, 0x0153,
            }

            for i in range(entry_count):
                pos = i * entry_size
                if is_bigtiff:
                    tag, ftype, count = struct.unpack_from(f"{endian}HHQ", entries_raw, pos)
                    val_bytes = entries_raw[pos + 12 : pos + 20]
                else:
                    tag, ftype, count = struct.unpack_from(f"{endian}HHI", entries_raw, pos)
                    val_bytes = entries_raw[pos + 8 : pos + 12]
                if tag not in wanted_tags:
                    continue
                vals = _read_tiff_uint_list(fh, ftype, int(count), val_bytes, endian, is_bigtiff=is_bigtiff)
                if not vals:
                    continue
                if tag == 0x0100:
                    width = vals[0]
                elif tag == 0x0101:
                    height = vals[0]
                elif tag == 0x0102:
                    bps_list = vals
                elif tag == 0x0103:
                    compression = vals[0]
                elif tag == 0x0106:
                    photometric = vals[0]
                elif tag == 0x0111:
                    strip_offsets = vals
                elif tag == 0x0115:
                    samples_per_pixel = vals[0]
                elif tag == 0x0116:
                    rows_per_strip = vals[0]
                elif tag == 0x0117:
                    strip_byte_counts = vals
                elif tag == 0x011C:
                    planar_config = vals[0]
                elif tag == 0x013D:
                    predictor = vals[0]
                elif tag == 0x0142:
                    tile_width = vals[0]
                elif tag == 0x0143:
                    tile_length = vals[0]
                elif tag == 0x0144:
                    tile_offsets = vals
                elif tag == 0x0145:
                    tile_byte_counts = vals
                elif tag == 0x0153:
                    sample_format = vals[0]

            is_tiled = bool(tile_offsets and tile_width > 0 and tile_length > 0)
            if width <= 0 or height <= 0 or compression not in (1, 5, 8, 32946, 32773):
                return None
            if not strip_offsets and not is_tiled:
                return None
            if sample_format not in (1, 2, 3) or samples_per_pixel < 1 or planar_config not in (1, 2):
                return None
            bps = bps_list[0] if bps_list else 8
            if bps not in (8, 16, 32, 64):
                return None
            if sample_format == 3 and bps not in (16, 32, 64):
                return None
            if not rows_per_strip or rows_per_strip > height:
                rows_per_strip = height

            scale = min(1.0, float(max_dim) / float(max(width, height))) if max_dim > 0 else 1.0
            out_w = max(1, int(round(width * scale)))
            out_h = max(1, int(round(height * scale)))
            bytes_per_sample = bps // 8
            sx_list = [min(width - 1, (ox * width) // out_w) for ox in range(out_w)]

            def _decompress_chunk(raw_chunk: bytes, expected_bytes: int, chunk_pixels_w: int, chunk_row_len: int) -> bytes:
                if compression == 1:
                    dec = raw_chunk
                elif compression in (8, 32946):
                    try:
                        dec = zlib.decompress(raw_chunk)
                    except Exception:
                        try:
                            dec = zlib.decompress(raw_chunk, -15)
                        except Exception:
                            dec = b""
                elif compression == 5:
                    dec = _decompress_tiff_lzw(raw_chunk, expected_min_len=expected_bytes)
                elif compression == 32773:
                    dec = _decompress_packbits(raw_chunk)
                else:
                    dec = b""
                if dec and predictor in (2, 3):
                    stride = samples_per_pixel if planar_config == 1 else 1
                    dec = _apply_tiff_predictor(dec, predictor, bps, stride, chunk_pixels_w, chunk_row_len, endian)
                return dec

            def _read_sample_float(buf_r: bytes, byte_pos: int) -> float:
                if byte_pos + bytes_per_sample > len(buf_r):
                    return 0.0
                if sample_format == 3:
                    if bps == 32:
                        fv = struct.unpack_from(f"{endian}f", buf_r, byte_pos)[0]
                    elif bps == 64:
                        fv = struct.unpack_from(f"{endian}d", buf_r, byte_pos)[0]
                    else:
                        fv = struct.unpack_from(f"{endian}e", buf_r, byte_pos)[0]
                    if fv != fv or fv == float("inf") or fv == float("-inf"):
                        return 0.0
                    return float(fv)
                if sample_format == 2:
                    if bps == 8:
                        return (struct.unpack_from("b", buf_r, byte_pos)[0] + 128.0) / 255.0
                    if bps == 16:
                        return (struct.unpack_from(f"{endian}h", buf_r, byte_pos)[0] + 32768.0) / 65535.0
                    if bps == 32:
                        return (struct.unpack_from(f"{endian}i", buf_r, byte_pos)[0] + 2147483648.0) / 4294967295.0
                    return 0.0
                if bps == 8:
                    return buf_r[byte_pos] / 255.0
                if bps == 16:
                    return struct.unpack_from(f"{endian}H", buf_r, byte_pos)[0] / 65535.0
                if bps == 32:
                    return struct.unpack_from(f"{endian}I", buf_r, byte_pos)[0] / 4294967295.0
                if bps == 64:
                    return struct.unpack_from(f"{endian}Q", buf_r, byte_pos)[0] / 18446744073709551615.0
                return 0.0

            float_rows: list[list[float]] = []

            if is_tiled and planar_config == 1:
                tiles_across = (width + tile_width - 1) // tile_width
                px_stride = samples_per_pixel * bytes_per_sample
                tile_row_len = tile_width * px_stride
                tile_expected = tile_length * tile_row_len
                tile_cache: dict[int, bytes] = {}

                def _get_tile(t_idx: int) -> bytes:
                    if t_idx >= len(tile_offsets):
                        return b""
                    if t_idx not in tile_cache:
                        fh.seek(tile_offsets[t_idx])
                        c_len = tile_byte_counts[t_idx] if t_idx < len(tile_byte_counts) else tile_expected
                        raw_t = fh.read(c_len)
                        tile_cache[t_idx] = _decompress_chunk(raw_t, tile_expected, tile_width, tile_row_len)
                    return tile_cache[t_idx]

                for oy in range(out_h):
                    sy = min(height - 1, (oy * height) // out_h)
                    ty = sy // tile_length
                    in_ty = sy % tile_length
                    f_row: list[float] = [0.0] * (out_w * 3)
                    for ox, sx in enumerate(sx_list):
                        tx = sx // tile_width
                        in_tx = sx % tile_width
                        t_buf = _get_tile(ty * tiles_across + tx)
                        base = in_ty * tile_row_len + in_tx * px_stride
                        di = ox * 3
                        if samples_per_pixel == 1:
                            g = _read_sample_float(t_buf, base)
                            f_row[di] = g
                            f_row[di + 1] = g
                            f_row[di + 2] = g
                        else:
                            f_row[di] = _read_sample_float(t_buf, base)
                            f_row[di + 1] = _read_sample_float(t_buf, base + bytes_per_sample)
                            f_row[di + 2] = _read_sample_float(t_buf, base + bytes_per_sample * 2)
                    float_rows.append(f_row)
            else:
                strip_cache: dict[int, bytes] = {}

                def _get_strip_row(s_idx: int, s_row: int, row_len: int) -> bytes:
                    if s_idx >= len(strip_offsets):
                        return b""
                    if compression == 1 and predictor == 1:
                        fh.seek(strip_offsets[s_idx] + s_row * row_len)
                        return fh.read(row_len)
                    if s_idx not in strip_cache:
                        fh.seek(strip_offsets[s_idx])
                        expected_s = rows_per_strip * row_len
                        c_len = strip_byte_counts[s_idx] if s_idx < len(strip_byte_counts) else expected_s
                        raw_strip = fh.read(c_len)
                        strip_cache[s_idx] = _decompress_chunk(raw_strip, expected_s, width, row_len)
                    buf_s = strip_cache[s_idx]
                    start_b = s_row * row_len
                    return buf_s[start_b : start_b + row_len]

                if planar_config == 1:
                    px_stride = samples_per_pixel * bytes_per_sample
                    row_bytes_len = width * px_stride
                    for oy in range(out_h):
                        sy = min(height - 1, (oy * height) // out_h)
                        strip_idx = sy // rows_per_strip
                        if strip_idx >= len(strip_offsets):
                            break
                        strip_row = sy % rows_per_strip
                        row_buf = _get_strip_row(strip_idx, strip_row, row_bytes_len)
                        f_row = [0.0] * (out_w * 3)
                        for ox, sx in enumerate(sx_list):
                            base = sx * px_stride
                            if base + px_stride > len(row_buf):
                                break
                            di = ox * 3
                            if samples_per_pixel == 1:
                                g = _read_sample_float(row_buf, base)
                                f_row[di] = g
                                f_row[di + 1] = g
                                f_row[di + 2] = g
                            else:
                                f_row[di] = _read_sample_float(row_buf, base)
                                f_row[di + 1] = _read_sample_float(row_buf, base + bytes_per_sample)
                                f_row[di + 2] = _read_sample_float(row_buf, base + bytes_per_sample * 2)
                        float_rows.append(f_row)
                else:
                    strips_per_plane = (height + rows_per_strip - 1) // rows_per_strip
                    if len(strip_offsets) < strips_per_plane * min(3, samples_per_pixel):
                        return None
                    row_bytes_len = width * bytes_per_sample
                    for oy in range(out_h):
                        sy = min(height - 1, (oy * height) // out_h)
                        strip_in_plane = sy // rows_per_strip
                        strip_row = sy % rows_per_strip
                        planes = [
                            _get_strip_row(ch * strips_per_plane + strip_in_plane, strip_row, row_bytes_len)
                            for ch in range(min(3, samples_per_pixel))
                        ]
                        f_row = [0.0] * (out_w * 3)
                        for ox, sx in enumerate(sx_list):
                            p = sx * bytes_per_sample
                            di = ox * 3
                            if samples_per_pixel == 1:
                                g = _read_sample_float(planes[0], p)
                                f_row[di] = g
                                f_row[di + 1] = g
                                f_row[di + 2] = g
                            else:
                                f_row[di] = _read_sample_float(planes[0], p)
                                f_row[di + 1] = _read_sample_float(planes[1], p)
                                f_row[di + 2] = _read_sample_float(planes[2], p)
                        float_rows.append(f_row)

            if not float_rows:
                return None

            # Normalize and auto-stretch linear 16/32/64-bit astrophotography data before 8-bit PNG quantization
            scale_mult = 1.0
            do_stretch = False
            black_pt = 0.0
            span_pt = 1.0

            if bps > 8 or sample_format == 3:
                step_r = max(1, len(float_rows) // 48)
                step_c = max(1, out_w // 48) * 3
                sampled: list[float] = []
                for f_r in float_rows[::step_r]:
                    for idx_c in range(0, len(f_r), step_c):
                        sampled.append(f_r[idx_c])
                sampled.sort()
                if sampled:
                    v_max = sampled[-1]
                    if sample_format == 3 and v_max > 1.5:
                        if v_max <= 255.5:
                            scale_mult = 1.0 / 255.0
                        elif v_max <= 65535.5:
                            scale_mult = 1.0 / 65535.0
                        else:
                            scale_mult = 1.0 / v_max
                    n_s = len(sampled)
                    p01 = sampled[int(n_s * 0.01)] * scale_mult
                    p99 = sampled[min(n_s - 1, int(n_s * 0.99))] * scale_mult
                    p998 = sampled[min(n_s - 1, int(n_s * 0.998))] * scale_mult
                    if (0.0 < p99 < 0.22 and p998 > p01) or (p998 > p01 and (p998 - p01) < 0.12 and p998 < 0.35):
                        do_stretch = True
                        black_pt = max(0.0, p01)
                        span_pt = max(1e-7, p998 - black_pt)

            rows_out: list[bytes] = []
            invert_gray = photometric == 0 and samples_per_pixel == 1
            for f_r in float_rows:
                out_row = bytearray(len(f_r))
                for i_v, raw_v in enumerate(f_r):
                    v = raw_v * scale_mult
                    if do_stretch:
                        v = ((max(0.0, min(1.0, (v - black_pt) / span_pt))) ** 0.42)
                    else:
                        v = max(0.0, min(1.0, v))
                    u8 = int(round(v * 255.0))
                    if invert_gray:
                        u8 = 255 - u8
                    out_row[i_v] = max(0, min(255, u8))
                rows_out.append(bytes(out_row))

            return _encode_png_bytes(out_w, len(rows_out), rows_out, has_alpha=False)
    except Exception:
        return None


def _decode_tiff_via_windows_dotnet(file_path: str, max_dim: int) -> Optional[bytes]:
    """Use built-in Windows .NET WindowsBase + PresentationCore WIC codecs & System.Drawing fallback with -STA."""
    if os.name != "nt":
        return None
    fd, tmp_png = tempfile.mkstemp(prefix="astrohomesuite_tif_", suffix=".png")
    os.close(fd)
    try:
        ps_script = (
            "$src = $env:AV_TIF_SRC; $dst = $env:AV_TIF_DST; $maxd = [int]$env:AV_TIF_MAX; "
            "$done = $false; "
            "try { "
            "  Add-Type -AssemblyName WindowsBase, PresentationCore; "
            "  $stream = [System.IO.File]::OpenRead($src); "
            "  try { "
            "    $dec = [System.Windows.Media.Imaging.BitmapDecoder]::Create($stream, [System.Windows.Media.Imaging.BitmapCreateOptions]::PreservePixelFormat, [System.Windows.Media.Imaging.BitmapCacheOption]::OnLoad); "
            "    $frame = $dec.Frames[0]; "
            "    $bmp = $frame; "
            "    $w = $frame.PixelWidth; $h = $frame.PixelHeight; "
            "    if ($maxd -gt 0 -and ($w -gt $maxd -or $h -gt $maxd)) { "
            "      $s = [Math]::Min($maxd / [double]$w, $maxd / [double]$h); "
            "      $bmp = New-Object System.Windows.Media.Imaging.TransformedBitmap($frame, (New-Object System.Windows.Media.ScaleTransform($s, $s))); "
            "    }; "
            "    try { "
            "      $conv = New-Object System.Windows.Media.Imaging.FormatConvertedBitmap($bmp, [System.Windows.Media.PixelFormats]::Bgra32, $null, 0); "
            "      $bmp = $conv; "
            "    } catch {}; "
            "    $enc = New-Object System.Windows.Media.Imaging.PngBitmapEncoder; "
            "    $enc.Frames.Add([System.Windows.Media.Imaging.BitmapFrame]::Create($bmp)); "
            "    $out = [System.IO.File]::Create($dst); "
            "    try { $enc.Save($out); $done = $true } finally { $out.Dispose() } "
            "  } finally { $stream.Dispose() } "
            "} catch {}; "
            "if (-not $done) { "
            "  try { "
            "    Add-Type -AssemblyName System.Drawing; "
            "    $img = [System.Drawing.Image]::FromFile($src); "
            "    try { "
            "      $w = $img.Width; $h = $img.Height; "
            "      if ($maxd -gt 0 -and ($w -gt $maxd -or $h -gt $maxd)) { "
            "        $s = [Math]::Min($maxd / [double]$w, $maxd / [double]$h); "
            "        $nw = [Math]::Max(1, [int]($w * $s)); $nh = [Math]::Max(1, [int]($h * $s)); "
            "        $thumb = New-Object System.Drawing.Bitmap($img, $nw, $nh); "
            "        try { $thumb.Save($dst, [System.Drawing.Imaging.ImageFormat]::Png) } finally { $thumb.Dispose() } "
            "      } else { "
            "        $img.Save($dst, [System.Drawing.Imaging.ImageFormat]::Png); "
            "      } "
            "    } finally { $img.Dispose() } "
            "  } catch {} "
            "}"
        )
        env = os.environ.copy()
        disp_src = to_display_path(file_path)
        env["AV_TIF_SRC"] = disp_src if os.path.isfile(disp_src) else normalize_win_path(file_path)
        env["AV_TIF_DST"] = tmp_png
        env["AV_TIF_MAX"] = str(max_dim if max_dim > 0 else 4096)
        proc = subprocess.run(
            ["powershell", "-NoLogo", "-NoProfile", "-STA", "-Command", ps_script],
            capture_output=True,
            text=True,
            env=env,
            timeout=25,
            creationflags=CREATE_NO_WINDOW,
        )
        if proc.returncode == 0 and os.path.isfile(tmp_png) and os.path.getsize(tmp_png) > 0:
            with open(tmp_png, "rb") as out_fh:
                return out_fh.read()
    except Exception:
        pass
    finally:
        try:
            if os.path.exists(tmp_png):
                os.unlink(tmp_png)
        except OSError:
            pass
    return None


def decode_tiff_to_png_bytes(file_path: str, full_mode: bool = False) -> Optional[bytes]:
    try:
        st = os.stat(file_path)
        cache_key = (file_path, int(getattr(st, "st_mtime_ns", int(st.st_mtime))), bool(full_mode))
    except OSError:
        return None

    with TIFF_CACHE_LOCK:
        cached = TIFF_PREVIEW_CACHE.get(cache_key)
        if cached is not None:
            return cached

    max_dim = 4096 if full_mode else 720
    png_bytes: Optional[bytes] = _decode_uncompressed_tiff_to_png(file_path, max_dim)

    if png_bytes is None:
        png_bytes = _decode_tiff_via_windows_dotnet(file_path, max_dim)

    if png_bytes is None:
        try:
            from PIL import Image  # type: ignore

            with Image.open(file_path) as im:
                im.thumbnail((max_dim, max_dim))
                if im.mode not in ("RGB", "RGBA"):
                    if im.mode.startswith("I") or im.mode == "F":
                        extrema = im.getextrema()
                        if isinstance(extrema, tuple) and len(extrema) == 2:
                            lo, hi = float(extrema[0]), float(extrema[1])
                            span = max(1e-7, hi - lo)
                            im = im.point(lambda x: max(0, min(255, int(round(((x - lo) / span) * 255.0)))), "L")
                    im = im.convert("RGB")
                buf = io.BytesIO()
                im.save(buf, format="PNG")
                png_bytes = buf.getvalue()
        except Exception:
            png_bytes = None

    if png_bytes is not None:
        with TIFF_CACHE_LOCK:
            if len(TIFF_PREVIEW_CACHE) >= 32:
                oldest_key = next(iter(TIFF_PREVIEW_CACHE))
                TIFF_PREVIEW_CACHE.pop(oldest_key, None)
            TIFF_PREVIEW_CACHE[cache_key] = png_bytes

    return png_bytes


def _win_maximize_app_window_async(pre_snap: dict[int, int]) -> None:
    if os.name != "nt":
        return
    try:
        from ctypes import wintypes

        u32 = ctypes.windll.user32
        u32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        u32.ShowWindow.restype = wintypes.BOOL
        u32.IsWindow.argtypes = [wintypes.HWND]
        u32.IsWindow.restype = wintypes.BOOL

        browser_exes = {"chrome.exe", "msedge.exe", "brave.exe", "chromium.exe"}
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            cur_snap, _ = _win_allow_and_snapshot_foreground()
            target_hwnd = 0
            for hwnd in cur_snap:
                if hwnd in pre_snap:
                    continue
                _, title, _, exe_base, w, h = _win_get_hwnd_meta(hwnd)
                title_low = title.lower()
                if exe_base in browser_exes and w >= 200 and h >= 150:
                    if "image zoom" in title_low:
                        continue
                    target_hwnd = hwnd
                    break
            if not target_hwnd:
                for hwnd in cur_snap:
                    _, title, _, exe_base, w, h = _win_get_hwnd_meta(hwnd)
                    title_low = title.lower()
                    if exe_base in browser_exes and "astrohome suite" in title_low and "image zoom" not in title_low and w >= 200 and h >= 150:
                        target_hwnd = hwnd
                        break
            if target_hwnd and u32.IsWindow(wintypes.HWND(target_hwnd)):
                u32.ShowWindow(wintypes.HWND(target_hwnd), 3)  # SW_MAXIMIZE
                return
            time.sleep(0.15)
    except Exception:
        pass


def launch_browser_app_window(target_url: str, width: int = 1380, height: int = 900, maximize: bool = False) -> bool:
    browser_exe = find_app_browser()
    if browser_exe:
        pre_snap: dict[int, int] = {}
        if maximize and os.name == "nt":
            try:
                pre_snap, _ = _win_allow_and_snapshot_foreground()
            except Exception:
                pre_snap = {}
        is_chrome = "chrome" in os.path.basename(browser_exe).lower()
        profile_name = ".ui-profile-chrome" if is_chrome else ".ui-profile"
        profile_dir = os.path.join(os.path.dirname(APP_DIR), profile_name)
        os.makedirs(profile_dir, exist_ok=True)
        cmd = [
            browser_exe,
            f"--app={target_url}",
            f"--user-data-dir={profile_dir}",
            "--new-window",
            "--start-maximized" if maximize else f"--window-size={width},{height}",
            "--no-first-run",
            "--disable-features=TranslateUI",
        ]
        if os.name == "nt":
            subprocess.Popen(cmd, creationflags=CREATE_NO_WINDOW)
            if maximize:
                threading.Thread(target=_win_maximize_app_window_async, args=(pre_snap,), daemon=True).start()
        else:
            subprocess.Popen(cmd)
        return True
    try:
        return bool(webbrowser.open(target_url, new=1))
    except Exception:
        return False


def render_zoom_window_html(obj: dict[str, Any], cfg: dict[str, Any], override_path: str = "") -> str:
    payload_json = json.dumps(
        {
            "obj": obj,
            "overridePath": override_path,
            "dsoRoot": cfg.get("dso_library_root", ""),
            "token": SESSION_TOKEN,
        }
    ).replace("</", "<\/")
    html_tpl = r"""<!doctype html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>AstroHome Suite (AHS) Image Zoom</title>
  <link rel="icon" type="image/x-icon" href="/astrohomesuite.ico" />
  <style>
    :root { --bg:#05070c; --bar:#0b101b; --border:#1e293b; --text:#f1f5f9; --muted:#94a3b8; --amber:#f59e0b; --cyan:#22d3ee; }
    * { box-sizing:border-box; margin:0; padding:0; }
    body { height:100vh; width:100vw; overflow:hidden; background:var(--bg); color:var(--text); font-family:"Segoe UI",system-ui,sans-serif; }
    .mono { font-family:Consolas,"Cascadia Mono",monospace; }
    .truncate { white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }

    .zoom-overlay { position: fixed; inset: 0; z-index: 95; background: rgba(5,7,11,0.96); display: flex; flex-direction: column; }
    .zoom-topbar { padding: 10px 18px; border-bottom: 1px solid #1e293b; background: #0b101b; display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px; }
    .zoom-subbar { padding: 7px 18px; border-bottom: 1px solid rgba(30,41,59,0.9); background: #070a12; display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px; font-size: 11px; }
    .zoom-group { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
    .zoom-btn { background: #07090e; border: 1px solid #334155; color: #e2e8f0; border-radius: 5px; padding: 4px 8px; font-size: 11px; font-family: Consolas, "Cascadia Mono", monospace; cursor: pointer; display: inline-flex; align-items: center; gap: 4px; }
    .zoom-btn:hover { border-color: #64748b; color: #ffffff; }
    .zoom-fit-btn { background: #fbbf24; color: #020617; border: 2px solid #fef3c7; border-radius: 7px; padding: 5px 13px; font-size: 12px; font-weight: 800; letter-spacing: 0.03em; cursor: pointer; display: inline-flex; align-items: center; gap: 5px; box-shadow: 0 0 14px rgba(251,191,36,0.5); transition: background 0.15s ease, border-color 0.15s ease; }
    .zoom-fit-btn:hover { background: #fcd34d; border-color: #ffffff; }
    .zoom-close-btn { background: #e11d48; color: #ffffff; border: 2px solid #fecdd3; border-radius: 7px; padding: 5px 13px; font-size: 12px; font-weight: 700; cursor: pointer; display: inline-flex; align-items: center; gap: 6px; box-shadow: 0 0 14px rgba(244,63,94,0.48); transition: background 0.15s ease, border-color 0.15s ease; }
    .zoom-close-btn:hover { background: #f43f5e; border-color: #ffffff; }
    .zoom-btn.active-cyan { border-color: rgba(34,211,238,0.65); background: rgba(34,211,238,0.16); color: #67e8f9; }
    .zoom-btn.active-amber { border-color: rgba(245,158,11,0.70); background: rgba(245,158,11,0.18); color: #fcd34d; }
    .zoom-btn.active-rose { border-color: rgba(244,63,94,0.70); background: rgba(244,63,94,0.18); color: #fda4af; }
    .zoom-btn.active-fuchsia { border-color: rgba(217,70,239,0.70); background: rgba(217,70,239,0.18); color: #f0abfc; }
    .zoom-seg { display: inline-flex; border: 1px solid #334155; border-radius: 5px; overflow: hidden; background: #0b101b; }
    .zoom-seg button { background: transparent; border: none; color: #94a3b8; padding: 4px 8px; font-size: 11px; font-family: Consolas, "Cascadia Mono", monospace; cursor: pointer; text-transform: uppercase; }
    .zoom-seg button:hover { color: #f1f5f9; }
    .zoom-seg button.active { background: rgba(34,211,238,0.22); color: #67e8f9; font-weight: 700; }
    .zoom-seg button.active-r { background: rgba(244,63,94,0.25); color: #fda4af; font-weight: 700; }
    .zoom-seg button.active-g { background: rgba(34,197,94,0.25); color: #86efac; font-weight: 700; }
    .zoom-seg button.active-b { background: rgba(56,189,248,0.25); color: #7dd3fc; font-weight: 700; }
    .zoom-slider-group { display: inline-flex; align-items: center; gap: 6px; white-space: nowrap; font-family: Consolas, "Cascadia Mono", monospace; }
    .zoom-slider-label { font-size: 11px; color: #94a3b8; }
    .zoom-slider { width: 72px; height: 4px; cursor: pointer; accent-color: #22d3ee; background: transparent; padding: 0; border: none; }
    .zoom-slider-amber { accent-color: #f59e0b; }
    .zoom-slider-green { accent-color: #34d399; }
    .zoom-slider-val { font-family: Consolas, "Cascadia Mono", monospace; font-variant-numeric: tabular-nums; font-size: 11px; color: #e2e8f0; min-width: 34px; text-align: right; }
    .zoom-stage { flex: 1; position: relative; overflow: hidden; display: flex; align-items: center; justify-content: center; user-select: none; background: #05070c; }
    .zoom-media { max-width: 92vw; max-height: 74vh; object-fit: contain; transform-origin: center center; transition: transform 0.08s ease-out, opacity 0.15s ease-out; }
    .zoom-hud { position: absolute; right: 12px; bottom: 12px; z-index: 20; pointer-events: none; width: 256px; border-radius: 6px; border: 1px solid rgba(51,65,85,0.9); background: rgba(11,16,27,0.9); padding: 9px 10px; box-shadow: 0 10px 28px rgba(0,0,0,0.55); }
    .zoom-hud-head { display: flex; justify-content: space-between; font-family: Consolas, "Cascadia Mono", monospace; font-size: 10px; color: #94a3b8; margin-bottom: 4px; }
    .zoom-hud-hist { width: 100%; height: 62px; display: block; background: #05070c; border: 1px solid #1e293b; border-radius: 4px; }
    .zoom-hud-px { margin-top: 6px; padding-top: 6px; border-top: 1px solid #1e293b; display: flex; justify-content: space-between; font-family: Consolas, "Cascadia Mono", monospace; font-variant-numeric: tabular-nums; font-size: 10px; color: #cbd5e1; }
    @keyframes zoom-spin { to { transform: rotate(360deg); } }
    .zoom-loader { position: fixed; inset: 0; z-index: 97; pointer-events: none; display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 16px; background: rgba(5,7,12,0.55); }
    .zoom-loader.hidden { display: none; }
    .zoom-spinner { width: 84px; height: 84px; border-radius: 50%; border: 6px solid rgba(34,211,238,0.20); border-top-color: #22d3ee; border-right-color: rgba(34,211,238,0.65); box-shadow: 0 0 28px rgba(34,211,238,0.28); animation: zoom-spin 0.85s linear infinite; }
    .zoom-loader-text { font-family: Consolas, "Cascadia Mono", monospace; font-size: 13px; color: #e2e8f0; letter-spacing: 0.02em; }
    .zoom-footer { padding: 7px 18px; border-top: 1px solid #1e293b; background: #0b101b; display: flex; flex-wrap: wrap; justify-content: space-between; gap: 8px; font-size: 11px; color: #94a3b8; font-family: Consolas, "Cascadia Mono", monospace; }
  
  </style>
</head>
<body>
  <div id="zoom-root"></div>
  <script>
    const DATA = __PAYLOAD_JSON__;

    window.mountAstroZoomViewer = function(mountRoot, opts) {
      const obj = (opts && opts.obj) || {};
      const dsoRoot = (opts && opts.dsoRoot) || "";
      const fullSrc = (opts && opts.fullSrc) || "";
      const fallbackUrl = (opts && opts.fallbackUrl) || "";
      const imgRel = (opts && opts.imgRel) || "";
      const title = (opts && opts.title) || "Target";
      const subtitle = (opts && opts.subtitle) || "";
      const footerMeta = (opts && opts.footerMeta) || "";
      const loadingText = (opts && opts.loadingText) || "Loading high-quality zoom JPEG...";
      const onClose = (opts && opts.onClose) || function() { window.close(); };

      const makeEl = (tag, attrs, children) => {
        const node = document.createElement(tag);
        if (attrs) {
          for (const [k, v] of Object.entries(attrs)) {
            if (v === undefined || v === null) continue;
            if (k === "className") node.className = v;
            else if (k === "textContent") node.textContent = v;
            else if (k === "style") node.setAttribute("style", v);
            else if (k.startsWith("on") && typeof v === "function") node[k.toLowerCase()] = v;
            else node.setAttribute(k, String(v));
          }
        }
        if (children) {
          for (const ch of children) {
            if (ch === null || ch === undefined || ch === false) continue;
            node.appendChild(typeof ch === "string" ? document.createTextNode(ch) : ch);
          }
        }
        return node;
      };

      const makeZoomSvg = (paths, size, stroke) => {
        const ns = "http://www.w3.org/2000/svg";
        const s = document.createElementNS(ns, "svg");
        s.setAttribute("width", String(size || 14));
        s.setAttribute("height", String(size || 14));
        s.setAttribute("viewBox", "0 0 24 24");
        s.setAttribute("fill", "none");
        s.setAttribute("stroke", stroke || "currentColor");
        s.setAttribute("stroke-width", "2.5");
        s.setAttribute("stroke-linecap", "round");
        s.setAttribute("stroke-linejoin", "round");
        paths.forEach(d => {
          const p = document.createElementNS(ns, "path");
          p.setAttribute("d", d);
          s.appendChild(p);
        });
        return s;
      };

      const st = {
        zoom: 1,
        panX: 0,
        panY: 0,
        autoStretch: false,
        gamma: 1,
        blackPoint: 0,
        whitePoint: 100,
        contrast: 100,
        saturation: 100,
        invert: false,
        channel: "rgb",
        clippingWarning: false,
        showHud: true,
        rotateDeg: 0,
        flipH: false,
        flipV: false,
        showCrosshair: false,
        showGrid: false,
        natW: 0,
        natH: 0,
        corsFallback: false,
        dragging: false,
        dragStart: null,
      };

      let sourceData = null;
      let processedData = null;
      let autoParams = null;

      const dimsEl = makeEl("span", { className: "mono", style: "font-size:12px;color:#94a3b8;" });
      const pctEl = makeEl("span", { className: "mono", style: "padding:3px 9px;background:#07090e;border:1px solid #1e293b;border-radius:4px;min-width:54px;text-align:center;font-size:11px;color:#f1f5f9;", textContent: "100%" });

      const canvasEl = makeEl("canvas", { className: "zoom-media", style: "opacity:0;" });
      const fallbackImgEl = makeEl("img", { className: "zoom-media", alt: title + " view", draggable: "false", style: "display:none;opacity:0;" });
      const svgNS = "http://www.w3.org/2000/svg";
      const overlaySvg = document.createElementNS(svgNS, "svg");
      overlaySvg.setAttribute("style", "position:absolute;inset:0;width:100%;height:100%;pointer-events:none;z-index:10;");

      const hudHistCanvas = makeEl("canvas", { width: "236", height: "62", className: "zoom-hud-hist" });
      const hudModeLabel = makeEl("span", { textContent: "LINEAR" });
      const hudTitleLabel = makeEl("span", { textContent: "HISTOGRAM (RGB)" });
      const hudCoordEl = makeEl("span", { textContent: "Hover image" });
      const hudRgbEl = makeEl("span", { style: "color:#64748b;", textContent: "R:— G:— B:—" });
      const hudCard = makeEl("div", { className: "zoom-hud", style: "display:none;" }, [
        makeEl("div", { className: "zoom-hud-head" }, [hudTitleLabel, hudModeLabel]),
        hudHistCanvas,
        makeEl("div", { className: "zoom-hud-px" }, [hudCoordEl, hudRgbEl]),
      ]);

      const zoomLoader = makeEl("div", { className: "zoom-loader hidden" }, [
        makeEl("div", { className: "zoom-spinner" }),
        makeEl("div", { className: "zoom-loader-text", textContent: loadingText }),
      ]);
      const stage = makeEl("div", { className: "zoom-stage", style: "cursor:zoom-in;" }, [
        canvasEl,
        fallbackImgEl,
        overlaySvg,
        hudCard,
      ]);

      const getNativeZoom = () => {
        const media = st.corsFallback ? fallbackImgEl : canvasEl;
        if (!media || !st.natW || media.clientWidth <= 0) return 1;
        return Math.min(16, Math.max(0.25, Number((st.natW / media.clientWidth).toFixed(3))));
      };
      const clampZoom = v => {
        const maxZ = Math.max(12, getNativeZoom() * 4);
        return Math.min(maxZ, Math.max(0.25, Number(v.toFixed(3))));
      };

      const renderOverlaySvg = () => {
        while (overlaySvg.firstChild) overlaySvg.removeChild(overlaySvg.firstChild);
        if (!st.showGrid && !st.showCrosshair) return;
        const line = (x1, y1, x2, y2, stroke, width, dash, op) => {
          const l = document.createElementNS(svgNS, "line");
          l.setAttribute("x1", x1); l.setAttribute("y1", y1);
          l.setAttribute("x2", x2); l.setAttribute("y2", y2);
          l.setAttribute("stroke", stroke); l.setAttribute("stroke-width", String(width));
          if (dash) l.setAttribute("stroke-dasharray", dash);
          if (op !== undefined) l.setAttribute("opacity", String(op));
          overlaySvg.appendChild(l);
        };
        if (st.showGrid) {
          ["33.333%", "66.666%"].forEach(p => {
            line(p, "0", p, "100%", "rgba(34,211,238,0.28)", 1, "4 4");
            line("0", p, "100%", p, "rgba(34,211,238,0.28)", 1, "4 4");
          });
        }
        if (st.showCrosshair) {
          line("50%", "0", "50%", "100%", "rgba(245,158,11,0.75)", 1.2, "6 6", 0.45);
          line("0", "50%", "100%", "50%", "rgba(245,158,11,0.75)", 1.2, "6 6", 0.45);
          const c1 = document.createElementNS(svgNS, "circle");
          c1.setAttribute("cx", "50%"); c1.setAttribute("cy", "50%"); c1.setAttribute("r", "18");
          c1.setAttribute("fill", "none"); c1.setAttribute("stroke", "rgba(245,158,11,0.8)"); c1.setAttribute("stroke-width", "1.2");
          const c2 = document.createElementNS(svgNS, "circle");
          c2.setAttribute("cx", "50%"); c2.setAttribute("cy", "50%"); c2.setAttribute("r", "3");
          c2.setAttribute("fill", "rgba(245,158,11,0.95)");
          overlaySvg.appendChild(c1);
          overlaySvg.appendChild(c2);
        }
      };

      const computeAutoParams = src => {
        const d = src.data;
        const hist = new Uint32Array(256);
        const total = src.width * src.height;
        const stride = total > 800000 ? Math.max(1, Math.floor(total / 400000)) : 1;
        let sampled = 0;
        for (let p = 0; p < total; p += stride) {
          const i = p * 4;
          const l = Math.min(255, Math.max(0, Math.round(0.2126 * d[i] + 0.7152 * d[i + 1] + 0.0722 * d[i + 2])));
          hist[l] += 1;
          sampled += 1;
        }
        if (!sampled) return { black: 0, white: 1, midtone: 0.5 };
        const pct = q => {
          const t = sampled * q;
          let acc = 0;
          for (let i = 0; i < 256; i++) {
            acc += hist[i];
            if (acc >= t) return i / 255;
          }
          return 1;
        };
        const pLow = pct(0.004), pMed = pct(0.5), pHigh = pct(0.998);
        const black = Math.min(0.45, Math.max(0, pLow * 0.92));
        const white = Math.max(black + 0.08, Math.min(1, pHigh < 0.99 ? Math.min(1, pHigh * 1.03) : 1));
        const normMed = Math.min(0.92, Math.max(0.002, (pMed - black) / (white - black)));
        const targetBg = normMed < 0.22 ? 0.22 : Math.min(0.42, normMed + 0.08);
        let m = (normMed * (targetBg - 1)) / ((2 * targetBg - 1) * normMed - targetBg);
        if (!isFinite(m) || m <= 0.005 || m >= 0.995) m = 0.28;
        return { black, white, midtone: m };
      };

      const applyMtf = (m, x) => {
        if (x <= 0) return 0;
        if (x >= 1) return 1;
        if (Math.abs(m - 0.5) < 1e-5) return x;
        const den = (2 * m - 1) * x - m;
        if (Math.abs(den) < 1e-6) return x;
        return Math.min(1, Math.max(0, ((m - 1) * x) / den));
      };

      let rafPending = false;
      const scheduleProcess = () => {
        if (rafPending) return;
        rafPending = true;
        requestAnimationFrame(() => {
          rafPending = false;
          runPixelProcess();
        });
      };

      const drawHistogram = (rH, gH, bH, lH, maxC) => {
        const ctx = hudHistCanvas.getContext("2d");
        if (!ctx) return;
        const w = hudHistCanvas.width, h = hudHistCanvas.height;
        ctx.clearRect(0, 0, w, h);
        ctx.strokeStyle = "rgba(148,163,184,0.14)";
        ctx.lineWidth = 1;
        for (let x = 1; x < 4; x++) {
          const gx = Math.round((w * x) / 4) + 0.5;
          ctx.beginPath(); ctx.moveTo(gx, 0); ctx.lineTo(gx, h); ctx.stroke();
        }
        const curve = (arr, stroke, fill) => {
          ctx.beginPath();
          ctx.moveTo(0, h);
          for (let i = 0; i < 64; i++) {
            const px = (i / 63) * w;
            const py = h - Math.min(1, Math.sqrt(arr[i] / Math.max(1, maxC))) * (h - 4);
            ctx.lineTo(px, py);
          }
          ctx.lineTo(w, h);
          ctx.closePath();
          ctx.fillStyle = fill; ctx.fill();
          ctx.strokeStyle = stroke; ctx.lineWidth = 1.25; ctx.stroke();
        };
        if (st.channel === "rgb") {
          curve(rH, "rgba(248,113,113,0.85)", "rgba(248,113,113,0.12)");
          curve(gH, "rgba(74,222,128,0.85)", "rgba(74,222,128,0.12)");
          curve(bH, "rgba(96,165,250,0.85)", "rgba(96,165,250,0.12)");
          curve(lH, "rgba(226,232,240,0.75)", "rgba(226,232,240,0.08)");
        } else if (st.channel === "r") curve(rH, "rgba(248,113,113,0.95)", "rgba(248,113,113,0.22)");
        else if (st.channel === "g") curve(gH, "rgba(74,222,128,0.95)", "rgba(74,222,128,0.22)");
        else if (st.channel === "b") curve(bH, "rgba(96,165,250,0.95)", "rgba(96,165,250,0.22)");
        else curve(lH, "rgba(226,232,240,0.95)", "rgba(226,232,240,0.22)");
      };

      const runPixelProcess = () => {
        if (st.corsFallback) {
          fallbackImgEl.style.filter = "brightness(" + Math.round(100 + (st.gamma - 1) * 55) + "%) contrast(" + st.contrast + "%) saturate(" + (st.channel === "l" ? 0 : st.saturation) + "%)" + (st.invert ? " invert(1)" : "");
          return;
        }
        if (!sourceData) return;
        if (canvasEl.width !== sourceData.width || canvasEl.height !== sourceData.height) {
          canvasEl.width = sourceData.width;
          canvasEl.height = sourceData.height;
        }
        const ctx = canvasEl.getContext("2d");
        if (!ctx) return;
        if (!processedData || processedData.width !== sourceData.width || processedData.height !== sourceData.height) {
          processedData = ctx.createImageData(sourceData.width, sourceData.height);
        }

        const lut = new Uint8Array(256);
        const uBlack = Math.min(0.85, Math.max(0, st.blackPoint / 100));
        const uWhite = Math.max(uBlack + 0.05, Math.min(1, st.whitePoint / 100));
        const invG = 1 / Math.max(0.2, st.gamma);
        const cFac = Math.max(0.1, st.contrast / 100);
        for (let i = 0; i < 256; i++) {
          let v = i / 255;
          if (st.autoStretch && autoParams) {
            const spA = Math.max(0.02, autoParams.white - autoParams.black);
            v = Math.min(1, Math.max(0, (v - autoParams.black) / spA));
            v = applyMtf(autoParams.midtone, v);
          }
          v = Math.min(1, Math.max(0, (v - uBlack) / Math.max(0.05, uWhite - uBlack)));
          if (Math.abs(invG - 1) > 1e-4) v = Math.pow(v, invG);
          if (Math.abs(cFac - 1) > 1e-4) v = Math.min(1, Math.max(0, (v - 0.5) * cFac + 0.5));
          if (st.invert) v = 1 - v;
          lut[i] = Math.min(255, Math.max(0, Math.round(v * 255)));
        }

        const src = sourceData.data, dst = processedData.data, len = src.length;
        const sat = Math.max(0, st.saturation / 100), applySat = Math.abs(sat - 1) > 1e-3;
        const ch = st.channel, cw = st.clippingWarning;
        const rH = new Uint32Array(64), gH = new Uint32Array(64), bH = new Uint32Array(64), lH = new Uint32Array(64);

        for (let i = 0; i < len; i += 4) {
          let r = lut[src[i]], g = lut[src[i + 1]], b = lut[src[i + 2]];
          if (applySat && ch === "rgb") {
            const lm = 0.2126 * r + 0.7152 * g + 0.0722 * b;
            r = Math.min(255, Math.max(0, Math.round(lm + (r - lm) * sat)));
            g = Math.min(255, Math.max(0, Math.round(lm + (g - lm) * sat)));
            b = Math.min(255, Math.max(0, Math.round(lm + (b - lm) * sat)));
          }
          if (ch === "r") { g = r; b = r; }
          else if (ch === "g") { r = g; b = g; }
          else if (ch === "b") { r = b; g = b; }
          else if (ch === "l") {
            const lm = Math.min(255, Math.max(0, Math.round(0.2126 * r + 0.7152 * g + 0.0722 * b)));
            r = lm; g = lm; b = lm;
          }
          const lBin = Math.min(63, Math.round(0.2126 * r + 0.7152 * g + 0.0722 * b) >> 2);
          rH[r >> 2] += 1; gH[g >> 2] += 1; bH[b >> 2] += 1; lH[lBin] += 1;
          if (cw) {
            if (r >= 254 || g >= 254 || b >= 254) { r = 239; g = 68; b = 68; }
            else if (r <= 1 && g <= 1 && b <= 1) { r = 59; g = 130; b = 246; }
          }
          dst[i] = r; dst[i + 1] = g; dst[i + 2] = b; dst[i + 3] = src[i + 3];
        }
        ctx.putImageData(processedData, 0, 0);

        let maxC = 1;
        for (let i = 1; i < 63; i++) {
          if (rH[i] > maxC) maxC = rH[i];
          if (gH[i] > maxC) maxC = gH[i];
          if (bH[i] > maxC) maxC = bH[i];
          if (lH[i] > maxC) maxC = lH[i];
        }
        hudTitleLabel.textContent = "HISTOGRAM (" + st.channel.toUpperCase() + ")";
        hudModeLabel.textContent = st.autoStretch ? "STF ON" : "LINEAR";
        if (st.showHud) drawHistogram(rH, gH, bH, lH, maxC);
      };

      const applyTransform = () => {
        const natZ = getNativeZoom();
        const isOneToOne = Math.abs(st.zoom - natZ) < 0.04 && st.zoom !== 1;
        pctEl.textContent = isOneToOne ? "1:1" : (Math.round(st.zoom * 100) + "%");
        const tf = "translate(" + st.panX + "px, " + st.panY + "px) scale(" + st.zoom + ") rotate(" + st.rotateDeg + "deg) scaleX(" + (st.flipH ? -1 : 1) + ") scaleY(" + (st.flipV ? -1 : 1) + ")";
        canvasEl.style.transform = tf;
        fallbackImgEl.style.transform = tf;
        stage.style.cursor = st.dragging ? "grabbing" : (st.zoom > 1 ? "grab" : "zoom-in");
      };

      // Controls for Section 1, 2, 3
      const autoBtn = makeEl("button", { type: "button", className: "zoom-btn", textContent: "Auto STF" });
      const gammaVal = makeEl("span", { className: "zoom-slider-val", textContent: "1.00" });
      const gammaIn = makeEl("input", { type: "range", min: "0.25", max: "3", step: "0.05", value: "1", className: "zoom-slider zoom-slider-amber" });
      const blackVal = makeEl("span", { className: "zoom-slider-val", textContent: "0%" });
      const blackIn = makeEl("input", { type: "range", min: "0", max: "45", step: "1", value: "0", className: "zoom-slider" });
      const whiteVal = makeEl("span", { className: "zoom-slider-val", textContent: "100%" });
      const whiteIn = makeEl("input", { type: "range", min: "55", max: "100", step: "1", value: "100", className: "zoom-slider" });
      const conVal = makeEl("span", { className: "zoom-slider-val", textContent: "100%" });
      const conIn = makeEl("input", { type: "range", min: "50", max: "300", step: "5", value: "100", className: "zoom-slider" });
      const satVal = makeEl("span", { className: "zoom-slider-val", textContent: "100%" });
      const satIn = makeEl("input", { type: "range", min: "0", max: "200", step: "5", value: "100", className: "zoom-slider zoom-slider-green" });
      const invBtn = makeEl("button", { type: "button", className: "zoom-btn", textContent: "Invert" });
      const resetToneBtn = makeEl("button", { type: "button", className: "zoom-btn", textContent: "Reset Tone" });

      const chBtns = {};
      const chSeg = makeEl("div", { className: "zoom-seg" }, ["rgb", "r", "g", "b", "l"].map(ch => {
        const b = makeEl("button", { type: "button", textContent: ch });
        b.onclick = () => { st.channel = ch; syncUi(); scheduleProcess(); };
        chBtns[ch] = b;
        return b;
      }));
      const clipBtn = makeEl("button", { type: "button", className: "zoom-btn", textContent: "Clip Warn" });
      const hudBtn = makeEl("button", { type: "button", className: "zoom-btn active-cyan", textContent: "Histogram / Pixel" });

      const fitBtn = makeEl("button", { type: "button", className: "zoom-fit-btn", title: "Fit entire image inside viewport" }, [
        makeZoomSvg(["M15 3h6v6", "M9 21H3v-6", "M21 3l-7 7", "M3 21l7-7"], 14, "#020617"),
        makeEl("span", { textContent: "FIT" })
      ]);
      const oneToOneBtn = makeEl("button", { type: "button", className: "zoom-btn", textContent: "1:1" });
      const flipHBtn = makeEl("button", { type: "button", className: "zoom-btn", textContent: "Flip H" });
      const flipVBtn = makeEl("button", { type: "button", className: "zoom-btn", textContent: "Flip V" });
      const crossBtn = makeEl("button", { type: "button", className: "zoom-btn", textContent: "Crosshair" });
      const gridBtn = makeEl("button", { type: "button", className: "zoom-btn", textContent: "Grid 3×3" });

      const syncUi = () => {
        autoBtn.className = "zoom-btn" + (st.autoStretch ? " active-amber" : "");
        invBtn.className = "zoom-btn" + (st.invert ? " active-fuchsia" : "");
        clipBtn.className = "zoom-btn" + (st.clippingWarning ? " active-rose" : "");
        hudBtn.className = "zoom-btn" + (st.showHud ? " active-cyan" : "");
        hudCard.style.display = (st.showHud && sourceData && !st.corsFallback) ? "block" : "none";
        flipHBtn.className = "zoom-btn" + (st.flipH ? " active-cyan" : "");
        flipVBtn.className = "zoom-btn" + (st.flipV ? " active-cyan" : "");
        crossBtn.className = "zoom-btn" + (st.showCrosshair ? " active-amber" : "");
        gridBtn.className = "zoom-btn" + (st.showGrid ? " active-amber" : "");
        const natZ = getNativeZoom();
        fitBtn.className = "zoom-fit-btn";
        oneToOneBtn.className = "zoom-btn" + (Math.abs(st.zoom - natZ) < 0.04 && st.zoom !== 1 ? " active-cyan" : "");
        for (const [k, b] of Object.entries(chBtns)) {
          b.className = st.channel === k ? (k === "r" ? "active-r" : k === "g" ? "active-g" : k === "b" ? "active-b" : "active") : "";
        }
        gammaVal.textContent = st.gamma.toFixed(2);
        blackVal.textContent = st.blackPoint + "%";
        whiteVal.textContent = st.whitePoint + "%";
        conVal.textContent = st.contrast + "%";
        satVal.textContent = st.saturation + "%";
        const dirty = st.autoStretch || st.gamma !== 1 || st.blackPoint !== 0 || st.whitePoint !== 100 || st.contrast !== 100 || st.saturation !== 100 || st.invert || st.channel !== "rgb" || st.clippingWarning;
        resetToneBtn.className = "zoom-btn" + (dirty ? " active-amber" : "");
      };

      autoBtn.onclick = () => { st.autoStretch = !st.autoStretch; syncUi(); scheduleProcess(); };
      invBtn.onclick = () => { st.invert = !st.invert; syncUi(); scheduleProcess(); };
      clipBtn.onclick = () => { st.clippingWarning = !st.clippingWarning; syncUi(); scheduleProcess(); };
      hudBtn.onclick = () => { st.showHud = !st.showHud; syncUi(); scheduleProcess(); };
      gammaIn.oninput = e => { st.gamma = Number(e.target.value); syncUi(); scheduleProcess(); };
      blackIn.oninput = e => { st.blackPoint = Number(e.target.value); syncUi(); scheduleProcess(); };
      whiteIn.oninput = e => { st.whitePoint = Number(e.target.value); syncUi(); scheduleProcess(); };
      conIn.oninput = e => { st.contrast = Number(e.target.value); syncUi(); scheduleProcess(); };
      satIn.oninput = e => { st.saturation = Number(e.target.value); syncUi(); scheduleProcess(); };
      resetToneBtn.onclick = () => {
        st.autoStretch = false; st.gamma = 1; st.blackPoint = 0; st.whitePoint = 100;
        st.contrast = 100; st.saturation = 100; st.invert = false; st.channel = "rgb"; st.clippingWarning = false;
        gammaIn.value = "1"; blackIn.value = "0"; whiteIn.value = "100"; conIn.value = "100"; satIn.value = "100";
        syncUi(); scheduleProcess();
      };

      const resetView = () => {
        st.zoom = 1; st.panX = 0; st.panY = 0; st.rotateDeg = 0; st.flipH = false; st.flipV = false;
        syncUi(); applyTransform();
      };

      fitBtn.onclick = () => { st.zoom = 1; st.panX = 0; st.panY = 0; syncUi(); applyTransform(); };
      oneToOneBtn.onclick = () => { st.zoom = getNativeZoom(); st.panX = 0; st.panY = 0; syncUi(); applyTransform(); };
      flipHBtn.onclick = () => { st.flipH = !st.flipH; syncUi(); applyTransform(); };
      flipVBtn.onclick = () => { st.flipV = !st.flipV; syncUi(); applyTransform(); };
      crossBtn.onclick = () => { st.showCrosshair = !st.showCrosshair; syncUi(); renderOverlaySvg(); };
      gridBtn.onclick = () => { st.showGrid = !st.showGrid; syncUi(); renderOverlaySvg(); };

      const setLoading = loading => {
        if (loading) zoomLoader.classList.remove("hidden");
        else zoomLoader.classList.add("hidden");
      };

      const startSrc = fullSrc || fallbackUrl;
      if (!startSrc) {
        setLoading(false);
        stage.appendChild(makeEl("div", { style: "color:#94a3b8;font-size:13px;", textContent: "No master or original image available for this target." }));
      } else {
        setLoading(true);
        const loaderImg = new Image();
        loaderImg.onload = () => {
          const nw = loaderImg.naturalWidth || loaderImg.width;
          const nh = loaderImg.naturalHeight || loaderImg.height;
          st.natW = nw; st.natH = nh;
          if (nw > 0 && nh > 0) dimsEl.textContent = nw + "×" + nh + "px";
          const scale = Math.min(1, 2600 / Math.max(nw || 1, nh || 1));
          const ww = Math.max(1, Math.round((nw || 1) * scale));
          const wh = Math.max(1, Math.round((nh || 1) * scale));
          try {
            const off = document.createElement("canvas");
            off.width = ww; off.height = wh;
            const oCtx = off.getContext("2d", { willReadFrequently: true });
            oCtx.drawImage(loaderImg, 0, 0, ww, wh);
            sourceData = oCtx.getImageData(0, 0, ww, wh);
            autoParams = computeAutoParams(sourceData);
            canvasEl.width = ww; canvasEl.height = wh;
            canvasEl.style.opacity = "1";
            fallbackImgEl.style.display = "none";
            st.corsFallback = false;
            runPixelProcess();
          } catch (e) {
            st.corsFallback = true;
            canvasEl.style.display = "none";
            fallbackImgEl.src = loaderImg.src;
            fallbackImgEl.style.display = "block";
            fallbackImgEl.style.opacity = "1";
            runPixelProcess();
          }
          setLoading(false);
          syncUi();
          applyTransform();
        };
        loaderImg.onerror = () => {
          if (fallbackUrl && loaderImg.src !== fallbackUrl) {
            loaderImg.src = fallbackUrl;
          } else {
            setLoading(false);
            stage.replaceChildren(makeEl("div", { style: "color:#f59e0b;font-size:13px;padding:20px;text-align:center;", textContent: "Unable to load full-resolution image." }));
          }
        };
        loaderImg.src = startSrc;
      }

      stage.addEventListener("wheel", e => {
        e.preventDefault();
        st.zoom = clampZoom(st.zoom * (e.deltaY < 0 ? 1.18 : 1 / 1.18));
        if (st.zoom <= 1) { st.panX = 0; st.panY = 0; }
        syncUi(); applyTransform();
      }, { passive: false });

      stage.addEventListener("mousedown", e => {
        if (e.button !== 0) return;
        st.dragging = true;
        canvasEl.style.transition = "none";
        fallbackImgEl.style.transition = "none";
        st.dragStart = { x: e.clientX, y: e.clientY, px: st.panX, py: st.panY };
        applyTransform();
      });

      const onMouseMove = e => {
        if (st.dragging && st.dragStart) {
          st.panX = st.dragStart.px + (e.clientX - st.dragStart.x);
          st.panY = st.dragStart.py + (e.clientY - st.dragStart.y);
          applyTransform();
        }
        if (st.showHud && !st.corsFallback && processedData && st.natW && canvasEl.clientWidth > 0) {
          const rect = stage.getBoundingClientRect();
          const cx = rect.left + rect.width / 2 + st.panX;
          const cy = rect.top + rect.height / 2 + st.panY;
          const dx = (e.clientX - cx) / st.zoom;
          const dy = (e.clientY - cy) / st.zoom;
          const rot = ((st.rotateDeg % 360) + 360) % 360;
          let rx = dx, ry = dy;
          if (rot === 90) { rx = dy; ry = -dx; }
          else if (rot === 180) { rx = -dx; ry = -dy; }
          else if (rot === 270) { rx = -dy; ry = dx; }
          const fx = st.flipH ? -rx : rx;
          const fy = st.flipV ? -ry : ry;
          const u = fx / canvasEl.clientWidth + 0.5;
          const v = fy / canvasEl.clientHeight + 0.5;
          if (u >= 0 && u < 1 && v >= 0 && v < 1) {
            const bx = Math.min(processedData.width - 1, Math.max(0, Math.floor(u * processedData.width)));
            const by = Math.min(processedData.height - 1, Math.max(0, Math.floor(v * processedData.height)));
            const idx = (by * processedData.width + bx) * 4;
            const r = processedData.data[idx], g = processedData.data[idx + 1], b = processedData.data[idx + 2];
            const l = Math.round(0.2126 * r + 0.7152 * g + 0.0722 * b);
            hudCoordEl.textContent = "X:" + Math.floor(u * st.natW) + " Y:" + Math.floor(v * st.natH);
            hudRgbEl.textContent = "R:" + r + " G:" + g + " B:" + b + " L:" + l;
            hudRgbEl.style.color = "#e2e8f0";
          } else {
            hudCoordEl.textContent = "Hover image";
            hudRgbEl.textContent = "R:— G:— B:—";
            hudRgbEl.style.color = "#64748b";
          }
        }
      };
      const onMouseUp = () => {
        st.dragging = false; st.dragStart = null;
        canvasEl.style.transition = "transform 0.08s ease-out";
        fallbackImgEl.style.transition = "transform 0.08s ease-out";
        applyTransform();
      };
      const onKeyDown = e => {
        if (e.key === "Escape") onClose();
        else if (e.key === "+" || e.key === "=") { e.preventDefault(); st.zoom = clampZoom(st.zoom * 1.25); syncUi(); applyTransform(); }
        else if (e.key === "-" || e.key === "_") { e.preventDefault(); st.zoom = clampZoom(st.zoom / 1.25); if (st.zoom <= 1) { st.panX = 0; st.panY = 0; } syncUi(); applyTransform(); }
        else if (e.key === "0") { e.preventDefault(); resetView(); }
        else if (e.key === "1") { e.preventDefault(); st.zoom = getNativeZoom(); st.panX = 0; st.panY = 0; syncUi(); applyTransform(); }
      };

      stage.addEventListener("dblclick", () => {
        if (st.zoom > 1.05) { st.zoom = 1; st.panX = 0; st.panY = 0; }
        else { st.zoom = clampZoom(2.5); }
        syncUi(); applyTransform();
      });

      window.addEventListener("mousemove", onMouseMove);
      window.addEventListener("mouseup", onMouseUp);
      window.addEventListener("keydown", onKeyDown);

      const overlay = makeEl("div", { className: "zoom-overlay" }, [
        makeEl("div", { className: "zoom-topbar" }, [
          makeEl("div", { style: "min-width:0;" }, [
            makeEl("div", { style: "display:flex;flex-wrap:wrap;align-items:center;gap:10px;" }, [
              makeEl("h3", { style: "font-size:15px;color:#f8fafc;", textContent: title }),
              makeEl("span", { className: "mono", style: "font-size:12px;color:#22d3ee;", textContent: (obj.fov_width_arcmin || 0) + "' × " + (obj.fov_height_arcmin || 0) + "' (" + (obj.image_scale_arcsec_px || 0) + '"/px)' }),
              dimsEl
            ]),
            makeEl("div", { className: "mono truncate", style: "font-size:11px;color:#94a3b8;margin-top:3px;", textContent: subtitle })
          ]),
          makeEl("div", { className: "zoom-group" }, [
            makeEl("button", { type: "button", className: "zoom-btn", textContent: "−", onclick: () => { st.zoom = clampZoom(st.zoom / 1.25); if (st.zoom <= 1) { st.panX = 0; st.panY = 0; } syncUi(); applyTransform(); } }),
            pctEl,
            makeEl("button", { type: "button", className: "zoom-btn", textContent: "+", onclick: () => { st.zoom = clampZoom(st.zoom * 1.25); syncUi(); applyTransform(); } }),
            fitBtn,
            oneToOneBtn,
            makeEl("button", { type: "button", className: "zoom-btn", textContent: "200%", onclick: () => { st.zoom = clampZoom(2); st.panX = 0; st.panY = 0; syncUi(); applyTransform(); } }),
            makeEl("button", { type: "button", className: "zoom-btn", textContent: "400%", onclick: () => { st.zoom = clampZoom(4); st.panX = 0; st.panY = 0; syncUi(); applyTransform(); } }),
            makeEl("button", { type: "button", className: "zoom-btn", textContent: "↺ 90°", onclick: () => { st.rotateDeg = (st.rotateDeg + 270) % 360; applyTransform(); } }),
            makeEl("button", { type: "button", className: "zoom-btn", textContent: "↻ 90°", onclick: () => { st.rotateDeg = (st.rotateDeg + 90) % 360; applyTransform(); } }),
            flipHBtn,
            flipVBtn,
            crossBtn,
            gridBtn,
            makeEl("button", { type: "button", className: "zoom-btn", textContent: "Reset View", onclick: resetView }),
            makeEl("button", { type: "button", className: "zoom-close-btn", onclick: onClose }, [
              makeZoomSvg(["M18 6 6 18", "m6 6 12 12"], 14, "#ffffff"),
              makeEl("span", { textContent: "Close" })
            ])
          ])
        ]),
        makeEl("div", { className: "zoom-subbar" }, [
          makeEl("div", { className: "zoom-group" }, [
            autoBtn,
            makeEl("label", { className: "zoom-slider-group" }, [makeEl("span", { className: "zoom-slider-label", textContent: "Gamma" }), gammaIn, gammaVal]),
            makeEl("label", { className: "zoom-slider-group" }, [makeEl("span", { className: "zoom-slider-label", textContent: "Black" }), blackIn, blackVal]),
            makeEl("label", { className: "zoom-slider-group" }, [makeEl("span", { className: "zoom-slider-label", textContent: "White" }), whiteIn, whiteVal]),
            makeEl("label", { className: "zoom-slider-group" }, [makeEl("span", { className: "zoom-slider-label", textContent: "Contrast" }), conIn, conVal]),
            makeEl("label", { className: "zoom-slider-group" }, [makeEl("span", { className: "zoom-slider-label", textContent: "Sat" }), satIn, satVal]),
            invBtn,
            resetToneBtn
          ]),
          makeEl("div", { className: "zoom-group" }, [
            chSeg,
            clipBtn,
            hudBtn
          ])
        ]),
        stage,
        zoomLoader,
        makeEl("div", { className: "zoom-footer" }, [
          makeEl("span", { textContent: "Scroll wheel or +/- to zoom · Drag to pan · Press 1 for 1:1 · 0 to reset view · Esc to close" }),
          makeEl("span", { textContent: footerMeta })
        ])
      ]);

      mountRoot.appendChild(overlay);
      syncUi();
      return () => {
        window.removeEventListener("mousemove", onMouseMove);
        window.removeEventListener("mouseup", onMouseUp);
        window.removeEventListener("keydown", onKeyDown);
      };
    };
  
    (function() {
      const obj = DATA.obj || {};
      const dsoRoot = DATA.dsoRoot || "";
      const TOKEN = DATA.token || "";
      const BS = String.fromCharCode(92);
      const toWin = p => { let s = String(p || "").split("/").join(BS); while (s.startsWith(BS)) s = s.slice(1); return s; };
      const title = String(obj.raw_folder_name || obj.folder_name || obj.common_name || obj.designation || "Target").replace(/[_-]+/g, " ").trim();
      document.title = title + " · AstroHome Suite (AHS) Zoom";
      const objFolder = String(obj.raw_folder_name || obj.folder_name || "").trim();
      const pickPreferredImg = o => {
        const isGenThumb = p => /(?:^|[\\/])dso[_-]thumbnail_[^\\/]+\.jpe?g$/i.test(String(p || ""));
        const isGenZoom = p => /(?:^|[\\/])dso[_-]zoom_[^\\/]+\.jpe?g$/i.test(String(p || ""));
        if (o.zoom_image_path && isGenZoom(o.zoom_image_path)) return o.zoom_image_path;
        const list = (Array.isArray(o.image_files) ? o.image_files : []).filter(im => !isGenThumb(im.filename || im.relativePath || im.objectRelativePath || "") && !isGenZoom(im.filename || im.relativePath || im.objectRelativePath || ""));
        const tiffs = list.filter(im => /\.(tif|tiff)$/i.test(String(im.filename || im.relativePath || im.objectRelativePath || "")));
        if (tiffs.length > 0) {
          const chosen = tiffs[tiffs.length - 1];
          return chosen.relativePath || chosen.fullPath || chosen.objectRelativePath || "";
        }
        for (const c of [o.master_image_path, o.discovered_image_path, o.image_file]) {
          if (c && !isGenThumb(c) && /\.(tif|tiff)$/i.test(String(c))) return c;
        }
        if (o.master_image_path && !isGenThumb(o.master_image_path)) return o.master_image_path;
        if (o.discovered_image_path && !isGenThumb(o.discovered_image_path)) return o.discovered_image_path;
        if (list.length) return list[list.length - 1].relativePath || list[list.length - 1].fullPath || "";
        if (o.image_file && !isGenThumb(o.image_file)) return o.image_file;
        return o.thumbnail_path || "";
      };
      const hasOverride = Boolean(DATA.overridePath);
      const imgRel = hasOverride ? String(DATA.overridePath) : pickPreferredImg(obj);
      const isTifTarget = /\.(tif|tiff)$/i.test(String(imgRel || ""));
      const displayZoomRel = hasOverride
        ? imgRel
        : (isTifTarget
            ? (obj.zoom_image_path
                ? obj.zoom_image_path
                : (objFolder ? (objFolder + BS + "_AstroHomeSuite_Data" + BS + "dso_zoom_" + objFolder + ".jpg") : imgRel))
            : imgRel);
      const subtitle = String(dsoRoot).split("/").join(BS) + BS + toWin(objFolder) + (displayZoomRel ? (" · " + toWin(displayZoomRel)) : "") + " · " + (obj.telescope || "") + " · " + (obj.camera || "");
      const ct = obj.capture_totals;
      const intSec = (ct && ct.lights && (Number(ct.lights.count || 0) > 0 || Number(ct.totalFrames || 0) > 0))
        ? Number(ct.lights.totalSeconds || 0)
        : Number(obj.total_integration_seconds || 0);
      const intTxt = intSec <= 0 ? "0m" : (Math.floor(intSec / 3600) + "h " + Math.round((intSec % 3600) / 60) + "m");
      const footerMeta = "Integration (Lights): " + intTxt + " · Bortle " + (obj.bortle_class ?? 2) + " · RA " + (obj.ra || "—") + " · Dec " + (obj.dec || "—");
      const fullSrc = (imgRel || objFolder)
        ? ("/api/dso/image?path=" + encodeURIComponent(imgRel) + "&full=1" + (hasOverride ? "&direct=1" : "") + "&folder=" + encodeURIComponent(objFolder) + "&token=" + encodeURIComponent(TOKEN))
        : (obj.image_url || "");
      window.mountAstroZoomViewer(document.getElementById("zoom-root"), {
        obj,
        dsoRoot,
        imgRel: displayZoomRel,
        fullSrc,
        fallbackUrl: hasOverride ? "" : (obj.image_url || ""),
        loadingText: hasOverride ? (isTifTarget ? "Loading TIFF image..." : "Loading image...") : "Loading high-quality zoom JPEG...",
        title,
        subtitle,
        footerMeta,
        onClose: () => window.close(),
      });
      setInterval(() => { fetch("/api/heartbeat?token=" + encodeURIComponent(TOKEN)).catch(() => {}); }, 3000);
    })();
  </script>
</body>
</html>"""
    return html_tpl.replace("__PAYLOAD_JSON__", payload_json)


def build_fast_state_payload() -> dict[str, Any]:
    cfg = load_config()
    dso_root = str(cfg.get("dso_library_root") or "").strip()
    root_exists = path_exists_safe(dso_root)
    if root_exists:
        try:
            root_disp = os.path.abspath(to_display_path(dso_root))
            for o in cfg.get("dso_objects", []):
                raw_k = str(o.get("raw_folder_name") or o.get("folder_name") or "").strip()
                safe_k = str(o.get("folder_name") or "").strip()
                cand_dir = ""
                for dk in (raw_k, safe_k):
                    if dk:
                        p_dir = os.path.join(root_disp, dk)
                        if os.path.isdir(p_dir):
                            cand_dir = p_dir
                            break
                if cand_dir:
                    existing_thumb = find_object_root_thumbnail(cand_dir, raw_k, safe_k)
                    if existing_thumb and os.path.isfile(existing_thumb):
                        try:
                            o["thumbnail_path"] = os.path.relpath(existing_thumb, root_disp).replace("/", "\\")
                        except Exception:
                            o["thumbnail_path"] = to_windows_rel_path(existing_thumb)
                    existing_zoom = find_object_root_zoom_jpg(cand_dir, raw_k, safe_k)
                    if existing_zoom and os.path.isfile(existing_zoom):
                        try:
                            o["zoom_image_path"] = os.path.relpath(existing_zoom, root_disp).replace("/", "\\")
                        except Exception:
                            o["zoom_image_path"] = to_windows_rel_path(existing_zoom)
        except Exception:
            pass
    jobs = cfg.get("backup_jobs", [])
    for j in jobs:
        j["source_exists"] = path_exists_safe(j.get("source_path", ""))
        j["dest_exists"] = path_exists_safe(j.get("destination_path", ""))
    empty_wbpp = {
        "totalFiles": 0,
        "totalBytes": 0,
        "countsByType": {"Light": 0, "Dark": 0, "Flat": 0, "DarkFlat": 0},
        "objectsDetected": [],
        "filtersDetected": [],
        "unmatchedWarnings": [],
        "frames": [],
    }
    return {
        "config": cfg,
        "wbppReport": empty_wbpp,
        "wbppWarning": "",
        "environment": {
            "pythonVersion": sys.version.split()[0],
            "pythonExecutable": sys.executable,
            "appDir": APP_DIR,
            "configPath": CONFIG_PATH,
            "platform": sys.platform,
            "wbppSourceExists": False,
            "dsoRootExists": root_exists,
        },
    }


def _run_dso_scan_into_cfg(
    cfg: dict[str, Any],
    dso_root: str,
    force_renew_media: bool = False,
    new_only: bool = False,
) -> dict[str, Any]:
    existing_snapshot = copy.deepcopy(cfg.get("dso_objects", []))
    now_iso = datetime.now().isoformat(timespec="seconds")

    if new_only:
        new_res = discover_new_dso_objects_only(dso_root, existing_snapshot)
        discovered = new_res["objects"]
        added_objs = new_res["addedObjects"]
        changes = cfg.setdefault("dso_changes", [])
        for o in added_objs:
            cur_cnt = int((o.get("file_inventory") or {}).get("totalFiles") or 0)
            changes.insert(
                0,
                {
                    "id": f"chg-{int(time.time() * 1000)}-{len(changes)}",
                    "timestamp": now_iso,
                    "kind": "added",
                    "designation": o.get("designation", ""),
                    "folderName": o.get("raw_folder_name") or o.get("folder_name") or "",
                    "summary": f"Discovered new target ({cur_cnt} file(s)).",
                    "fileDelta": cur_cnt,
                },
            )
        del changes[50:]
        total_files = sum(int((o.get("file_inventory") or {}).get("totalFiles") or 0) for o in discovered)
        total_frames = sum(int((o.get("capture_totals") or {}).get("totalFrames") or 0) for o in discovered)
        rotation_detected_count = sum(1 for o in discovered if o.get("rotation_angle_deg") is not None)
        img_count = sum(
            int(
                len(o.get("image_files") or [])
                or o.get("discovered_image_count")
                or (1 if (o.get("master_image_path") or o.get("discovered_image_path") or o.get("image_file")) else 0)
            )
            for o in discovered
        )
        cfg["dso_auto_search_cache"] = {
            "rootPath": dso_root,
            "scannedAt": now_iso,
            "subfolderCount": len(discovered),
            "allFilesCount": total_files,
            "captureFrameCount": total_frames,
            "imageCount": img_count,
            "rotationDetectedCount": rotation_detected_count,
            "addedCount": len(added_objs),
            "newOnly": True,
        }
        cfg["dso_objects"] = discovered
        if added_objs:
            sync_equipment_and_planner(cfg)
        append_activity_log(
            cfg,
            "dso",
            "info",
            f"Checked for new items ({len(added_objs)} new target(s) found)",
            f"Root: {dso_root} · Existing targets preserved untouched; {len(added_objs)} new item(s) added using latest .jpg/.tif rules.",
        )
        return {"addedCount": len(added_objs), "totalTargets": len(discovered)}

    prior_objs = {
        (o.get("raw_folder_name") or o.get("folder_name") or "").lower(): o
        for o in existing_snapshot
    }
    discovered = discover_dso_from_root(dso_root, copy.deepcopy(existing_snapshot))
    scan_ts = now_iso
    for idx, o in enumerate(discovered):
        if not o.get("id"):
            o["id"] = f"dso-{int(time.time() * 1000)}-{idx}"
        key = (o.get("raw_folder_name") or o.get("folder_name") or "").lower()
        prev_o = prior_objs.get(key)
        if prev_o:
            prev_cmp = {k: v for k, v in prev_o.items() if k != "updated_at"}
            cur_cmp = {k: v for k, v in o.items() if k != "updated_at"}
            if prev_cmp == cur_cmp and prev_o.get("updated_at"):
                o["updated_at"] = prev_o["updated_at"]
            else:
                o["updated_at"] = scan_ts
        else:
            o["updated_at"] = o.get("updated_at") or scan_ts
    zoom_review = review_dso_zoom_from_subdirs(dso_root, discovered, force_renew=force_renew_media)
    zoom_updated_folders = {
        str(item.get("folderName") or "").strip().lower()
        for item in (zoom_review.get("updatedFolders") or [])
        if item.get("folderName")
    }
    sync_res = sync_dso_library_to_disk(dso_root, discovered, preserve_existing_rotation=True)
    changes = cfg.setdefault("dso_changes", [])
    now_iso = datetime.now().isoformat(timespec="seconds")
    rotation_updated_count = 0
    for o in discovered:
        key = (o.get("raw_folder_name") or o.get("folder_name") or "").lower()
        prev_o = prior_objs.get(key)
        cur_cnt = int((o.get("file_inventory") or {}).get("totalFiles") or 0)
        cur_rot = o.get("rotation_angle_deg")
        cur_temp = o.get("ccd_temperature_c")
        cur_focal = o.get("focal")
        cur_guide = str(o.get("guide_camera") or "").strip()
        cur_mount = str(o.get("mount") or "").strip()
        if not prev_o:
            meta_notes: list[str] = []
            if cur_rot is not None:
                meta_notes.append(f"Rotation {cur_rot}°")
            if cur_temp is not None:
                meta_notes.append(f"CCD {cur_temp}°C")
            if cur_focal is not None:
                meta_notes.append(f"Focal {cur_focal}mm")
            if cur_guide:
                meta_notes.append(f"Guide {cur_guide}")
            if cur_mount:
                meta_notes.append(f"Mount {cur_mount}")
            extra_note = (" · " + " · ".join(meta_notes)) if meta_notes else ""
            changes.insert(
                0,
                {
                    "id": f"chg-{int(time.time() * 1000)}-{len(changes)}",
                    "timestamp": now_iso,
                    "kind": "added",
                    "designation": o.get("designation", ""),
                    "folderName": o.get("raw_folder_name") or o.get("folder_name") or "",
                    "summary": f"Discovered target ({cur_cnt} file(s)){extra_note}.",
                    "fileDelta": cur_cnt,
                },
            )
            if cur_rot is not None:
                rotation_updated_count += 1
        else:
            prev_cnt = int((prev_o.get("file_inventory") or {}).get("totalFiles") or 0)
            prev_rot = prev_o.get("rotation_angle_deg")
            prev_temp = prev_o.get("ccd_temperature_c")
            prev_focal = prev_o.get("focal")
            prev_guide = str(prev_o.get("guide_camera") or "").strip()
            prev_mount = str(prev_o.get("mount") or "").strip()
            prev_tel = str(prev_o.get("telescope") or "").strip()
            cur_tel = str(o.get("telescope") or "").strip()
            prev_apt = prev_o.get("aperture_mm")
            cur_apt = o.get("aperture_mm")
            prev_zoom = str(prev_o.get("zoom_image_path") or "").strip()
            cur_zoom = str(o.get("zoom_image_path") or "").strip()
            prev_master = str(prev_o.get("master_image_path") or "").strip()
            cur_master = str(o.get("master_image_path") or "").strip()
            rot_changed = cur_rot is not None and prev_rot != cur_rot
            temp_changed = cur_temp is not None and prev_temp != cur_temp
            focal_changed = cur_focal is not None and prev_focal != cur_focal
            guide_changed = bool(cur_guide) and prev_guide != cur_guide
            mount_changed = bool(cur_mount) and prev_mount != cur_mount
            tel_changed = bool(cur_tel) and prev_tel != cur_tel
            apt_changed = cur_apt is not None and prev_apt != cur_apt
            zoom_changed = (
                (key in zoom_updated_folders)
                or (str(o.get("folder_name") or "").strip().lower() in zoom_updated_folders)
                or (bool(cur_zoom) and prev_zoom != cur_zoom)
                or (bool(cur_master) and prev_master != cur_master and cur_master.lower().endswith((".jpg", ".jpeg", ".jfif")))
            )
            if rot_changed:
                rotation_updated_count += 1
            if cur_cnt != prev_cnt or rot_changed or temp_changed or focal_changed or guide_changed or mount_changed or tel_changed or apt_changed or zoom_changed:
                parts: list[str] = []
                if cur_cnt != prev_cnt:
                    parts.append(f"Subfolder files updated ({prev_cnt} -> {cur_cnt})")
                if zoom_changed:
                    parts.append(f"dso_zoom updated from .jpg ({cur_master or cur_zoom})")
                if rot_changed:
                    prev_rot_txt = f"{prev_rot}°" if prev_rot is not None else "—"
                    parts.append(f"FITS Rotation completed ({prev_rot_txt} -> {cur_rot}°)")
                if temp_changed:
                    prev_t_txt = f"{prev_temp}°C" if prev_temp is not None else "—"
                    parts.append(f"CCD Temp ({prev_t_txt} -> {cur_temp}°C)")
                if focal_changed:
                    prev_f_txt = f"{prev_focal}mm" if prev_focal is not None else "—"
                    parts.append(f"Focal ({prev_f_txt} -> {cur_focal}mm)")
                if guide_changed:
                    parts.append(f"Guide Camera ({prev_guide or '—'} -> {cur_guide})")
                if mount_changed:
                    parts.append(f"Mount revised ({prev_mount or '—'} -> {cur_mount})")
                if tel_changed:
                    parts.append(f"Telescope ({prev_tel or '—'} -> {cur_tel})")
                if apt_changed:
                    parts.append(f"Aperture ({prev_apt or '—'}mm -> {cur_apt}mm)")
                changes.insert(
                    0,
                    {
                        "id": f"chg-{int(time.time() * 1000)}-{len(changes)}",
                        "timestamp": now_iso,
                        "kind": "updated",
                        "designation": o.get("designation", ""),
                        "folderName": o.get("raw_folder_name") or o.get("folder_name") or "",
                        "summary": " · ".join(parts) + ".",
                        "fileDelta": cur_cnt - prev_cnt,
                    },
                )
    del changes[50:]
    total_files = sum(int((o.get("file_inventory") or {}).get("totalFiles") or 0) for o in discovered)
    total_frames = sum(int((o.get("capture_totals") or {}).get("totalFrames") or 0) for o in discovered)
    rotation_detected_count = sum(1 for o in discovered if o.get("rotation_angle_deg") is not None)
    img_count = sum(
        int(
            len(o.get("image_files") or [])
            or o.get("discovered_image_count")
            or (1 if (o.get("master_image_path") or o.get("discovered_image_path") or o.get("image_file")) else 0)
        )
        for o in discovered
    )
    cfg["dso_auto_search_cache"] = {
        "rootPath": dso_root,
        "scannedAt": now_iso,
        "subfolderCount": len(discovered),
        "allFilesCount": total_files,
        "captureFrameCount": total_frames,
        "imageCount": img_count,
        "rotationDetectedCount": rotation_detected_count,
        "rotationUpdatedCount": rotation_updated_count,
        "zoomUpdatedCount": int(zoom_review.get("updatedCount") or 0),
        "mediaRenewedCount": int(zoom_review.get("renewedCount") or 0),
    }
    cfg["dso_objects"] = discovered
    sync_equipment_and_planner(cfg)
    append_activity_log(
        cfg,
        "dso",
        "info",
        f"Scanned Images Root ({len(discovered)} target(s), {rotation_detected_count} FITS verified)",
        f"Root: {dso_root} · {total_files} subfolder files, {total_frames} ASIAIR subs, {img_count} image(s), FITS headers (ROTATION/SET-TEMP/GUIDECAM/TELESCOP/FOCALLEN) checked on {len(discovered)} object(s) & CSV manifests synced.",
    )
    return sync_res


def make_handler(server_ref: dict[str, Any]):
    class AstroHomeSuiteGuiHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def handle_one_request(self) -> None:
            global ACTIVE_REQUESTS, LAST_HEARTBEAT
            with ACTIVE_REQ_LOCK:
                ACTIVE_REQUESTS += 1
            LAST_HEARTBEAT = time.monotonic()
            try:
                super().handle_one_request()
            finally:
                LAST_HEARTBEAT = time.monotonic()
                with ACTIVE_REQ_LOCK:
                    ACTIVE_REQUESTS = max(0, ACTIVE_REQUESTS - 1)

        def _send_json(self, status: int, payload: Any) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-AstroHomeSuite-Token")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.end_headers()
            self.wfile.write(raw)

        def _send_bytes(self, status: int, content_type: str, data: bytes, filename: str = "") -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-AstroHomeSuite-Token")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            if filename:
                self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.end_headers()
            self.wfile.write(data)

        def do_OPTIONS(self) -> None:
            self._send_bytes(204, "text/plain; charset=utf-8", b"")

        def _check_origin(self) -> bool:
            origin = self.headers.get("Origin")
            if not origin or origin == "null":
                return True
            return origin.startswith(("http://127.0.0.1:", "http://localhost:", "http://127.0.0.1", "http://localhost"))

        def _check_token(self, query: dict[str, list[str]]) -> bool:
            return self._check_origin()

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0 or length > 120_000_000:
                return {}
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:
            global HAS_SEEN_CLIENT, LAST_HEARTBEAT
            parsed = urllib.parse.urlparse(self.path)
            query = urllib.parse.parse_qs(parsed.query)

            if parsed.path in ("/", "/desktop_ui.html", "/index.html"):
                if not os.path.isfile(UI_HTML_PATH):
                    self._send_bytes(500, "text/plain; charset=utf-8", b"desktop_ui.html missing.")
                    return
                HAS_SEEN_CLIENT = True
                LAST_HEARTBEAT = time.monotonic()
                cancel_pending_shutdown()
                init_json = json.dumps(build_fast_state_payload()).replace("</", "<\/")
                with open(UI_HTML_PATH, "r", encoding="utf-8") as fh:
                    html = (
                        fh.read()
                        .replace("__ASTROHOMESUITE_SESSION_TOKEN__", SESSION_TOKEN)
                        .replace("/*__ASTROHOMESUITE_INITIAL_STATE__*/null", init_json)
                    )
                self._send_bytes(200, "text/html; charset=utf-8", html.encode("utf-8"))
                return

            if parsed.path in ("/astrohomesuite.ico", "/favicon.ico"):
                ico_path = os.path.join(APP_DIR, "astrohomesuite.ico")
                if not os.path.isfile(ico_path):
                    self._send_bytes(404, "text/plain; charset=utf-8", b"Icon not found")
                    return
                with open(ico_path, "rb") as fh:
                    self._send_bytes(200, "image/x-icon", fh.read())
                return

            if parsed.path in ("/pwa-192x192.png", "/astrohomesuite.png"):
                png_path = os.path.join(APP_DIR, "pwa-192x192.png")
                if os.path.isfile(png_path):
                    with open(png_path, "rb") as fh:
                        self._send_bytes(200, "image/png", fh.read())
                    return
                ico_fallback = os.path.join(APP_DIR, "astrohomesuite.ico")
                if os.path.isfile(ico_fallback):
                    with open(ico_fallback, "rb") as fh:
                        self._send_bytes(200, "image/x-icon", fh.read())
                    return
                self._send_bytes(404, "text/plain; charset=utf-8", b"Icon not found")
                return

            if parsed.path.startswith(("/src/assets/images/", "/assets/images/")):
                fname = os.path.basename(urllib.parse.unquote(parsed.path))
                if not re.fullmatch(r"[A-Za-z0-9._-]+", fname) or not fname.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
                    self._send_bytes(403, "text/plain; charset=utf-8", b"Forbidden image filename")
                    return
                target_asset = os.path.join(ASSETS_IMAGES_DIR, fname)
                if not os.path.isfile(target_asset):
                    self._send_bytes(404, "text/plain; charset=utf-8", b"Asset image not found")
                    return
                ctype = "image/webp" if fname.lower().endswith(".webp") else (mimetypes.guess_type(target_asset)[0] or "image/jpeg")
                with open(target_asset, "rb") as fh:
                    self._send_bytes(200, ctype, fh.read())
                return

            if parsed.path == "/zoom":
                key = (query.get("key") or [""])[0]
                override_path = (query.get("path") or [""])[0]
                cfg = load_config()
                target_obj = next(
                    (
                        o
                        for o in cfg.get("dso_objects", [])
                        if key in (o.get("id"), o.get("folder_name"), o.get("raw_folder_name"))
                    ),
                    None,
                )
                if not target_obj:
                    self._send_bytes(404, "text/html; charset=utf-8", b"<h3>Images target not found</h3>")
                    return
                HAS_SEEN_CLIENT = True
                LAST_HEARTBEAT = time.monotonic()
                cancel_pending_shutdown()
                html_zoom = render_zoom_window_html(target_obj, cfg, override_path=override_path)
                self._send_bytes(200, "text/html; charset=utf-8", html_zoom.encode("utf-8"))
                return

            if not self._check_token(query):
                self._send_json(403, {"error": "Invalid or missing session token."})
                return

            if parsed.path == "/api/state":
                HAS_SEEN_CLIENT = True
                LAST_HEARTBEAT = time.monotonic()
                cancel_pending_shutdown()
                self._send_json(200, build_fast_state_payload())
                return

            if parsed.path == "/api/heartbeat":
                HAS_SEEN_CLIENT = True
                LAST_HEARTBEAT = time.monotonic()
                cancel_pending_shutdown()
                self._send_json(200, {"ok": True})
                return

            if parsed.path == "/api/sticky-notes":
                cfg = load_config()
                self._send_json(200, {"stickyNotes": cfg.get("sticky_notes") or []})
                return

            if parsed.path == "/api/backup/progress":
                with BACKUP_PROGRESS_LOCK:
                    snap = dict(BACKUP_PROGRESS)
                self._send_json(200, snap)
                return

            if parsed.path == "/api/desktop/launch-status":
                lid = str((query.get("id") or [""])[0]).strip()
                with DESKTOP_LAUNCH_LOCK:
                    entry = dict(DESKTOP_LAUNCH_TRACKER.get(lid) or {})
                self._send_json(200, {
                    "id": lid,
                    "status": str(entry.get("status") or "done"),
                    "detail": str(entry.get("detail") or ""),
                })
                return

            if parsed.path == "/api/planner/hips":
                try:
                    ra_v = float((query.get("ra") or ["10.6847"])[0])
                    dec_v = float((query.get("dec") or ["41.2687"])[0])
                    fov_v = float((query.get("fov") or ["4.0"])[0])
                    survey_v = str((query.get("survey") or ["dss2_color"])[0])
                    w_v = int(float((query.get("width") or ["900"])[0]))
                    h_v = int(float((query.get("height") or ["520"])[0]))
                    img_bytes, ctype = planner_fetch_hips_image(ra_v, dec_v, fov_v, survey_v, w_v, h_v)
                    self._send_bytes(200, ctype, img_bytes)
                except Exception as exc:
                    self._send_json(502, {"error": f"HiPS2FITS fetch failed: {exc}"})
                return

            if parsed.path == "/api/planner/resolve-object":
                q_str = str((query.get("q") or [""])[0]).strip()
                try:
                    hits = planner_resolve_simbad_objects(q_str)
                    self._send_json(200, {"results": hits})
                except Exception as exc:
                    self._send_json(502, {"error": f"SIMBAD resolver failed: {exc}", "results": []})
                return

            if parsed.path == "/api/planner/identify-region":
                try:
                    ra_v = float((query.get("ra") or ["10.6847"])[0])
                    dec_v = float((query.get("dec") or ["41.2687"])[0])
                    w_v = float((query.get("wDeg") or query.get("w") or ["1.5"])[0])
                    h_v = float((query.get("hDeg") or query.get("h") or ["1.0"])[0])
                    rot_v = float((query.get("rotDeg") or ["0"])[0])
                    payload = planner_identify_sky_region(ra_v, dec_v, w_v, h_v, rot_v)
                    self._send_json(200, payload)
                except Exception as exc:
                    self._send_json(502, {"error": f"Region identification failed: {exc}", "objects": []})
                return

            if parsed.path == "/api/backup/errors.csv":
                job_id = (query.get("id") or [""])[0]
                cfg = load_config()
                job = next((j for j in cfg.get("backup_jobs", []) if j.get("id") == job_id), None)
                if not job:
                    self._send_json(404, {"error": "Backup profile not found"})
                    return
                bl_norm = {
                    str(p or "").strip().replace("\\", "/").lower()
                    for p in (job.get("blacklist") or [])
                    if str(p or "").strip()
                }
                buf = io.StringIO()
                writer = csv.writer(buf)
                writer.writerow(["timestamp", "operation", "sourcePath", "destPath", "errorCode", "message", "resolved"])
                for err in job.get("errors") or []:
                    sp_norm = str(err.get("sourcePath") or "").strip().replace("\\", "/").lower()
                    if sp_norm and sp_norm in bl_norm:
                        continue
                    writer.writerow([
                        err.get("timestamp", ""),
                        err.get("operation", ""),
                        err.get("sourcePath", ""),
                        err.get("destPath", ""),
                        err.get("errorCode", ""),
                        err.get("message", ""),
                        "yes" if err.get("resolved") else "no",
                    ])
                self._send_bytes(200, "text/csv; charset=utf-8", buf.getvalue().encode("utf-8-sig"), f"astrohomesuite_errors_{job_id}.csv")
                return

            if parsed.path == "/api/backup/history.csv":
                cfg = load_config()
                hist = ensure_backup_history(cfg)
                buf = io.StringIO()
                writer = csv.writer(buf)
                writer.writerow([
                    "timestamp", "date", "time", "type", "status", "job_name",
                    "source_type", "source_path", "destination_type", "destination_path",
                    "files_scanned", "files_copied", "files_skipped", "files_archived",
                    "files_failed", "bytes_transferred", "duration_seconds", "throughput_mbps",
                    "note", "errors"
                ])
                for item in hist:
                    ts = str(item.get("timestamp") or "")
                    date_str = ts[:10] if len(ts) >= 10 else ts
                    time_str = ts[11:19] if len(ts) >= 19 else ""
                    op_type = "Dry Run" if item.get("dry_run") else ("Restore" if item.get("mode") == "restore_from_archive" else "Incremental Sync")
                    writer.writerow([
                        ts,
                        date_str,
                        time_str,
                        op_type,
                        item.get("status", ""),
                        item.get("job_name", ""),
                        item.get("source_type", ""),
                        item.get("source_path", ""),
                        item.get("destination_type", ""),
                        item.get("destination_path", ""),
                        item.get("files_scanned", 0),
                        item.get("files_copied", 0),
                        item.get("files_skipped", 0),
                        item.get("files_archived", 0),
                        item.get("files_failed", 0),
                        item.get("bytes_transferred", 0),
                        item.get("duration_seconds", 0),
                        item.get("throughput_mbps", 0),
                        item.get("note", ""),
                        " | ".join(item.get("error_messages") or []),
                    ])
                self._send_bytes(200, "text/csv; charset=utf-8", buf.getvalue().encode("utf-8-sig"), "astrohomesuite_backup_history.csv")
                return

            if parsed.path == "/api/backup/history/files":
                entry_id = str((query.get("id") or [""])[0] or "").strip()
                cfg = load_config()
                hist = ensure_backup_history(cfg)
                entry = next((h for h in hist if str(h.get("id") or "") == entry_id), None)
                if not entry:
                    self._send_json(404, {"error": "Backup history entry not found"})
                    return
                files_list = load_history_affected_files(entry_id, entry)
                mod_cnt = sum(1 for item in files_list if item.get("status") == "modified")
                new_cnt = len(files_list) - mod_cnt
                self._send_json(
                    200,
                    {
                        "entry": entry,
                        "files": files_list,
                        "total": max(len(files_list), int(entry.get("affected_files_count") or 0)),
                        "modifiedCount": mod_cnt,
                        "newCount": new_cnt,
                    },
                )
                return

            if parsed.path == "/api/backup/history/files.csv":
                entry_id = str((query.get("id") or [""])[0] or "").strip()
                cfg = load_config()
                hist = ensure_backup_history(cfg)
                entry = next((h for h in hist if str(h.get("id") or "") == entry_id), None)
                if not entry:
                    self._send_json(404, {"error": "Backup history entry not found"})
                    return
                files_list = load_history_affected_files(entry_id, entry)
                buf = io.StringIO()
                writer = csv.writer(buf)
                writer.writerow(["change_status", "source_full_path", "destination_full_path", "size_bytes"])
                for item in files_list:
                    st_lbl = "Modified in Source" if item.get("status") == "modified" else "New File"
                    writer.writerow([
                        st_lbl,
                        item.get("path", ""),
                        item.get("destPath", ""),
                        item.get("sizeBytes", ""),
                    ])
                safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", entry_id) or "run"
                self._send_bytes(200, "text/csv; charset=utf-8", buf.getvalue().encode("utf-8-sig"), f"affected_files_{safe_name}.csv")
                return

            if parsed.path == "/api/backup/logs":
                cfg = load_config()
                order = str((query.get("order") or ["newest"])[0] or "newest").strip().lower()
                logs = load_backup_modification_logs(cfg)
                if order == "oldest":
                    logs = list(reversed(logs))
                self._send_json(200, {"logs": logs})
                return

            if parsed.path == "/api/backup/logs.csv":
                cfg = load_config()
                logs = load_backup_modification_logs(cfg)
                buf = io.StringIO()
                writer = csv.writer(buf)
                writer.writerow([
                    "date_time_iso", "operation", "action", "modified_side", "profile_name",
                    "source_type", "source_path", "destination_type", "destination_path",
                    "archive_path", "size_bytes", "dry_run", "note",
                ])
                for item in logs:
                    writer.writerow([
                        item.get("timestamp", ""),
                        item.get("operation", ""),
                        item.get("action", ""),
                        item.get("affectedSide", ""),
                        item.get("jobName", ""),
                        item.get("sourceType", ""),
                        item.get("sourcePath", ""),
                        item.get("destinationType", ""),
                        item.get("destinationPath", ""),
                        item.get("archivePath", ""),
                        item.get("sizeBytes", ""),
                        "true" if item.get("dryRun") else "false",
                        item.get("note", ""),
                    ])
                self._send_bytes(200, "text/csv; charset=utf-8", buf.getvalue().encode("utf-8-sig"), "astropix_backup_modification_log.csv")
                return

            if parsed.path == "/api/dso/master-manifest.csv":
                cfg = load_config()
                dso_root = cfg.get("dso_library_root", "")
                objs_list = cfg.get("dso_objects", [])
                if enrich_dso_objects_with_wikipedia(objs_list, max_workers=4) > 0:
                    if dso_root and path_exists_safe(dso_root):
                        sync_dso_library_to_disk(dso_root, objs_list)
                    save_config(cfg)
                rows = [build_dso_csv_row_dict(o, dso_root) for o in objs_list]
                data = rows_to_csv_bytes(rows) if rows else b"Designation,Common_Name\n"
                self._send_bytes(200, "text/csv; charset=utf-8", data, "dso_library_index.csv")
                return

            if parsed.path == "/api/dso/object-manifest.csv":
                key = (query.get("key") or [""])[0]
                cfg = load_config()
                dso_root = cfg.get("dso_library_root", "")
                target = next(
                    (
                        o
                        for o in cfg.get("dso_objects", [])
                        if key in (o.get("id"), o.get("folder_name"), o.get("raw_folder_name"))
                    ),
                    None,
                )
                if not target:
                    self._send_json(404, {"error": "Images target not found"})
                    return
                if not str(target.get("object_observations") or "").strip():
                    wiki_res = fetch_wikipedia_object_description(
                        designation=str(target.get("designation") or ""),
                        common_name=str(target.get("common_name") or ""),
                        folder_name=str(target.get("raw_folder_name") or target.get("folder_name") or ""),
                    )
                    if wiki_res.get("description"):
                        target["object_observations"] = wiki_res["description"]
                        if dso_root and path_exists_safe(dso_root):
                            sync_dso_library_to_disk(dso_root, cfg.get("dso_objects", []))
                        save_config(cfg)
                row = build_dso_csv_row_dict(target, dso_root)
                fname = f"dso_manifest_{target.get('folder_name') or 'target'}.csv"
                self._send_bytes(200, "text/csv; charset=utf-8", rows_to_csv_bytes([row]), fname)
                return

            if parsed.path == "/api/motion/image":
                raw_path = (query.get("path") or [""])[0].strip()
                if not raw_path:
                    self._send_json(400, {"error": "Image path is required"})
                    return
                ext = os.path.splitext(raw_path)[1].lower()
                allowed_exts = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff")
                if ext not in allowed_exts:
                    self._send_json(400, {"error": f"Unsupported image extension: {ext}"})
                    return
                try:
                    norm_p = normalize_win_path(raw_path)
                    disp_p = os.path.abspath(to_display_path(raw_path))
                    target_p = norm_p if os.path.isfile(norm_p) else (disp_p if os.path.isfile(disp_p) else "")
                    if not target_p:
                        self._send_json(404, {"error": "Image file not found on disk"})
                        return
                    if ext in (".tif", ".tiff"):
                        png_bytes = decode_tiff_to_png_bytes(target_p, full_mode=True)
                        if not png_bytes:
                            self._send_json(422, {"error": "Could not decode TIFF image in memory"})
                            return
                        self._send_bytes(200, "image/png", png_bytes)
                        return
                    mime_map = {
                        ".png": "image/png",
                        ".jpg": "image/jpeg",
                        ".jpeg": "image/jpeg",
                        ".webp": "image/webp",
                        ".bmp": "image/bmp",
                    }
                    with open(target_p, "rb") as fh:
                        raw_bytes = fh.read()
                    self._send_bytes(200, mime_map.get(ext, "application/octet-stream"), raw_bytes)
                except Exception as exc:
                    self._send_json(500, {"error": f"Read-only image load failed: {exc}"})
                return

            if parsed.path == "/api/motion/profiles":
                self._send_json(200, {"profiles": list_motion_profiles(), "configDir": APP_DIR})
                return

            if parsed.path == "/api/motion/profiles/load":
                fname = (query.get("filename") or [""])[0].strip()
                try:
                    fpath = _motion_profile_path(fname)
                    if not os.path.isfile(fpath):
                        self._send_json(404, {"error": "Profile not found on disk"})
                        return
                    with open(fpath, "r", encoding="utf-8-sig") as fh:
                        parsed_prof = json.load(fh)
                    fallback_name = fname[len(MOTION_PROFILE_PREFIX):-5].replace("_", " ")
                    name = _motion_display_name(parsed_prof.get("name") if isinstance(parsed_prof, dict) else "", fallback_name or "Profile")
                    raw_settings = parsed_prof.get("settings") if isinstance(parsed_prof, dict) and isinstance(parsed_prof.get("settings"), dict) else (parsed_prof if isinstance(parsed_prof, dict) else {})
                    settings = _sanitize_profile_settings_dict(raw_settings)
                    input_files = _sanitize_profile_input_files(parsed_prof.get("inputFiles") if isinstance(parsed_prof, dict) else None)
                    prof_out: dict[str, Any] = {
                        "id": _motion_slug(fname[:-5], "profile"),
                        "name": name,
                        "filename": fname,
                        "updatedAt": str(parsed_prof.get("updatedAt") or "") if isinstance(parsed_prof, dict) else "",
                        "settings": settings,
                    }
                    if input_files:
                        prof_out["inputFiles"] = input_files
                    self._send_json(200, {
                        "profile": prof_out,
                        "configDir": APP_DIR,
                    })
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            if parsed.path == "/api/motion/recent-objects":
                self._send_json(200, {"objects": list_motion_recent_objects(), "configDir": APP_DIR})
                return

            if parsed.path == "/api/motion/recent-objects/image":
                obj_id = (query.get("id") or [""])[0].strip()
                slot = (query.get("slot") or [""])[0].strip()
                if not obj_id or slot not in ("starless", "stars"):
                    self._send_json(400, {"error": "Valid id and slot are required"})
                    return
                try:
                    p = _motion_plate_cache_path(obj_id, slot)
                    if not os.path.isfile(p):
                        self._send_json(404, {"error": "Cached plate not found"})
                        return
                    with open(p, "rb") as fh:
                        self._send_bytes(200, "image/png", fh.read())
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            if parsed.path == "/api/motion/library-plates":
                folder = (query.get("folder") or [""])[0].strip()
                rem_sl = (query.get("starlessPath") or [""])[0].strip()
                rem_st = (query.get("starsPath") or [""])[0].strip()
                plates_res = resolve_motion_library_plates(folder, rem_sl, rem_st)
                self._send_json(200, {**plates_res, "plates": plates_res})
                return

            if parsed.path == "/api/motion/last-config":
                self._send_json(200, {"lastConfig": load_motion_last_config(), "configDir": APP_DIR})
                return

            if parsed.path == "/api/motion/movies":
                self._send_json(200, {"movies": list_motion_movies(), "configDir": APP_DIR})
                return

            if parsed.path == "/api/motion/movies/load":
                fn = (query.get("filename") or [""])[0].strip()
                if not fn:
                    self._send_json(400, {"error": "Movie filename is required"})
                    return
                try:
                    self._send_json(200, {"movie": load_motion_movie(fn), "configDir": APP_DIR})
                except FileNotFoundError:
                    self._send_json(404, {"error": "Movie not found"})
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            if parsed.path == "/api/motion/movies/image":
                cache_id = (query.get("id") or [""])[0].strip()
                slot = (query.get("slot") or ["starless"])[0].strip().lower()
                if not cache_id or slot not in ("starless", "stars"):
                    self._send_json(400, {"error": "Invalid cached movie plate parameters"})
                    return
                try:
                    p = _motion_plate_cache_path(cache_id, slot)
                    if not os.path.isfile(p):
                        self._send_json(404, {"error": "Cached movie plate not found"})
                        return
                    with open(p, "rb") as fh:
                        self._send_bytes(200, "image/png", fh.read())
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            if parsed.path == "/api/dso/xisf-preview":
                rel_q = (query.get("rel") or [""])[0].strip()
                path_q = (query.get("path") or [""])[0].strip()
                mode_q = ((query.get("mode") or ["linked"])[0] or "linked").strip().lower()
                if mode_q not in ("linked", "unlinked", "linear"):
                    mode_q = "linked"
                try:
                    max_dim_q = max(128, min(6400, int((query.get("maxDim") or ["4096"])[0])))
                except ValueError:
                    max_dim_q = 4096
                try:
                    img_idx_q = max(0, int((query.get("imageIndex") or ["0"])[0]))
                except ValueError:
                    img_idx_q = 0
                cfg = load_config()
                resolved_p, st_code, err_txt = _resolve_xisf_disk_path(cfg, rel_q, path_q)
                if not resolved_p:
                    self._send_json(st_code, {"error": err_txt})
                    return
                png_bytes = decode_xisf_to_png_bytes(
                    resolved_p, max_dim=max_dim_q, stretch_mode=mode_q, image_index=img_idx_q
                )
                if not png_bytes:
                    self._send_json(422, {"error": "Unable to decode XISF pixel data."})
                    return
                self._send_bytes(200, "image/png", png_bytes)
                return

            if parsed.path == "/api/dso/image":
                rel_or_abs = (query.get("path") or [""])[0].strip()
                full_mode = (query.get("full") or ["0"])[0] == "1"
                direct_mode = (query.get("direct") or ["0"])[0] == "1"
                thumb_mode = (query.get("thumb") or ["0"])[0] == "1" and not full_mode
                folder_hint = (query.get("folder") or [""])[0].strip()
                cfg = load_config()
                dso_root = cfg.get("dso_library_root", "")
                if not dso_root or (not rel_or_abs and not ((thumb_mode or full_mode) and folder_hint)):
                    self._send_json(404, {"error": "Image path missing"})
                    return
                try:
                    root_norm = normalize_win_path(dso_root)
                    root_disp = os.path.abspath(to_display_path(dso_root))
                    clean_rel = rel_or_abs.replace("/", os.sep).replace("\\", os.sep)
                    is_drive_or_unc = bool(re.match(r"^(?:[A-Za-z]:|\\\\)", clean_rel))

                    thumb_obj_folder = folder_hint
                    if not thumb_obj_folder and clean_rel and not is_drive_or_unc:
                        stripped_tmp = clean_rel.lstrip("\\/")
                        root_base_tmp = os.path.basename(os.path.normpath(root_disp))
                        if root_base_tmp and stripped_tmp.lower().startswith((root_base_tmp + os.sep).lower()):
                            stripped_tmp = stripped_tmp[len(root_base_tmp) + 1 :].lstrip("\\/")
                        if os.sep in stripped_tmp:
                            thumb_obj_folder = stripped_tmp.split(os.sep, 1)[0].strip()

                    thumb_obj_dir = ""
                    if (thumb_mode or full_mode) and thumb_obj_folder:
                        safe_thumb_k = re.sub(r"[^A-Za-z0-9_-]+", "_", thumb_obj_folder)
                        for dk in (thumb_obj_folder, safe_thumb_k):
                            if not dk:
                                continue
                            for base_r in (root_disp, root_norm):
                                cand_d = os.path.join(base_r, dk)
                                if os.path.isdir(cand_d):
                                    thumb_obj_dir = cand_d
                                    break
                            if thumb_obj_dir:
                                break
                        if not thumb_obj_dir and os.path.isdir(root_disp):
                            try:
                                for disk_d in os.listdir(root_disp):
                                    if (
                                        disk_d.lower() == thumb_obj_folder.lower()
                                        or re.sub(r"[^A-Za-z0-9_-]+", "_", disk_d).lower() == safe_thumb_k.lower()
                                    ) and os.path.isdir(os.path.join(root_disp, disk_d)):
                                        thumb_obj_dir = os.path.join(root_disp, disk_d)
                                        thumb_obj_folder = disk_d
                                        break
                            except OSError:
                                pass
                        if thumb_obj_dir:
                            migrate_object_generated_files_to_auto_dir(thumb_obj_dir)
                        if thumb_mode and thumb_obj_dir:
                            existing_thumb = find_object_root_thumbnail(thumb_obj_dir, thumb_obj_folder, safe_thumb_k)
                            if existing_thumb and os.path.isfile(existing_thumb):
                                with open(existing_thumb, "rb") as fh:
                                    self._send_bytes(200, "image/jpeg", fh.read())
                                return

                    candidates: list[str] = []
                    known_full_paths: set[str] = set()

                    norm_lookup = clean_rel.lstrip("\\/").lower()
                    dso_objs = cfg.get("dso_objects", [])
                    hint_lower = folder_hint.lower() if folder_hint else ""
                    hint_safe = re.sub(r"[^A-Za-z0-9_-]+", "_", folder_hint).lower() if folder_hint else ""
                    ordered_objs = list(dso_objs)
                    if hint_lower:
                        matching_objs = [
                            o for o in dso_objs
                            if str(o.get("raw_folder_name") or "").strip().lower() == hint_lower
                            or str(o.get("folder_name") or "").strip().lower() in (hint_lower, hint_safe)
                        ]
                        if matching_objs:
                            other_objs = [o for o in dso_objs if o not in matching_objs]
                            ordered_objs = matching_objs + ([] if direct_mode else other_objs)

                    key_order = ("relativePath", "fullPath", "objectRelativePath") if direct_mode else ("relativePath", "objectRelativePath", "fullPath", "filename")
                    for obj in ordered_objs:
                        obj_folder = str(obj.get("raw_folder_name") or obj.get("folder_name") or "").strip()
                        if obj.get("image_file"):
                            if_disp = os.path.normcase(os.path.abspath(to_display_path(str(obj["image_file"]))))
                            known_full_paths.add(if_disp)
                            if str(obj["image_file"]).replace("/", os.sep).replace("\\", os.sep).lstrip("\\/").lower() == norm_lookup:
                                candidates.append(str(obj["image_file"]))
                        for im in obj.get("image_files") or []:
                            fp = str(im.get("fullPath") or "").strip()
                            if fp:
                                known_full_paths.add(os.path.normcase(os.path.abspath(to_display_path(fp))))
                            for k_im in key_order:
                                kv = str(im.get(k_im) or "").replace("/", os.sep).replace("\\", os.sep).lstrip("\\/").lower()
                                if kv and kv == norm_lookup:
                                    if fp:
                                        candidates.append(to_display_path(fp))
                                        candidates.append(fp)
                                        candidates.append(normalize_win_path(fp))
                                    obj_rel = str(im.get("objectRelativePath") or "").replace("/", os.sep).replace("\\", os.sep).lstrip("\\/")
                                    if thumb_obj_dir and obj_rel:
                                        candidates.append(os.path.join(thumb_obj_dir, obj_rel))
                                    if obj_folder and obj_rel:
                                        candidates.append(os.path.join(root_disp, obj_folder, obj_rel))
                                        candidates.append(os.path.join(root_norm, obj_folder, obj_rel))
                                    break

                    if clean_rel:
                        if is_drive_or_unc:
                            candidates.append(to_display_path(clean_rel))
                            candidates.append(normalize_win_path(clean_rel))
                        else:
                            stripped_rel = clean_rel.lstrip("\\/")
                            if thumb_obj_dir:
                                candidates.append(os.path.join(thumb_obj_dir, stripped_rel))
                            candidates.append(os.path.join(root_disp, stripped_rel))
                            candidates.append(os.path.join(root_norm, stripped_rel))
                            root_base = os.path.basename(os.path.normpath(root_disp))
                            if root_base and stripped_rel.lower().startswith((root_base + os.sep).lower()):
                                after_base = stripped_rel[len(root_base) + 1 :].lstrip("\\/")
                                if after_base:
                                    candidates.append(os.path.join(root_disp, after_base))
                                    candidates.append(os.path.join(root_norm, after_base))
                            for r_entry in cfg.get("dso_library_roots") or []:
                                r_path = str(r_entry.get("path") or "").strip()
                                if r_path and r_path != dso_root:
                                    alt_disp = os.path.abspath(to_display_path(r_path))
                                    candidates.append(os.path.join(alt_disp, stripped_rel))
                                    candidates.append(os.path.join(normalize_win_path(r_path), stripped_rel))

                    target_real = ""
                    for cand in candidates:
                        if cand and os.path.isfile(cand):
                            target_real = cand
                            break
                    if not target_real and candidates:
                        target_real = candidates[0]
                    if not target_real or not os.path.isfile(target_real):
                        if rel_or_abs:
                            disp_raw = to_display_path(rel_or_abs)
                            if os.path.isfile(disp_raw):
                                target_real = disp_raw
                            elif os.path.isfile(rel_or_abs):
                                target_real = rel_or_abs

                    if full_mode and not direct_mode and thumb_obj_dir and (not target_real or not os.path.isfile(target_real)):
                        safe_zoom_k = re.sub(r"[^A-Za-z0-9_-]+", "_", thumb_obj_folder)
                        existing_zoom = find_object_root_zoom_jpg(thumb_obj_dir, thumb_obj_folder, safe_zoom_k)
                        if existing_zoom and os.path.isfile(existing_zoom):
                            with open(existing_zoom, "rb") as fh:
                                self._send_bytes(200, "image/jpeg", fh.read())
                            return

                    if not target_real or not os.path.isfile(target_real):
                        self._send_json(404, {"error": "File not found"})
                        return
                    ext = os.path.splitext(target_real)[1].lower()
                    if ext not in (".jpg", ".jpeg", ".jfif", ".png", ".webp", ".tif", ".tiff", ".bmp"):
                        self._send_json(400, {"error": "Unsupported image type"})
                        return

                    if thumb_mode and thumb_obj_dir:
                        safe_thumb_k = re.sub(r"[^A-Za-z0-9_-]+", "_", thumb_obj_folder)
                        zoom_rel = ensure_object_root_zoom_jpg(
                            thumb_obj_dir,
                            thumb_obj_folder,
                            safe_thumb_k,
                            target_real,
                            walk_root=root_disp,
                            max_dim=4096,
                            quality=95,
                            is_primary=True,
                        )
                        zoom_abs = (
                            os.path.join(root_disp, zoom_rel.replace("\\", os.sep).replace("/", os.sep))
                            if zoom_rel
                            else ""
                        )
                        created_rel = ensure_object_root_thumbnail(
                            thumb_obj_dir,
                            thumb_obj_folder,
                            safe_thumb_k,
                            zoom_abs or target_real,
                            walk_root=root_disp,
                            target_width=450,
                        )
                        if created_rel:
                            created_abs = os.path.join(root_disp, created_rel.replace("\\", os.sep).replace("/", os.sep))
                            if os.path.isfile(created_abs):
                                updated_cfg_thumb = False
                                for o in cfg.get("dso_objects", []):
                                    ok_names = {
                                        str(o.get("raw_folder_name") or "").strip().lower(),
                                        str(o.get("folder_name") or "").strip().lower(),
                                    }
                                    if thumb_obj_folder.lower() in ok_names or safe_thumb_k.lower() in ok_names:
                                        if o.get("thumbnail_path") != created_rel:
                                            o["thumbnail_path"] = created_rel
                                            updated_cfg_thumb = True
                                        if zoom_rel and o.get("zoom_image_path") != zoom_rel:
                                            o["zoom_image_path"] = zoom_rel
                                            updated_cfg_thumb = True
                                if updated_cfg_thumb:
                                    try:
                                        save_config(cfg)
                                    except Exception:
                                        pass
                                with open(created_abs, "rb") as fh:
                                    self._send_bytes(200, "image/jpeg", fh.read())
                                return

                    if full_mode and direct_mode:
                        if ext in (".xisf", ".xsif"):
                            png_bytes = decode_xisf_to_png_bytes(target_real, max_dim=2400, stretch_mode="linked")
                            if png_bytes:
                                self._send_bytes(200, "image/png", png_bytes)
                                return
                            self._send_json(415, {"error": "Unable to decode XISF image."})
                            return
                        if ext in (".tif", ".tiff"):
                            png_bytes = decode_tiff_to_png_bytes(target_real, full_mode=True)
                            if png_bytes:
                                self._send_bytes(200, "image/png", png_bytes)
                                return
                            fd_tmp, tmp_jpg = tempfile.mkstemp(prefix="astrohomesuite_direct_tif_", suffix=".jpg")
                            os.close(fd_tmp)
                            try:
                                if generate_high_quality_zoom_jpeg(target_real, tmp_jpg, max_dim=4096, quality=95) and os.path.isfile(tmp_jpg) and os.path.getsize(tmp_jpg) > 0:
                                    with open(tmp_jpg, "rb") as fh:
                                        self._send_bytes(200, "image/jpeg", fh.read())
                                    return
                            finally:
                                try:
                                    if os.path.exists(tmp_jpg):
                                        os.unlink(tmp_jpg)
                                except OSError:
                                    pass
                            self._send_json(415, {"error": "Unable to decode TIFF image."})
                            return
                        ctype = mimetypes.guess_type(target_real)[0] or "image/jpeg"
                        with open(target_real, "rb") as fh:
                            self._send_bytes(200, ctype, fh.read())
                        return

                    if full_mode:
                        # Zoom feature stores/loads high-quality .jpg inside <object>/_AstroHomeSuite_Data/
                        if not thumb_obj_dir and target_real:
                            rel_from_root = ""
                            try:
                                rel_from_root = os.path.relpath(os.path.abspath(to_display_path(target_real)), root_disp)
                            except Exception:
                                rel_from_root = ""
                            if rel_from_root and not rel_from_root.startswith("..") and os.sep in rel_from_root:
                                derived_folder = rel_from_root.split(os.sep, 1)[0].strip()
                                derived_dir = os.path.join(root_disp, derived_folder)
                                if os.path.isdir(derived_dir):
                                    thumb_obj_folder = derived_folder
                                    thumb_obj_dir = derived_dir

                        if thumb_obj_dir:
                            migrate_object_generated_files_to_auto_dir(thumb_obj_dir)

                        safe_zoom_k = re.sub(r"[^A-Za-z0-9_-]+", "_", thumb_obj_folder) if thumb_obj_folder else ""
                        matched_obj = None
                        if thumb_obj_folder:
                            for o in cfg.get("dso_objects", []):
                                ok_names = {
                                    str(o.get("raw_folder_name") or "").strip().lower(),
                                    str(o.get("folder_name") or "").strip().lower(),
                                }
                                if thumb_obj_folder.lower() in ok_names or (safe_zoom_k and safe_zoom_k.lower() in ok_names):
                                    matched_obj = o
                                    break

                        # If serving an existing dso_zoom_*.jpg, ensure it lives in _AstroHomeSuite_Data and verify primary source is not newer
                        if _is_zoom_filename(os.path.basename(target_real)) and thumb_obj_dir:
                            auto_zoom_p = find_object_root_zoom_jpg(
                                thumb_obj_dir, thumb_obj_folder, safe_zoom_k, auto_dir_only=True
                            )
                            if auto_zoom_p and os.path.isfile(auto_zoom_p):
                                target_real = auto_zoom_p
                            if matched_obj:
                                prim_src = ""
                                for cand_k in (matched_obj.get("master_image_path"), matched_obj.get("discovered_image_path"), matched_obj.get("image_file")):
                                    cs = str(cand_k or "").strip()
                                    if cs and not _is_zoom_filename(os.path.basename(cs)):
                                        p_abs = cs if os.path.isabs(cs) else os.path.join(root_disp, cs.replace("\\", os.sep).replace("/", os.sep))
                                        if os.path.isfile(p_abs):
                                            prim_src = p_abs
                                            break
                                if prim_src:
                                    ensured_rel = ensure_object_root_zoom_jpg(
                                        thumb_obj_dir,
                                        thumb_obj_folder,
                                        safe_zoom_k,
                                        prim_src,
                                        walk_root=root_disp,
                                        max_dim=4096,
                                        quality=95,
                                        is_primary=True,
                                    )
                                    if ensured_rel:
                                        ensured_abs = (
                                            ensured_rel
                                            if os.path.isabs(ensured_rel)
                                            else os.path.join(root_disp, ensured_rel.replace("\\", os.sep).replace("/", os.sep))
                                        )
                                        if os.path.isfile(ensured_abs):
                                            target_real = ensured_abs
                                            if matched_obj.get("zoom_image_path") != ensured_rel:
                                                matched_obj["zoom_image_path"] = ensured_rel
                                                try:
                                                    save_config(cfg)
                                                except Exception:
                                                    pass
                            if os.path.isfile(target_real):
                                with open(target_real, "rb") as fh:
                                    self._send_bytes(200, "image/jpeg", fh.read())
                                return

                        if ext in (".tif", ".tiff", ".jpg", ".jpeg", ".jfif", ".png", ".webp", ".bmp"):
                            zoom_dest_dir = thumb_obj_dir or os.path.dirname(target_real)
                            zoom_folder_k = thumb_obj_folder or os.path.basename(zoom_dest_dir)
                            zoom_safe_k = re.sub(r"[^A-Za-z0-9_-]+", "_", zoom_folder_k)
                            is_primary_img = True
                            if matched_obj:
                                prim_cands = []
                                for pk in (matched_obj.get("master_image_path"), matched_obj.get("discovered_image_path"), matched_obj.get("image_file")):
                                    ps = str(pk or "").strip()
                                    if ps:
                                        p_abs = ps if os.path.isabs(ps) else os.path.join(root_disp, ps.replace("\\", os.sep).replace("/", os.sep))
                                        prim_cands.append(os.path.normcase(os.path.abspath(to_display_path(p_abs))))
                                target_norm_case = os.path.normcase(os.path.abspath(to_display_path(target_real)))
                                if prim_cands and target_norm_case not in prim_cands:
                                    is_primary_img = False

                            created_zoom_rel = ensure_object_root_zoom_jpg(
                                zoom_dest_dir,
                                zoom_folder_k,
                                zoom_safe_k,
                                target_real,
                                walk_root=root_disp,
                                max_dim=4096,
                                quality=95,
                                is_primary=is_primary_img,
                            )
                            if created_zoom_rel:
                                created_zoom_abs = (
                                    created_zoom_rel
                                    if os.path.isabs(created_zoom_rel)
                                    else os.path.join(root_disp, created_zoom_rel.replace("\\", os.sep).replace("/", os.sep))
                                )
                                if os.path.isfile(created_zoom_abs):
                                    if is_primary_img and matched_obj and matched_obj.get("zoom_image_path") != created_zoom_rel:
                                        matched_obj["zoom_image_path"] = created_zoom_rel
                                        try:
                                            save_config(cfg)
                                        except Exception:
                                            pass
                                    with open(created_zoom_abs, "rb") as fh:
                                        self._send_bytes(200, "image/jpeg", fh.read())
                                    return
                            if ext in (".tif", ".tiff"):
                                self._send_json(415, {"error": "Unable to generate high-quality zoom JPEG from TIFF."})
                                return

                    if ext in (".tif", ".tiff"):
                        png_bytes = decode_tiff_to_png_bytes(target_real, full_mode=False)
                        if png_bytes:
                            self._send_bytes(200, "image/png", png_bytes)
                            return
                        self._send_json(415, {"error": "Unable to decode TIFF preview."})
                        return
                    ctype = mimetypes.guess_type(target_real)[0] or "image/jpeg"
                    with open(target_real, "rb") as fh:
                        self._send_bytes(200, ctype, fh.read())
                except Exception as exc:
                    self._send_json(500, {"error": str(exc)})
                return

            self._send_json(404, {"error": "Not found"})

        def do_POST(self) -> None:
            global LAST_HEARTBEAT, LAST_VIDEO_EXPORT_DIR
            parsed = urllib.parse.urlparse(self.path)
            query = urllib.parse.parse_qs(parsed.query)
            if not self._check_token(query):
                self._send_json(403, {"error": "Invalid or missing session token."})
                return

            LAST_HEARTBEAT = time.monotonic()

            if parsed.path == "/api/window-closed":
                self._send_json(200, {"shuttingDown": False})
                return

            if parsed.path == "/api/shutdown":
                schedule_shutdown(server_ref["server"], delay_sec=0.15)
                self._send_json(200, {"shuttingDown": True})
                return

            if parsed.path == "/api/motion/write-video-file":
                raw_target = (query.get("path", [""])[0] or "").strip()
                if not raw_target:
                    self._send_json(400, {"error": "Destination video path is required."})
                    return
                abs_target = os.path.abspath(raw_target)
                if abs_target not in ALLOWED_VIDEO_EXPORT_PATHS:
                    self._send_json(403, {"error": "Destination path must be selected via the Save As dialog."})
                    return
                try:
                    content_len = int(self.headers.get("Content-Length") or "0")
                except Exception:
                    content_len = 0
                if content_len <= 0:
                    self._send_json(400, {"error": "Video payload is empty."})
                    return
                parent_dir = os.path.dirname(abs_target)
                tmp_path = abs_target + ".part"
                written = 0
                try:
                    if parent_dir:
                        os.makedirs(parent_dir, exist_ok=True)
                    with open(tmp_path, "wb") as out_fh:
                        remaining = content_len
                        while remaining > 0:
                            chunk = self.rfile.read(min(262144, remaining))
                            if not chunk:
                                break
                            out_fh.write(chunk)
                            written += len(chunk)
                            remaining -= len(chunk)
                    os.replace(tmp_path, abs_target)
                    if parent_dir and os.path.isdir(parent_dir):
                        LAST_VIDEO_EXPORT_DIR = parent_dir
                    self._send_json(200, {
                        "ok": True,
                        "path": abs_target,
                        "filename": os.path.basename(abs_target),
                        "folder": parent_dir,
                        "sizeBytes": written,
                    })
                except Exception as exc:
                    try:
                        if os.path.exists(tmp_path):
                            os.remove(tmp_path)
                    except Exception:
                        pass
                    self._send_json(500, {"error": f"Failed to write rendered video: {exc}"})
                return

            body = self._read_json_body()

            if parsed.path == "/api/motion/pick-video-save-path":
                title = str(body.get("title") or "Save Rendered Video As")
                default_fn = str(body.get("defaultFilename") or "motion_video.webm")
                ext = re.sub(r"[^a-zA-Z0-9]", "", str(body.get("extension") or "webm")).lower() or "webm"
                init_dir = str(body.get("initialDir") or "")
                chosen = pick_windows_save_file(title, default_fn, init_dir, ext)
                if not chosen:
                    self._send_json(200, {"cancelled": True, "path": ""})
                    return
                if not os.path.splitext(chosen)[1]:
                    chosen = f"{chosen}.{ext}"
                abs_chosen = os.path.abspath(chosen)
                ALLOWED_VIDEO_EXPORT_PATHS.add(abs_chosen)
                parent_dir = os.path.dirname(abs_chosen)
                if parent_dir and os.path.isdir(parent_dir):
                    LAST_VIDEO_EXPORT_DIR = parent_dir
                self._send_json(200, {
                    "cancelled": False,
                    "path": abs_chosen,
                    "filename": os.path.basename(abs_chosen),
                    "folder": parent_dir,
                })
                return

            if parsed.path == "/api/browse-folder":
                chosen = pick_windows_folder(
                    str(body.get("title") or "Select Folder"),
                    str(body.get("initialPath") or ""),
                )
                self._send_json(200, {"path": chosen, "cancelled": not bool(chosen)})
                return

            if parsed.path == "/api/browse-file":
                chosen = pick_windows_file(
                    str(body.get("title") or "Select Application or File"),
                    str(body.get("initialPath") or ""),
                )
                self._send_json(200, {"path": chosen, "cancelled": not bool(chosen)})
                return

            if parsed.path == "/api/dso/xisf-inspect":
                cfg = load_config()
                resolved_p, st_code, err_txt = _resolve_xisf_disk_path(
                    cfg,
                    str(body.get("rel") or ""),
                    str(body.get("path") or ""),
                )
                if not resolved_p:
                    self._send_json(st_code, {"error": err_txt})
                    return
                info = inspect_xisf_file(resolved_p)
                if not info:
                    self._send_json(422, {"error": "Not a valid PixInsight XISF 1.0 file."})
                    return
                self._send_json(200, info)
                return

            if parsed.path in ("/api/open-explorer", "/api/dso/open-folder"):
                ok, detail = open_in_windows_explorer(str(body.get("path") or APP_DIR))
                self._send_json(200 if ok else 400, {"ok": ok, "detail": detail})
                return

            if parsed.path == "/api/motion/profiles/save":
                raw_name = str(body.get("name") or "").strip()
                if not raw_name:
                    self._send_json(400, {"error": "Profile name is required"})
                    return
                try:
                    res = save_motion_profile(
                        raw_name,
                        body.get("settings"),
                        str(body.get("previousFilename") or "").strip(),
                        body.get("inputFiles"),
                    )
                    self._send_json(200, res)
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            if parsed.path == "/api/motion/profiles/rename":
                old_fn = str(body.get("oldFilename") or "").strip()
                new_name = str(body.get("newName") or "").strip()
                if not old_fn or not new_name:
                    self._send_json(400, {"error": "Current filename and new profile name are required"})
                    return
                try:
                    res = rename_motion_profile(old_fn, new_name)
                    self._send_json(200, res)
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            if parsed.path == "/api/motion/profiles/delete":
                fname = str(body.get("filename") or "").strip()
                if not fname:
                    self._send_json(400, {"error": "Profile filename is required"})
                    return
                try:
                    res = delete_motion_profile(fname)
                    self._send_json(200, res)
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            if parsed.path == "/api/motion/profiles/browse-load":
                chosen = pick_windows_file(
                    "Load Motion Pictures Profile JSON",
                    APP_DIR,
                )
                if not chosen:
                    self._send_json(200, {"cancelled": True})
                    return
                try:
                    norm_p = normalize_win_path(chosen)
                    disp_p = os.path.abspath(to_display_path(chosen))
                    target_p = norm_p if os.path.isfile(norm_p) else (disp_p if os.path.isfile(disp_p) else "")
                    if not target_p or not target_p.lower().endswith(".json"):
                        self._send_json(400, {"error": "Please select a valid .json motion profile file."})
                        return
                    with open(target_p, "r", encoding="utf-8-sig") as fh:
                        parsed_prof = json.load(fh)
                    base_fn = os.path.basename(target_p)
                    fallback_name = re.sub(r"^motion_profile_", "", os.path.splitext(base_fn)[0]).replace("_", " ")
                    name = _motion_display_name(parsed_prof.get("name") if isinstance(parsed_prof, dict) else "", fallback_name or "Loaded Profile")
                    settings = _sanitize_profile_settings_dict(
                        parsed_prof.get("settings") if isinstance(parsed_prof, dict) and isinstance(parsed_prof.get("settings"), dict) else (parsed_prof if isinstance(parsed_prof, dict) else {})
                    )
                    input_files = _sanitize_profile_input_files(parsed_prof.get("inputFiles") if isinstance(parsed_prof, dict) else None)
                    res = save_motion_profile(name, settings, raw_input_files=input_files)
                    res["cancelled"] = False
                    self._send_json(200, res)
                except Exception as exc:
                    self._send_json(400, {"error": f"Could not load profile from disk: {exc}"})
                return

            if parsed.path == "/api/motion/recent-objects/save":
                if not str(body.get("name") or "").strip():
                    self._send_json(400, {"error": "Object name is required"})
                    return
                try:
                    res = save_motion_recent_object(body)
                    self._send_json(200, res)
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            if parsed.path == "/api/motion/recent-objects/touch":
                obj_id = str(body.get("id") or "").strip()
                if not obj_id:
                    self._send_json(400, {"error": "Object id is required"})
                    return
                try:
                    res = touch_motion_recent_object(obj_id)
                    self._send_json(200, res)
                except Exception as exc:
                    self._send_json(404, {"error": str(exc)})
                return

            if parsed.path == "/api/motion/recent-objects/delete":
                obj_id = str(body.get("id") or "").strip()
                if not obj_id:
                    self._send_json(400, {"error": "Object id is required"})
                    return
                try:
                    res = delete_motion_recent_object(obj_id)
                    self._send_json(200, res)
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            if parsed.path == "/api/motion/last-config":
                try:
                    res = save_motion_last_config(body if isinstance(body, dict) else {})
                    self._send_json(200, res)
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            if parsed.path == "/api/motion/movies/save":
                try:
                    if not isinstance(body, dict) or not str(body.get("name") or "").strip():
                        self._send_json(400, {"error": "Movie name is required"})
                        return
                    res = save_motion_movie(body)
                    self._send_json(200, res)
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            if parsed.path == "/api/motion/movies/rename":
                old_fn = str(body.get("oldFilename") or "").strip()
                new_name = str(body.get("newName") or "").strip()
                if not old_fn or not new_name:
                    self._send_json(400, {"error": "oldFilename and newName are required"})
                    return
                try:
                    res = rename_motion_movie(old_fn, new_name)
                    self._send_json(200, res)
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            if parsed.path == "/api/motion/movies/delete":
                fn = str(body.get("filename") or "").strip()
                if not fn:
                    self._send_json(400, {"error": "Movie filename is required"})
                    return
                try:
                    res = delete_motion_movie(fn)
                    self._send_json(200, res)
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            if parsed.path == "/api/desktop/state":
                cfg = load_config()
                normalize_desktop_config(cfg)
                desk = cfg["desktop"]
                pages = desk.get("desktops") or []
                req_active = str(body.get("activeDesktopId") or "").strip()
                if req_active and any(p.get("id") == req_active for p in pages):
                    desk["activeDesktopId"] = req_active
                active_page = get_active_desktop_page(desk)
                next_locked = bool(body["locked"]) if isinstance(body.get("locked"), bool) else (active_page.get("locked") if isinstance(active_page.get("locked"), bool) else True)
                if next_locked and isinstance(body.get("shortcuts"), list):
                    self._send_json(423, {"error": "Icons are locked. Unlock icons to make changes."})
                    return
                if "wallpaper" in body and str(body["wallpaper"]) in VALID_DESKTOP_WALLPAPERS:
                    active_page["wallpaper"] = str(body["wallpaper"])
                if "customWallpaperDataUrl" in body:
                    active_page["customWallpaperDataUrl"] = body.get("customWallpaperDataUrl")
                if "customWallpaperLabel" in body:
                    active_page["customWallpaperLabel"] = body.get("customWallpaperLabel")
                if "wallpaperOpacity" in body:
                    active_page["wallpaperOpacity"] = body.get("wallpaperOpacity")
                if "iconSize" in body and body["iconSize"] in ("compact", "standard", "large"):
                    active_page["iconSize"] = body["iconSize"]
                if "snapToGrid" in body:
                    active_page["snapToGrid"] = bool(body["snapToGrid"])
                if "showGridGuides" in body:
                    active_page["showGridGuides"] = bool(body["showGridGuides"])
                if isinstance(body.get("dockOpen"), bool):
                    desk["dockOpen"] = body["dockOpen"]
                if isinstance(body.get("notes"), str):
                    active_page["notes"] = body["notes"][:50000]
                active_page["locked"] = next_locked
                if isinstance(body.get("shortcuts"), list):
                    active_page["shortcuts"] = body["shortcuts"]
                normalize_desktop_config(cfg)
                save_config(cfg)
                self._send_json(200, {"desktop": cfg["desktop"], "config": cfg})
                return

            if parsed.path == "/api/sticky-notes":
                cfg = load_config()
                cfg["sticky_notes"] = sanitize_sticky_notes(body.get("stickyNotes"))
                save_config(cfg)
                self._send_json(200, {"stickyNotes": cfg["sticky_notes"], "config": cfg})
                return

            if parsed.path == "/api/ui/skin":
                cfg = load_config()
                cfg["app_skin"] = sanitize_app_skin(body.get("app_skin") or body.get("appSkin") or body.get("skin"))
                save_config(cfg)
                self._send_json(200, {"ok": True, "app_skin": cfg["app_skin"], "config": cfg})
                return

            if parsed.path == "/api/ui/left-menu-color":
                cfg = load_config()
                if "left_menu_color_mode" in body or "leftMenuColorMode" in body or "mode" in body:
                    cfg["left_menu_color_mode"] = sanitize_left_menu_color_mode(
                        body.get("left_menu_color_mode") or body.get("leftMenuColorMode") or body.get("mode")
                    )
                if "left_menu_single_color" in body or "leftMenuSingleColor" in body or "color" in body:
                    cfg["left_menu_single_color"] = sanitize_hex_color(
                        body.get("left_menu_single_color") or body.get("leftMenuSingleColor") or body.get("color"),
                        sanitize_hex_color(cfg.get("left_menu_single_color")),
                    )
                save_config(cfg)
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "left_menu_color_mode": cfg["left_menu_color_mode"],
                        "left_menu_single_color": cfg["left_menu_single_color"],
                        "config": cfg,
                    },
                )
                return

            if parsed.path == "/api/desktop/pages/create":
                cfg = load_config()
                normalize_desktop_config(cfg)
                desk = cfg["desktop"]
                pages = desk.get("desktops") or []
                active_page = get_active_desktop_page(desk)
                raw_name = str(body.get("name") or "").strip() or f"Desktop {len(pages) + 1}"
                copy_current = bool(body.get("copyFromCurrent"))
                now_iso = datetime.now().isoformat(timespec="seconds")
                copied_shortcuts = []
                if copy_current:
                    for idx, sc in enumerate(active_page.get("shortcuts") or []):
                        copied_shortcuts.append({
                            **sc,
                            "id": f"desk-{int(time.time() * 1000)}-{idx}-{secrets.randbelow(900) + 100}",
                            "createdAt": now_iso,
                            "updatedAt": now_iso,
                        })
                new_page = sanitize_desktop_page(
                    {
                        "id": f"desktop-{int(time.time() * 1000)}-{secrets.randbelow(900) + 100}",
                        "name": raw_name,
                        "wallpaper": body.get("wallpaper") or active_page.get("wallpaper") or "observatory_night",
                        "customWallpaperDataUrl": body.get("customWallpaperDataUrl") if "customWallpaperDataUrl" in body else active_page.get("customWallpaperDataUrl"),
                        "customWallpaperLabel": body.get("customWallpaperLabel") if "customWallpaperLabel" in body else active_page.get("customWallpaperLabel"),
                        "wallpaperOpacity": body.get("wallpaperOpacity") if "wallpaperOpacity" in body else active_page.get("wallpaperOpacity"),
                        "iconSize": active_page.get("iconSize") or "standard",
                        "snapToGrid": active_page.get("snapToGrid", True),
                        "showGridGuides": active_page.get("showGridGuides", False),
                        "locked": True,
                        "notes": active_page.get("notes", "") if copy_current else "",
                        "shortcuts": copied_shortcuts,
                    },
                    len(pages),
                )
                pages.append(new_page)
                desk["desktops"] = pages
                desk["activeDesktopId"] = new_page["id"]
                normalize_desktop_config(cfg)
                append_activity_log(cfg, "desktop", "info", f"Created desktop '{new_page['name']}'", "")
                save_config(cfg)
                self._send_json(201, {"page": new_page, "desktop": cfg["desktop"], "config": cfg})
                return

            if parsed.path == "/api/desktop/pages/rename":
                cfg = load_config()
                normalize_desktop_config(cfg)
                desk = cfg["desktop"]
                pages = desk.get("desktops") or []
                page_id = str(body.get("id") or "").strip()
                next_name = str(body.get("name") or "").strip()[:48]
                if not next_name:
                    self._send_json(400, {"error": "Desktop name is required."})
                    return
                target_page = next((p for p in pages if p.get("id") == page_id), None)
                if not target_page:
                    self._send_json(404, {"error": "Desktop not found."})
                    return
                target_page["name"] = next_name
                normalize_desktop_config(cfg)
                save_config(cfg)
                self._send_json(200, {"page": target_page, "desktop": cfg["desktop"], "config": cfg})
                return

            if parsed.path == "/api/desktop/pages/delete":
                cfg = load_config()
                normalize_desktop_config(cfg)
                desk = cfg["desktop"]
                pages = desk.get("desktops") or []
                if len(pages) <= 1:
                    self._send_json(400, {"error": "Cannot delete the last remaining desktop."})
                    return
                page_id = str(body.get("id") or "").strip()
                idx = next((i for i, p in enumerate(pages) if p.get("id") == page_id), -1)
                if idx < 0:
                    self._send_json(404, {"error": "Desktop not found."})
                    return
                removed_name = pages[idx].get("name", "Desktop")
                remaining = [p for p in pages if p.get("id") != page_id]
                desk["desktops"] = remaining
                if desk.get("activeDesktopId") == page_id:
                    desk["activeDesktopId"] = remaining[max(0, idx - 1)]["id"]
                normalize_desktop_config(cfg)
                append_activity_log(cfg, "desktop", "info", f"Deleted desktop '{removed_name}'", "")
                save_config(cfg)
                self._send_json(200, {"deleted": True, "desktop": cfg["desktop"], "config": cfg})
                return

            if parsed.path == "/api/desktop/shortcuts/move-desktop":
                cfg = load_config()
                normalize_desktop_config(cfg)
                desk = cfg["desktop"]
                pages = desk.get("desktops") or []
                active_page = get_active_desktop_page(desk)
                if active_page.get("locked", True):
                    self._send_json(423, {"error": "Icons are locked. Unlock icons to make changes."})
                    return
                target_id = str(body.get("id") or "").strip()
                target_desk_id = str(body.get("targetDesktopId") or "").strip()
                dest_page = next((p for p in pages if p.get("id") == target_desk_id), None)
                if not dest_page or dest_page.get("id") == active_page.get("id"):
                    self._send_json(400, {"error": "Invalid destination desktop."})
                    return
                src_list = active_page.get("shortcuts") or []
                idx = next((i for i, s in enumerate(src_list) if s.get("id") == target_id), -1)
                if idx < 0:
                    self._send_json(404, {"error": "Desktop shortcut not found."})
                    return
                moving = src_list.pop(idx)
                dest_list = dest_page.setdefault("shortcuts", [])
                occ = {(int(s.get("col", 0)), int(s.get("row", 0))) for s in dest_list}
                mc, mr = 0, 0
                found_slot = False
                for r in range(24):
                    for c in range(6):
                        if (c, r) not in occ:
                            mc, mr = c, r
                            found_slot = True
                            break
                    if found_slot:
                        break
                moving["col"] = mc
                moving["row"] = mr
                moving["updatedAt"] = datetime.now().isoformat(timespec="seconds")
                dest_list.append(moving)
                normalize_desktop_config(cfg)
                save_config(cfg)
                self._send_json(200, {"moved": True, "targetDesktopName": dest_page.get("name", "Desktop"), "desktop": cfg["desktop"], "config": cfg})
                return

            if parsed.path == "/api/desktop/shortcuts/create":
                cfg = load_config()
                normalize_desktop_config(cfg)
                desk = cfg["desktop"]
                active_page = get_active_desktop_page(desk)
                if active_page.get("locked", True):
                    self._send_json(423, {"error": "Icons are locked. Unlock icons to make changes."})
                    return
                existing = active_page.setdefault("shortcuts", [])
                occupied = {(int(s.get("col", 0)), int(s.get("row", 0))) for s in existing}
                next_col, next_row = 0, 0
                found_slot = False
                for r in range(14):
                    for c in range(6):
                        if (c, r) not in occupied:
                            next_col, next_row = c, r
                            found_slot = True
                            break
                    if found_slot:
                        break
                item = sanitize_desktop_shortcut(body, next_col, next_row)
                item["id"] = f"desk-{int(time.time() * 1000)}-{secrets.randbelow(9000) + 1000}"
                existing.append(item)
                normalize_desktop_config(cfg)
                append_activity_log(cfg, "desktop", "info", f"Added desktop shortcut '{item['name']}'", item.get("target", ""))
                save_config(cfg)
                self._send_json(201, {"shortcut": item, "desktop": cfg["desktop"], "config": cfg})
                return

            if parsed.path == "/api/desktop/shortcuts/update":
                cfg = load_config()
                normalize_desktop_config(cfg)
                desk = cfg["desktop"]
                active_page = get_active_desktop_page(desk)
                if active_page.get("locked", True):
                    self._send_json(423, {"error": "Icons are locked. Unlock icons to make changes."})
                    return
                target_id = str(body.get("id") or "").strip()
                shortcuts_list = active_page.setdefault("shortcuts", [])
                idx = next((i for i, s in enumerate(shortcuts_list) if s.get("id") == target_id), -1)
                if idx < 0:
                    self._send_json(404, {"error": "Desktop shortcut not found"})
                    return
                merged = {**shortcuts_list[idx], **body, "id": target_id, "updatedAt": datetime.now().isoformat(timespec="seconds")}
                updated = sanitize_desktop_shortcut(merged, int(shortcuts_list[idx].get("col", 0)), int(shortcuts_list[idx].get("row", 0)))
                shortcuts_list[idx] = updated
                normalize_desktop_config(cfg)
                save_config(cfg)
                self._send_json(200, {"shortcut": updated, "desktop": cfg["desktop"], "config": cfg})
                return

            if parsed.path == "/api/desktop/shortcuts/delete":
                cfg = load_config()
                normalize_desktop_config(cfg)
                desk = cfg["desktop"]
                active_page = get_active_desktop_page(desk)
                if active_page.get("locked", True):
                    self._send_json(423, {"error": "Icons are locked. Unlock icons to make changes."})
                    return
                target_id = str(body.get("id") or "").strip()
                before_len = len(active_page.get("shortcuts") or [])
                active_page["shortcuts"] = [s for s in (active_page.get("shortcuts") or []) if s.get("id") != target_id]
                if len(active_page["shortcuts"]) == before_len:
                    self._send_json(404, {"error": "Desktop shortcut not found"})
                    return
                normalize_desktop_config(cfg)
                save_config(cfg)
                self._send_json(200, {"desktop": cfg["desktop"], "config": cfg})
                return

            if parsed.path == "/api/desktop/shortcuts/batch-delete":
                cfg = load_config()
                normalize_desktop_config(cfg)
                desk = cfg["desktop"]
                active_page = get_active_desktop_page(desk)
                if active_page.get("locked", True):
                    self._send_json(423, {"error": "Icons are locked. Unlock icons to make changes."})
                    return
                raw_ids = body.get("ids") if isinstance(body.get("ids"), list) else []
                id_set = {str(x).strip() for x in raw_ids if str(x).strip()}
                if not id_set:
                    self._send_json(400, {"error": "No desktop shortcuts selected for deletion."})
                    return
                before_list = active_page.get("shortcuts") or []
                remaining = [s for s in before_list if s.get("id") not in id_set]
                deleted_count = len(before_list) - len(remaining)
                if deleted_count == 0:
                    self._send_json(404, {"error": "None of the selected desktop shortcuts were found."})
                    return
                active_page["shortcuts"] = remaining
                normalize_desktop_config(cfg)
                append_activity_log(cfg, "desktop", "info", f"Deleted {deleted_count} desktop shortcut(s)", active_page.get("name", "Desktop"))
                save_config(cfg)
                self._send_json(200, {"deletedCount": deleted_count, "desktop": cfg["desktop"], "config": cfg})
                return

            if parsed.path == "/api/desktop/shortcuts/batch-move-desktop":
                cfg = load_config()
                normalize_desktop_config(cfg)
                desk = cfg["desktop"]
                pages = desk.get("desktops") or []
                active_page = get_active_desktop_page(desk)
                if active_page.get("locked", True):
                    self._send_json(423, {"error": "Icons are locked. Unlock icons to make changes."})
                    return
                raw_ids = body.get("ids") if isinstance(body.get("ids"), list) else []
                id_set = {str(x).strip() for x in raw_ids if str(x).strip()}
                target_desk_id = str(body.get("targetDesktopId") or "").strip()
                dest_page = next((p for p in pages if p.get("id") == target_desk_id), None)
                if not dest_page or dest_page.get("id") == active_page.get("id"):
                    self._send_json(400, {"error": "Invalid destination desktop."})
                    return
                if not id_set:
                    self._send_json(400, {"error": "No desktop shortcuts selected to move."})
                    return
                src_list = active_page.get("shortcuts") or []
                moving_items = [s for s in src_list if s.get("id") in id_set]
                if not moving_items:
                    self._send_json(404, {"error": "None of the selected desktop shortcuts were found."})
                    return
                active_page["shortcuts"] = [s for s in src_list if s.get("id") not in id_set]
                dest_list = dest_page.setdefault("shortcuts", [])
                occ = {(int(s.get("col", 0)), int(s.get("row", 0))) for s in dest_list}
                now_iso = datetime.now().isoformat(timespec="seconds")
                for mv in moving_items:
                    mc, mr = 0, 0
                    found_slot = False
                    for r in range(40):
                        for c in range(6):
                            if (c, r) not in occ:
                                mc, mr = c, r
                                found_slot = True
                                break
                        if found_slot:
                            break
                    occ.add((mc, mr))
                    mv["col"] = mc
                    mv["row"] = mr
                    mv["updatedAt"] = now_iso
                    dest_list.append(mv)
                normalize_desktop_config(cfg)
                append_activity_log(cfg, "desktop", "info", f"Moved {len(moving_items)} desktop shortcut(s) to '{dest_page.get('name', 'Desktop')}'", "")
                save_config(cfg)
                self._send_json(200, {"movedCount": len(moving_items), "targetDesktopName": dest_page.get("name", "Desktop"), "desktop": cfg["desktop"], "config": cfg})
                return

            if parsed.path == "/api/desktop/shortcuts/launch":
                cfg = load_config()
                normalize_desktop_config(cfg)
                desk = cfg["desktop"]
                active_page = get_active_desktop_page(desk)
                target_id = str(body.get("id") or "").strip()
                target_item = next((s for s in (active_page.get("shortcuts") or []) if s.get("id") == target_id), None)
                if not target_item:
                    self._send_json(404, {"error": "Desktop shortcut not found"})
                    return
                target_item["launchCount"] = int(target_item.get("launchCount") or 0) + 1
                target_item["lastLaunchedAt"] = datetime.now().isoformat(timespec="seconds")
                launch_id = f"dl-{int(time.time() * 1000)}-{threading.get_ident()}"
                _set_desktop_launch_status(launch_id, "starting", str(target_item.get("name") or ""))
                launched_ok, host_msg = launch_desktop_shortcut_on_host(target_item, launch_id=launch_id)
                track_launch = bool(launched_ok and target_item.get("kind") != "internal_tab" and os.name == "nt")
                if not track_launch:
                    _set_desktop_launch_status(launch_id, "focused" if launched_ok else "error", host_msg)
                normalize_desktop_config(cfg)
                append_activity_log(cfg, "desktop", "info" if launched_ok else "warning", f"Launched '{target_item['name']}'", host_msg)
                save_config(cfg)
                self._send_json(200, {
                    "shortcut": target_item,
                    "desktop": cfg["desktop"],
                    "config": cfg,
                    "launchedOnHost": launched_ok,
                    "hostMessage": host_msg,
                    "launchId": launch_id,
                    "trackLaunch": track_launch,
                })
                return

            if parsed.path == "/api/desktop/resolve-drop":
                cfg = load_config()
                resolved_payload = resolve_dropped_desktop_item(body, cfg)
                self._send_json(200, resolved_payload)
                return

            if parsed.path == "/api/desktop/reset":
                cfg = load_config()
                normalize_desktop_config(cfg)
                desk = cfg["desktop"]
                active_page = get_active_desktop_page(desk)
                if active_page.get("locked", True):
                    self._send_json(423, {"error": "Icons are locked. Unlock icons to make changes."})
                    return
                defaults = default_desktop_config(str(cfg.get("dso_library_root") or "D:\\Images_Library_Root"))
                active_page["shortcuts"] = defaults["shortcuts"]
                active_page["wallpaper"] = defaults["wallpaper"]
                active_page.pop("customWallpaperDataUrl", None)
                active_page.pop("customWallpaperLabel", None)
                active_page["wallpaperOpacity"] = defaults["wallpaperOpacity"]
                active_page["iconSize"] = defaults["iconSize"]
                active_page["snapToGrid"] = defaults["snapToGrid"]
                active_page["showGridGuides"] = defaults["showGridGuides"]
                normalize_desktop_config(cfg)
                append_activity_log(cfg, "desktop", "info", f"Reset '{active_page.get('name', 'Desktop')}' shortcuts", "Restored default observatory desktop icons.")
                save_config(cfg)
                self._send_json(200, {"desktop": cfg["desktop"], "config": cfg})
                return

            if parsed.path == "/api/validate-path":
                raw = str(body.get("path") or "")
                ok, norm, warns = validate_windows_path(raw)
                is_gdrive = raw.strip().lower().startswith(("gdrive://", "google-drive://", "https://drive.google.com/"))
                self._send_json(
                    200,
                    {
                        "isValid": ok,
                        "normalized": norm,
                        "warnings": warns,
                        "exists": True if is_gdrive else dir_exists_safe(raw),
                        "charLength": len(raw.strip()),
                    },
                )
                return

            if parsed.path == "/api/backup/jobs":
                cfg = load_config()
                src = str(body.get("source_path") or "").strip()
                dst = str(body.get("destination_path") or "").strip()
                dtype = str(body.get("destination_type") or "local_directory")
                raw_excl = body.get("exclude_patterns")
                if isinstance(raw_excl, str):
                    excl = [s.strip() for s in raw_excl.split(",") if s.strip()]
                elif isinstance(raw_excl, list):
                    excl = [str(s).strip() for s in raw_excl if str(s).strip()]
                else:
                    excl = ["*.tmp", "Thumbs.db", "desktop.ini"]
                stype = str(body.get("source_type") or "local_directory").strip() or "local_directory"
                new_job = {
                    "id": f"job-{int(time.time() * 1000)}",
                    "name": str(body.get("name") or "New Backup Profile").strip(),
                    "source_path": src,
                    "source_type": stype,
                    "destination_path": dst,
                    "destination_type": dtype,
                    "mode": "incremental_archive",
                    "mtime_tolerance_sec": float(body.get("mtime_tolerance_sec") or 2.0),
                    "exclude_patterns": excl,
                    "preserve_archive_days": 30,
                    "status": "idle",
                    "last_run_at": None,
                    "last_run": None,
                    "snapshots": [],
                    "errors": [],
                    "blacklist": [],
                }
                cfg.setdefault("backup_jobs", []).insert(0, new_job)
                prev_last = cfg.get("last_backup_paths") or {}
                by_type = dict(prev_last.get("by_type") or {})
                if dst:
                    by_type[dtype] = dst
                cfg["last_backup_paths"] = {
                    **prev_last,
                    "source_path": src,
                    "source_type": stype,
                    "destination_path": dst,
                    "destination_type": dtype,
                    "selected_job_id": new_job["id"],
                    "by_type": by_type,
                }
                append_activity_log(cfg, "backup", "info", f"Created backup profile '{new_job['name']}'", f"{src} -> {dst}")
                save_config(cfg)
                self._send_json(201, {"job": new_job, "config": cfg})
                return

            def _recompute_job_failure_state(target_job: dict[str, Any]) -> None:
                bl_set = {
                    str(x or "").strip().replace("\\", "/").lower()
                    for x in (target_job.get("blacklist") or [])
                    if str(x or "").strip()
                }
                if bl_set and isinstance(target_job.get("errors"), list):
                    target_job["errors"] = [
                        er_item
                        for er_item in target_job.get("errors") or []
                        if str(er_item.get("sourcePath") or "").strip().replace("\\", "/").lower() not in bl_set
                    ]
                active_unresolved = 0
                for er_item in target_job.get("errors") or []:
                    sp_n = str(er_item.get("sourcePath") or "").strip().replace("\\", "/").lower()
                    if sp_n and sp_n in bl_set:
                        continue
                    if not er_item.get("resolved"):
                        active_unresolved += 1
                if isinstance(target_job.get("last_run"), dict):
                    target_job["last_run"]["files_failed"] = active_unresolved
                if active_unresolved == 0 and target_job.get("status") == "completed_with_errors":
                    target_job["status"] = "completed"

            if parsed.path == "/api/backup/jobs/update":
                job_id = str(body.get("id") or "")
                cfg = load_config()
                updated = None
                for job in cfg.get("backup_jobs", []):
                    if job.get("id") == job_id:
                        if "name" in body and body["name"] is not None:
                            trimmed_name = str(body["name"]).strip()
                            if not trimmed_name:
                                self._send_json(400, {"error": "Profile name cannot be empty"})
                                return
                            job["name"] = trimmed_name
                        for k in ("source_path", "source_type", "destination_path", "destination_type", "mode"):
                            if k in body and body[k] is not None:
                                job[k] = str(body[k]).strip()
                        if "mtime_tolerance_sec" in body and body["mtime_tolerance_sec"] not in (None, ""):
                            job["mtime_tolerance_sec"] = float(body["mtime_tolerance_sec"])
                        if isinstance(body.get("blacklist"), list):
                            job["blacklist"] = [str(p).strip() for p in body["blacklist"] if str(p).strip()]
                            _recompute_job_failure_state(job)
                        updated = job
                        prev_last = cfg.get("last_backup_paths") or {}
                        by_type = dict(prev_last.get("by_type") or {})
                        cur_dtype = job.get("destination_type", "local_directory")
                        if job.get("destination_path"):
                            by_type[cur_dtype] = job["destination_path"]
                        cfg["last_backup_paths"] = {
                            **prev_last,
                            "source_path": job.get("source_path", ""),
                            "source_type": job.get("source_type", "local_directory"),
                            "destination_path": job.get("destination_path", ""),
                            "destination_type": cur_dtype,
                            "selected_job_id": job_id,
                            "by_type": by_type,
                        }
                        break
                if not updated:
                    self._send_json(404, {"error": "Backup profile not found"})
                    return
                save_config(cfg)
                self._send_json(200, {"job": updated, "config": cfg})
                return

            if parsed.path == "/api/backup/jobs/delete":
                job_id = str(body.get("id") or "")
                cfg = load_config()
                jobs = cfg.get("backup_jobs", [])
                cfg["backup_jobs"] = [j for j in jobs if j.get("id") != job_id]
                save_config(cfg)
                self._send_json(200, {"config": cfg})
                return

            if parsed.path == "/api/backup/jobs/resolve-error":
                job_id = str(body.get("job_id") or "")
                err_id = str(body.get("error_id") or "")
                cfg = load_config()
                for job in cfg.get("backup_jobs", []):
                    if job.get("id") == job_id:
                        for err in job.get("errors") or []:
                            if err.get("id") == err_id:
                                err["resolved"] = True
                        _recompute_job_failure_state(job)
                save_config(cfg)
                self._send_json(200, {"config": cfg})
                return

            if parsed.path == "/api/backup/jobs/blacklist-error":
                job_id = str(body.get("job_id") or "")
                src_p = str(body.get("source_path") or "").strip()
                err_id = str(body.get("error_id") or "")
                cfg = load_config()
                for job in cfg.get("backup_jobs", []):
                    if job.get("id") == job_id:
                        bl = job.setdefault("blacklist", [])
                        norm_target = src_p.replace("\\", "/").lower()
                        if src_p and not any(str(x).strip().replace("\\", "/").lower() == norm_target for x in bl):
                            bl.append(src_p)
                        job["errors"] = [
                            err
                            for err in (job.get("errors") or [])
                            if not (
                                (err_id and err.get("id") == err_id)
                                or (
                                    norm_target
                                    and str(err.get("sourcePath") or "").strip().replace("\\", "/").lower() == norm_target
                                )
                            )
                        ]
                        _recompute_job_failure_state(job)
                        if src_p:
                            append_activity_log(cfg, "backup", "info", f"Blacklisted file on '{job.get('name', job_id)}'", src_p)
                        break
                save_config(cfg)
                self._send_json(200, {"config": cfg})
                return

            if parsed.path == "/api/backup/jobs/unblacklist-error":
                job_id = str(body.get("job_id") or "")
                src_p = str(body.get("source_path") or "").strip()
                cfg = load_config()
                norm_target = src_p.replace("\\", "/").lower()
                for job in cfg.get("backup_jobs", []):
                    if job.get("id") == job_id:
                        job["blacklist"] = [
                            x for x in (job.get("blacklist") or [])
                            if str(x).strip().replace("\\", "/").lower() != norm_target
                        ]
                        _recompute_job_failure_state(job)
                        break
                save_config(cfg)
                self._send_json(200, {"config": cfg})
                return

            if parsed.path == "/api/backup/remember":
                cfg = load_config()
                prev_last = cfg.get("last_backup_paths") or {}
                by_type = dict(prev_last.get("by_type") or {})
                if isinstance(body.get("by_type"), dict):
                    by_type.update({str(k): str(v) for k, v in body["by_type"].items() if v})
                dtype_r = str(body.get("destination_type") or prev_last.get("destination_type") or "local_directory")
                dst_r = str(body.get("destination_path") or "").strip()
                if dst_r:
                    by_type[dtype_r] = dst_r
                cfg["last_backup_paths"] = {
                    **prev_last,
                    **{k: v for k, v in body.items() if k in ("source_path", "destination_path", "destination_type", "selected_job_id")},
                    "by_type": by_type,
                }
                save_config(cfg)
                self._send_json(200, {"ok": True})
                return

            if parsed.path == "/api/backup/cancel":
                BACKUP_CANCEL_EVENT.set()
                with BACKUP_PROGRESS_LOCK:
                    BACKUP_PROGRESS["cancelling"] = True
                    BACKUP_PROGRESS["phase"] = "Cancelling backup cleanly..."
                    BACKUP_PROGRESS["remainingSec"] = None
                    snap = dict(BACKUP_PROGRESS)
                self._send_json(200, {"ok": True, "cancelling": True, "progress": snap})
                return

            if parsed.path == "/api/backup/check-dirs":
                cfg = load_config()
                raw_jobs = body.get("jobs")
                jobs_to_check: list[dict[str, Any]] = []
                if isinstance(raw_jobs, list) and len(raw_jobs) > 0:
                    for item in raw_jobs:
                        if not isinstance(item, dict):
                            continue
                        jid = str(item.get("id") or "")
                        matched = next((j for j in cfg.get("backup_jobs", []) if j.get("id") == jid), None) or {}
                        jobs_to_check.append(
                            {
                                "id": jid,
                                "name": str(item.get("name") or matched.get("name") or "Backup Profile"),
                                "mode": str(item.get("mode") or matched.get("mode") or "incremental_archive"),
                                "source_path": str(item.get("source_path") if item.get("source_path") is not None else matched.get("source_path") or "").strip(),
                                "destination_path": str(item.get("destination_path") if item.get("destination_path") is not None else matched.get("destination_path") or "").strip(),
                            }
                        )
                else:
                    jid = str(body.get("id") or "")
                    matched = next((j for j in cfg.get("backup_jobs", []) if j.get("id") == jid), None) or {}
                    jobs_to_check.append(
                        {
                            "id": jid,
                            "name": str(body.get("name") or matched.get("name") or "Backup Profile"),
                            "mode": str(body.get("mode") or matched.get("mode") or "incremental_archive"),
                            "source_path": str(body.get("source_path") if body.get("source_path") is not None else matched.get("source_path") or "").strip(),
                            "destination_path": str(body.get("destination_path") if body.get("destination_path") is not None else matched.get("destination_path") or "").strip(),
                        }
                    )
                self._send_json(200, check_backup_jobs_directories(jobs_to_check))
                return

            if parsed.path == "/api/backup/run":
                job_id = str(body.get("id") or "")
                dry_run = bool(body.get("dry_run", True))
                mode_override = body.get("mode")
                cfg = load_config()
                job = next((j for j in cfg.get("backup_jobs", []) if j.get("id") == job_id), None)
                if not job:
                    self._send_json(404, {"error": "Backup profile not found"})
                    return

                src_path = str(body.get("source_path") or job.get("source_path") or "").strip()
                dst_path = str(body.get("destination_path") or job.get("destination_path") or "").strip()
                if dst_path.lower().startswith(("gdrive://", "google-drive://", "https://drive.google.com/")):
                    self._send_json(
                        400,
                        {
                            "error": "Cloud Google Drive URIs (gdrive://) sync from the AstroHome Suite (AHS) Web Console or via Google Drive for Desktop mount (e.g. G:\\My Drive\\...)."
                        },
                    )
                    return

                mode = mode_override or job.get("mode") or "incremental_archive"
                dir_check = check_backup_jobs_directories(
                    [
                        {
                            "id": job_id,
                            "name": str(job.get("name") or "Backup Profile"),
                            "mode": mode,
                            "source_path": src_path,
                            "destination_path": dst_path,
                        }
                    ]
                )
                if not dir_check["ok"]:
                    cancel_msg = str(dir_check["message"])
                    cancel_iso = datetime.now().isoformat(timespec="seconds")
                    cancel_entry = {
                        "id": f"hist-{int(time.time() * 1000)}",
                        "job_id": str(job.get("id") or ""),
                        "job_name": str(job.get("name") or "Backup Profile"),
                        "timestamp": cancel_iso,
                        "mode": mode,
                        "dry_run": bool(dry_run),
                        "cancelled": True,
                        "source_path": src_path,
                        "source_type": str(job.get("source_type") or "local_directory"),
                        "destination_path": dst_path,
                        "destination_type": str(job.get("destination_type") or "local_directory"),
                        "status": "cancelled",
                        "files_scanned": 0,
                        "files_copied": 0,
                        "files_skipped": 0,
                        "files_archived": 0,
                        "files_failed": 0,
                        "bytes_transferred": 0,
                        "duration_seconds": 0.0,
                        "throughput_mbps": 0.0,
                        "note": cancel_msg,
                        "error_messages": [m["reason"] for m in dir_check["missing"]],
                    }
                    append_backup_history_entry(cfg, cancel_entry)
                    append_activity_log(
                        cfg,
                        "backup",
                        "warning",
                        f"Cancelled {'Dry Run' if dry_run else ('Restore' if mode == 'restore_from_archive' else 'Backup')}: {job.get('name')}",
                        cancel_msg,
                    )
                    save_config(cfg)
                    self._send_json(
                        200,
                        {
                            "cancelled": True,
                            "missingDirectories": dir_check["missing"],
                            "message": cancel_msg,
                            "error": cancel_msg,
                            "historyEntry": cancel_entry,
                            "config": cfg,
                        },
                    )
                    return

                BACKUP_CANCEL_EVENT.clear()
                with BACKUP_PROGRESS_LOCK:
                    BACKUP_PROGRESS.update({
                        "active": True,
                        "cancelling": False,
                        "phase": "Preparing backup pipeline...",
                        "currentFile": "",
                        "filesDone": 0,
                        "filesTotal": 0,
                        "bytesDone": 0,
                        "bytesTotal": 0,
                        "pct": 2.0,
                        "elapsedSec": 0.0,
                        "remainingSec": None,
                        "throughputMbps": 0.0,
                    })

                def _on_backup_detail(info: dict[str, Any]) -> None:
                    with BACKUP_PROGRESS_LOCK:
                        BACKUP_PROGRESS.update({
                            "active": True,
                            "cancelling": BACKUP_CANCEL_EVENT.is_set(),
                            "phase": info.get("phase") or BACKUP_PROGRESS.get("phase", ""),
                            "currentFile": info.get("currentFile", ""),
                            "filesDone": int(info.get("filesDone", 0) or 0),
                            "filesTotal": int(info.get("filesTotal", 0) or 0),
                            "bytesDone": int(info.get("bytesDone", 0) or 0),
                            "bytesTotal": int(info.get("bytesTotal", 0) or 0),
                            "pct": float(info.get("pct", 0.0) or 0.0),
                            "elapsedSec": float(info.get("elapsedSec", 0.0) or 0.0),
                            "remainingSec": info.get("remainingSec"),
                            "throughputMbps": float(info.get("throughputMbps", 0.0) or 0.0),
                        })

                try:
                    with TASK_LOCK:
                        engine = IncrementalSyncEngine(
                            mtime_tolerance_sec=float(job.get("mtime_tolerance_sec", 2.0)),
                            exclude_patterns=job.get("exclude_patterns", []),
                            blacklist=job.get("blacklist", []),
                            cancel_event=BACKUP_CANCEL_EVENT,
                            progress_detail_callback=_on_backup_detail,
                        )
                        try:
                            if mode == "restore_from_archive":
                                stats = engine.restore_from_backup(backup_dir=dst_path, restore_target_dir=src_path, dry_run=dry_run)
                            else:
                                stats = engine.sync_incremental(source_dir=src_path, dest_dir=dst_path, dry_run=dry_run)
                        except (FileNotFoundError, OSError, ValueError) as exc:
                            fail_iso = datetime.now().isoformat(timespec="seconds")
                            fail_entry = {
                                "id": f"hist-{int(time.time() * 1000)}",
                                "job_id": str(job.get("id") or ""),
                                "job_name": str(job.get("name") or "Backup Profile"),
                                "timestamp": fail_iso,
                                "mode": mode,
                                "dry_run": bool(dry_run),
                                "cancelled": False,
                                "source_path": src_path,
                                "source_type": str(job.get("source_type") or "local_directory"),
                                "destination_path": dst_path,
                                "destination_type": str(job.get("destination_type") or "local_directory"),
                                "status": "failed",
                                "files_scanned": 0,
                                "files_copied": 0,
                                "files_skipped": 0,
                                "files_archived": 0,
                                "files_failed": 1,
                                "bytes_transferred": 0,
                                "duration_seconds": 0.0,
                                "throughput_mbps": 0.0,
                                "note": str(exc),
                                "error_messages": [str(exc)],
                            }
                            append_backup_history_entry(cfg, fail_entry)
                            append_activity_log(
                                cfg,
                                "backup",
                                "error",
                                f"Failed {'Dry Run' if dry_run else ('Restore' if mode == 'restore_from_archive' else 'Backup')}: {job.get('name')}",
                                str(exc),
                            )
                            save_config(cfg)
                            self._send_json(400, {"error": str(exc), "historyEntry": fail_entry, "config": cfg})
                            return
                finally:
                    with BACKUP_PROGRESS_LOCK:
                        BACKUP_PROGRESS["active"] = False
                        BACKUP_PROGRESS["cancelling"] = False

                throughput = round((stats.bytes_transferred / (1024 * 1024)) / max(stats.duration_seconds, 0.05), 2)
                now_iso = datetime.now().isoformat(timespec="seconds")

                bl = job.setdefault("blacklist", [])
                bl_norm = {str(x).strip().replace("\\", "/").lower() for x in bl if str(x).strip()}
                for auto_p in getattr(engine, "auto_blacklisted", []) or []:
                    ap = str(auto_p or "").strip()
                    ap_norm = ap.replace("\\", "/").lower()
                    if ap and ap_norm not in bl_norm:
                        bl.append(ap)
                        bl_norm.add(ap_norm)

                non_bl_errors = []
                for e in engine.errors:
                    src_disp = str(e.source_path or "").strip()
                    src_norm = src_disp.replace("\\", "/").lower()
                    is_missing_restore = (
                        mode == "restore_from_archive"
                        and (
                            e.error_type == "FileNotFoundError"
                            or e.winerror in (2, 3)
                            or "ENOENT" in str(e.message)
                            or "cannot find the file" in str(e.message).lower()
                        )
                    )
                    if is_missing_restore:
                        if src_disp and src_norm not in bl_norm:
                            bl.append(src_disp)
                            bl_norm.add(src_norm)
                        continue
                    if src_norm and src_norm in bl_norm:
                        continue
                    non_bl_errors.append(e)

                effective_failed = len(non_bl_errors)
                was_cancelled = bool(getattr(stats, "cancelled", False))
                run_id = f"run-{int(time.time() * 1000)}"
                stats_dict = {
                    "id": run_id,
                    "timestamp": now_iso,
                    "mode": stats.mode,
                    "dry_run": stats.dry_run,
                    "cancelled": was_cancelled,
                    "files_scanned": stats.files_scanned,
                    "files_copied": stats.files_copied,
                    "files_skipped": stats.files_skipped,
                    "files_archived": stats.files_archived,
                    "files_failed": effective_failed,
                    "bytes_transferred": stats.bytes_transferred,
                    "bytes_total": getattr(stats, "bytes_total", 0),
                    "duration_seconds": stats.duration_seconds,
                    "throughput_mbps": throughput,
                    "archive_folder": stats.archive_folder,
                    "error_log_csv": stats.error_log_csv if effective_failed > 0 else "",
                }
                error_summaries = [
                    f"{('WinError ' + str(e.winerror)) if e.winerror is not None else e.error_type}: {e.message}"
                    for e in non_bl_errors[:10]
                ]
                hist_id = f"hist-{run_id}"
                affected_list = list(getattr(stats, "affected_files", None) or [])
                affected_total = len(affected_list)
                affected_mod_cnt = sum(1 for item in affected_list if item.get("status") == "modified")
                affected_new_cnt = affected_total - affected_mod_cnt
                save_history_affected_files(hist_id, affected_list)

                history_entry = {
                    "id": hist_id,
                    "job_id": str(job.get("id") or ""),
                    "job_name": str(job.get("name") or "Backup Profile"),
                    "timestamp": now_iso,
                    "mode": stats.mode,
                    "dry_run": bool(stats.dry_run),
                    "cancelled": was_cancelled,
                    "source_path": src_path,
                    "source_type": str(job.get("source_type") or "local_directory"),
                    "destination_path": dst_path,
                    "destination_type": str(job.get("destination_type") or "local_directory"),
                    "status": "cancelled" if was_cancelled else ("errors" if effective_failed > 0 else "ok"),
                    "files_scanned": int(stats.files_scanned),
                    "files_copied": int(stats.files_copied),
                    "files_skipped": int(stats.files_skipped),
                    "files_archived": int(stats.files_archived),
                    "files_failed": int(effective_failed),
                    "bytes_transferred": int(stats.bytes_transferred),
                    "duration_seconds": float(stats.duration_seconds),
                    "throughput_mbps": float(throughput),
                    "affected_files_count": affected_total,
                    "affected_new_count": affected_new_cnt,
                    "affected_modified_count": affected_mod_cnt,
                    **({"affected_files": affected_list[:150]} if affected_list else {}),
                    "note": (
                        "Cancelled by user."
                        if was_cancelled
                        else (
                            f"{effective_failed} file error(s) detected during run."
                            if effective_failed > 0
                            else ("Dry-run diff completed with zero errors." if dry_run else "Completed with zero errors.")
                        )
                    ),
                    **({"error_messages": error_summaries} if error_summaries else {}),
                }
                append_backup_history_entry(cfg, history_entry)
                mod_entries = _build_mod_log_entries_from_run(history_entry, affected_list, non_bl_errors[:100])
                append_backup_modification_logs(mod_entries, cfg)

                if was_cancelled:
                    append_activity_log(
                        cfg,
                        "backup",
                        "warning",
                        f"Cancelled {'Restore' if mode == 'restore_from_archive' else 'Backup'}: {job.get('name')}",
                        f"Cancelled by user after scanning {stats.files_scanned} and copying {stats.files_copied} file(s) in {stats.duration_seconds}s.",
                    )
                    save_config(cfg)
                    self._send_json(
                        200,
                        {
                            "cancelled": True,
                            "stats": stats_dict,
                            "historyEntry": history_entry,
                            "errors": [vars(e) for e in non_bl_errors[:100]],
                            "config": cfg,
                        },
                    )
                    return

                if not dry_run:
                    job["last_run_at"] = now_iso
                    job["last_run"] = stats_dict
                    job["status"] = "completed_with_errors" if effective_failed > 0 else "completed"
                    if stats.files_archived > 0 and stats.archive_folder:
                        snaps = job.setdefault("snapshots", [])
                        snaps.insert(
                            0,
                            {
                                "id": f"snap-{int(time.time() * 1000)}",
                                "timestamp": now_iso,
                                "folderName": stats.archive_folder,
                                "fileCount": stats.files_archived,
                                "totalBytes": 0,
                                "reason": "overwritten",
                            },
                        )
                        del snaps[30:]
                    if bl_norm and isinstance(job.get("errors"), list):
                        job["errors"] = [
                            er_item
                            for er_item in job.get("errors") or []
                            if str(er_item.get("sourcePath") or "").strip().replace("\\", "/").lower() not in bl_norm
                        ]
                    if non_bl_errors:
                        errs = job.setdefault("errors", [])
                        for idx, e in enumerate(non_bl_errors[:50]):
                            errs.insert(
                                0,
                                {
                                    "id": f"err-{int(time.time() * 1000)}-{idx}",
                                    "timestamp": e.timestamp,
                                    "sourcePath": e.source_path,
                                    "destPath": e.dest_path,
                                    "operation": e.operation,
                                    "errorCode": f"WinError {e.winerror}" if e.winerror is not None else e.error_type,
                                    "message": e.message,
                                    "resolved": False,
                                },
                            )
                        del errs[100:]
                append_activity_log(
                    cfg,
                    "backup",
                    "warning" if effective_failed > 0 else "info",
                    f"{'Dry Run' if dry_run else ('Restore' if mode == 'restore_from_archive' else 'Incremental sync')}: {job.get('name')}",
                    f"Scanned {stats.files_scanned}, copied {stats.files_copied}, skipped {stats.files_skipped}, archived {stats.files_archived} ({throughput} MiB/s).",
                )
                save_config(cfg)

                self._send_json(
                    200,
                    {
                        "cancelled": False,
                        "stats": stats_dict,
                        "historyEntry": history_entry,
                        "errors": [vars(e) for e in non_bl_errors[:100]],
                        "config": cfg,
                    },
                )
                return

            if parsed.path == "/api/backup/history/delete":
                entry_id = str(body.get("id") or "")
                cfg = load_config()
                hist = ensure_backup_history(cfg)
                cfg["backup_history"] = [h for h in hist if str(h.get("id") or "") != entry_id]
                delete_history_affected_files(entry_id)
                save_config(cfg)
                self._send_json(200, {"ok": True, "config": cfg})
                return

            if parsed.path == "/api/backup/history/clear":
                cfg = load_config()
                cfg["backup_history"] = []
                clear_all_history_affected_files()
                save_config(cfg)
                self._send_json(200, {"ok": True, "config": cfg})
                return

            if parsed.path == "/api/backup/logs/delete":
                entry_id = str(body.get("id") or "")
                cfg = load_config()
                logs = [x for x in load_backup_modification_logs(cfg) if str(x.get("id") or "") != entry_id]
                save_backup_modification_logs(logs)
                self._send_json(200, {"ok": True, "logs": logs})
                return

            if parsed.path == "/api/backup/logs/clear":
                save_backup_modification_logs([])
                self._send_json(200, {"ok": True, "logs": []})
                return

            if parsed.path == "/api/wbpp/analyze":
                cfg = load_config()
                wbpp = cfg.setdefault("wbpp_config", {})
                for k in ("asiair_source_root", "wbpp_output_root", "operation_mode", "default_object_override"):
                    if k in body and body[k] is not None:
                        wbpp[k] = str(body[k])
                if isinstance(body.get("sample_files"), list):
                    wbpp["sample_files"] = body["sample_files"]
                save_config(cfg)
                try:
                    source_exists, warn, report = analyze_wbpp_workspace(cfg)
                    self._send_json(
                        200,
                        {
                            "config": cfg,
                            "sourceExists": source_exists,
                            "warning": warn,
                            "report": report,
                        },
                    )
                except (FileNotFoundError, OSError, ValueError) as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            if parsed.path == "/api/wbpp/execute":
                dry_run = bool(body.get("dry_run", True))
                cfg = load_config()
                wbpp = cfg.get("wbpp_config", {})
                src = wbpp.get("asiair_source_root", "")
                out = wbpp.get("wbpp_output_root", "")
                if not path_exists_safe(src):
                    _, _, report = analyze_wbpp_workspace(cfg)
                    summary = {"total": report["totalFiles"], "processed": report["totalFiles"], "skipped": 0, "failed": 0}
                    if not dry_run:
                        self._send_json(400, {"error": f"ASIAIR source folder not found on this PC: {src}"})
                        return
                    self._send_json(200, {"dry_run": True, "result": summary, "config": cfg})
                    return
                try:
                    with TASK_LOCK:
                        plan = build_wbpp_plan(
                            asiair_source_root=src,
                            wbpp_output_root=out,
                            default_object_override=wbpp.get("default_object_override", ""),
                            map_bias_to_darkflat=wbpp.get("map_bias_to_darkflat", True),
                        )
                        result = execute_wbpp_plan(plan, operation_mode=wbpp.get("operation_mode", "copy_preserve"), dry_run=dry_run)
                    if not dry_run:
                        wbpp["last_organized_at"] = datetime.now().isoformat(timespec="seconds")
                        append_activity_log(
                            cfg,
                            "wbpp",
                            "warning" if result.get("failed", 0) > 0 else "info",
                            "Executed WBPP directory rebuild",
                            f"Processed {result.get('processed', 0)}, skipped {result.get('skipped', 0)}, failed {result.get('failed', 0)} frames into {out}.",
                        )
                        save_config(cfg)
                    self._send_json(200, {"dry_run": dry_run, "result": result, "config": cfg})
                except (FileNotFoundError, OSError, ValueError) as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            if parsed.path == "/api/config/initial-setup":
                cfg = load_config()
                src = str(body.get("backup_source_path") or "").strip()
                stype = str(body.get("backup_source_type") or "local_directory").strip() or "local_directory"
                dst = str(body.get("backup_destination_path") or "").strip()
                dtype = str(body.get("backup_destination_type") or "local_directory").strip() or "local_directory"
                prof_name = str(body.get("backup_profile_name") or "Primary Astrophotography Backup").strip() or "Primary Astrophotography Backup"
                dso_root = str(body.get("dso_library_root") or "").strip()
                dso_root_type = str(body.get("dso_library_root_type") or "local_directory").strip() or "local_directory"

                if src:
                    cfg["default_backup_source"] = src
                cfg["default_backup_source_type"] = stype
                if dst:
                    cfg["default_backup_destination"] = dst
                cfg["default_backup_destination_type"] = dtype
                if dso_root:
                    upsert_dso_root(cfg, dso_root, dso_root_type, activate=True)
                else:
                    cfg["dso_library_root_type"] = dso_root_type
                    normalize_dso_roots(cfg)
                cfg["initial_config_completed"] = True
                if "maximize_on_startup" in body:
                    cfg["maximize_on_startup"] = bool(body.get("maximize_on_startup"))
                if "app_skin" in body or "appSkin" in body:
                    cfg["app_skin"] = sanitize_app_skin(body.get("app_skin") or body.get("appSkin"))
                if "left_menu_color_mode" in body or "leftMenuColorMode" in body:
                    cfg["left_menu_color_mode"] = sanitize_left_menu_color_mode(
                        body.get("left_menu_color_mode") or body.get("leftMenuColorMode")
                    )
                if "left_menu_single_color" in body or "leftMenuSingleColor" in body:
                    cfg["left_menu_single_color"] = sanitize_hex_color(
                        body.get("left_menu_single_color") or body.get("leftMenuSingleColor"),
                        sanitize_hex_color(cfg.get("left_menu_single_color")),
                    )

                jobs = cfg.setdefault("backup_jobs", [])
                demo_ids = {"job-primary-nas", "job-local-nvme", "job-gdrive-archive"}
                if jobs and all(j.get("id") in demo_ids for j in jobs):
                    jobs.clear()

                selected_job_id = ""
                if src or dst:
                    if jobs:
                        primary_job = jobs[0]
                        primary_job["name"] = prof_name
                        if src:
                            primary_job["source_path"] = src
                        primary_job["source_type"] = stype
                        if dst:
                            primary_job["destination_path"] = dst
                        primary_job["destination_type"] = dtype
                        selected_job_id = str(primary_job.get("id") or "job-default-primary")
                        primary_job["id"] = selected_job_id
                    else:
                        selected_job_id = "job-default-primary"
                        jobs.insert(
                            0,
                            {
                                "id": selected_job_id,
                                "name": prof_name,
                                "source_path": src,
                                "source_type": stype,
                                "destination_path": dst,
                                "destination_type": dtype,
                                "mode": "incremental_archive",
                                "mtime_tolerance_sec": 2.0,
                                "exclude_patterns": ["*.tmp", "Thumbs.db", "desktop.ini"],
                                "preserve_archive_days": 30,
                                "status": "idle",
                                "last_run_at": None,
                                "last_run": None,
                                "snapshots": [],
                                "errors": [],
                                "blacklist": [],
                            },
                        )

                prev_last = cfg.get("last_backup_paths") or {}
                by_type = dict(prev_last.get("by_type") or {})
                if dst:
                    by_type[dtype] = dst
                cfg["last_backup_paths"] = {
                    **prev_last,
                    "source_path": src or prev_last.get("source_path", ""),
                    "source_type": stype,
                    "destination_path": dst or prev_last.get("destination_path", ""),
                    "destination_type": dtype,
                    "selected_job_id": selected_job_id or prev_last.get("selected_job_id", ""),
                    "by_type": by_type,
                }

                skip_scan = bool(body.get("skip_scan", False))
                is_autosave = bool(body.get("autosave", False))
                root_exists = path_exists_safe(cfg.get("dso_library_root", ""))
                sync_res = None
                scan_error = ""
                if not skip_scan and root_exists and cfg.get("dso_library_root"):
                    try:
                        with TASK_LOCK:
                            sync_res = _run_dso_scan_into_cfg(cfg, cfg["dso_library_root"])
                    except Exception as exc:
                        scan_error = str(exc)

                if not is_autosave:
                    append_activity_log(
                        cfg,
                        "backup",
                        "info",
                        "Saved Initial Configuration defaults",
                        f"Backup: {src or '(unset)'} -> {dst or '(unset)'} · Images Root: {cfg.get('dso_library_root') or '(unset)'}",
                    )
                save_config(cfg)
                for j in cfg.get("backup_jobs", []):
                    j["source_exists"] = path_exists_safe(j.get("source_path", ""))
                    j["dest_exists"] = path_exists_safe(j.get("destination_path", ""))
                self._send_json(
                    200,
                    {
                        "config": cfg,
                        "dsoRootExists": root_exists,
                        "syncResult": sync_res,
                        "scanSummary": cfg.get("dso_auto_search_cache"),
                        "scanError": scan_error,
                        "autosaved": is_autosave,
                    },
                )
                return

            if parsed.path == "/api/dso/root":
                cfg = load_config()
                new_root = str(body.get("dso_library_root") or "").strip()
                new_root_type = str(body.get("dso_library_root_type") or "local_directory").strip() or "local_directory"
                if new_root:
                    upsert_dso_root(cfg, new_root, new_root_type, activate=True)
                else:
                    cfg["dso_library_root"] = ""
                    cfg["dso_library_root_type"] = new_root_type
                root_exists = path_exists_safe(new_root)
                sync_res = None
                if root_exists and new_root:
                    try:
                        with TASK_LOCK:
                            sync_res = _run_dso_scan_into_cfg(cfg, new_root)
                    except Exception:
                        pass
                append_activity_log(cfg, "dso", "info", "Updated AstroImages Library root", new_root)
                save_config(cfg)
                self._send_json(200, {"config": cfg, "exists": root_exists, "syncResult": sync_res})
                return

            if parsed.path == "/api/dso/roots/add":
                cfg = load_config()
                new_root = str(body.get("path") or body.get("dso_library_root") or "").strip()
                new_type = str(body.get("type") or body.get("dso_library_root_type") or "local_directory").strip() or "local_directory"
                activate = body.get("activate", True) is not False
                entry = upsert_dso_root(cfg, new_root, new_type, activate=activate)
                if not entry:
                    self._send_json(400, {"error": "Absolute Root Path cannot be empty."})
                    return
                root_exists = path_exists_safe(entry["path"])
                sync_res = None
                if activate and root_exists:
                    try:
                        with TASK_LOCK:
                            sync_res = _run_dso_scan_into_cfg(cfg, entry["path"])
                            entry["last_scanned_at"] = datetime.now().isoformat(timespec="seconds")
                    except Exception:
                        pass
                append_activity_log(cfg, "dso", "info", "Saved AstroImages Library Root Path", f"{entry['path']} ({entry['type']})")
                save_config(cfg)
                self._send_json(200, {"entry": entry, "config": cfg, "exists": root_exists, "syncResult": sync_res})
                return

            if parsed.path == "/api/dso/roots/update":
                cfg = load_config()
                root_id = str(body.get("id") or "").strip()
                new_root = str(body.get("path") or body.get("dso_library_root") or "").strip()
                new_type = str(body.get("type") or body.get("dso_library_root_type") or "").strip()
                entry, err_msg = update_dso_root_by_id(cfg, root_id, new_root, new_type)
                if not entry:
                    self._send_json(400, {"error": err_msg or "Unable to update root path."})
                    return
                root_exists = path_exists_safe(entry["path"])
                sync_res = None
                if cfg.get("active_dso_root_id") == entry["id"] and root_exists:
                    try:
                        with TASK_LOCK:
                            sync_res = _run_dso_scan_into_cfg(cfg, entry["path"])
                            entry["last_scanned_at"] = datetime.now().isoformat(timespec="seconds")
                    except Exception:
                        pass
                append_activity_log(cfg, "dso", "info", "Modified AstroImages Library Root Path", f"{entry['path']} ({entry['type']})")
                save_config(cfg)
                self._send_json(200, {"entry": entry, "config": cfg, "exists": root_exists, "syncResult": sync_res})
                return

            if parsed.path == "/api/dso/roots/activate":
                cfg = load_config()
                root_id = str(body.get("id") or "").strip()
                entry = activate_dso_root_by_id(cfg, root_id)
                if not entry:
                    self._send_json(404, {"error": "Root path entry not found."})
                    return
                root_exists = path_exists_safe(entry["path"])
                sync_res = None
                if root_exists:
                    try:
                        with TASK_LOCK:
                            sync_res = _run_dso_scan_into_cfg(cfg, entry["path"])
                            entry["last_scanned_at"] = datetime.now().isoformat(timespec="seconds")
                    except Exception:
                        pass
                save_config(cfg)
                self._send_json(200, {"entry": entry, "config": cfg, "exists": root_exists, "syncResult": sync_res})
                return

            if parsed.path == "/api/dso/roots/delete":
                cfg = load_config()
                root_id = str(body.get("id") or "").strip()
                removed, blocked_reason = delete_dso_root_by_id(cfg, root_id)
                if blocked_reason:
                    self._send_json(400, {"error": blocked_reason})
                    return
                if not removed:
                    self._send_json(404, {"error": "Root path entry not found."})
                    return
                active_root = str(cfg.get("dso_library_root") or "").strip()
                root_exists = path_exists_safe(active_root)
                sync_res = None
                if active_root and root_exists:
                    try:
                        with TASK_LOCK:
                            sync_res = _run_dso_scan_into_cfg(cfg, active_root)
                    except Exception:
                        pass
                append_activity_log(cfg, "dso", "info", "Deleted remembered Root Path", removed.get("path", ""))
                save_config(cfg)
                self._send_json(200, {"removed": removed, "config": cfg, "exists": root_exists, "syncResult": sync_res})
                return

            if parsed.path == "/api/dso/scan":
                cfg = load_config()
                if body.get("dso_library_root"):
                    upsert_dso_root(cfg, str(body["dso_library_root"]).strip(), str(cfg.get("dso_library_root_type") or "local_directory"), activate=True)
                dso_root = str(cfg.get("dso_library_root") or "").strip()
                if not dso_root or not path_exists_safe(dso_root):
                    self._send_json(
                        400,
                        {
                            "error": f"Images root folder does not exist on this PC: {dso_root or '(empty)'}. Click 'Browse...' or 'Configuration' to select your AstroImages Library Root Path."
                        },
                    )
                    return
                try:
                    new_only = bool(body.get("new_only", False))
                    force_renew_media = False if new_only else (body.get("force_renew_media", False) is True)
                    with TASK_LOCK:
                        sync_res = _run_dso_scan_into_cfg(cfg, dso_root, force_renew_media=force_renew_media, new_only=new_only)
                        save_config(cfg)
                    self._send_json(200, {"config": cfg, "syncResult": sync_res})
                except (FileNotFoundError, OSError, ValueError) as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            if parsed.path == "/api/dso/objects/refresh":
                cfg = load_config()
                dso_root = str(cfg.get("dso_library_root") or "").strip()
                if not dso_root or not path_exists_safe(dso_root):
                    self._send_json(
                        400,
                        {
                            "error": f"Images root folder does not exist on this PC: {dso_root or '(empty)'}."
                        },
                    )
                    return
                target_id = str(body.get("id") or "").strip()
                folder_name = str(body.get("folder_name") or "").strip()
                if not target_id and not folder_name:
                    self._send_json(400, {"error": "Missing target id or folder_name."})
                    return
                try:
                    with TASK_LOCK:
                        res = refresh_single_dso_object(
                            dso_root,
                            cfg.get("dso_objects") or [],
                            target_id=target_id,
                            folder_name=folder_name,
                        )
                        if not res.get("object"):
                            self._send_json(404, {"error": "Target object not found in library."})
                            return
                        cfg["dso_objects"] = res["objects"]
                        refreshed_obj = res["object"]
                        changes = cfg.setdefault("dso_changes", [])
                        changes.insert(
                            0,
                            {
                                "id": f"chg-refresh-{int(time.time() * 1000)}-{len(changes)}",
                                "timestamp": datetime.now().isoformat(timespec="seconds"),
                                "kind": "updated",
                                "designation": refreshed_obj.get("designation", ""),
                                "folderName": refreshed_obj.get("raw_folder_name") or refreshed_obj.get("folder_name") or "",
                                "summary": "Individually refreshed using latest .jpg/.tif rules and renewed dso_zoom & dso_thumbnail.",
                                "fileDelta": 0,
                            },
                        )
                        del changes[50:]
                        sync_equipment_and_planner(cfg)
                        save_config(cfg)
                    self._send_json(200, {"ok": True, "object": refreshed_obj, "renewed": bool(res.get("renewed")), "config": cfg})
                except (FileNotFoundError, OSError, ValueError) as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            if parsed.path == "/api/dso/generate-zoom-all":
                cfg = load_config()
                dso_root = str(cfg.get("dso_library_root") or "").strip()
                if not dso_root or not path_exists_safe(dso_root):
                    self._send_json(
                        400,
                        {
                            "error": f"Images root folder does not exist on this PC: {dso_root or '(empty)'}. Click 'Browse...' or 'Configuration' to select your AstroImages Library Root Path."
                        },
                    )
                    return
                try:
                    with TASK_LOCK:
                        objs = cfg.get("dso_objects") or []
                        res = generate_all_dso_zoom_files(dso_root, objs)
                        sync_dso_library_to_disk(dso_root, objs)
                        append_activity_log(
                            cfg,
                            "dso",
                            "info",
                            f"Generated zoom JPGs ({res.get('generatedCount', 0)} new, {res.get('readyCount', 0)} ready)",
                            f"Stored in {AUTO_FILES_DIR}\\ inside each object folder under {dso_root} (migrated {res.get('migratedCount', 0)} legacy file(s)).",
                        )
                        save_config(cfg)
                    self._send_json(200, {"ok": True, **res, "config": cfg})
                except (FileNotFoundError, OSError, ValueError) as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            if parsed.path == "/api/dso/changes/clear":
                cfg = load_config()
                cfg["dso_changes"] = []
                save_config(cfg)
                self._send_json(200, {"config": cfg})
                return

            if parsed.path == "/api/dso/equipment":
                cfg = load_config()
                cat = cfg.setdefault("equipment_catalog", {"mounts": [], "telescopes": [], "cameras": []})
                prev_cat = {
                    "mounts": list(cat.get("mounts") or []),
                    "telescopes": list(cat.get("telescopes") or []),
                    "cameras": list(cat.get("cameras") or []),
                }
                for k in ("mounts", "telescopes", "cameras"):
                    if isinstance(body.get(k), list):
                        cat[k] = [str(x).strip() for x in body[k] if str(x).strip()]
                sync_equipment_and_planner(cfg, updated_from_catalog=True, prev_catalog=prev_cat)
                save_config(cfg)
                self._send_json(200, {"config": cfg})
                return

            if parsed.path == "/api/dso/open-zoom-window":
                key = str(body.get("key") or "").strip()
                override_path = str(body.get("path") or "").strip()
                if not key:
                    self._send_json(400, {"error": "Missing target key"})
                    return
                port_num = server_ref["port"]
                path_param = f"&path={urllib.parse.quote(override_path, safe='')}" if override_path else ""
                zoom_url = f"http://127.0.0.1:{port_num}/zoom?key={urllib.parse.quote(key, safe='')}{path_param}&token={urllib.parse.quote(SESSION_TOKEN, safe='')}"
                launched = launch_browser_app_window(zoom_url, width=1280, height=860)
                self._send_json(200, {"launched": launched, "url": zoom_url})
                return

            if parsed.path == "/api/dso/objects/delete":
                key = str(body.get("id") or body.get("folder_name") or "").strip()
                cfg = load_config()
                # Catalog-only removal: NEVER deletes folders or files from disk!
                cfg["dso_objects"] = [
                    o
                    for o in cfg.get("dso_objects", [])
                    if o.get("id") != key and o.get("folder_name") != key and o.get("raw_folder_name") != key
                ]
                append_activity_log(cfg, "dso", "info", "Removed target from catalog", f"Catalog entry '{key}' removed (disk files preserved).")
                save_config(cfg)
                self._send_json(200, {"config": cfg})
                return

            if parsed.path == "/api/dso/wikipedia":
                wiki_res = fetch_wikipedia_object_description(
                    designation=str(body.get("designation") or ""),
                    common_name=str(body.get("common_name") or body.get("commonName") or ""),
                    folder_name=str(body.get("folder_name") or body.get("folderName") or ""),
                )
                self._send_json(200, wiki_res)
                return

            if parsed.path in ("/api/dso/save-object", "/api/dso/objects/create"):
                cfg = load_config()
                objs = cfg.setdefault("dso_objects", [])
                is_create = parsed.path == "/api/dso/objects/create"
                match_id = str(body.get("id") or "").strip()
                folder_key = str(body.get("original_folder_name") or body.get("folder_name") or "").strip()

                target = None
                if not is_create:
                    target = next(
                        (
                            o
                            for o in objs
                            if (match_id and o.get("id") == match_id)
                            or (folder_key and (o.get("folder_name") == folder_key or o.get("raw_folder_name") == folder_key))
                        ),
                        None,
                    )
                    if not target:
                        self._send_json(404, {"error": "Images target not found"})
                        return
                else:
                    target = {
                        "id": f"dso-{int(time.time() * 1000)}",
                        "designation": "NGC 0000",
                        "common_name": "New Object",
                        "object_type": "Images",
                        "constellation": "Deep Sky",
                        "folder_name": "New_Object",
                        "raw_folder_name": "New_Object",
                        "ra": "Auto-Pending",
                        "dec": "Auto-Pending",
                        "mount": "ZWO AM5",
                        "telescope": "Askar FRA500 Quintuplet APO",
                        "aperture_mm": 90,
                        "focal_length_mm": 500,
                        "focal": None,
                        "reducer_factor": 1.0,
                        "camera": "ZWO ASI2600MM Pro",
                        "guide_camera": "",
                        "ccd_temperature_c": None,
                        "pixel_size_um": 3.76,
                        "sensor_width_px": 6248,
                        "sensor_height_px": 4176,
                        "bortle_class": 2,
                        "rotation_angle_deg": None,
                        "session_dates": [],
                        "integrations": [],
                        "total_integration_seconds": 0,
                        "wbpp_ready": False,
                        "notes": "",
                        "object_observations": "",
                    }
                    objs.insert(0, target)

                for field in (
                    "designation",
                    "common_name",
                    "object_type",
                    "constellation",
                    "ra",
                    "dec",
                    "mount",
                    "telescope",
                    "camera",
                    "guide_camera",
                    "notes",
                    "object_observations",
                ):
                    if field in body and body[field] is not None:
                        target[field] = str(body[field])

                if body.get("folder_name"):
                    raw_fn = str(body["folder_name"]).strip()
                    target["raw_folder_name"] = raw_fn
                    target["folder_name"] = re.sub(r"[^A-Za-z0-9_-]+", "_", raw_fn)

                for int_field in ("bortle_class", "focal_length_mm", "aperture_mm", "sensor_width_px", "sensor_height_px"):
                    if int_field in body and body[int_field] not in (None, ""):
                        target[int_field] = int(float(body[int_field]))
                for flt_field in ("reducer_factor", "pixel_size_um"):
                    if flt_field in body and body[flt_field] not in (None, ""):
                        target[flt_field] = float(body[flt_field])

                if "rotation_angle_deg" in body:
                    target["rotation_angle_deg"] = None if body["rotation_angle_deg"] in (None, "") else float(body["rotation_angle_deg"])
                if "ccd_temperature_c" in body:
                    target["ccd_temperature_c"] = None if body["ccd_temperature_c"] in (None, "") else float(body["ccd_temperature_c"])
                if "focal" in body:
                    if body["focal"] in (None, ""):
                        target["focal"] = None
                    else:
                        fv = float(body["focal"])
                        target["focal"] = int(fv) if fv.is_integer() else round(fv, 2)
                if "wbpp_ready" in body:
                    target["wbpp_ready"] = bool(body["wbpp_ready"])
                if isinstance(body.get("session_dates"), list):
                    target["session_dates"] = [str(s).strip() for s in body["session_dates"] if str(s).strip()]
                if isinstance(body.get("integrations"), list):
                    cleaned_ints = []
                    for idx, it in enumerate(body["integrations"]):
                        sub_s = float(it.get("subExposureSec") or 0)
                        cnt = int(it.get("frameCount") or 0)
                        cleaned_ints.append(
                            {
                                "id": str(it.get("id") or f"int-{idx}"),
                                "filter": str(it.get("filter") or "OSC"),
                                "subExposureSec": sub_s,
                                "frameCount": cnt,
                                "totalSeconds": round(sub_s * cnt, 3),
                            }
                        )
                    target["integrations"] = cleaned_ints
                    ct = target.get("capture_totals")
                    if not ct or ct.get("lights", {}).get("totalSeconds", 0) <= 0:
                        target["total_integration_seconds"] = round(sum(x["totalSeconds"] for x in cleaned_ints), 3)

                fov_w, fov_h, scale = compute_fov_arcmin(
                    float(target.get("focal_length_mm") or 500),
                    float(target.get("reducer_factor") or 1.0),
                    float(target.get("pixel_size_um") or 3.76),
                    int(target.get("sensor_width_px") or 6248),
                    int(target.get("sensor_height_px") or 4176),
                )
                target["fov_width_arcmin"] = fov_w
                target["fov_height_arcmin"] = fov_h
                target["image_scale_arcsec_px"] = scale
                if is_create and not str(target.get("object_observations") or "").strip():
                    wiki_res = fetch_wikipedia_object_description(
                        designation=str(target.get("designation") or ""),
                        common_name=str(target.get("common_name") or ""),
                        folder_name=str(target.get("raw_folder_name") or target.get("folder_name") or ""),
                    )
                    if wiki_res.get("description"):
                        target["object_observations"] = wiki_res["description"]
                target["updated_at"] = datetime.now().isoformat(timespec="seconds")

                dso_root = cfg.get("dso_library_root", "")
                with TASK_LOCK:
                    sync_equipment_and_planner(cfg, updated_object=target, updated_from_planner=False)
                    if dso_root and path_exists_safe(dso_root):
                        sync_dso_library_to_disk(dso_root, objs)
                    append_activity_log(
                        cfg,
                        "dso",
                        "info",
                        f"{'Added' if is_create else 'Updated'} Images target {target.get('designation')}",
                        f"Folder: {target.get('raw_folder_name') or target.get('folder_name')}",
                    )
                    save_config(cfg)
                self._send_json(200, {"object": target, "config": cfg})
                return

            if parsed.path == "/api/extras/install":
                install_dir = os.path.dirname(APP_DIR)
                script_path = os.path.join(install_dir, "install", "install_extras.ps1")
                if not os.path.isfile(script_path):
                    self._send_json(404, {"error": f"Extras installer script not found: {script_path}"})
                    return
                proc = subprocess.run(
                    ["powershell", "-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script_path, "-InstallDir", install_dir],
                    capture_output=True,
                    text=True,
                    timeout=300,
                    creationflags=CREATE_NO_WINDOW,
                )
                self._send_json(
                    200 if proc.returncode == 0 else 500,
                    {
                        "ok": proc.returncode == 0,
                        "output": (proc.stdout + "\n" + proc.stderr).strip(),
                    },
                )
                return

            if parsed.path == "/api/planner/state":
                sp_in = body.get("session_planner")
                if not isinstance(sp_in, dict):
                    self._send_json(400, {"error": "Invalid session_planner payload"})
                    return
                with TASK_LOCK:
                    cfg = load_config()
                    cfg["session_planner"] = sp_in
                    ensure_session_planner_state(cfg)
                    updated_objs = sync_equipment_and_planner(cfg, updated_from_planner=True)
                    dso_root = str(cfg.get("dso_library_root") or "").strip()
                    if updated_objs and dso_root and path_exists_safe(dso_root):
                        try:
                            sync_dso_library_to_disk(dso_root, cfg.get("dso_objects") or [])
                        except Exception:
                            pass
                    save_config(cfg)
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "session_planner": cfg["session_planner"],
                        "equipment_catalog": cfg.get("equipment_catalog"),
                        "dso_objects": cfg.get("dso_objects"),
                    },
                )
                return

            if parsed.path == "/api/dso/ui-prefs":
                if not isinstance(body, dict):
                    self._send_json(400, {"error": "Invalid dso_ui_prefs payload"})
                    return
                with TASK_LOCK:
                    cfg = load_config()
                    cur_prefs = cfg.get("dso_ui_prefs") if isinstance(cfg.get("dso_ui_prefs"), dict) else {}
                    merged_prefs = dict(cur_prefs)
                    for k in ("objects_per_page", "current_page", "sort_by", "category_tab", "type_filter", "search_query", "updated_at"):
                        if k in body:
                            merged_prefs[k] = body[k]
                    if not str(merged_prefs.get("updated_at") or "").strip():
                        merged_prefs["updated_at"] = datetime.now().isoformat(timespec="seconds")
                    cfg["dso_ui_prefs"] = merged_prefs
                    ensure_dso_ui_prefs(cfg)
                    save_config(cfg)
                self._send_json(200, {"ok": True, "dso_ui_prefs": cfg["dso_ui_prefs"]})
                return

            self._send_json(404, {"error": "Not found"})

    return AstroHomeSuiteGuiHandler


def find_app_browser() -> Optional[str]:
    chrome_candidates = [
        os.path.join(os.environ.get("ProgramFiles", ""), "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(os.environ.get("ProgramFiles(x86)", ""), "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(os.environ.get("LocalAppData", ""), "Google", "Chrome", "Application", "chrome.exe"),
    ]
    if os.name == "nt":
        try:
            import winreg
            for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
                try:
                    with winreg.OpenKey(hive, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe") as key:
                        val, _ = winreg.QueryValueEx(key, None)
                        if val:
                            chrome_candidates.append(str(val).strip().strip('"'))
                except OSError:
                    pass
        except Exception:
            pass
    for c in chrome_candidates:
        if c and os.path.isfile(c):
            return c
    which_chrome = shutil.which("chrome") or shutil.which("google-chrome") or shutil.which("chromium")
    if which_chrome:
        return which_chrome
    edge_candidates = [
        os.path.join(os.environ.get("ProgramFiles(x86)", ""), "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(os.environ.get("ProgramFiles", ""), "Microsoft", "Edge", "Application", "msedge.exe"),
    ]
    for c in edge_candidates:
        if c and os.path.isfile(c):
            return c
    return shutil.which("msedge")


class ReusableLocalServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _bind_local_server(handler_cls: Any) -> ReusableLocalServer:
    try:
        return ReusableLocalServer(("127.0.0.1", PREFERRED_PORT), handler_cls)
    except OSError:
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{PREFERRED_PORT}/api/shutdown?token={SESSION_TOKEN}",
                data=b"{}",
                headers={"Content-Type": "application/json", "X-AstroHomeSuite-Token": SESSION_TOKEN},
                method="POST",
            )
            urllib.request.urlopen(req, timeout=0.8).read()
        except Exception:
            pass
        for _ in range(6):
            time.sleep(0.25)
            try:
                return ReusableLocalServer(("127.0.0.1", PREFERRED_PORT), handler_cls)
            except OSError:
                continue
        for candidate_port in range(PREFERRED_PORT + 1, PREFERRED_PORT + 10):
            try:
                return ReusableLocalServer(("127.0.0.1", candidate_port), handler_cls)
            except OSError:
                continue
        return ReusableLocalServer(("127.0.0.1", 0), handler_cls)


def main() -> int:
    # pythonw.exe on Windows sets sys.stdout / sys.stderr to None; keep writable streams
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")

    server_ref: dict[str, Any] = {"port": 0, "server": None}
    httpd = _bind_local_server(make_handler(server_ref))
    port = httpd.server_address[1]
    server_ref["port"] = port
    server_ref["server"] = httpd

    app_url = f"http://127.0.0.1:{port}/?token={SESSION_TOKEN}&v={int(time.time())}"

    def _launch_window() -> None:
        time.sleep(0.2)
        try:
            startup_cfg = load_config()
            sp_start = startup_cfg.get("session_planner")
            if isinstance(sp_start, dict) and (
                sp_start.get("plannedTargets")
                or sp_start.get("activePlanId") is not None
                or sp_start.get("mosaicRows") != 1
                or sp_start.get("mosaicCols") != 1
                or sp_start.get("mosaicOverlapPct") != 15
                or sp_start.get("mosaicFovId") != "primary"
            ):
                sp_start["plannedTargets"] = []
                sp_start["activePlanId"] = None
                sp_start["mosaicRows"] = 1
                sp_start["mosaicCols"] = 1
                sp_start["mosaicOverlapPct"] = 15
                sp_start["mosaicFovId"] = "primary"
                save_config(startup_cfg)
            maximize_on_startup = bool(startup_cfg.get("maximize_on_startup", False))
        except Exception:
            maximize_on_startup = False
        try:
            launch_browser_app_window(app_url, width=1380, height=900, maximize=maximize_on_startup)
        except Exception:
            try:
                webbrowser.open(app_url, new=1)
            except Exception:
                pass

    threading.Thread(target=_launch_window, daemon=True).start()

    # Background idle/close watchdog so pythonw.exe exits cleanly after window is closed
    def _watchdog() -> None:
        while True:
            time.sleep(4.0)
            with ACTIVE_REQ_LOCK:
                busy = ACTIVE_REQUESTS > 0
            if HAS_SEEN_CLIENT and not busy and (time.monotonic() - LAST_HEARTBEAT) > 180.0:
                try:
                    httpd.shutdown()
                except Exception:
                    pass
                break

    threading.Thread(target=_watchdog, daemon=True).start()

    try:
        httpd.serve_forever()
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
