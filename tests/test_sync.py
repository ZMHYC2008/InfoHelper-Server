"""微信同步（`app/sync.py`）测试。

全部用假 fetcher / 假凭证，**不联网**：

- 正常同步只写 `feed(kind='new')`；
- 重复同步同一批不产生事件（新契约：抓到就不更新）；
- 账号不存在时用 book_id 占位，已存在时不覆盖展示名；
- 风控 / 登录失效写进 `app_meta.account_issue`；
- `run_once` 同步全部微信账号，并把 `last_status` / `next_sync_at` 写回。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

from app import db as dbmod
from app import sync
from app.wechat.errors import (
    AuthExpiredError,
    FetcherError,
    RiskControlError,
    WeReadAuthError,
)
from app.wechat.models import Article, WeReadCredentials


def make_config(tmp_path: Path) -> SimpleNamespace:
    """sync 只用到 paths / wechrss 的少数字段，用最小假对象即可。"""

    return SimpleNamespace(
        paths=SimpleNamespace(
            db_file=tmp_path / "data" / "info.db",
            data_dir=tmp_path / "data",
        ),
        wechrss=SimpleNamespace(
            credentials=tmp_path / "data" / "credentials.json",
            request_interval_seconds=2.0,
            timeout_seconds=20.0,
            ingest_interval_seconds=30,
            sync_interval_seconds=1800,
            risk_pause_seconds=21600,
        ),
        sync=SimpleNamespace(default_interval_minutes=360, quiet_hours=""),
    )


def make_article(
    review_id: str,
    title: str,
    *,
    url: str = "",
    summary: str = "",
    cover_url: str = "",
    publish_at: int = 1700000000,
) -> Article:
    return Article(
        review_id=review_id,
        book_id="MP_WXS_1",
        title=title,
        summary=summary,
        cover_url=cover_url,
        url=url,
        publish_at=publish_at,
    )


class FakeStore:
    """只读写内存凭证，不碰 credentials.json。"""

    def __init__(self, record: WeReadCredentials | None = None) -> None:
        self.record = record
        self.saved: list[WeReadCredentials] = []

    def get_record(self) -> WeReadCredentials:
        if self.record is None:
            raise FetcherError("尚未登录微信读书，请先扫码登录")
        return self.record

    def save_record(self, record: WeReadCredentials) -> None:
        self.saved.append(record)
        self.record = record


def seed_account(
    config: SimpleNamespace,
    account_key: str = "MP_WXS_1",
    display_name: str = "测试号",
    *,
    channel: str = "wechat",
    next_sync_at: str | None = None,
) -> None:
    """v3：账号没有 active，排期看 next_sync_at（NULL = 不抓）。"""

    dbmod.init_db(config.paths.db_file)
    conn = dbmod.connect(config.paths.db_file)
    try:
        dbmod.upsert_account(
            conn, channel, account_key, display_name, dbmod.now_iso()
        )
        if next_sync_at is not None:
            dbmod.set_account_meta(conn, account_key, next_sync_at=next_sync_at)
        conn.commit()
    finally:
        conn.close()


def patch_fetch(monkeypatch, articles: list[Article]) -> list[str]:
    """把 `sync._fetch_articles` 换掉，返回收到的 book_id 列表。"""

    calls: list[str] = []

    def fake(config, store, book_id, *, limit, auth_client):
        calls.append(book_id)
        return list(articles)

    monkeypatch.setattr(sync, "_fetch_articles", fake)
    return calls


def feed_kinds(config: SimpleNamespace) -> list[str]:
    conn = dbmod.connect(config.paths.db_file)
    try:
        return [
            row["kind"]
            for row in conn.execute("SELECT kind FROM feed ORDER BY seq")
        ]
    finally:
        conn.close()


def account_issue(config: SimpleNamespace) -> str:
    conn = dbmod.connect(config.paths.db_file)
    try:
        return dbmod.get_setting(conn, "account_issue")
    finally:
        conn.close()


def setting(config: SimpleNamespace, key: str, default: str = "") -> str:
    conn = dbmod.connect(config.paths.db_file)
    try:
        return dbmod.get_setting(conn, key, default)
    finally:
        conn.close()


def pause_until(config: SimpleNamespace) -> int:
    return int(setting(config, "risk_pause_until", "0") or 0)


def set_pause_until(config: SimpleNamespace, epoch: int) -> None:
    conn = dbmod.connect(config.paths.db_file)
    try:
        dbmod.set_setting(conn, "risk_pause_until", str(epoch))
    finally:
        conn.close()


# ---------------------------------------------------------------- 正常同步


def test_sync_account_writes_articles_and_new_events(
    tmp_path: Path, monkeypatch
) -> None:
    config = make_config(tmp_path)
    seed_account(config)
    patch_fetch(
        monkeypatch,
        [
            make_article(
                "r1",
                "标题1",
                url="https://mp.weixin.qq.com/s/1?from=timeline",
                summary="摘要1",
                cover_url="https://img/1.jpg",
            ),
            make_article("r2", "标题2", publish_at=1700000100),
        ],
    )

    stats = sync.sync_account(config, "MP_WXS_1", store=FakeStore())

    assert stats.status == "ok"
    assert stats.received == 2
    assert stats.new == 2
    assert stats.errors == []

    conn = dbmod.connect(config.paths.db_file)
    try:
        articles = conn.execute(
            "SELECT article_key, url, url_status, title, summary, cover_url, "
            "published_at FROM article ORDER BY article_key"
        ).fetchall()
        assert [row["article_key"] for row in articles] == [
            "MP_WXS_1:r1",
            "MP_WXS_1:r2",
        ]
        assert articles[0]["title"] == "标题1"
        assert articles[0]["summary"] == "摘要1"
        assert articles[0]["cover_url"] == "https://img/1.jpg"
        assert articles[0]["url_status"] == "ready"
        # 没 URL 的文章状态是 pending，不是 ready
        assert articles[1]["url"] is None
        assert articles[1]["url_status"] == "pending"
        # 发布时间按 publish_at 换算成 +08:00
        assert articles[1]["published_at"] == "2023-11-15T06:15:00+08:00"
    finally:
        conn.close()

    # 只发 new，一篇一条
    assert feed_kinds(config) == ["new", "new"]
    # 成功同步会清掉旧的 account_issue
    assert account_issue(config) == ""


def test_sync_account_twice_emits_no_updated_events(
    tmp_path: Path, monkeypatch
) -> None:
    """重复同步同一批：new=0，feed 不增加（没有 updated 事件）。"""

    config = make_config(tmp_path)
    seed_account(config)
    patch_fetch(
        monkeypatch,
        [make_article("r1", "标题1"), make_article("r2", "标题2")],
    )

    first = sync.sync_account(config, "MP_WXS_1", store=FakeStore())
    assert first.new == 2

    second = sync.sync_account(config, "MP_WXS_1", store=FakeStore())

    assert second.status == "ok"
    assert second.received == 2
    assert second.new == 0
    assert feed_kinds(config) == ["new", "new"]


# ---------------------------------------------------------------- 风控门闩保护
#
# 2026-11-24 修的真问题：`_write_articles` 每次写库成功都无条件
# `set_setting("risk_pause_until", "0")`，把"必须人工确认才恢复"的保证抹掉。
#
# 触发路径：门闩建立前就在飞的请求回来时；或控制台同步线程与后台循环并发时。
# 这些测试锁住"写库成功不得清除门闩"这条约束。


def test_successful_write_does_not_clear_risk_gate(
    tmp_path: Path, monkeypatch
) -> None:
    """成功写库**不能**把风控门闩清零。

    ## 为什么要直接测 `_write_articles`

    真实触发路径是**并发**：
    - 门闩建立**之前**就发出、还没回来的请求，回来时顺手把它抹掉；
    - 控制台同步线程和后台 `run_forever` 是两个独立入口、各持独立限速器。

    `sync_account` 入口处有门闩检查（门闩在就直接 `paused`），
    所以从入口测不出这个问题 —— 必须直接调写库函数，
    模拟"检查时还没门闩、写库时门闩已经建立"的时序。
    """

    config = make_config(tmp_path)
    seed_account(config)
    patch_fetch(monkeypatch, [make_article("r1", "标题1")])

    # 模拟：请求已经发出（门闩尚不存在），此时另一个入口写上了门闩
    set_pause_until(config, 9_999_999_999)

    written = sync._write_articles(
        config, "MP_WXS_1", [make_article("r1", "标题1")]
    )

    assert written == 1
    # 门闩必须还在
    assert pause_until(config) == 9_999_999_999


def test_successful_write_keeps_account_issue_while_gate_active(
    tmp_path: Path, monkeypatch
) -> None:
    """门闩还活着时，不要把 account_issue 清成空。

    否则控制台显示"正常"，实际却处于停机状态，自相矛盾。
    """

    config = make_config(tmp_path)
    seed_account(config)
    set_pause_until(config, 9_999_999_999)
    conn = dbmod.connect(config.paths.db_file)
    try:
        dbmod.set_setting(conn, "account_issue", "risk_control")
    finally:
        conn.close()

    sync._write_articles(config, "MP_WXS_1", [make_article("r1", "标题1")])

    assert pause_until(config) == 9_999_999_999
    assert account_issue(config) == "risk_control"


def test_expired_gate_is_not_cleared_automatically(
    tmp_path: Path, monkeypatch
) -> None:
    """门闩到期（epoch 已过）也不会被自动清 —— 必须人工 resume。

    设计如此：到期只意味着"可以试了"，不代表上游真的恢复。
    """

    config = make_config(tmp_path)
    seed_account(config)
    set_pause_until(config, 1)  # 1970 年，早就过期了

    sync._write_articles(config, "MP_WXS_1", [make_article("r1", "标题1")])

    # 仍然保留原值（不会变成 "0"）
    assert pause_until(config) == 1


def test_resume_clears_gate_and_issue(tmp_path: Path) -> None:
    """只有 `resume`（人工确认）能清门闩。"""

    config = make_config(tmp_path)
    seed_account(config)
    set_pause_until(config, 9_999_999_999)
    conn = dbmod.connect(config.paths.db_file)
    try:
        dbmod.set_setting(conn, "account_issue", "risk_control")
    finally:
        conn.close()

    sync.resume(config)

    assert pause_until(config) == 0
    assert account_issue(config) == ""


def test_successful_write_clears_issue_when_no_gate(
    tmp_path: Path, monkeypatch
) -> None:
    """没有门闩时，成功写库照旧清掉过期的 account_issue（原有行为）。"""

    config = make_config(tmp_path)
    seed_account(config)
    conn = dbmod.connect(config.paths.db_file)
    try:
        dbmod.set_setting(conn, "account_issue", "auth_expired")
    finally:
        conn.close()

    sync._write_articles(config, "MP_WXS_1", [make_article("r1", "标题1")])

    assert pause_until(config) == 0
    assert account_issue(config) == ""


def test_paused_entry_refuses_to_fetch(tmp_path: Path, monkeypatch) -> None:
    """门闩非 0 时，同步入口直接返回 paused，不发任何请求。"""

    config = make_config(tmp_path)
    seed_account(config)
    set_pause_until(config, 9_999_999_999)

    calls = patch_fetch(monkeypatch, [make_article("r1", "标题1")])
    stats = sync.sync_account(config, "MP_WXS_1", store=FakeStore())

    assert stats.status == "paused"
    assert calls == []          # 关键：一次上游请求都没发


# ---------------------------------------------------------------- 账号占位


def test_sync_account_uses_book_id_when_account_missing(
    tmp_path: Path, monkeypatch
) -> None:
    """手动同步一个还没入库的号：先用 book_id 占位。"""

    config = make_config(tmp_path)
    patch_fetch(monkeypatch, [])

    stats = sync.sync_account(config, "MP_WXS_9", store=FakeStore())

    assert stats.status == "ok"
    assert stats.received == 0

    conn = dbmod.connect(config.paths.db_file)
    try:
        row = conn.execute(
            "SELECT channel, account_key, display_name FROM account"
        ).fetchone()
    finally:
        conn.close()

    assert row is not None
    assert row["channel"] == "wechat"
    assert row["account_key"] == "MP_WXS_9"
    assert row["display_name"] == "MP_WXS_9"


def test_sync_account_keeps_existing_display_name(
    tmp_path: Path, monkeypatch
) -> None:
    """已存在的账号不要被 book_id 覆盖掉真实名字。"""

    config = make_config(tmp_path)
    seed_account(config, "MP_WXS_1", "真实公众号名")
    patch_fetch(monkeypatch, [])

    sync.sync_account(config, "MP_WXS_1", store=FakeStore())

    conn = dbmod.connect(config.paths.db_file)
    try:
        row = conn.execute(
            "SELECT display_name FROM account WHERE account_key = 'MP_WXS_1'"
        ).fetchone()
    finally:
        conn.close()

    assert row["display_name"] == "真实公众号名"


# ---------------------------------------------------------------- 错误状态


def test_sync_account_risk_control_records_issue(
    tmp_path: Path, monkeypatch
) -> None:
    config = make_config(tmp_path)
    seed_account(config)

    def boom(*args, **kwargs):
        raise RiskControlError("微信读书返回风控/限频错误 -2041")

    monkeypatch.setattr(sync, "_fetch_articles", boom)

    stats = sync.sync_account(config, "MP_WXS_1", store=FakeStore())

    assert stats.status == "risk_control"
    assert "-2041" in stats.message
    assert stats.new == 0
    assert feed_kinds(config) == []
    assert account_issue(config) == "risk_control"


def test_sync_account_auth_expired_records_issue(
    tmp_path: Path, monkeypatch
) -> None:
    config = make_config(tmp_path)
    seed_account(config)

    def boom(*args, **kwargs):
        raise AuthExpiredError("续期失败")

    monkeypatch.setattr(sync, "_fetch_articles", boom)

    stats = sync.sync_account(config, "MP_WXS_1", store=FakeStore())

    assert stats.status == "auth_expired"
    assert stats.message == "续期失败"
    assert account_issue(config) == "auth_expired"


def test_sync_account_generic_fetch_error_is_error_status(
    tmp_path: Path, monkeypatch
) -> None:
    config = make_config(tmp_path)
    seed_account(config)

    def boom(*args, **kwargs):
        raise FetcherError("接口返回非 JSON")

    monkeypatch.setattr(sync, "_fetch_articles", boom)

    stats = sync.sync_account(config, "MP_WXS_1", store=FakeStore())

    assert stats.status == "error"
    assert account_issue(config) == "error"


# ---------------------------------------------------------------- 续期


def test_fetch_articles_refreshes_once_on_auth_expired(
    tmp_path: Path, monkeypatch
) -> None:
    """登录失效：续期一次后用新 token 重试，不能无限重试。"""

    config = make_config(tmp_path)
    old = WeReadCredentials(vid="1", accessToken="old-token")
    new = WeReadCredentials(vid="1", accessToken="new-token")
    store = FakeStore(old)
    tokens: list[str] = []

    class FakeClient:
        def __init__(self, token: str) -> None:
            self.token = token

        def get_articles(self, book_id, *, count, synckey):
            tokens.append(self.token)
            if self.token == "old-token":
                raise AuthExpiredError("登录失效")
            return [make_article("r1", "标题1")]

    def fake_make_client(config_, store_, *, record=None):
        return FakeClient((record or store_.get_record()).accessToken)

    class FakeAuthClient:
        def refresh(self, record):
            assert record.accessToken == "old-token"
            return new

    monkeypatch.setattr(sync, "_make_client", fake_make_client)

    articles = sync._fetch_articles(
        config,
        store,
        "MP_WXS_1",
        limit=20,
        auth_client=FakeAuthClient(),
    )

    assert [article.review_id for article in articles] == ["r1"]
    assert tokens == ["old-token", "new-token"]
    assert [record.accessToken for record in store.saved] == ["new-token"]


def test_fetch_articles_raises_when_refresh_fails(tmp_path: Path, monkeypatch) -> None:
    config = make_config(tmp_path)
    store = FakeStore(WeReadCredentials(vid="1", accessToken="old-token"))

    class FakeClient:
        def get_articles(self, book_id, *, count, synckey):
            raise AuthExpiredError("登录失效")

    class FakeAuthClient:
        def refresh(self, record):
            raise WeReadAuthError("没有 refreshToken")

    monkeypatch.setattr(
        sync, "_make_client", lambda config_, store_, *, record=None: FakeClient()
    )

    with pytest.raises(AuthExpiredError) as info:
        sync._fetch_articles(
            config,
            store,
            "MP_WXS_1",
            limit=20,
            auth_client=FakeAuthClient(),
        )

    assert "续期失败" in str(info.value)
    assert store.saved == []


@pytest.mark.parametrize("status, payload", [(429, None), (403, {"errcode": -2041})])
def test_sync_preserves_risk_control_during_refresh(tmp_path, monkeypatch, status, payload):
    config = make_config(tmp_path)
    store = FakeStore(WeReadCredentials(
        vid="1", accessToken="old", refreshToken="refresh", deviceId="test-device",
    ))

    def get(*args, **kwargs):
        return SimpleNamespace(status_code=401)

    def post(*args, **kwargs):
        return SimpleNamespace(status_code=status, json=lambda: payload)

    monkeypatch.setattr(requests.Session, "get", get)
    monkeypatch.setattr(requests.Session, "post", post)
    monkeypatch.setattr(sync, "shared_limiter", lambda _: SimpleNamespace(wait=lambda: None))
    stats = sync.sync_account(config, "MP_WXS_1", store=store)
    assert stats.status == account_issue(config) == "risk_control"
    assert not store.saved


def test_sync_classifies_read_timeout_as_fetch_error(tmp_path, monkeypatch):
    config = make_config(tmp_path)
    store = FakeStore(WeReadCredentials(vid="1", accessToken="old"))

    def get(*args, **kwargs):
        raise requests.Timeout("not for display")

    monkeypatch.setattr(requests.Session, "get", get)
    monkeypatch.setattr(sync, "shared_limiter", lambda _: SimpleNamespace(wait=lambda: None))
    stats = sync.sync_account(config, "MP_WXS_1", store=store)
    assert stats.status == "error"
    assert "Timeout" in stats.message
    assert "not for display" not in stats.message


# ---------------------------------------------------------------- run_once


def test_run_once_initializes_empty_db(tmp_path):
    assert sync.run_once(make_config(tmp_path)) == []


@pytest.mark.parametrize("exc_type", [RiskControlError, AuthExpiredError, FetcherError])
def test_run_once_stops_only_on_shared_credential_problem(tmp_path, monkeypatch, exc_type):
    config = make_config(tmp_path)
    calls = []

    def fetch(config, store, book_id, *, limit, auth_client):
        calls.append(book_id)
        if book_id == "MP_WXS_1":
            raise exc_type("测试失败")
        return [make_article("r2", "第二个账号")]

    monkeypatch.setattr(sync, "_fetch_articles", fetch)
    results = sync.run_once(config, ["MP_WXS_1", "MP_WXS_2"])
    if exc_type is FetcherError:
        assert calls == ["MP_WXS_1", "MP_WXS_2"]
        assert [result.status for result in results] == ["error", "ok"]
        assert account_issue(config) == ""
        assert feed_kinds(config) == ["new"]
    else:
        assert calls == ["MP_WXS_1"]
        status = "risk_control" if exc_type is RiskControlError else "auth_expired"
        assert [result.status for result in results] == [status]
        assert account_issue(config) == status


def test_run_once_syncs_all_wechat_accounts(
    tmp_path: Path, monkeypatch
) -> None:
    """v3：`run_once` 同步全部微信账号（到期判断在 run_forever 里做）。"""

    config = make_config(tmp_path)
    seed_account(config, "MP_WXS_1", "公众号A")
    seed_account(config, "MP_WXS_2", "公众号B")
    # 官网部门不是微信渠道，不能混进来
    seed_account(config, "jwc", "教务处", channel="site")

    calls = patch_fetch(monkeypatch, [])

    results = sync.run_once(config)

    assert calls == ["MP_WXS_1", "MP_WXS_2"]
    assert [stats.book_id for stats in results] == ["MP_WXS_1", "MP_WXS_2"]
    assert [stats.status for stats in results] == ["ok", "ok"]


def test_run_once_writes_schedule_state(tmp_path: Path, monkeypatch) -> None:
    """同步结果落到 last_status / last_synced_at，并算好下一次 next_sync_at。"""

    config = make_config(tmp_path)
    seed_account(config, "MP_WXS_1", "公众号A")
    patch_fetch(monkeypatch, [make_article("r1", "标题1")])

    sync.run_once(config)

    conn = dbmod.connect(config.paths.db_file)
    try:
        row = dbmod.find_account(conn, "MP_WXS_1")
    finally:
        conn.close()

    assert row["last_status"] == "ok"
    assert row["last_synced_at"] is not None
    assert row["next_sync_at"] is not None


def test_run_once_honours_explicit_book_ids(tmp_path: Path, monkeypatch) -> None:
    """显式给 book_ids 时不再查库，直接同步这些号。"""

    config = make_config(tmp_path)
    seed_account(config, "MP_WXS_2", "公众号B")

    calls = patch_fetch(monkeypatch, [])

    results = sync.run_once(config, ["MP_WXS_2"])

    assert calls == ["MP_WXS_2"]
    assert [stats.book_id for stats in results] == ["MP_WXS_2"]


def test_paused_loop_rechecks_gate_within_a_minute(
    tmp_path: Path, monkeypatch
) -> None:
    """门闩非 0 时不能睡满一小时。

    2026-11-28 实测：控制台点了「解除暂停」，但 sync worker 卡在
    `sleep(3600)` 里，最多要等一小时才重新开始抓。现在改成每分钟重读一次。
    """

    import time as time_module

    config = make_config(tmp_path)
    dbmod.init_db(config.paths.db_file)
    set_pause_until(config, int(time_module.time()) + 3600)

    sleeps: list[float] = []
    paused_checks = {"n": 0}
    real_pause = sync.pause_until

    def counting_pause(cfg):
        paused_checks["n"] += 1
        return real_pause(cfg)

    def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) >= 3:
            raise KeyboardInterrupt

    monkeypatch.setattr(sync, "pause_until", counting_pause)
    monkeypatch.setattr(sync.time, "sleep", fake_sleep)

    with pytest.raises(KeyboardInterrupt):
        sync.run_forever(config)

    assert paused_checks["n"] >= 3, "被门闩挡住时也必须反复检查，不能一睡到底"
    assert sleeps and all(seconds <= 60 for seconds in sleeps), sleeps


# ---------------------------------------------------------------- 立即续期

def test_refresh_credentials_writes_back_new_token(tmp_path: Path, monkeypatch) -> None:
    """续期成功后要落盘，并且能区分「拿到新 token」和「token 没变」。"""

    from dataclasses import replace

    from app.wechat.models import WeReadCredentials

    config = make_config(tmp_path)
    dbmod.init_db(config.paths.db_file)
    store = sync.CredentialStore(config.wechrss.credentials)
    store.save_record(
        WeReadCredentials(
            vid="939678785",
            accessToken="old-token",
            refreshToken="r" * 20,
            deviceId="eink" + "0" * 28,
            profile="eink-2.1.2",
            name="测试号",
        )
    )

    class FakeAuth:
        def __init__(self, timeout=None):
            self.timeout = timeout

        def refresh(self, record):
            return replace(record, accessToken="new-token", updatedAt=1_800_000_000)

    monkeypatch.setattr(sync, "WeReadAuthClient", FakeAuth)

    result = sync.refresh_credentials(config)

    assert result["token_changed"] is True
    assert result["vid"] == "939678785"
    assert sync.CredentialStore(config.wechrss.credentials).get_record().accessToken == "new-token"


def test_refresh_credentials_reports_unchanged_token(tmp_path: Path, monkeypatch) -> None:
    """上游经常直接返回同一个 token：这也要算续期成功，但不能谎称换了 token。"""

    from app.wechat.models import WeReadCredentials

    config = make_config(tmp_path)
    dbmod.init_db(config.paths.db_file)
    store = sync.CredentialStore(config.wechrss.credentials)
    store.save_record(
        WeReadCredentials(
            vid="939678785",
            accessToken="same-token",
            refreshToken="r" * 20,
            deviceId="eink" + "0" * 28,
            profile="eink-2.1.2",
        )
    )

    class FakeAuth:
        def __init__(self, timeout=None):
            pass

        def refresh(self, record):
            return record

    monkeypatch.setattr(sync, "WeReadAuthClient", FakeAuth)

    result = sync.refresh_credentials(config)

    assert result["token_changed"] is False
    assert sync.CredentialStore(config.wechrss.credentials).get_record().accessToken == "same-token"


def test_refresh_credentials_propagates_auth_error(tmp_path: Path, monkeypatch) -> None:
    """续期失败不能被吞掉，CLI / 控制台都要看到原因。"""

    from app.wechat.models import WeReadCredentials

    config = make_config(tmp_path)
    dbmod.init_db(config.paths.db_file)
    sync.CredentialStore(config.wechrss.credentials).save_record(
        WeReadCredentials(
            vid="939678785",
            accessToken="old",
            refreshToken="r" * 20,
            deviceId="eink" + "0" * 28,
            profile="eink-2.1.2",
        )
    )

    class FailingAuth:
        def __init__(self, timeout=None):
            pass

        def refresh(self, record):
            raise WeReadAuthError("当前会话设备画像不支持续期")

    monkeypatch.setattr(sync, "WeReadAuthClient", FailingAuth)

    with pytest.raises(WeReadAuthError):
        sync.refresh_credentials(config)


# ---------------------------------------------------------------- 错峰

def test_schedule_jitter_is_stable_and_spread() -> None:
    """同一个号每次算出来一样；8 个号不要挤在少数几个点上。"""

    from app.sync import JITTER_WINDOW_SECONDS, schedule_jitter

    first = schedule_jitter("MP_WXS_3073501248")
    assert first == schedule_jitter("MP_WXS_3073501248")
    assert 0 <= first < JITTER_WINDOW_SECONDS

    values = {schedule_jitter(f"MP_WXS_{index}") for index in range(8)}
    assert len(values) >= 6


def test_compute_next_at_spreads_accounts(tmp_path: Path) -> None:
    """8 个号同一批抓完后，下次时间不应该落在同一分钟。"""

    from datetime import datetime

    config = make_config(tmp_path)
    dbmod.init_db(config.paths.db_file)
    rows = [
        {"account_key": f"MP_WXS_{index}", "sync_interval_minutes": 0, "quiet_hours": ""}
        for index in range(8)
    ]
    times = [sync.compute_next_at(config, row, status="ok") for row in rows]
    parsed = [datetime.fromisoformat(value) for value in times]

    assert len(set(times)) > 1, times
    span = (max(parsed) - min(parsed)).total_seconds()
    assert 0 < span <= 300


def test_failure_paths_are_not_delayed(tmp_path: Path) -> None:
    """失败重试要尽快，不该被错峰拖后。"""

    from datetime import datetime, timedelta

    config = make_config(tmp_path)
    dbmod.init_db(config.paths.db_file)
    row = {"account_key": "MP_WXS_1", "sync_interval_minutes": 0, "quiet_hours": ""}

    before = datetime.now(sync.CHINA_TZ)
    value = datetime.fromisoformat(sync.compute_next_at(config, row, status="error"))
    assert value - before <= timedelta(minutes=15, seconds=5)
