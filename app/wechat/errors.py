"""微信读书/微信抓取的异常。

内化自 wechrss 4.2.0（https://github.com/johamwon/wechrss），
Copyright (c) 2026 WeRSS contributors，MIT License。
修改说明与许可全文见项目根 THIRD-PARTY-NOTICES.md。

从 wechrss `wechat_mp_fetcher.py` 和 `weread_auth.py` 提炼，保持三类语义：

- `FetcherError`：抓取失败（网络、解析、接口错误）
- `AuthExpiredError`：登录失效（可以尝试续期一次）
- `RiskControlError`：风控/限频（**绝不**触发续期或重试）
- `WeReadAuthError`：登录流程本身失败（扫码/续期）
"""

from __future__ import annotations


class FetcherError(RuntimeError):
    """抓取失败。"""


class AuthExpiredError(FetcherError):
    """登录状态失效；调用方可以尝试续期一次。"""


class RiskControlError(FetcherError):
    """微信读书返回风控/限频；不要自动重试。

    `retry_after`：服务端 `Retry-After` 给出的秒数（没有则 None）。
    """

    def __init__(self, message: str, *, retry_after: int | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class ContentBlockedError(FetcherError):
    """微信页面要求验证/触发风控。"""


class WeReadAuthError(RuntimeError):
    """登录流程失败（二维码、续期、凭证格式）。"""


class QRExpiredError(WeReadAuthError):
    """二维码过期。"""


class QRDeclinedError(WeReadAuthError):
    """用户在微信里取消登录。"""
