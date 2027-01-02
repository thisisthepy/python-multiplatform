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
from collections.abc import Callable
from dataclasses import dataclass, field

from typedpython.extern import (DATA_MADE, beside_message, closed_message, free_name, handle_message, is_beside, last_error_name, made_message, no_data_message, plain_message, raises_message,
                                type_message)

CALL = "__tp_extern"
HANDLE = "__tp_handle"
BESIDE = "_tp_ext_beside"    # `extern.beside`
DATA = "_tp_ext_Data"       # `extern.Data`, and `extern.data` is its constructor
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
    beside: dict[str, int] = field(default_factory=dict)            # the files of `extern.beside` -> the line
    data: dict[str, int] = field(default_factory=dict)              # the files of `extern.data` -> the line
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
    first = declared = 0                    # the lines of the import and of the first library, which are free then
    edits: list[tuple[int, int, int, str]] = []     # what `extern.<name>` becomes: the line, its columns, the text
    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and ast.unparse(n.func) in ("extern.beside", "extern.data"):
            what = ast.unparse(n.func)
            name = None if n.keywords else _literal(n)
            if name is None:
                error(n.lineno, "aot/extern-dynamic", what, "the name of the file must be a string literal")
            elif not is_beside(name):
                error(n.lineno, "aot/extern-beside", what, beside_message(name))
            else:
                (found.beside if what == "extern.beside" else found.data).setdefault(name, n.lineno)
            edits.append((n.func.lineno, n.func.col_offset, n.func.end_col_offset or 0, BESIDE if what == "extern.beside" else DATA))
        elif isinstance(n, ast.Call) and ast.unparse(n.func) == "extern.Data":
            error(n.lineno, "aot/extern-handle", "extern.Data", DATA_MADE)
            edits.append((n.func.lineno, n.func.col_offset, n.end_col_offset or 0, f"{DATA}('')"))        # (one finding is enough)
        elif isinstance(n, ast.Attribute) and ast.unparse(n) == "extern.Data":
            edits.append((n.lineno, n.col_offset, n.end_col_offset or 0, DATA))

    def blank(s: ast.AST) -> None:
        for i in range(s.lineno - 1, s.end_lineno):        # type: ignore[attr-defined]
            lines[i] = ""

    for s in tree.body:
        if _import(s):
            blank(s)
            first = first or s.lineno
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
            declared = declared or s.lineno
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
    for row, start, end, text in sorted(dict.fromkeys(edits), key=lambda e: (e[0], -e[1], -e[2])):       # (last, and from the right: the columns are those of `tree`)
        line = lines[row - 1].encode()
        if line[start:end].startswith(b"extern."):
            lines[row - 1] = (line[:start] + text.encode() + line[end:]).decode()
    at = next((e[0] for e in sorted(edits) if e[3].startswith(DATA)), None)
    if at is not None and not declared:
        error(at, "aot/extern-dynamic", "extern.data", "`extern.data` is for a function of a native library, and the program declares none")
    if at is not None:
        lines[(declared or first) - 1] = f"class {DATA}: {HANDLE}('', '')"
    if any(e[3] == BESIDE for e in edits):
        lines[first - 1] = f'def {BESIDE}(name: str) -> str: return {CALL}("tpa_beside", "tpa_beside_free", "", "", "", "", name)'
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
        data = kind == "extern.Data" and len(kinds) < len(args.args)
        kinds += "h" if handle else "d" if data else "v" if kind == "None" and len(kinds) == len(args.args) else "-"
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


_DATA = '''
class {name}:
    __slots__ = ("at", "size")
    at: int
    size: int

    def __init__(self, name: str) -> None:
        at: int = {inner}data_at(name)
        if at == 0:
            raise ValueError({before!r} + name + {after!r})
        self.at = at
        self.size = {inner}data_size(name)


def {inner}data_at(name: str) -> int:
    return {call}("tpa_data_at", "", "", "", "", {lock!r}, name)


def {inner}data_size(name: str) -> int:
    return {call}("tpa_data_size", "", "", "", "", {lock!r}, name)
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
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in handles and n.func.id != DATA:
            wrong.append((n.lineno, "aot/extern-handle", n.func.id, made_message(n.func.id)))
        elif isinstance(n, ast.ClassDef) and any(isinstance(b, ast.Name) and b.id in handles for b in n.bases):
            wrong.append((n.lineno, "aot/extern-handle", n.name, "a handle has no subclasses"))
    body: list[ast.stmt] = []
    for s in tree.body:
        call = _call(s)
        if isinstance(s, ast.ClassDef) and s.name == DATA:
            before, after = no_data_message("\0").split("\0")
            body += _at(ast.parse(_DATA.format(name=DATA, inner=INNER, call=CALL, before=before, after=after, lock="extern.data")).body, s.lineno)
        elif isinstance(s, ast.ClassDef) and s.name in handles:
            text = _HANDLE.format(name=s.name, closed=closed_message(link.shown(s.name, qualified=False)), inner=INNER, call=CALL,
                                  release=handles[s.name][0], lock=handles[s.name][1])
            body += _at(ast.parse(text).body, s.lineno)
        elif call is not None and isinstance(s, ast.FunctionDef):
            kinds = call.args[4].value                              # type: ignore[attr-defined]
            parameters = s.args.args
            given = ", ".join(f"{a.arg}._tp_use()" if k == "h" else f"{a.arg}.at, {a.arg}.size" if k == "d" else a.arg
                              for a, k in zip(parameters, kinds))
            run = f"{INNER}{s.name}({given})"
            assert s.returns is not None
            result = ast.unparse(s.returns).strip("'\"")
            run = f"return {result}({run})" if kinds[-1] == "h" else run if kinds[-1] == "v" else f"return {run}"
            own = ast.FunctionDef(s.name, s.args, ast.parse(run).body, [], s.returns)
            taken = [ast.arg(n, ast.Name("int", ast.Load()) if k in "hd" else a.annotation) for a, k in zip(parameters, kinds)
                     for n in ((a.arg, f"{INNER}{a.arg}") if k == "d" else (a.arg,))]
            if "d" in kinds:                                        # its pointer, as that of a handle, and its size
                call.args[4:] = [ast.Constant(kinds.replace("d", "h-")), call.args[5], *(ast.Name(a.arg, ast.Load()) for a in taken)]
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
