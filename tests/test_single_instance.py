"""单实例锁 + natapp「隧道被占用」的处理。

## 背景

2026-11-29 实测：同一台机器上开了两个 `run.py`。第二个的 natapp 报
`already_registered`（隧道按 authtoken 唯一），而我们把这个 reason 当成
致命错误，于是第二个实例把自己整条链路停了——日志看起来像"服务挂了"，
其实第一个实例一直正常。

两道防线：

1. `run.py` 启动时拿 `data/supervisor.lock` 的文件锁，拿不到就干净退出；
2. 就算真的撞上了（例如上次被强杀留下残留 natapp），`already_registered`
   只降级为「重试 + 提示」，不再让整个 supervisor 停摆。
"""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from types import SimpleNamespace

from app import supervisor as sup_mod
from app.natapp_parser import NatappStatus
from app.single_instance import InstanceLock


# ---------------------------------------------------------------- 单实例锁


def test_lock_is_exclusive(tmp_path: Path) -> None:
    path = tmp_path / "supervisor.lock"

    first = InstanceLock(path)
    assert first.acquire() is True

    second = InstanceLock(path)
    assert second.acquire() is False

    first.release()

    third = InstanceLock(path)
    assert third.acquire() is True
    third.release()


def test_lock_overwrites_stale_pid_file(tmp_path: Path) -> None:
    """崩溃留下的锁文件不应阻止下次启动（锁是进程级的，不是文件内容）。"""

    path = tmp_path / "supervisor.lock"
    path.write_text("999999", encoding="utf-8")

    lock = InstanceLock(path)
    assert lock.acquire() is True
    lock.release()
    # 锁住时别的句柄连读都不行（Windows 区域锁），所以释放后再检查内容
    assert path.read_text(encoding="utf-8") == str(os.getpid())


# ---------------------------------------------------------------- natapp 状态


def make_supervisor() -> sup_mod.Supervisor:
    return sup_mod.Supervisor(
        SimpleNamespace(), None, None, Path("config.toml"), force_publish=True
    )


def error_status(reason: str, *, fatal: str = "false") -> NatappStatus:
    return NatappStatus(
        time="2026-11-29 13:53:12",
        status="error",
        forwarding=None,
        local=None,
        values={"status": "error", "phase": "tunnel", "reason": reason, "fatal": fatal},
    )


def test_tunnel_conflict_is_not_fatal(caplog) -> None:
    supervisor = make_supervisor()
    caplog.set_level(logging.ERROR, logger="infohelper.supervisor")

    asyncio.run(supervisor._handle_status(error_status("already_registered")))

    assert supervisor.shutdown_event.is_set() is False
    assert supervisor._tunnel_conflicts == 1
    assert "隧道被占用" in caplog.text
    assert "Stop-Process" in caplog.text  # 给出可操作的处置命令


def test_tunnel_conflict_log_is_throttled(caplog) -> None:
    supervisor = make_supervisor()
    caplog.set_level(logging.ERROR, logger="infohelper.supervisor")

    for _ in range(9):
        asyncio.run(supervisor._handle_status(error_status("already_registered")))

    assert caplog.text.count("隧道被占用") == 1
    assert supervisor._tunnel_conflicts == 9

    # 第 10 次再提醒一次
    asyncio.run(supervisor._handle_status(error_status("already_registered")))
    assert caplog.text.count("隧道被占用") == 2


def test_fatal_reason_still_stops_service() -> None:
    supervisor = make_supervisor()

    asyncio.run(supervisor._handle_status(error_status("tunnel_banned")))

    assert supervisor.shutdown_event.is_set() is True


def test_fatal_flag_wins_over_conflict() -> None:
    """上游明确说 fatal=true 时（即使 reason 是 already_registered）仍然要停。"""

    supervisor = make_supervisor()

    asyncio.run(
        supervisor._handle_status(error_status("already_registered", fatal="true"))
    )

    assert supervisor.shutdown_event.is_set() is True
    assert supervisor._tunnel_conflicts == 0
