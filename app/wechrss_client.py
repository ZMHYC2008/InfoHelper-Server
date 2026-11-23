"""调用 wechrss 的 integration API（仅本机）。

为什么单独一个模块：
- 终端只访问我们的 `/v1/*`；wechrss 的接口细节不应该泄漏到路由层；
- 这里负责超时、token、错误归一化，路由/CLI 只做“业务错误 → HTTP 状态”的映射；
- 以后 wechrss 升级、端点改名，只改这一个文件。

integration API 的特点（见 `wechrss-main/integration_api.py`）：
- 只允许本机回环地址；
- 必须带 `X-Integration-Token`，token 在 `config.toml [wechrss]`；
- 添加公众号是幂等的：已存在返回 200 + `status="exists"`，新加返回 201 + `status="added"`；
- 链接解析失败 / 账号被风控时，返回的 JSON 里带 `error.code`。
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

import httpx

from app.config import WechrssConfig


class WechrssIntegrationError(Exception):
    """wechrss 不可用，或它返回了业务错误。

    status 是 wechrss 返回的 HTTP 状态；code/message 来自它的错误 JSON。
    连不上时用 status=503、code="wechrss_unavailable"。
    """

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class WechrssIntegration:
    """wechrss integration API 的最小客户端。

    没有用全局连接池：调用频率很低（加号/状态/手动同步），
    每次新建连接更简单，也不会因为 wechrss 重启而持有坏连接。
    """

    def __init__(
        self,
        config: WechrssConfig,
        *,
        timeout: float = 30.0,
        client: httpx.Client | None = None,
    ):
        self.config = config
        self.timeout = timeout
        # 测试时可以注入一个假的 httpx.Client
        self._client = client

    @property
    def base_url(self) -> str:
        return f"http://{self.config.host}:{self.config.port}"

    @property
    def url(self) -> str:
        return self.base_url + "/api/integration/accounts"

    @staticmethod
    def _account_path(book_id: str) -> str:
        # book_id 是 ASCII，但显式编码可以避免未来出现特殊字符
        return "/api/integration/accounts/" + quote(book_id.strip(), safe="")

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """发一个 integration 请求，成功返回 JSON，失败抛 WechrssIntegrationError。"""

        headers = {"X-Integration-Token": self.config.integration_token}
        kwargs: dict[str, Any] = {"headers": headers}
        if json_body is not None:
            kwargs["json"] = json_body
        if params:
            kwargs["params"] = params

        owns_client = self._client is None
        client = self._client or httpx.Client(timeout=self.timeout)

        try:
            try:
                response = client.request(
                    method, self.base_url + path, **kwargs
                )
            except httpx.HTTPError as exc:
                # 连接被拒、超时、DNS 等：wechrss 可能正在重启
                raise WechrssIntegrationError(
                    503, "wechrss_unavailable", f"无法连接 wechrss：{exc}"
                ) from exc

            try:
                data = response.json()
            except ValueError as exc:
                raise WechrssIntegrationError(
                    502, "wechrss_bad_response", "wechrss 返回的不是 JSON"
                ) from exc

            if not isinstance(data, dict):
                raise WechrssIntegrationError(
                    502, "wechrss_bad_response", "wechrss 返回的 JSON 不是对象"
                )

            if response.status_code >= 400 or data.get("ok") is not True:
                error = data.get("error")
                if not isinstance(error, dict):
                    error = {}
                code = str(error.get("code") or "wechrss_error")
                message = str(
                    error.get("message")
                    or f"wechrss 返回 HTTP {response.status_code}"
                )
                raise WechrssIntegrationError(
                    response.status_code, code, message
                )

            return data
        finally:
            if owns_client:
                client.close()

    # ---------- 账号 ----------

    def list_accounts(self) -> dict[str, Any]:
        return self._request("GET", "/api/integration/accounts")

    def add_account(
        self,
        *,
        link: str | None = None,
        book_id: str | None = None,
        name: str | None = None,
    ) -> dict[str, Any]:
        """调用 wechrss 添加公众号，成功时返回它的原始 JSON。

        参数至少给 link 或 book_id 之一；两个都给时 wechrss 优先用 link。
        """

        payload: dict[str, str] = {}
        if link:
            payload["link"] = link
        if book_id:
            payload["book_id"] = book_id
        if name:
            payload["name"] = name

        return self._request("POST", "/api/integration/accounts", json_body=payload)

    def get_account(self, book_id: str) -> dict[str, Any]:
        return self._request("GET", self._account_path(book_id))

    def sync_account(self, book_id: str) -> dict[str, Any]:
        """手动触发一次同步（复用 wechrss 自己的队列）。"""

        return self._request(
            "POST", self._account_path(book_id) + "/sync"
        )

    def update_account(
        self,
        book_id: str,
        *,
        name: str | None = None,
        sync_interval_minutes: int | None = None,
        enabled: bool | None = None,
    ) -> dict[str, Any]:
        """修改名称/同步间隔/启用状态；只传需要改的字段。"""

        payload: dict[str, Any] = {}
        if name is not None:
            payload["name"] = name
        if sync_interval_minutes is not None:
            payload["sync_interval_minutes"] = sync_interval_minutes
        if enabled is not None:
            payload["enabled"] = enabled
        return self._request(
            "PATCH", self._account_path(book_id), json_body=payload
        )

    def delete_account(
        self,
        book_id: str,
        *,
        delete_articles: bool = False,
    ) -> dict[str, Any]:
        """删除公众号；integration API 要求 confirm=book_id。"""

        params = {"confirm": book_id}
        if delete_articles:
            params["delete_articles"] = "1"
        return self._request(
            "DELETE", self._account_path(book_id), params=params
        )

    # ---------- 状态 ----------

    def status(self) -> dict[str, Any]:
        return self._request("GET", "/api/integration/status")

    # ---------- 文章元数据 ----------

    def fetch_meta(self, review_ids: list[str]) -> dict[str, Any]:
        """读取少量文章的摘要/URL（wechrss 侧自带共享限速）。"""

        return self._request(
            "POST",
            "/api/integration/articles/meta",
            json_body={"review_ids": review_ids},
        )
