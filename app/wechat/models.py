"""微信读书协议层的数据模型。

内化自 wechrss 4.2.0（https://github.com/johamwon/wechrss），
Copyright (c) 2026 WeRSS contributors，MIT License。
修改说明与许可全文见项目根 THIRD-PARTY-NOTICES.md。
"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from typing import Any

# 当前可复现的 WeRead 墨水屏移动端画像；文章接口只依赖 vid + accessToken，
# 这个画像给二维码登录和 refreshToken 生命周期用。
PROFILE_NAME = "eink-2.1.2"
DEVICE_NAME = "BOOX"
DEVICE_TYPE = 3

MOBILE_BASE = "https://i.weread.qq.com"
MP_BASE = "https://mp.weixin.qq.com"
MOBILE_UA = (
    "WeRead/9.2.3 WRBrand/huawei Dalvik/2.1.0 "
    "(Linux; U; Android 12; BRA-AL00 Build/W528JS)"
)
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0 Safari/537.36"
)


@dataclass
class Article:
    """一篇文章的元数据（抓取结果，不含正文）。"""

    review_id: str
    book_id: str
    title: str
    summary: str = ""
    cover_url: str = ""
    url: str = ""
    publish_at: int = 0
    original_id: str = ""
    raw: dict[str, Any] | None = None


@dataclass
class WeReadCredentials:
    vid: str
    accessToken: str
    refreshToken: str = ""
    deviceId: str = ""
    deviceName: str = DEVICE_NAME
    profile: str = PROFILE_NAME
    skey: str = ""
    wxAccessToken: str = ""
    guestToken: str = ""
    syncKey: int = 0
    name: str = ""
    updatedAt: int = 0

    def as_json(self) -> dict[str, Any]:
        data = asdict(self)
        data["updatedAt"] = int(self.updatedAt or time.time())
        return data

    @classmethod
    def from_mapping(cls, data: dict[str, Any]) -> "WeReadCredentials":
        return cls(
            vid=str(data.get("vid") or "").strip(),
            accessToken=str(
                data.get("accessToken") or data.get("access_token") or ""
            ).strip(),
            refreshToken=str(
                data.get("refreshToken") or data.get("refresh_token") or ""
            ).strip(),
            deviceId=str(
                data.get("deviceId") or data.get("device_id") or ""
            ).strip(),
            deviceName=str(
                data.get("deviceName") or data.get("device_name") or DEVICE_NAME
            ).strip()
            or DEVICE_NAME,
            profile=str(data.get("profile") or PROFILE_NAME).strip()
            or PROFILE_NAME,
            skey=str(data.get("skey") or "").strip(),
            wxAccessToken=str(
                data.get("wxAccessToken") or data.get("wx_access_token") or ""
            ).strip(),
            guestToken=str(
                data.get("guestToken") or data.get("guest_token") or ""
            ).strip(),
            syncKey=int(data.get("syncKey") or data.get("sync_key") or 0),
            name=str(data.get("name") or "").strip(),
            updatedAt=int(data.get("updatedAt") or data.get("updated_at") or 0),
        )

    def validate_basic(self) -> None:
        if not self.vid.isdigit():
            raise ValueError("登录结果中的 VID 无效")
        if not self.accessToken:
            raise ValueError("登录结果缺少 accessToken")

    @property
    def can_refresh(self) -> bool:
        return bool(self.refreshToken and self.deviceId)


@dataclass
class QRRequest:
    uuid: str
    confirm_url: str
    qr_data_uri: str


@dataclass
class PollResult:
    status: str
    errcode: int
    wx_code: str = ""


@dataclass
class SessionInitResult:
    guest_token: str = ""
    sync_key: int = 0
    warnings: list[str] = field(default_factory=list)


@dataclass
class ArticleIdentity:
    article_url: str
    resolved_url: str
    biz: str
    bid: str
    book_id: str
    title: str = ""
    account_name: str = ""
    method: str = ""
