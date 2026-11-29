"""完整启动入口：本地服务 + natapp + 地址发布。

用法：
    .\\.venv\\Scripts\\python run.py

只启动 HTTP 服务（调试用）：
    .\\.venv\\Scripts\\python -m app.server
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from app.config import DEFAULT_CONFIG_PATH, PROJECT_ROOT, ConfigError, load_config
from app.publisher import FilePublisher, GiteePublisher, Publisher
from app.single_instance import InstanceLock
from app.state import StateError, load_or_create_state
from app.supervisor import Supervisor


def setup_logging(log_dir: Path) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    )

    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.handlers.clear()

    console = logging.StreamHandler()
    console.setFormatter(formatter)
    root.addHandler(console)

    file_handler = RotatingFileHandler(
        log_dir / "supervisor.log",
        maxBytes=1_000_000,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)

    # httpx 会把每个请求都打成 INFO，太吵
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def build_publisher(config) -> Publisher:
    if config.gitee.enabled:
        return GiteePublisher(config.gitee)
    # 没配 Gitee 时先写本地文件，方便端到端测试
    return FilePublisher(PROJECT_ROOT / "dist" / "endpoint.json")


def main() -> None:
    # Windows 控制台默认可能是 GBK；统一成 UTF-8，避免中文日志乱码
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    parser = argparse.ArgumentParser(description="启动 InfoHelper supervisor")
    parser.add_argument("--config", default=None, help="配置文件路径")
    parser.add_argument(
        "--force-publish",
        action="store_true",
        help="即使 state 里记录过同一地址，也重新发布一次（换 Gitee、补传时用）",
    )
    args = parser.parse_args()

    config_path = Path(args.config).resolve() if args.config else DEFAULT_CONFIG_PATH

    try:
        config = load_config(config_path)
        state = load_or_create_state(config.paths.state_file)
    except (ConfigError, StateError) as exc:
        print(f"[配置错误] {exc}")
        raise SystemExit(1)

    setup_logging(config.paths.log_dir)

    # 单实例：同一个隧道只能有一个 natapp，双开会报 already_registered
    # 并把后来者的整条链路停掉（2026-11-29 实测踩到）。
    lock = InstanceLock(config.paths.data_dir / "supervisor.lock")
    if not lock.acquire():
        print("[infohelper] 已经有一个 supervisor 在运行，本次启动取消。")
        print(f"  锁文件：{lock.path}")
        print("  查看进程：Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" "
              "| Where-Object { $_.CommandLine -like '*run.py*' }")
        print("  如果确认没在跑（极少见），删掉锁文件再试。")
        raise SystemExit(2)

    publisher = build_publisher(config)
    supervisor = Supervisor(
        config,
        state,
        publisher,
        config_path,
        force_publish=args.force_publish,
    )

    try:
        asyncio.run(supervisor.run())
    except KeyboardInterrupt:
        print("\n[infohelper] 收到 Ctrl+C，正在退出...")
    finally:
        if isinstance(publisher, GiteePublisher):
            publisher.close()
        lock.release()


if __name__ == "__main__":
    main()
