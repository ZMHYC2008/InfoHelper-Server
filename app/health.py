"""FastAPI 应用。

提供：
- GET /         一个最小的返回，用来验证远程访问
- GET /healthz  给 supervisor 和客户端做“身份校验”（不需要 API key）
- /v1/*         业务接口（需要 X-API-Key），见 `app/api.py`

绑定在 127.0.0.1，由 natapp 把公网请求转发进来。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi import FastAPI
from fastapi.responses import FileResponse

from app.api import ApiError, build_router, install_error_handlers
from app.config import AppConfig
from app.db import init_db
from app.security import SecurityGuard, SecurityMiddleware
from app.state import State
from app.wechrss_client import WechrssIntegration

# 中国没有夏令时，直接用固定 +08:00，避免 Windows 上 zoneinfo 找不到时区数据
CHINA_TZ = timezone(timedelta(hours=8))

APP_VERSION = "0.2.0"


def _now_iso() -> str:
    return datetime.now(CHINA_TZ).isoformat(timespec="seconds")


def create_app(
    config: AppConfig,
    state: State,
    *,
    integration: WechrssIntegration | None = None,
) -> FastAPI:
    """构造 FastAPI 应用。

    `integration` 参数用于测试时注入假的 wechrss 客户端；
    生产环境不传，默认按配置连本机 wechrss。
    """

    # 独立运行 `python -m app.server` 时也要保证表存在；
    # 如果 supervisor 已经让 ingest 建过表，这里是幂等的。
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

    integration = integration or WechrssIntegration(config.wechrss)
    app.include_router(build_router(config, integration))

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

    return app
