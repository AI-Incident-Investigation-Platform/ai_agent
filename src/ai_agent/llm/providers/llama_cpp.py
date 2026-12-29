import asyncio
import json
import logging
from collections.abc import Sequence
from typing import Literal

import httpx
from pydantic import BaseModel, Field, ValidationError

from ai_agent.core.config import Settings
from ai_agent.core.logging import timed_event
from ai_agent.llm.errors import (
    LLMContextError,
    LLMHTTPError,
    LLMResponseError,
    LLMTimeoutError,
    LLMTransportError,
)
from ai_agent.llm.types import ChatCompletion, ChatMessage, ToolCall

logger = logging.getLogger(__name__)


class _FunctionCall(BaseModel):
    name: str = Field(min_length=1)
    arguments: str | dict[str, object]


class _ResponseToolCall(BaseModel):
    id: str = Field(min_length=1)
    type: Literal["function"] = "function"
    function: _FunctionCall


class _ResponseMessage(BaseModel):
    role: Literal["assistant"]
    content: str | None = None
    tool_calls: list[_ResponseToolCall] | None = None


class _ResponseChoice(BaseModel):
    message: _ResponseMessage
    finish_reason: str | None = None


class _ChatResponse(BaseModel):
    choices: list[_ResponseChoice] = Field(min_length=1)


class LlamaCppProvider:
    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None):
        self._settings = settings
        self._client = client

    async def chat(
        self,
        messages: Sequence[ChatMessage],
        *,
        tools: Sequence[dict[str, object]] | None = None,
        response_schema: dict[str, object] | None = None,
    ) -> ChatCompletion:
        if not messages:
            raise ValueError("At least one chat message is required")

        payload = {
            "model": self._settings.llm_model,
            "messages": [self._serialize_message(message) for message in messages],
            "temperature": self._settings.llm_temperature,
            "max_tokens": self._settings.llm_max_tokens,
            "stream": False,
        }
        if tools is not None:
            payload["tools"] = list(tools)
        if response_schema is not None:
            if tools is not None:
                raise ValueError("JSON schema and native tools are mutually exclusive")
            payload["response_format"] = {
                "type": "json_object",
                "schema": response_schema,
            }
        with timed_event(logger, "llm.request") as event:
            try:
                async with asyncio.timeout(self._settings.llm_timeout_seconds):
                    if self._client is not None:
                        return await self._request(
                            self._client, payload, event, messages[-1]
                        )
                    timeout = httpx.Timeout(
                        self._settings.llm_timeout_seconds,
                        connect=self._settings.llm_connect_timeout_seconds,
                    )
                    async with httpx.AsyncClient(
                        base_url=self._settings.llm_base_url.rstrip("/") + "/",
                        timeout=timeout,
                    ) as client:
                        return await self._request(client, payload, event, messages[-1])
            except (TimeoutError, httpx.TimeoutException) as exc:
                raise LLMTimeoutError("Local inference request timed out") from exc
            except httpx.HTTPStatusError as exc:
                raise LLMHTTPError(exc.response.status_code) from exc
            except httpx.RequestError as exc:
                raise LLMTransportError(
                    "Local inference server is unavailable"
                ) from exc

    @staticmethod
    def _serialize_message(message: ChatMessage) -> dict[str, object]:
        if message.role == "tool":
            if (
                not message.tool_call_id
                or message.content is None
                or message.tool_calls
            ):
                raise ValueError("Tool messages require a call ID and content")
            return {
                "role": "tool",
                "tool_call_id": message.tool_call_id,
                "content": message.content,
            }
        if message.tool_call_id or (message.tool_calls and message.role != "assistant"):
            raise ValueError("Only assistant messages may contain tool calls")
        if message.content is None and not message.tool_calls:
            raise ValueError("Messages without tool calls require content")
        result: dict[str, object] = {"role": message.role, "content": message.content}
        if message.tool_calls:
            result["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.name,
                        "arguments": json.dumps(call.arguments),
                    },
                }
                for call in message.tool_calls
            ]
        return result

    @staticmethod
    async def _count_tokens(client: httpx.AsyncClient, payload: dict) -> int:
        root = str(client.base_url).rstrip("/").removesuffix("/v1")
        template = {k: payload[k] for k in ("messages", "tools") if k in payload}
        response = await client.post(f"{root}/apply-template", json=template)
        response.raise_for_status()
        try:
            prompt = response.json()["prompt"]
            if not isinstance(prompt, str) or not prompt:
                raise ValueError
            response = await client.post(
                f"{root}/tokenize",
                json={"content": prompt, "add_special": False, "parse_special": True},
            )
            response.raise_for_status()
            tokens = response.json()["tokens"]
            if (
                not isinstance(tokens, list)
                or not tokens
                or any(type(t) is not int for t in tokens)
            ):
                raise ValueError
            return len(tokens)
        except ValueError, KeyError, TypeError:
            raise LLMResponseError("Invalid llama.cpp token count") from None

    async def _request(
        self,
        client: httpx.AsyncClient,
        payload: dict,
        event: dict[str, object],
        last: ChatMessage,
    ) -> ChatCompletion:
        if limit := self._settings.llm_context_tokens:
            available = limit - self._settings.llm_max_tokens
            count = await self._count_tokens(client, payload)
            compact = (
                count > available and last.role == "user" and bool(last.compact_content)
            )
            if compact:
                payload["messages"][-1]["content"] = last.compact_content
                count = await self._count_tokens(client, payload)
            event.update(prompt_tokens=count, context_compacted=compact)
            if count > available:
                raise LLMContextError("Prompt exceeds available context")
        response = await client.post("chat/completions", json=payload)
        event.update(
            status_code=response.status_code, response_bytes=len(response.content)
        )
        response.raise_for_status()
        try:
            choice = _ChatResponse.model_validate(response.json()).choices[0]
            message = choice.message
            tool_calls = []
            for item in message.tool_calls or []:
                raw_arguments = item.function.arguments
                arguments = (
                    json.loads(raw_arguments)
                    if isinstance(raw_arguments, str)
                    else raw_arguments
                )
                if not isinstance(arguments, dict):
                    raise ValueError("tool arguments must be an object")
                tool_calls.append(ToolCall(item.id, item.function.name, arguments))
            finish_reason = choice.finish_reason
            if finish_reason == "length":
                raise LLMResponseError("Local inference output was truncated")
            if not message.content and not tool_calls:
                raise LLMResponseError("Local inference returned no content")
            return ChatCompletion(message.content, tuple(tool_calls), finish_reason)
        except (ValidationError, ValueError) as exc:
            raise LLMResponseError("Invalid local inference response") from exc
