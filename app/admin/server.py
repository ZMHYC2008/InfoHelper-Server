r"""本机浏览器控制台（只绑 127.0.0.1，绝不经过 natapp）。

启动：

```powershell
.\.venv\Scripts\python -m app.admin.server
```

默认 <http://127.0.0.1:8001/>。
"""

from __future__ import annotations

import base64
import json
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from app import watchdog
from app.config import PROJECT_ROOT, AppConfig, load_config
from app.db import (
    apply_enrichment,
    connect,
    find_account,
    get_article,
    get_setting,
    init_db,
    list_accounts_with_counts,
    now_iso,
    set_account_meta,
    upsert_account,
)
from app.sync import (
    SYNC_INTERVAL_KEY, SYNC_QUIET_KEY, pause_until, read_sync_defaults, resume,
    refresh_credentials, shared_limiter,
)
from app.hdusite.ingest import (
    INTERVAL_MAX,
    INTERVAL_MIN,
    INTERVAL_SETTING_KEY,
    read_interval_override,
)
from app.erke import client as erke_client
from app.erke import ingest as erke_ingest
from app.wechat.auth import CredentialStore, LoginManager, WeReadAuthClient
from app.wechat.client import WeReadMobileClient, article_url_from_mpinfo
from app.wechat.errors import FetcherError, WeReadAuthError
from app.wechat.identity import resolve_article_identity

CHINA_TZ = timezone(timedelta(hours=8))

# LoginManager 是进程内单例；凭证落 credentials.json，同步 worker 读文件
_store: CredentialStore | None = None
_login: LoginManager | None = None
_login_lock = threading.Lock()


class AdminLoginManager(LoginManager):
    """取消后，无视该次登录尚在返回的网络请求和凭证。"""

    def __init__(self, auth: WeReadAuthClient, store: CredentialStore):
        super().__init__(auth, self._persist_if_active)
        self._save_record = store.save_record
        self._committed = False

    def _persist_if_active(self, record) -> None:
        with self._lock:
            if not self._cancel.is_set():
                self._save_record(record)
                self._committed = True

    def _update(self, **values: Any) -> None:
        with self._lock:
            if not self._cancel.is_set():
                self._state.update(values)

    def cancel(self) -> None:
        with self._lock:
            if not self._committed and self._state["status"] in self.ACTIVE:
                self._cancel.set()
                self._state.update(
                    status="cancelled", message="扫码登录已取消", qr="", confirmUrl=""
                )

# 同步任务（单任务）：后台线程跑，前端轮询 /api/sync/status
_task_lock = threading.Lock()
_task: dict[str, Any] = {"status": "idle"}
_sync_thread: threading.Thread | None = None


def _credential_store(config: AppConfig) -> CredentialStore:
    global _store
    if _store is None:
        _store = CredentialStore(config.wechrss.credentials)
        _store.path.parent.mkdir(parents=True, exist_ok=True)
    return _store


def _login_manager(config: AppConfig, *, fresh: bool = False) -> LoginManager:
    # 调用方持有 _login_lock；每次登录使用自己的取消事件和状态。
    global _login
    if _login is None or (fresh and _login.status()["status"] not in LoginManager.ACTIVE):
        store = _credential_store(config)
        auth = WeReadAuthClient(timeout=config.wechrss.timeout_seconds)
        _login = AdminLoginManager(auth, store)
    return _login


def _wechat_client(config: AppConfig) -> WeReadMobileClient:
    store = _credential_store(config)
    record = store.get_record()
    version_headers = (
        WeReadAuthClient.version_headers()
        if record.profile.startswith("eink")
        else None
    )
    return WeReadMobileClient(
        record.accessToken,
        record.vid,
        timeout=config.wechrss.timeout_seconds,
        limiter=shared_limiter(config),
        version_headers=version_headers,
    )


def _now() -> str:
    return now_iso()


class AccountIn(BaseModel):
    link: str | None = None
    book_id: str | None = None
    name: str | None = None


class BanIn(BaseModel):
    ip: str
    seconds: int = 3600
    reason: str = "manual"


class TestPublishIn(BaseModel):
    """控制台「测试」页发布一条联调文章。"""

    title: str = Field(min_length=1, max_length=200)
    body_md: str = Field(min_length=1)
    summary: str | None = Field(default=None, max_length=200)
    published_at: str | None = None


def _dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def hourly_requests(
    conn: sqlite3.Connection, *, now: datetime, hours: int = 24
) -> list[dict[str, Any]]:
    """最近 N 小时每小时的请求数；没有请求的小时补 0，按时间升序。

    `request_log.created_at` 固定是 `YYYY-MM-DDTHH:MM:SS+08:00`（见 `db.now_iso`），
    所以按前 13 个字符 `YYYY-MM-DDTHH` 分桶就行，不依赖 SQLite 的日期函数。
    最后一个桶永远是当前这个小时，图表才不会因为整点没到而空洞。
    """

    start = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=hours - 1)
    rows = conn.execute(
        "SELECT substr(created_at, 1, 13) AS bucket, COUNT(*) AS n "
        "FROM request_log WHERE created_at >= ? GROUP BY bucket",
        (start.isoformat(timespec="seconds"),),
    ).fetchall()
    counts = {row["bucket"]: row["n"] for row in rows}
    buckets: list[dict[str, Any]] = []
    for index in range(hours):
        hour = start + timedelta(hours=index)
        key = hour.isoformat(timespec="seconds")[:13]
        buckets.append({"hour": hour.isoformat(timespec="seconds"), "count": counts.get(key, 0)})
    return buckets


def _enrich_row(
    config: AppConfig, row: sqlite3.Row
) -> tuple[str | None, str | None, str | None]:
    """补全一条文章的 (summary, url, cover)；失败抛异常。"""

    summary = url = cover = None
    if row["channel"] == "wechat":
        client = _wechat_client(config)
        payload = client.get_review_single(row["dedupe_key"])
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
        summary = str(mp_info.get("content") or "") or None
        url = article_url_from_mpinfo(mp_info, review) or None
        cover = str(mp_info.get("pic_url") or mp_info.get("picUrl") or "") or None
    else:
        from app.hdusite import boda
        from app.hdusite.ingest import _first_image

        if not row["url"]:
            raise ValueError("官网文章没有 URL，无法补全")
        status, html = boda.fetch_text(row["url"])
        if status != 200:
            raise ValueError(f"抓取失败：HTTP {status}")
        article = boda.extract_article(html, row["url"])
        summary = boda.make_summary(article.text)
        if summary is None and article.attachments:
            summary = boda.attachment_names(article.attachments) or None
        cover = _first_image(
            html, row["url"], has_text=bool((article.text or "").strip())
        )
    return summary, url, cover


def _apply_enrichment(
    config: AppConfig,
    article_key: str,
    summary: str | None,
    url: str | None,
    cover: str | None,
) -> bool:
    conn = connect(config.paths.db_file)
    try:
        changed = apply_enrichment(
            conn,
            article_key,
            summary=summary,
            url=url,
            cover_url=cover,
            now=_now(),
        )
        conn.commit()
        return changed
    finally:
        conn.close()


class EnrichBatchIn(BaseModel):
    keys: list[str] = []


class SettingsPatch(BaseModel):
    default_interval_minutes: int | None = Field(default=None, ge=60, le=10080, strict=True)
    quiet_hours: str | None = None
    # 官网抓取周期（秒）。官网是整站一轮，只有一个全局周期，不按部门单独排期。
    hdusite_interval_seconds: int | None = Field(
        default=None,
        ge=INTERVAL_MIN,
        le=INTERVAL_MAX,
        strict=True,
    )
    # 二课抓取周期（秒）。下限 300 秒：活动不是秒级变化的，再密没意义。
    erke_interval_seconds: int | None = Field(
        default=None,
        ge=erke_ingest.INTERVAL_MIN,
        le=erke_ingest.INTERVAL_MAX,
        strict=True,
    )
    reset: bool = False


def _sync_defaults(config: AppConfig) -> dict[str, Any]:
    interval, quiet = read_sync_defaults(config)
    return {"default_interval_minutes": interval, "quiet_hours": quiet}


def _site_interval(config: AppConfig) -> int:
    """官网当前生效的抓取周期（秒）：控制台设置优先，其次配置文件。"""

    return (
        read_interval_override(config.paths.db_file)
        or config.hdusite.interval_seconds
    )


def _erke_interval(config: AppConfig) -> int:
    """二课当前生效的抓取周期（秒）：控制台设置优先，其次配置文件。"""

    return (
        erke_ingest.read_interval_override(config.paths.db_file)
        or config.erke.interval_seconds
    )


def _erke_block(status: dict[str, str]) -> dict[str, Any]:
    """把 app_meta 里的原始字符串整理成控制台能直接渲染的形状。"""

    try:
        count = int(status.get("count") or 0)
    except (TypeError, ValueError):
        count = 0
    return {
        "token_set": status.get("token_set") == "1",
        "last_run_at": status.get("last_run_at") or None,
        "status": status.get("status") or None,
        "message": status.get("message") or None,
        "count": count,
    }


def _validate_quiet(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    hhmm = r"(?:[01][0-9]|2[0-3]):[0-5][0-9]"
    if value and not re.fullmatch(rf"{hhmm}-{hhmm}", value):
        raise HTTPException(400, "禁止时段应为 HH:MM-HH:MM，例如 23:00-07:00")
    if value and value[:5] == value[6:]:
        raise HTTPException(400, "禁止时段的开始和结束不能相同；不限制请清空或勾选「不限制」")
    return value


def _parse_next(value: str | None) -> str | None:
    if value is None:
        return None
    if not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}"
        r"(?::[0-9]{2}(?:\.[0-9]+)?)?(?:Z|[+-][0-9]{2}:[0-9]{2})?",
        value.strip(),
    ):
        raise HTTPException(400, "下次抓取时间要包含日期和时间，例如 2027-01-01T09:30")
    try:
        dt = datetime.fromisoformat(value.strip())
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=CHINA_TZ)
        return dt.astimezone(CHINA_TZ).isoformat(timespec="seconds")
    except (ValueError, OverflowError) as exc:
        raise HTTPException(400, "下次抓取时间无效") from exc


class AccountPatch(BaseModel):
    interval_minutes: int | None = Field(default=None, ge=0, le=10080, strict=True)
    quiet_hours: str | None = None
    next_sync_at: str | None = None
    clear_next: bool = False
    kind: str | None = None


class ErkeTokenIn(BaseModel):
    """二课 token。

    必须定义在模块层：`from __future__ import annotations` 会把注解变成字符串，
    FastAPI 用模块全局名解析，函数里定义的类解析不到（会静默变成 422）。
    """

    token: str = ""


def _sync_worker(config: AppConfig, book: str | None) -> None:
    """后台同步：逐号推进，遇到登录/风控提前结束。"""

    from app.db import list_accounts
    from app.sync import sync_account

    with _task_lock:
        _task.update(
            status="running",
            started_at=_now(),
            finished_at=None,
            total=0,
            done=0,
            results=[],
            stopped=None,
            error=None,
        )
    try:
        if book:
            book_ids = [book]
        else:
            conn = connect(config.paths.db_file)
            try:
                book_ids = [
                    row["account_key"]
                    for row in list_accounts(conn, "wechat")
                ]
            finally:
                conn.close()
        with _task_lock:
            _task["total"] = len(book_ids)

        for book_id in book_ids:
            result = sync_account(config, book_id)
            with _task_lock:
                _task["done"] += 1
                _task["results"].append(
                    {
                        "book_id": result.book_id,
                        "status": result.status,
                        "received": result.received,
                        "new": result.new,
                        "message": result.message,
                    }
                )
                if result.status in {"auth_expired", "risk_control"}:
                    _task["stopped"] = f"{result.status} @ {book_id}"
                    break

        with _task_lock:
            _task["status"] = "done"
            _task["finished_at"] = _now()
    except Exception as exc:  # noqa: BLE001
        with _task_lock:
            _task["status"] = "error"
            _task["error"] = str(exc)
            _task["finished_at"] = _now()


def create_admin_app(config: AppConfig) -> FastAPI:
    init_db(config.paths.db_file)
    app = FastAPI(
        title="InfoHelper Admin",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    web_dir = PROJECT_ROOT / "web"

    @app.get("/")
    def index() -> FileResponse:
        path = web_dir / "index.html"
        if not path.is_file():
            raise HTTPException(404, "web/index.html 不存在")
        return FileResponse(str(path), media_type="text/html; charset=utf-8")

    @app.get("/app.js")
    def app_js() -> FileResponse:
        return FileResponse(str(web_dir / "app.js"), media_type="text/javascript")

    @app.get("/style.css")
    def style_css() -> FileResponse:
        return FileResponse(str(web_dir / "style.css"), media_type="text/css")

    @app.get("/avatars/{filename}")
    def avatar(filename: str) -> FileResponse:
        """账号头像（本地缓存，公开可读）。"""

        if not re.fullmatch(r"[A-Za-z0-9_.-]+", filename):
            raise HTTPException(404, "not found")
        path = Path(config.paths.data_dir) / "avatars" / filename
        if not path.is_file():
            raise HTTPException(404, "not found")
        return FileResponse(str(path))

    # ---------------------------------------------------------------- 总览

    @app.get("/docs/{filename}")
    def docs_file(filename: str) -> FileResponse:
        """控制台里链接的说明文档（只读 markdown）。"""

        if not re.fullmatch(r"[A-Za-z0-9_.-]+\.md", filename):
            raise HTTPException(404, "not found")
        path = PROJECT_ROOT / "docs" / filename
        if not path.is_file():
            raise HTTPException(404, "not found")
        return FileResponse(
            str(path), media_type="text/plain; charset=utf-8"
        )

    @app.get("/api/status")
    def status() -> dict[str, Any]:
        conn = connect(config.paths.db_file)
        try:
            counts = {
                "accounts": conn.execute(
                    "SELECT COUNT(*) AS n FROM account"
                ).fetchone()["n"],
                "articles": conn.execute(
                    "SELECT COUNT(*) AS n FROM article"
                ).fetchone()["n"],
                "feeds": conn.execute(
                    "SELECT COUNT(*) AS n FROM feed"
                ).fetchone()["n"],
            }
            by_channel = {
                row["channel"]: row["n"]
                for row in conn.execute(
                    "SELECT ac.channel AS channel, COUNT(*) AS n "
                    "FROM article a "
                    "JOIN account ac ON ac.account_key = a.account_key "
                    "GROUP BY ac.channel"
                )
            }
            account_issue = get_setting(conn, "account_issue")
        finally:
            conn.close()

        store = _credential_store(config)
        return {
            "ok": True,
            "counts": counts,
            "by_channel": by_channel,
            "account_issue": account_issue,
            "credentials": store.status(),
            "limiter": shared_limiter(config).min_interval,
            "paused_until": pause_until(config),
            "sync_defaults": _sync_defaults(config),
            "admin": {
                "host": config.admin.host,
                "port": config.admin.port,
            },
            "time": _now(),
        }

    # ---------------------------------------------------------------- 设置

    @app.get("/api/settings")
    def settings() -> dict[str, Any]:
        status = erke_ingest.read_status(config.paths.db_file)
        return {
            "ok": True,
            **_sync_defaults(config),
            "hdusite_interval_seconds": _site_interval(config),
            "erke_interval_seconds": _erke_interval(config),
            "erke": _erke_block(status),
            "config_defaults": {
                "default_interval_minutes": config.sync.default_interval_minutes,
                "quiet_hours": config.sync.quiet_hours,
                "hdusite_interval_seconds": config.hdusite.interval_seconds,
                "erke_interval_seconds": config.erke.interval_seconds,
            },
            "paused_until": pause_until(config),
        }

    @app.patch("/api/settings")
    def patch_settings(body: SettingsPatch) -> dict[str, Any]:
        quiet = _validate_quiet(body.quiet_hours)
        interval = body.default_interval_minutes
        site_interval = body.hdusite_interval_seconds
        erke_interval = body.erke_interval_seconds

        if body.reset and (
            quiet is not None
            or interval is not None
            or site_interval is not None
            or erke_interval is not None
        ):
            raise HTTPException(400, "恢复默认不能和保存设置同时提交")

        conn = connect(config.paths.db_file)
        try:
            with conn:
                if body.reset:
                    conn.execute(
                        "DELETE FROM app_meta WHERE key IN (?, ?, ?, ?)",
                        (
                            SYNC_INTERVAL_KEY,
                            SYNC_QUIET_KEY,
                            INTERVAL_SETTING_KEY,
                            erke_ingest.INTERVAL_SETTING_KEY,
                        ),
                    )
                else:
                    overrides = []
                    if interval is not None:
                        overrides.append((SYNC_INTERVAL_KEY, str(interval)))
                    if quiet is not None:
                        overrides.append((SYNC_QUIET_KEY, quiet))
                    if site_interval is not None:
                        overrides.append(
                            (INTERVAL_SETTING_KEY, str(site_interval))
                        )
                    if erke_interval is not None:
                        overrides.append(
                            (
                                erke_ingest.INTERVAL_SETTING_KEY,
                                str(erke_interval),
                            )
                        )
                    conn.executemany(
                        "INSERT INTO app_meta (key, value) VALUES (?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        overrides,
                    )
        finally:
            conn.close()
        return settings()

    # ---------------------------------------------------------------- 二课

    _erke_sync_lock = threading.Lock()

    @app.get("/api/erke/status")
    def erke_status() -> dict[str, Any]:
        """上一次同步的状态 + 当前周期。

        `token_set` 只给布尔值，**不回显 token**：控制台页面可能被投屏/截图，
        token 等价于用户的登录态。
        """

        status = erke_ingest.read_status(config.paths.db_file)
        return {
            "ok": True,
            "interval_seconds": _erke_interval(config),
            "config_interval_seconds": config.erke.interval_seconds,
            **_erke_block(status),
        }

    @app.post("/api/erke/token")
    def erke_save_token(body: ErkeTokenIn) -> dict[str, Any]:
        token = body.token.strip()
        if token.lower().startswith("bearer "):
            token = token[7:].strip()
        if len(token) < 20:
            raise HTTPException(
                400, "token 看起来不像 JWT；请从 localStorage.token 完整复制"
            )

        conn = connect(config.paths.db_file)
        try:
            with conn:
                conn.execute(
                    "INSERT INTO app_meta (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (erke_client.TOKEN_SETTING_KEY, token),
                )
        finally:
            conn.close()
        return {"ok": True, "token_set": True}

    @app.delete("/api/erke/token")
    def erke_clear_token() -> dict[str, Any]:
        conn = connect(config.paths.db_file)
        try:
            with conn:
                conn.execute(
                    "DELETE FROM app_meta WHERE key = ?",
                    (erke_client.TOKEN_SETTING_KEY,),
                )
        finally:
            conn.close()
        return {"ok": True, "token_set": False}

    @app.post("/api/erke/sync")
    def erke_sync_now() -> dict[str, Any]:
        """立刻跑一轮（不阻塞请求）。多轮重叠没有意义，所以用锁挡住。"""

        if not _erke_sync_lock.acquire(blocking=False):
            raise HTTPException(409, "上一轮同步还没结束")

        def worker() -> None:
            try:
                erke_ingest.run_once(config.paths.db_file)
            except Exception as exc:  # noqa: BLE001
                conn = connect(config.paths.db_file)
                try:
                    set_setting(conn, "erke_last_status", "error")
                    set_setting(conn, "erke_last_message", str(exc)[:500])
                finally:
                    conn.close()
            finally:
                _erke_sync_lock.release()

        threading.Thread(target=worker, daemon=True, name="erke-sync").start()
        return {"ok": True, "started": True}

    # ---------------------------------------------------------------- 账号

    @app.get("/api/accounts")
    def accounts() -> dict[str, Any]:
        conn = connect(config.paths.db_file)
        try:
            rows = list_accounts_with_counts(conn)
            return {
                "ok": True, "items": [dict(r) for r in rows],
                "sync_defaults": _sync_defaults(config),
                # 官网走全局周期，账号页要显示"跟随全局：N"
                "site_interval_seconds": _site_interval(config),
            }
        finally:
            conn.close()

    @app.patch("/api/accounts/{account_key}")
    def patch_account(
        account_key: str, body: "AccountPatch"
    ) -> dict[str, Any]:
        quiet = _validate_quiet(body.quiet_hours)
        next_at = _parse_next(body.next_sync_at)
        if next_at is not None and body.clear_next:
            raise HTTPException(400, "不能同时指定下次抓取时间和暂停")
        clear_next = body.clear_next or (
            "next_sync_at" in body.model_fields_set and body.next_sync_at is None
        )
        conn = connect(config.paths.db_file)
        try:
            row = find_account(conn, account_key)
            if row is None:
                raise HTTPException(404, "没有这个账号")

            # 官网账号不走 next_sync_at 调度，只跟随全局周期。
            # 以前这里静默接受 interval/quiet 并写进库，但 hdusite worker
            # 根本不读 —— 用户改了看到"保存成功"，实际没有任何效果。
            # 现在直接拒绝，并在错误信息里指明去哪里改。
            if row["channel"] != "wechat":
                if (
                    body.interval_minutes is not None
                    or quiet is not None
                    or body.clear_next
                    or (
                        "next_sync_at" in body.model_fields_set
                        and body.next_sync_at is not None
                    )
                ):
                    raise HTTPException(
                        400,
                        "官网账号跟随全局周期，不能单独设置周期/时段/下次抓取；"
                        "请到「设置」页调整「官网抓取周期」",
                    )

            updated = set_account_meta(
                conn,
                account_key,
                interval_minutes=body.interval_minutes,
                quiet_hours=quiet,
                next_sync_at=next_at,
                clear_next=clear_next,
                kind=body.kind,
            )
            return {"ok": True, "updated": updated}
        finally:
            conn.close()

    @app.post("/api/accounts")
    def add_account(body: AccountIn) -> dict[str, Any]:
        link = (body.link or "").strip()
        book_id = (body.book_id or "").strip()
        name = (body.name or "").strip()
        if not link and not book_id:
            raise HTTPException(400, "需要 link 或 book_id")

        if book_id:
            from app.wechat.client import normalize_book_id

            try:
                account_key = normalize_book_id(book_id)
            except FetcherError as exc:
                raise HTTPException(400, str(exc)) from exc
            display_name = name or account_key
        else:
            try:
                identity = resolve_article_identity(link)
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(400, f"链接解析失败：{exc}") from exc
            account_key = identity.book_id
            display_name = name or identity.account_name or account_key

        conn = connect(config.paths.db_file)
        try:
            created = upsert_account(conn, "wechat", account_key, display_name, _now())
            conn.commit()
        finally:
            conn.close()
        return {
            "ok": True,
            "status": "added" if created else "exists",
            "account_key": account_key,
            "display_name": display_name,
        }

    # ---------------------------------------------------------------- 文章

    @app.get("/api/posts")
    def posts(
        channel: str | None = None,
        account: str | None = None,
        search: str | None = None,
        summary_status: str | None = None,
        url_status: str | None = None,
        limit: int = Query(50, ge=1, le=200),
    ) -> dict[str, Any]:
        where = ["1 = 1"]
        params: list[Any] = []
        if channel:
            where.append("ac.channel = ?")
            params.append(channel)
        if account:
            where.append("a.account_key = ?")
            params.append(account)
        if search:
            where.append("a.title LIKE ?")
            params.append(f"%{search}%")
        if summary_status:
            where.append("a.summary_status = ?")
            params.append(summary_status)
        if url_status:
            where.append("a.url_status = ?")
            params.append(url_status)
        params.append(limit)

        conn = connect(config.paths.db_file)
        try:
            rows = conn.execute(
                f"""
                SELECT a.article_key, ac.channel AS channel, a.account_key,
                       a.dedupe_key, a.url, a.url_status, a.title, a.summary,
                       a.summary_status, a.cover_url, a.published_at, a.first_seen_at,
                       ac.display_name AS account_name
                FROM article a
                JOIN account ac ON ac.account_key = a.account_key
                WHERE {' AND '.join(where)}
                ORDER BY a.published_at DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
            return {
                "ok": True,
                "count": len(rows),
                "items": [dict(r) for r in rows],
            }
        finally:
            conn.close()

    @app.post("/api/posts/{article_key}/enrich")
    def enrich_post(article_key: str) -> dict[str, Any]:
        conn = connect(config.paths.db_file)
        try:
            row = get_article(conn, article_key)
        finally:
            conn.close()
        if row is None:
            raise HTTPException(404, "没有这篇文章")
        if pause_until(config) != 0:
            raise HTTPException(409, "风控暂停中，暂不补全")

        try:
            summary, url, cover = _enrich_row(config, row)
        except FetcherError as exc:
            raise HTTPException(502, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        changed = _apply_enrichment(config, article_key, summary, url, cover)
        return {"ok": True, "changed": changed}

    # ---------------------------------------------------------------- 抓取

    @app.post("/api/sync")
    def sync(book: str | None = None) -> dict[str, Any]:
        global _sync_thread
        if pause_until(config) != 0:
            raise HTTPException(
                409, "风控暂停中：等上游恢复后点「解除暂停」再同步"
            )
        with _task_lock:
            if _task.get("status") in {"running", "starting"}:
                raise HTTPException(409, "已有同步任务在运行")
            _task.update(status="starting")
        _sync_thread = threading.Thread(
            target=_sync_worker, args=(config, book), daemon=True
        )
        _sync_thread.start()
        return {"ok": True, "task": dict(_task)}

    @app.post("/api/resume")
    def resume_pause() -> dict[str, Any]:
        resume(config)
        return {"ok": True}

    @app.get("/api/sync/status")
    def sync_status() -> dict[str, Any]:
        with _task_lock:
            return {"ok": True, "task": dict(_task)}

    @app.post("/api/posts/enrich-batch")
    def enrich_batch(body: EnrichBatchIn) -> dict[str, Any]:
        if not body.keys:
            raise HTTPException(400, "keys 不能为空")
        if pause_until(config) != 0:
            raise HTTPException(409, "风控暂停中，暂不补全")
        if len(body.keys) > 20:
            raise HTTPException(400, "一次最多 20 条（微信每条要 2 秒限速）")

        items = []
        for key in body.keys:
            conn = connect(config.paths.db_file)
            try:
                row = get_article(conn, key)
            finally:
                conn.close()
            if row is None:
                items.append({"key": key, "error": "not found"})
                continue
            try:
                summary, url, cover = _enrich_row(config, row)
                changed = _apply_enrichment(
                    config, key, summary, url, cover
                )
                items.append({"key": key, "changed": changed})
            except Exception as exc:  # noqa: BLE001
                items.append({"key": key, "error": str(exc)})
        return {"ok": True, "items": items}

    @app.get("/api/tunnel")
    def tunnel() -> dict[str, Any]:
        api_base = None
        state_file = Path(config.paths.state_file)
        if state_file.is_file():
            try:
                state = json.loads(state_file.read_text("utf-8"))
                api_base = (state.get("last_published") or {}).get("api_base")
            except (OSError, ValueError):
                pass

        last_status = ""
        log_path = Path(config.paths.log_dir) / "supervisor.log"
        if log_path.is_file():
            raw = log_path.read_bytes()[-20_000:]
            text = raw.decode("utf-8", errors="replace")
            for line in reversed(text.splitlines()):
                if "natapp" in line and "status=" in line:
                    last_status = line.strip()
                    break
        return {"ok": True, "api_base": api_base, "last_status": last_status}

    # ---------------------------------------------------------------- 登录

    @app.get("/api/login/status")
    def login_status() -> dict[str, Any]:
        with _login_lock:
            return {"ok": True, "state": _login_manager(config).status()}

    @app.post("/api/login/start")
    def login_start() -> dict[str, Any]:
        with _login_lock:
            return {"ok": True, "state": _login_manager(config, fresh=True).start()}

    @app.post("/api/login/cancel")
    def login_cancel() -> dict[str, Any]:
        with _login_lock:
            manager = _login_manager(config)
            manager.cancel()
            return {"ok": True, "state": manager.status()}

    @app.post("/api/credentials/refresh")
    def credentials_refresh() -> dict[str, Any]:
        """立即续期（等价于 wechrss 的「立即续期」），不扫码、不解除风控门闩。

        -2041 有两副面孔：真的限流，或者只是会话需要处理。上游不区分，
        本地也不自动重试（见 archive/wechat-risk-analysis.md 建议 2），
        所以把这个动作交给用户点。
        """

        with _login_lock:
            try:
                result = refresh_credentials(config)
            except (WeReadAuthError, FetcherError) as exc:
                raise HTTPException(502, f"续期失败：{exc}") from exc
        return {"ok": True, **result}

    # ---------------------------------------------------------------- 测试渠道

    @app.get("/api/test/articles")
    def test_list_articles() -> dict[str, Any]:
        """联调文章列表（不含正文，正文走详情接口）。"""

        from app.testfeed import list_articles

        conn = connect(config.paths.db_file)
        try:
            items = list_articles(conn)
        finally:
            conn.close()
        return {"ok": True, "count": len(items), "items": items}

    @app.post("/api/test/articles")
    def test_publish(body: TestPublishIn) -> dict[str, Any]:
        """发布一条联调文章：发布即生效，`/v1/test/posts` 立刻能读到。"""

        from app.testfeed import publish

        conn = connect(config.paths.db_file)
        try:
            try:
                item = publish(
                    conn,
                    title=body.title,
                    body_md=body.body_md,
                    summary=body.summary,
                    published_at=body.published_at,
                )
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
        finally:
            conn.close()
        return {"ok": True, "item": item}

    @app.get("/api/test/articles/{test_key}")
    def test_article_detail(test_key: str) -> dict[str, Any]:
        from app.testfeed import get_row, payload

        conn = connect(config.paths.db_file)
        try:
            row = get_row(conn, test_key)
            if row is None:
                raise HTTPException(404, "没有这条测试文章")
            return {
                "ok": True,
                "item": {**payload(row), "body_md": row["body_md"]},
            }
        finally:
            conn.close()

    @app.delete("/api/test/articles/{test_key}")
    def test_delete_article(test_key: str) -> dict[str, Any]:
        """删掉一条——录制失败后用它重置，客户端重装就能重放同一场。"""

        from app.testfeed import delete_article

        conn = connect(config.paths.db_file)
        try:
            removed = delete_article(conn, test_key)
        finally:
            conn.close()
        if not removed:
            raise HTTPException(404, "没有这条测试文章")
        return {"ok": True, "removed": 1}

    @app.delete("/api/test/articles")
    def test_clear_articles() -> dict[str, Any]:
        from app.testfeed import clear_all

        conn = connect(config.paths.db_file)
        try:
            removed = clear_all(conn)
        finally:
            conn.close()
        return {"ok": True, "removed": removed}

    # ---------------------------------------------------------------- 请求治理

    @app.get("/api/requests")
    def requests(hours: int = Query(24, ge=1, le=720)) -> dict[str, Any]:
        since = (
            datetime.now(CHINA_TZ) - timedelta(hours=hours)
        ).isoformat(timespec="seconds")
        conn = connect(config.paths.db_file)
        try:
            total = conn.execute(
                "SELECT COUNT(*) AS n FROM request_log WHERE created_at >= ?",
                (since,),
            ).fetchone()["n"]
            by_status = [
                dict(r)
                for r in conn.execute(
                    "SELECT status, COUNT(*) AS n FROM request_log "
                    "WHERE created_at >= ? GROUP BY status ORDER BY n DESC",
                    (since,),
                )
            ]
            by_path = [
                dict(r)
                for r in conn.execute(
                    "SELECT path, COUNT(*) AS n FROM request_log "
                    "WHERE created_at >= ? GROUP BY path ORDER BY n DESC LIMIT 20",
                    (since,),
                )
            ]
            top_ips = [
                dict(r)
                for r in conn.execute(
                    "SELECT ip, COUNT(*) AS n FROM request_log "
                    "WHERE created_at >= ? GROUP BY ip ORDER BY n DESC LIMIT 20",
                    (since,),
                )
            ]
            return {
                "ok": True,
                "hours": hours,
                "total": total,
                "by_status": by_status,
                "by_path": by_path,
                "top_ips": top_ips,
                # 图表固定看最近 24 小时，与上面的 hours 统计窗口无关
                "by_hour": hourly_requests(conn, now=datetime.now(CHINA_TZ)),
            }
        finally:
            conn.close()

    @app.get("/api/bans")
    def bans() -> dict[str, Any]:
        from app.db import active_bans

        conn = connect(config.paths.db_file)
        try:
            active = active_bans(conn, int(time.time()))
            rows = conn.execute(
                "SELECT * FROM ip_ban ORDER BY until_epoch DESC"
            ).fetchall()
            return {
                "ok": True,
                "active": active,
                "items": [dict(r) for r in rows],
            }
        finally:
            conn.close()

    @app.post("/api/bans")
    def ban(body: BanIn) -> dict[str, Any]:
        from app.db import ban_ip

        conn = connect(config.paths.db_file)
        try:
            until = ban_ip(
                conn,
                ip=body.ip,
                reason=body.reason,
                seconds=body.seconds,
                now_epoch=int(time.time()),
                now=_now(),
                created_by="admin-ui",
            )
            return {"ok": True, "until_epoch": until}
        finally:
            conn.close()

    @app.delete("/api/bans/{ip}")
    def unban(ip: str) -> dict[str, Any]:
        from app.db import remove_ban

        conn = connect(config.paths.db_file)
        try:
            removed = remove_ban(conn, ip)
            return {"ok": True, "removed": removed}
        finally:
            conn.close()

    # ---------------------------------------------------------------- 日志

    @app.get("/api/logs")
    def logs(name: str = "supervisor", lines: int = Query(200, ge=10, le=2000)):
        allowed = {
            "supervisor",
            "sync",
            "hdusite",
            "server",
            "admin",
        }
        if name not in allowed:
            raise HTTPException(400, "未知日志")
        path = Path(config.paths.log_dir) / f"{name}.log"
        try:
            with path.open("rb") as stream:
                size = stream.seek(0, 2)
                # 额外保留一个边界字节，区分刚好从行首开始和半行。
                start = max(0, size - 200_001)
                stream.seek(start)
                raw = stream.read(200_001)
        except FileNotFoundError:
            return {"ok": True, "name": name, "lines": []}
        if start or len(raw) > 200_000:
            _, _, raw = raw.partition(b"\n")
        text = None
        for encoding in ("utf-8", "gbk"):
            try:
                text = raw.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        if text is None:
            text = raw.decode("utf-8", errors="replace")
        return {
            "ok": True,
            "name": name,
            "lines": text.splitlines()[-lines:],
        }

    # ---------------------------------------------------------------- 配置

    @app.get("/api/config")
    def config_view() -> dict[str, Any]:
        return {
            "ok": True,
            "server": {"host": config.server.host, "port": config.server.port},
            "admin": {"host": config.admin.host, "port": config.admin.port},
            "wechrss": {
                "credentials": str(config.wechrss.credentials),
                "request_interval_seconds": config.wechrss.request_interval_seconds,
                "timeout_seconds": config.wechrss.timeout_seconds,
                "ingest_interval_seconds": config.wechrss.ingest_interval_seconds,
            },
            "hdusite": {
                "enabled": config.hdusite.enabled,
                "college": config.hdusite.college,
                "interval_seconds": config.hdusite.interval_seconds,
            },
            "security": {
                "enabled": config.security.enabled,
                "requests_per_minute": config.security.requests_per_minute,
                "account_requests_per_minute": config.security.account_requests_per_minute,
                "ban_seconds": config.security.ban_seconds,
            },
            "site": {"enabled": config.site.enabled},
        }

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        """顶部红条用：各渠道有没有静默停摆。

        和 supervisor 里那套自检共用 `app.watchdog`，区别只是这里每次请求现算，
        不需要去重（页面自己会覆盖）。
        """

        try:
            issues = watchdog.collect_issues(config)
        except Exception:  # noqa: BLE001 - 自检失败不能把控制台带崩
            issues = []
        return {
            "ok": True,
            "time": _now(),
            "issues": [issue.to_dict() for issue in issues],
        }

    return app


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="InfoHelper 浏览器控制台")
    parser.add_argument("--config", default=None)
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args()

    config = load_config(args.config)
    host = args.host or config.admin.host
    port = args.port or config.admin.port
    if host not in {"127.0.0.1", "localhost", "::1"}:
        raise SystemExit("控制台只允许绑定回环地址")
    print(f"[admin] http://{host}:{port}/", flush=True)
    uvicorn.run(
        create_admin_app(config),
        host=host,
        port=port,
        log_level="warning",
    )


if __name__ == "__main__":
    main()
