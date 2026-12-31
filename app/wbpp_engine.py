"""
wbpp_engine.py — ASIAIR -> PixInsight WBPP Directory Rebuilder & Automated Organization Engine
Transforms ASIAIR Autorun/Plan/Live directory outputs into the standardized WBPP keyword hierarchy:
  <WBPP_Root>/<Object>/<FrameType (Light|Dark|Flat|DarkFlat)>/FILTER_<Filter>/EXPOSURE_<Duration>s/<File>
Uses shutil.copy2 (preserve) or shutil.move (in-place) with Windows long-path support.
"""

from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass
from typing import Optional

from win_paths import ensure_long_dir, normalize_win_path, to_display_path


VALID_FRAME_EXTENSIONS = {".fit", ".fits", ".fts", ".xisf", ".xsif", ".raw", ".cr2", ".nef", ".arw", ".tif", ".tiff"}

EXPOSURE_RE = re.compile(r"(?:^|[_\s-])(?:exp(?:osure)?[_-]?)?(\d+(?:\.\d+)?)\s*s(?:ec)?(?=$|[_\s-])", re.IGNORECASE)
EXP_MS_RE = re.compile(r"(?:^|[_\s-])(?:exp(?:osure)?[_-]?)?(\d+(?:\.\d+)?)\s*ms(?=$|[_\s-])", re.IGNORECASE)
EXPLICIT_FILTER_RE = re.compile(r"(?:^|[_\s-])filter[_-]([A-Za-z0-9-]+)(?=$|[_\s-])", re.IGNORECASE)
FILTER_RE = re.compile(
    r"(?:_|^)(Ha|OIII|SII|LRGB|Lum|L|Red|Green|Blue|R|G|B|DuoBand|L-eXtreme|L-Enhance|L-Ultimate|L-Pro|UVIR|UV-IR|UVIRCut|IRCut|UHC|CLS|ALP-T|NoFilter|Clear)(?:_|$)",
    re.IGNORECASE,
)
CAMERA_RE = re.compile(
    r"(?:^|[_\s/\\-])((?:ZWO[\s_]*)?ASI\d{3,4}(?:MC|MM|GT)?(?:[\s_-]?(?:Pro|Air|Duo))?|\d{3,4}(?:MC|MM)(?:Pro|Air|Duo)?|QHY\d{3,4}[A-Z]*|Canon[\s_]+EOS[\s_]+\w+|Nikon[\s_]+Z?\d+\w*|Sony[\s_]+A\d+\w*)(?=$|[_\s/\\.-])",
    re.IGNORECASE,
)
ROTATION_RE = re.compile(r"(?:^|[_\s/\\-])([+-]?\d+(?:\.\d+)?)\s*deg(?=$|[_\s/\\.-])", re.IGNORECASE)
GAIN_RE = re.compile(r"(gain\d+)", re.IGNORECASE)
BIN_RE = re.compile(r"(Bin\d+)", re.IGNORECASE)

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


@dataclass
class WbppPlanItem:
    source_file: str
    target_file: str
    object_name: str
    frame_type: str
    filter_token: str
    exposure_token: str
    camera: str = ""
    rotation_angle_deg: Optional[float] = None


def detect_frame_type(rel_path: str, filename: str, map_bias_to_darkflat: bool = True) -> str:
    combined = f"{rel_path}/{filename}".lower()
    if "darkflat" in combined or "dark_flat" in combined or "flatdark" in combined:
        return "DarkFlat"
    if "bias" in combined:
        return "DarkFlat" if map_bias_to_darkflat else "DarkFlat"
    if "flat" in combined:
        return "Flat"
    if "dark" in combined:
        return "Dark"
    return "Light"


def read_xisf_header_info(file_path: str) -> tuple[float, str]:
    """Read EXPTIME/EXPOSURE and FILTER from an XISF0100 XML header without loading pixel data."""
    if not file_path or not os.path.splitext(file_path)[1].lower() in (".xisf", ".xsif"):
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


def detect_exposure_token(filename: str, full_path: str = "") -> str:
    stem = os.path.splitext(filename)[0]
    ms_match = EXP_MS_RE.search(stem)
    if ms_match:
        sec = float(ms_match.group(1)) / 1000.0
        return f"EXPOSURE_{sec:g}s"
    s_match = EXPOSURE_RE.search(stem)
    if s_match:
        sec = float(s_match.group(1))
        return f"EXPOSURE_{sec:g}s"
    if full_path and os.path.splitext(filename)[1].lower() in (".xisf", ".xsif"):
        x_exp, _ = read_xisf_header_info(full_path)
        if x_exp > 0:
            return f"EXPOSURE_{x_exp:g}s"
    return "EXPOSURE_UNKNOWN"


def detect_camera(filename: str) -> str:
    match = CAMERA_RE.search(os.path.splitext(filename)[0])
    if match:
        return re.sub(r"\s+", " ", match.group(1).replace("_", " ")).strip()
    return ""


def detect_rotation_angle(filename: str) -> Optional[float]:
    stem = os.path.splitext(os.path.basename(filename))[0]
    match = re.search(r"(?:^|_)([+-]?\d+(?:\.\d+)?)\s*deg(?:_|$)", stem, re.IGNORECASE) or ROTATION_RE.search(stem)
    if not match:
        return None
    try:
        return round(float(match.group(1)), 2)
    except ValueError:
        return None


def detect_filter_token(filename: str, frame_type: str, full_path: str = "") -> str:
    if frame_type in ("Dark", "DarkFlat"):
        return "FILTER_NONE"

    stem = os.path.splitext(filename)[0]
    exp_flt = EXPLICIT_FILTER_RE.search(stem)
    if exp_flt:
        tok = exp_flt.group(1).strip()
        if tok and tok.lower() not in ("none", "mono", "cfa", "rgb"):
            canonical = CANONICAL_FILTER_MAP.get(tok.lower(), tok)
            return f"FILTER_{canonical}"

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
            if detect_camera(tok) or re.match(r"^(?:zwo|qhy)$", tok, re.IGNORECASE):
                continue
            canonical = CANONICAL_FILTER_MAP.get(tok.lower(), tok)
            return f"FILTER_{canonical}"

    match = FILTER_RE.search(stem)
    if match:
        token = match.group(1)
        canonical = CANONICAL_FILTER_MAP.get(token.lower(), token)
        return f"FILTER_{canonical}"
    if full_path and os.path.splitext(filename)[1].lower() in (".xisf", ".xsif"):
        _, x_flt = read_xisf_header_info(full_path)
        if x_flt:
            canonical = CANONICAL_FILTER_MAP.get(x_flt.lower(), x_flt)
            return f"FILTER_{canonical}"
    return "FILTER_OSC"


def detect_object_name(rel_path: str, filename: str, default_override: str = "") -> str:
    if default_override.strip():
        return re.sub(r"[^A-Za-z0-9_\-]+", "_", default_override.strip())

    # Typical ASIAIR filename: Light_vdb158_300.0s_Bin1_2600MC_UVIR_gain101_...
    stem = os.path.splitext(filename)[0]
    parts = stem.split("_")
    if len(parts) >= 2 and parts[0].lower() in ("light", "dark", "flat", "bias", "darkflat"):
        candidate = parts[1]
        if not EXPOSURE_RE.match(f"_{candidate}_") and candidate.lower() not in ("bin1", "bin2"):
            return re.sub(r"[^A-Za-z0-9_\-]+", "_", candidate)

    # Fallback to parent folder outside Autorun/Plan/Light
    folders = [p for p in rel_path.replace("\\", "/").split("/") if p]
    skip = {"autorun", "plan", "live", "light", "lights", "dark", "darks", "flat", "flats", "bias", "biases", "darkflat", "darkflats", "master", "masters"}
    for folder in folders:
        if folder.lower() not in skip:
            return re.sub(r"[^A-Za-z0-9_\-]+", "_", folder)

    return "Calibration_Shared"


def build_wbpp_plan(
    asiair_source_root: str,
    wbpp_output_root: str,
    default_object_override: str = "",
    map_bias_to_darkflat: bool = True,
) -> list[WbppPlanItem]:
    norm_src = normalize_win_path(asiair_source_root)
    norm_out = normalize_win_path(wbpp_output_root)

    if not os.path.exists(norm_src):
        raise FileNotFoundError(f"ASIAIR source folder not found: {to_display_path(norm_src)}")

    plan: list[WbppPlanItem] = []
    for root, _, files in os.walk(norm_src):
        rel_root = os.path.relpath(root, norm_src)
        if rel_root == ".":
            rel_root = ""

        for fname in sorted(files):
            ext = os.path.splitext(fname)[1].lower()
            if ext not in VALID_FRAME_EXTENSIONS:
                continue

            src_file = normalize_win_path(os.path.join(root, fname))
            frame_type = detect_frame_type(rel_root, fname, map_bias_to_darkflat=map_bias_to_darkflat)
            filter_token = detect_filter_token(fname, frame_type, full_path=src_file)
            exposure_token = detect_exposure_token(fname, full_path=src_file)
            object_name = detect_object_name(
                rel_root,
                fname,
                default_override=default_object_override if frame_type == "Light" else (default_object_override or "Shared_Calibrations"),
            )

            target_file = normalize_win_path(
                os.path.join(norm_out, object_name, frame_type, filter_token, exposure_token, fname)
            )
            plan.append(
                WbppPlanItem(
                    source_file=src_file,
                    target_file=target_file,
                    object_name=object_name,
                    frame_type=frame_type,
                    filter_token=filter_token,
                    exposure_token=exposure_token,
                    camera=detect_camera(fname),
                    rotation_angle_deg=detect_rotation_angle(fname),
                )
            )
    return plan


def execute_wbpp_plan(
    plan: list[WbppPlanItem],
    operation_mode: str = "copy_preserve",
    dry_run: bool = False,
) -> dict[str, int]:
    """Execute WBPP directory rebuild using shutil.copy2 or shutil.move."""
    summary = {"total": len(plan), "processed": 0, "skipped": 0, "failed": 0}
    for item in plan:
        if os.path.exists(item.target_file):
            summary["skipped"] += 1
            continue
        if dry_run:
            summary["processed"] += 1
            continue
        try:
            ensure_long_dir(os.path.dirname(item.target_file))
            if operation_mode == "move_organize":
                shutil.move(item.source_file, item.target_file)
            else:
                shutil.copy2(item.source_file, item.target_file)
            summary["processed"] += 1
        except Exception:
            summary["failed"] += 1
    return summary
