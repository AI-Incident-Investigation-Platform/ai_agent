from uuid import UUID, uuid4

from ai_agent.application.contracts import StartAIRequest
from ai_agent.application.skills import Skill, SkillSnapshot


class LocalSkills:
    def __init__(self):
        self._versions = {}
        self._active = {}
        self.history = {}

    @staticmethod
    def _key(owner: UUID, request: StartAIRequest, command: str):
        return (
            owner,
            request.project_id,
            request.environment_id,
            frozenset(request.service_ids),
            command,
        )

    def save(self, owner, request, skill: Skill, allowed_docs: set[UUID]):
        if not allowed_docs.issuperset(skill.document_ids):
            raise PermissionError
        key = self._key(owner, request, skill.command)
        version = self._versions.get(key, 0) + 1
        self._versions[key] = version
        self._active[key] = (version, skill)
        return version

    def delete(self, owner, request, command):
        del self._active[self._key(owner, request, command)]

    def start(self, owner, request, command, allowed_docs: set[UUID]):
        key = self._key(owner, request, command)
        version, skill = self._active[key]
        if not allowed_docs.issuperset(skill.document_ids):
            raise PermissionError
        run = request.model_copy(
            deep=True,
            update={
                "investigation_id": uuid4(),
                "attempt": 1,
                "parent_investigation_id": None,
            },
        )
        self.history[run.investigation_id] = (version, skill)
        snapshot = SkillSnapshot(version=version, **skill.model_dump())
        return run, snapshot.hint()
