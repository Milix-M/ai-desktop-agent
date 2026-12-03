"""Send budgeted requests to OpenAI-compatible chat endpoints."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import math
import os
import re
import time
from datetime import UTC
from email.utils import parsedate_to_datetime
from typing import Any

from openai import APIResponseValidationError, AsyncOpenAI

from ai_desktop_agent.agent.budget import TaskLimitError, model_request
from ai_desktop_agent.agent.llm.base import ModelResponseError
from ai_desktop_agent.privacy import (
    install_log_redaction,
    protect,
    protect_url,
    redact,
    redact_data,
)
from ai_desktop_agent.vm.async_io import run_display_call

from .prompts import _SYSTEM_PROMPT
from .response_parsing import parse_json

logger = logging.getLogger(__name__)

MAX_RETRY_WAIT_SECONDS = 60


class ChatCompletionTransport:
    """Own the SDK client, retries, and token accounting for one session."""

    def __init__(
        self,
        model: str = "gpt-4o",
        api_key: str | None = None,
        max_tokens: int | None = None,
        temperature: float = 0.0,
        base_url: str | None = None,
        default_headers: dict[str, str] | None = None,
        session_id: str | None = None,
        timeout: float = 120.0,
    ) -> None:
        self._model = model
        self._max_tokens = max_tokens
        self._temperature = temperature
        # 会話単位ID（OpenCode Go の x-opencode-session 用）。
        # タスクごとに TaskSession が設定する。
        self.session_id = session_id
        # 累積トークン使用量（可観測性用）
        self.total_prompt_tokens = 0
        self.total_completion_tokens = 0
        self.call_count = 0

        api_key = api_key or os.environ.get("OPENAI_API_KEY") or "***"
        protect(api_key)
        if base_url:
            protect_url(base_url)
        for name, value in (default_headers or {}).items():
            if any(word in name.lower() for word in ("authorization", "key", "token")):
                protect(value)
                protect(value.removeprefix("Bearer ").removeprefix("Basic "))
        install_log_redaction()
        # Retries belong to _call so every real send is counted by the task budget.
        client_kwargs: dict[str, Any] = {"api_key": api_key, "timeout": timeout, "max_retries": 0}
        if base_url:
            client_kwargs["base_url"] = base_url
        if default_headers:
            client_kwargs["default_headers"] = default_headers
        self._client = AsyncOpenAI(**client_kwargs)
        # structured output (response_format) が使えるかどうか。
        # 非対応エラーが出たら False に倒し、通常JSONモードで続行する。
        self._structured_output = True
        self._completion_limit_only = self._client.base_url.host == "api.openai.com" and (
            model == "gpt-5" or model.startswith(("gpt-5.", "gpt-5-", "gpt-6.", "gpt-6-"))
        )

    async def aclose(self) -> None:
        await self._client.close()

    async def _call(
        self,
        prompt: str,
        json_schema: dict[str, Any] | None = None,
        image_bytes: bytes | None = None,
        system_prompt: str | None = None,
        prior_frames: tuple[bytes, ...] = (),
    ) -> dict[str, Any]:
        """OpenAI API を呼び出し、JSON 応答を返す。

        structured output (response_format) に対応していないモデルでは
        400系エラーになるため、その場合は通常JSONモード（スキーマ指示を
        プロンプトに追記＋応答テキストからJSON抽出）に自動フォールバックする。
        画像は同一解像度のJPEG（q80）に変換して送る。座標系は変わらないまま
        ペイロードを約1/4に削減し、応答速度とコストを改善する。
        """
        prompt = redact(prompt)
        system_prompt = redact(system_prompt or _SYSTEM_PROMPT)
        # メッセージ構築（座標精度のため detail: high で原解像度を維持）
        images = []
        frames = (*prior_frames, image_bytes) if image_bytes is not None else prior_frames
        for frame in frames:
            encoded_image = await run_display_call(self._to_jpeg, frame)
            b64 = base64.b64encode(encoded_image).decode("ascii")
            images.append(
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:image/jpeg;base64,{b64}",
                        "detail": "high",
                    },
                }
            )
        user_prompt = prompt

        use_schema = bool(json_schema) and self._structured_output
        if json_schema and not use_schema:
            # 既に非対応と判明している場合は最初からJSON指示付きで呼ぶ
            user_prompt = self._with_json_instruction(prompt, json_schema)

        max_retries = 3
        empty_count = 0
        operation = json_schema["name"] if json_schema else "json"
        for attempt in range(max_retries):
            try:
                kwargs: dict[str, Any] = {
                    "model": self._model,
                    "messages": [
                        {"role": "system", "content": system_prompt or _SYSTEM_PROMPT},
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": user_prompt},
                                *images,
                            ]
                            if images
                            else user_prompt,
                        },
                    ],
                }
                if self._max_tokens is not None:
                    field = "max_completion_tokens" if self._completion_limit_only else "max_tokens"
                    kwargs[field] = self._max_tokens
                if not self._completion_limit_only:
                    kwargs["temperature"] = self._temperature
                if use_schema:
                    kwargs["response_format"] = {
                        "type": "json_schema",
                        "json_schema": json_schema,
                    }
                if self.session_id:
                    kwargs["extra_headers"] = {"x-opencode-session": self.session_id}

                async with model_request() as budget:
                    self.call_count += 1
                    try:
                        response = await self._client.chat.completions.create(**kwargs)
                    except (json.JSONDecodeError, APIResponseValidationError):
                        if budget is not None:
                            budget.record_usage(None)
                        raise
                    self._record_usage(response)
                    if budget is not None:
                        budget.record_usage(getattr(response, "usage", None))
                choice = response.choices[0]
                text = choice.message.content or ""
                reason = getattr(choice, "finish_reason", None)
                if reason == "length" or not text:
                    usage = getattr(response, "usage", None)
                    details = getattr(usage, "completion_tokens_details", None)
                    logger.warning(
                        "Incomplete model response: operation=%s finish_reason=%s "
                        "limit=%s completion_tokens=%s reasoning_tokens=%s",
                        operation,
                        reason,
                        self._max_tokens,
                        getattr(usage, "completion_tokens", None),
                        getattr(details, "reasoning_tokens", None),
                    )
                    if reason == "length":
                        raise ValueError("モデルが出力上限に到達しました")
                    empty_count += 1
                    raise ValueError("応答が空です")

                return redact_data(parse_json(text))

            except TaskLimitError:
                raise
            except (json.JSONDecodeError, ValueError) as e:
                logger.warning(
                    "API 応答のパースに失敗 (attempt %d/%d): %s",
                    attempt + 1,
                    max_retries,
                    e,
                )
                if attempt == max_retries - 1:
                    if empty_count >= max_retries:
                        raise ModelResponseError(
                            "応答が空です（空応答が連続）。終了理由は診断ログを確認してください"
                        ) from e
                    raise ModelResponseError(str(e)) from e
                # 一時不調の可能性があるため待ってから再試行する
                await asyncio.sleep(1.5 * (attempt + 1))
            except Exception as e:
                if use_schema and self._is_unsupported_error(e):
                    logger.warning(
                        "structured output 非対応のため通常JSONモードに切替: %s",
                        e,
                    )
                    self._structured_output = False
                    if attempt == max_retries - 1 or self._retry_directive(e) == "false":
                        raise
                    delay = self._retry_delay(e, 0)
                    if delay is None:
                        raise
                    use_schema = False
                    user_prompt = self._with_json_instruction(prompt, json_schema)
                    if delay:
                        await asyncio.sleep(delay)
                    continue
                logger.exception("API 呼び出しエラー (attempt %d/%d)", attempt + 1, max_retries)
                if not self._is_retryable_error(e) or attempt == max_retries - 1:
                    raise
                delay = self._retry_delay(e, 1.5 * (attempt + 1))
                if delay is None:
                    raise
                await asyncio.sleep(delay)

    @staticmethod
    def _to_jpeg(image_bytes: bytes, quality: int = 80) -> bytes:
        """PNG画像を同一解像度のJPEGに変換する（座標系不変・軽量化）。

        変換に失敗したら、不正な形式の画像を送信する前に拒否する。
        """
        try:
            import io

            from PIL import Image

            with Image.open(io.BytesIO(image_bytes)) as img:
                buf = io.BytesIO()
                img.convert("RGB").save(buf, format="JPEG", quality=quality)
                return buf.getvalue()
        except Exception as error:
            raise ValueError("画面画像をJPEGに変換できません") from error

    @staticmethod
    def _is_unsupported_error(e: Exception) -> bool:
        """response_format 非対応を示すエラーかどうかを判定する。

        401（認証）や429（レート制限）はフォールバック対象外とし、
        400/404/422で対象パラメータの非対応を確認できた場合だけ切り替える。
        """
        if getattr(e, "status_code", None) not in (400, 404, 422):
            return False
        param = getattr(e, "param", None)
        schema_params = ("response_format", "response_format.type", "response_format.json_schema")
        if param is not None and param not in schema_params:
            return False
        code = getattr(e, "code", None)
        if code == "invalid_json_schema":
            return False
        if param in schema_params and code in (
            "unsupported_parameter",
            "unsupported_value",
            "not_supported",
        ):
            return True
        body = getattr(e, "body", None)
        message = body.get("message") if isinstance(body, dict) else str(e)
        if not isinstance(message, str):
            return False
        feature = r"(?:\bresponse_format\b|\bjson_schema\b)"
        before = r"(?:does not support|doesn't support|unsupported|unrecognized|unknown)"
        between = r"(?:\s+(?:the|parameter|field|format|type|value))*[\s'\"`:.=-]*"
        after = (
            r"[\s'\"`:.()=-]*(?:(?:is|are)\s+)?"
            r"(?:not (?:supported|available|implemented)|unsupported)"
        )
        return re.search(f"{before}{between}{feature}|{feature}{after}", message, re.I) is not None

    @staticmethod
    def _retry_directive(error: Exception) -> str | None:
        headers = getattr(getattr(error, "response", None), "headers", {})
        return headers.get("x-should-retry")

    @classmethod
    def _is_retryable_error(cls, error: Exception) -> bool:
        directive = cls._retry_directive(error)
        if directive in ("true", "false"):
            return directive == "true"
        status = getattr(error, "status_code", None)
        return status is None or status in (408, 409, 429) or status >= 500

    @staticmethod
    def _retry_delay(error: Exception, default: float) -> float | None:
        """Return the requested wait, or stop rather than retry before a long cooldown."""
        headers = getattr(getattr(error, "response", None), "headers", {})
        for name, scale in (("retry-after-ms", 0.001), ("retry-after", 1)):
            try:
                delay = float(headers.get(name)) * scale
            except (TypeError, ValueError):
                continue
            if math.isfinite(delay) and delay >= 0:
                return delay if delay <= MAX_RETRY_WAIT_SECONDS else None
        try:
            date = parsedate_to_datetime(headers.get("retry-after"))
            if date.tzinfo is None:
                date = date.replace(tzinfo=UTC)
            delay = max(0, date.timestamp() - time.time())
        except (TypeError, ValueError, OverflowError):
            return default
        return delay if delay <= MAX_RETRY_WAIT_SECONDS else None

    def _record_usage(self, response: Any) -> None:
        """API応答のトークン使用量を累積する（可観測性用）。"""
        try:
            usage = getattr(response, "usage", None)
            if usage is None:
                return
            prompt = getattr(usage, "prompt_tokens", None)
            completion = getattr(usage, "completion_tokens", None)
            if any(
                isinstance(value, bool) or not isinstance(value, int) or value < 0
                for value in (prompt, completion)
            ):
                return
            self.total_prompt_tokens += prompt
            self.total_completion_tokens += completion
        except Exception:
            logger.debug("使用量記録に失敗", exc_info=True)

    @property
    def total_tokens(self) -> int:
        """累積トークン数の合計。"""
        return self.total_prompt_tokens + self.total_completion_tokens

    @staticmethod
    def _with_json_instruction(prompt: str, json_schema: dict[str, Any]) -> str:
        """response_format の代わりにプロンプトへJSON指示を追記する。"""
        instruction = (
            "\n\n必ずJSONオブジェクトのみで返答してください"
            "（前後の説明文やコードフェンスは禁止）。"
            "以下のJSONスキーマに従うこと:\n" + json.dumps(json_schema, ensure_ascii=False)
        )
        return prompt + instruction
