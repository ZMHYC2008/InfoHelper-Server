"""动态流（`/v1/posts`）。

## 定位：服务端只是"货源"

用户的原话：

> 「AI 是用户在用，我们只是提供文章来源与告知。用户那边定时获取了完整文章
> 转化成存储形式之后，给 AI 分析得到简要的、适合用户读的大致概括并进行分类等操作。」

所以这个接口**只做两件事**：

1. 把文章按发送人组织好（公众号 / 部门）
2. 提供正文全文（客户端解析 + AI 分析用）

**分类、概括、记忆全部在客户端做**，用用户自己的 DeepSeek key。
服务端不产生 `annotation`。

## 发送人

```json
{"key": "jwc", "name": "教务处", "channel": "site",
 "kind": "部门", "avatar_seed": "jwc"}
```

`kind` 取值：`公众号` / `部门` / `AI`（AI 由客户端自己产生，服务端没有）。

## 为什么不返回 deadline

用户的原话：

> 「deadline 什么的我们是不必存储或者显示的，这些 AI 会在概括里面提及、
> 甚至自己定日历的。」

截止时间应该在 AI 生成的概括文字里，不是一个结构化字段。
结构化的日期由客户端的 `CalendarWriter` 直接写系统日历。
"""

from __future__ import annotations

import sqlite3
from typing import Any

from app.feed import (
    dedupe_by_article,
    make_cursor,
    parse_cursor,
)

POST_COLUMNS = """
    a.id            AS article_id,
    a.url           AS url,
    a.url_status    AS url_status,
    a.title         AS title,
    a.summary       AS summary,
    a.cover_url     AS cover_url,
    a.author        AS author,
    a.published_at  AS published_at,
    a.first_seen_at AS first_seen_at,
    ac.channel      AS channel,
    ac.account_key  AS account_key,
    ac.display_name AS account_name
"""


def _sender(channel: str, account_key: str, account_name: str) -> dict[str, Any]:
    """发送人。

    `avatar_seed` 给客户端生成占位头像用（按 key 哈希到一组颜色 + 首字）。
    我们没有头像资源，也不该为每个公众号抓头像 —— 那是额外的脆弱依赖。
    """
    if channel == "wechat":
        kind = "公众号"
    elif channel == "site":
        kind = "部门"
    else:
        kind = "AI"
    return {
        "key": account_key,
        "name": account_name,
        "channel": channel,
        "kind": kind,
        "avatar_seed": account_key,
    }


def select_posts(
    conn: sqlite3.Connection,
    *,
    channel: str | None,
    account_keys: list[str] | None,
    cursor: tuple[str, int] | None,
    limit: int,
) -> list[sqlite3.Row]:
    """取一页动态，按发布时间倒序。"""
    where = ["1 = 1"]
    params: list[Any] = []

    if channel:
        where.append("ac.channel = ?")
        params.append(channel)

    if account_keys:
        placeholders = ",".join("?" * len(account_keys))
        where.append(f"ac.account_key IN ({placeholders})")
        params.extend(account_keys)

    if cursor is not None:
        ts, aid = cursor
        where.append(
            "(COALESCE(a.published_at, a.first_seen_at) < ? OR "
            "(COALESCE(a.published_at, a.first_seen_at) = ? AND a.id < ?))"
        )
        params.extend([ts, ts, aid])

    params.append(limit * 3)

    sql = f"""
        SELECT {POST_COLUMNS},
               COALESCE(a.published_at, a.first_seen_at) AS sort_key
        FROM article a
        JOIN account ac ON ac.id = a.account_id
        WHERE {' AND '.join(where)}
        ORDER BY sort_key DESC, a.id DESC
        LIMIT ?
    """
    rows = conn.execute(sql, params).fetchall()
    return dedupe_by_article(rows)[:limit]


def post_payload(row: sqlite3.Row) -> dict[str, Any]:
    article_id = int(row["article_id"])
    sort_key = row["sort_key"]
    return {
        "id": f"article:{article_id}",
        "kind": "article",
        "sender": _sender(row["channel"], row["account_key"], row["account_name"]),
        "title": row["title"],
        "summary": row["summary"],
        "cover_url": row["cover_url"],
        "url": row["url"],
        "url_status": row["url_status"],
        "author": row["author"],
        "published_at": row["published_at"],
        "cursor": make_cursor(sort_key, article_id),
    }


def post_stats(conn: sqlite3.Connection) -> dict[str, int]:
    """按渠道统计，给客户端的"订阅了哪些来源"用。

    **不统计分类** —— 分类是客户端算的，服务端不知道。
    """
    total = int(
        conn.execute("SELECT COUNT(*) AS n FROM article").fetchone()["n"]
    )
    by_channel: dict[str, int] = {}
    for row in conn.execute(
        "SELECT ac.channel, COUNT(*) AS n FROM article a "
        "JOIN account ac ON ac.id = a.account_id GROUP BY ac.channel"
    ):
        by_channel[row["channel"]] = int(row["n"])
    return {"total": total, "by_channel": by_channel}


__all__ = [
    "parse_cursor",
    "post_payload",
    "post_stats",
    "select_posts",
]
