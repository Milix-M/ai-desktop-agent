"""Validation for values that must remain safe to serialize into task history."""

from typing import Any


def validate_text(value: object, name: str) -> None:
    if not isinstance(value, str):
        raise ValueError(f"{name}は文字列で指定してください")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as error:
        raise ValueError(f"{name}に不正なUnicodeが含まれています") from error


def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("同じJSONキーが複数あります")
    return result
