"""客户端联调用的测试数据面（`/v1/test/*`）。

## 它和真实渠道的区别

| | 微信 / 官网 / 二课 | 测试渠道 |
|---|---|---|
| 数据来源 | 抓取上游 | **人在控制台里填** |
| 出现位置 | `/v1/accounts`、`/v1/posts`、`/v1/feed` | **只在 `/v1/test/*`** |
| 正文 | 不落库 | **落库（Markdown 原文）** |
| 删除 | 只会自然过期（二课） | **随时硬删，用来重放同一场录制** |

测试渠道刻意**不**接入现有视图：不加 `account` 行、不改 `/v1/posts` 的
`stats`、不参与 `/v1/feed` 聚合。客户端只有在打开测试模式时才会访问它。

## 为什么是「发布即生效」

20 秒是**客户端**的轮询节奏，和服务端无关。服务端只保证一件事：
控制台点「发布」之后，下一次 `GET /v1/test/posts` 立刻就能读到这条。
所以这里没有任何后台生成器、没有定时任务。

## 为什么用自增 `seq` 当 id

`test:<seq>` 单调递增，**删除后不复用**——重发一定是新 id。这样客户端不会
把「重发的同一篇」当成同一条去重掉，录制失败后删掉重来才有意义。

## 正文

Markdown 原文，接口以 `text/markdown; charset=utf-8` 下发，客户端自己渲染。
这是项目里**唯一一处「正文落库」**，所以单独一张表、和 `article` 无关。
"""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime

from app.db import CHINA_TZ, now_iso

# 测试数据上限：超了删最旧的。发布是手动的，200 条足够反复录制。
MAX_ARTICLES = 200

SOURCE_KEY = "test"

# Markdown 里不该出现在摘要里的标记
_MD_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_MD_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_MD_EMPHASIS = re.compile(r"(\*\*|__|\*|_|`|~~)")
_MD_PREFIX = re.compile(r"^\s{0,3}(#{1,6}\s+|[-*+]\s+|\d+[.)]\s+|>\s?)")


def test_key(seq: int) -> str:
    return f"{SOURCE_KEY}:{int(seq)}"


def parse_key(value: str) -> int | None:
    """`test:7` → 7；格式不对返回 None（路由里当 404 处理）。"""

    prefix, _, raw = (value or "").strip().partition(":")
    if prefix != SOURCE_KEY or not raw.isdigit():
        return None
    return int(raw)


def normalize_published_at(value: str | None) -> str:
    """把控制台给的发布时间统一成 `...+08:00`；空值用当前时间。

    控制台 `<input type="datetime-local">` 给的是 `2026-11-29T13:30`（没有时区），
    这里按北京时间补上；带时区的原样保留。
    """

    text = (value or "").strip()
    if not text:
        return now_iso()
    text = text.replace(" ", "T")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return now_iso()
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=CHINA_TZ)
    return parsed.astimezone(CHINA_TZ).isoformat(timespec="seconds")


def _plain(text: str) -> str:
    text = _MD_IMAGE.sub("", text)
    text = _MD_LINK.sub(r"\1", text)
    text = _MD_EMPHASIS.sub("", text)
    return text.strip()


def make_summary(body_md: str, limit: int = 80) -> str:
    """从 Markdown 正文里取第一段纯文本当摘要。

    跳过标题行（`# ...`）和第一段之前的空行；列表/引用/强调符号都去掉；
    遇到空行就收尾。截断时按字符数算（中文一个字算一个）。
    """

    first = ""
    for raw_line in (body_md or "").splitlines():
        line = raw_line.strip()
        if not line:
            if first:
                break
            continue
        if re.match(r"^#{1,6}\s", line):
            continue
        line = _MD_PREFIX.sub("", line)
        line = _plain(line)
        if not line:
            continue
        first = f"{first} {line}".strip() if first else line
    if not first:
        return ""
    if len(first) <= limit:
        return first
    return first[:limit] + "…"


def payload(row: sqlite3.Row) -> dict:
    key = test_key(row["seq"])
    return {
        "id": key,
        "seq": int(row["seq"]),
        "source_key": SOURCE_KEY,
        "kind": "article",
        "title": row["title"],
        "summary": row["summary"],
        "body_suffix": f"/v1/test/body/{key}",
        "published_at": row["published_at"],
    }


def publish(
    conn: sqlite3.Connection,
    *,
    title: str,
    body_md: str,
    summary: str | None = None,
    published_at: str | None = None,
) -> dict:
    """发布一条测试文章，返回它的对外字段。

    `title` / `body_md` 去空白后都不能为空；`summary` 留空就从正文自动截。
    """

    title = (title or "").strip()
    body_md = (body_md or "").strip()
    if not title:
        raise ValueError("标题不能为空")
    if not body_md:
        raise ValueError("正文不能为空")

    clean_summary = (summary or "").strip() or make_summary(body_md)
    when = normalize_published_at(published_at)

    cursor = conn.execute(
        "INSERT INTO test_article (title, summary, body_md, published_at, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (title, clean_summary, body_md, when, now_iso()),
    )
    seq = int(cursor.lastrowid or 0)

    # 上限：只留最新的 MAX_ARTICLES 条
    conn.execute(
        "DELETE FROM test_article WHERE seq NOT IN ("
        "  SELECT seq FROM test_article ORDER BY seq DESC LIMIT ?"
        ")",
        (MAX_ARTICLES,),
    )
    conn.commit()

    row = conn.execute("SELECT * FROM test_article WHERE seq = ?", (seq,)).fetchone()
    return payload(row)


def list_articles(conn: sqlite3.Connection, limit: int = MAX_ARTICLES) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM test_article ORDER BY published_at DESC, seq DESC LIMIT ?",
        (max(1, min(int(limit), MAX_ARTICLES)),),
    ).fetchall()
    return [payload(row) for row in rows]


def get_row(conn: sqlite3.Connection, key: str) -> sqlite3.Row | None:
    seq = parse_key(key)
    if seq is None:
        return None
    return conn.execute("SELECT * FROM test_article WHERE seq = ?", (seq,)).fetchone()


def body_text(conn: sqlite3.Connection, key: str) -> str | None:
    row = get_row(conn, key)
    return None if row is None else row["body_md"]


def delete_article(conn: sqlite3.Connection, key: str) -> bool:
    seq = parse_key(key)
    if seq is None:
        return False
    cursor = conn.execute("DELETE FROM test_article WHERE seq = ?", (seq,))
    conn.commit()
    return cursor.rowcount > 0


def clear_all(conn: sqlite3.Connection) -> int:
    cursor = conn.execute("DELETE FROM test_article")
    conn.commit()
    return cursor.rowcount
