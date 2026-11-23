# InfoHelper 本地服务端：架构说明

> 状态：阶段 1–4 已完成并验证（地址发现、入库、/v1 查询与注册、请求治理）
> 日期：2026-11-07
> **11/22 增补**：学校官网渠道、跨来源聚合、动态流接口、正文列。
> 见文末 §14；完整现状以 [`PROJECT-STATE.md`](PROJECT-STATE.md) 为准。
> 读者：项目作者。目标是让你能独立检查“每个模块在做什么、为什么这么做”。

## 1. 项目目标

把 wechrss 抓到的微信公众号文章，通过本机 + natapp 内网穿透，提供给终端客户端**增量拉取**。

客户端请求带：

- 渠道（目前只有 `wechat`）
- 公众号
- 上一次拿到的游标
- 期望条数

服务端返回：

- 本次返回条数
- 每条文章的元数据和完整链接
- 下一条游标
- 本次返回中最新的入库时间（给人看的，不参与分页）

当前阶段不做的事：

- 长期运营、多租户、复杂权限
- 文章正文的长期存储与全文检索
- 高可用。你的电脑关机 = 服务离线，这是免费方案的固有限制

## 2. 总体链路

```text
┌──────────────────────── 你的电脑 ────────────────────────┐
│                                                          │
│  wechrss ──► SQLite ◄── FastAPI (127.0.0.1:8000)         │
│                  ▲              ▲                        │
│                  └── supervisor ┘                        │
│                         │ spawn                          │
│                         ▼                                │
│                    natapp.exe ──► 公网域名                │
│                         │ stdout                         │
│                         ▼                                │
│                  supervisor 解析 + 校验                   │
│                         │                                │
│                         ▼                                │
│                  加密后写 Gitee ────────────────────────┐ │
└─────────────────────────────────────────────────────────┘ │
                                                            │
终端客户端 ◄── 读取加密地址（解密）──────────────────────────┘
    │
    └──► 请求公网域名 ──► natapp ──► FastAPI ──► SQLite
```

两条链路要分清：

1. **数据链路**：客户端 → natapp → FastAPI → SQLite。
2. **发现链路**：客户端 → Gitee → 解出当前 `api_base`。

发现链路只在“客户端启动”和“数据链路失败”时使用，不是每次请求都走。

## 3. 三个硬约束

1. **natapp 免费隧道的公网地址会变**：所以需要 Gitee 当“地址发现层”。
2. **免费 Web 隧道是 HTTP 明文，地址也可能被扫到**：所以地址要加密（防扫），接口要有自己的 API key（真正的门禁）。
3. **你的电脑必须在线**：服务不可用时，客户端要能退避等待，而不是疯狂重试。

## 4. 组件与职责

### 4.1 FastAPI 服务

- 绑定 `127.0.0.1`，不直接暴露到局域网。
- `GET /healthz`：不需要鉴权，返回 `service_id`、版本、时间。客户端和 supervisor 用它确认“这个地址后面还是我的服务”。
- `GET /`：`[site] enabled=true` 时返回个人网站 HTML；否则返回一个最小 JSON。
  个人网站和 API 共用 natapp 域名，但 `/healthz`、`/v1/*` 行为不变。
- `/v1/articles*`：文章查询接口，需要 `X-API-Key`。
- `POST /v1/accounts`：注册公众号，需要 `X-API-Key`；只转发给 wechrss 添加号，不修改文章数据。
- wechrss 的账号状态/同步/改名/启停/删除**不映射到 `/v1`**；只由本机
  `tools/wechrss_admin.py` 通过 integration API 调用，避免终端或公网拿到运维能力。
- 所有非 `/healthz`、非 `/` 请求经过安全中间件：写 `request_log`、按 IP 限流、
  401 过多时写 `ip_ban` 并临时返回 403。
- 摘要/URL 补全优先走 wechrss 的 `POST /api/integration/articles/meta`；
  wechrss 的同步、URL 补全、meta 三路共用同一个 WeRead `RateLimiter`；
  端点不可用时回退 `wechrss_bridge.py`。
- 文章数据只由本机的入库程序修改；HTTP 层不提供编辑/删除文章的接口。

### 4.2 SQLite

- 单文件 `data/info.db`，开启 WAL 模式。
- 三张核心表：`account`、`article`、`feed`（见第 5 节）。
- 只允许本机进程访问，绝不通过隧道暴露。

### 4.3 supervisor

一个 Python 进程，负责：

1. 启动 uvicorn（FastAPI 服务）；
2. 启动 `natapp.exe -authtoken=... -log=stdout`；
3. 逐行读取 natapp 的 stdout，解析 `[时间][STAT]NATAPP key=value`；
4. 拿到 `forwarding` 后，通过公网地址请求 `/healthz` 校验；
5. 校验通过后，把地址加密并发布到 Gitee；
6. natapp 异常退出时按退避重启；收到退出信号时清理子进程。

supervisor 是“总开关”，你只需要启动它一个进程。

### 4.4 natapp 日志解析器

natapp 的成功/失败都写在状态行里，例如：

```text
[2026-11-06 21:03:49][STAT]NATAPP status=online proto=http forwarding=http://be3cbad8.natappfree.cc local=127.0.0.1:80
```

解析器要做：

- 识别 `[STAT]NATAPP` 行；
- 按 `key=value` 拆分，正确处理带引号的 `msg="..."`；
- 把 `forwarding` 规范成完整 URL（可能带 `http://`，也可能只有域名或域名:端口）。

**注意**：目前是照文档和常见格式写的，等你给一份真实日志后再校准。

### 4.5 发布器

- `FilePublisher`：写到本地文件，阶段 1 没有 Gitee 凭据时用它做端到端测试。
- `GiteePublisher`：通过 Gitee contents API 更新仓库文件。
  - 先 GET 拿当前 `sha` 和内容；
  - 内容没变就不提交（避免提交记录刷屏）；
  - 内容变了就 PUT 新内容；
  - 冲突（409）时重新 GET 再试一次；
  - 网络失败按退避重试，保留上一次成功发布的地址。

### 4.6 加密模块

- 把地址打包成 JSON，用 AES-256-GCM 加密。
- 密钥由硬编码口令 + PBKDF2 派生。
- Gitee 上的文件外层只留版本、盐、nonce，看不懂里面是什么。
- 附带 `tools/seal.py` / `tools/unseal.py`，方便手动检查。

### 4.7 终端客户端

- 缓存最近一次可用的 `api_base`；
- 请求失败时先在同一地址重试，再决定是否重新读 Gitee；
- 读到新地址后先校验 `/healthz` 的 `service_id`，再发业务请求；
- 每个（渠道，公众号）各存一个游标；
- 收到 `new` / `updated` 事件时按 `article_id` 做 upsert（有则更新，无则新增）。

## 5. 数据模型

```sql
-- 一个公众号一行
CREATE TABLE account (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    channel       TEXT NOT NULL,          -- 目前固定 'wechat'
    account_key   TEXT NOT NULL,          -- 稳定标识（如 __biz）；拿不到时用名称
    display_name  TEXT NOT NULL,          -- 展示用名称，允许改名
    active        INTEGER NOT NULL DEFAULT 1,  -- 0=已从 wechrss 删除
    created_at    TEXT NOT NULL,
    UNIQUE (channel, account_key)
);

-- 一篇文章一行（按账号分开；同一篇在不同账号下算两行）
CREATE TABLE article (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id       INTEGER NOT NULL REFERENCES account(id),
    dedupe_key       TEXT NOT NULL,       -- biz:mid:idx 或规范化 URL
    url              TEXT NOT NULL,
    title            TEXT,
    content_hash     TEXT,                -- 正文规范化文本的 SHA-256
    first_seen_at    TEXT NOT NULL,       -- 首次入库时间
    updated_at       TEXT NOT NULL,       -- 最近一次内容变化时间
    last_checked_at  TEXT,                -- 最近一次复查时间
    UNIQUE (account_id, dedupe_key)
);

-- 事件流：新文章、内容变化、下架，都是一条记录
CREATE TABLE feed (
    seq         INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id  INTEGER NOT NULL REFERENCES account(id),
    article_id  INTEGER NOT NULL REFERENCES article(id),
    kind        TEXT NOT NULL,            -- 'new' | 'updated' | 'removed'
    created_at  TEXT NOT NULL
);

CREATE INDEX idx_feed_account_seq ON feed(account_id, seq);
```

几个关键点：

- **`feed.seq` 是全局自增的**，天然单调、不会像时间戳那样撞车。客户端游标就是“我看到了哪个 seq”。
- 查询时按 `account_id` 过滤，所以每个公众号在客户端各有一个游标，互不干扰。
- **“一个公众号一个库”是逻辑上的**：同一个 SQLite 文件，用 `account_id` 分区。备份、连接、统计都更简单；未来加渠道只是多一个 `channel` 值。
- `dedupe_key` 优先用微信的 `__biz + mid + idx`；拿不到时用去掉跟踪参数的规范化 URL。
- `account.active` 用于处理“浏览器端删除公众号”：ingest 发现 source 不存在时置 0，
  `/v1` 返回 404；历史文章/feed 保留，重新添加同一个 `book_id` 会恢复为 1。
- `content_hash` 用来判断“旧文章正文有没有变”。hash 的是正文文本，不是整个 HTML，否则阅读量/点赞数变化会天天误报。
- 重复抓到同一篇文章时：
  - 内容没变：什么也不做；
  - 内容变了：更新 `article`，插一条 `feed(kind='updated')`；
  - 首次出现：插 `article` + `feed(kind='new')`。

## 6. 地址发布流程（阶段 1 核心）

```text
启动
 │
 ├─ 读取 data/state.json，没有就生成 service_id（UUID，之后不变）
 ├─ 启动 uvicorn（127.0.0.1:8000）
 ├─ 启动 natapp（-authtoken=... -log=stdout）
 │
 └─ 逐行读 natapp 输出
      │
      ├─ status=online 且拿到 forwarding
      │    │
      │    ├─ 用 {forwarding}/healthz 请求自己（3~5 秒超时，重试 3 次）
      │    │    ├─ 200 且 service_id 一致 → 通过
      │    │    └─ 失败/内容不对 → 不发布，等下一轮
      │    │
      │    ├─ api_base 和上次发布的一样 → 跳过
      │    └─ 不一样 → 加密 → 发布到 Gitee → 记录到 state.json
      │
      ├─ status=reconnecting / disconnected
      │    └─ 不撤销已发布的地址，只记日志，等新的 online
      │
      └─ 致命错误（token_invalid、tunnel_banned 等）
           └─ 记录并停止，不反复重试
```

为什么要“先验证、后发布”：

- `status=online` 只代表隧道连上了，不代表你本机的服务真的能用（可能端口填错、服务没起来）。
- 如果这时就发布，客户端会拿到一个连不上的地址，白失败一轮。
- 校验 `service_id` 还能识别“这个免费域名已经被回收给别的 natapp 用户了”。

为什么 `service_id` 是稳定的、不是每次启动都变：

- 它的作用是“证明这个地址后面还是我的服务”，不是“记录这次启动”。
- 稳定值可以避免每次重启都往 Gitee 发一次提交。
- 重装/换机器时生成新的 `service_id`；客户端是硬编码的，需要发新版本。

发布文件（加密前）的形状：

```json
{
  "api_base": "http://xxxx.natappfree.cc"
}
```

`service_id` 不放进公告栏：由客户端硬编码，用于校验 `/healthz`。这样公告栏真的只放地址。

加密后的外层形状：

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

## 7. 客户端解析与回退（阶段 1/3）

客户端的原则：**先怀疑网络，再怀疑地址，最后怀疑服务离线**。

```text
准备请求
 │
 ├─ 有缓存地址 → 直接用
 └─ 没缓存 → 读 Gitee，解密，校验 /healthz，存缓存
      │
      ▼
发业务请求
 │
 ├─ 成功 → 正常处理
 ├─ 网络类失败（超时/连接失败/DNS/5xx）
 │    ├─ 同一地址重试 2~3 次（0.5s、1s、2s）
 │    ├─ 仍失败 → 请求同地址 /healthz
 │    │    ├─ healthz 成功 → 服务通，可能是业务接口临时问题；再试一次并记日志
 │    │    └─ healthz 失败 → 去 Gitee 重新解析
 │    │         ├─ 地址或 service_id 变了 → 校验新地址后切换
 │    │         └─ 没变 → 判定服务离线/网络问题，指数退避（1s→5min）
 │    └─ Gitee 查询有最小间隔（如 30 秒），避免故障时反复砸 Gitee
 ├─ 401/403 → 不重试，检查 API key
 ├─ 429 → 按 Retry-After 等待
 └─ 410 → 游标失效，重新从 /latest 开始
```

缓存文件（客户端本地）建议存：

```json
{
  "api_base": "http://xxxx.natappfree.cc",
  "service_id": "REPLACE_ME",
  "resolved_at": "2026-11-06T12:35:10+08:00"
}
```

## 8. 查询协议（阶段 3）

### 8.1 健康检查

```http
GET /healthz
```

```json
{
  "ok": true,
  "service_id": "REPLACE_ME",
  "version": "0.1.0",
  "time": "2026-11-06T12:34:56+08:00"
}
```

不需要 API key。只返回最基本的信息，不暴露数据库或内部路径。

### 8.2 拉最新 N 篇（首次订阅）

```http
GET /v1/articles/latest?channel=wechat&account=<account_key>&limit=10
X-API-Key: <key>
```

```json
{
  "ok": true,
  "account": { "channel": "wechat", "key": "MP_WXS_123", "name": "公众号名称" },
  "count": 2,
  "items": [
    {
      "seq": 1231,
      "kind": "new",
      "article_id": 45,
      "review_id": "MP_WXS_123_xxx",
      "url": "https://mp.weixin.qq.com/s/...",
      "url_status": "ready",
      "title": "文章标题",
      "summary": "摘要",
      "summary_status": "ready",
      "cover_url": "https://...",
      "published_at": "2026-11-06T08:00:00+08:00",
      "first_seen_at": "2026-11-06T11:00:00+08:00",
      "updated_at": "2026-11-06T11:00:00+08:00",
      "ingested_at": "2026-11-06T11:00:00+08:00"
    }
  ],
  "cursor": 1234,
  "has_older": true,
  "latest_ingested_at": "2026-11-06T12:00:00+08:00"
}
```

- 返回该公众号最新的 N 篇**不同的文章**（同一篇只出现一次，取它最新的事件）。
- 按 `seq` 升序返回；客户端要倒序展示自己反转。
- `cursor` 是该公众号当前最大的 `feed.seq`。客户端存下它，之后用它做增量。
- `has_older` 表示“还有更早的文章”。想要历史，用下面的接口从 `cursor=0` 另开一条补拉流。

`account` 参数既可以是 `account_key`，也可以是公众号展示名。展示名重名时返回 409，
提示客户端改用 `account_key`。

**重要**：`latest` 只适合“从现在开始订阅”。如果客户端离线期间新增了 100 条，`latest` 只给最新 10 条并把游标推到最大，中间 90 条会被跳过。需要历史就必须走补拉。

### 8.3 增量拉取

```http
GET /v1/articles?channel=wechat&account=<account_key>&cursor=1234&limit=10
X-API-Key: <key>
```

```json
{
  "ok": true,
  "account": { "channel": "wechat", "key": "MP_WXS_123", "name": "公众号名称" },
  "count": 2,
  "items": [ ... ],
  "next_cursor": 1240,
  "has_more": false,
  "latest_ingested_at": "2026-11-06T12:00:00+08:00"
}
```

- 返回 `feed.seq > cursor` 的事件，按 `seq` 升序。
- 用 `LIMIT limit + 1` 判断 `has_more`。
- 同一篇文章可能先后出现 `new` 和 `updated` 多条事件；客户端按 `article_id` upsert。
- 空结果时 `next_cursor` 保持传入值，不前进。
- `cursor=0` 表示从最老的开始补拉。
- `cursor` 超过该公众号当前最大 `seq` 时返回 410 `cursor_gone`（通常是数据库重建/换了服务端），客户端应重新走 `/latest`。

### 8.4 注册公众号

```http
POST /v1/accounts
X-API-Key: <key>
Content-Type: application/json

{ "channel": "wechat", "link": "https://mp.weixin.qq.com/s/...", "name": "可选" }
```

也可以传 `book_id`（wechrss 的 `MP_WXS_...`）代替 `link`；两个至少给一个。
服务端调用本机 wechrss integration API：

- 新号：wechrss 返回 `status="added"`；本地 `account` 表同步插入；
- 已存在：返回 `status="exists"`，幂等，不报错；
- 链接无效：400 `invalid_link` / `invalid_book_id`；
- 链接解析被风控：502 `link_resolution_blocked`；
- wechrss 没起来 / token 不对：503 或 502 `wechrss_*`，客户端稍后重试。

响应里的 `account_issue` 是 wechrss 的账号状态（登录失效 / 风控），`sync` 为
`scheduled` 或 `paused`。注册成功后，wechrss scheduler 下一次轮询开始抓取，
本地 ingest worker 最迟 30 秒后把文章入库。

### 8.5 错误约定

```json
{ "ok": false, "error": { "code": "unauthorized", "message": "invalid api key" } }
```

| HTTP | code | 含义 |
|---|---|---|
| 401 | `unauthorized` | API key 不对 |
| 400 | `bad_request` | 参数缺失或格式不对 |
| 400 | `unsupported_channel` | 渠道不是 `wechat` |
| 400 | `invalid_link` / `invalid_book_id` | 注册公众号时链接/ID 不合法 |
| 404 | `account_not_registered` | 公众号还没注册，先调 `POST /v1/accounts` |
| 409 | `account_ambiguous` | 展示名对应多个公众号，改用 `account_key` |
| 410 | `cursor_gone` | 游标太旧/数据库重建，需要重新 `latest` |
| 403 | `banned` | IP 被临时封禁（10 分钟内 401 过多） |
| 429 | `rate_limited` | 请求过于频繁，按 `Retry-After` 等待 |
| 502 | `link_resolution_blocked` | 链接解析被微信风控 |
| 502 | `wechrss_auth_error` / `wechrss_error` | 本机 wechrss 配置或调用异常 |
| 503 | `wechrss_unavailable` | wechrss 没起来/正在重启，稍后重试 |
| 503 | `not_ready` | 数据库还没准备好 |

`limit` 客户端可以不传，默认 10；服务端硬上限 200，防止有人一次拉爆隧道。

## 9. 关键决策

| 决策 | 选择 | 原因 |
|---|---|---|
| 隧道协议 | natapp Web | TCP 隧道官方禁止 HTTP；Web 给域名、无端口 |
| 地址发现 | Gitee 公开仓库 | 免费、国内可访问、客户端匿名可读 |
| 地址文件 | AES-256-GCM 加密 | 防扫；GCM 还提供完整性校验 |
| 服务标识 | 稳定的 `service_id` | 识别“地址被回收给别人”；客户端硬编码，不放进公告栏 |
| 游标 | `feed.seq` 自增 | 时间戳会撞车/回拨；自增天然单调 |
| 变更通知 | `feed` 事件流 | 新文章、正文变化、下架都能作为一条记录 |
| 分区方式 | 单库 + `account_id` 逻辑分区 | 运维简单；物理分库收益不大 |
| 鉴权 | 共享 API key | 演示项目；成本低；保留限流/封禁抓手 |
| 首次订阅 | `/latest` | 一次拿到最新条目和游标 |
| 历史补拉 | `cursor=0` 另开一条流 | 与首次订阅分开，避免“最新 10 条”把历史吞掉 |

## 10. 安全边界（演示项目定位）

- 这个项目没有长期运营打算。安全目标是“防扫 + 出问题能整体作废”，不是对抗有动机的攻击者。
- **加密是防扫，不是防破解**：客户端里有口令，拿到客户端的人可以解出来。真正的门禁是 API key。
- **API key**：客户端和服务端共享，硬编码在客户端。它让你能做限流、统计、封禁；没有它就无法区分请求来源。
- **HTTP 明文**：免费隧道大概率只给 HTTP，地址和 key 在链路上是可见的。这是免费方案的代价，当前接受。
- **轮换方式**：换口令 + 换 API key + 重新发布 + 旧客户端作废。不需要复杂的密钥管理。
- 服务只绑定 `127.0.0.1`；数据库不暴露；只开必要的 HTTP 路由。
- **阶段 4 已实现**：真实 IP 通过 natapp 的 `X-Forwarded-For` / `X-Real-IP` 获取
  （只在请求对端是回环时信任）；`request_log` 记录访问元数据；按 IP 限流；
  10 分钟内 20 次 401 自动封禁 1 小时；回环地址永不封禁；统计/封禁走本机 CLI。
- 日志不记录 API key、请求体、响应体；封禁表跨重启保留。

## 11. 阶段计划与验收

### 阶段 1：地址发现 + 最小服务

交付：

- `/healthz` + 稳定的 `service_id`；
- natapp 日志解析器 + 单元测试；
- 加密模块 + `seal/unseal` 工具；
- 发布器：本地文件后端 + Gitee 后端；
- supervisor：起服务、起 natapp、校验、发布、重启；
- 示例客户端：解析、解密、校验、请求、失败回退；
- `docs/` 和代码注释。

验收：

1. `python run.py` 后，`http://127.0.0.1:8000/healthz` 返回 `service_id`。
2. natapp 上线后，`state.json` 里出现 `forwarding`。
3. 通过公网地址访问 `/healthz`，`service_id` 与本地一致。
4. Gitee（或本地文件）上的加密地址与当前一致。
5. 杀掉 natapp 重启、地址变化后，能在 30 秒内重新发布。
6. 示例客户端能从 Gitee 解密出地址并访问成功。
7. 模拟 Gitee 内容未变 + 服务不可用，客户端进入退避而不是疯狂重试。

### 阶段 2：入库

- wechrss 适配器（需要先看 `E:\InfoHelper\wechrss-main` 的输出）；
- 入库去重、`content_hash`、`feed` 事件；
- 旧文章复查任务；
- `removed` 事件（可选）。

### 阶段 3：查询接口

- `/v1/articles/latest`、`/v1/articles`；
- API key 中间件；
- 客户端轮询器；
- 补拉流程。

### 阶段 4：运维与统计（核心已完成）

- [x] 请求日志、统计（`request_log` + `tools/request_stats.py`）
- [x] 限流（按 IP、普通读/加号两个桶）
- [x] 封禁（401 过多自动封禁 + CLI 手工封禁/解封）
- Windows 自启、自动备份：按用户要求不做；supervisor 日志已用 `RotatingFileHandler` 轮转。

## 12. 待确认 / 外部依赖

- **wechrss**：位于 `E:\InfoHelper\wechrss-main`。阶段 2 要确认它的输出形式、字段、是否重抓旧文章、能否提供正文或正文 hash。
- **`removed` 事件**：文章被删/违规下架时是否发事件。当前设计已预留 `kind='removed'`。
- **客户端语言**：示例客户端默认 Python；如果终端是别的语言，协议文档不变，示例需要另写。
- **natapp 真实日志**：解析器要按真实格式校准。
- **Gitee 仓库信息**：owner/repo/path、写 token；阶段 1 联调时用。

## 13. 阶段 1 实测记录（2026-11-06）

环境：Windows 10、Python 3.12.10、natapp 3.0.6、宽带网络。

### 13.1 已验证

- 本地服务 `127.0.0.1:80` 正常，`/healthz` 返回 200。
- natapp 上线日志（真实格式）：

```text
[2026-11-06 21:03:49][STAT]NATAPP status=online proto=http forwarding=http://be3cbad8.natappfree.cc local=127.0.0.1:80
```

- 公网访问 `http://be3cbad8.natappfree.cc/healthz` 返回 200，内容与本地一致，**没有插广告或改内容**。
- 安卓风格请求（`User-Agent: InfoHelper-Android/0.1`、`Accept: application/json`）同样正常。

### 13.2 真实 IP

natapp 会透传：

```text
X-Forwarded-For: 39.144.125.22
X-Real-IP: 39.144.125.22
X-Forwarded-Proto: http
```

uvicorn 默认信任来自 `127.0.0.1` 的代理头，所以访问日志里看到的是真实公网 IP（`39.144.125.22:0`）。阶段 4 按 IP 封禁是可行的。

### 13.3 注意

- natapp 的普通日志是 GBK 编码，按 UTF-8 读会乱码；状态行是 ASCII，解析不受影响。supervisor 读取子进程输出时用 GBK 解码。
- 校园网会拦截 natapp 控制连接（`read tcp ...:442: i/o timeout`），宽带网络正常。换网络是解决方式，不是代码问题。
- 免费域名可能变，不要写死 `be3cbad8.natappfree.cc`；以 supervisor 解析到的 `forwarding` 为准。

### 13.4 Gitee 发布实测（2026-11-06）

- 公告栏仓库是公开的，根目录只有 `endpoint.json`。
- Gitee contents API 和 GitHub 不完全一样：
  - **新建文件用 `POST`**；
  - **更新已有文件用 `PUT`**，必须带当前文件的 blob sha；
  - 对不存在的文件，GET 有时返回 `200 + []`，不是 404。
- Gitee raw 地址有 CDN 缓存：不带参数可能拿到旧内容；加 `?t=<毫秒>` 后能拿到新内容。客户端必须加缓存穿透参数，并且要跟随重定向。
- 示例客户端 `python -m client.resolver` 已验证完整链路：读 Gitee → 解密 → `/healthz` 校验 → 请求成功。
- 公告栏文件加密后，解密内容只有 `api_base`（地址）。`service_id` 由客户端硬编码，用于校验 `/healthz`；没有文章数据。

## 14. 11/22 增补：官网渠道与动态流

上面的章节只覆盖微信单渠道。11/22 增加了第二个渠道和一层聚合接口，
细节以 [`PROJECT-STATE.md`](PROJECT-STATE.md)、[`hdusite.md`](hdusite.md)、
[`responsibilities.md`](responsibilities.md) 为准。

### 14.1 学校官网（`channel=site`）

- `app/hdusite/` 抓杭电官网（全部博达 Webplus，一个适配器通吃）。
- 三层：`channel=site` / `account=部门`（jwc、hq、hdu-news、19 个学院）/
  `source=栏目列表页`（只是抓取入口）。
- 增量：只翻前 1–2 页，连续 5 条已在库即停；不入历史。
- 列表页没有摘要 → 入库时抓正文，截前 160 字；纯附件文章用附件名拼一句。
- 封面只认 `/_upload/article/` 下的正文图，并挡文件名像二维码的图。
- `dedupe_key = a<文章id>`（不含栏目号），部门内栏目重叠自动合并。

### 14.2 跨来源聚合（`GET /v1/feed`）

微信和官网混在一条流里，按发布时间倒序。

- 游标不能用单账号的 `feed.seq`，改用 `(published_at, article_id)` 复合游标；
- 非法游标不报错，当从头开始；
- 按博达文章 id 去重（同一篇被两个公众号/两个栏目发过）；
- **不用标题去重**：不同文章可能同标题。

### 14.3 动态流（`GET /v1/posts`、`GET /v1/posts/{id}`）

- 把文章组织成「发送人 + 标题 + 摘要 + 链接」，发送人带
  `key/name/channel/kind/avatar_seed`；
- 列表不返回正文；详情返回 `article.body` 全文；
- `stats` 只按渠道计数，**不返回分类**——AI 概括/分类/记忆在客户端做。

### 14.4 正文列（`article.body`）

- `app/article_body.py` 用 `ALTER TABLE ADD COLUMN` 幂等加列，不重建表；
- 官网入库时顺手写全文；微信正文由客户端抓（服务端不抓 3.8 MB 的微信页）；
- 存在的理由：25 篇实测里 16 篇的截止日期在摘要 160 字之外，
  只给摘要 AI 会答"没有 deadline"。

### 14.5 方向性纠正

- **AI 不在服务端**：`app/ai/` 已删除；分类定义保留为
  [`classification-synthesis.md`](classification-synthesis.md) 供客户端用。
- **deadline 不落库、不显示**：它应该出现在 AI 生成的概括文字里。
- `annotation` / `memory` 表是旧实验残留，已无代码读写。
