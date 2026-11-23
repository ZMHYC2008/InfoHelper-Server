"""natapp 状态行解析。

真实格式（2026-11-06 实测）：

```text
[2026-11-06 21:03:49][STAT]NATAPP status=online proto=http forwarding=http://be3cbad8.natappfree.cc local=127.0.0.1:80
```

设计原则：
- 只解析 `[STAT]NATAPP` 行，其他日志返回 None；
- 按 `key=value` 拆分，支持引号里的空格和 `\\n` 之类的转义；
- `forwarding` 统一成 `scheme://host[:port]`，去掉尾部斜杠和默认端口；
- 解析失败抛 NatappParseError，由 supervisor 记录，不静默吞掉。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

STATUS_PREFIX = re.compile(r"^\[(?P<time>[^\]]+)\]\[STAT\]NATAPP\s+(?P<rest>.*)$")

_ESCAPES = {
    "n": "\n",
    "t": "\t",
    "r": "\r",
    '"': '"',
    "\\": "\\",
}


class NatappParseError(Exception):
    """状态行格式不对，或 forwarding 无法规范化。"""


@dataclass(frozen=True)
class NatappStatus:
    time: str
    status: str
    forwarding: str | None
    local: str | None
    values: dict[str, str]

    @property
    def is_online(self) -> bool:
        return self.status == "online" and self.forwarding is not None


def decode_line(raw: bytes | str) -> str:
    """把 natapp 的一行输出转成 str。

    natapp 的普通日志是 GBK；状态行是 ASCII，用 GBK 解码不会影响解析。
    """

    if isinstance(raw, str):
        return raw.rstrip("\r\n")
    return raw.decode("gbk", errors="replace").rstrip("\r\n")


def _split_pairs(text: str) -> dict[str, str]:
    """拆分 key=value；值可以用双引号包起来，支持反斜杠转义。"""

    pairs: dict[str, str] = {}
    i = 0
    n = len(text)

    while i < n:
        while i < n and text[i].isspace():
            i += 1
        if i >= n:
            break

        eq = text.find("=", i)
        if eq == -1:
            break

        key = text[i:eq].strip()
        i = eq + 1

        if i < n and text[i] == '"':
            i += 1
            chars: list[str] = []
            while i < n:
                ch = text[i]
                if ch == "\\" and i + 1 < n:
                    nxt = text[i + 1]
                    chars.append(_ESCAPES.get(nxt, nxt))
                    i += 2
                    continue
                if ch == '"':
                    i += 1
                    break
                chars.append(ch)
                i += 1
            value = "".join(chars)
        else:
            start = i
            while i < n and not text[i].isspace():
                i += 1
            value = text[start:i]

        if key:
            pairs[key] = value

    return pairs


def normalize_forwarding(value: str) -> str:
    """把 forwarding 规范成可用的 base URL。

    可能的形式：
    - http://xxxx.natappfree.cc
    - xxxx.natappfree.cc
    - xxxx.natappfree.cc:8080
    - https://xxxx.natappfree.cc/
    """

    value = value.strip()
    if not value:
        raise NatappParseError("forwarding 为空")

    if value.startswith("//"):
        value = "http:" + value
    elif "://" not in value:
        # natapp 的 Web 隧道实际给的就是 http
        value = "http://" + value

    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError as exc:
        raise NatappParseError(f"forwarding 端口不合法：{value}") from exc

    if parts.scheme not in ("http", "https"):
        raise NatappParseError(f"不支持的转发协议：{parts.scheme}")
    if not parts.hostname:
        raise NatappParseError(f"forwarding 缺少主机名：{value}")

    host = parts.hostname
    if ":" in host and not host.startswith("["):
        # IPv6 地址在 URL 里要加方括号
        host = f"[{host}]"

    if port is None or (parts.scheme == "http" and port == 80) or (
        parts.scheme == "https" and port == 443
    ):
        netloc = host
    else:
        netloc = f"{host}:{port}"

    return urlunsplit((parts.scheme, netloc, "", "", ""))


def parse_status_line(line: str) -> NatappStatus | None:
    """解析一行。不是状态行返回 None；是状态行但格式坏了抛 NatappParseError。"""

    line = line.strip()
    match = STATUS_PREFIX.match(line)
    if not match:
        return None

    values = _split_pairs(match.group("rest"))
    status = values.get("status")
    if not status:
        return None

    forwarding: str | None = None
    if "forwarding" in values:
        forwarding = normalize_forwarding(values["forwarding"])

    return NatappStatus(
        time=match.group("time"),
        status=status,
        forwarding=forwarding,
        local=values.get("local"),
        values=values,
    )
