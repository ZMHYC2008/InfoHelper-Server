"""动态流（`/v1/posts`）。

服务端只提供"货源"：文章 + 来源唯一指向 `source_key`。
分类、概括、记忆都在客户端，用用户自己的 key。
"""

from __future__ import annotations

import sqlite3
from typing import Any

from app.feed import make_cursor, parse_cursor, select_page


def select_posts(
    conn: sqlite3.Connection,
    *,
    channel: str | None,
    account_keys: list[str] | None,
    cursor: tuple[str, str] | None,
    limit: int,
) -> list[sqlite3.Row]:
    """取一页动态，按发布时间倒序。"""

    return select_page(
        conn,
        channel=channel,
        account_keys=account_keys,
        cursor=cursor,
        limit=limit,
        dedupe=True,
    )


def post_payload(row: sqlite3.Row) -> dict[str, Any]:
    key = str(row["article_key"])
    sort_key = row["sort_key"]
    return {
        "id": key,
        "source_key": row["account_key"],
        "kind": "article",
        "title": row["title"],
        "summary": row["summary"],
        "cover_url": row["cover_url"],
        "url": row["url"],
        "url_status": row["url_status"],
        "published_at": row["published_at"],
        "cursor": make_cursor(sort_key, key),
    }


def post_stats(conn: sqlite3.Connection) -> dict[str, int]:
    """按渠道统计；**不统计分类**（分类是客户端算的）。"""

    total = int(conn.execute("SELECT COUNT(*) AS n FROM article").fetchone()["n"])
    by_channel: dict[str, int] = {}
    for row in conn.execute(
        "SELECT ac.channel AS channel, COUNT(*) AS n "
        "FROM article a JOIN account ac ON ac.account_key = a.account_key "
        "GROUP BY ac.channel"
    ):
        by_channel[row["channel"]] = int(row["n"])
    return {"total": total, "by_channel": by_channel}


__all__ = ["parse_cursor", "post_payload", "post_stats", "select_posts"]
