"""启动/复用 wechrss，并提供健康检查。

策略：
- 如果 `127.0.0.1:8080/api/health` 已经健康，直接复用，不启动第二个实例；
- 如果没在运行、端口也空着，用 wechrss 自己的 venv 启动 `web_app.py`；
- 如果端口被占用但健康检查失败，不盲目再起一个；
- 退出时只停止我们自己启动的实例，不杀用户手动启动的那个。
"""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import BinaryIO

import httpx

from app.config import WechrssConfig

logger = logging.getLogger("infohelper.wechrss")


class WechrssManager:
    def __init__(self, config: WechrssConfig, log_dir: Path):
        self.config = config
        self.log_dir = log_dir

        self.proc: asyncio.subprocess.Process | None = None
        self.managed = False
        self._log_file: BinaryIO | None = None

    @property
    def base_url(self) -> str:
        return f"http://{self.config.host}:{self.config.port}"

    async def health(
        self,
        timeout: float = 3.0,
        client: httpx.AsyncClient | None = None,
    ) -> dict | None:
        """返回 /api/health 的 JSON；不可用时返回 None。"""

        owns_client = client is None
        if client is None:
            client = httpx.AsyncClient(timeout=timeout)

        try:
            response = await client.get(self.base_url + "/api/health")
            if response.status_code != 200:
                return None
            data = response.json()
            return data if isinstance(data, dict) else None
        except (httpx.HTTPError, ValueError):
            return None
        finally:
            if owns_client:
                await client.aclose()

    async def _port_in_use(self) -> bool:
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self.config.host, self.config.port),
                timeout=2.0,
            )
        except (OSError, asyncio.TimeoutError):
            return False

        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        return True

    def _log_health(self, data: dict) -> None:
        logger.info(
            "wechrss 健康：version=%s scheduler=%s sources=%s articles=%s",
            data.get("version"),
            data.get("scheduler"),
            data.get("sources"),
            data.get("articles"),
        )

    async def ensure_running(self, wait_seconds: float = 30.0) -> bool:
        """确保 wechrss 可用；返回是否可用。"""

        # 我们自己启动的进程还活着：保持 managed 状态
        if self.proc is not None and self.proc.returncode is None:
            data = await self.health()
            if data is not None:
                self.managed = True
                self._log_health(data)
                return True
            logger.warning("我们启动的 wechrss 还活着但健康检查失败")
            return False

        # 用户已经手动启动的实例：复用，不接管
        data = await self.health()
        if data is not None:
            self.managed = False
            self._log_health(data)
            logger.info("复用已运行的 wechrss：%s", self.base_url)
            return True

        if not self.config.manage:
            logger.warning("wechrss 未运行，且 [wechrss].manage=false")
            return False

        if await self._port_in_use():
            logger.error(
                "wechrss 端口 %s:%d 被占用但健康检查失败；不启动第二个实例",
                self.config.host,
                self.config.port,
            )
            return False

        self.log_dir.mkdir(parents=True, exist_ok=True)
        if self._log_file is None:
            self._log_file = open(self.log_dir / "wechrss.log", "ab", buffering=0)

        cmd = [
            self.config.python,
            self.config.web_app,
            "--host",
            self.config.host,
            "--port",
            str(self.config.port),
        ]
        logger.info("启动 wechrss：%s", " ".join(cmd))

        try:
            env = dict(os.environ)
            env["WECHAT_MP_INTEGRATION_TOKEN"] = self.config.integration_token
            self.proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(self.config.root),
                stdout=self._log_file,
                stderr=asyncio.subprocess.STDOUT,
                env=env,
            )
        except (FileNotFoundError, OSError) as exc:
            logger.error("无法启动 wechrss：%s", exc)
            return False

        self.managed = True

        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait_seconds
        while loop.time() < deadline:
            data = await self.health()
            if data is not None:
                self._log_health(data)
                return True
            if self.proc.returncode is not None:
                logger.error("wechrss 启动后退出，code=%s", self.proc.returncode)
                return False
            await asyncio.sleep(1.0)

        logger.error("等待 wechrss 就绪超时")
        return False

    async def stop(self) -> None:
        if self.managed and self.proc is not None and self.proc.returncode is None:
            logger.info("停止 wechrss ...")
            self.proc.terminate()
            try:
                await asyncio.wait_for(self.proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                logger.warning("wechrss 没有在 5 秒内退出，强制结束")
                self.proc.kill()

        if self._log_file is not None:
            self._log_file.close()
            self._log_file = None

        self.proc = None
        self.managed = False
