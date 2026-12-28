import json
from dataclasses import dataclass
from pathlib import Path
from time import monotonic, time
from typing import Literal, Protocol
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import Field
from qdrant_client import QdrantClient, models

from ai_agent.domain.models import ContractModel, SourceLink
from ai_agent.mcp.client import KNOWLEDGE_TOOLS, ToolResult
from ai_agent.rag.corpus import Snapshot, safe_text

_COLLECTION = "knowledge_v1"


class Encoder(Protocol):
    name: str

    def embed(self, text: str, *, query: bool = False) -> list[float]: ...


@dataclass(frozen=True)
class Scope:
    project_id: UUID
    environment_id: UUID
    access: frozenset[Literal["docs", "incidents"]]
    incident_id: UUID | None = None
    service_ids: tuple[UUID, ...] | None = None
    include_unscoped: bool = False


class Search(ContractModel):
    project_id: UUID
    query: str = Field(min_length=1, max_length=1000)
    limit: int = Field(default=3, ge=1, le=10, strict=True)


def _matches(**fields: object) -> list[models.FieldCondition]:
    return [
        models.FieldCondition(key=k, match=models.MatchValue(value=str(v)))
        for k, v in fields.items()
    ]


def _points(snapshot: Snapshot, encoder: str) -> dict[str, dict]:
    points = {}
    for doc in snapshot.documents:
        expires = doc.expires_at.timestamp() if doc.expires_at else 253402300799
        if not doc.approved or expires <= time():
            continue
        for start, end in doc.chunks():
            payload = {
                "project_id": str(snapshot.project_id),
                "environment_id": str(snapshot.environment_id),
                "access": "incidents" if doc.kind == "rca" else "docs",
                "encoder": encoder,
                "expires": expires,
                "source_id": str(doc.id),
                "version": doc.version,
                "path": doc.path,
                "url": str(doc.url) if doc.url else None,
                "start": start,
                "end": end,
                "text": doc.body[start:end],
            }
            if doc.service_ids:
                payload["service_ids"] = sorted(set(map(str, doc.service_ids)))
            if doc.review_id and doc.investigation_id:
                payload["review_id"] = str(doc.review_id)
                payload["investigation_id"] = str(doc.investigation_id)
            key = str(uuid5(NAMESPACE_URL, json.dumps(payload, sort_keys=True)))
            points[key] = payload
    return points


class KnowledgeIndex:
    def __init__(self, path: Path | None, encoder: Encoder):
        self.encoder = encoder
        self.client = QdrantClient(path=str(path)) if path else QdrantClient(":memory:")

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.client.close()

    def sync(
        self, snapshot: Snapshot, *, deadline: float | None = None
    ) -> dict[str, int]:
        desired = _points(snapshot, self.encoder.name)
        versions = {str(d.id): d.version for d in snapshot.documents if d.approved}
        existing = set()
        where = models.Filter(
            must=_matches(
                project_id=snapshot.project_id, environment_id=snapshot.environment_id
            )
        )
        if self.client.collection_exists(_COLLECTION):
            offset = None
            while True:
                page, offset = self.client.scroll(
                    _COLLECTION,
                    scroll_filter=where,
                    offset=offset,
                    with_payload=["source_id", "version"],
                    limit=256,
                )
                for point in page:
                    version = versions.get(point.payload["source_id"])
                    if version is not None and version < point.payload["version"]:
                        raise ValueError("Cannot index an older source version")
                    existing.add(point.id)
                if offset is None:
                    break
        stale = existing - desired.keys()
        new = desired.keys() - existing
        if stale:
            self.client.delete(_COLLECTION, points_selector=list(stale))
        for key in sorted(new):
            if deadline is not None and monotonic() >= deadline:
                raise TimeoutError
            payload = desired[key]
            vector = self.encoder.embed(payload["text"])
            if not self.client.collection_exists(_COLLECTION):
                self.client.create_collection(
                    _COLLECTION,
                    vectors_config=models.VectorParams(
                        size=len(vector),
                        distance=models.Distance.COSINE,
                    ),
                )
            self.client.upsert(
                _COLLECTION,
                points=[models.PointStruct(id=key, vector=vector, payload=payload)],
            )
        return {"indexed": len(new), "removed": len(stale), "total": len(desired)}

    def call(
        self, scope: Scope, name: str, arguments: dict, *, min_score: float = 0.6
    ) -> ToolResult:
        request = Search.model_validate(arguments)
        access = KNOWLEDGE_TOOLS[name]
        result = ToolResult(
            status="empty",
            summary="Нет совпадений",
            source_refs=[],
            items=[],
            truncated=False,
        )
        if (
            scope.project_id != request.project_id
            or scope.service_ids == ()
            or access not in scope.access
            or not safe_text(request.query)
            or not self.client.collection_exists(_COLLECTION)
        ):
            return result
        where = models.Filter(
            must=[
                *_matches(
                    project_id=scope.project_id,
                    environment_id=scope.environment_id,
                    access=access,
                    encoder=self.encoder.name,
                ),
                models.FieldCondition(key="expires", range=models.Range(gt=time())),
            ],
            must_not=_matches(source_id=scope.incident_id) if scope.incident_id else [],
        )
        allowed = []
        if scope.service_ids is not None:
            allowed.append(
                models.FieldCondition(
                    key="service_ids",
                    match=models.MatchAny(any=list(map(str, scope.service_ids))),
                )
            )
        if scope.service_ids is None or scope.include_unscoped:
            allowed.append(
                models.IsEmptyCondition(is_empty=models.PayloadField(key="service_ids"))
            )
        where.must.append(models.Filter(should=allowed))
        hits = self.client.query_points(
            _COLLECTION,
            query=self.encoder.embed(request.query, query=True),
            query_filter=where,
            score_threshold=min_score,
            limit=request.limit + 1,
        ).points
        result.truncated = len(hits) > request.limit
        for hit in hits[: request.limit]:
            p = hit.payload
            if access == "docs":
                item = {"path": p["path"], "excerpt": p["text"]}
            else:
                item = {"incident_id": p["source_id"], "summary": p["text"]}
            result.items.append({**item, "score": float(hit.score)})
            result.source_refs.append(
                SourceLink(
                    source_type="docs_rag" if access == "docs" else "incident_memory",
                    source_id=p["source_id"],
                    url=p["url"],
                    metadata={
                        k: p[k]
                        for k in (
                            "path",
                            "version",
                            "start",
                            "end",
                            "review_id",
                            "investigation_id",
                        )
                        if k in p
                    },
                )
            )
        if result.items:
            result.status = "ok"
            result.summary = f"Найдено фрагментов: {len(result.items)}"
        return result
