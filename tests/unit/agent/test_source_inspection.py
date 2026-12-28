import pytest

from ai_agent.agent.source_inspection import inspect_source


@pytest.mark.parametrize("filename", [".env", "app/.env.example"])
def test_env_extracts_names_only_and_keeps_last_assignment(filename, monkeypatch):
    monkeypatch.setenv("INHERITED", "")
    text = """# COMMENT=example
export API_KEY=private
DB_URL=
TOKEN="  "
PRIVATE_KEY='sensitive
DO_NOT_PARSE=hidden
'
HOST=${INHERITED}
DB_URL=postgres://user:pass@db
PORT=
INVALID-KEY=unsafe
"""
    assert inspect_source(filename, text) == {
        "present": ["API_KEY", "DB_URL", "HOST", "PORT", "PRIVATE_KEY", "TOKEN"],
        "empty": ["PORT", "TOKEN"],
        "required": [],
        "references": [],
        "imports": [],
    }


def test_python_distinguishes_lookup_from_required_access():
    code = """import os
from ..database import open_pool
from . import adapter
from ...escape import bad
import shop.utils as util
# os.environ["HIDDEN"]
os.environ["WRITE"] = "value"
db = os.environ["DB_URL"]
host = os.getenv("HOST", "private")
port = os.environ.get("PORT")
dynamic = os.environ[key]
"""
    data = inspect_source("shop/api/main.py", code)
    assert data["references"] == ["DB_URL", "HOST", "PORT"]
    assert data["required"] == ["DB_URL"]
    assert data["imports"] == [
        "shop/api/adapter.py",
        "shop/database.py",
        "shop/utils.py",
    ]


@pytest.mark.parametrize(
    "file,expression,required",
    [
        ("app.go", 'os.LookupEnv("REDIS_URL")', False),
        ("app.go", 'os.Getenv("REDIS_URL")', False),
        ("app.ts", "process.env.REDIS_URL", False),
        ("app.js", 'process.env["REDIS_URL"]', False),
        ("App.java", 'System.getenv("REDIS_URL")', False),
        (
            "App.cs",
            'Environment.GetEnvironmentVariable("REDIS_URL") ?? throw new Exception()',
            True,
        ),
        ("main.rs", 'std::env::var("REDIS_URL").expect("private")', True),
    ],
)
def test_language_specific_references_skip_comments_and_strings(
    file, expression, required
):
    text = f"""// process.env.COMMENT
/* os.Getenv("BLOCK") */
hidden = "process.env.TEXT";
url = {expression};"""
    data = inspect_source(file, text)
    assert data["references"] == ["REDIS_URL"]
    assert data["required"] == (["REDIS_URL"] if required else [])


def test_config_defaults_and_guards():
    data = inspect_source(
        "compose.yml",
        """
    HOST: ${DB_HOST:-localhost}
    URL: ${DB_URL:?missing}
    TAG: ${TAG}
    LITERAL: $${DO_NOT_PARSE}
    # ${COMMENT:?}
    """,
    )
    assert data["references"] == ["DB_HOST", "DB_URL", "TAG"]
    assert data["required"] == ["DB_URL"]


def test_import_hints_do_not_escape_or_include_arbitrary_paths():
    code = """
import { save } from './storage';
import '../shared/log.js';
const app = require('./local');
import '../../outside.js';
import '/etc/passwd';
import './.env';
import './handlers.ts';
// import './comment';
"""
    assert inspect_source("src/handlers.ts", code)["imports"] == [
        "shared/log.js",
        "src/local.ts",
        "src/storage.ts",
    ]


def test_malformed_env_is_skipped_instead_of_reporting_missing_keys():
    with pytest.raises(ValueError, match="^Invalid dotenv syntax$"):
        inspect_source(".env", 'API_TOKEN="unfinished\nMISTAKEN_KEY=secret')
