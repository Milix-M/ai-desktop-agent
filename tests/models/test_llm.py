"""LLM プロバイダ型定義とモックのテスト。"""

import pytest

from ai_desktop_agent.actions.primitives import Action, ActionType
from ai_desktop_agent.agent.llm.mock import MockLLMProvider
from ai_desktop_agent.agent.llm.types import (
    ActionDecision,
    DecompositionResult,
    ErrorContext,
    RecoveryPlan,
    RecoveryStrategy,
    UnderstandingResult,
    VerificationResult,
)
from ai_desktop_agent.agent.state import Goal, Subtask
from ai_desktop_agent.vm.screenshot import Screenshot


def _fake_screenshot() -> Screenshot:
    return Screenshot(image_bytes=b"\x89PNGfake", width=1024, height=768)


def _fake_action() -> Action:
    return Action(action_type=ActionType.LEFT_CLICK, params={"x": 100, "y": 200})


class TestActionDecision:
    def test_create_valid(self):
        action = Action(action_type=ActionType.LEFT_CLICK, params={"x": 100, "y": 200})
        decision = ActionDecision(
            action=action,
            expected_effect="メニューが開く",
            confidence=0.9,
            reasoning="メニューボタンをクリック",
        )
        assert decision.confidence == 0.9
        assert decision.expected_effect == "メニューが開く"

    def test_confidence_out_of_range_raises(self):
        action = _fake_action()
        with pytest.raises(ValueError, match="confidence"):
            ActionDecision(
                action=action,
                expected_effect="test",
                confidence=1.5,
                reasoning="test",
            )

    def test_negative_confidence_raises(self):
        action = _fake_action()
        with pytest.raises(ValueError, match="confidence"):
            ActionDecision(
                action=action,
                expected_effect="test",
                confidence=-0.1,
                reasoning="test",
            )

    @pytest.mark.parametrize("confidence", [0.0, 1.0])
    def test_confidence_endpoints_are_inclusive(self, confidence):
        decision = ActionDecision(_fake_action(), "click", confidence, "target is visible")
        assert decision.confidence == confidence


class TestVerificationResult:
    def test_false_looking_text_cannot_be_a_success_flag(self):
        with pytest.raises(ValueError, match="success"):
            VerificationResult(success="false", reasoning="not saved", evidence="save dialog")


class TestRecoveryPlan:
    def test_untyped_action_after_a_valid_action_rejects_the_whole_plan(self):
        with pytest.raises(ValueError, match="actions"):
            RecoveryPlan(RecoveryStrategy.ALTERNATIVE_APPROACH, [_fake_action(), {}], "retry", True)


class TestRecoveryStrategy:
    def test_wire_values_round_trip(self):
        values = {"wait_and_retry", "alternative_approach", "replan_subtask", "give_up"}
        assert {strategy.value for strategy in RecoveryStrategy} == values
        for value in values:
            assert str(RecoveryStrategy(value)) == value


class TestDecompositionResult:
    def test_two_distinct_steps_cannot_share_an_id(self):
        with pytest.raises(ValueError, match="id.*重複"):
            DecompositionResult(
                [Subtask("s1", "アプリ起動"), Subtask("s1", "データ入力")], "2段階に分解"
            )


class TestUnderstandingResult:
    def test_create_minimal(self):
        result = UnderstandingResult(
            intent="spreadsheet_creation",
            target_application=None,
            constraints=[],
            reasoning="test",
        )
        assert result.intent == "spreadsheet_creation"
        assert result.target_application is None

    def test_a_non_text_constraint_after_a_valid_one_is_rejected(self):
        with pytest.raises(ValueError, match="constraints"):
            UnderstandingResult("file_edit", "LibreOffice Calc", ["A列に日付", None], "edit")


# ── MockLLMProvider ─────────────────────────────


@pytest.mark.asyncio
class TestMockLLMProvider:
    async def test_default_understand(self):
        provider = MockLLMProvider()
        result = await provider.understand_instruction(Goal(description="test"))
        assert result.intent == "unknown"

    async def test_default_decompose(self):
        provider = MockLLMProvider()
        result = await provider.decompose_task(Goal(description="open the report"), 3)
        assert [(step.id, step.description) for step in result.subtasks] == [
            ("step_4", "open the report")
        ]

    async def test_default_decide(self):
        provider = MockLLMProvider()
        result = await provider.decide_next_action(
            Goal(description="test"),
            Subtask(id="s1", description="test"),
            [],
            _fake_screenshot(),
        )
        assert result.action.action_type == ActionType.SUBTASK_COMPLETE

    async def test_default_verify(self):
        provider = MockLLMProvider()
        action = _fake_action()
        decision = ActionDecision(
            action=action,
            expected_effect="click",
            confidence=1.0,
            reasoning="click button",
        )
        result = await provider.verify_result(decision, "click")
        assert result.success

    async def test_default_recover(self):
        provider = MockLLMProvider()
        action = _fake_action()
        ctx = ErrorContext(action=action, error_message="fail", retry_count=0)
        result = await provider.recover_from_error(ctx, [], Subtask(id="s1", description="test"))
        assert result.recoverable

    async def test_custom_results(self):
        """モックにカスタム結果を設定できること。"""
        provider = MockLLMProvider(
            verify_result=VerificationResult(success=False, reasoning="NG", evidence="none"),
            recover_result=RecoveryPlan(
                strategy=RecoveryStrategy.GIVE_UP,
                actions=[],
                reasoning="give up",
                recoverable=False,
            ),
        )
        action = _fake_action()
        decision = ActionDecision(
            action=action,
            expected_effect="test",
            confidence=1.0,
            reasoning="test",
        )

        verify = await provider.verify_result(decision, "")
        assert not verify.success

        ctx = ErrorContext(action=action, error_message="x", retry_count=0)
        recovery = await provider.recover_from_error(ctx, [], Subtask(id="s1", description="test"))
        assert not recovery.recoverable

    async def test_decide_call_count(self):
        """decide_next_action の呼び出し回数が正しく記録されること。"""
        provider = MockLLMProvider()
        assert provider.decide_call_count == 0

        ss = _fake_screenshot()
        await provider.decide_next_action(
            Goal(description="test"),
            Subtask(id="s1", description="test"),
            [],
            ss,
        )
        assert provider.decide_call_count == 1

        await provider.decide_next_action(
            Goal(description="test2"),
            Subtask(id="s2", description="test2"),
            [],
            ss,
        )
        assert provider.decide_call_count == 2
