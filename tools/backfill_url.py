"""给库里缺链接的文章补 url。

做法：用微信读书 `/review/single?reviewId=<dedupe_key>` 拿回 mpInfo.doc_url，
写成带 __biz 的长链。走项目自己的 2 秒限速器，遇风控/登录失效立即停。

用法：
    python tools/backfill_url.py           # 真写
    python tools/backfill_url.py --dry     # 只看能补到几条
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import load_config  # noqa: E402
from app.db import apply_enrichment, connect, now_iso  # noqa: E402
from app.sync import _make_client  # noqa: E402
from app.wechat.auth import CredentialStore, WeReadAuthClient  # noqa: E402
from app.wechat.client import is_synthesized_article_url  # noqa: E402
from app.wechat.errors import AuthExpiredError, RiskControlError  # noqa: E402


def refresh_once(config, store: CredentialStore) -> None:
    """登录失效时续期一次（和 `app.sync` 的行为一致）。

    2026-11-29 实测：账号 token 过期后第一条请求就 401，脚本直接退出，
    补全白跑；而同步路径是会自动续期一次的，这里补齐。
    """

    record = store.get_record()
    refreshed = WeReadAuthClient(timeout=config.wechrss.timeout_seconds).refresh(record)
    store.save_record(refreshed)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry", action="store_true", help="只探测，不写库")
    parser.add_argument("--limit", type=int, default=None, help="只处理前 N 条")
    args = parser.parse_args()

    config = load_config()
    db_file = config.paths.db_file

    conn = connect(db_file)
    try:
        rows = conn.execute(
            """
            SELECT a.article_key, a.dedupe_key, a.title, a.published_at,
                   ac.display_name
            FROM article a JOIN account ac ON ac.account_key = a.account_key
            WHERE (a.url IS NULL OR TRIM(a.url) = '') AND ac.channel = 'wechat'
            ORDER BY a.published_at DESC
            """
        ).fetchall()
    finally:
        conn.close()

    if args.limit:
        rows = rows[: args.limit]

    print(f"待补 {len(rows)} 条{'（dry-run）' if args.dry else ''}\n")

    store = CredentialStore(config.wechrss.credentials)
    client = _make_client(config, store)

    ok = skipped = failed = 0
    for index, row in enumerate(rows, start=1):
        title = (row["title"] or "")[:26]
        try:
            url = client.resolve_article_url(row["dedupe_key"]).strip()
        except AuthExpiredError:
            # token 过期：续期一次、换新 client 再试同一条
            print(f"{index:>2}. 登录失效，续期一次…")
            try:
                refresh_once(config, store)
                client = _make_client(config, store)
                url = client.resolve_article_url(row["dedupe_key"]).strip()
            except RiskControlError as exc:
                print(f"\n!! 续期后仍触发风控，停止：{exc}")
                break
            except Exception as exc:  # noqa: BLE001
                print(f"\n!! 续期失败，停止：{exc}")
                break
        except RiskControlError as exc:
            print(f"\n!! 触发风控，停止：{exc}")
            break
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"{index:>2}. 失败 {row['display_name']} | {title} | {exc}")
            continue

        if not url:
            skipped += 1
            print(f"{index:>2}. 无链接 {row['display_name']} | {title}")
            continue

        if is_synthesized_article_url(url, row["dedupe_key"].split("_")[-1]):
            skipped += 1
            print(f"{index:>2}. 只有短链，跳过 {row['display_name']} | {title} | {url}")
            continue

        ok += 1
        print(f"{index:>2}. OK {row['display_name']} | {title}")
        print(f"    {url}")

        if args.dry:
            continue

        conn = connect(db_file)
        try:
            apply_enrichment(
                conn, row["article_key"], summary=None, url=url,
                cover_url=None, now=now_iso(),
            )
            conn.commit()
        finally:
            conn.close()

    print(f"\n补到 {ok} 条，跳过 {skipped} 条，失败 {failed} 条")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
