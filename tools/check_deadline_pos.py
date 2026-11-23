"""调查：截止日期在正文里的位置分布。

AI 只能看到 160 字摘要，如果截止日期在 300 字之后，AI 就抓不到。
这个脚本量化问题有多严重。
"""

import re
import sqlite3

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.hdusite import boda  # noqa: E402

conn = sqlite3.connect("data/info.db")
conn.row_factory = sqlite3.Row

rows = conn.execute(
    """
    SELECT a.id, a.title, a.url, a.summary
    FROM article a
    LEFT JOIN annotation an ON an.article_id = a.id
    WHERE an.article_id IS NULL
      AND a.url IS NOT NULL
      AND a.summary IS NOT NULL
    ORDER BY a.id DESC
    LIMIT 25
    """
).fetchall()

DATE_RE = re.compile(r"(\d{4})[-/年.](\d{1,2})[-/月.](\d{1,2})")
MONTH_DAY = re.compile(r"(\d{1,2})月(\d{1,2})日")

lines = ["# 截止日期在正文里的位置", ""]
lines.append("| 文章 | 摘要有日期 | 正文有日期 | 首次出现在第几字 | 位置 |")
lines.append("|---|---|---|---|---|")

summary_hit = 0
body_hit = 0
late_hit = 0
checked = 0

for r in rows:
    title = (r["title"] or "")[:30]
    summary = r["summary"] or ""

    has_summary_date = bool(DATE_RE.search(summary) or MONTH_DAY.search(summary))

    try:
        status, html = boda.fetch_text(r["url"])
        if status != 200:
            continue
        art = boda.extract_article(html, r["url"])
        body = art.text
    except Exception:  # noqa: BLE001
        continue

    checked += 1
    if has_summary_date:
        summary_hit += 1

    m = DATE_RE.search(body) or MONTH_DAY.search(body)
    has_body_date = m is not None
    if has_body_date:
        body_hit += 1
        pos = m.start()
        if pos > 160:
            late_hit += 1
        where = "摘要内" if pos <= 160 else f"第 {pos} 字"
        lines.append(
            f"| {title} | {'Y' if has_summary_date else '-'} | "
            f"{'Y' if has_body_date else '-'} | {pos} | {where} |"
        )
    else:
        lines.append(f"| {title} | {'Y' if has_summary_date else '-'} | - | - | |")

lines.append("")
lines.append(f"- 检查 {checked} 篇")
lines.append(f"- 摘要里有日期：{summary_hit} 篇")
lines.append(f"- 正文里有日期：{body_hit} 篇")
lines.append(f"- **日期在 160 字之后（AI 看不到）：{late_hit} 篇**")

Path("data/_deadline_pos.md").write_text("\n".join(lines), encoding="utf-8")
print(f"checked={checked} summary={summary_hit} body={body_hit} late={late_hit}")
