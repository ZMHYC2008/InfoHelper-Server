"""微信渠道同步：抓取 → `data/info.db`。

这是 wechrss 内化后的**唯一**微信入库路径：

```text
CredentialStore(credentials.json)
        │
        ▼
WeReadMobileClient.get_articles(book_id)
        │
        ▼
db.upsert_article(...)  —— 只发 new，不更新
```

不再有 `wechat_mp.db`、不再有 ingest 轮询、不再有 Scheduler。
调度由 supervisor（或控制台）调用 `run_once` / `run_forever`。

## 风控

`AuthExpiredError` → 续期一次再重试；`RiskControlError` → 直接停，
把 `account_issue` 写进 `app_meta`，不重试、不换号。
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from app.config import AppConfig, load_config
from app.db import (
    CHINA_TZ,
    connect,
    due_accounts,
    find_account,
    get_setting,
    init_db,
    list_accounts,
    mark_synced,
    now_iso,
    set_setting,
    to_iso,
    upsert_account,
    upsert_article,
)
from app.watchdog import WECHAT_SUCCESS_KEY
from app.wechat.auth import CredentialStore, LoginManager, WeReadAuthClient
from app.wechat.client import WeReadMobileClient
from app.wechat.errors import (
    AuthExpiredError,
    FetcherError,
    RiskControlError,
    WeReadAuthError,
)
from app.wechat.limiter import PolicyLimiter

logger = logging.getLogger("infohelper.sync")

# 一个进程内共享的限速器：所有账号、所有请求都走同一间隔
_limiter_lock = threading.Lock()
_limiter: PolicyLimiter | None = None


def shared_limiter(config: AppConfig) -> PolicyLimiter:
    global _limiter
    with _limiter_lock:
        if _limiter is None:
            _limiter = PolicyLimiter(config.wechrss.request_interval_seconds)
        return _limiter


# ---------------------------------------------------------------------------
# 风控停机门闩：持久化在 app_meta，所有入口（后台/控制台/CLI）共享
# ---------------------------------------------------------------------------


def pause_until(config: AppConfig) -> int:
    """风控暂停截止的 epoch 秒；0 表示没有暂停。"""

    conn = connect(config.paths.db_file)
    try:
        raw = get_setting(conn, "risk_pause_until", "0")
    finally:
        conn.close()
    try:
        return int(raw or 0)
    except ValueError:
        return 0


def set_pause(config: AppConfig, seconds: int) -> int:
    """写入暂停截止时间；返回 epoch。"""

    until = int(time.time()) + max(1, int(seconds))
    conn = connect(config.paths.db_file)
    try:
        set_setting(conn, "risk_pause_until", str(until))
    finally:
        conn.close()
    return until


def clear_pause(config: AppConfig) -> None:
    conn = connect(config.paths.db_file)
    try:
        set_setting(conn, "risk_pause_until", "0")
        set_setting(conn, "account_issue", "")
    finally:
        conn.close()


def resume(config: AppConfig) -> None:
    """手动解除风控暂停（操作者确认已恢复时才调用）。"""

    clear_pause(config)


def _paused_stats(config: AppConfig, book_id: str) -> SyncStats | None:
    """只要 `risk_pause_until` 非 0 就暂停——到期也不自动探测，等人工 resume。"""

    until = pause_until(config)
    if until == 0:
        return None
    if until > int(time.time()):
        message = "风控暂停到 " + time.strftime(
            "%Y-%m-%d %H:%M:%S", time.localtime(until)
        )
    else:
        message = (
            "风控暂停已到预计时间；确认上游恢复后执行 `--resume`"
            "（不做主动探测）"
        )
    return SyncStats(book_id=book_id, status="paused", message=message)


@dataclass
class SyncStats:
    book_id: str
    status: str = "ok"  # ok / auth_expired / risk_control / error
    received: int = 0
    new: int = 0
    message: str = ""
    errors: list[str] = field(default_factory=list)

    def summary(self) -> str:
        base = (
            f"book={self.book_id} status={self.status} "
            f"received={self.received} new={self.new}"
        )
        if self.message:
            base += f" msg={self.message}"
        return base


def _make_client(
    config: AppConfig,
    store: CredentialStore,
    *,
    record=None,
) -> WeReadMobileClient:
    record = record or store.get_record()
    # 关键：eink 画像必须带 baseapi/appver/... 等版本头，
    # 否则 /mp/chapters 直接返回 401（wechrss 的 _client_for 也是这么做的）。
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


def _fetch_articles(
    config: AppConfig,
    store: CredentialStore,
    book_id: str,
    *,
    limit: int,
    auth_client: WeReadAuthClient,
) -> list:
    """拉一页文章；登录失效时续期一次再重试。"""

    try:
        client = _make_client(config, store)
        return client.get_articles(book_id, count=limit, synckey=0)
    except AuthExpiredError:
        logger.warning("%s：登录失效，尝试续期一次", book_id)
        try:
            record = store.get_record()
            refreshed = auth_client.refresh(record)
            store.save_record(refreshed)
        except RiskControlError:
            raise
        except (WeReadAuthError, FetcherError) as exc:
            raise AuthExpiredError(f"续期失败：{exc}") from exc
        client = _make_client(config, store, record=refreshed)
        return client.get_articles(book_id, count=limit, synckey=0)


def _active_pause(conn: sqlite3.Connection) -> int:
    """读当前风控门闩（epoch 秒）。0 表示没有暂停。"""
    try:
        return int(get_setting(conn, "risk_pause_until", "0") or 0)
    except ValueError:
        return 0


def _write_articles(config: AppConfig, book_id: str, articles: list) -> int:
    """把一页/多页文章写进库，返回新增条数。只发 `new`。

    ## 为什么这里不清 `risk_pause_until`

    风控门闩是"停机保护"，语义是**必须人工确认**才能解除
    （`--resume` 或控制台「解除暂停」）。但早期实现在每次写库成功时
    都无条件 `set_setting(conn, "risk_pause_until", "0")`，于是：

    - 门闩建立**之前**就发出、还没回来的请求，回来时顺手把它抹掉；
    - 控制台同步线程（`app/admin/server.py` 的 `_sync_worker`）和后台
      `run_forever` 是两个独立入口、各持独立限速器，可以同时跑；
      一边刚写上门闩，另一边抓取成功就把它清了。

    结果是"被风控后还在继续打上游"。所以这里**只清 `account_issue`**，
    门闩交给人工清除。

    而且 `account_issue` 也只在**没有活跃门闩**时才清——
    否则控制台会显示"正常"，实际却处于停机状态，自相矛盾。
    """

    conn = connect(config.paths.db_file)
    new_count = 0
    try:
        if find_account(conn, book_id) is None:
            upsert_account(conn, "wechat", book_id, book_id, now_iso())
        now = now_iso()
        for article in articles:
            url = article.url or None
            fields = {
                "url": url,
                "url_status": "ready" if url else "pending",
                "title": article.title,
                "summary": article.summary or None,
                "cover_url": article.cover_url or None,
                "published_at": to_iso(article.publish_at) or now,
            }
            _, kind = upsert_article(
                conn, book_id, article.review_id, fields, now
            )
            if kind == "new":
                new_count += 1
        if _active_pause(conn) == 0:
            set_setting(conn, "account_issue", "")
        conn.commit()
    finally:
        conn.close()
    return new_count


def _collect_pages(
    config: AppConfig,
    store: CredentialStore,
    book_id: str,
    *,
    pages: int,
    limit: int,
) -> list:
    """补历史：首包用 synckey，之后按 offset 翻页，按 review_id 去重。"""

    client = _make_client(config, store)
    articles = client.get_articles(book_id, count=limit, synckey=0)
    seen = {article.review_id for article in articles}
    for page in range(1, max(1, pages)):
        more = client.get_articles(
            book_id, count=limit, offset=page * limit
        )
        fresh = [a for a in more if a.review_id not in seen]
        if not fresh:
            break
        seen.update(a.review_id for a in fresh)
        articles.extend(fresh)
    return articles


def backfill_account(
    config: AppConfig,
    book_id: str,
    *,
    pages: int = 5,
    limit: int = 20,
    store: CredentialStore | None = None,
) -> SyncStats:
    """一次性补历史（**不进定时任务**）：按 offset 往前翻 pages 页。"""

    init_db(config.paths.db_file)
    paused = _paused_stats(config, book_id)
    if paused is not None:
        return paused
    store = store or CredentialStore(config.wechrss.credentials)
    stats = SyncStats(book_id=book_id)
    auth_client = WeReadAuthClient(timeout=config.wechrss.timeout_seconds)

    try:
        try:
            articles = _collect_pages(
                config, store, book_id, pages=pages, limit=limit
            )
        except AuthExpiredError:
            logger.warning("%s：登录失效，尝试续期一次", book_id)
            try:
                record = store.get_record()
                refreshed = auth_client.refresh(record)
                store.save_record(refreshed)
            except RiskControlError:
                raise
            except (WeReadAuthError, FetcherError) as exc:
                raise AuthExpiredError(f"续期失败：{exc}") from exc
            articles = _collect_pages(
                config, store, book_id, pages=pages, limit=limit
            )
    except RiskControlError as exc:
        stats.status = "risk_control"
        stats.message = str(exc)
        set_pause(
            config,
            max(config.wechrss.risk_pause_seconds, exc.retry_after or 0),
        )
    except AuthExpiredError as exc:
        stats.status = "auth_expired"
        stats.message = str(exc)
    except FetcherError as exc:
        stats.status = "error"
        stats.message = str(exc)
    else:
        stats.received = len(articles)
        stats.new = _write_articles(config, book_id, articles)
        return stats

    conn = connect(config.paths.db_file)
    try:
        set_setting(conn, "account_issue", stats.status)
    finally:
        conn.close()
    return stats


def sync_account(
    config: AppConfig,
    book_id: str,
    *,
    limit: int = 20,
    store: CredentialStore | None = None,
) -> SyncStats:
    """同步一个公众号（增量：只拉最新一页），返回结果。"""

    init_db(config.paths.db_file)
    paused = _paused_stats(config, book_id)
    if paused is not None:
        return paused
    store = store or CredentialStore(config.wechrss.credentials)
    stats = SyncStats(book_id=book_id)
    auth_client = WeReadAuthClient(timeout=config.wechrss.timeout_seconds)

    try:
        articles = _fetch_articles(
            config, store, book_id, limit=limit, auth_client=auth_client
        )
    except RiskControlError as exc:
        stats.status = "risk_control"
        stats.message = str(exc)
        set_pause(
            config,
            max(config.wechrss.risk_pause_seconds, exc.retry_after or 0),
        )
    except AuthExpiredError as exc:
        stats.status = "auth_expired"
        stats.message = str(exc)
    except FetcherError as exc:
        stats.status = "error"
        stats.message = str(exc)
    else:
        stats.received = len(articles)
        stats.new = _write_articles(config, book_id, articles)
        return stats

    conn = connect(config.paths.db_file)
    try:
        set_setting(conn, "account_issue", stats.status)
    finally:
        conn.close()
    return stats


def _quiet_range(value: str) -> tuple[int, int] | None:
    if not value:
        return None
    try:
        start_s, end_s = value.split("-", 1)
        sh, sm = (int(x) for x in start_s.split(":"))
        eh, em = (int(x) for x in end_s.split(":"))
    except (ValueError, AttributeError):
        return None
    return sh * 60 + sm, eh * 60 + em


def _shift_out_of_quiet(dt: datetime, value: str) -> datetime:
    """如果 `dt` 落在禁止时段内，顺延到时段结束（支持跨午夜）。"""

    rng = _quiet_range(value)
    if rng is None:
        return dt
    start, end = rng
    minute = dt.hour * 60 + dt.minute
    if start <= end:
        inside = start <= minute < end
    else:
        inside = minute >= start or minute < end
    if not inside:
        return dt

    target = dt.replace(
        hour=end // 60, minute=end % 60, second=0, microsecond=0
    )
    if start > end and minute >= start:
        target += timedelta(days=1)
    return target


SYNC_INTERVAL_KEY = "sync_default_interval_minutes"
SYNC_QUIET_KEY = "sync_quiet_hours"


def read_sync_defaults(config: AppConfig) -> tuple[int, str]:
    """读取同一份运行时快照；空 quiet_hours 是有效的「不限制」覆盖。"""
    conn = connect(config.paths.db_file)
    try:
        overrides = dict(conn.execute(
            "SELECT key, value FROM app_meta WHERE key IN (?, ?)",
            (SYNC_INTERVAL_KEY, SYNC_QUIET_KEY),
        ).fetchall())
    finally:
        conn.close()

    interval = config.sync.default_interval_minutes
    try:
        override = int(overrides.get(SYNC_INTERVAL_KEY, ""))
        if 60 <= override <= 10080:
            interval = override
    except ValueError:
        pass
    quiet = overrides.get(SYNC_QUIET_KEY, config.sync.quiet_hours)
    return interval, quiet


def effective_interval(config: AppConfig, row, *, defaults=None) -> int:
    value = int(row["sync_interval_minutes"] or 0)
    return value if value > 0 else (defaults or read_sync_defaults(config))[0]


def effective_quiet(config: AppConfig, row, *, defaults=None) -> str:
    return (row["quiet_hours"] or "").strip() or (defaults or read_sync_defaults(config))[1]


# 成功一轮后，把「下次抓取」按账号散开的最大秒数。
#
# 为什么需要：8 个号的周期都是 360 分钟时，`run_once` 在同一分钟内依次抓完，
# 于是 `next_sync_at` 全落在同一分钟，六个小时后又是一次 8 连发。
# 2026-11-29 一天内三次 `-2041`，怀疑和这种瞬时集中有关（8 个列表请求
# 在 16 秒内打完）。散开 0~5 分钟能把并发压到 1~2 个。
JITTER_WINDOW_SECONDS = 300


def schedule_jitter(account_key: str, window: int = JITTER_WINDOW_SECONDS) -> int:
    """按账号算一个**稳定**的错峰偏移（秒）。

    用 md5 当种子而不是 random：
    - 同一个号每次算出来一样，重启/重算不会重新洗牌；
    - 不同号落在窗口内不同位置，天然散开。
    """

    if window <= 0:
        return 0
    digest = hashlib.md5(str(account_key).encode("utf-8")).hexdigest()
    return int(digest[:8], 16) % int(window)


def compute_next_at(config: AppConfig, row, *, status: str) -> str:
    """按“抓取更新机制”算出下次时间：状态 + 周期 + 禁止时段 + 账号错峰。"""

    now = datetime.now(CHINA_TZ)
    defaults = read_sync_defaults(config)
    if status == "risk_control":
        base = now + timedelta(seconds=config.wechrss.risk_pause_seconds)
    elif status == "auth_expired":
        base = now + timedelta(minutes=30)
    elif status == "error":
        base = now + timedelta(minutes=15)
    else:
        base = now + timedelta(minutes=effective_interval(config, row, defaults=defaults))
        # 只在「正常成功」这条路上错峰：失败后的重试本来就该尽快，不该再拖。
        base += timedelta(seconds=schedule_jitter(row["account_key"]))
    quiet = effective_quiet(config, row, defaults=defaults)
    return _shift_out_of_quiet(base, quiet).isoformat(timespec="seconds")


def _mark_result(config: AppConfig, account_key: str, status: str) -> None:
    conn = connect(config.paths.db_file)
    try:
        row = find_account(conn, account_key)
        if row is None:
            return
        mark_synced(
            conn,
            account_key,
            status=status,
            next_sync_at=compute_next_at(config, row, status=status),
        )
        # 心跳：只要这一轮真抓成功了就记一笔，给 /api/health 和 supervisor 自检用。
        # 风控门闩期间走不到这里（run_forever 在门闩处就 continue 了），
        # 所以「太久没有成功记录」能反过来暴露停摆。
        if status == "ok":
            set_setting(conn, WECHAT_SUCCESS_KEY, now_iso())
        conn.commit()
    finally:
        conn.close()


def run_once(config: AppConfig, book_ids: list[str] | None = None) -> list[SyncStats]:
    """默认同步 active 账号；共享凭证失效或触发风控时提前结束。"""

    if book_ids is None:
        init_db(config.paths.db_file)
        conn = connect(config.paths.db_file)
        try:
            book_ids = [
                row["account_key"] for row in list_accounts(conn, "wechat")
            ]
        finally:
            conn.close()

    store = CredentialStore(config.wechrss.credentials)
    results: list[SyncStats] = []
    for book_id in book_ids:
        stats = sync_account(config, book_id, store=store)
        results.append(stats)
        _mark_result(config, book_id, stats.status)
        logger.info("同步完成：%s", stats.summary())
        if stats.status in {"auth_expired", "risk_control", "paused"}:
            break
    return results


def run_forever(config: AppConfig) -> None:
    """每 60 秒做一次**本地**到期检查；只有到期的号才发出站请求。

    风控门闩非 0 时整段不探测，等人工 `--resume`。
    """

    while True:
        try:
            if pause_until(config) != 0:
                # 门闩期间不发出站请求，但只睡一小段。
                # 之前是 sleep(3600)：控制台点了「解除暂停」后，还得等最多一小时
                # 才重新开始抓（2026-11-28 实测踩到）。每分钟读一次库的代价可以忽略。
                time.sleep(60)
                continue

            conn = connect(config.paths.db_file)
            try:
                due = due_accounts(conn, channel="wechat")
            finally:
                conn.close()

            for row in due:
                result = sync_account(config, row["account_key"])
                _mark_result(config, row["account_key"], result.status)
                logger.info("同步完成：%s", result.summary())
                if result.status in {"auth_expired", "risk_control", "paused"}:
                    break

            time.sleep(60)
        except Exception as exc:  # noqa: BLE001
            logger.error("同步失败：%s；300 秒后重试", exc)
            time.sleep(300)


def refresh_credentials(config: AppConfig) -> dict:
    """立刻续期一次凭证（等价于 wechrss 控制台的「立即续期」）。

    ## 为什么需要一个人工入口

    微信读书对 `/mp/chapters` 的拒绝有两种完全不同的原因，但只给同一个码类：

    - 真的临时限流/风控；
    - 会话需要处理（wechrss 里表现为「需要处理连接」，点一下「立即续期」就好）。

    上游不会说明是哪一种，本地也无法区分。所以保留"不自动重试"的保守策略
    （见 `docs/archive/wechat-risk-analysis.md` 的建议 2），但把「立即续期」
    做成一个明确的人工动作——这正是 2026-11-28 用户在原版 wechrss 里
    用来恢复的按钮。

    续期失败时抛 `WeReadAuthError` / `RiskControlError` / `FetcherError`，
    由调用方决定怎么展示；这里只负责「续期 + 写回凭证文件」。
    """

    store = CredentialStore(config.wechrss.credentials)
    record = store.get_record()
    auth = WeReadAuthClient(timeout=config.wechrss.timeout_seconds)
    refreshed = auth.refresh(record)
    store.save_record(refreshed)
    return {
        "vid": refreshed.vid,
        "name": refreshed.name,
        "profile": refreshed.profile,
        "updated_at": refreshed.updatedAt,
        # 上游可能直接返回同一个 token（说明会话本来就有效），把它区分出来，
        # 免得用户看到"续期成功"却以为 token 换了。
        "token_changed": refreshed.accessToken != record.accessToken,
    }


def run_login(config: AppConfig) -> int:
    """扫码登录：二维码存成 PNG，终端轮询直到成功/过期。

    控制台做好之后，这个函数会被控制台直接调用（二维码用 base64 渲染）。
    """

    store = CredentialStore(config.wechrss.credentials)
    auth = WeReadAuthClient(timeout=config.wechrss.timeout_seconds)
    manager = LoginManager(auth, store.save_record)
    state = manager.start()

    qr_path = Path(config.paths.data_dir) / "login-qr.png"
    printed = False
    deadline = time.time() + 310
    while time.time() < deadline:
        state = manager.status()
        status = state.get("status", "")
        if state.get("qr") and not printed:
            _, _, b64 = state["qr"].partition(",")
            qr_path.parent.mkdir(parents=True, exist_ok=True)
            qr_path.write_bytes(base64.b64decode(b64))
            print(f"二维码已保存：{qr_path}")
            print(f"确认地址：{state.get('confirmUrl', '')}")
            printed = True
        print(f"[{status}] {state.get('message', '')}")
        if status in {"success", "expired", "declined", "cancelled", "error"}:
            break
        time.sleep(2)
    return 0 if state.get("status") == "success" else 1


def main() -> None:
    parser = argparse.ArgumentParser(description="微信读书同步（写入 info.db）")
    parser.add_argument("--config", default=None)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--loop", action="store_true")
    parser.add_argument("--book", default=None, help="只同步一个 book_id")
    parser.add_argument("--login", action="store_true", help="扫码登录微信读书")
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="立即续期一次凭证（不扫码，等价于控制台的「立即续期」）",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="手动解除风控暂停（确认上游已恢复再执行）",
    )
    parser.add_argument(
        "--backfill",
        type=int,
        default=0,
        metavar="PAGES",
        help="补历史：配合 --book，按 offset 往前翻 N 页（不进定时任务）",
    )
    parser.add_argument("--limit", type=int, default=20)
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    config = load_config(args.config)

    if args.login:
        raise SystemExit(run_login(config))

    if args.refresh:
        try:
            result = refresh_credentials(config)
        except (WeReadAuthError, FetcherError) as exc:
            print(f"续期失败：{exc}")
            raise SystemExit(1)
        changed = "拿到新 token" if result["token_changed"] else "token 未变化（会话本来就有效）"
        print(f"续期成功：{result['name'] or result['vid']}，{changed}")
        return

    if args.resume:
        resume(config)
        print("已解除风控暂停")
        return

    if args.backfill:
        if not args.book:
            raise SystemExit("--backfill 需要同时指定 --book（避免误对全部账号翻页）")
        stats = backfill_account(
            config, args.book, pages=args.backfill, limit=args.limit
        )
        print(stats.summary())
        return

    if args.loop and not args.once:
        run_forever(config)
        return

    books = [args.book] if args.book else None
    if books:
        for book in books:
            stats = sync_account(config, book, limit=args.limit)
            _mark_result(config, book, stats.status)
            print(stats.summary())
        return

    for stats in run_once(config):
        print(stats.summary())


if __name__ == "__main__":
    main()
