"""博达 Webplus 站点适配器。

## 这一层解决什么

学校官网（含 19 个学院站）全部是**博达 Webplus** CMS，结构高度统一：

```text
列表页  /13022/list.htm  →  /13022/list2.htm  →  list3.htm …
文章页  /2026/1119/c13022a303037/page.htm
正文    <div class='wp_articlecontent'>
```

所以**不需要为每个站点写解析器**，只需要一张"栏目表"（见 `site_sources.py`）
加上这里的通用解析。

## 实测依据（2026-11-22）

- 12 个站点 × 各 1 篇正文页，`wp_articlecontent` 命中 **12/12**
- 94 篇正文页抽样：正常可读 **87%**，跳统一身份认证 7%（集中在 grs/13488），
  纯附件 2%，空 3%
- 无反爬：连续 20 次请求全是 200；空 UA / curl UA / 浏览器 UA 结果一致
- 全部 UTF-8；HTTP header 的 `Content-Type` **不带 charset**，只能靠 meta 判断

## 三个坑（都踩过）

1. **`class='wp_articlecontent'` 用单引号**。只匹配双引号会 100% 漏掉，
   表现为"所有正文都为空"。
2. **`list999.htm` 返回 200 而不是 404**。不能靠状态码判断末页，
   要么读分页条里的末页号，要么用"本页没有条目"判断。
3. **有的栏目是单篇文章页，不是列表页**（数学学院 `/3041`）。
   那种页面的内容是 `wp_column_article`，不是一列 `<a .../page.htm>`。
   这类栏目在来源表里直接排除。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin

import httpx

CHINA_TZ = timezone(timedelta(hours=8))

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# 博达正文容器。注意单引号——这是最容易漏的一处。
ARTICLE_MARKER = "wp_articlecontent"

# 列表条目：<a href=".../page.htm">标题</a>，日期在附近的文本里
ITEM_RE = re.compile(
    r"""<a\b[^>]*href=["']([^"']*/page\.htm)["'][^>]*>(.*?)</a>""",
    re.S | re.I,
)

DATE_RE = re.compile(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})")

# 文章 URL 里编码的日期：/2026/1119/c13022a303037/page.htm
URL_DATE_RE = re.compile(r"/(\d{4})/(\d{2})(\d{2})/")

TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"[\s\u3000]+")

# 行内标签：这些**不产生空格**。
#
# 为什么必须区分：博达的正文编辑器给每个字都包一层 `<span style=...>`，
# 写成 `2026年` 时可能是 `<span>20</span><span>2</span><span>6</span>年`。
# 如果一律把标签换成空格，就会得到 `20 2 6 年` —— 这是实测踩到的真 bug，
# 摘要里全是"20 2 6 年 下 半年"这种断字。
#
# 块级标签（p / div / br / li）仍然换成空格，因为它们确实表示分隔。
INLINE_TAGS = (
    "span",
    "strong",
    "b",
    "em",
    "i",
    "u",
    "font",
    "a",
    "sub",
    "sup",
    "small",
    "mark",
)
INLINE_RE = re.compile(
    r"</?(?:" + "|".join(INLINE_TAGS) + r")\b[^>]*>", re.I
)
BR_RE = re.compile(r"<br\s*/?>", re.I)

# 分页条里的末页号
PAGE_NO_RE = re.compile(r"""href=["'][^"']*list(\d+)\.htm["']""")

# 列表页把长标题截断成 `...` / `…`（实测 www.hdu.edu.cn 的模板会这样）。
ELLIPSIS_SUFFIXES = ("...", "…")

# 正文里要跳过的东西（不是内容）
STRIP_RE = re.compile(
    r"<(script|style)\b[^>]*>.*?</\1>",
    re.S | re.I,
)


@dataclass(frozen=True)
class SiteItem:
    """列表页里的一条。"""

    title: str
    url: str
    published_at: str | None  # ISO 8601，+08:00；解析不出来时为 None


@dataclass
class ArticleText:
    """正文页的提取结果。"""

    title: str | None
    text: str
    images: int
    attachments: list[str]


def text_of(html: str) -> str:
    """标签剥掉、实体解开、空白压平。

    ## 为什么不能直接把所有标签换成空格

    博达的编辑器会把 `2026年` 拆成 `<span>20</span><span>2</span><span>6</span>年`。
    一律替换成空格就会得到 `20 2 6 年`（实测踩过）。

    所以分三步：

    1. 行内标签（span/strong/a…）**直接删掉，不留空格**
    2. `<br>` 换成**段落分隔符**（不是普通空格，见下）
    3. 其余块级标签换成**段落分隔符**

    ## 段落分隔符

    汉字之间的空格会被 [_squeeze_cjk_spaces] 删掉（"通 知" → "通知"），
    但 `<br>` 和 `<p>` 表示的是**换行/分段**，那个分隔必须留下。

    所以块级边界先打成 `\x00`，压完空白再还原成一个空格。
    """
    t = INLINE_RE.sub("", html)
    # 块级边界打标记：先 <br>，再其余标签
    t = BR_RE.sub(BLOCK_MARK, t)
    t = TAG_RE.sub(BLOCK_MARK, t)

    for a, b in (
        ("&nbsp;", " "),
        ("&amp;", "&"),
        ("&lt;", "<"),
        ("&gt;", ">"),
        ("&quot;", '"'),
        ("&#39;", "'"),
        ("&ldquo;", "“"),
        ("&rdquo;", "”"),
        ("&mdash;", "—"),
        ("&hellip;", "…"),
        ("&#160;", " "),
    ):
        t = t.replace(a, b)

    # 同一段落内部：压平普通空白
    t = WS_RE.sub(" ", t)
    # 删除汉字之间的普通空格
    t = _squeeze_cjk_spaces(t)
    # 段落标记还原成空格，并压掉多余
    t = t.replace(BLOCK_MARK, " ")
    return WS_RE.sub(" ", t).strip()


# 块级边界占位符。用 \x00 是因为它不会出现在正常 HTML 文本里。
BLOCK_MARK = "\x00"


CJK = r"\u4e00-\u9fff\u3000-\u303f\uff00-\uffef"


def _squeeze_cjk_spaces(text: str) -> str:
    """去掉两个中日韩字符之间多余的空格。

    只处理**两侧都是汉字**的情况，不动英文和数字。
    数字被拆（`20 2 6 年`）由 [INLINE_RE] 那一步解决 —— 那是根因。
    """
    return re.sub(rf"(?<=[{CJK}]) +(?=[{CJK}])", "", text)


def fetch_text(url: str, timeout: float = 20.0) -> tuple[int, str]:
    """取页面，按 UTF-8 → GB18030 顺序解码。

    博达站点实测全是 UTF-8，但 header 不带 charset，
    所以这里**不信任 header**，直接按内容试解码。
    """
    with httpx.Client(
        headers={"User-Agent": USER_AGENT},
        timeout=timeout,
        follow_redirects=True,
        verify=False,
    ) as client:
        resp = client.get(url)
    body = resp.content
    for enc in ("utf-8", "gb18030"):
        try:
            return resp.status_code, body.decode(enc)
        except UnicodeDecodeError:
            continue
    return resp.status_code, body.decode("utf-8", "replace")


def _strip_ellipsis(text: str) -> str:
    for suffix in ELLIPSIS_SUFFIXES:
        if text.endswith(suffix):
            return text[: -len(suffix)]
    return text


def _pick_title(visible: str, attr: str) -> str:
    """在「可见文本」和 `title` 属性之间挑更完整的那个标题。

    ## 为什么需要这个

    有的博达模板（实测 `www.hdu.edu.cn`）把长标题截断成
    `...专场演...`，完整标题只存在 `title` 属性里。

    ## 为什么不能简单比长度

    可见文本带 `...` 时，省略号**本身也算 3 个字符**，于是
    「36 字的截断标题」会比「34 字的完整标题」还长，按长度比就选错了。
    所以要先去掉省略号再比。
    """

    if not attr:
        return visible
    if not visible:
        return attr
    if visible.endswith(ELLIPSIS_SUFFIXES) and len(attr) > len(
        _strip_ellipsis(visible)
    ):
        return attr
    return visible


def parse_list(html: str, base_url: str, limit: int = 60) -> list[SiteItem]:
    """解析列表页。

    ## 日期从哪来

    优先用**文章 URL 里编码的日期**（`/2026/1119/`），因为它一定存在且格式固定；
    实测 30 篇里 28 篇与正文的"发布时间"一致（不一致的 2 篇是编辑改过）。

    URL 里没有日期时，退回"锚点标签之后 400 字符内找日期"。

    这样做的原因：博达的模板有几十种，日期和标题的相对位置各站不同，
    但 URL 格式是 CMS 生成的，全站一致。

    ## 去重时序：必须先确认标题再记 URL

    有的模板（实测 `www.hdu.edu.cn/tzgg`）会给**同一条通知**放 3 个 `<a>`：

    ```html
    <a href=".../c11821a303020/page.htm" style="background:url(封面图)"></a>
    <a href=".../c11821a303020/page.htm" title="完整标题">完整标...</a>
    <a href=".../c11821a303020/page.htm" title="完整标题">摘要前 60 字…</a>
    ```

    第一个是封面图锚点，**没有文字**。如果先 `seen.add(url)` 再判断标题为空，
    这个空锚点就会抢占 URL，后面两个真正带标题的锚点全被当成"重复"丢掉。

    实测后果：`hdu-news`（学校办公室）页面有 13 篇通知，却只解析出 3 条
    页脚的导航链接（"领导信箱/微信公众号/省国防科工办"）。

    所以顺序必须是：**取标题 → 标题为空则跳过 → 才记录 URL**。

    同 URL 重复出现时保留**第一个带标题的**锚点（顺序不变），
    标题则用 [`_pick_title`] 在可见文本和 `title` 属性之间取更完整的。
    """

    out: list[SiteItem] = []
    seen: set[str] = set()

    for m in ITEM_RE.finditer(html):
        href = m.group(1)
        url = urljoin(base_url, href)
        if url in seen:
            continue

        visible = text_of(m.group(2))
        attr_match = re.search(r'title=["\']([^"\']+)["\']', m.group(0))
        attr = text_of(attr_match.group(1)) if attr_match else ""

        # 标题有时只在 title 属性里（锚点本身是封面图，没有文字）
        if not visible:
            visible = attr
        if not visible:
            continue

        # 确认是"带标题的真条目"之后才占坑，避免空标题的封面锚点挡路
        seen.add(url)

        published = _date_from_url(url)
        if published is None:
            published = _date_from_context(html, m.end())

        out.append(
            SiteItem(
                title=_pick_title(visible, attr),
                url=url,
                published_at=published,
            )
        )
        if limit and len(out) >= limit:
            break

    return out


def _date_from_url(url: str) -> str | None:
    m = URL_DATE_RE.search(url)
    if not m:
        return None
    year, month, day = m.group(1), m.group(2), m.group(3)
    return _iso(year, month, day)


def _date_from_context(html: str, start: int, window: int = 400) -> str | None:
    m = DATE_RE.search(text_of(html[start : start + window]))
    if not m:
        return None
    return _iso(m.group(1), m.group(2), m.group(3))


def _iso(year: str, month: str, day: str) -> str | None:
    try:
        dt = datetime(int(year), int(month), int(day), tzinfo=CHINA_TZ)
    except ValueError:
        return None
    # 只有日期没有时刻：用 00:00，与 /v1 其它渠道保持一致（ISO 8601 带偏移）
    return dt.isoformat()


def last_page_number(html: str) -> int:
    """从分页条读末页号。

    `list999.htm` 返回 200 但空列表，所以不能靠试到空来判断末页。
    分页条里有 `list<N>.htm` 的最大 N 就是末页。
    """
    nums = [int(n) for n in PAGE_NO_RE.findall(html)]
    if not nums:
        return 1
    return max(nums)


def extract_article(html: str, base_url: str) -> ArticleText:
    """从正文页抽出标题、纯文本、图片数、附件链接。

    ## 为什么标题从 `<h1>` 取而不是 `<title>`

    `<title>` 常带站点后缀（"xxx - 杭州电子科技大学"），`<h1>` 更干净。
    但有的模板没有 `<h1>`（如 cbs 学院），所以两者都试。

    ## 为什么正文只取 `wp_articlecontent`

    那里面是编辑录入的内容；外面是导航、页脚、友情链接。
    实测 12/12 命中，且内容都是对的。
    """
    title = None
    h1 = re.search(r"<h1[^>]*>(.*?)</h1>", html, re.S | re.I)
    if h1:
        title = text_of(h1.group(1)) or None
    if not title:
        t = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
        if t:
            title = text_of(t.group(1)) or None

    fragment = _slice_container(html, ARTICLE_MARKER)
    if fragment is None:
        return ArticleText(title=title, text="", images=0, attachments=[])

    clean = STRIP_RE.sub(" ", fragment)
    images = len(re.findall(r"<img\b", clean, re.I))
    attachments = []
    for m in re.finditer(
        r"""href=["']([^"']+\.(?:pdf|docx?|xlsx?|pptx?|zip|rar|7z))["']""",
        clean,
        re.I,
    ):
        attachments.append(urljoin(base_url, m.group(1)))

    return ArticleText(
        title=title,
        text=text_of(clean),
        images=images,
        attachments=attachments,
    )


def _slice_container(html: str, marker: str) -> str | None:
    """按标签嵌套深度切出容器内容（含容器本身）。"""
    idx = html.find(marker)
    if idx < 0:
        return None
    start = html.rfind("<", 0, idx)
    if start < 0:
        return None
    tag_end = html.find(">", idx)
    if tag_end < 0:
        return None

    m = re.match(r"<([a-zA-Z][\w-]*)", html[start:])
    if not m:
        return None
    name = m.group(1).lower()

    depth = 0
    pos = start
    pattern = re.compile(rf"<(/?){re.escape(name)}\b", re.I)
    while True:
        mm = pattern.search(html, pos)
        if not mm:
            return html[start : tag_end + 1]
        if mm.group(1):
            depth -= 1
            if depth == 0:
                end = html.find(">", mm.end())
                return html[start : end + 1]
        else:
            depth += 1
        pos = mm.end()


# 摘要目标长度（**字符数**，不是字节）。调这个值前先看下面的实测对比。
SUMMARY_LIMIT = 80


def make_summary(text: str, limit: int = SUMMARY_LIMIT) -> str | None:
    """从正文截摘要。

    官网列表页**没有摘要**（只有标题 + 日期），
    而微信渠道有 `mpInfo.content`。为了让两个渠道的列表页长得一样，
    这里在入库时抓一次正文，截前 [SUMMARY_LIMIT]（80）字存进 `summary`。

    ## 为什么是 80 字

    和微信渠道对齐同一个量级（现有库实测）：

    - 微信：P50=39、P90=60、平均 40.5 字
    - 官网：原来截 160 字，P50=161，明显比微信长一截

    80 字大约是微信 P90 的 1.3 倍，仍能覆盖"什么时候、什么事、谁参加"
    这类通知的关键信息，又不会让官网列表显得比微信臃肿。

    ## 空白先压平

    正文可能来自非 [text_of] 的路径（比如测试直接喂字符串），
    所以这里自己再压一次：连续空白/换行/全角空格 → 单个空格。
    **必须在截断之前压**，否则 80 字的预算会被空白吃掉。

    ## 截断处不补省略号

    客户端（APP）对超长摘要自己会处理省略号；服务端补了会和客户端叠加成
    "……"。所以这里只保证 `len(result) <= limit`，不做任何装饰。

    ## 纯附件文章返回 None

    这类文章正文只有文件名
    （"xxx实施细则.xlsx A2700280-程序设计基础.pdf"），
    把它当摘要显示会让列表看起来像坏掉了。宁可空着 ——
    调用方（`ingest._fetch_body`）会用 [attachment_names] 拼一句话兜底。
    附件名通常远短于 80 字，所以这个上限对它们没有影响。
    """
    # 先压空白再判断长度：`[\s\u3000]+` 含换行、制表、全角空格
    t = WS_RE.sub(" ", text or "").strip()
    if not t:
        return None
    if is_attachment_only(t):
        return None
    if len(t) <= limit:
        return t
    # 优先在自然边界断开：标点保留在摘要末尾，英文单词不从中间切开。
    head = t[:limit]
    boundary = max(
        (index + 1 for index, char in enumerate(head)
         if char.isspace() or char in "，。；！？：、,.!?;:"),
        default=0,
    )
    if boundary:
        return head[:boundary].rstrip()
    if limit < len(t) and limit > 0:
        # ASCII 字母/数字之间视为英文单词，回退到前一个空格。
        if t[limit - 1].isascii() and t[limit - 1].isalnum() and t[limit].isascii() and t[limit].isalnum():
            space = head.rfind(" ")
            if space > 0:
                return head[:space].rstrip()
    return head.rstrip()


def attachment_names(attachments: list[str]) -> str:
    """把附件列表变成一句人话，给"只有附件"的文章当描述。"""
    if not attachments:
        return ""
    names = []
    for url in attachments:
        name = url.rsplit("/", 1)[-1]
        # 去掉 32 位 hex 前缀（博达给附件加的唯一化前缀）
        name = re.sub(r"^[0-9a-fA-F-]{16,}[-_]?", "", name)
        if name:
            names.append(name)
    if not names:
        return ""
    if len(names) == 1:
        return f"附件：{names[0]}"
    return f"附件 {len(names)} 个：{'、'.join(names[:3])}" + (
        "…" if len(names) > 3 else ""
    )


def is_attachment_only(text: str) -> bool:
    """正文只有附件链接、没有实际文字。

    实测占 2%（"关于做好xxx工作的通知.pdf 所有附件.rar"）。
    这类文章存进库也没法读，缩短摘要避免误导。
    """
    t = (text or "").strip()
    if len(t) > 80:
        return False
    return bool(re.search(r"\.(pdf|docx?|xlsx?|pptx?|zip|rar|7z)\b", t, re.I))
