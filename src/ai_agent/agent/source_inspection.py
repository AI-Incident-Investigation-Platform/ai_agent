import ast
import re
import sys
from io import StringIO
from pathlib import PurePosixPath

from dotenv.parser import parse_stream

_KEY = r"[A-Z_][A-Z0-9_]{0,63}"
_CONFIG_REF = re.compile(rf"(?<!\$)\$\{{({_KEY})(?=\}}|[:?+-])([:]?\?)?")
_CODE_REF = re.compile(
    r"""//[^\n]*|/\*.*?(?:\*/|\Z)|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\x60[^\x60]*\x60"""
    r"""|\b(?:from|import|require)\s*(?:\(\s*)?["'](?P<link>\.{1,2}/[a-zA-Z0-9_./-]{1,140})["']"""
    rf"""|\bprocess\.env\.(?P<property>{_KEY})\b"""
    rf"""|\bprocess\.env\[\s*["'](?P<index>{_KEY})["']\s*\]"""
    r"""|\b(?:os\.(?:Getenv|LookupEnv)|System\.getenv|Environment\.GetEnvironmentVariable|env::var)"""
    rf"""\(\s*"(?P<arg>{_KEY})"\s*\)(?P<guard>\s*(?:\?\?\s*throw\b|\.(?:expect|unwrap)\())?""",
    re.DOTALL,
)
_JS_TYPES = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}
_CODE_TYPES = _JS_TYPES | {".go", ".cs", ".java", ".rs"}
_CONFIG_TYPES = {
    ".yml",
    ".yaml",
    ".properties",
    ".toml",
    ".conf",
    ".sh",
    ".json",
    ".ini",
    ".xml",
}


def _relative_import(file: PurePosixPath, link: str) -> str | None:
    if file.is_absolute() or ".." in file.parts or link.endswith(("/", "/..", "/.")):
        return None
    parts = list(file.parent.parts)
    for part in link.split("/"):
        if part == "..":
            if not parts:
                return None
            parts.pop()
        elif part not in {"", "."}:
            parts.append(part)
    if not parts or not re.fullmatch(
        r"(?:[a-zA-Z0-9_-]+/)*[a-zA-Z0-9_-]+(?:\.[a-zA-Z0-9_-]+)*", "/".join(parts)
    ):
        return None
    target = PurePosixPath(*parts)
    if not target.suffix:
        target = target.with_suffix(file.suffix)
    if (
        target.suffix in (_JS_TYPES if file.suffix in _JS_TYPES else {".py"})
        and target != file
    ):
        return str(target)
    return None


def _python_imports(file: PurePosixPath, tree: ast.Module):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules = [name.name for name in node.names]
            level = 0
        elif isinstance(node, ast.ImportFrom):
            modules = (
                [node.module] if node.module else [name.name for name in node.names]
            )
            level = node.level
        else:
            continue
        if level and level >= len(file.parts):
            continue
        for module in modules:
            if not level and module.split(".")[0] in sys.stdlib_module_names:
                continue
            path = module.replace(".", "/") + ".py"
            if level:
                path = _relative_import(file, "../" * (level - 1) + path)
            if path and path != str(file) and re.fullmatch(r"[a-zA-Z0-9_/]+\.py", path):
                yield path


def _python_refs(text: str, file: PurePosixPath, imports: set[str]):
    try:
        tree = ast.parse(text)
    except SyntaxError, ValueError, RecursionError:
        return
    imports.update(_python_imports(file, tree))
    for node in ast.walk(tree):
        match node:
            case ast.Subscript(
                value=ast.Attribute(value=ast.Name(id="os"), attr="environ"),
                slice=key,
                ctx=ast.Load(),
            ):
                required = True
            case ast.Call(
                func=ast.Attribute(value=ast.Name(id="os"), attr="getenv"),
                args=[key, *_],
            ):
                required = False
            case ast.Call(
                func=ast.Attribute(
                    value=ast.Attribute(value=ast.Name(id="os"), attr="environ"),
                    attr="get",
                ),
                args=[key, *_],
            ):
                required = False
            case _:
                continue
        if (
            isinstance(key, ast.Constant)
            and isinstance(key.value, str)
            and re.fullmatch(_KEY, key.value)
        ):
            yield key.value, required


def inspect_source(path: str, text: str) -> dict[str, list[str]]:
    file = PurePosixPath(path)
    imports: set[str] = set()
    present, empty, required, references = set(), set(), set(), set()
    if file.name == ".env" or file.name.startswith(".env."):
        values = {}
        for binding in parse_stream(StringIO(text.removeprefix("\ufeff"))):
            if binding.error:
                raise ValueError("Invalid dotenv syntax")
            if binding.key:
                values[binding.key] = binding.value
        for key, value in values.items():
            if value is not None and re.fullmatch(_KEY, key):
                present.add(key)
                if not value.strip():
                    empty.add(key)
    elif file.suffix == ".py":
        for key, mandatory in _python_refs(text, file, imports):
            references.add(key)
            if mandatory:
                required.add(key)
    elif file.suffix in _CODE_TYPES:
        for match in _CODE_REF.finditer(text):
            if match["link"] and file.suffix in _JS_TYPES:
                if target := _relative_import(file, match["link"]):
                    imports.add(target)
            key = match["property"] or match["index"] or match["arg"]
            if key:
                references.add(key)
                if match["guard"]:
                    required.add(key)
    elif file.suffix in _CONFIG_TYPES or file.name == "Dockerfile":
        for line in text.splitlines():
            for match in _CONFIG_REF.finditer(line.partition("#")[0]):
                references.add(match[1])
                if match[2]:
                    required.add(match[1])
    return {
        "imports": sorted(imports),
        "present": sorted(present),
        "empty": sorted(empty),
        "required": sorted(required),
        "references": sorted(references),
    }


def setting_locations(observations: list[dict], key: str | None) -> list[str]:
    if not isinstance(key, str) or not re.fullmatch(_KEY, key):
        return []
    locations = []
    for item in observations:
        if item["status"] != "ok":
            continue
        data = item.get("diagnostic", {})
        if item["tool_name"] == "inspect_workspace":
            files = data.get("files", {})
        elif item["tool_name"] == "github_get_file" and data.get("path"):
            files = {data["path"]: data}
        else:
            continue
        for path, facts in files.items():
            if key in facts.get("references", []) or key in facts.get("present", []):
                locations.append(path)
    return list(dict.fromkeys(locations))[:3]


def _ts_nodes(root):
    pending = [root]
    while pending:
        node = pending.pop()
        yield node
        pending.extend(reversed(node.named_children))


def typescript_site(path: str, text: str, line: int) -> tuple[str | None, str | None]:
    import tree_sitter_typescript as ts
    from tree_sitter import Language, Parser

    language = ts.language_tsx() if path.endswith(".tsx") else ts.language_typescript()
    root = Parser(Language(language)).parse(text.encode()).root_node
    if root.has_error:
        return None, None
    bindings = {}
    calls, raised = [], []
    shadowed = set()
    for node in _ts_nodes(root):
        if node.type == "import_statement":
            source = node.child_by_field_name("source")
            if not source:
                continue
            link = source.text.decode()[1:-1]
            target = (
                _relative_import(PurePosixPath(path), link)
                if link.startswith(("./", "../"))
                else None
            )
            for spec in _ts_nodes(node):
                if spec.type == "import_specifier":
                    local = spec.child_by_field_name(
                        "alias"
                    ) or spec.child_by_field_name("name")
                    if local:
                        bindings.setdefault(local.text, []).append(target)
        if node.type in {
            "variable_declarator",
            "function_declaration",
            "required_parameter",
            "optional_parameter",
        }:
            binding = node.child_by_field_name("name") or node.child_by_field_name(
                "pattern"
            )
            if binding:
                shadowed.add(binding.text)
        if node.start_point.row + 1 != line:
            continue
        if node.type == "call_expression":
            fn = node.child_by_field_name("function")
            if fn and fn.type == "identifier":
                calls.append(fn.text)
        if node.type == "throw_statement" and node.named_child_count == 1:
            expr = node.named_children[0]
            constructor = expr.child_by_field_name("constructor")
            if (
                expr.type == "new_expression"
                and constructor
                and constructor.type == "identifier"
            ):
                raised.append(constructor.text.decode())
    targets = [
        p for name in calls if name not in shadowed for p in bindings.get(name, [])
    ]
    return (
        raised[0] if len(raised) == 1 else None,
        targets[0] if len(targets) == 1 else None,
    )


def python_call_target(path: str, tree: ast.Module, line: int) -> str | None:
    calls = {
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.lineno == line
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.arg):
            calls.discard(node.arg)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            calls.discard(node.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            calls.discard(node.name)
    targets = []
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                if (alias.asname or alias.name) in calls:
                    targets.extend(
                        _python_imports(
                            PurePosixPath(path),
                            ast.Module(body=[node], type_ignores=[]),
                        )
                    )
    return targets[0] if len(targets) == 1 else None
