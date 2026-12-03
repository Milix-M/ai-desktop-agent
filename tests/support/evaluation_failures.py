from types import SimpleNamespace

from ai_desktop_agent.evaluation.cases import CASES


def arguments(output, **changes):
    return SimpleNamespace(
        **(
            {
                "mode": "model",
                "provider": "fixture-provider",
                "model": None,
                "base_url": None,
                "image": "fixture-image",
                "cases": [CASES[0].id],
                "repeats": 1,
                "out": str(output),
                "max_seconds": None,
                "max_requests": None,
                "max_tokens": None,
            }
            | changes
        )
    )
