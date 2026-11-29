# InfoHelper 项目状态（压缩版）

> 更新：2026-11-29（新增联调测试渠道 `/v1/test/*`；此前 11-28 加的二课说明与运行自检仍在）
> 用途：上下文压缩后的交接文档。新会话**先读这份**，再按需读
> [`known-issues.md`](known-issues.md) → [`responsibilities.md`](responsibilities.md)
> → [`hdusite.md`](hdusite.md)。
>
> 注意：`README.md`、[`architecture.md`](architecture.md) 只写到阶段 4（11/07），
> 微信内化、官网渠道、`/v1/feed`、`/v1/posts` 以本文为准。
> 废弃的 wechrss 系列文档已移到 [`archive/`](archive/)。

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
微信：app/sync（每 60s 本地到期检查）──────► WeRead API（app/wechat 协议层）
官网：app/hdusite（1800s 一轮）────────────► 博达站点（HTTP）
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

`run.py` 的 supervisor 统一管理：微信同步 / 官网抓取 / 本地服务 / 控制台 / natapp / 地址发布。
**没有 wechrss 进程、没有 Scheduler、没有自动补全 worker。**

> 注意节奏：微信**不是**「30 秒轮询」。`run_forever` 每 60 秒只做一次纯本地的
> `next_sync_at <= now` 检查，只有到期的号才发出站请求；每号默认周期 360 分钟。
> 详见 [`account-scheduling.md`](account-scheduling.md)。

## 3. 关键文件

**服务端骨架（阶段 1–4）**

- `run.py`：唯一启动入口（启动时独占 `data/supervisor.lock`，重复启动直接退出）。
- `app/single_instance.py`：上面那把文件锁。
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
- `app/posts.py`：动态流（`/v1/posts`），item 是 `id` + `source_key`（**没有 sender 对象**）。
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

- **身份**：`account_key`（**单列主键**，稳定业务键：微信 `MP_WXS_<bid>`、官网部门 `jwc`）；
  文章用 `article_key = "<account_key>:<dedupe_key>"`（**不含 channel**）。
  **没有自增 id 对外**。
- **抓取控制**：
  - `next_sync_at` 到点尝试一次；NULL = 暂停/不抓。
    **注意：新注册的号 `next_sync_at` 是 NULL，不会自动开始抓**，
    要先手动同步一次或在控制台填「下次抓取」。
  - `sync_interval_minutes`：0 = 继承全局 `[sync].default_interval_minutes`（默认 360）。
  - `quiet_hours`：空 = 继承全局 `[sync].quiet_hours`；支持跨午夜。
  - `last_status`：ok / risk_control / auth_expired / error / **paused**。
  - 全局门闩 `app_meta.risk_pause_until`（epoch 秒）非 0 时整段不探测，人工 `--resume`。
    门闩**不改变任何 `next_sync_at`**，解除后该号仍要等到原定时间。
- `dedupe_key`：微信 = `review_id`（微信读书的内部 ID，不是微信的 mid）；
  官网 = 博达文章 id `a<数字>`（跨栏目稳定）。
- `url`：长链优先，入库前归一化——只保留 `__biz, mid, idx, sn`，
  丢弃 `chksm/scene/from/...` 跟踪参数（缺 `chksm` 时补 `0`，见第 7 节实测）。
- `summary`：微信 = `mpInfo.content`（通常几十字）；官网 = 正文前 80 字（在自然边界断开）。
- `summary_status` / `url_status`：只用于控制台手动补全筛缺，
  **不跑自动补全 worker**。
- 文章**只发 `new`**：抓到就不再更新，所以没有 `updated` / `removed` 事件、没有
  `author/read_num/like_num/last_seen_at/updated_at/body` 这些列。
  **正文不落库**（11/23 已删 `body` 列）：官网正文只用来截摘要和取封面，用完即丢。
  > ⚠️ **历史残留**：库里还有 **251 条 `kind='updated'`** 的事件，
  > 全部产生于 2026-11-06 ~ 11-21（v3 重构之前），之后不再产生。
  > 它们仍会通过 `/v1/articles` 返回，但对应的文章都还在，
  > 客户端按 `article_key` upsert 即可（和 `new` 处理方式完全一样，
  > 不会产生重复条目）。新代码路径永远只写 `new`。

**残留表**（无代码读写，待清理）：`annotation`（0 行）、`memory`（3 行实验数据）。

## 5. `/v1` 接口

全部需要 `X-API-Key`；`/healthz` 除外。错误统一
`{"ok": false, "error": {"code": ..., "message": ...}}`。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/healthz` | 健康检查，返回 `service_id`（**不需要 API key**） |
| POST | `/v1/accounts` | 注册公众号（内化：`book_id` 规范化 / `link` 解析），幂等 |
| GET | `/v1/articles` | 单来源增量：`feed.seq > cursor`；超上界 → `410 cursor_gone` |
| GET | `/v1/articles/latest` | 单来源首次订阅：**最后入库**的 N 篇 + 当前 seq |
| GET | `/v1/feed` | 跨来源聚合：`(sort_key, article_key)` 复合游标 |
| GET | `/v1/posts` | 动态流：`id` + `source_key` |
| GET | `/v1/posts/{article_key}` | 单条动态（不含正文） |
| GET | `/v1/accounts` | **账号清单**：key/kind/name/avatar_url/articles/周期/最近与下次同步 |
| GET | `/v1/sources` | 官网 19 个部门（3 校级 + 16 学院）清单 |
| GET | `/v1/activities` | 二课活动**全集**（`stale` 表示上一轮没抓成功），结束即删 |
| GET | `/v1/activities/{activity_key}` | 单条二课活动（含活动介绍全文） |
| GET | `/v1/test/posts` | **联调专用**：控制台发布的测试文章全集（最多 200 条） |
| GET | `/v1/test/body/{id}` | **联调专用**：测试正文，`text/markdown` 原文 |

item 结构（`/v1/posts`）：

```json
{
  "id": "MP_WXS_3073501248:MP_WXS_..._qKIzz...",
  "source_key": "MP_WXS_3073501248",
  "kind": "article",
  "title": "...", "summary": "...", "cover_url": "...",
  "url": "https://mp.weixin.qq.com/s?__biz=...&mid=...&idx=...&sn=...",
  "url_status": "ready",
  "published_at": "2026-11-06T12:39:24+08:00",
  "cursor": "2026-11-06T12:39:24+08:00|MP_WXS_3073501248:..."
}
```

- 文章只留唯一指向 `id`；来源只有 `source_key`，名称/图标去 `/v1/accounts` 查。
- 没有 `article_id` / `review_id`，也**没有 `sender` 对象**（旧文档的说法已作废）。
- `/v1/articles` 的 item 仍带 `seq`，外层只给 `account_key`。
- `/v1/posts` 列表和详情都不返回正文；正文由客户端抓。
- `/v1/posts` 的 `stats` 是**全库**按渠道计数，不随 `channel`/`account` 参数变化。
- `/v1/feed` 的 `total` 与 `items` **同口径**（都按去重后的行数，2026-11-24 修正，
  此前 `total` 是未去重的原始条数）；去重只在「不传 account」或「传多个」时开启。
- `/v1/activities` 返回全集、不分页、没有游标；`stale=true` 时客户端**不能删**本地数据。

## 6. 当前状态（2026-11-28）

- 数据库（v3，2026-11-28 实测）：**27 account / 886 article / 1137 feed / 45 activity**；
  官网 19 个部门 / 657 篇，微信 8 个号 / 229 篇，二课 22 个未结束活动（2026-11-29 换 token 后重抓）。
  `feed.seq` 原值保留。
- 2026-11-24 清理：删掉 `math`/`phy`/`ice` 三个空 account（0 篇）
  和 `hdu-news` 的 3 条页脚导航（领导信箱/微信公众号/省国防科工办）。
  现在**代码注册表与数据库完全一致**，没有 0 篇文章的 site account。
- 微信内化完成：`app/wechat/` + `app/sync.py`，wechrss 进程/DB/ingest/enrich 全部移除。
- 测试：**418 passed**（2026-11-29）。
- **服务状态（2026-11-28 23:05）**：已按计划重启并部署到 `HEAD`。
  `healthz` 200、控制台 200、natapp `online`（`http://d8be88b8.natappfree.cc`，
  地址未变化，未重新发布）。22:17 那次是手动停机（控制台窗口关闭，
  `code=3221225786` 即 `0xC000013A`）。
- **`-2041` 复核（23:38–23:42，结论已修正）**：
  - 23:02 手动同步第一个号就拿到 `risk_control -2041`，门闩自动重架到 11-29 05:02；
  - 23:38 同一份凭证直接打 `/mp/chapters` **成功**（`errcode=None`）；
  - 23:39 续期成功但**返回同一个 accessToken** → 不是 token 过期；
  - 23:42 `app.sync --once` 跑全部 8 个号 → **全 ok，5 篇新文章**。
  - 结论：`-2041` 是上游**临时拒绝**（会自愈），我们的协议实现与 wechrss 一致；
    真正的差距是 wechrss 有「立即续期」按钮、我们没有，加上门闩必须人工解除，
    于是停摆 4 天。详见 [`known-issues.md`](known-issues.md) 本轮条目。
- **二课**：token 已换新（23:58 用户提供）；`-2041` 复核同日查清——
  上游是 **30 分钟不活动过期 + 滑动续期**，不是「44 分钟固定寿命」；
  同步两轮后 `status=ok`，活动从 62 条（含 40 条早该消失的旧数据）收敛到 **22 条**。
- **微信登录态**：`account_issue=risk_control`；风控门闩 `risk_pause_until`
  停在 **2026-11-24 19:12**（早已过期，但值非 0），**至今未解除** ——
  门闩的语义就是「到期也不自动探测」，这正是本轮加自检要暴露的那类问题。
- **URL 修复**：`normalize_wechat_url` 只去 fragment；长链缺 `chksm` 时补 `chksm=0`
  （实测值不校验：`0`/`deadbeef` 都能打开 3.8 MB 正文；缺失会被 302 到验证页）。
  `tools/repair_urls.py` 回填旧库 23 条 + 补齐 169 条，微信 229 篇现在全部带
  `chksm`。
- **账号头像**：**30 个账号全部有头像**（22 官网 + 8 微信），本地缓存在
  `data/avatars/`，DB/API 只存相对 URL；微信从文章页 `round_head_img` 提取，
  官网从 favicon（19 个学院 + 3 个校级，其他域名 404 时走首页 `<link rel=icon>`）。
- **控制台**（`http://127.0.0.1:8001/`）：总览 / 账号 / 文章 / 抓取与登录 /
  设置 / 请求治理 / 日志 / 测试 / 配置；全局周期与禁止时段在「设置」，
  每号周期/时段/下次抓取在「账号」；说明见
  [`account-scheduling.md`](account-scheduling.md)（控制台 `/docs/...` 可读）。
  2026-11-29 增补：总览「渠道健康」卡片、日志级别/关键字过滤 + 5 秒自动刷新、
  「按小时请求量」图（`/api/requests` 新增 `by_hour`，固定 24 格、空小时补 0）、
  文章页复制链接、≤900px 窄屏适配。
- **客户端契约**：契约文档在 **`AndroidAPP/docs/contracts/content.md`**（不在本仓库）；
  本仓库的 [`android-kmp-terminal-guide.md`](android-kmp-terminal-guide.md) 已于
  2026-11-24 **按真实 API 返回逐字段校对**（`account_key` 扁平化、`article_key` 两段式、
  无 `review_id`/`sender`/`account` 对象、只有 `new`、补了 `/v1/feed` 与 `/v1/posts`）；
  `AndroidAPP` 代码**还没跟着改**。
- **抓取控制（v3）**：账号 `next_sync_at` + `sync_interval_minutes` +
  `quiet_hours`；0/空表示继承全局 `[sync]` 默认（周期 360、时段空）。
  `run_forever` 每 60s 只做本地到期检查，只同步 due 的号；官网走独立 worker。
- **账号错峰（2026-11-29）**：成功一轮后，每个号的 `next_sync_at` 额外加
  `md5(account_key) % 300` 秒的固定偏移，避免 8 个号同一分钟齐发
  （当天三次 `-2041` 后加的）。失败重试路径不加偏移。见
  [`account-scheduling.md`](account-scheduling.md) §3。
- **微信风控（2026-11-23）**：根因分析见
  [`archive/wechat-risk-analysis.md`](archive/wechat-risk-analysis.md)（结论仍成立，
  但对代码现状的描述已过期）。
  - 根因是**调度**：内化早期版本每 30s 全量扫所有号，风控后退避 5s→600s 继续打；
    wechrss 是"每源 6 小时 + 风控后持久停机"。
  - 持久停机门闩 `app_meta.risk_pause_until`（当前到 2026-11-24 03:11），
    后台/控制台/CLI 全部共享；期间不发任何出站请求。
  - 风控暂停 `risk_pause_seconds = 21600`；429 会读 `Retry-After`。
  - 确认上游恢复后，用 `python -m app.sync --resume` 或控制台「解除暂停」。
- **官网渠道的已知数据问题**（2026-11-23 排查）：
  - `hdu-news`（学校办公室）库里只有 3 条，而且是 2017/2024 的导航链接——
    这是 `boda.parse_list` 的**去重时序 bug**：`seen.add(url)` 发生在
    「空标题则跳过」之前，博达列表里每篇通知有 3 个 `<a>` 指向同一 URL，
    第一个是封面图（空标题）先把 URL 占住，真正带标题的 `<a>` 反被当成重复跳过。
    页面实有 13 篇（10 篇是 2026 年），当前只解析出 3 篇。
  - `math` / `phy` / `ice` 三个学院是 0 篇：整站已迁进 WebVPN / 统一身份认证，
    公网只能拿到登录壳页（`math`/`phy` 已重组为「理学院」`cos.hdu.edu.cn`）。
    这不是栏目配错，也不是解析失败。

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
由 `[wechrss].request_interval_seconds` 在**启动时读一次**；配置层强制下限 2.0。
`set_interval` 目前没有任何调用方，`min_interval` 的 setter 是空操作——
**改限速只能改配置再重启 worker**，控制台改不了。

### 短链 vs 长链（实测结论）

- 库里 169 篇微信链接**全是长链**（126–192 字符），56 篇为空。
- 抓了两篇文章页面找短链：两篇返回的是**同一个**短链（页面固定链接），
  不是本文的永久链接 → **短链拿不到，且正则误判风险高**。
- 所以选长链 + 归一化（只留 `__biz/mid/idx/sn`）。短链只在
  `originalId` 是裸 token 时兜底。

## 8. 已知问题与残留

> **完整清单（含原因、证据、修法方向）见 [`known-issues.md`](known-issues.md)。**
> 这里只列摘要。

**2026-11-28 新增（1 项）**：

0. **静默停摆没有出口**：风控门闩 / 二课 token 失效 / worker 卡死都不会主动
   告诉任何人，导致微信停 5 天、二课停 4 天无人知晓。已加 `app/watchdog.py`
   + supervisor 每 5 分钟自检 + 控制台顶部红条，详见 §8.6。

**2026-11-24 已修（7 项）**：

1. `boda.parse_list` 去重时序 bug → `hdu-news` 从 3 条导航垃圾变 19 篇真实通知。
2. `math`/`phy`/`ice` 三个 WebVPN 学院源已移除（19 → 16 学院）。
3. `client/terminal.py` 字段名（`account_key` / `article_key`）+ 8 个测试。
4. 数据库清理（3 个空 account + 3 条页脚导航），代码与数据完全一致。
5. `/v1/feed` `total` 与 `/v1/posts` `stats` 改为与 `items` 同口径。
6. `_write_articles` 不再清零风控门闩（「必须人工确认」现在是真保证）。
7. 三个 worker 换成指数退避重启（`RestartBackoff`，稳定运行 60 秒后清零）。

**仍未处理**：

8. `upsert_account` 冲突时会改 `channel`（潜在，key 空间不重叠，暂无风险）。
9. 配置类型校验会吃掉 `bool`（`port = true` 被当成 1）。
10. 非数字配置抛裸 `ValueError` 而非 `ConfigError`（报错不友好）。
11. 控制台不挂安全中间件（只绑回环时可接受，对外开要加 token）。
12. 控制台头像端点只做正则 + `is_file()`，没有 `resolve()` 父目录校验。
13. `list_site_sources` 的 N+1 子查询、`select_feed_events` 索引利用不上（低）。
14. `unknown_college` 是死代码。

**残留**：

15. `external/wechrss/`（约 153 MB / 2073 文件）仍在，仅作对照；
    `config.toml` 里 `root/python/db/web_app/plugin_entry/integration_token`
    已无运行时作用，可以删。
16. `annotation`（0 行）/ `memory`（3 行）表仍在，无代码读写。
17. `tools/` 下 6 个过程脚本已跑不通（`no such column: a.id` 等）——见 README。
18. 子进程日志（`sync.log` / `hdusite.log` / `admin.log`）是 GBK；`supervisor.log` 是 UTF-8。
19. 微信登录态会失效，需要扫码（`app.sync --login`）。
10. `[wechrss].ingest_interval_seconds`（必填）和 `sync_interval_seconds`
    是**死配置**，没有任何运行时作用。

## 8.5 浏览器控制台（2026-11-23 完成）

- 启动：`python -m app.admin.server` → <http://127.0.0.1:8001/>，只绑回环。
- supervisor 会自动拉起（日志 `logs/admin.log`）。
- 后端 `app/admin/server.py`；前端 `web/index.html` + `app.js` + `style.css`
  （原生 JS、无构建、无 CDN）。
- 页面（8 个）：总览 / 账号 / 文章（全字段 + 单条/批量补全）/
  抓取与登录 / 设置 / 请求治理 / 日志 / 配置。
- 账号页显示：头像、周期（继承/自定义）、禁止时段（继承/自定义）、
  下次抓取、上次状态；可直接改周期和时段。
- 同步是后台任务（`/api/sync/status` 轮询）；风控暂停期所有入口 409。
- **控制台不挂安全中间件**：不写 `request_log`、不限流、不封禁、无鉴权。
  只绑回环时这是可接受的；要对外开必须先加 token。
- `/docs/{文件名}` 只能读 `docs/` 下**单层**的 `.md` 文件
  （`docs/archive/` 里读不到）。

## 8.6 运行自检（2026-11-28）

**要解决的现实问题**：11-24 微信触发风控后写了门闩，门闩语义是「到期也不自动
探测，等人工 `--resume`」。这是对的，但**没有任何提醒** —— worker 每小时醒一次、
看一眼门闩、接着睡，日志里只有安静的心跳。结果是微信静默停了 **5 天**，
直到有人翻日志才发现；同一时期二课 token 也过期了 4 天没人知道。

- 模块：`app/watchdog.py`，只读库、不发请求；
- supervisor：`_watchdog_loop` 每 **5 分钟**跑一次，新问题写 `ERROR`、
  恢复写 `INFO`、同一问题每 6 小时提醒一次；
- 控制台：`GET /api/health` 返回同一个 `issues` 数组，页面顶部显示红条；
- 判断依据（全部来自 `app_meta` + 进程状态）：
  - `risk_pause_until` 非 0 → error（门闩未解除）；
  - `account_issue` 非空 → error；
  - 二课 `erke_last_status` ∈ auth / no_token / error → error，empty → warning；
  - 三渠道的 `*_last_success_at` 超过约 3 个周期 → warning。
- 心跳由 worker 自己写：`wechat_last_success_at`（`sync._mark_result`）、
  `hdusite_last_success_at`（`run_once` 且 `errors==0` 才写）、
  `erke_last_success_at`（`_record` 且 `status=="ok"` 才写）。
  **没有心跳键 = 还没跑过 = 不报警**，避免刚部署就刷红。

## 8.7 联调测试渠道（2026-11-29）

给客户端开发用的假数据源，刻意**和生产数据面完全隔离**：

- `app/testfeed.py` + 表 `test_article`（自增 `seq`，对外 id = `test:<seq>`）；
- `GET /v1/test/posts`（全量、按发布时间倒序）与 `GET /v1/test/body/{id}`
  （`text/markdown` 原文）；
- 控制台「测试」页：标题 + 摘要（可留空自动截第一段）+ Markdown 正文 + 可选发布时间，
  列表可「查看/删除」，另有「清空全部」；
- **不**加 `account` 行、**不**进 `/v1/posts` 的 `stats`、**不**参与 `/v1/feed`；
- 发布即生效（没有定时器）；20 秒是客户端轮询节奏，服务端不关心；
- 删除 = 硬删（重置手段）：删 → 客户端重装 → 重发，**没有删除事件/墓碑**；
- 重发一定是新 id（`seq` 自增不复用）；
- **正文落库**（Markdown），全项目唯一例外；上限 200 条，超了删最旧。

客户端契约见 [`test-channel.md`](test-channel.md)。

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

已完成（2026-11-24）：`parse_list` 去重 bug、3 个空学院源、`client/terminal.py` 字段名、
数据库残留清理、`total`/`stats` 口径、风控门闩、worker 退避、控制台官网周期与日期格式。

仍未做：

1. 客户端（`AndroidAPP`）按本仓库
   [`android-kmp-terminal-guide.md`](android-kmp-terminal-guide.md) 的新契约改代码：
   `id` + `source_key`，本地主键从 `(accountKey, reviewId)` 改为 `articleKey` 单键。
2. 验证通过后删除 `external/wechrss`（约 153 MB）。
3. 剩余低风险项见 [`known-issues.md`](known-issues.md) 第 8 项之后。

## 11. 会话交接（2026-11-24 起，含 11-28）

> 这一节是给"上下文丢了的下一轮"看的。前面各节是常驻事实，这节只记**本轮做了什么、
> 当前停在哪、下一步该干什么**。

### 12.1 仓库状态

- 分支 `main`，工作区干净（本轮提交见 `git log`）。
- 本会话的提交（从旧到新）：

| 提交 | 内容 |
|---|---|
| `d0e5203` | 官网漏源修复（parse_list 去重时序）、风控门闩不再被清零、计数口径统一、worker 指数退避、client/terminal 字段名 |
| `2da08d5` | 清掉误提交的临时文件 |
| `c3459d6` | 控制台：官网周期可调（app_meta + 热加载）、日期格式、微信「暂停」语义 |
| `685aff7` | 按真实 API 返回校对客户端契约与相关文档 |
| `0d14170` | 补齐会话交接（仓库状态 / 坑位 / 二课待决策 / 子 agent 规则） |
| 本轮 | 二课（erke）渠道：`activity` 表 + `/v1/activities` + worker + 控制台 |

- 测试 **354 passed**。
- 服务在跑（supervisor + **7 个子进程**：sync / hdusite / erke / server / admin / natapp），
  `healthz` 200，公网地址 `http://j33634bb.natappfree.cc`。
- `/v1/activities` 已实测：37 条，`stale=false`。

### 12.2 本轮踩到 / 修掉的坑（细节见 known-issues.md）

1. **`boda.parse_list` 去重时序**：`seen.add(url)` 在判空标题之前，被封面图空锚点抢占；
   顺带发现 `hdu-news` 模板把标题截断成 `...`，完整标题只在 `title` 属性里。
2. **官网账号周期是死配置**：后端接受并写库，但 `hdusite` worker 根本不读。
   已改成 `app_meta` 全局设置 + 每轮重读（30 秒分段，改短会提前醒）。
3. **微信「下次抓取」留空 = 暂停**：前端发 `null`，后端解读成清空排期，
   导致只改周期也会让号永不抓。已改成留空=保持、要停必须勾「暂停」。
4. **`/v1/feed` 的 total 与 items 口径不一致**：已统一到 `_candidate_sql`。
5. **`_write_articles` 无条件清风控门闩**：真实触发路径是并发（两个独立同步入口）。
6. **日期显示**：`toLocaleString()` 跟随 locale → 固定 `YYYY-MM-DD HH:MM`。
7. **文档大面积滞后**：`android-kmp-terminal-guide.md` 停留在 v3 之前
   （缺 `/v1/feed`、`/v1/posts`、`/v1/sources`，有 `review_id`/`sender`/wechrss 错误码）。

### 12.3 二课（erke）渠道 —— **已实现**

用户要「二课活动（报名中/进行中）」。上一轮只做了调查，本轮落地。

**上游链路**（已实测）：

| 项 | 值 |
|---|---|
| 后端 | `https://erke.hdu.edu.cn/prod-api`（RuoYi） |
| 列表 | `POST /prod-api/wechat/activityList?pageSize=100&pageNum=1` |
| 请求体 | `{"activityStatuses":[8,9,10,11,12],"activityContentArray":[],"hostName":""}` |
| 鉴权 | `Authorization: Bearer <token>`；无 token 302 到 CAS |
| 返回 | `{"code":200,"total":37,"rows":[...]}`，**列表里就带 `txt` 全文和 `postId` 海报** |
| token | 网页端 `localStorage.token`（= `Admin-Token`），JWT 无 `exp`；30 分钟不活动过期 + 滑动续期（11-29 复核） |

**关键字段**：`activityId`（19 位 nanoid，不是数字）、`activityName`、`txt`（活动介绍）、
`postId`（海报完整 OSS URL）、`activityStartTime/EndTime`、`applyEndTime`、
`applyCount`（名额）、`totalCount`（**已报名**）、`createdTime`、`activityStatus`。

**隐私边界**：上游实体带 `adminPhone` / `person` / `personPhone` / `createdBy` /
`auditor1..3`。它们进 `raw_json` 留档，**不进对外接口**。

**设计决定**（和上一轮的差异已标注）：

| 项 | 决定 | 理由 |
|---|---|---|
| 状态集合 | `[8,9,10,11,12]` | 官方 H5 自己用 `[5,8,9,10,11,12]`；我们去掉 5（已完结）。**必须含 9**，否则活动会在 8→9 时消失、9→10 时重现 |
| 对外形状 | `GET /v1/activities` **返回全集**，客户端按 key 比对 | 不分页、不带 `since`、不做墓碑/版本号 |
| 删除 | 本轮没出现就删，**不宽限** | 用户明确要求 |
| 安全阀 | 0 条 / 条数骤降过半 → **只增改不删** | 「抓不到」≠「都没有」，否则一次失败清空整库 |
| 存储 | 新表 `activity`，硬删 | 活动字段和 `article` 对不上；不进 feed |
| token | `app_meta.erke_token` + 控制台输入，**不回显** | 存密码违反项目边界；config 要重启 |
| 周期 | 默认 1200 秒，控制台可调（下限 300） | 报名窗口比资讯时效性强 |

**已实现物**：`app/erke/{client,store,ingest,cli}.py`、`activity` 表、
`/v1/activities` + `/v1/activities/{key}`、控制台「设置 → 二课活动」、
supervisor 第 7 个子进程（`logs/erke.log`）、`[erke]` 配置段。

**未做**：客户端（Android）尚未接这个接口；海报只下发 URL，没有转存本地。

### 12.4 本轮（2026-11-28）

**做了什么**：只有一件事 —— 加运行自检，让「渠道静默停摆」自己冒出来。

| 改动 | 文件 |
|---|---|
| 新模块：问题判定 + 去重追踪 | `app/watchdog.py` |
| supervisor 每 5 分钟检查、分级写日志 | `app/supervisor.py` |
| 三个 worker 写「最近成功时间」心跳 | `app/sync.py` / `app/hdusite/ingest.py` / `app/erke/ingest.py` |
| `/api/health` 带 `issues`；页面顶部红条 | `app/admin/server.py` / `web/*` |
| 26 个用例（判定 / 去重 / 心跳 / 接口 / 循环） | `tests/test_watchdog.py` |
| 「立即续期」入口（控制台按钮 + `--refresh` + 接口） | `app/sync.py` / `app/admin/server.py` / `web/*` |
| 5 个用例（续期写回 / token 未变 / 失败透传 / 接口成功 / 502） | `tests/test_sync.py` / `tests/test_admin.py` |
| 文档：README 补二课与自检、修数字；本节 | `README.md` / 本文件 |

**顺带修掉**：`run_forever` 在门闩期间从 `sleep(3600)` 改成 `sleep(60)`。
实测踩到：重启后立刻解除门闩，worker 却因为启动那一眼看门闩还在而睡满一小时，
点了「解除暂停」等于没反应。现在最多一分钟就接上。

**为什么先做这个**：观察到的三个渠道状态是「官网正常、微信停 5 天、
二课停 4 天」——都不是代码 bug，而是**没有出口告诉人**。补自检比修任何
单点更划算。

**当时没做、留给人决定的**：是否重启服务、是否解除风控门闩（会真的打微信
上游，可能还要重新扫码）、是否更新二课 token。这三件都涉及外部状态，
不适合由 agent 自行触发。

### 12.5 协作方式（子 agent）

用户会派子 agent（如 `api-dev`）干活，完成后由 `lead` review 再合并：

- 子 agent 从 `main` 切 `feature/*` 分支，**不直接提交 main**，不 `git push`
- 铁律：不重启服务、不写 `data/info.db`、不动 `config.toml`、不用 `Set-Content` 写文件
- 合并前 lead 必须自己跑一遍 `pytest -q` 并看 `git diff`
- 教训：子 agent 自报"工作区干净"不一定准（本轮它留了两个逆向脚本和一个
  0 字节 `data/infohelper.db`），**合并前自己 `git status` 核一遍**

## 12. 安全边界（演示项目）

- 只暴露 FastAPI（经 natapp）；外部服务只绑 `127.0.0.1`。
- 服务 API 用 `X-API-Key`；控制台只绑回环、不经过 natapp。
- 请求日志只记 IP/方法/路径/状态/耗时/account；不记 key、请求体、响应体。
- 限流和封禁在 FastAPI 中间件；回环地址永不封禁。
- 不抓微信正文；官网正文只用于截摘要，不落库
  （**唯一例外**：`/v1/test/*` 的测试正文，见 §8.7）。
- 微信读书接口慢速（默认 2s/请求），遇 401/429/风控暂停，不自动重试、不换号。
- 演示项目：密钥硬编码可接受；泄露则整体换 token/口令/地址并重新发包。
