"""二课活动的入库与查询。

## 只有一张表，只有一批数据

`activity` 存的就是「当前还没结束的活动」。每次同步成功，本轮看到的
集合就是全集：轮次里有的插入/更新，轮次里没有的**直接删**。

这也是为什么客户端拿到的响应就是全集，按 `activity_key` 自己比对就行——
服务端不需要版本号、墓碑、游标，删除语义天然成立。

## 哪些字段入库

上游返回 60 多个字段，其中**个人隐私**（`adminId` / `adminPhone` /
`person` / `personPhone` / `createdBy` / `auditor1..3`）不单独成列，
但整条原始对象都会存进 `raw_json` —— 「尽量存完整」和「不落个人数据到
对外接口」是两件事，前者靠 raw_json，后者靠 payload 白名单。

## 时间

上游是 `YYYY-MM-DD HH:MM:SS`（无时区，北京时间）。统一转成带 `+08:00`
的 ISO8601 再存、再输出，避免客户端还要猜时区。
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta

CHINA_TZ = timezone(timedelta(hours=8))

SOURCE = "erke"

STATUS_LABELS = {
    8: "报名中",
    9: "即将开始",
    10: "签到中",
    11: "待签退",
    12: "签退中",
}

# 1 思想引领 / 2 创新创业 / 3 美育 / 4 体育 / 5 公益 / 6 劳动教育 / 7 其他
CONTENT_LABELS = {
    "1": "思想引领",
    "2": "创新创业",
    "3": "美育",
    "4": "体育",
    "5": "公益",
    "6": "劳动教育",
    "7": "其他",
    "10": "培训会",
}

# 1 讲座 / 2 晚会 / 3 竞赛 / 4 宣传 / 5 服务
TYPE_LABELS = {
    "1": "讲座",
    "2": "晚会",
    "3": "竞赛",
    "4": "宣传",
    "5": "服务",
}

# 列表里给的摘要长度。详情接口给全文。
SUMMARY_LIMIT = 140


@dataclass
class SnapshotStats:
    fetched: int = 0
    added: int = 0
    updated: int = 0
    removed: int = 0
    kept: int = 0

    def summary(self) -> str:
        return (
            f"fetched={self.fetched} added={self.added} "
            f"updated={self.updated} removed={self.removed} kept={self.kept}"
        )


def activity_key(raw_id: str) -> str:
    """稳定的活动身份：`erke:<activityId>`。

    加前缀是因为 `activity` 表将来可能接第二个活动源，而 `activityId`
    是 19 位 nanoid（`DzNF3dQpKkpir1VeACe`），没有含义、也不保证跨源唯一。
    """

    return f"{SOURCE}:{raw_id.strip()}"


def norm_time(value: object) -> str | None:
    """`2026-11-24 18:00:00` → `2026-11-24T18:00:00+08:00`。"""

    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            parsed = datetime.strptime(text, fmt).replace(tzinfo=CHINA_TZ)
        except ValueError:
            continue
        return parsed.isoformat(timespec="seconds")
    return text


def make_summary(body: str | None, limit: int = SUMMARY_LIMIT) -> str | None:
    """活动介绍截成一段纯文本。

    上游 `txt` 里带换行，客户端列表卡片放不下；把空白压平成空格再截断，
    比在客户端截更省流量（列表接口不返回全文）。
    """

    if not body:
        return None
    text = " ".join(str(body).split())
    if not text:
        return None
    return text[:limit]


def clean(value: object) -> str | None:
    """空串、None、纯空白统一成 None。"""

    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _to_int(value: object) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def row_from_raw(raw: dict, now: str) -> dict:
    """上游对象 → 表的列。"""

    body = clean(raw.get("txt"))
    status_code = _to_int(raw.get("activityStatus")) or 0

    return {
        "activity_key": activity_key(str(raw.get("activityId") or "")),
        "source": SOURCE,
        "name": clean(raw.get("activityName")) or "(无标题)",
        "status_code": status_code,
        "content_code": clean(raw.get("activityContent")),
        "type_code": clean(raw.get("activityType")),
        "host_name": clean(raw.get("hostName")),
        "position": clean(raw.get("position")),
        "cover_url": clean(raw.get("postId")),
        "summary": make_summary(body),
        "body": body,
        "start_at": norm_time(raw.get("activityStartTime")),
        "end_at": norm_time(raw.get("activityEndTime")),
        "apply_end_at": norm_time(raw.get("applyEndTime")),
        "quota": _to_int(raw.get("applyCount")),
        "enrolled": _to_int(raw.get("totalCount")),
        "created_at": norm_time(raw.get("createdTime")),
        "updated_at": norm_time(raw.get("updateTime")),
        "first_seen_at": now,
        "last_seen_at": now,
        "raw_json": json.dumps(raw, ensure_ascii=False, sort_keys=True),
    }


_COLUMNS = (
    "activity_key, source, name, status_code, content_code, type_code, "
    "host_name, position, cover_url, summary, body, start_at, end_at, "
    "apply_end_at, quota, enrolled, created_at, updated_at, "
    "first_seen_at, last_seen_at, raw_json"
)


def upsert_snapshot(
    conn: sqlite3.Connection,
    rows: list[dict],
    now: str,
    *,
    allow_delete: bool = True,
) -> SnapshotStats:
    """把一轮抓取结果落库：有则更新、无则插入、本轮没出现则删除。

    ## `allow_delete=False` 是安全阀

    「本轮没出现」有两种完全不同的原因：

    - 活动真的结束了 → 该删；
    - 这一轮抓到的根本不完整（WAF 拦了一半、接口异常）→ **不能删**。

    调用方用 `allow_delete` 区分这两者。这是唯一一处能让「一次失败」
    变成「清空整库 + 客户端跟着清空」的地方，所以宁可保守。
    """

    stats = SnapshotStats(fetched=len(rows))
    incoming: dict[str, dict] = {}

    for raw in rows:
        mapped = row_from_raw(raw, now)
        if not mapped["activity_key"].startswith(f"{SOURCE}:"):
            continue
        incoming[mapped["activity_key"]] = mapped

    existing = {
        row["activity_key"]: row["raw_json"]
        for row in conn.execute("SELECT activity_key, raw_json FROM activity")
    }

    for key, mapped in incoming.items():
        old_raw = existing.get(key)
        if old_raw is None:
            columns = list(mapped.keys())
            conn.execute(
                f"INSERT INTO activity ({', '.join(columns)}) "
                f"VALUES ({', '.join('?' for _ in columns)})",
                [mapped[c] for c in columns],
            )
            stats.added += 1
            continue

        if old_raw == mapped["raw_json"]:
            # 内容没变：只推进 last_seen_at，避免无谓的整行重写
            conn.execute(
                "UPDATE activity SET last_seen_at = ? WHERE activity_key = ?",
                (now, key),
            )
            stats.kept += 1
            continue

        mapped["first_seen_at"] = None  # 保留原值
        assignments = ", ".join(
            f"{c} = ?" for c in mapped if c != "first_seen_at"
        )
        params = [v for c, v in mapped.items() if c != "first_seen_at"]
        conn.execute(
            f"UPDATE activity SET {assignments} WHERE activity_key = ?",
            [*params, key],
        )
        stats.updated += 1

    missing = [k for k in existing if k not in incoming]
    if missing and allow_delete:
        conn.executemany(
            "DELETE FROM activity WHERE activity_key = ?",
            [(k,) for k in missing],
        )
        stats.removed = len(missing)

    conn.commit()
    return stats


def count_activities(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COUNT(*) AS n FROM activity").fetchone()
    return int(row["n"])


def load_activities(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """当前有效活动，按上游创建时间倒序（新的在前）。"""

    return conn.execute(
        "SELECT * FROM activity "
        "ORDER BY COALESCE(created_at, first_seen_at) DESC, activity_key"
    ).fetchall()


def get_activity(conn: sqlite3.Connection, key: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM activity WHERE activity_key = ?", (key,)
    ).fetchone()
