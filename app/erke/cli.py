r"""二课同步的命令行入口。

```powershell
# 跑一轮看结果（最常用：验证 token 有没有粘对）
.\.venv\Scripts\python -m app.erke.cli --once

# 临时用另一个 token 跑一轮，不写进库
.\.venv\Scripts\python -m app.erke.cli --once --token eyJhbGci...

# 持续轮询（supervisor 就是这么起的）
.\.venv\Scripts\python -m app.erke.cli --loop

# 看上一次跑成什么样、库里有多少条
.\.venv\Scripts\python -m app.erke.cli --status
```
"""

from __future__ import annotations

import argparse
import json
import logging

from app.config import load_config
from app.db import connect, init_db
from app.erke.ingest import read_status, run_forever, run_once
from app.erke.store import load_activities


def main() -> None:
    parser = argparse.ArgumentParser(description="二课活动同步")
    parser.add_argument("--config", default=None, help="配置文件路径")
    parser.add_argument("--once", action="store_true", help="只跑一轮")
    parser.add_argument("--loop", action="store_true", help="持续轮询")
    parser.add_argument("--token", default=None, help="临时指定 token（不写库）")
    parser.add_argument("--status", action="store_true", help="打印上一次的状态")
    parser.add_argument("--dump", action="store_true", help="把库里的活动打印出来")
    parser.add_argument(
        "--interval",
        type=int,
        default=None,
        help="固定轮询秒数；不传则用控制台设置，其次 [erke].interval_seconds",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    config = load_config(args.config)

    if args.status:
        print(json.dumps(read_status(config.paths.db_file), ensure_ascii=False, indent=2))
        return

    if args.dump:
        init_db(config.paths.db_file)
        conn = connect(config.paths.db_file)
        try:
            for row in load_activities(conn):
                print(
                    f"{row['activity_key']:<26} {row['status_code']:>3} "
                    f"{(row['name'] or '')[:30]:<32} "
                    f"{row['start_at'] or '-':<26} "
                    f"名额={row['quota']} 已报={row['enrolled']}"
                )
        finally:
            conn.close()
        return

    if args.loop:
        run_forever(
            config.paths.db_file,
            interval_seconds=args.interval,
            fallback_interval=config.erke.interval_seconds,
        )
        return

    result = run_once(config.paths.db_file, token=args.token)
    print(result.summary())
    if result.message:
        print(result.message)
    if result.status != "ok":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
