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
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from app.config import PROJECT_ROOT, AppConfig, load_config
from app.db import (
    apply_enrichment,
    connect,
    get_article,
    get_setting,
    init_db,
    now_iso,
    upsert_account,
)
from app.sync import run_once, shared_limiter
from app.wechat.auth import CredentialStore, LoginManager, WeReadAuthClient
from app.wechat.client import WeReadMobileClient, article_url_from_mpinfo
from app.wechat.errors import FetcherError
from app.wechat.identity import resolve_article_identity

CHINA_TZ = timezone(timedelta(hours=8))

# LoginManager 是进程内单例；凭证落 credentials.json，同步 worker 读文件
_store: CredentialStore | None = None
_login: LoginManager | None = None


def _credential_store(config: AppConfig) -> CredentialStore:
    global _store
    if _store is None:
        _store = CredentialStore(config.wechrss.credentials)
        _store.path.parent.mkdir(parents=True, exist_ok=True)
    return _store


def _login_manager(config: AppConfig) -> LoginManager:
    global _login
    if _login is None:
        store = _credential_store(config)
        auth = WeReadAuthClient(timeout=config.wechrss.timeout_seconds)
        _login = LoginManager(auth, store.save_record)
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


def _dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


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

    # ---------------------------------------------------------------- 总览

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
                    "SELECT channel, COUNT(*) AS n FROM article GROUP BY channel"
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
            "admin": {
                "host": config.admin.host,
                "port": config.admin.port,
            },
            "time": _now(),
        }

    # ---------------------------------------------------------------- 账号

    @app.get("/api/accounts")
    def accounts() -> dict[str, Any]:
        conn = connect(config.paths.db_file)
        try:
            rows = conn.execute(
                "SELECT ac.channel, ac.account_key, ac.display_name, ac.active, "
                "(SELECT COUNT(*) FROM article a "
                " WHERE a.channel = ac.channel AND a.account_key = ac.account_key) "
                " AS articles "
                "FROM account ac ORDER BY ac.channel, ac.display_name"
            ).fetchall()
            return {"ok": True, "items": [dict(r) for r in rows]}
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
        limit: int = Query(50, ge=1, le=200),
    ) -> dict[str, Any]:
        where = ["1 = 1"]
        params: list[Any] = []
        if channel:
            where.append("a.channel = ?")
            params.append(channel)
        if account:
            where.append("a.account_key = ?")
            params.append(account)
        if search:
            where.append("a.title LIKE ?")
            params.append(f"%{search}%")
        params.append(limit)

        conn = connect(config.paths.db_file)
        try:
            rows = conn.execute(
                f"""
                SELECT a.article_key, a.channel, a.account_key, a.dedupe_key,
                       a.url, a.url_status, a.title, a.summary,
                       a.summary_status, a.cover_url, a.published_at,
                       ac.display_name AS account_name
                FROM article a
                JOIN account ac ON ac.channel = a.channel
                    AND ac.account_key = a.account_key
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

        summary = url = cover = None
        if row["channel"] == "wechat":
            try:
                client = _wechat_client(config)
                payload = client.get_review_single(row["dedupe_key"])
            except FetcherError as exc:
                raise HTTPException(502, str(exc)) from exc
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
                raise HTTPException(400, "官网文章没有 URL，无法补全")
            try:
                status, html = boda.fetch_text(row["url"])
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(502, f"抓取失败：{exc}") from exc
            if status != 200:
                raise HTTPException(502, f"抓取失败：HTTP {status}")
            article = boda.extract_article(html, row["url"])
            summary = boda.make_summary(article.text)
            if summary is None and article.attachments:
                summary = boda.attachment_names(article.attachments) or None
            cover = _first_image(
                html, row["url"], has_text=bool((article.text or "").strip())
            )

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
        finally:
            conn.close()
        return {"ok": True, "changed": changed}

    # ---------------------------------------------------------------- 抓取

    @app.post("/api/sync")
    def sync(book: str | None = None) -> dict[str, Any]:
        try:
            results = run_once(config, [book] if book else None)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(500, f"同步失败：{exc}") from exc
        return {
            "ok": True,
            "results": [
                {
                    "book_id": r.book_id,
                    "status": r.status,
                    "received": r.received,
                    "new": r.new,
                    "message": r.message,
                }
                for r in results
            ],
        }

    # ---------------------------------------------------------------- 登录

    @app.get("/api/login/status")
    def login_status() -> dict[str, Any]:
        return {"ok": True, "state": _login_manager(config).status()}

    @app.post("/api/login/start")
    def login_start() -> dict[str, Any]:
        return {"ok": True, "state": _login_manager(config).start()}

    @app.post("/api/login/cancel")
    def login_cancel() -> dict[str, Any]:
        manager = _login_manager(config)
        manager.cancel()
        return {"ok": True, "state": manager.status()}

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
        return {"ok": True, "time": _now()}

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
