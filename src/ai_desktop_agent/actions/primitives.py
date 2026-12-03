"""アクションの基本データ型。

エージェントループと LLM がやりとりするアクション定義。
"""

from __future__ import annotations

import dataclasses
import math
import re
from enum import Enum

from ai_desktop_agent.validation import validate_text


class ActionType(Enum):
    """エージェントが実行可能な操作の種類。"""

    # マウス操作（直接座標指定）
    WORKSPACE_READ = "workspace_read"
    WORKSPACE_MOVE = "workspace_move"
    SOURCE_READ = "source_read"
    NOTE_SAVE = "note_save"
    NOTE_READ = "note_read"
    TABLE_TYPE = "table_type"
    TABLE_QUERY = "table_query"
    TABLE_FILL = "table_fill"
    WRITE_CELLS = "write_cells"
    CALC_WRITE = WRITE_CELLS  # Compatibility with callers using the old enum member.
    ELEMENT_CLICK = "element_click"
    FOCUS_WINDOW = "focus_window"
    MOUSE_MOVE = "mouse_move"
    LEFT_CLICK = "left_click"
    RIGHT_CLICK = "right_click"
    MIDDLE_CLICK = "middle_click"
    DOUBLE_CLICK = "double_click"
    DRAG = "drag"
    SCROLL = "scroll"

    # キーボード操作
    TYPE = "type"
    KEY_PRESS = "key_press"
    KEY_COMBO = "key_combo"
    KEY_HOLD = "key_hold"
    REQUEST_USER_INPUT = "request_user_input"

    # 制御
    WAIT = "wait"
    WAIT_FOR_STILL = "wait_for_still"
    # 注意: SCREENSHOT は毎ターン自動撮影されるため LLM には提示しない
    # （プロンプト・スキーマから除外済み）。enumと実行器は互換のため残す。
    SCREENSHOT = "screenshot"
    SUBTASK_COMPLETE = "subtask_complete"

    # ズームワークフロー（新設）
    REGION_SELECT = "region_select"  # 精密クリックの前に領域を拡大表示

    # VM操作（ユーザー許可制）
    VM_RESTART = "vm_restart"  # VM再起動（allow_vm_restart 時のみ実行）

    @classmethod
    def _missing_(cls, value):
        if value == "calc_write":  # Actions recorded before the capability was renamed.
            return cls.WRITE_CELLS
        return None


# 全アクション種別リスト（テスト用）
ALL_ACTION_TYPES = list(ActionType)


def allowed_params(action_type: ActionType) -> set[str]:
    """指定アクション種別で有効なパラメータ名の集合を返す。"""
    return set(_REQUIRED_PARAMS.get(action_type, set())) | set(
        _OPTIONAL_PARAMS.get(action_type, set())
    )


def required_params(action_type: ActionType) -> set[str]:
    """指定アクション種別の必須パラメータ名の集合を返す。"""
    return set(_REQUIRED_PARAMS.get(action_type, set()))


# クリック系アクション（座標必須）
CLICK_ACTIONS: frozenset[ActionType] = frozenset(
    {
        ActionType.LEFT_CLICK,
        ActionType.RIGHT_CLICK,
        ActionType.MIDDLE_CLICK,
        ActionType.DOUBLE_CLICK,
    }
)

CUA_ACTIONS = frozenset(
    {
        ActionType.ELEMENT_CLICK,
        ActionType.FOCUS_WINDOW,
        ActionType.WRITE_CELLS,
        ActionType.WORKSPACE_READ,
        ActionType.WORKSPACE_MOVE,
        ActionType.SOURCE_READ,
        ActionType.TABLE_TYPE,
        ActionType.TABLE_QUERY,
        ActionType.TABLE_FILL,
    }
)


def validate_cells(cells):
    if not isinstance(cells, list) or not 1 <= len(cells) <= 32:
        raise ValueError("一度に入力できるのは1〜32セルです")
    addresses = set()
    for cell in cells:
        if not isinstance(cell, dict) or cell.keys() != {"address", "value"}:
            raise ValueError("セルにはaddressとvalueを指定してください")
        address = cell["address"]
        match = isinstance(address, str) and re.fullmatch(r"([A-Z]{1,3})([1-9][0-9]{0,6})", address)
        if (
            not match
            or int(match[2]) > 1048576
            or (len(match[1]) == 3 and match[1] > "XFD")
            or address in addresses
        ):
            raise ValueError("セル番地が無効または重複しています")
        addresses.add(address)
        value = cell["value"]
        validate_text(value, "value")
        if len(value) > 256 or any(
            ord(c) < 32 or ord(c) == 127 or c in "\u0085\u2028\u2029" for c in value
        ):
            raise ValueError("セルの内容は制御文字を含まない256文字以内の1行で指定してください")


# 座標キー（絶対座標系）
_X_KEYS: frozenset[str] = frozenset({"x", "start_x", "end_x"})
_Y_KEYS: frozenset[str] = frozenset({"y", "start_y", "end_y"})

# アクション種別ごとの必須パラメータ
# クリック系は座標必須。空パラメータでの「現在位置クリック」は
# 誤クリックの温床になるため禁止する（#26 のスキーマと整合）。
_REQUIRED_PARAMS: dict[ActionType, set[str]] = {
    ActionType.ELEMENT_CLICK: {"ref"},
    ActionType.WORKSPACE_READ: {"ref", "items"},
    ActionType.WORKSPACE_MOVE: {"ref", "items"},
    ActionType.SOURCE_READ: {"ref", "source", "search", "offset"},
    ActionType.NOTE_SAVE: {"title", "text"},
    ActionType.NOTE_READ: {"title"},
    ActionType.TABLE_TYPE: {"ref", "sql", "separator"},
    ActionType.TABLE_QUERY: {"ref", "sql"},
    ActionType.TABLE_FILL: {"ref", "sql", "start", "formulas", "save"},
    ActionType.WRITE_CELLS: {"ref", "cells"},
    ActionType.FOCUS_WINDOW: {"ref"},
    ActionType.MOUSE_MOVE: {"x", "y"},
    ActionType.LEFT_CLICK: {"x", "y"},
    ActionType.RIGHT_CLICK: {"x", "y"},
    ActionType.MIDDLE_CLICK: {"x", "y"},
    ActionType.DOUBLE_CLICK: {"x", "y"},
    ActionType.DRAG: {"start_x", "start_y", "end_x", "end_y"},
    ActionType.SCROLL: {"direction", "amount"},
    ActionType.TYPE: {"text"},
    ActionType.REQUEST_USER_INPUT: {"reason"},
    ActionType.KEY_PRESS: {"key"},
    ActionType.KEY_COMBO: {"keys"},
    ActionType.KEY_HOLD: {"key", "duration_ms"},
    ActionType.WAIT: {"seconds"},
    ActionType.WAIT_FOR_STILL: {"timeout"},
    ActionType.SCREENSHOT: set(),
    ActionType.SUBTASK_COMPLETE: set(),
    ActionType.REGION_SELECT: {"x", "y", "width", "height"},
    ActionType.VM_RESTART: {"reason"},
}

# アクション種別ごとの任意パラメータ
_OPTIONAL_PARAMS: dict[ActionType, set[str]] = {
    ActionType.WRITE_CELLS: {"save"},
    ActionType.LEFT_CLICK: set(),
    ActionType.RIGHT_CLICK: set(),
    ActionType.MIDDLE_CLICK: set(),
    ActionType.DOUBLE_CLICK: set(),
    ActionType.MOUSE_MOVE: set(),
    ActionType.DRAG: set(),
    ActionType.SCROLL: set(),
    ActionType.TYPE: set(),
    ActionType.KEY_PRESS: set(),
    ActionType.KEY_COMBO: set(),
    ActionType.KEY_HOLD: set(),
    ActionType.WAIT: set(),
    ActionType.WAIT_FOR_STILL: set(),
    ActionType.SCREENSHOT: set(),
    ActionType.SUBTASK_COMPLETE: {"summary", "data_json"},
    ActionType.REGION_SELECT: set(),
}

# 日本語のアクション名（説明文自動生成用）
_ACTION_NAMES: dict[ActionType, str] = {
    ActionType.ELEMENT_CLICK: "要素をクリック",
    ActionType.WORKSPACE_READ: "指定フォルダーの文章を読む",
    ActionType.WORKSPACE_MOVE: "指定フォルダー内でファイルを移動",
    ActionType.SOURCE_READ: "取得した文章を読む",
    ActionType.NOTE_SAVE: "作業メモを保存",
    ActionType.NOTE_READ: "作業メモを読む",
    ActionType.TABLE_TYPE: "照会結果をテキスト入力",
    ActionType.TABLE_QUERY: "読み取った表を集計",
    ActionType.TABLE_FILL: "集計結果をシートに記入",
    ActionType.WRITE_CELLS: "セルに入力",
    ActionType.FOCUS_WINDOW: "ウィンドウ切替",
    ActionType.MOUSE_MOVE: "マウス移動",
    ActionType.LEFT_CLICK: "左クリック",
    ActionType.RIGHT_CLICK: "右クリック",
    ActionType.MIDDLE_CLICK: "中クリック",
    ActionType.DOUBLE_CLICK: "ダブルクリック",
    ActionType.DRAG: "ドラッグ",
    ActionType.SCROLL: "スクロール",
    ActionType.TYPE: "テキスト入力",
    ActionType.REQUEST_USER_INPUT: "手動入力",
    ActionType.KEY_PRESS: "キー押下",
    ActionType.KEY_COMBO: "キーコンボ",
    ActionType.KEY_HOLD: "キー長押し",
    ActionType.WAIT: "待機",
    ActionType.WAIT_FOR_STILL: "画面安定待機",
    ActionType.SCREENSHOT: "スクリーンショット",
    ActionType.SUBTASK_COMPLETE: "サブタスク完了",
    ActionType.REGION_SELECT: "領域拡大要求",
    ActionType.VM_RESTART: "VM再起動",
}


class WorkspaceBatchError(ValueError):
    """The proposed file batch was rejected before any operation was dispatched."""


@dataclasses.dataclass(frozen=True)
class Action:
    """単一の操作指示。"""

    action_type: ActionType
    params: dict | None = None
    description: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.action_type, ActionType):
            raise ValueError("アクション種別が不正です")
        if self.params is not None and not isinstance(self.params, dict):
            raise ValueError("アクションのパラメータはオブジェクトで指定してください")
        params = self.params if self.params is not None else {}

        # 必須パラメータ検証
        required = _REQUIRED_PARAMS.get(self.action_type, set())
        missing = required - set(params.keys())
        if missing:
            raise ValueError(
                f"必須パラメータが不足しています: {missing} (action_type={self.action_type.value})"
            )

        # 不明パラメータ検証
        optional = _OPTIONAL_PARAMS.get(self.action_type, set())
        allowed = required | optional
        unknown = set(params.keys()) - allowed
        if unknown:
            raise ValueError(
                f"不明なパラメータです: {unknown} (action_type={self.action_type.value})"
            )

        for name in _X_KEYS | _Y_KEYS | {"width", "height", "amount"}:
            if name in params and type(params[name]) is not int:
                raise ValueError(f"{name}は整数で指定してください")
        for name in ("width", "height", "amount"):
            if name in params and params[name] <= 0:
                raise ValueError(f"{name}は正の整数で指定してください")
        for name in ("seconds", "timeout", "duration_ms"):
            if name in params:
                value = params[name]
                try:
                    valid = type(value) in (int, float) and math.isfinite(value) and value >= 0
                except OverflowError:
                    valid = False
                if not valid:
                    raise ValueError(f"{name}は有限の0以上の数で指定してください")
        if "direction" in params and params["direction"] not in ("up", "down"):
            raise ValueError("スクロール方向はupかdownで指定してください")
        if self.action_type in (ActionType.WORKSPACE_READ, ActionType.WORKSPACE_MOVE):
            keys = (
                {"source"}
                if self.action_type == ActionType.WORKSPACE_READ
                else {"source", "target"}
            )
            items = params["items"]
            if (
                not isinstance(items, list)
                or not 1 <= len(items) <= 24
                or any(
                    not isinstance(item, dict)
                    or set(item) != keys
                    or any(
                        not isinstance(path, str)
                        or not 1 <= len(path) <= 500
                        or any(part in {"", ".", ".."} for part in path.split("/"))
                        for path in item.values()
                    )
                    for item in items
                )
                or len({item["source"] for item in items}) != len(items)
            ):
                raise WorkspaceBatchError(
                    "各組は1〜24件。sourceの重複を除き、一覧にある相対パスを指定してください。実行済みの移動は再送しないでください"
                )
        if self.action_type == ActionType.SOURCE_READ and (
            type(params["source"]) is not int
            or not 0 <= params["source"] <= 96
            or type(params["offset"]) is not int
            or not 0 <= params["offset"] <= 4000000
            or not isinstance(params["search"], str)
            or len(params["search"]) > 128
        ):
            raise ValueError("資料番号、検索語、offsetを確認してください")
        if self.action_type in (ActionType.NOTE_SAVE, ActionType.NOTE_READ) and (
            not isinstance(params["title"], str) or not 1 <= len(params["title"].strip()) <= 80
        ):
            raise ValueError("メモの名前は1〜80文字で指定してください")
        if self.action_type == ActionType.NOTE_SAVE and (
            not isinstance(params["text"], str) or not 1 <= len(params["text"].strip()) <= 3000
        ):
            raise ValueError("メモの本文は1〜3000文字で指定してください")
        if "ref" in params and (
            not isinstance(params["ref"], str) or not 0 < len(params["ref"]) <= 32
        ):
            raise ValueError("操作対象の参照が不正です")
        if self.action_type in (
            ActionType.TABLE_QUERY,
            ActionType.TABLE_FILL,
            ActionType.TABLE_TYPE,
        ) and (not isinstance(params["sql"], str) or not 1 <= len(params["sql"]) <= 6000):
            raise ValueError("SQLは6000文字までです")
        if self.action_type == ActionType.TABLE_TYPE and (
            not isinstance(params["separator"], str)
            or len(params["separator"]) > 16
            or any(ord(c) < 32 and c not in "\n\t" for c in params["separator"])
        ):
            raise ValueError("列の区切りが不正です")
        if self.action_type == ActionType.TABLE_FILL and (
            not isinstance(params["start"], str)
            or not isinstance(params["formulas"], list)
            or len(params["formulas"]) > 32
            or any(not isinstance(f, str) or len(f) > 256 for f in params["formulas"])
            or type(params["save"]) is not bool
        ):
            raise ValueError("表の入力指定が不正です")
        if self.action_type == ActionType.WRITE_CELLS:
            validate_cells(params["cells"])
            if type(params.get("save", False)) is not bool:
                raise ValueError("saveは真偽値で指定してください")
        for name in ("text", "key", "reason"):
            if name in params:
                validate_text(params[name], name)
                if name != "text" and not params[name].strip():
                    raise ValueError(f"{name}は文字列で指定してください")
        if "keys" in params and (
            not isinstance(params["keys"], list)
            or not params["keys"]
            or any(not isinstance(key, str) or not key.strip() for key in params["keys"])
        ):
            raise ValueError("keysは空でないキー名の配列で指定してください")
        for key in params.get("keys", []):
            validate_text(key, "keys")
        if self.action_type == ActionType.REQUEST_USER_INPUT and len(params["reason"]) > 1000:
            raise ValueError("手動入力の理由は1〜1000文字で指定してください")

        # 説明文の自動生成
        validate_text(self.description, "description")
        if not self.description:
            object.__setattr__(self, "description", _generate_description(self.action_type, params))


def _generate_description(action_type: ActionType, params: dict) -> str:
    """アクション種別とパラメータから人が読める説明文を生成する。"""
    name = _ACTION_NAMES.get(action_type, action_type.value)

    if action_type == ActionType.MOUSE_MOVE:
        return f"{name} ({params.get('x')}, {params.get('y')})"
    elif action_type in (
        ActionType.LEFT_CLICK,
        ActionType.RIGHT_CLICK,
        ActionType.MIDDLE_CLICK,
        ActionType.DOUBLE_CLICK,
    ):
        # 座標は必須（バリデーション済み）。欠落時はフォールバック表示。
        if "x" in params and "y" in params:
            return f"{name} ({params['x']}, {params['y']})"
        return f"{name}（座標不明）"
    elif action_type == ActionType.TYPE:
        text = str(params.get("text", ""))
        return f"{name}（{len(text)}文字）"
    elif action_type == ActionType.KEY_PRESS:
        return f"{name}: {params.get('key', '')}"
    elif action_type == ActionType.KEY_COMBO:
        keys = params.get("keys", [])
        return f"{name}: {'+'.join(keys)}"
    elif action_type == ActionType.DRAG:
        return (
            f"{name} "
            f"({params.get('start_x')},{params.get('start_y')})"
            f"→({params.get('end_x')},{params.get('end_y')})"
        )
    elif action_type == ActionType.REGION_SELECT:
        return (
            f"{name} "
            f"領域({params.get('x')},{params.get('y')}) "
            f"{params.get('width')}x{params.get('height')}"
        )
    elif action_type == ActionType.VM_RESTART:
        return f"{name}: {params.get('reason', '')}"
    else:
        return name
