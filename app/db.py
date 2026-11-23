"""本地文章库：SQLite schema 和基础写入。

设计要点：
- `account`：一个公众号一行，`account_key` 用 wechrss 的 `MP_WXS_<bid>`。
- `article`：一篇文章一行；`dedupe_key` 用 wechrss 的 `review_id`（稳定、不透明）。
- `feed`：事件流；`new` / `updated`，游标就是 `seq`。
- `updated` 只对“有意义的元数据变化”产生：URL、标题、摘要、封面、作者、发布时间。
  阅读数/点赞数每次同步都可能变，只更新字段，不发事件，避免噪声。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

CHINA_TZ = timezone(timedelta(hours=8))

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS account (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    channel       TEXT NOT NULL,
    account_key   TEXT NOT NULL,
    display_name  TEXT NOT NULL,
    -- 1=wechrss 里仍存在（包括被禁用）；0=已从 wechrss 删除
    active        INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL,
    UNIQUE (channel, account_key)
);

CREATE TABLE IF NOT EXISTS article (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id     INTEGER NOT NULL REFERENCES account(id),
    dedupe_key     TEXT NOT NULL,
    url            TEXT,
    url_status     TEXT NOT NULL DEFAULT 'pending',
    title          TEXT,
    summary        TEXT,
    summary_status TEXT NOT NULL DEFAULT 'pending',
    summary_checked_at TEXT,
    cover_url      TEXT,
    author         TEXT,
    published_at   TEXT,
    read_num       INTEGER,
    like_num       INTEGER,
    first_seen_at  TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    last_seen_at   TEXT NOT NULL,
    UNIQUE (account_id, dedupe_key)
);

CREATE TABLE IF NOT EXISTS feed (
    seq         INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id  INTEGER NOT NULL REFERENCES account(id),
    article_id  INTEGER NOT NULL REFERENCES article(id),
    kind        TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_feed_account_seq ON feed(account_id, seq);
CREATE INDEX IF NOT EXISTS idx_article_account ON article(account_id, dedupe_key);

-- 阶段 4：请求日志与 IP 封禁
-- request_log 只记访问元数据，不记 API key、不记请求体
CREATE TABLE IF NOT EXISTS request_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ip          TEXT NOT NULL,
    method      TEXT NOT NULL,
    path        TEXT NOT NULL,
    status      INTEGER NOT NULL,
    latency_ms  INTEGER NOT NULL,
    account     TEXT,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_request_log_created ON request_log(created_at);
CREATE INDEX IF NOT EXISTS idx_request_log_ip_created ON request_log(ip, created_at);

-- ip_ban 用 epoch 秒比较过期时间，避免时区/字符串格式问题
CREATE TABLE IF NOT EXISTS ip_ban (
    ip          TEXT PRIMARY KEY,
    reason      TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    until_epoch INTEGER NOT NULL,
    created_by  TEXT NOT NULL DEFAULT 'auto'
);
CREATE INDEX IF NOT EXISTS idx_ip_ban_until ON ip_ban(until_epoch);
"""

MEANINGFUL_FIELDS = (
    "url",
    "url_status",
    "title",
    "summary",
    "cover_url",
    "published_at",
)


class DbError(Exception):
    """本地数据库无法初始化或写入。"""


def now_iso() -> str:
    return datetime.now(CHINA_TZ).isoformat(timespec="seconds")


def to_iso(timestamp: int | None) -> str | None:
    if timestamp is None:
        return None
    return datetime.fromtimestamp(timestamp, CHINA_TZ).isoformat(timespec="seconds")


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(path: Path) -> None:
    with connect(path) as conn:
        conn.executescript(SCHEMA)
        # 兼容已经创建过的 data/info.db
        _ensure_column(
            conn, "article", "summary_status", "TEXT NOT NULL DEFAULT 'pending'"
        )
        _ensure_column(conn, "article", "summary_checked_at", "TEXT")
        _ensure_column(
            conn, "account", "active", "INTEGER NOT NULL DEFAULT 1"
        )

        # 旧库兼容：已经有摘要但状态还是 pending 的，标记为 ready
        conn.execute(
            "UPDATE article SET summary_status = 'ready' "
            "WHERE summary IS NOT NULL AND summary != '' "
            "AND summary_status = 'pending'"
        )
        # 修复：状态是 ready 但摘要为空（曾被 wechrss 空值覆盖），重新排队
        conn.execute(
            "UPDATE article SET summary_status = 'pending' "
            "WHERE (summary IS NULL OR summary = '') "
            "AND summary_status = 'ready'"
        )


def _ensure_column(
    conn: sqlite3.Connection,
    table: str,
    column: str,
    definition: str,
) -> None:
    columns = {
        row["name"] for row in conn.execute(f"PRAGMA table_info({table})")
    }
    if column not in columns:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def upsert_account(
    conn: sqlite3.Connection,
    channel: str,
    account_key: str,
    display_name: str,
    now: str,
) -> tuple[int, bool]:
    """返回 (account_id, 是否新建)。名称变化只更新，不发 feed 事件。"""

    row = conn.execute(
        "SELECT id, display_name, active FROM account "
        "WHERE channel = ? AND account_key = ?",
        (channel, account_key),
    ).fetchone()

    if row is not None:
        if row["display_name"] != display_name or not row["active"]:
            conn.execute(
                "UPDATE account SET display_name = ?, active = 1 WHERE id = ?",
                (display_name, row["id"]),
            )
        return int(row["id"]), False

    cursor = conn.execute(
        "INSERT INTO account (channel, account_key, display_name, created_at) "
        "VALUES (?, ?, ?, ?)",
        (channel, account_key, display_name, now),
    )
    return int(cursor.lastrowid), True


def find_account(
    conn: sqlite3.Connection,
    channel: str,
    account_key: str,
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM account WHERE channel = ? AND account_key = ?",
        (channel, account_key),
    ).fetchone()


def _insert_feed(
    conn: sqlite3.Connection,
    account_id: int,
    article_id: int,
    kind: str,
    now: str,
) -> None:
    conn.execute(
        "INSERT INTO feed (account_id, article_id, kind, created_at) "
        "VALUES (?, ?, ?, ?)",
        (account_id, article_id, kind, now),
    )


def upsert_article(
    conn: sqlite3.Connection,
    account_id: int,
    dedupe_key: str,
    fields: dict[str, Any],
    now: str,
) -> tuple[int, str]:
    """返回 (article_id, kind)。

    kind 为 'new' / 'updated' / ''（无变化）。
    """

    row = conn.execute(
        "SELECT * FROM article WHERE account_id = ? AND dedupe_key = ?",
        (account_id, dedupe_key),
    ).fetchone()

    if row is None:
        url = fields.get("url")
        values = (
            url,
            "ready" if url else fields.get("url_status", "pending"),
            fields.get("title"),
            fields.get("summary"),
            fields.get("cover_url"),
            fields.get("author"),
            fields.get("published_at"),
            fields.get("read_num"),
            fields.get("like_num"),
        )
        cursor = conn.execute(
            "INSERT INTO article ("
            "account_id, dedupe_key, url, url_status, title, summary, cover_url, "
            "author, published_at, read_num, like_num, "
            "first_seen_at, updated_at, last_seen_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (account_id, dedupe_key, *values, now, now, now),
        )
        article_id = int(cursor.lastrowid)
        _insert_feed(conn, account_id, article_id, "new", now)
        return article_id, "new"

    article_id = int(row["id"])

    # 关键：wechrss 里经常是空值；空值不能覆盖我们已经补好的字段。
    # 例如 /review/single 补的 summary，不能被下一次同步的 NULL 清掉。
    merged_url = fields.get("url") or row["url"]
    merged = {
        "url": merged_url,
        "url_status": "ready" if merged_url else "pending",
        "title": fields.get("title") or row["title"],
        "summary": fields.get("summary") or row["summary"],
        "cover_url": fields.get("cover_url") or row["cover_url"],
        "author": fields.get("author") or row["author"],
        "published_at": fields.get("published_at") or row["published_at"],
        "read_num": (
            fields.get("read_num")
            if fields.get("read_num") is not None
            else row["read_num"]
        ),
        "like_num": (
            fields.get("like_num")
            if fields.get("like_num") is not None
            else row["like_num"]
        ),
    }

    values = (
        merged["url"],
        merged["url_status"],
        merged["title"],
        merged["summary"],
        merged["cover_url"],
        merged["author"],
        merged["published_at"],
        merged["read_num"],
        merged["like_num"],
    )

    changed = any(row[field] != merged[field] for field in MEANINGFUL_FIELDS)

    if changed:
        conn.execute(
            "UPDATE article SET "
            "url = ?, url_status = ?, title = ?, summary = ?, cover_url = ?, "
            "author = ?, published_at = ?, read_num = ?, like_num = ?, "
            "updated_at = ?, last_seen_at = ? "
            "WHERE id = ?",
            (*values, now, now, article_id),
        )
        _insert_feed(conn, account_id, article_id, "updated", now)
        return article_id, "updated"

    # 只有阅读数/点赞数/“最近看到时间”变化：更新字段，不发事件
    conn.execute(
        "UPDATE article SET read_num = ?, like_num = ?, last_seen_at = ? WHERE id = ?",
        (merged["read_num"], merged["like_num"], now, article_id),
    )
    return article_id, ""


def count_rows(conn: sqlite3.Connection, table: str) -> int:
    if table not in {"account", "article", "feed"}:
        raise ValueError(f"不支持的表：{table}")
    return int(conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"])


def apply_enrichment(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    summary: str | None,
    url: str | None,
    cover_url: str | None,
    published_at: str | None,
    status: str,
    now: str,
) -> bool:
    """把 `/review/single` 的补全结果写回。

    返回是否产生了“有意义的更新”（summary/url/cover/published_at 变化）。
    summary_status 无论是否变化都会更新，避免重复请求。
    """

    updates: dict[str, Any] = {
        "summary_status": status,
        "summary_checked_at": now,
        "last_seen_at": now,
    }
    meaningful = False

    if summary and summary != row["summary"]:
        updates["summary"] = summary
        meaningful = True
    if url and url != row["url"]:
        updates["url"] = url
        updates["url_status"] = "ready"
        meaningful = True
    if cover_url and cover_url != row["cover_url"]:
        updates["cover_url"] = cover_url
        meaningful = True
    if published_at and not row["published_at"]:
        updates["published_at"] = published_at
        meaningful = True

    if meaningful:
        updates["updated_at"] = now

    set_clause = ", ".join(f"{key} = ?" for key in updates)
    conn.execute(
        f"UPDATE article SET {set_clause} WHERE id = ?",
        (*updates.values(), row["id"]),
    )

    if meaningful:
        _insert_feed(conn, int(row["account_id"]), int(row["id"]), "updated", now)

    return meaningful


def mark_enrichment_failed(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    now: str,
) -> None:
    """单篇补全失败：标记 failed，避免下一轮立刻重复请求。"""

    conn.execute(
        "UPDATE article SET summary_status = 'failed', summary_checked_at = ?, "
        "last_seen_at = ? WHERE id = ?",
        (now, now, row["id"]),
    )


# ---------------------------------------------------------------------------
# 查询接口用的只读辅助函数
# ---------------------------------------------------------------------------
#
# 客户端游标是 feed.seq，所以所有查询都以 feed 为主表：
# - 增量拉取：feed.seq > cursor，按 seq 升序；
# - 最新 N 篇：每篇文章只取它“最后一次事件”，再按 seq 倒排取 N 篇。
#
# 返回的列名故意和 API 的 item 字段接近，减少路由里再做一层映射。

FEED_COLUMNS = """
    f.seq              AS seq,
    f.kind             AS kind,
    f.created_at       AS ingested_at,
    a.id               AS article_id,
    a.dedupe_key       AS dedupe_key,
    a.url              AS url,
    a.url_status       AS url_status,
    a.title            AS title,
    a.summary          AS summary,
    a.summary_status   AS summary_status,
    a.cover_url        AS cover_url,
    a.published_at     AS published_at,
    a.first_seen_at    AS first_seen_at,
    a.updated_at       AS updated_at
"""


def find_accounts_by_name(
    conn: sqlite3.Connection,
    channel: str,
    display_name: str,
) -> list[sqlite3.Row]:
    """按展示名查公众号。

    展示名允许重复（不同公众号可能重名），所以返回列表；
    路由层要判断“0 个 / 1 个 / 多个”三种情况。
    """

    return conn.execute(
        "SELECT * FROM account "
        "WHERE channel = ? AND display_name = ? COLLATE NOCASE AND active = 1",
        (channel, display_name),
    ).fetchall()


def deactivate_missing_accounts(
    conn: sqlite3.Connection,
    channel: str,
    active_keys: set[str],
) -> int:
    """把 wechrss 里已经不存在的公众号标记为 inactive。

    只标记，不删除本地文章/feed：
    - 终端不应再拉到一个已经被浏览器端删除的号；
    - 如果以后重新添加同一个 book_id，`upsert_account` 会把 active 改回 1，
      历史文章仍然在。
    """

    keys = sorted(active_keys)
    if keys:
        placeholders = ",".join("?" for _ in keys)
        cursor = conn.execute(
            f"UPDATE account SET active = 0 "
            f"WHERE channel = ? AND active = 1 "
            f"AND account_key NOT IN ({placeholders})",
            (channel, *keys),
        )
    else:
        cursor = conn.execute(
            "UPDATE account SET active = 0 WHERE channel = ? AND active = 1",
            (channel,),
        )
    conn.commit()
    return cursor.rowcount


def max_feed_seq(conn: sqlite3.Connection, account_id: int) -> int:
    """该公众号当前最大的 feed 游标；没有事件时返回 0。"""

    row = conn.execute(
        "SELECT COALESCE(MAX(seq), 0) AS seq FROM feed WHERE account_id = ?",
        (account_id,),
    ).fetchone()
    return int(row["seq"])


def select_feed_events(
    conn: sqlite3.Connection,
    account_id: int,
    cursor: int,
    limit: int,
) -> list[sqlite3.Row]:
    """增量事件：seq > cursor，按 seq 升序。

    调用方通常传 limit+1 来判断 has_more。
    """

    return conn.execute(
        f"""
        SELECT {FEED_COLUMNS}
        FROM feed f
        JOIN article a ON a.id = f.article_id
        WHERE f.account_id = ? AND f.seq > ?
        ORDER BY f.seq ASC
        LIMIT ?
        """,
        (account_id, cursor, limit),
    ).fetchall()


def select_latest_articles(
    conn: sqlite3.Connection,
    account_id: int,
    limit: int,
) -> list[sqlite3.Row]:
    """每篇文章只保留最后一次事件，取最新的 limit 篇，按 seq 升序返回。

    为什么要“每篇最后一次事件”：
    - 一篇文章可能先后有 new、updated 多条事件；
    - latest 接口表达的是“这个号最新的 N 篇文章”，不是“最新 N 条事件”；
    - 取最后一次事件，客户端拿到的 kind 和元数据都是最新的。

    内层按 max_seq 倒序取 N 篇，外层再按 seq 升序，
    这样返回顺序和增量接口一致，客户端不用区分两种排序。
    """

    return conn.execute(
        f"""
        SELECT {FEED_COLUMNS}
        FROM feed f
        JOIN article a ON a.id = f.article_id
        JOIN (
            SELECT article_id, MAX(seq) AS max_seq
            FROM feed
            WHERE account_id = ?
            GROUP BY article_id
            ORDER BY max_seq DESC
            LIMIT ?
        ) newest ON newest.max_seq = f.seq
        ORDER BY f.seq ASC
        """,
        (account_id, limit),
    ).fetchall()


# ---------------------------------------------------------------------------
# 阶段 4：请求日志与 IP 封禁
# ---------------------------------------------------------------------------


def log_request(
    conn: sqlite3.Connection,
    *,
    ip: str,
    method: str,
    path: str,
    status: int,
    latency_ms: int,
    account: str | None,
    now: str,
) -> None:
    """写一条访问日志。

    不记录 API key、请求体、响应体；`account` 只取查询参数里的公众号标识。
    """

    conn.execute(
        "INSERT INTO request_log "
        "(ip, method, path, status, latency_ms, account, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (ip, method, path, status, latency_ms, account, now),
    )
    conn.commit()


def ban_ip(
    conn: sqlite3.Connection,
    *,
    ip: str,
    reason: str,
    seconds: int,
    now_epoch: int,
    now: str,
    created_by: str = "auto",
) -> int:
    """封禁/续期一个 IP，返回新的 until_epoch。

    已有更长的封禁时保留更长的那个，避免自动封禁把手工长期封禁缩短。
    """

    until = now_epoch + max(1, int(seconds))
    conn.execute(
        """
        INSERT INTO ip_ban (ip, reason, created_at, until_epoch, created_by)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(ip) DO UPDATE SET
            reason = excluded.reason,
            created_at = excluded.created_at,
            until_epoch = CASE
                WHEN excluded.until_epoch > ip_ban.until_epoch
                THEN excluded.until_epoch
                ELSE ip_ban.until_epoch
            END,
            created_by = excluded.created_by
        """,
        (ip, reason, now, until, created_by),
    )
    conn.commit()
    row = conn.execute(
        "SELECT until_epoch FROM ip_ban WHERE ip = ?", (ip,)
    ).fetchone()
    return int(row["until_epoch"])


def active_bans(
    conn: sqlite3.Connection,
    now_epoch: int,
) -> dict[str, int]:
    """返回当前仍有效的 {ip: until_epoch}；顺手清掉过期记录。"""

    conn.execute("DELETE FROM ip_ban WHERE until_epoch <= ?", (now_epoch,))
    conn.commit()
    rows = conn.execute(
        "SELECT ip, until_epoch FROM ip_ban WHERE until_epoch > ?",
        (now_epoch,),
    ).fetchall()
    return {str(row["ip"]): int(row["until_epoch"]) for row in rows}


def list_bans(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM ip_ban ORDER BY until_epoch DESC"
    ).fetchall()


def remove_ban(conn: sqlite3.Connection, ip: str) -> bool:
    cursor = conn.execute("DELETE FROM ip_ban WHERE ip = ?", (ip,))
    conn.commit()
    return cursor.rowcount > 0


def prune_request_log(conn: sqlite3.Connection, before_iso: str) -> int:
    """删除早于 before_iso 的访问日志，返回删除行数。"""

    cursor = conn.execute(
        "DELETE FROM request_log WHERE created_at < ?", (before_iso,)
    )
    conn.commit()
    return cursor.rowcount
