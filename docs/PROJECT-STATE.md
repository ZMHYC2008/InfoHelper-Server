# InfoHelper 项目状态（压缩版）

> 更新：2026-11-23
> 用途：上下文压缩后的交接文档。新会话**先读这份**，再按需读
> [`responsibilities.md`](responsibilities.md)（分工）→ [`architecture-correction.md`](architecture-correction.md)（方向性纠正）→ [`hdusite.md`](hdusite.md)（官网渠道）。
>
> 注意：`README.md`、[`architecture.md`](architecture.md) 只写到阶段 4（11/07），
> 之后的官网渠道、`/v1/feed`、`/v1/posts` 以本文为准。

## 1. 目标与分层（11/22 已纠正）

**服务端是"货源"，客户端是"大脑"。**

用户原话：

> 「AI 是用户在用，我们只是提供文章来源与告知。用户那边定时获取了完整文章
> 转化成存储形式之后，给 AI 分析得到简要的、适合用户读的大致概括并进行分类等操作。」

| 职责 | 归属 |
|---|---|
| 抓公众号列表（wechrss）、抓官网列表（博达） | 服务端 |
| 结构化存储（`article` 表 + `body` 正文） | 服务端 |
| 提供 API：文章 / 正文 / 来源清单 | 服务端 |
| 定时拉取、本地存储、解析正文 | 客户端（Android KMP） |
| AI 概括、五类分类、记忆、写日历 | **客户端**（用户自己的 DeepSeek key） |

服务端**不做**：AI 分析、分类、记忆、存 deadline、渲染 HTML、数字杭电、就业网。
理由与完整记录见 [`responsibilities.md`](responsibilities.md)、[`architecture-correction.md`](architecture-correction.md)。

## 2. 链路

```text
wechrss web_app.py (127.0.0.1:8080, SQLite data/wechat_mp.db)
        ▲ 只读 / meta API
        │
app.ingest (30s)          app.enrich (30s/篇)
        │                          │
        └──────► 本地 SQLite data/info.db ◄── app.hdusite.ingest (30min, HTTP)
                  (account/article/feed)        杭电官网（博达 Webplus）
                                   │
                                   ▼
                 FastAPI (127.0.0.1:80) ──► natapp Web 隧道 ──► 公网
                                   ▲
                                   │ 客户端 /v1
Gitee 公告栏 endpoint.json（AES-256-GCM，只放 api_base）
        │
        └── 客户端读取/解密 → 请求公网地址
```

`run.py` 的 supervisor 统一管理：wechrss / ingest / enrich / 官网 worker / 本地服务 / natapp / 地址发布。

## 3. 关键文件

**老链路（阶段 1–4）**

- `run.py`：唯一启动入口。
- `app/config.py`：TOML 配置，段：`[server] [natapp] [gitee] [wechrss] [seal] [client] [security] [site] [paths] [hdusite]`。
- `app/supervisor.py`：进程编排、natapp 解析、公网校验、Gitee 发布。
- `app/natapp_parser.py` / `app/publisher.py` / `app/crypto.py` / `app/state.py`。
- `app/health.py` / `app/server.py`：FastAPI 应用与只启动 HTTP。
- `app/security.py`：请求日志、按 IP 限流、401 过多临时封禁。
- `app/wechrss_manager.py`：复用/启动 wechrss（注入 integration token）。
- `app/wechrss_reader.py`：只读 wechrss SQLite。
- `app/wechrss_client.py`：调用 wechrss integration API。
- `app/wechrss_bridge.py`：bridge 兜底（meta API 404/405 时用）。
- `app/db.py`：本地 SQLite schema、合并逻辑、查询辅助。
- `app/ingest.py`：wechrss → 本地库，`new` / `updated` 事件。
- `app/enrich.py`：摘要/URL 补全 worker（`--once` / `--loop` / `--daemon`）。

**11/22 新增（官网渠道 + 聚合 + 动态流）**

- `app/hdusite/`：官网抓取。
  - `boda.py`：博达页面适配（列表/正文/日期/附件/编码）。
  - `ingest.py`：抓取入库，增量策略。
  - `sources.py`：部门与栏目注册表。
  - `cli.py`：`--once` / `--loop` / `--list-sources` / `--register`。
- `app/feed.py`：跨来源聚合（`/v1/feed`），复合游标、跨来源去重。
- `app/posts.py`：动态流（`/v1/posts`），结构化 sender。
- `app/article_body.py`：`article.body` 列（幂等加列、待补查询、统计）。
- `app/api.py`：所有 `/v1` 路由（含新增的 feed / posts / sources）。

**工具与示例**

- `client/resolver.py`：示例客户端（Gitee → 解密 → `/healthz`）。
- `client/terminal.py`：示例终端（`latest` → 增量 → upsert 到 JSON）。
- `tools/wechrss_admin.py`：本机 wechrss 账号管理 CLI。
- `tools/request_stats.py`：本机请求统计/封禁 CLI。
- `tools/build_endpoint.py` / `seal.py` / `unseal.py`：地址文件加密工具。
- `tools/check_*.py`、`tools/e2e_*.py`、`tools/export_for_classify.py`：**过程脚本，会过期**（见第 8 节）。

## 4. 数据模型（`data/info.db`）

```sql
account(id, channel, account_key, display_name, active, created_at)
article(id, account_id, dedupe_key, url, url_status, title, summary,
        summary_status, summary_checked_at, cover_url, author, published_at,
        read_num, like_num, first_seen_at, updated_at, last_seen_at, body)
feed(seq INTEGER PRIMARY KEY AUTOINCREMENT, account_id, article_id, kind, created_at)
request_log(id, ip, method, path, status, latency_ms, account, created_at)
ip_ban(ip, reason, created_at, until_epoch, created_by)
```

- `channel`：`wechat`（公众号）或 `site`（官网）。
- `account_key`：
  - 微信：wechrss 的 `MP_WXS_<bid>`；
  - 官网：**部门 key**（`jwc` / `hq` / `hdu-news` / 19 个学院 key），不是栏目。
    同一部门下多个栏目共用一个 account，栏目重叠由
    `UNIQUE(account_id, dedupe_key)` 消除。
- `dedupe_key`：微信 = `review_id`；官网 = 博达文章 id 的 `a<数字>` 部分
  （跨栏目稳定，如 `a302913`）。
- `body`：正文全文纯文本。11/23 起由官网抓取写入（微信正文由客户端抓，
  服务端不抓微信正文）。理由：25 篇里 16 篇的截止日期在摘要之外。
- `summary`：微信 = `/review/single` 的 `mpInfo.content`；官网 = 正文前 160 字
  （纯附件文章用附件名拼一句）。`summary_status` = `pending|ready|empty|failed`。
- `account.active`：0 = 已从 wechrss 删除，`/v1` 对旧 key 返回 404，历史保留。
- 有意义的 `updated`：URL、URL 状态、标题、摘要、封面、发布时间变化；
  阅读数/点赞数/author 变化不发事件。

**残留表**（不再有代码读写，等拍板是否删）：
`annotation`（3 行）、`memory`（3 行）—— 11/22 之前"AI 放服务端"的实验产物。
现在 AI 在客户端，`app/ai/` 已删除；只保留 [`classification-synthesis.md`](classification-synthesis.md) 作为分类设计参考。

## 5. `/v1` 接口

全部需要 `X-API-Key`；`/healthz` 除外。错误统一
`{"ok": false, "error": {"code": ..., "message": ...}}`。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/healthz` | 健康检查，返回 `service_id` |
| POST | `/v1/accounts` | 注册公众号：转发 wechrss，成功后 upsert 本地；幂等 |
| GET | `/v1/articles` | 单来源增量：`feed.seq > cursor` 的事件，`next_cursor` / `has_more` |
| GET | `/v1/articles/latest` | 单来源首次订阅：最新 N 篇不同文章 + 当前最大 seq |
| GET | `/v1/feed` | **跨来源聚合**：`(published_at, article_id)` 复合游标 |
| GET | `/v1/posts` | **动态流**：主界面用，带结构化 `sender` |
| GET | `/v1/posts/{id}` | 单条动态，含 `body` 全文（"article:<id>"） |
| GET | `/v1/sources` | 可订阅单位：官网 3 个校级部门 + 19 个学院（`channel=site`） |

游标：

- 单来源用 `feed.seq`（自增，天然单调）；
- 聚合/动态流用 `"<published_at>|<article_id>"`，非法游标当从头开始，不报错。

`/v1/posts` 的 `stats` 只按渠道计数，**没有分类**——分类是客户端算的。
`/v1/posts` 列表不返回 `body`（几 KB/条），点开详情才取。

`/v1/feed` 与 `/v1/posts` 的区别：前者是原始事件流（带 `channel`/`account_key`），
后者是展示用动态流（结构化的 sender：`key/name/channel/kind/avatar_seed`），
`kind` 取 `公众号|部门|AI`（AI 由客户端产生，服务端没有）。

## 6. 当前实测状态（2026-11-23 核实）

- 测试：**222 个全绿**（`python -m pytest -q`，约 16 秒）。
- 数据：11 个 account（微信 8 + 官网 3 部门）、**360 篇文章**（微信 225 / 官网 135）、
  feed 611 条、`body` 127 篇。
- 摘要：微信 101 ready / 56 pending / 68 empty；官网 127 ready / 8 pending。
- 官网配置：`[hdusite].college = ""`，只抓校级 3 部门 6 栏目；学院未选。
  最近一轮（11/23 08:33）`sources=6 pages=6 seen=28 new=0 errors=0`。
- **服务当前未运行**（80 端口无监听）。最后一次日志 11/23 08:33 退出
  （`0xC000013A` = Ctrl+C），natapp 上次发布地址 `http://j33634bb.natappfree.cc`
  （见 `data/state.json`）。
- **enrich 反复 409**：wechrss 登录/风控/授权失效，enrich 每次暂停 30 分钟。
  这解释了微信侧 56 篇 pending 摘要。需要时重新扫码登录 wechrss。
- 客户端（`E:\my_project\InfoHelper\AndroidAPP`）目前只调
  `/v1/articles/latest`、`/v1/articles`、`/v1/sources`；
  `/v1/feed`、`/v1/posts` 已就绪但客户端尚未接入。

## 7. wechrss 集成（已打补丁，不要重装）

- WechRss 4.2.0，Python 3.12，WSGI + SQLite，MIT。
- **已收进项目**：`E:\my_project\InfoHelper\external\wechrss`（2026-11-23 迁移，
  含 `.venv` 和 `data`，同盘移动后 venv 实测可用）。
- 运行时：`E:\my_project\InfoHelper\external\wechrss\.venv\Scripts\python.exe web_app.py --host 127.0.0.1 --port 8080`。
- 数据：`data/wechat_mp.db`；凭证 `data/credentials.json`。
- 补丁：
  - `external/wechrss/integration_api.py`（新增）；
  - `web_app.py` main() 加 wrapper hook；
  - 备份 `E:\my_project\InfoHelper\wechrss-backup-20261106-2310`；
  - 记录 `patches/wechrss-4.2.0/`。
- 老文档（`wechrss-analysis.md` / `wechrss-adapter-notes.md` / `wechrss-integration-patch-plan.md`）
  里的 `E:\InfoHelper\wechrss-main` 是**迁移前路径**，只作历史记录。
- Integration API（仅回环 + `X-Integration-Token`）：
  `GET status` / `GET accounts` / `POST accounts` / `GET accounts/{book_id}` /
  `POST accounts/{book_id}/sync` / `PATCH accounts/{book_id}` /
  `DELETE accounts/{book_id}?confirm=` / `POST articles/meta`（≤5 个 review_id）。
- 共享限速：同步、URL 补全、meta API 共用 `SyncService._rate_limiter`。
- 风控状态看 `/api/health` 的 `account_issue`（`auth_expired` / `risk_control`）。
- **不要手动启动 wechrss**（integration token 会缺失，API fail closed）；
  **不要跑第二个 Scheduler**。

## 8. 已知问题与残留（不是功能，是账）

1. `annotation` / `memory` 表和 3 行数据：已无代码使用，删除与否待拍板。
2. `tools/e2e_posts.py` 仍读响应里的 `annotation` 字段，服务端已删，运行会报错；
   `tools/show_annotations.py`、`tools/check_deadline_pos.py` 依赖 `annotation` 表，
   仅作历史参考。
3. 子进程日志（`ingest.log` / `enrich.log` / `hdusite.log` / `wechrss.log`）是
   **GBK**（启动子进程未设 `PYTHONIOENCODING`），用 UTF-8 看会乱码；
   `supervisor.log` 是 UTF-8。
4. `app/__pycache__/` 有 `ai` / `backfill` 的旧字节码（源码已删），无害但可清。
5. `data/*.md`（`_e2e.md`、`_posts_e2e.md`、`_check.json` 等）是**过程快照**，
   数字和字段名都会过期；要数据以数据库和本文为准。

## 9. 常用命令

```powershell
.\.venv\Scripts\python run.py                    # 完整启动
.\.venv\Scripts\python -m app.server             # 只启动 HTTP
.\.venv\Scripts\python -m app.ingest --once      # 手动入库一轮
.\.venv\Scripts\python -m app.enrich --once --batch-size 1
.\.venv\Scripts\python -m app.enrich --daemon    # 30s/篇后台补摘要
.\.venv\Scripts\python -m app.hdusite.cli --once
.\.venv\Scripts\python -m app.hdusite.cli --list-sources
.\.venv\Scripts\python -m app.hdusite.cli --once --college 计算机学院
.\.venv\Scripts\python -m pytest -q
.\.venv\Scripts\python tools\unseal.py --input dist\endpoint.json
.\.venv\Scripts\python -m client.terminal --account MP_WXS_3073501248 --limit 5 --once
.\.venv\Scripts\python tools\wechrss_admin.py status
.\.venv\Scripts\python tools\request_stats.py stats --hours 24
.\.venv\Scripts\python tools\request_stats.py bans
```

## 10. 下一步

1. **项目结构重构 + 浏览器可视化界面**（进行中）：把服务端相关代码收进一个目录，
   加一个本机 Web 控制台。方案确认后写进 `docs/refactor-plan.md`。
2. 安卓 KMP 端按 `E:\my_project\InfoHelper\AndroidAPP\docs\contracts\` 实现；
   服务端 `/v1/posts` 就绪后接入动态流。
3. 已知待办（低优先级）：日志编码、清理残留表、过期过程脚本归档。

## 11. 安全边界（演示项目）

- 只暴露 FastAPI（经 natapp）；wechrss 只绑 `127.0.0.1`，绝不走隧道。
- 服务 API 用 `X-API-Key`；integration API 用单独 token。
- 请求日志只记 IP/方法/路径/状态/耗时/account；不记 key、请求体、响应体。
- 限流和封禁在 FastAPI 中间件；回环地址永不封禁。
- 封禁/解封/统计只走本机 CLI，不通过 natapp。
- 不抓正文、不存正文（微信）；官网存正文是为客户端省请求，属可选优化。
- `/review/single` 慢速（30s/篇），遇 401/429/风控暂停，不自动续期、不轮换代理。
- 演示项目：密钥硬编码可接受；泄露则整体换 token/口令/地址并重新发包。
