from typing import Literal, TypedDict
from uuid import uuid5

from ai_agent.domain.models import Evidence, Hypothesis, InvestigationContext


class Review(TypedDict):
    step: int
    check: str
    outcome: Literal["pending", "rejected", "observed"]
    reason: str
    evidence_for: list[str]
    evidence_against: list[str]
    question: str | None
    target: str | None
    follow_up: str | None


def review_step(step: int, action: dict, new: list[dict]) -> Review:
    name = action["name"]
    args = action["arguments"]
    observation = action["observation"]
    review = Review(
        step=step,
        check=name,
        outcome="pending",
        reason=observation["summary"],
        evidence_for=[],
        evidence_against=[],
        question=f"Каким другим источником проверить результат {name}?",
        target=None,
        follow_up=None,
    )
    if name == "github_get_file":
        review["target"] = args["path"]
        review["check"] = f"Проверка кода в {args['path']}"
    if observation["status"] != "ok" or observation["truncated"] or not new:
        return review
    review.update(outcome="observed", question=None)
    for record in new:
        meta = record["source"]["metadata"]
        fact = meta.get("diagnostic_fact")
        if name == "github_get_file" and meta.get("call_target"):
            review.update(
                check=f"Явное создание исключения в {record['title']}",
                outcome="rejected",
                reason=record["summary"],
                follow_up=meta["call_target"],
            )
            review["evidence_against"].append(record["id"])
        elif name == "github_get_file" and meta.get("delegate"):
            review.update(
                check=f"Прямой захват соединения в {record['title']}",
                outcome="rejected",
                reason=record["summary"],
                follow_up=meta["delegate"],
                question=f"Проверить захват в {meta['delegate']}?",
            )
            review["evidence_against"].append(record["id"])
        elif fact and meta.get("confirmed") is False:
            review.update(
                check="Заполнение пула до лимита"
                if fact == "db_pool_checked_out"
                else "Падение доступности сервиса"
                if fact == "service_up"
                else f"Рост показателя {fact}",
                outcome="rejected",
                reason=record["summary"],
                question="Какая другая причина объясняет сбой?",
            )
            review["evidence_against"].append(record["id"])
        else:
            review["evidence_for"].append(record["id"])
            if fact or meta.get("location"):
                review["reason"] = record["summary"]
    return review


def open_questions(history: list[Review]) -> list[str]:
    checked = {
        r["target"] for r in history if r["target"] and r["outcome"] != "pending"
    }
    return list(
        dict.fromkeys(
            r["question"]
            for r in history
            if r["question"] and r["follow_up"] not in checked
        )
    )[-3:]


def retain_rejections(
    context: InvestigationContext,
    history: list[Review],
    evidence: list[dict],
    hypotheses: list[dict],
    relations: dict,
) -> None:
    by_id = {item["id"]: item for item in evidence}
    for review in reversed(history):
        if len(hypotheses) >= 3:
            return
        if review["outcome"] != "rejected" or any(
            item["title"] == review["check"] for item in hypotheses
        ):
            continue
        refs = review["evidence_against"]
        if not refs or any(ref not in by_id for ref in refs):
            continue
        items = [Evidence.model_validate(by_id[ref]) for ref in refs]
        rejected = Hypothesis(
            id=uuid5(context.investigation_id, "rejected:" + review["check"]),
            investigation_id=context.investigation_id,
            title=review["check"],
            explanation=review["reason"],
            status="rejected",
            confidence="medium",
            evidence_ids=[item.id for item in items],
            updated_at=max(item.collected_at for item in items),
        )
        hypotheses.append(rejected.model_dump(mode="json"))
        relations[str(rejected.id)] = {"for": [], "against": refs}
