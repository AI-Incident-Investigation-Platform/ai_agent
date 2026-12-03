import os
import socket
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def test_keep_cannot_run_the_full_suite_against_the_inspection_database():
    process = subprocess.run(
        [sys.executable, "scripts/demo_investigation.py", "--full", "--keep"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert process.returncode == 2
    assert "--keep используется только вместе с --live" in process.stderr


def test_live_demo_reports_unavailable_model_server_before_starting_postgres():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        process = subprocess.run(
            [sys.executable, "scripts/demo_investigation.py", "--live"],
            cwd=ROOT,
            env={
                **os.environ,
                "PATH": "",
                "NO_PROXY": "127.0.0.1",
                "no_proxy": "127.0.0.1",
                "AI_AGENT_LLM_BASE_URL": f"http://127.0.0.1:{sock.getsockname()[1]}/v1",
                "AI_AGENT_LLM_CONNECT_TIMEOUT_SECONDS": "1",
            },
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

    assert process.returncode == 1
    assert "llama-server" in process.stderr
    assert "AI_AGENT_LLM_BASE_URL" in process.stderr
    assert "Traceback" not in process.stderr
