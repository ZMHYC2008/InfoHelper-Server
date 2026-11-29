"""控制台路由测试；通过进程内客户端读取测试日志。"""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.admin.server import create_admin_app
from app.db import CHINA_TZ, connect, log_request


@pytest.fixture
def client(tmp_path):
    config = SimpleNamespace(paths=SimpleNamespace(
        db_file=tmp_path / "info.db", log_dir=tmp_path,
    ))
    with TestClient(create_admin_app(config)) as instance:
        yield instance


@pytest.mark.parametrize("encoding", ["utf-8", "gbk"])
def test_logs_drop_partial_first_line_before_decoding(client, tmp_path, encoding):
    complete = "同步成功\r\n抓取完成\n".encode(encoding)
    partial = "字".encode(encoding)
    # 200001 字节窗口的起点落在中文字符内部；不能影响后面的完整日志。
    raw = partial + b"x" * (200_000 - len(complete)) + b"\n" + complete
    (tmp_path / "sync.log").write_bytes(raw)
    response = client.get("/api/logs", params={"name": "sync"})
    assert response.status_code == 200
    assert response.json()["lines"] == ["同步成功", "抓取完成"]


def test_logs_missing_file_is_an_empty_result(client):
    response = client.get("/api/logs")
    assert response.status_code == 200
    assert response.json() == {"ok": True, "name": "supervisor", "lines": []}


# ---------------------------------------------------------------- 立即续期

def test_credentials_refresh_endpoint_returns_result(client, monkeypatch):
    import app.admin.server as admin_server

    monkeypatch.setattr(
        admin_server,
        "refresh_credentials",
        lambda config: {
            "vid": "939678785",
            "name": "测试号",
            "profile": "eink-2.1.2",
            "updated_at": 1_800_000_000,
            "token_changed": False,
        },
    )

    response = client.post("/api/credentials/refresh")

    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is True
    assert payload["vid"] == "939678785"
    assert payload["token_changed"] is False


def test_credentials_refresh_endpoint_maps_auth_error_to_502(client, monkeypatch):
    import app.admin.server as admin_server
    from app.wechat.errors import WeReadAuthError

    def boom(config):
        raise WeReadAuthError("当前会话设备画像不支持续期，请重新扫码")

    monkeypatch.setattr(admin_server, "refresh_credentials", boom)

    response = client.post("/api/credentials/refresh")

    assert response.status_code == 502
    assert "续期失败" in response.json()["detail"]


# ---------------------------------------------------------------- 按小时请求量

def _log_request_at(db_file, when, *, path="/v1/posts"):
    conn = connect(db_file)
    try:
        log_request(
            conn,
            ip="127.0.0.1",
            method="GET",
            path=path,
            status=200,
            latency_ms=5,
            account=None,
            now=when.isoformat(timespec="seconds"),
        )
    finally:
        conn.close()


def _this_hour():
    return datetime.now(CHINA_TZ).replace(minute=0, second=0, microsecond=0)


def test_requests_by_hour_fills_every_hour(client, tmp_path):
    now = _this_hour()
    db_file = tmp_path / "info.db"
    _log_request_at(db_file, now)
    _log_request_at(db_file, now - timedelta(hours=3))
    _log_request_at(db_file, now - timedelta(hours=3))

    response = client.get("/api/requests")
    assert response.status_code == 200
    by_hour = response.json()["by_hour"]

    # 固定 24 格、按时间升序、整点
    assert len(by_hour) == 24
    hours = [datetime.fromisoformat(row["hour"]) for row in by_hour]
    assert hours == sorted(hours)
    assert all(hour.minute == 0 and hour.second == 0 for hour in hours)

    counts = {hour: row["count"] for hour, row in zip(hours, by_hour)}
    assert counts[now] == 1
    assert counts[now - timedelta(hours=3)] == 2
    # 没有请求的小时也要出现（补 0），否则图表会缺格
    assert counts[now - timedelta(hours=1)] == 0
    assert counts[now - timedelta(hours=2)] == 0


def test_requests_by_hour_is_a_fixed_24_hour_window(client, tmp_path):
    now = _this_hour()
    db_file = tmp_path / "info.db"
    _log_request_at(db_file, now - timedelta(hours=5))

    # 统计窗口缩到 1 小时：total 不含 5 小时前的请求，但图表仍看 24 小时
    body = client.get("/api/requests", params={"hours": 1}).json()

    assert body["total"] == 0
    assert len(body["by_hour"]) == 24
    assert [row["count"] for row in body["by_hour"]].count(1) == 1
    assert body["by_hour"][-1]["hour"].endswith("+08:00")
