from copy import deepcopy
from datetime import date
from functools import partial
import io
import json
from threading import Event
from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock

import pytest

import desktop_posting.run_once as runner
from desktop_posting.copy_api import CreateRejected, CreateUncertain
from desktop_posting.models import ProjectRef
from desktop_posting.settings import AppSettings, save_settings
from desktop_posting.storage import StateStore


@pytest.fixture
def posting(tmp_path, monkeypatch):
    store = StateStore(tmp_path)
    store.initialize()
    plan = store.create_plan("方案")
    store.set_state("active_plan_id", plan)
    store.add_plan_entry(plan, ProjectRef("101", "测试", "201", "计划_1"), 10)
    save_settings(tmp_path, AppSettings(submission_sheet_url="https://example.invalid/sheets/demo"))
    task = {
        "values": {"书名": "示例", "标签": "标题", "启动页": "pages/longManuscript/longManuscript",
                   "程序链接": "id=123&work_id=123"},
        "row_number": 6, "sheet_id": "demo", "headers": [],
    }
    monkeypatch.setattr(runner, "refresh_if_needed", Mock(return_value={"access_token": "offline"}))
    monkeypatch.setattr(runner, "claim_next_task", Mock(return_value=task))
    monkeypatch.setattr(runner, "prepare_submission", Mock(return_value="send.test"))
    monkeypatch.setattr(runner, "check_submission", Mock())
    monkeypatch.setattr(runner, "share_receipt", Mock())
    monkeypatch.setattr(runner, "choose_compatible_target", Mock(side_effect=lambda entries, *_a, **_k: (
        entries[0], {"name": "计划_4", "project_id": 204},
        {"promotion_id": 300, "native_setting": {"aweme_id": "demo"}, "promotion_materials": {}},
    )))
    monkeypatch.setattr(runner, "search_materials", Mock(return_value=[
        {"filename": "示例.mp4", "video_id": "v-1", "video_cover_id": "cover-1"},
    ]))
    monkeypatch.setattr(runner, "choose_locked_target", Mock(side_effect=AssertionError("do not reselect")))
    monkeypatch.setattr(runner, "write_posted", Mock())
    monkeypatch.setattr(runner, "mark_row_green", Mock())
    monkeypatch.setattr(runner, "release_task", Mock())
    monkeypatch.setattr(runner, "create_once", Mock(return_value={"promotion_id": 301}))
    return store


def test_copy_default_off_no_history_or_retroactive_tasks(posting):
    posting.set_state("plan_copy_count_1", "60")  # an old count is not a switch
    assert posting.copy_settings(1) == (False, 60)
    assert posting.copy_target(1) == 0
    assert runner.run_once(posting.base_dir) == "posted:301"
    runner.create_once.assert_called_once()
    assert runner.create_once.call_args.args[1]["name"] == "示例"
    posting.set_copy_settings(1, enabled=True, count=60)
    assert posting.copy_jobs(1) == [] and not posting.next_copy_job()
    assert posting.copy_target(posting.create_plan("新方案")) == 0


def test_switch_off_during_original_post_prevents_later_backfill(posting):
    posting.set_copy_settings(1, enabled=True, count=60)

    def finish_after_disabled(*_):
        posting.set_copy_settings(1, enabled=False)
        return {"promotion_id": 301}

    runner.create_once.side_effect = finish_after_disabled
    assert runner.run_once(posting.base_dir) == "posted:301"
    assert runner.write_posted.call_args.args[-1]["投稿成功数量"] == "1"
    assert posting.copy_settings(1) == (False, 60)
    posting.set_copy_settings(1, enabled=True, count=60)
    assert posting.copy_jobs(1)[0]["stage"] == "skipped"
    assert not posting.next_copy_job()


def test_opt_in_tracks_real_project_and_suffix_and_charges_once(posting, monkeypatch):
    posting.set_copy_settings(1, enabled=True, count=60)
    runner.create_once.side_effect = [CreateRejected("单元名称重复"), {"promotion_id": 301}]
    monkeypatch.setattr(runner, "create_with_unique_name",
                        partial(runner.create_with_unique_name, sleep_func=lambda _: None))
    assert runner.run_once(posting.base_dir) == "posted:301"
    assert [call.args[1]["name"] for call in runner.create_once.call_args_list] == ["示例", "示例1"]
    job = posting.next_copy_job()
    assert job["source_name"] == "示例1" and job["video_id"] == "v-1"
    assert job["source_id"] == "301" and job["target"] == 60 and job["stage"] == "qr"
    assert job["quota_project_id"] == "201" and job["project_id"] == "204"
    assert job["receipt_key"] is None
    assert posting.project_count(1, "201", date.today().isoformat()) == 1
    assert runner.write_posted.call_count == 1
    assert runner.write_posted.call_args.args[-1]["投稿成功数量"] == "1"
    assert "id=123" not in str(job)


def test_writeback_failure_only_rewrites_feishu_after_restart(posting):
    posting.set_copy_settings(1, enabled=True, count=23)
    runner.write_posted.side_effect = [TimeoutError("offline"), None]
    assert runner.run_once(posting.base_dir).startswith("retry:")
    job = posting.next_copy_job()
    assert job["source_id"] == "301" and job["receipt_key"]
    posting.set_copy_settings(1, enabled=False)
    assert runner.run_once(posting.base_dir) == "posted:301"
    assert runner.create_once.call_count == 1
    assert runner.search_materials.call_count == 1 and runner.choose_compatible_target.call_count == 1
    runner.choose_locked_target.assert_not_called()
    assert runner.write_posted.call_count == 2
    assert runner.write_posted.call_args_list[0].args[-1] == runner.write_posted.call_args_list[1].args[-1]
    assert len(posting.copy_jobs(1)) == 1 and posting.copy_jobs(1)[0]["receipt_key"] is None
    assert posting.project_count(1, "201", date.today().isoformat()) == 1


def test_definitive_rejection_never_starts_copying(posting):
    posting.set_copy_settings(1, enabled=True, count=23)
    runner.create_once.side_effect = CreateRejected("未通过")
    assert runner.run_once(posting.base_dir).startswith("retry:")
    assert not posting.copy_jobs(1) and not posting.next_copy_job()
    runner.write_posted.assert_not_called()


def test_unclear_original_does_not_post_again_or_create_children(posting):
    posting.set_copy_settings(1, enabled=True, count=23)
    runner.create_once.side_effect = CreateUncertain("未确认")
    for _ in range(2):
        assert runner.run_once(posting.base_dir).startswith("terminal:")
        assert not posting.next_copy_job()
    assert runner.create_once.call_count == 1
    runner.write_posted.assert_not_called()
    assert posting.copy_jobs(1)[0]["source_id"] is None


def test_worker_stop_interrupts_copy_loop_without_waiting_on_qr(posting, monkeypatch):
    import desktop_posting.worker as workers

    posting.set_copy_settings(1, enabled=True, count=23)
    assert runner.run_once(posting.base_dir) == "posted:301"
    checked_qr = Event()
    claimed = Event()
    api = Mock()

    def check(store, job, _api, stop):
        checked_qr.set()
        assert claimed.wait(3)
        stop.wait(3)
        return "stopped"

    def claim(*_args, deferred):
        assert isinstance(deferred, dict)
        claimed.set()
        assert checked_qr.wait(3)
        return "no_task"

    monkeypatch.setattr(workers, "CopyAPI", api)
    monkeypatch.setattr(workers, "run_once", claim)
    monkeypatch.setattr(workers, "check_copy_qr", check)
    monkeypatch.setattr(workers, "process_copy_batch", Mock(side_effect=AssertionError("QR still pending")))
    monkeypatch.setattr(workers, "get_logger", Mock())
    worker = workers.PostingWorker(posting.base_dir)
    worker.start()
    try:
        assert checked_qr.wait(5) and claimed.wait(5)
        first = worker.thread
        worker.start()
        assert worker.thread is first
    finally:
        worker.stop()
        worker.thread.join(5)
    assert not worker.thread.is_alive()
    api.assert_called_once_with(posting.base_dir, "101", "204")


def test_full_offline_post_to_qr_to_23_verified_copies(posting, monkeypatch):
    """Simulate only the wire for QR, quota, list and all original/child POSTs."""
    import desktop_posting.copy_api as client
    from desktop_posting.copy_service import process_copy_batch

    posted, rows, qr_calls = [], {}, []

    def response(data):
        return io.BytesIO(json.dumps({"code": 0, "data": data}).encode())

    def create(request, timeout):
        assert urlsplit(request.full_url).path == "/open_api/v3.0/promotion/create/"
        body = json.loads(request.data)
        assert body["advertiser_id"] == 101 and body["project_id"] == 204
        assert body["operation"] == "ENABLE"
        posted.append(deepcopy(body))
        pid = len(posted) + 300
        body.pop("operation")
        body.update(promotion_id=pid, promotion_name=body.pop("name"), opt_status="DISABLE",
                    status="DISABLED", status_second=["DISABLED"])
        if pid > 301:
            body["ad_download_status"] = "OFF"
        rows[pid] = body
        return response({"promotion_id": pid})

    def get(request, timeout):
        url = urlsplit(request.full_url)
        query = parse_qs(url.query)
        assert query["advertiser_id"] == ["101"]
        if url.path == "/open_api/v3.0/tools/ad_preview/qrcode_get/":
            assert query["promotion_id"] == ["301"]
            qr_calls.append(301)
            return response({"data": {
                "generate": "GENERATING" if len(qr_calls) == 1 else "GENERATED",
                "advertiser_id": 101, "promotion_id": 301, "id_type": "ID_TYPE_PROMOTION",
                "qrcode_msg_url": "https://preview.oceanengine.com/demo.png",
            }})
        if url.path == "/open_api/2/tools/quota/get/":
            return response({"sum_quota": 40, "used_quota": 0})
        assert url.path == "/open_api/v3.0/promotion/list/"
        filtering = json.loads(query["filtering"][0])
        assert filtering["project_id"] == 204 and int(query["page_size"][0]) == 20
        result = [rows[k] for k in filtering.get("ids", rows)]
        start = (int(query["page"][0]) - 1) * 20
        return response({"list": result[start:start + 20], "page_info": {"total_page": (len(result)+19)//20}})

    monkeypatch.setattr(client.urllib.request, "urlopen", get)
    monkeypatch.setattr(client.urllib.request, "build_opener", lambda *_: Mock(open=create))
    monkeypatch.setattr(client, "load_token", lambda _: {"access_token": "example", "advertiser_ids": [101]})
    monkeypatch.setattr(runner, "create_once", client.create_once)
    posting.set_copy_settings(1, enabled=True, count=23)
    assert runner.run_once(posting.base_dir) == "posted:301"
    for expected, count in (("qr", 0), ("batch", 10), ("batch", 20), ("done", 23)):
        with posting._copy_db() as db:
            db.execute("UPDATE copy_jobs SET due_at=0")
        job = posting.next_copy_job()
        api = client.CopyAPI(posting.base_dir, job["advertiser_id"], job["project_id"])
        assert process_copy_batch(posting, job, api, Event(), interval=0) == expected
        assert len(posted) == count + 1
        assert posting.copy_jobs(1)[0]["verified"] == count
    assert not posting.next_copy_job()
    assert qr_calls == [301, 301]
    assert runner.write_posted.call_count == 1 and runner.write_posted.call_args.args[-1]["投稿成功数量"] == "1"
    assert posting.project_count(1, "201", date.today().isoformat()) == 1
    assert [b["name"] for b in posted] == ["示例"] + [f"示例_{i}" for i in range(1, 24)]
    assert all(b["promotion_materials"] == posted[0]["promotion_materials"] for b in posted)
