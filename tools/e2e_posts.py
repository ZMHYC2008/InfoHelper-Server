"""端到端验证 /v1/posts。"""

import json
import urllib.parse
import urllib.request

KEY = "REPLACE_ME"
BASE = "http://127.0.0.1"

lines = []


def get(path):
    req = urllib.request.Request(BASE + path, headers={"X-API-Key": KEY})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8"))


def w(s=""):
    lines.append(str(s))


# --- 默认动态流 ---
p = get("/v1/posts?limit=8")
w("# /v1/posts?limit=8")
w(f"- count={p['count']} has_more={p['has_more']}")
w(f"- stats: {p['stats']}")
w("")
for it in p["items"]:
    s = it["sender"]
    a = it["annotation"]
    cat = a["category_label"] if a else "未标注"
    note = (a["note"] or "") if a else ""
    w(f"  [{cat}] {s['name']}（{s['kind']}）")
    w(f"    {it['title'][:48]}")
    if a and a["deadline"]:
        w(f"    deadline={a['deadline']}  audience={a['audience_label']}  "
          f"值得看={a['worth_attention']}")
    if note:
        w(f"    AI: {note[:70]}")
    w("")

# --- 只看要办 ---
w("# /v1/posts?category=must_do,must_know")
act = get("/v1/posts?category=must_do,must_know&limit=10")
w(f"- count={act['count']}")
for it in act["items"]:
    a = it["annotation"]
    w(f"  [{a['category_label']}] {it['title'][:44]}")
    if a["deadline"]:
        w(f"      deadline={a['deadline']}")

# --- 分页 ---
w("")
w("# 分页")
p1 = get("/v1/posts?limit=5")
ids1 = {i["id"] for i in p1["items"]}
p2 = get("/v1/posts?limit=5&cursor=" + urllib.parse.quote(p1["next_cursor"]))
ids2 = {i["id"] for i in p2["items"]}
w(f"- 第 1 页 {len(ids1)} 条，第 2 页 {len(ids2)} 条，重叠 {len(ids1 & ids2)}")

# --- 单条详情 ---
w("")
w("# 单条详情（含正文）")
first = p["items"][0]
detail = get("/v1/posts/" + first["id"])
post = detail["post"]
w(f"- id={post['id']} title={post['title'][:40]}")
body = post.get("body") or ""
w(f"- 正文长度 {len(body)}")
w(f"- 正文开头: {body[:150]}")

# --- 数据来源 ---
w("")
w("# 按发送人统计")
for ch in ("wechat", "site"):
    r = get(f"/v1/posts?channel={ch}&limit=1")
    w(f"- {ch}: stats={r['stats']}")

open("data/_posts_e2e.md", "w", encoding="utf-8").write("\n".join(lines))
print("done")
