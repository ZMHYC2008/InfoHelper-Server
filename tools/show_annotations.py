"""查看标注结果与记忆。"""

import sqlite3

conn = sqlite3.connect("data/info.db")
conn.row_factory = sqlite3.Row

lines = []

rows = conn.execute(
    """
    SELECT a.title, a.summary, an.category, an.deadline, an.audience,
           an.interests, an.worth_attention, an.note, ac.display_name
    FROM annotation an
    JOIN article a ON a.id = an.article_id
    JOIN account ac ON ac.id = a.account_id
    ORDER BY an.article_id DESC
    """
).fetchall()

lines.append(f"# 标注结果（{len(rows)} 篇）\n")
for r in rows:
    lines.append(f"## [{r['category']}] {r['title'][:50]}")
    lines.append(f"- 来源：{r['display_name']}")
    lines.append(f"- deadline：{r['deadline']}")
    lines.append(f"- audience：{r['audience']}  interests：{r['interests']}")
    lines.append(f"- 值得打断：{bool(r['worth_attention'])}")
    lines.append(f"- **批注**：{r['note']}")
    lines.append(f"- 摘要：{(r['summary'] or '')[:120]}")
    lines.append("")

lines.append("\n# AI 的记忆\n")
for r in conn.execute(
    "SELECT kind, key, value, weight, source FROM memory ORDER BY weight DESC"
):
    tag = "用户说" if r["source"] == "user" else "AI 推测"
    lines.append(f"- [{r['weight']:.2f}] {r['kind']}/{r['key']} = {r['value']}（{tag}）")

open("data/_annotations.md", "w", encoding="utf-8").write("\n".join(lines))
print("done")
