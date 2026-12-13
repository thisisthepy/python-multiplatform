"""AOT mode, tier S2a: tuple values of a fixed shape (design 4.3.2, "Tuples").

A `tuple[int, str, ...]` is immutable and its shape is in its type, so a tuple held by a local or passed to a parameter
has no observable identity in the subset this step accepts (no `is`, no `id`, never stored into a container or a
field): this pass splits every such tuple into one local per element before the function is lowered, on the AST the
lowering reads, after Pyrefly has typed the original source. Each element local is typed by the tuple's element kind
(the injected `kinds` entries, or an annotation the rewrite writes), so the lowering, the verifier and the back end see
plain ints, floats, bools and strs and add nothing for tuples.

What is rewritten, with CPython's meaning kept:

* `t = (a, b)` / `t: tuple[int, str] = (a, b)`: each element evaluated in order, then bound (through temporaries when
  an element reads the tuple's own elements, CPython builds the whole tuple before binding); `t = u` copies the element
  locals; `t = f(...)` of a program function returning a fixed tuple is the unboxed multi-value return of tier K
  (`t__0, t__1 = f(...)`, an `ir.Unpack`).
* `t[k]` for a constant k inside the shape (negative counted from the end); `len(t)`; `a, b = t`; `a, b = x, y`
  (the swap idiom: every value first, then the names, left to right).
* `t[a:b:c]` with every bound absent or an int constant: the tuple of the element locals it takes (Python's own slice
  rules give the positions), wherever a tuple name is accepted; another bound, or a step of 0, is refused.
* `t[i]` for any other int index, of a tuple whose elements share one kind: a call of the marker `TUPLE_INDEX`
  with the index first and the element locals after it, which the lowering makes an `ir.TupleIndex` (CPython's
  index rules: negative counted from the end, `IndexError: tuple index out of range`). A tuple whose element kinds
  differ gives a union for a variable index, which the AOT mode does not type: refused.
* `t == u`, `!=`, `<`, `<=`, `>`, `>=`: CPython's tuple rich comparison (Objects/tupleobject.c tuplerichcompare): the
  first index whose items differ decides with the operator, else the lengths do. Items are compared by `==` here, which
  for int, bool and str is what CPython's identity-or-equality test gives; a float item makes it depend on identity
  (NaN), so a comparison of tuples with a float element is refused (aot/identity), as for lists.
* `x in t`: `x == t[0] or x == t[1] ...` (identity-or-equality; refused for float, as above).
* `print(t)`, `str(t)`, `repr(t)`, `f"{t}"`: the repr, `(1, 'a')`, and `(1,)` for one element.
* `for v in t` over a tuple whose elements share one kind: a hidden index over `range(len(t))` and `v` the element.
* `return t` in a function declared `-> tuple[...]`: the elements (`return t__0, t__1`); `return f(...)` of such a
  call: the elements through temporaries.
* tier S2b: `t = x.popitem()` is `t__0, t__1 = x.popitem()`, and `return x.popitem()` goes through temporaries as a
  call does; the lowering checks that `x` is a dict whose key and value types are the elements' (`ir.DictPopItem`).
* a parameter `p: tuple[int, str]` of a module-level function is one parameter per element, and every call of that
  function passes a tuple name or a tuple display as the elements.

A `list[tuple[int, str]]` (elements int, float, bool or str) is split the same way, into one
list per element position, `L__0: list[int]` and `L__1: list[str]`: a tuple read out of a list is an immutable value
with no identity in this subset, so the parallel lists hold exactly what CPython's list holds, and every alias of the
list (a name, a parameter) holds the same parallel list objects, so a change through one is seen through all. Each list
operation is applied to every element list in turn, the index and the values evaluated once, first, in CPython's order;
an operation that fails (IndexError, ValueError) fails on the first element list, before any of them changed. Covered:
a display of tuple names or displays, `[]`, another such list, `+`, `*`, a slice, `list(M)`; `append`, `insert`,
`extend`, `pop` (as a statement or bound to a tuple or unpacked), `clear`, `reverse`, `L[i] = t`, `del L[i]`, `del
L[a:b]`, `L += M`; `len(L)`, `L[i]` bound, unpacked, indexed by a constant (`L[i][0]` is `L__0[i]`), printed or compared
when `i` is a name or a constant; `L.sort()` / `L.sort(reverse=r)` of int and str elements; `for t in L` / `for a, b in L` (CPython's list iterator: the length is read at each
step); `print(L)` / `str` / `repr` / f-strings (the repr is built in a loop before the statement, so the statement may
call nothing else); passing to a `list[tuple[...]]` parameter of a module function; returning one from a module
function declared `-> list[tuple[...]]` (#443 S2: `-> tuple[list[A], list[B]]`, each element list the list object
itself, so aliases hold) and binding such a call's value to a name; `t in L`, `L.count(t)`,
`L.index(t)`, `L.remove(t)` and `==` / `<` ... of two such lists with no float element (a search or an ordering is a loop
before the statement too; `index` / `remove` raise CPython's ValueError through the same method of an empty list[int]).

Anything else that reads or binds a tuple name leaves the function uncompiled with a finding naming it (`problems`),
never a guess.

A tuple field of a class (`p: tuple[int, str]`) is split into one field per element (`p__0`, `p__1`) and read or
stored through a local name wherever a tuple name is accepted; a tuple parameter of a method or of `__init__` is split
as a module function's, and so is every call of it (`o.m(...)`, `C(...)`). Both are rewritten by the name alone, so
only a name every class declares the same way is split (`_split_fields`, `_split_methods`)."""

from __future__ import annotations

import ast
import copy
import re
from dataclasses import dataclass, field

from typedpython.comprehensions import KEYSORT

ELEMENT_KINDS = ("int", "float", "bool", "str")
LIST_ELEMENT_KINDS = ("int", "float", "bool", "str")    # (a list of tuples: one list per element)
TUPLE_INDEX = "__tp_tuple_index"   # `t[i]`: TUPLE_INDEX(i, t__0, t__1, ...), lowered to ir.TupleIndex
_SEQ = "__"                     # element locals are `<name>__<i>`
# tier T1c (#443): the critical section around one operation on lists of tuples another thread may reach (all the element
# lists of each list under ONE lock, the stripe of its first element list), and around the element fields of a list of
# tuples field of an instance another thread may reach (the instance's lock). Written only in a program with threads, only
# for a list or an instance the thread-escape analysis says may be shared; lowered to ir.TupleLock.
TLOCK = "__tp_tlock"
TUNLOCK = "__tp_tunlock"
OLOCK = "__tp_olock"
OUNLOCK = "__tp_ounlock"
TUNLOCK_ELSE = "__tp_tunlock_else"     # the same section's unlock on the other path of an `if` (a `for` step that ends)
LOCK_MARKERS = (TLOCK, TUNLOCK, OLOCK, OUNLOCK, TUNLOCK_ELSE)
_TEMP_LIST = re.compile(r"_tp[tfr]\d+")    # the pass's own hidden lists: fresh copies and displays, never shared
# builtins that change no list: a hoisted read may move over them (tier T1c)
_QUIET_CALLS = frozenset({"len", "str", "repr", "abs", "int", "float", "bool", "ord", "chr", "min", "max", "round"})


def _marker(fn: str, names: list[str]) -> ast.stmt:
    return ast.Expr(value=ast.Call(func=_name(fn), args=[_name(n) for n in names], keywords=[]))


def _is_marker(s: ast.stmt) -> bool:
    return isinstance(s, ast.Expr) and isinstance(s.value, ast.Call) and isinstance(s.value.func, ast.Name) \
        and s.value.func.id in LOCK_MARKERS

Kinds = dict[str, dict[str, list[tuple[int, str]]]]


# #443 S2 step B: the compiled classes of the program being split; an element may be an instance of one (a reference
# to the same object). Set by `split` for the tree it rewrites.
_CLASSES: set[str] = set()


def _class_kind(i: ast.expr) -> str | None:
    """`Box` or `prog.Box` (as Pyrefly spells it) of a compiled class -> "Box"."""
    name = ast.unparse(i).strip("'\"")
    last = name.rsplit(".", 1)[-1]
    return last if last in _CLASSES else None


def shape_of(kind: str | None) -> tuple[str, ...] | None:
    """`tuple[int, str]` -> ("int", "str"); None for anything else (a variable-length tuple, another element kind)."""
    if not kind:
        return None
    # (Pyrefly spells a str built from literals `LiteralString`, also inside a tuple: a str, as frontend._aot_kind reads
    # it for any other local)
    kind = kind.replace("typing.LiteralString", "str").replace("LiteralString", "str")
    try:
        e = ast.parse(kind, mode="eval").body
    except SyntaxError:
        return None
    if not (isinstance(e, ast.Subscript) and isinstance(e.value, ast.Name) and e.value.id == "tuple"):
        return None
    items = e.slice.elts if isinstance(e.slice, ast.Tuple) else [e.slice]
    out = []
    for i in items:
        if isinstance(i, ast.Name) and i.id in ELEMENT_KINDS:
            out.append(i.id)
        elif _class_kind(i) is not None:
            out.append(_class_kind(i))                  # type: ignore[arg-type]
        elif shape_of(ast.unparse(i)) is not None:
            out.append(ast.unparse(i))      # #443 S2 step A: a nested tuple, an element local split by the next pass
        else:
            return None
    return tuple(out) or None


def _dict_key_shape(kind: str | None) -> tuple[str, ...] | None:
    """Tier S2b: `dict[tuple[int, str], V]` -> ("int", "str"); None for anything else."""
    if not kind:
        return None
    try:
        e = ast.parse(kind.replace("typing.", ""), mode="eval").body
    except SyntaxError:
        return None
    if not (isinstance(e, ast.Subscript) and isinstance(e.value, ast.Name) and e.value.id in ("dict", "Dict")
            and isinstance(e.slice, ast.Tuple) and len(e.slice.elts) == 2):
        return None
    shape = shape_of(ast.unparse(e.slice.elts[0]))
    return shape if shape is not None and "float" not in shape else None


def annotation_shape(ann: ast.expr | None) -> tuple[str, ...] | None:
    return shape_of(ast.unparse(ann)) if ann is not None else None


def list_shape_of(kind: str | None) -> tuple[str, ...] | None:
    """`list[tuple[int, str]]` -> ("int", "str"); None for anything else."""
    if not kind or not kind.startswith("list[") or not kind.endswith("]"):
        return None
    return shape_of(kind[5:-1])


def annotation_list_shape(ann: ast.expr | None) -> tuple[str, ...] | None:
    return list_shape_of(ast.unparse(ann)) if ann is not None else None


@dataclass
class Split:
    kinds: Kinds
    problems: dict[str, str] = field(default_factory=dict)      # IR function name -> skip reason ("line N: ...")
    # tier T1c: function -> element list -> (the element lists of its list of tuples, may that list be shared); only in a
    # program with threads
    groups: dict[str, dict[str, tuple[tuple[str, ...], bool]]] = field(default_factory=dict)


class _Problem(Exception):
    def __init__(self, line: int, message: str) -> None:
        super().__init__(message)
        self.line = line
        self.message = message


def _nested(shape: tuple[str, ...] | None) -> bool:
    return bool(shape) and any(k.startswith("tuple[") for k in shape)     # type: ignore[union-attr]


def _leaves(base: str, kind: str) -> list[tuple[str, str]]:
    """The leaf names and kinds of a tuple element `base` of `kind` as the later passes name them (`t__1` of
    `tuple[int, str]` -> `t__1__0: int`, `t__1__1: str`); a scalar element is itself."""
    shape = shape_of(kind)
    if shape is None:
        return [(base, kind)]
    return [x for i, k in enumerate(shape) for x in _leaves(f"{base}{_SEQ}{i}", k)]


def _flat_kinds(shape: tuple[str, ...]) -> list[tuple[str, str]]:
    return [x for i, k in enumerate(shape) for x in _leaves(f"_{i}", k)]


def _leaf_kinds(shape: tuple[str, ...]) -> list[str]:
    """#443 S2: the kinds of a shape's leaves, in order (a list of nested tuples has one element list per leaf)."""
    return [k for _, k in _flat_kinds(shape)]


def _nested_pieces(cells: list[ast.expr], shape: tuple[str, ...]) -> list[ast.expr]:
    """#443 S2: the f-string pieces of the repr of a nested tuple given as its leaf values, in order."""
    it = iter(cells)

    def build(sh: tuple[str, ...]) -> list[ast.expr]:
        parts: list[ast.expr] = [ast.Constant("(")]
        for i, k in enumerate(sh):
            if i:
                parts.append(ast.Constant(", "))
            inner = shape_of(k)
            if inner is not None:
                parts += build(inner)
            else:
                parts.append(ast.FormattedValue(value=next(it), conversion=ord("r"), format_spec=None))
        parts.append(ast.Constant(",)" if len(sh) == 1 else ")"))
        return parts

    return build(shape)


def _flat_annotation(shape: tuple[str, ...]) -> ast.expr:
    kinds = [k for i, k in enumerate(shape) for _, k in _leaves(f"_{i}", k)]
    return ast.parse(f"tuple[{', '.join(kinds)}]", mode="eval").body


def split(tree: ast.Module, kinds: Kinds, shared=None) -> Split:
    """Rewrite every function of `tree` in place (module functions and methods) and return the element locals' kinds
    beside the others, and the functions this step cannot compile with the reason. `shared` (tier T1c): `(function,
    name) -> bool`, may the list of tuples (or the instance) `name` be reached by another thread; None in a program
    without threads, whose rewrite does not change."""
    _CLASSES.clear()
    _CLASSES.update(c.name for c in tree.body if isinstance(c, ast.ClassDef))
    out = Split({q: {n: list(v) for n, v in d.items()} for q, d in kinds.items()})
    fields, lfields = _split_fields(tree)
    functions: list[tuple[str, ast.FunctionDef, bool]] = []
    for s in tree.body:
        if isinstance(s, ast.FunctionDef):
            functions.append((s.name, s, True))
        elif isinstance(s, ast.ClassDef):
            functions += [(f"{s.name}.{m.name}", m, False) for m in s.body if isinstance(m, ast.FunctionDef)]
    methods, inits, mlists, ilists = _split_methods(tree, fields)
    mreturns = _method_returns(tree, fields)
    params = {q: [annotation_shape(a.annotation) for a in fn.args.args] for q, fn, top in functions if top}
    lparams = {q: [annotation_list_shape(a.annotation) for a in fn.args.args] for q, fn, top in functions if top}
    returns = {q: annotation_shape(fn.returns) for q, fn, _ in functions}
    # (#443 S2: a module function declared `-> list[tuple[...]]` returns its element lists, one out slot each)
    lreturns = {q: s for q, fn, top in functions if top and (s := annotation_list_shape(fn.returns)) is not None}
    for q, fn, top in functions:
        if not top and not any(annotation_shape(a.annotation) or annotation_list_shape(a.annotation)
                               for a in fn.args.args) and not _mentions_tuples(fn, out.kinds.get(q, {}), {**fields, **lfields}):
            continue
        work = _Function(q, fn, top, out.kinds.setdefault(q, {}), params, returns, lparams, fields, methods, inits,
                         mreturns, lreturns, mlists, ilists, lfields)
        work.shared_fn = shared
        original = copy.deepcopy(fn)
        try:
            work.run()
            if shared is not None and work.lists:
                out.groups[q] = {c: (tuple(work.elem(b, i) for i in range(len(_leaf_kinds(sh)))), work.is_shared(b))
                                 for b, sh in work.lists.items() for c in
                                 (work.elem(b, i) for i in range(len(_leaf_kinds(sh))))}
            if _nested(returns.get(q)):
                fn.returns = _flat_annotation(returns[q])          # type: ignore[arg-type]
            if q in lreturns:
                fn.returns = ast.parse(f"tuple[{', '.join(f'list[{k}]' for k in _leaf_kinds(lreturns[q]))}]", mode="eval").body
        except _Problem as p:
            # (the function is left as it was; the lowering is told not to compile it)
            fn.args, fn.body, fn.returns = original.args, original.body, original.returns
            out.problems[q] = f"line {p.line}: {p.message}"
    return out


def _split_fields(tree: ast.Module) -> tuple[dict[str, tuple[str, ...]], dict[str, tuple[str, ...]]]:
    """Split every tuple field of a class into one field per element (`p: tuple[int, str]` -> `p__0: int`, `p__1:
    str`, also in `__slots__`) and return the attribute names split, with their shapes.

    A tuple has no identity in the accepted subset, so the fields hold what CPython's one field holds. An attribute
    `o.p` is rewritten by name alone, so a name is split only when every declaration of it in the program's classes
    (a field or a method) is a tuple field of one shape: Pyrefly has checked that `o.p` names a declared attribute, and
    then every `o.p` is such a field. Another tuple field is left as written (the class is then refused with the
    field's type).

    #443 S2: a list of tuples field (`ps: list[tuple[int, str]]`) is split the same way into one list field per element
    (`ps__0: list[int]`, `ps__1: list[str]`); those names and shapes are the second dict returned."""
    classes = [c for c in tree.body if isinstance(c, ast.ClassDef)]
    decl: dict[str, set[object]] = {}
    for c in classes:
        for st in c.body:
            if isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name):
                ls = annotation_list_shape(st.annotation)
                decl.setdefault(st.target.id, set()).add(annotation_shape(st.annotation) or (
                    ("list", ls) if ls is not None else "other"))
            elif isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
                decl.setdefault(st.name, set()).add("other")
    found: dict[str, tuple[str, ...]] = {}
    lfound: dict[str, tuple[str, ...]] = {}
    for attr, shapes in decl.items():
        if len(shapes) != 1:
            continue
        [shape] = shapes
        if isinstance(shape, tuple) and len(shape) == 2 and shape[0] == "list" and isinstance(shape[1], tuple):
            if all(k in LIST_ELEMENT_KINDS for k in shape[1]) \
                    and not any(f"{attr}{_SEQ}{i}" in decl for i in range(len(shape[1]))):
                lfound[attr] = shape[1]
        elif isinstance(shape, tuple) and not any(f"{attr}{_SEQ}{i}" in decl for i in range(len(shape))):
            found[attr] = shape
    if not found and not lfound:
        return found, lfound
    for c in classes:
        body: list[ast.stmt] = []
        for st in c.body:
            if isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name) and st.target.id in found \
                    and st.value is None:
                attr = st.target.id
                body += [ast.copy_location(ast.AnnAssign(target=_name(f"{attr}{_SEQ}{i}", ast.Store()),
                                                         annotation=_name(k), value=None, simple=1), st)
                         for i, k in enumerate(found[attr])]
                continue
            if isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name) and st.target.id in lfound \
                    and st.value is None:
                attr = st.target.id
                body += [ast.copy_location(ast.AnnAssign(
                    target=_name(f"{attr}{_SEQ}{i}", ast.Store()),
                    annotation=ast.Subscript(value=_name("list"), slice=_name(k), ctx=ast.Load()),
                    value=None, simple=1), st) for i, k in enumerate(lfound[attr])]
                continue
            if isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name) \
                    and st.targets[0].id == "__slots__" and isinstance(st.value, (ast.Tuple, ast.List)):
                elts: list[ast.expr] = []
                for e in st.value.elts:
                    if isinstance(e, ast.Constant) and isinstance(e.value, str) and (e.value in found or e.value in lfound):
                        n = len(found[e.value]) if e.value in found else len(lfound[e.value])
                        elts += [ast.Constant(f"{e.value}{_SEQ}{i}") for i in range(n)]
                    else:
                        elts.append(e)
                st.value.elts = elts
            body.append(st)
        c.body = body
    return found, lfound


def _split_methods(tree: ast.Module, fields: dict[str, tuple[str, ...]]) -> tuple[
        dict[str, list[tuple[str, ...] | None]], dict[str, list[tuple[str, ...] | None]],
        dict[str, list[tuple[str, ...] | None]], dict[str, list[tuple[str, ...] | None]]]:
    """The methods whose tuple parameters are split, one parameter per element, as a module function's are: the method
    names (a call `o.m(...)` is rewritten by the name alone, so every declaration of `m` in the program's classes is a
    method with the same parameter types, as `_split_fields` requires of a field) and the classes whose `__init__` is
    split (a call `C(...)` names its class). Each maps to the tuple shape of every parameter after `self` (None for
    another type); the last two map the same names to the list of tuples shape of every parameter (#443 S2)."""
    seen: dict[str, list[object]] = {}
    inits: dict[str, list[tuple[str, ...] | None]] = {}
    ilists: dict[str, list[tuple[str, ...] | None]] = {}
    mlists: dict[str, list[tuple[str, ...] | None]] = {}
    for c in tree.body:
        if not isinstance(c, ast.ClassDef):
            continue
        for st in c.body:
            if isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name):
                seen.setdefault(st.target.id, []).append("field")
                continue
            if not isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            args = st.args.args[1:]
            shapes = [annotation_shape(a.annotation) for a in args]
            lshapes = [annotation_list_shape(a.annotation) for a in args]      # (#443 S2: list of tuples parameters)
            if st.name == "__init__":
                if any(x is not None for x in shapes + lshapes):
                    inits[c.name] = shapes
                    ilists[c.name] = lshapes
                continue
            seen.setdefault(st.name, []).append(
                (tuple(ast.unparse(a.annotation) if a.annotation is not None else "" for a in args), tuple(shapes),
                 tuple(lshapes)))
    methods: dict[str, list[tuple[str, ...] | None]] = {}
    for name, decls in seen.items():
        if name in fields or len(set(decls)) != 1 or not isinstance(decls[0], tuple):
            continue
        shapes, lshapes = list(decls[0][1]), list(decls[0][2])
        if any(x is not None for x in shapes + lshapes):
            methods[name] = shapes
            mlists[name] = lshapes
    return methods, inits, mlists, ilists


def _method_returns(tree: ast.Module, fields: dict[str, tuple[str, ...]]) -> dict[str, tuple[str, ...]]:
    """The method names whose every declaration in the program's classes is a method returning a fixed tuple of one
    shape: a call `o.m(...)` of one is then a tuple-returning call by its name alone (as `_split_methods`)."""
    seen: dict[str, set[object]] = {}
    for c in tree.body:
        if isinstance(c, ast.ClassDef):
            for st in c.body:
                if isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name):
                    seen.setdefault(st.target.id, set()).add("field")
                elif isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    seen.setdefault(st.name, set()).add(annotation_shape(st.returns) or "other")
    return {n: next(iter(v)) for n, v in seen.items()                          # type: ignore[misc]
            if n not in fields and len(v) == 1 and isinstance(next(iter(v)), tuple)}


def _mentions_tuples(fn: ast.FunctionDef, fkinds: dict[str, list[tuple[int, str]]],
                     fields: dict[str, tuple[str, ...]] | None = None) -> bool:
    if any(shape_of(k) or list_shape_of(k) for v in fkinds.values() for _, k in v):
        return True
    if fields and any(isinstance(n, ast.Attribute) and n.attr in fields for n in ast.walk(fn)):
        return True
    return any(isinstance(n, ast.AnnAssign) and (annotation_shape(n.annotation) or annotation_list_shape(n.annotation))
               for n in ast.walk(fn)) \
        or any(isinstance(n, ast.Tuple) and isinstance(n.ctx, ast.Load) for n in ast.walk(fn))


def _popitem(e: ast.expr) -> bool:
    """`x.popitem()` (tier S2b: a dict's, which the lowering checks)."""
    return isinstance(e, ast.Call) and isinstance(e.func, ast.Attribute) and e.func.attr == "popitem" \
        and not e.args and not e.keywords


def _name(id_: str, ctx: ast.expr_context | None = None) -> ast.Name:
    return ast.Name(id=id_, ctx=ctx or ast.Load())


def _pure(e: ast.expr) -> bool:
    """Evaluating `e` again is unobservable (a name or a constant)."""
    return isinstance(e, (ast.Name, ast.Constant)) or (
        isinstance(e, ast.UnaryOp) and isinstance(e.op, ast.USub) and isinstance(e.operand, ast.Constant))


def _item(e: ast.expr) -> bool:
    """`L__k[i]` with a name or constant index: an element of an item of a list of tuples. Reading it again reads the
    same value (the comparison calls nothing), and every element list has one length, so the first read raises any
    IndexError."""
    return isinstance(e, ast.Subscript) and isinstance(e.value, ast.Name) and not isinstance(e.slice, ast.Slice) \
        and _pure(e.slice)


def _const_int(e: ast.expr | None) -> int | None:
    """An int literal, or the negation of one; None for anything else."""
    if isinstance(e, ast.Constant) and type(e.value) is int:
        return e.value
    if isinstance(e, ast.UnaryOp) and isinstance(e.op, ast.USub) and isinstance(e.operand, ast.Constant) \
            and type(e.operand.value) is int:
        return -e.operand.value
    return None


def slice_positions(n: int, sl: ast.Slice) -> list[int] | None:
    """The element positions `t[a:b:c]` takes from a tuple of `n` elements when every bound is absent or an int
    constant (CPython's slice rules, through Python's own); None when a bound is anything else (the new tuple's length
    is then known only at run time) or the step is 0 (CPython's ValueError at run time, left to the refusal)."""
    parts = []
    for p in (sl.lower, sl.upper, sl.step):
        if p is None:
            parts.append(None)
            continue
        v = _const_int(p)
        if v is None:
            return None
        parts.append(v)
    if parts[2] == 0:
        return None
    return list(range(n))[slice(*parts)]


def _field(e: ast.expr) -> bool:
    """`o.p__k`: an element field of a split tuple field read through a local name. Reading it again reads the same
    value as long as nothing runs in between (a comparison calls nothing)."""
    return isinstance(e, ast.Attribute) and isinstance(e.value, ast.Name)


def _same(x: ast.expr, y: ast.expr) -> bool:
    """`x` and `y` are one value (the same name, or equal constants of one type)."""
    if isinstance(x, ast.Name) and isinstance(y, ast.Name):
        return x.id == y.id
    if isinstance(x, ast.Attribute) and isinstance(y, ast.Attribute):
        return x.attr == y.attr and _same(x.value, y.value)
    if isinstance(x, ast.Constant) and isinstance(y, ast.Constant):
        return type(x.value) is type(y.value) and x.value == y.value
    return False


def _repr_pieces(elements: list[ast.expr], tuples: dict[str, tuple[str, ...]] | None = None) -> list[ast.expr]:
    """The f-string pieces of a tuple's repr: `(`, each element's repr joined by `, `, `,` for one element, `)`. A
    nested element (a tuple local in `tuples`, #443 S2 step A) is its own repr, element by element."""
    parts: list[ast.expr] = [ast.Constant("(")]
    for i, e in enumerate(elements):
        if i:
            parts.append(ast.Constant(", "))
        if tuples and isinstance(e, ast.Name) and e.id in tuples:
            parts += _repr_pieces([_name(f"{e.id}{_SEQ}{j}") for j in range(len(tuples[e.id]))], tuples)
            continue
        parts.append(ast.FormattedValue(value=e, conversion=ord("r"), format_spec=None))
    parts.append(ast.Constant(",)" if len(elements) == 1 else ")"))
    return parts


class _Function:
    def __init__(self, qname: str, fn: ast.FunctionDef, top: bool, kinds: dict[str, list[tuple[int, str]]],
                 params: dict[str, list[tuple[str, ...] | None]], returns: dict[str, tuple[str, ...] | None],
                 lparams: dict[str, list[tuple[str, ...] | None]] | None = None,
                 fields: dict[str, tuple[str, ...]] | None = None,
                 methods: dict[str, list[tuple[str, ...] | None]] | None = None,
                 inits: dict[str, list[tuple[str, ...] | None]] | None = None,
                 mreturns: dict[str, tuple[str, ...]] | None = None,
                 lreturns: dict[str, tuple[str, ...]] | None = None,
                 mlists: dict[str, list[tuple[str, ...] | None]] | None = None,
                 ilists: dict[str, list[tuple[str, ...] | None]] | None = None,
                 lfields: dict[str, tuple[str, ...]] | None = None) -> None:
        self.lfields = lfields or {}                        # (#443 S2: list of tuples fields -> their shapes)
        self.mlists, self.ilists = mlists or {}, ilists or {}  # (#443 S2: list of tuples parameters of methods)
        self.q, self.fn, self.top, self.kinds = qname, fn, top, kinds
        self.lreturns = lreturns or {}                      # module functions returning a list of tuples -> its shape
        self.fields = fields or {}                          # tuple fields split by _split_fields -> their shapes
        self.methods = methods or {}                        # method names whose tuple parameters are split
        self.inits = inits or {}                            # class names whose `__init__` tuple parameters are split
        self.mreturns = mreturns or {}                      # method names that return a fixed tuple -> its shape
        cls = qname.split(".", 1)[0]
        self.split_params = top or (fn.name == "__init__" and cls in self.inits) or (
            fn.name != "__init__" and fn.name in self.methods)
        self.params, self.returns, self.lparams = params, returns, lparams or {}
        self.names = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name)} | {a.arg for a in fn.args.args}
        # (the names the function binds: a builtin or a program function of that name is shadowed)
        self.locals = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load)} \
            | {a.arg for a in fn.args.args}
        self.tuples: dict[str, tuple[str, ...]] = {}
        self.lists: dict[str, tuple[str, ...]] = {}         # list[tuple[...]] names -> the element shape
        self.pre: list[ast.stmt] = []                       # statements the current statement needs first
        self.quiet_pre: list[ast.stmt] = []                 # such statements whose move is unobservable (#443 S2)
        self.temp_n = 0
        # tier T1c: a program with threads; a list of tuples another thread may reach is read and changed in critical
        # sections (`locked`), and a whole item read inside an expression is read first, into temporaries (`lpre`)
        self.shared_fn = None
        self.lpre: list[ast.stmt] = []
        self.header: tuple[set[int], set[int], bool, bool] = (set(), set(), False, False)

    # -- tier T1c: lists of tuples another thread may reach

    def is_shared(self, base: str) -> bool:
        """May the list of tuples (or the instance) `base` of this function be reached by another thread?"""
        if self.shared_fn is None or _TEMP_LIST.fullmatch(base):
            return False
        return bool(self.shared_fn(self.q, base))

    def locked(self, stmts: list[ast.stmt]) -> list[ast.stmt]:
        """`stmts` (element list operations and nothing that runs program code) as one critical section of every shared
        list of tuples they touch: `TLOCK(its element lists...)`, the statements, `TUNLOCK(...)`. Unchanged when none is
        shared. Markers already inside are dropped (one section)."""
        if self.shared_fn is None:
            return stmts
        body = [x for x in stmts if not _is_marker(x)]
        cols = {self.elem(b, i): b for b, sh in self.lists.items() for i in range(len(_leaf_kinds(sh)))}
        bases: list[str] = []
        for st in body:
            for n in ast.walk(st):
                if not isinstance(n, ast.Name) or n.id not in cols:
                    continue
                if not isinstance(n.ctx, ast.Load) and not (isinstance(st, ast.AugAssign) and st.target is n):
                    continue                    # (binding an element list to a name is no operation on the list)
                b = cols[n.id]
                if b not in bases and self.is_shared(b):
                    bases.append(b)
        if not bases:
            return body
        names = [self.elem(b, i) for b in bases for i in range(len(_leaf_kinds(self.lists[b])))]
        return [_marker(TLOCK, names), *body, _marker(TUNLOCK, names)]

    def olocked(self, obj: str, stmts: list[ast.stmt]) -> list[ast.stmt]:
        """The element field reads or stores of a list of tuples field of `obj` under the instance's lock, when shared."""
        if not self.is_shared(obj):
            return stmts
        return [_marker(OLOCK, [obj]), *stmts, _marker(OUNLOCK, [obj])]

    def scan_header(self, s: ast.stmt) -> None:
        """Which nodes of the expressions `s` evaluates before its body run after a call of program code (a read of an
        item moved before the statement must not pass such a call)."""
        if isinstance(s, (ast.If, ast.While)):
            roots: list[ast.AST] = [s.test]
        elif isinstance(s, ast.For):
            roots = [s.iter]
        elif isinstance(s, (ast.Try, ast.FunctionDef, ast.ClassDef)):
            roots = []
        elif isinstance(s, ast.Assign):
            roots = [s.value, *s.targets]
        elif isinstance(s, ast.AnnAssign):
            roots = [x for x in (s.value, s.target) if x is not None]
        else:
            roots = [s]
        ids: set[int] = set()
        after: set[int] = set()
        state = {"call": False}

        def visit(n: ast.AST) -> None:
            ids.add(id(n))
            if state["call"]:
                after.add(id(n))
            for c in ast.iter_child_nodes(n):
                visit(c)
            if isinstance(n, ast.Call) and not (isinstance(n.func, ast.Name) and n.func.id in _QUIET_CALLS
                                                and n.func.id not in self.locals):
                state["call"] = True

        for r in roots:
            visit(r)
        self.header = (ids, after, state["call"], isinstance(s, ast.While))

    def hoist_read(self, name: str, k: ast.expr, node: ast.expr, line: int) -> list[ast.expr]:
        """`name[k]`, an item of a shared list of tuples used inside an expression: its elements read in one critical
        section before the statement (`lpre`), into temporaries."""
        ids, after, called, in_while = self.header
        if in_while or (id(node) in after if id(node) in ids else called):
            raise _Problem(line, f"`{ast.unparse(node)}`: an item of the list of tuples `{name}`, which another thread may "
                                 "change, is read whole before the statement runs; here a call comes first (or it is "
                                 "a `while` condition), so bind the item to a name first (`t = "
                                 f"{ast.unparse(node)}`)")
        temps = [self.temp(kd, line) for kd in _leaf_kinds(self.lists[name])]
        self.lpre += self.locked([ast.Assign(targets=[_name(t, ast.Store())],
                                             value=ast.Subscript(value=c, slice=copy.deepcopy(k), ctx=ast.Load()))
                                  for t, c in zip(temps, self.comps(name))])
        return [_name(t) for t in temps]

    def hoist_value(self, e: ast.expr, node: ast.expr, kind: str, line: int, before: list[ast.stmt] | None = None
                    ) -> ast.expr:
        """`e` (a comparison of lists of tuples) computed in one critical section before the statement."""
        ids, after, called, in_while = self.header
        if in_while or (id(node) in after if id(node) in ids else called):
            raise _Problem(line, f"`{ast.unparse(node)}`: a list of tuples another thread may change is compared before "
                                 "the statement runs; here a call comes first (or it is a `while` condition), so bind "
                                 "the comparison to a name first")
        r = self.temp(kind, line)
        self.lpre += self.locked([*(before or []), ast.Assign(targets=[_name(r, ast.Store())], value=e)])
        return _name(r)

    # -- which names are tuples

    def loop_keys(self) -> None:
        """Tier S2b: the target of a loop over a dict with tuple keys (`for k in d`, `for k in d.keys()`, `for k, v in
        d.items()`) is a tuple of the key's shape: Pyrefly gives a loop target no type, so it is typed here from the
        dict's (a local's) type."""
        for n in ast.walk(self.fn):
            if not isinstance(n, ast.For):
                continue
            it, view = n.iter, "keys"
            if isinstance(it, ast.Call) and isinstance(it.func, ast.Attribute) and it.func.attr in ("keys", "items") \
                    and not it.args:
                it, view = it.func.value, it.func.attr
            if not isinstance(it, ast.Name):
                continue
            shapes = {_dict_key_shape(k) for _, k in self.kinds.get(it.id, [])}
            if len(shapes) != 1 or None in shapes:
                continue
            [shape] = shapes
            target = n.target
            if view == "items":
                target = target.elts[0] if isinstance(target, ast.Tuple) and len(target.elts) == 2 else None
            if isinstance(target, ast.Name) and not self.kinds.get(target.id):
                self.kinds[target.id] = [(n.lineno, f"tuple[{', '.join(shape)}]")]

    def find(self) -> None:
        self.loop_keys()
        if self.split_params:
            for a in self.fn.args.args:
                s = annotation_shape(a.annotation)
                if s is not None:
                    self.tuples[a.arg] = s
        for n in ast.walk(self.fn):
            if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
                s = annotation_shape(n.annotation)
                if s is not None:
                    self.claim(n.target.id, s, n.lineno)
        if self.top or self.split_params:
            for a in self.fn.args.args:
                s = annotation_list_shape(a.annotation)
                if s is not None:
                    self.claim_list(a.arg, s, a.lineno)
        for n in ast.walk(self.fn):
            if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
                s = annotation_list_shape(n.annotation)
                if s is not None:
                    self.claim_list(n.target.id, s, n.lineno)
        for name, entries in list(self.kinds.items()):
            lshapes = {list_shape_of(k) for _, k in entries}
            if lshapes == {None}:
                continue
            if None in lshapes or len(lshapes) > 1:
                raise _Problem(entries[0][0], f"local `{name}` is given a list of tuples and values of other types or "
                                              "shapes (" + ", ".join(sorted({f'`{k}`' for _, k in entries})) + ")")
            [s] = lshapes
            assert s is not None
            self.claim_list(name, s, entries[0][0])
        for name, entries in self.kinds.items():
            if name in self.lists:
                continue
            shapes = {shape_of(k) for _, k in entries}
            if shapes == {None}:
                continue
            if None in shapes or len(shapes) > 1:
                line = entries[0][0]
                raise _Problem(line, f"local `{name}` is given a tuple and values of other types or shapes ("
                               + ", ".join(sorted({f'`{k}`' for _, k in entries})) + ")")
            [s] = shapes
            assert s is not None
            self.claim(name, s, entries[0][0])
        if not self.top:
            for a in self.fn.args.args:
                if annotation_list_shape(a.annotation) is not None and not self.split_params:
                    raise _Problem(self.fn.lineno, f"parameter `{a.arg}` of the method `{self.q}` is a list of tuples, "
                                                   f"and another declaration of `{self.fn.name}` in the program's "
                                                   "classes differs, so a call `o."
                                                   f"{self.fn.name}(...)` cannot be split by its name")
                if annotation_shape(a.annotation) is not None and not self.split_params:
                    raise _Problem(self.fn.lineno, f"parameter `{a.arg}` of the method `{self.q}` is a tuple, and "
                                                   f"another declaration of `{self.fn.name}` in the program's classes "
                                                   "differs (a field, or a method with other parameter types), so "
                                                   "a call `o.{self.fn.name}(...)` cannot be split by its name")

    def claim(self, name: str, shape: tuple[str, ...], line: int) -> None:
        if name in self.tuples and self.tuples[name] != shape:
            raise _Problem(line, f"local `{name}` is given tuples of two shapes")
        for i in range(len(shape)):
            if self.elem(name, i) in self.names:
                raise _Problem(line, f"the element local `{self.elem(name, i)}` of the tuple `{name}` is a name of "
                                     "the function already")
        self.tuples[name] = shape
        for i, k in enumerate(shape):                   # #443 S2 step A: a nested element is a tuple local itself
            inner = shape_of(k)
            if inner is not None:
                self.claim(self.elem(name, i), inner, line)

    def claim_list(self, name: str, shape: tuple[str, ...], line: int) -> None:
        if name in self.lists and self.lists[name] != shape:
            raise _Problem(line, f"local `{name}` is given lists of tuples of two shapes")
        if any(k not in LIST_ELEMENT_KINDS and k not in _CLASSES for k in _leaf_kinds(shape)):
            raise _Problem(line, f"`{name}` is a `list[tuple[{', '.join(shape)}]]`; a list of tuples holds int, float, "
                                 "bool and str elements")
        for i in range(len(_leaf_kinds(shape))):
            if self.elem(name, i) in self.names:
                raise _Problem(line, f"the element list `{self.elem(name, i)}` of `{name}` is a name of the function "
                                     "already")
        self.lists[name] = shape

    def comps(self, name: str) -> list[ast.expr]:
        return [_name(self.elem(name, i)) for i in range(len(_leaf_kinds(self.lists[name])))]

    def index_temp(self, e: ast.expr, line: int, out: list[ast.stmt]) -> ast.expr:
        """`e` evaluated once, now: a constant as it is, anything else through an int temporary."""
        e = self.expr(e)
        if isinstance(e, ast.Constant) or (isinstance(e, ast.UnaryOp) and isinstance(e.operand, ast.Constant)):
            return e
        t = self.temp("int", line)
        out.append(ast.Assign(targets=[_name(t, ast.Store())], value=e))
        return _name(t)

    def values_once(self, e: ast.expr, shape: tuple[str, ...], line: int, out: list[ast.stmt],
                    what: str) -> list[ast.expr]:
        """The elements of the tuple value `e` (a tuple name, a display, a call of a program function returning one,
        an element of a list of tuples), each evaluated once, now, in order; pure ones are returned as they are."""
        called = self.tuple_call(e)
        if called is not None:
            if called != shape:
                raise _Problem(line, f"`{ast.unparse(e)}` returns a `tuple[{', '.join(called)}]` for {what} of "
                                     f"`tuple[{', '.join(shape)}]`")
            temps = [self.temp(k, line) for k in _leaf_kinds(shape)]
            out.append(ast.Assign(targets=[ast.Tuple(elts=[_name(t, ast.Store()) for t in temps], ctx=ast.Store())],
                                  value=self.expr(e)))
            return [_name(t) for t in temps]
        if isinstance(e, ast.Subscript) and isinstance(e.value, ast.Name) and e.value.id in self.lists \
                and not isinstance(e.slice, ast.Slice):
            if self.lists[e.value.id] != shape:
                raise _Problem(line, f"`{ast.unparse(e)}` is not a `tuple[{', '.join(shape)}]` ({what})")
            k = self.index_temp(e.slice, line, out)
            reads = [ast.Subscript(value=c, slice=copy.deepcopy(k), ctx=ast.Load()) for c in self.comps(e.value.id)]
            if self.is_shared(e.value.id):              # tier T1c: the item read whole, first
                temps = [self.temp(kd, line) for kd in _leaf_kinds(shape)]
                out += self.locked([ast.Assign(targets=[_name(t, ast.Store())], value=r) for t, r in zip(temps, reads)])
                return [_name(t) for t in temps]
            return reads
        els = _Exprs(self).tuple_elements(e)
        given = _Exprs(self).kinds(e)
        if els is None or len(els) != len(shape) or (given is not None and given != shape):
            raise _Problem(line, f"`{ast.unparse(e)}` is {what}, which takes a tuple name, a tuple display or a "
                                 f"tuple-returning call of the shape `tuple[{', '.join(shape)}]`")
        if _nested(shape):                              # #443 S2: a list of nested tuples takes the leaves
            els = self.flat_values([x if isinstance(x, (ast.Tuple, ast.Name)) and shape_of(k) else x
                                    for x, k in zip(els, shape)], shape, line)
        if all(_pure(x) for x in els):
            return els
        got = []
        for x, k in zip(els, _leaf_kinds(shape)):
            if _pure(x):
                got.append(x)
                continue
            t = self.temp(k, line)
            out.append(ast.Assign(targets=[_name(t, ast.Store())], value=x))
            got.append(_name(t))
        return got

    @staticmethod
    def elem(name: str, i: int) -> str:
        return f"{name}{_SEQ}{i}"

    def elems(self, name: str) -> list[ast.expr]:
        return [_name(self.elem(name, i)) for i in range(len(self.tuples[name]))]

    def temp(self, kind: str, line: int) -> str:
        while True:
            t = f"_tpt{self.temp_n}"
            self.temp_n += 1
            if t not in self.names:
                break
        self.names.add(t)
        self.kinds.setdefault(t, []).append((line, kind))
        return t

    def kind_of(self, name: str, line: int) -> str | None:
        found = [k for ln, k in self.kinds.get(name, []) if ln == line]
        return found[0] if found else None

    # -- the rewrite

    def run(self) -> None:
        self.find()
        for name, shape in list(self.tuples.items()):     # #443 S2 step A: each nested element a tuple local too
            self.claim(name, shape, self.fn.lineno)
        if not self.tuples and not self.lists and self.q not in self.lreturns \
                and not any(self.list_call(n) is not None for n in ast.walk(self.fn)) and not any(isinstance(n, ast.Tuple) for n in ast.walk(self.fn)) \
                and not any(isinstance(n, ast.Attribute) and n.attr in (*self.fields, *self.lfields) for n in ast.walk(self.fn)):
            return
        for name, shape in self.lists.items():            # every element list typed wherever the list is bound
            for line, k in self.kinds.get(name, []):
                if list_shape_of(k) is not None:
                    for i, ek in enumerate(_leaf_kinds(shape)):
                        self.kinds.setdefault(self.elem(name, i), []).append((line, f"list[{ek}]"))
        for name, shape in self.tuples.items():           # every element local typed wherever the tuple is bound
            for line, k in self.kinds.get(name, []):
                if shape_of(k) is not None:
                    for i, ek in enumerate(shape):
                        self.kinds.setdefault(self.elem(name, i), []).append((line, ek))
        if self.split_params:
            args: list[ast.arg] = []
            for a in self.fn.args.args:
                s = self.tuples.get(a.arg) if annotation_shape(a.annotation) is not None else None
                ls = self.lists.get(a.arg) if annotation_list_shape(a.annotation) is not None else None
                if ls is not None:
                    args += [ast.copy_location(ast.arg(arg=self.elem(a.arg, i), annotation=ast.Subscript(
                        value=_name("list"), slice=_name(k), ctx=ast.Load())), a) for i, k in enumerate(_leaf_kinds(ls))]
                    continue
                if s is None:
                    args.append(a)
                    continue
                # (#443 S2 step A: a nested element is its leaves, named as the nested tuple local's)
                args += [ast.copy_location(ast.arg(arg=n, annotation=_name(lk)), a)
                         for i, k in enumerate(s) for n, lk in _leaves(self.elem(a.arg, i), k)]
            self.fn.args.args = args
        self.fn.body = self.block(self.fn.body)

    def block(self, body: list[ast.stmt]) -> list[ast.stmt]:
        out: list[ast.stmt] = []
        for s in body:
            saved, self.pre = self.pre, []
            saved_l, self.lpre = self.lpre, []
            saved_h = self.header
            if self.shared_fn is not None:
                self.scan_header(s)
            calls = [n for n in ast.walk(s) if isinstance(n, ast.Call) and not (
                isinstance(n.func, ast.Name) and n.func.id in ("print", "str", "repr", "len")) and not (
                isinstance(n.func, ast.Attribute) and n.func.attr in ("index", "count", "remove")
                and isinstance(n.func.value, ast.Name) and n.func.value.id in self.lists)]
            quiet, self.quiet_pre = self.quiet_pre, []
            new = self.stmt(s)
            new = self.quiet_pre + new
            self.quiet_pre = quiet
            if self.pre:
                if calls:
                    raise _Problem(s.lineno, f"`{ast.unparse(calls[0])}` is called in a statement that prints, "
                                             "searches or orders a list of tuples, which is done before the "
                                             "statement, so bind the call's value to a name first")
                new = self.pre + new
            if self.lpre:
                new = self.lpre + new
            self.pre = saved
            self.lpre, self.header = saved_l, saved_h
            for n in new:
                ast.copy_location(n, s)
                ast.fix_missing_locations(n)
                self.check_left(n)
            out += new
        return out or [ast.copy_location(ast.Pass(), body[0])] if body else out

    def check_left(self, s: ast.stmt) -> None:
        """A tuple name the rewrite did not take apart: the function is not compiled (never a tuple object)."""
        for n in ast.walk(s):
            if isinstance(n, ast.Name) and n.id in self.lists:
                raise _Problem(getattr(n, "lineno", s.lineno),
                               f"the list of tuples `{n.id}` is used where this step has no form for it (a list of "
                               "tuples is built, appended to, inserted into, extended, popped, cleared, reversed, "
                               "indexed, stored into, deleted from, iterated, printed, measured with len, searched "
                               "(`in`, `index`, `count`, `remove`), compared, sorted, passed to a module function, or returned from a module "
                               "function declared `-> list[tuple[...]]`)")
            if isinstance(n, ast.Attribute) and n.attr in self.lfields:
                raise _Problem(getattr(n, "lineno", s.lineno),
                               f"`{ast.unparse(n)}`: a list of tuples field is stored by `o.ps = value` and read by "
                               "binding it to a local name (`xs: list[tuple[...]] = o.ps`)")
            if isinstance(n, ast.Name) and n.id in self.tuples:
                raise _Problem(getattr(n, "lineno", s.lineno),
                               f"the tuple `{n.id}` is used where an AOT program has no tuple object yet (a tuple is "
                               "indexed, unpacked, compared, searched with `in`, printed, iterated, "
                               "passed to a parameter of a module function, returned, or copied to another name)")

    def stmt(self, s: ast.stmt) -> list[ast.stmt]:
        line = s.lineno
        if self.lists:
            done = self.list_stmt(s)
            if done is not None:
                return done
        if isinstance(s, (ast.Assign, ast.AnnAssign)):
            target = s.targets[0] if isinstance(s, ast.Assign) and len(s.targets) == 1 else (
                s.target if isinstance(s, ast.AnnAssign) else None)
            value = s.value
            if isinstance(target, ast.Attribute) and target.attr in self.fields:
                return self.store_field(s, target)
            if isinstance(s, ast.Assign) and any(isinstance(n, ast.Attribute) and n.attr in self.fields
                                                 for t in s.targets for n in ast.walk(t)):
                raise _Problem(line, f"`{ast.unparse(s)}`: a tuple field is stored by a single `o.p = value`")
            if isinstance(target, ast.Name) and target.id in self.tuples and value is not None:
                return self.bind(target.id, value, line, annotated=isinstance(s, ast.AnnAssign))
            if isinstance(s, ast.Assign) and isinstance(target, ast.Tuple) and value is not None \
                    and any(isinstance(e, ast.Tuple) for e in target.elts):
                return self.unpack_nested(target, value, line)              # #443 S2 step A: `a, (b, c) = t`
            if isinstance(s, ast.Assign) and isinstance(target, (ast.Tuple, ast.List)) and value is not None \
                    and all(isinstance(e, ast.Name) for e in target.elts):
                names = [e.id for e in target.elts]                         # type: ignore[union-attr]
                if any(n in self.tuples for n in names) and _popitem(value):
                    # tier S2b: `k, v = d.popitem()` of a dict with tuple keys: `(k__0, k__1), v = d.popitem()`
                    s.targets = [self.bind_elements(target)]
                    s.value = self.expr(value)
                    return [s]
                if any(n in self.tuples for n in names):
                    raise _Problem(line, f"`{ast.unparse(s)}` unpacks into a tuple name (a tuple of tuples is not in "
                                         "this step)")
                if isinstance(value, ast.Name) and value.id in self.tuples:
                    shape = self.tuples[value.id]
                    if len(shape) != len(names):
                        raise _Problem(line, f"`{ast.unparse(s)}` unpacks {len(names)} names from a tuple of "
                                             f"{len(shape)}")
                    return [ast.Assign(targets=[_name(n, ast.Store())], value=e)
                            for n, e in zip(names, self.elems(value.id))]
                if self.static_tuple(value):
                    els = _Exprs(self).tuple_elements(value) or []
                    if len(els) != len(names):
                        raise _Problem(line, f"`{ast.unparse(s)}` unpacks {len(names)} names from a tuple of {len(els)}")
                    return self.assign_all(names, els, line, kinds=_Exprs(self).kinds(value))
                got = self.list_read(value, None, line)
                if got is not None:
                    out, vals = got
                    if len(vals) != len(names):
                        raise _Problem(line, f"`{ast.unparse(s)}` unpacks {len(names)} names from a tuple of "
                                             f"{len(vals)}")
                    return out + self.assign_all(names, vals, line)
                if isinstance(value, ast.Tuple) and not any(isinstance(e, ast.Starred) for e in value.elts):
                    if len(value.elts) != len(names):
                        raise _Problem(line, f"`{ast.unparse(s)}` unpacks {len(names)} names from {len(value.elts)} "
                                             "values")
                    vals = [self.expr(e) for e in value.elts]
                    return self.assign_all(names, vals, line)
        if isinstance(s, ast.Return) and s.value is not None and self.q in self.lreturns:
            return self.return_list(s)
        if isinstance(s, ast.Return) and s.value is not None and _nested(self.returns.get(self.q)):
            return self.return_nested(s)
        if isinstance(s, ast.Return) and s.value is not None:
            shape = self.returns.get(self.q)
            if shape is not None and isinstance(s.value, ast.Name) and s.value.id in self.tuples:
                if self.tuples[s.value.id] != shape:
                    raise _Problem(line, f"`return {s.value.id}` returns a `tuple[{', '.join(self.tuples[s.value.id])}]` "
                                         f"from a function declared `tuple[{', '.join(shape)}]`")
                return [ast.Return(value=ast.Tuple(elts=self.elems(s.value.id), ctx=ast.Load()))]
            if shape is not None and isinstance(s.value, ast.Subscript) \
                    and _Exprs(self).tuple_source(s.value) is not None:
                # #443 S2 step A: `return t[k]` whose element is a nested tuple: its elements
                src = _Exprs(self).tuple_source(s.value)
                assert src is not None
                if src[1] != shape:
                    raise _Problem(line, f"`return {ast.unparse(s.value)}` returns a `tuple[{', '.join(src[1])}]` "
                                         f"from a function declared `tuple[{', '.join(shape)}]`")
                return [ast.Return(value=ast.Tuple(elts=src[0], ctx=ast.Load()))]
            if shape is not None and self.static_tuple(s.value):
                got_shape = _Exprs(self).kinds(s.value)
                if got_shape != shape:
                    raise _Problem(line, f"`return {ast.unparse(s.value)}` returns a `tuple[{', '.join(got_shape or ())}]` "
                                         f"from a function declared `tuple[{', '.join(shape)}]`")
                return [ast.Return(value=ast.Tuple(elts=_Exprs(self).tuple_elements(s.value), ctx=ast.Load()))]
            if shape is not None and (self.tuple_call(s.value) is not None or _popitem(s.value)):
                call = self.expr(s.value)
                temps = [self.temp(k, line) for k in shape]
                return [ast.Assign(targets=[ast.Tuple(elts=[_name(t, ast.Store()) for t in temps], ctx=ast.Store())],
                                   value=call),
                        ast.Return(value=ast.Tuple(elts=[_name(t) for t in temps], ctx=ast.Load()))]
        if isinstance(s, ast.For) and isinstance(s.iter, ast.Name) and s.iter.id in self.tuples:
            return self.for_tuple(s)
        if isinstance(s, ast.If):
            s.test = self.expr(s.test)
            s.body = self.block(s.body)
            s.orelse = self.block(s.orelse)
            return [s]
        if isinstance(s, ast.Try):                      # tier S3b: the blocks of a try statement
            s.body = self.block(s.body)
            for h in s.handlers:
                h.body = self.block(h.body)
            s.orelse = self.block(s.orelse)
            s.finalbody = self.block(s.finalbody)
            return [s]
        if isinstance(s, ast.While):
            before = len(self.pre)
            s.test = self.expr(s.test)
            if len(self.pre) != before or self.lpre:
                raise _Problem(line, f"`while {ast.unparse(s.test)}`: the condition prints or searches a list of "
                                     "tuples, which is computed before a statement and so would be computed once; "
                                     "bind it to a name inside the loop")
            s.body = self.block(s.body)
            s.orelse = self.block(s.orelse)
            return [s]
        if isinstance(s, ast.For):
            s.iter = self.expr(s.iter)
            s.target = self.bind_elements(s.target)     # (tier S2b: a tuple key of a dict, bound element by element)
            s.body = self.block(s.body)
            s.orelse = self.block(s.orelse)
            return [s]
        return [self.expr_stmt(s)]

    def bind_elements(self, target: ast.expr) -> ast.expr:
        """A binding target with each tuple name replaced by a tuple of its element locals (`k` -> `(k__0, k__1)`):
        a tuple read out of a dict (a loop over its keys or items, `popitem`) is bound element by element."""
        if isinstance(target, ast.Name) and target.id in self.tuples:
            return ast.copy_location(ast.Tuple(elts=[_name(self.elem(target.id, i), ast.Store())
                                                     for i in range(len(self.tuples[target.id]))], ctx=ast.Store()),
                                     target)
        if isinstance(target, (ast.Tuple, ast.List)):
            target.elts = [self.bind_elements(e) for e in target.elts]
        return target

    def expr_stmt(self, s: ast.stmt) -> ast.stmt:
        return _Exprs(self).visit(s)

    def expr(self, e: ast.expr) -> ast.expr:
        return _Exprs(self).visit(e)

    def flat_values(self, values: list[ast.expr], shape: tuple[str, ...], line: int) -> list[ast.expr]:
        """#443 S2 step A: the leaf values of a nested tuple's elements: a tuple display is taken apart, a tuple element
        local is its leaf names (bound by the next pass, which splits it)."""
        out: list[ast.expr] = []
        for e, k in zip(values, shape):
            inner = shape_of(k)
            if inner is None:
                out.append(e)
            elif isinstance(e, ast.Tuple) and len(e.elts) == len(inner) \
                    and not any(isinstance(x, ast.Starred) for x in e.elts):
                out += self.flat_values([self.expr(x) for x in e.elts], inner, line)
            elif isinstance(e, ast.Name):
                out += [_name(n) for n, _ in _leaves(e.id, k)]
            else:
                raise _Problem(line, f"`{ast.unparse(e)}` is a nested tuple given where this step takes a tuple display "
                                     "or a name (bind it to a name first)")
        return out

    def return_nested(self, s: ast.Return) -> list[ast.stmt]:
        """`return t` of a function declared to return a nested tuple: its leaves, in order (the declaration becomes
        the flat tuple of leaves at the end of the pass; a caller binds the leaves by the next passes' names)."""
        shape = self.returns[self.q]
        assert s.value is not None
        line = s.lineno
        if isinstance(s.value, ast.Name) and s.value.id in self.tuples and self.tuples[s.value.id] == shape:
            vals: list[ast.expr] = [_name(n) for n in self.elems_names(s.value.id)]
        elif isinstance(s.value, ast.Tuple) and len(s.value.elts) == len(shape):
            vals = list(s.value.elts)
        else:
            raise _Problem(line, f"`return {ast.unparse(s.value)}` of a nested tuple returns a tuple display or a "
                                 "tuple name of the declared shape")
        out = self.flat_values([v if isinstance(v, (ast.Tuple, ast.Name)) and shape_of(k) else self.expr(v)
                                for v, k in zip(vals, shape)], shape, line)
        return [ast.Return(value=ast.Tuple(elts=out, ctx=ast.Load()))]

    def elems_names(self, name: str) -> list[str]:
        return [self.elem(name, i) for i in range(len(self.tuples[name]))]

    def unpack_nested(self, target: ast.Tuple, value: ast.expr, line: int) -> list[ast.stmt]:
        """`a, (b, c) = t` of a tuple name, a nested element or a display of names and constants: each name is given
        its leaf, left to right as CPython stores them (every value is a name or a constant, read before any store
        only when no target is read by a later value)."""
        pairs: list[tuple[str, ast.expr]] = []

        def walk(tg: ast.expr, v: ast.expr) -> None:
            if isinstance(tg, ast.Name):
                if tg.id in self.tuples:
                    raise _Problem(line, f"`{tg.id}` is a tuple name unpacked into; bind the element by name first")
                pairs.append((tg.id, v))
                return
            if not isinstance(tg, ast.Tuple) or any(isinstance(x, ast.Starred) for x in tg.elts):
                raise _Problem(line, f"`{ast.unparse(tg)}` is not a name or a tuple of names")
            els = _Exprs(self).tuple_elements(v)
            if els is None:
                raise _Problem(line, f"`{ast.unparse(v)}` is unpacked as a tuple; this step unpacks a nested tuple from a "
                                     "tuple name or a display")
            if len(els) != len(tg.elts):
                raise _Problem(line, f"`{ast.unparse(tg)}` unpacks {len(tg.elts)} names from a tuple of {len(els)}")
            for t_, e in zip(tg.elts, els):
                walk(t_, e)

        walk(target, value)
        if not all(_pure(v) or _item(v) for _, v in pairs):
            raise _Problem(line, f"`{ast.unparse(target)} = {ast.unparse(value)}`: a nested unpacking takes names and "
                                 "constants (bind the values to names first)")
        return self.assign_all([n for n, _ in pairs], [v for _, v in pairs], line)

    def tuple_call(self, e: ast.expr) -> tuple[str, ...] | None:
        if isinstance(e, ast.Call) and isinstance(e.func, ast.Name) and e.func.id in self.returns \
                and e.func.id not in self.locals:
            return self.returns[e.func.id]
        if isinstance(e, ast.Call) and isinstance(e.func, ast.Attribute) and e.func.attr in self.mreturns \
                and isinstance(e.func.value, ast.Name):
            return self.mreturns[e.func.attr]        # `o.m(...)`: the lowering unpacks it (an ir.Unpack)
        return None

    def bind(self, name: str, value: ast.expr, line: int, annotated: bool) -> list[ast.stmt]:
        shape = self.tuples[name]
        targets = [self.elem(name, i) for i in range(len(shape))]
        if isinstance(value, ast.Name) and value.id in self.tuples:
            if self.tuples[value.id] != shape:
                raise _Problem(line, f"`{value.id}` is a tuple of another shape than `{name}`")
            if value.id == name:
                return [ast.Pass()]
            return self.assign_all(targets, self.elems(value.id), line, kinds=shape, annotated=annotated)
        if isinstance(value, ast.Subscript) and _Exprs(self).tuple_source(value) is not None:
            src = _Exprs(self).tuple_source(value)       # #443 S2 step A: `u = t[k]` of a nested element
            assert src is not None
            if src[1] != shape:
                raise _Problem(line, f"`{ast.unparse(value)}` is a `tuple[{', '.join(src[1])}]`, but `{name}` is a "
                                     f"`tuple[{', '.join(shape)}]`")
            return self.assign_all(targets, src[0], line, kinds=shape, annotated=annotated)
        if self.static_tuple(value):
            got_shape = _Exprs(self).kinds(value)
            if got_shape != shape:
                raise _Problem(line, f"`{ast.unparse(value)}` is a `tuple[{', '.join(got_shape or ())}]`, but `{name}` "
                                     f"is a `tuple[{', '.join(shape)}]`")
            return self.assign_all(targets, _Exprs(self).tuple_elements(value) or [], line, kinds=shape,
                                   annotated=annotated)
        if isinstance(value, ast.Tuple) and not any(isinstance(e, ast.Starred) for e in value.elts):
            if len(value.elts) != len(shape):
                raise _Problem(line, f"`{name}` is a tuple of {len(shape)}, given a display of {len(value.elts)}")
            vals = [self.expr(e) for e in value.elts]
            return self.assign_all(targets, vals, line, kinds=shape, annotated=annotated)
        got = self.list_read(value, shape, line)
        if got is not None:
            out, vals = got
            if _nested(shape):                          # #443 S2: an item of a list of nested tuples: its leaves
                leaves = [x for i, k in enumerate(shape) for x in _leaves(self.elem(name, i), k)]
                for i, k in enumerate(shape):
                    self.kinds.setdefault(self.elem(name, i), []).append((line, k))
                for n, k in leaves:
                    self.kinds.setdefault(n, []).append((line, k))
                return out + self.assign_all([n for n, _ in leaves], vals, line, kinds=tuple(k for _, k in leaves),
                                             annotated=annotated)
            return out + self.assign_all(targets, vals, line, kinds=shape, annotated=annotated)
        if _popitem(value) and len(shape) == 2:
            # tier S2b: `t = d.popitem()` is `t__0, t__1 = d.popitem()` (the lowering checks that the receiver is a
            # dict and that its key and value types are the elements')
            return [ast.Assign(targets=[ast.Tuple(elts=[_name(t, ast.Store()) for t in targets], ctx=ast.Store())],
                               value=self.expr(value))]
        called = self.tuple_call(value)
        if called is not None and _nested(called) and called == shape:
            leaves = [x for i, k in enumerate(shape) for x in _leaves(self.elem(name, i), k)]
            for i, k in enumerate(shape):
                self.kinds.setdefault(self.elem(name, i), []).append((line, k))
            for n, k in leaves:
                self.kinds.setdefault(n, []).append((line, k))
            return [ast.Assign(targets=[ast.Tuple(elts=[_name(n, ast.Store()) for n, _ in leaves], ctx=ast.Store())],
                               value=self.expr(value))]
        if called is not None:
            if called != shape:
                raise _Problem(line, f"`{ast.unparse(value)}` returns a `tuple[{', '.join(called)}]`, but `{name}` is "
                                     f"a `tuple[{', '.join(shape)}]`")
            return [ast.Assign(targets=[ast.Tuple(elts=[_name(t, ast.Store()) for t in targets], ctx=ast.Store())],
                               value=self.expr(value))]
        raise _Problem(line, f"the tuple `{name}` is bound to `{ast.unparse(value)}`; a tuple value comes from a tuple "
                             "display, another tuple name or a call of a program function returning a fixed tuple")

    def static_tuple(self, e: ast.expr) -> bool:
        """`e` is a slice with constant bounds of a tuple name or field, or a split tuple field: its elements are
        reads with nothing to evaluate first."""
        return _Exprs(self).tuple_slice(e) is not None or (
            isinstance(e, ast.Attribute) and e.attr in self.fields and isinstance(e.ctx, ast.Load))

    def store_field(self, s: ast.Assign | ast.AnnAssign, target: ast.Attribute) -> list[ast.stmt]:
        """`o.p = value` of a split tuple field: the value's elements evaluated first, in order (CPython builds the
        tuple, then stores it), then each element field stored."""
        line = s.lineno
        if not isinstance(target.value, ast.Name):
            raise _Problem(line, f"`{ast.unparse(s)}`: an AOT program stores a tuple field through a local name (bind "
                                 "the object to a name first)")
        if s.value is None:
            raise _Problem(line, f"`{ast.unparse(s)}`: a tuple field is annotated in the class body")
        shape = self.fields[target.attr]
        out: list[ast.stmt] = []
        vals = self.values_once(s.value, shape, line, out, f"stored into the field `{target.attr}`")
        # (values_once leaves only names, constants and reads of a list of tuples as they are, and moves every other
        # element, an element field read included, into a temporary first: storing the fields changes none of them)
        for i, v in enumerate(vals):
            out.append(ast.Assign(targets=[ast.Attribute(value=_name(target.value.id), attr=f"{target.attr}{_SEQ}{i}",
                                                         ctx=ast.Store())], value=v))
        return out

    def assign_all(self, targets: list[str], values: list[ast.expr], line: int,
                   kinds: tuple[str, ...] | None = None, annotated: bool = False) -> list[ast.stmt]:
        """`targets = values` with CPython's order: every value, then every name (temporaries when a later value reads
        an earlier target)."""
        read = [{n.id for n in ast.walk(v) if isinstance(n, ast.Name)} for v in values]
        clash = any(targets[i] in r for i in range(len(targets)) for r in read[i + 1:])
        if any(t in self.tuples for t in targets):
            # #443 S2 step A: a nested element is bound as a tuple (its own leaves); every value first
            out: list[ast.stmt] = []
            for i, (t, v) in enumerate(zip(targets, values)):
                if t in self.tuples:
                    out += self.bind(t, v, line, annotated)
                else:
                    out.append(ast.AnnAssign(target=_name(t, ast.Store()),
                                             annotation=ast.parse(kinds[i], mode="eval").body, value=v, simple=1)
                               if annotated and kinds else ast.Assign(targets=[_name(t, ast.Store())], value=v))
            if clash:
                raise _Problem(line, "a nested tuple assignment reads a name it assigns; bind the value to a new name "
                                     "first")
            return out

        def put(t: str, v: ast.expr, k: str | None) -> ast.stmt:
            if annotated and k is not None:
                return ast.AnnAssign(target=_name(t, ast.Store()), annotation=ast.parse(k, mode="eval").body, value=v,
                                     simple=1)
            return ast.Assign(targets=[_name(t, ast.Store())], value=v)

        if not clash:
            return [put(t, v, kinds[i] if kinds else None) for i, (t, v) in enumerate(zip(targets, values))]
        out: list[ast.stmt] = []
        temps = []
        for i, (t, v) in enumerate(zip(targets, values)):
            k = kinds[i] if kinds else self.kind_of(t, line)
            if k is None:
                raise _Problem(line, f"no type is known for `{t}` in this assignment")
            tmp = self.temp(k, line)
            temps.append(tmp)
            out.append(ast.Assign(targets=[_name(tmp, ast.Store())], value=v))
        out += [put(t, _name(tmp), kinds[i] if kinds else None) for i, (t, tmp) in enumerate(zip(targets, temps))]
        return out

    # -- lists of tuples

    def list_read(self, value: ast.expr, shape: tuple[str, ...] | None,
                  line: int) -> tuple[list[ast.stmt], list[ast.expr]] | None:
        """`L[i]` or `L.pop()` / `L.pop(i)` of a list of tuples bound to a tuple or unpacked: the statements that
        evaluate the index once, and one value per element list (None when `value` is neither)."""
        name, op, arg = None, None, None
        if isinstance(value, ast.Subscript) and isinstance(value.value, ast.Name) and value.value.id in self.lists \
                and not isinstance(value.slice, ast.Slice):
            name, op, arg = value.value.id, "index", value.slice
        elif isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute) and value.func.attr == "pop" \
                and isinstance(value.func.value, ast.Name) and value.func.value.id in self.lists \
                and not value.keywords and len(value.args) <= 1:
            name, op, arg = value.func.value.id, "pop", (value.args[0] if value.args else None)
        if name is None:
            return None
        if shape is not None and self.lists[name] != shape:
            raise _Problem(line, f"`{ast.unparse(value)}` is a `tuple[{', '.join(self.lists[name])}]`, bound to a "
                                 f"`tuple[{', '.join(shape)}]`")
        out: list[ast.stmt] = []
        k = self.index_temp(arg, line, out) if arg is not None else None
        vals: list[ast.expr] = []
        for c in self.comps(name):
            if op == "index":
                vals.append(ast.Subscript(value=c, slice=copy.deepcopy(k), ctx=ast.Load()))
            else:
                vals.append(ast.Call(func=ast.Attribute(value=c, attr="pop", ctx=ast.Load()),
                                     args=[copy.deepcopy(k)] if k is not None else [], keywords=[]))
        if self.is_shared(name):
            # tier T1c: every element read (or popped) in one critical section, into temporaries
            temps = [self.temp(kd, line) for kd in _leaf_kinds(self.lists[name])]
            out += self.locked([ast.Assign(targets=[_name(t, ast.Store())], value=v) for t, v in zip(temps, vals)])
            return out, [_name(t) for t in temps]
        if op == "pop" and len(vals) > 1:
            # (every pop is a value of its own: bind them in order, each element list loses its item together)
            temps = [self.temp(kd, line) for kd in _leaf_kinds(self.lists[name])]
            out += [ast.Assign(targets=[_name(t, ast.Store())], value=v) for t, v in zip(temps, vals)]
            vals = [_name(t) for t in temps]
        return out, vals

    def store_list_field(self, s: ast.Assign | ast.AnnAssign, target: ast.Attribute) -> list[ast.stmt]:
        """`o.ps = value` of a split list of tuples field (#443 S2): the value is a list of tuples (a name, or a list
        expression bound to a hidden name first), then each element list is stored into its field, the same list
        objects, so an alias of the value sees a change made through the field."""
        line = s.lineno
        if isinstance(s, ast.AnnAssign) or not isinstance(target.value, ast.Name):
            raise _Problem(line, f"`{ast.unparse(s)}`: a list of tuples field is stored by `o.ps = value` through a "
                                 "local name")
        shape = self.lfields[target.attr]
        assert s.value is not None
        saved, self.pre = self.pre, []
        if isinstance(s.value, ast.Name) and s.value.id in self.lists:
            src: str | None = s.value.id
        else:
            src = self.hidden_list(s.value, shape, line)
        out = self.pre
        self.pre = saved
        if src is None or self.lists.get(src) != shape:
            raise _Problem(line, f"`{ast.unparse(s)}`: the field `{target.attr}` is a `list[tuple[{', '.join(shape)}]]` "
                                 "and is given a list of tuples of that shape")
        return out + self.olocked(target.value.id, [
            ast.Assign(targets=[ast.Attribute(value=_name(target.value.id), attr=f"{target.attr}{_SEQ}{i}",
                                              ctx=ast.Store())], value=_name(self.elem(src, i)))
            for i in range(len(_leaf_kinds(shape)))])

    def hidden_list(self, value: ast.expr, shape: tuple[str, ...], line: int) -> str:
        """`value` bound to a new hidden list of tuples of `shape` before the statement (`pre`); its name."""
        while True:
            name = f"_tpf{self.temp_n}"
            self.temp_n += 1
            if name not in self.names and all(self.elem(name, i) not in self.names for i in range(len(_leaf_kinds(shape)))):
                break
        self.claim_list(name, shape, line)
        self.pre += self.list_value(name, value, line)
        return name

    def list_value(self, name: str, value: ast.expr, line: int) -> list[ast.stmt]:
        """`L = value` for a list of tuples `L`: one assignment per element list."""
        shape = self.lists[name]
        targets = [self.elem(name, i) for i in range(len(_leaf_kinds(shape)))]
        out: list[ast.stmt] = []

        def other(e: ast.expr) -> str | None:
            if isinstance(e, ast.Name) and e.id in self.lists:
                if self.lists[e.id] != shape:
                    raise _Problem(line, f"`{e.id}` is a list of tuples of another shape than `{name}`")
                return e.id
            return None

        if isinstance(value, ast.BinOp) and isinstance(value.op, ast.Add):
            for side in ("left", "right"):                  # (`a[:2] + b * 2`: each list expression bound first)
                x = getattr(value, side)
                if not isinstance(x, (ast.Name, ast.List)) and self.list_operand(x) is not None:
                    saved, self.pre = self.pre, []
                    made = self.as_list(x, line)
                    out += self.pre
                    self.pre = saved
                    setattr(value, side, _name(made))       # type: ignore[arg-type]
        cols: list[ast.expr]
        field_obj: str | None = None
        if isinstance(value, ast.List):
            rows = [self.values_once(e, shape, line, out, f"an item of the list `{name}`") for e in value.elts]
            cols = [ast.List(elts=[r[i] for r in rows], ctx=ast.Load()) for i in range(len(_leaf_kinds(shape)))]
            if not rows:
                return [ast.AnnAssign(target=_name(t, ast.Store()), annotation=ast.Subscript(
                    value=_name("list"), slice=_name(k), ctx=ast.Load()), value=c, simple=1)
                        for t, k, c in zip(targets, _leaf_kinds(shape), cols)]
        elif other(value) is not None:
            cols = self.comps(value.id)                                         # type: ignore[union-attr]
        elif isinstance(value, ast.Attribute) and value.attr in self.lfields and isinstance(value.value, ast.Name) \
                and isinstance(value.ctx, ast.Load):
            # #443 S2: `xs = o.ps` of a list of tuples field binds its element lists, the same list objects
            if self.lfields[value.attr] != shape:
                raise _Problem(line, f"the field `{value.attr}` is a list of tuples of another shape than `{name}`")
            cols = [ast.Attribute(value=_name(value.value.id), attr=f"{value.attr}{_SEQ}{i}", ctx=ast.Load())
                    for i in range(len(_leaf_kinds(shape)))]
            field_obj = value.value.id
        elif self.list_call(value) is not None:
            if self.list_call(value) != shape:
                raise _Problem(line, f"`{ast.unparse(value)}` returns a list of tuples of another shape than `{name}`")
            for t, k in zip(targets, _leaf_kinds(shape)):
                if self.kind_of(t, line) is None:
                    self.kinds.setdefault(t, []).append((line, f"list[{k}]"))
            # (the element lists the callee returns are bound as they are: the same list objects, so aliases hold)
            value._tp_bound = True                                              # type: ignore[attr-defined]
            return out + [ast.Assign(targets=[ast.Tuple(elts=[_name(t, ast.Store()) for t in targets],
                                                        ctx=ast.Store())], value=self.expr(value))]
        elif isinstance(value, ast.BinOp) and isinstance(value.op, ast.Add) \
                and all(isinstance(x, ast.List) or other(x) is not None for x in (value.left, value.right)) \
                and not all(isinstance(x, ast.List) for x in (value.left, value.right)):
            sides = [self.columns(x, shape, line, out, name) for x in (value.left, value.right)]
            cols = [ast.BinOp(left=a, op=ast.Add(), right=b) for a, b in zip(*sides)]
        elif isinstance(value, ast.BinOp) and isinstance(value.op, ast.Mult) and (
                other(value.left) is not None or other(value.right) is not None):
            lst, n = (value.left, value.right) if other(value.left) is not None else (value.right, value.left)
            k = self.index_temp(n, line, out)
            cols = [ast.BinOp(left=c, op=ast.Mult(), right=copy.deepcopy(k)) for c in self.comps(lst.id)]  # type: ignore[union-attr]
        elif isinstance(value, ast.Subscript) and isinstance(value.slice, ast.Slice) and other(value.value) is not None:
            sl = value.slice
            parts = [self.index_temp(p, line, out) if p is not None else None for p in (sl.lower, sl.upper, sl.step)]
            cols = [ast.Subscript(value=c, slice=ast.Slice(*[copy.deepcopy(p) for p in parts]), ctx=ast.Load())
                    for c in self.comps(value.value.id)]                        # type: ignore[union-attr]
        elif isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id == "list" \
                and "list" not in self.locals and len(value.args) == 1 and not value.keywords \
                and other(value.args[0]) is not None:
            cols = [ast.Call(func=_name("list"), args=[c], keywords=[]) for c in self.comps(value.args[0].id)]  # type: ignore[union-attr]
        else:
            raise _Problem(line, f"the list of tuples `{name}` is bound to `{ast.unparse(value)}`; it comes from a list "
                                 "display of tuples, another list of tuples, `+`, `*`, a slice or `list(...)` in this "
                                 "step")
        for t, k in zip(targets, _leaf_kinds(shape)):        # (an annotated binding is not probed: its kinds are written here)
            if self.kind_of(t, line) is None:
                self.kinds.setdefault(t, []).append((line, f"list[{k}]"))
        assigns: list[ast.stmt] = [ast.Assign(targets=[_name(t, ast.Store())], value=c) for t, c in zip(targets, cols)]
        return out + (self.olocked(field_obj, assigns) if field_obj is not None else self.locked(assigns))

    def columns(self, e: ast.expr, shape: tuple[str, ...], line: int, out: list[ast.stmt],
                name: str) -> list[ast.expr]:
        """One operand of `+` / `+=` on a list of tuples: a list of tuples name (its element lists) or a list display of
        tuples (one list per element position bound to a temporary, the items evaluated once, now)."""
        if isinstance(e, ast.Name) and e.id in self.lists:
            if self.lists[e.id] != shape:
                raise _Problem(line, f"`{e.id}` is a list of tuples of another shape than `{name}`")
            return self.comps(e.id)
        assert isinstance(e, ast.List)
        rows = [self.values_once(x, shape, line, out, f"an item of a list joined to `{name}`") for x in e.elts]
        if not rows:
            raise _Problem(line, f"an empty display joined to the list of tuples `{name}` has no element type here")
        temps = [self.temp(f"list[{k}]", line) for k in _leaf_kinds(shape)]     # (`+` and `+=` take list names)
        out += [ast.Assign(targets=[_name(t, ast.Store())], value=ast.List(elts=[r[i] for r in rows], ctx=ast.Load()))
                for i, t in enumerate(temps)]
        return [_name(t) for t in temps]

    def list_stmt(self, s: ast.stmt) -> list[ast.stmt] | None:
        """A statement on a list of tuples, or None when `s` is not one."""
        line = s.lineno
        out: list[ast.stmt] = []
        if isinstance(s, (ast.Assign, ast.AnnAssign)):
            target = s.targets[0] if isinstance(s, ast.Assign) and len(s.targets) == 1 else (
                s.target if isinstance(s, ast.AnnAssign) else None)
            if isinstance(target, ast.Name) and target.id in self.lists:
                if s.value is None:
                    return [ast.Pass()]
                return self.list_value(target.id, s.value, line)
            if isinstance(target, ast.Attribute) and target.attr in self.lfields and s.value is not None:
                return self.store_list_field(s, target)
            if isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name) \
                    and target.value.id in self.lists and s.value is not None:
                name = target.value.id
                if isinstance(target.slice, ast.Slice):
                    raise _Problem(line, f"`{ast.unparse(s)}`: slice assignment to a list of tuples is not in this step")
                vals = self.values_once(s.value, self.lists[name], line, out, f"stored into `{name}`")
                k = self.index_temp(target.slice, line, out)
                return out + self.locked([ast.Assign(targets=[ast.Subscript(value=c, slice=copy.deepcopy(k),
                                                                            ctx=ast.Store())], value=v)
                                          for c, v in zip(self.comps(name), vals)])
            return None
        if isinstance(s, ast.AugAssign) and isinstance(s.target, ast.Name) and s.target.id in self.lists:
            name = s.target.id
            if not (isinstance(s.op, ast.Add) and (isinstance(s.value, ast.List) or (
                    isinstance(s.value, ast.Name) and s.value.id in self.lists))):
                raise _Problem(line, f"`{ast.unparse(s)}`: a list of tuples is extended in place by another list of "
                                     "tuples of its shape or a display of tuples (`+=`)")
            cols = self.columns(s.value, self.lists[name], line, out, name)
            return out + self.locked([ast.AugAssign(target=_name(a.id, ast.Store()), op=ast.Add(), value=b)  # type: ignore[attr-defined]
                                      for a, b in zip(self.comps(name), cols)])
        if isinstance(s, ast.Delete) and len(s.targets) == 1 and isinstance(s.targets[0], ast.Subscript) \
                and isinstance(s.targets[0].value, ast.Name) and s.targets[0].value.id in self.lists:
            t = s.targets[0]
            name = t.value.id                                                   # type: ignore[attr-defined]
            if isinstance(t.slice, ast.Slice):
                parts = [self.index_temp(p, line, out) if p is not None else None
                         for p in (t.slice.lower, t.slice.upper, t.slice.step)]
                key = lambda: ast.Slice(*[copy.deepcopy(p) for p in parts])      # noqa: E731
            else:
                k = self.index_temp(t.slice, line, out)
                key = lambda: copy.deepcopy(k)                                   # noqa: E731
            return out + self.locked([ast.Delete(targets=[ast.Subscript(value=c, slice=key(), ctx=ast.Del())])
                                      for c in self.comps(name)])
        if isinstance(s, ast.Expr) and isinstance(s.value, ast.Call) and isinstance(s.value.func, ast.Name) \
                and s.value.func.id == KEYSORT and len(s.value.args) == 3 and isinstance(s.value.args[2], ast.Name) \
                and (s.value.args[2].id in self.lists
                     or isinstance(s.value.args[0], ast.Name) and s.value.args[0].id in self.lists):
            # tier S2c: the keyed sort of a list of tuples moves every element list by the one order of the keys;
            # keys that are tuples are their element lists, compared element by element (`KEYSORT((k0, k1), r, ...)`)
            keys, rev, lst = s.value.args
            if isinstance(keys, ast.Name) and keys.id in self.lists:
                keys = ast.Tuple(elts=self.comps(keys.id), ctx=ast.Load())
            arrays = self.comps(lst.id) if lst.id in self.lists else [lst]   # type: ignore[attr-defined]
            return self.locked([ast.Expr(value=ast.Call(func=_name(KEYSORT), args=[keys, rev, *arrays], keywords=[]))])
        if isinstance(s, ast.Expr) and isinstance(s.value, ast.Call) and isinstance(s.value.func, ast.Attribute) \
                and isinstance(s.value.func.value, ast.Name) and s.value.func.value.id in self.lists:
            call = s.value
            name, m = call.func.value.id, call.func.attr                        # type: ignore[attr-defined]
            shape = self.lists[name]
            if m == "sort" and not call.args and all(k.arg == "reverse" for k in call.keywords) \
                    and len(call.keywords) <= 1:
                return out + self.sort_list(name, call, line)
            if call.keywords:
                return None

            def each(method: str, per: list[list[ast.expr]]) -> list[ast.stmt]:
                return self.locked([ast.Expr(value=ast.Call(func=ast.Attribute(value=c, attr=method, ctx=ast.Load()),
                                                            args=a, keywords=[])) for c, a in zip(self.comps(name), per)])

            if m == "append" and len(call.args) == 1:
                vals = self.values_once(call.args[0], shape, line, out, f"appended to `{name}`")
                return out + each("append", [[v] for v in vals])
            if m == "insert" and len(call.args) == 2:
                k = self.index_temp(call.args[0], line, out)
                vals = self.values_once(call.args[1], shape, line, out, f"inserted into `{name}`")
                return out + each("insert", [[copy.deepcopy(k), v] for v in vals])
            if m == "extend" and len(call.args) == 1 and isinstance(call.args[0], ast.Name) \
                    and call.args[0].id in self.lists and self.lists[call.args[0].id] == shape:
                return each("extend", [[c] for c in self.comps(call.args[0].id)])
            if m in ("clear", "reverse") and not call.args:
                return each(m, [[] for _ in _leaf_kinds(shape)])
            if m == "pop" and len(call.args) <= 1:
                k = self.index_temp(call.args[0], line, out) if call.args else None
                return out + each("pop", [[copy.deepcopy(k)] if k is not None else [] for _ in _leaf_kinds(shape)])
            if m == "remove" and len(call.args) == 1:
                saved, self.pre = self.pre, []
                at = self.list_find(name, call.args[0], line, "remove", call)
                found, self.pre = self.pre, saved
                return self.locked(found + [ast.Delete(targets=[ast.Subscript(value=c, slice=copy.deepcopy(at),
                                                                              ctx=ast.Del())])
                                            for c in self.comps(name)])
            return None
        if isinstance(s, ast.For) and isinstance(s.iter, ast.Name) and s.iter.id in self.lists:
            return self.for_list(s)
        return None

    def list_call(self, e: ast.expr) -> tuple[str, ...] | None:
        """The shape of the list of tuples a call of a program function returns (`f(...)`), else None."""
        if isinstance(e, ast.Call) and isinstance(e.func, ast.Name) and e.func.id in self.lreturns \
                and e.func.id not in self.locals:
            return self.lreturns[e.func.id]
        return None

    def return_list(self, s: ast.Return) -> list[ast.stmt]:
        """`return L` from a function declared `-> list[tuple[...]]`: its element lists, the same list objects (so an
        alias the caller holds is the callee's list, as in CPython); any other list of tuples value is bound to a
        hidden list of tuples first, as `L = value` binds it."""
        line = s.lineno
        shape = self.lreturns[self.q]
        value = s.value
        assert value is not None
        if isinstance(value, ast.Name) and value.id in self.lists:
            if self.lists[value.id] != shape:
                raise _Problem(line, f"`return {value.id}` returns a list of tuples of another shape than the "
                                     f"declared `list[tuple[{', '.join(shape)}]]`")
            return [ast.Return(value=ast.Tuple(elts=self.comps(value.id), ctx=ast.Load()))]
        if self.list_call(value) is not None:
            if self.list_call(value) != shape:
                raise _Problem(line, f"`return {ast.unparse(value)}` returns a list of tuples of another shape")
            temps = [self.temp(f"list[{k}]", line) for k in _leaf_kinds(shape)]
            value._tp_bound = True                                              # type: ignore[attr-defined]
            return [ast.Assign(targets=[ast.Tuple(elts=[_name(t, ast.Store()) for t in temps], ctx=ast.Store())],
                               value=self.expr(value)),
                    ast.Return(value=ast.Tuple(elts=[_name(t) for t in temps], ctx=ast.Load()))]
        while True:
            hidden = f"_tpr{self.temp_n}"
            self.temp_n += 1
            if hidden not in self.names:
                break
        self.names.add(hidden)
        self.claim_list(hidden, shape, line)
        return self.list_value(hidden, value, line) + [
            ast.Return(value=ast.Tuple(elts=self.comps(hidden), ctx=ast.Load()))]

    def sort_list(self, name: str, call: ast.Call, line: int) -> list[ast.stmt]:
        """`L.sort()` / `L.sort(reverse=r)` of a list of tuples (S2c): the keyed sort whose keys are the items, each a
        tuple compared element by element as CPython compares tuples; the keys are copies of the element lists, so
        the sort reorders the element lists by them. `reverse` is evaluated first, as list_sort_impl does."""
        shape = tuple(_leaf_kinds(self.lists[name]))    # (#443 S2: a nested tuple compares as its leaves, in order)
        if any(k not in ("int", "str", "bool") for k in shape):
            raise _Problem(line, f"`{ast.unparse(call)}`: a list of tuples with a float element (NaN breaks "
                                 "tuple comparison's equality step) is not sorted; sort with a key of int, str and bool")
        out: list[ast.stmt] = []
        rev: ast.expr = ast.Constant(False)
        if call.keywords:
            rev = self.expr(call.keywords[0].value)
            if not isinstance(rev, ast.Constant):
                r = self.temp("bool", line)
                out.append(ast.Assign(targets=[_name(r, ast.Store())], value=rev))
                rev = _name(r)
        keys = []
        sort: list[ast.stmt] = []
        for c, k in zip(self.comps(name), shape):
            t = self.temp(f"list[{k}]", line)
            sort.append(ast.Assign(targets=[_name(t, ast.Store())],
                                   value=ast.Subscript(value=c, slice=ast.Slice(), ctx=ast.Load())))
            keys.append(_name(t))
        sort.append(ast.Expr(value=ast.Call(func=_name(KEYSORT), args=[ast.Tuple(elts=keys, ctx=ast.Load()), rev,
                                                                        *self.comps(name)], keywords=[])))
        return out + self.locked(sort)          # (tier T1c: the copies of the keys and the sort, one critical section)

    def for_list(self, s: ast.For) -> list[ast.stmt]:
        """`for t in L` / `for a, b in L`: CPython's list iterator (the length read at each step, so items appended in
        the body are visited): an index, the item's elements read out of the element lists, then the body."""
        line = s.lineno
        name = s.iter.id                                                    # type: ignore[union-attr]
        shape = self.lists[name]
        stored = {n.id for n in ast.walk(ast.Module(body=s.body, type_ignores=[]))
                  if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
        if name in stored:
            raise _Problem(line, f"`for ... in {name}` whose body rebinds `{name}` (CPython keeps iterating the first "
                                 "list)")
        idx = self.temp("int", line)
        cell = [ast.Subscript(value=c, slice=_name(idx), ctx=ast.Load()) for c in self.comps(name)]
        t = s.target
        # (a loop target is not one of the probed assignments: its element kinds are written here, at the loop's line)
        leaf_kinds = tuple(_leaf_kinds(shape))

        def target_names(tg: ast.expr, sh: tuple[str, ...]) -> list[str] | None:
            # (#443 S2: `for a, (b, w) in L` of a list of nested tuples: a name per leaf, matched to the structure)
            if not isinstance(tg, (ast.Tuple, ast.List)) or len(tg.elts) != len(sh):
                return None
            got: list[str] = []
            for e, k in zip(tg.elts, sh):
                inner = shape_of(k)
                if isinstance(e, ast.Name) and inner is None and e.id not in self.tuples and e.id not in self.lists:
                    got.append(e.id)
                elif inner is not None and isinstance(e, (ast.Tuple, ast.List)):
                    sub = target_names(e, inner)
                    if sub is None:
                        return None
                    got += sub
                else:
                    return None
            return got

        if isinstance(t, ast.Name) and t.id not in self.lists:
            if t.id not in self.tuples:
                self.claim(t.id, shape, line)
            elif self.tuples[t.id] != shape:
                raise _Problem(line, f"`for {t.id} in {name}`: `{t.id}` is a tuple of another shape")
            if _nested(shape):
                for i, k in enumerate(shape):
                    self.kinds.setdefault(self.elem(t.id, i), []).append((line, k))
                names = [n for i, k in enumerate(shape) for n, _ in _leaves(self.elem(t.id, i), k)]
            else:
                names = [self.elem(t.id, i) for i in range(len(_leaf_kinds(shape)))]
        elif target_names(t, shape) is not None:
            names = target_names(t, shape)                                  # type: ignore[assignment]
        else:
            raise _Problem(line, f"`for {ast.unparse(t)} in {name}`: the target is a tuple name or names for each "
                                 f"of the {len(shape)} elements")
        for n, k in zip(names, leaf_kinds):
            self.kinds.setdefault(n, []).append((line, k))
        heads = self.assign_all(names, cell, line, kinds=leaf_kinds)
        step = ast.AugAssign(target=_name(idx, ast.Store()), op=ast.Add(), value=ast.Constant(1))
        for n in [*heads, step]:
            ast.copy_location(n, s)
            ast.fix_missing_locations(n)
        body = self.block(s.body)
        orelse = self.block(s.orelse)
        test = ast.Compare(left=_name(idx), ops=[ast.Lt()], comparators=[
            ast.Call(func=_name("len"), args=[self.comps(name)[0]], keywords=[])])
        start = ast.Assign(targets=[_name(idx, ast.Store())], value=ast.Constant(0))
        if self.is_shared(name):
            # tier T1c: CPython's list iterator step (the length and the item) as one critical section; the body runs
            # outside it. `ok` ends the loop as the test does (so `else` runs and `continue` takes the next step).
            # (the unlock is written on both paths of the `if`, so the item's names are assigned where they are read)
            ok = self.temp("bool", line)
            names_ = [self.elem(name, i) for i in range(len(_leaf_kinds(shape)))]
            region = [_marker(TLOCK, names_), ast.Assign(targets=[_name(ok, ast.Store())], value=test),
                      ast.If(test=_name(ok), body=[*heads, _marker(TUNLOCK, names_), step, *body],
                             orelse=[_marker(TUNLOCK_ELSE, names_)])]
            for n in region:
                ast.copy_location(n, s)
                ast.fix_missing_locations(n)
            return [start, ast.Assign(targets=[_name(ok, ast.Store())], value=ast.Constant(True)),
                    ast.While(test=_name(ok), body=region, orelse=orelse)]
        return [start, ast.While(test=test, body=[*heads, step, *body], orelse=orelse)]

    def list_operand(self, e: ast.expr) -> str | None:
        """The list of tuples name a list expression (`+`, `*`, a slice, `list(...)`) is made from, else None."""
        if isinstance(e, ast.Name):
            return e.id if e.id in self.lists else None
        if isinstance(e, ast.BinOp) and isinstance(e.op, (ast.Add, ast.Mult)):
            return self.list_operand(e.left) or self.list_operand(e.right)
        if isinstance(e, ast.Subscript) and isinstance(e.slice, ast.Slice):
            return self.list_operand(e.value)
        if isinstance(e, ast.Call) and isinstance(e.func, ast.Name) and e.func.id == "list" and len(e.args) == 1:
            return self.list_operand(e.args[0])
        return None

    def as_list(self, e: ast.expr, line: int) -> str | None:
        """A list of tuples name for `e`: the name itself, or a list expression bound to a new list of tuples before
        the statement (`pre`); None when `e` is not a list of tuples."""
        src = self.list_operand(e)
        if src is None:
            return None
        if isinstance(e, ast.Name):
            return src
        shape = self.lists[src]
        while True:
            name = f"_tpt{self.temp_n}"
            self.temp_n += 1
            if name not in self.names and all(self.elem(name, i) not in self.names for i in range(len(_leaf_kinds(shape)))):
                break
        self.names.add(name)
        self.claim_list(name, shape, line)
        for i, k in enumerate(_leaf_kinds(shape)):
            self.names.add(self.elem(name, i))
            self.kinds.setdefault(self.elem(name, i), []).append((line, f"list[{k}]"))
        self.pre += self.list_value(name, e, line)
        return name

    def list_find(self, name: str, x: ast.expr, line: int, mode: str, src: ast.AST) -> ast.expr:
        """`x in L` (mode "in"), `L.count(x)` ("count"), `L.index(x)` ("index"), the position for `L.remove(x)`
        ("remove"), for a list of tuples `L`: a loop over the element lists run before the statement (`pre`), comparing
        each item with `x` element by element (CPython's tuple `==`; no float element, whose NaN would need object
        identity). `index` and `remove` raise CPython's ValueError by calling the same method of an empty list[int]."""
        shape = self.lists[name]
        if "float" in _leaf_kinds(shape):
            raise _Problem(line, f"`{ast.unparse(src)}`: searching a list of tuples with a float element tests each "
                                 "pair by identity first in CPython (a NaN equals itself there), which an AOT program "
                                 "does not have (aot/identity)")
        els = _Exprs(self).tuple_elements(x)
        if els is None:
            raise _Problem(line, f"`{ast.unparse(src)}`: a list of tuples is searched for a tuple name or a tuple display")
        if _nested(shape):                  # #443 S2: a list of nested tuples is searched leaf by leaf
            if len(els) != len(shape):
                raise _Problem(line, f"`{ast.unparse(src)}`: a list of `tuple[{', '.join(shape)}]` is searched for a "
                                     "tuple of another structure")
            els = self.flat_values(els, shape, line)
            shape = tuple(_leaf_kinds(shape))
        if not all(_pure(e) for e in els):
            raise _Problem(line, f"`{ast.unparse(src)}`: an AOT program searches a list of tuples for a tuple of names "
                                 "and constants (bind the values to names first)")
        if any((isinstance(e, ast.Constant) and isinstance(e.value, float))
               or (isinstance(e, ast.Name) and any(k == "float" for _, k in self.kinds.get(e.id, []))) for e in els):
            raise _Problem(line, f"`{ast.unparse(src)}`: searching with a float element depends on object identity "
                                 "for NaN in CPython, which an AOT program does not have (aot/identity)")
        idx = self.temp("int", line)
        cell = [ast.Subscript(value=c, slice=_name(idx), ctx=ast.Load()) for c in self.comps(name)]
        tests: list[ast.expr] = [ast.Compare(left=c, ops=[ast.Eq()], comparators=[copy.deepcopy(e)])
                                 for c, e in zip(cell, els)]
        match: ast.expr = (ast.Constant(False) if len(els) != len(shape)
                           else tests[0] if len(tests) == 1 else ast.BoolOp(op=ast.And(), values=tests))
        if mode == "in":
            res, kind, start, hit = self.temp("bool", line), "bool", ast.Constant(False), ast.Constant(True)
        elif mode == "count":
            res, kind, start, hit = self.temp("int", line), "int", ast.Constant(0), None
        else:
            res, kind, start, hit = self.temp("int", line), "int", ast.Constant(-1), _name(idx)
        on_hit: list[ast.stmt] = (
            [ast.AugAssign(target=_name(res, ast.Store()), op=ast.Add(), value=ast.Constant(1))] if hit is None
            else [ast.Assign(targets=[_name(res, ast.Store())], value=hit), ast.Break()])
        loop = ast.While(
            test=ast.Compare(left=_name(idx), ops=[ast.Lt()], comparators=[
                ast.Call(func=_name("len"), args=[self.comps(name)[0]], keywords=[])]),
            body=[ast.If(test=match, body=on_hit, orelse=[]),
                  ast.AugAssign(target=_name(idx, ast.Store()), op=ast.Add(), value=ast.Constant(1))],
            orelse=[])
        self.pre += self.locked([ast.Assign(targets=[_name(res, ast.Store())], value=start),
                                 ast.Assign(targets=[_name(idx, ast.Store())], value=ast.Constant(0)), loop])
        if mode in ("in", "count"):
            return _name(res)
        # (no raise statement in an AOT program yet: an empty list[int] raises CPython's own ValueError and message,
        # `list.index(x): x not in list` / `list.remove(x): x not in list`; it holds one 0 when the item was found)
        w = self.temp("list[int]", line)
        self.pre += [ast.AnnAssign(target=_name(w, ast.Store()), annotation=ast.Subscript(
                         value=_name("list"), slice=_name("int"), ctx=ast.Load()),
                         value=ast.List(elts=[], ctx=ast.Load()), simple=1),
                     ast.If(test=ast.Compare(left=_name(res), ops=[ast.GtE()], comparators=[ast.Constant(0)]),
                            body=[ast.Expr(value=ast.Call(func=ast.Attribute(value=_name(w), attr="append",
                                                                             ctx=ast.Load()),
                                                          args=[ast.Constant(0)], keywords=[]))], orelse=[])]
        if mode == "remove":
            self.pre.append(ast.Expr(value=ast.Call(func=ast.Attribute(value=_name(w), attr="remove", ctx=ast.Load()),
                                                    args=[ast.Constant(0)], keywords=[])))
            return _name(res)
        return ast.BinOp(left=ast.Call(func=ast.Attribute(value=_name(w), attr="index", ctx=ast.Load()),
                                       args=[ast.Constant(0)], keywords=[]), op=ast.Add(), right=_name(res))

    def list_repr(self, name: str, line: int) -> ast.expr:
        """The repr of the list of tuples `name`, built by statements run before the current statement (`pre`)."""
        shape = self.lists[name]
        acc, idx = self.temp("str", line), self.temp("int", line)
        cell = [ast.Subscript(value=c, slice=_name(idx), ctx=ast.Load()) for c in self.comps(name)]

        def add(e: ast.expr) -> ast.stmt:
            return ast.Assign(targets=[_name(acc, ast.Store())], value=ast.BinOp(left=_name(acc), op=ast.Add(), right=e))

        sep = ast.If(test=ast.Compare(left=_name(idx), ops=[ast.Gt()], comparators=[ast.Constant(0)]),
                     body=[add(ast.Constant(", "))], orelse=[])
        loop = ast.While(
            test=ast.Compare(left=_name(idx), ops=[ast.Lt()], comparators=[
                ast.Call(func=_name("len"), args=[self.comps(name)[0]], keywords=[])]),
            body=[sep, add(ast.JoinedStr(values=_nested_pieces(cell, shape))),
                  ast.AugAssign(target=_name(idx, ast.Store()), op=ast.Add(), value=ast.Constant(1))],
            orelse=[])
        self.pre += self.locked([ast.Assign(targets=[_name(acc, ast.Store())], value=ast.Constant("[")),
                                 ast.Assign(targets=[_name(idx, ast.Store())], value=ast.Constant(0)),
                                 loop, add(ast.Constant("]"))])
        return _name(acc)

    def for_tuple(self, s: ast.For) -> list[ast.stmt]:
        line = s.lineno
        name = s.iter.id                                                    # type: ignore[union-attr]
        shape = self.tuples[name]
        if not isinstance(s.target, ast.Name) or s.orelse:
            raise _Problem(line, f"`for {ast.unparse(s.target)} in {name}` with another target than a name, or an else")
        if len(set(shape)) != 1:
            raise _Problem(line, f"`for {s.target.id} in {name}` over a tuple of elements of different types")
        stored = {n.id for n in ast.walk(ast.Module(body=s.body, type_ignores=[]))
                  if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
        if any(self.elem(name, i) in stored or name in stored for i in range(len(shape))):
            raise _Problem(line, f"`for {s.target.id} in {name}` whose body rebinds `{name}` (CPython keeps iterating "
                                 "the first tuple)")
        idx = self.temp("int", line)
        self.kinds.pop(idx, None)                       # (a range loop variable is an int by its binding)
        pick: ast.expr = _name(self.elem(name, len(shape) - 1))
        for i in range(len(shape) - 2, -1, -1):
            pick = ast.IfExp(test=ast.Compare(left=_name(idx), ops=[ast.Eq()], comparators=[ast.Constant(i)]),
                             body=_name(self.elem(name, i)), orelse=pick)
        self.kinds.setdefault(s.target.id, []).append((line, shape[0]))
        head = ast.Assign(targets=[_name(s.target.id, ast.Store())], value=pick)
        ast.copy_location(head, s)
        body = self.block(s.body)
        loop = ast.For(target=_name(idx, ast.Store()),
                       iter=ast.Call(func=_name("range"), args=[ast.Constant(len(shape))], keywords=[]),
                       body=[head, *body], orelse=[], type_comment=None)
        return [loop]


class _Exprs(ast.NodeTransformer):
    """The expression rewrites of one statement."""

    def __init__(self, f: _Function) -> None:
        self.f = f

    def tuple_elements(self, e: ast.expr) -> list[ast.expr] | None:
        """The elements of a tuple name or a tuple display (rewritten), else None."""
        src = self.tuple_source(e)
        if src is not None:
            return src[0]
        at = self.tuple_slice(e)
        if at is not None:
            got = self.tuple_source(e.value)                                   # type: ignore[attr-defined]
            assert got is not None
            return [got[0][i] for i in at]
        if isinstance(e, ast.Tuple) and isinstance(e.ctx, ast.Load) and e.elts \
                and not any(isinstance(x, ast.Starred) for x in e.elts):
            return [self.visit(x) for x in e.elts]
        if isinstance(e, ast.Subscript) and isinstance(e.value, ast.Name) and e.value.id in self.f.lists \
                and not isinstance(e.slice, ast.Slice):
            if _nested(self.f.lists[e.value.id]):
                raise _Problem(e.lineno, f"`{ast.unparse(e)}`: an item of a list of nested tuples is used here only "
                                         "through a name (bind it to a name first)")
            k = self.visit(e.slice)
            if not _pure(k):
                raise _Problem(e.lineno, f"`{ast.unparse(e)}`: an item of a list of tuples is read here by a name or a "
                                         "constant index (bind the index to a name first)")
            if self.f.is_shared(e.value.id):
                return self.f.hoist_read(e.value.id, k, e, e.lineno)        # tier T1c: read whole, first
            return [ast.Subscript(value=c, slice=copy.deepcopy(k), ctx=ast.Load()) for c in self.f.comps(e.value.id)]
        return None

    def tuple_source(self, e: ast.expr) -> tuple[list[ast.expr], tuple[str, ...]] | None:
        """A tuple name (its element locals) or a split tuple field `o.p` read through a local name `o` (its element
        fields `o.p__0`, ...): the element reads and the shape; else None."""
        if isinstance(e, ast.Name) and e.id in self.f.tuples:
            return self.f.elems(e.id), self.f.tuples[e.id]
        if isinstance(e, ast.Attribute) and e.attr in self.f.fields and isinstance(e.ctx, ast.Load):
            if not isinstance(e.value, ast.Name):
                raise _Problem(e.lineno, f"`{ast.unparse(e)}`: an AOT program reads a tuple field through a local "
                                         "name (bind the object to a name first)")
            shape = self.f.fields[e.attr]
            return [ast.Attribute(value=_name(e.value.id), attr=f"{e.attr}{_SEQ}{i}", ctx=ast.Load())
                    for i in range(len(shape))], shape
        if isinstance(e, ast.Subscript) and isinstance(e.ctx, ast.Load) and not isinstance(e.slice, ast.Slice):
            # #443 S2 step A: `t[k]` (k an int constant) whose element is a nested tuple: that element's own elements
            k = e.slice.value if isinstance(e.slice, ast.Constant) else (
                -e.slice.operand.value if isinstance(e.slice, ast.UnaryOp) and isinstance(e.slice.op, ast.USub)
                and isinstance(e.slice.operand, ast.Constant) else None)
            src = self.tuple_source(e.value)
            if src is not None and isinstance(k, int) and not isinstance(k, bool) and -len(src[1]) <= k < len(src[1]):
                inner = src[0][k]
                if isinstance(inner, ast.Name) and inner.id in self.f.tuples:
                    return self.tuple_source(inner)
        return None

    def nested_item(self, e: ast.expr) -> bool:
        """An element that is itself a tuple (a tuple local, or a display)."""
        return (isinstance(e, ast.Name) and e.id in self.f.tuples) or isinstance(e, ast.Tuple) \
            or self.tuple_source(e) is not None

    def leaves_of(self, els: list[ast.expr], line: int, path: str = "") -> list[tuple[ast.expr, str]]:
        """#443 S2 step A: the leaves of a tuple's elements with their positions in the tree."""
        out: list[tuple[ast.expr, str]] = []
        for i, e in enumerate(els):
            inner = self.tuple_elements(e) if self.nested_item(e) else None
            if inner is not None:
                out += self.leaves_of(inner, line, f"{path}{i}.")
            else:
                out.append((e, f"{path}{i}"))
        return out

    def tuple_slice(self, e: ast.expr) -> list[int] | None:
        """`t[a:b:c]` of a tuple name or field with constant bounds: the positions it takes (a tuple of a static shape,
        so its elements are elements of `t`), else None."""
        if isinstance(e, ast.Subscript) and isinstance(e.slice, ast.Slice) and isinstance(e.ctx, ast.Load):
            src = self.tuple_source(e.value)
            if src is not None:
                return slice_positions(len(src[1]), e.slice)
        return None

    def visit_Attribute(self, node: ast.Attribute) -> ast.expr:
        if node.attr in self.f.fields:
            raise _Problem(node.lineno, f"`{ast.unparse(node)}`: a tuple field is accepted where a tuple value is bound, "
                                        "stored, unpacked, indexed, passed, returned, compared, searched, measured or "
                                        "printed, not here")
        return self.generic_visit(node)

    def list_name(self, e: ast.expr) -> str | None:
        return e.id if isinstance(e, ast.Name) and e.id in self.f.lists else None

    def kinds(self, e: ast.expr) -> tuple[str, ...] | None:
        src = self.tuple_source(e)
        if src is not None:
            return src[1]
        at = self.tuple_slice(e)
        if at is not None:
            got = self.tuple_source(e.value)                                   # type: ignore[attr-defined]
            assert got is not None
            return tuple(got[1][i] for i in at)
        if isinstance(e, ast.Subscript) and isinstance(e.value, ast.Name) and e.value.id in self.f.lists \
                and not isinstance(e.slice, ast.Slice):
            return self.f.lists[e.value.id]
        return None

    def visit_Subscript(self, node: ast.Subscript) -> ast.expr:
        inner = node.value
        if isinstance(inner, ast.Subscript) and isinstance(inner.value, ast.Name) and inner.value.id in self.f.lists \
                and not isinstance(inner.slice, ast.Slice) and isinstance(node.ctx, ast.Load):
            shape = self.f.lists[inner.value.id]          # `L[i][k]`: the element list k at i
            if _nested(shape):
                raise _Problem(node.lineno, f"`{ast.unparse(node)}`: an item of a list of nested tuples is used here "
                                            "only through a name (bind it to a name first)")
            k = node.slice
            v = k.value if isinstance(k, ast.Constant) and type(k.value) is int else (
                -k.operand.value if isinstance(k, ast.UnaryOp) and isinstance(k.op, ast.USub)
                and isinstance(k.operand, ast.Constant) and type(k.operand.value) is int else None)
            if v is None or not -len(shape) <= v < len(shape):
                raise _Problem(node.lineno, f"`{ast.unparse(node)}`: an item of a list of tuples is indexed by a "
                                            f"constant inside its {len(shape)} elements in this step")
            return ast.copy_location(ast.Subscript(value=_name(self.f.elem(inner.value.id, v % len(shape))),
                                                   slice=self.visit(inner.slice), ctx=ast.Load()), node)
        key = self.tuple_source(node.slice)
        if key is not None and self.tuple_source(node.value) is None:
            # tier S2b: `d[t]` of a dict with tuple keys is `d[t__0, t__1]` (a tuple has no identity here)
            node.value = self.visit(node.value)
            node.slice = ast.copy_location(ast.Tuple(elts=key[0], ctx=ast.Load()), node.slice)
            return node
        src = self.tuple_source(node.value) if isinstance(node.ctx, ast.Load) else None
        if src is not None:
            elements, shape = src
            k = node.slice
            v: object = None
            if isinstance(k, ast.Constant) and type(k.value) is int:
                v = k.value
            elif isinstance(k, ast.UnaryOp) and isinstance(k.op, ast.USub) and isinstance(k.operand, ast.Constant) \
                    and type(k.operand.value) is int:
                v = -k.operand.value
            if isinstance(v, int) and -len(shape) <= v < len(shape):
                return elements[v % len(shape)]
            if isinstance(k, ast.Slice):
                if slice_positions(len(shape), k) is None:
                    raise _Problem(node.lineno, f"`{ast.unparse(node)}`: a slice of a tuple whose bounds are not int "
                                                "constants (or whose step is 0) has a length known only at run time "
                                                "(a `tuple[T, ...]`) or raises, which the AOT mode does not build in "
                                                "this step")
                raise _Problem(node.lineno, f"`{ast.unparse(node)}`: a slice of a tuple is accepted where a tuple value "
                                            "is bound, unpacked, passed, returned, compared, searched, measured or "
                                            "printed, not here")
            if len(set(shape)) != 1:
                raise _Problem(node.lineno, f"`{ast.unparse(node)}`: a variable index into a tuple whose elements "
                                            f"differ in type (`tuple[{', '.join(shape)}]`) is a union, which the AOT "
                                            "mode does not type (index it by a constant)")
            index = self.visit(k)
            if isinstance(node.value, ast.Attribute) and not _pure(index):
                # (TupleIndex evaluates the index before the elements; CPython reads the field first, and the index
                # could rebind it)
                raise _Problem(node.lineno, f"`{ast.unparse(node)}`: a tuple field is indexed by a name or a constant "
                                            "(bind the index to a name first)")
            call = ast.Call(func=_name(TUPLE_INDEX), args=[index, *elements], keywords=[])
            return ast.copy_location(call, node)
        return self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> ast.expr:
        f = node.func
        if self.f.list_call(node) is not None and not getattr(node, "_tp_bound", False):
            raise _Problem(node.lineno, f"`{ast.unparse(node)}` returns a list of tuples, which is bound to a name or "
                                        "returned in this step: bind the call's value to a name first")
        if isinstance(f, ast.Attribute) and f.attr in ("index", "count") and self.list_name(f.value) is not None \
                and len(node.args) == 1 and not node.keywords:
            return self.f.list_find(f.value.id, node.args[0], node.lineno, f.attr, node)   # type: ignore[attr-defined]
        if isinstance(f, ast.Name) and f.id not in self.f.locals and len(node.args) == 1 and not node.keywords:
            lst = self.list_name(node.args[0])
            if lst is not None and f.id == "len":
                return ast.Call(func=_name("len"), args=[self.f.comps(lst)[0]], keywords=[])
            if f.id in ("str", "repr"):
                made = self.f.as_list(node.args[0], node.lineno)
                if made is not None:
                    return self.f.list_repr(made, node.lineno)
            els = self.tuple_elements(node.args[0])
            if els is not None and f.id == "len" and (isinstance(node.args[0], (ast.Name, ast.Attribute))
                                                      or self.tuple_slice(node.args[0]) is not None):
                return ast.Constant(len(els))
            if els is not None and f.id in ("str", "repr"):
                return ast.JoinedStr(values=_repr_pieces(els, self.f.tuples))
        if isinstance(f, ast.Name) and f.id == "print" and f.id not in self.f.locals:
            args = []
            for a in node.args:
                made = self.f.as_list(a, node.lineno)
                if made is not None:
                    args.append(self.f.list_repr(made, node.lineno))
                    continue
                els = self.tuple_elements(a)
                args.append(ast.JoinedStr(values=_repr_pieces(els, self.f.tuples)) if els is not None else self.visit(a))
            node.args = args
            node.keywords = [self.visit(k) for k in node.keywords]
            return node
        if isinstance(f, ast.Name) and f.id in self.f.params and f.id not in self.f.locals \
                and (any(s is not None for s in self.f.params[f.id])
                     or any(s is not None for s in self.f.lparams.get(f.id, ())))\
                and len(node.args) == len(self.f.params[f.id]):
            return self.split_args(node, f.id, self.f.params[f.id], self.f.lparams[f.id])
        if isinstance(f, ast.Name) and f.id in self.f.inits and f.id not in self.f.locals \
                and len(node.args) == len(self.f.inits[f.id]) and not node.keywords:
            return self.split_args(node, f.id, self.f.inits[f.id],
                                   self.f.ilists.get(f.id) or [None] * len(node.args))
        if isinstance(f, ast.Attribute) and f.attr in ("get", "pop", "setdefault") and f.attr not in self.f.methods \
                and node.args and self.tuple_source(node.args[0]) is not None:
            # tier S2b: a tuple name as the key of a dict method is its display
            key = self.tuple_source(node.args[0])
            assert key is not None
            node.func = self.visit(f)
            node.args = [ast.copy_location(ast.Tuple(elts=key[0], ctx=ast.Load()), node.args[0]),
                         *[self.visit(a) for a in node.args[1:]]]
            return node
        if isinstance(f, ast.Attribute) and f.attr in self.f.methods and len(node.args) == len(self.f.methods[f.attr]) \
                and not node.keywords:
            node.func = self.visit(f)
            return self.split_args(node, f.attr, self.f.methods[f.attr],
                                   self.f.mlists.get(f.attr) or [None] * len(node.args))
        return self.generic_visit(node)

    def split_args(self, node: ast.Call, fname: str, shapes: list[tuple[str, ...] | None],
                   lshapes: list[tuple[str, ...] | None]) -> ast.Call:
        """The arguments of a call of a function whose tuple and list of tuples parameters are split: one argument per
        element, each tuple given as a tuple name, field, slice or display."""
        f = fname
        args = []
        for a, s, ls in zip(node.args, shapes, lshapes):
            if ls is not None and isinstance(a, ast.List):
                args += self.display_columns(a, ls, f, node.lineno)
                continue
            if ls is not None:
                if self.list_name(a) is None or self.f.lists[a.id] != ls:          # type: ignore[attr-defined]
                    raise _Problem(node.lineno, f"`{ast.unparse(a)}` is passed to a `list[tuple[{', '.join(ls)}]]` "
                                                f"parameter of `{f}`; an AOT program passes a list of tuples "
                                                "name of that shape")
                args += self.f.comps(a.id)                                   # type: ignore[attr-defined]
                continue
            if s is None:
                args.append(self.visit(a))
                continue
            els = self.tuple_elements(a)
            given = self.kinds(a) or (tuple("?" for _ in els) if els is not None else None)
            if els is None or len(els) != len(s) or (self.kinds(a) is not None and given != s):
                raise _Problem(node.lineno, f"`{ast.unparse(a)}` is passed to a `tuple[{', '.join(s)}]` parameter "
                                            f"of `{f}`; an AOT program passes a tuple name or a tuple display of "
                                            "that shape")
            args += [e for e, _ in self.leaves_of(els, node.lineno)]      # (#443 S2 step A: nested: its leaves)
        node.args = args
        return node

    def display_columns(self, a: ast.List, ls: tuple[str, ...], f: str, line: int) -> list[ast.expr]:
        """`f([(x, y), ...])` (#443 S2): a list of tuples display argument is bound to a hidden list before the
        statement and passed as its element lists, a new list as CPython's display is. Moving the display before the
        statement is unobservable only when every item is quiet (names, constants and arithmetic that cannot raise:
        no call, index, division or power), which is required."""
        rows = a.elts
        if not all(isinstance(r, ast.Tuple) and len(r.elts) == len(ls)
                   and not any(isinstance(e, ast.Starred) for e in r.elts) for r in rows):
            raise _Problem(line, f"`{ast.unparse(a)}` is passed to a `list[tuple[{', '.join(ls)}]]` parameter of `{f}`; "
                                 "a list display passed there holds tuple displays of that shape")
        quiet = (ast.Name, ast.Constant, ast.BinOp, ast.UnaryOp, ast.Load, ast.Add, ast.Sub, ast.Mult, ast.USub,
                 ast.UAdd, ast.BitAnd, ast.BitOr, ast.BitXor, ast.Invert)
        if not all(isinstance(n, quiet) for r in rows for e in r.elts for n in ast.walk(e)):   # type: ignore[attr-defined]
            raise _Problem(line, f"`{ast.unparse(a)}`: a list of tuples display passed to `{f}` holds an item that may "
                                 "raise or call (the display is made before the statement), so bind the list to a "
                                 "name first")
        saved, self.f.pre = self.f.pre, []
        name = self.f.hidden_list(a, ls, line)
        self.f.quiet_pre += self.f.pre
        self.f.pre = saved
        return self.f.comps(name)

    def visit_JoinedStr(self, node: ast.JoinedStr) -> ast.expr:
        values: list[ast.expr] = []
        for v in node.values:
            if isinstance(v, ast.FormattedValue) and v.format_spec is None and v.conversion in (-1, ord("s"), ord("r")):
                made = self.f.as_list(v.value, node.lineno)
                if made is not None:
                    values.append(ast.FormattedValue(value=self.f.list_repr(made, node.lineno), conversion=-1,
                                                     format_spec=None))
                    continue
                els = self.tuple_elements(v.value)
                if els is not None:
                    values += _repr_pieces(els, self.f.tuples)
                    continue
            values.append(self.visit(v))
        node.values = values
        return node

    def list_compare(self, node: ast.Compare) -> ast.expr:
        """`A == B`, `A != B`, `A < B` ... of two lists of tuples of one shape (no float element): `==` is `==` of each
        element list (CPython's list `==` compares lengths then items, a tuple item by its elements); an ordering finds
        the first index where the items differ in a loop run before the statement (`pre`), then compares the lengths
        there, or the two items as tuples."""
        op, line = node.ops[0], node.lineno
        a, b = (self.f.as_list(x, line) for x in (node.left, node.comparators[0]))
        if a is None or b is None or self.f.lists[a] != self.f.lists[b]:
            raise _Problem(line, f"`{ast.unparse(node)}` compares a list of tuples with something that is not a list of "
                                 "tuples of its shape")
        shape = self.f.lists[a]
        if "float" in _leaf_kinds(shape):
            raise _Problem(line, f"`{ast.unparse(node)}`: comparing lists of tuples with a float element tests each pair "
                                 "by identity first in CPython (a NaN equals itself there), which an AOT program does not "
                                 "have (aot/identity)")
        ca, cb = self.f.comps(a), self.f.comps(b)
        shared = self.f.is_shared(a) or self.f.is_shared(b)     # tier T1c: computed in one critical section, first
        if isinstance(op, (ast.Eq, ast.NotEq)):
            cmp = ast.Eq if isinstance(op, ast.Eq) else ast.NotEq
            parts: list[ast.expr] = [ast.Compare(left=x, ops=[cmp()], comparators=[y]) for x, y in zip(ca, cb)]
            whole = parts[0] if len(parts) == 1 else ast.BoolOp(op=ast.And() if isinstance(op, ast.Eq) else ast.Or(),
                                                                 values=parts)
            if shared:
                return self.f.hoist_value(whole, node, "bool", line)
            return whole
        if not isinstance(op, (ast.Lt, ast.LtE, ast.Gt, ast.GtE)):
            raise _Problem(line, f"`{ast.unparse(node)}`: `is` and `in` of lists of tuples are not in this step")
        idx = self.f.temp("int", line)

        def at(c: ast.expr) -> ast.expr:
            return ast.Subscript(value=copy.deepcopy(c), slice=_name(idx), ctx=ast.Load())

        def length(c: ast.expr) -> ast.expr:
            return ast.Call(func=_name("len"), args=[copy.deepcopy(c)], keywords=[])

        inside = [ast.Compare(left=_name(idx), ops=[ast.Lt()], comparators=[length(c[0])]) for c in (ca, cb)]
        same = [ast.Compare(left=at(x), ops=[ast.Eq()], comparators=[at(y)]) for x, y in zip(ca, cb)]
        scan: list[ast.stmt] = [ast.Assign(targets=[_name(idx, ast.Store())], value=ast.Constant(0)),
                                ast.While(test=ast.BoolOp(op=ast.And(), values=inside + same),
                                          body=[ast.AugAssign(target=_name(idx, ast.Store()), op=ast.Add(),
                                                              value=ast.Constant(1))], orelse=[])]
        if not shared:
            self.f.pre += scan
        result: ast.expr = ast.Constant(isinstance(op, (ast.LtE, ast.GtE)))     # (never reached: the items differ)
        for x, y in reversed(list(zip(ca, cb))):
            result = ast.IfExp(test=ast.Compare(left=at(x), ops=[ast.NotEq()], comparators=[at(y)]),
                               body=ast.Compare(left=at(x), ops=[type(op)()], comparators=[at(y)]), orelse=result)
        ended = ast.BoolOp(op=ast.Or(), values=[
            ast.Compare(left=_name(idx), ops=[ast.GtE()], comparators=[length(c[0])]) for c in (ca, cb)])
        value = ast.IfExp(test=ended, body=ast.Compare(left=length(ca[0]), ops=[type(op)()], comparators=[length(cb[0])]),
                          orelse=result)
        if shared:
            return self.f.hoist_value(value, node, "bool", line, before=scan)
        return value

    def visit_Compare(self, node: ast.Compare) -> ast.expr:
        if len(node.ops) != 1:
            return self.generic_visit(node)
        op, left, right = node.ops[0], node.left, node.comparators[0]
        line = node.lineno
        if isinstance(op, (ast.In, ast.NotIn)) and self.list_name(right) is not None:
            found = self.f.list_find(right.id, left, line, "in", node)                    # type: ignore[attr-defined]
            return ast.UnaryOp(op=ast.Not(), operand=found) if isinstance(op, ast.NotIn) else found
        if self.f.list_operand(left) is not None or self.f.list_operand(right) is not None:
            return self.list_compare(node)
        if isinstance(op, (ast.In, ast.NotIn)):
            els = self.tuple_elements(right)
            key = self.tuple_source(left)
            if els is None and key is not None:
                # tier S2b: `t in d` of a dict with tuple keys is `(t__0, t__1) in d`
                node.left = ast.copy_location(ast.Tuple(elts=key[0], ctx=ast.Load()), left)
                node.comparators = [self.visit(right)]
                return node
            if els is None:
                return self.generic_visit(node)
            if key is not None or isinstance(left, ast.Tuple) or any(self.nested_item(e) for e in els):
                # #443 S2 step A: a tuple searched among tuples: `==` with each item, as a tuple compare does (no
                # float leaf: CPython's identity-first test then gives the same answer)
                tests = [self.visit(ast.copy_location(ast.Compare(left=copy.deepcopy(left), ops=[ast.Eq()],
                                                                  comparators=[e]), node)) for e in els]
                found = ast.Constant(False) if not tests else tests[0] if len(tests) == 1 else ast.BoolOp(
                    op=ast.Or(), values=tests)
                return ast.UnaryOp(op=ast.Not(), operand=found) if isinstance(op, ast.NotIn) else found
            kinds = self.kinds(right)
            x = self.visit(left)
            if not _pure(x):
                raise _Problem(line, f"`{ast.unparse(node)}`: an AOT program searches a tuple for a name or a constant "
                                     "(bind the value to a name first)")
            if (kinds is not None and "float" in kinds) or (isinstance(x, ast.Constant) and isinstance(x.value, float)) \
                    or (isinstance(x, ast.Name) and any(k == "float" for _, k in self.f.kinds.get(x.id, []))):
                raise _Problem(line, f"`{ast.unparse(node)}`: searching a tuple with a float depends on object identity "
                                     "for NaN in CPython (`x in t` is `y is x or y == x` for each item), which an AOT "
                                     "program does not have (aot/identity)")
            tests: list[ast.expr] = [ast.Compare(left=copy.deepcopy(x), ops=[ast.Eq()], comparators=[e]) for e in els]
            found: ast.expr = ast.Constant(False) if not tests else tests[0] if len(tests) == 1 else ast.BoolOp(
                op=ast.Or(), values=tests)
            return ast.UnaryOp(op=ast.Not(), operand=found) if isinstance(op, ast.NotIn) else found
        a, b = self.tuple_elements(left), self.tuple_elements(right)
        if a is None or b is None:
            if a is not None or b is not None:
                raise _Problem(line, f"`{ast.unparse(node)}` compares a tuple with something that is not a tuple")
            return self.generic_visit(node)
        if any(self.nested_item(e) for e in a + b):
            # #443 S2 step A: nested tuples of one structure compare as their leaves do, in order (a lexicographic
            # compare of equal-length parts is the lexicographic compare of their concatenation)
            fa, fb = self.leaves_of(a, line), self.leaves_of(b, line)
            if [s_ for _, s_ in fa] != [s_ for _, s_ in fb]:
                raise _Problem(line, f"`{ast.unparse(node)}` compares nested tuples of different structures, which "
                                     "this step does not take apart")
            a, b = [e for e, _ in fa], [e for e, _ in fb]
            left = ast.Tuple(elts=a, ctx=ast.Load())
            right = ast.Tuple(elts=b, ctx=ast.Load())
        if not all(_pure(e) or _item(e) or _field(e) for e in a + b):
            raise _Problem(line, f"`{ast.unparse(node)}`: an AOT program compares tuple names or displays of names and "
                                 "constants (bind the values to names first)")
        ka, kb = self.kinds(left), self.kinds(right)
        floats = any(k == "float" for k in (ka or ()) + (kb or ())) or any(
            isinstance(e, ast.Constant) and isinstance(e.value, float) for e in a + b) or any(
            isinstance(e, ast.Name) and any(k == "float" for _, k in self.f.kinds.get(e.id, [])) for e in a + b)
        ordering = isinstance(op, (ast.Lt, ast.LtE, ast.Gt, ast.GtE))
        fa = fb = None
        if floats and ordering:
            # #443 T1d: an ordering finds the first position whose pair is unequal. A float pair is unequal by `!=` but
            # for two NaNs, which CPython calls equal when they are one object: `_tp_nan_pair` stops the program there
            # (tpa_nan_pair); a NaN against a number, and an int against a float, are compared as CPython compares them
            fa, fb = self.float_positions(a, ka, line), self.float_positions(b, kb, line)
            floats = fa is None or fb is None
        if floats:
            raise _Problem(line, f"`{ast.unparse(node)}`: comparing tuples with a float element tests each pair by "
                                 "identity first in CPython (a NaN equals itself there), which an AOT program does not "
                                 "have (aot/identity)")
        # (an item equals itself here: no float item, and an int, bool or str equals itself; such a pair decides
        # nothing and is left out, which also keeps a C compiler from seeing `x != x`)
        differ = [i for i in range(min(len(a), len(b))) if not _same(a[i], b[i])]
        if isinstance(op, (ast.Eq, ast.NotEq)):
            if len(a) != len(b) or not differ:
                equal = len(a) == len(b)            # (different lengths: never equal; else every pair is one value)
                return ast.Constant(equal if isinstance(op, ast.Eq) else not equal)
            cmp = ast.Eq() if isinstance(op, ast.Eq) else ast.NotEq()
            parts: list[ast.expr] = [ast.Compare(left=a[i], ops=[cmp], comparators=[b[i]]) for i in differ]
            if len(parts) == 1:
                return parts[0]
            return ast.BoolOp(op=ast.And() if isinstance(op, ast.Eq) else ast.Or(), values=parts)
        if not isinstance(op, (ast.Lt, ast.LtE, ast.Gt, ast.GtE)):
            raise _Problem(line, f"`{ast.unparse(node)}`: `is` of tuples asks for object identity, and an AOT program "
                                 "has no tuple object yet")
        lengths = {ast.Lt: len(a) < len(b), ast.LtE: len(a) <= len(b), ast.Gt: len(a) > len(b),
                   ast.GtE: len(a) >= len(b)}[type(op)]
        result: ast.expr = ast.Constant(lengths)
        for i in reversed(differ):
            body: ast.expr = ast.Compare(left=copy.deepcopy(a[i]), ops=[type(op)()], comparators=[copy.deepcopy(b[i])])
            if fa is not None and fb is not None and fa[i] and fb[i]:
                body = ast.BoolOp(op=ast.Or(), values=[ast.Call(func=_name("_tp_nan_pair"), args=[
                    copy.deepcopy(a[i]), copy.deepcopy(b[i])], keywords=[]), body])
            result = ast.IfExp(test=ast.Compare(left=a[i], ops=[ast.NotEq()], comparators=[b[i]]),
                               body=body, orelse=result)
        return result

    def float_positions(self, elems: list[ast.expr], ks: tuple[str, ...] | None, line: int) -> list[bool] | None:
        """#443 T1d: which elements of a tuple about to be ordered are floats (from the tuple's kinds, else from each
        element: a constant, or a name the type checker typed); None when one is not known."""
        if ks is not None and len(ks) == len(elems) and all(isinstance(k, str) for k in ks):
            return [k == "float" for k in ks]
        out: list[bool] = []
        for e in elems:
            if isinstance(e, ast.UnaryOp) and isinstance(e.op, ast.USub):
                e = e.operand
            if isinstance(e, ast.Constant):
                out.append(isinstance(e.value, float))
                continue
            if not isinstance(e, ast.Name):
                return None
            found = {k for _, k in self.f.kinds.get(e.id, [])}
            if len(found) != 1:
                return None
            out.append(found == {"float"})
        return out
