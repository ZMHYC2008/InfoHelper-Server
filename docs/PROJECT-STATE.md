# InfoHelper 项目状态（压缩版）

> 更新：2026-11-23（微信抓取内化）
> 用途：上下文压缩后的交接文档。新会话**先读这份**，再按需读
> [`responsibilities.md`](responsibilities.md) → [`architecture-correction.md`](architecture-correction.md) → [`hdusite.md`](hdusite.md)。
>
> 注意：`README.md`、[`architecture.md`](architecture.md) 只写到阶段 4（11/07），
> 微信内化、官网渠道、`/v1/feed`、`/v1/posts` 以本文为准。

## 1. 目标与分层

**服务端是"货源"，客户端是"大脑"。**

用户原话：

> 「AI 是用户在用，我们只是提供文章来源与告知。用户那边定时获取了完整文章
> 转化成存储形式之后，给 AI 分析得到简要的、适合用户读的大致概括并进行分类等操作。」

| 职责 | 归属 |
|---|---|
| 抓公众号列表（微信读书协议）、抓官网列表（博达） | 服务端 |
| 结构化存储（`account` / `article` / `feed`） | 服务端 |
| 提供 API：文章 / 正文 / 来源清单 | 服务端 |
| 定时拉取、本地存储、解析正文 | 客户端（Android KMP） |
| AI 概括、五类分类、记忆、写日历 | **客户端**（用户自己的 DeepSeek key） |

服务端**不做**：AI 分析、分类、记忆、存 deadline、渲染 HTML、数字杭电、就业网。

## 2. 链路

```text
微信：app/sync（30s）──────► WeRead API（app/wechat 协议层）
                              │
官网：app/hdusite（30min）──► 博达站点（HTTP）
                              │
                              ▼
               本地 SQLite data/info.db
               (account / article / feed / app_meta)
                              │
                              ▼
       FastAPI (127.0.0.1:80) ──► natapp Web 隧道 ──► 公网
                              ▲
                              │ 客户端 /v1
Gitee 公告栏 endpoint.json（AES-256-GCM，只放 api_base）
```

`run.py` 的 supervisor 统一管理：微信同步 / 官网抓取 / 本地服务 / natapp / 地址发布。
**没有 wechrss 进程、没有 Scheduler、没有自动补全 worker。**

## 3. 关键文件

**服务端骨架（阶段 1–4）**

- `run.py`：唯一启动入口。
- `app/config.py`：TOML 配置（`[server] [natapp] [gitee] [wechrss] [seal] [client] [security] [site] [paths] [hdusite]`）。
- `app/supervisor.py`：进程编排、natapp 解析、公网校验、Gitee 发布。
- `app/natapp_parser.py` / `app/publisher.py` / `app/crypto.py` / `app/state.py`。
- `app/health.py` / `app/server.py`：FastAPI 应用与只启动 HTTP。
- `app/security.py`：请求日志、按 IP 限流、401 过多临时封禁。

**微信内化（2026-11-23，替代 wechrss）**

- `app/wechat/`：只做"和微信读书说话"，不碰数据库、不依赖 Flask。
  - `models.py`：`Article` / `WeReadCredentials` / `ArticleIdentity` / 常量。
  - `errors.py`：`FetcherError` / `AuthExpiredError` / `RiskControlError` 等。
  - `limiter.py`：`PolicyLimiter`（可调控速，默认 2s，只由配置/控制台改）。
  - `identity.py`：链接 → 公众号 ID（长链零网络；无 Playwright 兜底）。
  - `client.py`：`/mp/chapters` 文章列表、`/review/single` 元信息、URL 归一化。
  - `auth.py`：二维码登录（`LoginManager`）、续期、`CredentialStore`。
- `app/sync.py`：业务层，抓取 → `info.db`。只发 `new`，不更新。
  - `--once` / `--loop` / `--book <id>` / `--login`。

**官网渠道（11/22）**

- `app/hdusite/`：`boda.py`（博达适配）、`ingest.py`（抓取入库）、`sources.py`（部门/栏目）、`cli.py`。
- `app/feed.py`：跨来源聚合（`/v1/feed`），复合游标、跨来源去重。
- `app/posts.py`：动态流（`/v1/posts`），结构化 sender。
- `app/api.py`：所有 `/v1` 路由。

**工具与示例**

- `client/resolver.py` / `client/terminal.py`：示例客户端。
- `tools/request_stats.py`：请求统计/封禁 CLI。
- `tools/fetch_avatars.py`：一次性抓账号头像（微信 + 官网 favicon），
  存 `data/avatars/`，更新 `account.avatar_url`。
- `tools/build_endpoint.py` / `seal.py` / `unseal.py`：地址加密。
- `tools/check_*.py`、`tools/e2e_*.py`：过程脚本，会过期。

## 4. 数据模型（`data/info.db`）

```sql
account(account_key TEXT PRIMARY KEY, channel, display_name, kind, avatar_url,
        sync_interval_minutes, quiet_hours, next_sync_at, last_synced_at,
        last_status, created_at)

article(article_key TEXT PRIMARY KEY,   -- "<account_key>:<dedupe_key>"
        account_key, dedupe_key,
        url, url_status, title, summary, summary_status, cover_url,
        published_at, first_seen_at,
        UNIQUE(account_key, dedupe_key))

feed(seq INTEGER PRIMARY KEY AUTOINCREMENT, article_key, kind, created_at)

app_meta(key TEXT PRIMARY KEY, value TEXT)   -- account_issue / risk_pause_until

request_log(...) / ip_ban(...)               -- 阶段 4，不变
```

- **身份**：`account_key`（稳定业务键：微信 `MP_WXS_<bid>`、官网部门 `jwc`）；
  文章用 `article_key`。**没有自增 id 对外**。
- **抓取控制**：
  - `next_sync_at` 到点尝试一次；NULL = 暂停/不抓。
  - `sync_interval_minutes`：0 = 继承全局 `[sync].default_interval_minutes`（默认 360）。
  - `quiet_hours`：空 = 继承全局 `[sync].quiet_hours`；支持跨午夜。
  - `last_status`：ok / risk_control / auth_expired / error。
  - 全局门闩 `app_meta.risk_pause_until` 非 0 时整段不探测，人工 `--resume`。
- `dedupe_key`：微信 = `review_id`（微信读书的内部 ID，不是微信的 mid）；
  官网 = 博达文章 id `a<数字>`（跨栏目稳定）。
- `url`：长链优先，入库前归一化——只保留 `__biz, mid, idx, sn`，
  丢弃 `chksm/scene/from/...` 跟踪参数。短链拿不到（见第 7 节实测）。
- `summary`：微信 = `mpInfo.content`（通常几十字）；官网 = 正文前 80 字。
- `summary_status` / `url_status`：只用于控制台手动补全筛缺，
  **不跑自动补全 worker**。
- 文章**只发 `new`**：抓到就不再更新，所以没有 `updated` 事件、没有
  `author/read_num/like_num/last_seen_at/updated_at/body` 这些列。

**残留表**（无代码读写，待清理）：`annotation`、`memory`（AI 放服务端时的实验数据）。

## 5. `/v1` 接口

全部需要 `X-API-Key`；`/healthz` 除外。错误统一
`{"ok": false, "error": {"code": ..., "message": ...}}`。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/healthz` | 健康检查，返回 `service_id` |
| POST | `/v1/accounts` | 注册公众号（内化：`book_id` 规范化 / `link` 解析），幂等 |
| GET | `/v1/articles` | 单来源增量：`feed.seq > cursor` |
| GET | `/v1/articles/latest` | 单来源首次订阅：最新 N 篇 + 当前 seq |
| GET | `/v1/feed` | 跨来源聚合：`(published_at, article_key)` 复合游标 |
| GET | `/v1/posts` | 动态流：`id` + `source` |
| GET | `/v1/posts/{article_key}` | 单条动态（不含正文） |
| GET | `/v1/accounts` | **账号清单**：key/kind/name/avatar_url/articles/周期/最近与下次同步 |
| GET | `/v1/sources` | 官网 3 个校级部门 + 19 个学院 |

item 结构（`/v1/posts`）：

```json
{
  "id": "MP_WXS_3073501248:MP_WXS_..._qKIzz...",
  "source_key": "MP_WXS_3073501248",
  "kind": "article",
  "title": "...", "summary": "...", "cover_url": "...",
  "url": "https://mp.weixin.qq.com/s?__biz=...&mid=...&idx=...&sn=...",
  "published_at": "2026-11-06T12:39:24+08:00",
  "cursor": "2026-11-06T12:39:24+08:00|MP_WXS_3073501248:..."
}
```

- 文章只留唯一指向 `id`；来源只有 `source_key`，名称/图标去 `/v1/accounts` 查。
- 没有 `article_id` / `review_id`。
- `/v1/articles` 的 item 仍带 `seq`，外层只给 `account_key`。
- `/v1/posts` 列表不返回正文；正文由客户端抓。

## 6. 当前状态（2026-11-23 22:40）

- 数据库（v3）：**30 account / 859 article / 1110 feed**；官网 630（含全部 19 个学院 +
  3 个校级部门，25 个来源），微信 229。`feed.seq` 原值保留。
- 微信内化完成：`app/wechat/` + `app/sync.py`，wechrss 进程/DB/ingest/enrich 全部移除。
- 测试：**285 passed**。
- **服务在跑**：supervisor 于 22:22:29 重启（最新代码），
  `http://127.0.0.1/healthz` 与 `http://127.0.0.1:8001/` 均 200，
  natapp `http://j33634bb.natappfree.cc` 在线。
- **微信登录态已恢复**（用户扫码）；风控门闩仍暂停到 2026-11-24 03:11，
  期间同步/补全都 409，确认恢复后 `--resume` 或控制台解除。
- **URL 修复**：`normalize_wechat_url` 只去 fragment，保留 `chksm` 等参数
  （删参数会让微信返回“参数错误/JS 挑战页”，实测原始 4 MB 正文 vs 归一化 18 KB）。
  `tools/repair_urls.py` 从 wechrss 旧库回填 23 条；微信 229 篇里目前 13 篇带
  `chksm`，其余旧 URL 旧库没有原始值，等恢复后用 `review_single` 重抓。
- **账号头像**：官网 3 个已抓（`data/avatars/site_*.png|ico`）；微信 8 个
  走文章页方案，当前全部 `blocked`（重定向 `wappoc_appmsgcaptcha`），
  恢复后重跑 `python tools/fetch_avatars.py --wechat`。
- **控制台**（`http://127.0.0.1:8001/`）：总览 / 账号 / 文章 / 抓取与登录 /
  设置 / 请求治理 / 日志 / 配置；全局周期与禁止时段在「设置」，
  每号周期/时段/下次抓取在「账号」；说明见
  [`account-scheduling.md`](account-scheduling.md)（控制台 `/docs/...` 可读）。
- **客户端契约在服务端**：`docs/android-kmp-terminal-guide.md` 已更新到
  `id` + `source_key` + `GET /v1/accounts`；`AndroidAPP` 仓库没有动。
- **抓取控制（v3）**：账号 `next_sync_at` + `sync_interval_minutes` +
  `quiet_hours`；0/空表示继承全局 `[sync]` 默认（周期 360、时段空）。
  `run_forever` 每 60s 只做本地到期检查，只同步 due 的号；官网走独立 worker。
- **微信风控（2026-11-23）**：完整分析见 [`wechat-risk-analysis.md`](wechat-risk-analysis.md)。
  - 根因是**调度**：原来每 30s 全量扫所有号，风控后退避 5s→600s 继续打；
    wechrss 是"每源 6 小时 + 风控后持久停机"。
  - 持久停机门闩 `app_meta.risk_pause_until`（当前到 2026-11-24 03:11），
    后台/控制台/CLI 全部共享；期间不发任何出站请求。
  - 风控暂停 `risk_pause_seconds = 21600`；429 会读 `Retry-After`。
  - 确认上游恢复后，用 `python -m app.sync --resume` 或控制台「解除暂停」。

## 7. 微信内化：为什么、怎么做的

### 为什么

wechrss 4.2.0 是完整 Flask 应用（Web UI + Scheduler + RSS/webhook/OPML/过滤/备份）。
我们只需要 4 个能力：链接→公众号 ID、book_id→文章列表、review_id→元信息、登录维持。

### 代码来源

从 `external/wechrss` 的 `wechat_mp_fetcher.py`、`weread_auth.py`、
`article_identity.py`、`service.CredentialStore` 提炼到 `app/wechat/`；
去掉了 Playwright 兜底、RSS、webhook、OPML、过滤、备份、Scheduler、Flask。

`external/wechrss` 暂时保留作对照，验证通过后可删。

### 限速

`PolicyLimiter` 保留"最小间隔串行"的能力，默认 2 秒（防封号），
由 `[wechrss].request_interval_seconds` 配置；`min_interval` 的自动抬升被忽略。

### 短链 vs 长链（实测结论）

- 库里 169 篇微信链接**全是长链**（126–192 字符），56 篇为空。
- 抓了两篇文章页面找短链：两篇返回的是**同一个**短链（页面固定链接），
  不是本文的永久链接 → **短链拿不到，且正则误判风险高**。
- 所以选长链 + 归一化（只留 `__biz/mid/idx/sn`）。短链只在
  `originalId` 是裸 token 时兜底。

## 8. 已知问题与残留

1. `external/wechrss/`（含 `.venv`/`data`）仍在，仅作对照；`config.toml` 里
   `root/python/db/web_app/plugin_entry` 字段已无运行时作用，待清理。
2. `annotation` / `memory` 表仍在（3 行实验数据），无代码读写。
3. `tools/e2e_posts.py` 等过程脚本会因字段变化过期，以本文/数据库为准。
4. 子进程日志（`sync.log` / `hdusite.log`）仍是 GBK；`supervisor.log` 是 UTF-8。
5. 微信登录态失效，需要扫码（`app.sync --login`）。

## 8.5 浏览器控制台（2026-11-23 完成）

- 启动：`python -m app.admin.server` → <http://127.0.0.1:8001/>，只绑回环。
- supervisor 会自动拉起（日志 `logs/admin.log`）。
- 后端 `app/admin/server.py`；前端 `web/index.html` + `app.js` + `style.css`
  （原生 JS、无构建、无 CDN）。
- 页面：总览 / 文章（全字段 + 单条/批量补全）/ 账号 / 抓取与扫码登录 /
  请求治理 / 日志 / 配置。
- 账号页显示：头像、周期（继承/自定义）、禁止时段（继承/自定义）、
  下次抓取、上次状态；可直接改周期和时段。
- 同步是后台任务（`/api/sync/status` 轮询）；风控暂停期所有入口 409。

## 9. 常用命令

```powershell
.\.venv\Scripts\python run.py                    # 完整启动（含控制台）
.\.venv\Scripts\python -m app.server             # 只启动 HTTP
.\.venv\Scripts\python -m app.admin.server       # 只启动控制台（8001）
.\.venv\Scripts\python -m app.sync --login       # 扫码登录（二维码 → data/login-qr.png）
.\.venv\Scripts\python -m app.sync --resume      # 确认上游恢复后解除风控暂停
.\.venv\Scripts\python -m app.sync --once        # 同步所有微信账号
.\.venv\Scripts\python -m app.sync --once --book MP_WXS_3073501248
.\.venv\Scripts\python -m app.sync --backfill 5 --book MP_WXS_3073501248
.\.venv\Scripts\python -m app.hdusite.cli --once # 官网抓取
.\.venv\Scripts\python -m pytest -q
.\.venv\Scripts\python tools\request_stats.py stats --hours 24
```

## 10. 下一步

1. 控制台浏览器验收（总览/文章/补全/登录/同步/请求/日志；后台同步与隧道卡片）。
2. 客户端按 `docs/contracts/content.md` 的新契约改代码：`id` + `source`，
   本地主键从 `(accountKey, reviewId)` 改为 `id`（文档已更新，代码待改）。
3. 验证通过后删除 `external/wechrss`（配置已瘦身，只剩 4 个字段）。

## 11. 安全边界（演示项目）

- 只暴露 FastAPI（经 natapp）；外部服务只绑 `127.0.0.1`。
- 服务 API 用 `X-API-Key`；控制台只绑回环、不经过 natapp。
- 请求日志只记 IP/方法/路径/状态/耗时/account；不记 key、请求体、响应体。
- 限流和封禁在 FastAPI 中间件；回环地址永不封禁。
- 不抓微信正文；官网正文只用于截摘要，不落库。
- 微信读书接口慢速（默认 2s/请求），遇 401/429/风控暂停，不自动重试、不换号。
- 演示项目：密钥硬编码可接受；泄露则整体换 token/口令/地址并重新发包。
