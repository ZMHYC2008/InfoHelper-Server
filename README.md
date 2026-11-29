# InfoHelper 本地服务端

通过 natapp 把本地服务暴露到公网；natapp 免费地址变化时，自动把新地址加密后更新到 Gitee 公告栏。终端客户端先读 Gitee 解密出地址，再访问本地服务。

## 当前状态

- 阶段 0：设计定稿。
- 阶段 1：已完成并验证
  - 配置加载、`service_id` 持久化、`/healthz`
  - AES-256-GCM 加密信封
  - natapp 状态行解析（真实日志格式）
  - 发布器：本地文件 / Gitee（真实仓库发布已打通）
  - supervisor：启动服务 + natapp，校验公网地址，发布；重启时地址没变会跳过重复提交
  - 示例客户端：读 Gitee → 解密 → 校验 → 请求
- 阶段 2：已完成并验证（**已重构，见阶段 6**）
  - 本地 SQLite（`account` / `article` / `feed`）；微信抓取原经 wechrss 中转
- 阶段 3：已完成并验证
  - `POST /v1/accounts`：注册公众号（幂等，**直接写本地库**）
  - `GET /v1/articles`：按 `feed.seq` 增量拉取
  - `GET /v1/articles/latest`：首次订阅，取 **最后入库**的 N 篇 + 游标
  - `X-API-Key` 鉴权、统一错误 JSON
  - 示例终端 `client/terminal.py`
- 阶段 4：已完成并验证
  - 请求日志（`request_log`）
  - 按 IP 限流：除 `/`、`/healthz` 外所有请求共用一个 **120 次/分钟** 桶；
    `POST /v1/accounts` 单独 **10 次/分钟**
  - 10 分钟内 20 次 401 → 临时封禁 1 小时（回环地址不封）
  - 本机统计/封禁 CLI `tools/request_stats.py`
- 阶段 5（2026-11-22）：学校官网渠道 + 跨来源聚合
  - `channel="site"`：杭电官网（博达 CMS）统一适配，`account` = 部门
  - 增量抓取（连续 5 条已存在即停，最多翻 2 页），入库时抓正文、截摘要（80 字）、取封面
  - `GET /v1/feed`：跨来源聚合，`(published_at, article_key)` 复合游标
  - `GET /v1/posts` / `/v1/posts/{article_key}`：动态流（列表和详情都不含正文）
  - `GET /v1/sources` / `GET /v1/accounts`：19 个部门（3 校级 + 16 学院）
  - 方向纠正：AI 概括/分类/记忆移到客户端（用户自己的 key），
    服务端不再存 deadline / 不产生 annotation
- 阶段 6（2026-11-23）：微信抓取内化
  - 删除 wechrss 进程 / `wechat_mp.db` / ingest / enrich
  - `app/wechat/` 直接调微信读书接口；`app/sync.py` 写 `info.db`
  - 身份统一：`article_key` 替代自增 id；对外字段是 `id` + `source_key`
  - 文章只发 `new`，抓到不再更新；摘要/封面改为控制台手动补全
- 阶段 7（2026-11-23）：浏览器控制台 + 抓取调度 v3
  - `app/admin/` + `web/`：本机控制台（8001，只绑回环）
  - 每号 `next_sync_at` / `sync_interval_minutes` / `quiet_hours` 调度
  - 风控持久停机门闩 `app_meta.risk_pause_until`
- 阶段 8（2026-11-24）：二课活动渠道（`channel=erke`）
  - `app/erke/`：抓 `erke.hdu.edu.cn` 的「未结束」活动（状态 8/9/10/11/12）
  - 新表 `activity`、`GET /v1/activities`（**返回全集**，结束即删）
  - token 存 `app_meta.erke_token`，控制台「设置 → 二课活动」粘贴，不回显
  - supervisor 第 7 个子进程（`logs/erke.log`，默认 20 分钟一轮）
  - 详见 [`docs/erke.md`](docs/erke.md)
- 阶段 9（2026-11-28）：运行自检
  - `app/watchdog.py`：从库里已有状态算出「哪个渠道悄无声息地停了」
  - supervisor **每 5 分钟**检查一次，新问题 `ERROR`、恢复 `INFO`、6 小时提醒一次
  - 控制台顶部红条（`/api/health`），不用再翻日志才发现停摆
  - 起因：11-24 的风控门闩让微信静默停了 5 天，全程没有任何提示
- 收尾状态
  - 核心功能完成；Windows 自启、自动备份按你的要求不做
  - 安卓 KMP 见 `E:\my_project\InfoHelper\AndroidAPP`
- 个人网站：natapp 根路径 `/` 直接展示 `config.toml [site].index` 指向的 HTML
  （当前是 `E:\my_project\InfoHelper\local-server\website\index.html`）

**抓取节奏**（不是「30 秒轮询」）：微信 worker 每 **60 秒**只做一次**本地**到期检查，
到点的号才发出站请求；每个号的默认周期是 **360 分钟**
（`[sync].default_interval_minutes`）。成功一轮后每号会在 **0~5 分钟**内错峰
（按账号固定偏移），避免 8 个号同一分钟齐发。详见
[`docs/account-scheduling.md`](docs/account-scheduling.md)。

账号状态：微信侧登录失效/风控会写进 `app_meta.account_issue` 和
`app_meta.risk_pause_until`（epoch 秒）；重新登录用
`python -m app.sync --login`（二维码存 `data/login-qr.png`），
风控恢复用 `python -m app.sync --resume`。

## 接口

所有 `/v1/*` 请求都要带 `X-API-Key`（值见 `config.toml [client].api_key`）。

### 注册公众号

```powershell
curl -X POST http://127.0.0.1/v1/accounts `
  -H "X-API-Key: <key>" `
  -H "Content-Type: application/json" `
  -d '{"link": "https://mp.weixin.qq.com/s/..."}'
```

也可以传 `book_id`（`MP_WXS_...`）和可选的 `name`。
已注册的号重复调用返回 `status="exists"`，不会报错。

> **注意**：新注册的号**不会自动开始抓取**——它的 `next_sync_at` 为 NULL，
> 而调度只捞 `next_sync_at` 非空且已到期的号。加完之后要在控制台「抓取与登录」
> 手动同步一次，或在「账号」页给它填一个「下次抓取」时间。

### 首次订阅：最后入库的 N 篇

```powershell
curl "http://127.0.0.1/v1/articles/latest?account=MP_WXS_123&limit=10" `
  -H "X-API-Key: <key>"
```

返回 `items`（按 `seq` 升序）、`cursor`（当前最大游标）、`has_older`、`latest_ingested_at`。
`account` 可以填 `account_key`，也可以填公众号名称（重名时会返回 409）。

> 这里的「最新」是**最后入库**，不是发布时间最新。历史补抓（`--backfill`）进来的老文章
> 会拿到更大的 `seq`，于是排在前面。按发布时间排序请用 `/v1/feed` 或 `/v1/posts`。

### 增量拉取

```powershell
curl "http://127.0.0.1/v1/articles?account=MP_WXS_123&cursor=1234&limit=10" `
  -H "X-API-Key: <key>"
```

返回 `feed.seq > cursor` 的事件，按 `seq` 升序；`next_cursor` 用于下次请求，
`has_more` 表示还有下一页。**新代码只产生 `new`**；补全摘要/封面不产生任何事件。
游标超过当前最大 `seq` 时返回 `410 cursor_gone`。

> 库里还留有 251 条 **`kind='updated'`** 的历史事件（11-06 ~ 11-21，v3 重构前产生的）。
> 它们仍会出现在响应里，但对应文章都还在，按 `article_key` upsert 即可，
> 与 `new` 的处理方式完全一样。

### 跨来源聚合：`/v1/feed`

```powershell
curl "http://127.0.0.1/v1/feed?channel=site&limit=20" -H "X-API-Key: <key>"
curl "http://127.0.0.1/v1/feed?account=jwc,hq&cursor=<next_cursor>" -H "X-API-Key: <key>"
```

微信和官网（`channel=site`）混在同一条流里，按发布时间倒序。

- 游标是 `"<sort_key>|<article_key>"`，`sort_key` 是 `COALESCE(published_at, first_seen_at)`
  （跨来源无法用单账号的 `feed.seq`）；`article_key` 里含冒号（如 `jwc:a303037`），
  解析用「最后一个 `|` 切开」，客户端**不要**按纯数字 id 实现；
- 非法游标不报错，当从头开始；
- 按博达文章 id（`a<数字>`）跨栏目/跨来源去重，保留最新的那条；
- 去重**只在未指定 `account` 或指定多个账号时开启**；只传一个账号时不去重；
- `total` 与 `items` **同口径**：两者都按去重后的行数算，
  所以"逐页翻完的条数 == `total`"（2026-11-24 修正；此前 `total` 是未去重的原始条数）。

### 动态流：`/v1/posts`

主界面用的接口：

```powershell
curl "http://127.0.0.1/v1/posts?limit=20" -H "X-API-Key: <key>"
curl "http://127.0.0.1/v1/posts/MP_WXS_123:MP_WXS_123_xxx" -H "X-API-Key: <key>"
```

- item 字段：`id`（= `article_key`）/ `source_key` / `kind`（固定 `article`）/
  `title` / `summary` / `cover_url` / `url` / `url_status` / `published_at` / `cursor`；
  **没有** `sender` 对象，来源名和头像去 `/v1/accounts` 查；
- 列表和详情都**不返回正文**，正文由客户端抓取；
- `stats` 是**全库**按渠道计数（`total` + `by_channel`），不随 `channel`/`account`
  参数变化——别把 `stats` 当作当前筛选结果的统计；要当前筛选条数看 `count`；
- `stats.total` 与 `/v1/posts` 的实际去重条数一致（`by_channel` 之和 == `total`）；
- 分类、概括、记忆都在客户端做。

### 账号清单：`/v1/accounts`

客户端渲染"有哪些账号、叫什么、图标、同步周期"用：

```powershell
curl "http://127.0.0.1/v1/accounts" -H "X-API-Key: <key>"
```

返回 `account_key / channel / kind / name / avatar_url / articles /
sync_interval_minutes / next_sync_at / last_synced_at / last_status`。
`kind` 为空时按渠道兜底成「公众号」或「部门」。
`avatar_url` 是相对路径（如 `/avatars/wechat_MP_WXS_123.png`），拼 `api_base` 即可。
`last_status` 取值：`ok` / `auth_expired` / `risk_control` / `error` / `paused`。

### 来源清单：`/v1/sources`

```powershell
curl "http://127.0.0.1/v1/sources?channel=site" -H "X-API-Key: <key>"
```

返回 `items`（19 个部门 = 3 个校级 + 16 个学院，各带 `articles` 数）、
`colleges`（16 个学院名）、`defaults`（3 个校级部门的 `account_key`）。
该接口**没有** `college` 参数；学院名合法性只在配置文件加载阶段校验，
写错会在启动时报 `ConfigError`，不会走 API 的 `unknown_college`。

### 二课活动：`/v1/activities`

```powershell
curl "http://127.0.0.1/v1/activities" -H "X-API-Key: <key>"
curl "http://127.0.0.1/v1/activities/erke:<activityId>" -H "X-API-Key: <key>"
```

- **返回全集**，不分页、没有游标：客户端拿 `activity_key` 跟本地比对，
  响应里没有的就删；
- `stale: true` 表示服务端上一轮没抓成功，返回的是上一份快照 ——
  **此时客户端不能删本地数据**；
- 列表项不含个人数据（上游的 `adminPhone` / `person` 只进 `raw_json` 留档）；
- 活动结束（状态 3/4/5 等）就从库里删掉，不保留历史。

字段与状态码见 [`docs/erke.md`](docs/erke.md)。

### 联调测试：`/v1/test/*`

给客户端开发用的假数据源：控制台「测试」页发一篇，接口**立刻**能读到；删掉就是重置。
**不属于生产数据面**——不在 `/v1/accounts`、不进 `/v1/posts` 的 `stats`、不参与 `/v1/feed`。

```powershell
curl "http://127.0.0.1/v1/test/posts" -H "X-API-Key: <key>"
curl "http://127.0.0.1/v1/test/body/test:1" -H "X-API-Key: <key>"
```

- `items` 全量返回（最多 200 条），按 `published_at` 倒序；没有游标、**没有「下次更新」字段**——
  20 秒是客户端自己的轮询节奏；
- `body_suffix` 是相对路径，返回 `text/markdown` 原文，客户端自己渲染；
- 删除是重置手段（删 → 客户端重装 → 重发），**没有删除事件/墓碑**；
- 重发一定是新 id（`test:<seq>` 自增不复用）。

完整契约（给客户端开发的半页纸）见 [`docs/test-channel.md`](docs/test-channel.md)。

## 微信登录与同步（仅本机）

扫码登录和手动同步**不通过 `/v1` 暴露**，在本机 CLI 或浏览器控制台执行。

```powershell
# 扫码登录（二维码存 data/login-qr.png）
.\.venv\Scripts\python -m app.sync --login

# 立即续期：不扫码，只刷新会话（等价于控制台的「立即续期」）
.\.venv\Scripts\python -m app.sync --refresh

# 同步所有微信账号（或只同步一个）
.\.venv\Scripts\python -m app.sync --once
.\.venv\Scripts\python -m app.sync --once --book MP_WXS_3073501248

# 持续调度（supervisor 会自动启动）：每 60 秒做一次本地到期检查
.\.venv\Scripts\python -m app.sync --loop

# 补历史（手动跑，不进定时任务；按 offset 往前翻 N 页）
.\.venv\Scripts\python -m app.sync --backfill 5 --book MP_WXS_3073501248

# 确认上游恢复后，解除风控停机门闩
.\.venv\Scripts\python -m app.sync --resume
```

- 只读 由 `[wechrss].credentials` 指定的本地凭证（默认 `data/credentials.json`）；扫码登录与续期可更新它。
- 文章只发 `new`；重复抓到的直接跳过。
- 登录失效返回 `auth_expired`，上游拒绝返回 `risk_control`，都写 `app_meta.account_issue`；
  风控还会写 `app_meta.risk_pause_until`（epoch 秒），门闩非 0 时整段停机。
- **`-2041` / `-2010` 有两种可能**：真的临时限流，或者只是会话需要处理
  （原版 wechrss 里表现为「需要处理连接」）。上游不区分，本地也不自动重试；
  先到「抓取与登录」点 **「立即续期」**，仍然不行再等一段时间——
  2026-11-28 实测：同一份凭证在 `-2041` 之后约 40 分钟自愈，续期返回的仍是同一个 token。
- 一个号触发 `auth_expired` / `risk_control` / `paused` 会**中断本轮**剩余到期号。
- 摘要/封面缺失不自动补；控制台提供单条 / 批量「补全」按钮。
- 所有 WeRead 请求串行过同一个限速器，默认 **2 秒/请求**（`request_interval_seconds`，
  配置层强制下限 2.0）。号多时一轮的实际耗时 ≈ 2 秒 × 号数。

`[wechrss]` 保留原段名，**实际生效**的只有四个字段：
`credentials`、`request_interval_seconds`、`timeout_seconds`、`risk_pause_seconds`。

`ingest_interval_seconds`（必填）和 `sync_interval_seconds` **没有任何运行时作用**，
只是为兼容旧配置保留——抓取节奏由 `[sync].default_interval_minutes`
和每号的 `next_sync_at` 决定。其余旧键（`root` / `python` / `db` / `web_app` /
`plugin_entry` / integration token 等）直接忽略，可以从本地配置里删掉。

## 学校官网渠道（channel=site）

杭电官网（含学院站）全部是博达 Webplus，一个适配器吃下所有站点。细节见
[`docs/hdusite.md`](docs/hdusite.md)。

```toml
[hdusite]
enabled = true
all_colleges = true     # 默认 true：抓全部 16 个学院（此时忽略下面两项）
college = ""            # 单选（兼容旧配置）；all_colleges=false 时才生效
colleges = []           # 多选学院；非空时优先于 college，如 ["计算机学院", "通信工程学院"]
interval_seconds = 1800
```

优先级：`all_colleges=true`（**默认**）> `colleges`（非空）> `college` > 都空则只抓 3 个校级部门。
学院名写错会在**配置加载阶段**报 `ConfigError`，不会跑起来才发现一个都没抓。

| 概念 | 含义 |
|---|---|
| `channel` | `site`（和 `wechat` 同级） |
| `account` | **部门**（`jwc` / `hq` / `hdu-news` / 学院 key），和"一个公众号"同级 |
| source | 栏目列表页，只是抓取入口，不暴露给用户 |

共 19 个部门（3 校级 + 16 学院）、22 个栏目。

> 2026-11-24 移除了 `math` / `phy` / `ice` 三个学院：它们的独立站只在校内网可达，
> 公网请求会被 302 到 `webvpn.hdu.edu.cn` 的登录壳页。三个学院本身仍然存在
> （学校机构设置页仍单列），只是抓不到内容。详见 `docs/hdusite.md`。

入库策略：

- 最多翻 2 页（第 2 页靠 `list.htm` → `list2.htm`），连续 5 条已在库 → 认定追平，立即停止（不补历史）；
- 列表页只有标题和日期 → 入库时抓一次正文，摘要**最多 80 字**，并尽量在标点/空格处断开
  （不从英文单词中间切、不补省略号）；
- 纯附件文章用附件名拼摘要；封面只认 `/_upload/article/` 下的正文图，
  并挡掉文件名像二维码的图；正文没有文字时不给封面；
- 同一篇通知发在部门内多个栏目时，按博达文章 id（`a<数字>`）合并成一行；
- **正文不落库**：抓下来只用于截摘要和取封面，用完即丢。

> `--no-body` 会跳过抓正文，摘要和封面就全为空——排障时别把它当成解析坏了。

常用命令：

```powershell
.\.venv\Scripts\python -m app.hdusite.cli --list-sources
.\.venv\Scripts\python -m app.hdusite.cli --once
.\.venv\Scripts\python -m app.hdusite.cli --once --college 计算机学院
.\.venv\Scripts\python -m app.hdusite.cli --once --all-colleges
```

supervisor 会自动启动这个 worker（`--loop --all-colleges`），
日志在 `logs/hdusite.log`（GBK 编码）。

**改抓取周期**：到控制台「设置」页改「官网抓取周期」即可，**不用重启**——
worker 每 30 秒重读一次设置，改短了会提前醒来。取值优先级：
`--interval`（显式传，锁定）> 控制台设置（`app_meta.hdusite_interval_seconds`）
> `[hdusite].interval_seconds`。

官网**不按部门单独排期**（一次扫一遍所有来源），所以账号页里官网行的
周期/时段/下次抓取是只读的，会显示「跟随全局：N 分钟」。
给官网账号 PATCH 这些字段会返回 400 并指路「设置」页。

## 二课活动渠道（channel=erke）

杭电二课平台 `erke.hdu.edu.cn`（RuoYi 后端）。和前两个渠道不同，它是**状态型**的：
活动有生命周期（报名 → 开始 → 签到 → 签退 → 结束），用户只关心「现在还能报什么」，
所以库里**只存当前有效的那一批**，结束了就删。完整说明见 [`docs/erke.md`](docs/erke.md)。

```toml
[erke]
enabled = true
interval_seconds = 1200   # 20 分钟；控制台可改，下限 300
```

> `[erke]` 是**可选段**：老配置没有它也能启动（默认开启；没 token 就空转）。
> **token 不在配置文件里**，只存 `app_meta.erke_token`，控制台也不回显。

**token 不是「44 分钟一换」**（2026-11-29 复核纠正）：二课是 RuoYi 后端，
会话**30 分钟不活动**才过期，而每次请求都会把它滑动续到 30 分钟。
worker 默认 20 分钟一轮，天然在窗口内 —— 只要服务和电脑一直开着，**它会自己续**。
反过来，机器睡眠或停机超过 30 分钟，token 就真的死了（重试救不回来），需要重贴。

换法：浏览器登录 `https://erke.hdu.edu.cn/` → F12 Console → `localStorage.token`
（或 `Admin-Token`，同一条）→ 控制台「设置 → 二课活动」粘贴 → 点「立即同步一次」。

```powershell
.\.venv\Scripts\python -m app.erke.cli --status   # 看上一轮状态
.\.venv\Scripts\python -m app.erke.cli --once     # 立即跑一轮
.\.venv\Scripts\python -m app.erke.cli --dump     # 看库里现在有什么
```

token 失效时状态是 `auth`，worker **不删数据**、也不会刷屏；换完 token 下一轮自动恢复。
安全阀：上游返回 0 条、或条数骤降过半，只增改不删（「抓不到」≠「都没有」）。

## 请求治理（阶段 4）

`config.toml [security]` 控制：

```toml
[security]
enabled = true
log_requests = true
requests_per_minute = 120          # 普通 /v1 读接口
account_requests_per_minute = 10   # POST /v1/accounts
unauthorized_limit = 20            # 窗口内 401 次数
unauthorized_window_seconds = 600
ban_seconds = 3600
log_retention_days = 30
```

行为：

- **豁免名单只有 `/` 和 `/healthz`**：不记日志、不限流、不封禁；- 其余**所有**请求（含 `/avatars/*`、含 404 路径）写 `request_log`
  （IP、方法、路径、状态、耗时、`account` 查询参数）；
- 每个 IP 按**固定 60 秒窗口**限流，只有两个桶：
  `read`（除下面那条外的一切）和 `accounts`（只有 `POST /v1/accounts`）；
  超限返回 429 `rate_limited` + `Retry-After`；
- 窗口内 401 达到阈值 → 写 `ip_ban`，后续请求返回 403 `banned` + `Retry-After`。
  **只有 401 计数**（403/429 不算）；触发封禁的那次请求本身仍返回 401；
  封禁期间的 403 每个 IP 每分钟只记一条日志；
- 同一个 IP 重复封禁取 `MAX(until_epoch)`——**只能延长，不能缩短**；
- 回环地址（127.0.0.1）永不封禁；
- 真实 IP 只在**对端是回环**时才信任 `X-Forwarded-For` / `X-Real-IP`
  （natapp 转发进来符合这个前提；直连伪造的头不会被采信）；
- 封禁跨重启保留（每 5 秒从 `ip_ban` 重新加载），CLI 手工封禁/解封最多 5 秒内生效；
- 限流计数在**内存**里，进程重启会清零。

> `/avatars/{filename}` 是**公开可读、不需要 API key** 的（客户端直接拼
> `api_base + avatar_url`），但它**不在豁免名单**里，所以照常计入限流和日志。

本机统计/封禁：

```powershell
.\.venv\Scripts\python tools\request_stats.py stats --hours 24
.\.venv\Scripts\python tools\request_stats.py bans
.\.venv\Scripts\python tools\request_stats.py ban 203.0.113.5 --seconds 3600
.\.venv\Scripts\python tools\request_stats.py unban 203.0.113.5
.\.venv\Scripts\python tools\request_stats.py prune --days 30
```

## 浏览器控制台

本机管理界面（只绑 `127.0.0.1`，不经过 natapp）：

```powershell
.\.venv\Scripts\python -m app.admin.server
```

打开 <http://127.0.0.1:8001/>。`run.py` 的 supervisor 会自动拉起，日志 `logs/admin.log`。

页面（前端 `web/`，原生 JS，无构建、无 CDN）：
**总览 / 账号 / 文章 / 抓取与登录 / 设置 / 请求治理 / 日志 / 测试 / 配置**。

- 「设置」放**微信**全局周期、微信禁止时段、**官网抓取周期**、**二课抓取周期与 token**、
  恢复默认、解除风控暂停；- 「抓取与登录」有**「立即续期」**（不扫码、只刷新会话）和扫码登录；
  上游返回 `-2041` 时先点它，别反复重试；
- 微信账号的「下次抓取」**留空 = 保持当前排期**，要停就勾该行的「暂停」；
- 「文章」支持单条和批量补全摘要/URL/封面；
- 「文章」支持一键复制原文链接，标题过长悬停看全文；
- 「总览」有「渠道健康」卡片：微信 / 官网 / 二课各一行，有问题的逐条列出原因；
- 「日志」支持级别（INFO / WARNING / ERROR）与关键字过滤，可开 5 秒自动刷新（切走自动停）；
- 「请求治理」有「按小时请求量」图（最近 24 小时，没有请求的小时补 0，峰值高亮）；
- 窄屏（≤900px）自适应：导航换行、面板单列、宽表格横向滚动。
- 时间统一显示成 `YYYY-MM-DD HH:MM`（只有日期时不显示 `00:00`）；
- 控制台**绝不经过 natapp**，只绑回环。

### 运行自检（顶部红条）

页面顶部可能出现一条红条，那是 `app/watchdog.py` 算出来的「有渠道静默停摆」。
它和 supervisor 里的自检**共用同一套判断**，只是控制台每次请求现算：

| 情况 | 级别 |
|---|---|
| 风控门闩非 0（到期也不会自动恢复） | error |
| `account_issue` 非空（登录失效 / 风控 / 抓取出错） | error |
| 二课 token 失效 / 未配置 / 抓取失败 | error |
| 二课上游返回 0 条 | warning |
| 微信 / 官网 / 二课 超过约 3 个周期没有成功记录 | warning |

`/api/health` 返回同样的 `issues` 数组，方便以后接告警。**刚部署时没有任何心跳键，
不会误报**——只有跑过一轮成功抓取之后才开始判断「是不是太久没动静」。

## 个人网站

根路径 `/` 可以挂一个单文件个人网站，和 `/healthz`、`/v1` 共存：

```toml
[site]
enabled = true
index = "E:\\my_project\\InfoHelper\\website\\index.html"
```

> 别和 `[hdusite]` 混：`[site]` 是个人静态网站（根路径返回 HTML），
> `[hdusite]` 是学校官网抓取渠道（`channel=site`），两者无关。

- 访问：`http://<当前 natapp 域名>/`
- 修改 Desktop 上的 `index.html` 后刷新浏览器即可生效（服务端每次请求都读当前文件，`Cache-Control: no-cache`）；
- `/healthz` 和 `/v1/*` 行为不变；
- `[site].enabled=false` 时，根路径恢复为原来的最小 JSON。

## 文档

- [项目状态](docs/PROJECT-STATE.md) —— **新会话先读这份**（2026-11-23 版）
- [**已知问题与优化清单**](docs/known-issues.md) —— **要看"哪里有问题"先读这份**
- [账号与抓取调度](docs/account-scheduling.md) —— 周期 / 禁止时段 / 风控门闩的唯一依据
- [分工定稿](docs/responsibilities.md) —— 服务端 vs 客户端各干什么
- [架构修正](docs/architecture-correction.md) —— AI/deadline/微信正文三次方向性纠正
- [学校官网渠道](docs/hdusite.md) —— 博达适配、抓取策略、实测数据
- [分类方案](docs/classification-synthesis.md) —— 五类 + 受众/兴趣标签（给客户端用）
- [架构说明](docs/architecture.md) —— 阶段 1–4 的链路、模块、数据模型、协议
- [决策记录](docs/decisions.md) —— 每条已拍板决定的背景与代价
- [协作契约](docs/CONTRACT.md) —— 决策档位、工作节奏、技术底线
- [安卓 KMP 终端指南](docs/android-kmp-terminal-guide.md) —— 技术方案、接口契约、实现建议
- [安卓 KMP 注意事项](docs/android-kmp-notes.md) —— 零散坑位
- [本机管理 CLI](docs/admin-cli.md) —— 请求统计、IP 封禁和浏览器控制台
- [优化日志](docs/optimization-log.md) —— 历次优化的问题/实现/取舍
- [重构计划](docs/refactor-plan.md) —— 2026-11-23 的目录重组与内化过程

### 历史档案（`docs/archive/`）

以下文档记录的是**已经废弃**的 wechrss 中转方案，只作考古用，不要照着做：

- `archive/wechrss-analysis.md` / `archive/wechrss-adapter-notes.md` /
  `archive/wechrss-integration-patch-plan.md` / `archive/wechrss-plugin-research.md`
- `archive/wechat-risk-analysis.md` —— 风控根因分析的**依据仍成立**，
  但它对代码现状的描述已被后续修改推翻，看的时候以
  [`account-scheduling.md`](docs/account-scheduling.md) 为准。

## 目录结构

```text
local-server/
├── app/
│   ├── config.py         # TOML 配置加载与校验
│   ├── state.py          # service_id / 上次发布记录
│   ├── crypto.py         # AES-256-GCM 加密信封
│   ├── natapp_parser.py  # natapp 状态行解析（GBK、引号、URL 规范化）
│   ├── publisher.py      # 本地文件 / Gitee 发布
│   ├── db.py             # SQLite schema（account_key / article_key 业务键 + activity）
│   ├── wechat/           # 微信读书协议层（从 wechrss 内化）
│   │   ├── client.py     # /mp/chapters、/review/single、URL 归一化
│   │   ├── auth.py       # 扫码登录、续期、credentials.json
│   │   ├── identity.py   # 链接 → 公众号 ID（无 Playwright）
│   │   ├── limiter.py    # PolicyLimiter（串行限速，默认 2s，启动时读一次）
│   │   ├── models.py     # Article / WeReadCredentials / 常量
│   │   └── errors.py
│   ├── sync.py           # 微信抓取 → info.db（--login / --once / --loop / --resume）
│   ├── hdusite/          # 学校官网渠道
│   │   ├── boda.py       # 博达页面适配（列表/正文/日期/附件/摘要）
│   │   ├── ingest.py     # 抓取入库、增量策略
│   │   ├── sources.py    # 部门与栏目注册表（22 部门 / 25 栏目）
│   │   └── cli.py        # --once / --loop / --list-sources / --register / --all-colleges
│   ├── feed.py           # 跨来源聚合查询（/v1/feed）
│   ├── posts.py          # 动态流（/v1/posts），id + source_key
│   ├── erke/             # 二课活动渠道
│   │   ├── client.py     # activityList 请求、token、浏览器头
│   │   ├── store.py      # activity 表读写、状态/类型标签
│   │   ├── ingest.py     # 安全阀、全量快照、状态记录
│   │   └── cli.py        # --once / --loop / --status / --dump
│   ├── single_instance.py # 文件锁：同一台机器只允许一个 supervisor
│   ├── watchdog.py       # 运行自检（静默停摆检测 + 告警去重）
│   ├── testfeed.py       # 联调测试数据面（/v1/test/*，正文 Markdown 落库）
│   ├── api.py            # /v1 接口与错误处理
│   ├── security.py       # 请求日志、限流、封禁
│   ├── health.py         # FastAPI 应用、/healthz、/avatars
│   ├── server.py         # 只启动 HTTP 服务
│   ├── admin/            # 浏览器控制台（8001，只绑回环）
│   │   └── server.py     # 控制台 API + 静态文件
│   └── supervisor.py     # 启动、解析、校验、发布、清理
├── web/                  # 控制台前端（index.html / app.js / style.css）
├── website/              # 个人静态网站（[site].index 指向这里）
├── external/
│   ├── natapp/           # natapp.exe（不入 git）
│   └── wechrss/          # 上游对照源码（已内化，可删；不入 git）
├── client/
│   ├── resolver.py       # 示例客户端：Gitee → 解密 → /healthz
│   └── terminal.py       # 示例终端：latest / 增量
├── tools/
│   ├── build_endpoint.py # 生成加密的 endpoint 文件
│   ├── seal.py           # 加密任意 JSON
│   ├── unseal.py         # 解密/检查公告栏文件
│   ├── request_stats.py  # 本机请求统计/封禁 CLI
│   ├── fetch_avatars.py  # 一次性抓账号头像（官网 favicon / 微信头像）
│   ├── repair_urls.py    # 回填微信长链的 chksm
│   ├── backfill_url.py   # 给缺链接的文章补 url（401 会自动续期一次）
│   └── check_*/e2e_*     # 过程脚本（多数已过期，见下）
├── tests/                # pytest（418 个）
├── docs/
├── data/                 # 运行时（info.db / credentials.json / login-qr.png / avatars）
├── logs/                 # supervisor.log(UTF-8) / sync.log、hdusite.log(GBK)
├── dist/                 # 生成的加密公告栏文件，不提交
├── patches/              # 旧 wechrss 补丁（历史归档）
├── config.toml           # 本地密钥，不提交
├── config.example.toml
├── requirements.txt
└── run.py                # 完整启动入口
```

## 快速开始

1. 创建虚拟环境并安装依赖：

   ```powershell
   python -m venv .venv
   .\.venv\Scripts\python -m pip install -r requirements.txt
   ```

2. 复制并填写配置：

   ```powershell
   Copy-Item config.example.toml config.toml
   ```

   至少填 `[natapp].exe`、`[natapp].authtoken`、`[seal].passphrase`、`[client].api_key`、`[client].service_id`。
   本地服务的端口要和 natapp 隧道里配置的“本地端口”一致。

3. 完整启动（本地服务 + natapp + 发布）：

   ```powershell
   .\.venv\Scripts\python run.py
   ```

   > **同一时间只能跑一个**：`run.py` 启动时会独占 `data/supervisor.lock`，
   > 第二个实例会直接打印「已经有一个 supervisor 在运行」并退出。
   > 这是为了防止两个 natapp 抢同一条隧道（会报 `already_registered`）。

   只启动 HTTP 服务（调试用）：

   ```powershell
   .\.venv\Scripts\python -m app.server
   ```

4. 验证：

   ```powershell
   curl http://127.0.0.1/healthz
   curl http://<natapp 分配的公网域名>/healthz
   ```

   两边返回的 `service_id` 应该一致。

5. 运行示例客户端（读 Gitee → 解密 → 校验 → 请求）：

   ```powershell
   .\.venv\Scripts\python -m client.resolver
   ```

6. 示例终端拉文章（首次 latest → 之后增量）：

   ```powershell
   .\.venv\Scripts\python -m client.terminal --account MP_WXS_123 --limit 5 --once
   .\.venv\Scripts\python -m client.terminal --account MP_WXS_123 --loop --interval 30
   ```

   状态保存在 `client_state.json`（可用 `--state` 改路径），只存元数据和链接，不抓正文。

## 工具脚本状态（2026-11-23 实测）

v3 重构删掉了 `article.id` / `account.id` 和 `annotation` 表，**没有同步更新过程脚本**。
逐个 import 检查的结果：

| 脚本 | 状态 |
|---|---|
| `tools/request_stats.py` | ✅ 可用 |
| `tools/build_endpoint.py` / `seal.py` / `unseal.py` | ✅ 可用 |
| `tools/fetch_avatars.py` | ✅ 可用 |
| `tools/repair_urls.py` | ✅ 可用 |
| `tools/backfill_url.py` | ✅ 可用（补缺链接；登录失效会续期一次再试） |
| `tools/check_cover.py` / `check_extract.py` / `test_wechat_fetch.py` | ✅ 可用 |
| `client/resolver.py` | ✅ 可用（模块级直接跑完整链路，没有 `--help`） |
| `client/terminal.py` | ⚠️ 能连上但**本地记录失效**：还按 `account` / `article_id` 取字段，服务端已改成 `account_key` / `article_key`，条目全落到 key `"None"` |
| `tools/e2e_feed.py` | ❌ 过期：`/v1/feed` 已无 `channel` / `account_name` / `article_id` |
| `tools/e2e_posts.py` | ❌ 过期：依赖已删除的 `sender` 字段 |
| `tools/check_covers.py` / `check_deadline_pos.py` / `show_annotations.py` | ❌ 过期：`no such column: a.id` |
| `tools/export_for_classify.py` | ❌ 过期：`SELECT a.id ... ac.id = a.account_id` |

这些过程脚本**留作参考，不打算修**——它们当时的结论已经写进
[`hdusite.md`](docs/hdusite.md) 和 [`classification-synthesis.md`](docs/classification-synthesis.md)。

## 加密公告栏文件

生成当前地址的加密文件：

```powershell
.\.venv\Scripts\python tools\build_endpoint.py --api-base http://xxxx.natappfree.cc
```

默认输出 `dist/endpoint.json`，里面只有加密信封，没有明文地址。检查内容：

```powershell
.\.venv\Scripts\python tools\unseal.py --input dist\endpoint.json
```

解密后只有 `{"api_base": "..."}`。`service_id` 由客户端硬编码，用来校验 `/healthz`，不放进公告栏。

把这个文件上传到 Gitee 公告栏仓库即可。supervisor 在地址变化时也会自动生成并发布一份新的。

## 切换到 Gitee 发布

把 `config.toml` 改成：

```toml
[gitee]
enabled = true
owner = "你的用户名"
repo = "你的公告栏仓库"
branch = "master"
path = "endpoint.json"
access_token = "你的 Gitee token"
```

然后：

```powershell
.\.venv\Scripts\python run.py --force-publish
```

`--force-publish` 用于“刚换仓库/刚补传”时忽略 state 里的旧记录，强制发布一次。之后地址没变就不会重复提交。

## 测试

```powershell
.\.venv\Scripts\python -m pytest
```

当前 **418 个测试全部通过**（2026-11-29，含二课、自检、联调测试渠道）。
`pytest.ini` 里限定了 `testpaths = tests`，`external/wechrss` 的自带测试不会混进来。

## 日志

| 文件 | 编码 | 内容 |
|---|---|---|
| `logs/supervisor.log` | UTF-8 | supervisor 自己的编排日志（轮转，1 MB × 5），**自检告警也在这里** |
| `logs/sync.log` | **GBK** | 微信同步 worker（在 `run.py` 里不经过 logging 配置，直接继承控制台编码） |
| `logs/hdusite.log` | **GBK** | 官网抓取 worker |
| `logs/erke.log` | **GBK** | 二课活动 worker |
| `logs/admin.log` | GBK | 控制台 |

子进程日志是 GBK，直接按 UTF-8 打开会乱码；`supervisor.log` 才是 UTF-8。
控制台终端也可能因 Windows 编码显示乱码，以文件为准。

## 安全说明（演示项目）

- 地址文件加密只用于防扫，不是真正的秘密；真正的门禁是 API key。
- 免费隧道是 HTTP 明文，当前接受。
- 只暴露 FastAPI（经 natapp）；控制台和其它外部服务只绑 `127.0.0.1`。
- 如泄露，换口令 + 换 API key + 重新发布，旧客户端作废。
