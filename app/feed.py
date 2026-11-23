"""跨来源的聚合查询（`/v1/feed`）。

## 为什么需要它

现有 `/v1/articles` 和 `/v1/articles/latest` 都是**单账号**的。
但官网渠道是「一个栏目一个 account」，6 个公共栏目 + 1 个学院 = 7 个 account。
客户端要显示一个统一的信息流，不可能自己发 7 次请求再合并排序。

`/v1/feed` 就是干这个的：**跨 account、按发布时间倒序、全局游标**。

## 游标设计

聚合游标不能用 `feed.seq`（那是单账号自增的，跨账号无法比较）。
所以用 **(published_at, article_id) 复合游标**：

```text
cursor = "<published_at>|<article_id>"
```

下一页 = 「发布时间早于 cursor.published_at」或
「发布时间相同且 article_id 小于 cursor.article_id」。

这样即使用户在翻页期间有新文章入库，也不会漏或重复。
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any

# 事件表里 article 的公共列
ARTICLE_COLUMNS = """
    a.id            AS article_id,
    a.url           AS url,
    a.url_status    AS url_status,
    a.title         AS title,
    a.summary       AS summary,
    a.cover_url     AS cover_url,
    a.author        AS author,
    a.published_at  AS published_at,
    a.first_seen_at AS first_seen_at,
    a.updated_at    AS updated_at,
    ac.channel      AS channel,
    ac.account_key  AS account_key,
    ac.display_name AS account_name
"""


def parse_cursor(cursor: str | None) -> tuple[str, int] | None:
    """解析 `"<published_at>|<article_id>"`。

    非法游标返回 None（当作从头开始）而不是报错 ——
    游标是客户端存的东西，格式坏了不该让用户看到错误页。
    """
    if not cursor:
        return None
    if "|" not in cursor:
        return None
    ts, _, aid = cursor.rpartition("|")
    if not ts:
        return None
    try:
        return ts, int(aid)
    except ValueError:
        return None


def make_cursor(published_at: str, article_id: int) -> str:
    return f"{published_at}|{article_id}"


def select_feed(
    conn: sqlite3.Connection,
    *,
    channel: str | None,
    account_keys: list[str] | None,
    cursor: tuple[str, int] | None,
    limit: int,
) -> list[sqlite3.Row]:
    """跨来源取一页文章，按 (published_at DESC, article_id DESC)。

    ## 还需要跨来源去重吗

    **官网渠道内部不再需要**：`account = 部门`，同一篇通知在同一部门内
    只有一行（`dedupe_key = a<文章id>`，见 `app.hdusite.ingest.article_key`）。

    **跨渠道仍然需要**：实测发现同一篇内容会被**两个不同公众号**各发一次
    （如「绍兴校区教室篇」在「杭电学生」和「杭电后勤生活」同时出现）。

    所以这里仍按 `a<文章id>` 去重，但只在 `account_keys` 为空或多于一个时
    才做（单来源查询没必要）。

    Args:
        channel: 只取某个渠道；None = 全部渠道。
        account_keys: 只取这些来源；None = 该渠道下全部来源。
        cursor: 上一页最后一条的 (published_at, article_id)；None = 第一页。
        limit: 本页条数。
    """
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
        # 严格小于：同一时间戳时用 article_id 打破平局
        where.append(
            "(COALESCE(a.published_at, a.first_seen_at) < ? OR "
            "(COALESCE(a.published_at, a.first_seen_at) = ? AND a.id < ?))"
        )
        params.extend([ts, ts, aid])

    # 多取一些：去重会吃掉一部分
    dedupe = account_keys is None or len(account_keys) > 1
    params.append(limit * 3 if dedupe else limit)

    sql = f"""
        SELECT {ARTICLE_COLUMNS},
               COALESCE(a.published_at, a.first_seen_at) AS sort_key
        FROM article a
        JOIN account ac ON ac.id = a.account_id
        WHERE {' AND '.join(where)}
        ORDER BY sort_key DESC, a.id DESC
        LIMIT ?
    """
    rows = conn.execute(sql, params).fetchall()
    if not dedupe:
        return rows[:limit]
    return dedupe_by_article(rows)[:limit]


def article_body_key(url: str, article_id: int) -> str:
    """跨来源去重用的键。

    取 URL 里的 `a<数字>`。博达的文章 id 跨栏目、跨域名都稳定
    （同一篇内容被不同公众号转载时，微信的 URL 不同，所以对微信无效）。

    取不到就用本地的 article_id。

    **不用标题**：不同文章可能同标题
    （后勤发过两次「关于处理废旧物资的通知」），按标题去重会误删。
    """
    m = re.search(r"/c\d+(a\d+)/page\.htm", url or "")
    if m:
        return m.group(1)
    return f"#{article_id}"


def dedupe_by_article(rows: list[sqlite3.Row]) -> list[sqlite3.Row]:
    """按文章 id 去重，保留**已排序结果里第一条**（即最新）。

    输入必须已经按 sort_key 倒序排好。
    """
    seen: set[str] = set()
    out: list[sqlite3.Row] = []
    for row in rows:
        key = article_body_key(row["url"], int(row["article_id"]))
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
        where.append("ac.channel = ?")
        params.append(channel)
    if account_keys:
        placeholders = ",".join("?" * len(account_keys))
        where.append(f"ac.account_key IN ({placeholders})")
        params.extend(account_keys)

    sql = f"""
        SELECT COUNT(*) AS n
        FROM article a
        JOIN account ac ON ac.id = a.account_id
        WHERE {' AND '.join(where)}
    """
    return int(conn.execute(sql, params).fetchone()["n"])


def list_site_sources(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """列出官网渠道的所有**部门**及各自文章数。

    客户端用它在「选择学院 / 选择订阅部门」界面显示列表。
    一个部门 = 一行 = 可订阅单位。
    """
    return conn.execute(
        """
        SELECT ac.account_key AS account_key,
               ac.display_name AS display_name,
               ac.active AS active,
               (SELECT COUNT(*) FROM article a WHERE a.account_id = ac.id) AS articles
        FROM account ac
        WHERE ac.channel = 'site'
        ORDER BY ac.display_name ASC
        """
    ).fetchall()
