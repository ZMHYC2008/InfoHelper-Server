r"""本机 wechrss 管理 CLI。

为什么是 CLI，而不是 `/v1` 接口：
- 删除公众号、触发同步、改配置属于运维操作，不应该让终端或公网调用；
- 这个脚本只在服务器本机运行，直接读 `config.toml` 里的 integration token；
- 公网侧仍然只有只读的 `/v1/articles*` 和注册接口。

用法：

    .\.venv\Scripts\python tools\wechrss_admin.py status
    .\.venv\Scripts\python tools\wechrss_admin.py list
    .\.venv\Scripts\python tools\wechrss_admin.py show MP_WXS_123456
    .\.venv\Scripts\python tools\wechrss_admin.py sync MP_WXS_123456
    .\.venv\Scripts\python tools\wechrss_admin.py update MP_WXS_123456 --name 新名字
    .\.venv\Scripts\python tools\wechrss_admin.py update MP_WXS_123456 --interval 120 --disable
    .\.venv\Scripts\python tools\wechrss_admin.py delete MP_WXS_123456 --confirm MP_WXS_123456

注意：
- `delete` 只删除 wechrss 里的订阅；我们本地 `data/info.db` 的镜像不会自动删。
  如果也要清本地，需要另外处理（并确认不再需要历史）。
- `sync` 会真的触发一次微信读书请求；风控/登录失效时 integration API 会拒绝。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# 直接运行 tools/xxx.py 时，sys.path[0] 是 tools/；把项目根目录加进来
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from app.config import load_config  # noqa: E402
from app.wechrss_client import WechrssIntegration, WechrssIntegrationError  # noqa: E402

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def print_json(data: object) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description="本机 wechrss 管理")
    parser.add_argument("--config", default=None, help="配置文件路径")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="查看 wechrss 整体状态")
    sub.add_parser("list", help="列出公众号")

    show = sub.add_parser("show", help="查看一个公众号的详情")
    show.add_argument("book_id")

    sync = sub.add_parser("sync", help="手动触发一次同步")
    sync.add_argument("book_id")

    update = sub.add_parser("update", help="修改名称/间隔/启用状态")
    update.add_argument("book_id")
    update.add_argument("--name", default=None)
    update.add_argument("--interval", type=int, default=None,
                        help="同步间隔（分钟，60~10080）")
    group = update.add_mutually_exclusive_group()
    group.add_argument("--enable", action="store_true")
    group.add_argument("--disable", action="store_true")

    delete = sub.add_parser("delete", help="删除公众号（需显式确认）")
    delete.add_argument("book_id")
    delete.add_argument("--confirm", required=True,
                        help="必须与 book_id 完全相同")
    delete.add_argument("--delete-articles", action="store_true",
                        help="同时删除 wechrss 里的文章（本地镜像仍保留）")

    args = parser.parse_args()
    config = load_config(args.config)

    # 双保险：integration API 自己也只允许 loopback；这里提前拒绝明显配错的情况。
    if config.wechrss.host not in LOOPBACK_HOSTS:
        print(
            f"[错误] wechrss.host={config.wechrss.host} 不是本机地址；"
            "管理 CLI 只允许本机使用",
            file=sys.stderr,
        )
        raise SystemExit(2)

    client = WechrssIntegration(config.wechrss)

    try:
        if args.command == "status":
            print_json(client.status())
        elif args.command == "list":
            print_json(client.list_accounts())
        elif args.command == "show":
            print_json(client.get_account(args.book_id))
        elif args.command == "sync":
            print_json(client.sync_account(args.book_id))
        elif args.command == "update":
            if args.name is None and args.interval is None and not (
                args.enable or args.disable
            ):
                print(
                    "[错误] update 至少提供 --name / --interval / --enable / --disable",
                    file=sys.stderr,
                )
                raise SystemExit(2)
            enabled = True if args.enable else False if args.disable else None
            print_json(
                client.update_account(
                    args.book_id,
                    name=args.name,
                    sync_interval_minutes=args.interval,
                    enabled=enabled,
                )
            )
        elif args.command == "delete":
            if args.confirm != args.book_id:
                print(
                    "[错误] --confirm 必须与 book_id 完全相同",
                    file=sys.stderr,
                )
                raise SystemExit(2)
            print_json(
                client.delete_account(
                    args.book_id,
                    delete_articles=args.delete_articles,
                )
            )
    except WechrssIntegrationError as exc:
        print(
            f"[wechrss 错误] HTTP {exc.status} {exc.code}: {exc.message}",
            file=sys.stderr,
        )
        raise SystemExit(1)


if __name__ == "__main__":
    main()
