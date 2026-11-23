"""只读读取 wechrss 的 SQLite。

原则：
- 只读：`mode=ro` + `PRAGMA query_only=ON`，不碰 wechrss 的写入逻辑；
- 不 import wechrss 的模块，不启动它的调度器；
- 字段按 WechRss 4.2.0 的 schema 固定读取，启动时做结构检查；
- `fetched_at` 是“最近一次被同步看到”，不能当首次入库时间。

真正的写入（加公众号、补 URL）不在这里做，走一次性 bridge。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path


class WechrssError(Exception):
    """wechrss 数据库不存在、结构不匹配或读取失败。"""


@dataclass(frozen=True)
class Source:
    id: int
    book_id: str
    name: str
    enabled: bool
    sync_interval_minutes: int
    article_count: int


@dataclass(frozen=True)
class Article:
    review_id: str
    book_id: str
    title: str | None
    summary: str | None
    cover_url: str | None
    url: str | None
    publish_at: int | None
    author: str | None
    original_id: str | None
    read_num: int | None
    like_num: int | None


REQUIRED_SOURCE_COLUMNS = {
    "id",
    "book_id",
    "name",
    "enabled",
    "sync_interval_minutes",
}

REQUIRED_ARTICLE_COLUMNS = {
    "review_id",
    "book_id",
    "title",
    "summary",
    "cover_url",
    "url",
    "publish_at",
    "author",
    "original_id",
    "read_num",
    "like_num",
}


class WechrssReader:
    def __init__(self, db_path: Path):
        self.db_path = db_path

    def _connect(self) -> sqlite3.Connection:
        if not self.db_path.exists():
            raise WechrssError(f"wechrss 数据库不存在：{self.db_path}")

        uri = f"file:{self.db_path.as_posix()}?mode=ro"
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=30)
        except sqlite3.Error as exc:
            raise WechrssError(f"无法打开 wechrss 数据库：{exc}") from exc

        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        return conn

    def check_schema(self) -> dict[str, int]:
        """检查表/字段是否符合 WechRss 4.2.0，返回大概的行数。"""

        conn = self._connect()
        try:
            tables = {
                row["name"]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            missing_tables = {"sources", "articles"} - tables
            if missing_tables:
                raise WechrssError(
                    "wechrss 数据库缺少表：" + ", ".join(sorted(missing_tables))
                )

            source_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(sources)")
            }
            article_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(articles)")
            }

            missing_source = REQUIRED_SOURCE_COLUMNS - source_columns
            missing_article = REQUIRED_ARTICLE_COLUMNS - article_columns
            if missing_source or missing_article:
                raise WechrssError(
                    "wechrss 数据库结构和 4.2.0 不一致；缺少字段："
                    + ", ".join(sorted(missing_source | missing_article))
                )

            return {
                "sources": int(
                    conn.execute("SELECT COUNT(*) AS n FROM sources").fetchone()["n"]
                ),
                "articles": int(
                    conn.execute("SELECT COUNT(*) AS n FROM articles").fetchone()["n"]
                ),
            }
        except sqlite3.Error as exc:
            raise WechrssError(f"检查 wechrss 数据库失败：{exc}") from exc
        finally:
            conn.close()

    def list_sources(self) -> list[Source]:
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT s.id, s.book_id, s.name, s.enabled, s.sync_interval_minutes,
                       (SELECT COUNT(*) FROM articles a WHERE a.book_id = s.book_id)
                           AS article_count
                FROM sources s
                ORDER BY s.id
                """
            ).fetchall()
            return [
                Source(
                    id=int(row["id"]),
                    book_id=str(row["book_id"]),
                    name=row["name"] or "",
                    enabled=bool(row["enabled"]),
                    sync_interval_minutes=int(row["sync_interval_minutes"]),
                    article_count=int(row["article_count"]),
                )
                for row in rows
            ]
        except sqlite3.Error as exc:
            raise WechrssError(f"读取 sources 失败：{exc}") from exc
        finally:
            conn.close()

    def iter_articles(self, book_id: str) -> list[Article]:
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT review_id, book_id, title, summary, cover_url, url,
                       publish_at, author, original_id, read_num, like_num
                FROM articles
                WHERE book_id = ?
                ORDER BY publish_at DESC
                """,
                (book_id,),
            ).fetchall()
            return [self._to_article(row) for row in rows]
        except sqlite3.Error as exc:
            raise WechrssError(f"读取 articles 失败：{exc}") from exc
        finally:
            conn.close()

    def missing_urls(self, book_id: str, limit: int) -> list[Article]:
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT review_id, book_id, title, summary, cover_url, url,
                       publish_at, author, original_id, read_num, like_num
                FROM articles
                WHERE book_id = ? AND (url IS NULL OR url = '')
                ORDER BY publish_at DESC
                LIMIT ?
                """,
                (book_id, limit),
            ).fetchall()
            return [self._to_article(row) for row in rows]
        except sqlite3.Error as exc:
            raise WechrssError(f"读取缺失 URL 的文章失败：{exc}") from exc
        finally:
            conn.close()

    @staticmethod
    def _to_article(row: sqlite3.Row) -> Article:
        return Article(
            review_id=str(row["review_id"]),
            book_id=str(row["book_id"]),
            title=row["title"],
            summary=row["summary"],
            cover_url=row["cover_url"],
            url=row["url"],
            publish_at=int(row["publish_at"]) if row["publish_at"] is not None else None,
            author=row["author"],
            original_id=row["original_id"],
            read_num=int(row["read_num"]) if row["read_num"] is not None else None,
            like_num=int(row["like_num"]) if row["like_num"] is not None else None,
        )
