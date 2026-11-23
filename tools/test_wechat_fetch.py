"""实测微信正文抓取：长链 + 浏览器 UA，各种组合。"""

import httpx

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# 从库里取两条真实 URL
import sqlite3

conn = sqlite3.connect("data/info.db")
conn.row_factory = sqlite3.Row
rows = conn.execute(
    "SELECT url FROM article WHERE url LIKE '%mp.weixin.qq.com%' "
    "AND url IS NOT NULL LIMIT 3"
).fetchall()
conn.close()

urls = [r["url"] for r in rows]

lines = []


def w(s=""):
    lines.append(str(s))


for url in urls:
    w(f"# {url[:130]}")
    w(f"  长度 {len(url)}")

    combos = [
        ("仅UA", {"User-Agent": UA}),
        ("UA+Referer", {"User-Agent": UA, "Referer": "https://mp.weixin.qq.com/"}),
        (
            "完整浏览器头",
            {
                "User-Agent": UA,
                "Referer": "https://mp.weixin.qq.com/",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "zh-CN,zh;q=0.9",
                "Accept-Encoding": "gzip, deflate",
            },
        ),
    ]

    for label, headers in combos:
        try:
            with httpx.Client(
                headers=headers, timeout=25, follow_redirects=True, verify=False
            ) as c:
                r = c.get(url)
            html = r.content.decode("utf-8", "replace")
            has_content = "js_content" in html
            has_challenge = any(
                k in html
                for k in ("当前环境异常", "完成验证后", "访问过于频繁", "操作频繁")
            )
            w(
                f"  {label:12} status={r.status_code} len={len(html):8} "
                f"js_content={'Y' if has_content else 'N'} "
                f"challenge={'Y' if has_challenge else 'N'} "
                f"final={str(r.url)[:60]}"
            )
        except Exception as exc:  # noqa: BLE001
            w(f"  {label:12} ERROR {type(exc).__name__}: {exc}")
    w("")

open("data/_wechat_fetch.md", "w", encoding="utf-8").write("\n".join(lines))
print("done", len(urls))
