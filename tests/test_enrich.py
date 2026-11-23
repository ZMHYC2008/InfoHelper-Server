"""补全逻辑测试：不调用 wechrss，只验证候选选择与入库/事件。"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import enrich
from app.db import connect, count_rows, init_db, now_iso, upsert_account, upsert_article
from app.enrich import apply_items, select_candidates
from app.wechrss_client import WechrssIntegrationError


def make_article(
    conn: sqlite3.Connection,
    account_id: int,
    review_id: str,
    *,
    url: str | None,
    summary: str | None,
) -> int:
    article_id, _ = upsert_article(
        conn,
        account_id,
        review_id,
        {
            "url": url,
            "url_status": "ready" if url else "pending",
            "title": f"标题-{review_id}",
            "summary": summary,
            "cover_url": None,
            "author": None,
            "published_at": "2026-11-06T12:00:00+08:00",
            "read_num": 0,
            "like_num": 0,
        },
        now_iso(),
    )
    return article_id


def setup_db(tmp_path: Path) -> tuple[Path, int]:
    db_path = tmp_path / "info.db"
    init_db(db_path)
    conn = connect(db_path)
    account_id, _ = upsert_account(
        conn, "wechat", "MP_WXS_1", "测试号", now_iso()
    )
    conn.commit()
    conn.close()
    return db_path, account_id


def test_select_candidates_and_apply_summary(tmp_path: Path) -> None:
    db_path, account_id = setup_db(tmp_path)
    conn = connect(db_path)
    make_article(conn, account_id, "r1", url="http://a", summary=None)
    conn.commit()

    rows = select_candidates(conn, 10)
    assert len(rows) == 1

    updated, failed = apply_items(
        conn,
        [
            {
                "ok": True,
                "review_id": "r1",
                "summary": "这是摘要",
                "url": "",
                "cover_url": "",
                "publish_at": None,
            }
        ],
        now_iso(),
    )
    conn.commit()

    assert (updated, failed) == (1, 0)
    assert count_rows(conn, "feed") == 2  # new + updated
    row = conn.execute("SELECT summary FROM article WHERE dedupe_key = 'r1'").fetchone()
    assert row["summary"] == "这是摘要"

    # 同样的摘要不应再产生事件
    updated, failed = apply_items(
        conn,
        [
            {
                "ok": True,
                "review_id": "r1",
                "summary": "这是摘要",
                "url": "",
                "cover_url": "",
                "publish_at": None,
            }
        ],
        now_iso(),
    )
    conn.commit()
    assert updated == 0
    assert count_rows(conn, "feed") == 2

    # 补全后不再有候选
    assert select_candidates(conn, 10) == []
    conn.close()


def test_apply_url_fills_pending_article(tmp_path: Path) -> None:
    db_path, account_id = setup_db(tmp_path)
    conn = connect(db_path)
    make_article(conn, account_id, "r2", url=None, summary=None)
    conn.commit()

    updated, failed = apply_items(
        conn,
        [
            {
                "ok": True,
                "review_id": "r2",
                "summary": "摘要",
                "url": "https://mp.weixin.qq.com/s/x",
                "cover_url": "http://cover/x",
                "publish_at": 1700000000,
            }
        ],
        now_iso(),
    )
    conn.commit()

    assert (updated, failed) == (1, 0)
    row = conn.execute(
        "SELECT url, url_status, summary, cover_url, published_at "
        "FROM article WHERE dedupe_key = 'r2'"
    ).fetchone()
    assert row["url"] == "https://mp.weixin.qq.com/s/x"
    assert row["url_status"] == "ready"
    assert row["summary"] == "摘要"
    assert row["cover_url"] == "http://cover/x"
    assert row["published_at"] == "2026-11-06T12:00:00+08:00"  # 已有值不被覆盖
    assert count_rows(conn, "feed") == 2
    conn.close()


def test_apply_ignores_failed_items(tmp_path: Path) -> None:
    db_path, account_id = setup_db(tmp_path)
    conn = connect(db_path)
    make_article(conn, account_id, "r3", url="http://a", summary=None)
    conn.commit()

    updated, failed = apply_items(
        conn,
        [{"ok": False, "review_id": "r3", "error": "risk_control"}],
        now_iso(),
    )
    conn.commit()

    assert (updated, failed) == (0, 1)
    assert count_rows(conn, "feed") == 1  # 只有 new
    conn.close()


def make_enrich_config(db_path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        paths=SimpleNamespace(db_file=db_path),
        wechrss=SimpleNamespace(),
    )


def test_run_once_uses_meta_api(tmp_path: Path, monkeypatch) -> None:
    db_path, account_id = setup_db(tmp_path)
    conn = connect(db_path)
    make_article(conn, account_id, "r4", url="http://a", summary=None)
    conn.commit()
    conn.close()

    calls: list[str] = []

    def fake_meta(config, review_ids):
        calls.append("meta")
        return (
            [
                {
                    "ok": True,
                    "review_id": "r4",
                    "summary": "HTTP 摘要",
                    "url": "",
                    "cover_url": "",
                    "publish_at": None,
                }
            ],
            0,
            "",
        )

    monkeypatch.setattr(enrich, "run_meta_api", fake_meta)

    stats = enrich.run_once(make_enrich_config(db_path), batch_size=1)

    assert calls == ["meta"]
    assert stats["transport"] == "meta-api"
    assert stats["updated"] == 1

    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT summary FROM article WHERE dedupe_key = 'r4'"
        ).fetchone()
        assert row["summary"] == "HTTP 摘要"
    finally:
        conn.close()


def test_run_once_falls_back_to_bridge_on_404(tmp_path: Path, monkeypatch) -> None:
    db_path, account_id = setup_db(tmp_path)
    conn = connect(db_path)
    make_article(conn, account_id, "r5", url="http://a", summary=None)
    conn.commit()
    conn.close()

    monkeypatch.setattr(
        enrich, "run_meta_api", lambda config, ids: ([], 404, "not found")
    )
    monkeypatch.setattr(
        enrich,
        "run_bridge",
        lambda config, ids: (
            [
                {
                    "ok": True,
                    "review_id": "r5",
                    "summary": "bridge 摘要",
                    "url": "",
                    "cover_url": "",
                    "publish_at": None,
                }
            ],
            0,
            "",
        ),
    )

    stats = enrich.run_once(make_enrich_config(db_path), batch_size=1)

    assert stats["transport"] == "bridge"
    assert stats["updated"] == 1


@pytest.mark.parametrize(
    "status,code,expected_exit",
    [
        (409, "account_issue", 2),
        (401, "unauthorized", 2),
        (503, "wechrss_unavailable", 4),
        (502, "network_error", 4),
        (400, "bad_request", 3),
        (404, "not_found", 404),
    ],
)
def test_run_meta_api_maps_errors(
    status: int, code: str, expected_exit: int, monkeypatch
) -> None:
    def fail(self, review_ids):
        raise WechrssIntegrationError(status, code, "boom")

    monkeypatch.setattr(enrich.WechrssIntegration, "fetch_meta", fail)

    items, exit_code, message = enrich.run_meta_api(
        make_enrich_config(Path("unused")), ["r1"]
    )

    assert items == []
    assert exit_code == expected_exit
    assert code in message
