import asyncio
import json
from pathlib import Path

import pytest

from ai_agent.agent.model_decisions import ModelDecisions
from ai_agent.application.contracts import StartAIRequest
from ai_agent.application.mappers import to_graph_state
from ai_agent.llm.errors import LLMResponseError
from ai_agent.llm.types import ChatCompletion
from ai_agent.mcp.safe_tools import SearchLogsArgs

EXAMPLE = (
    Path(__file__).resolve().parents[3]
    / "docs/contracts/examples/ai-start.request.json"
)


@pytest.mark.parametrize("extra_args", [{}, {"project_id": "untrusted-project"}])
def test_schema_mode_binds_scope_and_rejects_model_scope_overrides(extra_args):
    state = to_graph_state(StartAIRequest.model_validate_json(EXAMPLE.read_text()))

    class Model:
        async def chat(self, messages, *, tools=None, response_schema=None):
            assert tools is None
            action_schema = response_schema["oneOf"][0]
            assert action_schema["properties"]["name"] == {"const": "search_logs"}
            args = action_schema["properties"]["arguments"]["properties"]
            assert "project_id" not in args
            return ChatCompletion(
                json.dumps(
                    {
                        "kind": "action",
                        "name": "search_logs",
                        "arguments": {"query": "HTTP 500", "limit": 5, **extra_args},
                    }
                )
            )

    decisions = ModelDecisions(
        Model(), {"search_logs": SearchLogsArgs}, mode="json_schema"
    )
    if extra_args:
        with pytest.raises(LLMResponseError):
            asyncio.run(decisions.decide(state))
        return
    result = asyncio.run(decisions.decide(state))
    assert result.arguments == {
        "project_id": str(state["context"].project_id),
        "environment_id": str(state["context"].environment_id),
        "service_ids": [str(item) for item in state["context"].service_ids],
        "from": "2026-10-19T14:05:00Z",
        "to": "2026-10-19T14:40:00Z",
        "query": "HTTP 500",
        "limit": 5,
    }


@pytest.mark.parametrize("change_query", [True, False])
def test_schema_mode_offers_one_replan_after_duplicate(change_query):
    state = to_graph_state(StartAIRequest.model_validate_json(EXAMPLE.read_text()))
    repeat = json.dumps(
        {
            "kind": "action",
            "name": "search_logs",
            "arguments": {"query": "500", "limit": 1},
        }
    )
    schemas = []

    class Model:
        async def chat(self, messages, *, response_schema=None):
            schemas.append(response_schema)
            if len(schemas) == 3:
                data = json.loads(messages[-1].content)
                assert data["duplicate_action"]["name"] == "search_logs"
                if change_query:
                    return ChatCompletion(repeat.replace("500", "timeout"))
            return ChatCompletion(repeat)

    async def scenario():
        decisions = ModelDecisions(
            Model(), {"search_logs": SearchLogsArgs}, mode="json_schema"
        )
        action = await decisions.decide(state)
        state["action_history"] = [
            action.signature(action.normalized_arguments(SearchLogsArgs))
        ]
        return await decisions.decide(state)

    decision = asyncio.run(scenario())
    if change_query:
        assert decision.arguments["query"] == "timeout"
    else:
        assert decision.kind == "finish"
    assert len(schemas) == 3


@pytest.mark.parametrize("query", ["POOL   Timeout", "payment-service HTTP 500 spike"])
def test_native_search_replans_after_repeated_query(query):
    from ai_agent.agent.decisions import ActionDecision
    from ai_agent.llm.types import ToolCall
    from ai_agent.mcp.retrieval import KnowledgeQuery

    state = to_graph_state(StartAIRequest.model_validate_json(EXAMPLE.read_text()))
    args = {"project_id": str(state["context"].project_id), "query": "pool timeout"}
    previous = ActionDecision(
        kind="action", name="search_docs", tool_call_id="first", arguments=args
    )
    state.update(
        observations=[{"tool_name": "search_logs", "status": "ok"}],
        evidence=[{"id": "log", "summary": "timeout"}],
        hypothesis_history=[
            {
                "check": "logs",
                "outcome": "observed",
                "reason": "timeout",
                "question": None,
                "target": None,
                "follow_up": None,
            }
        ],
        action_history=[previous.signature(args)],
    )
    calls = []

    class Model:
        async def chat(self, messages, *, tools):
            calls.append([tool["function"]["name"] for tool in tools])
            if len(calls) == 1:
                return ChatCompletion(
                    None, (ToolCall("next", "search_docs", args | {"query": query}),)
                )
            return ChatCompletion('{"kind":"finish","reason":"no more checks"}')

    decisions = ModelDecisions(Model(), {"search_docs": KnowledgeQuery})
    assert asyncio.run(decisions.decide(state)).kind == "finish"
    assert len(calls) == 2
    assert calls[0] == ["search_docs"]


def test_release_follow_up_reconsiders_finish_and_binds_service():
    from ai_agent.mcp.safe_tools import RecentDeploymentsArgs

    state = to_graph_state(StartAIRequest.model_validate_json(EXAMPLE.read_text()))
    state["evidence"] = [
        {
            "id": "log",
            "summary": "Startup failed",
            "source": {"metadata": {"diagnostic_fact": "failed_release"}},
        }
    ]
    state["observations"] = [{"tool_name": "search_logs"}]
    tool = "get_recent_deployments"

    class Model:
        async def chat(self, messages, *, response_schema=None):
            data = json.loads(messages[-1].content)
            if "reconsider" not in data:
                return ChatCompletion('{"kind":"finish","reason":"done"}')
            assert data["unverified_source"] == {
                "name": tool,
                "arguments": {"limit": 1},
            }
            return ChatCompletion(
                json.dumps({"kind": "action", **data["unverified_source"]})
            )

    decisions = ModelDecisions(
        Model(), {tool: RecentDeploymentsArgs}, mode="json_schema"
    )
    action = asyncio.run(decisions.decide(state))
    assert action.name == tool
    assert action.arguments["service_id"] == str(state["context"].service_ids[0])
    state["observations"].append({"tool_name": tool})
    assert asyncio.run(decisions.decide(state)).kind == "finish"


def test_model_gets_repeated_errors_as_one_lead_without_losing_evidence():
    from ai_agent.agent.model_decisions import _group_logs

    def log(i, service):
        return {
            "id": str(i),
            "summary": "error",
            "excerpt": f"bad item {i}",
            "source": {
                "source_type": "loki",
                "metadata": {
                    "service": service,
                    "error_name": "UnseenFault",
                    "trace_id": f"trace-{i}",
                },
            },
        }

    records = [log(1, "a"), log(2, "a"), log(3, "b")]
    grouped = _group_logs(records)
    assert [row["id"] for row in grouped] == ["3", "2"]
    assert grouped[-1]["summary"] == "error ×2"
    assert records[1]["summary"] == "error"


def test_unfamiliar_exception_without_stack_suggests_symbol_search():
    from ai_agent.core.config import DeployedSource
    from ai_agent.mcp.safe_tools import CodeSearchArgs, source_schema

    request = StartAIRequest.model_validate_json(EXAMPLE.read_text())
    state = to_graph_state(request)
    source = DeployedSource(
        project_id=request.project_id,
        environment_id=request.environment_id,
        service_id=request.service_ids[0],
        repository="shop/api",
        ref="a" * 40,
    )
    state["evidence"] = [
        {
            "id": "log",
            "summary": "error",
            "source": {
                "metadata": {
                    "trace_id": "trace-1234",
                    "error_name": "billing.MissingRateError",
                }
            },
        }
    ]

    class Model:
        async def chat(self, messages, *, response_schema):
            hint = json.loads(messages[1].content)["unverified_source"]
            return ChatCompletion(json.dumps({"kind": "action", **hint}))

    model = ModelDecisions(
        Model(),
        {
            "github_get_file": source_schema(source),
            "github_search_code": CodeSearchArgs,
        },
        mode="json_schema",
    )
    action = asyncio.run(model.decide(state))
    assert action.name == "github_search_code"
    assert action.arguments["query"] == "MissingRateError"


def test_http_trace_without_metrics_suggests_independent_measurement():
    from ai_agent.mcp.safe_tools import QueryPrometheusArgs

    state = to_graph_state(StartAIRequest.model_validate_json(EXAMPLE.read_text()))
    state["evidence"] = [
        {
            "id": "trace",
            "summary": "failure",
            "source": {"source_type": "tempo", "metadata": {"http_status": 500}},
        }
    ]
    state["observations"] = [{"tool_name": "get_trace"}]

    class Model:
        async def chat(self, messages, *, response_schema):
            hint = json.loads(messages[1].content)["unverified_source"]
            return ChatCompletion(json.dumps({"kind": "action", **hint}))

    model = ModelDecisions(
        Model(), {"query_prometheus": QueryPrometheusArgs}, mode="json_schema"
    )
    action = asyncio.run(model.decide(state))
    assert action.arguments["query_id"] == "http_5xx_rate"


def test_new_trace_remains_available_after_checking_another_request():
    from ai_agent.mcp.safe_tools import GetTraceArgs

    state = to_graph_state(StartAIRequest.model_validate_json(EXAMPLE.read_text()))
    state.update(
        observations=[{"tool_name": "get_trace"}],
        action_history=[json.dumps(["get_trace", {"trace_id": "trace-old"}])],
        evidence=[
            {
                "id": trace,
                "summary": "error",
                "source": {
                    "source_type": "loki",
                    "metadata": {
                        "service": "orders",
                        "error_name": "RateError",
                        "trace_id": trace,
                    },
                },
            }
            for trace in ("trace-new", "trace-old")
        ],
    )

    class Model:
        async def chat(self, messages, *, response_schema):
            data = json.loads(messages[1].content)
            if "reconsider" not in data:
                return ChatCompletion('{"kind":"finish","reason":"done"}')
            return ChatCompletion(
                json.dumps({"kind": "action", **data["unverified_source"]})
            )

    decisions = ModelDecisions(Model(), {"get_trace": GetTraceArgs}, mode="json_schema")
    decision = asyncio.run(decisions.decide(state))
    assert decision.arguments["trace_id"] == "trace-new"


@pytest.mark.parametrize(
    "location,expected",
    [
        ("pkg/api.py:42", True),
        ("../pkg/api.py:42", False),
        ("other/pkg/api.py:42", False),
        ("pkg/api.py", False),
    ],
)
def test_hint_for_unchecked_location_must_match_deployed_paths(location, expected):
    from ai_agent.core.config import DeployedSource
    from ai_agent.mcp.safe_tools import source_schema

    request = StartAIRequest.model_validate_json(EXAMPLE.read_text()).model_copy(
        update={"alert_summary": f"HTTP 500 at {location}"}
    )
    state = to_graph_state(request)
    source = DeployedSource(
        project_id=request.project_id,
        environment_id=request.environment_id,
        service_id=request.service_ids[0],
        repository="shop/api",
        ref="a" * 40,
        path="pkg/api.py",
        related_paths=("pkg/db.py",),
    )
    prompts = []

    class Model:
        async def chat(self, messages, *, response_schema):
            prompts.append(json.loads(messages[1].content))
            return ChatCompletion('{"kind":"finish","reason":"done"}')

    decisions = ModelDecisions(
        Model(), {"github_get_file": source_schema(source)}, mode="json_schema"
    )
    asyncio.run(decisions.decide(state))
    assert len(prompts) == 1 + int(expected)
    if expected:
        assert prompts[0]["unverified_source"]["arguments"]["path"] == "pkg/api.py"
        assert "reconsider" in prompts[1]
    else:
        assert "unverified_source" not in prompts[0]


@pytest.mark.parametrize("confirmed", [True, False])
def test_metric_alone_prompts_one_reconsideration_when_logs_available(confirmed):
    state = to_graph_state(StartAIRequest.model_validate_json(EXAMPLE.read_text()))
    state["observations"] = [{"tool_name": "query_prometheus"}]
    state["evidence"] = [
        {
            "id": "metric",
            "summary": "HTTP 500",
            "source": {
                "source_type": "prometheus",
                "metadata": {"confirmed": confirmed},
            },
        }
    ]
    prompts = []

    class Model:
        async def chat(self, messages, *, response_schema):
            prompts.append(json.loads(messages[-1].content))
            return ChatCompletion('{"kind":"finish","reason":"done"}')

    decisions = ModelDecisions(
        Model(), {"search_logs": SearchLogsArgs}, mode="json_schema"
    )
    assert asyncio.run(decisions.decide(state)).kind == "finish"
    assert len(prompts) == 2
    assert prompts[1]["unverified_source"]["name"] == "search_logs"
    assert "reconsider" in prompts[1]


def test_followup_metric_is_unchecked_and_from_catalog():
    from ai_agent.mcp.safe_tools import QueryPrometheusArgs

    request = StartAIRequest.model_validate_json(EXAMPLE.read_text()).model_copy(
        update={"alert_summary": "http_p95_latency, unknown_query, http_request_rate"}
    )
    state = to_graph_state(request)
    state["observations"] = [{"tool_name": "query_prometheus"}]
    state["action_history"] = [
        json.dumps(["query_prometheus", {"query_id": "http_p95_latency"}])
    ]

    class Model:
        async def chat(self, messages, *, response_schema):
            hint = json.loads(messages[-1].content)["unverified_source"]
            return ChatCompletion(json.dumps({"kind": "action", **hint}))

    model = ModelDecisions(
        Model(), {"query_prometheus": QueryPrometheusArgs}, mode="json_schema"
    )
    action = asyncio.run(model.decide(state))
    assert action.arguments["query_id"] == "http_request_rate"


@pytest.mark.parametrize("ran_out", [False, True])
def test_finish_after_historical_rca_checks_missing_5xx_metric(ran_out):
    from ai_agent.mcp.safe_tools import QueryPrometheusArgs

    state = to_graph_state(StartAIRequest.model_validate_json(EXAMPLE.read_text()))
    state.update(
        observations=[
            {"tool_name": "search_logs", "status": "ok"},
            {"tool_name": "search_similar_incidents", "status": "ok"},
        ],
        evidence=[
            {"id": "log", "summary": "HTTP 500", "source": {"source_type": "loki"}}
        ],
        tool_calls_count=state["budget"].max_tool_calls if ran_out else 2,
    )

    class Model:
        async def chat(self, messages, *, response_schema):
            return ChatCompletion('{"kind":"finish","reason":"old RCA found"}')

    decisions = ModelDecisions(
        Model(),
        {"query_prometheus": QueryPrometheusArgs},
        mode="json_schema",
        knowledge=[
            {"type": "incident_memory", "text": "Earlier incident involved Redis"}
        ],
    )
    decision = asyncio.run(decisions.decide(state))
    if ran_out:
        assert decision.kind == "finish"
    else:
        assert decision.name == "query_prometheus"
        assert decision.arguments["query_id"] == "http_5xx_rate"
        assert decision.arguments["project_id"] == str(state["context"].project_id)


@pytest.mark.parametrize(
    "memory, expected",
    [
        ("Old pod restarts during a rollout", "pod_restarts"),
        ("Earlier incident: db_pool_timeouts", "db_pool_timeouts"),
        ("Earlier HTTP request rate spike", None),
        ("Earlier http_5xx_rate spike", None),
    ],
)
def test_history_suggests_only_a_new_related_metric(memory, expected):
    from ai_agent.mcp.safe_tools import QueryPrometheusArgs

    state = to_graph_state(StartAIRequest.model_validate_json(EXAMPLE.read_text()))
    state.update(
        observations=[
            {"tool_name": "query_prometheus", "status": "ok"},
            {"tool_name": "search_similar_incidents", "status": "ok"},
        ],
        action_history=[
            json.dumps(["query_prometheus", {"query_id": "http_5xx_rate"}]),
            json.dumps(["search_similar_incidents", {"query": "gateway failures"}]),
        ],
        evidence=[
            {
                "id": "metric",
                "summary": "increased 5xx",
                "source": {"source_type": "prometheus"},
            }
        ],
    )
    prompts = []

    class Model:
        async def chat(self, messages, *, response_schema):
            prompts.append(json.loads(messages[-1].content))
            return ChatCompletion('{"kind":"finish","reason":"no more clues"}')

    decisions = ModelDecisions(
        Model(),
        {"query_prometheus": QueryPrometheusArgs},
        mode="json_schema",
        knowledge=[{"type": "incident_memory", "text": memory}],
    )
    decision = asyncio.run(decisions.decide(state))
    assert len(prompts) == 2
    assert "hypothesis_check" in prompts[0]
    assert "reconsider" in prompts[1]
    if expected:
        assert decision.name == "query_prometheus"
        assert decision.arguments["query_id"] == expected
    else:
        assert decision.kind == "finish"
