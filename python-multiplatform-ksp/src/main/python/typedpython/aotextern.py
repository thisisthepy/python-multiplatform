"""Functions of a native library in the AOT mode (issue #443, docs/design/typedpython-aot-native-library.md, steps 1 to 3; agent
proposal, not owner-confirmed). `typedpython/extern.py` is what the same text does in CPython.

`take(source, tree)` reads the declarations and gives back the source with the import, the `extern.library(...)` line and the
decorator blanked, and the body `...` of each function replaced by `return __tp_extern("symbol", "its free", "its last_error", "the classes", its parameters)`, which the front
end lowers to `ir.ExternCall`. Every line keeps its number. So an extern function is a compiled function like any other,
and only its one statement is foreign: a call of it, its arguments and its result are what they are for every function.

The result is not trusted beyond its C type: an int is any int64. A str, bytes or list is a copy of what the library made.
"""
from __future__ import annotations

import ast
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from typedpython.extern import free_name, last_error_name, plain_message, raises_message, type_message

CALL = "__tp_extern"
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
    lists: list[Extern] = field(default_factory=list)               # those that take a list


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
        if isinstance(n, ast.Name) and n.id == CALL:
            error(n.lineno, "aot/reserved", CALL, f"`{CALL}` is a name of the compiler")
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
        if isinstance(s, ast.FunctionDef):
            for d in s.decorator_list:
                if (isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and d.func.attr == "function"
                        and isinstance(d.func.value, ast.Name) and d.func.value.id in names):
                    _function(s, d, names[d.func.value.id], lines, blank, found, error)
                    break
    return "\n".join(lines), found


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
    args, stub = s.args, s.body[-1]
    plain = not (args.posonlyargs or args.kwonlyargs or args.vararg or args.kwarg or args.defaults)
    if symbol is None:
        error(d.lineno, "aot/extern-dynamic", s.name, "the library name and the symbol of an extern declaration must be string "
              "literals, `fallible` True or False, and `raises` a tuple of exception classes")
    elif not _SYMBOL.fullmatch(symbol) or symbol.startswith(_OWN) or symbol == "main" or symbol in _C_WORDS:
        error(d.lineno, "aot/extern-symbol", s.name, f"`{symbol}` cannot be the symbol of an extern function")
        symbol = None
    why = raises_message(s.name, fallible, raises)
    if why is not None:
        error(d.lineno, "aot/extern-raises", s.name, why)
        symbol = None
    if len(s.decorator_list) != 1 or not plain:
        error(s.lineno, "aot/extern-stub", s.name, plain_message(s.name) + " and no other decorator")
        symbol = None
    for t in (*(a.annotation for a in args.args), s.returns):
        kind = ast.unparse(t).strip("'\"") if t is not None else "no annotation"
        if kind not in TYPES:
            error(s.lineno, "aot/extern-type", s.name, type_message(s.name, kind))
            symbol = None
    result = ast.unparse(s.returns).strip("'\"") if s.returns is not None else ""
    free = free_name(library) if result not in SCALARS else ""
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
    docstring = len(s.body) == 2 and isinstance(s.body[0], ast.Expr) and isinstance(s.body[0].value, ast.Constant) \
        and type(s.body[0].value.value) is str
    if not (isinstance(stub, ast.Expr) and isinstance(stub.value, ast.Constant) and stub.value.value is Ellipsis
            and (len(s.body) == 1 or docstring)):
        error(s.lineno, "aot/extern-stub", s.name, f"the body of the extern function `{s.name}` must be `...`")
        symbol = None
    for other in found.functions:
        if other.symbol == symbol:
            error(s.lineno, "aot/extern-symbol", s.name, f"`{symbol}` is declared twice (first at line {other.line})")
            symbol = None
            break
    for one in s.decorator_list:
        blank(one)
    call = f"return {CALL}({', '.join([repr(symbol or s.name), repr(free), repr(last), repr(' '.join(raises)), *(a.arg for a in args.args)])})"
    if isinstance(stub, ast.Expr) and isinstance(stub.value, ast.Constant) and stub.value.value is Ellipsis:
        row = lines[stub.lineno - 1].encode()                       # (the columns of `ast` count bytes)
        lines[stub.lineno - 1] = (row[:stub.col_offset] + call.encode() + row[stub.end_col_offset:]).decode()
    if symbol is not None:
        found.functions.append(Extern(s.name, symbol, library, s.lineno))
        if any(a.annotation is not None and ast.unparse(a.annotation).strip("'\"") in LISTS for a in args.args):
            found.lists.append(found.functions[-1])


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
