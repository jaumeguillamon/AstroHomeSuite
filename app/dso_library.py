"""
dso_library.py — Astronomical Object Root Directory & CSV Manifest Manager
Maintains one root directory where each immediate subfolder represents one
astronomical object (Images, planetary nebulae, planets, galaxies, star clusters,
comets, etc.), writing per-object dso_manifest_<folder_name>.csv and
root dso_library_index.csv exports.
"""

from __future__ import annotations

import csv
import io
import json
import math
import os
import random
import re
import shutil
import struct
import subprocess
import tempfile
import urllib.parse
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, Optional

from win_paths import ensure_long_dir, normalize_win_path, to_display_path, to_windows_rel_path


WIKI_USER_AGENT = "AstroHomeSuite/1.0 (Astrophotography DSO Library; https://en.wikipedia.org)"
WIKI_TIMEOUT_SEC = 4.5
_WIKI_CACHE: dict[str, dict[str, str]] = {}
_WIKI_ASTRO_RE = re.compile(
    r"\b(galaxy|galaxies|nebula|nebulae|cluster|constellation|star|stars|stellar|astronomical|astronomy|deep[- ]sky|messier|ngc\s*\d+|ic\s*\d+|light[- ]year|parsec|solar system|planet|comet|supernova|h\s*ii\s*region|molecular cloud|milky way|celestial|asterism|quasar|pulsar|lunar|crater|moon|sun|eclipse|interstellar|astrophotography|catalog|catalogue|caldwell|sharpless|barnard)\b",
    re.IGNORECASE,
)
_WIKI_CATALOG_RE = re.compile(
    r"^(Messier\s+\d+|NGC\s+\d+|IC\s+\d+|Sh2-\d+|SH\s+2-\d+|LDN\s+\d+|LBN\s+\d+|VdB\s+\d+|Abell\s+\d+|Barnard\s+\d+|Caldwell\s+\d+|C/\d{4}\s*[A-Z0-9]+)$",
    re.IGNORECASE,
)
_WIKI_GENERIC_NAMES = {
    "new target",
    "new object",
    "unknown",
    "unnamed",
    "auto-pending",
    "ngc 0000",
    "dso",
    "images",
    "lights",
    "darks",
    "flats",
    "darkflats",
    "masters",
}


def _wiki_expand_designation(raw: str) -> str:
    cleaned = re.sub(r"\s+", " ", re.sub(r"[_]+", " ", str(raw or "").strip())).strip()
    if not cleaned:
        return ""
    m_match = re.match(r"^M\s*0*(\d{1,3})$", cleaned, re.IGNORECASE)
    if m_match:
        return f"Messier {int(m_match.group(1))}"
    cat_match = re.match(r"^(NGC|IC|LDN|LBN|VdB|Abell|Barnard|Caldwell)\s*0*(\d+[A-Za-z]?)$", cleaned, re.IGNORECASE)
    if cat_match:
        pfx_u = cat_match.group(1).upper()
        pfx = {"VDB": "VdB", "ABELL": "Abell", "BARNARD": "Barnard", "CALDWELL": "Caldwell"}.get(pfx_u, pfx_u)
        return f"{pfx} {cat_match.group(2)}"
    sh_match = re.match(r"^Sh\s*2[- ]?0*(\d+)$", cleaned, re.IGNORECASE)
    if sh_match:
        return f"Sh2-{int(sh_match.group(1))}"
    return cleaned


def _wiki_clean_extract(text: str) -> str:
    s = str(text or "").replace("\r\n", "\n")
    s = re.sub(r"\n+", " ", s)
    s = re.sub(r"\s{2,}", " ", s)
    return s.strip()


def _wiki_is_generic(val: str) -> bool:
    c = str(val or "").strip().lower()
    return (not c) or len(c) < 2 or (c in _WIKI_GENERIC_NAMES)


def _wiki_build_candidates(designation: str = "", common_name: str = "", folder_name: str = "") -> list[str]:
    raw_list: list[str] = []
    exp_desig = _wiki_expand_designation(designation)
    clean_common = re.sub(r"\s+", " ", re.sub(r"[_]+", " ", str(common_name or "").strip())).strip()
    clean_folder = re.sub(r"\s+", " ", re.sub(r"[_]+", " ", str(folder_name or "").strip())).strip()

    if not _wiki_is_generic(clean_common) and clean_common.lower() != str(designation or "").strip().lower():
        raw_list.append(_wiki_expand_designation(clean_common))
    if not _wiki_is_generic(exp_desig):
        raw_list.append(exp_desig)
    if not _wiki_is_generic(clean_common):
        raw_list.append(clean_common)
    if not _wiki_is_generic(clean_folder):
        raw_list.append(_wiki_expand_designation(clean_folder))
        without_prefix = re.sub(
            r"^(Sh2-\d+|NGC\s*\d+|IC\s*\d+|LDN\s*\d+|LBN\s*\d+|VdB\s*\d+|Abell\s*\d+|Barnard\s*\d+|M\s*\d+)[\s_-]+",
            "",
            clean_folder,
            flags=re.IGNORECASE,
        ).strip()
        if not _wiki_is_generic(without_prefix):
            raw_list.append(without_prefix)

    seen: set[str] = set()
    out: list[str] = []
    for item in raw_list:
        k = item.lower()
        if k not in seen:
            seen.add(k)
            out.append(item)
    return out


def _wiki_fetch_json(url: str, timeout: float = WIKI_TIMEOUT_SEC) -> Optional[dict[str, Any]]:
    try:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": WIKI_USER_AGENT, "Accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if getattr(resp, "status", 200) >= 400:
                return None
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return data if isinstance(data, dict) else None
    except Exception:
        return None


def _wiki_fetch_summary_by_title(title: str, require_astro_check: bool) -> Optional[dict[str, str]]:
    slug = urllib.parse.quote(re.sub(r"\s+", "_", str(title or "").strip()), safe="")
    if not slug:
        return None
    data = _wiki_fetch_json(f"https://en.wikipedia.org/api/rest_v1/page/summary/{slug}")
    if not data:
        return None
    if data.get("type") in ("disambiguation", "no-extract"):
        return None
    extract = _wiki_clean_extract(data.get("extract") or "")
    if not extract:
        return None
    page_title = str(data.get("title") or title)
    short_desc = str(data.get("description") or "")
    if require_astro_check:
        if not _WIKI_ASTRO_RE.search(f"{page_title} {short_desc} {extract}"):
            return None
    page_url = ""
    c_urls = data.get("content_urls")
    if isinstance(c_urls, dict) and isinstance(c_urls.get("desktop"), dict):
        page_url = str(c_urls["desktop"].get("page") or "")
    return {"description": extract, "title": page_title, "pageUrl": page_url}


def _wiki_search_astro_title(query: str) -> Optional[str]:
    q = str(query or "").strip()
    if not q:
        return None
    is_cat = bool(_WIKI_CATALOG_RE.match(q))
    terms = [q, f"{q} astronomy"] if is_cat else [f"{q} nebula OR galaxy OR cluster OR astronomy", f"{q} astronomy"]
    for sr in terms:
        url = (
            "https://en.wikipedia.org/w/api.php?action=query&list=search&srsearch="
            + urllib.parse.quote(sr)
            + "&srlimit=4&format=json"
        )
        data = _wiki_fetch_json(url)
        q_obj = data.get("query") if isinstance(data, dict) else None
        results = q_obj.get("search") if isinstance(q_obj, dict) else None
        if not isinstance(results, list):
            continue
        for item in results:
            if not isinstance(item, dict):
                continue
            t = str(item.get("title") or "").strip()
            snippet = re.sub(r"<[^>]+>", " ", str(item.get("snippet") or ""))
            if not t or re.search(r"\(disambiguation\)", t, re.IGNORECASE):
                continue
            if is_cat or _WIKI_ASTRO_RE.search(f"{t} {snippet}"):
                return t
    return None


def fetch_wikipedia_object_description(
    designation: str = "",
    common_name: str = "",
    folder_name: str = "",
) -> dict[str, str]:
    candidates = _wiki_build_candidates(designation, common_name, folder_name)
    if not candidates:
        return {"description": "", "title": "", "pageUrl": ""}
    cache_key = "|".join(candidates).lower()
    if cache_key in _WIKI_CACHE:
        return _WIKI_CACHE[cache_key]

    for cand in candidates:
        is_explicit = bool(_WIKI_CATALOG_RE.match(cand))
        res = _wiki_fetch_summary_by_title(cand, require_astro_check=(not is_explicit))
        if res and res.get("description"):
            _WIKI_CACHE[cache_key] = res
            return res

    for cand in candidates[:2]:
        matched = _wiki_search_astro_title(cand)
        if matched:
            res = _wiki_fetch_summary_by_title(matched, require_astro_check=True)
            if res and res.get("description"):
                _WIKI_CACHE[cache_key] = res
                return res

    empty = {"description": "", "title": "", "pageUrl": ""}
    _WIKI_CACHE[cache_key] = empty
    return empty


def enrich_dso_objects_with_wikipedia(objects: list[dict[str, Any]], max_workers: int = 4) -> int:
    targets = [o for o in objects if not str(o.get("object_observations") or "").strip()]
    if not targets:
        return 0
    enriched = 0

    def _lookup(obj: dict[str, Any]) -> tuple[dict[str, Any], str]:
        res = fetch_wikipedia_object_description(
            designation=str(obj.get("designation") or ""),
            common_name=str(obj.get("common_name") or ""),
            folder_name=str(obj.get("raw_folder_name") or obj.get("folder_name") or ""),
        )
        return obj, res.get("description", "")

    try:
        with ThreadPoolExecutor(max_workers=min(max_workers, len(targets))) as pool:
            for obj, desc in pool.map(_lookup, targets):
                if desc:
                    obj["object_observations"] = desc
                    enriched += 1
    except Exception:
        pass
    return enriched


IMAGE_EXTS = {".tif", ".tiff", ".jpg", ".jpeg", ".jfif", ".png", ".webp", ".bmp"}
CAPTURE_EXTS = {".fit", ".fits", ".fts", ".xisf", ".xsif", ".raw", ".cr2", ".nef", ".arw", ".dng", ".tif", ".tiff", ".jpg", ".jpeg", ".jfif", ".ser"}
CATEGORY_ORDER = {"lights": 0, "flats": 1, "darks": 2, "darkflats": 3, "other": 4}
CANONICAL_FILTER_MAP = {
    "lum": "L",
    "l": "L",
    "red": "R",
    "r": "R",
    "green": "G",
    "g": "G",
    "blue": "B",
    "b": "B",
    "ha": "Ha",
    "oiii": "OIII",
    "sii": "SII",
    "lrgb": "LRGB",
    "duoband": "DuoBand",
    "uvir": "UVIR",
    "uv-ir": "UVIR",
    "uvircut": "UVIR",
    "ircut": "IRCut",
    "ir-cut": "IRCut",
    "l-extreme": "L-eXtreme",
    "l-enhance": "L-Enhance",
    "l-ultimate": "L-Ultimate",
    "l-pro": "L-Pro",
    "uhc": "UHC",
    "cls": "CLS",
    "alp-t": "ALP-T",
    "nofilter": "NoFilter",
    "clear": "Clear",
}
CAPTURE_FILTER_RE = re.compile(
    r"(?:^|[_\s/\\-])(Ha|OIII|SII|LRGB|Lum|Red|Green|Blue|DuoBand|L-eXtreme|L-Enhance|L-Ultimate|L-Pro|UVIR|UV-IR|UVIRCut|IRCut|UHC|CLS|ALP-T|NoFilter|Clear|L|R|G|B)(?=$|[_\s/\\.-])",
    re.IGNORECASE,
)
CAPTURE_CAMERA_RE = re.compile(
    r"(?:^|[_\s/\\-])((?:ZWO[\s_]*)?ASI\d{3,4}(?:MC|MM|GT)?(?:[\s_-]?(?:Pro|Air|Duo))?|\d{3,4}(?:MC|MM)(?:Pro|Air|Duo)?|QHY\d{3,4}[A-Z]*|Canon[\s_]+EOS[\s_]+\w+|Nikon[\s_]+Z?\d+\w*|Sony[\s_]+A\d+\w*)(?=$|[_\s/\\.-])",
    re.IGNORECASE,
)
CAPTURE_ROTATION_RE = re.compile(r"(?:^|[_\s/\\-])([+-]?\d+(?:\.\d+)?)\s*deg(?=$|[_\s/\\.-])", re.IGNORECASE)


def canonicalize_filter_token(tok: str) -> str:
    cleaned = tok.strip()
    if not cleaned:
        return "OSC"
    return CANONICAL_FILTER_MAP.get(cleaned.lower(), cleaned)


def parse_asiair_camera(text: str) -> str:
    match = CAPTURE_CAMERA_RE.search(text)
    if match:
        return re.sub(r"\s+", " ", match.group(1).replace("_", " ")).strip()
    return ""


def parse_asiair_rotation_angle(text: str) -> Optional[float]:
    stem = os.path.splitext(os.path.basename(text))[0]
    match = re.search(r"(?:^|_)([+-]?\d+(?:\.\d+)?)\s*deg(?:_|$)", stem, re.IGNORECASE) or CAPTURE_ROTATION_RE.search(stem)
    if not match:
        return None
    try:
        return round(float(match.group(1)), 2)
    except ValueError:
        return None


def parse_asiair_date(text: str) -> str:
    iso_m = re.search(r"\b(20\d{2}-\d{2}-\d{2})\b", text)
    if iso_m:
        return iso_m.group(1)
    under_m = re.search(r"(?:^|[_\s/\\-])(20\d{2})_(0[1-9]|1[0-2])_(0[1-9]|[12]\d|3[01])(?=$|[_\s/\\.-])", text)
    if under_m:
        return f"{under_m.group(1)}-{under_m.group(2)}-{under_m.group(3)}"
    compact_m = re.search(r"(?:^|[_\s/\\-])(20\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?:-\d{6})?(?=$|[_\s/\\.-])", text)
    if compact_m:
        return f"{compact_m.group(1)}-{compact_m.group(2)}-{compact_m.group(3)}"
    return ""


def parse_asiair_exposure_seconds(filename: str) -> float:
    stem = os.path.splitext(filename)[0]
    ms_match = re.search(r"(?:^|[_\s-])(\d+(?:\.\d+)?)\s*ms(?=$|[_\s-])", stem, re.IGNORECASE)
    if ms_match:
        return round(float(ms_match.group(1)) / 1000.0, 6)
    sec_match = re.search(r"(?:^|[_\s-])(\d+(?:\.\d+)?)\s*s(?:ec)?(?=$|[_\s-])", stem, re.IGNORECASE)
    if sec_match:
        return round(float(sec_match.group(1)), 6)
    exp_match = re.search(
        r"(?:^|[_\s-])exp(?:osure)?[_-]?(\d+(?:\.\d+)?)\s*(ms|s(?:ec)?)?(?=$|[_\s-])",
        stem,
        re.IGNORECASE,
    )
    if exp_match:
        val = float(exp_match.group(1))
        if exp_match.group(2) and exp_match.group(2).lower() == "ms":
            return round(val / 1000.0, 6)
        return round(val, 6)
    return 0.0


def format_folder_display_name(folder_name: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[_-]+", " ", str(folder_name or ""))).strip()


def is_master_subfolder(subfolder_path: str) -> bool:
    segments = [s.strip() for s in subfolder_path.replace("\\", "/").split("/") if s.strip()]
    return any(re.match(r"^masters?$", seg, re.IGNORECASE) for seg in segments)


def is_pixinsight_master_file(filename: str) -> bool:
    return bool(re.search(r"\.(?:xisf|xsif)$", filename.strip(), re.IGNORECASE))


_IJG_STD_LUMA_Q50 = (
    16, 11, 10, 16, 24, 40, 51, 61,
    12, 12, 14, 19, 26, 58, 60, 55,
    14, 13, 16, 24, 40, 57, 69, 56,
    14, 17, 22, 29, 51, 87, 80, 62,
    18, 22, 37, 56, 68, 109, 103, 77,
    24, 35, 55, 64, 81, 104, 113, 92,
    49, 64, 78, 87, 103, 121, 120, 101,
    72, 92, 95, 98, 112, 100, 103, 99,
)


def _is_poor_quality_jpeg(file_path: str) -> bool:
    """Return True if the JPEG has very poor quality (low resolution, heavy DQT compression, corrupt header, or crushed BPP)."""
    if not file_path or not os.path.isfile(file_path):
        return True
    try:
        file_size = os.path.getsize(file_path)
        if file_size <= 0:
            return True
        with open(file_path, "rb") as fh:
            data = fh.read(65536)
    except OSError:
        return True

    n = len(data)
    if n < 4 or data[0] != 0xFF or data[1] != 0xD8:
        return True

    width = 0
    height = 0
    luma_q: Optional[int] = None
    fallback_q: Optional[int] = None
    pos = 2

    def _est_quality(vals: list[int]) -> Optional[int]:
        if len(vals) != 64:
            return None
        ratio_sum = sum(vals[i] / _IJG_STD_LUMA_Q50[i] for i in range(64))
        scale_pct = (ratio_sum / 64.0) * 100.0
        if scale_pct <= 0:
            return 100
        if scale_pct <= 100.0:
            return max(50, min(100, int(round(100.0 - scale_pct / 2.0))))
        return max(1, min(50, int(round(5000.0 / scale_pct))))

    while pos + 1 < n:
        if data[pos] != 0xFF:
            pos += 1
            continue
        while pos < n and data[pos] == 0xFF:
            pos += 1
        if pos >= n:
            break
        marker = data[pos]
        pos += 1
        if marker in (0xD9, 0xDA):
            break
        if marker == 0x01 or (0xD0 <= marker <= 0xD8):
            continue
        if pos + 1 >= n:
            break
        seg_len = (data[pos] << 8) | data[pos + 1]
        if seg_len < 2 or pos + seg_len > n:
            break
        seg_start = pos + 2
        seg_end = pos + seg_len
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            if seg_start + 5 <= seg_end:
                height = (data[seg_start + 1] << 8) | data[seg_start + 2]
                width = (data[seg_start + 3] << 8) | data[seg_start + 4]
        elif marker == 0xDB:
            q_pos = seg_start
            while q_pos < seg_end:
                pq_tq = data[q_pos]
                q_pos += 1
                prec = (pq_tq >> 4) & 0x0F
                table_id = pq_tq & 0x0F
                elem_sz = 1 if prec == 0 else 2
                if q_pos + 64 * elem_sz > seg_end:
                    break
                if elem_sz == 1:
                    vals = list(data[q_pos : q_pos + 64])
                else:
                    vals = [(data[q_pos + i * 2] << 8) | data[q_pos + i * 2 + 1] for i in range(64)]
                q_pos += 64 * elem_sz
                est = _est_quality(vals)
                if est is not None:
                    if table_id == 0 and luma_q is None:
                        luma_q = est
                    elif fallback_q is None:
                        fallback_q = est
        pos = seg_end

    if width <= 0 or height <= 0:
        return True
    long_edge = max(width, height)
    short_edge = min(width, height)
    pixels = width * height
    if long_edge < 1000 or short_edge < 500 or pixels < 600000:
        return True
    est_q = luma_q if luma_q is not None else fallback_q
    if est_q is not None and est_q < 55:
        return True
    bpp = file_size / float(pixels)
    if (est_q is None or est_q < 75) and bpp < 0.08:
        return True
    if est_q is None and file_size < 50000:
        return True
    return False


def select_master_priority_image(items: list[tuple[str, str, str]]) -> Optional[tuple[str, str, str]]:
    """Select an image strictly inside master/masters directory or its subdirectories, prioritizing good-quality .jpg over .tif (falling back to .tif if .jpg is very poor quality)."""
    if not items:
        return None
    jpg_exts = (".jpg", ".jpeg", ".jfif")
    tif_exts = (".tif", ".tiff")
    master_items = [it for it in items if is_master_subfolder(os.path.dirname(it[2].replace("\\", "/")))]
    if not master_items:
        return None
    master_jpgs = [it for it in master_items if it[1].lower().endswith(jpg_exts)]
    good_jpgs = [it for it in master_jpgs if not _is_poor_quality_jpeg(it[0])]
    if good_jpgs:
        return good_jpgs[-1]
    master_tiffs = [it for it in master_items if it[1].lower().endswith(tif_exts)]
    if master_tiffs:
        return master_tiffs[-1]
    if master_jpgs:
        return master_jpgs[-1]
    return master_items[-1]


def _classify_calibration_or_light_segments(subfolder_path: str) -> str:
    segments = [s.strip().lower() for s in subfolder_path.replace("\\", "/").split("/") if s.strip() and s.strip() != "(root)"]
    for seg in reversed(segments):
        if any(tok in seg for tok in ("darkflat", "dark_flat", "dark-flat", "flatdark", "flat_dark", "bias")):
            return "darkflats"
        if "flat" in seg:
            return "flats"
        if "dark" in seg:
            return "darks"
        if "light" in seg:
            return "lights"
    return "other"


def is_calibration_subfolder(subfolder_path: str) -> bool:
    return _classify_calibration_or_light_segments(subfolder_path) in ("flats", "darks", "darkflats")


def classify_asiair_subfolder(subfolder_path: str) -> str:
    seg_cat = _classify_calibration_or_light_segments(subfolder_path)
    if seg_cat in ("flats", "darks", "darkflats"):
        return seg_cat
    if is_master_subfolder(subfolder_path):
        return "other"
    return seg_cat


def classify_strict_capture_file(subfolder_path: str, filename: str) -> Optional[str]:
    fname = (filename or "").strip()
    if not fname:
        return None
    dirs = [
        s.strip().lower()
        for s in str(subfolder_path or "").replace("\\", "/").split("/")
        if s.strip() and s.strip() != "(root)"
    ]
    low = fname.lower()
    # 1. light: starts with "Light_" and ends with ".fit"
    if low.startswith("light_") and low.endswith(".fit"):
        return "lights"
    # 2. flat: starts with "Flat_" or "masterFlat_", ends with ".fit" or ".xisf", inside directory named "flats"
    if (
        "flats" in dirs
        and (low.startswith("flat_") or low.startswith("masterflat_"))
        and (low.endswith(".fit") or low.endswith(".xisf"))
    ):
        return "flats"
    # 3. darkflat: starts with "Dark_", ends with ".fit", inside directory named "darkflats"
    if "darkflats" in dirs and low.startswith("dark_") and low.endswith(".fit"):
        return "darkflats"
    # 4. dark: starts with "Dark_" or "masterDark_", ends with ".fit" or ".xisf", inside directory named "darks"
    if (
        "darks" in dirs
        and (low.startswith("dark_") or low.startswith("masterdark_"))
        and (low.endswith(".fit") or low.endswith(".xisf"))
    ):
        return "darks"
    return None


def classify_frame_category(subfolder_path: str, filename: str) -> str:
    strict = classify_strict_capture_file(subfolder_path, filename)
    return strict if strict is not None else "other"


def read_xisf_calibration_header(file_path: str) -> tuple[float, str]:
    """Read EXPTIME/EXPOSURE and FILTER from an .xisf/.xsif XML header (fast header-only read)."""
    if not file_path or os.path.splitext(file_path)[1].lower() not in (".xisf", ".xsif"):
        return 0.0, ""
    try:
        with open(file_path, "rb") as fh:
            sig = fh.read(16)
            if len(sig) < 16 or sig[:8] != b"XISF0100":
                return 0.0, ""
            xml_len = int.from_bytes(sig[8:12], "little", signed=False)
            if xml_len <= 0:
                return 0.0, ""
            xml_text = fh.read(min(xml_len, 2 * 1024 * 1024)).decode("utf-8", errors="ignore")
    except OSError:
        return 0.0, ""

    exp_sec = 0.0
    flt = ""
    for m in re.finditer(r"<FITSKeyword\b([^>]*)>", xml_text, re.IGNORECASE):
        attrs = m.group(1)
        nm = re.search(r'name\s*=\s*["\']([^"\']+)["\']', attrs, re.IGNORECASE)
        vm = re.search(r'value\s*=\s*["\']([^"\']*)["\']', attrs, re.IGNORECASE)
        if not nm or not vm:
            continue
        k = nm.group(1).strip().upper()
        v = vm.group(1).strip().strip("'").strip()
        if k in ("EXPTIME", "EXPOSURE") and exp_sec <= 0:
            try:
                parsed = float(v)
                if parsed > 0:
                    exp_sec = round(parsed, 6)
            except ValueError:
                pass
        elif k == "FILTER" and not flt and v:
            flt = v

    if exp_sec <= 0:
        pm = re.search(r'<Property\b[^>]*id\s*=\s*["\']Instrument:ExposureTime["\'][^>]*value\s*=\s*["\']([^"\']+)["\']', xml_text, re.IGNORECASE)
        if pm:
            try:
                parsed = float(pm.group(1).strip())
                if parsed > 0:
                    exp_sec = round(parsed, 6)
            except ValueError:
                pass
    if not flt:
        fm = re.search(r'<Property\b[^>]*id\s*=\s*["\']Instrument:Filter:Name["\'][^>]*value\s*=\s*["\']([^"\']+)["\']', xml_text, re.IGNORECASE)
        if fm and fm.group(1).strip():
            flt = fm.group(1).strip()
    return exp_sec, flt


def detect_asiair_filter_for_capture(subfolder_path: str, filename: str, category: str) -> str:
    if category in ("darks", "darkflats"):
        return "NONE"

    stem = os.path.splitext(filename)[0]
    exp_flt = re.search(r"(?:^|[_\s-])filter[_-]([A-Za-z0-9-]+)(?=$|[_\s-])", stem, re.IGNORECASE)
    if exp_flt:
        tok = exp_flt.group(1).strip()
        if tok and tok.lower() not in ("none", "mono", "cfa", "rgb"):
            return canonicalize_filter_token(tok)

    tokens = [t for t in stem.split("_") if t]
    bin_idx = next((i for i, t in enumerate(tokens) if re.match(r"^bin\d+$", t, re.IGNORECASE)), -1)
    exp_idx = next((i for i, t in enumerate(tokens) if re.match(r"^\d+(?:\.\d+)?(?:ms|s|sec)$", t, re.IGNORECASE)), -1)
    start_idx = (bin_idx + 1) if bin_idx >= 0 else ((exp_idx + 1) if exp_idx >= 0 else -1)

    if 0 <= start_idx < len(tokens):
        for tok in tokens[start_idx:]:
            if re.match(r"^gain\d+$", tok, re.IGNORECASE):
                break
            if re.match(r"^20\d{6}(?:-\d{6})?$", tok) or re.match(r"^20\d{2}-\d{2}-\d{2}$", tok):
                break
            if re.match(r"^-?\d+(?:\.\d+)?deg$", tok, re.IGNORECASE):
                break
            if re.match(r"^-?\d+(?:\.\d+)?c$", tok, re.IGNORECASE):
                break
            if re.match(r"^\d{3,}$", tok):
                break
            if re.match(r"^(?:light|dark|flat|bias|darkflat|mono|cfa|rgb)$", tok, re.IGNORECASE):
                continue
            if re.match(r"^\d+(?:\.\d+)?(?:ms|s|sec)$", tok, re.IGNORECASE) or re.match(r"^bin\d+$", tok, re.IGNORECASE):
                continue
            if parse_asiair_camera(tok) or re.match(r"^(?:zwo|qhy)$", tok, re.IGNORECASE):
                continue
            return canonicalize_filter_token(tok)

    sub_match = CAPTURE_FILTER_RE.search(subfolder_path)
    if sub_match:
        return canonicalize_filter_token(sub_match.group(1))

    file_match = CAPTURE_FILTER_RE.search(stem)
    if file_match:
        return canonicalize_filter_token(file_match.group(1))
    return "OSC"


def format_capture_duration(total_seconds: float) -> str:
    if total_seconds <= 0:
        return "0s"
    if total_seconds < 60:
        clean = round(total_seconds, 2)
        if float(clean).is_integer():
            return f"{int(clean)}s"
        return f"{clean:g}s"
    rounded = round(total_seconds)
    hours = rounded // 3600
    minutes = (rounded % 3600) // 60
    seconds = rounded % 60
    parts: list[str] = []
    if hours > 0:
        parts.append(f"{hours}h")
    if minutes > 0:
        parts.append(f"{minutes}m")
    if seconds > 0:
        parts.append(f"{seconds}s")
    return " ".join(parts) or "0s"


def format_precise_duration(total_seconds: float) -> str:
    if total_seconds < 0:
        return "0.000s"
    if total_seconds < 0.001:
        return f"{round(total_seconds * 1_000_000)} µs (<0.001s)"
    if total_seconds < 1.0:
        return f"{total_seconds * 1000:.1f} ms ({total_seconds:.3f}s)"
    if total_seconds < 60:
        return f"{total_seconds:.3f}s"
    if total_seconds < 3600:
        mins = int(total_seconds // 60)
        rem = total_seconds % 60
        return f"{mins}m {rem:05.2f}s ({total_seconds:.2f}s)"
    hours = int(total_seconds // 3600)
    mins = int((total_seconds % 3600) // 60)
    rem = (total_seconds % 3600) % 60
    return f"{hours}h {mins}m {rem:04.1f}s"


RAW_CAPTURE_EXTS = {".fit", ".fits", ".fts", ".xisf", ".xsif", ".raw", ".cr2", ".nef", ".arw", ".dng", ".ser"}


def calculate_object_subfolder_times(obj_dir: str) -> dict[str, Any]:
    """
    Scan every subfolder inside an object directory (lights, flats, darks, darkflats, etc.),
    parse the exposure duration from every ASIAIR filename, and sum shot counts and times
    both per individual subfolder and per astrophotography data category.
    Integration time strictly counts LIGHTS frames only.
    """
    by_sub_and_cat: dict[tuple[str, str], list[tuple[str, float, str, str]]] = {}
    clean_obj_dir = _resolve_clean_dir(obj_dir) if "_resolve_clean_dir" in globals() else obj_dir
    if clean_obj_dir and os.path.isdir(clean_obj_dir):
        for root, dirs, files in os.walk(clean_obj_dir, followlinks=True):
            dirs[:] = sorted(
                d
                for d in dirs
                if not d.startswith(".") and d.lower() != "_archive" and not _is_auto_files_dir(d)
            )
            rel_root = os.path.relpath(root, clean_obj_dir)
            rel_sub = "(root)" if rel_root == "." else rel_root.replace("\\", "/").strip("/")
            if rel_sub == "(root)":
                continue
            for fname in sorted(files):
                cat = classify_strict_capture_file(rel_sub, fname)
                if not cat:
                    continue
                ext = os.path.splitext(fname)[1].lower()
                exp_sec = parse_asiair_exposure_seconds(fname)
                flt = detect_asiair_filter_for_capture(rel_sub, fname, cat)
                full_f = os.path.join(root, fname)
                if ext == ".xisf" and cat in ("flats", "darks"):
                    if exp_sec <= 0 or (cat == "flats" and flt == "OSC"):
                        x_exp, x_flt = read_xisf_calibration_header(full_f)
                        if exp_sec <= 0 and x_exp > 0:
                            exp_sec = x_exp
                        if cat == "flats" and flt == "OSC" and x_flt:
                            flt = canonicalize_filter_token(x_flt)
                shot_date = parse_asiair_date(fname) or parse_asiair_date(rel_sub)
                if not shot_date:
                    try:
                        shot_date = datetime.fromtimestamp(os.path.getmtime(full_f)).strftime("%Y-%m-%d")
                    except OSError:
                        shot_date = ""
                if not shot_date:
                    shot_date = "Unknown"
                by_sub_and_cat.setdefault((rel_sub, cat), []).append((fname, exp_sec, flt, shot_date))

    totals: dict[str, Any] = {
        "lights": {"count": 0, "totalSeconds": 0.0},
        "flats": {"count": 0, "totalSeconds": 0.0},
        "darks": {"count": 0, "totalSeconds": 0.0},
        "darkflats": {"count": 0, "totalSeconds": 0.0},
        "other": {"count": 0, "totalSeconds": 0.0},
        "totalFrames": 0,
        "totalSecondsAllFrames": 0.0,
        "subfolders": [],
        "sessionBreakdown": [],
    }
    session_map: dict[tuple[str, str, float], dict[str, Any]] = {}

    for (rel_sub, cat), shots in by_sub_and_cat.items():
        if not shots:
            continue
        group_map: dict[tuple[str, float], dict[str, Any]] = {}
        parsed_count = 0
        folder_seconds = 0.0
        for _, exp_sec, flt, shot_date in shots:
            if exp_sec > 0:
                parsed_count += 1
                folder_seconds += exp_sec
            g_key = (flt, exp_sec)
            if g_key in group_map:
                group_map[g_key]["frameCount"] += 1
                group_map[g_key]["totalSeconds"] = round(group_map[g_key]["totalSeconds"] + exp_sec, 3)
            else:
                group_map[g_key] = {
                    "filter": flt,
                    "subExposureSec": exp_sec,
                    "frameCount": 1,
                    "totalSeconds": round(exp_sec, 3),
                }
            if cat == "lights":
                s_key = (shot_date, flt, exp_sec)
                if s_key in session_map:
                    session_map[s_key]["frameCount"] += 1
                    session_map[s_key]["totalSeconds"] = round(session_map[s_key]["totalSeconds"] + exp_sec, 3)
                else:
                    session_map[s_key] = {
                        "date": shot_date,
                        "filter": flt,
                        "subExposureSec": exp_sec,
                        "frameCount": 1,
                        "totalSeconds": round(exp_sec, 3),
                    }

        rounded_folder_sec = round(folder_seconds, 3)
        groups = sorted(group_map.values(), key=lambda g: (-g["subExposureSec"], g["filter"]))
        totals["subfolders"].append(
            {
                "subfolderPath": to_windows_rel_path(rel_sub) if rel_sub != "(root)" else "(root)",
                "category": cat,
                "frameCount": len(shots),
                "parsedExposureCount": parsed_count,
                "totalSeconds": rounded_folder_sec,
                "groups": groups,
            }
        )
        totals[cat]["count"] += len(shots)
        totals[cat]["totalSeconds"] = round(totals[cat]["totalSeconds"] + rounded_folder_sec, 3)
        totals["totalFrames"] += len(shots)
        totals["totalSecondsAllFrames"] = round(totals["totalSecondsAllFrames"] + rounded_folder_sec, 3)

    totals["subfolders"].sort(key=lambda sf: (CATEGORY_ORDER.get(sf["category"], 4), sf["subfolderPath"].lower()))
    session_rows = sorted(
        session_map.values(),
        key=lambda r: (r["filter"].lower(), -r["subExposureSec"]),
    )
    session_rows.sort(
        key=lambda r: "" if (not r.get("date") or r["date"] == "Unknown") else str(r["date"]),
        reverse=True,
    )
    totals["sessionBreakdown"] = session_rows
    return totals


def compute_fov_arcmin(focal_length_mm: float, reducer_factor: float, pixel_size_um: float, width_px: int, height_px: int) -> tuple[float, float, float]:
    eff_focal = max(1.0, focal_length_mm * reducer_factor)
    image_scale = (206.265 * pixel_size_um) / eff_focal
    fov_w_arcmin = (image_scale * width_px) / 60.0
    fov_h_arcmin = (image_scale * height_px) / 60.0
    return round(fov_w_arcmin, 2), round(fov_h_arcmin, 2), round(image_scale, 3)


def _read_ascii(buf: bytes, start: int, count: int) -> str:
    chunk = buf[start : start + count].split(b"\x00", 1)[0]
    return chunk.decode("ascii", errors="ignore").strip()


def _parse_ifd(buf: bytes, tiff_base: int, ifd_offset: int, endian: str, out: dict[str, Any], depth: int = 0) -> None:
    if depth > 2:
        return
    abs_ifd = tiff_base + ifd_offset
    if abs_ifd + 2 > len(buf):
        return
    entry_count = struct.unpack_from(f"{endian}H", buf, abs_ifd)[0]
    for i in range(entry_count):
        pos = abs_ifd + 2 + i * 12
        if pos + 12 > len(buf):
            break
        tag, ftype, count, val_off = struct.unpack_from(f"{endian}HHII", buf, pos)
        tsize = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8}.get(ftype, 1)
        total = count * tsize
        data_pos = (pos + 8) if total <= 4 else (tiff_base + val_off)
        if data_pos + min(total, 512) > len(buf):
            continue
        if tag == 0x0100 and ftype in (3, 4):
            out["width_px"] = struct.unpack_from(f"{endian}H", buf, pos + 8)[0] if ftype == 3 else val_off
        elif tag == 0x0101 and ftype in (3, 4):
            out["height_px"] = struct.unpack_from(f"{endian}H", buf, pos + 8)[0] if ftype == 3 else val_off
        elif tag == 0x010E and ftype == 2:
            out["description"] = _read_ascii(buf, data_pos, count)
        elif tag == 0x010F and ftype == 2:
            out["make"] = _read_ascii(buf, data_pos, count)
        elif tag == 0x0110 and ftype == 2:
            out["model"] = _read_ascii(buf, data_pos, count)
        elif tag == 0x0131 and ftype == 2:
            out["software"] = _read_ascii(buf, data_pos, count)
        elif tag in (0x0132, 0x9003) and ftype == 2:
            dt = _read_ascii(buf, data_pos, count)
            if dt:
                out["date"] = dt[:10].replace(":", "-")
        elif tag == 0x920A and ftype == 5 and data_pos + 8 <= len(buf):
            num, den = struct.unpack_from(f"{endian}II", buf, data_pos)
            if den:
                out["focal_mm"] = round(num / den)
        elif tag == 0xA434 and ftype == 2:
            out["lens_model"] = _read_ascii(buf, data_pos, count)
        elif tag == 0x8769 and ftype == 4:
            _parse_ifd(buf, tiff_base, val_off, endian, out, depth + 1)


def extract_image_metadata(file_path: str) -> dict[str, Any]:
    """Read pixel dimensions and EXIF/TIFF IFD tags from .tif/.tiff/.jpg/.jpeg headers."""
    out: dict[str, Any] = {}
    try:
        with open(file_path, "rb") as fh:
            buf = fh.read(131072)
    except OSError:
        return out

    lower = file_path.lower()
    if lower.endswith((".tif", ".tiff")) and len(buf) >= 8:
        endian = "<" if buf[:2] == b"II" else ">" if buf[:2] == b"MM" else ""
        if endian and struct.unpack_from(f"{endian}H", buf, 2)[0] == 42:
            first_ifd = struct.unpack_from(f"{endian}I", buf, 4)[0]
            _parse_ifd(buf, 0, first_ifd, endian, out)
    elif lower.endswith((".jpg", ".jpeg")) and len(buf) >= 4 and buf[:2] == b"\xff\xd8":
        offset = 2
        while offset + 4 < len(buf):
            marker = struct.unpack_from(">H", buf, offset)[0]
            offset += 2
            if marker in (0xFFDA, 0xFFD9) or (marker & 0xFF00) != 0xFF00:
                break
            seg_len = struct.unpack_from(">H", buf, offset)[0]
            if seg_len < 2 or offset + seg_len > len(buf):
                break
            if marker in (0xFFC0, 0xFFC2) and offset + 7 <= len(buf):
                out["height_px"] = struct.unpack_from(">H", buf, offset + 3)[0]
                out["width_px"] = struct.unpack_from(">H", buf, offset + 5)[0]
            elif marker == 0xFFE1 and seg_len >= 14 and buf[offset + 2 : offset + 8] == b"Exif\x00\x00":
                tiff_base = offset + 8
                endian = "<" if buf[tiff_base : tiff_base + 2] == b"II" else ">" if buf[tiff_base : tiff_base + 2] == b"MM" else ""
                if endian:
                    first_ifd = struct.unpack_from(f"{endian}I", buf, tiff_base + 4)[0]
                    _parse_ifd(buf, tiff_base, first_ifd, endian, out)
            offset += seg_len
    return out


KNOWN_CONSTELLATIONS: dict[str, str] = {
    "M31": "Andromeda",
    "M33": "Triangulum",
    "M42": "Orion",
    "M45": "Taurus",
    "M51": "Canes Venatici",
    "M57": "Lyra",
    "M27": "Vulpecula",
    "M13": "Hercules",
    "M44": "Cancer",
    "M81": "Ursa Major",
    "M82": "Ursa Major",
    "M101": "Ursa Major",
    "M104": "Virgo",
    "NGC7000": "Cygnus",
    "NGC6992": "Cygnus",
    "NGC6960": "Cygnus",
    "NGC7293": "Aquarius",
    "NGC6543": "Draco",
    "NGC2244": "Monoceros",
    "NGC281": "Cassiopeia",
    "NGC6888": "Cygnus",
    "NGC869": "Perseus",
    "NGC884": "Perseus",
    "IC1805": "Cassiopeia",
    "IC1848": "Cassiopeia",
    "IC1396": "Cepheus",
    "IC434": "Orion",
    "SH2-155": "Cepheus",
    "SH2-129": "Cepheus",
    "VDB158": "Andromeda",
    "VDB141": "Cepheus",
    "LDN1251": "Cepheus",
    "LBN438": "Lacerta",
}


def infer_object_type(text: str) -> str:
    lower = text.lower()
    if re.search(r"\b(jupiter|júpiter|saturn|saturno|mars|marte|venus|mercury|mercurio|uranus|urano|neptune|neptuno|planet|planeta|planetary\s+imaging)\b", lower):
        return "Planet"
    if re.search(r"\b(moon|luna|lunar|sun|sol|solar|copernicus|tycho|aristarchus)\b", lower):
        return "Lunar / Solar"
    if re.search(r"\b(comet|cometa|12p|pons-brooks|tsuchinshan)\b", lower) or re.search(r"\bc/20\d{2}\b", lower):
        return "Comet"
    if (
        "planetary nebula" in lower
        or "nebulosa planetaria" in lower
        or re.search(r"\b(ring\s*nebula|dumbbell|helix|owl\s*nebula|cat.?s\s*eye|eskimo|m57|m27|m97|ngc\s?7293|ngc\s?6543|ngc\s?2392|ngc\s?3242|ngc\s?6826)\b", lower)
    ):
        return "Planetary Nebula"
    if "globular" in lower or re.search(r"\b(m13|m3|m5|m15|m22|m92|omega\s*centauri|ngc\s?5139)\b", lower):
        return "Globular Cluster"
    if (
        "open cluster" in lower
        or "cumulo abierto" in lower
        or "cúmulo abierto" in lower
        or re.search(r"\b(pleiades|pléyades|hyades|beehive|double\s*cluster|m45|m44|m35|m36|m37|m38|ngc\s?869|ngc\s?884|ngc\s?457)\b", lower)
    ):
        return "Open Cluster"
    if re.search(r"\b(cluster|cumulo|cúmulo|melotte|collinder)\b", lower):
        return "Star Cluster"
    if "spiral" in lower or "espiral" in lower or re.search(r"\b(andromeda|triangulum|whirlpool|pinwheel|sombrero|m31|m33|m51|m81|m101|m104)\b", lower):
        return "Spiral Galaxy"
    if re.search(r"\b(galaxy|galaxia|m82|m87|ngc\s?253|ngc\s?891|ngc\s?4565|markarian|leo\s*triplet)\b", lower):
        return "Galaxy"
    if "veil" in lower or "supernova" in lower or "cygnus loop" in lower or re.search(r"\b(crab|m1|ngc\s?6992|ngc\s?6960|ic\s?443|sh2-240)\b", lower):
        return "Supernova Remnant"
    if "iris" in lower or "witch head" in lower or "reflection" in lower or "reflexion" in lower or re.search(r"\b(m78|ngc\s?7023|ic\s?2118|vdb\s?\d+)\b", lower):
        return "Reflection Nebula"
    if "dark" in lower or "oscura" in lower or re.search(r"\b(horsehead|barnard|ldn\s?\d+|b\d{2,3})\b", lower):
        return "Dark Nebula"
    if re.search(r"\b(nebula|nebulosa|orion|heart|soul|rosette|eagle|lagoon|trifid|pacman|california|cave|elephant|m42|m16|m17|m8|m20|ngc\s?7000|ic\s?1805|ic\s?1848|ic\s?1396|ngc\s?2244|ngc\s?281|ngc\s?6888|sh2-)\b", lower):
        return "Emission Nebula"
    return "Images"


def _step_sort_key(rel_subpath: str) -> tuple[Any, ...]:
    norm = rel_subpath.replace("\\", "/").strip("/")
    dir_part, fname = os.path.split(norm)
    stem, _ = os.path.splitext(fname)
    lower = re.sub(r"[_/\\.-]+", " ", norm.lower())

    tier = 1
    if re.search(r"\b(final|finished|export|output|publish|last|ready)\b", lower):
        tier = 3
    elif re.search(r"\b(stack|master|wbpp|processed|stretch|wavelet|sharpen|denoise)\b", lower):
        tier = 2
    elif re.search(r"\b(raw|light|lights|dark|darks|flat|flats|bias|cal|calibrated|autorun|plan|capture|ser|draft|temp|tmp)\b", lower):
        tier = 0

    def nat(s: str) -> tuple[tuple[int, Any], ...]:
        return tuple((0, int(tok)) if tok.isdigit() else (1, tok.lower()) for tok in re.split(r"(\d+)", s) if tok)

    return (tier, nat(dir_part), nat(stem), fname.lower())


def _normalize_designation(raw: str) -> str:
    compact = re.sub(r"\s+", "", raw.strip())
    vdb_m = re.match(r"^vdb(\d+)$", compact, re.IGNORECASE)
    if vdb_m:
        return f"VdB {vdb_m.group(1)}"
    sh2_m = re.match(r"^sh2-?(\d+)$", compact, re.IGNORECASE)
    if sh2_m:
        return f"Sh2-{sh2_m.group(1)}"
    messier_m = re.match(r"^m(\d+)$", compact, re.IGNORECASE)
    if messier_m:
        return f"M{messier_m.group(1)}"
    cat_m = re.match(r"^(ngc|ic|ldn|lbn|abell|barnard)(\d+)$", compact, re.IGNORECASE)
    if cat_m:
        pfx = cat_m.group(1).upper() if len(cat_m.group(1)) <= 3 else cat_m.group(1).capitalize()
        return f"{pfx} {cat_m.group(2)}"
    return re.sub(r"\s+", " ", raw.strip()).upper()


AUTO_FILES_DIR = "_AstroHomeSuite_Data"
LEGACY_AUTO_FILES_DIRS = ("_AstroHomeSuite_Data", "AutoPixExplorerFiles")


def _is_auto_files_dir(name: str) -> bool:
    s = str(name or "").strip().lower()
    return s in {d.lower() for d in LEGACY_AUTO_FILES_DIRS}


def _is_manifest_filename(fname: str) -> bool:
    return bool(re.match(r"^dso[_-]manifest_.*.csv$", fname.strip(), re.IGNORECASE))


def _is_thumbnail_filename(fname: str) -> bool:
    return bool(re.match(r"^dso[_-]thumbnail_.*.(?:jpe?g)$", fname.strip(), re.IGNORECASE))


def _is_zoom_filename(fname: str) -> bool:
    return bool(re.match(r"^dso[_-]zoom_.*.(?:jpe?g)$", fname.strip(), re.IGNORECASE))


def _is_metadata_filename(fname: str) -> bool:
    return fname.strip().lower() == "dso_metadata.json"


def _is_generated_object_artifact(fname: str) -> bool:
    return (
        _is_manifest_filename(fname)
        or _is_thumbnail_filename(fname)
        or _is_zoom_filename(fname)
        or _is_metadata_filename(fname)
    )


def _get_auto_files_dir(obj_dir: str, create: bool = False) -> str:
    clean_dir = _resolve_clean_dir(obj_dir) if "_resolve_clean_dir" in globals() else obj_dir
    if not clean_dir:
        return ""
    auto_dir = os.path.join(clean_dir, AUTO_FILES_DIR)
    if create:
        try:
            os.makedirs(auto_dir, exist_ok=True)
        except OSError:
            try:
                os.makedirs(normalize_win_path(auto_dir), exist_ok=True)
            except OSError:
                pass
    return auto_dir


def migrate_object_generated_files_to_auto_dir(obj_dir: str) -> int:
    """Move legacy generated .jpg/.json/.csv files from obj_dir root and legacy AutoPixExplorerFiles/ into obj_dir/_AstroHomeSuite_Data/."""
    clean_dir = _resolve_clean_dir(obj_dir) if "_resolve_clean_dir" in globals() else obj_dir
    if not clean_dir or not os.path.isdir(clean_dir):
        return 0
    auto_dir = _get_auto_files_dir(clean_dir, create=True)
    moved = 0

    # 1. Migrate files from legacy AutoPixExplorerFiles directory
    legacy_dir = os.path.join(clean_dir, "AutoPixExplorerFiles")
    if os.path.isdir(legacy_dir) and os.path.abspath(legacy_dir) != os.path.abspath(auto_dir):
        try:
            for entry in sorted(os.listdir(legacy_dir)):
                src_p = os.path.join(legacy_dir, entry)
                if not os.path.isfile(src_p):
                    continue
                dst_p = os.path.join(auto_dir, entry)
                try:
                    if os.path.isfile(dst_p) and os.path.getsize(dst_p) > 0:
                        try:
                            src_mtime = os.path.getmtime(src_p)
                            dst_mtime = os.path.getmtime(dst_p)
                        except OSError:
                            src_mtime, dst_mtime = 0.0, 0.0
                        if src_mtime > dst_mtime + 1.0:
                            try:
                                os.replace(src_p, dst_p)
                            except OSError:
                                shutil.copy2(src_p, dst_p)
                                os.unlink(src_p)
                        else:
                            os.unlink(src_p)
                        moved += 1
                    else:
                        try:
                            os.replace(src_p, dst_p)
                        except OSError:
                            shutil.copy2(src_p, dst_p)
                            os.unlink(src_p)
                        moved += 1
                except OSError:
                    pass
            try:
                if not os.listdir(legacy_dir):
                    os.rmdir(legacy_dir)
            except OSError:
                pass
        except OSError:
            pass

    # 2. Migrate legacy files from root of clean_dir
    try:
        entries = sorted(os.listdir(clean_dir))
    except OSError:
        return moved
    legacy_files: list[str] = []
    for entry in entries:
        if entry.startswith(".") or _is_auto_files_dir(entry):
            continue
        if not _is_generated_object_artifact(entry):
            continue
        src_p = os.path.join(clean_dir, entry)
        if os.path.isfile(src_p):
            legacy_files.append(entry)
    if not legacy_files:
        return moved
    for entry in legacy_files:
        src_p = os.path.join(clean_dir, entry)
        dst_p = os.path.join(auto_dir, entry)
        try:
            if os.path.isfile(dst_p) and os.path.getsize(dst_p) > 0:
                try:
                    src_mtime = os.path.getmtime(src_p)
                    dst_mtime = os.path.getmtime(dst_p)
                except OSError:
                    src_mtime, dst_mtime = 0.0, 0.0
                if src_mtime > dst_mtime + 1.0:
                    try:
                        os.replace(src_p, dst_p)
                    except OSError:
                        shutil.copy2(src_p, dst_p)
                        os.unlink(src_p)
                else:
                    os.unlink(src_p)
                moved += 1
            else:
                try:
                    os.replace(src_p, dst_p)
                except OSError:
                    shutil.copy2(src_p, dst_p)
                    os.unlink(src_p)
                moved += 1
        except OSError:
            pass
    return moved


def _tiff_read_uint_list(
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


def _tiff_decompress_packbits(data: bytes) -> bytes:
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


def _tiff_decompress_lzw_variant(data: bytes, early_change: int = 1) -> bytes:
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
        if old_entry and t_len < 4096:
            table.append(old_entry + entry[:1])
            new_len = len(table)
            if new_len == (1 << code_size) - early_change and code_size < 12:
                code_size += 1
        old_entry = entry

    return bytes(out)


def _tiff_decompress_lzw(data: bytes, expected_min_len: int = 0) -> bytes:
    res = _tiff_decompress_lzw_variant(data, early_change=1)
    if expected_min_len > 0 and len(res) < expected_min_len:
        alt = _tiff_decompress_lzw_variant(data, early_change=0)
        if len(alt) > len(res):
            return alt
    return res


def _tiff_apply_predictor(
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


def decode_tiff_to_rgb_rows(
    file_path: str, max_dim: int = 0, exact_width: int = 0
) -> Optional[tuple[int, int, list[bytes]]]:
    """Zero-dependency pure Python decoder for Uncompressed, LZW, DEFLATE, and PackBits 8/16/32/64-bit int & float RGB/RGBA/Gray TIFFs."""
    open_path = file_path if (os.name != "nt" or len(file_path) < 240) else normalize_win_path(file_path)
    try:
        with open(open_path, "rb") as fh:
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
                vals = _tiff_read_uint_list(fh, ftype, int(count), val_bytes, endian, is_bigtiff=is_bigtiff)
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

            if exact_width > 0:
                out_w = int(exact_width)
                out_h = max(1, int(round(height * (float(out_w) / float(width)))))
            else:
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
                    dec = _tiff_decompress_lzw(raw_chunk, expected_min_len=expected_bytes)
                elif compression == 32773:
                    dec = _tiff_decompress_packbits(raw_chunk)
                else:
                    dec = b""
                if dec and predictor in (2, 3):
                    stride = samples_per_pixel if planar_config == 1 else 1
                    dec = _tiff_apply_predictor(dec, predictor, bps, stride, chunk_pixels_w, chunk_row_len, endian)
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
                        v = (max(0.0, min(1.0, (v - black_pt) / span_pt))) ** 0.42
                    else:
                        v = max(0.0, min(1.0, v))
                    u8 = int(round(v * 255.0))
                    if invert_gray:
                        u8 = 255 - u8
                    out_row[i_v] = max(0, min(255, u8))
                rows_out.append(bytes(out_row))

            return out_w, len(rows_out), rows_out
    except Exception:
        return None


def _write_rgb_bmp_file(bmp_path: str, width: int, height: int, rgb_rows: list[bytes]) -> None:
    row_bytes = width * 3
    pad_len = (4 - (row_bytes % 4)) % 4
    pad = b"\x00" * pad_len
    img_size = (row_bytes + pad_len) * height
    file_size = 54 + img_size
    file_hdr = struct.pack("<2sIHHI", b"BM", file_size, 0, 0, 54)
    info_hdr = struct.pack("<IIIHHIIIIII", 40, width, height, 1, 24, 0, img_size, 2835, 2835, 0, 0)
    with open(bmp_path, "wb") as fh:
        fh.write(file_hdr)
        fh.write(info_hdr)
        for y in range(height - 1, -1, -1):
            src = rgb_rows[y]
            bgr = bytearray(row_bytes)
            bgr[0::3] = src[2::3]
            bgr[1::3] = src[1::3]
            bgr[2::3] = src[0::3]
            fh.write(bgr)
            if pad_len:
                fh.write(pad)


def _resize_to_jpg_via_windows_dotnet(src_path: str, dst_jpg: str, target_width: int = 450) -> bool:
    if os.name != "nt":
        return False
    try:
        disp_src = to_display_path(src_path)
        src_arg = disp_src if os.path.isfile(disp_src) else normalize_win_path(src_path)
        ps_script = (
            "$src = $env:AV_TH_SRC; $dst = $env:AV_TH_DST; $tw = [int]$env:AV_TH_W; "
            "$done = $false; "
            "try { "
            "  Add-Type -AssemblyName System.Drawing; "
            "  $img = [System.Drawing.Image]::FromFile($src); "
            "  try { "
            "    $w = [Math]::Max(1, $img.Width); $h = [Math]::Max(1, $img.Height); "
            "    $nw = $tw; $nh = [Math]::Max(1, [int][Math]::Round($h * ($tw / [double]$w))); "
            "    $thumb = New-Object System.Drawing.Bitmap($nw, $nh); "
            "    try { "
            "      $g = [System.Drawing.Graphics]::FromImage($thumb); "
            "      try { "
            "        $g.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic; "
            "        $g.DrawImage($img, 0, 0, $nw, $nh); "
            "      } finally { $g.Dispose() } "
            "      $codec = [System.Drawing.Imaging.ImageCodecInfo]::GetImageEncoders() | Where-Object { $_.MimeType -eq 'image/jpeg' } | Select-Object -First 1; "
            "      if ($codec) { "
            "        $ep = New-Object System.Drawing.Imaging.EncoderParameters(1); "
            "        $ep.Param[0] = New-Object System.Drawing.Imaging.EncoderParameter([System.Drawing.Imaging.Encoder]::Quality, 85L); "
            "        $thumb.Save($dst, $codec, $ep); "
            "      } else { "
            "        $thumb.Save($dst, [System.Drawing.Imaging.ImageFormat]::Jpeg); "
            "      } "
            "      $done = $true; "
            "    } finally { $thumb.Dispose() } "
            "  } finally { $img.Dispose() } "
            "} catch {}; "
            "if (-not $done) { "
            "  try { "
            "    Add-Type -AssemblyName WindowsBase, PresentationCore; "
            "    $stream = [System.IO.File]::OpenRead($src); "
            "    try { "
            "      $dec = [System.Windows.Media.Imaging.BitmapDecoder]::Create($stream, [System.Windows.Media.Imaging.BitmapCreateOptions]::PreservePixelFormat, [System.Windows.Media.Imaging.BitmapCacheOption]::OnLoad); "
            "      $frame = $dec.Frames[0]; "
            "      $w = [Math]::Max(1, $frame.PixelWidth); "
            "      $s = ($tw + 0.0001) / [double]$w; "
            "      $bmp = New-Object System.Windows.Media.Imaging.TransformedBitmap($frame, (New-Object System.Windows.Media.ScaleTransform($s, $s))); "
            "      $enc = New-Object System.Windows.Media.Imaging.JpegBitmapEncoder; "
            "      $enc.QualityLevel = 85; "
            "      $enc.Frames.Add([System.Windows.Media.Imaging.BitmapFrame]::Create($bmp)); "
            "      $out = [System.IO.File]::Create($dst); "
            "      try { $enc.Save($out); $done = $true } finally { $out.Dispose() } "
            "    } finally { $stream.Dispose() } "
            "  } catch {} "
            "}"
        )
        env = os.environ.copy()
        env["AV_TH_SRC"] = src_arg
        env["AV_TH_DST"] = dst_jpg
        env["AV_TH_W"] = str(target_width)
        cflags = 0x08000000 if os.name == "nt" else 0
        proc = subprocess.run(
            ["powershell", "-NoLogo", "-NoProfile", "-STA", "-Command", ps_script],
            capture_output=True,
            text=True,
            env=env,
            timeout=25,
            creationflags=cflags,
        )
        return proc.returncode == 0 and os.path.isfile(dst_jpg) and os.path.getsize(dst_jpg) > 0
    except Exception:
        return False


def _resize_to_jpg_via_cli(src_path: str, dst_jpg: str, target_width: int = 450) -> bool:
    for tool in ("magick", "convert"):
        exe = shutil.which(tool)
        if exe:
            try:
                cmd = [exe, src_path, "-auto-orient", "-resize", f"{target_width}x", "-quality", "85", f"jpeg:{dst_jpg}"]
                proc = subprocess.run(cmd, capture_output=True, timeout=25)
                if proc.returncode == 0 and os.path.isfile(dst_jpg) and os.path.getsize(dst_jpg) > 0:
                    return True
            except Exception:
                pass
    ffmpeg_exe = shutil.which("ffmpeg")
    if ffmpeg_exe:
        try:
            cmd = [ffmpeg_exe, "-y", "-i", src_path, "-vf", f"scale={target_width}:-2", "-q:v", "3", dst_jpg]
            proc = subprocess.run(cmd, capture_output=True, timeout=25)
            if proc.returncode == 0 and os.path.isfile(dst_jpg) and os.path.getsize(dst_jpg) > 0:
                return True
        except Exception:
            pass
    return False


def generate_450px_jpeg_thumbnail(source_path: str, dest_jpg_path: str, target_width: int = 450) -> bool:
    """Create a 450px-wide JPEG thumbnail (preserving aspect ratio) from any astro image or TIFF."""
    if not source_path or not os.path.isfile(source_path):
        return False
    dest_dir = os.path.dirname(dest_jpg_path)
    if dest_dir:
        os.makedirs(dest_dir, exist_ok=True)
    fd, tmp_jpg = tempfile.mkstemp(prefix=".dso_thumb_", suffix=".jpg", dir=dest_dir or None)
    os.close(fd)
    tmp_bmp = ""
    try:
        ext = os.path.splitext(source_path)[1].lower()
        ok = False

        if ext in (".tif", ".tiff"):
            decoded = decode_tiff_to_rgb_rows(source_path, exact_width=target_width)
            if decoded is not None:
                out_w, out_h, rows_out = decoded
                try:
                    from PIL import Image  # type: ignore

                    im = Image.frombytes("RGB", (out_w, out_h), b"".join(rows_out))
                    im.save(tmp_jpg, format="JPEG", quality=85, optimize=True)
                    ok = os.path.isfile(tmp_jpg) and os.path.getsize(tmp_jpg) > 0
                except Exception:
                    ok = False
                if not ok:
                    fd_b, tmp_bmp = tempfile.mkstemp(prefix=".dso_thumb_bmp_", suffix=".bmp", dir=dest_dir or None)
                    os.close(fd_b)
                    _write_rgb_bmp_file(tmp_bmp, out_w, out_h, rows_out)
                    ok = _resize_to_jpg_via_windows_dotnet(tmp_bmp, tmp_jpg, target_width) or _resize_to_jpg_via_cli(
                        tmp_bmp, tmp_jpg, target_width
                    )

        if not ok:
            try:
                from PIL import Image, ImageOps  # type: ignore

                with Image.open(source_path) as im:
                    im = ImageOps.exif_transpose(im)
                    if im.mode.startswith("I") or im.mode == "F":
                        extrema = im.getextrema()
                        if isinstance(extrema, tuple) and len(extrema) == 2:
                            lo, hi = float(extrema[0]), float(extrema[1])
                            span = max(1e-7, hi - lo)
                            im = im.point(lambda x: max(0, min(255, int(round(((x - lo) / span) * 255.0)))), "L")
                    im = im.convert("RGB")
                    new_h = max(1, int(round(im.height * (float(target_width) / float(max(1, im.width))))))
                    resample = Image.Resampling.LANCZOS if hasattr(Image, "Resampling") else Image.LANCZOS
                    im = im.resize((int(target_width), new_h), resample)
                    im.save(tmp_jpg, format="JPEG", quality=85, optimize=True)
                ok = os.path.isfile(tmp_jpg) and os.path.getsize(tmp_jpg) > 0
            except Exception:
                ok = False

        if not ok:
            ok = _resize_to_jpg_via_windows_dotnet(source_path, tmp_jpg, target_width) or _resize_to_jpg_via_cli(
                source_path, tmp_jpg, target_width
            )

        if ok and os.path.isfile(tmp_jpg) and os.path.getsize(tmp_jpg) > 0:
            os.replace(tmp_jpg, dest_jpg_path)
            return True
        return False
    except Exception:
        return False
    finally:
        for junk in (tmp_jpg, tmp_bmp):
            if junk and os.path.exists(junk):
                try:
                    os.unlink(junk)
                except OSError:
                    pass


def find_object_root_thumbnail(
    obj_dir: str, folder_key: str = "", folder_safe: str = "", auto_dir_only: bool = False
) -> str:
    """Locate generated thumbnail in _AstroHomeSuite_Data (preferring dso_thumbnail_*), with legacy root fallback."""
    clean_dir = _resolve_clean_dir(obj_dir) if "_resolve_clean_dir" in globals() else obj_dir
    if not clean_dir or not os.path.isdir(clean_dir):
        return ""
    preferred_names: list[str] = []
    for k in (folder_key, folder_safe):
        if k:
            preferred_names.append(f"dso_thumbnail_{k}.jpg")
            preferred_names.append(f"dso_thumbnail_{k}.jpeg")

    search_dirs: list[tuple[str, bool]] = []
    for d_name in LEGACY_AUTO_FILES_DIRS:
        a_dir = os.path.join(clean_dir, d_name)
        if os.path.isdir(a_dir):
            search_dirs.append((a_dir, True))
    if not auto_dir_only:
        search_dirs.append((clean_dir, False))

    other_jpgs: list[str] = []
    for s_dir, is_auto in search_dirs:
        for cand_name in preferred_names:
            cand = os.path.join(s_dir, cand_name)
            if os.path.isfile(cand) and os.path.getsize(cand) > 0:
                return cand
        try:
            entries = sorted(os.listdir(s_dir))
        except OSError:
            continue
        for entry in entries:
            if entry.startswith("."):
                continue
            full_p = os.path.join(s_dir, entry)
            if not os.path.isfile(full_p) or os.path.getsize(full_p) <= 0:
                continue
            if _is_thumbnail_filename(entry):
                return full_p
            if not is_auto and entry.lower().endswith((".jpg", ".jpeg")) and not _is_zoom_filename(entry):
                other_jpgs.append(full_p)
    return other_jpgs[0] if other_jpgs else ""


def ensure_object_root_thumbnail(
    obj_dir: str,
    folder_key: str,
    folder_safe: str,
    source_image_path: str,
    walk_root: str = "",
    target_width: int = 450,
    force_rebuild: bool = False,
) -> str:
    """Return existing _AstroHomeSuite_Data thumbnail if up-to-date, else generate 450px .jpg inside _AstroHomeSuite_Data (preferring dso_zoom_<folder>.jpg as source)."""
    clean_dir = _resolve_clean_dir(obj_dir) if "_resolve_clean_dir" in globals() else obj_dir
    if not clean_dir or not os.path.isdir(clean_dir):
        return ""
    migrate_object_generated_files_to_auto_dir(clean_dir)

    # Prefer generating thumbnails from dso_zoom_<folder>.jpg whenever it exists
    preferred_src = source_image_path if (source_image_path and os.path.isfile(source_image_path)) else ""
    if not preferred_src or not _is_zoom_filename(os.path.basename(preferred_src)):
        existing_zoom = find_object_root_zoom_jpg(clean_dir, folder_key, folder_safe, auto_dir_only=True)
        if existing_zoom and os.path.isfile(existing_zoom) and os.path.getsize(existing_zoom) > 0:
            preferred_src = existing_zoom

    existing_auto = find_object_root_thumbnail(clean_dir, folder_key, folder_safe, auto_dir_only=True)
    if existing_auto and os.path.isfile(existing_auto) and os.path.getsize(existing_auto) > 0 and not force_rebuild:
        if not preferred_src:
            return to_windows_rel_path(_safe_relpath(existing_auto, walk_root)) if walk_root else existing_auto
        try:
            if os.path.getmtime(preferred_src) <= os.path.getmtime(existing_auto) + 2.0:
                return to_windows_rel_path(_safe_relpath(existing_auto, walk_root)) if walk_root else existing_auto
        except OSError:
            return to_windows_rel_path(_safe_relpath(existing_auto, walk_root)) if walk_root else existing_auto

    if preferred_src and os.path.isfile(preferred_src):
        auto_dir = _get_auto_files_dir(clean_dir, create=True)
        thumb_name = f"dso_thumbnail_{folder_key or folder_safe}.jpg"
        dest_path = os.path.join(auto_dir, thumb_name)
        if generate_450px_jpeg_thumbnail(preferred_src, dest_path, target_width=target_width):
            return to_windows_rel_path(_safe_relpath(dest_path, walk_root)) if walk_root else dest_path
    if existing_auto and os.path.isfile(existing_auto):
        return to_windows_rel_path(_safe_relpath(existing_auto, walk_root)) if walk_root else existing_auto
    fallback = find_object_root_thumbnail(clean_dir, folder_key, folder_safe, auto_dir_only=False)
    if fallback:
        return to_windows_rel_path(_safe_relpath(fallback, walk_root)) if walk_root else fallback
    return ""


def _convert_to_hq_jpg_via_windows_dotnet(
    src_path: str, dst_jpg: str, max_dim: int = 4096, quality: int = 95
) -> bool:
    if os.name != "nt":
        return False
    try:
        disp_src = to_display_path(src_path)
        src_arg = disp_src if os.path.isfile(disp_src) else normalize_win_path(src_path)
        ps_script = (
            "$src = $env:AV_ZM_SRC; $dst = $env:AV_ZM_DST; $md = [int]$env:AV_ZM_MAX; $q = [long]$env:AV_ZM_Q; "
            "$done = $false; "
            "try { "
            "  Add-Type -AssemblyName System.Drawing; "
            "  $img = [System.Drawing.Image]::FromFile($src); "
            "  try { "
            "    $w = [Math]::Max(1, $img.Width); $h = [Math]::Max(1, $img.Height); "
            "    $nw = $w; $nh = $h; "
            "    if ($md -gt 0 -and [Math]::Max($w, $h) -gt $md) { "
            "      $s = $md / [double][Math]::Max($w, $h); "
            "      $nw = [Math]::Max(1, [int][Math]::Round($w * $s)); "
            "      $nh = [Math]::Max(1, [int][Math]::Round($h * $s)); "
            "    } "
            "    $bmp = New-Object System.Drawing.Bitmap($nw, $nh); "
            "    try { "
            "      $g = [System.Drawing.Graphics]::FromImage($bmp); "
            "      try { "
            "        $g.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic; "
            "        $g.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::HighQuality; "
            "        $g.DrawImage($img, 0, 0, $nw, $nh); "
            "      } finally { $g.Dispose() } "
            "      $codec = [System.Drawing.Imaging.ImageCodecInfo]::GetImageEncoders() | Where-Object { $_.MimeType -eq 'image/jpeg' } | Select-Object -First 1; "
            "      if ($codec) { "
            "        $ep = New-Object System.Drawing.Imaging.EncoderParameters(1); "
            "        $ep.Param[0] = New-Object System.Drawing.Imaging.EncoderParameter([System.Drawing.Imaging.Encoder]::Quality, $q); "
            "        $bmp.Save($dst, $codec, $ep); "
            "      } else { "
            "        $bmp.Save($dst, [System.Drawing.Imaging.ImageFormat]::Jpeg); "
            "      } "
            "      $done = $true; "
            "    } finally { $bmp.Dispose() } "
            "  } finally { $img.Dispose() } "
            "} catch {}; "
            "if (-not $done) { "
            "  try { "
            "    Add-Type -AssemblyName WindowsBase, PresentationCore; "
            "    $stream = [System.IO.File]::OpenRead($src); "
            "    try { "
            "      $dec = [System.Windows.Media.Imaging.BitmapDecoder]::Create($stream, [System.Windows.Media.Imaging.BitmapCreateOptions]::PreservePixelFormat, [System.Windows.Media.Imaging.BitmapCacheOption]::OnLoad); "
            "      $frame = $dec.Frames[0]; "
            "      $w = [Math]::Max(1, $frame.PixelWidth); $h = [Math]::Max(1, $frame.PixelHeight); "
            "      $target = $frame; "
            "      if ($md -gt 0 -and [Math]::Max($w, $h) -gt $md) { "
            "        $s = $md / [double][Math]::Max($w, $h); "
            "        $target = New-Object System.Windows.Media.Imaging.TransformedBitmap($frame, (New-Object System.Windows.Media.ScaleTransform($s, $s))); "
            "      } "
            "      $enc = New-Object System.Windows.Media.Imaging.JpegBitmapEncoder; "
            "      $enc.QualityLevel = [int]$q; "
            "      $enc.Frames.Add([System.Windows.Media.Imaging.BitmapFrame]::Create($target)); "
            "      $out = [System.IO.File]::Create($dst); "
            "      try { $enc.Save($out); $done = $true } finally { $out.Dispose() } "
            "    } finally { $stream.Dispose() } "
            "  } catch {} "
            "}"
        )
        env = os.environ.copy()
        env["AV_ZM_SRC"] = src_arg
        env["AV_ZM_DST"] = dst_jpg
        env["AV_ZM_MAX"] = str(max_dim)
        env["AV_ZM_Q"] = str(quality)
        cflags = 0x08000000 if os.name == "nt" else 0
        proc = subprocess.run(
            ["powershell", "-NoLogo", "-NoProfile", "-STA", "-Command", ps_script],
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
            creationflags=cflags,
        )
        return proc.returncode == 0 and os.path.isfile(dst_jpg) and os.path.getsize(dst_jpg) > 0
    except Exception:
        return False


def _convert_to_hq_jpg_via_cli(
    src_path: str, dst_jpg: str, max_dim: int = 4096, quality: int = 95
) -> bool:
    for tool in ("magick", "convert"):
        exe = shutil.which(tool)
        if exe:
            try:
                cmd = [
                    exe,
                    src_path,
                    "-auto-orient",
                    "-resize",
                    f"{max_dim}x{max_dim}>",
                    "-sampling-factor",
                    "4:4:4",
                    "-quality",
                    str(quality),
                    f"jpeg:{dst_jpg}",
                ]
                proc = subprocess.run(cmd, capture_output=True, timeout=60)
                if proc.returncode == 0 and os.path.isfile(dst_jpg) and os.path.getsize(dst_jpg) > 0:
                    return True
            except Exception:
                pass
    ffmpeg_exe = shutil.which("ffmpeg")
    if ffmpeg_exe:
        try:
            vf = f"scale='min({max_dim},iw)':'min({max_dim},ih)':force_original_aspect_ratio=decrease"
            cmd = [ffmpeg_exe, "-y", "-i", src_path, "-vf", vf, "-q:v", "2", dst_jpg]
            proc = subprocess.run(cmd, capture_output=True, timeout=60)
            if proc.returncode == 0 and os.path.isfile(dst_jpg) and os.path.getsize(dst_jpg) > 0:
                return True
        except Exception:
            pass
    return False


def generate_high_quality_zoom_jpeg(
    source_path: str, dest_jpg_path: str, max_dim: int = 4096, quality: int = 95
) -> bool:
    """Create a high-quality JPEG (up to max_dim on longest edge, quality 95) from a .tif/.tiff for fast zoom loading."""
    if not source_path or not os.path.isfile(source_path):
        return False
    dest_dir = os.path.dirname(dest_jpg_path)
    if dest_dir:
        os.makedirs(dest_dir, exist_ok=True)
    fd, tmp_jpg = tempfile.mkstemp(prefix=".dso_zoom_", suffix=".jpg", dir=dest_dir or None)
    os.close(fd)
    tmp_bmp = ""
    try:
        ext = os.path.splitext(source_path)[1].lower()
        ok = False

        if ext in (".tif", ".tiff", ".xisf", ".xsif"):
            if ext in (".xisf", ".xsif"):
                try:
                    from xisf_reader import decode_xisf_to_rgb_rows

                    decoded = decode_xisf_to_rgb_rows(source_path, max_dim=max_dim, stretch_mode="linked")
                except Exception:
                    decoded = None
            else:
                decoded = decode_tiff_to_rgb_rows(source_path, max_dim=max_dim)
            if decoded is not None:
                out_w, out_h, rows_out = decoded
                try:
                    from PIL import Image  # type: ignore

                    im = Image.frombytes("RGB", (out_w, out_h), b"".join(rows_out))
                    im.save(tmp_jpg, format="JPEG", quality=quality, subsampling=0, optimize=True)
                    ok = os.path.isfile(tmp_jpg) and os.path.getsize(tmp_jpg) > 0
                except Exception:
                    ok = False
                if not ok:
                    fd_b, tmp_bmp = tempfile.mkstemp(prefix=".dso_zoom_bmp_", suffix=".bmp", dir=dest_dir or None)
                    os.close(fd_b)
                    _write_rgb_bmp_file(tmp_bmp, out_w, out_h, rows_out)
                    ok = _convert_to_hq_jpg_via_windows_dotnet(
                        tmp_bmp, tmp_jpg, max_dim=0, quality=quality
                    ) or _convert_to_hq_jpg_via_cli(tmp_bmp, tmp_jpg, max_dim=max_dim, quality=quality)

        if not ok:
            try:
                from PIL import Image, ImageOps  # type: ignore

                with Image.open(source_path) as im:
                    im = ImageOps.exif_transpose(im)
                    if im.mode.startswith("I") or im.mode == "F":
                        extrema = im.getextrema()
                        if isinstance(extrema, tuple) and len(extrema) == 2:
                            lo, hi = float(extrema[0]), float(extrema[1])
                            span = max(1e-7, hi - lo)
                            im = im.point(lambda x: max(0, min(255, int(round(((x - lo) / span) * 255.0)))), "L")
                    im = im.convert("RGB")
                    if max_dim > 0 and max(im.width, im.height) > max_dim:
                        resample = Image.Resampling.LANCZOS if hasattr(Image, "Resampling") else Image.LANCZOS
                        im.thumbnail((int(max_dim), int(max_dim)), resample)
                    im.save(tmp_jpg, format="JPEG", quality=quality, subsampling=0, optimize=True)
                ok = os.path.isfile(tmp_jpg) and os.path.getsize(tmp_jpg) > 0
            except Exception:
                ok = False

        if not ok:
            ok = _convert_to_hq_jpg_via_windows_dotnet(
                source_path, tmp_jpg, max_dim=max_dim, quality=quality
            ) or _convert_to_hq_jpg_via_cli(source_path, tmp_jpg, max_dim=max_dim, quality=quality)

        if ok and os.path.isfile(tmp_jpg) and os.path.getsize(tmp_jpg) > 0:
            os.replace(tmp_jpg, dest_jpg_path)
            return True
        return False
    except Exception:
        return False
    finally:
        for junk in (tmp_jpg, tmp_bmp):
            if junk and os.path.exists(junk):
                try:
                    os.unlink(junk)
                except OSError:
                    pass


def _build_zoom_jpg_filename(
    folder_key: str, folder_safe: str, source_tif_path: str = "", is_primary: bool = True
) -> str:
    if not is_primary and source_tif_path:
        stem = os.path.splitext(os.path.basename(source_tif_path))[0]
        safe_stem = re.sub(r"[^A-Za-z0-9_-]+", "_", stem).strip("_")
        if safe_stem:
            return f"dso_zoom_{safe_stem}.jpg"
    return f"dso_zoom_{folder_key or folder_safe or 'target'}.jpg"


def find_object_root_zoom_jpg(
    obj_dir: str,
    folder_key: str = "",
    folder_safe: str = "",
    source_tif_path: str = "",
    is_primary: bool = True,
    auto_dir_only: bool = False,
) -> str:
    """Locate an existing high-quality zoom .jpg inside _AstroHomeSuite_Data (with legacy root fallback)."""
    clean_dir = _resolve_clean_dir(obj_dir) if "_resolve_clean_dir" in globals() else obj_dir
    if not clean_dir or not os.path.isdir(clean_dir):
        return ""
    preferred_names: list[str] = []
    if not is_primary and source_tif_path:
        stem = os.path.splitext(os.path.basename(source_tif_path))[0]
        safe_stem = re.sub(r"[^A-Za-z0-9_-]+", "_", stem).strip("_")
        if safe_stem:
            preferred_names.extend([f"dso_zoom_{safe_stem}.jpg", f"dso_zoom_{safe_stem}.jpeg"])
    else:
        for k in (folder_key, folder_safe):
            if k:
                preferred_names.append(f"dso_zoom_{k}.jpg")
                preferred_names.append(f"dso_zoom_{k}.jpeg")

    search_dirs: list[str] = []
    for d_name in LEGACY_AUTO_FILES_DIRS:
        a_dir = os.path.join(clean_dir, d_name)
        if os.path.isdir(a_dir):
            search_dirs.append(a_dir)
    if not auto_dir_only:
        search_dirs.append(clean_dir)

    for s_dir in search_dirs:
        for cand_name in preferred_names:
            cand = os.path.join(s_dir, cand_name)
            if os.path.isfile(cand) and os.path.getsize(cand) > 0:
                return cand
        if is_primary:
            try:
                entries = sorted(os.listdir(s_dir))
            except OSError:
                continue
            for entry in entries:
                if entry.startswith("."):
                    continue
                full_p = os.path.join(s_dir, entry)
                if os.path.isfile(full_p) and os.path.getsize(full_p) > 0 and _is_zoom_filename(entry):
                    return full_p
    return ""


def _get_file_sig(file_path: str) -> tuple[int, int]:
    if not file_path or not os.path.isfile(file_path):
        return (0, 0)
    try:
        st = os.stat(file_path)
        return (int(st.st_size), int(round(st.st_mtime * 1000)))
    except OSError:
        return (0, 0)


def ensure_object_root_zoom_jpg(
    obj_dir: str,
    folder_key: str,
    folder_safe: str,
    source_image_path: str,
    walk_root: str = "",
    max_dim: int = 4096,
    quality: int = 95,
    is_primary: bool = True,
    force_rebuild: bool = False,
) -> str:
    """Return existing zoom .jpg inside _AstroHomeSuite_Data, or copy .jpg directly / convert .tif from the source image."""
    clean_dir = _resolve_clean_dir(obj_dir) if "_resolve_clean_dir" in globals() else obj_dir
    if not clean_dir or not os.path.isdir(clean_dir):
        return ""
    migrate_object_generated_files_to_auto_dir(clean_dir)
    existing = find_object_root_zoom_jpg(
        clean_dir,
        folder_key,
        folder_safe,
        source_tif_path=source_image_path,
        is_primary=is_primary,
        auto_dir_only=True,
    )
    src_exists = bool(source_image_path and os.path.isfile(source_image_path))
    src_ext = os.path.splitext(source_image_path)[1].lower() if src_exists else ""
    src_is_jpg = src_ext in (".jpg", ".jpeg", ".jfif")
    if not force_rebuild and existing and os.path.isfile(existing) and os.path.getsize(existing) > 0:
        if not src_exists:
            return to_windows_rel_path(_safe_relpath(existing, walk_root)) if walk_root else existing
        try:
            if src_is_jpg:
                if (
                    os.path.getsize(source_image_path) == os.path.getsize(existing)
                    and abs(os.path.getmtime(source_image_path) - os.path.getmtime(existing)) <= 2.0
                ):
                    return to_windows_rel_path(_safe_relpath(existing, walk_root)) if walk_root else existing
            elif os.path.getmtime(source_image_path) <= os.path.getmtime(existing) + 2.0:
                return to_windows_rel_path(_safe_relpath(existing, walk_root)) if walk_root else existing
        except OSError:
            return to_windows_rel_path(_safe_relpath(existing, walk_root)) if walk_root else existing

    if not src_exists or src_ext not in IMAGE_EXTS:
        if existing and os.path.isfile(existing):
            return to_windows_rel_path(_safe_relpath(existing, walk_root)) if walk_root else existing
        return ""

    auto_dir = _get_auto_files_dir(clean_dir, create=True)
    zoom_name = _build_zoom_jpg_filename(
        folder_key, folder_safe, source_tif_path=source_image_path, is_primary=is_primary
    )
    dest_path = os.path.join(auto_dir, zoom_name)
    if src_is_jpg:
        try:
            if os.path.normcase(os.path.abspath(source_image_path)) != os.path.normcase(os.path.abspath(dest_path)):
                shutil.copy2(source_image_path, dest_path)
            if os.path.isfile(dest_path) and os.path.getsize(dest_path) > 0:
                return to_windows_rel_path(_safe_relpath(dest_path, walk_root)) if walk_root else dest_path
        except OSError:
            pass
    if generate_high_quality_zoom_jpeg(source_image_path, dest_path, max_dim=max_dim, quality=quality):
        return to_windows_rel_path(_safe_relpath(dest_path, walk_root)) if walk_root else dest_path
    if existing and os.path.isfile(existing):
        return to_windows_rel_path(_safe_relpath(existing, walk_root)) if walk_root else existing
    return ""


def generate_all_dso_zoom_files(dso_root: str, dso_objects: list[dict[str, Any]]) -> dict[str, Any]:
    """Migrate legacy generated files, prioritize .jpg copies for dso_zoom_<folder>.jpg, and generate thumbnails from dso_zoom_."""
    raw_cleaned = str(dso_root or "").strip()
    if not raw_cleaned:
        return {"generatedCount": 0, "readyCount": 0, "skippedCount": 0, "migratedCount": 0}
    walk_root = _resolve_clean_dir(raw_cleaned)
    if not walk_root or not os.path.isdir(walk_root):
        return {"generatedCount": 0, "readyCount": 0, "skippedCount": 0, "migratedCount": 0}

    single_obj_mode = _looks_like_single_object_folder(walk_root)
    disk_entries = [
        e
        for e in sorted(os.listdir(walk_root))
        if not e.startswith(".")
        and e.lower() != "_archive"
        and not _is_auto_files_dir(e)
        and os.path.isdir(os.path.join(walk_root, e))
    ]

    generated_count = 0
    ready_count = 0
    skipped_count = 0
    migrated_count = 0

    for obj in dso_objects:
        preferred_folder = (obj.get("raw_folder_name") or obj.get("folder_name") or "").strip()
        sanitized_folder = (obj.get("folder_name") or "").strip()
        if single_obj_mode:
            folder_name = os.path.basename(os.path.normpath(to_display_path(walk_root))) or preferred_folder or sanitized_folder
            obj_dir = walk_root
        else:
            matched_disk = next(
                (
                    e
                    for e in disk_entries
                    if e.lower() == preferred_folder.lower()
                    or e.lower() == sanitized_folder.lower()
                    or re.sub(r"[^A-Za-z0-9_-]+", "_", e).lower() == sanitized_folder.lower()
                ),
                "",
            )
            folder_name = matched_disk or preferred_folder or sanitized_folder
            cand_dir = os.path.join(walk_root, folder_name)
            if not folder_name or not os.path.isdir(cand_dir):
                skipped_count += 1
                continue
            obj_dir = cand_dir

        migrated_count += migrate_object_generated_files_to_auto_dir(obj_dir)
        existing_zoom_before = find_object_root_zoom_jpg(obj_dir, folder_name, sanitized_folder, auto_dir_only=True)
        sig_before = _get_file_sig(existing_zoom_before)

        # Always check subdirectories with .jpg prioritized over .tif first
        src_path = ""
        img_files = _collect_object_image_files(obj_dir, walk_root)
        if img_files:
            items = [
                (im["fullPath"], im["filename"], im["objectRelativePath"].replace("\\", "/"))
                for im in img_files
            ]
            chosen_item = select_master_priority_image(items) or items[-1]
            if chosen_item and os.path.isfile(chosen_item[0]):
                src_path = chosen_item[0]

        if not src_path:
            cand_img = str(obj.get("image_file") or "").strip()
            if cand_img and os.path.isfile(cand_img):
                src_path = cand_img
        if not src_path:
            for cand_rel in (obj.get("master_image_path"), obj.get("discovered_image_path")):
                if cand_rel:
                    cand_abs = os.path.join(walk_root, str(cand_rel).replace("\\", os.sep).replace("/", os.sep))
                    if os.path.isfile(cand_abs):
                        src_path = cand_abs
                        break

        zoom_rel = ensure_object_root_zoom_jpg(
            obj_dir,
            folder_name,
            sanitized_folder,
            src_path,
            walk_root=walk_root,
            max_dim=4096,
            quality=95,
            is_primary=True,
        )
        if zoom_rel:
            zoom_abs = os.path.join(walk_root, zoom_rel.replace("\\", os.sep).replace("/", os.sep))
            sig_after = _get_file_sig(zoom_abs)
            zoom_changed = (sig_before == (0, 0)) or (sig_before != sig_after)
            obj["zoom_image_path"] = zoom_rel
            if src_path and os.path.splitext(src_path)[1].lower() in (".jpg", ".jpeg", ".jfif"):
                jpg_rel = to_windows_rel_path(_safe_relpath(src_path, walk_root))
                obj["master_image_path"] = jpg_rel
                obj["discovered_image_path"] = jpg_rel
                obj["image_file"] = to_display_path(src_path)
            thumb_rel = ensure_object_root_thumbnail(
                obj_dir,
                folder_name,
                sanitized_folder,
                zoom_abs,
                walk_root=walk_root,
                target_width=450,
                force_rebuild=zoom_changed,
            )
            if thumb_rel:
                obj["thumbnail_path"] = thumb_rel
            ready_count += 1
            if zoom_changed:
                generated_count += 1
        else:
            skipped_count += 1

    return {
        "generatedCount": generated_count,
        "readyCount": ready_count,
        "skippedCount": skipped_count,
        "migratedCount": migrated_count,
    }


def review_dso_zoom_from_subdirs(
    dso_root: str,
    dso_objects: list[dict[str, Any]],
    force_renew: bool = False,
) -> dict[str, Any]:
    """Review every object's master directory/subdirectories (prioritizing good .jpg over .tif, falling back to .tif if .jpg is very poor quality). When force_renew=True (Check Now), ALWAYS renews dso_zoom and dso_thumbnail."""
    raw_cleaned = str(dso_root or "").strip()
    if not raw_cleaned:
        return {"updatedCount": 0, "renewedCount": 0, "updatedFolders": []}
    walk_root = _resolve_clean_dir(raw_cleaned)
    if not walk_root or not os.path.isdir(walk_root):
        return {"updatedCount": 0, "renewedCount": 0, "updatedFolders": []}

    single_obj_mode = _looks_like_single_object_folder(walk_root)
    disk_entries = [
        e
        for e in sorted(os.listdir(walk_root))
        if not e.startswith(".")
        and e.lower() != "_archive"
        and not _is_auto_files_dir(e)
        and os.path.isdir(os.path.join(walk_root, e))
    ]

    updated_count = 0
    renewed_count = 0
    updated_folders: list[dict[str, str]] = []

    for obj in dso_objects:
        preferred_folder = (obj.get("raw_folder_name") or obj.get("folder_name") or "").strip()
        sanitized_folder = (obj.get("folder_name") or "").strip()
        if single_obj_mode:
            folder_name = os.path.basename(os.path.normpath(to_display_path(walk_root))) or preferred_folder or sanitized_folder
            obj_dir = walk_root
        else:
            matched_disk = next(
                (
                    e
                    for e in disk_entries
                    if e.lower() == preferred_folder.lower()
                    or e.lower() == sanitized_folder.lower()
                    or re.sub(r"[^A-Za-z0-9_-]+", "_", e).lower() == sanitized_folder.lower()
                ),
                "",
            )
            folder_name = matched_disk or preferred_folder or sanitized_folder
            cand_dir = os.path.join(walk_root, folder_name)
            if not folder_name or not os.path.isdir(cand_dir):
                continue
            obj_dir = cand_dir

        img_files = _collect_object_image_files(obj_dir, walk_root)
        if not img_files:
            continue
        items = [
            (im["fullPath"], im["filename"], im["objectRelativePath"].replace("\\", "/"))
            for im in img_files
        ]
        chosen_item = select_master_priority_image(items)
        if not chosen_item or not os.path.isfile(chosen_item[0]):
            continue
        if not force_renew and os.path.splitext(chosen_item[1])[1].lower() not in (".jpg", ".jpeg", ".jfif"):
            continue

        src_abs = chosen_item[0]
        src_rel = to_windows_rel_path(_safe_relpath(src_abs, walk_root))
        existing_zoom_before = find_object_root_zoom_jpg(obj_dir, folder_name, sanitized_folder, auto_dir_only=True)
        sig_before = _get_file_sig(existing_zoom_before)

        zoom_rel = ensure_object_root_zoom_jpg(
            obj_dir,
            folder_name,
            sanitized_folder,
            src_abs,
            walk_root=walk_root,
            max_dim=4096,
            quality=95,
            is_primary=True,
            force_rebuild=force_renew,
        )
        if not zoom_rel:
            continue
        zoom_abs = os.path.join(walk_root, zoom_rel.replace("\\", os.sep).replace("/", os.sep))
        sig_after = _get_file_sig(zoom_abs)
        zoom_modified = (sig_before == (0, 0)) or (sig_before != sig_after)

        thumb_rel = ensure_object_root_thumbnail(
            obj_dir,
            folder_name,
            sanitized_folder,
            zoom_abs,
            walk_root=walk_root,
            target_width=450,
            force_rebuild=(force_renew or zoom_modified),
        )
        if force_renew:
            renewed_count += 1

        settings_changed = (
            (not force_renew and zoom_modified)
            or (not existing_zoom_before)
            or str(obj.get("zoom_image_path") or "") != zoom_rel
            or str(obj.get("master_image_path") or "") != src_rel
            or str(obj.get("discovered_image_path") or "") != src_rel
            or bool(thumb_rel and str(obj.get("thumbnail_path") or "") != thumb_rel)
        )
        if not settings_changed and not force_renew:
            continue

        obj["master_image_path"] = src_rel
        obj["discovered_image_path"] = src_rel
        obj["image_file"] = to_display_path(src_abs)
        obj["zoom_image_path"] = zoom_rel
        if thumb_rel:
            obj["thumbnail_path"] = thumb_rel
        if settings_changed:
            updated_count += 1
            updated_folders.append(
                {
                    "folderName": sanitized_folder or folder_name,
                    "designation": str(obj.get("designation") or folder_name),
                    "jpgRel": src_rel,
                    "zoomRel": zoom_rel,
                }
            )

    return {"updatedCount": updated_count, "renewedCount": renewed_count, "updatedFolders": updated_folders}


DEFAULT_TELESCOPE = "Askar FRA500 Quintuplet APO"
DEFAULT_APERTURE_MM = 90


def normalize_default_telescope(val: Any, mount_val: Any = "") -> str:
    cleaned = str(val or "").strip()
    if not cleaned:
        return DEFAULT_TELESCOPE
    lower = cleaned.lower()
    if lower in ("—", "-", "none", "unknown", "n/a"):
        return DEFAULT_TELESCOPE
    if re.match(r"^\d+(?:\.\d+)?\s*mm(?:\s+astrograph)?$", cleaned, re.IGNORECASE):
        return DEFAULT_TELESCOPE
    if re.match(r"^askar\s*fra\s*500$", cleaned, re.IGNORECASE):
        return DEFAULT_TELESCOPE
    mount_clean = str(mount_val or "").strip()
    if mount_clean and lower == mount_clean.lower():
        return DEFAULT_TELESCOPE
    return cleaned


def normalize_default_aperture_mm(val: Any, focal_mm: Any = 500) -> int:
    try:
        num = int(round(float(val))) if val not in (None, "") else 0
    except (ValueError, TypeError):
        num = 0
    if num <= 0:
        return DEFAULT_APERTURE_MM
    if num == 100:
        return DEFAULT_APERTURE_MM
    try:
        fl = float(focal_mm) if focal_mm not in (None, "") else 0.0
    except (ValueError, TypeError):
        fl = 0.0
    if fl > 0 and num == round(fl / 5):
        return DEFAULT_APERTURE_MM
    return num


def _strip_last_step_note(notes: str) -> str:
    return re.sub(
        r"Last-step image:.*?\(\d+\s*\.tif/\.jpg\s*file\(s\)(?:\s*found)?\)\.?\s*",
        "",
        str(notes or ""),
        flags=re.IGNORECASE,
    ).strip()


def _count_object_subfolder_files(obj_dir: str) -> dict[str, Any]:
    by_sub: dict[str, int] = {}
    total = 0
    if os.path.isdir(obj_dir):
        for root, dirs, files in os.walk(obj_dir, followlinks=True):
            dirs[:] = sorted(
                d
                for d in dirs
                if not d.startswith(".") and d.lower() != "_archive" and not _is_auto_files_dir(d)
            )
            rel_root = os.path.relpath(root, obj_dir)
            rel_sub = "(root)" if rel_root == "." else rel_root.replace("\\", "/").strip("/")
            count_here = sum(
                1
                for f in files
                if not _is_generated_object_artifact(f)
            )
            if count_here > 0:
                by_sub[to_windows_rel_path(rel_sub) if rel_sub != "(root)" else "(root)"] = count_here
                total += count_here
    return {"totalFiles": total, "bySubfolder": by_sub}


def _read_folder_manifest(obj_dir: str, folder_key: str, folder_safe: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if not os.path.isdir(obj_dir):
        return out

    search_dirs: list[str] = []
    for d_name in LEGACY_AUTO_FILES_DIRS:
        a_dir = os.path.join(obj_dir, d_name)
        if os.path.isdir(a_dir):
            search_dirs.append(a_dir)
    search_dirs.append(obj_dir)

    chosen = ""
    for s_dir in search_dirs:
        candidates = [
            os.path.join(s_dir, f"dso_manifest_{folder_key}.csv"),
            os.path.join(s_dir, f"dso_manifest_{folder_safe}.csv"),
        ]
        chosen = next((c for c in candidates if os.path.isfile(c)), "")
        if chosen:
            break
        try:
            for entry in sorted(os.listdir(s_dir)):
                if _is_manifest_filename(entry) and os.path.isfile(os.path.join(s_dir, entry)):
                    chosen = os.path.join(s_dir, entry)
                    break
        except OSError:
            chosen = ""
        if chosen:
            break

    if chosen:
        try:
            with open(chosen, "r", encoding="utf-8-sig", newline="") as fh:
                reader = csv.DictReader(fh)
                row = next(reader, None)
                if row:
                    norm_row = {str(k).strip().lower(): (str(v).strip() if v is not None else "") for k, v in row.items() if k}
                    for src_key, dst_key in (
                        ("designation", "designation"),
                        ("common_name", "common_name"),
                        ("object_type", "object_type"),
                        ("constellation", "constellation"),
                        ("ra", "ra"),
                        ("dec", "dec"),
                        ("mount", "mount"),
                        ("telescop", "mount"),
                        ("telescope", "telescope"),
                        ("camera", "camera"),
                        ("guide_camera", "guide_camera"),
                        ("guidecam", "guide_camera"),
                        ("master_image_path", "master_image_path"),
                        ("notes", "notes"),
                        ("object_observations", "object_observations"),
                        ("object_details", "object_observations"),
                        ("object details", "object_observations"),
                    ):
                        if dst_key in out:
                            continue
                        if norm_row.get(src_key):
                            val = _strip_last_step_note(norm_row[src_key]) if dst_key == "notes" else norm_row[src_key]
                            if dst_key == "master_image_path":
                                val = to_windows_rel_path(val)
                            if val:
                                out[dst_key] = val
                    for num_key, dst_key, cast_fn in (
                        ("aperture_mm", "aperture_mm", int),
                        ("focal_length_mm", "focal_length_mm", int),
                        ("focal", "focal", float),
                        ("focallen", "focal", float),
                        ("focal_len", "focal", float),
                        ("focal-len", "focal", float),
                        ("reducer_factor", "reducer_factor", float),
                        ("pixel_size_um", "pixel_size_um", float),
                        ("bortle_class", "bortle_class", int),
                        ("rotation_angle_deg", "rotation_angle_deg", float),
                        ("ccd_temperature_c", "ccd_temperature_c", float),
                        ("ccd_temperature", "ccd_temperature_c", float),
                        ("temperature", "ccd_temperature_c", float),
                        ("set-temp", "ccd_temperature_c", float),
                        ("set_temp", "ccd_temperature_c", float),
                    ):
                        if dst_key in out:
                            continue
                        raw_v = norm_row.get(num_key, "")
                        if raw_v:
                            cleaned_v = raw_v.strip()
                            if dst_key == "rotation_angle_deg" and "rotation_angle_deg_raw" not in out:
                                out["rotation_angle_deg_raw"] = cleaned_v
                            if dst_key == "ccd_temperature_c":
                                cleaned_v = re.sub(r"\s*°?\s*C$", "", cleaned_v, flags=re.IGNORECASE).strip()
                            elif dst_key == "focal":
                                cleaned_v = re.sub(r"\s*mm$", "", cleaned_v, flags=re.IGNORECASE).strip()
                            elif dst_key == "rotation_angle_deg":
                                cleaned_v = re.sub(r"\s*(?:°|deg)$", "", cleaned_v, flags=re.IGNORECASE).strip()
                            try:
                                num_val = float(cleaned_v)
                                if cast_fn is int:
                                    out[dst_key] = int(num_val)
                                elif dst_key in ("ccd_temperature_c", "focal", "rotation_angle_deg") and num_val.is_integer():
                                    out[dst_key] = int(num_val)
                                else:
                                    out[dst_key] = num_val
                            except ValueError:
                                pass
                    if norm_row.get("session_dates"):
                        out["session_dates"] = [d.strip() for d in re.split(r"[\r\n,]+", norm_row["session_dates"]) if d.strip()]
                    if norm_row.get("wbpp_ready"):
                        out["wbpp_ready"] = norm_row["wbpp_ready"].lower() in ("yes", "true", "1")
                    if norm_row.get("filter_breakdown"):
                        raw_lights_cnt = norm_row.get("lights_frames", "").strip()
                        raw_fb = norm_row["filter_breakdown"].strip()
                        is_old_dummy = (raw_lights_cnt in ("", "0")) and bool(re.match(r"^OSC:12x300(?:.0+)?s$", raw_fb, re.IGNORECASE))
                        if not is_old_dummy:
                            parsed_ints: list[dict[str, Any]] = []
                            for idx, part in enumerate(p.strip() for p in raw_fb.split(";") if p.strip()):
                                m = re.match(r"^(.+?):(\d+)x(\d+(?:\.\d+)?)s$", part, re.IGNORECASE)
                                if m:
                                    cnt = int(m.group(2))
                                    sub = float(m.group(3))
                                    parsed_ints.append(
                                        {
                                            "id": f"manifest-int-{idx}-{m.group(1).strip()}",
                                            "filter": m.group(1).strip(),
                                            "subExposureSec": sub,
                                            "frameCount": cnt,
                                            "totalSeconds": round(cnt * sub, 3),
                                        }
                                    )
                            if parsed_ints:
                                out["integrations"] = parsed_ints
                                out["total_integration_seconds"] = round(sum(it["totalSeconds"] for it in parsed_ints), 3)
        except OSError:
            pass
    return out


def _format_hms_from_hours(hours_val: float) -> str:
    wrapped = ((hours_val % 24.0) + 24.0) % 24.0
    h = int(wrapped)
    rem_m = (wrapped - h) * 60.0
    m = int(rem_m)
    s = round((rem_m - m) * 60.0, 1)
    if s >= 60.0:
        return _format_hms_from_hours(wrapped + 1.0 / 3600.0)
    s_str = f"{int(s):02d}" if float(s).is_integer() else f"{s:04.1f}"
    return f"{h:02d}h {m:02d}m {s_str}s"


def _format_dms_from_degrees(deg_val: float) -> str:
    sign = "-" if deg_val < 0 else "+"
    abs_v = min(90.0, abs(deg_val))
    d = int(abs_v)
    rem_m = (abs_v - d) * 60.0
    m = int(rem_m)
    s = int(round((rem_m - m) * 60.0))
    if s >= 60:
        return _format_dms_from_degrees((-1.0 if deg_val < 0 else 1.0) * (abs_v + 1.0 / 3600.0))
    return f"{sign}{d:02d}° {m:02d}' {s:02d}\""


def _normalize_ra_text(raw: str) -> Optional[str]:
    cleaned = raw.strip().strip("'\"").strip()
    if not cleaned:
        return None
    m = re.match(r"^(\d{1,2})[\s:h°]+(\d{1,2})[\s:m']+(\d{1,2}(?:\.\d+)?)\s*s?$", cleaned, re.IGNORECASE)
    if m:
        hh = int(m.group(1))
        mm = int(m.group(2))
        sec_num = float(m.group(3))
        ss = f"{int(sec_num):02d}" if sec_num.is_integer() else f"{sec_num:04.1f}"
        return f"{hh:02d}h {mm:02d}m {ss}s"
    try:
        num = float(cleaned)
        if 0.0 <= num <= 360.0:
            return _format_hms_from_hours(num / 15.0)
    except ValueError:
        pass
    return None


def _normalize_dec_text(raw: str) -> Optional[str]:
    cleaned = raw.strip().strip("'\"").strip()
    if not cleaned:
        return None
    m = re.match(r"^([+-]?)(\d{1,2})[\s:d°]+(\d{1,2})[\s:m']+(\d{1,2}(?:\.\d+)?)\s*\"?$", cleaned, re.IGNORECASE)
    if m:
        sign = "-" if m.group(1) == "-" else "+"
        dd = int(m.group(2))
        mm = int(m.group(3))
        ss = min(59, int(round(float(m.group(4)))))
        return f"{sign}{dd:02d}° {mm:02d}' {ss:02d}\""
    try:
        num = float(cleaned)
        if -90.0 <= num <= 90.0:
            return _format_dms_from_degrees(num)
    except ValueError:
        pass
    return None


def _parse_fits_rotation_value(raw_val: str) -> Optional[float]:
    if not raw_val:
        return None
    m = re.search(r"([+-]?\d+(?:\.\d+)?)", str(raw_val).strip())
    if not m:
        return None
    try:
        num = float(m.group(1))
    except ValueError:
        return None
    if -360.0 <= num <= 360.0:
        return round(num, 2)
    return None


def _extract_fits_header_metadata(file_path: str) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    if os.path.splitext(file_path)[1].lower() in (".xisf", ".xsif"):
        try:
            from xisf_reader import extract_xisf_fits_metadata

            return extract_xisf_fits_metadata(file_path)
        except Exception:
            return meta
    open_path = file_path if (os.name != "nt" or len(file_path) < 240) else normalize_win_path(file_path)
    try:
        with open(open_path, "rb") as fh:
            buf = fh.read(262144)
    except OSError:
        try:
            with open(file_path, "rb") as fh:
                buf = fh.read(262144)
        except OSError:
            return meta
    if len(buf) < 80:
        return meta
    objct_ra = ""
    objct_dec = ""
    ra_deg: Optional[float] = None
    dec_deg: Optional[float] = None
    crval1: Optional[float] = None
    crval2: Optional[float] = None
    cd1_1: Optional[float] = None
    cd1_2: Optional[float] = None
    cd2_1: Optional[float] = None
    cd2_2: Optional[float] = None
    telescop_mount = ""
    mount_fallback = ""
    tel_val = ""
    cam_val = ""
    guide_cam_primary = ""
    guide_cam_fallback = ""
    set_temp_val: Optional[float] = None
    ccd_temp_fallback: Optional[float] = None
    focal_primary: Optional[float] = None
    focal_fallback: Optional[float] = None
    exact_rot_val: Optional[float] = None
    alias_rot_val: Optional[float] = None
    comment_rot_val: Optional[float] = None
    rot_source_key = ""

    ROTATION_ALIAS_KEYS = (
        "ROTANGLE",
        "ROTATANG",
        "ROT_ANG",
        "POSANGLE",
        "ORIENTAT",
        "PA_AXIS",
        "CROTA2",
        "ANGLE",
        "CAMROT",
        "ROTPOS",
        "SKYPA",
        "PA",
    )

    total_cards = len(buf) // 80
    naxis_zero = False
    has_extend = False
    i = 0
    while i < total_cards:
        card_bytes = buf[i * 80 : (i + 1) * 80]
        i += 1
        card = "".join(chr(b) if 32 <= b <= 126 else " " for b in card_bytes)
        key = card[:8].strip().upper()
        if key == "END":
            if naxis_zero or has_extend:
                # Tile-compressed / multi-HDU FITS store camera headers (SET-TEMP, GUIDECAM, TELESCOP, ROTATION) in HDU 1 (XTENSION)
                next_block_card = ((i - 1) // 36 + 1) * 36
                if next_block_card < total_cards:
                    peek_bytes = buf[next_block_card * 80 : next_block_card * 80 + 8]
                    peek_key = "".join(chr(b) if 32 <= b <= 126 else " " for b in peek_bytes).strip().upper()
                    if peek_key == "XTENSION":
                        naxis_zero = False
                        has_extend = False
                        i = next_block_card
                        continue
            break
        if key in ("COMMENT", "HISTORY"):
            if comment_rot_val is None:
                cm = re.search(
                    r"\brotation\b\s*(?:angle)?\s*[:=]\s*([+-]?\d+(?:\.\d+)?)",
                    card[8:],
                    re.IGNORECASE,
                )
                if cm:
                    parsed_cm = _parse_fits_rotation_value(cm.group(1))
                    if parsed_cm is not None:
                        comment_rot_val = parsed_cm
            continue
        if key == "HIERARCH" and "=" in card[8:]:
            eq_idx = card.index("=", 8)
            sub_key = card[8:eq_idx].strip().upper().replace(" ", "-")
            rest = card[eq_idx + 1 :].strip()
            key = sub_key
        else:
            if "=" not in card[8:10]:
                continue
            rest = card[card.index("=") + 1 :].strip()
        val = ""
        if rest.startswith("'"):
            end_q = rest.find("'", 1)
            if end_q > 0:
                val = rest[1:end_q].strip()
        else:
            val = rest.split("/", 1)[0].strip()
        if not val:
            continue
        if key == "NAXIS" and val.strip() == "0":
            naxis_zero = True
        elif key == "EXTEND" and val.strip().upper() == "T":
            has_extend = True
        elif key == "OBJCTRA":
            objct_ra = val
        elif key == "OBJCTDEC":
            objct_dec = val
        elif key == "RA":
            try:
                ra_deg = float(val)
            except ValueError:
                pass
        elif key == "DEC":
            try:
                dec_deg = float(val)
            except ValueError:
                pass
        elif key == "CRVAL1":
            try:
                crval1 = float(val)
            except ValueError:
                pass
        elif key == "CRVAL2":
            try:
                crval2 = float(val)
            except ValueError:
                pass
        elif key == "CD1_1":
            try:
                cd1_1 = float(val)
            except ValueError:
                pass
        elif key == "CD1_2":
            try:
                cd1_2 = float(val)
            except ValueError:
                pass
        elif key == "CD2_1":
            try:
                cd2_1 = float(val)
            except ValueError:
                pass
        elif key == "CD2_2":
            try:
                cd2_2 = float(val)
            except ValueError:
                pass
        elif key == "TELESCOP":
            if val:
                telescop_mount = val
        elif key == "MOUNT":
            if not mount_fallback and val:
                mount_fallback = val
        elif key == "TELESCOPE":
            if not tel_val and val:
                tel_val = val
        elif key in ("INSTRUME", "CAMERA", "DETECTOR"):
            if not cam_val:
                cam_val = val
        elif key == "GUIDECAM":
            if val:
                guide_cam_primary = val
        elif key in ("GUIDE-CAM", "GUIDE_CAM", "GUIDER"):
            if not guide_cam_fallback and val:
                guide_cam_fallback = val
        elif key in ("SET-TEMP", "SETTEMP", "SET_TEMP"):
            m_temp = re.search(r"([+-]?\d+(?:\.\d+)?)", val)
            if m_temp:
                try:
                    t_num = float(m_temp.group(1))
                    if -100.0 <= t_num <= 100.0:
                        set_temp_val = round(t_num, 2)
                except ValueError:
                    pass
        elif key in ("CCD-TEMP", "CCDTEMP") and ccd_temp_fallback is None:
            m_temp = re.search(r"([+-]?\d+(?:\.\d+)?)", val)
            if m_temp:
                try:
                    t_num = float(m_temp.group(1))
                    if -100.0 <= t_num <= 100.0:
                        ccd_temp_fallback = round(t_num, 2)
                except ValueError:
                    pass
        elif key == "FOCALLEN":
            m_focal = re.search(r"([+-]?\d+(?:\.\d+)?)", val)
            if m_focal:
                try:
                    f_num = float(m_focal.group(1))
                    if 0.0 < f_num <= 50000.0:
                        focal_primary = round(f_num, 2)
                except ValueError:
                    pass
        elif key in ("FOCAL", "FOCAL-LEN", "FOCAL_LEN") and focal_fallback is None:
            m_focal = re.search(r"([+-]?\d+(?:\.\d+)?)", val)
            if m_focal:
                try:
                    f_num = float(m_focal.group(1))
                    if 0.0 < f_num <= 50000.0:
                        focal_fallback = round(f_num, 2)
                except ValueError:
                    pass
        elif key == "ROTATION":
            parsed_r = _parse_fits_rotation_value(val)
            if parsed_r is not None:
                exact_rot_val = parsed_r
                rot_source_key = "ROTATION"
        elif key in ROTATION_ALIAS_KEYS and alias_rot_val is None:
            parsed_r = _parse_fits_rotation_value(val)
            if parsed_r is not None:
                alias_rot_val = parsed_r
                if not rot_source_key:
                    rot_source_key = key

    wcs_rot_val: Optional[float] = None
    if exact_rot_val is None and alias_rot_val is None and comment_rot_val is None:
        if cd1_1 is not None and cd1_2 is not None and (cd1_1 != 0.0 or cd1_2 != 0.0):
            angle = math.degrees(math.atan2(cd1_2, cd1_1))
            if angle < 0.0:
                angle += 360.0
            wcs_rot_val = round(angle, 2)
        elif cd2_1 is not None and cd2_2 is not None and (cd2_1 != 0.0 or cd2_2 != 0.0):
            angle = math.degrees(math.atan2(-cd2_1, cd2_2))
            if angle < 0.0:
                angle += 360.0
            wcs_rot_val = round(angle, 2)

    rot_val: Optional[float] = None
    if exact_rot_val is not None:
        rot_val = exact_rot_val
        rot_source_key = "ROTATION"
    elif alias_rot_val is not None:
        rot_val = alias_rot_val
    elif comment_rot_val is not None:
        rot_val = comment_rot_val
        rot_source_key = "COMMENT/HISTORY"
    elif wcs_rot_val is not None:
        rot_val = wcs_rot_val
        rot_source_key = "WCS_CD"

    final_ccd_temp = set_temp_val if set_temp_val is not None else ccd_temp_fallback
    final_focal = focal_primary if focal_primary is not None else focal_fallback
    mount_val = telescop_mount or mount_fallback
    guide_cam_val = guide_cam_primary or guide_cam_fallback

    ra = (
        _normalize_ra_text(objct_ra)
        or (_format_hms_from_hours(ra_deg / 15.0) if ra_deg is not None and 0.0 <= ra_deg <= 360.0 else None)
        or (_format_hms_from_hours(crval1 / 15.0) if crval1 is not None and 0.0 <= crval1 <= 360.0 else None)
        or ""
    )
    dec = (
        _normalize_dec_text(objct_dec)
        or (_format_dms_from_degrees(dec_deg) if dec_deg is not None and -90.0 <= dec_deg <= 90.0 else None)
        or (_format_dms_from_degrees(crval2) if crval2 is not None and -90.0 <= crval2 <= 90.0 else None)
        or ""
    )
    if ra:
        meta["ra"] = ra
    if dec:
        meta["dec"] = dec
    if mount_val:
        meta["mount"] = mount_val
    if tel_val:
        meta["telescope"] = tel_val
    if cam_val:
        meta["camera"] = cam_val
    if guide_cam_val:
        meta["guide_camera"] = guide_cam_val
    if final_ccd_temp is not None:
        meta["ccd_temperature_c"] = int(final_ccd_temp) if float(final_ccd_temp).is_integer() else final_ccd_temp
    if final_focal is not None:
        meta["focal"] = int(final_focal) if float(final_focal).is_integer() else final_focal
    if rot_val is not None:
        meta["rotation_angle_deg"] = round(rot_val, 2)
        if rot_source_key:
            meta["rotation_source_key"] = rot_source_key
    return meta


def _sample_fits_header_metadata_aleatory(
    light_fits_paths: list[str],
    fallback_fits_paths: list[str],
    max_samples: int = 8,
    needed_fields: Optional[set[str]] = None,
) -> dict[str, Any]:
    """Deterministically sample .fit/.fits files only for fields not already populated in .csv."""
    if needed_fields is not None and not needed_fields:
        return {}
    merged: dict[str, Any] = {}
    sampled_count = 0
    pools: list[tuple[list[str], bool]] = []
    if light_fits_paths:
        pools.append((list(light_fits_paths), True))
    if fallback_fits_paths:
        light_set = set(light_fits_paths)
        extras = [p for p in fallback_fits_paths if p not in light_set]
        if extras:
            pools.append((extras, False))

    req_fields = (
        needed_fields
        if needed_fields is not None
        else {"rotation_angle_deg", "ccd_temperature_c", "focal", "guide_camera", "mount", "ra", "dec", "camera"}
    )

    def _all_needed_found() -> bool:
        for fk in req_fields:
            if fk in ("ccd_temperature_c", "focal", "rotation_angle_deg"):
                if merged.get(fk) is None:
                    return False
            elif not merged.get(fk):
                return False
        return True

    for pool, is_lights_pool in pools:
        # Sort deterministically so FITS header sampling never varies across restarts
        shuffled = sorted(pool, key=lambda p: p.lower())
        limit = len(shuffled) if is_lights_pool else min(len(shuffled), max_samples)
        for idx, fpath in enumerate(shuffled[:limit]):
            if idx >= max_samples and _all_needed_found():
                break
            sampled_count += 1
            cur = _extract_fits_header_metadata(fpath)
            for mk in ("ra", "dec", "mount", "telescope", "camera", "guide_camera"):
                if (needed_fields is None or mk in req_fields) and cur.get(mk) and not merged.get(mk):
                    merged[mk] = cur[mk]
            if (needed_fields is None or "ccd_temperature_c" in req_fields) and cur.get("ccd_temperature_c") is not None and merged.get("ccd_temperature_c") is None:
                merged["ccd_temperature_c"] = cur["ccd_temperature_c"]
            if (needed_fields is None or "focal" in req_fields) and cur.get("focal") is not None and merged.get("focal") is None:
                merged["focal"] = cur["focal"]
            if (needed_fields is None or "rotation_angle_deg" in req_fields) and cur.get("rotation_angle_deg") is not None and merged.get("rotation_angle_deg") is None:
                merged["rotation_angle_deg"] = cur["rotation_angle_deg"]
                merged["rotation_sampled_file"] = os.path.basename(fpath)
                if cur.get("rotation_source_key"):
                    merged["rotation_source_key"] = cur["rotation_source_key"]
            if _all_needed_found():
                break
        if _all_needed_found():
            break

    if sampled_count > 0:
        merged["fits_sampled_count"] = sampled_count
    return merged


def _collect_object_capture_filenames(obj_dir: str) -> tuple[list[str], list[str], list[str], list[str]]:
    light_files: list[str] = []
    all_files: list[str] = []
    light_fits_paths: list[str] = []
    any_fits_paths: list[str] = []
    xisf_fallback_paths: list[str] = []
    if not os.path.isdir(obj_dir):
        return light_files, all_files, light_fits_paths, any_fits_paths
    for root, dirs, files in os.walk(obj_dir, followlinks=True):
        dirs[:] = sorted(
            d
            for d in dirs
            if not d.startswith(".") and d.lower() != "_archive" and not _is_auto_files_dir(d)
        )
        rel_root = os.path.relpath(root, obj_dir)
        rel_sub = "" if rel_root == "." else rel_root.replace("\\", "/").strip("/")
        for fname in sorted(files):
            ext = os.path.splitext(fname)[1].lower()
            is_fits = ext in (".fit", ".fits", ".fts")
            is_xisf = ext in (".xisf", ".xsif")
            full_p = os.path.join(root, fname)
            if is_fits:
                any_fits_paths.append(full_p)
            elif is_xisf:
                in_cal_dir = any(
                    seg.lower() in ("dark", "darks", "flat", "flats", "darkflat", "darkflats", "bias")
                    for seg in rel_sub.split("/")
                    if seg
                )
                if not in_cal_dir:
                    xisf_fallback_paths.append(full_p)
            cat = classify_strict_capture_file(rel_sub, fname) if rel_sub else None
            if not cat:
                continue
            all_files.append(fname)
            if cat == "lights":
                light_files.append(fname)
                if is_fits:
                    light_fits_paths.append(full_p)
    if xisf_fallback_paths:
        any_fits_paths.extend(xisf_fallback_paths)
    return light_files, all_files, light_fits_paths, any_fits_paths


def _collect_master_files(obj_dir: str) -> list[dict[str, Any]]:
    masters: list[dict[str, Any]] = []
    if not os.path.isdir(obj_dir):
        return masters
    folder_name = os.path.basename(os.path.normpath(obj_dir))
    for root, dirs, files in os.walk(obj_dir, followlinks=True):
        dirs[:] = sorted(
            d
            for d in dirs
            if not d.startswith(".") and d.lower() != "_archive" and not _is_auto_files_dir(d)
        )
        rel_root = os.path.relpath(root, obj_dir)
        rel_sub = "" if rel_root == "." else rel_root.replace("\\", "/").strip("/")
        for fname in sorted(files):
            if not is_pixinsight_master_file(fname):
                continue
            if rel_sub and not is_master_subfolder(rel_sub) and not re.search(r"master", fname, re.IGNORECASE):
                continue
            full_p = os.path.join(root, fname)
            try:
                st = os.stat(full_p)
                size_b = int(st.st_size)
                mtime_iso = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d")
            except OSError:
                size_b = 0
                mtime_iso = ""
            rel_item = f"{folder_name}/{rel_sub}/{fname}" if rel_sub else f"{folder_name}/{fname}"
            masters.append(
                {
                    "relativePath": to_windows_rel_path(rel_item),
                    "filename": fname,
                    "fileSizeBytes": size_b,
                    "lastModifiedIso": mtime_iso,
                }
            )
    masters.sort(key=lambda m: m["relativePath"].lower())
    return masters


def _resolve_clean_dir(raw_path: str) -> str:
    cleaned = str(raw_path or "").strip()
    if not cleaned:
        return ""
    disp = os.path.abspath(to_display_path(cleaned))
    if os.path.isdir(disp):
        return disp
    norm = normalize_win_path(cleaned)
    return norm if os.path.isdir(norm) else disp


def _safe_relpath(target_path: str, base_path: str) -> str:
    for fn in (to_display_path, lambda p: p):
        try:
            t_clean = os.path.abspath(fn(target_path))
            b_clean = os.path.abspath(fn(base_path))
            rel = os.path.relpath(t_clean, b_clean)
            if not rel.startswith(".."):
                return rel
        except ValueError:
            continue
    return os.path.basename(to_display_path(target_path))


def _collect_object_image_files(obj_dir: str, walk_root: str) -> list[dict[str, Any]]:
    image_list: list[dict[str, Any]] = []
    clean_obj_dir = _resolve_clean_dir(obj_dir)
    clean_walk_root = _resolve_clean_dir(walk_root)
    if not clean_obj_dir or not os.path.isdir(clean_obj_dir):
        return image_list
    for root, dirs, files in os.walk(clean_obj_dir, followlinks=True):
        dirs[:] = sorted(
            d
            for d in dirs
            if not d.startswith(".") and d.lower() != "_archive" and not _is_auto_files_dir(d)
        )
        rel_dir_obj = _safe_relpath(root, clean_obj_dir)
        sub_check = "" if rel_dir_obj in (".", "") else rel_dir_obj
        if not is_master_subfolder(sub_check):
            continue
        sub_label = to_windows_rel_path(rel_dir_obj)
        for fname in sorted(files):
            clean_fname = fname.strip()
            if _is_thumbnail_filename(clean_fname) or _is_zoom_filename(clean_fname):
                continue
            ext = os.path.splitext(clean_fname)[1].lower()
            if ext not in IMAGE_EXTS:
                continue
            full_p = os.path.join(root, fname)
            stat_p = full_p if (os.name != "nt" or len(full_p) < 240) else normalize_win_path(full_p)
            try:
                st = os.stat(stat_p)
                size_b = int(st.st_size)
                mtime_iso = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d")
            except OSError:
                size_b = 0
                mtime_iso = ""
            rel_to_root = to_windows_rel_path(_safe_relpath(full_p, clean_walk_root))
            rel_to_obj = to_windows_rel_path(_safe_relpath(full_p, clean_obj_dir))
            image_list.append(
                {
                    "relativePath": rel_to_root,
                    "objectRelativePath": rel_to_obj,
                    "subfolder": sub_label,
                    "filename": fname,
                    "extension": ext,
                    "fileSizeBytes": size_b,
                    "lastModifiedIso": mtime_iso,
                    "fullPath": to_display_path(full_p),
                }
            )
    image_list.sort(key=lambda item: _step_sort_key(item["objectRelativePath"]))
    return image_list


STRICT_SINGLE_OBJECT_SUBS = {
    "light", "lights", "flat", "flats", "dark", "darks", "darkflat", "darkflats",
    "bias", "biases", "master", "masters", "calibrated", "calibration", "wbpp",
}


def _is_standard_astro_subfolder_name(name: str) -> bool:
    clean = name.strip().lower()
    if clean in STRICT_SINGLE_OBJECT_SUBS:
        return True
    if classify_asiair_subfolder(clean) != "other" or is_master_subfolder(clean):
        return True
    return False


def _looks_like_single_object_folder(norm_root: str) -> bool:
    clean_root = _resolve_clean_dir(norm_root)
    if not clean_root or not os.path.isdir(clean_root):
        return False
    try:
        entries = [
            e
            for e in sorted(os.listdir(clean_root))
            if not e.startswith(".") and e.lower() != "_archive" and not _is_auto_files_dir(e)
        ]
    except OSError:
        return False
    subdirs = [e for e in entries if os.path.isdir(os.path.join(clean_root, e))]
    files = [e for e in entries if os.path.isfile(os.path.join(clean_root, e))]
    if not subdirs:
        return any(os.path.splitext(f)[1].lower() in (IMAGE_EXTS | CAPTURE_EXTS) for f in files)
    matched_std = sum(1 for d in subdirs if _is_standard_astro_subfolder_name(d))
    return matched_std > 0 and matched_std == len(subdirs)


def discover_dso_from_root(
    dso_root: str,
    existing_objects: list[dict[str, Any]],
    only_folders: Optional[set[str]] = None,
    exclude_folders: Optional[set[str]] = None,
) -> list[dict[str, Any]]:
    """
    Explore every immediate subfolder under dso_root (and all nested subfolders recursively),
    migrate legacy generated files into _AstroHomeSuite_Data,
    read existing _AstroHomeSuite_Data/dso_manifest_<folder>.csv metadata if present, create missing targets,
    locate all .tif/.tiff/.jpg/.jpeg/.jfif/.png/.webp/.bmp files across nested subfolders,
    and select the best image as the primary object image while recording all discovered
    image files in obj["image_files"].
    Also detects if dso_root itself is a single object folder and scans it directly.
    """
    raw_cleaned = str(dso_root or "").strip()
    if not raw_cleaned:
        return list(existing_objects)
    walk_root = _resolve_clean_dir(raw_cleaned)
    if not walk_root or not os.path.isdir(walk_root):
        return list(existing_objects)

    def _matches_folder_set(folder_set: set[str], name_val: str) -> bool:
        low = str(name_val or "").strip().lower()
        safe = re.sub(r"[^A-Za-z0-9_-]+", "_", low)
        return (low in folder_set) or (safe in folder_set)

    single_obj_mode = _looks_like_single_object_folder(walk_root)
    single_folder_name = os.path.basename(os.path.normpath(to_display_path(walk_root))) or "Target"
    grouped: dict[str, list[tuple[str, str, str]]] = {}

    if single_obj_mode:
        allow_single = True
        if only_folders is not None and not _matches_folder_set(only_folders, single_folder_name):
            allow_single = False
        if exclude_folders is not None and _matches_folder_set(exclude_folders, single_folder_name):
            allow_single = False
        if allow_single:
            grouped[single_folder_name] = []
    else:
        for entry in sorted(os.listdir(walk_root)):
            if entry.startswith(".") or entry.lower() == "_archive" or _is_auto_files_dir(entry):
                continue
            full_entry = os.path.join(walk_root, entry)
            if os.path.isdir(full_entry):
                if only_folders is not None and not _matches_folder_set(only_folders, entry):
                    continue
                if exclude_folders is not None and _matches_folder_set(exclude_folders, entry):
                    continue
                grouped.setdefault(entry, [])
            elif os.path.isfile(full_entry):
                ext = os.path.splitext(entry)[1].lower()
                if ext in IMAGE_EXTS:
                    stem_key = os.path.splitext(entry)[0]
                    if not stem_key.startswith(".") and stem_key.lower() != "_archive":
                        if only_folders is not None and not _matches_folder_set(only_folders, stem_key):
                            continue
                        if exclude_folders is not None and _matches_folder_set(exclude_folders, stem_key):
                            continue
                        grouped.setdefault(stem_key, []).append((full_entry, entry, entry))

    # Build a clean lookup of existing user-edited objects so we preserve user fields
    # for matching disk folders while discarding stale/non-existent or cloud demo objects.
    existing_by_key: dict[str, dict[str, Any]] = {}
    for o in existing_objects:
        if str(o.get("image_url") or "").startswith("/src/assets/images/dso_"):
            continue
        raw_k = (o.get("raw_folder_name") or "").strip().lower()
        safe_k = (o.get("folder_name") or "").strip().lower()
        if raw_k:
            existing_by_key[raw_k] = dict(o)
        if safe_k and safe_k not in existing_by_key:
            existing_by_key[safe_k] = dict(o)

    merged: list[dict[str, Any]] = []

    for folder_key, raw_items in grouped.items():
        folder_safe = re.sub(r"[^A-Za-z0-9_-]+", "_", folder_key)
        candidate_sub_dir = os.path.join(walk_root, folder_key)
        is_direct_root_file = (not single_obj_mode) and (not os.path.isdir(candidate_sub_dir))
        obj_disk_dir = walk_root if (single_obj_mode or is_direct_root_file) else candidate_sub_dir

        if not is_direct_root_file:
            migrate_object_generated_files_to_auto_dir(obj_disk_dir)

        manifest_meta = {} if is_direct_root_file else _read_folder_manifest(obj_disk_dir, folder_key, folder_safe)
        file_inventory = (
            {"totalFiles": len(raw_items), "bySubfolder": {"(root)": len(raw_items)}}
            if is_direct_root_file
            else _count_object_subfolder_files(obj_disk_dir)
        )
        capture_totals = (
            {
                "lights": {"count": 0, "totalSeconds": 0.0},
                "flats": {"count": 0, "totalSeconds": 0.0},
                "darks": {"count": 0, "totalSeconds": 0.0},
                "darkflats": {"count": 0, "totalSeconds": 0.0},
                "other": {"count": 0, "totalSeconds": 0.0},
                "totalFrames": 0,
                "totalSecondsAllFrames": 0.0,
                "subfolders": [],
                "sessionBreakdown": [],
            }
            if is_direct_root_file
            else calculate_object_subfolder_times(obj_disk_dir)
        )
        master_files = [] if is_direct_root_file else _collect_master_files(obj_disk_dir)
        if is_direct_root_file:
            items = sorted(raw_items, key=lambda it: _step_sort_key(it[2]))
            image_files = []
            for full_p, fn, _ in items:
                try:
                    st = os.stat(full_p)
                    sz = int(st.st_size)
                    mt = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d")
                except OSError:
                    sz, mt = 0, ""
                rel_r = to_windows_rel_path(_safe_relpath(full_p, walk_root))
                image_files.append(
                    {
                        "relativePath": rel_r,
                        "objectRelativePath": rel_r,
                        "subfolder": "(root)",
                        "filename": fn,
                        "extension": os.path.splitext(fn)[1].lower(),
                        "fileSizeBytes": sz,
                        "lastModifiedIso": mt,
                        "fullPath": to_display_path(full_p),
                    }
                )
            light_filenames, all_capture_filenames, light_fits_paths, any_fits_paths = [], [], [], []
        else:
            image_files = _collect_object_image_files(obj_disk_dir, walk_root)
            items = [
                (im["fullPath"], im["filename"], im["objectRelativePath"].replace("\\", "/"))
                for im in image_files
            ]
            light_filenames, all_capture_filenames, light_fits_paths, any_fits_paths = _collect_object_capture_filenames(obj_disk_dir)

        prioritized_captures = light_filenames if light_filenames else all_capture_filenames
        existing_obj = (
            existing_by_key.get(folder_key.lower())
            or existing_by_key.get(folder_safe.lower())
        )
        has_csv_rot = (
            manifest_meta.get("rotation_angle_deg") is not None
            or bool(manifest_meta.get("rotation_angle_deg_raw"))
            or (existing_obj is not None and existing_obj.get("rotation_angle_deg") is not None)
        )
        needed_fits_fields: set[str] = set()
        if not (
            (manifest_meta.get("ra") and manifest_meta.get("ra") != "Auto-Pending")
            or (existing_obj and existing_obj.get("ra") and existing_obj.get("ra") != "Auto-Pending")
        ):
            needed_fits_fields.add("ra")
        if not (
            (manifest_meta.get("dec") and manifest_meta.get("dec") != "Auto-Pending")
            or (existing_obj and existing_obj.get("dec") and existing_obj.get("dec") != "Auto-Pending")
        ):
            needed_fits_fields.add("dec")
        if not (manifest_meta.get("mount") or (existing_obj and existing_obj.get("mount"))):
            needed_fits_fields.add("mount")
        if not (
            manifest_meta.get("camera")
            or (existing_obj and existing_obj.get("camera") and existing_obj.get("camera") != "Cooled Astro Camera")
        ):
            needed_fits_fields.add("camera")
        if not (manifest_meta.get("guide_camera") or (existing_obj and existing_obj.get("guide_camera"))):
            needed_fits_fields.add("guide_camera")
        if manifest_meta.get("ccd_temperature_c") is None and (
            existing_obj is None or existing_obj.get("ccd_temperature_c") is None
        ):
            needed_fits_fields.add("ccd_temperature_c")
        if manifest_meta.get("focal") is None and (
            existing_obj is None or existing_obj.get("focal") is None
        ):
            needed_fits_fields.add("focal")
        if not has_csv_rot:
            needed_fits_fields.add("rotation_angle_deg")

        fits_meta = (
            _sample_fits_header_metadata_aleatory(
                light_fits_paths,
                any_fits_paths,
                max_samples=8,
                needed_fields=needed_fits_fields,
            )
            if needed_fits_fields
            else {}
        )
        fits_ra = fits_meta.get("ra", "")
        fits_dec = fits_meta.get("dec", "")
        fits_mount = fits_meta.get("mount", "")
        fits_telescope = fits_meta.get("telescope", "")
        fits_camera = fits_meta.get("camera", "")
        fits_guide_camera = fits_meta.get("guide_camera", "")
        fits_ccd_temp = fits_meta.get("ccd_temperature_c", None)
        fits_focal = fits_meta.get("focal", None)
        fits_rotation = None if has_csv_rot else fits_meta.get("rotation_angle_deg", None)

        light_integrations: list[dict[str, Any]] = []
        merged_groups: dict[tuple[str, float], dict[str, Any]] = {}
        for sf in capture_totals.get("subfolders", []):
            if sf.get("category") != "lights":
                continue
            for grp in sf.get("groups", []):
                if grp.get("subExposureSec", 0) <= 0:
                    continue
                gk = (grp["filter"], float(grp["subExposureSec"]))
                if gk in merged_groups:
                    merged_groups[gk]["frameCount"] += grp["frameCount"]
                    merged_groups[gk]["totalSeconds"] = round(merged_groups[gk]["totalSeconds"] + grp["totalSeconds"], 3)
                else:
                    merged_groups[gk] = dict(grp)
        light_integrations = list(merged_groups.values())

        master_img_item = select_master_priority_image(items)
        primary_item = master_img_item if master_img_item else (items[-1] if items else None)

        if primary_item:
            full_path, primary_name, last_rel = primary_item
            meta = extract_image_metadata(full_path)
            try:
                mtime_date = datetime.fromtimestamp(os.stat(full_path).st_mtime).strftime("%Y-%m-%d")
            except OSError:
                mtime_date = datetime.now().strftime("%Y-%m-%d")
        else:
            full_path, primary_name, last_rel = "", "", ""
            meta = {}
            mtime_date = datetime.now().strftime("%Y-%m-%d")

        exif_camera = f"{meta.get('make', '')} {meta.get('model', '')}".strip()
        cap_camera = next((c for c in (parse_asiair_camera(fn) for fn in prioritized_captures) if c), "")
        img_camera = next((c for c in (parse_asiair_camera(fn) for _, fn, _ in reversed(items)) if c), "")
        detected_camera = exif_camera or cap_camera or img_camera

        cap_rot = next((r for r in (parse_asiair_rotation_angle(fn) for fn in prioritized_captures) if r is not None), None)
        img_rot = next((r for r in (parse_asiair_rotation_angle(fn) for _, fn, _ in reversed(items)) if r is not None), None)
        rotation_angle_deg = cap_rot if cap_rot is not None else img_rot

        discovered_dates: list[str] = sorted(
            {
                d
                for d in (
                    [parse_asiair_date(fn) for fn in prioritized_captures]
                    + [parse_asiair_date(fn) for _, fn, _ in reversed(items)]
                    + [parse_asiair_date(sf.get("subfolderPath", "")) for sf in capture_totals.get("subfolders", [])]
                    + [
                        row.get("date", "")
                        for row in capture_totals.get("sessionBreakdown", [])
                        if row.get("date") and row.get("date") != "Unknown"
                    ]
                    + ([meta.get("date", "")] if meta.get("date") else [])
                )
                if d
            }
        )
        if not discovered_dates:
            discovered_dates = [mtime_date]

        discovered_rel = (
            to_windows_rel_path(_safe_relpath(primary_item[0], walk_root))
            if primary_item
            else (
                to_windows_rel_path(_safe_relpath(items[-1][0], walk_root))
                if items
                else (image_files[-1]["relativePath"] if image_files else "")
            )
        )
        master_image_rel = (
            to_windows_rel_path(_safe_relpath(primary_item[0], walk_root))
            if primary_item
            else discovered_rel
        )
        if not master_image_rel and manifest_meta.get("master_image_path"):
            cand_rel = to_windows_rel_path(manifest_meta["master_image_path"])
            cand_abs = os.path.join(walk_root, cand_rel.replace("\\", os.sep))
            if os.path.isfile(cand_abs):
                master_image_rel = cand_rel

        if is_direct_root_file:
            thumbnail_rel = discovered_rel if discovered_rel.lower().endswith((".jpg", ".jpeg")) else ""
            zoom_image_rel = ""
        else:
            thumb_src = primary_item[0] if primary_item else ""
            if not thumb_src and master_image_rel:
                cand_abs = os.path.join(walk_root, master_image_rel.replace("\\", os.sep))
                if os.path.isfile(cand_abs):
                    thumb_src = cand_abs
            existing_zoom_before = find_object_root_zoom_jpg(obj_disk_dir, folder_key, folder_safe, auto_dir_only=True)
            sig_before = _get_file_sig(existing_zoom_before)
            zoom_image_rel = ensure_object_root_zoom_jpg(
                obj_disk_dir,
                folder_key,
                folder_safe,
                thumb_src,
                walk_root=walk_root,
                max_dim=4096,
                quality=95,
                is_primary=True,
            )
            zoom_abs = (
                os.path.join(walk_root, zoom_image_rel.replace("\\", os.sep).replace("/", os.sep))
                if zoom_image_rel
                else ""
            )
            sig_after = _get_file_sig(zoom_abs)
            zoom_changed = bool(zoom_image_rel) and ((sig_before == (0, 0)) or (sig_before != sig_after))
            thumbnail_rel = ensure_object_root_thumbnail(
                obj_disk_dir,
                folder_key,
                folder_safe,
                zoom_abs or thumb_src,
                walk_root=walk_root,
                target_width=450,
                force_rebuild=zoom_changed,
            )

        if existing_obj is not None:
            existing_obj["raw_folder_name"] = folder_key
            existing_obj["folder_name"] = folder_safe
            existing_obj["file_inventory"] = file_inventory
            existing_obj["master_files"] = master_files
            existing_obj["image_files"] = image_files
            existing_obj["discovered_image_count"] = len(items)
            existing_obj["master_image_path"] = master_image_rel
            existing_obj["discovered_image_path"] = discovered_rel
            existing_obj["thumbnail_path"] = thumbnail_rel
            existing_obj["zoom_image_path"] = zoom_image_rel or existing_obj.get("zoom_image_path", "")
            existing_obj["image_file"] = to_display_path(primary_item[0]) if primary_item else ""
            if str(existing_obj.get("image_url") or "").startswith("/src/assets/images/dso_"):
                existing_obj["image_url"] = ""
            if existing_obj.get("bortle_class") in (None, ""):
                existing_obj["bortle_class"] = 2
            if existing_obj.get("notes"):
                existing_obj["notes"] = _strip_last_step_note(existing_obj["notes"])
            if fits_ra and (not existing_obj.get("ra") or existing_obj.get("ra") == "Auto-Pending"):
                existing_obj["ra"] = fits_ra
            if fits_dec and (not existing_obj.get("dec") or existing_obj.get("dec") == "Auto-Pending"):
                existing_obj["dec"] = fits_dec
            if discovered_dates:
                existing_dates = existing_obj.get("session_dates") or []
                existing_obj["session_dates"] = sorted(set(existing_dates) | set(discovered_dates))
            for k in ("designation", "common_name", "object_type", "constellation", "camera", "mount", "telescope", "guide_camera", "ccd_temperature_c", "focal", "notes", "object_observations", "aperture_mm", "focal_length_mm", "reducer_factor", "pixel_size_um", "bortle_class"):
                if manifest_meta.get(k) not in (None, ""):
                    existing_obj[k] = _strip_last_step_note(manifest_meta[k]) if k == "notes" else manifest_meta[k]
            if not existing_obj.get("camera") or existing_obj.get("camera") == "Cooled Astro Camera":
                if fits_camera:
                    existing_obj["camera"] = fits_camera
                elif detected_camera:
                    existing_obj["camera"] = detected_camera
            if not existing_obj.get("mount") and fits_mount:
                existing_obj["mount"] = fits_mount
            existing_obj["telescope"] = normalize_default_telescope(
                existing_obj.get("telescope"),
                existing_obj.get("mount"),
            )
            existing_obj["aperture_mm"] = normalize_default_aperture_mm(
                existing_obj.get("aperture_mm"),
                existing_obj.get("focal_length_mm") or existing_obj.get("focal") or fits_focal or 500,
            )
            if not existing_obj.get("guide_camera") and fits_guide_camera:
                existing_obj["guide_camera"] = fits_guide_camera
            if manifest_meta.get("rotation_angle_deg") is not None:
                existing_obj["rotation_angle_deg"] = manifest_meta["rotation_angle_deg"]
            elif existing_obj.get("rotation_angle_deg") is None and not has_csv_rot:
                if fits_rotation is not None:
                    existing_obj["rotation_angle_deg"] = fits_rotation
                elif rotation_angle_deg is not None:
                    existing_obj["rotation_angle_deg"] = rotation_angle_deg
            if manifest_meta.get("ccd_temperature_c") is not None:
                existing_obj["ccd_temperature_c"] = manifest_meta["ccd_temperature_c"]
            elif existing_obj.get("ccd_temperature_c") is None and fits_ccd_temp is not None:
                existing_obj["ccd_temperature_c"] = fits_ccd_temp
            if manifest_meta.get("focal") is not None:
                existing_obj["focal"] = manifest_meta["focal"]
            elif existing_obj.get("focal") is None and fits_focal is not None:
                existing_obj["focal"] = fits_focal
            for coord_k in ("ra", "dec"):
                if manifest_meta.get(coord_k) and manifest_meta[coord_k] != "Auto-Pending":
                    existing_obj[coord_k] = manifest_meta[coord_k]
            if manifest_meta.get("session_dates"):
                existing_obj["session_dates"] = sorted(set(existing_obj.get("session_dates") or []) | set(manifest_meta["session_dates"]))
            existing_obj["capture_totals"] = capture_totals
            lights_sec = round(float(capture_totals["lights"]["totalSeconds"]), 3)
            if capture_totals["lights"]["count"] > 0:
                existing_obj["total_integration_seconds"] = lights_sec
                existing_obj["integrations"] = light_integrations
            elif capture_totals["totalFrames"] > 0:
                existing_obj["total_integration_seconds"] = 0.0
                existing_obj["integrations"] = []
            elif manifest_meta.get("integrations"):
                existing_obj["integrations"] = manifest_meta["integrations"]
                existing_obj["total_integration_seconds"] = float(manifest_meta.get("total_integration_seconds") or 0.0)
            else:
                old_ints = existing_obj.get("integrations") or []
                is_synthetic_dummy = (
                    len(old_ints) == 1
                    and str(old_ints[0].get("filter", "")).upper() == "OSC"
                    and float(old_ints[0].get("subExposureSec", 0) or 0) == 300.0
                    and int(old_ints[0].get("frameCount", 0) or 0) == 12
                )
                if is_synthetic_dummy or float(existing_obj.get("total_integration_seconds") or 0) == 3600.0:
                    existing_obj["total_integration_seconds"] = 0.0
                    existing_obj["integrations"] = []
            existing_obj["wbpp_ready"] = (
                capture_totals["lights"]["count"] > 0
                and (capture_totals["darks"]["count"] > 0 or capture_totals["flats"]["count"] > 0)
            )
            merged.append(existing_obj)
            continue

        combined = re.sub(
            r"[_/\\]+",
            " ",
            f"{folder_key} {' '.join(fn for _, fn, _ in items)} {' '.join(prioritized_captures)} {meta.get('description', '')}",
        )

        desig_match = re.search(
            r"\b(Sh2-\d+|NGC\s*\d+|IC\s*\d+|LDN\s*\d+|LBN\s*\d+|VdB\s*\d+|Abell\s*\d+|Barnard\s*\d+|M\s*\d+|C/20\d{2}\s*[A-Z0-9]+)\b",
            combined,
            re.IGNORECASE,
        )
        folder_parts = [p for p in re.split(r"[_-]+", folder_key) if p]
        designation = (
            manifest_meta.get("designation")
            or (
                _normalize_designation(desig_match.group(1))
                if desig_match
                else (folder_parts[0].capitalize() if folder_parts else folder_key)
            )
        )
        desig_compact = re.sub(r"\s+", "", designation).upper()
        common_name = manifest_meta.get("common_name") or format_folder_display_name(folder_key) or designation
        if not manifest_meta.get("common_name") and desig_match and re.sub(r"[^A-Za-z0-9]+", "", common_name).upper() == desig_compact:
            common_name = designation

        obj_type = manifest_meta.get("object_type") or infer_object_type(combined)
        is_solar = obj_type in ("Planet", "Lunar / Solar", "Comet")
        constellation = manifest_meta.get("constellation") or KNOWN_CONSTELLATIONS.get(desig_compact, "Solar System" if is_solar else "Deep Sky")

        focal_match = re.search(r"\b(\d{3,4})\s*mm\b", combined, re.IGNORECASE)
        focal_mm = manifest_meta.get("focal_length_mm") or meta.get("focal_mm") or (int(focal_match.group(1)) if focal_match else 500)
        reducer_factor = float(manifest_meta.get("reducer_factor") or 1.0)
        pixel_size_um = float(manifest_meta.get("pixel_size_um") or 3.76)
        width_px = int(meta.get("width_px") or 6248)
        height_px = int(meta.get("height_px") or 4176)
        fov_w, fov_h, scale = compute_fov_arcmin(focal_mm, reducer_factor, pixel_size_um, width_px, height_px)

        lights_sec = round(float(capture_totals["lights"]["totalSeconds"]), 3)
        if capture_totals["lights"]["count"] > 0:
            total_sec = lights_sec
            integrations = light_integrations
        elif capture_totals["totalFrames"] > 0:
            total_sec = 0.0
            integrations = []
        else:
            total_sec = float(manifest_meta.get("total_integration_seconds") or 0.0)
            integrations = manifest_meta.get("integrations") or []

        notes_parts: list[str] = []
        if capture_totals["totalFrames"] > 0:
            notes_parts.append(
                f"ASIAIR shots: Lights {capture_totals['lights']['count']} ({format_capture_duration(capture_totals['lights']['totalSeconds'])}), "
                f"Flats {capture_totals['flats']['count']} ({format_capture_duration(capture_totals['flats']['totalSeconds'])}), "
                f"Darks {capture_totals['darks']['count']} ({format_capture_duration(capture_totals['darks']['totalSeconds'])}), "
                f"DarkFlats {capture_totals['darkflats']['count']} ({format_capture_duration(capture_totals['darkflats']['totalSeconds'])})."
            )
        elif not items and not master_files:
            notes_parts.append(f"Auto-discovered target subfolder '{folder_key}' under root.")
        if items:
            notes_parts.append(f"Discovered {len(items)} image file(s) (.tif/.jpg) in folder/subfolders.")
        if master_files:
            notes_parts.append(f"PixInsight master files: {len(master_files)} file(s).")
        if detected_camera or rotation_angle_deg is not None:
            rig_bits: list[str] = []
            if detected_camera:
                rig_bits.append(f"Camera {detected_camera}")
            if rotation_angle_deg is not None:
                rig_bits.append(f"Rotation {rotation_angle_deg}°")
            notes_parts.append(" · ".join(rig_bits) + ".")

        has_cal = (
            (
                capture_totals["lights"]["count"] > 0
                and (capture_totals["darks"]["count"] > 0 or capture_totals["flats"]["count"] > 0)
            )
            if capture_totals["totalFrames"] > 0
            else manifest_meta.get("wbpp_ready", False)
        )

        merged_dates = sorted(set(discovered_dates) | set(manifest_meta.get("session_dates") or []))
        final_rot = (
            manifest_meta.get("rotation_angle_deg")
            if manifest_meta.get("rotation_angle_deg") is not None
            else (None if has_csv_rot else (fits_rotation if fits_rotation is not None else rotation_angle_deg))
        )
        resolved_ra = (manifest_meta.get("ra") if manifest_meta.get("ra") and manifest_meta.get("ra") != "Auto-Pending" else "") or fits_ra or "Auto-Pending"
        resolved_dec = (manifest_meta.get("dec") if manifest_meta.get("dec") and manifest_meta.get("dec") != "Auto-Pending" else "") or fits_dec or "Auto-Pending"
        resolved_mount = manifest_meta.get("mount") or fits_mount or ""
        resolved_telescope = normalize_default_telescope(manifest_meta.get("telescope"), resolved_mount)
        resolved_camera = manifest_meta.get("camera") or fits_camera or detected_camera or "Cooled Astro Camera"
        resolved_guide_camera = manifest_meta.get("guide_camera") or fits_guide_camera or ""
        resolved_ccd_temp = manifest_meta.get("ccd_temperature_c") if manifest_meta.get("ccd_temperature_c") is not None else fits_ccd_temp
        resolved_focal = manifest_meta.get("focal") if manifest_meta.get("focal") is not None else fits_focal

        merged.append(
            {
                "designation": designation,
                "common_name": common_name,
                "object_type": obj_type,
                "constellation": constellation,
                "folder_name": folder_safe,
                "raw_folder_name": folder_key,
                "ra": resolved_ra,
                "dec": resolved_dec,
                "mount": resolved_mount,
                "telescope": resolved_telescope,
                "aperture_mm": normalize_default_aperture_mm(manifest_meta.get("aperture_mm"), focal_mm),
                "focal_length_mm": focal_mm,
                "focal": resolved_focal,
                "reducer_factor": reducer_factor,
                "camera": resolved_camera,
                "guide_camera": resolved_guide_camera,
                "ccd_temperature_c": resolved_ccd_temp,
                "pixel_size_um": pixel_size_um,
                "sensor_width_px": width_px,
                "sensor_height_px": height_px,
                "fov_width_arcmin": fov_w,
                "fov_height_arcmin": fov_h,
                "image_scale_arcsec_px": scale,
                "bortle_class": manifest_meta.get("bortle_class") if manifest_meta.get("bortle_class") is not None else 2,
                "rotation_angle_deg": final_rot,
                "session_dates": merged_dates,
                "integrations": integrations,
                "total_integration_seconds": total_sec,
                "capture_totals": capture_totals,
                "file_inventory": file_inventory,
                "master_files": master_files,
                "image_files": image_files,
                "master_image_path": master_image_rel,
                "discovered_image_path": discovered_rel,
                "thumbnail_path": thumbnail_rel,
                "zoom_image_path": zoom_image_rel,
                "discovered_image_count": len(items),
                "wbpp_ready": has_cal,
                "image_file": to_display_path(primary_item[0]) if primary_item else "",
                "notes": _strip_last_step_note(manifest_meta.get("notes") or " ".join(notes_parts)),
                "object_observations": manifest_meta.get("object_observations") or "",
            }
        )
    enrich_dso_objects_with_wikipedia(merged, max_workers=4)
    return merged


def _build_dso_folder_key_set(objects: list[dict[str, Any]]) -> set[str]:
    keys: set[str] = set()
    for o in objects:
        if str(o.get("image_url") or "").startswith("/src/assets/images/dso_"):
            continue
        for field in ("raw_folder_name", "folder_name"):
            val = str(o.get(field) or "").strip().lower()
            if val:
                keys.add(val)
                keys.add(re.sub(r"[^A-Za-z0-9_-]+", "_", val))
    return keys


def discover_new_dso_objects_only(
    dso_root: str,
    existing_objects: list[dict[str, Any]],
) -> dict[str, Any]:
    """Check Now: search ONLY for new folders on disk using the latest .jpg/.tif rules, without touching existing items."""
    exclude_keys = _build_dso_folder_key_set(existing_objects)
    added = discover_dso_from_root(dso_root, [], exclude_folders=exclude_keys)
    scan_ts = datetime.now().isoformat(timespec="seconds")
    now_ms = int(datetime.now().timestamp() * 1000)
    for idx, obj in enumerate(added):
        if not obj.get("id"):
            obj["id"] = f"dso-{now_ms}-{idx}"
        obj["updated_at"] = obj.get("updated_at") or scan_ts
    if added:
        sync_dso_library_to_disk(dso_root, added, preserve_existing_rotation=True)
    preserved = [dict(o) for o in existing_objects]
    return {
        "objects": preserved + added,
        "addedObjects": added,
        "addedCount": len(added),
    }


def refresh_single_dso_object(
    dso_root: str,
    existing_objects: list[dict[str, Any]],
    target_id: str = "",
    folder_name: str = "",
) -> dict[str, Any]:
    """Individually evaluate a single object using the latest master/ .jpg/.tif quality rules and renew its dso_zoom & dso_thumbnail."""
    tid = str(target_id or "").strip().lower()
    fname = str(folder_name or "").strip().lower()
    target_idx = -1
    for idx, o in enumerate(existing_objects):
        oid = str(o.get("id") or "").strip().lower()
        ofn = str(o.get("folder_name") or "").strip().lower()
        oraw = str(o.get("raw_folder_name") or "").strip().lower()
        if (tid and oid == tid) or (fname and (ofn == fname or oraw == fname)):
            target_idx = idx
            break
    if target_idx < 0:
        return {"object": None, "objects": list(existing_objects), "renewed": False, "updatedCount": 0}

    target_obj = dict(existing_objects[target_idx])
    only_keys = _build_dso_folder_key_set([target_obj])
    discovered_single = discover_dso_from_root(dso_root, [target_obj], only_folders=only_keys)
    candidate = dict(discovered_single[0]) if discovered_single else target_obj
    if target_obj.get("id"):
        candidate["id"] = target_obj["id"]
    zoom_res = review_dso_zoom_from_subdirs(dso_root, [candidate], force_renew=True)
    candidate["updated_at"] = datetime.now().isoformat(timespec="seconds")
    sync_dso_library_to_disk(dso_root, [candidate], preserve_existing_rotation=True)

    next_objects = [dict(o) for o in existing_objects]
    next_objects[target_idx] = candidate
    return {
        "object": candidate,
        "objects": next_objects,
        "renewed": int(zoom_res.get("renewedCount") or 0) > 0,
        "updatedCount": int(zoom_res.get("updatedCount") or 0),
    }


def sync_dso_library_to_disk(
    dso_root: str,
    dso_objects: list[dict[str, Any]],
    preserve_existing_rotation: bool = False,
) -> dict[str, str]:
    """
    Write dso_metadata.json, dso_manifest_<folder_name>.csv, thumbnails, and zoom JPGs inside
    each object's _AstroHomeSuite_Data subfolder on disk (migrating legacy root files),
    and write a master dso_library_index.csv in dso_root.
    """
    raw_cleaned = str(dso_root or "").strip()
    if not raw_cleaned:
        return {"master_csv": "", "objects_synced": "0"}
    norm_root = ensure_long_dir(raw_cleaned)
    master_csv_path = normalize_win_path(os.path.join(norm_root, "dso_library_index.csv"))

    single_obj_mode = _looks_like_single_object_folder(norm_root)
    disk_entries: list[str] = []
    if os.path.isdir(norm_root):
        disk_entries = [
            e
            for e in sorted(os.listdir(norm_root))
            if not e.startswith(".")
            and e.lower() != "_archive"
            and not _is_auto_files_dir(e)
            and os.path.isdir(os.path.join(norm_root, e))
        ]

    metadata_written = 0
    manifests_written = 0
    master_written = 0
    master_rows: list[dict[str, Any]] = []
    for obj in dso_objects:
        preferred_folder = (obj.get("raw_folder_name") or obj["folder_name"]).strip()
        sanitized_folder = obj["folder_name"].strip()
        if single_obj_mode:
            folder_name = os.path.basename(os.path.normpath(to_display_path(norm_root))) or preferred_folder or sanitized_folder
            obj_dir = norm_root
        else:
            matched_disk = next(
                (
                    e
                    for e in disk_entries
                    if e.lower() == preferred_folder.lower()
                    or e.lower() == sanitized_folder.lower()
                    or re.sub(r"[^A-Za-z0-9_-]+", "_", e).lower() == sanitized_folder.lower()
                ),
                "",
            )
            folder_name = matched_disk or preferred_folder or sanitized_folder
            if not matched_disk and str(obj.get("image_url") or "").startswith("/src/assets/images/dso_"):
                continue
            cand_dir = normalize_win_path(os.path.join(norm_root, folder_name))
            if not os.path.isdir(cand_dir):
                continue
            obj_dir = cand_dir

        migrate_object_generated_files_to_auto_dir(obj_dir)
        auto_dir = _get_auto_files_dir(obj_dir, create=True)

        ct = obj.get("capture_totals") or calculate_object_subfolder_times(obj_dir)
        obj["capture_totals"] = ct
        if ct.get("lights", {}).get("count", 0) > 0:
            obj["total_integration_seconds"] = round(float(ct["lights"]["totalSeconds"]), 3)
        elif ct.get("totalFrames", 0) > 0:
            obj["total_integration_seconds"] = 0.0
            obj["integrations"] = []
        inv = obj.get("file_inventory") or _count_object_subfolder_files(obj_dir)
        obj["file_inventory"] = inv
        masters = obj.get("master_files") if obj.get("master_files") is not None else _collect_master_files(obj_dir)
        obj["master_files"] = masters
        img_files = obj.get("image_files") if obj.get("image_files") is not None else _collect_object_image_files(obj_dir, norm_root)
        obj["image_files"] = img_files
        thumb_src = ""
        if img_files:
            items = [
                (im["fullPath"], im["filename"], im["objectRelativePath"].replace("\\", "/"))
                for im in img_files
                if im.get("fullPath")
            ]
            chosen_item = select_master_priority_image(items)
            if chosen_item and os.path.isfile(chosen_item[0]):
                thumb_src = chosen_item[0]
        if not thumb_src:
            cand_img = str(obj.get("image_file") or "").strip()
            if cand_img and os.path.isfile(cand_img):
                thumb_src = cand_img
        if not thumb_src:
            for cand_rel in (obj.get("master_image_path"), obj.get("discovered_image_path")):
                if cand_rel:
                    cand_abs = os.path.join(norm_root, str(cand_rel).replace("\\", os.sep))
                    if os.path.isfile(cand_abs):
                        thumb_src = cand_abs
                        break
        existing_zoom_before = find_object_root_zoom_jpg(obj_dir, folder_name, sanitized_folder, auto_dir_only=True)
        sig_before = _get_file_sig(existing_zoom_before)
        zoom_rel = ensure_object_root_zoom_jpg(
            obj_dir,
            folder_name,
            sanitized_folder,
            thumb_src,
            walk_root=norm_root,
            max_dim=4096,
            quality=95,
            is_primary=True,
        )
        zoom_abs = (
            os.path.join(norm_root, zoom_rel.replace("\\", os.sep).replace("/", os.sep))
            if zoom_rel
            else ""
        )
        sig_after = _get_file_sig(zoom_abs)
        zoom_changed = bool(zoom_rel) and ((sig_before == (0, 0)) or (sig_before != sig_after))
        if zoom_rel:
            obj["zoom_image_path"] = zoom_rel
        thumb_rel = ensure_object_root_thumbnail(
            obj_dir,
            folder_name,
            sanitized_folder,
            zoom_abs or thumb_src,
            walk_root=norm_root,
            target_width=450,
            force_rebuild=zoom_changed,
        )
        if thumb_rel:
            obj["thumbnail_path"] = thumb_rel
        cleaned_notes = _strip_last_step_note(obj.get("notes", ""))
        obj["notes"] = cleaned_notes
        resolved_tel_csv = normalize_default_telescope(obj.get("telescope"), obj.get("mount"))
        resolved_apt_csv = normalize_default_aperture_mm(obj.get("aperture_mm"), obj.get("focal_length_mm"))
        obj["telescope"] = resolved_tel_csv
        obj["aperture_mm"] = resolved_apt_csv

        # Write JSON sidecar inside _AstroHomeSuite_Data only if missing or changed (ignoring volatile timestamps)
        meta_path = normalize_win_path(os.path.join(auto_dir, "dso_metadata.json"))
        def _strip_meta_ts(payload: dict[str, Any]) -> dict[str, Any]:
            return {k: v for k, v in payload.items() if k not in ("updated_at", "updatedAt")}

        existing_meta_obj: Optional[dict[str, Any]] = None
        if os.path.isfile(meta_path):
            try:
                with open(meta_path, "r", encoding="utf-8") as fh:
                    parsed_meta = json.load(fh)
                if isinstance(parsed_meta, dict):
                    existing_meta_obj = parsed_meta
            except (OSError, ValueError, TypeError):
                existing_meta_obj = None

        if existing_meta_obj is not None and _strip_meta_ts(existing_meta_obj) == _strip_meta_ts(obj):
            if existing_meta_obj.get("updated_at"):
                obj["updated_at"] = existing_meta_obj["updated_at"]
        else:
            next_meta_text = json.dumps(obj, indent=2)
            with open(meta_path, "w", encoding="utf-8") as fh:
                fh.write(next_meta_text)
            metadata_written += 1

        # Write per-object dso_manifest_<folder_name>.csv inside _AstroHomeSuite_Data
        existing_manifest = ""
        try:
            for entry in sorted(os.listdir(auto_dir)):
                if _is_manifest_filename(entry) and os.path.isfile(os.path.join(auto_dir, entry)):
                    existing_manifest = entry
                    break
        except OSError:
            existing_manifest = ""

        manifest_filename = existing_manifest or f"dso_manifest_{folder_name}.csv"
        manifest_path = normalize_win_path(os.path.join(auto_dir, manifest_filename))
        total_hours = round(obj.get("total_integration_seconds", 0) / 3600.0, 2)
        integrations_summary = "; ".join(
            f"{item['filter']}:{item['frameCount']}x{item['subExposureSec']}s"
            for item in obj.get("integrations", [])
        )
        subfolder_summary = "; ".join(
            f"{to_windows_rel_path(sf['subfolderPath'])}:{sf['frameCount']}x={format_capture_duration(sf['totalSeconds'])}({sf['totalSeconds']}s)"
            for sf in ct.get("subfolders", [])
        )
        sub_file_counts = "; ".join(
            f"{to_windows_rel_path(sub)}={cnt}" for sub, cnt in sorted(inv.get("bySubfolder", {}).items())
        )
        master_summary = "; ".join(
            to_windows_rel_path(m.get("relativePath", ""))
            for m in masters
            if m.get("relativePath")
        )
        discovered_img_summary = "; ".join(
            to_windows_rel_path(im.get("objectRelativePath") or im.get("relativePath", ""))
            for im in img_files
            if im.get("objectRelativePath") or im.get("relativePath")
        )
        master_image_path = to_windows_rel_path(obj.get("master_image_path", ""))
        bortle_val = obj.get("bortle_class")
        resolved_bortle = 2 if bortle_val in (None, "") else bortle_val

        rot_val = obj.get("rotation_angle_deg")
        ccd_temp_val = obj.get("ccd_temperature_c")
        focal_val = obj.get("focal")
        row = {
            "Root_Directory": to_display_path(norm_root),
            "Object_Folder": to_display_path(obj_dir),
            "Designation": obj.get("designation", ""),
            "Common_Name": obj.get("common_name", ""),
            "Object_Type": obj.get("object_type", ""),
            "Constellation": obj.get("constellation", ""),
            "RA": obj.get("ra", ""),
            "Dec": obj.get("dec", ""),
            "Mount": obj.get("mount", ""),
            "Telescope": resolved_tel_csv,
            "Aperture_mm": resolved_apt_csv,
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
            "Bortle_Class": resolved_bortle,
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
            "Total_All_Data_Sec": ct["totalSecondsAllFrames"],
            "Subfolder_Totals": subfolder_summary,
            "Filter_Breakdown": integrations_summary,
            "Session_Dates": ", ".join(obj.get("session_dates", [])),
            "WBPP_Ready": "Yes" if obj.get("wbpp_ready", False) else "No",
            "Notes": cleaned_notes,
            "Object_Observations": obj.get("object_observations", ""),
            "Total_Subfolder_Files": inv.get("totalFiles", ct.get("totalFrames", 0)),
            "Subfolder_File_Counts": sub_file_counts,
            "Master_Files_Count": len(masters),
            "Master_Files": master_summary,
            "Image_Files_Count": len(img_files),
            "Image_Files": discovered_img_summary,
            "Master_Image_Path": master_image_path,
        }

        def _csv_cells_same(prev_v: Any, next_v: Any) -> bool:
            sa = str(prev_v if prev_v is not None else "").strip()
            sb = str(next_v if next_v is not None else "").strip()
            if sa == sb:
                return True
            try:
                fa = float(sa)
                fb = float(sb)
                if math.isfinite(fa) and math.isfinite(fb):
                    return abs(fa - fb) <= 1e-6
            except (ValueError, TypeError):
                pass
            return False

        def _preserve_csv_rotation_and_check_same(prev_csv_text: str, next_rows_list: list[dict[str, Any]]) -> bool:
            cleaned_prev = (prev_csv_text or "").lstrip("\ufeff")
            if not cleaned_prev.strip():
                return False
            try:
                prev_rows_list = [
                    {str(k).strip(): (str(v) if v is not None else "") for k, v in r.items() if k is not None}
                    for r in csv.DictReader(io.StringIO(cleaned_prev))
                    if r and any(str(v or "").strip() for v in r.values())
                ]
            except Exception:
                return False
            if len(prev_rows_list) != len(next_rows_list):
                return False
            prev_by_folder: dict[str, dict[str, str]] = {}
            for pr in prev_rows_list:
                fk = os.path.basename(str(pr.get("Object_Folder") or "").replace("\\", "/").rstrip("/")).lower()
                if fk:
                    prev_by_folder[fk] = pr
            all_same = True
            for idx_r, nr in enumerate(next_rows_list):
                nf_key = os.path.basename(str(nr.get("Object_Folder") or "").replace("\\", "/").rstrip("/")).lower()
                pr = prev_by_folder.get(nf_key) if (len(next_rows_list) > 1 and nf_key in prev_by_folder) else prev_rows_list[idx_r]
                pr_lower = {k.lower(): v for k, v in pr.items()}
                existing_rot = str(pr_lower.get("rotation_angle_deg", "") or "").strip()
                if preserve_existing_rotation and existing_rot != "":
                    nr["Rotation_Angle_deg"] = existing_rot
                for col_name, col_val in nr.items():
                    if col_name.lower() not in pr_lower:
                        if str(col_val if col_val is not None else "").strip() != "":
                            all_same = False
                    elif not _csv_cells_same(pr_lower.get(col_name.lower(), ""), col_val):
                        all_same = False
            return all_same

        prev_manifest_csv = ""
        if os.path.isfile(manifest_path):
            try:
                with open(manifest_path, "r", newline="", encoding="utf-8") as fh:
                    prev_manifest_csv = fh.read()
            except OSError:
                prev_manifest_csv = ""
        manifest_unchanged = _preserve_csv_rotation_and_check_same(prev_manifest_csv, [row])
        if not manifest_unchanged:
            manifest_buf = io.StringIO()
            manifest_writer = csv.DictWriter(manifest_buf, fieldnames=list(row.keys()))
            manifest_writer.writeheader()
            manifest_writer.writerow(row)
            next_manifest_csv = manifest_buf.getvalue()
            if prev_manifest_csv != next_manifest_csv:
                with open(manifest_path, "w", newline="", encoding="utf-8") as fh:
                    fh.write(next_manifest_csv)
                manifests_written += 1

        master_rows.append(row)

    if master_rows:
        def _csv_cells_same_master(prev_v: Any, next_v: Any) -> bool:
            sa = str(prev_v if prev_v is not None else "").strip()
            sb = str(next_v if next_v is not None else "").strip()
            if sa == sb:
                return True
            try:
                fa = float(sa)
                fb = float(sb)
                if math.isfinite(fa) and math.isfinite(fb):
                    return abs(fa - fb) <= 1e-6
            except (ValueError, TypeError):
                pass
            return False

        def _preserve_master_and_check_same(prev_csv_text: str, next_rows_list: list[dict[str, Any]]) -> bool:
            cleaned_prev = (prev_csv_text or "").lstrip("\ufeff")
            if not cleaned_prev.strip():
                return False
            try:
                prev_rows_list = [
                    {str(k).strip(): (str(v) if v is not None else "") for k, v in r.items() if k is not None}
                    for r in csv.DictReader(io.StringIO(cleaned_prev))
                    if r and any(str(v or "").strip() for v in r.values())
                ]
            except Exception:
                return False
            if len(prev_rows_list) != len(next_rows_list):
                return False
            prev_by_folder: dict[str, dict[str, str]] = {}
            for pr in prev_rows_list:
                fk = os.path.basename(str(pr.get("Object_Folder") or "").replace("\\", "/").rstrip("/")).lower()
                if fk:
                    prev_by_folder[fk] = pr
            all_same = True
            for idx_r, nr in enumerate(next_rows_list):
                nf_key = os.path.basename(str(nr.get("Object_Folder") or "").replace("\\", "/").rstrip("/")).lower()
                pr = prev_by_folder.get(nf_key) if nf_key in prev_by_folder else prev_rows_list[idx_r]
                pr_lower = {k.lower(): v for k, v in pr.items()}
                existing_rot = str(pr_lower.get("rotation_angle_deg", "") or "").strip()
                if existing_rot != "" and str(nr.get("Rotation_Angle_deg", "") or "").strip() == "":
                    nr["Rotation_Angle_deg"] = existing_rot
                for col_name, col_val in nr.items():
                    if col_name.lower() not in pr_lower:
                        if str(col_val if col_val is not None else "").strip() != "":
                            all_same = False
                    elif not _csv_cells_same_master(pr_lower.get(col_name.lower(), ""), col_val):
                        all_same = False
            return all_same

        prev_master_csv = ""
        if os.path.isfile(master_csv_path):
            try:
                with open(master_csv_path, "r", newline="", encoding="utf-8") as fh:
                    prev_master_csv = fh.read()
            except OSError:
                prev_master_csv = ""
        master_unchanged = _preserve_master_and_check_same(prev_master_csv, master_rows)
        if not master_unchanged:
            master_buf = io.StringIO()
            master_writer = csv.DictWriter(master_buf, fieldnames=list(master_rows[0].keys()))
            master_writer.writeheader()
            master_writer.writerows(master_rows)
            next_master_csv = master_buf.getvalue()
            if prev_master_csv != next_master_csv:
                with open(master_csv_path, "w", newline="", encoding="utf-8") as fh:
                    fh.write(next_master_csv)
                master_written += 1

    return {
        "dso_root": to_display_path(norm_root),
        "master_index_csv": to_display_path(master_csv_path),
        "objects_written": str(len(dso_objects)),
        "metadata_written": str(metadata_written),
        "manifests_written": str(manifests_written),
        "master_written": str(master_written),
    }
