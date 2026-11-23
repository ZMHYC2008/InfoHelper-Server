"""终端使用的 `/v1` HTTP 接口。

接口一览（全部需要 `X-API-Key`，`/healthz` 除外）：

- `POST /v1/accounts`         注册公众号（幂等）
- `GET  /v1/articles`         增量拉取：`cursor` 之后的事件（单来源）
- `GET  /v1/articles/latest`  首次订阅：最新 N 篇文章 + 当前游标（单来源）
- `GET  /v1/feed`             **跨来源**聚合信息流（微信 + 官网）
- `GET  /v1/posts`            动态流（主界面）
- `GET  /v1/posts/{key}`      单条动态（不含正文，正文由客户端抓）
- `GET  /v1/sources`          可订阅单位清单

设计原则：
- 读接口只访问本地 SQLite，不碰外部服务；写接口（注册公众号）才转发。
- 错误统一成 `{"ok": false, "error": {"code": ..., "message": ...}}`。
- 身份：`account_key`（稳定业务键）+ `article_key`
  （`<channel>:<account_key>:<dedupe_key>`），没有自增 id。
- 游标：单来源是 `feed.seq`；聚合/动态流是 `(published_at, article_key)`。
"""

from __future__ import annotations

import hmac
import logging
import sqlite3
from typing import Any, Callable

from fastapi import APIRouter, Depends, FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.config import AppConfig
from app.db import (
    connect,
    find_account,
    find_accounts_by_name,
    get_article,
    list_accounts_with_counts,
    max_feed_seq,
    now_iso,
    select_feed_events,
    select_latest_articles,
    upsert_account,
)
from app.feed import (
    count_feed,
    list_site_sources,
    make_cursor,
    parse_cursor,
    select_feed,
)
from app.wechat.client import normalize_book_id
from app.wechat.errors import FetcherError
from app.wechat.identity import ArticleIdentityError, resolve_article_identity

logger = logging.getLogger("infohelper.api")

DEFAULT_LIMIT = 10
MAX_LIMIT = 200
SUPPORTED_CHANNELS = {"wechat", "site"}


class ApiError(Exception):
    """业务错误：路由里抛出，由统一的异常处理器转成 JSON。"""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def error_response(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"ok": False, "error": {"code": code, "message": message}},
    )


def install_error_handlers(app: FastAPI) -> None:
    """把 ApiError / 参数校验错误 / SQLite 错误统一成固定 JSON 形状。"""

    @app.exception_handler(ApiError)
    async def _api_error(request: Request, exc: ApiError) -> JSONResponse:
        return error_response(exc.status, exc.code, exc.message)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        errors = exc.errors()
        first = errors[0] if errors else {}
        location = ".".join(str(part) for part in first.get("loc", ()))
        message = str(first.get("msg") or "请求参数不合法")
        if location:
            message = f"{location}: {message}"
        return error_response(400, "bad_request", message)

    @app.exception_handler(sqlite3.Error)
    async def _db_error(request: Request, exc: sqlite3.Error) -> JSONResponse:
        logger.exception("数据库错误：%s", exc)
        return error_response(503, "not_ready", "本地数据库暂时不可用，请稍后重试")


def require_api_key(config: AppConfig) -> Callable[..., None]:
    """生成一个 FastAPI 依赖：校验 `X-API-Key`（常量时间比较）。"""

    def dependency(x_api_key: str | None = Header(default=None, alias="X-API-Key")):
        if not x_api_key or not hmac.compare_digest(
            x_api_key, config.client.api_key
        ):
            raise ApiError(401, "unauthorized", "invalid api key")

    return dependency


class AccountCreateRequest(BaseModel):
    """`POST /v1/accounts` 的请求体：link 和 book_id 至少给一个。"""

    channel: str = "wechat"
    link: str | None = None
    book_id: str | None = None
    name: str | None = None


def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value or None


def _check_channel(channel: str) -> str:
    normalized = (channel or "").strip().lower()
    if normalized not in SUPPORTED_CHANNELS:
        raise ApiError(
            400,
            "unsupported_channel",
            f"不支持的渠道：{channel}；目前只支持 {sorted(SUPPORTED_CHANNELS)}",
        )
    return normalized


def _resolve_account(
    conn: sqlite3.Connection,
    channel: str,
    account: str,
) -> sqlite3.Row:
    """把客户端传的 `account` 解析成一行 account。

    允许 `account_key`（稳定，推荐）或展示名（可能重名）。
    """

    account = (account or "").strip()
    if not account:
        raise ApiError(400, "bad_request", "account 不能为空")

    row = find_account(conn, channel, account)
    if row is not None:
        if not row["active"]:
            raise ApiError(
                404,
                "account_not_registered",
                f"公众号「{account}」已删除；请重新添加（浏览器端或 POST /v1/accounts）",
            )
        return row

    matches = find_accounts_by_name(conn, channel, account)
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise ApiError(
            409,
            "account_ambiguous",
            f"公众号名「{account}」对应多个账号，请改用 account_key",
        )

    raise ApiError(
        404,
        "account_not_registered",
        f"公众号「{account}」还没有注册；请先调用 POST /v1/accounts",
    )


def _account_payload(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "channel": row["channel"],
        "key": row["account_key"],
        "name": row["display_name"],
    }


def _item_payload(row: sqlite3.Row) -> dict[str, Any]:
    """一条事件 + 它对应的文章元数据。"""

    return {
        "seq": int(row["seq"]),
        "kind": row["kind"],
        "article_key": row["article_key"],
        "review_id": row["dedupe_key"],
        "url": row["url"],
        "url_status": row["url_status"],
        "title": row["title"],
        "summary": row["summary"],
        "summary_status": row["summary_status"],
        "cover_url": row["cover_url"],
        "published_at": row["published_at"],
        "first_seen_at": row["first_seen_at"],
        "ingested_at": row["ingested_at"],
    }


def _latest_ingested_at(rows: list[sqlite3.Row]) -> str | None:
    if not rows:
        return None
    return max(str(row["ingested_at"]) for row in rows)


def _feed_item_payload(row: sqlite3.Row) -> dict[str, Any]:
    sort_key = row["sort_key"]
    return {
        "article_key": row["article_key"],
        "channel": row["channel"],
        "account_key": row["account_key"],
        "account_name": row["account_name"],
        "url": row["url"],
        "url_status": row["url_status"],
        "title": row["title"],
        "summary": row["summary"],
        "cover_url": row["cover_url"],
        "published_at": row["published_at"],
        "first_seen_at": row["first_seen_at"],
        "cursor": make_cursor(sort_key, str(row["article_key"])),
    }


def _check_college(college: str | None) -> str | None:
    """校验学院名；传了但不在名单里 → 400。"""

    if not college:
        return None
    from app.hdusite.sources import COLLEGES

    if college not in COLLEGES:
        raise ApiError(
            400,
            "unknown_college",
            f"未知学院：{college}；可用值见 GET /v1/sources",
        )
    return college


def build_router(config: AppConfig) -> APIRouter:
    router = APIRouter()
    auth = Depends(require_api_key(config))

    @router.post("/v1/accounts", dependencies=[auth])
    def create_account(body: AccountCreateRequest) -> dict[str, Any]:
        """注册公众号（内化，不再转发 wechrss）。幂等。

        - 传 `book_id`：规范化为 `MP_WXS_<数字>`；
        - 传 `link`：解析出公众号 ID（长链零网络，短链抓一次页面）；
        - 写本地 account，同步 worker 会抓文章。
        """

        channel = _check_channel(body.channel)
        if channel != "wechat":
            raise ApiError(
                400,
                "unsupported_channel",
                "目前只支持通过此接口注册微信渠道；官网来源由服务端配置",
            )
        link = _clean(body.link)
        book_id = _clean(body.book_id)
        name = _clean(body.name)

        if not link and not book_id:
            raise ApiError(400, "bad_request", "需要 link 或 book_id 之一")

        if book_id:
            try:
                account_key = normalize_book_id(book_id)
            except FetcherError as exc:
                raise ApiError(400, "invalid_book_id", str(exc)) from exc
            display_name = name or account_key
        else:
            try:
                identity = resolve_article_identity(link or "")
            except ArticleIdentityError as exc:
                raise ApiError(400, "invalid_link", str(exc)) from exc
            account_key = identity.book_id
            display_name = name or identity.account_name or account_key

        conn = connect(config.paths.db_file)
        try:
            created = upsert_account(
                conn, channel, account_key, display_name, now_iso()
            )
            conn.commit()
        finally:
            conn.close()

        return {
            "ok": True,
            "status": "added" if created else "exists",
            "account": {
                "channel": channel,
                "key": account_key,
                "name": display_name,
            },
            "created_locally": created,
        }

    @router.get("/v1/articles", dependencies=[auth])
    def list_articles(
        account: str = Query(..., min_length=1, description="account_key 或公众号名"),
        channel: str = Query("wechat"),
        cursor: int = Query(0, ge=0, description="上次返回的 next_cursor"),
        limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    ) -> dict[str, Any]:
        """增量拉取 `feed.seq > cursor` 的事件，按 seq 升序。"""

        channel = _check_channel(channel)

        conn = connect(config.paths.db_file)
        try:
            account_row = _resolve_account(conn, channel, account)
            key = str(account_row["account_key"])
            latest_seq = max_feed_seq(conn, channel, key)

            if cursor > latest_seq:
                raise ApiError(
                    410,
                    "cursor_gone",
                    f"游标 {cursor} 超过当前最大游标 {latest_seq}，"
                    "请重新调用 /v1/articles/latest",
                )

            rows = select_feed_events(conn, channel, key, cursor, limit + 1)
            has_more = len(rows) > limit
            rows = rows[:limit]
            next_cursor = int(rows[-1]["seq"]) if rows else cursor

            return {
                "ok": True,
                "account": _account_payload(account_row),
                "count": len(rows),
                "items": [_item_payload(row) for row in rows],
                "next_cursor": next_cursor,
                "has_more": has_more,
                "latest_ingested_at": _latest_ingested_at(rows),
            }
        finally:
            conn.close()

    @router.get("/v1/articles/latest", dependencies=[auth])
    def latest_articles(
        account: str = Query(..., min_length=1, description="account_key 或公众号名"),
        channel: str = Query("wechat"),
        limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    ) -> dict[str, Any]:
        """首次订阅：返回最新 N 篇不同文章，并把游标推到当前最大值。"""

        channel = _check_channel(channel)

        conn = connect(config.paths.db_file)
        try:
            # 用同一个 WAL 读快照，避免同步恰好在游标与文章两次读取间提交。
            conn.execute("BEGIN")
            account_row = _resolve_account(conn, channel, account)
            key = str(account_row["account_key"])
            latest_seq = max_feed_seq(conn, channel, key)

            rows = select_latest_articles(conn, channel, key, limit + 1)
            has_older = len(rows) > limit
            if has_older:
                rows = rows[1:]

            return {
                "ok": True,
                "account": _account_payload(account_row),
                "count": len(rows),
                "items": [_item_payload(row) for row in rows],
                "cursor": latest_seq,
                "has_older": has_older,
                "latest_ingested_at": _latest_ingested_at(rows),
            }
        finally:
            conn.close()

    @router.get("/v1/feed", dependencies=[auth])
    def aggregated_feed(
        channel: str | None = Query(None, description="wechat / site；不传表示全部"),
        account: str | None = Query(None, description="逗号分隔的 account_key"),
        cursor: str | None = Query(None, description="上一页最后一条的 cursor"),
        limit: int = Query(20, ge=1, le=MAX_LIMIT),
    ) -> dict[str, Any]:
        """跨来源聚合信息流：`(published_at, article_key)` 复合游标。"""

        if channel is not None:
            channel = _check_channel(channel)

        account_keys: list[str] | None = None
        if account:
            account_keys = [a.strip() for a in account.split(",") if a.strip()]
            if not account_keys:
                raise ApiError(400, "bad_request", "account 不能为空字符串")

        conn = connect(config.paths.db_file)
        try:
            rows = select_feed(
                conn,
                channel=channel,
                account_keys=account_keys,
                cursor=parse_cursor(cursor),
                limit=limit + 1,
            )
            has_more = len(rows) > limit
            rows = rows[:limit]
            next_cursor = _feed_item_payload(rows[-1])["cursor"] if rows else None

            return {
                "ok": True,
                "count": len(rows),
                "items": [_feed_item_payload(row) for row in rows],
                "next_cursor": next_cursor,
                "has_more": has_more,
                "total": count_feed(conn, channel=channel, account_keys=account_keys),
            }
        finally:
            conn.close()

    @router.get("/v1/posts", dependencies=[auth])
    def list_posts(
        channel: str | None = Query(None, description="wechat / site；不传表示全部"),
        account: str | None = Query(None, description="逗号分隔的部门/公众号 key"),
        cursor: str | None = Query(None, description="上一页的 next_cursor"),
        limit: int = Query(20, ge=1, le=MAX_LIMIT),
    ) -> dict[str, Any]:
        """动态流：主界面用的接口。

        服务端不做分类；`id` 是 `article_key`，稳定。
        """

        from app.posts import post_payload, post_stats, select_posts

        if channel is not None:
            channel = _check_channel(channel)

        account_keys: list[str] | None = None
        if account:
            account_keys = [a.strip() for a in account.split(",") if a.strip()]

        conn = connect(config.paths.db_file)
        try:
            rows = select_posts(
                conn,
                channel=channel,
                account_keys=account_keys,
                cursor=parse_cursor(cursor),
                limit=limit + 1,
            )
            has_more = len(rows) > limit
            items = [post_payload(row) for row in rows[:limit]]

            return {
                "ok": True,
                "count": len(items),
                "items": items,
                "next_cursor": items[-1]["cursor"] if items else None,
                "has_more": has_more,
                "stats": post_stats(conn),
            }
        finally:
            conn.close()

    @router.get("/v1/posts/{post_key}", dependencies=[auth])
    def get_post(post_key: str) -> dict[str, Any]:
        """单条动态（不含正文；正文由客户端自己抓）。"""

        from app.posts import post_payload

        conn = connect(config.paths.db_file)
        try:
            row = get_article(conn, post_key)
            if row is None:
                raise ApiError(404, "not_found", "没有这篇文章")
            return {"ok": True, "post": post_payload(row)}
        finally:
            conn.close()

    @router.get("/v1/accounts", dependencies=[auth])
    def list_accounts_api(
        channel: str | None = Query(
            None, description="wechat / site；不传表示全部"
        ),
    ) -> dict[str, Any]:
        """账号清单：客户端渲染"有哪些来源、叫什么、图标是什么"。

        比 `/v1/sources` 更完整：包含头像、启用状态、每号同步周期和最近同步时间。
        `/v1/sources` 仍保留给"官网学院选择"场景。
        """

        if channel is not None:
            channel = _check_channel(channel)

        conn = connect(config.paths.db_file)
        try:
            rows = list_accounts_with_counts(conn, channel)
            items = []
            for row in rows:
                kind = row["kind"] or (
                    "公众号" if row["channel"] == "wechat" else "部门"
                )
                items.append(
                    {
                        "key": row["account_key"],
                        "channel": row["channel"],
                        "kind": kind,
                        "name": row["display_name"],
                        "avatar_url": row["avatar_url"],
                        "active": bool(row["active"]),
                        "enabled": bool(row["enabled"]),
                        "articles": int(row["articles"]),
                        "sync_interval_minutes": int(
                            row["sync_interval_minutes"]
                        ),
                        "last_synced_at": row["last_synced_at"],
                        "next_sync_at": row["next_sync_at"],
                    }
                )
            return {
                "ok": True,
                "channel": channel,
                "count": len(items),
                "items": items,
            }
        finally:
            conn.close()

    @router.get("/v1/sources", dependencies=[auth])
    def list_sources(
        channel: str = Query("site", description="目前只有 site 有意义"),
    ) -> dict[str, Any]:
        """可订阅单位清单：一个部门 = 一个可订阅单位。"""

        from app.hdusite.sources import ALL_DEPARTMENTS, COLLEGES

        channel = _check_channel(channel)

        conn = connect(config.paths.db_file)
        try:
            if channel == "site":
                rows = list_site_sources(conn)
                by_key = {r["account_key"]: r for r in rows}

                items = []
                for dept in ALL_DEPARTMENTS:
                    row = by_key.get(dept.key)
                    items.append(
                        {
                            "account_key": dept.key,
                            "name": dept.name,
                            "college": dept.college,
                            "is_college": dept.is_college,
                            "active": bool(row["active"]) if row else False,
                            "articles": int(row["articles"]) if row else 0,
                        }
                    )

                return {
                    "ok": True,
                    "channel": channel,
                    "colleges": COLLEGES,
                    "defaults": [d.key for d in ALL_DEPARTMENTS if not d.is_college],
                    "items": items,
                }

            rows = conn.execute(
                "SELECT * FROM account WHERE channel = ? ORDER BY display_name",
                (channel,),
            ).fetchall()
            return {
                "ok": True,
                "channel": channel,
                "colleges": [],
                "defaults": [],
                "items": [
                    {
                        "account_key": row["account_key"],
                        "name": row["display_name"],
                        "college": None,
                        "is_college": False,
                        "active": bool(row["active"]),
                        "articles": 0,
                    }
                    for row in rows
                ],
            }
        finally:
            conn.close()

    return router
