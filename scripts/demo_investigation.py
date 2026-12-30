import argparse
import asyncio
import os
import shutil
import subprocess
import sys
from functools import partial
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from ai_agent.application.services.llm_probe import configured_model_is_listed
from ai_agent.core.config import Settings

ROOT = Path(__file__).resolve().parents[1]
DEMO_TESTS = {
    "stack": "test_live_stack",
    "grafana": "test_live_grafana_alert",
    "repository": "test_live_repository",
    "replan": "test_live_replan",
    "rag": "test_live_rag_investigation",
    "live": "test_live_model_collects_mcp_evidence_and_writes_rca",
    "completed": "test_verified_demo_writes_completed_rca",
    "live-code": "test_live_model_investigates_payment_code",
}
LIVE_MODES = {"stack", "grafana", "repository", "live", "live-code", "rag", "replan"}


def run_tests(mode: str, dsn: str, retained_schema: str = "") -> int:
    env = {
        **os.environ,
        "AI_AGENT_TEST_POSTGRES_DSN": dsn,
        "AI_AGENT_TEST_RETAINED_SCHEMA": retained_schema,
        "AI_AGENT_RUN_LIVE_STACK": "1" if mode == "stack" else "0",
        "AI_AGENT_RUN_LIVE_REPOSITORY": "1" if mode == "repository" else "0",
        "AI_AGENT_RUN_LIVE_GRAFANA": "1" if mode == "grafana" else "0",
        "AI_AGENT_RUN_LIVE_LLM": "1" if mode == "live" else "0",
        "AI_AGENT_RUN_LIVE_CODE": "1" if mode == "live-code" else "0",
        "AI_AGENT_RUN_LIVE_RAG": "1" if mode == "rag" else "0",
        "AI_AGENT_RUN_LIVE_REPLAN": "1" if mode == "replan" else "0",
    }
    if mode in DEMO_TESTS:
        test = DEMO_TESTS[mode]
        module = {
            "stack": "test_live_stack",
            "grafana": "test_grafana_alert",
            "replan": "test_replanning",
            "repository": "test_live_repository",
        }.get(mode, "test_live_investigation")
        args = [
            "-s",
            f"tests/integration/application/{module}.py::{test}",
        ]
    elif mode == "full":
        args = []
    else:
        args = ["-s", "tests/integration/application/test_run_worker.py"]
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-rs", *args],
        cwd=ROOT,
        env=env,
        check=False,
    ).returncode


def main(mode: str, keep: bool) -> int:
    return run_with_demo_database(
        partial(run_tests, mode), live=mode in LIVE_MODES, keep=keep
    )


def run_with_demo_database(run, *, live: bool, keep: bool) -> int:
    if live or keep:
        try:
            settings = Settings()
            if keep and (
                settings.checkpoint_dsn is None or settings.checkpoint_schema is None
            ):
                print(
                    "Для --keep задайте AI_AGENT_CHECKPOINT_DSN "
                    "и AI_AGENT_CHECKPOINT_SCHEMA.",
                    file=sys.stderr,
                )
                return 1
            model_listed = not live or asyncio.run(configured_model_is_listed(settings))
        except httpx.HTTPError, ValueError, KeyError, TypeError:
            print(
                "Не удалось проверить llama-server. Проверьте запуск модели "
                "и AI_AGENT_LLM_BASE_URL.",
                file=sys.stderr,
            )
            return 1
        if not model_listed:
            print(
                "Модель из AI_AGENT_LLM_MODEL не найдена в /v1/models.", file=sys.stderr
            )
            return 1
        if keep:
            return run(
                settings.checkpoint_dsn.get_secret_value(),
                settings.checkpoint_schema,
            )

    if any(shutil.which(command) is None for command in ("initdb", "pg_ctl")):
        print("Нужен локальный PostgreSQL с initdb и pg_ctl в PATH.", file=sys.stderr)
        return 1
    with TemporaryDirectory(prefix="ai11pg-", dir="/tmp") as directory:
        data = str(Path(directory) / "data")
        subprocess.run(
            [
                "initdb",
                "-D",
                data,
                "-A",
                "trust",
                "-U",
                "ai_demo",
                "--no-locale",
                "--encoding=UTF8",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        subprocess.run(
            [
                "pg_ctl",
                "-D",
                data,
                "-l",
                str(Path(directory) / "postgres.log"),
                "-o",
                f"-h '' -k {directory}",
                "-w",
                "start",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        try:
            return run(f"host={directory} dbname=postgres user=ai_demo", "")
        finally:
            subprocess.run(
                ["pg_ctl", "-D", data, "-m", "fast", "-w", "stop"],
                check=True,
                stdout=subprocess.DEVNULL,
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Локальный прогон AI-расследования")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--stack",
        dest="mode",
        action="store_const",
        const="stack",
        help="поиск исключения по стеку TypeScript и сравнение ревизий",
    )
    mode.add_argument(
        "--grafana",
        dest="mode",
        action="store_const",
        const="grafana",
        help="алерт о росте 5xx без подсказок для Qwen, локальный MCP",
    )
    mode.add_argument(
        "--repository",
        dest="mode",
        action="store_const",
        const="repository",
        help="проверка релиза, переменных окружения и импортов с Qwen и MCP",
    )
    mode.add_argument(
        "--replan",
        dest="mode",
        action="store_const",
        const="replan",
        help="пересмотр гипотезы с Qwen по стеку и импорту",
    )
    mode.add_argument(
        "--rag",
        dest="mode",
        action="store_const",
        const="rag",
        help="поиск через MCP, затем расследование с Qwen и BGE-M3",
    )
    mode.add_argument(
        "--full",
        dest="mode",
        action="store_const",
        const="full",
        help="все тесты без живой модели",
    )
    mode.add_argument(
        "--live",
        dest="mode",
        action="store_const",
        const="live",
        help="Qwen и локальный MCP",
    )
    mode.add_argument(
        "--completed",
        dest="mode",
        action="store_const",
        const="completed",
        help="детерминированное расследование с известной причиной",
    )
    mode.add_argument(
        "--live-code",
        dest="mode",
        action="store_const",
        const="live-code",
        help="расследование Qwen на синтетических логах, метриках и коде",
    )
    parser.set_defaults(mode="default")
    parser.add_argument(
        "--keep", action="store_true", help="сохранить расследование в настроенной базе"
    )
    args = parser.parse_args()
    if args.keep and args.mode not in DEMO_TESTS:
        parser.error(
            "--keep используется только вместе с --live, --completed, "
            "--live-code, --rag, --stack, --repository, --grafana или --replan"
        )
    if args.mode == "rag":
        if find_spec("qdrant_client") is None:
            parser.error("Для --rag запустите uv run --locked --extra rag")
        settings = Settings()
        try:
            with httpx.Client(timeout=3, trust_env=False) as client:
                response = client.get(f"http://127.0.0.1:{settings.rag_port}/v1/models")
                response.raise_for_status()
                if settings.rag_model not in [
                    item["id"] for item in response.json()["data"]
                ]:
                    parser.error("Проверьте AI_AGENT_RAG_MODEL и --alias модели")
        except httpx.HTTPError, ValueError, KeyError, TypeError:
            parser.error("Проверьте сервер эмбеддингов и AI_AGENT_RAG_PORT")
    raise SystemExit(main(args.mode, args.keep))
