import threading

from video_feishu.automation import AutoUploadCoordinator, UploadBatchResult
from video_feishu.config import RetryStore, Settings
from video_feishu.models import MoveStatus, SourceRow, WriteStatus
from video_feishu.service import TaskService


class BatchFeishu:
    def __init__(self):
        self.rows = {
            "A": SourceRow("A", "tag-a", "activity-a", "program-a"),
            "B": SourceRow("B", "tag-b", "activity-b", "program-b"),
        }
        self.calls = []
        self.fail_first_append = True

    def connect(self, settings, secret):
        return self.rows, "destination-token", "sheet-id"

    def append(self, token, sheet, rows):
        self.calls.append(rows)
        if self.fail_first_append:
            self.fail_first_append = False
            raise RuntimeError("simulated first batch failure")


def test_complete_outer_folder_workflow(tmp_path):
    source = tmp_path / "source"; source.mkdir()
    destination = tmp_path / "destination"; destination.mkdir()
    retries = RetryStore(tmp_path / "retry.json")

    # Unmatched root videos move without a sheet write. Unfinished files stay put.
    (source / "root.mp4").write_bytes(b"root")
    rendering = source / "next.processing.mp4"
    rendering.write_bytes(b"rendering")

    # First batch: one matched, one unmatched, and one destination collision.
    (source / "A" / "inner").mkdir(parents=True)
    (source / "A" / "inner" / "A.mp4").write_bytes(b"a")
    (source / "A" / "inner" / "Unknown.mp4").write_bytes(b"unknown")
    (source / "A" / "inner" / "Collision.mp4").write_bytes(b"source")
    (destination / "Collision.mp4").write_bytes(b"existing")

    # Second batch has one matched video and must still run after batch A write failure.
    (source / "B" / "inner").mkdir(parents=True)
    (source / "B" / "inner" / "B.mp4").write_bytes(b"b")

    feishu = BatchFeishu()
    service = TaskService(feishu, retries)
    settings = Settings("id", "copy", "paste", str(source), str(destination))
    preview = service.preview(settings, "secret")

    assert [(item.outer_folder, item.source.name) for item in preview.items] == [
        ("根目录", "root.mp4"),
        ("A", "A.mp4"),
        ("A", "Collision.mp4"),
        ("A", "Unknown.mp4"),
        ("B", "B.mp4"),
    ]

    results = service.execute(preview, preview.token)

    assert (destination / "root.mp4").read_bytes() == b"root"
    assert not (source / "root.mp4").exists()
    assert rendering.read_bytes() == b"rendering"
    assert (destination / "A.mp4").exists()
    assert (destination / "Unknown.mp4").exists()
    assert (destination / "B.mp4").exists()
    assert (source / "A" / "inner" / "Collision.mp4").exists()
    assert not (source / "B").exists()
    assert retries.load() == [["A", "tag-a", "activity-a", "program-a"]]
    assert feishu.calls == [
        [["A", "tag-a", "activity-a", "program-a"]],
        [["B", "tag-b", "activity-b", "program-b"]],
    ]
    assert [result.move_status for result in results] == [
        MoveStatus.MOVED,
        MoveStatus.MOVED,
        MoveStatus.SKIPPED,
        MoveStatus.MOVED,
        MoveStatus.MOVED,
    ]
    assert [result.write_status for result in results] == [
        WriteStatus.NOT_REQUIRED,
        WriteStatus.FAILED,
        WriteStatus.NOT_REQUIRED,
        WriteStatus.NOT_REQUIRED,
        WriteStatus.WRITTEN,
    ]

    service.retry_failed_writes("destination-token", "sheet-id")

    assert retries.load() == []
    assert feishu.calls[-1] == [["A", "tag-a", "activity-a", "program-a"]]


def test_auto_extracts_96_root_videos_once_and_waits_for_finished_render(tmp_path):
    source = tmp_path / "完成"
    source.mkdir()
    destination = tmp_path / "待上传"
    settings = Settings(source_dir=str(source), destination_dir=str(destination))
    names = [f"视频{i:03}" for i in range(96)]
    for name in names:
        (source / f"{name}.mp4").write_bytes(b"ready")
    rendering = source / "A.processing.mp4"
    rendering.write_bytes(b"rendering")
    feishu = BatchFeishu()
    feishu.fail_first_append = False
    feishu.rows.update({name: SourceRow(name, "tag", "page", "link") for name in names})
    service = TaskService(feishu, RetryStore(tmp_path / "retry.json"))
    batches = []

    def extract():
        preview = service.preview(settings, "secret")
        service.execute(preview, preview.token)

    class OfflineUploader:
        def upload_batch(self, videos):
            batches.append([video.stem for video in videos])
            return UploadBatchResult(succeeded=tuple(videos))

    coordinator = AutoUploadCoordinator(settings, extract, OfflineUploader())
    stop = threading.Event()
    assert coordinator.run_cycle(stop) is True
    assert batches == [names[i:i + 10] for i in range(0, 96, 10)]
    assert feishu.calls == [[[name, "tag", "page", "link"] for name in names]]
    assert list(source.iterdir()) == [rendering]
    assert coordinator.run_cycle(stop) is False
    assert len(batches) == 10

    rendering.rename(source / "A.mp4")
    assert coordinator.run_cycle(stop) is True
    assert batches[10:] == [["A"]]
    assert feishu.calls[1:] == [[["A", "tag-a", "activity-a", "program-a"]]]
    assert not list(source.iterdir())
