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


@pytest.mark.parametrize(
    "fake",
    [
        "// throw new MissingRateError()",
        'const text = "throw new MissingRateError()";',
        "/* throw new MissingRateError() */",
        "const s = `throw new MissingRateError()`;",
        "throw new MissingRateError(",
        "throw new A(); throw new B();",
    ],
)
def test_typescript_requires_one_actual_throw(fake):
    from ai_agent.agent.source_inspection import typescript_site

    assert typescript_site("lib/index.ts", fake, 1) == (None, None)


def test_typescript_alias_and_ambiguous_binding():
    from ai_agent.agent.source_inspection import typescript_site

    code = """import { lookup as live } from './rates';
import { lookup as old } from './legacy';
export function calc() { return live(); }
"""
    assert typescript_site("src/index.ts", code, 3) == (None, "src/rates.ts")
    assert typescript_site("src/index.ts", code.replace("as old", "as live"), 3) == (
        None,
        None,
    )
    assert typescript_site("src/index.tsx", "throw new MissingRateError();", 1) == (
        "MissingRateError",
        None,
    )


def test_python_alias_and_ambiguous_binding():
    import ast

    from ai_agent.agent.source_inspection import python_call_target

    code = """from .rates import lookup as live
from .legacy import lookup as old
def calculate(): return live()
"""
    assert python_call_target("app/index.py", ast.parse(code), 3) == "app/rates.py"
    assert (
        python_call_target(
            "app/index.py", ast.parse(code.replace("as old", "as live")), 3
        )
        is None
    )


def test_shadowed_import_does_not_identify_a_callee():
    import ast

    from ai_agent.agent.source_inspection import python_call_target, typescript_site

    python = "from .rates import lookup\ndef run(lookup): return lookup()"
    ts = "import { lookup } from './rates';\nfunction run(lookup) { return lookup(); }"
    assert python_call_target("app/api.py", ast.parse(python), 2) is None
    assert typescript_site("app/api.ts", ts, 2) == (None, None)
