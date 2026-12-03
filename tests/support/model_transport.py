import httpx
from openai import AsyncOpenAI

from ai_desktop_agent.agent.llm.openai_compat_provider import OpenAICompatProvider


def completion(content="{}", usage=True):
    result = {
        "id": "budget-test",
        "object": "chat.completion",
        "created": 1,
        "model": "local-test-model",
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": content},
            }
        ],
    }
    if usage:
        result["usage"] = {"prompt_tokens": 4, "completion_tokens": 1, "total_tokens": 5}
    return httpx.Response(200, json=result)


async def llm_with_transport(handler):
    provider = OpenAICompatProvider(api_key="local-test-key")
    await provider._client.close()
    provider._client = AsyncOpenAI(
        api_key="local-test-key",
        base_url="http://model.test/v1",
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    return provider
