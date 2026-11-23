"""一次性抓取账号头像（抓完写进 DB，以后不再更新）。

## 两类账号

- **官网账号**（`channel="site"`）：用所属部门站点的 favicon。
  host 取自 `app/hdusite/sources.py` 的 `PUBLIC_SOURCES`。
  依次尝试 `https://<host>/favicon.ico`、`/favicon.png`、
  `/apple-touch-icon.png`；都 404 时再读首页的 `<link rel="icon">`
  （学校站点普遍把图标放在 `/_upload/tpl/.../favicon.ico`）。
  下载到 `data/avatars/site_<account_key>.<ext>`，并把
  `account.avatar_url` 写成 `/avatars/site_<account_key>.<ext>`。

- **微信账号**（`channel="wechat"`）：从微信读书 `/book/info` 找公众号头像
  （找不到就退回 `/mp/chapters` 首篇的 `mpInfo.avatar`，再退到文章页的
  `profile_avatar`），下载到 `data/avatars/wechat_<account_key>.<ext>`。

## 微信风控（重要）

2026-11 微信读书接口处于风控暂停期，**本脚本默认绝不请求微信**：

- 不带 `--wechat` 时不会 import/构造微信客户端，也不会发任何微信请求；
- 等风控恢复后再显式运行：

      .venv\\Scripts\\python.exe tools\\fetch_avatars.py --wechat

如果凭证缺失、接口报风控/登录失效，脚本只打印说明并跳过，不批量重试。

## 用法

    .venv\\Scripts\\python.exe tools\\fetch_avatars.py --site      # 只抓官网
    .venv\\Scripts\\python.exe tools\\fetch_avatars.py --wechat    # 只抓微信（风控恢复后）
    .venv\\Scripts\\python.exe tools\\fetch_avatars.py --site --wechat
    .venv\\Scripts\\python.exe tools\\fetch_avatars.py --site --force  # 重抓

## 幂等

`avatar_url` 非空且对应本地文件存在时跳过（`--force` 覆盖）。
favicon 请求失败只跳过该账号，不影响其余账号。
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import requests
from bs4 import BeautifulSoup

from app.config import DEFAULT_CONFIG_PATH, load_config
from app.db import connect, set_account_meta
from app.hdusite.sources import PUBLIC_SOURCES
from app.wechat import (
    AuthExpiredError,
    CredentialStore,
    FetcherError,
    RiskControlError,
    WeReadAuthClient,
    WeReadMobileClient,
)
from app.wechat.models import BROWSER_UA

# favicon 很小；超过这个大小基本是错误页/压缩包，直接放弃
MAX_AVATAR_BYTES = 2 * 1024 * 1024
REQUEST_TIMEOUT = 15.0
AVATAR_DIR_NAME = "avatars"
AVATAR_URL_PREFIX = f"/{AVATAR_DIR_NAME}/"

# 微信文章页被风控拦截时的特征文案（和 app/wechat/identity.py 一致）
_BLOCK_MARKERS = ("当前环境异常", "完成验证后即可继续访问", "访问过于频繁", "操作频繁")

# 头像字段名（归一化后比较：小写、去掉下划线/连字符）。
# `mpInfo.avatar` 是实测存在的字段（见 docs/wechrss-adapter-notes.md）。
_AVATAR_KEYS = {
    "avatar",
    "avatarurl",
    "profileavatar",
    "profile_avatar",
    "roundheadimg",
    "headimg",
    "headimgurl",
    "head_img",
}

_MAGIC_PREFIXES: tuple[tuple[bytes, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"\xff\xd8\xff", "jpg"),
    (b"GIF87a", "gif"),
    (b"GIF89a", "gif"),
    (b"\x00\x00\x01\x00", "ico"),
)


def _out(message: str = "") -> None:
    print(message, flush=True)


def _setup_console() -> None:
    """Windows 控制台默认可能是 GBK，统一成 UTF-8 避免中文乱码。"""

    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


# ---------------------------------------------------------------- 图片识别/下载


def sniff_image_extension(data: bytes) -> str | None:
    """按文件头判断图片类型。返回扩展名；不是支持的图片就返回 None。

    favicon 请求失败时，不少站点会返回 200 + HTML 错误页。
    只认 magic bytes，避免把 HTML 存成 .ico。
    """

    if not data:
        return None
    for prefix, ext in _MAGIC_PREFIXES:
        if data.startswith(prefix):
            return ext
    # WebP: RIFF....WEBP
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def download_image(
    session: requests.Session,
    url: str,
    *,
    referer: str | None = None,
) -> tuple[bytes, str] | None:
    """下载并校验一张图片。失败返回 None（只打印原因，不抛异常）。"""

    headers = {"Referer": referer} if referer else {}
    try:
        with session.get(
            url,
            timeout=REQUEST_TIMEOUT,
            stream=True,
            allow_redirects=True,
            headers=headers,
        ) as response:
            if response.status_code != 200:
                _out(f"    HTTP {response.status_code}")
                return None
            chunks: list[bytes] = []
            total = 0
            for chunk in response.iter_content(chunk_size=64 * 1024):
                if not chunk:
                    continue
                total += len(chunk)
                if total > MAX_AVATAR_BYTES:
                    _out(f"    文件超过 {MAX_AVATAR_BYTES // 1024} KiB，放弃")
                    return None
                chunks.append(chunk)
    except requests.RequestException as exc:
        _out(f"    请求失败 {type(exc).__name__}: {exc}")
        return None

    data = b"".join(chunks)
    extension = sniff_image_extension(data)
    if extension is None:
        _out("    返回内容不是支持的图片（可能是错误页），放弃")
        return None
    return data, extension


# ---------------------------------------------------------------- 本地文件/DB


def _safe_key(account_key: str) -> str:
    """账号 key 拼进文件名前先净化，保证通过 /avatars 的白名单。"""

    return re.sub(r"[^A-Za-z0-9_.-]", "_", account_key) or "unknown"


def _local_avatar_path(avatars_dir: Path, avatar_url: str | None) -> Path | None:
    """avatar_url 指向本机 /avatars/xxx 时返回对应路径，否则 None。"""

    if not avatar_url or not avatar_url.startswith(AVATAR_URL_PREFIX):
        return None
    filename = avatar_url[len(AVATAR_URL_PREFIX) :]
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", filename) or filename in {".", ".."}:
        return None
    return avatars_dir / filename


def is_already_done(
    avatars_dir: Path, avatar_url: str | None, *, force: bool
) -> bool:
    """幂等判断：`avatar_url` 非空且本地文件存在才算完成。

    远程 URL（非 `/avatars/...`）也算非空；这类账号不是本脚本产生的，
    不去覆盖。
    """

    if force or not avatar_url:
        return False
    local = _local_avatar_path(avatars_dir, avatar_url)
    if local is None:
        return True
    return local.is_file()


def save_avatar(avatars_dir: Path, filename: str, data: bytes) -> Path:
    """原子写入：先写 .tmp 再 replace，避免客户端读到半个文件。"""

    avatars_dir.mkdir(parents=True, exist_ok=True)
    target = avatars_dir / filename
    tmp = avatars_dir / f"{filename}.tmp"
    tmp.write_bytes(data)
    tmp.replace(target)
    return target


def remove_old_avatar(
    avatars_dir: Path, old_url: str | None, new_path: Path
) -> None:
    """换了扩展名时删掉旧文件，避免 avatars 目录里堆同名不同后缀的孤儿。"""

    old_path = _local_avatar_path(avatars_dir, old_url)
    if old_path is None or old_path == new_path:
        return
    try:
        if old_path.is_file():
            old_path.unlink()
            _out(f"    已删除旧文件 {old_path.name}")
    except OSError as exc:
        _out(f"    删除旧文件失败（忽略）：{exc}")


def _update_avatar(
    conn,
    avatars_dir: Path,
    channel: str,
    account_key: str,
    old_url: str | None,
    data: bytes,
    extension: str,
) -> str:
    """写文件 + 更新 account.avatar_url，返回新的 avatar_url。"""

    filename = f"{channel}_{_safe_key(account_key)}.{extension}"
    path = save_avatar(avatars_dir, filename, data)
    remove_old_avatar(avatars_dir, old_url, path)
    avatar_url = AVATAR_URL_PREFIX + filename
    set_account_meta(conn, channel, account_key, avatar_url=avatar_url)
    return avatar_url


# ---------------------------------------------------------------- 官网账号


def site_hosts() -> dict[str, str]:
    """部门 key → 站点 host（来自 PUBLIC_SOURCES，不额外硬编码）。"""

    hosts: dict[str, str] = {}
    for source in PUBLIC_SOURCES:
        host = (urlparse(source.list_url).hostname or "").strip()
        if host:
            hosts.setdefault(source.dept, host)
    return hosts


def site_candidates(host: str) -> list[str]:
    return [
        f"https://{host}/favicon.ico",
        f"https://{host}/favicon.png",
        f"https://{host}/apple-touch-icon.png",
    ]


def homepage_icon_urls(session: requests.Session, host: str) -> list[str]:
    """从首页 `<link rel="icon">` 里找图标地址。

    博达站点的模板把 favicon 放在 `/_upload/tpl/.../favicon.ico`，
    根路径 `/favicon.ico` 是 404。这里只是多给一条兜底路径，
    解析失败就当没有。
    """

    page_url = f"https://{host}/"
    try:
        response = session.get(page_url, timeout=REQUEST_TIMEOUT)
    except requests.RequestException as exc:
        _out(f"    首页请求失败 {type(exc).__name__}: {exc}")
        return []
    if response.status_code != 200:
        _out(f"    首页 HTTP {response.status_code}")
        return []

    soup = BeautifulSoup(response.text, "html.parser")
    urls: list[str] = []
    for link in soup.find_all("link"):
        rel = " ".join(link.get("rel") or []).lower()
        href = str(link.get("href") or "").strip()
        if "icon" in rel and href:
            absolute = urljoin(page_url, href)
            if absolute not in urls:
                urls.append(absolute)
    return urls


def fetch_site(config, conn, *, force: bool) -> tuple[int, int, int]:
    """抓官网账号头像。返回 (成功, 跳过, 失败)。"""

    avatars_dir = Path(config.paths.data_dir) / AVATAR_DIR_NAME
    hosts = site_hosts()
    rows = conn.execute(
        "SELECT account_key, display_name, avatar_url FROM account "
        "WHERE channel = 'site' ORDER BY account_key"
    ).fetchall()
    if not rows:
        _out("[site] 库里没有 site 账号，跳过")
        return 0, 0, 0

    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": BROWSER_UA,
            "Accept": "image/avif,image/webp,image/png,image/*,*/*;q=0.8",
        }
    )

    ok = skipped = failed = 0
    for row in rows:
        key = str(row["account_key"])
        old_url = row["avatar_url"]
        name = row["display_name"]
        _out(f"[site] {key}（{name}）")

        if is_already_done(avatars_dir, old_url, force=force):
            _out(f"    已有头像 {old_url}，跳过（--force 可重抓）")
            skipped += 1
            continue

        host = hosts.get(key)
        if not host:
            _out("    找不到对应站点 host（PUBLIC_SOURCES 里没有这个部门），跳过")
            failed += 1
            continue

        downloaded: tuple[bytes, str] | None = None
        candidates = site_candidates(host)
        for url in candidates:
            _out(f"    尝试 {url}")
            downloaded = download_image(session, url)
            if downloaded is not None:
                break

        if downloaded is None:
            _out("    标准路径都没有，改从首页 <link rel=\"icon\"> 找")
            for url in homepage_icon_urls(session, host):
                if url in candidates:
                    continue
                _out(f"    尝试 {url}")
                downloaded = download_image(session, url)
                if downloaded is not None:
                    break

        if downloaded is None:
            _out("    没有可用的 favicon，跳过该账号（不影响其余账号）")
            failed += 1
            continue

        data, extension = downloaded
        avatar_url = _update_avatar(
            conn, avatars_dir, "site", key, old_url, data, extension
        )
        _out(f"    [ok] {avatar_url}（{len(data)} 字节）")
        ok += 1

    return ok, skipped, failed


# ---------------------------------------------------------------- 微信账号


def _normalized_key(key: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(key).lower())


def find_avatar_url(
    value: Any, *, path: str = ""
) -> tuple[str, str] | None:
    """递归找头像字段，返回 (url, 字段路径)。

    先扫同一层的键，再下钻子对象：微信 `/book/info` 的结构没有文档，
    但 `mpInfo.avatar` 是实测字段，这样两种来源都能覆盖。
    """

    if isinstance(value, dict):
        for key, child in value.items():
            if (
                isinstance(child, str)
                and _normalized_key(key) in _AVATAR_KEYS
                and _looks_like_image_url(child)
            ):
                return _absolute_url(child), f"{path}{key}"
        for key, child in value.items():
            if isinstance(child, (dict, list)):
                found = find_avatar_url(child, path=f"{path}{key}.")
                if found is not None:
                    return found
    elif isinstance(value, list):
        for index, child in enumerate(value):
            found = find_avatar_url(child, path=f"{path}[{index}].")
            if found is not None:
                return found
    return None


def _looks_like_image_url(value: str) -> bool:
    candidate = value.strip()
    if candidate.startswith("//"):
        return True
    return candidate.startswith(("http://", "https://"))


def _absolute_url(value: str) -> str:
    """协议相对地址（`//mmbiz.qpic.cn/...`）补成 https。"""

    candidate = value.strip()
    return f"https:{candidate}" if candidate.startswith("//") else candidate


def latest_article_url(conn, account_key: str) -> str | None:
    row = conn.execute(
        "SELECT url FROM article WHERE channel = 'wechat' AND account_key = ? "
        "AND url IS NOT NULL AND url <> '' "
        "ORDER BY published_at DESC LIMIT 1",
        (account_key,),
    ).fetchone()
    return str(row["url"]) if row else None


def profile_avatar_from_article_page(url: str) -> str | None:
    """兜底：从公众号文章页 HTML 里取 `profile_avatar` / `round_head_img`。"""

    try:
        response = requests.get(
            url,
            timeout=REQUEST_TIMEOUT,
            headers={
                "User-Agent": BROWSER_UA,
                "Referer": "https://mp.weixin.qq.com/",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            },
        )
    except requests.RequestException as exc:
        _out(f"    文章页请求失败 {type(exc).__name__}: {exc}")
        return None

    if response.status_code != 200:
        _out(f"    文章页 HTTP {response.status_code}")
        return None
    html = response.text
    if any(marker in html for marker in _BLOCK_MARKERS):
        _out("    文章页要求人工验证（风控），跳过")
        return None

    soup = BeautifulSoup(html, "html.parser")
    node = soup.select_one("img.profile_avatar")
    if node is not None:
        source = node.get("src") or node.get("data-src")
        if source:
            return urljoin(url, str(source).strip())

    match = re.search(r"""round_head_img\s*=\s*["']([^"']+)""", html)
    if match:
        return urljoin(url, match.group(1).strip())
    return None


def wechat_avatar_url(client: WeReadMobileClient, conn, account_key: str) -> tuple[str, str] | None:
    """按 `/book/info` → 首篇文章 mpInfo → 文章页的优先级找头像。"""

    info = client.get_info(account_key)
    found = find_avatar_url(info)
    if found is not None:
        return found[0], f"/book/info:{found[1]}"

    _out("    /book/info 里没有头像字段，改看最近文章的 mpInfo")
    articles = client.get_articles(account_key, count=1, synckey=0)
    for article in articles:
        found = find_avatar_url(article.raw or {})
        if found is not None:
            return found[0], f"/mp/chapters:{found[1]}"

    _out("    mpInfo 里也没有，改看文章页 profile_avatar")
    article_url = latest_article_url(conn, account_key)
    if not article_url:
        _out("    库里没有该公众号的文章 URL，无法兜底")
        return None
    avatar = profile_avatar_from_article_page(article_url)
    return (avatar, "article-page:profile_avatar") if avatar else None


def fetch_wechat(config, conn, *, force: bool) -> tuple[int, int, int]:
    """抓微信账号头像。返回 (成功, 跳过, 失败)。

    **会请求微信读书接口**。风控暂停期间不要运行。
    """

    avatars_dir = Path(config.paths.data_dir) / AVATAR_DIR_NAME
    rows = conn.execute(
        "SELECT account_key, display_name, avatar_url FROM account "
        "WHERE channel = 'wechat' ORDER BY account_key"
    ).fetchall()
    if not rows:
        _out("[wechat] 库里没有 wechat 账号，跳过")
        return 0, 0, 0

    pending = [
        row
        for row in rows
        if not is_already_done(avatars_dir, row["avatar_url"], force=force)
    ]
    if not pending:
        _out(f"[wechat] {len(rows)} 个账号都已有头像，跳过")
        return 0, len(rows), 0

    store = CredentialStore(config.wechrss.credentials)
    try:
        record = store.get_record()
    except FetcherError as exc:
        _out(f"[wechat] 读取凭证失败：{exc}；等扫码登录后再运行")
        return 0, len(rows) - len(pending), len(pending)

    version_headers = (
        WeReadAuthClient.version_headers()
        if record.profile.startswith("eink")
        else None
    )
    client = WeReadMobileClient(
        record.accessToken,
        record.vid,
        timeout=config.wechrss.timeout_seconds,
        version_headers=version_headers,
    )
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": BROWSER_UA,
            "Accept": "image/avif,image/webp,image/png,image/*,*/*;q=0.8",
            "Referer": "https://mp.weixin.qq.com/",
        }
    )

    ok = failed = 0
    for index, row in enumerate(pending):
        key = str(row["account_key"])
        old_url = row["avatar_url"]
        name = row["display_name"]
        _out(f"[wechat] {key}（{name}）")

        try:
            found = wechat_avatar_url(client, conn, key)
        except RiskControlError as exc:
            _out(f"    遇到风控，停止本批微信抓取：{exc}")
            _out("    等风控恢复后再运行 --wechat")
            skipped_rest = len(pending) - index
            if skipped_rest > 1:
                _out(f"    剩余 {skipped_rest - 1} 个账号本次未尝试")
            failed += skipped_rest
            break
        except AuthExpiredError as exc:
            _out(f"    登录失效，停止本批微信抓取：{exc}")
            skipped_rest = len(pending) - index
            if skipped_rest > 1:
                _out(f"    剩余 {skipped_rest - 1} 个账号本次未尝试")
            failed += skipped_rest
            break
        except FetcherError as exc:
            _out(f"    接口失败，跳过该账号：{exc}")
            failed += 1
            continue

        if found is None:
            _out("    拿不到头像字段，跳过（不猜测、不扫正文图片）")
            failed += 1
            continue

        avatar_source, field = found
        _out(f"    头像来源 {field}")
        downloaded = download_image(
            session, avatar_source, referer="https://mp.weixin.qq.com/"
        )
        if downloaded is None:
            _out("    头像下载失败，跳过该账号")
            failed += 1
            continue

        data, extension = downloaded
        avatar_url = _update_avatar(
            conn, avatars_dir, "wechat", key, old_url, data, extension
        )
        _out(f"    [ok] {avatar_url}（{len(data)} 字节）")
        ok += 1

    skipped = len(rows) - len(pending)
    return ok, skipped, failed


# ---------------------------------------------------------------- 入口


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="一次性抓取账号头像（官网 favicon / 微信读书公众号头像）",
        epilog=(
            "微信头像需风控恢复后运行：加 --wechat 才会请求微信接口。\n"
            "默认不指定范围时只打印帮助，不会联网。"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--site", action="store_true", help="抓官网账号（部门站点 favicon）"
    )
    parser.add_argument(
        "--wechat",
        action="store_true",
        help="抓微信账号（会请求微信读书接口；需风控恢复后再运行）",
    )
    parser.add_argument(
        "--force", action="store_true", help="已有头像也重新抓"
    )
    parser.add_argument(
        "--config", default=None, help="配置文件路径（默认 config.toml）"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    _setup_console()
    parser = build_parser()
    args = parser.parse_args(argv)

    if not (args.site or args.wechat):
        parser.print_help()
        _out()
        _out(
            "[提示] 未指定范围：抓官网请加 --site；"
            "微信头像需风控恢复后再加 --wechat。"
        )
        return 2

    config_path = Path(args.config).resolve() if args.config else DEFAULT_CONFIG_PATH
    try:
        config = load_config(config_path)
    except Exception as exc:  # noqa: BLE001 - 配置错误要给出可读信息
        _out(f"[配置错误] {exc}")
        return 1

    avatars_dir = Path(config.paths.data_dir) / AVATAR_DIR_NAME
    _out(f"数据库：{config.paths.db_file}")
    _out(f"头像目录：{avatars_dir}")
    _out(f"模式：{'site ' if args.site else ''}{'wechat' if args.wechat else ''}"
         + ("（--force 强制重抓）" if args.force else ""))
    if args.wechat:
        _out("[注意] --wechat 会请求微信读书接口；风控暂停期间不建议运行。")
    _out()

    conn = connect(config.paths.db_file)
    try:
        total_ok = total_skipped = total_failed = 0

        if args.site:
            ok, skipped, failed = fetch_site(config, conn, force=args.force)
            total_ok += ok
            total_skipped += skipped
            total_failed += failed
            _out(f"[site] 完成：成功 {ok}，跳过 {skipped}，失败 {failed}")
            _out()

        if args.wechat:
            ok, skipped, failed = fetch_wechat(config, conn, force=args.force)
            total_ok += ok
            total_skipped += skipped
            total_failed += failed
            _out(f"[wechat] 完成：成功 {ok}，跳过 {skipped}，失败 {failed}")
            _out()
    finally:
        conn.close()

    _out(
        f"汇总：成功 {total_ok}，跳过 {total_skipped}，失败 {total_failed}"
    )
    if total_failed:
        _out("有账号失败；失败项已跳过，可稍后重跑（已成功的会自动跳过）。")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
