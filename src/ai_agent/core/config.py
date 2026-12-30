import re
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    AfterValidator,
    AnyHttpUrl,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict


def valid_source_path(value: str) -> bool:
    return bool(
        re.fullmatch(r"[\w./+@ -]{1,240}", value)
        and all(
            part.strip() == part and part.casefold() not in {"", ".", "..", ".git"}
            for part in value.split("/")
        )
    )


def _source_path(value: str) -> str:
    if not valid_source_path(value):
        raise ValueError("Expected repository-relative file path")
    return value


SourcePath = Annotated[
    str, Field(min_length=1, max_length=240), AfterValidator(_source_path)
]


class DeployedSource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: UUID
    environment_id: UUID
    service_id: UUID
    repository: str | None = Field(
        default=None, pattern=r"^[\w-]+/[\w-][\w.-]*$", max_length=100
    )
    ref: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}$")
    previous_ref: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}$")
    path: SourcePath | None = None
    workspace: Path | None = None
    related_paths: tuple[SourcePath, ...] = Field(default=(), max_length=15)

    @model_validator(mode="after")
    def check_binding(self):
        if self.previous_ref and (not self.ref or self.previous_ref == self.ref):
            raise ValueError("Expected distinct deployed and previous revisions")
        if bool(self.repository) != bool(self.ref):
            raise ValueError("A repository and its deployed revision must be paired")
        if not self.repository and (not self.workspace or self.path):
            raise ValueError("Expected workspace or deployed repository")
        if self.related_paths and self.path is None:
            raise ValueError("Related files need a primary path")
        return self

    @field_validator("workspace")
    @classmethod
    def absolute_workspace(cls, path: Path | None) -> Path | None:
        if path is not None and (not path.is_absolute() or path.resolve() == Path("/")):
            raise ValueError("Expected an absolute project directory")
        return path


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="AI_AGENT_", env_file=".env")

    log_level: str = "INFO"
    llm_base_url: str = "http://127.0.0.1:8080/v1"
    llm_model: str = "Qwen/Qwen2.5-Coder-7B-Instruct-GGUF:Q4_K_M"
    llm_timeout_seconds: float = Field(default=60, gt=0)
    llm_connect_timeout_seconds: float = Field(default=5, gt=0)
    llm_context_tokens: int | None = Field(default=None, gt=0)
    llm_max_tokens: int = Field(default=512, gt=0)
    llm_temperature: float = Field(default=0, ge=0, le=2)
    llm_action_mode: Literal["native", "json_schema"] = "native"
    mcp_url: AnyHttpUrl | None = None
    mcp_token: SecretStr | None = None
    deployed_source: DeployedSource | None = None
    mcp_connect_timeout_seconds: float = Field(default=10, gt=0, le=60)
    mcp_call_timeout_seconds: float = Field(default=30, gt=0, le=300)
    mcp_max_result_bytes: int = Field(default=262144, ge=1024, le=1048576)

    rag_enabled: bool = False
    rag_source: Literal["local", "backend", "mcp"] = "local"
    content_url: AnyHttpUrl | None = None
    rag_path: Path | None = None
    rag_project_id: UUID | None = None
    rag_environment_id: UUID | None = None
    rag_access: frozenset[Literal["docs", "incidents"]] = frozenset()
    rag_model: Literal["bge-m3", "qwen3-embedding"] = "bge-m3"
    rag_port: int = Field(default=18082, ge=1, le=65535)
    rag_min_score: float = Field(default=0.6, ge=0, le=1)
    rag_rerank: bool = False
    rag_rerank_port: int = Field(default=18083, ge=1, le=65535)

    auth_url: AnyHttpUrl | None = None
    auth_client_secret: SecretStr | None = None
    incidents_url: AnyHttpUrl | None = None

    checkpoint_dsn: SecretStr | None = None
    checkpoint_schema: str | None = Field(
        default=None, pattern=r"^[a-z][a-z0-9_]{0,62}$"
    )

    @field_validator("checkpoint_schema")
    @classmethod
    def require_private_checkpoint_schema(cls, value: str | None) -> str | None:
        if value is not None and (value == "public" or value.startswith("pg_")):
            raise ValueError("A dedicated checkpoint schema is required")
        return value
