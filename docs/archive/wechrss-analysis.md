# wechrss 调查与集成分析

> 调查对象：`E:\InfoHelper\wechrss-main`（WechRss **4.2.0**）
> 日期：2026-11-06
> 约束：未修改 wechrss 源码/数据。除在临时目录用一次性 DB 验证 `add_source`/重复添加外，全部为只读探测；未读取 `credentials.json` 内容。

## 0. 结论速览

- **能复用用户已运行的实例**：`127.0.0.1:8080`，数据在 `data/wechat_mp.db`，调度器已开启。
- **能**：给一个公众号文章链接，解析出公众号并加入监测；查询当前监测列表；读取新文章元数据。
- **不能**：抓取正文、提供正文 hash、检测旧文章正文变化、可靠地产生 `removed` 事件、按游标增量查询。
- **最大阻塞**：文章 URL 大多为空。当前 22 篇中只有 1 篇有 URL；wechrss 的“原文链接补全”默认关闭，自动模式约 5 篇/小时、随机选一个公众号。
- **不要把它当 HTTP 写服务**：它只有 GET JSON 接口；写操作只有表单 POST（带 CSRF）或直接调用 Python 的 `AppDB.add_source`。
- **推荐集成**：读用 stdlib `sqlite3` 只读打开 `data/wechat_mp.db`；写（加公众号）用独立桥接脚本、以 wechrss 的 venv 运行 `AppDB.add_source`；让用户已运行的调度器在 ≤30 秒内接手同步。不要启动第二个 wechrss/调度器。

## 1. 项目概况

| 项 | 结论 | 依据 |
|---|---|---|
| 名称/版本 | WechRss 4.2.0 | `VERSION:1`、`README.md:11` |
| 语言 | Python 3.10+ | `README.md:10,67`、`requirements.txt:1-6` |
| 许可证 | MIT | `LICENSE:1-3` |
| 入口 | `web_app.py` 的 `main()`；WSGI 服务 | `web_app.py:750-767` |
| Windows 启动 | 双击 `start.bat` → `scripts/bootstrap.py` → 建 `.venv`、装依赖/Chromium、启动 `web_app.py --host 127.0.0.1 --port 8080` | `start.bat:8-14`、`scripts/bootstrap.py:52-68,97-131` |
| 依赖 | requests、beautifulsoup4、Jinja2、qrcode[pil]、playwright、python-dotenv | `requirements.txt:1-6` |
| 目录 | `web_app.py`（路由/页面）、`service.py`（DB/同步/调度）、`wechat_mp_fetcher.py`（协议/元数据/RSS）、`weread_auth.py`（扫码/续期）、`article_identity.py`（链接识别） | `README.md:266-278` |
| 运行模型 | 单进程 WSGI + 后台 Scheduler 线程，不是 FastAPI | `web_app.py:101-102,761`、`service.py:1050-1128` |
| 默认数据目录 | `data/wechat_mp.db`、`data/credentials.json` | `web_app.py:31-33`、`README.md:204-210` |

## 2. 用户当前实例（只读实测）

- 进程链：`python scripts\bootstrap.py`（PID 30616）→ `.venv\Scripts\python.exe web_app.py --host 127.0.0.1 --port 8080`（PID 29592）→ 实际监听进程（PID 17220，base Python 3.12.10）。
- 端口：仅 `127.0.0.1:8080`；未发现第二个实例。**不要 kill，也不要再起一个同 DB 实例。**
- 配置：根目录**没有 `.env`**，全部用默认值；因此 `ADMIN_PASSWORD` 为空、数据目录为 `E:\InfoHelper\wechrss-main\data`。当前管理端在本机回环上**无鉴权**。
- 数据文件：`data/wechat_mp.db`（73,728 B，WAL 模式，`-wal` 为 0、`-shm` 32,768 B）、`data/credentials.json`（未读取）。
- `/api/health`：`version=4.2.0`、`credentials.configured=true`、`refreshable=true`、`login_status=success`、`scheduler=true`、`sources=1`、`articles=22`；近 24 小时 2 次同步均成功。
- 当前订阅：`id=2`、`book_id=MP_WXS_3073501248`、`enabled=1`、`sync_interval_minutes=360`、`rss_limit=50`、`last_status=ok`、`article_count=22`、`feed_token` 为空。
- 同步记录：第一次 `received=22,new_count=22`；第二次 `received=22,new_count=0`。
- 补全设置：`backfill_enabled` 未写入，即**默认关闭**。

## 3. 数据与输出 schema

数据库是 SQLite（WAL）。核心表：

| 表 | 关键字段 | 依据 |
|---|---|---|
| `sources` | `id, book_id, name, article_url, enabled, fetch_content, sync_interval_minutes, rss_limit, last_sync_at, next_sync_at, last_status, last_error, created_at, updated_at, last_success_at, last_new_at, feed_verified_at, last_feed_request_at, feed_token` | `service.py:39-54,266-274` |
| `articles` | `review_id(PK), book_id, title, summary, cover_url, url, publish_at, original_id, read_num, like_num, author, content_html, raw_json, fetched_at` | `wechat_mp_fetcher.py:419-437` |
| `sync_runs` | `id, source_id, started_at, finished_at, status, received, new_count, content_blocked, message` | `service.py:55-66` |
| `app_settings` | `key, value` | `service.py:69-72` |
| `webhooks` | `id, url, event_type, enabled, ...` | `service.py:73-82` |

实测 22 篇文章的字段形状：

- `review_id` 形如 `MP_WXS_<bid>_<22 位不透明串>`，是微信读书的稳定 review id，**不是** `mid/idx`。
- `book_id` 形如 `MP_WXS_<bid>`；`bid` 是 `__biz` 做 Base64 解码后的十进制数字（`wechat_mp_fetcher.py:73-81`）。
- `publish_at` 是 Unix 秒（`wechat_mp_fetcher.py:171`）。
- `title`、`cover_url` 有值；`summary`、`original_id`、`author`、`content_html` 当前全为空。
- `url` 只有 1/22 有值；`raw_json.mpInfo` 只有 `payType/pic_url/title`，没有 `doc_url/originalId`。
- 因此 `article_url_from_mpinfo()` 对绝大多数文章返回空串（`wechat_mp_fetcher.py:123-136`）；原文 URL 需要额外调用 `/review/single` 补全（`wechat_mp_fetcher.py:338-358`、`service.py:888-898`）。

其他输出形式：

- RSS：`GET /feeds/<id>.xml`（`web_app.py:508-518`、`wechat_mp_fetcher.py:495-515`）。字段为 `title/link/pubDate/description/guid/content:encoded`；实测 22 条中 21 条 `link` 为空，`description`/`content:encoded` 为空。
- HTTP JSON：只有 `GET /api/health`、`GET /api/sources`、`GET /api/sources/<id>/status`、`GET /api/experience`、`GET /api/login/status`（`web_app.py:673-715`）。**没有文章列表 JSON API，也没有 JSON 写接口。**

## 4. 可调用接口与推荐集成方式

| 方式 | 稳定性 | 用途 | 注意 |
|---|---|---|---|
| `GET /api/health` | 高 | 判断 wechrss 是否可用、登录/风控/调度状态 | `web_app.py:685-706` |
| `GET /api/sources` | 高 | 查询当前监测的公众号 | 返回数组；`web_app.py:708-715` |
| `GET /api/sources/<id>/status` | 高 | 单号健康状态 | `web_app.py:679-683` |
| `GET /feeds/<id>.xml` | 高 | 读 RSS | 字段少；`web_app.py:508-518` |
| 表单 `POST /sources` | 低 | 加公众号 | 必须带进程级 CSRF token，返回 303/HTML，不是 JSON；`web_app.py:370-388,301-303` |
| CLI `bookid/resolve` | 高 | 只解析链接，不写 DB | `wechat_mp_fetcher.py:543-553,588-599` |
| CLI `list/sync` | 中 | 独立抓取并写指定 DB/feed | 需要凭证；不更新 `sources`，会与 Web 调度重复请求；不推荐 |
| Python 导入 `AppDB` | 高 | 程序化增删/查询 `sources` | 推荐用于写；`service.py:365-431` |
| 直接 SQLite | 高 | 只读镜像 `sources/articles` | 推荐用于读；stdlib `sqlite3` 即可 |

**推荐组合**：

1. **读**：我们的入库进程用 stdlib `sqlite3` 以只读 URI 打开 `data/wechat_mp.db`（WAL 下可并发读），读 `sources`/`articles`/`sync_runs`。当前数据量很小，开销可忽略。
2. **写（加公众号）**：独立桥接脚本用 wechrss 的 venv 运行，导入 `service.AppDB` 调 `add_source`。我们已验证：用 `python -I` + `sys.path.insert(0, r"E:\InfoHelper\wechrss-main")` 可以成功导入 `service`、`article_identity`；在临时 DB 上 `add_source` 成功、重复添加抛 `FetcherError`。
3. **同步**：`add_source` 会把 `enabled=1`、`next_sync_at=now` 写入；用户已运行的 Scheduler 每 30 秒轮询一次 `due_sources()`，会自动接手（`service.py:450-459,1112-1128`）。**不要在我们的进程里再建 `SyncService` 或 Scheduler**，否则会和用户实例并发抓取。

可复现命令：

```powershell
# 只解析链接（不写 DB）
E:\InfoHelper\wechrss-main\.venv\Scripts\python.exe `
  E:\InfoHelper\wechrss-main\wechat_mp_fetcher.py resolve --url "https://mp.weixin.qq.com/s/..."

# 只读查询 sources
E:\InfoHelper\wechrss-main\.venv\Scripts\python.exe -I -c `
  "import sqlite3; c=sqlite3.connect('file:E:/InfoHelper/wechrss-main/data/wechat_mp.db?mode=ro',uri=True); print(c.execute('select id,book_id,name,enabled,next_sync_at from sources').fetchall())"
```

桥接脚本的核心逻辑（放在我们项目里，不修改 wechrss）：

```python
import sys, time
sys.path.insert(0, r"E:\InfoHelper\wechrss-main")
from pathlib import Path
from service import AppDB
from article_identity import resolve_article_identity

db = AppDB(Path(r"E:\InfoHelper\wechrss-main\data\wechat_mp.db"))
ident = resolve_article_identity(link, timeout=20, browser_fallback=True)
existing = next((s for s in db.list_sources() if s.book_id == ident.book_id), None)
if existing:
    result = {"status": "exists", "source_id": existing.id, "book_id": existing.book_id}
else:
    src = db.add_source(source_value=ident.book_id, name=ident.account_name,
                        interval_minutes=360, rss_limit=50)  # 可配置；wechrss 最低 60
    result = {"status": "added", "source_id": src.id, "book_id": src.book_id}
```

> 说明：先 `resolve` 再按 `book_id` 添加，避免短链被重复请求两次。`add_source` 对 `book_id` 入参会把 `article_url` 留空；该字段不参与同步，只影响页面展示。

## 5. 能力核对

| 需求 | 能否 | 依据与说明 |
|---|---|---|
| 输入公众号/文章链接，解析并加入监测 | **能** | `resolve_article_identity()`（`article_identity.py:279-324`）+ `AppDB.add_source()`（`service.py:365-400`）。长链（含 `__biz`）零网络；`/s/<token>` 会抓公开页，失败时 Playwright 兜底（`article_identity.py:213-276`）。只接受 `mp.weixin.qq.com/s...`（`article_identity.py:61-71`）。 |
| 查询当前监测的公众号 | **能** | `GET /api/sources` 或只读 `sources` 表。 |
| 获取新文章 | **能，但需自己 diff** | wechrss 每次同步抓最近约 20 篇（`service.py:791-804`、`wechat_mp_fetcher.py:307-336`），按 `review_id` upsert（`service.py:815-824`、`wechat_mp_fetcher.py:453-480`）。没有“since cursor”接口；`sync_runs.new_count` 只有数量，`webhook new_articles` 也只有数量（`service.py:836-843,848-867`）。我们的入库程序应按 `review_id` 与自己的库对比，首次见到即 `new`。 |
| 检测旧文章正文变化 | **不能** | `fetch_content` 被强制为 0（`service.py:283-285`；表单也传 `False`，`web_app.py:376,422-425`）；README 明确不抓正文（`README.md:59,155,250-253`）；`content_html` 为空；没有正文 hash；最近 20 篇之外的旧文根本不会重抓。`save_article` 虽会在每次同步更新最近 20 篇的标题/封面/阅读数等元数据，但不产生 `updated` 事件。 |
| 可靠产生 `removed` 事件 | **不能** | 没有删除/下架检测；文章从最近 20 篇窗口掉出也不等于删除。 |
| 按公众号独立频率同步 | **能，但最低 60 分钟** | `add_source`/`update_source` 把 interval 限制在 60–10080 分钟（`service.py:380,404`）。当前是 360 分钟。 |

**旧文正文变化的合理补法**：不要改 wechrss。由我们的入库进程在拿到 URL 后，调用 wechrss 的 `fetch_public_article()`（`wechat_mp_fetcher.py:376-416`）抓 `#js_content`，规范化文本后算 SHA-256，定期复查。`fetch_public_article` 已会识别验证/风控标记并抛 `ContentBlockedError`。前提是 URL 已补全（见第 10 节）。

## 6. 监测状态与程序化增删

- 监测状态唯一来源：`data/wechat_mp.db` 的 `sources` 表。`.env` 只影响运行参数，不存公众号列表。
- 添加：`AppDB.add_source(source_value, name, interval_minutes, rss_limit)`（`service.py:365-400`）。
- 删除：`AppDB.delete_source(id, delete_articles=False)`（`service.py:423-431`）。
- 启停：`AppDB.set_enabled(id, enabled)`（`service.py:416-421`）。
- 修改名称/频率/条数：`AppDB.update_source(...)`（`service.py:402-414`）。
- **没有 JSON API**。HTTP 侧只有表单 POST，必须带 CSRF token；token 是进程级随机值，渲染在页面里（`web_app.py:125,258,301-303`）。若坚持走 HTTP，需要先 GET 页面正则取 `name="csrf" value="..."`，再 POST，并解析 303/HTML 错误；比直接调 `AppDB` 脆弱。
- 写入后不需要手动触发同步：`add_source` 写入 `next_sync_at=now`，运行中的 Scheduler 会在 ≤30 秒内排队（`web_app.py:741`、`service.py:1054,1112-1128`）。前提是 `credentials.configured=true` 且 `account_issue` 为空。
- 并发注意：SQLite WAL 允许“一写多读”；`open_db` 设置了 30 秒 busy timeout（`wechat_mp_fetcher.py:440-446`）。桥接进程应短生命周期、串行写，避免 `database is locked`。

## 7. Windows、依赖、登录、风控、稳定性

- 环境：用户 venv 为 **Python 3.12.10**；`requests/bs4/jinja2/dotenv/playwright` 均可导入；Playwright Chromium 已安装（`ms-playwright\chromium-1248`）。
- 登录：Web 页扫码登录**微信读书**，凭证存 `data/credentials.json`；`accessToken+vid` 可刷新时自动续期一次（`service.py:771-804`、`weread_auth.py:300-340`）。不是微信 cookie；解析公众号用公开文章页，不依赖登录。
- 风控：微信读书请求最小间隔 2 秒（`service.py:688`、`web_app.py:737`）；HTTP 429、`-2041` 等抛 `RiskControlError`，**不自动重试**（`wechat_mp_fetcher.py:274-302,153-161`）；公开文章页遇到 429/验证标记也直接停止（`article_identity.py:306-312`、`wechat_mp_fetcher.py:388-393`）。`account_issue` 为 `auth_expired`/`risk_control` 时 Scheduler 整体暂停（`service.py:832-835,1114`）。
- 稳定性风险：
  - 依赖非公开、可能变化的微信读书移动端接口。
  - 只抓最近约 20 篇；客户端离线久了会漏掉更早的新文章。
  - URL 补全默认关闭，且自动模式 5 篇/小时、随机公众号（`service.py:931-944`）；当前 1/22 有 URL。
  - 没有正文/正文 hash；`updated` 事件无法从 wechrss 获得。
  - 自动同步最低 60 分钟一次；当前 360 分钟。
  - 与本机 wechrss 版本/DB schema 强耦合；升级 4.2.0 后需重新核对。
  - 管理端当前无鉴权（仅回环）。若改 `BIND_ADDRESS` 或加反向代理，必须设 `ADMIN_PASSWORD`。
  - 小 bug：`/statistics` 调用不存在的 `self.db.get_statistics()`（`web_app.py:404`，`service.py:633` 只有 `get_stats`），实测返回 500；不影响同步/API。

## 8. 映射到我们的 `account` / `article` / `feed`

| 我们的字段 | wechrss 来源 | 说明 |
|---|---|---|
| `account.channel` | 固定 `'wechat'` | |
| `account.account_key` | `sources.book_id`（`MP_WXS_<bid>`） | 稳定、唯一。若要原始 `__biz`，可 `base64.b64encode(str(bid).encode())` 反推；建议直接用 `book_id`。 |
| `account.display_name` | `sources.name` / `ArticleIdentity.account_name` / `book_id` | 长链添加时 wechrss 的 `name` 为空（实测），必须回退。 |
| `account.created_at` | 我们首次镜像时间 | |
| `article.dedupe_key` | `articles.review_id` | **推荐**。wechrss 不暴露 `mid/idx`；`review_id` 在同一公众号内稳定唯一。若坚持 `biz:mid:idx`，只能在 URL 补全后从 URL 取，且 URL 后到会导致 key 变化。 |
| `article.url` | `articles.url` | **经常为空**；必须先补全再发布，否则终端拿不到原文链接。 |
| `article.title` | `articles.title` | |
| `article.content_hash` | 我们计算 | wechrss 完全没有正文/hash。 |
| `article.first_seen_at` | 我们首次见到该 `review_id` 的时间 | |
| `article.updated_at` | 正文 hash 变化时间 | 无变化不更新。 |
| `article.last_checked_at` | 最近一次正文复查时间 | |
| `feed.kind` | `new` / `updated` | `removed` 无可靠来源。 |

**事件产生规则**：

- `new`：我们的 `article` 表里没有该 `(account_id, review_id)`，插入并写一条 `feed(kind='new')`。
- `updated`：已有文章且新算出的 `content_hash` 非空、与旧值不同；更新 `article` 并写 `feed(kind='updated')`。
- 内容没变：只更新 `last_checked_at`，不写 `feed`。
- `removed`：wechrss 不提供，暂不产生。

**正文 hash 规范化建议**（排除阅读量等动态内容）：

1. 先确保 `article.url` 非空；用 `fetch_public_article(url)` 取 `#js_content`（或 `.rich_media_content`）的 HTML。
2. BeautifulSoup 解析；删除 `script/style/iframe/object/embed/form`。
3. 若存在，再删除评论/点赞/分享/标签/二维码等动态区域：`#js_like_area`、`.rich_media_tool`、`#js_comment_area`、`.discuss_container`、`#js_tags`、`.qr_code_pc`、`#js_pc_qr_code`、`mp-common-*`。
4. 取文本：`text = soup.get_text(" ", strip=True)`；`text = re.sub(r"\s+", " ", text).strip()`。
5. `content_hash = sha256(text.encode("utf-8")).hexdigest()`。
6. 不要 hash 整个页面 HTML；阅读量/点赞数通常在 `#js_content` 之外，选择正文节点即可排除。若未来正文节点内出现动态计数，先按选择器删除再 hash。标题变化可另做比较，或把标题并入 hash（需团队拍板）。
7. 发布时间：`publish_at` 是 Unix 秒，转 `datetime.fromtimestamp(ts, tz=timezone(timedelta(hours=8))).isoformat()`。注意我们的 `article` 表目前**没有** `published_at` 列；若终端需要按发布时间展示，需要加列或另存。

## 9. 适配器接口草案

### 9.1 `POST /v1/accounts`

请求：`{"link": "https://mp.weixin.qq.com/s/..."}`

流程：

1. 校验 scheme/host/path（复用 `_validate_wechat_url` 的规则：只接受 `mp.weixin.qq.com/s...`）。
2. 在线程池/`asyncio.to_thread` 中运行桥接脚本，硬超时 60–90 秒（短链 HTTP + Playwright 兜底可能较慢）。
3. 桥接脚本：`resolve_article_identity()` → 查 `list_sources()` 是否已有该 `book_id` → 没有则 `add_source(book_id, name, interval_minutes=360)`（可配置，最低 60）。
4. 我们的服务端 upsert 自己的 `account` 行（`channel='wechat'`、`account_key=book_id`、`display_name`）。
5. 返回 201 或 200；同步由运行中的 Scheduler 在 ≤30 秒内接手，**不要同步等待首次同步**。

响应示例：

```json
{"ok": true, "account": {"channel": "wechat", "key": "MP_WXS_3073501248", "name": "..."},
 "wechrss": {"source_id": 3, "status": "added"}, "sync": "queued"}
```

错误映射：

| 情况 | HTTP | code |
|---|---|---|
| 链接不是 `mp.weixin.qq.com/s...` | 400 | `invalid_link` |
| 公开页 429/要求人工验证 | 502 | `wechrss_verification_required` |
| 公开页抓取失败/浏览器失败 | 502 | `wechrss_resolve_failed` |
| 桥接超时 | 504 | `wechrss_timeout` |
| 桥接导入失败（路径/版本变化） | 503 | `wechrss_adapter_error` |
| wechrss 进程未运行但 DB 可写 | 201 + warning | `wechrss_offline`（能加，但不会同步） |
| SQLite 锁/忙 | 503 | `wechrss_busy` |
| 已存在 | 200（幂等）或 409 | `already_exists` |
| 账号登录过期/风控 | 201 + warning，或 503 | `wechrss_account_issue` |

重复添加建议做成**幂等**：先查 `book_id` 是否存在；存在就返回 200，避免终端重试变成 409。若产品上想明确提示，也可 409，但要保证客户端可重试。

### 9.2 `GET /v1/articles?account=...&cursor=...&limit=...`

1. 先在我们的 `account` 表按 `account_key`（建议 `MP_WXS_<bid>`）查找。
2. **找不到 → 404 `account_not_registered`**，不自动添加（满足“未添加公众号返回错误”的新需求）。
3. 找到 → 按现有架构返回 `feed.seq > cursor` 的事件；`next_cursor`、`has_more` 逻辑不变。
4. 账号已注册但尚未入库任何文章 → 200、`count=0`、`next_cursor=cursor`、`latest_ingested_at=null`；可加 `account_ready=false`，不要返回 404。
5. **请求路径不要访问 wechrss**；只用我们自己的库，保证终端查询不受 wechrss 风控/登录影响。

### 9.3 入库 worker

- 每 10–30 秒只读 wechrss DB：`sources`（enabled）+ `articles`（按 `book_id`）。
- 对每个 `review_id` 做 upsert；首次插入产生 `new`；正文 hash 变化产生 `updated`。
- 可选：正文 hash 只对“新文章 + 到期复查的旧文章”执行，限速（≥2 秒/请求）、每天每号限量，并识别风控标记后暂停。
- wechrss 不可用时：记录日志、指数退避；终端的 `/v1/articles` 仍可返回已入库数据。
- 可选：读取 `sync_runs` 判断同步状态；`webhook new_articles` 可作唤醒信号，但只有数量，不能替代 diff。

### 9.4 失败/超时/重复添加的约定

- 桥接进程必须可被硬超时 kill；不要在 FastAPI 事件循环里直接跑同步阻塞解析。
- 所有桥接写操作串行化（进程内锁），避免并发 `add_source` 触发 SQLite 锁。
- `add_source` 仍可能抛“已存在”；捕获并转成幂等结果。
- wechrss 升级/路径变化导致导入失败时，`/v1/accounts` 返回 503 `wechrss_adapter_error`，并记录明确日志；`/v1/articles` 不受影响。
- 不要在 wechrss 已运行时启动第二个 `web_app.py`、第二个 Scheduler，或调用 CLI `sync` 写同一个 DB。

## 10. 未知点与需要拍板

1. **URL 补全策略（最大阻塞）**：当前 1/22 有 URL。是启用 wechrss 的 `backfill_enabled=1`（5 篇/小时、随机公众号），还是由我们的桥接进程按需调 `/review/single`？后者更快但更接近风控，需要用户同意请求预算。
2. **正文拉取与存储**：只算临时 hash，还是保存正文？复查频率、每天每号上限、遇到验证后的暂停策略。现有架构说“不做正文长期存储”，需要确认 hash 校验是否例外。
3. **同步频率**：wechrss 最低 60 分钟；当前 360 分钟。终端能接受“新文章最多 6 小时延迟”吗？是否需要由终端触发手动同步（HTTP 表单 POST 需要 CSRF，或改 DB 的 `next_sync_at`）？
4. **去重键**：坚持 `biz:mid:idx`，还是接受 `review_id`？后者是 wechrss 唯一稳定可用的标识，推荐。
5. **发布时间**：我们的 `article` 表没有 `published_at`；终端是否要按发布时间排序/展示？要就要加列。
6. **`removed` 事件**：是否必须？若必须，需要额外的“文章 URL 复查 + 404/删除页识别”，不是 wechrss 现成能力。
7. **display_name 回退**：长链添加时 wechrss `name` 为空，用 `book_id` 还是让终端再传名称？
8. **account 参数格式**：终端用 `MP_WXS_<bid>` 还是原始 `__biz`？建议前者，必要时服务端同时接受两种。
9. **是否允许我们写 wechrss 的 DB/设置**：加公众号、改 interval、开 backfill 都会写 `data/wechat_mp.db`。若不允许，只能走带 CSRF 的表单 POST，稳定性更差。
10. **版本锁定**：当前按 4.2.0 核对；wechrss 升级后 `sources/articles` schema 或 API 可能变化，需要适配器启动时做健康检查并告警。

> 附：精确函数签名、异常、URL 补全/正文抓取示例、限流与并发写策略见 `docs/wechrss-adapter-notes.md`。
