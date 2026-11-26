"""可调控速器。

内化自 wechrss 4.2.0（https://github.com/johamwon/wechrss），
Copyright (c) 2026 WeRSS contributors，MIT License。
修改说明与许可全文见项目根 THIRD-PARTY-NOTICES.md。

`RateLimiter.wait()` 的语义是「阻塞到允许发下一个请求」。这里保持一致，
但把 `min_interval` 的控制权收到 InfoHelper 手里。

## 为什么 setter 是 no-op

wechrss 的 `WeReadMobileClient` 构造时会执行
`limiter.min_interval = max(limiter.min_interval, min_interval)`（只升不降）。
如果沿用，`meta_client` 一被调用就会把全局间隔永久抬到 3 秒。
所以属性赋值被忽略，只有 `set_interval` 能改——而它只由配置/控制台调用。

## 下限

不设硬下限（配置层校验 ≥2 秒）；这里只做类型/负数保护。
"""

from __future__ import annotations

import threading
import time


class PolicyLimiter:
    def __init__(self, min_interval: float):
        self._min_interval = max(float(min_interval), 0.0)
        self._last = 0.0
        self._lock = threading.Lock()

    @property
    def min_interval(self) -> float:
        return self._min_interval

    @min_interval.setter
    def min_interval(self, value: float) -> None:  # noqa: ARG002
        # 故意忽略：只允许 set_interval 显式修改
        return

    def set_interval(self, value: float) -> float:
        self._min_interval = max(float(value), 0.0)
        return self._min_interval

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            remaining = self._min_interval - (now - self._last)
            if remaining > 0:
                time.sleep(remaining)
            self._last = time.monotonic()
