"""微信读书协议层：抓取、登录、链接识别。

本包内化自 wechrss 4.2.0（https://github.com/johamwon/wechrss），
Copyright (c) 2026 WeRSS contributors，MIT License。
修改说明与许可全文见项目根 THIRD-PARTY-NOTICES.md。


这个包是从 wechrss 4.2.0 的四个能力提炼出来的（2026-11-23）：

1. 链接 → 公众号 ID（`identity.py`）
2. book_id → 文章列表（`client.py`）
3. review_id → 文章元信息（`client.py`）
4. 登录维持 + 状态（`auth.py`）

**不依赖 Flask、不启动 Scheduler、不碰 SQLite**。写库在 `app/sync.py`。
"""

from app.wechat.auth import (
    CredentialStore,
    LoginManager,
    WeReadAuthClient,
    WeReadCredentials,
)
from app.wechat.client import WeReadMobileClient
from app.wechat.errors import (
    AuthExpiredError,
    ContentBlockedError,
    FetcherError,
    RiskControlError,
    WeReadAuthError,
)
from app.wechat.identity import ArticleIdentity, resolve_article_identity
from app.wechat.limiter import PolicyLimiter

__all__ = [
    "ArticleIdentity",
    "AuthExpiredError",
    "ContentBlockedError",
    "CredentialStore",
    "FetcherError",
    "LoginManager",
    "PolicyLimiter",
    "RiskControlError",
    "WeReadAuthClient",
    "WeReadCredentials",
    "WeReadMobileClient",
    "WeReadAuthError",
    "resolve_article_identity",
]
