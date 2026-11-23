"""本地文章库：SQLite schema 和基础写入。

## 身份（2026-11-23 定稿）

- `account`：`(channel, account_key)` 是唯一身份。`account_key` 是业务键
  （微信 `MP_WXS_<bid>`、官网部门 `jwc`），跨库、重建都稳定。
- `article`：`article_key = "<channel>:<account_key>:<dedupe_key>"` 是唯一身份，
  `(channel, account_key, dedupe_key)` 同时有唯一约束。不再有自增 id 对外。
- `feed`：`seq` 是客户端游标，保持自增；只发 `new` 事件。

## 为什么砍掉字段

按用户 2026-11-23 的决定：文章抓到就不再更新，所以
`author` / `read_num` / `like_num` / `last_seen_at` / `updated_at` /
`summary_checked_at` / `body` 全部去掉。`summary_status` / `url_status`
只用于「手动补全」筛缺，不跑自动 update。

## 迁移

`init_db` 会检测旧结构（`article.account_id` 存在）并自动重建三张表，
`feed.seq` 原值保留，客户端游标不失效。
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
    channel       TEXT NOT NULL,
    account_key   TEXT NOT NULL,
    display_name  TEXT NOT NULL,
    -- 1=仍存在（包括被禁用）；0=已删除
    active        INTEGER NOT NULL DEFAULT 1,
    -- 1=参与抓取；0=保留但暂停
    enabled       INTEGER NOT NULL DEFAULT 1,
    -- 展示类型：公众号 / 部门 / 学院
    kind          TEXT NOT NULL DEFAULT '',
    -- 头像：本地相对路径（/avatars/...）或原始 URL
    avatar_url    TEXT,
    -- 每账号拉取周期（分钟）；wechrss 默认 360
    sync_interval_minutes INTEGER NOT NULL DEFAULT 360,
    last_synced_at TEXT,
    next_sync_at  TEXT,
    created_at    TEXT NOT NULL,
    PRIMARY KEY (channel, account_key)
);

CREATE TABLE IF NOT EXISTS article (
    article_key    TEXT PRIMARY KEY,
    channel        TEXT NOT NULL,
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
    UNIQUE (channel, account_key, dedupe_key)
);

CREATE TABLE IF NOT EXISTS feed (
    seq          INTEGER PRIMARY KEY AUTOINCREMENT,
    article_key  TEXT NOT NULL,
    kind         TEXT NOT NULL,
    created_at   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_feed_article_seq ON feed(article_key, seq);
CREATE INDEX IF NOT EXISTS idx_article_channel_ts
    ON article(channel, published_at DESC);
CREATE INDEX IF NOT EXISTS idx_article_account_ts
    ON article(channel, account_key, published_at DESC);

-- 小型运行时状态（account_issue 等），和数据库一起事务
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


def article_key(channel: str, account_key: str, dedupe_key: str) -> str:
    """稳定的文章身份。

    例：`wechat:MP_WXS_3073501248_xxx` / `site:jwc:a287347`。
    三段都由业务键组成，重建库、换机器都不变。
    """
    return f"{channel}:{account_key}:{dedupe_key}"


def init_db(path: Path) -> None:
    with connect(path) as conn:
        _migrate_legacy(conn)
        conn.executescript(SCHEMA)
        # 已存在的库补列（幂等）
        _ensure_column(conn, "article", "summary_status", "TEXT NOT NULL DEFAULT 'pending'")
        _ensure_column(conn, "article", "summary_checked_at", "TEXT")
        _ensure_column(conn, "account", "active", "INTEGER NOT NULL DEFAULT 1")
        _ensure_column(conn, "account", "enabled", "INTEGER NOT NULL DEFAULT 1")
        _ensure_column(conn, "account", "kind", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "account", "avatar_url", "TEXT")
        _ensure_column(
            conn,
            "account",
            "sync_interval_minutes",
            "INTEGER NOT NULL DEFAULT 360",
        )
        _ensure_column(conn, "account", "last_synced_at", "TEXT")
        _ensure_column(conn, "account", "next_sync_at", "TEXT")


def _ensure_column(
    conn: sqlite3.Connection,
    table: str,
    column: str,
    definition: str,
) -> None:
    """幂等地给已存在的表补列。"""

    columns = {
        row["name"] for row in conn.execute(f"PRAGMA table_info({table})")
    }
    if column not in columns:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def _migrate_legacy(conn: sqlite3.Connection) -> None:
    """把旧库（account.id / article.account_id / feed.article_id）迁到新结构。

    只做一次：检测 `article` 是否有 `account_id` 列。SQLite 不支持 DROP COLUMN
    的宽版本，重建成新表最稳；数据量很小（几百行）。
    """

    tables = {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    if "article" not in tables:
        return
    cols = {
        row["name"] for row in conn.execute("PRAGMA table_info(article)")
    }
    if "account_id" not in cols:
        return

    conn.executescript(
        """
        BEGIN;
        ALTER TABLE account RENAME TO account_legacy;
        CREATE TABLE account (
            channel       TEXT NOT NULL,
            account_key   TEXT NOT NULL,
            display_name  TEXT NOT NULL,
            active        INTEGER NOT NULL DEFAULT 1,
            created_at    TEXT NOT NULL,
            PRIMARY KEY (channel, account_key)
        );
        INSERT INTO account (channel, account_key, display_name, active, created_at)
            SELECT channel, account_key, display_name, active, created_at
            FROM account_legacy;

        ALTER TABLE article RENAME TO article_legacy;
        CREATE TABLE article (
            article_key    TEXT PRIMARY KEY,
            channel        TEXT NOT NULL,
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
            UNIQUE (channel, account_key, dedupe_key)
        );
        INSERT INTO article (
            article_key, channel, account_key, dedupe_key, url, url_status,
            title, summary, summary_status, cover_url, published_at, first_seen_at
        )
        SELECT
            ac.channel || ':' || ac.account_key || ':' || a.dedupe_key,
            ac.channel, ac.account_key, a.dedupe_key,
            a.url, a.url_status, a.title, a.summary, a.summary_status,
            a.cover_url,
            COALESCE(a.published_at, a.first_seen_at), a.first_seen_at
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
        SELECT
            f.seq,
            ac.channel || ':' || ac.account_key || ':' || a.dedupe_key,
            f.kind, f.created_at
        FROM feed_legacy f
        JOIN article_legacy a ON a.id = f.article_id
        JOIN account_legacy ac ON ac.id = a.account_id;

        -- 保留历史最高序号，即使对应的事件已被删除。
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


# ---------------------------------------------------------------------------
# 写入
# ---------------------------------------------------------------------------


def upsert_account(
    conn: sqlite3.Connection,
    channel: str,
    account_key: str,
    display_name: str,
    now: str,
) -> bool:
    """返回是否新建。名称变化只更新展示名；重新出现时恢复 active=1。"""

    inserted = conn.execute(
        "INSERT INTO account (channel, account_key, display_name, created_at) "
        "VALUES (?, ?, ?, ?) ON CONFLICT(channel, account_key) DO NOTHING",
        (channel, account_key, display_name, now),
    )
    if inserted.rowcount:
        return True

    # INSERT 已拿到写锁；更新和是否新建的判定在同一事务里。
    conn.execute(
        "UPDATE account SET display_name = ?, active = 1 "
        "WHERE channel = ? AND account_key = ? AND (display_name <> ? OR active = 0)",
        (display_name, channel, account_key, display_name),
    )
    return False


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


def set_account_meta(
    conn: sqlite3.Connection,
    channel: str,
    account_key: str,
    *,
    interval_minutes: int | None = None,
    enabled: bool | None = None,
    kind: str | None = None,
    avatar_url: str | None = None,
) -> bool:
    """更新账号的展示/调度属性（控制台用）。"""

    fields: list[str] = []
    params: list[Any] = []
    if interval_minutes is not None:
        fields.append("sync_interval_minutes = ?")
        params.append(max(60, min(int(interval_minutes), 10080)))
    if enabled is not None:
        fields.append("enabled = ?")
        params.append(1 if enabled else 0)
    if kind is not None:
        fields.append("kind = ?")
        params.append(kind)
    if avatar_url is not None:
        fields.append("avatar_url = ?")
        params.append(avatar_url)
    if not fields:
        return False
    params.extend([channel, account_key])
    cursor = conn.execute(
        f"UPDATE account SET {', '.join(fields)} "
        "WHERE channel = ? AND account_key = ?",
        params,
    )
    conn.commit()
    return cursor.rowcount > 0


def mark_synced(
    conn: sqlite3.Connection,
    channel: str,
    account_key: str,
    *,
    interval_minutes: int | None = None,
) -> None:
    """同步成功后更新 last_synced_at / next_sync_at。"""

    row = conn.execute(
        "SELECT sync_interval_minutes FROM account "
        "WHERE channel = ? AND account_key = ?",
        (channel, account_key),
    ).fetchone()
    interval = (
        interval_minutes
        if interval_minutes is not None
        else (int(row["sync_interval_minutes"]) if row else 360)
    )
    interval = max(60, min(int(interval), 10080))
    now = now_iso()
    next_at = (
        datetime.now(CHINA_TZ) + timedelta(minutes=interval)
    ).isoformat(timespec="seconds")
    conn.execute(
        "UPDATE account SET last_synced_at = ?, next_sync_at = ? "
        "WHERE channel = ? AND account_key = ?",
        (now, next_at, channel, account_key),
    )


def due_accounts(
    conn: sqlite3.Connection, now: str | None = None
) -> list[sqlite3.Row]:
    """到期的微信账号（本地判断，不发请求）。"""

    now = now or now_iso()
    return conn.execute(
        "SELECT * FROM account "
        "WHERE channel = 'wechat' AND active = 1 AND enabled = 1 "
        "AND (next_sync_at IS NULL OR next_sync_at <= ?) "
        "ORDER BY next_sync_at",
        (now,),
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
                WHERE a.channel = ac.channel
                  AND a.account_key = ac.account_key) AS articles
        FROM account ac
        {where}
        ORDER BY ac.channel, ac.display_name
        """,
        params,
    ).fetchall()


def upsert_article(
    conn: sqlite3.Connection,
    channel: str,
    account_key: str,
    dedupe_key: str,
    fields: dict[str, Any],
    now: str,
) -> tuple[str, str]:
    """插入新文章；**已存在就直接跳过，不更新**。

    按用户 2026-11-23 的决定：文章抓到就不更新（内容稳定），
    所以不存在 "updated" 事件，重复抓到的同一篇直接返回空 kind。

    Returns:
        (article_key, "new" | "")
    """

    key = article_key(channel, account_key, dedupe_key)
    published_at = fields.get("published_at") or now
    inserted = conn.execute(
        "INSERT INTO article ("
        "article_key, channel, account_key, dedupe_key, url, url_status, "
        "title, summary, summary_status, cover_url, published_at, first_seen_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(article_key) DO NOTHING",
        (
            key,
            channel,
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
    """手动补全：把缺的字段填上，**不发 feed 事件**。

    只填空，不覆盖已有值；返回是否真的写入了东西。
    """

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
    """补全失败：标记 failed，控制台可以看到"补过但没有"。"""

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


def find_account(
    conn: sqlite3.Connection,
    channel: str,
    account_key: str,
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM account WHERE channel = ? AND account_key = ?",
        (channel, account_key),
    ).fetchone()


def find_accounts_by_name(
    conn: sqlite3.Connection,
    channel: str,
    display_name: str,
) -> list[sqlite3.Row]:
    """按展示名查公众号；允许重名，路由层决定 0/1/多。"""

    return conn.execute(
        "SELECT * FROM account "
        "WHERE channel = ? AND display_name = ? COLLATE NOCASE AND active = 1",
        (channel, display_name),
    ).fetchall()


def list_accounts(conn: sqlite3.Connection, channel: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM account WHERE channel = ? ORDER BY display_name",
        (channel,),
    ).fetchall()


def deactivate_missing_accounts(
    conn: sqlite3.Connection,
    channel: str,
    active_keys: set[str],
) -> int:
    """把已经不存在的公众号标记为 inactive（历史文章保留）。"""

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


def max_feed_seq(
    conn: sqlite3.Connection,
    channel: str,
    account_key: str,
) -> int:
    """该来源当前最大的 feed 游标；没有事件时返回 0。"""

    row = conn.execute(
        "SELECT COALESCE(MAX(f.seq), 0) AS seq "
        "FROM feed f JOIN article a ON a.article_key = f.article_key "
        "WHERE a.channel = ? AND a.account_key = ?",
        (channel, account_key),
    ).fetchone()
    return int(row["seq"])


def select_feed_events(
    conn: sqlite3.Connection,
    channel: str,
    account_key: str,
    cursor: int,
    limit: int,
) -> list[sqlite3.Row]:
    """增量事件：seq > cursor，按 seq 升序。"""

    return conn.execute(
        f"""
        SELECT {FEED_COLUMNS}
        FROM feed f
        JOIN article a ON a.article_key = f.article_key
        WHERE a.channel = ? AND a.account_key = ? AND f.seq > ?
        ORDER BY f.seq ASC
        LIMIT ?
        """,
        (channel, account_key, cursor, limit),
    ).fetchall()


def select_latest_articles(
    conn: sqlite3.Connection,
    channel: str,
    account_key: str,
    limit: int,
) -> list[sqlite3.Row]:
    """每篇文章只保留最后一次事件，取最新 limit 篇，按 seq 升序返回。"""

    return conn.execute(
        f"""
        SELECT {FEED_COLUMNS}
        FROM feed f
        JOIN article a ON a.article_key = f.article_key
        JOIN (
            SELECT f2.article_key AS article_key, MAX(f2.seq) AS max_seq
            FROM feed f2
            JOIN article a2 ON a2.article_key = f2.article_key
            WHERE a2.channel = ? AND a2.account_key = ?
            GROUP BY f2.article_key
            ORDER BY max_seq DESC
            LIMIT ?
        ) newest ON newest.max_seq = f.seq
        ORDER BY f.seq ASC
        """,
        (channel, account_key, limit),
    ).fetchall()


def get_article(conn: sqlite3.Connection, key: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT a.*, ac.display_name AS account_name, "
        "COALESCE(a.published_at, a.first_seen_at) AS sort_key "
        "FROM article a JOIN account ac "
        "ON ac.channel = a.channel AND ac.account_key = a.account_key "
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
    """写一条访问日志；不记 API key、请求体、响应体。"""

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
    """封禁/续期一个 IP，返回新的 until_epoch。"""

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
