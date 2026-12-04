"""AOT mode, tier S2c: a range object held in a name (design 4.3.2, S2c). Agent proposal, not owner-confirmed.

A local bound only to `range(...)` with an int constant step (`r = range(n)`, `r = range(a, b)`, `r = range(a, b, -2)`)
is held as two hidden int locals, its start and its stop; the step stays the constant. Each use is rewritten, on the
AST the lowering reads, into what CPython computes for a range object:

    r = range(a, b, 3)          r__lo1 = a; r__hi1 = b              (left to right, as CPython evaluates the arguments)
                                r__n3 = max(0, (r__hi1 - r__lo1 + 2) // 3)      (the length, once per binding)
    for x in r:                 for x in range(r__lo1, r__hi1, 3):
    len(r)                      r__n3
    x in r                      r__lo1 <= x < r__hi1 and (x - r__lo1) % 3 == 0
    r[i]                        r__lo1 + RANGE_INDEX(i, r__n3) * 3 (ir.RangeIndex: a negative i counts from the end,
                                one outside is CPython's IndexError("range object index out of range"))
    zip(r, ...), reversed(r)    the read loops.py makes at a position k below the length: r__lo1 + k * 3 (so a range
                                is an operand of zip() / reversed(); `range(...)` there is held in a hidden name first)
    if r: / not r / bool(r)     r__lo1 < r__hi1 (a negative step: r__hi1 < r__lo1)
    list(r)                     RANGE_LIST(r__lo1, r__n3, 3) (ir.NewArray with a start and a step: a new list of the
                                items; `x = list(range(a, b, c))` holds the range in a hidden name first)
    s = r[i:j:k]                s = range(r__lo1 + I * 3, r__lo1 + J * 3, 3 * k), I and J clamped as slice.indices clamps
                                them (k a nonzero int constant, i and j names or constants; `for x in r[i:j]` holds the
                                slice in a hidden name first), then rewritten as any range name is
    print(r), str(r), repr(r)   f"range({r__lo1}, {r__hi1}, 3)" (`range(a, b)` for a step of 1); in an f-string the same
                                parts, spliced in

The loop a comprehension or an enumerate() makes over `r` is rewritten too (this pass runs after theirs). Anything
else is refused naming the reason: a range object returned, sliced but not bound to a name, in a list or compared; a name bound to a range and to anything else; a step that is not an int constant (the
lowering of a `for` over a range needs a constant step) or is 0 (CPython raises ValueError at run time; refused at
compile time here); a binding whose arguments read the name itself; `x in r` of an `x` that is not a name or a
constant (it is read twice).
"""
from __future__ import annotations

import ast
from typing import Callable

from typedpython import comprehensions

Kinds = comprehensions.Kinds
RANGE_INDEX = "__tp_rangeindex"     # `RANGE_INDEX(i, n)`: the position i of a range of length n (ir.RangeIndex)
RANGE_LIST = "__tp_rangelist"       # `RANGE_LIST(start, n, step)`: `list(r)`, a new list of the range's n items

_USES = ("an AOT program uses a range object by a `for` loop, len(), `in`, an index, zip() / reversed(), its truth and "
         "print / str / repr / an f-string")


class _Problem(Exception):
    def __init__(self, line: int, message: str) -> None:
        super().__init__(message)
        self.line = line


def _is_range(e: ast.expr | None) -> bool:
    return isinstance(e, ast.Call) and isinstance(e.func, ast.Name) and e.func.id == "range"


def _int_constant(e: ast.expr) -> int | None:
    sign = 1
    if isinstance(e, ast.UnaryOp) and isinstance(e.op, (ast.USub, ast.UAdd)):
        sign = -1 if isinstance(e.op, ast.USub) else 1
        e = e.operand
    if isinstance(e, ast.Constant) and type(e.value) is int:
        return sign * e.value
    return None


def _load(n: str) -> ast.Name:
    return ast.Name(id=n, ctx=ast.Load())


def _store(n: str) -> ast.Name:
    return ast.Name(id=n, ctx=ast.Store())


class _Range:
    """A range object as hidden ints: `step` is the constant step of a local, or the name of a parameter's step."""

    def __init__(self, name: str, lo: str, hi: str, n: str, step: int | str,
                 fresh: "Callable[[str], str] | None" = None, kinds: Kinds | None = None) -> None:
        self.name, self.lo, self.hi, self.n, self.step = name, lo, hi, n, step
        self.fresh, self.kinds = fresh, kinds

    @property
    def variable(self) -> bool:
        return isinstance(self.step, str)

    def step_expr(self) -> ast.expr:
        return _load(self.step) if isinstance(self.step, str) else ast.Constant(self.step)

    def passed(self) -> list[ast.expr]:
        """What a call passes for it to a `range` parameter: start, stop, step (the callee computes the length)."""
        return [_load(self.lo), _load(self.hi), self.step_expr()]

    def is_me(self, e: ast.AST) -> bool:
        return isinstance(e, ast.Name) and e.id == self.name and isinstance(e.ctx, ast.Load)

    def call(self) -> ast.expr:
        args: list[ast.expr] = [_load(self.lo), _load(self.hi)]
        if self.step != 1:
            args.append(ast.Constant(self.step))
        return ast.Call(func=_load("range"), args=args, keywords=[])

    def length(self) -> ast.expr:
        return _load(self.n)

    def sliced(self, sl: ast.Slice, line: int) -> ast.expr:
        """`r[i:j:k]`: the range CPython makes, `range(lo + I * step, lo + J * step, step * k)`, I and J the bounds
        clamped as slice.indices(len(r)) clamps them. The bounds are names or int constants (each is read more than
        once) and k is a nonzero int constant (the clamping depends on k's sign only). Of a range whose step is known
        only at run time, the new range's (start, stop, step) as a tuple marked `tp_range_tuple`, which `_returned`
        binds as it binds a range a function returns."""
        k = 1 if sl.step is None else _int_constant(sl.step)
        if k is None or k == 0:
            raise _Problem(line, f"the step of a slice of the range object `{self.name}` is a nonzero int constant in "
                                 "an AOT program")
        for b in (sl.lower, sl.upper):
            if b is not None and not (isinstance(b, ast.Name) or _int_constant(b) is not None):
                raise _Problem(line, f"`{_src(b)}`: a bound of a slice of the range object `{self.name}` is a name "
                                     "or an int constant in an AOT program (it is read more than once)")
        n = lambda: _load(self.n)                                   # noqa: E731

        def clamp(b: ast.expr | None, default: ast.expr, low: int) -> ast.expr:
            if b is None:
                return default
            high: ast.expr = n() if low == 0 else ast.BinOp(left=n(), op=ast.Sub(), right=ast.Constant(1))
            wrapped = ast.IfExp(test=ast.Compare(left=b, ops=[ast.Lt()], comparators=[ast.Constant(0)]),
                                body=ast.BinOp(left=b, op=ast.Add(), right=n()), orelse=b)
            inner = ast.Call(func=_load("max"), args=[wrapped, ast.Constant(low)], keywords=[])
            return ast.Call(func=_load("min"), args=[inner, high], keywords=[])

        if k > 0:
            i, j = clamp(sl.lower, ast.Constant(0), 0), clamp(sl.upper, n(), 0)
        else:
            last = ast.BinOp(left=n(), op=ast.Sub(), right=ast.Constant(1))
            i, j = clamp(sl.lower, last, -1), clamp(sl.upper, ast.Constant(-1), -1)

        def at(b: ast.expr) -> ast.expr:
            moved = b if self.step == 1 else ast.BinOp(left=b, op=ast.Mult(), right=self.step_expr())
            return ast.BinOp(left=_load(self.lo), op=ast.Add(), right=moved)
        if self.variable:
            step: ast.expr = self.step_expr() if k == 1 else ast.BinOp(left=self.step_expr(), op=ast.Mult(),
                                                                       right=ast.Constant(k))
            made = ast.Tuple(elts=[at(i), at(j), step], ctx=ast.Load())
            made.tp_range_tuple = True                              # type: ignore[attr-defined]
            return made
        return ast.Call(func=_load("range"), args=[at(i), at(j), ast.Constant(self.step * k)], keywords=[])

    def count(self) -> ast.expr:
        """The length computed from the bounds (CPython's range length), in the binding's own statement."""
        m = abs(self.step)
        first, second = (self.hi, self.lo) if self.step > 0 else (self.lo, self.hi)
        span: ast.expr = ast.BinOp(left=_load(first), op=ast.Sub(), right=_load(second))
        if m != 1:
            span = ast.BinOp(left=ast.BinOp(left=span, op=ast.Add(), right=ast.Constant(m - 1)), op=ast.FloorDiv(),
                             right=ast.Constant(m))
        return ast.Call(func=_load("max"), args=[ast.Constant(0), span], keywords=[])

    def truth(self) -> ast.expr:
        if isinstance(self.step, str):
            return ast.Compare(left=ast.Constant(0), ops=[ast.Lt()], comparators=[_load(self.n)])
        a, b = (self.lo, self.hi) if self.step > 0 else (self.hi, self.lo)
        return ast.Compare(left=_load(a), ops=[ast.Lt()], comparators=[_load(b)])

    def contains(self, x: ast.expr) -> ast.expr:
        import copy
        if isinstance(self.step, str):
            # (x - start) % step == 0 and 0 <= (x - start) // step < length: exact for either sign of the step
            off = lambda: ast.BinOp(left=copy.deepcopy(x), op=ast.Sub(), right=_load(self.lo))   # noqa: E731
            aligned = ast.Compare(left=ast.BinOp(left=off(), op=ast.Mod(), right=_load(self.step)), ops=[ast.Eq()],
                                  comparators=[ast.Constant(0)])
            at = lambda: ast.BinOp(left=off(), op=ast.FloorDiv(), right=_load(self.step))   # noqa: E731
            low = ast.Compare(left=ast.Constant(0), ops=[ast.LtE()], comparators=[at()])
            high = ast.Compare(left=at(), ops=[ast.Lt()], comparators=[_load(self.n)])
            return ast.BoolOp(op=ast.And(), values=[aligned, low, high])
        if self.step > 0:
            bounds = ast.Compare(left=_load(self.lo), ops=[ast.LtE(), ast.Lt()],
                                 comparators=[copy.deepcopy(x), _load(self.hi)])
            offset = ast.BinOp(left=copy.deepcopy(x), op=ast.Sub(), right=_load(self.lo))
        else:
            bounds = ast.Compare(left=_load(self.hi), ops=[ast.Lt(), ast.LtE()],
                                 comparators=[copy.deepcopy(x), _load(self.lo)])
            offset = ast.BinOp(left=_load(self.lo), op=ast.Sub(), right=copy.deepcopy(x))
        if abs(self.step) == 1:
            return bounds
        aligned = ast.Compare(left=ast.BinOp(left=offset, op=ast.Mod(), right=ast.Constant(abs(self.step))),
                              ops=[ast.Eq()], comparators=[ast.Constant(0)])
        return ast.BoolOp(op=ast.And(), values=[bounds, aligned])

    def parts(self) -> list[ast.expr]:
        if isinstance(self.step, str):
            return [ast.FormattedValue(value=self.text(), conversion=-1, format_spec=None)]
        tail = ")" if self.step == 1 else f", {self.step})"
        return [ast.Constant("range("), ast.FormattedValue(value=_load(self.lo), conversion=-1, format_spec=None),
                ast.Constant(", "), ast.FormattedValue(value=_load(self.hi), conversion=-1, format_spec=None),
                ast.Constant(tail)]

    def text(self) -> ast.expr:
        if isinstance(self.step, str):
            two = ast.JoinedStr(values=[ast.Constant("range("), _fv(self.lo), ast.Constant(", "), _fv(self.hi),
                                        ast.Constant(")")])
            three = ast.JoinedStr(values=[ast.Constant("range("), _fv(self.lo), ast.Constant(", "), _fv(self.hi),
                                          ast.Constant(", "), _fv(self.step), ast.Constant(")")])
            one = ast.Compare(left=_load(self.step), ops=[ast.Eq()], comparators=[ast.Constant(1)])
            return ast.IfExp(test=one, body=two, orelse=three)
        return ast.JoinedStr(values=self.parts())


def _fv(name: str) -> ast.FormattedValue:
    return ast.FormattedValue(value=_load(name), conversion=-1, format_spec=None)


class _Uses(ast.NodeTransformer):
    """Rewrite the uses of one range object (see the module docstring)."""

    def __init__(self, r: _Range, params: dict[str, set[int]] | None = None) -> None:
        self.r = r
        self.params = params or {}      # function -> the positions of its `range` parameters (in the source)

    def visit_Return(self, node: ast.Return) -> ast.AST:
        # tier S2c: `return r` from a function annotated `-> range`: its start, stop and step (_returns)
        if node.value is not None and self.r.is_me(node.value):
            node.value = ast.copy_location(ast.Tuple(elts=self.r.passed(), ctx=ast.Load()), node.value)
            return node
        return self.generic_visit(node)

    def visit_For(self, node: ast.For) -> ast.AST:
        if self.r.is_me(node.iter) and self.r.variable:
            # the step is a parameter: `for k in range(length): x = start + k * step`
            if not isinstance(node.target, ast.Name) or self.r.fresh is None:
                raise _Problem(node.lineno, f"a loop over the range parameter `{self.r.name}` binds one name in an "
                                            "AOT program")
            k = self.r.fresh(f"{self.r.name}__k")
            assert self.r.kinds is not None
            self.r.kinds.setdefault(k, []).append((node.lineno, "int"))
            if not any(ln == node.lineno for ln, _ in self.r.kinds.get(node.target.id, [])):
                self.r.kinds.setdefault(node.target.id, []).append((node.lineno, "int"))
            item = ast.Assign(targets=[node.target], value=ast.BinOp(
                left=_load(self.r.lo), op=ast.Add(), right=ast.BinOp(left=_load(k), op=ast.Mult(),
                                                                     right=self.r.step_expr())))
            node.target = ast.Name(id=k, ctx=ast.Store())
            node.iter = ast.Call(func=_load("range"), args=[_load(self.r.n)], keywords=[])
            node.body = [comprehensions._located(item, node)] + node.body      # type: ignore[list-item]
            ast.fix_missing_locations(node)
        elif self.r.is_me(node.iter):
            node.iter = ast.copy_location(self.r.call(), node.iter)
        return self.generic_visit(node)

    def _test(self, node: ast.If | ast.While | ast.IfExp) -> ast.AST:
        if self.r.is_me(node.test):
            node.test = ast.copy_location(self.r.truth(), node.test)
        return self.generic_visit(node)

    visit_If = visit_While = visit_IfExp = _test

    def visit_Subscript(self, node: ast.Subscript) -> ast.AST:
        # the read zip() / reversed() make (loops.py marks it), at a position below the length: start + k * step
        # ... and `r[i]`: the position checked (a negative one from the end, IndexError outside), then the same
        if self.r.is_me(node.value) and isinstance(node.ctx, ast.Load) and not isinstance(node.slice, ast.Slice):
            k = self.visit(node.slice)
            if not getattr(node, "tp_indexed", False):
                k = ast.Call(func=_load(RANGE_INDEX), args=[k, _load(self.r.n)], keywords=[])
            at: ast.expr = k if self.r.step == 1 else ast.BinOp(left=k, op=ast.Mult(), right=self.r.step_expr())
            return ast.copy_location(ast.BinOp(left=_load(self.r.lo), op=ast.Add(), right=at), node)
        if self.r.is_me(node.value) and isinstance(node.ctx, ast.Load) and isinstance(node.slice, ast.Slice):
            if not getattr(node, "tp_bound", False):
                raise _Problem(node.lineno, f"`{_src(node)}`: a slice of a range object is bound to a name (or "
                                            "looped over) in an AOT program; bind the slice to a name first")
            return ast.copy_location(self.r.sliced(node.slice, node.lineno), node)
        return self.generic_visit(node)

    def visit_UnaryOp(self, node: ast.UnaryOp) -> ast.AST:
        if isinstance(node.op, ast.Not) and self.r.is_me(node.operand):
            node.operand = ast.copy_location(self.r.truth(), node.operand)
        return self.generic_visit(node)

    def visit_Compare(self, node: ast.Compare) -> ast.AST:
        if len(node.ops) == 1 and isinstance(node.ops[0], (ast.In, ast.NotIn)) and self.r.is_me(node.comparators[0]) \
                and (isinstance(node.left, (ast.Name, ast.Constant)) or _int_constant(node.left) is not None) \
                and not self.r.is_me(node.left):
            inside = ast.copy_location(self.r.contains(node.left), node)
            if isinstance(node.ops[0], ast.NotIn):
                return ast.copy_location(ast.UnaryOp(op=ast.Not(), operand=inside), node)
            return inside
        return self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> ast.AST:
        f = node.func
        if isinstance(f, ast.Name) and f.id in self.params:
            args: list[ast.expr] = []
            for i, a in enumerate(node.args):
                if i in self.params[f.id] and self.r.is_me(a):
                    a = _passed(self.r.passed(), a)     # (flattened into the call once every range is rewritten)
                args.append(a)
            node.args = args
        if isinstance(f, ast.Name) and len(node.args) == 1 and not node.keywords and self.r.is_me(node.args[0]):
            made = {"len": self.r.length, "bool": self.r.truth, "str": self.r.text, "repr": self.r.text}.get(f.id)
            if made is not None:
                return ast.copy_location(made(), node)
            if f.id == "list":
                return ast.copy_location(ast.Call(func=_load(RANGE_LIST), args=[
                    _load(self.r.lo), self.r.length(), self.r.step_expr()], keywords=[]), node)
        if isinstance(f, ast.Name) and f.id == "print":
            node.args = [ast.copy_location(self.r.text(), a) if self.r.is_me(a) else a for a in node.args]
        return self.generic_visit(node)

    def visit_JoinedStr(self, node: ast.JoinedStr) -> ast.AST:
        values: list[ast.expr] = []
        for v in node.values:
            if isinstance(v, ast.FormattedValue) and self.r.is_me(v.value) and v.format_spec is None \
                    and v.conversion in (-1, ord("s"), ord("r")):
                values += [ast.copy_location(p, v) for p in self.r.parts()]
            else:
                values.append(v)
        node.values = values
        return self.generic_visit(node)


def _passed(parts: list[ast.expr], at: ast.expr) -> ast.expr:
    t = ast.copy_location(ast.Tuple(elts=[ast.copy_location(p, at) for p in parts], ctx=ast.Load()), at)
    t.tp_range_arg = True                                               # type: ignore[attr-defined]
    return t


def _flatten(fn: ast.FunctionDef) -> None:
    for c in ast.walk(fn):
        if isinstance(c, ast.Call) and any(getattr(a, "tp_range_arg", False) for a in c.args):
            c.args = [x for a in c.args for x in (a.elts if getattr(a, "tp_range_arg", False) else [a])]  # type: ignore[attr-defined]


def _range_params(functions: list[tuple[str, ast.FunctionDef]]) -> dict[str, set[int]]:
    """Module function -> the positions of its parameters annotated `range`."""
    return {fn.name: found for q, fn in functions if "." not in q
            if (found := {i for i, a in enumerate(fn.args.args)
                          if isinstance(a.annotation, ast.Name) and a.annotation.id == "range"})}


class _Inline(ast.NodeTransformer):
    """`f(..., range(a, b, 3), ...)` to a `range` parameter: start, stop and the constant step, of names and constants
    (CPython evaluates them before the call, as the arguments are here)."""

    def __init__(self, params: dict[str, set[int]]) -> None:
        self.params = params

    def visit_Call(self, node: ast.Call) -> ast.AST:
        self.generic_visit(node)
        f = node.func
        if not (isinstance(f, ast.Name) and f.id in self.params):
            return node
        for i, a in enumerate(node.args):
            if i not in self.params[f.id] or not _is_range(a):
                continue
            assert isinstance(a, ast.Call)
            if a.keywords or not 1 <= len(a.args) <= 3:
                raise _Problem(a.lineno, "range() takes one to three positional arguments")
            if not all(isinstance(x, (ast.Name, ast.Constant)) or _int_constant(x) is not None for x in a.args):
                raise _Problem(a.lineno, f"`{_src(a)}` passed to `{f.id}`: its arguments are names or constants in an "
                                         "AOT program (bind the range to a name first)")
            step = 1 if len(a.args) < 3 else _int_constant(a.args[2])
            if step is None or step == 0:
                raise _Problem(a.lineno, f"the step of `{_src(a)}` is a nonzero int constant in an AOT program")
            lo: ast.expr = ast.Constant(0) if len(a.args) == 1 else a.args[0]
            hi = a.args[0] if len(a.args) == 1 else a.args[1]
            import copy
            node.args[i] = _passed([copy.deepcopy(lo), copy.deepcopy(hi), ast.Constant(step)], a)
        return node


def _param(fn: ast.FunctionDef, q: str, pos: int, kinds: dict[str, list[tuple[int, str]]], taken: set[str],
           counter: dict[str, int], params: dict[str, set[int]]) -> None:
    """The `range` parameter at `pos`: four int parameters (start, stop, step, length), its uses rewritten."""
    arg = fn.args.args[pos]
    name = arg.arg
    for b in _bindings(fn, name):
        if b is not arg:
            raise _Problem(getattr(b, "lineno", fn.lineno), f"the range parameter `{name}` is bound again: an AOT range "
                                                             "parameter is not rebound")
    hidden = [_fresh(f"{name}__{s}", taken, counter, q) for s in ("lo", "hi", "st", "n")]
    r = _Range(name, hidden[0], hidden[1], hidden[3], hidden[2],
               fresh=lambda base: _fresh(base, taken, counter, q), kinds=kinds)
    _Uses(r, params).visit(fn)
    ast.fix_missing_locations(fn)
    for n in ast.walk(fn):
        if r.is_me(n):
            raise _Problem(getattr(n, "lineno", fn.lineno), f"`{name}` is a range object: {_USES}")
    lo, hi, st, n = hidden
    fn.args.args[pos:pos + 1] = [ast.copy_location(ast.arg(arg=h, annotation=_load("int")), arg) for h in (lo, hi, st)]
    for h in hidden:
        kinds.setdefault(h, []).append((fn.lineno, "int"))
    entry = _length_stmt(lo, hi, st, n)
    first = 1 if fn.body and isinstance(fn.body[0], ast.Expr) and isinstance(fn.body[0].value, ast.Constant) else 0
    at = fn.body[first] if len(fn.body) > first else fn
    for x in ast.walk(entry):
        if hasattr(x, "lineno"):
            ast.copy_location(x, at)
    fn.body.insert(first, entry)
    ast.fix_missing_locations(fn)


def _length_stmt(lo: str, hi: str, st: str, n: str) -> ast.stmt:
    """`n = len(range(lo, hi, st))` of a step known at run time: CPython's range length for either sign."""
    up = f"max(0, ({hi} - {lo} + {st} - 1) // {st})"
    down = f"max(0, ({lo} - {hi} - {st} - 1) // (0 - {st}))"
    return ast.parse(f"if {st} > 0:\n    {n} = {up}\nelse:\n    {n} = {down}\n").body[0]


def _range_returns(functions: list[tuple[str, ast.FunctionDef]]) -> set[str]:
    """The module functions annotated `-> range`."""
    return {fn.name for q, fn in functions if "." not in q
            and isinstance(fn.returns, ast.Name) and fn.returns.id == "range"}


def _returns_range(e: ast.AST | None, returns: set[str]) -> bool:
    """`e` gives a range of a run-time step as three ints: a call of a function annotated `-> range`, or the slice of
    such a range (`_Range.sliced`)."""
    return (isinstance(e, ast.Call) and isinstance(e.func, ast.Name) and e.func.id in returns) \
        or getattr(e, "tp_range_tuple", False)


def _callee(fn: ast.FunctionDef) -> None:
    """A function annotated `-> range` returns its start, stop and step (`tuple[int, int, int]`): `return range(...)`
    here (a range name and a range parameter are returned by their `_Uses`; a call of another such function returns
    its tuple as it is)."""
    for s in ast.walk(fn):
        if isinstance(s, ast.Return) and _is_range(s.value):
            a = s.value.args                                            # type: ignore[union-attr]
            if s.value.keywords or not 1 <= len(a) <= 3:                # type: ignore[union-attr]
                raise _Problem(s.lineno, "range() takes one to three positional arguments")
            if len(a) == 3 and _int_constant(a[2]) == 0:
                raise _Problem(s.lineno, f"`{_src(s.value)}`: range() arg 3 must not be zero (CPython raises "
                                         "ValueError; an AOT program refuses it when it is compiled)")
            parts = [ast.Constant(0), a[0], ast.Constant(1)] if len(a) == 1 else \
                [a[0], a[1], a[2] if len(a) == 3 else ast.Constant(1)]
            s.value = ast.copy_location(ast.Tuple(elts=parts, ctx=ast.Load()), s.value)


def _returned(fn: ast.FunctionDef, q: str, name: str, kinds: dict[str, list[tuple[int, str]]], taken: set[str],
              counter: dict[str, int], params: dict[str, set[int]], returns: set[str]) -> None:
    """A local bound only to calls of functions annotated `-> range`: three hidden ints bound by the call (start,
    stop, step), the length computed after each binding, and its uses rewritten as a range of a run-time step."""
    sites = [s for s in ast.walk(fn) if isinstance(s, ast.Assign) and len(s.targets) == 1
             and isinstance(s.targets[0], ast.Name) and s.targets[0].id == name and _returns_range(s.value, returns)]
    targets = {id(s.targets[0]) for s in sites}
    for b in _bindings(fn, name):
        if id(b) not in targets:
            line = getattr(b, "lineno", sites[0].lineno)
            raise _Problem(line, f"`{name}` is bound to a range a function returns at line {sites[0].lineno} and to "
                                 f"something else at line {line}: an AOT range object is bound to one kind of value")
    hidden = [_fresh(f"{name}__{s}", taken, counter, q) for s in ("lo", "hi", "st", "n")]
    lo, hi, st, n = hidden
    r = _Range(name, lo, hi, n, st, fresh=lambda base: _fresh(base, taken, counter, q), kinds=kinds)
    _Uses(r, params).visit(fn)
    ast.fix_missing_locations(fn)
    for x in ast.walk(fn):
        if r.is_me(x):
            raise _Problem(getattr(x, "lineno", sites[0].lineno), f"`{name}` is a range object: {_USES}")
    for s in sites:
        unpack = ast.Assign(targets=[ast.Tuple(elts=[_store(lo), _store(hi), _store(st)], ctx=ast.Store())],
                            value=s.value)
        new = [comprehensions._located(unpack, s)]
        entry = _length_stmt(lo, hi, st, n)
        for x in ast.walk(entry):
            if hasattr(x, "lineno"):
                ast.copy_location(x, s)
        new.append(entry)
        for h in hidden:
            kinds.setdefault(h, []).append((s.lineno, "int"))
        comprehensions._replace(fn, s, new)                     # type: ignore[arg-type]
    ast.fix_missing_locations(fn)


def _held_calls(fn: ast.FunctionDef, returns: set[str], taken: set[str]) -> None:
    """`for x in f(...)` of a function annotated `-> range`: the call held in a hidden name bound just before; a call
    of such a function anywhere else than as a name's value, a loop's iterable or a return's value is refused."""
    for f in [f for f in ast.walk(fn) if isinstance(f, ast.For) and _returns_range(f.iter, returns)]:
        k = 0
        while f"h__g{k}" in taken:
            k += 1
        h = f"h__g{k}"
        taken.add(h)
        bind = comprehensions._located(ast.Assign(targets=[_store(h)], value=f.iter), f)
        f.iter = ast.copy_location(_load(h), f.iter)
        comprehensions._replace(fn, f, [bind, f])               # type: ignore[list-item]
    allowed = {id(s.value) for s in ast.walk(fn) if isinstance(s, (ast.Assign, ast.Return))
               and (isinstance(s, ast.Return) or (len(s.targets) == 1 and isinstance(s.targets[0], ast.Name)))}
    for c in ast.walk(fn):
        if _returns_range(c, returns) and id(c) not in allowed:
            raise _Problem(c.lineno, f"`{_src(c)}` returns a range object: an AOT program binds it to a name (or loops "  # type: ignore[attr-defined]
                                     "over it or returns it); bind it to a name first")


def _bindings(fn: ast.FunctionDef, name: str) -> list[ast.AST]:
    """Every node of `fn` that binds `name` (a statement, or a parameter)."""
    out: list[ast.AST] = [a for a in ast.walk(fn.args) if isinstance(a, ast.arg) and a.arg == name]
    for n in ast.walk(fn):
        if isinstance(n, ast.Name) and n.id == name and isinstance(n.ctx, (ast.Store, ast.Del)):
            out.append(n)
    return out


def _one(fn: ast.FunctionDef, q: str, name: str, kinds: dict[str, list[tuple[int, str]]], taken: set[str],
         counter: dict[str, int], params: dict[str, set[int]]) -> None:
    sites = [s for s in ast.walk(fn) if isinstance(s, ast.Assign) and len(s.targets) == 1
             and isinstance(s.targets[0], ast.Name) and s.targets[0].id == name and _is_range(s.value)]
    sites.sort(key=lambda s: (s.lineno, s.col_offset))
    targets = {id(s.targets[0]) for s in sites}
    for b in _bindings(fn, name):
        if id(b) not in targets:
            line = getattr(b, "lineno", sites[0].lineno)
            raise _Problem(line, f"`{name}` is bound to a range object at line {sites[0].lineno} and to something else "
                                 f"at line {line}: an AOT range object is a name bound only to range(...)")
    step: int | None = None
    for s in sites:
        call = s.value
        assert isinstance(call, ast.Call)
        if call.keywords or not 1 <= len(call.args) <= 3:
            raise _Problem(s.lineno, "range() takes one to three positional arguments")
        if any(isinstance(n, ast.Name) and n.id == name for a in call.args for n in ast.walk(a)):
            raise _Problem(s.lineno, f"`{_src(s)}` reads `{name}` while binding it to a new range object, which an AOT "
                                     "program does not do yet")
        this = 1
        if len(call.args) == 3:
            got = _int_constant(call.args[2])
            if got is None:
                raise _Problem(s.lineno, f"the step `{_src(call.args[2])}` of the range object `{name}` is an int "
                                         "constant in an AOT program")
            if got == 0:
                raise _Problem(s.lineno, f"`{_src(call)}`: range() arg 3 must not be zero (CPython raises ValueError; "
                                         "an AOT program refuses it when it is compiled)")
            this = got
        if step is not None and this != step:
            raise _Problem(s.lineno, f"the range object `{name}` is bound with the steps {step} and {this}: an AOT "
                                     "range object has one constant step")
        step = this
    assert step is not None
    lo, hi = _fresh(f"{name}__lo", taken, counter, q), _fresh(f"{name}__hi", taken, counter, q)
    r = _Range(name, lo, hi, _fresh(f"{name}__n", taken, counter, q), step)
    _Uses(r, params).visit(fn)
    ast.fix_missing_locations(fn)       # (a made node takes the location of the node it is in)
    for n in ast.walk(fn):
        if r.is_me(n):
            raise _Problem(getattr(n, "lineno", sites[0].lineno), f"`{name}` is a range object: {_USES}")
    for s in sites:
        call = s.value
        assert isinstance(call, ast.Call)
        a = call.args
        start: ast.expr = ast.Constant(0) if len(a) == 1 else a[0]
        stop = a[0] if len(a) == 1 else a[1]
        new = [ast.Assign(targets=[ast.Name(id=lo, ctx=ast.Store())], value=start),
               ast.Assign(targets=[ast.Name(id=hi, ctx=ast.Store())], value=stop)]
        if len(a) == 1:
            new.reverse()                       # (`stop` is evaluated first either way; the constant start after it)
        new.append(ast.Assign(targets=[ast.Name(id=r.n, ctx=ast.Store())], value=r.count()))
        for hidden in (lo, hi, r.n):
            kinds.setdefault(hidden, []).append((s.lineno, "int"))
        comprehensions._replace(fn, s, [comprehensions._located(x, s) for x in new])   # type: ignore[misc]


def _src(node: ast.AST) -> str:
    return ast.unparse(node)


def _fresh(base: str, taken: set[str], counter: dict[str, int], q: str) -> str:
    while True:
        counter[q] = counter.get(q, 0) + 1
        name = f"{base}{counter[q]}"
        if name not in taken:
            taken.add(name)
            return name


def _held_lists(fn: ast.FunctionDef) -> None:
    """`x = list(range(a, b[, c]))` (more than one argument; `list(range(n))` is a list creation of its own): the
    range held in a hidden name bound just before, `x = list(h)`, which is then rewritten as any range name is."""
    taken = comprehensions._names(fn)
    k = 0
    for s in [s for s in ast.walk(fn) if isinstance(s, ast.Assign)]:
        v = s.value
        if not (isinstance(v, ast.Call) and isinstance(v.func, ast.Name) and v.func.id == "list" and len(v.args) == 1
                and not v.keywords and _is_range(v.args[0]) and len(v.args[0].args) > 1):  # type: ignore[attr-defined]
            continue
        while True:
            k += 1
            h = f"h__l{k}"
            if h not in taken:
                taken.add(h)
                break
        bind = comprehensions._located(ast.Assign(targets=[_store(h)], value=v.args[0]), s)
        v.args = [ast.copy_location(_load(h), v.args[0])]
        comprehensions._replace(fn, s, [bind, s])               # type: ignore[list-item]


def _held_slices(fn: ast.FunctionDef, names: set[str], taken: set[str]) -> None:
    """`for x in r[i:j:k]` of a range name: the slice held in a hidden name bound just before the loop (CPython
    evaluates the iterable once), which is then a range name of its own."""
    for f in [f for f in ast.walk(fn) if isinstance(f, ast.For)]:
        it = f.iter
        if not (isinstance(it, ast.Subscript) and isinstance(it.slice, ast.Slice) and isinstance(it.value, ast.Name)
                and it.value.id in names):
            continue
        k = 0
        while f"h__s{k}" in taken:
            k += 1
        h = f"h__s{k}"
        taken.add(h)
        bind = comprehensions._located(ast.Assign(targets=[_store(h)], value=it), f)
        f.iter = ast.copy_location(_load(h), it)
        comprehensions._replace(fn, f, [bind, f])               # type: ignore[list-item]
    for s in ast.walk(fn):
        if isinstance(s, ast.Assign) and len(s.targets) == 1 and isinstance(s.targets[0], ast.Name) \
                and isinstance(s.value, ast.Subscript) and isinstance(s.value.slice, ast.Slice):
            s.value.tp_bound = True                             # type: ignore[attr-defined]


def rewrite(functions: list[tuple[str, ast.FunctionDef]], kinds: Kinds) -> tuple[Kinds, dict[str, str]]:
    """Rewrite every range object of the functions in place (see the module docstring): the kinds with the hidden
    bounds added, and the problems (IR function name -> "line N: ...")."""
    out = {q: {n: list(v) for n, v in d.items()} for q, d in kinds.items()}
    problems: dict[str, str] = {}
    params = _range_params(functions)
    returns = _range_returns(functions)
    for q, fn in functions:
        _held_lists(fn)
        names = sorted({s.targets[0].id for s in ast.walk(fn) if isinstance(s, ast.Assign) and len(s.targets) == 1
                        and isinstance(s.targets[0], ast.Name) and _is_range(s.value)})
        mine = sorted(params.get(fn.name, set()) if "." not in q else set(), reverse=True)
        if not names and not mine and not params and not returns:
            continue
        taken = comprehensions._names(fn)
        counter: dict[str, int] = {}
        try:
            if params:
                _Inline(params).visit(fn)
            if mine:                            # (`for x in r[i:j]` of a range parameter: held first)
                _held_slices(fn, {fn.args.args[p].arg for p in mine}, taken)
            for pos in mine:                    # (from the last, so the earlier positions stay where they are)
                _param(fn, q, pos, out.setdefault(q, {}), taken, counter, params)
            if returns and fn.name in returns and "." not in q:
                _callee(fn)
            if returns:
                _held_calls(fn, returns, taken)
            done: set[str] = set()
            while True:                         # (a slice of a range is a new range, bound to a name in turn)
                got = sorted({s.targets[0].id for s in ast.walk(fn) if isinstance(s, ast.Assign)
                              and len(s.targets) == 1 and isinstance(s.targets[0], ast.Name)
                              and _returns_range(s.value, returns)} - done)
                if got:
                    _held_slices(fn, set(got), taken)
                    for name in got:
                        _returned(fn, q, name, out.setdefault(q, {}), taken, counter, params, returns)
                    done |= set(got)
                names = sorted({s.targets[0].id for s in ast.walk(fn) if isinstance(s, ast.Assign)
                                and len(s.targets) == 1 and isinstance(s.targets[0], ast.Name)
                                and _is_range(s.value)} - done)
                if names:
                    _held_slices(fn, set(names), taken)
                    for name in names:
                        _one(fn, q, name, out.setdefault(q, {}), taken, counter, params)
                    done |= set(names)
                if not got and not names:
                    break
            _flatten(fn)
            if fn.name in returns and "." not in q:
                fn.returns = ast.copy_location(ast.parse("tuple[int, int, int]", mode="eval").body, fn.returns)
        except _Problem as e:
            problems.setdefault(q, f"line {e.line}: {e}")
    return out, problems
