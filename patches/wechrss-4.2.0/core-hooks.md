# wechrss 4.2.0 核心文件小改动（共享限速）

> 目标版本：WechRss 4.2.0
> 日期：2026-11-07
> 这些改动只加“共享 RateLimiter”，不改变同步/抓取逻辑。
> `integration_api.py` 是新增文件，完整副本在同目录；`web_app.py` 只改了 `main()` hook，见 `web_app.patch`。

## 1. wechat_mp_fetcher.py

### 1.1 导入 threading

```python
import threading
```

### 1.2 RateLimiter 加线程锁

原来 `RateLimiter.wait()` 没有锁，只适合单 client 单线程使用。
现在同一个 limiter 会被同步、URL 补全、integration meta 共用，必须串行：

```python
class RateLimiter:
    def __init__(self, min_interval: float) -> None:
        self.min_interval = max(float(min_interval), 0.0)
        self.last = 0.0
        self._lock = threading.Lock()

    def wait(self) -> None:
        with self._lock:
            if not self.last:
                self.last = time.monotonic()
                return
            elapsed = time.monotonic() - self.last
            remaining = self.min_interval - elapsed
            if remaining > 0:
                time.sleep(remaining)
            self.last = time.monotonic()
```

### 1.3 WeReadMobileClient 支持传入共享 limiter

```python
def __init__(
    self,
    access_token: str,
    vid: str | int,
    *,
    timeout: float = 20.0,
    min_interval: float = 2.0,
    version_headers: dict[str, str] | None = None,
    limiter: RateLimiter | None = None,
) -> None:
    ...
    if limiter is None:
        self.limiter = RateLimiter(min_interval)
    else:
        # 共享限速器取所有调用方里最大的间隔，避免某个调用方把间隔调小
        limiter.min_interval = max(limiter.min_interval, float(min_interval))
        self.limiter = limiter
```

## 2. service.py

### 2.1 导入 RateLimiter

```python
from wechat_mp_fetcher import (
    Article,
    AuthExpiredError,
    FetcherError,
    RateLimiter,
    RiskControlError,
    WeReadMobileClient,
    ...
)
```

### 2.2 SyncService 持有一个共享 limiter

```python
self._rate_limiter = RateLimiter(self.request_interval)
```

### 2.3 `_client_for` 使用共享 limiter，并支持临时加大间隔

```python
def _client_for(
    self,
    record: WeReadCredentials,
    *,
    min_interval: float | None = None,
) -> WeReadMobileClient:
    headers = self.auth_client.version_headers() if record.profile.startswith("eink") else None
    return WeReadMobileClient(
        record.accessToken,
        record.vid,
        timeout=self.timeout,
        min_interval=(
            self.request_interval if min_interval is None else min_interval
        ),
        version_headers=headers,
        limiter=self._rate_limiter,
    )
```

### 2.4 给 integration meta 用的 client

```python
def meta_client(self) -> WeReadMobileClient:
    """给 integration meta 用的 client。

    单独起一个 client 但不单独起限速器：仍然和同步/补全共用
    `_rate_limiter`，所以不会形成第二路并发请求。
    """

    record = self.credentials.get_record()
    return self._client_for(
        record, min_interval=max(3.0, self.request_interval)
    )
```

## 3. 回滚方式

- 删除 `integration_api.py`，去掉 `web_app.py` 的 hook；
- 把上述三处改动还原（或直接用升级后的上游文件）；
- 我们的服务端在 meta API 返回 404/405 时会自动回退 `wechrss_bridge.py`。
