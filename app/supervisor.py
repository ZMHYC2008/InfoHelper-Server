"""supervisor：把本地服务、微信同步、官网抓取、natapp、地址发布串起来。

进程模型：

```text
supervisor (run.py)
├── python -m app.sync        # 微信抓取 → info.db（内化，不再有 wechrss 进程）
├── python -m app.hdusite.cli # 官网抓取
├── python -m app.erke.cli    # 二课活动同步（token 人工维护，20 分钟一轮）
├── python -m app.server      # 本地 HTTP 服务
├── python -m app.admin.server# 本机控制台（只绑回环）
└── natapp.exe                # 内网穿透客户端，stdout 被 supervisor 读取
```

为什么不把 uvicorn 放在同一个进程：
- 子进程隔离更干净，重启/信号互不影响；
- supervisor 只需要通过 HTTP 和日志跟它们交互。

状态机：
- natapp 输出 `status=online` + `forwarding` → 公网 /healthz 校验 service_id
  → 通过才加密并发布到 Gitee；失败就退避重试，不发布死地址。
- `reconnecting` / `disconnected` → 保留上次发布的地址，等新地址。
- 致命错误（token_invalid、tunnel_banned 等）→ 停止，不反复重试。
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import BinaryIO

import httpx

from app import watchdog
from app.config import PROJECT_ROOT, AppConfig
from app.crypto import seal
from app.natapp_parser import (
    NatappParseError,
    NatappStatus,
    decode_line,
    parse_status_line,
)
from app.publisher import PublishError, Publisher
from app.state import State, save_state

CHINA_TZ = timezone(timedelta(hours=8))
logger = logging.getLogger("infohelper.supervisor")

# 这些是“再试也没用”的业务错误，应立即停止
FATAL_REASONS = {
    "token_invalid",
    "tunnel_banned",
    "traffic_exhausted",
    "tunnel_expired",
    "arrears",
    "trial_ended",
}

# 隧道被另一个 natapp 占着：**不是**致命错误，重试即可（对方退出就能拿到）。
# 正常情况被 run.py 的单实例锁挡住了，只有残留进程才会走到这里。
TUNNEL_CONFLICT_REASONS = {"already_registered"}


def build_document(api_base: str) -> dict:
    """构造要放进公告栏的明文文档。

    只放地址：service_id 由客户端硬编码，用来校验 /healthz。
    """

    return {"api_base": api_base.rstrip("/")}


def publish_key(document: dict | None) -> str | None:
    """用于判断“地址有没有变”的键。"""

    if not isinstance(document, dict):
        return None
    api_base = document.get("api_base")
    if not isinstance(api_base, str):
        return None
    return api_base.rstrip("/")


async def verify_public_endpoint(
    api_base: str,
    expected_service_id: str,
    *,
    attempts: int = 3,
    timeout: float = 5.0,
    client: httpx.AsyncClient | None = None,
) -> bool:
    """通过公网地址请求 /healthz，确认返回的 service_id 是自己。"""

    url = api_base.rstrip("/") + "/healthz"
    owns_client = client is None
    if client is None:
        client = httpx.AsyncClient(timeout=timeout)

    try:
        for attempt in range(1, attempts + 1):
            try:
                response = await client.get(url)
                if response.status_code == 200:
                    data = response.json()
                    if data.get("ok") is True and data.get("service_id") == expected_service_id:
                        return True
                    logger.warning(
                        "公网 /healthz 返回了意外的 service_id：%s",
                        data.get("service_id"),
                    )
                else:
                    logger.warning("公网 /healthz 返回 HTTP %s", response.status_code)
            except (httpx.HTTPError, ValueError) as exc:
                # ValueError 包括“返回的不是 JSON”（比如隧道插了广告页）
                logger.warning("公网 /healthz 第 %d 次失败：%s", attempt, exc)

            if attempt < attempts:
                await asyncio.sleep(min(2 ** (attempt - 1), 5))

        return False
    finally:
        if owns_client:
            await client.aclose()


class RestartBackoff:
    """子进程重启退避。

    ## 为什么需要

    三个 worker（微信同步 / 官网抓取 / 控制台）原来是**固定** 5/10/5 秒重启。
    如果崩溃原因是持续性的（配置写坏、端口被占、依赖缺失），它们会以这个
    固定节奏无限重启：刷爆日志、反复争抢 SQLite 写锁，而且几乎没法从中断里
    看出一句话。

    改成指数退避：1 → 2 → 4 → … → `max_delay`。关键是**稳定运行一段时间后要清零**，
    否则一次偶发崩溃会让之后的每次重启都等很久。

    对齐 `_run_natapp_forever` 的既有做法（`min(backoff * 2, 60)`），
    只是加了"稳定运行即重置"。
    """

    def __init__(
        self,
        *,
        initial: float = 1.0,
        max_delay: float = 60.0,
        reset_after: float = 60.0,
    ):
        self.initial = initial
        self.max_delay = max_delay
        # 连续运行超过这个秒数，就认为这次启动是成功的，退避清零
        self.reset_after = reset_after
        self._delay = initial
        self._started_at = 0.0

    def on_started(self) -> None:
        self._started_at = time.monotonic()

    def next_delay(self) -> float:
        """返回本次重启前该等多久，并推进退避。"""

        uptime = time.monotonic() - self._started_at if self._started_at else 0.0
        if uptime >= self.reset_after:
            self._delay = self.initial

        delay = self._delay
        self._delay = min(self._delay * 2, self.max_delay)
        return delay


class Supervisor:

    def __init__(
        self,
        config: AppConfig,
        state: State,
        publisher: Publisher,
        config_path: Path,
        force_publish: bool = False,
    ):
        self.config = config
        self.state = state
        self.publisher = publisher
        self.config_path = config_path

        self.shutdown_event = asyncio.Event()
        self.server_proc: asyncio.subprocess.Process | None = None
        self.natapp_proc: asyncio.subprocess.Process | None = None
        self.server_monitor: asyncio.Task | None = None
        self.publish_task: asyncio.Task | None = None

        self.wechrss = None  # 兼容旧属性名；内化后不再有 wechrss 进程
        self.ingest_proc: asyncio.subprocess.Process | None = None
        self.ingest_log: BinaryIO | None = None
        self.ingest_monitor: asyncio.Task | None = None

        # 学校官网渠道的抓取 worker
        self.site_proc: asyncio.subprocess.Process | None = None
        self.site_log: BinaryIO | None = None
        self.site_monitor: asyncio.Task | None = None

        # 二课（erke）活动同步 worker
        self.erke_proc: asyncio.subprocess.Process | None = None
        self.erke_log: BinaryIO | None = None
        self.erke_monitor: asyncio.Task | None = None

        # 浏览器控制台（只绑回环）
        self.admin_proc: asyncio.subprocess.Process | None = None
        self.admin_log: BinaryIO | None = None
        self.admin_monitor: asyncio.Task | None = None

        # 运行自检：发现「渠道静默停摆」并写日志（控制台另有一条红条）
        self.watchdog_task: asyncio.Task | None = None

        # 「隧道被占用」连续出现多少次（在线后清零），用于日志限流
        self._tunnel_conflicts = 0

        # AI 标注**不在服务端做** —— 用用户自己的 DeepSeek key 在客户端跑。
        # 服务端只提供文章来源与告知。见 docs/architecture-correction.md。

        # 三个 worker 的重启退避（原来都是固定间隔，容易无限快速重启）
        self.ingest_backoff = RestartBackoff()
        self.site_backoff = RestartBackoff(initial=1.0, max_delay=120.0)
        self.admin_backoff = RestartBackoff()
        self.erke_backoff = RestartBackoff(initial=1.0, max_delay=120.0)

        self.publish_generation = 0
        self.publish_lock = asyncio.Lock()
        # force_publish 用于“换了 Gitee 仓库/补传”时忽略旧记录
        self.published_key = None if force_publish else publish_key(state.last_published)

    # ---------- 生命周期 ----------

    async def run(self) -> None:
        try:
            await self._start_ingest()
            self.ingest_monitor = asyncio.create_task(
                self._monitor_ingest(), name="ingest-monitor"
            )

            await self._start_site()
            self.site_monitor = asyncio.create_task(
                self._monitor_site(), name="site-monitor"
            )

            await self._start_erke()
            self.erke_monitor = asyncio.create_task(
                self._monitor_erke(), name="erke-monitor"
            )

            await self._start_server()
            if not await self._wait_for_local_health():
                logger.error("本地服务没有就绪，退出")
                return

            self.server_monitor = asyncio.create_task(
                self._monitor_server(), name="server-monitor"
            )

            await self._start_admin()
            self.admin_monitor = asyncio.create_task(
                self._monitor_admin(), name="admin-monitor"
            )

            self.watchdog_task = asyncio.create_task(
                self._watchdog_loop(), name="watchdog"
            )

            await self._run_natapp_forever()
        finally:
            await self._stop_children()

    async def _start_ingest(self) -> None:
        log_dir = self.config.paths.log_dir
        log_dir.mkdir(parents=True, exist_ok=True)

        if self.ingest_log is not None:
            self.ingest_log.close()

        self.ingest_log = open(log_dir / "sync.log", "ab", buffering=0)
        cmd = [
            sys.executable,
            "-m",
            "app.sync",
            "--loop",
            "--config",
            str(self.config_path),
        ]
        logger.info("启动微信同步 worker：%s", " ".join(cmd))

        try:
            self.ingest_proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(PROJECT_ROOT),
                stdout=self.ingest_log,
                stderr=asyncio.subprocess.STDOUT,
            )
        except (FileNotFoundError, OSError) as exc:
            logger.error("无法启动入库 worker：%s", exc)
            self.ingest_proc = None
        else:
            self.ingest_backoff.on_started()

    async def _monitor_ingest(self) -> None:
        while not self.shutdown_event.is_set():
            proc = self.ingest_proc
            if proc is None:
                return

            code = await proc.wait()
            if self.shutdown_event.is_set():
                return

            delay = self.ingest_backoff.next_delay()
            logger.error(
                "入库 worker 退出（code=%s），%.0f 秒后重启", code, delay
            )
            try:
                await asyncio.wait_for(
                    self.shutdown_event.wait(), timeout=delay
                )
                return
            except asyncio.TimeoutError:
                pass

            await self._start_ingest()

    async def _start_site(self) -> None:
        """启动学校官网抓取 worker。

        ## 为什么独立成一个进程

        它和微信同步 worker 完全独立：数据源不同（HTTP vs 微信读书接口）、
        失败模式不同（官网挂了不影响微信）。合成一个进程的话，
        一边出问题会拖死另一边。

        ## 学院怎么定

        从配置 `[hdusite].colleges` 读（多选）；空则用 `[hdusite].college`；
        都空表示只抓校级公共栏目。
        """
        interval = self.config.hdusite.interval_seconds

        if not self.config.hdusite.enabled:
            logger.info("[hdusite].enabled = false，跳过官网抓取")
            return

        log_dir = self.config.paths.log_dir
        log_dir.mkdir(parents=True, exist_ok=True)

        if self.site_log is not None:
            self.site_log.close()

        self.site_log = open(log_dir / "hdusite.log", "ab", buffering=0)
        cmd = [
            sys.executable,
            "-m",
            "app.hdusite.cli",
            "--loop",
            "--config",
            str(self.config_path),
        ]
        # 不传 --interval：让它每轮重读控制台里的设置（app_meta），
        # 否则控制台改了周期必须重启 worker 才生效。
        # 控制台没设置时，它会回落到 [hdusite].interval_seconds。
        if self.config.hdusite.all_colleges:
            cmd.append("--all-colleges")
            # 从注册表读实际数量，不写死（学院会变，写死必然漂移）
            from app.hdusite.sources import COLLEGE_DEPARTMENTS

            label = f"全部 {len(COLLEGE_DEPARTMENTS)} 个学院"
        else:
            colleges = list(self.config.hdusite.colleges) or (
                [self.config.hdusite.college]
                if self.config.hdusite.college
                else []
            )
            for name in colleges:
                cmd.extend(["--college", name])
            label = "、".join(colleges) or "(仅公共栏目)"

        logger.info(
            "启动官网抓取 worker：%s（学院=%s，间隔=%ds，可在控制台「设置」调整）",
            " ".join(cmd),
            label,
            interval,
        )

        try:
            self.site_proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(PROJECT_ROOT),
                stdout=self.site_log,
                stderr=asyncio.subprocess.STDOUT,
            )
        except (FileNotFoundError, OSError) as exc:
            logger.error("无法启动官网抓取 worker：%s", exc)
            self.site_proc = None
        else:
            self.site_backoff.on_started()

    async def _monitor_site(self) -> None:
        while not self.shutdown_event.is_set():
            proc = self.site_proc
            if proc is None:
                return

            code = await proc.wait()
            if self.shutdown_event.is_set():
                return

            delay = self.site_backoff.next_delay()
            logger.error(
                "官网抓取 worker 退出（code=%s），%.0f 秒后重启", code, delay
            )
            try:
                await asyncio.wait_for(
                    self.shutdown_event.wait(), timeout=delay
                )
                return
            except asyncio.TimeoutError:
                pass

            await self._start_site()

    async def _start_erke(self) -> None:
        """启动二课活动同步 worker。

        ## 为什么要独立进程

        它的失败模式和另外两个 worker 完全不同：token 是**人工粘的**，
        会周期性失效。失效期间它每轮什么都不做，但不能影响微信/官网。

        ## 周期从哪来

        不传 `--interval`，让它每轮重读控制台设置（`app_meta`），
        否则在控制台改周期必须重启 worker。没设置时回落到
        `[erke].interval_seconds`（默认 1200 秒）。
        """

        if not self.config.erke.enabled:
            logger.info("[erke].enabled = false，跳过二课同步")
            return

        log_dir = self.config.paths.log_dir
        log_dir.mkdir(parents=True, exist_ok=True)

        if self.erke_log is not None:
            self.erke_log.close()

        self.erke_log = open(log_dir / "erke.log", "ab", buffering=0)
        cmd = [
            sys.executable,
            "-m",
            "app.erke.cli",
            "--loop",
            "--config",
            str(self.config_path),
        ]
        logger.info(
            "启动二课同步 worker：%s（间隔=%ds，可在控制台「设置」调整）",
            " ".join(cmd),
            self.config.erke.interval_seconds,
        )

        try:
            self.erke_proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(PROJECT_ROOT),
                stdout=self.erke_log,
                stderr=asyncio.subprocess.STDOUT,
            )
        except (FileNotFoundError, OSError) as exc:
            logger.error("无法启动二课同步 worker：%s", exc)
            self.erke_proc = None
        else:
            self.erke_backoff.on_started()

    async def _monitor_erke(self) -> None:
        while not self.shutdown_event.is_set():
            proc = self.erke_proc
            if proc is None:
                return

            code = await proc.wait()
            if self.shutdown_event.is_set():
                return

            delay = self.erke_backoff.next_delay()
            logger.error(
                "二课同步 worker 退出（code=%s），%.0f 秒后重启", code, delay
            )
            try:
                await asyncio.wait_for(
                    self.shutdown_event.wait(), timeout=delay
                )
                return
            except asyncio.TimeoutError:
                pass

            await self._start_erke()

    async def _start_admin(self) -> None:
        """启动本机浏览器控制台（只绑回环，不经过 natapp）。"""

        if not self.config.admin.enabled:
            logger.info("[admin].enabled = false，跳过控制台")
            return

        log_dir = self.config.paths.log_dir
        log_dir.mkdir(parents=True, exist_ok=True)

        if self.admin_log is not None:
            self.admin_log.close()

        self.admin_log = open(log_dir / "admin.log", "ab", buffering=0)
        cmd = [
            sys.executable,
            "-m",
            "app.admin.server",
            "--config",
            str(self.config_path),
        ]
        logger.info("启动控制台：%s", " ".join(cmd))

        try:
            self.admin_proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(PROJECT_ROOT),
                stdout=self.admin_log,
                stderr=asyncio.subprocess.STDOUT,
            )
        except (FileNotFoundError, OSError) as exc:
            logger.error("无法启动控制台：%s", exc)
            self.admin_proc = None
        else:
            self.admin_backoff.on_started()

    async def _monitor_admin(self) -> None:
        while not self.shutdown_event.is_set():
            proc = self.admin_proc
            if proc is None:
                return

            code = await proc.wait()
            if self.shutdown_event.is_set():
                return

            delay = self.admin_backoff.next_delay()
            logger.error("控制台退出（code=%s），%.0f 秒后重启", code, delay)
            try:
                await asyncio.wait_for(
                    self.shutdown_event.wait(), timeout=delay
                )
                return
            except asyncio.TimeoutError:
                pass

            await self._start_admin()

    # ---------- 运行自检 ----------

    def _log_issue(self, issue: watchdog.Issue, prefix: str = "发现") -> None:
        text = f"[自检] {prefix}（{issue.channel}）：{issue.message}"
        if issue.severity == watchdog.ERROR:
            logger.error(text)
        else:
            logger.warning(text)

    async def _watchdog_loop(self) -> None:
        """每 5 分钟检查一次各渠道是否静默停摆。

        只做「读库 + 写日志」，不碰数据、不发请求；新问题写 ERROR，
        恢复写 INFO，同一个问题最多每 6 小时再提醒一次。
        自检自身出异常绝不能拖垮 supervisor，所以整段都兜住。
        """

        tracker = watchdog.IssueTracker()
        logger.info("运行自检已启动（每 %d 秒一次）", watchdog.CHECK_INTERVAL_SECONDS)

        while not self.shutdown_event.is_set():
            try:
                issues = await asyncio.to_thread(
                    watchdog.collect_issues, self.config
                )
            except Exception as exc:  # noqa: BLE001 - 自检不能反过来弄停服务
                logger.error("运行自检失败：%s", exc)
            else:
                new, resolved, reminders = tracker.update(issues)
                for issue in new:
                    self._log_issue(issue)
                for issue in resolved:
                    logger.info(
                        "[自检] 已恢复（%s）：%s", issue.channel, issue.message
                    )
                for issue in reminders:
                    self._log_issue(issue, prefix="仍未恢复")

            try:
                await asyncio.wait_for(
                    self.shutdown_event.wait(),
                    timeout=watchdog.CHECK_INTERVAL_SECONDS,
                )
                return
            except asyncio.TimeoutError:
                pass

    async def _start_server(self) -> None:
        cmd = [
            sys.executable,
            "-m",
            "app.server",
            "--config",
            str(self.config_path),
        ]
        logger.info("启动本地服务：%s", " ".join(cmd))
        try:
            self.server_proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(PROJECT_ROOT),
                stdout=None,
                stderr=None,
            )
        except (FileNotFoundError, OSError) as exc:
            logger.error("无法启动本地服务：%s", exc)
            self.shutdown_event.set()

    async def _wait_for_local_health(self, timeout: float = 20.0) -> bool:
        host = self.config.server.host
        if host in ("0.0.0.0", "::"):
            host = "127.0.0.1"
        url = f"http://{host}:{self.config.server.port}/healthz"
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout

        async with httpx.AsyncClient(timeout=2.0) as client:
            while loop.time() < deadline:
                if self.shutdown_event.is_set():
                    return False
                try:
                    response = await client.get(url)
                    if response.status_code == 200:
                        logger.info("本地服务已就绪：%s", url)
                        return True
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.5)

        logger.error("等待本地服务超时：%s", url)
        return False

    async def _monitor_server(self) -> None:
        proc = self.server_proc
        if proc is None:
            return
        code = await proc.wait()
        if not self.shutdown_event.is_set():
            logger.error("本地服务退出（code=%s），停止 supervisor", code)
            self.shutdown_event.set()
            self._terminate_natapp()

    async def _run_natapp_forever(self) -> None:
        backoff = 1
        while not self.shutdown_event.is_set():
            started = await self._start_natapp()
            if not started:
                break

            await self._read_natapp()

            if self.shutdown_event.is_set():
                break

            logger.warning("natapp 已退出，%d 秒后重启", backoff)
            try:
                await asyncio.wait_for(self.shutdown_event.wait(), timeout=backoff)
                break
            except asyncio.TimeoutError:
                pass
            backoff = min(backoff * 2, 60)

    async def _start_natapp(self) -> bool:
        args = [self.config.natapp.exe, f"-authtoken={self.config.natapp.authtoken}"]
        if self.config.natapp.log_stdout:
            args.append("-log=stdout")

        logger.info("启动 natapp：%s", self.config.natapp.exe)
        try:
            self.natapp_proc = await asyncio.create_subprocess_exec(
                *args,
                cwd=str(Path(self.config.natapp.exe).resolve().parent),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            return True
        except (FileNotFoundError, OSError) as exc:
            logger.error("无法启动 natapp：%s", exc)
            self.shutdown_event.set()
            return False

    async def _read_natapp(self) -> None:
        proc = self.natapp_proc
        if proc is None or proc.stdout is None:
            return

        while True:
            raw = await proc.stdout.readline()
            if not raw:
                break

            line = decode_line(raw)
            logger.debug("natapp: %s", line)

            try:
                status = parse_status_line(line)
            except NatappParseError as exc:
                logger.warning("状态行解析失败：%s | %s", exc, line)
                continue

            if status is not None:
                await self._handle_status(status)

        await proc.wait()

    async def _handle_status(self, status: NatappStatus) -> None:
        logger.info(
            "natapp status=%s forwarding=%s local=%s",
            status.status,
            status.forwarding,
            status.local,
        )

        if status.status == "online" and status.forwarding:
            self._tunnel_conflicts = 0
            self._schedule_publish(status.forwarding)
            return

        if status.status == "error":
            reason = status.values.get("reason", "")
            fatal = status.values.get("fatal", "").lower() == "true"
            if fatal or reason in FATAL_REASONS:
                logger.error("natapp 致命错误：%s", status.values)
                self.shutdown_event.set()
                self._terminate_natapp()
                return

            if reason in TUNNEL_CONFLICT_REASONS:
                # 不致命：对方（残留进程）退出后就能拿到隧道，所以继续重试。
                # 每分钟重试一次，日志限流避免刷屏。
                self._tunnel_conflicts += 1
                if self._tunnel_conflicts == 1 or self._tunnel_conflicts % 10 == 0:
                    logger.error(
                        "natapp 隧道被占用（already_registered，第 %d 次）："
                        "另一个 natapp 正在使用同一隧道，公网入口暂时不可用；"
                        "本机 127.0.0.1 与控制台不受影响。"
                        "若确认是残留进程，执行："
                        "Get-CimInstance Win32_Process -Filter \"Name='natapp.exe'\" | "
                        "Where-Object { $_.CommandLine -like '*local-server*' } | "
                        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }",
                        self._tunnel_conflicts,
                    )
                return

    def _terminate_natapp(self) -> None:
        proc = self.natapp_proc
        if proc is not None and proc.returncode is None:
            proc.terminate()

    # ---------- 发布 ----------

    def _schedule_publish(self, api_base: str) -> None:
        key = publish_key(build_document(api_base))
        if key == self.published_key:
            logger.info("地址未变化，跳过发布")
            return

        self.publish_generation += 1
        generation = self.publish_generation

        if self.publish_task and not self.publish_task.done():
            self.publish_task.cancel()

        self.publish_task = asyncio.create_task(
            self._publish_when_ready(api_base, generation),
            name="publish",
        )
        self.publish_task.add_done_callback(self._on_publish_done)

    @staticmethod
    def _on_publish_done(task: asyncio.Task) -> None:
        """避免发布任务里的未捕获异常静默消失。"""

        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error(
                "发布任务异常：%r",
                exc,
                exc_info=(type(exc), exc, exc.__traceback__),
            )

    async def _publish_when_ready(self, api_base: str, generation: int) -> None:
        # 刚上线时本地服务可能还没通，重试几次再判断
        delays = [0, 2, 5, 10, 20, 30]
        for delay in delays:
            if delay:
                await asyncio.sleep(delay)
            if generation != self.publish_generation or self.shutdown_event.is_set():
                return

            if await verify_public_endpoint(
                api_base,
                self.state.service_id,
                attempts=1,
                timeout=5.0,
            ):
                await self._publish(api_base, generation)
                return

        logger.error("地址 %s 多次校验失败，暂不发布", api_base)

    async def _publish(self, api_base: str, generation: int) -> None:
        async with self.publish_lock:
            # 等锁期间地址可能又变了
            if generation != self.publish_generation or self.shutdown_event.is_set():
                return

            document = build_document(api_base)
            envelope = await asyncio.to_thread(
                seal,
                document,
                self.config.seal.passphrase,
                self.config.seal.pbkdf2_iterations,
            )
            content = json.dumps(envelope, ensure_ascii=False, indent=2) + "\n"
            message = (
                "chore: update endpoint "
                + datetime.now(CHINA_TZ).isoformat(timespec="seconds")
            )

            try:
                written = await asyncio.wait_for(
                    asyncio.to_thread(self.publisher.publish, content, message),
                    timeout=30,
                )
            except asyncio.TimeoutError:
                logger.error("发布超时（30 秒），跳过本轮")
                return
            except PublishError as exc:
                logger.error("发布失败：%s", exc)
                return

            # 发布期间地址又变了：不要把旧文档记为已发布
            if generation != self.publish_generation:
                return

            if written:
                logger.info("已发布新地址：%s", api_base)
            else:
                logger.info("公告栏内容未变，跳过提交")

            self.state.last_published = document
            self.published_key = publish_key(document)
            save_state(self.config.paths.state_file, self.state)

    # ---------- 清理 ----------

    async def _stop_children(self) -> None:
        if self.publish_task and not self.publish_task.done():
            self.publish_task.cancel()

        for task in (
            self.server_monitor,
            self.ingest_monitor,
            self.site_monitor,
            self.erke_monitor,
            self.admin_monitor,
            self.watchdog_task,
        ):
            if task is not None and not task.done():
                task.cancel()

        for name, proc in (
            ("natapp", self.natapp_proc),
            ("server", self.server_proc),
            ("sync", self.ingest_proc),
            ("hdusite", self.site_proc),
            ("erke", self.erke_proc),
            ("admin", self.admin_proc),
        ):
            if proc is None or proc.returncode is not None:
                continue
            logger.info("停止 %s ...", name)
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                logger.warning("%s 没有在 5 秒内退出，强制结束", name)
                proc.kill()

        if self.ingest_log is not None:
            self.ingest_log.close()
            self.ingest_log = None

        if self.site_log is not None:
            self.site_log.close()
            self.site_log = None

        if self.erke_log is not None:
            self.erke_log.close()
            self.erke_log = None

        if self.admin_log is not None:
            self.admin_log.close()
            self.admin_log = None
