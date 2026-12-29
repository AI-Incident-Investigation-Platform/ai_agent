from time import monotonic
from typing import Literal
from uuid import UUID

import httpx
from pydantic import Field, StrictBool

from ai_agent.core.config import Settings
from ai_agent.domain.models import ContractModel, InvestigationContext
from ai_agent.rag.corpus import Document, Snapshot


class Source(ContractModel):
    project_id: UUID
    environment_id: UUID
    service_ids: list[UUID] = Field(min_length=1, max_length=100)
    version: int = Field(strict=True, gt=0)


class Runbook(Source):
    id: UUID
    title: str = Field(min_length=1, max_length=300)
    body: str = Field(max_length=500_000)
    rag_enabled: StrictBool

    def document(self) -> Document | None:
        if not self.rag_enabled:
            return None
        return Document(
            id=self.id,
            version=self.version,
            kind="runbook",
            approved=True,
            service_ids=self.service_ids,
            path=f"runbooks/{self.id}.md",
            body=self.body,
        )


class Review(Source):
    incident_id: UUID
    investigation_id: UUID
    review_id: UUID
    decision: Literal["confirmed", "corrected", "rejected"]
    symptom: str = Field(max_length=1000)
    root_cause: str | None = None
    corrected_root_cause: str | None = None

    def document(self) -> Document | None:
        if self.decision == "rejected":
            return None
        cause = (
            self.corrected_root_cause
            if self.decision == "corrected"
            else self.root_cause
        )
        if not cause or not cause.strip():
            raise ValueError("Missing reviewed cause")
        return Document(
            id=self.incident_id,
            version=self.version,
            kind="rca",
            approved=True,
            service_ids=self.service_ids,
            path=f"incidents/{self.incident_id}.md",
            body=f"{self.symptom}\n{cause}",
            review_id=self.review_id,
            investigation_id=self.investigation_id,
        )


class LocalSnapshot(ContractModel):
    project_id: UUID
    environment_id: UUID
    documents: list[Document]
    reviews: list[Review] = Field(default_factory=list)

    def snapshot(self) -> Snapshot:
        documents = list(self.documents)
        ids = {doc.id for doc in documents}
        for review in self.reviews:
            if (
                review.project_id != self.project_id
                or review.environment_id != self.environment_id
                or review.incident_id in ids
            ):
                raise ValueError("Unexpected review scope or duplicate incident")
            ids.add(review.incident_id)
            if (doc := review.document()) is not None:
                documents.append(doc)
        return Snapshot(
            project_id=self.project_id,
            environment_id=self.environment_id,
            documents=documents,
        )


class Page(ContractModel):
    items: list[dict] = Field(max_length=100)
    next_cursor: str | None = Field(min_length=1, max_length=512)


def fetch_snapshot(
    http: httpx.Client,
    settings: Settings,
    context: InvestigationContext,
    source: Literal["docs", "incidents"],
    deadline: float,
) -> Snapshot:
    if (
        source not in settings.rag_access
        or not context.service_ids
        or settings.rag_project_id not in (None, context.project_id)
        or settings.rag_environment_id not in (None, context.environment_id)
    ):
        raise ValueError("RAG source outside configured scope")
    if source == "docs":
        owner, base, route, schema = (
            "content",
            settings.content_url,
            "runbooks",
            Runbook,
        )
    else:
        owner, base, route, schema = (
            "incidents",
            settings.incidents_url,
            "reviewed-incidents",
            Review,
        )
    if not base or not settings.auth_url or not settings.auth_client_secret:
        raise ValueError("Missing RAG source configuration")
    token = http.post(
        f"{str(settings.auth_url).rstrip('/')}/internal/v1/oauth/token",
        auth=httpx.BasicAuth(
            "ai-backend", settings.auth_client_secret.get_secret_value()
        ),
        data={
            "grant_type": "client_credentials",
            "audience": owner,
            "scope": f"{owner}.rag.read",
        },
    )
    token.raise_for_status()
    access_token = token.json().get("access_token")
    if not isinstance(access_token, str) or not access_token:
        raise ValueError("Missing service token")
    url = f"{str(base).rstrip('/')}/internal/v1/projects/{context.project_id}/{route}"
    params = {"environment_id": str(context.environment_id)}
    documents = []
    services = set(context.service_ids)
    seen = set()
    ids = set()
    remaining = 4 * 1024 * 1024
    while True:
        if monotonic() >= deadline:
            raise TimeoutError
        with http.stream(
            "GET",
            url,
            params=params,
            headers={"Authorization": f"Bearer {access_token}"},
        ) as response:
            if response.status_code != 200:
                raise ValueError("Incomplete RAG response")
            body = bytearray()
            for chunk in response.iter_bytes():
                remaining -= len(chunk)
                if remaining < 0 or monotonic() >= deadline:
                    raise ValueError("RAG snapshot exceeded budget")
                body.extend(chunk)
        page = Page.model_validate_json(body)
        for raw in page.items:
            row = schema.model_validate(raw)
            if (
                row.project_id != context.project_id
                or row.environment_id != context.environment_id
            ):
                raise ValueError("Unexpected source scope")
            key = row.id if isinstance(row, Runbook) else row.incident_id
            if key in ids:
                raise ValueError("Duplicate source")
            ids.add(key)
            if services.isdisjoint(row.service_ids):
                continue
            if isinstance(row, Review) and (
                row.incident_id == context.incident_id
                or row.investigation_id == context.investigation_id
            ):
                continue
            if (doc := row.document()) is not None:
                documents.append(doc)
        cursor = page.next_cursor
        if cursor is None:
            return Snapshot(
                project_id=context.project_id,
                environment_id=context.environment_id,
                documents=documents,
            )
        if cursor in seen or len(seen) >= 19:
            raise ValueError("Invalid source pagination")
        seen.add(cursor)
        params["cursor"] = cursor
