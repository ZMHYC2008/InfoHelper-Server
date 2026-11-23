"""给 `article` 表加 `body` 列，存正文全文。

## 为什么必须存全文

实测（`tools/check_deadline_pos.py`，25 篇）：

```text
正文里有日期：24 篇
摘要（前 160 字）里有日期：9 篇
日期在 160 字之后：16 篇   ← AI 看不到
```

**16/25 的截止日期藏在摘要之外。** 只给 AI 摘要，
"四六级报名 9月28日截止" 这种最关键的信息就丢了，
AI 只能返回 `deadline=None`（实测真的发生了）。

## 为什么存在同一个表而不是新表

正文是文章的属性，1:1，且总是要一起读。
单独一张表只会让查询多一次 JOIN。
"""
from __future__ import annotations

import sqlite3


BODY_COLUMN = "body"


def ensure_body_column(conn: sqlite3.Connection) -> bool:
    """加 `article.body` 列（幂等）。返回是否新建。

    用 `ALTER TABLE ADD COLUMN` 而不是重建表：
    老库里已经有几百篇文章，重建要迁移数据，风险大于收益。
    新列默认 NULL，老文章靠 backfill 补。
    """
    cols = {
        row["name"]
        for row in conn.execute("PRAGMA table_info(article)").fetchall()
    }
    if BODY_COLUMN in cols:
        return False
    conn.execute(f"ALTER TABLE article ADD COLUMN {BODY_COLUMN} TEXT")
    conn.commit()
    return True


def articles_missing_body(
    conn: sqlite3.Connection,
    limit: int = 100,
    channel: str | None = None,
) -> list[sqlite3.Row]:
    """正文还没抓的文章。

    只挑有 URL 的 —— 没链接就抓不了。

    Args:
        channel: 只补某个渠道。`site` 优先 ——
            官网无验证码，成功率接近 100%；微信会撞验证码（实测）。
    """
    ensure_body_column(conn)
    where = ["a.body IS NULL", "a.url IS NOT NULL", "a.url_status = 'ready'"]
    params: list = []
    if channel:
        where.append("ac.channel = ?")
        params.append(channel)
    params.append(limit)
    return conn.execute(
        f"""
        SELECT a.id, a.url, a.title, a.summary
        FROM article a
        JOIN account ac ON ac.id = a.account_id
        WHERE {' AND '.join(where)}
        ORDER BY COALESCE(a.published_at, a.first_seen_at) DESC
        LIMIT ?
        """,
        params,
    ).fetchall()


def set_body(conn: sqlite3.Connection, article_id: int, body: str | None) -> None:
    """写正文。

    先确保列存在 —— 这样调用方不必记得先调 [ensure_body_column]。
    幂等且开销极小（一次 PRAGMA）。
    """
    ensure_body_column(conn)
    conn.execute(
        "UPDATE article SET body = ? WHERE id = ?",
        (body, article_id),
    )


def body_stats(conn: sqlite3.Connection) -> dict[str, int]:
    ensure_body_column(conn)
    total = conn.execute("SELECT COUNT(*) AS n FROM article").fetchone()["n"]
    with_body = conn.execute(
        "SELECT COUNT(*) AS n FROM article WHERE body IS NOT NULL"
    ).fetchone()["n"]
    return {
        "total": int(total),
        "with_body": int(with_body),
        "missing": int(total) - int(with_body),
    }
