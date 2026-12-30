from pathlib import Path

import pytest

from ai_agent.agent.evidence import collect_evidence
from ai_agent.agent.replanning import review_step
from ai_agent.application.contracts import StartAIRequest

REQUEST = (
    Path(__file__).resolve().parents[3]
    / "docs/contracts/examples/ai-start.request.json"
)
PATH = "catalog/http/lookup.py"
METHOD = """class Inventory:
    async def lookup(self, sku):
        lease: Connection = await self.db.acquire()
        found = await lease.fetchrow(sku)
        if found is not None:
            return found
        await self.db.release(lease)
"""


def observe(code, line):
    ctx = StartAIRequest.model_validate_json(REQUEST.read_bytes())
    ref = "cd" * 20
    args = {
        "project_id": str(ctx.project_id),
        "repository": "shop/catalog",
        "ref": ref,
        "path": PATH,
    }
    result = {
        "status": "ok",
        "summary": "Source",
        "truncated": False,
        "items": [{**args, "content_excerpt": code, "truncated": False}],
        "source_refs": [
            {
                "source_type": "github",
                "source_id": f"shop/catalog/{ref}/{PATH}#L{line}",
            }
        ],
    }
    action = {"name": "github_get_file", "arguments": args, "observation": result}
    items = collect_evidence(ctx, action, result, [], collected_at=ctx.detected_at)
    return items, review_step(1, action, items)


@pytest.mark.parametrize(
    "binding, call",
    [
        ("from ..storage import lookup as query", "query"),
        ("import catalog.storage as storage", "storage.lookup"),
    ],
)
def test_follow_alias_from_referenced_function(binding, call):
    code = f'''import logging
{binding}

async def other():
    return None

async def retrieve(sku):
    """Fetch inventory."""
    return await {call}(sku)
'''
    items, review = observe(code, 9)
    assert review["outcome"] == "rejected"
    assert f"{PATH}:9" in review["check"]
    assert review["follow_up"] == "catalog/storage.py"
    assert review["evidence_against"] == [items[0]["id"]]


@pytest.mark.parametrize(
    "binding",
    [
        "from ...storage import query",
        "from ..storage import query; from other import query",
        "from ..storage import query; query = fake",
        "from ..storage import query; from other import *",
    ],
)
def test_unresolved_import_is_not_evidence(binding):
    code = f"{binding}\nasync def lookup(sku):\n    return await query(sku)"
    items, review = observe(code, 3)
    assert not items
    assert review["follow_up"] is None


def test_parameter_shadows_import():
    code = (
        "from .store import query\nasync def lookup(query):\n    return await query()"
    )
    assert not observe(code, 3)[0]


def test_pool_on_instance_and_annotated_local():
    (item,), review = observe(METHOD, 6)
    assert item["source"]["metadata"]["location"] == f"{PATH}:6"
    assert item["excerpt"] == "return found"
    assert review["outcome"] == "observed"


@pytest.mark.parametrize(
    "code,line",
    [
        (METHOD, 5),
        (METHOD.replace("self.db.release", "other.release"), 6),
        (
            METHOD.replace(
                "await self.db.release", "lease = other; await self.db.release"
            ),
            6,
        ),
        (METHOD.replace("lease.fetchrow", "other.fetchrow"), 6),
        (METHOD.replace("lease.fetchrow(sku)", "self.db.release(lease)"), 6),
        (
            METHOD.replace(
                "return found", "await self.db.release(lease); return found"
            ),
            6,
        ),
    ],
)
def test_unproven_leak_does_not_create_evidence(code, line):
    assert not observe(code, line)[0]


@pytest.mark.parametrize(
    "target,expected", [("saved", True), ("lease", False), ("self", False)]
)
def test_write_between_early_return_and_release(target, expected):
    code = METHOD.replace(
        "await self.db.release",
        f"{target} = await insert(lease, sku)\n        await self.db.release",
    )
    assert bool(observe(code, 6)[0]) is expected


@pytest.mark.parametrize(
    "patch",
    [
        "@@ -2 +2 @@\n-removed\n+added",
        "@@ -3 +3 @@\n unchanged",
        "@@ -3,1 +3,2 @@\n-old\n+incomplete",
        "@@ -3 +3 @@\n-old\n+added\n+extra",
        "+no header",
    ],
)
def test_bad_or_unrelated_hunks_cannot_prove_change(patch):
    from ai_agent.agent.code_evidence import added_line_hash

    assert added_line_hash(patch, 3) is None


def test_diff_tracks_new_file_line_numbers():
    from hashlib import sha256

    from ai_agent.agent.code_evidence import added_line_hash

    patch = "@@ -2,3 +2,2 @@ function\n first\n-second\n-third\n+replacement"
    assert added_line_hash(patch, 3) == sha256(b"replacement").hexdigest()
