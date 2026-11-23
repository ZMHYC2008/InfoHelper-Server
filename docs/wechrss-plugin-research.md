# wechrss 插件化可行性调研

只读调研，未改动 wechrss 任何文件。行号以 `external/wechrss/` 下源码为准。

## 结论速览

| 问题 | 结论 |
| --- | --- |
| 不启动 Scheduler 直接 `sync_source` | **可以**，同步在调用线程内完成，Scheduler 只是触发器 |
| 限速接管 | **可以**，但 `max()` 只升不降，`meta_client` 会把下限永久抬到 3s |
| 登录脱离 Web UI | **可以**，`LoginManager` 在 `weread_auth.py`，纯内存状态 + 回调落盘 |
| 插件接口 | 见文末草案，只依赖 `AppDB` / `SyncService` / `CredentialStore` |

---

## Q1：不启动 Scheduler，直接调 `SyncService.sync_source`？

**可以。** `sync_source`（`service.py:830-870`）只依赖 `self.db`、`self.credentials`、`self.auth_client`、`self._rate_limiter`，从不读 `Scheduler` 的任何属性。

**同步是否在调用线程完成**
- `wait=True`：`self._lock.acquire(blocking=True)`（`service.py:834`）后在**当前线程**跑完整个 HTTP + 写库，返回 `SyncResult`。
- `wait=False`：`acquire(blocking=False)` 失败立即抛 `FetcherError("已有同步任务正在运行…")`（`service.py:835`）。
- `_lock` 是普通 `threading.Lock`，无超时；若前一个同步卡住，`wait=True` 会一直等（上游 `requests` timeout 默认 20s，`service.py:684`，最终会返回）。

**是否依赖 Scheduler 状态**
- 否。`Scheduler._run`（`service.py:1136-1152`）只做「`due_sources()` → `queue_sync()`」，以及可选的 `maybe_backfill()`；这些都不是 `sync_source` 的前置条件。
- 反向依赖要记住：`sync_source` **会写** `sources.next_sync_at`（`service.py:472`），Scheduler 才消费它。不启动 Scheduler 时该字段无人读取，无害。

**后台线程 / 队列的隐藏依赖**
- 只有 `queue_sync` 会起后台线程 `werss-sync`（`service.py:730-732`）并维护 `_pending` / `_queued`（`720-763`）；**直接调 `sync_source` 不会创建任何线程**。
- 若走 `queue_sync`，结果拿不到（`_drain_queue` 丢弃返回值，`service.py:743-750`），只能轮询 DB。我们服务端要结果就应直接 `sync_source(wait=True)`。
- 唯一的隐藏 I/O：`notify_webhooks` 在**调用线程**里用 `urllib` POST（`service.py:872-891`，超时 10s/个）。新文章且 `webhooks` 表非空时会阻塞。不用的化把 `webhooks` 表清空即可。

**返回值与异常**
- 成功/业务失败统一返回 `SyncResult(source_id, received, new_count, content_blocked, status, message)`（`service.py:112-119`）。
- `status ∈ {ok, risk_control, auth_expired, error}`，网络/解析/业务错误都在 `service.py:849-854` 被**吞成 result**，不抛异常。
- 真正抛异常的只有两种情况：公众号不存在（`service.py:831-833`）、锁被占用（`service.py:835`），都是 `FetcherError`。
- 调用方必须判 `result.status`，不能只靠 try/except。

**写哪些表**（全部在 wechrss 自己的 SQLite）
- `sync_runs`：开始 insert（`service.py:462-468`），结束 update（`service.py:470-485`）；`sources` 同步更新 `last_status/last_error/last_sync_at/next_sync_at/last_success_at/last_new_at`（`service.py:466`、`478-484`）。
- `articles`：逐篇 upsert（`service.py:841-847` → `wechat_mp_fetcher.py:468-495`）。
- `app_settings.account_issue`：`auth_expired` / `risk_control` 时写，成功时清空（`service.py:856-859`）。
- `webhooks`：仅在新文章且配置了 webhook 时更新 `last_triggered_at/last_status`（`service.py:578-584`）。

---

## Q2：限速怎么接管？

**RateLimiter 算法**（`wechat_mp_fetcher.py:228-249`）
- 单实例一个 `time.monotonic()` 的 `last` + `threading.Lock`。
- `wait()`：第一次调用只记录 `last` 并**直接返回**（不 sleep）；之后 `remaining = min_interval - (now - last)`，`>0` 才 `time.sleep(remaining)`，然后刷新 `last`（`236-249`）。
- 不是令牌桶、没有抖动、不区分接口；`wait()` 在持锁期间 sleep，所以并发调用会被串行化。
- 全程只有这一处 sleep：`wechat_mp_fetcher.py:248`。其它 `time.sleep` 只在 `scripts/bootstrap.py:86` 和测试里。

**`min_interval` 的硬编码 / 夹取值**
1. `SyncService.__init__`：`self.request_interval = max(float(request_interval), 2.0)`（`service.py:689`）——配置低于 2s 一律变 2s。
2. `WeReadMobileClient.__init__`：默认参数 `min_interval=2.0`（`wechat_mp_fetcher.py:259`），仅在没有传 limiter 时用于新建。
3. `SyncService._client_for`：未显式给 `min_interval` 就用 `self.request_interval`（`service.py:776-778`）。
4. `SyncService.meta_client`：`min_interval=max(3.0, self.request_interval)`（`service.py:792`）。
5. `RateLimiter.__init__`：`max(float(min_interval), 0.0)`（`wechat_mp_fetcher.py:236`）。
6. **关键副作用**：`WeReadMobileClient` 对共享 limiter 执行 `limiter.min_interval = max(limiter.min_interval, min_interval)`（`wechat_mp_fetcher.py:273`）——只升不降。所以只要调过一次 `meta_client`，共享限速器就被永久抬到 ≥3s，之后正常同步也变 3s。接管时要避开这条路径或自己实现 limiter。

**能否传入自定义 limiter**
- 现有 API 没有 `limiter` 入口：`_client_for` 写死 `limiter=self._rate_limiter`（`service.py:780`），`SyncService` 构造参数也没有。
- 可行接法（按侵入度排序）：
  1. 构造后直接替换属性 `service._rate_limiter = MyLimiter(...)`。要求 duck-typing：`wait()` + 可写 `min_interval`（会被 `wechat_mp_fetcher.py:273` 写）。**注意**：替换后仍会被 `273` 行抬到 `max(你的值, request_interval)`，且 `meta_client` 还会再抬到 3s。
  2. 继承 `SyncService`，覆写 `_client_for` 与 `meta_client`，把 limiter 作为构造参数传下去（干净，但依赖私有方法名）。
  3. 给 `WeReadMobileClient` 传 `limiter` 自己建 client（绕过 `SyncService` 的同步逻辑，只用于补全单篇，参考 `app/wechrss_bridge.py:81-87`）。
- 若我们的限速策略是「按接口配额 / 全局令牌桶」，建议选 2：`RateLimiter.wait()` 的语义是「阻塞到允许发请求」，实现同样的 `wait()` 即可无缝替换。

---

## Q3：登录能否脱离 Web UI？

**能，且不经过 Flask。** `LoginManager` 定义在 `weread_auth.py:379`（不在 `web_app.py`），`web_app.py` 只是装配（`web_app.py:742-746`）。

**调用方式**
- `LoginManager(auth_client, persist, deadline_seconds=300)`（`weread_auth.py:384-405`）。
- `start()`：状态机进入 `requesting`，起 daemon 线程 `weread-qr-login`，**立即返回**当前状态（`weread_auth.py:415-431`）。已在 `ACTIVE`（`requesting/waiting/scanned/exchanging/initializing`）时直接返回旧状态，不重复起线程（`382`、`417-418`）。
- `_run()`（`438-491`）：`request_qr()` → 循环 `poll_qr_once()` → `exchange_qr(wx_code)` → `initialize_feature()` → `persist(credentials)` → `status=success`（`472`、`476-482`）。
- `cancel()`（`433-436`）置事件并改成 `cancelled`；`status()`（`407-409`）返回 `{status, message, qr, confirmUrl, startedAt, expiresAt, account}`。

**二维码来源**
- `qr_data_uri(confirm_url)` **本地用 qrcode 生成 PNG 并 base64**，返回 `data:image/png;base64,...`（`weread_auth.py:138-145`），前端可直接 `<img src=...>`，不依赖外部图片服务。
- 同时返回 `confirmUrl = https://open.weixin.qq.com/connect/confirm?uuid=...`（`weread_auth.py:218-219`）；`uuid` 只用于内部轮询，`QRRequest` 里没有 token（`97-101`），可安全渲染。

**状态存哪**
- 登录过程状态：**只在内存**（`self._state`，`weread_auth.py:397-405`），进程重启即丢。
- 登录结果：`persist` 回调 → `SyncService.save_credentials`（`service.py:708-710`）→ `CredentialStore.save_record` → 写 `credentials.json`（权限 0600，`service.py:182-202`）。
- 没有「登录成功事件」，只能轮询 `status()`；要在成功时通知我们服务端，最干净的做法是包一层 persist 回调，在里面落我们自己的账号表。

**轮询接口**
- 直接 `login_manager.status()`；HTTP 版是 `GET /api/login/status`（`web_app.py:673-674`），表单入口 `POST /settings/login/start|cancel`（`web_app.py:551-560`）。
- 建议我们侧轮询 1s；终端用户扫码后状态序：`waiting → scanned → exchanging → initializing → success`。

**account_issue**
- 写：`SyncService` 在同步/补全结果里写 `app_settings.account_issue`（`service.py:857`、`906`、`909`），`refresh_credentials` 失败时写 `auth_expired`（`810`）。
- 读：`SyncService.account_issue()`（`service.py:702-706`），值是 `""` / `auth_expired` / `risk_control`。
- 它是 wechrss DB 里的字符串，不是内存态；插件只要用同一个 DB 文件就能读到，跨重启保留。

**不经过 Flask 直接调**：可行。唯一约束是 wechrss 采用**扁平模块**（`import service` / `weread_auth` / `wechat_mp_fetcher`），插件需要 `sys.path.insert(0, wechrss_root)`。现成例子：`app/wechrss_bridge.py:41-52`。

---

## Q4：插件接口草案

只依赖 `AppDB` / `SyncService` / `CredentialStore`，不 import `web_app` / `integration_api`，不启动 Scheduler。

```python
# 建议位置：local-server/app/wechrss_plugin/api.py
class WechrssPlugin:
    def __init__(
        self,
        *,
        db_path: Path,                 # wechrss SQLite，可复用现有 data/wechat_mp.db
        credentials_path: Path,        # credentials.json
        wechrss_root: Path,            # 用于 sys.path 与版本校验
        request_interval: float = 2.0, # 会被夹到 >=2.0（service.py:689）
        timeout: float = 20.0,         # 微信读书接口超时
        qr_deadline_seconds: int = 300,
        limiter: "LimiterLike | None" = None,  # wait() + 可写 min_interval
        on_credentials: Callable[[dict], None] | None = None,
    ) -> None: ...

    # 账号
    def account_status(self) -> dict: ...      # configured/source/vid_hint/refreshable/profile/name/account_issue
    def refresh_credentials(self) -> dict: ... # 续期并落盘；失败抛 AuthExpiredError

    # 抓取（我们控制调度，直接阻塞调用）
    def sync(self, book_id: str) -> dict: ...
        # -> {"source_id": int, "status": "ok|risk_control|auth_expired|error",
        #     "received": int, "new_count": int, "content_blocked": int,
        #     "message": str, "account_issue": str}
    def fetch_review(self, review_id: str) -> dict: ...
        # -> {"summary","mp_name","url","publish_at","cover_url","original_id"}
        # 合并自 app/wechrss_bridge.py:117-142 的解析逻辑

    # 登录（不依赖 Flask）
    def login_start(self) -> dict: ...   # status/message/qr(data URI)/confirmUrl/expiresAt
    def login_status(self) -> dict: ...
    def login_cancel(self) -> None: ...
    def close(self) -> None: ...
```

**必须从我们服务端传入的参数**
- `db_path`、`credentials_path`：不要用 wechrss 的 `WECHAT_MP_DATA` 默认路径（`web_app.py:31-33`），显式传。
- `request_interval` + `timeout`：对应 `WEREAD_MIN_INTERVAL` / `HTTP_TIMEOUT`（`web_app.py:733-737`），但由我们配置决定。
- `limiter`：我们自己的限速实现；不传则退回 wechrss 的固定间隔。
- `on_credentials`：登录/续期成功回调，用来把账号信息写进我们 DB（替代前端轮询）。
- `qr_deadline_seconds`：对应 `WEREAD_QR_DEADLINE_SECONDS`（`web_app.py:744`）。

**必须由我们服务端接管的**
- 调度：不调 `queue_sync`，用 `sync_source(wait=True)` 放在自己的线程池（`asyncio.to_thread`）；注意 wechrss 内部还有一把 `_lock`（`service.py:692`），两把锁不要互相等待。
- 限速：替换 `service._rate_limiter` 或继承覆写 `_client_for` / `meta_client`，避开 3s 的只升不降副作用（`service.py:792` + `wechat_mp_fetcher.py:273`）。
- 登录：`LoginManager` 直接持有；状态不落盘，进程重启后需重新扫码，要接受这一点或自己持久化。

**初始化副作用（要知情）**
- `AppDB.__init__` 会建表、补列、强制 `fetch_content=0`，并回填 `last_success_at/last_new_at`（`service.py:261-291`）。插件 `__init__` 就会写 DB，不是只读打开。
- `wechrss` 的 `integration_api.py` 和 `web_app.py` 可以完全不用；保留它们只会带来 Flask/WSGI 依赖。
