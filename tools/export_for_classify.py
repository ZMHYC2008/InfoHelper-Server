"""导出待分类的文章，按批次写成给子智能体读的文本。

产物：
  data/classify/batch-1.txt … batch-N.txt
  data/classify/index.json
"""

import json
import sqlite3
from pathlib import Path

DB = Path("data/info.db")
OUT = Path("data/classify")
OUT.mkdir(parents=True, exist_ok=True)

conn = sqlite3.connect(DB)
conn.row_factory = sqlite3.Row

rows = conn.execute(
    """
    SELECT a.id, a.title, a.summary, a.published_at,
           ac.channel, ac.account_key, ac.display_name
    FROM article a
    JOIN account ac ON ac.id = a.account_id
    ORDER BY ac.channel, a.published_at DESC
    """
).fetchall()

conn.close()

items = []
for r in rows:
    title = (r["title"] or "").strip()
    if not title:
        continue
    summary = (r["summary"] or "").strip()
    if len(summary) > 200:
        summary = summary[:200] + "…"
    items.append(
        {
            "id": r["id"],
            "channel": r["channel"],
            "account": r["account_key"],
            "source": r["display_name"],
            "date": (r["published_at"] or "")[:10],
            "title": title,
            "summary": summary,
        }
    )

# 分 4 批，按渠道交错，保证每批都有两种来源
BATCHES = 4
batches = [[] for _ in range(BATCHES)]
for i, it in enumerate(items):
    batches[i % BATCHES].append(it)

for bi, batch in enumerate(batches, start=1):
    lines = []
    for it in batch:
        lines.append(f"[{it['id']}] {it['date']} | {it['source']}")
        lines.append(f"  标题：{it['title']}")
        if it["summary"]:
            lines.append(f"  摘要：{it['summary']}")
        lines.append("")
    (OUT / f"batch-{bi}.txt").write_text("\n".join(lines), encoding="utf-8")

(OUT / "index.json").write_text(
    json.dumps(
        {
            "total": len(items),
            "batches": [
                {"file": f"batch-{i}.txt", "count": len(b)}
                for i, b in enumerate(batches, start=1)
            ],
        },
        ensure_ascii=False,
        indent=2,
    ),
    encoding="utf-8",
)

print(f"exported {len(items)} articles into {BATCHES} batches")
for i, b in enumerate(batches, start=1):
    print(f"  batch-{i}.txt: {len(b)} articles")
