"""验证正文文本提取的质量（修完断字 bug 之后）。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.hdusite import boda  # noqa: E402

URLS = [
    "https://jwc.hdu.edu.cn/2026/1116/c13475a302913/page.htm",
    "https://jwc.hdu.edu.cn/2026/1109/c13022a302754/page.htm",
    "https://www.hdu.edu.cn/2026/1116/c11821a302884/page.htm",
    "https://cbs.hdu.edu.cn/2026/0916/c2586a300376/page.htm",
    "https://hq.hdu.edu.cn/2026/1019/c12998a301645/page.htm",
]

lines = []
for u in URLS:
    st, html = boda.fetch_text(u)
    art = boda.extract_article(html, u)
    lines.append(f"## {u}")
    lines.append(f"- status={st} title={art.title!r}")
    lines.append(f"- text len={len(art.text)} images={art.images} attachments={len(art.attachments)}")
    lines.append(f"- 前 200 字: {art.text[:200]}")
    lines.append(f"- summary: {boda.make_summary(art.text)}")
    lines.append("")

Path("data/_extract_check.md").write_text("\n".join(lines), encoding="utf-8")
print("done")
