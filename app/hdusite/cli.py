r"""学校官网抓取的命令行入口。

```powershell
# 列出所有来源（不抓取）
.\.venv\Scripts\python -m app.hdusite.cli --list-sources

# 抓一轮，只抓新增（校级公共栏目）
.\.venv\Scripts\python -m app.hdusite.cli --once

# 抓一轮，含某个学院
.\.venv\Scripts\python -m app.hdusite.cli --once --college 计算机学院

# 只抓前 2 个来源（调试用）
.\.venv\Scripts\python -m app.hdusite.cli --once --limit 2

# 持续轮询
.\.venv\Scripts\python -m app.hdusite.cli --loop --college 计算机学院
```
"""

from __future__ import annotations

import argparse
import logging

from app.config import load_config
from app.hdusite.ingest import ensure_accounts, run_forever, run_once
from app.hdusite.sources import (
    ALL_DEPARTMENTS,
    ALL_SOURCES,
    COLLEGE_DEPARTMENTS,
    COLLEGES,
    DEPARTMENTS,
    sources_for_dept,
)


def main() -> None:
    parser = argparse.ArgumentParser(description="学校官网抓取")
    parser.add_argument("--config", default=None, help="配置文件路径")
    parser.add_argument("--once", action="store_true", help="只抓一轮")
    parser.add_argument("--loop", action="store_true", help="持续轮询")
    parser.add_argument(
        "--college",
        action="append",
        default=None,
        help="学院名（见 --list-sources）；可重复传多个",
    )
    parser.add_argument(
        "--all-colleges",
        action="store_true",
        help="抓所有 19 个学院的栏目",
    )
    parser.add_argument(
        "--limit", type=int, default=None, help="只抓前 N 个来源（调试）"
    )
    parser.add_argument(
        "--no-body", action="store_true", help="不抓正文（只入标题和日期）"
    )
    parser.add_argument(
        "--list-sources", action="store_true", help="列出所有来源后退出"
    )
    parser.add_argument(
        "--register", action="store_true", help="把所有来源注册成 account 后退出"
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=None,
        help=(
            "固定轮询间隔秒数。不传则用控制台设置（app_meta）"
            "，没有设置时用 [hdusite].interval_seconds。"
            "传了就锁定成这个值，控制台改不动。"
        ),
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    if args.list_sources:
        print(f"校级部门 {len(DEPARTMENTS)} 个：")
        for d in DEPARTMENTS:
            cols = sources_for_dept(d.key)
            print(f"  {d.key:16} {d.name:20} 栏目 {len(cols)} 个")
        print()
        print(f"学院部门 {len(COLLEGE_DEPARTMENTS)} 个：")
        for d in COLLEGE_DEPARTMENTS:
            cols = sources_for_dept(d.key)
            print(f"  {d.key:16} {d.name:20} 栏目 {len(cols)} 个")
        print()
        print("学院名列表（配置 [hdusite].college 用）：")
        for c in COLLEGES:
            print(f"  {c}")
        print()
        print(
            f"合计 {len(ALL_DEPARTMENTS)} 个部门、{len(ALL_SOURCES)} 个栏目。"
        )
        return

    config = load_config(args.config)

    if args.all_colleges:
        colleges = list(COLLEGES)
    elif args.college:
        colleges = list(args.college)
    else:
        colleges = None

    if args.register:
        created = ensure_accounts(config.paths.db_file)
        print(f"注册完成：新建 {created} 个 account（共 {len(ALL_SOURCES)} 个来源）")
        return

    if args.loop:
        run_forever(
            config.paths.db_file,
            interval_seconds=args.interval,
            colleges=colleges,
            fallback_interval=config.hdusite.interval_seconds,
        )
        return

    stats = run_once(
        config.paths.db_file,
        colleges=colleges,
        with_body=not args.no_body,
        limit_sources=args.limit,
    )
    print(stats.summary())


if __name__ == "__main__":
    main()
