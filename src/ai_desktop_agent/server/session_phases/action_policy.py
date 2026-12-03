"""Action limits shared across execution and recovery."""

from __future__ import annotations

from ai_desktop_agent.actions.primitives import (
    CLICK_ACTIONS,
    ActionType,
)


def _image_hash(image_bytes: bytes) -> str:
    """画像のSHA256ハッシュを返す（変化検出用）。"""
    import hashlib

    return hashlib.sha256(image_bytes).hexdigest()


LOW_CONFIDENCE_THRESHOLD = 0.7  # これ未満のクリックは拡大へ回す
MAX_ACTIONS_PER_TASK = 200  # 1タスクの上限（トークン燃費対策）
NONVISUAL_ACTIONS = {
    ActionType.NOTE_SAVE,
    ActionType.NOTE_READ,
    ActionType.SOURCE_READ,
    ActionType.TABLE_QUERY,
    ActionType.WORKSPACE_READ,
    ActionType.WORKSPACE_MOVE,
    ActionType.SUBTASK_COMPLETE,
}
STUCK_WAIT_SECONDS = 2.0  # 足踏み検出時の待機秒数
SCREEN_CLICK_ACTIONS = CLICK_ACTIONS | {ActionType.ELEMENT_CLICK}
