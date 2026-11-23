"""终端使用的 `/v1` HTTP 接口。

接口一览（全部需要 `X-API-Key`，`/healthz` 除外）：

- `POST /v1/accounts`         注册公众号（幂等）
- `GET  /v1/articles`         增量拉取：`cursor` 之后的事件（单来源）
- `GET  /v1/articles/latest`  首次订阅：最新 N 篇文章 + 当前游标（单来源）
- `GET  /v1/feed`             **跨来源**聚合信息流（微信 + 官网）
- `GET  /v1/sources`          官网渠道的来源清单（供客户端选学院）

设计原则：
- 读接口只访问本地 SQLite，不碰 wechrss；wechrss 挂了也能查已经入库的数据。
- 写接口（注册公众号）才转发给 wechrss integration API。
- 错误统一成 `{"ok": false, "error": {"code": ..., "message": ...}}`，
  客户端只要看 `code`，不用解析自然语言。
- 游标是 `feed.seq`；没有事件时游标不前进，避免客户端跳过数据。
  （例外：`/v1/feed` 用 `(published_at, article_id)` 复合游标，见 `app.feed`）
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
from app.wechrss_client import WechrssIntegration, WechrssIntegrationError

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
        # Pydantic 的报错很长，只取第一条，够客户端定位参数即可
        errors = exc.errors()
        first = errors[0] if errors else {}
        location = ".".join(str(part) for part in first.get("loc", ()))
        message = str(first.get("msg") or "请求参数不合法")
        if location:
            message = f"{location}: {message}"
        return error_response(400, "bad_request", message)

    @app.exception_handler(sqlite3.Error)
    async def _db_error(request: Request, exc: sqlite3.Error) -> JSONResponse:
        # 数据库忙/被锁/还没建表：不是客户端的错，让它稍后重试
        logger.exception("数据库错误：%s", exc)
        return error_response(503, "not_ready", "本地数据库暂时不可用，请稍后重试")


def require_api_key(config: AppConfig) -> Callable[..., None]:
    """生成一个 FastAPI 依赖：校验 `X-API-Key`。

    用 `compare_digest` 而不是 `==`，避免通过响应时间猜 key。
    """

    def dependency(x_api_key: str | None = Header(default=None, alias="X-API-Key")):
        if not x_api_key or not hmac.compare_digest(
            x_api_key, config.client.api_key
        ):
            raise ApiError(401, "unauthorized", "invalid api key")

    return dependency


class AccountCreateRequest(BaseModel):
    """`POST /v1/accounts` 的请求体。

    link 和 book_id 至少给一个；两个都给时 wechrss 优先用 link。
    name 可选：不给时 wechrss 会从链接解析出的公众号名里取。
    """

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

    允许两种写法：
    - `account_key`（wechrss 的 book_id，如 `MP_WXS_123`）——稳定，推荐；
    - 公众号展示名——方便人手动调用，但可能重名。

    未注册返回 404；重名返回 409，让客户端改用 account_key。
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
                f"公众号「{account}」已从 wechrss 删除；"
                "请重新添加（浏览器端或 POST /v1/accounts）",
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
    """一条事件 + 它对应的文章元数据。

    不返回正文、作者、阅读数/点赞数：终端只需要元数据和链接。
    """

    return {
        "seq": int(row["seq"]),
        "kind": row["kind"],
        "article_id": int(row["article_id"]),
        "review_id": row["dedupe_key"],
        "url": row["url"],
        "url_status": row["url_status"],
        "title": row["title"],
        "summary": row["summary"],
        "summary_status": row["summary_status"],
        "cover_url": row["cover_url"],
        "published_at": row["published_at"],
        "first_seen_at": row["first_seen_at"],
        "updated_at": row["updated_at"],
        "ingested_at": row["ingested_at"],
    }


def _latest_ingested_at(rows: list[sqlite3.Row]) -> str | None:
    """本次返回里最新的入库时间；ISO 8601 字符串可以直接比较。"""

    if not rows:
        return None
    return max(str(row["ingested_at"]) for row in rows)


def _feed_item_payload(row: sqlite3.Row) -> dict[str, Any]:
    """`/v1/feed` 的一条。

    和 `_item_payload` 的区别：
    - 没有 `seq` / `kind`（聚合视图不分事件，只给文章）
    - 多了 `channel` / `account_key` / `account_name`（客户端要显示来源）
    - 多了 `cursor`（下一页要用）
    """
    sort_key = row["sort_key"]
    return {
        "article_id": int(row["article_id"]),
        "channel": row["channel"],
        "account_key": row["account_key"],
        "account_name": row["account_name"],
        "url": row["url"],
        "url_status": row["url_status"],
        "title": row["title"],
        "summary": row["summary"],
        "cover_url": row["cover_url"],
        "author": row["author"],
        "published_at": row["published_at"],
        "first_seen_at": row["first_seen_at"],
        "cursor": make_cursor(sort_key, int(row["article_id"])),
    }


def _check_college(college: str | None) -> str | None:
    """校验学院名。传了但不在名单里 → 400，避免客户端以为自己生效了。"""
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


def _raise_mapped(exc: WechrssIntegrationError) -> None:
    """把 wechrss 的错误翻译成终端能理解的状态码。

    - 参数类（400）原样返回，客户端改请求即可；
    - 链接解析被风控（502 link_resolution_blocked）原样返回，让客户端知道“不是它的问题”；
    - token/回环限制说明我们服务端配置错了，统一 502 wechrss_auth_error；
    - 其余 5xx 当作 wechrss 暂不可用，503 让客户端稍后重试。
    """

    code = exc.code or "wechrss_error"

    if exc.status == 400:
        raise ApiError(400, code, exc.message) from exc

    if code == "link_resolution_blocked":
        raise ApiError(502, code, exc.message) from exc

    if exc.status in (401, 403):
        raise ApiError(502, "wechrss_auth_error", exc.message) from exc

    if exc.status == 413:
        raise ApiError(400, "bad_request", exc.message) from exc

    if code in {"wechrss_busy", "integration_disabled", "unsupported_wechrss_version"}:
        raise ApiError(503, code, exc.message) from exc

    if exc.status >= 500:
        raise ApiError(503, "wechrss_unavailable", exc.message) from exc

    raise ApiError(502, "wechrss_error", exc.message) from exc


def build_router(
    config: AppConfig,
    integration: WechrssIntegration,
) -> APIRouter:
    router = APIRouter()
    auth = Depends(require_api_key(config))

    @router.post("/v1/accounts", dependencies=[auth])
    def create_account(body: AccountCreateRequest) -> dict[str, Any]:
        """注册公众号：转发给 wechrss，成功后同步到本地 account 表。

        幂等：已经注册过的号再调用会返回 `status="exists"`，不会报错。
        wechrss 的 scheduler 会在下一次轮询时开始抓这个号；
        我们这边的 ingest worker 最迟 30 秒后把文章入库。
        """

        channel = _check_channel(body.channel)
        link = _clean(body.link)
        book_id = _clean(body.book_id)
        name = _clean(body.name)

        if not link and not book_id:
            raise ApiError(
                400,
                "bad_request",
                "需要 link 或 book_id 之一",
            )

        try:
            result = integration.add_account(
                link=link,
                book_id=book_id,
                name=name,
            )
        except WechrssIntegrationError as exc:
            logger.warning(
                "wechrss 添加公众号失败：status=%s code=%s message=%s",
                exc.status,
                exc.code,
                exc.message,
            )
            _raise_mapped(exc)

        account = result.get("account")
        if not isinstance(account, dict):
            raise ApiError(
                502, "wechrss_bad_response", "wechrss 返回里缺少 account"
            )

        account_key = str(account.get("book_id") or "").strip()
        if not account_key:
            raise ApiError(
                502, "wechrss_bad_response", "wechrss 返回里缺少 book_id"
            )

        display_name = str(account.get("name") or account_key).strip() or account_key

        conn = connect(config.paths.db_file)
        try:
            _, created = upsert_account(
                conn, channel, account_key, display_name, now_iso()
            )
            conn.commit()
        finally:
            conn.close()

        return {
            "ok": True,
            "status": result.get("status", "exists"),
            "account": {
                "channel": channel,
                "key": account_key,
                "name": display_name,
            },
            # 本地是否新建了 account 行；对客户端意义不大，方便调试
            "created_locally": created,
            # wechrss 的账号状态：风控/登录失效时客户端可以提示用户
            "account_issue": result.get("account_issue"),
            "sync": account.get("sync"),
            "wechrss_version": result.get("wechrss_version"),
        }

    @router.get("/v1/articles", dependencies=[auth])
    def list_articles(
        account: str = Query(..., min_length=1, description="account_key 或公众号名"),
        channel: str = Query("wechat"),
        cursor: int = Query(0, ge=0, description="上次返回的 next_cursor"),
        limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    ) -> dict[str, Any]:
        """增量拉取 `feed.seq > cursor` 的事件，按 seq 升序。

        同一篇文章可能有 `new` 和后续 `updated` 多条事件；
        客户端按 `article_id` upsert 即可，不需要自己判重。
        """

        channel = _check_channel(channel)

        conn = connect(config.paths.db_file)
        try:
            account_row = _resolve_account(conn, channel, account)
            account_id = int(account_row["id"])
            latest_seq = max_feed_seq(conn, account_id)

            # 游标比当前最大 seq 还大，说明客户端拿的是旧库/别的库的游标。
            # 直接跳过会静默丢数据，所以要求客户端重新 latest。
            if cursor > latest_seq:
                raise ApiError(
                    410,
                    "cursor_gone",
                    f"游标 {cursor} 超过当前最大游标 {latest_seq}，"
                    "请重新调用 /v1/articles/latest",
                )

            # 多取一条判断 has_more，不额外查 count
            rows = select_feed_events(conn, account_id, cursor, limit + 1)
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
        """首次订阅：返回最新 N 篇**不同的文章**，并把游标推到当前最大值。

        注意：这个接口适合“从现在开始订阅”。客户端离线期间新增很多文章时，
        这里只给最新 N 篇；要完整历史必须从 `cursor=0` 走增量接口补拉。
        """

        channel = _check_channel(channel)

        conn = connect(config.paths.db_file)
        try:
            account_row = _resolve_account(conn, channel, account)
            account_id = int(account_row["id"])
            latest_seq = max_feed_seq(conn, account_id)

            # 每篇取最后一次事件；多取一条判断“还有没有更早的文章”
            rows = select_latest_articles(conn, account_id, limit + 1)
            has_older = len(rows) > limit
            if has_older:
                # 内层按 seq 倒序取 N+1 篇，外层升序；多出来的是最旧的一篇
                rows = rows[1:]

            return {
                "ok": True,
                "account": _account_payload(account_row),
                "count": len(rows),
                "items": [_item_payload(row) for row in rows],
                # 即使没有文章，cursor 也是 0；有文章时是当前最大 seq
                "cursor": latest_seq,
                "has_older": has_older,
                "latest_ingested_at": _latest_ingested_at(rows),
            }
        finally:
            conn.close()

    @router.get("/v1/feed", dependencies=[auth])
    def aggregated_feed(
        channel: str | None = Query(
            None, description="wechat / site；不传表示全部渠道"
        ),
        account: str | None = Query(
            None, description="逗号分隔的 account_key；不传表示全部来源"
        ),
        cursor: str | None = Query(
            None, description="上一页最后一条的 cursor；不传从最新开始"
        ),
        limit: int = Query(20, ge=1, le=MAX_LIMIT),
    ) -> dict[str, Any]:
        """跨来源聚合信息流。

        ## 为什么需要它

        `/v1/articles` 是单来源的。官网渠道一个栏目一个 account，
        用户选了学院后要合并 7 个来源；客户端自己发 7 次请求再排序
        既慢又容易错。

        ## 游标

        `(published_at, article_id)` 复合游标，见 `app.feed`。
        非法游标**不报错**，当作从头开始 —— 游标是客户端存的，
        格式坏了不该给用户看错误页。

        ## 关注筛选

        `channel` 和 `account` 可以叠加。比如：
        - `channel=site` → 只看官网
        - `channel=site&account=computer-12269` → 只看计算机学院
        """

        if channel is not None:
            channel = _check_channel(channel)

        account_keys: list[str] | None = None
        if account:
            account_keys = [a.strip() for a in account.split(",") if a.strip()]
            if not account_keys:
                raise ApiError(400, "bad_request", "account 不能为空字符串")

        conn = connect(config.paths.db_file)
        try:
            # 多取一条判断还有没有下一页
            rows = select_feed(
                conn,
                channel=channel,
                account_keys=account_keys,
                cursor=parse_cursor(cursor),
                limit=limit + 1,
            )
            has_more = len(rows) > limit
            rows = rows[:limit]

            next_cursor = (
                _feed_item_payload(rows[-1])["cursor"] if rows else None
            )

            return {
                "ok": True,
                "count": len(rows),
                "items": [_feed_item_payload(row) for row in rows],
                "next_cursor": next_cursor,
                "has_more": has_more,
                "total": count_feed(
                    conn, channel=channel, account_keys=account_keys
                ),
            }
        finally:
            conn.close()

    @router.get("/v1/posts", dependencies=[auth])
    def list_posts(
        channel: str | None = Query(
            None, description="wechat / site；不传表示全部"
        ),
        account: str | None = Query(None, description="逗号分隔的部门/公众号 key"),
        cursor: str | None = Query(None, description="上一页的 next_cursor"),
        limit: int = Query(20, ge=1, le=MAX_LIMIT),
    ) -> dict[str, Any]:
        """**动态流**：主界面用的接口。

        ## 服务端不做分类

        分类、概括、记忆全部在**客户端**做（用户自己的 DeepSeek key）。
        服务端只提供：文章 + 发送人 + 正文。

        理由（用户原话）：
        「AI 是用户在用，我们只是提供文章来源与告知。」

        ## 和 `/v1/feed` 的区别

        | | /v1/feed | /v1/posts |
        |---|---|---|
        | 定位 | 原始事件流（带 seq/kind） | 动态流 |
        | 发送人 | account_key 裸字段 | 结构化 sender |
        | 用法 | 增量同步 | 列表展示 |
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
                limit=limit,
            )
            items = [post_payload(row) for row in rows]

            has_more = False
            if items:
                more = select_posts(
                    conn,
                    channel=channel,
                    account_keys=account_keys,
                    cursor=parse_cursor(items[-1]["cursor"]),
                    limit=1,
                )
                has_more = bool(more)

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

    @router.get("/v1/posts/{post_id}", dependencies=[auth])
    def get_post(post_id: str) -> dict[str, Any]:
        """单条动态（含正文全文）。

        列表页不返回 `body`（几 KB 一条），阅读页点开才取。

        客户端拿到全文后自己做 AI 分析 —— 服务端不参与。
        """
        from app.article_body import ensure_body_column
        from app.posts import post_payload

        if not post_id.startswith("article:"):
            raise ApiError(400, "bad_request", "目前只有 article:<id> 形式")
        try:
            article_id = int(post_id.split(":", 1)[1])
        except ValueError:
            raise ApiError(400, "bad_request", "文章 id 不是数字")

        conn = connect(config.paths.db_file)
        try:
            ensure_body_column(conn)
            row = conn.execute(
                """
                SELECT a.id AS article_id, a.url, a.url_status, a.title,
                       a.summary, a.cover_url, a.author, a.published_at,
                       a.first_seen_at, a.body AS body,
                       ac.channel, ac.account_key, ac.display_name AS account_name,
                       COALESCE(a.published_at, a.first_seen_at) AS sort_key
                FROM article a
                JOIN account ac ON ac.id = a.account_id
                WHERE a.id = ?
                """,
                (article_id,),
            ).fetchone()
            if row is None:
                raise ApiError(404, "not_found", "没有这篇文章")

            payload = post_payload(row)
            payload["body"] = row["body"]
            return {"ok": True, "post": payload}
        finally:
            conn.close()

    @router.get("/v1/sources", dependencies=[auth])
    def list_sources(
        channel: str = Query("site", description="目前只有 site 有意义"),
    ) -> dict[str, Any]:
        """可订阅单位清单。

        对官网渠道，**一个部门 = 一个可订阅单位**，和"一个公众号"同级。
        客户端用它在订阅界面渲染列表。
        """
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
                    # 校级部门：永远默认订阅，不参与"选学院"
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
