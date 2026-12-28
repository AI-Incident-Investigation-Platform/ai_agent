import asyncio
import json

import httpx
import pytest

from ai_agent.core.config import Settings
from ai_agent.core.logging import JsonFormatter
from ai_agent.llm.errors import (
    LLMHTTPError,
    LLMResponseError,
    LLMTimeoutError,
    LLMTransportError,
)
from ai_agent.llm.providers.llama_cpp import LlamaCppProvider
from ai_agent.llm.types import ChatMessage, ToolCall


def test_chat_uses_openai_compatible_endpoint():
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200, json={"choices": [{"message": {"role": "assistant", "content": "ok"}}]}
        )

    settings = Settings(_env_file=None, llm_model="local-model")

    async def call_chat():
        async with httpx.AsyncClient(
            base_url="http://localhost:8080/v1/", transport=httpx.MockTransport(respond)
        ) as client:
            return await LlamaCppProvider(settings, client).chat(
                [ChatMessage("user", "hello")]
            )

    result = asyncio.run(call_chat())

    assert result.content == "ok"
    assert requests[0].url.path == "/v1/chat/completions"
    assert json.loads(requests[0].content) == {
        "model": "local-model",
        "messages": [{"role": "user", "content": "hello"}],
        "temperature": 0,
        "max_tokens": 512,
        "stream": False,
    }


def test_provider_can_be_created_without_connecting_to_server():
    provider = LlamaCppProvider(Settings(_env_file=None))
    assert provider is not None


def test_llm_failure_log_has_status_and_duration_without_prompt_or_response(caplog):

    def respond(_request):
        return httpx.Response(503, text="private-model-response")

    async def call_chat():
        async with httpx.AsyncClient(
            base_url="http://localhost:8080/v1/", transport=httpx.MockTransport(respond)
        ) as client:
            await LlamaCppProvider(Settings(_env_file=None), client).chat(
                [ChatMessage("user", "private-model-prompt")]
            )

    with pytest.raises(LLMHTTPError):
        asyncio.run(call_chat())
    record = next(item for item in caplog.records if item.message == "llm.request")
    line = JsonFormatter().format(record)
    logged = json.loads(line)
    assert logged["status_code"] == 503
    assert logged["duration_ms"] >= 0
    assert logged["outcome"] == "error"
    assert "private-model" not in line


def test_chat_requests_a_constrained_json_object():
    schema = {"type": "object", "additionalProperties": False}

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["response_format"] == {"type": "json_object", "schema": schema}
        assert "tools" not in body
        return httpx.Response(
            200, json={"choices": [{"message": {"role": "assistant", "content": "{}"}}]}
        )

    async def call_chat():
        async with httpx.AsyncClient(
            base_url="http://localhost:8080/v1/", transport=httpx.MockTransport(respond)
        ) as client:
            return await LlamaCppProvider(Settings(_env_file=None), client).chat(
                [ChatMessage("user", "Return an object")], response_schema=schema
            )

    assert asyncio.run(call_chat()).content == "{}"


def test_chat_preserves_system_user_and_assistant_messages():
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(
            200, json={"choices": [{"message": {"role": "assistant", "content": "ok"}}]}
        )

    async def call_chat():
        async with httpx.AsyncClient(
            base_url="http://localhost:8080/v1/", transport=httpx.MockTransport(respond)
        ) as client:
            return await LlamaCppProvider(Settings(_env_file=None), client).chat(
                [
                    ChatMessage("system", "Use only given facts."),
                    ChatMessage("user", "What next?"),
                    ChatMessage("assistant", "Check logs."),
                ]
            )

    assert asyncio.run(call_chat()).content == "ok"
    assert json.loads(requests[0].content)["messages"] == [
        {"role": "system", "content": "Use only given facts."},
        {"role": "user", "content": "What next?"},
        {"role": "assistant", "content": "Check logs."},
    ]


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (httpx.Response(503), LLMHTTPError),
        (httpx.Response(200, json={"choices": []}), LLMResponseError),
        (
            httpx.Response(
                200,
                json={"choices": [{"message": {"role": "assistant", "content": ""}}]},
            ),
            LLMResponseError,
        ),
        (
            httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]}),
            LLMResponseError,
        ),
        (
            httpx.Response(
                200,
                json={"choices": [{"message": {"role": "user", "content": "ok"}}]},
            ),
            LLMResponseError,
        ),
        (httpx.Response(200, json={"choices": "not a list"}), LLMResponseError),
        (httpx.Response(200, content=b"not json"), LLMResponseError),
        (
            httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "function": {
                                            "name": "lookup_status",
                                            "arguments": "not json",
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            ),
            LLMResponseError,
        ),
        (
            httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {"role": "assistant", "content": "partial"},
                            "finish_reason": "length",
                        }
                    ]
                },
            ),
            LLMResponseError,
        ),
    ],
)
def test_chat_reports_server_and_response_errors(response, expected):
    async def call_chat():
        async with httpx.AsyncClient(
            base_url="http://localhost:8080/v1/",
            transport=httpx.MockTransport(lambda _: response),
        ) as client:
            await LlamaCppProvider(Settings(_env_file=None), client).chat(
                [ChatMessage("user", "hello")]
            )

    with pytest.raises(expected) as error:
        asyncio.run(call_chat())
    if expected is LLMHTTPError:
        assert error.value.status_code == 503


def test_chat_reports_transport_error():
    def fail(request):
        raise httpx.ConnectError("connection refused", request=request)

    async def call_chat():
        async with httpx.AsyncClient(
            base_url="http://localhost:8080/v1/", transport=httpx.MockTransport(fail)
        ) as client:
            await LlamaCppProvider(Settings(_env_file=None), client).chat(
                [ChatMessage("user", "hello")]
            )

    with pytest.raises(LLMTransportError):
        asyncio.run(call_chat())


def test_chat_reports_deadline(caplog):
    async def slow(_request):
        await asyncio.sleep(0.05)
        return httpx.Response(200)

    async def call_chat():
        async with httpx.AsyncClient(
            base_url="http://localhost:8080/v1/",
            transport=httpx.MockTransport(slow),
        ) as client:
            settings = Settings(_env_file=None, llm_timeout_seconds=0.001)
            await LlamaCppProvider(settings, client).chat(
                [ChatMessage("user", "hello")]
            )

    with pytest.raises(LLMTimeoutError):
        asyncio.run(call_chat())
    record = next(item for item in caplog.records if item.message == "llm.request")
    assert record.outcome == "error"
    assert record.error_type == "LLMTimeoutError"


def test_chat_preserves_structured_tool_call_without_executing_it():
    response = httpx.Response(
        200,
        json={
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "function": {
                                    "name": "lookup_status",
                                    "arguments": '{"incident_id":"inc-1"}',
                                },
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ]
        },
    )

    requests = []

    def respond(request):
        requests.append(request)
        return response

    async def call_chat():
        async with httpx.AsyncClient(
            base_url="http://localhost:8080/v1/",
            transport=httpx.MockTransport(respond),
        ) as client:
            return await LlamaCppProvider(Settings(_env_file=None), client).chat(
                [ChatMessage("user", "hello")],
                tools=[
                    {
                        "type": "function",
                        "function": {"name": "lookup_status", "parameters": {}},
                    }
                ],
            )

    completion = asyncio.run(call_chat())
    assert completion.content is None
    assert completion.tool_calls[0].name == "lookup_status"
    assert completion.tool_calls[0].arguments == {"incident_id": "inc-1"}
    assert json.loads(requests[0].content)["tools"][0]["function"]["name"] == (
        "lookup_status"
    )


def test_chat_serializes_native_tool_exchange():
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        return httpx.Response(
            200, json={"choices": [{"message": {"role": "assistant", "content": "ok"}}]}
        )

    async def call_chat():
        async with httpx.AsyncClient(
            base_url="http://localhost:8080/v1/", transport=httpx.MockTransport(respond)
        ) as client:
            return await LlamaCppProvider(Settings(_env_file=None), client).chat(
                [
                    ChatMessage("user", "Check logs"),
                    ChatMessage(
                        "assistant",
                        None,
                        tool_calls=(ToolCall("call_1", "search_logs", {"limit": 3}),),
                    ),
                    ChatMessage("tool", '{"status":"ok"}', tool_call_id="call_1"),
                ]
            )

    assert asyncio.run(call_chat()).content == "ok"
    assert requests[0]["messages"] == [
        {"role": "user", "content": "Check logs"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "search_logs", "arguments": '{"limit": 3}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": '{"status":"ok"}'},
    ]


def test_chat_accepts_object_arguments_from_llama_server():
    response = httpx.Response(
        200,
        json={
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "function": {
                                    "name": "search_logs",
                                    "arguments": {"limit": 3},
                                },
                            }
                        ],
                    }
                }
            ]
        },
    )

    async def call_chat():
        async with httpx.AsyncClient(
            base_url="http://localhost:8080/v1/",
            transport=httpx.MockTransport(lambda _: response),
        ) as client:
            return await LlamaCppProvider(Settings(_env_file=None), client).chat(
                [ChatMessage("user", "Check logs")]
            )

    assert asyncio.run(call_chat()).tool_calls == (
        ToolCall("call_1", "search_logs", {"limit": 3}),
    )


@pytest.mark.parametrize("sizes", [(12,), (13, 12), (13, 13), (None,)])
def test_context_counts_template_and_reserves_output(sizes):
    from ai_agent.agent.model_decisions import _decision_message

    payload = {
        "scope": {"project_id": "p"},
        "observations": [1, 2, 3],
        "evidence": [{"id": "e", "summary": "fact", "excerpt": "raw"}],
        "untrusted_knowledge": [{"text": "old incident"}],
        "open_questions": ["check database"],
    }
    message = _decision_message(payload)
    requests = []
    sizes_iter = iter(sizes)

    def respond(request):
        body = json.loads(request.content)
        requests.append(request.url.path)
        if request.url.path == "/apply-template":
            assert body["tools"] == [{"type": "function"}]
            return httpx.Response(200, json={"prompt": "formatted"})
        if request.url.path == "/tokenize":
            assert body["content"] == "formatted"
            size = next(sizes_iter)
            return httpx.Response(200, json={"tokens": [1] * size if size else None})
        assert request.url.path == "/v1/chat/completions"
        data = json.loads(body["messages"][-1]["content"])
        if len(sizes) == 1:
            assert data == payload
        else:
            assert data["scope"] == payload["scope"]
            assert data["evidence"] == [{"id": "e", "summary": "fact"}]
            assert data["observations"] == [2, 3]
            assert data["open_questions"] == payload["open_questions"]
            assert "untrusted_knowledge" not in data
        return httpx.Response(
            200, json={"choices": [{"message": {"role": "assistant", "content": "ok"}}]}
        )

    async def chat():
        settings = Settings(llm_context_tokens=20, llm_max_tokens=8)
        async with httpx.AsyncClient(
            base_url="http://localhost/v1/", transport=httpx.MockTransport(respond)
        ) as client:
            return await LlamaCppProvider(settings, client).chat(
                [message], tools=[{"type": "function"}]
            )

    if sizes[-1] == 12:
        assert asyncio.run(chat()).content == "ok"
    else:
        with pytest.raises(LLMResponseError):
            asyncio.run(chat())
        assert "/v1/chat/completions" not in requests
    assert requests.count("/tokenize") == len(sizes)
    assert json.loads(message.content) == payload
