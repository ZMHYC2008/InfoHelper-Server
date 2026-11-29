"""单实例锁：同一台机器只允许一个 supervisor 在跑。

## 为什么需要

2026-11-29 实测：13:49 已经有一个 supervisor 在跑，13:53 又启动了一个。
第二个把本地服务和 natapp 都拉起来，但 natapp 的隧道是**按 authtoken 唯一**的，
于是它报 `already_registered`（「已有相同隧道正在运行」），而我们当时把
这个 reason 当成致命错误，第二个实例就把自己整条链路停了 —— 日志里看起来
像"服务挂了"，其实第一个实例一直好好的。

那个报错本身没错，错的是**允许同时跑两个**。所以这里用操作系统的文件锁
做互斥：锁文件放在 `data/supervisor.lock`，进程退出（正常或崩溃）时
系统自动释放，不需要手工清理。

## 为什么不用 PID 文件

PID 文件要自己判断"这个 PID 还活着吗、是不是还是个 supervisor"，
崩溃后还会留下脏文件。文件锁没有这些问题：进程没了锁就没了。
"""

from __future__ import annotations

import os
from pathlib import Path


class InstanceLock:
    """独占一个锁文件；拿不到就说明已有实例在运行。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._handle = None

    def acquire(self) -> bool:
        """拿到锁返回 True；已被别的实例占着返回 False。"""

        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, "a+", encoding="utf-8")
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                # 锁 1 个字节；文件是空的也能锁（区域可以超出文件末尾）
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:  # pragma: no cover - 项目只在 Windows 上跑，留个兜底
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        except ImportError:  # pragma: no cover
            handle.close()
            return True

        handle.seek(0)
        handle.truncate()
        handle.write(str(os.getpid()))
        handle.flush()
        self._handle = handle
        return True

    def release(self) -> None:
        handle = self._handle
        self._handle = None
        if handle is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        finally:
            handle.close()
