"""Front end: Python AST + Pyrefly-inferred types -> the typed IR (`ir.py`, #41, SPEC N-8).

`lower(path)` reads one module and returns an `ir.Module`:

- Which functions: module-level `def`s decorated with the builtin `@compiled` (a bare name, no
  import, #42). That decorator is the only mark; there is no module-level pragma (#353).
- A function is lowered only when **all** of it is expressible in the IR; otherwise it is left out
  and `Module.skipped[name]` says why, with the line. There is no partial lowering.
- Types: parameters and returns from their annotations (`int`/`float`/`bool`, `list[float]` and
  `list[int]` parameters as native arrays, anything else an opaque object); locals from their
  annotation, a `for ... in range()` target, or else the Pyrefly-inferred type of their
  assignments (read back through the same probe the gate uses, `rebinding.probe`).

Purity and deopt (ir.Function). Each function is lowered first as if pure; if the result is impure
(it stores into an array, calls an object, reads an attribute, or calls an impure function), it is
lowered again in impure mode, where nothing may deopt: an int whose i64 arithmetic is not proved
free of overflow is a CPython int object (OBJ, `PyNumber_*`), a call to a compiled function that
may deopt goes through the module global (`CallObject(Global)`), and only `for ... in range()`
targets whose every binding is such a loop stay I64. The proof is a small interval analysis:
constants, range targets (between their bounds), `len()` (at most 2**62), the i64 range of a guarded
parameter, the join of what a plain local is assigned (a fixpoint over lowering rounds, widened
when it keeps growing), and the comparisons around a use (`if n > 0:` narrows `n` inside, `while
lo < hi:` narrows both at the top of each iteration, a returning guard narrows the code after it;
a narrowing ends at the next assignment; verify.py "Local variables and guards" is the contract and
the verifier recomputes all of it). It is recorded in the IR: an I64 ADD/SUB/MUL/NEG it proves cannot
overflow is `proven=True` (the verifier re-proves it; a proven op does not deopt), and so is an I64
`//` or `%` by a Const power of two of a value it proves >= 0 (the back end emits a shift / mask).
Any other division or modulo of ints cannot be recorded, so it counts as deopting. An impure caller of a pure callee that may deopt and returns F64, BOOL
or NONE emits `Call(redo=True)`: only the callee is redone on a deopt.

Fixed-layout classes (SPEC N-11, `ir.ClassDecl`). A module-level class (in a marked module, or
decorated `@compiled`) becomes a `ClassDecl` only when its layout is fixed in CPython too; see
`_class_decl` for the rules. A class that fails them has no `ClassDecl`, an entry in
`Module.skipped` under the class name with the reason, and the functions using it lower as before
(`GetAttr`, `CallObject`). Over a `ClassDecl`: `None` is `Const(None, OBJ)`, `is`/`is not` is
`ir.Is`, a parameter annotated `C` / `C | None` / `Optional[C]` is an OBJ `Param(cls=C, optional)`,
`obj.field` is a `FieldGet` (exact type proved: a non-optional never-rebound parameter, or a local
only ever bound to `C(...)` built as `New`; otherwise `CheckExact` in a pure function, and the
function is skipped in an impure one), `obj.field = v` is a `FieldSet` (an effect; only on a proved
object), and `C(args)` is `New` when `ClassDecl.trivial_init` (arguments in `__slots__` order) else
`CallObject(Global(C))`. `trivial_init` requires the i-th `__init__` parameter to be stored into
the i-th slot (ir.ClassDecl: "`__init__(self, *fields-in-order)`"); other orders stay an object call.

Methods (SPEC N-11, #155). The plain instance methods of a `ClassDecl` class (`_method_targets`: no
decorator, not a dunder, once in the class body, no `super()`/`__class__`, `self` unannotated or
annotated with the class) are lowered like functions under the IR name `C.m` (`ir.Function.owner`), with
`self` as `Param(OBJ, cls=C)`. Every other method of such a class is in `Module.skipped` under `C.m` with
the reason. `obj.m(args)` on a local of class C (`method_call`) is `Call("C.m", (CheckMethod(obj, C, m),
*args))` in a pure function when the callee is a pure compiled method with no entry globals and matching
argument types; in every other case it stays the generic `CallObject(GetAttr(obj, m))`, which reaches the
installed descriptor through CPython's own lookup.

Objects, str and dict code (#150). A function may also use, as object operations (each is the C API
call the interpreter's bytecode makes, ir.py says which): `str` constants, `{}` and `[]`, `o[i]`
(`GetItem`) and `o[i] = v` (`StoreItem`) on anything that is not a native array, `x in c` /
`x not in c` (`Contains`), f-strings (`Format` / `BuildString`, a constant format spec only),
`for t in obj` and `for a, b in obj` (`ForObj`), and augmented assignment on objects in its in-place
form. `for v in range(n)` whose bound is a CPython int object (an impure function's ints are) is a
`ForObj` over `range(n)` called as an object, and then `v` is an object too (`_ObjRange`). All of
them make the function impure and not closed, so it can hold no array and no entry global. What stays
interpreted: non-empty list/dict displays, slices, `del`, tuple-assignment, comprehensions,
`x[i] += v` on an object, a format spec with a nested field.

Entry globals (ir.Function.entry_globals). A module-level name assigned once at top level, of type
float/int/bool (annotated, or literals and arithmetic of such names), never rebound or deleted in
the module, and read in a *closed* function (one that runs no user code, decided after lowering)
is read once at entry: a `Param` of the function and `Local(name)` at every read. Elsewhere it is a
`Global` (OBJ). In a function with an effect and three or more list parameters (#255 (d2),
`ir.direct_writer`, agent proposal) such a name is `Unbox(Global(name))` instead, read at each use.

AOT mode (`lower(path, aot=True)`, SPEC N-17, #451; agent proposal, not owner-confirmed). The standalone
build of `typedpython.aot` has no interpreter to fall back to, so it reads the same source with these
differences, and only these (with the flag off nothing below applies):

- every top-level `def` is a candidate, `@compiled` or not (owner decision D6);
- a function is lowered once, in the pure mode, never as an impure function: there is no deopt, so
  nothing needs the `INT` type, an int local is `I64`, and each int operation carries its `proven`
  flag from the interval proof exactly as in a pure function (`print` does not change that);
- `print(...)` is an `ir.Print` statement (positional scalar or string-literal arguments, `print` not
  rebound in the module) and is not an effect;
- a module-level `NAME = <constant expression>` / `NAME: int|float|bool = <constant expression>` bound
  once is read as `ir.Const(..., name=NAME)` (`fold_constant`), never as a `Global` or an entry global;
  a function that assigns the name makes it a local;
- the `if __name__ == "__main__":` block that ends the module is lowered as the function `AOT_ENTRY`
  (`-> None`, no parameters) with the block's own statements and line numbers;
- lists (#451): a `list[float]` / `list[int]` is a native array for its whole life and a value. A local is
  one when annotated or inferred so (`_find_local_arrays_aot`), whatever binds it: a creation (`[a, b]`
  `ListDisplay`, `[v] * n` / `n * [v]` and `list(range(n))` `NewArray`, `a[:]` `CopyArray`), another list's
  name (`Local` of an array type: both names mean the one list) or a call of a program function that
  returns a list (`Call` of an array type, `-> list[float]`). A list is passed to a program function by
  name and is the caller's own, so two parameters may be one list and there is no copy-in, no entry
  guard and no limit on the parameter count. Indexing, `len` and element stores are `Index`, `Len` and
  `StoreIndex` as in the default mode; anything else done to a list is a `Skip` naming it;
- a function that returns `tuple[T0, T1, ...]` of scalars returns `ReturnTuple` (its IR return type is
  OBJ, as in the default mode) and is called only to be unpacked, `a, b = f(...)` (`Unpack`);
- `print(f"...")`: an f-string is a `print` argument only (`FString` of `Const` text and `FormatField`s,
  `{e}` or `{e:.Nf}`), never a string value; conversions, `=`, widths, other presentation types and nested
  fields are skipped;
- `a if c else b` of two scalars of one type is `Cond` (each branch lowered under the guard facts of the
  test); `abs(x)` is `fabs` (a float) or `x if x >= 0 else -x` (an int, whose `-x` carries the proof
  flag like any negation); `min(a, b)` / `max(a, b)` are `b if b < a else a` / `b if b > a else a`, which is
  what CPython returns (a tie and a NaN keep the first argument);
- `int(sys.argv[i])` is `ArgvInt` (the back end holds its value as a big-integer-capable int, `aot/rep.py`; under
  `--strict-int` it refuses it: `aot/int-unproven`) and `len(sys.argv)` is `ArgvLen`
  (`import sys` bound once; every other use of `sys` is skipped);
- no continuation (`resume`) is written: nothing is redone in an interpreter.
"""
from __future__ import annotations

import ast
import dataclasses
import re
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from typedpython import argvlist, aotargs, aotexc, aotextern, aotthreads, aotwith, comprehensions, dunders, gate, ir, loopelse, optionals, loops, pyrefly, ranges, rebinding, resume, stdin, taint, tuples, vartuples
from typedpython.ir import Type

I64_MIN, I64_MAX = -2**63, 2**63 - 1
TOP = (I64_MIN, I64_MAX)
EXACT_INT_FLOAT = 2**53  # |n| <= this: int/int true division is exact-rounded in C (ir.BinOp)

AOT_MAX_PRECISION = 20  # AOT mode: the largest N of an f-string field `{x:.Nf}`
AOT_MAX_STR_CONSTANT = 1 << 24  # AOT mode: the longest str module constant (it is embedded in the C source)

LEN_MAX = 2**62  # a native array is never longer (the verifier's Len interval is [0, 2**62])

Interval = tuple[int, int] | None  # None: no value at all (not yet known to be reached)

TYPE_NAME = {
    Type.I64: "int", Type.F64: "float", Type.BOOL: "bool", Type.NONE: "None", Type.OBJ: "object",
    Type.INT: "int", Type.STR: "str", Type.STR_LIST: "list[str]", Type.STR_OPT: "str | None",
    Type.STR_OPT_LIST: "list[str | None]", Type.BYTES: "bytes", Type.BYTES_LIST: "list[bytes]",
    Type.OBJ_LIST: "list of a compiled class", Type.DICT: "dict", Type.DICT_LIST: "list of dicts",
    Type.LIST_LIST: "list[list[int]]", Type.F64_LIST_LIST: "list[list[float]]", Type.STR_LIST_LIST: "list[list[str]]",
    Type.STR_OPT_LIST_LIST: "list[list[str | None]]",
    Type.F64_ARRAY: "list[float]", Type.I64_ARRAY: "list[int]", Type.BOOL_ARRAY: "NDArray[np.bool_]",
}
SCALAR_KIND = {"int": Type.I64, "float": Type.F64, "bool": Type.BOOL}
# AOT mode (tier S1, PR-S1a): what an annotation names beside the scalars. The default mode never reads it.
AOT_KIND = {**SCALAR_KIND, "str": Type.STR, "list[str]": Type.STR_LIST, "list[str | None]": Type.STR_OPT_LIST,
            "bytes": Type.BYTES,                                       # tier S2c
            "list[bytes]": Type.BYTES_LIST,                            # #443 S2
            # tier S2a: the spellings of `str | None`
            "str | None": Type.STR_OPT, "None | str": Type.STR_OPT, "Optional[str]": Type.STR_OPT,
            "typing.Optional[str]": Type.STR_OPT, "str|None": Type.STR_OPT, "None|str": Type.STR_OPT}


def _aot_kind(kind: str) -> str:
    """AOT mode: an annotation or an inferred type in the spelling AOT_KIND uses (quotes off; Pyrefly's
    `LiteralString`, also inside a generic, is a str)."""
    kind = kind.strip("'\"").replace("typing.LiteralString", "str").replace("LiteralString", "str")
    while "str | str" in kind:          # (`list[LiteralString | str]`, Pyrefly's type after `s += ...`: a list of str)
        kind = kind.replace("str | str", "str")
    if kind.startswith("list[") and kind.endswith("]") and kind[5:-1].replace(" ", "") in _OPT_STR_SPELLINGS:
        return "list[str | None]"       # tier S2a: every spelling of a list of `str | None`
    if kind.startswith("list[list[") and kind.endswith("]]") and kind[10:-2].replace(" ", "") in _OPT_STR_SPELLINGS:
        return "list[list[str | None]]"  # #443 ABI 6: and of a list of those
    return kind


_OPT_STR_SPELLINGS = ("str|None", "None|str", "Optional[str]", "typing.Optional[str]")
# AOT mode, tier S2b: what a `dict[K, V]` may hold (ir.DICT_KEYS, ir.DICT_VALUES)
_DICT_KEY_KIND = {"int": Type.I64, "str": Type.STR, "bool": Type.BOOL, "bytes": Type.BYTES}   # (#443 S2)
_DICT_VALUE_KIND = {"int": Type.I64, "float": Type.F64, "bool": Type.BOOL, "str": Type.STR,
                    "bytes": Type.BYTES}                               # (#443 S2: held as a str, printed as bytes)
DICT_METHOD_NAMES = frozenset({"get", "pop", "popitem", "setdefault", "copy", "keys", "values", "items", "update",
                               "clear"})


# #443: the names of the program's classes whose instances a dict may hold as values (`dict[K, C]`), set by `_classes`
# for an AOT program (as aotthreads.SPELLED is): `_dict_kinds` reads an annotation's text, which does not say what is
# a class.
_DICT_CLASSES: set[str] = set()


def _dict_value_class(val: str) -> "ir.Inst | None":
    name = val.strip().strip("'\"")
    if "." in name and name.rsplit(".", 1)[1] in _DICT_CLASSES:
        name = name.rsplit(".", 1)[1]              # (Pyrefly spells an inferred class with its module)
    return ir.Inst(name) if name in _DICT_CLASSES else None


def _dict_kinds(kind: str, top: bool = True) -> "ir.DictKinds | None":
    """AOT mode, tier S2b: the key and value types of a `dict[K, V]` annotation or inferred type (K int, str or bool;
    V int, float, bool, str or `str | None`), else None."""
    k = _aot_kind(kind).strip()
    m = re.fullmatch(r"(?:typing\.)?(?:dict|Dict)\[(.+)\]", k)
    if m is None:
        return None
    inner, depth = m.group(1), 0
    for i, ch in enumerate(inner):
        if ch in "[(":
            depth += 1
        elif ch in "])":
            depth -= 1
        elif ch == "," and depth == 0:
            key, val = inner[:i].strip(), inner[i + 1:].strip()
            break
    else:
        return None
    kt = _DICT_KEY_KIND.get(key) or _tuple_key_kinds(key)
    vt = _DICT_VALUE_KIND.get(val) or (Type.STR_OPT if val.replace(" ", "") in _OPT_STR_SPELLINGS else None) \
        or _dict_kinds(val, top=False) \
        or (_dict_value_class(val) if top else None)                    # (a dict as a value; #443: an instance)
    return (kt, vt) if kt is not None and vt is not None else None


def _tuple_key_kinds(key: str) -> tuple[Type, ...] | None:
    """`tuple[int, str]` as a dict key: the element types (int, str or bool each), else None."""
    m = re.fullmatch(r"(?:typing\.)?(?:tuple|Tuple)\[(.+)\]", key.strip())
    if m is None:
        return None
    parts = [x.strip() for x in m.group(1).split(",")]
    kinds = tuple(_DICT_KEY_KIND.get(x) for x in parts)
    if Type.BYTES in kinds:
        return None                     # (#443 S2: a bytes element of a tuple key is not in the AOT mode yet)
    return kinds if parts and all(k is not None for k in kinds) else None      # type: ignore[return-value]


def _names_target(t: ast.expr) -> bool:
    """A name, or a tuple of names (a tuple key bound element by element)."""
    return isinstance(t, ast.Name) or (isinstance(t, (ast.Tuple, ast.List)) and bool(t.elts)
                                       and all(isinstance(e, ast.Name) for e in t.elts))


def _set_kinds(kind: str) -> "ir.DictKinds | None":
    """AOT mode, tier S2b: `set[T]` (T int, str, bool or a tuple of them) as the kinds of a DICT that is a set,
    `(T, NONE)`; else None."""
    k = _aot_kind(kind).strip()
    m = re.fullmatch(r"(?:typing\.)?(?:set|Set)\[(.+)\]", k)
    if m is None:
        return None
    kt = _DICT_KEY_KIND.get(m.group(1).strip()) or _tuple_key_kinds(m.group(1))
    return (kt, Type.NONE) if kt is not None else None


def _dict_or_set_kinds(kind: str) -> "ir.DictKinds | None":
    return _dict_kinds(kind) or _set_kinds(kind)


_VIEW_KIND = re.compile(r"(?:_collections_abc\.)?dict_(keys|values|items)\[(.+)\]")
_ABC_VIEW_KIND = re.compile(r"(?:(?:_collections_abc|collections\.abc|typing)\.)?(Keys|Values|Items)View\[(.+)\]")


def _view_kinds(kind: str) -> "tuple[str, ir.DictKinds] | None":
    """AOT mode, tier S2b: (the view, the kinds of its dict) of Pyrefly's type of a view bound to a name
    (`_collections_abc.dict_keys[str, int]`) or of a `KeysView[K]`, `ValuesView[V]` or `ItemsView[K, V]` annotation,
    else None. A KeysView does not say the values of its dict, nor a ValuesView the keys: that half is int, and only
    the half the view reads is compared (`_view_match`)."""
    k = _aot_kind(kind).strip()
    m = _VIEW_KIND.fullmatch(k)
    if m is not None:
        kinds = _dict_kinds(f"dict[{m.group(2)}]")
        return (m.group(1), kinds) if kinds is not None else None
    m = _ABC_VIEW_KIND.fullmatch(k)
    if m is None:
        return None
    view = m.group(1).lower()
    pair = {"keys": f"{m.group(2)}, int", "values": f"int, {m.group(2)}", "items": m.group(2)}[view]
    kinds = _dict_kinds(f"dict[{pair}]")
    return (view, kinds) if kinds is not None and not ir.is_set(kinds) else None


def _view_type(view: str, kinds: "ir.DictKinds") -> str:
    """The view `view` of a dict of `kinds` by the half it reads: `KeysView[str]`, `ValuesView[int]`,
    `ItemsView[str, int]` (collections.abc)."""
    return (f"KeysView[{_kname(kinds[0])}]" if view == "keys" else f"ValuesView[{_vname(kinds[1])}]" if view == "values"
            else f"ItemsView[{_kname(kinds[0])}, {_vname(kinds[1])}]")


def _view_misuse(what: str, view: str, kinds: "ir.DictKinds") -> str:
    return (f"{what} is a view, a {_view_type(view, kinds)}: an AOT program uses a view by a `for` loop, "
            "len(), `in`, its truth, print / str / repr / an f-string, binds it to another view name, passes it to a "
            "view parameter or returns it as a view; what a view has beyond that is not yet: a set operator, `<` or a "
            "comparison of a values() view, list() of a view except `x = list(d.keys())` "
            "(an assignment or a return of that call), dict() of keys() or values()")


_view_match = ir.view_match


def _dict_list_kinds(kind: str) -> "ir.DictKinds | None":
    """AOT mode, tier S2b: the kinds of the dicts of a `list[dict[K, V]]` annotation or inferred type, else None
    (#443 T1d: also of a `list[set[T]]`, a list of sets, whose kinds are a set's, `ir.is_set`)."""
    k = _aot_kind(kind).strip()
    m = re.fullmatch(r"(?:typing\.)?(?:list|List)\[(.+)\]", k)
    kinds = _dict_or_set_kinds(m.group(1)) if m is not None else None
    return None if kinds is not None and isinstance(kinds[1], ir.Inst) else kinds    # (#443: not as a list's items yet)


def _dict_name(kinds: "ir.DictKinds") -> str:
    if ir.is_set(kinds):
        return f"set[{_kname(kinds[0])}]"
    return f"dict[{_kname(kinds[0])}, {_vname(kinds[1])}]"


def _kname(k: "Type | tuple[Type, ...]") -> str:
    """The name of the key type `k` of a dict (a tuple key: `tuple[int, str]`)."""
    return f"tuple[{', '.join(TYPE_NAME[t] for t in k)}]" if isinstance(k, tuple) else TYPE_NAME[k]


def _vname(v: "Type | ir.DictKinds") -> str:
    """The name of the value type `v` of a dict (a dict's own kinds for a dict held as a value)."""
    return _dict_name(v) if isinstance(v, tuple) else v.cls if isinstance(v, ir.Inst) else TYPE_NAME[v]
STR_LISTS = (Type.STR_LIST, Type.STR_OPT_LIST, Type.BYTES_LIST)   # AOT mode: the `tpa_str_list` types (S1b, S2a, #443)
# AOT mode, tier S2a: the list methods called as statements (they return None)
LIST_STMT_METHODS = frozenset({"append", "insert", "extend", "clear", "reverse", "remove"})
# AOT mode, tier S2b: the set methods called as statements (they return None), and every set method name
SET_STMT_METHODS = frozenset({"add", "discard", "remove", "clear", "update"})
SET_METHOD_NAMES = SET_STMT_METHODS | {"copy", "pop", "union", "intersection", "difference", "symmetric_difference",
                                       "issubset", "issuperset", "isdisjoint"}
SET_ORDER = "(aot/set-order: the order of a set is CPython's set table, which an AOT program does not have)"
LIST_METHOD_NAMES = LIST_STMT_METHODS | {"pop", "index", "count"}
# AOT mode, tier S1b: the str methods (design 4.3.1): name -> (parameter names in order, the result type)
STR_METHODS = {
    "split": (("sep", "maxsplit"), Type.STR_LIST), "join": (("iterable",), Type.STR),
    "strip": (("chars",), Type.STR), "lstrip": (("chars",), Type.STR), "rstrip": (("chars",), Type.STR),
    "lower": ((), Type.STR), "upper": ((), Type.STR),
    "startswith": (("prefix", "start", "end"), Type.BOOL), "endswith": (("prefix", "start", "end"), Type.BOOL),
    "find": (("sub", "start", "end"), Type.I64), "replace": (("old", "new", "count"), Type.STR),
    "isalpha": ((), Type.BOOL), "isdigit": ((), Type.BOOL),
}
STR_METHOD_KEYWORDS = {"split": ("sep", "maxsplit"), "replace": ("count",)}
ARRAY_KIND = {"list[float]": Type.F64_ARRAY, "list[int]": Type.I64_ARRAY}
# AOT mode, tier S2c: a list[bool] is a native list too (BOOL_ARRAY: 0 and 1 in an int64 list, read as bools); outside
# the AOT mode BOOL_ARRAY is only a numpy bool buffer parameter
AOT_ARRAY_KIND = {**ARRAY_KIND, "list[bool]": Type.BOOL_ARRAY}
# AOT mode, #443 S2: the element lists a function returning a list of tuples returns (typedpython/tuples.py)
TUPLE_LIST_ELEMENT = {"list[int]": Type.I64_ARRAY, "list[float]": Type.F64_ARRAY, "list[str]": Type.STR_LIST,
                      "list[bool]": Type.BOOL_ARRAY}
TUPLE_ELEMENTS = (*ir.SCALARS, Type.STR, Type.I64_ARRAY, Type.F64_ARRAY, Type.STR_LIST, Type.BOOL_ARRAY)
# AOT mode, tier S2c: the lists of lists (ir.LIST_LISTS)
LIST_LIST_KINDS = {"list[list[int]]": Type.LIST_LIST, "list[list[float]]": Type.F64_LIST_LIST,
                   "list[list[str]]": Type.STR_LIST_LIST, "list[list[str | None]]": Type.STR_OPT_LIST_LIST}


def _array_elem(t: Type) -> Type:
    """The element type of the native list type `t`."""
    return {Type.F64_ARRAY: Type.F64, Type.BOOL_ARRAY: Type.BOOL}.get(t, Type.I64)

BINOP = {
    ast.Add: ir.BinOpKind.ADD, ast.Sub: ir.BinOpKind.SUB, ast.Mult: ir.BinOpKind.MUL,
    ast.Div: ir.BinOpKind.TRUEDIV, ast.FloorDiv: ir.BinOpKind.FLOORDIV, ast.Mod: ir.BinOpKind.MOD,
    ast.LShift: ir.BinOpKind.LSHIFT, ast.RShift: ir.BinOpKind.RSHIFT,
    ast.BitAnd: ir.BinOpKind.AND, ast.BitOr: ir.BinOpKind.OR, ast.BitXor: ir.BinOpKind.XOR,
}
BITWISE = (ir.BinOpKind.AND, ir.BinOpKind.OR, ir.BinOpKind.XOR)
COMPARE = {
    ast.Eq: ir.CompareKind.EQ, ast.NotEq: ir.CompareKind.NE, ast.Lt: ir.CompareKind.LT,
    ast.LtE: ir.CompareKind.LE, ast.Gt: ir.CompareKind.GT, ast.GtE: ir.CompareKind.GE,
}
MATH_ARITY = {
    ir.MathFunc.SQRT: 1, ir.MathFunc.EXP: 1, ir.MathFunc.LOG: 1, ir.MathFunc.LOG2: 1,
    ir.MathFunc.LOG10: 1, ir.MathFunc.SIN: 1, ir.MathFunc.COS: 1, ir.MathFunc.TAN: 1,
    ir.MathFunc.ASIN: 1, ir.MathFunc.ACOS: 1, ir.MathFunc.ATAN: 1, ir.MathFunc.ATAN2: 2,
    ir.MathFunc.SINH: 1, ir.MathFunc.COSH: 1, ir.MathFunc.TANH: 1, ir.MathFunc.FABS: 1,
    ir.MathFunc.HYPOT: 2, ir.MathFunc.POW: 2, ir.MathFunc.COPYSIGN: 2, ir.MathFunc.FMOD: 2,
    ir.MathFunc.ISNAN: 1, ir.MathFunc.ISINF: 1, ir.MathFunc.ISFINITE: 1,
    ir.MathFunc.FLOOR: 1, ir.MathFunc.CEIL: 1, ir.MathFunc.TRUNC: 1, ir.MathFunc.NAN_PAIR: 2,
    ir.MathFunc.ROUND: 1, ir.MathFunc.ROUND_N: 2,
}
_DEFAULT_MATH_FUNCS = frozenset({
    ir.MathFunc.SQRT, ir.MathFunc.EXP, ir.MathFunc.LOG, ir.MathFunc.SIN,
    ir.MathFunc.COS, ir.MathFunc.TAN, ir.MathFunc.FABS, ir.MathFunc.ATAN2,
    ir.MathFunc.HYPOT,
})
_MATH_BOOL_FUNCS = frozenset({ir.MathFunc.ISNAN, ir.MathFunc.ISINF, ir.MathFunc.ISFINITE})
_MATH_INT_FUNCS = frozenset({ir.MathFunc.FLOOR, ir.MathFunc.CEIL, ir.MathFunc.TRUNC, ir.MathFunc.ROUND})
_MATH_CONSTS = {
    "pi": 3.141592653589793,
    "e": 2.718281828459045,
    "tau": 6.283185307179586,
    "inf": float("inf"),
    "nan": float("nan"),
}

UNSUPPORTED = {
    "Try": "try statement", "TryStar": "try statement", "With": "with statement",
    "AsyncWith": "async with statement", "Match": "match statement", "Raise": "raise statement",
    "Assert": "assert statement", "Global": "global declaration",
    "Nonlocal": "nonlocal declaration", "FunctionDef": "nested def",
    "AsyncFunctionDef": "nested async def", "ClassDef": "nested class",
    "Import": "import inside a function", "ImportFrom": "import inside a function",
    "Delete": "del statement", "AsyncFor": "async for", "TypeAlias": "type alias",
    "Lambda": "lambda", "ListComp": "list comprehension", "SetComp": "set comprehension",
    "DictComp": "dict comprehension", "GeneratorExp": "generator expression",
    "List": "list display", "Tuple": "tuple display", "Dict": "dict display",
    "Set": "set display", "Yield": "yield (generator)", "YieldFrom": "yield from (generator)",
    "Await": "await", "IfExp": "conditional expression", "JoinedStr": "f-string",
    "NamedExpr": "assignment expression", "Starred": "starred expression", "Slice": "slicing",
}


class Skip(Exception):
    """This function cannot be expressed in the IR; it stays interpreted."""

    def __init__(self, line: int, message: str) -> None:
        super().__init__(f"line {line}: {message}")
        self.reason = f"line {line}: {message}"


def _import_math_first(fn: ast.FunctionDef) -> bool:
    """#673: the body's first statement is a plain `import math` (no alias, one name) and another follows."""
    first = fn.body[0] if fn.body else None
    return isinstance(first, ast.Import) and len(first.names) == 1 and first.names[0].name == "math" \
        and first.names[0].asname is None and len(fn.body) > 1


def _unsupported(node: ast.AST) -> Skip:
    what = UNSUPPORTED.get(type(node).__name__, f"`{type(node).__name__}`")
    return Skip(getattr(node, "lineno", 0), f"{what} is not supported")


def _src(node: ast.AST) -> str:
    return ast.unparse(node)


OPTIONAL_MARK = "(aot/optional)"


def _optional(line: int, node: ast.AST, cls: str | None = None, expr: bool = False) -> Skip:
    """AOT mode, tier S2a: a `str | None` value used where a str is needed, or a `C | None` value whose field or
    method is used, with no test before it that proves it is not None (design 4.3.2). The marker makes the finding
    `aot/optional` (aot/__init__.py)."""
    if cls is not None and optionals.shown(cls) != cls:                 # #443: `int | None` (typedpython/optionals.py)
        cls = optionals.shown(cls)
        return Skip(line, f"`{_src(node)}` is `{cls} | None`, used as {'an int' if cls == 'int' else f'a {cls}'}, and nothing before it proves it is "
                          f"not None {OPTIONAL_MARK}: {f'bind it to a name (`x = {_src(node)}`) and ' if expr else ''}test "
                          "`is not None` first (`if x is not None:`, or an `if x is None:` branch that leaves)")
    what = (f"a `{cls} | None` value whose field or method is used" if cls is not None
            else "a `str | None` value used where a str is needed")
    first = f"bind it to a name (`x = {_src(node)}`) and test " if expr else "test "
    return Skip(line, f"`{_src(node)}` is {what}, and nothing before it proves it is not None {OPTIONAL_MARK}: {first}"
                      "`is not None` first (`if x is not None:`, or an `if x is None:` branch that leaves)")


# --- the module ----------------------------------------------------------------------------------

@dataclass
class _ModuleInfo:
    bindings: dict[str, list[tuple[int, str]]]   # module-level name -> [(line, how)]
    stdlib_math: bool
    scalar_globals: dict[str, Type] = field(default_factory=dict)  # entry-global candidates
    classes: dict[str, ir.ClassDecl] = field(default_factory=dict)  # compiled fixed-layout classes
    # Top-level `import x [as y]` / `from m import n [as k]` names bound exactly once in the module:
    # local name -> dotted qualified name (`a` -> `array`, `array` -> `array.array`).
    imports: dict[str, str] = field(default_factory=dict)
    # AOT mode (`lower(path, aot=True)`): the module constants (`aot_constants`), name -> the Const a
    # read of it lowers to. `aot` is False in the default mode, and `aot_consts` is then empty.
    aot: bool = False
    aot_consts: dict[str, ir.Const] = field(default_factory=dict)
    # AOT mode: `import sys` is the one plain import of `sys` (only `sys.argv` is used, see `_Lowerer.call`),
    # and the functions that return a fixed tuple of scalars (name -> element types).
    aot_sys: bool = False
    aot_time: bool = False
    aot_tuples: dict[str, tuple[Type, ...]] = field(default_factory=dict)

    def bound(self, name: str) -> bool:
        return name in self.bindings


@dataclass
class _Signature:
    node: ast.FunctionDef
    params: tuple[ir.Param | ir.ArrayParam, ...]
    returns: Type
    # `-> tuple[a, b]`: the element kinds (a scalar type, else OBJ); None when not a tuple annotation.
    tuple_returns: tuple[Type, ...] | None = None
    tuple_ellipsis: bool = False   # `tuple[int, ...]`: a variable length
    return_annotation: str = ""
    owner: str | None = None       # the compiled class this is a method of (ir.Function.owner)
    return_cls: str | None = None
    return_optional: bool = False
    return_kinds: "ir.DictKinds | None" = None     # AOT mode, tier S2b: `-> dict[K, V]`
    return_view: str | None = None                  # ... `-> KeysView[K]` (ValuesView, ItemsView): "keys", ...
    tuple_cls: tuple[str | None, ...] = ()          # #443 S2 step B: the class of each returned tuple element

    @property
    def qname(self) -> str:
        """The IR name: `f`, or `C.m` for a method (a module function `m` cannot collide)."""
        return f"{self.owner}.{self.node.name}" if self.owner else self.node.name


AOT_ENTRY = "__tp_main"      # the IR name of the `if __name__ == "__main__":` block in AOT mode


def lower(path: Path, *, aot: bool = False, tuple_shared=None) -> ir.Module:
    """The IR of the module at `path`. `aot=True` is the AOT mode (module docstring, `verify.verify(m,
    aot=True)` is its verifier); it is off by default and nothing differs from the default mode then.
    `tuple_shared` (AOT tier T1c): `(function, name) -> bool`, may a list of tuples be shared between threads (None
    in a program without threads); the tuple pass writes one lock around every operation on such a list."""
    path = Path(path).resolve()
    source = path.read_text()
    if aot:
        source = aot_eq_helpers(source)
    tree = ast.parse(source, filename=str(path))
    if aot:
        optionals.hoist(tree)                   # #443: the helpers of `int | None`, before the `__main__` block
        loopelse.desugar(tree)                  # #443: `else` on a loop
        dunders.normalise(tree)                 # #443: `__eq__(self, other: object)`
        stdin.desugar(tree)                     # #443: `for line in sys.stdin`
        argvlist.desugar(tree)                      # #775: `sys.argv[1:]`
        optionals.branches(tree)               # #443: `x = v if c else None` is an `if`
        aotargs.desugar(tree)                   # #443: defaults and keyword arguments (the program check reports refusals)
        aotextern.lower(tree)                   # handles of a native library (the program check reports refusals)
        optionals.rebound_parameters(tree)      # #443: `if n is None: n = 10` of an `int | None` parameter
        aotwith.desugar(tree)                   # tier S3e: `with` on a context manager class (the program check reports refusals)
        aotthreads.desugar(tree)                # tier T1a: threading.Thread and Lock (the program check reports refusals)
        aot_entry(tree)
        aot_asserts(tree)
        aotexc.desugar(tree)                    # tier S3d: user exception classes (the program check reports refusals)
        aotwith.finish(tree)                    # tier S3e: the class tests of `__exit__`
        aot_exceptions(tree)
        for fn in tree.body:                    # the error a generated search helper raises is a builtin one (ir.Raise)
            if isinstance(fn, ast.FunctionDef) and fn.name.startswith("_tpeq_"):
                for n in ast.walk(fn):
                    if isinstance(n, ast.Raise) and isinstance(n.exc, ast.Call) and isinstance(n.exc.args[0], ast.Constant):
                        n.tp_builtin_raise = ("ValueError", n.exc.args[0].value)        # type: ignore[attr-defined]
    info = _module_info(tree)
    if aot:
        info.aot = True
        info.aot_consts = aot_constants(tree, info.bindings)
        sys_bound = info.bindings.get("sys", [])
        info.aot_sys = len(sys_bound) == 1 and info.imports.get("sys") == "sys"
        time_bound = info.bindings.get("time", [])
        info.aot_time = len(time_bound) == 1 and info.imports.get("time") == "time"

    skipped: dict[str, str] = {}
    early_kinds: dict[str, dict[str, list[tuple[int, str]]]] | None = None
    tuple_problems: dict[str, str] = {}
    tuple_groups: dict[str, dict[str, tuple[tuple[str, ...], bool]]] = {}
    if aot:
        # tier S2a: every function's locals typed on the source as written, then each fixed-shape tuple split into
        # one local per element on the AST the lowering reads (typedpython/tuples.py, design 4.3.2 "Tuples")
        every = [(s.name, s) for s in tree.body if isinstance(s, ast.FunctionDef)]
        every += [(f"{c.name}.{m.name}", m) for c in tree.body if isinstance(c, ast.ClassDef)
                  for m in c.body if isinstance(m, ast.FunctionDef)]
        # tier S2c: a comprehension bound to a name or returned is the loop it means (typedpython/comprehensions.py),
        # its variables typed at a probe; rewritten before the tuples are split (a loop over a list of tuples)
        # (a comprehension inside an expression: bound to a hidden name first; before an `if`, typed by its spans)
        if_hoists = comprehensions.hoist_inline(every, loops=True)
        comp_sites = comprehensions.sites(every)
        comp_types: dict[tuple[int, str], str] = {}
        loop_types: dict[int, str] = {}
        typed_by_span = comprehensions.typed_nodes(if_hoists)
        early_kinds = _inferred_kinds(path, source, tree, every, comp_sites, comp_types,
                                      loops.sites(every) + typed_by_span, loop_types)
        # #443 S2 step C: a `tuple[T, ...]` is a list nothing changes (typedpython/vartuples.py)
        vartuple_problems = vartuples.rewrite(every, early_kinds)
        comprehensions.hoist_types(if_hoists, loop_types, comp_types)
        # ... and a list comprehension that is an operand of a zip() / reversed() loop is bound to a hidden name first
        comp_sites += loops.hold_comprehensions(every, early_kinds, loop_types, comp_types)
        loops.hold_slices(every, early_kinds, loop_types)   # ... and a slice of a list a `for` loop iterates
        rewritten = comprehensions.rewrite(comp_sites, every, early_kinds, comp_types,
                                           classes=comprehensions.program_classes(tree))
        # ... and a loop over enumerate() / zip() is the loop it means (typedpython/loops.py), comprehensions' included
        loop_types.update(rewritten.held)    # (the hidden name an inner comprehension was bound to)
        rewritten.kinds, loop_problems = loops.rewrite(every, rewritten.kinds, loop_types)
        loop_problems.update(loops.row_loops(every, rewritten.kinds))   # ... and `for row in m` of a list of lists
        # ... and a range object held in a name is its bounds (typedpython/ranges.py), after the loops that read it
        rewritten.kinds, range_problems = ranges.rewrite(every, rewritten.kinds)
        split = tuples.split(tree, rewritten.kinds, shared=tuple_shared)
        tuple_groups = split.groups
        early_kinds, tuple_problems = split.kinds, {**split.problems, **range_problems, **loop_problems,
                                                    **rewritten.problems, **vartuple_problems}
    else:
        # #659: the extension mode takes the comprehension rewrite too (sum, min, max, any, all, sorted and the
        # comprehensions comprehensions.py turns into the loops they mean); the AOT mode's other passes stay its own
        every = [(s.name, s) for s in tree.body if isinstance(s, ast.FunctionDef)]
        every += [(f"{c.name}.{m.name}", m) for c in tree.body if isinstance(c, ast.ClassDef)
                  for m in c.body if isinstance(m, ast.FunctionDef)]
        if_hoists = comprehensions.hoist_inline(every)
        comp_sites = comprehensions.sites(every)
        if comp_sites:
            comp_types = {}
            loop_types = {}
            typed_by_span = comprehensions.typed_nodes(if_hoists)
            early_kinds = _inferred_kinds(path, source, tree, every, comp_sites, comp_types, typed_by_span, loop_types)
            comprehensions.hoist_types(if_hoists, loop_types, comp_types)
            rewritten = comprehensions.rewrite(comp_sites, every, early_kinds, comp_types,
                                               classes=comprehensions.program_classes(tree), aot=False)
            early_kinds, tuple_problems = rewritten.kinds, dict(rewritten.problems)
    class_decls, class_skips = _classes(tree, source, info, aot)
    info.classes = class_decls
    skipped.update(class_skips)
    signatures: dict[str, _Signature] = {}
    marked: set[str] = set()
    fastmath_marked: set[str] = set()
    for node, reason, parallel, fastmath in _targets(tree, source, info, aot):
        if reason is not None:
            skipped[node.name] = reason
            continue
        assert isinstance(node, ast.FunctionDef)
        try:
            signatures[node.name] = _signature(node, info.classes, info)
        except Skip as e:
            skipped[node.name] = e.reason
        else:
            if parallel:
                marked.add(node.name)
            if fastmath:
                fastmath_marked.add(node.name)
    for owner, node, reason in _method_targets(tree, info, aot):
        q = f"{owner}.{node.name}"
        if reason is not None:
            skipped[q] = reason
            continue
        try:
            signatures[q] = _signature(node, info.classes, info, owner=owner)
        except Skip as e:
            skipped[q] = e.reason

    if aot:
        info.aot_tuples = {n: s.tuple_returns for n, s in signatures.items()
                           if s.tuple_returns is not None
                           and all(t in TUPLE_ELEMENTS or (t is Type.OBJ and s.tuple_cls and s.tuple_cls[i])
                                   for i, t in enumerate(s.tuple_returns))     # (str: S2a; lists, instances: #443 S2)
                           and s.returns == Type.OBJ}

    for q, reason in tuple_problems.items():
        if q in signatures:
            del signatures[q]
            skipped[q] = reason
    kinds = early_kinds if early_kinds is not None else _inferred_kinds(
        path, source, tree, [(q, s.node) for q, s in signatures.items()])

    # Optimistic start: every candidate lowered, pure, not deopting; then iterate to a fixpoint
    # (purity is the greatest fixpoint through calls, may_deopt the least).
    env: dict[str, ir.Function] = {
        name: ir.Function(name=name, params=s.params, returns=s.returns, locals={}, body=(), pure=True,
                    may_deopt=False, source_line=s.node.lineno, owner=s.owner,
                    return_cls=s.return_cls, return_optional=s.return_optional, return_kinds=s.return_kinds,
                    return_view=s.return_view, tuple_cls=s.tuple_cls,
                    imports_math=not info.aot and s.owner is None and _import_math_first(s.node))
        for name, s in signatures.items()
    }
    results: dict[str, ir.Function | str] = {}
    for _ in range(25):
        new = {name: _lower_function(s, env, info, kinds) for name, s in signatures.items()}
        if new == results:
            break
        results = new
        env = {n: r for n, r in results.items() if isinstance(r, ir.Function)}
    else:
        results = {n: f"line {s.node.lineno}: purity/deopt analysis did not converge"
                   for n, s in signatures.items()}

    functions = []
    for name, result in results.items():
        if isinstance(result, ir.Function):
            functions.append(result)
        else:
            skipped[name] = result
    functions.sort(key=lambda f: f.source_line)
    functions = [
        dataclasses.replace(f, parallel=f.name in marked, fastmath=f.name in fastmath_marked)
        if (f.name in marked or f.name in fastmath_marked) else f
        for f in functions
    ]
    return ir.Module(path.stem, tuple(functions), skipped, tuple(class_decls.values()),
                     tuple_groups={q: g for q, g in tuple_groups.items() if g})


# --- AOT mode: the entry block and the module constants ---------------------------------------------

def is_main_guard(node: ast.stmt) -> bool:
    """`if __name__ == "__main__":` (the test only)."""
    if not isinstance(node, ast.If):
        return False
    t = node.test
    return (isinstance(t, ast.Compare) and isinstance(t.left, ast.Name) and t.left.id == "__name__"
            and len(t.ops) == 1 and isinstance(t.ops[0], ast.Eq) and len(t.comparators) == 1
            and isinstance(t.comparators[0], ast.Constant) and t.comparators[0].value == "__main__")


def aot_entry(tree: ast.Module) -> ast.FunctionDef | None:
    """AOT mode: replace the `if __name__ == "__main__":` block that ends the module (no `else`) by the
    function `AOT_ENTRY() -> None` whose body is the block's own statements, so the entry is lowered
    like any function and every statement keeps the line it has in the file. Nothing in the file is
    rewritten: this is a change of the parsed tree. Returns the function, or None when the module does
    not end in such a block."""
    at = len(tree.body) - 1
    while at > 0 and isinstance(tree.body[at], ast.FunctionDef) and tree.body[at].name.startswith("_tpeq_"):
        at -= 1                                         # (the helpers of `aot_eq_helpers` follow the guard)
    if not tree.body or not is_main_guard(tree.body[at]) or tree.body[at].orelse:     # type: ignore[attr-defined]
        return None
    block = tree.body[at]
    assert isinstance(block, ast.If)
    returns = ast.Constant(value=None)
    fn = ast.FunctionDef(
        name=AOT_ENTRY,
        args=ast.arguments(posonlyargs=[], args=[], vararg=None, kwonlyargs=[], kw_defaults=[],
                           kwarg=None, defaults=[]),
        body=block.body, decorator_list=[], returns=returns, type_comment=None)
    if "type_params" in ast.FunctionDef._fields:
        fn.type_params = []
    ast.copy_location(returns, block)
    ast.copy_location(fn, block)
    fn.end_lineno, fn.end_col_offset = block.end_lineno, block.end_col_offset
    tree.body[at] = fn
    return fn


class _AssertRewrite(ast.NodeTransformer):
    def visit_Assert(self, node: ast.Assert) -> ast.AST:
        # `assert c, m` is `if c: pass / else: raise AssertionError(m)`: the message is evaluated only when `c` is false, the
        # text of the exception is `str(m)` (`AssertionError(5)` has the text '5', `AssertionError(None)` 'None'),
        # and the branch that raises is what narrows (`assert x is not None`, `assert 0 <= i < n`) like a guard.
        self.generic_visit(node)
        args: list[ast.expr] = []
        if node.msg is not None:
            msg = node.msg
            if not (isinstance(msg, ast.JoinedStr) or isinstance(msg, ast.Constant) and isinstance(msg.value, str)):
                msg = ast.copy_location(ast.Call(func=ast.copy_location(ast.Name(id="str", ctx=ast.Load()), msg),
                                                 args=[msg], keywords=[]), msg)
                msg.tp_assert_msg = True                # type: ignore[attr-defined]   (aot_raise: `AssertionError(m)`'s repr)
            args = [msg]
        exc = ast.copy_location(ast.Call(func=ast.copy_location(ast.Name(id="AssertionError", ctx=ast.Load()), node),
                                         args=args, keywords=[]), node)
        fail = ast.copy_location(ast.Raise(exc=exc, cause=None), node)
        # (`if c: pass / else: raise`, not `if not c:`: a `not` of an `and` / `or` of non-bool operands is no condition)
        return ast.copy_location(ast.If(test=node.test, body=[ast.copy_location(ast.Pass(), node)], orelse=[fail]), node)


def aot_asserts(tree: ast.Module) -> None:
    """AOT mode, tier S3a (design 4.3.3): every `assert` of the module becomes the `if` / `raise` it means."""
    _AssertRewrite().visit(tree)
    ast.fix_missing_locations(tree)


def aot_exceptions(tree: ast.Module) -> None:
    """AOT mode, tier S3b (design 4.3.3): the uses of the names `except ... as e` binds become hidden locals
    (`aotexc.rewrite_function`), in every function and method of the module."""
    module_names = {n.id for s in tree.body for n in ast.walk(s) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
                    and not isinstance(s, (ast.FunctionDef, ast.ClassDef))}
    module_names |= {s.name for s in tree.body if isinstance(s, (ast.FunctionDef, ast.ClassDef))}
    module_names |= {a.asname or a.name.split(".")[0] for s in tree.body if isinstance(s, (ast.Import, ast.ImportFrom))
                     for a in s.names}

    def builtin(name: str) -> bool:
        return name not in module_names and hasattr(__import__("builtins"), name)

    for s in tree.body:
        if isinstance(s, ast.FunctionDef):
            aotexc.rewrite_function(s, builtin)
        elif isinstance(s, ast.ClassDef):
            for m in s.body:
                if isinstance(m, ast.FunctionDef):
                    aotexc.rewrite_function(m, builtin)


# --- AOT mode: a search of a list of instances of a class with __eq__ (#443 S2) --------------------------------------

EQ_HELPERS = ("contains", "index", "count", "remove", "cmp")
REPR_HELPER = "repr"            # #443: the repr of a list[C], for a C with a `__repr__`


_SCALAR_BUILTINS = frozenset(("str", "repr", "int", "float", "bool", "len", "abs", "ord", "chr", "sum", "round", "input"))


def eq_helper(kind: str, cls: str) -> str:
    """The name of the generated module function that searches (`contains`, `index`, `count`, `remove`) or compares
    (`cmp`) lists of the class `cls`, whose `__eq__` it calls."""
    return f"_tpeq_{kind}_{cls}"


def eq_shape(cls: str, fn: ast.FunctionDef) -> ast.FunctionDef | None:
    """`fn` when it is `def __eq__(self, other: C) -> bool` of the class `C` (no decorator, no default), else None: the
    one `__eq__` an AOT program compiles, whose result is a bool by its annotation (the lowering checks the body
    returns one) so CPython's reflected-operand and NotImplemented rules cannot come into play."""
    a = fn.args
    if fn.name != "__eq__" or fn.decorator_list or a.posonlyargs or a.kwonlyargs or a.vararg or a.kwarg or a.defaults \
            or len(a.args) != 2 or a.args[0].annotation is not None:
        return None
    ann = a.args[1].annotation
    named = isinstance(ann, ast.Name) and ann.id == cls
    quoted = isinstance(ann, ast.Constant) and ann.value == cls
    ret = fn.returns
    if not (named or quoted) or not (isinstance(ret, ast.Name) and ret.id == "bool"):
        return None
    return fn


_EQ_TEMPLATES = {
    "contains": """
def {name}(x: {C}, xs: list[{C}]) -> bool:
    i = 0
    while i < len(xs):
        item = xs[i]
        if item is x:
            return True
        if item.__eq__(x):
            return True
        i += 1
    return False
""",
    "index": """
def {name}(xs: list[{C}], x: {C}) -> int:
    i = 0
    while i < len(xs):
        item = xs[i]
        if item is x:
            return i
        if item.__eq__(x):
            return i
        i += 1
    raise ValueError("list.index(x): x not in list")
""",
    "count": """
def {name}(xs: list[{C}], x: {C}) -> int:
    n = 0
    i = 0
    while i < len(xs):
        item = xs[i]
        if item is x:
            n += 1
        elif item.__eq__(x):
            n += 1
        i += 1
    return n
""",
    "remove": """
def {name}(xs: list[{C}], x: {C}) -> None:
    i = 0
    while i < len(xs):
        item = xs[i]
        if item is x:
            del xs[i]
            return
        if item.__eq__(x):
            if i < len(xs):
                del xs[i]
            return
        i += 1
    raise ValueError("list.remove(x): x not in list")
""",
    "cmp": """
def {name}(a: list[{C}], b: list[{C}]) -> bool:
    if len(a) != len(b):
        return False
    i = 0
    while i < len(a) and i < len(b):
        x = a[i]
        y = b[i]
        if x is not y:
            if not x.__eq__(y):
                return False
        i += 1
    return len(a) == len(b)
""",
    "repr": """
def {name}(xs: list[{C}]) -> str:
    parts: list[str] = []
    i = 0
    while i < len(xs):
        item = xs[i]
        parts.append(item.__repr__())
        i += 1
    return "[" + ", ".join(parts) + "]"
""",
}


def aot_eq_helpers(source: str) -> str:
    """AOT mode: `source` followed by, for every top-level class with an `__eq__` of `eq_shape`, the module functions
    `eq_helper(kind, C)` CPython's list.__contains__ / index / count / remove and list.__eq__ mean for a list[C]
    (Objects/listobject.c: each pair identity first, then `item.__eq__(x)`, the length read at every step), as ordinary
    code at the end of the file, so every pass (the type probes included) sees them as the program's own. A search of a
    list[C] calls them (`_Lowerer.eq_call`)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return source
    dunders.normalise(tree)
    made: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and any(isinstance(st, ast.FunctionDef) and st.name == "__repr__"
                                                  and dunders.text_shape(st) for st in node.body):
            made.append(_EQ_TEMPLATES[REPR_HELPER].format(name=eq_helper(REPR_HELPER, node.name), C=node.name))
        if isinstance(node, ast.ClassDef) and any(isinstance(st, ast.FunctionDef) and eq_shape(node.name, st)
                                                  for st in node.body):
            for kind in EQ_HELPERS:
                made.append(_EQ_TEMPLATES[kind].format(name=eq_helper(kind, node.name), C=node.name))
    return source if not made else source.rstrip("\n") + "\n\n" + "\n".join(made)


def fold_constant(node: ast.expr, known: dict[str, int | float | bool]) -> int | float | bool:
    """AOT mode: the value of a constant expression, an int, float or bool literal, unary minus (and
    plus), and `+ - * /` over literals and earlier constants (`known`), computed with Python's own
    arithmetic on the folded values (so it is CPython's value, a float stays a float and an int an
    int). Raises ValueError with the reason otherwise."""
    if isinstance(node, ast.Constant):
        if type(node.value) in (int, float, bool, str):     # str: tier S1 (PR-S1a)
            return node.value
        raise ValueError(f"a {type(node.value).__name__} literal is not a numeric constant")
    if isinstance(node, ast.Name):
        if node.id in known:
            return known[node.id]
        raise ValueError(f"`{node.id}` is not an earlier constant")
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        v = fold_constant(node.operand, known)
        return -v if isinstance(node.op, ast.USub) else +v
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div)):
        a, b = fold_constant(node.left, known), fold_constant(node.right, known)
        try:
            if isinstance(node.op, ast.Add):
                return a + b
            if isinstance(node.op, ast.Sub):
                return a - b
            if isinstance(node.op, ast.Mult):
                return a * b
            return a / b
        except (ArithmeticError, TypeError, MemoryError) as e:
            raise ValueError(f"the expression raises {type(e).__name__}: {e}") from None
    raise ValueError(f"a `{type(node).__name__}` is not allowed in a constant expression "
                     "(only literals, unary minus and + - * / over earlier constants)")


def aot_constant(stmt: ast.stmt, known: dict[str, int | float | bool]) -> tuple[str, int | float | bool]:
    """AOT mode: (name, value) of the module-level `NAME = <constant expression>` or `NAME: T =
    <constant expression>` (T one of int, float, bool). The annotation must agree with the folded
    value's own type: CPython keeps `PI: float = 3` an int, so that is an error, not a conversion.
    Raises ValueError; the message completes "the module constant `NAME` ..."."""
    if isinstance(stmt, ast.AnnAssign):
        if not isinstance(stmt.target, ast.Name) or stmt.value is None:
            raise ValueError("needs a value (`NAME: float = <constant expression>`)")
        name, annotation, value_node = stmt.target.id, stmt.annotation, stmt.value
    else:
        assert isinstance(stmt, ast.Assign) and isinstance(stmt.targets[0], ast.Name)
        name, annotation, value_node = stmt.targets[0].id, None, stmt.value
    try:
        v = fold_constant(value_node, known)
    except ValueError as e:
        raise ValueError(f"is not a constant expression: {e}") from None
    if type(v) is int and not I64_MIN <= v <= I64_MAX:
        raise ValueError(f"is not a constant expression: the int value {v} is outside 64 bits "
                         "(big integers arrive in a later step)")
    if type(v) is str and len(v) > AOT_MAX_STR_CONSTANT:
        raise ValueError(f"is a string of {len(v)} characters, more than the {AOT_MAX_STR_CONSTANT} a constant may "
                         "have in the AOT mode (it is embedded in the program)")
    if annotation is not None:
        kind = (annotation.id if isinstance(annotation, ast.Name)
                and (annotation.id in SCALAR_KIND or annotation.id == "str") else None)
        if kind is None:
            raise ValueError(f"is annotated `{_src(annotation)}`, which is not int, float, bool or str")
        if type(v).__name__ != kind:
            hint = ("; write a float literal such as `1.0`" if kind == "float" and type(v) is int else "")
            raise ValueError(f"is annotated `{kind}` but its value is {_article(type(v).__name__)}, which "
                             f"CPython keeps as it is (an annotation converts nothing{hint})")
    return name, v


def _article(word: str) -> str:
    return f"{'an' if word[:1] in 'aeiou' else 'a'} {word}"


def aot_constants(tree: ast.Module, bindings: dict[str, list[tuple[int, str]]]) -> dict[str, ir.Const]:
    """AOT mode: every module-level typed constant, name -> the `Const` a read of it lowers to. A name
    bound more than once, or whose statement is not a constant (the AOT build reports those before the
    front end runs), is not one."""
    known: dict[str, int | float | bool] = {}
    out: dict[str, ir.Const] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            name = stmt.targets[0].id
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            name = stmt.target.id
        else:
            continue
        if len(bindings.get(name, [])) != 1:
            continue
        try:
            _, v = aot_constant(stmt, known)
        except ValueError:
            continue
        known[name] = v
        t = (Type.BOOL if type(v) is bool else Type.I64 if type(v) is int else Type.STR if type(v) is str
             else Type.F64)
        out[name] = ir.Const(t, v, name=name)
    return out


def _module_info(tree: ast.Module) -> _ModuleInfo:
    bindings: dict[str, list[tuple[int, str]]] = {}

    def add(name: str, line: int, how: str) -> None:
        bindings.setdefault(name, []).append((line, how))

    for stmt in rebinding._own_statements(tree):
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            add(stmt.name, stmt.lineno, "def")
        elif isinstance(stmt, ast.Import):
            for alias in stmt.names:
                stdlib = alias.name == "math" and alias.asname is None
                add(alias.asname or alias.name.split(".")[0], stmt.lineno,
                    "import math" if stdlib else "import")
        elif isinstance(stmt, ast.ImportFrom):
            for alias in stmt.names:
                add(alias.asname or alias.name, stmt.lineno, "import")
        else:
            for target in _binding_targets(stmt):
                for n in ast.walk(target):
                    if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                        add(n.id, stmt.lineno, "assign")
    for node in ast.walk(tree):
        if isinstance(node, ast.Global):
            for name in node.names:
                add(name, node.lineno, "global")

    math = bindings.get("math", [])
    return _ModuleInfo(bindings, len(math) == 1 and math[0][1] == "import math",
                       _scalar_globals(tree, bindings), imports=_import_names(tree, bindings))


def _import_names(tree: ast.Module, bindings: dict[str, list[tuple[int, str]]]) -> dict[str, str]:
    """Names bound by a plain top-level import and by nothing else in the module (so the name
    certainly is that module or attribute when an annotation is evaluated)."""
    out: dict[str, str] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if alias.asname:
                    out[alias.asname] = alias.name
                else:
                    root = alias.name.split(".")[0]
                    out[root] = root
        elif isinstance(stmt, ast.ImportFrom) and stmt.level == 0 and stmt.module:
            for alias in stmt.names:
                if alias.name != "*":
                    out[alias.asname or alias.name] = f"{stmt.module}.{alias.name}"
    return {n: q for n, q in out.items() if len(bindings.get(n, [])) == 1}


def _qualified(node: ast.expr, info: _ModuleInfo) -> str | None:
    """`a.b` -> "array.b" through the module's own imports, else None."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name) or node.id not in info.imports:
        return None
    return ".".join([info.imports[node.id], *reversed(parts)])


def _buffer_kind(annotation: ast.expr, info: _ModuleInfo) -> tuple[Type, str] | None:
    """The buffer-array reading of an annotation (#149), else None (an ordinary object parameter):
    `array.array[float]` / `array.array[int]` (any spelling that resolves, through this module's
    own imports, to `array.array`), and the builtin `memoryview[float]` / `memoryview[int]`. A bare `array.array`, another element type, a numpy
    `NDArray[...]` (not supported: its element arithmetic is numpy's), or a name bound more than
    once is not one."""
    if not isinstance(annotation, ast.Subscript):
        return None
    base = _qualified(annotation.value, info)
    arg = annotation.slice
    if base == "array.array" and isinstance(arg, ast.Name) and arg.id in ("float", "int") \
            and not info.bound(arg.id):
        return ARRAY_KIND[f"list[{arg.id}]"], "array"
    if isinstance(annotation.value, ast.Name) and annotation.value.id == "memoryview" \
            and not info.bound("memoryview") and isinstance(arg, ast.Name) \
            and arg.id in ("float", "int") and not info.bound(arg.id):
        return ARRAY_KIND[f"list[{arg.id}]"], "memoryview"
    if base == "numpy.typing.NDArray":
        dtype = _qualified(arg, info)
        if dtype in _NUMPY_DTYPE:
            return _NUMPY_DTYPE[dtype], "numpy"
    return None


def _element_only(fn: ast.FunctionDef, name: str) -> bool:
    """Whether every use of `name` in `fn` is `name[i]` (read or store, not a slice) or `len(name)`,
    and it is never rebound: the only uses a buffer array supports."""
    ok: set[int] = set()
    for n in ast.walk(fn):
        if isinstance(n, ast.Subscript) and isinstance(n.value, ast.Name) and n.value.id == name \
                and not isinstance(n.slice, ast.Slice) \
                and not (isinstance(n.slice, ast.Tuple) and any(isinstance(e, ast.Slice) for e in n.slice.elts)):
            ok.add(id(n.value))
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "len" \
                and len(n.args) == 1 and isinstance(n.args[0], ast.Name) and n.args[0].id == name:
            ok.add(id(n.args[0]))
    return all(id(n) in ok for n in ast.walk(fn)
               if isinstance(n, ast.Name) and n.id == name and not isinstance(n.ctx, ast.Param)
               ) and not any(isinstance(n, ast.Name) and n.id == name and isinstance(n.ctx, ast.Store)
                             for n in ast.walk(fn))


# numpy dtypes that are 8-byte buffer arrays (#220): the scalar type annotation they spell
_NUMPY_DTYPE = {"numpy.float64": Type.F64_ARRAY, "numpy.int64": Type.I64_ARRAY,
                "numpy.bool_": Type.BOOL_ARRAY, "numpy.bool": Type.BOOL_ARRAY}


def _scalar_globals(tree: ast.Module, bindings: dict[str, list[tuple[int, str]]]) -> dict[str, Type]:
    """Module-level names that are assigned exactly once, at top level, with a float/int/bool
    value, and are never rebound (`global`, `del`, `:=`, a loop target ...) anywhere in the module."""
    spoiled = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)
               and isinstance(n.ctx, ast.Del)}
    spoiled |= {n.target.id for n in ast.walk(tree)
                if isinstance(n, ast.NamedExpr) and isinstance(n.target, ast.Name)}
    found: dict[str, Type] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) \
                and stmt.value is not None:
            name, annotated = stmt.target.id, SCALAR_KIND.get(_annotation_kind(stmt.annotation))
            t = annotated
        elif isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 \
                and isinstance(stmt.targets[0], ast.Name):
            name, t = stmt.targets[0].id, _literal_type(stmt.value, found)
        else:
            continue
        if t is not None and len(bindings.get(name, [])) == 1 and name not in spoiled:
            found[name] = t
    return found


def _literal_type(node: ast.expr, known: dict[str, Type]) -> Type | None:
    """The type of an expression made only of literals, arithmetic and `known` globals."""
    if isinstance(node, ast.Constant):
        v = node.value
        if isinstance(v, bool):
            return Type.BOOL
        if isinstance(v, int):
            return Type.I64 if I64_MIN <= v <= I64_MAX else None
        return Type.F64 if isinstance(v, float) else None
    if isinstance(node, ast.Name):
        return known.get(node.id)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        t = _literal_type(node.operand, known)
        return t if t in (Type.I64, Type.F64) else None
    if isinstance(node, ast.BinOp) and type(node.op) in BINOP:
        a, b = _literal_type(node.left, known), _literal_type(node.right, known)
        if a not in (Type.I64, Type.F64) or b not in (Type.I64, Type.F64):
            return None
        if a == b == Type.I64 and not isinstance(node.op, ast.Div):
            return Type.I64
        return Type.F64
    return None


def _binding_targets(stmt: ast.stmt) -> list[ast.expr]:
    if isinstance(stmt, ast.Assign):
        return list(stmt.targets)
    if isinstance(stmt, (ast.AugAssign, ast.AnnAssign, ast.For, ast.AsyncFor)):
        return [stmt.target]
    if isinstance(stmt, (ast.With, ast.AsyncWith)):
        return [i.optional_vars for i in stmt.items if i.optional_vars is not None]
    return []


# --- fixed-layout classes (SPEC N-11) --------------------------------------------------------------

# A user override of any of these runs user code on a slot read, write or construction, which the
# direct slot access (FieldGet/FieldSet/New) would skip.
SLOT_ACCESS_DUNDERS = ("__getattribute__", "__getattr__", "__setattr__", "__delattr__", "__new__")


def _is_compiled_decorator(d: ast.expr) -> bool:
    return (isinstance(d, ast.Name) and d.id == "compiled") or (
        isinstance(d, ast.Call) and isinstance(d.func, ast.Name) and d.func.id == "compiled"
    )


def _is_realtime_decorator(d: ast.expr) -> bool:
    """`@realtime` (#587): the identity in CPython; `pipeline` checks the marked function's call tree."""
    return isinstance(d, ast.Name) and d.id == "realtime"


def realtime_functions(tree: ast.Module) -> dict[str, int]:
    """The module-level functions marked `@realtime` (#587) -> the line of their `def`."""
    return {n.name: n.lineno for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
            and any(_is_realtime_decorator(d) for d in n.decorator_list)}


def _compiled_decorator_options(d: ast.expr) -> tuple[bool, bool, str | None]:
    """Parse `@compiled` or `@compiled(parallel=..., fastmath=...)` -> (parallel, fastmath, error_reason_or_None)."""
    if isinstance(d, ast.Name):
        return False, False, None
    assert isinstance(d, ast.Call)
    if d.args:
        return False, False, (f"line {d.lineno}: `@compiled` takes keyword arguments only "
                              f"(got positional `{_src(d.args[0])}`)")
    parallel = False
    fastmath = False
    seen: set[str] = set()
    for kw in d.keywords:
        if kw.arg is None:
            return False, False, f"line {d.lineno}: `**{_src(kw.value)}` in `@compiled(...)` is not supported"
        if kw.arg not in ("parallel", "fastmath"):
            return False, False, (f"line {d.lineno}: `@compiled` keyword argument `{kw.arg}` is not "
                                  "supported (only `parallel` and `fastmath` with literal `True` or `False`)")
        if kw.arg in seen:
            return False, False, f"line {d.lineno}: `@compiled` keyword argument `{kw.arg}` is repeated"
        seen.add(kw.arg)
        if not (isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, bool)):
            return False, False, (f"line {d.lineno}: `@compiled({kw.arg}=...)` requires a literal `True` "
                                  f"or `False`, got `{_src(kw.value)}`")
        if kw.arg == "parallel":
            parallel = kw.value.value
        else:
            fastmath = kw.value.value
    return parallel, fastmath, None


def is_opted_in(path: Path) -> bool:
    """Whether the front end considers the module for compilation at all: a module-level `def` / `class`
    decorated `@compiled` (the same test `_targets` and `_classes` apply)."""
    source = Path(path).read_text()
    return any(
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        and any(_is_compiled_decorator(d) for d in node.decorator_list)
        for node in ast.parse(source, filename=str(path)).body)


def _classes(
    tree: ast.Module, source: str, info: _ModuleInfo, aot: bool = False,
) -> tuple[dict[str, ir.ClassDecl], dict[str, str]]:
    decls: dict[str, ir.ClassDecl] = {}
    skipped: dict[str, str] = {}
    known_names = {
        node.name for node in tree.body
        if isinstance(node, ast.ClassDef)
        and (aot or any(isinstance(d, ast.Name) and d.id == "compiled" for d in node.decorator_list))
    }
    _DICT_CLASSES.clear()
    if aot:
        # (a class with a base is an exception class, a `_tp` class one the emitter writes natively: neither is a value)
        _DICT_CLASSES.update(node.name for node in tree.body if isinstance(node, ast.ClassDef) and not node.bases
                             and not node.name.startswith("_tp"))
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        marked = any(isinstance(d, ast.Name) and d.id == "compiled" for d in node.decorator_list)
        if not marked and not aot:
            continue
        result = _class_decl(node, tree, info, aot=aot, known_names=known_names)
        if isinstance(result, str):
            skipped[node.name] = result
        else:
            decls[node.name] = result
    return decls, skipped


def _obj_list_class(kind: str, classes) -> str | None:
    """AOT mode, tier S2a: the compiled class C of a `list[C]` annotation or inferred type (`list[prog.C]`, a quoted
    forward reference), else None."""
    k = kind.strip("'\"").replace(" ", "")
    m = re.fullmatch(r"(?:typing\.)?(?:list|List)\[(.+)\]", k)
    if m is None:
        return None
    inner = m.group(1).strip("'\"")
    if "." in inner:
        inner = inner.rsplit(".", 1)[1]
    return inner if inner in classes else None


def _aot_field_decl(fname: str, ann: ast.expr, known_names: set[str]) -> ir.FieldDecl | None:
    """Resolve an AOT class field annotation to an `ir.FieldDecl`."""
    kind = _annotation_kind(ann)
    if (lc := _obj_list_class(kind, known_names)) is not None:
        return ir.FieldDecl(fname, Type.OBJ_LIST, cls=lc)      # tier S2a: a list of instances of a compiled class
    if (dk := _dict_or_set_kinds(kind)) is not None:
        return ir.FieldDecl(fname, Type.DICT, kinds=dk)         # tier S2b: a dict or a set (acyclic)
    if (dk := _dict_list_kinds(kind)) is not None:
        return ir.FieldDecl(fname, Type.DICT_LIST, kinds=dk)    # tier S2b: a list of dicts (acyclic)
    if (ll := LIST_LIST_KINDS.get(kind.strip("'\"").replace(" ", "").replace("|None", " | None"))) is not None:
        return ir.FieldDecl(fname, ll)                  # #443 T1c: a list of lists (acyclic: its rows hold no object)
    if kind in SCALAR_KIND:
        return ir.FieldDecl(fname, SCALAR_KIND[kind])
    if kind.strip("'\"") == "str":
        return ir.FieldDecl(fname, Type.STR)            # tier S1b: an owned str (acyclic: a str holds nothing)
    if AOT_KIND.get(_aot_kind(kind)) is Type.STR_OPT:
        return ir.FieldDecl(fname, Type.STR_OPT)        # tier S2a
    if kind.strip("'\"") == "bytes":
        return ir.FieldDecl(fname, Type.BYTES)          # #443 S2: an owned bytes (acyclic: a bytes holds nothing)
    if kind in ARRAY_KIND:
        return ir.FieldDecl(fname, ARRAY_KIND[kind])
    if kind.replace(" ", "") == "list[bool]":
        return ir.FieldDecl(fname, Type.BOOL_ARRAY)     # #443 S2: a list of bool (0 and 1 in an int64 list, as a local)
    if kind.replace(" ", "") in ("list[str]", "List[str]", "typing.List[str]"):
        return ir.FieldDecl(fname, Type.STR_LIST)       # #443 S2: a list of str (acyclic: a str holds nothing)
    if (sl := AOT_KIND.get(_aot_kind(kind))) in (Type.STR_OPT_LIST, Type.BYTES_LIST):
        return ir.FieldDecl(fname, sl)                  # #443 T1d: a list of `str | None` or of bytes (acyclic)
    # class or class | None (including string forward references)
    stripped = kind.strip("'\"")
    optional = False
    for prefix in ("Optional[", "typing.Optional["):
        if stripped.startswith(prefix) and stripped.endswith("]"):
            stripped, optional = stripped[len(prefix):-1].strip(), True
    parts = [p.strip().strip("'\"") for p in stripped.split("|")]
    named = [p for p in parts if p != "None"]
    if len(named) == 1 and named[0] in known_names:
        optional = optional or ("None" in parts)
        return ir.FieldDecl(fname, Type.OBJ, cls=named[0], optional=optional)
    return None


def _class_decl(
    node: ast.ClassDef, tree: ast.Module, info: _ModuleInfo,
    aot: bool = False, known_names: set[str] | None = None,
) -> ir.ClassDecl | str:
    """The `ClassDecl` of a class whose layout is fixed in CPython too, else why it is not one."""
    name, at = node.name, f"line {node.lineno}: class `{node.name}`"
    other = [d for d in node.decorator_list if not (isinstance(d, ast.Name) and d.id == "compiled")]
    if other:
        return f"{at}: decorator `@{_src(other[0])}` is not supported (only `@compiled`)"
    if node.decorator_list and info.bound("compiled"):
        return f"{at}: `compiled` is bound in this module, so `@compiled` is not the builtin"
    if node.keywords:
        return f"{at}: has a metaclass or class keyword `{node.keywords[0].arg}`"
    bases = [b for b in node.bases if not (isinstance(b, ast.Name) and b.id == "object")]
    if bases or (node.bases and info.bound("object")):
        shown = _src(bases[0]) if bases else "object"
        return f"{at}: has a base class `{shown}` (only `object` is allowed)"
    if len(info.bindings.get(name, [])) > 1:
        lines = ", ".join(str(line) for line, _ in info.bindings[name])
        return f"{at}: `{name}` is bound more than once (lines {lines})"
    for n in ast.walk(tree):
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Del) and n.id == name:
            return f"{at}: `{name}` is deleted (line {n.lineno}); bound more than once"
        if isinstance(n, ast.NamedExpr) and isinstance(n.target, ast.Name) and n.target.id == name:
            return f"{at}: `{name}` is rebound by `:=` (line {n.lineno}); bound more than once"
        if isinstance(n, ast.ClassDef) and any(isinstance(b, ast.Name) and b.id == name
                                               for b in n.bases):
            return f"{at}: is subclassed by `{n.name}` (line {n.lineno})"
        for target in _assigned_attributes(n):
            if isinstance(target.value, ast.Name) and target.value.id == name:
                return (f"{at}: its class attribute `{target.attr}` is assigned at line "
                        f"{target.lineno}")
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) \
                and n.func.id in ("setattr", "delattr") and n.args \
                and isinstance(n.args[0], ast.Name) and n.args[0].id == name:
            return f"{at}: its class attribute is assigned by `{_src(n)}` at line {n.lineno}"

    slots: ast.expr | None = None
    annotated: list[str] = []
    annotated_anns: dict[str, ast.expr] = {}
    init: ast.FunctionDef | None = None
    has_del = False
    for st in node.body:
        if isinstance(st, ast.Expr) and isinstance(st.value, ast.Constant) \
                and isinstance(st.value.value, str):
            continue
        if isinstance(st, ast.Pass):
            continue
        if isinstance(st, ast.Assign) and len(st.targets) == 1 \
                and isinstance(st.targets[0], ast.Name) and st.targets[0].id == "__slots__":
            slots = st.value
        elif isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name) and st.value is None:
            annotated.append(st.target.id)
            annotated_anns[st.target.id] = st.annotation
        elif isinstance(st, ast.FunctionDef):
            if st.name in SLOT_ACCESS_DUNDERS:
                return f"{at}: defines `{st.name}`, which runs user code on slot access"
            if st.name == "__init__":
                init = st
            if st.name == "__del__":
                has_del = True
        else:
            return (f"{at}: class body statement `{_src(st).splitlines()[0]}` (line {st.lineno}) "
                    "is not supported (only `__slots__`, bare field annotations and methods)")
    if slots is None:
        if not aot:
            return f"{at}: has no `__slots__`"
        fields = tuple(dict.fromkeys(annotated))
    else:
        if not (isinstance(slots, (ast.Tuple, ast.List)) and all(
                isinstance(e, ast.Constant) and isinstance(e.value, str) for e in slots.elts)):
            return f"{at}: `__slots__` is not a literal tuple or list of strings"
        fields = tuple(e.value for e in slots.elts)  # type: ignore[attr-defined]
        twice = next((f for f in fields if fields.count(f) > 1), None)
        if twice is not None:
            return f"{at}: `__slots__` lists `{twice}` twice"
        if set(fields) != set(annotated):
            return (f"{at}: `__slots__` {fields} does not equal its annotated fields "
                    f"{tuple(dict.fromkeys(annotated))}")
    field_decls: tuple[ir.FieldDecl, ...] = ()
    if aot:
        decls_list: list[ir.FieldDecl] = []
        names_set = known_names if known_names is not None else {name}
        for f in fields:
            fd = _aot_field_decl(f, annotated_anns[f], names_set)
            if fd is None:
                return f"{at}: field `{f}` has unsupported AOT type `{_src(annotated_anns[f])}`"
            decls_list.append(fd)
        field_decls = tuple(decls_list)
    exc_id = getattr(node, "tp_exc_id", None)             # tier S3d: set by aotexc.desugar
    return ir.ClassDecl(name, fields, init is not None and _trivial_init(init, fields), has_del, field_decls,
                        exc_id is not None, exc_id or 0, getattr(node, "tp_native", ""))


def _assigned_attributes(n: ast.AST) -> list[ast.Attribute]:
    targets: list[ast.expr] = []
    if isinstance(n, ast.Assign):
        targets = list(n.targets)
    elif isinstance(n, (ast.AugAssign, ast.AnnAssign)):
        targets = [n.target]
    elif isinstance(n, ast.Delete):
        targets = list(n.targets)
    elif isinstance(n, (ast.For, ast.AsyncFor)):
        targets = [n.target]
    found: list[ast.Attribute] = []
    for t in targets:
        found += [x for x in ast.walk(t) if isinstance(x, ast.Attribute)]
    return found


def _trivial_init(init: ast.FunctionDef, fields: tuple[str, ...]) -> bool:
    """`__init__(self, p0, p1, ...)` whose body is exactly `self.<f> = <param>` once per slot, with
    parameter i stored into slot i (`ir.ClassDecl.trivial_init`). Statement order is free."""
    a = init.args
    if init.decorator_list or a.posonlyargs or a.kwonlyargs or a.vararg or a.kwarg or a.defaults \
            or init.returns is not None and _src(init.returns) != "None" or not a.args:
        return False
    self_name, params = a.args[0].arg, [x.arg for x in a.args[1:]]
    body = list(init.body)
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
            and isinstance(body[0].value.value, str):
        body = body[1:]
    if len(params) != len(fields) or len(set(params)) != len(params) or len(body) != len(fields):
        return False
    stored: dict[str, str] = {}
    for st in body:
        if not (isinstance(st, ast.Assign) and len(st.targets) == 1
                and isinstance(st.targets[0], ast.Attribute)
                and isinstance(st.targets[0].value, ast.Name)
                and st.targets[0].value.id == self_name and isinstance(st.value, ast.Name)
                and st.value.id in params and self_name not in params):
            return False
        field_name = st.targets[0].attr
        if field_name not in fields or field_name in stored:
            return False
        stored[field_name] = st.value.id
    return all(stored.get(f) == p for f, p in zip(fields, params))


def _aot_unqualified(kind: str, classes: dict[str, ir.ClassDecl]) -> str:
    """AOT mode: Pyrefly spells an inferred class with its module (`prog.Node`, `prog.Node | None`). An AOT program
    imports no module that defines a class (only math, sys and time), so a qualified name whose last part is a class of
    the program is that class (a local bound from a call result otherwise lost its class)."""
    parts, changed = [], False
    for p in kind.split("|"):
        q = p.strip()
        if "." in q and q.rsplit(".", 1)[1] in classes:
            q, changed = q.rsplit(".", 1)[1], True
        parts.append(q)
    # unchanged spelling unless a part was qualified; `_class_of` splits on a bare `|` without stripping blanks
    return "|".join(parts) if changed else kind


_THREAD_SPELLED = {"Thread": "_tp_Thread", "Lock": "_tp_Lock", "lock": "_tp_Lock", "threading.Thread": "_tp_Thread",
                   "threading.Lock": "_tp_Lock", "_thread.lock": "_tp_Lock",
                   "LockType": "_tp_Lock", "_thread.LockType": "_tp_Lock",      # (the spelling before Python 3.13)
                   "Event": "_tp_Event", "threading.Event": "_tp_Event",      # (tier T1c: Event)
                   # tier T1e: how the type checker spells the other primitives
                   "RLock": "_tp_RLock", "threading.RLock": "_tp_RLock", "_thread.RLock": "_tp_RLock",
                   "Condition": "_tp_Condition", "threading.Condition": "_tp_Condition",
                   "Semaphore": "_tp_Semaphore", "threading.Semaphore": "_tp_Semaphore",
                   "BoundedSemaphore": "_tp_BoundedSemaphore", "threading.BoundedSemaphore": "_tp_BoundedSemaphore",
                   "Barrier": "_tp_Barrier", "threading.Barrier": "_tp_Barrier"}


def _class_of(kind: str, classes: dict[str, ir.ClassDecl]) -> tuple[str, bool] | None:
    """`C`, `C | None`, `None | C`, `Optional[C]`, `"C | None"` (an annotation spelled by
    `_annotation_kind`) -> (C, optional) for a compiled class C, else None."""
    kind = kind.strip("'\"")
    if aotthreads.SPELLED and "[" in kind:
        q = aotthreads.SPELLED.get(aotthreads.queue_spelling(kind))
        if q is not None and q in classes:
            return q, False                           # tier T1d: how the type checker spells a queue (`queue.Queue[int]`)
    optional = False
    for prefix in ("Optional[", "typing.Optional["):
        if kind.startswith(prefix) and kind.endswith("]"):
            kind, optional = kind[len(prefix):-1], True
    parts = [p.strip("'\"") for p in kind.split("|")]
    named = [p for p in parts if p != "None"]
    if len(named) == 1 and named[0] not in classes and _THREAD_SPELLED.get(named[0]) in classes:
        named = [_THREAD_SPELLED[named[0]]]         # tier T1a: how the type checker spells `threading.Thread` / `Lock`
    if len(named) != 1 or named[0] not in classes:
        return None
    return named[0], optional or len(named) != len(parts)


def _targets(
    tree: ast.Module, source: str, info: _ModuleInfo, aot: bool = False,
) -> list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, str | None, bool, bool]]:
    found: list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, str | None, bool, bool]] = []
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        marked = [d for d in node.decorator_list if _is_compiled_decorator(d)]
        if not marked and not aot:      # AOT mode: every top-level def is a target (owner decision D6)
            continue
        reason = None
        parallel = False
        fastmath = False
        if marked and info.bound("compiled"):
            line = info.bindings["compiled"][0][0]
            reason = (f"line {node.lineno}: `compiled` is bound in this module (line {line}), "
                      "so `@compiled` is not the builtin")
        elif other := [d for d in node.decorator_list if d not in marked and not _is_realtime_decorator(d)]:
            reason = (f"line {other[0].lineno}: decorator `@{_src(other[0])}` is not supported "
                      "(only `@compiled`)")
        else:
            for d in marked:
                par, fm, r = _compiled_decorator_options(d)
                if r is not None:
                    reason = r
                    break
                parallel = parallel or par
                fastmath = fastmath or fm
        if reason is None:
            if isinstance(node, ast.AsyncFunctionDef):
                reason = f"line {node.lineno}: async function is not supported"
            elif len(info.bindings.get(node.name, [])) > 1:
                lines = ", ".join(str(line) for line, _ in info.bindings[node.name])
                reason = f"line {node.lineno}: `{node.name}` is bound more than once (lines {lines})"
        found.append((node, reason, parallel, fastmath))
    return found


def _del_shape(fn: ast.FunctionDef) -> bool:
    """tier D1 (#443): `def __del__(self) -> None:` exactly (one positional parameter, no default, no decorator)."""
    a = fn.args
    return (fn.name == "__del__" and len(a.args) == 1 and not a.posonlyargs and not a.kwonlyargs and a.vararg is None
            and a.kwarg is None and not a.defaults and not fn.decorator_list
            and isinstance(fn.returns, ast.Constant) and fn.returns.value is None)


def _method_targets(
    tree: ast.Module, info: _ModuleInfo, aot: bool = False,
) -> list[tuple[str, ast.FunctionDef, str | None]]:
    """(class, def, reason it stays interpreted or None) for every `def` in the body of a class that
    is a `ClassDecl` (SPEC N-11, #155). Only a plain instance method is a candidate: no decorator,
    not a dunder (the interpreter runs those: `__init__` is lowered by `trivial_init`, the rest
    would change what `repr`, `==`, `del` ... do when compiled), not a name-mangled `__private`,
    defined once in the class body, not using `super()` or `__class__` (the compiler creates the
    cell for the original function only), and `self` is unannotated or annotated with the class."""
    found: list[tuple[str, ast.FunctionDef, str | None]] = []
    for node in tree.body:
        if not isinstance(node, ast.ClassDef) or node.name not in info.classes:
            continue
        counts: dict[str, int] = {}
        for st in node.body:
            if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
                counts[st.name] = counts.get(st.name, 0) + 1
        for st in node.body:
            if isinstance(st, ast.AsyncFunctionDef):
                found.append((node.name, st, f"line {st.lineno}: async method is not supported"))  # type: ignore[arg-type]
                continue
            if not isinstance(st, ast.FunctionDef):
                continue
            at = f"line {st.lineno}"
            reason = None
            if st.decorator_list:
                reason = (f"{at}: decorator `@{_src(st.decorator_list[0])}` on a method is not "
                          "supported (a plain instance method only)")
            elif st.name.startswith("__") and not (aot and (st.name == "__init__" or eq_shape(node.name, st) is not None
                                                            or dunders.text_shape(st) or _del_shape(st))):
                reason = (f"{at}: `{st.name}` is a dunder or name-mangled method; it stays "
                          "interpreted (the interpreter runs it)")
            elif counts[st.name] > 1:
                reason = f"{at}: `{st.name}` is defined more than once in the class body"
            elif not st.args.args and not st.args.posonlyargs:
                reason = f"{at}: a method without a positional `self` parameter"
            else:
                used = next((n for n in ast.walk(st) if isinstance(n, ast.Name)
                             and n.id in ("super", "__class__")), None)
                if used is not None:
                    reason = (f"{at}: `{used.id}` needs the class cell of the original function; "
                              "the method stays interpreted")
            found.append((node.name, st, reason))
    return found


def _signature(fn: ast.FunctionDef, classes: dict[str, ir.ClassDecl] | None = None,
               info: _ModuleInfo | None = None, owner: str | None = None) -> _Signature:
    args = fn.args
    line = fn.lineno
    if args.posonlyargs:
        raise Skip(line, "positional-only parameters are not supported")
    if args.kwonlyargs:
        raise Skip(line, "keyword-only parameters are not supported")
    if args.vararg is not None:
        raise Skip(line, f"`*{args.vararg.arg}` is not supported")
    if args.kwarg is not None:
        raise Skip(line, f"`**{args.kwarg.arg}` is not supported")
    if args.defaults:
        raise Skip(line, "default parameter values are not supported")
    params: list[ir.Param | ir.ArrayParam] = []
    kinds_map = AOT_KIND if info is not None and info.aot else SCALAR_KIND      # tier S1: `str` in AOT mode only
    for position, a in enumerate(args.args):
        if owner is not None and position == 0:
            # `self` (ir.Function.owner): unannotated, or annotated with the class itself
            if a.annotation is not None and _annotation_kind(a.annotation).strip("'\"") != owner:
                raise Skip(a.lineno, f"`{a.arg}` is annotated `{_src(a.annotation)}`, not the "
                                     f"class `{owner}`")
            params.append(ir.Param(a.arg, Type.OBJ, owner, False))
            continue
        if a.annotation is None:
            raise Skip(a.lineno, f"parameter `{a.arg}` has no annotation")
        kind = _annotation_kind(a.annotation)
        buffer = _buffer_kind(a.annotation, info) if info is not None else None
        if buffer is not None and buffer[1] == "numpy" and not _element_only(fn, a.arg):
            buffer = None       # #220: used as a whole object (np.sum(x), x.T, passed on): opaque
        if buffer is not None:
            params.append(ir.ArrayParam(a.arg, buffer[0], False, buffer[1]))  # `stored` set later
        elif kind in (AOT_ARRAY_KIND if info is not None and info.aot else ARRAY_KIND):
            params.append(ir.ArrayParam(a.arg, AOT_ARRAY_KIND[kind], False))  # `stored` set later
        elif (c := _class_of(kind, classes or {})) is not None:
            params.append(ir.Param(a.arg, Type.OBJ, c[0], c[1]))
        elif info is not None and info.aot and (lc := _obj_list_class(kind, classes or {})) is not None:
            params.append(ir.Param(a.arg, Type.OBJ_LIST, lc))               # tier S2a: list[C]
        elif info is not None and info.aot and (dk := _dict_or_set_kinds(kind)) is not None:
            params.append(ir.Param(a.arg, Type.DICT, kinds=dk))             # tier S2b: dict[K, V], set[T]
        elif info is not None and info.aot and (dk := _dict_list_kinds(kind)) is not None:
            params.append(ir.Param(a.arg, Type.DICT_LIST, kinds=dk))        # tier S2b: list[dict[K, V]]
        elif info is not None and info.aot and _aot_kind(kind) in LIST_LIST_KINDS:
            params.append(ir.Param(a.arg, LIST_LIST_KINDS[_aot_kind(kind)]))  # tier S2c: list[list[T]]
        elif info is not None and info.aot and (vk := _view_kinds(kind)) is not None:
            params.append(ir.Param(a.arg, Type.DICT, kinds=vk[1], view=vk[0]))  # tier S2b: a view holds its dict
        else:
            params.append(ir.Param(a.arg, kinds_map.get(_aot_kind(kind) if kinds_map is AOT_KIND else kind, Type.OBJ)))
    if fn.returns is None:
        raise Skip(line, "no return annotation")
    if isinstance(fn.returns, ast.Constant) and fn.returns.value is None:
        returns = Type.NONE
    else:
        rk = _annotation_kind(fn.returns)
        returns = kinds_map.get(_aot_kind(rk) if kinds_map is AOT_KIND else rk, Type.OBJ)
        if returns == Type.OBJ and info is not None and info.aot:
            # AOT mode: a returned list is a native array (a counted list the caller then owns)
            returns = AOT_ARRAY_KIND.get(_annotation_kind(fn.returns), returns)
        if returns in ir.SCALARS and any(
                isinstance(p, ir.ArrayParam) and p.buffer == "numpy" for p in params):
            returns = Type.OBJ      # #220: the interpreter returns np.float64 / np.int64 / np.bool
    elements, ellipsis = _tuple_annotation(fn.returns, aot=info is not None and info.aot)
    ret_cls, ret_opt = None, False
    ret_kinds = None
    ret_view = None
    if info is not None and info.aot and not (isinstance(fn.returns, ast.Constant) and fn.returns.value is None):
        ret_kinds = _dict_or_set_kinds(_annotation_kind(fn.returns))
        if ret_kinds is not None:
            returns = Type.DICT                                             # tier S2b: dict[K, V]
        elif (ret_kinds := _dict_list_kinds(_annotation_kind(fn.returns))) is not None:
            returns = Type.DICT_LIST                                        # tier S2b: list[dict[K, V]]
        elif _aot_kind(_annotation_kind(fn.returns)) in LIST_LIST_KINDS:
            returns = LIST_LIST_KINDS[_aot_kind(_annotation_kind(fn.returns))]  # tier S2c: list[list[T]]
        elif (vk := _view_kinds(_annotation_kind(fn.returns))) is not None:
            returns = Type.DICT                                             # tier S2b: a view, its dict returned
            ret_view, ret_kinds = vk
    if returns == Type.OBJ and classes:
        rc = _class_of(_annotation_kind(fn.returns), classes)
        if rc is not None:
            ret_cls, ret_opt = rc
        elif info is not None and info.aot and (lc := _obj_list_class(_annotation_kind(fn.returns), classes)):
            returns, ret_cls = Type.OBJ_LIST, lc                             # tier S2a: list[C]
    tuple_cls: tuple[str | None, ...] = ()
    if elements is not None and classes and isinstance(fn.returns, ast.Subscript):
        items = fn.returns.slice.elts if isinstance(fn.returns.slice, ast.Tuple) else [fn.returns.slice]
        found = [_class_of(_annotation_kind(i), classes) for i in items]
        # (an optional instance, `C | None`, is not a tuple element here: refused as an OBJ of no class)
        tuple_cls = tuple(c[0] if c is not None and not c[1] else None for c in found)
    return _Signature(fn, tuple(params), returns, elements, ellipsis, _src(fn.returns), owner,
                      return_cls=ret_cls, return_optional=ret_opt, return_kinds=ret_kinds, return_view=ret_view,
                      tuple_cls=tuple_cls)


def _tuple_annotation(annotation: ast.expr, aot: bool = False) -> tuple[tuple[Type, ...] | None, bool]:
    """`tuple[int, float]` -> ((I64, F64), False); `tuple[int, ...]` -> (None, True). AOT mode: a `str` element is
    STR (tier S2a)."""
    if not (isinstance(annotation, ast.Subscript) and isinstance(annotation.value, ast.Name)
            and annotation.value.id == "tuple"):
        return None, False
    inner = annotation.slice
    items = list(inner.elts) if isinstance(inner, ast.Tuple) else [inner]
    if any(isinstance(i, ast.Constant) and i.value is Ellipsis for i in items):
        return None, True
    if aot:
        # (#443 S2: a list[int] / list[float] / list[bool] / list[str] element is an element list of a returned list of tuples)
        return tuple(Type.STR if _annotation_kind(i) == "str" else TUPLE_LIST_ELEMENT.get(_annotation_kind(i))
                     or SCALAR_KIND.get(_annotation_kind(i), Type.OBJ) for i in items), False
    return tuple(SCALAR_KIND.get(_annotation_kind(i), Type.OBJ) for i in items), False


def _annotation_kind(annotation: ast.expr) -> str:
    if isinstance(annotation, ast.Name) and annotation.id in SCALAR_KIND:
        return annotation.id
    return _src(annotation).replace(" ", "")


# --- local types from Pyrefly --------------------------------------------------------------------

def _inferred_kinds(
    path: Path, source: str, tree: ast.Module, functions: list[tuple[str, ast.FunctionDef]],
    comp_sites: "list[comprehensions.Site] | None" = None, comp_types: dict[tuple[int, str], str] | None = None,
    loop_sites: list[ast.expr] | None = None, loop_types: dict[int, str] | None = None,
) -> dict[str, dict[str, list[tuple[int, str]]]]:
    """IR function name -> local -> [(line, base type)] for every unannotated assignment (Pyrefly). AOT mode, tier
    S2c: with `comp_sites`, also the type of each comprehension variable at its probe, into `comp_types`; with
    `loop_sites`, the type of each zip() operand at its load in its `for` header, into `loop_types` (the probes insert
    nothing before a `for` header on its line, so its columns are those of the source)."""
    scopes = rebinding._scopes(tree)
    keys = {id(fn): q for q, fn in functions}
    wanted_scopes = {scopes.index(fn) for _, fn in functions}
    wanted = [a for a in rebinding.assignments(tree) if a.scope in wanted_scopes]
    if not wanted and not comp_sites and not loop_sites:
        return {}
    probed, probes = rebinding.probe(source, wanted)
    placed: dict[tuple[int, str], tuple[int, int]] = {}
    if comp_sites:
        probed, probes, placed = comprehensions.probe(probed, probes, wanted, comp_sites)
    with tempfile.TemporaryDirectory(prefix="typedpython-frontend-") as work:
        copies = gate._mirror(Path(work), {str(path): probed})
        [copy] = copies
        roots = pyrefly.import_roots([str(path)])
        report = pyrefly.run([Path(copy)], [Path(work) / "0", Path(copy).parent, *roots])
        types = report.expression_types.get(copy, {})
        spans = report.expression_spans.get(copy, {})

    if loop_types is not None:
        for a in loop_sites or []:
            if isinstance(a, ast.Name):
                if (a.lineno, a.col_offset + 1) in types:
                    loop_types[id(a)] = rebinding._base(types[(a.lineno, a.col_offset + 1)])
                continue
            # an expression operand (tier S2c): by its whole span, since a name can start at the same place
            at = (a.lineno, a.col_offset + 1, a.end_lineno, (a.end_col_offset or 0) + 1)
            if at not in spans and isinstance(a, ast.GeneratorExp):
                # the sole argument of a call: Python's node holds the call's parentheses, Pyrefly's span does not
                at = (a.lineno, a.col_offset + 2, a.end_lineno, (a.end_col_offset or 0))
            if at in spans:
                loop_types[id(a)] = rebinding._base(spans[at])
                # the loop a comprehension's rewrite makes holds a copy of the operand, found by its line and text
                loop_types[(a.lineno, ast.unparse(a))] = loop_types[id(a)]  # type: ignore[index]
    if comp_types is not None:
        for key, at in placed.items():
            if at in types:
                comp_types[key] = rebinding._base(types[at])
        if loop_types is not None:
            # tier S2c: an expression operand of a zip() / reversed() in a comprehension, for the loop its rewrite
            # makes (which holds a copy of the operand, found by its line and text)
            for site in comp_sites or []:
                for label, op in comprehensions.operand_probes(site.comp):
                    if (id(site.comp), label) in comp_types:
                        loop_types[(op.lineno, ast.unparse(op))] = comp_types[(id(site.comp), label)]  # type: ignore[index]
    found: dict[str, dict[str, list[tuple[int, str]]]] = {}
    for p in probes:
        a = p.assignment
        if a is None:
            continue
        spelled = types.get((p.line, p.column), "Unknown")
        function = scopes[a.scope]
        assert isinstance(function, ast.FunctionDef)
        found.setdefault(keys[id(function)], {}).setdefault(p.name, []).append(
            (a.line, rebinding._base(spelled)))
    return found


# --- one function --------------------------------------------------------------------------------

def _lower_function(
    sig: _Signature, env: dict[str, ir.Function], info: _ModuleInfo,
    kinds: dict[str, dict[str, list[tuple[int, str]]]],
) -> ir.Function | str:
    inferred = kinds.get(sig.qname, {})
    if any(isinstance(p, ir.ArrayParam) and p.buffer == "numpy" for p in sig.params):
        inferred = _numpy_kinds(sig, inferred)
    if info.aot:
        # One lowering, in the pure mode, whatever the result's purity: there is no interpreter to
        # retry in, so no `INT` and no object-int fallback. A function that holds an object operation
        # (a call that is not direct, say) comes back impure and the back end names the operation.
        try:
            return _lower_in_mode(sig, env, info, inferred, impure=False)
        except Skip as e:
            return e.reason
    pure_error: Skip | None = None
    try:
        fn = _lower_in_mode(sig, env, info, inferred, impure=False)
        if fn.pure:
            return fn
    except Skip as e:
        pure_error = e
    try:
        return _lower_in_mode(sig, env, info, inferred, impure=True)
    except Skip as e:
        # The pure attempt's reason is the natural one, unless it stopped after an impure construct:
        # then the function was never going to be pure and the pure mode's types (a native int where
        # the impure mode has an object) make its complaint beside the point.
        if pure_error is not None and not getattr(pure_error, "impure_seen", False):
            return pure_error.reason
        return e.reason


_NUMPY_SPELLED = {"float64": "float", "numpy.float64": "float", "int64": "int", "numpy.int64": "int",
                  "bool_": "bool", "numpy.bool_": "bool", "numpy.bool": "bool"}


def _numpy_kinds(sig: _Signature, inferred: dict[str, list[tuple[int, str]]],
                 ) -> dict[str, list[tuple[int, str]]]:
    """Pyrefly spells a value computed from a numpy element `Unknown` when it cannot import numpy
    (or `float64` / `int64` when it can): in a function with numpy arrays (#220) those entries are
    re-read from the source, as the scalar kind (float / int / bool) the interpreter's numpy scalar
    stands for. An entry stays `Unknown` when the source does not settle it."""
    arrays = {p.name: p.type for p in sig.params if isinstance(p, ir.ArrayParam) and p.buffer == "numpy"}
    scalars = {p.name: _annotation_kind(p_node.annotation)
               for p, p_node in zip(sig.params, sig.node.args.args)
               if isinstance(p, ir.Param) and p.type in ir.SCALARS}
    nodes = {n.lineno: n for n in ast.walk(sig.node)
             if isinstance(n, (ast.Assign, ast.AugAssign)) and len(getattr(n, "targets", [0])) == 1}

    # newer numpy stubs type an element `typing.Any`: the same "source settles it" case as `Unknown`
    out = {name: [(line, _NUMPY_SPELLED.get(k, "Unknown" if k == "typing.Any" else k)) for line, k in entries]
           for name, entries in inferred.items()}

    def known(name: str) -> str | None:
        ks = {k for _, k in out.get(name, []) if k != "Unknown"}
        if name in scalars:
            ks.add(scalars[name])
        return next(iter(ks)) if len(ks) == 1 else None

    def kind(e: ast.expr) -> str | None:
        if isinstance(e, ast.Constant):
            return {bool: "bool", int: "int", float: "float"}.get(type(e.value))
        if isinstance(e, ast.Name):
            return known(e.id)
        if isinstance(e, ast.Subscript) and isinstance(e.value, ast.Name) and e.value.id in arrays:
            return {Type.F64_ARRAY: "float", Type.BOOL_ARRAY: "bool"}.get(arrays[e.value.id], "int")
        if isinstance(e, ast.UnaryOp):
            return "bool" if isinstance(e.op, ast.Not) else kind(e.operand)
        if isinstance(e, ast.BinOp):
            a, b = kind(e.left), kind(e.right)
            if a is None or b is None or "bool" in (a, b):
                return None
            return "float" if "float" in (a, b) or isinstance(e.op, ast.Div) else "int"
        if isinstance(e, ast.Compare):
            return "bool"
        return None

    for _ in range(3):
        for name, entries in out.items():
            fixed = []
            for line, k in entries:
                node = nodes.get(line)
                if k == "Unknown" and node is not None:
                    value = node.value
                    if isinstance(node, ast.AugAssign):
                        value = ast.BinOp(left=ast.Name(id=name), op=node.op, right=node.value)
                    k = kind(value) or k
                fixed.append((line, k))
            out[name] = fixed
    return out


def _lower_in_mode(sig, env, info, inferred, impure: bool) -> ir.Function:
    if info.aot:
        # no entry globals: a module constant is an `ir.Const` (`_Lowerer.name`), never an object read
        return _lower_with_bounds(sig, env, info, inferred, impure, {})
    fn = _lower_with_bounds(sig, env, info, inferred, impure, info.scalar_globals)
    if fn.entry_globals and not _closed(fn, env):
        # A global read once at entry is only the same as a read at each use if nothing between
        # can run user code: here something can, so the reads stay `Global`.
        fn = _lower_with_bounds(sig, env, info, inferred, impure, {})
    return fn


class _ObjRange(Exception):
    """A `for v in range(...)` whose bound is a CPython int object: `v` cannot be an I64 range
    index. Raised once per variable; the function is lowered again with `v` an object (a `ForObj`)."""

    def __init__(self, var: str) -> None:
        super().__init__(var)
        self.var = var


class _ObjInt(Exception):
    """A local of an impure function that would be an `INT` (SPEC N-13) is assigned an object (a call
    of an unknown callable, a global, `int(x)`): it stays an object. Raised once per variable; the
    function is lowered again with the variable an object."""

    def __init__(self, var: str) -> None:
        super().__init__(var)
        self.var = var


def _lower_with_bounds(sig, env, info, inferred, impure: bool,
                       candidates: dict[str, Type]) -> ir.Function:
    obj_ranges: frozenset[str] = frozenset()
    obj_ints: frozenset[str] = frozenset()
    while True:
        try:
            return _lower_rounds(sig, env, info, inferred, impure, candidates, obj_ranges, obj_ints)
        except _ObjRange as r:
            assert r.var not in obj_ranges, "an object range variable was asked for twice"
            obj_ranges |= {r.var}
        except _ObjInt as r:
            assert r.var not in obj_ints, "an object int variable was asked for twice"
            obj_ints |= {r.var}


def _lower_rounds(sig, env, info, inferred, impure: bool, candidates: dict[str, Type],
                  obj_ranges: frozenset[str], obj_ints: frozenset[str]) -> ir.Function:
    # Range-target intervals: least fixpoint by iteration, widened to TOP if it does not settle.
    # A local that keeps growing (a counter) is widened to the i64 limit from round 3 on, as the
    # verifier's own fixpoint does (verify._prove).
    bounds: dict[str, Interval] = {}
    for rnd in range(16):
        lowerer = _Lowerer(sig, env, info, inferred, impure, bounds, candidates, obj_ranges, obj_ints)
        try:
            fn = lowerer.run()
        except Skip as e:
            e.impure_seen = lowerer.impure      # type: ignore[attr-defined]
            raise
        joined = {**bounds}
        for var, iv in lowerer.found_bounds.items():
            new = _join(joined.get(var), iv)
            old = joined.get(var)
            if rnd >= 3 and var in lowerer.acc_vars and old is not None and new != old:
                new = (old[0] if new[0] >= old[0] else I64_MIN,
                       old[1] if new[1] <= old[1] else I64_MAX)
            joined[var] = new
        if joined == bounds:
            return fn
        bounds = joined
    widened = {var: TOP for var in bounds}
    return _Lowerer(sig, env, info, inferred, impure, widened, candidates, obj_ranges, obj_ints).run()


def _join(a: Interval, b: Interval) -> Interval:
    if a is None:
        return b
    if b is None:
        return a
    return (min(a[0], b[0]), max(a[1], b[1]))


@dataclass
class _Binding:
    line: int
    how: str  # "range" (a for-over-range target), "annotation" (no value), "assign", "for"


class _Lowerer:
    def __init__(self, sig: _Signature, env: dict[str, ir.Function], info: _ModuleInfo,
                 inferred: dict[str, list[tuple[int, str]]], impure: bool,
                 bounds: dict[str, Interval], candidates: dict[str, Type],
                 obj_ranges: frozenset[str] = frozenset(),
                 obj_ints: frozenset[str] = frozenset()) -> None:
        self.sig = sig
        self.obj_ranges = obj_ranges
        self.obj_ints = obj_ints
        self.candidates = candidates
        self.entry_used: dict[str, Type] = {}
        self.fn = sig.node
        self.env = env
        self.info = info
        self.inferred = inferred
        self.impure_mode = impure
        self.bounds = bounds
        self.found_bounds: dict[str, Interval] = {}

        self.params = {p.name: p for p in sig.params}
        self.arrays = {p.name: p.type for p in sig.params if isinstance(p, ir.ArrayParam)}
        self.numpy = {p.name for p in sig.params
                      if isinstance(p, ir.ArrayParam) and p.buffer == "numpy"}
        # #255 (d2), agent proposal, not confirmed: in impure mode a function with three or more list
        # parameters reads and stores them element by element (ir.direct_writer) and has no entry
        # global: a scalar module global is read at each use (`name`)
        self.direct_write = impure and sum(isinstance(p, ir.ArrayParam) and p.buffer is None
                                           for p in sig.params) > 2
        self.bindings: dict[str, list[_Binding]] = {}
        self.annotations: dict[str, list[tuple[int, str]]] = {}
        self._collect_bindings()
        # #673: `import math` first in the body, `math` bound nowhere else: the wrapper imports, the body uses the module
        self.local_math = not info.aot and sig.owner is None and _import_math_first(self.fn) \
            and "math" not in self.bindings and "math" not in self.params
        # Local arrays (ir.NewArray / CopyArray): name -> array type; also in `self.arrays`.
        self.local_arrays = self._find_local_arrays_aot() if info.aot else self._find_local_arrays()
        self.arrays.update(self.local_arrays)
        self.range_vars = {
            n for n, bs in self.bindings.items()
            if n not in self.params and any(b.how == "range" for b in bs)
            and all(b.how in ("range", "annotation") for b in bs) and n not in self.obj_ranges
        }
        # Locals bound by a loop over an object (`for t in obj`, an object range): always objects.
        self.iter_vars = {n for n, bs in self.bindings.items() if any(b.how == "for" for b in bs)}
        # ... but not a name only ever bound by `for v in xs` over a native list (for_list binds its element)
        over_lists: dict[str, Type | None] = {}
        for st in rebinding._own_statements(self.fn):
            if isinstance(st, ast.For) and not _is_range_call(st.iter):
                elem = _array_elem(self.arrays[st.iter.id]) if isinstance(st.iter, ast.Name) \
                    and st.iter.id in self.arrays and isinstance(st.target, ast.Name) else None
                per = self.zip_enumerate_elems(st) if not self.info.aot else None   # #682
                for n in ast.walk(st.target):
                    if isinstance(n, ast.Name):
                        e = per.get(n.id) if per is not None else elem
                        over_lists[n.id] = e if over_lists.get(n.id, e) == e else None
        # (name -> the element type every loop that binds it binds)
        self.list_loop_vars = {n: t for n, t in over_lists.items() if t is not None}
        self.iter_vars -= set(self.list_loop_vars)
        # #667: extension mode, a list local made only by `[]` (or bound from another such name): a real list object,
        # as the loops comprehensions.py writes build it with `.append`; its operations are the object's own
        self.obj_lists = set() if info.aot else self._find_obj_lists()
        self.split_lists, self.split_items = (set(), set()) if info.aot else self._find_splits()    # #670
        self.iter_vars |= self.obj_ranges
        # Locals only ever assigned by plain `=` / `+=` statements (never a loop target): their
        # interval is the join of what is assigned to them (found_bounds, widened across rounds).
        self.acc_vars = {
            n for n, bs in self.bindings.items()
            if n not in self.params and n not in self.local_arrays
            and any(b.how == "assign" for b in bs)
            and all(b.how in ("assign", "annotation") for b in bs)
        }
        # Guard facts at this point (verify.py "Local variables and guards"): local -> interval.
        self.refined: dict[str, tuple[int, int]] = {}
        self.not_none: set[str] = set()     # AOT mode, tier S2a: the STR_OPT locals proved not None here
        self.dead = 0   # >0: in code whose guard read a local with no interval yet in this round
        self.all_names = {n.id for n in ast.walk(self.fn) if isinstance(n, ast.Name)} \
            | set(self.params)

        self.types: dict[str, Type] = {}
        self.list_cls: dict[str, str] = {}      # AOT mode, tier S2a: the element class of an OBJ_LIST local
        self.loop_cls: dict[str, str] = {}      # ... and of the variable of a loop over one
        self.temp_cls: dict[str, str] = {}      # #443: ... and of a hidden temporary that holds an instance
        self.dict_locals: dict[str, ir.DictKinds] = {}     # AOT mode, tier S2b: the kinds of every DICT local
        self.view_locals: dict[str, str] = {p.name: p.view for p in sig.params   # ... and the view ("keys", ...)
                                            if isinstance(p, ir.Param) and p.view}  # of a DICT local that is one
        self.dict_want: ir.DictKinds | None = None         # ... and what a dict display being lowered must hold
        self.view_call_ok = False   # ... a call of a function returning a view is lowered as the view's dict
        self.temps: dict[str, Type] = {}
        for hidden, kind in (getattr(self.fn, "tp_hidden", None) or {}).items():    # tier S3b: what `except ... as e` binds
            self.temps[hidden] = Type.STR if kind == "str" else Type.I64
        self.handler_vars: list[str | None] = []    # tier S3b: the name each enclosing `except` handler binds
        self.pre: list[ir.Stmt] = []
        self.hoist_ok = True
        self.impure = False      # an effect outside the locals
        self.deopts = False      # a node that can deopt
        self.stored: set[str] = set()
        self.current: ast.stmt | None = None   # the statement being lowered (for messages)
        self._numbers: dict[int, int] | None = None   # id(source statement) -> its number (`block`)
        self._new_locals: dict[str, str] | None = None

    # --- entry ---

    def run(self) -> ir.Function:
        refusal = getattr(self.fn, "tp_refusal", None)
        if refusal is not None:                         # tier S3b: a use of the exception a handler binds that is not compiled
            raise Skip(*refusal)
        body = self.block(self.fn.body)
        if self.sig.returns != Type.NONE and _falls_through(body):
            last = self.fn.body[-1]
            raise Skip(getattr(last, "end_lineno", None) or last.lineno,
                       f"can reach the end without returning a {TYPE_NAME[self.sig.returns]} "
                       "(CPython would return None)")
        locals_ = {}
        for name in self.bindings:
            if name not in self.params:
                locals_[name] = self.local_type(name, self.bindings[name][0].line)
        locals_.update(self.temps)
        if self.numpy:
            try:
                body, flags, deopts = taint.apply(
                    body, self.numpy, not self.impure,
                    frozenset(p.name for p in self.sig.params if isinstance(p, ir.Param)),
                    frozenset(locals_) | frozenset(p.name for p in self.sig.params))
            except taint.Refuse as why:
                raise Skip(self.fn.lineno, str(why)) from None
            locals_.update(flags)
            self.deopts = self.deopts or deopts
        params = tuple(
            ir.ArrayParam(p.name, p.type, p.name in self.stored, p.buffer)
            if isinstance(p, ir.ArrayParam)
            else p for p in self.sig.params
        )
        pure = not self.impure
        assert pure or not self.deopts or not self.impure_mode, \
            "impure mode emitted a deopting node"
        if self.local_math and not pure:
            raise Skip(self.fn.body[0].lineno, "`import math` inside a function is compiled only when the function has "
                                               "no effect (when the import is not the math module, the rest of the call "
                                               "runs interpreted); put `import math` at the top of the module")
        if self.local_math and self.entry_used:
            raise Skip(self.fn.body[0].lineno, "`import math` inside a function is not compiled with a read of a module "
                                               f"global (`{next(iter(self.entry_used))}`); put `import math` at the top of "
                                               "the module")
        if self.local_math and any(isinstance(p, ir.ArrayParam) for p in self.sig.params):
            raise Skip(self.fn.body[0].lineno, "`import math` inside a function is not compiled with a list or buffer "
                                               "parameter; put `import math` at the top of the module")
        n_lists = sum(isinstance(p, ir.ArrayParam) and p.buffer is None for p in params)
        if n_lists > 2 and not self.info.aot:       # (AOT mode: a list is the caller's own array, never copied)
            # Free-threaded CPython (#159): copying lists in needs them locked from copy-in to
            # write-back, and CPython offers one- and two-object critical sections only (a nested
            # third could suspend the others). So three or more are read element by element (#255,
            # ir.direct_lists). A pure function deopts on an element of another type (d1). One with
            # an effect (ir.direct_writer, d2) stores element by element too and leaves through
            # statement exits; lowered in impure mode it reads globals at their use (`name`), so it
            # has no entry global. (A pure-mode lowering with an effect is discarded by
            # `_lower_function`, which lowers the function again in impure mode.)
            if pure and self.entry_used:
                raise Skip(self.fn.lineno, f"more than two list parameters ({n_lists}) and a module global "
                                           "read: the lists are read element by element, so the global "
                                           "cannot be read once at entry (#255)")
            if pure:
                self.deopts = True
        local_classes: dict[str, tuple[str, bool]] = {}
        if self.info.aot:
            for name, ltype in locals_.items():
                if ltype == Type.OBJ:
                    cls, _ = self.cls_of_name(name)
                    if cls is not None:
                        kinds = list(self.annotations.get(name, []))
                        if name not in self.annotations:
                            kinds += self.inferred.get(name, [])
                        opt = False
                        for _, k in kinds:
                            c = _class_of(k, self.info.classes)
                            if c is not None and c[1]:
                                opt = True
                        local_classes[name] = (cls, opt)
        fn = ir.Function(
            name=self.sig.qname, params=params, returns=self.sig.returns, locals=locals_, body=body,
            pure=pure, may_deopt=self.deopts, source_line=self.fn.lineno,
            entry_globals=tuple(ir.Param(n, t) for n, t in self.entry_used.items()),
            owner=self.sig.owner, return_cls=self.sig.return_cls, tuple_cls=self.sig.tuple_cls,
            return_optional=self.sig.return_optional, local_classes=local_classes,
            list_classes={n: c for n, c in self.list_cls.items() if n in locals_},
            dict_kinds={**{n: k for n, k in self.dict_locals.items() if n in locals_},
                        **{p.name: p.kinds for p in params
                           if isinstance(p, ir.Param) and p.type in (Type.DICT, Type.DICT_LIST)}},
            return_kinds=self.sig.return_kinds, return_view=self.sig.return_view,
            imports_math=self.local_math,
            import_resume=resume.import_math_resume(self.fn, self.sig.qname) if self.local_math else None)
        if self.info.aot:
            return fn       # nothing is redone in an interpreter, so there is no continuation to write
        # SPEC N-8 (#152): a snapshot holder gets a Python continuation per loop (OSR-style exit).
        return dataclasses.replace(fn, resumes=resume.resumes_for(self.fn, fn))

    # --- names and types ---

    def _collect_bindings(self) -> None:
        def add(name: str, line: int, how: str) -> None:
            self.bindings.setdefault(name, []).append(_Binding(line, how))

        for stmt in rebinding._own_statements(self.fn):
            if stmt is self.fn:
                continue
            if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                add(stmt.target.id, stmt.lineno, "assign" if stmt.value is not None else "annotation")
                self.annotations.setdefault(stmt.target.id, []).append(
                    (stmt.lineno, _annotation_kind(stmt.annotation)))
            elif isinstance(stmt, (ast.For, ast.AsyncFor)):
                how = "range" if _is_range_call(stmt.iter) else "for"
                for n in ast.walk(stmt.target):
                    if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                        add(n.id, stmt.lineno, how)
            else:
                for target in _binding_targets(stmt):
                    for n in ast.walk(target):
                        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                            add(n.id, stmt.lineno, "assign")

    def _find_obj_lists(self) -> set[str]:
        """Names every binding of which is `[]` (with or without an annotation) or another such name."""
        values: dict[str, list[ast.expr | None]] = {}
        for stmt in rebinding._own_statements(self.fn):
            if stmt is self.fn:
                continue
            if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                values.setdefault(stmt.target.id, []).append(stmt.value if stmt.value is not None else ast.List(elts=[]))
            elif isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                values.setdefault(stmt.targets[0].id, []).append(stmt.value)
            else:
                for target in _binding_targets(stmt):
                    for n in ast.walk(target):
                        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                            values.setdefault(n.id, []).append(None)
        found = {n for n, vs in values.items() if n not in self.params and n not in self.local_arrays}
        changed = True
        while changed:
            changed = False
            for n in list(found):
                ok = all((isinstance(v, ast.List) and not v.elts) or (isinstance(v, ast.Name) and v.id in found)
                         for v in values[n])
                if not ok:
                    found.discard(n)
                    changed = True
        return found

    def _find_local_arrays(self) -> dict[str, Type]:
        """Locals created by `list(range(n))`, `[v] * n` or `src[:]` (src an array). Every binding
        of such a name must be one of those creations: a local array is never rebound to anything
        else, so it has one element type for its whole life."""
        creations: dict[str, list[tuple[ast.stmt, str, ast.expr]]] = {}
        for stmt in rebinding._own_statements(self.fn):
            if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 \
                    and isinstance(stmt.targets[0], ast.Name):
                name, value = stmt.targets[0].id, stmt.value
            elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) \
                    and stmt.value is not None:
                name, value = stmt.target.id, stmt.value
            else:
                continue
            kind = _creation_kind(value)
            if kind is not None and name not in self.params:
                creations.setdefault(name, []).append((stmt, kind, value))
        buffers = {p.name for p in self.sig.params if isinstance(p, ir.ArrayParam) and p.buffer}
        for cs in creations.values():
            for stmt, kind, value in cs:
                if kind == "copy" and value.value.id in buffers:  # type: ignore[attr-defined]
                    raise Skip(stmt.lineno, f"`{_src(value)}` slices buffer parameter "
                                            f"`{value.value.id}`: a buffer array is never copied "  # type: ignore[attr-defined]
                                            "(`[:]` would be a native copy of a list)")
        known = set(self.arrays) | {n for n, cs in creations.items()
                                    if any(k != "copy" for _, k, _ in cs)}
        while True:
            more = {n for n, cs in creations.items() if n not in known and any(
                k == "copy" and v.value.id in known for _, k, v in cs)}  # type: ignore[attr-defined]
            if not more:
                break
            known |= more
        found: dict[str, Type] = {}
        for name, cs in creations.items():
            if name not in known:
                continue
            cs = [c for c in cs if c[1] != "copy" or c[2].value.id in known]  # type: ignore[attr-defined]
            lines = {c[0].lineno for c in cs}
            other = [b for b in self.bindings[name] if b.how != "annotation" and b.line not in lines]
            if other:
                raise Skip(other[0].line, f"local `{name}` is a native array (created at line "
                                          f"{cs[0][0].lineno}) but is also bound by something "
                                          "that does not create an array")
            found[name] = self._array_type(name, cs, found)
        return found

    def _find_local_arrays_aot(self) -> dict[str, Type]:
        """AOT mode: a local is a native list (an F64_ARRAY / I64_ARRAY) when it is annotated, or inferred
        by Pyrefly from every one of its bindings, as `list[float]` / `list[int]`. What each binding makes
        of it is decided where the assignment is lowered (`aot_list_assign`): a list display, `[v] * n`,
        `list(range(n))`, `a[:]`, another list name or a call of a program function that returns a list."""
        found: dict[str, Type] = {}
        for name in self.bindings:
            if name in self.params:
                continue
            kinds: list[tuple[int, str]] = list(self.annotations.get(name, []))
            if name not in self.annotations:
                kinds += self.inferred.get(name, [])
            if not any(k.startswith("list") for _, k in kinds):
                continue
            if all(_obj_list_class(k, self.info.classes) is not None for _, k in kinds):
                continue        # tier S2a: a list of class instances is an OBJ_LIST value, not a native array
            if self.info.aot and all(_dict_list_kinds(k) is not None for _, k in kinds):
                continue        # tier S2b: a list of dicts is a DICT_LIST value
            if self.info.aot and all(_aot_kind(k) in LIST_LIST_KINDS for _, k in kinds):
                continue        # tier S2c: a list of lists of int is a LIST_LIST value
            if all((_aot_kind(k) if self.info.aot else k) == "list[str]" for _, k in kinds):
                continue        # tier S1b: a list of str is a STR_LIST value, not a native array
            if self.info.aot and all(_aot_kind(k) == "list[str | None]" for _, k in kinds):
                continue        # tier S2a: a list of `str | None` is a STR_OPT_LIST value
            if self.info.aot and all(_aot_kind(k) == "list[bytes]" for _, k in kinds):
                continue        # #443 S2: a list of bytes is a BYTES_LIST value
            distinct = sorted({k for _, k in kinds})
            if len(distinct) > 1:
                where = next(line for line, k in kinds if k != kinds[0][1])
                raise Skip(where, f"local `{name}` is given values of types "
                                  + " and ".join(f"`{k}`" for k in distinct))
            arrays = AOT_ARRAY_KIND if self.info.aot else ARRAY_KIND
            if distinct[0] not in arrays:
                raise Skip(kinds[0][0], f"local `{name}: {distinct[0]}`: a native list holds only floats or only "
                                        "ints (`list[float]` or `list[int]`)")
            found[name] = arrays[distinct[0]]
        return found

    def _array_type(self, name: str, cs, found: dict[str, Type]) -> Type:
        line = cs[0][0].lineno
        kinds: list[tuple[int, str]] = list(self.annotations.get(name, []))
        if name not in self.annotations:
            kinds += self.inferred.get(name, [])
        distinct = sorted({k for _, k in kinds})
        if len(distinct) > 1:
            raise Skip(line, f"local `{name}` is given values of types "
                             + " and ".join(f"`{k}`" for k in distinct))
        if distinct:
            arrays = AOT_ARRAY_KIND if self.info.aot else ARRAY_KIND
            if distinct[0] not in arrays:
                raise Skip(line, f"local `{name}: {distinct[0]}`: a native array's element type "
                                 "must be exactly int or float")
            return arrays[distinct[0]]
        for _, kind, value in cs:  # unknown to Pyrefly: a copy takes its source's type
            if kind == "copy":
                src = value.value.id
                if src in self.arrays:
                    return self.arrays[src]
                if src in found:
                    return found[src]
        raise Skip(line, f"no type is known for local `{name}`")

    def math_module(self) -> bool:
        """`math` names the math module here: the module's one `import math`, or the function's own (#673)."""
        return self.local_math or (self.info.stdlib_math and not self.is_local("math"))

    def is_local(self, name: str) -> bool:
        return name in self.params or name in self.bindings or name in self.temps

    def local_type(self, name: str, line: int) -> Type:
        if name in self.temps:
            return self.temps[name]
        if name in self.params:
            return self.params[name].type
        if name in self.local_arrays:
            return self.local_arrays[name]
        if name in self.types:
            return self.types[name]
        kinds: list[tuple[int, str]] = list(self.annotations.get(name, []))
        kinds += [(b.line, "int") for b in self.bindings.get(name, []) if b.how == "range"]
        if name not in self.annotations:
            kinds += self.inferred.get(name, [])
        if self.info.aot:
            # Pyrefly spells a result it only partly resolves `int | Unknown` (`sys.stdout.write`, typeshed's
            # TextIO). The known part is the type: the lowered value is typed exactly, and `coerce` refuses a
            # value of another type, so nothing unchecked comes in.
            kinds = [(line, k[:-len(" | Unknown")] if k.endswith(" | Unknown") else k) for line, k in kinds]
            # (a str built from literals is spelled `LiteralString`: a str)
            kinds = [(line, _aot_kind(k)) for line, k in kinds]
        distinct = sorted({k for _, k in kinds})
        if not distinct and name in self.iter_vars:
            self.types[name] = Type.OBJ   # what a loop over an object binds: an object
            return Type.OBJ
        if not distinct and name in self.list_loop_vars:
            self.types[name] = self.list_loop_vars[name]    # what a loop over a native list binds: its element
            return self.types[name]
        if not distinct:
            raise Skip(self.bindings[name][0].line, f"no type is known for local `{name}`")
        if len(distinct) > 1:
            where = next(line for line, k in kinds if k != kinds[0][1])
            raise Skip(where, f"local `{name}` is given values of types "
                              + " and ".join(f"`{k}`" for k in distinct))
        kind = distinct[0]
        if name in getattr(self, "obj_lists", ()):
            self.types[name] = Type.OBJ         # #667: a list object (see `obj_lists`)
            return Type.OBJ
        lv = getattr(self, "list_loop_vars", {}).get(name)
        if lv is not None and kind == {Type.I64: "int", Type.F64: "float", Type.BOOL: "bool"}.get(lv):
            self.types[name] = lv               # #667: what a loop over a native list binds is its element
            return lv
        if kind in ARRAY_KIND or kind.startswith(("list[float]", "list[int]")):
            raise Skip(kinds[0][0], f"local `{name}: {kind}`: a list local is a native array only "
                                    "when created by `list(range(n))`, `[v] * n` or `src[:]`")
        if kind == "int":
            if not self.impure_mode or name in self.range_vars:
                t = Type.I64
            elif name in self.iter_vars or name in self.obj_ints:
                t = Type.OBJ        # a loop over an object binds objects; an int fed from an object stays one
            else:
                t = Type.INT        # SPEC N-13: native, promoted in place on overflow
        elif self.info.aot and (lc := _obj_list_class(kind, self.info.classes)) is not None:
            t = Type.OBJ_LIST                       # tier S2a: list[C]
            self.list_cls[name] = lc
        elif self.info.aot and (dk := _dict_or_set_kinds(kind)) is not None:
            t = Type.DICT                           # tier S2b: dict[K, V], set[T]
            self.dict_locals[name] = dk
        elif self.info.aot and (dk := _dict_list_kinds(kind)) is not None:
            t = Type.DICT_LIST                      # tier S2b: list[dict[K, V]]
            self.dict_locals[name] = dk
        elif self.info.aot and _aot_kind(kind) in LIST_LIST_KINDS:
            t = LIST_LIST_KINDS[_aot_kind(kind)]    # tier S2c: list[list[T]]
        elif self.info.aot and (vk := _view_kinds(kind)) is not None:
            t = Type.DICT                           # tier S2b: a view bound to a name holds its dict
            self.view_locals[name], self.dict_locals[name] = vk
        elif self.info.aot and kind.startswith(("dict[", "Dict[", "typing.Dict[")):
            raise Skip(kinds[0][0], f"local `{name}: {kind}`: the type `{kind}` is outside the AOT mode (dict[K, V] of "
                                    "int, str or bool keys and int, float, bool, str or `str | None` values)")
        elif self.info.aot:
            t = AOT_KIND.get(kind, Type.OBJ)        # tier S1: `str` is STR
        else:
            t = SCALAR_KIND.get(kind, Type.OBJ)
        if name in self.iter_vars and t != Type.OBJ and not (self.info.aot and t in (Type.STR, Type.DICT, Type.I64,
                                                                                    Type.BOOL, Type.F64)):
            # (AOT mode: `for ch in s` over a str binds a STR, `ForStr`; a loop over a list of dicts binds a DICT; a
            # loop over a dict with tuple keys binds the key's elements, typed by the tuple pass; tier S2c: a
            # comprehension's hidden variable over a list[float] is typed F64 at its probe; each loop form checks the
            # type of what it binds)
            raise Skip(self.bindings[name][0].line, f"loop variable `{name}` is bound by a loop over "
                                                    f"an object but is a native {TYPE_NAME[t]}")
        self.types[name] = t
        return t

    def temp(self, value: ir.Expr) -> ir.Local:
        n = len(self.temps)
        while f"_tp{n}" in self.all_names or f"_tp{n}" in self.temps:
            n += 1
        name = f"_tp{n}"
        self.temps[name] = value.type
        if value.type is Type.DICT:
            self.dict_locals[name] = self.kinds_of(value, self.current)      # tier S2b
        elif value.type is Type.DICT_LIST:
            self.dict_locals[name] = self.list_kinds_of(value, self.current)
        elif value.type is Type.OBJ and self.info.aot and (cls := self.cls_of_expr(value)) is not None:
            self.temp_cls[name] = cls           # #443: `xs[i] = C(...)`, `d[k] = C(...)`: the temporary is a C
        self.pre.append(ir.Assign(name, value))
        return ir.Local(value.type, name)

    # --- statements ---

    def block(self, stmts: Iterable[ast.stmt]) -> tuple[ir.Stmt, ...]:
        """The IR of `stmts`. Every IR statement carries the number of the source statement it was
        lowered from (`ir.Stmt.stmt`, `resume.statements` order), its temporaries included (#390
        item 5: the statement exit of a function holding lists re-executes that statement)."""
        if self._numbers is None:
            self._numbers = resume.stmt_numbers(self.fn)
        out: list[ir.Stmt] = []
        for s in stmts:
            k = self._numbers.get(id(s))
            out += [_at(x, k) for x in self.stmt(s)]
        return tuple(out)

    def start(self) -> None:
        self.pre = []
        self.hoist_ok = True

    def take(self) -> list[ir.Stmt]:
        pre, self.pre = self.pre, []
        return pre

    def stmt(self, node: ast.stmt) -> list[ir.Stmt]:
        self.start()
        self.current = node
        line = node.lineno
        if self.info.aot and isinstance(node, ast.Expr) and isinstance(node.value, ast.Call) \
                and isinstance(node.value.func, ast.Attribute) and self.row_of(node.value.func.value) is not None:
            # tier S2c: `m[i].append(v)` (any method of a row as a statement): the row held in a hidden name first
            row = self.held_row(node.value.func.value)          # type: ignore[arg-type]
            pre = self.take()
            f = node.value.func
            call = ast.copy_location(ast.Call(func=ast.copy_location(ast.Attribute(
                value=ast.copy_location(ast.Name(id=row, ctx=ast.Load()), f.value), attr=f.attr, ctx=f.ctx), f),
                args=node.value.args, keywords=node.value.keywords), node.value)
            return pre + self.stmt(ast.copy_location(ast.Expr(value=call), node))
        if isinstance(node, ast.Pass):
            return []
        if self.local_math and node is self.fn.body[0]:
            return []       # #673: `import math`, run by the wrapper (ir.Function.imports_math)
        if isinstance(node, ast.Break):
            return [ir.Break()]
        if isinstance(node, ast.Continue):
            return [ir.Continue()]
        if isinstance(node, ast.Raise) and getattr(node, "tp_builtin_raise", None) is not None:
            kind, message = node.tp_builtin_raise                           # type: ignore[attr-defined]
            return [ir.Raise(kind, message)]   # tier S2c: the error a builtin raises, made by a rewrite of the AST
        if self.info.aot and isinstance(node, ast.Raise):
            return self.aot_raise(node)                                 # tier S3a: the program's own `raise`
        if self.info.aot and isinstance(node, ast.Try):
            return self.aot_try(node)                                   # tier S3b: try / except / else
        if isinstance(node, ast.Expr):
            if isinstance(node.value, ast.Constant):
                return []  # a docstring or a bare literal: no effect
            v = node.value
            if not self.info.aot and isinstance(v, ast.Call) and isinstance(v.func, ast.Attribute) \
                    and v.func.attr == "append" and isinstance(v.func.value, ast.Name) \
                    and v.func.value.id in self.obj_lists and len(v.args) == 1 and not v.keywords \
                    and not isinstance(v.args[0], ast.Starred):
                value = self.boxed(self.value(v.args[0]), v.args[0])     # #667: PyList_Append on a list made here
                self.impure = True
                return self.take() + [ir.ObjListAppend(ir.Local(Type.OBJ, v.func.value.id), value)]
            if self.info.aot and _is_print_call(node.value) and self.builtin("print"):
                return self.print_stmt(node.value)
            if self.info.aot and isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Name) \
                    and node.value.func.id == aotexc.SETARGS:
                return self.aot_setargs(node.value)                     # tier S3d: BaseException.__init__(self, *args)
            if self.info.aot and isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Name) \
                    and node.value.func.id in tuples.LOCK_MARKERS:
                return self.tuple_lock_stmt(node.value)                 # tier T1c: the marker tuples.py wrote
            if self.info.aot and isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Name) \
                    and node.value.func.id == comprehensions.KEYSORT:
                return self.keyed_sort_stmt(node.value)                 # tier S2c: the marker comprehensions.py wrote
            if self.info.aot and isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Attribute) \
                    and node.value.func.attr == "sort" and isinstance(node.value.func.value, ast.Name) \
                    and self.is_list_name(node.value.func.value.id):
                return self.list_sort_stmt(node.value)                  # tier S2c
            if self.info.aot and isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Attribute) \
                    and isinstance(node.value.func.value, ast.Name) and not node.value.keywords \
                    and not any(isinstance(a, ast.Starred) for a in node.value.args):
                mod = node.value.func.value.id
                attr = node.value.func.attr
                if mod == "sys" and attr == "exit" and self.info.aot_sys and not self.is_local("sys"):
                    return self.aot_sys_exit(node.value)
                if mod == "time" and attr == "sleep" and self.info.aot_time and not self.is_local("time"):
                    return self.aot_time_sleep(node.value)
                if attr in SET_STMT_METHODS and ir.is_set(self.node_dict_kinds(node.value.func.value)):
                    return self.set_method_stmt(node.value, self.node_dict_kinds(node.value.func.value))
                if attr in ("update", "clear", "popitem") and self.is_dict_name(node.value.func.value):
                    return self.dict_method_stmt(node.value)             # tier S2b
                if self.is_list_name(mod) and attr in LIST_STMT_METHODS:
                    return self.list_method_stmt(node.value)             # tier S2a
            if self.info.aot and isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Attribute) \
                    and node.value.func.attr in SET_STMT_METHODS \
                    and ir.is_set(self.node_dict_kinds(node.value.func.value)):
                return self.set_method_stmt(node.value, self.node_dict_kinds(node.value.func.value))  # `self.s.add(x)`
            if self.info.aot and isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Attribute) \
                    and node.value.func.attr in ("update", "clear", "popitem") \
                    and self.node_dict_kinds(node.value.func.value) is not None:
                return self.dict_method_stmt(node.value)                 # tier S2b: `self.d.update(e)`, `d[k].clear()`
            if self.info.aot and isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Attribute) \
                    and node.value.func.attr in LIST_STMT_METHODS:
                held = self.field_list_receiver(node.value)
                if held is not None:
                    return self.list_method_stmt(held)                   # tier S2a: `self.items.append(x)`
            value = self.sub(node.value)
            return self.take() + [ir.ExprStmt(value)]
        if isinstance(node, ast.Assign):
            if len(node.targets) != 1:
                raise Skip(line, "chained assignment `a = b = ...` is not supported")
            return self.assign(node.targets[0], node.value, node)
        if isinstance(node, ast.AnnAssign):
            if not isinstance(node.target, ast.Name):
                raise Skip(line, f"annotated assignment to `{_src(node.target)}` is not supported")
            if node.value is None:
                return []
            return self.assign(node.target, node.value, node)
        if isinstance(node, ast.AugAssign):
            return self.aug_assign(node)
        if isinstance(node, ast.Delete) and self.info.aot:
            return self.list_delete(node)                                  # tier S2a
        if isinstance(node, ast.If):
            cond = self.condition(node.test)
            pre = self.take()
            entry = self.refined
            nn_entry = set(self.not_none)
            self.refined, dead = self.narrowed(cond, True, entry)
            self.dead += dead
            self.not_none = nn_entry | _none_facts(cond, True)
            then = self.block(node.body)
            self.dead -= dead
            then_refined, then_nn = self.refined, self.not_none
            self.refined, dead = self.narrowed(cond, False, entry)
            self.dead += dead
            self.not_none = nn_entry | _none_facts(cond, False)
            orelse = self.block(node.orelse)
            self.dead -= dead
            else_refined, else_nn = self.refined, self.not_none
            then_ends, else_ends = _diverges(then), _diverges(orelse)
            self.not_none = (nn_entry if then_ends and else_ends else else_nn if then_ends
                             else then_nn if else_ends else then_nn & else_nn)
            if then_ends and else_ends:
                self.refined = entry
            elif then_ends:
                self.refined = else_refined
            elif else_ends:
                self.refined = then_refined
            else:
                self.refined = {k: (min(v[0], else_refined[k][0]), max(v[1], else_refined[k][1]))
                                for k, v in then_refined.items() if k in else_refined}
            return pre + [ir.If(cond, then, orelse)]
        if isinstance(node, ast.While):
            if node.orelse:
                raise Skip(line, "`while ... else` is not supported")
            killed = _stored_names(node.body)
            head = {k: v for k, v in self.refined.items() if k not in killed}
            self.refined = head
            nn_head = self.not_none - killed
            self.not_none = set(nn_head)
            cond = self.condition(node.test)
            pre = self.take()
            self.refined, dead = self.narrowed(cond, True, head)
            self.dead += dead
            self.not_none = nn_head | _none_facts(cond, True)
            body = self.block(node.body)
            self.dead -= dead
            self.refined = dict(head)
            self.not_none = set(nn_head)
            if not pre:
                return [ir.While(cond, body)]
            # The condition needs statements (a chain's temporary): run them on every iteration.
            exit_ = ir.If(cond, (), (ir.Break(),))  # cond stays directly a condition
            return [ir.While(ir.Const(Type.BOOL, True), (*pre, exit_, *body))]
        if isinstance(node, ast.For):
            # tier S2a: a name the loop assigns is not known to be not None at the head of any iteration, nor after
            killed = _stored_names(node.body) | {n.id for n in ast.walk(node.target) if isinstance(n, ast.Name)}
            self.not_none -= killed
            out = self.for_range(node)
            self.not_none -= killed
            return out
        if isinstance(node, ast.Return):
            return self.return_(node)
        raise _unsupported(node)

    def inst_cls(self, node: ast.expr) -> str | None:
        """AOT mode: the compiled class of the instance `node` evaluates to, or None."""
        if not self.info.aot or not self.info.classes:
            return None
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _SCALAR_BUILTINS \
                and self.builtin(node.func.id):
            return None                                     # (not lowered to find out: `str(str(str(x)))`)
        if isinstance(node, ast.Name):
            return self.cls_of_name(node.id)[0] if self.is_local(node.id) and self.local_type(node.id, 0) is Type.OBJ \
                else None
        return self.obj_node_cls(node)

    def inst_method(self, cls: str, name: str, node: ast.expr) -> str:
        """The method that `str` or `repr` (`name`) of a `cls` runs: `__str__`, else `__repr__`."""
        for m in (("__str__", "__repr__") if name == "str" else ("__repr__",)):
            if f"{cls}.{m}" in self.env:
                return m
        raise Skip(node.lineno, f"`{_src(node)}` is a `{cls}`, which has no `__repr__`"
                                f"{' and no `__str__`' if name == 'str' else ''}: CPython shows its address "
                                f"(`<__main__.{cls} object at 0x...>`), which no two runs share. Fix: write "
                                f"`def __repr__(self) -> str:` in `{cls}` (aot/repr)")

    def inst_text(self, node: ast.expr, name: str) -> ir.Expr | None:
        """`str(node)` or `repr(node)` (`name`) of an instance of the program's class, or of a list[C] name, as the call
        CPython makes (#443); None for anything else."""
        if self.info.aot and isinstance(node, ast.Name) and self.is_list_name(node.id) \
                and self.list_type(node.id) is Type.OBJ_LIST and (item := self.obj_list_cls(node.id)) is not None:
            self.inst_method(item, "repr", node)
            if self.held_in_field(item):
                raise Skip(node.lineno, f"the repr of `{_src(node)}`: a class of the program holds a list[{item}], so the "
                                        "list could hold itself, which CPython shows as `[...]` and an AOT program "
                                        "cannot yet (aot/repr)")
            return self.eq_call(REPR_HELPER, item, [node], node)
        cls = self.inst_cls(node)
        if cls is None:
            return None
        func = ast.Attribute(node, self.inst_method(cls, name, node), ast.Load())
        call = ast.Call(func, args=[], keywords=[])
        for n in (func, call):
            ast.copy_location(n, node)
        return self.value(call)

    def held_in_field(self, cls: str) -> bool:
        return any(f.type is Type.OBJ_LIST and f.cls == cls for c in self.info.classes.values() for f in c.field_decls)

    def inst_eq(self, node: ast.Compare) -> ir.Expr | None:
        """`p == q` and `p != q` of two instances of one class (#443): `p.__eq__(q)` (and `not` of it), or the identity for
        a class without one. None for anything else."""
        left, right = node.left, node.comparators[0]
        cls = self.inst_cls(left)
        if cls is None or self.inst_cls(right) != cls:
            return None
        if f"{cls}.__eq__" not in self.env:
            op: ast.cmpop = ast.Is() if isinstance(node.ops[0], ast.Eq) else ast.IsNot()
            return self.value(ast.copy_location(ast.Compare(left, [op], [right]), node))
        if not dunders.written(node):
            raise Skip(node.lineno, f"`{_src(node)}`: the items of a tuple are compared by identity before `{cls}.__eq__` in "
                                    "CPython, which an AOT program does not do: compare the instances themselves (aot/eq)")
        func = ast.copy_location(ast.Attribute(left, "__eq__", ast.Load()), left)
        same = self.value(ast.copy_location(ast.Call(func, args=[right], keywords=[]), node))
        return same if isinstance(node.ops[0], ast.Eq) else ir.UnaryOp(Type.BOOL, ir.UnaryOpKind.NOT, same)

    def print_instances(self, call: ast.Call) -> list[ir.Stmt] | None:
        """`print` with an instance of the program's class among several arguments (#443). CPython evaluates every
        argument, then makes and writes the text of each in turn, so a `__str__` that prints or raises does so after the
        arguments before it are written: the arguments are held, and each is a print of its own. None: no such print."""
        if any(isinstance(a, ast.Starred) for a in call.args) \
                or len(call.args) + sum(not isinstance(k.value, ast.Constant) for k in call.keywords) < 2 \
                or not any(self.inst_cls(a) is not None or self.lists_instances(a) for a in call.args):
            return None
        given = {k.arg: k.value for k in call.keywords}
        if len(given) != len(call.keywords) or not set(given) <= {"sep", "end"}:
            return None                                     # (refused by the plain way)
        held: dict[int, ast.expr] = {}
        for a in [*call.args, *given.values()]:
            if isinstance(a, (ast.Name, ast.Constant)):
                held[id(a)] = a                             # (a local, which no method can rebind)
                if isinstance(a, ast.Name) and self.inst_cls(a) is None and not self.lists_instances(a) \
                        and self.is_local(a.id) and self.local_type(a.id, 0) not in (*ir.SCALARS, Type.STR, Type.STR_OPT):
                    raise Skip(a.lineno, f"print of `{_src(a)}` beside an instance: a `__str__` could change it before it is "
                                         "written; print them with a print of their own")
                continue
            v = self.aot_fstring(a) if isinstance(a, ast.JoinedStr) else self.value(a)
            if v.type is Type.OBJ and isinstance(v, ir.FString):
                v = self.aot_fstring(a, value=True)         # type: ignore[arg-type]
            if v.type not in (*ir.SCALARS, Type.STR, Type.STR_OPT) and self.cls_of_expr(v) is None:
                raise Skip(a.lineno, f"print of `{_src(a)}` ({TYPE_NAME.get(v.type, v.type.value)}) beside an instance is not "
                                     "in the AOT mode: print them with a print of their own")
            held[id(a)] = ast.copy_location(ast.Name(self.temp(v).name, ast.Load()), a)
        out = self.take()
        sep = held[id(given["sep"])] if "sep" in given else ast.Constant(None)
        end = held[id(given["end"])] if "end" in given else ast.Constant(None)
        for k, a in enumerate(call.args):
            one = ast.Call(call.func, args=[held[id(a)]], keywords=[ast.keyword("end", ast.Constant(""))])
            out += self.print_stmt(ast.fix_missing_locations(ast.copy_location(one, a)))
            last = k == len(call.args) - 1
            mark = ast.Call(call.func, args=[ast.Constant("")], keywords=[ast.keyword("end", end if last else sep)])
            if not last and isinstance(sep, ast.Constant) and sep.value is None:
                mark.keywords[0].value = ast.Constant(" ")
            out += self.print_stmt(ast.fix_missing_locations(ast.copy_location(mark, a)))
        return out

    def lists_instances(self, node: ast.expr) -> bool:
        return isinstance(node, ast.Name) and self.is_list_name(node.id) and self.list_type(node.id) is Type.OBJ_LIST

    def print_stmt(self, call: ast.Call) -> list[ir.Stmt]:
        """`print` with `flush=True` or `flush=False` (#775), the rest as `print_parts` does it."""
        flush = next((k for k in call.keywords if k.arg == "flush"), None)
        if flush is None:
            return self.print_parts(call)
        if not (isinstance(flush.value, ast.Constant) and type(flush.value.value) is bool):
            raise Skip(flush.value.lineno, "print's `flush` is `True` or `False`, written there, in an AOT program")
        rest = ast.copy_location(ast.Call(call.func, call.args, [k for k in call.keywords if k is not flush]), call)
        out = self.print_parts(rest)
        last = out[-1]
        assert isinstance(last, ir.Print)
        return [*out[:-1], dataclasses.replace(last, flush=True)] if flush.value.value else out

    def print_parts(self, call: ast.Call) -> list[ir.Stmt]:
        """AOT mode: `print(a, b, ..., sep=..., end=...)` as `ir.Print`. The arguments are lowered in order, then
        `sep` and `end` in source order; each argument is an int, float, bool or str value (tier S1), `sep` and `end`
        a str or None. Not an effect: nothing here changes how the function's ints are typed."""
        args: list[ir.Expr] = []
        several = self.print_instances(call)
        if several is not None:
            return several
        for a in call.args:
            text = self.inst_text(a, "str")
            if text is not None:
                args.append(text)
                continue
            if isinstance(a, ast.Starred):
                raise Skip(a.lineno, "a starred argument of print is not supported in an AOT program")
            if isinstance(a, ast.JoinedStr):
                args.append(self.aot_fstring(a))
                continue
            listed = self.list_str(a)                  # tier S2a: a list is printed as its repr
            if listed is not None:
                args.append(listed)
                continue
            e = self.view_repr(a) or self.value(a)    # (tier S2b: a view is printed as its repr)
            if e.type in (Type.DICT, Type.DICT_LIST):
                e = self.repr_of(e, a)                 # tier S2b: a dict (a list of dicts) is printed as its repr
            if e.type is Type.BYTES:
                e = ir.StrOf(Type.STR, e, repr=True)   # tier S2c: print writes str(b), which is repr(b)
            if e.type not in ir.SCALARS and e.type not in (Type.OBJ, Type.STR, *STR_LISTS, Type.STR_OPT):
                raise Skip(a.lineno, f"print of `{_src(a)}` ({TYPE_NAME[e.type]}) is not supported in an "
                                     "AOT program (int, float, bool and str values)")
            # (an OBJ argument, say a call that is not direct, stays: it has no AOT form and the back
            # end names the operation that made it)
            args.append(e)
        extra: dict[str, ir.Expr | None] = {}
        for k in call.keywords:
            if k.arg not in ("sep", "end"):
                raise Skip(k.value.lineno, f"print(..., {k.arg or '**'}=...) is not supported in an AOT "
                                           "program (positional arguments, `sep`, `end` and `flush`)")
            if k.arg in extra:
                raise Skip(k.value.lineno, f"print() is given `{k.arg}` twice")
            if isinstance(k.value, ast.Constant) and k.value.value is None:
                extra[k.arg] = None                 # CPython: None means the default
                continue
            v = self.value(k.value)
            if v.type is not Type.STR:
                raise Skip(k.value.lineno, f"print's `{k.arg}` is {TYPE_NAME.get(v.type, v.type.value)}; it must "
                                           "be a str or None")
            extra[k.arg] = v
        return self.take() + [ir.Print(tuple(args), sep=extra.get("sep"), end=extra.get("end"))]

    def assign(self, target: ast.expr, value_node: ast.expr, node: ast.stmt) -> list[ir.Stmt]:
        line = node.lineno
        if isinstance(target, ast.Name):
            name = target.id
            if name in self.local_arrays:
                if self.info.aot:
                    return self.aot_list_assign(name, value_node, node)
                return self.new_array(name, value_node, node)
            if name in self.arrays:
                raise Skip(line, f"array parameter `{name}` is rebound")
            if self.info.aot and isinstance(value_node, ast.List) and not value_node.elts \
                    and self.local_type(name, line) is Type.OBJ_LIST:
                cls = self.obj_list_cls(name)                           # tier S2a: `xs: list[C] = []`
                self.note_assign(name, ir.ObjListDisplay(Type.OBJ_LIST, cls, ()))
                return self.take() + [ir.Assign(name, ir.ObjListDisplay(Type.OBJ_LIST, cls, ()))]
            if self.info.aot and self.local_type(name, line) in ir.LIST_LISTS:
                value = self.list_list_value(value_node, self.local_type(name, line), f"local `{name}`")  # tier S2c
                self.note_assign(name, value)
                return self.take() + [ir.Assign(name, value)]
            if self.info.aot and self.local_type(name, line) is Type.DICT_LIST:
                kinds = self.name_kinds(name)                           # tier S2b: a list of dicts
                value = self.dict_list_value(value_node, kinds, f"local `{name}`")
                self.note_assign(name, value)
                return self.take() + [ir.Assign(name, value)]
            if self.info.aot and self.local_type(name, line) is Type.DICT and name in self.view_locals:
                value = self.view_value(name, value_node, line)          # tier S2b: a view bound to a name
                self.note_assign(name, value)
                return self.take() + [ir.Assign(name, value)]
            if self.info.aot and self.local_type(name, line) is Type.DICT:
                kinds = self.name_kinds(name)                           # tier S2b
                value = self.dict_coerce(self.dict_operand(value_node, kinds), kinds, value_node, f"local `{name}`")
                self.note_assign(name, value)
                return self.take() + [ir.Assign(name, value)]
            value = self.value(value_node)
            t = self.local_type(name, line)
            if t == Type.INT and value.type == Type.OBJ:
                raise _ObjInt(name)         # fed from an object: the local stays one (SPEC N-13)
            value = self.coerce(value, t, value_node, f"local `{name}`")
            self.note_assign(name, value)
            return self.take() + [ir.Assign(name, value)]
        if self.info.aot and isinstance(target, ast.Subscript) and not isinstance(target.slice, ast.Slice) \
                and self.node_dict_kinds(target.value) is not None:
            # tier S2b: `d[k] = v` (the value, then the dict, then the key, as CPython's STORE_SUBSCR)
            value = self.dict_operand(value_node, self.dict_value_kinds(self.node_dict_kinds(target.value)))
            if not _trivial(value):
                value = self.temp(value)
            d = self.value(target.value)
            kt, vt = self.kinds_of(d, target.value)
            self.not_set((kt, vt), target, "a set does not support item assignment (TypeError in CPython)")
            value = self.dict_value(value, vt, value_node)
            key = self.dict_key(self.key_value(target.slice, kt), kt, target.slice, insert=True)
            self.impure = True
            return self.take() + [ir.DictStore(d, key, value)]
        if self.info.aot and isinstance(target, ast.Subscript) and self.array_field(target.value) is not None:
            # #443: `obj.nums[i] = v` (and a slice) of a list[int] / list[float] field. CPython evaluates v, then
            # obj.nums, then i: the value is held first unless it is a name or a constant, then the field's list
            vnode = value_node
            if not isinstance(value_node, (ast.Name, ast.Constant)):
                held_v = self.value(value_node)
                if held_v.type not in ir.SCALARS:
                    raise Skip(line, f"`{_src(node)}`: the value stored into an item of a list field is an int, a "
                                     f"float or a bool, not {TYPE_NAME.get(held_v.type, held_v.type.value)}")
                if not _trivial(held_v):
                    held_v = self.temp(held_v)
                    vnode = ast.copy_location(ast.Name(id=held_v.name, ctx=ast.Load()), value_node)
                self.hoist_ok = True                            # (the value is bound: what follows runs after it)
            fld = self.held_field(target.value)                 # type: ignore[arg-type]
            pre = self.take()
            store = ast.copy_location(ast.Assign(targets=[ast.copy_location(ast.Subscript(
                value=ast.copy_location(ast.Name(id=fld, ctx=ast.Load()), target.value), slice=target.slice,
                ctx=ast.Store()), target)], value=vnode), node)
            return pre + self.stmt(store)
        if self.info.aot and isinstance(target, ast.Subscript) and self.row_of(target.value) is not None:
            # tier S2c: `m[i][j] = v` (and `m[i][a:b] = ...`): the row `m[i]` held in a hidden name, then the store
            # into it (CPython evaluates v, then m[i], then j: m and i are names or constants here)
            row = self.held_row(target.value)                   # type: ignore[arg-type]
            pre = self.take()
            store = ast.copy_location(ast.Assign(targets=[ast.copy_location(ast.Subscript(
                value=ast.copy_location(ast.Name(id=row, ctx=ast.Load()), target.value), slice=target.slice,
                ctx=ast.Store()), target)], value=value_node), node)
            return pre + self.stmt(store)
        if self.info.aot and isinstance(target, ast.Subscript) and not isinstance(target.slice, ast.Slice) \
                and isinstance(target.value, ast.Name) and self.is_local(target.value.id) \
                and target.value.id not in self.arrays and self.local_type(target.value.id, line) is Type.DICT_LIST:
            # tier S2b: `xs[i] = d` of a list of dicts (the value, then the index)
            array = target.value.id
            value = self.list_item(array, value_node, f"the item stored into `{array}`")
            if not _trivial(value):
                value = self.temp(value)
            idx = self.list_index_arg(target.slice, "the index")
            self.list_effect(array)
            return self.take() + [ir.DictListStore(array, idx, value)]
        if self.info.aot and isinstance(target, ast.Subscript) and not isinstance(target.slice, ast.Slice) \
                and isinstance(target.value, ast.Name) and self.is_local(target.value.id) \
                and target.value.id not in self.arrays \
                and self.local_type(target.value.id, line) in (Type.OBJ_LIST, *ir.LIST_LISTS):
            # tier S2a: `xs[i] = c` of a list[C] (the value, then the index); tier S2c: `m[i] = row` of a list of lists
            array = target.value.id
            value = self.list_item(array, value_node, f"the item stored into `{array}`")
            if not _trivial(value):
                value = self.temp(value)
            idx = self.list_index_arg(target.slice, "the index")
            self.list_effect(array)
            return self.take() + [ir.ObjListStore(array, idx, value)]
        if self.info.aot and isinstance(target, ast.Subscript) and not isinstance(target.slice, ast.Slice) \
                and isinstance(target.value, ast.Name) and self.is_local(target.value.id) \
                and target.value.id not in self.arrays and self.local_type(target.value.id, line) in STR_LISTS:
            # tier S2a: `xs[i] = s` of a list[str] or a list[str | None] (the value, then the index)
            array = target.value.id
            value = self.value(value_node)
            if self.local_type(array, line) is Type.STR_OPT_LIST:
                value = self.coerce(value, Type.STR_OPT, value_node, f"the item stored into `{array}`")
            elif self.local_type(array, line) is Type.BYTES_LIST:
                if value.type is not Type.BYTES:            # #443 T1d: `xs[i] = b` of a list[bytes]
                    raise Skip(line, f"`{_src(node)}` stores {TYPE_NAME.get(value.type, value.type.value)} into a list "
                                     "of bytes")
            elif value.type is not Type.STR:
                raise Skip(line, f"`{_src(node)}` stores {TYPE_NAME.get(value.type, value.type.value)} into a list of "
                                 "str")
            if not _trivial(value):
                value = self.temp(value)
            idx = self.list_index_arg(target.slice, "the index")
            self.list_effect(array)
            return self.take() + [ir.StrListStore(array, idx, value)]
        if self.info.aot and isinstance(target, ast.Subscript) and isinstance(target.slice, ast.Slice) \
                and isinstance(target.value, ast.Name) and self.is_list_name(target.value.id):
            # tier S2a: `a[i:j:k] = b` (CPython evaluates the value, then the list, then the bounds)
            array = target.value.id
            if not (isinstance(value_node, ast.Name) and self.is_list_name(value_node.id)
                    and self.list_type(value_node.id) == self.list_type(array)):
                raise Skip(line, f"`{_src(node)}`: an AOT program assigns a slice from another list name of its type")
            self.hoist_ok = False
            self.list_effect(array)
            b = self.slice_bounds(target.slice)
            return self.take() + [ir.ListSetSlice(array, *b, value_node.id)]
        if isinstance(target, ast.Subscript) and not (
                isinstance(target.value, ast.Name) and target.value.id in self.arrays):
            if isinstance(target.slice, ast.Slice):
                raise Skip(line, f"slice assignment `{_src(target)} = ...` is not supported")
            # STORE_SUBSCR: the value, then the container, then the index.
            value = self.boxed(self.value(value_node), value_node)
            obj = self.boxed(self.sub(target.value), target.value)
            key = self.boxed(self.sub(target.slice), target.slice)
            self.impure = True
            return self.take() + [ir.StoreItem(obj, key, value)]
        if isinstance(target, ast.Subscript):
            array, elem = self.array_of(target)
            # CPython evaluates the value first, then the index.
            value = self.value(value_node)
            value = self.coerce(value, elem, value_node, f"`{array}: {TYPE_NAME[self.arrays[array]]}`")
            if not _simple(target.slice) and not _trivial(value):
                value = self.temp(value)
            index = self.index(target.slice)
            self.store_effect(array)
            return self.take() + [ir.StoreIndex(array, index, value)]
        if isinstance(target, ast.Attribute):
            found = self.field_set(target, value_node)
            if found is not None:
                return found
            raise Skip(line, f"assignment to attribute `{_src(target)}` is not supported")
        if isinstance(target, (ast.Tuple, ast.List)):
            if self.info.aot and isinstance(value_node, ast.Call) and isinstance(value_node.func, ast.Attribute) \
                    and value_node.func.attr == "popitem" and self.node_dict_kinds(value_node.func.value) is not None:
                return self.dict_method_stmt(value_node, target)               # tier S2b
            if self.info.aot:
                return self.aot_unpack(target, value_node, node)
            return self.display_unpack(target, value_node, node)
        raise _unsupported(target)

    def display_unpack(self, target: ast.Tuple | ast.List, value_node: ast.expr, node: ast.stmt) -> list[ir.Stmt]:
        """`a, b = x, y`: names bound from a display of the same length, as CPython runs it: every value
        first, left to right, then the names, left to right (so `a, b = b, a + b` reads the old `a` and `b`).
        Each value is coerced to its name's type, as `a = x` is; no tuple object is made. Anything else
        (a starred name, a target that is not a plain scalar name, a value that is not a display of the
        same length) is refused."""
        line = node.lineno
        if not isinstance(value_node, (ast.Tuple, ast.List)):
            raise Skip(line, "tuple unpacking is only supported from a display of the same length (`a, b = x, y`)")
        if len(target.elts) != len(value_node.elts) or any(isinstance(e, ast.Starred)
                                                            for e in (*target.elts, *value_node.elts)):
            raise Skip(line, f"`{_src(node)}`: the names and the values differ in number, or one is starred")
        names: list[str] = []
        for e in target.elts:
            if not isinstance(e, ast.Name):
                raise Skip(line, f"the target `{_src(e)}` of a tuple unpacking must be a name")
            if e.id in self.arrays or e.id in self.local_arrays:
                raise Skip(line, f"`{e.id}` is a list; a tuple unpacking binds scalar names only")
            names.append(e.id)
        if len(set(names)) != len(names):
            raise Skip(line, f"`{_src(target)}` binds a name twice")
        held: list[tuple[str, ir.Expr]] = []
        for name, elt in zip(names, value_node.elts):
            value = self.value(elt)
            t = self.local_type(name, line)
            if t == Type.INT and value.type == Type.OBJ:
                raise _ObjInt(name)         # fed from an object: the local stays one (SPEC N-13)
            value = self.coerce(value, t, elt, f"local `{name}`")
            held.append((name, value if isinstance(value, ir.Const) else self.temp(value)))
        out = self.take()
        for name, value in held:
            self.note_assign(name, value)
            out.append(ir.Assign(name, value))
        return out

    # --- AOT mode: native lists as values, tuples, formatted print arguments ---

    def aot_list_assign(self, name: str, value_node: ast.expr, node: ast.stmt) -> list[ir.Stmt]:
        """`name = <list>` in AOT mode: the list is a creation (`[a, b]`, `[v] * n`, `n * [v]`,
        `list(range(n))`, `src[:]`), another list's name (both names then mean the one list) or a call of
        a program function that returns a list."""
        t = self.local_arrays[name]
        e = self.array_expr(value_node, t, f"local `{name}: {TYPE_NAME[t]}`")
        return self.take() + [ir.Assign(name, e)]

    def extern_call(self, node: ast.Call) -> ir.Expr:
        """`__tp_extern("symbol", "its free, or nothing", "its last_error, or nothing", "the classes", "the kinds", "the library, when
        one thread at a time may call it", its parameters)`, as aotextern.take writes it."""
        symbol, free, last, raises, kinds, lock = (str(a.value) for a in node.args[:6] if isinstance(a, ast.Constant))
        given = node.args[6:]
        args = tuple(ir.Local(self.arrays[a.id], a.id) if isinstance(a, ast.Name) and a.id in self.arrays else self.value(a)
                     for a in given)
        return ir.ExternCall(self.sig.returns, self.fn.name, symbol, args, free or None, last or None, tuple(raises.split()), kinds, lock)

    def array_expr(self, node: ast.expr, want: Type, what: str) -> ir.Expr:
        """The IR of the list `node` of type `want` (AOT mode): `Local` of a list name, `NewArray`,
        `CopyArray`, `ListDisplay` or a `Call` of a program function; else Skip."""
        line = node.lineno
        elem = _array_elem(want)
        node = self.fields_held(node)
        if isinstance(node, ast.Name):
            if node.id not in self.arrays:
                raise Skip(line, f"`{_src(node)}` is not a list, but {what} is {TYPE_NAME[want]}")
            if self.arrays[node.id] != want:
                raise Skip(line, f"`{_src(node)}` is {TYPE_NAME[self.arrays[node.id]]}, but {what} is "
                                 f"{TYPE_NAME[want]}")
            return ir.Local(want, node.id)
        if self.info.aot and want in (Type.I64_ARRAY, Type.F64_ARRAY) and isinstance(node, ast.Call) \
                and isinstance(node.func, ast.Attribute) and node.func.attr == "pop" \
                and isinstance(node.func.value, ast.Name) and self.is_local(node.func.value.id) \
                and node.func.value.id not in self.arrays \
                and ir.ROW_TYPE.get(self.local_type(node.func.value.id, 0)) is want:
            return self.list_method_expr(node.func, node)               # tier S2c: `row = m.pop(i)`, the row moves out
        if self.info.aot and self.row_of(node) is not None and ir.ROW_TYPE[self.list_type(self.row_of(node)[0])] is want:
            m, i = self.row_of(node)                                    # type: ignore[misc]
            return ir.ListRow(want, m, self.list_index_arg(i, "the index of a row"))  # tier S2c: shared
        if self.info.aot and isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                and node.func.id == ranges.RANGE_LIST and len(node.args) == 3:
            # tier S2c: `list(r)` of a range object (typedpython/ranges.py): its n items, start + i * step
            if want != Type.I64_ARRAY:
                raise Skip(line, f"`list()` of a range is a list of int, but {what} is {TYPE_NAME[want]}")
            start, n, step = (self.value(a) for a in node.args)
            return ir.NewArray(want, n, None, True, start, step)
        if self.info.aot and isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == aotextern.CALL:
            self.impure = True              # what a native library does is not known
            return self.extern_call(node)
        kind = _creation_kind(node)
        if kind == "iota":
            if not (self.builtin("list") and self.builtin("range")):
                raise Skip(line, f"`{_src(node)}` with `list` or `range` rebound")
            if elem != Type.I64:
                raise Skip(line, f"`{_src(node)}` is a list of int, but {what} is {TYPE_NAME[want]}")
            length = self.range_bound(node.args[0].args[0])        # type: ignore[attr-defined]
            return ir.NewArray(want, length, None, True)
        if kind == "copy":
            src = node.value.id                                   # type: ignore[attr-defined]
            if src not in self.arrays:
                raise Skip(line, f"`{_src(node)}` slices `{src}`, which is not a list")
            if self.arrays[src] != want:
                raise Skip(line, f"`{_src(node)}` is {TYPE_NAME[self.arrays[src]]}, but {what} is "
                                 f"{TYPE_NAME[want]}")
            return ir.CopyArray(want, src)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult) and (
                (isinstance(node.left, ast.List) and len(node.left.elts) == 1)
                or (isinstance(node.right, ast.List) and len(node.right.elts) == 1)):
            vn_first = isinstance(node.left, ast.List)
            elt = (node.left if vn_first else node.right).elts[0]  # type: ignore[attr-defined]
            count = node.right if vn_first else node.left
            if isinstance(elt, ast.Starred) or isinstance(count, ast.List):
                raise Skip(line, f"`{_src(node)}` is not `[v] * n`")
            if vn_first:
                fill = self.coerce(self.value(elt), elem, elt, what)
                if not _trivial(fill):
                    fill = self.temp(fill)               # `[v] * n` evaluates v before n
                length = self.value(count)
            else:
                length = self.value(count)
                if not _trivial(length):
                    length = self.temp(length)           # `n * [v]` evaluates n before v
                fill = self.coerce(self.value(elt), elem, elt, what)
            if length.type != Type.I64:
                raise Skip(line, f"array length `{_src(count)}` is {TYPE_NAME[length.type]}, not a native int")
            return ir.NewArray(want, length, fill)
        if isinstance(node, ast.List):
            if not node.elts and self.info.aot:
                # tier S2a: `xs: list[int] = []` where the list's type is known (an annotation, a parameter, the
                # inferred type), the empty creation `[v] * 0`
                return ir.NewArray(want, ir.Const(Type.I64, 0), ir.Const(elem, 0.0 if elem == Type.F64 else False if elem == Type.BOOL else 0))
            if not node.elts:
                raise Skip(line, "an empty list display `[]` has no element type here (a native list holds only "
                                 "floats or only ints)")
            if any(isinstance(x, ast.Starred) for x in node.elts):
                raise Skip(line, "a starred element in a list display is not supported")
            elements = []
            for x in node.elts:
                elements.append(self.coerce(self.value(x), elem, x, what))
            return ir.ListDisplay(want, tuple(elements))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not self.is_local(node.func.id) \
                and node.func.id in self.env:
            e = self.call(node)
            if isinstance(e, ir.Call) and e.type == want:
                return e
            if isinstance(e, ir.Call) and e.type in ir.ARRAYS:
                raise Skip(line, f"`{_src(node)}` returns {TYPE_NAME[e.type]}, but {what} is {TYPE_NAME[want]}")
        made = self.list_make(node, want)                                  # tier S2a
        if made is not None:
            return made
        if self.info.aot and isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            # tier T1d: a method that returns a list (`xs = q.get()` of a `queue.Queue[list[int]]`)
            e = self.value(node)
            if e.type == want:
                return e
        if isinstance(node, ast.Attribute):
            fg = self.field_get(node)
            if fg is not None:
                if fg.type == want:
                    return fg
                if fg.type in ir.ARRAYS:
                    raise Skip(line, f"`{_src(node)}` has type {TYPE_NAME[fg.type]}, but {what} is {TYPE_NAME[want]}")
        raise Skip(line, f"{what} is bound to `{_src(node)}`, which is not a list the AOT mode can make "
                         "(`[a, b]`, `[v] * n`, `n * [v]`, `list(range(n))`, `src[:]`, another list's name, or "
                         "a call of a program function that returns a list)")

    def aot_unpack(self, target: ast.Tuple | ast.List, value_node: ast.expr, node: ast.stmt) -> list[ir.Stmt]:
        """`a, b = f(args)` where `f` returns a fixed tuple of scalars (AOT mode): `ir.Unpack`."""
        line = node.lineno
        names: list[str] = []
        for e in target.elts:
            if not isinstance(e, ast.Name):
                raise Skip(line, f"the target `{_src(e)}` of a tuple unpacking must be a name")
            names.append(e.id)
        if len(set(names)) != len(names):
            raise Skip(line, f"`{_src(target)}` binds a name twice")
        method = None
        if isinstance(value_node, ast.Call) and isinstance(value_node.func, ast.Attribute) \
                and isinstance(value_node.func.value, ast.Name) and self.is_local(value_node.func.value.id):
            # tier S2a: `a, b = o.m(...)` of a compiled method returning a fixed tuple, the same out slots
            cls, _ = self.cls_of_name(value_node.func.value.id)
            if cls is not None and f"{cls}.{value_node.func.attr}" in self.info.aot_tuples:
                method = f"{cls}.{value_node.func.attr}"
        if method is None and not (isinstance(value_node, ast.Call) and isinstance(value_node.func, ast.Name)
                                   and value_node.func.id in self.info.aot_tuples
                                   and not self.is_local(value_node.func.id)):
            raise Skip(line, f"`{_src(node)}`: a tuple is only unpacked from a call of a program function or method "
                             "that returns a fixed `tuple[...]` of ints, floats, bools or strs, a tuple name or a "
                             "display")
        fname = method or value_node.func.id                                    # type: ignore[union-attr]
        if fname not in self.env:
            raise Skip(line, f"`{fname}` is not compiled (see its own finding)")
        kinds = self.info.aot_tuples[fname]
        if len(names) != len(kinds):
            raise Skip(line, f"`{_src(node)}` unpacks {len(names)} names from the {len(kinds)} values `{fname}` returns")
        if method is not None:
            call = self.method_call(value_node.func, value_node)               # type: ignore[arg-type]
        else:
            call = self.direct_call(fname, value_node, tuple_ok=True)
        if not isinstance(call, ir.Call):
            raise Skip(line, f"the call `{_src(value_node)}` is not a direct call of a program function")
        for n, kind in zip(names, kinds):
            if n in self.arrays:
                # #443 S2: an element list of a returned list of tuples is bound to a local list of its type
                if self.local_arrays.get(n) != kind:
                    raise Skip(line, f"`{n}` is {'a list parameter' if n not in self.local_arrays else 'a list'}, "
                                     f"but `{fname}` returns {TYPE_NAME[kind]} there")
                continue
            t = self.local_type(n, line)
            if t != kind:
                raise Skip(line, f"`{n}` is {TYPE_NAME[t]}, but `{fname}` returns {TYPE_NAME[kind]} there")
            if kind == Type.I64 and n in self.acc_vars and not self.dead:
                self.found_bounds[n] = _join(self.found_bounds.get(n), TOP)
            self.refined.pop(n, None)
        return self.take() + [ir.Unpack(tuple(names), call)]

    def aot_fstring(self, node: ast.JoinedStr, value: bool = False) -> ir.Expr:
        """An f-string (AOT mode): constant text, `{e}` and `{e!s}` of an int, float, bool or str, `{e!r}` of one of
        those, and `{e:.Nf}` of a float. Given to `print` it is an OBJ `FString` written piece by piece; anywhere
        else (`value`, tier S1) a STR `FString`, the string the parts make. Anything else (`!a`, `=`, a width,
        another presentation type, a nested field) is an error, not an approximation."""
        parts: list[ir.Expr] = []
        for piece in node.values:
            if isinstance(piece, ast.Constant) and isinstance(piece.value, str):
                parts.append(ir.Const(Type.STR, piece.value))
                continue
            assert isinstance(piece, ast.FormattedValue)
            if piece.conversion not in (-1, 115, 114):
                raise Skip(piece.lineno, f"the conversion `!a` of `{_src(piece)}` in an f-string is not supported "
                                         "in an AOT program (`{e}`, `{e!s}`, `{e!r}` and `{e:.Nf}`)")
            precision = None
            if piece.format_spec is not None:
                texts = piece.format_spec.values                   # type: ignore[attr-defined]
                if not all(isinstance(t, ast.Constant) and isinstance(t.value, str) for t in texts):
                    raise Skip(piece.lineno, f"the format spec of `{_src(piece)}` has a nested field, which is not "
                                             "supported")
                spec = "".join(t.value for t in texts)             # type: ignore[attr-defined]
                m = re.fullmatch(r"\.([0-9]{1,2})f", spec)
                if m is None or int(m.group(1)) > AOT_MAX_PRECISION or piece.conversion != -1:
                    raise Skip(piece.lineno, f"the format spec `{spec}` in an f-string is not supported in an AOT "
                                             f"program (only `.Nf` with N from 0 to {AOT_MAX_PRECISION}, on a float "
                                             "with no conversion)")
                precision = int(m.group(1))
            text = self.inst_text(piece.value, "repr" if piece.conversion == 114 else "str")
            if text is not None:                            # #443: an instance with a `__str__` or `__repr__`
                if precision is not None:
                    raise Skip(piece.lineno, f"`{_src(piece.value)}:.{precision}f` formats an instance, which raises "
                                             "TypeError in CPython")
                parts.append(ir.FormatField(Type.OBJ, text, None, repr=False))
                continue
            listed = self.list_str(piece.value)
            v = listed if listed is not None else (self.view_repr(piece.value) if precision is None else None) \
                or self.value(piece.value)
            if listed is not None and precision is None:
                parts.append(ir.FormatField(Type.OBJ, v, None, repr=False))   # a list's str is its repr (tier S2a)
                continue
            shown = False                                   # `v` is already the repr text (`!r` adds nothing)
            if precision is None and v.type in STR_LISTS:
                v = ir.StrOf(Type.STR, v, repr=True)        # tier S2a: a list's str is its repr (`!r` the same)
                shown = True
            if precision is None and v.type in (Type.DICT, Type.DICT_LIST):
                v = self.repr_of(v, piece.value)            # tier S2b: a dict's str is its repr (`!r` the same)
                shown = True
            if precision is None and v.type is Type.BYTES:   # tier S2c: a bytes' str is its repr (`!r` the same)
                parts.append(ir.FormatField(Type.OBJ, ir.StrOf(Type.STR, v, repr=True), None, repr=False))
                continue
            if precision is None and v.type not in ir.SCALARS and v.type not in (Type.STR, Type.STR_OPT):
                raise Skip(piece.lineno, f"`{_src(piece.value)}` in an f-string is {TYPE_NAME[v.type]}, not an "
                                         "int, float, bool or str")
            if precision is not None and v.type != Type.F64:
                raise Skip(piece.lineno, f"`{_src(piece.value)}:.{precision}f` formats a {TYPE_NAME[v.type]}; "
                                         "only a float takes `.Nf` in an AOT program")
            parts.append(ir.FormatField(Type.OBJ, v, precision, repr=piece.conversion == 114 and not shown))
        return ir.FString(Type.STR if value else Type.OBJ, tuple(parts))

    # --- tier S1 (PR-S1a): str operations, AOT mode only (docs/design/typedpython-aot.md 4.3.1) ---

    def str_int(self, e: ir.Expr, node: ast.AST, what: str) -> ir.Expr:
        """An int operand of a str operation (an index, a bound, a count): an int as it is, a bool as 0 or 1."""
        if e.type == Type.I64:
            return e
        if e.type == Type.BOOL:
            return ir.BoolToInt(Type.I64, e)
        raise Skip(node.lineno, f"{what} `{_src(node)}` is {TYPE_NAME.get(e.type, e.type.value)}, not an int")

    def aot_subscript(self, node: ast.Subscript) -> ir.Expr:
        """`sys.argv[i]`, `s[i]` and `s[a:b:c]` of a str (AOT mode); a subscript of anything else has no AOT form."""
        line = node.lineno
        if self.is_sys_argv(node.value):
            if isinstance(node.slice, ast.Slice):
                raise Skip(line, f"the slice `{_src(node)}` of `sys.argv` is not supported in an AOT program (only "
                                 "`sys.argv[n:]` with a whole number from 0 written there)")
            return ir.ArgvStr(Type.STR, self.str_int(self.value(node.slice), node.slice, "the index"))
        value = self.sub(node.value)
        if value.type is Type.DICT and getattr(node, "tp_indexed", False):     # tier S2c: of zip(), reversed()
            raise Skip(line, f"`{_src(node.value)}` is a dict or a set: zip() and reversed() read their operands by "
                             "index in an AOT program, so an operand is a list or a str")
        if value.type is Type.DICT:                           # tier S2b: `d[k]`
            if isinstance(node.slice, ast.Slice):
                raise Skip(line, f"`{_src(node)}` slices a dict")
            kt, vt = self.kinds_of(value, node.value)
            self.not_set((kt, vt), node, "a set is not subscriptable (TypeError in CPython)")
            return ir.DictGet(ir.dict_vtype(vt), value, self.dict_key(self.key_value(node.slice, kt), kt, node.slice,
                                                                      insert=False), cls=ir.dict_vcls((kt, vt)))
        if value.type is Type.DICT_LIST:                      # tier S2b: a dict of a list of dicts
            if isinstance(node.slice, ast.Slice):
                raise Skip(line, f"the slice `{_src(node)}` of a list of dicts is not in the AOT mode yet")
            return ir.DictListIndex(Type.DICT, value, self.list_index_arg(node.slice, "the index"))
        if value.type is Type.OBJ_LIST:                       # tier S2a: an element of a list[C]
            if isinstance(node.slice, ast.Slice):
                raise Skip(line, f"the slice `{_src(node)}` of a list of class instances is not in the AOT mode yet")
            cls = self.list_cls_of(value, node.value)
            return ir.ObjListIndex(Type.OBJ, value, self.list_index_arg(node.slice, "the index"), cls)
        if value.type is Type.STR_LIST:
            if isinstance(node.slice, ast.Slice):
                raise Skip(line, f"the slice `{_src(node)}` of a list of str is tier S2 (lists that change and new "
                                 "lists from old ones)")
            return ir.StrListIndex(Type.STR, value, self.str_int(self.value(node.slice), node.slice, "the index"))
        if value.type is Type.BYTES_LIST:                                     # #443 S2: a bytes item
            if isinstance(node.slice, ast.Slice):
                raise Skip(line, f"the slice `{_src(node)}` of a list is read from a list name in an AOT program")
            return ir.StrListIndex(Type.BYTES, value, self.str_int(self.value(node.slice), node.slice, "the index"))
        if value.type is Type.STR_OPT_LIST:                                   # tier S2a: an item may be None
            if isinstance(node.slice, ast.Slice):
                raise Skip(line, f"the slice `{_src(node)}` of a list is read from a list name in an AOT program")
            return ir.StrListIndex(Type.STR_OPT, value, self.str_int(self.value(node.slice), node.slice, "the index"))
        if value.type not in (Type.STR, Type.BYTES):
            raise Skip(line, f"the subscript `{_src(node)}` of a {TYPE_NAME.get(value.type, value.type.value)} has no "
                             "form in an AOT program")
        if value.type is Type.BYTES and not isinstance(node.slice, ast.Slice):
            return ir.BytesIndex(Type.I64, value, self.str_int(self.value(node.slice), node.slice, "the index"))
        if isinstance(node.slice, ast.Slice):
            sl = node.slice
            bounds = []
            for b, what in ((sl.lower, "the start"), (sl.upper, "the stop"), (sl.step, "the step")):
                if b is None or (isinstance(b, ast.Constant) and b.value is None):
                    bounds.append(None)
                else:
                    bounds.append(self.str_int(self.value(b), b, what))
            return ir.StrSlice(value.type, value, bounds[0], bounds[1], bounds[2])     # (a bytes slice: a bytes)
        return ir.StrIndex(Type.STR, value, self.str_int(self.value(node.slice), node.slice, "the index"))

    def str_arith(self, op: ir.BinOpKind, left: ir.Expr, right: ir.Expr, node: ast.AST) -> ir.Expr:
        """`+` of two strs and `*` of a str and an int (AOT mode); `%` is printf-style formatting, which waits for
        tier S2 (`aot/str-format`)."""
        lt, rt = left.type, right.type
        if Type.STR_OPT in (lt, rt):                                   # tier S2a: name the operand
            side = getattr(node, "left" if lt is Type.STR_OPT else "right", node)
            raise _optional(node.lineno, side)
        if op is ir.BinOpKind.ADD and lt is Type.STR and rt is Type.STR:
            return ir.StrConcat(Type.STR, left, right)
        if op is ir.BinOpKind.MUL and lt is Type.STR and rt in (Type.I64, Type.BOOL):
            return ir.StrRepeat(Type.STR, left, self.str_int(right, node, "the count"))
        if op is ir.BinOpKind.MUL and rt is Type.STR and lt in (Type.I64, Type.BOOL):
            return ir.StrRepeat(Type.STR, right, self.str_int(left, node, "the count"), count_first=True)
        if op is ir.BinOpKind.MOD and lt is Type.STR:
            raise Skip(node.lineno, f"`{_src(node)}`: printf-style `%` formatting of a str is tier S2 in an AOT program "
                                    "(aot/str-format); an f-string formats the same values")
        raise Skip(node.lineno, f"`{_src(node)}`: the operator `{op.value}` of a {TYPE_NAME.get(lt, lt.value)} and a "
                                f"{TYPE_NAME.get(rt, rt.value)} raises TypeError in CPython; an AOT program does not "
                                "compile it")

    def opt_link(self, op: ast.cmpop, left: ir.Expr, right: ir.Expr, node: ast.Compare) -> ir.Expr:
        """A comparison with a `str | None` operand (tier S2a): `is None` / `is not None`, and `==` / `!=` with a
        str, a `str | None` or None (None equals only None)."""
        none = (lambda e: isinstance(e, ir.Const) and e.value is None)
        if isinstance(op, (ast.Is, ast.IsNot)):
            if none(left) or none(right):
                x = right if none(left) else left
                return ir.Is(Type.BOOL, x, ir.Const(Type.OBJ, None), isinstance(op, ast.IsNot))
            raise Skip(node.lineno, f"`{_src(node)}`: `is` between two strs depends on interning in CPython "
                                    "(aot/str-identity); use `==`")
        if isinstance(op, (ast.Eq, ast.NotEq)):
            if none(left) or none(right):
                x = right if none(left) else left
                return ir.Is(Type.BOOL, x, ir.Const(Type.OBJ, None), isinstance(op, ast.NotEq))
            if {left.type, right.type} <= {Type.STR, Type.STR_OPT}:
                return ir.StrCompare(Type.BOOL, COMPARE[type(op)], left, right)
        raise Skip(node.lineno, f"`{_src(node)}`: a `str | None` value is used where a str is needed without a test "
                                "that it is not None (aot/optional; `if x is not None:` proves it)")

    def str_link(self, op: ast.cmpop, left: ir.Expr, right: ir.Expr, node: ast.Compare) -> ir.Expr:
        """One comparison with a str operand (AOT mode)."""
        lt, rt = left.type, right.type
        if isinstance(op, (ast.Is, ast.IsNot)):
            raise Skip(node.lineno, f"`{_src(node)}`: `is` on a str depends on interning and constant folding in "
                                    "CPython, so it has no defined result to reproduce (aot/str-identity); use `==`")
        if lt is not Type.STR or rt is not Type.STR:
            raise Skip(node.lineno, f"comparison `{_src(node)}` of a {TYPE_NAME.get(lt, lt.value)} with a "
                                    f"{TYPE_NAME.get(rt, rt.value)} is not supported in an AOT program (two strs)")
        if isinstance(op, (ast.In, ast.NotIn)):
            return ir.StrContains(Type.BOOL, left, right, isinstance(op, ast.NotIn))
        kind = COMPARE.get(type(op))
        if kind is None:
            raise Skip(node.lineno, f"comparison `{_src(node)}` is not supported")
        return ir.StrCompare(Type.BOOL, kind, left, right)

    # --- AOT mode, tier S2c: bytes (design 4.3.2, S2c; agent proposal, not owner-confirmed) ---

    def bytes_arith(self, op: ir.BinOpKind, left: ir.Expr, right: ir.Expr, node: ast.AST) -> ir.Expr:
        """`+` of two bytes and `*` of a bytes and an int; `%` (printf-style formatting of bytes) is not in."""
        lt, rt = left.type, right.type
        if op is ir.BinOpKind.ADD and lt is Type.BYTES and rt is Type.BYTES:
            return ir.StrConcat(Type.BYTES, left, right)
        if op is ir.BinOpKind.MUL and lt is Type.BYTES and rt in (Type.I64, Type.BOOL):
            return ir.StrRepeat(Type.BYTES, left, self.str_int(right, node, "the count"))
        if op is ir.BinOpKind.MUL and rt is Type.BYTES and lt in (Type.I64, Type.BOOL):
            return ir.StrRepeat(Type.BYTES, right, self.str_int(left, node, "the count"), count_first=True)
        if op is ir.BinOpKind.MOD and lt is Type.BYTES:
            raise Skip(node.lineno, f"`{_src(node)}`: printf-style `%` formatting of bytes is not in the AOT mode")
        raise Skip(node.lineno, f"`{_src(node)}`: the operator `{op.value}` of a {TYPE_NAME.get(lt, lt.value)} and a "
                                f"{TYPE_NAME.get(rt, rt.value)} is not compiled in an AOT program (bytes take + of two "
                                "bytes and * of a bytes and an int)")

    def bytes_link(self, op: ast.cmpop, left: ir.Expr, right: ir.Expr, node: ast.Compare) -> ir.Expr:
        """One comparison with a bytes operand: two bytes (equality, order, `in`), or `int in bytes`."""
        lt, rt = left.type, right.type
        if isinstance(op, (ast.Is, ast.IsNot)):
            raise Skip(node.lineno, f"`{_src(node)}`: `is` on a bytes depends on CPython's caching of objects "
                                    "(aot/identity); use `==`")
        if isinstance(op, (ast.In, ast.NotIn)) and rt is Type.BYTES and lt in (Type.I64, Type.BOOL):
            return ir.BytesContainsInt(Type.BOOL, self.str_int(left, node, "the left operand of `in`"), right,
                                       isinstance(op, ast.NotIn))
        if lt is not Type.BYTES or rt is not Type.BYTES:
            raise Skip(node.lineno, f"comparison `{_src(node)}` of a {TYPE_NAME.get(lt, lt.value)} with a "
                                    f"{TYPE_NAME.get(rt, rt.value)}: CPython compares bytes only with bytes (bytes "
                                    "and str are never equal, and ordering them raises TypeError); an AOT program "
                                    "does not compile it")
        if isinstance(op, (ast.In, ast.NotIn)):
            return ir.StrContains(Type.BOOL, left, right, isinstance(op, ast.NotIn))
        kind = COMPARE.get(type(op))
        if kind is None:
            raise Skip(node.lineno, f"comparison `{_src(node)}` is not supported")
        return ir.StrCompare(Type.BOOL, kind, left, right)

    def bytes_call(self, node: ast.Call) -> ir.Expr:
        """`bytes()`, `bytes(n)` of an int, `bytes(xs)` of a list[int] name (also `bytes([...])` of ints)."""
        line = node.lineno
        if node.keywords or len(node.args) > 1:
            raise Skip(line, f"`{_src(node)}`: bytes() takes one argument in an AOT program (bytes(n) or "
                             "bytes(list[int]); `s.encode()` makes bytes of a str)")
        if not node.args:
            return ir.Const(Type.BYTES, b"")
        a = node.args[0]
        if isinstance(a, ast.Name) and a.id in self.arrays:
            if self.arrays[a.id] != Type.I64_ARRAY:
                raise Skip(line, f"`{_src(node)}`: bytes() of a {TYPE_NAME[self.arrays[a.id]]} raises TypeError in "
                                 "CPython; bytes() takes a list[int]")
            return ir.BytesFromList(Type.BYTES, a.id)
        if isinstance(a, ast.List):
            items = [self.value(x) for x in a.elts]
            if any(x.type not in (Type.I64, Type.BOOL) for x in items):
                raise Skip(line, f"`{_src(node)}`: bytes() of a list display takes ints")
            return ir.BytesDisplay(Type.BYTES, tuple(self.str_int(x, a, "an item") for x in items))
        x = self.value(a)
        if x.type in (Type.I64, Type.BOOL):
            return ir.BytesNew(Type.BYTES, self.str_int(x, a, "the argument of bytes()"))
        raise Skip(line, f"`{_src(node)}`: bytes() of a {TYPE_NAME.get(x.type, x.type.value)} is not in the AOT mode "
                         "(bytes(n) and bytes(list[int]); `s.encode()` makes bytes of a str)")

    def bytes_method(self, recv: ir.Expr, func: ast.Attribute, node: ast.Call) -> ir.Expr:
        """`s.encode()` / `s.encode("utf-8")` of a str and `b.decode()` / `b.decode("utf-8")` of a bytes: strict
        UTF-8 only."""
        line = node.lineno
        name = func.attr
        want = Type.STR if name == "encode" else Type.BYTES
        if name not in ("encode", "decode") or recv.type is not want:
            raise Skip(line, f"`{_src(func)}`: `.{name}` of a {TYPE_NAME.get(recv.type, recv.type.value)} has no form "
                             "in an AOT program (a bytes has decode(); a str has encode())")
        for k in node.keywords:
            if k.arg == "errors":
                raise Skip(line, f"`{_src(node)}`: the errors= of {name}() is not in the AOT mode (strict only)")
        given = list(node.args) + [k.value for k in node.keywords if k.arg == "encoding"]
        if any(k.arg not in ("encoding", "errors") for k in node.keywords) or len(given) > 1:
            raise Skip(line, f"`{_src(node)}`: {name}() takes only an encoding in an AOT program")
        if given and not (isinstance(given[0], ast.Constant) and isinstance(given[0].value, str)
                          and given[0].value.lower().replace("_", "-") in ("utf-8", "utf8")):
            raise Skip(line, f"`{_src(node)}`: {name}() is utf-8 (strict) in an AOT program; the encoding is a "
                             "constant \"utf-8\"")
        return ir.StrEncode(Type.BYTES, recv) if name == "encode" else ir.BytesDecode(Type.STR, recv)

    def aot_str_builtin(self, name: str, node: ast.Call) -> ir.Expr | None:
        """`len`, `str`, `repr`, `ord` and `chr` where a str is involved (AOT mode); None: not one of these."""
        args = node.args
        line = node.lineno
        if name in ("str", "repr") and self.builtin(name):
            if name == "str" and not args:
                return ir.Const(Type.STR, "")
            if len(args) != 1:
                raise Skip(line, f"{name}() takes one argument in an AOT program")
            text = self.inst_text(args[0], name)
            if text is not None:
                return text                             # #443: an instance with a `__str__` or `__repr__`
            listed = self.list_str(args[0])
            if listed is not None:
                return listed                           # tier S2a: str(a) and repr(a) of a list are its repr
            view = self.view_repr(args[0])
            if view is not None:
                return view                             # tier S2b: str() and repr() of a view are its repr
            x = self.value(args[0])
            if x.type in (Type.DICT, Type.DICT_LIST):
                return self.repr_of(x, args[0])         # tier S2b: str(d) and repr(d) are the dict's repr
            if x.type not in ir.SCALARS and x.type not in (Type.STR, *STR_LISTS, Type.STR_OPT, Type.BYTES):
                raise Skip(line, f"{name}() of a {TYPE_NAME.get(x.type, x.type.value)} is not supported in an AOT "
                                 "program (int, float, bool, str, bytes and list[str])")
            return ir.StrOf(Type.STR, x, repr=name == "repr")
        if name == "bytes" and self.builtin("bytes"):
            return self.bytes_call(node)                               # tier S2c
        if name == "ord" and self.builtin("ord"):
            if len(args) != 1:
                raise Skip(line, "ord() takes one argument")
            x = self.value(args[0])
            if x.type is not Type.STR:
                raise Skip(line, f"ord() of a {TYPE_NAME.get(x.type, x.type.value)} is not supported in an AOT program")
            return ir.StrOrd(Type.I64, x)
        if name == "input" and self.builtin("input"):                       # #443
            if len(args) > 1:
                raise Skip(line, "input() takes at most one argument")
            prompt = self.value(args[0]) if args else None
            if prompt is not None and prompt.type is not Type.STR:
                raise Skip(line, f"the prompt of input() is a {TYPE_NAME.get(prompt.type, prompt.type.value)}: it takes a "
                                 "str in an AOT program (`input(str(x))`)")
            return ir.StdinRead(Type.STR, "input", prompt)
        if name == "chr" and self.builtin("chr"):
            if len(args) != 1:
                raise Skip(line, "chr() takes one argument")
            return ir.StrChr(Type.STR, self.str_int(self.value(args[0]), args[0], "the argument of chr()"))
        if name == "len" and self.builtin("len") and len(args) == 1 and self.view_of(args[0]) is not None:
            return ir.DictLen(Type.I64, self.view_dict(self.view_of(args[0])[1]))  # tier S2b: a view's len is the dict's
        if name == "len" and self.builtin("len") and len(args) == 1 \
                and not (isinstance(args[0], ast.Name) and args[0].id in self.arrays):
            x = self.value(args[0])
            if x.type in (Type.STR, Type.BYTES):                       # (a bytes: tier S2c)
                return ir.StrLen(Type.I64, x)
            if x.type in STR_LISTS:
                return ir.StrListLen(Type.I64, x)
            if x.type is Type.OBJ_LIST:
                return ir.ObjListLen(Type.I64, x)                      # tier S2a
            if x.type is Type.DICT:
                return ir.DictLen(Type.I64, x)                         # tier S2b
            if x.type in (Type.DICT_LIST, *ir.LIST_LISTS):
                return ir.DictListLen(Type.I64, x)                     # tier S2b (S2c: a list of lists too)
            if x.type is Type.STR_OPT:                                 # tier S2a
                raise _optional(line, args[0])
            raise Skip(line, f"len() of a {TYPE_NAME.get(x.type, x.type.value)} is not supported in an AOT program")
        return None

    # --- AOT mode, tier S2b: dict[K, V] (design 4.3.2 "dict and set") ---

    def is_dict_name(self, node: ast.expr) -> bool:
        """`node` is the name of a dict local or parameter, or `obj.field` of a dict field."""
        if self.info.aot and isinstance(node, ast.Attribute):
            fd = self.field_decl_of(node)
            return fd is not None and fd.type is Type.DICT
        return (self.info.aot and isinstance(node, ast.Name) and self.is_local(node.id) and node.id not in self.arrays
                and self.local_type(node.id, node.lineno) is Type.DICT and node.id not in self.view_locals)

    def view_name(self, node: ast.expr) -> str | None:
        """The view ("keys", "values", "items") of the view local `node` (tier S2b), else None."""
        if not (self.info.aot and isinstance(node, ast.Name) and self.is_local(node.id) and node.id not in self.arrays):
            return None
        self.local_type(node.id, node.lineno)
        return self.view_locals.get(node.id)

    def view_dict(self, dnode: ast.expr) -> ir.Expr:
        """The dict of a view: the dict node of `d.keys()`, lowered, or the view local itself (it holds its dict)."""
        if self.view_name(dnode) is not None:
            assert isinstance(dnode, ast.Name)
            return ir.Local(Type.DICT, dnode.id)
        if self.view_call(dnode) is not None:
            self.view_call_ok = True
            try:
                return self.value(dnode)
            finally:
                self.view_call_ok = False
        return self.value(dnode)

    def view_call(self, node: ast.expr) -> ir.Function | None:
        """The program function or method `node` calls when it returns a view (`-> KeysView[K]`, ...), else None. A
        method is the one method_call calls directly: `obj.m(...)` of a local `obj` of a compiled class."""
        if not (self.info.aot and isinstance(node, ast.Call)):
            return None
        f: ir.Function | None = None
        if isinstance(node.func, ast.Name) and not self.is_local(node.func.id):
            f = self.env.get(node.func.id)
        elif isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name) \
                and self.is_local(node.func.value.id):
            cls, _ = self.cls_of_name(node.func.value.id)
            f = self.env.get(f"{cls}.{node.func.attr}") if cls is not None else None
            if f is not None and f.owner != cls:
                f = None
        return f if f is not None and f.return_view is not None else None

    def view_arg(self, a: ast.expr, view: str, kinds: ir.DictKinds, what: str) -> ir.Expr:
        """The view `a` passed to (or returned as) `what`, a view `view` of a dict of `kinds`: the view's dict."""
        found = self.view_of(a)
        if found is None or found[0] != view or not _view_match(view, self.view_kinds(found[1]), kinds):
            got = "not a view" if found is None else f"a {_view_type(found[0], self.view_kinds(found[1]))}"
            raise Skip(getattr(a, "lineno", 0), f"`{_src(a)}` is {got}, but {what} is a view, a "
                                                f"{_view_type(view, kinds)}")
        return self.view_dict(found[1])

    def view_value(self, name: str, value_node: ast.expr, line: int) -> ir.Expr:
        """The value bound to the view local `name`: `d.keys()` (`values()`, `items()`) of a dict of its kinds, or
        another view local of the same view and kinds (the two then hold the same dict, as CPython's names hold one
        view object)."""
        view, kinds = self.view_locals[name], self.name_kinds(name)
        found = self.view_of(value_node)
        if found is None:
            raise Skip(line, f"`{name}` is a view, a {_view_type(view, kinds)}, but is bound to `{_src(value_node)}`")
        if found[0] != view or not _view_match(view, self.view_kinds(found[1]), kinds):
            got = _view_type(found[0], self.view_kinds(found[1]))
            raise Skip(line, f"`{name}` is a view, a {_view_type(view, kinds)}, but is bound to `{_src(value_node)}`, "
                             f"a {got}")
        return ir.DictView(Type.DICT, view, self.view_dict(found[1]))

    def view_kinds(self, dnode: ast.expr) -> ir.DictKinds:
        """The kinds of the dict of a view (`dnode` as view_of gives it)."""
        if self.view_name(dnode) is not None:
            assert isinstance(dnode, ast.Name)
            return self.name_kinds(dnode.id)
        if (f := self.view_call(dnode)) is not None:
            assert f.return_kinds is not None
            return f.return_kinds                                       # type: ignore[return-value]
        kinds = self.node_dict_kinds(dnode)
        assert kinds is not None
        return kinds

    def field_decl_of(self, node: ast.Attribute) -> ir.FieldDecl | None:
        """The declaration of `name.field` of a compiled class (None for anything else; nothing is lowered)."""
        if not isinstance(node.value, ast.Name):
            cls = self.obj_node_cls(node.value)         # #443: `xs[i].field`, `a.b.field` (lowered, then undone)
        elif not self.is_local(node.value.id):
            return None
        else:
            cls, _ = self.cls_of_name(node.value.id)
        if cls is None:
            return None
        return next((f for f in getattr(self.info.classes[cls], "field_decls", ()) if f.name == node.attr), None)

    def dict_arg(self, p: object, a: ast.expr, callee: str) -> ir.Expr:
        """The argument `a` for the parameter `p` of `callee` (a method or `__init__`): a dict takes the parameter's
        kinds (dicts are invariant), anything else is its value."""
        if self.info.aot and isinstance(p, ir.ArrayParam):
            # (#443 S2: a list argument of a method, as of a module function: the list itself)
            return self.array_expr(a, p.type, f"parameter `{p.name}` of `{callee}`")
        if isinstance(p, ir.Param) and p.view is not None and p.kinds is not None:
            return self.view_arg(a, p.view, p.kinds, f"parameter `{p.name}` of `{callee}`")
        if isinstance(p, ir.Param) and p.type is Type.DICT and p.kinds is not None:
            return self.dict_coerce(self.dict_operand(a, p.kinds), p.kinds, a, f"parameter `{p.name}` of `{callee}`")
        if isinstance(p, ir.Param) and p.type is Type.DICT_LIST and p.kinds is not None:
            return self.dict_list_value(a, p.kinds, f"parameter `{p.name}` of `{callee}`")
        if self.info.aot and isinstance(p, ir.Param) and p.type is Type.STR_OPT:
            # #443 T1d: a `str | None` parameter of a method takes None, as one of a module function does (tier S2a)
            return self.coerce(self.value(a), Type.STR_OPT, a, f"parameter `{p.name}` of `{callee}`")
        return self.value(a)

    def is_dict_node(self, node: ast.expr) -> bool:
        """`node` is a dict, decided before it is lowered: a dict name, a display, `dict(d)`, `d.copy()`, a call of a
        program function that returns a dict."""
        if not self.info.aot:
            return False
        if isinstance(node, ast.Dict):
            return True
        if isinstance(node, (ast.Name, ast.Attribute)):
            return self.is_dict_name(node)
        if isinstance(node, ast.Set):
            return True
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not self.is_local(node.func.id):
            if node.func.id in ("dict", "set") and self.builtin(node.func.id):
                return True
            f = self.env.get(node.func.id)
            return f is not None and f.returns is Type.DICT and f.return_view is None
        return self.node_dict_kinds(node) is not None

    def node_dict_kinds(self, node: ast.expr) -> ir.DictKinds | None:
        """The kinds of the dict `node`, decided before it is lowered (nothing is lowered): a dict name or field, `d[k]`
        / `d.get(...)` / `d.setdefault(...)` / `d.pop(...)` of a dict whose values are dicts, `d.copy()`, a call of a
        program function returning a dict; None for anything else."""
        if not self.info.aot:
            return None
        if isinstance(node, ast.Name):
            return self.name_kinds(node.id) if self.is_dict_name(node) else None
        if isinstance(node, ast.Attribute):
            fd = self.field_decl_of(node)
            return fd.kinds if fd is not None and fd.type is Type.DICT else None
        if isinstance(node, ast.Subscript) and not isinstance(node.slice, ast.Slice):
            return self.node_list_kinds(node.value) or self.dict_value_kinds(self.node_dict_kinds(node.value))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "pop" and self.node_list_kinds(node.func.value) is not None:
                return self.node_list_kinds(node.func.value)                # a dict popped from a list of dicts
            outer = self.node_dict_kinds(node.func.value)
            if outer is not None and node.func.attr == "copy":
                return outer
            return self.dict_value_kinds(outer) if node.func.attr in ("get", "setdefault", "pop") else None
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not self.is_local(node.func.id):
            f = self.env.get(node.func.id)
            return f.return_kinds if f is not None and f.returns is Type.DICT and f.return_view is None else None
        return None

    def node_list_kinds(self, node: ast.expr) -> ir.DictKinds | None:
        """The kinds of the dicts of the list of dicts `node` (a name, a field, a call of a program function), decided
        before it is lowered; None for anything else."""
        if not self.info.aot:
            return None
        if isinstance(node, ast.Name):
            ok = self.is_local(node.id) and node.id not in self.arrays \
                and self.local_type(node.id, node.lineno) is Type.DICT_LIST
            return self.name_kinds(node.id) if ok else None
        if isinstance(node, ast.Attribute):
            fd = self.field_decl_of(node)
            return fd.kinds if fd is not None and fd.type is Type.DICT_LIST else None
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not self.is_local(node.func.id):
            f = self.env.get(node.func.id)
            return f.return_kinds if f is not None and f.returns is Type.DICT_LIST else None
        return None

    def list_kinds_of(self, e: ir.Expr, node: ast.AST | None) -> ir.DictKinds:
        """The kinds of the dicts of the DICT_LIST expression `e`."""
        if isinstance(e, ir.DictListDisplay):
            return e.kinds
        if isinstance(e, ir.Local):
            return self.name_kinds(e.name)
        if isinstance(e, ir.FieldGet):
            fd = next((f for f in self.info.classes[e.cls].field_decls if f.name == e.field), None)
            if fd is not None and fd.kinds is not None:
                return fd.kinds
        if isinstance(e, ir.Call) and e.function in self.env and self.env[e.function].return_kinds is not None:
            return self.env[e.function].return_kinds                   # type: ignore[return-value]
        raise Skip(getattr(node, "lineno", 0), f"`{_src(node)}` is a list of dicts whose key and value types are not "
                                               "known here")

    def list_list_value(self, node: ast.expr, t: Type, what: str) -> ir.Expr:
        """AOT mode, tier S2c: the list[list[int]] `node`: a display (`[]` too) of rows, each a list[int] name or a
        list the AOT mode makes (held in a hidden name, left to right); anything else must be a list[list[int]]."""
        if isinstance(node, ast.List) and not any(isinstance(e, ast.Starred) for e in node.elts):
            return ir.ListListDisplay(t, tuple(self.row_name(e, ir.ROW_TYPE[t]) for e in node.elts))
        if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Slice) and isinstance(node.value, ast.Name) \
                and self.is_local(node.value.id) and node.value.id not in self.arrays \
                and self.local_type(node.value.id, 0) is t:
            return ir.ListListSlice(t, node.value.id, *self.slice_bounds(node.slice))   # a shallow copy
        v = self.value(node)
        if v.type is not t:
            raise Skip(getattr(node, "lineno", 0), f"`{_src(node)}` is {TYPE_NAME.get(v.type, v.type.value)}, but "
                                                   f"{what} is a {TYPE_NAME[t]}")
        return v

    def row_name(self, node: ast.expr, row: Type = Type.I64_ARRAY) -> str:
        """A row given to a list of lists: a list name of the row type, or the list `node` makes, held in a hidden
        name (a list[int] / list[float] is an array name; a list[str] a STR_LIST value)."""
        if row in (Type.STR_LIST, Type.STR_OPT_LIST):
            if isinstance(node, ast.Name) and self.is_local(node.id) and self.local_type(node.id, 0) is row:
                return node.id
            held = self.temp(self.coerce(self.value(node), row, node, f"a row of a list[{TYPE_NAME[row]}]"))
            return held.name
        if isinstance(node, ast.Name) and node.id in self.arrays and self.arrays[node.id] is row:
            return node.id
        held = self.temp(self.array_expr(node, row, f"a row of a list[{TYPE_NAME[row]}]"))
        self.arrays[held.name] = row
        return held.name

    def unrowed(self, node: ast.expr) -> ast.expr:
        """Tier S2c: `m[i]` of a list[list[int]] read where a list[int] name is read (`m[i][j]`, `len(m[i])`,
        `print(m[i])`, `m[i].append(v)`) is a hidden name holding the row, bound first. #443: so is `obj.nums` of a
        list[int] / list[float] / list[bool] field (`o.nums[i]`, `len(o.nums)`, `sum(o.nums)`, `o.nums.pop()`)."""
        def is_held(x: ast.expr) -> bool:
            return self.row_of(x) is not None or self.array_field(x) is not None

        def held(x: ast.expr) -> ast.expr:
            name = self.held_row(x) if self.row_of(x) is not None else self.held_field(x)  # type: ignore[arg-type]
            return ast.copy_location(ast.Name(id=name, ctx=ast.Load()), x)
        if self.row_of(node) is not None:
            return held(node)
        if isinstance(node, ast.Subscript) and is_held(node.value):
            return ast.copy_location(ast.Subscript(value=held(node.value), slice=node.slice, ctx=node.ctx), node)
        if isinstance(node, ast.Call) and (any(is_held(a) for a in node.args) or (
                isinstance(node.func, ast.Attribute) and is_held(node.func.value))):
            func = node.func
            if isinstance(func, ast.Attribute) and is_held(func.value):
                func = ast.copy_location(ast.Attribute(value=held(func.value), attr=func.attr, ctx=func.ctx), func)
            args = [held(a) if is_held(a) else a for a in node.args]
            return ast.copy_location(ast.Call(func=func, args=args, keywords=node.keywords), node)
        return node

    def fields_held(self, node: ast.expr) -> ast.expr:
        """#443: the operands of a list-making expression that are list[int] / list[float] fields (`o.nums[1:]`,
        `o.nums + xs`, `o.nums * 2`, `list(o.nums)`, `sorted(o.nums)`) become hidden names holding the field's list;
        `node` itself is left as it is (a field bound to a name shares the list)."""
        def held(x: ast.expr) -> ast.expr:
            if self.array_field(x) is None:
                return x
            return ast.copy_location(ast.Name(id=self.held_field(x), ctx=ast.Load()), x)  # type: ignore[arg-type]
        if not self.info.aot:
            return node
        if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Slice) and self.array_field(node.value) is not None:
            return ast.copy_location(ast.Subscript(value=held(node.value), slice=node.slice, ctx=node.ctx), node)
        if isinstance(node, ast.BinOp) and (self.array_field(node.left) is not None
                                            or self.array_field(node.right) is not None):
            return ast.copy_location(ast.BinOp(left=held(node.left), op=node.op, right=held(node.right)), node)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("list", "sorted") \
                and any(self.array_field(a) is not None for a in node.args):
            return ast.copy_location(ast.Call(func=node.func, args=[held(a) for a in node.args],
                                              keywords=node.keywords), node)
        return node

    def array_field(self, node: ast.expr) -> Type | None:
        """#443: the type of `obj.field` when it is a list[int], list[float] or list[bool] field (nothing is
        lowered), else None."""
        if not (self.info.aot and isinstance(node, ast.Attribute)):
            return None
        if isinstance(node.value, ast.Name) and not self.is_local(node.value.id):
            return None
        fd = self.field_decl_of(node)
        return fd.type if fd is not None and fd.type in ir.ARRAYS else None

    def quiet_field(self, node: ast.Attribute) -> bool:
        """`obj.nums` may be read before the operands that precede it in its statement: reading it runs no program
        code and cannot fail (the object is a name or a chain of fields of names), and nothing in the statement's own
        expressions calls a program function, a method of a class or a constructor, the only code that can rebind a
        field while the statement runs."""
        obj = node.value
        while isinstance(obj, ast.Attribute):
            obj = obj.value
        if not isinstance(obj, ast.Name):
            return False
        st = self.current
        if isinstance(st, (ast.If, ast.While)):
            roots: list[ast.AST] = [st.test]
        elif isinstance(st, ast.For):
            roots = [st.iter]
        elif isinstance(st, ast.stmt) and not hasattr(st, "body"):
            roots = [st]
        else:
            return False
        methods = {name.split(".", 1)[1] for name in self.env if "." in name}
        if methods & {"__eq__", "__del__", *dunders.TEXT}:
            return False        # (a list search calls `__eq__`, a release runs `__del__`: program code with no call)
        for root in roots:
            for n in ast.walk(root):
                if not isinstance(n, ast.Call):
                    continue
                f = n.func
                if isinstance(f, ast.Name) and (f.id in self.env or f.id in self.info.classes or self.is_local(f.id)):
                    return False
                if isinstance(f, ast.Attribute) and f.attr in methods:
                    return False
                if not isinstance(f, (ast.Name, ast.Attribute)):
                    return False
        return True

    def held_field(self, node: ast.Attribute) -> str:
        """`obj.nums` held in a hidden list name: the field's own list (shared, as CPython's reference is), so a store
        through the name is a store into the field's list."""
        if not self.hoist_ok and not self.quiet_field(node):
            # (the hidden name is bound before the statement: a call lowered earlier in it could rebind the field, and
            # CPython reads the field after that call)
            raise Skip(getattr(node, "lineno", 0),
                       f"`{_src(node)}` cannot be held in a temporary here (part of the statement before it must run "
                       f"first); bind the list to a name in a statement of its own (`x = {_src(node)}`)")
        fg = self.field_get(node)
        assert fg is not None and fg.type in ir.ARRAYS
        self.hoist_ok = True        # (reading the field runs no program code: a later field may be held too)
        held = self.temp(fg)
        self.arrays[held.name] = fg.type
        return held.name

    def row_of(self, node: ast.expr) -> tuple[str, ast.expr] | None:
        """`m[i]` of a list[list[int]] name (not a slice): (m, i)."""
        if isinstance(node, ast.Subscript) and not isinstance(node.slice, ast.Slice) \
                and isinstance(node.value, ast.Name) and self.info.aot and self.is_local(node.value.id) \
                and node.value.id not in self.arrays and self.local_type(node.value.id, 0) in ir.LIST_LISTS:
            return node.value.id, node.slice
        return None

    def held_row(self, node: ast.Subscript) -> str:
        """`m[i]` held in a hidden list[int] name (the row itself, shared)."""
        m, i = self.row_of(node)                                        # type: ignore[misc]
        row = ir.ROW_TYPE[self.list_type(m)]
        held = self.temp(ir.ListRow(row, m, self.list_index_arg(i, "the index of a row")))
        if row in ir.ARRAYS:
            self.arrays[held.name] = row
        return held.name

    def dict_list_value(self, node: ast.expr, kinds: ir.DictKinds, what: str) -> ir.Expr:
        """The list of dicts `node` where a list of dicts of `kinds` is wanted: a display (`[]` too) is made of those
        kinds; anything else must be a list of dicts of exactly those kinds (lists are invariant)."""
        if isinstance(node, ast.List) and not any(isinstance(e, ast.Starred) for e in node.elts):
            elts = tuple(self.dict_coerce(self.dict_operand(e, kinds), kinds, e, f"an item of {what}")
                         for e in node.elts)
            return ir.DictListDisplay(Type.DICT_LIST, kinds, elts)
        v = self.value(node)
        if v.type is not Type.DICT_LIST:
            raise Skip(getattr(node, "lineno", 0), f"`{_src(node)}` is {TYPE_NAME.get(v.type, v.type.value)}, but "
                                                   f"{what} is a list[{_dict_name(kinds)}]")
        got = self.list_kinds_of(v, node)
        if got != kinds:
            raise Skip(getattr(node, "lineno", 0), f"`{_src(node)}` is a list[{_dict_name(got)}], but {what} is a "
                                                   f"list[{_dict_name(kinds)}]: lists are invariant")
        return v

    @staticmethod
    def dict_value_kinds(kinds: ir.DictKinds | None) -> ir.DictKinds | None:
        """The kinds of the dicts held as the values of a dict of `kinds` (None when its values are not dicts)."""
        return kinds[1] if kinds is not None and isinstance(kinds[1], tuple) else None

    def name_kinds(self, name: str) -> ir.DictKinds:
        if name in self.params:
            kinds = self.params[name].kinds                             # type: ignore[union-attr]
            assert kinds is not None
            return kinds
        self.local_type(name, 0)
        return self.dict_locals[name]

    def kinds_of(self, e: ir.Expr, node: ast.AST | None) -> ir.DictKinds:
        """The key and value types of the DICT expression `e`."""
        if isinstance(e, (ir.DictDisplay, ir.DictCopy, ir.SetDisplay, ir.SetFromList, ir.DictKeys, ir.DictItems)):
            return e.kinds
        if isinstance(e, ir.SetOp):
            return self.kinds_of(e.left, node)
        if isinstance(e, ir.DictView):
            return self.kinds_of(e.dict, node)
        if isinstance(e, ir.Local):
            return self.name_kinds(e.name)
        if isinstance(e, ir.FieldGet):
            fd = next((f for f in self.info.classes[e.cls].field_decls if f.name == e.field), None)
            if fd is not None and fd.kinds is not None:
                return fd.kinds
        if isinstance(e, ir.Call) and e.function in self.env and self.env[e.function].return_kinds is not None:
            return self.env[e.function].return_kinds                   # type: ignore[return-value]
        if isinstance(e, (ir.DictGet, ir.DictPop, ir.DictSetDefault)):
            inner = self.dict_value_kinds(self.kinds_of(e.dict, node))
            if inner is not None:
                return inner
        if isinstance(e, ir.DictListIndex):
            return self.list_kinds_of(e.value, node)
        if isinstance(e, ir.ListPop) and e.type is Type.DICT:
            return self.name_kinds(e.array)
        if isinstance(e, ir.Cond):
            a, b = self.kinds_of(e.then, node), self.kinds_of(e.orelse, node)
            if a != b:
                raise Skip(getattr(node, "lineno", 0), f"`{_src(node)}` is a {_dict_name(a)} or a {_dict_name(b)}")
            return a
        raise Skip(getattr(node, "lineno", 0), f"`{_src(node)}` is a dict whose key and value types are not known here")

    def dict_operand(self, node: ast.expr, kinds: ir.DictKinds | None) -> ir.Expr:
        """The dict `node` where a dict of `kinds` is wanted: a display there is made of those kinds (a set display and
        `set()` too)."""
        if isinstance(node, (ast.Dict, ast.Set)) or (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                                                     and node.func.id == "set" and not node.args):
            self.dict_want = kinds
        try:
            return self.value(node)
        finally:
            self.dict_want = None

    def dict_coerce(self, value: ir.Expr, kinds: ir.DictKinds, node: ast.AST, what: str) -> ir.Expr:
        if value.type is not Type.DICT:
            raise Skip(getattr(node, "lineno", 0), f"`{_src(node)}` is {TYPE_NAME.get(value.type, value.type.value)}, "
                                                   f"but {what} is a {_dict_name(kinds)}")
        got = self.kinds_of(value, node)
        if got != kinds:
            raise Skip(getattr(node, "lineno", 0), f"`{_src(node)}` is a {_dict_name(got)}, but {what} is a "
                                                   f"{_dict_name(kinds)}: dicts are invariant (the code holding one "
                                                   "could store a key or a value of the other type), so an AOT "
                                                   "program passes a dict of the exact type")
        return value

    def key_value(self, node: ast.expr, kt: "Type | tuple[Type, ...] | None") -> ir.Expr:
        """The key `node` lowered for a dict whose keys are `kt` (None: not known yet): a tuple display is a KeyTuple
        (its elements in order) where the keys are tuples or not known; anything else is its value."""
        if self.info.aot and isinstance(node, ast.Tuple) and (kt is None or isinstance(kt, tuple)):
            if not node.elts or any(isinstance(e, ast.Starred) for e in node.elts):
                raise Skip(node.lineno, f"`{_src(node)}` as a dict key: an AOT tuple key is a display of its elements")
            return ir.KeyTuple(Type.KEY_TUPLE, tuple(self.value(e) for e in node.elts))
        if isinstance(kt, tuple):
            raise Skip(node.lineno, f"`{_src(node)}` is a key of a dict whose keys are {_kname(kt)}: an AOT program "
                                    "gives a tuple key as a display or a tuple name")
        return self.value(node)

    def dict_key(self, e: ir.Expr, kt: Type, node: ast.expr, insert: bool) -> ir.Expr:
        """`e` as a key of a dict whose keys are `kt`. A bool looks up a dict of int (`1 == True`), but is not inserted
        (`insert`): CPython would keep the key object as it came, and a loop over the dict would then give a bool where
        the program reads an int. A tuple key has exactly the element types (a bool for an int element is refused: the
        tuple would keep it, and a loop would give it back)."""
        if isinstance(kt, tuple) or isinstance(e, ir.KeyTuple):
            got = tuple(x.type for x in e.elements) if isinstance(e, ir.KeyTuple) else None
            if got != kt:
                shown = f"tuple[{', '.join(TYPE_NAME.get(t, t.value) for t in got)}]" if got is not None else (
                    TYPE_NAME.get(e.type, e.type.value))
                raise Skip(node.lineno, f"`{_src(node)}` is a {shown} key, but the keys of this dict are "
                                        f"{_kname(kt)} (an AOT tuple key has exactly its elements' types)")
            return e
        if e.type is kt:
            return e
        if e.type is Type.BOOL and kt is Type.I64:
            if insert:
                raise Skip(node.lineno, f"`{_src(node)}` is a {TYPE_NAME[e.type]} key inserted into a dict whose keys "
                                        f"are {TYPE_NAME[kt]}: CPython keeps a new key as it came, so a loop over the "
                                        f"dict would give a {TYPE_NAME[e.type]} where the program reads a "
                                        f"{TYPE_NAME[kt]}; an AOT program inserts keys of the dict's own type")
            return e
        if e.type is Type.STR_OPT and kt is Type.STR:
            raise _optional(node.lineno, node)
        raise Skip(node.lineno, f"`{_src(node)}` is {TYPE_NAME.get(e.type, e.type.value)}, but the keys of this dict "
                                f"are {_kname(kt)}")

    def dict_value(self, e: ir.Expr, vt: Type | ir.DictKinds, node: ast.expr) -> ir.Expr:
        """`e` as a value of a dict whose values are `vt`: of that type exactly (a str is a `str | None`; a dict of the
        exact kinds, dicts are invariant)."""
        if isinstance(vt, tuple):
            return self.dict_coerce(e, vt, node, "a value of this dict")
        if isinstance(vt, ir.Inst):                 # #443: an instance of the dict's class, as an item of a list[C] is
            if e.type is not Type.OBJ or self.cls_of_expr(e) != vt.cls:
                raise Skip(node.lineno, f"`{_src(node)}` is not known to be a `{vt.cls}` instance (the values of this "
                                        f"dict are `{vt.cls}` instances only)")
            if isinstance(e, ir.Const) or (isinstance(e, ir.Local) and self.cls_optional(e.name)
                                           and e.name not in self.not_none):
                raise Skip(node.lineno, f"`{_src(node)}` may be None, and the values of this dict are `{vt.cls}` "
                                        "instances (test it against None first)")
            return e
        if e.type is vt:
            return e
        if vt is Type.STR_OPT and (e.type is Type.STR or (isinstance(e, ir.Const) and e.value is None)):
            return self.coerce(e, Type.STR_OPT, node, "a value of this dict")
        raise Skip(node.lineno, f"`{_src(node)}` is {TYPE_NAME.get(e.type, e.type.value)}, but the values of this dict "
                                f"are {_vname(vt)}: CPython keeps the type of the value it stores (it does not "
                                "convert it), which this dict cannot hold in an AOT program")

    def dict_value_of(self, node: ast.expr, vt: Type | ir.DictKinds) -> ir.Expr:
        """The value `node` lowered for a dict whose values are `vt` (a display there takes the kinds of the values)."""
        return self.dict_value(self.dict_operand(node, vt if isinstance(vt, tuple) else None), vt, node)

    def view_of(self, node: ast.expr) -> tuple[str, ast.expr] | None:
        """`d.keys()` / `d.values()` / `d.items()` of a dict (not a set): (the view, the dict's node); a view local:
        (its view, the name itself, see view_dict); else None."""
        if (view := self.view_name(node)) is not None:
            return view, node
        if (f := self.view_call(node)) is not None:
            return f.return_view, node                                  # type: ignore[return-value]
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and node.func.attr in ("keys", "values", "items") and not node.args and not node.keywords:
            kinds = self.node_dict_kinds(node.func.value)
            if kinds is not None and not ir.is_set(kinds):
                return node.func.attr, node.func.value
        return None

    def view_repr(self, node: ast.expr) -> ir.Expr | None:
        """The repr of a view (`dict_keys([...])`), made where it is used (print, str, repr, an f-string); else None."""
        found = self.view_of(node)
        if found is not None and found[0] != "keys":
            self.no_inst_repr(self.view_kinds(found[1]), node)
        return None if found is None else ir.DictViewStr(Type.STR, found[0], self.view_dict(found[1]))

    def no_inst_repr(self, kinds: ir.DictKinds, node: ast.AST) -> None:
        """#443: refuse the repr of the values of a dict of instances (what a list of instances is refused for)."""
        cls = ir.dict_vcls(kinds)
        if cls is not None:
            raise Skip(getattr(node, "lineno", 0),
                       f"`{_src(node)}`: the repr of a {_dict_name(kinds)} shows each `{cls}` instance with its address "
                       f"(`<__main__.{cls} object at 0x...>`), which no two runs share: print the fields (aot/repr)")

    def inst_identity(self, kinds: ir.DictKinds, node: ast.AST, what: str) -> None:
        """#443: `what` compares the values of a dict of instances: by identity, as CPython does for a class with no
        `__eq__`; refused for a class that defines one (the comparison would have to call it)."""
        cls = ir.dict_vcls(kinds)
        if cls is not None and f"{cls}.__eq__" in self.env:
            raise Skip(getattr(node, "lineno", 0),
                       f"`{_src(node)}`: {what} compares `{cls}` instances, and `{cls}` defines `__eq__`: an AOT program "
                       "calls `__eq__` for a search of a list of instances only (aot/eq)")

    def view_contains(self, node: ast.Compare) -> ir.Expr | None:
        """`x in d.keys()`, `x in d.values()`, `(k, v) in d.items()` (and `not in`), the left operand first; None when
        the right operand is not a view."""
        found = self.view_of(node.comparators[0])
        if found is None:
            return None
        view, dnode = found
        kinds = self.view_kinds(dnode)
        negate = isinstance(node.ops[0], ast.NotIn)
        line = node.lineno
        if view == "keys":
            key = self.key_value(node.left, kinds[0])
            d = self.view_dict(dnode)
            return ir.DictContains(Type.BOOL, self.dict_key(key, kinds[0], node.left, insert=False), d, negate)
        vt = kinds[1]
        if vt is Type.F64 or (isinstance(vt, tuple) and ir.dict_has_float(vt)):
            raise Skip(line, f"`{_src(node)}`: searching values of float tests each by identity first in CPython (a "
                             "NaN equals itself there), which an AOT program does not have (aot/identity)")
        self.inst_identity(kinds, node, "the search")
        if view == "values":
            value = self.dict_value_of(node.left, vt)
            return ir.DictHasValue(Type.BOOL, value, self.view_dict(dnode), negate)
        if not (isinstance(node.left, ast.Tuple) and len(node.left.elts) == 2
                and not any(isinstance(e, ast.Starred) for e in node.left.elts)):
            raise Skip(line, f"`{_src(node)}`: an AOT program searches the items of a dict for a pair `(k, v)` (a "
                             "display or a tuple name)")
        knode, vnode = node.left.elts
        key = self.dict_key(self.key_value(knode, kinds[0]), kinds[0], knode, insert=False)
        value = self.dict_value_of(vnode, vt)
        return ir.DictHasItem(Type.BOOL, key, value, self.view_dict(dnode), negate)

    def not_set(self, kinds: ir.DictKinds, node: ast.AST, what: str) -> None:
        """Refuse `what` of a set (what a dict has and a set has not, or what depends on the order of a set)."""
        if ir.is_set(kinds):
            raise Skip(getattr(node, "lineno", 0), f"`{_src(node)}`: {what}")

    def repr_of(self, e: ir.Expr, node: ast.AST) -> ir.Expr:
        """The repr of a dict or a list of dicts (`ir.DictStr`); a set's is refused (its order is its table's)."""
        if e.type is Type.DICT:
            self.not_set(self.kinds_of(e, node), node, f"the repr of a set lists it in its table's order {SET_ORDER}")
            self.no_inst_repr(self.kinds_of(e, node), node)
        if e.type is Type.DICT_LIST:                        # #443 T1d: and so does a list of sets
            self.not_set(self.list_kinds_of(e, node), node,
                         f"the repr of a set lists it in its table's order {SET_ORDER}")
        return ir.DictStr(Type.STR, e)

    def set_display(self, node: ast.Set) -> ir.Expr:
        """`{e0, e1, ...}`: the elements in order; the kinds wanted where it stands, else those of its elements."""
        want, self.dict_want = self.dict_want, None
        line = node.lineno
        if any(isinstance(e, ast.Starred) for e in node.elts):
            raise Skip(line, "`*` in a set display is not supported in an AOT program")
        if want is not None and not ir.is_set(want):
            raise Skip(line, f"`{_src(node)}` is a set, but a {_dict_name(want)} is wanted here")
        elements = [self.key_value(e, want[0] if want is not None else None) for e in node.elts]
        if want is None:
            kts = {e.type for e in elements}
            kt = next(iter(kts)) if len(kts) == 1 else Type.I64 if kts == {Type.I64, Type.BOOL} else None
            if kt is Type.KEY_TUPLE:
                shapes = {tuple(x.type for x in e.elements) for e in elements}      # type: ignore[attr-defined]
                kt = next(iter(shapes)) if len(shapes) == 1 else None             # type: ignore[assignment]
            if not (kt in ir.DICT_KEYS or isinstance(kt, tuple)):
                raise Skip(line, f"`{_src(node)}`: an AOT set holds ints, strs, bools or tuples of them, of one type")
            want = (kt, Type.NONE)
        elements = [self.dict_key(e, want[0], x, insert=True) for e, x in zip(elements, node.elts)]
        return ir.SetDisplay(Type.DICT, want, tuple(elements))

    def is_keys_view(self, node: ast.expr) -> bool:
        """`node` is a keys() view of a dict (`d.keys()`, a keys view name, a call returning one), tier S2b."""
        found = self.view_of(node) if self.info.aot else None
        return found is not None and found[0] == "keys"

    @staticmethod
    def plain_operand(node: ast.expr) -> bool:
        """`node` runs no code that could change a dict: the only calls in it are `x.keys()` / `x.items()` of a name and
        `set()`."""
        for x in ast.walk(node):
            if isinstance(x, ast.NamedExpr):
                return False
            if isinstance(x, ast.Call) and not (
                    (isinstance(x.func, ast.Attribute) and x.func.attr in ("keys", "items") and not x.args and not x.keywords
                     and isinstance(x.func.value, ast.Name))
                    or (isinstance(x.func, ast.Name) and x.func.id == "set" and not x.args and not x.keywords)):
                return False
        return True

    def items_check(self, node: ast.expr, kinds: ir.DictKinds) -> None:
        """The items of a dict of `kinds` can be the tuples of a set: int, str and bool keys and values (#443 S2)."""
        line = node.lineno
        k, v = kinds
        if v is Type.F64:
            raise Skip(line, f"`{_src(node)}`: the items of a dict of float are tuples that CPython compares by identity "
                             "first (a NaN equals itself there), which an AOT program does not have (aot/identity)")
        if isinstance(v, tuple):
            raise Skip(line, f"`{_src(node)}`: the items of a dict of dicts are unhashable (CPython raises TypeError "
                             "when a set operator makes the set), which an AOT program does not reproduce")
        if isinstance(v, ir.Inst):
            raise Skip(line, f"`{_src(node)}`: the items of a {_dict_name(kinds)} are not a set of tuples in an AOT "
                             "program (a tuple holds ints, strs and bools, not instances)")
        if v is Type.STR_OPT or v is Type.BYTES or k is Type.BYTES or isinstance(k, tuple):
            raise Skip(line, f"`{_src(node)}`: the items of a {_dict_name(kinds)} are not a set of tuples in an AOT "
                             "program yet (a tuple holds ints, strs and bools)")

    def keys_operands(self, node: ast.expr, left: ast.expr, right: ast.expr, what: str) -> tuple[ir.Expr, ir.Expr]:
        """The two operands of a set operator or a comparison of which one is a keys() or an items() view (#443 S2):
        the view is the set of its dict's keys (of its items, `(key, value)` tuples), made where the operand is read
        (CPython's view reads its dict when the operator runs, so an operand that could change the dict in between is
        refused). The other operand is a set of those (a set of tuples for items) or another view of the same sort."""
        line = node.lineno
        found = [self.view_of(left), self.view_of(right)]
        sort = next(f for f in found if f is not None)[0]
        for n, f in zip((left, right), found):
            if f is not None and f[0] != sort:
                raise Skip(line, f"`{_src(node)}` mixes a {sort}() view with a {f[0]}() view: an AOT program takes the "
                                 "set operators and the comparisons of two views of one sort")
        if sort not in ("keys", "items"):
            n0 = left if found[0] is not None else right
            raise Skip(line, _view_misuse(f"`{_src(n0)}`", sort, self.view_kinds(next(f for f in found if f)[1])))
        if not (self.plain_operand(left) and self.plain_operand(right)):
            raise Skip(line, f"`{_src(node)}` has a call in an operand of {what} of a {sort}() view: CPython reads the "
                             "dict when the operator runs, after both operands, which an AOT program does not "
                             "reproduce for a call that could change it (bind the operand to a name first)")
        first = next(f for f in found if f is not None)
        k = self.view_kinds(first[1])
        if sort == "items":
            self.items_check(first[1], k)
            want: ir.DictKinds = ((k[0], k[1]), Type.NONE)           # type: ignore[assignment]
        else:
            want = (k[0], Type.NONE)
        out = []
        for n, f in zip((left, right), found):
            if f is not None:
                kinds = self.view_kinds(f[1])
                if sort == "items":
                    self.items_check(f[1], kinds)
                    e: ir.Expr = ir.DictItems(Type.DICT, ((kinds[0], kinds[1]), Type.NONE),    # type: ignore[arg-type]
                                              self.view_dict(f[1]))
                else:
                    e = ir.DictKeys(Type.DICT, (kinds[0], Type.NONE), self.view_dict(f[1]))
            else:
                e = self.dict_operand(n, want)
            out.append(self.dict_coerce(e, want, n, what))
        return out[0], out[1]

    def view_compare(self, node: ast.Compare) -> ir.Expr:
        """`a == b`, `!=`, `<`, `<=`, `>`, `>=` where an operand is a view (#443 S2): a keys() view with a keys() view
        or a set is a comparison of sets; items() with items() of dicts of the same kinds is `==` / `!=` of the dicts
        (CPython's items view tests each pair by key and value as a dict does); a values() view compares by identity
        in CPython, which an AOT program does not have."""
        line = node.lineno
        left, right = node.left, node.comparators[0]
        op = {ast.Eq: "==", ast.NotEq: "!=", ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">="}[type(node.ops[0])]
        fl, fr = self.view_of(left), self.view_of(right)
        if fl is not None and fr is not None and fl[0] == fr[0] == "items" and op in ("==", "!="):
            ka, kb = self.view_kinds(fl[1]), self.view_kinds(fr[1])
            if ka != kb:
                raise Skip(line, f"`{_src(node)}` compares the items of a {_dict_name(ka)} with those of a "
                                 f"{_dict_name(kb)}, which an AOT program does not do")
            if ir.dict_has_float(ka):
                raise Skip(line, f"`{_src(node)}`: comparing the items of dicts of float tests each pair of values by "
                                 "identity first in CPython (a NaN equals itself there), which an AOT program does "
                                 "not have (aot/identity)")
            self.inst_identity(ka, node, "the comparison of the items")
            return ir.DictCompare(Type.BOOL, self.view_dict(fl[1]), self.view_dict(fr[1]), op == "!=")
        a, b = self.keys_operands(node, left, right, "a comparison")
        return ir.SetCompare(Type.BOOL, op, a, b)

    def set_binop(self, node: ast.BinOp) -> ir.Expr:
        """`a | b`, `a & b`, `a - b`, `a ^ b` of two sets of the same kinds (left, then right); an operand may be a
        keys() view (#443 S2): the result is a set of the keys."""
        op = {ast.BitOr: "|", ast.BitAnd: "&", ast.Sub: "-", ast.BitXor: "^"}.get(type(node.op))
        if op is not None and (self.view_of(node.left) is not None or self.view_of(node.right) is not None):
            a, b = self.keys_operands(node, node.left, node.right, f"`{op}`")
            return ir.SetOp(Type.DICT, op, a, b)
        a = self.value(node.left)
        ka = self.kinds_of(a, node.left) if a.type is Type.DICT else None
        if op is None or ka is None or not ir.is_set(ka):
            raise Skip(node.lineno, f"`{_src(node)}` has no form in an AOT program (`|`, `&`, `-`, `^` of two sets)")
        b = self.dict_coerce(self.dict_operand(node.right, ka), ka, node.right, f"the right operand of `{op}`")
        return ir.SetOp(Type.DICT, op, a, b)

    def set_method_expr(self, func: ast.Attribute, node: ast.Call, kinds: ir.DictKinds) -> ir.Expr:
        """`s.copy()`, `s.union(t)` / intersection / difference / symmetric_difference / issubset / issuperset /
        isdisjoint of one set of the same kinds."""
        line, m, args = node.lineno, func.attr, node.args
        ops = {"union": "|", "intersection": "&", "difference": "-", "symmetric_difference": "^"}
        tests = {"issubset": "<=", "issuperset": ">=", "isdisjoint": "disjoint"}
        if m == "pop":
            raise Skip(line, f"`{_src(node)}` removes the element the set's table gives first {SET_ORDER}")
        if m in SET_STMT_METHODS:
            raise Skip(line, f"uses the result of `{_src(node)}`, which returns None")
        if node.keywords or (m == "copy" and args) or (m != "copy" and len(args) != 1) \
                or m not in ("copy", *ops, *tests):
            raise Skip(line, f"`{_src(node)}`: a set has {m}() only as copy() and the one-set forms of union, "
                             "intersection, difference, symmetric_difference, issubset, issuperset and isdisjoint "
                             "in an AOT program")
        s = self.value(func.value)
        if m == "copy":
            return ir.DictCopy(Type.DICT, kinds, s)
        t = self.dict_coerce(self.dict_operand(args[0], kinds), kinds, args[0], f"the argument of {m}()")
        if m in ops:
            return ir.SetOp(Type.DICT, ops[m], s, t)
        return ir.SetCompare(Type.BOOL, tests[m], s, t)

    def set_method_stmt(self, call: ast.Call, kinds: ir.DictKinds) -> list[ir.Stmt]:
        """`s.add(x)`, `s.discard(x)`, `s.remove(x)`, `s.clear()`, `s.update(t)` as statements (the set, then the
        argument)."""
        func = call.func
        assert isinstance(func, ast.Attribute)
        line, m, args = call.lineno, func.attr, call.args
        want = 0 if m == "clear" else 1
        if call.keywords or len(args) != want:
            raise Skip(line, f"set.{m}() takes {want} argument(s) in an AOT program")
        s = self.value(func.value)
        self.impure = True
        self.hoist_ok = False
        if m == "clear":
            return self.take() + [ir.DictClear(s)]
        if m == "update":
            other = self.dict_coerce(self.dict_operand(args[0], kinds), kinds, args[0], "the argument of update()")
            return self.take() + [ir.DictUpdate(s, other)]
        key = self.dict_key(self.key_value(args[0], kinds[0]), kinds[0], args[0], insert=m == "add")
        if m == "add":
            return self.take() + [ir.SetAdd(s, key)]
        return self.take() + [ir.SetRemove(s, key, m == "discard")]

    def dict_display(self, node: ast.Dict) -> ir.Expr:
        """`{k0: v0, ...}`: keys and values lowered in CPython's order (k0, v0, k1, v1, ...). Its kinds are the ones
        wanted where it stands (`self.dict_want`: an annotated or typed local, a parameter, a return), else those of
        its items; `{}` with nothing wanted is a dict of int to int (it is only printed, compared or measured)."""
        want, self.dict_want = self.dict_want, None
        line = node.lineno
        keys: list[ir.Expr] = []
        values: list[ir.Expr] = []
        for k, v in zip(node.keys, node.values):
            if k is None:
                raise Skip(line, "`**` in a dict display is not supported in an AOT program")
            keys.append(self.key_value(k, want[0] if want is not None else None))
            values.append(self.dict_operand(v, self.dict_value_kinds(want)))
        if not keys:
            return ir.DictDisplay(Type.DICT, want or (Type.I64, Type.I64), (), ())
        if want is None:
            kts = {e.type for e in keys}
            kt = next(iter(kts)) if len(kts) == 1 else Type.I64 if kts == {Type.I64, Type.BOOL} else None
            if kt is Type.KEY_TUPLE:                                    # tuple keys: all of one shape
                shapes = {tuple(x.type for x in e.elements) for e in keys}          # type: ignore[attr-defined]
                kt = next(iter(shapes)) if len(shapes) == 1 and all(
                    t in ir.DICT_KEYS for t in next(iter(shapes))) else None       # type: ignore[assignment]
            vts = {Type.STR_OPT if isinstance(e, ir.Const) and e.value is None else e.type for e in values}
            vt = (next(iter(vts)) if len(vts) == 1 else Type.STR_OPT if vts == {Type.STR, Type.STR_OPT} else None)
            if vt is Type.DICT:                                         # dicts as values: all of one kinds
                inner = {self.kinds_of(e, v) for e, v in zip(values, node.values)}
                vt = next(iter(inner)) if len(inner) == 1 else None    # type: ignore[assignment]
            if not (kt in ir.DICT_KEYS or isinstance(kt, tuple)) or not (vt in ir.DICT_VALUES or isinstance(vt, tuple)):
                raise Skip(line, f"`{_src(node)}` holds keys of type "
                                 + " and ".join(sorted(TYPE_NAME.get(t, t.value) for t in kts)) + " and values of type "
                                 + " and ".join(sorted(TYPE_NAME.get(t, t.value) for t in vts))
                                 + ": an AOT dict has int, str or bool keys and int, float, bool, str, `str | None` or "
                                   "dict values, each of one type (CPython keeps every object as it is)")
            want = (kt, vt)
        keys = [self.dict_key(e, want[0], k, insert=True) for e, k in zip(keys, node.keys)]     # type: ignore[arg-type]
        values = [self.dict_value(e, want[1], v) for e, v in zip(values, node.values)]   # type: ignore[arg-type]
        return ir.DictDisplay(Type.DICT, want, tuple(keys), tuple(values))

    def dict_compare(self, node: ast.Compare) -> ir.Expr:
        """`a == b` / `a != b` of two dicts of the same kinds (a display takes the other side's kinds)."""
        line = node.lineno
        left_node, right_node = node.left, node.comparators[0]
        if isinstance(left_node, ast.Dict) and not isinstance(right_node, ast.Dict) and not left_node.keys:
            a = None
        else:
            a = self.value(left_node)
        if a is not None and a.type is Type.DICT:
            b = self.dict_operand(right_node, self.kinds_of(a, left_node))
        else:
            b = self.value(right_node)
        if a is None:                       # `{} == d`: the empty display takes the kinds of d (it is evaluated first)
            if b.type is not Type.DICT:
                raise Skip(line, f"`{_src(node)}` compares a dict with a {TYPE_NAME.get(b.type, b.type.value)}")
            a = ir.DictDisplay(Type.DICT, self.kinds_of(b, right_node), (), ())
        if a.type is not Type.DICT or b.type is not Type.DICT:
            other = b if a.type is Type.DICT else a
            raise Skip(line, f"`{_src(node)}` compares a dict with a {TYPE_NAME.get(other.type, other.type.value)}, "
                             "which an AOT program does not do")
        ka, kb = self.kinds_of(a, left_node), self.kinds_of(b, right_node)
        if ka != kb:
            raise Skip(line, f"`{_src(node)}` compares a {_dict_name(ka)} with a {_dict_name(kb)}, which an AOT "
                             "program does not do")
        if ir.dict_has_float(ka):
            raise Skip(line, f"`{_src(node)}`: comparing dicts of float tests each pair of values by identity first in "
                             "CPython (a NaN equals itself there), which an AOT program does not have (aot/identity)")
        self.inst_identity(ka, node, "the comparison of the dicts")
        return ir.DictCompare(Type.BOOL, a, b, isinstance(node.ops[0], ast.NotEq))

    def dict_method_expr(self, func: ast.Attribute, node: ast.Call) -> ir.Expr:
        """`d.get(k)`, `d.get(k, x)`, `d.pop(k)`, `d.pop(k, x)`, `d.setdefault(k, x)`, `d.copy()` of a dict name."""
        line = node.lineno
        m, args = func.attr, node.args
        d = self.value(func.value)
        kt, vt = self.kinds_of(d, func.value)
        if m == "copy":
            if args:
                raise Skip(line, "copy() takes no argument")
            return ir.DictCopy(Type.DICT, (kt, vt), d)
        if m in ("keys", "values", "items"):
            raise Skip(line, _view_misuse(f"`{_src(node)}`", m, (kt, vt)))
        if m in ("update", "clear"):
            raise Skip(line, f"uses the result of `{_src(node)}`, which returns None")
        if m == "popitem":
            raise Skip(line, f"`{_src(node)}` returns a tuple, which an AOT program unpacks into two names "
                             "(`k, v = d.popitem()`), binds to a tuple name or returns from a function declared "
                             "`-> tuple[K, V]`")
        if m == "get":
            if len(args) not in (1, 2):
                raise Skip(line, "get() takes one or two arguments")
            key = self.dict_key(self.key_value(args[0], kt), kt, args[0], insert=False)
            if len(args) == 2:
                return ir.DictGet(ir.dict_vtype(vt), d, key, self.dict_value_of(args[1], vt), get=True,
                                  cls=ir.dict_vcls((kt, vt)))
            if isinstance(vt, ir.Inst):             # #443: `C | None`, None when the key is absent
                return ir.DictGet(Type.OBJ, d, key, None, get=True, cls=vt.cls)
            if vt not in (Type.STR, Type.STR_OPT):
                raise Skip(line, f"`{_src(node)}` is None when the key is absent, and the values of this dict are "
                                 f"{_vname(vt)}: annotate the dict where it is bound (`d: dict[str, int]`), or give a "
                                 "default (`.get(k, default)`)")
            return ir.DictGet(Type.STR_OPT, d, key, None, get=True)
        if m == "pop":
            if len(args) not in (1, 2):
                raise Skip(line, "pop() takes one or two arguments")
            key = self.dict_key(self.key_value(args[0], kt), kt, args[0], insert=False)
            dflt = self.dict_value_of(args[1], vt) if len(args) == 2 else None
            self.impure = True
            self.hoist_ok = False
            return ir.DictPop(ir.dict_vtype(vt), d, key, dflt, cls=ir.dict_vcls((kt, vt)))
        assert m == "setdefault"
        if len(args) == 1 and vt is Type.STR_OPT:
            args = [*args, ast.copy_location(ast.Constant(value=None), node)]
        if len(args) != 2:
            raise Skip(line, f"`{_src(node)}`: setdefault() takes a key and a default in an AOT program (the default "
                             f"None is not a {_vname(vt)})")
        key = self.dict_key(self.key_value(args[0], kt), kt, args[0], insert=True)
        dflt = self.dict_value_of(args[1], vt)
        self.impure = True
        self.hoist_ok = False
        return ir.DictSetDefault(ir.dict_vtype(vt), d, key, dflt, cls=ir.dict_vcls((kt, vt)))

    def dict_method_stmt(self, call: ast.Call, target: ast.Tuple | ast.List | None = None) -> list[ir.Stmt]:
        """`d.update(other)` (a dict of the same kinds), `d.clear()` and `d.popitem()` as statements, and
        `k, v = d.popitem()` (`target`)."""
        func = call.func
        assert isinstance(func, ast.Attribute)
        line = call.lineno
        if target is not None and not (len(target.elts) == 2 and isinstance(target.elts[1], ast.Name)
                                       and _names_target(target.elts[0])):
            raise Skip(line, f"`{_src(target)} = {_src(call)}`: an AOT program unpacks the item into two names "
                             "(`k, v = d.popitem()`; a tuple key into a name per element)")
        d = self.value(func.value)
        kinds = self.kinds_of(d, func.value)
        self.not_set(kinds, call, f"a set has no {func.attr}() here (`pop()` gives the first element of its table "
                                  f"{SET_ORDER})")
        self.impure = True
        self.hoist_ok = False
        if func.attr == "popitem":
            if call.args or call.keywords:
                raise Skip(line, "popitem() takes no argument")
            key_var: object = None
            value_var = None
            pairs: list[tuple[str, object]] = []
            if target is not None:
                key_var, pairs = self.bind_targets(target.elts[0], kinds[0], line)
                value_var = target.elts[1].id                                 # type: ignore[attr-defined]
                pairs.append((value_var, kinds[1]))
                if len({n for n, _ in pairs}) != len(pairs):
                    raise Skip(line, f"`{_src(target)} = {_src(call)}` binds one name twice")
            for var, want in pairs:
                if var in self.arrays or var in self.params:
                    raise Skip(line, f"`{var}` is a list or a parameter, but `{_src(call)}` binds a {_vname(want)}")
                self.check_bound(var, self.local_type(var, line), want, f"`{_src(call)}` of a {_dict_name(kinds)}",
                                 line)
                if want is Type.I64 and var in self.acc_vars and not self.dead:
                    self.found_bounds[var] = _join(self.found_bounds.get(var), TOP)
                self.refined.pop(var, None)
                self.not_none.discard(var)
            return self.take() + [ir.DictPopItem(kinds, d, key_var, value_var)]   # type: ignore[arg-type]
        if func.attr == "clear":
            if call.args:
                raise Skip(line, "clear() takes no argument")
            return self.take() + [ir.DictClear(d)]
        if len(call.args) != 1:
            raise Skip(line, "update() takes one dict in an AOT program")
        other = self.dict_coerce(self.dict_operand(call.args[0], kinds), kinds, call.args[0], "the argument of update()")
        return self.take() + [ir.DictUpdate(d, other)]

    def check_bound(self, var: str, t: Type, want: Type | ir.DictKinds, what: str, line: int) -> None:
        """`var`, a local of type `t`, is bound to a key or a value of the type `want` (a dict of those kinds)."""
        if t is not ir.dict_vtype(want) or (isinstance(want, tuple) and self.name_kinds(var) != want):
            got = _dict_name(self.name_kinds(var)) if t is Type.DICT else TYPE_NAME.get(t, t.value)
            raise Skip(line, f"`{var}` is {got}, but {what} binds a {_vname(want)} there")

    def for_dict(self, node: ast.For) -> list[ir.Stmt] | None:
        """`for k in d`, `for k in d.keys()`, `for v in d.values()`, `for k, v in d.items()` (`ir.ForDict`); None when
        the loop is not over a dict."""
        it, line = node.iter, node.lineno
        view = "keys"
        if isinstance(it, ast.Call) and isinstance(it.func, ast.Attribute) and it.func.attr in ("keys", "values", "items") \
                and self.node_dict_kinds(it.func.value) is not None:
            if it.args or it.keywords:
                raise Skip(line, f"{it.func.attr}() takes no argument")
            view, it = it.func.attr, it.func.value
        elif (named := self.view_name(it)) is not None:
            view = named                                            # tier S2b: `for k in ks` of a view local
        elif (f := self.view_call(it)) is not None:
            view = f.return_view or "keys"                          # ... and of a function that returns a view
        elif not self.is_dict_node(it):
            return None
        if view == "items":
            if not (isinstance(node.target, ast.Tuple) and len(node.target.elts) == 2
                    and isinstance(node.target.elts[1], ast.Name) and _names_target(node.target.elts[0])):
                raise Skip(line, f"`for {_src(node.target)} in {_src(node.iter)}`: an AOT program unpacks each item into "
                                 "two names (`for k, v in d.items()`; a tuple key into a name per element)")
            key_t, value_t = node.target.elts[0], node.target.elts[1]
        elif view == "keys" and _names_target(node.target):
            key_t, value_t = node.target, None
        elif view == "values" and isinstance(node.target, ast.Name):
            key_t, value_t = None, node.target
        else:
            raise Skip(line, f"loop target `{_src(node.target)}` is not supported (a name; a tuple key into a name per "
                             "element)")
        d = self.view_dict(it)
        kinds = self.kinds_of(d, it)
        ordered = getattr(node, "tp_sorted_after", False)       # (#695: the loop `sorted(s)` means, sorted after it)
        if not ordered:
            self.not_set(kinds, node.iter, f"a loop over a set visits it in its table's order {SET_ORDER}")
        key_var, pairs = self.bind_targets(key_t, kinds[0], line) if key_t is not None else (None, [])
        value_var = value_t.id if isinstance(value_t, ast.Name) else None
        if value_var is not None:
            pairs.append((value_var, kinds[1]))
        names = [n for n, _ in pairs]
        if len(set(names)) != len(names):
            raise Skip(line, f"`for {_src(node.target)} in ...` binds one name twice")
        for var, want in pairs:
            if var in self.arrays or var in self.params:
                raise Skip(line, f"loop variable `{var}` is a list or a parameter")
            t = self.types.get(var) or self.local_type(var, line)
            if t is Type.OBJ:       # nothing but the loop binds it (Pyrefly gives a loop target no type)
                self.types[var] = t = ir.dict_vtype(want)
                if isinstance(want, tuple):
                    self.dict_locals[var] = want
            self.check_bound(var, t, want, f"this loop over a {_dict_name(kinds)}", line)
            if isinstance(want, ir.Inst):           # #443: the value variable of a loop over a dict of instances
                if self.cls_of_name(var)[0] not in (None, want.cls):
                    raise Skip(line, f"loop variable `{var}` is not a `{want.cls}`, but this loop over a "
                                     f"{_dict_name(kinds)} binds `{want.cls}` instances")
                self.loop_cls[var] = want.cls
        pre = self.take()
        killed = _stored_names(node.body) | set(names)
        head = {k: v for k, v in self.refined.items() if k not in killed}
        self.refined = head
        self.not_none -= killed
        if isinstance(kinds[1], ir.Inst) and value_var is not None:
            self.not_none.add(value_var)            # a value of a dict of instances is never None
        body = self.block(node.body)
        self.refined = dict(head)
        self.not_none -= killed
        return pre + [ir.ForDict(kinds, d, key_var, value_var, body, ordered and ir.is_set(kinds))]

    @staticmethod
    def bind_targets(target: ast.expr, kt: object, line: int) -> tuple[object, list[tuple[str, object]]]:
        """The key target of a loop or of `popitem`: a name (key_var a str), or for a tuple key a tuple of names, one
        per element (key_var a tuple); with the (name, type) pairs it binds."""
        if isinstance(kt, tuple):
            if not (isinstance(target, (ast.Tuple, ast.List)) and len(target.elts) == len(kt)
                    and all(isinstance(e, ast.Name) for e in target.elts)):
                raise Skip(line, f"`{_src(target)}` takes a {_kname(kt)} key: an AOT program binds a tuple key to a "
                                 "tuple name or to one name per element")
            names = tuple(e.id for e in target.elts)                         # type: ignore[attr-defined]
            return names, list(zip(names, kt))
        if not isinstance(target, ast.Name):
            raise Skip(line, f"`{_src(target)}` takes a {_kname(kt)} key, which is bound to one name")  # type: ignore
        return target.id, [(target.id, kt)]

    # --- AOT mode, tier S2a: the methods of a list[float] / list[int] (design 4.3.2) ---

    def field_list_receiver(self, call: ast.Call) -> ast.Call | None:
        """AOT mode, tier S2a: `obj.field.m(...)` where `obj.field` is a list field: the list is held by a temporary
        for the call (CPython's bound method holds it, so rebinding the field inside the call frees nothing in use),
        and the call is rewritten to name that temporary. None when the receiver is not a list field."""
        func = call.func
        if not (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Attribute)):
            return None
        fg = self.field_get(func.value)
        if fg is None or fg.type not in (Type.OBJ_LIST, *STR_LISTS, Type.DICT_LIST, *ir.LIST_LISTS, *ir.ARRAYS):
            return None
        held = self.temp(fg)
        if fg.type in ir.ARRAYS:
            self.arrays[held.name] = fg.type        # #443: `self.nums.append(v)` of a list[int] field
        if fg.type is Type.OBJ_LIST:
            self.list_cls[held.name] = self.list_cls_of(fg, func.value)
        new_func = ast.copy_location(ast.Attribute(value=ast.copy_location(ast.Name(id=held.name, ctx=ast.Load()),
                                                                           func.value), attr=func.attr, ctx=ast.Load()),
                                     func)
        return ast.copy_location(ast.Call(func=new_func, args=call.args, keywords=call.keywords), call)

    def list_make(self, node: ast.expr, want: Type) -> ir.Expr | None:
        """AOT mode, tier S2a: `a + b`, `a * n` / `n * a`, `a[i:j:k]` and `list(a)` of list names of type `want`, as a
        new list (ir.ListConcat / ListRepeat / ListSlice; `list(a)` of a list[float] / list[int] is a CopyArray).
        None when `node` is none of these."""
        def lst(x: ast.expr) -> str | None:
            return x.id if (isinstance(x, ast.Name) and self.is_list_name(x.id)
                            and self.list_type(x.id) == want) else None

        def an_int(x: ast.expr, what: str) -> ir.Expr:
            return self.list_index_arg(x, what)

        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add) and lst(node.left) and lst(node.right):
            return ir.ListConcat(want, lst(node.left), lst(node.right))          # type: ignore[arg-type]
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add) and want in (*ir.ARRAYS, *STR_LISTS) \
                and self.listish(node.left, want) and self.listish(node.right, want):
            # tier S2c: an operand that is not a list name (a display, a slice, a call, another sum) is evaluated
            # into a temporary, left to right as CPython evaluates them, and the two are concatenated by name
            ok = self.hoist_ok          # (the left operand's own lowering does not stop the right one being held)

            def side(x: ast.expr) -> str:
                name = lst(x)
                if name is not None:
                    return name
                if not ok:
                    raise Skip(getattr(x, "lineno", 0), f"`{_src(x)}` cannot be held in a temporary here (part of "
                                                        "the statement before it must run first); bind it to a name "
                                                        "in a statement of its own")
                if want in ir.ARRAYS:
                    e = self.array_expr(x, want, "an operand of a list concatenation")
                else:
                    e = self.value(x)
                    if e.type != want:
                        raise Skip(getattr(x, "lineno", 0), f"`{_src(x)}` is {TYPE_NAME[e.type]}, but an operand "
                                                            f"of a list concatenation is {TYPE_NAME[want]}")
                held = self.temp(e)
                self.hoist_ok = ok
                if want in ir.ARRAYS:
                    self.arrays[held.name] = want
                return held.name
            left = side(node.left)
            return ir.ListConcat(want, left, side(node.right))
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult):
            if lst(node.left) and not isinstance(node.right, ast.List):
                return ir.ListRepeat(want, lst(node.left), an_int(node.right, "the count of a list repeat"))  # type: ignore[arg-type]
            if lst(node.right) and not isinstance(node.left, ast.List):
                return ir.ListRepeat(want, lst(node.right), an_int(node.left, "the count of a list repeat"),   # type: ignore[arg-type]
                                     count_first=True)
        if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Slice) and lst(node.value):
            sl = node.slice
            if want not in STR_LISTS and sl.lower is None and sl.upper is None and sl.step is None:
                return None                                  # `a[:]` of an array: the CopyArray path
            bounds = [None if b is None else an_int(b, "a bound of a list slice") for b in (sl.lower, sl.upper, sl.step)]
            return ir.ListSlice(want, lst(node.value), *bounds)                  # type: ignore[arg-type]
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "list" \
                and self.builtin("list") and not node.keywords and len(node.args) == 1 and lst(node.args[0]):
            src = lst(node.args[0])
            if want in STR_LISTS:
                return ir.ListSlice(want, src, None, None, None)                  # type: ignore[arg-type]
            return ir.CopyArray(want, src)                                        # type: ignore[arg-type]
        return None

    def listish(self, x: ast.expr, want: Type) -> bool:
        """`x` is, by its form, a list of type `want` (tier S2c, an operand of a list concatenation): a list name, a
        list display or comprehension, a slice or a repeat of one, a call of a program function returning one, or
        a sum of such."""
        if isinstance(x, ast.Name):
            return self.is_list_name(x.id) and self.list_type(x.id) == want
        if isinstance(x, (ast.List, ast.ListComp)):
            return True
        if isinstance(x, ast.Subscript) and isinstance(x.slice, ast.Slice):
            return self.listish(x.value, want)
        if isinstance(x, ast.BinOp) and isinstance(x.op, ast.Add):
            return self.listish(x.left, want) and self.listish(x.right, want)
        if isinstance(x, ast.BinOp) and isinstance(x.op, ast.Mult):
            return self.listish(x.left, want) or self.listish(x.right, want)
        if isinstance(x, ast.Call) and isinstance(x.func, ast.Name) and not self.is_local(x.func.id) \
                and x.func.id in self.env:
            return self.env[x.func.id].returns == want
        return False

    def slice_bounds(self, sl: ast.Slice) -> list[ir.Expr | None]:
        return [None if b is None else self.list_index_arg(b, "a bound of a list slice")
                for b in (sl.lower, sl.upper, sl.step)]

    def list_delete(self, node: ast.Delete) -> list[ir.Stmt]:
        """`del a[i]` / `del a[i:j:k]` of list names (tier S2a), one target after the other, as CPython deletes them."""
        out: list[ir.Stmt] = []
        for t in node.targets:
            if isinstance(t, ast.Subscript) and not isinstance(t.slice, ast.Slice) \
                    and self.node_dict_kinds(t.value) is not None:
                d = self.value(t.value)
                self.not_set(self.kinds_of(d, t.value), t, "a set does not support item deletion (TypeError in CPython)")
                kt = self.kinds_of(d, t.value)[0]
                key = self.dict_key(self.key_value(t.slice, kt), kt, t.slice, insert=False)
                self.impure = True                                      # tier S2b: `del d[k]`
                self.hoist_ok = False
                out += self.take() + [ir.DictDelete(d, key)]
                continue
            if isinstance(t, ast.Name) and self.is_local(t.id) and t.id in self.params or (
                    isinstance(t, ast.Name) and t.id in self.bindings):
                # tier D1 (#443): `del x` of a local that holds a class instance: the name is emptied, then its value released.
                # Lowered as an assignment of None that the emitter reads as an unbind (the name must not be read again:
                # the emitter checks every later read of it in the function)
                cls, _ = self.cls_of_name(t.id)
                if cls is None:
                    raise Skip(node.lineno, f"`del {t.id}` is outside the AOT mode (only a name that holds an instance of "
                                            "a compiled class)")
                out.append(ir.Assign(t.id, ir.Const(Type.OBJ, None), unbind=True))
                continue
            if not (isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name) and self.is_list_name(t.value.id)):
                raise Skip(node.lineno, f"`del {_src(t)}` is outside the AOT mode (only `del a[i]` and `del a[i:j]` of "
                                        "a list, and `del x` of a name that holds an instance)")
            array = t.value.id
            self.hoist_ok = False
            self.list_effect(array)
            if isinstance(t.slice, ast.Slice):
                d = ir.ListDelete(array, None, *self.slice_bounds(t.slice), is_slice=True)
            else:
                d = ir.ListDelete(array, self.list_index_arg(t.slice, f"the index deleted from `{array}`"))
            out += self.take() + [d]
        return out

    def list_str(self, node: ast.expr) -> ir.Expr | None:
        """`a` (a list[float] / list[int] name) where its str is wanted: print, str(), repr(), an f-string field; the
        str and the repr of a list are the same text (tier S2a). None for anything else."""
        if self.info.aot and isinstance(node, ast.Name) and node.id in self.arrays:
            return ir.ListStr(Type.STR, node.id)
        if self.array_field(node) is not None:
            return ir.ListStr(Type.STR, self.held_field(node))  # #443: `print(obj.nums)`  # type: ignore[arg-type]
        if self.info.aot and self.row_of(node) is not None \
                and ir.ROW_TYPE[self.list_type(self.row_of(node)[0])] not in STR_LISTS:  # (a str row: a value)
            return ir.ListStr(Type.STR, self.held_row(node))     # tier S2c: `print(m[i])`, the row
        if self.info.aot and isinstance(node, ast.Name) and self.is_local(node.id) \
                and self.local_type(node.id, 0) in ir.LIST_LISTS:
            return ir.ListStr(Type.STR, node.id)                # tier S2c: a list of lists
        return None

    def is_list_name(self, name: str) -> bool:
        """AOT mode, tier S2a: `name` holds a list whose methods the AOT mode has: a list[float] / list[int] (an
        array), a list[str] (a STR_LIST value) or a list[C] (an OBJ_LIST value) local or parameter."""
        if name in self.arrays:
            return True
        return self.info.aot and self.is_local(name) and self.local_type(name, 0) in (*STR_LISTS, Type.OBJ_LIST,
                                                                                    Type.DICT_LIST, *ir.LIST_LISTS)

    def list_type(self, array: str) -> Type:
        if array in self.arrays:
            return self.arrays[array]
        return self.local_type(array, 0)

    def list_elem(self, array: str) -> Type:
        t = self.list_type(array)
        return {Type.F64_ARRAY: Type.F64, Type.STR_LIST: Type.STR, Type.STR_OPT_LIST: Type.STR_OPT, Type.BYTES_LIST: Type.BYTES,
                Type.OBJ_LIST: Type.OBJ, Type.DICT_LIST: Type.DICT, Type.BOOL_ARRAY: Type.BOOL,
                **ir.ROW_TYPE}.get(t, Type.I64)

    def obj_list_cls(self, name: str) -> str | None:
        """The element class of the list[C] local or parameter `name`."""
        if name in self.params:
            p = self.params[name]
            return p.cls if isinstance(p, ir.Param) and p.type is Type.OBJ_LIST else None
        if self.local_type(name, 0) is Type.OBJ_LIST:
            return self.list_cls.get(name)
        return None

    def list_cls_of(self, e: ir.Expr, node: ast.AST) -> str:
        """The element class of the list[C] value `e`."""
        cls = None
        if isinstance(e, ir.Local):
            cls = self.obj_list_cls(e.name)
        elif isinstance(e, ir.ObjListDisplay):
            cls = e.cls
        elif isinstance(e, ir.FieldGet):
            fd = next((f for f in self.info.classes[e.cls].field_decls if f.name == e.field), None)
            cls = fd.cls if fd is not None else None
        elif isinstance(e, ir.Call):
            callee = self.env.get(e.function)
            cls = getattr(callee, "return_cls", None)
        if cls is None:
            raise Skip(getattr(node, "lineno", 0), f"the class of the items of `{_src(node)}` is not known")
        return cls

    def cls_of_expr(self, e: ir.Expr) -> str | None:
        """AOT mode: the compiled class of the instance `e` (a class local, a new object, a field, a call result, an
        element of a list[C]), or None."""
        if isinstance(e, ir.Local) and e.type is Type.OBJ:
            return self.cls_of_name(e.name)[0]
        if isinstance(e, ir.New):
            return e.cls
        if isinstance(e, ir.ObjListIndex):
            return e.cls
        if isinstance(e, (ir.DictGet, ir.DictPop, ir.DictSetDefault)) and e.type is Type.OBJ:
            return e.cls                            # #443: a value of a dict of instances
        if isinstance(e, ir.ListPop) and e.type is Type.OBJ:
            return self.obj_list_cls(e.array)
        if isinstance(e, ir.FieldGet) and e.type is Type.OBJ:
            fd = next((f for f in self.info.classes[e.cls].field_decls if f.name == e.field), None)
            return fd.cls if fd is not None else None
        if isinstance(e, ir.Call):
            callee = self.env.get(e.function)
            return getattr(callee, "return_cls", None)
        return None

    def list_item(self, array: str, node: ast.expr, what: str) -> ir.Expr:
        """An item stored into `array`: its element type exactly (an int stored into a list of float stays an int in
        CPython, so it has no AOT form, as for `a[i] = v`); for a list[C], an instance of C."""
        if self.list_type(array) in ir.LIST_LISTS:
            row = ir.ROW_TYPE[self.list_type(array)]
            return ir.Local(row, self.row_name(node, row))       # tier S2c: a row, shared by the list
        if self.list_type(array) is Type.DICT_LIST:
            kinds = self.name_kinds(array)                  # tier S2b: a dict of the list's kinds exactly
            return self.dict_coerce(self.dict_operand(node, kinds), kinds, node, what)
        if self.list_type(array) is Type.OBJ_LIST:
            e = self.value(node)
            want = self.obj_list_cls(array)
            if e.type is not Type.OBJ or self.cls_of_expr(e) != want:
                raise Skip(node.lineno, f"{what} `{_src(node)}` is not known to be a `{want}` instance (a list[{want}] "
                                        "holds only those)")
            return e
        return self.coerce(self.value(node), self.list_elem(array), node, what)

    def tuple_index(self, node: ast.Call) -> ir.Expr:
        """`t[i]` of a split tuple: the marker call `tuples.TUPLE_INDEX(i, t__0, t__1, ...)` the tuple pass wrote."""
        index = self.list_index_arg(node.args[0], "the index")
        elements = tuple(self.value(a) for a in node.args[1:])
        kind = elements[0].type
        if any(x.type != kind for x in elements) or (kind not in ir.SCALARS and kind is not Type.STR):
            raise Skip(node.lineno, f"a variable index into a tuple of {TYPE_NAME.get(kind, kind.value)} elements has "
                                    "no form in an AOT program")
        return ir.TupleIndex(kind, index, elements)

    def list_index_arg(self, node: ast.expr, what: str) -> ir.Expr:
        e = self.value(node)
        if e.type is Type.BOOL:
            e = ir.BoolToInt(Type.I64, e)
        if e.type is not Type.I64:
            raise Skip(node.lineno, f"{what} `{_src(node)}` is {TYPE_NAME.get(e.type, e.type.value)}, not an int")
        return e

    def list_sort_stmt(self, node: ast.Call) -> list[ir.Stmt]:
        """`a.sort()`, `a.sort(reverse=r)` (tier S2c): CPython's listsort of a list of int, float or str; the reverse
        value is evaluated first, as an argument is."""
        func = node.func
        assert isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)
        array, line = func.value.id, node.lineno
        if node.args:
            raise Skip(line, f"`{_src(node)}`: list.sort() takes no positional argument")
        reverse: ir.Expr = ir.Const(Type.BOOL, False)
        for k in node.keywords:
            if k.arg == "key":
                raise Skip(line, f"`{_src(node)}`: list.sort(key=...) is not in the AOT mode yet")
            if k.arg != "reverse":
                raise Skip(line, f"`{_src(node)}`: list.sort() takes no keyword `{k.arg}`")
            reverse = self.value(k.value)
            if reverse.type is not Type.BOOL:
                raise Skip(line, f"`{_src(node)}`: reverse= is a bool in an AOT program, not "
                                 f"{TYPE_NAME.get(reverse.type, reverse.type.value)}")
        t = self.list_type(array)
        # (#443 S2: a list[bytes] sorts by its code points, which are the bytes: bytes order)
        if t not in (Type.I64_ARRAY, Type.F64_ARRAY, Type.STR_LIST, Type.BOOL_ARRAY, Type.BYTES_LIST):
            raise Skip(line, f"`{_src(node)}`: `{array}` is a {TYPE_NAME.get(t, t.value)}; an AOT program sorts a list "
                             "of int, float or str (a None item, or a class instance, has no order in CPython)")
        self.hoist_ok = False
        self.list_effect(array)
        return self.take() + [ir.ListSort(array, reverse)]

    def tuple_lock_stmt(self, node: ast.Call) -> list[ir.Stmt]:
        """`TLOCK(a0, a1, ...)` / `TUNLOCK(...)` around an operation on lists of tuples another thread may reach, or
        `OLOCK(o)` / `OUNLOCK(o)` around the element fields of a list of tuples field (tier T1c, tuples.py)."""
        name = node.func.id                                                 # type: ignore[attr-defined]
        assert node.args and all(isinstance(a, ast.Name) for a in node.args)
        names = tuple(a.id for a in node.args)                              # type: ignore[attr-defined]
        return [ir.TupleLock(names, obj=name in (tuples.OLOCK, tuples.OUNLOCK),
                             acquire=name in (tuples.TLOCK, tuples.OLOCK), other_path=name == tuples.TUNLOCK_ELSE)]

    def keyed_sort_stmt(self, node: ast.Call) -> list[ir.Stmt]:
        """`KEYSORT(keys, reverse, a0, a1, ...)` (tier S2c, comprehensions.py): the keys computed, the lists `a0`, ...
        sorted by them (one list, or the element lists of a list of tuples)."""
        line = node.lineno
        keys, rev, *lists = node.args
        kn = keys.elts if isinstance(keys, ast.Tuple) else [keys]
        assert kn and all(isinstance(k, ast.Name) for k in kn) and lists and all(isinstance(a, ast.Name) for a in lists)
        # (#443 S2: a list[bool] column holds 0 and 1, ordered as CPython orders False and True)
        allowed = (Type.I64_ARRAY, Type.STR_LIST, Type.BOOL_ARRAY) if len(kn) > 1 or isinstance(keys, ast.Tuple) \
            else (Type.I64_ARRAY, Type.F64_ARRAY, Type.STR_LIST, Type.BOOL_ARRAY)
        for k in kn:
            kt = self.list_type(k.id)                                       # type: ignore[attr-defined]
            if kt not in allowed:
                raise Skip(line, f"the keys of a sort are {TYPE_NAME.get(kt, kt.value)}; an AOT program sorts by int, "
                                 "float or str keys, or tuples of int and str")
        reverse = self.value(rev)
        if reverse.type is not Type.BOOL:
            raise Skip(line, f"reverse= is a bool in an AOT program, not {TYPE_NAME.get(reverse.type, reverse.type.value)}")
        names = tuple(a.id for a in lists)                                  # type: ignore[attr-defined]
        for a in names:
            if not self.is_list_name(a):
                raise Skip(line, f"`{a}` is sorted by a key, but it is not a list the AOT mode holds")
        self.hoist_ok = False
        for a in names:
            self.list_effect(a)
        return self.take() + [ir.ListSortKeyed(tuple(k.id for k in kn), reverse, names)]  # type: ignore[attr-defined]

    def list_method_stmt(self, node: ast.Call) -> list[ir.Stmt]:
        """`a.append(v)`, `a.insert(i, v)`, `a.extend(b)`, `a.clear()`, `a.reverse()`, `a.remove(v)` as statements."""
        func = node.func
        assert isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)
        array, m, args, line = func.value.id, func.attr, node.args, node.lineno
        if m == "extend" and len(args) == 1 and self.array_field(args[0]) is not None:
            # #443: `a.extend(obj.nums)`: the field's list, held in a hidden name
            args = [ast.copy_location(ast.Name(id=self.held_field(args[0]), ctx=ast.Load()), args[0])]  # type: ignore[arg-type]
        want = {"append": 1, "insert": 2, "extend": 1, "clear": 0, "reverse": 0, "remove": 1}[m]
        if node.keywords or len(args) != want:
            raise Skip(line, f"`{_src(node)}`: list.{m}() takes {want} positional argument(s) in an AOT program")
        self.hoist_ok = False
        self.list_effect(array)
        what = f"the item given to `{array}.{m}`"
        if m == "append":
            out: ir.Stmt = ir.ListAppend(array, self.list_item(array, args[0], what))
        elif m == "insert":
            at = self.list_index_arg(args[0], f"the index of `{array}.insert`")
            out = ir.ListInsert(array, at, self.list_item(array, args[1], what))
        elif m == "extend":
            other = args[0]
            if not (isinstance(other, ast.Name) and self.is_list_name(other.id)
                    and self.list_type(other.id) == self.list_type(array)):
                raise Skip(line, f"`{_src(node)}`: an AOT program extends a list by another list name of its type")
            out = ir.ListExtend(array, other.id)
        elif m == "clear":
            out = ir.ListClear(array)
        elif m == "reverse":
            out = ir.ListReverse(array)
        else:
            eq = self.eq_cls(array)
            if eq is not None:                                  # #443 S2: a class with __eq__, compared as CPython does
                return self.take() + [ir.ExprStmt(self.eq_call("remove", eq, [func.value, args[0]], node))]
            out = ir.ListRemove(array, self.list_search_value(array, args[0], node))
        return self.take() + [out]

    def list_effect(self, array: str) -> None:
        if array in self.arrays:
            self.store_effect(array)
        else:
            self.impure = True              # a list[str] changed through a name: an effect, as a store is

    def eq_cls(self, array: str) -> str | None:
        """The class C when `array` is a list[C] whose `__eq__` is compiled (`eq_shape`), with its search helpers."""
        if self.list_type(array) != Type.OBJ_LIST:
            return None
        cls = self.obj_list_cls(array)
        return cls if cls is not None and f"{cls}.__eq__" in self.env else None

    def eq_call(self, kind: str, cls: str, args: list[ast.expr], node: ast.AST) -> ir.Expr:
        """The search `kind` of a list[cls] as the call of its generated helper (`aot_eq_helpers`): evaluated, effects
        and all, as a call of the program's own function (so `__eq__`'s own prints, stores and raises run in order)."""
        name = eq_helper(kind, cls)
        if name not in self.env:
            raise Skip(node.lineno, f"`{_src(node)}`: the search helper of `{cls}` did not compile")
        call = ast.Call(func=ast.Name(id=name, ctx=ast.Load()), args=args, keywords=[])
        for n in (call, call.func):
            ast.copy_location(n, node)
        self.hoist_ok = False
        self.impure = True
        return self.sub(call) if kind == "remove" else self.value(call)

    def list_search_value(self, array: str, node: ast.expr, call: ast.AST) -> ir.Expr:
        if self.list_type(array) == Type.F64_LIST_LIST:
            raise Skip(call.lineno, f"`{_src(call)}`: searching a list of lists of float compares floats by identity "
                                    "first in CPython, which an AOT program does not have (aot/identity)")
        if self.list_type(array) in ir.LIST_LISTS:      # tier S2c: a row, compared by value
            row = ir.ROW_TYPE[self.list_type(array)]
            return ir.Local(row, self.row_name(node, row))
        if self.list_type(array) == Type.DICT_LIST:     # #443 S2: dicts compared by value, identity first
            if ir.dict_has_float(self.name_kinds(array)):
                raise Skip(call.lineno, f"`{_src(call)}`: searching a list of dicts of float tests each pair of values "
                                        "by identity first in CPython (a NaN equals itself there), which an AOT program "
                                        "does not have (aot/identity)")
            return self.list_item(array, node, f"the dict searched in `{array}`")
        if self.list_type(array) == Type.OBJ_LIST:
            cls = self.obj_list_cls(array)
            if f"{cls}.__eq__" in self.env:
                raise Skip(call.lineno, f"`{_src(call)}`: `{cls}` defines __eq__, which a search of a list of it would "
                                        "call; an AOT program does not yet")
            return self.list_item(array, node, f"the instance searched in `{array}`")     # identity, as object.__eq__
        if self.list_type(array) == Type.STR_LIST:
            return self.coerce(self.value(node), Type.STR, node, f"the str searched in `{array}`")
        if self.list_type(array) == Type.BYTES_LIST:       # #443 S2: bytes by content
            return self.coerce(self.value(node), Type.BYTES, node, f"the bytes searched in `{array}`")
        if self.list_type(array) == Type.STR_OPT_LIST:     # tier S2a: None equals only None (no identity question)
            return self.coerce(self.value(node), Type.STR_OPT, node, f"the value searched in `{array}`")
        if self.arrays[array] == Type.F64_ARRAY:
            raise Skip(call.lineno, f"`{_src(call)}`: searching a list of float depends on object identity for NaN in "
                                    "CPython (`x in a` is `y is x or y == x` for each item), which an AOT program does "
                                    "not have (aot/identity)")
        e = self.value(node)
        if e.type is Type.BOOL:
            e = ir.BoolToInt(Type.I64, e)           # True == 1 in CPython
        if e.type is not Type.I64:
            raise Skip(call.lineno, f"`{_src(call)}`: the value searched for is "
                                    f"{TYPE_NAME.get(e.type, e.type.value)}, not an int")
        return e

    def list_method_expr(self, func: ast.Attribute, node: ast.Call) -> ir.Expr:
        """`a.pop()`, `a.pop(i)`, `a.index(v)`, `a.count(v)` as values; a method that returns None is refused here."""
        assert isinstance(func.value, ast.Name)
        array, m, args, line = func.value.id, func.attr, node.args, node.lineno
        if m in LIST_STMT_METHODS:
            raise Skip(line, f"`{_src(node)}` returns None; an AOT program calls list.{m}() as a statement")
        if node.keywords:
            raise Skip(line, f"`{_src(node)}`: keyword arguments of list.{m}() are not supported")
        self.hoist_ok = False
        if m == "pop" and len(args) <= 1:
            self.list_effect(array)
            at = self.list_index_arg(args[0], f"the index of `{array}.pop`") if args else None
            return ir.ListPop(self.list_elem(array), array, at)
        if m in ("index", "count") and len(args) == 1:
            eq = self.eq_cls(array)
            if eq is not None:
                return self.eq_call(m, eq, [func.value, args[0]], node)
            return ir.ListSearch(Type.I64, m, array, self.list_search_value(array, args[0], node))
        raise Skip(line, f"`{_src(node)}`: list.{m}() is not supported in an AOT program yet")

    def str_receiver(self, node: ast.expr) -> bool:
        """Is `node` (the receiver of a method call) a str value rather than a module or an instance of a compiled
        class? (A module name or a class local keeps the paths it had.)"""
        if isinstance(node, ast.Name):
            if not self.is_local(node.id):
                return node.id in self.info.aot_consts and self.info.aot_consts[node.id].type is Type.STR
            t = self.local_type(node.id, node.lineno) if node.id not in self.arrays else None
            if t is Type.STR_OPT and node.id not in self.not_none:
                raise _optional(node.lineno, node)                      # tier S2a: a method of a possible None
            return t is Type.STR or t is Type.STR_OPT or t is Type.BYTES      # (a bytes: tier S2c)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) \
                and node.value.id in ("sys", "math", "time") and not self.is_local(node.value.id):
            return False                                    # a module's attribute (sys.stdout.write, ...)
        return True

    def str_method(self, func: ast.Attribute, node: ast.Call) -> ir.Expr:
        """`s.<method>(...)` of tier S1b (design 4.3.1), keyword arguments mapped to their places."""
        line = node.lineno
        name = func.attr
        recv = self.sub(func.value)
        if recv.type is Type.BYTES or name == "encode":
            return self.bytes_method(recv, func, node)                 # tier S2c
        if recv.type is not Type.STR:
            raise Skip(line, f"`{_src(func)}`: `.{name}` of a {TYPE_NAME.get(recv.type, recv.type.value)} has no form "
                             "in an AOT program")
        params, result = STR_METHODS[name]
        if len(node.args) > len(params):
            raise Skip(line, f"str.{name}() takes at most {len(params)} argument(s)")
        given: list[ast.expr | None] = list(node.args) + [None] * (len(params) - len(node.args))
        for k in node.keywords:
            # CPython: only split's sep / maxsplit and replace's count may be given by keyword (TypeError otherwise)
            if k.arg not in STR_METHOD_KEYWORDS.get(name, ()) or given[params.index(k.arg)] is not None:
                raise Skip(line, f"str.{name}() takes no keyword argument `{k.arg}` (CPython raises TypeError)")
            given[params.index(k.arg)] = k.value
        while given and given[-1] is None:
            given.pop()
        args: list[ir.Expr | None] = []
        prefixes: list[ir.Expr] = []
        any_of = False
        for pname, a in zip(params, given):
            if a is None or (isinstance(a, ast.Constant) and a.value is None):
                if pname in ("sub", "old", "new", "iterable") or (pname == "prefix"):
                    raise Skip(line, f"str.{name}() needs `{pname}`")
                args.append(None)
                continue
            if pname == "prefix":
                elts = [self.value(x) for x in a.elts] if isinstance(a, ast.Tuple) else [self.value(a)]
                if any(x.type is not Type.STR for x in elts):
                    raise Skip(line, f"str.{name}() takes a str or a tuple of str")
                prefixes = elts
                any_of = isinstance(a, ast.Tuple)
                continue
            v = self.value(a)
            if pname == "iterable" and isinstance(v, ir.NewList):
                v = ir.StrListDisplay(Type.STR_LIST, ())              # `sep.join([])`
            want = Type.STR_LIST if pname == "iterable" else (
                Type.I64 if pname in ("maxsplit", "count", "start", "end") else Type.STR)
            if want is Type.I64:
                v = self.str_int(v, a, f"`{pname}` of str.{name}()")
            elif v.type is not want:
                raise Skip(line, f"`{pname}` of str.{name}() is {TYPE_NAME.get(v.type, v.type.value)}, not "
                                 f"{TYPE_NAME[want]}")
            args.append(v)
        if name in ("startswith", "endswith"):
            # layout: start, end (None when absent), then every prefix (a tuple's elements, evaluated first, in order)
            args = (args + [None, None])[:2] + list(prefixes)
        return ir.StrMethod(result, recv, name, tuple(args), any_of)

    def std_write(self, func: ast.Attribute, node: ast.Call) -> ir.Expr | None:
        """`sys.stdout.write(s)` / `sys.stderr.write(s)` (AOT mode, tier S1); None: not one of these."""
        v = func.value
        if not (func.attr == "write" and isinstance(v, ast.Attribute) and v.attr in ("stdout", "stderr")
                and isinstance(v.value, ast.Name) and v.value.id == "sys" and self.info.aot_sys
                and not self.is_local("sys")):
            return None
        if node.keywords or len(node.args) != 1:
            raise Skip(node.lineno, f"`sys.{v.attr}.write` takes one argument")
        x = self.value(node.args[0])
        if x.type is not Type.STR:
            raise Skip(node.lineno, f"`sys.{v.attr}.write` of a {TYPE_NAME.get(x.type, x.type.value)}: the text stream "
                                    "takes a str")
        return ir.StrWrite(Type.I64, x, err=v.attr == "stderr")

    def std_read(self, func: ast.Attribute, node: ast.Call) -> ir.Expr | None:
        """`sys.stdin.readline()` / `sys.stdin.read()` (AOT mode, #443); None: not a call on `sys.stdin`."""
        if not (stdin.is_stdin(func.value) and self.info.aot_sys and not self.is_local("sys")):
            return None
        if func.attr not in ("readline", "read") or node.args or node.keywords:
            raise Skip(node.lineno, f"`{_src(node)}`: an AOT program reads standard input with input(), "
                                    "`sys.stdin.readline()`, `sys.stdin.read()` and `for line in sys.stdin`")
        return ir.StdinRead(Type.STR, func.attr)

    # --- fixed-layout classes ---

    def new_class(self, node: ast.expr) -> str | None:
        """The class C when `node` is `C(args)` that lowers to `ir.New`."""
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
            return None
        decl = self.info.classes.get(node.func.id)
        if decl is None or self.is_local(decl.name) \
                or node.keywords or any(isinstance(a, ast.Starred) for a in node.args):
            return None
        if self.info.aot:
            init_fn = self.env.get(f"{decl.name}.__init__")
            expected = len(init_fn.params) - 1 if init_fn is not None else len(decl.fields)
            if len(node.args) != expected:
                return None
            return decl.name
        if not decl.trivial_init or len(node.args) != len(decl.fields):
            return None
        return decl.name

    def new_locals(self) -> dict[str, str]:
        """Locals every one of whose bindings is a `C(...)` lowered to `New`: always exactly a C."""
        if self._new_locals is None:
            good: dict[str, set[str]] = {}
            bad: set[str] = set()
            for stmt in rebinding._own_statements(self.fn):
                if stmt is self.fn:
                    continue
                value = None
                if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 \
                        and isinstance(stmt.targets[0], ast.Name):
                    name, value = stmt.targets[0].id, stmt.value
                elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                    name, value = stmt.target.id, stmt.value
                    if value is None:
                        continue
                else:
                    for t in _binding_targets(stmt):
                        bad |= {n.id for n in ast.walk(t) if isinstance(n, ast.Name)}
                    continue
                c = self.new_class(value)
                if c is None:
                    bad.add(name)
                else:
                    good.setdefault(name, set()).add(c)
            self._new_locals = {n: next(iter(cs)) for n, cs in good.items()
                                if n not in bad and len(cs) == 1 and n not in self.params}
        return self._new_locals

    def cls_of_name(self, name: str) -> tuple[str | None, bool]:
        """(compiled class the name is declared to hold, whether its exact type is proved)."""
        classes = self.info.classes
        if name in self.temp_cls:
            return self.temp_cls[name], True        # #443: a hidden temporary bound once to an instance
        if name in self.loop_cls:
            return self.loop_cls[name], True        # tier S2a: the variable of a loop over a list[C]
        if name in self.params:
            p = self.params[name]
            if isinstance(p, ir.Param) and p.cls is not None:
                if self.info.aot:
                    return p.cls, True
                rebound = any(b.how != "annotation" for b in self.bindings.get(name, []))
                return p.cls, not p.optional and not rebound
            return None, False
        if name in self.new_locals():
            return self.new_locals()[name], True
        if name in self.bindings:
            kinds = list(self.annotations.get(name, []))
            if name not in self.annotations:
                kinds += self.inferred.get(name, [])
            found = {_class_of(_aot_unqualified(k, classes) if self.info.aot else k, classes) for _, k in kinds}
            if len(found) == 1 and None not in found:
                return next(iter(found))[0], self.info.aot  # type: ignore[index]
        return None, False

    def cls_optional(self, name: str) -> bool:
        """AOT mode, tier S2a: the class local or parameter `name` is declared `C | None` (so a field read or a
        method call through it needs a proof that it is not None)."""
        classes = self.info.classes
        if name in self.params:
            p = self.params[name]
            return isinstance(p, ir.Param) and p.cls is not None and p.optional
        if name in self.new_locals() or name not in self.bindings:
            return False
        kinds = list(self.annotations.get(name, []))
        if name not in self.annotations:
            kinds += self.inferred.get(name, [])
        return any((c := _class_of(_aot_unqualified(k, classes), classes)) is not None and c[1] for _, k in kinds)

    def check_not_none(self, name: str, cls: str, node: ast.AST) -> None:
        """AOT mode, tier S2a: refuse a field or method use through a `C | None` name not proved not None here
        (before S2a this read had no check, so a None crashed instead of raising AttributeError)."""
        if self.info.aot and name not in self.not_none and self.cls_optional(name):
            raise _optional(getattr(node, "lineno", 0), node, cls)

    def field_target(self, node: ast.Attribute) -> tuple[ir.Local, str, bool] | None:
        """(object, class, exact type proved) for `name.field` of a compiled class's field."""
        if not (isinstance(node.value, ast.Name) and self.is_local(node.value.id)):
            return None
        cls, exact = self.cls_of_name(node.value.id)
        if cls is None or node.attr not in self.info.classes[cls].fields:
            return None
        self.check_not_none(node.value.id, cls, node.value)
        return ir.Local(Type.OBJ, node.value.id), cls, exact

    def obj_expr_target(self, node: ast.Attribute) -> tuple[ir.Expr, str] | None:
        """AOT mode (#443): (object, class) for `<expr>.field` where the object is not a name: an item of a list of
        instances, a value of a dict of instances, a field that holds an instance, a call that returns one. None when
        the expression is not an instance of a class with that field. An object that may be None is refused: a name
        can be tested against None first, an expression cannot."""
        if not self.info.aot or isinstance(node.value, ast.Name):
            return None
        if not isinstance(node.value, (ast.Subscript, ast.Attribute, ast.Call)):
            return None
        if isinstance(node.value, ast.Attribute) and isinstance(node.value.value, ast.Name) \
                and not self.is_local(node.value.value.id):
            return None                              # (`sys.argv.x`, `math.pi.x`: not an object of the program)
        saved = self.snapshot()
        obj = self.value(node.value)
        cls = self.cls_of_expr(obj) if obj.type is Type.OBJ else None
        if cls is None or cls not in self.info.classes or node.attr not in self.info.classes[cls].fields:
            self.restore(saved)
            return None
        if self.may_be_none(obj):
            raise _optional(node.lineno, node.value, cls, expr=True)
        return obj, cls

    def reaches_finalizer(self, cls: str) -> bool:
        """AOT mode: `cls` defines `__del__` or reaches a class that does through a field (the emitter's DelSet,
        aot/classes.py): an instance of it is released at the point CPython releases it."""
        seen: set[str] = set()
        todo = [cls]
        while todo:
            c = todo.pop()
            decl = self.info.classes.get(c)
            if decl is None or c in seen:
                continue
            seen.add(c)
            if decl.has_del:
                return True
            todo.extend(f.cls for f in decl.field_decls if getattr(f, "cls", None))
        return False

    def no_finalizer_temp(self, cls: str, node: ast.AST, what: str) -> None:
        if self.reaches_finalizer(cls):
            raise Skip(getattr(node, "lineno", 0),
                       f"`{_src(node)}` is {what} of an instance of `{cls}` that no name holds, and `{cls}` has or "
                       "reaches a finalizer: the point where CPython releases such a temporary is kept only for a "
                       "name (aot/del-shape): bind it to a name first")

    def snapshot(self) -> tuple:
        """What lowering an expression may add to (hidden temporaries and the statements that bind them), so a
        lowering made only to learn a type can be undone (`restore`)."""
        return (list(self.pre), dict(self.temps), dict(self.temp_cls), dict(self.dict_locals), self.impure,
                self.hoist_ok, dict(self.list_cls), self.view_call_ok)

    def restore(self, saved: tuple) -> None:
        self.pre[:] = saved[0]
        for mine, old in ((self.temps, saved[1]), (self.temp_cls, saved[2]), (self.dict_locals, saved[3]),
                          (self.list_cls, saved[6])):
            mine.clear()
            mine.update(old)
        self.impure, self.hoist_ok, self.view_call_ok = saved[4], saved[5], saved[7]

    def obj_node_cls(self, node: ast.expr) -> str | None:
        """AOT mode (#443): the class of the instance the expression `node` (not a name) evaluates to, learned by
        lowering it and undoing that; None when it is not an instance."""
        if not self.info.aot or not isinstance(node, (ast.Subscript, ast.Attribute, ast.Call)):
            return None
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and not self.is_local(node.value.id):
            return None
        saved = self.snapshot()
        try:
            e = self.value(node)
            return self.cls_of_expr(e) if e.type is Type.OBJ else None
        except Skip:
            return None
        finally:
            self.restore(saved)

    def may_be_none(self, e: ir.Expr) -> bool:
        """AOT mode: the instance expression `e` (not a name) can be None: a `C | None` field, `d.get(k)` with no
        default, a call of a function declared `-> C | None`, None itself."""
        if isinstance(e, ir.Const):
            return True
        if isinstance(e, ir.Local):
            return self.cls_optional(e.name) and e.name not in self.not_none
        if isinstance(e, ir.FieldGet):
            fd = next((f for f in self.info.classes[e.cls].field_decls if f.name == e.field), None)
            return fd is None or fd.optional
        if isinstance(e, ir.DictGet):
            return e.get and e.default is None
        if isinstance(e, ir.Call):
            callee = self.env.get(e.function)
            return callee is None or bool(getattr(callee, "return_optional", True))
        if isinstance(e, ir.Cond):
            return self.may_be_none(e.then) or self.may_be_none(e.orelse)
        return not isinstance(e, (ir.New, ir.ObjListIndex, ir.DictPop, ir.DictSetDefault, ir.ListPop))

    def field_get(self, node: ast.Attribute) -> ir.Expr | None:
        found = self.field_target(node)
        if found is None:
            through = self.obj_expr_target(node)
            if through is None:
                return None
            obj_e, cls_e = through
            fd = next((f for f in self.info.classes[cls_e].field_decls if f.name == node.attr), None)
            return ir.FieldGet(fd.type if fd is not None else Type.OBJ, obj_e, cls_e, node.attr)
        obj, cls, exact = found
        if self.info.aot:
            decl = self.info.classes[cls]
            fd = next((f for f in decl.field_decls if f.name == node.attr), None)
            ftype = fd.type if fd is not None else Type.OBJ
            return ir.FieldGet(ftype, obj, cls, node.attr)
        if not exact:
            if self.impure_mode:
                raise Skip(node.lineno, f"`{_src(node)}`: the exact type of `{obj.name}` is not "
                                        f"proved to be `{cls}`, and an impure function cannot "
                                        "deopt on a failed check")
            obj = ir.CheckExact(Type.OBJ, obj, cls)
            self.deopts = True
        return ir.FieldGet(Type.OBJ, obj, cls, node.attr)

    def field_set(self, target: ast.Attribute, value_node: ast.expr) -> list[ir.Stmt] | None:
        found = self.field_target(target)
        if found is None:
            return self.field_set_through(target, value_node)
        obj, cls, exact = found
        if self.info.aot:
            return self.field_store(obj, cls, target, value_node)
        if not exact:
            raise Skip(target.lineno, f"`{_src(target)} = ...`: the exact type of `{obj.name}` is "
                                      f"not proved to be `{cls}`, and a store cannot be guarded by "
                                      "a deopting check")
        value = self.boxed(self.value(value_node), value_node)
        self.impure = True
        return self.take() + [ir.FieldSet(obj, cls, target.attr, value)]

    def field_set_through(self, target: ast.Attribute, value_node: ast.expr) -> list[ir.Stmt] | None:
        """AOT mode (#443): `<expr>.field = value` where the object is not a name (`xs[i].f = v`, `a.b.f = v`). CPython
        evaluates the value, then the object: the value is held in a hidden temporary unless it is a name or a
        constant, then the object is lowered."""
        cls = self.obj_node_cls(target.value)
        if cls is None or target.attr not in self.info.classes[cls].fields:
            return None
        hold = (Type.I64, Type.F64, Type.BOOL, Type.STR, Type.STR_OPT, Type.OBJ, Type.DICT)

        def held(value: ir.Expr) -> ir.Expr:
            if _trivial(value):
                return value
            if value.type not in hold:
                raise Skip(target.lineno, f"`{_src(target)} = {_src(value_node)}` stores a "
                                          f"{TYPE_NAME.get(value.type, value.type.value)} into a field of an object "
                                          "that is not a name: bind the object to a name first")
            return self.temp(value)

        stmts = self.field_store(None, cls, target, value_node, held)
        return stmts

    def field_store(self, obj: ir.Expr | None, cls: str, target: ast.Attribute, value_node: ast.expr,
                    held=None) -> list[ir.Stmt]:
        """AOT mode: `obj.field = value` of the class `cls`; `obj` None: the object is `target.value`, lowered after
        the value (which `held` keeps)."""
        if True:
            decl = self.info.classes[cls]
            fd = next((f for f in decl.field_decls if f.name == target.attr), None)
            if fd is not None and fd.type in ir.ARRAYS:
                value = self.array_expr(value_node, fd.type, f"field `{cls}.{target.attr}`")
                if not isinstance(value, ir.Local):
                    # #443: a list made here (`self.nums = []`, `[a, b]`, `[0] * n`, `xs[:]`) is held in a hidden list
                    # name, then stored (a list is made only as the value of a binding to a list name)
                    made = self.temp(value)
                    self.arrays[made.name] = fd.type
                    value = ir.Local(fd.type, made.name)
            elif fd is not None and fd.type is Type.OBJ_LIST and isinstance(value_node, ast.List) \
                    and not value_node.elts:
                value = ir.ObjListDisplay(Type.OBJ_LIST, fd.cls, ())       # tier S2a: `self.items = []`
            elif fd is not None and fd.type is Type.DICT_LIST:             # tier S2b: a list of dicts
                assert fd.kinds is not None
                value = self.dict_list_value(value_node, fd.kinds, f"field `{cls}.{target.attr}`")
            elif fd is not None and fd.type in STR_LISTS and isinstance(value_node, ast.List) and not value_node.elts:
                value = ir.StrListDisplay(fd.type, ())                      # #443 T1c: `self.names = []`
            elif fd is not None and fd.type in ir.LIST_LISTS:              # #443 T1c: a list of lists
                value = self.list_list_value(value_node, fd.type, f"field `{cls}.{target.attr}`")
            elif fd is not None and fd.type is Type.DICT:                  # tier S2b: dicts are invariant
                assert fd.kinds is not None
                value = self.dict_coerce(self.dict_operand(value_node, fd.kinds), fd.kinds, value_node,
                                         f"field `{cls}.{target.attr}`")
            else:
                value = self.value(value_node)
                if fd is not None and fd.type == Type.F64 and value.type in (Type.I64, Type.INT, Type.BOOL):
                    # (before #443 the int was converted, and `print(o.ratio)` wrote 2.0 where CPython writes 2)
                    raise Skip(target.lineno, f"`{_src(value_node)}` is {TYPE_NAME[value.type]}, but the field "
                                              f"`{cls}.{target.attr}` is float (CPython keeps an int there, it does "
                                              "not convert it to float): write a float (`2.0`, `float(n)`)")
            if obj is None:
                value = held(value)
                through = self.obj_expr_target(target)
                assert through is not None and through[1] == cls
                obj = through[0]
            self.impure = True
            return self.take() + [ir.FieldSet(obj, cls, target.attr, value)]

    def arg_proved(self, e: ir.Expr, p: ir.Param) -> bool:
        """The argument `e` is certainly accepted by the callee's entry guard for `p.cls`."""
        if isinstance(e, ir.Const) and e.value is None:
            return p.optional
        if isinstance(e, (ir.New, ir.CheckExact, ir.CheckMethod)):
            return e.cls == p.cls
        if isinstance(e, ir.Local) and e.type == Type.OBJ:
            cls, exact = self.cls_of_name(e.name)
            return exact and cls == p.cls
        return False

    def array_word(self, name: str) -> str:
        return "local array" if name in self.local_arrays else "array parameter"

    def store_effect(self, array: str) -> None:
        """A store into a parameter list is an effect (write-back); into a local array it is not."""
        if array not in self.local_arrays:
            self.stored.add(array)
            self.impure = True

    def new_array(self, name: str, value_node: ast.expr, node: ast.stmt) -> list[ir.Stmt]:
        line = node.lineno
        t = self.local_arrays[name]
        elem = _array_elem(t)
        what = f"local array `{name}: {TYPE_NAME[t]}`"
        kind = _creation_kind(value_node)
        if kind == "iota":
            call = value_node.args[0]  # type: ignore[attr-defined]
            if not (self.builtin("list") and self.builtin("range")):
                raise Skip(line, f"`{_src(value_node)}` with `list` or `range` rebound")
            if elem != Type.I64:
                raise Skip(line, f"`{_src(value_node)}` is a list of int, but {what} is "
                                 f"{TYPE_NAME[t]}")
            length = self.range_bound(call.args[0])
            return self.take() + [ir.Assign(name, ir.NewArray(t, length, None, True))]
        if kind == "fill":
            assert isinstance(value_node, ast.BinOp) and isinstance(value_node.left, ast.List)
            fill = self.coerce(self.value(value_node.left.elts[0]), elem,
                               value_node.left.elts[0], what)
            if not _trivial(fill):
                fill = self.temp(fill)  # `[v] * n` evaluates v before n
            length = self.value(value_node.right)
            if length.type != Type.I64:
                why = (" (it is a CPython int here: its arithmetic is not proved free of i64 "
                       "overflow in an impure function)" if length.type in (Type.OBJ, Type.INT)
                       and self.impure_mode else "")
                raise Skip(line, f"array length `{_src(value_node.right)}` is "
                                 f"{TYPE_NAME[length.type]}, not a native int{why}")
            return self.take() + [ir.Assign(name, ir.NewArray(t, length, fill))]
        if kind == "copy":
            assert isinstance(value_node, ast.Subscript) and isinstance(value_node.value, ast.Name)
            src = value_node.value.id
            if self.arrays[src] != t:
                raise Skip(line, f"`{_src(value_node)}` is {TYPE_NAME[self.arrays[src]]}, but "
                                 f"{what} is {TYPE_NAME[t]}")
            return [ir.Assign(name, ir.CopyArray(t, src))]
        raise Skip(line, f"{what} is rebound to `{_src(value_node)}`, which does not create an array")

    def aug_assign(self, node: ast.AugAssign) -> list[ir.Stmt]:
        line = node.lineno
        target = node.target
        if self.info.aot and isinstance(target, ast.Name) and self.is_list_name(target.id) \
                and isinstance(node.op, ast.Add):
            # tier S2a: `a += b` extends `a` in place (list.__iadd__: the same object, every alias sees it)
            other = node.value
            if not (isinstance(other, ast.Name) and self.is_list_name(other.id)
                    and self.list_type(other.id) == self.list_type(target.id)):
                raise Skip(line, f"`{_src(node)}`: an AOT program extends a list by another list name of its type")
            self.hoist_ok = False
            self.list_effect(target.id)
            return self.take() + [ir.ListExtend(target.id, other.id)]
        op = self.binop_kind(node.op, node)
        if isinstance(target, ast.Name):
            name = target.id
            if name in self.arrays:
                raise Skip(line, f"{self.array_word(name)} `{name}` is rebound")
            if not self.is_local(name):
                raise _unsupported(node)
            t = self.local_type(name, line)
            current = ir.Local(t, name)
            result = self.arith(op, current, self.sub(node.value), node, inplace=True)
            if t == Type.INT and result.type == Type.OBJ:
                raise _ObjInt(name)
            result = self.coerce(result, t, node, f"local `{name}`")
            self.note_assign(name, result)
            return self.take() + [ir.Assign(name, result)]
        if self.info.aot and isinstance(target, ast.Subscript) and not isinstance(target.slice, ast.Slice) \
                and self.node_dict_kinds(target.value) is not None:
            # tier S2b: `d[k] op= v`: the dict and the key once, then d[k], v, the operation, and the store
            d = self.value(target.value)
            if not isinstance(d, ir.Local):
                d = self.temp(d)
            kt, vt = self.kinds_of(d, target.value)
            self.not_set((kt, vt), target, "a set is not subscriptable (TypeError in CPython)")
            if isinstance(vt, tuple):
                raise Skip(line, f"`{_src(node)}`: an augmented assignment of a dict held by a dict is not in the AOT "
                                 "mode (`|=` of dicts)")
            key = self.dict_key(self.key_value(target.slice, kt), kt, target.slice, insert=True)
            if isinstance(key, ir.KeyTuple):        # (each element once; the tuple is made again for the store, equal)
                key = ir.KeyTuple(Type.KEY_TUPLE, tuple(x if _trivial(x) else self.temp(x) for x in key.elements))
            elif not _trivial(key):
                key = self.temp(key)
            self.impure = True
            self.hoist_ok = False
            load = self.temp(ir.DictGet(vt, d, key))       # (read before the value is evaluated, as BINARY_SUBSCR)
            result = self.arith(op, load, self.sub(node.value), node, inplace=True)
            result = self.dict_value(result, vt, node.value)
            return self.take() + [ir.DictStore(d, key, result)]
        if isinstance(target, ast.Subscript):
            array, elem = self.array_of(target)
            index = self.index(target.slice)
            if not isinstance(index, (ir.Local, ir.Const)):
                index = self.temp(index)  # `a[i] += e` evaluates `i` once
            load = ir.Index(elem, array, index)
            self.hoist_ok = False
            result = self.arith(op, load, self.sub(node.value), node)
            result = self.coerce(result, elem, node, f"`{array}: {TYPE_NAME[self.arrays[array]]}`")
            self.store_effect(array)
            return self.take() + [ir.StoreIndex(array, index, result)]
        if self.info.aot and isinstance(target, ast.Attribute):
            return self.aug_field(node, target, op)
        if isinstance(target, ast.Attribute):
            raise Skip(line, f"assignment to attribute `{_src(target)}` is not supported")
        raise _unsupported(target)

    def aug_field(self, node: ast.AugAssign, target: ast.Attribute, op) -> list[ir.Stmt]:
        """AOT mode (#443): `obj.field op= v` of an int, float or str field: the object once, the field read, then
        `v`, the operation and the store, as CPython (LOAD_ATTR before the value, STORE_ATTR after)."""
        line = node.lineno
        found = self.field_target(target)
        obj: ir.Expr
        if found is not None:
            obj, cls = found[0], found[1]
            self.check_not_none(obj.name, cls, target.value)
        else:
            through = self.obj_expr_target(target)
            if through is None:
                raise Skip(line, f"`{_src(target)}` is not a field of a compiled class's instance")
            obj, cls = through
            if not isinstance(obj, ir.Local):
                self.no_finalizer_temp(cls, target.value, "the object of an augmented assignment")
                obj = self.temp(obj)
        fd = next((f for f in self.info.classes[cls].field_decls if f.name == target.attr), None)
        if fd is None or fd.type not in (Type.I64, Type.F64, Type.STR):
            what = TYPE_NAME.get(fd.type, fd.type.value) if fd is not None else "object"
            raise Skip(line, f"`{_src(node)}`: an augmented assignment to a field is of an int, a float or a str "
                             f"field, and `{cls}.{target.attr}` is a {what}: write `x = {_src(target)}`, change `x`")
        self.impure = True
        self.hoist_ok = False
        load = self.temp(ir.FieldGet(fd.type, obj, cls, target.attr))
        result = self.arith(op, load, self.sub(node.value), node, inplace=True)
        if result.type is not fd.type:
            raise Skip(line, f"`{_src(node)}` makes a {TYPE_NAME.get(result.type, result.type.value)}, and the field "
                             f"`{cls}.{target.attr}` is a {TYPE_NAME.get(fd.type, fd.type.value)}")
        return self.take() + [ir.FieldSet(obj, cls, target.attr, result)]

    def for_object(self, node: ast.For, call: ast.Call | None = None) -> list[ir.Stmt]:
        """`for t in obj` / `for a, b in obj` (ir.ForObj); `call` is an object-bounded `range(...)`."""
        line = node.lineno
        target = node.target
        if isinstance(target, ast.Name):
            names, unpack = [target.id], False
        elif isinstance(target, (ast.Tuple, ast.List)) and target.elts \
                and all(isinstance(e, ast.Name) for e in target.elts):
            names, unpack = [e.id for e in target.elts], True  # type: ignore[attr-defined]
        else:
            raise Skip(line, f"loop target `{_src(target)}` is not supported (names only)")
        if len(set(names)) != len(names):
            raise Skip(line, f"loop target `{_src(target)}` binds a name twice")
        for n in names:
            if n in self.arrays:
                raise Skip(line, f"loop variable `{n}` is an array")
            if self.local_type(n, line) != Type.OBJ:
                raise Skip(line, f"loop variable `{n}` is a native {TYPE_NAME[self.local_type(n, line)]}"
                                 ", but a loop over an object binds objects")
        if call is not None:      # range(...) with an object bound: called as the object it is
            callee = ir.Global(Type.OBJ, "range")
            self.hoist_ok = False
            it: ir.Expr = ir.CallObject(Type.OBJ, callee, tuple(
                self.boxed(self.value(a), a) for a in call.args))
        else:
            it = self.boxed(self.value(node.iter), node.iter)
        self.impure = True
        pre = self.take()
        killed = _stored_names(node.body) | set(names)
        head = {k: v for k, v in self.refined.items() if k not in killed}
        self.refined = head
        body = self.block(node.body)
        self.refined = dict(head)
        return pre + [ir.ForObj(tuple(names), it, body, unpack)]

    def for_str(self, node: ast.For) -> list[ir.Stmt]:
        """AOT mode, tier S1: `for ch in s` over a str (`ir.ForStr`); the only iterable beside `range(...)`."""
        line = node.lineno
        if not isinstance(node.target, ast.Name):
            raise Skip(line, f"loop target `{_src(node.target)}` is not supported (only a name)")
        var = node.target.id
        if var in self.arrays or var in self.params and self.params[var].type is not Type.STR:
            raise Skip(line, f"loop variable `{var}` is not a str name")
        it = self.value(node.iter)
        if it.type is Type.DICT_LIST:                                   # tier S2b: `for d in ds` of a list of dicts
            kinds = self.list_kinds_of(it, node.iter)
            if var in self.arrays or var in self.params:
                raise Skip(line, f"loop variable `{var}` is a list or a parameter")
            t = self.types.get(var) or self.local_type(var, line)
            if t is Type.OBJ:
                self.types[var] = t = Type.DICT
                self.dict_locals[var] = kinds
            self.check_bound(var, t, kinds, f"this loop over a list[{_dict_name(kinds)}]", line)
            pre = self.take()
            killed = _stored_names(node.body) | {var}
            head = {k: v for k, v in self.refined.items() if k not in killed}
            self.refined = head
            self.not_none -= killed
            body = self.block(node.body)
            self.refined = dict(head)
            self.not_none -= killed
            return pre + [ir.ForDictList(var, it, body)]
        if it.type is Type.OBJ_LIST:                                    # tier S2a: `for c in xs` of a list[C]
            cls = self.list_cls_of(it, node.iter)
            if var in self.arrays or var in self.params:
                raise Skip(line, f"loop variable `{var}` is a list or a parameter")
            t = self.types.get(var) or self.local_type(var, line)
            if t is not Type.OBJ or self.cls_of_name(var)[0] not in (None, cls):
                raise Skip(line, f"loop variable `{var}` is {TYPE_NAME.get(t, t.value)}, but a loop over a list of "
                                 f"`{cls}` binds `{cls}` instances")
            self.types[var] = Type.OBJ
            self.loop_cls[var] = cls
            pre = self.take()
            killed = _stored_names(node.body) | {var}
            head = {k: v for k, v in self.refined.items() if k not in killed}
            self.refined = head
            self.not_none -= killed
            self.not_none.add(var)                                       # an item of a list[C] is never None
            body = self.block(node.body)
            self.refined = dict(head)
            self.not_none -= killed
            return pre + [ir.ForObjList(var, it, body)]
        if it.type is Type.STR_OPT_LIST:                                 # tier S2a: the items may be None
            if var in self.arrays or var in self.params:
                raise Skip(line, f"loop variable `{var}` is a list or a parameter")
            t = self.types.get(var) or self.local_type(var, line)
            if t not in (Type.STR_OPT, Type.OBJ):
                raise Skip(line, f"loop variable `{var}` is {TYPE_NAME.get(t, t.value)}, but a loop over a list of "
                                 "`str | None` binds `str | None` values")
            self.types[var] = Type.STR_OPT
            pre = self.take()
            killed = _stored_names(node.body) | {var}
            head = {k: v for k, v in self.refined.items() if k not in killed}
            self.refined = head
            self.not_none -= killed
            body = self.block(node.body)
            self.refined = dict(head)
            self.not_none -= killed
            return pre + [ir.ForStr(var, it, body)]
        if it.type is Type.BYTES:
            return self.for_bytes(node, var, it)                        # tier S2c: the items are ints
        if it.type is Type.BYTES_LIST:                                  # #443 S2: the items are bytes
            if var in self.arrays or var in self.params:
                raise Skip(line, f"loop variable `{var}` is a list or a parameter")
            t = self.types.get(var) or self.local_type(var, line)
            if t not in (Type.BYTES, Type.OBJ):
                raise Skip(line, f"loop variable `{var}` is {TYPE_NAME.get(t, t.value)}, but a loop over a list of "
                                 "bytes binds bytes")
            self.types[var] = Type.BYTES
            pre = self.take()
            killed = _stored_names(node.body) | {var}
            head = {k: v for k, v in self.refined.items() if k not in killed}
            self.refined = head
            body = self.block(node.body)
            self.refined = dict(head)
            return pre + [ir.ForStr(var, it, body)]
        if it.type not in (Type.STR, Type.STR_LIST):
            raise Skip(line, f"`for {var} in {_src(node.iter)}`: an AOT program iterates `range(...)`, a str and a list "
                             "of str (the other containers arrive with tier S2)")
        t = self.types.get(var) or (self.params[var].type if var in self.params else None)
        if t is None:
            t = self.local_type(var, line)
            if t is Type.OBJ:       # nothing but the loop binds it: a loop over a str binds a str
                self.types[var] = t = Type.STR
        if t is not Type.STR:
            raise Skip(line, f"loop variable `{var}` is {TYPE_NAME.get(t, t.value)}, but a loop over a str binds a str")
        pre = self.take()
        killed = _stored_names(node.body) | {var}
        head = {k: v for k, v in self.refined.items() if k not in killed}
        self.refined = head
        body = self.block(node.body)
        self.refined = dict(head)
        return pre + [ir.ForStr(var, it, body)]

    def for_bytes(self, node: ast.For, var: str, it: ir.Expr) -> list[ir.Stmt]:
        """AOT mode, tier S2c: `for c in b` over a bytes, as CPython's bytes iterator runs it: the bytes is held for
        the loop (a bytes never changes, so its length is fixed), `c` takes each byte as an int. Lowered to
        `h = b; i = 0; while i < len(h): c = h[i]; i += 1; body` (the index moves before the body, so `continue`
        keeps it; after the loop `c` keeps its last value, or its old one when the loop does not run)."""
        line = node.lineno
        if var in self.arrays or var in self.params:
            raise Skip(line, f"loop variable `{var}` is a list or a parameter")
        t = self.types.get(var) or self.local_type(var, line)
        if t is Type.OBJ:           # nothing but the loop binds it: a loop over a bytes binds an int
            self.types[var] = t = Type.I64
        if t is not Type.I64:
            raise Skip(line, f"loop variable `{var}` is {TYPE_NAME.get(t, t.value)}, but a loop over a bytes binds "
                             "an int")
        held = self.temp(it)
        idx = self.temp(ir.Const(Type.I64, 0))
        pre = self.take()
        killed = _stored_names(node.body) | {var}
        head = {k: v for k, v in self.refined.items() if k not in killed}
        self.refined = head
        self.not_none -= killed
        step = [ir.Assign(var, ir.BytesIndex(Type.I64, held, idx)),
                # proven: the loop test gives index < len(h) <= LEN_MAX (the verifier proves it again)
                ir.Assign(idx.name, ir.BinOp(Type.I64, ir.BinOpKind.ADD, idx, ir.Const(Type.I64, 1), proven=True))]
        body = self.block(node.body)
        self.refined = dict(head)
        self.not_none -= killed
        cond = ir.Compare(Type.BOOL, ir.CompareKind.LT, idx, ir.StrLen(Type.I64, held))
        return pre + [ir.While(cond, (*step, *body))]

    def for_list(self, node: ast.For) -> list[ir.Stmt]:
        """AOT mode, tier S2a: `for v in a` over a `list[float]` / `list[int]`, as CPython's list iterator runs it: a
        hidden index, and the length read again before every step, so an item appended in the body is visited and
        a list shortened in the body ends the loop (Objects/listobject.c, listiter_next). Lowered to
        `i = 0; while i < len(a): v = a[i]; i += 1; body` (the index moves before the body, so `continue` keeps it)."""
        line = node.lineno
        assert isinstance(node.iter, ast.Name)
        if not isinstance(node.target, ast.Name):
            raise Skip(line, f"loop target `{_src(node.target)}` is not supported (only a name)")
        return self.indexed_loop(node, [(node.target.id, node.iter.id)], None, 0)

    def zip_enumerate_elems(self, st: ast.For) -> dict[str, Type] | None:
        """#682: the names `for i, x in enumerate(a)` / `for x, y in zip(a, b)` of list parameters binds, and the type
        each binds; None when the loop is not of that form."""
        it, t = st.iter, st.target
        if not (isinstance(it, ast.Call) and isinstance(it.func, ast.Name) and it.func.id in ("zip", "enumerate")
                and isinstance(t, ast.Tuple) and all(isinstance(e, ast.Name) for e in t.elts) and it.args):
            return None
        arrays = it.args[:1] if it.func.id == "enumerate" else it.args
        if not all(isinstance(a, ast.Name) and a.id in self.arrays for a in arrays):
            return None
        elems = [_array_elem(self.arrays[a.id]) for a in arrays]           # type: ignore[attr-defined]
        if it.func.id == "enumerate":
            elems = [Type.I64] + elems
        if len(elems) != len(t.elts):
            return None
        return {e.id: k for e, k in zip(t.elts, elems)}                     # type: ignore[attr-defined]

    def for_zip_enumerate(self, node: ast.For) -> list[ir.Stmt] | None:
        """#682: `for i, x in enumerate(a[, start])` and `for x, y in zip(a, b[, c])` of list parameters, the loop
        CPython's iterators run: one hidden index, every length read again before every step, zip stopping at the
        first list that ends (in a pure function the lists cannot change in the loop). None: not this form."""
        it, line = node.iter, node.lineno
        if not (isinstance(it, ast.Call) and isinstance(it.func, ast.Name) and it.func.id in ("zip", "enumerate")
                and self.builtin(it.func.id) and not it.keywords
                and not any(isinstance(a, ast.Starred) for a in it.args)):
            return None
        kind = it.func.id
        arrays = it.args[:1] if kind == "enumerate" else it.args
        if not arrays or not all(isinstance(a, ast.Name) and a.id in self.arrays for a in arrays):
            return None
        if kind == "zip" and not 2 <= len(arrays) <= 3:
            raise Skip(line, f"`{_src(it)}`: a compiled zip() of lists takes two or three lists")
        start = 0
        if kind == "enumerate":
            if len(it.args) > 2:
                raise Skip(line, f"`{_src(it)}`: enumerate() takes a list and a start")
            if len(it.args) == 2:
                c = it.args[1]
                if isinstance(c, ast.UnaryOp) and isinstance(c.op, ast.USub) and isinstance(c.operand, ast.Constant):
                    c = ast.Constant(-c.operand.value) if isinstance(c.operand.value, int) else c
                if not (isinstance(c, ast.Constant) and type(c.value) is int and abs(c.value) < 2 ** 61):
                    raise Skip(line, f"`{_src(it)}`: the start of a compiled enumerate() is an int constant")
                start = c.value
        want = 2 if kind == "enumerate" else len(arrays)
        t = node.target
        if not (isinstance(t, ast.Tuple) and len(t.elts) == want and all(isinstance(e, ast.Name) for e in t.elts)):
            raise Skip(line, f"loop target `{_src(t)}`: a compiled loop over {kind}() unpacks it into {want} names")
        names = [e.id for e in t.elts]                                       # type: ignore[attr-defined]
        if len(set(names)) != len(names):
            raise Skip(line, f"loop target `{_src(t)}` binds one name twice")
        if kind == "enumerate":
            return self.indexed_loop(node, [(names[1], arrays[0].id)], names[0], start)   # type: ignore[attr-defined]
        return self.indexed_loop(node, list(zip(names, [a.id for a in arrays])), None, 0)  # type: ignore[attr-defined]

    def indexed_loop(self, node: ast.For, pairs: list[tuple[str, str]], counter: str | None,
                     start: int) -> list[ir.Stmt]:
        """The loop over lists by one hidden index: each (name, list) pair binds the list's element, `counter` the
        index plus `start`."""
        line = node.lineno
        if node.orelse:
            raise Skip(line, "`for ... else` is not supported")
        stored = _stored_names(node.body)
        binds = [v for v, _ in pairs] + ([counter] if counter else [])
        for var in binds:
            if var in self.arrays or var in self.params:
                raise Skip(line, f"loop variable `{var}` is a list or a parameter")
        step: list[ir.Stmt] = []
        idx = self.temp(ir.Const(Type.I64, 0))
        if counter is not None:
            ct = self.types.get(counter) or self.local_type(counter, line)
            if ct is Type.OBJ:
                self.types[counter] = ct = Type.I64
            if ct != Type.I64:
                raise Skip(line, f"loop variable `{counter}` is {TYPE_NAME.get(ct, ct.value)}, but enumerate() "
                                 "counts in ints")
            if start == 0:
                step.append(ir.Assign(counter, idx))
            else:
                if self.impure_mode:
                    raise Skip(line, "enumerate() with a start in a function with effects is not compiled")
                self.deopts = True              # (never: the index is below 2**62 and the start below 2**61)
                step.append(ir.Assign(counter, ir.BinOp(Type.I64, ir.BinOpKind.ADD, idx, ir.Const(Type.I64, start))))
        for var, array in pairs:
            if array in stored:
                # CPython's iterator holds the list it started on; this lowering reads the name at every step
                raise Skip(line, f"a loop over `{array}` whose body rebinds `{array}`: CPython keeps iterating the "
                                 "first list, which a compiled loop does not hold; iterate a copy or another name")
            elem = _array_elem(self.arrays[array])
            t = self.types.get(var) or self.local_type(var, line)
            if t is Type.OBJ:   # nothing but the loop binds it (Pyrefly gives a loop target no type): the element's
                self.types[var] = t = elem
            if t != elem:
                raise Skip(line, f"loop variable `{var}` is {TYPE_NAME.get(t, t.value)}, but a loop over the "
                                 f"{TYPE_NAME[self.arrays[array]]} `{array}` binds {TYPE_NAME[elem]}")
            step.append(ir.Assign(var, ir.Index(elem, array, idx)))
        pre = self.take()
        killed = stored | set(binds)
        head = {k: v for k, v in self.refined.items() if k not in killed}
        self.refined = head
        self.not_none -= killed
        # proven: the loop test gives index < len(a) <= LEN_MAX (the verifier proves it again)
        step.append(ir.Assign(idx.name, ir.BinOp(Type.I64, ir.BinOpKind.ADD, idx, ir.Const(Type.I64, 1), proven=True)))
        body = self.block(node.body)
        self.refined = dict(head)
        self.not_none -= killed
        cond: ir.Expr | None = None
        for _, array in pairs:
            c = ir.Compare(Type.BOOL, ir.CompareKind.LT, idx, ir.Len(Type.I64, array))
            cond = c if cond is None else ir.And(Type.BOOL, cond, c)
        assert cond is not None
        return pre + [ir.While(cond, (*step, *body))]

    def array_contains(self, node: ast.Compare) -> ir.Expr:
        """#682: `v in a` / `v not in a` of a list[int] or list[float] parameter: a search loop before the
        statement (it reads only, so running it early is not observable). CPython's search tests identity before
        ==, so a NaN `v` finds itself: a NaN `v` is a deopt, the interpreter searches."""
        line = node.lineno
        name = node.comparators[0].id                                       # type: ignore[attr-defined]
        elem = _array_elem(self.arrays[name])
        if elem not in (Type.I64, Type.F64):
            raise Skip(line, f"`{_src(node)}`: a compiled search is of a list of ints or floats")
        if elem is Type.F64 and self.impure_mode:
            raise Skip(line, f"`{_src(node)}`: a search of a list of floats (a NaN deopts) in a function with "
                             "effects is not compiled")
        if not self.hoist_ok and not isinstance(node.left, (ast.Name, ast.Constant)):
            raise Skip(line, f"`{_src(node)}`: the searched value runs only if the earlier operands decide so: "
                             "bind it to a name first")
        v = self.value(node.left)
        if v.type != elem:
            raise Skip(line, f"`{_src(node)}`: searching the {TYPE_NAME[self.arrays[name]]} `{name}` for "
                             f"{TYPE_NAME.get(v.type, v.type.value)} (a compiled search is of the element type)")
        if not isinstance(v, (ir.Local, ir.Const)):
            v = self.temp(v)
        if elem is Type.F64:
            self.deopts = True
            nan = ir.Compare(Type.BOOL, ir.CompareKind.NE, v, v)
            self.pre.append(ir.If(nan, (ir.Assign(self.temp(ir.Const(Type.F64, 0.0)).name,
                                                  ir.Unbox(Type.F64, ir.Box(Type.OBJ, ir.Const(Type.I64, 0)))),), ()))
        found = self.temp(ir.Const(Type.BOOL, False))
        idx = self.temp(ir.Const(Type.I64, 0))
        hit = ir.Compare(Type.BOOL, ir.CompareKind.EQ, ir.Index(elem, name, idx), v)
        self.pre.append(ir.While(ir.Compare(Type.BOOL, ir.CompareKind.LT, idx, ir.Len(Type.I64, name)), (
            ir.If(hit, (ir.Assign(found.name, ir.Const(Type.BOOL, True)), ir.Break()), ()),
            ir.Assign(idx.name, ir.BinOp(Type.I64, ir.BinOpKind.ADD, idx, ir.Const(Type.I64, 1), proven=True)))))
        if isinstance(node.ops[0], ast.NotIn):
            return ir.UnaryOp(Type.BOOL, ir.UnaryOpKind.NOT, found)
        return found

    def for_range(self, node: ast.For) -> list[ir.Stmt]:
        line = node.lineno
        if node.orelse:
            raise Skip(line, "`for ... else` is not supported")
        if self.array_field(node.iter) is not None:
            # #443: `for x in obj.nums` of a list[int] field: the loop is over the field's list, held in a hidden name
            name = ast.copy_location(ast.Name(id=self.held_field(node.iter), ctx=ast.Load()), node.iter)  # type: ignore[arg-type]
            node = ast.copy_location(ast.For(target=node.target, iter=name, body=node.body, orelse=node.orelse,
                                             type_comment=None), node)
        if isinstance(node.iter, ast.Name) and node.iter.id in self.arrays:
            return self.for_list(node)
        if not self.info.aot:
            found = self.for_zip_enumerate(node)                            # #682
            if found is None:
                found = self.for_split(node)                                # #670
            if found is not None:
                return found
        if not (_is_range_call(node.iter) and self.builtin("range")):
            if self.info.aot:
                found = self.for_dict(node)                                 # tier S2b
                if found is not None:
                    return found
                return self.for_str(node)
            return self.for_object(node)
        call = node.iter
        assert isinstance(call, ast.Call)
        if not isinstance(node.target, ast.Name):
            raise Skip(line, f"loop target `{_src(node.target)}` is not supported (only a name)")
        var = node.target.id
        if var in self.obj_ranges:
            return self.for_object(node, call)
        if var in self.params:
            raise Skip(line, f"loop variable `{var}` is a parameter")
        for inner in ast.walk(ast.Module(body=node.body, type_ignores=[])):
            for target in _binding_targets(inner) if isinstance(inner, ast.stmt) else []:
                if any(isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store) and n.id == var
                       for n in ast.walk(target)):
                    raise Skip(inner.lineno, f"loop variable `{var}` is assigned in the loop body")
        if self.local_type(var, line) != Type.I64:
            other = next(b.line for b in self.bindings[var] if b.how != "range")
            raise Skip(line, f"loop variable `{var}` is also assigned at line {other}; in an "
                             "impure function that makes it a CPython int, not a range index")
        args = call.args
        if len(args) == 3:
            step = _int_literal(args[2])
            if step is None and self.info.aot:
                step = self.aot_int(args[2])
            if step is None or step == 0:
                raise Skip(line, f"range step `{_src(args[2])}` must be a non-zero int literal")
        else:
            step = 1
        if len(args) == 1:
            start: ir.Expr = ir.Const(Type.I64, 0)
            stop = self.range_bound(args[0], var)
        else:
            start = self.range_bound(args[0], var)
            stop = self.range_bound(args[1], var)
        pre = self.take()

        s, e = self.interval(start), self.interval(stop)
        if s is not None and e is not None and not self.dead:
            if step > 0:
                iv = (s[0], max(s[0], e[1] - 1))
            else:
                iv = (min(s[1], e[0] + 1), s[1])
            self.found_bounds[var] = _join(self.found_bounds.get(var), iv)

        killed = _stored_names(node.body) | {var}
        head = {k: v for k, v in self.refined.items() if k not in killed}
        self.refined = head
        body = self.block(node.body)
        self.refined = dict(head)
        return pre + [ir.ForRange(var, start, stop, ir.Const(Type.I64, step), body)]

    def aot_int(self, node: ast.expr) -> int | None:
        """AOT mode: the value of an int module constant read (`STEP`, `-STEP`) where a range step must
        be a literal, else None."""
        sign = 1
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            sign = -1 if isinstance(node.op, ast.USub) else 1
            node = node.operand
        if isinstance(node, ast.Name) and not self.is_local(node.id):
            c = self.info.aot_consts.get(node.id)
            if c is not None and c.type == Type.I64:
                return sign * c.value       # type: ignore[operator]
        return None

    def range_bound(self, node: ast.expr, var: str | None = None) -> ir.Expr:
        e = self.value(node)
        if e.type in (Type.OBJ, Type.INT) and self.impure_mode and var is not None:
            raise _ObjRange(var)    # a CPython int object: the loop is a ForObj over range(...)
        if e.type != Type.I64:
            why = (" (it is a CPython int here: its arithmetic is not proved free of i64 overflow "
                   "in an impure function)" if e.type in (Type.OBJ, Type.INT) and self.impure_mode else "")
            raise Skip(node.lineno, f"range bound `{_src(node)}` is not a native int{why}")
        return e

    def return_(self, node: ast.Return) -> list[ir.Stmt]:
        returns = self.sig.returns
        if node.value is None or (isinstance(node.value, ast.Constant) and node.value.value is None):
            if returns == Type.OBJ:
                return [ir.Return(ir.Const(Type.OBJ, None))]
            if returns == Type.STR_OPT:
                return [ir.Return(ir.Const(Type.STR_OPT, None))]      # tier S2a
            if returns != Type.NONE:
                raise Skip(node.lineno, f"returns None from a function declared to return "
                                        f"{TYPE_NAME[returns]}")
            return [ir.Return(None)]
        if returns == Type.NONE:
            raise Skip(node.lineno, "returns a value from a function declared to return None")
        if self.info.aot and returns in ir.ARRAYS:
            e = self.array_expr(node.value, returns, "the return value")
            return self.take() + [ir.Return(e)]
        if isinstance(node.value, ast.Tuple):
            return self.return_tuple(node.value)
        if self.info.aot and returns is Type.DICT_LIST:                    # tier S2b: a list of dicts
            value = self.dict_list_value(node.value, self.sig.return_kinds, "the return value")
            return self.take() + [ir.Return(value)]
        if self.info.aot and returns is Type.DICT and self.sig.return_view is not None:   # tier S2b: a view
            assert self.sig.return_kinds is not None
            value = self.view_arg(node.value, self.sig.return_view, self.sig.return_kinds, "the return value")
            return self.take() + [ir.Return(value)]
        if self.info.aot and returns is Type.DICT:                         # tier S2b
            kinds = self.sig.return_kinds
            value = self.dict_coerce(self.dict_operand(node.value, kinds), kinds, node.value, "the return value")
            return self.take() + [ir.Return(value)]
        value = self.value(node.value)
        value = self.coerce(value, returns, node.value, "the return value")
        return self.take() + [ir.Return(value)]

    def return_tuple(self, node: ast.Tuple) -> list[ir.Stmt]:
        sig = self.sig
        if any(isinstance(e, ast.Starred) for e in node.elts):
            raise Skip(node.lineno, f"`return {_src(node)}` with a starred element is not supported")
        if sig.tuple_returns is None:
            why = ("a variable-length `tuple[..., ...]`" if sig.tuple_ellipsis
                   else f"`{sig.return_annotation}`")
            raise Skip(node.lineno, f"returns `{_src(node)}`, but the declared return type is "
                                    f"{why}, not a fixed `tuple[...]`")
        kinds = sig.tuple_returns
        if len(kinds) != len(node.elts):
            raise Skip(node.lineno, f"returns {len(node.elts)} values, but the return type "
                                    f"`{sig.return_annotation}` declares {len(kinds)}")
        elements = []
        for kind, e_node in zip(kinds, node.elts):
            if self.info.aot and kind in (Type.I64_ARRAY, Type.F64_ARRAY, Type.BOOL_ARRAY):
                # #443 S2: an element list of a returned list of tuples, the list object itself
                elements.append(self.array_expr(e_node, kind, "an element of the returned tuple"))
                continue
            e = self.value(e_node)
            if e.type in ir.SCALARS and kind in ir.SCALARS and e.type != kind:
                raise Skip(e_node.lineno, f"`{_src(e_node)}` is {TYPE_NAME[e.type]}, but the "
                                          f"return type `{sig.return_annotation}` declares "
                                          f"{TYPE_NAME[kind]} there")
            if self.info.aot and kind is Type.OBJ and sig.tuple_cls and sig.tuple_cls[len(elements)] is not None:
                want = sig.tuple_cls[len(elements)]       # #443 S2 step B: an instance element, of the declared class
                got = self.cls_of_expr(e)
                if e.type is not Type.OBJ or got != want:
                    raise Skip(e_node.lineno, f"`{_src(e_node)}` is not a `{want}` instance, which the return type "
                                              f"`{sig.return_annotation}` declares there")
                elements.append(e)
                continue
            if self.info.aot:
                if e.type != kind or kind not in TUPLE_ELEMENTS:
                    raise Skip(e_node.lineno, f"`{_src(e_node)}` is {TYPE_NAME[e.type]}, but the return type "
                                              f"`{sig.return_annotation}` declares {TYPE_NAME.get(kind, 'something else')} "
                                              "there (a tuple of ints, floats, bools and strs only)")
                elements.append(e)
                continue
            elements.append(self.boxed(e, e_node))
        if self.info.aot:
            return self.take() + [ir.ReturnTuple(tuple(elements))]
        return self.take() + [ir.Return(ir.Tuple(Type.OBJ, tuple(elements)))]

    # --- expressions ---

    def sub(self, node: ast.expr, cond: int = 0) -> ir.Expr:
        """Lower a subexpression in evaluation order; after a non-trivial one, nothing later in
        the statement may be hoisted in front of it."""
        if self.info.aot:
            node = self.unrowed(node)
        e = self.expr(node, cond)
        if not _trivial(e):
            self.hoist_ok = False
        return e

    def value(self, node: ast.expr) -> ir.Expr:
        e = self.sub(node)
        if e.type == Type.NONE:
            raise Skip(node.lineno, f"uses the result of `{_src(node)}`, which returns None")
        return e

    def condition(self, node: ast.expr) -> ir.Expr:
        if self.has_view_truth(node):
            return self.view_truth(node)
        return self.truth(self.sub(node, cond=2), node)

    def has_view_truth(self, node: ast.expr) -> bool:
        """`node` is a view local or a call of a function returning a view, whose truth is view_truth (tier S2b)."""
        return self.view_name(node) is not None or self.view_call(node) is not None

    def view_truth(self, node: ast.expr) -> ir.Expr:
        """The truth of a view local or of a call returning a view: its dict is not empty (tier S2b)."""
        return ir.Compare(Type.BOOL, ir.CompareKind.NE, ir.DictLen(Type.I64, self.view_dict(node)), ir.Const(Type.I64, 0))

    def truth(self, e: ir.Expr, node: ast.expr) -> ir.Expr:
        if e.type == Type.BOOL:
            return e
        if e.type == Type.I64:
            return ir.Compare(Type.BOOL, ir.CompareKind.NE, e, ir.Const(Type.I64, 0))
        if e.type == Type.F64:
            return ir.Compare(Type.BOOL, ir.CompareKind.NE, e, ir.Const(Type.F64, 0.0))
        if e.type in (Type.STR, Type.BYTES):    # AOT mode, tier S1: a str is true when it is not empty (S2c: a bytes)
            return ir.Compare(Type.BOOL, ir.CompareKind.NE, ir.StrLen(Type.I64, e), ir.Const(Type.I64, 0))
        if e.type in STR_LISTS:
            return ir.Compare(Type.BOOL, ir.CompareKind.NE, ir.StrListLen(Type.I64, e), ir.Const(Type.I64, 0))
        if e.type is Type.DICT:         # tier S2b: a dict is true when it is not empty
            return ir.Compare(Type.BOOL, ir.CompareKind.NE, ir.DictLen(Type.I64, e), ir.Const(Type.I64, 0))
        if e.type == Type.STR_OPT:      # tier S2a: `if x:` is `x is not None and len(x) != 0`
            return ir.And(Type.BOOL, ir.Is(Type.BOOL, e, ir.Const(Type.OBJ, None), True),
                          ir.Compare(Type.BOOL, ir.CompareKind.NE, ir.StrLen(Type.I64, ir.StrNarrow(Type.STR, e)),
                                     ir.Const(Type.I64, 0)))
        if e.type == Type.INT:
            return ir.Compare(Type.BOOL, ir.CompareKind.NE, e,
                              ir.ToInt(Type.INT, ir.Const(Type.I64, 0)))
        if e.type == Type.OBJ:
            self.impure = True
            return ir.Truth(Type.BOOL, e)
        raise Skip(node.lineno, f"truth value of `{_src(node)}` ({TYPE_NAME[e.type]})")

    def expr(self, node: ast.expr, cond: int = 0) -> ir.Expr:
        """`cond`: 2 when `node` is itself an If/While condition, 1 when it is an operand of an
        And/Or that is the condition, 0 elsewhere (ir.CompareObj is allowed only at 2 and 1)."""
        line = node.lineno
        if isinstance(node, ast.Constant):
            v = node.value
            if isinstance(v, bool):
                return ir.Const(Type.BOOL, v)
            if isinstance(v, int):
                if not I64_MIN <= v <= I64_MAX:
                    raise Skip(line, f"int literal {v} is outside i64")
                return ir.Const(Type.I64, v)
            if isinstance(v, float):
                return ir.Const(Type.F64, v)
            if v is None:
                return ir.Const(Type.OBJ, None)
            if isinstance(v, str) and self.info.aot:
                return ir.Const(Type.STR, v)        # tier S1: any text (the back end embeds its code points)
            if isinstance(v, bytes) and self.info.aot:
                return ir.Const(Type.BYTES, v)      # tier S2c: any bytes (embedded as the Latin-1 text of the bytes)
            if isinstance(v, str):
                return self.str_const(v, node)
            raise Skip(line, f"{type(v).__name__} constant `{_src(node)}` is not supported")
        if isinstance(node, ast.Name):
            return self.name(node)
        if self.info.aot and isinstance(node, (ast.BinOp, ast.Subscript, ast.Call)):
            made = (self.list_make(node, Type.STR_LIST) or self.list_make(node, Type.STR_OPT_LIST)  # tier S2a
                    or self.list_make(node, Type.BYTES_LIST))                                # #443 S2
            if made is not None:
                return made
        if isinstance(node, ast.BinOp) and self.info.aot and isinstance(node.op, (ast.BitOr, ast.BitAnd, ast.Sub, ast.BitXor)) \
                and (self.is_dict_node(node.left) or self.view_of(node.left) is not None):
            return self.set_binop(node)                                     # tier S2b: a set operator
        if isinstance(node, ast.BinOp):
            op = self.binop_kind(node.op, node)
            left = self.sub(node.left)
            right = self.sub(node.right)
            return self.arith(op, left, right, node)
        if isinstance(node, ast.UnaryOp):
            return self.unary(node)
        if isinstance(node, ast.Compare):
            return self.compare(node, cond)
        if isinstance(node, ast.BoolOp):
            return self.boolop(node, cond)
        if isinstance(node, ast.Call):
            return self.call(node)
        if isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name) and node.value.id in self.arrays:
                raise self.array_misuse(node.value.id, node)
            if self.info.aot and isinstance(node.value, ast.Name) and node.value.id == "sys" \
                    and self.info.aot_sys and not self.is_local("sys"):
                if node.attr == "maxsize":
                    return ir.Const(Type.I64, I64_MAX)
                raise Skip(line, f"`{_src(node)}` is not supported in an AOT program (only `sys.argv`, `sys.maxsize` and "
                                 "`sys.exit`)")
            if self.info.aot and isinstance(node.value, ast.Name) and node.value.id == "math" \
                    and self.info.stdlib_math and not self.is_local("math") and node.attr in _MATH_CONSTS:
                return ir.Const(Type.F64, _MATH_CONSTS[node.attr])
            field_get = self.field_get(node)
            if field_get is not None:
                return field_get
            obj = self.boxed(self.sub(node.value), node.value)
            self.impure = True
            return ir.GetAttr(Type.OBJ, obj, node.attr)
        if isinstance(node, ast.Subscript):
            if isinstance(node.value, ast.Name) and node.value.id in self.arrays:
                if isinstance(node.slice, ast.Slice):
                    raise Skip(line, f"`{_src(node)}` slices {self.array_word(node.value.id)} "
                                     f"`{node.value.id}`: only `y = {node.value.id}[:]` as the whole "
                                     "right-hand side of an assignment is a native copy")
                array, elem = self.array_of(node)
                return ir.Index(elem, array, self.index(node.slice))
            if self.info.aot:
                return self.aot_subscript(node)
            if isinstance(node.slice, ast.Slice):
                raise Skip(line, f"slice `{_src(node)}` is not supported")
            obj = self.boxed(self.sub(node.value), node.value)      # the container, then the index
            key = self.boxed(self.sub(node.slice), node.slice)
            self.impure = True
            return ir.GetItem(Type.OBJ, obj, key)
        if isinstance(node, ast.Set) and self.info.aot:
            return self.set_display(node)                                   # tier S2b
        if isinstance(node, ast.Dict) and self.info.aot:
            return self.dict_display(node)                                  # tier S2b
        if isinstance(node, ast.Dict) and not node.keys:
            return ir.NewDict(Type.OBJ)
        if self.info.aot and isinstance(node, ast.List) and node.elts and isinstance(node.ctx, ast.Load) \
                and not any(isinstance(e, ast.Starred) for e in node.elts):
            elts = tuple(self.value(e) for e in node.elts)
            if all(e.type is Type.DICT for e in elts):                  # tier S2b: a list of dicts of one kinds
                kinds = {self.kinds_of(e, x) for e, x in zip(elts, node.elts)}
                if len(kinds) != 1:
                    raise Skip(line, f"`{_src(node)}` holds dicts of several types; an AOT list holds one")
                return ir.DictListDisplay(Type.DICT_LIST, next(iter(kinds)), elts)
            if all(e.type is Type.STR for e in elts):
                return ir.StrListDisplay(Type.STR_LIST, elts)      # tier S1b
            if all(e.type is Type.BYTES for e in elts):
                return ir.StrListDisplay(Type.BYTES_LIST, elts)    # #443 S2: a list of bytes
            if all(e.type in (Type.STR, Type.STR_OPT) or (isinstance(e, ir.Const) and e.value is None) for e in elts):
                return ir.StrListDisplay(Type.STR_OPT_LIST, tuple(    # tier S2a: str and None items
                    ir.Const(Type.STR_OPT, None) if isinstance(e, ir.Const) and e.value is None else e for e in elts))
            classes = {self.cls_of_expr(e) for e in elts}
            if all(e.type is Type.OBJ for e in elts) and len(classes) == 1 and None not in classes:
                return ir.ObjListDisplay(Type.OBJ_LIST, next(iter(classes)), elts)    # tier S2a: list[C]
            raise Skip(line, f"the list display `{_src(node)}` is not a list of str; a native list of floats or ints "
                             "is created by assigning it to a list name")
        if isinstance(node, ast.List) and not node.elts and isinstance(node.ctx, ast.Load):
            return ir.NewList(Type.OBJ)
        if isinstance(node, ast.JoinedStr):
            if self.info.aot:
                return self.aot_fstring(node, value=True)
            return self.fstring(node)
        if isinstance(node, ast.IfExp):
            return self.ifexp(node)
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp)) and self.info.aot:
            raise Skip(line, f"`{_src(node)}`: an AOT program compiles a {UNSUPPORTED[type(node).__name__]} as the "
                             "value of an assignment to a name or of a `return` (tier S2c): bind it to a name first")
        raise _unsupported(node)

    def str_const(self, v: str, node: ast.AST) -> ir.Expr:
        """A `str` constant: the text must be exactly the UTF-8 C string the back end embeds."""
        try:
            v.encode("utf-8")
        except UnicodeEncodeError:
            raise Skip(node.lineno, "a str constant with a lone surrogate is not supported") from None
        if "\0" in v:
            raise Skip(node.lineno, "a str constant containing NUL is not supported")
        return ir.Const(Type.OBJ, v)

    def fstring(self, node: ast.JoinedStr) -> ir.Expr:
        """BUILD_STRING of the constant pieces and the `Format` of each field, in source order."""
        parts: list[ir.Expr] = []
        for piece in node.values:
            if isinstance(piece, ast.Constant) and isinstance(piece.value, str):
                parts.append(self.str_const(piece.value, piece))
                continue
            assert isinstance(piece, ast.FormattedValue)
            spec = None
            if piece.format_spec is not None:
                texts = piece.format_spec.values  # type: ignore[attr-defined]
                if not all(isinstance(t, ast.Constant) and isinstance(t.value, str) for t in texts):
                    raise Skip(piece.lineno, f"format spec of `{_src(piece)}` has a nested field "
                                             "(only a constant spec is supported)")
                spec = "".join(t.value for t in texts)  # type: ignore[attr-defined]
                self.str_const(spec, piece)
            operand = self.boxed(self.value(piece.value), piece.value)
            self.impure = True
            parts.append(ir.Format(Type.OBJ, operand, spec, piece.conversion))
        if not parts:
            return ir.Const(Type.OBJ, "")
        if len(parts) == 1:
            return parts[0]            # the compiler emits no BUILD_STRING for one piece
        return ir.BuildString(Type.OBJ, tuple(parts))

    def name(self, node: ast.Name) -> ir.Expr:
        name = node.id
        if name == "math" and self.local_math:
            raise Skip(node.lineno, "`math` of the `import math` in this function is used as an object: it is compiled "
                                    "only in calls `math.f(x)` of numbers (or `import math` at the top of the module)")
        if name in self.arrays:
            raise self.array_misuse(name, node)
        if self.is_local(name):
            if name not in self.params and name not in self.temps and all(
                    b.how == "annotation" for b in self.bindings[name]):
                raise Skip(node.lineno, f"`{name}` is read but never assigned")
            t = self.local_type(name, node.lineno)
            if name in self.view_locals:
                raise Skip(node.lineno, _view_misuse(f"`{name}`", self.view_locals[name], self.name_kinds(name)))
            if t is Type.STR_OPT and name in self.not_none:
                return ir.StrNarrow(Type.STR, ir.Local(t, name))       # tier S2a: proved not None here
            return ir.Local(t, name)
        if name in self.info.aot_consts:
            return self.info.aot_consts[name]       # AOT mode: a typed constant, never an object read
        if name in self.candidates and self.direct_write:
            # #255 (d2): read at this use, as LOAD_GLOBAL does; a missing name or a value of another
            # type leaves through the statement exit (ir.direct_writer), so this is not a deopt
            return ir.Unbox(self.candidates[name], ir.Global(Type.OBJ, name))
        if name in self.candidates:
            self.entry_used.setdefault(name, self.candidates[name])
            return ir.Local(self.candidates[name], name)
        return ir.Global(Type.OBJ, name)

    def array_misuse(self, name: str, node: ast.AST) -> Skip:
        where = self.current if isinstance(self.current, (
            ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Return, ast.Expr)) else node
        if self.info.aot:
            return Skip(node.lineno, f"the list `{name}` is used other than by indexing, len(), as a `[:]` source, as "
                                     f"an argument of a program function, as a return value or by binding it to a "
                                     f"name (in `{_src(where)}`): the AOT mode has no comparison, printing, "
                                     "slicing or method of a list yet")
        if name in self.local_arrays:
            return Skip(node.lineno, f"local array `{name}` is used other than by indexing, len() "
                                     f"or as a `[:]` source (in `{_src(where)}`)")
        return Skip(node.lineno, f"array parameter `{name}` is used other than by indexing or "
                                 f"len() (in `{_src(where)}`)")

    def array_of(self, node: ast.Subscript) -> tuple[str, Type]:
        if self.array_field(node.value) is not None:
            name = self.held_field(node.value)              # #443: `obj.nums[i]` of a list[int] field  # type: ignore[arg-type]
        elif not (isinstance(node.value, ast.Name) and node.value.id in self.arrays):
            raise Skip(node.lineno, f"subscript `{_src(node)}` of an object is not supported")
        else:
            name = node.value.id
        return name, {Type.F64_ARRAY: Type.F64, Type.BOOL_ARRAY: Type.BOOL}.get(self.arrays[name], Type.I64)

    def index(self, node: ast.expr) -> ir.Expr:
        if isinstance(node, ast.Slice):
            raise _unsupported(node)
        e = self.value(node)
        if e.type != Type.I64:
            why = (" (it is a CPython int here: its arithmetic is not proved free of i64 overflow "
                   "in an impure function)" if e.type in (Type.OBJ, Type.INT) and self.impure_mode else "")
            raise Skip(node.lineno, f"index `{_src(node)}` is {TYPE_NAME[e.type]}, not a native "
                                    f"int{why}")
        return e

    def binop_kind(self, op: ast.operator, node: ast.AST) -> ir.BinOpKind:
        if isinstance(op, ast.Pow):
            return ir.BinOpKind.POW
        kind = BINOP.get(type(op))
        if kind is None:
            raise Skip(node.lineno, f"operator `{_src(node)}` is not supported")
        return kind

    def to_int(self, e: ir.Expr) -> ir.Expr:
        """An I64 widened to an INT (SPEC N-13); an INT as it is."""
        return ir.ToInt(Type.INT, e) if e.type == Type.I64 else e

    def arith(self, op: ir.BinOpKind, left: ir.Expr, right: ir.Expr, node: ast.AST,
              inplace: bool = False) -> ir.Expr:
        if self.info.aot and Type.BYTES in (left.type, right.type):
            return self.bytes_arith(op, left, right, node)                # tier S2c
        if self.info.aot and Type.STR in (left.type, right.type):
            return self.str_arith(op, left, right, node)
        e = self._arith(op, left, right, node, inplace)
        if isinstance(e, ir.BinOp) and e.type in ir.SCALARS and self.numpy:
            e = dataclasses.replace(e, line=node.lineno)      # the warning site (#220)
        return e

    def _arith(self, op: ir.BinOpKind, left: ir.Expr, right: ir.Expr, node: ast.AST,
               inplace: bool = False) -> ir.Expr:
        lt, rt = left.type, right.type
        if self.info.aot and Type.BOOL in (lt, rt) and Type.NONE not in (lt, rt):
            if op in BITWISE and lt == Type.BOOL and rt == Type.BOOL:
                res = ir.BinOp(Type.I64, op, ir.BoolToInt(Type.I64, left), ir.BoolToInt(Type.I64, right))
                return ir.Compare(Type.BOOL, ir.CompareKind.NE, res, ir.Const(Type.I64, 0))
            if op in BITWISE or op in (ir.BinOpKind.LSHIFT, ir.BinOpKind.RSHIFT):
                if lt == Type.BOOL:
                    left = ir.BoolToInt(Type.I64, left)
                    lt = Type.I64
                if rt == Type.BOOL:
                    right = ir.BoolToInt(Type.I64, right)
                    rt = Type.I64
            else:
                # tier S2c: a bool is the int 0 or 1 in arithmetic (`True + True == 2`, `sum()` of bools)
                if lt == Type.BOOL:
                    left = ir.BoolToInt(Type.I64, left)
                    lt = Type.I64
                if rt == Type.BOOL:
                    right = ir.BoolToInt(Type.I64, right)
                    rt = Type.I64
        if Type.BOOL in (lt, rt) or Type.NONE in (lt, rt):
            raise Skip(node.lineno, f"arithmetic on {TYPE_NAME[Type.BOOL if Type.BOOL in (lt, rt) else Type.NONE]} "
                                    f"in `{_src(node)}` is not supported")
        if Type.OBJ in (lt, rt):
            return self.obj_binop(op, left, right, inplace)
        shift = op in (ir.BinOpKind.LSHIFT, ir.BinOpKind.RSHIFT)
        if (shift or op in BITWISE) and Type.F64 in (lt, rt):
            return self.obj_binop(op, left, right, inplace)         # CPython's TypeError
        if Type.INT in (lt, rt):
            if Type.F64 in (lt, rt) or op == ir.BinOpKind.TRUEDIV:
                return self.obj_binop(op, left, right, inplace)     # a float result: the object operation
            return ir.BinOp(Type.INT, op, self.to_int(left), self.to_int(right))
        if op in BITWISE:       # SPEC N-16: native in range, never an overflow, never a deopt
            return ir.BinOp(Type.I64, op, left, right)
        if shift:
            if self.impure_mode:        # promotes instead of deopting (SPEC N-13)
                return ir.BinOp(Type.INT, op, self.to_int(left), self.to_int(right))
            self.deopts = True          # SPEC N-16: an overflow or a negative count deopts
            return ir.BinOp(Type.I64, op, left, right)
        if op == ir.BinOpKind.POW:
            if not self.info.aot:
                if self.impure_mode:        # cannot redo the call: CPython's own `**` (#679)
                    return self.obj_binop(op, left, right, inplace)
                self.deopts = True          # #679: past i64, a negative exponent, a raise: the interpreter
            if lt == Type.I64 and rt == Type.I64:
                if isinstance(right, ir.Const) and isinstance(right.value, int) and right.value < 0:
                    return ir.BinOp(Type.F64, op, ir.ToFloat(Type.F64, left), ir.ToFloat(Type.F64, right))
                self.deopts = True
                return ir.BinOp(Type.I64, op, left, right)
            if lt == Type.I64:
                left = ir.ToFloat(Type.F64, left)
            if rt == Type.I64:
                right = ir.ToFloat(Type.F64, right)
            return ir.BinOp(Type.F64, op, left, right)
        if lt == Type.I64 and rt == Type.I64:
            result = Type.F64 if op == ir.BinOpKind.TRUEDIV else Type.I64
            e = ir.BinOp(result, op, left, right)
            if self.recordable(e) and self.proved(e):
                return dataclasses.replace(e, proven=True)
            if self.impure_mode:
                if op == ir.BinOpKind.TRUEDIV:
                    return self.obj_binop(op, left, right, inplace)
                # not proved free of overflow, and an impure function cannot deopt: an INT, native
                # until an operation leaves i64, then a PyLong, with CPython's results (SPEC N-13)
                return ir.BinOp(Type.INT, op, self.to_int(left), self.to_int(right))
            self.deopts = True
            return e
        if lt == Type.I64:
            left = ir.ToFloat(Type.F64, left)
        if rt == Type.I64:
            right = ir.ToFloat(Type.F64, right)
        return ir.BinOp(Type.F64, op, left, right)

    def obj_binop(self, op: ir.BinOpKind, left: ir.Expr, right: ir.Expr,
                  inplace: bool = False) -> ir.Expr:
        self.impure = True
        return ir.BinOp(Type.OBJ, op, _box(left), _box(right), inplace=inplace)

    def unary(self, node: ast.UnaryOp) -> ir.Expr:
        if isinstance(node.op, ast.Not):
            operand = self.view_truth(node.operand) if self.has_view_truth(node.operand) \
                else self.truth(self.sub(node.operand), node.operand)
            return ir.UnaryOp(Type.BOOL, ir.UnaryOpKind.NOT, operand)
        if not isinstance(node.op, (ast.USub, ast.UAdd, ast.Invert)):
            raise Skip(node.lineno, f"operator `{_src(node)}` is not supported")
        operand = self.sub(node.operand)
        if isinstance(node.op, ast.Invert):       # SPEC N-16
            if operand.type == Type.INT:
                return ir.UnaryOp(Type.INT, ir.UnaryOpKind.INVERT, operand)
            if operand.type == Type.I64:
                if isinstance(operand, ir.Const):
                    return ir.Const(Type.I64, ~operand.value)
                return ir.UnaryOp(Type.I64, ir.UnaryOpKind.INVERT, operand)
            if self.info.aot and operand.type == Type.BOOL:
                return ir.UnaryOp(Type.I64, ir.UnaryOpKind.INVERT, ir.BoolToInt(Type.I64, operand))
            raise Skip(node.lineno, f"unary `{_src(node)}` on {TYPE_NAME[operand.type]} is not "
                                    "supported")
        kind = ir.UnaryOpKind.NEG if isinstance(node.op, ast.USub) else ir.UnaryOpKind.POS
        if operand.type == Type.F64:
            return ir.UnaryOp(Type.F64, kind, operand)
        if operand.type == Type.INT:
            return ir.UnaryOp(Type.INT, kind, operand)
        if operand.type == Type.I64:
            if isinstance(operand, ir.Const) and I64_MIN <= -operand.value <= I64_MAX:
                # a negative literal is one constant, as CPython's compiler folds it (so a Box of it
                # is the module-state constant, SPEC N-13)
                return ir.Const(Type.I64, -operand.value if kind == ir.UnaryOpKind.NEG else operand.value)
            e = ir.UnaryOp(Type.I64, kind, operand)
            if kind == ir.UnaryOpKind.POS:
                return e
            if self.proved(e):
                return dataclasses.replace(e, proven=True)
            if self.impure_mode:  # -x of an i64 may leave i64: an INT (SPEC N-13)
                return ir.UnaryOp(Type.INT, kind, self.to_int(operand))
            self.deopts = True
            return e
        raise Skip(node.lineno, f"unary `{_src(node)}` on {TYPE_NAME[operand.type]} is not "
                                "supported")

    def compare(self, node: ast.Compare, cond: int) -> ir.Expr:
        # A chain is an And of its links: as a condition (2) that And is the condition; as an
        # operand of the condition's And/Or (1) it would be nested, so only a single link there.
        obj_ok = cond == 2 or (cond == 1 and len(node.ops) == 1)
        if self.info.aot and len(node.ops) == 1 and isinstance(node.ops[0], (ast.Eq, ast.NotEq)):
            same = self.inst_eq(node)
            if same is not None:
                return same
        if self.info.aot and len(node.ops) == 1 and type(node.ops[0]) in COMPARE \
                and all(isinstance(x, ast.Name) and self.is_list_name(x.id) for x in (node.left, node.comparators[0])):
            # tier S2a: `a == b`, `a < b` ... of two list names
            a, b = node.left.id, node.comparators[0].id                      # type: ignore[attr-defined]
            if self.list_type(a) != self.list_type(b):
                raise Skip(node.lineno, f"`{_src(node)}` compares lists of two types, which an AOT program does not do")
            eq = self.eq_cls(a)
            if eq is not None and self.eq_cls(b) == eq:     # #443 S2: `==` / `!=`, identity first, then __eq__
                if not isinstance(node.ops[0], (ast.Eq, ast.NotEq)):
                    raise Skip(node.lineno, f"`{_src(node)}` orders lists of `{eq}`, which has no order (CPython raises "
                                            "TypeError)")
                same = self.eq_call("cmp", eq, [node.left, node.comparators[0]], node)
                return ir.UnaryOp(Type.BOOL, ir.UnaryOpKind.NOT, same) if isinstance(node.ops[0], ast.NotEq) else same
            if self.list_type(a) == Type.DICT_LIST:     # #443 S2: `==` / `!=`, the dicts by value, identity first
                if self.name_kinds(a) != self.name_kinds(b):
                    raise Skip(node.lineno, f"`{_src(node)}` compares lists of dicts of two kinds, which an AOT program "
                                            "does not do")
                if ir.dict_has_float(self.name_kinds(a)):
                    raise Skip(node.lineno, f"`{_src(node)}`: comparing lists of dicts of float tests each pair of "
                                            "values by identity first in CPython (a NaN equals itself there), which an "
                                            "AOT program does not have (aot/identity)")
                if not isinstance(node.ops[0], (ast.Eq, ast.NotEq)) and ir.is_set(self.name_kinds(a)):
                    raise Skip(node.lineno, f"`{_src(node)}` orders lists of sets (by their first unequal pair, as "
                                            "subsets), which an AOT program does not do")      # (#443 T1d)
                if not isinstance(node.ops[0], (ast.Eq, ast.NotEq)):
                    raise Skip(node.lineno, f"`{_src(node)}` orders lists of dicts, which CPython refuses with a "
                                            "TypeError (dicts have no order)")
            if self.list_type(a) in (Type.F64_ARRAY, Type.F64_LIST_LIST):
                raise Skip(node.lineno, f"`{_src(node)}`: comparing lists of float tests each pair by identity first in "
                                        "CPython (a NaN equals itself there), which an AOT program does not have "
                                        "(aot/identity)")
            return ir.ListCompare(Type.BOOL, COMPARE[type(node.ops[0])], a, b)
        if not self.info.aot and len(node.ops) == 1 and isinstance(node.ops[0], (ast.In, ast.NotIn)) \
                and isinstance(node.comparators[0], ast.Name) and node.comparators[0].id in self.arrays:
            return self.array_contains(node)                                # #682
        if self.info.aot and len(node.ops) == 1 and isinstance(node.ops[0], (ast.In, ast.NotIn)) \
                and self.array_field(node.comparators[0]) is not None:
            # #443: `v in obj.nums` of a list[int] field: v first (CPython), then the field's list in a hidden name
            lnode = node.left
            hoist_ok = self.hoist_ok
            if not isinstance(lnode, (ast.Name, ast.Constant)):
                lv = self.value(lnode)
                if lv.type in ir.SCALARS and not _trivial(lv) and hoist_ok:
                    lnode = ast.copy_location(ast.Name(id=self.temp(lv).name, ctx=ast.Load()), node.left)
                    self.hoist_ok = True                        # (the value is bound: the field is read after it)
            fld = ast.copy_location(ast.Name(id=self.held_field(node.comparators[0]), ctx=ast.Load()),  # type: ignore[arg-type]
                                    node.comparators[0])
            return self.compare(ast.copy_location(ast.Compare(left=lnode, ops=node.ops, comparators=[fld]), node), cond)
        if self.info.aot and len(node.ops) == 1 and isinstance(node.ops[0], (ast.In, ast.NotIn)) \
                and isinstance(node.comparators[0], ast.Name) and self.is_list_name(node.comparators[0].id):
            # tier S2a: `v in a` / `v not in a` of a list[int] / list[str] (a list of float: aot/identity)
            name = node.comparators[0].id
            eq = self.eq_cls(name)
            if eq is not None:                                              # #443 S2: a class with __eq__
                found = self.eq_call("contains", eq, [node.left, node.comparators[0]], node)
                return ir.UnaryOp(Type.BOOL, ir.UnaryOpKind.NOT, found) if isinstance(node.ops[0], ast.NotIn) else found
            found: ir.Expr = ir.ListSearch(Type.BOOL, "in", name, self.list_search_value(name, node.left, node))
            if isinstance(node.ops[0], ast.NotIn):
                found = ir.UnaryOp(Type.BOOL, ir.UnaryOpKind.NOT, found)
            return found
        if self.info.aot and len(node.ops) == 1 and isinstance(node.ops[0], (ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt,
                                                                             ast.GtE)) \
                and (self.view_of(node.left) is not None or self.view_of(node.comparators[0]) is not None):
            return self.view_compare(node)                                  # #443 S2: a view compared
        if self.info.aot and len(node.ops) == 1 and isinstance(node.ops[0], (ast.In, ast.NotIn)) \
                and self.view_of(node.comparators[0]) is not None:
            return self.view_contains(node)                                 # tier S2b: a view searched
        if self.info.aot and len(node.ops) == 1 and isinstance(node.ops[0], (ast.In, ast.NotIn)) \
                and self.is_dict_node(node.comparators[0]):
            # tier S2b: `k in d` / `k not in d` (the key first, as CPython evaluates `a in b`)
            known = self.node_dict_kinds(node.comparators[0])
            key = self.key_value(node.left, known[0] if known is not None else None)
            d = self.value(node.comparators[0])
            key = self.dict_key(key, self.kinds_of(d, node.comparators[0])[0], node.left, insert=False)
            return ir.DictContains(Type.BOOL, key, d, isinstance(node.ops[0], ast.NotIn))
        if self.info.aot and len(node.ops) == 1 and isinstance(node.ops[0], (ast.Eq, ast.NotEq)) \
                and (self.is_dict_node(node.left) or self.is_dict_node(node.comparators[0])):
            return self.dict_compare(node)                                  # tier S2b
        if self.info.aot and len(node.ops) == 1 and isinstance(node.ops[0], (ast.Lt, ast.LtE, ast.Gt, ast.GtE)) \
                and self.is_dict_node(node.left):
            a = self.value(node.left)                                       # tier S2b: subset tests of two sets
            ka = self.kinds_of(a, node.left) if a.type is Type.DICT else None
            if ka is None or not ir.is_set(ka):
                raise Skip(node.lineno, f"`{_src(node)}` orders dicts, which raises TypeError in CPython")
            b = self.dict_coerce(self.dict_operand(node.comparators[0], ka), ka, node.comparators[0],
                                 "the right operand of a set comparison")
            op = {ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">="}[type(node.ops[0])]
            return ir.SetCompare(Type.BOOL, op, a, b)
        left = self.sub(node.left)
        links: list[ir.Expr] = []
        last = len(node.ops) - 1
        for i, (op, comparator) in enumerate(zip(node.ops, node.comparators)):
            if i > 0:
                self.hoist_ok = False  # later links run only if the earlier ones held
            hoist_ok = self.hoist_ok
            right = self.expr(comparator)
            if right.type == Type.NONE:
                raise Skip(comparator.lineno, f"uses the result of `{_src(comparator)}`, which "
                                              "returns None")
            if i < last and not isinstance(right, (ir.Local, ir.Const)):
                # The middle operand of a chain is evaluated once: bind it to a temporary.
                if hoist_ok:
                    right = self.temp(right)
                elif not _trivial(right):
                    raise Skip(comparator.lineno, f"chained comparison: `{_src(comparator)}` "
                                                  "cannot be evaluated once here")
            if not _trivial(right):
                self.hoist_ok = False
            links.append(self.link(op, left, right, obj_ok, node))
            left = right
        result = links[0]
        for link in links[1:]:
            result = ir.And(Type.BOOL, result, link)
        return result

    def link(self, op: ast.cmpop, left: ir.Expr, right: ir.Expr, obj_ok: bool,
             node: ast.Compare) -> ir.Expr:
        if self.info.aot:
            left, right = _unnarrow_against_none(left, right), _unnarrow_against_none(right, left)
        if self.info.aot and Type.BYTES in (left.type, right.type):
            return self.bytes_link(op, left, right, node)                 # tier S2c
        if self.info.aot and Type.STR_OPT in (left.type, right.type):
            return self.opt_link(op, left, right, node)
        if self.info.aot and Type.STR in (left.type, right.type):
            return self.str_link(op, left, right, node)
        if isinstance(op, (ast.Is, ast.IsNot)):
            if left.type != Type.OBJ or right.type != Type.OBJ:
                raise Skip(node.lineno, f"identity comparison `{_src(node)}` of a native "
                                        f"{TYPE_NAME[left.type if left.type != Type.OBJ else right.type]}"
                                        " is not supported (only of objects)")
            return ir.Is(Type.BOOL, left, right, isinstance(op, ast.IsNot))
        if isinstance(op, (ast.In, ast.NotIn)):
            self.impure = True
            return ir.Contains(Type.BOOL, _box(left), _box(right), isinstance(op, ast.NotIn))
        kind = COMPARE.get(type(op))
        if kind is None:
            raise Skip(node.lineno, f"comparison `{_src(node)}` is not supported "
                                    "(only == != < <= > >=, in, not in, is, is not)")
        lt, rt = left.type, right.type
        if Type.INT in (lt, rt) and Type.OBJ not in (lt, rt) and Type.F64 not in (lt, rt) \
                and Type.BOOL not in (lt, rt):
            return ir.Compare(Type.BOOL, kind, self.to_int(left), self.to_int(right))
        if Type.INT in (lt, rt) and Type.OBJ not in (lt, rt) and Type.BOOL not in (lt, rt):
            lt = rt = Type.OBJ              # an int against a float: compared as objects, like the interpreter
            left, right = _box(left), _box(right)
        if Type.OBJ in (lt, rt):
            if not obj_ok:
                raise Skip(node.lineno, f"comparison `{_src(node)}` with an object is not "
                                        "directly a condition (its result need not be a bool)")
            self.impure = True
            return ir.CompareObj(Type.BOOL, kind, _box(left), _box(right))
        if (lt == Type.BOOL) != (rt == Type.BOOL):
            raise Skip(node.lineno, f"comparison `{_src(node)}` of a bool with a number is not "
                                    "supported")
        return ir.Compare(Type.BOOL, kind, left, right)

    def boolop(self, node: ast.BoolOp, cond: int) -> ir.Expr:
        word = "and" if isinstance(node.op, ast.And) else "or"
        operands = []
        nn_entry = set(self.not_none)
        for i, v in enumerate(node.values):
            if i > 0:
                self.hoist_ok = False  # evaluated only if the earlier operands did not decide
            if cond and self.has_view_truth(v):
                e = self.view_truth(v)                              # tier S2b: `k in ks and ks`
            else:
                e = self.sub(v, 1 if cond else 0)
            if cond:
                e = self.truth(e, v)
            elif e.type != Type.BOOL:
                raise Skip(node.lineno, f"`{word}` on a non-bool operand `{_src(v)}` outside a "
                                        "condition (it returns the operand)")
            operands.append(e)
            # tier S2a: `x is not None and len(x) > 0` (the later operands run only when the earlier decided so)
            self.not_none |= _none_facts(e, word == "and")
        self.not_none = nn_entry
        result = operands[0]
        for e in operands[1:]:
            result = (ir.And if word == "and" else ir.Or)(Type.BOOL, result, e)
        return result

    def builtin(self, name: str) -> bool:
        return not self.info.bound(name) and not self.is_local(name)

    def call(self, node: ast.Call) -> ir.Expr:
        line = node.lineno
        if any(isinstance(a, ast.Starred) for a in node.args) or any(
                k.arg is None for k in node.keywords):
            raise Skip(line, f"`*`/`**` arguments in `{_src(node)}` are not supported")
        func = node.func
        self.fill_method_args(node)
        plain = not node.keywords
        if not self.info.aot and plain:
            query = self.str_query(node)
            if query is not None:
                return query

        if isinstance(func, ast.Name):
            name = func.id
            if name in self.arrays:
                raise self.array_misuse(name, node)
            if plain and len(node.args) == 1 and name == "len" and self.builtin("len") \
                    and isinstance(node.args[0], ast.Name) and node.args[0].id in self.arrays:
                return ir.Len(Type.I64, node.args[0].id)
            if self.info.aot and plain and name == aotexc.EXC_TAKE and len(node.args) == 1:
                cls = node.args[0].value                                  # type: ignore[attr-defined]
                self.hoist_ok = False
                return ir.ExcObj(Type.OBJ, cls)                           # tier S3d: the pending exception's object
            if self.info.aot and plain and name == tuples.TUPLE_INDEX and len(node.args) >= 2:
                return self.tuple_index(node)
            if self.info.aot and plain and name == ranges.RANGE_INDEX and len(node.args) == 2:
                idx, n = (self.value(a) for a in node.args)               # tier S2c: `r[i]` (ranges.py)
                if idx.type is not Type.I64:
                    raise Skip(line, f"range object indices must be integers, not "
                                     f"{TYPE_NAME.get(idx.type, idx.type.value)}")
                return ir.RangeIndex(Type.I64, idx, n)
            if self.info.aot and plain:
                found = self.aot_builtin_call(name, node)
                if found is not None:
                    return found
            if not self.info.aot and name == comprehensions.EMPTY_SUM and not node.args:
                # #671: an empty float sum from the int start 0 is the int 0 (comprehensions.py): the call deopts
                # and the interpreter redoes it, which a function with an effect cannot do
                if self.impure_mode:
                    raise Skip(node.lineno, "an empty sum of floats from the int start 0 is the int 0, which a "
                                            "float cannot hold, and a function with effects cannot redo the call in "
                                            "the interpreter: give it a float start, `sum(xs, 0.0)`")
                self.deopts = True
                return ir.Unbox(Type.F64, ir.Box(Type.OBJ, ir.Const(Type.I64, 0)))
            if not self.info.aot and plain and name in ("min", "max") and self.builtin(name) \
                    and len(node.args) == 2 and not node.keywords \
                    and not any(isinstance(x, ast.Starred) for x in node.args):
                found = self.min_max_pair(name, node)
                if found is not None:
                    return found
            if not self.info.aot and getattr(node, "tp_fabs", False) and self.builtin("abs"):
                # #659: the comparison of magnitudes in the compensated float sum comprehensions.py writes; the
                # value never leaves that comparison, so a numpy scalar's own abs() type is not observable
                mark = len(self.pre)
                x = self.value(node.args[0])
                if x.type == Type.F64:
                    return ir.MathCall(Type.F64, ir.MathFunc.FABS, (x,))
                del self.pre[mark:]
            if not self.info.aot and plain and name == "round" and self.builtin("round") and not self.numpy \
                    and len(node.args) == 2 and not node.keywords \
                    and not any(isinstance(a, ast.Starred) for a in node.args) \
                    and isinstance(d := node.args[1], ast.Constant) and type(d.value) is int and 0 <= d.value <= 30:
                # round(x, n) of a float: CPython's float.__round__ (tp_runtime.h); with a numpy parameter a float may
                # be a numpy scalar, whose round() is its own type
                mark = len(self.pre)
                x = self.value(node.args[0])
                if x.type == Type.F64:
                    return ir.MathCall(Type.F64, ir.MathFunc.ROUND_N, (x, ir.Const(Type.F64, float(d.value))))
                del self.pre[mark:]
            if not self.info.aot and plain and name == "abs" and self.builtin("abs") and not self.numpy \
                    and len(node.args) == 1 and not node.keywords and not isinstance(node.args[0], ast.Starred):
                # #679: abs() of a float is a float; with a numpy parameter a float may be a numpy scalar,
                # whose abs() is its own type
                mark = len(self.pre)
                x = self.value(node.args[0])
                if x.type == Type.F64:
                    return ir.MathCall(Type.F64, ir.MathFunc.FABS, (x,))
                del self.pre[mark:]
            if plain and len(node.args) == 1 and name == "float" and self.builtin("float"):
                arg = self.value(node.args[0])
                if self.numpy and arg.type in (Type.I64, Type.F64):
                    # #220: float(np.float64) / float(np.int64) is a plain float
                    return ir.ToFloat(Type.F64, arg, explicit=True)
                if arg.type == Type.I64:
                    return ir.ToFloat(Type.F64, arg, explicit=True)     # (converted here, not where the operation around it runs)
                if arg.type == Type.F64:
                    return arg  # float(x) of an exact float is x itself
                if self.info.aot and arg.type is Type.STR:
                    return ir.StrParseFloat(Type.F64, arg)      # tier S2c: CPython's float_from_string
                if self.info.aot and arg.type is Type.BOOL:
                    return ir.ToFloat(Type.F64, ir.BoolToInt(Type.I64, arg))
                if self.info.aot:
                    # (an AOT program has no object to convert: before, a str reached the verifier as one)
                    raise Skip(node.lineno, f"`{_src(node)}`: float() of a {TYPE_NAME.get(arg.type, arg.type.value)} "
                                            "is not in the AOT mode yet (float() of an int or a float)")
                self.impure = True
                return ir.ObjToFloat(Type.F64, _box(arg))
            new_cls = self.new_class(node)
            if new_cls is not None:
                self.hoist_ok = False
                if self.info.aot:
                    new_args = []
                    init = self.env.get(f"{new_cls}.__init__")
                    init_params = list(init.params[1:]) if init is not None else []
                    for k, a in enumerate(node.args):
                        if getattr(node, "tp_builtin_init", False):
                            msg = self.value(a)
                            if msg.type is not Type.STR:
                                raise Skip(line, f"`{new_cls}({_src(a)})`: `{new_cls}` has no `__init__` of its own, so it "
                                                 "takes no argument or one str message (aot/exc-args)")
                            new_args.append(msg)
                            continue
                        if isinstance(a, ast.Name) and a.id in self.arrays:
                            new_args.append(ir.Local(self.arrays[a.id], a.id))
                        elif k < len(init_params):
                            new_args.append(self.dict_arg(init_params[k], a, f"{new_cls}.__init__"))  # tier S2b
                        else:
                            new_args.append(self.value(a))
                    return ir.New(Type.OBJ, new_cls, tuple(new_args))
                return ir.New(Type.OBJ, new_cls,
                              tuple(self.boxed(self.value(a), a) for a in node.args))
            if not self.is_local(name) and name in self.env:
                direct = self.direct_call(name, node)
                if direct is not None:
                    return direct
            if self.info.aot and name == ir.MathFunc.NAN_PAIR.value and not self.is_local(name) \
                    and name not in self.env and len(node.args) == 2 and not node.keywords:
                # #443 T1d: the tuple pass's test of a float position of two ordered tuples (tuples.py)
                pair = [self.value(a) for a in node.args]
                if all(e.type is Type.F64 for e in pair):
                    return ir.MathCall(Type.BOOL, ir.MathFunc.NAN_PAIR, tuple(pair))

        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) \
                and func.value.id == "math" and self.math_module() and plain:
            math = self.math_call(func.attr, node)
            if math is not None:
                return math

        if self.info.aot and isinstance(func, ast.Attribute) and func.attr in SET_METHOD_NAMES | DICT_METHOD_NAMES \
                and ir.is_set(self.node_dict_kinds(func.value)):
            return self.set_method_expr(func, node, self.node_dict_kinds(func.value))   # tier S2b: a set
        if self.info.aot and isinstance(func, ast.Attribute) and func.attr in DICT_METHOD_NAMES \
                and self.node_dict_kinds(func.value) is not None:
            return self.dict_method_expr(func, node)                     # tier S2b
        if self.info.aot and isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) \
                and self.is_list_name(func.value.id) and func.attr in LIST_METHOD_NAMES:
            return self.list_method_expr(func, node)                     # tier S2a
        if self.info.aot and isinstance(func, ast.Attribute) and func.attr in LIST_METHOD_NAMES \
                and isinstance(func.value, ast.Attribute):
            held = self.field_list_receiver(node)                       # tier S2a: `self.items.pop()`
            if held is not None:
                assert isinstance(held.func, ast.Attribute)
                return self.list_method_expr(held.func, held)

        if self.info.aot and isinstance(func, ast.Attribute):
            write = self.std_write(func, node) or self.std_read(func, node)
            if write is not None:
                return write
            if (func.attr in STR_METHODS or func.attr in ("encode", "decode")) and self.str_receiver(func.value):
                return self.str_method(func, node)                      # (encode / decode: tier S2c)

        if self.info.aot and isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) \
                and func.value.id == "time" and self.info.aot_time \
                and not self.is_local("time") and plain:
            if func.attr in ("perf_counter", "monotonic", "time") and not node.args:
                return ir.TimeCall(Type.F64, ir.TimeFunc(func.attr))

        if isinstance(func, ast.Attribute) and plain:
            direct = self.method_call(func, node)
            if direct is not None:
                return direct

        if isinstance(func, ast.Name) and func.id in self.arrays:
            raise self.array_misuse(func.id, node)
        callee = self.boxed(self.sub(func), func)
        self.hoist_ok = False
        args = [self.boxed(self.value(a), a) for a in node.args]
        args += [self.boxed(self.value(k.value), k.value) for k in node.keywords]
        self.impure = True
        return ir.CallObject(Type.OBJ, callee, tuple(args),
                             tuple(k.arg for k in node.keywords if k.arg is not None))

    def str_param(self, node: ast.expr) -> bool:
        """#670: `node` is a parameter annotated `str` that the function never binds again."""
        return isinstance(node, ast.Name) and node.id in self.params and node.id not in self.bindings \
            and any(a.arg == node.id and a.annotation is not None and _annotation_kind(a.annotation).strip("'\"") == "str"
                    for a in self.fn.args.args)

    def str_name(self, node: ast.expr) -> bool:
        """#670: `str_param`, or what only `for w in s.split()` binds. (No proof is needed: every use checks the type.)"""
        return self.str_param(node) or (isinstance(node, ast.Name) and node.id in self.split_items)

    def is_split(self, node: ast.AST | None) -> bool:
        """#670: `s.split()` of a `str_param`, or of a word."""
        return isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "split" \
            and not node.args and not node.keywords and self.str_name(node.func.value)

    def _find_splits(self) -> tuple[set[str], set[str]]:
        """#670: (the locals every binding of which is `s.split()`, the names bound only by a `for` over one of them
        or over `s.split()` itself)."""
        self.split_items = set()
        values: dict[str, list[ast.expr | None]] = {}
        loops: dict[str, list[ast.expr | None]] = {}
        for stmt in rebinding._own_statements(self.fn):
            if stmt is self.fn or (isinstance(stmt, ast.AnnAssign) and stmt.value is None):
                continue
            if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                values.setdefault(stmt.targets[0].id, []).append(stmt.value)
            elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                values.setdefault(stmt.target.id, []).append(stmt.value)
            elif isinstance(stmt, ast.For) and isinstance(stmt.target, ast.Name):
                loops.setdefault(stmt.target.id, []).append(stmt.iter)
            else:
                for target in _binding_targets(stmt):
                    for n in ast.walk(target):
                        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                            values.setdefault(n.id, []).append(None)
        lists = {n for n, vs in values.items() if n not in self.params and n not in loops and all(map(self.is_split, vs))}
        items = {n for n, its in loops.items() if n not in self.params and n not in values and all(
            self.is_split(it) or (isinstance(it, ast.Name) and it.id in lists) for it in its)}
        return lists, items

    def for_split(self, node: ast.For) -> list[ir.Stmt] | None:
        """#670: `for w in s.split()` and `for w in words` in a pure function: the loop CPython's list iterator runs
        over the list held in a hidden name. None: not this form (the loop over any object, an effect)."""
        if self.impure_mode or self.arrays or self.local_math or node.orelse or not isinstance(node.target, ast.Name) \
                or node.target.id not in self.split_items or self.local_type(node.target.id, node.lineno) is not Type.OBJ:
            return None
        self.deopts = True
        held = self.temp(self.value(node.iter))
        idx = self.temp(ir.Const(Type.I64, 0))
        pre = self.take()
        killed = _stored_names(node.body) | {node.target.id}
        head = {k: v for k, v in self.refined.items() if k not in killed}
        self.refined = head
        self.not_none -= killed
        # proven: the loop test gives index < the list's length <= LEN_MAX (the verifier proves it again)
        step = (ir.Assign(node.target.id, ir.ListItem(Type.OBJ, held, idx)),
                ir.Assign(idx.name, ir.BinOp(Type.I64, ir.BinOpKind.ADD, idx, ir.Const(Type.I64, 1), proven=True)))
        body = self.block(node.body)
        self.refined = dict(head)
        self.not_none -= killed
        return pre + [ir.While(ir.Compare(Type.BOOL, ir.CompareKind.LT, idx, ir.ListSize(Type.I64, held)), (*step, *body))]

    def str_query(self, node: ast.Call) -> ir.Expr | None:
        """#670: `len(s)`, `len(s.split())`, `s.split()`, `s.startswith("..")` and `s.endswith("..")` of a str parameter
        or a word, and `len(words)`, in a pure function. None: not one of these, or the function is not pure (a wrong type must be able to deopt) or
        holds a list parameter (which allows no read of a global)."""
        func, args = node.func, node.args
        if self.impure_mode or self.arrays or self.local_math:
            return None
        if self.is_split(node):
            self.deopts = True
            return ir.StrSplit(Type.OBJ, self.value(func.value))              # type: ignore[attr-defined]
        if len(args) != 1:
            return None
        if isinstance(func, ast.Name) and func.id == "len" and self.builtin("len"):
            kind, s = ir.StrQueryKind.LEN, args[0]
            if self.is_split(s):
                kind, s = ir.StrQueryKind.WORDS, s.func.value                  # type: ignore[attr-defined]
            elif isinstance(s, ast.Name) and s.id in self.split_lists:
                kind = ir.StrQueryKind.ITEMS
            if kind is not ir.StrQueryKind.ITEMS and not self.str_name(s):
                return None
            self.deopts = True
            return ir.StrQuery(Type.I64, kind, self.value(s), length=ir.Global(Type.OBJ, "len"))
        if isinstance(func, ast.Attribute) and func.attr in ("startswith", "endswith") and self.str_name(func.value) \
                and isinstance(args[0], ast.Constant) and type(args[0].value) is str:
            self.deopts = True
            return ir.StrQuery(Type.BOOL, ir.StrQueryKind(func.attr), self.value(func.value),
                               text=self.str_const(args[0].value, args[0]))
        return None

    def direct_call(self, name: str, node: ast.Call, tuple_ok: bool = False) -> ir.Expr | None:
        """`Call` of another compiled function, else `CallObject` of its module global; None when
        the generic path should lower the call (decided before any argument is lowered)."""
        callee = self.env[name]
        if node.keywords or len(node.args) != len(callee.params):
            return None  # CPython's own TypeError, through the interpreted path
        if callee.imports_math:
            return None  # #673: its import runs in its wrapper, so it is called as an object
        if self.impure_mode and callee.pure and callee.may_deopt and ir.redo_changes_type(callee, self.env):
            return None  # #688: a redo of the callee may give a value of another type: an object keeps it
        if self.info.aot:
            return self.aot_call(name, node, callee, tuple_ok)
        if any(isinstance(p, ir.ArrayParam) for p in callee.params):
            return None
        self.hoist_ok = False
        args = [self.value(a) for a in node.args]
        redo = callee.may_deopt and self.impure_mode and callee.pure \
            and callee.returns in (Type.F64, Type.BOOL, Type.NONE, Type.I64)
        # (an I64 result of a redo may be a big int: the call is then an INT, SPEC N-13)
        direct = redo or not (callee.may_deopt and self.impure_mode)
        for p, e in zip(callee.params, args):
            if p.type != Type.OBJ and e.type != p.type:
                if redo and p.type == Type.I64 and e.type == Type.INT:
                    continue    # a promoted INT does not fit: the callee's deopt, redone
                direct = False  # the callee's guard would deopt; the global keeps CPython's result
        # A class parameter's guard (`type(x) is C`) fails for an argument not proved to be a C:
        # that is a deopt of the callee at its entry, redoable only by a pure caller.
        unproved = any(isinstance(p, ir.Param) and p.cls is not None and not self.arg_proved(e, p)
                       for p, e in zip(callee.params, args))
        if unproved and self.impure_mode:
            direct = False
        if not direct:
            self.impure = True
            return ir.CallObject(Type.OBJ, ir.Global(Type.OBJ, name),
                                 tuple(self.boxed(e, a) for e, a in zip(args, node.args)))
        if not callee.pure:
            self.impure = True
        if (callee.may_deopt and not redo) or unproved:
            self.deopts = True
        typed = tuple(self.boxed(e, a) if p.type == Type.OBJ else e
                      for p, e, a in zip(callee.params, args, node.args))
        result = Type.INT if redo and callee.returns == Type.I64 else callee.returns
        return ir.Call(result, name, typed, redo=redo)

    def is_sys_argv(self, node: ast.expr) -> bool:
        return (isinstance(node, ast.Attribute) and node.attr == "argv" and isinstance(node.value, ast.Name)
                and node.value.id == "sys" and self.info.aot_sys and not self.is_local("sys"))

    def aot_builtin_call(self, name: str, node: ast.Call) -> ir.Expr | None:
        """The builtins of AOT mode that are not in the default mode: `len(sys.argv)`, `int(sys.argv[i])`,
        `abs(x)`, `min(a, b)` and `max(a, b)` (two numbers of one type). None: not one of these."""
        args = node.args
        line = node.lineno
        if name in ("sum", "any", "all", "sorted") and self.builtin(name):  # tier S2c (typedpython/comprehensions.py)
            raise Skip(line, f"`{_src(node)}`: an AOT program compiles {name}() as the value of an assignment to a "
                             "name or of a `return` (tier S2c): bind it to a name first")
        if name == "len" and self.builtin("len") and len(args) == 1 and self.is_sys_argv(args[0]):
            return ir.ArgvLen(Type.I64)
        if name == "set" and self.builtin("set"):                         # tier S2b: `set()`, `set(s)`
            want, self.dict_want = self.dict_want, None
            if not args:
                if want is not None and not ir.is_set(want):
                    raise Skip(line, f"`set()` is a set, but a {_dict_name(want)} is wanted here")
                # (with nothing wanted, a set of int, as `{}` is a dict of int: it is only measured or compared)
                return ir.SetDisplay(Type.DICT, want or (Type.I64, Type.NONE), ())
            if len(args) != 1:
                raise Skip(line, "set() takes one set in an AOT program")
            if isinstance(args[0], (ast.List, ast.Tuple)) and isinstance(args[0].ctx, ast.Load):
                # `set([a, b])`: the elements in order, as a display adds them (the list itself is not observable)
                self.dict_want = want
                return self.set_display(ast.copy_location(ast.Set(elts=list(args[0].elts)), args[0]))
            if isinstance(args[0], ast.Name) and self.is_list_name(args[0].id) \
                    and self.list_type(args[0].id) in (Type.STR_LIST, Type.I64_ARRAY):
                et = Type.STR if self.list_type(args[0].id) is Type.STR_LIST else Type.I64
                if want is not None and want != (et, Type.NONE):
                    raise Skip(line, f"`{_src(node)}` is a set[{TYPE_NAME[et]}], but a {_dict_name(want)} is wanted here")
                return ir.SetFromList(Type.DICT, (et, Type.NONE), args[0].id)
            d = self.value(args[0])
            if d.type is not Type.DICT or not ir.is_set(self.kinds_of(d, args[0])):
                raise Skip(line, f"`{_src(node)}`: set() of something that is not a set is not in the AOT mode yet")
            return ir.DictCopy(Type.DICT, self.kinds_of(d, args[0]), d)
        if name == "dict" and self.builtin("dict"):                       # tier S2b: `dict(d)`, a copy
            if len(args) != 1:
                raise Skip(line, "dict() takes one dict in an AOT program")
            found = self.view_of(args[0])
            if found is not None and found[0] == "items":       # #443 S2: `dict(d.items())` is a copy of d
                return ir.DictCopy(Type.DICT, self.view_kinds(found[1]), self.view_dict(found[1]))
            d = self.value(args[0])
            if d.type is Type.DICT and ir.is_set(self.kinds_of(d, args[0])):
                raise Skip(line, f"`{_src(node)}`: dict() of a set raises TypeError in CPython")
            if d.type is not Type.DICT:
                raise Skip(line, f"dict() of a {TYPE_NAME.get(d.type, d.type.value)} is not supported in an AOT program")
            return ir.DictCopy(Type.DICT, self.kinds_of(d, args[0]), d)
        found = self.aot_str_builtin(name, node)
        if found is not None:
            return found
        if name == aotextern.CALL and isinstance(args[0], ast.Constant):
            self.impure = True              # what a native library does is not known
            return self.extern_call(node)
        if name == "int" and self.builtin("int"):
            if len(args) == 1 and isinstance(args[0], ast.Subscript) and self.is_sys_argv(args[0].value) \
                    and not isinstance(args[0].slice, ast.Slice):
                lit = args[0].slice
                index = self.value(lit)
                if index.type != Type.I64:
                    raise Skip(line, f"the index `{_src(lit)}` of `sys.argv` is {TYPE_NAME[index.type]}, not a native "
                                     "int")
                return ir.ArgvInt(Type.I64, index)
            if len(args) == 1 and isinstance(args[0], ast.Constant) and isinstance(args[0].value, str):
                return ir.StrToInt(Type.I64, args[0].value)
            if len(args) == 1:
                x = self.value(args[0])
                if x.type == Type.STR:
                    return ir.StrParseInt(Type.I64, x)
                if x.type == Type.I64:
                    return x
                if x.type == Type.F64:
                    return ir.FloatToInt(Type.I64, x)
                if x.type == Type.BOOL:
                    return ir.BoolToInt(Type.I64, x)
                raise Skip(line, f"int() of a {TYPE_NAME[x.type]} is not supported in an AOT program")
            raise Skip(line, f"`{_src(node)}`: `int()` takes one argument in an AOT program")
        if name == "bool" and self.builtin("bool"):
            if len(args) != 1:
                raise Skip(line, "bool() takes one argument in an AOT program")
            if isinstance(args[0], ast.Name) and args[0].id in self.arrays:
                return ir.Compare(Type.BOOL, ir.CompareKind.NE, ir.Len(Type.I64, args[0].id), ir.Const(Type.I64, 0))
            if self.has_view_truth(args[0]):
                return self.view_truth(args[0])
            x = self.value(args[0])
            return self.truth(x, args[0])
        if self.info.aot and name == "round" and self.builtin("round") and not self.is_local("round"):
            # #443: round(x) of a float is an int (ties to even); round(x, n), n a constant >= 0, the float CPython
            # gives (the correctly rounded decimal); of an int both are the int itself
            if node.keywords or len(args) not in (1, 2):
                raise Skip(line, "round() takes a number, and optionally a number of digits given by position")
            digits = None
            if len(args) == 2:
                d = args[1]
                if not (isinstance(d, ast.Constant) and type(d.value) is int and 0 <= d.value <= 30):
                    raise Skip(line, f"`{_src(node)}`: the number of digits of round() is an int constant from 0 to 30 "
                                     "in an AOT program (a negative or computed number of digits is not built)")
                digits = d.value
            x = self.value(args[0])
            if x.type == Type.I64:
                return x
            if x.type != Type.F64:
                raise Skip(line, f"`{_src(node)}`: round() of a {TYPE_NAME.get(x.type, x.type.value)} is not in the AOT "
                                 "mode (an int or a float)")
            self.hoist_ok = False
            if digits is None:
                return ir.MathCall(Type.I64, ir.MathFunc.ROUND, (x,))
            return ir.MathCall(Type.F64, ir.MathFunc.ROUND_N, (x, ir.Const(Type.F64, float(digits))))
        if name == "abs" and self.builtin("abs"):
            if len(args) != 1:
                raise Skip(line, "abs() takes one argument")
            ok = self.hoist_ok
            x = self.value(args[0])
            if x.type == Type.F64:
                return ir.MathCall(Type.F64, ir.MathFunc.FABS, (x,))
            if x.type == Type.I64:
                x = self.once(x, args[0], ok)
                neg = ir.UnaryOp(Type.I64, ir.UnaryOpKind.NEG, x)
                c = ir.Compare(Type.BOOL, ir.CompareKind.LT, x, ir.Const(Type.I64, 0))
                # `-x` runs only where `x < 0`: prove it under that guard, as the verifier does
                entry = self.refined
                self.refined, dead = self.narrowed(c, True, entry)
                self.dead += dead
                if self.proved(neg):
                    neg = dataclasses.replace(neg, proven=True)
                else:
                    self.deopts = True          # as an unproved `-x` anywhere (`unary`): the back end reports it
                self.dead -= dead
                self.refined = entry
                return self.aot_cond(c, neg, x, node)
            raise Skip(line, f"abs() of a {TYPE_NAME[x.type]} is not supported in an AOT program (int and float only)")
        if name in ("min", "max") and self.builtin(name) and len(args) == 1:      # tier S2c: of an iterable
            raise Skip(line, f"`{_src(node)}`: an AOT program compiles {name}() of an iterable as the value of an "
                             "assignment to a name or of a `return` (tier S2c): bind it to a name first")
        if name in ("min", "max") and self.builtin(name):
            if len(args) != 2:
                raise Skip(line, f"{name}() of other than two arguments is not supported in an AOT program")
            ok = self.hoist_ok
            a = self.once(self.value(args[0]), args[0], ok)
            b = self.once(self.value(args[1]), args[1], ok)
            if a.type == b.type == Type.STR:
                kind = ir.CompareKind.LT if name == "min" else ir.CompareKind.GT
                return self.aot_cond(ir.StrCompare(Type.BOOL, kind, b, a), b, a, node)
            if a.type != b.type or a.type not in (Type.I64, Type.F64):
                raise Skip(line, f"{name}() needs two ints or two floats in an AOT program, not "
                                 f"{TYPE_NAME[a.type]} and {TYPE_NAME[b.type]} (the result's type is that of the "
                                 "argument CPython picks)")
            # CPython: the first argument, replaced by the second when the second compares strictly smaller
            # (min) or larger (max); so a tie, and a NaN, keep the first
            kind = ir.CompareKind.LT if name == "min" else ir.CompareKind.GT
            return self.aot_cond(ir.Compare(Type.BOOL, kind, b, a), b, a, node)
        return None

    def min_max_pair(self, name: str, node: ast.Call) -> ir.Expr | None:
        """`min(a, b)` / `max(a, b)` of two native ints or two native floats (extension mode, #661), as CPython's
        min_max runs it: the first argument, replaced by the second when the second compares strictly smaller
        (min) or larger (max), so a tie and a NaN keep the first. Lowered before the statement:
        `t = a; if b < t: t = b` (`>` for max), `a` and `b` each evaluated once, in order. None (nothing lowered,
        the call stays the object call it was) for any other operand types."""
        if not self.hoist_ok:
            return None                 # an earlier part of the statement must run first
        mark, temps = len(self.pre), dict(self.temps)
        a = self.value(node.args[0])
        b = self.value(node.args[1])
        if a.type != b.type or a.type not in (Type.I64, Type.F64, Type.INT):
            del self.pre[mark:]
            self.temps = temps
            return None
        if not _trivial(b):
            b = self.temp(b)
        t = self.temp(a)
        kind = ir.CompareKind.LT if name == "min" else ir.CompareKind.GT
        self.pre.append(ir.If(ir.Compare(Type.BOOL, kind, b, t), (ir.Assign(t.name, b),)))
        return t

    def once(self, e: ir.Expr, node: ast.AST, hoist_ok: bool) -> ir.Expr:
        """`e` where it is used twice: evaluated once, into a temporary when it is not trivial. `hoist_ok`
        is `self.hoist_ok` from before `e` was lowered (the statement's earlier operands were all trivial)."""
        if _trivial(e):
            return e
        if not hoist_ok:
            raise Skip(getattr(node, "lineno", 0), f"`{_src(node)}` cannot be held in a temporary here (part of the "
                                                   "statement before it, or a condition, must run first); bind it "
                                                   "to a name in a statement of its own")
        return self.temp(e)

    def aot_cond(self, cond: ir.Expr, then: ir.Expr, orelse: ir.Expr, node: ast.AST) -> ir.Expr:
        return ir.Cond(then.type, cond, then, orelse)

    def ifexp(self, node: ast.IfExp) -> ir.Expr:
        """`a if c else b` of two scalars of one type (in the default mode two ints, two floats or two bools, #677;
        only the chosen branch is evaluated, as in CPython). Each branch is lowered under the guard facts
        its test gives, as an `if` statement's branches are (the verifier does the same)."""
        cond = self.truth(self.sub(node.test), node.test)
        entry = self.refined
        nn_entry = set(self.not_none)
        self.hoist_ok = False                       # a branch runs only when its test says so
        self.refined, dead = self.narrowed(cond, True, entry)
        self.dead += dead
        self.not_none = nn_entry | _none_facts(cond, True)
        then = self.sub(node.body)
        self.dead -= dead
        self.refined, dead = self.narrowed(cond, False, entry)
        self.dead += dead
        self.not_none = nn_entry | _none_facts(cond, False)
        orelse = self.sub(node.orelse)
        self.dead -= dead
        self.refined = entry
        self.not_none = nn_entry
        if self.info.aot:                                   # tier S2a: a str or None branch makes a `str | None`
            none = (lambda e: isinstance(e, ir.Const) and e.value is None)
            if none(then) and orelse.type in (Type.STR, Type.STR_OPT):
                then = ir.Const(Type.STR_OPT, None)
            if none(orelse) and then.type in (Type.STR, Type.STR_OPT):
                orelse = ir.Const(Type.STR_OPT, None)
        if not self.info.aot:
            if then.type != orelse.type or then.type not in (Type.I64, Type.F64, Type.BOOL):
                raise Skip(node.lineno, f"the branches of `{_src(node)}` are {TYPE_NAME[then.type]} and "
                                        f"{TYPE_NAME[orelse.type]}; a conditional expression is compiled when both are "
                                        "ints, both floats or both bools (CPython keeps each branch's own type: "
                                        "write `0.0`, not `0`, beside a float)")
            return ir.Cond(then.type, cond, then, orelse)
        if {then.type, orelse.type} <= {Type.STR, Type.STR_OPT} and then.type != orelse.type:
            return ir.Cond(Type.STR_OPT, cond, then, orelse)             # (the node's type is the wider one)
        if then.type != orelse.type or (then.type not in ir.SCALARS
                                        and then.type not in (Type.STR, Type.STR_OPT)):
            raise Skip(node.lineno, f"the branches of `{_src(node)}` are {TYPE_NAME[then.type]} and "
                                    f"{TYPE_NAME[orelse.type]}; an AOT program needs two ints, two floats, two "
                                    "bools or two strs")
        return ir.Cond(then.type, cond, then, orelse)

    def aot_call(self, name: str, node: ast.Call, callee: ir.Function, tuple_ok: bool) -> ir.Expr:
        """A call of a program function in AOT mode. A list argument is passed by name: the callee gets the
        caller's own list, not a copy. A scalar of another type than the parameter's is an object call (CPython
        passes it unconverted), which the back end reports. A function that returns a tuple is only called
        to be unpacked (`aot_unpack`)."""
        if name in self.info.aot_tuples and not tuple_ok:
            raise Skip(node.lineno, f"`{_src(node)}` returns a tuple, which an AOT program can only unpack into "
                                    f"names (`a, b = {name}(...)`)")
        if callee.return_view is not None and not self.view_call_ok:
            assert callee.return_kinds is not None
            raise Skip(node.lineno, _view_misuse(f"`{_src(node)}`", callee.return_view, callee.return_kinds))
        self.view_call_ok = False       # (an argument that calls a view function is its own use)
        self.hoist_ok = False
        args: list[ir.Expr] = []
        for p, a in zip(callee.params, node.args):
            if isinstance(p, ir.Param) and p.view is not None:             # tier S2b: a view passed on
                assert p.kinds is not None
                args.append(self.view_arg(a, p.view, p.kinds, f"parameter `{p.name}` of `{name}`"))
                continue
            if isinstance(p, ir.ArrayParam):
                if not (isinstance(a, ast.Name) and a.id in self.arrays):
                    raise Skip(a.lineno, f"the argument `{_src(a)}` of `{name}` must be the name of a list (parameter "
                                         f"`{p.name}` is {TYPE_NAME[p.type]}); bind it to a name first")
                if self.arrays[a.id] != p.type:
                    raise Skip(a.lineno, f"`{a.id}` is {TYPE_NAME[self.arrays[a.id]]}, but parameter `{p.name}` of "
                                         f"`{name}` is {TYPE_NAME[p.type]}")
                args.append(ir.Local(p.type, a.id))
            elif isinstance(p, ir.Param) and p.type is Type.DICT_LIST:     # tier S2b: lists are invariant
                args.append(self.dict_list_value(a, p.kinds, f"parameter `{p.name}` of `{name}`"))
            elif isinstance(p, ir.Param) and p.type is Type.DICT:          # tier S2b: dicts are invariant
                args.append(self.dict_coerce(self.dict_operand(a, p.kinds), p.kinds, a,
                                             f"parameter `{p.name}` of `{name}`"))
            else:
                v = self.value(a)
                if isinstance(p, ir.Param) and p.type in STR_LISTS and isinstance(v, ir.NewList):
                    v = ir.StrListDisplay(p.type, ())               # tier S1b: `f([])` for a list[str] parameter
                if isinstance(p, ir.Param) and p.type is Type.STR_OPT_LIST and isinstance(v, ir.StrListDisplay):
                    v = self.coerce(v, Type.STR_OPT_LIST, a, f"parameter `{p.name}` of `{name}`")    # tier S2a
                if isinstance(p, ir.Param) and p.type in STR_LISTS and v.type in STR_LISTS and v.type is not p.type:
                    raise Skip(a.lineno, f"`{_src(a)}` is a {TYPE_NAME[v.type]} passed to the {TYPE_NAME[p.type]} "
                                         f"parameter `{p.name}` of `{name}`: lists are invariant (the function could "
                                         "store None into a list of str), so an AOT program passes a list of the "
                                         "parameter's own type")
                if isinstance(p, ir.Param) and p.type is Type.OBJ_LIST:
                    if isinstance(v, ir.NewList):
                        v = ir.ObjListDisplay(Type.OBJ_LIST, p.cls, ())     # tier S2a: `f([])` for a list[C]
                    elif v.type is Type.OBJ_LIST and self.list_cls_of(v, a) != p.cls:
                        raise Skip(a.lineno, f"`{_src(a)}` is a list of `{self.list_cls_of(v, a)}`, but parameter "
                                             f"`{p.name}` of `{name}` is a list of `{p.cls}`")
                if isinstance(p, ir.Param) and p.type is Type.STR_OPT:
                    v = self.coerce(v, Type.STR_OPT, a, f"parameter `{p.name}` of `{name}`")   # tier S2a
                args.append(v)
        direct = all(isinstance(p, ir.ArrayParam)
                     or (p.type != Type.OBJ and e.type == p.type)
                     or (p.type is Type.STR_OPT and e.type is Type.STR)         # tier S2a: a str is a `str | None`
                     or (isinstance(p, ir.Param) and p.cls is not None and e.type == Type.OBJ)
                     for p, e in zip(callee.params, args))
        if not direct and any(isinstance(p, ir.ArrayParam) for p in callee.params):
            raise Skip(node.lineno, f"the arguments of `{name}` do not match its parameter types, so the call is not a "
                                    "direct call (CPython passes them unconverted), and a list cannot be passed to an "
                                    "object call")
        if not direct:
            self.impure = True
            return ir.CallObject(Type.OBJ, ir.Global(Type.OBJ, name),
                                 tuple(self.boxed(e, a) for e, a in zip(args, node.args)))
        if not callee.pure:
            self.impure = True
        if callee.may_deopt:
            self.deopts = True
        return ir.Call(callee.returns, name, tuple(args))

    def method_call(self, func: ast.Attribute, node: ast.Call) -> ir.Expr | None:
        """`obj.m(args)` where `obj` is a local of compiled class C and `C.m` a compiled method: the
        direct C call `Call("C.m", (CheckMethod(obj, C, m), *args))` (ir.CheckMethod), only in a pure
        function and only to a pure callee, because the check is a deopt. None: the generic path
        (`CallObject(GetAttr(obj, m), args)`, CPython's own lookup, which finds the descriptor the
        module installed) lowers the call, decided before any argument is lowered. A callee with
        entry globals is left to the generic path too (its guard reads would need the caller's)."""
        self.fill_method_args(node)
        if self.info.aot and not isinstance(func.value, ast.Name):
            return self.method_call_through(func, node)
        if (self.impure_mode and not self.info.aot) \
                or not (isinstance(func.value, ast.Name) and self.is_local(func.value.id)):
            return None
        cls, _ = self.cls_of_name(func.value.id)
        callee = self.env.get(f"{cls}.{func.attr}") if cls is not None else None
        if callee is None or callee.owner != cls \
                or (not self.info.aot and (not callee.pure or callee.entry_globals)) \
                or len(node.args) != len(callee.params) - 1 \
                or (not self.info.aot and any(isinstance(p, ir.ArrayParam) for p in callee.params)) \
                or self.local_type(func.value.id, node.lineno) != Type.OBJ:
            return None
        assert cls is not None
        if self.info.aot:
            if callee.return_view is not None and not self.view_call_ok:       # tier S2b: as aot_call
                assert callee.return_kinds is not None
                raise Skip(node.lineno, _view_misuse(f"`{_src(node)}`", callee.return_view, callee.return_kinds))
            self.view_call_ok = False
            self.check_not_none(func.value.id, cls, func.value)
            recv: ir.Expr = ir.Local(Type.OBJ, func.value.id)
            self.hoist_ok = False
            args = [recv] + [self.dict_arg(p, a, f"{cls}.{func.attr}") for p, a in zip(callee.params[1:], node.args)]
            if not callee.pure:
                self.impure = True
            if callee.may_deopt:
                # (as direct_call: the verifier counts a call of a may_deopt callee as a node that can deopt; without
                # this a method with an unproved `%` left every caller uncompiled, verify/flag-may-deopt)
                self.deopts = True
            return ir.Call(callee.returns, f"{cls}.{func.attr}", tuple(args))
        recv = ir.CheckMethod(Type.OBJ, ir.Local(Type.OBJ, func.value.id), cls, func.attr)
        self.hoist_ok = False
        args = [recv] + [self.value(a) for a in node.args]
        for p, e in zip(callee.params, args):
            if p.type != Type.OBJ and e.type != p.type:
                # the callee's entry guard would deopt; the impure retry (which takes the generic
                # path) keeps CPython's result
                raise Skip(node.lineno, f"argument of type {TYPE_NAME[e.type]} for parameter "
                                        f"`{p.name}` of `{cls}.{func.attr}`")
        self.deopts = True      # the CheckMethod (and a class argument's guard) can deopt
        typed = tuple(self.boxed(e, a) if p.type == Type.OBJ else e
                      for p, e, a in zip(callee.params, args, [func] + list(node.args)))
        return ir.Call(callee.returns, f"{cls}.{func.attr}", typed)

    def fill_method_args(self, node: ast.Call) -> None:
        """AOT mode (#443): a call of a method of a class of the program that omits an argument with a default or
        names its arguments is rewritten to positional arguments (aotargs.method_args), now that the receiver's class
        is known. `self.m(...)`, functions and constructors were rewritten before any pass."""
        func = node.func
        if self.info.aot and isinstance(func, ast.Name) and func.id in aotargs.SIGS and not self.is_local(func.id):
            # (a call a later pass wrote, `key(item)` of `sorted(xs, key=f)`: the calls in the source were rewritten)
            why = aotargs.method_args(node, func.id)
            if why is not None:
                raise Skip(node.lineno, f"{why} (aot/keyword)")
            return
        if not (self.info.aot and isinstance(func, ast.Attribute) and aotargs.SIGS):
            return
        if not any(owner.endswith("." + func.attr) for owner in aotargs.SIGS):
            return
        if isinstance(func.value, ast.Name):
            cls = self.cls_of_name(func.value.id)[0] if self.is_local(func.value.id) else None
        else:
            cls = self.obj_node_cls(func.value)
        if cls is None:
            return
        why = aotargs.method_args(node, f"{cls}.{func.attr}")
        if why is not None:
            raise Skip(node.lineno, f"{why} (aot/keyword)")

    def method_call_through(self, func: ast.Attribute, node: ast.Call) -> ir.Expr | None:
        """AOT mode (#443): `<expr>.m(args)` where the receiver is an instance that is not a name (`xs[i].m()`,
        `d[k].m()`, `a.b.m()`, `make().m()`). The receiver is evaluated once, before the arguments, and held in a
        hidden temporary; then as `method_call`. None when the receiver is not an instance with that method."""
        if not any(f"{c}.{func.attr}" in self.env for c in self.info.classes):
            return None
        cls = self.obj_node_cls(func.value)
        callee = self.env.get(f"{cls}.{func.attr}") if cls is not None else None
        if cls is None or callee is None or callee.owner != cls or len(node.args) != len(callee.params) - 1:
            return None
        if callee.return_view is not None and not self.view_call_ok:
            assert callee.return_kinds is not None
            raise Skip(node.lineno, _view_misuse(f"`{_src(node)}`", callee.return_view, callee.return_kinds))
        self.view_call_ok = False
        obj = self.value(func.value)
        if self.may_be_none(obj):
            raise _optional(node.lineno, func.value, cls, expr=True)
        if not isinstance(obj, ir.Local):
            self.no_finalizer_temp(cls, func.value, "the receiver of a method call")
        # (no hidden name: the receiver is the call's first argument, evaluated where CPython evaluates it, after
        # the operands lowered before it in the statement)
        self.hoist_ok = False
        args = [obj] + [self.dict_arg(p, a, f"{cls}.{func.attr}") for p, a in zip(callee.params[1:], node.args)]
        if not callee.pure:
            self.impure = True
        if callee.may_deopt:
            self.deopts = True
        return ir.Call(callee.returns, f"{cls}.{func.attr}", tuple(args))

    def aot_sys_exit(self, node: ast.Call) -> list[ir.Stmt]:
        return self.aot_exit(node.args, node.lineno)

    def aot_exit(self, args: list[ast.expr] | tuple[ast.expr, ...], line: int, raised: bool = False) -> list[ir.Stmt]:
        """`sys.exit(arg)` and `raise SystemExit(arg)`. Tier S3e: `text` is CPython's `str` of the instance where it
        differs from the status's decimal (`sys.exit()` and `sys.exit(None)` are `SystemExit()`, `''`; `raise
        SystemExit(None)` keeps the None, `'None'`; a bool is `'True'` / `'False'`), read by an `__exit__`."""
        if not args:
            return [ir.SysExit(None, "")]
        if len(args) != 1:
            raise Skip(line, "sys.exit() takes at most one argument")
        arg = args[0]
        if isinstance(arg, ast.Constant) and arg.value is None:
            return [ir.SysExit(None, "None" if raised else "")]
        val = self.value(arg)
        boolean = val.type == Type.BOOL
        if boolean:
            val = ir.BoolToInt(Type.I64, val)
        if val.type not in (Type.I64, Type.STR):
            raise Skip(line, f"sys.exit() expects an int, a str or None, not {TYPE_NAME[val.type]} (aot/exc-type)")
        # (tier S3a: a str is written to standard error, status 1)
        return self.take() + [ir.SysExit(val, "bool" if boolean else None)]

    def aot_raise(self, node: ast.Raise) -> list[ir.Stmt]:
        """Tier S3a (design 4.3.3): `raise C`, `raise C()` and `raise C(arg)` of a built-in exception class of
        `aotexc`; `raise SystemExit(...)` is `sys.exit(...)`. The argument is evaluated, then the exception is
        raised, as CPython constructs the instance first. Tier S3b: a bare `raise` and `raise e` in a handler raise the
        exception it holds again; `raise X from Y` evaluates `Y` (its arguments) and drops it."""
        line = node.lineno
        handlers = frozenset(v for v in self.handler_vars if v) if self.handler_vars else None
        form = aotexc.classify_raise(node, self.builtin, handlers)
        if isinstance(form, aotexc.Refusal):
            raise Skip(line, f"{form.message} ({form.rule})")
        if form.cls in aotexc.USER:                                   # tier S3d: `raise _tpN` of a user exception object
            cause = form.cause
            while isinstance(cause, aotexc.RaiseForm):
                if cause.args:
                    cv = self.value(cause.args[0])
                    if cv.type is not Type.STR and not (cause.cls == "KeyError" and cv.type in (Type.I64, Type.F64, Type.BOOL)):
                        raise Skip(line, f"`from {cause.cls}({_src(cause.args[0])})`: the argument is a "
                                         f"{TYPE_NAME.get(cv.type, cv.type.value)} (aot/exc-args)")
                    self.temp(cv)
                cause = cause.cause
            obj = self.value(node.exc)                                # type: ignore[arg-type]
            return self.take() + [ir.Raise(form.cls, "", None, False, False, obj)]
        if form.cls == "":
            held = getattr(node, "tp_reraise", None)
            if held is None:
                raise Skip(line, "`raise` of an exception the handler does not hold (aot/exc-use)")
            return [ir.Reraise(*held)]
        if form.cls == "SystemExit":
            return self.aot_exit(form.args, line, raised=True)
        arg = form.args[0] if form.args else None
        val = None
        raw = False
        if arg is not None and getattr(arg, "tp_assert_msg", False):
            # `assert c, m` of a `m` that is not a str literal: AssertionError(m), whose text is str(m); its repr shows `m`
            # as it is (`AssertionError(7)`, `AssertionError('a')` for a str)
            inner = arg.args[0]                                         # type: ignore[attr-defined]
            iv = self.value(inner)
            if iv.type is Type.STR:
                val = iv
            elif iv.type in (Type.I64, Type.F64, Type.BOOL):
                val, raw = ir.StrOf(Type.STR, iv, repr=False), True
            else:
                raise Skip(line, f"`assert ..., {_src(inner)}`: the message is a {TYPE_NAME.get(iv.type, iv.type.value)}, "
                                 "the AOT mode takes a str, int, float or bool (aot/exc-args)")
        elif arg is not None:
            val = self.value(arg)
        if arg is not None:
            keyerror = form.cls == "KeyError"
            if val.type not in ((Type.STR, Type.I64, Type.F64, Type.BOOL) if keyerror else (Type.STR,)):
                raise Skip(line, f"`{form.cls}({_src(arg)})`: the argument is a {TYPE_NAME.get(val.type, val.type.value)}, "
                                 f"the AOT mode takes {'an int, float, bool or str' if keyerror else 'a str'} (aot/exc-args)")
        cause = form.cause
        while isinstance(cause, aotexc.RaiseForm):
            if cause.args:                      # `from C(msg)`: `msg` is evaluated (after the exception's own argument)
                if val is not None and not isinstance(val, (ir.Const, ir.Local)):
                    val = self.temp(val)
                cv = self.value(cause.args[0])
                if cv.type is not Type.STR and not (cause.cls == "KeyError" and cv.type in (Type.I64, Type.F64, Type.BOOL)):
                    raise Skip(line, f"`from {cause.cls}({_src(cause.args[0])})`: the argument is a "
                                     f"{TYPE_NAME.get(cv.type, cv.type.value)} (aot/exc-args)")
                self.temp(cv)
            cause = cause.cause
        if val is None:
            return [ir.Raise(form.cls, "")]
        return self.take() + [ir.Raise(form.cls, "", val, form.cls == "KeyError", raw)]

    def aot_setargs(self, node: ast.Call) -> list[ir.Stmt]:
        """Tier S3d: `BaseException.__init__(self, *args)` of a user exception object: `args` becomes what it is given, so
        the text of `str(e)` is `''` for none, `str(a)` for one, the repr of the tuple for more, and `argk` records how
        CPython shows it in `repr(e)` (0 none, 1 one str, 3 one number or bool, 2 a tuple)."""
        line = node.lineno
        selfn, cls = node.args[0], node.args[1].value                  # type: ignore[attr-defined]
        vals: list[ir.Expr] = []
        for a in node.args[2:]:
            v = self.value(a)
            if v.type not in (Type.STR, Type.I64, Type.F64, Type.BOOL):
                raise Skip(line, f"`{_src(a)}`: an exception's argument is a str, int, float or bool, not a "
                                 f"{TYPE_NAME.get(v.type, v.type.value)} (aot/exc-args)")
            if len(node.args) > 3 and not isinstance(v, (ir.Const, ir.Local)):
                v = self.temp(v)
            vals.append(v)
        if not vals:
            text: ir.Expr = ir.Const(Type.STR, "")
            argk = 0
        elif len(vals) == 1:
            text, argk = (vals[0], 1) if vals[0].type is Type.STR else (ir.StrOf(Type.STR, vals[0], repr=False), 3)
        else:
            text, argk = ir.Const(Type.STR, "("), 2
            for i, v in enumerate(vals):
                if i:
                    text = ir.StrConcat(Type.STR, text, ir.Const(Type.STR, ", "))
                text = ir.StrConcat(Type.STR, text, ir.StrOf(Type.STR, v, repr=True))
            text = ir.StrConcat(Type.STR, text, ir.Const(Type.STR, ")"))
        obj = ir.Local(Type.OBJ, selfn.id)                             # type: ignore[attr-defined]
        self.impure = True
        return self.take() + [ir.FieldSet(obj, cls, aotexc.TEXT_FIELD, text),
                              ir.FieldSet(obj, cls, aotexc.ARGK_FIELD, ir.Const(Type.I64, argk))]

    def aot_try(self, node: ast.Try) -> list[ir.Stmt]:
        """Tier S3b (design 4.3.3): `try` / `except` / `else`. What is known at the head of the `try` (interval guards,
        `not None` facts) holds at a handler only for the names nothing in the whole statement assigns: the body may
        have stopped anywhere."""
        line = node.lineno
        killed = _stored_names(node.body) | _stored_names(node.orelse) | _stored_names(node.finalbody)
        for h in node.handlers:
            killed |= _stored_names(h.body)
        entry, nn_entry = self.refined, set(self.not_none)
        body = self.block(node.body)
        orelse = self.block(node.orelse)
        out: list[ir.Handler] = []
        for h in node.handlers:
            form = aotexc.classify_except(h, self.builtin)
            if isinstance(form, aotexc.Refusal):
                raise Skip(h.lineno, f"{form.message} ({form.rule})")
            self.refined = {k: v for k, v in entry.items() if k not in killed}
            self.not_none = nn_entry - killed
            self.handler_vars.append(h.name)
            hb = self.block(h.body)
            self.handler_vars.pop()
            bind = getattr(h, "tp_bind", None)
            if bind is not None:
                hb = (ir.ExcBind(*bind), *hb)
            out.append(ir.Handler(aotexc.handler_ranges(form.classes), hb))
        final: tuple[ir.Stmt, ...] = ()
        if node.finalbody:              # tier S3c: it runs after the body stopped anywhere, as a handler starts
            self.refined = {k: v for k, v in entry.items() if k not in killed}
            self.not_none = nn_entry - killed
            final = self.block(node.finalbody)
        self.refined = {k: v for k, v in entry.items() if k not in killed}
        self.not_none = nn_entry - killed
        return [ir.Try(body, tuple(out), orelse, final)]

    def aot_time_sleep(self, node: ast.Call) -> list[ir.Stmt]:
        line = node.lineno
        if len(node.args) != 1:
            raise Skip(line, "time.sleep() takes one argument")
        val = self.value(node.args[0])
        if val.type == Type.I64:
            val = ir.ToFloat(Type.F64, val)
        elif val.type == Type.BOOL:
            val = ir.ToFloat(Type.F64, ir.BoolToInt(Type.I64, val))
        if val.type != Type.F64:
            raise Skip(line, f"time.sleep() expects a float or int, not {TYPE_NAME[val.type]}")
        return self.take() + [ir.TimeSleep(val)]

    def math_call(self, attr: str, node: ast.Call) -> ir.Expr | None:
        try:
            func = ir.MathFunc(attr)
        except ValueError:
            return None
        if func in (ir.MathFunc.NAN_PAIR, ir.MathFunc.ROUND, ir.MathFunc.ROUND_N):
            return None                         # (#443: the tuple pass's own and `round`, not attributes of `math`)
        if not self.info.aot and func not in _DEFAULT_MATH_FUNCS:
            return None
        if len(node.args) != MATH_ARITY[func]:
            return None
        self.hoist_ok = False
        args = [self.value(a) for a in node.args]
        if self.info.aot and func in _MATH_INT_FUNCS:
            if args[0].type == Type.I64:
                return args[0]
            if args[0].type == Type.F64:
                return ir.MathCall(Type.I64, func, (args[0],))
        if self.info.aot and func in _MATH_BOOL_FUNCS:
            if args[0].type in (Type.I64, Type.F64):
                farg = ir.ToFloat(Type.F64, args[0]) if args[0].type == Type.I64 else args[0]
                return ir.MathCall(Type.BOOL, func, (farg,))
        if all(e.type in (Type.I64, Type.F64) for e in args):
            return ir.MathCall(Type.F64, func, tuple(
                ir.ToFloat(Type.F64, e) if e.type == Type.I64 else e for e in args))
        # math's own conversion of an object (or a bool): call `math.<func>` as an object.
        if self.local_math:
            raise Skip(node.lineno, f"`{_src(node)}` takes an argument that is not a number: with the `import math` "
                                    "in this function it is compiled only for int and float arguments")
        self.impure = True
        callee = ir.GetAttr(Type.OBJ, ir.Global(Type.OBJ, "math"), attr)
        return ir.CallObject(Type.OBJ, callee, tuple(self.boxed(e, a)
                                                     for e, a in zip(args, node.args)))

    def boxed(self, e: ir.Expr, node: ast.AST) -> ir.Expr:
        if e.type == Type.NONE:
            raise Skip(node.lineno, f"uses the result of `{_src(node)}`, which returns None")
        return _box(e)

    def coerce(self, value: ir.Expr, target: Type, node: ast.AST, what: str) -> ir.Expr:
        if value.type == target:
            return value
        if target is Type.STR_OPT and self.info.aot and value.type is Type.STR:
            return value                                        # tier S2a: a str is a `str | None`
        if target is Type.STR_OPT and self.info.aot and isinstance(value, ir.Const) and value.value is None:
            return ir.Const(Type.STR_OPT, None)
        if target is Type.STR and self.info.aot and value.type is Type.STR_OPT:
            raise _optional(getattr(node, "lineno", 0), node)            # tier S2a
        if target in STR_LISTS and isinstance(value, ir.NewList) and self.info.aot:
            return ir.StrListDisplay(target, ())                 # tier S1b: `x: list[str] = []`
        if target is Type.STR_OPT_LIST and isinstance(value, ir.StrListDisplay) and value.type is Type.STR_LIST:
            # tier S2a: a display of str bound where a list[str | None] is wanted is one (a new list; a list name of
            # str is not, lists are invariant)
            return ir.StrListDisplay(Type.STR_OPT_LIST, value.elts)
        if target == Type.OBJ and (value.type in ir.SCALARS or value.type == Type.INT):
            return ir.Box(Type.OBJ, value)
        if target == Type.INT and value.type == Type.I64:
            return ir.ToInt(Type.INT, value)
        extra = ""
        if value.type == Type.INT:
            extra = " (it may be an int beyond i64 here: it cannot be a native i64)"
        elif value.type == Type.OBJ:
            extra = " (CPython would keep the object as it is; there is no conversion to make)"
        elif value.type == Type.I64 and target == Type.F64:
            extra = " (CPython keeps an int there, it does not convert it to float)"
        raise Skip(getattr(node, "lineno", 0),
                   f"`{_src(node)}` is {TYPE_NAME[value.type]}, but {what} is "
                   f"{TYPE_NAME[target]}{extra}")

    # --- intervals ---

    def interval(self, e: ir.Expr) -> Interval:
        if isinstance(e, ir.Const) and e.type == Type.I64:
            return (e.value, e.value)  # type: ignore[return-value]
        if isinstance(e, ir.Local) and e.type == Type.I64:
            base = (self.bounds.get(e.name) if e.name in self.range_vars or e.name in self.acc_vars
                    else TOP)
            if base is None:
                return None
            return _meet(base, self.refined.get(e.name))
        if isinstance(e, ir.Len) or (isinstance(e, (ir.StrQuery, ir.ListSize)) and e.type == Type.I64):
            return (0, LEN_MAX)
        if isinstance(e, ir.Cond) and e.type == Type.I64:      # AOT mode: either branch
            return _join(self.interval(e.then), self.interval(e.orelse))
        if isinstance(e, ir.TupleIndex) and e.type == Type.I64:    # AOT mode: any element
            out = self.interval(e.elements[0])
            for x in e.elements[1:]:
                out = _join(out, self.interval(x))
            return out
        if isinstance(e, (ir.BinOp, ir.UnaryOp)) and e.type == Type.I64:
            if isinstance(e, ir.BinOp) and e.op in (ir.BinOpKind.FLOORDIV, ir.BinOpKind.MOD):
                a, b = self.interval(e.left), self.interval(e.right)
                if a is None or b is None:
                    return None
                return _clamp(_div_interval(e.op, a, b))
            if isinstance(e, ir.BinOp) and e.op in (ir.BinOpKind.TRUEDIV, ir.BinOpKind.LSHIFT,
                                                    ir.BinOpKind.RSHIFT, ir.BinOpKind.OR,
                                                    ir.BinOpKind.XOR):
                return TOP
            # ADD/SUB/MUL/NEG/POS: an op that overflows deopts, so only in-range results flow on
            r = self._result_interval(e)
            return None if r is None else _clamp(r)
        return TOP

    def note_assign(self, name: str, value: ir.Expr) -> None:
        """`name = value` was lowered: record the value's interval for the local (acc_vars) and end
        any guard on it."""
        if name in self.acc_vars and not self.dead and value.type == Type.I64:
            iv = self.interval(value)
            if iv is not None:
                self.found_bounds[name] = _join(self.found_bounds.get(name), iv)
        self.refined.pop(name, None)
        self.not_none.discard(name)
        if value.type is Type.STR or isinstance(value, ir.New) \
                or (isinstance(value, ir.Local) and value.name in self.not_none):
            self.not_none.add(name)                 # tier S2a: a str, a new object or a proved name is not None

    def narrowed(self, cond: ir.Expr, truth: bool, base: dict[str, tuple[int, int]]
                 ) -> tuple[dict[str, tuple[int, int]], bool]:
        """(`base` narrowed by `cond` being `truth`, whether a bound read a local with no interval
        yet). Same rules as verify._Checker.refinements."""
        self.refined = base
        found, bottom = {}, False
        stack = [(cond, truth)]
        while stack:
            c, t = stack.pop()
            if isinstance(c, ir.UnaryOp) and c.op == ir.UnaryOpKind.NOT:
                stack.append((c.operand, not t))
            elif isinstance(c, (ir.And, ir.Or)) and (isinstance(c, ir.And) == t):
                stack += [(c.left, t), (c.right, t)]
            elif isinstance(c, ir.Compare) and c.left.type == Type.I64 and c.right.type == Type.I64:
                kind = c.op if t else _NEGATE[c.op]
                for local, other, k in ((c.left, c.right, kind), (c.right, c.left, _SWAP[kind])):
                    if isinstance(local, ir.Local):
                        iv = self.interval(other)
                        if iv is None:
                            bottom = True
                        else:
                            _narrow(found, local.name, _bound(k, iv))
        out = dict(base)
        for name, iv in found.items():
            _narrow(out, name, iv)
        return out, bottom

    def recordable(self, e: ir.BinOp) -> bool:
        """`proven` exists for ADD/SUB/MUL, and for FLOORDIV/MOD by a Const power of two >= 1 of a
        value known to be >= 0 (the back end then emits a shift / mask); the verifier re-proves
        both and cannot re-prove anything else."""
        if e.op in (ir.BinOpKind.ADD, ir.BinOpKind.SUB, ir.BinOpKind.MUL):
            return True
        if e.op in (ir.BinOpKind.FLOORDIV, ir.BinOpKind.MOD):
            d = e.right.value if isinstance(e.right, ir.Const) else None
            a = self.interval(e.left)
            return (type(d) is int and d >= 1 and d & (d - 1) == 0
                    and a is not None and a[0] >= 0)
        return False

    def proved(self, e: ir.BinOp | ir.UnaryOp) -> bool:
        """The i64 operation provably does not deopt (no overflow, exact division)."""
        if isinstance(e, ir.UnaryOp):
            if e.op == ir.UnaryOpKind.POS:
                return True
            a = self.interval(e.operand)
            return a is None or a[0] > I64_MIN
        a, b = self.interval(e.left), self.interval(e.right)
        if a is None or b is None:
            return True  # no value reaches here (yet)
        if e.op == ir.BinOpKind.TRUEDIV:
            return all(-EXACT_INT_FLOAT <= v <= EXACT_INT_FLOAT for v in (*a, *b))
        if e.op == ir.BinOpKind.MOD:
            return True  # the runtime computes -2**63 % -1 == 0 (ir.BinOp); only a raise remains
        if e.op == ir.BinOpKind.FLOORDIV:
            return not (a[0] == I64_MIN and b[0] <= -1 <= b[1])
        r = self._result_interval(e)
        return r is None or (r[0] >= I64_MIN and r[1] <= I64_MAX)

    def _result_interval(self, e: ir.BinOp | ir.UnaryOp) -> Interval:
        if isinstance(e, ir.UnaryOp):
            a = self.interval(e.operand)
            if a is None:
                return None
            if e.op == ir.UnaryOpKind.INVERT:
                return (~a[1], ~a[0])
            return a if e.op == ir.UnaryOpKind.POS else (-a[1], -a[0])
        a, b = self.interval(e.left), self.interval(e.right)
        if a is None or b is None:
            return None
        if e.op == ir.BinOpKind.ADD:
            return (a[0] + b[0], a[1] + b[1])
        if e.op == ir.BinOpKind.SUB:
            return (a[0] - b[1], a[1] - b[0])
        if e.op == ir.BinOpKind.MUL:
            products = [x * y for x in a for y in b]
            return (min(products), max(products))
        if e.op == ir.BinOpKind.AND:    # a non-negative operand bounds the result to [0, its max]
            his = [x[1] for x in (a, b) if x[0] >= 0]
            return (0, min(his)) if his else TOP
        return TOP


# --- helpers -------------------------------------------------------------------------------------

_NEGATE = {ir.CompareKind.EQ: ir.CompareKind.NE, ir.CompareKind.NE: ir.CompareKind.EQ,
           ir.CompareKind.LT: ir.CompareKind.GE, ir.CompareKind.GE: ir.CompareKind.LT,
           ir.CompareKind.LE: ir.CompareKind.GT, ir.CompareKind.GT: ir.CompareKind.LE}
_SWAP = {ir.CompareKind.EQ: ir.CompareKind.EQ, ir.CompareKind.NE: ir.CompareKind.NE,
         ir.CompareKind.LT: ir.CompareKind.GT, ir.CompareKind.GT: ir.CompareKind.LT,
         ir.CompareKind.LE: ir.CompareKind.GE, ir.CompareKind.GE: ir.CompareKind.LE}


def _clamp(iv: tuple[int, int]) -> tuple[int, int]:
    return (max(iv[0], I64_MIN), min(iv[1], I64_MAX))


def _meet(a: tuple[int, int], b: tuple[int, int] | None) -> tuple[int, int]:
    """`a` narrowed by `b`; an empty meet (unreachable code) leaves `a`, which is still sound."""
    if b is None:
        return a
    lo, hi = max(a[0], b[0]), min(a[1], b[1])
    return (lo, hi) if lo <= hi else a


def _narrow(facts: dict[str, tuple[int, int]], name: str, iv: tuple[int, int] | None) -> None:
    if iv is not None:
        cur = facts.get(name)
        facts[name] = iv if cur is None else _meet(cur, iv)


def _bound(kind: ir.CompareKind, other: tuple[int, int]) -> tuple[int, int] | None:
    """The interval of `x` when `x <kind> e` is true and `e` lies in `other` (verify._bound)."""
    lo, hi = other
    K = ir.CompareKind
    out = {K.LT: (I64_MIN, hi - 1), K.LE: (I64_MIN, hi), K.GT: (lo + 1, I64_MAX),
           K.GE: (lo, I64_MAX), K.EQ: (lo, hi)}.get(kind)
    return out if out is not None and out[0] <= out[1] else None


def _div_interval(op: ir.BinOpKind, a: tuple[int, int], b: tuple[int, int]) -> tuple[int, int]:
    """Result interval of I64 FLOORDIV / MOD (verify._div_interval)."""
    if op == ir.BinOpKind.MOD:
        if b[0] > 0:
            return (0, b[1] - 1)
        if b[1] < 0:
            return (b[0] + 1, 0)
        d = max(abs(b[0]), abs(b[1]), 1)
        return (-(d - 1), d - 1)
    if b[0] > 0 or b[1] < 0:
        corners = [x // y for x in a for y in b]
        return (min(corners), max(corners))
    m = max(abs(a[0]), abs(a[1]))
    return (-m, m)


def _stored_names(stmts: Iterable[ast.stmt]) -> set[str]:
    """Every name stored (assigned, augmented, loop target) anywhere in `stmts`."""
    return {n.id for st in stmts for n in ast.walk(st)
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}


def _at(s: ir.Stmt, k: int | None) -> ir.Stmt:
    """`s` with source statement number `k` on it and on each statement of its body that has none
    yet (a statement lowered from a nested source statement already has its own)."""
    changes: dict = {}
    for fl in dataclasses.fields(s):
        v = getattr(s, fl.name)
        if isinstance(v, tuple) and v and all(isinstance(x, ir.Stmt) for x in v):
            nv = tuple(x if x.stmt is not None else _at(x, k) for x in v)
            if any(a is not b for a, b in zip(nv, v)):
                changes[fl.name] = nv
    if s.stmt is None and k is not None:
        changes["stmt"] = k
    return dataclasses.replace(s, **changes) if changes else s


def _none_facts(cond: ir.Expr, truth: bool) -> set[str]:
    """AOT mode, tier S2a: the `str | None` locals `cond` proves not None when it evaluates to `truth`."""
    if isinstance(cond, ir.Is) and isinstance(cond.left, ir.Const) and cond.left.value is None:
        cond = dataclasses.replace(cond, left=cond.right, right=cond.left)          # `None is x`
    if isinstance(cond, ir.Is) and isinstance(cond.right, ir.Const) and cond.right.value is None \
            and isinstance(cond.left, ir.Local) and cond.left.type in (Type.STR_OPT, Type.OBJ):
        return {cond.left.name} if cond.negate == truth else set()        # (OBJ: a `C | None` class local)
    if isinstance(cond, ir.And) and truth:
        return _none_facts(cond.left, True) | _none_facts(cond.right, True)
    if isinstance(cond, ir.Or) and not truth:
        return _none_facts(cond.left, False) | _none_facts(cond.right, False)
    if isinstance(cond, ir.UnaryOp) and cond.op is ir.UnaryOpKind.NOT:
        return _none_facts(cond.operand, not truth)
    return set()


def _unnarrow_against_none(e: ir.Expr, other: ir.Expr) -> ir.Expr:
    """`x is None` where x reads as proved (a StrNarrow): the comparison is of the `str | None` value itself."""
    if isinstance(e, ir.StrNarrow) and isinstance(other, ir.Const) and other.value is None:
        return e.value
    return e


def _diverges(body: tuple[ir.Stmt, ...]) -> bool:
    """Control never reaches the end of `body`: it ends in a return, break or continue, or in an
    `if` whose branches both do (verify.py reads these as unreachable states too)."""
    if not body:
        return False
    last = body[-1]
    if isinstance(last, (ir.Return, ir.ReturnTuple, ir.Break, ir.Continue, ir.SysExit, ir.Raise, ir.Reraise)):  # (AOT: ...)
        return True
    if isinstance(last, ir.If):
        return _diverges(last.then) and _diverges(last.orelse)
    if isinstance(last, ir.Try):        # tier S3b: the end is reached by the body and the `else`, or by a handler
        if _diverges(last.final):       # tier S3c: a `finally` that never ends decides
            return True
        return (_diverges(last.body) or _diverges(last.orelse)) and all(_diverges(h.body) for h in last.handlers)
    return False


def _walk(x):
    if isinstance(x, (tuple, list)):
        for y in x:
            yield from _walk(y)
    elif dataclasses.is_dataclass(x) and not isinstance(x, type):
        yield x
        for f in dataclasses.fields(x):
            yield from _walk(getattr(x, f.name))


def _closed(fn: ir.Function, env: dict[str, ir.Function], seen: frozenset[str] = frozenset()) -> bool:
    """`fn` runs no user code: no GetAttr, CallObject, Truth, CompareObj, ObjToFloat, GetItem,
    Contains, Format, StoreItem, ForObj or OBJ BinOp, and calls only closed functions."""
    for n in _walk(fn.body):
        if isinstance(n, (ir.GetAttr, ir.CallObject, ir.Truth, ir.CompareObj, ir.ObjToFloat,
                          ir.GetItem, ir.Contains, ir.Format, ir.StoreItem, ir.ForObj)):
            return False
        if isinstance(n, ir.BinOp) and n.type == Type.OBJ:
            return False
        if isinstance(n, ir.Call):
            callee = env.get(n.function)
            if callee is None or n.function in seen or not _closed(callee, env, seen | {fn.name}):
                return False
    return True


def _box(e: ir.Expr) -> ir.Expr:
    return ir.Box(Type.OBJ, e) if e.type in ir.SCALARS or e.type == Type.INT else e


def _trivial(e: ir.Expr) -> bool:
    """No effect, cannot raise, cannot deopt: may be evaluated in any order, or twice."""
    if isinstance(e, (ir.Const, ir.Local, ir.Len)):
        return True
    if isinstance(e, (ir.ToFloat, ir.ToInt)):
        return _trivial(e.operand)
    if isinstance(e, ir.UnaryOp):
        return (e.op == ir.UnaryOpKind.NOT or e.type == Type.F64) and _trivial(e.operand)
    if isinstance(e, ir.BinOp):
        return e.type == Type.F64 and e.op in (ir.BinOpKind.ADD, ir.BinOpKind.SUB,
                                               ir.BinOpKind.MUL) \
            and _trivial(e.left) and _trivial(e.right)
    if isinstance(e, (ir.Compare, ir.And, ir.Or)):
        return _trivial(e.left) and _trivial(e.right)
    return False


def _creation_kind(node: ast.expr) -> str | None:
    """How a statement's value creates a native array: "iota" `list(range(n))`, "fill" `[v] * n`,
    "copy" `name[:]` (whether `name` is an array is decided by the caller), else None."""
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "list" \
            and not node.keywords and len(node.args) == 1 and _is_range_call(node.args[0]) \
            and len(node.args[0].args) == 1:
        return "iota"
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult) \
            and isinstance(node.left, ast.List) and len(node.left.elts) == 1 \
            and not isinstance(node.left.elts[0], ast.Starred):
        return "fill"
    if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) \
            and isinstance(node.slice, ast.Slice) and node.slice.lower is None \
            and node.slice.upper is None and node.slice.step is None:
        return "copy"
    return None


def _simple(node: ast.expr) -> bool:
    return isinstance(node, (ast.Name, ast.Constant))


def _is_print_call(node: ast.expr) -> bool:
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print"


def _is_range_call(node: ast.expr) -> bool:
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
        and node.func.id == "range" and not node.keywords and 1 <= len(node.args) <= 3 \
        and not any(isinstance(a, ast.Starred) for a in node.args)


def _int_literal(node: ast.expr) -> int | None:
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub) \
            and isinstance(node.operand, ast.Constant) and type(node.operand.value) is int:
        return -node.operand.value
    return None


def _falls_through(body: tuple[ir.Stmt, ...]) -> bool:
    if not body:
        return True
    last = body[-1]
    if isinstance(last, (ir.Return, ir.ReturnTuple, ir.Raise, ir.Reraise)):       # (a Raise: the error a builtin raises)
        return False
    if isinstance(last, ir.If):
        return _falls_through(last.then) or _falls_through(last.orelse)
    if isinstance(last, ir.Try):        # tier S3b
        if not _falls_through(last.final):
            return False
        return (_falls_through(last.body) and _falls_through(last.orelse)) or any(_falls_through(h.body) for h in last.handlers)
    if isinstance(last, ir.While):
        forever = isinstance(last.cond, ir.Const) and last.cond.value is True
        return not forever or _breaks(last.body)
    return True


def _breaks(body: tuple[ir.Stmt, ...]) -> bool:
    """A `break` of this loop (not of a nested one)."""
    for s in body:
        if isinstance(s, ir.Break):
            return True
        if isinstance(s, ir.If) and (_breaks(s.then) or _breaks(s.orelse)):
            return True
        if isinstance(s, ir.Try) and (_breaks(s.body) or _breaks(s.orelse) or any(_breaks(h.body) for h in s.handlers)
                                        or _breaks(s.final)):
            return True
    return False


__all__ = ["lower"]
