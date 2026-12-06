"""Persistent transfer history store, cross-platform file reveal, and ffprobe summary.

Records completed, failed, and cancelled deliveries across manual TUI downloads,
portable imports, and scheduled runs under ``<paths.home>/transfers.json`` with
``0600`` owner-only atomic writes and ``.bak`` corruption recovery.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .redact import redact
from .secureio import FILE_MODE, atomic_write_text, locked_path, private_file

MAX_TRANSFER_RECORDS = 500
TRANSFER_STATUSES = frozenset({"done", "failed", "cancelled"})
TRANSFER_SOURCES = frozenset({"manual", "scheduled", "import"})


def transfer_history_path(home: Path) -> Path:
    return Path(home) / "transfers.json"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def format_size_bytes(size: int | float | None) -> str:
    """Format byte counts into compact human-readable strings."""
    try:
        value = float(size or 0)
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return ""
    units = ("B", "KB", "MB", "GB", "TB")
    idx = 0
    while value >= 1024.0 and idx < len(units) - 1:
        value /= 1024.0
        idx += 1
    if idx == 0:
        return f"{int(value)} B"
    if value >= 100:
        return f"{value:.0f} {units[idx]}"
    if value >= 10:
        return f"{value:.1f} {units[idx]}"
    return f"{value:.2f} {units[idx]}"


def format_elapsed(seconds: float | None) -> str:
    try:
        total = max(0, int(round(float(seconds or 0.0))))
    except (TypeError, ValueError):
        return ""
    if total <= 0:
        return ""
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def artifacts_size_bytes(artifacts: Sequence[Path | str]) -> int:
    total = 0
    seen: set[str] = set()
    for item in artifacts:
        if not item:
            continue
        path = Path(item)
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        try:
            if path.is_file():
                total += path.stat().st_size
        except OSError:
            continue
    return total


def primary_artifact_path(artifacts: Sequence[Path | str], output_dir: Path | str | None = None) -> Path | None:
    """Return the primary media artifact path if present, falling back to output_dir."""
    media_exts = {".mkv", ".mp4", ".ts", ".m4v", ".mov", ".webm", ".mp3", ".flac", ".m4a", ".opus", ".wav", ".alac"}
    candidates = [Path(item) for item in artifacts if item]
    for path in candidates:
        if path.suffix.lower() in media_exts and path.exists():
            return path
    for path in candidates:
        if path.exists():
            return path
    if candidates:
        return candidates[0]
    if output_dir:
        out = Path(output_dir)
        if out.exists():
            return out
    return None


def selected_streams(tracks: Any) -> Sequence:
    """Metadata follows the selected tracks, never the entire available ladder."""
    selected = getattr(tracks, "selected", None)
    if selected is not None:
        return selected
    return tracks if isinstance(tracks, Sequence) else ()


def summarize_tracks(tracks: Any) -> str:
    """Build a short human-readable quality summary from a TrackSet or StreamInfo sequence."""
    if tracks is None:
        return ""
    items = selected_streams(tracks)
    if not items:
        return ""
    parts: list[str] = []
    videos = [s for s in items if getattr(s, "media_type", "") == "video"]
    audios = [s for s in items if getattr(s, "media_type", "") == "audio"]
    subs = [s for s in items if getattr(s, "media_type", "") == "subtitle"]

    if videos:
        v = videos[0]
        v_bits: list[str] = []
        res = str(getattr(v, "resolution", "") or "").strip()
        if "x" in res.lower():
            height = res.lower().split("x", 1)[1].strip()
            if height.isdigit():
                v_bits.append(f"{height}p")
        elif res:
            v_bits.append(res)
        vr = str(getattr(v, "video_range", "") or "").strip()
        if vr and vr.upper() != "SDR":
            v_bits.append(vr)
        codecs = str(getattr(v, "codecs", "") or "").strip()
        if codecs:
            low = codecs.lower()
            if low.startswith(("dvh1", "dvhe")):
                if "DV" not in " ".join(v_bits).upper():
                    v_bits.append("DV")
            elif low.startswith(("hvc1", "hev1", "hevc")):
                v_bits.append("HEVC")
            elif low.startswith(("av01", "av1")):
                v_bits.append("AV1")
            elif low.startswith(("avc1", "avc3", "h264")):
                v_bits.append("H.264")
        if v_bits:
            parts.append(" ".join(v_bits))

    if audios:
        a = audios[0]
        a_bits: list[str] = []
        codecs = str(getattr(a, "codecs", "") or "").strip().lower()
        if "ec-3" in codecs or "eac3" in codecs:
            a_bits.append("DD+")
        elif "ac-3" in codecs or "ac3" in codecs:
            a_bits.append("DD")
        elif "flac" in codecs:
            a_bits.append("FLAC")
        elif "alac" in codecs:
            a_bits.append("ALAC")
        elif "opus" in codecs:
            a_bits.append("Opus")
        elif "mp4a" in codecs or "aac" in codecs:
            a_bits.append("AAC")
        channels = str(getattr(a, "channels", "") or "").strip()
        if channels:
            a_bits.append(channels)
        if getattr(a, "is_atmos", False) or "joc" in codecs or "atmos" in str(getattr(a, "name", "") or "").lower():
            a_bits.append("Atmos")
        if len(audios) > 1:
            a_bits.append(f"×{len(audios)}")
        if a_bits:
            parts.append(" ".join(a_bits))
        elif len(audios) > 1:
            parts.append(f"{len(audios)} audio")

    if subs:
        parts.append(f"{len(subs)} sub")
    return " · ".join(parts)


@dataclass
class TransferRecord:
    """One recorded download/export outcome."""

    id: str = field(default_factory=lambda: uuid.uuid4().hex[:10])
    source: str = "manual"  # manual | scheduled | import
    service_id: str = ""
    service_name: str = ""
    title: str = ""
    save_name: str = ""
    status: str = "done"  # done | failed | cancelled
    output_dir: str = ""
    artifacts: list[str] = field(default_factory=list)
    size_bytes: int = 0
    elapsed_seconds: float = 0.0
    quality_summary: str = ""
    error: str = ""
    finished_at: str = field(default_factory=_utc_now_iso)

    def __post_init__(self) -> None:
        self.id = str(self.id or uuid.uuid4().hex[:10]).strip()
        self.source = self.source if self.source in TRANSFER_SOURCES else "manual"
        self.service_id = str(self.service_id or "").strip().lower()
        self.service_name = str(self.service_name or self.service_id).strip()
        self.title = str(self.title or self.save_name).strip()
        self.save_name = str(self.save_name or self.title).strip()
        self.status = self.status if self.status in TRANSFER_STATUSES else "done"
        self.output_dir = str(self.output_dir or "").strip()
        self.artifacts = [str(item) for item in (self.artifacts or []) if str(item or "").strip()]
        try:
            self.size_bytes = max(0, int(self.size_bytes or 0))
        except (TypeError, ValueError):
            self.size_bytes = 0
        try:
            self.elapsed_seconds = max(0.0, float(self.elapsed_seconds or 0.0))
        except (TypeError, ValueError):
            self.elapsed_seconds = 0.0
        self.quality_summary = str(self.quality_summary or "").strip()
        self.error = redact(str(self.error or "").strip()) if self.error else ""
        self.finished_at = str(self.finished_at or _utc_now_iso()).strip()

    @property
    def display_name(self) -> str:
        return self.save_name or self.title or self.service_name or self.id

    @property
    def primary_path(self) -> Path | None:
        return primary_artifact_path(self.artifacts, self.output_dir or None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "source": self.source,
            "service_id": self.service_id,
            "service_name": self.service_name,
            "title": self.title,
            "save_name": self.save_name,
            "status": self.status,
            "output_dir": self.output_dir,
            "artifacts": list(self.artifacts),
            "size_bytes": self.size_bytes,
            "elapsed_seconds": round(self.elapsed_seconds, 2),
            "quality_summary": self.quality_summary,
            "error": self.error,
            "finished_at": self.finished_at,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> TransferRecord:
        return cls(
            id=str(raw.get("id") or uuid.uuid4().hex[:10]),
            source=str(raw.get("source") or "manual"),
            service_id=str(raw.get("service_id") or ""),
            service_name=str(raw.get("service_name") or ""),
            title=str(raw.get("title") or ""),
            save_name=str(raw.get("save_name") or ""),
            status=str(raw.get("status") or "done"),
            output_dir=str(raw.get("output_dir") or ""),
            artifacts=list(raw.get("artifacts") or ()),
            size_bytes=int(raw.get("size_bytes") or 0),
            elapsed_seconds=float(raw.get("elapsed_seconds") or 0.0),
            quality_summary=str(raw.get("quality_summary") or ""),
            error=str(raw.get("error") or ""),
            finished_at=str(raw.get("finished_at") or _utc_now_iso()),
        )


class TransferHistoryStore:
    """Thread- and process-safe persistent store for completed/failed transfers."""

    def __init__(self, path: Path, *, max_records: int = MAX_TRANSFER_RECORDS) -> None:
        self.path = Path(path)
        self.backup_path = self.path.with_name(f"{self.path.name}.bak")
        self.max_records = max(20, int(max_records))
        self.last_error: str = ""

    def _load_file(self, candidate: Path) -> list[TransferRecord] | None:
        if not candidate.is_file():
            return None
        try:
            raw = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(raw, Mapping):
            return None
        items = raw.get("records")
        if not isinstance(items, list):
            return None
        records: list[TransferRecord] = []
        for entry in items:
            if isinstance(entry, Mapping):
                try:
                    records.append(TransferRecord.from_dict(entry))
                except Exception:
                    continue
        return records

    def _read_locked(self) -> tuple[list[TransferRecord], bool]:
        """Return ``(records, corrupt_unrecoverable)`` while holding ``locked_path``."""
        self.last_error = ""
        if not self.path.exists():
            return [], False
        loaded = self._load_file(self.path)
        if loaded is not None:
            return loaded, False
        backup = self._load_file(self.backup_path)
        if backup is not None:
            self.last_error = f"Recovered transfer history from backup ({self.backup_path.name})."
            return backup, False
        self.last_error = f"Transfer history file is corrupt: {self.path}"
        return [], True

    def _write_locked(self, records: list[TransferRecord]) -> None:
        trimmed = records[: self.max_records]
        payload = json.dumps(
            {"version": 1, "records": [rec.to_dict() for rec in trimmed]},
            indent=2,
            ensure_ascii=False,
        ) + "\n"
        if self.path.is_file():
            try:
                existing = self.path.read_text(encoding="utf-8")
                # Only back up valid JSON so a corrupt main file never clobbers a good backup.
                json.loads(existing)
                atomic_write_text(self.backup_path, existing, mode=FILE_MODE)
            except Exception:
                pass
        atomic_write_text(self.path, payload, mode=FILE_MODE)
        private_file(self.path)

    def list_records(
        self,
        *,
        query: str = "",
        service_id: str = "",
        status: str = "",
    ) -> list[TransferRecord]:
        with locked_path(self.path):
            records, _ = self._read_locked()
        q = str(query or "").strip().casefold()
        svc = str(service_id or "").strip().lower()
        st = str(status or "").strip().lower()
        filtered: list[TransferRecord] = []
        for rec in records:
            if svc and rec.service_id != svc:
                continue
            if st and rec.status != st:
                continue
            if q:
                hay = f"{rec.display_name} {rec.title} {rec.service_id} {rec.service_name} {rec.quality_summary} {rec.output_dir}".casefold()
                if q not in hay:
                    continue
            filtered.append(rec)
        return filtered

    def add_record(self, record: TransferRecord) -> bool:
        with locked_path(self.path):
            records, corrupt = self._read_locked()
            if corrupt:
                return False
            records.insert(0, record)
            self._write_locked(records)
            return True

    def delete_record(self, record_id: str) -> bool:
        target = str(record_id or "").strip()
        if not target:
            return False
        with locked_path(self.path):
            records, corrupt = self._read_locked()
            if corrupt:
                return False
            kept = [rec for rec in records if rec.id != target]
            if len(kept) == len(records):
                return False
            self._write_locked(kept)
            return True

    def clear(self) -> bool:
        with locked_path(self.path):
            _, corrupt = self._read_locked()
            if corrupt:
                return False
            self._write_locked([])
            return True

    def summary(self) -> dict[str, int]:
        records = self.list_records()
        return {
            "total": len(records),
            "done": sum(1 for r in records if r.status == "done"),
            "failed": sum(1 for r in records if r.status == "failed"),
            "cancelled": sum(1 for r in records if r.status == "cancelled"),
        }


# ------------------------------------------------------- file reveal & ffprobe


def open_in_file_manager(path: Path | str) -> tuple[bool, str]:
    """Reveal ``path`` in the platform file manager (Finder / Explorer / xdg-open)."""
    if not path:
        return False, "No output path available."
    target = Path(path).expanduser()
    if not target.exists():
        parent = target.parent
        if parent.exists():
            target = parent
        else:
            return False, f"Path does not exist: {target}"
    try:
        resolved = target.resolve()
    except OSError:
        resolved = target

    try:
        if sys.platform == "darwin":
            cmd = ["open", "-R", str(resolved)] if resolved.is_file() else ["open", str(resolved)]
            subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True, str(resolved)
        if os.name == "nt":
            if resolved.is_file():
                subprocess.Popen(
                    ["explorer", f"/select,{resolved}"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            else:
                os.startfile(str(resolved))  # type: ignore[attr-defined]
            return True, str(resolved)
        folder = resolved.parent if resolved.is_file() else resolved
        opener = shutil.which("xdg-open")
        if not opener:
            return False, "xdg-open is not installed."
        subprocess.Popen([opener, str(folder)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True, str(folder)
    except OSError as exc:
        return False, redact(str(exc))


def probe_media_info(
    path: Path | str,
    *,
    ffprobe_bin: str | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Run ``ffprobe`` on ``path`` and return parsed JSON metadata."""
    target = Path(path).expanduser()
    if not target.is_file():
        raise FileNotFoundError(f"Media file not found: {target}")
    exe = ffprobe_bin or shutil.which("ffprobe")
    if not exe:
        raise FileNotFoundError("ffprobe is not installed or not on PATH.")
    proc = subprocess.run(
        [
            str(exe),
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(target),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        detail = redact((proc.stderr or proc.stdout or "").strip())
        raise RuntimeError(detail or f"ffprobe exited with status {proc.returncode}")
    data = json.loads(proc.stdout or "{}")
    if not isinstance(data, dict):
        raise RuntimeError("Unexpected ffprobe output.")
    return data


def _parse_fps(raw: object) -> str:
    text = str(raw or "").strip()
    if not text or text in {"0/0", "N/A"}:
        return ""
    if "/" in text:
        num, den = text.split("/", 1)
        try:
            n = float(num)
            d = float(den)
            if d > 0 and n > 0:
                fps = n / d
                return f"{fps:.3f}".rstrip("0").rstrip(".") + " fps"
        except ValueError:
            return ""
    return f"{text} fps"


def format_media_info_rows(info: Mapping[str, Any], *, file_path: Path | str | None = None) -> list[tuple[str, str]]:
    """Convert raw ``ffprobe`` JSON into clean ``(label, value)`` display rows."""
    rows: list[tuple[str, str]] = []
    fmt = info.get("format") if isinstance(info.get("format"), Mapping) else {}
    streams = info.get("streams") if isinstance(info.get("streams"), Sequence) else []

    if file_path:
        rows.append(("File", Path(file_path).name))
    fmt_name = str(fmt.get("format_long_name") or fmt.get("format_name") or "").strip()
    if fmt_name:
        rows.append(("Container", fmt_name))
    size_val = fmt.get("size")
    if size_val:
        try:
            rows.append(("Size", format_size_bytes(int(size_val))))
        except (TypeError, ValueError):
            pass
    duration_val = fmt.get("duration")
    if duration_val:
        try:
            rows.append(("Duration", format_elapsed(float(duration_val))))
        except (TypeError, ValueError):
            pass
    bitrate_val = fmt.get("bit_rate")
    if bitrate_val:
        try:
            kbps = int(bitrate_val) / 1000.0
            br_str = f"{kbps / 1000.0:.2f} Mb/s" if kbps >= 1000 else f"{kbps:.0f} kb/s"
            rows.append(("Overall bitrate", br_str))
        except (TypeError, ValueError):
            pass

    v_idx = 0
    a_idx = 0
    s_idx = 0
    for st in streams:
        if not isinstance(st, Mapping):
            continue
        kind = str(st.get("codec_type") or "").lower()
        codec = str(st.get("codec_name") or "").upper()
        tags = st.get("tags") if isinstance(st.get("tags"), Mapping) else {}
        lang = str(tags.get("language") or tags.get("LANGUAGE") or "").strip()
        title = str(tags.get("title") or tags.get("TITLE") or "").strip()

        if kind == "video":
            v_idx += 1
            bits: list[str] = []
            if codec:
                profile = str(st.get("profile") or "").strip()
                bits.append(f"{codec} ({profile})" if profile and profile.lower() != codec.lower() else codec)
            w, h = st.get("width"), st.get("height")
            if w and h:
                bits.append(f"{w}×{h}")
            fps = _parse_fps(st.get("avg_frame_rate")) or _parse_fps(st.get("r_frame_rate"))
            if fps:
                bits.append(fps)
            transfer = str(st.get("color_transfer") or "").strip().lower()
            side_data = st.get("side_data_list") if isinstance(st.get("side_data_list"), Sequence) else ()
            has_dv = any(
                "dovi" in str(sd.get("side_data_type") or "").lower()
                for sd in side_data
                if isinstance(sd, Mapping)
            )
            if has_dv:
                bits.append("Dolby Vision")
            elif transfer == "smpte2084":
                bits.append("HDR10 (PQ)")
            elif transfer == "arib-std-b67":
                bits.append("HLG")
            pix = str(st.get("pix_fmt") or "").strip()
            if pix:
                bits.append(pix)
            br = st.get("bit_rate")
            if br:
                try:
                    bits.append(f"{int(br) / 1_000_000:.2f} Mb/s")
                except (TypeError, ValueError):
                    pass
            rows.append((f"Video #{v_idx}", " · ".join(bits)))

        elif kind == "audio":
            a_idx += 1
            bits = []
            if codec:
                bits.append(codec)
            ch_layout = str(st.get("channel_layout") or "").strip()
            channels = st.get("channels")
            if ch_layout:
                bits.append(ch_layout)
            elif channels:
                bits.append(f"{channels}ch")
            sr = st.get("sample_rate")
            if sr:
                try:
                    bits.append(f"{int(sr) / 1000:.1f} kHz".replace(".0 ", " "))
                except (TypeError, ValueError):
                    pass
            br = st.get("bit_rate")
            if br:
                try:
                    bits.append(f"{int(br) // 1000} kb/s")
                except (TypeError, ValueError):
                    pass
            if lang and lang.lower() != "und":
                bits.append(lang)
            if title:
                bits.append(title)
            rows.append((f"Audio #{a_idx}", " · ".join(bits)))

        elif kind == "subtitle":
            s_idx += 1
            bits = [b for b in (codec, lang if lang.lower() != "und" else "", title) if b]
            disp = st.get("disposition") if isinstance(st.get("disposition"), Mapping) else {}
            if disp.get("forced"):
                bits.append("Forced")
            if disp.get("hearing_impaired"):
                bits.append("SDH")
            rows.append((f"Subtitle #{s_idx}", " · ".join(bits) or "subtitle"))

    return rows


__all__ = [
    "MAX_TRANSFER_RECORDS",
    "TRANSFER_SOURCES",
    "TRANSFER_STATUSES",
    "TransferHistoryStore",
    "TransferRecord",
    "artifacts_size_bytes",
    "format_elapsed",
    "format_media_info_rows",
    "format_size_bytes",
    "open_in_file_manager",
    "primary_artifact_path",
    "probe_media_info",
    "summarize_tracks",
    "transfer_history_path",
]
