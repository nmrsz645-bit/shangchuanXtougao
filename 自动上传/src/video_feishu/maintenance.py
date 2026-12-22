"""Expiry rules for disposable upload files. Never walk a user's video directory."""

from pathlib import Path
import stat
import time


RETENTION_SECONDS = 72 * 60 * 60
LOG_BACKUP_COUNT = 5


def _plain_directory(directory: Path) -> bool:
    try:
        for parent in (directory, *directory.parents):
            info = parent.lstat()
            if (not stat.S_ISDIR(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                return False
    except OSError:
        return False
    return True


def _remove_expired(path: Path, cutoff: float, *, empty_only: bool) -> None:
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mtime >= cutoff
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            return
        if empty_only:
            # Preserve even malformed JSON if any potentially recoverable bytes remain.
            with path.open("rb") as stream:
                while chunk := stream.read(64 * 1024):
                    if chunk.count(b"\0") != len(chunk):
                        return
                if stream.tell() != info.st_size:
                    return
        # Reading can update atime. Check identity and last write, not last access.
        current = path.lstat()
        if (current.st_dev == info.st_dev and current.st_ino == info.st_ino
                and current.st_nlink == 1 and current.st_size == info.st_size
                and current.st_mtime_ns == info.st_mtime_ns and current.st_mode == info.st_mode):
            path.unlink()
    except OSError:
        # Missing, locked or read-only files must not stop the upload loop.
        return


def cleanup_upload_logs(data_dir: Path, now: float | None = None) -> None:
    logs = data_dir.absolute() / "logs"
    if not _plain_directory(logs):
        return
    cutoff = (time.time() if now is None else now) - RETENTION_SECONDS
    for name in ("video-feishu.log", "real-upload.log"):
        for index in range(1, LOG_BACKUP_COUNT + 1):
            _remove_expired(logs / f"{name}.{index}", cutoff, empty_only=False)


def cleanup_empty_stats(path: Path, now: float | None = None) -> None:
    """Called under the same lock as daily stats reads and writes."""
    path = path.absolute()
    if path.name != "daily_stats.json" or not _plain_directory(path.parent):
        return
    cutoff = (time.time() if now is None else now) - RETENTION_SECONDS
    for candidate in (path, path.with_suffix(".tmp")):
        _remove_expired(candidate, cutoff, empty_only=True)
    # NamedTemporaryFile writes to the same folder, never to the system temp tree.
    try:
        for candidate in path.parent.glob(".daily_stats-write-????????.tmp"):
            _remove_expired(candidate, cutoff, empty_only=True)
    except OSError:
        return
