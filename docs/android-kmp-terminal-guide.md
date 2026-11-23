# 安卓 KMP 终端：技术方案、接口契约与实现建议

> 读者：实现 InfoHelper 安卓终端的开发者（当前项目作者）。
> 日期：2026-11-06
> 配套文档：[android-kmp-notes.md](android-kmp-notes.md)（零散坑位）、[architecture.md](architecture.md)（服务端全貌）。
>
> 本文只描述终端怎么接服务端，不包含安卓代码实现。服务端当前版本 `0.2.0`。

## 1. 目标与边界

终端要做的事：

1. 找到当前服务端地址：读 Gitee 公告栏 → 解密 → 校验 `/healthz`；
2. 按公众号增量拉取文章元数据和完整 URL；
3. 在本地保存文章、游标和账号；
4. 把文章列表展示给用户，点击后用浏览器/Custom Tabs 打开原文；
5. 在后台按合适频率同步，失败时退避而不是疯狂重试。

终端**不做**的事：

- 不向服务端上传正文、阅读记录、点赞等数据；
- 不在服务端抓正文；正文由终端按需打开链接；
- 不实现服务端的多租户、权限、运营后台；
- 不需要理解 wechrss，只认 `/v1` 契约。

## 2. 总体架构

```text
┌──────────────────────── Android / KMP ────────────────────────┐
│                                                               │
│  发现层 EndpointResolver                                       │
│    Gitee raw (HTTPS) → AES-GCM 解密 → /healthz 校验 service_id │
│         │                                                     │
│         ▼                                                     │
│  API 层 InfoHelperApi (Ktor)                                   │
│    X-API-Key + JSON                                           │
│         │                                                     │
│         ▼                                                     │
│  同步引擎 SyncEngine                                           │
│    首次 latest → 之后 incremental → 按 article_key 去重      │
│         │                                                     │
│         ▼                                                     │
│  本地库 Room：account / article / cursor / sync_log            │
│         │                                                     │
│         ▼                                                     │
│  UI：文章列表、账号设置、同步状态、错误提示                     │
│                                                               │
│  后台：WorkManager（或前台服务）→ 调 SyncEngine                │
└───────────────────────────────────────────────────────────────┘
                          │
                          ▼
              natapp 公网地址（HTTP）
                          │
                          ▼
              服务端 FastAPI /v1（本地 SQLite）
```

关键原则：

- **发现层只在启动/失败时用**，不是每次同步都读 Gitee；
- **游标是 `feed.seq` 数字**，不是时间；每（渠道，公众号）一个；
- **`latest` 建游标，`incremental` 走增量**；
- **本地 upsert 用 `article_key`（API 里的 `id`）**，不再有自增 `article_id`；
  `review_id` 只是兼容字段；
- **先提交本地事务，再推进游标**，避免崩溃后丢数据。

## 3. 发现层：Gitee + 解密 + 校验

### 3.1 公告栏

Gitee 公开仓库里的 `endpoint.json` 是加密信封：

```json
{
  "v": 1,
  "kdf": "pbkdf2-sha256",
  "iter": 300000,
  "salt": "base64...",
  "nonce": "base64...",
  "ct": "base64..."
}
```

解密后只有：

```json
{ "api_base": "http://be3cbad8.natappfree.cc" }
```

`service_id` **不在公告栏里**，必须硬编码在客户端（或构建配置），用于校验地址后面是不是我们的服务。

### 3.2 读取细节

- raw URL 形如：
  `https://gitee.com/<owner>/<repo>/raw/<branch>/endpoint.json`
- **必须加 `?t=<毫秒时间戳>`**：Gitee raw 有 CDN 缓存，不带参数可能拿到旧地址；
- 必须跟随 3xx 重定向；
- 返回 HTML 错误页时按“解析失败”处理，不要当 JSON；
- Gitee 查询要有最小间隔（建议 30 秒），失败时指数退避，不要每次请求都读。

### 3.3 解密

Android JCE 实现：

```kotlin
// 伪代码
val key = PBKDF2WithHmacSHA256(passphrase, salt, iter, 256)
val cipher = Cipher.getInstance("AES/GCM/NoPadding")
cipher.init(DECRYPT_MODE, SecretKeySpec(key, "AES"), GCMParameterSpec(128, nonce))
val plaintext = cipher.doFinal(ciphertext) // ct 里通常已包含 GCM tag
```

KMP 结构：

- `commonMain`：信封数据模型、校验逻辑、错误类型；
- `androidMain`：`expect/actual` 实现 PBKDF2、AES-GCM、Base64；
- 以后 iOS 再补 Darwin actual。

### 3.4 地址校验与缓存

拿到 `api_base` 后先请求：

```http
GET {api_base}/healthz
```

```json
{
  "ok": true,
  "service_id": "REPLACE_ME",
  "version": "0.2.0",
  "time": "2026-11-06T23:32:46+08:00"
}
```

只有 `service_id` 与客户端硬编码值一致才使用该地址。缓存建议：

```json
{
  "api_base": "http://be3cbad8.natappfree.cc",
  "service_id": "REPLACE_ME",
  "resolved_at": "2026-11-06T23:32:46+08:00"
}
```

失败回退顺序：

```text
有缓存地址 → 直接用
  → 业务请求失败（网络/5xx）
    → 同地址重试 2~3 次（0.5s、1s、2s）
    → /healthz 还失败
      → 读 Gitee 重新解析
        → 地址没变：判定服务离线/网络问题，指数退避
        → 地址变了：校验新地址后切换
```

401 不要重试，提示 API key 配置错误；403 `banned` 按 `Retry-After` 等待。

## 4. 接口契约

### 4.1 通用约定

- Base URL：`api_base`（无尾斜杠）；
- 所有 `/v1/*` 请求带：

```http
X-API-Key: <客户端硬编码的 key>
Accept: application/json
User-Agent: InfoHelper-Android/0.1
```

- 请求/响应都是 UTF-8 JSON；
- 时间字段是 ISO 8601，带 `+08:00`，例如 `2026-11-06T23:32:46+08:00`；
- 游标是整数 `seq`，不要用时间；
- `limit` 默认 10，服务端硬上限 200。

### 4.2 健康检查

```http
GET /healthz
```

不需要 API key。响应见 3.4。用途：校验地址、判断服务是否在线；不返回数据库或内部路径。

### 4.2.1 账号清单（2026-11-23 新增）

客户端用来渲染“一共有哪些账号、名字、图标、同步周期”。

```http
GET /v1/accounts?channel=wechat
X-API-Key: ...
```

```json
{
  "ok": true,
  "channel": null,
  "count": 11,
  "items": [
    {
      "key": "MP_WXS_3073501248",
      "channel": "wechat",
      "kind": "公众号",
      "name": "杭电学生",
      "avatar_url": "/avatars/wechat_MP_WXS_3073501248.png",
      "active": true,
      "enabled": true,
      "articles": 26,
      "sync_interval_minutes": 360,
      "last_synced_at": "2026-11-23T19:10:00+08:00",
      "next_sync_at": "2026-11-24T01:10:00+08:00"
    }
  ]
}
```

- `avatar_url` 是相对路径，客户端拼 `api_base` 即可；可能为 `null`
  （客户端用名称首字做占位）。
- `channel` 可选 `wechat` / `site`，不传返回全部。
- `kind`：`公众号` / `部门` / `学院`，用于分组展示。
- `/v1/sources` 仍保留，用于“官网学院选择”（含 19 个学院和默认部门）；
  普通“我有哪些来源”列表用 `/v1/accounts`。

### 4.3 注册公众号（可选）

```http
POST /v1/accounts
X-API-Key: ...
Content-Type: application/json

{
  "channel": "wechat",
  "link": "https://mp.weixin.qq.com/s/...",
  "name": "可选"
}
```

`link` 和 `book_id` 至少给一个；`book_id` 是 wechrss 的 `MP_WXS_...`，比展示名稳定。
已注册的号重复调用是幂等的。

成功响应：

```json
{
  "ok": true,
  "status": "added",
  "account": { "channel": "wechat", "key": "MP_WXS_123", "name": "公众号名" },
  "created_locally": true
}
```

`status` 为 `added` 或 `exists`。注册在服务端本地完成（链接解析 / book_id 规范化），
不再转发给外部进程；链接解析可能抓一次微信页面，遇到风控会返回 400/502 提示稍后再试。

主要错误：

| HTTP | code | 终端处理 |
|---|---|---|
| 400 | `bad_request` / `invalid_link` / `invalid_book_id` / `unsupported_channel` | 提示用户检查输入 |
| 502 | `link_resolution_blocked` | 提示“微信侧风控，稍后再试” |
| 502 | `wechrss_auth_error` / `wechrss_error` | 服务端内部问题，提示稍后重试 |
| 503 | `wechrss_unavailable` / `integration_disabled` | 服务端 wechrss 未就绪，退避 |

### 4.4 首次订阅：最新 N 篇

```http
GET /v1/articles/latest?channel=wechat&account=MP_WXS_123&limit=10
X-API-Key: ...
```

`account` 可以是 `account_key`（推荐）或公众号展示名。展示名重名时返回 409，
终端应保存并使用 `account_key`。

响应：

```json
{
  "ok": true,
  "account": { "channel": "wechat", "key": "MP_WXS_123", "name": "公众号名" },
  "count": 2,
  "items": [
    {
      "seq": 1231,
      "kind": "new",
      "article_key": "wechat:MP_WXS_123:MP_WXS_123_xxx",
      "review_id": "MP_WXS_123_xxx",
      "url": "https://mp.weixin.qq.com/s/...",
      "url_status": "ready",
      "title": "文章标题",
      "summary": "摘要",
      "summary_status": "ready",
      "cover_url": "https://...",
      "published_at": "2026-11-06T08:00:00+08:00",
      "first_seen_at": "2026-11-06T11:00:00+08:00",
      "ingested_at": "2026-11-06T11:00:00+08:00"
    }
  ],
  "cursor": 1234,
  "has_older": true,
  "latest_ingested_at": "2026-11-06T12:00:00+08:00"
}
```

语义：

- 每篇文章只出现一次，取它**最后一次事件**；`kind` 可能是 `new` 或 `updated`；
- `items` 按 `seq` 升序；UI 展示时自行倒序；
- `cursor` 是该公众号当前最大 `feed.seq`，首次拿到后保存；
- `has_older=true` 表示还有更早文章；`latest` 不会返回它们；
- **`latest` 会跳过更早文章**：如果用户离线期间新增 100 条，latest 只给最新 N 条，
  游标直接推到最大。需要历史必须走 4.6 的补拉。

### 4.5 增量拉取

```http
GET /v1/articles?channel=wechat&account=MP_WXS_123&cursor=1234&limit=10
X-API-Key: ...
```

响应：

```json
{
  "ok": true,
  "account": { "channel": "wechat", "key": "MP_WXS_123", "name": "公众号名" },
  "count": 2,
  "items": [ ... ],
  "next_cursor": 1240,
  "has_more": false,
  "latest_ingested_at": "2026-11-06T12:00:00+08:00"
}
```

语义：

- 返回 `feed.seq > cursor` 的事件，按 `seq` 升序；
- 同一篇文章可能先后出现 `new` 和 `updated` 多条事件，终端按文章主键 upsert；
- `next_cursor` 是本次最后一条的 `seq`；没有新事件时保持传入值；
- `has_more=true` 表示还有下一页，继续请求直到 false；
- `cursor=0` 表示从最老的开始补拉。

### 4.6 历史补拉

补拉不是单独接口，而是**另开一条游标流**：

```text
主增量游标：从 latest 的 cursor 开始，只往前走
补拉游标：从 0 开始，调用 /v1/articles，直到追上主游标
```

两条流可能返回同一篇文章，终端按 `article_key`（API 的 `id`）去重。
补拉不要覆盖主游标；建议本地单独存 `backfill_cursor`。

### 4.7 错误约定

```json
{ "ok": false, "error": { "code": "unauthorized", "message": "invalid api key" } }
```

| HTTP | code | 终端处理 |
|---|---|---|
| 400 | `bad_request` / `unsupported_channel` | 修参数，不重试 |
| 401 | `unauthorized` | 不重试，提示 API key 配置错误 |
| 403 | `banned` | IP 被临时封禁，按 `Retry-After` 等待，不要换 IP 重试 |
| 404 | `account_not_registered` | 提示先注册公众号 |
| 409 | `account_ambiguous` | 改用 `account_key` 查询 |
| 410 | `cursor_gone` | 丢弃本地游标，重新 `/latest` |
| 429 | `rate_limited` | 按 `Retry-After` 等待 |
| 502 | `link_resolution_blocked` / `wechrss_*` | 网络类退避，提示稍后重试 |
| 503 | `wechrss_unavailable` / `not_ready` | 退避，服务端可能重启中 |

### 4.8 字段说明

| 字段 | 类型 | 说明 |
|---|---|---|
| `seq` | int | 事件游标，全局自增；同一账号内单调 |
| `kind` | string | `new` / `updated`；`removed` 预留但当前不会出现 |
| `article_key` | string | **稳定主键**（`channel:account_key:dedupe_key`），建议本地主键 |
| `review_id` | string | 兼容字段，值等于 `dedupe_key`；官网是 `a<id>` |
| `url` | string? | 原文链接；可能为 null，见 `url_status` |
| `url_status` | string | `ready` / `pending`；pending 时不要打开 |
| `title` | string? | 标题 |
| `summary` | string? | 摘要，可能为空 |
| `summary_status` | string | `pending` / `ready` / `empty` / `failed` |
| `cover_url` | string? | 封面图 |
| `published_at` | string? | 文章发布时间，可能为空 |
| `first_seen_at` | string | 服务端首次入库时间 |
| `ingested_at` | string | 本条事件的入库时间 |
| `latest_ingested_at` | string? | 本次返回中最新的入库时间，仅展示用 |

注意：

- `summary` 为空是正常现象（公众号文章不一定有摘要），不要因此认为同步失败；
- `url_status=pending` 时文章可能稍后通过 `updated` 事件补上 URL；
- `kind=removed` 当前不会出现；遇到未知 kind 时只更新元数据，不删除本地文章。

## 5. 同步状态机

### 5.1 首次运行

```text
读取本地 cursor
  ├─ 不存在 → GET /v1/articles/latest?limit=N
  │            → 事务写入文章
  │            → 保存 cursor
  └─ 存在   → GET /v1/articles?cursor=...&limit=N
               → 事务写入文章
               → 保存 next_cursor
               → has_more 则继续
```

### 5.2 伪代码

```kotlin
suspend fun syncAccount(account: AccountRef) {
    var cursor = dao.getCursor(account.channel, account.key)

    if (cursor == null) {
        val page = api.latest(account.key, limit = 10)
        db.withTransaction {
            page.items.forEach { upsert(it, account.key) }
            dao.setCursor(account.channel, account.key, page.cursor)
        }
        return
    }

    while (true) {
        val page = try {
            api.incremental(account.key, cursor, limit = 10)
        } catch (e: ApiException) {
            when (e.code) {
                "cursor_gone" -> {
                    dao.clearCursor(account.channel, account.key)
                    return syncAccount(account) // 重新 latest
                }
                "account_not_registered" -> throw NeedsRegistration(account)
                "unauthorized" -> throw FatalConfigError(e)
                else -> throw e // 交给退避策略
            }
        }

        db.withTransaction {
            page.items.forEach { upsert(it, account.key) }
            // 关键：先写文章，再推进游标
            dao.setCursor(account.channel, account.key, page.nextCursor)
        }

        if (!page.hasMore) break
        cursor = page.nextCursor
    }
}
```

### 5.3 本地 upsert

- 推荐主键：`article_key`（API 的 `id`），单键即可；
- `review_id` 只作兼容字段，不单独作为跨重建的主键；
- 同一篇文章收到 `updated` 时覆盖标题、摘要、URL、封面、发布时间；
- 如果本地已有 `last_seq`，只接受 `seq >= last_seq` 的事件，避免并发/补拉把旧数据写回去；
- `url_status=pending` 时保留旧 URL（如果有），不要用空值覆盖。

### 5.4 并发与重复

- 同一账号同时只跑一个同步任务（WorkManager `uniqueWork` 或 Mutex）；
- 多个账号可以并行，但共用 API key，注意总请求量；
- `latest` 与补拉会重叠，按 `article_key` 幂等；
- 收到重复事件不报错，直接 upsert。

## 6. 本地数据模型（Room 建议）

```kotlin
@Entity(tableName = "accounts", primaryKeys = ["channel", "accountKey"])
data class AccountEntity(
    val channel: String,
    val accountKey: String,
    val displayName: String,
    val enabled: Boolean = true,
    val addedAt: Long,
)

@Entity(
    tableName = "articles",
    primaryKeys = ["accountKey", "reviewId"],
    indices = [Index("accountKey", "seq")]
)
data class ArticleEntity(
    val accountKey: String,
    val reviewId: String,
    val articleId: Long,
    val seq: Long,          // 本文章最后一次应用的事件 seq
    val kind: String,
    val url: String?,
    val urlStatus: String,
    val title: String?,
    val summary: String?,
    val summaryStatus: String,
    val coverUrl: String?,
    val publishedAt: String?,
    val firstSeenAt: String?,
    val updatedAt: String?,
    val ingestedAt: String?,
)

@Entity(tableName = "cursors", primaryKeys = ["channel", "accountKey"])
data class CursorEntity(
    val channel: String,
    val accountKey: String,
    val cursor: Long,
    val updatedAt: Long,
)

@Entity(tableName = "sync_log")
data class SyncLogEntity(
    @PrimaryKey(autoGenerate = true) val id: Long = 0,
    val accountKey: String,
    val startedAt: Long,
    val finishedAt: Long,
    val received: Int,
    val result: String,      // ok / error / unauthorized ...
    val message: String,
)
```

建议：

- 文章列表按 `publishedAt` 倒序，缺失时用 `firstSeenAt`；
- 不要删除 cursor，即使清理旧文章；
- 数据库迁移要写 `Migration`，不要 `fallbackToDestructiveMigration`；
- 如果以后需要正文缓存，单独建表，不要污染文章元数据表。

## 7. KMP 工程结构建议

```text
shared/
  src/commonMain/kotlin/.../
    discovery/EndpointResolver.kt   # Gitee 读取、信封模型、校验
    api/InfoHelperApi.kt            # Ktor 接口
    api/Models.kt                   # @Serializable 数据类
    api/ApiError.kt                 # 错误类型
    sync/SyncEngine.kt              # 游标状态机
    sync/SyncResult.kt
    db/ArticleDao.kt                # expect 或接口
    platform/Crypto.kt              # expect
    platform/Clock.kt               # expect
  src/androidMain/kotlin/.../
    discovery/AndroidCrypto.kt      # JCE
    api/HttpClientFactory.kt        # OkHttp + ContentNegotiation
    db/AppDatabase.kt               # Room
    db/RoomDao.kt
    work/SyncWorker.kt              # WorkManager
    work/SyncScheduler.kt
  src/commonTest/kotlin/.../
    SyncEngineTest.kt
    ModelsTest.kt
```

注意：

- `commonMain` 不要依赖 Android API；
- 网络、数据库、加密都用 `expect/actual` 或接口注入，方便测试；
- JSON 模型用 `@SerialName` 显式写死字段名；
- `Json { ignoreUnknownKeys = true; explicitNulls = false }`，服务端加字段不崩旧客户端。

## 8. 网络层建议

```kotlin
val client = HttpClient(OkHttp) {
    install(ContentNegotiation) {
        json(Json {
            ignoreUnknownKeys = true
            explicitNulls = false
        })
    }
    install(HttpTimeout) {
        connectTimeoutMillis = 5_000
        requestTimeoutMillis = 20_000
        socketTimeoutMillis = 20_000
    }
    defaultRequest {
        header("X-API-Key", BuildConfig.API_KEY)
        header("User-Agent", "InfoHelper-Android/0.1")
        header("Accept", "application/json")
    }
}
```

- 不要开启 `HttpCache`（Gitee 地址和文章都要新鲜）；
- Gitee 请求单独处理：`?t=System.currentTimeMillis()`、`followRedirects=true`；
- 对网络错误/5xx 重试 2 次；401/404/409/410 不重试；
- 解析错误（HTML 错误页）按网络错误处理，不要崩溃；
- 日志里不要打印完整 API key。

## 9. 后台同步建议

Android 后台限制：

- **WorkManager** 周期任务最小 15 分钟，适合演示和普通更新；
- 需要更实时：前台服务 + 常驻通知（Android 13+ 需要 `POST_NOTIFICATIONS`，
  Android 14+ 要声明前台服务类型）；
- Doze 和厂商省电会延迟任务，不要承诺“秒级到达”；
- 用户下拉刷新时手动跑一次，作为补充。

推荐策略：

```text
WorkManager PeriodicWorkRequest(15 分钟)
  constraints: NetworkType.CONNECTED
  backoff: EXPONENTIAL, 30 秒起
  uniqueWork: "infohelper-sync"
  ExistingPeriodicWorkPolicy.KEEP
```

每次 worker：

1. 读取所有启用账号；
2. 逐个 `SyncEngine.syncAccount`；
3. 单个账号失败不影响其他账号；
4. 全部完成返回 `Result.success()`；网络类失败返回 `Result.retry()`；
5. 401/404 这类配置错误写入 `sync_log` 并在 UI 提示，不要无限重试。

## 10. 安全边界

这是演示项目，安全目标是“防扫 + 出问题能整体作废”：

- Gitee 地址加密是**混淆**，不是真正秘密；拿到 APK 的人可以解出口令；
- API key 硬编码在客户端，APK 可被反编译；泄露就整体换 key、换口令、重新发包；
- natapp 是 HTTP 明文，地址和 key 在链路上可见；当前接受；
- 终端只保存元数据和 URL，不保存正文；
- 打开原文建议用 Custom Tabs/系统浏览器，不要在内置 WebView 里执行不可信 JS；
- 服务端不会通过隧道暴露 wechrss；终端也不需要知道 wechrss 的存在；
- 服务端已实现按 IP 限流（默认 120 次/分钟；加号 10 次/分钟）和临时封禁；
  终端 15 分钟轮询远低于上限，遇到 403/429 按 `Retry-After` 等待即可。

## 11. 测试建议

### 11.1 契约测试（MockEngine）

覆盖：

- `/healthz` 正常 / service_id 不匹配；
- `/v1/articles/latest` 正常、空账号、`has_older`；
- `/v1/articles` 第一页、`has_more`、空结果、`cursor_gone`；
- 401、404 `account_not_registered`、409、410、503；
- 未知字段（服务端加字段）；
- HTML 错误页 / 非 JSON 响应。

### 11.2 状态机测试

- 首次 latest 后 cursor 正确；
- 增量多页推进；
- 重复事件幂等；
- 旧事件不覆盖新数据；
- 事务失败时 cursor 不前进；
- 补拉流不覆盖主游标。

### 11.3 解密测试

- 用固定密文 + 口令做测试向量，确保 Android JCE 与服务端 Python 的
  PBKDF2/AES-GCM 参数一致（salt/nonce 长度、GCM tag 位置、Base64 标准）。

### 11.4 迁移测试

- Room schema 版本升级；
- 旧版本数据库保留 cursor 和文章；
- 不要 destructive migration。

## 12. 实施顺序

| 里程碑 | 内容 | 验收 |
|---|---|---|
| M1 | 发现层 + `/healthz` + 设置页显示当前地址 | 能解密 Gitee 并校验 service_id |
| M2 | `/v1/articles/latest` + Room 文章表 + 列表 UI | 首次打开能看到最新 N 篇 |
| M3 | 增量同步 + 游标 + 去重 | 第二次打开只拉新事件，不重复 |
| M4 | WorkManager 后台同步 + 错误提示 | 15 分钟自动更新，失败退避 |
| M5 | 添加公众号（可选）+ 历史补拉 | 能加号、能补旧文章 |
| M6 | 加固：日志脱敏、迁移测试、限流处理 | 异常场景不崩、不丢游标 |

建议先做 M1–M3，端到端跑通后再做后台和补拉。

## 13. 已知限制与待定

- 服务端已按 IP 做限流和临时封禁；运营商 NAT 可能让多个设备共享 IP，终端要按
  `Retry-After` 退避，不要通过换 IP/代理绕过。
- 服务端只有**一个共享 API key**，无法区分设备；泄露只能整体作废。
- `latest` 会跳过更早文章；完整历史必须用 `cursor=0` 补拉。
- `removed` 事件预留但未实现；文章被删/下架目前不会通知。
- `url_status=pending` 的文章暂时没有链接，等后续 `updated` 事件。
- 摘要可能永远为空（`summary_status=empty`），这是正常情况。
- natapp 免费地址会变；发现层必须工作，不能把地址写死在代码里。
- `POST /v1/accounts` 的链接解析可能触发微信侧风控；添加失败要让用户稍后再试。
- 服务端数据库重建后 `article_key` 不变（业务键），本地主键直接用它。
- 如果以后服务端加 `/v2`，终端按 `healthz.version` / 响应字段做兼容判断，
  不要静默猜测语义。

## 14. 与服务端文档的对应关系

- 服务端链路、数据模型、决策：`docs/architecture.md`
- 项目当前状态与交接：`docs/PROJECT-STATE.md`
- 零散安卓坑位：`docs/android-kmp-notes.md`
- 服务端接口实现：`app/api.py`
- 示例终端（Python，仅演示状态机）：`client/terminal.py`
