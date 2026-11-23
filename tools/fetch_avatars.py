"""一次性抓取账号头像（抓完写进 DB，以后不再更新）。

## 两类账号

- **官网账号**（`channel="site"`）：用所属部门站点的 favicon。
  host 取自 `app/hdusite/sources.py` 的 `PUBLIC_SOURCES`。
  依次尝试 `https://<host>/favicon.ico`、`/favicon.png`、
  `/apple-touch-icon.png`；都 404 时再读首页的 `<link rel="icon">`
  （学校站点普遍把图标放在 `/_upload/tpl/.../favicon.ico`）。
  下载到 `data/avatars/site_<account_key>.<ext>`，并把
  `account.avatar_url` 写成 `/avatars/site_<account_key>.<ext>`。

- **微信账号**（`channel="wechat"`）：从**公众号文章页 HTML**里取头像。
  对每个账号取库里最新一篇 `url_status="ready"` 且有 `url` 的文章，
  用浏览器 UA + `Referer: https://mp.weixin.qq.com/` GET 页面，
  解析 `img.profile_avatar`、`img.round_head_img`、`#js_name` 附近、
  `rich_media_meta` 区域的头像 `<img>`（兼容 `data-src`）。
  下载到 `data/avatars/wechat_<account_key>.<ext>`，并把
  `account.avatar_url` 写成 `/avatars/wechat_<account_key>.<ext>`。

## 微信风控（重要）

2026-11 实测：对微信文章页发 GET 会被 302 到
`/mp/wappoc_appmsgcaptcha?...` 验证页（HTTP 200，约 18 KB 的 JS 验证壳，
没有 `js_content` / `profile_avatar`，正文里也不一定有「环境异常」文案）。
脚本把这种页面识别为 `blocked`：只请求一次、记一次、跳过，**不重试**，
也不会当文章解析、不换 UA 穷举、不用其他手段绕过验证。

等文章页恢复直接可访问后再显式运行：

      .venv\\Scripts\\python.exe tools\\fetch_avatars.py --wechat

`--site` 不依赖微信，随时可跑。

## 用法

    .venv\\Scripts\\python.exe tools\\fetch_avatars.py --site      # 只抓官网
    .venv\\Scripts\\python.exe tools\\fetch_avatars.py --wechat    # 只抓微信（文章页可访问时）
    .venv\\Scripts\\python.exe tools\\fetch_avatars.py --site --wechat
    .venv\\Scripts\\python.exe tools\\fetch_avatars.py --site --force  # 重抓

## 幂等

`avatar_url` 非空且对应本地文件存在时跳过（`--force` 覆盖）。
单个账号失败或被拦截只跳过该账号，不影响其余账号。
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from html import unescape
from pathlib import Path
from urllib.parse import urljoin, urlparse

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import requests
from bs4 import BeautifulSoup

from app.config import DEFAULT_CONFIG_PATH, load_config
from app.db import connect, set_account_meta
from app.hdusite.sources import PUBLIC_SOURCES
from app.wechat.models import BROWSER_UA

# favicon 很小；超过这个大小基本是错误页/压缩包，直接放弃
MAX_AVATAR_BYTES = 2 * 1024 * 1024
REQUEST_TIMEOUT = 15.0
# 微信文章页比 favicon 大，单独给 30 秒
WECHAT_PAGE_TIMEOUT = 30.0
AVATAR_DIR_NAME = "avatars"
AVATAR_URL_PREFIX = f"/{AVATAR_DIR_NAME}/"
WECHAT_REFERER = "https://mp.weixin.qq.com/"

# 微信文章页被风控拦截时的特征（验证页常见 HTTP 200，可能在 302 之后）。
# 命中任意一条就记为 blocked，不再解析、不重试。
WECHAT_BLOCK_MARKERS = (
    "环境异常",
    "完成验证",
    "wappoc_appmsgcaptcha",
    "访问过于频繁",
    "操作频繁",
)

# 头像候选区域：先看明确的头像 class，再看 `#js_name` 附近，
# 最后看 `rich_media_meta` 区域。
WECHAT_AVATAR_SELECTORS = (
    "img.profile_avatar",
    "img.round_head_img",
)
WECHAT_META_AVATAR_SELECTORS = (
    ".rich_media_meta_list img",
    ".rich_media_meta img",
)

_IMG_URL_ATTRS = ("src", "data-src", "data-original", "data-lazy-src")

_MAGIC_PREFIXES: tuple[tuple[bytes, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"\xff\xd8\xff", "jpg"),
    (b"GIF87a", "gif"),
    (b"GIF89a", "gif"),
    (b"\x00\x00\x01\x00", "ico"),
)


@dataclass(frozen=True)
class ArticlePage:
    """一次文章页 GET 的结果。

    `status`：
    - `ok`：页面含 `js_content`，可以解析头像；
    - `blocked`：验证页/非文章页，跳过且不重试；
    - `failed`：网络失败或非 200，跳过。
    """

    status: str
    html: str = ""
    detail: str = ""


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
    set_account_meta(conn, account_key, avatar_url=avatar_url)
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


def latest_ready_article_url(conn, account_key: str) -> str | None:
    """查该公众号最新一篇有 URL 且 `url_status='ready'` 的文章。"""

    row = conn.execute(
        "SELECT url FROM article "
        "WHERE account_key = ? AND url_status = 'ready' "
        "AND url IS NOT NULL AND url <> '' "
        "ORDER BY published_at DESC, article_key DESC LIMIT 1",
        (account_key,),
    ).fetchone()
    return str(row["url"]) if row else None


def _is_captcha_url(url: object) -> bool:
    """微信把文章页 302 到 `/mp/wappoc_appmsgcaptcha?...` 验证页。"""

    text = str(url or "").lower()
    return "wappoc_appmsgcaptcha" in text or "/mp/wappoc" in text


def fetch_article_page(session: requests.Session, url: str) -> ArticlePage:
    """GET 一篇文章页，并判断是不是风控验证页。

    只请求一次，不重试；验证页/没有 `js_content` 一律记 blocked。
    """

    try:
        response = session.get(
            url,
            timeout=WECHAT_PAGE_TIMEOUT,
            allow_redirects=True,
            headers={
                "User-Agent": BROWSER_UA,
                "Referer": WECHAT_REFERER,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "zh-CN,zh;q=0.9",
            },
        )
    except requests.RequestException as exc:
        return ArticlePage(
            "failed", detail=f"请求失败 {type(exc).__name__}: {exc}"
        )

    if response.status_code != 200:
        return ArticlePage("failed", detail=f"HTTP {response.status_code}")

    # 当前实测：文章页会 302 到 wappoc_appmsgcaptcha 验证页（HTTP 200，
    # 约 18 KB 的 JS 验证壳，正文里没有「环境异常」等中文文案）。
    # 所以先看最终 URL 和整条重定向链。
    hop_locations = [hop.headers.get("Location") for hop in response.history]
    if _is_captcha_url(response.url) or any(
        _is_captcha_url(location) for location in hop_locations
    ):
        return ArticlePage(
            "blocked", detail="重定向到 wappoc_appmsgcaptcha 验证页"
        )

    # 微信页面一般声明 utf-8；没有声明时 requests 可能按 latin-1 解码，
    # 那样中文验证文案会变成乱码，导致标记匹配不上。
    if not response.encoding or response.encoding.lower() == "iso-8859-1":
        response.encoding = response.apparent_encoding or "utf-8"
    html = response.text

    marker = next((item for item in WECHAT_BLOCK_MARKERS if item in html), None)
    if marker is not None:
        return ArticlePage("blocked", html=html, detail=f"命中验证标记「{marker}」")

    # 正常文章页一定有 <div id="js_content">；没有就按验证页/非文章页处理。
    if re.search(r"""id\s*=\s*["']js_content["']""", html) is None:
        return ArticlePage(
            "blocked", html=html, detail="页面没有 js_content（疑似验证页/非文章页）"
        )

    return ArticlePage("ok", html=html)


def _usable_image_url(value: object) -> str | None:
    """头像地址只要 http(s)/协议相对；data:、javascript: 一律不要。"""

    candidate = str(value or "").strip()
    if not candidate:
        return None
    if candidate.startswith(("//", "http://", "https://")):
        return candidate
    return None


def _absolute_image_url(page_url: str, value: object) -> str | None:
    candidate = _usable_image_url(value)
    if candidate is None:
        return None
    return urljoin(page_url, candidate)


def _node_image_url(node, page_url: str) -> str | None:
    """取 `<img>` 的地址，兼容 `data-src` 等懒加载属性。"""

    for attr in _IMG_URL_ATTRS:
        url = _absolute_image_url(page_url, node.get(attr))
        if url is not None:
            return url
    return None


def _near_js_name_avatar(soup: BeautifulSoup, page_url: str) -> str | None:
    """找 `#js_name` 附近（自己/父容器/rich_media_meta 区域）的头像。"""

    name = soup.select_one("#js_name")
    if name is None:
        return None

    if name.name == "img":
        url = _node_image_url(name, page_url)
        if url is not None:
            return url

    # 直接子节点里的 <img>（有些模板把头像塞在昵称 span 内）
    inner = name.find("img")
    if inner is not None:
        url = _node_image_url(inner, page_url)
        if url is not None:
            return url

    # 往上找最多两层（昵称容器 → rich_media_meta 区域），只在这个小区域里找，
    # 避免误把正文封面图当头像。
    container = name
    for _ in range(2):
        container = container.parent
        if container is None:
            break
        candidates = container.find_all("img")
        if not candidates:
            continue
        # 优先 class/id 里带 avatar/head 的图片，其次才取区域里第一张。
        for image in candidates:
            marker = " ".join(image.get("class") or []).lower() + " " + str(
                image.get("id") or ""
            ).lower()
            if any(word in marker for word in ("avatar", "head", "profile")):
                url = _node_image_url(image, page_url)
                if url is not None:
                    return url
        for image in candidates:
            url = _node_image_url(image, page_url)
            if url is not None:
                return url
    return None


def parse_article_avatar(html: str, page_url: str) -> tuple[str, str] | None:
    """从文章页 HTML 解析头像，返回 (url, 来源说明)。

    优先级：`img.profile_avatar` → `img.round_head_img` → `#js_name` 附近 →
    `rich_media_meta` 区域 → HTML 变量兜底。解析不到返回 None。
    """

    soup = BeautifulSoup(html, "html.parser")

    for selector in WECHAT_AVATAR_SELECTORS:
        for node in soup.select(selector):
            url = _node_image_url(node, page_url)
            if url is not None:
                return url, selector

    url = _near_js_name_avatar(soup, page_url)
    if url is not None:
        return url, "#js_name 附近"

    # `rich_media_meta` 区域（昵称/时间/公众号名那一行）里的头像。
    for selector in WECHAT_META_AVATAR_SELECTORS:
        for node in soup.select(selector):
            url = _node_image_url(node, page_url)
            if url is not None:
                return url, selector

    # 有些页面把头像 URL 放在 JS 变量里（如 round_head_img）。
    for pattern, source in (
        (r"""profile_avatar\s*=\s*["']([^"']+)""", "profile_avatar 变量"),
        (r"""round_head_img\s*=\s*["']([^"']+)""", "round_head_img 变量"),
    ):
        match = re.search(pattern, html)
        if match:
            url = _absolute_image_url(page_url, unescape(match.group(1)))
            if url is not None:
                return url, source
    return None


def fetch_wechat(config, conn, *, force: bool) -> tuple[int, int, int, int]:
    """抓微信账号头像（走文章页）。返回 (成功, 跳过, blocked, 失败)。

    每个账号最多请求一次文章页；验证页只记 blocked，不重试。
    """

    avatars_dir = Path(config.paths.data_dir) / AVATAR_DIR_NAME
    rows = conn.execute(
        "SELECT account_key, display_name, avatar_url FROM account "
        "WHERE channel = 'wechat' ORDER BY account_key"
    ).fetchall()
    if not rows:
        _out("[wechat] 库里没有 wechat 账号，跳过")
        return 0, 0, 0, 0

    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": BROWSER_UA,
            "Accept": "image/avif,image/webp,image/png,image/*,*/*;q=0.8",
            "Referer": WECHAT_REFERER,
        }
    )

    ok = skipped = blocked = failed = 0
    for row in rows:
        key = str(row["account_key"])
        old_url = row["avatar_url"]
        name = row["display_name"]
        _out(f"[wechat] {key}（{name}）")

        if is_already_done(avatars_dir, old_url, force=force):
            _out(f"    已有头像 {old_url}，跳过（--force 可重抓）")
            skipped += 1
            continue

        article_url = latest_ready_article_url(conn, key)
        if not article_url:
            _out("    库里没有 url_status='ready' 且有 URL 的文章，跳过")
            failed += 1
            continue

        _out(f"    文章页 {article_url}")
        page = fetch_article_page(session, article_url)
        if page.status == "blocked":
            _out(f"    被拦截（blocked）：{page.detail}；跳过，不重试")
            blocked += 1
            continue
        if page.status == "failed":
            _out(f"    文章页获取失败：{page.detail}；跳过该账号")
            failed += 1
            continue

        found = parse_article_avatar(page.html, article_url)
        if found is None:
            _out("    文章页可访问但没解析到头像（不扫正文图片），跳过")
            failed += 1
            continue

        avatar_source, field = found
        _out(f"    头像来源 {field}")
        downloaded = download_image(
            session, avatar_source, referer=WECHAT_REFERER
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

    return ok, skipped, blocked, failed


# ---------------------------------------------------------------- 入口


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="一次性抓取账号头像（官网 favicon / 微信公众号文章页头像）",
        epilog=(
            "微信头像依赖文章页可访问：文章页跳到「环境异常/完成验证/\n"
            "wappoc_appmsgcaptcha」验证页时，该账号本次记为 blocked 并跳过\n"
            "（不重试、不绕过验证），等风控恢复后重跑。\n"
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
        help=(
            "抓微信账号（需要文章页可直接访问；"
            "被「环境异常」验证页拦截时记为 blocked，不重试）"
        ),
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
            "微信头像需要文章页可访问，加 --wechat。"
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
        _out("[注意] --wechat 会请求微信文章页；遇到验证页只记 blocked，不重试。")
    _out()

    conn = connect(config.paths.db_file)
    try:
        total_ok = total_skipped = total_blocked = total_failed = 0

        if args.site:
            ok, skipped, failed = fetch_site(config, conn, force=args.force)
            total_ok += ok
            total_skipped += skipped
            total_failed += failed
            _out(f"[site] 完成：成功 {ok}，跳过 {skipped}，失败 {failed}")
            _out()

        if args.wechat:
            ok, skipped, blocked, failed = fetch_wechat(
                config, conn, force=args.force
            )
            total_ok += ok
            total_skipped += skipped
            total_blocked += blocked
            total_failed += failed
            _out(
                f"[wechat] 完成：成功 {ok}，跳过 {skipped}，"
                f"blocked {blocked}，失败 {failed}"
            )
            _out()
    finally:
        conn.close()

    _out(
        f"汇总：成功 {total_ok}，跳过 {total_skipped}，"
        f"blocked {total_blocked}，失败 {total_failed}"
    )
    if total_failed or total_blocked:
        _out(
            "有账号本次未抓到头像（blocked/失败）；失败项已跳过，"
            "文章页恢复后重跑即可（已成功的会自动跳过）。"
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
