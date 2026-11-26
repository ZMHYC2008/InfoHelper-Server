"""链接 → 公众号 ID。

内化自 wechrss 4.2.0（https://github.com/johamwon/wechrss），
Copyright (c) 2026 WeRSS contributors，MIT License。
修改说明与许可全文见项目根 THIRD-PARTY-NOTICES.md。

从 wechrss `article_identity.py` 提炼，**去掉 Playwright 兜底**：

- 长链带 `__biz`：零网络，直接 Base64 解码；
- 短链/`/s/<token>`：GET 页面，从 `window.biz` / `msg_link` / canonical / 内嵌 URL
  里解析 `__biz`；
- 解析不到就报错，不启动浏览器（playwright 是 142 MB 的依赖，不值得为兜底背着）。

实测（wechrss 调研）：库里所有公众号链接都是带 `__biz` 的长链，
普通 HTTP 解析 3/3 成功，所以浏览器兜底实际不会被触发。
"""

from __future__ import annotations

import base64
import html as html_lib
import re
from urllib.parse import parse_qs, unquote, urlparse

import requests
from bs4 import BeautifulSoup

from app.wechat.errors import WeReadAuthError
from app.wechat.models import BROWSER_UA, ArticleIdentity

_BLOCK_MARKERS = (
    "当前环境异常",
    "完成验证后即可继续访问",
    "访问过于频繁",
    "操作频繁",
)


class ArticleIdentityError(RuntimeError):
    """链接解析失败。"""


def _pad_b64(value: str) -> str:
    value = value.strip()
    return value + "=" * ((4 - len(value) % 4) % 4)


def decode_biz(value: str) -> str:
    value = unquote(value).strip()
    try:
        decoded = base64.b64decode(_pad_b64(value), validate=False).decode(
            "utf-8"
        ).strip()
    except Exception as exc:  # noqa: BLE001
        raise ArticleIdentityError(f"biz 不是有效 Base64: {exc}") from exc
    if not decoded.isdigit():
        raise ArticleIdentityError(f"biz 解码结果不是数字公众号 ID: {decoded!r}")
    return decoded


def _validate_wechat_url(url: str) -> str:
    url = str(url or "").strip()
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise ArticleIdentityError("只支持 http/https 微信文章链接")
    host = (parsed.hostname or "").lower().rstrip(".")
    if host != "mp.weixin.qq.com":
        raise ArticleIdentityError("只支持 mp.weixin.qq.com 的公众号文章链接")
    if not parsed.path.startswith("/s"):
        raise ArticleIdentityError("当前只支持 mp.weixin.qq.com/s... 公众号文章链接")
    return url


def biz_from_url(url: str) -> str:
    parsed = urlparse(url)
    query = parse_qs(parsed.query)
    return str((query.get("__biz") or query.get("biz") or [""])[0]).strip()


def _clean_js_string(value: str) -> str:
    value = html_lib.unescape(value or "")
    value = value.replace(r"\/", "/")
    value = value.replace(r"\x26", "&").replace(r"\u0026", "&")
    value = value.replace(r"\x3d", "=").replace(r"\u003d", "=")
    value = value.replace(r"\x3f", "?").replace(r"\u003f", "?")
    return value


def _first_meta(
    soup: BeautifulSoup, *, prop: str | None = None, name: str | None = None
) -> str:
    attrs: dict[str, str] = {}
    if prop:
        attrs["property"] = prop
    if name:
        attrs["name"] = name
    tag = soup.find("meta", attrs=attrs)
    if tag and tag.get("content"):
        return str(tag.get("content") or "").strip()
    return ""


def extract_identity_from_html(
    html_text: str, source_url: str, resolved_url: str | None = None
) -> ArticleIdentity | None:
    """从已抓到的微信文章 HTML 里提取公众号身份。

    新式 `/s/<token>` 链接的 URL 里没有 `__biz`，但页面源码通常仍有
    `window.biz` / `msg_link`（后者是带 `__biz` 的长链）。
    """

    resolved_url = resolved_url or source_url

    candidates: list[tuple[str, str]] = []
    direct = biz_from_url(resolved_url)
    if direct:
        candidates.append((direct, "redirect-url"))

    biz_patterns = (
        r"(?:window\.)?biz\s*=\s*['\"]([^'\"]+)['\"]",
        r"var\s+biz\s*=\s*['\"]([^'\"]+)['\"]",
        r"__biz\s*=\s*['\"]([^'\"]+)['\"]",
    )
    for pattern in biz_patterns:
        m = re.search(pattern, html_text, flags=re.I)
        if m:
            candidates.append((_clean_js_string(m.group(1)), "html-biz"))
            break

    link_patterns = (
        r"(?:window\.)?msg_link\s*=\s*['\"](.+?)['\"]\s*;",
        r"var\s+msg_link\s*=\s*['\"](.+?)['\"]\s*;",
    )
    for pattern in link_patterns:
        m = re.search(pattern, html_text, flags=re.I | re.S)
        if not m:
            continue
        candidate = biz_from_url(_clean_js_string(m.group(1)))
        if candidate:
            candidates.append((candidate, "html-msg-link"))
            break

    soup = BeautifulSoup(html_text, "html.parser")

    url_candidates: list[str] = []
    for prop in ("og:url", "twitter:url"):
        val = _first_meta(soup, prop=prop)
        if val:
            url_candidates.append(_clean_js_string(val))
    canonical = soup.find("link", attrs={"rel": lambda x: x and "canonical" in x})
    if canonical and canonical.get("href"):
        url_candidates.append(_clean_js_string(str(canonical.get("href"))))
    for link in url_candidates:
        candidate = biz_from_url(link)
        if candidate:
            candidates.append((candidate, "html-canonical"))
            break

    if not candidates:
        for m in re.finditer(
            r"https?://mp\.weixin\.qq\.com/s\?[^\"'<>\s]+", html_text, flags=re.I
        ):
            candidate = biz_from_url(_clean_js_string(m.group(0)))
            if candidate:
                candidates.append((candidate, "html-embedded-url"))
                break

    if not candidates:
        return None

    biz, method = candidates[0]
    try:
        bid = decode_biz(biz)
    except ArticleIdentityError:
        for biz2, method2 in candidates[1:]:
            try:
                bid = decode_biz(biz2)
                biz, method = biz2, method2
                break
            except ArticleIdentityError:
                continue
        else:
            return None

    title = _first_meta(soup, prop="og:title") or _first_meta(
        soup, name="twitter:title"
    )
    if not title and soup.title:
        title = soup.title.get_text(" ", strip=True)
    account = _first_meta(soup, prop="og:article:author")
    if not account:
        node = soup.select_one("#js_name, #js_wx_follow_nickname")
        if node:
            account = node.get_text(" ", strip=True)
    if not account:
        m = re.search(
            r"(?:var\s+)?nickname\s*=\s*['\"](.+?)['\"]\s*;",
            html_text,
            flags=re.I | re.S,
        )
        if m:
            account = _clean_js_string(m.group(1)).strip()

    return ArticleIdentity(
        article_url=source_url,
        resolved_url=resolved_url,
        biz=biz,
        bid=bid,
        book_id=f"MP_WXS_{bid}",
        title=html_lib.unescape(title or "").strip(),
        account_name=html_lib.unescape(account or "").strip(),
        method=method,
    )


def resolve_article_identity(
    url: str,
    *,
    timeout: float = 20.0,
    session: requests.Session | None = None,
) -> ArticleIdentity:
    """把微信文章链接解析成公众号身份。

    - 长链（带 `__biz`）：零网络；
    - 否则 GET 页面解析；失败直接报错（不做浏览器兜底）。
    """

    url = _validate_wechat_url(url)

    direct_biz = biz_from_url(url)
    if direct_biz:
        bid = decode_biz(direct_biz)
        return ArticleIdentity(
            url, url, direct_biz, bid, f"MP_WXS_{bid}", method="url-query"
        )

    sess = session or requests.Session()
    try:
        response = sess.get(
            url,
            timeout=timeout,
            allow_redirects=True,
            headers={
                "User-Agent": BROWSER_UA,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "zh-CN,zh;q=0.9",
            },
        )
        if response.status_code == 429:
            raise ArticleIdentityError("微信文章页面返回 HTTP 429，请稍后重试")
        response.raise_for_status()
        text = response.text
        plain = BeautifulSoup(text, "html.parser").get_text(" ", strip=True)
        if any(marker in plain for marker in _BLOCK_MARKERS):
            raise ArticleIdentityError("微信文章页面要求人工验证")
        parsed = extract_identity_from_html(text, url, response.url)
        if parsed:
            return parsed
    except ArticleIdentityError:
        raise
    except requests.RequestException as exc:
        raise ArticleIdentityError(f"获取微信文章页面失败: {exc}") from exc

    raise ArticleIdentityError(
        "文章 URL 不含 __biz，且 HTML 中没有找到 window.biz/msg_link"
    )


__all__ = [
    "ArticleIdentityError",
    "biz_from_url",
    "decode_biz",
    "extract_identity_from_html",
    "resolve_article_identity",
]
