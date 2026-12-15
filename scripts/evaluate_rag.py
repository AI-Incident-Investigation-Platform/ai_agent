import argparse
import json
from math import ceil
from pathlib import Path
from statistics import median
from time import perf_counter

import httpx

from ai_agent.rag.corpus import Snapshot
from ai_agent.rag.index import KnowledgeIndex, Scope
from ai_agent.rag.models import LocalModels

FIXTURES = Path(__file__).resolve().parents[1] / "tests/fixtures/rag"


def evaluate(models: LocalModels, rerank: bool, directory: Path) -> dict:
    snapshot = Snapshot.model_validate_json((directory / "snapshot.json").read_bytes())
    labels = json.loads((directory / "queries.json").read_text())
    scope = Scope(snapshot.project_id, snapshot.environment_id, frozenset({"docs"}))
    paths = [
        doc.path for doc in snapshot.documents if doc.approved and doc.kind != "rca"
    ]
    if not labels or any(
        paths.count(path) != 1 or not qs for path, qs in labels.items()
    ):
        raise ValueError("Missing or ambiguous evaluation labels")
    ranks = []
    times = []
    misses = []
    with KnowledgeIndex(None, models) as index:
        index.sync(snapshot)
        for expected, queries in labels.items():
            for number, query in enumerate(queries):
                started = perf_counter()
                result = index.call(
                    scope,
                    "search_docs",
                    {"project_id": str(scope.project_id), "query": query, "limit": 5},
                    min_score=-1,
                )
                items = result.items
                if rerank and items:
                    order = models.rerank(query, [item["excerpt"] for item in items])
                    items = [items[i] for i in order]
                times.append(1000 * (perf_counter() - started))
                found = [item["path"] for item in items]
                rank = found.index(expected) + 1 if expected in found else 0
                ranks.append(rank)
                if rank != 1:
                    misses.append(
                        {"path": expected, "query_index": number, "rank": rank}
                    )
    return {
        "encoder": models.name,
        "rerank_top_5": rerank,
        "documents": len(paths),
        "queries": len(ranks),
        "recall": {
            k: round(sum(0 < r <= k for r in ranks) / len(ranks), 4) for k in (1, 3, 5)
        },
        "p50_ms": round(median(times), 2),
        "p95_ms": round(sorted(times)[ceil(0.95 * len(times)) - 1], 2),
        "top_1_misses": misses,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--model", choices=["qwen3-embedding", "bge-m3"], default="qwen3-embedding"
    )
    parser.add_argument("--port", type=int, default=18081)
    parser.add_argument("--rerank", action="store_true")
    parser.add_argument("--rerank-port", type=int, default=18083)
    parser.add_argument("--dataset", type=Path, default=FIXTURES)
    args = parser.parse_args()
    with httpx.Client(timeout=10, trust_env=False) as http:
        models = LocalModels(http, args.model, args.port, args.rerank_port)
        print(json.dumps(evaluate(models, args.rerank, args.dataset), indent=2))
