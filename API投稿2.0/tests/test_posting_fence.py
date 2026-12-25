"""Two clean installations sharing just a simulated spreadsheet and ad endpoint."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date
from functools import partial
import io
import json
from threading import Barrier, Event, RLock, local
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock

import pytest

from desktop_posting import feishu_client, feishu_queue, queue_service, run_once as runner
from desktop_posting.models import ProjectRef
from desktop_posting.settings import AppSettings, load_settings, save_settings
from desktop_posting.storage import StateStore


class OfflinePlatform:
    def __init__(self):
        self.headers = [*feishu_queue.REQUIRED_HEADERS, *queue_service.RESULT_COLUMNS, "备注"]
        self.row = dict.fromkeys(self.headers, "")
        self.row.update({"书名": "样本", "标签": "标题", "启动页": "pages/longManuscript/longManuscript",
                         "程序链接": "id=123&work_id=123", "备注": "用户数据"})
        self.rows = [self.row]
        self.lock = RLock()
        self.attempts = []
        self.accepted = []
        self.update_count = 0
        self.fail_writes = 0
        self.lost_final_reply = False
        self.ignore_final_write = False
        self.ack_lost = False
        self.ack_outage = False
        self.preflight_lost = False
        self.no_match = False
        self.empty_reply = None
        self.timeout = False
        self.before_write = None
        self.after_read = None

    def sheet(self):
        with self.lock:
            return [self.headers.copy(), *[[row[h] for h in self.headers] for row in self.rows]]

    def field(self, ref):
        table, address = ref.split("!")
        cell, end = address.split(":")
        assert table == "demo" and cell == end and 2 <= int(cell[1:]) <= len(self.rows) + 1
        return self.headers[ord(cell[0]) - ord("A")]

    def target(self, ref):
        return self.rows[int(ref.split("!")[1].split(":")[0][1:]) - 2]

    @staticmethod
    def response(**kwargs):
        return io.BytesIO(json.dumps({"code": 0, **kwargs}).encode("utf-8"))

    def request(self, request, timeout):
        url = urlsplit(request.full_url)
        body = json.loads(request.data) if request.data else {}
        if url.path.endswith("/promotion/create/"):
            with self.lock:
                assert body["project_id"] == 204
                assert body["operation"] == "ENABLE"
                self.attempts.append(body["name"])
                if body["name"] in self.accepted:
                    return self.response(code=4100, message="单元名称重复")
                self.accepted.append(body["name"])
                if self.timeout:
                    raise TimeoutError("response lost")
                if self.empty_reply is not None:
                    return self.response(data=self.empty_reply)
                return self.response(data={"promotion_id": 300 + len(self.accepted)})
        assert url.hostname == "open.feishu.cn", url.path
        if url.path.endswith("/tenant_access_token/internal"):
            return self.response(tenant_access_token="offline", expire=7200)
        if url.path.endswith("/sheets/query"):
            return self.response(data={"sheets": [{"title": "Sheet1", "sheet_id": "demo"}]})
        if url.path.endswith("/values/demo!A1:BZ5000"):
            data = self.sheet()
            if self.after_read:
                self.after_read()
            return self.response(data={"valueRange": {"values": data}})
        if url.path.endswith("/values_batch_get"):
            ranges, = parse_qs(url.query)["ranges"]
            number = int(ranges.split("BZ")[-1])
            assert ranges == f"demo!A1:BZ1,demo!A{number}:BZ{number}"
            snapshot = self.sheet()
            return self.response(data={"valueRanges": [
                {"values": [row]} for row in (snapshot[0], snapshot[number - 1])
            ]})
        if url.path.endswith("/values_batch_update"):
            row = self.target(body["valueRanges"][0]["range"])
            assert all(self.target(item["range"]) is row for item in body["valueRanges"])
            updates = {self.field(item["range"]): item["values"][0][0] for item in body["valueRanges"]}
            assert not set(updates).intersection({"书名", "标签", "启动页", "程序链接", "备注"})
            if self.before_write:
                self.before_write(updates)
            with self.lock:
                if updates.get("投稿状态") == "已投稿":
                    self.update_count += 1
                    if self.fail_writes:
                        self.fail_writes -= 1
                        raise HTTPError("offline", 429, "Too Many Requests", {}, None)
                    if self.ignore_final_write:
                        return self.response(data={})
                row.update(updates)
                if self.lost_final_reply and updates.get("投稿状态") == "已投稿":
                    raise TimeoutError("successful write, reply lost")
                if self.preflight_lost and updates.get("失败原因") == feishu_queue.PREPARING:
                    raise TimeoutError("preflight write response lost")
            return self.response(data={})
        if url.path.endswith("/sheets/demo/replace"):
            condition = body["find_condition"]
            assert condition["match_entire_cell"] and not condition["search_by_regex"]
            field = self.field(condition["range"])
            row = self.target(condition["range"])
            assert field in {"领取批次号", "投稿状态"} and body["find"]
            new = body["replacement"]
            with self.lock:
                matches = []
                if not self.no_match and row[field] == body["find"]:
                    ack = new.startswith(feishu_queue.CONFIRMED_PREFIX)
                    if ack and self.ack_outage:
                        raise TimeoutError("shared receipt unavailable")
                    row[field] = new
                    if ack and self.ack_lost:
                        raise TimeoutError("receipt written but response lost")
                    matches = [condition["range"].split("!")[-1].split(":")[0]]
                return self.response(data={"replace_result": {"matched_cells": matches,
                                                               "rows_count": len(matches)}})
        if url.path.endswith("/style"):
            return self.response(data={})
        raise AssertionError(url.path)


@pytest.fixture
def desks(tmp_path, monkeypatch):
    platform = OfflinePlatform()
    pcs = [tmp_path / "office", tmp_path / "home"]
    for folder in pcs:
        save_settings(folder, AppSettings(submission_sheet_url="https://example.invalid/sheets/mock"))
        store = StateStore(folder)
        store.initialize()
        plan = store.create_plan("方案")
        store.set_state("active_plan_id", plan)
        store.add_plan_entry(plan, ProjectRef("101", "测试", "201", "计划_1"), 10)
    monkeypatch.setattr(runner, "refresh_if_needed", Mock(return_value={"access_token": "offline"}))
    project = {"project_id": 204, "name": "计划_4"}
    template = {"promotion_id": 300, "native_setting": {"aweme_id": "demo"}, "promotion_materials": {}}
    monkeypatch.setattr(runner, "choose_compatible_target",
                        lambda entries, *_a, **_k: (entries[0], project, template))
    monkeypatch.setattr(runner, "choose_locked_target", lambda *_a, **_k: (project, template))
    monkeypatch.setattr(runner, "search_materials", Mock(return_value=[
        {"filename": "样本.mp4", "video_id": "v-1", "video_cover_id": "cover-1"},
    ]))
    monkeypatch.setattr(runner, "create_with_unique_name", partial(runner.create_with_unique_name,
                                                                sleep_func=lambda _: None))
    monkeypatch.setattr(feishu_client.urllib.request, "urlopen", platform.request)
    monkeypatch.setattr(feishu_client.urllib.request, "build_opener",
                        lambda *_: Mock(open=platform.request))
    monkeypatch.setattr(feishu_client.time, "sleep", lambda _: None)
    return platform, *pcs


@pytest.fixture
def upload_desks(desks, monkeypatch):
    # The mock stores fields by name. Keep its 书名 as E and supply a distinct A on every read.
    api, *_ = desks
    api.headers.insert(4, "书名")
    read = api.sheet

    def sheet():
        snapshot = read()
        for row in snapshot[1:]:
            row[0] = "原始书名"
        return snapshot

    monkeypatch.setattr(api, "sheet", sheet)
    return desks


def test_upload_sheet_skips_empty_e_and_posts_only_the_ready_row(upload_desks):
    api, a, b = upload_desks
    waiting = {**api.row, "书名": ""}
    before = waiting.copy()
    api.rows.insert(0, waiting)
    assert runner.run_once(a, book_name="原始书名") == "no_task"
    assert runner.run_once(a) == "posted:301"
    assert runner.search_materials.call_args.args[-1] == "样本"
    assert api.attempts == ["样本"] and api.row["投稿状态"] == "已投稿"
    assert runner.run_once(b) == "no_task"
    assert waiting == before


def test_upload_sheet_waits_for_e_and_rechecks_it_before_posting(upload_desks):
    api, a, _ = upload_desks
    api.row["书名"] = None
    assert runner.run_once(a) == "no_task"
    runner.search_materials.assert_not_called()
    assert not api.row["领取批次号"]

    def clear_e(*_args):
        api.row["书名"] = ""
        return runner.search_materials.return_value

    api.row["书名"] = "样本"
    runner.search_materials.side_effect = clear_e
    assert runner.run_once(a).startswith("claim_lost:")
    assert api.attempts == [] and api.update_count == 0
    assert StateStore(a).project_count(1, "201", date.today().isoformat()) == 0


def test_upload_sheet_recovers_receipt_by_e_without_reposting(upload_desks):
    api, a, b = upload_desks
    api.fail_writes = 3
    assert runner.run_once(a).startswith("retry:")
    api.row["书名"] = ""
    assert runner.run_once(b) == "no_task"
    api.row["书名"] = "样本"
    assert runner.run_once(b) == "posted:301"
    assert api.attempts == ["样本"] and api.row["投稿状态"] == "已投稿"


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("takeover", [False, True])
def test_accepted_once_even_after_429_restart_or_other_pc(desks, enabled, takeover):
    api, a, b = desks
    for pc in [a, b]:
        StateStore(pc).set_copy_settings(1, enabled=enabled, count=60)
    api.fail_writes = 3
    assert runner.run_once(a).startswith("retry:")
    assert api.update_count == 3
    assert api.row["投稿状态"].startswith(feishu_queue.CONFIRMED_PREFIX)
    assert api.row["领取过期时间"] == ""
    assert runner.run_once(b if takeover else a) == "posted:301"
    assert api.row["投稿状态"] == "已投稿" and api.row["投稿成功数量"] == "1"
    assert runner.run_once(a) == runner.run_once(b) == "no_task"
    assert api.accepted == api.attempts == ["样本"]
    assert api.row["备注"] == "用户数据"
    assert len(StateStore(a).copy_jobs(1)) == int(enabled)
    assert not StateStore(a).unwritten_originals()
    if enabled:
        assert StateStore(a).copy_jobs(1)[0]["receipt_key"] is None
    assert StateStore(b).copy_jobs(1) == []
    assert sum(StateStore(pc).project_count(1, "201", date.today().isoformat()) for pc in (a, b)) == 1


def test_failed_write_does_not_block_later_rows_and_is_recovered_without_reposting(desks):
    api, a, _ = desks
    next_row = {**api.row, "书名": "第二本"}
    api.rows.append(next_row)
    runner.search_materials.return_value.append({
        "filename": "第二本.mp4", "video_id": "v-2", "video_cover_id": "cover-2",
    })
    deferred = {}
    api.fail_writes = 3
    assert runner.run_once(a, deferred=deferred).startswith("retry:")
    assert len(deferred) == 1
    assert runner.run_once(a, deferred=deferred) == "posted:302"
    assert next_row["投稿状态"] == "已投稿" and api.row["投稿状态"].startswith(feishu_queue.CONFIRMED_PREFIX)
    assert runner.run_once(a, deferred=deferred) == "no_task"
    deferred[next(iter(deferred))] = 0
    assert runner.run_once(a, deferred=deferred) == "posted:301"
    assert api.attempts == ["样本", "第二本"] and not deferred
    assert all(row["投稿成功数量"] == "1" for row in api.rows)
    assert StateStore(a).project_count(1, "201", date.today().isoformat()) == 2


@pytest.mark.parametrize("change", ["书名", "领取批次号", "投稿成功数量", "投稿时间"])
def test_unrelated_completion_cannot_clear_local_receipt(desks, change):
    api, a, b = desks
    api.fail_writes = 3
    assert runner.run_once(a).startswith("retry:")
    assert runner.run_once(b) == "posted:301"
    saved = api.row[change]
    api.row[change] = "已更改"
    assert runner.run_once(a) == "no_task" and StateStore(a).unwritten_originals()
    api.row[change] = saved
    assert runner.run_once(a) == "no_task" and not StateStore(a).unwritten_originals()
    assert api.attempts == ["样本"]


@pytest.mark.parametrize("enabled", [False, True])
def test_lost_ack_only_original_pc_recovers_local_receipt(desks, enabled):
    api, a, b = desks
    StateStore(a).set_copy_settings(1, enabled=enabled, count=60)
    api.ack_outage = True
    assert runner.run_once(a).startswith("retry:")
    api.ack_outage = False
    assert api.row["领取批次号"].startswith(feishu_queue.SENDING_PREFIX)
    assert runner.run_once(b) == "no_task"
    assert runner.run_once(a) == "posted:301"
    assert api.attempts == ["样本"] and api.update_count == 1


def test_lost_response_to_shared_ack_can_be_repaired_on_another_pc(desks):
    api, a, b = desks
    api.ack_lost = True
    assert runner.run_once(a).startswith("retry:")
    assert runner.run_once(b) == "posted:301"
    assert api.attempts == ["样本"]


def test_confirmed_result_is_read_back_after_lost_final_response(desks):
    api, a, b = desks
    api.lost_final_reply = True
    assert runner.run_once(a) == "posted:301"
    assert api.update_count == 1 and api.attempts == ["样本"]
    assert runner.run_once(b) == "no_task"


def test_unchanged_row_with_successful_http_response_is_not_reported_as_posted(desks):
    api, a, b = desks
    api.ignore_final_write = True
    assert runner.run_once(a).startswith("retry:")
    assert api.row["投稿状态"].startswith(feishu_queue.CONFIRMED_PREFIX)
    api.ignore_final_write = False
    assert runner.run_once(b) == "posted:301"
    assert api.attempts == ["样本"]


def test_user_edit_between_failed_writes_is_not_overwritten(desks):
    api, a, b = desks
    api.fail_writes = 1

    def change_book(updates):
        if updates.get("投稿状态") == "已投稿":
            api.row["书名"] = "已更换"

    api.before_write = change_book
    assert runner.run_once(a).startswith("retry:")
    assert api.update_count == 1 and api.row["书名"] == "已更换"
    assert runner.run_once(b) == "no_task" and api.attempts == ["样本"]


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("invalid", [None, "", " ", False, 0, "0", -1, 1.5, "٣", "123xyz", "0" * 40])
def test_ambiguous_id_never_posts_or_creates_children(desks, enabled, invalid):
    api, a, b = desks
    StateStore(a).set_copy_settings(1, enabled=enabled, count=60)
    api.empty_reply = {} if invalid is None else {"promotion_id": invalid}
    assert runner.run_once(a).startswith("terminal:")
    assert api.row["投稿状态"] == feishu_queue.REVIEW and api.row["投稿成功数量"] == ""
    assert not StateStore(a).next_copy_job()
    assert runner.run_once(a) == runner.run_once(b) == "no_task"
    assert api.update_count == 0 and api.attempts == ["样本"]


def test_timeout_after_create_no_retry_on_either_pc(desks):
    api, a, b = desks
    api.timeout = True
    assert runner.run_once(a).startswith("terminal:")
    api.row["领取过期时间"] = "2000-01-01 00:00:00"
    assert runner.run_once(b) == runner.run_once(a) == "no_task"
    assert api.accepted == api.attempts == ["样本"] and not api.update_count


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("overlap", ["read", "write"])
def test_two_real_loops_racing_for_the_same_row(desks, enabled, overlap):
    api, a, b = desks
    for pc in (a, b):
        StateStore(pc).set_copy_settings(1, enabled=enabled, count=60)
    rendezvous = Barrier(2, timeout=10)
    if overlap == "read":
        api.after_read = lambda: rendezvous.wait()
    else:
        def both_ready(updates):
            if updates.get("领取批次号", "").startswith("init."):
                assert list(updates) == ["领取批次号"]
                rendezvous.wait()
        api.before_write = both_ready
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(runner.run_once, (a, b)))
    api.after_read = api.before_write = None
    assert "posted:301" in results
    assert api.accepted == api.attempts == ["样本"]
    assert sum(len(StateStore(pc).copy_jobs(1)) for pc in (a, b)) == int(enabled)
    assert sum(StateStore(pc).project_count(1, "201", date.today().isoformat()) for pc in (a, b)) == 1
    assert api.row["投稿状态"] == "已投稿" and api.row["投稿成功数量"] == "1"


@pytest.mark.parametrize("loss", ["other", "edit", "posted", "expired", "conditional", "outage"])
def test_do_not_send_if_row_or_claim_changed_during_material_search(desks, loss):
    api, a, b = desks
    def modify(*_args):
        if loss == "other":
            api.row["领取批次号"] = "other-pc"
        elif loss == "edit":
            api.row["程序链接"] = "id=456"
        elif loss == "posted":
            api.row["投稿状态"] = "已投稿"
        elif loss == "expired":
            api.row["领取过期时间"] = "2000-01-01 00:00:00"
        elif loss == "conditional":
            api.no_match = True
        else:
            api.preflight_lost = True
        return [{"filename": "样本.mp4", "video_id": "v-1", "video_cover_id": "cover-1"}]
    runner.search_materials.side_effect = modify
    runner.run_once(a)
    assert api.attempts == [] and api.update_count == 0
    if loss in ("conditional", "outage"):
        assert runner.run_once(b) == "no_task"
    if loss == "other":
        assert api.row["领取批次号"] == "other-pc"
    if loss == "posted":
        assert api.row["投稿状态"] == "已投稿"


def test_real_duplicate_name_remains_retryable_within_owned_creation(desks):
    api, a, _ = desks
    api.accepted.append("样本")
    assert runner.run_once(a) == "posted:302"
    assert api.attempts == ["样本", "样本1"]
    assert api.update_count == 1


def test_tampered_recovery_cannot_affect_new_content(desks):
    api, a, b = desks
    api.fail_writes = 3
    assert runner.run_once(a).startswith("retry:")
    api.row["标签"] = "已修改"
    assert runner.run_once(b) == runner.run_once(a) == "no_task"
    assert api.update_count == 3 and api.attempts == ["样本"]


def test_missing_writeback_column_is_rejected_before_claim(desks):
    api, a, _ = desks
    api.headers.remove("投稿时间")
    with pytest.raises(RuntimeError, match="投稿时间"):
        runner.run_once(a)
    assert not api.attempts and not api.row["领取批次号"]


@pytest.mark.parametrize("late_part", ["probe", "metadata"])
@pytest.mark.parametrize("module,pause_at", [
    (runner, "search_materials"), (queue_service, "_transition"), (queue_service, "_owned"),
    (queue_service, "update_row"), (queue_service, "check_submission"),
    (runner, "check_submission"), (runner, "create_once"),
])
def test_late_initial_lease_cannot_double_charge_or_erase_result(desks, monkeypatch, late_part, module, pause_at):
    api, a, b = desks
    staged, sending, delivered = Event(), Event(), Event()
    pc = local()
    original = getattr(module, pause_at)
    for folder in (a, b):
        StateStore(folder).set_copy_settings(1, enabled=True, count=60)

    def before_write(changes):
        first = changes.get("领取批次号", "").startswith("init.")
        metadata = changes.get("领取状态") == "已领取"
        if pc.side == "late" and (first if late_part == "probe" else metadata):
            staged.set()
            assert sending.wait(8)

    def delayed(*args, **kwargs):
        if (pc.side == "owner" and not sending.is_set()
                and (pause_at != "_transition" or args[-1].startswith(feishu_queue.SENDING_PREFIX))
                and (pause_at != "_owned" or args[1]["claim"]["领取批次号"].startswith(feishu_queue.SENDING_PREFIX))
                and (pause_at != "update_row" or "投稿状态" in args[-1])):
            sending.set()
            assert delivered.wait(8)
        return original(*args, **kwargs)

    def run(folder, side):
        pc.side = side
        try:
            return runner.run_once(folder)
        finally:
            if side == "late":
                delivered.set()

    api.before_write = before_write
    monkeypatch.setattr(module, pause_at, delayed)
    with ThreadPoolExecutor(max_workers=2) as pool:
        stale = pool.submit(run, b, "late")
        assert staged.wait(8)
        winner = pool.submit(run, a, "owner")
        assert winner.result() == "posted:301"
        assert stale.result() == "no_task"
    assert sending.is_set() and delivered.is_set()
    assert runner.run_once(a) == runner.run_once(b) == "no_task"
    assert api.attempts == ["样本"]
    assert len(StateStore(a).copy_jobs(1)) == 1 and not StateStore(b).copy_jobs(1)
    assert sum(StateStore(pc).project_count(1, "201", date.today().isoformat()) for pc in (a, b)) == 1
    assert api.row["投稿状态"] == "已投稿" and api.row["投稿成功数量"] == "1"
    assert api.row["领取电脑"] == feishu_queue.socket.gethostname()
    assert api.row["领取过期时间"] == ""


def test_single_row_read_may_omit_blank_columns_on_the_right(desks, monkeypatch):
    api, a, _ = desks
    read = queue_service.read_task_row

    def padded(*args):
        headers, row = read(*args)
        return headers + [None, ""], row

    monkeypatch.setattr(queue_service, "read_task_row", padded)
    assert runner.run_once(a) == "posted:301" and api.attempts == ["样本"]


def test_older_copy_receipt_repaired_without_importing_jobs_on_second_pc(desks):
    api, a, b = desks
    settings = load_settings(a)
    task = {"sheet_id": "demo", "row_number": 2, "values": api.row}
    key = queue_service.receipt_key(settings, task)
    old = StateStore(a)
    old.set_copy_settings(1, enabled=True, count=60)
    job = old.begin_copy_source(key, 1, "201", "101", {"project_id": "204", "name": "计划_4"},
                                "样本", "v-1", 60)
    old.accept_copy_source(job, "300", "样本", "2026-12-11 12:13:14")
    api.row.update({"领取状态": "等待重试", "领取过期时间": "2000-01-01 00:00:00",
                    "失败原因": feishu_queue.LEGACY_PENDING})
    assert runner.run_once(b) == "no_task"
    assert runner.run_once(a) == "posted:300"
    assert runner.run_once(b) == "no_task"
    assert not api.attempts and api.row["投稿时间"] == "2026-12-11 12:13:14"
    assert not old.pending_copy_receipt(key)
    assert len(old.copy_jobs(1)) == 1 and StateStore(b).copy_jobs(1) == []


def test_expired_lease_and_same_plan_material_retry_charge_once(desks):
    api, a, _ = desks
    api.row.update({"领取状态": "已领取", "领取过期时间": "2000-01-01 00:00:00",
                    "领取批次号": "legacy"})
    material = runner.search_materials.return_value
    runner.search_materials.return_value = []
    assert runner.run_once(a).startswith("retry:")
    assert api.row["领取状态"] == "等待重试" and not api.attempts
    assert StateStore(a).project_count(1, "201", date.today().isoformat()) == 1
    api.row["领取过期时间"] = "2000-01-01 00:00:00"
    runner.search_materials.return_value = material
    assert runner.run_once(a) == "posted:301"
    assert StateStore(a).project_count(1, "201", date.today().isoformat()) == 1
    assert api.attempts == ["样本"]


def test_definitive_rejection_releases_only_its_own_claim(desks, monkeypatch):
    from desktop_posting.copy_api import CreateRejected
    api, a, _ = desks
    StateStore(a).set_copy_settings(1, enabled=True, count=60)
    with monkeypatch.context() as m:
        m.setattr(runner, "create_once", Mock(side_effect=CreateRejected("配额不足")))
        assert runner.run_once(a).startswith("retry:")
    assert api.row["领取状态"] == "等待重试" and api.row["投稿状态"] == ""
    assert not StateStore(a).copy_jobs(1)
    api.row["领取过期时间"] = "2000-01-01 00:00:00"
    assert runner.run_once(a) == "posted:301"
    assert len(StateStore(a).copy_jobs(1)) == 1
