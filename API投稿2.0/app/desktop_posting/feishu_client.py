import json
import re
import time
import urllib.request
from urllib.parse import urlencode, urlparse


def sheet_token(url):
    match = re.search(r"/(?:sheets|wiki)/([^/?#]+)", urlparse(url).path)
    if not match:
        raise ValueError("飞书表格链接无效")
    return match.group(1)


def tenant_token(settings):
    # load_settings() returns a fresh object for each polling cycle. Reuse the
    # token for this cycle's row checks only. This is not a dataclass field.
    cached = getattr(settings, "_posting_auth", None)
    if cached and cached[0] > time.monotonic():
        return cached[1]
    request = urllib.request.Request("https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal", data=json.dumps({"app_id": settings.feishu_app_id, "app_secret": settings.feishu_secret}).encode(), headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(request, timeout=30) as response:
        result = json.loads(response.read().decode())
    token = tenant_token_from_response(result)
    lifetime = max(0, min(600, int(result.get("expire") or 0) - 60))
    if lifetime:
        settings._posting_auth = (time.monotonic() + lifetime, token)
    return token


def tenant_token_from_response(result):
    if result.get("code") != 0 or not result.get("tenant_access_token"):
        raise RuntimeError(result.get("msg") or "飞书租户令牌获取失败")
    return result["tenant_access_token"]


def sheet1_id(settings):
    token = tenant_token(settings); spreadsheet = sheet_token(settings.submission_sheet_url)
    data = _request(f"https://open.feishu.cn/open-apis/sheets/v3/spreadsheets/{spreadsheet}/sheets/query", None, {"Authorization": f"Bearer {token}"})
    for item in data.get("sheets", []):
        if item.get("title") == "Sheet1": return item["sheet_id"]
    raise RuntimeError("投稿表格中未找到 Sheet1")


def read_sheet1(settings):
    token = tenant_token(settings); spreadsheet = sheet_token(settings.submission_sheet_url); sheet_id = sheet1_id(settings)
    data = _request(f"https://open.feishu.cn/open-apis/sheets/v2/spreadsheets/{spreadsheet}/values/{sheet_id}!A1:BZ5000", None, {"Authorization": f"Bearer {token}"})
    return sheet_id, data.get("valueRange", {}).get("values", [])


def read_task_row(settings, sheet_id, row_number):
    """Check the header and just one row, without fetching all 5,000 rows."""
    spreadsheet = sheet_token(settings.submission_sheet_url)
    query = urlencode({"ranges": f"{sheet_id}!A1:BZ1,{sheet_id}!A{row_number}:BZ{row_number}"})
    data = _request(
        f"https://open.feishu.cn/open-apis/sheets/v2/spreadsheets/{spreadsheet}/values_batch_get?{query}",
        headers={"Authorization": f"Bearer {tenant_token(settings)}"},
    )
    ranges = data.get("valueRanges") or []
    if len(ranges) != 2 or any(not item.get("values") for item in ranges):
        raise RuntimeError("无法核对飞书任务行")
    return [item["values"][0] for item in ranges]


def _cell(headers, row_number, name):
    if headers.count(name) != 1:
        raise ValueError(f"飞书表头缺失或重复：{name}")
    return f"{column_name(headers.index(name) + 1)}{row_number}"


def update_row(settings, sheet_id, headers, row_number, updates, *, retry=True):
    # Never replay a stale copy of the whole row over someone else's edits.
    spreadsheet = sheet_token(settings.submission_sheet_url)
    ranges = []
    for name, value in updates.items():
        cell = _cell(headers, row_number, name)
        ranges.append({"range": f"{sheet_id}!{cell}:{cell}", "values": [[value]]})
    _request(
        f"https://open.feishu.cn/open-apis/sheets/v2/spreadsheets/{spreadsheet}/values_batch_update",
        {"valueRanges": ranges}, {"Authorization": f"Bearer {tenant_token(settings)}"}, "POST",
        retry=retry,
    )


def replace_marker(settings, sheet_id, headers, row_number, name, old, new):
    """Transition exactly one non-empty cell, never the whole row."""
    if name not in {"领取批次号", "投稿状态"} or not old or not new or old == new:
        raise ValueError("投稿标记无效")
    spreadsheet = sheet_token(settings.submission_sheet_url)
    cell = _cell(headers, row_number, name)
    data = _request(
        f"https://open.feishu.cn/open-apis/sheets/v3/spreadsheets/{spreadsheet}/sheets/{sheet_id}/replace",
        {"find_condition": {"range": f"{sheet_id}!{cell}:{cell}", "match_entire_cell": True,
                            "search_by_regex": False, "include_formulas": False},
         "find": old, "replacement": new},
        {"Authorization": f"Bearer {tenant_token(settings)}"}, "POST", retry=False,
    )
    result = data.get("replace_result") or {}
    return result.get("matched_cells") == [cell] and not result.get("matched_formula_cells")


def mark_row_green(settings, sheet_id, headers, row_number):
    token = tenant_token(settings); spreadsheet = sheet_token(settings.submission_sheet_url); last = column_name(len(headers))
    _request(f"https://open.feishu.cn/open-apis/sheets/v2/spreadsheets/{spreadsheet}/style", {"appendStyle": {"range": f"{sheet_id}!A{row_number}:{last}{row_number}", "style": {"backColor": "#D9EAD3"}}}, {"Authorization": f"Bearer {token}"}, "PUT")


def column_name(index):
    result = ""
    while index:
        index, rest = divmod(index - 1, 26); result = chr(65 + rest) + result
    return result


def _request(url, body=None, headers=None, method=None, *, retry=True):
    headers = headers or {}; data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json", **headers}, method=method or ("POST" if body is not None else "GET"))
    last = None
    for delay in ((0, 3, 10) if retry else (0,)):
        if delay: time.sleep(delay)
        try:
            with urllib.request.urlopen(request, timeout=30) as response: result = json.loads(response.read().decode())
            if result.get("code") == 0: return result.get("data", {})
            raise RuntimeError(result.get("msg") or "飞书接口失败")
        except Exception as exc: last = exc
    raise last
