"""AOT mode: inheritance between classes of the program (#443; in 1.0 by the leader's decision of 2026-12-23, this form of it is
an agent proposal).

`join(...)` turns each hierarchy (single inheritance, the root's base is `object` or `ABC`) into one class, before anything else
reads the source. The class has the root's name, the fields of all its classes and a number that says which class an object is of:

    class Shape: ...                     class Shape:
        def area(self) -> float: ...         _tpk: int; name: str; r: float
    class Circle(Shape):                     def _tpi6_Circle_area(self) -> float: ...
        r: float                             def area(self) -> float:
        def area(self) -> float: ...             if self._tpk == 1: return self._tpi6_Circle_area()
    s: Shape = Circle(1.0)                       return self._tpi5_Shape_area()
    if isinstance(s, Circle): ...        s: Shape = tpnew6_Circle(1.0)
                                         if s._tpk == 1: ...

So `list[Shape]`, `Shape | None`, dict values, threads and reference counts are those of any class, and a method that nothing
overrides is called directly. An object has room for the fields of the classes beside its own too.

Every class of a hierarchy is the same type afterwards, so the program is type checked as written first: that is what refuses
`shape.r` without an `isinstance` test. Each class is also checked for fields that `__init__` leaves unassigned (#701) by itself.
A line of the new source maps to its line in the file (`Linked`), and `shown` gives the names back.

Refused with a reason: more than one base, `__eq__` or `__del__` in a hierarchy, an override with other parameters, defaults or
result, one field name with two types, a class of a hierarchy used as a value.
"""
from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field
from pathlib import Path

from typedpython import pyrefly
from typedpython.aot import fields as field_check
from typedpython.aot.link import Linked, _lines, shown as _module_shown
from typedpython.aotcheck import Finding

TAG = "_tpk"
_WITH = ("__enter__", "__exit__")
_APART = ("__init__", "__str__", "__repr__")    # (the joined class has its own)
_NAME = re.compile(r"(?:tpnew|_tpi|tplist)(\d+)_")    # (tplist: a module-level list, modlists.py)
_IGNORE = re.compile(r"#\s*(?:type|pyrefly|pyright|mypy|pyre)\s*:\s*ignore|#\s*pyre-(?:ignore|fixme)")
_FN = (ast.FunctionDef, ast.AsyncFunctionDef)


def constructor(cls: str) -> str:
    return f"tpnew{len(cls)}_{cls}"


def _tester(cls: str) -> str:
    return f"tpis{len(cls)}_{cls}"


def method(cls: str, method: str) -> str:
    return f"_tpi{len(cls)}_{cls}_{method}"


def shown(text: str) -> str:
    """`text` with the names of the program: `Circle` for its constructor, `Circle.area` for the method of a class."""
    text = re.sub(r"\b\w+\.(?=_tpi\d+_)", "", text)
    text = re.sub(r"\btpis\d+_\w+", "isinstance", text)
    out, at = [], 0
    while (m := _NAME.search(text, at)) is not None:
        end = m.end() + int(m.group(1))
        method = text.startswith("_tpi", m.start())
        out += [text[at:m.start()], text[m.end():end], "." if method else ""]
        at = end + (1 if method else 0)
    return "".join(out) + text[at:]


class Refused(Exception):
    def __init__(self, line: int, name: str, message: str, rule: str = "aot/inheritance") -> None:
        super().__init__(message)
        self.line, self.name, self.message, self.rule = line, name, message, rule


@dataclass
class _Class:
    node: ast.ClassDef
    base: "_Class | None" = None
    below: "list[_Class]" = field(default_factory=list)
    abc: bool = False
    number: int = 0                             # a class and those below it are the numbers `number` to `last`
    last: int = 0
    live: bool = False                          # the program makes an object of exactly this class

    @property
    def name(self) -> str:
        return self.node.name

    @property
    def root(self) -> "_Class":
        return self if self.base is None else self.base.root

    def chain(self) -> "list[_Class]":
        return [self, *(self.base.chain() if self.base else [])]

    def all(self) -> "list[_Class]":
        return [self, *(c for b in self.below for c in b.all())]

    def own(self, method: str) -> ast.FunctionDef | None:
        return next((s for s in self.node.body if isinstance(s, ast.FunctionDef) and s.name == method), None)

    def find(self, method: str) -> "_Class | None":
        return next((c for c in self.chain() if c.own(method) is not None), None)

    def spelling(self, name: str) -> str:
        """The name in the joined class of the method `name` that this class defines: its own when nothing overrides it."""
        alone = not any(c is not self and c.own(name) is not None for c in self.root.all())
        if alone and (name in _WITH or self.base is None and name not in _APART):
            return name
        return method(self.name, name)

    def abstract(self) -> list[str]:
        names = {s.name for c in self.chain() for s in c.node.body if isinstance(s, ast.FunctionDef)}
        return sorted(n for n in names if _is_abstract(self.find(n).own(n)))       # type: ignore[union-attr, arg-type]


def _is_abstract(fn: ast.FunctionDef) -> bool:
    return getattr(fn, "_tp_unrun", False) or any(isinstance(d, ast.Name) and d.id == "abstractmethod" for d in fn.decorator_list)


def _is_abc_import(s: ast.stmt) -> bool:
    return isinstance(s, ast.ImportFrom) and s.level == 0 and s.module == "abc" and s.lineno == s.end_lineno \
        and all(a.name in ("ABC", "abstractmethod") and a.asname is None for a in s.names)


def hierarchies(tree: ast.Module) -> list[_Class]:
    """The roots with a class below them (or with the base `ABC`), of the classes `join` handles."""
    abc = {a.name for s in tree.body if _is_abc_import(s) for a in s.names}     # type: ignore[attr-defined]
    found: dict[str, _Class] = {}
    other: set[str] = set()                     # a base that is no class of the program: an exception, an import
    for s in tree.body:
        if not isinstance(s, ast.ClassDef):
            continue
        bases = [b for b in s.bases if not (isinstance(b, ast.Name) and b.id == "object")]
        known = [found[b.id] for b in bases if isinstance(b, ast.Name) and b.id in found]
        is_abc = [b for b in bases if isinstance(b, ast.Name) and b.id == "ABC" and "ABC" in abc]
        if s.name in found or len(known) + len(is_abc) != len(bases):
            other.add(s.name)
            if known:
                other.add(known[0].root.name)   # (it stays as it is, and its usual finding with it)
            continue
        c = _Class(s, known[0] if known else None, abc=bool(is_abc))
        if len(known) > 1:
            raise Refused(s.lineno, s.name, f"class `{s.name}` has {len(known)} base classes; an AOT program has single "
                           "inheritance")
        if known:
            known[0].below.append(c)
        found[s.name] = c
    return [c for c in found.values() if c.base is None and (c.below or c.abc) and c.name not in other]


def rewrite(entry: Path, linked: Linked | None, *, types: bool = True) -> Linked | None:
    """The rewrites of the whole source that come before every other pass: hierarchies of classes, then module-level lists."""
    from typedpython.aot import modlists

    joined = join(entry, linked, types=types)
    return joined if joined is not None and joined.findings else modlists.join(entry, joined)


def join(entry: Path, linked: Linked | None, *, types: bool = True) -> Linked | None:
    """The source with each hierarchy as one class, or `linked` as it is when the program has none. `types=False`: without
    the type check, for a report that builds nothing."""
    path = Path(entry).resolve()
    try:
        source = path.read_text(encoding="utf-8") if linked is None else linked.source
        tree = ast.parse(source, filename=str(path))
    except (OSError, SyntaxError, ValueError):
        return linked                           # (`program.analyze` reports it)
    if linked is None:
        linked = Linked(source, [], [(path.name, i + 1) for i in range(len(_lines(source)))])
        same: Linked | None = None
    else:
        same = linked
    try:
        roots = hierarchies(tree)
        if not roots:
            return same
        return _Joined(path, tree, roots, linked).run(types)
    except Refused as e:
        at, line = linked.locate(e.line)
        module = at.removesuffix(".py")
        return Linked("", [Finding(at, line, "error", None, e.rule, _module_shown(e.name, module),
                                   _module_shown(e.message, module), None)])


@dataclass
class Shown(Linked):
    """A joined source whose names go back through `shown` before those of the source link."""

    def original(self, f: Finding) -> Finding:
        f = super().original(f)
        return Finding(f.path, f.line, f.kind, f.tier, f.rule, shown(f.name), shown(f.message),
                       None if f.function is None else shown(f.function))

    def report(self, text: str) -> str:
        return shown(super().report(text))


class _Joined:
    def __init__(self, path: Path, tree: ast.Module, roots: list[_Class], linked: Linked) -> None:
        self.path, self.tree, self.roots, self.linked = path, tree, roots, linked
        self.classes = {c.name: c for r in roots for c in r.all()}
        self.text = [x.encode() for x in _lines(linked.source)]
        self.called: set[tuple[str, str]] = set()               # (class, method) called by that class's name or `super()`
        self.skipped: set[tuple[str, str]] = set()              # methods no object runs (`unrun`)
        self.declared: dict[tuple[str, str], str] = {}          # (root, field) -> the class that declares it
        self.tested: set[str] = set()                           # roots with an `isinstance` of something else than a name
        self.edits: list[tuple[int, int, int, str]] = []        # (line, start, end (bytes), text)
        self.parents = {id(c): n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}
        for r in roots:
            for k, c in enumerate(r.all()):
                c.number = k
            for c in r.all():
                c.last = c.number + len(c.all()) - 1

    def run(self, types: bool) -> Linked:
        for c in self.classes.values():
            self.shape(c)
        if types:
            self.type_check()
        self.uses()
        for r in self.roots:
            self.unrun(r)
        for c in self.classes.values():
            if c.live and (names := c.abstract()):
                raise Refused(c.node.lineno, c.name, f"`{c.name}` is constructed, and its method `{names[0]}` is abstract "
                               "(TypeError in CPython)")
        lines = list(self.text)
        for line, a, b, text in sorted(self.edits, reverse=True):
            lines[line - 1] = lines[line - 1][:a] + text.encode() + lines[line - 1][b:]
        self.new = [x.decode() for x in lines]
        # the same nodes at the same lines, with the new names
        edited = {s.name: s for s in ast.parse("\n".join(self.new)).body if isinstance(s, ast.ClassDef)}
        for c in self.classes.values():
            c.node = edited[c.name]
            for fn in c.node.body:
                if isinstance(fn, ast.FunctionDef) and (c.name, fn.name) in self.skipped:
                    fn._tp_unrun = True         # type: ignore[attr-defined]
        return self.assemble()

    # -- the program as written

    def type_check(self) -> None:
        """Pyrefly on the source before the join, where the classes are still different types."""
        import tempfile

        with tempfile.TemporaryDirectory(prefix="typedpython-inherit-") as work:
            copy, strict = Path(work) / "a" / self.path.name, Path(work) / "b" / self.path.name
            for p, text in ((copy, _IGNORE.sub("# ", self.linked.source)), (strict, _IGNORE.sub("# ", self.unnarrowed()))):
                p.parent.mkdir()
                p.write_text(text, encoding="utf-8")
            errors = [e for e in pyrefly.run([copy, strict]).errors if e.kind not in pyrefly.ANY_LEAK_KINDS]
        plain = [e for e in errors if Path(e.path).parent.name == "a"]
        if plain:
            e = min(plain, key=lambda e: (e.line, e.column))
            raise Refused(e.line, e.kind, f"{e.message.splitlines()[0]} (a program with inheritance is type checked first: "
                           "its classes share one layout)", "aot/type-check")
        lost = [e for e in errors if not _only_none(e.message)]
        if lost:
            e = min(lost, key=lambda e: (e.line, e.column))
            raise Refused(e.line, e.kind, f"{e.message.splitlines()[0]}: which class a field or an item holds is known only until "
                           "something else runs, so a test of it or a store to it says nothing later. Fix: bind the value to a "
                           "name and use the name", "aot/type-check")

    def unnarrowed(self) -> str:
        """The source for a second check in which a test of, or a store to, a field or an item narrows nothing: Pyrefly keeps
        such a narrowing over a call that may change the field, and an object read as a class it is not has no such
        fields in an AOT program. (A narrowed name is sound. What is lost for `None` alone is not a finding: an AOT program
        tests for None at each use.)"""
        put: list[tuple[int, int, str]] = []

        def wrap(e: ast.expr) -> None:
            put.append((e.lineno, e.col_offset, "["))
            put.append((e.end_lineno or 0, e.end_col_offset or 0, "][0]"))
        lines = list(self.text)
        cut: list[tuple[int, int, int]] = []
        for n in ast.walk(self.tree):
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "isinstance" and n.args \
                    and not isinstance(n.args[0], ast.Name):
                wrap(n.args[0])
            elif isinstance(n, (ast.Attribute, ast.Subscript)) and isinstance(n.ctx, ast.Store):
                wrap(n.value)
            if isinstance(n, ast.AnnAssign) and not isinstance(n.target, ast.Name) and n.annotation.end_lineno == n.lineno:
                cut.append((n.lineno, n.target.end_col_offset or 0, n.annotation.end_col_offset or 0))
        edits = [(line, col, col, text) for line, col, text in put] + [(line, a, b, "") for line, a, b in cut]
        for line, a, b, text in sorted(edits, key=lambda x: (x[0], x[1], x[2]), reverse=True):
            lines[line - 1] = lines[line - 1][:a] + text.encode() + lines[line - 1][b:]
        return "\n".join(x.decode() for x in lines)

    def shape(self, c: _Class) -> None:
        node, at = c.node, f"class `{c.name}`"
        fields = {s.target.id for k in c.chain() for s in k.node.body
                  if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name)}
        for fn in node.body:
            for n in ast.walk(fn) if isinstance(fn, ast.FunctionDef) and fn.args.args else ():
                if isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Store) and isinstance(n.value, ast.Name) \
                        and n.value.id == fn.args.args[0].arg and n.attr not in fields:         # type: ignore[attr-defined]
                    raise Refused(n.lineno, c.name, f"the field `{n.attr}` is assigned in `{c.name}` and declared in none of its "
                                   f"classes. Fix: write `{n.attr}: <type>` in the body of the class")
        if node.keywords:
            raise Refused(node.lineno, c.name, f"{at} has a metaclass or class keyword")
        if node.decorator_list and not all(isinstance(d, ast.Name) and d.id == "compiled" for d in node.decorator_list):
            raise Refused(node.lineno, c.name, f"the decorator of {at} is outside the AOT mode")
        for s in node.body:
            if isinstance(s, ast.FunctionDef):
                if s.name in ("__eq__", "__ne__"):
                    raise Refused(s.lineno, c.name, f"{at} is in a hierarchy and defines `{s.name}`: which class's "
                                   "comparison runs depends on both objects in CPython, which an AOT program does not do yet")
                if s.name == "__del__":
                    raise Refused(s.lineno, c.name, f"{at} is in a hierarchy and has `__del__` (inheritance of a finalizer is "
                                   "outside the AOT mode)", "aot/del-inherit")
                for d in s.decorator_list:
                    if not (isinstance(d, ast.Name) and d.id == "abstractmethod" and d.lineno == d.end_lineno):
                        raise Refused(d.lineno, c.name, f"the decorator `@{ast.unparse(d)}` is outside the AOT mode",
                                       "aot/decorator")
                if not s.args.args or s.args.posonlyargs:
                    raise Refused(s.lineno, c.name, f"`{c.name}.{s.name}` has no plain `self` parameter")
                if c.own(s.name) is not s:
                    raise Refused(s.lineno, c.name, f"`{c.name}.{s.name}` is defined twice")
                if self.text[s.lineno - 1][:s.col_offset] != b"    ":
                    raise Refused(s.lineno, c.name, f"the body of {at} is not indented by 4 spaces, which joining the classes "
                                   "of a hierarchy needs")
            elif isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name) and s.value is None:
                pass
            elif isinstance(s, ast.Pass) or isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant):
                pass
            elif isinstance(s, ast.Assign) and len(s.targets) == 1 and ast.unparse(s.targets[0]) == "__slots__":
                pass
            else:
                raise Refused(s.lineno, c.name, f"{at}: the statement `{ast.unparse(s).splitlines()[0]}` in the body of a class "
                               "of a hierarchy is not supported (only bare field annotations and methods)")

    def unrun(self, root: _Class) -> None:
        """A method that is only `raise NotImplementedError(...)`, and that no object of the program runs, is as good as an
        abstract one. (One that can run stays, and is refused with the exception it raises: aot/exc-base.)"""
        for c in root.all():
            for fn in c.node.body:
                if not isinstance(fn, ast.FunctionDef) or fn.name in ("__init__", "__str__", "__repr__"):
                    continue
                body = [s for s in fn.body if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))]
                if len(body) != 1 or not isinstance(body[0], ast.Raise) or body[0].cause is not None:
                    continue
                e = body[0].exc
                e = e.func if isinstance(e, ast.Call) else e
                if isinstance(e, ast.Name) and e.id == "NotImplementedError" and (c.name, fn.name) not in self.called \
                        and not any(k.live and k.find(fn.name) is c for k in root.all()):
                    self.skipped.add((c.name, fn.name))

    # -- the places that name a class

    def edit(self, node: ast.AST, end: tuple[int, int], text: str) -> None:
        line, col = node.lineno, node.col_offset                # type: ignore[attr-defined]
        up: ast.AST | None = node
        while up is not None and not isinstance(up, ast.stmt):
            if isinstance(up, ast.FormattedValue):
                js = self.parents.get(id(up))
                k = js.values.index(up) if isinstance(js, ast.JoinedStr) else 0
                before = js.values[k - 1] if k and isinstance(js, ast.JoinedStr) else None
                if isinstance(before, ast.Constant) and str(before.value).rstrip().endswith("=") and up.conversion == 114 \
                        and ast.unparse(up.value).replace(" ", "") in str(before.value).replace(" ", ""):
                    raise Refused(line, "f-string", "`{...=}` shows the text of an expression that names a class of a "
                                   "hierarchy; write the text out")
            up = self.parents.get(id(up))
        if end[0] == line:
            self.edits.append((line, col, end[1], text))
            return
        self.edits.append((line, col, len(self.text[line - 1]), text))
        for n in range(line + 1, end[0]):
            self.edits.append((n, 0, len(self.text[n - 1]), ""))
        self.edits.append((end[0], 0, end[1], ""))

    def test(self, e: ast.expr, classes: list[_Class]) -> str:
        """`isinstance(e, ...)` as a test of the number: in place for a name, in a function for anything else."""
        ranges: list[list[int]] = []
        for c in sorted(classes, key=lambda c: c.number):
            if ranges and c.number <= ranges[-1][1] + 1:
                ranges[-1][1] = max(ranges[-1][1], c.last)
            else:
                ranges.append([c.number, c.last])
        t = ast.unparse(e)
        if not isinstance(e, ast.Name):
            if len(ranges) > 1 and not _plain(e):
                raise Refused(e.lineno, "isinstance", f"`isinstance({t}, ...)` with several classes: bind the tested value to a "
                              "name first")
            root = classes[0].root
            self.tested.add(root.name)
            each = [f"{_tester(root.name)}({t}, {a}, {b})" for a, b in ranges]
            return each[0] if len(each) == 1 else f"({' or '.join(each)})"
        each = [f"{t}.{TAG} == {a}" if a == b else f"({t}.{TAG} >= {a} and {t}.{TAG} <= {b})" for a, b in ranges]
        return f"({t} is not None and ({' or '.join(each)}))"

    def uses(self) -> None:
        named = self.classes
        done: set[int] = set()                  # Name nodes handled by what holds them
        for c in named.values():
            done |= {id(b) for b in c.node.bases}
        for n in ast.walk(self.tree):
            name = n.arg if isinstance(n, ast.arg) else n.id if isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load) \
                else n.name if isinstance(n, _FN) else None
            if name in named:
                raise Refused(n.lineno, name, f"`{name}` is a class of a hierarchy and is bound again")      # type: ignore
            if _is_abc_import(n):               # type: ignore[arg-type]
                self.edit(n, (n.end_lineno, n.end_col_offset), "")              # type: ignore[attr-defined]
            if isinstance(n, ast.FunctionDef) and _is_abstract(n):
                done |= {id(d) for d in n.decorator_list}
            if not isinstance(n, ast.Call):
                continue
            f = n.func
            end = (n.end_lineno or n.lineno, n.end_col_offset or 0)
            if isinstance(f, ast.Name) and f.id in named:
                named[f.id].live = True
                done.add(id(f))
                self.edit(f, (f.end_lineno or 0, f.end_col_offset or 0), constructor(f.id))
            elif isinstance(f, ast.Name) and f.id == "isinstance" and len(n.args) == 2:
                of = n.args[1].elts if isinstance(n.args[1], ast.Tuple) else [n.args[1]]
                if not any(isinstance(x, ast.Name) and x.id in named for x in of):
                    continue
                if not all(isinstance(x, ast.Name) and x.id in named for x in of) \
                        or len({named[x.id].root.name for x in of}) != 1:           # type: ignore[attr-defined]
                    raise Refused(n.lineno, "isinstance", f"`{ast.unparse(n)}` tests classes of more than one hierarchy")
                done |= {id(x) for x in of}
                self.edit(n, end, self.test(n.args[0], [named[x.id] for x in of]))  # type: ignore[attr-defined]
            elif isinstance(f, ast.Attribute) and isinstance(f.value, ast.Call) and isinstance(f.value.func, ast.Name) \
                    and f.value.func.id == "super":
                cls, me = self.enclosing(n)
                if cls is None or f.value.args:
                    if cls is not None:
                        raise Refused(n.lineno, "super", "`super()` is written without arguments in an AOT program")
                    continue
                self.direct(n, cls.base, f, me, (f.end_lineno or 0, f.end_col_offset or 0))
            elif isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id in named:
                if not n.args or not isinstance(n.args[0], ast.Name):
                    raise Refused(n.lineno, f.value.id, f"`{ast.unparse(n)}`: the first argument has to be a name")
                done.add(id(f.value))
                first = n.args[0]
                stop = (first.end_lineno or 0, first.end_col_offset or 0)
                rest = [*n.args[1:], *[k.value for k in n.keywords]]
                if rest:                        # up to the next argument, over the comma
                    nxt = min((x for x in [*n.args[1:], *n.keywords]), key=lambda x: (x.lineno, x.col_offset))
                    stop = (nxt.lineno, nxt.col_offset)
                self.direct(n, named[f.value.id], f, first.id, stop, "(")
        for n in ast.walk(self.tree):
            if isinstance(n, ast.Name) and n.id in named and id(n) not in done:
                if not self.in_annotation(n):
                    raise Refused(n.lineno, n.id, f"the class `{n.id}` is used as a value; a class of a hierarchy is "
                                   "constructed, named in an annotation or tested with `isinstance` in an AOT program")
                if named[n.id].base is not None:
                    self.edit(n, (n.end_lineno or 0, n.end_col_offset or 0), named[n.id].root.name)
            elif isinstance(n, ast.Constant) and isinstance(n.value, str) and self.in_annotation(n):
                new = re.sub(r"\b[A-Za-z_]\w*\b", lambda m: named[m.group()].root.name if m.group() in named else m.group(),
                             n.value)
                if new != n.value:
                    self.edit(n, (n.end_lineno or 0, n.end_col_offset or 0), repr(new))

    def enclosing(self, n: ast.AST) -> tuple[_Class | None, str]:
        """The class of a hierarchy whose method holds `n`, and the name of its `self`."""
        up: ast.AST | None = n
        while up is not None:
            above = self.parents.get(id(up))
            if isinstance(up, ast.FunctionDef) and isinstance(above, ast.ClassDef):
                return self.classes.get(above.name), up.args.args[0].arg if up.args.args else "self"
            up = above
        return None, ""

    def direct(self, call: ast.Call, start: _Class | None, f: ast.Attribute, me: str, end: tuple[int, int],
               more: str = "") -> None:
        """A call of the method that the class `start` has, whatever the object is: `super().m(...)`, `Base.m(self, ...)`."""
        owner = start.find(f.attr) if start is not None else None
        if owner is None:
            if f.attr == "__init__" and not call.keywords and len(call.args) == (1 if more else 0):
                self.edit(call, (call.end_lineno or 0, call.end_col_offset or 0), "None")        # object.__init__
                parent = self.parents.get(id(call))
                if isinstance(parent, ast.Expr):
                    self.edits[-1] = (*self.edits[-1][:3], "pass") if call.lineno == call.end_lineno else self.edits[-1]
                return
            raise Refused(call.lineno, f.attr, f"`{ast.unparse(call)}`: no base class of the program has `{f.attr}`")
        if _is_abstract(owner.own(f.attr)):                     # type: ignore[arg-type]
            raise Refused(call.lineno, f.attr, f"`{ast.unparse(call)}` calls an abstract method")
        self.called.add((owner.name, f.attr))
        self.edit(f, end, f"{me}.{owner.spelling(f.attr)}{more}")

    def in_annotation(self, n: ast.AST) -> bool:
        child, up = n, self.parents.get(id(n))
        while up is not None:
            if isinstance(up, ast.arg) or isinstance(up, ast.AnnAssign) and child is up.annotation \
                    or isinstance(up, _FN) and child is up.returns:
                return True
            if isinstance(up, ast.stmt) or isinstance(up, ast.Call):
                return False
            child, up = up, self.parents.get(id(up))
        return False

    # -- the class that takes their place

    def assemble(self) -> Linked:
        out: list[str] = []
        where: list[tuple[str, int]] = []

        def put(text: str, line: int) -> None:
            out.append(text)
            where.append(self.linked.locate(line))
        at = {c.node.lineno: c for c in self.classes.values()}
        first = {min([c.node.lineno, *[d.lineno for d in c.node.decorator_list]]): c for c in at.values()}
        n = 1
        while n <= len(self.new):
            c = first.get(n)
            if c is None:
                put(self.new[n - 1], n)
                n += 1
                continue
            if c.base is None:
                self.whole(c, put)
            n = (c.node.end_lineno or n) + 1
        joined = Shown("\n".join(out), [], where, self.linked.modules, self.declared)
        self.unset(joined)
        return joined

    def whole(self, root: _Class, put) -> None:
        classes, line = root.all(), root.node.lineno
        put(f"class {root.name}:", line)
        put(f"    {TAG}: int", line)
        types: dict[str, tuple[str, _Class]] = {}
        for c in classes:
            for s in c.node.body:
                if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name):
                    f, t = s.target.id, ast.unparse(s.annotation).strip("'\"")
                    if f not in types:
                        types[f] = (t, c)
                        self.declared[root.name, f] = c.name
                        put(f"    {f}: {ast.unparse(s.annotation)}", s.lineno)
                    elif types[f][0] != t:
                        raise Refused(s.lineno, c.name, f"the field `{f}` is `{t}` in `{c.name}` and `{types[f][0]}` in "
                                       f"`{types[f][1].name}`: the classes of a hierarchy share one layout, so give one of the "
                                       "two another name")
        put(f"    def __init__(self, {TAG}: int) -> None:", line)
        put(f"        self.{TAG} = {TAG}", line)
        names: dict[str, list[_Class]] = {}
        for c in classes:
            for s in c.node.body:
                if isinstance(s, ast.FunctionDef):
                    names.setdefault(s.name, []).append(c)
                    if not _is_abstract(s):
                        self.put_method(c, s, put)
        for name, owners in names.items():
            if name in types:
                raise Refused(owners[0].own(name).lineno, owners[0].name,           # type: ignore[union-attr]
                               f"`{name}` is a field and a method of one hierarchy")
            if name in _WITH and len(owners) > 1:
                raise Refused(owners[1].own(name).lineno, owners[1].name,            # type: ignore[union-attr]
                              f"`{owners[1].name}.{name}` overrides that of `{owners[0].name}`, which an AOT program cannot do "
                              "yet. Fix: let it call another method, and override that")
            if name not in _APART and owners[0].spelling(name) != name:
                self.dispatch(root, name, owners, put)
        self.texts(root, names, put)
        for c in classes:
            if c.live:
                self.make(root, c, put)
        if root.name in self.tested:
            put(f"def {_tester(root.name)}({TAG}o: {root.name} | None, {TAG}a: int, {TAG}b: int) -> bool:", line)
            put(f"    if {TAG}o is None:", line)
            put("        return False", line)
            put(f"    return {TAG}o.{TAG} >= {TAG}a and {TAG}o.{TAG} <= {TAG}b", line)

    def put_method(self, c: _Class, fn: ast.FunctionDef, put) -> None:
        for n in range(fn.lineno, (fn.end_lineno or fn.lineno) + 1):
            text = self.new[n - 1]
            if n == fn.lineno:
                text = re.sub(rf"^(\s*def\s+){fn.name}\b", rf"\g<1>{c.spelling(fn.name)}", text, count=1)
            put(text, n)

    def signature(self, c: _Class, fn: ast.FunctionDef) -> str:
        for x in fn.args.args:
            x.annotation = _unquoted(x.annotation)
        fn.returns = _unquoted(fn.returns)
        args = ast.unparse(fn.args).split(",", 1)
        return (args[1].strip() if len(args) > 1 else "") + " -> " + (ast.unparse(fn.returns) if fn.returns else "None")

    def chosen(self, root: _Class, name: str) -> list[tuple[int, _Class]]:
        """(the number of a class that has objects, the class whose `name` it runs)."""
        return [(c.number, o) for c in root.all() if c.live and (o := c.find(name)) is not None]

    def body(self, root: _Class, pairs: list[tuple[int, str]], put, line: int, returns: bool) -> None:
        """Runs, by the number of `self`, the call beside it."""
        groups: dict[str, list[int]] = {}
        for k, call in pairs:
            groups.setdefault(call, []).append(k)
        order = sorted(groups.items(), key=lambda g: -len(g[1]))        # the most common one last, without a test
        for k, (call, numbers) in enumerate([*order[1:], order[0]]):
            pad = "        "
            if k < len(order) - 1:
                put(f"{pad}if {' or '.join(f'self.{TAG} == {i}' for i in numbers)}:", line)
                pad += "    "
            put(f"{pad}{'return ' if returns else ''}{call}", line)
            if not returns:
                put(f"{pad}return", line)

    def dispatch(self, root: _Class, name: str, owners: list[_Class], put) -> None:
        fns = [(c, c.own(name)) for c in owners]
        c0, f0 = fns[0]
        assert f0 is not None
        for c, f in fns[1:]:
            assert f is not None
            if self.signature(c, f) != self.signature(c0, f0):
                raise Refused(f.lineno, f"{c.name}.{name}", f"`{c.name}.{name}({self.signature(c, f).replace(' ->', ') ->', 1)}` "
                               f"differs from `{c0.name}.{name}({self.signature(c0, f0).replace(' ->', ') ->', 1)}`: methods of one "
                               "name in a hierarchy have the same parameters, defaults and result in an AOT program")
        pairs = self.chosen(root, name)
        if not pairs:
            pairs = [(c.number, c) for c, f in fns if not _is_abstract(f)]          # type: ignore[arg-type]
            if not pairs:
                return                          # (an abstract method of a hierarchy without an object: nothing can call it)
        a = f0.args
        if a.vararg or a.kwarg or a.kwonlyargs:
            raise Refused(f0.lineno, f"{c0.name}.{name}", f"`{c0.name}.{name}` has `*args`, `**kwargs` or keyword-only parameters, "
                           "which a method of a hierarchy cannot have yet")
        given = ", ".join(x.arg for x in a.args[1:])
        head = "self" + "".join(f", {x}" for x in [self.signature(c0, f0).rsplit(" -> ", 1)[0]] if x)
        returns = f0.returns is not None and ast.unparse(f0.returns) != "None"
        put(f"    def {name}({head}) -> {ast.unparse(f0.returns) if f0.returns else 'None'}:", f0.lineno)
        self.body(root, [(k, f"self.{method(o.name, name)}({given})") for k, o in pairs], put, f0.lineno, returns)

    def texts(self, root: _Class, names: dict[str, list[_Class]], put) -> None:
        """`str(x)` is the nearest `__str__` of the class of x, else its nearest `__repr__`. Left out when a class that has
        objects has neither: the front end then refuses the print, as for a class alone."""
        if "__str__" not in names and "__repr__" not in names:
            return
        live = [c for c in root.all() if c.live]
        for name in ("__str__", "__repr__"):
            pairs = []
            for c in live:
                o = c.find(name)
                used = name
                if o is None and name == "__str__":
                    o, used = c.find("__repr__"), "__repr__"
                if o is None or _is_abstract(o.own(used)):          # type: ignore[arg-type]
                    break
                pairs.append((c.number, f"self.{method(o.name, used)}()"))
            else:
                if pairs:
                    line = names[name][0].own(name).lineno if name in names else root.node.lineno       # type: ignore[union-attr]
                    put(f"    def {name}(self) -> str:", line)
                    self.body(root, pairs, put, line, True)

    def make(self, root: _Class, c: _Class, put) -> None:
        owner = c.find("__init__")
        fn = owner.own("__init__") if owner is not None else None
        line = fn.lineno if fn is not None else c.node.lineno
        params, given = "", ""
        if fn is not None:
            if fn.args.vararg or fn.args.kwarg or fn.args.kwonlyargs:
                raise Refused(line, c.name, f"`{c.name}.__init__` has `*args`, `**kwargs` or keyword-only parameters, which a class "
                               "of a hierarchy cannot have yet")
            params = self.signature(owner, fn).rsplit(" -> ", 1)[0]     # type: ignore[arg-type]
            given = ", ".join(x.arg for x in fn.args.args[1:])
        put(f"def {constructor(c.name)}({params}) -> {root.name}:", line)
        put(f"    {TAG}o = {root.name}({c.number})", line)
        if fn is not None:
            put(f"    {TAG}o.{method(owner.name, '__init__')}({given})", line)       # type: ignore[union-attr]
        put(f"    return {TAG}o", line)

    # -- fields that `__init__` leaves unassigned (#701), for each class by itself

    def unset(self, joined: Linked) -> None:
        tree = ast.parse(joined.source)
        found: list[tuple[int, str, str]] = []
        roots = {s.name: s for s in tree.body if isinstance(s, ast.ClassDef)}
        for c in self.classes.values():
            if not c.live:
                continue
            methods = {s.name: s for s in roots[c.root.name].body if isinstance(s, ast.FunctionDef)}
            own = {f.target.id for k in c.chain() for f in k.node.body
                   if isinstance(f, ast.AnnAssign) and isinstance(f.target, ast.Name)}
            body: list[ast.stmt] = [s for s in roots[c.root.name].body if isinstance(s, ast.AnnAssign)
                                    and isinstance(s.target, ast.Name) and s.target.id in own]
            names = {s.name for k in c.chain() for s in k.node.body if isinstance(s, ast.FunctionDef)}
            for name in sorted(names):
                o = c.find(name)
                impl = methods.get(o.spelling(name)) if o is not None else None
                if impl is not None:
                    body.append(ast.copy_location(ast.FunctionDef(
                        name=name, args=impl.args, body=impl.body, decorator_list=[], returns=impl.returns, type_params=[]), impl))
                    body[-1].end_lineno = impl.end_lineno
            body += [m for k in c.chain() for s in k.node.body if isinstance(s, ast.FunctionDef)
                     and (m := methods.get(k.spelling(s.name))) is not None]
            if "__init__" not in names:
                missing = [s for s in body if isinstance(s, ast.AnnAssign)]
                if missing:
                    raise Refused(c.node.lineno, c.name, f"`{c.name}` has fields and no `__init__` that assigns them",
                                   "aot/unset-field")
                continue
            flat = ast.copy_location(ast.ClassDef(name=c.name, bases=[], keywords=[], body=body, decorator_list=[],
                                                  type_params=[]), roots[c.root.name])
            field_check.check([flat], tree, lambda *f: found.append(f))
        joined.findings += [joined.original(Finding(self.path.name, line, "error", None, "aot/unset-field", name, message, None))
                            for line, name, message in dict.fromkeys(found)]


def _unquoted(a: ast.expr | None) -> ast.expr | None:
    if isinstance(a, ast.Constant) and isinstance(a.value, str):
        try:
            return ast.parse(a.value, mode="eval").body
        except SyntaxError:
            return a
    return a


def _plain(e: ast.expr) -> bool:
    """A name, or fields and items of one: reading it twice is reading it once."""
    return isinstance(e, ast.Name) or isinstance(e, ast.Attribute) and _plain(e.value) \
        or isinstance(e, ast.Subscript) and _plain(e.value) and (isinstance(e.slice, ast.Constant) or _plain(e.slice))


def _only_none(message: str) -> bool:
    """Whether an error is about None alone: `NoneType` has no such attribute, `C | None` where a `C` is wanted."""
    if "`NoneType`" in message:
        return True
    m = re.search(r"`([^`]*)` is not assignable to .*?`([^`]*)`[^`]*$", message.splitlines()[0])
    return m is not None and m.group(1) in (f"{m.group(2)} | None", f"None | {m.group(2)}")
