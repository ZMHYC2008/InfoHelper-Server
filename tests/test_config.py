"""配置加载的测试：正常读取、缺文件、端口非法、Gitee 开启但没填。"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.config import PROJECT_ROOT, ConfigError, load_config

BASE_TEMPLATE = """
[server]
host = "127.0.0.1"
port = 8000

[natapp]
exe = "C:/tools/natapp.exe"
authtoken = "token123"
log_stdout = true

[gitee]
enabled = false
api_base = "https://gitee.com/api/v5"
owner = "owner"
repo = "repo"
branch = "master"
path = "endpoint.json"
access_token = "token"

[wechrss]
credentials = "data/credentials.json"
ingest_interval_seconds = 30
request_interval_seconds = 3.5
timeout_seconds = 25

[seal]
passphrase = "passphrase123"
pbkdf2_iterations = 10000

[client]
api_key = "key123"
service_id = "sid"

[security]
enabled = true
log_requests = true
requests_per_minute = 120
account_requests_per_minute = 10
unauthorized_limit = 20
unauthorized_window_seconds = 600
ban_seconds = 3600
log_retention_days = 30

[site]
enabled = false
index = ""

[paths]
data_dir = "{data_dir}"
state_file = "{state_file}"
db_file = "{db_file}"
log_dir = "{log_dir}"
"""


def write_config(tmp_path: Path, **replacements: str) -> Path:
    text = BASE_TEMPLATE.format(
        data_dir=(tmp_path / "data").as_posix(),
        state_file=(tmp_path / "data" / "state.json").as_posix(),
        db_file=(tmp_path / "data" / "info.db").as_posix(),
        log_dir=(tmp_path / "logs").as_posix(),
    )
    for old, new in replacements.items():
        text = text.replace(old, new)
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_load_ok(tmp_path: Path) -> None:
    config = load_config(write_config(tmp_path))

    assert config.server.host == "127.0.0.1"
    assert config.server.port == 8000
    assert config.natapp.authtoken == "token123"
    assert config.gitee.enabled is False
    assert config.seal.passphrase == "passphrase123"
    assert config.client.api_key == "key123"
    assert config.client.service_id == "sid"
    assert config.wechrss.credentials == (PROJECT_ROOT / "data/credentials.json").resolve()
    assert config.wechrss.ingest_interval_seconds == 30
    assert config.wechrss.request_interval_seconds == 3.5
    assert config.wechrss.timeout_seconds == 25
    assert config.security.enabled is True
    assert config.security.requests_per_minute == 120
    assert config.security.account_requests_per_minute == 10
    assert config.security.unauthorized_limit == 20
    assert config.security.ban_seconds == 3600
    assert config.site.enabled is False
    assert config.paths.state_file == (tmp_path / "data" / "state.json").resolve()
    assert config.paths.db_file == (tmp_path / "data" / "info.db").resolve()


def test_legacy_wechrss_keys_are_ignored(tmp_path: Path) -> None:
    path = write_config(tmp_path, **{
        "[wechrss]": '[wechrss]\nenabled = false\nport = 0\nintegration_token = "REPLACE_ME"',
    })
    config = load_config(path)
    assert config.wechrss == load_config(write_config(tmp_path)).wechrss


def test_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="找不到配置文件"):
        load_config(tmp_path / "missing.toml")


def test_invalid_port_raises(tmp_path: Path) -> None:
    path = write_config(tmp_path).read_text(encoding="utf-8")
    path = path.replace("port = 8000", "port = 0")
    config_path = tmp_path / "config.toml"
    config_path.write_text(path, encoding="utf-8")

    with pytest.raises(ConfigError, match="port"):
        load_config(config_path)


def test_gitee_enabled_requires_fields(tmp_path: Path) -> None:
    config_path = write_config(
        tmp_path,
        **{
            "[gitee]\nenabled = false": "[gitee]\nenabled = true",
            "owner = \"owner\"": "owner = \"REPLACE_ME\"",
        },
    )

    with pytest.raises(ConfigError, match=r"\[gitee\]\.owner"):
        load_config(config_path)


def test_short_passphrase_raises(tmp_path: Path) -> None:
    config_path = write_config(
        tmp_path,
        **{"passphrase = \"passphrase123\"": "passphrase = \"short\""},
    )

    with pytest.raises(ConfigError, match="passphrase"):
        load_config(config_path)


def test_invalid_security_limit_raises(tmp_path: Path) -> None:
    config_path = write_config(
        tmp_path,
        **{"requests_per_minute = 120": "requests_per_minute = 0"},
    )

    with pytest.raises(ConfigError, match="requests_per_minute"):
        load_config(config_path)
