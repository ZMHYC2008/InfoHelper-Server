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
- 阶段 2：已完成并验证
  - wechrss 只读接入、本地 SQLite（`account` / `article` / `feed`）
  - 入库 worker（30 秒轮询）与 `new` / `updated` 事件
  - URL / 摘要慢速补全；优先走 wechrss meta API，bridge 兜底
  - wechrss integration API（添加公众号、风控状态、账号管理、文章元数据）
- 阶段 3：已完成并验证
  - `POST /v1/accounts`：注册公众号（幂等，转发给 wechrss）
  - `GET /v1/articles`：按 `feed.seq` 增量拉取
  - `GET /v1/articles/latest`：首次订阅，最新 N 篇 + 游标
  - `X-API-Key` 鉴权、统一错误 JSON
  - 示例终端 `client/terminal.py`：latest → 增量 → upsert
- 阶段 4：已完成并验证
  - 请求日志（`request_log`）
  - 按 IP 限流：普通读 120 次/分钟；加号 10 次/分钟
  - 10 分钟内 20 次 401 → 临时封禁 1 小时（回环地址不封）
  - 本机统计/封禁 CLI `tools/request_stats.py`
- 阶段 5（2026-11-22）：学校官网渠道 + 跨来源聚合
  - `channel="site"`：杭电官网（博达 CMS）统一适配，`account` = 部门
  - 增量抓取（连续 5 条已存在即停），入库时抓正文、截摘要（80 字）、取封面
  - `GET /v1/feed`：跨来源聚合，`(published_at, article_key)` 复合游标
  - `GET /v1/posts` / `/v1/posts/{article_key}`：动态流（列表不含正文）
  - `GET /v1/sources`：3 个校级部门 + 19 个学院
  - 方向纠正：AI 概括/分类/记忆移到客户端（用户自己的 key），
    服务端不再存 deadline / 不产生 annotation
- 阶段 6（2026-11-23）：微信抓取内化
  - 删除 wechrss 进程 / `wechat_mp.db` / ingest / enrich
  - `app/wechat/` 直接调微信读书接口；`app/sync.py` 写 `info.db`
  - 身份统一：`article_key` 替代自增 id；对外字段只有 `id` + `source`
  - 文章只发 `new`，抓到不更新；摘要/封面改为控制台手动补全
- 收尾状态
  - 核心功能完成；Windows 自启、自动备份按你的要求不做
  - 安卓 KMP 见 `E:\my_project\InfoHelper\AndroidAPP`
- 个人网站：natapp 根路径 `/` 直接展示 `config.toml [site].index` 指向的 HTML
  （当前是 `E:\my_project\InfoHelper\local-server\website\index.html`）

账号状态：微信侧登录失效/风控会写进 `app_meta.account_issue`；
重新登录用 `python -m app.sync --login`（二维码存 `data/login-qr.png`）。

## 接口

所有 `/v1/*` 请求都要带 `X-API-Key`（值见 `config.toml [client].api_key`）。

### 注册公众号

```powershell
curl -X POST http://127.0.0.1/v1/accounts `
  -H "X-API-Key: <key>" `
  -H "Content-Type: application/json" `
  -d '{"link": "https://mp.weixin.qq.com/s/..."}'
```

也可以传 `book_id`（wechrss 的 `MP_WXS_...`）和可选的 `name`。
已注册的号重复调用返回 `status="exists"`，不会报错。

### 首次订阅：最新 N 篇

```powershell
curl "http://127.0.0.1/v1/articles/latest?account=MP_WXS_123&limit=10" `
  -H "X-API-Key: <key>"
```

返回 `items`（按 `seq` 升序）、`cursor`（当前最大游标）、`has_older`、`latest_ingested_at`。
`account` 可以填 `account_key`，也可以填公众号名称（重名时会返回 409）。

### 增量拉取

```powershell
curl "http://127.0.0.1/v1/articles?account=MP_WXS_123&cursor=1234&limit=10" `
  -H "X-API-Key: <key>"
```

返回 `feed.seq > cursor` 的事件，按 `seq` 升序；`next_cursor` 用于下次请求，
`has_more` 表示还有下一页。新入库只发 `new`；若遇到旧库保留的历史事件，
客户端同样按 `article_key` 更新本地记录。

### 跨来源聚合：`/v1/feed`

```powershell
curl "http://127.0.0.1/v1/feed?channel=site&limit=20" -H "X-API-Key: <key>"
curl "http://127.0.0.1/v1/feed?account=jwc,hq&cursor=<next_cursor>" -H "X-API-Key: <key>"
```

微信和官网（`channel=site`）混在同一条流里，按发布时间倒序。

- 游标是 `"<published_at>|<article_key>"`（跨来源无法用单账号的 `feed.seq`）；
- 非法游标不报错，当从头开始；
- 按博达文章 id（`a<数字>`）跨栏目/跨来源去重，保留最新的那条。

### 动态流：`/v1/posts`

主界面用的接口，把文章组织成「发送人 + 正文」：

```powershell
curl "http://127.0.0.1/v1/posts?limit=20" -H "X-API-Key: <key>"
curl "http://127.0.0.1/v1/posts/wechat:MP_WXS_123:MP_WXS_123_xxx" -H "X-API-Key: <key>"
```

- 列表带结构化 `sender`（`key/name/channel/kind/avatar_seed`，`kind` = `公众号|部门|AI`）；
- 列表和详情都**不返回正文**，正文由客户端抓取；
- `stats` 只按渠道计数——分类、概括、记忆都在客户端做。

### 账号清单：`/v1/accounts`

客户端渲染“有哪些账号、叫什么、图标、同步周期”用：

```powershell
curl "http://127.0.0.1/v1/accounts" -H "X-API-Key: <key>"
```

返回 `account_key / channel / kind / name / avatar_url / articles /
sync_interval_minutes / next_sync_at / last_synced_at / last_status`。
`avatar_url` 是相对路径（如 `/avatars/site_jwc.png`），拼 `api_base` 即可。

### 来源清单：`/v1/sources`

```powershell
curl "http://127.0.0.1/v1/sources?channel=site" -H "X-API-Key: <key>"
```

返回 3 个校级部门（默认订阅）、19 个学院（用户选一个）和每个来源的文章数。
学院名拼错时 `400 unknown_college`。

## 微信登录与同步（仅本机）

扫码登录和手动同步**不通过 `/v1` 暴露**，在本机 CLI 或浏览器控制台执行。

```powershell
# 扫码登录（二维码存 data/login-qr.png）
.\.venv\Scripts\python -m app.sync --login

# 同步所有微信账号（或只同步一个）
.\.venv\Scripts\python -m app.sync --once
.\.venv\Scripts\python -m app.sync --once --book MP_WXS_3073501248

# 持续轮询（supervisor 会自动启动）
.\.venv\Scripts\python -m app.sync --loop

# 补历史（手动跑，不进定时任务；按 offset 往前翻 N 页）
.\.venv\Scripts\python -m app.sync --backfill 5 --book MP_WXS_3073501248
```

- 只读 由 `[wechrss].credentials` 指定的本地凭证（默认 `data/credentials.json`）；扫码登录与续期可更新它。
- 文章只发 `new`；重复抓到的直接跳过。
- 登录失效返回 `auth_expired`，风控返回 `risk_control`，都写 `app_meta.account_issue`；
  风控不会自动重试、不会换号。
- 摘要/封面缺失不自动补；控制台提供单条「补全」按钮。

`[wechrss]` 保留原段名，只读取 `credentials`、`ingest_interval_seconds`、
`request_interval_seconds`、`timeout_seconds`。更新时可直接删除旧的外部进程、
integration token 和后台补全字段；暂未删除的旧键会被忽略，不再要求填写或校验。

## 学校官网渠道（channel=site）

杭电官网（含学院站）全部是博达 Webplus，一个适配器吃下所有站点。细节见
[`docs/hdusite.md`](docs/hdusite.md)。

```toml
[hdusite]
enabled = true
all_colleges = true     # 默认抓全部 19 个学院；false 时按 colleges/college
college = ""            # 单选（兼容旧配置）；all_colleges=false 时才生效
colleges = []           # 多选学院；非空时优先，如 ["计算机学院", "通信工程学院"]
interval_seconds = 1800
```

| 概念 | 含义 |
|---|---|
| `channel` | `site`（和 `wechat` 同级） |
| `account` | **部门**（`jwc` / `hq` / `hdu-news` / 学院 key），和"一个公众号"同级 |
| source | 栏目列表页，只是抓取入口，不暴露给用户 |

入库策略：

- 只抓第 1~2 页，连续 5 条已在库 → 认定追平，立即停止（不补历史）；
- 列表页只有标题和日期 → 入库时抓一次正文，截取最多 80 字作为摘要；
- 纯附件文章用附件名拼摘要；封面只认 `/_upload/article/` 下的正文图，
  并挡掉二维码；
- 同一篇通知发在部门内多个栏目时，按博达文章 id（`a<数字>`）合并成一行。

常用命令：

```powershell
.\.venv\Scripts\python -m app.hdusite.cli --list-sources
.\.venv\Scripts\python -m app.hdusite.cli --once
.\.venv\Scripts\python -m app.hdusite.cli --once --college 计算机学院
```

supervisor 会自动启动这个 worker（`--loop`），日志在 `logs/hdusite.log`。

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

- 所有非 `/healthz`、非 `/` 请求写 `request_log`（IP、方法、路径、状态、耗时、account）；
- 每个 IP 按分钟限流，超限返回 429 `rate_limited` + `Retry-After`；
- 窗口内 401 达到阈值 → 写 `ip_ban`，后续请求返回 403 `banned`；
- 回环地址（127.0.0.1）永不封禁；`/healthz` 不受限流/封禁影响；
- 封禁跨重启保留，CLI 手工封禁/解封最多 5 秒内生效。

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

页面：总览、文章（单条补全）、账号、抓取与扫码登录、请求治理、日志、配置。
前端是原生 JS（`web/`），无构建、无 CDN。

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

## 目录结构

```text
local-server/
├── app/
│   ├── config.py         # TOML 配置加载与校验
│   ├── state.py          # service_id / 上次发布记录
│   ├── crypto.py         # AES-256-GCM 加密信封
│   ├── natapp_parser.py  # natapp 状态行解析（GBK、引号、URL 规范化）
│   ├── publisher.py      # 本地文件 / Gitee 发布
│   ├── db.py             # SQLite schema（account_key / article_key 业务键）
│   ├── wechat/           # 微信读书协议层（从 wechrss 内化）
│   │   ├── client.py     # /mp/chapters、/review/single、URL 归一化
│   │   ├── auth.py       # 扫码登录、续期、credentials.json
│   │   ├── identity.py   # 链接 → 公众号 ID（无 Playwright）
│   │   ├── limiter.py    # PolicyLimiter（可调控速，默认 2s）
│   │   ├── models.py     # Article / WeReadCredentials / 常量
│   │   └── errors.py
│   ├── sync.py           # 微信抓取 → info.db（--login / --once / --loop）
│   ├── hdusite/          # 学校官网渠道
│   │   ├── boda.py       # 博达页面适配（列表/正文/日期/附件/摘要）
│   │   ├── ingest.py     # 抓取入库、增量策略
│   │   ├── sources.py    # 部门与栏目注册表
│   │   └── cli.py        # --once / --loop / --list-sources / --register
│   ├── feed.py           # 跨来源聚合查询（/v1/feed）
│   ├── posts.py          # 动态流（/v1/posts），id + source
│   ├── api.py            # /v1 接口与错误处理
│   ├── security.py       # 请求日志、限流、封禁
│   ├── health.py         # FastAPI 应用、/healthz
│   ├── server.py         # 只启动 HTTP 服务
│   ├── admin/            # 浏览器控制台（8001，只绑回环）
│   │   └── server.py     # 控制台 API + 静态文件
│   └── supervisor.py     # 启动、解析、校验、发布、清理
├── web/                  # 控制台前端（index.html / app.js / style.css）
├── client/
│   ├── resolver.py       # 示例客户端：Gitee → 解密 → /healthz
│   └── terminal.py       # 示例终端：latest / 增量轮询
├── tools/
│   ├── build_endpoint.py # 生成加密的 endpoint 文件
│   ├── seal.py           # 加密任意 JSON
│   ├── unseal.py         # 解密/检查公告栏文件
│   ├── request_stats.py  # 本机请求统计/封禁 CLI
│   ├── fetch_avatars.py  # 一次性抓账号头像（官网 favicon / 微信头像）
│   └── check_*/e2e_*     # 过程脚本（会过期）
├── tests/                # pytest（201 个，持续增加）
├── docs/
├── data/                 # 运行时（info.db / credentials.json / login-qr.png）
├── dist/                 # 生成的加密公告栏文件，不提交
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

当前 285 个测试全部通过（2026-11-23，v3 数据模型 + 控制台）。

## 日志

- 文件：`logs/supervisor.log`（UTF-8，可直接看）
- 控制台：Windows 控制台编码不同可能显示乱码，以日志文件为准。

## 安全说明（演示项目）

- 地址文件加密只用于防扫，不是真正的秘密；真正的门禁是 API key。
- 免费隧道是 HTTP 明文，当前接受。
- 如泄露，换口令 + 换 API key + 重新发布，旧客户端作废。
