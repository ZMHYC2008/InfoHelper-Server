"""示例终端测试：字段名、upsert、游标推进、游标失效回退。

## 为什么要单独测这个

`client/terminal.py` 之前**完全没有测试覆盖**，所以它读 `article_id` /
`account["key"]` 这两个 v3 已经不存在的字段时，没人发现 ——
所有文章都落到 key `"None"` 上，"新增/更新"判定也一直错。

这里用假的 Client 把协议走一遍，不碰网络。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from client.terminal import Terminal, TerminalError


class FakeClient:
    """按调用顺序返回预置响应，并记录请求过的路径。"""

    def __init__(self, responses: list[dict[str, Any]]):
        self._responses = list(responses)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def request(self, path: str, params: dict[str, Any]) -> httpx.Response:
        self.calls.append((path, dict(params)))
        if not self._responses:
            raise AssertionError(f"没有预置响应了，却又请求了 {path}")
        payload = self._responses.pop(0)
        return httpx.Response(200, json=payload)

    def close(self) -> None:
        pass


def latest_response(
    *,
    account_key: str = "MP_WXS_1",
    cursor: int = 100,
    items: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """按服务端 v3 的真实形状构造 `/v1/articles/latest` 响应。"""

    return {
        "ok": True,
        "account_key": account_key,      # 扁平字符串，没有 account 对象
        "count": len(items or []),
        "items": items or [],
        "cursor": cursor,
        "has_older": False,
        "latest_ingested_at": "2026-11-23T10:00:00+08:00",
    }


def incremental_response(
    *,
    account_key: str = "MP_WXS_1",
    next_cursor: int = 120,
    items: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "ok": True,
        "account_key": account_key,
        "count": len(items or []),
        "items": items or [],
        "next_cursor": next_cursor,
        "has_more": False,
        "latest_ingested_at": "2026-11-23T11:00:00+08:00",
    }


def item(article_key: str, title: str = "标题", seq: int = 1) -> dict[str, Any]:
    """一条 `/v1/articles` item（字段按 v3）。"""

    return {
        "seq": seq,
        "kind": "new",
        "article_key": article_key,
        "url": "https://mp.weixin.qq.com/s?__biz=x",
        "url_status": "ready",
        "title": title,
        "summary": "摘要",
        "summary_status": "ready",
        "cover_url": None,
        "published_at": "2026-11-23T09:00:00+08:00",
        "first_seen_at": "2026-11-23T09:30:00+08:00",
        "ingested_at": "2026-11-23T10:00:00+08:00",
    }


def make_terminal(tmp_path: Path, client: FakeClient) -> Terminal:
    return Terminal(
        client,  # type: ignore[arg-type]
        "MP_WXS_1",
        limit=5,
        state_path=tmp_path / "state.json",
    )


# ---------------------------------------------------------------- 字段名

def test_reads_account_key_not_account_object(tmp_path: Path) -> None:
    """外层是扁平 `account_key`；读 `account["key"]` 会拿到 None。"""

    client = FakeClient([latest_response(items=[item("MP_WXS_1:r1")])])
    terminal = make_terminal(tmp_path, client)
    terminal.sync_once()

    assert terminal.state["accounts"]["wechat:MP_WXS_1"]["account_key"] == "MP_WXS_1"


def test_uses_article_key_not_article_id(tmp_path: Path) -> None:
    """item 的主键是 `article_key`。读 `article_id` 会让所有文章挤在 "None"。"""

    client = FakeClient([
        latest_response(items=[item("MP_WXS_1:r1"), item("MP_WXS_1:r2", seq=2)])
    ])
    terminal = make_terminal(tmp_path, client)
    terminal.sync_once()

    articles = terminal.state["accounts"]["wechat:MP_WXS_1"]["articles"]
    assert set(articles) == {"MP_WXS_1:r1", "MP_WXS_1:r2"}
    assert "None" not in articles


def test_state_survives_roundtrip(tmp_path: Path) -> None:
    """状态写到磁盘，再读回来还是同一套 key。"""

    client = FakeClient([latest_response(items=[item("MP_WXS_1:r1")])])
    terminal = make_terminal(tmp_path, client)
    terminal.sync_once()

    saved = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert "MP_WXS_1:r1" in saved["accounts"]["wechat:MP_WXS_1"]["articles"]


# ---------------------------------------------------------------- 游标

def test_first_run_uses_latest_then_incremental(tmp_path: Path) -> None:
    client = FakeClient([
        latest_response(cursor=100, items=[item("MP_WXS_1:r1")]),
        incremental_response(next_cursor=120, items=[item("MP_WXS_1:r2", seq=2)]),
    ])
    terminal = make_terminal(tmp_path, client)

    terminal.sync_once()
    terminal.sync_once()

    paths = [p for p, _ in client.calls]
    assert paths == ["/v1/articles/latest", "/v1/articles"]
    # 第二次请求带上了第一次的游标
    assert client.calls[1][1]["cursor"] == 100
    assert terminal.state["accounts"]["wechat:MP_WXS_1"]["cursor"] == 120


def test_cursor_gone_falls_back_to_latest(tmp_path: Path) -> None:
    """服务端返回 410 cursor_gone 时重新从 latest 开始。"""

    class GoneClient(FakeClient):
        def request(self, path: str, params: dict[str, Any]) -> httpx.Response:
            self.calls.append((path, dict(params)))
            if len(self.calls) == 1:
                return httpx.Response(
                    410,
                    json={"ok": False,
                          "error": {"code": "cursor_gone", "message": "游标太新"}},
                )
            payload = self._responses.pop(0)
            return httpx.Response(200, json=payload)

    client = GoneClient([latest_response(cursor=200, items=[])])
    terminal = make_terminal(tmp_path, client)
    # 制造一个"已有旧游标"的状态
    terminal.state["accounts"]["wechat:MP_WXS_1"] = {
        "cursor": 99999, "account_key": None, "articles": {},
    }

    terminal.sync_once()

    assert [p for p, _ in client.calls] == ["/v1/articles", "/v1/articles/latest"]
    assert terminal.state["accounts"]["wechat:MP_WXS_1"]["cursor"] == 200


def test_error_response_raises(tmp_path: Path) -> None:
    class ErrClient(FakeClient):
        def request(self, path: str, params: dict[str, Any]) -> httpx.Response:
            self.calls.append((path, dict(params)))
            return httpx.Response(
                404,
                json={"ok": False,
                      "error": {"code": "account_not_registered",
                                "message": "没注册"}},
            )

    terminal = make_terminal(tmp_path, ErrClient([]))
    with pytest.raises(TerminalError, match="account_not_registered"):
        terminal.sync_once()


# ---------------------------------------------------------------- 边长情况

def test_item_without_article_key_is_skipped(tmp_path: Path) -> None:
    """缺主键的条目跳过，而不是存成 "None"。"""

    bad = {"title": "没有主键", "seq": 9}
    client = FakeClient([
        latest_response(items=[item("MP_WXS_1:r1"), bad])
    ])
    terminal = make_terminal(tmp_path, client)
    terminal.sync_once()

    articles = terminal.state["accounts"]["wechat:MP_WXS_1"]["articles"]
    assert set(articles) == {"MP_WXS_1:r1"}


def test_repeated_item_is_marked_existing(tmp_path: Path, capsys) -> None:
    """同一篇再来一次时标「已存在」（v3 没有 updated 事件）。"""

    same = item("MP_WXS_1:r1")
    client = FakeClient([
        latest_response(items=[same]),
        incremental_response(items=[same]),
    ])
    terminal = make_terminal(tmp_path, client)
    terminal.sync_once()
    terminal.sync_once()

    out = capsys.readouterr().out
    assert "[新增]" in out
    assert "[已存在]" in out
    assert "[更新]" not in out
