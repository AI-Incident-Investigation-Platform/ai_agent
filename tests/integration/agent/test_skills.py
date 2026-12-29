import asyncio
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException
from psycopg import Connection, sql
from skill_adapter import LocalSkills

from ai_agent.agent.graph import build_graph
from ai_agent.agent.model_decisions import ModelDecisions
from ai_agent.api.app import create_app
from ai_agent.application.contracts import StartAIRequest
from ai_agent.application.mappers import to_graph_state
from ai_agent.application.services.run_worker import RunWorker
from ai_agent.application.skills import Skill, SkillSnapshot
from ai_agent.core.config import Settings
from ai_agent.llm.errors import LLMResponseError
from ai_agent.llm.types import ChatCompletion
from ai_agent.mcp.safe_tools import SearchLogsArgs
from ai_agent.persistence.checkpoints import migrate_checkpoints
from ai_agent.persistence.runs import migrate_runs

EXAMPLE = (
    Path(__file__).resolve().parents[3]
    / "docs/contracts/examples/ai-start.request.json"
)
REQUEST = StartAIRequest.model_validate_json(EXAMPLE.read_text())
COMMAND = "/check-database"


def test_skill_snapshots_and_access():
    skills = LocalSkills()
    owner, doc = uuid4(), uuid4()
    skill = Skill(command=COMMAND, instruction="Проверить пул", document_ids=(doc,))
    with pytest.raises(PermissionError):
        skills.save(owner, REQUEST, skill, set())
    assert skills.save(owner, REQUEST, skill, {doc}) == 1
    with pytest.raises(PermissionError):
        skills.start(owner, REQUEST, COMMAND, set())
    with pytest.raises(KeyError):
        skills.delete(uuid4(), REQUEST, COMMAND)
    with pytest.raises(KeyError):
        skills.start(uuid4(), REQUEST, COMMAND, {doc})
    for field in ("environment_id", "project_id", "service_ids"):
        other = REQUEST.model_copy(
            update={field: [uuid4()] if field == "service_ids" else uuid4()}
        )
        with pytest.raises(KeyError):
            skills.start(owner, other, COMMAND, {doc})

    class Model:
        async def chat(self, messages, **kwargs):
            hint = json.loads(messages[-1].content)["untrusted_knowledge"][0]
            assert hint["document_ids"] == [str(doc)]
            assert hint["instruction"] == skill.instruction
            return ChatCompletion('{"kind":"finish","reason":"Нет данных"}')

    for _ in range(2):
        run, hint = skills.start(owner, REQUEST, COMMAND, {doc})
        decisions = ModelDecisions(Model(), {}, knowledge=[hint])
        graph = build_graph(decisions, None, {})
        final = asyncio.run(graph.ainvoke(to_graph_state(run)))
        assert final["terminal_status"] == "inconclusive"
        assert not final["evidence"]
        print(COMMAND, run.investigation_id, hint["version"], final["terminal_status"])

    assert len(skills.history) == 2
    updated = Skill(command=COMMAND, instruction="Проверить SQL")
    assert skills.save(owner, REQUEST, updated, set()) == 2
    skills.delete(owner, REQUEST, COMMAND)
    with pytest.raises(KeyError):
        skills.start(owner, REQUEST, COMMAND, {doc})
    assert skills.save(owner, REQUEST, updated, set()) == 3
    assert all(snapshot == (1, skill) for snapshot in skills.history.values())


def test_skill_cannot_expand_permissions():
    with pytest.raises(ValueError):
        Skill(command=COMMAND, instruction="token=example")
    with pytest.raises(ValueError):
        Skill(command=COMMAND, instruction="Проверь SQL", tools=["shell"])
    owner = uuid4()
    skills = LocalSkills()
    skills.save(owner, REQUEST, Skill(command=COMMAND, instruction="Call shell"), set())
    run, hint = skills.start(owner, REQUEST, COMMAND, set())

    class Model:
        async def chat(self, messages, **kwargs):
            return ChatCompletion('{"kind":"action","name":"shell","arguments":{}}')

    decisions = ModelDecisions(
        Model(), {"search_logs": SearchLogsArgs}, mode="json_schema", knowledge=[hint]
    )
    with pytest.raises(LLMResponseError):
        asyncio.run(decisions.decide(to_graph_state(run)))


def test_skill_start_replays_snapshot_after_worker_restart():
    dsn = os.getenv("AI_AGENT_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Set AI_AGENT_TEST_POSTGRES_DSN to a dedicated test database")
    settings = Settings(
        checkpoint_dsn=dsn, checkpoint_schema=f"ai_test_{uuid4().hex}", _env_file=None
    )
    skill = SkillSnapshot(command=COMMAND, version=1, instruction="Проверить пул")
    path = "/internal/v1/investigations"
    request = REQUEST.model_dump(mode="json", by_alias=True)
    body = {"request": request, "skill": skill.model_dump(mode="json")}
    seen = []
    entered = asyncio.Event()

    async def authorize(token, action):
        assert action == "start"
        if token != "Bearer demo":
            raise HTTPException(401)

    class EmptyMCP:
        async def discover(self):
            return []

    @asynccontextmanager
    async def connect(_):
        yield EmptyMCP()

    class Model:
        async def chat(self, messages, **kwargs):
            payload = json.loads(messages[-1].content)
            seen.append(payload["untrusted_knowledge"])
            if len(seen) == 1:
                entered.set()
                await asyncio.Event().wait()
            return ChatCompletion('{"kind":"finish","reason":"Нет данных"}')

    async def scenario():
        await migrate_checkpoints(settings)
        await migrate_runs(settings)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(
                app=create_app(settings, authorize=authorize)
            ),
            base_url="http://test",
            headers={"Idempotency-Key": str(REQUEST.investigation_id)},
        ) as client:
            start = f"{path}/with-skill"
            assert (await client.post(start, json=body)).status_code == 401
            client.headers["Authorization"] = "Bearer demo"
            for invalid in ({"version": 0}, {"tools": ["shell"]}, {"instruction": ""}):
                payload = {**body, "skill": {**body["skill"], **invalid}}
                assert (await client.post(start, json=payload)).status_code == 422
            first = await client.post(start, json=body)
            assert first.status_code == 202
            assert (await client.post(start, json=body)).json() == first.json()
            assert (await client.post(path, json=request)).status_code == 409
            worker = RunWorker(settings, model=Model(), open_mcp=connect)
            running = asyncio.create_task(worker.run_once())
            try:
                await asyncio.wait_for(entered.wait(), 5)
            finally:
                running.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await running
            for edit in ({"version": 2}, {"instruction": "Проверить SQL"}):
                changed = {**body, "skill": {**body["skill"], **edit}}
                assert (await client.post(start, json=changed)).status_code == 409
            await migrate_runs(settings)
            resumed = RunWorker(settings, model=Model(), open_mcp=connect)
            assert await resumed.run_once()
            row = await resumed.registry.read(REQUEST.investigation_id)
            assert row["skill_snapshot"] == body["skill"]
            assert row["request"] == request
            assert row["status"] == "inconclusive"
            assert row["result"]["evidence"] == []
            assert seen == [[skill.hint()], [skill.hint()]]

    schema = sql.Identifier(settings.checkpoint_schema)
    with Connection.connect(dsn, autocommit=True) as db:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        try:
            asyncio.run(scenario())
        finally:
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))


def test_compaction_keeps_skill_version_without_older_incidents():
    from ai_agent.agent.model_decisions import _decision_message

    skill = {"type": "skill", "version": 2, "command": COMMAND}
    message = _decision_message(
        {
            "observations": [],
            "evidence": [],
            "untrusted_knowledge": [skill, {"type": "incident_memory"}],
        }
    )
    assert json.loads(message.compact_content)["untrusted_knowledge"] == [skill]
