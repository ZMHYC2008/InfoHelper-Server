"""用 wechrss 的 `/review/single` 补摘要/URL，写我们自己的库。

- 只补我们库里 `summary` 或 `url` 为空的文章；
- 调用 `app/wechrss_bridge.py`（用 wechrss 的 venv）；
- 只写 `summary`、`url`、`cover_url`、`published_at` 等最小字段；
- 不抓正文，不存 author/阅读数/点赞数；
- 摘要/URL 变化会通过 `upsert_article` 产生 `updated` 事件。
"""

from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from app.config import PROJECT_ROOT, AppConfig, load_config
from app.db import (
    apply_enrichment,
    connect,
    init_db,
    mark_enrichment_failed,
    now_iso,
    to_iso,
)
from app.wechrss_client import WechrssIntegration, WechrssIntegrationError

logger = logging.getLogger("infohelper.enrich")


def select_candidates(conn: sqlite3.Connection, limit: int) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT id, account_id, dedupe_key, url, url_status, title, summary,
               summary_status, summary_checked_at, cover_url, published_at,
               author, read_num, like_num
        FROM article
        WHERE summary_status = 'pending'
          AND (summary IS NULL OR summary = '')
        ORDER BY published_at DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()


def run_bridge(
    config: AppConfig,
    review_ids: list[str],
) -> tuple[list[dict[str, Any]], int, str]:
    """调用 wechrss bridge，返回 (items, exit_code, stderr)。"""

    with tempfile.NamedTemporaryFile(
        "w", suffix=".json", delete=False, encoding="utf-8"
    ) as handle:
        json.dump(review_ids, handle, ensure_ascii=False)
        input_path = handle.name

    cmd = [
        config.wechrss.python,
        "-I",
        str(PROJECT_ROOT / "app" / "wechrss_bridge.py"),
        "enrich",
        "--root",
        str(config.wechrss.root),
        "--db",
        str(config.wechrss.db),
        "--credentials",
        str(config.wechrss.credentials),
        "--input",
        input_path,
        "--interval",
        str(config.wechrss.url_backfill_interval_seconds),
        "--max",
        str(len(review_ids)),
    ]

    timeout = max(120, len(review_ids) * 35 + 60)

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        logger.error("bridge 超时（%d 秒）", timeout)
        return [], 4, "timeout"
    finally:
        Path(input_path).unlink(missing_ok=True)

    items: list[dict[str, Any]] = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if obj.get("done"):
            continue
        items.append(obj)

    return items, result.returncode, result.stderr


def run_meta_api(
    config: AppConfig,
    review_ids: list[str],
) -> tuple[list[dict[str, Any]], int, str]:
    """通过 wechrss integration API 读取元数据。

    返回 (items, exit_code, error_message)：
    - exit 0：成功（items 里可能还有单篇错误）；
    - exit 2：账号登录/风控问题，调用方应暂停；
    - exit 4：网络/服务不可用，调用方应暂停；
    - exit 404：端点不存在（老版本），调用方回退 bridge；
    - 其他：请求/解析错误，本轮不重试。
    """

    client = WechrssIntegration(
        config.wechrss,
        timeout=max(60.0, len(review_ids) * 20.0 + 30.0),
    )

    try:
        data = client.fetch_meta(review_ids)
    except WechrssIntegrationError as exc:
        message = f"{exc.code}: {exc.message}"
        if exc.status in (401, 403) or exc.code in {
            "account_issue",
            "unauthorized",
            "not_configured",
        }:
            # 登录/token/账号状态问题：不要每 30 秒重试
            return [], 2, message
        if exc.status in (404, 405) or exc.code in {
            "not_found",
            "unsupported_wechrss_version",
        }:
            return [], 404, message
        if exc.status >= 500 or exc.code in {
            "network_error",
            "wechrss_unavailable",
            "wechrss_bad_response",
        }:
            return [], 4, message
        return [], 3, message

    items: list[dict[str, Any]] = []
    for item in data.get("items") or []:
        if isinstance(item, dict):
            items.append(item)
    for item in data.get("errors") or []:
        if isinstance(item, dict):
            items.append(item)

    return items, 0, ""


def apply_items(
    conn: sqlite3.Connection,
    items: list[dict[str, Any]],
    now: str,
) -> tuple[int, int]:
    """把 meta API / bridge 的结果写进我们库；返回 (updated, failed)。"""

    updated = 0
    failed = 0

    for item in items:
        if not item.get("ok"):
            failed += 1
            logger.warning(
                "补全失败：%s %s",
                item.get("review_id"),
                item.get("error"),
            )
            review_id = item.get("review_id")
            if isinstance(review_id, str):
                row = conn.execute(
                    "SELECT * FROM article WHERE dedupe_key = ?",
                    (review_id,),
                ).fetchone()
                if row is not None:
                    mark_enrichment_failed(conn, row, now)
            continue

        review_id = item.get("review_id")
        if not isinstance(review_id, str):
            failed += 1
            continue

        row = conn.execute(
            "SELECT * FROM article WHERE dedupe_key = ?",
            (review_id,),
        ).fetchone()
        if row is None:
            failed += 1
            continue

        summary = str(item.get("summary") or "").strip()
        status = "ready" if summary else "empty"
        published_at = (
            to_iso(int(item["publish_at"])) if item.get("publish_at") else None
        )

        changed = apply_enrichment(
            conn,
            row,
            summary=summary,
            url=item.get("url"),
            cover_url=item.get("cover_url"),
            published_at=published_at,
            status=status,
            now=now,
        )
        if changed:
            updated += 1

    return updated, failed


def run_once(config: AppConfig, batch_size: int = 5) -> dict[str, Any]:
    init_db(config.paths.db_file)
    conn = connect(config.paths.db_file)
    try:
        rows = select_candidates(conn, batch_size)
        if not rows:
            return {"candidates": 0, "updated": 0, "failed": 0, "exit": 0}

        review_ids = [str(row["dedupe_key"]) for row in rows]
        logger.info("补全批次：%d 篇", len(review_ids))

        items, exit_code, stderr = run_meta_api(config, review_ids)
        transport = "meta-api"
        if exit_code == 404:
            # 老版本/端点被禁用：回退到子进程 bridge
            logger.warning("meta API 不可用，回退 bridge：%s", stderr)
            items, exit_code, stderr = run_bridge(config, review_ids)
            transport = "bridge"

        if stderr.strip():
            logger.debug("%s stderr：%s", transport, stderr[:500])

        updated, failed = apply_items(conn, items, now_iso())
        conn.commit()

        return {
            "candidates": len(review_ids),
            "updated": updated,
            "failed": failed,
            "exit": exit_code,
            "transport": transport,
        }
    finally:
        conn.close()


def run_loop(config: AppConfig, batch_size: int = 5) -> None:
    while True:
        stats = run_once(config, batch_size)
        logger.info(
            "补全结果：candidates=%d updated=%d failed=%d exit=%d transport=%s",
            stats["candidates"],
            stats["updated"],
            stats["failed"],
            stats["exit"],
            stats.get("transport", ""),
        )

        if stats["candidates"] == 0:
            return
        if stats["exit"] in (2, 4):
            logger.error("bridge 返回认证/风控/网络错误，停止本轮补全；请检查 wechrss 登录状态")
            return

        # 整批都是空摘要：可能是软风控（接口返回 200 但内容为空）
        if stats["updated"] == 0 and stats["failed"] == 0:
            logger.error("整批都是空摘要，可能是软风控；停止本轮补全")
            return

        if stats["updated"] == 0 and stats["failed"] >= stats["candidates"]:
            logger.error("整批失败，停止补全")
            return

        # 批次之间也留一点间隔
        time.sleep(5)


def run_daemon(config: AppConfig) -> None:
    """常驻模式：按 summary_interval_seconds 慢速补全，遇风控长时间暂停。"""

    interval = config.wechrss.summary_interval_seconds
    if interval <= 0:
        logger.info("summary_interval_seconds<=0，后台摘要补全关闭")
        return

    consecutive_empty = 0
    logger.info("摘要后台补全启动：%d 秒/篇", interval)

    while True:
        stats = run_once(config, batch_size=1)
        logger.info(
            "后台补全：candidates=%d updated=%d failed=%d exit=%d transport=%s",
            stats["candidates"],
            stats["updated"],
            stats["failed"],
            stats["exit"],
            stats.get("transport", ""),
        )

        if stats["candidates"] == 0:
            time.sleep(max(60, interval))
            continue

        if stats["exit"] in (2, 4):
            logger.error("认证/风控/网络错误，暂停 30 分钟")
            time.sleep(1800)
            continue

        if stats["updated"] == 0 and stats["failed"] == 0:
            consecutive_empty += 1
            logger.warning("空摘要连续 %d 次", consecutive_empty)
            if consecutive_empty >= 3:
                logger.error("连续空摘要，疑似软风控；暂停 30 分钟")
                time.sleep(1800)
                consecutive_empty = 0
            else:
                time.sleep(interval)
            continue

        consecutive_empty = 0
        time.sleep(interval)


def main() -> None:
    parser = argparse.ArgumentParser(description="补全摘要/URL")
    parser.add_argument("--config", default=None, help="配置文件路径")
    parser.add_argument("--once", action="store_true", help="只跑一批")
    parser.add_argument("--loop", action="store_true", help="跑完所有候选")
    parser.add_argument("--daemon", action="store_true", help="常驻慢速补全")
    parser.add_argument("--batch-size", type=int, default=5)
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    config = load_config(args.config)

    if args.daemon:
        run_daemon(config)
        return

    if args.loop and not args.once:
        run_loop(config, args.batch_size)
        return

    stats = run_once(config, args.batch_size)
    print(
        f"candidates={stats['candidates']} updated={stats['updated']} "
        f"failed={stats['failed']} exit={stats['exit']}"
    )


if __name__ == "__main__":
    main()
