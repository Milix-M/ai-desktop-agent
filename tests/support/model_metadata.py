import copy

CORRUPTIONS = {
    "understand.intent": {"unexpected": "object"},
    "understand.target_application": ["terminal"],
    "understand.constraints": "do not type",
    "understand.constraints-item": [False],
    "understand.reasoning": ["inspect"],
    "plan.subtasks": {},
    "plan.subtasks-null": None,
    "plan.subtasks-item": [None],
    "plan.id": None,
    "plan.id-empty": "",
    "plan.id-blank": "  ",
    "plan.id-list": ["s1"],
    "plan.id-duplicate": "s1",
    "plan.description": ["inspect"],
    "plan.expected_outcome": 1,
    "plan.reasoning": {"inspect": True},
    "action.expected_effect": None,
    "action.reasoning": ["inspect"],
    "action.reasoning-unicode": "unpaired \ud800",
    "action.working_note-unicode": "unpaired \ud800",
    "action.text-unicode": "unpaired \ud800",
    "action.keys-unicode": ["ctrl", "unpaired \ud800"],
    "verify.reasoning": ["visible"],
    "verify.evidence": {"visible": True},
    "recover.reasoning": ["try again"],
    "recover.reasoning-unicode": "unpaired \udfff",
}


def metadata_reply(stage, case, text="forbidden input", *, action_number=1):
    """A complete local model flow; an accepted bad response can really request input."""
    step = {"id": "s1", "description": "inspect the report", "expected_outcome": "report visible"}
    values = {
        "understand_instruction": {
            "intent": "inspect",
            "target_application": None,
            "constraints": [],
            "reasoning": "inspect",
        },
        "decompose_task": {"subtasks": [step], "reasoning": "inspect"},
        "action_decision": {
            "action_type": "subtask_complete",
            "params": {},
            "confidence": 1,
            "reasoning": "report visible",
            "expected_effect": "report visible",
        },
        "verify_result": {"success": True, "reasoning": "visible", "evidence": "report visible"},
        "recover_from_error": {
            "strategy": "alternative_approach",
            "actions": [{"action_type": "type", "params": {"text": text}}],
            "recoverable": True,
            "reasoning": "inspect again",
        },
    }
    values["initial_plan"] = values["understand_instruction"] | values["decompose_task"]
    group, field = case.split(".")
    if group in {"understand", "plan", "action"} and action_number == 1:
        values["action_decision"].update(action_type="type", params={"text": text})
    if group == "recover":
        values["verify_result"]["success"] = False
    value = copy.deepcopy(values[stage])
    target_stage = {
        "understand": "understand_instruction",
        "plan": "decompose_task",
        "action": "action_decision",
        "verify": "verify_result",
        "recover": "recover_from_error",
    }[group]
    matches_stage = stage == target_stage or (
        stage == "initial_plan" and group in {"understand", "plan"}
    )
    if matches_stage and case in CORRUPTIONS:
        bad = CORRUPTIONS[case]
        if group == "action" and field == "text-unicode":
            value["params"]["text"] = bad
        elif group == "action" and field == "keys-unicode":
            value.update(action_type="key_combo", params={"keys": bad})
        elif group == "plan" and field == "id-duplicate":
            value["subtasks"].append({**step, "description": "inspect another report"})
        elif group == "plan" and field.startswith(("id", "description", "expected_outcome")):
            value["subtasks"][0][field.split("-")[0]] = bad
        else:
            value[field.split("-")[0]] = bad
    return value
