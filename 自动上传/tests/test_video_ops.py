import sys

import pytest

from video_feishu.video_ops import move_video, remove_empty_descendants, scan_video_batches, scan_videos, validate_roots


def test_scan_includes_root_nested_and_case_insensitive_extensions(tmp_path):
    (tmp_path / "A.MP4").write_bytes(b"a")
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / "B.mkv").write_bytes(b"b")
    (nested / "C.mpeg").write_bytes(b"c")
    (nested / "note.txt").write_text("x")
    assert [p.name for p in scan_videos(tmp_path)] == ["A.MP4", "B.mkv", "C.mpeg"]


def test_scan_ignores_processing_videos_until_editing_finishes(tmp_path):
    (tmp_path / "ready.mp4").write_bytes(b"video")
    (tmp_path / "editing.processing.mp4").write_bytes(b"video")
    (tmp_path / "render.mp4.processing").write_bytes(b"video")

    assert [path.name for path in scan_videos(tmp_path)] == ["ready.mp4"]


def test_move_refuses_collision(tmp_path):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"a")
    destination = tmp_path / "target"
    destination.mkdir()
    (destination / source.name).write_bytes(b"b")
    assert move_video(source, destination / source.name) is False
    assert source.exists()


def test_move_cuts_file_and_removes_source(tmp_path):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"video")
    destination = tmp_path / "target" / source.name
    destination.parent.mkdir()

    assert move_video(source, destination) is True
    assert not source.exists()
    assert destination.read_bytes() == b"video"


def test_cleanup_removes_only_empty_descendants(tmp_path):
    empty = tmp_path / "a" / "b"
    empty.mkdir(parents=True)
    kept = tmp_path / "kept"
    kept.mkdir()
    (kept / "note.txt").write_text("x")
    remove_empty_descendants(tmp_path)
    assert not (tmp_path / "a").exists()
    assert kept.exists() and tmp_path.exists()


def test_destination_inside_source_is_rejected(tmp_path):
    with pytest.raises(ValueError):
        validate_roots(tmp_path, tmp_path / "out")


def test_scan_batches_groups_root_first_then_nested_videos_by_outer_folder(tmp_path):
    (tmp_path / "root.mp4").write_bytes(b"x")
    (tmp_path / "first.MP4").write_bytes(b"x")
    (tmp_path / "editing.PROCESSING.MP4").write_bytes(b"x")
    (tmp_path / "render.mp4.processing").write_bytes(b"x")
    (tmp_path / "notes.txt").write_bytes(b"x")
    (tmp_path / "B" / "two").mkdir(parents=True)
    (tmp_path / "B" / "two" / "b.mp4").write_bytes(b"x")
    (tmp_path / "A" / "z").mkdir(parents=True)
    (tmp_path / "A" / "z" / "z.mp4").write_bytes(b"x")
    (tmp_path / "A" / "a").mkdir()
    (tmp_path / "A" / "a" / "a.mp4").write_bytes(b"x")
    (tmp_path / "A" / "a" / "editing.processing.mp4").write_bytes(b"x")

    batches = scan_video_batches(tmp_path)

    assert [(name, [video.name for video in videos]) for name, videos in batches] == [
        ("根目录", ["first.MP4", "root.mp4"]),
        ("A", ["a.mp4", "z.mp4"]),
        ("B", ["b.mp4"]),
    ]


def test_scan_batches_picks_up_finished_files_on_the_next_scan(tmp_path):
    nested = tmp_path / "批次" / "第二层" / "第三层"
    nested.mkdir(parents=True)
    root_file = tmp_path / "根目录成片.processing.mp4"
    deep_file = nested / "深层成片.mov.processing"
    root_file.write_bytes(b"rendering")
    deep_file.write_bytes(b"rendering")

    assert scan_video_batches(tmp_path) == []
    ready_root = root_file.rename(tmp_path / "根目录成片.mp4")
    ready_deep = deep_file.rename(nested / "深层成片.mov")
    assert scan_video_batches(tmp_path) == [
        ("根目录", [ready_root]),
        ("批次", [ready_deep]),
    ]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows file sharing")
def test_scan_skips_active_writers_even_with_final_video_names(tmp_path):
    nested = tmp_path / "一" / "二"
    nested.mkdir(parents=True)
    root_video = tmp_path / "A.mp4"
    deep_video = nested / "B.MP4"
    finished = nested / "C.mp4"
    finished.write_bytes(b"ready")
    with root_video.open("wb") as first, deep_video.open("wb") as second, finished.open("rb"):
        first.write(b"partial")
        first.flush()
        second.write(b"partial")
        second.flush()
        assert scan_video_batches(tmp_path) == [("一", [finished])]
    assert scan_video_batches(tmp_path) == [
        ("根目录", [root_video]),
        ("一", [deep_video, finished]),
    ]
