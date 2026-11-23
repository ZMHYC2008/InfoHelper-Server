"""端到端验证 /v1/feed 和 /v1/sources。"""

import json
import urllib.request

KEY = "REPLACE_ME"
BASE = "http://127.0.0.1"

lines = []


def get(path):
    req = urllib.request.Request(
        BASE + path, headers={"X-API-Key": KEY}
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8"))


def w(s=""):
    lines.append(str(s))


# --- 全部渠道，第一页 ---
all_feed = get("/v1/feed?limit=8")
w(f"# /v1/feed?limit=8")
w(f"- count={all_feed['count']} total={all_feed['total']} has_more={all_feed['has_more']}")
w(f"- next_cursor={all_feed['next_cursor']}")
w("")
for it in all_feed["items"]:
    w(f"  [{it['channel']}] {it['published_at']}  {it['title'][:40]}")
    w(f"      {it['account_name']}")

# --- 只要官网 ---
w("")
w(f"# /v1/feed?channel=site&limit=8")
site_feed = get("/v1/feed?channel=site&limit=8")
w(f"- count={site_feed['count']} total={site_feed['total']}")
for it in site_feed["items"]:
    w(f"  {it['published_at']}  {it['title'][:44]}")
    w(f"      {it['account_name']}  summary={ (it['summary'] or '')[:40] }")

# --- 分页 ---
w("")
w("# 分页验证")
p1 = get("/v1/feed?channel=site&limit=5")
w(f"- 第 1 页 {p1['count']} 条, has_more={p1['has_more']}")
ids1 = {i["article_id"] for i in p1["items"]}
from urllib.parse import quote
p2 = get(f"/v1/feed?channel=site&limit=5&cursor={quote(p1['next_cursor'])}")
w(f"- 第 2 页 {p2['count']} 条, has_more={p2['has_more']}")
ids2 = {i["article_id"] for i in p2["items"]}
w(f"- 两页重叠 {len(ids1 & ids2)} 条（应为 0）")

# --- 单个来源 ---
w("")
w("# 单个来源")
one = get("/v1/feed?account=computer-12269&limit=5")
w(f"- computer-12269 count={one['count']} total={one['total']}")
for it in one["items"][:3]:
    w(f"  {it['published_at']}  {it['title'][:40]}")

# --- sources ---
w("")
w("# /v1/sources")
src = get("/v1/sources")
w(f"- 来源 {len(src['items'])} 个，学院 {len(src['colleges'])} 个")
for it in src["items"]:
    w(f"  {it['account_key']:16} {it['name'][:24]:24} articles={it['articles']}")
w("")
w("- 学院列表：")
for c in src["colleges"]:
    w(f"  {c}")

open("data/_e2e.md", "w", encoding="utf-8").write("\n".join(lines))
print("done")
