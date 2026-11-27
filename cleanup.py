"""Auto-cleanup and recording protection utilities."""

from __future__ import annotations

import time
from pathlib import Path

KEEP_PREFIX = "KEEP_"
RECORDING_EXTENSIONS = {".mp4", ".mkv"}
TEMP_PREFIX = "._rec_tmp_"


def is_protected(path: Path | str) -> bool:
    """Return True if the recording filename has the KEEP_ protection prefix."""
    return Path(path).name.startswith(KEEP_PREFIX)


def format_size(num_bytes: int) -> str:
    """Format a byte count into a human-readable string."""
    size = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024.0 or unit == "TB":
            if unit in ("B", "KB"):
                return f"{int(size)} {unit}"
            return f"{size:.1f} {unit}"
        size /= 1024.0
    return "0 B"


def cleanup_old_recordings(folder: Path | str, max_age_days: int = 7) -> list[Path]:
    """Delete recordings older than max_age_days unless prefixed with KEEP_.

    Only removes completed recording files (matching RECORDING_EXTENSIONS) and
    stale temporary files left behind by unexpected crashes.
    """
    target_dir = Path(folder)
    if not target_dir.is_dir():
        return []

    cutoff = time.time() - (max_age_days * 86400)
    deleted: list[Path] = []

    for entry in target_dir.iterdir():
        if not entry.is_file():
            continue

        name = entry.name
        is_stale_temp = name.startswith(TEMP_PREFIX)
        is_recording = (
            entry.suffix.lower() in RECORDING_EXTENSIONS and not is_stale_temp
        )

        if not is_recording and not is_stale_temp:
            continue
        if is_recording and is_protected(entry):
            continue

        try:
            mtime = entry.stat().st_mtime
            if is_stale_temp and mtime < time.time() - 300:
                entry.unlink()
                deleted.append(entry)
            elif is_recording and mtime < cutoff:
                entry.unlink()
                deleted.append(entry)
        except OSError:
            # Skip locked or inaccessible files cleanly.
            continue

    return deleted


def list_recent_recordings(folder: Path | str, limit: int = 12) -> list[dict]:
    """Return recent completed recordings sorted newest-first."""
    target_dir = Path(folder)
    if not target_dir.is_dir():
        return []

    items: list[dict] = []
    for entry in target_dir.iterdir():
        if not entry.is_file():
            continue
        if entry.name.startswith(TEMP_PREFIX):
            continue
        if entry.suffix.lower() not in RECORDING_EXTENSIONS:
            continue
        try:
            stat = entry.stat()
        except OSError:
            continue

        items.append(
            {
                "path": entry,
                "name": entry.name,
                "size_bytes": stat.st_size,
                "mtime": stat.st_mtime,
                "protected": is_protected(entry),
            }
        )

    items.sort(key=lambda item: item["mtime"], reverse=True)
    return items[:limit]


def toggle_protect_recording(file_path: Path | str) -> Path:
    """Add or remove the KEEP_ prefix on a recording file and return its new path."""
    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"Recording not found: {path}")

    if is_protected(path):
        new_name = path.name[len(KEEP_PREFIX) :]
    else:
        new_name = f"{KEEP_PREFIX}{path.name}"

    target = path.with_name(new_name)
    if target.exists():
        stem = target.stem
        suffix = target.suffix
        counter = 1
        while target.exists():
            target = path.with_name(f"{stem}_{counter}{suffix}")
            counter += 1

    path.rename(target)
    return target


def delete_recording(file_path: Path | str) -> None:
    """Delete a recording file safely."""
    path = Path(file_path)
    if path.is_file():
        path.unlink()


def rename_recording(file_path: Path | str, new_stem: str) -> Path:
    """Rename a recording stem while keeping its extension and folder."""
    path = Path(file_path)
    if not path.is_file():
        raise FileNotFoundError(f"Recording not found: {path}")

    sanitized = "".join(ch for ch in new_stem.strip() if ch not in '<>:"/\\|?*')
    if not sanitized:
        raise ValueError("Recording name cannot be empty.")

    target = path.with_name(f"{sanitized}{path.suffix}")
    if target == path:
        return path
    if target.exists():
        raise FileExistsError(f"A file named '{target.name}' already exists.")
    path.rename(target)
    return target
