#!/usr/bin/env python3
"""
xisf_reader.py — Full PixInsight XISF 1.0 Reader, Decoder & STF Auto-Stretch Engine
Supports:
  - XISF 1.0 monolithic binary header ("XISF0100") XML metadata extraction
  - All <FITSKeyword>, <Property>, <Image>, and PixInsight ProcessingHistory entries
  - Uncompressed, zlib, lz4, lz4hc, zstd (when zstd module available) + byte-unshuffling (+sh)
  - UInt8, UInt16, UInt32, Float32, Float64; Planar & Normal storage; Gray & RGB
  - PixInsight ScreenTransferFunction (MAD + MTF) auto-stretch (linked, unlinked, linear)
  - Zero-dependency pure-Python PNG encoder + NumPy fast path when available
"""

from __future__ import annotations

import base64
import math
import os
import re
import struct
import xml.etree.ElementTree as ET
import zlib
from typing import Any, Optional

XISF_SIGNATURE = b"XISF0100"
STF_SHADOWS_CLIP = -2.8
STF_TARGET_BG = 0.25


def is_xisf_filename(name: str) -> bool:
    low = (name or "").strip().lower()
    return low.endswith(".xisf") or low.endswith(".xsif")


def _strip_tag(tag: str) -> str:
    if "}" in tag:
        return tag.split("}", 1)[1]
    return tag


def _format_hms_from_hours(hours_val: float) -> str:
    wrapped = ((hours_val % 24.0) + 24.0) % 24.0
    h = int(math.floor(wrapped))
    rem_m = (wrapped - h) * 60.0
    m = int(math.floor(rem_m))
    s = round((rem_m - m) * 60.0, 1)
    if s >= 60.0:
        return _format_hms_from_hours(wrapped + 1.0 / 3600.0)
    s_str = f"{int(s):02d}" if abs(s - round(s)) < 1e-6 else f"{s:04.1f}"
    return f"{h:02d}h {m:02d}m {s_str}s"


def _format_dms_from_degrees(deg_val: float) -> str:
    sign = "-" if deg_val < 0 else "+"
    abs_v = min(90.0, abs(deg_val))
    d = int(math.floor(abs_v))
    rem_m = (abs_v - d) * 60.0
    m = int(math.floor(rem_m))
    s = int(round((rem_m - m) * 60.0))
    if s >= 60:
        return _format_dms_from_degrees((-1.0 if deg_val < 0 else 1.0) * (abs_v + 1.0 / 3600.0))
    return f"{sign}{d:02d}\u00b0 {m:02d}' {s:02d}\""


def _normalize_ra_text(raw: str) -> Optional[str]:
    cleaned = (raw or "").strip().strip("'\"").strip()
    if not cleaned:
        return None
    m = re.match(r"^(\d{1,2})[\s:h\u00b0]+(\d{1,2})[\s:m']+(\d{1,2}(?:\.\d+)?)\s*s?$", cleaned, re.IGNORECASE)
    if m:
        hh = int(m.group(1))
        mm = int(m.group(2))
        ss = float(m.group(3))
        s_str = f"{int(ss):02d}" if abs(ss - round(ss)) < 1e-6 else f"{ss:04.1f}"
        return f"{hh:02d}h {mm:02d}m {s_str}s"
    try:
        num = float(cleaned)
        if 0.0 <= num <= 360.0:
            return _format_hms_from_hours(num / 15.0)
    except ValueError:
        pass
    return None


def _normalize_dec_text(raw: str) -> Optional[str]:
    cleaned = (raw or "").strip().strip("'\"").strip()
    if not cleaned:
        return None
    m = re.match(r"^([+-]?)(\d{1,2})[\s:d\u00b0]+(\d{1,2})[\s:m']+(\d{1,2}(?:\.\d+)?)\s*\"?$", cleaned, re.IGNORECASE)
    if m:
        sign = "-" if m.group(1) == "-" else "+"
        dd = int(m.group(2))
        mm = int(m.group(3))
        ss = min(59, int(round(float(m.group(4)))))
        return f"{sign}{dd:02d}\u00b0 {mm:02d}' {ss:02d}\""
    try:
        num = float(cleaned)
        if -90.0 <= num <= 90.0:
            return _format_dms_from_degrees(num)
    except ValueError:
        pass
    return None


def _parse_float(raw: Any) -> Optional[float]:
    if raw is None:
        return None
    m = re.search(r"([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)", str(raw).strip())
    if not m:
        return None
    try:
        v = float(m.group(1))
        return v if math.isfinite(v) else None
    except ValueError:
        return None


def _parse_compression(raw: str) -> tuple[str, bool, Optional[int], Optional[int]]:
    if not raw:
        return "none", False, None, None
    parts = [p.strip() for p in raw.split(":")]
    codec_raw = parts[0].lower()
    byte_shuffled = "+sh" in codec_raw
    base = codec_raw.replace("+sh", "")
    if base in ("zlib", "lz4", "lz4hc", "zstd"):
        codec = base
    else:
        codec = "none"
    uncomp_size: Optional[int] = None
    shuffle_item: Optional[int] = None
    if len(parts) >= 2 and parts[1].isdigit():
        uncomp_size = int(parts[1])
    if len(parts) >= 3 and parts[2].isdigit():
        shuffle_item = int(parts[2])
    return codec, byte_shuffled, uncomp_size, shuffle_item


def _parse_location(raw: str) -> tuple[str, int, int, Optional[str]]:
    if not raw:
        return "attachment", 0, 0, None
    parts = [p.strip() for p in raw.split(":")]
    kind = parts[0].lower()
    if kind == "attachment":
        pos = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0
        size = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 0
        return "attachment", pos, size, None
    if kind == "inline":
        enc = parts[1].lower() if len(parts) >= 2 else "base64"
        return "inline", 0, 0, enc
    if kind == "embedded":
        return "embedded", 0, 0, None
    return "attachment", 0, 0, None


def _sample_byte_size(sample_format: str) -> int:
    mapping = {
        "UInt8": 1,
        "UInt16": 2,
        "UInt32": 4,
        "Float32": 4,
        "Float64": 8,
    }
    return mapping.get(sample_format, 2)


def decompress_lz4_block(src: bytes, uncompressed_size: int) -> bytes:
    """Pure-Python LZ4 / LZ4HC raw block decompressor (as used by XISF)."""
    out = bytearray(max(0, uncompressed_size))
    src_len = len(src)
    ip = 0
    op = 0
    mv_src = memoryview(src)

    while ip < src_len:
        token = src[ip]
        ip += 1

        lit_len = token >> 4
        if lit_len == 15:
            while ip < src_len:
                b = src[ip]
                ip += 1
                lit_len += b
                if b != 255:
                    break

        if lit_len > 0:
            end_ip = ip + lit_len
            if end_ip > src_len:
                raise ValueError("LZ4 literal extends past input buffer")
            if op + lit_len > len(out):
                out.extend(b"\x00" * (op + lit_len - len(out)))
            out[op : op + lit_len] = mv_src[ip:end_ip]
            ip = end_ip
            op += lit_len

        if ip >= src_len:
            break

        if ip + 2 > src_len:
            raise ValueError("LZ4 truncated match offset")
        offset = src[ip] | (src[ip + 1] << 8)
        ip += 2
        if offset <= 0 or offset > op:
            raise ValueError(f"LZ4 invalid back-reference offset {offset} at {op}")

        match_len = (token & 0x0F) + 4
        if (token & 0x0F) == 15:
            while ip < src_len:
                b = src[ip]
                ip += 1
                match_len += b
                if b != 255:
                    break

        if op + match_len > len(out):
            out.extend(b"\x00" * (op + match_len - len(out)))

        if offset >= match_len:
            out[op : op + match_len] = out[op - offset : op - offset + match_len]
            op += match_len
        elif offset == 1:
            val = out[op - 1]
            out[op : op + match_len] = bytes([val]) * match_len
            op += match_len
        else:
            ref = op - offset
            for _ in range(match_len):
                out[op] = out[ref]
                op += 1
                ref += 1

    return bytes(out[: uncompressed_size if uncompressed_size > 0 else op])


def unshuffle_bytes(data: bytes, item_size: int) -> bytes:
    """Undo XISF byte shuffling (+sh) where byte planes are stored contiguously."""
    if item_size <= 1:
        return data
    n = len(data)
    count = n // item_size
    if count <= 0:
        return data
    rem = n - count * item_size
    try:
        import numpy as np  # type: ignore

        arr = np.frombuffer(data[: count * item_size], dtype=np.uint8).reshape(item_size, count)
        unshuffled = np.ascontiguousarray(arr.T).tobytes()
        if rem > 0:
            return unshuffled + data[count * item_size :]
        return unshuffled
    except Exception:
        out = bytearray(n)
        for b in range(item_size):
            out[b : count * item_size : item_size] = data[b * count : (b + 1) * count]
        if rem > 0:
            out[count * item_size :] = data[count * item_size :]
        return bytes(out)


def decompress_xisf_payload(
    encoded: bytes,
    codec: str,
    byte_shuffled: bool,
    uncompressed_size: int,
    shuffle_item_size: int,
) -> bytes:
    if codec == "none":
        raw = encoded
    elif codec == "zlib":
        raw = zlib.decompress(encoded)
    elif codec in ("lz4", "lz4hc"):
        raw = decompress_lz4_block(encoded, uncompressed_size)
    elif codec == "zstd":
        raw = None
        try:
            from compression import zstd as std_zstd  # type: ignore

            raw = std_zstd.decompress(encoded)
        except Exception:
            pass
        if raw is None:
            try:
                import zstandard  # type: ignore

                dctx = zstandard.ZstdDecompressor()
                raw = dctx.decompress(encoded, max_output_size=max(uncompressed_size, 1))
            except Exception as exc:
                raise RuntimeError(
                    "This XISF file uses zstd compression. Install Python 'zstandard' or save with zlib/lz4 in PixInsight."
                ) from exc
    else:
        raise ValueError(f"Unsupported XISF compression codec: {codec}")

    if byte_shuffled and shuffle_item_size > 1:
        raw = unshuffle_bytes(raw, shuffle_item_size)
    return raw


def parse_xisf_header(file_path: str) -> Optional[dict[str, Any]]:
    """Parse an XISF 1.0 header and return structured images, FITS keywords, properties, history, and summary."""
    if not file_path or not os.path.isfile(file_path):
        return None
    try:
        file_size = os.path.getsize(file_path)
        with open(file_path, "rb") as fh:
            sig = fh.read(16)
            if len(sig) < 16 or sig[:8] != XISF_SIGNATURE:
                return None
            xml_len = struct.unpack("<I", sig[8:12])[0]
            if xml_len <= 0 or xml_len > 64 * 1024 * 1024:
                return None
            xml_bytes = fh.read(xml_len)
    except OSError:
        return None

    xml_text = xml_bytes.decode("utf-8", errors="replace").lstrip("\ufeff")
    xml_clean = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", xml_text)
    root: Optional[ET.Element] = None
    try:
        root = ET.fromstring(xml_clean)
    except ET.ParseError:
        root = None

    images: list[dict[str, Any]] = []
    fits_keywords: list[dict[str, str]] = []
    properties: list[dict[str, str]] = []
    header_elements: list[dict[str, str]] = []
    processing_history: list[str] = []

    def collect_property(elem: ET.Element) -> None:
        pid = (elem.attrib.get("id") or "").strip()
        if not pid:
            return
        ptype = (elem.attrib.get("type") or "").strip()
        pval = elem.attrib.get("value")
        if pval is None:
            pval = (elem.text or "").strip()
        properties.append({"id": pid, "type": ptype, "value": pval})
        if "processinghistory" in pid.lower() and pval:
            for line in re.split(r"\r?\n", pval):
                s = line.strip()
                if s:
                    processing_history.append(s)

    if root is not None:
        for elem in root.iter():
            tag = _strip_tag(elem.tag)
            if tag == "Image":
                geom_raw = elem.attrib.get("geometry", "")
                gparts = [int(x) for x in geom_raw.split(":") if x.strip().isdigit()]
                if len(gparts) >= 2 and gparts[0] > 0 and gparts[1] > 0:
                    w = gparts[0]
                    h = gparts[1]
                    ch = gparts[2] if len(gparts) >= 3 and gparts[2] > 0 else 1
                    sample_fmt = elem.attrib.get("sampleFormat", "UInt16")
                    color_space = elem.attrib.get("colorSpace") or ("RGB" if ch >= 3 else "Gray")
                    pixel_storage = elem.attrib.get("pixelStorage", "Planar")
                    byte_order = elem.attrib.get("byteOrder", "little")
                    bounds_raw = elem.attrib.get("bounds", "")
                    bounds_min = 0.0
                    bounds_max = 1.0
                    if bounds_raw and ":" in bounds_raw:
                        bp = bounds_raw.split(":", 1)
                        b0 = _parse_float(bp[0])
                        b1 = _parse_float(bp[1])
                        if b0 is not None and b1 is not None and b1 > b0:
                            bounds_min, bounds_max = b0, b1
                    codec, byte_shuffled, uncomp_size, shuffle_item = _parse_compression(
                        elem.attrib.get("compression", "")
                    )
                    loc_kind, loc_pos, loc_size, inline_enc = _parse_location(
                        elem.attrib.get("location", "")
                    )
                    inline_data: Optional[str] = None
                    if loc_kind == "inline":
                        inline_data = re.sub(r"\s+", "", elem.text or "")
                    elif loc_kind == "embedded":
                        for child in elem:
                            if _strip_tag(child.tag) == "Data":
                                inline_enc = (child.attrib.get("encoding") or "base64").lower()
                                inline_data = re.sub(r"\s+", "", child.text or "")
                                break
                    images.append(
                        {
                            "id": elem.attrib.get("id") or f"image_{len(images)}",
                            "width": w,
                            "height": h,
                            "channels": ch,
                            "sampleFormat": sample_fmt,
                            "colorSpace": color_space,
                            "pixelStorage": pixel_storage,
                            "byteOrder": byte_order,
                            "boundsMin": bounds_min,
                            "boundsMax": bounds_max,
                            "compression": codec,
                            "byteShuffled": byte_shuffled,
                            "uncompressedSize": uncomp_size,
                            "shuffleItemSize": shuffle_item,
                            "locationType": loc_kind,
                            "dataOffset": loc_pos,
                            "dataSize": loc_size,
                            "inlineEncoding": inline_enc,
                            "inlineData": inline_data,
                        }
                    )
                header_elements.append(
                    {
                        "tag": tag,
                        "name": (elem.attrib.get("id") or elem.attrib.get("geometry") or f"Image #{len(images)}").strip(),
                        "detail": " · ".join(
                            [p for p in [elem.attrib.get("geometry", ""), elem.attrib.get("sampleFormat", ""), elem.attrib.get("colorSpace", "")] if p]
                        ),
                    }
                )
            elif tag == "FITSKeyword":
                kname = (elem.attrib.get("name") or "").strip().upper()
                kval = (elem.attrib.get("value") or "").strip().strip("'").strip()
                kcomment = (elem.attrib.get("comment") or "").strip()
                if kname:
                    fits_keywords.append({"name": kname, "value": kval, "comment": kcomment})
                    if kname == "HISTORY":
                        line = (kval or kcomment).strip()
                        if line:
                            processing_history.append(line)
            elif tag == "Property":
                collect_property(elem)
            elif tag and tag != "XISF":
                el_name = (
                    elem.attrib.get("id")
                    or elem.attrib.get("name")
                    or elem.attrib.get("key")
                    or tag
                ).strip()
                attr_parts = [
                    f"{k}={v}"
                    for k, v in elem.attrib.items()
                    if k not in ("id", "name", "key") and v != ""
                ]
                txt = (elem.text or "").strip()
                if txt:
                    attr_parts.append(txt[:160] if len(txt) <= 160 else f"({len(txt)} chars)")
                header_elements.append(
                    {
                        "tag": tag,
                        "name": el_name,
                        "detail": " · ".join(attr_parts[:6]),
                    }
                )
    else:
        attr_rx = re.compile(r'([A-Za-z_:][A-Za-z0-9_.:-]*)\s*=\s*(?:"([^"]*)"|\'([^\']*)\')')
        for m in re.finditer(r'<FITSKeyword\b((?:[^>"\']|"[^"]*"|\'[^\']*\')*)/?>', xml_clean, re.IGNORECASE):
            attrs = {am.group(1): (am.group(2) if am.group(2) is not None else (am.group(3) or "")) for am in attr_rx.finditer(m.group(1))}
            kname = (attrs.get("name") or "").strip().upper()
            kval = (attrs.get("value") or "").strip().strip("'").strip()
            kcomment = (attrs.get("comment") or "").strip()
            if kname:
                fits_keywords.append({"name": kname, "value": kval, "comment": kcomment})
                if kname == "HISTORY":
                    line = (kval or kcomment).strip()
                    if line:
                        processing_history.append(line)
        for m in re.finditer(r'<Property\b((?:[^>"\']|"[^"]*"|\'[^\']*\')*)(?:/>|>([\s\S]*?)</Property>)', xml_clean, re.IGNORECASE):
            attrs = {am.group(1): (am.group(2) if am.group(2) is not None else (am.group(3) or "")) for am in attr_rx.finditer(m.group(1))}
            pid = (attrs.get("id") or "").strip()
            if pid:
                ptype = (attrs.get("type") or "").strip()
                pval = attrs.get("value")
                if pval is None:
                    pval = (m.group(2) or "").strip()
                properties.append({"id": pid, "type": ptype, "value": pval})
                if "processinghistory" in pid.lower() and pval:
                    for line in re.split(r"\r?\n", pval):
                        s = line.strip()
                        if s:
                            processing_history.append(s)
        if not fits_keywords and not properties:
            return None

    # Deduplicate processing history preserving order
    seen_h: set[str] = set()
    dedup_history: list[str] = []
    for hline in processing_history:
        if hline not in seen_h:
            seen_h.add(hline)
            dedup_history.append(hline)

    kw_map: dict[str, str] = {}
    for kw in fits_keywords:
        if kw["name"] not in kw_map and kw["value"]:
            kw_map[kw["name"]] = kw["value"]

    prop_map: dict[str, str] = {}
    for pr in properties:
        pid_low = pr["id"].lower()
        if pid_low not in prop_map and pr["value"]:
            prop_map[pid_low] = pr["value"]

    def get_kw(*names: str) -> Optional[str]:
        for n in names:
            v = kw_map.get(n.upper())
            if v:
                return v
        return None

    def get_prop(*ids: str) -> Optional[str]:
        for pid in ids:
            v = prop_map.get(pid.lower())
            if v:
                return v
        return None

    ra = (
        _normalize_ra_text(get_kw("OBJCTRA") or "")
        or _normalize_ra_text(get_kw("RA") or "")
        or _normalize_ra_text(get_kw("CRVAL1") or "")
        or _normalize_ra_text(get_prop("Observation:Center:RA", "PCL:AstrometricSolution:CenterRA") or "")
    )
    dec = (
        _normalize_dec_text(get_kw("OBJCTDEC") or "")
        or _normalize_dec_text(get_kw("DEC") or "")
        or _normalize_dec_text(get_kw("CRVAL2") or "")
        or _normalize_dec_text(get_prop("Observation:Center:Dec", "PCL:AstrometricSolution:CenterDec") or "")
    )

    exp_v = _parse_float(get_kw("EXPTIME", "EXPOSURE") or get_prop("Instrument:ExposureTime"))
    focal_v = _parse_float(
        get_kw("FOCALLEN", "FOCAL", "FOCAL-LEN", "FOCAL_LEN")
        or get_prop("Instrument:Telescope:FocalLength")
    )
    if focal_v is not None and focal_v > 0 and focal_v < 20.0 and get_prop("Instrument:Telescope:FocalLength"):
        focal_v = round(focal_v * 1000.0, 2)
    temp_v = _parse_float(
        get_kw("SET-TEMP", "SETTEMP", "SET_TEMP", "CCD-TEMP", "CCDTEMP")
        or get_prop("Instrument:Sensor:Temperature")
    )
    gain_v = _parse_float(get_kw("GAIN", "EGAIN"))
    offset_v = _parse_float(get_kw("OFFSET", "BLKLEVEL"))
    pix_v = _parse_float(get_kw("XPIXSZ", "PIXSIZE1", "PIXSIZE") or get_prop("Instrument:Sensor:XPixelSize"))

    rot_v = _parse_float(
        get_kw("ROTATION", "ROTANGLE", "ROTATANG", "POSANGLE", "ORIENTAT", "CROTA2", "ANGLE", "PA")
    )
    if rot_v is None:
        cd11 = _parse_float(get_kw("CD1_1"))
        cd12 = _parse_float(get_kw("CD1_2"))
        cd21 = _parse_float(get_kw("CD2_1"))
        cd22 = _parse_float(get_kw("CD2_2"))
        if cd11 is not None and cd12 is not None and (cd11 != 0.0 or cd12 != 0.0):
            deg = math.degrees(math.atan2(cd12, cd11))
            if deg < 0:
                deg += 360.0
            rot_v = round(deg, 2)
        elif cd21 is not None and cd22 is not None and (cd21 != 0.0 or cd22 != 0.0):
            deg = math.degrees(math.atan2(-cd21, cd22))
            if deg < 0:
                deg += 360.0
            rot_v = round(deg, 2)

    xbin = get_kw("XBINNING")
    ybin = get_kw("YBINNING")
    binning = f"{xbin}x{ybin or xbin}" if xbin else None

    summary: dict[str, Any] = {
        "objectName": get_kw("OBJECT") or get_prop("Observation:Object:Name"),
        "ra": ra,
        "dec": dec,
        "telescope": get_kw("TELESCOP") or get_prop("Instrument:Telescope:Name"),
        "mount": get_kw("MOUNT", "TELESCOP"),
        "camera": get_kw("INSTRUME", "CAMERA") or get_prop("Instrument:Camera:Name"),
        "guideCamera": get_kw("GUIDECAM", "GUIDE-CAM", "GUIDE_CAM", "GUIDER"),
        "filter": get_kw("FILTER") or get_prop("Instrument:Filter:Name"),
        "exposureSec": round(exp_v, 6) if exp_v is not None and exp_v > 0 else None,
        "gain": gain_v,
        "offset": offset_v,
        "ccdTemperatureC": round(temp_v, 2) if temp_v is not None and -100 <= temp_v <= 100 else None,
        "focalLengthMm": round(focal_v, 2) if focal_v is not None and 0 < focal_v <= 50000 else None,
        "pixelSizeUm": round(pix_v, 2) if pix_v is not None and pix_v > 0 else None,
        "binning": binning,
        "rotationAngleDeg": round(rot_v, 2) if rot_v is not None and -360 <= rot_v <= 360 else None,
        "dateObs": get_kw("DATE-OBS") or get_prop("Observation:Time:Start"),
        "software": get_kw("SWCREATE", "CREATOR", "PROGRAM") or get_prop("XISF:CreatorApplication"),
    }

    return {
        "signature": "XISF0100",
        "xmlLength": xml_len,
        "fileSizeBytes": file_size,
        "images": images,
        "fitsKeywords": fits_keywords,
        "properties": properties,
        "headerElements": header_elements,
        "processingHistory": dedup_history,
        "summary": summary,
    }


def extract_xisf_fits_metadata(file_path: str) -> dict[str, Any]:
    """Return a dict matching dso_library._extract_fits_header_metadata keys."""
    hdr = parse_xisf_header(file_path)
    if not hdr:
        return {}
    s = hdr.get("summary") or {}
    out: dict[str, Any] = {}
    if s.get("ra"):
        out["ra"] = s["ra"]
    if s.get("dec"):
        out["dec"] = s["dec"]
    if s.get("mount"):
        out["mount"] = s["mount"]
    if s.get("telescope"):
        out["telescope"] = s["telescope"]
    if s.get("camera"):
        out["camera"] = s["camera"]
    if s.get("guideCamera"):
        out["guide_camera"] = s["guideCamera"]
    if s.get("ccdTemperatureC") is not None:
        out["ccd_temperature_c"] = s["ccdTemperatureC"]
    if s.get("focalLengthMm") is not None:
        out["focal"] = s["focalLengthMm"]
    if s.get("rotationAngleDeg") is not None:
        out["rotation_angle_deg"] = s["rotationAngleDeg"]
    if s.get("exposureSec") is not None:
        out["exposure_sec"] = s["exposureSec"]
    if s.get("filter"):
        out["filter"] = s["filter"]
    return out


def _mtf_scalar(m: float, x: float) -> float:
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    if abs(m - 0.5) < 1e-9:
        return x
    denom = (2.0 * m - 1.0) * x - m
    if abs(denom) < 1e-12:
        return 0.5
    return ((m - 1.0) * x) / denom


def _compute_stf_from_samples(samples: list[float]) -> tuple[float, float, float]:
    if not samples:
        return 0.0, 0.5, 1.0
    s = sorted(samples)
    n = len(s)
    med = s[n // 2]
    devs = sorted(abs(v - med) for v in s)
    mad = max(1e-7, devs[n // 2] * 1.4826)
    shadows = max(0.0, min(0.99, med + STF_SHADOWS_CLIP * mad))
    highlights = 1.0
    denom = max(1e-7, highlights - shadows)
    norm_med = max(1e-6, min(1.0 - 1e-6, (med - shadows) / denom))
    midtones = max(1e-5, min(1.0 - 1e-5, _mtf_scalar(STF_TARGET_BG, norm_med)))
    return shadows, midtones, highlights


def _load_image_raw_bytes(file_path: str, img: dict[str, Any]) -> bytes:
    loc_type = img.get("locationType", "attachment")
    if loc_type == "attachment":
        off = int(img.get("dataOffset") or 0)
        size = int(img.get("dataSize") or 0)
        if off <= 0 or size <= 0:
            raise ValueError("Invalid XISF attachment offset/size")
        with open(file_path, "rb") as fh:
            fh.seek(off)
            encoded = fh.read(size)
    else:
        b64 = img.get("inlineData") or ""
        if not b64:
            raise ValueError("Missing inline/embedded XISF image payload")
        encoded = base64.b64decode(b64)

    w = int(img["width"])
    h = int(img["height"])
    ch = int(img["channels"])
    sample_fmt = str(img.get("sampleFormat") or "UInt16")
    bps = _sample_byte_size(sample_fmt)
    expected = w * h * ch * bps
    uncomp_size = int(img.get("uncompressedSize") or expected)
    shuffle_item = int(img.get("shuffleItemSize") or bps)

    return decompress_xisf_payload(
        encoded,
        str(img.get("compression") or "none"),
        bool(img.get("byteShuffled")),
        uncomp_size,
        shuffle_item,
    )


def decode_xisf_to_rgb_rows(
    file_path: str,
    max_dim: int = 4096,
    stretch_mode: str = "linked",
    image_index: int = 0,
) -> Optional[tuple[int, int, list[bytes]]]:
    """Decode an XISF image block into (out_w, out_h, [rgb_row_bytes...]) with PixInsight STF stretch."""
    hdr = parse_xisf_header(file_path)
    if not hdr or not hdr.get("images"):
        return None
    imgs = hdr["images"]
    img = imgs[image_index] if 0 <= image_index < len(imgs) else imgs[0]
    w = int(img["width"])
    h = int(img["height"])
    ch = int(img["channels"])
    sample_fmt = str(img.get("sampleFormat") or "UInt16")
    pixel_storage = str(img.get("pixelStorage") or "Planar")
    byte_order = str(img.get("byteOrder") or "little")
    bmin = float(img.get("boundsMin") or 0.0)
    bmax = float(img.get("boundsMax") or 1.0)
    bspan = bmax - bmin if bmax > bmin else 1.0

    try:
        raw = _load_image_raw_bytes(file_path, img)
    except Exception:
        return None

    scale = min(1.0, float(max_dim) / float(max(w, h))) if max_dim > 0 and max(w, h) > max_dim else 1.0
    out_w = max(1, int(round(w * scale)))
    out_h = max(1, int(round(h * scale)))
    out_ch = 3 if ch >= 3 else 1

    # Fast NumPy path
    try:
        import numpy as np  # type: ignore

        endian = "<" if byte_order != "big" else ">"
        dtype_map = {
            "UInt8": "u1",
            "UInt16": endian + "u2",
            "UInt32": endian + "u4",
            "Float32": endian + "f4",
            "Float64": endian + "f8",
        }
        dt = np.dtype(dtype_map.get(sample_fmt, endian + "u2"))
        needed = w * h * ch * dt.itemsize
        if len(raw) < needed:
            return None
        arr = np.frombuffer(raw[:needed], dtype=dt)
        if pixel_storage == "Normal":
            arr = arr.reshape((h, w, ch))
        else:
            arr = arr.reshape((ch, h, w)).transpose(1, 2, 0)

        if out_w == w and out_h == h:
            sub = arr[:, :, :out_ch].astype(np.float32)
        else:
            y_edges = np.linspace(0, h, out_h + 1, dtype=np.int64)
            x_edges = np.linspace(0, w, out_w + 1, dtype=np.int64)
            y_counts = np.maximum(1, np.diff(y_edges))[:, None, None].astype(np.float32)
            x_counts = np.maximum(1, np.diff(x_edges))[None, :, None].astype(np.float32)
            arr_f = arr[:, :, :out_ch].astype(np.float32)
            y_avg = np.add.reduceat(arr_f, y_edges[:-1], axis=0) / y_counts
            sub = np.add.reduceat(y_avg, x_edges[:-1], axis=1) / x_counts

        if sample_fmt == "UInt8":
            sub *= 1.0 / 255.0
        elif sample_fmt == "UInt16":
            sub *= 1.0 / 65535.0
        elif sample_fmt == "UInt32":
            sub *= 1.0 / 4294967295.0
        else:
            sub = np.nan_to_num(sub, nan=0.0, posinf=1.0, neginf=0.0)
            if bmin != 0.0 or bspan != 1.0:
                sub = (sub - bmin) / bspan
        sub = np.clip(sub, 0.0, 1.0)

        if out_ch == 1:
            sub = np.repeat(sub, 3, axis=2)

        mode = (stretch_mode or "linked").lower()
        if mode != "linear":
            flat_n = out_w * out_h
            step = max(1, flat_n // 25000)
            if mode == "unlinked" and ch >= 3:
                params = []
                for c in range(3):
                    samp = sub[:, :, c].ravel()[::step]
                    med = float(np.median(samp))
                    mad = max(1e-7, float(np.median(np.abs(samp - med))) * 1.4826)
                    sh = max(0.0, min(0.99, med + STF_SHADOWS_CLIP * mad))
                    nm = max(1e-6, min(1.0 - 1e-6, (med - sh) / max(1e-7, 1.0 - sh)))
                    mid = max(1e-5, min(1.0 - 1e-5, _mtf_scalar(STF_TARGET_BG, nm)))
                    params.append((sh, mid, 1.0))
            else:
                if ch >= 3:
                    lum = (0.2126 * sub[:, :, 0] + 0.7152 * sub[:, :, 1] + 0.0722 * sub[:, :, 2]).ravel()[::step]
                else:
                    lum = sub[:, :, 0].ravel()[::step]
                med = float(np.median(lum))
                mad = max(1e-7, float(np.median(np.abs(lum - med))) * 1.4826)
                sh = max(0.0, min(0.99, med + STF_SHADOWS_CLIP * mad))
                nm = max(1e-6, min(1.0 - 1e-6, (med - sh) / max(1e-7, 1.0 - sh)))
                mid = max(1e-5, min(1.0 - 1e-5, _mtf_scalar(STF_TARGET_BG, nm)))
                params = [(sh, mid, 1.0)] * 3

            for c in range(3):
                sh, mid, hi = params[c]
                x = np.clip((sub[:, :, c] - sh) / max(1e-7, hi - sh), 0.0, 1.0)
                if abs(mid - 0.5) >= 1e-6:
                    denom = (2.0 * mid - 1.0) * x - mid
                    x = np.where(np.abs(denom) < 1e-12, 0.5, ((mid - 1.0) * x) / denom)
                sub[:, :, c] = np.clip(x, 0.0, 1.0)

        rgb8 = np.clip(np.rint(sub * 255.0), 0, 255).astype(np.uint8)
        row_bytes = rgb8.tobytes()
        stride = out_w * 3
        rows_out = [row_bytes[y * stride : (y + 1) * stride] for y in range(out_h)]
        return out_w, out_h, rows_out
    except Exception:
        pass

    # Pure-Python fallback (zero external dependencies)
    py_scale = min(1.0, 1800.0 / float(max(w, h))) if max(w, h) > 1800 else 1.0
    py_out_w = min(out_w, max(1, int(round(w * py_scale))))
    py_out_h = min(out_h, max(1, int(round(h * py_scale))))
    bps = _sample_byte_size(sample_fmt)
    endian = "<" if byte_order != "big" else ">"
    fmt_char = {"UInt8": "B", "UInt16": "H", "UInt32": "I", "Float32": "f", "Float64": "d"}.get(sample_fmt, "H")
    unpack_one = struct.Struct(endian + fmt_char).unpack_from
    plane_pixels = w * h

    def read_norm(c_idx: int, sx: int, sy: int) -> float:
        if pixel_storage == "Normal":
            off = ((sy * w + sx) * ch + c_idx) * bps
        else:
            off = (c_idx * plane_pixels + sy * w + sx) * bps
        if off + bps > len(raw):
            return 0.0
        val = unpack_one(raw, off)[0]
        if sample_fmt == "UInt8":
            return val / 255.0
        if sample_fmt == "UInt16":
            return val / 65535.0
        if sample_fmt == "UInt32":
            return val / 4294967295.0
        if not math.isfinite(val):
            return 0.0
        v = (val - bmin) / bspan
        return 0.0 if v < 0.0 else (1.0 if v > 1.0 else v)

    planes: list[list[float]] = [[] for _ in range(out_ch)]
    for oy in range(py_out_h):
        sy = min(h - 1, (oy * h) // py_out_h)
        for ox in range(py_out_w):
            sx = min(w - 1, (ox * w) // py_out_w)
            for c_idx in range(out_ch):
                planes[c_idx].append(read_norm(c_idx, sx, sy))

    mode = (stretch_mode or "linked").lower()
    total = py_out_w * py_out_h
    step = max(1, total // 18000)
    if mode == "linear":
        stf_params = [(0.0, 0.5, 1.0)] * 3
    elif mode == "unlinked" and out_ch == 3:
        stf_params = [_compute_stf_from_samples(planes[c][::step]) for c in range(3)]
    else:
        if out_ch == 3:
            lum = [
                0.2126 * planes[0][i] + 0.7152 * planes[1][i] + 0.0722 * planes[2][i]
                for i in range(0, total, step)
            ]
        else:
            lum = planes[0][::step]
        stf_params = [_compute_stf_from_samples(lum)] * 3

    rows_out: list[bytes] = []
    for oy in range(py_out_h):
        row = bytearray(py_out_w * 3)
        base = oy * py_out_w
        for ox in range(py_out_w):
            idx = base + ox
            for c in range(3):
                src_v = planes[c][idx] if out_ch == 3 else planes[0][idx]
                sh, mid, hi = stf_params[c]
                norm = (src_v - sh) / max(1e-7, hi - sh)
                stretched = _mtf_scalar(mid, 0.0 if norm < 0.0 else (1.0 if norm > 1.0 else norm))
                row[ox * 3 + c] = max(0, min(255, int(round(stretched * 255.0))))
        rows_out.append(bytes(row))
    return py_out_w, py_out_h, rows_out


def encode_rgb_rows_to_png_bytes(width: int, height: int, rows_out: list[bytes]) -> bytes:
    """Zero-dependency pure-Python PNG encoder using built-in zlib."""
    def png_chunk(chunk_type: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)

    raw_scanlines = b"".join(b"\x00" + row for row in rows_out)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(raw_scanlines, level=6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + png_chunk(b"IHDR", ihdr)
        + png_chunk(b"IDAT", idat)
        + png_chunk(b"IEND", b"")
    )


def decode_xisf_to_png_bytes(
    file_path: str,
    max_dim: int = 4096,
    stretch_mode: str = "linked",
    image_index: int = 0,
) -> Optional[bytes]:
    decoded = decode_xisf_to_rgb_rows(
        file_path, max_dim=max_dim, stretch_mode=stretch_mode, image_index=image_index
    )
    if not decoded:
        return None
    w, h, rows = decoded
    return encode_rgb_rows_to_png_bytes(w, h, rows)


def inspect_xisf_file(file_path: str) -> Optional[dict[str, Any]]:
    hdr = parse_xisf_header(file_path)
    if not hdr:
        return None
    # Strip large inline base64 blobs from JSON response
    clean_images = []
    for im in hdr.get("images", []):
        im_copy = {k: v for k, v in im.items() if k != "inlineData"}
        clean_images.append(im_copy)
    hdr_clean = dict(hdr)
    hdr_clean["images"] = clean_images
    return {
        "filename": os.path.basename(file_path),
        "filePath": file_path,
        "header": hdr_clean,
    }
