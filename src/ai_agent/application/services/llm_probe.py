import httpx

from ai_agent.agent.graph import build_llm_probe_graph
from ai_agent.core.config import Settings
from ai_agent.llm.types import ChatProvider


async def configured_model_is_listed(settings: Settings) -> bool:
    async with httpx.AsyncClient(
        base_url=settings.llm_base_url.rstrip("/") + "/",
        timeout=settings.llm_connect_timeout_seconds,
    ) as client:
        response = await client.get("models")
        response.raise_for_status()
        models = response.json()["data"]
    if not isinstance(models, list):
        raise ValueError("Invalid model list")
    return any(
        isinstance(model, dict) and model.get("id") == settings.llm_model
        for model in models
    )


async def run_llm_probe(prompt: str, provider: ChatProvider) -> str:
    prompt = prompt.strip()
    if not prompt:
        raise ValueError("Prompt must not be empty")
    state = await build_llm_probe_graph(provider).ainvoke({"prompt": prompt})
    return state["response"]
