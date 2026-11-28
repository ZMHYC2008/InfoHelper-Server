"""控制台路由测试；通过进程内客户端读取测试日志。"""

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.admin.server import create_admin_app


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
