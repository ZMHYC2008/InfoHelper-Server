"""运行自检（`app.watchdog`）的测试。

## 这些测试钉的是什么

2026-11-24 微信触发风控后写了持久门闩，但没有任何人/程序提醒，
结果微信静默停了 5 天。自检存在的意义就是让这类「进程还活着、
但一个渠道已经不再产出」的状态变成一条看得见的消息。

所以这里主要锁三件事：

1. 门闩非 0、`account_issue` 非空、二课 token 失效 → **必须报**；
2. 刚部署（还没有任何心跳键）→ **不能报**，否则一上线就刷红；
3. 告警去重：同一个问题只在出现时喊一次，恢复时喊一次，
   其余时间最多每 6 小时提醒一次。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import db as dbmod
from app import watchdog
from app.admin.server import create_admin_app

CHINA_TZ = dbmod.CHINA_TZ
NOW = datetime(2026, 11, 28, 22, 0, tzinfo=CHINA_TZ)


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


def iso(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


def write_meta(config, **values: object) -> None:
    conn = dbmod.connect(config.paths.db_file)
    try:
        for key, value in values.items():
            dbmod.set_setting(conn, key, str(value))
    finally:
        conn.close()


def healthy(config, *, anchor: datetime | None = None) -> None:
    """所有渠道都在正常节奏上（时间以东八区为准，默认锚在 NOW）。"""

    anchor = anchor or NOW
    write_meta(
        config,
        risk_pause_until="0",
        account_issue="",
        wechat_last_success_at=iso(anchor - timedelta(minutes=1)),
        hdusite_last_success_at=iso(anchor - timedelta(minutes=5)),
        erke_last_status="ok",
        erke_last_run_at=iso(anchor - timedelta(minutes=5)),
        erke_last_success_at=iso(anchor - timedelta(minutes=5)),
    )


@pytest.fixture()
def config(tmp_path: Path) -> SimpleNamespace:
    cfg = make_config(tmp_path)
    dbmod.init_db(cfg.paths.db_file)
    return cfg


def codes(issues: list[watchdog.Issue]) -> set[str]:
    return {issue.code for issue in issues}


# ---------------------------------------------------------------- 没问题的状态


def test_healthy_state_reports_nothing(config):
    healthy(config)

    assert watchdog.collect_issues(config, now=NOW) == []


def test_fresh_database_is_not_an_issue(config):
    """刚部署时一个心跳键都没有：不知道就别喊。"""

    assert watchdog.collect_issues(config, now=NOW) == []


def test_missing_database_is_not_an_issue(tmp_path):
    cfg = make_config(tmp_path)  # 故意不 init_db
    assert watchdog.collect_issues(cfg, now=NOW) == []


# ---------------------------------------------------------------- 微信


def test_risk_gate_is_an_error(config):
    gate = int((NOW + timedelta(hours=6)).timestamp())
    write_meta(config, risk_pause_until=str(gate))

    issues = watchdog.collect_issues(config, now=NOW)

    assert codes(issues) == {"wechat_risk_paused"}
    issue = issues[0]
    assert issue.severity == watchdog.ERROR
    assert "解除" in issue.message


def test_risk_gate_does_not_also_report_staleness(config):
    """门闩期间本来就不抓，只报一条就够，别刷两条。"""

    gate = int((NOW + timedelta(hours=6)).timestamp())
    write_meta(
        config,
        risk_pause_until=str(gate),
        wechat_last_success_at=iso(NOW - timedelta(days=5)),
    )

    assert codes(watchdog.collect_issues(config, now=NOW)) == {"wechat_risk_paused"}


def test_account_issue_is_reported_when_gate_is_clear(config):
    healthy(config)
    write_meta(config, account_issue="auth_expired")

    issues = watchdog.collect_issues(config, now=NOW)

    assert codes(issues) == {"wechat_account_issue"}
    assert "扫码" in issues[0].message


def test_stale_wechat_is_a_warning(config):
    healthy(config)
    # 默认周期 360 分钟 → 阈值 18 小时
    write_meta(config, wechat_last_success_at=iso(NOW - timedelta(hours=20)))

    issues = watchdog.collect_issues(config, now=NOW)

    assert codes(issues) == {"wechat_stale"}
    assert issues[0].severity == watchdog.WARNING


def test_wechat_just_under_threshold_is_quiet(config):
    healthy(config)
    write_meta(config, wechat_last_success_at=iso(NOW - timedelta(hours=17)))

    assert watchdog.collect_issues(config, now=NOW) == []


def test_long_custom_interval_raises_threshold(config):
    """某个号设了 1 天周期时，不能按全局 360 分钟去误报。"""

    healthy(config)
    conn = dbmod.connect(config.paths.db_file)
    try:
        dbmod.upsert_account(conn, "wechat", "MP_WXS_1", "杭电学生", dbmod.now_iso())
        conn.execute(
            "UPDATE account SET sync_interval_minutes = 1440 WHERE account_key = ?",
            ("MP_WXS_1",),
        )
        conn.commit()
    finally:
        conn.close()

    # 阈值 = 1440 × 3 = 72 小时
    write_meta(config, wechat_last_success_at=iso(NOW - timedelta(hours=20)))
    assert watchdog.collect_issues(config, now=NOW) == []

    write_meta(config, wechat_last_success_at=iso(NOW - timedelta(hours=80)))
    assert codes(watchdog.collect_issues(config, now=NOW)) == {"wechat_stale"}


# ---------------------------------------------------------------- 官网


def test_stale_site_is_a_warning(config):
    healthy(config)
    write_meta(config, hdusite_last_success_at=iso(NOW - timedelta(hours=4)))

    issues = watchdog.collect_issues(config, now=NOW)

    assert codes(issues) == {"site_stale"}
    assert issues[0].severity == watchdog.WARNING


def test_disabled_site_is_not_checked(config):
    healthy(config)
    config.hdusite.enabled = False
    write_meta(config, hdusite_last_success_at=iso(NOW - timedelta(days=2)))

    assert watchdog.collect_issues(config, now=NOW) == []


# ---------------------------------------------------------------- 二课


@pytest.mark.parametrize(
    ("status", "code"),
    [
        ("auth", "erke_auth"),
        ("no_token", "erke_no_token"),
        ("error", "erke_error"),
    ],
)
def test_erke_failures_are_errors(config, status, code):
    healthy(config)
    write_meta(config, erke_last_status=status, erke_last_message="boom")

    issues = watchdog.collect_issues(config, now=NOW)

    assert codes(issues) == {code}
    assert issues[0].severity == watchdog.ERROR


def test_erke_empty_is_only_a_warning(config):
    healthy(config)
    write_meta(config, erke_last_status="empty")

    issues = watchdog.collect_issues(config, now=NOW)

    assert codes(issues) == {"erke_empty"}
    assert issues[0].severity == watchdog.WARNING


def test_stalled_erke_worker_is_reported(config):
    healthy(config)
    write_meta(config, erke_last_run_at=iso(NOW - timedelta(hours=5)))

    assert codes(watchdog.collect_issues(config, now=NOW)) == {"erke_stale"}


def test_disabled_erke_is_not_checked(config):
    healthy(config)
    config.erke.enabled = False
    write_meta(config, erke_last_status="auth")

    assert watchdog.collect_issues(config, now=NOW) == []


# ---------------------------------------------------------------- 心跳写入


def test_erke_success_records_heartbeat(config):
    from app.erke.ingest import RunResult, _record

    _record(config.paths.db_file, RunResult(status="ok", total=3))

    conn = dbmod.connect(config.paths.db_file)
    try:
        assert dbmod.get_setting(conn, watchdog.ERKE_SUCCESS_KEY)
    finally:
        conn.close()


def test_erke_failure_does_not_touch_heartbeat(config):
    from app.erke.ingest import RunResult, _record

    _record(config.paths.db_file, RunResult(status="auth", message="expired"))

    conn = dbmod.connect(config.paths.db_file)
    try:
        assert dbmod.get_setting(conn, watchdog.ERKE_SUCCESS_KEY) == ""
    finally:
        conn.close()


def test_wechat_success_records_heartbeat(config):
    from app.sync import _mark_result

    now = dbmod.now_iso()
    conn = dbmod.connect(config.paths.db_file)
    try:
        dbmod.upsert_account(conn, "wechat", "MP_WXS_1", "杭电学生", now)
        conn.commit()
    finally:
        conn.close()

    _mark_result(config, "MP_WXS_1", "ok")

    conn = dbmod.connect(config.paths.db_file)
    try:
        assert dbmod.get_setting(conn, watchdog.WECHAT_SUCCESS_KEY)
    finally:
        conn.close()


def test_wechat_failure_does_not_touch_heartbeat(config):
    from app.sync import _mark_result

    now = dbmod.now_iso()
    conn = dbmod.connect(config.paths.db_file)
    try:
        dbmod.upsert_account(conn, "wechat", "MP_WXS_1", "杭电学生", now)
        conn.commit()
    finally:
        conn.close()

    _mark_result(config, "MP_WXS_1", "risk_control")

    conn = dbmod.connect(config.paths.db_file)
    try:
        assert dbmod.get_setting(conn, watchdog.WECHAT_SUCCESS_KEY) == ""
    finally:
        conn.close()


# ---------------------------------------------------------------- 去重


def _issue(code: str, severity: str = watchdog.ERROR) -> watchdog.Issue:
    return watchdog.Issue(
        code=code, channel="wechat", severity=severity, message=f"{code} 出问题了"
    )


def test_tracker_reports_new_and_resolved_only():
    tracker = watchdog.IssueTracker()

    new, resolved, reminders = tracker.update([_issue("a")], now=1000)
    assert [i.code for i in new] == ["a"]
    assert resolved == [] and reminders == []

    new, resolved, reminders = tracker.update([_issue("a")], now=1001)
    assert (new, resolved, reminders) == ([], [], [])

    new, resolved, reminders = tracker.update([], now=1002)
    assert new == [] and reminders == []
    assert [i.code for i in resolved] == ["a"]

    # 恢复之后再次出现，要重新算「新问题」
    new, _, _ = tracker.update([_issue("a")], now=1003)
    assert [i.code for i in new] == ["a"]


def test_tracker_reminds_after_interval():
    tracker = watchdog.IssueTracker(remind_after=60)
    tracker.update([_issue("a")], now=0)

    _, _, reminders = tracker.update([_issue("a")], now=59)
    assert reminders == []

    _, _, reminders = tracker.update([_issue("a")], now=60)
    assert [i.code for i in reminders] == ["a"]

    # 提醒之后重新计时
    _, _, reminders = tracker.update([_issue("a")], now=61)
    assert reminders == []


# ---------------------------------------------------------------- 控制台接口


def test_admin_health_exposes_issues(config):
    gate = int((NOW + timedelta(hours=6)).timestamp())
    write_meta(config, risk_pause_until=str(gate))

    with TestClient(create_admin_app(config)) as client:
        data = client.get("/api/health").json()

    assert data["ok"] is True
    assert [item["code"] for item in data["issues"]] == ["wechat_risk_paused"]
    assert data["issues"][0]["severity"] == watchdog.ERROR


def test_admin_health_is_empty_when_everything_is_fine(config):
    # 这个接口不带 now 参数（走真实时间），所以心跳要按真实时间写，否则会「过期」
    healthy(config, anchor=datetime.now(CHINA_TZ))

    with TestClient(create_admin_app(config)) as client:
        data = client.get("/api/health").json()

    assert data["issues"] == []


# ---------------------------------------------------------------- supervisor 接线


def test_supervisor_watchdog_loop_logs_new_and_resolved(
    monkeypatch, caplog, config: SimpleNamespace
):
    """自检循环本身要能「发现→写日志→恢复→写日志」，并且能被 shutdown 打断。"""

    import asyncio
    import logging

    from app.supervisor import Supervisor

    supervisor = Supervisor(
        config, None, None, Path("config.toml"), force_publish=True
    )
    monkeypatch.setattr(watchdog, "CHECK_INTERVAL_SECONDS", 0.01)

    calls = {"n": 0}

    def fake_collect(cfg, **kwargs):
        calls["n"] += 1
        return [_issue("wechat_risk_paused")] if calls["n"] == 1 else []

    monkeypatch.setattr(watchdog, "collect_issues", fake_collect)
    caplog.set_level(logging.INFO, logger="infohelper.supervisor")

    async def run() -> None:
        task = asyncio.create_task(supervisor._watchdog_loop())
        await asyncio.sleep(0.05)
        supervisor.shutdown_event.set()
        await asyncio.wait_for(task, timeout=2)

    asyncio.run(run())

    assert "[自检] 发现" in caplog.text
    assert "[自检] 已恢复" in caplog.text
