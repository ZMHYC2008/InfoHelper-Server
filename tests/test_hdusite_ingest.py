"""官网 ingest 的测试。

用**假 fetcher** 代替网络，验证：
- 增量去重（已在库的不重复抓正文）
- 连续旧条目就提前停止
- 正文抓取失败不影响入库
- 纯附件文章的处理

## 为什么直接测 fetch_source 而不是 run_once

`run_once` 会遍历真实的来源表（`sources.py`），
测试只应该验证"给定一个来源、给定页面，行为对不对"。
来源表本身由 `test_hdusite_sources.py` 单独覆盖。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app import db as dbmod
from app.hdusite import ingest
from app.hdusite.sources import SiteSource


LIST_PAGE = """
<div class="col_news_list">
  <div><a href="/2026/1119/{c}a{a1}/page.htm">新文章一</a><span>2026-11-19</span></div>
  <div><a href="/2026/1118/{c}a{a2}/page.htm">新文章二</a><span>2026-11-18</span></div>
</div>
"""

ARTICLE_PAGE = """
<html><head><title>标题</title></head><body>
<div class='wp_articlecontent'><p>{body}</p></div>
</body></html>
"""

BASE = "https://t.example.edu.cn/1"


@pytest.fixture()
def db_file(tmp_path: Path) -> Path:
    p = tmp_path / "test.db"
    dbmod.init_db(p)
    return p


@pytest.fixture()
def source() -> SiteSource:
    return SiteSource(
        dept="test",
        list_url=f"{BASE}/list.htm",
        page_size=2,
        column="通知公告",
    )


class FakeFetcher:
    """可编程的假 fetcher。"""

    def __init__(self, pages: dict[str, str], articles: dict[str, str] | None = None):
        self.pages = pages
        self.articles = articles or {}
        self.article_calls: list[str] = []

    def __call__(self, url: str, timeout: float = 20.0):
        if url in self.pages:
            return 200, self.pages[url]
        if url in self.articles:
            self.article_calls.append(url)
            return 200, self.articles[url]
        return 404, ""


@pytest.fixture()
def patch_fetch(monkeypatch):
    def _apply(fetcher):
        monkeypatch.setattr(ingest.boda, "fetch_text", fetcher)
        return fetcher

    return _apply


def run_source(db_file, source, with_body=True):
    """跑一个栏目，返回 stats。

    `account_key` 是部门 key（`jwc`），一个部门可能挂多个栏目；
    `dedupe_key` 是博达文章 id（`a<数字>`），跨栏目稳定。
    """
    conn = dbmod.connect(db_file)
    try:
        dbmod.upsert_account(
            conn, ingest.CHANNEL, "jwc", "教务处", dbmod.now_iso()
        )
        stats = ingest.SiteIngestStats()
        stats.sources = 1
        ingest.fetch_source(
            source,
            conn,
            account_key="jwc",
            now=dbmod.now_iso(),
            stats=stats,
            with_body=with_body,
        )
        conn.commit()
        return stats
    finally:
        conn.close()


def row_for(db_file, source, dedupe_key: str):
    """按 (account_key, dedupe_key) 取一行（article 不再冗余 channel）。"""
    conn = dbmod.connect(db_file)
    try:
        return conn.execute(
            "SELECT title, summary, published_at FROM article "
            "WHERE account_key = 'jwc' AND dedupe_key = ?",
            (dedupe_key,),
        ).fetchone()
    finally:
        conn.close()


# ---------------------------------------------------------------- article_key

def test_article_key_extracts_stable_id():
    """只取 `a` 部分 —— 它在整站唯一且不随栏目变。"""
    assert (
        ingest.article_key("https://jwc.hdu.edu.cn/2026/1119/c13022a303037/page.htm")
        == "a303037"
    )


def test_article_key_falls_back_to_url():
    url = "https://x.edu.cn/something/else.htm"
    assert ingest.article_key(url) == url


def test_article_key_same_across_columns():
    """同一篇通知发在部门内两个栏目 → dedupe_key 相同 → 合并成一行。

    这是"栏目重叠"的解法：account 是部门，不是栏目。
    """
    a = ingest.article_key("https://jwc.hdu.edu.cn/2026/1116/c13022a302913/page.htm")
    b = ingest.article_key("https://jwc.hdu.edu.cn/2026/1116/c13475a302913/page.htm")
    assert a == b == "a302913"


def test_article_key_different_articles_differ():
    a = ingest.article_key("https://x/2026/1119/c13022a1/page.htm")
    b = ingest.article_key("https://x/2026/1119/c13022a2/page.htm")
    assert a != b


def test_article_key_different_columns_same_id():
    """不同文章 id 必须不同（c 前缀不同但 a 相同 = 同一篇）。"""
    a = ingest.article_key("https://x/2026/1119/c13022a1/page.htm")
    b = ingest.article_key("https://x/2026/1119/c13023a2/page.htm")
    assert a != b


# ---------------------------------------------------------------- 基本入库

def test_fetch_source_ingests_new_articles(db_file, source, patch_fetch):
    fetcher = patch_fetch(
        FakeFetcher(
            {f"{BASE}/list.htm": LIST_PAGE.format(c="c1", a1="100", a2="101")},
            {
                f"https://t.example.edu.cn/2026/1119/c1a100/page.htm":
                    ARTICLE_PAGE.format(body="第一篇文章的正文内容"),
                f"https://t.example.edu.cn/2026/1118/c1a101/page.htm":
                    ARTICLE_PAGE.format(body="第二篇文章的正文内容"),
            },
        )
    )

    stats = run_source(db_file, source)

    assert stats.new == 2
    assert len(fetcher.article_calls) == 2


def test_fetch_source_stores_summary_and_date(db_file, source, patch_fetch):
    patch_fetch(
        FakeFetcher(
            {f"{BASE}/list.htm": LIST_PAGE.format(c="c1", a1="100", a2="101")},
            {
                f"https://t.example.edu.cn/2026/1119/c1a100/page.htm":
                    ARTICLE_PAGE.format(body="报名时间十一月十九日截止"),
                f"https://t.example.edu.cn/2026/1118/c1a101/page.htm":
                    ARTICLE_PAGE.format(body="考试安排如下"),
            },
        )
    )

    run_source(db_file, source)

    row = row_for(db_file, source, "a100")
    assert row["title"] == "新文章一"
    assert row["summary"] == "报名时间十一月十九日截止"
    assert row["published_at"] == "2026-11-19T00:00:00+08:00"


def test_second_run_skips_existing_without_fetching_body(
    db_file, source, patch_fetch
):
    """第二次跑：文章都在库了，**不应该再抓正文**。"""
    fetcher = patch_fetch(
        FakeFetcher(
            {f"{BASE}/list.htm": LIST_PAGE.format(c="c1", a1="100", a2="101")},
            {
                f"https://t.example.edu.cn/2026/1119/c1a100/page.htm": ARTICLE_PAGE.format(body="正文一"),
                f"https://t.example.edu.cn/2026/1118/c1a101/page.htm": ARTICLE_PAGE.format(body="正文二"),
            },
        )
    )

    run_source(db_file, source)
    assert len(fetcher.article_calls) == 2

    fetcher.article_calls.clear()
    stats = run_source(db_file, source)

    assert stats.new == 0
    assert stats.skipped == 2
    assert fetcher.article_calls == []


def test_stops_after_consecutive_seen(db_file, source, patch_fetch):
    """连续 5 条已在库 → 认定追平，不再往后翻。"""
    page1 = "<div>" + "".join(
        f'<a href="/2026/1119/c9a{i}/page.htm">旧文{i}</a>' for i in range(10)
    ) + "</div>"

    fetcher = patch_fetch(
        FakeFetcher(
            {f"{BASE}/list.htm": page1},
            {
                f"https://t.example.edu.cn/2026/1119/c9a{i}/page.htm": ARTICLE_PAGE.format(body=f"正文{i}")
                for i in range(10)
            },
        )
    )

    run_source(db_file, source)

    # 第二轮：页面上还是这 10 条，跑完前 5 条就停
    stats = run_source(db_file, source)
    assert stats.new == 0
    assert stats.skipped == 5
    assert stats.pages == 1


# ---------------------------------------------------------------- 失败容忍

def test_body_fetch_failure_still_ingests(db_file, source, patch_fetch):
    """正文页 404：文章照样入库，只是没摘要。"""
    html = '<a href="/2026/1119/c1a100/page.htm">标题</a><span>2026-11-19</span>'
    patch_fetch(FakeFetcher({f"{BASE}/list.htm": html}))

    stats = run_source(db_file, source)
    assert stats.new == 1

    row = row_for(db_file, source, "a100")
    assert row["title"] == "标题"
    assert row["summary"] is None


def test_list_fetch_failure_counts_error(db_file, source, patch_fetch):
    patch_fetch(FakeFetcher({}))
    stats = run_source(db_file, source)
    assert stats.errors == 1
    assert stats.new == 0


def test_attachment_only_article_gets_filename_summary(
    db_file, source, patch_fetch
):
    """纯附件文章：摘要用附件名，不要空着。"""
    html = '<a href="/2026/1119/c1a100/page.htm">转专业细则</a>'
    article = (
        "<div class='wp_articlecontent'>"
        '<a href="/_upload/article/files/aa/bb/5587a720-c8d8-4d65.pdf">x.pdf</a>'
        "</div>"
    )
    patch_fetch(
        FakeFetcher(
            {f"{BASE}/list.htm": html},
            {f"https://t.example.edu.cn/2026/1119/c1a100/page.htm": article},
        )
    )

    run_source(db_file, source)

    row = row_for(db_file, source, "a100")
    assert row["summary"] is not None
    assert "附件" in row["summary"]
    assert ".pdf" in row["summary"]


def test_empty_second_page_stops(db_file, source, patch_fetch):
    """list2.htm 返回 200 但空 —— 正常结束，不是错误。"""
    page1 = '<a href="/2026/1119/c1a1/page.htm">文章</a>'
    patch_fetch(
        FakeFetcher(
            {
                f"{BASE}/list.htm": page1,
                f"{BASE}/list2.htm": "<html><body>没有内容</body></html>",
            },
            {f"https://t.example.edu.cn/2026/1119/c1a1/page.htm": ARTICLE_PAGE.format(body="正文")},
        )
    )

    stats = run_source(db_file, source)
    assert stats.new == 1
    assert stats.errors == 0
    assert stats.pages == 2


def test_no_body_mode_skips_article_fetch(db_file, source, patch_fetch):
    """--no-body 时一次正文都不抓。"""
    fetcher = patch_fetch(
        FakeFetcher({f"{BASE}/list.htm": LIST_PAGE.format(c="c1", a1="1", a2="2")})
    )

    stats = run_source(db_file, source, with_body=False)
    assert stats.new == 2
    assert fetcher.article_calls == []


# ---------------------------------------------------------------- ensure_accounts

def test_ensure_accounts_creates_one_per_department(db_file):
    """每个**部门**一个 account，和"一个公众号"同级。

    account = 部门（教务处 / 计算机学院…），不是栏目、也不是整所学校。
    """
    from app.hdusite.sources import ALL_DEPARTMENTS

    created = ingest.ensure_accounts(db_file)
    assert created == len(ALL_DEPARTMENTS)

    conn = dbmod.connect(db_file)
    try:
        rows = conn.execute(
            "SELECT account_key FROM account WHERE channel = 'site'"
        ).fetchall()
    finally:
        conn.close()

    assert len(rows) == len(ALL_DEPARTMENTS)
    keys = {r["account_key"] for r in rows}
    assert "jwc" in keys
    assert "computer" in keys


def test_ensure_accounts_is_idempotent(db_file):
    first = ingest.ensure_accounts(db_file)
    second = ingest.ensure_accounts(db_file)
    assert first > 0
    assert second == 0


# ---------------------------------------------------------------- 多学院


def test_run_once_colleges_is_schoolwide_plus_selected(db_file, patch_fetch):
    """`colleges=[...]` = 校级部门 ∪ 选中学院；没选的学院不注册。

    列表页全部 404（不联网），只验证"要抓哪些账号"这一步。
    """

    from app.hdusite.sources import COLLEGE_DEPARTMENTS, DEPARTMENTS

    patch_fetch(FakeFetcher({}))
    colleges = ["计算机学院", "网络空间安全学院"]

    stats = ingest.run_once(db_file, colleges=colleges, limit_sources=1)

    expected = {dept.key for dept in DEPARTMENTS} | {
        dept.key for dept in COLLEGE_DEPARTMENTS if dept.college in colleges
    }

    conn = dbmod.connect(db_file)
    try:
        keys = {
            row["account_key"]
            for row in conn.execute(
                "SELECT account_key FROM account WHERE channel = 'site'"
            )
        }
    finally:
        conn.close()

    assert keys == expected
    assert "jwc" in keys  # 校级部门始终包含
    assert "computer" in keys  # 选中的学院
    assert "cybers" in keys
    assert "me" not in keys  # 没选的学院不抓
    assert stats.sources == 1  # limit_sources 生效


def test_run_once_without_colleges_is_schoolwide_only(db_file, patch_fetch):
    from app.hdusite.sources import DEPARTMENTS, departments_for_colleges

    patch_fetch(FakeFetcher({}))
    ingest.run_once(db_file, limit_sources=1)

    conn = dbmod.connect(db_file)
    try:
        keys = {
            row["account_key"]
            for row in conn.execute(
                "SELECT account_key FROM account WHERE channel = 'site'"
            )
        }
    finally:
        conn.close()

    assert keys == {dept.key for dept in DEPARTMENTS}
    assert keys == {dept.key for dept in departments_for_colleges([])}
