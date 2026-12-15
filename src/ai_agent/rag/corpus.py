import re
from collections.abc import Iterator
from typing import Literal
from uuid import UUID

from pydantic import Field, HttpUrl, StrictBool, field_validator

from ai_agent.domain.models import ContractModel, UTCTimestamp
from ai_agent.mcp.safe_tools import _clean, _valid_url

_SENSITIVE = re.compile(
    r"(?i)-----BEGIN [\w ]*PRIVATE KEY|://[^/\s]+:[^/\s]+@|"
    r"""(?:password|token|api[_-]?key|secret)["']?\s*[:=]\s*\S+|"""
    r"\b(?:ghp_|github_pat_|sk-)[A-Za-z0-9_-]{12,}"
)


def safe_text(text: str) -> bool:
    return (
        bool(text.strip())
        and not _SENSITIVE.search(text)
        and _clean(text, len(text)) == text
    )


class Document(ContractModel):
    id: UUID
    service_ids: list[UUID] = Field(default_factory=list)
    review_id: UUID | None = None
    investigation_id: UUID | None = None
    version: int = Field(gt=0, strict=True)
    kind: Literal["runbook", "architecture", "rca"]
    approved: StrictBool
    path: str = Field(max_length=240, pattern=r"^[\w.-]+(/[\w.-]+)*$")
    url: HttpUrl | None = None
    expires_at: UTCTimestamp | None = None
    body: str = Field(max_length=500_000)

    @field_validator("body", "path")
    @classmethod
    def validate_text(cls, value: str) -> str:
        if not safe_text(value):
            raise ValueError("Unsafe or empty content")
        return value

    @field_validator("path")
    @classmethod
    def relative_path(cls, path: str) -> str:
        if any(part.startswith(".") for part in path.split("/")):
            raise ValueError("Expected relative document path")
        return path

    @field_validator("url")
    @classmethod
    def public_url(cls, url: HttpUrl | None) -> HttpUrl | None:
        if not _valid_url(url) or (url and url.fragment):
            raise ValueError("Unsafe source URL")
        return url

    def chunks(self) -> Iterator[tuple[int, int]]:
        start = 0
        while start < len(self.body):
            end = min(start + 480, len(self.body))
            if end < len(self.body):
                boundary = self.body.rfind("\n", start + 240, end)
                if boundary < 0:
                    boundary = self.body.rfind(" ", start + 240, end)
                if boundary >= 0:
                    end = boundary + 1
            if self.body[start:end].strip():
                yield start, end
            if end == len(self.body):
                break
            start = end - 48


class Snapshot(ContractModel):
    project_id: UUID
    environment_id: UUID
    documents: list[Document]

    @field_validator("documents")
    @classmethod
    def unique_versions(cls, docs: list[Document]) -> list[Document]:
        if len({d.id for d in docs}) != len(docs):
            raise ValueError("Expected a single version per source")
        return docs
