import os
from pathlib import Path
import time
from unittest.mock import Mock

import pytest

from video_feishu.app import VideoFeishuApp
from video_feishu.tracking import DailyStatsStore, FeishuWriteQueue


def write_old(path, contents=b"old", *, stamp=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(contents)
    stamp = int(time.time()) - 96 * 3600 if stamp is None else stamp
    os.utime(path, (stamp, stamp))
    return path


def make_app(directory):
    app = VideoFeishuApp.__new__(VideoFeishuApp)
    app.stats_store = DailyStatsStore(directory / "daily_stats.json")
    app.root = Mock()
    return app


def test_cleanup_runs_while_idle_and_never_sweeps_user_files(tmp_path):
    data = tmp_path / "个人数据"
    app = make_app(data)
    keep = [
        "logs/video-feishu.log", "logs/real-upload.log", "logs/video-feishu.log.6",
        "logs/video-feishu.log.1.mp4", "logs/other.log.1", "logs/sub/video-feishu.log.2",
        "settings.json", "upload_jobs.json", "retry.json", "feishu_upload_queue.json",
        "Chrome/Default/Cookies", "永久跳过/A.mp4", "上传失败/B.mp4", "C.processing.mp4",
        "upload_jobs.tmp", "feishu_upload_queue.tmp", "daily_stats.corrupt-20261203-test.bak",
    ]
    for name in keep:
        write_old(data / name)
    first = write_old(data / "logs/video-feishu.log.1")
    second = write_old(data / "logs/real-upload.log.5")
    recent = data / "logs/video-feishu.log.2"
    recent.touch()
    app._cleanup_files()
    assert not first.exists() and not second.exists()
    assert recent.exists()
    app.root.after.assert_called_once_with(3_600_000, app._cleanup_files)
    write_old(recent)
    app.root.after.call_args.args[1]()
    assert not recent.exists()
    for name in keep:
        assert (data / name).read_bytes() == b"old"


@pytest.mark.parametrize("contents", [b"", b"\0" * 8417], ids=["empty", "zero-filled"])
def test_only_expired_empty_stats_are_removed_and_counting_resumes(tmp_path, contents):
    app = make_app(tmp_path)
    now = int(time.time())
    path = write_old(app.stats_store.path, contents, stamp=now - 72 * 3600)
    temp = write_old(path.with_suffix(".tmp"), contents, stamp=now - 72 * 3600 + 1)
    queue = FeishuWriteQueue(tmp_path / "feishu_upload_queue.json")
    queue.add(["待补写"], day="2025-01-01")
    app.stats_store.cleanup_empty_files(now=now)
    assert path.exists() and temp.exists()
    app.stats_store.cleanup_empty_files(now=now + 1)
    assert not path.exists() and temp.exists()
    app.stats_store.cleanup_empty_files(now=now + 2)
    assert not temp.exists()
    assert app.stats_store.snapshot()["success"] == 0
    app.stats_store.record("success", [tmp_path / "A.mp4"])
    assert DailyStatsStore(path).snapshot()["success"] == 1
    assert queue.load() == ["待补写"]


@pytest.mark.parametrize("contents", [
    b'{"date":"2025-01-01","success":5,"failure":2,"events":{}}',
    b'{"date":', b"\0" * 70000 + b"x",
], ids=["valid", "truncated", "partial"])
def test_preserves_old_stats_and_temporary_files_with_any_data(tmp_path, contents):
    app = make_app(tmp_path)
    path = write_old(app.stats_store.path, contents)
    temp = write_old(path.with_suffix(".tmp"), contents)
    app._cleanup_files()
    assert path.read_bytes() == temp.read_bytes() == contents


def test_busy_archive_does_not_prevent_other_cleanup(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    locked = write_old(tmp_path / "logs/video-feishu.log.1")
    stats = write_old(app.stats_store.path, b"\0" * 8417)
    unlink = Path.unlink

    def guarded_unlink(path):
        if path == locked:
            raise PermissionError("busy")
        unlink(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", guarded_unlink)
        app._cleanup_files()
    assert locked.exists() and not stats.exists()
    app.root.after.call_args.args[1]()
    assert not locked.exists()


def test_resume_after_empty_stats_preserves_orphaned_temp(tmp_path):
    app = make_app(tmp_path)
    path = write_old(app.stats_store.path, b"\0" * 8417)
    temp = write_old(path.with_suffix(".tmp"), b'{"success":42}')
    app._cleanup_files()
    app.stats_store.record("failure", [tmp_path / "video.mp4"])
    assert app.stats_store.snapshot()["failure"] == 1
    assert temp.read_bytes() == b'{"success":42}'


def test_only_old_and_empty_program_write_files_can_expire(tmp_path):
    app = make_app(tmp_path)
    empty = write_old(tmp_path / ".daily_stats-write-abcdefgh.tmp", b"")
    useful = write_old(tmp_path / ".daily_stats-write-ijklmnop.tmp", b'{"success":5}')
    other = write_old(tmp_path / ".other-write-abcdefgh.tmp", b"")
    new = tmp_path / ".daily_stats-write-qrstuvwx.tmp"
    new.touch()
    app._cleanup_files()
    assert not empty.exists()
    assert useful.exists() and new.exists() and other.exists()


def test_failed_write_leaves_existing_stats_and_no_new_temp(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    app.stats_store.record("success", [tmp_path / "first.mp4"])
    before = app.stats_store.path.read_bytes()

    def fail_sync(fd):
        raise OSError("write failed")

    monkeypatch.setattr(os, "fsync", fail_sync)
    with pytest.raises(OSError, match="write failed"):
        app.stats_store.record("failure", [tmp_path / "second.mp4"])
    assert app.stats_store.path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [app.stats_store.path]


def test_cleanup_preserves_hard_links_and_other_stores(tmp_path):
    app = make_app(tmp_path)
    original = write_old(tmp_path / "other", b"\0")
    app.stats_store.path.hardlink_to(original)
    archive = tmp_path / "logs/video-feishu.log.3"
    archive.parent.mkdir()
    archive.hardlink_to(original)
    other = write_old(tmp_path / "other.json", b"\0")
    app._cleanup_files()
    DailyStatsStore(other).cleanup_empty_files()
    assert app.stats_store.path.exists() and archive.exists() and other.exists()


def test_stats_replaced_during_check_are_preserved(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    path = write_old(app.stats_store.path, b"\0" * 8417)
    lstat = Path.lstat
    calls = 0

    def racing_lstat(candidate):
        nonlocal calls
        if candidate == path:
            calls += 1
            if calls == 2:
                path.write_bytes(b"new")
        return lstat(candidate)

    monkeypatch.setattr(Path, "lstat", racing_lstat)
    app._cleanup_files()
    assert path.read_bytes() == b"new"
