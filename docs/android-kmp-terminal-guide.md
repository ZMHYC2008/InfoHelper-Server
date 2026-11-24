# 安卓 KMP 终端：技术方案、接口契约与实现建议

> 读者：实现 InfoHelper 安卓终端的开发者（当前项目作者）。
> 初版：2026-11-06；**接口契约已于 2026-11-24 按服务端实际返回逐字段校对**。
> 配套文档：[android-kmp-notes.md](android-kmp-notes.md)（零散坑位）、[architecture.md](architecture.md)（服务端全貌）。
>
> 本文只描述终端怎么接服务端，不包含安卓代码实现。服务端当前版本 `0.2.0`。
>
> **v3 变更提醒（2026-11-23）**：自增 `article_id` 已废弃，身份改成
> `account_key` + `article_key`；`/v1/posts` 用 `id` + `source_key`；
> 只有 `new` 事件；正文不落库；wechrss 相关错误码全部消失。
> 本文旧版本里出现的 `review_id`、`sender`、`account` 对象、wechrss 错误码**都不存在**，
> 已在下面逐处改掉。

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
- **单来源游标是 `feed.seq` 数字**，跨来源（`/v1/feed`、`/v1/posts`）是字符串游标；
  每（渠道，账号）各存一个；
- **`latest` 建游标，`incremental` 走增量**；
- **本地 upsert 用 `article_key`（`/v1/posts` 里叫 `id`）**，不再有自增 `article_id`；
  **没有 `review_id` 这个字段**；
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
- **游标有两种，别混用**：

| 场景 | 接口 | 游标类型 |
|---|---|---|
| 单来源增量 | `/v1/articles`、`/v1/articles/latest` | **整数** `feed.seq` |
| 跨来源聚合 | `/v1/feed`、`/v1/posts` | **字符串** `"<sort_key>\|<article_key>"` |

- `limit`：`/v1/articles*` 默认 10，`/v1/feed`、`/v1/posts` 默认 20；服务端硬上限都是 **200**。

### 4.2 健康检查

```http
GET /healthz
```

不需要 API key。响应见 3.4。用途：校验地址、判断服务是否在线；不返回数据库或内部路径。

### 4.2.1 账号清单

客户端用来渲染"一共有哪些账号、名字、图标、同步周期"。

```http
GET /v1/accounts?channel=wechat
X-API-Key: ...
```

```json
{
  "ok": true,
  "channel": "wechat",
  "count": 8,
  "items": [
    {
      "account_key": "MP_WXS_3073501248",
      "channel": "wechat",
      "kind": "公众号",
      "name": "杭电学生",
      "avatar_url": "/avatars/wechat_MP_WXS_3073501248.png",
      "articles": 26,
      "sync_interval_minutes": 360,
      "next_sync_at": "2026-11-24T01:10:00+08:00",
      "last_synced_at": "2026-11-23T19:10:00+08:00",
      "last_status": "ok"
    }
  ]
}
```

- **主键字段叫 `account_key`**（不是 `key`）；
- **没有 `active` / `enabled`**：暂停由 `next_sync_at` 为 `null` 表达；
- `avatar_url` 是相对路径，客户端拼 `api_base` 即可；可能为 `null`
  （客户端用名称首字做占位）；
- `channel` 可选 `wechat` / `site`，不传返回全部；
- `kind` 为空时服务端按渠道兜底成 `公众号` / `部门`；
- `last_status` 取值：`ok` / `auth_expired` / `risk_control` / `error` / `paused`；
- `/v1/sources` 仍保留，用于"官网学院选择"（见 4.2.2）；
  普通"我有哪些来源"列表用 `/v1/accounts`。

### 4.2.2 来源清单（官网学院选择用）

```http
GET /v1/sources?channel=site
X-API-Key: ...
```

```json
{
  "ok": true,
  "channel": "site",
  "colleges": ["会计学院", "计算机学院", "..."],
  "defaults": ["jwc", "hdu-news", "hq"],
  "items": [
    {
      "account_key": "jwc",
      "name": "教务处",
      "college": null,
      "is_college": false,
      "active": true,
      "articles": 104
    }
  ]
}
```

- `items` 是**全部 19 个部门**（3 个校级 + 16 个学院），不是只返回选中的；
- `defaults` 是 3 个校级部门的 `account_key`（永远订阅）；
- `colleges` 是 16 个学院名，给"选学院"下拉用；
- **没有 `college` 查询参数**：学院名的合法性只在服务端**配置加载阶段**校验，
  写错会在服务端启动时报错，不会走 API 的 `unknown_college`。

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

`link` 和 `book_id` 至少给一个；`book_id` 形如 `MP_WXS_...`，比展示名稳定。

> **注意**：注册成功后新号**不会自动开始抓取**（它的 `next_sync_at` 是
> `null`，而调度只捞到期且非空的号）。要它开始跑，必须在控制台手动同步一次，
> 或给它填一个「下次抓取」时间。终端侧目前没有这个能力，需要提示用户去控制台。

已注册的号重复调用是幂等的。

成功响应（字段是扁平的，**没有 `account` 对象**）：

```json
{
  "ok": true,
  "status": "added",
  "account_key": "MP_WXS_123",
  "name": "公众号名",
  "created_locally": true
}
```

`status` 为 `added` 或 `exists`。注册在服务端本地完成（链接解析 / book_id 规范化），
不转发给任何外部进程；短链解析可能抓一次微信页面，遇到风控返回 400。

主要错误：

| HTTP | code | 终端处理 |
|---|---|---|
| 400 | `bad_request` / `invalid_link` / `invalid_book_id` / `unsupported_channel` | 提示用户检查输入 |
| 401 | `unauthorized` | 提示 API key 配置错误，不重试 |
| 429 | `rate_limited` | 按 `Retry-After` 等待（加号接口单独限 10 次/分钟） |

### 4.4 首次订阅：最后入库的 N 篇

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
  "account_key": "MP_WXS_123",
  "count": 2,
  "items": [
    {
      "seq": 1231,
      "kind": "new",
      "article_key": "MP_WXS_123:MP_WXS_123_xxx",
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

- 外层是**扁平的 `account_key` 字符串**，没有 `account` 对象；
- `article_key` 是两段式 `"<account_key>:<dedupe_key>"`，**没有 `wechat:` 前缀**，
  也**不返回 `review_id`**；
- 每篇文章只出现一次，取它最后一次事件；**新代码只会是 `kind="new"`**
  （库里还留有 251 条历史 `updated`，客户端按 `article_key` upsert 即可兼容）；
- **"最新"指的是「最后入库」，不是发布时间最新**：历史补抓进来的老文章 `seq` 更大，
  会排在前面。要按发布时间排序用 `/v1/feed` 或 `/v1/posts`；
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
  "account_key": "MP_WXS_123",
  "count": 2,
  "items": [ ... ],
  "next_cursor": 1240,
  "has_more": false,
  "latest_ingested_at": "2026-11-06T12:00:00+08:00"
}
```

语义：

- 返回 `feed.seq > cursor` 的事件，按 `seq` 升序；
- **只有 `new`**（补全摘要/封面不产生事件）；历史 251 条 `updated` 按 `article_key` 幂等处理；
- `next_cursor` 是本次最后一条的 `seq`；没有新事件时保持传入值；
- `has_more=true` 表示还有下一页，继续请求直到 false；
- `cursor=0` 表示从最老的开始补拉；
- `cursor` 超过当前最大 `seq` 时返回 **410 `cursor_gone`**，终端应丢弃本地游标重走 `latest`。

### 4.6 历史补拉

补拉不是单独接口，而是**另开一条游标流**：

```text
主增量游标：从 latest 的 cursor 开始，只往前走
补拉游标：从 0 开始，调用 /v1/articles，直到追上主游标
```

两条流可能返回同一篇文章，终端按 `article_key`（API 的 `id`）去重。
补拉不要覆盖主游标；建议本地单独存 `backfill_cursor`。

### 4.7 跨来源聚合：`/v1/feed`

微信和官网混在一条流里，按发布时间倒序。**游标在这里变成字符串**。

```http
GET /v1/feed?channel=site&limit=20
GET /v1/feed?account=jwc,hq&cursor=<上一页的 next_cursor>
X-API-Key: ...
```

```json
{
  "ok": true,
  "count": 20,
  "items": [
    {
      "article_key": "jwc:a302913",
      "source_key": "jwc",
      "url": "https://jwc.hdu.edu.cn/2026/1116/c13022a302913/page.htm",
      "url_status": "ready",
      "title": "...",
      "summary": "...",
      "cover_url": null,
      "published_at": "2026-11-19T00:00:00+08:00",
      "first_seen_at": "2026-11-19T08:12:03+08:00",
      "cursor": "2026-11-19T00:00:00+08:00|jwc:a302913"
    }
  ],
  "next_cursor": "2026-11-19T00:00:00+08:00|jwc:a302913",
  "has_more": true,
  "total": 877
}
```

- 游标 = `"<sort_key>|<article_key>"`，`sort_key = COALESCE(published_at, first_seen_at)`；
  `article_key` 里**含冒号**，所以解析必须用「最后一个 `|` 切开」（`rpartition`），
  不能按固定段数 split；
- 非法游标**不报错**，当从头开始；
- 按博达文章 id（URL 里的 `a<数字>`）跨栏目/跨来源去重，保留最新那条；
- **去重只在「不传 account」或「传多个 account」时开启**；只传一个账号时不去重；
- 外层没有 `account` 对象，来源只有 `source_key`，名称/头像去 `/v1/accounts` 查。

### 4.8 动态流：`/v1/posts`（主界面）

```http
GET /v1/posts?limit=20
GET /v1/posts/<article_key>
X-API-Key: ...
```

```json
{
  "ok": true,
  "count": 20,
  "items": [
    {
      "id": "computer:a303137",
      "source_key": "computer",
      "kind": "article",
      "title": "...",
      "summary": null,
      "cover_url": null,
      "url": "https://computer.hdu.edu.cn/2026/1119/c12269a303023/page.htm",
      "url_status": "ready",
      "published_at": "2026-11-19T00:00:00+08:00",
      "cursor": "2026-11-19T00:00:00+08:00|computer:a303137"
    }
  ],
  "next_cursor": "...",
  "has_more": true,
  "stats": { "total": 877, "by_channel": { "site": 648, "wechat": 229 } }
}
```

- **主键字段是 `id`**（值就是 `article_key`），来源是 `source_key`；
  **没有 `sender` 对象**，也没有 `article_id` / `review_id`；
- 列表和详情（`GET /v1/posts/{id}`，返回 `{"ok":true,"post":{...}}`）
  **都不返回正文**，正文由客户端自己抓；
- `stats` 是**全库**按渠道计数，**不随 `channel` / `account` 参数变化**；
  要当前筛选结果的条数看 `count`；
- `stats.total` 与去重后的实际条数一致（`by_channel` 之和 == `total`）；
- 分类、概括、记忆都在客户端做，服务端不返回。

### 4.9 二课活动：`/v1/activities`

```http
GET /v1/activities
GET /v1/activities/<activity_key>
X-API-Key: ...
```

```json
{
  "ok": true,
  "count": 37,
  "total": 37,
  "synced_at": "2026-11-24T13:06:24+08:00",
  "stale": false,
  "last_status": "ok",
  "items": [
    {
      "activity_key": "erke:qAkOddOKHxUPhofaFJf",
      "id": "qAkOddOKHxUPhofaFJf",
      "name": "材环学院创新班开班仪式",
      "status": "报名中",
      "status_code": 8,
      "content": "创新创业",
      "content_code": "2",
      "type": "宣传",
      "type_code": "4",
      "host": "材料与环境工程学院",
      "position": "科技馆二楼扇形报告厅",
      "start_at": "2026-11-25T13:30:00+08:00",
      "end_at": "2026-11-25T15:00:00+08:00",
      "apply_end_at": "2026-11-25T00:00:00+08:00",
      "quota": 29,
      "enrolled": 0,
      "seats_left": 29,
      "cover_url": "https://hd-erke.oss-cn-hangzhou.aliyuncs.com/2026/xxx.png",
      "summary": "创新班开班第一讲",
      "created_at": "2026-11-24T09:43:24+08:00",
      "updated_at": "2026-11-24T09:44:46+08:00"
    }
  ]
}
```

**这个接口和别的接口最大的区别：响应就是全集，没有游标、没有分页。**

客户端按 `activity_key` 自己比对：

| 本地 | 响应 | 动作 |
|---|---|---|
| 没有 | 有 | 插入 |
| 有 | 有 | 覆盖更新 |
| 有 | 没有 | **删除** |

三条必须遵守的规则：

1. **只有 `ok: true` 才能删。** HTTP 不是 200、或者 `ok: false` 时，
   一个本地活动都不能删。
2. **`stale: true` 时不要删。** 服务端上一轮抓取没成功，现在返回的是
   上一份快照；`synced_at` 是那份快照的时间。
3. **没有 `truncated` 字段就说明没截断。** 服务端不分页；将来如果活动多到
   需要截断，会加 `truncated: true`，那时客户端同样不许删。

`status_code` 只有这五个值，顺序就是生命周期：

| code | status | 含义 |
|---|---|---|
| 8 | 报名中 | 还能报名 |
| 9 | 即将开始 | 报名已截止，活动还没开始（**不是消失**） |
| 10 | 签到中 | 进行中，可签到 |
| 11 | 待签退 | 进行中，待签退 |
| 12 | 签退中 | 收尾 |

活动结束后会直接从列表消失。**服务端不保留历史**，所以客户端也不要指望能
回看已结束的活动。

`GET /v1/activities/<activity_key>` 返回 `{"ok":true,"activity":{...}}`，
比列表多一个 `body`（活动介绍全文）；活动已经结束则返回 404 `not_found`。

列表里的 `summary` 是 `body` 压平换行后的前 140 字，用来渲染卡片；
**不要拿 `summary` 当正文**。

> 排序：服务端按上游创建时间倒序返回，客户端不要再排。

### 4.10 错误约定

```json
{ "ok": false, "error": { "code": "unauthorized", "message": "invalid api key" } }
```

| HTTP | code | 终端处理 |
|---|---|---|
| 400 | `bad_request` / `unsupported_channel` | 修参数，不重试 |
| 400 | `invalid_book_id` / `invalid_link` | 提示用户检查输入 |
| 401 | `unauthorized` | 不重试，提示 API key 配置错误 |
| 403 | `banned` | IP 被临时封禁，按 `Retry-After` 等待，不要换 IP 重试 |
| 404 | `account_not_registered` | 提示先注册公众号 |
| 404 | `not_found` | 单条动态不存在 |
| 409 | `account_ambiguous` | 改用 `account_key` 查询 |
| 410 | `cursor_gone` | 丢弃本地游标，重新 `/latest` |
| 429 | `rate_limited` | 按 `Retry-After` 等待 |
| 503 | `not_ready` | 本地库暂时不可用，退避 |

> **wechrss 相关错误码已全部消失**（`wechrss_auth_error` / `wechrss_unavailable` /
> `integration_disabled` / `link_resolution_blocked`）—— 那个外部进程 2026-11-23 已删除。
> 现在 `POST /v1/accounts` 直接写本地库，链接解析也在本地做。

### 4.11 字段说明

| 字段 | 类型 | 说明 |
|---|---|---|
| `seq` | int | 事件游标，全局自增；同一账号内单调。**仅 `/v1/articles*` 有** |
| `kind` | string | 新数据只有 `new`；历史残留 `updated`。没有 `removed` |
| `article_key` | string | **稳定主键**（`<account_key>:<dedupe_key>`，**两段式，无 channel 前缀**） |
| `id` | string | `/v1/posts` 里的主键，值等于 `article_key` |
| `source_key` | string | 来源标识，等于 `account_key`；名称/头像去 `/v1/accounts` 查 |
| `cursor` | string | 跨来源游标，`"<sort_key>\|<article_key>"` |
| `url` | string? | 原文链接；可能为 null，见 `url_status` |
| `url_status` | string | `ready` / `pending`；pending 时不要打开 |
| `title` | string? | 标题 |
| `summary` | string? | 摘要，可能为空 |
| `summary_status` | string | `pending` / `ready` / `empty` / `failed` |
| `cover_url` | string? | 封面图 |
| `published_at` | string? | 文章发布时间，可能为空（官网只有日期，时间恒 `00:00:00`） |
| `first_seen_at` | string | 服务端首次入库时间 |
| `ingested_at` | string | 本条事件的入库时间。**仅 `/v1/articles*` 有** |
| `latest_ingested_at` | string? | 本次返回中最新的入库时间，仅展示用 |

注意：

- **不存在** `review_id`、`article_id`、`sender`、`account` 对象、`body`（正文）；
- `summary` 为空是正常现象（公众号文章不一定有摘要），不要因此认为同步失败；
- **`url_status=pending` 的文章不会自动补 URL**：v3 不再产生 `updated` 事件，
  补全是控制台手动动作。终端遇到 pending 就显示"暂无链接"，不要反复重试；
- 遇到未知 `kind` 时只更新元数据，**不要删除**本地文章。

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

- 推荐主键：`article_key`（`/v1/posts` 里叫 `id`），**单键即可**；
- **没有 `review_id` 这个字段**，不要照着旧文档建它；
- 本地按同一个主键 upsert：重复事件直接覆盖，不会产生重复条目；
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
    primaryKeys = ["articleKey"],
    indices = [Index("accountKey", "seq")]
)
data class ArticleEntity(
    val articleKey: String,     // = API 的 article_key / posts 里的 id，单键
    val accountKey: String,
    val seq: Long,              // 本文章最后一次应用的事件 seq
    val kind: String,
    val url: String?,
    val urlStatus: String,
    val title: String?,
    val summary: String?,
    val summaryStatus: String,
    val coverUrl: String?,
    val publishedAt: String?,
    val firstSeenAt: String?,
    val ingestedAt: String?,
)

@Entity(tableName = "cursors", primaryKeys = ["channel", "accountKey"])
data class CursorEntity(
    val channel: String,
    val accountKey: String,
    // 单来源是 feed.seq（整数）；跨来源用字符串游标 —— 用 TEXT 能同时装下
    val cursor: String,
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

// 二课活动：**和文章完全无关的一张表**。
// 没有 accountKey、没有游标 —— 服务端返回的就是全集，
// 客户端每次同步做「有则改、无则删」，所以这张表不需要 seq。
@Entity(tableName = "activities", primaryKeys = ["activityKey"])
data class ActivityEntity(
    val activityKey: String,    // = API 的 activity_key，单键
    val name: String,
    val statusCode: Int,
    val contentCode: String?,
    val typeCode: String?,
    val host: String?,
    val position: String?,
    val startAt: String?,
    val endAt: String?,
    val applyEndAt: String?,
    val quota: Int?,
    val enrolled: Int?,
    val coverUrl: String?,
    val summary: String?,
    val body: String?,          // 详情接口才给；可空、可懒加载
    val createdAt: String?,
    val updatedAt: String?,
)
```

建议：

- 文章列表按 `publishedAt` 倒序，缺失时用 `firstSeenAt`；
- 不要删除 cursor，即使清理旧文章；
- 数据库迁移要写 `Migration`，不要 `fallbackToDestructiveMigration`；
- 如果以后需要正文缓存，单独建表，不要污染文章元数据表。
- **活动表和文章表不要互相引用**：活动会消失、文章会留存，混在一起会让
  「删除本地活动」误伤文章；活动列表按 `createdAt` 倒序。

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
- **`latest` 的"最新"是「最后入库」**，不是发布时间最新；补抓进来的老文章会排在前面。
- **没有 `removed` 事件**：文章被删/下架不会通知终端。
- **`url_status=pending` 的文章不会自动补链接**（v3 不再产生 `updated`），
  补全是服务端控制台的手动动作。
- 摘要可能永远为空（`summary_status=empty`），这是正常情况。
- natapp 免费地址会变；发现层必须工作，不能把地址写死在代码里。
- `POST /v1/accounts` 的短链解析可能触发微信侧风控；失败要让用户稍后再试。
- **新注册的号不会自动开始抓取**，要用户去控制台手动同步或填下次抓取时间。
- 服务端数据库重建后 `article_key` 不变（业务键），本地主键直接用它。
- 如果以后服务端加 `/v2`，终端按 `healthz.version` / 响应字段做兼容判断，
  不要静默猜测语义。

## 14. 与服务端文档的对应关系

| 想知道什么 | 看哪里 |
|---|---|
| 接口实现（唯一事实来源） | `app/api.py`、`app/feed.py`、`app/posts.py` |
| 项目当前状态与交接 | `docs/PROJECT-STATE.md` |
| 已知问题与雷区 | `docs/known-issues.md` |
| 微信公众号的抓取与调度 | `docs/account-scheduling.md` |
| 官网渠道细节 | `docs/hdusite.md` |
| 零散安卓坑位 | `docs/android-kmp-notes.md` |
| 示例终端（Python，仅演示状态机） | `client/terminal.py` |

> 有冲突时**以代码为准**，然后回来改文档。
