"""联调测试数据面（`app/testfeed.py` + `/v1/test/*` + 控制台）。

## 这个渠道的定位

它只服务于「录客户端反应」：人在控制台发一篇，接口立刻能读到；删掉就是重置。
所以这里刻意**没有**：抓取、定时器、游标、「下次更新时间」、墓碑/删除事件。
20 秒是客户端自己的轮询节奏。

测试钉住的是：

1. 发布 → 列表/正文立刻可读；
2. 删除后 404、清空后为空；
3. 摘要从 Markdown 自动提取（跳过标题/列表符号）；
4. 发布时间归一成 `+08:00`；
5. 它**不**出现在 `/v1/posts`（不能污染真实数据面）。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import db as dbmod
from app import testfeed
from app.admin.server import create_admin_app
from app.api import build_router, install_error_handlers

KEY = "test-key"


@pytest.fixture()
def database(tmp_path: Path) -> Path:
    path = tmp_path / "info.db"
    dbmod.init_db(path)
    return path


def make_conn(database: Path):
    return dbmod.connect(database)


def make_api_client(database: Path) -> TestClient:
    class FakeClient:
        api_key = KEY

    class FakePaths:
        db_file = database

    class FakeConfig:
        client = FakeClient()
        paths = FakePaths()

    app = FastAPI()
    install_error_handlers(app)
    app.include_router(build_router(FakeConfig()))  # type: ignore[arg-type]
    return TestClient(app)


def make_admin_client(database: Path, tmp_path: Path) -> TestClient:
    config = SimpleNamespace(
        paths=SimpleNamespace(db_file=database, log_dir=tmp_path)
    )
    return TestClient(create_admin_app(config))


# ---------------------------------------------------------------- 纯函数


def test_summary_skips_markdown_markers() -> None:
    body = "# 标题不是摘要\n\n- 列表项\n- 第二项\n\n**第一段**正文，带 *强调*。\n\n第二段。"
    assert testfeed.make_summary(body) == "列表项 第二项"
    # 注意：第一段之前的小标题被跳过，遇到第一个非空行就开始收；空行结束


def test_summary_uses_first_paragraph_when_no_list() -> None:
    body = "# 标题\n\n这是第一段，有 `代码` 和 [链接](https://example.com)。\n\n第二段不应该出现。"
    assert testfeed.make_summary(body) == "这是第一段，有 代码 和 链接。"


def test_summary_truncates_with_ellipsis() -> None:
    summary = testfeed.make_summary("啊" * 100, limit=10)
    assert summary == "啊" * 10 + "…"


def test_summary_empty_body() -> None:
    assert testfeed.make_summary("") == ""
    assert testfeed.make_summary("# 只有标题") == ""


def test_published_at_normalizes() -> None:
    assert testfeed.normalize_published_at("2026-11-29T13:30") == "2026-11-29T13:30:00+08:00"
    assert (
        testfeed.normalize_published_at("2026-11-29 13:30")
        == "2026-11-29T13:30:00+08:00"
    )
    assert (
        testfeed.normalize_published_at("2026-11-29T05:30:00+00:00")
        == "2026-11-29T13:30:00+08:00"
    )
    assert testfeed.normalize_published_at("")  # 空 → 当前时间


def test_parse_key() -> None:
    assert testfeed.parse_key("test:7") == 7
    assert testfeed.parse_key("test:abc") is None
    assert testfeed.parse_key("other:7") is None
    assert testfeed.parse_key("") is None


# ---------------------------------------------------------------- 存取


def test_publish_then_list(database: Path) -> None:
    conn = make_conn(database)
    try:
        item = testfeed.publish(conn, title="第一篇", body_md="# 标题\n\n正文。")
        assert item["id"] == "test:1"
        assert item["body_suffix"] == "/v1/test/body/test:1"
        assert item["published_at"].endswith("+08:00")
        assert item["summary"] == "正文。"
        assert len(testfeed.list_articles(conn)) == 1
    finally:
        conn.close()


def test_publish_requires_title_and_body(database: Path) -> None:
    conn = make_conn(database)
    try:
        with pytest.raises(ValueError):
            testfeed.publish(conn, title="  ", body_md="正文")
        with pytest.raises(ValueError):
            testfeed.publish(conn, title="标题", body_md="   ")
    finally:
        conn.close()


def test_list_is_newest_first(database: Path) -> None:
    conn = make_conn(database)
    try:
        testfeed.publish(
            conn, title="旧", body_md="a", published_at="2026-11-20T10:00"
        )
        testfeed.publish(
            conn, title="新", body_md="b", published_at="2026-11-29T10:00"
        )
        assert [item["title"] for item in testfeed.list_articles(conn)] == ["新", "旧"]
    finally:
        conn.close()


def test_delete_and_clear(database: Path) -> None:
    conn = make_conn(database)
    try:
        first = testfeed.publish(conn, title="一", body_md="a")
        second = testfeed.publish(conn, title="二", body_md="b")

        assert testfeed.delete_article(conn, first["id"]) is True
        assert testfeed.delete_article(conn, first["id"]) is False
        assert testfeed.body_text(conn, first["id"]) is None
        assert [item["id"] for item in testfeed.list_articles(conn)] == [second["id"]]

        assert testfeed.clear_all(conn) == 1
        assert testfeed.list_articles(conn) == []
    finally:
        conn.close()


def test_ids_are_not_reused_after_delete(database: Path) -> None:
    """删除后重发必须是新 id，否则客户端会把它当成同一条去重掉。"""

    conn = make_conn(database)
    try:
        first = testfeed.publish(conn, title="一", body_md="a")
        testfeed.delete_article(conn, first["id"])
        second = testfeed.publish(conn, title="一（重发）", body_md="a")
        assert second["id"] != first["id"]
    finally:
        conn.close()


def test_cap_keeps_newest(database: Path) -> None:
    conn = make_conn(database)
    try:
        for index in range(testfeed.MAX_ARTICLES + 5):
            testfeed.publish(conn, title=f"第 {index} 篇", body_md="正文")
        items = testfeed.list_articles(conn)
        assert len(items) == testfeed.MAX_ARTICLES
        assert items[0]["title"] == f"第 {testfeed.MAX_ARTICLES + 4} 篇"
    finally:
        conn.close()


# ---------------------------------------------------------------- HTTP 接口


def test_api_lists_and_serves_markdown_body(database: Path) -> None:
    conn = make_conn(database)
    try:
        item = testfeed.publish(
            conn,
            title="联调文章",
            body_md="# 标题\n\n第一段。\n\n第二段。",
        )
    finally:
        conn.close()

    with make_api_client(database) as client:
        listing = client.get("/v1/test/posts", headers={"X-API-Key": KEY})
        assert listing.status_code == 200
        data = listing.json()
        assert data["ok"] is True and data["mode"] == "test"
        assert data["items"][0]["id"] == item["id"]

        body = client.get(item["body_suffix"], headers={"X-API-Key": KEY})
        assert body.status_code == 200
        assert body.headers["content-type"].startswith("text/markdown")
        assert body.text == "# 标题\n\n第一段。\n\n第二段。"


def test_api_requires_key(database: Path) -> None:
    with make_api_client(database) as client:
        assert client.get("/v1/test/posts").status_code == 401
        assert client.get("/v1/test/body/test:1").status_code == 401


def test_api_body_404_for_missing_or_bad_key(database: Path) -> None:
    with make_api_client(database) as client:
        response = client.get("/v1/test/body/test:999", headers={"X-API-Key": KEY})
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "not_found"

        response = client.get("/v1/test/body/nonsense", headers={"X-API-Key": KEY})
        assert response.status_code == 404


def test_test_channel_does_not_leak_into_posts(database: Path) -> None:
    """测试文章不能出现在 /v1/posts，也不能改 stats。"""

    conn = make_conn(database)
    try:
        testfeed.publish(conn, title="不该出现", body_md="正文")
    finally:
        conn.close()

    with make_api_client(database) as client:
        posts = client.get("/v1/posts", headers={"X-API-Key": KEY}).json()
        accounts = client.get("/v1/accounts", headers={"X-API-Key": KEY}).json()

    assert posts["count"] == 0
    assert posts["stats"]["total"] == 0
    assert accounts["count"] == 0


# ---------------------------------------------------------------- 控制台


def test_admin_publish_list_delete(database: Path, tmp_path: Path) -> None:
    with make_admin_client(database, tmp_path) as client:
        created = client.post(
            "/api/test/articles",
            json={"title": "控制台发布", "body_md": "第一段。", "summary": None},
        )
        assert created.status_code == 200
        item = created.json()["item"]
        assert item["id"] == "test:1"

        listing = client.get("/api/test/articles").json()
        assert listing["count"] == 1

        detail = client.get(f"/api/test/articles/{item['id']}").json()
        assert detail["item"]["body_md"] == "第一段。"

        deleted = client.delete(f"/api/test/articles/{item['id']}")
        assert deleted.status_code == 200
        assert client.get("/api/test/articles").json()["count"] == 0


def test_admin_rejects_empty_fields(database: Path, tmp_path: Path) -> None:
    with make_admin_client(database, tmp_path) as client:
        response = client.post(
            "/api/test/articles", json={"title": "  ", "body_md": "正文"}
        )
        assert response.status_code == 400


def test_admin_clear_all(database: Path, tmp_path: Path) -> None:
    with make_admin_client(database, tmp_path) as client:
        client.post("/api/test/articles", json={"title": "一", "body_md": "a"})
        client.post("/api/test/articles", json={"title": "二", "body_md": "b"})
        cleared = client.delete("/api/test/articles").json()
        assert cleared["removed"] == 2
        assert client.get("/api/test/articles").json()["count"] == 0
