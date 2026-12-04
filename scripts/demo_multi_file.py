import argparse
import json
import os
import subprocess
import sys
from functools import partial

from demo_investigation import ROOT, run_with_demo_database
from payment_stand import collect_stand_telemetry


def run_demo(dsn: str, schema: str, *, replay: bool, compose: bool) -> int:
    try:
        telemetry = json.dumps(collect_stand_telemetry()) if compose else ""
    except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"Стенд payments: {exc}", file=sys.stderr)
        return 1
    mode = "replay" if replay else "qwen"
    test = "test_multi_file_investigation_follows_the_timeout_to_its_config"
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-rs",
            "-s",
            f"tests/integration/application/test_multi_file_investigation.py::{test}[{mode}]",
        ],
        cwd=ROOT,
        env={
            **os.environ,
            "AI_AGENT_TEST_POSTGRES_DSN": dsn,
            "AI_AGENT_TEST_RETAINED_SCHEMA": schema,
            "AI_AGENT_RUN_LIVE_MULTI_FILE": "0" if replay else "1",
            "AI_AGENT_MULTI_FILE_TELEMETRY": telemetry,
        },
        check=False,
    ).returncode


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Расследование HTTP 500 с проверкой нескольких файлов"
    )
    parser.add_argument(
        "--replay", action="store_true", help="фиксированный прогон без llama-server"
    )
    parser.add_argument(
        "--compose",
        action="store_true",
        help="поднять payments, Prometheus, Loki и Grafana и дождаться алерта",
    )
    parser.add_argument(
        "--keep",
        action="store_true",
        help="сохранить результат в настроенной PostgreSQL",
    )
    args = parser.parse_args()
    raise SystemExit(
        run_with_demo_database(
            partial(run_demo, replay=args.replay, compose=args.compose),
            live=not args.replay,
            keep=args.keep,
        )
    )
