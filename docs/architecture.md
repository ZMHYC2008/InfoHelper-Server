# InfoHelper 本地服务端：架构说明

> 地址发现、查询与请求治理沿用阶段 1–4 的方案；2026-11-22 新增官网和聚合流，
> 2026-11-23 微信抓取内化并接入本机控制台。完整现状见 [`PROJECT-STATE.md`](PROJECT-STATE.md)。
>
> **⚠️ 本文是"阶段 1–4 的架构说明"，不是现状文档。** 它记录了当时的链路、数据模型和
> 协议，其中若干细节已被 v3 重构推翻（`article_key` 格式、`active` 字段、
> `body` 列、`sender` 对象、`updated` 事件、wechrss 转发）。
> **对现状有疑问时以 [`PROJECT-STATE.md`](PROJECT-STATE.md)、
> [`account-scheduling.md`](account-scheduling.md)、[`decisions.md`](decisions.md) 为准。**
> 本文中被推翻的地方已就地标注。

## 1. 项目目标

把本机抓取的微信公众号和学校官网文章，通过 natapp 隧道提供给终端客户端**增量拉取**。

客户端请求带：

- 渠道（`wechat` 或 `site`）
- 来源（公众号或官网部门）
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
│  微信 / 官网 ─► SQLite ◄── FastAPI (127.0.0.1:80)         │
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
- `POST /v1/accounts`：注册公众号，需要 `X-API-Key`；解析账号后写入本地 `account`。
- 所有非 `/healthz`、非 `/` 请求经过安全中间件：写 `request_log`、按 IP 限流、
  401 过多时写 `ip_ban` 并临时返回 403。
- 手动同步、扫码和文章补全走本机浏览器控制台，不映射到 `/v1`。参见 [本机管理](admin-cli.md)。

### 4.2 SQLite

- 单文件 `data/info.db`，开启 WAL 模式。
- 三张核心表：`account`、`article`、`feed`（见第 5 节）。
- 只允许本机进程访问，绝不通过隧道暴露。

### 4.3 supervisor

一个 Python 进程，负责：

1. 启动 uvicorn（FastAPI 服务），以及微信同步、已启用的官网抓取和本机控制台；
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

已用真实日志校验格式，实测记录见 §13。

### 4.5 发布器

- `FilePublisher`：写到本地文件，阶段 1 没有 Gitee 凭据时用它做端到端测试。
- `GiteePublisher`：通过 Gitee contents API 更新仓库文件。
  - 先 GET 拿当前 `sha` 和内容；
  - 内容没变就不提交（避免提交记录刷屏）；
  - 内容变了就 PUT 新内容；
  - 冲突（409）时重新 GET 再试一次；
  - 网络失败**只记日志、不自动重试**，等下一次 natapp `status=online` 时再发；
  已发布的地址不会被撤销。`--force-publish` 只在启动时把 `published_key` 清一次。

### 4.6 加密模块

- 把地址打包成 JSON，用 AES-256-GCM 加密。
- 密钥由硬编码口令 + PBKDF2 派生。
- Gitee 上的文件外层只留版本、盐、nonce，看不懂里面是什么。
- 附带 `tools/seal.py` / `tools/unseal.py`，方便手动检查。

### 4.7 终端客户端

- 缓存最近一次可用的 `api_base`；
- 请求失败时先在同一地址重试，再决定是否重新读 Gitee；
- 读到新地址后先校验 `/healthz` 的 `service_id`，再发业务请求；
- 每个（渠道，来源）各存一个增量游标；
- 增量事件按 `article_key` 更新本地记录；新入库只发布 `new`。

## 5. 数据模型

> **2026-11-23 v3 重构后的现状。** 本节旧版描述的三段式 `article_key`、
> `(channel, account_key)` 复合主键、`active` 字段都已作废。

- `account` 用 **`account_key` 单列主键**：微信键形如 `MP_WXS_<bid>`，官网键是部门标识（`jwc`）。
  `channel` 只是普通列，用于展示和统计，不参与唯一性。
- `article` 用 `article_key = "<account_key>:<dedupe_key>"` 作主键（**两段式，没有 channel 前缀**）。
  微信用微信读书的 `review_id` 去重，官网用博达文章 id `a<数字>`；重复抓取不更新。
  `UNIQUE(account_key, dedupe_key)` 保证幂等。
- `feed.seq` 是全库自增序号；按来源过滤后用于 `/v1/articles*` 的增量游标。
  新入库在同一事务内写文章和 `new` 事件；迁移保留原事件序号及自增上界。
- **没有 `active` 列**。暂停某号 = 把 `next_sync_at` 置 NULL
  （控制台操作或迁移产生；同步层自己从不写 NULL）。
- `article` **没有 `body` 列**：正文不落库，官网正文只用于截摘要和取封面。
- `app_meta` 保存小型运行状态（`account_issue` / `risk_pause_until` /
  控制台存的全局调度覆盖）；`request_log`、`ip_ban` 支撑请求治理。

详细字段见 [`app/db.py`](../app/db.py) 与 [项目状态](PROJECT-STATE.md)。

## 6. 地址发布流程（阶段 1 核心）

```text
启动
 │
 ├─ 读取 data/state.json，没有就生成 service_id（UUID，之后不变）
 ├─ 启动 uvicorn（127.0.0.1:80，以 [server].port 为准）
 ├─ 启动 natapp（-authtoken=... -log=stdout）
 │
 └─ 逐行读 natapp 输出
      │
      ├─ status=online 且拿到 forwarding
      │    │
      │    ├─ api_base 和上次发布的一样 → **直接跳过**（在校验之前）
      │    │
      │    ├─ 用 {forwarding}/healthz 请求自己（超时 5 秒，单轮 1 次）
      │    │    ├─ 200 且 service_id 一致 → 通过
      │    │    └─ 失败/内容不对 → 不发布，外层按 0/2/5/10/20/30 秒重试，最多 6 轮
      │    │
      │    └─ 通过 → 加密 → 发布到 Gitee → 记录到 state.json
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
  "version": "0.2.0",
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
  "account_key": "MP_WXS_123",
  "count": 1,
  "items": [
    {
      "seq": 1234,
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
      "ingested_at": "2026-11-06T12:00:00+08:00"
    }
  ],
  "cursor": 1234,
  "has_older": true,
  "latest_ingested_at": "2026-11-06T12:00:00+08:00"
}
```

> **v3 更正**：外层是扁平的 `account_key` 字符串，**没有** `account` 对象；
> `article_key` 是两段式 `"<account_key>:<dedupe_key>"`，不带 `wechat:` 前缀。

- 返回该公众号**最后入库**的 N 篇不同文章（同一篇只出现一次，取它最新的事件）。
  历史补抓进来的老文章 `seq` 更大，会排在前面——**这不是"发布时间最新"**。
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
  "account_key": "MP_WXS_123",
  "count": 2,
  "items": [ ... ],
  "next_cursor": 1240,
  "has_more": false,
  "latest_ingested_at": "2026-11-06T12:00:00+08:00"
}
```

> **v3 更正**：外层是扁平 `account_key`，没有 `account` 对象。

- 返回 `feed.seq > cursor` 的事件，按 `seq` 升序。
- 用 `LIMIT limit + 1` 判断 `has_more`。
- 新入库只发 `new`；兼容迁移保留的历史事件，客户端按 `article_key` 更新本地记录。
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

也可以传 `book_id`（纯数字或 `MP_WXS_<数字>`）代替 `link`。服务端直接注册到本地 SQLite；
新号返回 `status="added"`，已注册返回 `status="exists"`。长链用 `__biz` 直接解析，
短链读取文章页面；解析失败返回 400。注册不当场抓文章。

> **v3 更正**：新号的 `next_sync_at` 是 NULL，而调度只捞 `next_sync_at` 非空且到期的号，
> 所以**它不会自动开始抓**。要手动同步一次或在控制台「账号」页填「下次抓取」时间。

### 8.5 错误约定

```json
{ "ok": false, "error": { "code": "unauthorized", "message": "invalid api key" } }
```

| HTTP | code | 含义 |
|---|---|---|
| 401 | `unauthorized` | API key 不对 |
| 400 | `bad_request` | 参数缺失或格式不对 |
| 400 | `unsupported_channel` | 不支持该渠道，或该渠道不能通过注册接口添加 |
| 400 | `invalid_link` / `invalid_book_id` | 注册公众号时链接/ID 不合法 |
| 404 | `account_not_registered` | 公众号还没注册，先调 `POST /v1/accounts` |
| 409 | `account_ambiguous` | 展示名对应多个公众号，改用 `account_key` |
| 410 | `cursor_gone` | 游标太旧/数据库重建，需要重新 `latest` |
| 403 | `banned` | IP 被临时封禁（10 分钟内 401 过多） |
| 429 | `rate_limited` | 请求过于频繁，按 `Retry-After` 等待 |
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
| 变更通知 | `feed` 事件流 | 仅新文章产生新事件，旧事件在迁移时保留 |
| 分区方式 | 单库 + `(channel, account_key)` 逻辑分区 | 运维简单；物理分库收益不大 |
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

1. `python run.py` 后，`http://127.0.0.1:80/healthz` 返回 `service_id`（端口以 `[server].port` 为准）。
2. natapp 上线后，`state.json` 的 `last_published.api_base` 变成公网地址
   （`state.json` 里**没有** `forwarding` 字段，只有 `service_id` 和 `last_published`）。
3. 通过公网地址访问 `/healthz`，`service_id` 与本地一致。
4. Gitee（或本地文件）上的加密地址与当前一致。
5. 杀掉 natapp 重启、地址变化后，能在 30 秒内重新发布。
6. 示例客户端能从 Gitee 解密出地址并访问成功。
7. 模拟 Gitee 内容未变 + 服务不可用，客户端进入退避而不是疯狂重试。

### 阶段 2：入库

- 保留 SQLite、本地去重和 `feed.seq` 事件流。微信抓取已于 2026-11-23 内化，由
  [`app/wechat/`](../app/wechat/) 负责微信读书协议，[`app/sync.py`](../app/sync.py) 负责同步入库。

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

## 12. 外部依赖

natapp 提供隧道，Gitee 提供地址发现；微信读书和学校官网是抓取来源。终端示例为 Python，实际使用的 Android 客户端通过同一 `/v1` 接口访问。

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

11/22 增加了官网渠道和聚合接口，
细节以 [`PROJECT-STATE.md`](PROJECT-STATE.md)、[`hdusite.md`](hdusite.md)、
[`responsibilities.md`](responsibilities.md) 为准。

### 14.1 学校官网（`channel=site`）

- `app/hdusite/` 抓杭电官网（全部博达 Webplus，一个适配器通吃）。
- 三层：`channel=site` / `account=部门`（jwc、hq、hdu-news、19 个学院）/
  `source=栏目列表页`（只是抓取入口）。
- 增量：只翻前 1–2 页，连续 5 条已在库即停；不入历史。
- 列表页没有摘要 → 入库时抓正文，截取最多 80 字；纯附件文章用附件名拼一句。
- 封面只认 `/_upload/article/` 下的正文图，并挡文件名像二维码的图。
- `dedupe_key = a<文章id>`（不含栏目号），部门内栏目重叠自动合并。

### 14.2 跨来源聚合（`GET /v1/feed`）

微信和官网混在一条流里，按发布时间倒序。

- 游标不能用单账号的 `feed.seq`，改用 `(published_at, article_key)` 复合游标；
- 非法游标不报错，当从头开始；
- 按博达文章 id 去重（同一篇被多个官网来源发布）；
- **不用标题去重**：不同文章可能同标题。

### 14.3 动态流（`GET /v1/posts`、`GET /v1/posts/{id}`）

- `id` 是文章业务键（= `article_key`）；来源只有 `source_key`，
  **没有 `sender` 对象**——名称/头像去 `GET /v1/accounts` 查。
- 列表和详情均不返回正文；客户端自行抓取正文。
- `stats` 只按渠道计数，不返回分类。

### 14.4 客户端处理边界

- **AI 不在服务端**：`app/ai/` 已删除；分类定义保留为
  [`classification-synthesis.md`](classification-synthesis.md) 供客户端用。
- **deadline 不落库、不显示**：它应该出现在 AI 生成的概括文字里。
- `annotation` / `memory` 表是旧实验残留，已无代码读写。
