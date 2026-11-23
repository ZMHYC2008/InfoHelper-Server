"""natapp 状态行解析测试，包含 2026-11-06 实测的真实格式。"""

from __future__ import annotations

import pytest

from app.natapp_parser import (
    NatappParseError,
    decode_line,
    normalize_forwarding,
    parse_status_line,
)

ONLINE = (
    "[2026-11-06 21:03:49][STAT]NATAPP "
    "status=online proto=http forwarding=http://be3cbad8.natappfree.cc local=127.0.0.1:80"
)


def test_real_online_line() -> None:
    parsed = parse_status_line(ONLINE)

    assert parsed is not None
    assert parsed.time == "2026-11-06 21:03:49"
    assert parsed.status == "online"
    assert parsed.forwarding == "http://be3cbad8.natappfree.cc"
    assert parsed.local == "127.0.0.1:80"
    assert parsed.values["proto"] == "http"
    assert parsed.is_online is True


def test_reconnecting_line() -> None:
    parsed = parse_status_line(
        "[2026-11-06 20:48:45][STAT]NATAPP "
        "status=reconnecting reason=disconnected retry=30"
    )

    assert parsed is not None
    assert parsed.status == "reconnecting"
    assert parsed.forwarding is None
    assert parsed.is_online is False


def test_diag_quoted_message_with_spaces_and_newlines() -> None:
    parsed = parse_status_line(
        '[2026-11-06 20:46:01][STAT]NATAPP status=diag msg="line1\\nline2 with spaces"'
    )

    assert parsed is not None
    assert parsed.values["msg"] == "line1\nline2 with spaces"


def test_non_status_line_returns_none() -> None:
    assert parse_status_line("[2026-11-06 21:03:49][INFO]hello") is None
    assert parse_status_line("") is None
    assert parse_status_line("not a status line") is None


def test_decode_gbk_line() -> None:
    raw = "[2026-11-06 21:03:49][INFO]正在连接认证服务器".encode("gbk")

    assert "正在连接认证服务器" in decode_line(raw)


def test_normalize_forwarding() -> None:
    assert normalize_forwarding("http://abc.natappfree.cc") == "http://abc.natappfree.cc"
    assert normalize_forwarding("http://abc.natappfree.cc/") == "http://abc.natappfree.cc"
    assert normalize_forwarding("abc.natappfree.cc") == "http://abc.natappfree.cc"
    assert normalize_forwarding("abc.natappfree.cc:8080") == "http://abc.natappfree.cc:8080"
    assert normalize_forwarding("https://abc.natappfree.cc:443") == "https://abc.natappfree.cc"
    assert normalize_forwarding("http://abc.natappfree.cc:80") == "http://abc.natappfree.cc"


def test_normalize_forwarding_invalid() -> None:
    with pytest.raises(NatappParseError):
        normalize_forwarding("")
    with pytest.raises(NatappParseError):
        normalize_forwarding("ftp://abc.natappfree.cc")
    with pytest.raises(NatappParseError):
        normalize_forwarding("http://")
