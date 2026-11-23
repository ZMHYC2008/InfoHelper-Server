"""wechrss integration 客户端测试：用 MockTransport 验证请求和错误归一化。"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from app.config import WechrssConfig
from app.wechrss_client import WechrssIntegration, WechrssIntegrationError


def make_config(tmp_path: Path) -> WechrssConfig:
    return WechrssConfig(
        root=tmp_path,
        python="python",
        db=tmp_path / "wechat_mp.db",
        credentials=tmp_path / "credentials.json",
        host="127.0.0.1",
        port=8080,
        web_app="web_app.py",
        manage=False,
        integration_token="integration-token",
        ingest_interval_seconds=30,
        summary_interval_seconds=0,
        url_backfill_interval_seconds=3,
        url_backfill_per_hour=30,
    )


def make_client(
    tmp_path: Path, handler
) -> tuple[WechrssIntegration, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def recording_handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    http_client = httpx.Client(transport=httpx.MockTransport(recording_handler))
    integration = WechrssIntegration(
        make_config(tmp_path), client=http_client
    )
    return integration, seen


def test_add_account_success_payload_and_token(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/integration/accounts"
        assert request.headers["X-Integration-Token"] == "integration-token"
        return httpx.Response(
            200,
            json={
                "ok": True,
                "status": "exists",
                "account": {"book_id": "MP_WXS_1", "name": "号"},
            },
        )

    integration, seen = make_client(tmp_path, handler)

    result = integration.add_account(link="https://example.com/a", name="号")

    assert result["status"] == "exists"
    assert len(seen) == 1
    payload = json.loads(seen[0].content)
    assert payload == {"link": "https://example.com/a", "name": "号"}


def test_add_account_error_json_is_mapped(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "ok": False,
                "error": {"code": "invalid_link", "message": "链接不合法"},
            },
        )

    integration, _ = make_client(tmp_path, handler)

    with pytest.raises(WechrssIntegrationError) as info:
        integration.add_account(link="bad")

    assert info.value.status == 400
    assert info.value.code == "invalid_link"
    assert info.value.message == "链接不合法"


def test_add_account_ok_false_is_error(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "ok": False,
                "error": {"code": "weird", "message": "出错了"},
            },
        )

    integration, _ = make_client(tmp_path, handler)

    with pytest.raises(WechrssIntegrationError) as info:
        integration.add_account(book_id="MP_WXS_1")

    assert info.value.status == 200
    assert info.value.code == "weird"


def test_add_account_non_json_response(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="<html>bad gateway</html>")

    integration, _ = make_client(tmp_path, handler)

    with pytest.raises(WechrssIntegrationError) as info:
        integration.add_account(book_id="MP_WXS_1")

    assert info.value.status == 502
    assert info.value.code == "wechrss_bad_response"


def test_add_account_connection_error(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    integration, _ = make_client(tmp_path, handler)

    with pytest.raises(WechrssIntegrationError) as info:
        integration.add_account(book_id="MP_WXS_1")

    assert info.value.status == 503
    assert info.value.code == "wechrss_unavailable"


def test_status_and_account_endpoints(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "path": request.url.path})

    integration, seen = make_client(tmp_path, handler)

    assert integration.status()["path"] == "/api/integration/status"
    assert (
        integration.list_accounts()["path"]
        == "/api/integration/accounts"
    )
    assert (
        integration.get_account("MP_WXS_1")["path"]
        == "/api/integration/accounts/MP_WXS_1"
    )
    assert (
        integration.sync_account("MP_WXS_1")["path"]
        == "/api/integration/accounts/MP_WXS_1/sync"
    )

    assert [request.method for request in seen] == [
        "GET",
        "GET",
        "GET",
        "POST",
    ]


def test_update_account_sends_only_given_fields(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    integration, seen = make_client(tmp_path, handler)

    integration.update_account(
        "MP_WXS_1", name="新名字", enabled=False
    )

    request = seen[0]
    assert request.method == "PATCH"
    assert request.url.path == "/api/integration/accounts/MP_WXS_1"
    assert json.loads(request.content) == {
        "name": "新名字",
        "enabled": False,
    }


def test_delete_account_sends_confirm(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    integration, seen = make_client(tmp_path, handler)

    integration.delete_account("MP_WXS_1", delete_articles=True)

    request = seen[0]
    assert request.method == "DELETE"
    assert request.url.path == "/api/integration/accounts/MP_WXS_1"
    assert request.url.params["confirm"] == "MP_WXS_1"
    assert request.url.params["delete_articles"] == "1"


def test_fetch_meta_posts_review_ids(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "items": []})

    integration, seen = make_client(tmp_path, handler)

    result = integration.fetch_meta(["r1", "r2"])

    assert result["ok"] is True
    request = seen[0]
    assert request.method == "POST"
    assert request.url.path == "/api/integration/articles/meta"
    assert json.loads(request.content) == {"review_ids": ["r1", "r2"]}
