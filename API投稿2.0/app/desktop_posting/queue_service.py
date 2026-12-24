"""Claim one Feishu task and fence paid creation from retryable bookkeeping."""

from datetime import datetime
from hashlib import sha256
import json
import re
import time
import uuid

from .copy_api import CreateUncertain, promotion_id
from .feishu_client import read_sheet1, read_task_row, replace_marker, update_row
from .feishu_queue import (
    CONFIRMED_PREFIX, LEGACY_PENDING, PENDING_PREFIX, PREPARING, REVIEW, SENDING_PREFIX,
    claim_values, claimable, find_claimable_row, row_values, validate_headers,
)

IDENTITY = ("书名", "标签", "程序链接", "启动页")
RESULT_COLUMNS = ("投稿成功数量", "投稿时间", "失败原因")
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
PROBE = re.compile(r"init\.[a-f0-9]{32}")
TAGGED_HOST = re.compile(r"(.+) #([a-f0-9]{32})")


class ClaimLost(RuntimeError):
    """The snapshot cannot authorize a write or a create request."""


def receipt_key(settings, task):
    # Keep pre-upgrade keys readable, without persisting a raw program URL.
    fields = [settings.submission_sheet_url.split("?", 1)[0], task["sheet_id"], task["row_number"]]
    fields.extend(task["values"].get(key, "") for key in IDENTITY)
    return sha256(json.dumps(fields, ensure_ascii=False).encode()).hexdigest()


def _signature(task):
    # PCs can use different URL aliases for the same spreadsheet.
    fields = [task["sheet_id"], task["row_number"], *(task["values"].get(k, "") for k in IDENTITY)]
    return sha256(json.dumps(fields, ensure_ascii=False).encode()).hexdigest()[:24]


def _location(task):
    return task["sheet_id"], task["headers"], task["row_number"]


def _headers(row):
    # A multi-row range and a single header row can have different amounts
    # of padding to the right. Interior blanks still count as columns.
    result = [str(value or "") for value in row]
    while result and not result[-1]:
        result.pop()
    return result


def _current(settings, task):
    headers, row = read_task_row(settings, task["sheet_id"], task["row_number"])
    if _headers(headers) != task["headers"]:
        raise ClaimLost("任务表表头变化，已停止操作")
    values = row_values(task["headers"], row)
    if any(values.get(k) != task["values"].get(k) for k in IDENTITY):
        raise ClaimLost("任务行内容变化，已停止操作")
    return values


def _owned(settings, task):
    # The initial probe and the subsequent display metadata can arrive
    # separately. Never replace another worker's actual lease.
    claim = task.get("claim") or {}
    for _ in range(3):
        values = _current(settings, task)
        if (not claim or values["领取状态"] == "彻底失败" or values["投稿状态"] in ("已投稿", REVIEW)):
            break
        token = values["领取批次号"]
        if token == claim["领取批次号"]:
            # A competing request for the *old* metadata can arrive after
            # it lost its batch. It has no right to renew an existing seal.
            if (values["领取状态"] == "已领取" and claim.get("领取电脑") != values["领取电脑"]
                    and TAGGED_HOST.fullmatch(values["领取电脑"]) and "领取电脑" in claim):
                expiry = "" if values["失败原因"] == PREPARING else claim["领取过期时间"]
                update_row(settings, *_location(task), {
                    "领取电脑": claim["领取电脑"], "领取时间": claim["领取时间"], "领取过期时间": expiry,
                }, retry=False)
                continue
            return values
        if (not PROBE.fullmatch(token) or values["领取状态"] != "已领取"
                or values["领取电脑"] != claim.get("领取电脑")
                or values["领取时间"] != claim.get("领取时间")):
            break
        if not replace_marker(settings, *_location(task), "领取批次号", token, claim["领取批次号"]):
            break
    raise ClaimLost("领取权已变化，未覆盖其他任务")


def _transition(settings, task, new):
    old = task["claim"]["领取批次号"]
    if not replace_marker(settings, *_location(task), "领取批次号", old, new):
        # A delayed probe may have arrived between the last check and the
        # conditional transition. Only retry if we just repaired such a probe.
        if not PROBE.fullmatch(_current(settings, task)["领取批次号"]):
            raise ClaimLost("飞书未确认当前领取批次，已停止操作")
        _owned(settings, task)
        if not replace_marker(settings, *_location(task), "领取批次号", old, new):
            raise ClaimLost("飞书未确认当前领取批次，已停止操作")
    task["claim"]["领取批次号"] = new


def _recovery(task, lookup):
    """A recovery can write a receipt only. It must never create an ad."""
    values = task["values"]
    marker = values["投稿状态"]
    if marker in ("已投稿", REVIEW) or values["领取状态"] == "彻底失败":
        return None
    if marker.startswith(CONFIRMED_PREFIX):
        parts = marker.split(".")
        if (len(parts) != 5 or not re.fullmatch("[a-f0-9]{32}", parts[1])
                or parts[2] != _signature(task) or not re.fullmatch("[0-9]{14}", parts[4])):
            return None
        try:
            unit_id = promotion_id(parts[3])
            posted_at = datetime.strptime(parts[4], "%Y%m%d%H%M%S").strftime(TIME_FORMAT)
        except (ValueError, CreateUncertain):
            return None
        return {"source_id": unit_id, "posted_at": posted_at}
    if lookup and (marker.startswith(PENDING_PREFIX) or values["失败原因"] == LEGACY_PENDING):
        receipt = lookup(task)
        if not receipt or not receipt["source_id"]:
            return None
        if marker == PENDING_PREFIX + receipt["claim_id"].removeprefix(SENDING_PREFIX):
            return receipt
        if not receipt["claim_id"] and values["失败原因"] == LEGACY_PENDING:
            return receipt
    return None


def _posted(values):
    return values["投稿状态"] == "已投稿" and values["投稿成功数量"] in ("1", "1.0")


def claim_next_task(settings, book_name=None, can_claim=None, *, store=None, deferred=None):
    sheet_id, rows = read_sheet1(settings)
    if not rows:
        return None
    headers = _headers(rows[0])
    invalid = validate_headers(headers) + [name for name in RESULT_COLUMNS if headers.count(name) != 1]
    if invalid:
        raise RuntimeError("投稿表格缺少或重复表头：" + "、".join(invalid))

    status_index, reason_index = headers.index("投稿状态"), headers.index("失败原因")
    batch_index = headers.index("领取批次号")
    pending = store.unwritten_originals() if store else {}
    lookup = (lambda t: store.original_receipt(receipt_key(settings, t))) if store else None
    for number, row in enumerate(rows[1:], start=2):
        status = str(row[status_index] or "") if status_index < len(row) else ""
        if status == "已投稿":
            # A second computer can complete a shared receipt. Use the same
            # poll to close the first PC's indicator without touching the sheet.
            receipt = pending.get(str(row[batch_index] or "").strip()) if pending and batch_index < len(row) else None
            if receipt:
                values = row_values(headers, row)
                key = receipt_key(settings, {"sheet_id": sheet_id, "row_number": number, "values": values})
                if (_posted(values) and values["投稿时间"] == receipt["posted_at"]
                        and key == receipt["receipt_key"]):
                    store.finish_original(key, receipt["source_id"])
            continue
        reason = str(row[reason_index] or "") if reason_index < len(row) else ""
        if not status.startswith((PENDING_PREFIX, CONFIRMED_PREFIX)) and reason != LEGACY_PENDING:
            continue
        values = row_values(headers, row)
        if not values["书名"] or (book_name and values["书名"] != book_name):
            continue
        task = {"sheet_id": sheet_id, "headers": headers, "row_number": number, "values": values}
        if deferred and receipt_key(settings, task) in deferred:
            continue
        receipt = _recovery(task, lookup)
        if receipt:
            task.update(claim={"领取批次号": values["领取批次号"]}, recovery=receipt)
            return task

    task = find_claimable_row(headers, rows[1:], book_name, can_claim)
    if not task:
        return None
    task.update(sheet_id=sheet_id, headers=headers)
    # A blind first write is restricted to one provisional cell. Even if a
    # network delay delivers it after a competing PC has started a submission,
    # it cannot clear any part of the independent ownership evidence.
    try:
        current = _current(settings, task)
        old = current["领取批次号"]
        if not claimable(current) or old != task["values"]["领取批次号"]:
            return None
        claim = claim_values()
        batch = claim["领取批次号"]
        if not old:
            old = "init." + batch
            update_row(settings, *_location(task), {"领取批次号": old}, retry=False)
            current = _current(settings, task)
            if current["领取批次号"] != old or not claimable(current):
                return None
        if not replace_marker(settings, *_location(task), "领取批次号", old, batch):
            return None
        # Hostnames and second-resolution timestamps can be identical on
        # cloned PCs. Retain an independent witness until we finish the row.
        claim["领取电脑"] += " #" + batch
        updates = dict(claim)
        updates.pop("领取批次号")
        update_row(settings, *_location(task), updates, retry=False)
        task["claim"] = claim
        current = _owned(settings, task)
        if (current["投稿状态"] != task["values"]["投稿状态"] or current["领取状态"] != "已领取"
                or current["失败原因"] == PREPARING
                or current["领取过期时间"] != claim["领取过期时间"]):
            return None
        task["values"] = current
        return task
    except ClaimLost:
        return None


def check_lease(settings, task):
    current = _owned(settings, task)
    batch = task["claim"]["领取批次号"]
    if (not re.fullmatch("[a-f0-9]{32}", batch) or current["领取状态"] != "已领取"
            or current["投稿状态"] != task["values"]["投稿状态"] or current["失败原因"] == PREPARING
            or current["领取过期时间"] != task["claim"]["领取过期时间"]
            or datetime.strptime(current["领取过期时间"], TIME_FORMAT) <= datetime.now()):
        raise ClaimLost("领取已过期或任务状态变化，未提交")
    return batch


def prepare_submission(settings, task):
    """Make the row non-reclaimable first, then seal this exact lease."""
    batch = check_lease(settings, task)
    # A delayed initial claim can only change lease columns. It cannot clear
    # this barrier, authorize another POST or overwrite a confirmed receipt.
    update_row(settings, *_location(task), {"失败原因": PREPARING, "领取过期时间": ""}, retry=False)
    _transition(settings, task, f"{SENDING_PREFIX}{batch}.{_signature(task)}")
    current = _owned(settings, task)
    if current["失败原因"] != PREPARING or current["投稿状态"] != task["values"]["投稿状态"]:
        raise ClaimLost("未确认提交保护，未发送创建请求")
    update_row(settings, *_location(task), {"投稿状态": PENDING_PREFIX + batch + "." + _signature(task)},
               retry=False)
    check_submission(settings, task)
    return task["claim"]["领取批次号"]


def check_submission(settings, task):
    current = _owned(settings, task)
    marker = PENDING_PREFIX + current["领取批次号"].removeprefix(SENDING_PREFIX)
    if (current["投稿状态"] != marker or current["领取状态"] != "已领取"
            or current["领取过期时间"] or not current["领取批次号"].startswith(SENDING_PREFIX)):
        raise ClaimLost("提交保护未生效，未发送创建请求")


def share_receipt(settings, task, source_id, posted_at):
    """Other PCs may complete a confirmed row, without creating copy jobs."""
    current = _current(settings, task)
    marker = current["投稿状态"]
    if (current.get("失败原因") == LEGACY_PENDING and task.get("recovery", {}).get("source_id") == source_id
            and not current["领取批次号"] and marker == task["values"]["投稿状态"]):
        return marker
    if marker.startswith(CONFIRMED_PREFIX):
        receipt = _recovery({**task, "values": current}, None)
        if not receipt or (receipt["source_id"], receipt["posted_at"]) != (source_id, posted_at):
            raise ClaimLost("共享回执不匹配，已停止写入")
        return marker
    lease = task.get("recovery", {}).get("claim_id") or task["claim"]["领取批次号"]
    if (not lease.startswith(SENDING_PREFIX) or marker != PENDING_PREFIX + lease[len(SENDING_PREFIX):]
            or current["领取状态"] == "彻底失败"):
        raise ClaimLost("原单元提交记录已变化，保留本地回执")
    stamp = datetime.strptime(posted_at, TIME_FORMAT).strftime("%Y%m%d%H%M%S")
    confirmed = f"{CONFIRMED_PREFIX}{marker[len(PENDING_PREFIX):]}.{source_id}.{stamp}"
    if not replace_marker(settings, *_location(task), "投稿状态", marker, confirmed):
        raise ClaimLost("飞书未确认回执，保留本地记录")
    return confirmed


def write_posted(settings, task, marker, updates):
    """Recheck the row on every retry, including a lost success response."""
    for delay in (0, 3, 10):
        if delay:
            time.sleep(delay)
        current = _current(settings, task)
        if _posted(current):
            return
        if (current["投稿状态"] != marker or current["领取状态"] == "彻底失败"
                or (not marker.startswith(CONFIRMED_PREFIX) and current["失败原因"] != LEGACY_PENDING)):
            raise ClaimLost("回执复核未通过，保留本地记录")
        try:
            fields = dict(updates)
            if marker.startswith(CONFIRMED_PREFIX):
                owner = TAGGED_HOST.fullmatch(task["claim"].get("领取电脑") or current["领取电脑"])
                if owner and marker.split(".")[1] == owner[2]:
                    fields["领取电脑"] = owner[1]
                if PROBE.fullmatch(current["领取批次号"]):
                    fields["领取批次号"] = SENDING_PREFIX + ".".join(marker.split(".")[1:3])
                fields["领取过期时间"] = ""
            update_row(settings, *_location(task), fields, retry=False)
        except Exception:
            if delay != 10:
                continue
        # A timeout can also mean the service saved the row but lost the response.
        current = _current(settings, task)
        if _posted(current):
            return
    raise RuntimeError("未能核实飞书回写结果")


def release_task(settings, task, reason, terminal=False, retry_time=""):
    try:
        current = _owned(settings, task)
    except ClaimLost:
        return False
    marker = current["领取批次号"]
    if current["投稿状态"].startswith(CONFIRMED_PREFIX):
        return False
    sealed = marker.startswith(SENDING_PREFIX)
    if (current["投稿状态"].startswith(PENDING_PREFIX) or current["失败原因"] == PREPARING) and not sealed:
        return False
    updates = {"领取状态": "彻底失败" if terminal else "等待重试", "领取电脑": "", "领取时间": "",
               "领取过期时间": retry_time, "失败原因": reason}
    if sealed:
        updates["投稿状态"] = REVIEW if terminal else task["values"]["投稿状态"]
    _transition(settings, task, "end." + uuid.uuid4().hex)
    update_row(settings, *_location(task), updates, retry=False)
    return True
