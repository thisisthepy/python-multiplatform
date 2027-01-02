"""`collect`: the specs in files and directories (SPEC N-18, #736)."""
import fnmatch
import importlib.util
import os
import sys
from pathlib import Path

from typedpython.spec.core import Spec
from typedpython.spec.source import Loader, from_source

PATTERNS = ("spec_*.py", "*_spec.py")
_SKIP = {"__pycache__", "node_modules", "build", "venv", "site-packages"}


class SpecError(Exception):
    """Two specs with the same id, a spec with none, or a file that cannot be imported."""


def _files(paths) -> list[Path]:
    found: list[Path] = []
    for p in map(Path, paths):
        if p.is_dir():
            for root, dirs, names in os.walk(p):
                dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in _SKIP)
                found += [Path(root, n) for n in sorted(names) if any(fnmatch.fnmatch(n, pat) for pat in PATTERNS)]
        elif p.is_file():
            found.append(p)
        else:
            raise SpecError(f"{p}: no such file or directory")
    return list(dict.fromkeys(f.resolve() for f in found))


def _import(path: Path):
    name, n = path.stem, 1
    while name in sys.modules and not (getattr(sys.modules[name], "__file__", None)
                                       and Path(sys.modules[name].__file__).resolve() == path):
        name, n = f"{path.stem}__{n}", n + 1
    spec = importlib.util.spec_from_file_location(name, path, loader=Loader(name, str(path)))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    sys.path.insert(0, str(path.parent))
    try:
        with from_source():
            spec.loader.exec_module(module)
    except Exception as e:
        sys.modules.pop(name, None)
        raise SpecError(f"{path}: cannot import: {type(e).__name__}: {e}") from e
    finally:
        sys.path.remove(str(path.parent))
    return module


def specs_of(module) -> list[Spec]:
    found = []
    for name, value in list(vars(module).items()):
        s = getattr(value, "__typedpython_spec__", None)
        if isinstance(s, Spec) and s.function is value and value.__module__ == module.__name__ \
                and name == value.__name__:
            found.append(s)
    return sorted(found, key=lambda s: s.line)


def collect(paths) -> list[Spec]:
    """Files named `spec_*.py` or `*_spec.py` in directories, and every file named explicitly."""
    result: list[Spec] = []
    by_id: dict[str, Spec] = {}
    for path in _files(paths):
        for s in specs_of(_import(path)):
            where = f"{s.path}:{s.line}"
            if not s.id:
                raise SpecError(f"{where}: @spec on {s.function.__name__} has no id; write @spec(\"...\", id=\"NAME-1\")")
            if s.id in by_id:
                raise SpecError(f"{where}: the id {s.id} is used twice (first at {by_id[s.id].path}:{by_id[s.id].line})")
            by_id[s.id] = s
            result.append(s)
    return result
