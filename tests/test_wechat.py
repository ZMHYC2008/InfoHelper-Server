"""`app/wechat` 协议层的**纯函数**测试。

这里不发任何网络请求：只喂字符串/字典，验证解析与归一化。
网络和登录流程由别的层负责，不在本文件的范围内。
"""

from __future__ import annotations

import base64
import requests

import pytest

from app.wechat.auth import WeReadAuthClient
from app.wechat.client import (
    article_url_from_mpinfo,
    normalize_wechat_url,
    parse_articles_payload,
)
from app.wechat.errors import (
    AuthExpiredError,
    FetcherError,
    RiskControlError,
    WeReadAuthError,
    QRExpiredError,
    QRDeclinedError,
)
from app.wechat.identity import (
    ArticleIdentityError,
    decode_biz,
    extract_identity_from_html,
)

# 公众号 ID 3073501248 的 Base64 形式（微信 `__biz` 参数就是它的编码）
BIZ = base64.b64encode(b"3073501248").decode("ascii")
BIZ_BID = "3073501248"
LONG_URL = f"https://mp.weixin.qq.com/s?__biz={BIZ}&mid=1&idx=1&sn=abc"


class FakeResponse:
    def __init__(self, payload=None, status_code=200):
        self._payload = payload or {}
        self.status_code = status_code
        self.ok = status_code < 400
        self.text = ""

    def json(self):
        return self._payload

    def raise_for_status(self):
        if not self.ok:
            raise requests.HTTPError(f"HTTP {self.status_code}")


class FakeSession:
    def __init__(self, *, get=None, post=None):
        self.get_response = get
        self.post_response = post

    def get(self, *args, **kwargs):
        if isinstance(self.get_response, Exception):
            raise self.get_response
        return self.get_response

    def post(self, *args, **kwargs):
        if isinstance(self.post_response, Exception):
            raise self.post_response
        return self.post_response


@pytest.mark.parametrize("code, expected", [
    (402, QRExpiredError), (403, QRDeclinedError),
    (404, None), (408, None),
])
def test_poll_qr_once_business_codes(code, expected):
    from app.wechat.errors import QRDeclinedError, QRExpiredError
    client = WeReadAuthClient(session=FakeSession(get=FakeResponse({"wx_errcode": code})))
    if expected:
        with pytest.raises(expected):
            client.poll_qr_once("uuid")
    else:
        result = client.poll_qr_once("uuid")
        assert result.status in {"scanned", "waiting"}


def test_poll_qr_once_confirmed_code():
    client = WeReadAuthClient(session=FakeSession(get=FakeResponse({"wx_errcode": 405, "wx_code": "login-code"})))
    result = client.poll_qr_once("uuid")
    assert result.status == "confirmed"
    assert result.errcode == 405
    assert result.wx_code == "login-code"


def test_poll_qr_once_network_error_maps_to_fetcher_error():
    client = WeReadAuthClient(session=FakeSession(get=requests.Timeout()))
    with pytest.raises(FetcherError, match="Timeout"):
        client.poll_qr_once("uuid")


def test_exchange_qr_success_and_missing_token():
    payload = {"vid": "1", "accessToken": "access", "refreshToken": "refresh"}
    client = WeReadAuthClient(session=FakeSession(post=FakeResponse(payload)))
    assert client.exchange_qr("code", device_id="device").vid == "1"
    bad = WeReadAuthClient(session=FakeSession(post=FakeResponse({"vid": "1"})))
    with pytest.raises(WeReadAuthError):
        bad.exchange_qr("code", device_id="device")


def test_exchange_qr_network_error_maps_to_fetcher_error():
    client = WeReadAuthClient(session=FakeSession(post=requests.ConnectionError()))
    with pytest.raises(FetcherError, match="ConnectionError"):
        client.exchange_qr("code", device_id="device")


@pytest.mark.parametrize("html, method", [
    (f'<script>window.biz="{BIZ}"</script>', "html-biz"),
    (f'<script>var msg_link="{LONG_URL}";</script>', "html-msg-link"),
    (f'<meta property="og:url" content="{LONG_URL}">', "html-canonical"),
    (f'<link rel="canonical" href="{LONG_URL}">', "html-canonical"),
])
def test_extract_identity_html_sources(html, method):
    from app.wechat.identity import extract_identity_from_html
    result = extract_identity_from_html(html, "https://mp.weixin.qq.com/s/short")
    assert result is not None
    assert result.bid == BIZ_BID
    assert result.method == method


def test_extract_identity_html_without_biz_returns_none():
    from app.wechat.identity import extract_identity_from_html
    assert extract_identity_from_html("<html><title>无身份</title></html>", "https://mp.weixin.qq.com/s/x") is None


# ------------------------------------------------------------ URL 归一化


def test_normalize_wechat_url_only_drops_fragment():
    """只去掉 fragment；chksm/scene 等参数必须保留（删了会参数错误）。"""

    noisy = (
        f"{LONG_URL}&chksm=deadbeef&scene=21&subscene=10000"
        "&from=timeline&isappinstalled=0#wechat_redirect"
    )
    expected = (
        f"{LONG_URL}&chksm=deadbeef&scene=21&subscene=10000"
        "&from=timeline&isappinstalled=0"
    )

    assert normalize_wechat_url(noisy) == expected


def test_normalize_wechat_url_keeps_query_order():
    """参数顺序原样保留，不重排；缺 chksm 时补默认值。"""

    shuffled = f"https://mp.weixin.qq.com/s?sn=abc&idx=1&mid=2&__biz={BIZ}"

    assert normalize_wechat_url(shuffled) == shuffled + "&chksm=0"


def test_normalize_wechat_url_leaves_other_hosts_alone():
    url = "https://example.com/post?a=1&scene=21#top"

    assert normalize_wechat_url(url) == url


# ------------------------------------------------------------ 文章信封解析


def test_parse_articles_payload_current_data_shape():
    """现在的 `/mp/chapters` 信封：`data[]`，按发布时间倒序返回。"""

    payload = {
        "data": [
            {
                "reviewId": "r1",
                "title": "标题1",
                "mpInfo": {
                    "content": "摘要1",
                    "pic_url": "https://img/1.jpg",
                    "doc_url": f"{LONG_URL}&chksm=deadbeef",
                    "time": 1700000000,
                },
            },
            {
                "review": {
                    "reviewId": "r2",
                    "title": "标题2",
                    "mpInfo": {"time": 1700000100},
                }
            },
        ]
    }

    articles = parse_articles_payload(payload, "MP_WXS_1")

    assert [article.review_id for article in articles] == ["r2", "r1"]
    first = articles[1]
    assert first.book_id == "MP_WXS_1"
    assert first.title == "标题1"
    assert first.summary == "摘要1"
    assert first.cover_url == "https://img/1.jpg"
    # URL 原样保留（只去 fragment），chksm 必须留着
    assert first.url == f"{LONG_URL}&chksm=deadbeef"
    assert first.publish_at == 1700000000


def test_parse_articles_payload_legacy_reviews_shape():
    """旧版 `/book/articles` 信封：reviews[].subReviews[]，时间用 group 的。"""

    payload = {
        "reviews": [
            {
                "createTime": 1700000200,
                "subReviews": [
                    {
                        "review": {
                            "reviewId": "r3",
                            "title": "标题3",
                            "mpInfo": {"content": "摘要3"},
                        }
                    }
                ],
            }
        ]
    }

    articles = parse_articles_payload(payload, "MP_WXS_1")

    assert len(articles) == 1
    assert articles[0].review_id == "r3"
    assert articles[0].summary == "摘要3"
    # mpInfo 没时间 → 退回 group.createTime
    assert articles[0].publish_at == 1700000200


def test_parse_articles_payload_skips_entries_without_title_or_review_id():
    payload = {
        "data": [
            {"reviewId": "r1", "title": "   "},
            {"reviewId": "", "title": "没有 reviewId"},
            "不是字典",
            {"reviewId": "r4", "title": "唯一有效"},
        ]
    }

    articles = parse_articles_payload(payload, "MP_WXS_1")

    assert [article.review_id for article in articles] == ["r4"]


def test_parse_articles_payload_empty_payload_returns_empty():
    assert parse_articles_payload({}, "MP_WXS_1") == []
    assert parse_articles_payload({"data": "不是列表"}, "MP_WXS_1") == []


@pytest.mark.parametrize(
    "errcode,expected",
    [
        (-2012, AuthExpiredError),
        (-2041, RiskControlError),
        (-2010, RiskControlError),
    ],
)
def test_parse_articles_payload_maps_known_error_codes(errcode, expected):
    payload = {"errcode": errcode, "errmsg": "出错了", "data": []}

    with pytest.raises(expected):
        parse_articles_payload(payload, "MP_WXS_1")


def test_parse_articles_payload_unknown_error_is_fetcher_error():
    payload = {"errcode": -1, "errmsg": "未知错误"}

    with pytest.raises(FetcherError) as info:
        parse_articles_payload(payload, "MP_WXS_1")

    assert not isinstance(info.value, (AuthExpiredError, RiskControlError))


# ------------------------------------------------------------ 链接 → 身份

IDENTITY_URL = "https://mp.weixin.qq.com/s/AbCdEf"


def test_extract_identity_from_window_biz():
    html = f'<html><body><script>window.biz = "{BIZ}";</script></body></html>'

    identity = extract_identity_from_html(html, IDENTITY_URL)

    assert identity is not None
    assert identity.bid == BIZ_BID
    assert identity.book_id == f"MP_WXS_{BIZ_BID}"
    assert identity.method == "html-biz"


def test_extract_identity_from_msg_link():
    """msg_link 里的 URL 实体转义（`&amp;`）要先还原。"""

    html = (
        "<html><body><script>"
        'window.msg_link = "https://mp.weixin.qq.com/s?__biz='
        f"{BIZ}&amp;mid=5&amp;idx=1&amp;sn=abc"
        '";</script></body></html>'
    )

    identity = extract_identity_from_html(html, IDENTITY_URL)

    assert identity is not None
    assert identity.bid == BIZ_BID
    assert identity.method == "html-msg-link"


def test_extract_identity_from_og_url():
    html = (
        "<html><head>"
        f'<meta property="og:url" content="https://mp.weixin.qq.com/s?__biz={BIZ}&amp;mid=7">'
        '<meta property="og:title" content="文章标题">'
        "</head><body></body></html>"
    )

    identity = extract_identity_from_html(html, IDENTITY_URL)

    assert identity is not None
    assert identity.bid == BIZ_BID
    assert identity.title == "文章标题"


def test_extract_identity_from_canonical_link():
    html = (
        "<html><head>"
        f'<link rel="canonical" href="https://mp.weixin.qq.com/s?__biz={BIZ}&amp;mid=8">'
        "</head></html>"
    )

    identity = extract_identity_from_html(html, IDENTITY_URL)

    assert identity is not None
    assert identity.bid == BIZ_BID


def test_extract_identity_returns_none_when_nothing_matches():
    html = "<html><body><p>没有 __biz，也没有 msg_link</p></body></html>"

    assert extract_identity_from_html(html, IDENTITY_URL) is None


def test_extract_identity_returns_none_when_biz_is_not_numeric():
    """biz 解码出来不是数字：不认识就返回 None，不要瞎猜。"""

    html = '<script>window.biz = "YWJj";</script>'  # base64("abc")

    assert extract_identity_from_html(html, IDENTITY_URL) is None


# ------------------------------------------------------------ decode_biz


def test_decode_biz_valid_base64():
    assert decode_biz(BIZ) == BIZ_BID


def test_decode_biz_tolerates_missing_padding_and_url_encoding():
    padded = BIZ.replace("=", "")
    assert decode_biz(padded) == BIZ_BID
    assert decode_biz(BIZ.replace("=", "%3D")) == BIZ_BID


@pytest.mark.parametrize(
    "value",
    [
        "!!!",  # 解出来是空
        base64.b64encode(b"not-a-number").decode("ascii"),
        "%%%%",
    ],
)
def test_decode_biz_rejects_non_numeric(value):
    with pytest.raises(ArticleIdentityError):
        decode_biz(value)


# ------------------------------------------------------------ mpInfo → URL


def test_article_url_from_mpinfo_prefers_long_link():
    mp_info = {
        "doc_url": f"{LONG_URL}&chksm=deadbeef&scene=21",
        "url": "https://mp.weixin.qq.com/s?__biz=OTHER",
    }

    assert article_url_from_mpinfo(mp_info, {}) == (
        f"{LONG_URL}&chksm=deadbeef&scene=21"
    )


def test_article_url_from_mpinfo_falls_back_to_review_url():
    review = {"url": f"{LONG_URL}&from=timeline"}

    assert article_url_from_mpinfo({}, review) == f"{LONG_URL}&from=timeline&chksm=0"


def test_article_url_from_mpinfo_synthesizes_short_link_from_original_id():
    url = article_url_from_mpinfo({"originalId": "AbCdEf"}, {})

    assert url == "https://mp.weixin.qq.com/s/AbCdEf"


def test_article_url_from_mpinfo_keeps_original_id_long_link_params():
    mp_info = {"originalId": f"{LONG_URL}&scene=21"}

    assert article_url_from_mpinfo(mp_info, {}) == (
        f"{LONG_URL}&scene=21&chksm=0"
    )


def test_article_url_from_mpinfo_returns_empty_without_any_hint():
    assert article_url_from_mpinfo({}, {}) == ""
