"""wechrss Integration API（WechRss 4.2.0，仅本机）。

放在 wechrss 根目录，由 web_app.main() 的一个小 hook 包在 WSGI 外面。
只暴露两个端点：
  POST /api/integration/accounts
  GET  /api/integration/accounts

不修改 wechrss 核心，不启动第二个 Scheduler。
"""

from __future__ import annotations

import hmac
import json
import os
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote

import requests

from article_identity import ArticleIdentityError, resolve_article_identity
from experience import source_health
from service import AppDB, CredentialStore, Scheduler, SyncService
from wechat_mp_fetcher import (
    AuthExpiredError,
    FetcherError,
    RiskControlError,
    article_url_from_mpinfo,
    normalize_book_id,
)

BASE_DIR = Path(__file__).resolve().parent
VERSION = (BASE_DIR / "VERSION").read_text(encoding="utf-8").strip()

MAX_BODY = 1_048_576
MAX_META_IDS = 5
ALLOWED_REMOTE = {"127.0.0.1", "::1", "::ffff:127.0.0.1"}

# /api/integration/accounts/<book_id> 或 /api/integration/accounts/<book_id>/sync
ACCOUNT_PATH = re.compile(r"^/api/integration/accounts/([^/]+)(?:/(sync))?$")

_STATUS_TEXT = {
    200: "OK",
    201: "Created",
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    409: "Conflict",
    413: "Payload Too Large",
    500: "Internal Server Error",
    502: "Bad Gateway",
    503: "Service Unavailable",
}


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _json_response(start_response, status: int, payload: dict[str, Any]):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = [
        ("Content-Type", "application/json; charset=utf-8"),
        ("Content-Length", str(len(body))),
        ("Cache-Control", "no-store"),
    ]
    start_response(f"{status} {_STATUS_TEXT.get(status, 'OK')}", headers)
    return [body]


class IntegrationAPI:
    def __init__(
        self,
        db: AppDB,
        credentials: CredentialStore,
        service: SyncService,
        scheduler: Scheduler,
    ):
        self.db = db
        self.credentials = credentials
        self.service = service
        self.scheduler = scheduler
        self.token = os.getenv("WECHAT_MP_INTEGRATION_TOKEN", "").strip()
        self.allow_remote = os.getenv("WECHAT_MP_INTEGRATION_ALLOW_REMOTE", "0") == "1"
        self._write_lock = threading.Lock()
        self._meta_lock = threading.Lock()
        self.supported = self._check_supported()

    def _check_supported(self) -> bool:
        if VERSION != "4.2.0":
            return False
        required_db = ("list_sources", "add_source", "get_setting")
        return all(hasattr(self.db, name) for name in required_db) and hasattr(
            self.service, "account_issue"
        )

    def __call__(self, environ, start_response):
        try:
            self._check_auth(environ)
            if not self.supported:
                raise ApiError(
                    503,
                    "unsupported_wechrss_version",
                    f"wechrss {VERSION} 不受支持；需要 4.2.0",
                )

            method = environ.get("REQUEST_METHOD", "GET").upper()
            path = environ.get("PATH_INFO", "")

            if path == "/api/integration/status":
                if method != "GET":
                    raise ApiError(405, "method_not_allowed", "只支持 GET")
                return self._get_status(start_response)

            if path == "/api/integration/articles/meta":
                if method != "POST":
                    raise ApiError(405, "method_not_allowed", "只支持 POST")
                return self._post_article_meta(environ, start_response)

            if path == "/api/integration/accounts":
                if method == "GET":
                    return self._get_accounts(start_response)
                if method == "POST":
                    return self._post_accounts(environ, start_response)
                raise ApiError(405, "method_not_allowed", "只支持 GET/POST")

            match = ACCOUNT_PATH.fullmatch(path)
            if match:
                # book_id 是 ASCII；unquote 只是为了兼容调用方编码
                book_id = unquote(match.group(1))
                action = match.group(2)

                if action == "sync":
                    if method != "POST":
                        raise ApiError(405, "method_not_allowed", "只支持 POST")
                    return self._post_sync(book_id, start_response)

                if method == "GET":
                    return self._get_account(book_id, start_response)
                if method == "PATCH":
                    return self._patch_account(environ, book_id, start_response)
                if method == "DELETE":
                    return self._delete_account(environ, book_id, start_response)
                raise ApiError(405, "method_not_allowed", "只支持 GET/PATCH/DELETE")

            raise ApiError(404, "not_found", "未知的 integration 路径")
        except ApiError as exc:
            return _json_response(
                start_response,
                exc.status,
                {"ok": False, "error": {"code": exc.code, "message": exc.message}},
            )
        except Exception as exc:  # noqa: BLE001
            # 不把 traceback 返回给调用方
            return _json_response(
                start_response,
                500,
                {
                    "ok": False,
                    "error": {
                        "code": "internal_error",
                        "message": str(exc)[:300],
                    },
                },
            )

    def _check_auth(self, environ) -> None:
        if not self.token:
            raise ApiError(
                503,
                "integration_disabled",
                "WECHAT_MP_INTEGRATION_TOKEN 未配置",
            )
        if not self.allow_remote:
            remote = str(environ.get("REMOTE_ADDR", ""))
            if remote not in ALLOWED_REMOTE:
                raise ApiError(403, "loopback_only", "只允许本机访问")
        supplied = str(environ.get("HTTP_X_INTEGRATION_TOKEN", ""))
        if not hmac.compare_digest(supplied, self.token):
            raise ApiError(401, "unauthorized", "X-Integration-Token 无效")

    def _read_json(self, environ) -> dict[str, Any]:
        try:
            length = int(environ.get("CONTENT_LENGTH") or 0)
        except ValueError as exc:
            raise ApiError(400, "bad_request", "Content-Length 非法") from exc
        if length <= 0:
            raise ApiError(400, "bad_request", "请求体为空")
        if length > MAX_BODY:
            raise ApiError(413, "payload_too_large", "请求体超过 1 MB")

        raw = environ["wsgi.input"].read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ApiError(400, "bad_request", f"JSON 解析失败：{exc}") from exc
        if not isinstance(data, dict):
            raise ApiError(400, "bad_request", "请求体必须是 JSON 对象")
        return data

    @staticmethod
    def _source_item(source) -> dict[str, Any]:
        return {
            "source_id": source.id,
            "book_id": source.book_id,
            "name": source.name or source.book_id,
            "enabled": bool(source.enabled),
            "article_count": int(source.article_count or 0),
            "last_status": source.last_status,
            "last_error": source.last_error,
            "last_sync_at": source.last_sync_at,
            "next_sync_at": source.next_sync_at,
            "last_success_at": source.last_success_at,
            "last_new_at": source.last_new_at,
            "sync_interval_minutes": source.sync_interval_minutes,
            "created_at": source.created_at,
            "updated_at": source.updated_at,
        }

    @staticmethod
    def _parse_review_meta(review_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """从 `/review/single` 的返回里提取我们需要的元数据。

        与 bridge 的解析保持一致；不写 wechrss 数据库。
        """

        review = payload.get("review")
        if not isinstance(review, dict):
            review = payload
        mp = review.get("mpInfo")
        if not isinstance(mp, dict):
            mp = {}

        summary = str(mp.get("content") or "").strip()
        mp_name = str(mp.get("mp_name") or mp.get("mpName") or "").strip()
        url = article_url_from_mpinfo(mp, review)
        publish_at = mp.get("time") or review.get("createTime") or None
        cover_url = str(mp.get("pic_url") or mp.get("picUrl") or "").strip()
        original_id = str(mp.get("originalId") or "").strip()

        return {
            "ok": True,
            "review_id": review_id,
            "summary": summary,
            "mp_name": mp_name,
            "url": url,
            "publish_at": int(publish_at) if publish_at else None,
            "cover_url": cover_url,
            "original_id": original_id,
        }

    def _post_article_meta(self, environ, start_response):
        """按 review_id 读取单篇/少量文章的摘要与原文链接。

        这是我们 enrich worker 的正式 API，替代子进程 bridge：
        - 复用 SyncService 的共享限速器，不形成第二路并发；
        - 不自动续期；遇到 auth_expired/risk_control 直接 409，让调用方暂停；
        - 不写 wechrss 数据库，只返回数据。
        """

        body = self._read_json(environ)
        raw_ids = body.get("review_ids")
        if not isinstance(raw_ids, list) or not raw_ids:
            raise ApiError(
                400, "bad_request", "review_ids 必须是非空数组"
            )

        review_ids = [
            str(item).strip() for item in raw_ids if str(item).strip()
        ]
        if not review_ids:
            raise ApiError(400, "bad_request", "review_ids 不能为空")
        if len(review_ids) > MAX_META_IDS:
            raise ApiError(
                400,
                "too_many_review_ids",
                f"一次最多 {MAX_META_IDS} 个 review_id",
            )

        issue = self.service.account_issue()
        if issue in {"auth_expired", "risk_control"}:
            raise ApiError(
                409,
                "account_issue",
                f"账号状态为 {issue}，请先处理登录/风控",
            )

        if not self.credentials.status()["configured"]:
            raise ApiError(
                409, "not_configured", "请先连接微信读书账号"
            )

        items: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []

        # 一次请求内串行；跨请求由 service 的共享 RateLimiter 串行。
        with self._meta_lock:
            try:
                client = self.service.meta_client()
            except FetcherError as exc:
                raise ApiError(409, "not_configured", str(exc)) from exc
            except Exception as exc:
                raise ApiError(
                    503, "wechrss_unavailable", f"无法创建微信读书客户端：{exc}"
                ) from exc

            for review_id in review_ids:
                try:
                    payload = client.get_review_single(review_id)
                except AuthExpiredError as exc:
                    self.db.set_setting("account_issue", "auth_expired")
                    raise ApiError(409, "account_issue", str(exc)) from exc
                except RiskControlError as exc:
                    self.db.set_setting("account_issue", "risk_control")
                    raise ApiError(409, "account_issue", str(exc)) from exc
                except requests.RequestException as exc:
                    raise ApiError(
                        502, "network_error", f"微信读书网络错误：{exc}"
                    ) from exc
                except FetcherError as exc:
                    errors.append(
                        {
                            "ok": False,
                            "review_id": review_id,
                            "error": "fetcher_error",
                            "message": str(exc),
                        }
                    )
                    continue
                except Exception as exc:  # noqa: BLE001
                    errors.append(
                        {
                            "ok": False,
                            "review_id": review_id,
                            "error": "unexpected",
                            "message": str(exc)[:300],
                        }
                    )
                    continue

                try:
                    items.append(self._parse_review_meta(review_id, payload))
                except Exception as exc:  # noqa: BLE001
                    errors.append(
                        {
                            "ok": False,
                            "review_id": review_id,
                            "error": "parse_error",
                            "message": str(exc)[:300],
                        }
                    )

        return _json_response(
            start_response,
            200,
            {
                "ok": True,
                "count": len(items),
                "items": items,
                "errors": errors,
                "account_issue": issue,
                "wechrss_version": VERSION,
            },
        )

    def _find_source(self, book_id: str):
        """按 book_id 找 source；找不到返回 None。"""

        return next(
            (item for item in self.db.list_sources() if item.book_id == book_id),
            None,
        )

    def _account_context(self, source) -> dict[str, Any]:
        """列表/详情共用的账号状态，不包含 feed_token。"""

        configured = bool(self.credentials.status()["configured"])
        account_issue = self.service.account_issue()
        queued = self.service.is_queued(source.id)
        health = source_health(
            source,
            configured=configured,
            scheduler_enabled=bool(getattr(self.scheduler, "enabled", False)),
            account_issue=account_issue,
            queued=queued,
        )
        item = self._source_item(source)
        item["queued"] = queued
        item["health"] = health
        return item

    def _get_status(self, start_response):
        """整体状态：健康、登录、调度、数据库统计。"""

        credentials = self.credentials.status()
        stats = self.db.get_stats()
        integrity = self.db.check_integrity()
        sync_stats = self.db.get_recent_sync_stats(hours=24)
        return _json_response(
            start_response,
            200,
            {
                "ok": True,
                "wechrss_version": VERSION,
                "account_issue": self.service.account_issue(),
                "scheduler_enabled": bool(
                    getattr(self.scheduler, "enabled", False)
                ),
                "credentials": {
                    "configured": bool(credentials["configured"]),
                    "refreshable": bool(credentials["refreshable"]),
                    "profile": credentials.get("profile", ""),
                    "name": credentials.get("name", ""),
                },
                "database": {
                    "integrity_ok": bool(integrity["ok"]),
                    "sources": stats["sources"],
                    "articles": stats["articles"],
                    "sync_runs": stats["sync_runs"],
                    "db_size_bytes": stats["db_size_bytes"],
                },
                "sync_24h": sync_stats,
            },
        )

    def _get_account(self, book_id: str, start_response):
        source = self._find_source(book_id)
        if source is None:
            raise ApiError(404, "account_not_found", f"公众号不存在：{book_id}")

        return _json_response(
            start_response,
            200,
            {
                "ok": True,
                "account": self._account_context(source),
                "account_issue": self.service.account_issue(),
                "scheduler_enabled": bool(
                    getattr(self.scheduler, "enabled", False)
                ),
                # 最近同步记录用于排查“为什么没更新”
                "recent_runs": self.db.recent_runs(source.id, limit=10),
            },
        )

    def _post_sync(self, book_id: str, start_response):
        """手动触发一次同步。

        不启动第二个 Scheduler：复用 SyncService 自己的队列/worker。
        风控/登录失效时直接拒绝，避免继续消耗请求。
        """

        source = self._find_source(book_id)
        if source is None:
            raise ApiError(404, "account_not_found", f"公众号不存在：{book_id}")

        issue = self.service.account_issue()
        if issue in {"auth_expired", "risk_control"}:
            raise ApiError(
                409,
                "account_issue",
                f"账号状态为 {issue}，请先处理登录/风控后再同步",
            )

        if not self.credentials.status()["configured"]:
            raise ApiError(
                409, "not_configured", "请先连接微信读书账号，再开始同步"
            )

        already_queued = self.service.is_queued(source.id)
        try:
            self.service.queue_sync(source.id)
        except FetcherError as exc:
            raise ApiError(400, "queue_failed", str(exc)) from exc

        return _json_response(
            start_response,
            200,
            {
                "ok": True,
                "status": "already_queued" if already_queued else "queued",
                "book_id": book_id,
                "account_issue": issue,
                "scheduler_enabled": bool(
                    getattr(self.scheduler, "enabled", False)
                ),
            },
        )

    def _patch_account(self, environ, book_id: str, start_response):
        """修改公众号名称/同步间隔/启用状态。

        只允许改这三项；fetch_content 始终为 false（我们不要正文）。
        """

        body = self._read_json(environ)
        source = self._find_source(book_id)
        if source is None:
            raise ApiError(404, "account_not_found", f"公众号不存在：{book_id}")

        name = body.get("name", None)
        interval = body.get("sync_interval_minutes", None)
        enabled = body.get("enabled", None)

        if name is None and interval is None and enabled is None:
            raise ApiError(
                400,
                "bad_request",
                "至少提供 name / sync_interval_minutes / enabled 之一",
            )

        if name is not None:
            if not isinstance(name, str) or not name.strip():
                raise ApiError(400, "bad_request", "name 必须是非空字符串")
            name = name.strip()
        else:
            name = source.name

        if interval is not None:
            if isinstance(interval, bool) or not isinstance(interval, int):
                raise ApiError(
                    400, "bad_request", "sync_interval_minutes 必须是整数"
                )
            if not 60 <= interval <= 10080:
                raise ApiError(
                    400,
                    "bad_request",
                    "sync_interval_minutes 必须在 60~10080 之间",
                )
        else:
            interval = source.sync_interval_minutes

        if enabled is not None and not isinstance(enabled, bool):
            raise ApiError(400, "bad_request", "enabled 必须是布尔值")

        # update_source 会重置 fetch_content=0，正好符合我们的策略。
        self.db.update_source(
            source.id,
            name=name,
            interval_minutes=interval,
            fetch_content=False,
            rss_limit=source.rss_limit,
        )

        # set_enabled 除了写 enabled，还会在启用时把 next_sync_at 设为当前，
        # 这样 scheduler 下一轮就会接手；update_source 不做这件事。
        if enabled is not None:
            self.db.set_enabled(source.id, enabled)

        updated = self._find_source(book_id)
        return _json_response(
            start_response,
            200,
            {
                "ok": True,
                "account": self._account_context(updated),
                "account_issue": self.service.account_issue(),
                "scheduler_enabled": bool(
                    getattr(self.scheduler, "enabled", False)
                ),
            },
        )

    def _delete_account(self, environ, book_id: str, start_response):
        """删除公众号；必须显式确认，避免误删。

        `confirm` 必须等于 book_id；`delete_articles=1` 时同时删除 wechrss
        里的文章。我们本地镜像库不会被删除，由我们的脚本另外处理。
        """

        source = self._find_source(book_id)
        if source is None:
            raise ApiError(404, "account_not_found", f"公众号不存在：{book_id}")

        query = parse_qs(environ.get("QUERY_STRING", ""))
        confirm = (query.get("confirm") or [""])[0]
        if confirm != book_id:
            raise ApiError(
                400,
                "confirm_required",
                f"删除需要 confirm={book_id}",
            )
        delete_articles = (query.get("delete_articles") or ["0"])[0] in {
            "1",
            "true",
            "yes",
        }

        self.db.delete_source(source.id, delete_articles=delete_articles)
        return _json_response(
            start_response,
            200,
            {
                "ok": True,
                "status": "deleted",
                "book_id": book_id,
                "delete_articles": delete_articles,
            },
        )

    def _get_accounts(self, start_response):
        sources = self.db.list_sources()
        return _json_response(
            start_response,
            200,
            {
                "ok": True,
                "count": len(sources),
                "account_issue": self.service.account_issue(),
                "scheduler_enabled": bool(getattr(self.scheduler, "enabled", False)),
                "wechrss_version": VERSION,
                "items": [self._source_item(source) for source in sources],
            },
        )

    def _post_accounts(self, environ, start_response):
        body = self._read_json(environ)
        link = str(body.get("link") or "").strip()
        book_id = str(body.get("book_id") or "").strip()
        name = str(body.get("name") or "").strip()

        if not link and not book_id:
            raise ApiError(400, "bad_request", "需要 link 或 book_id")

        if link:
            try:
                identity = resolve_article_identity(
                    link, timeout=20, browser_fallback=True
                )
            except ArticleIdentityError as exc:
                message = str(exc)
                if any(
                    marker in message
                    for marker in ("429", "验证", "频繁", "环境异常")
                ):
                    raise ApiError(502, "link_resolution_blocked", message) from exc
                raise ApiError(400, "invalid_link", message) from exc
            book_id = identity.book_id
            if not name:
                name = (identity.account_name or identity.title or "").strip()
        else:
            try:
                book_id = normalize_book_id(book_id)
            except FetcherError as exc:
                raise ApiError(400, "invalid_book_id", str(exc)) from exc

        if not name:
            name = book_id

        with self._write_lock:
            existing = next(
                (s for s in self.db.list_sources() if s.book_id == book_id), None
            )
            if existing is not None:
                source = existing
                status = "exists"
            else:
                try:
                    source = self.db.add_source(
                        source_value=book_id,
                        name=name,
                        interval_minutes=360,
                        rss_limit=50,
                    )
                    status = "added"
                except FetcherError as exc:
                    # 并发添加：重新查一次
                    existing = next(
                        (s for s in self.db.list_sources() if s.book_id == book_id),
                        None,
                    )
                    if existing is not None:
                        source = existing
                        status = "exists"
                    else:
                        raise ApiError(400, "add_failed", str(exc)) from exc
                except sqlite3.OperationalError as exc:
                    raise ApiError(503, "wechrss_busy", f"数据库忙：{exc}") from exc

        account_issue = self.service.account_issue()
        item = self._source_item(source)
        item["sync"] = "paused" if account_issue else "scheduled"

        return _json_response(
            start_response,
            201 if status == "added" else 200,
            {
                "ok": True,
                "status": status,
                "account": item,
                "account_issue": account_issue,
                "wechrss_version": VERSION,
            },
        )


class IntegrationRouter:
    def __init__(self, web_app, integration_app: IntegrationAPI):
        self.web_app = web_app
        self.integration_app = integration_app

    def __call__(self, environ, start_response):
        path = environ.get("PATH_INFO", "")
        if path == "/api/integration" or path.startswith("/api/integration/"):
            return self.integration_app(environ, start_response)
        return self.web_app(environ, start_response)
