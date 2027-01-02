"""Functions of a native library in the AOT mode (issue #443, docs/design/typedpython-aot-native-library.md, steps 1 to 4; agent
proposal, not owner-confirmed). `typedpython/extern.py` is what the same text does in CPython.

`take(source, tree)` reads the declarations and gives back the source with the import, the `extern.library(...)` line and the
decorator blanked, and the body `...` of each function replaced by `return __tp_extern("symbol", "its free", "its last_error", "the classes", "the kinds", "the library, unless it is thread safe", its parameters)`, which the front
end lowers to `ir.ExternCall`. Every line keeps its number. So an extern function is a compiled function like any other,
and only its one statement is foreign: a call of it, its arguments and its result are what they are for every function.

A handle is a compiled class with one int, the pointer, whose `__del__` gives it back. `lower(tree)` (the program check and the front end call it) writes that class, and for a
function that takes or gives a handle, or gives None, the function of ints beside it (`_tp_ext_NAME`) that makes the C call.

The result is not trusted beyond its C type: an int is any int64. A str, bytes or list is a copy of what the library made.
"""
from __future__ import annotations

import ast
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from typedpython.extern import (closed_message, free_name, handle_message, last_error_name, made_message, plain_message, raises_message,
                                type_message)

CALL = "__tp_extern"
HANDLE = "__tp_handle"
INNER = "_tp_ext_"          # the function of ints beside a function with handles
SCALARS = ("int", "float", "bool")
LISTS = ("list[int]", "list[float]")
TYPES = (*SCALARS, "str", "bytes", *LISTS)
_SYMBOL = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_OWN = ("tpa_", "tpf_", "tp_", "tpx_", "tpn_")      # the program's own C names
_C_WORDS = frozenset("""auto break case char const continue default do double else enum extern float for goto if inline int long register
restrict return short signed sizeof static struct switch typedef union unsigned void volatile while""".split())


@dataclass
class Extern:
    function: str
    symbol: str
    library: str
    line: int


@dataclass
class Externs:
    functions: list[Extern] = field(default_factory=list)
    libraries: dict[str, int] = field(default_factory=dict)         # name -> the line that declares it
    serialised: dict[str, int] = field(default_factory=dict)        # those without `thread_safe=True`
    handles: dict[str, str] = field(default_factory=dict)           # the class of a handle -> its library


def _import(s: ast.stmt) -> bool:
    return (isinstance(s, ast.ImportFrom) and s.level == 0 and s.module == "typedpython" and len(s.names) == 1
            and s.names[0].name == "extern" and s.names[0].asname is None)


def _literal(call: ast.Call) -> str | None:
    """The one string literal a declaration takes."""
    if len(call.args) == 1 and isinstance(call.args[0], ast.Constant) and type(call.args[0].value) is str:
        return call.args[0].value
    return None


def take(source: str, tree: ast.Module, error: Callable[[int, str, str, str], None]) -> tuple[str, Externs]:
    found = Externs()
    for n in ast.walk(tree):
        if isinstance(n, ast.Name) and (n.id in (CALL, HANDLE) or n.id.startswith(INNER)):
            error(n.lineno, "aot/reserved", n.id, f"`{n.id}` is a name of the compiler")
            return source, found
    if not any(_import(s) for s in tree.body):
        return source, found
    lines = source.split("\n")
    names: dict[str, str] = {}              # the variable -> the library

    def blank(s: ast.AST) -> None:
        for i in range(s.lineno - 1, s.end_lineno):        # type: ignore[attr-defined]
            lines[i] = ""

    for s in tree.body:
        if _import(s):
            blank(s)
        elif (isinstance(s, ast.Assign) and len(s.targets) == 1 and isinstance(s.targets[0], ast.Name)
              and isinstance(s.value, ast.Call) and ast.unparse(s.value.func) == "extern.library"):
            name, safe = _literal(s.value), False
            for k in s.value.keywords:
                if k.arg == "thread_safe" and isinstance(k.value, ast.Constant) and type(k.value.value) is bool:
                    safe = k.value.value
                else:
                    name = None
            if name is None:
                error(s.lineno, "aot/extern-dynamic", "extern.library", "the library name and the symbol of an extern declaration "
                      "must be string literals, and `thread_safe` True or False")
            else:
                found.libraries.setdefault(name, s.lineno)
                if not safe:
                    found.serialised.setdefault(name, s.lineno)
            names[s.targets[0].id] = name or ""
            blank(s)
    for s in tree.body:
        if isinstance(s, ast.ClassDef):
            for d in s.decorator_list:
                if (isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and d.func.attr == "handle"
                        and isinstance(d.func.value, ast.Name) and d.func.value.id in names):
                    release = next((k.value.value for k in d.keywords if k.arg == "release" and isinstance(k.value, ast.Constant)), None)
                    if d.args or len(d.keywords) != 1 or type(release) is not str:
                        error(d.lineno, "aot/extern-dynamic", s.name, "the C function `release` of a handle must be a string literal")
                    elif not _c_name(release):
                        error(d.lineno, "aot/extern-symbol", s.name, f"`{release}` cannot be the symbol of an extern function")
                    elif len(s.decorator_list) != 1 or s.bases or s.keywords or not _empty(s.body):
                        error(s.lineno, "aot/extern-handle", s.name, handle_message(s.name))
                    else:
                        library = names[d.func.value.id]
                        _stub(s, f"{HANDLE}({release!r}, {library if library in found.serialised else ''!r})", lines)
                    found.handles[s.name] = names[d.func.value.id]
                    for one in s.decorator_list:
                        blank(one)
                    break
    for s in tree.body:
        if isinstance(s, ast.FunctionDef):
            for d in s.decorator_list:
                if (isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and d.func.attr == "function"
                        and isinstance(d.func.value, ast.Name) and d.func.value.id in names):
                    _function(s, d, names[d.func.value.id], lines, blank, found, error)
                    break
    return "\n".join(lines), found


def _c_name(symbol: str) -> bool:
    return bool(_SYMBOL.fullmatch(symbol)) and not symbol.startswith(_OWN) and symbol != "main" and symbol not in _C_WORDS


def _empty(body: list[ast.stmt]) -> bool:
    """Is a body `...`, perhaps after a docstring?"""
    stub = body[-1]
    docstring = len(body) == 2 and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
        and type(body[0].value.value) is str
    return isinstance(stub, ast.Expr) and isinstance(stub.value, ast.Constant) and stub.value.value is Ellipsis \
        and (len(body) == 1 or docstring)


def _stub(s: ast.FunctionDef | ast.ClassDef, text: str, lines: list[str]) -> None:
    """Puts `text` where the `...` of `s` is."""
    stub = s.body[-1]
    if isinstance(stub, ast.Expr) and isinstance(stub.value, ast.Constant) and stub.value.value is Ellipsis:
        row = lines[stub.lineno - 1].encode()                       # (the columns of `ast` count bytes)
        lines[stub.lineno - 1] = (row[:stub.col_offset] + text.encode() + row[stub.end_col_offset:]).decode()


def _function(s: ast.FunctionDef, d: ast.Call, library: str, lines: list[str], blank: Callable[[ast.AST], None],
              found: Externs, error: Callable[[int, str, str, str], None]) -> None:
    fallible, raises, literal = False, [], True
    for k in d.keywords:
        if k.arg == "fallible" and isinstance(k.value, ast.Constant) and type(k.value.value) is bool:
            fallible = k.value.value
        elif k.arg == "raises" and isinstance(k.value, ast.Tuple):
            raises = [ast.unparse(c) for c in k.value.elts]
        else:
            literal = False
    symbol = _literal(d) if literal else None
    args = s.args
    plain = not (args.posonlyargs or args.kwonlyargs or args.vararg or args.kwarg or args.defaults)
    if symbol is None:
        error(d.lineno, "aot/extern-dynamic", s.name, "the library name and the symbol of an extern declaration must be string "
              "literals, `fallible` True or False, and `raises` a tuple of exception classes")
    elif not _c_name(symbol):
        error(d.lineno, "aot/extern-symbol", s.name, f"`{symbol}` cannot be the symbol of an extern function")
        symbol = None
    why = raises_message(s.name, fallible, raises)
    if why is not None:
        error(d.lineno, "aot/extern-raises", s.name, why)
        symbol = None
    if len(s.decorator_list) != 1 or not plain:
        error(s.lineno, "aot/extern-stub", s.name, plain_message(s.name) + " and no other decorator")
        symbol = None
    kinds = ""
    for t in (*(a.annotation for a in args.args), s.returns):
        kind = ast.unparse(t).strip("'\"") if t is not None else "no annotation"
        handle = kind in found.handles and found.handles[kind] == library
        kinds += "h" if handle else "v" if kind == "None" and len(kinds) == len(args.args) else "-"
        if kind not in TYPES and kinds[-1] == "-":
            error(s.lineno, "aot/extern-type", s.name, type_message(s.name, kind))
            symbol = None
    result = ast.unparse(s.returns).strip("'\"") if s.returns is not None else ""
    free = free_name(library) if result in TYPES and result not in SCALARS else ""
    if symbol is not None and free and not _SYMBOL.fullmatch(free):
        error(s.lineno, "aot/extern-symbol", s.name, f"the library `{library}` must give back the memory of `{s.name}` with a C "
              f"function `{free}`, which is not a C name")
        symbol = None
    last = last_error_name(library) if fallible else ""
    if symbol is not None and last and not _SYMBOL.fullmatch(last):
        error(s.lineno, "aot/extern-symbol", s.name, f"the library `{library}` must tell the error of `{s.name}` with a C function "
              f"`{last}`, which is not a C name")
        symbol = None
    if symbol is not None and symbol in (free_name(library), last_error_name(library)):
        error(s.lineno, "aot/extern-symbol", s.name, f"`{symbol}` is a function that every library `{library}` has for its memory or "
              "its errors, and is not declared")
        symbol = None
    if not _empty(s.body):
        error(s.lineno, "aot/extern-stub", s.name, f"the body of the extern function `{s.name}` must be `...`")
        symbol = None
    for other in found.functions:
        if other.symbol == symbol:
            error(s.lineno, "aot/extern-symbol", s.name, f"`{symbol}` is declared twice (first at line {other.line})")
            symbol = None
            break
    for one in s.decorator_list:
        blank(one)
    call = f"return {CALL}({', '.join([repr(symbol or s.name), repr(free), repr(last), repr(' '.join(raises)), repr(kinds if kinds.strip('-') else ''),
                       repr(library if library in found.serialised else ''), *(a.arg for a in args.args)])})"
    _stub(s, call, lines)
    if symbol is not None:
        found.functions.append(Extern(s.name, symbol, library, s.lineno))


_HANDLE = '''
class {name}:
    __slots__ = ("pointer",)
    pointer: int

    def __init__(self, pointer: int) -> None:
        self.pointer = pointer

    def _tp_use(self) -> int:
        if self.pointer == 0:
            raise ValueError({closed!r})
        return self.pointer

    def __del__(self) -> None:
        pointer: int = self.pointer
        if pointer != 0:
            self.pointer = 0
            {inner}{name}(pointer)

    def __enter__(self) -> "{name}":
        return self

    def __exit__(self, *args) -> None:
        pointer: int = self.pointer
        if pointer != 0:
            self.pointer = 0
            {inner}{name}(pointer)


def {inner}{name}(pointer: int) -> int:
    return {call}({release!r}, "", "", "", "hv", {lock!r}, pointer)
'''


def _call(s: ast.stmt) -> ast.Call | None:
    """The one statement of an extern function, when it has a handle or gives None."""
    last = s.body[-1] if isinstance(s, ast.FunctionDef) else None
    c = last.value if isinstance(last, ast.Return) else None
    if not (isinstance(c, ast.Call) and isinstance(c.func, ast.Name) and c.func.id == CALL and len(c.args) > 4):
        return None
    kinds = c.args[4]
    return c if isinstance(kinds, ast.Constant) and kinds.value else None


def _release(s: ast.stmt) -> list[str] | None:
    """The C function that takes back the handle whose class `s` is, and the library to lock, as `take` left them."""
    last = s.body[-1] if isinstance(s, ast.ClassDef) else None
    c = last.value if isinstance(last, ast.Expr) else None
    return [a.value for a in c.args] if isinstance(c, ast.Call) and isinstance(c.func, ast.Name) and c.func.id == HANDLE else None    # type: ignore[attr-defined]


def lower(tree: ast.Module) -> list[tuple[int, str, str, str]]:
    """Writes the classes of the handles, and the functions that take or give one, into `tree`; gives what is refused."""
    from typedpython.aot import link

    wrong: list[tuple[int, str, str, str]] = []
    handles = {s.name: r for s in tree.body if isinstance(s, ast.ClassDef) and (r := _release(s)) is not None}
    if not handles and not any(map(_call, tree.body)):
        return wrong
    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in handles:
            wrong.append((n.lineno, "aot/extern-handle", n.func.id, made_message(n.func.id)))
        elif isinstance(n, ast.ClassDef) and any(isinstance(b, ast.Name) and b.id in handles for b in n.bases):
            wrong.append((n.lineno, "aot/extern-handle", n.name, "a handle has no subclasses"))
    body: list[ast.stmt] = []
    for s in tree.body:
        call = _call(s)
        if isinstance(s, ast.ClassDef) and s.name in handles:
            text = _HANDLE.format(name=s.name, closed=closed_message(link.shown(s.name, qualified=False)), inner=INNER, call=CALL,
                                  release=handles[s.name][0], lock=handles[s.name][1])
            body += _at(ast.parse(text).body, s.lineno)
        elif call is not None and isinstance(s, ast.FunctionDef):
            kinds = call.args[4].value                              # type: ignore[attr-defined]
            parameters = s.args.args
            given = ", ".join(f"{a.arg}._tp_use()" if k == "h" else a.arg for a, k in zip(parameters, kinds))
            run = f"{INNER}{s.name}({given})"
            assert s.returns is not None
            result = ast.unparse(s.returns).strip("'\"")
            run = f"return {result}({run})" if kinds[-1] == "h" else run if kinds[-1] == "v" else f"return {run}"
            own = ast.FunctionDef(s.name, s.args, ast.parse(run).body, [], s.returns)
            taken = [ast.arg(a.arg, ast.Name("int", ast.Load()) if k == "h" else a.annotation) for a, k in zip(parameters, kinds)]
            inner = ast.FunctionDef(INNER + s.name, ast.arguments([], taken, None, [], [], None, []), [s.body[-1]], [],
                                    s.returns if kinds[-1] == "-" else ast.Name("int", ast.Load()))
            own.type_params = inner.type_params = []
            body += _at([inner, own], s.lineno)
        else:
            body.append(s)
    tree.body = body
    return wrong


def _at(made: list[ast.stmt], line: int) -> list[ast.stmt]:
    """`made` as statements of the line `line`."""
    for s in made:
        for n in ast.walk(s):
            if isinstance(n, (ast.stmt, ast.expr, ast.arg)):
                n.lineno = n.end_lineno = line
                n.col_offset = n.end_col_offset = 0
    return made


# --- the link inputs of `aot-build` -------------------------------------------------------------------------------------

class LinkError(Exception):
    """The link inputs do not fit the program; the message says why."""


_SHARED = re.compile(r"\.(dylib|dll|so(\.\d+)*)$")


def static_name(name: str) -> str:
    return f"{name}.lib" if sys.platform == "win32" else f"lib{name}.a"


def link_inputs(libraries: list[str], given: list[str], folders: list[Path]) -> list[str]:
    """The files the linker gets for `--link-lib` (`given`: paths or names) and `-L` (`folders`). A name is looked for here and not
    by the linker, which would take a shared library of that name first, and the program would need it where it runs."""
    files: list[Path] = []
    for one in given:
        path = Path(one)
        if _SHARED.search(one):
            raise LinkError(f"aot/link-input: `{one}` is a shared library; the executable would need it where it runs, so "
                            f"give the static one (`{static_name('NAME')}`)")
        if path.suffix in (".a", ".lib", ".o", ".obj") or len(path.parts) > 1:
            if not path.is_file():
                raise LinkError(f"aot/link-input: the link input `{one}` does not exist")
            files.append(path.resolve())
            continue
        names = [static_name(one), f"lib{one}.a"]                   # (a GCC on Windows makes the second)
        hit = next((p for f in folders for n in names if (p := f / n).is_file()), None)
        if hit is None:
            raise LinkError(f"aot/link-input: `{static_name(one)}` is in none of the folders of `-L`"
                            + (": " + ", ".join(map(str, folders)) if folders else " (none was given)"))
        files.append(hit.resolve())
    have = {f.name for f in files}
    objects = any(f.suffix in (".o", ".obj") for f in files)
    for name in libraries:
        if not objects and not have & {static_name(name), f"lib{name}.a", f"{name}.lib"}:
            raise LinkError(f"aot/extern-library: the library `{name}` has no link input (`--link-lib {static_name(name)}`, or "
                            f"`--link-lib {name} -L FOLDER`)")
    return [str(f) for f in files]
