"""示例客户端测试：解密、校验、缓存、缓存穿透参数。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app.crypto import seal
from client.resolver import Client, ClientError, parse_document

PASSPHRASE = "client-test-passphrase"
SERVICE_ID = "sid-1"


def make_config() -> SimpleNamespace:
    return SimpleNamespace(
        gitee=SimpleNamespace(
            owner="owner",
            repo="repo",
            branch="master",
            path="endpoint.json",
        ),
        seal=SimpleNamespace(passphrase=PASSPHRASE),
        client=SimpleNamespace(api_key="api-key", service_id=SERVICE_ID),
    )


def make_document() -> dict:
    # 公告栏只放地址
    return {"api_base": "http://abc.natappfree.cc"}


def test_parse_document_ok() -> None:
    endpoint = parse_document(make_document(), SERVICE_ID)

    assert endpoint.api_base == "http://abc.natappfree.cc"
    assert endpoint.service_id == SERVICE_ID


def test_parse_document_missing_api_base() -> None:
    with pytest.raises(ClientError, match="api_base"):
        parse_document({}, SERVICE_ID)


def test_resolve_from_gitee_and_cache(tmp_path: Path) -> None:
    envelope = seal(make_document(), PASSPHRASE, iterations=20_000)
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "gitee.com":
            assert request.url.params.get("t"), "必须带缓存穿透参数"
            seen["gitee"] = str(request.url)
            return httpx.Response(200, json=envelope)
        if request.url.path == "/healthz":
            return httpx.Response(
                200, json={"ok": True, "service_id": SERVICE_ID}
            )
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    cache_path = tmp_path / "client_cache.json"
    client = Client(make_config(), http_client=http, cache_path=cache_path)

    endpoint = client.resolve()

    assert endpoint.api_base == "http://abc.natappfree.cc"
    assert cache_path.exists()
    cached = json.loads(cache_path.read_text(encoding="utf-8"))
    assert cached["service_id"] == SERVICE_ID
    assert "t=" in seen["gitee"]


def test_resolve_rejects_wrong_service_id(tmp_path: Path) -> None:
    envelope = seal(make_document(), PASSPHRASE, iterations=20_000)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "gitee.com":
            return httpx.Response(200, json=envelope)
        return httpx.Response(200, json={"ok": True, "service_id": "other"})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = Client(
        make_config(),
        http_client=http,
        cache_path=tmp_path / "cache.json",
    )

    with pytest.raises(ClientError, match="健康检查"):
        client.resolve()


def test_wrong_passphrase_is_reported(tmp_path: Path) -> None:
    envelope = seal(make_document(), "different-passphrase", iterations=20_000)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=envelope)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = Client(
        make_config(),
        http_client=http,
        cache_path=tmp_path / "cache.json",
    )

    with pytest.raises(ClientError, match="解密"):
        client.resolve()
