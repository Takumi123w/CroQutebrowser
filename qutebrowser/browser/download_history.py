# SPDX-FileCopyrightText: Freya Bruhin (The Compiler) <mail@qutebrowser.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Persistent browser-only download history for Chrome-style Downloads UI."""

import json
import os
import pathlib
import time
import uuid
from dataclasses import dataclass, asdict
from typing import Any

from qutebrowser.utils import log, message, standarddir, utils


MAX_HISTORY_ENTRIES = 500


@dataclass
class DownloadRecord:
    """Single browser-initiated download record."""

    id: str
    filename: str
    path: str = ""
    url: str = ""
    origin: str = ""
    bytes_done: int = 0
    bytes_total: int = -1
    status: str = "in_progress"  # in_progress | completed | failed | cancelled
    error_msg: str = ""
    started_at: float = 0.0
    finished_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "DownloadRecord":
        return cls(
            id=str(raw.get("id") or uuid.uuid4().hex[:12]),
            filename=str(raw.get("filename") or ""),
            path=str(raw.get("path") or ""),
            url=str(raw.get("url") or ""),
            origin=str(raw.get("origin") or ""),
            bytes_done=int(raw.get("bytes_done") or 0),
            bytes_total=int(raw.get("bytes_total") if raw.get("bytes_total") is not None else -1),
            status=str(raw.get("status") or "completed"),
            error_msg=str(raw.get("error_msg") or ""),
            started_at=float(raw.get("started_at") or 0.0),
            finished_at=(
                float(raw["finished_at"])
                if raw.get("finished_at") is not None
                else None
            ),
        )


def _safe_url_str(url_obj: Any) -> str:
    try:
        return url_obj.toDisplayString() if url_obj is not None else ""
    except Exception:
        return ""


def _safe_filename(download: Any) -> tuple[str, str]:
    """Return (basename, full_path) for an AbstractDownloadItem."""
    full_path = ""
    raw_fname = getattr(download, "_filename", None)
    if isinstance(raw_fname, (str, os.PathLike)) and str(raw_fname):
        full_path = str(raw_fname)
    basename = str(getattr(download, "basename", "") or "")
    if not basename and full_path:
        basename = os.path.basename(full_path)
    return basename or "download", full_path


class DownloadHistory:
    """Tracks only downloads initiated through qutebrowser."""

    def __init__(self, store_path: pathlib.Path | None = None) -> None:
        self._store_path = (
            store_path
            if store_path is not None
            else pathlib.Path(standarddir.data()) / "download_history.json"
        )
        self._records: list[DownloadRecord] = []
        self._by_id: dict[str, DownloadRecord] = {}
        self._loaded = False
        self._last_save_ts = 0.0

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if not self._store_path.exists():
            return
        try:
            data = json.loads(self._store_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as err:
            log.downloads.warning(f"Failed to read download history: {err}")
            return
        if not isinstance(data, list):
            return
        for raw in data:
            if not isinstance(raw, dict):
                continue
            rec = DownloadRecord.from_dict(raw)
            # Stale in-progress entries from a previous crashed/closed session.
            if rec.status == "in_progress":
                rec.status = "cancelled"
            self._records.append(rec)
            self._by_id[rec.id] = rec

    def _save(self) -> None:
        self._ensure_loaded()
        try:
            self._store_path.parent.mkdir(parents=True, exist_ok=True)
            payload = [r.to_dict() for r in self._records[:MAX_HISTORY_ENTRIES]]
            tmp_path = self._store_path.with_suffix(".json.tmp")
            tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            tmp_path.replace(self._store_path)
            self._last_save_ts = time.monotonic()
        except OSError as err:
            log.downloads.warning(f"Failed to save download history: {err}")

    def record_start(self, download: Any) -> str:
        """Create and persist a new download history entry."""
        self._ensure_loaded()
        basename, full_path = _safe_filename(download)
        stats = getattr(download, "stats", None)
        bytes_done = int(getattr(stats, "done", 0) or 0)
        bytes_total_raw = getattr(stats, "total", None)
        bytes_total = int(bytes_total_raw) if bytes_total_raw is not None else -1

        rec = DownloadRecord(
            id=uuid.uuid4().hex[:12],
            filename=basename,
            path=full_path,
            url=_safe_url_str(download.url() if hasattr(download, "url") else None),
            origin=_safe_url_str(download.origin() if hasattr(download, "origin") else None),
            bytes_done=bytes_done,
            bytes_total=bytes_total,
            status="in_progress",
            started_at=time.time(),
        )
        self._records.insert(0, rec)
        self._by_id[rec.id] = rec
        if len(self._records) > MAX_HISTORY_ENTRIES:
            for old in self._records[MAX_HISTORY_ENTRIES:]:
                self._by_id.pop(old.id, None)
            self._records = self._records[:MAX_HISTORY_ENTRIES]
        self._save()
        return rec.id

    def update_from_download(
        self,
        rec_id: str,
        download: Any,
        *,
        status_override: str | None = None,
        error_msg: str | None = None,
        force_save: bool = False,
    ) -> None:
        """Update an existing download history entry from a live download item."""
        self._ensure_loaded()
        rec = self._by_id.get(rec_id)
        if rec is None:
            return

        old_status = rec.status
        basename, full_path = _safe_filename(download)
        if basename:
            rec.filename = basename
        if full_path:
            rec.path = full_path

        url_str = _safe_url_str(download.url() if hasattr(download, "url") else None)
        if url_str:
            rec.url = url_str
        origin_str = _safe_url_str(download.origin() if hasattr(download, "origin") else None)
        if origin_str:
            rec.origin = origin_str

        stats = getattr(download, "stats", None)
        if stats is not None:
            rec.bytes_done = int(getattr(stats, "done", rec.bytes_done) or 0)
            total_val = getattr(stats, "total", None)
            if total_val is not None:
                rec.bytes_total = int(total_val)

        if status_override is not None:
            rec.status = status_override
        elif getattr(download, "successful", False):
            rec.status = "completed"
        elif getattr(download, "error_msg", None):
            rec.status = "failed"
            rec.error_msg = str(download.error_msg)
        elif getattr(download, "done", False) and rec.status == "in_progress":
            rec.status = "cancelled"

        if error_msg is not None:
            rec.error_msg = error_msg

        if rec.status in ("completed", "failed", "cancelled") and rec.finished_at is None:
            rec.finished_at = time.time()

        # Persist immediately on terminal transitions, throttle mid-download updates.
        now = time.monotonic()
        if force_save or rec.status != old_status or (now - self._last_save_ts) >= 2.0:
            self._save()

    def entries(self, query: str = "", status: str = "all") -> list[dict[str, Any]]:
        """Return browser download history entries filtered by search and status."""
        self._ensure_loaded()
        q_low = query.strip().lower()
        result: list[dict[str, Any]] = []
        for rec in self._records:
            if status == "active" and rec.status != "in_progress":
                continue
            elif status == "completed" and rec.status != "completed":
                continue
            elif status == "interrupted" and rec.status not in ("failed", "cancelled"):
                continue
            if q_low:
                haystack = f"{rec.filename} {rec.url} {rec.origin}".lower()
                if q_low not in haystack:
                    continue
            d = rec.to_dict()
            d["exists"] = bool(rec.path and os.path.exists(rec.path))
            result.append(d)
        return result

    def recent(self, limit: int = 8) -> list[dict[str, Any]]:
        """Return the most recent browser downloads."""
        return self.entries()[:limit]

    def has_active(self) -> bool:
        """Return True if any download is currently in progress."""
        self._ensure_loaded()
        return any(r.status == "in_progress" for r in self._records)

    def get(self, rec_id: str) -> DownloadRecord | None:
        self._ensure_loaded()
        return self._by_id.get(rec_id)

    def remove(self, rec_id: str) -> bool:
        """Remove one record from download history (does not delete file on disk)."""
        self._ensure_loaded()
        rec = self._by_id.pop(rec_id, None)
        if rec is None:
            return False
        self._records = [r for r in self._records if r.id != rec_id]
        self._save()
        return True

    def clear(self, *, keep_active: bool = True) -> None:
        """Clear browser download history."""
        self._ensure_loaded()
        if keep_active:
            self._records = [r for r in self._records if r.status == "in_progress"]
            self._by_id = {r.id: r for r in self._records}
        else:
            self._records.clear()
            self._by_id.clear()
        self._save()

    def open_file(self, rec_id: str) -> bool:
        """Open a completed download's file with the OS handler."""
        rec = self.get(rec_id)
        if rec is None or not rec.path or not os.path.exists(rec.path):
            message.error("Downloaded file is no longer available on disk.")
            return False
        if rec.path.lower().endswith(".crx"):
            from qutebrowser.extensions import webengine_ext
            return webengine_ext.open_crx_and_show(rec.path)
        utils.open_file(rec.path)
        return True

    def show_in_folder(self, rec_id: str) -> bool:
        """Open the folder containing a downloaded file."""
        rec = self.get(rec_id)
        if rec is None or not rec.path:
            message.error("Download location is unavailable.")
            return False
        folder = os.path.dirname(rec.path)
        if not folder or not os.path.exists(folder):
            message.error("Download folder no longer exists.")
            return False
        utils.open_file(folder)
        return True


_history: DownloadHistory | None = None


def get_history() -> DownloadHistory:
    global _history
    if _history is None:
        _history = DownloadHistory()
    return _history
