"""Ocean Engine operations used by the QR-triggered same-project copy queue."""

from copy import deepcopy
from hashlib import sha256
import json
import re
import urllib.error
import urllib.parse
import urllib.request

from .qianchuan_client import API, _get, list_promotions, load_token, selected_advertiser_ids
from .settings import load_settings


class CreateRejected(RuntimeError):
    """The service explicitly refused this request. No promotion was created."""


class CreateUncertain(RuntimeError):
    """The request may have been accepted. Never resubmit it blindly."""


def promotion_id(value):
    """IDs arrive as JSON integers or decimal strings, never floats/bools."""
    if type(value) not in (int, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", str(value)):
        raise CreateUncertain("回执缺少有效单元 ID，请核对单元，未重发")
    return str(value)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def create_once(access_token, body):
    """A POST is never automatically retried, including on a transient server error."""
    req = urllib.request.Request(
        API + "/open_api/v3.0/promotion/create/",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Access-Token": access_token},
        method="POST",
    )
    try:
        with urllib.request.build_opener(NoRedirect).open(req, timeout=60) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            raise CreateRejected("请求频率受限") from None
        raise CreateUncertain("创建请求未取得明确结果，请核对单元") from None
    except (OSError, ValueError, EOFError):
        raise CreateUncertain("未收到完整创建回执，请核对单元") from None
    if not isinstance(result, dict) or type(result.get("code")) is not int:
        raise CreateUncertain("创建回执异常，请核对单元")
    if result["code"] != 0:
        # Never log the raw message. It can contain URLs, tokens or submitted fields.
        msg = str(result.get("message", "")).lower()
        if any(x in msg for x in ("名称重复", "名称已存在", "name duplicate", "duplicate name")) or (
                "promotion" in msg and "name" in msg and "duplicate" in msg):
            raise CreateRejected("单元名称重复")
        if "count exceeds 100" in msg or "单个项目下单元数量超过限制" in msg:
            raise CreateRejected("单个项目下单元数量超过限制")
        if any(x in msg for x in ("频率", "限流", "too many requests", "频控")):
            raise CreateRejected("请求频率受限")
        if any(x in msg for x in ("在投", "配额", "计划数量达到上限", "quota")):
            raise CreateRejected("投放配额不足")
        if any(x in msg for x in ("系统错误", "服务器", "服务错误", "超时", "重试", "timeout", "internal error")):
            raise CreateUncertain("接口暂时异常，需先核对创建结果")
        raise CreateRejected(f"创建被拒绝，接口错误码 {result['code']}")
    data = result.get("data")
    promotion_id(data.get("promotion_id") if isinstance(data, dict) else None)
    return data


def _pick(obj, keys):
    return {key: deepcopy(obj[key]) for key in keys.split()
            if obj.get(key) not in (None, "", [], {})}


def copy_body(source, name):
    """Copy writable fields for a single-video mini-program original, not list-only IDs."""
    body = _pick(source, """
        advertiser_id project_id ad_download_status auto_extend_traffic bid brand_info
        budget budget_mode config_id cpa_bid creative_auto_generate_switch deep_cpabid
        first_roi_goal is_comment_disable materials_type roi_goal source union_bid_ratio
    """)
    body["advertiser_id"] = int(source["advertiser_id"])
    body["project_id"] = int(source["project_id"])
    body["name"] = name
    body["operation"] = "ENABLE"
    native = _pick(source.get("native_setting") or {},
                   "aweme_id aweme_ids aweme_setting_type anchor_related_type is_feed_and_fav_see")
    if native:
        body["native_setting"] = native
    original = source.get("promotion_materials") or {}
    materials = _pick(original, """
        call_to_action_buttons dynamic_creative_switch external_url_material_list
        external_url_field external_url_params intelligent_generation original_video_title
        open_url open_url_field open_url_params open_url_type open_urls params_type
    """)
    videos = original.get("video_material_list") or []
    titles = original.get("title_material_list") or []
    mini = _pick(original.get("mini_program_info") or {}, "app_id start_path params url auto urls")
    if len(videos) != 1 or not videos[0].get("video_id") or not titles or not mini.get("app_id"):
        raise ValueError("仅支持本程序创建的单视频小程序单元")
    materials["video_material_list"] = [
        _pick(videos[0], "video_id video_cover_id image_mode video_hp_visibility")
    ]
    materials["title_material_list"] = [
        _pick(t, "title bidword_list dpa_word_list word_list") for t in titles
    ]
    materials["mini_program_info"] = mini
    product = _pick(original.get("product_info") or {}, """
        image_ids selling_points titles product_image_fields product_image_type
        product_name_fields product_name_type product_selling_point_fields product_selling_point_type
    """)
    if product:
        materials["product_info"] = product
    body["promotion_materials"] = materials
    return body


def copy_fingerprint(source, *, compare_child=False):
    # Source immutability is checked strictly, including its download setting.
    # On child readback the server can supply OFF for an omitted source field.
    data = copy_body(source, "")
    if compare_child and data.get("ad_download_status") == "OFF":
        data.pop("ad_download_status")
    materials = data["promotion_materials"]
    product = materials.get("product_info", {})
    for obj, keys in ((materials, ("call_to_action_buttons",)), (product, ("selling_points", "image_ids", "titles"))):
        for key in keys:
            if isinstance(obj.get(key), list):
                obj[key].sort(key=lambda v: json.dumps(v, sort_keys=True))
    return sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def qr_matches(data, advertiser_id, promotion_id):
    if not isinstance(data, dict):
        return False
    try:
        link = urllib.parse.urlsplit(str(data.get("qrcode_msg_url") or "").strip())
    except ValueError:
        return False
    return (
        data.get("generate") == "GENERATED"
        and str(data.get("promotion_id")) == str(promotion_id)
        and str(data.get("advertiser_id")) == str(advertiser_id)
        and data.get("id_type") == "ID_TYPE_PROMOTION"
        and link.scheme == "https" and bool(link.hostname)
        and link.hostname.endswith(".oceanengine.com") and bool(link.path.strip("/"))
    )


class CopyAPI:
    def __init__(self, base_dir, advertiser_id, project_id):
        # The original posting thread already maintains the token. Only read it
        # here to prevent two simultaneous OAuth refreshes.
        self.base_dir = base_dir
        self.advertiser_id = str(advertiser_id)
        self.project_id = str(project_id)

    def _token(self):
        settings = load_settings(self.base_dir)
        token = load_token(self.base_dir)
        allowed = selected_advertiser_ids(settings.configured_advertiser_ids, token.get("advertiser_ids"))
        if self.advertiser_id not in allowed:
            raise PermissionError("原账户不在当前账户配置中")
        return token["access_token"]

    def get(self, promotion_id):
        result = _get("/open_api/v3.0/promotion/list/", self._token(), {
            "advertiser_id": self.advertiser_id,
            "filtering": json.dumps({"project_id": int(self.project_id), "ids": [int(promotion_id)]},
                                    separators=(",", ":")),
            "page": 1, "page_size": 20,
        })
        return next((row for row in result.get("list", [])
                     if str(row.get("promotion_id")) == str(promotion_id)), None)

    def all(self):
        return list_promotions(self._token(), self.advertiser_id, self.project_id)

    def qr_ready(self, promotion_id):
        try:
            response = _get("/open_api/v3.0/tools/ad_preview/qrcode_get/", self._token(), {
                "advertiser_id": self.advertiser_id, "id_type": "ID_TYPE_PROMOTION",
                "promotion_id": promotion_id,
            })
        except RuntimeError as exc:
            # During initial review the service can transiently return this
            # message even for an original which later generates a valid QR.
            if "素材审核未通过" in str(exc):
                return False
            raise
        return qr_matches(response.get("data"), self.advertiser_id, promotion_id)

    def remaining(self):
        data = _get("/open_api/2/tools/quota/get/", self._token(),
                    {"advertiser_id": self.advertiser_id, "campaign_type": "FEED"})
        return max(0, int(data["sum_quota"]) - int(data["used_quota"]))

    def create(self, body):
        if str(body["advertiser_id"]) != self.advertiser_id or str(body["project_id"]) != self.project_id:
            raise ValueError("禁止跨账户或跨项目复制")
        try:
            token = self._token()
        except (OSError, ValueError, KeyError):
            raise CreateRejected("账户或授权配置不可用") from None
        return create_once(token, body)["promotion_id"]
