"""`typedpython spec --prove`: does a spec hold for every value, not only for the tried ones? (#736 stage 3, SPEC N-18,
docs/design/spec-framework.md sections 3 to 5; agent proposal, not owner-confirmed.)

It walks through the IR of the spec and of the functions it calls with unknowns in the place of the arguments, and follows each way
through them whose conditions may be true. A way is left out only with a proof that `spec_linear.check` accepts. So far: int, bool, list[int],
if, loops, calls that are not recursive, and exceptions. An IR node that has no meaning here ends the attempt (`Unknown`), as does
the time limit; nothing of that is ever "proved". Of a list of ints it knows the length, which list it is, that an element read twice
is the same while the list does not change, and comparisons that hold for each element before some place (`Every`); two lists that are arguments are two lists. A loop is replaced by what stays true while it runs: candidates are
made from the comparisons of the program, and those that the loop does not keep are dropped. That it ends needs a whole number that
is never negative and goes down each time; without one the proof holds "if it ends".
"""
from __future__ import annotations

import time
import typing
from collections.abc import Iterator
from dataclasses import dataclass, field, replace

from typedpython import aotexc, ir
from typedpython.spec_linear import Lin, check, refute

LIMIT = 10.0                # seconds for one spec
MOST_WAYS = 4000            # ways through the code that are followed
MOST_CANDIDATES = 400       # of one loop

LEN = "len "                 # before the number of a list: the name of its length where names of variables stand


class Unknown(Exception):
    """No proof, and why."""


@dataclass(frozen=True)
class Raised:
    kind: str


@dataclass(frozen=True)
class Ref:
    """Which list."""

    number: int


@dataclass(frozen=True)
class Items:
    """A list as it is now: two with one `content` have the same elements at the same places."""

    length: Lin
    content: int


ANY = "any"                  # the name of an element in an `Every`


@dataclass(frozen=True)
class Every:
    """Each element of the list content `content` before the place `upto` fulfils `fact` (`<= 0`, with `ANY` for the element)."""

    content: int
    upto: Lin
    fact: Lin


Value = Lin | bool | Ref | None


@dataclass(frozen=True)
class State:
    env: dict[str, Value]
    facts: tuple[Lin, ...] = ()         # each `<= 0`
    lists: dict[int, Items] = field(default_factory=dict)
    every: tuple[Every, ...] = ()

    def get(self, name: str) -> typing.Any:
        """The value of a variable or, as `len 3`, the length of a list."""
        if name.startswith(LEN):
            return self.lists[int(name[len(LEN):])].length
        return self.env[name]

    def names(self) -> set[str]:
        return {*self.env, *(f"{LEN}{i}" for i in self.lists)}

    def knowing(self, *facts: Lin) -> "State":
        return replace(self, facts=(*self.facts, *(f for f in facts if f not in self.facts)))

    def with_value(self, name: str, value: Value) -> "State":
        return replace(self, env={**self.env, name: value})

    def with_list(self, number: int, items: Items) -> "State":
        return replace(self, lists={**self.lists, number: items})


@dataclass(frozen=True)
class Left:
    """How a block was left: `end`, `return`, `raise`, `break` or `continue`."""

    how: str
    value: typing.Any = None


END = Left("end")


def put(fact: Lin, value: Lin) -> Lin:
    """`fact` of an `Every`, said of the element `value`."""
    return Lin({n: k for n, k in fact.terms.items() if n != ANY}, fact.const) + value * fact.terms.get(ANY, 0)


Way = tuple[Left, State]
_TURN = {ir.CompareKind.EQ: "==", ir.CompareKind.NE: "!=", ir.CompareKind.LT: "<", ir.CompareKind.LE: "<=",
         ir.CompareKind.GT: ">", ir.CompareKind.GE: ">="}


@dataclass
class Answer:
    status: str                         # proved, conditional, not-proved
    detail: str
    steps: int = 0                      # how many proofs of linear facts were checked
    conditions: list[str] = field(default_factory=list)


def _nodes(x: typing.Any) -> Iterator[typing.Any]:
    """Every IR node in `x`."""
    if isinstance(x, (ir.Expr, ir.Stmt)):
        yield x
        for v in vars(x).values():
            yield from _nodes(v)
    elif isinstance(x, tuple):
        for v in x:
            yield from _nodes(v)


class Prover:
    def __init__(self, module: ir.Module, limit: float = LIMIT) -> None:
        self.functions = {f.name: f for f in module.functions}
        self.skipped = module.skipped
        self.until = time.monotonic() + limit
        self.limit = limit
        self.names = 0
        self.ways = 0
        self.proofs = 0
        self.calls: list[str] = []
        self.open_loops: set[str] = set()       # the functions with a loop that is not shown to end
        self.parts: dict[tuple, tuple[Lin, Lin]] = {}       # (a, k) -> a // k and a % k, the same unknowns each time
        self.known: dict[tuple, bool] = {}
        self.lists = 0
        self.contents = 0
        self.elements: dict[tuple, Lin] = {}    # (the content, the place) -> the element

    # ---- facts ------------------------------------------------------------------------------------------------------

    def fresh(self, name: str) -> Lin:
        self.names += 1
        return Lin({f"{name}'{self.names}": 1})

    def impossible(self, facts: tuple[Lin, ...]) -> bool:
        """Is it proved that no values fulfil `facts`? The last one is the newest: only what hangs together with it is looked at."""
        if time.monotonic() > self.until:
            raise Unknown(f"{self.limit:g} seconds were not enough")
        names, rest, mine = set(facts[-1].terms), list(facts[:-1]), [facts[-1]]
        while True:
            near = [f for f in rest if names & set(f.terms)]
            if not near:
                break
            rest = [f for f in rest if not names & set(f.terms)]
            mine += near
            names |= {n for f in near for n in f.terms}
        key = tuple(sorted({(tuple(sorted(f.terms.items())), f.const) for f in mine}))
        if key not in self.known:
            steps = refute(mine)
            self.known[key] = steps is not None and check(mine, steps)
            self.proofs += self.known[key]
        return self.known[key]

    def with_facts(self, s: State, *facts: Lin) -> State | None:
        """`s` where `facts` hold too; None when that cannot be."""
        have = s.facts
        for f in facts:
            if not f.terms:
                if f.const > 0:
                    return None
                continue
            have = (*have, f)
            if self.impossible(have):
                return None
        return replace(s, facts=have)

    def compare(self, op: str, a: Lin, b: Lin, s: State) -> Iterator[tuple[bool, State]]:
        d = a - b
        less, more, at_most, at_least = d + 1, -d + 1, d, -d
        yes: list[tuple[Lin, ...]] = {"<": [(less,)], "<=": [(at_most,)], ">": [(more,)], ">=": [(at_least,)],
                                      "==": [(at_most, at_least)], "!=": [(less,), (more,)]}[op]
        no: list[tuple[Lin, ...]] = {"<": [(at_least,)], "<=": [(more,)], ">": [(at_most,)], ">=": [(less,)],
                                     "==": [(less,), (more,)], "!=": [(at_most, at_least)]}[op]
        for answer, cases in ((True, yes), (False, no)):
            for facts in cases:
                one = self.with_facts(s, *facts)
                if one is not None:
                    yield answer, one

    # ---- expressions ------------------------------------------------------------------------------------------------

    def values(self, es: tuple[ir.Expr, ...], s: State, got: tuple = ()) -> Iterator[tuple[typing.Any, State]]:
        if not es:
            yield got, s
            return
        for v, one in self.ev(es[0], s):
            if isinstance(v, Raised):
                yield v, one
            else:
                yield from self.values(es[1:], one, (*got, v))

    def truth(self, e: ir.Expr, s: State) -> Iterator[tuple[typing.Any, State]]:
        for v, one in self.ev(e, s):
            if not isinstance(v, (bool, Raised)):
                raise Unknown("a condition that is not a bool")
            yield v, one

    def ev(self, e: ir.Expr, s: State) -> Iterator[tuple[typing.Any, State]]:
        if type(e) is ir.Const:
            if type(e.value) is bool or e.value is None:
                yield e.value, s
            elif type(e.value) is int:
                yield Lin({}, e.value), s
            else:
                raise Unknown(f"a {type(e.value).__name__} value")
        elif type(e) is ir.Local:
            if e.name not in s.env:
                raise Unknown(f"`{e.name}`, which a loop may leave without a value")
            yield s.env[e.name], s
        elif type(e) in (ir.And, ir.Or):
            for v, one in self.truth(e.left, s):                        # type: ignore[attr-defined]
                if isinstance(v, Raised) or v is (type(e) is ir.Or):
                    yield v, one
                else:
                    yield from self.truth(e.right, one)                 # type: ignore[attr-defined]
        elif type(e) is ir.Cond:
            for v, one in self.truth(e.cond, s):
                if isinstance(v, Raised):
                    yield v, one
                else:
                    yield from self.ev(e.then if v else e.orelse, one)
        elif type(e) is ir.UnaryOp:
            for v, one in self.ev(e.operand, s):
                if isinstance(v, Raised):
                    yield v, one
                elif e.op is ir.UnaryOpKind.NOT and type(v) is bool:
                    yield not v, one
                elif isinstance(v, Lin) and e.op is not ir.UnaryOpKind.NOT:
                    yield {ir.UnaryOpKind.NEG: -v, ir.UnaryOpKind.POS: v, ir.UnaryOpKind.INVERT: -v - 1}[e.op], one
                else:
                    raise Unknown(f"`{e.op.value}` of a value that is not an int or a bool")
        elif type(e) is ir.BoolToInt:
            for v, one in self.truth(e.operand, s):
                yield (v if isinstance(v, Raised) else Lin({}, int(v))), one
        elif type(e) is ir.BinOp:
            for got, one in self.values((e.left, e.right), s):
                if isinstance(got, Raised):
                    yield got, one
                elif isinstance(got[0], Lin) and isinstance(got[1], Lin) and e.type is ir.Type.I64:
                    yield from self.arithmetic(e.op, got[0], got[1], one)
                else:
                    raise Unknown(f"`{e.op.value}` of values that are not ints")
        elif type(e) is ir.Compare:
            for got, one in self.values((e.left, e.right), s):
                if isinstance(got, Raised):
                    yield got, one
                    continue
                a, b = (Lin({}, int(v)) if type(v) is bool else v for v in got)
                if not isinstance(a, Lin) or not isinstance(b, Lin):        # type: ignore[unreachable]
                    raise Unknown(f"`{e.op.value}` of values that are not ints or bools")
                yield from self.compare(_TURN[e.op], a, b, one)
        elif type(e) is ir.Call:
            yield from self.call(e, s)
        elif type(e) is ir.Len:
            yield self.items(e.array, s)[1].length, s
        elif type(e) is ir.Index:
            for i, one in self.ev(e.index, s):
                yield from ((i, one),) if isinstance(i, Raised) else self.read(e.array, i, one)
        elif type(e) is ir.ListPop:
            for got, one in self.values((e.index,) if e.index is not None else (), s):
                if isinstance(got, Raised):
                    yield got, one
                    continue
                for v, two in self.read(e.array, got[0] if got else Lin({}, -1), one):
                    yield v, two if isinstance(v, Raised) else self.changed_list(e.array, -1, two)
        elif type(e) is ir.ListSearch and e.op == "count":
            for got, one in self.values((e.value,), s):
                n = self.fresh("count")
                yield (got, one) if isinstance(got, Raised) else (n, one.knowing(-n, n - self.items(e.array, one)[1].length))
        elif type(e) is ir.ListSearch and e.op == "in":
            for got, one in self.values((e.value,), s):
                if isinstance(got, Raised):
                    yield got, one
                    continue
                yield False, one
                some = self.with_facts(one, -self.items(e.array, one)[1].length + 1)
                if some is not None:
                    yield True, some
        elif type(e) in (ir.NewArray, ir.ListDisplay, ir.CopyArray, ir.ListConcat, ir.ListRepeat, ir.ListSlice) \
                and e.type is ir.Type.I64_ARRAY:
            for n, one, fill, shown in self.made(e, s):
                if isinstance(n, Raised):
                    yield n, one
                    continue
                self.lists += 1
                old = self.items(e.src, one)[1] if type(e) in (ir.CopyArray, ir.ListSlice) else None        # type: ignore[attr-defined]
                new = Items(n, old.content if old is not None and type(e) is ir.CopyArray else self.content())
                one = one.with_list(self.lists, new)
                if old is not None and new.content != old.content:
                    one = self.carried(one, old, new)
                if fill is not None:
                    each = Lin({ANY: 1})
                    one = replace(one, every=(*one.every, Every(new.content, n, each - fill), Every(new.content, n, fill - each)))
                if not all(isinstance(v, Lin) for v in shown):
                    raise Unknown("an element that is not an int")
                for at, v in enumerate(shown):
                    self.elements[new.content, (), at] = v
                yield Ref(self.lists), one
        else:
            raise Unknown(f"`{type(e).__name__}` of the IR, which has no meaning here")

    # ---- lists ------------------------------------------------------------------------------------------------------

    def content(self) -> int:
        self.contents += 1
        return self.contents

    def items(self, name: str, s: State) -> tuple[int, Items]:
        which = s.env.get(name)
        if not isinstance(which, Ref):
            raise Unknown(f"`{name}`, which is not a list of ints here")
        return which.number, s.lists[which.number]

    def changed_list(self, name: str, more: "int | Lin", s: State, value: Lin | None = None) -> State:
        """`s` after the list got `more` elements. What each element fulfilled still holds when it holds for the new `value`; without
        one, the elements are some of those before, in any order."""
        number, items = self.items(name, s)
        after = s.with_list(number, Items(items.length + more, self.content()))
        return self.carried(after, items, after.lists[number], value)

    def carried(self, s: State, old: Items, new: Items, value: Lin | None = None) -> State:
        facts = []
        for e in s.every:
            if e.content != old.content or not self.sure(s, old.length - e.upto):
                continue
            over = put(e.fact, value) if value is not None else Lin()
            if not over.terms and over.const > 0:
                facts.append(e.fact - over)                     # the new one is above the limit by a known number: a wider limit
            elif self.sure(s, over):
                facts.append(e.fact)
        return replace(s, every=(*s.every, *(Every(new.content, new.length, f) for f in facts)))

    def place(self, name: str, i: typing.Any, s: State) -> Iterator[tuple[typing.Any, State]]:
        """Where `name[i]` is, counted from the start, or an IndexError."""
        n = self.items(name, s)[1].length
        if not isinstance(i, Lin):
            raise Unknown("an index that is not an int")
        for below, one in self.compare("<", i, Lin(), s):
            at = i + n if below else i
            for inside, two in self.compare(">=" if below else "<", at, Lin() if below else n, one):
                yield (at if inside else Raised("IndexError")), two

    def read(self, name: str, i: typing.Any, s: State) -> Iterator[tuple[typing.Any, State]]:
        for at, one in self.place(name, i, s):
            if isinstance(at, Raised):
                yield at, one
                continue
            content = self.items(name, one)[1].content
            v = self.element(content, at)
            yield v, one.knowing(*(put(e.fact, v) for e in one.every if e.content == content and self.sure(one, at - e.upto + 1)))

    def element(self, content: int, at: Lin) -> Lin:
        key = (content, tuple(sorted(at.terms.items())), at.const)
        if key not in self.elements:
            self.elements[key] = self.fresh("element")
        return self.elements[key]

    def sure(self, s: State, fact: Lin) -> bool:
        """Is `fact <= 0` proved in `s`?"""
        no = -fact + 1
        return self.impossible((*s.facts, no)) if no.terms else no.const > 0

    def sure_of_each(self, s: State, content: int, upto: Lin, fact: Lin, last: bool = True) -> bool:
        """Is `fact` proved for each element of `content` before `upto`?"""
        v = self.fresh("each")
        known = [put(e.fact, v) for e in s.every if e.content == content and self.sure(s, upto - e.upto)]
        if known and self.sure(s.knowing(*known), put(fact, v)) or self.sure(s, upto):
            return True
        # or for those before the last one, and for that one
        return last and self.sure(s, put(fact, self.element(content, upto - 1))) and self.sure_of_each(s, content, upto - 1, fact, False)

    def made(self, e: typing.Any, s: State) -> Iterator[tuple[typing.Any, State, Lin | None, tuple[typing.Any, ...]]]:
        """The length of a new list, and what is known of its elements: the one that all are, and the elements from the first on."""
        if type(e) is ir.ListDisplay:
            for got, one in self.values(e.elements, s):
                yield (got, one, None, ()) if isinstance(got, Raised) else (Lin({}, len(got)), one, None, got)
        elif type(e) is ir.CopyArray:
            yield self.items(e.src, s)[1].length, s, None, ()
        elif type(e) is ir.ListConcat:
            yield self.items(e.left, s)[1].length + self.items(e.right, s)[1].length, s, None, ()
        elif type(e) is ir.NewArray:
            for got, one in self.values(tuple(x for x in (e.length, e.fill, e.start, e.step) if x is not None), s):
                if isinstance(got, Raised):
                    yield got, one, None, ()
                else:
                    for some, two in self.compare(">", got[0], Lin(), one):
                        fill = got[1] if e.fill is not None and isinstance(got[1], Lin) else None
                        yield (got[0] if some else Lin()), two, fill, ()
        elif type(e) is ir.ListSlice and e.step is None:
            n = self.items(e.src, s)[1].length
            for got, one in self.values(tuple(x for x in (e.start, e.stop) if x is not None), s):
                if isinstance(got, Raised):
                    yield got, one, None, ()
                    continue
                first = got[0] if e.start is not None else Lin()
                last = got[-1] if e.stop is not None else n
                for a, two in self.cut(first, n, one):
                    for b, three in self.cut(last, n, two):
                        for some, four in self.compare(">", b, a, three):
                            yield (b - a if some else Lin()), four, None, ()
        else:
            raise Unknown(f"`{type(e).__name__}` of the IR, which has no meaning here")

    def cut(self, i: Lin, n: Lin, s: State) -> Iterator[tuple[Lin, State]]:
        """A bound of a slice of `n` elements, as a place from 0 to `n`."""
        for below, one in self.compare("<", i, Lin(), s):
            at = i + n if below else i
            for out, two in self.compare("<" if below else ">", at, Lin() if below else n, one):
                yield ((Lin() if below else n) if out else at), two

    def list_statement(self, x: typing.Any, s: State) -> Iterator[Way]:
        """A statement that changes the list `x.array`."""
        given = {ir.StoreIndex: ("value", "index"), ir.ListAppend: ("value",), ir.ListInsert: ("index", "value"), ir.ListClear: (),
                 ir.ListSort: ("reverse",), ir.ListReverse: (), ir.ListExtend: (), ir.ListDelete: ("index",)}
        if type(x) not in given or type(x) is ir.ListDelete and x.is_slice:
            raise Unknown(f"`{type(x).__name__}` of the IR, which has no meaning here")
        for got, one in self.values(tuple(getattr(x, n) for n in given[type(x)]), s):
            if isinstance(got, Raised):
                yield Left("raise", got.kind), one
            elif type(x) in (ir.StoreIndex, ir.ListAppend, ir.ListInsert) and not all(isinstance(v, Lin) for v in got):
                raise Unknown("an element that is not an int")
            elif type(x) in (ir.StoreIndex, ir.ListDelete):
                for at, two in self.place(x.array, got[-1], one):
                    yield (Left("raise", at.kind), two) if isinstance(at, Raised) else \
                        (END, self.changed_list(x.array, -1, two) if type(x) is ir.ListDelete else
                         self.changed_list(x.array, 0, two, got[0]))
            else:
                n = self.items(x.array, one)[1].length
                if type(x) is ir.ListExtend:
                    number, _ = self.items(x.array, one)
                    yield END, one.with_list(number, Items(n + self.items(x.other, one)[1].length, self.content()))
                elif type(x) in (ir.ListAppend, ir.ListInsert):
                    before = self.items(x.array, one)[1].content
                    two = self.changed_list(x.array, 1, one, got[-1])
                    if type(x) is ir.ListAppend:                # (the others stay where they are)
                        now = self.items(x.array, two)[1].content
                        self.elements |= {(now, *key[1:]): v for key, v in list(self.elements.items()) if key[0] == before}
                        self.elements[now, tuple(sorted(n.terms.items())), n.const] = got[-1]
                    yield END, two
                else:
                    yield END, self.changed_list(x.array, -n if type(x) is ir.ListClear else 0, one)

    def arithmetic(self, op: ir.BinOpKind, a: Lin, b: Lin, s: State) -> Iterator[tuple[typing.Any, State]]:
        kind = ir.BinOpKind
        if op is kind.ADD:
            yield a + b, s
        elif op is kind.SUB:
            yield a - b, s
        elif op is kind.MUL:
            if a.terms and b.terms:
                v = self.fresh("product")           # (not linear: any number, but a square is not negative)
                yield v, s.knowing(-v) if a == b else s
            else:
                yield (a * b.const if not b.terms else b * a.const), s
        elif op in (kind.FLOORDIV, kind.MOD) and not b.terms:
            if b.const == 0:
                yield Raised("ZeroDivisionError"), s
            else:
                yield self.divided(a, b.const, s, op is kind.MOD)
        elif op in (kind.FLOORDIV, kind.MOD):
            for zero, one in self.compare("==", b, Lin(), s):
                if zero:
                    yield Raised("ZeroDivisionError"), one
                    continue
                v = self.fresh("quotient" if op is kind.FLOORDIV else "rest")
                if op is kind.FLOORDIV:
                    yield v, one
                    continue
                for above, two in self.compare(">", b, Lin(), one):
                    facts = (-v, v - b + 1) if above else (v, b - v + 1)
                    three = self.with_facts(two, *facts)
                    if three is not None:
                        yield v, three
        elif op is kind.AND and not b.terms and b.const >= 0 and b.const & (b.const + 1) == 0:
            yield self.divided(a, b.const + 1, s, True)
        elif op is kind.RSHIFT and not b.terms and 0 <= b.const <= 4096:
            yield self.divided(a, 1 << b.const, s, False)
        elif op is kind.LSHIFT and not b.terms and 0 <= b.const <= 4096:
            yield a * (1 << b.const), s
        else:
            raise Unknown(f"`{op.value}` of these values")

    def divided(self, a: Lin, k: int, s: State, rest: bool) -> tuple[Lin, State]:
        if not a.terms:
            return Lin({}, a.const % k if rest else a.const // k), s
        key = (tuple(sorted(a.terms.items())), a.const, k)
        if key not in self.parts:
            q = self.fresh("part")
            self.parts[key] = (q, a - q * k)
        q, r = self.parts[key]
        facts = (-r, r - k + 1) if k > 0 else (r, -r + k + 1)
        return (r if rest else q), s.knowing(*facts)

    def call(self, e: ir.Call, s: State) -> Iterator[tuple[typing.Any, State]]:
        f = self.functions.get(e.function)
        if f is None or e.function.startswith("_tp_") or e.redo or len(f.params) != len(e.args):
            raise Unknown(f"the call of `{e.function}`" + (f" ({self.skipped[e.function]})" if e.function in self.skipped else ""))
        if e.function in self.calls:
            raise Unknown(f"`{e.function}` calls itself")
        for got, one in self.values(e.args, s):
            if isinstance(got, Raised):
                yield got, one
                continue
            inside = replace(one, env={p.name: v for p, v in zip(f.params, got)})
            self.calls.append(e.function)
            ways = list(self.block(f.body, inside))
            self.calls.pop()
            for left, after in ways:
                yield (Raised(left.value) if left.how == "raise" else left.value if left.how == "return" else None), \
                    replace(after, env=one.env)

    # ---- statements -------------------------------------------------------------------------------------------------

    def block(self, body: tuple[ir.Stmt, ...], s: State) -> Iterator[Way]:
        if not body:
            yield END, s
            return
        for left, one in self.statement(body[0], s):
            if left is END:
                yield from self.block(body[1:], one)
            else:
                yield left, one

    def statement(self, x: ir.Stmt, s: State) -> Iterator[Way]:
        self.ways += 1
        if self.ways > MOST_WAYS:
            raise Unknown(f"more than {MOST_WAYS} ways through the code")
        if type(x) is ir.Assign and not x.unbind:
            for v, one in self.ev(x.value, s):
                yield (Left("raise", v.kind), one) if isinstance(v, Raised) else (END, one.with_value(x.target, v))
        elif type(x) is ir.ExprStmt:
            for v, one in self.ev(x.value, s):
                yield (Left("raise", v.kind) if isinstance(v, Raised) else END), one
        elif type(x) is ir.Return:
            if x.value is None:
                yield Left("return"), s
                return
            for v, one in self.ev(x.value, s):
                yield (Left("raise", v.kind) if isinstance(v, Raised) else Left("return", v)), one
        elif type(x) is ir.Raise:
            if x.obj is not None or x.kind not in aotexc.ID or not (x.value is None or type(x.value) is ir.Const):
                raise Unknown(f"`raise {x.kind}` with an object or a made text")
            yield Left("raise", x.kind), s
        elif type(x) is ir.If:
            for v, one in self.truth(x.cond, s):
                if isinstance(v, Raised):
                    yield Left("raise", v.kind), one
                else:
                    yield from self.block(x.then if v else x.orelse, one)
        elif type(x) is ir.Break:
            yield Left("break"), s
        elif type(x) is ir.Continue:
            yield Left("continue"), s
        elif type(x) is ir.Try:
            for left, one in self.tried(x, s):
                for last, two in self.block(x.final, one):
                    yield (left if last is END else last), two
        elif type(x) is ir.While:
            yield from self.loop_while(x, s)
        elif type(x) is ir.ForRange:
            yield from self.loop_range(x, s)
        else:
            yield from self.list_statement(x, s)

    def tried(self, x: ir.Try, s: State) -> Iterator[Way]:
        for left, one in self.block(x.body, s):
            if left is END:
                yield from self.block(x.orelse, one)
                continue
            at = aotexc.ID[left.value] if left.how == "raise" else None
            handler = None if at is None else next(
                (h for h in x.handlers if any(first <= at < first + size for first, size in h.ranges)), None)
            if handler is None:
                yield left, one
            else:
                yield from self.block(handler.body, one)

    # ---- loops ------------------------------------------------------------------------------------------------------

    def loop_while(self, x: ir.While, s: State) -> Iterator[Way]:
        for v, one in self.truth(x.cond, s):                    # (no turn at all is a way of its own)
            if isinstance(v, Raised):
                yield Left("raise", v.kind), one
            elif not v:
                yield END, one
            else:
                yield from self.turns(x, one, x.cond, None)

    def loop_range(self, x: ir.ForRange, s: State) -> Iterator[Way]:
        for got, one in self.values((x.start, x.stop), s):
            if isinstance(got, Raised):
                yield Left("raise", got.kind), one
                continue
            start, stop = got
            step = x.step.value
            if not isinstance(start, Lin) or not isinstance(stop, Lin) or type(step) is not int or step == 0:
                raise Unknown("a range that is not of ints")
            for some, two in self.compare("<" if step > 0 else ">", start, stop, one):
                if some:
                    yield from self.turns(x, two.with_value(x.var, start), None, (start, stop, step))
                else:
                    yield END, two

    def templates(self, x: ir.While | ir.ForRange, entry: State, changed: set[str]) -> list[tuple[dict[str, int], Lin]]:
        """What may stay `<= 0`: (the factors of the names that change, the rest)."""
        values = {n: v for n in sorted(entry.names()) if isinstance(v := entry.get(n), Lin)}
        ints = [n for n in values if n in changed]
        still = {repr(v): v for v in values.values()}
        still.setdefault(repr(Lin()), Lin())
        out: dict[str, tuple[dict[str, int], Lin]] = {}

        def add(factors: dict[str, int], rest: Lin) -> None:
            if any(factors.values()):
                out.setdefault(repr((sorted(factors.items()), rest)), (factors, rest))

        for n in ints:
            for v in still.values():
                for c in (-1, 0, 1):
                    add({n: 1}, -v + c)                         # type: ignore[operator]
                    add({n: -1}, v + c)                         # type: ignore[operator]
            for m in ints:                                      # one that changes does not overtake another
                if m != n:
                    add({n: 1, m: -1}, values[m] - values[n])
        where = [x, *(f.body for f in self.functions.values() if f.name in self.calls)]
        for c in _nodes(tuple(where)):                          # the comparisons of this function, as they stand there
            if type(c) is ir.Compare:
                line = self.linear(c.left, entry, changed), self.linear(c.right, entry, changed)
                if line[0] is not None and line[1] is not None:
                    (fa, ra), (fb, rb) = line
                    factors = {n: fa.get(n, 0) - fb.get(n, 0) for n in {*fa, *fb}}
                    for k in (-1, 0, 1):
                        add(factors, ra - rb + k)
                        add({n: -f for n, f in factors.items()}, rb - ra + k)
        return list(out.values())

    def each_templates(self, entry: State, changed: set[str]) -> Iterator[tuple[int, str, tuple[dict[str, int], Lin]]]:
        """What may hold for each element of a list: (the list, the name of the place before which it does, the comparison)."""
        ints = [n for n in sorted(entry.names()) if isinstance(entry.get(n), Lin)]
        zero: list[tuple[dict[str, int], Lin]] = [({}, Lin())]
        against = zero + [({n: 1}, Lin()) if n in changed else ({}, entry.get(n)) for n in ints if not n.startswith(LEN)]
        for number in sorted(entry.lists):
            name = f"{LEN}{number}"
            # the length of a list that changes, or a name that may go along one that does not
            for where in [name] if name in changed else [n for n in ints if n in changed and not n.startswith(LEN)]:
                for factors, rest in against:
                    if where in factors:
                        continue
                    for less in (1, 0):                         # below it, or at most it; the same above
                        yield number, where, ({**{n: -f for n, f in factors.items()}, ANY: 1}, -rest + less)
                        yield number, where, ({**factors, ANY: -1}, rest + less)

    def linear(self, e: ir.Expr, entry: State, changed: set[str]) -> tuple[dict[str, int], Lin] | None:
        if type(e) is ir.Const and type(e.value) is int:
            return {}, Lin({}, e.value)
        if type(e) is ir.Local and isinstance(entry.env.get(e.name), Lin):
            return ({e.name: 1}, Lin()) if e.name in changed else ({}, entry.get(e.name))
        if type(e) is ir.Len and isinstance(which := entry.env.get(e.array), Ref):
            name = f"{LEN}{which.number}"
            return ({name: 1}, Lin()) if name in changed else ({}, entry.get(name))
        if type(e) is ir.UnaryOp and e.op is ir.UnaryOpKind.NEG:
            one = self.linear(e.operand, entry, changed)
            return None if one is None else ({n: -f for n, f in one[0].items()}, -one[1])
        if type(e) is ir.BinOp and e.op in (ir.BinOpKind.ADD, ir.BinOpKind.SUB, ir.BinOpKind.MUL):
            a, b = self.linear(e.left, entry, changed), self.linear(e.right, entry, changed)
            if a is None or b is None:
                return None
            if e.op is ir.BinOpKind.MUL:
                if a[0] or a[1].terms:
                    a, b = b, a
                if a[0] or a[1].terms:
                    return None
                return {n: f * a[1].const for n, f in b[0].items()}, b[1] * a[1].const
            sign = 1 if e.op is ir.BinOpKind.ADD else -1
            return {n: a[0].get(n, 0) + sign * b[0].get(n, 0) for n in {*a[0], *b[0]}}, a[1] + b[1] * sign
        return None

    def head(self, entry: State, changed: set[str]) -> State:
        """The state at the start of any turn: the names that change have any value."""
        env = {n: v for n, v in entry.env.items() if n not in changed}
        lists, facts = dict(entry.lists), entry.facts
        for n in sorted(changed & entry.names()):
            if not isinstance(entry.get(n), Lin):
                raise Unknown(f"`{n}`, which a loop changes and is not an int")
            if n.startswith(LEN):
                items = Items(self.fresh("length"), self.content())
                lists[int(n[len(LEN):])] = items
                facts = (*facts, -items.length)
            else:
                env[n] = self.fresh(n)
        return State(env, facts, lists, entry.every)

    def ended_turns(self, x: ir.While | ir.ForRange, at: State, span: tuple[Lin, Lin, int] | None) -> tuple[list[State], list[Way]]:
        """The states after one more turn from `at`, and the ways that leave the loop inside it."""
        back: list[State] = []
        out: list[Way] = []
        starts: list[tuple[typing.Any, State]] = [(True, at)]
        if span is not None:
            start, stop, step = span
            i = at.get(x.var)                                   # type: ignore[union-attr]
            one = self.with_facts(at, i - stop + 1 if step > 0 else stop - i + 1)
            starts = [] if one is None else [(True, one)]
        elif isinstance(x, ir.While):
            starts = list(self.truth(x.cond, at))
        for v, one in starts:
            if isinstance(v, Raised):
                out.append((Left("raise", v.kind), one))
            elif v:
                for left, two in self.block(x.body, one):
                    if left is END or left.how == "continue":
                        if span is not None:
                            two = two.with_value(x.var, two.get(x.var) + span[2])
                        back.append(two)
                    else:
                        out.append((END if left.how == "break" else left, two))
        return back, out

    def steps(self, x: ir.While | ir.ForRange, entry: State, changed: set[str], span: tuple[Lin, Lin, int] | None) -> dict[str, int]:
        """The names that change by the same whole number in every turn, and that number."""
        try:
            at = self.head(entry, changed)
            back, _ = self.ended_turns(x, at, span)
        except Unknown:
            return {}
        out: dict[str, int] = {}
        for n in sorted(changed & entry.names()):
            by = {self.number(s.get(n) - at.get(n), s) for s in back}
            if len(by) == 1 and (one := by.pop()) is not None:
                out[n] = one
        return out

    def number(self, a: Lin, s: State) -> int | None:
        """The one number that `a` is in `s`, when the equalities among its facts say one."""
        had = a
        have = {(tuple(sorted(f.terms.items())), f.const) for f in s.facts}
        equal = [f for f in s.facts if (tuple(sorted((-f).terms.items())), -f.const) in have]
        while a.terms:
            at = next(((i, n) for i, f in enumerate(equal) for n in f.terms if abs(f.terms[n]) == 1 and n in a.terms), None)
            if at is None:
                at = next(((i, n) for i, f in enumerate(equal) for n in f.terms if abs(f.terms[n]) == 1), None)
            if at is None:
                return None
            f = equal.pop(at[0])
            n = at[1]
            a, *equal = [g - f * (g.terms.get(n, 0) * f.terms[n]) for g in (a, *equal)]
        # (found by counting, so it is proved too)
        return a.const if had == a or all(self.impossible((*s.facts, no)) for no in (had - a + 1, a - had + 1)) else None

    def changed(self, x: ir.While | ir.ForRange) -> set[str]:
        out = {x.var} if isinstance(x, ir.ForRange) else set()
        for n in _nodes(x.body):
            if type(n) is ir.Assign:
                out.add(n.target)
            elif type(n) is ir.ForRange:
                out.add(n.var)
        return out

    def turns(self, x: ir.While | ir.ForRange, entry: State, cond: ir.Expr | None, span: tuple[Lin, Lin, int] | None) -> Iterator[Way]:
        """A loop whose first turn is sure to begin."""
        changed = self.changed(x)
        while True:                                             # with the lists that a turn changes, whatever they are before it
            at_first = self.head(entry, changed)
            again = {f"{LEN}{i}" for states in (self.ended_turns(x, at_first, span)[0],) for one in states
                     for i, items in at_first.lists.items() if one.lists[i] != items}
            if again <= changed:
                break
            changed |= again
        candidates = self.templates(x, entry, changed)

        def at(t: tuple[dict[str, int], Lin], s: State) -> Lin:
            total = t[1]
            for n, f in t[0].items():
                total = total + s.get(n) * f
            return total

        def holds(t: tuple[dict[str, int], Lin], s: State) -> bool:
            no = -at(t, s) + 1
            return self.impossible((*s.facts, no)) if no.terms else no.const > 0

        known = changed & entry.names()

        def each_holds(number: int, where: str, t: tuple[dict[str, int], Lin], s: State) -> bool:
            return self.sure_of_each(s, s.lists[number].content, s.get(where), at_any(t, s))

        def at_any(t: tuple[dict[str, int], Lin], s: State) -> Lin:
            return at(({n: f for n, f in t[0].items() if n != ANY}, t[1]), s) + Lin({ANY: t[0][ANY]})

        each = [(n, where, t) for n, where, t in self.each_templates(entry, known) if each_holds(n, where, t, entry)][:MOST_CANDIDATES]
        candidates = [t for t in candidates if set(t[0]) <= known and holds(t, entry)][:MOST_CANDIDATES]
        head = self.head(entry, changed)
        k = self.fresh("turn")                                  # its number: a name with a fixed step is start + step * turn
        turn: tuple[Lin, ...] = (-k,)
        for n, step in self.steps(x, entry, changed, span).items():
            d = head.get(n) - entry.get(n) - k * step
            turn = (*turn, d, -d)
        while True:
            start = replace(head, facts=(*head.facts, *turn, *(at(t, head) for t in candidates)), every=(
                *head.every, *(Every(head.lists[i].content, head.get(where), at_any(t, head)) for i, where, t in each)))
            back, out = self.ended_turns(x, start, span)
            kept = [t for t in candidates if all(holds(t, s) for s in back)]
            kept_each = [c for c in each if all(each_holds(*c, s) for s in back)]
            if len(kept) == len(candidates) and len(kept_each) == len(each):
                break
            candidates, each = kept, kept_each
        if span is None:
            measures = [t for t in self.templates(x, entry, changed) if set(t[0]) <= known]
            # some whole number that is >= 0 in each turn and goes down
            ends = any(all(self.down(-at(t, head), -at(t, s), s) for s in back) for t in measures) or not back
            if not ends:
                self.open_loops.add(self.calls[-1])
        yield from out
        if span is not None:
            start_, stop, step = span
            i = head.get(x.var)                                 # type: ignore[union-attr]
            # after the last turn: `i` is the first value that is not in the range
            last = self.with_facts(start, stop - i if step > 0 else i - stop, i - step - stop + 1 if step > 0 else stop - i + step + 1)
            if last is not None and back:
                yield END, last.with_value(x.var, i - step)
            return
        for v, one in self.truth(typing.cast(ir.Expr, cond), start):
            if isinstance(v, bool) and not v and back:
                yield END, one

    def down(self, before: Lin, after: Lin, s: State) -> bool:
        """In `s`: is `before >= 0` and `after <= before - 1`?"""
        for no in (before + 1, before - after):                 # before <= -1, or after >= before
            if no.terms and not self.impossible((*s.facts, no)) or not no.terms and no.const <= 0:
                return False
        return True

    # ---- a spec -----------------------------------------------------------------------------------------------------

    def prove(self, name: str) -> Answer:
        """`name` returns 0 at its end, 1 where an `assume` is not met and 2 where an `assert` is not true."""
        try:
            f = self.functions.get(name)
            if f is None:
                raise Unknown(self.skipped.get(name, "it is not in the IR"))
            starts: list[dict[str, Value]] = [{}]
            lists: dict[int, Items] = {}
            for p in f.params:
                if p.type is ir.Type.BOOL:
                    starts = [{**env, p.name: v} for env in starts for v in (False, True)]
                elif p.type is ir.Type.I64:
                    starts = [{**env, p.name: Lin({p.name: 1})} for env in starts]
                elif p.type is ir.Type.I64_ARRAY:
                    self.lists += 1
                    lists[self.lists] = Items(self.fresh(f"len({p.name})"), self.content())
                    starts = [{**env, p.name: Ref(self.lists)} for env in starts]
                else:
                    raise Unknown(f"the parameter `{p.name}` is not an int, a bool or a list of ints")
            self.calls.append(name)
            good = False
            for env in starts:
                for left, _ in self.block(f.body, State(env, tuple(-x.length for x in lists.values()), lists)):
                    if left.how == "raise":
                        raise Unknown(f"it was not shown that no {left.value} is raised")
                    if left.how != "return" or not isinstance(left.value, Lin) or left.value.terms:
                        raise Unknown("a result of the spec that is not known")
                    if left.value.const == 2:
                        raise Unknown("it was not shown that every `assert` holds")
                    good = good or left.value.const == 0
            if not good:
                raise Unknown("no value gets to the end")
        except Unknown as e:
            return Answer("not-proved", str(e), self.proofs)
        except RecursionError:
            return Answer("not-proved", "the code is nested too deeply", self.proofs)
        ends = [f"the loop in `{n}` ends" for n in sorted(self.open_loops)]
        return Answer("conditional" if ends else "proved", " and ".join(ends), self.proofs, ends)
