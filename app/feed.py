"""跨来源的聚合查询（`/v1/feed`、`/v1/posts`）。

文章不冗余 channel：channel 过滤通过 join account 完成。
身份：`article_key = "<account_key>:<dedupe_key>"`。
游标：`(published_at, article_key)`；非法游标当从头开始。
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any

ARTICLE_COLUMNS = """
    a.article_key   AS article_key,
    a.dedupe_key    AS dedupe_key,
    a.account_key   AS account_key,
    a.url           AS url,
    a.url_status    AS url_status,
    a.title         AS title,
    a.summary       AS summary,
    a.cover_url     AS cover_url,
    a.published_at  AS published_at,
    a.first_seen_at AS first_seen_at
"""


def parse_cursor(cursor: str | None) -> tuple[str, str] | None:
    if not cursor or "|" not in cursor:
        return None
    ts, _, key = cursor.rpartition("|")
    if not ts or not key:
        return None
    return ts, key


def make_cursor(published_at: str, key: str) -> str:
    return f"{published_at}|{key}"


# 排序键：没有发布时间的文章用首次入库时间兜底
_ORDERING = "sort_key DESC, article_key DESC"


def _filter_sql(
    channel: str | None,
    account_keys: list[str] | None,
) -> tuple[str, list[Any]]:
    where = ["1 = 1"]
    params: list[Any] = []
    if channel:
        where.append("ac.channel = ?")
        params.append(channel)
    if account_keys:
        placeholders = ",".join("?" * len(account_keys))
        where.append(f"a.account_key IN ({placeholders})")
        params.extend(account_keys)
    return " AND ".join(where), params


def _candidate_sql(
    conn: sqlite3.Connection,
    *,
    channel: str | None,
    account_keys: list[str] | None,
    dedupe: bool,
) -> tuple[str, list[Any]]:
    """候选行 SQL（**分页和计数共用这一份**）。

    ## 为什么计数必须复用这里

    `body_rank = 1` 是查询层去重。如果 `items` 去了重、`count` 直接
    `COUNT(*)` 原始行，一旦同一篇博达文章进了两个 account
    （`/c<栏目>a<文章id>/page.htm` 里的 `a<id>` 相同），
    `total` 就会比实际能翻出来的条数大。

    当前库里 877 篇、0 组重复，所以两者相等；但口径不该靠数据凑巧。
    """

    where, params = _filter_sql(channel, account_keys)
    candidates = f"""
        SELECT {ARTICLE_COLUMNS},
               COALESCE(a.published_at, a.first_seen_at) AS sort_key
        FROM article a
        JOIN account ac ON ac.account_key = a.account_key
        WHERE {where}
    """
    if dedupe:
        conn.create_function(
            "article_body_key", 2, article_body_key, deterministic=True
        )
        candidates = f"""
            SELECT *, ROW_NUMBER() OVER (
                PARTITION BY article_body_key(url, article_key)
                ORDER BY {_ORDERING}
            ) AS body_rank
            FROM ({candidates})
        """
    return candidates, params


def select_page(
    conn: sqlite3.Connection,
    *,
    channel: str | None,
    account_keys: list[str] | None,
    cursor: tuple[str, str] | None,
    limit: int,
    dedupe: bool,
) -> list[sqlite3.Row]:
    candidates, params = _candidate_sql(
        conn,
        channel=channel,
        account_keys=account_keys,
        dedupe=dedupe,
    )
    ordering = _ORDERING
    page_filters = []
    if dedupe:
        page_filters.append("body_rank = 1")
    if cursor is not None:
        page_filters.append("(sort_key, article_key) < (?, ?)")
        params.extend(cursor)
    page_where = "WHERE " + " AND ".join(page_filters) if page_filters else ""
    params.append(limit)
    return conn.execute(
        f"SELECT * FROM ({candidates}) {page_where} ORDER BY {ordering} LIMIT ?",
        params,
    ).fetchall()


def select_feed(
    conn: sqlite3.Connection,
    *,
    channel: str | None,
    account_keys: list[str] | None,
    cursor: tuple[str, str] | None,
    limit: int,
) -> list[sqlite3.Row]:
    return select_page(
        conn,
        channel=channel,
        account_keys=account_keys,
        cursor=cursor,
        limit=limit,
        dedupe=not account_keys or len(account_keys) > 1,
    )


def article_body_key(url: str | None, article_key: str) -> str:
    """跨来源去重键：优先 URL 里的 `a<数字>`（博达跨栏目稳定），否则用 article_key。"""

    m = re.search(r"/c\d+(a\d+)/page\.htm", url or "")
    if m:
        return m.group(1)
    return f"#{article_key}"


def count_feed(
    conn: sqlite3.Connection,
    *,
    channel: str | None,
    account_keys: list[str] | None,
    dedupe: bool = True,
) -> int:
    """按同一套口径计数（去重规则必须和 `items` 一致）。

    `dedupe` 的默认值与 `select_feed` 的取法保持一致：
    不指定账号、或指定多个账号时去重；只指定一个账号时不去重。
    """

    candidates, params = _candidate_sql(
        conn, channel=channel, account_keys=account_keys, dedupe=dedupe
    )
    rank_filter = "WHERE body_rank = 1" if dedupe else ""
    return int(
        conn.execute(
            f"SELECT COUNT(*) AS n FROM ({candidates}) {rank_filter}", params
        ).fetchone()["n"]
    )


def count_feed_by_channel(
    conn: sqlite3.Connection, *, dedupe: bool = True
) -> dict[str, int]:
    """全库计数 + 按渠道分组（`/v1/posts` 的 `stats` 用）。

    口径与 `count_feed` 一致：都对 `body_rank = 1` 的行计数，
    所以 `total` 等于 `by_channel` 各项之和，也和 `/v1/posts` 的实际条数对得上。
    """

    candidates, params = _candidate_sql(
        conn, channel=None, account_keys=None, dedupe=dedupe
    )
    rank_filter = "WHERE body_rank = 1" if dedupe else ""
    sql = f"""
        SELECT channel, COUNT(*) AS n
        FROM (
            SELECT *, ac.channel AS channel
            FROM ({candidates}) c
            JOIN account ac ON ac.account_key = c.account_key
            {rank_filter}
        )
        GROUP BY channel
    """
    by_channel: dict[str, int] = {}
    for row in conn.execute(sql, params):
        by_channel[row["channel"]] = int(row["n"])
    return by_channel


def list_site_sources(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT ac.account_key AS account_key,
               ac.display_name AS display_name,
               (SELECT COUNT(*) FROM article a
                WHERE a.account_key = ac.account_key) AS articles
        FROM account ac
        WHERE ac.channel = 'site'
        ORDER BY ac.display_name ASC
        """
    ).fetchall()
