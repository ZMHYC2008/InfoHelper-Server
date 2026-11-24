"""supervisor 的 worker 重启退避测试。

## 背景

三个 worker（微信同步 / 官网抓取 / 控制台）原来是**固定** 5/10/5 秒重启。
崩溃原因若是持续性的（配置写坏、端口被占），就会无限快速重启：
刷日志、反复抢 SQLite 写锁。

改成指数退避后有两个必须成立的性质：

1. 连续崩溃时等待时间递增，且有上限；
2. **稳定运行一段时间后清零** —— 否则一次偶发崩溃会让之后每次重启都等很久。
"""

from __future__ import annotations

import pytest

from app.supervisor import RestartBackoff


def test_delays_grow_exponentially() -> None:
    b = RestartBackoff(initial=1, max_delay=60)
    b.on_started()

    delays = [b.next_delay() for _ in range(6)]

    assert delays == [1, 2, 4, 8, 16, 32]


def test_delay_is_capped() -> None:
    b = RestartBackoff(initial=1, max_delay=10)
    b.on_started()

    delays = [b.next_delay() for _ in range(8)]

    assert max(delays) == 10
    assert delays[-1] == 10
    # 到顶之后保持不动，不会溢出
    assert all(d <= 10 for d in delays)


def test_resets_after_stable_uptime(monkeypatch) -> None:
    """稳定运行超过 `reset_after` 后，退避回到初始值。"""

    clock = {'t': 1000.0}
    monkeypatch.setattr('app.supervisor.time.monotonic', lambda: clock['t'])

    b = RestartBackoff(initial=1, max_delay=60, reset_after=60)
    b.on_started()

    # 连续崩溃：退避涨到 8
    assert [b.next_delay() for _ in range(3)] == [1, 2, 4]

    # 这次启动后稳定跑了 61 秒才崩
    clock['t'] += 61
    b.on_started()
    clock['t'] += 61

    assert b.next_delay() == 1, "稳定运行后应该清零"


def test_does_not_reset_before_reset_after(monkeypatch) -> None:
    """运行时间不够就不清零。"""

    clock = {'t': 1000.0}
    monkeypatch.setattr('app.supervisor.time.monotonic', lambda: clock['t'])

    b = RestartBackoff(initial=1, max_delay=60, reset_after=60)
    b.on_started()
    assert [b.next_delay() for _ in range(3)] == [1, 2, 4]

    # 只跑了 10 秒就崩 —— 不算稳定
    clock['t'] += 10
    b.on_started()
    clock['t'] += 10

    assert b.next_delay() == 8, "没到 reset_after 就不该清零"


def test_custom_initial_and_max() -> None:
    b = RestartBackoff(initial=5, max_delay=12)
    b.on_started()
    assert [b.next_delay() for _ in range(4)] == [5, 10, 12, 12]


def test_supervisor_wires_backoff_for_three_workers() -> None:
    """三个 worker 各自持有独立的退避器（互不影响）。

    崩一个不该让另外两个的重启节奏变慢。
    """

    import inspect

    from app.supervisor import Supervisor

    src = inspect.getsource(Supervisor)
    for attr in (
        'self.ingest_backoff',
        'self.site_backoff',
        'self.admin_backoff',
    ):
        assert attr in src, f'{attr} 没被接线'
    # 三个 monitor 都要用 next_delay()，不能残留固定 sleep
    for name in ('_monitor_ingest', '_monitor_site', '_monitor_admin'):
        body = inspect.getsource(getattr(Supervisor, name))
        assert 'next_delay()' in body, f'{name} 还在用固定间隔'
