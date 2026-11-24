"""`/v1/feed` 的 `total` 与 `/v1/posts` 的 `stats` 必须和 `items` 同口径。

## 背景

2026-11-24 前的实现：`items` 走 `ROW_NUMBER() OVER (PARTITION BY body_key)`
去重，而 `total` / `stats` 是原始 `COUNT(*)`。一旦同一篇博达文章进了两个
account（`/c<栏目>a<文章id>/page.htm` 里 `a<id>` 相同），
`total` 就会大于实际能翻出来的条数。

当前库里 877 篇、0 组重复，所以以前从没暴露。这些测试用**真实重复数据**
把口径钉死。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import db as dbmod
from app.api import build_router, install_error_handlers


KEY = "test-key"


def make_client(database: Path) -> TestClient:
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


def seed_cross_account_duplicate(tmp_path: Path) -> Path:
    """同一篇博达通知发在两个部门下（`a900001` 相同，栏目号不同）。

    这正是实测到过的真实情况：同一通知同时出现在教务处「通知公告」
    和「考试管理」两个栏目里。
    """

    db_file = tmp_path / "dup.db"
    dbmod.init_db(db_file)
    conn = dbmod.connect(db_file)
    now = dbmod.now_iso()

    dbmod.upsert_account(conn, "site", "jwc", "教务处", now)
    dbmod.upsert_account(conn, "site", "hq", "后勤", now)
    dbmod.upsert_account(conn, "wechat", "MP_WXS_1", "杭电学生", now)

    # 同一篇通知：a900001，两个栏目号
    dbmod.upsert_article(
        conn, "jwc", "a900001",
        {
            "url": "https://jwc.hdu.edu.cn/2026/1119/c13022a900001/page.htm",
            "title": "同一篇通知（教务处版）",
            "published_at": "2026-11-19T00:00:00+08:00",
        },
        now,
    )
    dbmod.upsert_article(
        conn, "hq", "a900001",
        {
            "url": "https://hq.hdu.edu.cn/2026/1119/c12998a900001/page.htm",
            "title": "同一篇通知（后勤版）",
            "published_at": "2026-11-19T00:00:00+08:00",
        },
        now,
    )
    # 一篇不同的
    dbmod.upsert_article(
        conn, "jwc", "a900002",
        {
            "url": "https://jwc.hdu.edu.cn/2026/1118/c13022a900002/page.htm",
            "title": "另一篇通知",
            "published_at": "2026-11-18T00:00:00+08:00",
        },
        now,
    )
    # 一篇微信
    dbmod.upsert_article(
        conn, "MP_WXS_1", "review-1",
        {
            "url": "https://mp.weixin.qq.com/s/aaa",
            "title": "微信文章",
            "published_at": "2026-11-20T00:00:00+08:00",
        },
        now,
    )
    conn.commit()
    conn.close()
    return db_file


# ---------------------------------------------------------------- /v1/feed

def test_feed_total_matches_deduped_items(tmp_path: Path) -> None:
    """有跨账号重复时，`total` 必须等于去重后的条数。"""

    client = make_client(seed_cross_account_duplicate(tmp_path))
    body = client.get("/v1/feed", headers={"X-API-Key": KEY}).json()

    # 4 行原始数据，但同一篇通知只算一条 → 3 条
    assert body["count"] == 3
    assert body["total"] == 3, "total 不能把重复的那篇算两次"
    assert len(body["items"]) == 3


def test_feed_total_matches_full_pagination(tmp_path: Path) -> None:
    """`total` 应该等于真能一页页翻完的条数。"""

    client = make_client(seed_cross_account_duplicate(tmp_path))
    seen: list[str] = []
    cursor = None
    for _ in range(10):
        params: dict[str, object] = {"limit": 2}
        if cursor:
            params["cursor"] = cursor
        body = client.get(
            "/v1/feed", params=params, headers={"X-API-Key": KEY}
        ).json()
        seen.extend(i["article_key"] for i in body["items"])
        if not body["has_more"]:
            break
        cursor = body["next_cursor"]

    assert len(seen) == len(set(seen)), "翻页不应重复"
    assert len(seen) == body["total"], "翻完的条数应等于 total"


def test_feed_single_account_keeps_no_dedupe_and_total_agrees(
    tmp_path: Path,
) -> None:
    """只选一个 account 时不去重 —— 此时 `total` 也必须跟着不去重。

    否则 `items` 不去重（2 条）、`total` 去重（1 条），又对不上。
    """

    client = make_client(seed_cross_account_duplicate(tmp_path))

    jwc = client.get(
        "/v1/feed", params={"account": "jwc"}, headers={"X-API-Key": KEY}
    ).json()
    assert jwc["count"] == 2          # a900001 + a900002
    assert jwc["total"] == 2

    both = client.get(
        "/v1/feed", params={"account": "jwc,hq"}, headers={"X-API-Key": KEY}
    ).json()
    assert both["count"] == 2         # 去重后：a900001 + a900002
    assert both["total"] == 2


def test_feed_channel_filter_counts_agree(tmp_path: Path) -> None:
    client = make_client(seed_cross_account_duplicate(tmp_path))

    site = client.get(
        "/v1/feed", params={"channel": "site"}, headers={"X-API-Key": KEY}
    ).json()
    assert site["count"] == 2
    assert site["total"] == 2

    wechat = client.get(
        "/v1/feed", params={"channel": "wechat"}, headers={"X-API-Key": KEY}
    ).json()
    assert wechat["count"] == 1
    assert wechat["total"] == 1


# ---------------------------------------------------------------- /v1/posts

def test_posts_stats_excludes_duplicates(tmp_path: Path) -> None:
    """`stats.total` 必须等于去重后的总条数，`by_channel` 之和也一样。"""

    client = make_client(seed_cross_account_duplicate(tmp_path))
    body = client.get("/v1/posts", headers={"X-API-Key": KEY}).json()

    stats = body["stats"]
    assert stats["total"] == 3, "4 行原始数据里有 1 组重复"
    assert sum(stats["by_channel"].values()) == stats["total"]
    assert stats["by_channel"]["site"] == 2   # 去重后
    assert stats["by_channel"]["wechat"] == 1


def test_posts_stats_stable_across_filters(tmp_path: Path) -> None:
    """`stats` 是全库统计，不随 `channel` / `account` 变化。"""

    client = make_client(seed_cross_account_duplicate(tmp_path))

    all_body = client.get("/v1/posts", headers={"X-API-Key": KEY}).json()
    site_body = client.get(
        "/v1/posts", params={"channel": "site"}, headers={"X-API-Key": KEY}
    ).json()

    assert site_body["stats"] == all_body["stats"]
    # 但 count 是当前筛选结果的条数
    assert site_body["count"] == 2
    assert all_body["count"] == 3


def test_posts_total_equals_full_pagination(tmp_path: Path) -> None:
    client = make_client(seed_cross_account_duplicate(tmp_path))
    seen: list[str] = []
    cursor = None
    for _ in range(10):
        params: dict[str, object] = {"limit": 2}
        if cursor:
            params["cursor"] = cursor
        body = client.get(
            "/v1/posts", params=params, headers={"X-API-Key": KEY}
        ).json()
        seen.extend(i["id"] for i in body["items"])
        if not body["has_more"]:
            break
        cursor = body["next_cursor"]

    assert len(seen) == len(set(seen))
    assert len(seen) == body["stats"]["total"]
