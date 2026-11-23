"""SQLite 旧库迁移回归测试。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest

from app import db


@pytest.mark.parametrize("keep_event", [True, False])
def test_legacy_migration_preserves_feed_high_water_mark(tmp_path, keep_event):
    path = tmp_path / "info.db"
    now = "2026-11-20T00:00:00+08:00"
    with closing(db.connect(path)) as conn:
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
        with conn:
            conn.execute("INSERT INTO account VALUES (1, 'site', 'jwc', 'JWC', 1, ?)", (now,))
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
        assert [tuple(row) for row in conn.execute("SELECT seq, article_key FROM feed")] == (
            [(2, "site:jwc:a1")] if keep_event else []
        )
        assert db.get_article(conn, "site:jwc:a1")["published_at"] == now
        db.upsert_article(conn, "site", "jwc", "a2", {}, now)
        assert db.max_feed_seq(conn, "site", "jwc") == 101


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
            _, kind = db.upsert_article(conn, "site", "jwc", "a1", {}, now)
            return kind == "new"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(write_once) for _ in range(2)]
        assert sorted(result.result() for result in results) == [False, True]
    with closing(db.connect(path)) as conn:
        assert db.count_rows(conn, "account") == 1
        assert db.count_rows(conn, "feed") == (1 if entity == "article" else 0)
