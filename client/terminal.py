r"""示例终端轮询器：把 `/v1` 接口走一遍。

这个脚本模拟安卓 KMP 终端的最小行为：

1. 通过 `client.resolver` 读 Gitee → 解密 → 校验 `/healthz`，拿到 `api_base`；
2. 第一次运行：调 `/v1/articles/latest` 建立游标；
3. 之后每次：调 `/v1/articles?cursor=...` 拉增量；
4. 按 `article_id` 在本地 JSON 里 upsert，打印新增/变更的标题和链接；
5. 只保存元数据和链接，不抓正文。

真实终端应该把状态存进 SQLite/DataStore，并按 UI 需要倒序展示；
这里用 JSON 只是为了演示协议和游标推进。

用法：

    .\.venv\Scripts\python -m client.terminal --account 杭电学生 --limit 5 --once
    .\.venv\Scripts\python -m client.terminal --account MP_WXS_3073501248 --loop --interval 30
"""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path
from typing import Any

from client.resolver import Client, ClientError

DEFAULT_STATE_PATH = Path(__file__).resolve().parent.parent / "client_state.json"


class TerminalError(Exception):
    """终端能理解并需要提示用户的错误（未注册、游标失效等）。"""


class Terminal:
    def __init__(
        self,
        client: Client,
        account: str,
        *,
        channel: str = "wechat",
        limit: int = 10,
        state_path: Path = DEFAULT_STATE_PATH,
    ):
        self.client = client
        self.account = account
        self.channel = channel
        self.limit = limit
        self.state_path = state_path
        self.state = self._load_state()

    # ---------- 本地状态 ----------

    def _load_state(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return {"accounts": {}}
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"accounts": {}}
        if not isinstance(data, dict) or not isinstance(data.get("accounts"), dict):
            return {"accounts": {}}
        return data

    def _save_state(self) -> None:
        """原子写入，避免中途断电留下半个 JSON。"""

        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_name(self.state_path.name + ".tmp")
        tmp.write_text(
            json.dumps(self.state, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, self.state_path)

    def _entry(self) -> dict[str, Any]:
        key = f"{self.channel}:{self.account}"
        return self.state["accounts"].setdefault(
            key,
            {"cursor": None, "account_key": None, "articles": {}},
        )

    # ---------- 请求 ----------

    def _request(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        response = self.client.request(path, params)

        try:
            data = response.json()
        except ValueError as exc:
            raise TerminalError(
                f"{path} 返回的不是 JSON（HTTP {response.status_code}）"
            ) from exc

        if response.status_code == 200 and data.get("ok") is True:
            return data

        error = data.get("error") if isinstance(data, dict) else None
        code = error.get("code") if isinstance(error, dict) else "unknown"
        message = (
            error.get("message")
            if isinstance(error, dict)
            else f"HTTP {response.status_code}"
        )
        raise TerminalError(f"{path} 失败：{code} - {message}")

    def _sync_latest(self, entry: dict[str, Any]) -> dict[str, Any]:
        data = self._request(
            "/v1/articles/latest",
            {
                "channel": self.channel,
                "account": self.account,
                "limit": self.limit,
            },
        )
        entry["cursor"] = data["cursor"]
        return data

    def _sync_incremental(self, entry: dict[str, Any]) -> dict[str, Any]:
        data = self._request(
            "/v1/articles",
            {
                "channel": self.channel,
                "account": self.account,
                "cursor": entry["cursor"],
                "limit": self.limit,
            },
        )
        entry["cursor"] = data["next_cursor"]
        return data

    # ---------- 一轮同步 ----------

    def sync_once(self) -> int:
        """同步一轮，返回本轮收到的事件数。"""

        entry = self._entry()

        if entry.get("cursor") is None:
            data = self._sync_latest(entry)
            mode = "latest"
        else:
            try:
                data = self._sync_incremental(entry)
                mode = "incremental"
            except TerminalError as exc:
                if "cursor_gone" not in str(exc):
                    raise
                # 游标失效（服务端换库/重建）：重新从最新开始
                print("[客户端] 游标失效，重新调用 /v1/articles/latest")
                data = self._sync_latest(entry)
                mode = "latest"

        account = data.get("account") or {}
        entry["account_key"] = account.get("key")

        items = data.get("items") or []
        for item in items:
            article_id = str(item.get("article_id"))
            existed = article_id in entry["articles"]
            entry["articles"][article_id] = item
            label = "更新" if existed else "新增"
            print(
                f"[{label}] seq={item.get('seq')} "
                f"kind={item.get('kind')} "
                f"{item.get('title') or '(无标题)'}"
            )
            print(f"        {item.get('url')}")

        self._save_state()
        print(
            f"[客户端] {mode}：收到 {len(items)} 条，"
            f"游标={entry['cursor']}，账号={entry.get('account_key')}"
        )
        return len(items)

    def run_forever(self, interval: int) -> None:
        while True:
            try:
                self.sync_once()
            except (ClientError, TerminalError) as exc:
                print(f"[客户端错误] {exc}")
            time.sleep(max(5, interval))


def main() -> None:
    parser = argparse.ArgumentParser(description="示例终端：轮询 /v1 接口")
    parser.add_argument("--account", required=True, help="account_key 或公众号名称")
    parser.add_argument("--channel", default="wechat")
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument(
        "--state", default=str(DEFAULT_STATE_PATH), help="本地状态文件"
    )
    parser.add_argument("--loop", action="store_true", help="持续轮询")
    parser.add_argument("--once", action="store_true", help="只同步一轮（默认行为）")
    parser.add_argument("--interval", type=int, default=30, help="轮询间隔（秒）")
    args = parser.parse_args()

    client = Client()
    terminal = Terminal(
        client,
        args.account,
        channel=args.channel,
        limit=args.limit,
        state_path=Path(args.state),
    )

    try:
        if args.loop:
            terminal.run_forever(args.interval)
        else:
            terminal.sync_once()
    except (ClientError, TerminalError) as exc:
        print(f"[客户端错误] {exc}")
        raise SystemExit(1)
    finally:
        client.close()


if __name__ == "__main__":
    main()
