"""学校官网渠道：抓取 → 入库。

## 和微信渠道的区别

| | 微信（wechrss） | 官网（site） |
|---|---|---|
| 数据来源 | 本地 wechrss SQLite | 直接 HTTP GET |
| 元数据 | 标题/摘要/封面/时间都有 | **只有标题 + 日期** |
| 摘要 | `mpInfo.content` | **要自己抓正文截** |
| 去重键 | `review_id` | 文章 id（`c13022a303037`） |

## 增量策略：只抓新的

文章 URL 是稳定的（博达用 `c<栏目>a<文章id>`），所以：

1. 抓第 1 页（14~23 条）
2. 逐条算 dedupe_key，已在库的**直接跳过，连正文都不抓**
3. 连续 5 条都是旧的 → 认定已追平，立即停止

一次增量同步 = 1 次列表请求 + N 次正文请求（N = 新文章数）。

## 为什么入库时抓正文

官网列表页**没有摘要**。不抓正文的话客户端列表只剩标题，
和微信渠道差一个档次。抓一次正文还能顺带拿到封面图和图片数。

代价：新文章数 × 1 次请求，每天 5~10 篇，可以接受。
"""

from __future__ import annotations

import logging
import re
import sqlite3
import time
from dataclasses import dataclass
from urllib.parse import urljoin

from app.db import (
    connect,
    get_setting,
    init_db,
    now_iso,
    set_setting,
    upsert_account,
    upsert_article,
)
from app.hdusite import boda
from app.hdusite.sources import (
    ALL_DEPARTMENTS,
    ALL_SOURCES,
    departments_for_colleges,
)
from app.watchdog import SITE_SUCCESS_KEY

logger = logging.getLogger("infohelper.site")

CHANNEL = "site"

# 一次同步最多翻几页。第 1 页就覆盖增量，翻页只为首次入库多拿一点。
MAX_PAGES = 2

# 连续多少条已在库就提前停止本轮
STOP_AFTER_SEEN = 5

# 控制台可调的全局抓取周期（秒）。官网是整站一轮，不按部门单独排期。
INTERVAL_SETTING_KEY = "hdusite_interval_seconds"
INTERVAL_MIN = 60
INTERVAL_MAX = 86400      # 一天；再长不如关掉

ARTICLE_ID_RE = re.compile(r"/c\d+(a\d+)/page\.htm")
IMG_SRC_RE = re.compile(r"""<img\b[^>]+src=["']([^"']+)["']""", re.I)

# 封面黑名单：文件名里带这些的图不当封面（多为公众号二维码/推广图）。
# 必须和 APP 端 BodaAdapter.NOISE_PATTERNS 保持一致 —— 两边判断不一致会
# 出现"服务端给封面、APP 端丢掉"的矛盾状态。
COVER_BLOCKLIST = (
    "qrcode",
    "qr_code",
    "erweima",
    "/ewm",
    "weixin",
    "gzh_",
    "guanzhu",
)


@dataclass
class SiteIngestStats:
    sources: int = 0
    pages: int = 0
    seen: int = 0
    new: int = 0
    skipped: int = 0
    errors: int = 0

    def summary(self) -> str:
        return (
            f"sources={self.sources} pages={self.pages} seen={self.seen} "
            f"new={self.new} skipped={self.skipped} errors={self.errors}"
        )


def article_key(url: str) -> str:
    """从文章 URL 取**跨栏目稳定**的 id。

    `https://jwc.hdu.edu.cn/2026/1119/c13022a303037/page.htm`
        → `a303037`

    ## 为什么只留 a 部分

    博达的文章 id 形如 `c<栏目>a<文章>`。**`a` 部分在整站唯一且不随栏目变**：

    ```text
    c13022a302913   ← 教务处·通知公告
    c13475a302913   ← 教务处·考试管理    同一个 a302913
    ```

    同一篇通知被发到同一部门的两个栏目时，两个 URL 不同但 `a302913` 相同。
    只取 `a` 部分后，这两条 `dedupe_key` 相同，
    `UNIQUE(account_id, dedupe_key)` 会自动合并成一行 ——
    这就是"栏目重叠"在入库层的解法。

    取不到就退回整个 URL —— 至少不会串号。
    """
    m = ARTICLE_ID_RE.search(url)
    return m.group(1) if m else url


def _first_image(html: str, base_url: str, has_text: bool) -> str | None:
    """正文里第一张图当封面。**没有合格的图就返回 None。**

    ## 只认 `/_upload/article/`

    博达的页面里有一堆图，但只有 `_upload/article/` 下的是**编辑上传的正文图**：

    | 路径 | 是什么 | 要不要 |
    |---|---|---|
    | `/_upload/article/images/…` | 正文图 | ✅ |
    | `/_upload/tpl/…/logo.png` | 模板 logo | ❌ |
    | `/_ueditor/themes/…/icon_xls.gif` | 附件类型图标 | ❌ |
    | `/_visitcount?siteId=…` | 统计像素 | ❌ |

    ## 为什么还要挡二维码（实测 bug）

    有些通知（尤其后勤的）正文里唯一一张 `/_upload/article/` 图是**公众号二维码**。
    路径上它和正常配图完全一样，所以只能靠文件名特征挡：

    `qrcode` / `erweima` / `/ewm` / `weixin` / `gzh_` / `guanzhu`

    ## 为什么正文没字就不给封面

    一个"没有正文"的页面，里面任何图都不可能是文章配图（多半是页尾推广）。
    这和 APP 端 `BodaAdapter.dropImagesWhenTextless` 是同一条规则 ——
    **两边的判断必须一致**，否则会出现"服务端给封面、APP 端把图丢掉"的矛盾状态。

    ## 实测命中率

    56 篇里只有 7 篇有正文图（12%）。大部分通知**确实没有配图**——
    这个比例是内容决定的，不是解析问题。列表页会退回无封面的样式。

    注意：**不要排除 `.gif`**。正文图里确实有 gif
    （比如四六级口语考试那张考场分布图），它们是有意义的。
    `_ueditor` 里的图标 gif 已经被路径条件挡掉了。
    """
    if not has_text:
        return None
    for m in IMG_SRC_RE.finditer(html):
        src = m.group(1)
        if "/_upload/article/" not in src:
            continue
        lowered = src.lower()
        if any(bad in lowered for bad in COVER_BLOCKLIST):
            continue
        return urljoin(base_url, src)
    return None


def _fetch_body(url: str, stats: SiteIngestStats) -> tuple[str | None, str | None]:
    """抓正文，返回 (摘要, 封面)。

    失败**不影响入库**：标题和日期已经有了，只是少一行摘要，
    比整篇丢掉好得多。

    ## 纯附件文章

    实测约 2%（"关于做好xxx工作的通知" 正文只有 `xxx.pdf`）。
    这类文章 [boda.make_summary] 返回 None，但那会让列表页看起来空空的。
    所以这里用附件名拼一句话当描述 —— 用户至少知道"哦，是个表格"。

    ## 也在返回值里给全文？

    不给。全文由调用方从 `ArticleText.text` 另取 —— 见下面
    [fetch_source] 里对 `set_body` 的调用。这里保持接口不变，
    免得所有调用点都要改。
    """
    try:
        status, html = boda.fetch_text(url)
    except Exception as exc:  # noqa: BLE001
        logger.debug("正文抓取失败 %s：%s", url, exc)
        stats.errors += 1
        return None, None

    if status != 200:
        stats.errors += 1
        return None, None

    article = boda.extract_article(html, url)
    cover = _first_image(html, url, has_text=bool((article.text or "").strip()))

    summary = boda.make_summary(article.text)
    if summary is None and article.attachments:
        summary = boda.attachment_names(article.attachments) or None

    return summary, cover


def _fetch_article_full(
    url: str, stats: SiteIngestStats
) -> tuple[str | None, str | None]:
    """抓正文，返回 (摘要, 封面)。

    兼容旧调用点：正文**不存库**（2026-11-23 决定，body 列已删）。
    抓正文只是为了截摘要、取封面，抓完就丢。
    """
    return _fetch_body(url, stats)


def fetch_source(
    source,
    conn: sqlite3.Connection,
    *,
    account_key: str,
    now: str,
    stats: SiteIngestStats,
    with_body: bool = True,
) -> None:
    """抓一个栏目的列表并入库。

    ## 一个部门多个栏目

    调用方（[run_once]）对每个栏目调用一次，但 `account_key` 是**同一个部门的**。
    同一篇通知发在部门内两个栏目 → `dedupe_key` 相同 → 合并成一行。

    ## 增量

    连续 [STOP_AFTER_SEEN] 条已在库 → 认定追平，立即停止本栏目。
    """
    base = source.list_url
    consecutive_seen = 0

    for page in range(1, MAX_PAGES + 1):
        page_url = base if page == 1 else base.replace("list.htm", f"list{page}.htm")
        try:
            status, html = boda.fetch_text(page_url)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "%s/%s 第 %d 页请求失败：%s", source.dept, source.column, page, exc
            )
            stats.errors += 1
            return

        if status != 200:
            logger.warning(
                "%s/%s 第 %d 页 HTTP %s",
                source.dept,
                source.column,
                page,
                status,
            )
            stats.errors += 1
            return

        items = boda.parse_list(html, page_url)
        stats.pages += 1

        if not items:
            # list999.htm 返回 200 但空 —— 说明真到头了
            break

        page_has_new = False
        for item in items:
            stats.seen += 1
            key = article_key(item.url)

            exists = conn.execute(
                "SELECT 1 FROM article "
                "WHERE account_key = ? AND dedupe_key = ?",
                (account_key, key),
            ).fetchone()
            if exists is not None:
                stats.skipped += 1
                consecutive_seen += 1
                if consecutive_seen >= STOP_AFTER_SEEN:
                    return
                continue

            consecutive_seen = 0
            page_has_new = True

            summary = cover = None
            if with_body:
                summary, cover = _fetch_article_full(item.url, stats)

            fields = {
                "url": item.url,
                "url_status": "ready",
                "title": item.title,
                "summary": summary,
                "cover_url": cover,
                "published_at": item.published_at,
            }
            _, kind = upsert_article(
                conn, account_key, key, fields, now
            )
            if kind == "new":
                stats.new += 1

        if not page_has_new:
            break


def run_once(
    db_file,
    *,
    college: str | None = None,
    colleges: list[str] | None = None,
    with_body: bool = True,
    limit_sources: int | None = None,
) -> SiteIngestStats:
    """跑一轮官网抓取。

    ## account = 部门（不是一个栏目，也不是整所学校）

    ```text
    channel = "site"          技术路线（和 "wechat" 同级）
    account = "jwc"           可订阅单位 = 部门（和"一个公众号"同级）
    source  = 栏目列表页       抓取入口，不暴露
    ```

    所以同一个部门的所有栏目都写进**同一个 account_id**，
    栏目重叠由 `UNIQUE(account_id, dedupe_key)` 天然消除。

    Args:
        college: 用户选的学院。None = 只抓校级部门。
        with_body: 是否抓正文。
        limit_sources: 调试用，只抓前 N 个栏目。
    """
    init_db(db_file)
    now = now_iso()
    stats = SiteIngestStats()

    # 要抓的部门
    wanted = colleges if colleges is not None else ([college] if college else [])
    departments = departments_for_colleges(wanted)
    dept_keys = {d.key for d in departments}

    sources = [s for s in ALL_SOURCES if s.dept in dept_keys]
    if limit_sources is not None:
        sources = sources[:limit_sources]

    conn = connect(db_file)
    try:
        # 先确保部门 account 都存在（account_key = 部门 key）
        for dept in departments:
            upsert_account(conn, CHANNEL, dept.key, dept.name, now)
        conn.commit()

        for source in sources:
            stats.sources += 1
            if source.dept not in dept_keys:
                continue
            try:
                fetch_source(
                    source,
                    conn,
                    account_key=source.dept,
                    now=now,
                    stats=stats,
                    with_body=with_body,
                )
                conn.commit()
            except sqlite3.Error as exc:
                logger.error(
                    "%s/%s 入库失败：%s", source.dept, source.column, exc
                )
                conn.rollback()
                stats.errors += 1
    finally:
        conn.close()

    # 心跳：一轮跑完且没有来源出错，才记「最近成功」。全错时故意不记，
    # 这样上游挂掉会由 /api/health 的 staleness 检查暴露出来。
    if stats.errors == 0:
        conn = connect(db_file)
        try:
            set_setting(conn, SITE_SUCCESS_KEY, now_iso())
        finally:
            conn.close()

    return stats


def ensure_accounts(db_file) -> int:
    """把所有部门注册成 account。

    返回新建数量。幂等。
    """
    init_db(db_file)
    now = now_iso()
    conn = connect(db_file)
    created = 0
    try:
        for dept in ALL_DEPARTMENTS:
            is_new = upsert_account(
                conn, CHANNEL, dept.key, dept.name, now
            )
            if is_new:
                created += 1
        conn.commit()
    finally:
        conn.close()
    return created


def read_interval_override(db_file) -> int | None:
    """读控制台设置的官网抓取周期（秒）；没设置或值非法时返回 None。"""

    conn = connect(db_file)
    try:
        raw = get_setting(conn, INTERVAL_SETTING_KEY, "")
    finally:
        conn.close()

    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    if INTERVAL_MIN <= value <= INTERVAL_MAX:
        return value
    return None


def run_forever(
    db_file,
    interval_seconds: int | None = None,
    college: str | None = None,
    colleges: list[str] | None = None,
    fallback_interval: int = 1800,
) -> None:
    """持续抓取。

    ## 间隔从哪来

    官网是**整站一轮扫所有部门**，不像微信那样每个号独立排期。
    所以周期只有一个，取值顺序：

    ```text
    --interval（显式传）  >  app_meta.hdusite_interval_seconds（控制台设置的）
                        >  fallback_interval（[hdusite].interval_seconds）
    ```

    控制台改的是 `app_meta` 那个键。为了让它**不用重启就生效**，
    这里每轮重读，而且睡眠切成 30 秒一小段——否则改完要等满一个周期
    （默认 30 分钟）才看得见。
    """

    backoff = 5
    while True:
        try:
            stats = run_once(db_file, college=college, colleges=colleges)
            logger.info("官网入库完成：%s", stats.summary())
            backoff = 5
            _sleep_interval(db_file, interval_seconds, fallback_interval)
        except Exception as exc:  # noqa: BLE001
            logger.error("官网入库失败：%s；%d 秒后重试", exc, backoff)
            time.sleep(backoff)
            backoff = min(backoff * 2, 600)


def _sleep_interval(
    db_file,
    fixed: int | None,
    fallback: int,
) -> None:
    """睡到下一个周期；期间分段重读设置，改了能较快生效。"""

    if fixed is not None:
        time.sleep(fixed)
        return

    total = read_interval_override(db_file) or fallback
    slept = 0.0
    while slept < total:
        chunk = min(30.0, total - slept)
        time.sleep(chunk)
        slept += chunk
        new_total = read_interval_override(db_file) or fallback
        if new_total != total:
            total = new_total
            logger.info("官网抓取周期已更新为 %d 秒", total)
