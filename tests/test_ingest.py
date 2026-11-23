"""入库模块测试：用临时 wechrss DB 验证 new/updated/无事件三种情况。"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.db import (
    apply_enrichment,
    connect,
    count_rows,
    now_iso,
)
from app.ingest import run_once

WECHRSS_SCHEMA = """
CREATE TABLE sources (
    id INTEGER PRIMARY KEY,
    book_id TEXT UNIQUE NOT NULL,
    name TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    sync_interval_minutes INTEGER NOT NULL DEFAULT 360
);

CREATE TABLE articles (
    review_id TEXT PRIMARY KEY,
    book_id TEXT NOT NULL,
    title TEXT,
    summary TEXT,
    cover_url TEXT,
    url TEXT,
    publish_at INTEGER,
    original_id TEXT,
    author TEXT,
    read_num INTEGER,
    like_num INTEGER
);
"""


def make_wechrss_db(tmp_path: Path) -> Path:
    path = tmp_path / "wechat_mp.db"
    conn = sqlite3.connect(path)
    conn.executescript(WECHRSS_SCHEMA)
    conn.execute(
        "INSERT INTO sources (id, book_id, name, enabled, sync_interval_minutes) "
        "VALUES (1, 'MP_WXS_1', '测试号', 1, 360)"
    )
    conn.execute(
        "INSERT INTO sources (id, book_id, name, enabled, sync_interval_minutes) "
        "VALUES (2, 'MP_WXS_2', '停用号', 0, 360)"
    )
    conn.execute(
        "INSERT INTO articles (review_id, book_id, title, summary, cover_url, url, "
        "publish_at, original_id, author, read_num, like_num) "
        "VALUES ('r1', 'MP_WXS_1', '标题1', '', 'http://cover/1', "
        "'https://mp.weixin.qq.com/s/a', 1700000000, '', '作者', 10, 1)"
    )
    conn.execute(
        "INSERT INTO articles (review_id, book_id, title, summary, cover_url, url, "
        "publish_at, original_id, author, read_num, like_num) "
        "VALUES ('r2', 'MP_WXS_1', '标题2', NULL, NULL, NULL, "
        "1700000100, NULL, NULL, 20, 2)"
    )
    conn.execute(
        "INSERT INTO articles (review_id, book_id, title, summary, cover_url, url, "
        "publish_at, original_id, author, read_num, like_num) "
        "VALUES ('r3', 'MP_WXS_2', '停用号文章', NULL, NULL, NULL, "
        "1700000200, NULL, NULL, 30, 3)"
    )
    conn.commit()
    conn.close()
    return path


def make_config(tmp_path: Path, wechrss_db: Path) -> SimpleNamespace:
    return SimpleNamespace(
        paths=SimpleNamespace(db_file=tmp_path / "info.db"),
        wechrss=SimpleNamespace(db=wechrss_db),
    )


def update_wechrss(db: Path, sql: str, params: tuple = ()) -> None:
    conn = sqlite3.connect(db)
    conn.execute(sql, params)
    conn.commit()
    conn.close()


def test_ingest_new_then_no_change(tmp_path: Path) -> None:
    wechrss_db = make_wechrss_db(tmp_path)
    config = make_config(tmp_path, wechrss_db)

    first = run_once(config)
    assert first.sources == 1
    assert first.articles_seen == 2
    assert first.new == 2
    assert first.updated == 0

    conn = connect(tmp_path / "info.db")
    try:
        assert count_rows(conn, "account") == 1
        assert count_rows(conn, "article") == 2
        assert count_rows(conn, "feed") == 2

        row = conn.execute(
            "SELECT url_status, published_at FROM article WHERE dedupe_key = 'r2'"
        ).fetchone()
        assert row["url_status"] == "pending"
        assert row["published_at"].startswith("2023-11-15T06:15:00")
    finally:
        conn.close()

    second = run_once(config)
    assert second.new == 0
    assert second.updated == 0

    conn = connect(tmp_path / "info.db")
    try:
        assert count_rows(conn, "feed") == 2
    finally:
        conn.close()


def test_title_change_creates_updated(tmp_path: Path) -> None:
    wechrss_db = make_wechrss_db(tmp_path)
    config = make_config(tmp_path, wechrss_db)
    run_once(config)

    update_wechrss(
        wechrss_db,
        "UPDATE articles SET title = '标题1改' WHERE review_id = 'r1'",
    )

    stats = run_once(config)
    assert stats.updated == 1
    assert stats.new == 0

    conn = connect(tmp_path / "info.db")
    try:
        assert count_rows(conn, "feed") == 3
        row = conn.execute(
            "SELECT kind FROM feed ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        assert row["kind"] == "updated"
    finally:
        conn.close()


def test_read_count_change_does_not_create_event(tmp_path: Path) -> None:
    wechrss_db = make_wechrss_db(tmp_path)
    config = make_config(tmp_path, wechrss_db)
    run_once(config)

    update_wechrss(
        wechrss_db,
        "UPDATE articles SET read_num = 999 WHERE review_id = 'r1'",
    )

    stats = run_once(config)
    assert stats.updated == 0

    conn = connect(tmp_path / "info.db")
    try:
        assert count_rows(conn, "feed") == 2
        row = conn.execute(
            "SELECT read_num FROM article WHERE dedupe_key = 'r1'"
        ).fetchone()
        assert row["read_num"] == 999
    finally:
        conn.close()


def test_url_backfill_creates_updated(tmp_path: Path) -> None:
    wechrss_db = make_wechrss_db(tmp_path)
    config = make_config(tmp_path, wechrss_db)
    run_once(config)

    update_wechrss(
        wechrss_db,
        "UPDATE articles SET url = 'https://mp.weixin.qq.com/s/b' "
        "WHERE review_id = 'r2'",
    )

    stats = run_once(config)
    assert stats.updated == 1

    conn = connect(tmp_path / "info.db")
    try:
        assert count_rows(conn, "feed") == 3
        row = conn.execute(
            "SELECT url, url_status FROM article WHERE dedupe_key = 'r2'"
        ).fetchone()
        assert row["url"] == "https://mp.weixin.qq.com/s/b"
        assert row["url_status"] == "ready"
    finally:
        conn.close()


def test_ingest_does_not_wipe_enriched_fields(tmp_path: Path) -> None:
    """wechrss 的空 summary/url 不能覆盖我们补好的值。"""

    wechrss_db = make_wechrss_db(tmp_path)
    config = make_config(tmp_path, wechrss_db)
    run_once(config)

    conn = connect(tmp_path / "info.db")
    try:
        row = conn.execute(
            "SELECT * FROM article WHERE dedupe_key = 'r2'"
        ).fetchone()
        apply_enrichment(
            conn,
            row,
            summary="人工补的摘要",
            url="https://mp.weixin.qq.com/s/enriched",
            cover_url=None,
            published_at=None,
            status="ready",
            now=now_iso(),
        )
        conn.commit()
    finally:
        conn.close()

    # 第二次入库：wechrss 里 summary/url 仍然是空
    stats = run_once(config)
    assert stats.updated == 0

    conn = connect(tmp_path / "info.db")
    try:
        row = conn.execute(
            "SELECT summary, url, url_status FROM article WHERE dedupe_key = 'r2'"
        ).fetchone()
        assert row["summary"] == "人工补的摘要"
        assert row["url"] == "https://mp.weixin.qq.com/s/enriched"
        assert row["url_status"] == "ready"
    finally:
        conn.close()


def test_disabled_source_is_skipped(tmp_path: Path) -> None:
    wechrss_db = make_wechrss_db(tmp_path)
    config = make_config(tmp_path, wechrss_db)

    run_once(config)

    conn = connect(tmp_path / "info.db")
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM account WHERE account_key = 'MP_WXS_2'"
        ).fetchone()
        assert row["n"] == 0
    finally:
        conn.close()


def test_deleted_source_deactivates_account_and_readd_reactivates(
    tmp_path: Path,
) -> None:
    wechrss_db = make_wechrss_db(tmp_path)
    config = make_config(tmp_path, wechrss_db)
    run_once(config)

    conn = connect(tmp_path / "info.db")
    try:
        row = conn.execute(
            "SELECT active FROM account WHERE account_key = 'MP_WXS_1'"
        ).fetchone()
        assert row["active"] == 1
    finally:
        conn.close()

    # 禁用（不是删除）仍然算存在，不应该失活
    update_wechrss(
        wechrss_db, "UPDATE sources SET enabled = 0 WHERE book_id = 'MP_WXS_1'"
    )
    run_once(config)

    conn = connect(tmp_path / "info.db")
    try:
        row = conn.execute(
            "SELECT active FROM account WHERE account_key = 'MP_WXS_1'"
        ).fetchone()
        assert row["active"] == 1
    finally:
        conn.close()

    # 模拟浏览器端删除公众号
    update_wechrss(wechrss_db, "DELETE FROM sources WHERE book_id = 'MP_WXS_1'")
    run_once(config)

    conn = connect(tmp_path / "info.db")
    try:
        row = conn.execute(
            "SELECT active FROM account WHERE account_key = 'MP_WXS_1'"
        ).fetchone()
        assert row["active"] == 0
        # 历史文章不被删除
        assert count_rows(conn, "article") == 2
    finally:
        conn.close()

    # 重新添加同一个 book_id：ingest 应把 active 改回 1
    update_wechrss(
        wechrss_db,
        "INSERT INTO sources (id, book_id, name, enabled, sync_interval_minutes) "
        "VALUES (10, 'MP_WXS_1', '测试号', 1, 360)",
    )
    run_once(config)

    conn = connect(tmp_path / "info.db")
    try:
        row = conn.execute(
            "SELECT active FROM account WHERE account_key = 'MP_WXS_1'"
        ).fetchone()
        assert row["active"] == 1
    finally:
        conn.close()
