import io
import json
import urllib.error
from unittest.mock import Mock

import pytest

import desktop_posting.copy_api as client
from desktop_posting.settings import AppSettings


def qr_data():
    return dict(advertiser_id=101, promotion_id=301, id_type="ID_TYPE_PROMOTION",
                generate="GENERATED", qrcode_msg_url="https://preview.oceanengine.com/test.png?fake=fixture")


@pytest.mark.parametrize("difference", [
    {"generate": "GENERATING"}, {"qrcode_msg_url": "pending"}, {"qrcode_msg_url": ""},
    {"id_type": "ID_TYPE_PROJECT"}, {"promotion_id": 302}, {"advertiser_id": 102},
    {"qrcode_msg_url": "http://preview.oceanengine.com/test.png"},
    {"qrcode_msg_url": "https://preview.oceanengine.com.example.invalid/test.png"},
    {"qrcode_msg_url": "https://[broken"},
])
def test_no_misleading_qr(difference):
    assert not client.qr_matches({**qr_data(), **difference}, "101", "301")


def api_fixture(monkeypatch):
    monkeypatch.setattr(client, "load_settings", lambda _: AppSettings(configured_advertiser_ids="101"))
    monkeypatch.setattr(client, "load_token", lambda _: dict(access_token="example", advertiser_ids=["102"]))
    return client.CopyAPI("offline", "101", "204")


def test_qr_review_then_generating_then_ready_and_scoped_queries(monkeypatch):
    api = api_fixture(monkeypatch)
    request = Mock(side_effect=[
        RuntimeError("素材审核未通过"), {"data": dict(qr_data(), generate="GENERATING")},
        {"data": qr_data()}, {"sum_quota": 40, "used_quota": 39},
        {"list": [{"promotion_id": 302}, {"promotion_id": 301}]},
    ])
    monkeypatch.setattr(client, "_get", request)
    assert not api.qr_ready("301")
    assert not api.qr_ready("301")
    assert api.qr_ready("301")
    assert request.call_args.args[2] == {"advertiser_id": "101", "id_type": "ID_TYPE_PROMOTION", "promotion_id": "301"}
    assert api.remaining() == 1
    assert request.call_args.args[2] == {"advertiser_id": "101", "campaign_type": "FEED"}
    assert api.get("301") == {"promotion_id": 301}
    assert json.loads(request.call_args.args[2]["filtering"]) == {"project_id": 204, "ids": [301]}
    assert request.call_args.args[2]["page_size"] == 20


def test_unauthorized_or_wrong_project_blocked_before_post(monkeypatch):
    api = api_fixture(monkeypatch)
    post = Mock()
    monkeypatch.setattr(client, "create_once", post)
    with pytest.raises(ValueError):
        api.create({"advertiser_id": 101, "project_id": 205})
    monkeypatch.setattr(client, "load_settings", lambda _: AppSettings(configured_advertiser_ids="102"))
    with pytest.raises(client.CreateRejected):
        api.create({"advertiser_id": 101, "project_id": 204})
    post.assert_not_called()


@pytest.mark.parametrize("reply,error", [
    (TimeoutError("fixture"), client.CreateUncertain),
    (urllib.error.HTTPError("offline", 429, "limit", {}, None), client.CreateRejected),
    (urllib.error.HTTPError("offline", 503, "busy", {}, None), client.CreateUncertain),
    (b"not-json", client.CreateUncertain), ({"code": 0, "data": {}}, client.CreateUncertain),
    ({"code": 50000, "message": "服务器内部错误，稍后重试 fixture"}, client.CreateUncertain),
    ({"code": 40000, "message": "单元名称已存在 fixture"}, client.CreateRejected),
    ({"code": 40000, "message": "单个项目下单元数量超过限制"}, client.CreateRejected),
])
def test_no_transport_retry_or_raw_leak(monkeypatch, reply, error):
    opener = Mock()
    if isinstance(reply, BaseException):
        opener.open.side_effect = reply
    else:
        opener.open.return_value = io.BytesIO(reply if isinstance(reply, bytes) else json.dumps(reply).encode())
    monkeypatch.setattr(client.urllib.request, "build_opener", lambda *_: opener)
    with pytest.raises(error) as caught:
        client.create_once("fixture", {"name": "示例"})
    assert "fixture" not in str(caught.value)
    assert opener.open.call_count == 1


def test_single_promotion_create_request(monkeypatch):
    api = api_fixture(monkeypatch)
    opener = Mock()
    opener.open.return_value = io.BytesIO(b'{"code":0,"data":{"promotion_id":401}}')
    monkeypatch.setattr(client.urllib.request, "build_opener", lambda *_: opener)
    body = {"advertiser_id": 101, "project_id": 204, "operation": "ENABLE", "name": "示例_1"}
    assert api.create(body) == 401
    req = opener.open.call_args.args[0]
    assert req.full_url == client.API + "/open_api/v3.0/promotion/create/"
    assert req.get_method() == "POST" and json.loads(req.data) == body
    assert opener.open.call_count == 1
