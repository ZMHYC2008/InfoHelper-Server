# wechrss 适配器调用说明（WechRss 4.2.0）

> 根目录：`E:\InfoHelper\wechrss-main`
> 解释器：`E:\InfoHelper\wechrss-main\.venv\Scripts\python.exe`（Python 3.12.10）
> 原则：读用只读 SQLite；写用一次性 bridge；不启动第二个 Scheduler；不修改 wechrss 源码/数据。
> 验证说明：已实测导入、长链离线解析、临时 DB 上 `add_source`/重复添加、只读查询。`/review/single` 与正文抓取部分为静态分析，未对用户账号额外发请求。

## 1. 链接解析 `resolve_article_identity`

签名（`article_identity.py:279-285`）：

```python
resolve_article_identity(
    url: str, *,
    timeout: float = 20.0,
    browser_fallback: bool = True,
    session: requests.Session | None = None,
) -> ArticleIdentity
```

返回 `ArticleIdentity`（`article_identity.py:30-42`）：

| 字段 | 含义 |
|---|---|
| `article_url` | 传入的原始链接 |
| `resolved_url` | 重定向后的最终链接 |
| `biz` | URL/HTML 中的 `__biz` 原值（Base64） |
| `bid` | `__biz` Base64 解码后的十进制公众号 ID |
| `book_id` | `MP_WXS_<bid>`，wechrss 的稳定公众号 key |
| `title` | 文章标题（短链 HTML 解析时可能有） |
| `account_name` | 公众号名称（短链 HTML 解析时可能有；长链通常为空） |
| `method` | `url-query` / `html-biz` / `html-msg-link` / `browser-window-biz` 等 |

异常：主要抛 `ArticleIdentityError`（`article_identity.py:26`）。包括：

- 非 `http/https`、非 `mp.weixin.qq.com`、路径不以 `/s` 开头（`61-71`）。
- 公开页 HTTP 429（`306-307`）或命中验证/风控文案（`311-312`）。
- HTML/浏览器都找不到 `biz`/`msg_link`（`324`）。
- Playwright 未安装或浏览器失败（`216-219,250-253`）。

网络/超时：

- **长链**（含 `__biz` 或 `biz` 查询参数）零网络，直接返回 `method="url-query"`（`288-292`）。
- **短链** `/s/<token>` 会 `requests.get(..., timeout=timeout)` 抓公开页（`294-313`）；失败且 `browser_fallback=True` 时用 Playwright 兜底。
- `timeout` 控制 requests 超时；Playwright 使用 `max(timeout*1000, 5000)` 毫秒（`221`），另加 800ms 等待和 5s `inner_text` 超时。**没有整体硬超时**，桥接层应自己包 `subprocess.run(timeout=60~90)` 或 `concurrent.futures` 超时。
- 默认 `browser_fallback=True` 时，底层 `requests.RequestException` 会被吞掉并转浏览器回退；最终通常仍以 `ArticleIdentityError` 报出。

最小示例：

```python
import sys
sys.path.insert(0, r"E:\InfoHelper\wechrss-main")
from article_identity import resolve_article_identity, ArticleIdentityError

try:
    ident = resolve_article_identity(link, timeout=20, browser_fallback=True)
    print(ident.book_id, ident.account_name, ident.title, ident.method)
except ArticleIdentityError as exc:
    print("解析失败:", exc)
```

## 2. 添加公众号 `AppDB.add_source`

签名（`service.py:365-366`）：

```python
AppDB.add_source(
    *, source_value: str, name: str = "",
    interval_minutes: int = 360,
    fetch_content: bool = False,
    rss_limit: int = 50,
) -> Source
```

行为：

- `source_value` 是 `http(s)` 时，内部调用 `resolve_article_identity`，取 `book_id`，`article_url=source_value`；若 `name` 为空则用 `identity.account_name`（`367-376`）。
- 否则按 `normalize_book_id` 处理，只接受 `MP_WXS_<数字>` 或纯数字（`377-379`；`wechat_mp_fetcher.py:92-101`）。
- `interval_minutes` 限制 60–10080；`rss_limit` 限制 10–500（`380-381`）。
- 插入 `sources`：`enabled=1`、`fetch_content=0`、`last_status='never'`、`next_sync_at=now`（`383-397`）。
- 返回 `Source` dataclass（`service.py:87-108`）：`id, book_id, name, article_url, enabled, fetch_content, sync_interval_minutes, rss_limit, last_sync_at, next_sync_at, last_status, last_error, created_at, updated_at, article_count, last_success_at, last_new_at, feed_verified_at, last_feed_request_at, feed_token`。

异常：

- **重复添加**：捕获 `sqlite3.IntegrityError`，抛 `FetcherError("公众号 <book_id> 已存在")`（`service.py:395-396`）。异常类就是 `wechat_mp_fetcher.FetcherError`，没有专门的 DuplicateError；按消息/先查 `list_sources()` 判断更稳。
- 链接解析失败：`ArticleIdentityError` 被包装成 `FetcherError`（`370-372`）。
- `book_id` 格式错误：`FetcherError`（`normalize_book_id`）。
- 参数不是可转 int：`ValueError`。
- 数据库忙：`sqlite3.OperationalError: database is locked`。

运行时安全：

- **可以**在 `web_app.py` 运行时调用。DB 是 WAL；`open_db` 设置 `timeout=30` 秒 busy timeout（`wechat_mp_fetcher.py:440-446`），`AppDB.connect()` 每次操作都会 `open_db`（`service.py:292-296`）。
- `add_source` 先在网络阶段完成解析，再打开写连接（`367-382`），不会在持有写事务时做网络 I/O。
- 建议我们这边串行化写操作（进程内锁 + 可选文件锁），不要并发 `add_source`。
- `AppDB(path)` 的 `__init__` 会执行 schema/迁移并写 DB（`service.py:263-290`），只用于写；只读请用原始 sqlite3。
- 不要从短生命周期 bridge 调 `SyncService.queue_sync()`：它会启动 daemon 工作线程（`service.py:716-728`），进程退出后同步可能被中断。`add_source` 已把 `next_sync_at` 设为当前时间，运行中的 Scheduler 会在 ≤30 秒内接手。

## 3. 补全文章 URL（`/review/single`）

底层入口（`wechat_mp_fetcher.py:354-358`）：

```python
WeReadMobileClient(access_token, vid, *, timeout=20.0, min_interval=2.0,
                   version_headers=None)
    .resolve_article_url(review_id: str) -> str
```

它调用 `get_review_single(review_id)`（`338-352`），请求 `/review/single`，参数为 `reviewId, commentsCount=10, commentsDirection=0, likesCount=10, likesDirection=0, synckey=0`；然后用 `article_url_from_mpinfo(mp_info, review)`（`123-136`）依次找 `doc_url/docUrl/url/originalId`，找不到返回 `""`。

凭证：`CredentialStore(path).get_record() -> WeReadCredentials`（`service.py:158-175`），提供 `accessToken`、`vid`；未登录抛 `FetcherError("尚未登录微信读书...")`。

异常：

- `FetcherError`：缺少 accessToken、VID 非数字、其他微信读书错误码。
- `AuthExpiredError`：HTTP 401/403（`wechat_mp_fetcher.py:277-278`）或 JSON `errcode=-2012`（`153-158`）。
- `RiskControlError`：HTTP 429（`279-280`）或 JSON `errcode=-2041/-2010`（`159-160`）。
- `requests.RequestException`：网络/超时（`_get_json` 未包装）。

最小示例（给定 `review_id`，返回 URL 并写回）：

```python
import sys
sys.path.insert(0, r"E:\InfoHelper\wechrss-main")
from pathlib import Path
from service import AppDB, CredentialStore
from wechat_mp_fetcher import WeReadMobileClient

db = AppDB(Path(r"E:\InfoHelper\wechrss-main\data\wechat_mp.db"))
rec = CredentialStore(Path(r"E:\InfoHelper\wechrss-main\data\credentials.json")).get_record()
client = WeReadMobileClient(rec.accessToken, rec.vid, timeout=20, min_interval=2.0)
url = client.resolve_article_url(review_id)      # -> str，可能为 ""
if url:
    db.set_article_url(review_id, url)           # service.py:516-520
```

高层封装：

- `SyncService.resolve_article_url(review_id) -> str`（`service.py:888-898`）：先查 DB，已有 URL 直接返回；否则解析、写回；空 URL 抛 `FetcherError`。内部 `_resolve_url_with_auto_refresh`（`869-886`）会做一次自动续期，并在 `RiskControlError`/`AuthExpiredError` 时写 `account_issue`（会暂停运行中的 Scheduler）。
- `SyncService.backfill_source_urls(source_id, limit=5) -> (resolved, failed)`（`900-929`）：按 source 批量补全，取 `missing_url_articles` 最多 20 篇；内部 `_lock` 只在本进程内有效，跨进程不共享；部分失败后认证/风控会抛私有 `_PartialBackfillError`。
- 没有“只给 book_id 的单篇解析”入口；要么先选出 `review_id`，要么走 source 批量。

## 4. 抓正文 `fetch_public_article`

签名与返回（`wechat_mp_fetcher.py:376-416`）：

```python
fetch_public_article(url: str, *, timeout: float = 20.0) -> dict
# 返回 {"url": 最终URL, "title": str, "author": str, "content_html": str}
```

- `content_html` 是 `#js_content`（或 `.rich_media_content`）的 **HTML 字符串**，已删除 `script/style/iframe/object/embed/form`，并把 `data-src/data-original` 补到 `img.src`（`390-408`）。
- 不使用微信读书凭证，只用浏览器 UA + Referer 访问公开文章页（`379-385`）。
- 没有内置限速。

异常：

- `FetcherError`：URL 不是 `http(s)`（`377-378`）。
- `ContentBlockedError`：命中 `CHALLENGE_MARKERS`（“当前环境异常”“完成验证后即可继续访问”“访问过于频繁”“操作频繁”，`373`）或找不到 `#js_content`（`388-393`）。
- `requests.HTTPError` / `requests.RequestException`：HTTP 非 2xx（含 429）或网络错误；`raise_for_status()` 在风控文案检查之前（`385-386`），所以 **429 会以 requests.HTTPError 抛出**，不是 ContentBlockedError。

最小示例：

```python
import sys
sys.path.insert(0, r"E:\InfoHelper\wechrss-main")
from wechat_mp_fetcher import fetch_public_article, ContentBlockedError

try:
    art = fetch_public_article(url, timeout=20)
    html = art["content_html"]     # 再做规范化 + SHA-256
except ContentBlockedError as exc:
    ...  # 停止/退避，不绕过验证
```

## 5. 修改同步周期与 backfill 开关

- **同步周期**：`AppDB.update_source(source_id, *, name, interval_minutes, fetch_content, rss_limit, enabled=None)`（`service.py:402-414`）。限制 60–10080 分钟；`fetch_content` 恒为 0；必须传入当前 `name/rss_limit`（它会整体更新这些字段）。
- `update_source` **不会**改 `next_sync_at`，新周期在下次同步完成后生效。想立即重排：`AppDB.set_enabled(source_id, True)`（`416-421`，启用时把 `next_sync_at` 设为 now），或直接 `UPDATE sources SET next_sync_at=?`。
- **backfill 开关**：`Scheduler.set_backfill_enabled(bool)` 写 `app_settings` 键 `backfill_enabled`（`'1'/'0'`）；`Scheduler.set_backfill_interval(minutes)` 写 `backfill_interval_minutes`（60–10080）（`service.py:1072-1078`）。
- 重要：运行中的 Scheduler 只在 `__init__` 读取这些值（`service.py:1055-1058`）。**从另一个进程直接写 `app_settings` 不会改变正在运行的实例**；要让用户当前实例生效，需走 HTTP 表单 `POST /settings/backfill`（`web_app.py:586-596`，带 CSRF）或重启 wechrss。`scheduler_enabled` 同理（`POST /settings/scheduler`，`web_app.py:580-584`）。
- 相关设置键：`backfill_enabled`、`backfill_interval_minutes`、`backfill_last_run_at`、`backfill_last_result`、`scheduler_enabled`、`public_base_url`、`account_issue`、`onboarding_source_id`。

## 6. 只读 SQLite 推荐写法

```python
import sqlite3
uri = "file:E:/InfoHelper/wechrss-main/data/wechat_mp.db?mode=ro"
conn = sqlite3.connect(uri, uri=True, timeout=30)
conn.row_factory = sqlite3.Row
conn.execute("PRAGMA query_only=ON")
```

- **不要**用 `immutable=1`：DB 是活的 WAL；`mode=ro` 可正常读到当前内容。
- 不要删除/移动 `-wal`、`-shm`；不要在运行中复制替换主 DB 文件。
- Windows 路径建议用正斜杠或 `Path(...).as_posix()`。

查询：

```sql
SELECT id, book_id, name, article_url, enabled, sync_interval_minutes, rss_limit,
       last_sync_at, next_sync_at, last_status, last_error, created_at, updated_at,
       last_success_at, last_new_at, feed_verified_at, last_feed_request_at
FROM sources ORDER BY id;

SELECT review_id, book_id, title, summary, cover_url, url, publish_at,
       original_id, read_num, like_num, author, content_html, raw_json, fetched_at
FROM articles WHERE book_id = ? ORDER BY publish_at DESC;

SELECT id, source_id, started_at, finished_at, status, received, new_count,
       content_blocked, message
FROM sync_runs WHERE source_id = ? ORDER BY id DESC LIMIT 20;
```

注意：`content_html` 当前为空；`url` 常为空；`fetched_at` 是“最近一次被同步看到”的时间（每次同步会更新最近约 20 篇），**不能**当作首次入库时间；判断新文章用 `review_id` 是否已在我们自己的库中。

## 7. 频率限制与暂停

- `/review/single`：`RateLimiter` 默认最小间隔 2 秒（`wechat_mp_fetcher.py:227-240`），`SyncService` 强制不低于 2 秒（`service.py:688`）。
- **重要陷阱**：限流器是**每个 `WeReadMobileClient` 实例**的，且首次调用立即发请求（`RateLimiter.wait` 在 `last=0` 时直接返回）。`SyncService._client_for()` 每次解析都新建 client（`service.py:761-769`），`backfill_source_urls` 逐篇调用时会反复新建 client，因此 **wechrss 自己的 2 秒限速在批量补全时并未真正跨篇生效**，可能短时间连发多次 `/review/single`。
- 建议：我们自己的 bridge 复用**同一个** client 做批量解析，并在每次调用之间显式 `time.sleep(2~5)`；或者只在 web_app 空闲时补全，避免与其同步并发。跨进程没有共享的限流器，需要文件锁/全局时间戳。
- 正文抓取 `fetch_public_article` 没有内置限速。建议每次间隔 ≥5–10 秒并加抖动，按天限量；公开页比微信读书接口更容易触发验证。
- 识别与暂停：
  - 微信读书：HTTP 401/403 → `AuthExpiredError`；HTTP 429 → `RiskControlError`；JSON `-2012` → `AuthExpiredError`；`-2041/-2010` → `RiskControlError`；其他非零码 → `FetcherError`（`wechat_mp_fetcher.py:153-161,274-302`）。
  - 公开页：`ContentBlockedError`（验证/风控文案或无 `#js_content`）；`resolve_article_identity` 对 429/验证文案抛 `ArticleIdentityError`（`article_identity.py:306-312`）。
  - 命中后停止任务，记录退避（如 30–60 分钟），把 `wechrss_account_issue` 作为状态上报；不要自动重试、不要轮换代理/高频重试。若用 `SyncService`，它会把 `account_issue` 设为 `auth_expired`/`risk_control`，运行中的 Scheduler 会暂停（`service.py:832-835,881-885,1114`）。

## 8. import 副作用与避免第二个 Scheduler

- `import service`：只导入模块、定义类；**不会**建 DB 连接、不会启动线程、不会启动 Scheduler。
- `import wechat_mp_fetcher` / `article_identity` / `weread_auth`：模块级常量/类定义；CLI 入口在 `if __name__ == "__main__"` 下（`wechat_mp_fetcher.py:616-617`），import 不会执行。
- `AppDB(path)`：`__init__` 会执行 schema/迁移并写 DB（`service.py:263-290`）；只读场景不要实例化，直接用 sqlite3。
- `SyncService(db, creds)`：`__init__` 只建锁（`service.py:686-696`）；**`queue_sync()` 会启动 daemon 线程**（`716-728`）。短生命周期 bridge 不要调 `queue_sync`，也不要调 `sync_source`。
- `Scheduler.start()` 会启动 daemon 线程（`1062-1067`）；`web_app.build_runtime()`/`main()` 会启动 Scheduler + WSGI（`729-767`）。我们的服务端**不要** import/调用这些。
- 结论：bridge 只做“解析/添加/单篇 URL/正文”这类一次性操作，然后退出；调度器始终只有用户已运行的 web_app 一个。

## 9. web_app 运行时写 DB 的安全性

- WAL 模式：多读一写；读写互不阻塞。`open_db` 设置 `timeout=30` 秒（`wechat_mp_fetcher.py:442`），`AppDB.connect()` 每次操作都重新 `open_db`（`service.py:292-296`），所以写冲突会等待最多 30 秒。
- 丢数据风险低：SQLite 事务保证；wechrss 的同步写是短事务（约 20 篇一次提交，`service.py:817-823`），我们的 `add_source` 是单条 INSERT。
- 风险主要是 `sqlite3.OperationalError: database is locked`（长事务超过 30 秒）。建议：
  - 我们这边用单写者锁（进程内 `threading.Lock` + 可选文件锁）；
  - 捕获 `OperationalError`，按 0.5/1/2 秒退避重试 3 次；
  - 不要在持有写事务时做网络请求（`add_source` 已避免；自己写 SQL 时也遵守）；
  - 不要在运行中复制/替换 DB 或删除 WAL；备份用 `/settings/backup` 或 sqlite3 backup API；
  - 只读连接用 `mode=ro`，避免 `AppDB.connect()` 每次都跑 `PRAGMA journal_mode=WAL`/`CREATE TABLE IF NOT EXISTS`（`wechat_mp_fetcher.py:440-446`、`service.py:292-296`）。

## 10. 版本耦合与升级风险

- 当前按 **4.2.0** 核对（`VERSION:1`、`/api/health.version`）。`AppDB`、`SyncService`、`Scheduler`、`resolve_article_identity`、`fetch_public_article`、`articles/sources` schema 都是**内部实现，不是公开契约**。
- 升级可能改变：`review_id` 格式、`mpInfo` 字段（当前只有 `payType/pic_url/title`）、`fetch_content` 策略、函数签名/位置、设置键。
- bridge 启动时应做健康检查：
  - `VERSION == "4.2.0"`（或按允许范围）；
  - `PRAGMA table_info(sources)` / `table_info(articles)` 含预期列；
  - 能 import 所需符号；否则返回 `wechrss_adapter_error`，不要“带病”运行。
- 把 `review_id` 当作不透明字符串；不要依赖 `content_html`（当前恒为空）；不要假设 `url` 一定有值。
- 外部微信读书/微信接口也不稳定；如果 wechrss 后续提供正式 JSON API，应优先迁移过去并弃用 bridge。

## 11. 作者与摘要（单篇实测补充）

> 实测方式：只读 DB 选 1 篇文章，调用一次 `/review/single`；第一次因缺少 profile headers 返回 401，补上后成功。只记录字段名/长度，未记录字段内容或凭证。

### 11.1 `/review/single` 的实际结构

顶层：`dislikeCount, review, reviewId, synckey`。

`review` 的键：`author(dict), belongBookId, book, bookId, content(str, 实测 0 字), createTime, flag, isCollected, isDislike, isLike, isReposted, mpInfo, reviewId, score, topics, type, userVid`。

`mpInfo` 的键：`avatar, content(str, 实测 60 字), coverBoxInfo, doc_url(str, 实测 192 字), inner, likeNum, mp_name(str, 实测 4 字), originalId(str, 实测 22 字), payType, pic_url(str, 实测 160 字), readNum, synckey, time, title(str, 实测 23 字)`。

结论：

- **没有** `abstract`/`summary`/`digest` 这些键；文章摘要就是 **`mpInfo.content`**（wechrss 的 `_article_from_entry` 也把它当 `summary`，`wechat_mp_fetcher.py:176`）。
- **公众号名称**是 `mpInfo.mp_name`；wechrss 的 `Article.author` 就取这个字段（`wechat_mp_fetcher.py:183`），所以 wechrss 的 `author` 语义是“公众号名称”，不是文章署名作者。
- `review.author` 是 **dict**（微信读书用户对象，未展开），不是文章作者；wechrss 不使用它。
- `review.content` 是微信读书评论正文（样本为空），不是文章摘要。
- `/review/single` 还提供 `doc_url`、`originalId`、`time`、`pic_url`、`readNum/likeNum`；比 `/mp/chapters` 丰富得多。
- wechrss 只用 `review.mpInfo` 拼 URL（`wechat_mp_fetcher.py:354-358`），**没有把 `mpInfo.content`/`mp_name` 持久化**；`save_article` 的 summary/author 来自 `/mp/chapters`，而该接口当前不返回这些字段。所以“响应里有、wechrss 没存”成立。

### 11.2 关键坑：必须带 eink profile 的 version headers

- 直接 `WeReadMobileClient(rec.accessToken, rec.vid)` 调 `/review/single`，实测 **HTTP 401**（会误判为 token 过期）。
- 加上 `WeReadAuthClient().version_headers()` 后成功。`SyncService._client_for()` 正是这么做的（`service.py:761-769`：`record.profile.startswith("eink")` 时传入）。
- 桥接必须写：

```python
from weread_auth import WeReadAuthClient
ac = WeReadAuthClient(timeout=20)
vh = ac.version_headers() if rec.profile.startswith("eink") else None
client = WeReadMobileClient(rec.accessToken, rec.vid,
                            timeout=20, min_interval=3.0, version_headers=vh)
```

### 11.3 一次性 bridge 取 author/summary 并写我们自己的 DB

我们的 `article` 表当前没有 `author`/`summary` 列，需要加列或 side table；**不要写 wechrss**。

```python
import sys, time
sys.path.insert(0, r"E:\InfoHelper\wechrss-main")
from pathlib import Path
from service import CredentialStore
from weread_auth import WeReadAuthClient
from wechat_mp_fetcher import WeReadMobileClient, article_url_from_mpinfo

rec = CredentialStore(Path(r"E:\InfoHelper\wechrss-main\data\credentials.json")).get_record()
ac = WeReadAuthClient(timeout=20)
client = WeReadMobileClient(
    rec.accessToken, rec.vid, timeout=20, min_interval=3.0,
    version_headers=ac.version_headers() if rec.profile.startswith("eink") else None,
)

def fetch_meta(review_id: str) -> dict:
    payload = client.get_review_single(review_id)      # 复用同一 client
    review = payload.get("review") if isinstance(payload.get("review"), dict) else payload
    mp = review.get("mpInfo") if isinstance(review.get("mpInfo"), dict) else {}
    return {
        "summary": str(mp.get("content") or review.get("content") or "").strip(),
        "author_name": str(mp.get("mp_name") or mp.get("mpName") or "").strip(),  # 公众号名
        "title": str(mp.get("title") or review.get("title") or "").strip(),
        "url": article_url_from_mpinfo(mp, review),
        "publish_at": int(mp.get("time") or review.get("createTime") or 0),
        "cover_url": str(mp.get("pic_url") or mp.get("picUrl") or ""),
        "original_id": str(mp.get("originalId") or ""),
    }

meta = fetch_meta(review_id)
if meta["summary"]:
    # UPDATE article SET summary=?, author=? ... WHERE account_id=? AND dedupe_key=?
    pass
time.sleep(3)   # 每篇之间至少 3 秒 + 抖动
```

异常：

- `FetcherError`：未登录、VID 非数字、其他微信读书错误码。
- `AuthExpiredError`：HTTP 401/403 或 JSON `-2012`。
- `RiskControlError`：HTTP 429 或 JSON `-2041/-2010`。
- `requests.RequestException`：网络/超时。

限速与失败处理：

- **复用同一个 client**；`RateLimiter` 是每实例的，首次调用立即发，后续才按 `min_interval` 间隔。每篇再显式 `sleep(3)` + 抖动；不要每篇新建 client。
- 401/风控时停止并上报，不要在我们的 bridge 里自动续期（续期会写 `credentials.json`，属于修改 wechrss 数据）。若用户明确同意，可调 `SyncService.refresh_credentials()` 后重试一次；否则让用户在 wechrss 设置页刷新。
- 一次 `/review/single` 同时拿到 URL + 摘要 + 公众号名；如果文章 URL 还缺，这是最省请求的方式。

### 11.4 公开页 meta 方案与风险比较

`fetch_public_article()` 返回的 `author` 来自 `#js_name`/`.rich_media_meta_nickname`（`wechat_mp_fetcher.py:409-415`），也是**公众号名称**；它返回正文 `content_html`，不返回 `meta description`。若只要 meta，需要我们自己写一个小函数（wechrss venv 已有 requests+bs4）：

- `meta[name=description]` / `meta[property=og:description]` → 摘要；
- `meta[name=author]` / `meta[property=og:article:author]` → 作者（通常是公众号名）；
- `#js_author_name` → 文章署名作者（若页面存在）；
- `#js_name` → 公众号名；
- `#activity-name` / `meta[property=og:title]` → 标题；
- **不要解析/保存 `#js_content`**。

风险比较：

| 方案 | 风险 | 请求量 | 适用 |
|---|---|---|---|
| `/review/single` | 微信读书账号级风控（401/429/-2041），但 wechrss 本来就用它补 URL | 1 次/篇，同时拿 URL+摘要+公众号名 | **首选** |
| 公开页 meta | 微信公开页 IP 级反爬/验证；不碰微信读书账号 | 1 次/篇，且多数文章仍要先调 `/review/single` 拿 URL，等于多一次 | 仅当需要“署名作者”或 `/review/single` 不可用 |

结论：优先 `/review/single`；公开页 meta 只作为补充。公开页抓取间隔 ≥5–10 秒、按天限量，遇验证即停。

### 11.5 字段语义与落库建议

| 目标字段 | 来源 | 说明 |
|---|---|---|
| `article.summary` | `mpInfo.content` | 样本 60 字；可能为空 |
| `article.author` | `mpInfo.mp_name` | 语义是公众号名称，与 `account.display_name` 相同；若要“文章署名作者”，需公开页 `#js_author_name`/meta，且可能取不到 |
| `article.title` | `mpInfo.title` | |
| `article.url` | `article_url_from_mpinfo(mp, review)` | 优先 `doc_url` |
| `article.published_at` | `mpInfo.time` | Unix 秒；我们的表需新增列 |
| `article.cover_url` | `mpInfo.pic_url` | 可选新增列 |
| `article.original_id` | `mpInfo.originalId` | 可选 |
| `readNum`/`likeNum` | `mpInfo.readNum/likeNum` | 动态，不要参与 hash |

- 若产品要“文章署名作者”而非公众号名，建议明确定义；`/review/single` 没有可靠的署名字段，公开页 `#js_author_name` 也不保证存在。
- 不推荐让终端自己提取作为主方案：我们的 `url` 常为空，终端可能拿不到页面；多客户端会放大请求量且无法统一限速。终端在已有 URL 时可作为可选 fallback。
