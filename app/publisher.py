"""把加密后的地址文件发布到本地文件或 Gitee。

发布器的职责很窄：
- 接收一段最终的 JSON 文本（已经是加密信封）；
- 尽量做到“内容没变就不重复提交”；
- 失败时抛 PublishError，由 supervisor 决定重试和日志。

Gitee contents API 和 GitHub 有一个关键区别：
- 新建文件用 POST；
- 更新已有文件用 PUT，并且必须带当前文件的 blob sha；
- 409 表示冲突，重新 GET 拿新 sha 再试一次。

发布频率很低（只在地址变化时），所以每次发布临时建一个 httpx.Client：
既省心，也避免把同一个 Client 跨线程使用。
"""

from __future__ import annotations

import base64
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Protocol
from urllib.parse import quote

import httpx

from app.config import GiteeConfig


class PublishError(Exception):
    """发布失败，可以重试或记录后等待下一轮。"""


class Publisher(Protocol):
    def publish(self, content: str, message: str) -> bool:
        """写入成功返回 True；内容相同、跳过返回 False。"""
        ...


class FilePublisher:
    """写到本地文件。没有 Gitee 凭据时用它做端到端测试。"""

    def __init__(self, path: Path):
        self.path = path

    def publish(self, content: str, message: str) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)

        if self.path.exists() and self.path.read_text(encoding="utf-8") == content:
            return False

        tmp_path = self.path.with_name(self.path.name + ".tmp")
        tmp_path.write_text(content, encoding="utf-8")
        os.replace(tmp_path, self.path)
        return True


class GiteePublisher:
    """通过 Gitee contents API 更新公告栏文件。"""

    def __init__(self, config: GiteeConfig, client: httpx.Client | None = None):
        self.config = config
        # 测试时可以注入 MockTransport 的 client；生产环境每次发布临时创建
        self._injected_client = client

    def close(self) -> None:
        # 发布时用的是临时 client；保留这个方法是为了调用方统一
        return None

    @contextmanager
    def _client(self) -> Iterator[httpx.Client]:
        if self._injected_client is not None:
            yield self._injected_client
        else:
            with httpx.Client(timeout=15.0) as client:
                yield client

    def _contents_url(self) -> str:
        path = quote(self.config.path, safe="/")
        return (
            f"{self.config.api_base}/repos/{self.config.owner}/"
            f"{self.config.repo}/contents/{path}"
        )

    def _get_remote(
        self, client: httpx.Client
    ) -> tuple[str | None, str | None]:
        """返回 (sha, 当前内容)；文件不存在返回 (None, None)。"""

        try:
            response = client.get(
                self._contents_url(),
                params={
                    "access_token": self.config.access_token,
                    "ref": self.config.branch,
                },
            )
        except httpx.HTTPError as exc:
            raise PublishError(f"Gitee GET 网络错误：{exc}") from exc

        if response.status_code == 404:
            return None, None
        if response.status_code != 200:
            raise PublishError(
                f"Gitee GET 失败：HTTP {response.status_code} {response.text[:200]}"
            )

        try:
            data = response.json()
        except ValueError as exc:
            raise PublishError("Gitee GET 返回的不是 JSON") from exc

        # Gitee 对“文件不存在”有时返回 200 + []，而不是 404。
        # 目录列表也是 list，这里统一当作“没有这个文件”。
        if isinstance(data, list):
            return None, None
        if not isinstance(data, dict):
            raise PublishError("Gitee GET 返回了意外的 JSON 结构")

        sha = data.get("sha")
        encoded = data.get("content")
        if not isinstance(sha, str) or not isinstance(encoded, str):
            raise PublishError("Gitee GET 返回缺少 sha/content")

        try:
            content = base64.b64decode(encoded).decode("utf-8")
        except Exception as exc:
            raise PublishError(f"Gitee 返回的文件内容无法解码：{exc}") from exc

        return sha, content

    def publish(self, content: str, message: str) -> bool:
        with self._client() as client:
            for attempt in range(2):
                sha, remote_content = self._get_remote(client)

                # JSON 的空白差异不算“内容变了”，避免无意义的提交
                if remote_content is not None and remote_content.strip() == content.strip():
                    return False

                payload = {
                    "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
                    "message": message,
                    "branch": self.config.branch,
                }
                params = {"access_token": self.config.access_token}

                try:
                    if sha:
                        # 文件已存在：PUT 更新，必须带当前 blob sha
                        payload["sha"] = sha
                        response = client.put(
                            self._contents_url(), params=params, json=payload
                        )
                    else:
                        # 文件不存在（尤其是空仓库）：POST 新建
                        response = client.post(
                            self._contents_url(), params=params, json=payload
                        )
                except httpx.HTTPError as exc:
                    raise PublishError(f"Gitee 写入网络错误：{exc}") from exc

                if response.status_code in (200, 201):
                    return True

                if response.status_code == 409 and attempt == 0:
                    # 别人刚改过文件：重新 GET 拿新 sha，再试一次
                    continue

                action = "PUT" if sha else "POST"
                raise PublishError(
                    f"Gitee {action} 失败：HTTP {response.status_code} "
                    f"{response.text[:300]}"
                )

        raise PublishError("Gitee 更新冲突，重试后仍失败")
