"""AOT mode, tier S2c: list, set and dict comprehensions (design 4.3.2, S2c). Agent proposal, not owner-confirmed.

A comprehension that is the whole value of an assignment to a name (`xs = [...]`, `xs: list[int] = [...]`) or of a
`return` is rewritten, on the AST the lowering reads, into the loop it means:

    ys = [e for x in xs if c]        ys__c1: list[int] = []
                                     for x__c1 in xs:
                                         if c':
                                             ys__c1.append(e')
                                     ys = ys__c1

* Python 3 scoping: every comprehension variable is a hidden local (`x__c1`), so a name of the same spelling in the
  enclosing function is not touched; the accumulator is hidden too, so the target is bound only once the comprehension
  is complete (and `xs = [x + 1 for x in xs]` iterates the old list).
* The order of evaluation is CPython's: the first iterable first, then per item the conditions left to right and the
  element; of a dict comprehension the key before the value (PEP 572 / 3.8 order), through a temporary of the key type
  when the key is not a name or a constant.
* Types: the accumulator has the type of what it is bound to (the annotation, the type Pyrefly gives the target name,
  or the return annotation). A comprehension variable's type is read from Pyrefly at a probe: the copy of the source
  that Pyrefly types gets, just before the statement, `[(x, y,) for x in xs for y in ys]` (the clauses without their
  conditions, so a variable has its declared type, not a narrowed one), and each variable's type is the type of its
  load in that probe. The hidden local gets that type as an injected `kinds` entry.

`sum(it[, start])`, `any(it)`, `all(it)`, `min(it)` and `max(it)` that are the whole value of such a statement are the loops they mean too:
the iterable is any iterable a `for` loop takes (the site is the comprehension `(v for v in it)` with a hidden `v`,
typed at its probe as a comprehension variable is). An int sum adds as CPython's int fast path does (`acc = acc + v`);
a float sum takes a float constant start (an empty float sum with the default int start is the int 0, which a float
cannot hold) and adds with CPython's compensated summation (Neumaier: `cs_add` and `cs_to_double` in
Python/bltinmodule.c, each item through float() as `PyLong_AsDouble` takes an int); any() and all() stop at the first
true or false item, through every clause's loop; min() and max() keep the first item and replace it by one that
compares strictly smaller (larger), as `min_max` does, and of an empty iterable raise CPython's ValueError (an
`ir.Raise`, through a `raise` statement this pass marks) or, given `default=d`, are `d` (a constant or a name, of the
items' type: the rewrite reads it before the loop reads the iterable, which only a constant or a name allows); `sorted(it, reverse=r)` is the list built by the loop,
then sorted in place by CPython's listsort (`list.sort`, tp_aot.h), `r` a bool constant or a name.

`key=k` (sorted(), min(), max(), and `xs.sort(key=k)` as a statement): `k` is the name of a function or a lambda of one
parameter, applied by inlining (`f(v)`, or the lambda's body with its parameter as `v`), its value typed at the probe
through `(tp_key__p := <applied>), tp_key__p`. min() / max() compute each item's key as it is read and keep the item
whose key compares strictly smaller (larger). A keyed sort is what list_sort_impl does: `r` first, then the keys of
the list's items, left to right, into a hidden list, then the marker statement `KEYSORT(keys, r, xs)`, which the
lowering makes an `ir.ListSortKeyed` (the (key, position) pairs sorted by CPython's listsort, each list moved by the
positions; tuples.py gives it every element list of a list of tuples). `xs.sort(key=k)` only where the key cannot reach
`xs` (CPython shows the key an empty list): see `_list_keyed_sort`.

A generator expression that is the argument of such a call (leader, 2026-11-28: accepted, with laziness and the
short-circuit kept) is the site's comprehension itself, `sum(x * 2 for x in xs if c)`: its first iterable is evaluated
first, as the generator's creation evaluates it, and each item is computed when the loop reaches it, which is when the
call would take it from the generator: any() / all() stop computing at the first true (false) item, min() / max()
compute each item's key right after the item, sorted() computes every item before any key. sum(it, start) reads its
start before the loop, so a start that is not a constant or a name is refused unless the iterable is a name (CPython
evaluates the iterable first; this was a defect for any iterable before generators were accepted).

In the header of a `for` (#695) a sorted() or another reducer call, or a comprehension that is the whole iterable, is
bound to a hidden name before the loop (`hoist_inline`). `sorted()` of tuples without a key gets the key that orders
them the same way (`_tuple_key`), and `sorted(s)` of a set may visit the set, since its order is not seen.

Not rewritten, left for the lowering to refuse naming the reason: a comprehension anywhere else (an operand, an
argument), a generator expression anywhere else (aot/generator), an async comprehension; and refused here: `:=` inside one (it binds
a name of the enclosing function in CPython), a nested comprehension inside one (but a list comprehension in the
first iterable, alone or as an operand of its zip() / reversed() / enumerate(): `_inners` binds it to a hidden name
first, as CPython evaluates the first iterable in the enclosing scope; its variables typed at the site's probe).
"""
from __future__ import annotations

import ast
import copy
from dataclasses import dataclass, field

from typedpython import rebinding

COMPS = (ast.ListComp, ast.SetComp, ast.DictComp)
REDUCERS = ("sum", "any", "all", "min", "max", "sorted")
Kinds = dict[str, dict[str, list[tuple[int, str]]]]
KEYSORT = "__tp_keysort"    # `KEYSORT(keys, reverse, L)`: sort L by the keys list (ir.ListSortKeyed); tuples.py splits L
KEY = "<key>"               # the probe's entry of a site's key, beside its variables
_KEY_TYPES = ("int", "float", "str")    # a key of a sort (a list of bool does not exist yet); min / max take bool too


@dataclass(frozen=True)
class Site:
    """A statement whose whole value is a comprehension, in the function `qname`."""
    qname: str
    stmt: ast.stmt
    comp: ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp
    call: ast.Call | None = None          # sum() / any() / all(): the call, `comp` its iterable as `(v for v in it)`
    # the comprehension variables -> their hidden locals, filled by the rewrite (for `_hoist_nested`)
    mapping: dict[str, str] = field(default_factory=dict)


@dataclass
class Rewrite:
    kinds: Kinds
    problems: dict[str, str] = field(default_factory=dict)      # IR function name -> skip reason ("line N: ...")
    # id of the hidden name an inner comprehension was bound to (`_inners`) -> its type, for loops.py
    held: dict[int, str] = field(default_factory=dict)


class _Problem(Exception):
    def __init__(self, line: int, message: str) -> None:
        super().__init__(message)
        self.line = line


def _own_statements(fn: ast.FunctionDef) -> list[ast.stmt]:
    return [s for s in rebinding._own_statements(fn) if s is not fn]


def _value_of(s: ast.stmt) -> ast.expr | None:
    if isinstance(s, ast.Assign) and len(s.targets) == 1 and isinstance(s.targets[0], ast.Name):
        return s.value
    if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name) and s.value is not None:
        return s.value
    if isinstance(s, ast.Return) and s.value is not None:
        return s.value
    return None


def _reducer_of(s: ast.stmt) -> ast.Call | None:
    """The sum() / any() / all() call that is the whole value of `s` (a name assignment or a return), of an iterable
    that is not a generator expression."""
    value = _value_of(s)
    if isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id in REDUCERS \
            and value.args and not isinstance(value.args[0], ast.Starred) \
            and not (isinstance(value.args[0], ast.GeneratorExp) and any(g.is_async for g in value.args[0].generators)) \
            and not (value.func.id in ("min", "max", "sorted") and len(value.args) != 1):  # (min(a, b): an expression)
        return value
    return None


def _keyed_sort_of(s: ast.stmt) -> ast.Call | None:
    """`xs.sort(..., key=k, ...)` as a statement, of a name (tier S2c: the keyed sort this pass rewrites)."""
    if isinstance(s, ast.Expr) and isinstance(s.value, ast.Call) and isinstance(s.value.func, ast.Attribute) \
            and s.value.func.attr == "sort" and isinstance(s.value.func.value, ast.Name) \
            and any(k.arg == "key" for k in s.value.keywords):
        return s.value
    return None


def _key_of(call: ast.Call | None) -> ast.expr | None:
    return None if call is None else next((k.value for k in call.keywords if k.arg == "key"), None)


def _applied(key: ast.expr, arg: str) -> ast.expr:
    """The key applied to the local `arg`: `f(arg)` for a name, the lambda's body with its parameter as `arg`."""
    if isinstance(key, ast.Lambda):
        return _renamed(key.body, {key.args.args[0].arg: arg})              # type: ignore[return-value]
    return ast.Call(func=_renamed(key, {}), args=[ast.Name(id=arg, ctx=ast.Load())], keywords=[])


class _Substitute(ast.NodeTransformer):
    def __init__(self, name: str, value: ast.expr) -> None:
        self.name, self.value = name, value

    def visit_Name(self, node: ast.Name) -> ast.AST:
        import copy
        return copy.deepcopy(self.value) if node.id == self.name else node


def _applied_to(key: ast.expr, value: ast.expr) -> ast.expr:
    """The key applied to the expression `value` (only for the probe, which types it)."""
    import copy
    if isinstance(key, ast.Lambda):
        return _Substitute(key.args.args[0].arg, value).visit(copy.deepcopy(key.body))   # type: ignore[return-value]
    return ast.Call(func=copy.deepcopy(key), args=[copy.deepcopy(value)], keywords=[])


def _check_key(key: ast.expr, line: int) -> None:
    """A key is the name of a function or a lambda of one positional parameter whose body binds nothing and makes
    no function (inlined, it is evaluated where the key would be called, with the names it reads read then)."""
    if isinstance(key, ast.Name):
        return
    if not isinstance(key, ast.Lambda):
        raise _Problem(line, f"the key= `{ast.unparse(key)}` is the name of a function or a lambda of one parameter in "
                             "an AOT program")
    a = key.args
    if len(a.args) != 1 or a.posonlyargs or a.kwonlyargs or a.vararg or a.kwarg or a.defaults:
        raise _Problem(line, f"the key `{ast.unparse(key)}` is a lambda of one parameter in an AOT program")
    for n in ast.walk(key.body):
        if isinstance(n, (ast.NamedExpr, ast.Lambda, ast.GeneratorExp, ast.Yield, ast.YieldFrom, ast.Await, *COMPS)):
            raise _Problem(line, f"the key `{ast.unparse(key)}`: a lambda key holds no comprehension, lambda, generator "
                                 "or `:=` in an AOT program")


def _view_list(value: ast.expr, taken: set[str]) -> ast.ListComp | None:
    """`list(d.keys())` (`values()`, `items()`) as the list comprehension it means, `[v for v in d.keys()]`: list() of
    any iterable is the list its loop builds (tier S2c, #443). None: the value is not that."""
    if isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id == "list" \
            and len(value.args) == 1 and not value.keywords and isinstance(value.args[0], ast.Call) \
            and isinstance(value.args[0].func, ast.Attribute) and value.args[0].func.attr in ("keys", "values", "items") \
            and not value.args[0].args and not value.args[0].keywords:
        k = 0
        while f"item__v{k}" in taken:
            k += 1
        v = f"item__v{k}"
        taken.add(v)
        comp = ast.ListComp(elt=ast.Name(id=v, ctx=ast.Load()), generators=[ast.comprehension(
            target=ast.Name(id=v, ctx=ast.Store()), iter=value.args[0], ifs=[], is_async=0)])
        return ast.copy_location(comp, value)
    return None


def _comp_of(s: ast.stmt) -> ast.ListComp | ast.SetComp | ast.DictComp | None:
    value = _value_of(s)
    if value is None:
        return None
    if isinstance(value, COMPS) and not any(g.is_async for g in value.generators):
        return value
    return None


def sites(functions: list[tuple[str, ast.FunctionDef]]) -> list[Site]:
    """Every statement of the functions whose value is a comprehension, or a sum() / any() / all(), this pass
    rewrites."""
    out: list[Site] = []
    for q, fn in functions:
        taken = _names(fn)
        k = 0
        for s in _own_statements(fn):
            if (view := _view_list(_value_of(s), taken)) is not None:
                s.value = view                                  # type: ignore[attr-defined]
            if (c := _comp_of(s)) is not None:
                out.append(Site(q, s, c))
            elif (call := _reducer_of(s)) is not None and isinstance(call.args[0], ast.GeneratorExp):
                out.append(Site(q, s, call.args[0], call))     # (leader 2026-11-28: the generator is the loop it means)
            elif (call := _reducer_of(s) or _keyed_sort_of(s)) is not None:
                while True:
                    k += 1
                    v = f"item__s{k}"
                    if v not in taken:
                        taken.add(v)
                        break
                it = call.func.value if isinstance(call.func, ast.Attribute) else call.args[0]
                gen = ast.GeneratorExp(elt=ast.Name(id=v, ctx=ast.Load()), generators=[ast.comprehension(
                    target=ast.Name(id=v, ctx=ast.Store()), iter=it, ifs=[], is_async=0)])
                out.append(Site(q, s, ast.copy_location(gen, it), call))
    for site in out:
        _wrap_reducers(site.comp, _names(dict(functions)[site.qname]) | {
            n for x in out for n in _variables(x.comp)})
    return out


def _inline_candidate(e: ast.AST) -> bool:
    """What `hoist_inline` binds to a hidden name: a list / set / dict comprehension, or a reducer call (of a
    generator or of any iterable) without a key."""
    if isinstance(e, COMPS):
        return True
    return isinstance(e, ast.Call) and isinstance(e.func, ast.Name) and e.func.id in REDUCERS and len(e.args) >= 1 \
        and not isinstance(e.args[0], ast.Starred) and not any(k.arg == "key" for k in e.keywords) \
        and not (e.func.id in ("min", "max") and len(e.args) != 1)


def _sorted_call(e: ast.AST) -> bool:
    """`sorted(it, ...)`, with a key or without."""
    return isinstance(e, ast.Call) and isinstance(e.func, ast.Name) and e.func.id == "sorted" and len(e.args) == 1 \
        and not isinstance(e.args[0], ast.Starred)


@dataclass
class IfHoist:
    """A comprehension or reducer `hoist_inline` bound before an `if` / `elif` or a `for` (whose line no probe may precede):
    typed by the spans Pyrefly gives the nodes of the `if` line. `loads`: variable -> the node typing it (its first
    load, or the iterable an item variable reads, `item` True)."""
    bind: ast.Assign
    comp: ast.expr
    whole: ast.expr
    loads: dict[str, tuple[ast.expr, bool]]
    arg: ast.expr | None = None             # a reducer's iterable: Pyrefly types it, not the call's result
    key: ast.expr | None = None             # the key of a sorted()

    def whole_type(self, typed: "dict[int, str]") -> str | None:
        """The type of the bound value: a comprehension's by its span; a reducer's from its iterable's items, as
        CPython's sum() / min() / max() / sorted() / any() / all() give them."""
        if not isinstance(self.whole, ast.Call):
            whole = typed.get(id(self.whole))
            if whole is None and isinstance(self.whole, ast.ListComp) and (e := typed.get(id(self.whole.elt))):
                whole = f"list[{e}]"        # (in a `for` header Pyrefly gives the element's type, not the list's)
            return whole
        f = self.whole.func.id                                          # type: ignore[attr-defined]
        if f in ("any", "all"):
            return "bool"
        spelled = typed.get(id(self.arg)) if self.arg is not None else None
        item = _iterated(spelled)
        if item is None:
            return None
        if f == "sorted":
            return f"list[{item}]"
        if f == "sum":
            start = self.whole.args[1] if len(self.whole.args) > 1 else None
            if item == "float" or (isinstance(start, ast.Constant) and type(start.value) is float):
                return "float"
            return "int" if item in ("int", "bool") else None
        return item                                                     # min / max


def _iterated(spelled: str | None) -> str | None:
    """The type of an item of an iterable Pyrefly spells `spelled`."""
    if spelled in ("str", "range"):
        return "str" if spelled == "str" else "int"
    if spelled is None or "[" not in spelled or not spelled.endswith("]"):
        return None
    base = spelled[:spelled.index("[")].rsplit(".", 1)[-1]
    args = [a.strip() for a in rebinding._split_top_level(spelled[spelled.index("[") + 1:-1])]
    if base in ("dict_items", "ItemsView") and len(args) == 2:
        return f"tuple[{args[0]}, {args[1]}]"
    if base == "dict_values" and len(args) == 2:
        return args[1]
    if base == "tuple":
        return args[0] if len(args) == 2 and args[1] == "..." else None
    # (the first argument: `Generator[int, None, None]` is spelled with its send and return types too)
    return args[0]


def typed_nodes(hoists: list[IfHoist]) -> list[ast.expr]:
    """The nodes of the source whose types `hoist_types` reads."""
    return [h.whole for h in hoists] + [e for h in hoists for e in (h.arg, h.key) if e is not None] \
        + [h.whole.elt for h in hoists if isinstance(h.whole, ast.ListComp)] \
        + [n for h in hoists for n, _ in h.loads.values()]


def hoist_types(hoists: list[IfHoist], typed: dict[int, str], comp_types: dict[tuple[int, str], str]) -> None:
    """The types of the hidden names bound before an `if` or a `for`, and of their variables, into `comp_types`."""
    for h in hoists:
        whole = h.whole_type(typed)
        if whole is not None:
            comp_types[(id(h.comp), "<whole>")] = whole
        for v, (n, item) in h.loads.items():
            got = _iterated(typed.get(id(n))) if item else typed.get(id(n))
            if got is not None:
                comp_types[(id(h.comp), v)] = got
        if h.key is not None and (got := typed.get(id(h.key))) is not None:
            # (a function or a lambda is spelled as a callable, `(s: str) -> int`)
            if got.startswith("(") and "-> " in got:
                comp_types[(id(h.comp), KEY)] = got.rsplit("-> ", 1)[-1]


def hoist_inline(functions: list[tuple[str, ast.FunctionDef]], loops: bool = False) -> list[IfHoist]:
    """A comprehension or a reducer call (`_inline_candidate`) inside an expression of a simple statement (an
    expression statement, an assignment, an augmented assignment, a return), not its whole value: bound to a hidden
    name in a statement just before (`tp_hoisted`), which `sites` then finds as any comprehension bound to a name.
    `sep.join(gen)` joins the list the generator makes, so its generator is a list comprehension first. Left as it is
    when a call with an effect is evaluated before it (it would run after), or when it is in a part CPython may skip
    (an if-else branch, an and / or operand after the first).

    The test of an `if` (an `elif` too: the `if` in an `else` block) the same, the binding put just before the `if`
    in its own block; those are returned (`IfHoist`), typed without a probe.

    With `loops` (the AOT mode, #695) the iterable of a `for` too, itself or the reducer calls in it
    (`for k, v in sorted(d.items())`, `for i, x in enumerate(sorted(xs))`): CPython evaluates it once, before the
    loop. A comprehension that is an operand of zip() / reversed() is left to loops.py."""
    ifs: list[IfHoist] = []
    for q, fn in functions:
        taken = _names(fn)
        k = 0
        for s in [s for s in _own_statements(fn) if isinstance(s, (ast.Expr, ast.Assign, ast.AugAssign, ast.Return,
                                                                     ast.AnnAssign, ast.If))
                  or (loops and isinstance(s, ast.For))]:
            value = s.test if isinstance(s, ast.If) else s.iter if isinstance(s, ast.For) else getattr(s, "value", None)
            if value is None:
                continue
            for c in ast.walk(value):          # `sep.join(gen)`: the list the generator makes
                if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute) and c.func.attr == "join" \
                        and len(c.args) == 1 and isinstance(c.args[0], ast.GeneratorExp):
                    g = c.args[0]
                    c.args = [ast.copy_location(ast.ListComp(elt=g.elt, generators=g.generators), g)]
            whole = value if isinstance(s, (ast.Assign, ast.AnnAssign, ast.Return)) else None
            found: list[ast.expr] = []

            def collect(e: ast.AST) -> None:
                if isinstance(s, ast.For):
                    if (e is value and isinstance(e, COMPS)) or _sorted_call(e) \
                            or (_inline_candidate(e) and not isinstance(e, COMPS)):
                        found.append(e)                                  # type: ignore[arg-type]
                        return
                elif e is not whole and _inline_candidate(e):
                    found.append(e)                                      # type: ignore[arg-type]
                    return
                if isinstance(e, (ast.Lambda, ast.GeneratorExp, *COMPS)):
                    return
                if isinstance(e, ast.IfExp):
                    collect(e.test)
                    return
                if isinstance(e, ast.BoolOp):
                    collect(e.values[0])
                    return
                for child in ast.iter_child_nodes(e):
                    collect(child)

            collect(value)
            if not found:
                continue
            # (ids of expression nodes only: the Load / Store contexts are objects shared by every node)
            inside = {id(n) for c in found for n in ast.walk(c) if isinstance(n, ast.expr)}

            def runs_before(c: ast.expr) -> bool:
                """A call with an effect that CPython evaluates before `c` (one written before it that does not
                hold it: a call that holds it runs after its arguments)."""
                mine = {id(x) for x in ast.walk(c) if isinstance(x, ast.expr)}
                return any(isinstance(n, ast.Call) and id(n) not in inside
                           and not any(id(x) in mine for x in ast.walk(n))
                           and (n.lineno, n.col_offset) < (c.lineno, c.col_offset)
                           and not (isinstance(n.func, ast.Name) and n.func.id in _PURE_CALLS)
                           for n in ast.walk(value))

            if any(runs_before(c) for c in found):
                continue
            pre: list[ast.stmt] = []
            for c in found:
                while True:
                    k += 1
                    h = f"h__i{k}"
                    if h not in taken:
                        taken.add(h)
                        break
                bind = _located(ast.Assign(targets=[ast.Name(id=h, ctx=ast.Store())], value=c), s)
                bind.tp_hoisted = True                                  # type: ignore[attr-defined]
                if isinstance(s, (ast.If, ast.For)):
                    bind.tp_hoisted_if = True                           # type: ignore[attr-defined]
                    ifs.append(_if_hoist(bind, c, taken))                # type: ignore[arg-type]
                pre.append(bind)                                        # type: ignore[arg-type]
                held = ast.copy_location(ast.Name(id=h, ctx=ast.Load()), c)
                for parent in ast.walk(s):
                    for name, v in ast.iter_fields(parent):
                        if v is c:
                            setattr(parent, name, held)
                        elif isinstance(v, list) and any(x is c for x in v):
                            setattr(parent, name, [held if x is c else x for x in v])
            _replace(fn, s, pre + [s])
    return ifs


def _if_hoist(bind: ast.Assign, c: ast.expr, taken: set[str]) -> IfHoist:
    """The typing record of a candidate bound before an `if`. A reducer of an iterable that is not a generator is the
    same call of `(v for v in it)` first, `v` typed as an item of `it`."""
    key = _key_of(c) if isinstance(c, ast.Call) else None
    if isinstance(c, ast.Call) and not isinstance(c.args[0], (ast.GeneratorExp, *COMPS)):
        k = 0
        while f"item__f{k}" in taken:
            k += 1
        v = f"item__f{k}"
        taken.add(v)
        it = c.args[0]
        gen = ast.GeneratorExp(elt=ast.Name(id=v, ctx=ast.Load()), generators=[ast.comprehension(
            target=ast.Name(id=v, ctx=ast.Store()), iter=it, ifs=[], is_async=0)])
        for n in ast.walk(gen):
            if "lineno" in n._attributes and not hasattr(n, "lineno"):
                ast.copy_location(n, it)
        c.args = [gen] + c.args[1:]
        return IfHoist(bind, gen, c, {v: (it, True)}, it, key)
    comp = c.args[0] if isinstance(c, ast.Call) else c
    names = _variables(comp)                                            # type: ignore[arg-type]
    loads = sorted((n for n in ast.walk(comp) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)
                    and n.id in names), key=lambda n: (n.lineno, n.col_offset))
    first: dict[str, tuple[ast.expr, bool]] = {}
    for n in loads:
        first.setdefault(n.id, (n, False))
    return IfHoist(bind, comp, c, first, comp if isinstance(c, ast.Call) else None, key)


def _wrap_reducers(comp: ast.expr, taken: set[str]) -> None:
    """A sum() / any() / all() / min() / max() / sorted() of an iterable that is not a generator, in `comp`'s element
    or a later clause's iterable: the same call of `(v for v in it)` with a fresh `v` (the same items in the same
    order, so the same result and the same error), which `_nested` builds at each pass."""
    k = 0
    parts = [g.iter for g in getattr(comp, "generators", [])[1:]]
    parts += [comp.key, comp.value] if isinstance(comp, ast.DictComp) else [getattr(comp, "elt", None)]
    for part in parts:
        if part is None:
            continue
        for c in ast.walk(part):
            if isinstance(c, ast.Call) and isinstance(c.func, ast.Name) and c.func.id in REDUCERS \
                    and len(c.args) == 1 and not c.keywords \
                    and not isinstance(c.args[0], (ast.GeneratorExp, ast.Starred)):
                while True:
                    k += 1
                    v = f"item__w{k}"
                    if v not in taken:
                        taken.add(v)
                        break
                it = c.args[0]
                gen = ast.GeneratorExp(elt=ast.Name(id=v, ctx=ast.Load()), generators=[ast.comprehension(
                    target=ast.Name(id=v, ctx=ast.Store()), iter=it, ifs=[], is_async=0)])
                c.args = [ast.fix_missing_locations(ast.copy_location(gen, it))]
                for n in ast.walk(c.args[0]):
                    if not hasattr(n, "lineno") and "lineno" in n._attributes:
                        ast.copy_location(n, it)


def _variables(comp: ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp) -> list[str]:
    """The comprehension's variables, in the order their clauses bind them (each once)."""
    names: list[str] = []
    for g in comp.generators:
        for n in ast.walk(g.target):
            if isinstance(n, ast.Name) and n.id not in names:
                names.append(n.id)
    return names


def _src(node: ast.AST) -> str:
    """`ast.unparse(node)` for a probe, except that a call the threads desugar rewrote (tier T1d: `q.get()` is
    `q._tp_get_Queue_int(True, False, 0.0)`, a name the type checker does not know) is spelled as the program wrote it
    (`tp_src`), so the probe is typed."""
    if not any(hasattr(n, "tp_src") for n in ast.walk(node)):
        return ast.unparse(node)

    class Back(ast.NodeTransformer):
        def visit(self, n: ast.AST) -> ast.AST:
            if hasattr(n, "tp_src"):
                return ast.Name(id=n.tp_src, ctx=ast.Load())       # type: ignore[attr-defined]
            return super().visit(n)
    return ast.unparse(Back().visit(copy.deepcopy(node)))


def probe(probed: str, probes: list[rebinding.Probe], wanted: list[rebinding.Assignment],
          found: list[Site]) -> tuple[str, list[rebinding.Probe], dict[tuple[int, str], tuple[int, int]]]:
    """`probed` (rebinding.probe's copy) with a probe before each site's statement: (the new copy, the assignment
    probes moved to where they now are, (id of the comprehension, variable) -> (line, column) of its load)."""
    lines = probed.splitlines(keepends=True)
    placed: dict[tuple[int, str], tuple[int, int]] = {}
    inserts: list[tuple[int, int, Site]] = []
    for site in found:
        s = site.stmt
        # the statement's column in the copy: the assignment probes inserted before it on its line come first
        shift = sum(len(("; " + a.name).encode()) for a in wanted
                    if a.end_line == s.lineno and a.end_byte <= s.col_offset)
        inserts.append((s.lineno, s.col_offset + shift, site))
    for line_no, at, site in sorted(inserts, key=lambda t: (t[0], t[1]), reverse=True):
        if getattr(site.stmt, "tp_hoisted_if", False):
            continue                        # (typed by its spans: no probe may precede an `if`)
        names = _variables(site.comp)
        if not names:
            continue
        key = _key_of(site.call)
        applied = ""
        if key is not None and isinstance(key, (ast.Name, ast.Lambda)) \
                and (len(names) == 1 or isinstance(site.comp, ast.GeneratorExp)):
            try:
                _check_key(key, s.lineno)
                applied = _src(_applied_to(key, site.comp.elt))             # type: ignore[union-attr]
            except _Problem:
                applied = ""                        # (refused with its reason by the rewrite)
        head = "[(" + "".join(f"{n}, " for n in names)
        offsets: dict[str, int] = {}
        # the loads: the tuple at the head; offsets in UTF-8 bytes from the start of the insertion
        pos = len("[(".encode())
        for n in names:
            offsets[n] = pos
            pos += len(f"{n}, ".encode())
        if applied:
            # the key's value, through a name whose load is typed: `(tp_key__p := <key applied>), tp_key__p, `
            bound = f"(tp_key__p := {applied}), "
            head += bound + "tp_key__p, "
            offsets[KEY] = pos + len(bound.encode())
            pos += len(bound.encode()) + len("tp_key__p, ".encode())
        if getattr(site.stmt, "tp_hoisted", False):
            # the hidden name's type: the whole value, typed through a name (`hoist_inline`)
            bound = f"(tp_op__p := {_src(site.stmt.value)}), "    # type: ignore[attr-defined]
            head += bound + "tp_op__p, "
            offsets["<whole>"] = pos + len(bound.encode())
            pos += len(bound.encode()) + len("tp_op__p, ".encode())
        for label, text_of in inner_probes(site.comp):
            bound = f"(tp_op__p := {text_of}), "
            head += bound + "tp_op__p, "
            offsets[label] = pos + len(bound.encode())
            pos += len(bound.encode()) + len("tp_op__p, ".encode())
        for label, op in operand_probes(site.comp):
            # an expression operand of a zip() / reversed() the comprehension's loop reads, typed through a name
            bound = f"(tp_op__p := {_src(op)}), "
            head += bound + "tp_op__p, "
            offsets[label] = pos + len(bound.encode())
            pos += len(bound.encode()) + len("tp_op__p, ".encode())
        text = head + ") for "
        text += " for ".join(f"{_src(g.target)} in {_src(g.iter)}" for g in site.comp.generators)
        text += "]; "
        size = len(text.encode())
        encoded = lines[line_no - 1].encode()
        lines[line_no - 1] = encoded[:at].decode() + text + encoded[at:].decode()
        probes = [rebinding.Probe(p.name, p.line, p.column + size, p.assignment)
                  if p.line == line_no and p.column > at else p for p in probes]
        placed = {k: ((ln, col + size) if ln == line_no and col > at else (ln, col)) for k, (ln, col) in placed.items()}
        for n in offsets:
            placed[(id(site.comp), n)] = (line_no, at + offsets[n] + 1)
    return "".join(lines), probes, placed


def _inners(comp: ast.expr) -> list[ast.ListComp]:
    """The list comprehensions in the first iterable of `comp` that are bound to a hidden name before it (CPython
    evaluates the first iterable in the enclosing scope, before the comprehension runs): the iterable itself, or an
    operand of its zip() / reversed() (under an enumerate() too). Each holds no comprehension of its own."""
    gens = getattr(comp, "generators", [])
    if not gens:
        return []
    it = gens[0].iter
    if isinstance(it, ast.Call) and isinstance(it.func, ast.Name) and it.func.id == "enumerate" and it.args:
        it = it.args[0]
    if isinstance(it, ast.Call) and isinstance(it.func, ast.Attribute) and isinstance(it.func.value, ast.DictComp) \
            and it.func.attr in ("items", "keys", "values") and not it.args:
        it = it.func.value                  # (tier S2c: `{k: v for ...}.items()`, the dict held, then its view)
    # (a set comprehension is not: an AOT program does not loop over a set, whose order is CPython's set table)
    found: list = [it] if isinstance(it, (ast.ListComp, ast.DictComp)) else []
    if isinstance(it, ast.Call) and isinstance(it.func, ast.Name) and it.func.id in ("zip", "reversed"):
        found = [a for a in it.args if isinstance(a, ast.ListComp)]     # (zip / reversed read lists by index)
    return [c for c in found if not any(n is not c and isinstance(n, (*COMPS, ast.GeneratorExp, ast.Lambda,
                                                                      ast.NamedExpr)) for n in ast.walk(c))]


_PURE_CALLS = ("len", "abs", "str", "int", "float", "bool", "min", "max", "round")


def _is_nested(e: ast.AST) -> bool:
    """A comprehension `_nested` builds at each pass: a list or dict comprehension, or a reducer of a generator
    without a key, each holding no comprehension of its own."""
    if isinstance(e, ast.Call) and isinstance(e.func, ast.Name) and e.func.id in REDUCERS and len(e.args) == 1 \
            and isinstance(e.args[0], ast.GeneratorExp) and not e.keywords:
        body: ast.AST = e.args[0]
    elif isinstance(e, (ast.ListComp, ast.DictComp)):
        body = e
    else:
        return False
    return not any(n is not body and isinstance(n, (*COMPS, ast.GeneratorExp, ast.Lambda, ast.NamedExpr))
                   for n in ast.walk(body))


def _nested(comp: ast.expr) -> list[ast.expr]:
    """The comprehensions of `comp`'s element and of the iterables of its later clauses that are built anew at each
    pass of the outer loop (`_is_nested`), in the order CPython evaluates them. One in the element only when what
    else the element calls is a builtin without effects (the inner one is built before the rest of the element)."""
    found: list[ast.expr] = []

    def collect(e: ast.AST) -> list[ast.expr]:
        if _is_nested(e):
            return [e]                                                   # type: ignore[list-item]
        out: list[ast.expr] = []
        # (not a part CPython may skip: a branch of `a if c else b`, an operand of `and` / `or` after the first)
        if isinstance(e, ast.IfExp):
            return collect(e.test)
        if isinstance(e, ast.BoolOp):
            return collect(e.values[0])
        for child in ast.iter_child_nodes(e):
            out += collect(child)
        return out

    gens = getattr(comp, "generators", [])
    for g in gens[1:]:
        found += collect(g.iter)
    elts = [comp.key, comp.value] if isinstance(comp, ast.DictComp) else [getattr(comp, "elt", None)]
    for elt in elts:
        if elt is None:
            continue
        inner = collect(elt)
        if not inner:
            continue
        inside = {id(n) for c in inner for n in ast.walk(c) if isinstance(n, ast.expr)}
        others = [n for n in ast.walk(elt) if id(n) not in inside and isinstance(n, ast.Call)]
        if all(isinstance(c.func, ast.Name) and c.func.id in _PURE_CALLS for c in others):
            found += inner
    return found


def _nested_body(c: ast.expr) -> ast.expr:
    return c.args[0] if isinstance(c, ast.Call) else c                  # type: ignore[return-value]


def inner_probes(comp: ast.expr) -> list[tuple[str, str]]:
    """Probe entries (label, expression text) typing each inner comprehension of `comp` (`_inners`) and each of its
    variables: `<in k>` the comprehension, `<in k.v>` the variable (`[v for <its clauses, no conditions>][0]`)."""
    out: list[tuple[str, str]] = []
    for k, c in enumerate(_inners(comp)):
        out.append((f"<in{k}>", _src(c)))
        clauses = " ".join(f"for {_src(g.target)} in {_src(g.iter)}" for g in c.generators)
        for v in _variables(c):
            out.append((f"<in{k}.{v}>", f"[{v} {clauses}][0]"))
    for k, c in enumerate(_nested(comp)):
        # (inside the probe's head, where the outer variables are bound, as they are where the inner one is built)
        out.append((f"<ne{k}>", _src(c)))
        body = _nested_body(c)
        clauses = " ".join(f"for {_src(g.target)} in {_src(g.iter)}" for g in body.generators)  # type: ignore[attr-defined]
        for v in _variables(body):                                      # type: ignore[arg-type]
            out.append((f"<ne{k}.{v}>", f"[{v} {clauses}][0]"))
    return out


def operand_probes(comp: ast.expr) -> list[tuple[str, ast.expr]]:
    """The operands of the zip() / reversed() iterables of `comp`'s generators that are not names or str constants
    (loops.py holds each in a hidden local of the operand's type), labelled for the probe."""
    found: list[tuple[str, ast.expr]] = []
    for g, gen in enumerate(getattr(comp, "generators", [])):
        it = gen.iter
        if isinstance(it, ast.Call) and isinstance(it.func, ast.Name) and it.func.id == "enumerate" and it.args:
            it = it.args[0]
        if isinstance(it, ast.Call) and isinstance(it.func, ast.Name) and it.func.id in ("zip", "reversed"):
            for a, op in enumerate(it.args):
                if not (isinstance(op, ast.Name) or isinstance(op, ast.Constant) and isinstance(op.value, str)):
                    found.append((f"<op{g}.{a}>", op))
    return found


def _names(fn: ast.FunctionDef) -> set[str]:
    return {n.id for n in ast.walk(fn) if isinstance(n, ast.Name)} | {a.arg for a in ast.walk(fn)
                                                                     if isinstance(a, ast.arg)}


class _Rename(ast.NodeTransformer):
    def __init__(self, mapping: dict[str, str]) -> None:
        self.mapping = mapping

    def visit_Name(self, node: ast.Name) -> ast.AST:
        if node.id in self.mapping:
            return ast.copy_location(ast.Name(id=self.mapping[node.id], ctx=node.ctx), node)
        return node


def _renamed(node: ast.AST, mapping: dict[str, str]) -> ast.AST:
    import copy
    return _Rename(mapping).visit(copy.deepcopy(node))


def _located(node: ast.AST, at: ast.stmt) -> ast.AST:
    """`node` with the location of `at` wherever it has none (the nodes this pass makes)."""
    for n in ast.walk(node):
        if "lineno" in n._attributes and not hasattr(n, "lineno"):
            n.lineno, n.col_offset = at.lineno, at.col_offset
            n.end_lineno, n.end_col_offset = at.end_lineno, at.end_col_offset
    return node


def _float_constant(e: ast.expr | None) -> bool:
    if isinstance(e, ast.UnaryOp) and isinstance(e.op, (ast.USub, ast.UAdd)):
        e = e.operand
    return isinstance(e, ast.Constant) and type(e.value) is float


def _annotation_of(spelled: str, line: int) -> ast.expr:
    try:
        return ast.parse(spelled, mode="eval").body
    except SyntaxError:
        raise _Problem(line, f"the comprehension is bound to a `{spelled}`, a type the AOT mode does not spell")


_CLASSES: dict[str, bool] = {}      # the program's classes, for the call of `rewrite` that is running (see below)


def program_classes(tree: ast.Module) -> dict[str, bool]:
    """The program's classes: name -> whether an instance has a `__del__` to run or may hold one that has (a field
    annotation or a base that names such a class, however it is written: `list[R]`, `"R | None"`)."""
    classes = [c for c in tree.body if isinstance(c, ast.ClassDef)]
    names = {c.name for c in classes}
    final = {c.name for c in classes if any(isinstance(s, ast.FunctionDef) and s.name == "__del__" for s in c.body)}
    mentions: dict[str, set[str]] = {}
    for c in classes:
        seen: set[str] = set()
        for part in [*c.bases, *(s.annotation for s in ast.walk(c) if isinstance(s, ast.AnnAssign))]:
            for n in ast.walk(part):
                if isinstance(n, ast.Name):
                    seen.add(n.id)
                elif isinstance(n, ast.Constant) and isinstance(n.value, str):
                    import re
                    seen.update(re.findall(r"[A-Za-z_]\w*", n.value))
        mentions[c.name] = seen & names
    changed = True
    while changed:
        changed = False
        for name, seen in mentions.items():
            if name not in final and seen & final:
                final.add(name)
                changed = True
    return {name: name in final for name in names}


def rewrite(found: list[Site], functions: list[tuple[str, ast.FunctionDef]], kinds: Kinds,
            types: dict[tuple[int, str], str], classes: dict[str, bool] | None = None, aot: bool = True) -> Rewrite:
    """Rewrite every site in place (see the module docstring). `types`: (id of the comprehension, variable) -> the
    type Pyrefly gives the variable at its probe. `classes`: `program_classes` of the module (#443: min() and max()
    with a key hold an instance of one)."""
    global _CLASSES, _AOT
    _CLASSES = classes or {}
    _AOT = aot
    out = Rewrite({q: {n: list(v) for n, v in d.items()} for q, d in kinds.items()})
    by_function = dict(functions)
    taken = {q: _names(fn) for q, fn in functions}
    counter: dict[str, int] = {}
    for site in found:
        if site.qname in out.problems:
            continue
        try:
            if getattr(site.stmt, "tp_hoisted", False):
                spelled = types.get((id(site.comp), "<whole>"))
                if spelled is None:
                    raise _Problem(site.stmt.lineno, f"`{ast.unparse(site.stmt.value)}`: its type is not known here; "
                                                            "bind it to a name first")  # type: ignore[attr-defined]
                h = site.stmt.targets[0].id                                 # type: ignore[attr-defined]
                out.kinds.setdefault(site.qname, {})[h] = [(site.stmt.lineno, spelled)]
            pre = _hoist_inners(site, by_function[site.qname], out, types, taken[site.qname], counter)
            later = _hoist_nested(site, by_function[site.qname], out, types, taken[site.qname], counter)
            new = pre + _rewrite_site(site, by_function[site.qname], out.kinds.setdefault(site.qname, {}), types,
                                      taken[site.qname], counter)
            for h, inner in later:
                # the outer variables the inner one reads, renamed as the outer rewrite renamed them (in place, so
                # the probe's types keyed by the nodes still apply); an inner variable of an outer one's name is not
                own = set(_variables(inner.comp))
                if own & set(site.mapping):
                    raise _Problem(site.stmt.lineno, f"`{ast.unparse(inner.stmt.value)}` rebinds a variable of the "  # type: ignore[attr-defined]
                                                     "comprehension it is in, which an AOT program does not do yet")
                for n in ast.walk(inner.stmt):
                    if isinstance(n, ast.Name) and n.id in site.mapping:
                        n.id = site.mapping[n.id]
                stmts = _rewrite_site(inner, by_function[site.qname], out.kinds.setdefault(site.qname, {}), types,
                                      taken[site.qname], counter)
                _insert_before_use(new, h, stmts, site.stmt.lineno)
        except _Problem as e:
            out.problems[site.qname] = f"line {e.line}: {e if _AOT else _extension_wording(str(e))}"
            continue
        _replace(by_function[site.qname], site.stmt, new)
    return out


def _hoist_inners(site: Site, fn: ast.FunctionDef, out: Rewrite, types: dict[tuple[int, str], str], taken: set[str],
                  counter: dict[str, int]) -> list[ast.stmt]:
    """Each inner comprehension of the site (`_inners`), left to right: bound to a hidden name, rewritten as a site
    of its own (its variables typed by the site's probe), and replaced in the site by that name."""
    pre: list[ast.stmt] = []
    kinds = out.kinds.setdefault(site.qname, {})
    s = site.stmt
    for k, c in enumerate(_inners(site.comp)):
        spelled = types.get((id(site.comp), f"<in{k}>"))
        if spelled is None:
            raise _Problem(s.lineno, f"`{ast.unparse(c)}`: the comprehension's type is not known")
        for v in _variables(c):
            got = types.get((id(site.comp), f"<in{k}.{v}>"))
            if got is None:
                raise _Problem(s.lineno, f"`{ast.unparse(c)}`: the type of `{v}` is not known")
            types[(id(c), v)] = got
        h = _fresh("h", taken, counter, site.qname)
        bind = _located(ast.Assign(targets=[ast.Name(id=h, ctx=ast.Store())], value=c), s)
        assert isinstance(bind, ast.Assign)
        kinds.setdefault(h, []).append((s.lineno, spelled))
        pre += _rewrite_site(Site(site.qname, bind, c), fn, kinds, types, taken, counter)
        held = ast.copy_location(ast.Name(id=h, ctx=ast.Load()), c)
        out.held[id(held)] = spelled
        for parent in ast.walk(site.comp):
            for name, value in ast.iter_fields(parent):
                if value is c:
                    setattr(parent, name, held)
                elif isinstance(value, list) and any(x is c for x in value):
                    setattr(parent, name, [held if x is c else x for x in value])
    return pre


def _hoist_nested(site: Site, fn: ast.FunctionDef, out: Rewrite, types: dict[tuple[int, str], str], taken: set[str],
                  counter: dict[str, int]) -> list[tuple[str, list[ast.stmt]]]:
    """Each comprehension of the site's element and later iterables (`_nested`): rewritten as a site of its own bound
    to a hidden name (its variables typed at the site's probe) and replaced in the site by that name. The name and
    its statements, which `_insert_before_use` puts at each pass of the outer loop."""
    kinds = out.kinds.setdefault(site.qname, {})
    s = site.stmt
    made: list[tuple[str, list[ast.stmt]]] = []
    for k, c in enumerate(_nested(site.comp)):
        spelled = types.get((id(site.comp), f"<ne{k}>"))
        if spelled is None:
            raise _Problem(s.lineno, f"`{ast.unparse(c)}`: the comprehension's type is not known")
        body = _nested_body(c)
        for v in _variables(body):                                      # type: ignore[arg-type]
            got = types.get((id(site.comp), f"<ne{k}.{v}>"))
            if got is None:
                raise _Problem(s.lineno, f"`{ast.unparse(c)}`: the type of `{v}` is not known")
            types[(id(body), v)] = got
        h = _fresh("h", taken, counter, site.qname)
        bind = _located(ast.Assign(targets=[ast.Name(id=h, ctx=ast.Store())], value=c), s)
        assert isinstance(bind, ast.Assign)
        kinds.setdefault(h, []).append((s.lineno, spelled))
        inner = Site(site.qname, bind, body, c if isinstance(c, ast.Call) else None)  # type: ignore[arg-type]
        made.append((h, inner))                 # type: ignore[arg-type]  (rewritten once the outer one is)
        held = ast.copy_location(ast.Name(id=h, ctx=ast.Load()), c)
        for parent in ast.walk(site.comp):
            for name, value in ast.iter_fields(parent):
                if value is c:
                    setattr(parent, name, held)
                elif isinstance(value, list) and any(x is c for x in value):
                    setattr(parent, name, [held if x is c else x for x in value])
    return made


def _insert_before_use(block: list[ast.stmt], h: str, stmts: list[ast.stmt], line: int) -> None:
    """Put `stmts` just before the innermost statement of `block` that reads `h` (the rewritten outer loop)."""
    def reads(n: ast.AST) -> bool:
        return any(isinstance(x, ast.Name) and x.id == h and isinstance(x.ctx, ast.Load) for x in ast.walk(n))

    def own_reads(s: ast.stmt) -> bool:
        """`s` reads `h` itself, not only in a statement of a block of its own."""
        parts = [v for f, v in ast.iter_fields(s) if f not in ("body", "orelse", "finalbody", "handlers")]
        return any(reads(p) for v in parts for p in (v if isinstance(v, list) else [v]) if isinstance(p, ast.AST))

    def visit(b: list[ast.stmt]) -> bool:
        for i, s in enumerate(b):
            if not reads(s):
                continue
            if own_reads(s):
                b[i:i] = list(stmts)
                return True
            for f in ("body", "orelse", "finalbody"):
                inner = getattr(s, f, None)
                if isinstance(inner, list) and visit(inner):
                    return True
        return False

    if not visit(block):
        raise _Problem(line, f"the comprehension held in `{h}` is not read by the loop made of its outer one")


def _fresh(base: str, taken: set[str], counter: dict[str, int], q: str) -> str:
    while True:
        counter[q] = counter.get(q, 0) + 1
        name = f"{base}__c{counter[q]}"
        if name not in taken:
            taken.add(name)
            return name


def _rewrite_site(site: Site, fn: ast.FunctionDef, kinds: dict[str, list[tuple[int, str]]],
                  types: dict[tuple[int, str], str], taken: set[str], counter: dict[str, int]) -> list[ast.stmt]:
    s, comp, line = site.stmt, site.comp, site.stmt.lineno
    for n in ast.walk(comp):
        if isinstance(n, ast.NamedExpr):
            raise _Problem(n.lineno, f"`{ast.unparse(n)}`: `:=` inside a comprehension binds a name of the "
                                     "enclosing function in CPython, which an AOT comprehension does not do yet")
        if n is not comp and isinstance(n, (*COMPS, ast.GeneratorExp, ast.Lambda)):
            raise _Problem(n.lineno, f"`{ast.unparse(n)}` inside the comprehension `{ast.unparse(comp)}`: a "
                                     "comprehension holds no comprehension, generator or lambda in an AOT program yet")
    call = site.call
    if _AOT and call is not None:
        _tuple_key(site, call, fn, kinds, types)
    key = _key_of(call)
    key_type = ""
    if key is not None:
        _check_key(key, line)
        key_type = _key_type(types.get((id(comp), KEY)), call, line)    # type: ignore[arg-type]
    if call is not None and isinstance(call.func, ast.Attribute):
        return _list_keyed_sort(site, fn, kinds, types, taken, counter, key, key_type)   # type: ignore[arg-type]
    if call is not None:
        if call.func.id == "sum":                                           # type: ignore[attr-defined]
            if len(call.args) + len(call.keywords) > 2 or any(k.arg != "start" for k in call.keywords) \
                    or (len(call.args) == 2 and call.keywords):
                raise _Problem(line, "sum() takes an iterable and a start in an AOT program")
            start = call.args[1] if len(call.args) == 2 else next((k.value for k in call.keywords), None)
            elt = comp.elt                                                  # type: ignore[union-attr]
            # (#671: the items' own type, by their probe, decides the extension mode's float sum)
            call.tp_float_items = isinstance(elt, ast.Name) \
                and _base_kind(types.get((id(comp), elt.id))) == "float"     # type: ignore[attr-defined]
            first = comp.generators[0].iter
            simple = lambda e: isinstance(e, (ast.Name, ast.Constant)) or (           # noqa: E731
                isinstance(e, ast.UnaryOp) and isinstance(e.operand, ast.Constant))
            if start is not None and not simple(start) and not simple(first):
                # the loop reads the start before the iterable, CPython the iterable first
                raise _Problem(line, f"`{ast.unparse(call)}`: CPython evaluates the iterable before the start; an AOT "
                                     "program takes a start that is a constant or a name unless the iterable is a name")
        elif call.func.id == "sorted":                                      # type: ignore[attr-defined]
            for k in call.keywords:
                if k.arg == "key":
                    continue
                if k.arg != "reverse":
                    raise _Problem(line, f"`{ast.unparse(call)}`: sorted() takes no keyword `{k.arg}`")
                if not (isinstance(k.value, ast.Name) or (isinstance(k.value, ast.Constant)
                                                          and isinstance(k.value.value, bool))):
                    raise _Problem(line, f"`{ast.unparse(call)}`: the reverse= of sorted() is a bool constant or a name "
                                         "in an AOT program (CPython evaluates it before it reads the iterable)")
        elif call.func.id in ("min", "max") and call.keywords:              # type: ignore[attr-defined]
            for k in call.keywords:
                if k.arg == "key":
                    continue
                if k.arg != "default":
                    raise _Problem(line, f"{call.func.id}() of an iterable takes no {k.arg}= in an AOT program yet")  # type: ignore[attr-defined]
                d = k.value.operand if isinstance(k.value, ast.UnaryOp) and isinstance(k.value.op, ast.USub) \
                    and isinstance(k.value.operand, ast.Constant) and type(k.value.operand.value) in (int, float) \
                    else k.value                                            # (a negative number is a constant too)
                if not (isinstance(d, ast.Name) or (isinstance(d, ast.Constant)
                                                    and type(d.value) in (int, float, str, bool))):
                    raise _Problem(line, f"`{ast.unparse(call)}`: the default= of {call.func.id}() is a constant or a "  # type: ignore[attr-defined]
                                         "name in an AOT program (the loop reads it before the iterable)")
        elif len(call.args) != 1 or call.keywords:
            raise _Problem(line, f"{call.func.id}() takes one argument")      # type: ignore[attr-defined]
    # the accumulator's type
    if isinstance(s, ast.AnnAssign):
        annotation = s.annotation
        base = s.target.id                                                  # type: ignore[union-attr]
    elif isinstance(s, ast.Assign):
        base = s.targets[0].id                                              # type: ignore[attr-defined]
        spelled = [k for ln, k in kinds.get(base, []) if ln == line]
        if not spelled:
            raise _Problem(line, f"no type is known for `{base}`, bound to a comprehension")
        if call is not None:
            annotation = _reduced_type(call, spelled[0], line)
            # (the target is bound to the result, of that type: Pyrefly spells an int sum `Literal[0] | int`)
            kinds[base] = [(ln, ast.unparse(annotation) if ln == line else k) for ln, k in kinds[base]]
        else:
            annotation = _annotation_of(spelled[0], line)
    else:
        if fn.returns is None:
            raise _Problem(line, "the function returning a comprehension has no return annotation")
        annotation, base = fn.returns, "result"
    if call is not None and not isinstance(s, ast.Assign):
        annotation = _reduced_type(call, ast.unparse(annotation), line)    # (an annotated target, a return)
    import copy
    annotation = copy.deepcopy(annotation)
    acc = _fresh(base, taken, counter, site.qname)

    # the variables: hidden locals typed at their probe
    mapping: dict[str, str] = {}
    clauses: list[tuple[ast.expr, ast.expr, list[ast.expr]]] = []
    for g in comp.generators:
        it = _renamed(g.iter, mapping)          # an iterable sees the variables of the clauses before it
        for n in ast.walk(g.target):
            if not isinstance(n, (ast.Name, ast.Tuple, ast.Store)):
                raise _Problem(line, f"the comprehension target `{ast.unparse(g.target)}` is not a name or a tuple of "
                                     "names")
            if isinstance(n, ast.Name) and n.id not in mapping:
                spelled = types.get((id(comp), n.id))
                if spelled is None:
                    raise _Problem(line, f"no type is known for the comprehension variable `{n.id}`")
                hidden = _fresh(n.id, taken, counter, site.qname)
                kinds[hidden] = [(line, spelled)]
                mapping[n.id] = hidden
        target = _renamed(g.target, mapping)
        clauses.append((target, it, [_renamed(c, mapping) for c in g.ifs]))  # type: ignore[misc]
    site.mapping.update(mapping)

    # the innermost statement: add the element
    accn = lambda ctx: ast.Name(id=acc, ctx=ctx)    # noqa: E731
    if call is not None:
        return _reduce(site, call, annotation, acc, clauses, mapping, kinds, taken, counter, key, key_type)
    if isinstance(comp, ast.DictComp):
        key, value = _renamed(comp.key, mapping), _renamed(comp.value, mapping)
        inner: list[ast.stmt] = []
        if not isinstance(key, (ast.Name, ast.Constant)):
            if not (isinstance(annotation, ast.Subscript) and isinstance(annotation.slice, ast.Tuple)
                    and len(annotation.slice.elts) == 2):
                raise _Problem(line, f"the dict comprehension is bound to `{ast.unparse(annotation)}`, not a "
                                     "dict[K, V]")
            ktmp = _fresh("key", taken, counter, site.qname)
            inner.append(ast.AnnAssign(target=ast.Name(id=ktmp, ctx=ast.Store()),
                                       annotation=copy.deepcopy(annotation.slice.elts[0]), value=key, simple=1))
            key = ast.Name(id=ktmp, ctx=ast.Load())
        inner.append(ast.Assign(targets=[ast.Subscript(value=accn(ast.Load()), slice=key, ctx=ast.Store())],
                                value=value))
        empty: ast.expr = ast.Dict(keys=[], values=[])
    else:
        method = "append" if isinstance(comp, ast.ListComp) else "add"
        inner = [ast.Expr(value=ast.Call(func=ast.Attribute(value=accn(ast.Load()), attr=method, ctx=ast.Load()),
                                         args=[_renamed(comp.elt, mapping)], keywords=[]))]
        empty = ast.List(elts=[], ctx=ast.Load()) if isinstance(comp, ast.ListComp) else \
            ast.Call(func=ast.Name(id="set", ctx=ast.Load()), args=[], keywords=[])

    # the loops, innermost first
    body = inner
    for target, it, ifs in reversed(clauses):
        for cond in reversed(ifs):
            body = [ast.If(test=cond, body=body, orelse=[])]
        body = [ast.For(target=target, iter=it, body=body, orelse=[])]

    init = ast.AnnAssign(target=accn(ast.Store()), annotation=annotation, value=empty, simple=1)
    if isinstance(s, ast.Return):
        final: ast.stmt = ast.Return(value=accn(ast.Load()))
    elif isinstance(s, ast.AnnAssign):
        final = ast.AnnAssign(target=s.target, annotation=s.annotation, value=accn(ast.Load()), simple=s.simple)
    else:
        final = ast.Assign(targets=s.targets, value=accn(ast.Load()))
    return [_located(x, s) for x in (init, *body, final)]               # type: ignore[misc]


def _reduced_type(call: ast.Call, spelled: str, line: int) -> ast.expr:
    """The type of the value of a sum() / any() / all() call (Pyrefly's `spelled`), as an annotation."""
    name = call.func.id                                                     # type: ignore[attr-defined]
    if name in ("any", "all"):
        return ast.Name(id="bool", ctx=ast.Load())
    if name == "sorted":
        if spelled in ("list[int]", "list[float]", "list[str]") \
                or (_key_of(call) is not None and spelled.startswith("list[") and spelled.endswith("]")):
            return _annotation_of(spelled, line)        # (with a key, the items are any the lowering lists)
        raise _Problem(line, f"`{ast.unparse(call)}` is a {spelled}: an AOT program sorts int, float or str items")
    if name in ("min", "max"):
        import re
        parts = {"int" if re.fullmatch(r"(typing\.)?Literal\[-?\d+\]", p.strip()) else p.strip()
                 for p in spelled.split("|")}
        if len(parts) == 1 and next(iter(parts)) in _ZERO:
            return ast.Name(id=next(iter(parts)), ctx=ast.Load())
        if len(parts) == 1 and _key_of(call) is not None and _zero_tuple(next(iter(parts))) is not None:
            return _annotation_of(next(iter(parts)), line)      # (with a key: a tuple of int, float, str or bool)
        cls = next(iter(parts)).rsplit(".", 1)[-1] if len(parts) == 1 else ""      # (Pyrefly spells it `module.C`)
        if cls in _CLASSES and _key_of(call) is not None and not any(k.arg == "default" for k in call.keywords):
            if _CLASSES[cls]:
                raise _Problem(line, f"`{ast.unparse(call)}`: a `{cls}` has a `__del__` to run (its own, or of an "
                                     f"instance it holds), and the loop {name}() means keeps the best item so far in a "
                                     "hidden name until the function returns, past the place CPython would run it: "
                                     "write the loop, with the best item in a name of your own")
            return ast.Name(id=cls, ctx=ast.Load())             # (#443: an instance of a program class, by its key)
        if any(k.arg == "default" for k in call.keywords):
            raise _Problem(line, f"`{ast.unparse(call)}` is a {spelled}: the default= of {name}() has the items' type "
                                 "in an AOT program (int, float, str or bool)")
        if _key_of(call) is not None:
            raise _Problem(line, f"`{ast.unparse(call)}` is a {spelled}: an AOT program compiles {name}() with a key of "
                                 "int, float, str or bool items, of tuples of them, or of instances of one of the "
                                 "program's classes")
        raise _Problem(line, f"`{ast.unparse(call)}` is a {spelled}: an AOT program compiles {name}() of int, float, "
                             "str or bool items")
    start = call.args[1] if len(call.args) == 2 else next((k.value for k in call.keywords if k.arg == "start"), None)
    import re
    # the union's parts, a literal int (the default start `Literal[0]`) as int
    parts = {"int" if re.fullmatch(r"(typing\.)?Literal\[-?\d+\]", p.strip()) else p.strip()
             for p in spelled.split("|")}
    if parts == {"int"}:
        return ast.Name(id="int", ctx=ast.Load())
    if "float" in parts and parts <= {"int", "float"}:
        if not _AOT and start is None and _float_items(call, line):
            # #671: the extension mode adds the floats from 0.0, as CPython's float path does after the int start 0,
            # and an empty iterable (the int 0) deopts: the interpreter redoes the call (see `_reduce`)
            call.tp_empty_deopt = True                                      # type: ignore[attr-defined]
            return ast.Name(id="float", ctx=ast.Load())
        if parts != {"float"} or not _float_constant(start):
            if not _AOT:
                raise _Problem(line, f"`{ast.unparse(call)}`: with the default int start, a sum is compiled when its "
                                     "items are a float name (`sum(xs)`, `sum(x for x in xs)`); give it a float start "
                                     "otherwise, `sum(..., 0.0)`")
            raise _Problem(line, f"`{ast.unparse(call)}`: a sum of floats with the int start 0 is the int 0 when it is "
                                 "empty, which a float cannot hold in an AOT program: give it a float constant start, "
                                 "`sum(xs, 0.0)`")
        return ast.Name(id="float", ctx=ast.Load())
    raise _Problem(line, f"`{ast.unparse(call)}` is a {spelled}: an AOT program compiles sum() of int, float or bool "
                         "items")


EMPTY_SUM = "__tp_empty_sum__"   # #671: the value of an empty float sum from the int start (a deopt)
_AOT = True     # the mode of the current rewrite() (#671: the extension mode deopts an empty float sum)


def _extension_wording(why: str) -> str:
    """#671: a reason written for the AOT mode, as the extension mode's user reads it (that mode compiles a function
    to a CPython extension; "AOT program" names the other mode)."""
    import re
    why = re.sub(r"\bthe AOT mode\b", "TypedPython", why)
    return re.sub(r"\b[Aa]n AOT program\b", "a compiled function", why)


def _base_kind(spelled: str | None) -> str | None:
    return None if spelled is None else spelled.strip().removeprefix("builtins.")


def _float_items(call: ast.Call, line: int) -> bool:
    """Whether the items of the sum() `call` are floats, as its comprehension variable's probe types them."""
    return getattr(call, "tp_float_items", False)


_ZERO = {"int": 0, "float": 0.0, "str": "", "bool": False}     # a placeholder of each type min() / max() hold


def _zero_tuple(spelled: str) -> ast.expr | None:
    """The placeholder of a `tuple[...]` of int, float, str and bool (a fixed shape), else None."""
    try:
        t = ast.parse(spelled, mode="eval").body
    except SyntaxError:
        return None
    if not (isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name) and t.value.id == "tuple"):
        return None
    elts = t.slice.elts if isinstance(t.slice, ast.Tuple) else [t.slice]
    if not elts or not all(isinstance(e, ast.Name) and e.id in _ZERO for e in elts):
        return None
    return ast.Tuple(elts=[ast.Constant(_ZERO[e.id]) for e in elts], ctx=ast.Load())    # type: ignore[union-attr]


def _is_dict_name(e: ast.expr, fn: ast.FunctionDef, kinds: dict[str, list[tuple[int, str]]]) -> bool:
    """`e` is a local or a parameter every binding of which is a dict (by its annotations and by Pyrefly)."""
    if not isinstance(e, ast.Name):
        return False
    a = fn.args
    spelled = [k for _, k in kinds.get(e.id, [])]
    spelled += [ast.unparse(p.annotation) for p in (*a.posonlyargs, *a.args, *a.kwonlyargs)
                if p.arg == e.id and p.annotation is not None]
    spelled += [ast.unparse(s.annotation) for s in _own_statements(fn)
                if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name) and s.target.id == e.id]
    return bool(spelled) and all(k.startswith("dict[") for k in spelled)


def _tuple_key(site: Site, call: ast.Call, fn: ast.FunctionDef, kinds: dict[str, list[tuple[int, str]]],
               types: dict[tuple[int, str], str]) -> None:
    """#695: `sorted(it)` of tuples without a key is the same sort with a key, which this gives `call`: the tuple's
    elements (int, str and bool: `_key_type` refuses the others), or of the items() of a dict the dict's key alone,
    since no two items have equal keys, so CPython's tuple comparison never reaches the values."""
    elt = getattr(site.comp, "elt", None)
    if not (_sorted_call(call) and _key_of(call) is None and isinstance(elt, ast.Name)):
        return
    spelled = types.get((id(site.comp), elt.id)) or ""
    if not (spelled.startswith("tuple[") and spelled.endswith("]")):
        return
    items = [e.strip() for e in rebinding._split_top_level(spelled[6:-1])]
    if not items or "..." in items:
        return
    at = lambda i: ast.Subscript(value=ast.Name(id="kv", ctx=ast.Load()), slice=ast.Constant(i), ctx=ast.Load())  # noqa: E731
    it = site.comp.generators[0].iter
    if len(site.comp.generators) == 1 and isinstance(it, ast.Call) and isinstance(it.func, ast.Attribute) \
            and it.func.attr == "items" and not it.args and not it.keywords \
            and items[0] in ("int", "str", "bool") and _is_dict_name(it.func.value, fn, kinds):
        body: ast.expr = at(0)
        types[(id(site.comp), KEY)] = items[0]
    else:
        body = ast.Tuple(elts=[at(i) for i in range(len(items))], ctx=ast.Load())
        types[(id(site.comp), KEY)] = spelled
    key = ast.Lambda(args=ast.arguments(posonlyargs=[], args=[ast.arg(arg="kv")], kwonlyargs=[], kw_defaults=[],
                                        defaults=[]), body=body)
    call.keywords = [*call.keywords, ast.keyword(arg="key", value=ast.fix_missing_locations(_located(key, site.stmt)))]
    call.tp_tuple_key = True                                                # type: ignore[attr-defined]


def _key_type(spelled: str | None, call: ast.Call, line: int) -> str:
    """The type of a key's value (int, float, str or bool; of a sort a tuple of int, str and bool), from its probe.
    (#443 S2: a bool key is a list[bool] of 0 and 1, ordered as CPython orders False and True.)"""
    import re
    name = call.func.attr if isinstance(call.func, ast.Attribute) else call.func.id      # type: ignore[attr-defined]
    if spelled is None:
        raise _Problem(line, f"`{ast.unparse(call)}`: no type is known for the value of its key")
    parts = {"int" if re.fullmatch(r"(typing\.)?Literal\[-?\d+\]", p.strip()) else rebinding._base(p.strip())
             for p in spelled.split("|")}
    allowed = (*_KEY_TYPES, "bool")
    tup = re.fullmatch(r"(?:builtins\.)?tuple\[(.*)\]", spelled.strip())
    if tup is not None and "|" not in spelled:
        elts = [rebinding._base(e.strip()) for e in tup.group(1).split(",")]
        if name in ("min", "max"):
            raise _Problem(line, f"`{ast.unparse(call)}`: min() / max() with a tuple key is not in the AOT mode yet")
        if not elts or "..." in elts or any(e not in ("int", "str", "bool") for e in elts):
            raise _Problem(line, f"`{ast.unparse(call)}`: its key gives a {spelled}; a tuple key of an AOT sort holds "
                                 "int, str and bool (a float element is refused: NaN breaks tuple comparison's equality step)")
        return f"tuple[{', '.join(elts)}]"
    if len(parts) != 1 or next(iter(parts)) not in allowed:
        raise _Problem(line, f"`{ast.unparse(call)}`: its key gives a {spelled}; an AOT program compares by an int, "
                             "float, str or bool key (a tuple key of int, str and bool is taken by sorted() and "
                             "list.sort())")
    return next(iter(parts))


_SCALARS = {"int", "float", "str", "bool", "bytes", "str | None", "None | str"}


def _keyed_tail(listname: str, key: ast.expr, key_type: str, reverse: ast.expr, item: str, line: int,
                kinds: dict[str, list[tuple[int, str]]], taken: set[str], counter: dict[str, int],
                q: str) -> list[ast.stmt]:
    """The keyed sort of the list `listname`, as list_sort_impl does it: `reverse` evaluated first, then the keys,
    one per item, left to right, into a hidden list, then the sort of the (key, position) pairs moving the items."""
    out: list[ast.stmt] = []
    rev = reverse
    if not isinstance(reverse, ast.Constant):
        r = _fresh("reverse", taken, counter, q)
        out.append(ast.AnnAssign(target=ast.Name(id=r, ctx=ast.Store()), annotation=ast.Name(id="bool", ctx=ast.Load()),
                                 value=reverse, simple=1))
        rev = ast.Name(id=r, ctx=ast.Load())
    keys = _fresh("keys", taken, counter, q)
    kv = _fresh("kv", taken, counter, q)
    kinds[kv] = [(line, item)]
    out.append(ast.AnnAssign(target=ast.Name(id=keys, ctx=ast.Store()), annotation=_annotation_of(f"list[{key_type}]", line),
                             value=ast.List(elts=[], ctx=ast.Load()), simple=1))
    append = ast.Expr(value=ast.Call(func=ast.Attribute(value=ast.Name(id=keys, ctx=ast.Load()), attr="append",
                                                        ctx=ast.Load()), args=[_applied(key, kv)], keywords=[]))
    out.append(ast.For(target=ast.Name(id=kv, ctx=ast.Store()), iter=ast.Name(id=listname, ctx=ast.Load()),
                       body=[append], orelse=[]))
    out.append(ast.Expr(value=ast.Call(func=ast.Name(id=KEYSORT, ctx=ast.Load()),
                                       args=[ast.Name(id=keys, ctx=ast.Load()), rev,
                                             ast.Name(id=listname, ctx=ast.Load())], keywords=[])))
    return out


def _list_keyed_sort(site: Site, fn: ast.FunctionDef, kinds: dict[str, list[tuple[int, str]]],
                     types: dict[tuple[int, str], str], taken: set[str], counter: dict[str, int], key: ast.expr,
                     key_type: str) -> list[ast.stmt]:
    """`xs.sort(key=k, reverse=r)`. While CPython computes the keys the list is empty (list_sort_impl sets its size
    to 0), so a key that reaches `xs` sees `[]`: the keys here are computed with `xs` as it is, which is the same only
    when the key cannot reach the list: the items are int, float, str, bool, bytes or tuples of them, and every name
    the key reads that the function binds holds one of those."""
    s, call, line = site.stmt, site.call, site.stmt.lineno
    assert call is not None and isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name)
    name = call.func.value.id
    if call.args:
        raise _Problem(line, f"`{ast.unparse(call)}`: list.sort() takes no positional argument")
    for k in call.keywords:
        if k.arg not in ("key", "reverse"):
            raise _Problem(line, f"`{ast.unparse(call)}`: list.sort() takes no keyword `{k.arg}`")
    item = types.get((id(site.comp), site.comp.elt.id))                    # type: ignore[union-attr]
    if item is None:
        raise _Problem(line, f"`{ast.unparse(call)}`: no type is known for the items of `{name}`")
    empty = ("CPython shows the key an empty list while it computes the keys; sort a copy with sorted() instead")
    if item not in _SCALARS and _zero_tuple(item) is None:
        raise _Problem(line, f"`{ast.unparse(call)}`: the items of `{name}` are {item}, which may reach `{name}`, and "
                             + empty)
    bound = {a.arg for a in ast.walk(fn) if isinstance(a, ast.arg)} | \
        {n.id for n in ast.walk(fn) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
    if isinstance(key, ast.Lambda):
        param = key.args.args[0].arg
        called = {id(c.func) for c in ast.walk(key.body) if isinstance(c, ast.Call)}
        annotated = {a.arg: ast.unparse(a.annotation) for a in fn.args.args if a.annotation is not None}
        annotated.update({t.target.id: ast.unparse(t.annotation) for t in ast.walk(fn)
                          if isinstance(t, ast.AnnAssign) and isinstance(t.target, ast.Name)})
        for n in ast.walk(key.body):
            if not isinstance(n, ast.Name) or n.id == param or id(n) in called or n.id not in bound:
                continue
            spelled = {annotated[n.id]} if n.id in annotated else {k for _, k in kinds.get(n.id, [])}
            if not spelled or not all(t in _SCALARS for t in spelled):
                raise _Problem(line, f"`{ast.unparse(call)}`: its key reads `{n.id}`, which may be `{name}`, and "
                                     + empty)
    reverse = next((k.value for k in call.keywords if k.arg == "reverse"), ast.Constant(False))
    out = _keyed_tail(name, key, key_type, reverse, item, line, kinds, taken, counter, site.qname)
    return [_located(x, s) for x in out]                                    # type: ignore[misc]


def _reduce(site: Site, call: ast.Call, annotation: ast.expr, acc: str,
            clauses: list[tuple[ast.expr, ast.expr, list[ast.expr]]], mapping: dict[str, str],
            kinds: dict[str, list[tuple[int, str]]], taken: set[str], counter: dict[str, int],
            key: ast.expr | None = None, key_type: str = "") -> list[ast.stmt]:
    """The statements of a sum() / any() / all() site (see the module docstring)."""
    import copy
    s, line, name = site.stmt, site.stmt.lineno, call.func.id              # type: ignore[attr-defined]
    item = _renamed(site.comp.elt, mapping)                                 # type: ignore[union-attr]
    load = lambda n: ast.Name(id=n, ctx=ast.Load())         # noqa: E731
    store = lambda n: ast.Name(id=n, ctx=ast.Store())       # noqa: E731
    assign = lambda n, v: ast.Assign(targets=[store(n)], value=v)   # noqa: E731
    head: list[ast.stmt] = []
    tail: list[ast.stmt] = []
    stop: ast.expr | None = None
    if name == "sorted":
        reverse = next((k.value for k in call.keywords if k.arg == "reverse"), ast.Constant(False))
        head = [ast.AnnAssign(target=store(acc), annotation=annotation, value=ast.List(elts=[], ctx=ast.Load()),
                              simple=1)]
        inner = [ast.Expr(value=ast.Call(func=ast.Attribute(value=load(acc), attr="append", ctx=ast.Load()),
                                         args=[item], keywords=[]))]
        tail = [ast.Expr(value=ast.Call(func=ast.Attribute(value=load(acc), attr="sort", ctx=ast.Load()), args=[],
                                        keywords=[ast.keyword(arg="reverse", value=copy.deepcopy(reverse))]))]
        if key is not None:
            # the list built, then its keys, then the sort of the pairs (sorted() is list(it).sort(key=k))
            if isinstance(site.comp.elt, ast.Name) and site.comp.elt.id in mapping:
                spelled = [k for ln, k in kinds.get(mapping[site.comp.elt.id], []) if ln == line]
            else:                                   # a generator's element: the item type of the list it builds
                spelled = [ast.unparse(annotation.slice)] if isinstance(annotation, ast.Subscript) else []
            if not spelled:
                raise _Problem(line, f"`{ast.unparse(call)}`: no type is known for its items")
            tail = _keyed_tail(acc, key, key_type, copy.deepcopy(reverse), spelled[0], line, kinds, taken, counter,
                               site.qname)
    elif name in ("min", "max"):
        seen = _fresh("seen", taken, counter, site.qname)
        default = next((k.value for k in call.keywords if k.arg == "default"), None)
        # #443: an instance of a program class has no placeholder to start from, so the best one so far is held as
        # `C | None`, None until the first item (only with a key, and with no default=: _reduced_type)
        instance = isinstance(annotation, ast.Name) and annotation.id not in _ZERO
        unseen: ast.expr = ast.UnaryOp(op=ast.Not(), operand=load(seen))
        if instance:
            assert key is not None and default is None
            unseen = ast.Compare(left=load(acc), ops=[ast.Is()], comparators=[ast.Constant(None)])
            head = [ast.AnnAssign(target=store(acc), simple=1, value=ast.Constant(None),
                                  annotation=ast.BinOp(left=annotation, op=ast.BitOr(), right=ast.Constant(None)))]
        else:
            placeholder = ast.Constant(_ZERO[annotation.id]) if isinstance(annotation, ast.Name) else \
                _zero_tuple(ast.unparse(annotation))
            assert placeholder is not None
            head = [ast.AnnAssign(target=store(seen), annotation=ast.Name(id="bool", ctx=ast.Load()),
                                  value=ast.Constant(False), simple=1),
                    ast.AnnAssign(target=store(acc), annotation=annotation,
                                  value=copy.deepcopy(default) if default is not None else placeholder,
                                  simple=1)]
        op = ast.Lt() if name == "min" else ast.Gt()
        if key is None:
            better = ast.Compare(left=item, ops=[op], comparators=[load(acc)])
            inner = [ast.If(test=ast.UnaryOp(op=ast.Not(), operand=load(seen)),
                            body=[assign(acc, copy.deepcopy(item)), assign(seen, ast.Constant(True))],
                            orelse=[ast.If(test=better, body=[assign(acc, copy.deepcopy(item))], orelse=[])])]
        else:
            # min_max: the key of each item as it is read; the item kept with its key, replaced by a strictly
            # smaller (larger) key
            best, kv = _fresh("best", taken, counter, site.qname), _fresh("kv", taken, counter, site.qname)
            kinds[kv] = [(line, key_type)]
            head.append(ast.AnnAssign(target=store(best), annotation=ast.Name(id=key_type, ctx=ast.Load()),
                                      value=ast.Constant(_ZERO[key_type]), simple=1))
            first_stmts: list[ast.stmt] = []
            if isinstance(item, ast.Name):
                held = item.id
            else:                                   # a generator's element, computed once per item
                held = _fresh("item", taken, counter, site.qname)
                kinds[held] = [(line, ast.unparse(annotation))]
                first_stmts = [assign(held, item)]
                item = load(held)
            better = ast.Compare(left=load(kv), ops=[op], comparators=[load(best)])
            keep = [assign(acc, copy.deepcopy(item)), assign(best, load(kv))]
            mark = [] if instance else [assign(seen, ast.Constant(True))]
            inner = [*first_stmts, assign(kv, _applied(key, held)),
                     ast.If(test=copy.deepcopy(unseen), body=[*copy.deepcopy(keep), *mark],
                            orelse=[ast.If(test=better, body=keep, orelse=[])])]
        empty = ast.Raise(exc=None, cause=None)
        empty.tp_builtin_raise = ("ValueError", f"{name}() iterable argument is empty")     # type: ignore[attr-defined]
        tail = [] if default is not None else [ast.If(test=copy.deepcopy(unseen), body=[empty], orelse=[])]
    elif name in ("any", "all"):
        found = name == "any"
        head = [ast.AnnAssign(target=store(acc), annotation=annotation, value=ast.Constant(not found), simple=1)]
        test = item if found else ast.UnaryOp(op=ast.Not(), operand=item)
        inner: list[ast.stmt] = [ast.If(test=test, body=[assign(acc, ast.Constant(found)), ast.Break()], orelse=[])]
        stop = load(acc) if found else ast.UnaryOp(op=ast.Not(), operand=load(acc))
    else:
        start = call.args[1] if len(call.args) == 2 else next((k.value for k in call.keywords if k.arg == "start"),
                                                               None)
        if isinstance(annotation, ast.Name) and annotation.id == "float":
            # CPython's compensated sum: hi the running sum, lo the lost low-order bits (cs_add, cs_to_double)
            lo, t, x = (_fresh(b, taken, counter, site.qname) for b in ("lo", "t", "x"))
            for n in (t, x):
                kinds[n] = [(line, "float")]
            empty_deopt = getattr(call, "tp_empty_deopt", False)
            head = [ast.AnnAssign(target=store(acc), annotation=annotation,
                                  value=ast.Constant(0.0) if empty_deopt else copy.deepcopy(start), simple=1),
                    ast.AnnAssign(target=store(lo), annotation=ast.Name(id="float", ctx=ast.Load()),
                                  value=ast.Constant(0.0), simple=1)]
            def absolute(e: ast.expr) -> ast.Call:
                c = ast.Call(func=load("abs"), args=[e], keywords=[])
                c.tp_fabs = True        # type: ignore[attr-defined]  (#659: only compared, see frontend.py)
                return c
            plus = lambda a, b: ast.BinOp(left=a, op=ast.Add(), right=b)              # noqa: E731
            minus = lambda a, b: ast.BinOp(left=a, op=ast.Sub(), right=b)             # noqa: E731
            v = site.comp.elt.id if isinstance(site.comp.elt, ast.Name) else None   # type: ignore[union-attr]
            spelled = [k for ln, k in kinds.get(mapping[v], []) if ln == line] if v in mapping else []
            # (an int item is converted as PyLong_AsDouble converts it; a float item is taken as it is)
            converted = item if spelled == ["float"] else ast.Call(func=load("float"), args=[item], keywords=[])
            inner = [assign(x, converted),
                     assign(t, plus(load(acc), load(x))),
                     ast.If(test=ast.Compare(left=absolute(load(acc)), ops=[ast.GtE()],
                                             comparators=[absolute(load(x))]),
                            body=[assign(lo, plus(load(lo), plus(minus(load(acc), load(t)), load(x))))],
                            orelse=[assign(lo, plus(load(lo), plus(minus(load(x), load(t)), load(acc))))]),
                     assign(acc, load(t))]
            finite = ast.Compare(left=minus(load(lo), load(lo)), ops=[ast.Eq()], comparators=[ast.Constant(0.0)])
            nonzero = ast.Compare(left=load(lo), ops=[ast.NotEq()], comparators=[ast.Constant(0.0)])
            tail = [ast.If(test=ast.BoolOp(op=ast.And(), values=[nonzero, finite]),
                           body=[assign(acc, plus(load(acc), load(lo)))], orelse=[])]
            if empty_deopt:
                # #671: CPython's sum of floats from the int start 0: the float path from 0.0 once an item is seen
                # (the same compensated sum), the int 0 itself when none is. The extension mode cannot hold that
                # int where the float is, so an empty iterable deopts (EMPTY_SUM, lowered in frontend.py) and the
                # interpreter redoes the call: `sum([])` is 0, `sum([]) / 0` raises its ZeroDivisionError
                seen = _fresh("seen", taken, counter, site.qname)
                kinds[seen] = [(line, "bool")]
                head.append(ast.AnnAssign(target=store(seen), annotation=ast.Name(id="bool", ctx=ast.Load()),
                                          value=ast.Constant(False), simple=1))
                inner = [assign(seen, ast.Constant(True)), *inner]
                marker = ast.Call(func=load(EMPTY_SUM), args=[], keywords=[])
                tail.append(ast.If(test=ast.UnaryOp(op=ast.Not(), operand=load(seen)),
                                   body=[assign(acc, marker)], orelse=[]))
        else:
            head = [ast.AnnAssign(target=store(acc), annotation=annotation,
                                  value=copy.deepcopy(start) if start is not None else ast.Constant(0), simple=1)]
            inner = [assign(acc, ast.BinOp(left=load(acc), op=ast.Add(), right=item))]
    body = inner
    for k, (target, it, ifs) in enumerate(reversed(clauses)):
        if k > 0 and stop is not None:
            body = body + [ast.If(test=copy.deepcopy(stop), body=[ast.Break()], orelse=[])]
        for cond in reversed(ifs):
            body = [ast.If(test=cond, body=body, orelse=[])]
        body = [ast.For(target=target, iter=it, body=body, orelse=[])]
    if name == "sorted" and len(clauses) == 1 and not clauses[0][2] and isinstance(item, ast.Name) \
            and isinstance(clauses[0][0], ast.Name) and item.id == clauses[0][0].id \
            and (key is None or getattr(call, "tp_tuple_key", False)):
        # (#695: the list of the items themselves, sorted by all of each: of a set, whose items all differ, the
        # result does not depend on the order the loop visits them in)
        body[0].tp_sorted_after = True                                      # type: ignore[attr-defined]
    if isinstance(s, ast.Return):
        final: ast.stmt = ast.Return(value=load(acc))
    elif isinstance(s, ast.AnnAssign):
        final = ast.AnnAssign(target=s.target, annotation=s.annotation, value=load(acc), simple=s.simple)
    else:
        final = ast.Assign(targets=s.targets, value=load(acc))
    return [_located(x, s) for x in (*head, *body, *tail, final)]          # type: ignore[misc]


def _replace(fn: ast.FunctionDef, old: ast.stmt, new: list[ast.stmt]) -> None:
    """Replace the statement `old` of `fn` (in any block of its own) by `new`."""
    stack: list[ast.AST] = [fn]
    while stack:
        node = stack.pop()
        for name in ("body", "orelse", "finalbody"):
            block = getattr(node, name, None)
            if isinstance(block, list) and old in block:
                i = block.index(old)
                block[i:i + 1] = new
                return
            if isinstance(block, list):
                stack += [b for b in block if not isinstance(b, (ast.FunctionDef, ast.ClassDef, ast.AsyncFunctionDef))]
        for h in getattr(node, "handlers", []):
            stack.append(h)
        for c in getattr(node, "cases", []):
            stack.append(c)
    raise AssertionError("the statement is not in its function")
