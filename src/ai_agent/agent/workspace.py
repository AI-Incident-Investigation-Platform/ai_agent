import os
import stat
from contextlib import ExitStack
from pathlib import Path

from ai_agent.agent.source_inspection import inspect_source
from ai_agent.core.config import valid_source_path

_MAX_FILE = 128 * 1024
_MAX_BYTES = 8 * 1024 * 1024
_SKIP = {".git", ".venv", "node_modules", "__pycache__", ".pytest_cache", ".ruff_cache"}


def _read(directory: int, name: str) -> bytes | None:
    info = os.stat(name, dir_fd=directory, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > _MAX_FILE:
        return None
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as stream:
        current = os.fstat(fd)
        if not os.path.samestat(info, current) or current.st_nlink != 1:
            return None
        return stream.read(_MAX_FILE + 1)


def inspect_workspace(root: Path, path: str | None = None) -> dict:
    facts = {}
    scanned = skipped = total = directories = 0
    truncated = False
    flags = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
    with ExitStack() as stack:
        directory = os.open(root, flags)
        stack.callback(os.close, directory)
        if path:
            parts = path.split("/")
            if not valid_source_path(path) or _SKIP.intersection(
                path.casefold().split("/")
            ):
                raise ValueError("Invalid source path")
            for part in parts[:-1]:
                directory = os.open(part, flags, dir_fd=directory)
                stack.callback(os.close, directory)
            entries = [(".", [], [parts[-1]], directory)]
        else:
            entries = os.fwalk(".", dir_fd=directory, follow_symlinks=False)
        for base, dirs, names, current in entries:
            directories += 1
            if directories > 1500:
                truncated = True
                break
            dirs[:] = sorted(
                d
                for d in dirs
                if d.casefold() not in _SKIP
                and valid_source_path(d)
                and len(base) + len(d) < 230
            )
            for name in sorted(names):
                relative = path or str(Path(base) / name)
                if scanned + skipped >= 1500 or total >= _MAX_BYTES:
                    truncated = True
                    break
                if not valid_source_path(relative):
                    skipped += 1
                    continue
                try:
                    raw = _read(current, name)
                    if raw is None or len(raw) > _MAX_FILE or b"\x00" in raw:
                        skipped += 1
                        continue
                    total += len(raw)
                    info = inspect_source(relative, raw.decode("utf-8-sig"))
                except OSError, ValueError, RecursionError:
                    skipped += 1
                    continue
                scanned += 1
                if path or any(info.values()) or name in {".env", ".env.example"}:
                    facts[relative] = info
            if truncated:
                break
    findings = []
    for env, data in facts.items():
        if Path(env).name != ".env":
            continue
        example = facts.get(env + ".example")
        if example is not None:
            missing = sorted(set(example["present"]) - set(data["present"]))
            findings.append(
                {
                    "path": env,
                    "missing_in_env": missing[:20],
                    "empty": data["empty"][:20],
                }
            )
    selected = sorted(
        facts, key=lambda p: (not facts[p]["required"], not facts[p]["references"], p)
    )
    files = {}
    for p in selected[:10]:
        entry = {k: v[:8] for k, v in facts[p].items() if v}
        if sum(len(str(v)) for v in files.values()) + len(str(entry)) > 3200:
            truncated = True
            break
        if any(len(v) > 8 for v in facts[p].values()):
            truncated = True
        files[p] = entry
    return {
        "scanned": scanned,
        "skipped": skipped,
        "truncated": truncated or len(selected) > 10 or len(findings) > 4,
        "comparisons": findings[:4],
        "files": files,
    }
