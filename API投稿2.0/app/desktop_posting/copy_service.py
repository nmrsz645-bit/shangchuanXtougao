"""Check QR readiness and create at most ten extra units per logical batch."""

from datetime import datetime, timedelta, timezone
import sqlite3

from .copy_api import CreateRejected, CreateUncertain, copy_body, copy_fingerprint, promotion_id

BATCH_SIZE = 10
CHINA = timezone(timedelta(hours=8))


def same_project(row, job):
    return (str(row.get("advertiser_id")) == job["advertiser_id"]
            and str(row.get("project_id")) == job["project_id"])


def _recent(row, item):
    stamp = row.get("promotion_create_time") or row.get("create_time")
    try:
        created = datetime.strptime(str(stamp), "%Y-%m-%d %H:%M:%S").replace(tzinfo=CHINA)
    except ValueError:
        return False
    return -5 <= created.timestamp() - item["sent_at"] <= 120


def _reconcile(store, job, api, source, item):
    """Only a positive, matching readback advances the verified count."""
    job_id, ordinal = job["id"], item["ordinal"]
    if item["promotion_id"]:
        child = api.get(item["promotion_id"])
    else:
        # A POST timed out, or the process stopped before saving the ID.
        # An older same-name manual copy cannot stand in for this request.
        matches = [r for r in api.all() if same_project(r, job) and r.get("promotion_name") == item["name"]]
        if len(matches) != 1 or not _recent(matches[0], item):
            store.set_copy_stage(job_id, "checking", "创建结果不明，按名称和时间核对中，不重发", 90)
            return False
        child = matches[0]
    if not child:
        store.set_copy_stage(job_id, "checking", "已有回执，等待平台列表更新，不重发", 15)
        return False
    try:
        child_id = promotion_id(child.get("promotion_id"))
    except CreateUncertain:
        store.set_copy_stage(job_id, "checking", "回查缺少有效单元 ID，等待复核，不重发", 60)
        return False
    if (child_id == job["source_id"]
            or (item["promotion_id"] and item["promotion_id"] != child_id)
            or not same_project(child, job) or child.get("promotion_name") != item["name"]):
        store.set_copy_stage(job_id, "blocked", "副本身份不一致，已停止，请人工核对")
        return False
    try:
        same_settings = (copy_fingerprint(source, compare_child=True)
                         == copy_fingerprint(child, compare_child=True))
    except (KeyError, TypeError, ValueError):
        same_settings = False
    if not same_settings:
        store.set_copy_stage(job_id, "checking", "副本配置与原单元不符或未同步，等待复核，不重发", 60)
        return False
    if not item["promotion_id"]:
        store.identify_copy_item(job_id, ordinal, child_id)
    return store.verify_copy_item(job_id, ordinal, child_id)


def _next_name(base, occupied):
    suffix = 1
    while f"{base}_{suffix}" in occupied:
        suffix += 1
    return f"{base}_{suffix}"


def _rejection(store, job_id, ordinal, error):
    message = str(error)
    store.decline_copy_item(job_id, ordinal, duplicate="单元名称重复" in message)
    if "单元名称重复" in message:
        store.set_copy_stage(job_id, "waiting", "重名，稍后刷新原项目名称", 30)
    elif "单个项目" in message:
        store.set_copy_stage(job_id, "quota", "原项目单元数量已满，等待空位，不切换项目", 600)
    elif "授权配置" in message:
        store.set_copy_stage(job_id, "waiting", "请检查原账户配置及授权", 120)
    elif "配额" in message:
        store.set_copy_stage(job_id, "quota", "等待平台在投配额释放", 60)
    elif "频率" in message:
        store.set_copy_stage(job_id, "limited", "平台限流，稍后继续", 60)
        return "limited"
    else:
        store.set_copy_stage(job_id, "blocked", message)
    return "rejected"


def _batch(store, job, api, stop, interval, qr_only):
    job_id = job["id"]
    inactive = store.copy_inactive_reason(job_id)
    if inactive:
        return inactive
    source = api.get(job["source_id"])
    if not source:
        store.set_copy_stage(job_id, "waiting", "未查到原单元，稍后再查原项目", 60)
        return "missing"
    if (not same_project(source, job) or str(source.get("promotion_id")) != job["source_id"]
            or source.get("promotion_name") != job["source_name"]):
        store.set_copy_stage(job_id, "blocked", "原单元身份或名称已变化，已停止")
        return "changed"
    videos = (source.get("promotion_materials") or {}).get("video_material_list") or []
    if not videos:
        store.set_copy_stage(job_id, "waiting", "等待原单元素材同步", 20)
        return "missing"
    if len(videos) != 1 or str(videos[0].get("video_id")) != job["video_id"]:
        store.set_copy_stage(job_id, "blocked", "原视频已变化，已停止")
        return "changed"
    statuses = {source.get("status"), videos[0].get("material_status")}
    statuses.update(source.get("status_second") or [])
    if statuses.intersection({"DELETE", "DELETED", "AUDIT_DENY", "AUDIT_REJECT", "MATERIAL_STATUS_AUDIT_DENY"}):
        store.set_copy_stage(job_id, "blocked", "原单元已删除或明确被拒，已停止")
        return "denied"
    if not job["fingerprint"]:
        # DISABLED is valid. The separate 关推广 program may already have
        # paused this original. Never turn an existing promotion back on.
        if stop.is_set():
            return "stopped"
        inactive = store.copy_inactive_reason(job_id)
        if inactive:
            return inactive
        ready = api.qr_ready(job["source_id"])
        # A response may arrive after the cutoff, or after the user turned
        # copying off while waiting for the platform.
        inactive = store.copy_inactive_reason(job_id)
        if inactive:
            return inactive
        if not ready:
            store.set_copy_stage(job_id, "qr", "审核中或二维码尚未生成", 15)
            return "qr"
    try:
        fingerprint = copy_fingerprint(source)
    except (ValueError, KeyError, TypeError):
        store.set_copy_stage(job_id, "blocked", "原单元不是可完整复制的单视频小程序单元")
        return "unsupported"
    if not store.record_copy_qr(job_id, fingerprint):
        inactive = store.copy_inactive_reason(job_id)
        if inactive:
            return inactive
        store.set_copy_stage(job_id, "blocked", "原单元配置已变化，已停止")
        return "changed"
    if qr_only:
        # Persist the proof before handing the job to the paid writer. Even
        # if the writer is busy or out of quota, the QR deadline is now met.
        return "ready"

    verified = job["verified"]
    batch_end = min(job["target"], (verified // BATCH_SIZE + 1) * BATCH_SIZE)
    item = store.pending_copy_item(job_id)
    if item:
        if not _reconcile(store, job, api, source, item):
            return "checking"
        verified += 1
    if verified < batch_end and not stop.is_set():
        remaining = api.remaining()
        if remaining <= 0:
            store.set_copy_stage(job_id, "quota", "等待平台在投配额释放", 60)
            return "quota"
        occupied = store.used_copy_names(job_id)
        occupied.update(r.get("promotion_name") for r in api.all() if same_project(r, job))
        for index in range(min(remaining, batch_end - verified)):
            if (index and stop.wait(interval)) or stop.is_set():
                return "stopped"
            ordinal = verified + 1
            name = _next_name(job["source_name"], occupied)
            body = copy_body(source, name)
            if not store.reserve_copy_item(job, ordinal, name):
                return "paused"
            inactive = store.copy_inactive_reason(job_id)
            if stop.is_set() or inactive:
                store.decline_copy_item(job_id, ordinal)
                store.set_copy_stage(job_id, "ready", "已停止，等待继续")
                return inactive or "stopped"
            try:
                child_id = api.create(body)
            except CreateRejected as exc:
                return _rejection(store, job_id, ordinal, exc)
            except Exception:
                store.set_copy_stage(job_id, "checking", "创建结果不明，稍后核对，不重发", 30)
                return "checking"
            try:
                child_id = promotion_id(child_id)
            except CreateUncertain:
                store.set_copy_stage(job_id, "checking", "回执缺少 ID，稍后核对，不重发", 30)
                return "checking"
            store.identify_copy_item(job_id, ordinal, child_id)
            item = store.pending_copy_item(job_id)
            if not item or not _reconcile(store, job, api, source, item):
                return "checking"
            verified += 1
            occupied.add(name)
    if verified == job["target"]:
        return "done"
    if verified == batch_end:
        store.set_copy_stage(job_id, "ready", f"已完成第 {verified // BATCH_SIZE} 批，等待下一批", 3)
        return "batch"
    if stop.is_set():
        return "stopped"
    store.set_copy_stage(job_id, "quota", "本批部分完成，等待平台在投配额释放", 60)
    return "quota"


def check_copy_qr(store, job, api, stop):
    """Read and record readiness only. This path never creates a promotion."""
    return _process(store, job, api, stop, interval=0, qr_only=True)


def process_copy_batch(store, job, api, stop, interval=3):
    return _process(store, job, api, stop, interval, qr_only=False)


def _process(store, job, api, stop, interval, qr_only):
    if stop.is_set():
        return "stopped"
    try:
        return _batch(store, job, api, stop, interval, qr_only)
    except (sqlite3.IntegrityError, ValueError) as exc:
        if isinstance(exc, sqlite3.IntegrityError) or "单元冲突" in str(exc):
            store.set_copy_stage(job["id"], "blocked", "单元 ID 冲突，请人工核对")
            return "conflict"
        store.set_copy_stage(job["id"], "waiting", "接口数据不完整，稍后复查", 60)
    except PermissionError:
        store.set_copy_stage(job["id"], "waiting", "请检查原账户配置及授权", 120)
    except Exception as exc:
        if getattr(exc, "code", None) == 429 or "频率" in str(exc):
            store.set_copy_stage(job["id"], "limited", "平台限流，稍后继续", 60)
            return "limited"
        # In particular, never put the QR link, app parameters or raw token
        # errors into state.db, runtime logs or desktop notifications.
        store.set_copy_stage(job["id"], "waiting", "查询未成功，保留进度，稍后复查", 60)
    return "waiting"
