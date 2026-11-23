"""FastAPI 应用。

提供：
- GET /         一个最小的返回，用来验证远程访问
- GET /healthz  给 supervisor 和客户端做“身份校验”（不需要 API key）
- /v1/*         业务接口（需要 X-API-Key），见 `app/api.py`

绑定在 127.0.0.1，由 natapp 把公网请求转发进来。
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse

from app.api import ApiError, build_router, install_error_handlers
from app.config import AppConfig
from app.db import init_db
from app.security import SecurityGuard, SecurityMiddleware
from app.state import State

# 中国没有夏令时，直接用固定 +08:00，避免 Windows 上 zoneinfo 找不到时区数据
CHINA_TZ = timezone(timedelta(hours=8))

APP_VERSION = "0.2.0"

# 头像文件名白名单：只允许单层文件名，不能带 `/`、`\`、`:`；
# 下面还会单独拒绝 `.`/`..`，并校验解析后的路径确实在 avatars 目录里。
_AVATAR_NAME_RE = re.compile(r"[A-Za-z0-9_.-]+")

_AVATAR_MEDIA_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".ico": "image/x-icon",
    ".svg": "image/svg+xml",
}


def _now_iso() -> str:
    return datetime.now(CHINA_TZ).isoformat(timespec="seconds")


def create_app(
    config: AppConfig,
    state: State,
) -> FastAPI:
    """构造 FastAPI 应用。

    微信抓取已内化（`app/wechat` + `app/sync`），这里不再需要 wechrss 客户端。
    """

    # 独立运行 `python -m app.server` 时也要保证表存在；
    # 如果 supervisor 已经让 sync 建过表，这里是幂等的。
    init_db(config.paths.db_file)

    app = FastAPI(
        title="InfoHelper Local Server",
        version=APP_VERSION,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    # 请求治理：日志、限流、401 过多封禁。
    # 放在最外层，任何业务异常/401 都能被记录。
    guard = SecurityGuard(config.security, config.paths.db_file)
    app.state.security_guard = guard
    app.add_middleware(
        SecurityMiddleware,
        config=config.security,
        guard=guard,
    )

    install_error_handlers(app)

    app.include_router(build_router(config))

    if config.site.enabled:

        @app.get("/")
        def site_root():
            """个人静态网站：natapp 公网根路径直接展示。"""
            if not config.site.index.is_file():
                raise ApiError(
                    404, "site_not_found", f"个人网站文件不存在：{config.site.index}"
                )
            return FileResponse(
                str(config.site.index),
                media_type="text/html; charset=utf-8",
                headers={"Cache-Control": "no-cache"},
            )

    else:

        @app.get("/")
        def root() -> dict:
            """最小返回：用来确认“远程能访问到这台机器”。"""
            return {
                "service": "infohelper-local-server",
                "ok": True,
                "message": "hello from local server",
            }

    @app.get("/healthz")
    def healthz() -> dict:
        """健康检查兼身份校验。

        注意：这个接口不需要 API key。客户端在发送带 key 的请求之前，
        先用它确认地址后面的服务是不是同一个。
        """
        return {
            "ok": True,
            "service_id": state.service_id,
            "version": APP_VERSION,
            "time": _now_iso(),
        }

    @app.get("/avatars/{filename}")
    def avatar(filename: str) -> FileResponse:
        """账号头像（公开可读，不鉴权）。

        ## 为什么要自己校验文件名

        `FileResponse` 会原样打开路径。只要文件名里能混进斜杠、反斜杠或 `..`，
        请求 `/avatars/..%2F..%2Fconfig.toml` 就可能读到 `data/avatars/` 之外。
        这里做三层防护：

        1. 正则只允许 `[A-Za-z0-9_.-]+`（没有分隔符）；
        2. 单独拒绝 `.` 和 `..`（它们能通过上面的正则）；
        3. `resolve()` 后确认父目录就是 `data/avatars/`。

        头像都是脚本一次性抓到本地的，客户端直接拼 `api_base + avatar_url`。
        """

        if (
            not _AVATAR_NAME_RE.fullmatch(filename)
            or filename in {".", ".."}
        ):
            raise HTTPException(404, "not found")

        avatars_dir = Path(config.paths.data_dir) / "avatars"
        path = avatars_dir / filename
        try:
            resolved = path.resolve()
            # 第 3 层：即使上面的规则被绕过，也不允许逃出 avatars 目录
            if resolved.parent != avatars_dir.resolve() or not resolved.is_file():
                raise HTTPException(404, "not found")
        except OSError:
            raise HTTPException(404, "not found")

        return FileResponse(
            str(resolved),
            media_type=_AVATAR_MEDIA_TYPES.get(resolved.suffix.lower()),
        )

    return app
