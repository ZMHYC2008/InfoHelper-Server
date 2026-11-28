"""二课同步：抓一轮 → 落库 → 删掉本轮没出现的。

## 一轮做什么

```text
1. 从 app_meta 读 token          没配 → 状态 no_token，什么都不动
2. 拉全量列表（状态 8/9/10/11/12） 失败 → 状态 error，什么都不动
3. 安全阀：条数是否可疑           可疑 → 只增改，不删
4. 落库并记录状态
```

## 为什么是「全量列表」而不是「只看最新几条」

「只看最新几条」和「把结束的剔除」是冲突的：只看到头部，就没法判断
尾部那些活动是不是已经结束了。而按状态过滤后本来就只有几十条，
一次请求就全拿到了 —— 省下的那点流量不值一个可能删错人的 bug。

真正省请求的是**列表一次拿全、不再逐条抓详情**：上游 `activityList`
里已经带了 `txt`（活动介绍全文）和 `postId`（海报），不需要第二条接口。

## 周期

默认 20 分钟，控制台可改（`app_meta.erke_interval_seconds`），
睡眠切成 30 秒一段，改完不用等满一个周期也不用重启 worker。
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta

from app.db import CHINA_TZ, connect, get_setting, init_db, now_iso, set_setting
from app.erke import client
from app.erke.store import count_activities, upsert_snapshot
from app.watchdog import ERKE_SUCCESS_KEY

logger = logging.getLogger("infohelper.erke")

INTERVAL_SETTING_KEY = "erke_interval_seconds"
# 5 分钟是下限：再快对上游不礼貌，也没什么收益（活动不是秒级变化的）
INTERVAL_MIN = 300
INTERVAL_MAX = 86400
DEFAULT_INTERVAL = 1200

LAST_RUN_KEY = "erke_last_run_at"
LAST_STATUS_KEY = "erke_last_status"
LAST_MESSAGE_KEY = "erke_last_message"
LAST_COUNT_KEY = "erke_last_count"

# 低于这个数量就不做「骤降」判断（本来就没几条时，跌一半很正常）
SHOCK_MIN = 6

# 骤降确认：第一次记条数，下一轮仍在 ±20% 以内就认定是真的；超过这个时间就作废
SHRINK_PENDING_COUNT_KEY = "erke_pending_shrink_count"
SHRINK_PENDING_AT_KEY = "erke_pending_shrink_at"
SHRINK_CONFIRM_HOURS = 24


@dataclass
class RunResult:
    status: str  # ok / no_token / auth / error / empty
    message: str = ""
    fetched: int = 0
    added: int = 0
    updated: int = 0
    removed: int = 0
    kept: int = 0
    total: int = 0
    deleted_blocked: int = 0

    def summary(self) -> str:
        return (
            f"status={self.status} fetched={self.fetched} added={self.added} "
            f"updated={self.updated} removed={self.removed} kept={self.kept} "
            f"total={self.total}"
        )


def read_interval_override(db_file) -> int | None:
    """读控制台设置的周期（秒）；没设置或越界时返回 None。"""

    conn = connect(db_file)
    try:
        raw = get_setting(conn, INTERVAL_SETTING_KEY, "")
    finally:
        conn.close()

    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    if INTERVAL_MIN <= value <= INTERVAL_MAX:
        return value
    return None


def read_status(db_file) -> dict[str, str]:
    """控制台展示用：上一次跑成什么样。"""

    conn = connect(db_file)
    try:
        return {
            "last_run_at": get_setting(conn, LAST_RUN_KEY, ""),
            "status": get_setting(conn, LAST_STATUS_KEY, ""),
            "message": get_setting(conn, LAST_MESSAGE_KEY, ""),
            "count": get_setting(conn, LAST_COUNT_KEY, ""),
            "token_set": "1" if client.read_token(conn) else "0",
        }
    finally:
        conn.close()


def _record(db_file, result: RunResult) -> None:
    conn = connect(db_file)
    try:
        set_setting(conn, LAST_RUN_KEY, now_iso())
        set_setting(conn, LAST_STATUS_KEY, result.status)
        set_setting(conn, LAST_MESSAGE_KEY, result.message[:500])
        set_setting(conn, LAST_COUNT_KEY, str(result.total))
        # 心跳：只有真抓成功才更新，给自检区分「worker 还在跑」和「数据还新鲜」。
        if result.status == "ok":
            set_setting(conn, ERKE_SUCCESS_KEY, now_iso())
    finally:
        conn.close()


def run_once(db_file, *, token: str | None = None) -> RunResult:
    """跑一轮同步。任何失败都不改库（除了 app_meta 里的状态）。"""

    init_db(db_file)
    now = now_iso()

    conn = connect(db_file)
    try:
        token = (token or client.read_token(conn)).strip()
        previous = count_activities(conn)
    finally:
        conn.close()

    if not token:
        result = RunResult(status="no_token", message="还没填二课 token")
        _record(db_file, result)
        return result

    try:
        rows = client.fetch_all(token)
    except client.ErkeAuthError as exc:
        result = RunResult(status="auth", message=str(exc), total=previous)
        _record(db_file, result)
        return result
    except client.ErkeError as exc:
        result = RunResult(status="error", message=str(exc), total=previous)
        _record(db_file, result)
        return result

    if not rows:
        # 0 条几乎不可能是真的（报名中的活动永远有），当成异常而不是「全删」
        result = RunResult(
            status="empty",
            message="上游返回 0 条，本轮不改库",
            total=previous,
        )
        _record(db_file, result)
        return result

    # 安全阀：条数比上轮少一半以上，说明抓到的可能不完整。
    # 只挡住删除，新增和更新照常（万一真结束了，数据也还是对的）。
    #
    # ## 为什么要「连续两轮一致」才删（2026-11-29 修正）
    #
    # 只锁一轮的话，一次大面积的**正常**结束（例如服务停了 4 天，回来时
    # 大半活动都过期了）会被永久判成「骤降」：上一轮 62 条、这轮 22 条，
    # 22×2 < 62 永远成立，于是每次都被拦住、旧数据永远删不掉。
    # 现在记下第一次的条数，下一轮如果还在同一量级（±20%）就认定是真的，
    # 按实删除并清掉记录；否则继续保持「只增改不删」。
    suspicious = previous >= SHOCK_MIN and len(rows) * 2 < previous
    confirmed = False
    if suspicious:
        confirmed = _shrink_confirmed(db_file, len(rows))
        if confirmed:
            _clear_shrink(db_file)
        else:
            _remember_shrink(db_file, len(rows))
    else:
        _clear_shrink(db_file)

    conn = connect(db_file)
    try:
        stats = upsert_snapshot(conn, rows, now, allow_delete=not suspicious or confirmed)
        total = count_activities(conn)
    finally:
        conn.close()

    if suspicious and confirmed:
        message = f"条数骤降但连续两轮一致（{len(rows)} 条），已按实删除 {stats.removed} 条"
    elif suspicious:
        message = (
            f"条数骤降（上轮 {previous} → 本轮 {len(rows)}），已跳过删除；"
            "下一轮仍在这个量级才会真删"
        )
    else:
        message = ""

    result = RunResult(
        status="ok",
        message=message,
        fetched=stats.fetched,
        added=stats.added,
        updated=stats.updated,
        removed=stats.removed,
        kept=stats.kept,
        total=total,
        deleted_blocked=(previous - len(rows)) if suspicious and not confirmed else 0,
    )
    _record(db_file, result)
    return result


def _read_shrink(conn) -> tuple[int, str]:
    try:
        count = int(get_setting(conn, SHRINK_PENDING_COUNT_KEY, "") or 0)
    except (TypeError, ValueError):
        count = 0
    return count, get_setting(conn, SHRINK_PENDING_AT_KEY, "")


def _remember_shrink(db_file, count: int) -> None:
    conn = connect(db_file)
    try:
        set_setting(conn, SHRINK_PENDING_COUNT_KEY, str(count))
        set_setting(conn, SHRINK_PENDING_AT_KEY, now_iso())
    finally:
        conn.close()


def _clear_shrink(db_file) -> None:
    conn = connect(db_file)
    try:
        set_setting(conn, SHRINK_PENDING_COUNT_KEY, "")
        set_setting(conn, SHRINK_PENDING_AT_KEY, "")
    finally:
        conn.close()


def _shrink_confirmed(db_file, count: int) -> bool:
    """上一轮也在这个量级（±20%，至少 ±2 条）就认为「真的只剩这么多」。"""

    conn = connect(db_file)
    try:
        pending, recorded_at = _read_shrink(conn)
    finally:
        conn.close()

    if pending <= 0 or not recorded_at:
        return False
    try:
        when = datetime.fromisoformat(recorded_at)
    except ValueError:
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=CHINA_TZ)
    if datetime.now(CHINA_TZ) - when > timedelta(hours=SHRINK_CONFIRM_HOURS):
        return False

    tolerance = max(2, int(round(pending * 0.2)))
    return abs(count - pending) <= tolerance


def _sleep_interval(db_file, fixed: int | None, fallback: int) -> None:
    """睡到下一个周期；分段重读设置，改完能较快生效。"""

    if fixed is not None:
        time.sleep(fixed)
        return

    total = read_interval_override(db_file) or fallback
    slept = 0.0
    while slept < total:
        chunk = min(30.0, total - slept)
        time.sleep(chunk)
        slept += chunk
        new_total = read_interval_override(db_file) or fallback
        if new_total != total:
            total = new_total
            logger.info("二课抓取周期已更新为 %d 秒", total)


def run_forever(
    db_file,
    *,
    interval_seconds: int | None = None,
    fallback_interval: int = DEFAULT_INTERVAL,
) -> None:
    """持续同步。

    间隔取值顺序：`--interval`（显式传） > 控制台设置 > `fallback_interval`。
    """

    backoff = 60
    while True:
        result = run_once(db_file)
        if result.status == "ok":
            logger.info("二课同步完成：%s", result.summary())
            backoff = 60
            _sleep_interval(db_file, interval_seconds, fallback_interval)
            continue

        logger.warning("二课同步未成功：%s", result.summary())
        # 令牌失效/没配 token 都不用急着重试，但也不能睡满 20 分钟 ——
        # 用户粘完新 token 应该很快就能看到效果。
        wait = min(backoff, fallback_interval)
        time.sleep(wait)
        backoff = min(backoff * 2, 600)
