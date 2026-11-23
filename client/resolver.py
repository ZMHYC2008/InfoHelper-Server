"""示例终端客户端：读 Gitee → 解密 → 校验 → 请求 → 失败回退。

真实终端是安卓 KMP 项目；这个 Python 版本用来验证协议、演示状态机。

注意：
- 这里为了本地调试，直接读服务端的 config.toml 来拿仓库地址、口令和 API key；
- 真正的安卓客户端应该把口令、API key、Gitee raw URL 硬编码在客户端里；
- Gitee raw 有 CDN 缓存，已实测：不带参数可能拿到旧内容，必须加 ?t=<毫秒>。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from app.config import PROJECT_ROOT, load_config
from app.crypto import SealError, unseal

DEFAULT_CACHE_PATH = PROJECT_ROOT / "client_cache.json"


class ClientError(Exception):
    """客户端无法解析地址或请求失败。"""


@dataclass
class Endpoint:
    api_base: str
    # 客户端硬编码的期望值，用来比对 /healthz
    service_id: str


def parse_document(document: dict[str, Any], expected_service_id: str) -> Endpoint:
    """校验解密后的公告栏内容。

    公告栏只放地址；service_id 由客户端硬编码，不从这里读。
    """

    api_base = document.get("api_base")
    if not isinstance(api_base, str) or not api_base.startswith(("http://", "https://")):
        raise ClientError("公告栏里的 api_base 不合法")

    return Endpoint(
        api_base=api_base.rstrip("/"),
        service_id=expected_service_id,
    )


class Client:
    def __init__(
        self,
        config: Any | None = None,
        http_client: httpx.Client | None = None,
        cache_path: Path = DEFAULT_CACHE_PATH,
    ):
        # 示例客户端复用服务端 config.toml；真实客户端应换成自己的常量
        self.config = config or load_config()
        self.expected_service_id = self.config.client.service_id
        self.http = http_client or httpx.Client(
            timeout=10.0, follow_redirects=True
        )
        self._owns_http = http_client is None
        self.cache_path = cache_path
        self.endpoint = self._load_cache()

    def close(self) -> None:
        if self._owns_http:
            self.http.close()

    # ---------- 缓存 ----------

    def _load_cache(self) -> Endpoint | None:
        if not self.cache_path.exists():
            return None
        try:
            data = json.loads(self.cache_path.read_text(encoding="utf-8"))
            return Endpoint(
                api_base=data["api_base"],
                service_id=self.expected_service_id,
            )
        except (OSError, ValueError, KeyError):
            # 缓存坏了就当作没有，重新读 Gitee
            return None

    def _save_cache(self, endpoint: Endpoint) -> None:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "api_base": endpoint.api_base,
            "service_id": endpoint.service_id,
        }
        self.cache_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    # ---------- 解析与校验 ----------

    def _gitee_raw_url(self) -> str:
        c = self.config.gitee
        return (
            f"https://gitee.com/{c.owner}/{c.repo}/raw/"
            f"{c.branch}/{c.path}"
        )

    def fetch_document(self) -> dict[str, Any]:
        url = self._gitee_raw_url()
        # 关键：绕开 Gitee raw 的 CDN 缓存
        cache_buster = int(time.time() * 1000)

        try:
            response = self.http.get(
                url,
                params={"t": cache_buster},
                headers={"Cache-Control": "no-cache"},
                follow_redirects=True,
            )
        except httpx.HTTPError as exc:
            raise ClientError(f"读取 Gitee 网络错误：{exc}") from exc

        if response.status_code != 200:
            raise ClientError(f"读取 Gitee 失败：HTTP {response.status_code}")

        try:
            envelope = response.json()
        except ValueError as exc:
            raise ClientError("Gitee 返回的不是 JSON") from exc

        try:
            return unseal(envelope, self.config.seal.passphrase)
        except SealError as exc:
            raise ClientError(f"解密公告栏失败：{exc}") from exc

    def verify(self, endpoint: Endpoint) -> bool:
        """请求 /healthz，确认地址后面的服务还是同一个。"""

        try:
            response = self.http.get(endpoint.api_base + "/healthz")
            if response.status_code != 200:
                return False
            data = response.json()
            return (
                data.get("ok") is True
                and data.get("service_id") == endpoint.service_id
            )
        except (httpx.HTTPError, ValueError):
            return False

    def resolve(self, force: bool = False) -> Endpoint:
        """有缓存且校验通过就直接用；否则读 Gitee 重新解析。"""

        if not force and self.endpoint is not None and self.verify(self.endpoint):
            return self.endpoint

        endpoint = parse_document(
            self.fetch_document(),
            self.expected_service_id,
        )
        if not self.verify(endpoint):
            raise ClientError("公告栏里的地址健康检查失败")

        self.endpoint = endpoint
        self._save_cache(endpoint)
        return endpoint

    # ---------- 请求 ----------

    def _get(
        self,
        endpoint: Endpoint,
        path: str,
        params: dict[str, Any] | None,
    ) -> httpx.Response:
        return self.http.get(
            endpoint.api_base + path,
            params=params,
            headers={"X-API-Key": self.config.client.api_key},
        )

    def request(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        retries: int = 2,
    ) -> httpx.Response:
        """先在同一地址重试，失败后再读 Gitee 换地址。"""

        endpoint = self.resolve()
        last_error: Exception | None = None

        for attempt in range(retries + 1):
            try:
                response = self._get(endpoint, path, params)
            except httpx.HTTPError as exc:
                last_error = exc
                if attempt < retries:
                    time.sleep(0.5 * (attempt + 1))
                    continue
                break

            if response.status_code in (401, 403):
                raise ClientError(f"API key 无效：HTTP {response.status_code}")
            if response.status_code == 429:
                retry_after = response.headers.get("Retry-After", "5")
                try:
                    wait = min(int(retry_after), 30)
                except ValueError:
                    wait = 5
                time.sleep(wait)
                continue
            return response

        # 同地址多次失败：重新读 Gitee，再试一次
        endpoint = self.resolve(force=True)
        try:
            return self._get(endpoint, path, params)
        except httpx.HTTPError as exc:
            raise ClientError(f"请求失败：{exc}") from exc


def main() -> None:
    client = Client()
    try:
        endpoint = client.resolve()
        print(f"api_base   = {endpoint.api_base}")
        print(f"service_id = {endpoint.service_id}")

        response = client.request("/healthz")
        print(f"/healthz   = HTTP {response.status_code}")
        print(response.text)
    except ClientError as exc:
        print(f"[客户端错误] {exc}")
        raise SystemExit(1)
    finally:
        client.close()


if __name__ == "__main__":
    main()
