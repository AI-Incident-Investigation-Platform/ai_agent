import argparse
import asyncio
import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from ai_agent.application.services.llm_probe import configured_model_is_listed
from ai_agent.core.config import Settings

ROOT = Path(__file__).resolve().parents[1]


def main(full: bool, live: bool) -> int:
    if live:
        try:
            model_listed = asyncio.run(configured_model_is_listed(Settings()))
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
            env = {
                **os.environ,
                "AI_AGENT_TEST_POSTGRES_DSN": (
                    f"host={directory} dbname=postgres user=ai_demo"
                ),
                "AI_AGENT_RUN_LIVE_LLM": "1" if live else "0",
            }
            if live:
                args = [
                    "-s",
                    "tests/integration/application/test_live_investigation.py",
                ]
            elif full:
                args = []
            else:
                args = ["-s", "tests/integration/application/test_run_worker.py"]
            return subprocess.run(
                [sys.executable, "-m", "pytest", "-q", "-rs", *args],
                cwd=ROOT,
                env=env,
                check=False,
            ).returncode
        finally:
            subprocess.run(
                ["pg_ctl", "-D", data, "-m", "fast", "-w", "stop"],
                check=True,
                stdout=subprocess.DEVNULL,
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Локальный прогон AI-расследования")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--full", action="store_true", help="все тесты без живой модели")
    mode.add_argument("--live", action="store_true", help="Qwen и локальный MCP")
    args = parser.parse_args()
    raise SystemExit(main(args.full, args.live))
