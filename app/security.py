"""请求治理：访问日志、按 IP 限流、401 过多临时封禁。

这一层只做“保护服务端”的事，不参与业务：

- 所有非 `/healthz`、非 `/` 的请求都记一条 `request_log`；
- 每个 IP 按分钟限流：普通 `/v1` 一个桶，`POST /v1/accounts` 一个更小的桶；
- 同一 IP 在窗口内累计太多次 401，就写入 `ip_ban` 并临时返回 403；
- 回环地址（127.0.0.1）永远不封禁，避免把自己/健康检查锁死。

为什么用内存计数 + SQLite 封禁表：
- 限流是高频判断，放内存最快；进程重启后计数清零可以接受；
- 封禁需要跨重启、能被 CLI 查看/解除，所以落 SQLite；
- 日志落 SQLite，方便 `tools/request_stats.py` 做简单统计。

真实 IP 的取法：
- natapp 会把客户端 IP 放进 `X-Forwarded-For` / `X-Real-IP`；
- 只有请求的对端是回环地址时才信任这些头（本机 uvicorn 后面就是 natapp）；
- 直连 `127.0.0.1` 的本地请求没有这些头，保留 socket 地址。
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from math import ceil

from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse, Response

from app.config import SecurityConfig
from app.db import (
    CHINA_TZ,
    active_bans,
    ban_ip,
    connect,
    log_request,
    now_iso,
    prune_request_log,
)

logger = logging.getLogger("infohelper.security")

# 健康检查和根路径不参与限流/封禁：supervisor 和客户端用它们确认服务活着
EXEMPT_PATHS = {"/", "/healthz"}

# 手工/自动封禁的数据库刷新间隔（秒）。CLI 在服务运行期间封禁也能在 5 秒内生效。
BAN_REFRESH_SECONDS = 5.0


def is_loopback(ip: str) -> bool:
    try:
        return ipaddress.ip_address(ip).is_loopback
    except ValueError:
        return False


def client_ip(request: Request) -> str:
    """取真实客户端 IP。

    只有对端是回环时才信任代理头；否则用 socket 地址，避免直连伪造。
    """

    peer = request.client.host if request.client else ""
    candidate = peer

    if is_loopback(peer):
        forwarded = request.headers.get("x-forwarded-for")
        real_ip = request.headers.get("x-real-ip")
        if forwarded:
            candidate = forwarded.split(",")[0].strip()
        elif real_ip:
            candidate = real_ip.strip()

    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return peer or "unknown"


def _error(status: int, code: str, message: str, retry_after: int | None = None) -> JSONResponse:
    headers = {"Cache-Control": "no-store"}
    if retry_after is not None:
        headers["Retry-After"] = str(max(1, int(retry_after)))
    return JSONResponse(
        status_code=status,
        content={"ok": False, "error": {"code": code, "message": message}},
        headers=headers,
    )


class SecurityGuard:
    """限流计数、失败计数、封禁缓存和日志写入。"""

    def __init__(self, config: SecurityConfig, db_path, *, clock=time.time):
        self.config = config
        self.db_path = db_path
        self._clock = clock
        self._lock = threading.Lock()

        # (ip, bucket) -> (窗口开始时间, 窗口内计数)
        self._windows: dict[tuple[str, str], tuple[float, int]] = {}
        # ip -> 窗口内 401 的时间列表
        self._failures: dict[str, list[float]] = {}
        # ip -> until_epoch
        self._bans: dict[str, int] = {}
        # ip -> 上次记录 403 的时间；封禁中的请求只每分钟记一条，避免刷日志
        self._blocked_log_at: dict[str, float] = {}
        self._last_ban_refresh = 0.0
        self._log_count = 0

        if config.enabled:
            self._reload_bans(force=True)
        if config.log_requests:
            self.prune_logs()

    # ---------- 封禁 ----------

    def _reload_bans(self, force: bool = False) -> None:
        now = self._clock()
        if not force and now - self._last_ban_refresh < BAN_REFRESH_SECONDS:
            return
        self._last_ban_refresh = now
        try:
            conn = connect(self.db_path)
            try:
                bans = active_bans(conn, int(now))
            finally:
                conn.close()
        except sqlite3.Error as exc:
            logger.warning("读取封禁表失败：%s", exc)
            return

        with self._lock:
            # 数据库是唯一事实来源：CLI 手工封禁/解封都要在 5 秒内生效。
            # apply_ban 会先同步写库，所以正常路径不会丢刚写入的封禁。
            self._bans = {
                ip: until for ip, until in bans.items() if until > now
            }

    def ban_until(self, ip: str, now: float | None = None) -> int:
        """返回该 IP 的封禁截止 epoch；未封禁返回 0。"""

        now = self._clock() if now is None else now
        self._reload_bans()
        with self._lock:
            until = self._bans.get(ip, 0)
            if until <= now:
                self._bans.pop(ip, None)
                return 0
            return int(until)

    def should_log_block(
        self, ip: str, now: float | None = None, *, window: float = 60.0
    ) -> bool:
        """封禁中的 IP 每分钟只记一条 403，防止刷爆 request_log。"""

        now = self._clock() if now is None else now
        with self._lock:
            last = self._blocked_log_at.get(ip, 0.0)
            if now - last < window:
                return False
            self._blocked_log_at[ip] = now
            if len(self._blocked_log_at) > 10_000:
                self._blocked_log_at = {
                    key: value
                    for key, value in self._blocked_log_at.items()
                    if now - value < 3600
                }
            return True

    def apply_ban(
        self,
        ip: str,
        reason: str,
        seconds: int,
        *,
        created_by: str = "auto",
    ) -> int:
        """在内存和数据库同时封禁，返回 until_epoch。"""

        now = self._clock()
        until = int(now + max(1, seconds))

        with self._lock:
            self._bans[ip] = max(self._bans.get(ip, 0), until)

        try:
            conn = connect(self.db_path)
            try:
                until = ban_ip(
                    conn,
                    ip=ip,
                    reason=reason,
                    seconds=seconds,
                    now_epoch=int(now),
                    now=now_iso(),
                    created_by=created_by,
                )
            finally:
                conn.close()
        except sqlite3.Error as exc:
            logger.warning("写入封禁表失败：%s", exc)

        logger.warning(
            "封禁 IP %s %d 秒（%s，来源 %s）", ip, seconds, reason, created_by
        )
        return until

    # ---------- 限流 ----------

    def check_rate(
        self, ip: str, bucket: str, now: float | None = None
    ) -> tuple[bool, int]:
        """返回 (是否允许, 拒绝时的 Retry-After 秒数)。"""

        now = self._clock() if now is None else now
        limit = (
            self.config.account_requests_per_minute
            if bucket == "accounts"
            else self.config.requests_per_minute
        )

        key = (ip, bucket)
        with self._lock:
            start, count = self._windows.get(key, (now, 0))
            if now - start >= 60:
                start, count = now, 0

            if count >= limit:
                retry = max(1, ceil(60 - (now - start)))
                return False, retry

            self._windows[key] = (start, count + 1)

            # 简单清理：窗口超过 2 分钟且数量过多时，丢掉过期项
            if len(self._windows) > 10_000:
                self._windows = {
                    k: v
                    for k, v in self._windows.items()
                    if now - v[0] < 120
                }

            return True, 0

    # ---------- 401 失败计数 ----------

    def register_failure(self, ip: str, now: float | None = None) -> int:
        """记录一次 401；达到阈值时自动封禁，返回封禁截止时间（0 表示没封）。"""

        if not self.config.enabled or is_loopback(ip):
            return 0

        now = self._clock() if now is None else now
        window = self.config.unauthorized_window_seconds

        with self._lock:
            failures = [
                t for t in self._failures.get(ip, []) if now - t < window
            ]
            failures.append(now)

            if len(failures) >= self.config.unauthorized_limit:
                self._failures.pop(ip, None)
                trigger = True
            else:
                self._failures[ip] = failures
                trigger = False

        if not trigger:
            return 0

        return self.apply_ban(
            ip,
            f"{self.config.unauthorized_window_seconds} 秒内 "
            f"{self.config.unauthorized_limit} 次 401",
            self.config.ban_seconds,
            created_by="auto",
        )

    # ---------- 日志 ----------

    def log(
        self,
        *,
        ip: str,
        method: str,
        path: str,
        status: int,
        latency_ms: int,
        account: str | None,
        created_at: str | None = None,
    ) -> None:
        if not self.config.log_requests:
            return

        try:
            conn = connect(self.db_path)
            try:
                log_request(
                    conn,
                    ip=ip,
                    method=method[:16],
                    path=path[:300],
                    status=int(status),
                    latency_ms=max(0, int(latency_ms)),
                    account=(account or None),
                    now=created_at or now_iso(),
                )
            finally:
                conn.close()
        except (sqlite3.Error, OSError) as exc:
            # 日志失败不能影响业务请求
            logger.warning("写请求日志失败：%s", exc)
            return

        self._log_count += 1
        if self._log_count % 500 == 0:
            self.prune_logs()

    def prune_logs(self) -> None:
        if not self.config.log_requests:
            return
        cutoff = (
            datetime.now(CHINA_TZ)
            - timedelta(days=self.config.log_retention_days)
        ).isoformat(timespec="seconds")
        try:
            conn = connect(self.db_path)
            try:
                deleted = prune_request_log(conn, cutoff)
            finally:
                conn.close()
            if deleted:
                logger.info("清理 %d 条过期请求日志（早于 %s）", deleted, cutoff)
        except (sqlite3.Error, OSError) as exc:
            logger.warning("清理请求日志失败：%s", exc)


class SecurityMiddleware(BaseHTTPMiddleware):
    def __init__(
        self,
        app,
        *,
        config: SecurityConfig,
        guard: SecurityGuard,
    ):
        super().__init__(app)
        self.config = config
        self.guard = guard

    @staticmethod
    def _bucket(method: str, path: str) -> str:
        return "accounts" if method == "POST" and path == "/v1/accounts" else "read"

    async def _log(
        self,
        *,
        ip: str,
        request: Request,
        status: int,
        latency_ms: int,
    ) -> None:
        account = request.query_params.get("account")
        if account:
            account = account[:200]
        await asyncio.to_thread(
            self.guard.log,
            ip=ip,
            method=request.method,
            path=request.url.path,
            status=status,
            latency_ms=latency_ms,
            account=account,
        )

    async def dispatch(self, request: Request, call_next) -> Response:
        path = request.url.path

        # 什么都不开时直接放行，避免无谓开销
        if not self.config.enabled and not self.config.log_requests:
            return await call_next(request)

        # 健康检查/根路径：不记日志、不限流、不封禁
        if path in EXEMPT_PATHS:
            return await call_next(request)

        ip = client_ip(request)
        now = time.time()

        if self.config.enabled:
            until = self.guard.ban_until(ip, now)
            if until:
                retry = max(1, int(until - now))
                # 封禁中的请求量可能很大；每分钟只记一条，避免日志被刷爆
                if self.guard.should_log_block(ip, now):
                    await self._log(
                        ip=ip,
                        request=request,
                        status=403,
                        latency_ms=0,
                    )
                return _error(
                    403,
                    "banned",
                    f"IP 已被临时封禁，{retry} 秒后重试",
                    retry,
                )

            allowed, retry = self.guard.check_rate(
                ip, self._bucket(request.method, path), now
            )
            if not allowed:
                await self._log(
                    ip=ip,
                    request=request,
                    status=429,
                    latency_ms=0,
                )
                return _error(
                    429,
                    "rate_limited",
                    f"请求过于频繁，{retry} 秒后重试",
                    retry,
                )

        started = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            latency_ms = int((time.perf_counter() - started) * 1000)
            await self._log(
                ip=ip, request=request, status=500, latency_ms=latency_ms
            )
            raise

        latency_ms = int((time.perf_counter() - started) * 1000)
        await self._log(
            ip=ip,
            request=request,
            status=response.status_code,
            latency_ms=latency_ms,
        )

        # 累计 401：达到阈值时自动封禁。当前请求仍然返回 401。
        if self.config.enabled and response.status_code == 401:
            await asyncio.to_thread(self.guard.register_failure, ip)

        return response
