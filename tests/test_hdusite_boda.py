"""博达适配器的单元测试。

全部用**离线 fixture**（真实页面片段），不发网络请求。

覆盖的坑：
- 单引号 class（双引号匹配会 100% 漏）
- 行内标签被拆成 `<span>20</span><span>2</span><span>6</span>年`
- `list999.htm` 返回 200 但空
- 文章 URL 里的日期编码
- 纯附件文章的摘要
"""

from __future__ import annotations

import pytest

from app.hdusite import boda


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

def test_make_summary_short_text_unchanged():
    assert boda.make_summary("短文本") == "短文本"


def test_make_summary_truncates_with_ellipsis():
    s = boda.make_summary("字" * 300, limit=10)
    assert s == "字" * 10 + "…"


def test_make_summary_returns_none_for_blank():
    assert boda.make_summary("   ") is None
    assert boda.make_summary(None) is None


def test_make_summary_returns_none_for_attachment_only():
    """纯附件文章不该把文件名当摘要。"""
    text = "实施细则.xlsx 课程大纲.pdf"
    assert boda.make_summary(text) is None


def test_make_summary_keeps_text_with_attachment_mention():
    """有正文、只是提到附件的，要正常保留。"""
    text = "请下载附件。" * 30 + "附件一.xlsx"
    s = boda.make_summary(text)
    assert s is not None
    assert len(s) > 80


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
