"""一次性修复：从旧库回填原始 URL，并给长链补上微信要求的 `chksm`。

背景：早期 `normalize_wechat_url` 删掉了 `chksm`，导致文章链接打开是
“参数错误/验证页”。现在 URL 只去 fragment；缺 `chksm` 的长链补 `chksm=0`
（实测值不校验）。旧库有原始 URL 的优先回填。

依赖 `external/wechrss/data/wechat_mp.db`（旧库），只用一次；以后可删。
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import connect, now_iso
from app.wechat.client import normalize_wechat_url


def main() -> None:
    old_path = Path("external/wechrss/data/wechat_mp.db")
    original_urls: dict[str, str] = {}
    if old_path.is_file():
        old = sqlite3.connect(old_path)
        old.row_factory = sqlite3.Row
        original_urls = {
            row["review_id"]: row["url"]
            for row in old.execute(
                "SELECT review_id, url FROM articles "
                "WHERE url IS NOT NULL AND url != ''"
            )
        }
        old.close()

    conn = connect(Path("data/info.db"))
    rows = conn.execute(
        "SELECT a.article_key, a.dedupe_key, a.url FROM article a "
        "JOIN account ac ON ac.account_key = a.account_key "
        "WHERE ac.channel = 'wechat'"
    ).fetchall()

    updated = skipped = 0
    for row in rows:
        current = row["url"] or ""
        original = original_urls.get(row["dedupe_key"], "")
        target = normalize_wechat_url(original or current)
        if target and target != current:
            conn.execute(
                "UPDATE article SET url = ?, url_status = 'ready' "
                "WHERE article_key = ?",
                (target, row["article_key"]),
            )
            updated += 1
        else:
            skipped += 1
    conn.commit()
    conn.close()
    print(
        f"wechat={len(rows)} updated={updated} skipped={skipped} "
        f"old_library_urls={len(original_urls)} at={now_iso()}"
    )


if __name__ == "__main__":
    main()

