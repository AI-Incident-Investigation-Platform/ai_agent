import argparse
import asyncio
import os
import shutil
import subprocess
import sys
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from ai_agent.application.services.llm_probe import configured_model_is_listed
from ai_agent.core.config import Settings

ROOT = Path(__file__).resolve().parents[1]
DEMO_TESTS = {
    "live": "test_live_model_collects_mcp_evidence_and_writes_rca",
    "completed": "test_verified_demo_writes_completed_rca",
    "live-code": "test_live_model_investigates_payment_code",
}
LIVE_MODES = {"live", "live-code"}


def run_tests(mode: str, dsn: str, retained_schema: str = "") -> int:
    env = {
        **os.environ,
        "AI_AGENT_TEST_POSTGRES_DSN": dsn,
        "AI_AGENT_TEST_RETAINED_SCHEMA": retained_schema,
        "AI_AGENT_RUN_LIVE_LLM": "1" if mode == "live" else "0",
        "AI_AGENT_RUN_LIVE_CODE": "1" if mode == "live-code" else "0",
    }
    if mode in DEMO_TESTS:
        test = DEMO_TESTS[mode]
        args = [
            "-s",
            f"tests/integration/application/test_live_investigation.py::{test}",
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
            "--keep используется только вместе с --live, --completed или --live-code"
        )
    raise SystemExit(main(args.mode, args.keep))
