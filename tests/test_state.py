"""状态文件测试：首次生成、重复读取、损坏保护、原子写入。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.state import State, StateError, load_or_create_state, save_state


def test_first_run_creates_service_id(tmp_path: Path) -> None:
    path = tmp_path / "data" / "state.json"

    state = load_or_create_state(path)

    assert path.exists()
    assert state.service_id
    assert json.loads(path.read_text(encoding="utf-8"))["service_id"] == state.service_id


def test_service_id_is_stable(tmp_path: Path) -> None:
    path = tmp_path / "state.json"

    first = load_or_create_state(path)
    second = load_or_create_state(path)

    assert second.service_id == first.service_id


def test_corrupted_file_raises(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text("{", encoding="utf-8")

    with pytest.raises(StateError):
        load_or_create_state(path)


def test_missing_service_id_raises(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text("{}", encoding="utf-8")

    with pytest.raises(StateError, match="service_id"):
        load_or_create_state(path)


def test_save_is_atomic_and_keeps_parent(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "state.json"

    save_state(path, State(service_id="abc", last_published={"api_base": "http://x"}))

    assert path.exists()
    assert not (tmp_path / "nested" / "state.json.tmp").exists()
    loaded = json.loads(path.read_text(encoding="utf-8"))
    assert loaded["service_id"] == "abc"
    assert loaded["last_published"]["api_base"] == "http://x"
