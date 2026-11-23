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

from app.article_body import ensure_body_column, set_body
from app.db import connect, init_db, now_iso, upsert_account, upsert_article
from app.hdusite import boda
from app.hdusite.sources import (
    ALL_DEPARTMENTS,
    ALL_SOURCES,
    departments_for_college,
)

logger = logging.getLogger("infohelper.site")

CHANNEL = "site"

# 一次同步最多翻几页。第 1 页就覆盖增量，翻页只为首次入库多拿一点。
MAX_PAGES = 2

# 连续多少条已在库就提前停止本轮
STOP_AFTER_SEEN = 5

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
) -> tuple[str | None, str | None, str | None]:
    """抓正文，返回 (摘要, 封面, **全文**)。

    和 [_fetch_body] 的区别只有多返回全文。

    ## 为什么要把全文存下来

    AI 标注需要读全文。实测 25 篇里 **16 篇的截止日期在第 160 字之后**，
    只给摘要的话 AI 会返回 `deadline=None`，而"9月28日截止"
    恰恰是这类通知唯一有价值的信息。

    存全文的代价：一篇文章平均 600~1300 字，几百篇不到 1 MB。
    """
    try:
        status, html = boda.fetch_text(url)
    except Exception as exc:  # noqa: BLE001
        logger.debug("正文抓取失败 %s：%s", url, exc)
        stats.errors += 1
        return None, None, None

    if status != 200:
        stats.errors += 1
        return None, None, None

    article = boda.extract_article(html, url)
    cover = _first_image(html, url, has_text=bool((article.text or "").strip()))

    summary = boda.make_summary(article.text)
    if summary is None and article.attachments:
        summary = boda.attachment_names(article.attachments) or None

    body = article.text or None
    return summary, cover, body


def fetch_source(
    source,
    conn: sqlite3.Connection,
    *,
    account_id: int,
    now: str,
    stats: SiteIngestStats,
    with_body: bool = True,
) -> None:
    """抓一个栏目的列表并入库。

    ## 一个部门多个栏目

    调用方（[run_once]）对每个栏目调用一次，但 `account_id` 是**同一个部门的**。
    所以：

    - 同一篇通知发在部门内两个栏目 → `dedupe_key` 相同 → 合并成一行
    - URL 保留**先抓到的那个**（`upsert_article` 只在 url 非空时更新；
      两条 URL 都非空，所以第二遍不会覆盖）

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
                "SELECT id FROM article WHERE account_id = ? AND dedupe_key = ?",
                (account_id, key),
            ).fetchone()
            if exists is not None:
                stats.skipped += 1
                consecutive_seen += 1
                if consecutive_seen >= STOP_AFTER_SEEN:
                    return
                continue

            consecutive_seen = 0
            page_has_new = True

            summary = cover = body = None
            if with_body:
                summary, cover, body = _fetch_article_full(item.url, stats)

            fields = {
                "url": item.url,
                "url_status": "ready",
                "title": item.title,
                "summary": summary,
                "cover_url": cover,
                "author": None,
                "published_at": item.published_at,
                "read_num": None,
                "like_num": None,
            }
            article_id, kind = upsert_article(conn, account_id, key, fields, now)
            if kind == "new":
                stats.new += 1
            # 全文单独写：`upsert_article` 的字段集是 `feed` 那套契约的，
            # 加一列正文进去会让两边耦合
            if body is not None:
                set_body(conn, article_id, body)

        if not page_has_new:
            break


def run_once(
    db_file,
    *,
    college: str | None = None,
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
    departments = departments_for_college(college)
    dept_keys = {d.key for d in departments}

    sources = [s for s in ALL_SOURCES if s.dept in dept_keys]
    if limit_sources is not None:
        sources = sources[:limit_sources]

    conn = connect(db_file)
    try:
        ensure_body_column(conn)

        # 先确保部门 account 都存在
        account_ids: dict[str, int] = {}
        for dept in departments:
            account_id, _ = upsert_account(
                conn, CHANNEL, dept.key, dept.name, now
            )
            account_ids[dept.key] = account_id
        conn.commit()

        for source in sources:
            stats.sources += 1
            account_id = account_ids.get(source.dept)
            if account_id is None:
                continue
            try:
                fetch_source(
                    source,
                    conn,
                    account_id=account_id,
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
            _, is_new = upsert_account(
                conn, CHANNEL, dept.key, dept.name, now
            )
            if is_new:
                created += 1
        conn.commit()
    finally:
        conn.close()
    return created


def run_forever(db_file, interval_seconds: int, college: str | None = None) -> None:
    backoff = 5
    while True:
        try:
            stats = run_once(db_file, college=college)
            logger.info("官网入库完成：%s", stats.summary())
            backoff = 5
            time.sleep(interval_seconds)
        except Exception as exc:  # noqa: BLE001
            logger.error("官网入库失败：%s；%d 秒后重试", exc, backoff)
            time.sleep(backoff)
            backoff = min(backoff * 2, 600)
