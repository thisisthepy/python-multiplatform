"""Loops as functions of their own, so that they can have a narrow version (#443 item 6, design typedpython-aot.md 5.1;
agent proposal, leader approved 2026-12-27: behaviour unchanged).

A narrow version (`aot/narrow.py`) starts from the int parameters of a function. A loop whose ints come from somewhere else
has none: `n = p.n` read from an object's field, `n = int(sys.argv[1])` in `main`. This moves such a loop into a module
function `<name>__loop<k>`. The locals the loop reads are its parameters, the locals it leaves behind its results. The call
in the loop's place tests the ints like any call that enters a narrow version.

**Why it is the same program, with threads too.** The parameters are values the function has already read into its own
locals, so nobody can change them between the test and the use. A field is never tested, because another thread may write it
after the test. A loop that reads a field inside stays where it is.

- *The loop.* Only scalars: int, float and bool locals, arithmetic, comparisons, `if`, inner loops and calls of module
  functions with scalar arguments and a scalar result (the lists `_EXPRS` and `_STMTS`; every other node keeps the loop
  where it is, and its inner loops are looked at instead).
- *Its bounds.* `range(...)` bounds that are not a local or a constant are evaluated into locals first, in their order.
- *Exceptions.* A loop inside a `try`, a `with` or a `for` over objects stays. So nothing can read what an unfinished loop had
  assigned: the exception leaves the function too. An AOT program prints no traceback lines (decision D4).
- *Results.* `live_after` says which names something after the loop may read. Each of them must be assigned on every path to
  the loop, because a loop may run no iteration; otherwise the loop stays.

Which loops: those that read an int which is TAGGED and which the loop does not assign, in a function without a narrow
version. A loop that gets no narrow version after all is left where it was (`expand`).
"""
from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field

from typedpython import ir, verify
from typedpython.aot import narrow, rep as rep_mod
from typedpython.ir import Type

PREFIX = "__loop"
BOUND = "_tp_bound"         # the local a bound of `range` is evaluated into
_SCALARS = (Type.I64, Type.F64, Type.BOOL)
_EXPRS = (ir.Const, ir.Local, ir.BinOp, ir.UnaryOp, ir.Compare, ir.And, ir.Or, ir.ToFloat, ir.MathCall, ir.Cond, ir.Call)
_STMTS = (ir.Assign, ir.If, ir.While, ir.ForRange, ir.Break, ir.Continue)
_LOOPS = (ir.While, ir.ForRange)


def _reads(node) -> set[str]:
    """Every name `node` may read: of a node this pass does not know, every string it carries."""
    out: set[str] = set()
    for n in rep_mod.walk(node):
        if type(n) is ir.Local:
            out.add(n.name)
        elif type(n) not in _EXPRS and type(n) not in _STMTS:
            out |= verify._names_bound(n)
    return out


def _live(body, after: set[str], brk: set[str] | None, cont: set[str] | None) -> set[str]:
    """The names whose value at the start of `body` may be read, there or later. `after`: the same at its end."""
    live = set(after)
    for s in reversed(body):
        live = _live_before(s, live, brk, cont)
    return live


def _live_before(s: ir.Stmt, after: set[str], brk: set[str] | None, cont: set[str] | None) -> set[str]:
    kind = type(s)
    if kind is ir.Assign:
        return (after - {s.target}) | _reads(s.value)
    if kind is ir.If:
        return _reads(s.cond) | _live(s.then, after, brk, cont) | _live(s.orelse, after, brk, cont)
    if kind is ir.Break and brk is not None:
        return set(brk)
    if kind is ir.Continue and cont is not None:
        return set(cont)
    if kind in _LOOPS:
        head = after | (_reads(s.cond) if kind is ir.While else set())
        while True:
            more = head | (_live(s.body, head, after, head) - ({s.var} if kind is ir.ForRange else set()))
            if more == head:
                break
            head = more
        return head | (_reads(s.start) | _reads(s.stop) if kind is ir.ForRange else set())
    # any other statement: it may read whatever it names, it assigns nothing for certain, and a `break` or `continue` in it
    # (a loop over objects, a `try`) may lead to either place
    return after | _reads(s) | (brk or set()) | (cont or set())


def _assigned(body) -> set[str]:
    """What the statements of `body` assign on every path that reaches its end (less where this pass cannot tell)."""
    out: set[str] = set()
    for s in body:
        if type(s) is ir.Assign and not s.unbind:
            out.add(s.target)
        elif type(s) is ir.Unpack:
            out.update(s.targets)
        elif type(s) is ir.If:
            out |= _assigned(s.then) & _assigned(s.orelse)
    return out


def _targets(loop: ir.Stmt) -> set[str]:
    return ({n.target for n in rep_mod.walk(loop) if type(n) is ir.Assign}
            | {n.var for n in rep_mod.walk(loop) if type(n) is ir.ForRange})


@dataclass
class _Outliner:
    module: ir.Module
    reps: rep_mod.Representation
    kept_whole: set[str]                    # loops that must stay, by the name their function would have
    made: dict[str, str] = field(default_factory=dict)       # the new function -> the function it was taken from
    functions: list[ir.Function] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.fns = {f.name: f for f in self.module.functions}

    def function(self, f: ir.Function) -> ir.Function:
        self.f = f
        # numbered as written, so that a loop keeps its name when another one stays
        loops = [n for s in f.body for n in rep_mod.walk(s) if type(n) in _LOOPS]
        self.number = {id(n): i for i, n in enumerate(loops, 1)}
        self.types = {p.name: p.type for p in f.params if isinstance(p, (ir.Param, ir.ArrayParam))}
        self.types.update(f.locals)
        self.new_locals: dict[str, Type] = {}
        always = {p.name for p in f.params}
        body = self.block(f.body, set(), always, None, None)
        if body == f.body:
            return f
        return dataclasses.replace(f, body=body, locals={**f.locals, **self.new_locals})

    def block(self, body, after: set[str], always: set[str], brk, cont) -> tuple[ir.Stmt, ...]:
        """`body` with its loops taken out. `after`: what is live at its end; `always`: what is assigned at its start."""
        lives = [after]
        for s in reversed(body):
            lives.append(_live_before(s, lives[-1], brk, cont))
        lives.reverse()                     # lives[i]: before statement i; lives[i + 1]: after it
        out: list[ir.Stmt] = []
        always = set(always)
        for i, s in enumerate(body):
            out.extend(self.stmt(s, lives[i + 1], always, brk, cont))
            always |= _assigned((s,))
        return tuple(out)

    def stmt(self, s: ir.Stmt, after: set[str], always: set[str], brk, cont) -> list[ir.Stmt]:
        if type(s) is ir.If:
            return [dataclasses.replace(s, then=self.block(s.then, after, always, brk, cont),
                                        orelse=self.block(s.orelse, after, always, brk, cont))]
        if type(s) not in _LOOPS or getattr(s, "par", None) is not None:
            return [s]
        name = f"{self.f.name.replace('.', '_')}{PREFIX}{self.number[id(s)]}"
        if name not in self.kept_whole and name not in self.fns and self.fits(s):
            got = self.outline(s, name, after, always)
            if got is not None:
                return got
        head = _live_before(s, after, brk, cont)
        inside = always | ({s.var} if type(s) is ir.ForRange else set())
        return [dataclasses.replace(s, body=self.block(s.body, head, inside, after, head))]

    def fits(self, loop: ir.Stmt) -> bool:
        """The loop's body (and a `while`'s condition) holds scalars only, and it reads a TAGGED int it does not assign."""
        roots = [*loop.body, *((loop.cond,) if type(loop) is ir.While else ())]
        targets = _targets(loop)
        tagged = False
        for n in (x for r in roots for x in rep_mod.walk(r)):
            if type(n) not in _EXPRS and type(n) not in _STMTS:
                return False
            if isinstance(n, ir.Expr) and n.type not in _SCALARS:
                return False
            if type(n) is ir.Assign and n.unbind or type(n) is ir.ForRange and n.par is not None:
                return False
            if type(n) is ir.Call:
                callee = self.fns.get(n.function)
                if callee is None or n.redo or callee.owner is not None or "." in n.function:
                    return False
            if type(n) is ir.Local and n.type is Type.I64 and n.name not in targets:
                tagged = tagged or self.reps.name(self.f.name, n.name) == rep_mod.TAGGED
        if type(loop) is ir.ForRange:
            tagged = tagged or any(self.reps.of(self.f.name, b) == rep_mod.TAGGED for b in (loop.start, loop.stop))
        return tagged and all(self.types.get(t) in _SCALARS for t in targets)

    def outline(self, loop: ir.Stmt, name: str, after: set[str], always: set[str]) -> list[ir.Stmt] | None:
        targets = _targets(loop)
        results = sorted(targets & after)
        first: list[ir.Stmt] = []
        locals_: dict[str, Type] = {}
        if type(loop) is ir.ForRange:
            bounds = {}
            for which in ("start", "stop"):
                e = getattr(loop, which)
                if type(e) is not ir.Const and not (type(e) is ir.Local and e.name not in targets):
                    local = f"{BOUND}_{name}_{which}"
                    first.append(ir.Assign(local, e, stmt=loop.stmt))
                    locals_[local] = Type.I64
                    e = ir.Local(Type.I64, local)
                bounds[which] = e
            loop = dataclasses.replace(loop, **bounds)
        needs = sorted(_live_before(loop, set(results), None, None))
        types = {**self.types, **locals_}
        if not {*needs, *results} <= {*always, *locals_} or any(types.get(n) not in _SCALARS for n in needs):
            return None                     # (a name some path leaves unassigned, or one that is not a local of the function)
        # A name the loop assigns comes in under another name: a parameter the body rebinds would never be narrow.
        renamed = {n: f"{BOUND}_{n}" if n in targets else n for n in needs}
        params = tuple(ir.Param(renamed[n], types[n]) for n in needs)
        body: list[ir.Stmt] = [ir.Assign(n, ir.Local(types[n], renamed[n]), stmt=loop.stmt) for n in needs if n in targets]
        body.append(loop)
        values = tuple(ir.Local(types[n], n) for n in results)
        returns = Type.NONE
        if len(values) == 1:
            returns = values[0].type
            body.append(ir.Return(values[0], stmt=loop.stmt))
        elif values:
            returns = Type.OBJ
            body.append(ir.ReturnTuple(values, stmt=loop.stmt))
        call = ir.Call(returns, name, tuple(ir.Local(types[n], n) for n in needs))
        self.functions.append(ir.Function(name, params, returns, {n: types[n] for n in sorted(targets)}, tuple(body), pure=False,
                                          may_deopt=False, source_line=self.f.source_line))
        self.made[name] = self.f.name
        self.new_locals.update(locals_)
        if not values:
            use: ir.Stmt = ir.ExprStmt(call, stmt=loop.stmt)
        elif len(values) == 1:
            use = ir.Assign(results[0], call, stmt=loop.stmt)
        else:
            use = ir.Unpack(tuple(results), call, stmt=loop.stmt)
        return [*first, use]


def expand(module: ir.Module) -> tuple[ir.Module, rep_mod.Representation, dict[str, str], dict[str, str]]:
    """`narrow.expand` after taking out the loops it could not help otherwise: what it returns, and the function each
    loop was taken from. The loops that get no narrow version are left in place."""
    plain = narrow.expand(module)
    base = rep_mod.infer(module, closed=True)
    stay: set[str] = set()
    while True:
        o = _Outliner(module, base, stay)
        done = [f if f.name in plain[2] or f.name in module.region_variants or f.name.startswith("_tp_") else o.function(f)
                for f in module.functions]
        if not o.made:
            return (*plain, {})
        wider, reps, versions = narrow.expand(dataclasses.replace(module, functions=(*done, *o.functions)))
        useless = {name for name in o.made if name not in versions}
        if not useless:
            return wider, reps, versions, o.made
        stay |= useless
