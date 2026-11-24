# wechrss Integration API 补丁设计

> 状态：**Phase 1 + 账号管理 + meta API 已实现并验证**（2026-11-07）。
> 已在 18080 副本和正式实例验证；用户重新登录后，正式 meta 成功路径与 enrich HTTP 已跑通。
> 目标版本：WechRss **4.2.0**（`VERSION:1`）
> 参考：`docs/wechrss-analysis.md`、`docs/wechrss-adapter-notes.md`

## 0. 推荐结论

- **Phase 1（建议先做）**：只加两个账号端点
  - `POST /api/integration/accounts`：链接解析 + 幂等加公众号。
  - `GET /api/integration/accounts`：列出监测中的公众号。
- **Phase 2（建议推迟）**：`POST /api/integration/review-meta`。用户刚触发过风控，且现有 `SyncService` 的 client/limiter 是“每次操作新建”，要做对必须再加一个**共享限速 hook**；不建议在风控未恢复时上线。
- 补丁形态：**新增 `integration_api.py` + 在 `web_app.main()` 加 5~8 行 hook**；不改 `WebApp.__call__`、不改核心同步逻辑。
- 账号端点不调用微信读书接口（短链解析只访问公开文章页），风险和改动都小；`review-meta` 才需要 WeRead，放到 Phase 2。
- 保留现有 SQLite + bridge 适配器作为 fallback；我们的服务端用 `WECHRSS_MODE=api|bridge` 切换。

## 1. 现状与 hook 点

WechRss 是单进程 WSGI：

- `WebApp.__call__(environ, start_response)` 负责全部路由（`web_app.py:305-726`）。
- `_authorized()` 在入口统一做 Basic Auth / Feed token 校验（`web_app.py:138-154,326-329`）。
- `main()`：`build_runtime()` → `scheduler.start()` → `make_server(..., app, ...)`（`web_app.py:750-767`）。
- `ThreadingWSGIServer` 是线程池 WSGI 服务器（`web_app.py:101-102`），同步阻塞的链接解析不会阻塞其他请求。

**推荐 hook：只改 `main()`，用 wrapper 分流，不碰 `__call__`。**

```python
# web_app.py:755-761 附近，只加这一段
app, scheduler = build_runtime()
scheduler.start()

try:
    from integration_api import IntegrationAPI, IntegrationRouter
    app = IntegrationRouter(
        app,
        IntegrationAPI(app.db, app.credentials, app.service, app.scheduler),
    )
except ImportError:
    print("[integration] integration_api.py not found; integration API disabled",
          file=sys.stderr)
```

为什么用 wrapper：

- `/api/integration/*` 走独立鉴权（`X-Integration-Token`），不需要改 `_authorized()`，也不会和 Basic Auth/Feed token 逻辑纠缠。
- 非 integration 路径原样交给 `WebApp`，现有管理页面、RSS、`/api/*` 行为不变。
- 只改 `main()`，补丁冲突面最小；上游升级后容易重放。

`IntegrationRouter` 结构：

```python
class IntegrationRouter:
    def __init__(self, web_app, integration_app):
        self.web_app = web_app
        self.integration_app = integration_app

    def __call__(self, environ, start_response):
        path = environ.get("PATH_INFO", "")
        if path == "/api/integration" or path.startswith("/api/integration/"):
            return self.integration_app(environ, start_response)
        return self.web_app(environ, start_response)
```

`IntegrationAPI` 直接接收运行时对象（`web_app.py:113-122` 已有这些属性）：

- `db`: `AppDB`
- `credentials`: `CredentialStore`
- `service`: `SyncService`
- `scheduler`: `Scheduler`

## 2. 新模块 `integration_api.py`

建议放在 wechrss 根目录（和 `web_app.py` 同级，import 最自然；上游不会带这个文件，冲突概率低）。

职责：

- JSON 读写（`Content-Type: application/json; charset=utf-8`，`Cache-Control: no-store`）。
- 鉴权：`X-Integration-Token` + 可选 loopback 限制。
- 版本/schema 检查：`VERSION == "4.2.0"`，`sources/articles` 预期列存在。
- 三个路由；Phase 1 只启用两个账号端点。
- 一个进程级写锁（`threading.Lock`）串行化 `add_source`；一个 `_meta_lock` 串行化 Phase 2 的 WeRead 调用。
- 不创建 `AppDB`/`SyncService`/`Scheduler`；不调用 `build_runtime()`；不调用 `scheduler.start()`。
- 统一错误体：`{"ok": false, "error": {"code": "...", "message": "..."}}`。

## 3. API 设计

### 3.1 `POST /api/integration/accounts`

请求：

```json
{"link": "https://mp.weixin.qq.com/s/..."}
```

可选扩展：`{"book_id": "MP_WXS_3073501248", "name": "..."}`，用于客户端已知 book_id 时跳过链接解析（重复重试更便宜）。

处理流程：

1. 解析 JSON，校验 `link` 或 `book_id`；body 上限 1 MB。
2. 若给 `link`：`resolve_article_identity(link, timeout=20, browser_fallback=True)`（`article_identity.py:279-324`）。
   - 长链（含 `__biz`）零网络；短链 `/s/<token>` 走公开页 + Playwright 兜底。
   - 异常 `ArticleIdentityError`：非法链接 → 400；429/验证文案/浏览器失败 → 502。
3. 取 `identity.book_id`、`identity.account_name`、`identity.title`。
4. 在 `_write_lock` 内：
   - `db.list_sources()` 查同 `book_id`（`service.py:345-353`）。
   - 已存在 → 返回 200，`status="exists"`，不写库。
   - 不存在 → `db.add_source(source_value=identity.book_id, name=identity.account_name or identity.title or identity.book_id, interval_minutes=360, rss_limit=50)`（`service.py:365-400`）。
   - 可选：用 `db.connect()` 把 `article_url` 补成原始 `link`（`add_source` 用 book_id 入参时该字段为空，仅展示用）。
   - 并发竞态：`add_source` 可能因 UNIQUE 抛 `FetcherError("...已存在")`；捕获后重新查一次，按 `exists` 返回。
5. 同步状态：
   - 若 `service.account_issue()` 非空 → 返回 `sync="paused"`，并带 `account_issue`；**仍然允许添加**（添加不消耗 WeRead 配额）。
   - 否则 → `sync="scheduled"`。`add_source` 已把 `next_sync_at=now`，运行中的 Scheduler 会在 ≤30 秒内接手（`service.py:1055,1112-1128`）。
   - 不建议在 v1 里调 `service.queue_sync()`：它会立即触发 WeRead，用户刚触发风控时应避免；让 Scheduler 按 `account_issue` 自然暂停。
6. 返回：

```json
{
  "ok": true,
  "status": "added",
  "account": {
    "source_id": 3,
    "book_id": "MP_WXS_3073501248",
    "name": "公众号名称",
    "enabled": true,
    "last_status": "never",
    "sync": "scheduled"
  },
  "account_issue": "",
  "wechrss_version": "4.2.0"
}
```

错误码：

| HTTP | code | 场景 |
|---|---|---|
| 400 | `bad_request` | JSON/参数缺失、body 过大 |
| 400 | `invalid_link` | 非 `mp.weixin.qq.com/s...` |
| 401 | `unauthorized` | token 缺失/错误 |
| 403 | `loopback_only` | 非 loopback 且未允许远程 |
| 502 | `link_resolution_blocked` | 公开页 429/验证/浏览器失败 |
| 503 | `wechrss_busy` | SQLite 锁；可重试 |
| 503 | `integration_disabled` | token 未配置 |
| 503 | `unsupported_wechrss_version` | 版本/schema 不符 |

### 3.2 `GET /api/integration/accounts`

返回：

```json
{
  "ok": true,
  "count": 1,
  "account_issue": "",
  "scheduler_enabled": true,
  "wechrss_version": "4.2.0",
  "items": [
    {
      "source_id": 2,
      "book_id": "MP_WXS_3073501248",
      "name": "公众号名称",
      "enabled": true,
      "article_count": 22,
      "last_status": "ok",
      "last_success_at": 1793953029,
      "last_new_at": 1793952938,
      "sync_interval_minutes": 360,
      "next_sync_at": 1793974629,
      "created_at": 1793952938,
      "updated_at": 1793953029
    }
  ]
}
```

实现：`db.list_sources()`，显式挑字段；**不要** `dict(source.__dict__)`，避免泄露 `feed_token`。`name` 为空时用 `book_id`。`account_issue` 来自 `service.account_issue()`（`service.py:698-699`）；`scheduler_enabled` 来自 `scheduler.enabled`（`service.py:1055`）。

### 3.3 `POST /api/integration/articles/meta`（已实现）

已从“建议推迟”改为实现：账号风控状态已清零，且共享限速器已经补上。

请求：

```json
{"review_ids": ["MP_WXS_..._...", "..."]}
```

限制：每次最多 5 个；body 上限 1 MB。

行为：

- `account_issue` 非空 → 409，不调用 WeRead；
- 未配置凭证 → 409；
- 复用 `SyncService.meta_client()`：共享 `RateLimiter`，不形成第二路并发；
- 不自动续期；`AuthExpiredError`/`RiskControlError` 写 `account_issue` 并返回 409；
- 单篇 `FetcherError` 放进 `errors`，继续下一篇；
- 不写 wechrss 数据库，只返回数据。

### 3.4 账号管理扩展（已实现）

在 Phase 1 的两个账号端点之外，增加了只读状态和本机运维端点：

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/api/integration/status` | health/登录/调度/DB 统计 |
| GET | `/api/integration/accounts/<book_id>` | 账号详情 + health + 最近同步记录 |
| POST | `/api/integration/accounts/<book_id>/sync` | 复用 `SyncService.queue_sync` 手动同步 |
| PATCH | `/api/integration/accounts/<book_id>` | 改 name/interval/enabled |
| DELETE | `/api/integration/accounts/<book_id>?confirm=<book_id>` | 删除订阅，可选 `delete_articles=1` |

约束：

- 全部仍受 `X-Integration-Token` + loopback 限制；
- `sync` 在 `account_issue` 为 `auth_expired`/`risk_control` 时返回 409，不触发微信请求；
- `PATCH` 的 `enabled` 变化用 `set_enabled`，会正确重置 `next_sync_at`；
- `DELETE` 必须 `confirm` 等于 `book_id`，默认不删文章；
- 管理动作只通过本机 `tools/wechrss_admin.py` 调用，不映射到 `/v1`，不经过 natapp。

## 4. 复用现有对象，避免第二个 Scheduler

- `IntegrationAPI` 只接收 `WebApp` 已有的 `db/credentials/service/scheduler`（`web_app.py:113-122`），**不**调用 `build_runtime()`（`web_app.py:729-747`），**不**调用 `scheduler.start()`（`web_app.py:756` 已调用一次）。
- 账号端点不调用 `service.queue_sync()`；Scheduler 自己在 `due_sources()` 里发现 `next_sync_at<=now` 并排队（`service.py:450-459,1112-1128`）。
- 如果未来确实需要“加完立即同步”，可以调 `service.queue_sync(source.id)`（`service.py:716-728`）。它使用现有 `SyncService` 的队列和 worker，不是第二个 Scheduler；但会立即产生 WeRead 请求，风控期间不要用。
- `review-meta` 的长期 client 属于 integration 模块，不启动任何线程；`requests.Session` 通过 `_meta_lock` 串行使用。
- 测试/运行期间只允许一个 `web_app.py` 进程；补丁不新增进程。

## 5. 鉴权

推荐**双保险**：

1. **Token（主门禁）**：请求头 `X-Integration-Token`（WSGI 里读 `environ["HTTP_X_INTEGRATION_TOKEN"]`），值来自环境变量 `WECHAT_MP_INTEGRATION_TOKEN`。用 `hmac.compare_digest` 比较，避免时序攻击。
2. **Loopback（纵深防御，默认开）**：`environ["REMOTE_ADDR"]` 仅允许 `127.0.0.1`、`::1`、`::ffff:127.0.0.1`；远程需显式 `WECHAT_MP_INTEGRATION_ALLOW_REMOTE=1`。
3. **Fail closed**：`WECHAT_MP_INTEGRATION_TOKEN` 为空时，integration 路径统一返回 503 `integration_disabled`；不会退化成“无鉴权”。
4. 不改 `ADMIN_PASSWORD`/Basic Auth 语义；integration token 与管理员密码相互独立。
5. **重要**：loopback 检查不能替代 token。如果 wechrss 被 natapp/反向代理暴露，代理来的请求 `REMOTE_ADDR` 也是 127.0.0.1；token 才是真正门禁。不要把 wechrss 放到公网隧道。

WSGI 细节：token 在请求头，不在 URL；现有 `QuietHandler` 只记录路径（`web_app.py:105-110`），不会把 token 写进日志。

## 6. 风控与 `account_issue`

`/api/health` 的 `account_issue` 足够作为状态源（`web_app.py:685-706`、`service.py:698-699`）。建议各端点行为：

| 端点 | `account_issue` 非空时 |
|---|---|
| `POST /api/integration/accounts` | **仍允许添加**；返回 201/200 + `sync="paused"` + `account_issue`。添加只用公开页解析，不消耗 WeRead 配额。 |
| `GET /api/integration/accounts` | 200，顶层带 `account_issue`；每个 item 带 `last_status`。 |
| `POST /api/integration/review-meta` | **409 `account_issue`**，带 `code/message`，不调用 WeRead。 |

补充：

- `account_issue` 可能是 `auth_expired`/`risk_control`。`POST /accounts` 仍可成功，但 Scheduler 会暂停（`service.py:1114`）。
- 公开页解析也可能命中 429/验证（`ArticleIdentityError`），这属于 `link_resolution_blocked`，与 `account_issue` 分开上报。
- 不要在 integration API 里自动重试风控错误；不要轮换代理。

## 7. 补丁管理 / 升级

交付物：

```text
wechrss-main/
├── web_app.py                 # 只加 main() 的 5~8 行 hook
├── integration_api.py         # 新模块（我们维护）
└── patches/
    └── wechrss-4.2.0-integration.patch   # 可选：只含 web_app.py 的 diff
```

建议：

- `integration_api.py` 作为独立新文件，上游不会改；`web_app.py` 的 diff 只锚定 `app, scheduler = build_runtime()`、`scheduler.start()`、`make_server(...)` 三处稳定行。
- 启动时做版本/schema 检查：
  - `VERSION == "4.2.0"`（`VERSION:1`）；
  - `PRAGMA table_info(sources)` 含 `book_id/name/enabled/sync_interval_minutes/...`；
  - `PRAGMA table_info(articles)` 含 `review_id/book_id/title/url/publish_at/content_html/...`；
  - 能 import `AppDB`/`SyncService`/`resolve_article_identity`/`WeReadMobileClient`。
  - 不符时 integration 路径返回 503 `unsupported_wechrss_version`；调试可设 `WECHAT_MP_INTEGRATION_ALLOW_UNSUPPORTED=1`。
- 上游升级流程：
  1. 对比 `web_app.main()` 是否仍存在三个锚点；
  2. `git apply --check` 或手工重放 5~8 行；
  3. 跑 `python -m py_compile web_app.py integration_api.py`；
  4. 启动副本，跑第 8 节测试；
  5. 若 `AppDB`/`SyncService`/`WeReadMobileClient` 签名变化，更新 `integration_api.py`。
- 冲突处理：hook 失败时**不影响** `web_app` 原功能（try/except ImportError）；我们的服务端自动回退到 bridge 模式。
- 我们的服务端保留 `WECHRSS_MODE=api|bridge`：
  - `api`：优先调 integration API；
  - `bridge`：现有 SQLite 只读 + 一次性 `AppDB.add_source`；
  - API 404/503/版本不符时回退 bridge，并记录原因。
- 不要把 `integration_api.py` 放进 `.venv` 或全局 site-packages；它属于 wechrss 部署目录。

## 8. 测试计划

**原则：不动用户当前实例；在副本/备用端口测试；不发真实 WeRead 请求。**

### 8.1 副本/备用端口

- 复制一份 wechrss 代码到 `E:\InfoHelper\wechrss-test`（不含 `.venv` 也可以，用原 venv 的 Python 跑副本脚本）。
- 使用独立数据目录/DB，绝不指向用户的 `data/`：
  ```powershell
  $env:WECHAT_MP_DATA = "E:\InfoHelper\wechrss-test\data"
  $env:WECHAT_MP_DB   = "E:\InfoHelper\wechrss-test\data\wechat_mp.db"
  $env:WECHAT_MP_CREDENTIALS = "E:\InfoHelper\wechrss-test\data\credentials.json"
  $env:WECHAT_MP_INTEGRATION_TOKEN = "<test-token>"
  $env:PORT = "18080"
  E:\InfoHelper\wechrss-main\.venv\Scripts\python.exe `
    E:\InfoHelper\wechrss-test\web_app.py --host 127.0.0.1 --port 18080
  ```
- 测试前在测试 DB 写入 `app_settings.scheduler_enabled='0'`，避免副本触发真实同步；使用空的/假的 `credentials.json`，确保不会发 WeRead 请求。
- 账号端点测试用**长链**（含 `__biz`）或 `book_id`，零网络；不要用 `/s/<token>` 短链，避免公开页请求和 Playwright。
- `review-meta` 用 mock/JSON fixture 做单元测试，**不要**打真实 `/review/single`；等风控恢复、用户同意后再做一次单篇 live 验证。

### 8.2 测试矩阵

| 用例 | 预期 |
|---|---|
| 无 token | 401 `unauthorized` |
| 错误 token | 401 `unauthorized` |
| token 未配置 | 503 `integration_disabled` |
| 非 loopback（若允许远程关闭） | 403 `loopback_only` |
| `GET /accounts` 空库 | 200, `count=0` |
| `GET /accounts` 一条 | 200, 字段完整，无 `feed_token` |
| `POST /accounts` 新长链 | 201, `status=added` |
| `POST /accounts` 同 book_id 再发 | 200, `status=exists`，不新增行 |
| `POST /accounts` 非法链接 | 400 `invalid_link` |
| `POST /accounts` 并发两次 | 只新增一行；另一个返回 `exists` |
| `account_issue=risk_control` | `POST` 成功但 `sync=paused`；`GET` 顶层带 issue；`review-meta` 409 |
| 版本/schema 不符 | 503 `unsupported_wechrss_version` |
| 补丁 import 失败 | 原 wechrss 功能正常；我们的服务端回退 bridge |
| 进程/线程 | 只有一个 Scheduler；无第二个 `web_app.py` |
| 同步不重复 | `sync_runs` 不因 API 调用额外插入重复同步 |

### 8.3 生产维护窗口

1. 通知用户，停止当前 wechrss（关闭启动窗口/Ctrl+C）。
2. 备份 `web_app.py` 和整个 `data/`（DB + credentials）。
3. 放入 `integration_api.py`，应用 `web_app.py` 的 hook。
4. 在 `.env` 设置 `WECHAT_MP_INTEGRATION_TOKEN=<强随机值>`（不要提交到公开位置）。
5. 启动，验证 `/api/health` 200、`GET /api/integration/accounts`（带 token）200、无 token 401。
6. 用现有公众号做一次 `POST /accounts` 幂等测试（返回 `exists`，不新增、不触发 WeRead）。
7. 观察 `sync_runs` 和 `account_issue`；如果异常，删除 hook/`integration_api.py`，重启回滚（数据不变）。
8. 预计停机 1~2 分钟；期间客户端会退避。

## 9. 风险、未知点、是否值得

### 风险

- `POST /accounts` 的短链解析依赖公开页 + Playwright，可能 429/验证；长链/`book_id` 更安全。
- 链接解析是同步阻塞的，短链最坏可达 20 秒+；`ThreadingWSGIServer` 不会阻塞其他请求，但调用方要设置 60~90 秒超时。
- `account_issue` 可能为空但 token 实际失效（我们实测直接调 `/review/single` 缺 profile headers 会 401）；integration API 对 WeRead 错误要单独处理，不能只看 `/api/health.ok`。
- `review-meta` 与 `SyncService` 并发会绕过 per-client limiter；Phase 2 必须加 `service._lock` 或共享限速器。
- 如果 wechrss 被绑定到 `0.0.0.0` 或经隧道暴露，loopback 检查无效；必须依赖 token，并明确不暴露。
- 上游升级可能改 `web_app.main()`、`AppDB`、`SyncService`、`WeReadMobileClient`；hook 需重放，新模块需回归。
- 新端点会扩大 wechrss 的攻击面；token 必须强随机，fail closed，日志不记录 token。

### 未知点

- 用户是否需要 `review-meta` 的“摘要/公众号名”落库，还是只让终端按需查？如果只是展示，Phase 2 可做成只读返回，不写 DB。
- “作者”指公众号名（`mpInfo.mp_name`）还是文章署名作者？后者 `/review/single` 不可靠，需公开页 `#js_author_name`/meta。
- 新公众号默认 `interval_minutes` 取 60 还是 360？建议 360（与当前实例一致），调用方可传。
- 是否需要在 `POST /accounts` 里保留 `article_url`（原始链接）；不保留不影响同步，只影响页面展示。
- 是否允许 integration API 触发 `queue_sync`（立即同步）；风控期间建议不允许。
- 是否要做共享 WeRead 限速器（第二个小 hook）；这决定 `review-meta` 是否真正安全。

### 是否值得做

- **值得做 Phase 1（两个账号端点）**：补丁极小、无核心逻辑改动、JSON 接口比 bridge/直写 DB 自然，且账号端点不碰 WeRead，风险最低。
- **`review-meta` 建议推迟**：用户刚触发风控；它需要长期 client + 共享限速，且会新增 WeRead 请求。先把账号端点跑稳，等 `account_issue` 清零后再做。
- **只做 accounts 端点是否够自然？** 对我们当前需求（终端给链接 → 加监测；未注册返回错误）已经足够自然：加/查公众号走 JSON API，文章/游标仍由我们的服务端从 SQLite 镜像。URL 补全/摘要可继续走 bridge，或等 Phase 2。