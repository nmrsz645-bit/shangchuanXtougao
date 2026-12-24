"""Pure offline fixtures. Do not import operator tokens or use a real advertiser."""

from copy import deepcopy
from datetime import date, datetime
from threading import Event

import pytest

from desktop_posting.copy_api import CreateRejected, CreateUncertain, copy_fingerprint
from desktop_posting.copy_service import CHINA, check_copy_qr, process_copy_batch
from desktop_posting.copy_store import copy_count
from desktop_posting.models import ProjectRef
from desktop_posting.storage import StateStore


@pytest.fixture
def store(tmp_path):
    db = StateStore(tmp_path)
    db.initialize()
    plan_id = db.create_plan("复制测试")
    db.set_state("active_plan_id", plan_id)
    db.add_plan_entry(plan_id, ProjectRef("101", "测试", "201", "计划_1"), 10)
    db.set_copy_settings(plan_id, enabled=True, count=60)
    return db


def enqueue(store, target=60, name="书名1", source_id="301"):
    job = store.begin_copy_source("row" + source_id, 1, "201", "101",
                                  {"project_id": "204", "name": "计划_4"}, name, "v-1", target)
    store.accept_copy_source(job, source_id, name, "2026-12-20 11:00:00")
    store.finish_copy_receipt(job)
    return job


def source():
    return {
        "advertiser_id": 101, "project_id": 204, "promotion_id": 301, "promotion_name": "书名1",
        "opt_status": "DISABLE", "status": "DISABLED", "status_second": ["DISABLED"],
        "native_setting": {"aweme_id": "creator-1", "is_feed_and_fav_see": "ON", "nick_name": "read-only"},
        "source": "测试来源", "ad_download_status": None,
        "promotion_materials": {
            "video_material_list": [{
                "video_id": "v-1", "video_cover_id": "cover-1", "image_mode": "VERTICAL",
                "video_hp_visibility": "ALWAYS_VISIBLE", "material_id": "read-only",
                "material_status": "MATERIAL_STATUS_PROMOTION_DISABLE",
            }],
            "title_material_list": [{"title": "标签", "material_id": "read-only"}],
            "product_info": {"selling_points": ["甲", "乙"], "titles": ["标题"], "echo_titles": ["忽略"]},
            "call_to_action_buttons": ["了解详情", "查看详情"],
            "external_url_material_list": ["https://example.invalid/backup"],
            "mini_program_info": {"app_id": "demo", "params": "id=123", "start_path": "pages/a", "url": "test"},
        }
    }


class Platform:
    def __init__(self):
        self.rows = {"301": source()}
        self.ready = True
        self.qr_calls = []
        self.posts = []
        self.capacity = 100
        self.after_create = None
        self.error = None

    def get(self, pid):
        return deepcopy(self.rows.get(str(pid)))

    def all(self):
        return list(self.rows.values())

    def remaining(self):
        return self.capacity

    def qr_ready(self, source_id):
        self.qr_calls.append(source_id)
        return self.ready

    def create(self, body):
        self.posts.append(deepcopy(body))
        if self.error:
            raise self.error
        pid = str(400 + len(self.posts))
        item = self.rows[pid] = deepcopy(body)
        item["promotion_name"] = item.pop("name")
        item.update(promotion_id=int(pid), opt_status="DISABLE", status="DISABLED",
                    promotion_create_time=datetime.now(CHINA).strftime("%Y-%m-%d %H:%M:%S"))
        del item["operation"]
        item.setdefault("ad_download_status", "OFF")
        item["promotion_materials"]["product_info"]["selling_points"].reverse()
        item["promotion_materials"]["call_to_action_buttons"].reverse()
        if self.after_create:
            self.after_create(item)
        return pid


def advance(store, platform, stop=None):
    job = store.next_copy_job()
    assert job is not None
    return process_copy_batch(store, job, platform, stop or Event(), interval=0)


def due(store):
    with store._copy_db() as db:
        db.execute("UPDATE copy_jobs SET due_at=0")


@pytest.fixture
def clock(monkeypatch):
    # Override only SQLite's zero-argument clock on this test's connections.
    # No sleeps, no changes to the computer clock or real operator data.
    now = [1_800_000_000]
    connect = StateStore._connect

    def with_clock(self):
        db = connect(self)
        db.create_function("unixepoch", 0, lambda: now[0])
        return db

    monkeypatch.setattr(StateStore, "_connect", with_clock)
    return now


def test_qr_timeout_skips_and_picks_next_immediately(store, clock, tmp_path):
    old = enqueue(store, 60)
    api = Platform()
    api.ready = False
    assert store.next_copy_job()["qr_deadline_at"] == clock[0] + 600
    assert advance(store, api) == "qr"
    clock[0] += 590
    assert advance(store, api) == "qr"  # retry would normally fall after cutoff
    enqueue(store, 1, "后续单元", "302")
    api.rows["302"] = dict(source(), promotion_id=302, promotion_name="后续单元")
    clock[0] += 10
    api.ready = True
    assert advance(store, api) == "done"
    assert api.qr_calls == ["301", "301", "302"]
    assert [p["name"] for p in api.posts] == ["后续单元_1"]
    old_job = next(j for j in store.copy_jobs(1) if j["id"] == old)
    assert old_job["stage"] == "skipped" and old_job["verified"] == 0
    assert "10 分钟" in old_job["note"] and "跳过" in old_job["note"]
    reopened = StateStore(tmp_path)
    reopened.initialize()
    reopened.set_copy_paused(old, False)
    reopened.set_copy_stage(old, "ready", "stale update")
    assert not reopened.record_copy_qr(old, copy_fingerprint(source()))
    assert not reopened.next_copy_job()


def test_ready_at_599_seconds_exempt_from_qr_timeout_even_if_quota_full(store, clock):
    enqueue(store, 1)
    api = Platform()
    api.capacity = 0
    clock[0] += 599
    assert advance(store, api) == "quota"
    clock[0] += 1200
    api.capacity = 1
    assert advance(store, api) == "done"
    assert api.qr_calls == ["301"] and len(api.posts) == 1


def test_final_poll_not_scheduled_past_ten_minutes(store, clock):
    job_id = enqueue(store, 1)
    api = Platform()
    start = clock[0]
    for age in (590, 597, 598, 599):
        clock[0] = start + age
        api.ready = age == 599
        job = store.next_copy_job(qr_only=True)
        assert job["id"] == job_id and job["qr_deadline_at"] == start + 600
        assert check_copy_qr(store, job, api, Event()) == ("ready" if api.ready else "qr")
    clock[0] += 500
    assert not api.posts and advance(store, api) == "done"
    assert len(api.posts) == 1 and len(api.qr_calls) == 4


def test_invalid_child_receipt_never_counted_or_immediately_retried(store):
    enqueue(store, 2)
    api = Platform()
    calls = []
    api.create = lambda body: calls.append(body) or "0"
    assert advance(store, api) == "checking"
    due(store)
    assert advance(store, api) == "checking"
    assert store.copy_jobs(1)[0]["verified"] == 0 and len(calls) == 1


def test_late_qr_response_cannot_start_paid_copies(store, clock):
    enqueue(store, 10)
    api = Platform()
    clock[0] += 599

    def late(_):
        clock[0] += 1
        return True

    api.qr_ready = late
    assert advance(store, api) == "skipped"
    assert not store.next_copy_job() and not api.posts
    assert store.copy_jobs(1)[0]["stage"] == "skipped"


def test_waiting_clock_survives_offline_restart_and_config_toggle(store, clock, tmp_path):
    job_id = enqueue(store, 60)
    store.set_copy_settings(1, enabled=False)
    store.set_copy_paused(job_id, True)
    clock[0] += 601
    reopened = StateStore(tmp_path)
    reopened.initialize()
    assert reopened.copy_settings(1) == (False, 60)
    reopened.set_copy_settings(1, enabled=True, count=60)
    reopened.set_copy_paused(job_id, False)
    assert not reopened.next_copy_job()
    assert reopened.copy_jobs(1)[0]["stage"] == "skipped"


def test_switch_off_with_job_already_fetched_no_requests(store, monkeypatch):
    enqueue(store)
    job = store.next_copy_job()
    api = Platform()
    monkeypatch.setattr(api, "get", lambda _: pytest.fail("no remote lookup with switch off"))
    store.set_copy_settings(1, enabled=False)
    assert process_copy_batch(store, job, api, Event(), 0) == "paused"
    assert not api.posts and not api.qr_calls and not store.next_copy_job()


def test_turn_off_during_qr_query(store):
    enqueue(store, 1)
    api = Platform()

    def disable(_):
        store.set_copy_settings(1, enabled=False)
        return True

    api.qr_ready = disable
    assert advance(store, api) == "paused"
    assert not api.posts and not store.next_copy_job()


def test_thirty_early_codes_survive_a_writer_busy_past_all_deadlines(store, clock, tmp_path):
    api = Platform()
    for i in range(30):
        name, sid = f"书{i}", str(901 + i)
        enqueue(store, 60, name, sid)
        api.rows[sid] = dict(source(), promotion_id=int(sid), promotion_name=name)
        clock[0] += 3
    assert store.next_copy_job(qr_only=False) is None
    clock[0] += 210
    for _ in range(30):
        job = store.next_copy_job(qr_only=True)
        assert check_copy_qr(store, job, api, Event()) == "ready"
        clock[0] += 1
    assert not api.posts and len(set(api.qr_calls)) == 30
    assert store.next_copy_job(qr_only=True) is None
    clock[0] += 1800
    reopened = StateStore(tmp_path)
    reopened.initialize()
    assert all(j["stage"] == "ready" and j["fingerprint"] for j in reopened.copy_jobs(1))
    job = reopened.next_copy_job(qr_only=False)
    assert process_copy_batch(reopened, job, api, Event(), 0) == "batch"
    assert len(api.posts) == 10 and len(api.qr_calls) == 30


def test_blocked_post_cannot_block_other_qr_check(store, tmp_path, monkeypatch):
    from unittest.mock import Mock
    from desktop_posting import worker as workers

    api = Platform()
    enqueue(store, 1)
    assert check_copy_qr(store, store.next_copy_job(qr_only=True), api, Event()) == "ready"
    enqueue(store, 1, "下一个", "302")
    api.rows["302"] = dict(source(), promotion_id=302, promotion_name="下一个")
    sending, checked, release = Event(), Event(), Event()
    errors = []

    def hold_request(_):
        sending.set()
        if not release.wait(6):
            errors.append("blocked writer timed out")

    original_check = workers.check_copy_qr

    def wait_for_writer(*args):
        if not sending.wait(5):
            errors.append("paid worker did not start")
        result = original_check(*args)
        if result == "ready":
            checked.set()
        return result

    api.after_create = hold_request
    monkeypatch.setattr(workers, "CopyAPI", Mock(return_value=api))
    monkeypatch.setattr(workers, "run_once", Mock(return_value="no_task"))
    monkeypatch.setattr(workers, "check_copy_qr", wait_for_writer)
    monkeypatch.setattr(workers, "get_logger", Mock())
    worker = workers.PostingWorker(tmp_path)
    worker.start()
    try:
        assert checked.wait(5)
        assert store.next_copy_job(qr_only=True) is None
        assert len(api.posts) == 1 and api.qr_calls == ["301", "302"]
    finally:
        worker.stop()
        release.set()
        worker.thread.join(5)
    assert not worker.thread.is_alive() and not errors
    assert not worker.logger.warning.called


def test_migrate_previous_development_queue_uses_original_time(tmp_path):
    from desktop_posting.copy_store import COPY_SCHEMA
    import sqlite3

    db = StateStore(tmp_path)
    db.db_path.parent.mkdir(parents=True, exist_ok=True)
    original_time = "2026-01-05 09:00:00"
    with sqlite3.connect(db.db_path) as old:
        old.executescript(COPY_SCHEMA.replace("qr_deadline_at INTEGER NOT NULL DEFAULT 0,", ""))
        old.execute("""
            INSERT INTO copy_jobs(plan_id,quota_project_id,advertiser_id,project_id,project_name,source_id,
                                  source_name,video_id,target,posted_at,stage)
            VALUES(1,'201','101','204','计划_4','301','书名1','v-1',60,?,'qr')
        """, (original_time,))
    old.close()
    db.initialize()
    job = db.copy_jobs(1)[0]
    assert job["qr_deadline_at"] == int(datetime.fromisoformat(original_time).timestamp()) + 600
    assert job["stage"] == "skipped"


def test_disable_after_reservation_before_create_preserves_progress(store, monkeypatch):
    enqueue(store, 1)
    api = Platform()
    reserve = store.reserve_copy_item

    def disable(*args):
        assert reserve(*args)
        store.set_copy_settings(1, enabled=False)
        return True

    monkeypatch.setattr(store, "reserve_copy_item", disable)
    assert advance(store, api) == "paused"
    assert not api.posts and not store.pending_copy_item(1)
    monkeypatch.setattr(store, "reserve_copy_item", reserve)
    store.set_copy_settings(1, enabled=True, count=1)
    assert advance(store, api) == "done"
    assert len(api.posts) == 1


@pytest.mark.parametrize("target,ends", [
    (1, [1]), (10, [10]), (11, [10, 11]), (23, [10, 20, 23]), (60, [10, 20, 30, 40, 50, 60]),
])
def test_every_batch_and_paused_source_with_manual_copies(store, target, ends):
    enqueue(store, target)
    platform = Platform()
    for index in range(1, 11):
        platform.rows[str(310 + index)] = dict(source(), promotion_id=310 + index, promotion_name=f"书名1_{index}")
    for end in ends:
        due(store)
        assert advance(store, platform) == ("done" if end == target else "batch")
        assert len(platform.posts) == end == store.copy_jobs(1)[0]["verified"]
    assert not store.next_copy_job()
    assert platform.qr_calls == ["301"]  # No children become copy sources.
    assert len(store.copy_jobs(1)) == 1
    assert store.project_count(1, "201", date.today().isoformat()) == 0
    assert platform.rows["301"] == source()
    for index, post in enumerate(platform.posts, start=11):
        assert post["name"] == f"书名1_{index}"
        assert post["advertiser_id"] == 101 and post["project_id"] == 204
        assert post["operation"] == "ENABLE"
        assert "ad_download_status" not in post
        assert "promotion_id" not in post and "status" not in post
        assert post["native_setting"] == {"aweme_id": "creator-1", "is_feed_and_fav_see": "ON"}
        materials = post["promotion_materials"]
        assert materials["title_material_list"] == [{"title": "标签"}]
        assert materials["video_material_list"] == [{
            "video_id": "v-1", "video_cover_id": "cover-1", "image_mode": "VERTICAL",
            "video_hp_visibility": "ALWAYS_VISIBLE",
        }]
        for key in ("mini_program_info", "external_url_material_list", "call_to_action_buttons"):
            assert materials[key] == source()["promotion_materials"][key]


def test_qr_for_first_original_does_not_block_second(store):
    enqueue(store, 1)
    enqueue(store, 2, "其他", "302")
    platform = Platform()
    platform.rows["302"] = dict(source(), promotion_id=302, promotion_name="其他")
    platform.ready = False
    assert advance(store, platform) == "qr"
    assert not platform.posts
    platform.ready = True
    assert advance(store, platform) == "done"
    due(store)
    assert advance(store, platform) == "done"
    assert [x["name"] for x in platform.posts] == ["其他_1", "其他_2", "书名1_1"]
    assert platform.qr_calls == ["301", "302", "301"]


def test_restart_at_23_then_finish_same_batch_and_target(store, tmp_path):
    enqueue(store)
    platform = Platform()
    for _ in range(2):
        assert advance(store, platform) == "batch"
        due(store)
    platform.capacity = 3
    assert advance(store, platform) == "quota"
    assert len(platform.posts) == 23
    store = StateStore(tmp_path)
    store.initialize()
    store.set_copy_settings(1, enabled=True, count=2)
    platform.capacity = 0
    due(store)
    assert advance(store, platform) == "quota"
    assert len(platform.posts) == 23
    platform.capacity = 40
    for end in (30, 40, 50, 60):
        due(store)
        advance(store, platform)
        assert len(platform.posts) == end
    assert len({p["name"] for p in platform.posts}) == 60
    assert platform.qr_calls == ["301"]


def test_stop_and_plan_changes_prevent_further_posts(store):
    job = enqueue(store, 6)
    platform = Platform()
    stop = Event()
    platform.after_create = lambda _: stop.set()
    assert advance(store, platform, stop) == "stopped"
    assert len(platform.posts) == 1
    platform.after_create = lambda _: store.set_copy_settings(1, enabled=False)
    assert advance(store, platform) == "paused"
    assert len(platform.posts) == 2 and not store.next_copy_job()
    store.set_copy_settings(1, enabled=True, count=60)
    store.set_copy_paused(job, True)
    assert not store.next_copy_job()
    store.set_copy_paused(job, False)
    store.set_state("active_plan_id", store.create_plan("其他"))
    assert not store.next_copy_job()
    store.set_state("active_plan_id", 1)
    platform.after_create = None
    assert advance(store, platform) == "done"
    assert len(platform.posts) == 6


def test_project_removed_before_post_and_no_switch_to_newer_suffix(store):
    enqueue(store, 1)
    platform = Platform()
    job = store.next_copy_job()
    store.delete_entry(store.list_plan_entries(1)[0][0])
    store.add_plan_entry(1, ProjectRef("101", "测试", "205", "计划_5"), 10)
    assert not store.next_copy_job()
    assert process_copy_batch(store, job, platform, Event(), 0) == "paused"
    assert not platform.posts


@pytest.mark.parametrize("field,value", [
    ("project_id", 205), ("advertiser_id", 102), ("promotion_id", 302),
    ("promotion_name", "其他"), ("status", "AUDIT_DENY"), ("status", "DELETE"),
])
def test_bad_source_never_copied(store, field, value):
    enqueue(store)
    platform = Platform()
    platform.rows["301"][field] = value
    assert advance(store, platform) in ("changed", "denied")
    assert not platform.posts and not store.next_copy_job()


def test_changed_video_or_changed_settings_between_batches_block(store):
    enqueue(store, 23)
    platform = Platform()
    assert advance(store, platform) == "batch"
    due(store)
    platform.rows["301"]["promotion_materials"]["mini_program_info"]["params"] = "changed"
    assert advance(store, platform) == "changed"
    assert len(platform.posts) == 10 and not store.next_copy_job()


def test_timed_out_after_success_gets_reconciled_once_on_restart(store, tmp_path):
    enqueue(store, 3)
    platform = Platform()

    def lost_receipt(_):
        raise TimeoutError("sensitive-response")

    platform.after_create = lost_receipt
    assert advance(store, platform) == "checking"
    assert len(platform.posts) == 1
    assert "sensitive-response" not in str(store.copy_jobs(1))
    store = StateStore(tmp_path)
    store.initialize()
    due(store)
    platform.after_create = None
    assert advance(store, platform) == "done"
    assert len(platform.posts) == 3


def test_uncertain_never_resubmits_or_counts_stale_names(store):
    enqueue(store, 3)
    platform = Platform()
    platform.error = CreateUncertain("unknown")
    assert advance(store, platform) == "checking"
    platform.error = None
    for _ in range(2):
        due(store)
        assert advance(store, platform) == "checking"
    platform.rows["401"] = dict(source(), promotion_id=401, promotion_name="书名1_1",
                                promotion_create_time="2000-01-01 00:00:00")
    due(store)
    assert advance(store, platform) == "checking"
    assert len(platform.posts) == 1 and store.copy_jobs(1)[0]["verified"] == 0


def test_readback_delayed_or_wrong_material_no_repost(store):
    enqueue(store, 1)
    platform = Platform()
    saved = []
    platform.after_create = lambda _: saved.append(platform.rows.pop("401"))
    assert advance(store, platform) == "checking"
    assert store.copy_jobs(1)[0]["pending_id"] == "401"
    platform.rows["401"] = deepcopy(saved[0])
    platform.rows["401"]["promotion_materials"]["video_material_list"][0]["video_id"] = "v-2"
    due(store)
    assert advance(store, platform) == "checking" and len(platform.posts) == 1
    platform.rows["401"] = saved[0]
    due(store)
    assert advance(store, platform) == "done" and len(platform.posts) == 1


@pytest.mark.parametrize("message,stage", [
    ("单个项目下单元数量超过限制", "quota"), ("请求频率受限", "limited"),
    ("投放配额不足", "quota"), ("单元名称重复", "waiting"),
])
def test_explicit_rejection_backoff_then_recheck_original_project(store, message, stage):
    enqueue(store, 1)
    platform = Platform()
    platform.error = CreateRejected(message)
    advance(store, platform)
    assert not store.next_copy_job() and store.copy_jobs(1)[0]["stage"] == stage
    assert not store.pending_copy_item(1)
    platform.error = None
    if stage == "waiting":
        platform.rows["320"] = dict(source(), promotion_id=320, promotion_name="书名1_1")
    due(store)
    assert advance(store, platform) == "done"
    assert len(platform.posts) == 2 and platform.posts[-1]["project_id"] == 204
    if stage == "waiting":
        assert platform.posts[-1]["name"] == "书名1_2"


def test_concurrent_workers_only_one_reservation(store):
    enqueue(store)
    first = store.next_copy_job()
    second = store.next_copy_job()
    assert store.record_copy_qr(first["id"], copy_fingerprint(source()))
    assert store.reserve_copy_item(first, 1, "书名1_1")
    assert not store.reserve_copy_item(second, 1, "书名1_1")
    assert not store.reserve_copy_item(second, 2, "书名1_2")
    assert not store.reserve_copy_item(second, 0, "书名1_0")


def test_disabled_feature_and_legacy_database_do_not_import_past_ads(store):
    store.set_copy_settings(1, enabled=False)
    store.initialize()
    assert not store.next_copy_job()
    assert store.copy_totals(1) == (0, 0)
    store.set_copy_settings(1, enabled=True, count=10)
    assert not store.next_copy_job()


def test_due_job_precedes_fresh_original_and_pending_rows_show_first(store):
    first = enqueue(store, 1)
    with store._copy_db() as db:
        db.execute("UPDATE copy_jobs SET due_at=unixepoch()-60 WHERE id=?", (first,))
    second = enqueue(store, 2, "第二条", "302")
    assert store.next_copy_job()["id"] == first
    assert advance(store, Platform()) == "done"
    assert store.copy_totals(1) == (2, 1)
    assert store.copy_jobs(1, limit=1)[0]["id"] == second
    assert store.copy_jobs(1, limit=1, offset=1)[0]["id"] == first


def test_deletion_or_delayed_list_never_reuses_verified_names(store):
    enqueue(store, 11)
    platform = Platform()
    assert advance(store, platform) == "batch"
    due(store)
    platform.all = lambda: [platform.rows["301"]]
    assert advance(store, platform) == "done"
    assert platform.posts[-1]["name"] == "书名1_11"


@pytest.mark.parametrize("bad", ("", "0", "-1", "1.5", "一", "5e3", "1" * 20, None, True))
def test_quantity_validation(bad):
    with pytest.raises(ValueError):
        copy_count(bad)
