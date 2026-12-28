import sys

import pytest

from video_feishu.config import RetryStore, Settings
from video_feishu.models import MoveStatus, PreviewStatus, SourceRow
from video_feishu.service import TaskService, mark_uploaded_names


class FakeFeishu:
    def __init__(self):
        self.rows = {
            "A": SourceRow("A", "tag-a", "activity-a", "program-a"),
            "B": SourceRow("B", "tag-b", "activity-b", "program-b"),
        }
        self.appended = []
        self.append_calls = []
        self.fail = False

    def connect(self, settings, secret):
        return self.rows, "dest-token", "dest-sheet"

    def append(self, token, sheet, rows):
        if self.fail:
            raise RuntimeError("boom")
        self.append_calls.append(rows)
        self.appended.extend(rows)


def test_preview_and_execute_moves_unmatched_but_writes_only_match(tmp_path):
    source = tmp_path / "source"; source.mkdir()
    destination = tmp_path / "destination"; destination.mkdir()
    (source / "batch" / "inner").mkdir(parents=True)
    (source / "batch" / "inner" / "A.mp4").write_bytes(b"a")
    (source / "batch" / "inner" / "C.mp4").write_bytes(b"b")
    feishu = FakeFeishu()
    service = TaskService(feishu, RetryStore(tmp_path / "retry.json"))
    settings = Settings("id", "copy", "paste", str(source), str(destination))
    preview = service.preview(settings, "secret")
    assert [i.status for i in preview.items] == [PreviewStatus.READY, PreviewStatus.UNMATCHED]
    result = service.execute(preview, preview.token)
    assert (destination / "A.mp4").exists() and (destination / "C.mp4").exists()
    assert feishu.appended == [["A", "tag-a", "activity-a", "program-a"]]
    assert len(result) == 2


def test_failed_write_is_durable_and_retry_does_not_move_again(tmp_path):
    source = tmp_path / "source"; source.mkdir()
    destination = tmp_path / "destination"; destination.mkdir()
    (source / "batch" / "inner").mkdir(parents=True)
    (source / "batch" / "inner" / "A.mp4").write_bytes(b"a")
    feishu = FakeFeishu(); feishu.fail = True
    retries = RetryStore(tmp_path / "retry.json")
    service = TaskService(feishu, retries)
    settings = Settings("id", "copy", "paste", str(source), str(destination))
    preview = service.preview(settings, "secret")
    service.execute(preview, preview.token)
    assert retries.load() == [["A", "tag-a", "activity-a", "program-a"]]
    feishu.fail = False
    service.retry_failed_writes("dest-token", "dest-sheet")
    assert retries.load() == []
    assert (destination / "A.mp4").exists()


def test_execute_removes_empty_nested_folder_but_keeps_source_root(tmp_path):
    source = tmp_path / "source"; (source / "nested").mkdir(parents=True)
    destination = tmp_path / "destination"; destination.mkdir()
    (source / "nested" / "A.mp4").write_bytes(b"a")
    service = TaskService(FakeFeishu(), RetryStore(tmp_path / "retry.json"))
    settings = Settings("id", "copy", "paste", str(source), str(destination))
    preview = service.preview(settings, "secret")
    service.execute(preview, preview.token)
    assert source.exists()
    assert not (source / "nested").exists()


def test_preview_includes_root_video_and_keeps_outer_folder_batches(tmp_path):
    source = tmp_path / "source"; source.mkdir()
    destination = tmp_path / "destination"; destination.mkdir()
    (source / "root.mp4").write_bytes(b"root")
    (source / "B" / "inner").mkdir(parents=True)
    (source / "B" / "inner" / "B.mp4").write_bytes(b"b")
    (source / "A" / "inner").mkdir(parents=True)
    (source / "A" / "inner" / "A.mp4").write_bytes(b"a")
    service = TaskService(FakeFeishu(), RetryStore(tmp_path / "retry.json"))
    preview = service.preview(Settings("id", "copy", "paste", str(source), str(destination)), "secret")

    assert [(item.outer_folder, item.source.name) for item in preview.items] == [
        ("根目录", "root.mp4"), ("A", "A.mp4"), ("B", "B.mp4"),
    ]
    assert preview.items[0].status == PreviewStatus.UNMATCHED


def test_root_and_real_folder_named_root_write_independent_batches(tmp_path):
    source = tmp_path / "完成"
    nested = source / "根目录" / "子目录"
    nested.mkdir(parents=True)
    (source / "A.mp4").write_bytes(b"a")
    (nested / "B.mp4").write_bytes(b"b")
    feishu = FakeFeishu()
    service = TaskService(feishu, RetryStore(tmp_path / "retry.json"))
    settings = Settings(source_dir=str(source), destination_dir=str(tmp_path / "待上传"))

    preview = service.preview(settings, "secret")
    service.execute(preview, preview.token)

    assert feishu.append_calls == [
        [["A", "tag-a", "activity-a", "program-a"]],
        [["B", "tag-b", "activity-b", "program-b"]],
    ]


def test_same_filename_in_root_and_subfolder_never_overwrites_or_appends_twice(tmp_path):
    source = tmp_path / "完成"
    nested = source / "第一批" / "视频"
    nested.mkdir(parents=True)
    destination = tmp_path / "待上传"
    (source / "A.mp4").write_bytes(b"root")
    (nested / "A.mp4").write_bytes(b"nested")
    feishu = FakeFeishu()
    service = TaskService(feishu, RetryStore(tmp_path / "retry.json"))
    settings = Settings(source_dir=str(source), destination_dir=str(destination))

    preview = service.preview(settings, "secret")
    results = service.execute(preview, preview.token)

    assert [r.move_status for r in results] == [MoveStatus.MOVED, MoveStatus.SKIPPED]
    assert (destination / "A.mp4").read_bytes() == b"root"
    assert (nested / "A.mp4").read_bytes() == b"nested"
    assert feishu.appended == [["A", "tag-a", "activity-a", "program-a"]]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows file sharing")
def test_writer_reopened_after_preview_leaves_no_partial_upload_or_sheet_row(tmp_path):
    source = tmp_path / "完成"
    source.mkdir()
    destination = tmp_path / "待上传"
    video = source / "A.mp4"
    video.write_bytes(b"start")
    feishu = FakeFeishu()
    service = TaskService(feishu, RetryStore(tmp_path / "retry.json"))
    settings = Settings(source_dir=str(source), destination_dir=str(destination))
    preview = service.preview(settings, "secret")

    with video.open("ab") as writer:
        result = service.execute(preview, preview.token)
        assert result[0].move_status == MoveStatus.SKIPPED
        assert not list(destination.iterdir())
        assert feishu.appended == []
        writer.write(b"end")

    preview = service.preview(settings, "secret")
    service.execute(preview, preview.token)
    assert (destination / "A.mp4").read_bytes() == b"startend"
    assert feishu.appended == [["A", "tag-a", "activity-a", "program-a"]]


def test_execute_appends_one_outer_folder_before_the_next(tmp_path):
    source = tmp_path / "source"; source.mkdir()
    destination = tmp_path / "destination"; destination.mkdir()
    (source / "A" / "inner").mkdir(parents=True)
    (source / "A" / "inner" / "A.mp4").write_bytes(b"a")
    (source / "B" / "inner").mkdir(parents=True)
    (source / "B" / "inner" / "B.mp4").write_bytes(b"b")
    feishu = FakeFeishu()
    service = TaskService(feishu, RetryStore(tmp_path / "retry.json"))
    preview = service.preview(Settings("id", "copy", "paste", str(source), str(destination)), "secret")

    service.execute(preview, preview.token)

    assert feishu.append_calls == [
        [["A", "tag-a", "activity-a", "program-a"]],
        [["B", "tag-b", "activity-b", "program-b"]],
    ]


def test_marks_last_matching_a_row_in_e_column():
    class Client:
        writes = []

        def authenticate(self, app_id, secret):
            pass

        def resolve_spreadsheet(self, url):
            return "token", "hint"

        def list_sheets(self, token):
            return [{"title": "Sheet1", "sheet_id": "sheet"}]

        def read_values(self, token, sheet):
            return [["书名"], ["A"], ["B"], ["A"]]

        def write_values(self, token, range_value, values):
            self.writes.append((range_value, values))

    client = Client()
    completed = mark_uploaded_names(Settings(paste_url="paste"), "secret", ["A", "missing"], client)

    assert completed == {"A"}
    assert client.writes == [("sheet!E4:E4", [["A"]])]
