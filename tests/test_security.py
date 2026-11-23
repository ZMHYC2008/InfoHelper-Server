"""阶段 4 测试：限流、401 封禁、日志、代理 IP、跨重启持久化。"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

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
from app.db import connect, init_db, list_bans, prune_request_log, remove_ban
from app.health import create_app
from app.state import State

API_KEY = "test-api-key"
PUBLIC_IP = "203.0.113.5"
FORWARDED_IP = "198.51.100.7"


def make_security(**overrides: Any) -> SecurityConfig:
    values = dict(
        enabled=True,
        log_requests=True,
        requests_per_minute=3,
        account_requests_per_minute=2,
        unauthorized_limit=2,
        unauthorized_window_seconds=600,
        ban_seconds=3600,
        log_retention_days=30,
    )
    values.update(overrides)
    return SecurityConfig(**values)


def make_config(tmp_path: Path, security: SecurityConfig | None = None) -> AppConfig:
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
        security=security or make_security(),
        site=SiteConfig(False, tmp_path / "index.html"),
        paths=PathsConfig(
            data_dir=tmp_path / "data",
            state_file=tmp_path / "data" / "state.json",
            db_file=tmp_path / "data" / "info.db",
            log_dir=tmp_path / "logs",
        ),
    )


class FakeIntegration:
    def add_account(self, **_: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "status": "added",
            "account": {"book_id": "MP_WXS_1", "name": "测试号"},
            "account_issue": None,
            "wechrss_version": "4.2.0",
        }


def make_client(
    tmp_path: Path,
    *,
    security: SecurityConfig | None = None,
    client_ip: tuple[str, int] = (PUBLIC_IP, 12345),
    integration: Any | None = None,
) -> TestClient:
    config = make_config(tmp_path, security)
    app = create_app(
        config,
        State(service_id="service-id"),
        integration=integration or FakeIntegration(),
    )
    return TestClient(app, client=client_ip)


def log_rows(tmp_path: Path) -> list[dict[str, Any]]:
    conn = connect(tmp_path / "data" / "info.db")
    try:
        rows = conn.execute(
            "SELECT ip, method, path, status FROM request_log ORDER BY id"
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def test_healthz_is_exempt_even_when_banned(tmp_path: Path) -> None:
    client = make_client(
        tmp_path,
        security=make_security(requests_per_minute=1, unauthorized_limit=1),
    )

    for _ in range(5):
        assert client.get("/healthz").status_code == 200

    guard = client.app.state.security_guard
    guard.apply_ban(PUBLIC_IP, "test", 60)

    assert client.get("/healthz").status_code == 200
    # /v1 被拦
    response = client.get(
        "/v1/articles/latest",
        params={"account": "MP_WXS_1"},
        headers={"X-API-Key": API_KEY},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "banned"


def test_banned_requests_log_is_throttled(tmp_path: Path) -> None:
    client = make_client(
        tmp_path,
        security=make_security(requests_per_minute=99, unauthorized_limit=99),
    )
    guard = client.app.state.security_guard
    guard.apply_ban(PUBLIC_IP, "test", 60)

    for _ in range(3):
        response = client.get(
            "/v1/articles/latest",
            params={"account": "missing"},
            headers={"X-API-Key": API_KEY},
        )
        assert response.status_code == 403

    rows = log_rows(tmp_path)
    banned = [row for row in rows if row["status"] == 403]
    assert len(banned) == 1


def test_read_rate_limit_returns_429_and_logs(tmp_path: Path) -> None:
    client = make_client(
        tmp_path,
        security=make_security(requests_per_minute=3, unauthorized_limit=99),
    )
    headers = {"X-API-Key": API_KEY}

    statuses = []
    for _ in range(4):
        response = client.get(
            "/v1/articles/latest",
            params={"account": "missing"},
            headers=headers,
        )
        statuses.append(response.status_code)

    assert statuses[:3] == [404, 404, 404]
    assert statuses[3] == 429
    assert response.json()["error"]["code"] == "rate_limited"
    assert "Retry-After" in response.headers

    rows = log_rows(tmp_path)
    assert len(rows) == 4
    assert all(row["ip"] == PUBLIC_IP for row in rows)
    assert rows[-1]["status"] == 429


def test_account_bucket_is_separate_from_read_bucket(tmp_path: Path) -> None:
    client = make_client(
        tmp_path,
        security=make_security(
            requests_per_minute=10,
            account_requests_per_minute=1,
            unauthorized_limit=99,
        ),
    )
    headers = {"X-API-Key": API_KEY}

    first = client.post(
        "/v1/accounts", json={"book_id": "MP_WXS_1"}, headers=headers
    )
    second = client.post(
        "/v1/accounts", json={"book_id": "MP_WXS_1"}, headers=headers
    )

    assert first.status_code == 200
    assert second.status_code == 429
    assert second.json()["error"]["code"] == "rate_limited"

    # 读接口的桶没被消耗，仍然可以查
    read = client.get(
        "/v1/articles/latest",
        params={"account": "MP_WXS_1"},
        headers=headers,
    )
    assert read.status_code == 200


def test_repeated_401_bans_ip_even_with_correct_key_after(tmp_path: Path) -> None:
    client = make_client(
        tmp_path,
        security=make_security(
            requests_per_minute=99,
            unauthorized_limit=2,
            ban_seconds=600,
        ),
    )

    for _ in range(2):
        response = client.get(
            "/v1/articles/latest",
            params={"account": "missing"},
            headers={"X-API-Key": "wrong"},
        )
        assert response.status_code == 401

    banned = client.get(
        "/v1/articles/latest",
        params={"account": "missing"},
        headers={"X-API-Key": API_KEY},
    )
    assert banned.status_code == 403
    assert banned.json()["error"]["code"] == "banned"
    assert "Retry-After" in banned.headers

    conn = connect(tmp_path / "data" / "info.db")
    try:
        bans = list_bans(conn)
        assert len(bans) == 1
        assert bans[0]["ip"] == PUBLIC_IP
        assert bans[0]["created_by"] == "auto"
    finally:
        conn.close()


def test_loopback_is_never_banned(tmp_path: Path) -> None:
    client = make_client(
        tmp_path,
        security=make_security(
            requests_per_minute=99,
            unauthorized_limit=1,
        ),
        client_ip=("127.0.0.1", 12345),
    )

    for _ in range(3):
        response = client.get(
            "/v1/articles/latest",
            params={"account": "missing"},
            headers={"X-API-Key": "wrong"},
        )
        assert response.status_code == 401

    # 回环地址不封禁；正常 key 会继续走到业务层（404 账号不存在）
    response = client.get(
        "/v1/articles/latest",
        params={"account": "missing"},
        headers={"X-API-Key": API_KEY},
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "account_not_registered"

    conn = connect(tmp_path / "data" / "info.db")
    try:
        assert list_bans(conn) == []
    finally:
        conn.close()


def test_forwarded_for_only_trusted_from_loopback(tmp_path: Path) -> None:
    # 对端是回环（模拟 natapp），信任 X-Forwarded-For
    client = make_client(
        tmp_path,
        security=make_security(
            requests_per_minute=99,
            unauthorized_limit=1,
        ),
        client_ip=("127.0.0.1", 12345),
    )
    headers = {
        "X-API-Key": "wrong",
        "X-Forwarded-For": FORWARDED_IP,
    }

    assert client.get(
        "/v1/articles/latest", params={"account": "missing"}, headers=headers
    ).status_code == 401

    banned = client.get(
        "/v1/articles/latest",
        params={"account": "missing"},
        headers={"X-API-Key": API_KEY, "X-Forwarded-For": FORWARDED_IP},
    )
    assert banned.status_code == 403

    # 同一台机器，但不带代理头：真实 IP 是 127.0.0.1，不受影响
    local = client.get(
        "/v1/articles/latest",
        params={"account": "missing"},
        headers={"X-API-Key": API_KEY},
    )
    assert local.status_code == 404


def test_ban_persists_across_app_restart(tmp_path: Path) -> None:
    security = make_security(
        requests_per_minute=99,
        unauthorized_limit=1,
        ban_seconds=600,
    )
    first = make_client(tmp_path, security=security)
    first.get(
        "/v1/articles/latest",
        params={"account": "missing"},
        headers={"X-API-Key": "wrong"},
    )

    # 用同一个 DB 新建 app，封禁应从 ip_ban 加载
    second = make_client(tmp_path, security=security)
    response = second.get(
        "/v1/articles/latest",
        params={"account": "missing"},
        headers={"X-API-Key": API_KEY},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "banned"


def test_db_helpers_ban_and_prune(tmp_path: Path) -> None:
    db_path = tmp_path / "info.db"
    init_db(db_path)

    conn = connect(db_path)
    try:
        conn.execute(
            "INSERT INTO request_log (ip, method, path, status, latency_ms, account, created_at) "
            "VALUES ('1.1.1.1', 'GET', '/v1/x', 200, 1, NULL, '2020-01-01T00:00:00+08:00')"
        )
        conn.commit()

        assert prune_request_log(conn, "2021-01-01T00:00:00+08:00") == 1
        assert conn.execute("SELECT COUNT(*) FROM request_log").fetchone()[0] == 0

        conn.execute(
            "INSERT INTO ip_ban (ip, reason, created_at, until_epoch, created_by) "
            "VALUES ('1.1.1.1', 'test', '2026-01-01T00:00:00+08:00', 9999999999, 'cli')"
        )
        conn.commit()
        assert len(list_bans(conn)) == 1
        assert remove_ban(conn, "1.1.1.1") is True
        assert remove_ban(conn, "1.1.1.1") is False
    finally:
        conn.close()


def test_manual_ban_and_unban_visible_to_guard(tmp_path: Path) -> None:
    """模拟 CLI 直接改库，guard 刷新后应能看到封禁/解封。"""

    client = make_client(
        tmp_path,
        security=make_security(requests_per_minute=99, unauthorized_limit=99),
    )
    guard = client.app.state.security_guard

    conn = connect(tmp_path / "data" / "info.db")
    try:
        from app.db import ban_ip

        ban_ip(
            conn,
            ip=PUBLIC_IP,
            reason="cli",
            seconds=600,
            now_epoch=int(time.time()),
            now="2026-11-07T00:00:00+08:00",
            created_by="cli",
        )
    finally:
        conn.close()

    guard._reload_bans(force=True)
    assert guard.ban_until(PUBLIC_IP) > 0

    conn = connect(tmp_path / "data" / "info.db")
    try:
        remove_ban(conn, PUBLIC_IP)
    finally:
        conn.close()

    guard._reload_bans(force=True)
    assert guard.ban_until(PUBLIC_IP) == 0
