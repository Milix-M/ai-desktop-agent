"""OpenAICompatProvider と LLMProviderFactory のテスト。"""

import base64
from functools import cache
from io import BytesIO
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from openai import AuthenticationError
from PIL import Image

from ai_desktop_agent.actions.primitives import Action, ActionType
from ai_desktop_agent.agent.llm import response_parsing
from ai_desktop_agent.agent.llm.factory import create_llm_provider, validate_llm_configuration
from ai_desktop_agent.agent.llm.mock import MockLLMProvider
from ai_desktop_agent.agent.llm.openai_compat_provider import OpenAICompatProvider
from ai_desktop_agent.agent.state import ActionRecord, Goal, Subtask
from ai_desktop_agent.vm.screenshot import Screenshot

# ── OpenAICompatProvider ─────────────────────────────


@cache
def valid_screenshot():
    data = BytesIO()
    Image.new("RGB", (1024, 768), "white").save(data, format="PNG")
    return Screenshot(data.getvalue(), 1024, 768)


class TestOpenAICompatProvider:
    """OpenAICompatProvider のユニットテスト（API はモック）。"""

    @pytest.fixture
    def provider(self):
        with patch("openai.AsyncOpenAI", autospec=True):
            return OpenAICompatProvider(api_key="test-key")

    @staticmethod
    def _fake_screenshot() -> Screenshot:
        return valid_screenshot()

    def _make_mock_response(self, json_data: dict) -> MagicMock:
        """JSONデータを含むモックAPIレスポンスを作成。"""
        import json

        choice = MagicMock()
        choice.message.content = json.dumps(json_data)

        response = MagicMock()
        response.choices = [choice]
        return response

    @pytest.mark.asyncio
    async def test_initial_plan_uses_one_request(self, provider):
        send = AsyncMock(
            return_value=self._make_mock_response(
                {
                    "intent": "text_editing",
                    "target_application": "Mousepad",
                    "constraints": ["書式を保つ"],
                    "reasoning": "編集",
                    "subtasks": [
                        {"id": "step_1", "description": "編集", "expected_outcome": "保存済み"}
                    ],
                }
            )
        )
        provider._client.chat.completions.create = send
        goal, plan = await provider.initial_plan(Goal("編集してください"), "linux")
        send.assert_awaited_once()
        assert goal.constraints == ["書式を保つ"]
        assert plan.subtasks[0].expected_outcome == "保存済み"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "key,count,valid", [("down", 3, True), ("enter", 2, False), ("up", 6, False)]
    )
    async def test_bounded_navigation(self, provider, key, count, valid):
        provider._client.chat.completions.create = AsyncMock(
            return_value=self._make_mock_response(
                {
                    "action": {
                        "action_type": "repeat_navigation",
                        "params": {"key": key, "count": count},
                    },
                }
            )
        )
        args = (Goal("移動"), Subtask(id="s", description="移動"), [], self._fake_screenshot())
        if valid:
            decision = await provider.decide_next_action(*args)
            assert decision.repeats == count
            assert decision.action == Action(ActionType.KEY_PRESS, {"key": key})
        else:
            with pytest.raises(ValueError):
                await provider.decide_next_action(*args)

    @pytest.mark.parametrize(
        ("key", "keys"),
        [
            ("ctrl+s", ["ctrl", "s"]),
            ("Control + Shift + S", ["ctrl", "shift", "s"]),
            ("Cmd+Esc", ["super", "escape"]),
            ("Win+F12", ["super", "f12"]),
            ("Alt+Return", ["alt", "enter"]),
        ],
    )
    async def test_shortcut_in_model_key_press(self, provider, key, keys):
        provider._call = AsyncMock(
            return_value={"action_type": "key_press", "params": {"key": key}}
        )
        decision = await provider.decide_next_action(
            Goal("保存"), Subtask("save", "保存"), [], self._fake_screenshot()
        )
        assert decision.action == Action(ActionType.KEY_COMBO, {"keys": keys})

    @pytest.mark.parametrize(
        "key",
        [
            "ctrl+",
            "ctrl++s",
            "ctrl+a+b",
            "a+s",
            "ctrl+alt",
            "ctrl+control+s",
            "ctrl+unknown",
            "ctrl+alt-delete",
            "ctrl+\ns",
            "Ｓhift+s",
        ],
    )
    def test_ambiguous_shortcuts_are_rejected(self, provider, key):
        with pytest.raises(ValueError):
            response_parsing.parse_action({"action_type": "key_press", "params": {"key": key}})

    def test_literal_plus_and_manual_input_are_preserved(self, provider):
        for action_type, params in (
            (ActionType.KEY_PRESS, {"key": "+"}),
            (ActionType.REQUEST_USER_INPUT, {"reason": "Ctrl+S"}),
            (ActionType.TYPE, {"text": "Ctrl+S"}),
        ):
            parsed = response_parsing.parse_action(
                {"action_type": action_type.value, "params": params}
            )
            assert parsed == Action(action_type, params)

    @pytest.mark.parametrize(
        "model",
        ["gpt-5", "gpt-5-mini", "gpt-5.4", "gpt-5.4-2026-03-05", "gpt-6.2-sol", "gpt-6-luna"],
    )
    async def test_omits_default_completion_limit(self, model):
        provider = OpenAICompatProvider(model=model, api_key="test-key")
        try:
            send = AsyncMock(return_value=self._make_mock_response({"ok": True}))
            provider._client.chat.completions.create = send
            await provider._call("ok")
            args = send.await_args.kwargs
            assert "max_completion_tokens" not in args
            assert "temperature" not in args and "max_tokens" not in args
        finally:
            await provider.aclose()

    async def test_targets_only_extend_the_current_decision_schema(self, provider):
        provider._call = AsyncMock(
            return_value={"action": {"action_type": "wait", "params": {"seconds": 0}}}
        )
        args = (Goal("保存"), Subtask(id="s", description="保存"), [], self._fake_screenshot())
        targets = [{"action": "element_click", "ref": "3.1", "role": "button", "label": "Save"}]
        await provider.decide_next_action(*args, targets=targets)
        schema = provider._call.await_args.args[1]
        variant = schema["schema"]["properties"]["action"]["anyOf"][-1]
        assert variant["properties"]["params"]["properties"]["ref"]["enum"] == ["3.1"]
        assert schema["strict"] is True
        for options in ({}, {"targets": targets, "is_zoomed": True}):
            await provider.decide_next_action(*args, **options)
            assert "element_click" not in str(provider._call.await_args.args[1])

            system = provider._call.await_args.kwargs["system_prompt"]
            assert "write_cells" not in system and "Calc" not in system and "Mousepad" not in system

    async def test_cell_batch_schema_and_response(self, provider):
        targets = [{"action": "write_cells", "ref": "4.3", "role": "table", "label": "Sheet Sales"}]
        cells = [{"address": "B2", "value": "120"}, {"address": "D2", "value": "=B2*2"}]
        provider._call = AsyncMock(
            return_value={
                "action": {"action_type": "write_cells", "params": {"ref": "4.3", "cells": cells}}
            }
        )
        decision = await provider.decide_next_action(
            Goal("入力"),
            Subtask(id="s", description="入力"),
            [],
            self._fake_screenshot(),
            targets=targets,
        )
        assert decision.action.params["cells"] == cells
        variant = provider._call.await_args.args[1]["schema"]["properties"]["action"]["anyOf"][-1]
        assert variant["properties"]["params"]["properties"]["cells"]["maxItems"] == 32

    def test_provider_name(self, provider):
        assert provider.provider_name == "openai_compat"

    def test_model_name_default(self, provider):
        assert provider.model_name == "gpt-4o"

    def test_custom_model_name(self):
        with patch("openai.AsyncOpenAI", autospec=True):
            p = OpenAICompatProvider(model="custom-model", api_key="test-key")
        assert p.model_name == "custom-model"

    def test_base_url_passed(self):
        """base_url 付きで作成してもエラーにならない。"""
        with patch("openai.AsyncOpenAI", autospec=True):
            p = OpenAICompatProvider(api_key="test-key", base_url="https://openrouter.ai/api/v1")
        assert p.provider_name == "openai_compat"

    # ── understand_instruction ───────────────────────

    @pytest.mark.asyncio
    async def test_understand_instruction(self, provider):
        provider._client.chat.completions.create = AsyncMock(
            return_value=self._make_mock_response(
                {
                    "intent": "spreadsheet_creation",
                    "target_application": "LibreOffice Calc",
                    "constraints": ["A列に日付"],
                    "reasoning": "スプレッドシート作成",
                }
            )
        )
        goal = Goal(description="レポート作成")
        result = await provider.understand_instruction(goal)
        assert result.intent == "spreadsheet_creation"
        assert result.target_application == "LibreOffice Calc"

    # ── decompose_task ───────────────────────────────

    @pytest.mark.asyncio
    async def test_decompose_task(self, provider):
        provider._client.chat.completions.create = AsyncMock(
            return_value=self._make_mock_response(
                {
                    "subtasks": [
                        {
                            "id": "step_1",
                            "description": "アプリ起動",
                            "expected_outcome": "起動完了",
                        },
                    ],
                    "reasoning": "1ステップ",
                }
            )
        )
        goal = Goal(description="起動", intent="launch")
        result = await provider.decompose_task(goal, subtask_count=0)
        assert len(result.subtasks) == 1
        assert result.subtasks[0].id == "step_1"

    # ── decide_next_action ───────────────────────────

    @pytest.mark.asyncio
    async def test_decide_next_action_left_click(self, provider):
        provider._client.chat.completions.create = AsyncMock(
            return_value=self._make_mock_response(
                {
                    "action_type": "left_click",
                    "params": {"x": 100, "y": 200},
                    "expected_effect": "クリック",
                    "confidence": 0.9,
                    "reasoning": "ボタンを押す",
                }
            )
        )
        goal = Goal(description="test")
        subtask = Subtask(id="s1", description="click")
        result = await provider.decide_next_action(goal, subtask, [], self._fake_screenshot())
        assert result.action.action_type == ActionType.LEFT_CLICK
        assert result.action.params == {"x": 100, "y": 200}

    @pytest.mark.asyncio
    async def test_decide_next_action_subtask_complete(self, provider):
        provider._client.chat.completions.create = AsyncMock(
            return_value=self._make_mock_response(
                {
                    "action_type": "subtask_complete",
                    "params": {},
                    "expected_effect": "完了",
                    "confidence": 1.0,
                    "reasoning": "done",
                }
            )
        )
        result = await provider.decide_next_action(
            Goal(description="t"), Subtask(id="s1", description="d"), [], self._fake_screenshot()
        )
        assert result.action.action_type == ActionType.SUBTASK_COMPLETE

    async def test_observation_survives_switching_subtasks(self, provider):
        from ai_desktop_agent.server.session import TaskSession
        from ai_desktop_agent.vm.fake import FakeDisplayBackend

        response = {"action_type": "key_press", "params": {"key": "tab"}}
        note = "依頼書の受付番号は A-007"
        provider._call = AsyncMock(
            side_effect=[
                {**response, "working_note": note},
                response,
                response,
                response,
            ]
        )
        session = TaskSession(llm=provider, display=FakeDisplayBackend())
        session.loop.start(Goal("転記する"))
        read = Subtask("read", "依頼書を読む")
        write = Subtask("write", "報告に転記")
        screen = self._fake_screenshot()
        await session.selection.decide_action(read, screen)
        await session.selection.decide_action(write, screen)
        await session.selection.decide_action(write, screen)
        for call in provider._call.await_args_list[1:]:
            assert note in call.args[0]

        other = TaskSession(llm=provider, display=FakeDisplayBackend())
        other.loop.start(Goal("別の依頼書を読む"))
        await other.selection.decide_action(read, screen)
        assert note not in provider._call.await_args.args[0]

    @pytest.mark.asyncio
    async def test_decide_next_action_with_error(self, provider):
        from ai_desktop_agent.agent.llm.types import ErrorContext

        provider._client.chat.completions.create = AsyncMock(
            return_value=self._make_mock_response(
                {
                    "action_type": "wait",
                    "params": {"seconds": 2.0},
                    "expected_effect": "待機",
                    "confidence": 0.8,
                    "reasoning": "retry after wait",
                }
            )
        )
        error = ErrorContext(
            action=Action(action_type=ActionType.LEFT_CLICK, params={"x": 10, "y": 20}),
            error_message="timeout",
            retry_count=1,
        )
        result = await provider.decide_next_action(
            Goal(description="t"),
            Subtask(id="s1", description="retry"),
            [],
            self._fake_screenshot(),
            error_context=error,
        )
        assert result.action.action_type == ActionType.WAIT

    # ── verify_result ────────────────────────────────

    @pytest.mark.asyncio
    async def test_verify_result_success(self, provider):
        from ai_desktop_agent.agent.llm.types import ActionDecision

        provider._client.chat.completions.create = AsyncMock(
            return_value=self._make_mock_response(
                {"success": True, "reasoning": "OK", "evidence": "画面に表示"}
            )
        )
        decision = ActionDecision(
            action=Action(action_type=ActionType.LEFT_CLICK, params={"x": 10, "y": 20}),
            expected_effect="クリックされる",
            confidence=1.0,
            reasoning="ボタンをクリック",
        )
        result = await provider.verify_result(decision, "クリックされる")
        assert result.success is True

    @pytest.mark.asyncio
    async def test_verify_result_failure(self, provider):
        from ai_desktop_agent.agent.llm.types import ActionDecision

        provider._client.chat.completions.create = AsyncMock(
            return_value=self._make_mock_response(
                {"success": False, "reasoning": "NG", "evidence": "変化なし"}
            )
        )
        decision = ActionDecision(
            action=Action(action_type=ActionType.LEFT_CLICK, params={"x": 10, "y": 20}),
            expected_effect="クリックで失敗",
            confidence=0.5,
            reasoning="クリックするが失敗する想定",
        )
        result = await provider.verify_result(decision, "ダイアログ")
        assert result.success is False

    # ── recover_from_error ───────────────────────────

    @pytest.mark.asyncio
    async def test_recover_from_error(self, provider):
        from ai_desktop_agent.agent.llm.types import ErrorContext

        provider._client.chat.completions.create = AsyncMock(
            return_value=self._make_mock_response(
                {
                    "strategy": "wait_and_retry",
                    "actions": [
                        {"action_type": "wait", "params": {"seconds": 1.0}},
                        {"action_type": "key_press", "params": {"key": "ctrl+s"}},
                    ],
                    "reasoning": "再試行",
                    "recoverable": True,
                }
            )
        )
        error = ErrorContext(
            action=Action(action_type=ActionType.LEFT_CLICK, params={"x": 10, "y": 20}),
            error_message="not found",
            retry_count=0,
        )
        result = await provider.recover_from_error(error, [], Subtask(id="s1", description="d"))
        assert result.strategy == "wait_and_retry"
        assert result.recoverable is True
        assert result.actions[-1] == Action(ActionType.KEY_COMBO, {"keys": ["ctrl", "s"]})

    @pytest.mark.asyncio
    async def test_recover_from_error_give_up(self, provider):
        from ai_desktop_agent.agent.llm.types import ErrorContext

        provider._client.chat.completions.create = AsyncMock(
            return_value=self._make_mock_response(
                {
                    "strategy": "give_up",
                    "actions": [],
                    "reasoning": "諦める",
                    "recoverable": False,
                }
            )
        )
        error = ErrorContext(
            action=Action(action_type=ActionType.LEFT_CLICK, params={"x": 10, "y": 20}),
            error_message="not found",
            retry_count=3,
        )
        result = await provider.recover_from_error(
            error, [], Subtask(id="s1", description="d", max_retries=3)
        )
        assert result.recoverable is False

    # ── JSON パース ──────────────────────────────────

    def test_parse_json_plain(self, provider):
        assert response_parsing.parse_json('{"key": "value"}') == {"key": "value"}

    def test_parse_json_code_block(self, provider):
        assert response_parsing.parse_json('```json\n{"key": "value"}\n```') == {"key": "value"}

    def test_parse_json_no_lang(self, provider):
        assert response_parsing.parse_json('```\n{"key": "value"}\n```') == {"key": "value"}

    # ── 履歴フォーマット ────────────────────────────

    def test_format_empty(self, provider):
        assert "履歴なし" in response_parsing.format_action_history([])

    def test_format_with_actions(self, provider):
        history = [
            ActionRecord(
                action=Action(action_type=ActionType.MOUSE_MOVE, params={"x": 0, "y": 0}),
                success=True,
            ),
            ActionRecord(
                action=Action(action_type=ActionType.LEFT_CLICK, params={"x": 1, "y": 2}),
                success=False,
                error_message="timeout",
            ),
        ]
        text = response_parsing.format_action_history(history)
        assert "✓" in text
        assert "✗" in text
        assert "mouse_move" in text
        assert "timeout" in text

    # ── スクリーンショット ────────────────────────────

    @pytest.mark.asyncio
    async def test_decide_next_action_with_screenshot(self, provider):
        """decide_next_action にスクリーンショットを渡せる。"""
        provider._client.chat.completions.create = AsyncMock(
            return_value=self._make_mock_response(
                {
                    "action_type": "left_click",
                    "params": {"x": 100, "y": 200},
                    "expected_effect": "クリック",
                    "confidence": 0.9,
                    "reasoning": "ボタンを押す",
                }
            )
        )
        goal = Goal(description="ファイルを開く", intent="file_management")
        subtask = Subtask(id="s1", description="ファイルマネージャーを起動")
        screenshot = valid_screenshot()

        result = await provider.decide_next_action(goal, subtask, [], screenshot=screenshot)
        assert result.action.action_type == ActionType.LEFT_CLICK

    @pytest.mark.asyncio
    async def test_call_with_image_bytes(self, provider):
        """_call に image_bytes を渡すと vision API リクエストになる。"""
        from unittest.mock import AsyncMock

        provider._client.chat.completions.create = AsyncMock(
            return_value=self._make_mock_response(
                {"action_type": "wait", "params": {}, "confidence": 1.0, "reasoning": "ok"}
            )
        )
        data = await provider._call(
            "prompt",
            image_bytes=valid_screenshot().image_bytes,
        )
        assert data["action_type"] == "wait"
        user = provider._client.chat.completions.create.await_args.kwargs["messages"][-1]
        assert user["role"] == "user"
        prompt, image = user["content"]
        assert prompt == {"type": "text", "text": "prompt"}
        assert image["type"] == "image_url" and image["image_url"]["detail"] == "high"
        mime, payload = image["image_url"]["url"].split(",", 1)
        assert mime == "data:image/jpeg;base64"
        with Image.open(BytesIO(base64.b64decode(payload, validate=True))) as decoded:
            assert decoded.format == "JPEG" and decoded.size == (1024, 768)
            assert decoded.getpixel((0, 0)) == (255, 255, 255)

    # ── structured output フォールバック ───────────────

    @staticmethod
    def _unsupported_error() -> Exception:
        err = Exception("Model does not support response_format json_schema (400)")
        err.status_code = 400  # type: ignore[attr-defined]
        return err

    @pytest.mark.asyncio
    async def test_falls_back_when_structured_output_unsupported(self, provider):
        """400エラーで通常JSONモードに切り替わり、2回目は成功する。"""
        provider._client.chat.completions.create = AsyncMock(
            side_effect=[
                self._unsupported_error(),
                self._make_mock_response(
                    {
                        "action_type": "wait",
                        "params": {"seconds": 1.0},
                        "expected_effect": "待機",
                        "confidence": 1.0,
                        "reasoning": "fallback",
                    }
                ),
            ]
        )
        data = await provider._call("prompt", {"name": "s", "schema": {"type": "object"}})
        assert data["action_type"] == "wait"
        assert provider._structured_output is False
        # 2回目の呼び出しでは response_format が付いていないこと
        second_kwargs = provider._client.chat.completions.create.call_args.kwargs
        assert "response_format" not in second_kwargs

    @pytest.mark.asyncio
    async def test_no_fallback_on_auth_error(self, provider, provider_retry_sleep):
        """401ではフォールバックせず例外が伝播する。"""
        err = AuthenticationError(
            "Unauthorized",
            response=httpx.Response(401, request=httpx.Request("POST", "http://test")),
            body=None,
        )
        provider._client.chat.completions.create = AsyncMock(side_effect=err)
        with pytest.raises(AuthenticationError) as raised:
            await provider._call("prompt", {"name": "s", "schema": {"type": "object"}})
        assert raised.value is err
        assert provider._structured_output is True
        assert provider._client.chat.completions.create.call_count == 1
        provider_retry_sleep.assert_not_awaited()

    def test_parse_json_with_surrounding_text(self, provider):
        """説明文混じりの応答からJSONを抽出できる。"""
        text = '了解です。```json\n{"key": "value"}\n```\n以上です。'
        assert response_parsing.parse_json(text) == {"key": "value"}
        assert response_parsing.parse_json('結果: {"a": 1} です') == {"a": 1}

    def test_parse_json_invalid_raises(self, provider):
        """JSONが一切ない応答は例外になる。"""
        import json as _json

        with pytest.raises((_json.JSONDecodeError, ValueError)):
            response_parsing.parse_json("これはJSONではありません")

    def test_parse_json_array_raises_retryable(self, provider):
        """オブジェクトを含まないトップレベル配列は再試行可能なJSONDecodeErrorになる。"""
        import json as _json

        with pytest.raises(_json.JSONDecodeError):
            response_parsing.parse_json("[1, 2, 3]")

    def test_parse_json_object_in_array_requires_a_new_model_response(self, provider):
        """配列の文脈を捨てて操作オブジェクトだけを受理しない。"""
        import json as _json

        with pytest.raises(_json.JSONDecodeError):
            response_parsing.parse_json('[{"action_type": "wait"}]')

    # ── screenshot 除外（無駄ループ防止） ───────────────

    def test_schema_has_no_screenshot(self, provider):
        """LLMの選択肢に screenshot を出さない（毎ターン自動撮影のため）。"""
        import json as _json

        from ai_desktop_agent.agent.llm.prompts import _SYSTEM_PROMPT
        from ai_desktop_agent.agent.llm.response_schemas import _ACTION_TYPES, _SCHEMA_ACTION

        assert "screenshot" not in _ACTION_TYPES
        assert "screenshot" not in _SYSTEM_PROMPT
        schema_text = _json.dumps(_SCHEMA_ACTION)
        assert '"screenshot"' not in schema_text

    # ── x-opencode-session ─────────────────────────

    @pytest.mark.asyncio
    async def test_session_id_header_sent(self, provider):
        """session_id 設定時は x-opencode-session が付く。"""
        provider.session_id = "task123"
        provider._client.chat.completions.create = AsyncMock(
            return_value=self._make_mock_response(
                {"action_type": "wait", "params": {}, "confidence": 1.0, "reasoning": "ok"}
            )
        )
        await provider._call("prompt")
        kwargs = provider._client.chat.completions.create.call_args.kwargs
        assert kwargs["extra_headers"] == {"x-opencode-session": "task123"}

    @pytest.mark.asyncio
    async def test_no_session_header_by_default(self, provider):
        """未設定時はヘッダを付けない。"""
        assert provider.session_id is None
        provider._client.chat.completions.create = AsyncMock(
            return_value=self._make_mock_response(
                {"action_type": "wait", "params": {}, "confidence": 1.0, "reasoning": "ok"}
            )
        )
        await provider._call("prompt")
        kwargs = provider._client.chat.completions.create.call_args.kwargs
        assert "extra_headers" not in kwargs

    @pytest.mark.asyncio
    async def test_client_has_timeout(self):
        """APIクライアントにタイムアウトが設定される（無限ハング防止）。"""
        with patch(
            "ai_desktop_agent.agent.llm.chat_transport.AsyncOpenAI",
            autospec=True,
        ) as mock_client:
            from ai_desktop_agent.agent.llm.openai_compat_provider import (
                OpenAICompatProvider as P,
            )

            P(api_key="k")
            _, kwargs = mock_client.call_args
            assert kwargs.get("timeout") == 120.0
            P(api_key="k", timeout=30.0)
            _, kwargs = mock_client.call_args
            assert kwargs.get("timeout") == 30.0


# ── LLMProviderFactory ────────────────────────────────


class TestLLMProviderFactory:
    """create_llm_provider のテスト。"""

    @pytest.mark.parametrize(
        "provider,setting,value",
        [
            ("openai", "OPENAI_API_KEY", "sk-your-key-here"),
            ("openrouter", "OPENROUTER_API_KEY", "sk-or-v1-your-key-here"),
            ("anthropic", "ANTHROPIC_API_KEY", "sk-ant-your-key-here"),
            ("opencode", "OPENCODE_API_KEY", "your-key-here"),
            ("opencode-go", "OPENCODE_GO_API_KEY", "your-key-here"),
            ("openai", "OPENAI_API_KEY", "  "),
            ("openai", "OPENAI_API_KEY", "キーを入力"),
            ("openai", "OPENAI_API_KEY", "bad\x1bkey"),
            ("openai", "OPENAI_API_KEY", "key with newline\n"),
        ],
    )
    def test_preflight_and_client_reject_invalid_credentials(
        self, monkeypatch, provider, setting, value
    ):
        monkeypatch.setenv("LLM_PROVIDER", provider)
        monkeypatch.setenv(setting, value)
        for operation in (validate_llm_configuration, create_llm_provider):
            with pytest.raises(ValueError, match=setting) as error:
                operation()
            assert value not in str(error.value)

    @pytest.mark.parametrize("provider", ["mock", "ollama", "openai"])
    def test_valid_configuration_requires_no_model_client(self, monkeypatch, provider):
        monkeypatch.setenv("LLM_PROVIDER", provider)
        monkeypatch.setenv("OPENAI_API_KEY", "example-test-key")
        monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
        with patch("ai_desktop_agent.agent.llm.chat_transport.AsyncOpenAI") as sdk:
            validate_llm_configuration()
            sdk.assert_not_called()

    def test_default_is_openai_requires_key(self):
        """デフォルトプロバイダはopenai。APIキー未設定時はエラー。"""
        with (
            patch.dict("os.environ", {}, clear=True),
            pytest.raises(ValueError, match="OPENAI_API_KEY"),
        ):
            create_llm_provider()

    async def test_explicit_mock(self, tmp_path):
        from ai_desktop_agent.server.session import TaskSession
        from ai_desktop_agent.server.store import TaskStore
        from ai_desktop_agent.vm.fake import FakeDisplayBackend

        with (
            patch.dict("os.environ", {"LLM_PROVIDER": "openai"}, clear=True),
            patch("openai.AsyncOpenAI", side_effect=AssertionError("must remain offline")) as sdk,
        ):
            provider = create_llm_provider(provider="mock", model="offline-review")
            assert provider.provider_name == "mock" and provider.model_name == "offline-review"
            store = TaskStore(tmp_path)
            session = TaskSession(
                llm=provider,
                display=FakeDisplayBackend(screen_width=96, screen_height=64),
                store=store,
                decision=None,
            )
            try:
                assert await session.run("保存済み文書を確認する")
                saved = TaskStore(tmp_path).load(session.id)
                assert saved.state == "completed" and saved.success is True
                assert provider.decide_call_count > 0 and not session.display.is_connected
                sdk.assert_not_called()
            finally:
                await session.aclose()

    def test_unknown_provider_raises(self):
        with pytest.raises(ValueError, match="未対応"):
            create_llm_provider(provider="unknown")

    # ── openai ───────────────────────────────────────

    def test_openai_with_api_key(self):
        with patch("openai.AsyncOpenAI", autospec=True):
            p = create_llm_provider(provider="openai", api_key="sk-test")
        assert p.provider_name == "openai_compat"
        assert p.model_name == "gpt-4o"

    def test_openai_requires_key(self):
        with patch.dict("os.environ", {}, clear=True):  # noqa: SIM117
            with pytest.raises(ValueError, match="OPENAI_API_KEY"):
                create_llm_provider(provider="openai")

    # ── anthropic (OpenAI互換経由) ───────────────────

    def test_anthropic_with_api_key(self):
        with patch("openai.AsyncOpenAI", autospec=True):
            p = create_llm_provider(provider="anthropic", api_key="sk-test")
        assert p.provider_name == "openai_compat"
        assert "claude" in p.model_name

    def test_anthropic_requires_key(self):
        with patch.dict("os.environ", {}, clear=True):  # noqa: SIM117
            with pytest.raises(ValueError, match="ANTHROPIC_API_KEY"):
                create_llm_provider(provider="anthropic")

    # ── openrouter ───────────────────────────────────

    def test_openrouter_with_api_key(self):
        with patch("openai.AsyncOpenAI", autospec=True):
            p = create_llm_provider(provider="openrouter", api_key="sk-or-test")
        assert p.provider_name == "openai_compat"
        assert "anthropic/" in p.model_name

    def test_openrouter_requires_key(self):
        with patch.dict("os.environ", {}, clear=True):  # noqa: SIM117
            with pytest.raises(ValueError, match="OPENROUTER_API_KEY"):
                create_llm_provider(provider="openrouter")

    def test_openrouter_from_env(self):
        with (
            patch("openai.AsyncOpenAI", autospec=True),
            patch.dict("os.environ", {"OPENROUTER_API_KEY": "sk-env"}),
        ):
            p = create_llm_provider(provider="openrouter")
        assert p.provider_name == "openai_compat"

    # ── opencode (OpenCode Zen) ──────────────────────

    def test_opencode_with_api_key(self):
        with patch(
            "ai_desktop_agent.agent.llm.chat_transport.AsyncOpenAI",
            autospec=True,
        ) as mock_client:
            p = create_llm_provider(provider="opencode", api_key="sk-opencode-test")
        assert p.provider_name == "openai_compat"
        assert p.model_name == "deepseek-v4.1-flash"
        _, kwargs = mock_client.call_args
        assert kwargs["base_url"] == "https://opencode.ai/zen/v1"

    def test_opencode_requires_key(self):
        with patch.dict("os.environ", {}, clear=True):  # noqa: SIM117
            with pytest.raises(ValueError, match="OPENCODE_API_KEY"):
                create_llm_provider(provider="opencode")

    def test_opencode_from_env(self):
        with (
            patch("openai.AsyncOpenAI", autospec=True),
            patch.dict("os.environ", {"OPENCODE_API_KEY": "sk-env"}),
        ):
            p = create_llm_provider(provider="opencode")
        assert p.provider_name == "openai_compat"

    def test_opencode_custom_model(self):
        with patch("openai.AsyncOpenAI", autospec=True):
            p = create_llm_provider(provider="opencode", api_key="sk-test", model="qwen3.8-max")
        assert p.model_name == "qwen3.8-max"

    # ── opencode-go ────────────────────────────────

    def test_opencode_go_with_api_key(self):
        with patch(
            "ai_desktop_agent.agent.llm.chat_transport.AsyncOpenAI",
            autospec=True,
        ) as mock_client:
            p = create_llm_provider(provider="opencode-go", api_key="sk-go-test")
        assert p.provider_name == "openai_compat"
        assert p.model_name == "deepseek-v4.1-flash"
        _, kwargs = mock_client.call_args
        assert kwargs["base_url"] == "https://opencode.ai/zen/go/v1"
        assert kwargs["default_headers"]["User-Agent"] == "ai-desktop-agent/0.1.0"

    def test_opencode_go_requires_key(self):
        with patch.dict("os.environ", {}, clear=True):  # noqa: SIM117
            with pytest.raises(ValueError, match="OPENCODE_GO_API_KEY"):
                create_llm_provider(provider="opencode-go")

    def test_opencode_sends_user_agent(self):
        with patch(
            "ai_desktop_agent.agent.llm.chat_transport.AsyncOpenAI",
            autospec=True,
        ) as mock_client:
            create_llm_provider(provider="opencode", api_key="sk-test")
        _, kwargs = mock_client.call_args
        assert kwargs["default_headers"]["User-Agent"] == "ai-desktop-agent/0.1.0"

    # ── ollama ───────────────────────────────────────

    def test_ollama(self, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "cloud-only-key")
        monkeypatch.setenv("TASK_REQUEST_TIMEOUT_SECONDS", "480")
        monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
        monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
        monkeypatch.delenv("LLM_MODEL", raising=False)
        with patch(
            "ai_desktop_agent.agent.llm.chat_transport.AsyncOpenAI", autospec=True
        ) as client:
            p = create_llm_provider(provider="ollama")
        assert p.provider_name == "openai_compat"
        assert p.model_name == "qwen2.5vl:3b"
        assert client.call_args.kwargs["api_key"] == "***"
        assert client.call_args.kwargs["timeout"] == 480
        assert client.call_args.kwargs["base_url"] == "http://localhost:11434/v1"

    def test_ollama_custom_endpoint(self, monkeypatch):
        monkeypatch.setenv("LLM_PROVIDER", "ollama")
        monkeypatch.setenv("OLLAMA_BASE_URL", "http://ollama:11434/v1")
        monkeypatch.setenv("OLLAMA_API_KEY", "local-endpoint-key")
        with patch(
            "ai_desktop_agent.agent.llm.chat_transport.AsyncOpenAI", autospec=True
        ) as client:
            create_llm_provider()
            assert client.call_args.kwargs["base_url"] == "http://ollama:11434/v1"
            assert client.call_args.kwargs["api_key"] == "local-endpoint-key"
            create_llm_provider(base_url="http://localhost:8000/v1")
            assert client.call_args.kwargs["base_url"] == "http://localhost:8000/v1"
            create_llm_provider(provider="openrouter", api_key="router-only-key")
            assert client.call_args.kwargs["base_url"] == "https://openrouter.ai/api/v1"

    # ── LLM_PROVIDER 環境変数 ─────────────────────────

    def test_provider_from_env(self):
        with patch.dict("os.environ", {"LLM_PROVIDER": "mock"}):
            assert isinstance(create_llm_provider(), MockLLMProvider)

    def test_llm_model_env(self):
        with (
            patch("openai.AsyncOpenAI", autospec=True),
            patch.dict("os.environ", {"LLM_MODEL": "custom-model"}),
        ):
            p = create_llm_provider(provider="openai", api_key="sk")
        assert p.model_name == "custom-model"


class TestSanitizeParams:
    """ゴミパラメータの除去テスト。"""

    def test_junk_params_dropped(self):
        from ai_desktop_agent.actions.primitives import ActionType

        out = response_parsing.sanitize_params(
            ActionType.SUBTASK_COMPLETE, {"reasoning": "x", ", ": "y"}
        )
        assert out == {}

    def test_valid_params_kept(self):
        from ai_desktop_agent.actions.primitives import ActionType

        out = response_parsing.sanitize_params(ActionType.LEFT_CLICK, {"x": 1, "y": 2, "junk": 3})
        assert out == {"x": 1, "y": 2}

    @pytest.mark.asyncio
    async def test_decide_survives_junk_complete(self):
        """subtask_completeのゴミparamsでも決定が作れる。"""
        from unittest.mock import AsyncMock, MagicMock, patch

        from ai_desktop_agent.agent.llm.openai_compat_provider import (
            OpenAICompatProvider,
        )
        from ai_desktop_agent.agent.state import Goal, Subtask

        with patch("openai.AsyncOpenAI", autospec=True):
            provider = OpenAICompatProvider(api_key="k")
        import json as _json

        choice = MagicMock()
        choice.message.content = _json.dumps(
            {
                "action_type": "subtask_complete",
                "params": {"reasoning": "done", ", ": "?"},
                "expected_effect": "done",
                "confidence": 0.9,
                "reasoning": "done",
            }
        )
        provider._client.chat.completions.create = AsyncMock(
            return_value=MagicMock(choices=[choice])
        )
        ss = valid_screenshot()
        result = await provider.decide_next_action(
            Goal(description="t"), Subtask(id="s", description="d"), [], ss
        )
        assert result.action.action_type.value == "subtask_complete"


class TestTokenUsage:
    """トークン使用量の記録テスト。"""

    @staticmethod
    def _provider():
        from unittest.mock import patch

        from ai_desktop_agent.agent.llm.openai_compat_provider import (
            OpenAICompatProvider,
        )

        with patch(
            "ai_desktop_agent.agent.llm.chat_transport.AsyncOpenAI",
            autospec=True,
        ):
            return OpenAICompatProvider(api_key="k")

    def test_record_usage_accumulates(self):
        from unittest.mock import MagicMock

        provider = self._provider()

        usage = MagicMock(prompt_tokens=100, completion_tokens=20)
        provider._record_usage(MagicMock(usage=usage))
        provider._record_usage(MagicMock(usage=usage))
        assert provider.total_prompt_tokens == 200
        assert provider.total_completion_tokens == 40
        assert provider.total_tokens == 240

    def test_record_usage_missing_is_safe(self):
        from unittest.mock import MagicMock

        provider = self._provider()
        provider._record_usage(MagicMock(usage=None))
        provider._record_usage(object())
        assert provider.total_tokens == 0


class TestEmptyRetry:
    """空応答の一時不調吸収テスト。"""

    @staticmethod
    def _resp(content: str):
        from unittest.mock import MagicMock

        choice = MagicMock()
        choice.message.content = content
        return MagicMock(choices=[choice])

    @pytest.mark.asyncio
    async def test_empty_then_success(self, provider_retry_sleep):
        """2回空応答の後に正常応答が来れば決定が返る。"""
        from unittest.mock import AsyncMock, patch

        from ai_desktop_agent.agent.llm.openai_compat_provider import (
            OpenAICompatProvider,
        )

        with patch("openai.AsyncOpenAI", autospec=True):
            provider = OpenAICompatProvider(api_key="k")
        provider._client.chat.completions.create = AsyncMock(
            side_effect=[
                self._resp(""),
                self._resp(""),
                self._resp(
                    '{"action_type": "wait", "params": {"seconds": 1.0}, '
                    '"expected_effect": "wait", "confidence": 1.0, "reasoning": "ok"}'
                ),
            ]
        )
        data = await provider._call("prompt")
        assert data["action_type"] == "wait"
        assert provider._client.chat.completions.create.call_count == 3
        assert [call.args for call in provider_retry_sleep.await_args_list] == [(1.5,), (3.0,)]

    @pytest.mark.asyncio
    async def test_persistent_empty_raises(self, provider_retry_sleep):
        """空応答が続くと上限で打ち切る。"""
        from unittest.mock import AsyncMock, patch

        from ai_desktop_agent.agent.llm.openai_compat_provider import (
            OpenAICompatProvider,
        )

        with patch("openai.AsyncOpenAI", autospec=True):
            provider = OpenAICompatProvider(api_key="k")
        provider._client.chat.completions.create = AsyncMock(return_value=self._resp(""))
        with pytest.raises(ValueError, match="空応答"):
            await provider._call("prompt")
        assert provider._client.chat.completions.create.call_count == 3
        assert [call.args for call in provider_retry_sleep.await_args_list] == [(1.5,), (3.0,)]


@pytest.mark.parametrize(
    "base_url, field", [(None, "max_completion_tokens"), ("http://localhost:8000/v1", "max_tokens")]
)
@pytest.mark.parametrize("limit", [None, 900])
async def test_only_explicit_limit_sent_even_after_truncation(
    provider_retry_sleep, base_url, field, limit
):
    from ai_desktop_agent.agent.llm.response_schemas import _SCHEMA_DECOMPOSE

    provider = OpenAICompatProvider(
        model="gpt-6.2-sol", api_key="test-key", max_tokens=limit, base_url=base_url
    )
    truncated = TestEmptyRetry._resp('{"subtasks":')
    truncated.choices[0].finish_reason = "length"
    send = AsyncMock(side_effect=[truncated, TestEmptyRetry._resp('{"subtasks":[]}')])
    provider._client.chat.completions.create = send
    try:
        assert await provider._call("plan", _SCHEMA_DECOMPOSE) == {"subtasks": []}
        assert send.await_count == 2
        for call in send.await_args_list:
            limits = {
                k: v for k, v in call.kwargs.items() if k in {"max_tokens", "max_completion_tokens"}
            }
            assert limits == ({} if limit is None else {field: limit})
    finally:
        await provider.aclose()


async def test_reground_invalid_click_in_current_frame(monkeypatch):
    from ai_desktop_agent.vm.screen_text import ScreenWord

    words = [ScreenWord("Open", 110, 40), ScreenWord("Open", 110, 90)]
    monkeypatch.setattr(
        "ai_desktop_agent.agent.llm.openai_compat_provider.read_screen_words", lambda _: words
    )
    with patch("openai.AsyncOpenAI", autospec=True):
        provider = OpenAICompatProvider(api_key="test-key")
    provider._call = AsyncMock(
        side_effect=[
            {"action_type": "left_click", "params": {"x": 4000, "y": 4000}},
            {"action_type": "click_word", "params": {"id": 2}},
        ]
    )
    result = await provider.decide_next_action(
        Goal("Open the second row"), Subtask("s", "Open"), [], valid_screenshot()
    )
    assert result.action == Action(ActionType.LEFT_CLICK, {"x": 110, "y": 90})
    first, second = provider._call.await_args_list
    assert first.kwargs["image_bytes"] == second.kwargs["image_bytes"]
    assert "2: (110,90) Open" in second.args[0]
    assert "画像の外" in second.args[0]


async def test_invalid_word_does_not_click_another_row(monkeypatch):
    monkeypatch.setattr(
        "ai_desktop_agent.agent.llm.openai_compat_provider.read_screen_words", lambda _: []
    )
    with patch("openai.AsyncOpenAI", autospec=True):
        provider = OpenAICompatProvider(api_key="test-key")
    provider._call = AsyncMock(return_value={"action_type": "click_word", "params": {"id": 0}})
    with pytest.raises(ValueError, match="文字番号"):
        await provider.decide_next_action(
            Goal("open"), Subtask("s", "open"), [], valid_screenshot()
        )
    assert provider._call.await_count == 2
