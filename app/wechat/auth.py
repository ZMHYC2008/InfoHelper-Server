"""微信读书登录：二维码、续期、凭证存储、登录状态机。

内化自 wechrss 4.2.0（https://github.com/johamwon/wechrss），
Copyright (c) 2026 WeRSS contributors，MIT License。
修改说明与许可全文见项目根 THIRD-PARTY-NOTICES.md。


从 wechrss `weread_auth.py` + `service.CredentialStore` 提炼：

- `WeReadAuthClient`：二维码登录、轮询、续期，纯 HTTP；
- `LoginManager`：内存状态机，二维码是 base64 data URI，可直接给前端/控制台；
- `CredentialStore`：`data/credentials.json`（0600），只读写文件，不碰 Flask/环境变量。

## 注意

登录过程状态只在内存：进程重启后需要重新扫码。
登录结果落 `credentials.json`，同步 worker 从文件读，所以两者可以分进程。
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any, Callable

import qrcode
import requests

from app.wechat.errors import (
    FetcherError,
    QRDeclinedError,
    QRExpiredError,
    RiskControlError,
    WeReadAuthError,
)
from app.wechat.models import (
    DEVICE_NAME,
    DEVICE_TYPE,
    PROFILE_NAME,
    PollResult,
    QRRequest,
    SessionInitResult,
    WeReadCredentials,
)

WEREAD_BASE = "https://i.weread.qq.com"
WX_APPID = "wxab9b71ad2b90ff34"
WX_SCOPE = "snsapi_userinfo,snsapi_timeline,snsapi_friend"

VERSION_HEADERS = {
    "baseapi": "30",
    "appver": "2.1.2.10245900",
    "basever": "2.1.2.10245900",
    "osver": "11",
    "channelId": "900",
    "User-Agent": (
        "WeRead/2.1.2 WRBrand/Onyx wr_eink Dalvik/2.1.0 "
        "(Linux; U; Android 11; BOOX Build/onyx)"
    ),
}


def _digits(length: int) -> str:
    return "".join(str(secrets.randbelow(10)) for _ in range(length))


def new_device_id() -> str:
    n = secrets.randbits(63)
    return "eink334691225" + str(n).zfill(19)


def new_install_id() -> str:
    return "eink31" + _digits(26)


def signature(timestamp_ms: int, device_id: str, random_value: int) -> str:
    raw = f"{timestamp_ms}{device_id}{random_value}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def qr_data_uri(text: str) -> str:
    qr = qrcode.QRCode(version=None, box_size=8, border=3)
    qr.add_data(text)
    qr.make(fit=True)
    image = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(
        buf.getvalue()
    ).decode("ascii")


class WeReadAuthClient:
    def __init__(
        self, *, timeout: float = 25.0, session: requests.Session | None = None
    ):
        self.timeout = float(timeout)
        self.session = session or requests.Session()

    @staticmethod
    def version_headers() -> dict[str, str]:
        return dict(VERSION_HEADERS)

    @staticmethod
    def auth_headers(credentials: WeReadCredentials) -> dict[str, str]:
        headers = dict(VERSION_HEADERS)
        headers.update(
            {"vid": credentials.vid, "accessToken": credentials.accessToken}
        )
        return headers

    @staticmethod
    def _payload_error(payload: dict[str, Any]) -> tuple[int, str]:
        code = payload.get("errcode", payload.get("errCode", 0))
        try:
            code = int(code or 0)
        except (TypeError, ValueError):
            code = 0
        msg = str(payload.get("errmsg") or payload.get("errMsg") or "")
        return code, msg

    def _json_response(
        self, response: requests.Response, label: str
    ) -> dict[str, Any]:
        try:
            payload = response.json()
        except ValueError as exc:
            raise WeReadAuthError(f"{label} 返回非 JSON 数据") from exc
        if not isinstance(payload, dict):
            raise WeReadAuthError(f"{label} 返回格式异常")
        return payload

    def request_qr(self) -> QRRequest:
        ticket_response = self.session.get(
            f"{WEREAD_BASE}/wxticket",
            params={"nonceStr": "weread"},
            headers=VERSION_HEADERS,
            timeout=self.timeout,
        )
        ticket_response.raise_for_status()
        ticket = self._json_response(ticket_response, "微信读书二维码 ticket")
        sig = ticket.get("signature")
        timestamp = ticket.get("timeStamp")
        if not isinstance(sig, str) or not sig or timestamp is None:
            code, msg = self._payload_error(ticket)
            raise WeReadAuthError(
                f"微信读书二维码 ticket 获取失败: {code or ''} {msg}".strip()
            )

        qr_response = self.session.get(
            "https://open.weixin.qq.com/connect/sdk/qrconnect",
            params={
                "appid": WX_APPID,
                "noncestr": "weread",
                "timestamp": str(timestamp),
                "scope": WX_SCOPE,
                "signature": sig,
            },
            headers={"User-Agent": VERSION_HEADERS["User-Agent"]},
            timeout=self.timeout,
        )
        qr_response.raise_for_status()
        payload = self._json_response(qr_response, "微信二维码")
        try:
            errcode = int(payload.get("errcode", -1))
        except (TypeError, ValueError):
            errcode = -1
        uuid = payload.get("uuid")
        if errcode != 0 or not isinstance(uuid, str) or not uuid:
            raise WeReadAuthError(f"微信二维码生成失败: {errcode}")
        confirm_url = (
            f"https://open.weixin.qq.com/connect/confirm?uuid={uuid}"
        )
        return QRRequest(
            uuid=uuid, confirm_url=confirm_url, qr_data_uri=qr_data_uri(confirm_url)
        )

    def poll_qr_once(
        self, uuid: str, *, last: int | None = None, timeout: float | None = None
    ) -> PollResult:
        params: dict[str, Any] = {"f": "json", "uuid": uuid}
        if last is not None:
            params["last"] = str(last)
        try:
            response = self.session.get(
                "https://long.open.weixin.qq.com/connect/l/qrconnect",
                params=params,
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=timeout or min(self.timeout, 25.0),
            )
        except requests.RequestException as exc:
            raise FetcherError(f"微信扫码状态请求失败：{type(exc).__name__}") from exc
        response.raise_for_status()
        payload = self._json_response(response, "微信扫码状态")
        try:
            code = int(payload.get("wx_errcode", 0))
        except (TypeError, ValueError):
            code = 0
        wx_code = str(payload.get("wx_code") or "")
        if code == 405:
            if not wx_code:
                raise WeReadAuthError("扫码已确认，但微信没有返回登录 code")
            return PollResult("confirmed", code, wx_code)
        if code == 404:
            return PollResult("scanned", code)
        if code == 408:
            return PollResult("waiting", code)
        if code == 402:
            raise QRExpiredError("二维码已过期，请重新生成")
        if code == 403:
            raise QRDeclinedError("你在微信中取消了登录，请重新生成二维码")
        raise WeReadAuthError(f"未知扫码状态: {code}")

    def exchange_qr(
        self, wx_code: str, *, device_id: str | None = None
    ) -> WeReadCredentials:
        device_id = device_id or new_device_id()
        timestamp = int(time.time() * 1000)
        random_value = secrets.randbelow(1000)
        body = {
            "appFirstInstall": 1,
            "code": wx_code,
            "deviceId": device_id,
            "deviceName": DEVICE_NAME,
            "installId": new_install_id(),
            "isAutoLogout": 0,
            "isFromQrcode": 1,
            "random": random_value,
            "signature": signature(timestamp, device_id, random_value),
            "timestamp": timestamp,
            "trackId": "",
            "deviceType": DEVICE_TYPE,
        }
        headers = dict(VERSION_HEADERS)
        headers["Content-Type"] = "application/json; charset=UTF-8"
        try:
            response = self.session.post(
                f"{WEREAD_BASE}/login",
                headers=headers,
                data=json.dumps(
                    body, separators=(",", ":"), ensure_ascii=False
                ).encode("utf-8"),
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise FetcherError(f"微信扫码登录请求失败：{type(exc).__name__}") from exc
        payload = self._json_response(response, "微信读书扫码登录")
        code, msg = self._payload_error(payload)
        access_token = str(payload.get("accessToken") or "")
        refresh_token = str(payload.get("refreshToken") or "")
        if not response.ok or not access_token or not refresh_token:
            raise WeReadAuthError(
                f"微信读书登录失败: {code or response.status_code} {msg}".strip()
            )
        user = payload.get("user") if isinstance(payload.get("user"), dict) else {}
        credentials = WeReadCredentials(
            vid=str(payload.get("vid") or ""),
            accessToken=access_token,
            refreshToken=refresh_token,
            deviceId=device_id,
            deviceName=DEVICE_NAME,
            profile=PROFILE_NAME,
            skey=str(payload.get("skey") or ""),
            wxAccessToken=str(payload.get("wxAccessToken") or ""),
            name=str(user.get("name") or ""),
            updatedAt=int(time.time()),
        )
        try:
            credentials.validate_basic()
        except ValueError as exc:
            raise WeReadAuthError(str(exc)) from exc
        return credentials

    def refresh(self, credentials: WeReadCredentials) -> WeReadCredentials:
        if not credentials.can_refresh:
            raise WeReadAuthError(
                "当前凭证没有 refreshToken/deviceId，无法自动续期，请重新扫码"
            )
        if not credentials.profile.startswith("eink"):
            raise WeReadAuthError("当前会话设备画像不支持续期，请重新扫码")
        timestamp = int(time.time() * 1000)
        random_value = secrets.randbelow(1000) + 1
        body = {
            "deviceId": credentials.deviceId,
            "deviceName": credentials.deviceName or DEVICE_NAME,
            "inBackground": 0,
            "kickType": 1,
            "random": random_value,
            "refCgi": "",
            "refreshToken": credentials.refreshToken,
            "signature": signature(
                timestamp, credentials.deviceId, random_value
            ),
            "timestamp": timestamp,
            "trackId": "",
            "deviceType": DEVICE_TYPE,
        }
        headers = dict(VERSION_HEADERS)
        headers["Content-Type"] = "application/json; charset=UTF-8"
        try:
            response = self.session.post(
                f"{WEREAD_BASE}/login",
                headers=headers,
                data=json.dumps(
                    body, separators=(",", ":"), ensure_ascii=False
                ).encode("utf-8"),
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise FetcherError(f"微信读书续期请求失败：{type(exc).__name__}") from exc
        if response.status_code == 429:
            raise RiskControlError("微信读书续期 HTTP 429：请求过于频繁")
        payload = self._json_response(response, "微信读书凭证续期")
        code, msg = self._payload_error(payload)
        if code in {-2041, -2010}:
            raise RiskControlError(f"微信读书续期风控/限频错误 {code}：{msg}")
        access_token = str(payload.get("accessToken") or "")
        if not response.ok or not access_token:
            raise WeReadAuthError(
                f"凭证续期失败: {code or response.status_code} {msg}".strip()
            )
        new_vid = str(payload.get("vid") or credentials.vid)
        if new_vid != credentials.vid:
            raise WeReadAuthError("续期返回了不同账号的 VID，已拒绝覆盖本地凭证")
        user = payload.get("user") if isinstance(payload.get("user"), dict) else {}
        return WeReadCredentials(
            vid=credentials.vid,
            accessToken=access_token,
            refreshToken=str(
                payload.get("refreshToken") or credentials.refreshToken
            ),
            deviceId=credentials.deviceId,
            deviceName=credentials.deviceName or DEVICE_NAME,
            profile=credentials.profile or PROFILE_NAME,
            skey=str(payload.get("skey") or credentials.skey),
            wxAccessToken=str(
                payload.get("wxAccessToken") or credentials.wxAccessToken
            ),
            guestToken=credentials.guestToken,
            syncKey=credentials.syncKey,
            name=str(user.get("name") or credentials.name),
            updatedAt=int(time.time()),
        )

    def initialize_feature(
        self, credentials: WeReadCredentials
    ) -> SessionInitResult:
        """尽力初始化账号元信息；失败只记 warning，不阻断登录。"""

        result = SessionInitResult()
        try:
            response = self.session.get(
                f"{WEREAD_BASE}/feature",
                params={"synckey": max(int(credentials.syncKey or 0), 0)},
                headers=self.auth_headers(credentials),
                timeout=self.timeout,
            )
            response.raise_for_status()
            payload = self._json_response(response, "微信读书 feature")
            code, msg = self._payload_error(payload)
            if code:
                result.warnings.append(f"feature 初始化返回 {code}: {msg}")
                return result
            feature = (
                payload.get("feature")
                if isinstance(payload.get("feature"), dict)
                else {}
            )
            result.guest_token = str(feature.get("guest_token") or "")
            try:
                result.sync_key = int(payload.get("synckey") or 0)
            except (TypeError, ValueError):
                result.sync_key = 0
        except Exception as exc:  # noqa: BLE001
            result.warnings.append(f"feature 初始化失败: {exc}")
        return result


class LoginManager:
    """内存扫码登录状态机；二维码不落盘。"""

    ACTIVE = {"requesting", "waiting", "scanned", "exchanging", "initializing"}

    def __init__(
        self,
        auth_client: WeReadAuthClient,
        persist: Callable[[WeReadCredentials], None],
        *,
        deadline_seconds: int = 300,
    ):
        self.auth_client = auth_client
        self.persist = persist
        self.deadline_seconds = max(60, int(deadline_seconds))
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._thread: threading.Thread | None = None
        self._state: dict[str, Any] = self._blank_state()

    @staticmethod
    def _blank_state() -> dict[str, Any]:
        return {
            "status": "idle",
            "message": "",
            "qr": "",
            "confirmUrl": "",
            "startedAt": 0,
            "expiresAt": 0,
            "account": "",
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)

    def _update(self, **values: Any) -> None:
        with self._lock:
            self._state.update(values)

    def start(self) -> dict[str, Any]:
        with self._lock:
            if self._state.get("status") in self.ACTIVE:
                return dict(self._state)
            self._cancel = threading.Event()
            self._state = {
                "status": "requesting",
                "message": "正在生成微信登录二维码…",
                "qr": "",
                "confirmUrl": "",
                "startedAt": int(time.time()),
                "expiresAt": int(time.time()) + self.deadline_seconds,
                "account": "",
            }
        self._thread = threading.Thread(
            target=self._run, name="weread-qr-login", daemon=True
        )
        self._thread.start()
        return self.status()

    def cancel(self) -> None:
        self._cancel.set()
        if self.status().get("status") in self.ACTIVE:
            self._update(
                status="cancelled",
                message="扫码登录已取消",
                qr="",
                confirmUrl="",
            )

    def _run(self) -> None:
        try:
            qr = self.auth_client.request_qr()
            deadline = time.time() + self.deadline_seconds
            self._update(
                status="waiting",
                message="请使用微信扫码并在手机上确认登录",
                qr=qr.qr_data_uri,
                confirmUrl=qr.confirm_url,
                expiresAt=int(deadline),
            )
            last: int | None = None
            while not self._cancel.is_set():
                if time.time() >= deadline:
                    raise QRExpiredError("二维码登录超时，请重新生成")
                try:
                    poll = self.auth_client.poll_qr_once(
                        qr.uuid, last=last, timeout=20
                    )
                except (requests.Timeout, FetcherError):
                    # 轮询阶段的网络抖动（包括被包装成 FetcherError 的超时）
                    # 不应终止扫码流程，继续等到二维码期限。
                    continue
                last = poll.errcode
                if poll.status == "waiting":
                    continue
                if poll.status == "scanned":
                    self._update(
                        status="scanned", message="已扫码，请在微信中确认登录"
                    )
                    continue
                if poll.status == "confirmed":
                    self._update(
                        status="exchanging",
                        message="已确认，正在建立微信读书会话…",
                    )
                    credentials = self.auth_client.exchange_qr(poll.wx_code)
                    self._update(
                        status="initializing",
                        message="登录成功，正在初始化账号状态…",
                    )
                    init = self.auth_client.initialize_feature(credentials)
                    if init.guest_token:
                        credentials.guestToken = init.guest_token
                    if init.sync_key:
                        credentials.syncKey = init.sync_key
                    self.persist(credentials)
                    suffix = ""
                    if init.warnings:
                        suffix = "；" + "；".join(init.warnings[:2])
                    self._update(
                        status="success",
                        message=f"登录成功{suffix}",
                        qr="",
                        confirmUrl="",
                        account=credentials.name or credentials.vid,
                    )
                    return
            if self.status().get("status") in self.ACTIVE:
                self._update(
                    status="cancelled",
                    message="扫码登录已取消",
                    qr="",
                    confirmUrl="",
                )
        except QRExpiredError as exc:
            self._update(status="expired", message=str(exc), qr="", confirmUrl="")
        except QRDeclinedError as exc:
            self._update(
                status="declined", message=str(exc), qr="", confirmUrl=""
            )
        except Exception as exc:  # noqa: BLE001
            self._update(status="error", message=str(exc), qr="", confirmUrl="")


class CredentialStore:
    """`credentials.json` 读写（0600）；运行期缓存最新一份。"""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._runtime: WeReadCredentials | None = None

    def _file_data(self) -> dict[str, Any]:
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text("utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def get_record(self) -> WeReadCredentials:
        with self._lock:
            if self._runtime is not None:
                record = WeReadCredentials.from_mapping(self._runtime.as_json())
            else:
                record = WeReadCredentials.from_mapping(self._file_data())
        if not record.accessToken or not record.vid:
            raise FetcherError("尚未登录微信读书，请先扫码登录")
        try:
            record.validate_basic()
        except ValueError as exc:
            raise FetcherError(str(exc)) from exc
        return record

    def save_record(self, record: WeReadCredentials) -> None:
        try:
            record.validate_basic()
        except ValueError as exc:
            raise FetcherError(str(exc)) from exc
        record.updatedAt = int(time.time())
        payload = record.as_json()
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), "utf-8"
            )
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            tmp.replace(self.path)
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
            self._runtime = WeReadCredentials.from_mapping(payload)

    def clear(self) -> None:
        with self._lock:
            self._runtime = None
            if self.path.exists():
                self.path.unlink()

    def status(self) -> dict[str, Any]:
        with self._lock:
            if self._runtime is not None:
                record = self._runtime
                source = "runtime + credentials.json"
            else:
                record = WeReadCredentials.from_mapping(self._file_data())
                source = (
                    "credentials.json"
                    if record.accessToken and record.vid
                    else "none"
                )
        return {
            "configured": bool(record.accessToken and record.vid),
            "source": source,
            "vid": record.vid,
            "refreshable": bool(
                record.can_refresh and record.profile.startswith("eink")
            ),
            "profile": record.profile,
            "name": record.name,
            "updated_at": record.updatedAt,
        }


__all__ = [
    "CredentialStore",
    "LoginManager",
    "WeReadAuthClient",
    "qr_data_uri",
]
