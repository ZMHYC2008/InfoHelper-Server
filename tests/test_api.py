"""`/v1` 接口测试：鉴权、游标、最新 N 篇、注册公众号、错误映射。"""

from __future__ import annotations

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
    init_db,
    now_iso,
    upsert_account,
    upsert_article,
)
from app.health import create_app
from app.state import State
from app.wechrss_client import WechrssIntegrationError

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


class FakeIntegration:
    """假的 wechrss 客户端：记录调用，按预设返回/抛错。"""

    def __init__(
        self,
        result: dict[str, Any] | None = None,
        error: WechrssIntegrationError | None = None,
    ):
        self.result = result
        self.error = error
        self.calls: list[dict[str, Any]] = []

    def add_account(
        self,
        *,
        link: str | None = None,
        book_id: str | None = None,
        name: str | None = None,
    ) -> dict[str, Any]:
        self.calls.append({"link": link, "book_id": book_id, "name": name})
        if self.error is not None:
            raise self.error
        return self.result or {
            "ok": True,
            "status": "added",
            "account": {
                "book_id": "MP_WXS_9",
                "name": "新号",
                "sync": "scheduled",
            },
            "account_issue": None,
            "wechrss_version": "4.2.0",
        }


def make_client(
    tmp_path: Path,
    integration: FakeIntegration | None = None,
    *,
    site: SiteConfig | None = None,
) -> tuple[TestClient, AppConfig]:
    config = make_config(tmp_path, site=site)
    app = create_app(
        config,
        State(service_id="service-id"),
        integration=integration or FakeIntegration(),
    )
    return TestClient(app), config


def seed(tmp_path: Path, config: AppConfig) -> int:
    """建一个公众号 + 5 篇文章，feed.seq 依次为 1..5。"""

    init_db(config.paths.db_file)
    conn = connect(config.paths.db_file)
    try:
        account_id, _ = upsert_account(
            conn, "wechat", "MP_WXS_1", "测试号", now_iso()
        )
        for i in range(1, 6):
            upsert_article(
                conn,
                account_id,
                f"review-{i}",
                {
                    "url": f"https://mp.weixin.qq.com/s/{i}",
                    "url_status": "ready",
                    "title": f"标题{i}",
                    "summary": f"摘要{i}",
                    "cover_url": f"https://img.example.com/{i}.jpg",
                    "author": "作者",
                    "published_at": f"2026-11-0{i}T09:00:00+08:00",
                    "read_num": i * 10,
                    "like_num": i,
                },
                f"2026-11-06T10:00:0{i}+08:00",
            )
        conn.commit()
        return account_id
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
    assert by_key.json()["account"] == {
        "channel": "wechat",
        "key": "MP_WXS_1",
        "name": "测试号",
    }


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


def test_inactive_account_returns_404(tmp_path: Path) -> None:
    client, config = make_client(tmp_path)
    account_id = seed(tmp_path, config)

    conn = connect(config.paths.db_file)
    try:
        conn.execute("UPDATE account SET active = 0 WHERE id = ?", (account_id,))
        conn.commit()
    finally:
        conn.close()

    response = client.get(
        "/v1/articles/latest",
        params={"account": "MP_WXS_1"},
        headers={"X-API-Key": API_KEY},
    )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "account_not_registered"

    # 重新添加/启用后应恢复
    conn = connect(config.paths.db_file)
    try:
        upsert_account(
            conn, "wechat", "MP_WXS_1", "测试号", now_iso()
        )
        conn.commit()
        row = conn.execute(
            "SELECT active FROM account WHERE id = ?", (account_id,)
        ).fetchone()
        assert row["active"] == 1
    finally:
        conn.close()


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
    assert [item["review_id"] for item in data["items"]] == [
        "review-4",
        "review-5",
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
    assert all_response["items"][0]["review_id"] == "review-1"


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


def test_enrichment_update_appears_as_event(tmp_path: Path) -> None:
    client, config = make_client(tmp_path)
    account_id = seed(tmp_path, config)
    headers = {"X-API-Key": API_KEY}

    conn = connect(config.paths.db_file)
    try:
        row = conn.execute(
            "SELECT * FROM article WHERE account_id = ? AND dedupe_key = ?",
            (account_id, "review-5"),
        ).fetchone()
        apply_enrichment(
            conn,
            row,
            summary="补好的摘要",
            url=None,
            cover_url=None,
            published_at=None,
            status="ready",
            now="2026-11-06T11:00:00+08:00",
        )
        conn.commit()
    finally:
        conn.close()

    data = client.get(
        "/v1/articles",
        params={"account": "MP_WXS_1", "cursor": 5},
        headers=headers,
    ).json()

    assert data["count"] == 1
    item = data["items"][0]
    assert item["kind"] == "updated"
    assert item["review_id"] == "review-5"
    assert item["summary"] == "补好的摘要"
    assert data["next_cursor"] == 6

    latest = client.get(
        "/v1/articles/latest",
        params={"account": "MP_WXS_1", "limit": 1},
        headers=headers,
    ).json()
    assert latest["items"][0]["review_id"] == "review-5"
    assert latest["items"][0]["kind"] == "updated"
    assert latest["cursor"] == 6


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
        "article_id",
        "review_id",
        "url",
        "url_status",
        "title",
        "summary",
        "summary_status",
        "cover_url",
        "published_at",
        "first_seen_at",
        "updated_at",
        "ingested_at",
    }
    assert item["url"] == "https://mp.weixin.qq.com/s/5"
    assert item["url_status"] == "ready"
    assert item["title"] == "标题5"


# ---------------------------------------------------------------------------
# 注册公众号
# ---------------------------------------------------------------------------


def test_post_account_added_and_synced_locally(tmp_path: Path) -> None:
    integration = FakeIntegration()
    client, config = make_client(tmp_path, integration)

    response = client.post(
        "/v1/accounts",
        json={"link": "https://mp.weixin.qq.com/s/abc"},
        headers={"X-API-Key": API_KEY},
    )
    data = response.json()

    assert response.status_code == 200
    assert data["ok"] is True
    assert data["status"] == "added"
    assert data["account"] == {
        "channel": "wechat",
        "key": "MP_WXS_9",
        "name": "新号",
    }
    assert data["created_locally"] is True
    assert data["sync"] == "scheduled"
    assert integration.calls == [
        {"link": "https://mp.weixin.qq.com/s/abc", "book_id": None, "name": None}
    ]

    conn = connect(config.paths.db_file)
    try:
        row = conn.execute(
            "SELECT * FROM account WHERE account_key = 'MP_WXS_9'"
        ).fetchone()
    finally:
        conn.close()

    assert row is not None
    assert row["display_name"] == "新号"

    # 再查一次：账号已经能被读接口识别
    latest = client.get(
        "/v1/articles/latest",
        params={"account": "MP_WXS_9"},
        headers={"X-API-Key": API_KEY},
    )
    assert latest.status_code == 200


def test_post_existing_account_is_idempotent(tmp_path: Path) -> None:
    integration = FakeIntegration(
        result={
            "ok": True,
            "status": "exists",
            "account": {
                "book_id": "MP_WXS_9",
                "name": "新号",
                "sync": "scheduled",
            },
            "account_issue": None,
            "wechrss_version": "4.2.0",
        }
    )
    client, _ = make_client(tmp_path, integration)
    headers = {"X-API-Key": API_KEY}

    client.post(
        "/v1/accounts", json={"book_id": "MP_WXS_9"}, headers=headers
    )
    response = client.post(
        "/v1/accounts", json={"book_id": "MP_WXS_9"}, headers=headers
    )
    data = response.json()

    assert response.status_code == 200
    assert data["status"] == "exists"
    assert data["created_locally"] is False


def test_post_account_requires_identifiers(tmp_path: Path) -> None:
    integration = FakeIntegration()
    client, _ = make_client(tmp_path, integration)
    headers = {"X-API-Key": API_KEY}

    response = client.post("/v1/accounts", json={}, headers=headers)

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "bad_request"
    assert integration.calls == []


def test_post_account_rejects_unsupported_channel(tmp_path: Path) -> None:
    integration = FakeIntegration()
    client, _ = make_client(tmp_path, integration)

    response = client.post(
        "/v1/accounts",
        json={"channel": "weibo", "book_id": "MP_WXS_9"},
        headers={"X-API-Key": API_KEY},
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "unsupported_channel"
    assert integration.calls == []


def test_post_account_passes_name_and_book_id(tmp_path: Path) -> None:
    integration = FakeIntegration()
    client, _ = make_client(tmp_path, integration)

    client.post(
        "/v1/accounts",
        json={"book_id": "MP_WXS_9", "name": "指定名字"},
        headers={"X-API-Key": API_KEY},
    )

    assert integration.calls == [
        {"link": None, "book_id": "MP_WXS_9", "name": "指定名字"}
    ]


@pytest.mark.parametrize(
    "wechrss_status,wechrss_code,expected_status,expected_code",
    [
        (400, "invalid_link", 400, "invalid_link"),
        (400, "invalid_book_id", 400, "invalid_book_id"),
        (502, "link_resolution_blocked", 502, "link_resolution_blocked"),
        (401, "unauthorized", 502, "wechrss_auth_error"),
        (403, "loopback_only", 502, "wechrss_auth_error"),
        (503, "wechrss_busy", 503, "wechrss_busy"),
        (503, "integration_disabled", 503, "integration_disabled"),
        (500, "internal_error", 503, "wechrss_unavailable"),
        (409, "conflict", 502, "wechrss_error"),
    ],
)
def test_post_account_error_mapping(
    tmp_path: Path,
    wechrss_status: int,
    wechrss_code: str,
    expected_status: int,
    expected_code: str,
) -> None:
    integration = FakeIntegration(
        error=WechrssIntegrationError(
            wechrss_status, wechrss_code, "wechrss 错误"
        )
    )
    client, _ = make_client(tmp_path, integration)

    response = client.post(
        "/v1/accounts",
        json={"link": "https://mp.weixin.qq.com/s/abc"},
        headers={"X-API-Key": API_KEY},
    )

    assert response.status_code == expected_status
    assert response.json()["error"]["code"] == expected_code


def test_post_account_bad_wechrss_response(tmp_path: Path) -> None:
    integration = FakeIntegration(
        result={
            "ok": True,
            "status": "added",
            "account": {"name": "缺 book_id"},
            "account_issue": None,
        }
    )
    client, _ = make_client(tmp_path, integration)

    response = client.post(
        "/v1/accounts",
        json={"book_id": "MP_WXS_9"},
        headers={"X-API-Key": API_KEY},
    )

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "wechrss_bad_response"
