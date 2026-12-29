from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ai_agent.rag.corpus import safe_text


class Skill(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    command: str = Field(pattern=r"^/[a-z][a-z0-9-]{0,47}$")
    instruction: str = Field(max_length=480)
    document_ids: tuple[UUID, ...] = Field(default=(), max_length=3)

    @field_validator("instruction")
    @classmethod
    def validate_instruction(cls, value: str) -> str:
        if not safe_text(value):
            raise ValueError("Unsafe instruction")
        return value


class SkillSnapshot(Skill):
    version: int = Field(strict=True, gt=0)

    def hint(self) -> dict:
        return {"type": "skill", **self.model_dump(mode="json")}
