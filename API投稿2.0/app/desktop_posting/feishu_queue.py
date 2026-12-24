import socket
import uuid
from datetime import datetime, timedelta

REQUIRED_HEADERS = ("书名", "标签", "启动页", "程序链接", "领取状态", "领取电脑", "领取时间", "领取批次号", "领取过期时间", "投稿状态")
UNCLAIMED_STATUSES = {"", "None", "等待领取"}
SUBMITTING = "提交待核验"
PREPARING = "正在核对投稿，请勿重复提交"
REVIEW = "待人工核对"
SENDING_PREFIX = "send."
PENDING_PREFIX = SUBMITTING + "."
CONFIRMED_PREFIX = "待补写."
LEGACY_PENDING = "原单元已创建，等待补写飞书"


def validate_headers(headers):
    return [name for name in REQUIRED_HEADERS if headers.count(name) != 1]


def row_values(headers, row):
    return {name: str(row[i]).strip() if i < len(row) and row[i] is not None else ""
            for i, name in enumerate(headers)}


def protected(values):
    # Expiry only transfers a lease *before* a paid request is authorized.
    return (values.get("投稿状态") in {"已投稿", SUBMITTING, REVIEW}
            or values.get("投稿状态", "").startswith((PENDING_PREFIX, CONFIRMED_PREFIX))
            or values.get("领取状态") == "彻底失败"
            or values.get("领取批次号", "").startswith(SENDING_PREFIX)
            or values.get("失败原因") in (LEGACY_PENDING, PREPARING))


def claimable(values):
    return not protected(values) and (
        values.get("领取状态", "") in UNCLAIMED_STATUSES
        or _claim_expired(values.get("领取过期时间", ""))
    )


def find_claimable_row(headers, rows, book_name=None, can_claim=None):
    for index, row in enumerate(rows, start=2):
        values = row_values(headers, row)
        if not values.get("书名") or (book_name and values.get("书名") != book_name) or not claimable(values):
            continue
        if can_claim and not can_claim(index, values):
            continue
        return {"row_number": index, "values": values}
    return None


def _claim_expired(value):
    try:
        return datetime.strptime(value, "%Y-%m-%d %H:%M:%S") <= datetime.now()
    except ValueError:
        return False


def claim_values(lock_minutes=30, now=None):
    now = now or datetime.now()
    return {"领取状态": "已领取", "领取电脑": socket.gethostname(), "领取时间": now.strftime("%Y-%m-%d %H:%M:%S"), "领取批次号": uuid.uuid4().hex, "领取过期时间": (now + timedelta(minutes=lock_minutes)).strftime("%Y-%m-%d %H:%M:%S")}
