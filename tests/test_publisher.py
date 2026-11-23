"""发布器测试：本地文件 + 用 MockTransport 模拟 Gitee。"""

from __future__ import annotations

import base64
import json
from pathlib import Path

import httpx
import pytest

from app.config import GiteeConfig
from app.publisher import FilePublisher, GiteePublisher, PublishError


def make_config() -> GiteeConfig:
    return GiteeConfig(
        enabled=True,
        api_base="https://gitee.com/api/v5",
        owner="owner",
        repo="repo",
        branch="master",
        path="endpoint.json",
        access_token="tok",
    )


def make_client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_file_publisher_writes_and_skips(tmp_path: Path) -> None:
    path = tmp_path / "dist" / "endpoint.json"
    publisher = FilePublisher(path)

    assert publisher.publish('{"a":1}', "msg") is True
    assert path.read_text(encoding="utf-8") == '{"a":1}'
    assert publisher.publish('{"a":1}', "msg") is False
    assert not (path.parent / "endpoint.json.tmp").exists()


def test_gitee_create() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        if request.method == "GET":
            assert request.url.params["access_token"] == "tok"
            return httpx.Response(404)
        if request.method == "POST":
            # Gitee 新建文件用 POST，token 放在 query
            assert request.url.params["access_token"] == "tok"
            body = json.loads(request.content)
            assert base64.b64decode(body["content"]).decode("utf-8") == '{"a":1}'
            assert "sha" not in body
            assert body["branch"] == "master"
            return httpx.Response(201, json={})
        return httpx.Response(500)

    publisher = GiteePublisher(make_config(), client=make_client(handler))

    assert publisher.publish('{"a":1}', "msg") is True
    assert calls == ["GET", "POST"]


def test_gitee_missing_file_returns_empty_list() -> None:
    """Gitee 对不存在的文件有时返回 200 + []，这时应该走新建。"""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=[])
        if request.method == "POST":
            return httpx.Response(201, json={})
        return httpx.Response(500)

    publisher = GiteePublisher(make_config(), client=make_client(handler))

    assert publisher.publish('{"a":1}', "msg") is True


def test_gitee_unchanged_skips_put() -> None:
    existing = base64.b64encode(b'{"a":1}').decode("ascii")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"sha": "s1", "content": existing})
        raise AssertionError("内容没变时不应该 PUT")

    publisher = GiteePublisher(make_config(), client=make_client(handler))

    assert publisher.publish('{"a":1}', "msg") is False


def test_gitee_update_uses_sha() -> None:
    existing = base64.b64encode(b'{"a":0}').decode("ascii")
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"sha": "s1", "content": existing})
        if request.method == "PUT":
            assert request.url.params["access_token"] == "tok"
            body = json.loads(request.content)
            seen["sha"] = body.get("sha", "")
            return httpx.Response(200, json={})
        return httpx.Response(500)

    publisher = GiteePublisher(make_config(), client=make_client(handler))

    assert publisher.publish('{"a":1}', "msg") is True
    assert seen["sha"] == "s1"


def test_gitee_conflict_retries() -> None:
    existing = base64.b64encode(b'{"a":0}').decode("ascii")
    state = {"get": 0, "put": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            state["get"] += 1
            return httpx.Response(
                200,
                json={"sha": f"s{state['get']}", "content": existing},
            )
        if request.method == "PUT":
            state["put"] += 1
            if state["put"] == 1:
                return httpx.Response(409)
            return httpx.Response(200, json={})
        return httpx.Response(500)

    publisher = GiteePublisher(make_config(), client=make_client(handler))

    assert publisher.publish('{"a":1}', "msg") is True
    assert state["get"] == 2
    assert state["put"] == 2


def test_gitee_unauthorized() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="unauthorized")

    publisher = GiteePublisher(make_config(), client=make_client(handler))

    with pytest.raises(PublishError, match="401"):
        publisher.publish('{"a":1}', "msg")
