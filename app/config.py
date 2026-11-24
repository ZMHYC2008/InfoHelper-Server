"""配置加载。

为什么用 TOML：
- 支持注释，方便手动改；
- Python 3.11+ 标准库自带 tomllib，不需要额外依赖。

约定：
- 相对路径一律按项目根目录解析，而不是按当前工作目录；
- 密码、token 只在本地 config.toml 里，不写进代码；
- 这里只做“读入 + 校验 + 转成不可变对象”，不碰网络和数据库。
"""

from __future__ import annotations

import dataclasses
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

# app/config.py -> app/ -> 项目根目录
PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.toml"


class ConfigError(Exception):
    """配置缺失或格式不对。"""


@dataclass(frozen=True)
class ServerConfig:
    host: str
    port: int


@dataclass(frozen=True)
class NatappConfig:
    exe: str
    authtoken: str
    log_stdout: bool


@dataclass(frozen=True)
class GiteeConfig:
    enabled: bool
    api_base: str
    owner: str
    repo: str
    branch: str
    path: str
    access_token: str


@dataclass(frozen=True)
class WechrssConfig:
    credentials: Path
    ingest_interval_seconds: int
    # WeRead 请求最小间隔（秒）。下限 2 秒是防封号底线。
    request_interval_seconds: float = 2.0
    # 单次 HTTP 超时（秒）
    timeout_seconds: float = 20.0
    # 正常轮询周期（秒）。wechrss 是「每源 6 小时」，不是每 30 秒全量。
    sync_interval_seconds: int = 1800
    # 遇到风控后暂停多久（秒）；期间所有入口都不发出站请求。
    risk_pause_seconds: int = 21600


@dataclass(frozen=True)
class SealConfig:
    passphrase: str
    pbkdf2_iterations: int


@dataclass(frozen=True)
class ClientConfig:
    api_key: str
    # 客户端硬编码的期望 service_id，用于校验 /healthz
    service_id: str


@dataclass(frozen=True)
class SecurityConfig:
    """请求治理：日志、限流、按 IP 临时封禁。"""

    enabled: bool
    log_requests: bool
    # 每个 IP 每分钟的普通 /v1 请求上限
    requests_per_minute: int
    # POST /v1/accounts 单独限流：链接解析比读接口贵
    account_requests_per_minute: int
    # 窗口内累计 401 达到这个次数就封禁
    unauthorized_limit: int
    unauthorized_window_seconds: int
    ban_seconds: int
    log_retention_days: int


@dataclass(frozen=True)
class SiteConfig:
    """个人静态网站：挂在 `/`，不影响 `/healthz` 和 `/v1`。"""

    enabled: bool
    index: Path


@dataclass(frozen=True)
class HduSiteConfig:
    """学校官网渠道（`channel="site"`）。

    ## 为什么叫 hdusite 不叫 site

    `[site]` 已经被「个人静态网站」占了（根路径返回 HTML）。
    两个都叫 site 会让人以为是一件事。

    ## college 放在配置里

    现在是单用户场景（服务端跑在自己电脑上），所以"用户选哪个学院"
    存在配置文件里。将来要多用户时，这里会改成读订阅表 ——
    那时 `college` 字段就没用了，但保留它不碍事。
    """

    enabled: bool
    # 用户选的学院（单选，兼容旧配置）。
    college: str
    # 多选学院；非空时优先于 college。空 = 只抓校级公共栏目。
    colleges: tuple[str, ...] = ()
    # true = 抓全部 19 个学院（默认）
    all_colleges: bool = True
    # 抓取间隔（秒）。官网更新以"天"为单位，30 分钟足够。
    interval_seconds: int = 1800


@dataclass(frozen=True)
class AdminConfig:
    """本机浏览器控制台。只绑回环，绝不经过 natapp。"""

    enabled: bool = True
    host: str = "127.0.0.1"
    port: int = 8001


@dataclass(frozen=True)
class SyncDefaultsConfig:
    """全局抓取默认值；账号可以单独覆盖。"""

    default_interval_minutes: int = 360
    # 禁止抓取时段，如 "23:00-07:00"；空 = 不限制。
    quiet_hours: str = ""


@dataclass(frozen=True)
class ErkeConfig:
    """二课（erke）渠道：抓「报名中 / 进行中」的活动。

    ## 为什么没有 credentials / 密码

    erke 的接口是 CAS 保护的。纯 HTTP 逆向登录会撞上 reCAPTCHA v3，
    而存密码又违反项目既有边界。所以这里只有**周期**，token 走
    `app_meta` + 控制台输入框：token 换得勤（实测 44 分钟起），
    放 config.toml 的话每次换都要重启服务。

    ## 默认周期比官网短

    官网更新以「天」为单位，30 分钟都嫌密；二课是「报名窗口」，
    晚 20 分钟可能就报满了。默认 20 分钟，控制台可调到 5 分钟。
    """

    enabled: bool = True
    interval_seconds: int = 1200


def _valid_quiet(value: str) -> bool:
    try:
        start, end = value.split("-", 1)
        for part in (start, end):
            hour, minute = part.strip().split(":", 1)
            if not (0 <= int(hour) <= 23 and 0 <= int(minute) <= 59):
                return False
    except (ValueError, AttributeError):
        return False
    return True


@dataclass(frozen=True)
class PathsConfig:
    data_dir: Path
    state_file: Path
    db_file: Path
    log_dir: Path


@dataclass(frozen=True)
class AppConfig:
    server: ServerConfig
    natapp: NatappConfig
    gitee: GiteeConfig
    wechrss: WechrssConfig
    seal: SealConfig
    client: ClientConfig
    security: SecurityConfig
    site: SiteConfig
    paths: PathsConfig
    admin: AdminConfig = field(default_factory=AdminConfig)
    sync: SyncDefaultsConfig = field(default_factory=SyncDefaultsConfig)
    # 放最后并带默认值：老配置和测试里手写 AppConfig 时不必关心它
    hdusite: HduSiteConfig = field(
        default_factory=lambda: HduSiteConfig(
            enabled=False, college="", interval_seconds=1800
        )
    )
    erke: ErkeConfig = field(default_factory=ErkeConfig)


def _section(raw: dict, name: str) -> dict:
    value = raw.get(name)
    if not isinstance(value, dict):
        raise ConfigError(f"缺少 [{name}] 配置段")
    return value


def _require(section: dict, section_name: str, key: str, expected: type):
    if key not in section:
        raise ConfigError(f"[{section_name}] 缺少字段 {key}")
    value = section[key]
    if not isinstance(value, expected):
        raise ConfigError(
            f"[{section_name}].{key} 类型不对：期望 {expected.__name__}，实际 {type(value).__name__}"
        )
    return value


def _resolve_path(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return path.resolve()


def _check_secret(value: str, field: str) -> None:
    if not value or value == "REPLACE_ME":
        raise ConfigError(f"{field} 还没填。请打开 config.toml 修改。")


def load_config(path: str | Path | None = None) -> AppConfig:
    """读取并校验配置文件。出错时抛 ConfigError，信息尽量指出是哪一项。"""

    config_path = Path(path).resolve() if path else DEFAULT_CONFIG_PATH
    if not config_path.exists():
        raise ConfigError(
            f"找不到配置文件：{config_path}\n"
            f"请先复制 config.example.toml 为 config.toml，并填写必要字段。"
        )

    try:
        with config_path.open("rb") as f:
            raw = tomllib.load(f)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"配置文件不是合法的 TOML：{exc}") from exc

    server_raw = _section(raw, "server")
    natapp_raw = _section(raw, "natapp")
    gitee_raw = _section(raw, "gitee")
    wechrss_raw = _section(raw, "wechrss")
    seal_raw = _section(raw, "seal")
    client_raw = _section(raw, "client")
    security_raw = _section(raw, "security")
    paths_raw = _section(raw, "paths")

    port = _require(server_raw, "server", "port", int)
    if not 1 <= port <= 65535:
        raise ConfigError(f"[server].port 必须在 1~65535 之间，当前是 {port}")

    authtoken = _require(natapp_raw, "natapp", "authtoken", str)
    _check_secret(authtoken, "[natapp].authtoken")

    passphrase = _require(seal_raw, "seal", "passphrase", str)
    _check_secret(passphrase, "[seal].passphrase")
    if len(passphrase) < 8:
        raise ConfigError("[seal].passphrase 太短，至少 8 个字符")

    iterations = _require(seal_raw, "seal", "pbkdf2_iterations", int)
    if iterations < 10000:
        raise ConfigError("[seal].pbkdf2_iterations 太小，至少 10000")

    api_key = _require(client_raw, "client", "api_key", str)
    _check_secret(api_key, "[client].api_key")

    client_service_id = _require(client_raw, "client", "service_id", str)
    _check_secret(client_service_id, "[client].service_id")

    security_enabled = _require(security_raw, "security", "enabled", bool)
    security_log = _require(security_raw, "security", "log_requests", bool)
    requests_per_minute = _require(
        security_raw, "security", "requests_per_minute", int
    )
    if requests_per_minute < 1:
        raise ConfigError("[security].requests_per_minute 必须大于 0")
    account_requests_per_minute = _require(
        security_raw, "security", "account_requests_per_minute", int
    )
    if account_requests_per_minute < 1:
        raise ConfigError(
            "[security].account_requests_per_minute 必须大于 0"
        )
    unauthorized_limit = _require(
        security_raw, "security", "unauthorized_limit", int
    )
    if unauthorized_limit < 1:
        raise ConfigError("[security].unauthorized_limit 必须大于 0")
    unauthorized_window = _require(
        security_raw, "security", "unauthorized_window_seconds", int
    )
    if unauthorized_window < 10:
        raise ConfigError(
            "[security].unauthorized_window_seconds 不能小于 10 秒"
        )
    ban_seconds = _require(security_raw, "security", "ban_seconds", int)
    if ban_seconds < 60:
        raise ConfigError("[security].ban_seconds 不能小于 60 秒")
    log_retention_days = _require(
        security_raw, "security", "log_retention_days", int
    )
    if log_retention_days < 1:
        raise ConfigError("[security].log_retention_days 必须大于 0")

    # 个人网站是可选段：老配置没有 [site] 也能正常启动
    site_raw = raw.get("site", {})
    if not isinstance(site_raw, dict):
        raise ConfigError("[site] 必须是配置段")
    site_enabled = site_raw.get("enabled", False)
    if not isinstance(site_enabled, bool):
        raise ConfigError("[site].enabled 必须是布尔值")
    site_index_raw = site_raw.get("index", "")
    if not isinstance(site_index_raw, str):
        raise ConfigError("[site].index 必须是字符串路径")
    if site_enabled:
        if not site_index_raw.strip():
            raise ConfigError("[site].index 不能为空（启用个人网站时）")
        # 不在配置加载阶段要求文件存在：文件被临时移走时，
        # API/终端仍然应该能启动；路由会返回 404。
        site_index = _resolve_path(site_index_raw)
    else:
        site_index = (
            _resolve_path(site_index_raw)
            if site_index_raw.strip()
            else (PROJECT_ROOT / "site" / "index.html")
        )

    gitee_enabled = _require(gitee_raw, "gitee", "enabled", bool)
    if gitee_enabled:
        _check_secret(_require(gitee_raw, "gitee", "owner", str), "[gitee].owner")
        _check_secret(_require(gitee_raw, "gitee", "repo", str), "[gitee].repo")
        _check_secret(_require(gitee_raw, "gitee", "access_token", str), "[gitee].access_token")

    ingest_interval = _require(wechrss_raw, "wechrss", "ingest_interval_seconds", int)
    if ingest_interval < 5:
        raise ConfigError("[wechrss].ingest_interval_seconds 不能小于 5 秒")

    request_interval = float(wechrss_raw.get("request_interval_seconds", 2.0))
    if request_interval < 2.0:
        raise ConfigError(
            "[wechrss].request_interval_seconds 不能小于 2 秒（微信风控底线）"
        )
    timeout_seconds = float(wechrss_raw.get("timeout_seconds", 20.0))
    if timeout_seconds <= 0:
        raise ConfigError("[wechrss].timeout_seconds 必须大于 0")
    sync_interval = int(wechrss_raw.get("sync_interval_seconds", 1800))
    if sync_interval < 300:
        raise ConfigError(
            "[wechrss].sync_interval_seconds 不能小于 300 秒（避免高频打接口）"
        )
    risk_pause = int(wechrss_raw.get("risk_pause_seconds", 21600))
    if risk_pause < 600:
        raise ConfigError("[wechrss].risk_pause_seconds 不能小于 600 秒")

    # [hdusite] 是可选段：老配置没有它也能启动（默认关闭）
    hdusite_raw = raw.get("hdusite", {})
    if not isinstance(hdusite_raw, dict):
        raise ConfigError("[hdusite] 必须是配置段")
    hdusite_enabled = hdusite_raw.get("enabled", True)
    if not isinstance(hdusite_enabled, bool):
        raise ConfigError("[hdusite].enabled 必须是布尔值")
    hdusite_college = hdusite_raw.get("college", "")
    if not isinstance(hdusite_college, str):
        raise ConfigError("[hdusite].college 必须是字符串")
    hdusite_interval = hdusite_raw.get("interval_seconds", 1800)
    if not isinstance(hdusite_interval, int) or hdusite_interval < 60:
        raise ConfigError("[hdusite].interval_seconds 必须是不小于 60 的整数")
    hdusite_all_colleges = hdusite_raw.get("all_colleges", True)
    if not isinstance(hdusite_all_colleges, bool):
        raise ConfigError("[hdusite].all_colleges 必须是布尔值")

    # 校验学院名：拼错了直接报错，别等跑起来才发现一个都没抓
    hdusite_college = hdusite_college.strip()
    hdusite_colleges_raw = hdusite_raw.get("colleges", [])
    if not isinstance(hdusite_colleges_raw, list) or not all(
        isinstance(item, str) for item in hdusite_colleges_raw
    ):
        raise ConfigError("[hdusite].colleges 必须是字符串数组")
    hdusite_colleges = tuple(
        item.strip() for item in hdusite_colleges_raw if item.strip()
    )
    if hdusite_college or hdusite_colleges:
        from app.hdusite.sources import COLLEGES

        if hdusite_college and hdusite_college not in COLLEGES:
            raise ConfigError(
                f"[hdusite].college = {hdusite_college!r} 不是已知学院；"
                f"可用值：{', '.join(COLLEGES)}"
            )
        for name in hdusite_colleges:
            if name not in COLLEGES:
                raise ConfigError(
                    f"[hdusite].colleges 里的 {name!r} 不是已知学院；"
                    f"可用值：{', '.join(COLLEGES)}"
                )

    # [erke] 是可选段：老配置没有它也能启动（默认开启，没 token 就空转）
    erke_raw = raw.get("erke", {})
    if not isinstance(erke_raw, dict):
        raise ConfigError("[erke] 必须是配置段")
    erke_enabled = erke_raw.get("enabled", True)
    if not isinstance(erke_enabled, bool):
        raise ConfigError("[erke].enabled 必须是布尔值")
    erke_interval = erke_raw.get("interval_seconds", 1200)
    if not isinstance(erke_interval, int) or erke_interval < 300:
        raise ConfigError("[erke].interval_seconds 必须是不少于 300 的整数")

    # [admin] 是可选段：老配置没有它也能启动（默认开启 8001）
    admin_raw = raw.get("admin", {})
    if not isinstance(admin_raw, dict):
        raise ConfigError("[admin] 必须是配置段")
    admin_enabled = admin_raw.get("enabled", True)
    if not isinstance(admin_enabled, bool):
        raise ConfigError("[admin].enabled 必须是布尔值")
    admin_host = str(admin_raw.get("host", "127.0.0.1"))
    admin_port = int(admin_raw.get("port", 8001))
    if not 1 <= admin_port <= 65535:
        raise ConfigError(f"[admin].port 必须在 1~65535 之间，当前是 {admin_port}")

    # [sync] 是可选段：全局默认的抓取周期和禁止时段
    sync_raw = raw.get("sync", {})
    if not isinstance(sync_raw, dict):
        raise ConfigError("[sync] 必须是配置段")
    default_interval = int(sync_raw.get("default_interval_minutes", 360))
    if not 60 <= default_interval <= 10080:
        raise ConfigError("[sync].default_interval_minutes 必须在 60~10080 之间")
    quiet_hours = str(sync_raw.get("quiet_hours", "")).strip()
    if quiet_hours and not _valid_quiet(quiet_hours):
        raise ConfigError(
            "[sync].quiet_hours 格式应为 HH:MM-HH:MM，例如 23:00-07:00"
        )

    return AppConfig(
        server=ServerConfig(
            host=_require(server_raw, "server", "host", str),
            port=port,
        ),
        natapp=NatappConfig(
            exe=_require(natapp_raw, "natapp", "exe", str),
            authtoken=authtoken,
            log_stdout=_require(natapp_raw, "natapp", "log_stdout", bool),
        ),
        gitee=GiteeConfig(
            enabled=gitee_enabled,
            api_base=_require(gitee_raw, "gitee", "api_base", str).rstrip("/"),
            owner=gitee_raw.get("owner", ""),
            repo=gitee_raw.get("repo", ""),
            branch=gitee_raw.get("branch", "master"),
            path=gitee_raw.get("path", "endpoint.json"),
            access_token=gitee_raw.get("access_token", ""),
        ),
        wechrss=WechrssConfig(
            credentials=_resolve_path(
                _require(wechrss_raw, "wechrss", "credentials", str)
            ),
            ingest_interval_seconds=ingest_interval,
            request_interval_seconds=request_interval,
            timeout_seconds=timeout_seconds,
            sync_interval_seconds=sync_interval,
            risk_pause_seconds=risk_pause,
        ),
        seal=SealConfig(
            passphrase=passphrase,
            pbkdf2_iterations=iterations,
        ),
        client=ClientConfig(api_key=api_key, service_id=client_service_id),
        security=SecurityConfig(
            enabled=security_enabled,
            log_requests=security_log,
            requests_per_minute=requests_per_minute,
            account_requests_per_minute=account_requests_per_minute,
            unauthorized_limit=unauthorized_limit,
            unauthorized_window_seconds=unauthorized_window,
            ban_seconds=ban_seconds,
            log_retention_days=log_retention_days,
        ),
        site=SiteConfig(enabled=site_enabled, index=site_index),
        hdusite=HduSiteConfig(
            enabled=hdusite_enabled,
            college=hdusite_college,
            colleges=hdusite_colleges,
            all_colleges=hdusite_all_colleges,
            interval_seconds=hdusite_interval,
        ),
        erke=ErkeConfig(
            enabled=erke_enabled,
            interval_seconds=erke_interval,
        ),
        paths=PathsConfig(
            data_dir=_resolve_path(_require(paths_raw, "paths", "data_dir", str)),
            state_file=_resolve_path(_require(paths_raw, "paths", "state_file", str)),
            db_file=_resolve_path(_require(paths_raw, "paths", "db_file", str)),
            log_dir=_resolve_path(_require(paths_raw, "paths", "log_dir", str)),
        ),
        admin=AdminConfig(
            enabled=admin_enabled, host=admin_host, port=admin_port
        ),
        sync=SyncDefaultsConfig(
            default_interval_minutes=default_interval,
            quiet_hours=quiet_hours,
        ),
    )
