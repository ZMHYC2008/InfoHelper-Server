"""微信读书移动端协议：抓文章列表、补单篇元信息。

内化自 wechrss 4.2.0（https://github.com/johamwon/wechrss），
Copyright (c) 2026 WeRSS contributors，MIT License。
修改说明与许可全文见项目根 THIRD-PARTY-NOTICES.md。

从 wechrss `wechat_mp_fetcher.py` 提炼，去掉 DB/RSS/CLI，只留协议。

## 接口语义（实测）

- `GET /mp/chapters`：首包用 `synckey`，翻页用 `offset`，两者不能混用；
- `GET /review/single`：用 reviewId 拿摘要/URL/封面；
- `GET /book/info`：公众号资料。

## URL 归一化

同一篇文章的长链可能带跟踪参数（`chksm` / `scene` / `from` …）。
入库前只保留 `__biz, mid, idx, sn`，保证「一文一 URL」，去重和展示都稳定。
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote, urlparse, urlunparse

import requests

from app.wechat.errors import (
    AuthExpiredError,
    FetcherError,
    RiskControlError,
)
from app.wechat.limiter import PolicyLimiter
from app.wechat.models import MOBILE_BASE, MOBILE_UA, MP_BASE, Article


def normalize_book_id(value: str) -> str:
    value = value.strip()
    if value.startswith("MP_WXS_"):
        suffix = value.removeprefix("MP_WXS_")
        if not suffix.isdigit():
            raise FetcherError("MP_WXS_ 后必须是数字公众号 ID")
        return value
    if value.isdigit():
        return f"MP_WXS_{value}"
    raise FetcherError("book id 应为 MP_WXS_<数字> 或纯数字 BID")


def normalize_wechat_url(url: str) -> str:
    """只去掉 fragment；长链缺 `chksm` 时补一个占位值。

    ## 为什么

    微信要求长链带 `chksm`：缺失会被 302 到 `wappoc_appmsgcaptcha` 验证页。
    实测**值本身不校验**——`chksm=0`、`chksm=deadbeef` 都能打开同一篇文章
    （3.8 MB 正文、`js_content` 命中）；所以缺了就补 `chksm=0`。

    `chksm` 只影响可打开性，去重仍靠 `review_id`（`article_key`）。
    """

    if not url:
        return url
    parsed = urlparse(url)
    if (parsed.hostname or "").lower() != "mp.weixin.qq.com":
        return url
    query = parsed.query
    if parsed.path == "/s" and "chksm=" not in query:
        query = f"{query}&chksm=0" if query else "chksm=0"
    return urlunparse(
        (parsed.scheme, parsed.netloc, parsed.path, parsed.params, query, "")
    )


def synthesized_article_url(original_id: str) -> str:
    """把裸 originalId 当作微信短链 token 拼出来的占位地址。"""

    original = str(original_id or "").strip()
    if not original or original.startswith(("http://", "https://", "/s")):
        return ""
    if "__biz=" in original or original.startswith("?"):
        return ""
    return f"{MP_BASE}/s/{quote(original, safe='._~-')}"


def is_synthesized_article_url(url: str, original_id: str) -> bool:
    return bool(url) and url == synthesized_article_url(original_id or "")


def article_url_from_mpinfo(
    mp_info: dict[str, Any], review: dict[str, Any]
) -> str:
    """从 mpInfo/review 里取文章链接，**长链优先**（见 docs/wechat-url-decision）。

    现代接口给的是长链（带 __biz），这是唯一可靠来源；短链只在 originalId
    本身是裸 token 时兜底。所有结果都做一次归一化。
    """

    for candidate in (
        mp_info.get("doc_url"),
        mp_info.get("docUrl"),
        mp_info.get("url"),
        review.get("url"),
    ):
        if isinstance(candidate, str) and candidate.startswith(
            ("http://", "https://")
        ):
            return normalize_wechat_url(candidate)

    original = str(mp_info.get("originalId") or "").strip()
    if not original:
        return ""
    if original.startswith(("http://", "https://")):
        return normalize_wechat_url(original)
    if original.startswith("/s"):
        return normalize_wechat_url(MP_BASE + original)
    if "__biz=" in original or original.startswith("?"):
        return normalize_wechat_url(f"{MP_BASE}/s?{original.lstrip('?')}")
    return synthesized_article_url(original)


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _extract_err(payload: dict[str, Any]) -> tuple[int, str]:
    code = _to_int(payload.get("errcode", payload.get("errCode", 0)), 0)
    msg = str(payload.get("errmsg") or payload.get("errMsg") or "")
    return code, msg


def check_weread_error(payload: dict[str, Any]) -> None:
    code, msg = _extract_err(payload)
    if not code:
        return
    if code == -2012:
        raise AuthExpiredError(f"微信读书登录状态失效: {msg or code}")
    if code in {-2041, -2010}:
        raise RiskControlError(
            f"微信读书拒绝了本次请求（{code}）：可能是临时限流/风控，"
            "也可能只是会话需要处理；上游不会说明是哪一种。"
        )
    raise FetcherError(f"微信读书接口错误 {code}: {msg or code}")


def _article_from_entry(
    entry: dict[str, Any], book_id: str, *, group_time: int = 0
) -> Article | None:
    review = entry.get("review") if isinstance(entry.get("review"), dict) else entry
    review_id = str(review.get("reviewId") or entry.get("reviewId") or "").strip()
    mp_info = review.get("mpInfo") if isinstance(review.get("mpInfo"), dict) else {}
    title = str(review.get("title") or mp_info.get("title") or "").strip()
    if not review_id or not title:
        return None
    publish_at = _to_int(
        mp_info.get("time") or review.get("createTime") or group_time, 0
    )
    return Article(
        review_id=review_id,
        book_id=book_id,
        title=title,
        summary=str(mp_info.get("content") or review.get("content") or ""),
        cover_url=str(mp_info.get("pic_url") or mp_info.get("picUrl") or ""),
        url=article_url_from_mpinfo(mp_info, review),
        publish_at=publish_at,
        original_id=str(mp_info.get("originalId") or ""),
        raw=entry,
    )


def parse_articles_payload(
    payload: dict[str, Any], book_id: str
) -> list[Article]:
    """兼容当前 `/mp/chapters` 和旧版 `/book/articles` 两种信封。"""

    check_weread_error(payload)

    result: list[Article] = []
    data = payload.get("data")
    if isinstance(data, list):
        for entry in data:
            if not isinstance(entry, dict):
                continue
            article = _article_from_entry(entry, book_id)
            if article is not None:
                result.append(article)
        result.sort(key=lambda x: x.publish_at, reverse=True)
        return result

    reviews = payload.get("reviews") or []
    if not isinstance(reviews, list):
        return result
    for group in reviews:
        if not isinstance(group, dict):
            continue
        group_time = _to_int(group.get("createTime"), 0)
        sub_reviews = group.get("subReviews") or []
        if not isinstance(sub_reviews, list):
            continue
        for sub in sub_reviews:
            if not isinstance(sub, dict):
                continue
            article = _article_from_entry(sub, book_id, group_time=group_time)
            if article is not None:
                result.append(article)
    result.sort(key=lambda x: x.publish_at, reverse=True)
    return result


class WeReadMobileClient:
    def __init__(
        self,
        access_token: str,
        vid: str | int,
        *,
        timeout: float = 20.0,
        limiter: PolicyLimiter | None = None,
        version_headers: dict[str, str] | None = None,
    ) -> None:
        if not access_token:
            raise FetcherError("缺少 accessToken")
        if not str(vid).isdigit():
            raise FetcherError("VID 必须是数字")
        self.session = requests.Session()
        self.timeout = timeout
        self.limiter = limiter or PolicyLimiter(2.0)
        headers = {
            "accessToken": access_token,
            "vid": str(vid),
            "User-Agent": MOBILE_UA,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
        }
        if version_headers:
            headers.update(version_headers)
            headers["accessToken"] = access_token
            headers["vid"] = str(vid)
        self.session.headers.update(headers)

    def _get_json(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        self.limiter.wait()
        try:
            response = self.session.get(
                MOBILE_BASE + path, params=params, timeout=self.timeout
            )
        except requests.RequestException as exc:
            raise FetcherError(f"微信读书接口请求失败 {path}: {type(exc).__name__}") from exc
        if response.status_code in {401, 403}:
            raise AuthExpiredError(
                f"HTTP {response.status_code}: 登录状态可能已失效"
            )
        if response.status_code == 429:
            retry_after = None
            raw = response.headers.get("Retry-After")
            if raw and str(raw).strip().isdigit():
                retry_after = int(str(raw).strip())
            raise RiskControlError(
                "HTTP 429: 请求过于频繁", retry_after=retry_after
            )

        payload: dict[str, Any] | None = None
        try:
            candidate = response.json()
            if isinstance(candidate, dict):
                payload = candidate
        except ValueError:
            payload = None

        if payload is not None:
            check_weread_error(payload)

        if not response.ok:
            body_hint = response.text[:200].replace("\n", " ").strip()
            raise FetcherError(
                f"微信读书接口 HTTP {response.status_code} {path}: {body_hint!r}"
            )
        if payload is None:
            raise FetcherError(f"接口返回非 JSON: {response.text[:160]!r}")
        return payload

    def get_info(self, book_id: str) -> dict[str, Any]:
        return self._get_json("/book/info", {"bookId": normalize_book_id(book_id)})

    def get_articles(
        self,
        book_id: str,
        *,
        count: int = 20,
        offset: int | None = None,
        synckey: int = 0,
    ) -> list[Article]:
        """首包用 synckey（不带 offset），翻页用 offset（不带 synckey）。"""

        book_id = normalize_book_id(book_id)
        count = max(1, min(int(count), 50))
        if offset is None:
            params = {
                "bookId": book_id,
                "count": count,
                "synckey": max(int(synckey), 0),
            }
        else:
            params = {
                "bookId": book_id,
                "count": count,
                "offset": max(int(offset), 0),
            }
        return parse_articles_payload(
            self._get_json("/mp/chapters", params), book_id
        )

    def get_review_single(self, review_id: str) -> dict[str, Any]:
        review_id = str(review_id).strip()
        if not review_id:
            raise FetcherError("reviewId 不能为空")
        return self._get_json(
            "/review/single",
            {
                "reviewId": review_id,
                "commentsCount": 10,
                "commentsDirection": 0,
                "likesCount": 10,
                "likesDirection": 0,
                "synckey": 0,
            },
        )

    def resolve_article_url(self, review_id: str) -> str:
        payload = self.get_review_single(review_id)
        review = (
            payload.get("review")
            if isinstance(payload.get("review"), dict)
            else payload
        )
        mp_info = (
            review.get("mpInfo")
            if isinstance(review.get("mpInfo"), dict)
            else {}
        )
        return article_url_from_mpinfo(mp_info, review)


__all__ = [
    "WeReadMobileClient",
    "article_url_from_mpinfo",
    "check_weread_error",
    "is_synthesized_article_url",
    "normalize_book_id",
    "normalize_wechat_url",
    "parse_articles_payload",
    "synthesized_article_url",
]
