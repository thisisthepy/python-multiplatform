"""Kept results: a spec that passed is not run again while everything it depends on is the same (SPEC N-18 stage 2, #736).

Standard library only. A `Plan` is the fingerprint of one spec now (each item by name, so a run can say what changed)
and the entry kept from an earlier pass; the `Store` reads and writes `<root>/.typedpython-spec/results.json`.
In doubt the spec runs: a result is kept only when every part of the fingerprint is known.
"""
import ast
import hashlib
import json
import os
import platform
import subprocess
import sys
import sysconfig
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from typedpython.spec.run import Result

FORMAT = 1
FOLDER = ".typedpython-spec"
SPEC_DIR = Path(__file__).resolve().parent
PACKAGE_DIR = SPEC_DIR.parent

# Standard modules whose results depend on their arguments only (the platform and the Python version are part of the
# fingerprint). `statistics` (random samples) and `zlib` (the library's version) are left out on purpose.
ALLOWED = frozenset("""math cmath functools itertools collections collections.abc dataclasses typing enum re string bisect
    heapq operator json decimal fractions struct copy abc textwrap types contextlib numbers array unicodedata base64
    __future__ typedpython typedpython.spec""".split())
DYNAMIC = frozenset({"exec", "eval", "compile", "__import__", "open", "input", "id", "globals", "vars", "__builtins__"})
_NOT_PROJECT = {"site-packages", "dist-packages"}


def _has(folder: Path, name: str) -> bool:
    return (folder / name).exists()


def find_root(first) -> Path:
    """The nearest parent folder of `first` that holds specs.toml, else the nearest with .git, else the folder itself."""
    p = Path(first).resolve()
    start = p if p.is_dir() else p.parent
    for marker in ("specs.toml", ".git"):
        for folder in (start, *start.parents):
            if _has(folder, marker):
                return folder
    return start


def rel(path, root: Path) -> str:
    p = Path(path).resolve()
    try:
        return p.relative_to(root).as_posix()
    except ValueError:
        return p.as_posix()


def digest(path, cache: dict | None = None) -> str:
    key = str(path)
    if cache is not None and key in cache:
        return cache[key]
    h = hashlib.sha256(Path(path).read_bytes().replace(b"\r\n", b"\n")).hexdigest()
    if cache is not None:
        cache[key] = h
    return h


# ---------- what a spec reaches ----------

def _project(path: Path, root: Path) -> bool:
    try:
        parts = path.resolve().relative_to(root).parts
    except (OSError, ValueError):
        return False
    return not _NOT_PROJECT & set(parts)


def _locate(name: str, dirs) -> list[Path] | None:
    """The files that importing `name` loads from the first folder that has it: each package's `__init__.py` and the module.
    A folder without `__init__.py` is a namespace package: its own path stands for it. None: not found."""
    parts = name.split(".")
    for d in dirs:
        cur, got, ok = Path(d), [], True
        for i, part in enumerate(parts):
            if (cur / part / "__init__.py").is_file():
                got.append(cur / part / "__init__.py")
                cur = cur / part
            elif i == len(parts) - 1 and (cur / f"{part}.py").is_file():
                got.append(cur / f"{part}.py")
            elif (cur / part).is_dir():
                cur = cur / part
                if i == len(parts) - 1:
                    got.append(cur)
            else:
                ok = False
                break
        if ok and got:
            return got
    return None


def _typedpython(name: str, required: bool) -> str | None:
    """Only `typedpython` and `typedpython.spec` are part of the testing half; another module of the package is the compiler."""
    if name in ("typedpython", "typedpython.spec") or name.startswith("typedpython.spec."):
        return None
    if required:
        return name
    sub = name.split(".")[1]
    return name if (PACKAGE_DIR / sub).is_dir() or (PACKAGE_DIR / f"{sub}.py").is_file() else None


def _allowed(name: str) -> bool:
    parts = name.split(".")
    return any(".".join(parts[:i]) in ALLOWED for i in range(1, len(parts) + 1))


def reach(spec_path: Path, root: Path) -> tuple[list[Path], str | None]:
    """The project files a spec reaches by its imports (its own file first), and the first reason it must run always."""
    spec_path = spec_path.resolve()
    dirs = [str(spec_path.parent)] + [p for p in sys.path if p]
    files: list[Path] = []
    todo, why = [spec_path], None

    def refuse(here, shown, reason="not a project file and not on the list of deterministic modules"):
        return f"{here} imports {shown}, which is {reason}"

    def imported(importer, here, name, level, names):
        search = dirs
        base = importer.parent
        if level:
            for _ in range(level - 1):
                base = base.parent
            search = [str(base)]
        joined = (name + "." if name else "")
        cands = ([(name, True)] if name else []) + [(joined + n, False) for n in names if n != "*"]
        for cand, required in cands:
            shown = "." * level + cand
            if not level and cand.split(".")[0] == "typedpython":
                if _typedpython(cand, required) is not None:
                    return refuse(here, shown)
                continue
            found = _locate(cand, search)
            if found and all(_project(p, root) for p in found):
                todo.extend(p for p in found if p.is_file())
            elif not level and _allowed(cand):
                continue
            elif required:
                return refuse(here, shown)
        return None

    seen: set[Path] = set()
    while todo:
        f = todo.pop(0)
        if f in seen:
            continue
        seen.add(f)
        files.append(f)
        here = rel(f, root)
        try:
            tree = ast.parse(f.read_bytes(), str(f))
        except (OSError, SyntaxError, ValueError) as e:
            why = why or f"{here} cannot be read ({type(e).__name__})"
            continue
        for node in ast.walk(tree):
            reason = None
            if isinstance(node, ast.Import):
                for a in node.names:
                    reason = reason or imported(f, here, a.name, 0, ())
            elif isinstance(node, ast.ImportFrom):
                reason = imported(f, here, node.module or "", node.level, [a.name for a in node.names])
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in DYNAMIC:
                reason = f"{here} uses {node.id}"
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("getattr", "setattr") \
                    and not (len(node.args) > 1 and isinstance(node.args[1], ast.Constant)
                             and isinstance(node.args[1].value, str)):
                reason = f"{here} uses {node.func.id} with a name that is no literal"
            why = why or reason
    return files, why


# ---------- the fingerprint and the results file ----------

def changed(old: dict, new: dict) -> list[str]:
    """The names of the items that differ, were added or are gone."""
    return [k for k in new if old.get(k) != new[k]] + [k for k in old if k not in new]


def _commit(root: Path) -> str | None:
    try:
        r = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=root, capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0 or not r.stdout.strip():
        return None
    try:
        clean = subprocess.run(["git", "diff", "--quiet", "HEAD"], cwd=root, capture_output=True, stdin=subprocess.DEVNULL,
                               timeout=60).returncode == 0
    except (OSError, subprocess.SubprocessError):
        clean = False
    return r.stdout.strip() + ("" if clean else " with local changes")


@dataclass
class Plan:
    id: str
    kind: str                       # "tested", or "compiled <mode>"
    items: dict[str, str]
    always: str | None              # why this spec runs always, if it does
    files: list[Path]
    old: dict | None = field(default=None)


def _valid(entry) -> bool:
    return (isinstance(entry, dict) and isinstance(entry.get("items"), dict) and isinstance(entry.get("count"), int)
            and isinstance(entry.get("seed"), int) and all(isinstance(k, str) and isinstance(v, str)
                                                           for k, v in entry["items"].items()))


class Store:
    def __init__(self, root: Path, rerun: bool = False):
        self.root, self.rerun = Path(root).resolve(), rerun
        self.path = self.root / FOLDER / "results.json"
        self._digests: dict[str, str] = {}
        self._reach: dict[Path, tuple[list[Path], str | None]] = {}
        self.data = self._load()

    def _load(self) -> dict:
        empty = {"format": FORMAT, "specs": {}}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return empty
        if not isinstance(data, dict) or data.get("format") != FORMAT or not isinstance(data.get("specs"), dict):
            return empty
        return data

    def _save(self) -> None:
        folder = self.path.parent
        tmp = None
        try:
            folder.mkdir(exist_ok=True)
            ignore = folder / ".gitignore"
            if not ignore.exists():
                ignore.write_text("*\n", encoding="utf-8", newline="\n")
            fd, tmp = tempfile.mkstemp(dir=folder, prefix="results-", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                json.dump(self.data, f, indent=1, sort_keys=True)
                f.write("\n")
            os.replace(tmp, self.path)
        except OSError:
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass            # a tree that cannot be written keeps no results, and that is no error

    def _items(self, spec, files: list[Path], compiled: bool, extra: dict | None) -> dict[str, str]:
        items = {"qualname": spec.function.__qualname__}
        for f in files:
            items[f"file {rel(f, self.root)}"] = digest(f, self._digests)
        items["python version"] = sys.version             # (the build too: two builds of one version may differ)
        items["python implementation"] = platform.python_implementation()
        items["python build"] = "free-threaded" if sysconfig.get_config_var("Py_GIL_DISABLED") else "gil"
        items["platform"] = sys.platform
        items["machine"] = platform.machine()
        items["PYTHONOPTIMIZE"] = os.environ.get("PYTHONOPTIMIZE", "")
        items["PYTHONHASHSEED"] = os.environ.get("PYTHONHASHSEED", "0")     # what the child is given
        items["typedpython/__init__.py"] = digest(PACKAGE_DIR / "__init__.py", self._digests)
        for p in sorted(SPEC_DIR.glob("*.py")):
            items[f"typedpython/spec/{p.name}"] = digest(p, self._digests)
        if compiled:
            for p in sorted(PACKAGE_DIR.rglob("*")):
                r = p.relative_to(PACKAGE_DIR)
                if p.suffix in (".py", ".h") and r.parts[0] not in ("spec", "__pycache__") and p.is_file():
                    items[f"typedpython/{r.as_posix()}"] = digest(p, self._digests)
        items.update(extra or {})
        return items

    def plan(self, spec, kind: str = "tested", *, extra: dict | None = None, always: str | None = None,
             inherit: "Plan | None" = None) -> Plan:
        """`extra`: items of a compiled run; `always`: a reason known by the caller; `inherit`: the plan of the same spec
        in CPython, whose reason to run always holds here too."""
        path = Path(spec.path).resolve()
        if path not in self._reach:
            self._reach[path] = reach(path, self.root)
        files, why = self._reach[path]
        items = self._items(spec, files, kind != "tested", extra)
        entry = self.data["specs"].get(spec.id)
        old = entry.get(kind) if isinstance(entry, dict) else None
        old = old if _valid(old) else None
        reason = always or why or (inherit.always if inherit else None)
        if not reason and old and old["items"] == items:
            reason = old.get("always")
        return Plan(spec.id, kind, items, reason, files, old)

    def answer(self, plan: Plan, count: int, seeded: bool) -> Result | None:
        """The kept pass as a `Result` of status "kept", or None when the spec must run."""
        e = plan.old
        if self.rerun or seeded or plan.always or e is None or e["items"] != plan.items or e["count"] < count \
                or e.get("failed"):
            return None
        at = f" at {e['commit']}" if e.get("commit") else ""
        what = "" if plan.kind == "tested" else f" ({plan.kind})"
        return Result(plan.id, "kept", e["count"], e["seed"], {}, None, [], f"passed earlier{at}{what}; nothing it depends on changed")

    def _dynamic(self, plan: Plan, seen: dict | None) -> str | None:
        """What the run showed that the imports did not: a project file, or an audit event of the child."""
        if not seen:
            return None
        known = {p.resolve() for p in plan.files}
        for name in seen.get("files", ()):
            try:
                p = Path(name).resolve()
                ours = PACKAGE_DIR in p.parents
            except (OSError, ValueError):
                continue
            if ours and p.parent != SPEC_DIR and p != PACKAGE_DIR / "__init__.py" and plan.kind == "tested":
                return f"the run reached {p.name} of the compiler"
            if p not in known and not ours and _project(p, self.root):
                return f"the run reached {rel(p, self.root)}, which the imports do not show"
        if seen.get("audit"):
            return f"the run {seen['audit'][0]}"
        return None

    def record(self, plan: Plan, result: Result, count: int) -> None:
        """Keep a pass (and with what `count` it was asked); nothing else is kept. Another result of the same fingerprint
        takes an earlier pass back: other values found what its values did not."""
        if result.status != "tested":
            if plan.old is not None and plan.old["items"] == plan.items and not plan.old.get("failed"):
                plan.old["failed"] = True
                self._save()
            return
        plan.always = plan.always or self._dynamic(plan, result.seen)
        entry = {"items": plan.items, "count": count, "seed": result.seed, "commit": _commit(self.root),
                 "always": plan.always}
        specs = self.data["specs"]
        if not isinstance(specs.get(plan.id), dict):
            specs[plan.id] = {}
        specs[plan.id][plan.kind] = entry
        plan.old = entry
        self._save()

    def last_held(self, plan: Plan) -> str | None:
        e = plan.old
        if e is None:
            return None
        names = changed(e["items"], plan.items)
        return f"last held: {e.get('commit') or 'an earlier run'}, changed since: {', '.join(names) or 'no item of the fingerprint'}"
