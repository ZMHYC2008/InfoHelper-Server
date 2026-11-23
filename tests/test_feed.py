"""`/v1/feed` 和 `/v1/sources` 的测试。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import db as dbmod
from app.api import build_router
from app.feed import (
    article_body_key as make_body_key,
    make_cursor,
    parse_cursor,
)


# ---------------------------------------------------------------- 游标

def test_parse_cursor_valid():
    """游标第二段是 article_key（字符串），不再是自增 id。"""
    assert parse_cursor("2026-11-19T00:00:00+08:00|wechat:MP_WXS_1:r1") == (
        "2026-11-19T00:00:00+08:00",
        "wechat:MP_WXS_1:r1",
    )


def test_parse_cursor_none():
    assert parse_cursor(None) is None
    assert parse_cursor("") is None


def test_parse_cursor_malformed_returns_none():
    """游标是客户端存的，格式坏了当从头开始，不要报错。"""
    assert parse_cursor("garbage") is None
    # 时间或 article_key 有一段为空都不合法
    assert parse_cursor("|site:jwc:a100") is None
    assert parse_cursor("2026-11-19|") is None


def test_make_cursor_roundtrip():
    ts = "2026-11-19T00:00:00+08:00"
    key = "site:jwc:a303037"  # article_key 里带冒号，不能破坏游标
    assert make_cursor(ts, key) == f"{ts}|{key}"
    assert parse_cursor(make_cursor(ts, key)) == (ts, key)


# ---------------------------------------------------------------- 测试夹具

@pytest.fixture()
def seeded(tmp_path: Path):
    """建一个有两渠道数据的库。

    `account_key` 用业务键：微信是 `MP_WXS_<bid>`，官网是部门 key（`jwc` / `computer`）。
    """
    db_file = tmp_path / "t.db"
    dbmod.init_db(db_file)
    conn = dbmod.connect(db_file)
    now = dbmod.now_iso()

    dbmod.upsert_account(conn, "wechat", "MP_WXS_1", "杭电学生", now)
    dbmod.upsert_account(conn, "site", "jwc", "教务处·通知公告", now)
    dbmod.upsert_account(conn, "site", "computer", "计算机学院·通知公告", now)

    dbmod.upsert_article(
        conn,
        "MP_WXS_1",
        "review-1",
        {
            "url": "https://mp.weixin.qq.com/s/aaa",
            "title": "微信文章一",
            "summary": "摘要",
            "published_at": "2026-11-20T10:00:00+08:00",
        },
        now,
    )
    dbmod.upsert_article(
        conn,
        "jwc",
        "a303037",
        {
            "url": "https://jwc.hdu.edu.cn/2026/1119/c13022a303037/page.htm",
            "title": "教务通知",
            "summary": "教务摘要",
            "published_at": "2026-11-19T00:00:00+08:00",
            "cover_url": "https://jwc.hdu.edu.cn/_upload/article/x.jpg",
        },
        now,
    )
    dbmod.upsert_article(
        conn,
        "computer",
        "a302544",
        {
            "url": "https://computer.hdu.edu.cn/2026/1102/c12269a302544/page.htm",
            "title": "学院通知",
            "summary": "学院摘要",
            "published_at": "2026-11-18T00:00:00+08:00",
        },
        now,
    )
    conn.commit()
    conn.close()
    return db_file


@pytest.fixture()
def client(seeded):
    """带鉴权的 TestClient，配置用最小假对象。"""
    from fastapi import FastAPI

    from app.api import build_router

    class FakeClient:
        api_key = "test-key"

    class FakePaths:
        db_file = seeded

    class FakeConfig:
        client = FakeClient()
        paths = FakePaths()

    app = FastAPI()
    from app.api import install_error_handlers
    install_error_handlers(app)
    app.include_router(build_router(FakeConfig()))  # type: ignore[arg-type]
    return TestClient(app)


# ---------------------------------------------------------------- /v1/feed

def test_feed_endpoint_requires_key(client):
    assert client.get("/v1/feed").status_code == 401


def test_feed_endpoint_returns_all(client):
    r = client.get("/v1/feed", headers={"X-API-Key": "test-key"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["count"] == 3
    assert body["total"] == 3
    titles = [i["title"] for i in body["items"]]
    assert titles == ["微信文章一", "教务通知", "学院通知"]


def test_feed_endpoint_channel_filter(client):
    r = client.get(
        "/v1/feed?channel=site", headers={"X-API-Key": "test-key"}
    )
    body = r.json()
    assert body["count"] == 2
    # item 不再带 channel；用 source_key 判断来源
    assert {item["source_key"] for item in body["items"]} == {"jwc", "computer"}
    assert [item["title"] for item in body["items"]] == ["教务通知", "学院通知"]


def test_feed_endpoint_pagination(client):
    r1 = client.get(
        "/v1/feed?limit=2", headers={"X-API-Key": "test-key"}
    )
    b1 = r1.json()
    assert len(b1["items"]) == 2
    assert b1["has_more"] is True
    cursor = b1["next_cursor"]
    assert cursor

    r2 = client.get(
        f"/v1/feed?limit=2&cursor={cursor}", headers={"X-API-Key": "test-key"}
    )
    b2 = r2.json()
    assert len(b2["items"]) == 1
    assert b2["has_more"] is False
    assert b2["items"][0]["title"] == "学院通知"


def test_feed_endpoint_bad_cursor_starts_over(client):
    """坏游标不报错，当从头开始。"""
    r = client.get(
        "/v1/feed?cursor=garbage", headers={"X-API-Key": "test-key"}
    )
    assert r.status_code == 200
    assert r.json()["count"] == 3


def test_feed_endpoint_account_filter(client):
    r = client.get(
        "/v1/feed?account=computer", headers={"X-API-Key": "test-key"}
    )
    body = r.json()
    assert body["count"] == 1
    assert body["items"][0]["title"] == "学院通知"


def test_feed_endpoint_item_has_source_key_only(client):
    """v3：item 只有一个来源指向 `source_key`，不再带 channel/account_name。"""
    r = client.get("/v1/feed", headers={"X-API-Key": "test-key"})
    item = r.json()["items"][0]

    assert item["source_key"] == "MP_WXS_1"
    assert item["article_key"] == "MP_WXS_1:review-1"
    assert "cursor" in item
    assert "channel" not in item
    assert "account_name" not in item
    assert "dedupe_key" not in item


def test_posts_endpoint_item_has_id_and_source_key_only(client):
    """v3：`/v1/posts` 去掉 sender 对象，来源只有 `source_key`。"""

    body = client.get("/v1/posts", headers={"X-API-Key": "test-key"}).json()

    assert body["count"] == 3
    item = body["items"][0]
    assert item["id"] == "MP_WXS_1:review-1"
    assert item["source_key"] == "MP_WXS_1"
    assert item["kind"] == "article"
    assert "sender" not in item
    assert "channel" not in item
    assert item["title"] == "微信文章一"
    assert "cursor" in item


def test_sources_endpoint_lists_colleges(client):
    r = client.get("/v1/sources", headers={"X-API-Key": "test-key"})
    assert r.status_code == 200
    body = r.json()
    assert body["channel"] == "site"
    assert "计算机学院" in body["colleges"]
    # 一个部门 = 一个可订阅单位
    keys = {i["account_key"] for i in body["items"]}
    assert "jwc" in keys
    assert "computer" in keys
    # 校级部门是默认订阅
    assert "jwc" in body["defaults"]
    assert "computer" not in body["defaults"]


def test_sources_endpoint_marks_college_departments(client):
    r = client.get("/v1/sources", headers={"X-API-Key": "test-key"})
    items = {i["account_key"]: i for i in r.json()["items"]}
    assert items["computer"]["is_college"] is True
    assert items["computer"]["college"] == "计算机学院"
    assert items["jwc"]["is_college"] is False


def test_feed_query_filters_site_only(seeded):
    """直接测 db 层，绕开鉴权。"""
    from app.feed import select_feed

    conn = dbmod.connect(seeded)
    try:
        rows = select_feed(
            conn, channel="site", account_keys=None, cursor=None, limit=10
        )
    finally:
        conn.close()

    assert len(rows) == 2
    # article 行不再有 channel；来源看 account_key
    assert {row["account_key"] for row in rows} == {"jwc", "computer"}
    # 按发布时间倒序
    assert rows[0]["title"] == "教务通知"
    assert rows[1]["title"] == "学院通知"


def test_feed_query_filters_one_account(seeded):
    from app.feed import select_feed

    conn = dbmod.connect(seeded)
    try:
        rows = select_feed(
            conn,
            channel="site",
            account_keys=["computer"],
            cursor=None,
            limit=10,
        )
    finally:
        conn.close()

    assert len(rows) == 1
    assert rows[0]["title"] == "学院通知"


def test_feed_query_all_channels_sorted(seeded):
    from app.feed import select_feed

    conn = dbmod.connect(seeded)
    try:
        rows = select_feed(
            conn, channel=None, account_keys=None, cursor=None, limit=10
        )
    finally:
        conn.close()

    assert [r["title"] for r in rows] == ["微信文章一", "教务通知", "学院通知"]


def test_feed_cursor_pagination(seeded):
    """用第一页最后一条的游标取第二页，不能重复也不能漏。"""
    from app.feed import make_cursor, select_feed

    conn = dbmod.connect(seeded)
    try:
        page1 = select_feed(
            conn, channel=None, account_keys=None, cursor=None, limit=2
        )
        assert len(page1) == 2
        last = page1[-1]
        # 游标 = (published_at, article_key)；article_key 是字符串
        cursor = parse_cursor(
            make_cursor(last["sort_key"], last["article_key"])
        )

        page2 = select_feed(
            conn, channel=None, account_keys=None, cursor=cursor, limit=2
        )
    finally:
        conn.close()

    assert len(page2) == 1
    assert page2[0]["title"] == "学院通知"
    assert page2[0]["article_key"] not in {r["article_key"] for r in page1}


def test_feed_count(seeded):
    from app.feed import count_feed

    conn = dbmod.connect(seeded)
    try:
        assert count_feed(conn, channel=None, account_keys=None) == 3
        assert count_feed(conn, channel="site", account_keys=None) == 2
    finally:
        conn.close()


# ---------------------------------------------------------------- /v1/sources

def test_list_site_sources(seeded):
    from app.feed import list_site_sources

    conn = dbmod.connect(seeded)
    try:
        rows = list_site_sources(conn)
    finally:
        conn.close()

    names = {r["display_name"] for r in rows}
    assert "教务处·通知公告" in names
    assert "计算机学院·通知公告" in names
    # 附带文章数
    counts = {r["display_name"]: r["articles"] for r in rows}
    assert counts["教务处·通知公告"] == 1


# ---------------------------------------------------------------- 跨栏目去重

def test_article_body_key_uses_boda_article_id_in_url():
    """同一篇文章发在不同的栏目 URL 里，博达文章 id 相同。"""
    a = make_body_key(
        "https://jwc.hdu.edu.cn/2026/1116/c13022a302913/page.htm",
        "site:jwc:a302913",
    )
    b = make_body_key(
        "https://jwc.hdu.edu.cn/2026/1116/c13475a302913/page.htm",
        "site:jwc:a302913",
    )
    assert a == b == "a302913"


def test_article_body_key_falls_back_to_article_key():
    """URL 里没有博达文章 id 时，退回 article_key（字符串，不再转 int）。"""
    assert (
        make_body_key("https://x.edu.cn/other.htm", "MP_WXS_1:review-1")
        == "#MP_WXS_1:review-1"
    )


def test_article_body_key_does_not_use_title():
    """不同文章可能同标题，不能按标题去重。"""
    a = make_body_key("https://x/2026/1119/c1a100/page.htm", "site:jwc:a100")
    b = make_body_key("https://x/2026/1119/c1a101/page.htm", "site:jwc:a101")
    assert a != b


@pytest.fixture()
def dup_db(tmp_path: Path):
    """一篇文章被两个部门转发（URL 不同但 `a<id>` 相同）。"""
    db_file = tmp_path / "dup.db"
    dbmod.init_db(db_file)
    conn = dbmod.connect(db_file)
    now = dbmod.now_iso()

    dbmod.upsert_account(conn, "site", "jwc", "教务处", now)
    dbmod.upsert_account(conn, "site", "hq", "后勤服务中心", now)

    fields = {
        "url": "https://jwc.hdu.edu.cn/2026/1116/c13022a302913/page.htm",
        "title": "关于参加四六级口语考试的通知",
        "summary": "考试安排",
        "published_at": "2026-11-16T00:00:00+08:00",
    }
    dbmod.upsert_article(conn, "jwc", "a302913", dict(fields), now)

    fields2 = dict(fields)
    fields2["url"] = (
        "https://hq.hdu.edu.cn/2026/1116/c12998a302913/page.htm"
    )
    dbmod.upsert_article(conn, "hq", "a302913", fields2, now)

    # 另一篇标题相同但其实是不同文章（后勤发过两次"处理废旧物资"）
    fields3 = {
        "url": "https://hq.hdu.edu.cn/2026/1027/c12998a302314/page.htm",
        "title": "关于参加四六级口语考试的通知",  # 故意同标题
        "published_at": "2026-10-27T00:00:00+08:00",
    }
    dbmod.upsert_article(conn, "hq", "a302314", fields3, now)

    conn.commit()
    conn.close()
    return db_file


def test_feed_dedupes_cross_column_duplicate(dup_db):
    from app.feed import select_feed

    conn = dbmod.connect(dup_db)
    try:
        rows = select_feed(
            conn, channel="site", account_keys=None, cursor=None, limit=10
        )
    finally:
        conn.close()

    # 3 篇入库，其中 2 篇是同一文章 → 只出 2 条
    assert len(rows) == 2
    keys = [make_body_key(r["url"], r["article_key"]) for r in rows]
    assert len(keys) == len(set(keys))


def test_feed_keeps_same_title_different_article(dup_db):
    """同标题但文章 id 不同的，都要保留。"""
    from app.feed import select_feed

    conn = dbmod.connect(dup_db)
    try:
        rows = select_feed(
            conn, channel="site", account_keys=None, cursor=None, limit=10
        )
    finally:
        conn.close()

    keys = {make_body_key(r["url"], r["article_key"]) for r in rows}
    assert "a302913" in keys
    assert "a302314" in keys


@pytest.mark.parametrize("route", ["feed", "posts"])
def test_deduplication_precedes_pagination(client, seeded, route):
    now = dbmod.now_iso()
    conn = dbmod.connect(seeded)
    try:
        # 重复项多于旧方案的固定超取量；同秒按 article_key 决定代表。
        for n in range(8):
            key = f"dept-{n}"
            dbmod.upsert_account(conn, "site", key, key, now)
            dbmod.upsert_article(
                conn, key, "a1234",
                {
                    "url": f"https://{key}.hdu.edu.cn/c{n}a1234/page.htm",
                    "published_at": "2026-11-20T00:00:00+08:00",
                },
                now,
            )
        conn.commit()
    finally:
        conn.close()

    headers = {"X-API-Key": "test-key"}
    params = {"limit": 1, "channel": "site"}
    for key, has_more in [
        ("dept-7:a1234", True),
        ("jwc:a303037", True),
        ("computer:a302544", False),
    ]:
        response = client.get(f"/v1/{route}", headers=headers, params=params)
        assert response.status_code == 200
        page = response.json()
        id_field = "article_key" if route == "feed" else "id"
        assert [item[id_field] for item in page["items"]] == [key]
        assert page["has_more"] is has_more
        params["cursor"] = page["next_cursor"]

    empty = client.get(f"/v1/{route}", headers=headers, params=params).json()
    assert empty["items"] == []
    assert empty["next_cursor"] is None
    assert empty["has_more"] is False


# ---------------------------------------------------------------- 学院校验

def test_check_college_accepts_known():
    from app.api import _check_college

    assert _check_college("计算机学院") == "计算机学院"


def test_check_college_none_ok():
    from app.api import _check_college

    assert _check_college(None) is None
    assert _check_college("") is None


def test_check_college_rejects_unknown():
    from app.api import ApiError, _check_college

    with pytest.raises(ApiError) as exc:
        _check_college("不存在的学院")
    assert exc.value.code == "unknown_college"
    assert exc.value.status == 400


# ---------------------------------------------------------------- channel 校验

def test_supported_channels_includes_site():
    from app.api import SUPPORTED_CHANNELS

    assert "wechat" in SUPPORTED_CHANNELS
    assert "site" in SUPPORTED_CHANNELS


def test_check_channel_accepts_site():
    from app.api import _check_channel

    assert _check_channel("site") == "site"
    assert _check_channel("SITE") == "site"


def test_check_channel_rejects_job_site():
    """就业网是第三方系统，不是我们的渠道。"""
    from app.api import ApiError, _check_channel

    with pytest.raises(ApiError):
        _check_channel("job")
