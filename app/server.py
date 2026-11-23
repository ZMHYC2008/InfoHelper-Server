"""只启动 HTTP 服务。

平时由 supervisor 作为子进程调用；调试时可以单独运行：

    python -m app.server
"""

from __future__ import annotations

import argparse

import uvicorn

from app.config import load_config
from app.health import create_app
from app.state import load_or_create_state


def main() -> None:
    parser = argparse.ArgumentParser(description="启动 InfoHelper HTTP 服务")
    parser.add_argument("--config", default=None, help="配置文件路径")
    args = parser.parse_args()

    config = load_config(args.config)
    state = load_or_create_state(config.paths.state_file)
    app = create_app(config, state)

    uvicorn.run(
        app,
        host=config.server.host,
        port=config.server.port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
