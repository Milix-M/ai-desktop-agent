"""Validate model responses and normalize action parameters."""

from __future__ import annotations

import json
import math
from typing import Any

from ai_desktop_agent.actions.keys import parse_shortcut
from ai_desktop_agent.actions.primitives import Action, ActionType
from ai_desktop_agent.agent.output import parse_task_output
from ai_desktop_agent.agent.state import ActionRecord
from ai_desktop_agent.validation import unique_object
from ai_desktop_agent.vm.screenshot import Screenshot


def boolean(data: dict, name: str) -> bool:
    value = data.get(name)
    if type(value) is not bool:
        raise ValueError(f"モデル応答の{name}は真偽値である必要があります")
    return value


def parse_action(data: dict) -> Action:
    if not isinstance(data, dict) or not isinstance(data.get("action_type"), str):
        raise ValueError("モデル応答に有効なaction_typeが必要です")
    action_type = ActionType(data["action_type"])
    action = Action(action_type, sanitize_params(action_type, data.get("params", {})))
    if action_type == ActionType.KEY_PRESS:
        key = action.params["key"]
        if "+" in key and key != "+":
            return Action(ActionType.KEY_COMBO, {"keys": parse_shortcut(key)})
    return action


def parse_json(text: str) -> dict[str, Any]:
    """LLM応答テキストからJSONオブジェクトを抽出してパースする。

    通常JSONモードでは説明文が混ざることがあるため、
    全体→コードフェンス→先頭{〜末尾}の順で試す。
    配列や文字列の内側からオブジェクトを取り出さない。
    重複キーと不正な数値も再試行可能なJSONDecodeErrorで拒否する。
    """
    stripped = text.strip()
    parse_error = json.JSONDecodeError("JSONオブジェクトを抽出できません", stripped, 0)

    candidates = [stripped]
    if "```json" in stripped:
        start = stripped.index("```json") + 7
        end = stripped.find("```", start)
        candidates.append(stripped[start : end if end != -1 else None].strip())
    elif "```" in stripped:
        start = stripped.index("```") + 3
        end = stripped.find("```", start)
        candidates.append(stripped[start : end if end != -1 else None].strip())
    # A quoted or array-wrapped response is data, not prose surrounding an object.
    openings = [stripped.find(marker) for marker in ("{", "[", '"')]
    start = min((index for index in openings if index != -1), default=-1)
    end = stripped.rfind("}")
    if start != -1 and stripped[start] == "{" and end > start:
        candidates.append(stripped[start : end + 1])

    def finite_float(value: str) -> float:
        number = float(value)
        if not math.isfinite(number):
            raise ValueError("モデル応答の数値は有限である必要があります")
        return number

    def reject_constant(value: str):
        raise ValueError("モデル応答にJSONで表現できない数値があります")

    for candidate in candidates:
        try:
            result = json.loads(
                candidate,
                parse_float=finite_float,
                parse_constant=reject_constant,
                object_pairs_hook=unique_object,
            )
        except json.JSONDecodeError as error:
            parse_error = error
            continue
        except ValueError as error:
            # Never rescue a semantically invalid response by dropping its context.
            raise json.JSONDecodeError(str(error), candidate, 0) from error
        if not isinstance(result, dict):
            raise json.JSONDecodeError("JSONオブジェクトではありません", candidate, 0)
        return result  # type: ignore[no-any-return]
    raise parse_error


def sanitize_params(action_type: ActionType, params: dict[str, Any]) -> dict[str, Any]:
    """LLMのゴミパラメータを除去する。

    structured output 非厳密なモデルが余計なキーを付けてくることがある。
    許可リストに無いキーは落とす。必須欠落は残し、後段の
    Action バリデーションに任せる。
    """
    from ai_desktop_agent.actions.primitives import allowed_params

    if not isinstance(params, dict):
        raise ValueError("モデル応答のparamsはオブジェクトである必要があります")
    if action_type == ActionType.SUBTASK_COMPLETE:
        output = parse_task_output(params.get("summary"), params.get("data_json"))
        if output is None:
            return {}
        return {
            "summary": output.summary,
            "data_json": (
                json.dumps(output.data, ensure_ascii=False, separators=(",", ":"))
                if output.data is not None
                else ""
            ),
        }
    allowed = allowed_params(action_type)
    return {k: v for k, v in params.items() if k in allowed}


def clamp_params(action: Action, screenshot: Screenshot) -> dict[str, Any]:
    """検証済みのアクションの座標を画面内にクランプする。

    範囲外座標は実行時にずれる原因になるため、ここで丸める。
    region_select の幅・高さは、画像の大きさを上限に最低16pxへ広げる。
    """
    clamped = dict(action.params or {})
    action_type = action.action_type
    w, h = screenshot.width, screenshot.height

    if action_type in (
        ActionType.MOUSE_MOVE,
        ActionType.LEFT_CLICK,
        ActionType.RIGHT_CLICK,
        ActionType.MIDDLE_CLICK,
        ActionType.DOUBLE_CLICK,
    ):
        clamped["x"] = max(0, min(clamped["x"], w - 1))
        clamped["y"] = max(0, min(clamped["y"], h - 1))
    elif action_type == ActionType.DRAG:
        for k in ("start_x", "end_x"):
            clamped[k] = max(0, min(clamped[k], w - 1))
        for k in ("start_y", "end_y"):
            clamped[k] = max(0, min(clamped[k], h - 1))
    elif action_type == ActionType.REGION_SELECT:
        clamped["x"] = max(0, min(clamped["x"], w - 1))
        clamped["y"] = max(0, min(clamped["y"], h - 1))
        clamped["width"] = min(w, max(16, clamped["width"]))
        clamped["height"] = min(h, max(16, clamped["height"]))
    return clamped


def format_action_history(history: list[ActionRecord]) -> str:
    """操作履歴をLLM向けテキストに整形。"""
    if not history:
        return "（履歴なし）"
    lines = []
    for i, record in enumerate(history, 1):
        status = "✓" if record.success else "✗"
        params = record.action.params
        if record.action.action_type == ActionType.TYPE and len(params["text"]) > 80:
            params = {"text": f"（{len(params['text'])}文字）"}
        if record.action.action_type == ActionType.WRITE_CELLS and record.success:
            params = {
                "照合済みセル": [cell["address"] for cell in params["cells"]],
                "保存要求送信済み": params.get("save", False),
            }
        if record.success and record.action.action_type in (
            ActionType.WORKSPACE_READ,
            ActionType.WORKSPACE_MOVE,
        ):
            params = {
                "件数": len(params["items"]),
                "結果": "取得済みの本文・ファイル一覧を参照",
            }
        lines.append(f"{i}. [{status}] {record.action.action_type.value} {params}")
        if record.error_message:
            lines.append(f"   エラー: {record.error_message}")
    return "\n".join(lines)
