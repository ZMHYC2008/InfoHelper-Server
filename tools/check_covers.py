"""检查已入库的 7 个封面是什么图（是否是装饰 icon）。"""

import sqlite3

c = sqlite3.connect("data/info.db")
c.row_factory = sqlite3.Row
rows = c.execute(
    "SELECT ar.title, ar.cover_url FROM article ar "
    "JOIN account a ON a.id = ar.account_id "
    "WHERE a.channel = 'site' AND ar.cover_url IS NOT NULL"
).fetchall()

lines = [f"共 {len(rows)} 篇有封面", ""]
for r in rows:
    lines.append(f"- {r['cover_url']}")
    lines.append(f"  {r['title'][:50]}")
open("data/_covers.md", "w", encoding="utf-8").write("\n".join(lines))
print(len(rows))
