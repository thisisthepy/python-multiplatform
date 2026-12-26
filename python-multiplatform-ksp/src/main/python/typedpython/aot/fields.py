"""AOT mode: every field of a class is assigned before anything can read it (#701; the rule approved by the leader
2026-12-23, not owner-confirmed).

CPython raises AttributeError for a field nothing assigned. An AOT object has a slot for each field, and a read of one
that was never stored gave 0 or followed a null pointer. A check at each read would cost every program, so a class is
refused (`aot/unset-field`) unless its `__init__`

* assigns every field on every path that returns (a path that raises makes no object, so it is not asked), and
* neither reads a field nor lets `self` out (as an argument, a value, a stored object) while one is unassigned.

A method called on `self` in `__init__` is followed: what it assigns on each path that returns counts, and what it reads
is checked. A field with a value in the class body has that value, and a field nothing in the program reads is not asked
about (a library exports its fields, so there each one is). The base of an exception class is already copied into it
(aotexc.py), so an inherited field is one of the class; other inheritance is refused elsewhere.

The analysis is on the syntax tree: a set of the assigned fields per point, joined by intersection. A loop body may run
no time; the body of a `try` may stop anywhere.
"""
from __future__ import annotations

import ast
from collections.abc import Callable

State = "frozenset[str] | None"         # the fields assigned; None: the point is not reached
Report = Callable[[int, str, str], None]        # (line, name, message)
_HIDDEN = "_tp"                         # the classes and marker calls the AOT passes write themselves


def _join(a: State, b: State) -> State:
    return b if a is None else a if b is None else a & b


def check(classes: list[ast.ClassDef], tree: ast.Module, report: Report, library: bool = False) -> None:
    read = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Load)}
    read |= {n.target.attr for n in ast.walk(tree) if isinstance(n, ast.AugAssign) and isinstance(n.target, ast.Attribute)}
    for c in classes:
        if not c.name.startswith(_HIDDEN):
            _Class(c, None if library else read, report).run()


class _Class:
    def __init__(self, c: ast.ClassDef, read: set[str] | None, report: Report) -> None:
        self.c, self.report = c, report
        self.methods = {s.name: s for s in c.body if isinstance(s, ast.FunctionDef) and s.args.args}
        declared: dict[str, int] = {}
        valued: set[str] = set()
        for s in c.body:
            if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name):
                declared.setdefault(s.target.id, s.lineno)
                if s.value is not None:
                    valued.add(s.target.id)
            elif isinstance(s, ast.Assign):
                valued |= {t.id for t in s.targets if isinstance(t, ast.Name)}
        for m in self.methods.values():
            for n in ast.walk(m):
                if isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Store) and isinstance(n.value, ast.Name) \
                        and n.value.id == m.args.args[0].arg:
                    declared.setdefault(n.attr, n.lineno)
        self.lines = {f: n for f, n in declared.items() if f not in valued and not f.startswith(_HIDDEN)}
        self.asked = frozenset(f for f in self.lines if read is None or f in read)
        self.found: set[tuple[int, str]] = set()
        self.active: list[str] = []             # the methods being followed

    def run(self) -> None:
        init = self.methods.get("__init__")
        if init is not None and [a.arg for a in init.args.args[1:]] == ["_tpk"]:
            return                              # a hierarchy as one class: checked class by class (inherit.py)
        if not self.asked or init is None:
            return                              # (without `__init__` a class with fields is not constructed: aot/call)
        self.follow(init, frozenset())

    def refuse(self, line: int, field: str, what: str) -> None:
        if (line, field) not in self.found:
            self.found.add((line, field))
            self.report(line, f"{self.c.name}.{field}", f"{what} the field `{field}` of `{self.c.name}` (declared at line "
                        f"{self.lines[field]}) is assigned. Fix: assign it on every path of `__init__`, before it is read (a "
                        "field that gets its value after construction needs a first value there, `self." f"{field} = ...`): "
                        "CPython raises AttributeError for a field that was never assigned, which an AOT object cannot tell")

    # -- one method, from the state its caller has

    def follow(self, fn: ast.FunctionDef, state: State) -> State:
        """The state after `fn(self, ...)`."""
        if fn.name in self.active or state is None:
            return state                        # (a recursive call: what it adds is not counted)
        self.active.append(fn.name)
        outer = getattr(self, "frame", None)
        self.frame = _Frame(fn.args.args[0].arg)
        end = self.block(fn.body, state)
        returns = self.frame.returns + ([(fn.lineno, end)] if end is not None else [])
        self.frame = outer
        self.active.pop()
        if not self.active:                     # `__init__` itself: the object is made here
            for line, s in returns:
                for f in sorted(self.asked - s, key=self.lines.__getitem__):
                    self.refuse(line, f, f"`{self.c.name}.__init__` can " + ("reach its end" if line == fn.lineno else
                                                                          "return here") + " before")
        out: State = None
        for _, s in returns:
            out = _join(out, s)
        return out

    def block(self, body: list[ast.stmt], state: State) -> State:
        for s in body:
            if state is None:
                return None
            state = self.stmt(s, state)
        return state

    def stmt(self, s: ast.stmt, st: State) -> State:
        assert st is not None
        fr = self.frame
        if isinstance(s, ast.Assign):
            if isinstance(s.value, ast.Name) and s.value.id == fr.name and all(self.own(t) for t in s.targets):
                st = st | {t.attr for t in s.targets}       # `self.next = self`  # type: ignore[attr-defined]
                self.escapes(s.value, st)       # (a read through it sees the other fields)
                return st
            st = self.expr(s.value, st)
            for t in s.targets:
                st = self.store(t, st)
            return st
        if isinstance(s, ast.AnnAssign):
            return st if s.value is None else self.store(s.target, self.expr(s.value, st))
        if isinstance(s, ast.AugAssign):
            if self.own(s.target):
                self.read(s.target, st)                                     # type: ignore[arg-type]
                return self.store(s.target, self.expr(s.value, st))
            return self.expr(s.value, self.expr(s.target, st))
        if isinstance(s, ast.Return):
            if s.value is not None:
                st = self.expr(s.value, st)
            if st is not None:
                fr.returns.append((s.lineno, st))
            return None
        if isinstance(s, ast.Raise):
            for e in (s.exc, s.cause):
                if e is not None:
                    st = self.expr(e, st)
            return None
        if isinstance(s, ast.If):
            st = self.expr(s.test, st)
            if isinstance(s.test, ast.Constant):
                return self.block(s.body if s.test.value else s.orelse, st)
            return _join(self.block(s.body, st), self.block(s.orelse, st))
        if isinstance(s, (ast.While, ast.For)):
            forever = isinstance(s, ast.While) and isinstance(s.test, ast.Constant) and bool(s.test.value)
            st = self.expr(s.test if isinstance(s, ast.While) else s.iter, st)
            fr.breaks.append(None)
            self.block(s.body, self.store(s.target, st) if isinstance(s, ast.For) else st)
            out = fr.breaks.pop()
            return out if forever else _join(self.block(s.orelse, st), out)
        if isinstance(s, ast.Break):
            fr.breaks[-1] = _join(fr.breaks[-1], st)
            return None
        if isinstance(s, ast.Continue):
            return None
        if isinstance(s, (ast.Try, ast.TryStar)):
            return self.try_(s, st)
        if isinstance(s, ast.With):
            for i in s.items:
                st = self.expr(i.context_expr, st)
            return _join(self.block(s.body, st), st)        # (`__exit__` may swallow an exception of the body)
        if isinstance(s, ast.Expr) and isinstance(s.value, ast.Call) and ast.unparse(s.value.func) == "sys.exit":
            self.expr(s.value, st)
            return None
        for e in ast.iter_child_nodes(s):
            if isinstance(e, ast.expr):
                st = self.expr(e, st)
        return st

    def try_(self, s: ast.Try | ast.TryStar, st: State) -> State:
        fr = self.frame
        first, loops = len(fr.returns), list(fr.breaks)
        out = self.block(s.body, st)
        out = self.block(s.orelse, out)
        for h in s.handlers:
            out = _join(out, self.block(h.body, st))
        if s.finalbody:
            # it runs from any point of the body: what it assigns from there is assigned on every way out of it
            left = len(fr.returns)
            after = self.block(s.finalbody, st)
            if after is None:                   # it never ends normally, so nothing leaves the `try` but through it
                del fr.returns[first:left]
                fr.breaks[:] = loops
                return None
            gained = after - st                                             # type: ignore[operator]
            fr.returns[first:left] = [(n, r | gained) for n, r in fr.returns[first:left]]
            out = None if out is None else out | gained
        return out

    # -- expressions, in the order they are evaluated

    def own(self, e: ast.AST) -> bool:
        return isinstance(e, ast.Attribute) and isinstance(e.value, ast.Name) and e.value.id == self.frame.name

    def read(self, e: ast.Attribute, st: State) -> None:
        if st is not None and e.attr in self.asked and e.attr not in st:
            self.refuse(e.lineno, e.attr, f"`{ast.unparse(e)}` is read before")

    def store(self, t: ast.expr, st: State) -> State:
        if st is None:
            return None
        if self.own(t):
            return st | {t.attr}                                            # type: ignore[attr-defined]
        if isinstance(t, (ast.Tuple, ast.List)):
            for e in t.elts:
                st = self.store(e, st)
            return st
        if isinstance(t, ast.Starred):
            return self.store(t.value, st)
        return st if isinstance(t, ast.Name) else self.children(t, st)

    def children(self, e: ast.AST, st: State) -> State:
        for c in ast.iter_child_nodes(e):
            if isinstance(c, (ast.expr, ast.keyword)):
                st = self.expr(c.value if isinstance(c, ast.keyword) else c, st)
        return st

    def expr(self, e: ast.expr, st: State) -> State:
        if st is None:
            return None
        if isinstance(e, ast.Call):
            f = e.func
            if isinstance(f, ast.Name) and f.id.startswith(_HIDDEN):
                for a in e.args:                # (a marker of aotexc.py: its `self` is not let out)
                    if not (isinstance(a, ast.Name) and a.id == self.frame.name):
                        st = self.expr(a, st)
                return st
            m = self.methods.get(f.attr) if self.own(f) else None           # type: ignore[attr-defined]
            if m is None:
                return self.children(e, st)
            for a in (*e.args, *[k.value for k in e.keywords]):
                st = self.expr(a, st)
            return self.follow(m, st)
        if self.own(e):
            if e.attr in self.methods:                                      # type: ignore[attr-defined]
                self.escapes(e, st)             # (a bound method holds `self`)
            self.read(e, st)                                                # type: ignore[arg-type]
            return st
        if isinstance(e, ast.Name):
            if e.id == self.frame.name:
                self.escapes(e, st)
            return st
        if isinstance(e, ast.BoolOp):
            st = self.expr(e.values[0], st)
            rest = st
            for v in e.values[1:]:              # (may not be evaluated: read, but nothing it assigns counts)
                rest = self.expr(v, rest)
            return st
        if isinstance(e, ast.IfExp):
            st = self.expr(e.test, st)
            return _join(self.expr(e.body, st), self.expr(e.orelse, st))
        if isinstance(e, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            st = self.expr(e.generators[0].iter, st)
            inner = st
            for i, g in enumerate(e.generators):
                for x in ([g.iter] if i else []) + g.ifs:
                    inner = self.expr(x, inner)
            for x in ([e.key, e.value] if isinstance(e, ast.DictComp) else [e.elt]):
                inner = self.expr(x, inner)
            return st
        return self.children(e, st)

    def escapes(self, e: ast.expr, st: State) -> None:
        if st is not None:
            for f in sorted(self.asked - st, key=self.lines.__getitem__):
                self.refuse(e.lineno, f, f"`{self.frame.name}` is used as a value (another function can read its fields) "
                            "before")


class _Frame:
    """One method being followed: the name of its `self`, the states at its returns, and at the breaks of its loops."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.returns: list[tuple[int, frozenset[str]]] = []
        self.breaks: list[State] = []
