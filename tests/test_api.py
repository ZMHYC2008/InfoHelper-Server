"""`/v1` 接口测试：鉴权、游标、最新 N 篇、注册公众号。"""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import (
    AppConfig,
    ClientConfig,
    GiteeConfig,
    NatappConfig,
    PathsConfig,
    SealConfig,
    SecurityConfig,
    ServerConfig,
    SiteConfig,
    WechrssConfig,
)
from app.db import (
    apply_enrichment,
    connect,
    find_account,
    init_db,
    mark_synced,
    now_iso,
    set_account_meta,
    upsert_account,
    upsert_article,
)
from app.health import create_app
from app.state import State

API_KEY = "test-api-key"


def make_config(
    tmp_path: Path, *, site: SiteConfig | None = None
) -> AppConfig:
    return AppConfig(
        server=ServerConfig(host="127.0.0.1", port=8000),
        natapp=NatappConfig(exe="natapp.exe", authtoken="tok", log_stdout=True),
        gitee=GiteeConfig(
            enabled=False,
            api_base="https://gitee.com/api/v5",
            owner="o",
            repo="r",
            branch="master",
            path="endpoint.json",
            access_token="t",
        ),
        wechrss=WechrssConfig(
            credentials=tmp_path / "credentials.json",
            ingest_interval_seconds=30,
        ),
        seal=SealConfig(passphrase="passphrase123", pbkdf2_iterations=10000),
        client=ClientConfig(api_key=API_KEY, service_id="service-id"),
        security=SecurityConfig(
            enabled=False,
            log_requests=False,
            requests_per_minute=120,
            account_requests_per_minute=10,
            unauthorized_limit=20,
            unauthorized_window_seconds=600,
            ban_seconds=3600,
            log_retention_days=30,
        ),
        site=site or SiteConfig(False, tmp_path / "index.html"),
        paths=PathsConfig(
            data_dir=tmp_path / "data",
            state_file=tmp_path / "data" / "state.json",
            db_file=tmp_path / "data" / "info.db",
            log_dir=tmp_path / "logs",
        ),
    )


def make_client(
    tmp_path: Path,
    *,
    site: SiteConfig | None = None,
) -> tuple[TestClient, AppConfig]:
    config = make_config(tmp_path, site=site)
    app = create_app(config, State(service_id="service-id"))
    return TestClient(app), config


def seed(tmp_path: Path, config: AppConfig) -> str:
    """建一个公众号 + 5 篇文章，feed.seq 依次为 1..5。返回 account_key。"""

    init_db(config.paths.db_file)
    conn = connect(config.paths.db_file)
    try:
        upsert_account(conn, "wechat", "MP_WXS_1", "测试号", now_iso())
        for i in range(1, 6):
            upsert_article(
                conn,
                "MP_WXS_1",
                f"review-{i}",
                {
                    "url": f"https://mp.weixin.qq.com/s/{i}",
                    "url_status": "ready",
                    "title": f"标题{i}",
                    "summary": f"摘要{i}",
                    "cover_url": f"https://img.example.com/{i}.jpg",
                    "published_at": f"2026-11-0{i}T09:00:00+08:00",
                },
                f"2026-11-06T10:00:0{i}+08:00",
            )
        conn.commit()
        return "MP_WXS_1"
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 鉴权
# ---------------------------------------------------------------------------


def test_healthz_does_not_require_api_key(tmp_path: Path) -> None:
    client, _ = make_client(tmp_path)

    response = client.get("/healthz")

    assert response.status_code == 200
    assert response.json()["service_id"] == "service-id"


def test_root_serves_personal_site_when_enabled(tmp_path: Path) -> None:
    index = tmp_path / "index.html"
    index.write_text(
        "<!doctype html><html><body><h1>我的主页</h1></body></html>",
        encoding="utf-8",
    )
    client, _ = make_client(tmp_path, site=SiteConfig(True, index))

    response = client.get("/")

    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "我的主页" in response.text
    # 个人网站不能影响健康检查和 API
    assert client.get("/healthz").status_code == 200


def test_root_returns_json_when_site_disabled(tmp_path: Path) -> None:
    client, _ = make_client(tmp_path)

    response = client.get("/")

    assert response.status_code == 200
    assert response.json()["service"] == "infohelper-local-server"


def test_root_missing_site_file_returns_404(tmp_path: Path) -> None:
    client, _ = make_client(
        tmp_path, site=SiteConfig(True, tmp_path / "missing.html")
    )

    response = client.get("/")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "site_not_found"


@pytest.mark.parametrize(
    "headers",
    [{}, {"X-API-Key": "wrong-key"}],
)
def test_v1_requires_api_key(tmp_path: Path, headers: dict[str, str]) -> None:
    client, _ = make_client(tmp_path)

    articles = client.get(
        "/v1/articles/latest", params={"account": "MP_WXS_1"}, headers=headers
    )
    accounts = client.post(
        "/v1/accounts", json={"book_id": "MP_WXS_1"}, headers=headers
    )

    for response in (articles, accounts):
        assert response.status_code == 401
        assert response.json() == {
            "ok": False,
            "error": {"code": "unauthorized", "message": "invalid api key"},
        }


# ---------------------------------------------------------------------------
# 账号解析 / 参数校验
# ---------------------------------------------------------------------------


def test_account_can_be_resolved_by_key_or_name(tmp_path: Path) -> None:
    client, config = make_client(tmp_path)
    seed(tmp_path, config)

    by_key = client.get(
        "/v1/articles/latest",
        params={"account": "MP_WXS_1"},
        headers={"X-API-Key": API_KEY},
    )
    by_name = client.get(
        "/v1/articles/latest",
        params={"account": "测试号"},
        headers={"X-API-Key": API_KEY},
    )

    assert by_key.status_code == 200
    assert by_name.status_code == 200
    # v3：外层只给唯一指向 account_key，不再有 account 对象
    assert by_key.json()["account_key"] == "MP_WXS_1"
    assert by_name.json()["account_key"] == "MP_WXS_1"
    assert "account" not in by_key.json()


def test_unregistered_account_returns_404(tmp_path: Path) -> None:
    client, config = make_client(tmp_path)
    seed(tmp_path, config)

    response = client.get(
        "/v1/articles",
        params={"account": "不存在的号"},
        headers={"X-API-Key": API_KEY},
    )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "account_not_registered"


def test_paused_account_is_still_readable(tmp_path: Path) -> None:
    """v3 没有 active：暂停抓取（next_sync_at 为空）不影响读接口。"""

    client, config = make_client(tmp_path)
    account_key = seed(tmp_path, config)

    conn = connect(config.paths.db_file)
    try:
        set_account_meta(conn, account_key, clear_next=True)
        assert find_account(conn, account_key)["next_sync_at"] is None
    finally:
        conn.close()

    response = client.get(
        "/v1/articles/latest",
        params={"account": account_key},
        headers={"X-API-Key": API_KEY},
    )

    assert response.status_code == 200
    assert response.json()["count"] == 5

    # 重新排期后照样能读
    conn = connect(config.paths.db_file)
    try:
        set_account_meta(conn, account_key, next_sync_at=now_iso())
    finally:
        conn.close()

    assert (
        client.get(
            "/v1/articles/latest",
            params={"account": account_key},
            headers={"X-API-Key": API_KEY},
        ).status_code
        == 200
    )


def test_ambiguous_name_returns_409(tmp_path: Path) -> None:
    client, config = make_client(tmp_path)
    seed(tmp_path, config)

    conn = connect(config.paths.db_file)
    try:
        upsert_account(conn, "wechat", "MP_WXS_2", "测试号", now_iso())
        conn.commit()
    finally:
        conn.close()

    response = client.get(
        "/v1/articles/latest",
        params={"account": "测试号"},
        headers={"X-API-Key": API_KEY},
    )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "account_ambiguous"


@pytest.mark.parametrize(
    "params,code",
    [
        ({"account": "MP_WXS_1", "limit": 0}, "bad_request"),
        ({"account": "MP_WXS_1", "limit": 201}, "bad_request"),
        ({"account": "MP_WXS_1", "cursor": -1}, "bad_request"),
        ({"account": "MP_WXS_1", "channel": "weibo"}, "unsupported_channel"),
        ({}, "bad_request"),
    ],
)
def test_bad_query_parameters(
    tmp_path: Path, params: dict[str, Any], code: str
) -> None:
    client, config = make_client(tmp_path)
    seed(tmp_path, config)

    response = client.get(
        "/v1/articles",
        params=params,
        headers={"X-API-Key": API_KEY},
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == code


# ---------------------------------------------------------------------------
# 最新 N 篇
# ---------------------------------------------------------------------------


def test_latest_rows_and_cursor_share_snapshot(tmp_path: Path, monkeypatch) -> None:
    from app import api
    from app.db import upsert_article

    client, config = make_client(tmp_path)
    account = seed(tmp_path, config)
    original = api.max_feed_seq

    def read_and_insert(conn, key):
        cursor = original(conn, key)
        writer = connect(config.paths.db_file)
        try:
            with writer:
                upsert_article(writer, key, "interleaved", {}, now_iso())
        finally:
            writer.close()
        return cursor

    monkeypatch.setattr(api, "max_feed_seq", read_and_insert)
    response = client.get(
        "/v1/articles/latest", params={"account": account},
        headers={"X-API-Key": API_KEY},
    )
    assert response.status_code == 200
    page = response.json()
    assert page["items"][-1]["seq"] == page["cursor"]

    monkeypatch.setattr(api, "max_feed_seq", original)
    delta = client.get(
        "/v1/articles", params={"account": account, "cursor": page["cursor"]},
        headers={"X-API-Key": API_KEY},
    )
    assert delta.status_code == 200
    assert [item["article_key"] for item in delta.json()["items"]] == [
        f"{account}:interleaved",
    ]


def test_latest_returns_newest_n_in_ascending_order(tmp_path: Path) -> None:
    client, config = make_client(tmp_path)
    seed(tmp_path, config)
    headers = {"X-API-Key": API_KEY}

    response = client.get(
        "/v1/articles/latest",
        params={"account": "MP_WXS_1", "limit": 2},
        headers=headers,
    )
    data = response.json()

    assert response.status_code == 200
    # 返回最新 2 篇（review-4、review-5），顺序仍是 seq 升序
    assert [item["article_key"] for item in data["items"]] == [
        "MP_WXS_1:review-4",
        "MP_WXS_1:review-5",
    ]
    assert [item["seq"] for item in data["items"]] == [4, 5]
    assert data["cursor"] == 5
    assert data["has_older"] is True
    assert data["count"] == 2
    assert data["latest_ingested_at"] is not None

    all_response = client.get(
        "/v1/articles/latest",
        params={"account": "MP_WXS_1", "limit": 10},
        headers=headers,
    ).json()

    assert all_response["count"] == 5
    assert all_response["has_older"] is False
    assert all_response["items"][0]["article_key"] == "MP_WXS_1:review-1"


def test_latest_empty_account(tmp_path: Path) -> None:
    client, config = make_client(tmp_path)
    init_db(config.paths.db_file)
    conn = connect(config.paths.db_file)
    try:
        upsert_account(conn, "wechat", "MP_WXS_EMPTY", "空号", now_iso())
        conn.commit()
    finally:
        conn.close()

    data = client.get(
        "/v1/articles/latest",
        params={"account": "MP_WXS_EMPTY"},
        headers={"X-API-Key": API_KEY},
    ).json()

    assert data["ok"] is True
    assert data["count"] == 0
    assert data["items"] == []
    assert data["cursor"] == 0
    assert data["has_older"] is False
    assert data["latest_ingested_at"] is None


# ---------------------------------------------------------------------------
# 增量拉取
# ---------------------------------------------------------------------------


def test_incremental_cursor_walks_forward(tmp_path: Path) -> None:
    client, config = make_client(tmp_path)
    seed(tmp_path, config)
    headers = {"X-API-Key": API_KEY}

    first = client.get(
        "/v1/articles",
        params={"account": "MP_WXS_1", "cursor": 0, "limit": 2},
        headers=headers,
    ).json()
    assert [item["seq"] for item in first["items"]] == [1, 2]
    assert first["next_cursor"] == 2
    assert first["has_more"] is True

    second = client.get(
        "/v1/articles",
        params={"account": "MP_WXS_1", "cursor": 2, "limit": 10},
        headers=headers,
    ).json()
    assert [item["seq"] for item in second["items"]] == [3, 4, 5]
    assert second["next_cursor"] == 5
    assert second["has_more"] is False

    empty = client.get(
        "/v1/articles",
        params={"account": "MP_WXS_1", "cursor": 5, "limit": 10},
        headers=headers,
    ).json()
    assert empty["items"] == []
    assert empty["next_cursor"] == 5
    assert empty["has_more"] is False
    assert empty["latest_ingested_at"] is None


def test_cursor_beyond_max_returns_410(tmp_path: Path) -> None:
    client, config = make_client(tmp_path)
    seed(tmp_path, config)

    response = client.get(
        "/v1/articles",
        params={"account": "MP_WXS_1", "cursor": 99},
        headers={"X-API-Key": API_KEY},
    )

    assert response.status_code == 410
    assert response.json()["error"]["code"] == "cursor_gone"


def test_enrichment_does_not_create_event(tmp_path: Path) -> None:
    """手动补全只改文章，**不发 feed 事件**（已经没有 updated 事件）。"""
    client, config = make_client(tmp_path)
    seed(tmp_path, config)
    headers = {"X-API-Key": API_KEY}
    article_key = "MP_WXS_1:review-5"

    conn = connect(config.paths.db_file)
    try:
        # 模拟抓取时没有摘要的文章
        conn.execute(
            "UPDATE article SET summary = NULL, summary_status = 'pending' "
            "WHERE article_key = ?",
            (article_key,),
        )
        changed = apply_enrichment(
            conn,
            article_key,
            summary="补好的摘要",
            url=None,
            cover_url=None,
            now="2026-11-06T11:00:00+08:00",
        )
        conn.commit()
    finally:
        conn.close()

    assert changed is True

    # 增量接口看不到任何新事件，游标也不动
    data = client.get(
        "/v1/articles",
        params={"account": "MP_WXS_1", "cursor": 5},
        headers=headers,
    ).json()

    assert data["count"] == 0
    assert data["items"] == []
    assert data["next_cursor"] == 5
    assert data["has_more"] is False

    # 但文章本身已经是补好的值
    latest = client.get(
        "/v1/articles/latest",
        params={"account": "MP_WXS_1", "limit": 1},
        headers=headers,
    ).json()
    assert latest["items"][0]["article_key"] == article_key
    assert latest["items"][0]["summary"] == "补好的摘要"
    assert latest["items"][0]["kind"] == "new"
    assert latest["cursor"] == 5

    post = client.get(f"/v1/posts/{article_key}", headers=headers).json()
    assert post["post"]["id"] == article_key
    assert post["post"]["summary"] == "补好的摘要"


def test_item_payload_shape(tmp_path: Path) -> None:
    client, config = make_client(tmp_path)
    seed(tmp_path, config)

    item = client.get(
        "/v1/articles/latest",
        params={"account": "MP_WXS_1", "limit": 1},
        headers={"X-API-Key": API_KEY},
    ).json()["items"][0]

    assert set(item) == {
        "seq",
        "kind",
        "article_key",
        "url",
        "url_status",
        "title",
        "summary",
        "summary_status",
        "cover_url",
        "published_at",
        "first_seen_at",
        "ingested_at",
    }
    assert item["article_key"] == "MP_WXS_1:review-5"
    assert item["kind"] == "new"
    assert item["url"] == "https://mp.weixin.qq.com/s/5"
    assert item["url_status"] == "ready"
    assert item["title"] == "标题5"


# ---------------------------------------------------------------------------
# 注册公众号（内化：不再转发 wechrss）
# ---------------------------------------------------------------------------


def _biz_link(bid: str) -> str:
    """造一个带 `__biz` 的长链：解析它不需要任何网络请求。"""

    biz = base64.b64encode(bid.encode("utf-8")).decode("ascii")
    return f"https://mp.weixin.qq.com/s?__biz={biz}&mid=1&idx=1&sn=abc"


def test_post_account_by_book_id_creates_locally(tmp_path: Path) -> None:
    client, config = make_client(tmp_path)
    headers = {"X-API-Key": API_KEY}

    response = client.post(
        "/v1/accounts", json={"book_id": "MP_WXS_9"}, headers=headers
    )
    data = response.json()

    assert response.status_code == 200
    assert data["ok"] is True
    assert data["status"] == "added"
    assert data["created_locally"] is True
    # v3：返回体拍平，不再有嵌套 account 对象
    assert set(data) == {
        "ok",
        "status",
        "account_key",
        "name",
        "created_locally",
    }
    assert data["account_key"] == "MP_WXS_9"
    assert data["name"] == "MP_WXS_9"

    conn = connect(config.paths.db_file)
    try:
        row = conn.execute(
            "SELECT * FROM account WHERE account_key = 'MP_WXS_9'"
        ).fetchone()
    finally:
        conn.close()

    assert row is not None
    assert row["channel"] == "wechat"
    assert row["display_name"] == "MP_WXS_9"

    # 再查一次：账号已经能被读接口识别
    latest = client.get(
        "/v1/articles/latest",
        params={"account": "MP_WXS_9"},
        headers=headers,
    )
    assert latest.status_code == 200


def test_post_account_normalizes_numeric_book_id(tmp_path: Path) -> None:
    """纯数字 BID 会被规范成 `MP_WXS_<数字>`。"""
    client, _ = make_client(tmp_path)

    data = client.post(
        "/v1/accounts",
        json={"book_id": " 3073501248 "},
        headers={"X-API-Key": API_KEY},
    ).json()

    assert data["account_key"] == "MP_WXS_3073501248"


def test_post_account_by_link_decodes_biz_without_network(
    tmp_path: Path,
) -> None:
    """长链带 `__biz`：本地 Base64 解码出公众号 ID，一次网络都不发。"""
    client, _ = make_client(tmp_path)

    response = client.post(
        "/v1/accounts",
        json={"link": _biz_link("3073501248")},
        headers={"X-API-Key": API_KEY},
    )
    data = response.json()

    assert response.status_code == 200
    assert data["status"] == "added"
    assert data["account_key"] == "MP_WXS_3073501248"
    assert data["name"] == "MP_WXS_3073501248"


def test_post_existing_account_is_idempotent(tmp_path: Path) -> None:
    client, config = make_client(tmp_path)
    headers = {"X-API-Key": API_KEY}

    first = client.post(
        "/v1/accounts", json={"book_id": "MP_WXS_9"}, headers=headers
    ).json()
    second = client.post(
        "/v1/accounts", json={"book_id": "MP_WXS_9"}, headers=headers
    ).json()

    assert first["status"] == "added"
    assert first["created_locally"] is True
    assert second["status"] == "exists"
    assert second["created_locally"] is False

    conn = connect(config.paths.db_file)
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM account WHERE account_key = 'MP_WXS_9'"
        ).fetchone()
    finally:
        conn.close()

    assert row["n"] == 1


def test_post_account_requires_identifiers(tmp_path: Path) -> None:
    client, _ = make_client(tmp_path)

    response = client.post(
        "/v1/accounts", json={}, headers={"X-API-Key": API_KEY}
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "bad_request"


def test_post_account_rejects_unsupported_channel(tmp_path: Path) -> None:
    client, _ = make_client(tmp_path)

    response = client.post(
        "/v1/accounts",
        json={"channel": "weibo", "book_id": "MP_WXS_9"},
        headers={"X-API-Key": API_KEY},
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "unsupported_channel"


def test_post_account_passes_name_through(tmp_path: Path) -> None:
    client, _ = make_client(tmp_path)

    data = client.post(
        "/v1/accounts",
        json={"book_id": "MP_WXS_9", "name": "指定名字"},
        headers={"X-API-Key": API_KEY},
    ).json()

    assert data["account_key"] == "MP_WXS_9"
    assert data["name"] == "指定名字"


def test_post_account_rejects_bad_book_id(tmp_path: Path) -> None:
    client, _ = make_client(tmp_path)

    response = client.post(
        "/v1/accounts",
        json={"book_id": "not-a-book-id"},
        headers={"X-API-Key": API_KEY},
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_book_id"


def test_post_account_rejects_non_wechat_link(tmp_path: Path) -> None:
    """非微信链接在本地校验就拒掉（不联网）。"""
    client, _ = make_client(tmp_path)

    response = client.post(
        "/v1/accounts",
        json={"link": "https://example.com/post/1"},
        headers={"X-API-Key": API_KEY},
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_link"


# ---------------------------------------------------------------------------
# 账号清单（v3：GET /v1/accounts）
# ---------------------------------------------------------------------------


def test_get_accounts_lists_sources_with_schedule_fields(
    tmp_path: Path,
) -> None:
    client, config = make_client(tmp_path)
    seed(tmp_path, config)

    data = client.get(
        "/v1/accounts", headers={"X-API-Key": API_KEY}
    ).json()

    assert data["ok"] is True
    assert data["count"] == 1

    item = data["items"][0]
    assert set(item) == {
        "account_key",
        "channel",
        "kind",
        "name",
        "avatar_url",
        "articles",
        "sync_interval_minutes",
        "next_sync_at",
        "last_synced_at",
        "last_status",
    }
    assert item["account_key"] == "MP_WXS_1"
    assert item["channel"] == "wechat"
    # kind 空时按渠道兜底成「公众号」
    assert item["kind"] == "公众号"
    assert item["name"] == "测试号"
    assert item["articles"] == 5


def test_get_accounts_channel_filter_and_kind_fallback(tmp_path: Path) -> None:
    client, config = make_client(tmp_path)
    seed(tmp_path, config)

    conn = connect(config.paths.db_file)
    try:
        upsert_account(conn, "site", "jwc", "教务处", now_iso())
        conn.commit()
    finally:
        conn.close()

    headers = {"X-API-Key": API_KEY}
    everything = client.get("/v1/accounts", headers=headers).json()
    assert {item["account_key"] for item in everything["items"]} == {
        "MP_WXS_1",
        "jwc",
    }

    site = client.get(
        "/v1/accounts", params={"channel": "site"}, headers=headers
    ).json()
    assert [item["account_key"] for item in site["items"]] == ["jwc"]
    assert site["items"][0]["kind"] == "部门"
    assert site["items"][0]["articles"] == 0

    bad = client.get(
        "/v1/accounts", params={"channel": "weibo"}, headers=headers
    )
    assert bad.status_code == 400
    assert bad.json()["error"]["code"] == "unsupported_channel"


def test_get_accounts_reflects_sync_state(tmp_path: Path) -> None:
    """同步结果（last_status / next_sync_at）要能在清单里看到。"""

    client, config = make_client(tmp_path)
    seed(tmp_path, config)
    next_at = "2026-11-21T00:00:00+08:00"

    conn = connect(config.paths.db_file)
    try:
        mark_synced(
            conn, "MP_WXS_1", status="ok", next_sync_at=next_at
        )
        conn.commit()
    finally:
        conn.close()

    item = client.get(
        "/v1/accounts", headers={"X-API-Key": API_KEY}
    ).json()["items"][0]

    assert item["last_status"] == "ok"
    assert item["next_sync_at"] == next_at
    assert item["last_synced_at"] is not None


def test_get_accounts_requires_api_key(tmp_path: Path) -> None:
    client, _ = make_client(tmp_path)

    assert client.get("/v1/accounts").status_code == 401
