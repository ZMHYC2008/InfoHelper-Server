"""博达适配器的单元测试。

全部用**离线 fixture**（真实页面片段），不发网络请求。

覆盖的坑：
- 单引号 class（双引号匹配会 100% 漏）
- 行内标签被拆成 `<span>20</span><span>2</span><span>6</span>年`
- `list999.htm` 返回 200 但空
- 文章 URL 里的日期编码
- 纯附件文章的摘要
- 摘要 80 字上限、空白先压平、截断不补省略号
- 封面：没有合格正文图时返回 None
"""

from __future__ import annotations

import pytest

from app.hdusite import boda

# 封面提取 `_first_image` 在 `app/hdusite/ingest.py` 里（本任务只改 boda.py
# 和本文件，不动 ingest.py）。`tests/test_hdusite_ingest.py` 目前**没有**
# 任何封面测试，所以那几条规则（只认 `/_upload/article/`、挡二维码、
# 正文无字不给封面）的边界补在这里。
from app.hdusite.ingest import _first_image


# ---------------------------------------------------------------- text_of

def test_text_of_strips_tags_and_squeezes_whitespace():
    html = "<p>Hello   \n\t World</p>"
    assert boda.text_of(html) == "Hello World"


def test_text_of_keeps_inline_text_joined():
    """行内标签不能变成空格 —— 这是断字 bug 的根因。"""
    html = "<p><span>20</span><span>2</span><span>6</span>年下半年</p>"
    assert boda.text_of(html) == "2026年下半年"


def test_text_of_handles_nested_spans():
    html = (
        '<p style="a"><span style="b"><strong><span>一</span></strong></span>'
        "</p>"
    )
    assert boda.text_of(html) == "一"


def test_text_of_br_becomes_space():
    assert boda.text_of("第一行<br>第二行") == "第一行 第二行"


def test_text_of_decodes_entities():
    html = "A&nbsp;B &amp; C &lt;tag&gt; &ldquo;引号&rdquo;"
    assert boda.text_of(html) == 'A B & C <tag> “引号”'


def test_text_of_collapses_spaces_between_cjk():
    assert boda.text_of("<p>通 知 公 告</p>") == "通知公告"


def test_text_of_keeps_space_between_latin_words():
    """英文词之间的空格必须保留。"""
    assert boda.text_of("<p>Java 开发</p>") == "Java 开发"


# ---------------------------------------------------------------- parse_list

LIST_HTML = """
<div class="col_news_list listcon">
  <div class="jzlb clearfix">
    <div class="btt3"><a href="/2026/1119/c13022a303037/page.htm"
      target="_blank">2026年物理竞赛报名通知</a></div>
    <div class="fbsj4">2026-11-19</div>
  </div>
  <div class="jzlb clearfix">
    <div class="btt3"><a href="/2026/1118/c13022a302999/page.htm"
      target="_blank">财会信息化竞赛获奖名单</a></div>
    <div class="fbsj4">2026-11-18</div>
  </div>
</div>
"""


def test_parse_list_extracts_items():
    items = boda.parse_list(LIST_HTML, "https://jwc.hdu.edu.cn/13022/list.htm")
    assert len(items) == 2
    assert items[0].title == "2026年物理竞赛报名通知"
    assert items[1].title == "财会信息化竞赛获奖名单"


def test_parse_list_resolves_relative_urls():
    items = boda.parse_list(LIST_HTML, "https://jwc.hdu.edu.cn/13022/list.htm")
    assert items[0].url == (
        "https://jwc.hdu.edu.cn/2026/1119/c13022a303037/page.htm"
    )


def test_parse_list_date_comes_from_url():
    """日期优先取 URL 里编码的那一段。"""
    items = boda.parse_list(LIST_HTML, "https://jwc.hdu.edu.cn/13022/list.htm")
    assert items[0].published_at == "2026-11-19T00:00:00+08:00"
    assert items[1].published_at == "2026-11-18T00:00:00+08:00"


def test_parse_list_falls_back_to_context_date():
    """URL 里没有日期时，从附近的文本找。

    真实场景：个别模板的文章 URL 不带 `/YYYY/MMDD/`。
    """
    html = (
        '<div><a href="/old/c1a1/page.htm">标题</a>'
        "<span>2026-03-05</span></div>"
    )
    items = boda.parse_list(html, "https://x.edu.cn/")
    assert len(items) == 1
    assert items[0].published_at == "2026-03-05T00:00:00+08:00"


def test_parse_list_ignores_non_page_htm_links():
    """只认 `/page.htm` 结尾的链接。

    列表页里还有大量导航/页脚链接（`/main.htm`、`list2.htm`、外站），
    它们不是文章。收录进来会产生假条目。

    这条约束是**设计如此**：博达的文章页统一是 `page.htm`。
    """
    html = (
        '<a href="/main.htm">首页</a>'
        '<a href="/13022/list2.htm">下一页</a>'
        '<a href="/2026/1119/c1a1/page.htm">真文章</a>'
    )
    items = boda.parse_list(html, "https://x.edu.cn/")
    assert len(items) == 1
    assert items[0].title == "真文章"


def test_parse_list_dedupes_same_url():
    html = (
        '<a href="/2026/1119/c1a1/page.htm">标题</a>'
        '<a href="/2026/1119/c1a1/page.htm">标题（重复）</a>'
    )
    items = boda.parse_list(html, "https://x.edu.cn/")
    assert len(items) == 1
    assert items[0].title == "标题"


def test_parse_list_uses_title_attribute_when_anchor_empty():
    html = '<a href="/2026/1119/c1a1/page.htm" title="来自属性"></a>'
    items = boda.parse_list(html, "https://x.edu.cn/")
    assert items[0].title == "来自属性"


def test_parse_list_respects_limit():
    html = "".join(
        f'<a href="/2026/1119/c1a{i}/page.htm">标题{i}</a>' for i in range(10)
    )
    assert len(boda.parse_list(html, "https://x.edu.cn/", limit=3)) == 3


def test_parse_list_empty_page_returns_empty():
    assert boda.parse_list("<html><body>没有条目</body></html>",
                           "https://x.edu.cn/") == []


# ---------------------------------------------------------------- 封面锚点抢坑
#
# 2026-11-24 修的真 bug：有的模板给同一条通知放 3 个 <a>（封面图空标题 /
# 标题 / 摘要），第一位是空标题。旧代码先 `seen.add(url)` 再判标题为空，
# 空锚点抢占 URL，后面真正的标题锚点全被当重复丢掉。
#
# 实测：www.hdu.edu.cn/tzgg 页面有 13 篇通知，旧代码只解析出 3 条页脚导航。
#
# 这里的 HTML 依据**真实页面结构**裁剪而来。

COVER_THEN_TITLE_HTML = """
<div class="news_list">
  <div class="news_item">
    <a href="/2026/1119/c11821a303020/page.htm"
       style="background:url('/_upload/article/images/00/aa/cover.png') no-repeat center"></a>
    <a href='/2026/1119/c11821a303020/page.htm' target='_blank'
       title='2026高雅艺术进校园——浙江交响乐团“和平回响”交响音乐会专场演出'>2026高雅艺术进校园——浙江交响乐团“和平回响”交响音乐会专场演...</a>
    <a href='/2026/1119/c11821a303020/page.htm' target='_blank'
       title='2026高雅艺术进校园——浙江交响乐团“和平回响”交响音乐会专场演出'>2026高雅艺术进校园——浙江交响乐团“和平回响”交响音乐会专场演出将于2026年11月23日...</a>
  </div>
  <div class="news_item">
    <a href="/2026/1118/c11821a302979/page.htm"
       style="background:url('/_upload/article/images/00/bb/cover.png')"></a>
    <a href='/2026/1118/c11821a302979/page.htm' target='_blank'
       title='“芯承校韵，智启新声”大演说家演讲比赛总决赛活动预告'>“芯承校韵，智启新声”大演说家演讲比赛总决赛活动预告</a>
    <a href='/2026/1118/c11821a302979/page.htm' target='_blank'
       title='“芯承校韵，智启新声”大演说家演讲比赛总决赛活动预告'>第六届“大演说家”演讲比赛总决赛，以“芯承校韵，智启新声”为主题...</a>
  </div>
</div>
"""


def test_parse_list_cover_anchor_does_not_steal_the_url():
    """封面图锚点（空标题）不能抢占 URL，导致真正的标题被当重复丢掉。"""
    items = boda.parse_list(COVER_THEN_TITLE_HTML, "https://www.hdu.edu.cn/")
    assert len(items) == 2, "每条通知应该只解析出一条，且两条都要在"
    assert items[0].url == "https://www.hdu.edu.cn/2026/1119/c11821a303020/page.htm"
    assert items[1].url == "https://www.hdu.edu.cn/2026/1118/c11821a302979/page.htm"


def test_parse_list_recovers_full_title_from_attribute():
    """可见标题被 `...` 截断时，用 title 属性还原完整标题。

    注意省略号本身算 3 个字符，所以「截断后的可见文本」可能比
    「完整标题」还长 —— 不能直接比长度。
    """
    items = boda.parse_list(COVER_THEN_TITLE_HTML, "https://www.hdu.edu.cn/")
    assert items[0].title == (
        "2026高雅艺术进校园——浙江交响乐团“和平回响”交响音乐会专场演出"
    )
    assert not items[0].title.endswith("...")


def test_parse_list_keeps_visible_title_when_not_truncated():
    """没被截断时不要被 title 属性覆盖（它可能与可见文本不同）。"""
    items = boda.parse_list(COVER_THEN_TITLE_HTML, "https://www.hdu.edu.cn/")
    # 第二条可见文本本来就是完整的，取它自己
    assert items[1].title == "“芯承校韵，智启新声”大演说家演讲比赛总决赛活动预告"


def test_parse_list_truncated_title_with_shorter_attribute():
    """可见文本被截断、但属性并不更长时，保留可见文本（不盲目替换）。"""
    html = (
        '<a href="/2026/1119/c1a1/page.htm" title="短">一个很长的可见标题...</a>'
    )
    items = boda.parse_list(html, "https://x.edu.cn/")
    assert len(items) == 1
    assert items[0].title == "一个很长的可见标题..."


def test_parse_list_still_dedupes_after_title_fix():
    """修复不得破坏原有去重：同 URL 只出现一次，且保留第一个带标题的。"""
    html = (
        '<a href="/2026/1119/c1a1/page.htm"></a>'
        '<a href="/2026/1119/c1a1/page.htm">标题</a>'
        '<a href="/2026/1119/c1a1/page.htm">摘要文本……</a>'
    )
    items = boda.parse_list(html, "https://x.edu.cn/")
    assert len(items) == 1
    assert items[0].title == "标题"


# ---------------------------------------------------------------- last_page_number

def test_last_page_number_reads_pagination():
    html = '<a href="/13022/list2.htm">2</a><a href="/13022/list81.htm">末页</a>'
    assert boda.last_page_number(html) == 81


def test_last_page_number_defaults_to_1():
    assert boda.last_page_number("<html></html>") == 1


# ---------------------------------------------------------------- extract_article

ARTICLE_HTML = """
<html><head><title>页面标题 - 站点名</title></head>
<body>
  <h1>2026年物理竞赛报名通知</h1>
  <div class="entry">
    <div class="read">
      <div class='wp_articlecontent'>
        <p><span>为了</span><span>激发</span>学生兴趣</p>
        <p>一、报名时间：11月19日</p>
        <img src="/_upload/article/images/aa/bb/x.jpg">
        <a href="/_upload/article/files/aa/bb/f.pdf">报名表.pdf</a>
        <script>var x = 1;</script>
      </div>
    </div>
  </div>
</body></html>
"""


def test_extract_article_prefers_h1_title():
    art = boda.extract_article(ARTICLE_HTML, "https://jwc.hdu.edu.cn/x/page.htm")
    assert art.title == "2026年物理竞赛报名通知"


def test_extract_article_handles_single_quoted_class():
    """单引号 class 是最容易漏的一处。"""
    art = boda.extract_article(ARTICLE_HTML, "https://jwc.hdu.edu.cn/x/page.htm")
    assert "为了激发学生兴趣" in art.text


def test_extract_article_counts_images():
    art = boda.extract_article(ARTICLE_HTML, "https://jwc.hdu.edu.cn/x/page.htm")
    assert art.images == 1


def test_extract_article_collects_attachments():
    art = boda.extract_article(ARTICLE_HTML, "https://jwc.hdu.edu.cn/x/page.htm")
    assert art.attachments == [
        "https://jwc.hdu.edu.cn/_upload/article/files/aa/bb/f.pdf"
    ]


def test_extract_article_strips_script():
    art = boda.extract_article(ARTICLE_HTML, "https://jwc.hdu.edu.cn/x/page.htm")
    assert "var x" not in art.text


def test_extract_article_falls_back_to_title_tag():
    html = "<html><head><title>只有标题标签</title></head><body></body></html>"
    art = boda.extract_article(html, "https://x.edu.cn/")
    assert art.title == "只有标题标签"


def test_extract_article_no_container_returns_empty_text():
    html = "<html><body><div>没有正文容器</div></body></html>"
    art = boda.extract_article(html, "https://x.edu.cn/")
    assert art.text == ""


def test_extract_article_nested_same_name_tags():
    """同名标签嵌套时深度计数不能提前结束。"""
    html = (
        '<div class="wp_articlecontent">'
        "<div><div>内层</div></div>"
        "外层"
        "</div>"
        "<div>不该进来</div>"
    )
    art = boda.extract_article(html, "https://x.edu.cn/")
    assert "内层" in art.text
    assert "外层" in art.text
    assert "不该进来" not in art.text


# ---------------------------------------------------------------- make_summary

def test_make_summary_default_limit_is_80():
    """默认 80 字，不是原来的 160。"""
    assert boda.make_summary("字" * 300) == "字" * 80


def test_make_summary_never_exceeds_80():
    for n in (80, 81, 160, 161, 500):
        s = boda.make_summary("字" * n)
        assert s is not None
        assert len(s) <= 80


def test_make_summary_boundary_keeps_exactly_80():
    """正好 80 字原样返回；81 字截到 80。"""
    assert boda.make_summary("字" * 80) == "字" * 80
    assert boda.make_summary("字" * 81) == "字" * 80


def test_make_summary_truncates_without_ellipsis():
    """截断处**不补** `…` —— 客户端自己处理，服务端补了会变成 "……"。"""
    s = boda.make_summary("字" * 300, limit=10)
    assert s == "字" * 10
    assert "…" not in s


def test_make_summary_compresses_whitespace():
    """连续空白/换行/制表/全角空格 → 单个空格。"""
    text = "第一段\n\n第二段\t\t第三段   第四段\u3000\u3000第五段"
    assert boda.make_summary(text) == "第一段 第二段 第三段 第四段 第五段"


def test_make_summary_compresses_before_truncating():
    """空白先压平，80 字预算不被空白吃掉。

    `"字 " * 100` 压缩后是 199 字，截 80 再 rstrip ——
    末尾不能留空格，也不能出现连续空格。
    """
    s = boda.make_summary("字 " * 100)
    assert s is not None
    assert len(s) <= 80
    assert s == s.strip()
    assert "  " not in s


def test_make_summary_prefers_punctuation_boundary():
    text = "这是一个很长的通知，报名时间截止到本周五。后续内容" + "字" * 100
    result = boda.make_summary(text, limit=20)
    assert result == "这是一个很长的通知，"


def test_make_summary_does_not_split_english_word():
    text = "请登录 https://example.com/very-long-path/path 继续查看" + "字" * 50
    result = boda.make_summary(text, limit=30)
    assert result is not None
    assert not (result and result[-1].isascii() and result[-1].isalnum())


def test_make_summary_short_text_unchanged():
    assert boda.make_summary("短文本") == "短文本"


def test_make_summary_returns_none_for_blank():
    """空/纯空白的现有契约是 None（不是空字符串）。"""
    assert boda.make_summary("   ") is None
    assert boda.make_summary("\n\t \u3000") is None
    assert boda.make_summary(None) is None


def test_make_summary_returns_none_for_attachment_only():
    """纯附件文章不该把文件名当摘要。

    这是现有契约，80 字上限不影响它（附件名远短于 80 字）；
    调用方会用 `attachment_names` 拼一句话兜底。
    """
    text = "实施细则.xlsx 课程大纲.pdf"
    assert boda.make_summary(text) is None
    # 稍长一点的附件名（仍 < 80 字）同样不给摘要
    longer = "关于做好2026年转专业工作的通知（修订版）.pdf"
    assert len(longer) < 80
    assert boda.make_summary(longer) is None


def test_make_summary_keeps_text_with_attachment_mention():
    """有正文、只是提到附件的，要正常保留（只是被截到 80）。"""
    text = "请下载附件。" * 30 + "附件一.xlsx"
    s = boda.make_summary(text)
    assert s is not None
    assert len(s) <= 80
    assert s.startswith("请下载附件。")


# ---------------------------------------------------------------- 封面（_first_image）

# `_first_image` 的规则（见 ingest.py）：
#   1. 只认路径含 `/_upload/article/` 的图
#   2. 文件名命中二维码黑名单的不要
#   3. 正文没字就一张都不给
#   4. 没有合格图 → None（列表退回无封面样式）

COVER = '<img src="/_upload/article/images/aa/bb/cover.jpg">'


def test_first_image_returns_none_without_image():
    """无正文图 → None。实测约 88% 的文章没有配图。"""
    html = "<div class='wp_articlecontent'><p>只有文字的正文</p></div>"
    assert (
        _first_image(html, "https://x.edu.cn/2026/1119/c1a1/page.htm", has_text=True)
        is None
    )


def test_first_image_returns_none_for_textless_article():
    """正文没字 → 里面任何图都不是配图（多半是页尾推广）。"""
    html = "<div class='wp_articlecontent'>" + COVER + "</div>"
    assert _first_image(html, "https://x.edu.cn/", has_text=False) is None


def test_first_image_ignores_template_assets():
    """模板 logo / 附件图标 / 统计像素都不算正文图。"""
    html = (
        '<img src="/_upload/tpl/01/logo.png">'
        '<img src="/_ueditor/themes/default/images/icon_xls.gif">'
        '<img src="/_visitcount?siteId=1">' + COVER
    )
    assert _first_image(html, "https://x.edu.cn/", has_text=True) == (
        "https://x.edu.cn/_upload/article/images/aa/bb/cover.jpg"
    )


def test_first_image_resolves_relative_src():
    assert _first_image(COVER, "https://x.edu.cn/2026/1119/c1a1/page.htm", has_text=True) == (
        "https://x.edu.cn/_upload/article/images/aa/bb/cover.jpg"
    )


def test_first_image_skips_qrcode():
    """正文里唯一一张 article 图是公众号二维码 → 宁可不给封面。"""
    html = '<img src="/_upload/article/images/aa/qrcode_01.jpg">'
    assert _first_image(html, "https://x.edu.cn/", has_text=True) is None


def test_first_image_skips_blocklisted_then_takes_next():
    """二维码被跳过，但后面还有真配图时取下一张。"""
    html = (
        '<img src="/_upload/article/images/aa/erweima.png">'
        '<img src="/_upload/article/images/aa/real.jpg">'
    )
    assert _first_image(html, "https://x.edu.cn/", has_text=True) == (
        "https://x.edu.cn/_upload/article/images/aa/real.jpg"
    )


def test_first_image_keeps_gif():
    """正文里的 gif（考场分布图）是有效配图，不能按扩展名排除。"""
    html = '<img src="/_upload/article/images/aa/seat.gif">'
    assert _first_image(html, "https://x.edu.cn/", has_text=True) == (
        "https://x.edu.cn/_upload/article/images/aa/seat.gif"
    )


# ---------------------------------------------------------------- is_attachment_only

def test_is_attachment_only_true_for_short_file_list():
    assert boda.is_attachment_only("通知.pdf") is True


def test_is_attachment_only_false_for_long_text():
    assert boda.is_attachment_only("正文" * 100) is False


# ---------------------------------------------------------------- attachment_names

def test_attachment_names_strips_hex_prefix():
    names = boda.attachment_names(
        ["https://x.edu.cn/_upload/a/files/aa/bb/5587a720-c8d8-4d65-a108-ac4ae4067acc.pdf"]
    )
    assert "5587a720" not in names
    assert ".pdf" in names
    assert names.startswith("附件")


def test_attachment_names_multiple():
    names = boda.attachment_names(
        [
            "https://x/a/1.pdf",
            "https://x/a/2.docx",
        ]
    )
    assert "2 个" in names


def test_attachment_names_empty():
    assert boda.attachment_names([]) == ""
