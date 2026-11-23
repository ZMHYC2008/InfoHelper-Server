"""把 wechrss 的文章元数据镜像到我们自己的库。

只做三件事：
1. 读 wechrss 的 `sources` / `articles`（只读）；
2. 按 `review_id` 对比我们的 `article` 表；
3. 新增写 `feed(kind='new')`，有意义的元数据变化写 `feed(kind='updated')`。

不做正文抓取、不算正文 hash——正文由终端自己处理。
URL 补全由单独的 worker 负责，这里只负责把当前看到的 URL 入库。
"""

from __future__ import annotations

import argparse
import logging
import sqlite3
import time
from dataclasses import dataclass

from app.config import AppConfig, load_config
from app.db import (
    connect,
    deactivate_missing_accounts,
    init_db,
    now_iso,
    to_iso,
    upsert_account,
    upsert_article,
)
from app.wechrss_reader import WechrssError, WechrssReader

logger = logging.getLogger("infohelper.ingest")


@dataclass
class IngestStats:
    sources: int = 0
    articles_seen: int = 0
    new: int = 0
    updated: int = 0

    def summary(self) -> str:
        return (
            f"sources={self.sources} seen={self.articles_seen} "
            f"new={self.new} updated={self.updated}"
        )


def clean_text(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value or None


def run_once(config: AppConfig, reader: WechrssReader | None = None) -> IngestStats:
    reader = reader or WechrssReader(config.wechrss.db)
    reader.check_schema()

    init_db(config.paths.db_file)
    stats = IngestStats()
    now = now_iso()

    conn = connect(config.paths.db_file)
    try:
        sources = reader.list_sources()
        # 被禁用的号仍然算“存在”，不要误标记为删除
        active_keys = {source.book_id for source in sources}

        for source in sources:
            if not source.enabled:
                continue

            stats.sources += 1
            display_name = clean_text(source.name) or source.book_id
            account_id, _ = upsert_account(
                conn, "wechat", source.book_id, display_name, now
            )

            for article in reader.iter_articles(source.book_id):
                stats.articles_seen += 1
                url = clean_text(article.url)
                fields = {
                    "url": url,
                    "url_status": "ready" if url else "pending",
                    "title": clean_text(article.title),
                    "summary": clean_text(article.summary),
                    "cover_url": clean_text(article.cover_url),
                    "author": clean_text(article.author),
                    "published_at": to_iso(article.publish_at),
                    "read_num": article.read_num,
                    "like_num": article.like_num,
                }
                _, kind = upsert_article(
                    conn, account_id, article.review_id, fields, now
                )
                if kind == "new":
                    stats.new += 1
                elif kind == "updated":
                    stats.updated += 1

        # 浏览器端删除了公众号：本地标记失活，但保留历史文章
        deactivated = deactivate_missing_accounts(conn, "wechat", active_keys)
        if deactivated:
            logger.info("本地账号失活：%d 个（wechrss 里已不存在）", deactivated)

        conn.commit()
    finally:
        conn.close()

    return stats


def run_forever(config: AppConfig) -> None:
    interval = config.wechrss.ingest_interval_seconds
    backoff = 1

    while True:
        try:
            stats = run_once(config)
            logger.info("入库完成：%s", stats.summary())
            backoff = 1
            time.sleep(interval)
        except (WechrssError, sqlite3.Error, OSError) as exc:
            logger.error("入库失败：%s；%d 秒后重试", exc, backoff)
            time.sleep(backoff)
            backoff = min(backoff * 2, 300)


def main() -> None:
    parser = argparse.ArgumentParser(description="把 wechrss 元数据入库")
    parser.add_argument("--config", default=None, help="配置文件路径")
    parser.add_argument("--once", action="store_true", help="只跑一轮")
    parser.add_argument("--loop", action="store_true", help="持续轮询")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    config = load_config(args.config)

    if args.loop and not args.once:
        run_forever(config)
        return

    stats = run_once(config)
    print(stats.summary())


if __name__ == "__main__":
    main()
