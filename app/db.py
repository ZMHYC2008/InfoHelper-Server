"""本地文章库：SQLite schema 和基础写入。

## 身份（2026-11-23 v3）

- `account`：`account_key` 是**唯一主键**（微信 `MP_WXS_<bid>`、官网部门 `jwc` /
  学院 `computer`，跨渠道不冲突）。`channel` 只是展示/路由属性。
- `article`：`article_key = "<account_key>:<dedupe_key>"`，唯一约束
  `(account_key, dedupe_key)`。文章不再冗余 channel，来源信息只在 account 里。
- `feed`：`seq` 是客户端游标；只发 `new`。

## 抓取控制

- `next_sync_at`：到点尝试一次；NULL = 不抓（暂停/来源失效）。
- `sync_interval_minutes`：抓取成功后下次时间的基础周期。
- `last_status`：`ok` / `risk_control` / `auth_expired` / `error` / `paused`。
- 禁止抓取时段：账号级 `quiet_hours` 为空时继承全局 `[sync].quiet_hours`。

## 迁移

`init_db` 会自动把 v1（account.id / article.account_id）和 v2（article.channel）
迁到 v3；`feed.seq` 原值保留。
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
    account_key           TEXT PRIMARY KEY,
    channel               TEXT NOT NULL,
    display_name          TEXT NOT NULL,
    kind                  TEXT NOT NULL DEFAULT '',
    avatar_url            TEXT,
    -- 0 = 继承全局 [sync].default_interval_minutes
    sync_interval_minutes INTEGER NOT NULL DEFAULT 0,
    -- 空 = 继承全局 [sync].quiet_hours
    quiet_hours           TEXT,
    next_sync_at          TEXT,
    last_synced_at        TEXT,
    last_status           TEXT,
    created_at            TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS article (
    article_key    TEXT PRIMARY KEY,
    account_key    TEXT NOT NULL,
    dedupe_key     TEXT NOT NULL,
    url            TEXT,
    url_status     TEXT NOT NULL DEFAULT 'pending',
    title          TEXT,
    summary        TEXT,
    summary_status TEXT NOT NULL DEFAULT 'pending',
    cover_url      TEXT,
    published_at   TEXT NOT NULL,
    first_seen_at  TEXT NOT NULL,
    UNIQUE (account_key, dedupe_key)
);

CREATE TABLE IF NOT EXISTS feed (
    seq          INTEGER PRIMARY KEY AUTOINCREMENT,
    article_key  TEXT NOT NULL,
    kind         TEXT NOT NULL,
    created_at   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_feed_article_seq ON feed(article_key, seq);
CREATE INDEX IF NOT EXISTS idx_article_account_ts
    ON article(account_key, published_at DESC);
CREATE INDEX IF NOT EXISTS idx_article_published
    ON article(published_at DESC);
CREATE INDEX IF NOT EXISTS idx_account_due
    ON account(next_sync_at);

-- 小型运行时状态（account_issue / 风控暂停），和数据库一起事务
CREATE TABLE IF NOT EXISTS app_meta (
    key    TEXT PRIMARY KEY,
    value  TEXT NOT NULL
);

-- 阶段 4：请求日志与 IP 封禁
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

CREATE TABLE IF NOT EXISTS ip_ban (
    ip          TEXT PRIMARY KEY,
    reason      TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    until_epoch INTEGER NOT NULL,
    created_by  TEXT NOT NULL DEFAULT 'auto'
);
CREATE INDEX IF NOT EXISTS idx_ip_ban_until ON ip_ban(until_epoch);

-- 二课活动（`/v1/activities`）。和 article/feed 完全独立：
-- 活动是「有生命周期的状态」，不是归档的资讯，所以只存当前有效的那一批。
CREATE TABLE IF NOT EXISTS activity (
    -- "erke:<activityId>"，activityId 是 19 位随机串（不是自增数字）
    activity_key  TEXT PRIMARY KEY,
    source        TEXT NOT NULL DEFAULT 'erke',
    name          TEXT NOT NULL,
    -- 8 报名中 / 9 即将开始 / 10 签到中 / 11 待签退 / 12 签退中
    status_code   INTEGER NOT NULL,
    content_code  TEXT,
    type_code     TEXT,
    host_name     TEXT,
    position      TEXT,
    cover_url     TEXT,
    summary       TEXT,
    body          TEXT,
    start_at      TEXT,
    end_at        TEXT,
    apply_end_at  TEXT,
    quota         INTEGER,
    enrolled      INTEGER,
    -- 上游的创建/修改时间（不是我们第一次看到它的时候）
    created_at    TEXT,
    updated_at    TEXT,
    first_seen_at TEXT NOT NULL,
    last_seen_at  TEXT NOT NULL,
    -- 整条原始对象，上游加字段不用改表
    raw_json      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_activity_created ON activity(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_activity_start ON activity(start_at);

-- 客户端联调用的测试数据（`/v1/test/*`），和 account/article/feed 完全无关：
-- 不进账号列表、不进 /v1/posts 的 stats、不参与 /v1/feed 聚合。
-- 正文是 Markdown 原文（客户端自己渲染），也是全项目唯一一处「正文落库」。
CREATE TABLE IF NOT EXISTS test_article (
    -- 自增；对外 id 是 "test:<seq>"。删除后不复用，重发一定是新 id。
    seq          INTEGER PRIMARY KEY AUTOINCREMENT,
    title        TEXT NOT NULL,
    summary      TEXT NOT NULL DEFAULT '',
    body_md      TEXT NOT NULL,
    published_at TEXT NOT NULL,
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_test_article_published
    ON test_article(published_at DESC, seq DESC);
"""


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


def article_key(account_key: str, dedupe_key: str) -> str:
    """稳定的文章身份：`<account_key>:<dedupe_key>`。"""
    return f"{account_key}:{dedupe_key}"


def init_db(path: Path) -> None:
    with connect(path) as conn:
        _migrate_legacy(conn)
        _migrate_v3(conn)
        conn.executescript(SCHEMA)
        _ensure_column(conn, "article", "summary_status", "TEXT NOT NULL DEFAULT 'pending'")
        _ensure_column(conn, "article", "summary_checked_at", "TEXT")
        _ensure_column(conn, "account", "kind", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "account", "avatar_url", "TEXT")
        _ensure_column(
            conn,
            "account",
            "sync_interval_minutes",
            "INTEGER NOT NULL DEFAULT 0",
        )
        _ensure_column(conn, "account", "quiet_hours", "TEXT")
        _ensure_column(conn, "account", "next_sync_at", "TEXT")
        _ensure_column(conn, "account", "last_synced_at", "TEXT")
        _ensure_column(conn, "account", "last_status", "TEXT")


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


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}


def _migrate_legacy(conn: sqlite3.Connection) -> None:
    """v1（自增 id 外键）→ v2（account_key/article_key）。"""

    tables = {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    if "article" not in tables:
        return
    if "account_id" not in _table_columns(conn, "article"):
        return

    conn.executescript(
        """
        BEGIN;
        ALTER TABLE account RENAME TO account_legacy;
        CREATE TABLE account (
            account_key           TEXT PRIMARY KEY,
            channel               TEXT NOT NULL,
            display_name          TEXT NOT NULL,
            kind                  TEXT NOT NULL DEFAULT '',
            avatar_url            TEXT,
            sync_interval_minutes INTEGER NOT NULL DEFAULT 360,
            next_sync_at          TEXT,
            last_synced_at        TEXT,
            last_status           TEXT,
            created_at            TEXT NOT NULL
        );
        INSERT INTO account (account_key, channel, display_name, created_at)
            SELECT account_key, channel, display_name, created_at
            FROM account_legacy;

        ALTER TABLE article RENAME TO article_legacy;
        CREATE TABLE article (
            article_key    TEXT PRIMARY KEY,
            account_key    TEXT NOT NULL,
            dedupe_key     TEXT NOT NULL,
            url            TEXT,
            url_status     TEXT NOT NULL DEFAULT 'pending',
            title          TEXT,
            summary        TEXT,
            summary_status TEXT NOT NULL DEFAULT 'pending',
            cover_url      TEXT,
            published_at   TEXT NOT NULL,
            first_seen_at  TEXT NOT NULL,
            UNIQUE (account_key, dedupe_key)
        );
        INSERT INTO article (
            article_key, account_key, dedupe_key, url, url_status,
            title, summary, summary_status, cover_url, published_at, first_seen_at
        )
        SELECT
            ac.account_key || ':' || a.dedupe_key,
            ac.account_key, a.dedupe_key,
            a.url, a.url_status, a.title, a.summary, a.summary_status,
            a.cover_url, COALESCE(a.published_at, a.first_seen_at), a.first_seen_at
        FROM article_legacy a
        JOIN account_legacy ac ON ac.id = a.account_id;

        ALTER TABLE feed RENAME TO feed_legacy;
        CREATE TABLE feed (
            seq          INTEGER PRIMARY KEY AUTOINCREMENT,
            article_key  TEXT NOT NULL,
            kind         TEXT NOT NULL,
            created_at   TEXT NOT NULL
        );
        INSERT INTO feed (seq, article_key, kind, created_at)
        SELECT f.seq, ac.account_key || ':' || a.dedupe_key, f.kind, f.created_at
        FROM feed_legacy f
        JOIN article_legacy a ON a.id = f.article_id
        JOIN account_legacy ac ON ac.id = a.account_id;

        INSERT INTO sqlite_sequence (name, seq)
        SELECT 'feed', seq FROM sqlite_sequence
        WHERE name = 'feed_legacy'
          AND NOT EXISTS (SELECT 1 FROM sqlite_sequence WHERE name = 'feed');
        UPDATE sqlite_sequence
        SET seq = MAX(seq, COALESCE(
            (SELECT seq FROM sqlite_sequence WHERE name = 'feed_legacy'), 0
        ))
        WHERE name = 'feed';

        DROP TABLE feed_legacy;
        DROP TABLE article_legacy;
        DROP TABLE account_legacy;
        COMMIT;
        """
    )


def _migrate_v3(conn: sqlite3.Connection) -> None:
    """v2（article.channel + account.active/enabled）→ v3（只留唯一指向）。"""

    if "article" not in {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }:
        return
    if "channel" not in _table_columns(conn, "article"):
        return

    # v2 可能缺这些“后加”的列（早期 v2 只有 5 列）；先补齐，
    # 否则下面的 SELECT 会引用不存在的列。
    for column, definition in (
        ("kind", "TEXT NOT NULL DEFAULT ''"),
        ("avatar_url", "TEXT"),
        ("sync_interval_minutes", "INTEGER NOT NULL DEFAULT 0"),
        ("last_synced_at", "TEXT"),
        ("last_status", "TEXT"),
        ("next_sync_at", "TEXT"),
        ("quiet_hours", "TEXT"),
    ):
        _ensure_column(conn, "account", column, definition)

    account_cols = _table_columns(conn, "account")
    has_next = "next_sync_at" in account_cols
    has_enabled = "enabled" in account_cols
    has_active = "active" in account_cols

    # 迁移后的下次抓取时间：
    # - active=0 / enabled=0 → NULL（暂停）
    # - 否则用已有 next_sync_at；没有就 created_at（升级后立即抓一轮）
    next_expr = "next_sync_at" if has_next else "NULL"
    if has_enabled:
        next_expr = f"CASE WHEN enabled = 0 THEN NULL ELSE {next_expr} END"
    if has_active:
        next_expr = (
            f"CASE WHEN active = 0 THEN NULL "
            f"ELSE COALESCE({next_expr}, created_at) END"
        )
    else:
        next_expr = f"COALESCE({next_expr}, created_at)"

    conn.executescript(
        f"""
        BEGIN;
        ALTER TABLE account RENAME TO account_v2;
        CREATE TABLE account (
            account_key           TEXT PRIMARY KEY,
            channel               TEXT NOT NULL,
            display_name          TEXT NOT NULL,
            kind                  TEXT NOT NULL DEFAULT '',
            avatar_url            TEXT,
            sync_interval_minutes INTEGER NOT NULL DEFAULT 0,
            quiet_hours           TEXT,
            next_sync_at          TEXT,
            last_synced_at        TEXT,
            last_status           TEXT,
            created_at            TEXT NOT NULL
        );
        INSERT INTO account (
            account_key, channel, display_name, kind, avatar_url,
            sync_interval_minutes, quiet_hours, next_sync_at,
            last_synced_at, last_status, created_at
        )
        SELECT account_key, channel, display_name, kind, avatar_url,
               sync_interval_minutes, NULL, {next_expr}, last_synced_at,
               NULL, created_at
        FROM account_v2;

        ALTER TABLE article RENAME TO article_v2;
        CREATE TABLE article (
            article_key    TEXT PRIMARY KEY,
            account_key    TEXT NOT NULL,
            dedupe_key     TEXT NOT NULL,
            url            TEXT,
            url_status     TEXT NOT NULL DEFAULT 'pending',
            title          TEXT,
            summary        TEXT,
            summary_status TEXT NOT NULL DEFAULT 'pending',
            cover_url      TEXT,
            published_at   TEXT NOT NULL,
            first_seen_at  TEXT NOT NULL,
            UNIQUE (account_key, dedupe_key)
        );
        INSERT INTO article (
            article_key, account_key, dedupe_key, url, url_status,
            title, summary, summary_status, cover_url, published_at, first_seen_at
        )
        SELECT account_key || ':' || dedupe_key, account_key, dedupe_key,
               url, url_status, title, summary, summary_status, cover_url,
               published_at, first_seen_at
        FROM article_v2;

        ALTER TABLE feed RENAME TO feed_v2;
        CREATE TABLE feed (
            seq          INTEGER PRIMARY KEY AUTOINCREMENT,
            article_key  TEXT NOT NULL,
            kind         TEXT NOT NULL,
            created_at   TEXT NOT NULL
        );
        INSERT INTO feed (seq, article_key, kind, created_at)
        SELECT f.seq, a.account_key || ':' || a.dedupe_key, f.kind, f.created_at
        FROM feed_v2 f
        JOIN article_v2 a ON a.article_key = f.article_key;

        INSERT INTO sqlite_sequence (name, seq)
        SELECT 'feed', seq FROM sqlite_sequence
        WHERE name = 'feed_v2'
          AND NOT EXISTS (SELECT 1 FROM sqlite_sequence WHERE name = 'feed');
        UPDATE sqlite_sequence
        SET seq = MAX(seq, COALESCE(
            (SELECT seq FROM sqlite_sequence WHERE name = 'feed_v2'), 0
        ))
        WHERE name = 'feed';

        DROP TABLE feed_v2;
        DROP TABLE article_v2;
        DROP TABLE account_v2;
        COMMIT;
        """
    )


# ---------------------------------------------------------------------------
# 账号
# ---------------------------------------------------------------------------


def upsert_account(
    conn: sqlite3.Connection,
    channel: str,
    account_key: str,
    display_name: str,
    now: str,
) -> bool:
    """返回是否新建。已存在时只更新展示名/渠道。"""

    inserted = conn.execute(
        "INSERT INTO account (account_key, channel, display_name, created_at) "
        "VALUES (?, ?, ?, ?) ON CONFLICT(account_key) DO NOTHING",
        (account_key, channel, display_name, now),
    )
    if inserted.rowcount:
        return True

    conn.execute(
        "UPDATE account SET channel = ?, display_name = ? "
        "WHERE account_key = ? AND (channel <> ? OR display_name <> ?)",
        (channel, display_name, account_key, channel, display_name),
    )
    return False


def find_account(
    conn: sqlite3.Connection, account_key: str
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM account WHERE account_key = ?", (account_key,)
    ).fetchone()


def find_accounts_by_name(
    conn: sqlite3.Connection,
    channel: str,
    display_name: str,
) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM account "
        "WHERE channel = ? AND display_name = ? COLLATE NOCASE",
        (channel, display_name),
    ).fetchall()


def list_accounts(
    conn: sqlite3.Connection, channel: str | None = None
) -> list[sqlite3.Row]:
    if channel:
        return conn.execute(
            "SELECT * FROM account WHERE channel = ? "
            "ORDER BY display_name",
            (channel,),
        ).fetchall()
    return conn.execute(
        "SELECT * FROM account ORDER BY channel, display_name"
    ).fetchall()


def list_accounts_with_counts(
    conn: sqlite3.Connection, channel: str | None = None
) -> list[sqlite3.Row]:
    where = "WHERE ac.channel = ?" if channel else ""
    params: tuple[Any, ...] = (channel,) if channel else ()
    return conn.execute(
        f"""
        SELECT ac.*,
               (SELECT COUNT(*) FROM article a
                WHERE a.account_key = ac.account_key) AS articles
        FROM account ac
        {where}
        ORDER BY ac.channel, ac.display_name
        """,
        params,
    ).fetchall()


def set_account_meta(
    conn: sqlite3.Connection,
    account_key: str,
    *,
    interval_minutes: int | None = None,
    quiet_hours: str | None = None,
    next_sync_at: str | None = None,
    clear_next: bool = False,
    kind: str | None = None,
    avatar_url: str | None = None,
    display_name: str | None = None,
) -> bool:
    """更新账号的展示/调度属性。

    `quiet_hours=""` 表示清空（回到继承全局）；`interval_minutes=0` 同理。
    """

    fields: list[str] = []
    params: list[Any] = []
    if interval_minutes is not None:
        fields.append("sync_interval_minutes = ?")
        params.append(max(0, min(int(interval_minutes), 10080)))
    if quiet_hours is not None:
        fields.append("quiet_hours = ?")
        params.append(quiet_hours.strip() or None)
    if clear_next:
        fields.append("next_sync_at = NULL")
    elif next_sync_at is not None:
        fields.append("next_sync_at = ?")
        params.append(next_sync_at)
    if kind is not None:
        fields.append("kind = ?")
        params.append(kind)
    if avatar_url is not None:
        fields.append("avatar_url = ?")
        params.append(avatar_url)
    if display_name is not None:
        fields.append("display_name = ?")
        params.append(display_name)
    if not fields:
        return False
    params.append(account_key)
    cursor = conn.execute(
        f"UPDATE account SET {', '.join(fields)} WHERE account_key = ?",
        params,
    )
    conn.commit()
    return cursor.rowcount > 0


def mark_synced(
    conn: sqlite3.Connection,
    account_key: str,
    *,
    status: str,
    next_sync_at: str | None,
) -> None:
    """同步尝试结束后写回状态和下次时间（next_sync_at=None 表示暂停）。"""

    conn.execute(
        "UPDATE account SET last_synced_at = ?, last_status = ?, "
        "next_sync_at = ? WHERE account_key = ?",
        (now_iso(), status, next_sync_at, account_key),
    )


def due_accounts(
    conn: sqlite3.Connection, now: str | None = None, *, channel: str | None = None
) -> list[sqlite3.Row]:
    """到点的账号（本地判断，不发请求），可限定渠道。"""

    query = "SELECT * FROM account WHERE next_sync_at IS NOT NULL AND next_sync_at <= ?"
    params = (now or now_iso(),)
    if channel is not None:
        query += " AND channel = ?"
        params += (channel,)
    return conn.execute(query + " ORDER BY next_sync_at", params).fetchall()


# ---------------------------------------------------------------------------
# 文章
# ---------------------------------------------------------------------------


def _insert_feed(
    conn: sqlite3.Connection,
    key: str,
    kind: str,
    now: str,
) -> None:
    conn.execute(
        "INSERT INTO feed (article_key, kind, created_at) VALUES (?, ?, ?)",
        (key, kind, now),
    )


def upsert_article(
    conn: sqlite3.Connection,
    account_key: str,
    dedupe_key: str,
    fields: dict[str, Any],
    now: str,
) -> tuple[str, str]:
    """插入新文章；已存在跳过（不更新）。返回 (article_key, "new" | "")。"""

    key = article_key(account_key, dedupe_key)
    published_at = fields.get("published_at") or now
    inserted = conn.execute(
        "INSERT INTO article ("
        "article_key, account_key, dedupe_key, url, url_status, "
        "title, summary, summary_status, cover_url, published_at, first_seen_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(article_key) DO NOTHING",
        (
            key,
            account_key,
            dedupe_key,
            fields.get("url"),
            "ready" if fields.get("url") else fields.get("url_status", "pending"),
            fields.get("title"),
            fields.get("summary"),
            fields.get("summary_status")
            or ("ready" if fields.get("summary") else "pending"),
            fields.get("cover_url"),
            published_at,
            now,
        ),
    )
    if not inserted.rowcount:
        return key, ""
    _insert_feed(conn, key, "new", now)
    return key, "new"


def apply_enrichment(
    conn: sqlite3.Connection,
    key: str,
    *,
    summary: str | None,
    url: str | None,
    cover_url: str | None,
    now: str,
) -> bool:
    """手动补全：只填空，不发 feed 事件。"""

    row = conn.execute(
        "SELECT * FROM article WHERE article_key = ?", (key,)
    ).fetchone()
    if row is None:
        return False

    updates: dict[str, Any] = {}
    if summary and not row["summary"]:
        updates["summary"] = summary
        updates["summary_status"] = "ready"
    if url and not row["url"]:
        updates["url"] = url
        updates["url_status"] = "ready"
    if cover_url and not row["cover_url"]:
        updates["cover_url"] = cover_url

    if not updates:
        return False

    set_clause = ", ".join(f"{name} = ?" for name in updates)
    conn.execute(
        f"UPDATE article SET {set_clause} WHERE article_key = ?",
        (*updates.values(), key),
    )
    return True


def mark_enrichment_failed(
    conn: sqlite3.Connection,
    key: str,
    *,
    now: str,
) -> None:
    conn.execute(
        "UPDATE article SET summary_status = 'failed' WHERE article_key = ?",
        (key,),
    )


def count_rows(conn: sqlite3.Connection, table: str) -> int:
    if table not in {"account", "article", "feed"}:
        raise ValueError(f"不支持的表：{table}")
    return int(conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"])


# ---------------------------------------------------------------------------
# 查询（客户端游标是 feed.seq）
# ---------------------------------------------------------------------------

FEED_COLUMNS = """
    f.seq              AS seq,
    f.kind             AS kind,
    f.created_at       AS ingested_at,
    a.article_key      AS article_key,
    a.dedupe_key       AS dedupe_key,
    a.url              AS url,
    a.url_status       AS url_status,
    a.title            AS title,
    a.summary          AS summary,
    a.summary_status   AS summary_status,
    a.cover_url        AS cover_url,
    a.published_at     AS published_at,
    a.first_seen_at    AS first_seen_at
"""


def max_feed_seq(conn: sqlite3.Connection, account_key: str) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(f.seq), 0) AS seq "
        "FROM feed f JOIN article a ON a.article_key = f.article_key "
        "WHERE a.account_key = ?",
        (account_key,),
    ).fetchone()
    return int(row["seq"])


def select_feed_events(
    conn: sqlite3.Connection,
    account_key: str,
    cursor: int,
    limit: int,
) -> list[sqlite3.Row]:
    return conn.execute(
        f"""
        SELECT {FEED_COLUMNS}
        FROM feed f
        JOIN article a ON a.article_key = f.article_key
        WHERE a.account_key = ? AND f.seq > ?
        ORDER BY f.seq ASC
        LIMIT ?
        """,
        (account_key, cursor, limit),
    ).fetchall()


def select_latest_articles(
    conn: sqlite3.Connection,
    account_key: str,
    limit: int,
) -> list[sqlite3.Row]:
    return conn.execute(
        f"""
        SELECT {FEED_COLUMNS}
        FROM feed f
        JOIN article a ON a.article_key = f.article_key
        JOIN (
            SELECT f2.article_key AS article_key, MAX(f2.seq) AS max_seq
            FROM feed f2
            JOIN article a2 ON a2.article_key = f2.article_key
            WHERE a2.account_key = ?
            GROUP BY f2.article_key
            ORDER BY max_seq DESC
            LIMIT ?
        ) newest ON newest.max_seq = f.seq
        ORDER BY f.seq ASC
        """,
        (account_key, limit),
    ).fetchall()


def get_article(conn: sqlite3.Connection, key: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT a.*, ac.channel AS channel, ac.display_name AS account_name, "
        "COALESCE(a.published_at, a.first_seen_at) AS sort_key "
        "FROM article a JOIN account ac ON ac.account_key = a.account_key "
        "WHERE a.article_key = ?",
        (key,),
    ).fetchone()


def get_setting(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute(
        "SELECT value FROM app_meta WHERE key = ?", (key,)
    ).fetchone()
    return str(row["value"]) if row is not None else default


def set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO app_meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
    conn.commit()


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
    cursor = conn.execute(
        "DELETE FROM request_log WHERE created_at < ?", (before_iso,)
    )
    conn.commit()
    return cursor.rowcount
