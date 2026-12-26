"""Source → gate → frontend → verify → cgen → cbuild (design §4.3, SPEC N-8/N-9, #41).

`compile_module` is the one entry point the CLI, the demo and the build slot use:

1. The gate in `compiled` mode: a module with type errors is not compiled at all.
2. `frontend.lower`: functions outside the IR are left interpreted (`skipped`, with reasons).
3. `verify.verify`: functions the verifier cannot prove are left interpreted too (SPEC N-9,
   unsafe code is never generated silently).
4. If nothing is left to compile, no C is produced (`extension is None`): the module ships as
   ordinary Python.
5. `cgen.generate` + `cbuild.build`, against the host's CPython or a target's headers.
"""
import hashlib
import json
import re
import sysconfig
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType

from typedpython import cbuild, cgen, cost, frontend, gate, incremental, ir, pyrefly, verify


class CompileError(RuntimeError):
    """The module cannot be compiled at all (it fails the gate)."""


@dataclass
class Result:
    source: Path
    module: ir.Module                       # what was compiled (verified functions only)
    extension: Path | None                  # None: nothing to compile, ship the .py as is
    skipped: dict[str, str] = field(default_factory=dict)   # function -> why it stays interpreted
    diagnostics: list[verify.Diagnostic] = field(default_factory=list)


def _relative(path: Path, root: Path) -> str:
    """The module's path relative to the project root, posix separators (what the C embeds)."""
    return Path(path).resolve().relative_to(Path(root).resolve()).as_posix()


def _gate_together(paths: list[Path]) -> dict[Path, list[gate.Diagnostic]]:
    """The gate's errors of each module, from one Pyrefly run for all of them (#716). Empty when they cannot be checked
    together: modules of two import roots (two of them may have one name), or a run that fails, whose module the
    check of each alone then names."""
    if len(paths) < 2 or len(pyrefly.import_roots([str(p) for p in paths])) != 1:
        return {}
    found: dict[Path, list[gate.Diagnostic]] = {p: [] for p in paths}
    try:
        diagnostics = gate.check(paths, mode="compiled")
    except (pyrefly.PyreflyError, OSError, ValueError):
        return {}
    for d in diagnostics:
        if d.severity == "error":
            if Path(d.path) not in found:
                return {}
            found[Path(d.path)].append(d)
    return found


def _gate_or_raise(path: Path, errors: list[gate.Diagnostic] | None = None) -> None:
    """`errors`: what the gate found, when it has run already."""
    if errors is None:
        errors = [d for d in gate.check([path], mode="compiled") if d.severity == "error"]
    if errors:
        listing = "\n".join(f"{d.path}:{d.line}:{d.column}: {d.message} [{d.rule}]" for d in errors)
        raise CompileError(f"{path.name} does not pass the gate in compiled mode:\n{listing}")


def _realtime(path: Path) -> frozenset[str]:
    """The `@realtime` functions of the module: the mark asks for the C, whatever it costs."""
    import ast
    return frozenset(frontend.realtime_functions(ast.parse(path.read_text(), filename=str(path))))


def _realtime_or_raise(module: ir.Module, path: Path, root: Path) -> None:
    """#587: a module with `@realtime` functions whose call tree may pause (a CPython object, a heap allocation, an
    interpreter call, or the marked function left interpreted) is not compiled at all."""
    import ast
    from typedpython.aot import realtime
    errors = realtime.check_default(module, ast.parse(path.read_text(), filename=str(path)), _relative(path, root))
    if errors:
        raise CompileError(f"{path.name} has @realtime functions that may pause:\n" + "\n".join(errors))


def compile_module(
    path: Path,
    out_dir: Path,
    *,
    python_include: Path | None = None,
    ext_suffix: str | None = None,
    runtime_dir: Path | None = None,
    project_root: Path | None = None,
    cost_rule: bool = True,
) -> Result:
    """`project_root`: the root the embedded source path is relative to (#112); default: the source's
    own directory, so the file name alone is embedded. `cost_rule=False` skips the cost policy
    (`cost.py`) and compiles object-only functions too; it exists for tests of the object operations
    and is never set by a user-facing path."""
    path = Path(path).resolve()
    root = path.parent if project_root is None else Path(project_root).resolve()
    _gate_or_raise(path)

    lowered = frontend.lower(path)
    proved, diagnostics = verify.verify(lowered)
    if cost_rule:
        proved, diagnostics = cost.apply(proved, diagnostics, _realtime(path))   # policy after proof, see cost.py
    _realtime_or_raise(proved, path, root)
    skipped = dict(proved.skipped)
    if not proved.functions:
        return Result(path, proved, None, skipped, diagnostics)

    c_source = cgen.generate(proved, path, _relative(path, root))
    extension = cbuild.build(
        c_source, path.stem, Path(out_dir),
        runtime_dir=runtime_dir, python_include=python_include, ext_suffix=ext_suffix,
    )
    return Result(path, proved, extension, skipped, diagnostics)


def load(result: Result) -> ModuleType:
    """Import the built extension (or, with nothing compiled, the source) from its path."""
    if result.extension is None:
        import importlib.util
        spec = importlib.util.spec_from_file_location(result.source.stem, result.source)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    return cbuild.load(result.source.stem, result.extension)


# --- incremental project build (SPEC N-10) ----------------------------------------------------------

def _tree_hash(*dirs: Path) -> str:
    h = hashlib.sha256()
    for d in dirs:
        for f in sorted(p for p in Path(d).rglob("*") if p.is_file() and "__pycache__" not in p.parts):
            h.update(f.relative_to(d).as_posix().encode() + b"\0" + f.read_bytes() + b"\0")
    return h.hexdigest()


_PACKAGE = Path(__file__).resolve().parent

# What the compiler is: every file of this package (front end, verifier, C back end, runtime header,
# builtin stubs). Any change to any of them can change the C produced for an unchanged source, so it
# invalidates the whole cache. Content-based, not a release number: it needs no manual bump and is
# right for a working tree; the cost is a rebuild after any edit to the compiler, which is correct.
COMPILER_VERSION = _tree_hash(_PACKAGE)

_NO_EXTENSION = ".noext"        # cache artefact of a module with nothing compiled


@dataclass(frozen=True)
class SkippedItem:
    """A function or class that stays interpreted, and why (pypackpack's native-level report)."""
    name: str
    file: str                               # package-relative, posix
    line: int | None
    message: str                            # without the "line N: " prefix


_LINE_PREFIX = re.compile(r"line (\d+): ")


def skipped_items(skipped: dict[str, str], diagnostics: list[verify.Diagnostic], file: str) -> list[SkippedItem]:
    """Structure `ir.Module.skipped` (name -> text, which stays as it is: the incremental interface
    hash reads its keys only). The front end writes `line N: reason`; the verifier writes `rule:
    message` and records the line in its diagnostic for the function."""
    lines: dict[str, int] = {}
    for d in diagnostics:
        lines.setdefault(d.function, d.source_line)
    out = []
    for name, text in sorted(skipped.items()):
        m = _LINE_PREFIX.match(text)
        if m:
            line, message = int(m.group(1)), text[m.end():]
        else:
            line, message = lines.get(name), text
        out.append(SkippedItem(name, file, line, message))
    return out


@dataclass
class ModuleResult:
    path: Path
    name: str
    extension: Path | None                  # None: nothing compiled, ship the .py as is
    status: str                             # "rebuilt" | "reused"
    reasons: list[str] = field(default_factory=list)       # why it was rebuilt (empty if reused)
    skipped: dict[str, str] = field(default_factory=dict)  # function -> why it stays interpreted
    interface: str = ""
    kind: str = "compiled"                  # "compiled" | "nothing_compiled" | "not_marked"
    skipped_items: list[SkippedItem] = field(default_factory=list)   # `skipped`, structured
    c_source: Path | None = None            # generate_project only: the module's one `.c` (#113)


@dataclass
class ProjectResult:
    modules: list[ModuleResult]
    runtime_include: Path | None = None     # generate_project only: the dir holding tp_runtime.h

    @property
    def rebuilt(self) -> list[ModuleResult]:
        return [m for m in self.modules if m.status == "rebuilt"]


def _project(sources: list[Path], project_root: Path, cache_dir: Path, *, cost_rule: bool,
             compile_c, compiler_version: str, platform: str, flags: list[str],
             c_mode: bool) -> list[ModuleResult]:
    """The cached source -> artefact walk shared by compile_project (artefact: the extension) and
    generate_project (artefact: the `.c`)."""
    sources = [Path(s).resolve() for s in sources]
    cache_dir = Path(cache_dir)
    verified: dict[Path, list[SkippedItem]] = {}
    verified_module_skipped: dict[Path, dict[str, str]] = {}
    root = Path(project_root).resolve()

    checked: dict[Path, list[gate.Diagnostic]] | None = None

    def lower(path: Path) -> ir.Module:
        nonlocal checked
        if checked is None:                         # the first module to rebuild
            index = cache._read_index()
            settings = {"compiler_version": compiler_version, "platform": platform, "flags": list(flags)}
            checked = _gate_together([
                p for p in sources
                if {k: v for k, v in index.get(p.relative_to(root).as_posix(), {}).items() if k != "deps"}
                != {"source": incremental._sha(p.read_bytes()), **settings}])
        _gate_or_raise(path, checked.get(path))
        proved, diagnostics = verify.verify(frontend.lower(path))
        if cost_rule:
            proved, diagnostics = cost.apply(proved, diagnostics, _realtime(path))
        _realtime_or_raise(proved, path, root)
        verified_module_skipped[path] = dict(proved.skipped)
        verified[path] = skipped_items(proved.skipped, diagnostics, _relative(path, root))         # the VERIFIED module: its signatures are what gets compiled
        return proved

    def generate(module: ir.Module, path: Path) -> str:
        return cgen.generate(module, path, _relative(path, root)) if module.functions else ""

    if not cost_rule:
        compiler_version += ":nocost"
    cache = incremental.BuildCache(cache_dir)
    report = cache.build_project(
        sources, project_root, lower=lower, generate=generate, compile_c=compile_c,
        compiler_version=compiler_version, platform=platform, flags=flags)

    side = cache_dir / "skipped"
    side.mkdir(exist_ok=True)
    out: list[ModuleResult] = []
    for m in report.modules:
        record = side / f"{m.key}.json"
        if m.status == "rebuilt":
            record.write_text(json.dumps({
                "skipped": dict(verified_module_skipped[m.path]),
                "items": [vars(i) for i in verified[m.path]]}))
        try:
            data = json.loads(record.read_text())
            skipped = dict(data["skipped"])
            items = [SkippedItem(**i) for i in data["items"]]
        except (OSError, ValueError, KeyError, TypeError):
            skipped, items = {}, []
        art = None if m.artifact is None or m.artifact.suffix == _NO_EXTENSION else m.artifact
        ext, c_file = (None, art) if c_mode else (art, None)
        kind = ("not_marked" if not frontend.is_opted_in(m.path)
                else "compiled" if art is not None else "nothing_compiled")
        out.append(ModuleResult(m.path, m.name, ext, m.status, list(m.reasons), skipped, m.interface,
                                kind, items, c_file))
    return out


def _no_c_marker(name: str, out_dir: Path) -> Path:
    marker = Path(out_dir) / (name.rpartition(".")[2] + _NO_EXTENSION)
    marker.write_text("nothing compiled\n")
    return marker


def compile_project(
    sources: list[Path],
    project_root: Path,
    cache_dir: Path,
    *,
    python_include: Path | None = None,
    ext_suffix: str | None = None,
    runtime_dir: Path | None = None,
    cost_rule: bool = True,
) -> ProjectResult:
    def compile_c(c_source: str, name: str, out_dir: Path) -> Path:
        if not c_source:
            return _no_c_marker(name, out_dir)
        return cbuild.build(c_source, name, out_dir, runtime_dir=runtime_dir, flags=cbuild.DEFAULT_FLAGS,
                            python_include=python_include, ext_suffix=ext_suffix)

    version = COMPILER_VERSION
    if runtime_dir is not None:
        version += ":" + _tree_hash(Path(runtime_dir))
    suffix = ext_suffix if ext_suffix is not None else sysconfig.get_config_var("EXT_SUFFIX")
    include = cbuild._python_include(python_include)
    flags = [*cbuild.DEFAULT_FLAGS, f"-I{include}"]
    return ProjectResult(_project(
        sources, project_root, cache_dir, cost_rule=cost_rule, compile_c=compile_c,
        compiler_version=version, platform=f"{sysconfig.get_platform()} {suffix}", flags=flags,
        c_mode=False))


# The platform component of a generated-C cache key. The C does not depend on the host, the target,
# the C compiler or its flags (cgen reads none of them; the target's headers and the toolchain are
# the compile slot's inputs and its own cache key, pypackpack docs/design/compile-slot.md §9), so
# one constant stands for all of them and a `.c` built on one machine is reused on another.
GENERATED_C_PLATFORM = "generated-c"


def generate_project(
    sources: list[Path],
    project_root: Path,
    cache_dir: Path,
    *,
    cost_rule: bool = True,
) -> ProjectResult:
    """Source -> C for every module, cached (#113): the input of pypackpack's native compile slot,
    which builds the extensions and caches C -> extension itself. Each compiled module gets exactly
    one `.c` (`ModuleResult.c_source`, named after the module's last dotted part); a module with
    nothing compiled gets none and ships as Python. `runtime_include` is the directory holding the
    header-only `tp_runtime.h`, for the slot's include dirs. The key is the source, the dependency
    interfaces and COMPILER_VERSION (which covers the runtime header); no toolchain flag enters it.
    An unchanged module is reused with a byte-identical `.c`."""
    def write_c(c_source: str, name: str, out_dir: Path) -> Path:
        if not c_source:
            return _no_c_marker(name, out_dir)
        c_file = Path(out_dir) / (name.rpartition(".")[2] + ".c")
        c_file.write_text(c_source)
        return c_file

    return ProjectResult(_project(
        sources, project_root, cache_dir, cost_rule=cost_rule, compile_c=write_c,
        compiler_version=COMPILER_VERSION, platform=GENERATED_C_PLATFORM, flags=[], c_mode=True),
        runtime_include=cbuild.RUNTIME_DIR)
