"""
sync_engine.py — Uncompressed High-Speed Incremental Backup & Restore Engine
Uses shutil.copy2 for full metadata preservation (timestamps, permissions) without compression.
Includes safe _archive quarantine for overwritten/removed files in matching directories, preserves destination directories absent from source, and writes CSV/JSON failure logs.
"""

from __future__ import annotations

import csv
import fnmatch
import json
import os
import shutil
import threading
import time
from dataclasses import dataclass, asdict, field
from datetime import datetime
from typing import Any, Callable, Optional

from win_paths import ensure_long_dir, normalize_win_path, to_display_path


class SyncCancelledError(Exception):
    """Raised when an active backup or restore operation is cancelled by the user."""


@dataclass
class SyncErrorRecord:
    timestamp: str
    operation: str
    source_path: str
    dest_path: str
    error_type: str
    winerror: Optional[int]
    message: str


@dataclass
class SyncStats:
    mode: str
    dry_run: bool
    files_scanned: int = 0
    files_copied: int = 0
    files_skipped: int = 0
    files_archived: int = 0
    files_failed: int = 0
    bytes_transferred: int = 0
    bytes_total: int = 0
    duration_seconds: float = 0.0
    cancelled: bool = False
    archive_folder: str = ""
    error_log_csv: str = ""
    error_log_json: str = ""
    affected_files: list[dict[str, Any]] = field(default_factory=list)


class IncrementalSyncEngine:
    """
    Performs incremental folder synchronization using uncompressed file copy with full metadata
    preservation (shutil.copystat), mtime + size comparison, _archive quarantine, resilient
    failure logging, cooperative cancellation, and byte-level ETA telemetry.
    """

    ARCHIVE_ROOT_NAME = "_archive"

    def __init__(
        self,
        mtime_tolerance_sec: float = 2.0,
        exclude_patterns: Optional[list[str]] = None,
        progress_callback: Optional[Callable[[str, int, int], None]] = None,
        blacklist: Optional[list[str]] = None,
        cancel_event: Optional[threading.Event] = None,
        progress_detail_callback: Optional[Callable[[dict[str, Any]], None]] = None,
    ) -> None:
        self.mtime_tolerance_sec = mtime_tolerance_sec
        self.exclude_patterns = exclude_patterns or ["*.tmp", "Thumbs.db", "desktop.ini", ".DS_Store"]
        self.progress_callback = progress_callback
        self.progress_detail_callback = progress_detail_callback
        self.cancel_event = cancel_event
        self.blacklist_norm: set[str] = {
            self._norm_bl_path(p) for p in (blacklist or []) if str(p or "").strip()
        }
        self.auto_blacklisted: list[str] = []
        self.errors: list[SyncErrorRecord] = []

    def _is_cancelled(self) -> bool:
        return self.cancel_event is not None and self.cancel_event.is_set()

    def _check_cancelled(self) -> None:
        if self._is_cancelled():
            raise SyncCancelledError("Backup operation cancelled by user.")

    def _emit_detail_progress(
        self,
        phase: str,
        current_file: str,
        files_done: int,
        files_total: int,
        bytes_done: int,
        bytes_total: int,
        start_time: float,
        pct_override: Optional[float] = None,
    ) -> None:
        if not self.progress_detail_callback:
            return
        elapsed = max(0.001, time.perf_counter() - start_time)
        if pct_override is not None:
            pct = max(0.0, min(100.0, float(pct_override)))
        elif bytes_total > 0:
            pct = max(0.0, min(100.0, (bytes_done / bytes_total) * 100.0))
        elif files_total > 0:
            pct = max(0.0, min(100.0, (files_done / files_total) * 100.0))
        else:
            pct = 0.0

        rate_bps = (bytes_done / elapsed) if bytes_done > 0 else 0.0
        throughput_mbps = round(rate_bps / (1024 * 1024), 2) if rate_bps > 0 else 0.0

        remaining_sec: Optional[float] = None
        if pct >= 100.0 or (bytes_total > 0 and bytes_done >= bytes_total):
            remaining_sec = 0.0
        elif bytes_total > 0 and bytes_done > 0 and rate_bps > 0:
            remaining_sec = round(max(0.01, (bytes_total - bytes_done) / rate_bps), 2)
        elif pct > 2.0 and elapsed > 0.05:
            remaining_sec = round(max(0.01, (elapsed * (100.0 - pct)) / pct), 2)

        try:
            self.progress_detail_callback(
                {
                    "phase": phase,
                    "currentFile": current_file,
                    "filesDone": files_done,
                    "filesTotal": files_total,
                    "bytesDone": bytes_done,
                    "bytesTotal": bytes_total,
                    "pct": round(pct, 2),
                    "elapsedSec": round(elapsed, 3),
                    "remainingSec": remaining_sec,
                    "throughputMbps": throughput_mbps,
                }
            )
        except Exception:
            pass

    def _copy2_cancellable(
        self,
        src_file: str,
        dst_file: str,
        on_chunk: Optional[Callable[[int], None]] = None,
        chunk_size: int = 1048576,
    ) -> None:
        """
        Copy file contents cleanly without compression in 1 MiB chunks so cancellation
        aborts within milliseconds and removes any incomplete partial target file,
        then apply shutil.copystat metadata preservation.
        """
        self._check_cancelled()
        ensure_long_dir(os.path.dirname(dst_file))
        copied_incomplete = True
        try:
            with open(src_file, "rb") as fsrc, open(dst_file, "wb") as fdst:
                while True:
                    self._check_cancelled()
                    buf = fsrc.read(chunk_size)
                    if not buf:
                        break
                    fdst.write(buf)
                    if on_chunk:
                        on_chunk(len(buf))
            copied_incomplete = False
        except SyncCancelledError:
            if copied_incomplete and os.path.exists(dst_file):
                try:
                    os.remove(dst_file)
                except OSError:
                    pass
            raise
        except Exception:
            if copied_incomplete and os.path.exists(dst_file):
                try:
                    os.remove(dst_file)
                except OSError:
                    pass
            raise
        shutil.copystat(src_file, dst_file, follow_symlinks=True)

    @staticmethod
    def _norm_bl_path(path_val: str) -> str:
        s = to_display_path(str(path_val or "")).strip().replace("\\", "/")
        return s.lower()

    def _is_blacklisted(self, *paths: str) -> bool:
        if not self.blacklist_norm:
            return False
        for p in paths:
            if not p:
                continue
            if self._norm_bl_path(p) in self.blacklist_norm:
                return True
        return False

    def _is_excluded(self, rel_path: str) -> bool:
        name = os.path.basename(rel_path)
        for pattern in self.exclude_patterns:
            if fnmatch.fnmatch(name, pattern) or fnmatch.fnmatch(rel_path, pattern):
                return True
        return False

    def _log_error(self, operation: str, src: str, dst: str, exc: Exception) -> None:
        winerror = getattr(exc, "winerror", None)
        self.errors.append(
            SyncErrorRecord(
                timestamp=datetime.now().isoformat(timespec="seconds"),
                operation=operation,
                source_path=to_display_path(src),
                dest_path=to_display_path(dst),
                error_type=type(exc).__name__,
                winerror=winerror,
                message=str(exc),
            )
        )

    def _needs_copy(self, src_stat: os.stat_result, dst_path: str) -> tuple[bool, bool]:
        """Return (should_copy, dest_exists)."""
        if not os.path.exists(dst_path):
            return True, False
        try:
            dst_stat = os.stat(dst_path)
        except OSError:
            return True, True
        size_diff = src_stat.st_size != dst_stat.st_size
        mtime_diff = abs(src_stat.st_mtime - dst_stat.st_mtime) > self.mtime_tolerance_sec
        return (size_diff or mtime_diff), True

    def _dir_exists_in_source(
        self,
        norm_src: str,
        rel_dir: str,
        source_rel_dirs_norm: set[str],
    ) -> bool:
        if not rel_dir or rel_dir == ".":
            return True
        if os.path.normcase(rel_dir) in source_rel_dirs_norm:
            return True
        return os.path.isdir(normalize_win_path(os.path.join(norm_src, rel_dir)))

    def _move_to_archive(self, dst_file: str, rel_path: str, archive_session_dir: str, dry_run: bool) -> bool:
        archive_target = normalize_win_path(os.path.join(archive_session_dir, rel_path))
        if dry_run:
            return True
        try:
            ensure_long_dir(os.path.dirname(archive_target))
            shutil.move(dst_file, archive_target)
            return True
        except Exception as exc:
            self._log_error("archive_move", dst_file, archive_target, exc)
            return False

    def _write_error_logs(self, log_dir: str, stamp: str) -> tuple[str, str]:
        if not self.errors:
            return "", ""
        ensure_long_dir(log_dir)
        csv_path = normalize_win_path(os.path.join(log_dir, f"sync_errors_{stamp}.csv"))
        json_path = normalize_win_path(os.path.join(log_dir, f"sync_errors_{stamp}.json"))

        with open(csv_path, "w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(
                fh,
                fieldnames=["timestamp", "operation", "source_path", "dest_path", "error_type", "winerror", "message"],
            )
            writer.writeheader()
            for err in self.errors:
                writer.writerow(asdict(err))

        with open(json_path, "w", encoding="utf-8") as fh:
            json.dump([asdict(err) for err in self.errors], fh, indent=2)

        return to_display_path(csv_path), to_display_path(json_path)

    def sync_incremental(
        self,
        source_dir: str,
        dest_dir: str,
        dry_run: bool = False,
        log_dir: Optional[str] = None,
    ) -> SyncStats:
        """
        Synchronize source_dir -> dest_dir using uncompressed file copy (shutil.copystat).
        Modified or source-deleted files inside matching directories are safely archived under
        <dest_dir>/_archive/<timestamp>/. Any destination directory that does not exist in
        source_dir is preserved untouched (never deleted or moved).
        """
        self.errors.clear()
        self.auto_blacklisted.clear()
        start_time = time.perf_counter()
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")

        norm_src = normalize_win_path(source_dir)
        norm_dst = normalize_win_path(dest_dir)
        archive_session_dir = normalize_win_path(os.path.join(norm_dst, self.ARCHIVE_ROOT_NAME, stamp))
        stats = SyncStats(
            mode="incremental_archive",
            dry_run=dry_run,
            archive_folder=to_display_path(archive_session_dir),
        )

        src_dir_exists = os.path.isdir(norm_src)
        dst_dir_exists = os.path.isdir(norm_dst)
        if not src_dir_exists or not dst_dir_exists:
            missing_msgs: list[str] = []
            if not src_dir_exists:
                missing_msgs.append(f"Source directory does not exist: {to_display_path(norm_src)}")
            if not dst_dir_exists:
                missing_msgs.append(f"Destination directory does not exist: {to_display_path(norm_dst)}")
            raise FileNotFoundError("Backup cancelled. " + " | ".join(missing_msgs))

        source_rel_files_norm: set[str] = set()
        source_rel_dirs_norm: set[str] = {""}
        pending_files: list[tuple[str, str, os.stat_result]] = []

        try:
            self._emit_detail_progress(
                "Scanning source tree & collecting os.stat() signatures",
                "",
                0,
                0,
                0,
                0,
                start_time,
                pct_override=3.0,
            )

            for root, dirs, files in os.walk(norm_src):
                self._check_cancelled()
                rel_root = os.path.relpath(root, norm_src)
                if rel_root == ".":
                    rel_root = ""
                source_rel_dirs_norm.add(os.path.normcase(rel_root))
                # Never recurse into internal _archive or _logs directories
                dirs[:] = [d for d in dirs if d not in (self.ARCHIVE_ROOT_NAME, "_logs")]
                for d in dirs:
                    sub_rel = os.path.join(rel_root, d) if rel_root else d
                    source_rel_dirs_norm.add(os.path.normcase(sub_rel))

                for fname in files:
                    self._check_cancelled()
                    rel_path = os.path.join(rel_root, fname) if rel_root else fname
                    if self._is_excluded(rel_path):
                        continue
                    src_file = normalize_win_path(os.path.join(root, fname))
                    dst_candidate = normalize_win_path(os.path.join(norm_dst, rel_path))
                    if self._is_blacklisted(src_file, rel_path, dst_candidate):
                        stats.files_skipped += 1
                        continue
                    stats.files_scanned += 1
                    source_rel_files_norm.add(os.path.normcase(rel_path))
                    try:
                        src_stat = os.stat(src_file)
                        pending_files.append((rel_path, src_file, src_stat))
                    except Exception as exc:
                        stats.files_failed += 1
                        self._log_error("stat", src_file, "", exc)

            # Build exact copy plan so remaining-time calculation uses true byte totals
            copy_plan: list[tuple[str, str, os.stat_result, str, bool, bool]] = []
            bytes_total = 0
            for rel_path, src_file, src_stat in pending_files:
                self._check_cancelled()
                dst_file = normalize_win_path(os.path.join(norm_dst, rel_path))
                should_copy, dst_exists = self._needs_copy(src_stat, dst_file)
                copy_plan.append((rel_path, src_file, src_stat, dst_file, should_copy, dst_exists))
                if should_copy:
                    bytes_total += int(src_stat.st_size)

            stats.bytes_total = bytes_total
            total_items = len(copy_plan)
            bytes_done_ref = [0]
            last_emit_ts = [0.0]

            self._emit_detail_progress(
                "Copying modified files without compression via shutil.copy2",
                "",
                0,
                total_items,
                0,
                bytes_total,
                start_time,
                pct_override=5.0 if total_items > 0 else 85.0,
            )

            for idx, (rel_path, src_file, src_stat, dst_file, should_copy, dst_exists) in enumerate(copy_plan, start=1):
                self._check_cancelled()
                if not should_copy:
                    stats.files_skipped += 1
                else:
                    archived_path_display = ""
                    if dst_exists:
                        if self._move_to_archive(dst_file, rel_path, archive_session_dir, dry_run):
                            stats.files_archived += 1
                            if not dry_run:
                                archived_path_display = to_display_path(
                                    normalize_win_path(os.path.join(archive_session_dir, rel_path))
                                )
                        else:
                            stats.files_failed += 1
                            continue

                    if not dry_run:
                        try:
                            def _on_chunk(chunk_bytes: int, _rel: str = rel_path, _idx: int = idx) -> None:
                                bytes_done_ref[0] += chunk_bytes
                                now_m = time.perf_counter()
                                if now_m - last_emit_ts[0] >= 0.08:
                                    last_emit_ts[0] = now_m
                                    self._emit_detail_progress(
                                        f"Copying {_rel}",
                                        _rel,
                                        max(0, _idx - 1),
                                        total_items,
                                        bytes_done_ref[0],
                                        bytes_total,
                                        start_time,
                                    )

                            self._copy2_cancellable(src_file, dst_file, on_chunk=_on_chunk)
                            stats.files_copied += 1
                            stats.bytes_transferred += src_stat.st_size
                            entry_rec: dict[str, Any] = {
                                "path": to_display_path(src_file),
                                "destPath": to_display_path(dst_file),
                                "relPath": rel_path.replace("\\", "/"),
                                "status": "modified" if dst_exists else "new",
                                "sizeBytes": int(src_stat.st_size),
                            }
                            if archived_path_display:
                                entry_rec["archivePath"] = archived_path_display
                            stats.affected_files.append(entry_rec)
                        except SyncCancelledError:
                            raise
                        except Exception as exc:
                            stats.files_failed += 1
                            self._log_error("copy2", src_file, dst_file, exc)
                    else:
                        stats.files_copied += 1
                        stats.bytes_transferred += src_stat.st_size
                        bytes_done_ref[0] += int(src_stat.st_size)
                        stats.affected_files.append(
                            {
                                "path": to_display_path(src_file),
                                "destPath": to_display_path(dst_file),
                                "relPath": rel_path.replace("\\", "/"),
                                "status": "modified" if dst_exists else "new",
                                "sizeBytes": int(src_stat.st_size),
                            }
                        )

                self._emit_detail_progress(
                    f"Processed {rel_path}" if should_copy else f"Verified {rel_path}",
                    rel_path,
                    idx,
                    total_items,
                    bytes_done_ref[0],
                    bytes_total,
                    start_time,
                )
                if self.progress_callback:
                    self.progress_callback(rel_path, idx, total_items)

            # Phase 2: Archive destination files removed from source, ONLY inside directories
            # that exist in source. Never delete or move files in destination directories absent from source.
            if os.path.exists(norm_dst):
                self._emit_detail_progress(
                    "Archiving overwritten/removed files in matching dirs",
                    "",
                    total_items,
                    total_items,
                    bytes_done_ref[0],
                    bytes_total,
                    start_time,
                    pct_override=95.0 if total_items > 0 else 92.0,
                )
                for root, dirs, files in os.walk(norm_dst):
                    self._check_cancelled()
                    rel_root = os.path.relpath(root, norm_dst)
                    if rel_root == ".":
                        rel_root = ""

                    dirs[:] = [
                        d
                        for d in dirs
                        if d not in (self.ARCHIVE_ROOT_NAME, "_logs")
                        and self._dir_exists_in_source(
                            norm_src,
                            os.path.join(rel_root, d) if rel_root else d,
                            source_rel_dirs_norm,
                        )
                    ]

                    if rel_root in (self.ARCHIVE_ROOT_NAME, "_logs") or rel_root.startswith(
                        (self.ARCHIVE_ROOT_NAME + os.sep, "_logs" + os.sep)
                    ):
                        dirs[:] = []
                        continue

                    if rel_root and not self._dir_exists_in_source(norm_src, rel_root, source_rel_dirs_norm):
                        dirs[:] = []
                        continue

                    for fname in files:
                        self._check_cancelled()
                        rel_path = os.path.join(rel_root, fname) if rel_root else fname
                        if os.path.normcase(rel_path) not in source_rel_files_norm and not self._is_excluded(rel_path):
                            dst_file = normalize_win_path(os.path.join(root, fname))
                            if self._is_blacklisted(dst_file, rel_path):
                                stats.files_skipped += 1
                                continue
                            if self._move_to_archive(dst_file, rel_path, archive_session_dir, dry_run):
                                stats.files_archived += 1
                            else:
                                stats.files_failed += 1

            self._emit_detail_progress(
                "Finalizing sync and verifying timestamps",
                "",
                total_items,
                total_items,
                bytes_total if bytes_total > 0 else bytes_done_ref[0],
                bytes_total,
                start_time,
                pct_override=100.0,
            )
        except SyncCancelledError:
            stats.cancelled = True

        stats.duration_seconds = round(time.perf_counter() - start_time, 3)
        resolved_log_dir = log_dir or os.path.join(norm_dst, "_logs")
        csv_log, json_log = self._write_error_logs(resolved_log_dir, stamp)
        stats.error_log_csv = csv_log
        stats.error_log_json = json_log
        return stats

    def restore_from_backup(
        self,
        backup_dir: str,
        restore_target_dir: str,
        archive_timestamp: Optional[str] = None,
        dry_run: bool = False,
    ) -> SyncStats:
        """
        Restore uncompressed files back to restore_target_dir using cancellable copy + metadata preservation.
        If archive_timestamp is supplied, restores files from _archive/<archive_timestamp>.
        """
        self.errors.clear()
        self.auto_blacklisted.clear()
        start_time = time.perf_counter()
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")

        if archive_timestamp:
            source_root = normalize_win_path(os.path.join(backup_dir, self.ARCHIVE_ROOT_NAME, archive_timestamp))
        else:
            source_root = normalize_win_path(backup_dir)

        target_root = normalize_win_path(restore_target_dir)
        stats = SyncStats(mode="restore_from_archive", dry_run=dry_run)

        src_dir_exists = os.path.isdir(source_root)
        dst_dir_exists = os.path.isdir(target_root)
        if not src_dir_exists or not dst_dir_exists:
            missing_msgs: list[str] = []
            if not src_dir_exists:
                missing_msgs.append(f"Backup archive directory does not exist: {to_display_path(source_root)}")
            if not dst_dir_exists:
                missing_msgs.append(f"Restore target directory does not exist: {to_display_path(target_root)}")
            raise FileNotFoundError("Backup cancelled. " + " | ".join(missing_msgs))

        restore_plan: list[tuple[str, str, str, int]] = []
        bytes_total = 0
        try:
            self._emit_detail_progress(
                "Scanning backup archive for restore",
                "",
                0,
                0,
                0,
                0,
                start_time,
                pct_override=3.0,
            )
            for root, dirs, files in os.walk(source_root):
                self._check_cancelled()
                rel_root = os.path.relpath(root, source_root)
                if rel_root == ".":
                    rel_root = ""
                dirs[:] = [d for d in dirs if d not in (self.ARCHIVE_ROOT_NAME, "_logs")]

                for fname in files:
                    self._check_cancelled()
                    rel_path = os.path.join(rel_root, fname) if rel_root else fname
                    src_file = normalize_win_path(os.path.join(root, fname))
                    dst_file = normalize_win_path(os.path.join(target_root, rel_path))
                    if self._is_blacklisted(src_file, rel_path, dst_file):
                        stats.files_skipped += 1
                        continue
                    stats.files_scanned += 1
                    try:
                        src_stat = os.stat(src_file)
                        fsize = int(src_stat.st_size)
                        bytes_total += fsize
                        restore_plan.append((rel_path, src_file, dst_file, fsize))
                    except Exception as exc:
                        winerror = getattr(exc, "winerror", None)
                        err_no = getattr(exc, "errno", None)
                        msg_low = str(exc).lower()
                        is_missing = (
                            isinstance(exc, FileNotFoundError)
                            or winerror in (2, 3)
                            or err_no == 2
                            or "enoent" in msg_low
                            or "cannot find the file" in msg_low
                        )
                        if is_missing:
                            disp_src = to_display_path(src_file)
                            norm_src_bl = self._norm_bl_path(disp_src)
                            if norm_src_bl and norm_src_bl not in self.blacklist_norm:
                                self.blacklist_norm.add(norm_src_bl)
                                self.auto_blacklisted.append(disp_src)
                            stats.files_skipped += 1
                            continue
                        stats.files_failed += 1
                        self._log_error("restore", src_file, dst_file, exc)

            stats.bytes_total = bytes_total
            total_items = len(restore_plan)
            bytes_done_ref = [0]
            last_emit_ts = [0.0]

            for idx, (rel_path, src_file, dst_file, fsize) in enumerate(restore_plan, start=1):
                self._check_cancelled()
                dst_exists = os.path.exists(dst_file)
                try:
                    if not dry_run:
                        def _on_chunk(chunk_bytes: int, _rel: str = rel_path, _idx: int = idx) -> None:
                            bytes_done_ref[0] += chunk_bytes
                            now_m = time.perf_counter()
                            if now_m - last_emit_ts[0] >= 0.08:
                                last_emit_ts[0] = now_m
                                self._emit_detail_progress(
                                    f"Restoring {_rel}",
                                    _rel,
                                    max(0, _idx - 1),
                                    total_items,
                                    bytes_done_ref[0],
                                    bytes_total,
                                    start_time,
                                )

                        self._copy2_cancellable(src_file, dst_file, on_chunk=_on_chunk)
                    else:
                        bytes_done_ref[0] += fsize
                    stats.files_copied += 1
                    stats.bytes_transferred += fsize
                    stats.affected_files.append(
                        {
                            "path": to_display_path(src_file),
                            "destPath": to_display_path(dst_file),
                            "relPath": rel_path.replace("\\", "/"),
                            "status": "modified" if dst_exists else "new",
                            "sizeBytes": fsize,
                        }
                    )
                except SyncCancelledError:
                    raise
                except Exception as exc:
                    winerror = getattr(exc, "winerror", None)
                    err_no = getattr(exc, "errno", None)
                    msg_low = str(exc).lower()
                    is_missing = (
                        isinstance(exc, FileNotFoundError)
                        or winerror in (2, 3)
                        or err_no == 2
                        or "enoent" in msg_low
                        or "cannot find the file" in msg_low
                    )
                    if is_missing:
                        disp_src = to_display_path(src_file)
                        norm_src_bl = self._norm_bl_path(disp_src)
                        if norm_src_bl and norm_src_bl not in self.blacklist_norm:
                            self.blacklist_norm.add(norm_src_bl)
                            self.auto_blacklisted.append(disp_src)
                        stats.files_skipped += 1
                        continue
                    stats.files_failed += 1
                    self._log_error("restore", src_file, dst_file, exc)

                self._emit_detail_progress(
                    f"Restored {rel_path}",
                    rel_path,
                    idx,
                    total_items,
                    bytes_done_ref[0],
                    bytes_total,
                    start_time,
                )
                if self.progress_callback:
                    self.progress_callback(rel_path, idx, total_items)

            self._emit_detail_progress(
                "Restore complete",
                "",
                total_items,
                total_items,
                bytes_total if bytes_total > 0 else bytes_done_ref[0],
                bytes_total,
                start_time,
                pct_override=100.0,
            )
        except SyncCancelledError:
            stats.cancelled = True

        stats.duration_seconds = round(time.perf_counter() - start_time, 3)
        csv_log, json_log = self._write_error_logs(os.path.join(target_root, "_restore_logs"), stamp)
        stats.error_log_csv = csv_log
        stats.error_log_json = json_log
        return stats
