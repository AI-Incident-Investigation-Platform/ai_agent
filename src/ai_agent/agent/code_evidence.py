import ast
from datetime import datetime
from uuid import uuid5

from ai_agent.domain.models import Evidence, InvestigationContext, SourceLink


def _pool_call(node, method, args):
    if not isinstance(node, ast.Await) or not isinstance(node.value, ast.Call):
        return None
    call = node.value
    func = call.func
    if (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and func.attr == method
        and not call.keywords
        and all(isinstance(arg, ast.Name) for arg in call.args)
        and [arg.id for arg in call.args] == args
    ):
        return func.value.id
    return None


def _before_release(
    body: list[ast.stmt], pool: str, conn: str
) -> tuple[int, str] | None:
    for index, stmt in enumerate(body):
        match stmt:
            case ast.Assign(targets=[ast.Name(id=target)], value=ast.Await(value=call)):
                if target in (pool, conn) or not isinstance(call, ast.Call):
                    return None
                if any(
                    isinstance(n, ast.Attribute) and n.attr in {"release", "close"}
                    for n in ast.walk(call)
                ):
                    return None
            case ast.If(
                test=ast.Name(id=test),
                body=[ast.Return(value=ast.Name(id=value)) as ret],
                orelse=[],
            ) if test == value:
                if any(
                    isinstance(later, ast.Expr)
                    and _pool_call(later.value, "release", [conn]) == pool
                    for later in body[index + 1 :]
                ):
                    return ret.lineno, value
                return None
            case _:
                return None
    return None


def _delegation(tree: ast.Module) -> tuple[int, str] | None:
    match tree.body:
        case [
            ast.ImportFrom(
                module=module, level=0, names=[ast.alias(name=name, asname=None)]
            ),
            ast.AsyncFunctionDef(
                decorator_list=[],
                body=[
                    ast.Return(
                        value=ast.Await(
                            value=ast.Call(
                                func=ast.Name(id=target), args=args, keywords=[]
                            )
                        )
                    ) as ret
                ],
            ),
        ] if (
            module and name == target and all(isinstance(arg, ast.Name) for arg in args)
        ):
            return ret.lineno, module.replace(".", "/") + ".py"
    return None


def _early_return(tree: ast.Module) -> tuple[int, str] | None:
    matches = []
    for fn in tree.body:
        if not isinstance(fn, ast.AsyncFunctionDef) or fn.decorator_list:
            continue
        for index, stmt in enumerate(fn.body):
            if not isinstance(stmt, ast.Assign) or len(stmt.targets) != 1:
                continue
            pool = _pool_call(stmt.value, "acquire", [])
            if pool and isinstance(stmt.targets[0], ast.Name):
                match = _before_release(fn.body[index + 1 :], pool, stmt.targets[0].id)
                if match:
                    matches.append(match)
    return matches[0] if len(matches) == 1 else None


def code_evidence(
    context: InvestigationContext,
    args: dict,
    result: dict,
    source: SourceLink,
    collected_at: datetime,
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
            not args.get(k) or item.get(k) != args[k]
            for k in ("repository", "ref", "path")
        )
    ):
        return None
    content = item["content_excerpt"]
    if len(content) > 500:
        return None
    try:
        tree = ast.parse(content)
    except SyntaxError, ValueError, RecursionError:
        return None
    delegation = _delegation(tree)
    match = delegation or _early_return(tree)
    if match is None:
        return None
    line, variable = match
    repo, ref, path = args["repository"], args["ref"], args["path"]
    location = f"{path}:{line}"
    metadata = {"revision": ref}
    if delegation:
        metadata.update(delegate=variable, path=path)
        summary = f"{location} передаёт вызов в {variable} без захвата соединения"
        excerpt = None
    else:
        metadata["location"] = location
        summary = f"{location} — ранний возврат обходит освобождение соединения"
        excerpt = f"return {variable}"
    if source.source_id != f"{repo}/{ref}/{path}#L{line}":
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
