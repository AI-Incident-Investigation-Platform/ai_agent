import asyncio
import json
import multiprocessing
import os

import pytest
from mcp import types
from terminal_demo import demo_request, serve_mcp, tool_result

from ai_agent.application.services.run_worker import RunWorker
from ai_agent.llm.types import ChatCompletion
from ai_agent.mcp.safe_tools import SCHEMAS
from ai_agent.persistence.checkpoints import (
    connect_checkpointer,
    investigation_checkpoint_config,
)

TRACE = "trace-payment-17"
AT = "2026-10-19T14:35:08Z"


class RetryModel:
    def __init__(self, *, crash=False):
        self.crash = crash

    async def chat(self, messages, *, response_schema=None):
        data = json.loads(messages[-1].content)
        if "scope" not in data:
            return ChatCompletion(
                json.dumps({"symptom_evidence_ids": [data["evidence"][0]["id"]]})
            )
        count = len(data["observations"])
        if self.crash and count == 4:
            os._exit(73)
        if count < 4 and "duplicate_action" not in data:
            query = ("error", "failed", "exception", "failure")[count]
            name, args = "search_logs", {"query": query, "limit": 5}
        elif count >= 5 and "duplicate_action" in data:
            return ChatCompletion('{"kind":"finish","reason":"Trace unavailable"}')
        else:
            name, args = "get_trace", {"trace_id": TRACE}
        return ChatCompletion(
            json.dumps({"kind": "action", "name": name, "arguments": args})
        )


def run_until_crash(settings):
    asyncio.run(RunWorker(settings, model=RetryModel(crash=True)).run_once())


@pytest.mark.parametrize("recovered", [False, True])
def test_timeout_retry_after_worker_crash(persisted_settings, recovered):
    calls = []
    run = demo_request()
    config = investigation_checkpoint_config(run.investigation_id)

    async def list_tools(_context, _params):
        return types.ListToolsResult(
            tools=[
                types.Tool(name=name, inputSchema=SCHEMAS[name].model_json_schema())
                for name in ("search_logs", "get_trace")
            ]
        )

    async def dispatch(_context, params):
        if params.name == "get_trace":
            calls.append(params.arguments["trace_id"])
            if recovered and calls.count(TRACE) == 2:
                span = {"trace_id": TRACE, "span_id": "span-1", "started_at": AT}
                return tool_result("tempo", TRACE, "Span", [span], observed_at=AT)
            await asyncio.sleep(1)
            return tool_result("tempo", None, "No trace", [], observed_at=AT)
        calls.append(params.arguments["query"])
        item = {
            "log_id": "payment-error",
            "timestamp": AT,
            "service_name": "payment",
            "level": "error",
            "trace_id": TRACE,
            "message": "PaymentError: failed to charge",
        }
        return tool_result("loki", item["log_id"], "Error", [item], observed_at=AT)

    async def scenario():
        async with serve_mcp(list_tools, dispatch) as url:
            settings = persisted_settings.model_copy(
                update={
                    "mcp_url": url,
                    "mcp_call_timeout_seconds": 0.3,
                    "llm_action_mode": "json_schema",
                }
            )
            worker = RunWorker(settings, model=RetryModel())
            registry = worker.registry
            await registry.register(run, str(run.investigation_id))
            child = multiprocessing.get_context("spawn").Process(
                target=run_until_crash, args=(settings,)
            )
            child.start()
            try:
                await asyncio.to_thread(child.join, 15)
                assert child.exitcode == 73
            finally:
                if child.is_alive():
                    child.kill()
                    child.join()
            before = await registry.read(run.investigation_id)
            assert before["status"] == "running"
            async with connect_checkpointer(settings) as saver:
                saved = (await saver.aget_tuple(config)).checkpoint["channel_values"]
                assert saved["tool_calls_count"] == 4
                assert [o["progress"] for o in saved["observations"]] == [
                    True,
                    False,
                    False,
                    False,
                ]
                assert saved["observations"][-1]["error_code"] == "timeout"
                assert calls == ["error", "failed", "exception", TRACE]
                assert await worker.run_once()
                final = (await saver.aget_tuple(config)).checkpoint["channel_values"]
            assert final["tool_calls_count"] == 5
            assert final["observations"][-1]["error_code"] == (
                None if recovered else "timeout"
            )
            assert final["evidence"][:1] == saved["evidence"]
            assert calls == ["error", "failed", "exception", TRACE, TRACE]
            after = await registry.read(run.investigation_id)
            assert after["deadline_at"] == before["deadline_at"]
            assert after["started_at"] == before["started_at"]
            assert after["status"] == "inconclusive"
            assert len(after["result"]["evidence"]) == (2 if recovered else 1)
            gaps = after["result"]["report"]["limitations"]
            assert (
                any("get_trace" in gap and "не ответил" in gap for gap in gaps)
                is not recovered
            )
            assert not await worker.run_once()

    asyncio.run(scenario())
