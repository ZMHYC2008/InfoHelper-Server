"""SQLite 旧库迁移 / 调度字段回归测试。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest

from app import db


def _v1_schema(conn) -> None:
    """v1：account.id / article.account_id / feed.article_id。"""

    conn.executescript(
        """
        CREATE TABLE account (
            id INTEGER PRIMARY KEY, channel TEXT, account_key TEXT,
            display_name TEXT, active INTEGER, created_at TEXT
        );
        CREATE TABLE article (
            id INTEGER PRIMARY KEY, account_id INTEGER REFERENCES account(id),
            dedupe_key TEXT, url TEXT, url_status TEXT, title TEXT, summary TEXT,
            summary_status TEXT, cover_url TEXT, published_at TEXT, first_seen_at TEXT
        );
        CREATE TABLE feed (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            article_id INTEGER REFERENCES article(id), kind TEXT, created_at TEXT
        );
        """
    )


def _v2_schema(conn, *, extended: bool) -> None:
    """v2：account 主键 (channel, account_key)，article 带冗余 channel。

    `extended=True` 表示带后来加的展示/调度列（kind / avatar_url /
    sync_interval_minutes / next_sync_at / last_synced_at / last_status）；
    `extended=False` 是 11-23 v2 契约的原始 5 列版本，线上老库就长这样。
    """

    extra = (
        """
            kind                  TEXT NOT NULL DEFAULT '',
            avatar_url            TEXT,
            sync_interval_minutes INTEGER NOT NULL DEFAULT 360,
            next_sync_at          TEXT,
            last_synced_at        TEXT,
            last_status           TEXT,
        """
        if extended
        else ""
    )
    conn.executescript(
        f"""
        CREATE TABLE account (
            channel       TEXT NOT NULL,
            account_key   TEXT NOT NULL,
            display_name  TEXT NOT NULL,
            active        INTEGER NOT NULL DEFAULT 1,
            created_at    TEXT NOT NULL,
            {extra}
            PRIMARY KEY (channel, account_key)
        );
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
        CREATE TABLE feed (
            seq          INTEGER PRIMARY KEY AUTOINCREMENT,
            article_key  TEXT NOT NULL,
            kind         TEXT NOT NULL,
            created_at   TEXT NOT NULL
        );
        """
    )


def _columns(conn, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}


@pytest.mark.parametrize("keep_event", [True, False])
def test_legacy_migration_preserves_feed_high_water_mark(tmp_path, keep_event):
    path = tmp_path / "info.db"
    now = "2026-11-20T00:00:00+08:00"
    with closing(db.connect(path)) as conn:
        _v1_schema(conn)
        with conn:
            conn.execute(
                "INSERT INTO account VALUES (1, 'site', 'jwc', 'JWC', 1, ?)",
                (now,),
            )
            conn.execute(
                "INSERT INTO article VALUES (1, 1, 'a1', NULL, 'pending', NULL, "
                "NULL, 'pending', NULL, NULL, ?)",
                (now,),
            )
            conn.execute("INSERT INTO feed VALUES (2, 1, 'new', ?)", (now,))
            conn.execute("INSERT INTO feed VALUES (100, 1, 'updated', ?)", (now,))
            conn.execute("DELETE FROM feed WHERE seq >= ?", (100 if keep_event else 2,))

    db.init_db(path)
    db.init_db(path)
    with closing(db.connect(path)) as conn, conn:
        # v3 的 article_key 不再含 channel
        assert [tuple(row) for row in conn.execute("SELECT seq, article_key FROM feed")] == (
            [(2, "jwc:a1")] if keep_event else []
        )
        assert db.get_article(conn, "jwc:a1")["published_at"] == now
        db.upsert_article(conn, "jwc", "a2", {}, now)
        assert db.max_feed_seq(conn, "jwc") == 101


@pytest.mark.parametrize("extended", [False, True])
def test_v2_migration_drops_channel_from_article_key(tmp_path, extended):
    """v2→v3：account 主键变单键、article_key 去 channel、feed 跟着改写。

    两种 v2 库都要能迁：原始 5 列版本和后来加了展示/调度列的版本。
    """

    path = tmp_path / "info.db"
    now = "2026-11-20T00:00:00+08:00"
    later = "2026-11-21T00:00:00+08:00"
    with closing(db.connect(path)) as conn:
        _v2_schema(conn, extended=extended)
        with conn:
            if extended:
                conn.execute(
                    "INSERT INTO account ("
                    "channel, account_key, display_name, active, created_at, "
                    "kind, avatar_url, sync_interval_minutes, next_sync_at"
                    ") VALUES ('wechat', 'MP_WXS_1', '公众号', 1, ?, "
                    "'公众号', 'https://avatar/1.png', 360, ?)",
                    (now, later),
                )
            else:
                conn.execute(
                    "INSERT INTO account "
                    "(channel, account_key, display_name, active, created_at) "
                    "VALUES ('wechat', 'MP_WXS_1', '公众号', 1, ?)",
                    (now,),
                )
            conn.execute(
                "INSERT INTO account "
                "(channel, account_key, display_name, active, created_at) "
                "VALUES ('site', 'jwc', '教务处', 1, ?)",
                (now,),
            )
            # v2 里 active=0 = 已删除；迁移后应是暂停（next_sync_at 为空）
            conn.execute(
                "INSERT INTO account "
                "(channel, account_key, display_name, active, created_at) "
                "VALUES ('site', 'hq', '后勤', 0, ?)",
                (now,),
            )
            conn.execute(
                "INSERT INTO article VALUES "
                "('wechat:MP_WXS_1:r1', 'wechat', 'MP_WXS_1', 'r1', "
                "'https://mp/1', 'ready', '标题1', '摘要1', 'ready', NULL, ?, ?)",
                (now, now),
            )
            conn.execute(
                "INSERT INTO article VALUES "
                "('site:jwc:a1', 'site', 'jwc', 'a1', "
                "'https://jwc/1', 'ready', '标题2', NULL, 'pending', NULL, ?, ?)",
                (now, now),
            )
            conn.execute(
                "INSERT INTO feed VALUES (2, 'wechat:MP_WXS_1:r1', 'new', ?)",
                (now,),
            )
            conn.execute(
                "INSERT INTO feed VALUES (7, 'site:jwc:a1', 'new', ?)", (now,)
            )

    db.init_db(path)

    with closing(db.connect(path)) as conn:
        # account：单主键，channel 保留，active 列去掉，调度列都在
        assert _columns(conn, "account") >= {
            "account_key",
            "channel",
            "display_name",
            "kind",
            "avatar_url",
            "sync_interval_minutes",
            "next_sync_at",
            "last_synced_at",
            "last_status",
            "created_at",
        }
        assert "active" not in _columns(conn, "account")
        accounts = {
            tuple(row) for row in conn.execute(
                "SELECT account_key, channel FROM account ORDER BY account_key"
            )
        }
        assert accounts == {
            ("MP_WXS_1", "wechat"),
            ("jwc", "site"),
            ("hq", "site"),
        }

        # 排期：active=1 → 立即到期（已有 next_sync_at 的保留原值）；
        #       active=0 → 暂停（NULL）
        mp = db.find_account(conn, "MP_WXS_1")
        jwc = db.find_account(conn, "jwc")
        hq = db.find_account(conn, "hq")
        assert mp["next_sync_at"] == (later if extended else now)
        assert jwc["next_sync_at"] == now  # COALESCE(next_sync_at, created_at)
        assert hq["next_sync_at"] is None
        due = {row["account_key"] for row in db.due_accounts(conn, now)}
        expected_due = {"jwc"} if extended else {"MP_WXS_1", "jwc"}
        assert due == expected_due
        assert "hq" not in due

        if extended:
            # 展示/调度列原值保留
            assert mp["kind"] == "公众号"
            assert mp["avatar_url"] == "https://avatar/1.png"
            assert mp["sync_interval_minutes"] == 360

        # article：不再有 channel 列，key 变成 "<account_key>:<dedupe_key>"
        assert "channel" not in _columns(conn, "article")
        assert [
            tuple(row) for row in conn.execute(
                "SELECT article_key, account_key FROM article ORDER BY article_key"
            )
        ] == [("MP_WXS_1:r1", "MP_WXS_1"), ("jwc:a1", "jwc")]

        # feed：跟着改写，自增水位保留
        assert [
            tuple(row) for row in conn.execute(
                "SELECT seq, article_key FROM feed ORDER BY seq"
            )
        ] == [(2, "MP_WXS_1:r1"), (7, "jwc:a1")]

    # 迁移后继续写入：key 用新格式，seq 从旧水位往后走
    with closing(db.connect(path)) as conn, conn:
        key, kind = db.upsert_article(conn, "jwc", "a2", {}, now)
        assert (key, kind) == ("jwc:a2", "new")
        assert db.max_feed_seq(conn, "jwc") == 8


@pytest.mark.parametrize("entity", ["account", "article"])
def test_concurrent_duplicate_writers_create_only_once(tmp_path, entity):
    path = tmp_path / "info.db"
    db.init_db(path)
    now = "2026-11-20T00:00:00+08:00"
    if entity == "article":
        with closing(db.connect(path)) as conn, conn:
            db.upsert_account(conn, "site", "jwc", "JWC", now)
    ready = Barrier(2, timeout=5)

    def write_once():
        with closing(db.connect(path)) as conn, conn:
            ready.wait()
            if entity == "account":
                return db.upsert_account(conn, "site", "jwc", "JWC", now)
            _, kind = db.upsert_article(conn, "jwc", "a1", {}, now)
            return kind == "new"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(write_once) for _ in range(2)]
        assert sorted(result.result() for result in results) == [False, True]
    with closing(db.connect(path)) as conn:
        assert db.count_rows(conn, "account") == 1
        assert db.count_rows(conn, "feed") == (1 if entity == "article" else 0)


# ---------------------------------------------------------------------------
# 调度字段（v3 新增）
# ---------------------------------------------------------------------------


def test_scheduling_fields_roundtrip(tmp_path):
    path = tmp_path / "info.db"
    db.init_db(path)
    now = "2026-11-20T00:00:00+08:00"
    later = "2026-11-20T00:30:00+08:00"

    with closing(db.connect(path)) as conn, conn:
        db.upsert_account(conn, "wechat", "MP_WXS_1", "公众号", now)
        # 新账号默认不自动排期（next_sync_at 为空）
        assert db.due_accounts(conn, now) == []

        assert db.set_account_meta(
            conn, "MP_WXS_1", interval_minutes=30, next_sync_at=now
        )
        assert [row["account_key"] for row in db.due_accounts(conn, now)] == [
            "MP_WXS_1"
        ]
        # 还没到点的不抓
        assert db.due_accounts(conn, "2026-11-19T00:00:00+08:00") == []

        row = db.find_account(conn, "MP_WXS_1")
        assert row["sync_interval_minutes"] == 30
        assert row["next_sync_at"] == now

        db.mark_synced(conn, "MP_WXS_1", status="ok", next_sync_at=later)
        conn.commit()

        row = db.find_account(conn, "MP_WXS_1")
        assert row["last_status"] == "ok"
        assert row["last_synced_at"] is not None
        assert row["next_sync_at"] == later

        # clear_next = 暂停抓取
        assert db.set_account_meta(conn, "MP_WXS_1", clear_next=True)
        assert db.find_account(conn, "MP_WXS_1")["next_sync_at"] is None
        assert db.due_accounts(conn, later) == []


def test_mark_synced_can_pause_with_none(tmp_path):
    path = tmp_path / "info.db"
    db.init_db(path)
    now = "2026-11-20T00:00:00+08:00"

    with closing(db.connect(path)) as conn, conn:
        db.upsert_account(conn, "wechat", "MP_WXS_1", "公众号", now)
        db.set_account_meta(conn, "MP_WXS_1", next_sync_at=now)
        assert db.due_accounts(conn, now)

        db.mark_synced(conn, "MP_WXS_1", status="risk_control", next_sync_at=None)
        conn.commit()

        row = db.find_account(conn, "MP_WXS_1")
        assert row["last_status"] == "risk_control"
        assert row["next_sync_at"] is None
        assert db.due_accounts(conn, now) == []


def test_set_account_meta_returns_false_without_changes(tmp_path):
    path = tmp_path / "info.db"
    db.init_db(path)
    now = "2026-11-20T00:00:00+08:00"

    with closing(db.connect(path)) as conn, conn:
        db.upsert_account(conn, "wechat", "MP_WXS_1", "公众号", now)
        assert db.set_account_meta(conn, "MP_WXS_1") is False
        assert db.set_account_meta(conn, "不存在的号", kind="公众号") is False
