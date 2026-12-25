"""Running Pyrefly and reading what it reports (docs/design/typedpython.md §4.1).

Pyrefly is used as a CLI, not embedded. Two outputs are read:

- its JSON error list, with the Any-leak error kinds raised to `error` by a generated config;
- its per-expression type report (`--report-pysa`), which says which expressions in user code
  have type `Any`. That report is a Pyrefly-versioned format, which is why pyproject.toml pins
  Pyrefly exactly.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path

# Pyrefly error kinds that mean "an Any got in". Pyrefly leaves several of them off by default.
ANY_LEAK_KINDS = (
    "implicit-any-parameter",
    "unannotated-return",
    "unknown-variable-type",
    "no-any-return-implicit",
    "no-any-return-explicit",
    "explicit-any",
)

# How Pyrefly spells an Any in the type report: `typing.Any` for an explicit one and `Unknown`
# for an implicit one, alone or inside a larger type such as `list[typing.Any]`.
ANY_IN_TYPE = re.compile(r"(?<![\w.])(?:typing\.Any|Any|Unknown)(?![\w])")


class PyreflyError(RuntimeError):
    """Pyrefly could not be run, or its output could not be read."""


@dataclass(frozen=True)
class Error:
    path: str
    line: int
    column: int
    kind: str
    message: str


@dataclass(frozen=True)
class AnyExpression:
    path: str
    line: int
    column: int
    stop_line: int
    stop_column: int
    type: str


@dataclass(frozen=True)
class Report:
    errors: list[Error]
    any_expressions: list[AnyExpression]
    # file -> (line, column) -> type, for every expression the type report records.
    expression_types: dict[str, dict[tuple[int, int], str]]
    # file -> (line, column, stop line, stop column) -> type: the same records keyed by their whole span, which tells
    # apart expressions that start at the same place (`ys` and `ys[1:]`).
    expression_spans: dict[str, dict[tuple[int, int, int, int], str]] = field(default_factory=dict)


# Directory holding `__builtins__.pyi`: names the interpreter provides without an import (`compiled`).
# Pyrefly 1.3.2 reads that file from any search-path entry as extra builtins.
BUILTIN_STUBS = Path(__file__).parent / "builtin_stubs"


# Wall-clock split of the last `run` in milliseconds: pyrefly, parse, cleanup. Read by the
# measurement test; not part of the gate's contract.
last_timings: dict[str, float] = {}


# `--report-pysa` writes three small files per loaded module while it checks, prints the errors, and then copies every
# stub it bundles into these directories (about 6,900 files, 41 MB) before it writes its index (pyrefly 1.3.2,
# lib/report/pysa.rs write_project_file). Nothing here reads the copies. A file in the place of the directories makes
# pyrefly stop at that step, with everything `run` reads already written (#716).
_STUB_COPIES = ("typeshed", "typeshed_third_party", "third_party")


def _stopped_at_stub_copy(result: "subprocess.CompletedProcess[str]", report_dir: Path) -> bool:
    """Whether pyrefly ended where `_STUB_COPIES` stops it, and for no other reason."""
    return (result.returncode == 1 and "When creating directory" in result.stderr
            and str(report_dir / _STUB_COPIES[0]) in result.stderr and "panicked" not in result.stderr)


def _remove_later(directory: str) -> float:
    """Delete the type report's directory (about 40 MB with the stub copies) without waiting for it.

    Deleting it inline cost 0.3-0.4 s of a 1.0 s gate. Where `rm` exists it runs detached; the
    directory is private to this run, so nothing reads it again. Returns the time spent here.
    """
    start = time.perf_counter()
    try:
        subprocess.Popen(["rm", "-rf", directory], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    except OSError:
        shutil.rmtree(directory, ignore_errors=True)
    return (time.perf_counter() - start) * 1000


def command() -> list[str]:
    """The Pyrefly command line: `TYPEDPYTHON_PYREFLY`, or the copy installed next to this Python."""
    override = os.environ.get("TYPEDPYTHON_PYREFLY")
    return [override] if override else [sys.executable, "-m", "pyrefly"]


def _one_letter_aliases(files: list[str], work: Path) -> dict[str, str]:
    """Windows only: a copy under a longer name of each top-level module whose name is one letter -> the original.

    pyrefly 1.3.2 names its report file `<module>:<id>.json` (pyrefly/lib/report/pysa.rs:300); for a module `m` that is
    `m:1000.json`, a path on drive M: to Windows, so creating it fails and pyrefly panics. The copy is checked instead
    and every path, name and type in the report is mapped back (an upstream bug, not reported yet)."""
    if not _WINDOWS:
        return {}
    aliases: dict[str, str] = {}
    d = work / "alias"
    for f in files:
        p = Path(f)
        if len(p.stem) == 1 and not (p.parent / "__init__.py").exists():
            d.mkdir(exist_ok=True)
            copy = d / f"{p.stem}{_ALIAS}{p.suffix}"
            shutil.copyfile(p, copy)
            aliases[str(copy.resolve())] = f
        elif p.stem == "__init__" and len(p.parent.name) == 1 and not (p.parent.parent / "__init__.py").exists():
            # A one-letter top-level package is module `m` as well; copied whole so its relative imports resolve.
            package = d / f"{p.parent.name}{_ALIAS}"
            if not package.exists():
                shutil.copytree(p.parent, package, ignore=shutil.ignore_patterns("__pycache__"))
            aliases[str((package / p.name).resolve())] = f
    return aliases


_ALIAS = "_tp_alias"
_WINDOWS = os.name == "nt"


def _unalias(text: str, aliases: dict[str, str]) -> str:
    for copy, original in aliases.items():
        text = text.replace(copy, original)
        stem = Path(original).parent.name if Path(original).stem == "__init__" else Path(original).stem
        text = re.sub(rf"\b{re.escape(stem + _ALIAS)}\b", stem, text)
    return text


def run(paths: Sequence[Path], search_paths: Sequence[Path] = ()) -> Report:
    originals = [str(Path(p).resolve()) for p in paths]
    work = tempfile.mkdtemp(prefix="typedpython-")
    try:
        aliases = _one_letter_aliases(originals, Path(work))
        back = {o: c for c, o in aliases.items()}
        files = [back.get(f, f) for f in originals]
        config = Path(work) / "pyrefly.toml"
        config.write_text(_config([*search_paths, *import_roots(originals), *import_roots(files), BUILTIN_STUBS]))
        report_dir = Path(work) / "pysa"
        argv = [
            *command(), "check", *files,
            "--config", str(config),
            "--output-format", "json",
            "--summary=none",
            "--report-pysa", str(report_dir),
            "--report-pysa-format", "json",
        ]
        try:
            started = time.perf_counter()
            # (not on Windows: a report is named `<module>:<id>.json`, which NTFS keeps as a stream of the file
            # `<module>`, so only the index, written after the copies, says what the reports are called)
            blocked = not _WINDOWS
            if blocked:
                report_dir.mkdir()
                for name in _STUB_COPIES:
                    (report_dir / name).touch()
            result = subprocess.run(argv, capture_output=True, text=True, check=False)
            if blocked and not _stopped_at_stub_copy(result, report_dir):
                # another pyrefly (TYPEDPYTHON_PYREFLY), or a failure of its own: the plain run decides
                shutil.rmtree(report_dir)
                result = subprocess.run(argv, capture_output=True, text=True, check=False)
            ran = (time.perf_counter() - started) * 1000
        except OSError as e:
            raise PyreflyError(f"cannot run {argv[0]}: {e}") from e

        # Exit code 1 only means "type errors found"; anything else is a failure of the tool.
        if result.returncode not in (0, 1):
            raise PyreflyError(f"pyrefly exited {result.returncode}: {result.stderr.strip()}")
        try:
            raw_errors = json.loads(result.stdout)["errors"]
        except (json.JSONDecodeError, KeyError) as e:
            raise PyreflyError(f"unreadable pyrefly output: {result.stdout[:200]!r}") from e

        errors = [
            Error(_unalias(_resolve(e["path"]), aliases), e["line"], e["column"], e["name"],
                  _unalias(e["description"], aliases))
            for e in raw_errors
        ]
        started = time.perf_counter()
        types = _expression_types(report_dir, set(files))
        if aliases:
            types = [AnyExpression(_unalias(t.path, aliases), t.line, t.column, t.stop_line, t.stop_column,
                                   _unalias(t.type, aliases)) for t in types]
        report = Report(errors, _any_expressions(types), _types_by_start(types), _types_by_span(types))
        parsed = (time.perf_counter() - started) * 1000
        return report
    finally:
        last_timings.clear()
        last_timings.update(pyrefly_ms=locals().get("ran", 0.0), parse_ms=locals().get("parsed", 0.0),
                            cleanup_ms=_remove_later(work))


def import_roots(files: Sequence[str]) -> list[Path]:
    """The directory each file is imported from: above its outermost package, else its own.

    The config lives in a temporary directory, and Pyrefly would otherwise take that as the import
    root, so a package's own imports (relative or absolute) would not resolve.
    """
    roots: list[Path] = []
    for file in files:
        root = Path(file).parent
        while (root / "__init__.py").exists():
            root = root.parent
        if root not in roots:
            roots.append(root)
    return roots


def _config(search_paths: Sequence[Path]) -> str:
    lines = []
    if search_paths:
        quoted = ", ".join(json.dumps(str(Path(p).resolve())) for p in search_paths)
        lines.append(f"search-path = [{quoted}]")
    # the running Python's version, not the one Pyrefly finds by itself: on the Windows runner it found none for the
    # free-threaded venv and checked against an older typeshed (`threading.Lock` spelled `_thread.LockType` there)
    lines.append(f'python-version = "{sys.version_info.major}.{sys.version_info.minor}"')
    lines.append("[errors]")
    lines += [f'{kind} = "error"' for kind in ANY_LEAK_KINDS]
    return "\n".join(lines) + "\n"


def _tables(report_dir: Path) -> Iterator[tuple[str, Path]]:
    """(source file, its table) of every module the report has from the file system: not the bundled stubs."""
    index_file = report_dir / "pyrefly.pysa.json"
    directory = report_dir / "type_of_expressions"
    if index_file.exists():
        for module in json.loads(index_file.read_text())["modules"].values():
            source = module.get("source_path", {}).get("FileSystem")
            if source is not None and (directory / module["info_filename"]).exists():
                yield source, directory / module["info_filename"]
        return
    for table in sorted(directory.iterdir()):
        with table.open("rb") as f:
            head = f.read(_HEAD)                    # the source comes before the tables; a stub's is not parsed
        if b'"source_path":{"FileSystem":' in head:
            yield json.loads(table.read_text())["source_path"]["FileSystem"], table


_HEAD = 4096


def _expression_types(report_dir: Path, files: set[str]) -> list[AnyExpression]:
    """Every typed expression the report records in the given files (typeshed and deps skipped)."""
    found: list[AnyExpression] = []
    try:
        for source, table_file in _tables(report_dir):
            if _resolve(source) not in files:
                continue  # a dependency: not user code
            table = json.loads(table_file.read_text())
            for function in table["functions"].values():
                types = function["type_table"]
                for location, type_index in function["locations"].items():
                    found.append(_expression(_resolve(source), location, types[type_index]["string"]))
    except (OSError, json.JSONDecodeError, KeyError) as e:
        raise PyreflyError(f"pyrefly wrote no readable type report: {e}") from e
    return found


def _any_expressions(expressions: list[AnyExpression]) -> list[AnyExpression]:
    return [e for e in expressions if ANY_IN_TYPE.search(e.type)]


def _types_by_start(expressions: list[AnyExpression]) -> dict[str, dict[tuple[int, int], str]]:
    table: dict[str, dict[tuple[int, int], str]] = {}
    for e in expressions:
        table.setdefault(e.path, {})[(e.line, e.column)] = e.type
    return table


def _types_by_span(expressions: list[AnyExpression]) -> dict[str, dict[tuple[int, int, int, int], str]]:
    table: dict[str, dict[tuple[int, int, int, int], str]] = {}
    for e in expressions:
        table.setdefault(e.path, {})[(e.line, e.column, e.stop_line, e.stop_column)] = e.type
    return table


def _expression(path: str, location: str, spelled: str) -> AnyExpression:
    # "6:9-6:15" -> start line/column, stop line/column (1-based, as in Pyrefly's errors).
    start, stop = location.split("-")
    line, column = map(int, start.split(":"))
    stop_line, stop_column = map(int, stop.split(":"))
    return AnyExpression(path, line, column, stop_line, stop_column, spelled)


def _resolve(path: str) -> str:
    return str(Path(path).resolve())
