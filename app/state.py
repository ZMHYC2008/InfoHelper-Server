"""本地状态文件。

目前只做一件事：保存 service_id。

service_id 的作用：
- 客户端拿到地址后，会请求 /healthz，比较返回的 service_id 和 Gitee 文件里的是否一致；
- 免费 natapp 域名可能被回收给别的用户，靠它识别“这个地址后面还是不是我的服务”。

设计取舍：
- 首次运行生成，之后一直不变（不是每次启动都变），避免每次重启都往 Gitee 发一次提交。
- 文件损坏时直接报错，不悄悄重新生成——否则客户端会以为换了一个服务。
"""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path


class StateError(Exception):
    """状态文件损坏或不可用。"""


@dataclass
class State:
    service_id: str
    # 上次成功发布的明文内容，方便调试；没有发布过就是 None
    last_published: dict | None = None


def load_or_create_state(path: Path) -> State:
    """读取 state.json；不存在就生成一个新的 service_id 并落盘。"""

    if not path.exists():
        state = State(service_id=str(uuid.uuid4()))
        save_state(path, state)
        return state

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise StateError(
            f"无法读取状态文件 {path}：{exc}\n"
            f"请检查文件内容；如果确认不需要旧状态，可以删除它后重新启动。"
        ) from exc

    service_id = raw.get("service_id")
    if not isinstance(service_id, str) or not service_id:
        raise StateError(
            f"状态文件 {path} 缺少有效的 service_id。\n"
            f"请修复文件，或删除它后重新启动（会让客户端认为服务换了）。"
        )

    last_published = raw.get("last_published")
    if last_published is not None and not isinstance(last_published, dict):
        raise StateError(f"状态文件 {path} 的 last_published 格式不对")

    return State(service_id=service_id, last_published=last_published)


def save_state(path: Path, state: State) -> None:
    """原子写入：先写临时文件，再替换，避免中途断电留下半个文件。"""

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(path.name + ".tmp")
    payload = json.dumps(asdict(state), ensure_ascii=False, indent=2)
    tmp_path.write_text(payload, encoding="utf-8")
    os.replace(tmp_path, path)
