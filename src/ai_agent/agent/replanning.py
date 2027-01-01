import json
from typing import Literal, TypedDict
from uuid import uuid5

from ai_agent.domain.models import Evidence, Hypothesis, InvestigationContext

_DENIED = {
    "forbidden",
    "access_denied",
    "permission_denied",
    "unauthorized",
    "401",
    "403",
}


def _target(signature: str) -> tuple[str, dict]:
    name, args = json.loads(signature)
    if name == "search_logs":
        args.pop("query", None)
        if "service_ids" in args:
            args["service_ids"] = sorted(args["service_ids"])
    if name in {"search_logs", "get_recent_deployments", "github_search_code"}:
        args.pop("limit", None)
    if name == "query_prometheus":
        args.pop("step_seconds", None)
        args.pop("max_series", None)
    return name, args


def blocked_action(state: dict, signature: str) -> str | None:
    history = state["action_history"]
    observations = state["observations"]
    if len(history) != len(observations):
        return "duplicate" if signature in history else None
    target = _target(signature)
    prior = [
        obs
        for key, obs in zip(history, observations, strict=True)
        if _target(key) == target
    ]
    if any(str(obs.get("error_code")).lower() in _DENIED for obs in prior):
        return "access_denied"
    if len(prior) >= 2 and all(obs.get("progress") is False for obs in prior[-2:]):
        return "no_progress"
    if signature in history:
        previous = observations[history.index(signature)]
        if (
            history.count(signature) != 1
            or previous.get("status") != "error"
            or previous.get("error_code") != "timeout"
        ):
            return "duplicate"
    return None


def made_progress(observation: dict, added: list[dict], history: list[dict]) -> bool:
    if added:
        return True
    for field in ("matches", "imports"):
        links = set(observation.get("diagnostic", {}).get(field, []))
        for previous in history:
            links.difference_update(previous.get("diagnostic", {}).get(field, []))
        if links:
            return True
    return False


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
    if observation.get("error_code") == "timeout":
        review["question"] = (
            f"{name} не ответил за отведённое время. Чем проверить данные?"
        )
    elif str(observation.get("error_code")).lower() in _DENIED:
        review["question"] = (
            f"Нет доступа к {name}. Какой источник доступен вместо него?"
        )
    elif name == "query_prometheus" and observation["status"] == "empty":
        review["question"] = (
            f"Нет данных по метрике {args['query_id']} за выбранное время."
        )
    elif observation.get("progress") is False:
        review["reason"] = f"{name} не дал новых фактов"
        review["question"] = f"Каким другим источником заменить {name}?"
    elif observation.get("progress") and not new:
        review.update(outcome="observed", question=None)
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
