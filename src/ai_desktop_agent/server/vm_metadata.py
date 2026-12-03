"""Read, validate and atomically update saved environment metadata."""

from __future__ import annotations

import json
import math
import time
from pathlib import Path

from ai_desktop_agent.server.persistence import (
    StorageError,
    atomic_json,
    metadata_lock,
    unique_json_object,
)
from ai_desktop_agent.server.workspaces import identifier
from ai_desktop_agent.validation import validate_text


class VmMetadata:
    def __init__(self, path: Path):
        self.path = path

    def load_all(self) -> dict:
        path = self.path
        try:
            states = json.loads(
                path.read_text(encoding="utf-8"), object_pairs_hook=unique_json_object
            )
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, RecursionError) as error:
            raise StorageError(
                f"VM情報を読み込めません: {path}。バックアップから復元してください"
            ) from error
        self.validate(states)
        return states

    def validate(self, states: dict) -> None:
        try:
            if not isinstance(states, dict):
                raise ValueError("環境情報はオブジェクトで指定してください")
            for vm_id, state in states.items():
                identifier(vm_id)
                if not isinstance(state, dict):
                    raise ValueError("環境ごとの情報はオブジェクトで指定してください")
                if "name" in state:
                    validate_text(state["name"], "環境名")
                    if len(state["name"]) > 128:
                        raise ValueError("環境名が長すぎます")
                for key in ("vnc_port", "ws_port", "adb_port"):
                    if key in state and (
                        type(state[key]) is not int or not 0 <= state[key] <= 65535
                    ):
                        raise ValueError("保存されたポートが不正です")
                if "updated_at" in state:
                    timestamp = state["updated_at"]
                    if (
                        type(timestamp) not in (int, float)
                        or not math.isfinite(timestamp)
                        or timestamp < 0
                    ):
                        raise ValueError("保存時刻が不正です")
                for key in ("isolated_network", "home_volume"):
                    if key in state:
                        validate_text(state[key], "保存先")
                        if not state[key]:
                            raise ValueError("保存先が空です")
        except (ValueError, TypeError, OverflowError) as error:
            raise StorageError(f"VM情報の形式が不正です: {self.path}") from error

    def get(self, vm_id: str) -> dict | None:
        return self.load_all().get(vm_id)

    def save(self, vm_id: str, info: dict, *, require_new: bool = False) -> None:
        path = self.path
        with metadata_lock(path):
            states = self.load_all()
            if require_new and vm_id in states:
                raise ValueError("同じIDの環境が既に存在します")
            states[vm_id] = {**states.get(vm_id, {}), **info, "updated_at": time.time()}
            self.validate(states)
            atomic_json(path, states)

    def remove(self, vm_id: str) -> None:
        path = self.path
        with metadata_lock(path):
            states = self.load_all()
            states.pop(vm_id, None)
            atomic_json(path, states)
