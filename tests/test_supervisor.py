"""supervisor 的纯逻辑测试：文档构造、发布键、公网校验。"""

from __future__ import annotations

import asyncio

import httpx

from app.supervisor import build_document, publish_key, verify_public_endpoint


def test_build_document() -> None:
    document = build_document("http://abc.natappfree.cc/")

    assert document == {"api_base": "http://abc.natappfree.cc"}


def test_publish_key() -> None:
    assert publish_key({"api_base": "http://abc/"}) == "http://abc"
    assert publish_key(None) is None
    assert publish_key({}) is None


def test_verify_public_success() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "service_id": "sid"})

    async def run() -> bool:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as client:
            return await verify_public_endpoint(
                "http://abc", "sid", attempts=1, client=client
            )

    assert asyncio.run(run()) is True


def test_verify_public_wrong_service_id() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "service_id": "other"})

    async def run() -> bool:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as client:
            return await verify_public_endpoint(
                "http://abc", "sid", attempts=1, client=client
            )

    assert asyncio.run(run()) is False


def test_verify_public_non_json() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>ad</html>")

    async def run() -> bool:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as client:
            return await verify_public_endpoint(
                "http://abc", "sid", attempts=1, client=client
            )

    assert asyncio.run(run()) is False


def test_verify_public_network_error() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom")

    async def run() -> bool:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as client:
            return await verify_public_endpoint(
                "http://abc", "sid", attempts=1, client=client
            )

    assert asyncio.run(run()) is False
