"""AOT mode, tier S2c: `enumerate()` and `zip()` as the iterable of a loop (design 4.3.2, S2c). Agent proposal, not
owner-confirmed.

A `for` statement (one the comprehension rewrite made included) over `enumerate(...)` or `zip(...)` is rewritten, on
the AST the lowering reads, into the loop it means (and so is one over `reversed(...)`, below):

    for i, x in enumerate(it, 1):        n__e1: int = 1
        body                             for x in it:
                                             i = n__e1
                                             n__e1 = n__e1 + 1
                                             body

    for a, b in zip(xs, ys):             k__z1: int = 0
        body                             while k__z1 < len(xs) and k__z1 < len(ys):
                                             a = xs[k__z1]
                                             b = ys[k__z1]
                                             k__z1 = k__z1 + 1
                                             body

* enumerate: the iterable is any iterable a `for` loop takes; the counter is advanced before the body, so a
  `continue` counts; `i` is bound each step, so after the loop it holds the last count (and keeps its old value when
  the loop does not run), as in CPython. The start is an int constant (aot/program.py checks it), so evaluating it
  before the iterable is not observable.
* zip: each operand is a list or a str (the lowering refuses a dict or a set at the subscripts this pass marks,
  `tp_zip`). An operand that is an expression, or a name the loop rebinds, is first held in a hidden local `h__...`,
  bound before the loop, left to right, as CPython evaluates zip()'s arguments and keeps the objects (`_hold`); its type
  is the one Pyrefly gives the expression (by its span; in a comprehension through the comprehension's probe). An
  operand that holds a comprehension is refused (it would be held after the comprehension pass ran). The length is read at every step, the
  operands left to right: a list iterator reads its list's length at every `next`, and zip stops at the first operand
  that is exhausted, so a list that grows or shrinks in the loop is seen doing so as CPython sees it. The elements are
  read in the order zip reads them.

    for x in reversed(xs):               k__r1: int = len(xs) - 1
        body                             while k__r1 >= 0 and k__r1 < len(xs):
                                             x = xs[k__r1]
                                             k__r1 = k__r1 - 1
                                             body

* reversed: the operand is a list or a str (held as zip's are when it is not a name the loop leaves alone), read by index
  from its end; the index is checked against the length at every step, as CPython's reversed list iterator checks
  it, so a list that shrinks in the loop ends it early and one that grows is not seen growing.

Types: the hidden counter is an annotated int, and so is enumerate's count. zip's and reversed's names are assignments
now, typed as the elements of the operands: the type Pyrefly gives each operand's load in the `for` header (`sites` names them;
the probes insert nothing before a `for` header on its line), `list[T]` giving T and `str` giving str. In a loop the
comprehension rewrite made, the names are the comprehension's hidden variables, already typed at its probe.
"""
from __future__ import annotations

import ast
import copy

from typedpython import comprehensions

Kinds = comprehensions.Kinds


def _indexed(f: ast.For) -> ast.Call | None:
    """The zip() or reversed() call `f` reads by index: its iterable, or the iterable of its enumerate()."""
    it = f.iter
    if _counted(f) == "enumerate" and it.args:                              # type: ignore[attr-defined]
        it = it.args[0]                                                     # type: ignore[attr-defined]
    if isinstance(it, ast.Call) and isinstance(it.func, ast.Name) and it.func.id in ("zip", "reversed"):
        return it
    return None


def sites(functions: list[tuple[str, ast.FunctionDef]]) -> list[ast.expr]:
    """The operands of the zip() and reversed() loops of the functions (but a str constant), whose types `rewrite`
    needs (at their load in the `for` header; an expression by its whole span); of an operand that is a list
    comprehension, also the first load of each of its variables (`hold_comprehensions`)."""
    out: list[ast.expr] = []
    for _, fn in functions:
        for f in ast.walk(fn):
            if isinstance(f, ast.For) and (c := _indexed(f)) is not None:
                for a in c.args:
                    if isinstance(a, ast.Constant) and isinstance(a.value, str):
                        continue
                    out.append(a)
                    if isinstance(a, ast.ListComp):
                        out += [ld for ld in _first_loads(a).values()]
            elif isinstance(f, ast.For) and _sliced(f.iter):
                out.append(f.iter.value)        # (`hold_slices`: a slice of a list[T] is a list[T])  # type: ignore[attr-defined]
    return out


def row_loops(functions: list[tuple[str, ast.FunctionDef]], kinds: Kinds) -> dict[str, str]:
    """Tier S2c: `for row in m` of a list[list[int]] name (a parameter or a local so annotated, or a local Pyrefly types
    so):
    the loop CPython's list iterator makes, reading the length at every step,

        k__w1: int = 0
        while k__w1 < len(m):
            row = m[k__w1]
            k__w1 = k__w1 + 1
            body

    `row` typed list[int] (the row itself, shared). The problems (IR function name -> "line N: ...")."""
    problems: dict[str, str] = {}
    for q, fn in functions:
        mine = kinds.get(q, {})
        nested: dict[str, str] = {}             # name -> the type of its rows
        for a in fn.args.args:
            if a.annotation is not None and (row := _row_of_spelling(ast.unparse(a.annotation))) is not None:
                nested[a.arg] = row
        for n, v in mine.items():
            rows = {_row_of_spelling(k) for _, k in v}
            if v and len(rows) == 1 and None not in rows:
                nested[n] = rows.pop()                                  # type: ignore[assignment]
        # #443 T1c: a local so annotated (`rows: list[list[int]] = []`; Pyrefly's kinds leave annotated names out)
        for st in ast.walk(fn):
            if isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name) \
                    and (row := _row_of_spelling(ast.unparse(st.annotation))) is not None \
                    and nested.setdefault(st.target.id, row) != row:
                nested.pop(st.target.id)        # (two spellings: left to the lowering, which refuses it)
        if not nested:
            continue
        taken = comprehensions._names(fn)
        k = 0
        for f in [f for f in ast.walk(fn) if isinstance(f, ast.For) and isinstance(f.iter, ast.Name)
                  and f.iter.id in nested]:
            if not isinstance(f.target, ast.Name) or f.orelse:
                problems.setdefault(q, f"line {f.lineno}: a loop over the list[list[int]] `{f.iter.id}` binds one name "
                                       "and has no else in an AOT program")
                continue
            while True:
                k += 1
                c = f"k__w{k}"
                if c not in taken:
                    taken.add(c)
                    break
            m = f.iter.id
            init = ast.AnnAssign(target=_name(c, ast.Store()), annotation=_name("int", ast.Load()),
                                 value=ast.Constant(0), simple=1)
            test = ast.Compare(left=_name(c, ast.Load()), ops=[ast.Lt()], comparators=[_len(_name(m, ast.Load()))])
            read = ast.Assign(targets=[_name(f.target.id, ast.Store())],
                              value=ast.Subscript(value=_name(m, ast.Load()), slice=_name(c, ast.Load()),
                                                  ctx=ast.Load()))
            loop = ast.While(test=test, body=[read, _add_one(c)] + f.body, orelse=[])
            comprehensions._replace(fn, f, [comprehensions._located(x, f) for x in (init, loop)])  # type: ignore[misc]
            entry = kinds.setdefault(q, {})
            entry[c] = [(f.lineno, "int")]
            if not any(ln == f.lineno for ln, _ in entry.get(f.target.id, [])):
                entry.setdefault(f.target.id, []).append((f.lineno, nested[m]))
    return problems


def _row_of_spelling(spelled: str) -> str | None:
    """`list[list[T]]` (T int, float or str) -> `list[T]`, the type of its rows; None for anything else."""
    s = spelled.replace(" ", "")
    for t in ("int", "float", "str"):
        if s == f"list[list[{t}]]":
            return f"list[{t}]"
    for o in ("str|None", "None|str", "Optional[str]", "typing.Optional[str]"):    # #443: rows of `str | None`
        if s == f"list[list[{o}]]":
            return "list[str | None]"
    return None


def _sliced(e: ast.expr) -> bool:
    return isinstance(e, ast.Subscript) and isinstance(e.slice, ast.Slice) and isinstance(e.value, ast.Name)


def hold_slices(functions: list[tuple[str, ast.FunctionDef]], kinds: Kinds, types: dict[int, str]) -> None:
    """`for v in xs[i:j:k]` of a list name: the slice bound to a hidden name just before the loop (CPython makes the
    new list before the loop starts), of the type Pyrefly gives the list (Pyrefly records no type for the slice in a
    `for` header; a slice of a list[T] is a list[T]). A slice of anything else (a
    str, a range) is left as it is."""
    for q, fn in functions:
        taken = comprehensions._names(fn)
        k = 0
        for f in [f for f in ast.walk(fn) if isinstance(f, ast.For) and _sliced(f.iter)]:
            spelled = types.get(id(f.iter.value))                  # type: ignore[attr-defined]
            if spelled is None or not spelled.startswith("list["):
                continue
            while True:
                k += 1
                h = f"h__l{k}"
                if h not in taken:
                    taken.add(h)
                    break
            bind = comprehensions._located(ast.Assign(targets=[_name(h, ast.Store())], value=f.iter), f)
            f.iter = ast.copy_location(_name(h, ast.Load()), f.iter)
            comprehensions._replace(fn, f, [bind, f])           # type: ignore[list-item]
            kinds.setdefault(q, {}).setdefault(h, []).append((f.lineno, spelled))


def _first_loads(comp: ast.ListComp) -> dict[str, ast.Name]:
    """Each variable of `comp` -> its first load (in source order) inside the comprehension."""
    names = comprehensions._variables(comp)
    loads = sorted((n for n in ast.walk(comp) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)
                    and n.id in names), key=lambda n: (n.lineno, n.col_offset))
    found: dict[str, ast.Name] = {}
    for n in loads:
        found.setdefault(n.id, n)
    return found


def hold_comprehensions(functions: list[tuple[str, ast.FunctionDef]], kinds: Kinds, types: dict[int, str],
                        comp_types: dict[tuple[int, str], str]) -> list[comprehensions.Site]:
    """A list comprehension that is an operand of a zip() / reversed() loop: bound to a hidden name just before the
    loop (CPython evaluates the call's arguments before the loop), which the comprehension pass then rewrites as any
    comprehension bound to a name. The name has the type Pyrefly gives the comprehension (by its span), and each
    variable the type of its first load in it (the `for` header is not probed). The new sites; an operand whose types
    are not all known is left as it is, for `_hold` to refuse."""
    out: list[comprehensions.Site] = []
    for q, fn in functions:
        taken = comprehensions._names(fn)
        k = 0
        for f in [f for f in ast.walk(fn) if isinstance(f, ast.For)]:
            c = _indexed(f)
            if c is None:
                continue
            for i, a in enumerate(c.args):
                if not isinstance(a, ast.ListComp) or id(a) not in types:
                    continue
                loads = _first_loads(a)
                names = comprehensions._variables(a)
                if any(n not in loads or id(loads[n]) not in types for n in names):
                    continue
                while True:
                    k += 1
                    h = f"h__q{k}"
                    if h not in taken:
                        taken.add(h)
                        break
                bind = comprehensions._located(ast.Assign(targets=[_name(h, ast.Store())], value=a), f)
                held = ast.copy_location(_name(h, ast.Load()), a)
                types[id(held)] = types[id(a)]
                c.args[i] = held
                comprehensions._replace(fn, f, [bind, f])           # type: ignore[list-item]
                kinds.setdefault(q, {}).setdefault(h, []).append((f.lineno, types[id(a)]))
                for n in names:
                    comp_types[(id(a), n)] = types[id(loads[n])]
                out.append(comprehensions.Site(q, bind, a))
    return out


def _element(spelled: str | None, operand: ast.expr) -> str | None:
    """The type of an element of the operand `operand` of zip() or reversed() typed `spelled`."""
    if isinstance(operand, ast.Constant) and isinstance(operand.value, str):
        return "str"
    if spelled is None:
        return None
    if spelled == "str":
        return "str"
    if spelled.startswith("list[") and spelled.endswith("]"):
        return spelled[5:-1]
    if spelled == "range":
        return "int"                    # (ranges.py reads its item at the loop's position: start + position * step)
    return None


def _counted(f: ast.For) -> str | None:
    it = f.iter
    if isinstance(it, ast.Call) and isinstance(it.func, ast.Name) and it.func.id in ("enumerate", "zip", "reversed") \
            and not it.keywords and not f.orelse:
        return it.func.id
    return None


def _start(e: ast.expr) -> int:
    sign = 1
    if isinstance(e, ast.UnaryOp):
        sign = -1 if isinstance(e.op, ast.USub) else 1
        e = e.operand
    assert isinstance(e, ast.Constant) and type(e.value) is int
    return sign * e.value


def _operand(a: ast.expr) -> bool:
    return isinstance(a, ast.Name) or (isinstance(a, ast.Constant) and isinstance(a.value, str))


def _name(n: str, ctx: ast.expr_context) -> ast.Name:
    return ast.Name(id=n, ctx=ctx)


def _add_one(n: str, op: ast.operator | None = None) -> ast.stmt:
    return ast.Assign(targets=[_name(n, ast.Store())],
                      value=ast.BinOp(left=_name(n, ast.Load()), op=op or ast.Add(), right=ast.Constant(1)))


def _len(a: ast.expr) -> ast.expr:
    return ast.Call(func=_name("len", ast.Load()), args=[copy.deepcopy(a)], keywords=[])


def _read(t: ast.expr, a: ast.expr, index: str) -> ast.stmt:
    sub = ast.Subscript(value=copy.deepcopy(a), slice=_name(index, ast.Load()), ctx=ast.Load())
    sub.tp_indexed = True                                # type: ignore[attr-defined]  (see the module docstring)
    return ast.Assign(targets=[t], value=sub)


def _rewrite(f: ast.For, kind: str, fresh: str) -> list[ast.stmt] | None:
    it = f.iter
    assert isinstance(it, ast.Call)
    if kind == "enumerate":
        if not (1 <= len(it.args) <= 2 and isinstance(f.target, ast.Tuple) and len(f.target.elts) == 2
                and isinstance(f.target.elts[0], ast.Name)):
            return None                                  # (aot/program.py reports it)
        start = _start(it.args[1]) if len(it.args) == 2 else 0
        init = ast.AnnAssign(target=_name(fresh, ast.Store()), annotation=_name("int", ast.Load()),
                             value=ast.Constant(start), simple=1)
        step = [ast.Assign(targets=[f.target.elts[0]], value=_name(fresh, ast.Load())), _add_one(fresh)]
        loop = ast.For(target=f.target.elts[1], iter=it.args[0], body=step + f.body, orelse=[], type_comment=None)
        return [comprehensions._located(x, f) for x in (init, loop)]       # type: ignore[misc]
    if kind == "reversed":
        if not (len(it.args) == 1 and _operand(it.args[0]) and isinstance(f.target, ast.Name)):
            return None
        a = it.args[0]
        init = ast.AnnAssign(target=_name(fresh, ast.Store()), annotation=_name("int", ast.Load()),
                             value=ast.BinOp(left=_len(a), op=ast.Sub(), right=ast.Constant(1)), simple=1)
        test = ast.BoolOp(op=ast.And(), values=[
            ast.Compare(left=_name(fresh, ast.Load()), ops=[ast.GtE()], comparators=[ast.Constant(0)]),
            ast.Compare(left=_name(fresh, ast.Load()), ops=[ast.Lt()], comparators=[_len(a)])])
        loop = ast.While(test=test, body=[_read(f.target, a, fresh), _add_one(fresh, ast.Sub())] + f.body, orelse=[])
        return [comprehensions._located(x, f) for x in (init, loop)]       # type: ignore[misc]
    operands = it.args
    if not (operands and all(_operand(a) for a in operands) and isinstance(f.target, ast.Tuple)
            and len(f.target.elts) == len(operands) and all(isinstance(e, ast.Name) for e in f.target.elts)):
        return None
    init = ast.AnnAssign(target=_name(fresh, ast.Store()), annotation=_name("int", ast.Load()),
                         value=ast.Constant(0), simple=1)
    tests = [ast.Compare(left=_name(fresh, ast.Load()), ops=[ast.Lt()], comparators=[_len(a)]) for a in operands]
    test: ast.expr = tests[0] if len(tests) == 1 else ast.BoolOp(op=ast.And(), values=tests)
    reads = [_read(t, a, fresh) for t, a in zip(f.target.elts, operands)]
    loop = ast.While(test=test, body=reads + [_add_one(fresh)] + f.body, orelse=[])
    return [comprehensions._located(x, f) for x in (init, loop)]           # type: ignore[misc]


def rewrite(functions: list[tuple[str, ast.FunctionDef]], kinds: Kinds,
            types: dict[int, str]) -> tuple[Kinds, dict[str, str]]:
    """Rewrite every such loop of the functions in place (see the module docstring): the kinds with the hidden counters
    and the loops' names added, and the problems (IR function name -> "line N: ..."). `types`: id of an operand of
    `sites` -> the type Pyrefly gives its load."""
    out = {q: {n: list(v) for n, v in d.items()} for q, d in kinds.items()}
    problems: dict[str, str] = {}
    for q, fn in functions:
        taken = comprehensions._names(fn)
        counter: dict[str, int] = {}
        seen: set[int] = set()
        while True:     # (the loop an enumerate() makes may be over reversed(), rewritten in the next round)
            loops = [n for n in ast.walk(fn) if isinstance(n, ast.For) and _counted(n) is not None and id(n) not in seen]
            if not loops:
                break
            seen |= {id(n) for n in loops}
            _round(q, fn, loops, out, problems, types, taken, counter)
    return out, problems


def _round(q: str, fn: ast.FunctionDef, loops: list[ast.For], out: Kinds, problems: dict[str, str],
           types: dict[int, str], taken: set[str], counter: dict[str, int]) -> None:
    for f in loops:
        kind = _counted(f)
        assert kind is not None
        base = "n" if kind == "enumerate" else "k"
        letter = kind[0]
        while True:
            counter[q] = counter.get(q, 0) + 1
            fresh = f"{base}__{letter}{counter[q]}"
            if fresh not in taken:
                taken.add(fresh)
                break
        target, operands = f.target, f.iter.args                   # type: ignore[attr-defined]
        held: list[ast.stmt] = []
        if kind != "enumerate":
            held = _hold(q, f, operands, out, problems, types, taken, counter, kind)
            if held is None:
                continue
            operands = f.iter.args                                 # type: ignore[attr-defined]
        new = _rewrite(f, kind, fresh)
        if new is None:
            continue
        mine = out.setdefault(q, {})
        mine[fresh] = [(f.lineno, "int")]
        if kind == "reversed":
            names = [(target, operands[0])]
        else:
            assert isinstance(target, ast.Tuple)
            names = list(zip(target.elts, operands)) if kind == "zip" else [(target.elts[0], None)]
        for t, a in names:
            assert isinstance(t, ast.Name)
            if any(ln == f.lineno for ln, _ in mine.get(t.id, [])):
                continue                    # (a comprehension's hidden variable, typed at its probe)
            elem = "int" if a is None else _element(types.get(id(a)), a)
            if elem is None:
                problems.setdefault(q, f"line {f.lineno}: `{ast.unparse(a)}` is a {types.get(id(a), 'value of an '
                                    'unknown type')}: {kind}() reads its operands by index in an AOT program, so "
                                    "an operand is a list or a str")
                break
            mine.setdefault(t.id, []).append((f.lineno, elem))
        comprehensions._replace(fn, f, held + new)


def _hold(q: str, f: ast.For, operands: list[ast.expr], out: Kinds, problems: dict[str, str], types: dict[int, str],
          taken: set[str], counter: dict[str, int], kind: str) -> list[ast.stmt] | None:
    """The operands of zip() / reversed() that the rewritten loop could not read by name, each held in a hidden local
    bound before the loop, left to right (CPython evaluates the call's arguments, then the loop runs): an expression,
    and a name the loop rebinds (CPython's iterator keeps the object it was given). The bindings, the operands
    replaced in `f.iter`; None after a problem. The local's type is the operand's, a list or a str."""
    bound = {x.id for b in f.body for x in ast.walk(b) if isinstance(x, ast.Name) and isinstance(x.ctx, ast.Store)}
    bound |= {e.id for e in ast.walk(f.target) if isinstance(e, ast.Name)}
    out_stmts: list[ast.stmt] = []
    new_args: list[ast.expr] = []
    for a in operands:
        if _operand(a) and not (isinstance(a, ast.Name) and a.id in bound):
            new_args.append(a)
            continue
        if any(isinstance(n, (*comprehensions.COMPS, ast.GeneratorExp, ast.Lambda)) for n in ast.walk(a)):
            problems.setdefault(q, f"line {f.lineno}: `{ast.unparse(a)}`: an operand of {kind}() holds no "
                                   "comprehension in an AOT program yet (bind it to a name first)")
            return None
        spelled = types.get(id(a)) or types.get((a.lineno, ast.unparse(a)))     # type: ignore[call-overload]
        if spelled is None or _element(spelled, a) is None:
            problems.setdefault(q, f"line {f.lineno}: `{ast.unparse(a)}` is a {spelled or 'value of an unknown type'}: "
                                   f"{kind}() reads its operands by index in an AOT program, so an operand is a list "
                                   "or a str")
            return None
        while True:
            counter[q] = counter.get(q, 0) + 1
            h = f"h__{kind[0]}{counter[q]}"
            if h not in taken:
                taken.add(h)
                break
        if spelled != "range":          # (a held range object is its bounds, which ranges.py types)
            out.setdefault(q, {})[h] = [(f.lineno, spelled)]
        out_stmts.append(comprehensions._located(ast.Assign(targets=[_name(h, ast.Store())], value=a), f))
        held = _name(h, ast.Load())
        types[id(held)] = spelled
        new_args.append(held)
    f.iter.args = new_args                                         # type: ignore[attr-defined]
    return out_stmts
