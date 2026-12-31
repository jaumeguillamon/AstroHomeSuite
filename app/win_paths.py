r"""
win_paths.py — Windows MAX_PATH (>260 chars) & UNC Network Drive Normalization
Supports local drives (C:\... -> \\?\C:\...) and SMB/NAS shares (\\NAS\Share -> \\?\UNC\NAS\Share).
Zero external dependencies — uses Python standard library only.
"""

from __future__ import annotations

import os
from pathlib import Path, PureWindowsPath
from typing import Tuple


MAX_WIN_PATH = 260


def is_google_drive_uri(raw_path: str) -> bool:
    lowered = raw_path.strip().lower()
    return (
        lowered.startswith("gdrive://")
        or lowered.startswith("google-drive://")
        or lowered.startswith("https://drive.google.com/")
    )


def normalize_win_path(raw_path: str) -> str:
    """
    Convert any Windows local or UNC network path into an extended-length path
    so shutil, os.stat, and os.makedirs never fail on paths exceeding 260 characters.
    Preserves cloud Google Drive URIs (gdrive://...) and non-Windows POSIX paths.
    """
    cleaned = raw_path.strip().strip('"').strip("'")
    if not cleaned:
        raise ValueError("Path cannot be empty.")

    if is_google_drive_uri(cleaned):
        return cleaned

    if os.name != "nt":
        return os.path.normpath(cleaned)

    # Support bare drive letters like "E:" -> "E:\\"
    if len(cleaned) == 2 and cleaned[0].isalpha() and cleaned[1] == ":":
        cleaned = f"{cleaned}\\"

    # Normalize forward slashes to backslashes (preserve //server/share -> \\\\server\\share)
    win_path = os.path.normpath(cleaned.replace("/", "\\"))

    # Already extended-length
    if win_path.startswith("\\\\?\\"):
        return win_path

    # Network UNC path: \\Server\Share\... -> \\?\UNC\Server\Share\...
    if win_path.startswith("\\\\"):
        unc_body = win_path.lstrip("\\")
        return f"\\\\?\\UNC\\{unc_body}"

    # Drive-letter or relative path -> resolve absolute then prepend \\?\
    abs_path = os.path.abspath(win_path)
    if abs_path.startswith("\\\\"):
        unc_body = abs_path.lstrip("\\")
        return f"\\\\?\\UNC\\{unc_body}"
    return f"\\\\?\\{abs_path}"


def to_display_path(extended_path: str) -> str:
    r"""Strip \\?\ or \\?\UNC\ prefixes for human-readable logs and CSV manifests."""
    if extended_path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + extended_path[8:]
    if extended_path.startswith("\\\\?\\"):
        return extended_path[4:]
    return extended_path


def to_windows_rel_path(rel_path: str) -> str:
    """Format relative subfolder or file paths using Windows backslash separators by default."""
    return str(rel_path or "").replace("/", "\\").strip("\\")


def validate_windows_path(raw_path: str) -> Tuple[bool, str, list[str]]:
    """Validate local directory, drive, server UNC, NAS share, POSIX server path, or Google Drive URI."""
    warnings: list[str] = []
    cleaned = raw_path.strip()
    if not cleaned:
        return False, "", ["Path is empty."]

    if is_google_drive_uri(cleaned):
        return True, cleaned, warnings

    is_posix_abs = cleaned.startswith("/") and not cleaned.startswith("//")
    p = PureWindowsPath(cleaned)
    is_unc = cleaned.startswith("\\\\") or cleaned.startswith("//")
    has_drive = bool(p.drive)

    if not is_unc and not has_drive and not is_posix_abs:
        warnings.append("Relative path detected; absolute drive, local folder, \\\\Server\\Share UNC, /server/path, or gdrive:// URI recommended.")

    if len(cleaned) >= MAX_WIN_PATH:
        warnings.append(f"Path length ({len(cleaned)} chars) exceeds Windows MAX_PATH (260); \\\\?\\ prefix required.")

    invalid_chars = set('<>"|?*')
    tail = cleaned[2:] if has_drive else cleaned
    bad = [ch for ch in invalid_chars if ch in tail]
    if bad:
        return False, cleaned, [f"Invalid Windows filename characters detected: {' '.join(bad)}"]

    try:
        normalized = normalize_win_path(cleaned)
    except Exception as exc:
        return False, cleaned, [str(exc)]

    return True, normalized, warnings


def ensure_long_dir(path_str: str) -> str:
    """Create directory safely with extended-length Windows path support."""
    norm = normalize_win_path(path_str)
    os.makedirs(norm, exist_ok=True)
    return norm
