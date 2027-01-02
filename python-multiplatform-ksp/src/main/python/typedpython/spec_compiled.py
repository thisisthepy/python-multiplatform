"""The compiled half of `@spec` stage 1 (#736, docs/design/spec-framework.md sections 4, 5, 12): run a spec on the
same values in CPython and in compiled code, and call a difference a defect of the compiler.

Used only when asked (`typedpython spec --compiled`). `typedpython/spec/` imports nothing of the compiler; this module
does. Two modes, as the compiler has two:

    "aot"     one standalone program per spec, built once and started once per value set. The program holds the
              spec function and what it calls (`assert` is an explicit check, `assume` a skip) and reads its
              arguments from standard input, so one build serves every value of a run and of the shrinking.
              It also sees the argument `exit()` gets (`-Dexit=` hook), which is how the low 32 bits of
              `sys.exit` are visible on systems whose exit status keeps 8 bits.
    "module"  the default mode: the functions and classes the spec calls are built as an extension module, and the
              spec function itself (the mode compiles no `assert`) stays Python and runs on them. If none of them
              is compiled the spec is "not compiled", never a pass.

Anything the chosen mode cannot compile is `NotCompiled(reason)`. A compiler tree other than the running one
(`compiler=<directory holding typedpython/>`) is used through a child process, to replay a defect of an older commit.
"""
from __future__ import annotations

import ast
import dataclasses
import inspect
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import types
import typing
import weakref
from pathlib import Path

from typedpython.spec import collect

if typing.TYPE_CHECKING:
    from typedpython import ir, spec_prove

SKIP = "_SpecSkip"


class NotCompiled(Exception):
    """The spec cannot be compiled by the chosen mode; the text is the reason."""


# ---- values: the shapes a spec may take --------------------------------------------------------------------------

def _hints(fn: typing.Any) -> dict[str, typing.Any]:
    return typing.get_type_hints(fn)


def _fields(cls: type) -> list[tuple[str, typing.Any]]:
    """The constructor parameters of a class with their types, in order."""
    if dataclasses.is_dataclass(cls):
        hints = _hints(cls)
        names = [f.name for f in dataclasses.fields(cls) if f.init]
    else:
        hints = _hints(cls.__init__)
        names = [n for n in inspect.signature(cls).parameters]
    missing = [n for n in names if n not in hints]
    if missing:
        raise NotCompiled(f"class {cls.__name__}: parameter {missing[0]} has no type")
    return [(n, hints[n]) for n in names]


def _kind(ty: typing.Any) -> tuple[str, tuple]:
    origin, args = typing.get_origin(ty), typing.get_args(ty)
    if ty in (int, float, bool, str):
        return ty.__name__, ()
    if origin is list and len(args) == 1:
        return "list", args
    if origin is tuple and len(args) == 2 and args[1] is Ellipsis:
        return "list", args[:1]
    if origin in (typing.Union, types.UnionType) and len(args) == 2 and type(None) in args:
        return "optional", tuple(a for a in args if a is not type(None))
    if origin is tuple and args:
        return "tuple", args
    if inspect.isclass(ty) and ty not in (object, bytes, dict, set):
        return "class", ()
    raise NotCompiled(f"no way to pass a value of type {ty!r} to a compiled program")


def _key(ty: typing.Any) -> str:
    kind, args = _kind(ty)
    if kind == "class":
        return ty.__name__
    return kind if not args else kind + "_" + "_".join(_key(a) for a in args)


def flatten(value: typing.Any, ty: typing.Any) -> list[str]:
    """The lines of the stdin protocol for one value: one token per line."""
    kind, args = _kind(ty)
    if kind == "int":
        return [str(int(value))]
    if kind == "bool":
        return ["1" if value else "0"]
    if kind == "float":
        return [repr(float(value))]
    if kind == "str":
        return [str(len(value)), *[str(ord(c)) for c in value]]
    if kind == "list":
        return [str(len(value)), *[x for v in value for x in flatten(v, args[0])]]
    if kind == "tuple":
        return [x for v, a in zip(value, args) for x in flatten(v, a)]
    if kind == "optional":
        return ["0"] if value is None else ["1", *flatten(value, args[0])]
    return [x for n, t in _fields(ty) for x in flatten(getattr(value, n), t)]


def clone(value: typing.Any, ty: typing.Any, classes: typing.Callable[[str], type]) -> typing.Any:
    """A fresh copy of `value`, its classes taken from `classes(name)` (the compiled module's, or the spec's own)."""
    kind, args = _kind(ty)
    if kind == "list":
        return [clone(v, args[0], classes) for v in value]
    if kind == "tuple":
        return tuple(clone(v, a, classes) for v, a in zip(value, args))
    if kind == "optional":
        return None if value is None else clone(value, args[0], classes)
    if kind == "class":
        return classes(ty.__name__)(*[clone(getattr(value, n), t, classes) for n, t in _fields(ty)])
    return value


def _readers(types_: list[typing.Any]) -> tuple[list[str], list[str]]:
    """(the source of the reader functions, the reader name of each type)."""
    done: dict[str, str] = {}
    out: list[str] = []

    def reader(ty: typing.Any) -> str:
        name = "_rd_" + _key(ty)
        if name in done:
            return name
        done[name] = name
        kind, args = _kind(ty)
        if kind == "int":
            body = ["    return int(_line())"]
        elif kind == "float":
            body = ["    return float(_line())"]
        elif kind == "bool":
            body = ["    return int(_line()) != 0"]
        elif kind == "str":
            body = ["    n = int(_line())", "    s = \"\"", "    for i in range(n):", "        s += chr(int(_line()))",
                    "    return s"]
        elif kind == "list":
            sub = reader(args[0])
            body = ["    n = int(_line())", f"    xs: list[{_src(args[0])}] = []", "    for i in range(n):",
                    f"        xs.append({sub}())", "    return xs"]
        elif kind == "optional":
            sub = reader(args[0])
            body = ["    if int(_line()) == 0:", "        return None", f"    return {sub}()"]
        elif kind == "tuple":
            subs = [reader(a) for a in args]
            body = [f"    v{i} = {s}()" for i, s in enumerate(subs)] + \
                   [f"    return ({', '.join(f'v{i}' for i in range(len(subs)))})"]
        else:
            subs = [(n, reader(t)) for n, t in _fields(ty)]
            body = [f"    v{i} = {s}()" for i, (n, s) in enumerate(subs)] + \
                   [f"    return {ty.__name__}({', '.join(f'v{i}' for i in range(len(subs)))})"]
        out.append(f"def {name}() -> {_src(ty)}:\n" + "\n".join(body) + "\n")
        return name

    names = [reader(t) for t in types_]
    return out, names


def _src(ty: typing.Any) -> str:
    kind, args = _kind(ty)
    if kind == "list":
        return f"list[{_src(args[0])}]"
    if kind == "tuple":
        return f"tuple[{', '.join(_src(a) for a in args)}]"
    if kind == "optional":
        return f"{_src(args[0])} | None"
    return ty.__name__


# ---- the source the compiler gets --------------------------------------------------------------------------------

class _Rewrite(ast.NodeTransformer):
    """`assert c, m` is an explicit check, `assume(c)` a skip."""

    def visit_Assert(self, node: ast.Assert) -> ast.AST:
        self.generic_visit(node)
        call = ast.Call(ast.Name("AssertionError", ast.Load()), [node.msg] if node.msg else [], [])
        return ast.copy_location(ast.If(ast.UnaryOp(ast.Not(), node.test), [ast.Raise(call, None)], []), node)

    def visit_Expr(self, node: ast.Expr) -> ast.AST:
        self.generic_visit(node)
        v = node.value
        if isinstance(v, ast.Call) and isinstance(v.func, ast.Name) and v.func.id == "assume" and len(v.args) >= 1:
            call = ast.Call(ast.Name(SKIP, ast.Load()), [], [])
            return ast.copy_location(ast.If(ast.UnaryOp(ast.Not(), v.args[0]), [ast.Raise(call, None)], []), node)
        return node


def _is_spec_decorator(d: ast.expr) -> bool:
    text = ast.unparse(d)
    return text == "spec" or text.startswith("spec(") or text.endswith(".spec") or ".spec(" in text


def _is_spec_import(n: ast.stmt) -> bool:
    if isinstance(n, ast.ImportFrom):
        return bool(n.module) and n.module.split(".")[:2] in (["typedpython", "spec"],) or \
            (n.module == "typedpython" and any(a.name == "spec" for a in n.names))
    if isinstance(n, ast.Import):
        return any(a.name.startswith("typedpython.spec") for a in n.names)
    return False


def _imports_dataclasses(n: ast.stmt) -> bool:
    return isinstance(n, ast.ImportFrom) and n.module == "dataclasses" or \
        isinstance(n, ast.Import) and [a.name for a in n.names] == ["dataclasses"]


def _bound(n: ast.stmt) -> list[str]:
    if isinstance(n, (ast.FunctionDef, ast.ClassDef, ast.AsyncFunctionDef)):
        return [n.name]
    if isinstance(n, (ast.Import, ast.ImportFrom)):
        return [(a.asname or a.name).split(".")[0] for a in n.names]
    if isinstance(n, ast.Assign):
        return [t.id for t in n.targets if isinstance(t, ast.Name)]
    if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
        return [n.target.id]
    return []


def _dataclass_call(d: ast.expr) -> ast.Call | None | bool:
    """The `@dataclass` decorator: True for the bare name, its Call, or None when `d` is another decorator."""
    node = d.func if isinstance(d, ast.Call) else d
    name = node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", "")
    return (d if isinstance(d, ast.Call) else True) if name == "dataclass" else None


def _lower_dataclass(cls: ast.ClassDef, slots: bool) -> ast.ClassDef:
    """A `@dataclass` class as the plain class the compiler takes: `__init__` and `__eq__` from the annotated fields
    (`eq=False` keeps identity); `__slots__` when `slots`. Options other than `eq` are refused."""
    use = [_dataclass_call(d) for d in cls.decorator_list]
    if not any(use):
        return cls
    call = next(u for u in use if u)
    eq = True
    if call is not True:
        for k in call.keywords:
            if k.arg == "eq" and isinstance(k.value, ast.Constant):
                eq = bool(k.value.value)
            else:
                raise NotCompiled(f"dataclass {cls.name}: the option {k.arg} is not lowered")
    fields = [s for s in cls.body if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name)]
    others = [s for s in cls.body if s not in fields]
    own = {s.name for s in others if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef))}
    if cls.bases or cls.keywords:
        raise NotCompiled(f"dataclass {cls.name}: a dataclass with a base class is not lowered")
    for n in ("__init__", "__post_init__"):
        if n in own:
            raise NotCompiled(f"dataclass {cls.name}: one with its own {n} is not lowered")
    if any("ClassVar" in ast.unparse(s.annotation) or "InitVar" in ast.unparse(s.annotation) for s in fields):
        raise NotCompiled(f"dataclass {cls.name}: ClassVar and InitVar are not lowered")
    for s in fields:
        if s.value is not None and not isinstance(s.value, ast.Constant):
            raise NotCompiled(f"dataclass {cls.name}: the default of {s.target.id} is not a constant")
    names = [s.target.id for s in fields]
    params = "".join(f", {s.target.id}: {ast.unparse(s.annotation)}" + (f" = {ast.unparse(s.value)}" if s.value else "")
                     for s in fields)
    init = "".join(f"\n    self.{n} = {n}" for n in names) or "\n    pass"
    src = f"def __init__(self{params}) -> None:{init}\n"
    if eq and "__eq__" not in own:
        cond = " and ".join(f"self.{n} == other.{n}" for n in names) or "True"
        src += (f"def __eq__(self, other: '{cls.name}') -> bool:\n    return self is other or {cond}\n" if not slots else
                f"def __eq__(self, other: object) -> bool:\n    return self is other or isinstance(other, {cls.name}) and {cond}\n")
    body = [ast.AnnAssign(s.target, s.annotation, None, 1) for s in fields]
    if slots:
        body.insert(0, ast.parse(f"__slots__ = {tuple(names)!r}").body[0])
    cls.body = body + ast.parse(src).body + others
    cls.decorator_list = [d for d, u in zip(cls.decorator_list, use) if not u]
    return cls


class _Codes(ast.NodeTransformer):
    """The spec function as a function that returns a code: 0 the end, 1 `assume` failed, 2 an `assert` failed. For a
    compiler too old to raise; the message of the assert is lost."""

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.AST:
        if getattr(self, "seen", False):
            raise NotCompiled(f"a nested function {node.name} in the spec")
        self.seen = True
        self.generic_visit(node)
        node.returns = ast.Name("int", ast.Load())
        node.body.append(ast.Return(ast.Constant(0)))
        return node

    def visit_Assert(self, node: ast.Assert) -> ast.AST:
        return ast.copy_location(ast.If(ast.UnaryOp(ast.Not(), node.test), [ast.Return(ast.Constant(2))], []), node)

    def visit_Expr(self, node: ast.Expr) -> ast.AST:
        v = node.value
        if isinstance(v, ast.Call) and isinstance(v.func, ast.Name) and v.func.id == "assume" and len(v.args) >= 1:
            return ast.copy_location(ast.If(ast.UnaryOp(ast.Not(), v.args[0]), [ast.Return(ast.Constant(1))], []), node)
        return node

    def visit_Return(self, node: ast.Return) -> ast.AST:
        return ast.copy_location(ast.Return(ast.Constant(0)), node)


def program_text(fn: typing.Callable, style: str = "raise") -> str:
    """The spec function and every top-level definition it reaches, in the order of its file. `style`: "raise"
    (`assert` is an explicit check, `assume` a skip), "codes" (the spec returns 0, 1 or 2) or "keep" (both left
    as they are, the spec imports stay). Raises NotCompiled when the file cannot be read."""
    rewrite = style != "keep"
    try:
        path = inspect.getsourcefile(fn)
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, TypeError) as e:
        raise NotCompiled(f"the source of {fn.__name__} is not available ({e})") from e
    tree = ast.parse(text)
    owner: dict[str, ast.stmt] = {}
    for n in tree.body:
        if rewrite and _is_spec_import(n):
            continue
        for b in _bound(n):
            owner.setdefault(b, n)
    if fn.__name__ not in owner:
        raise NotCompiled(f"{fn.__name__} is not a top-level function of {path}")
    keep: dict[int, ast.stmt] = {}
    todo = [owner[fn.__name__]]
    while todo:
        n = todo.pop()
        if id(n) in keep:
            continue
        keep[id(n)] = n
        for x in ast.walk(n):
            names = []
            if isinstance(x, ast.Name):
                names.append(x.id)
            elif isinstance(x, ast.Constant) and isinstance(x.value, str) and x.value.isidentifier():
                names.append(x.value)                       # a quoted annotation
            todo += [owner[k] for k in names if k in owner and id(owner[k]) not in keep]
    body = [_lower_dataclass(n, slots=not rewrite) if isinstance(n, ast.ClassDef) else n for n in tree.body if id(n) in keep]
    used = {x.id for n in body for x in ast.walk(n) if isinstance(x, ast.Name)}
    body = [n for n in body if not (_imports_dataclasses(n) and used.isdisjoint(_bound(n)))]
    for n in body:
        if isinstance(n, (ast.FunctionDef, ast.ClassDef)):
            n.decorator_list = [d for d in n.decorator_list if not _is_spec_decorator(d)]
    if style == "raise":
        body = [_Rewrite().visit(n) for n in body]
    elif style == "codes":
        body = [_Codes().visit(n) if isinstance(n, ast.FunctionDef) and n.name == fn.__name__ else n for n in body]
    body = [n for n in body if not (isinstance(n, ast.ImportFrom) and n.module == "__future__")]
    out = ast.Module(body, [])
    ast.fix_missing_locations(out)
    return ast.unparse(out)


def _project_modules(fn: typing.Callable) -> list[Path]:
    """The files beside the spec's that it imports, also through each other: the program of several modules that `aot-build` joins."""
    folder = Path(inspect.getsourcefile(fn) or "").resolve().parent
    found: dict[str, Path] = {}
    todo = [ast.parse(program_text(fn))]
    while todo:
        for n in ast.walk(todo.pop()):
            names = [a.name for a in n.names] if isinstance(n, ast.Import) else [n.module or ""] if isinstance(n, ast.ImportFrom) else []
            for name in names:
                file = folder / f"{name}.py"
                if name.isidentifier() and name not in found and file.is_file():
                    found[name] = file
                    todo.append(ast.parse(file.read_text(encoding="utf-8")))
    return list(found.values())


def _prelude() -> str:
    return f"class {SKIP}(Exception):\n    pass\n\n"


def _program(fn: typing.Callable, style: str) -> str:
    text = program_text(fn, style)
    tree = ast.parse(text)
    tree.body = [n for n in tree.body if not (isinstance(n, ast.Import) and [a.name for a in n.names] == ["sys"])]
    return ast.unparse(tree)


def aot_source(fn: typing.Callable, hints: dict[str, typing.Any], dialect: str = "raise") -> str:
    """The standalone program. Dialect "raise": arguments from standard input, exceptions caught and named. Dialect
    "codes": for a compiler that has neither, int, float and bool arguments from argv and the code printed."""
    args = [t for k, t in hints.items() if k != "return"]
    name = fn.__name__
    if dialect == "codes":
        conv = {int: "int({})", float: "float({})", bool: "int({}) != 0"}
        if any(t not in conv for t in args):
            raise NotCompiled("a compiler without standard input takes only int, float and bool arguments")
        lines = "".join(f"    _a{i} = {conv[t].format(f'sys.argv[{i + 1}]')}\n" for i, t in enumerate(args))
        return ("import sys\n\n" + _program(fn, "codes") + "\n\ndef _spec_main() -> None:\n" + lines
                + f"    print({name}({', '.join(f'_a{i}' for i in range(len(args)))}))\n\n"
                + "if __name__ == \"__main__\":\n    _spec_main()\n")
    readers, names = _readers(args)
    tail = (
        "def _line() -> str:\n    t = sys.stdin.readline()\n    return t[:-1]\n\n"
        + "\n".join(readers)
        + "\ndef _spec_main() -> None:\n"
        + "".join(f"    _a{i} = {n}()\n" for i, n in enumerate(names))
        + "    try:\n"
        + f"        {name}({', '.join(f'_a{i}' for i in range(len(names)))})\n"
        + "        print(\"ok\")\n"
        + f"    except {SKIP}:\n        print(\"skip\")\n"
        + "    except AssertionError as e:\n        print(\"assert\")\n        print(str(e))\n"
        + "    except Exception as e:\n        print(\"exc \" + type(e).__name__)\n        print(str(e))\n\n"
        + "if __name__ == \"__main__\":\n    _spec_main()\n"
    )
    return "import sys\n\n" + _prelude() + _program(fn, "raise") + "\n\n" + tail


def module_source(fn: typing.Callable) -> tuple[str, list[str]]:
    """The extension-mode module and the names it marks `@compiled`. The spec function itself stays plain Python
    (the mode compiles no `assert` or `raise`); what it calls is marked, so the spec runs on compiled code."""
    tree = ast.parse(program_text(fn, style="keep"))
    marked = []
    for n in tree.body:
        if isinstance(n, (ast.FunctionDef, ast.ClassDef)) and n.name != fn.__name__:
            n.decorator_list.insert(0, ast.Name("compiled", ast.Load()))
            marked.append(n.name)
    ast.fix_missing_locations(tree)
    return ast.unparse(tree), marked


# ---- building: the running compiler in this process, another tree in a child process ---------------------------

_EXIT_C = """
#include <unistd.h>
void tpspec_exit(int s) { fflush(stdout); dprintf(2, "\\n@@exit-arg %d\\n", s); _exit(s & 255); }
"""

_BUILD = '''
from pathlib import Path
def build_aot(src, out, hook):
    from typedpython import aot
    from typedpython.aot import cc
    c = aot.generate(Path(src))
    if hook:
        c += hook
    cc.compile_executable(c, Path(out), defines=("exit=tpspec_exit",) if hook else ())
    return out
def build_module(src, out_dir):
    import sys
    if sys.version_info < (3, 14):
        raise RuntimeError(f"an extension module needs CPython 3.14 or newer, and this is {sys.version.split()[0]}")
    from typedpython import pipeline
    r = pipeline.compile_module(Path(src), Path(out_dir))
    return {"extension": str(r.extension) if r.extension else None, "skipped": dict(r.skipped)}
'''

_CHILD = _BUILD + '''
import json, sys
def _fail(e):
    lines = str(e).strip().splitlines() or [""]
    text = lines[0] + (" " + lines[1].strip() if lines[0].endswith(":") and lines[1:] else "")   # a heading and what it is about
    print("NOTCOMPILED\\t" + type(e).__name__ + ": " + text[:600]); sys.exit(3)
try:
    if sys.argv[1] == "aot":
        print(json.dumps(build_aot(sys.argv[2], sys.argv[3], sys.argv[4] if len(sys.argv) > 4 else "")))
    else:
        print(json.dumps(build_module(sys.argv[2], sys.argv[3])))
except Exception as e:
    _fail(e)
'''


def _first_line(e: BaseException) -> str:
    """The reason of a compiler refusal: its first finding."""
    findings = getattr(e, "findings", None)
    if findings:
        f = findings[0]
        return f"{f.rule}: {f.message}"
    return (str(e).strip().splitlines() or [type(e).__name__])[0][:300]


def _build(kind: str, src: Path, out: Path, compiler: Path | None, hook: str = "") -> typing.Any:
    if compiler is None and kind == "module":
        # In a process of its own that finds `typedpython` by PYTHONPATH: the type checker asks the interpreter where
        # the imports of the source are, and does not see what this process put on `sys.path`.
        compiler = Path(__file__).resolve().parents[1]
    if compiler is None:
        ns: dict[str, typing.Any] = {}
        exec(compile(_BUILD, "<spec-build>", "exec"), ns)
        try:
            return ns["build_aot"](src, out, hook) if kind == "aot" else ns["build_module"](src, out)
        except Exception as e:                                  # noqa: BLE001 - a refusal is the answer
            raise NotCompiled(_first_line(e)) from e
    env = dict(os.environ, PYTHONPATH=str(compiler), PYTHONDONTWRITEBYTECODE="1")
    run = subprocess.run([sys.executable, "-B", "-c", _CHILD, kind, str(src), str(out), *([hook] if hook else [])],
                         capture_output=True, text=True, env=env)
    if run.returncode == 3:
        raise NotCompiled(run.stdout.split("\t", 1)[-1].strip())
    if run.returncode != 0:
        raise NotCompiled(f"the compiler at {compiler} failed: {(run.stderr.strip().splitlines() or [''])[-1]}")
    return json.loads(run.stdout.strip().splitlines()[-1])


# ---- outcomes ----------------------------------------------------------------------------------------------------

Outcome = tuple  # ("ok",) | ("skip",) | ("assert", msg) | ("exc", type, msg) | ("exit", arg) | ("timeout",)


def describe(o: Outcome) -> str:
    return {"ok": "ends normally", "skip": "skipped by assume", "timeout": "does not end in time"}.get(
        o[0]) or {"assert": lambda: f"assertion failed: {o[1]!r}", "exc": lambda: f"raises {o[1]}: {o[2]!r}",
                  "exit": lambda: f"calls exit({o[1]})"}[o[0]]()


def _exit_arg(code: typing.Any) -> int:
    """What CPython hands to C `exit()` for `SystemExit(code)`."""
    if code is None:
        return 0
    if isinstance(code, int):
        return ((code + 2**31) % 2**32) - 2**31 if -2**63 <= code < 2**63 else -1
    return 1


def _skip_class() -> type:
    from typedpython.spec import assume
    try:
        assume(False)
    except BaseException as e:                                  # noqa: BLE001
        return type(e)
    raise RuntimeError("assume(False) did not stop the spec")


class _Timeout(BaseException):
    pass


def python_outcome(fn: typing.Callable, args: list, timeout: float) -> Outcome:
    skip = _skip_class()

    def alarm(*_a: typing.Any) -> None:
        raise _Timeout()

    use_alarm = hasattr(signal, "setitimer") and timeout
    if use_alarm:
        old = signal.signal(signal.SIGALRM, alarm)
        signal.setitimer(signal.ITIMER_REAL, timeout)
    try:
        fn(*args)
        return ("ok",)
    except skip:
        return ("skip",)
    except _Timeout:
        return ("timeout",)
    except AssertionError as e:
        return ("assert", str(e))
    except SystemExit as e:
        return ("exit", _exit_arg(e.code))
    except Exception as e:                                      # noqa: BLE001
        return ("exc", type(e).__name__, str(e))
    finally:
        if use_alarm:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, old)


def _written(raw: bytes, text_mode: bool) -> bytes:
    """What the program printed. Windows' C library writes each "\\n" of a text stream as "\\r\\n"; taking that one "\\r"
    away gives back exactly what was printed, a "\\r" of the program's own included."""
    return raw.replace(b"\r\n", b"\n") if text_mode else raw


def _parse_aot(run: subprocess.CompletedProcess, codes: bool = False, text_mode: bool = sys.platform == "win32") -> Outcome:
    stdout = _written(run.stdout, text_mode)
    err = run.stderr.decode("utf-8", "replace")
    if "@@exit-arg " in err:
        return ("exit", int(err.rsplit("@@exit-arg ", 1)[1].split()[0]))
    if codes:
        out = stdout.decode("utf-8", "replace").strip()
        if out in ("0", "1", "2"):
            return [("ok",), ("skip",), ("assert", None)][int(out)]
        last = (err.strip().splitlines() or [""])[-1]
        name, _, msg = last.partition(": ")
        if run.returncode != 0 and name.isidentifier() and name.endswith(("Error", "Exception")):
            return ("exc", name, msg)
        return ("exc", "crash", f"the program ended with status {run.returncode}")
    lines = stdout.decode("utf-8", "replace").split("\n")
    head, msg = lines[0], "\n".join(lines[1:-1]) if len(lines) > 2 else (lines[1] if len(lines) > 1 else "")
    if run.returncode != 0 and head == "":
        return ("exc", "crash", f"the program ended with status {run.returncode}" + (f": {err.strip()[-200:]}" if err.strip() else ""))
    if head == "ok" or head == "skip":
        return (head,)
    if head == "assert":
        return ("assert", msg)
    if head.startswith("exc "):
        return ("exc", head[4:], msg)
    return ("exc", "crash", f"unreadable output {head!r}")


_FOLDER, _LEFT = "spec-compiled-", "left-behind"


def _remove(folder: Path) -> None:
    """Deletes a folder of this module's. Windows deletes no module that is loaded, and Python unloads none, so there
    the folder gets a mark and the next run deletes it (`_remove_left_behind`)."""
    try:
        for built in folder.rglob("*.pyd"):     # first, so that a folder in use stays whole
            built.unlink()
        shutil.rmtree(folder)
    except OSError:
        if folder.is_dir():
            (folder / _LEFT).touch()


def _remove_left_behind() -> None:
    """The folders that earlier runs could not delete. One that a running process still uses stays as it is."""
    for mark in Path(tempfile.gettempdir()).glob(f"{_FOLDER}*/{_LEFT}"):
        _remove(mark.parent)


# ---- the harness ---------------------------------------------------------------------------------------------------

class Harness:
    """One spec, built once in one mode. `python(args)` and `compiled(args)` give the two outcomes of a value set."""

    def __init__(self, spec: typing.Any, mode: str = "aot", *, compiler: Path | None = None, workdir: Path | None = None,
                 timeout: float = 10.0, exit_hook: bool = True) -> None:
        if mode not in ("aot", "module"):
            raise ValueError(f"mode is 'aot' or 'module', not {mode!r}")
        self.fn, self.mode, self.timeout = spec.function, mode, timeout
        self.compiler = Path(compiler).resolve() if compiler else None
        self.hints = {k: v for k, v in _hints(self.fn).items() if k != "return"}
        for t in self.hints.values():
            _src(t)                                             # raises NotCompiled for a type with no encoding
        self._tmp = None
        if workdir is None:
            _remove_left_behind()
            workdir = Path(tempfile.mkdtemp(prefix=_FOLDER))
            self._tmp = weakref.finalize(self, _remove, workdir)    # also when this function raises below
        self.work = Path(workdir)
        self.work.mkdir(parents=True, exist_ok=True)
        self.notes: list[str] = []
        if mode == "aot":
            if sys.platform == "win32":
                exit_hook = False
            hook = _EXIT_C if exit_hook else ""
            src = self.work / "spec_prog.py"
            self.dialect = "raise"
            for file in _project_modules(self.fn):
                shutil.copyfile(file, self.work / file.name)
            try:
                src.write_text(aot_source(self.fn, _hints(self.fn), "raise"), encoding="utf-8")
                self.exe = Path(_build("aot", src, self.work / "spec_prog", self.compiler, hook))
            except NotCompiled as first:
                if self.compiler is None:                     # the weaker form would hide what this compiler cannot do
                    raise
                # an older compiler may lack stdin and exceptions
                self.dialect = "codes"
                try:
                    src.write_text(aot_source(self.fn, _hints(self.fn), "codes"), encoding="utf-8")
                    self.exe = Path(_build("aot", src, self.work / "spec_prog", self.compiler, hook))
                except NotCompiled:
                    raise first from None
        else:
            import builtins
            import importlib.machinery
            import importlib.util
            if not hasattr(builtins, "compiled"):
                builtins.compiled = lambda f=None, /, **_k: (lambda g: g) if f is None else f
            name = "specmod_" + self.fn.__name__
            src = self.work / (name + ".py")
            text, marked = module_source(self.fn)
            src.write_text(text, encoding="utf-8")
            if not marked:
                raise NotCompiled(f"{self.fn.__name__} calls nothing of its own that could be compiled")
            info = _build("module", src, self.work / "out", self.compiler)
            skipped = info["skipped"]
            if info["extension"] is None:
                raise NotCompiled("nothing was compiled" + (f": {next(iter(skipped.values()))}" if skipped else ""))
            left = [k for k in marked if k in skipped]
            if len(left) == len(marked):
                raise NotCompiled(f"{left[0]} stays interpreted: {skipped[left[0]]}")
            self.notes = [f"{k} stays interpreted: {skipped[k]}" for k in left]
            loader = importlib.machinery.ExtensionFileLoader(name, info["extension"])
            ms = importlib.util.spec_from_file_location(name, info["extension"], loader=loader)
            self.module = importlib.util.module_from_spec(ms)
            loader.exec_module(self.module)
            self.compiled_fn = getattr(self.module, self.fn.__name__)
            self.skip_cls = _skip_class()

    def close(self) -> None:
        if self._tmp is not None:
            self._tmp()

    def python(self, args: list) -> Outcome:
        own = lambda name: getattr(sys.modules[self.fn.__module__], name)           # noqa: E731
        fresh = [clone(v, t, own) for v, t in zip(args, self.hints.values())]
        o = python_outcome(self.fn, fresh, self.timeout)
        return ("assert", None) if self.mode == "aot" and self.dialect == "codes" and o[0] == "assert" else o

    def compiled(self, args: list) -> Outcome:
        if self.mode == "aot":
            if self.dialect == "codes":
                argv = [x for v, t in zip(args, self.hints.values()) for x in flatten(v, t)]
                cmd, data = [str(self.exe), *argv], b""
            else:
                cmd, data = [str(self.exe)], ("\n".join(x for v, t in zip(args, self.hints.values())
                                                       for x in flatten(v, t)) + "\n").encode()
            try:
                run = subprocess.run(cmd, input=data, capture_output=True, timeout=self.timeout)
            except subprocess.TimeoutExpired:
                return ("timeout",)
            return _parse_aot(run, self.dialect == "codes")
        fresh = [clone(v, t, lambda name: getattr(self.module, name)) for v, t in zip(args, self.hints.values())]
        skip = self.skip_cls
        try:
            self.compiled_fn(*fresh)
            return ("ok",)
        except skip:
            return ("skip",)
        except Exception as e:                                  # noqa: BLE001
            if isinstance(e, AssertionError):
                return ("assert", str(e))
            return ("exc", type(e).__name__, str(e))
        except SystemExit as e:
            return ("exit", _exit_arg(e.code))

    def differs(self, args: list) -> tuple[Outcome, Outcome] | None:
        """(CPython, compiled) when they differ; a value set CPython itself does not finish is no evidence."""
        a = self.python(args)
        if a[0] == "timeout":
            return None
        b = self.compiled(args)
        return None if a == b else (a, b)


# ---- a run: the same values as the CPython run, shrinking, the result ----------------------------------------------

STATUS_DIFFERS = "compiler-differs"
STATUS_NOT_COMPILED = "not-compiled"


def _sig(o: Outcome) -> tuple:
    """What counts as the same kind of outcome while shrinking: the kind, and the exception type."""
    return o[:2] if o[0] == "exc" else o[:1]


def replay_command(spec: typing.Any, mode: str, choices: list[int], compiler: Path | None = None) -> str:
    import shlex
    where = f" --compiler {shlex.quote(str(compiler))}" if compiler else ""
    return f"typedpython spec {shlex.quote(spec.path)} {spec.id} --compiled {mode}{where} --value {','.join(map(str, choices))}"


def run_compiled(spec: typing.Any, mode: str = "aot", *, seed: int | None = None, count: int = 200,
                 timeout: float = 10.0, replay: list[int] | None = None, compiler: Path | None = None,
                 harness: Harness | None = None):
    """Run `spec` on the values `run_spec` draws for the same seed, in CPython and in compiled code; the first
    difference is shrunk. Returns a `typedpython.spec.Result` with status "tested" (the same everywhere),
    "compiler-differs" or "not-compiled" (the detail says why); never a pass for code that was not compiled."""
    import random

    from typedpython.spec import Result
    from typedpython.spec.engine import EDGE_RUNS, MAX_REJECTED_PER_VALUE
    from typedpython.spec.shrink import shrink
    from typedpython.spec.values import Choices, Draws, SpecTypeError, draw, parameters

    if seed is None:
        seed = random.SystemRandom().randrange(2**32)

    def result(status, tries=0, arguments=None, error=None, choices=None, detail=""):
        return Result(spec.id, status, tries, seed, arguments or {}, error, choices or [], detail)

    if spec.unwritten:
        return result("unwritten")
    try:
        params = parameters(spec.function)
    except SpecTypeError as e:
        return result("error", detail=f"the tool or the type failed: {e}")
    try:
        h = harness or Harness(spec, mode, compiler=compiler, timeout=timeout)
    except NotCompiled as e:
        return result(STATUS_NOT_COMPILED, detail=f"not compiled: {e}")
    what = mode + (", return codes only, messages not compared" if mode == "aot" and h.dialect == "codes" else "")

    def one(ch: Choices):
        args = [draw(t, ch) for t in params.values()]
        got = h.differs(args)
        return args, got

    def shown(args: list) -> dict[str, str]:
        return {n: repr(v) for n, v in zip(params, args)}

    def found(ch: Choices, args: list, got: tuple, tries: int, note: str):
        a, b = got
        return result(STATUS_DIFFERS, tries, shown(args), f"CPython {describe(a)}; compiled code {describe(b)}",
                      list(ch.chosen), f"{what}{'; ' + note if note else ''}" + ("; " + "; ".join(h.notes) if h.notes else ""))

    try:
        if replay is not None:
            ch = Choices(replay=replay)
            args, got = one(ch)
            if got:
                return found(ch, args, got, 1, "")
            return result("tested", 1, shown(args), None, list(ch.chosen), "the example gives the same outcome in both")
        valid = run = 0
        draws = Draws(seed, min(EDGE_RUNS, count))
        while valid < count and run < count * MAX_REJECTED_PER_VALUE:
            ch = draws.next()
            run += 1
            args, got = one(ch)
            if got:
                break
            if h.python(args)[0] != "skip":
                valid += 1
                draws.met(ch)
        else:
            if valid == 0:
                return result("no-value", run, detail=f"assume never held in {run} tries")
            return result("tested", run, detail=f"{valid} values, the same outcome in CPython and in compiled code ({what})")
        want = (_sig(got[0]), _sig(got[1]))

        def attempt(cs: list[int]):
            c = Choices(replay=cs)
            _, g = one(c)
            return list(c.chosen) if g and (_sig(g[0]), _sig(g[1])) == want else None

        best, reruns = shrink(ch.chosen, attempt, 300)
        final = Choices(replay=best)
        args2, got2 = one(final)
        if not got2:                                            # not deterministic; keep the first example
            return found(ch, args, got, run, "the shrunk example did not differ again; this is the first one found")
        return found(final, args2, got2, run, f"shrunk in {reruns} reruns")
    finally:
        if harness is None:
            h.close()


# ---- `typedpython spec --compiled` ---------------------------------------------------------------------------------

def lowered(fn: typing.Callable) -> ir.Module:
    """The IR of the program of `fn` in which the spec returns 0, 1 or 2 (`_Codes`), for `spec_prove`; raises NotCompiled."""
    from typedpython import aot, frontend
    from typedpython.aot import program

    with tempfile.TemporaryDirectory(prefix="typedpython-prove-") as work:
        entry = Path(work) / "spec_prog.py"
        for file in _project_modules(fn):
            shutil.copyfile(file, Path(work) / file.name)
        given = {int: "len(sys.argv)", float: "0.0", bool: "False", list[int]: "[len(sys.argv)]"}
        args = [t for k, t in _hints(fn).items() if k != "return"]
        if any(t not in given for t in args):
            raise NotCompiled("a parameter that is not an int, a bool or a list of ints")
        # (the values do not matter: what is looked at is the function, for any value)
        entry.write_text(f"import sys\n\n{_program(fn, 'codes')}\n\nif __name__ == \"__main__\":\n"
                         f"    print({fn.__name__}({', '.join(given[t] for t in args)}))\n", encoding="utf-8")
        try:
            with aot.linking(entry) as linked:
                found = program.analyze(entry, linked=linked)
                if found.findings:
                    raise aot.AotError(found.findings)
                entry.write_text(found.source, encoding="utf-8")
                return frontend.lower(entry, aot=True)
        except aot.AotError as e:
            raise NotCompiled(e.findings[0].message) from e


def proof(fn: typing.Callable, limit: float | None = None) -> spec_prove.Answer:
    from typedpython import spec_prove

    begun = time.monotonic()
    limit = spec_prove.LIMIT if limit is None else limit
    try:
        module = lowered(fn)
    except NotCompiled as e:
        return spec_prove.Answer("not-proved", str(e))
    except Exception as e:      # noqa: BLE001 - a fault of the tool is no proof
        return spec_prove.Answer("not-proved", f"the tool failed: {type(e).__name__}: {e}")
    return spec_prove.Prover(module, limit - (time.monotonic() - begun)).prove(fn.__name__)


def _proved(s: typing.Any, r: typing.Any) -> typing.Any:
    """`r`, a spec that was tested in CPython and compiled, with what the proof adds."""
    answer = proof(s.function)
    if answer.status == "not-proved":
        return dataclasses.replace(r, detail=f"{r.detail}; not proved: {answer.detail}")
    said = "for every value" + (f", if {answer.detail}" if answer.detail else "")
    return dataclasses.replace(r, status=STATUS_PROVED if answer.status == "proved" else STATUS_CONDITIONAL,
                               detail=f"{said}; {answer.steps} checked steps; trusted: the step from Python to the IR and the meaning "
                                      f"of its nodes; {r.detail}")


STATUS_PROVED, STATUS_CONDITIONAL = "proved", "conditional"
_LABELS = {STATUS_PROVED: "PROVED", STATUS_CONDITIONAL: "PROVED, IF", STATUS_DIFFERS: "COMPILER DIFFERS", STATUS_NOT_COMPILED: "not compiled"}


def _cc_version() -> str:
    """What the C compiler says about itself (the output of `--version`; MSVC prints its banner with no option)."""
    from typedpython import cbuild
    try:
        out = subprocess.run(cbuild.compiler() + ["--version"], capture_output=True, text=True, timeout=30,
                             stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return ""
    return (out.stdout + out.stderr).strip()


def _cc_flags() -> str:
    from typedpython import cbuild
    from typedpython.aot import cc
    return " ".join([*cbuild.compiler(), *cc.FLAGS, f"TP_SANITIZE={os.environ.get('TP_SANITIZE', '')}"])


def _compiled_one(session: typing.Any, s: typing.Any, args: typing.Any, plan: typing.Any):
    """The compiled pass of a spec: kept when the mode, the compiler and the package are the same, else run."""
    if session.replay is not None or s.unwritten:
        return run_compiled(s, args.compiled, seed=session.seed, count=args.count, timeout=args.timeout,
                            replay=session.replay, compiler=args.compiler), None
    version = _cc_version()
    cplan = session.store.plan(
        s, f"compiled {args.compiled}", inherit=plan,
        extra={"mode": args.compiled, "c compiler version": version, "c flags": _cc_flags()},
        always="another compiler tree is used" if args.compiler else None if version else "the C compiler's version is unknown")
    hit = session.store.answer(cplan, args.count, args.seed is not None)
    if hit is not None:
        return hit, cplan
    r = run_compiled(s, args.compiled, seed=session.seed, count=args.count, timeout=args.timeout, compiler=args.compiler)
    session.store.record(cplan, r, args.count)
    return r, cplan


def cli_run(args: typing.Any) -> int:
    """`typedpython spec ... --compiled [aot|module] [--compiler DIR]`: each spec runs in CPython first, as without the
    option; one that holds there (or only ends in `sys.exit`) then runs compiled. Exit 1 when a spec is violated or a compiler differs."""
    from typedpython.spec import cli

    session = cli.prepare(args)
    if isinstance(session, int):
        return session
    counts: dict[str, int] = {}
    width = max((len(s.id) for s in session.specs), default=0)
    for s in session.specs:
        r, plan = cli.run_one(session, s, args) if session.replay is None else (None, None)
        exits = r is not None and r.status == "violated" and (r.error or "").startswith("SystemExit")   # not a failure here
        if r is None or r.status in ("tested", "kept") or exits:
            r, plan = _compiled_one(session, s, args, plan)
            if getattr(args, "prove", False) and session.replay is None and r.status in ("tested", "kept"):
                r = _proved(s, r)
            if r.status in ("tested", "kept", STATUS_DIFFERS, STATUS_NOT_COMPILED, STATUS_PROVED, STATUS_CONDITIONAL):
                head = f"  {s.id:<{width}}  {_LABELS.get(r.status, cli._LABELS.get(r.status, r.status)):<16} {s.sentence}"
                pad = " " * (width + 4)
                lines = [head]
                if r.status == STATUS_DIFFERS:
                    lines += [f"{pad}{n} = {v}" for n, v in r.arguments.items()]
                    lines += [f"{pad}{r.error}", f"{pad}{r.detail}", f"{pad}seed: {r.seed}",
                              f"{pad}replay: {replay_command(s, args.compiled, r.choices, args.compiler)}"]
                elif r.status == "kept":
                    lines += cli.format_result(s, r, width)[1:]
                else:
                    lines.append(f"{pad}{r.detail}" + (f"; seed {r.seed}" if r.status == "tested" else ""))
                print("\n".join(lines + [f"{pad}{n}" for n in cli.notes(session, plan, r)]), flush=True)
            else:
                print("\n".join(cli.format_result(s, r, width, cli.notes(session, plan, r))), flush=True)
        else:
            print("\n".join(cli.format_result(s, r, width, cli.notes(session, plan, r))), flush=True)
        counts[r.status] = counts.get(r.status, 0) + 1
    return cli.finish(session, counts, {**cli._LABELS, **_LABELS}, ("violated", "timeout", "error", STATUS_DIFFERS))
