r"""本机请求统计 / 封禁管理 CLI。

数据都在 `data/info.db` 的 `request_log` / `ip_ban` 表里；这个脚本直接读库，
不经过 HTTP，也不经过 natapp。

用法：

    .\.venv\Scripts\python tools\request_stats.py stats --hours 24
    .\.venv\Scripts\python tools\request_stats.py stats --hours 24 --json
    .\.venv\Scripts\python tools\request_stats.py bans
    .\.venv\Scripts\python tools\request_stats.py ban 203.0.113.5 --seconds 3600 --reason 手工封禁
    .\.venv\Scripts\python tools\request_stats.py unban 203.0.113.5
    .\.venv\Scripts\python tools\request_stats.py prune
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from app.config import load_config  # noqa: E402
from app.db import (  # noqa: E402
    CHINA_TZ,
    ban_ip,
    connect,
    init_db,
    list_bans,
    now_iso,
    prune_request_log,
    remove_ban,
)


def _iso_from_epoch(value: int) -> str:
    return datetime.fromtimestamp(value, CHINA_TZ).isoformat(timespec="seconds")


def _stats(config, hours: int) -> dict[str, Any]:
    cutoff = (
        datetime.now(CHINA_TZ) - timedelta(hours=hours)
    ).isoformat(timespec="seconds")

    conn = connect(config.paths.db_file)
    try:
        total_row = conn.execute(
            "SELECT COUNT(*) AS total, COUNT(DISTINCT ip) AS ips "
            "FROM request_log WHERE created_at >= ?",
            (cutoff,),
        ).fetchone()
        statuses = conn.execute(
            "SELECT status, COUNT(*) AS n FROM request_log "
            "WHERE created_at >= ? GROUP BY status ORDER BY n DESC",
            (cutoff,),
        ).fetchall()
        top_ips = conn.execute(
            "SELECT ip, COUNT(*) AS n, "
            "SUM(CASE WHEN status = 401 THEN 1 ELSE 0 END) AS unauthorized "
            "FROM request_log WHERE created_at >= ? "
            "GROUP BY ip ORDER BY n DESC LIMIT 10",
            (cutoff,),
        ).fetchall()
        top_paths = conn.execute(
            "SELECT path, COUNT(*) AS n FROM request_log "
            "WHERE created_at >= ? GROUP BY path ORDER BY n DESC LIMIT 10",
            (cutoff,),
        ).fetchall()
        active_bans = conn.execute(
            "SELECT COUNT(*) AS n FROM ip_ban WHERE until_epoch > ?",
            (int(datetime.now(CHINA_TZ).timestamp()),),
        ).fetchone()["n"]
    finally:
        conn.close()

    return {
        "hours": hours,
        "since": cutoff,
        "total": int(total_row["total"]),
        "unique_ips": int(total_row["ips"]),
        "active_bans": int(active_bans),
        "statuses": {str(row["status"]): int(row["n"]) for row in statuses},
        "top_ips": [
            {
                "ip": row["ip"],
                "requests": int(row["n"]),
                "unauthorized": int(row["unauthorized"] or 0),
            }
            for row in top_ips
        ],
        "top_paths": [
            {"path": row["path"], "requests": int(row["n"])}
            for row in top_paths
        ],
    }


def _print_stats(data: dict[str, Any]) -> None:
    print(f"时间范围：最近 {data['hours']} 小时（since {data['since']}）")
    print(
        f"总请求：{data['total']}，独立 IP：{data['unique_ips']}，"
        f"生效中封禁：{data.get('active_bans', 0)}"
    )
    print("状态分布：")
    for status, count in data["statuses"].items():
        print(f"  {status}: {count}")
    print("Top IP：")
    for item in data["top_ips"]:
        print(
            f"  {item['ip']}: {item['requests']} 次，"
            f"其中 401 {item['unauthorized']} 次"
        )
    print("Top 路径：")
    for item in data["top_paths"]:
        print(f"  {item['path']}: {item['requests']}")


def _print_bans(config) -> None:
    conn = connect(config.paths.db_file)
    try:
        rows = list_bans(conn)
    finally:
        conn.close()

    if not rows:
        print("当前没有封禁记录")
        return

    now = int(datetime.now(CHINA_TZ).timestamp())
    for row in rows:
        state = "生效中" if int(row["until_epoch"]) > now else "已过期"
        print(
            f"{row['ip']}  {state}  到 {_iso_from_epoch(int(row['until_epoch']))}\n"
            f"    原因：{row['reason']}（来源：{row['created_by']}）"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="请求统计与 IP 封禁管理")
    parser.add_argument("--config", default=None, help="配置文件路径")
    sub = parser.add_subparsers(dest="command", required=True)

    stats = sub.add_parser("stats", help="查看最近请求统计")
    stats.add_argument("--hours", type=int, default=24)
    stats.add_argument("--json", action="store_true")

    sub.add_parser("bans", help="列出封禁记录")

    ban = sub.add_parser("ban", help="手工封禁一个 IP")
    ban.add_argument("ip")
    ban.add_argument("--seconds", type=int, default=3600)
    ban.add_argument("--reason", default="手工封禁")

    unban = sub.add_parser("unban", help="解除封禁")
    unban.add_argument("ip")

    prune = sub.add_parser("prune", help="清理过期请求日志")
    prune.add_argument("--days", type=int, default=None)

    args = parser.parse_args()
    config = load_config(args.config)
    init_db(config.paths.db_file)

    if args.command == "stats":
        data = _stats(config, max(1, args.hours))
        if args.json:
            print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            _print_stats(data)
        return

    if args.command == "bans":
        _print_bans(config)
        return

    if args.command == "ban":
        try:
            ip = str(ipaddress.ip_address(args.ip))
        except ValueError:
            print(f"[错误] 不是合法 IP：{args.ip}", file=sys.stderr)
            raise SystemExit(2)
        if ipaddress.ip_address(ip).is_loopback:
            print("[错误] 不应封禁回环地址", file=sys.stderr)
            raise SystemExit(2)

        conn = connect(config.paths.db_file)
        try:
            until = ban_ip(
                conn,
                ip=ip,
                reason=args.reason,
                seconds=max(1, args.seconds),
                now_epoch=int(datetime.now(CHINA_TZ).timestamp()),
                now=now_iso(),
                created_by="cli",
            )
        finally:
            conn.close()
        print(f"已封禁 {ip}，到 {_iso_from_epoch(until)}")
        return

    if args.command == "unban":
        conn = connect(config.paths.db_file)
        try:
            removed = remove_ban(conn, str(ipaddress.ip_address(args.ip)))
        except ValueError:
            print(f"[错误] 不是合法 IP：{args.ip}", file=sys.stderr)
            raise SystemExit(2)
        finally:
            conn.close()
        print("已解除" if removed else "没有找到该封禁记录")
        return

    if args.command == "prune":
        days = args.days or config.security.log_retention_days
        cutoff = (
            datetime.now(CHINA_TZ) - timedelta(days=max(1, days))
        ).isoformat(timespec="seconds")
        conn = connect(config.paths.db_file)
        try:
            deleted = prune_request_log(conn, cutoff)
        finally:
            conn.close()
        print(f"已删除 {deleted} 条早于 {cutoff} 的请求日志")
        return


if __name__ == "__main__":
    main()
