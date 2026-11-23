"""封面图匹配率调查：为什么 56 篇只有 7 篇有封面？"""

import re

import httpx

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

URLS = [
    "https://jwc.hdu.edu.cn/2026/1118/c13022a302999/page.htm",  # 无封面
    "https://jwc.hdu.edu.cn/2026/1117/c13022a302956/page.htm",  # 无封面
    "https://jwc.hdu.edu.cn/2026/1116/c13475a302913/page.htm",  # 有封面
    "https://jwc.hdu.edu.cn/2026/1109/c13022a302754/page.htm",  # 无封面
]

lines = []
for u in URLS:
    with httpx.Client(headers={"User-Agent": UA}, timeout=20,
                      follow_redirects=True, verify=False) as c:
        r = c.get(u)
    html = r.content.decode("utf-8", "replace")
    lines.append(f"## {u}  ({r.status_code}, {len(html)} chars)")
    imgs = re.findall(r"""<img\b[^>]*>""", html, re.I)
    lines.append(f"- 全文 img 标签 {len(imgs)} 个")
    for im in imgs:
        src = re.search(r"""src=["']([^"']+)["']""", im, re.I)
        lines.append(f"    {src.group(1) if src else '(no src)'}")
    # 正文区内的 img
    idx = html.find("wp_articlecontent")
    if idx > 0:
        seg = html[idx : idx + 40000]
        arts = re.findall(r"""<img\b[^>]*src=["']([^"']+)["']""", seg, re.I)
        lines.append(f"- 正文区 img {len(arts)} 个: {arts[:4]}")
    # og:image
    og = re.search(r'property=["\']og:image["\'][^>]*content=["\']([^"\']+)', html)
    if og:
        lines.append(f"- og:image = {og.group(1)}")
    lines.append("")

open("data/_cover_check.md", "w", encoding="utf-8").write("\n".join(lines))
print("done")
