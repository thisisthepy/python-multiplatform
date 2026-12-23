"""Cost policy: a function that is slower compiled than interpreted stays interpreted (#150, #707; the rule is the
leader's of 2026-12-23, the numbers and their use are an agent's).

This is a policy, not a proof: `verify` shows that the C of a function keeps CPython's results, and says nothing about
speed. It runs after the verifier and only removes functions, or takes them out of the module's names.

**What was measured** (#707; benchmarks/typedpython/cost_policy.py takes the numbers again). A call of a compiled function
from Python costs about 60 ns whatever its body does; an interpreted call costs about 35 ns, and then every operation of the
body about 8 ns. So `x * y` is slower compiled (0.7 times the speed), eight operations are faster (1.7 times), and a loop
of native work wins from its first turn. Object operations are the interpreter's own functions behind a C call, without its
specialising caches: an attribute read or `==` of two objects loses about 15 ns each time. A list parameter is copied in: a
function that reads one element of a long list and has no loop is slower without limit (1000 elements: 30 times).

**The rule.** `score` adds up what one call gains and loses, in ns: `BOUNDARY` for the call, `LIST_PARAM` for each list,
`_weight` for each operation (the mean of the branches of an `if`), and a loop counts as `TURNS` turns. A function is
exported when its score is above zero, or its mark asks for the C (`parallel`, `fastmath`, `@realtime`).

A function that is not exported but that an exported one calls directly is compiled all the same, for that caller: between
two compiled functions there is no boundary. The module's name then stays the Python function (`ir.Function.exported`), so a
call from Python runs that. One nothing compiled calls is not compiled.

A method of a compiled class keeps the earlier rule (`does_native_work`): installed in its class as a whole, not measured
yet.
"""
from __future__ import annotations

import dataclasses

from typedpython import ir
from typedpython.ir import Type
from typedpython.verify import Diagnostic

RULE = "policy/cost"
REASON = ("only object operations in its loops: compiled C would be slower than the interpreter "
          "(#150)")
SMALL = ("slower compiled than interpreted: a call from Python into C costs more than its few operations save (#707)")
INTERNAL = ("called from Python it runs interpreted, where so few operations are faster; its compiled callers use the C (#707)")

BOUNDARY = -26              # ns: a call from Python into C, against a call of a Python function
LIST_PARAM = -40            # a list copied in and checked, for a short one
ENTRY_GLOBAL = -8          # a module global read and checked at entry
TURNS = 20                  # what a loop, or a recursion, is taken to run
TURN = 11                   # one turn of a loop: its test, step and binding

# INT (SPEC N-13, #232) counts: its arithmetic and comparisons are native while the value fits i64
_NATIVE = (Type.I64, Type.F64, Type.BOOL, Type.INT)
_WEIGHTS = {ir.MathCall: 20, ir.Index: 8, ir.StoreIndex: 20, ir.Len: 8, ir.Cond: 4, ir.Is: 4, ir.IsExact: 4,
            ir.New: 14, ir.FieldGet: -6, ir.FieldSet: -14, ir.GetItem: 4, ir.StoreItem: 2, ir.Contains: 7,
            ir.GetAttr: -19, ir.CallObject: -5, ir.ObjListAppend: -24, ir.Format: -15,
            ir.Tuple: -5}
_REDUCED = 30               # `a * b % m`: a product past 2**30 is a two-digit int, 50 ns slower for the interpreter to reduce
_CALL = 24                  # a call of a compiled function: the Python call it replaces
_QUERIES = {ir.StrQueryKind.LEN: -25, ir.StrQueryKind.ITEMS: -10, ir.StrQueryKind.WORDS: 40}
_LOOPS = (ir.While, ir.ForRange, ir.ForObj)


def _walk(x):
    if isinstance(x, (tuple, list)):
        for y in x:
            yield from _walk(y)
    elif dataclasses.is_dataclass(x) and not isinstance(x, type):
        yield x
        for f in dataclasses.fields(x):
            yield from _walk(getattr(x, f.name))


def _native_op(n) -> bool:
    if isinstance(n, ir.BinOp):
        return n.left.type in _NATIVE
    if isinstance(n, ir.UnaryOp):
        return n.operand.type in _NATIVE
    if isinstance(n, ir.Compare):
        return n.left.type in _NATIVE and n.right.type in _NATIVE
    if isinstance(n, ir.MathCall):
        return True
    if isinstance(n, (ir.Index, ir.StoreIndex)):
        return True
    if isinstance(n, ir.Call):
        return bool(n.args) and all(a.type in _NATIVE for a in n.args)
    return False


def _loops(body):
    for n in _walk(body):
        if isinstance(n, (ir.While, ir.ForRange)):
            yield n


def _int_op(n) -> bool:
    """An operation on `INT`s (SPEC N-13): native until a value leaves i64, then CPython's own."""
    if isinstance(n, ir.BinOp):
        return n.left.type is Type.INT
    if isinstance(n, ir.UnaryOp):
        return n.operand.type is Type.INT
    if isinstance(n, ir.Compare):
        return n.left.type is Type.INT
    if isinstance(n, ir.Call):
        return any(a.type is Type.INT for a in n.args) and all(a.type in _NATIVE for a in n.args)
    return False


def _obj_loops(body):
    for n in _walk(body):
        if isinstance(n, ir.ForObj):
            yield n


class _Score:
    """What one call of each function gains (ns, more than zero: faster compiled)."""

    def __init__(self, module: ir.Module) -> None:
        self.functions = {f.name: f for f in module.functions}
        self.bodies: dict[str, float] = {}
        self.active: list[str] = []
        self.cyclic: set[str] = set()

    def call(self, fn: ir.Function) -> float:
        lists = sum(isinstance(p, ir.ArrayParam) and p.buffer is None for p in fn.params)
        if lists and not any(isinstance(n, _LOOPS) for n in _walk(fn.body)):
            return float("-inf")                    # the whole list is copied for the few elements it reads
        return BOUNDARY + LIST_PARAM * lists + ENTRY_GLOBAL * len(fn.entry_globals) + self.body(fn)

    def body(self, fn: ir.Function) -> float:
        if fn.name not in self.bodies:
            self.active.append(fn.name)
            value = self.block(fn.body)
            self.active.pop()
            self.bodies[fn.name] = value * TURNS if fn.name in self.cyclic else value
        return self.bodies[fn.name]

    def block(self, body: tuple, after: float = 0.0) -> float:
        """The mean over the ways through `body`, and then `after` (what follows it)."""
        for s in reversed(body):
            if isinstance(s, (ir.Return, ir.Raise)):
                after = self.parts(s)
            elif isinstance(s, (ir.Break, ir.Continue)):
                after = 0.0
            elif isinstance(s, ir.If):
                after = self.expr(s.cond) + (self.block(s.then, after) + self.block(s.orelse, after)) / 2
            elif isinstance(s, _LOOPS):
                turn = TURN + self.block(s.body) + (self.expr(s.cond) if isinstance(s, ir.While) else 0)
                heads = [getattr(s, f.name) for f in dataclasses.fields(s) if f.name not in ("body", "cond", "stmt")]
                after += TURNS * turn + sum(self.expr(h) for h in heads)
            else:
                after += self.parts(s)
        return after

    def parts(self, s: object) -> float:
        own = _WEIGHTS.get(type(s), 0)
        return own + sum(self.expr(getattr(s, f.name)) for f in dataclasses.fields(s))      # type: ignore[arg-type]

    def expr(self, e: object) -> float:
        return sum(self.weight(n) for n in _walk(e))

    def weight(self, n: object) -> float:
        if isinstance(n, ir.BinOp):
            if n.type not in _NATIVE:
                return 0
            reduced = (n.op in (ir.BinOpKind.MOD, ir.BinOpKind.FLOORDIV) and n.type in (Type.I64, Type.INT)
                       and isinstance(n.left, ir.BinOp) and n.left.op is ir.BinOpKind.MUL)
            return 8 + _REDUCED if reduced else 8
        if isinstance(n, (ir.UnaryOp, ir.Compare)):
            return 8
        if isinstance(n, ir.CompareObj):            # `==` of two str objects is a specialised instruction in CPython
            return -13 if n.op in (ir.CompareKind.EQ, ir.CompareKind.NE) else 0
        if isinstance(n, ir.StrQuery):
            return _QUERIES.get(n.kind, 4)
        if isinstance(n, ir.Call):
            callee = self.functions.get(n.function)
            if callee is None:
                return 0
            if callee.name in self.active:
                self.cyclic.update(self.active[self.active.index(callee.name):])
                return _CALL
            return _CALL + min(0.0, self.body(callee))
        return _WEIGHTS.get(type(n), 0)


def does_native_work(fn: ir.Function) -> bool:
    if fn.pure:
        return True
    if not any(isinstance(n, (ir.While, ir.ForRange, ir.ForObj)) for n in _walk(fn.body)):
        # straight-line code (a field setter, a Kotlin call): no loop to lose to the interpreter, and
        # what compiled before #150 keeps compiling
        return True
    if any(_native_op(n) for loop in _loops(fn.body) for n in _walk(loop.body)):
        return True
    # a loop over an object does not count by itself, nor for float or array work in its body (#150);
    # but `INT` arithmetic in it does (SPEC N-13): that is the work the interpreter did slower
    return any(_int_op(n) for loop in _obj_loops(fn.body) for n in _walk(loop.body))


def _calls(fn: ir.Function) -> set[str]:
    return {n.function for n in _walk(fn.body) if isinstance(n, ir.Call)}


def apply(module: ir.Module, diagnostics: list[Diagnostic],
          keep: frozenset[str] = frozenset()) -> tuple[ir.Module, list[Diagnostic]]:
    """`module` without the functions the rule rejects (they move to `skipped`), with those only compiled callers use marked
    not exported, and the diagnostics extended by one for each of both. `keep`: functions whose mark asks for the C."""
    reasons: dict[str, str] = {}
    score = _Score(module)
    functions = {f.name: f for f in module.functions}
    slow: set[str] = set()
    for fn in module.functions:
        if fn.owner is not None:
            if not does_native_work(fn):
                reasons[fn.name] = f"{RULE}: {REASON}"
        elif not (fn.parallel or fn.fastmath or fn.name in keep) and score.call(fn) <= 0:
            slow.add(fn.name)
    used = [f for f in functions if f not in slow and f not in reasons]
    reached = set(used)
    while used:
        for callee in _calls(functions[used.pop()]):
            if callee in functions and callee not in reached:
                reached.add(callee)
                used.append(callee)
    internal = slow & reached
    for name in slow - reached:
        loops = any(isinstance(n, _LOOPS) for n in _walk(functions[name].body))
        reasons[name] = f"{RULE}: {REASON if loops else SMALL}"
    changed = True
    while changed:                      # a direct Call needs its callee compiled
        changed = False
        for fn in module.functions:
            if fn.name in reasons:
                continue
            # (a CheckMethod names its method too: the descriptors are built from the kept methods)
            bad = sorted({n.function if isinstance(n, ir.Call) else f"{n.cls}.{n.method}"
                          for n in _walk(fn.body)
                          if (isinstance(n, ir.Call) and n.function in reasons)
                          or (isinstance(n, ir.CheckMethod) and f"{n.cls}.{n.method}" in reasons)})
            if bad:
                reasons[fn.name] = (f"{RULE}: calls '{bad[0]}', which is not compiled "
                                    f"({reasons[bad[0]]})")
                changed = True
    internal -= reasons.keys()
    if not reasons and not internal:
        return module, diagnostics
    diags = list(diagnostics)
    lines = {f.name: f.source_line for f in module.functions}
    for name, text in reasons.items():
        diags.append(Diagnostic(name, RULE, text.split(": ", 1)[1], lines[name]))
    diags += [Diagnostic(name, RULE, INTERNAL, lines[name]) for name in sorted(internal, key=lines.__getitem__)]
    kept = tuple(dataclasses.replace(f, exported=False) if f.name in internal else f
                 for f in module.functions if f.name not in reasons)
    skipped = {**module.skipped, **{n: t for n, t in reasons.items()}}
    return dataclasses.replace(module, functions=kept, skipped=skipped), diags
