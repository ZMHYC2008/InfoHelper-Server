"""控制台「账号 / 设置」的调度相关测试。

## 背景

2026-11-24 用户反馈三件事：

1. 账号页里官网那几行改不了周期，写的是「独立任务 · 固定周期」；
2. 官网周期「调不了，刷新就没了」；
3. 日期显示成 `2026/11/24 00:00:00` 这种。

根因：
- 前端把官网行的输入框 `disabled` 了，也没有保存按钮；
- 更关键：**后端其实接受**官网账号的 `interval_minutes` 并写库，
  但 `app/hdusite/ingest.py` 的 worker 完全不读 `account` 的调度字段，
  所以那是**死配置** —— 改了"保存成功"，实际没有任何效果；
- 日期是 `toLocaleString()` 的输出，跟随浏览器 locale。

修法：
- 官网周期改成**控制台「设置」页的全局值**（存 `app_meta`），
  worker 每轮重读，改了最多 1 分钟就生效；
- 官网账号的 PATCH 明确拒绝，不再静默写入死配置；
- 日期格式固定成 `YYYY-MM-DD[ HH:MM]`。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import db as dbmod
from app.admin.server import create_admin_app


def make_config(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        paths=SimpleNamespace(
            db_file=tmp_path / "info.db",
            data_dir=tmp_path / "data",
            log_dir=tmp_path / "logs",
        ),
        sync=SimpleNamespace(default_interval_minutes=360, quiet_hours=""),
        hdusite=SimpleNamespace(
            enabled=True,
            all_colleges=True,
            college="",
            colleges=[],
            interval_seconds=1800,
        ),
        erke=SimpleNamespace(enabled=True, interval_seconds=1200),
        wechrss=SimpleNamespace(
            credentials=tmp_path / "data" / "credentials.json",
            request_interval_seconds=2.0,
            timeout_seconds=20.0,
            risk_pause_seconds=21600,
        ),
        admin=SimpleNamespace(enabled=True, host="127.0.0.1", port=8001),
        site=SimpleNamespace(enabled=False, index=tmp_path / "index.html"),
    )


@pytest.fixture()
def ctx(tmp_path):
    config = make_config(tmp_path)
    dbmod.init_db(config.paths.db_file)
    conn = dbmod.connect(config.paths.db_file)
    now = dbmod.now_iso()
    dbmod.upsert_account(conn, "wechat", "MP_WXS_1", "杭电学生", now)
    dbmod.upsert_account(conn, "site", "jwc", "教务处", now)
    conn.commit()
    conn.close()
    with TestClient(create_admin_app(config)) as client:
        yield client, config


# ---------------------------------------------------------------- 设置页

def test_settings_exposes_site_interval(ctx):
    client, config = ctx
    body = client.get("/api/settings").json()

    assert body["hdusite_interval_seconds"] == 1800
    assert body["config_defaults"]["hdusite_interval_seconds"] == 1800


def test_site_interval_can_be_saved_and_persists(ctx):
    """官网周期存 app_meta，刷新（重新 GET）后还在。"""

    client, config = ctx
    r = client.patch("/api/settings", json={"hdusite_interval_seconds": 600})
    assert r.status_code == 200
    assert r.json()["hdusite_interval_seconds"] == 600

    # 重新读取（相当于前端刷新）
    assert client.get("/api/settings").json()["hdusite_interval_seconds"] == 600

    # worker 那边读到的也是这个值
    from app.hdusite.ingest import read_interval_override

    assert read_interval_override(config.paths.db_file) == 600


def test_site_interval_rejects_out_of_range(ctx):
    """超出范围的值不能被接受。

    注意控制台应用没挂 `/v1` 那套统一错误处理器，Pydantic 校验失败
    返回的是 422 而不是 400 —— 所以这里只断言 4xx。
    """

    client, _ = ctx
    assert client.patch(
        "/api/settings", json={"hdusite_interval_seconds": 30}
    ).status_code in (400, 422)
    assert client.patch(
        "/api/settings", json={"hdusite_interval_seconds": 999999}
    ).status_code in (400, 422)


def test_reset_clears_site_interval(ctx):
    client, config = ctx
    client.patch("/api/settings", json={"hdusite_interval_seconds": 600})
    r = client.patch("/api/settings", json={"reset": True})

    assert r.status_code == 200
    # 回到配置文件里的 1800
    assert r.json()["hdusite_interval_seconds"] == 1800


def test_accounts_exposes_site_interval(ctx):
    client, _ = ctx
    body = client.get("/api/accounts").json()
    assert body["site_interval_seconds"] == 1800


def test_wechat_account_can_still_set_schedule(ctx):
    """微信账号的每号排期不能被这次改动误伤。"""

    client, config = ctx
    r = client.patch(
        "/api/accounts/MP_WXS_1",
        json={"interval_minutes": 120, "next_sync_at": "2026-11-24T12:00"},
    )
    assert r.status_code == 200

    conn = dbmod.connect(config.paths.db_file)
    try:
        row = dbmod.find_account(conn, "MP_WXS_1")
    finally:
        conn.close()
    assert row["sync_interval_minutes"] == 120
    assert row["next_sync_at"] == "2026-11-24T12:00:00+08:00"


def test_site_account_rejects_per_account_schedule(ctx):
    """官网账号不再静默接受死配置，而是明确报错并指路。"""

    client, config = ctx
    for payload in (
        {"interval_minutes": 30},
        {"quiet_hours": "23:00-06:00"},
        {"next_sync_at": "2026-11-24T12:00"},
    ):
        r = client.patch("/api/accounts/jwc", json=payload)
        assert r.status_code == 400, payload
        assert "官网" in r.json()["detail"]

    # 库里没被改脏
    conn = dbmod.connect(config.paths.db_file)
    try:
        row = dbmod.find_account(conn, "jwc")
    finally:
        conn.close()
    assert row["sync_interval_minutes"] == 0 or row["sync_interval_minutes"] is None
    assert not row["quiet_hours"]


def test_blank_next_sync_does_not_pause_when_not_explicit(ctx):
    """只改周期、不碰「下次抓取」时，不能把排期清空。

    前端已改成：只有勾「暂停」才发 clear_next；空输入框根本不发这个字段。
    这里验证后端在没有 clear_next / next_sync_at 时不动排期。
    """

    client, config = ctx
    # 先给一个排期
    client.patch("/api/accounts/MP_WXS_1", json={"next_sync_at": "2026-11-25T09:00"})

    # 只改周期（模拟前端不传 next 字段）
    r = client.patch("/api/accounts/MP_WXS_1", json={"interval_minutes": 240})
    assert r.status_code == 200

    conn = dbmod.connect(config.paths.db_file)
    try:
        row = dbmod.find_account(conn, "MP_WXS_1")
    finally:
        conn.close()
    assert row["next_sync_at"] == "2026-11-25T09:00:00+08:00", "排期被误清空"
    assert row["sync_interval_minutes"] == 240


def test_explicit_clear_next_pauses(ctx):
    """显式 clear_next=true 才清空排期。"""

    client, config = ctx
    client.patch("/api/accounts/MP_WXS_1", json={"next_sync_at": "2026-11-25T09:00"})
    r = client.patch("/api/accounts/MP_WXS_1", json={"clear_next": True})
    assert r.status_code == 200

    conn = dbmod.connect(config.paths.db_file)
    try:
        row = dbmod.find_account(conn, "MP_WXS_1")
    finally:
        conn.close()
    assert row["next_sync_at"] is None


# ---------------------------------------------------------------- 二课

def test_settings_exposes_erke_interval(ctx):
    client, _ = ctx
    body = client.get("/api/settings").json()

    assert body["erke_interval_seconds"] == 1200
    assert body["config_defaults"]["erke_interval_seconds"] == 1200
    assert body["erke"]["token_set"] is False
    assert body["erke"]["count"] == 0


def test_erke_interval_can_be_saved_and_persists(ctx):
    client, config = ctx
    r = client.patch("/api/settings", json={"erke_interval_seconds": 600})
    assert r.status_code == 200
    assert r.json()["erke_interval_seconds"] == 600

    from app.erke.ingest import read_interval_override

    assert read_interval_override(config.paths.db_file) == 600


def test_erke_interval_rejects_too_fast(ctx):
    """5 分钟是下限：活动不是秒级变化的，再密只是白白打上游。"""

    client, _ = ctx
    assert client.patch(
        "/api/settings", json={"erke_interval_seconds": 60}
    ).status_code in (400, 422)


def test_reset_clears_erke_interval(ctx):
    client, _ = ctx
    client.patch("/api/settings", json={"erke_interval_seconds": 600})
    r = client.patch("/api/settings", json={"reset": True})

    assert r.status_code == 200
    assert r.json()["erke_interval_seconds"] == 1200


def test_erke_token_saved_but_never_echoed(ctx):
    """控制台页面可能被截图，token 等价于登录态，所以只回布尔值。"""

    client, config = ctx
    token = "eyJhbGciOiJIUzUxMiJ9." + "x" * 40

    r = client.post("/api/erke/token", json={"token": token})
    assert r.status_code == 200
    assert r.json()["token_set"] is True

    assert client.get("/api/erke/status").json()["token_set"] is True
    assert token not in str(client.get("/api/settings").json())

    conn = dbmod.connect(config.paths.db_file)
    try:
        assert dbmod.get_setting(conn, "erke_token") == token
    finally:
        conn.close()


def test_erke_token_strips_bearer_prefix(ctx):
    client, config = ctx
    r = client.post(
        "/api/erke/token",
        json={"token": "Bearer abcdefghijklmnopqrstuvwxyz"},
    )
    assert r.status_code == 200

    conn = dbmod.connect(config.paths.db_file)
    try:
        assert dbmod.get_setting(conn, "erke_token") == "abcdefghijklmnopqrstuvwxyz"
    finally:
        conn.close()


def test_erke_token_rejects_garbage(ctx):
    client, _ = ctx
    assert client.post("/api/erke/token", json={"token": "abc"}).status_code == 400


def test_erke_token_can_be_cleared(ctx):
    client, _ = ctx
    client.post(
        "/api/erke/token", json={"token": "eyJhbGciOiJIUzUxMiJ9." + "y" * 40}
    )
    assert client.delete("/api/erke/token").status_code == 200
    assert client.get("/api/erke/status").json()["token_set"] is False
