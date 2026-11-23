"""跨来源的聚合查询（`/v1/feed`、`/v1/posts`）。

## 身份

文章身份是 `article_key = "<channel>:<account_key>:<dedupe_key>"`，
不再有自增 id。游标用 `(published_at, article_key)` 复合值。

## 游标设计

```text
cursor = "<published_at>|<article_key>"
```

下一页 = 「发布时间早于 cursor.published_at」或
「发布时间相同且 article_key 小于 cursor.article_key」。
非法游标返回 None（当从头开始），不报错。
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any

# 事件表里 article 的公共列；account_name 需要 join
ARTICLE_COLUMNS = """
    a.article_key   AS article_key,
    a.dedupe_key    AS dedupe_key,
    a.url           AS url,
    a.url_status    AS url_status,
    a.title         AS title,
    a.summary       AS summary,
    a.cover_url     AS cover_url,
    a.published_at  AS published_at,
    a.first_seen_at AS first_seen_at,
    a.channel       AS channel,
    a.account_key   AS account_key,
    ac.display_name AS account_name
"""


def parse_cursor(cursor: str | None) -> tuple[str, str] | None:
    """解析 `"<published_at>|<article_key>"`；非法游标当从头开始。"""

    if not cursor:
        return None
    if "|" not in cursor:
        return None
    ts, _, key = cursor.rpartition("|")
    if not ts or not key:
        return None
    return ts, key


def make_cursor(published_at: str, key: str) -> str:
    return f"{published_at}|{key}"


def select_feed(
    conn: sqlite3.Connection,
    *,
    channel: str | None,
    account_keys: list[str] | None,
    cursor: tuple[str, str] | None,
    limit: int,
) -> list[sqlite3.Row]:
    """跨来源取一页文章，按 (published_at DESC, article_key DESC)。

    跨渠道仍按博达文章 id（URL 里的 `a<数字>`）去重；
    单来源查询没必要去重。
    """

    where = ["1 = 1"]
    params: list[Any] = []

    if channel:
        where.append("a.channel = ?")
        params.append(channel)

    if account_keys:
        placeholders = ",".join("?" * len(account_keys))
        where.append(f"a.account_key IN ({placeholders})")
        params.extend(account_keys)

    if cursor is not None:
        ts, key = cursor
        where.append(
            "(COALESCE(a.published_at, a.first_seen_at) < ? OR "
            "(COALESCE(a.published_at, a.first_seen_at) = ? AND a.article_key < ?))"
        )
        params.extend([ts, ts, key])

    dedupe = account_keys is None or len(account_keys) > 1
    params.append(limit * 3 if dedupe else limit)

    sql = f"""
        SELECT {ARTICLE_COLUMNS},
               COALESCE(a.published_at, a.first_seen_at) AS sort_key
        FROM article a
        JOIN account ac ON ac.channel = a.channel AND ac.account_key = a.account_key
        WHERE {' AND '.join(where)}
        ORDER BY sort_key DESC, a.article_key DESC
        LIMIT ?
    """
    rows = conn.execute(sql, params).fetchall()
    if not dedupe:
        return rows[:limit]
    return dedupe_by_article(rows)[:limit]


def article_body_key(url: str, article_key: str) -> str:
    """跨来源去重键：优先 URL 里的 `a<数字>`（博达跨栏目稳定），否则用 article_key。

    **不用标题**：不同文章可能同标题（后勤发过两次「关于处理废旧物资的通知」）。
    """

    m = re.search(r"/c\d+(a\d+)/page\.htm", url or "")
    if m:
        return m.group(1)
    return f"#{article_key}"


def dedupe_by_article(rows: list[sqlite3.Row]) -> list[sqlite3.Row]:
    """按文章 id 去重，保留已排序结果里的第一条（即最新）。"""

    seen: set[str] = set()
    out: list[sqlite3.Row] = []
    for row in rows:
        key = article_body_key(row["url"], row["article_key"])
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
    return out


def count_feed(
    conn: sqlite3.Connection,
    *,
    channel: str | None,
    account_keys: list[str] | None,
) -> int:
    where = ["1 = 1"]
    params: list[Any] = []
    if channel:
        where.append("a.channel = ?")
        params.append(channel)
    if account_keys:
        placeholders = ",".join("?" * len(account_keys))
        where.append(f"a.account_key IN ({placeholders})")
        params.extend(account_keys)

    sql = f"""
        SELECT COUNT(*) AS n
        FROM article a
        WHERE {' AND '.join(where)}
    """
    return int(conn.execute(sql, params).fetchone()["n"])


def list_site_sources(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """列出官网渠道的所有部门及各自文章数。"""

    return conn.execute(
        """
        SELECT ac.account_key AS account_key,
               ac.display_name AS display_name,
               ac.active AS active,
               (SELECT COUNT(*) FROM article a
                WHERE a.channel = ac.channel
                  AND a.account_key = ac.account_key) AS articles
        FROM account ac
        WHERE ac.channel = 'site'
        ORDER BY ac.display_name ASC
        """
    ).fetchall()
