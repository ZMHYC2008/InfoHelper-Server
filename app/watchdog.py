"""运行状态自检：把「还活着但不再产出」变成一条看得见的告警。

## 为什么需要它

2026-11-24 微信触发风控后写了持久门闩 `app_meta.risk_pause_until`。
门闩的设计是「到期也不自动探测，必须人工 `--resume`」——这是对的，
但当时**没有任何提醒**：worker 每小时醒一次、看一眼门闩、接着睡，
日志里只有安静的心跳。于是微信静默停了 5 天，直到有人翻日志才发现。

同样的静默失败还有几种：

- 二课 token 过期（上游 302 到 CAS）→ 接口一直回旧快照；
- 微信登录失效 → `account_issue=auth_expired`，但没人盯着数据库；
- 某个 worker 卡死（进程还在、不再写库）→ 只有翻日志才知道。

这个模块只做一件事：**从库里已有的状态算出「现在该不该喊人」**，
由两个调用方共用：

- `app/supervisor.py` 每 5 分钟调一次，新问题写 `ERROR`、恢复写 `INFO`；
- 控制台 `/api/health` 调一次，页面顶部显示红条。

## 判断依据（全部来自数据库，不额外发网络请求）

| 渠道 | 会报警的情况 |
|---|---|
| wechat | 风控门闩非 0；`account_issue` 非空；超过 3 个周期没有成功抓取 |
| site | 超过 3 个周期没有成功抓取（首次运行前不报） |
| erke | `erke_last_status` 是 auth / no_token / error / empty；worker 超过 3 个周期没动静 |

「最近成功时间」由各 worker 在成功抓完一轮后写入（`*_last_success_at`），
**没有这个键就当作「还没跑过」，不报警**——避免刚部署就刷红。
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta

from app.db import CHINA_TZ, connect

# 自检自己的节奏（supervisor 用）；控制台每次请求都现算，不用这个值。
CHECK_INTERVAL_SECONDS = 300

# 同一个问题持续存在时，每隔这么久再提醒一次（避免每 5 分钟刷一条）
REMIND_SECONDS = 6 * 3600

# 各 worker 成功跑完一轮后写入的键（值为 `YYYY-MM-DDTHH:MM:SS+08:00`）
WECHAT_SUCCESS_KEY = "wechat_last_success_at"
SITE_SUCCESS_KEY = "hdusite_last_success_at"
ERKE_SUCCESS_KEY = "erke_last_success_at"

# 各渠道的「多久没成功就算不对劲」
WECHAT_MIN_STALE_MINUTES = 360      # 18 小时（默认周期 360 分钟 × 3）
SITE_MIN_STALE_SECONDS = 3 * 3600   # 3 小时（默认周期 30 分钟 × 3，但不要低于 3 小时）
ERKE_MIN_STALE_SECONDS = 2 * 3600   # 2 小时（默认周期 20 分钟 × 3，但 token 失效很快）

ERROR = "error"
WARNING = "warning"


@dataclass(frozen=True)
class Issue:
    """一条需要人看一眼的问题。`code` 稳定，用于去重和追踪。"""

    code: str
    channel: str
    severity: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


def format_when(value: datetime) -> str:
    return value.astimezone(CHINA_TZ).strftime("%Y-%m-%d %H:%M")


def _parse_iso(value: str | None) -> datetime | None:
    """解析库里的 ISO 时间；坏值返回 None（自检不能因为脏数据崩掉）。"""

    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=CHINA_TZ)
    return parsed


def _age(now: datetime, value: str | None) -> timedelta | None:
    parsed = _parse_iso(value)
    if parsed is None:
        return None
    return now - parsed


def _hours(age: timedelta) -> str:
    total = max(0, int(age.total_seconds()))
    if total < 3600:
        return f"{total // 60} 分钟"
    return f"{total / 3600:.1f} 小时"


def _read_meta(db_file) -> dict[str, str]:
    """读出 app_meta；库或表不存在时返回空（例如首次启动前）。"""

    conn = None
    try:
        conn = connect(db_file)
        rows = conn.execute("SELECT key, value FROM app_meta").fetchall()
        return {row["key"]: row["value"] for row in rows}
    except sqlite3.Error:
        return {}
    finally:
        if conn is not None:
            conn.close()


def _max_wechat_interval(db_file) -> int:
    """账号自定义周期里最大的那个（分钟）。

    微信每个号都能单独设周期（上限 10080 分钟）。只看全局默认值的话，
    给某个号设 1 天周期就会天天误报「太久没成功」——所以取两者较大者。
    """

    conn = None
    try:
        conn = connect(db_file)
        row = conn.execute(
            "SELECT MAX(sync_interval_minutes) AS value FROM account "
            "WHERE channel = 'wechat'"
        ).fetchone()
        return int(row["value"] or 0) if row is not None else 0
    except sqlite3.Error:
        return 0
    finally:
        if conn is not None:
            conn.close()


def _wechat_issues(
    meta: dict[str, str], now: datetime, interval_minutes: int
) -> list[Issue]:
    issues: list[Issue] = []

    # 门闩非 0 就是「不会抓」，和到期没到期无关：到期也要人工确认。
    try:
        until_epoch = int(meta.get("risk_pause_until", "0") or 0)
    except ValueError:
        until_epoch = 0

    if until_epoch:
        until = datetime.fromtimestamp(until_epoch, CHINA_TZ)
        issues.append(
            Issue(
                code="wechat_risk_paused",
                channel="wechat",
                severity=ERROR,
                message=(
                    f"风控门闩未解除（预计到 {format_when(until)}）。"
                    "到期不会自动恢复，微信在此期间完全不抓取；"
                    "若怀疑是会话问题，先到「抓取与登录」点「立即续期」；"
                    "确认上游恢复后再点「解除风控暂停」。"
                ),
            )
        )
    else:
        account_issue = (meta.get("account_issue") or "").strip()
        if account_issue:
            reason = {
                "auth_expired": "微信登录已失效，需要重新扫码",
                "risk_control": "上游返回风控/限频",
                "error": "上次抓取出错",
                "paused": "账号被标记为暂停",
            }.get(account_issue, account_issue)
            issues.append(
                Issue(
                    code="wechat_account_issue",
                    channel="wechat",
                    severity=ERROR,
                    message=f"微信账号异常：{reason}（account_issue={account_issue}）",
                )
            )

        # 门闩期间本来就不抓，不必再报「太久没成功」。
        age = _age(now, meta.get(WECHAT_SUCCESS_KEY))
        limit = timedelta(minutes=max(3 * interval_minutes, WECHAT_MIN_STALE_MINUTES))
        if age is not None and age > limit:
            issues.append(
                Issue(
                    code="wechat_stale",
                    channel="wechat",
                    severity=WARNING,
                    message=(
                        f"微信已经 {_hours(age)} 没有成功抓取一轮（阈值 "
                        f"{_hours(limit)}），检查 sync worker 是否卡住。"
                    ),
                )
            )

    return issues


def _site_issues(
    meta: dict[str, str], now: datetime, interval_seconds: int
) -> list[Issue]:
    age = _age(now, meta.get(SITE_SUCCESS_KEY))
    if age is None:
        return []
    limit = timedelta(seconds=max(3 * interval_seconds, SITE_MIN_STALE_SECONDS))
    if age <= limit:
        return []
    return [
        Issue(
            code="site_stale",
            channel="site",
            severity=WARNING,
            message=(
                f"官网已经 {_hours(age)} 没有成功抓取一轮（阈值 {_hours(limit)}），"
                "检查 hdusite worker 与上游可达性。"
            ),
        )
    ]


def _erke_issues(
    meta: dict[str, str], now: datetime, interval_seconds: int
) -> list[Issue]:
    issues: list[Issue] = []
    status = (meta.get("erke_last_status") or "").strip()
    message = (meta.get("erke_last_message") or "").strip()

    if status == "auth":
        issues.append(
            Issue(
                code="erke_auth",
                channel="erke",
                severity=ERROR,
                message=(
                    "二课 token 已失效（上游重定向到 CAS）。"
                    "去「设置 → 二课活动」粘贴新的 localStorage.token；"
                    "期间接口返回的是旧快照。"
                ),
            )
        )
    elif status == "no_token":
        issues.append(
            Issue(
                code="erke_no_token",
                channel="erke",
                severity=ERROR,
                message="二课还没有配置 token，这个渠道一直空转。",
            )
        )
    elif status == "error":
        issues.append(
            Issue(
                code="erke_error",
                channel="erke",
                severity=ERROR,
                message=f"二课同步失败：{message or '未知错误'}",
            )
        )
    elif status == "empty":
        issues.append(
            Issue(
                code="erke_empty",
                channel="erke",
                severity=WARNING,
                message=(
                    "二课上游返回 0 条活动，本轮没动库；"
                    "若连续两轮如此，人工核对一下上游。"
                ),
            )
        )

    age = _age(now, meta.get("erke_last_run_at"))
    limit = timedelta(seconds=max(3 * interval_seconds, ERKE_MIN_STALE_SECONDS))
    if age is not None and age > limit:
        issues.append(
            Issue(
                code="erke_stale",
                channel="erke",
                severity=WARNING,
                message=(
                    f"二课 worker 已经 {_hours(age)} 没有跑过一轮（阈值 "
                    f"{_hours(limit)}），检查进程是否卡住。"
                ),
            )
        )
    return issues


def collect_issues(config, *, now: datetime | None = None) -> list[Issue]:
    """算出当前所有该告警的问题（按严重程度排序）。"""

    now = now or datetime.now(CHINA_TZ)
    meta = _read_meta(config.paths.db_file)

    issues: list[Issue] = []

    interval_minutes = getattr(config.sync, "default_interval_minutes", 360) or 360
    interval_minutes = max(
        int(interval_minutes), _max_wechat_interval(config.paths.db_file)
    )
    issues += _wechat_issues(meta, now, interval_minutes)

    if getattr(config.hdusite, "enabled", True):
        issues += _site_issues(
            meta, now, int(getattr(config.hdusite, "interval_seconds", 1800) or 1800)
        )

    if getattr(config.erke, "enabled", True):
        issues += _erke_issues(
            meta, now, int(getattr(config.erke, "interval_seconds", 1200) or 1200)
        )

    issues.sort(key=lambda i: (i.severity != ERROR, i.channel, i.code))
    return issues


class IssueTracker:
    """把「每 5 分钟算一遍」变成「只在状态变化时喊一声」。

    - 新出现的问题 → 立刻喊；
    - 一直没好的问题 → 每 `remind_after` 秒再喊一次（默认 6 小时）；
    - 已经好的问题 → 喊一声「恢复」，然后忘掉。
    """

    def __init__(self, *, remind_after: float = REMIND_SECONDS) -> None:
        self.remind_after = remind_after
        self._active: dict[str, dict] = {}

    @property
    def active(self) -> dict[str, Issue]:
        return {code: rec["issue"] for code, rec in self._active.items()}

    def update(
        self, issues: list[Issue], *, now: float | None = None
    ) -> tuple[list[Issue], list[Issue], list[Issue]]:
        """返回 (新出现, 已恢复, 到点提醒)。"""

        now = time.time() if now is None else now
        incoming = {issue.code: issue for issue in issues}

        new: list[Issue] = []
        reminders: list[Issue] = []
        for code, issue in incoming.items():
            record = self._active.get(code)
            if record is None:
                self._active[code] = {"issue": issue, "logged": now}
                new.append(issue)
                continue
            record["issue"] = issue
            if now - record["logged"] >= self.remind_after:
                record["logged"] = now
                reminders.append(issue)

        resolved: list[Issue] = []
        for code in [c for c in self._active if c not in incoming]:
            resolved.append(self._active.pop(code)["issue"])

        return new, resolved, reminders
