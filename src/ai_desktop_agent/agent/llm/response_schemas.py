"""Structured output schemas for planning, actions, recovery and verification."""

from __future__ import annotations

_ACTION_TYPES = [
    "click_word",
    "mouse_move",
    "left_click",
    "right_click",
    "double_click",
    "drag",
    "scroll",
    "type",
    "request_user_input",
    "key_press",
    "repeat_navigation",
    "key_combo",
    "wait",
    "region_select",
    "vm_restart",
    "subtask_complete",
]

_SCHEMA_UNDERSTAND = {
    "name": "understand_instruction",
    "strict": True,
    "schema": {
        "type": "object",
        "properties": {
            "intent": {
                "type": "string",
                "enum": [
                    "open_application",
                    "close_application",
                    "web_browsing",
                    "text_editing",
                    "file_management",
                    "system_operation",
                    "spreadsheet_creation",
                    "unknown",
                ],
            },
            "target_application": {
                "anyOf": [{"type": "string"}, {"type": "null"}],
            },
            "constraints": {
                "type": "array",
                "items": {"type": "string"},
            },
            "reasoning": {"type": "string"},
        },
        "required": ["intent", "target_application", "constraints", "reasoning"],
        "additionalProperties": False,
    },
}

_SCHEMA_DECOMPOSE = {
    "name": "decompose_task",
    "strict": True,
    "schema": {
        "type": "object",
        "properties": {
            "subtasks": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "description": {"type": "string"},
                        "expected_outcome": {"type": "string"},
                    },
                    "required": ["id", "description", "expected_outcome"],
                    "additionalProperties": False,
                },
            },
            "reasoning": {"type": "string"},
        },
        "required": ["subtasks", "reasoning"],
        "additionalProperties": False,
    },
}

_SCHEMA_INITIAL = {
    "name": "initial_plan",
    "strict": True,
    "schema": {
        **_SCHEMA_UNDERSTAND["schema"],
        "properties": {
            **_SCHEMA_UNDERSTAND["schema"]["properties"],
            "subtasks": _SCHEMA_DECOMPOSE["schema"]["properties"]["subtasks"],
        },
        "required": [*_SCHEMA_UNDERSTAND["schema"]["required"], "subtasks"],
    },
}

_SCHEMA_VERIFY = {
    "name": "verify_result",
    "strict": True,
    "schema": {
        "type": "object",
        "properties": {
            "success": {"type": "boolean"},
            "exhausted": {"type": "boolean"},
            "reasoning": {"type": "string"},
            "evidence": {"type": "string"},
        },
        "required": ["success", "exhausted", "reasoning", "evidence"],
        "additionalProperties": False,
    },
}

_SCHEMA_RECOVER = {
    "name": "recover_from_error",
    "schema": {
        "type": "object",
        "properties": {
            "strategy": {
                "type": "string",
                "enum": ["wait_and_retry", "alternative_approach", "replan_subtask", "give_up"],
            },
            "actions": {
                "type": "array",
                "items": {
                    "anyOf": [
                        {
                            "type": "object",
                            "properties": {
                                "action_type": {"type": "string", "const": "left_click"},
                                "params": {
                                    "type": "object",
                                    "properties": {
                                        "x": {"type": "integer"},
                                        "y": {"type": "integer"},
                                    },
                                    "required": ["x", "y"],
                                    "additionalProperties": False,
                                },
                            },
                            "required": ["action_type", "params"],
                            "additionalProperties": False,
                        },
                        {
                            "type": "object",
                            "properties": {
                                "action_type": {"type": "string", "const": "right_click"},
                                "params": {
                                    "type": "object",
                                    "properties": {
                                        "x": {"type": "integer"},
                                        "y": {"type": "integer"},
                                    },
                                    "required": ["x", "y"],
                                    "additionalProperties": False,
                                },
                            },
                            "required": ["action_type", "params"],
                            "additionalProperties": False,
                        },
                        {
                            "type": "object",
                            "properties": {
                                "action_type": {"type": "string", "const": "double_click"},
                                "params": {
                                    "type": "object",
                                    "properties": {
                                        "x": {"type": "integer"},
                                        "y": {"type": "integer"},
                                    },
                                    "required": ["x", "y"],
                                    "additionalProperties": False,
                                },
                            },
                            "required": ["action_type", "params"],
                            "additionalProperties": False,
                        },
                        {
                            "type": "object",
                            "properties": {
                                "action_type": {"type": "string", "const": "mouse_move"},
                                "params": {
                                    "type": "object",
                                    "properties": {
                                        "x": {"type": "integer"},
                                        "y": {"type": "integer"},
                                    },
                                    "required": ["x", "y"],
                                    "additionalProperties": False,
                                },
                            },
                            "required": ["action_type", "params"],
                            "additionalProperties": False,
                        },
                        {
                            "type": "object",
                            "properties": {
                                "action_type": {"type": "string", "const": "drag"},
                                "params": {
                                    "type": "object",
                                    "properties": {
                                        "start_x": {"type": "integer"},
                                        "start_y": {"type": "integer"},
                                        "end_x": {"type": "integer"},
                                        "end_y": {"type": "integer"},
                                    },
                                    "required": ["start_x", "start_y", "end_x", "end_y"],
                                    "additionalProperties": False,
                                },
                            },
                            "required": ["action_type", "params"],
                            "additionalProperties": False,
                        },
                        {
                            "type": "object",
                            "properties": {
                                "action_type": {"type": "string", "const": "scroll"},
                                "params": {
                                    "type": "object",
                                    "properties": {
                                        "direction": {"type": "string", "enum": ["up", "down"]},
                                        "amount": {"type": "integer"},
                                    },
                                    "required": ["direction", "amount"],
                                    "additionalProperties": False,
                                },
                            },
                            "required": ["action_type", "params"],
                            "additionalProperties": False,
                        },
                        {
                            "type": "object",
                            "properties": {
                                "action_type": {"type": "string", "const": "type"},
                                "params": {
                                    "type": "object",
                                    "properties": {"text": {"type": "string"}},
                                    "required": ["text"],
                                    "additionalProperties": False,
                                },
                            },
                            "required": ["action_type", "params"],
                            "additionalProperties": False,
                        },
                        {
                            "type": "object",
                            "properties": {
                                "action_type": {"type": "string", "const": "key_press"},
                                "params": {
                                    "type": "object",
                                    "properties": {"key": {"type": "string"}},
                                    "required": ["key"],
                                    "additionalProperties": False,
                                },
                            },
                            "required": ["action_type", "params"],
                            "additionalProperties": False,
                        },
                        {
                            "type": "object",
                            "properties": {
                                "action_type": {"type": "string", "const": "key_combo"},
                                "params": {
                                    "type": "object",
                                    "properties": {
                                        "keys": {"type": "array", "items": {"type": "string"}}
                                    },
                                    "required": ["keys"],
                                    "additionalProperties": False,
                                },
                            },
                            "required": ["action_type", "params"],
                            "additionalProperties": False,
                        },
                        {
                            "type": "object",
                            "properties": {
                                "action_type": {"type": "string", "const": "wait"},
                                "params": {
                                    "type": "object",
                                    "properties": {"seconds": {"type": "number"}},
                                    "required": ["seconds"],
                                    "additionalProperties": False,
                                },
                            },
                            "required": ["action_type", "params"],
                            "additionalProperties": False,
                        },
                        {
                            "type": "object",
                            "properties": {
                                "action_type": {"type": "string", "const": "region_select"},
                                "params": {
                                    "type": "object",
                                    "properties": {
                                        "x": {"type": "integer"},
                                        "y": {"type": "integer"},
                                        "width": {"type": "integer"},
                                        "height": {"type": "integer"},
                                    },
                                    "required": ["x", "y", "width", "height"],
                                    "additionalProperties": False,
                                },
                            },
                            "required": ["action_type", "params"],
                            "additionalProperties": False,
                        },
                        {
                            "type": "object",
                            "properties": {
                                "action_type": {"type": "string", "const": "vm_restart"},
                                "params": {
                                    "type": "object",
                                    "properties": {
                                        "reason": {"type": "string"},
                                    },
                                    "required": ["reason"],
                                    "additionalProperties": False,
                                },
                            },
                            "required": ["action_type", "params"],
                            "additionalProperties": False,
                        },
                        {
                            "type": "object",
                            "properties": {
                                "action_type": {"type": "string", "const": "subtask_complete"},
                                "params": {
                                    "type": "object",
                                    "properties": {},
                                    "required": [],
                                    "additionalProperties": False,
                                },
                            },
                            "required": ["action_type", "params"],
                            "additionalProperties": False,
                        },
                    ]
                },
            },
            "reasoning": {"type": "string"},
            "recoverable": {"type": "boolean"},
        },
        "required": ["strategy", "actions", "reasoning", "recoverable"],
        "additionalProperties": False,
    },
}


def _action_variant(name: str, params: dict) -> dict:
    return {
        "type": "object",
        "properties": {
            "action_type": {"type": "string", "const": name},
            "params": {
                "type": "object",
                "properties": params,
                "required": list(params),
                "additionalProperties": False,
            },
        },
        "required": ["action_type", "params"],
        "additionalProperties": False,
    }


_recovery_variants = _SCHEMA_RECOVER["schema"]["properties"]["actions"]["items"]["anyOf"]
_recovery_variants.append(
    _action_variant(
        "request_user_input", {"reason": {"type": "string", "minLength": 1, "maxLength": 1000}}
    )
)
_SCHEMA_ACTION = {
    "name": "action_decision",
    "strict": True,
    "schema": {
        "type": "object",
        "properties": {
            "action": {
                "anyOf": [
                    *(
                        variant
                        for variant in _recovery_variants
                        if variant["properties"]["action_type"]["const"] != "subtask_complete"
                    ),
                    _action_variant(
                        "subtask_complete",
                        {"summary": {"type": "string"}, "data_json": {"type": "string"}},
                    ),
                    _action_variant("click_word", {"id": {"type": "integer", "minimum": 1}}),
                    _action_variant(
                        "note_save",
                        {
                            "title": {"type": "string", "minLength": 1, "maxLength": 80},
                            "text": {"type": "string", "minLength": 1, "maxLength": 3000},
                        },
                    ),
                    _action_variant(
                        "note_read", {"title": {"type": "string", "minLength": 1, "maxLength": 80}}
                    ),
                    _action_variant(
                        "repeat_navigation",
                        {
                            "key": {"type": "string", "enum": ["up", "down", "left", "right"]},
                            "count": {"type": "integer", "minimum": 2, "maximum": 5},
                        },
                    ),
                ]
            },
            "working_note": {"type": "string", "maxLength": 400},
            "expected_effect": {"type": "string", "maxLength": 160},
            "confidence": {"type": "number", "minimum": 0.0, "maximum": 1.0},
            "reasoning": {"type": "string", "maxLength": 200},
        },
        "required": ["action", "expected_effect", "confidence", "reasoning", "working_note"],
        "additionalProperties": False,
    },
}
