"""AOT mode: a module-level list that is only read (#443, in 1.0 by the leader's decision of 2026-12-23; this form of it is an
agent proposal).

    NAMES = ["a", "b"]                   def tplist5_NAMES() -> list[str]:
                                             return ["a", "b"]
    def f(i: int) -> str:                def f(i: int) -> str:
        return NAMES[i]                      NAMES: list[str] = tplist5_NAMES(); return NAMES[i]

`join` rewrites the source before the other passes read it. The emitter makes the list at the first call of such a function and
gives the same object every time (`emit.py`, `once`), so `NAMES is NAMES` holds and a read costs no copy. When it is made cannot
be seen: its value is a display of constants, such a display times a constant, or a comprehension of int arithmetic over
`range`, which neither raise nor run code of the program.

A program that may change the list is refused at the place that may: a store, `del`, a method that changes it, and everything that
lets it out to where it could be changed (returned, stored, held in a container). It may be passed to a function or a method of
the program whose parameter is only read by the same rule, and bound to a local name. A row of a list of lists counts as the list.

A program with threads had module-level lists before this: `aotthreads.slots` passes an annotated one to every function that uses
it, and there it may change. Such a program is left as it is. Only where that way refuses a use (a method reads the list, a
reader has a default) are the lists that are only read taken here, and the others stay with it.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

from typedpython import aotthreads, frontend
from typedpython.aot import inherit
from typedpython.aot.link import Linked, _lines
from typedpython.aotcheck import Finding, finalizer_classes, makes_finalizable

PREFIX = "tplist"
_SCALARS = ("int", "float", "bool", "str")
_READS = frozenset({"index", "count"})
_CHANGES = frozenset({"append", "extend", "insert", "pop", "remove", "clear", "sort", "reverse"})
_ANY_DEPTH = frozenset({"len", "print", "str", "repr", "bool"})
_FLAT = frozenset({"sum", "min", "max", "sorted", "enumerate", "zip", "reversed", "any", "all", "list", "tuple", "set"})
_ARITHMETIC = (ast.Add, ast.Sub, ast.Mult, ast.BitAnd, ast.BitOr, ast.BitXor)


def maker(name: str) -> str:
    return f"{PREFIX}{len(name)}_{name}"


class _No(Exception):
    pass


def join(entry: Path, linked: Linked | None) -> Linked | None:
    """The source with each module-level list as the function that makes it, or `linked` when the program has none."""
    path = Path(entry).resolve()
    try:
        source = path.read_text(encoding="utf-8") if linked is None else linked.source
        tree = ast.parse(source, filename=str(path))
    except (OSError, SyntaxError, ValueError):
        return linked                           # (`program.analyze` reports it)
    finalizers = finalizer_classes(tree.body)   # (a list of objects with `__del__`: `aot/del-global`)
    lists = [s for s in tree.body if _binds_list(s) and not makes_finalizable(s.value, finalizers)]     # type: ignore[attr-defined]
    slots: set[str] = set()                     # (the lists the threads tier can hold)
    if lists and (got := aotthreads.module_slots(tree)) is not None:
        slots = got[0]
        rebound = {x for n in ast.walk(tree) if isinstance(n, ast.Global) for x in n.names}         # (refused there)
        lists = [s for s in lists if _name(s) not in (slots if got[1] else slots & rebound)]
    base = linked if linked is not None else Linked(source, [], [(path.name, i + 1) for i in range(len(_lines(source)))])
    while lists:
        out = _Lists(tree, base, lists).run()
        left = {f.name for f in out.findings} & slots
        if not left:
            return out
        lists = [s for s in lists if _name(s) not in left]
    return linked


def _name(s: ast.stmt) -> str:
    return s.targets[0].id if isinstance(s, ast.Assign) else s.target.id        # type: ignore[attr-defined]


def _binds_list(s: ast.stmt) -> bool:
    if isinstance(s, ast.Assign) and len(s.targets) == 1 and isinstance(s.targets[0], ast.Name):
        v = s.value
    elif isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name) and s.value is not None:
        v = s.value
    else:
        return False
    return isinstance(v, (ast.List, ast.ListComp)) or isinstance(v, ast.BinOp) and isinstance(v.op, ast.Mult) \
        and (isinstance(v.left, ast.List) or isinstance(v.right, ast.List))


class _Lists:
    def __init__(self, tree: ast.Module, linked: Linked, lists: list[ast.stmt]) -> None:
        self.tree, self.linked, self.lists = tree, linked, lists
        self.findings: list[Finding] = []
        self.functions = {s.name: s for s in tree.body if isinstance(s, ast.FunctionDef)}
        self.classes = {s.name: s for s in tree.body if isinstance(s, ast.ClassDef)}
        self.methods: dict[str, list[ast.FunctionDef]] = {}
        for c in self.classes.values():
            for m in c.body:
                if isinstance(m, ast.FunctionDef):
                    self.methods.setdefault(m.name, []).append(m)
        self.parents = {id(c): n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}
        self.seen: set[tuple[int, str, int]] = set()

    def error(self, line: int, name: str, message: str, rule: str = "aot/module-list") -> None:
        f = self.linked.original(Finding("", line, "error", None, rule, name, message, None))
        if f not in self.findings:
            self.findings.append(f)

    def run(self) -> Linked:
        consts: dict[str, int | float | bool] = {}
        types: dict[str, str] = {}
        bound: dict[str, int] = {}
        for s in self.tree.body:
            for n in ast.walk(s) if not isinstance(s, (ast.FunctionDef, ast.ClassDef, ast.If)) else ():
                if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                    bound[n.id] = bound.get(n.id, 0) + 1
            if s in self.lists:
                name = _name(s)
                try:
                    types[name] = self.type_of(s, consts)
                except _No as e:
                    self.error(s.lineno, name, f"the module-level list `{name}` {e}")
                continue
            if isinstance(s, (ast.Assign, ast.AnnAssign)):
                try:
                    k, v = frontend.aot_constant(s, consts)
                    consts[k] = v
                except (ValueError, AssertionError, AttributeError):
                    pass                        # (`program.analyze` reports it)
        for s in self.lists:
            name = _name(s)
            if bound.get(name, 0) + (name in self.functions) + (name in self.classes) > 1:
                self.error(s.lineno, name, f"the module-level list `{name}` is bound more than once")
        readers = self.readers(types)
        if self.findings:
            return Linked("", self.findings)
        return self.rewrite(types, readers)

    # -- its value

    def type_of(self, s: ast.stmt, consts: dict) -> str:
        ann = s.annotation if isinstance(s, ast.AnnAssign) else None
        want = None
        if ann is not None:
            if isinstance(ann, ast.Constant) and isinstance(ann.value, str):
                ann = ast.parse(ann.value, mode="eval").body
            want = ast.unparse(ann)
            if re.fullmatch(r"list\[(?:list\[)?(?:int|float|bool|str)\]{1,2}", want) is None:
                raise _No(f"is annotated `{want}`; a module-level list of an AOT program holds int, float, bool or str, or lists of "
                          "them")
        got = self.value_type(s.value, consts, want)            # type: ignore[attr-defined]
        if want is not None and got != want:
            raise _No(f"is annotated `{want}` and its value is a `{got}`, which CPython keeps as it is (an annotation converts "
                      "nothing)")
        return got

    def value_type(self, v: ast.expr, consts: dict, want: str | None) -> str:
        if isinstance(v, ast.BinOp):
            shown, times = (v.left, v.right) if isinstance(v.left, ast.List) else (v.right, v.left)
            if type(self.constant(times, consts)) is not int:
                raise _No("is a list times a value that is not an int constant")
            t = self.value_type(shown, consts, want)
            if t.startswith("list[list"):
                raise _No("repeats a list of lists, whose rows would all be one object")
            return t
        if isinstance(v, ast.ListComp):
            self.pure(v, consts)
            return want if want is not None and not want.startswith("list[list") else "list[int]"
        assert isinstance(v, ast.List)
        if not v.elts:
            if want is None:
                raise _No("is empty and has no annotation (`NAME: list[int] = []`)")
            return want
        kinds = set()
        for e in v.elts:
            if isinstance(e, ast.List):
                kinds.add(self.value_type(e, consts, want[5:-1] if want is not None and want.startswith("list[list") else None))
            else:
                kinds.add(type(self.constant(e, consts)).__name__)
        if len(kinds) > 1 or not kinds <= {*_SCALARS, *(f"list[{t}]" for t in _SCALARS)}:
            raise _No(f"holds values of the types {', '.join(sorted(kinds))}; a list has one item type in an AOT program")
        return f"list[{kinds.pop()}]"

    @staticmethod
    def constant(e: ast.expr, consts: dict) -> object:
        try:
            v = frontend.fold_constant(e, consts)
        except ValueError as x:
            raise _No(f"holds `{ast.unparse(e)}`, which is not a constant expression: {x}") from None
        if type(v) is int and not frontend.I64_MIN <= v <= frontend.I64_MAX:
            raise _No(f"holds {v}, which is outside 64 bits")
        return v

    def pure(self, v: ast.ListComp, consts: dict) -> None:
        """A comprehension that only does int arithmetic: it cannot raise, and it runs no code of the program."""
        own = {g.target.id for g in v.generators if isinstance(g.target, ast.Name)}

        def ok(e: ast.expr) -> bool:
            if isinstance(e, ast.Name):
                return e.id in own or type(consts.get(e.id)) is int
            if isinstance(e, ast.Constant):
                return type(e.value) is int
            if isinstance(e, ast.UnaryOp):
                return ok(e.operand)
            if isinstance(e, ast.BinOp):
                if isinstance(e.op, (ast.Mod, ast.FloorDiv)):
                    try:
                        return ok(e.left) and type(d := frontend.fold_constant(e.right, consts)) is int and d != 0
                    except ValueError:
                        return False
                return isinstance(e.op, _ARITHMETIC) and ok(e.left) and ok(e.right)
            if isinstance(e, ast.Compare):
                return ok(e.left) and all(map(ok, e.comparators)) and not any(isinstance(o, (ast.In, ast.NotIn, ast.Is, ast.IsNot))
                                                                             for o in e.ops)
            if isinstance(e, ast.BoolOp):
                return all(map(ok, e.values))
            return False
        for g in v.generators:
            it = g.iter
            if not isinstance(g.target, ast.Name) or g.is_async or not all(map(ok, g.ifs)) or not (
                    isinstance(it, ast.Call) and isinstance(it.func, ast.Name) and it.func.id == "range" and not it.keywords
                    and 1 <= len(it.args) <= 2 and all(map(ok, it.args))):
                break
        else:
            if ok(v.elt) and not isinstance(v.elt, (ast.Compare, ast.BoolOp)) \
                    and not (isinstance(v.elt, ast.UnaryOp) and isinstance(v.elt.op, ast.Not)):
                return
        raise _No(f"is `{ast.unparse(v)}`; as a comprehension it is int arithmetic (+, -, *, &, |, ^, and //, % by a constant) over "
                  "`range`, since a program must not see when it is made. Fix: write the values out, or make the list in a function")

    # -- its uses

    def readers(self, types: dict[str, str]) -> list[tuple[ast.stmt, list[str]]]:
        """Each function, method and `__main__` block with the lists it reads; what may change one is a finding."""
        out: list[tuple[ast.stmt, list[str]]] = []
        places: list[ast.stmt] = [*self.functions.values(), *(m for ms in self.methods.values() for m in ms)]
        places += [s for s in self.tree.body if isinstance(s, ast.If)]
        inside: set[int] = set()
        for f in places:
            local = {n.arg for n in ast.walk(f) if isinstance(n, ast.arg)} if isinstance(f, ast.FunctionDef) else set()
            body = f.body if isinstance(f, ast.FunctionDef) else f.body         # type: ignore[attr-defined]
            named: dict[str, list[ast.Name]] = {}
            stored: dict[str, ast.Name] = {}
            for s in body:
                for n in ast.walk(s):
                    inside.add(id(n))
                    if isinstance(n, ast.Name) and n.id in types:
                        named.setdefault(n.id, []).append(n)
                        if not isinstance(n.ctx, ast.Load):
                            stored[n.id] = n
            if isinstance(f, ast.FunctionDef):
                inside |= {id(n) for a in ast.walk(f.args) if isinstance(a, ast.arg) for n in ast.walk(a)}
            mine = []
            for name, uses in named.items():
                if name in local:
                    if name in (a.arg for a in [*f.args.args, *f.args.kwonlyargs]):      # type: ignore[attr-defined]
                        continue                # a parameter hides it
                    self.error(uses[0].lineno, name, f"`{name}` is a module-level list and a parameter of a `lambda` here")
                    continue
                if name in stored:
                    if isinstance(f, ast.If):
                        self.error(stored[name].lineno, name, f"`{name}` is a module-level list and is bound again")
                    elif any(isinstance(self.parents.get(id(u)), ast.comprehension) and not isinstance(u.ctx, ast.Load)
                             for u in uses):
                        self.error(stored[name].lineno, name, f"`{name}` is a module-level list and the variable of a comprehension")
                    continue                    # a local name hides it
                mine.append(name)
                for u in uses:
                    self.use(f, u, name, types[name].count("list["), name)
            if mine:
                out.append((f, mine))
        for n in ast.walk(self.tree):
            if isinstance(n, ast.Name) and n.id in types and isinstance(n.ctx, ast.Load) and id(n) not in inside:
                self.error(n.lineno, n.id, f"the module-level list `{n.id}` is read outside a function (in a default value, a class "
                           "body or another module-level value)")
        return out

    def changes(self, line: int, name: str, how: str) -> None:
        self.error(line, name, f"{how}: a module-level list is only read in an AOT program (every function shares the one "
                   "object). Fix: change a copy (`list(...)`), or make the list in a function and pass it on")

    def use(self, f: ast.stmt, n: ast.expr, name: str, depth: int, as_: str) -> None:
        """`n`, in `f`, is the list `name` (or a row of it) of `depth` levels, written `as_`."""
        up = self.parents.get(id(n))
        line = n.lineno
        row = lambda e: self.use(f, e, name, depth - 1, ast.unparse(e)) if depth > 1 else None       # noqa: E731
        if isinstance(up, ast.Subscript) and up.value is n:
            if not isinstance(up.ctx, ast.Load):
                self.changes(line, name, f"`{ast.unparse(up)}` is stored to or deleted")
            elif isinstance(up.slice, ast.Slice):
                if depth > 1:
                    self.changes(line, name, f"`{ast.unparse(up)}` holds the rows of `{name}`, which could be changed through it")
            else:
                row(up)
        elif isinstance(up, ast.Attribute):
            call = self.parents.get(id(up))
            if up.attr in _CHANGES:
                self.changes(line, name, f"`{ast.unparse(up)}()` changes `{name}`")
            elif not (isinstance(call, ast.Call) and call.func is up and (up.attr in _READS or up.attr == "copy" and depth == 1)):
                self.changes(line, name, f"`{ast.unparse(up)}` is not a read an AOT program knows")
        elif isinstance(up, (ast.Call, ast.keyword)):
            self.argument(f, n, up, name, depth, as_)
        elif isinstance(up, (ast.Compare, ast.FormattedValue)) or isinstance(up, ast.UnaryOp) and isinstance(up.op, ast.Not) \
                or isinstance(up, (ast.If, ast.While, ast.IfExp, ast.Assert)) and up.test is n \
                or isinstance(up, ast.BinOp) and depth == 1 or isinstance(up, ast.AugAssign) and up.value is n and depth == 1 \
                or isinstance(up, ast.Expr):
            pass
        elif isinstance(up, ast.BinOp):
            self.changes(line, name, f"`{ast.unparse(up)}` holds the rows of `{name}`, which could be changed through it")
        elif isinstance(up, (ast.For, ast.comprehension)) and up.iter is n:
            if depth > 1:
                self.alias(f, up.target, name, depth - 1, line)
        elif isinstance(up, ast.AugAssign):
            self.changes(line, name, f"`{ast.unparse(up)}` changes `{name}`")
        elif isinstance(up, ast.Assign) and up.value is n:
            for t in up.targets:
                self.alias(f, t, name, depth, line)
        elif isinstance(up, (ast.AnnAssign, ast.NamedExpr)) and up.value is n:
            self.alias(f, up.target, name, depth, line)
        elif isinstance(up, ast.Return):
            self.changes(line, name, f"`{ast.unparse(up)}` hands `{name}` out, where it could be changed")
        elif isinstance(up, ast.Lambda):
            pass                                # (what `sorted(key=...)` compares)
        else:
            self.changes(line, name, f"`{as_}` is held by `{ast.unparse(up) if up is not None else as_}`".split("\n")[0]
                         + ", through which it could be changed")

    def alias(self, f: ast.stmt, target: ast.expr, name: str, depth: int, line: int) -> None:
        if not isinstance(target, ast.Name):
            self.changes(line, name, f"`{name}` is stored to `{ast.unparse(target)}`, through which it could be changed")
            return
        self.local(f, target.id, name, depth)

    def local(self, f: ast.stmt, local: str, name: str, depth: int) -> None:
        """Every use of the name `local` in `f` is one of the list (it is that list at some of them)."""
        if (id(f), local, depth) in self.seen:
            return
        self.seen.add((id(f), local, depth))
        for s in f.body:                        # type: ignore[attr-defined]
            for u in ast.walk(s):
                if isinstance(u, ast.Name) and u.id == local:
                    if isinstance(u.ctx, ast.Load):
                        self.use(f, u, name, depth, local)
                    elif isinstance(up := self.parents.get(id(u)), ast.AugAssign):
                        self.changes(u.lineno, name, f"`{ast.unparse(up)}` changes `{name}`, which `{local}` is another name of")

    def argument(self, f: ast.stmt, n: ast.expr, up: ast.AST, name: str, depth: int, as_: str) -> None:
        call = self.parents.get(id(up)) if isinstance(up, ast.keyword) else up
        assert isinstance(call, ast.Call)
        g = call.func
        targets: list[tuple[ast.FunctionDef, int]] = []             # (what is called, the parameters before the first argument)
        if isinstance(g, ast.Name):
            if g.id in self.functions:
                targets = [(self.functions[g.id], 0)]
            elif g.id in self.classes:
                targets = [(m, 1) for m in self.classes[g.id].body if isinstance(m, ast.FunctionDef) and m.name == "__init__"]
            elif g.id in _ANY_DEPTH or g.id in _FLAT and depth == 1:
                return
            elif g.id in _FLAT:
                self.changes(n.lineno, name, f"`{ast.unparse(call)}` holds the rows of `{name}`, which could be changed through it")
                return
        elif isinstance(g, ast.Attribute):
            if g.attr in ("join", "index", "count") or g.attr == "extend" and depth == 1:
                return
            if g.attr not in _CHANGES:
                targets = [(m, 1) for m in self.methods.get(g.attr, [])]
        if not targets:
            self.changes(n.lineno, name, f"`{as_}` is passed to `{ast.unparse(g)}`, through which it could be changed")
            return
        for fn, skip in targets:
            params = [a.arg for a in fn.args.args]
            if isinstance(up, ast.keyword):
                to = up.arg if up.arg in params else None
            else:
                k = next(i for i, a in enumerate(call.args) if a is n) + skip
                to = params[k] if k < len(params) else None
            if to is None:
                continue                        # (a call that does not fit: reported as such)
            before = len(self.findings)
            self.local(fn, to, name, depth)
            if len(self.findings) > before:
                self.changes(n.lineno, name, f"`{as_}` is passed to `{ast.unparse(g)}`, which may change it (line {fn.lineno})")

    # -- the new source

    def rewrite(self, types: dict[str, str], readers: list[tuple[ast.stmt, list[str]]]) -> Linked:
        text = [x.encode() for x in _lines(self.linked.source)]
        first = {f.lineno: (f, names) for f, names in readers}
        lists = {s.lineno: s for s in self.lists}
        out: list[str] = []
        where: list[tuple[str, int]] = []

        def put(line: str, n: int) -> None:
            out.append(line)
            where.append(self.linked.locate(n))
        n = 1
        while n <= len(text):
            if n in lists:
                s = lists[n]
                name = _name(s)
                put(f"def {maker(name)}() -> {types[name]}:", n)
                put(f"    tplist: {types[name]} = {ast.unparse(s.value)}", n)               # type: ignore[attr-defined]
                put("    return tplist", n)
                rest = text[(s.end_lineno or n) - 1][s.end_col_offset or 0:].decode().strip().lstrip(";").strip()
                if rest and not rest.startswith("#"):
                    put(rest, s.end_lineno or n)
                n = (s.end_lineno or n) + 1
                continue
            if n not in first:
                put(text[n - 1].decode(), n)
                n += 1
                continue
            f, names = first[n]
            body = f.body                       # type: ignore[attr-defined]
            b = body[0]
            if isinstance(b, ast.Expr) and isinstance(b.value, ast.Constant) and isinstance(b.value.value, str) and len(body) > 1:
                b = body[1]                     # after the docstring
            head, pad = text[b.lineno - 1][:b.col_offset], b" " * (f.col_offset + 4)
            for k in range(n, b.lineno):
                put(text[k - 1].decode(), k)
            if head.strip():                    # `def f() -> int: return NAMES[0]`
                put(head.decode(), b.lineno)
            else:
                pad = head
            for name in names:
                put(f"{pad.decode()}{name}: {types[name]} = {maker(name)}()", b.lineno)
            put(pad.decode() + text[b.lineno - 1][b.col_offset:].decode(), b.lineno)
            n = b.lineno + 1
        return inherit.Shown("\n".join(out), [], where, self.linked.modules, self.linked.declared)
