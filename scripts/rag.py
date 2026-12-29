import argparse
import json
from pathlib import Path
from uuid import UUID

import httpx
from pydantic import ValidationError

from ai_agent.core.config import Settings
from ai_agent.rag.index import KnowledgeIndex, Scope
from ai_agent.rag.models import LocalModels
from ai_agent.rag.sources import LocalSnapshot


def main():
    parser = argparse.ArgumentParser(description="Локальный индекс знаний")
    commands = parser.add_subparsers(dest="action", required=True)
    sync = commands.add_parser("sync")
    sync.add_argument(
        "snapshot",
        type=Path,
        help="Полный снимок documents и reviews. Отсутствующие записи удаляются.",
    )
    search = commands.add_parser("search")
    search.add_argument("query")
    search.add_argument("--incidents", action="store_true")
    search.add_argument("--service-id", type=UUID, action="append")
    search.add_argument("--exclude-incident", type=UUID)
    settings = Settings()
    args = parser.parse_args()
    if not (
        settings.rag_path and settings.rag_project_id and settings.rag_environment_id
    ):
        parser.error(
            "Set AI_AGENT_RAG_PATH, AI_AGENT_RAG_PROJECT_ID "
            "and AI_AGENT_RAG_ENVIRONMENT_ID"
        )
    scope = Scope(
        settings.rag_project_id,
        settings.rag_environment_id,
        settings.rag_access,
        getattr(args, "exclude_incident", None),
        tuple(args.service_id) if getattr(args, "service_id", None) else None,
        include_unscoped=True,
    )
    with httpx.Client(timeout=10, trust_env=False) as http:
        models = LocalModels(http, settings.rag_model, settings.rag_port)
        with KnowledgeIndex(settings.rag_path, models) as index:
            if args.action == "sync":
                snapshot = LocalSnapshot.model_validate_json(
                    args.snapshot.read_bytes()
                ).snapshot()
                if (
                    snapshot.project_id != scope.project_id
                    or snapshot.environment_id != scope.environment_id
                ):
                    parser.error("Snapshot does not match configured scope")
                result = index.sync(snapshot)
            else:
                name = "search_similar_incidents" if args.incidents else "search_docs"
                result = index.call(
                    scope,
                    name,
                    {"project_id": str(scope.project_id), "query": args.query},
                    min_score=settings.rag_min_score,
                ).model_dump(mode="json", exclude_none=True)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    try:
        main()
    except ValidationError as exc:
        raise SystemExit(
            exc.errors(include_input=False, include_context=False)
        ) from None
    except (httpx.HTTPError, ValueError) as exc:
        raise SystemExit(f"RAG operation failed: {type(exc).__name__}") from None
