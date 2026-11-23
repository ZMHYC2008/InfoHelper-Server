"""一次性修复：从 wechrss 旧库按 review_id 回填被归一化破坏的微信 URL。

背景：早期 `normalize_wechat_url` 删掉了 `chksm` 等参数，导致文章链接打开是
“参数错误/环境异常”。现在 URL 只去 fragment；已入库的旧 URL 用旧库原始值回填。

依赖 `external/wechrss/data/wechat_mp.db`（旧库），只用一次；以后可删。
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import connect, now_iso


def main() -> None:
    old_path = Path("external/wechrss/data/wechat_mp.db")
    if not old_path.is_file():
        raise SystemExit(f"旧库不存在：{old_path}")

    old = sqlite3.connect(old_path)
    old.row_factory = sqlite3.Row
    original_urls = {
        row["review_id"]: row["url"]
        for row in old.execute(
            "SELECT review_id, url FROM articles WHERE url IS NOT NULL AND url != ''"
        )
    }
    old.close()

    conn = connect(Path("data/info.db"))
    rows = conn.execute(
        "SELECT a.article_key, a.dedupe_key, a.url FROM article a "
        "JOIN account ac ON ac.account_key = a.account_key "
        "WHERE ac.channel = 'wechat'"
    ).fetchall()

    updated = skipped = missing = 0
    for row in rows:
        review_id = row["dedupe_key"]
        original = original_urls.get(review_id)
        if not original:
            missing += 1
            continue
        if original == row["url"]:
            skipped += 1
            continue
        conn.execute(
            "UPDATE article SET url = ?, url_status = 'ready' WHERE article_key = ?",
            (original, row["article_key"]),
        )
        updated += 1
    conn.commit()
    conn.close()
    print(
        f"wechat={len(rows)} updated={updated} skipped={skipped} "
        f"missing={missing} at={now_iso()}"
    )


if __name__ == "__main__":
    main()
