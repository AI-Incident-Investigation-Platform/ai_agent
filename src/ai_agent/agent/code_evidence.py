import ast
import re
from datetime import datetime
from hashlib import sha256
from uuid import uuid5

from ai_agent.agent.source_inspection import python_call_target, typescript_site
from ai_agent.domain.models import Evidence, InvestigationContext, SourceLink


def _pool_call(node, method, args):
    if not isinstance(node, ast.Await) or not isinstance(node.value, ast.Call):
        return None
    call = node.value
    func = call.func
    if (
        isinstance(func, ast.Attribute)
        and func.attr == method
        and not call.keywords
        and all(isinstance(arg, ast.Name) for arg in call.args)
        and [arg.id for arg in call.args] == args
    ):
        match func.value:
            case ast.Name(id=name):
                return name
            case ast.Attribute(value=ast.Name(id=owner), attr=attr):
                return f"{owner}.{attr}"
    return None


def _assignment(stmt):
    match stmt:
        case ast.Assign(targets=[ast.Name(id=name)], value=value):
            return name, value
        case ast.AnnAssign(target=ast.Name(id=name), value=value):
            return name, value
    return None, None


def _uses_connection(query, conn: str) -> bool:
    if not isinstance(query, ast.Await) or not isinstance(query.value, ast.Call):
        return False
    used = False
    for node in ast.walk(query):
        if isinstance(node, ast.NamedExpr) or (
            isinstance(node, ast.Attribute) and node.attr in {"close", "release"}
        ):
            return False
        if isinstance(node, ast.Name) and node.id == conn:
            used = True
    return used


def _early_return(fn: ast.AsyncFunctionDef, line: int) -> str | None:
    for index, stmt in enumerate(fn.body):
        if not isinstance(stmt, ast.If) or stmt.orelse or index < 2:
            continue
        match stmt.body:
            case [ast.Return(value=ast.Name(id=value), lineno=at)] if at == line:
                pass
            case _:
                continue
        match stmt.test:
            case ast.Name(id=test):
                pass
            case ast.Compare(
                left=ast.Name(id=test),
                ops=[ast.IsNot()],
                comparators=[ast.Constant(value=None)],
            ):
                pass
            case _:
                return None
        conn, acquire = _assignment(fn.body[index - 2])
        result, query = _assignment(fn.body[index - 1])
        pool = _pool_call(acquire, "acquire", [])
        if (
            not pool
            or not conn
            or result != test
            or test != value
            or len({pool.split(".")[0], conn, result}) != 3
            or not _uses_connection(query, conn)
        ):
            return None
        for later in fn.body[index + 1 :]:
            if isinstance(later, ast.Expr):
                return (
                    value
                    if _pool_call(later.value, "release", [conn]) == pool
                    else None
                )
            target, operation = _assignment(later)
            if target in (conn, pool.split(".")[0]) or not _uses_connection(
                operation, conn
            ):
                return None
    return None


def _delegation(
    tree: ast.Module, fn: ast.AsyncFunctionDef, path: str, line: int
) -> str | None:
    body = fn.body[1:] if ast.get_docstring(fn) is not None else fn.body
    match body:
        case [ast.Return(value=ast.Await(value=ast.Call() as call), lineno=at)] if (
            at == line
        ):
            pass
        case _:
            return None
    if not all(isinstance(arg, ast.Name) for arg in call.args) or call.keywords:
        return None
    match call.func:
        case ast.Name(id=target):
            module_call = False
        case ast.Attribute(value=ast.Name(id=target)):
            module_call = True
        case _:
            return None
    if any(isinstance(arg, ast.arg) and arg.arg == target for arg in ast.walk(fn.args)):
        return None
    paths = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name == target:
                return None
            continue
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            continue
        if not isinstance(node, (ast.ImportFrom, ast.Import)):
            return None
        for alias in node.names:
            if alias.name == "*":
                return None
            if (alias.asname or alias.name.split(".")[0]) != target:
                continue
            if isinstance(node, ast.Import):
                if not module_call or (not alias.asname and "." in alias.name):
                    return None
                module = alias.name
            else:
                if module_call or not node.module:
                    return None
                module = node.module
                if node.level:
                    base = path.split("/")[: -node.level]
                    if not base:
                        return None
                    module = ".".join([*base, module])
            paths.append(module.replace(".", "/") + ".py")
    return paths[0] if len(paths) == 1 and paths[0] != path else None


def _functions(tree: ast.Module):
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and not node.decorator_list:
            yield from (
                method
                for method in node.body
                if isinstance(method, ast.AsyncFunctionDef)
            )
        elif isinstance(node, ast.AsyncFunctionDef):
            yield node


def code_evidence(
    context: InvestigationContext,
    args: dict,
    result: dict,
    source: SourceLink,
    collected_at: datetime,
    frames: tuple[str, ...] = (),
) -> Evidence | None:
    if (
        len(context.service_ids) != 1
        or len(result["items"]) != 1
        or len(result["source_refs"]) != 1
        or result["status"] != "ok"
        or result.get("truncated") is not False
        or result.get("error")
        or args.get("project_id") != str(context.project_id)
    ):
        return None
    item = result["items"][0]
    if (
        not isinstance(item, dict)
        or item.get("truncated") is not False
        or not isinstance(item.get("content_excerpt"), str)
        or any(
            not isinstance(args.get(k), str) or not args[k] or item.get(k) != args[k]
            for k in ("repository", "ref", "path")
        )
    ):
        return None
    content = item["content_excerpt"]
    if len(content.encode()) > 100000:
        return None
    repo, ref, path = args["repository"], args["ref"], args["path"]
    prefix = f"{repo}/{ref}/{path}#L"
    anchor = re.fullmatch(
        re.escape(prefix) + r"([1-9][0-9]{0,5})", source.source_id or ""
    )
    if not anchor:
        return None
    line = int(anchor[1])
    location = f"{path}:{line}"
    if path.endswith((".ts", ".tsx")):
        raised, target = typescript_site(path, content, line)
    elif path.endswith(".py"):
        try:
            tree = ast.parse(content)
        except SyntaxError, ValueError, RecursionError:
            return None
        names = [
            node.exc.func.id
            for node in ast.walk(tree)
            if isinstance(node, ast.Raise)
            and node.lineno == line
            and isinstance(node.exc, ast.Call)
            and isinstance(node.exc.func, ast.Name)
        ]
        raised = names[0] if len(names) == 1 else None
        target = python_call_target(path, tree, line)
    else:
        return None
    metadata = {"revision": ref}
    excerpt = None
    if location in frames and raised and re.fullmatch(r"[a-zA-Z_]\w{0,119}", raised):
        statement = (
            content.replace("\r\n", "\n").replace("\r", "\n").split("\n")[line - 1]
        )
        metadata.update(
            raised=raised,
            frame=location,
            line_hash=sha256(statement.encode()).hexdigest(),
        )
        summary = f"{location} — создание исключения {raised} (ревизия {ref})"
    elif target and location in frames:
        metadata.update(frame=location, call_target=target)
        summary = f"{location} вызывает функцию из {target}"
    elif path.endswith(".py"):
        for fn in _functions(tree):
            if fn.decorator_list or not fn.lineno <= line <= fn.end_lineno:
                continue
            delegation = _delegation(tree, fn, path, line)
            variable = delegation or _early_return(fn, line)
            if variable:
                break
        else:
            return None
        if delegation:
            metadata.update(delegate=variable, path=path)
            summary = f"{location} передаёт вызов в {variable} без захвата соединения"
            excerpt = None
        else:
            metadata["location"] = location
            summary = f"{location} — ранний возврат обходит освобождение соединения"
            excerpt = f"return {variable}"
    else:
        return None
    if source.url and (
        source.url.path != f"/{repo}/blob/{ref}/{path}"
        or source.url.fragment != f"L{line}"
    ):
        return None
    return Evidence(
        id=uuid5(context.investigation_id, source.source_id),
        investigation_id=context.investigation_id,
        source=source.model_copy(update={"metadata": metadata}),
        title=location,
        summary=summary,
        excerpt=excerpt,
        service_ids=context.service_ids,
        hypothesis_ids=[],
        collected_at=collected_at,
    )


def added_line_hash(patch: str, line: int) -> str | None:
    old = new = position = 0
    digest = None
    for row in patch.splitlines():
        if row.startswith("@@"):
            header = re.fullmatch(
                r"@@ -\d{1,8}(?:,(\d{1,8}))? \+(\d{1,8})(?:,(\d{1,8}))? @@.*", row
            )
            if not header or old or new or int(header[2]) < position:
                return None
            old, position, new = (
                int(header[1] or 1),
                int(header[2]),
                int(header[3] or 1),
            )
        elif row.startswith(("+", "-", " ")):
            if row.startswith("+") and position == line:
                digest = sha256(row[1:].encode()).hexdigest()
            if not row.startswith("+"):
                old -= 1
            if not row.startswith("-"):
                new -= 1
                position += 1
            if min(old, new) < 0:
                return None
        elif row != r"\ No newline at end of file":
            return None
    return digest if not old and not new else None


def comparison_evidence(
    context: InvestigationContext,
    args: dict,
    result: dict,
    source: SourceLink,
    existing: list[dict],
    collected_at: datetime,
) -> Evidence | None:
    if (
        result["status"] != "ok"
        or result.get("truncated") is not False
        or result.get("error")
        or len(result["items"]) != 1
        or args.get("project_id") != str(context.project_id)
    ):
        return None
    change = result["items"][0]
    if not isinstance(change, dict) or not all(
        isinstance(change.get(k), str)
        for k in ("head", "base", "line_hash", "repository")
    ):
        return None
    frame = f"{args.get('path')}:{args.get('line')}"
    for entry in existing:
        meta = entry["source"]["metadata"]
        if (
            entry["source"]["source_type"] == "github"
            and meta.get("raised")
            and meta.get("frame") == frame
            and meta.get("revision") == change["head"]
            and meta.get("line_hash") == change["line_hash"]
            and entry["source"]["source_id"].startswith(change["repository"] + "/")
        ):
            site = Evidence.model_validate(entry)
            return site.model_copy(
                update={
                    "id": uuid5(site.id, "diff:" + change["base"]),
                    "source": source.model_copy(
                        update={"metadata": {"compared_site": str(site.id)}}
                    ),
                    "title": f"Сравнение версий для {frame}",
                    "summary": (
                        f"Строка {frame} добавлена в сравнении "
                        f"{change['base']} → {change['head']}"
                    ),
                    "collected_at": collected_at,
                }
            )
    return None
