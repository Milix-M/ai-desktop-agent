"""Track unsuccessful attempts to leave a view across intervening taps."""

import io
from collections import deque

from PIL import Image

from ai_desktop_agent.actions.primitives import Action, ActionType
from ai_desktop_agent.vm.screenshot import Screenshot


def is_back(action: Action) -> bool:
    key = (action.params or {}).get("key", "")
    return action.action_type == ActionType.KEY_PRESS and str(key).lower() in {
        "escape",
        "esc",
        "back",
        "browserback",
    }


def swipe_direction(action: Action) -> str | None:
    """Normalize drags and scrolls to the direction visible content moves."""
    params = action.params or {}
    if action.action_type == ActionType.SCROLL:
        return {"down": "上", "up": "下", "left": "右", "right": "左"}.get(params.get("direction"))
    if action.action_type != ActionType.DRAG:
        return None
    try:
        dx = float(params["end_x"]) - float(params["start_x"])
        dy = float(params["end_y"]) - float(params["start_y"])
    except (KeyError, TypeError, ValueError):
        return None
    if dx == dy == 0:
        return None
    if abs(dx) > abs(dy):
        return "右" if dx > 0 else "左"
    return "下" if dy > 0 else "上"


class NavigationGuard:
    def __init__(self) -> None:
        self.anchor: bytes | None = None
        self.scope: tuple[str, int, int] | None = None
        self.attempts: list[Action] = []
        self.rejections = 0
        self.swipes: deque[tuple[bytes, str]] = deque(maxlen=24)
        self.repeated_directions: set[str] = set()
        self.swipe_scope: tuple[str, int, int] | None = None

    @staticmethod
    def _thumbnail(screen: Screenshot) -> bytes | None:
        try:
            with Image.open(io.BytesIO(screen.content_bytes)) as img:
                return img.convert("RGB").resize((32, 32), Image.Resampling.BOX).tobytes()
        except (OSError, ValueError):
            return None

    def observe(self, subtask: str, screen: Screenshot) -> str:
        scope = (subtask, screen.width, screen.height)
        if scope != self.swipe_scope:
            self.swipes.clear()
            self.swipe_scope = scope
        self.repeated_directions.clear()
        if self.anchor is None and not self.swipes:
            return ""
        frame = self._thumbnail(screen)
        if frame is not None:
            seen = [
                direction
                for previous, direction in self.swipes
                if sum(abs(a - b) for a, b in zip(previous, frame, strict=True)) <= len(frame)
            ]
            self.repeated_directions = {
                direction for direction in seen if seen.count(direction) >= 2
            }
        revisit = ""
        if self.repeated_directions:
            revisit = (
                f"この表示位置から同じ方向（{'・'.join(sorted(self.repeated_directions))}）を"
                "既に2回探索しました。操作後の表示や件数と照合し、同じ範囲の再探索を避けてください。"
                "対象が消えただけなら達成は未確認です。"
            )
        if self.anchor is None:
            return revisit
        if (
            self.scope != (subtask, screen.width, screen.height)
            or frame is None
            or sum(abs(a - b) for a, b in zip(frame, self.anchor, strict=True)) > 3 * len(frame)
        ):
            self.anchor = None
            self.attempts.clear()
            self.rejections = 0
            return revisit
        if len(self.attempts) < 2:
            return revisit
        steps = []
        for action in self.attempts:
            params = action.params or {}
            direction = swipe_direction(action)
            if direction:
                steps.append(f"{direction}向きの画面移動")
                continue
            steps.append(
                "戻る" if is_back(action) else f"タップ({params.get('x')},{params.get('y')})"
            )
        return (
            f"操作後もほぼ同じ画面です。試行済み: {' → '.join(steps)}。"
            "同じ手段の位置や距離を変えるだけではなく、別の経路を選んでください。"
            "現在の画面内で進めなければ、アプリやOSのナビゲーションも含めて"
            "目的地に入る経路を考え直し、その最初の操作を画面から選んでください。"
        )

    def record(self, subtask: str, screen: Screenshot, action: Action) -> None:
        direction = swipe_direction(action)
        if direction:
            scope = (subtask, screen.width, screen.height)
            if scope != self.swipe_scope:
                self.swipes.clear()
                self.swipe_scope = scope
            frame = self._thumbnail(screen)
            if frame is not None:
                self.swipes.append((frame, direction))
        elif action.action_type not in (ActionType.WAIT, ActionType.WAIT_FOR_STILL):
            self.swipes.clear()
            self.repeated_directions.clear()
        navigation = is_back(action) or direction is not None
        if self.anchor is None and navigation:
            self.anchor = self._thumbnail(screen)
            self.scope = (subtask, screen.width, screen.height)
        if self.anchor is not None and (navigation or action.action_type == ActionType.LEFT_CLICK):
            self.attempts.append(action)

    @property
    def back_count(self) -> int:
        return sum(is_back(previous) for previous in self.attempts)

    def needs_zoom(self, action: Action) -> bool:
        return (
            action.action_type == ActionType.LEFT_CLICK
            and self.back_count >= 2
            and len(self.attempts) >= 3
        )

    def blocks(self, action: Action) -> bool:
        if is_back(action):
            return self.back_count >= 2
        direction = swipe_direction(action)
        if direction:
            return (
                direction in self.repeated_directions
                or sum(swipe_direction(previous) == direction for previous in self.attempts) >= 2
            )
        if not self.needs_zoom(action) or len(self.attempts) < 5:
            return False
        # A newly chosen visible control must remain reachable after failed dismissals.
        return any(
            previous.action_type == action.action_type and previous.params == action.params
            for previous in self.attempts
        )
