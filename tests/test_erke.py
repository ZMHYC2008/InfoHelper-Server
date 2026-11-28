"""二课（erke）渠道：入库、安全阀、对外接口。

## 这个渠道和别的渠道最不一样的两点

1. **删数据是正常业务**：活动结束就该消失，不是异常。
2. **但「抓不到」不能当成「都没有」**：一次失败就会清空整库，
   而客户端是按「响应里没有就删」处理的，用户那边会跟着清空。

所以下面一半的测试是在钉「什么时候不允许删」。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import db as dbmod
from app.api import build_router, install_error_handlers
from app.erke import client as erke_client
from app.erke import ingest as erke_ingest
from app.erke.store import (
    activity_key,
    count_activities,
    get_activity,
    load_activities,
    make_summary,
    norm_time,
    upsert_snapshot,
)

KEY = "test-key"


def sample(
    raw_id: str,
    *,
    status: int = 8,
    name: str = "测试活动",
    body: str = "活动介绍",
    **over: object,
) -> dict:
    """一条最小可用的上游对象（字段名照抄真实响应）。"""

    base: dict = {
        "activityId": raw_id,
        "activityName": name,
        "activityStatus": str(status),
        "activityContent": "3",
        "activityType": "1",
        "hostName": "校团委",
        "position": "6 教 102",
        "postId": "https://hd-erke.oss-cn-hangzhou.aliyuncs.com/a.jpg",
        "txt": body,
        "activityStartTime": "2026-12-01 18:30:00",
        "activityEndTime": "2026-12-01 20:00:00",
        "applyEndTime": "2026-11-30 23:59:00",
        "applyCount": "80",
        "totalCount": "12",
        "createdTime": "2026-11-20 10:00:00",
        "updateTime": "2026-11-24 12:00:00",
        # 个人数据：会进 raw_json，但不该出现在对外接口
        "adminPhone": "13900000000",
        "person": "25061928",
        "createdBy": "24030308",
    }
    base.update(over)
    return base


@pytest.fixture()
def database(tmp_path: Path) -> Path:
    path = tmp_path / "erke.db"
    dbmod.init_db(path)
    return path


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


# ---------------------------------------------------------------------------
# 入库
# ---------------------------------------------------------------------------


def test_activity_key_has_source_prefix() -> None:
    assert activity_key("DzNF3dQpKkpir1VeACe") == "erke:DzNF3dQpKkpir1VeACe"


def test_norm_time_adds_china_offset() -> None:
    assert norm_time("2026-12-01 18:30:00") == "2026-12-01T18:30:00+08:00"
    assert norm_time("") is None
    assert norm_time(None) is None


def test_summary_flattens_newlines_and_truncates() -> None:
    summary = make_summary("第一行\n\n第二行   有空格", limit=20)
    assert summary == "第一行 第二行 有空格"

    long = make_summary("啊" * 500, limit=140)
    assert long is not None and len(long) == 140


def test_snapshot_insert_then_keep(database: Path) -> None:
    conn = dbmod.connect(database)
    try:
        stats = upsert_snapshot(conn, [sample("a1"), sample("a2")], dbmod.now_iso())
        assert (stats.added, stats.kept, stats.removed) == (2, 0, 0)

        # 一模一样再来一次：只推进 last_seen_at，不算更新
        stats = upsert_snapshot(conn, [sample("a1"), sample("a2")], dbmod.now_iso())
        assert (stats.added, stats.updated, stats.kept, stats.removed) == (0, 0, 2, 0)
        assert count_activities(conn) == 2
    finally:
        conn.close()


def test_snapshot_updates_changed_fields(database: Path) -> None:
    conn = dbmod.connect(database)
    try:
        upsert_snapshot(conn, [sample("a1")], dbmod.now_iso())
        stats = upsert_snapshot(
            conn, [sample("a1", status=10, name="改名了")], dbmod.now_iso()
        )
        assert stats.updated == 1

        row = get_activity(conn, activity_key("a1"))
        assert row is not None
        assert row["status_code"] == 10
        assert row["name"] == "改名了"
        # 首次见到的时间不能被覆盖
        assert row["first_seen_at"] is not None
    finally:
        conn.close()


def test_snapshot_deletes_absent_rows(database: Path) -> None:
    conn = dbmod.connect(database)
    try:
        upsert_snapshot(conn, [sample("a1"), sample("a2")], dbmod.now_iso())
        stats = upsert_snapshot(conn, [sample("a1")], dbmod.now_iso())
        assert stats.removed == 1
        assert count_activities(conn) == 1
        assert get_activity(conn, activity_key("a2")) is None
    finally:
        conn.close()


def test_snapshot_can_refuse_to_delete(database: Path) -> None:
    """安全阀：允许更新，但不允许删。"""

    conn = dbmod.connect(database)
    try:
        upsert_snapshot(conn, [sample("a1"), sample("a2")], dbmod.now_iso())
        stats = upsert_snapshot(
            conn,
            [sample("a1", status=10)],
            dbmod.now_iso(),
            allow_delete=False,
        )
        assert stats.removed == 0
        assert stats.updated == 1
        assert count_activities(conn) == 2
    finally:
        conn.close()


def test_raw_json_keeps_everything(database: Path) -> None:
    """"尽量存完整"：上游字段照抄进 raw_json。"""

    conn = dbmod.connect(database)
    try:
        raw = sample("a1", brandNewField="上游新加的字段")
        upsert_snapshot(conn, [raw], dbmod.now_iso())
        row = get_activity(conn, activity_key("a1"))
        assert row is not None
        stored = json.loads(row["raw_json"])
        assert stored["brandNewField"] == "上游新加的字段"
        assert stored["adminPhone"] == "13900000000"
    finally:
        conn.close()


def test_load_activities_sorted_by_created_at(database: Path) -> None:
    conn = dbmod.connect(database)
    try:
        upsert_snapshot(
            conn,
            [
                sample("old", createdTime="2026-11-01 08:00:00"),
                sample("new", createdTime="2026-11-20 08:00:00"),
                sample("mid", createdTime="2026-11-10 08:00:00"),
            ],
            dbmod.now_iso(),
        )
        names = [row["activity_key"] for row in load_activities(conn)]
        assert names == [
            activity_key("new"),
            activity_key("mid"),
            activity_key("old"),
        ]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 一轮同步
# ---------------------------------------------------------------------------


def test_run_once_without_token_changes_nothing(database: Path) -> None:
    result = erke_ingest.run_once(database)
    assert result.status == "no_token"
    assert result.total == 0

    conn = dbmod.connect(database)
    try:
        assert count_activities(conn) == 0
    finally:
        conn.close()


def test_run_once_empty_result_does_not_wipe(database: Path, monkeypatch) -> None:
    """上游返回 0 条时当成异常，绝不删库。"""

    conn = dbmod.connect(database)
    try:
        dbmod.set_setting(conn, erke_client.TOKEN_SETTING_KEY, "fake-token")
        upsert_snapshot(conn, [sample("a1"), sample("a2")], dbmod.now_iso())
    finally:
        conn.close()

    monkeypatch.setattr(erke_client, "fetch_all", lambda *a, **k: [])

    result = erke_ingest.run_once(database)
    assert result.status == "empty"

    conn = dbmod.connect(database)
    try:
        assert count_activities(conn) == 2
    finally:
        conn.close()


def test_run_once_shock_blocks_deletes(database: Path, monkeypatch) -> None:
    """条数骤降（10 → 2）时只更新，不删。"""

    conn = dbmod.connect(database)
    try:
        dbmod.set_setting(conn, erke_client.TOKEN_SETTING_KEY, "fake-token")
        rows = [sample(f"a{i}") for i in range(10)]
        upsert_snapshot(conn, rows, dbmod.now_iso())
    finally:
        conn.close()

    monkeypatch.setattr(
        erke_client, "fetch_all", lambda *a, **k: [sample("a0"), sample("a1")]
    )

    result = erke_ingest.run_once(database)
    assert result.status == "ok"
    assert result.removed == 0
    assert result.deleted_blocked == 8

    conn = dbmod.connect(database)
    try:
        assert count_activities(conn) == 10
    finally:
        conn.close()


def test_run_once_normal_snapshot_deletes(database: Path, monkeypatch) -> None:
    conn = dbmod.connect(database)
    try:
        dbmod.set_setting(conn, erke_client.TOKEN_SETTING_KEY, "fake-token")
        upsert_snapshot(conn, [sample("a1"), sample("a2")], dbmod.now_iso())
    finally:
        conn.close()

    monkeypatch.setattr(erke_client, "fetch_all", lambda *a, **k: [sample("a1")])

    result = erke_ingest.run_once(database)
    assert result.status == "ok"
    assert result.removed == 1

    conn = dbmod.connect(database)
    try:
        assert count_activities(conn) == 1
    finally:
        conn.close()


def test_run_once_auth_error_keeps_rows(database: Path, monkeypatch) -> None:
    conn = dbmod.connect(database)
    try:
        dbmod.set_setting(conn, erke_client.TOKEN_SETTING_KEY, "expired")
        upsert_snapshot(conn, [sample("a1")], dbmod.now_iso())
    finally:
        conn.close()

    def boom(*args, **kwargs):
        raise erke_client.ErkeAuthError("token 失效")

    monkeypatch.setattr(erke_client, "fetch_all", boom)

    result = erke_ingest.run_once(database)
    assert result.status == "auth"

    conn = dbmod.connect(database)
    try:
        assert count_activities(conn) == 1
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 对外接口
# ---------------------------------------------------------------------------


def test_activities_api_returns_full_snapshot(database: Path) -> None:
    conn = dbmod.connect(database)
    try:
        upsert_snapshot(
            conn,
            [
                sample("a1", createdTime="2026-11-01 08:00:00"),
                sample("a2", createdTime="2026-11-20 08:00:00"),
            ],
            dbmod.now_iso(),
        )
        dbmod.set_setting(conn, "erke_last_status", "ok")
        dbmod.set_setting(conn, "erke_last_run_at", "2026-11-24T12:40:00+08:00")
    finally:
        conn.close()

    client = make_client(database)
    response = client.get("/v1/activities", headers={"X-API-Key": KEY})
    assert response.status_code == 200
    data = response.json()

    assert data["ok"] is True
    assert data["count"] == data["total"] == 2
    assert data["stale"] is False
    assert data["synced_at"] == "2026-11-24T12:40:00+08:00"
    # 新的在前
    assert data["items"][0]["id"] == "a2"

    item = data["items"][0]
    assert item["activity_key"] == activity_key("a2")
    assert item["status"] == "报名中"
    assert item["content"] == "美育"
    assert item["type"] == "讲座"
    assert item["seats_left"] == 68
    assert item["start_at"] == "2026-12-01T18:30:00+08:00"
    # 列表不给全文
    assert "body" not in item
    # 个人数据一个都不能漏出去
    serialized = json.dumps(data, ensure_ascii=False)
    assert "13900000000" not in serialized
    assert "25061928" not in serialized


def test_activities_api_marks_stale_when_last_run_failed(database: Path) -> None:
    conn = dbmod.connect(database)
    try:
        dbmod.set_setting(conn, "erke_last_status", "auth")
    finally:
        conn.close()

    client = make_client(database)
    data = client.get("/v1/activities", headers={"X-API-Key": KEY}).json()
    assert data["stale"] is True
    assert data["last_status"] == "auth"


def test_activity_detail_has_body(database: Path) -> None:
    conn = dbmod.connect(database)
    try:
        upsert_snapshot(conn, [sample("a1", body="活动介绍全文")], dbmod.now_iso())
    finally:
        conn.close()

    client = make_client(database)
    response = client.get(
        f"/v1/activities/{activity_key('a1')}", headers={"X-API-Key": KEY}
    )
    assert response.status_code == 200
    assert response.json()["activity"]["body"] == "活动介绍全文"


def test_activity_detail_missing_returns_404(database: Path) -> None:
    client = make_client(database)
    response = client.get(
        f"/v1/activities/{activity_key('nope')}", headers={"X-API-Key": KEY}
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_activities_api_requires_key(database: Path) -> None:
    client = make_client(database)
    assert client.get("/v1/activities").status_code == 401


def test_shrink_confirms_after_two_identical_rounds(database: Path, monkeypatch) -> None:
    """条数骤降要「连续两轮一致」才真删。

    只锁一轮的话，服务停几天回来后大半活动正常结束，会被永久判成骤降：
    上一轮 62 条、这轮 22 条，22×2 < 62 永远成立，旧数据永远删不掉。
    """

    conn = dbmod.connect(database)
    try:
        dbmod.set_setting(conn, erke_client.TOKEN_SETTING_KEY, "fake-token")
        upsert_snapshot(conn, [sample(f"a{i}") for i in range(10)], dbmod.now_iso())
    finally:
        conn.close()

    monkeypatch.setattr(
        erke_client, "fetch_all", lambda *a, **k: [sample("a0"), sample("a1")]
    )

    first = erke_ingest.run_once(database)
    assert first.status == "ok"
    assert first.removed == 0
    assert first.deleted_blocked == 8
    assert "下一轮" in first.message

    second = erke_ingest.run_once(database)
    assert second.removed == 8
    assert second.deleted_blocked == 0
    assert "连续两轮一致" in second.message

    conn = dbmod.connect(database)
    try:
        assert count_activities(conn) == 2
        assert dbmod.get_setting(conn, erke_ingest.SHRINK_PENDING_COUNT_KEY, "") == ""
    finally:
        conn.close()


def test_shrink_pending_resets_when_count_recovers(database: Path, monkeypatch) -> None:
    """中途恢复正常就不要留着上次的骤降记录，否则几次波动会拼成一次「确认」。"""

    conn = dbmod.connect(database)
    try:
        dbmod.set_setting(conn, erke_client.TOKEN_SETTING_KEY, "fake-token")
        upsert_snapshot(conn, [sample(f"a{i}") for i in range(10)], dbmod.now_iso())
    finally:
        conn.close()

    monkeypatch.setattr(
        erke_client, "fetch_all", lambda *a, **k: [sample("a0"), sample("a1")]
    )
    assert erke_ingest.run_once(database).deleted_blocked == 8

    # 恢复正常：这次不该记住任何东西
    monkeypatch.setattr(
        erke_client,
        "fetch_all",
        lambda *a, **k: [sample(f"a{i}") for i in range(10)],
    )
    assert erke_ingest.run_once(database).deleted_blocked == 0

    conn = dbmod.connect(database)
    try:
        assert dbmod.get_setting(conn, erke_ingest.SHRINK_PENDING_COUNT_KEY, "") == ""
    finally:
        conn.close()

    # 再次骤降：仍然是「第一次」，不能直接确认
    monkeypatch.setattr(
        erke_client, "fetch_all", lambda *a, **k: [sample("a0"), sample("a1")]
    )
    again = erke_ingest.run_once(database)
    assert again.removed == 0
    assert again.deleted_blocked == 8
