from contextlib import contextmanager
import logging
import os
from pathlib import Path
import shutil


VIDEO_EXTENSIONS = {".mp4", ".mov", ".avi", ".mkv", ".wmv", ".flv", ".webm", ".m4v", ".mpeg", ".mpg", ".ts", ".3gp"}
PROCESSING_SUFFIX = ".processing"


class VideoBusyError(OSError):
    """Another process is writing the video or has an exclusive handle."""


@contextmanager
def _without_writer(path: Path):
    if os.name != "nt":
        yield
        return

    import _winapi

    # Allow readers and our own move, but exclude writers until the handle closes.
    share_read, share_delete = 0x01, 0x04
    try:
        handle = _winapi.CreateFile(
            str(path), _winapi.GENERIC_READ, share_read | share_delete, 0, _winapi.OPEN_EXISTING, 0, 0
        )
    except OSError as exc:
        if exc.winerror in (32, 33):  # Sharing or lock violation.
            raise VideoBusyError("视频正在写入或被占用，留待下次扫描") from exc
        raise
    try:
        yield
    finally:
        _winapi.CloseHandle(handle)


def is_ready_video(path: Path) -> bool:
    if path.suffix.lower() not in VIDEO_EXTENSIONS or path.stem.lower().endswith(PROCESSING_SUFFIX):
        return False
    try:
        if not path.is_file():
            return False
        with _without_writer(path):
            return True
    except (FileNotFoundError, VideoBusyError):
        return False
    except OSError as exc:
        logging.warning("本轮跳过无法读取的视频 %s：%s", path, exc)
        return False


def validate_roots(source: Path, destination: Path) -> tuple[Path, Path]:
    source = source.expanduser().resolve()
    destination = destination.expanduser().resolve()
    if not source.is_dir():
        raise ValueError("源文件夹不存在")
    if source == destination or source in destination.parents:
        raise ValueError("目标文件夹不能与源文件夹相同或位于源文件夹内部")
    destination.mkdir(parents=True, exist_ok=True)
    return source, destination


def scan_videos(source: Path) -> list[Path]:
    return sorted(
        (p for p in source.rglob("*") if is_ready_video(p)),
        key=lambda p: str(p).lower(),
    )


def scan_video_batches(source: Path) -> list[tuple[str, list[Path]]]:
    """Group loose videos first, then each top-level folder and its descendants."""
    root_videos: list[Path] = []
    outer_folders: list[Path] = []
    for entry in sorted(source.iterdir(), key=lambda path: path.name.lower()):
        if entry.is_dir():
            outer_folders.append(entry)
        elif is_ready_video(entry):
            root_videos.append(entry)

    batches: list[tuple[str, list[Path]]] = []
    if root_videos:
        batches.append(("根目录", root_videos))
    for outer in outer_folders:
        videos = scan_videos(outer)
        if videos:
            batches.append((outer.name, videos))
    return batches


def move_video(source: Path, destination: Path) -> bool:
    if destination.exists():
        return False
    # A renderer may reopen a file between preview and execution.
    with _without_writer(source):
        shutil.move(str(source), str(destination))
    return True


def remove_empty_descendants(source: Path) -> None:
    directories = sorted(
        (p for p in source.rglob("*") if p.is_dir()),
        key=lambda p: len(p.parts),
        reverse=True,
    )
    for directory in directories:
        if not any(directory.iterdir()):
            directory.rmdir()
