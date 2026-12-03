"""目標達成検証（画像つき subtask 検証）のテスト。"""

from io import BytesIO
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from ai_desktop_agent.actions.primitives import Action, ActionType
from ai_desktop_agent.agent.llm.mock import MockLLMProvider
from ai_desktop_agent.agent.llm.types import (
    ActionDecision,
    VerificationResult,
)
from ai_desktop_agent.agent.state import AgentState, Goal, Subtask
from ai_desktop_agent.server.session import TaskSession
from ai_desktop_agent.vm.fake import FakeDisplayBackend
from ai_desktop_agent.vm.screenshot import Screenshot


def _complete_decision() -> ActionDecision:
    return ActionDecision(
        action=Action(action_type=ActionType.SUBTASK_COMPLETE),
        expected_effect="done",
        confidence=0.9,
        reasoning="done",
    )


def verify_model(verify_ok: bool) -> MockLLMProvider:
    return MockLLMProvider(
        verify_result=VerificationResult(
            success=verify_ok, reasoning="mock-verify", evidence="mock"
        )
    )


def _session_with_complete(llm, subtask=None) -> TaskSession:
    """VERIFYING 状態で最終履歴が SUBTASK_COMPLETE のセッションを作る。"""
    s = TaskSession(llm=llm, display=FakeDisplayBackend())
    s.loop.start(Goal(description="g"))
    s.loop.understanding_done()
    s.loop.plan_ready([subtask or Subtask(id="s1", description="d")])
    # 決定→実行の代わりに履歴を直接記録（実操作1件＋完了宣言）
    s.loop.record_action(Action(action_type=ActionType.MOUSE_MOVE, params={"x": 1, "y": 1}), True)
    s.loop.record_action(Action(action_type=ActionType.SUBTASK_COMPLETE), True)
    s.loop.action_executed()  # EXECUTING → WAITING
    s.loop.wait_complete()  # WAITING → VERIFYING
    assert s.loop.state == AgentState.VERIFYING
    return s


class TestSubtaskVerification:
    @pytest.mark.asyncio
    async def test_verify_ok_advances(self):
        s = _session_with_complete(verify_model(verify_ok=True))
        await s.verification.run()
        assert s.loop.state == AgentState.COMPLETED

    @pytest.mark.asyncio
    async def test_verify_ng_goes_recovering(self):
        s = _session_with_complete(verify_model(verify_ok=False))
        await s.verification.run()
        assert s.loop.state == AgentState.RECOVERING
        assert s._pending_error is not None
        assert "期待結果" in s._pending_error.error_message

    @pytest.mark.asyncio
    async def test_verify_ng_cap_fails(self):
        llm = verify_model(verify_ok=False)
        s = _session_with_complete(llm, Subtask(id="s1", description="d", max_retries=0))
        await s.verification.run()
        assert s.loop.state == AgentState.FAILED

    @pytest.mark.asyncio
    async def test_pending_error_reaches_next_decide(self):
        llm = verify_model(verify_ok=False)
        llm.decide_next_action = AsyncMock(
            return_value=ActionDecision(
                Action(ActionType.MOUSE_MOVE, {"x": 10, "y": 20}), "inspect", 1.0, "retry"
            )
        )
        s = _session_with_complete(llm, Subtask("s1", "d", expected_outcome="report saved"))
        try:
            await s.verification.run()
            assert s.loop.state == AgentState.RECOVERING
            s.loop.recover_retry()
            await s.execution.run()
            llm.decide_next_action.assert_awaited_once()
            error = llm.decide_next_action.call_args.kwargs["error_context"]
            assert error.retry_count == 1 and "report saved" in error.error_message
            assert error.action.action_type == ActionType.SUBTASK_COMPLETE
            assert s.display.mouse_moves == [(10, 20)]
        finally:
            await s.aclose()


class TestVerifyWithImage:
    @pytest.mark.asyncio
    async def test_verify_sends_image(self):
        """screenshot 付き verify では画像が送られる。"""
        from unittest.mock import AsyncMock, MagicMock, patch

        from ai_desktop_agent.agent.llm.openai_compat_provider import (
            OpenAICompatProvider,
        )

        with patch("openai.AsyncOpenAI", autospec=True):
            provider = OpenAICompatProvider(api_key="k")
        import json as _json

        choice = MagicMock()
        choice.message.content = _json.dumps(
            {"success": True, "reasoning": "ok", "evidence": "window visible"}
        )
        provider._client.chat.completions.create = AsyncMock(
            return_value=MagicMock(choices=[choice])
        )
        encoded = BytesIO()
        Image.new("RGB", (1024, 768), "white").save(encoded, format="PNG")
        ss = Screenshot(encoded.getvalue(), 1024, 768)
        result = await provider.verify_result(
            _complete_decision(), "effect", screenshot=ss, expected_outcome="Firefoxが開く"
        )
        assert result.success is True
        kwargs = provider._client.chat.completions.create.call_args.kwargs
        content = kwargs["messages"][1]["content"]
        assert isinstance(content, list)
        assert any(p.get("type") == "image_url" for p in content)
        assert "Firefoxが開く" in content[0]["text"]

    @pytest.mark.asyncio
    async def test_verify_text_only_unchanged(self):
        from unittest.mock import AsyncMock, MagicMock, patch

        from ai_desktop_agent.agent.llm.openai_compat_provider import (
            OpenAICompatProvider,
        )

        with patch("openai.AsyncOpenAI", autospec=True):
            provider = OpenAICompatProvider(api_key="k")
        import json as _json

        choice = MagicMock()
        choice.message.content = _json.dumps(
            {"success": False, "reasoning": "ng", "evidence": "none"}
        )
        provider._client.chat.completions.create = AsyncMock(
            return_value=MagicMock(choices=[choice])
        )
        result = await provider.verify_result(_complete_decision(), "effect")
        assert result.success is False
        kwargs = provider._client.chat.completions.create.call_args.kwargs
        assert isinstance(kwargs["messages"][1]["content"], str)
