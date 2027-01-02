"""AOT: which stores can close a reference cycle, over the whole program (#735, design 6.3.6; agent proposal).

A cycle comes into being at one store `a.f = b` (or an item put into a container), at the moment when `b` already leads to `a`. So a
group of classes whose every store that could close a cycle is shown to be given something that does not lead to `a` never has one,
and needs no collector. This module shows it, where it can, by following what may lead where.

**State.** At each point of a function every name that may hold an object of interest (one that leads, by the types of the fields, to
a class of a group) stands for an object. Kept are:

- `S`, a partition: objects in different parts are not connected by references in any direction, through any other object;
- `W`, a coarser partition, in which a weak reference connects as well: `r()` may give any object of its part;
- `nr`, pairs (t, x) inside one part of S of which it is known that `t` does not lead to `x` (an object leads to itself).

**Steps.** A new object is a part of its own. `x.f` lies below `x`: what `x` does not lead to, `x.f` does not either, and `x.f` does not lead
to `x`, because there is no cycle yet (the first store that closes one would be a store not shown). A store `a.f = b` is shown when `b` and `a`
are in different parts or `(b, a)` is known; it joins their parts, and `(t, x)` stays known when it was and not both `t` leads to `a` and
`b` leads to `x`. Where two paths meet, what holds on both stays.

**Calls.** A function is read once for what every call of it has in common: two parameters are in different parts when they are at every call. Its
effect on its parameters and its result goes back to the callers. Both start from the best case and only get worse until nothing changes, so a
recursive function is right when the reading ends. What a function cannot get at (nothing it is given leads there) it cannot connect.

**Threads.** What is handed to a thread, a lock or a queue, and what comes out of one, is in one part of which nothing is known (`SHARED`). An
object that was not handed over is the thread's own, so the rules hold for it.

**Where it gives up** (`Unknown`: nothing is shown): a `__del__` that stores references (it runs at any release), and whatever this module does
not know how to read.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from typedpython import aotweak, ir
from typedpython.aot.rep import children, walk
from typedpython.aotcheck import Finding
from typedpython.ir import Type

_CONTAINERS = (Type.OBJ_LIST, Type.DICT, Type.DICT_LIST)
_ITEMS_OF = (ir.ObjListIndex, ir.DictListIndex)


SHARED = "$E"                                     # what other threads can reach (only in a program with threads)
MAIN = "__tp_main"                                # `program.MAIN`, which imports this package


class Unknown(Exception):
    """Something this analysis does not read."""


class State:
    """What is known at one point. Objects are numbers; `env` says which one a name holds."""
    __slots__ = ("env", "S", "W", "nr", "weak")

    def __init__(self) -> None:
        self.env: dict[str, int] = {}
        self.S: dict[int, int] = {}
        self.W: dict[int, int] = {}
        self.nr: set[tuple[int, int]] = set()
        self.weak: set[int] = set()                 # the objects that are weak references

    def copy(self) -> "State":
        s = State()
        s.env, s.S, s.W, s.nr, s.weak = dict(self.env), dict(self.S), dict(self.W), set(self.nr), set(self.weak)
        return s

    def apart(self, t: int, x: int) -> bool:
        """`t` does not lead to `x`. Of what another thread can reach nothing is known, whatever was."""
        if self.S[t] != self.S[x]:
            return True
        e = self.env.get(SHARED)
        return (t, x) in self.nr and (e is None or self.S[e] != self.S[t])

    def make(self, like: int | None = None, weak: bool = False) -> int:
        """A new object, in a part of its own or in the parts of `like`."""
        o = max(self.S, default=-1) + 1
        self.S[o] = self.S[like] if like is not None else max(self.S.values(), default=-1) + 1
        self.W[o] = self.W[like] if like is not None else max(self.W.values(), default=-1) + 1
        if weak:
            self.weak.add(o)
        return o

    @staticmethod
    def _join(p: dict[int, int], a: int, b: int) -> None:
        old, new = p[b], p[a]
        if old != new:
            for k, v in p.items():
                if v == old:
                    p[k] = new

    def join_w(self, a: int, b: int) -> None:
        self._join(self.W, a, b)

    def join_s(self, a: int, b: int) -> None:
        """One part from two; what was apart is written down."""
        if self.S[a] == self.S[b]:
            return
        one = [o for o, v in self.S.items() if v == self.S[a]]
        two = [o for o, v in self.S.items() if v == self.S[b]]
        self.nr |= {(t, x) for t in one for x in two} | {(t, x) for t in two for x in one}
        self._join(self.S, a, b)
        self.join_w(a, b)

    def below(self, o: int, weak: bool = False) -> int:
        """Something `o` refers to."""
        n = self.make(o, weak)
        if weak:                                    # a weak reference leads nowhere, so it is a part of its own
            self.S[n] = max(self.S.values()) + 1
            return n
        self.nr |= {(n, x) for t, x in self.nr if t == o} | {(n, o)}
        return n

    def collapse(self, o: int) -> None:
        """Everything a weak reference could give from the part of `o` is one part, and nothing is known inside."""
        part = [x for x, v in self.W.items() if v == self.W[o] and x not in self.weak]
        for x in part[1:]:
            self._join(self.S, part[0], x)
        inside = set(part)
        self.nr = {(t, x) for t, x in self.nr if not (t in inside and x in inside)}

    def facts(self) -> tuple:
        """What is known about the names, in a form that can be compared."""
        first_s: dict[int, int] = {}
        first_w: dict[int, int] = {}
        names = sorted(self.env)
        ids = {o: k for k, o in enumerate(dict.fromkeys(self.env[n] for n in names))}
        return (tuple((n, ids[self.env[n]], first_s.setdefault(self.S[self.env[n]], len(first_s)),
                       first_w.setdefault(self.W[self.env[n]], len(first_w)), self.env[n] in self.weak) for n in names),
                frozenset((ids[t], ids[x]) for t, x in self.nr if t in ids and x in ids))


def meet(a: State | None, b: State | None) -> State | None:
    """What holds in both (None: that path does not arrive). A name only one of them has holds None in the other."""
    if a is None or b is None:
        return (a or b).copy() if (a or b) is not None else None            # type: ignore[union-attr]
    out = State()
    ids: dict[tuple[int | None, int | None], int] = {}
    for n in sorted(a.env.keys() | b.env.keys()):
        out.env[n] = ids.setdefault((a.env.get(n), b.env.get(n)), len(ids))
    out.S = {o: o for o in ids.values()}
    out.W = {o: o for o in ids.values()}
    for st, k in ((a, 0), (b, 1)):
        for part, new in ((st.S, out.S), (st.W, out.W)):
            seen: dict[int, int] = {}
            for pair, o in ids.items():
                if pair[k] is not None:
                    first = seen.setdefault(part[pair[k]], o)
                    State._join(new, first, o)
        out.weak |= {o for pair, o in ids.items() if pair[k] in st.weak}
    for p, t in ids.items():
        for q, x in ids.items():
            if out.S[t] == out.S[x] and (p[0] is None or q[0] is None or a.apart(p[0], q[0])) \
                    and (p[1] is None or q[1] is None or b.apart(p[1], q[1])) and t != x:
                out.nr.add((t, x))
    return out


@dataclass
class _Fn:
    fn: ir.Function
    entry: State | None = None                      # what every call has in common; names `$0`, `$1`, ... and the parameters
    exit: State | None = None                       # the parameters and the results (`$r0`, ...) at a return
    broken: State | None = None                     # the parameters wherever an exception may leave the function
    caught: set[str] = field(default_factory=set)   # parameters something may newly lead to after the call
    stores: bool = False
    gets: bool = False                              # calls a weak reference
    callers: set[str] = field(default_factory=set)


@dataclass
class Result:
    shown: set[frozenset[str]] = field(default_factory=set)                         # the groups without a cycle
    # group -> (what is stored to, function, the number of the statement, the function's line) of the first store not shown
    why: dict[frozenset[str], tuple[str, str, int | None, int]] = field(default_factory=dict)
    unknown: str | None = None


def analyze(module: ir.Module, groups: list[set[str]], edges: dict[str, set[str]]) -> Result:
    """`groups`: the classes that refer to each other by their types; `edges`: class -> the classes its fields name."""
    res = Result()
    try:
        a = _Analysis(module, [frozenset(g) for g in groups], edges)
        a.run()
    except Unknown as e:
        res.unknown = str(e)
        return res
    res.why = a.why
    res.shown = {g for g in a.groups if g not in a.why}
    return res


class _Analysis:
    def __init__(self, module: ir.Module, groups: list[frozenset[str]], edges: dict[str, set[str]]) -> None:
        self.module = module
        self.groups = groups
        self.classes = {c.name: c for c in module.classes}
        self.group_of = {c: g for g in groups for c in g}
        self.fields = {(c.name, fd.name): fd for c in module.classes for fd in c.field_decls}
        of_interest = set(self.group_of) | {c for c in self.classes if aotweak.target(c) is not None}
        grew = True
        while grew:
            grew = False
            for c, outs in edges.items():
                if c not in of_interest and outs & of_interest:
                    of_interest.add(c)
                    grew = True
        self.of_interest = of_interest
        self.fns = {f.name: _Fn(f) for f in module.functions}
        self.why: dict[frozenset[str], tuple[str, str, int | None, int]] = {}
        self.todo: list[str] = []
        self.has_try = any(isinstance(n, ir.Try) for f in module.functions for s in f.body for n in walk(s))
        self.native = {c.name for c in module.classes if c.native and c.native != aotweak.NATIVE}
        self.threads = bool(self.native)

    # -- the whole program

    def run(self) -> None:
        self._flags()
        for c in self.classes.values():
            if c.has_del and self.fns[f"{c.name}.__del__"].stores:
                raise Unknown(f"`{c.name}.__del__` stores references")
        # what the runtime calls: the target of a thread (from the `run` of its arguments), the action of a barrier
        targets = {n.function for name, f in self.fns.items() if name.partition(".")[0] in self.native
                   for s in f.fn.body for n in walk(s) if isinstance(n, ir.Call) and n.function.partition(".")[0] not in self.native}
        for name, f in self.fns.items():
            if name.partition(".")[0] in self.native:
                continue                            # (its body is the runtime's)
            if MAIN not in self.fns or name == MAIN or name.rpartition(".")[2].startswith("__") and not name.endswith(".__init__") \
                    or name in targets:
                self._enter_worst(f)                # the start of a program, an export, or a method Python calls by itself
        self._settle()
        self.why = {}
        for f in self.fns.values():                 # the facts are final: which stores are shown with them
            if f.entry is not None:                 # (None: nothing calls it)
                _Reader(self, f, final=True).run()

    def _settle(self) -> None:
        steps = 0
        while self.todo:
            steps += 1
            if steps > 60 * len(self.fns) + 1000:
                raise Unknown("the analysis does not settle")
            name = self.todo.pop(0)
            f = self.fns[name]
            r = _Reader(self, f)
            r.run()
            before = (f.exit.facts() if f.exit else None, f.broken.facts() if f.broken else None, set(f.caught))
            f.exit, f.broken = meet(f.exit, r.exit), meet(f.broken, r.broken)
            f.caught |= r.caught
            if before != (f.exit.facts() if f.exit else None, f.broken.facts() if f.broken else None, f.caught):
                for c in sorted(f.callers):
                    if self.fns[c].entry is not None and c not in self.todo:
                        self.todo.append(c)

    def _flags(self) -> None:
        calls: dict[str, set[str]] = {n: set() for n in self.fns}
        for name, f in self.fns.items():
            made = aotweak.maker(name)
            if made is not None or (aotweak.target(name.partition(".")[0]) is not None) or name.partition(".")[0] in self.native:
                f.stores = name.partition(".")[0] in self.native           # (it hands over: `handed`)
                continue
            for s in f.fn.body:
                for n in walk(s):
                    if isinstance(n, ir.Call):
                        if n.function in self.fns:
                            calls[name].add(n.function)
                    elif isinstance(n, ir.New) and f"{n.cls}.__init__" in self.fns:
                        calls[name].add(f"{n.cls}.__init__")
                    if isinstance(n, ir.Call) and n.function.endswith("._tp_get") and aotweak.target(n.function.partition(".")[0]):
                        f.gets = True
                    elif isinstance(n, (ir.FieldSet, ir.ObjListAppend, ir.ListAppend, ir.ListInsert, ir.ListExtend, ir.ListSetSlice,
                                        ir.StoreIndex, ir.ObjListStore, ir.DictListStore, ir.DictStore, ir.DictUpdate,
                                        ir.DictSetDefault, ir.StoreItem)):
                        f.stores = f.stores or self._matters(f.fn, n)
        for name, outs in calls.items():
            for g in outs:
                self.fns[g].callers.add(name)
        grew = True
        while grew:
            grew = False
            for name, outs in calls.items():
                f = self.fns[name]
                for g in outs:
                    if (self.fns[g].stores and not f.stores) or (self.fns[g].gets and not f.gets):
                        f.stores, f.gets, grew = f.stores or self.fns[g].stores, f.gets or self.fns[g].gets, True

    def _matters(self, fn: ir.Function, n) -> bool:
        """Can the store `n` make something of interest refer to something else."""
        if isinstance(n, ir.FieldSet):
            fd = self.fields.get((n.cls, n.field))
            return fd is None or self.interesting(fd.type, fd.cls, fd.kinds)
        if isinstance(getattr(n, "array", None), str):
            t = next((p.type for p in fn.params if p.name == n.array), fn.locals.get(n.array))
            return t is None or t in (Type.OBJ, *_CONTAINERS)
        return True

    def interesting(self, t: Type, cls: str | None, kinds: object) -> bool:
        """May a value of this type lead to an object of a group, or be a weak reference."""
        if t is Type.OBJ or t is Type.OBJ_LIST:
            return cls is None or cls in self.of_interest or cls not in self.classes
        if t in (Type.DICT, Type.DICT_LIST):
            if kinds is None:
                return True
            return any(c in self.of_interest or c not in self.classes for c in _classes_in(kinds))
        return False

    def is_weak(self, t: Type, cls: str | None) -> bool:
        return t is Type.OBJ and aotweak.target(cls) is not None

    def _enter_worst(self, f: _Fn) -> None:
        """Nothing is known about the parameters."""
        st = State()
        for i, p in enumerate(f.fn.params):
            if self.interesting(p.type, getattr(p, "cls", None), getattr(p, "kinds", None)):
                st.env[f"${i}"] = st.env[p.name] = st.make(weak=self.is_weak(p.type, getattr(p, "cls", None)))
        if self.threads:
            st.env[SHARED] = st.make()
        every = list(st.S) if f.fn.params else []
        for o in every[1:]:
            st.join_w(every[0], o)
        if every:
            st.collapse(every[0])
        self.enter(f, st)

    def enter(self, f: _Fn, st: State) -> None:
        """A call with the parameters as in `st`."""
        new = meet(f.entry, st)
        assert new is not None
        if f.entry is None or new.facts() != f.entry.facts():
            f.entry = new
            if f.fn.name not in self.todo:
                self.todo.append(f.fn.name)

    def not_shown(self, groups: list[frozenset[str]], what: str, fn: ir.Function, at: int | None) -> None:
        for g in groups:
            self.why.setdefault(g, (what, fn.name, at, fn.source_line))


def refusals(analysis, program, allowed: set[str], entry: str, declared: dict[tuple[str, str], str]) -> tuple[list[Finding], set[str]]:
    """#735, the owner's decision: an AOT program has no cycle collector, so a class that can form a cycle is an error, unless every field
    that can close the cycle is declared in a module of `allowed`. Fields and not classes: a hierarchy is one class here, and `declared` says
    which class of it a field is from. Returns the errors, and the modules that bring the collector in."""
    from typedpython import resume
    from typedpython.aot.link import owner

    found: list[Finding] = []
    used: set[str] = set()
    bodies = program.bodies()
    for group, (what, fn, at, line) in analysis.cycles.items():
        fields = [(declared.get((c, fd.name), c), fd.name, _held(fd)) for c in sorted(group) for fd in analysis.classes[c].field_decls
                  if _held(fd) in group]
        mods = {c: owner(c) or entry for c, _, _ in fields}
        if set(mods.values()) <= allowed:
            used |= set(mods.values())
            continue
        own = [x for x in fields if mods[x[0]] not in allowed]
        if fn in bodies and at is not None:
            stmts = resume.statements(bodies[fn])
            if 0 <= at < len(stmts):
                line = stmts[at].lineno
        c, _, name = what.strip("`").partition(".")
        if (c, name) in declared:
            what = f"`{declared[c, name]}.{name}`"
        where = f"in `{'__main__' if fn == MAIN else fn}`, line {line}, {what} is given an object that may already lead back to it" if fn else what
        others = "" if len(own) == len(fields) else f" (of these {_list(own)} {'is' if len(own) == 1 else 'are'} yours to change)"
        cls, back, to = own[-1]
        found.append(Finding(program.rel, line, "error", None, "aot/cycle-possible", cls,
                             f"`{cls}` can form a reference cycle through {_list(fields)}{others}: {where}. An AOT program has no cycle "
                             f"collector, so such objects would never be freed. Make the reference that leads back a weak one (for example "
                             f"`{cls}.{back}: \"weakref.ref[{to}] | None\"`), or store an object that is made there and refers to nothing older. "
                             f"Or allow the small cycle collector: `--allow-collector {mods[cls]}`",
                             "__main__" if fn == MAIN else fn or None))
    return found, used


def _list(fields: list[tuple[str, str, str]]) -> str:
    names = [f"`{c}.{f}`" for c, f, _ in fields]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _classes_in(kinds: object):
    if isinstance(kinds, ir.Inst):
        yield kinds.cls
    elif isinstance(kinds, tuple):
        for k in kinds:
            yield from _classes_in(k)


class _Reader:
    """One function, from its entry state to its exit state."""

    def __init__(self, a: _Analysis, f: _Fn, final: bool = False) -> None:
        self.a, self.f, self.fn, self.final = a, f, f.fn, final
        self.at: int | None = None                  # the source statement being read
        self.exit: State | None = None
        self.broken: State | None = None
        self.caught: set[str] = set()
        self.st: State | None = f.entry.copy() if f.entry is not None else None
        self.breaks: list[list[State]] = []
        self.continues: list[list[State]] = []
        self.returns: list[State] = []
        self.tries: list[State | None] = []
        self.params = [f"${i}" for i in range(len(f.fn.params))] + [SHARED]

    def run(self) -> None:
        self.note()
        self.block(self.fn.body)
        if self.st is not None:
            self.returns.append(self.st)
        for st in self.returns:
            self.exit = meet(self.exit, self.only(st, True))

    def only(self, st: State, results: bool) -> State:
        """`st` with the parameters (and results) alone."""
        s = st.copy()
        s.env = {n: o for n, o in s.env.items() if n in self.params or (results and n.startswith("$r"))}
        return s

    def note(self) -> None:
        """An exception may leave from here."""
        if self.st is None:
            return
        if self.tries:
            st = self.st.copy()                     # (the values of the statement itself are gone then)
            st.env = {n: o for n, o in st.env.items() if not n.startswith(("%h", "%c"))}
            self.tries[-1] = meet(self.tries[-1], st)
        self.broken = meet(self.broken, self.only(self.st, False))

    # -- objects

    def store(self, a: int | None, b: int | None, groups: list[frozenset[str]], what: str) -> None:
        """`a` refers to `b` from now on."""
        st = self.st
        if a is None or b is None or st is None:
            return
        if b in st.weak:
            st.join_w(a, b)
            return
        if a in st.weak:
            raise Unknown("a store into a weak reference")
        if not st.apart(b, a) and self.final:
            self.a.not_shown(groups, what, self.fn, self.at)
        for p in self.params:
            o = st.env.get(p)
            if o is not None and not st.apart(b, o):
                self.caught.add(p)
        st.join_s(a, b)
        st.nr = {(t, x) for t, x in st.nr if st.S[t] != st.S[a] or (t, a) in st.nr or (b, x) in st.nr}
        self.note()

    def either(self, a: int | None, b: int | None) -> int | None:
        """One of the two."""
        st = self.st
        if st is None or a is None or b is None or a == b:
            return a if a is not None else b
        o = st.make(weak=a in st.weak)
        if a in st.weak or b in st.weak:
            st.join_w(a, b)
            st.join_w(a, o)
            return o
        out = {x for x in st.S if x != o and st.apart(a, x) and st.apart(b, x)}
        into = {t for t in st.S if t != o and st.apart(t, a) and st.apart(t, b)}
        st.join_s(a, b)
        st._join(st.S, a, o)
        st.join_w(a, o)
        st.nr |= {(o, x) for x in out} | {(t, o) for t in into}
        return o

    def groups_of(self, cls: str | None) -> list[frozenset[str]]:
        """The groups an item of class `cls` can close a cycle of."""
        if cls is None:
            return self.a.groups
        g = self.a.group_of.get(cls)
        return [g] if g is not None else []

    def groups_in(self, name: str) -> list[frozenset[str]]:
        """The same for an item of the list `name`."""
        p = next((p for p in self.fn.params if p.name == name), None)
        cls = getattr(p, "cls", None) or (self.fn.local_classes.get(name) or (None,))[0]
        return self.groups_of(cls if cls in self.a.classes else None)

    # -- calls

    def call(self, name: str, args: list[int | None], params: tuple) -> list[int | None]:
        """The effect of a call, and its results."""
        st = self.st
        assert st is not None
        f = self.a.fns[name]
        given: dict[object, int] = {i: o for i, o in enumerate(args) if o is not None}
        for i, o in list(given.items()):
            if not self.a.interesting(params[i].type, getattr(params[i], "cls", None), getattr(params[i], "kinds", None)):
                raise Unknown(f"an argument of `{name}` is not of its parameter's type")
        if f.gets and f.stores:
            for o in given.values():
                st.collapse(o)
        if SHARED in st.env:
            given["E"] = st.env[SHARED]
        entry = State()
        entry.S, entry.W, entry.nr, entry.weak = dict(st.S), dict(st.W), set(st.nr), set(st.weak)
        for i, o in given.items():
            entry.env[f"${i}"] = o
            if i != "E":
                entry.env[params[i].name] = o       # type: ignore[index]
        self.a.enter(f, entry)
        if f.broken is not None and (self.tries or self.a.has_try):
            keep = self.st
            self.st = st.copy()
            self._effect(f, f.broken, given)
            self.note()
            self.st = keep
        if f.exit is None:                          # it does not return (or is not read yet)
            self.st = None
            return []
        return self._effect(f, f.exit, given)

    def _effect(self, f: _Fn, out: State, given: dict[object, int]) -> list[int | None]:
        st = self.st
        assert st is not None
        old = st.copy()
        strong = {i: o for i, o in given.items() if o not in st.weak}
        parts = {old.S[o] for o in strong.values()}
        by_out: dict[int, list[int]] = {}           # a part of the callee -> the arguments in it
        by_out_w: dict[int, int] = {}
        for i, o in given.items():
            x = out.env.get(f"${i}")
            if x is None:
                continue
            if i in strong:
                by_out.setdefault(out.S[x], []).append(o)
            if f.stores:
                st.join_w(by_out_w.setdefault(out.W[x], o), o)
        for os in by_out.values() if f.stores else ():
            for o in os[1:]:
                st.join_s(os[0], o)
        arg_of = {o: i for i, o in strong.items()}
        safe = {o for o in arg_of if not any(f"${i}" in f.caught for i, x in strong.items() if x == o)}     # nothing new leads to it
        if f.stores:
            def stays(t: int, x: int) -> bool:
                if t in arg_of and x in arg_of and arg_of[t] != arg_of[x]:
                    i, j = out.env.get(f"${arg_of[t]}"), out.env.get(f"${arg_of[x]}")
                    if i is not None and j is not None and out.apart(i, j):
                        return True
                if old.S[t] not in parts or all(old.apart(o, x) for o in strong.values()):
                    return True
                return x in safe

            st.nr = {(t, x) for t, x in st.nr if stays(t, x)}
            for p in self.params:
                x = old.env.get(p)
                if x is not None and x not in safe and not all(old.apart(o, x) for o in strong.values()):
                    self.caught.add(p)
        results: list[int | None] = []
        count = 1 + max((int(n[2:]) for n in out.env if n.startswith("$r")), default=-1)
        made: dict[int, int] = {}                   # an object of the callee -> here
        for k in range(count):
            x = out.env.get(f"$r{k}")
            if x is None:
                results.append(None)
                continue
            if x in made:
                results.append(made[x])
                continue
            weak = x in out.weak
            o = st.make(weak=weak)
            made[x] = o
            for i, a in given.items():
                if (z := out.env.get(f"${i}")) is not None and out.W[z] == out.W[x]:
                    st.join_w(a, o)
            for z, a in made.items():
                if out.W[z] == out.W[x]:
                    st.join_w(a, o)
            if not weak:
                if near := by_out.get(out.S[x]):
                    like = near[0]
                    for a in near[1:]:
                        st.join_s(like, a)
                    here = [y for y in st.S if y != o and st.S[y] == st.S[like]]
                    st._join(st.S, like, o)
                    for y in here:
                        i = arg_of.get(y)
                        z = out.env.get(f"${i}") if i is not None else next((p for p, q in made.items() if q == y), None)
                        if z is not None:
                            if out.apart(x, z):
                                st.nr.add((o, y))
                            if out.apart(z, x):
                                st.nr.add((y, o))
                        if y in old.S and not f.gets and all(old.apart(g, y) for g in strong.values()):
                            st.nr.add((o, y))       # what it was given does not lead there
                by_out.setdefault(out.S[x], []).append(o)
            if f.gets and not weak:
                st.collapse(o)
            results.append(o)
        self.note()
        return results

    # -- expressions

    def ev(self, e: ir.Expr | None) -> int | None:
        """Run `e`; the object it gives (None: None, or nothing of interest)."""
        if e is None or self.st is None:
            return None
        if isinstance(e, ir.Local):
            return self.st.env.get(e.name)
        if isinstance(e, ir.Const):
            return None
        if isinstance(e, ir.FieldGet):
            o = self.ev(e.obj)
            fd = self.a.fields.get((e.cls, e.field))
            if o is None or self.st is None or (fd is not None and not self.a.interesting(fd.type, fd.cls, fd.kinds)):
                return None
            return self.st.below(o, fd is not None and self.a.is_weak(fd.type, fd.cls))
        if isinstance(e, ir.New):
            args = self.evs(*e.args)
            if self.st is None:
                return None
            if e.cls in self.a.native:
                return self.handed(args, e.cls in self.a.of_interest)
            o = self.st.make(weak=aotweak.target(e.cls) is not None) if e.cls in self.a.of_interest else None
            init = f"{e.cls}.__init__"
            if init in self.a.fns:
                self.call(init, [o, *args], self.a.fns[init].fn.params)
            elif any(x is not None for x in args):
                raise Unknown(f"`{e.cls}` has no `__init__` to read")
            return o if self.st is not None else None
        if isinstance(e, ir.Call):
            return self._call(e)[0]
        if isinstance(e, (ir.And, ir.Or)):
            self.ev(e.left)
            before = self.st.copy() if self.st is not None else None
            self.ev(e.right)
            self.st = meet(before, self.st)
            return None
        if isinstance(e, ir.Cond):
            return self._cond(e)
        if isinstance(e, ir.ObjListDisplay) or isinstance(e, ir.DictListDisplay):
            xs = self.evs(*e.elements)
            return self._container([(x, getattr(e, "cls", None)) for x in xs])
        if isinstance(e, ir.DictDisplay):
            xs = self.evs(*(x for k, v in zip(e.keys, e.values) for x in (k, v)))[1::2]
            cls = ir.dict_vcls(e.kinds)
            return self._container([(x, cls) for x in xs]) if self.a.interesting(Type.DICT, None, e.kinds) else None
        if isinstance(e, _ITEMS_OF):
            return self._item(self.evs(e.value, e.index)[0], getattr(e, "cls", None))
        if isinstance(e, ir.ListPop):
            self.ev(e.index)
            return self._item(self.named(e.array), None) if self.st is not None else None
        if isinstance(e, (ir.DictGet, ir.DictPop, ir.DictSetDefault)):
            d, _, x = self.evs(e.dict, e.key, e.default)
            if isinstance(e, ir.DictSetDefault):
                self.store(d, x, self.groups_of(e.cls), "an item of a dict")
            return self.either(self._item(d, e.cls), x) if self.st is not None else None
        if isinstance(e, (ir.ListConcat, ir.ListSlice, ir.ListRepeat, ir.DictCopy, ir.DictView)):
            names = [getattr(e, n) for n in ("left", "right", "src") if isinstance(getattr(e, n, None), str)]
            xs = self.evs(*_children(e))
            xs += [self.named(n) for n in names]
            if self.st is None or all(x is None for x in xs):
                return None
            if isinstance(e, ir.DictView):
                return xs[0]                        # a view is the dict
            return self._container([(self._item(x, None), None) for x in xs if x is not None])
        if isinstance(e, (ir.CallObject, ir.Global, ir.GetAttr, ir.GetItem, ir.ExcObj)):
            if isinstance(e, ir.ExcObj) and e.cls not in self.a.of_interest:
                return None
            raise Unknown(f"`{type(e).__name__}` in `{self.fn.name}`")
        got = [self.ev(x) for x in _children(e)]
        if e.type in (Type.OBJ, *_CONTAINERS) and any(x is not None for x in got) \
                and not isinstance(e, (ir.FString, ir.FormatField, ir.Format, ir.BuildString)):
            if isinstance(e, ir.CheckExact):
                return got[0]
            raise Unknown(f"`{type(e).__name__}` in `{self.fn.name}`")
        return None

    def handed(self, args: list[int | None], gives: bool) -> int | None:
        """`args` go to the runtime's threads, locks and queues: another thread may have them from now on."""
        st = self.st
        assert st is not None
        e = st.env[SHARED]
        for o in args:
            if o is not None:
                st.join_w(e, o)
                if o not in st.weak:
                    st.join_s(e, o)
        for p in self.params[:-1]:
            if (o := st.env.get(p)) is not None and st.S[o] == st.S[e]:
                self.caught.add(p)
        self.note()
        return st.make(e) if gives else None

    def evs(self, *exprs: ir.Expr | None) -> list[int | None]:
        """Several expressions in order, each value kept while the next ones run (`meet` numbers the objects anew)."""
        names = [self._hold(self.ev(e)) for e in exprs]
        return [self._release(n) for n in names]

    def named(self, name: str) -> int | None:
        return self.st.env.get(name) if self.st is not None else None

    def _item(self, o: int | None, cls: str | None) -> int | None:
        if o is None or self.st is None or (cls is not None and cls in self.a.classes and cls not in self.a.of_interest):
            return None
        return self.st.below(o, aotweak.target(cls) is not None)

    def _container(self, items: list[tuple[int | None, str | None]]) -> int | None:
        if self.st is None:
            return None
        o = self.st.make()
        for x, cls in items:
            self.store(o, x, self.groups_of(cls), "an item of a container")
        return o

    def _cond(self, e: ir.Cond) -> int | None:
        self.ev(e.cond)
        start = self.st.copy() if self.st is not None else None
        outs: list[State | None] = []
        for x in (e.then, e.orelse):
            self.st = start.copy() if start is not None else None
            o = self.ev(x)
            if self.st is not None:
                self.st.env.pop("%c", None)
                if o is not None:
                    self.st.env["%c"] = o
            outs.append(self.st)
        self.st = meet(outs[0], outs[1])
        return self.st.env.pop("%c", None) if self.st is not None else None

    def _call(self, e: ir.Call) -> list[int | None]:
        got = self.evs(*e.args)
        st = self.st
        if st is None:
            return [None]
        if (c := aotweak.maker(e.function)) is not None:
            if got[0] is None:
                return [None]
            b = st.make(weak=True)
            st.join_w(got[0], b)
            return [b]
        owner, _, method = e.function.partition(".")
        if method == "_tp_get" and aotweak.target(owner) is not None:
            if got[0] is None:
                return [None]
            o = st.make()
            st.join_w(got[0], o)
            st.collapse(o)
            return [o]
        if owner in self.a.native:
            f = self.a.fns.get(e.function)
            t = f.fn.returns if f is not None else Type.OBJ
            return [self.handed(got, t in (Type.OBJ, *_CONTAINERS))]
        if e.function not in self.a.fns:
            if any(x is not None for x in got):
                raise Unknown(f"a call of `{e.function}`")
            return [None]
        return self.call(e.function, got, self.a.fns[e.function].fn.params) or [None]

    _held = 0

    def _hold(self, o: int | None) -> str | None:
        """A hidden name for a value, so that it lives through `meet`."""
        if o is None:
            return None
        _Reader._held += 1
        name = f"%h{_Reader._held}"
        assert self.st is not None
        self.st.env[name] = o
        return name

    def _release(self, name: str | None) -> int | None:
        return self.st.env.pop(name, None) if name is not None and self.st is not None else None

    # -- statements

    def block(self, body: tuple[ir.Stmt, ...]) -> None:
        for s in body:
            if self.st is None:
                return
            if s.stmt is not None:
                self.at = s.stmt
            self.stmt(s)
            self.sweep()

    def sweep(self) -> None:
        """Forget the objects no name holds."""
        st = self.st
        if st is None:
            return
        live = set(st.env.values())
        if len(live) != len(st.S):
            st.S = {o: v for o, v in st.S.items() if o in live}
            st.W = {o: v for o, v in st.W.items() if o in live}
            st.nr = {(t, x) for t, x in st.nr if t in live and x in live}
            st.weak &= live

    def bind(self, name: str, o: int | None) -> None:
        assert self.st is not None
        self.st.env.pop(name, None)
        if o is not None:
            self.st.env[name] = o

    def stmt(self, s: ir.Stmt) -> None:
        st = self.st
        assert st is not None
        if isinstance(s, ir.Assign):
            o = self.ev(s.value)
            if self.st is not None:
                self.bind(s.target, o)
                self.note()
        elif isinstance(s, ir.Unpack):
            got = self._call(s.call)
            if self.st is not None:
                for k, t in enumerate(s.targets):
                    self.bind(t, got[k] if k < len(got) else None)
                self.note()
        elif isinstance(s, ir.FieldSet):
            o, v = self.evs(s.obj, s.value)
            fd = self.a.fields.get((s.cls, s.field))
            g = self.a.group_of.get(s.cls)
            held = _held(fd)
            groups = [g] if g is not None and (held is None or held in g) else []
            self.store(o, v, groups, f"`{s.cls}.{s.field}`")
        elif isinstance(s, (ir.ListAppend, ir.ListInsert, ir.StoreIndex, ir.ObjListStore, ir.DictListStore)):
            v = self.evs(s.value, getattr(s, "index", None))[0]
            self.store(self.named(s.array), v, self.groups_in(s.array), "an item of a list")
        elif isinstance(s, ir.ObjListAppend):
            o, v = self.evs(s.obj, s.value)
            self.store(o, v, self.a.groups, "an item of a list")
        elif isinstance(s, (ir.ListExtend, ir.ListSetSlice)):
            for x in _children(s):
                self.ev(x)
            if self.st is not None:
                self.store(self.named(s.array), self._item(self.named(s.other), None), self.groups_in(s.array), "an item of a list")
        elif isinstance(s, ir.DictStore):
            v, o, _ = self.evs(s.value, s.dict, s.key)
            self.store(o, v, self.a.groups, "an item of a dict")
        elif isinstance(s, ir.DictUpdate):
            d, o = self.evs(s.dict, s.other)
            if self.st is not None:
                self.store(d, self._item(o, None), self.a.groups, "an item of a dict")
        elif isinstance(s, ir.DictPopItem):
            o = self.ev(s.dict)
            for name, kind in ir.dict_bound(s):
                self.bind(str(name), self._item(o, None) if self._inst(kind) else None)
        elif isinstance(s, ir.Return):
            o = self.ev(s.value)
            self._return([o])
        elif isinstance(s, ir.ReturnTuple):
            self._return(self.evs(*s.values))
        elif isinstance(s, ir.If):
            self.ev(s.cond)
            start = self.st.copy() if self.st is not None else None
            self.block(s.then)
            then, self.st = self.st, start
            self.block(s.orelse)
            self.st = meet(then, self.st)
        elif isinstance(s, (ir.While, ir.ForRange, ir.ForStr, ir.ForObjList, ir.ForDict, ir.ForDictList)):
            self._loop(s)
        elif isinstance(s, (ir.Break, ir.Continue)):
            (self.breaks if isinstance(s, ir.Break) else self.continues)[-1].append(st)
            self.st = None
        elif isinstance(s, ir.Try):
            self._try(s)
        elif isinstance(s, (ir.Raise, ir.Reraise, ir.SysExit)):
            for x in _children(s):
                if self.ev(x) is not None:
                    raise Unknown(f"an exception that holds an object, in `{self.fn.name}`")
            self.note()
            self.st = None
        elif isinstance(s, (ir.StoreItem, ir.ForObj)):
            raise Unknown(f"`{type(s).__name__}` in `{self.fn.name}`")
        else:                                       # no other statement makes an object refer to another
            for x in _children(s):
                self.ev(x)

    @staticmethod
    def _inst(kind: object) -> bool:
        return isinstance(kind, (ir.Inst, tuple)) or kind in (Type.OBJ, *_CONTAINERS)

    def _return(self, got: list[int | None]) -> None:
        if self.st is not None:
            for k, o in enumerate(got):
                self.bind(f"$r{k}", o)
            self.returns.append(self.st)
            self.st = None

    def _loop(self, s) -> None:
        it = None
        if isinstance(s, ir.ForRange):
            self.ev(s.start)
            self.ev(s.stop)
        elif not isinstance(s, ir.While):
            o = self.ev(s.value)                    # the loop holds what it runs over
            it = f"%it{id(s)}"
            if self.st is not None:
                self.bind(it, o)
        head = self.st
        last = None
        leaving: State | None = None
        for _ in range(200):
            if head is None:
                break
            facts = head.facts()
            if facts == last:
                break
            last = facts
            self.st = head.copy()
            self.breaks.append([])
            self.continues.append([])
            if isinstance(s, ir.While):
                self.ev(s.cond)
            leaving = self.st.copy() if self.st is not None else None
            if it is not None and self.st is not None:
                o = self.st.env.get(it)
                if isinstance(s, ir.ForDict):
                    for name, kind in ir.dict_bound(s):
                        self.bind(str(name), self._item(o, kind.cls if isinstance(kind, ir.Inst) else None) if self._inst(kind) else None)
                elif not isinstance(s, ir.ForStr):
                    self.bind(s.var, self._item(o, None))
            self.block(s.body)
            end = self.st
            for c in self.continues.pop():
                end = meet(end, c)
            for b in self.breaks.pop():
                leaving = meet(leaving, b)
            head = meet(head, end)
        else:
            raise Unknown("a loop does not settle")
        self.st = leaving
        self._release(it)

    def _try(self, s: ir.Try) -> None:
        marks = [(out, len(out)) for out in (self.returns, *(self.breaks[-1:]), *(self.continues[-1:]))]
        self.tries.append(self.st.copy() if self.st is not None else None)
        outer = self.tries
        self.block(s.body)
        self.block(s.orelse)
        failed = self.tries.pop()
        if s.final:
            self.tries.append(failed.copy() if failed is not None else None)
        after = self.st
        for h in s.handlers:
            self.st = failed.copy() if failed is not None else None
            self.block(h.body)
            after = meet(after, self.st)
        if outer and not s.final:                   # an exception no handler takes
            outer[-1] = meet(outer[-1], failed)
        if s.final:
            failed = self.tries.pop()
            for out, n in marks:                    # a jump out of the statement runs `finally` first
                if len(out) > n:
                    st: State | None = None
                    for x in out[n:]:
                        st = meet(st, x)
                    del out[n:]
                    self.st = st
                    self.block(s.final)
                    if self.st is not None:
                        out.append(self.st)
            self.st = failed
            self.block(s.final)
            self.note()
            self.st = after
            self.block(s.final)
        else:
            self.st = after


def _held(fd: ir.FieldDecl | None) -> str | None:
    if fd is None:
        return None
    return ir.dict_vcls(fd.kinds) if fd.type is Type.DICT else fd.cls


def _children(n):
    return [x for x in children(n) if isinstance(x, ir.Expr)]
