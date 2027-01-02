"""AOT mode: `weakref.ref` (#735; Python's own form, agreed by the leader 2027-01-02, agent proposal).

A weak reference to an instance of the program's class C is an instance of a hidden class `_tpw_C`:

    import weakref
    up: "weakref.ref[C] | None"         up: "_tpw_C | None"
    self.up = weakref.ref(c)            self.up = _tpw_C_of(c)
    o = r()                             o = r._tp_get()

The two bodies are the emitter's (`Gen.native_body`). An object has one such instance at most, as CPython has one `ref` without a callback
for an object, so `is` between references answers as there. The object points to it and it back to the object, neither counted:
whichever goes first empties the other's pointer.

A weak reference shows when its object dies. So a class that is referenced weakly, and every class that holds one, is counted
as exactly as a class with `__del__` is (`classes._del_analysis`): never virtual, never in a region, each reference released where CPython
releases it.

Every rewrite stays inside its line, and Pyrefly types the rewritten source. What class `x` is in `weakref.ref(x)` is read from the source:
`self`, an annotation, or what the name was given; where that does not say it, the program is refused.
"""
from __future__ import annotations

import ast
import re

PREFIX = "_tpw_"
NATIVE = "weak"
_HELPERS = """

class {W}:
    def __init__(self) -> None:
        pass

    def _tp_get(self) -> {C} | None:
        return None


def {W}_of(x: {C}) -> {W}:
    return {W}()
"""


def target(cls: str | None) -> str | None:
    """The class the hidden class `cls` refers to; None for another class."""
    return cls[len(PREFIX):] if cls is not None and cls.startswith(PREFIX) else None


def maker(function: str) -> str | None:
    """`C` for the function `_tpw_C_of`."""
    return function[len(PREFIX):-3] if function.startswith(PREFIX) and function.endswith("_of") else None


def is_helper(s: ast.stmt) -> bool:
    return isinstance(s, (ast.ClassDef, ast.FunctionDef)) and s.name.startswith(PREFIX)


def mark(tree: ast.Module) -> None:
    """The hidden classes are the emitter's."""
    for s in tree.body:
        if isinstance(s, ast.ClassDef) and is_helper(s):
            s.tp_native = NATIVE                    # type: ignore[attr-defined]


def plain_words(message: str) -> str:
    """`message` with the hidden names as the source has them."""
    message = re.sub(rf"{PREFIX}(\w+?)_of\(", "weakref.ref(", message)
    message = re.sub(rf"{PREFIX}(\w+?)_of\b", "weakref.ref", message)
    return re.sub(rf"{PREFIX}(\w+)", r"weakref.ref[\1]", message).replace("._tp_get()", "()")


def rewrite(source: str) -> tuple[str, list[tuple[int, str, str]]]:
    """The source with every weak reference written as above, and (line, name, what is wrong) for what has no form."""
    if "weakref" not in source:
        return source, []
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return source, []
    p = _Pass(source, tree)
    return (p.run(), p.problems) if p.mods or p.refs else (source, [])


class _Pass:
    def __init__(self, source: str, tree: ast.Module) -> None:
        self.tree = tree
        self.lines = source.split("\n")
        self.edits: list[tuple[int, int, int, str]] = []        # (line, from, to, text), columns in bytes
        self.problems: list[tuple[int, str, str]] = []
        self.mods: set[str] = set()
        self.refs: set[str] = set()
        self.used: list[str] = []
        self.imports: list[ast.stmt] = []
        for s in tree.body:
            if isinstance(s, ast.Import) and len(s.names) == 1 and s.names[0].name == "weakref":
                self.mods.add(s.names[0].asname or "weakref")
                self.imports.append(s)
            elif isinstance(s, ast.ImportFrom) and s.level == 0 and s.module == "weakref":
                self.imports.append(s)
                for a in s.names:
                    if a.name == "ref":
                        self.refs.add(a.asname or "ref")
                    else:
                        self.problem(s, f"weakref.{a.name}", f"`weakref.{a.name}`: an AOT program has `weakref.ref` only")
        self.classes = {s.name: s for s in tree.body if isinstance(s, ast.ClassDef)}
        self.functions = {s.name: s for s in tree.body if isinstance(s, ast.FunctionDef)}
        methods = {m.name for c in self.classes.values() for m in c.body if isinstance(m, ast.FunctionDef)}
        self.weak_fields = {x.target.id for c in self.classes.values() for x in c.body if isinstance(x, ast.AnnAssign)
                            and isinstance(x.target, ast.Name) and self.spelled(x.annotation)} - methods

    def problem(self, n: ast.AST, name: str, text: str) -> None:
        self.problems.append((getattr(n, "lineno", 1), name, text))

    # -- text

    def edit(self, line: int, a: int, b: int, text: str) -> None:
        self.edits.append((line, a, b, text))

    def replace(self, n: ast.expr, text: str) -> None:
        if n.lineno != n.end_lineno:
            self.problem(n, "weakref.ref", "a `weakref.ref` expression is written over several lines: write it in one")
            return
        self.edit(n.lineno, n.col_offset, n.end_col_offset, text)       # type: ignore[arg-type]

    # -- what things are

    def is_ref(self, n: ast.AST) -> bool:
        return isinstance(n, ast.Name) and n.id in self.refs or (
            isinstance(n, ast.Attribute) and n.attr == "ref" and isinstance(n.value, ast.Name) and n.value.id in self.mods)

    def spelled(self, ann: ast.expr | None) -> bool:
        """Does the annotation name a weak reference."""
        if isinstance(ann, ast.Constant) and isinstance(ann.value, str):
            try:
                ann = ast.parse(ann.value, mode="eval").body
            except SyntaxError:
                return False
        return ann is not None and any(isinstance(n, ast.Subscript) and self.is_ref(n.value) for n in ast.walk(ann))

    def named(self, ann: ast.expr | None) -> str | None:
        """The one class of the program an annotation `C`, `"C"`, `C | None` or `Optional[C]` names."""
        if isinstance(ann, ast.Constant) and isinstance(ann.value, str):
            try:
                ann = ast.parse(ann.value, mode="eval").body
            except SyntaxError:
                return None
        if isinstance(ann, ast.Name):
            return ann.id if ann.id in self.classes else None
        if isinstance(ann, ast.BinOp) and isinstance(ann.op, ast.BitOr):
            sides = [x for x in (ann.left, ann.right) if not (isinstance(x, ast.Constant) and x.value is None)]
            return self.named(sides[0]) if len(sides) == 1 else None
        if isinstance(ann, ast.Subscript) and ast.unparse(ann.value) in ("Optional", "typing.Optional"):
            return self.named(ann.slice)
        return None

    def item(self, ann: ast.expr | None) -> str | None:
        """The class of the items of `list[C]`, or of the values of `dict[K, C]`."""
        if isinstance(ann, ast.Constant) and isinstance(ann.value, str):
            try:
                ann = ast.parse(ann.value, mode="eval").body
            except SyntaxError:
                return None
        if isinstance(ann, ast.Subscript) and isinstance(ann.value, ast.Name) and ann.value.id in ("list", "dict"):
            s = ann.slice
            return self.named(s.elts[-1] if isinstance(s, ast.Tuple) else s)
        return None

    def annotation_of(self, e: ast.expr, fn: ast.FunctionDef, owner: str | None) -> ast.expr | None:
        """The annotation that says what `e` is: of a field, a parameter or a local."""
        if isinstance(e, ast.Attribute):
            c = self.class_of(e.value, fn, owner)
            return next((x.annotation for x in self.classes[c].body if isinstance(x, ast.AnnAssign)
                         and isinstance(x.target, ast.Name) and x.target.id == e.attr), None) if c is not None else None
        if isinstance(e, ast.Name):
            for a in fn.args.posonlyargs + fn.args.args + fn.args.kwonlyargs:
                if a.arg == e.id:
                    return a.annotation
            return next((s.annotation for s in ast.walk(fn) if isinstance(s, ast.AnnAssign)
                         and isinstance(s.target, ast.Name) and s.target.id == e.id), None)
        return None

    def class_of(self, e: ast.expr, fn: ast.FunctionDef, owner: str | None, depth: int = 0) -> str | None:
        """The class of the program `e` is an instance of, as far as the source says it."""
        if depth > 8:
            return None
        if isinstance(e, ast.Call):
            if isinstance(e.func, ast.Name):
                if e.func.id in self.classes:
                    return e.func.id
                f = self.functions.get(e.func.id)
                return self.named(f.returns) if f is not None else None
            if isinstance(e.func, ast.Attribute):
                c = self.class_of(e.func.value, fn, owner, depth + 1)
                m = next((m for m in self.classes[c].body if isinstance(m, ast.FunctionDef) and m.name == e.func.attr),
                         None) if c is not None else None
                return self.named(m.returns) if m is not None else None
            return None
        if isinstance(e, ast.Subscript):
            return self.item(self.annotation_of(e.value, fn, owner)) or self.items_of(e.value, fn, owner, depth)
        if isinstance(e, ast.Name) and owner is not None and fn.args.args and e.id == fn.args.args[0].arg \
                and fn.args.args[0].annotation is None:
            return owner
        ann = self.annotation_of(e, fn, owner)
        if ann is not None:
            return self.named(ann)
        if isinstance(e, ast.Name):
            found = {self.class_of(s.value, fn, owner, depth + 1) for s in ast.walk(fn) if isinstance(s, ast.Assign)
                     and any(isinstance(t, ast.Name) and t.id == e.id for t in s.targets)
                     and not (isinstance(s.value, ast.Constant) and s.value.value is None)}
            found |= {self.item(self.annotation_of(s.iter, fn, owner)) or self.items_of(s.iter, fn, owner, depth)
                      for s in ast.walk(fn) if isinstance(s, ast.For) and isinstance(s.target, ast.Name) and s.target.id == e.id}
            return found.pop() if len(found) == 1 else None
        return None

    def items_of(self, e: ast.expr, fn: ast.FunctionDef, owner: str | None, depth: int) -> str | None:
        """The class of the items of a local given a display `[C(1), C(2)]`."""
        if not isinstance(e, ast.Name):
            return None
        found = {self.class_of(x, fn, owner, depth + 1) for s in ast.walk(fn) if isinstance(s, ast.Assign)
                 and isinstance(s.value, ast.List) and any(isinstance(t, ast.Name) and t.id == e.id for t in s.targets)
                 for x in s.value.elts}
        return found.pop() if len(found) == 1 else None

    # -- the pass

    def hidden(self, cls: str) -> str:
        if cls not in self.used:
            self.used.append(cls)
        return PREFIX + cls

    def annotation(self, n: ast.Subscript) -> None:
        name = n.slice.value if isinstance(n.slice, ast.Constant) else n.slice.id if isinstance(n.slice, ast.Name) else None
        if name in self.classes:
            self.replace(n, self.hidden(name))          # type: ignore[arg-type]
        else:
            self.problem(n, "weakref.ref", f"`{ast.unparse(n)}`: a weak reference is to an instance of a class of the program")

    def quoted(self, n: ast.Constant) -> None:
        """`"weakref.ref[C] | None"`, edited inside its quotes."""
        names = [rf"{re.escape(m)}\s*\.\s*ref" for m in self.mods] + [re.escape(r) for r in self.refs]
        line = self.lines[n.lineno - 1].encode()
        if n.lineno != n.end_lineno:
            self.problem(n, "weakref.ref", "an annotation with `weakref.ref` is written over several lines: write it in one")
            return
        text = line[n.col_offset:n.end_col_offset].decode()

        def one(m: re.Match[str]) -> str:
            if m.group(1) in self.classes:
                return self.hidden(m.group(1))
            self.problem(n, "weakref.ref", f"`{m.group()}`: a weak reference is to an instance of a class of the program")
            return m.group()

        new = re.sub(rf"(?<![\w.])(?:{'|'.join(names)})\s*\[\s*(\w+)\s*\]", one, text)
        if new != text:
            self.edit(n.lineno, n.col_offset, n.end_col_offset, new)        # type: ignore[arg-type]

    def run(self) -> str:
        for s in self.imports:
            for k in range(s.lineno, s.end_lineno + 1):                     # type: ignore[operator]
                self.edit(k, 0, len(self.lines[k - 1].encode()), "")
        for s in self.tree.body:
            if s in self.imports:
                continue
            if isinstance(s, ast.ClassDef):
                for x in s.body:
                    self.visit(x, x if isinstance(x, ast.FunctionDef) else None, s.name)
            else:
                self.visit(s, s if isinstance(s, ast.FunctionDef) else None, None)
        for line, a, b, text in sorted(self.edits, key=lambda e: (e[0], e[1], e[2]), reverse=True):
            raw = self.lines[line - 1].encode()
            self.lines[line - 1] = (raw[:a] + text.encode() + raw[b:]).decode()
        out = "\n".join(self.lines)
        for c in self.used:
            out = out.rstrip("\n") + "\n" + _HELPERS.format(W=PREFIX + c, C=c)
        return out

    def visit(self, n: ast.AST, fn: ast.FunctionDef | None, owner: str | None) -> None:
        if isinstance(n, ast.Constant) and isinstance(n.value, str):
            return
        if isinstance(n, (ast.arg, ast.AnnAssign)) and isinstance(n.annotation, ast.Constant):
            self.quoted(n.annotation)
        if isinstance(n, ast.FunctionDef) and isinstance(n.returns, ast.Constant):
            self.quoted(n.returns)
        if isinstance(n, ast.Subscript) and self.is_ref(n.value):
            self.annotation(n)
            return
        if isinstance(n, ast.Subscript) and isinstance(n.slice, ast.Constant):
            self.quoted(n.slice)                                    # list["weakref.ref[C]"]
        if isinstance(n, ast.Compare) and any(isinstance(o, (ast.Eq, ast.NotEq)) for o in n.ops) \
                and fn is not None and any(self.weak(x, fn, owner) for x in [n.left, *n.comparators]):
            self.problem(n, "weakref.ref", f"`{ast.unparse(n)}`: compare weak references with `is`, or the objects they give "
                         "(`==` compares the objects while they live)")
        if isinstance(n, ast.Call):
            if self.is_ref(n.func):
                self.make(n, fn, owner)
                for a in n.args:
                    self.visit(a, fn, owner)
                return
            if fn is not None and not n.args and not n.keywords and self.weak(n.func, fn, owner):
                f = n.func
                if f.end_lineno == n.end_lineno:
                    self.edit(f.end_lineno, f.end_col_offset, f.end_col_offset, "._tp_get")         # type: ignore[arg-type]
                else:
                    self.problem(n, "weakref.ref", "a call is written over several lines: write it in one")
        elif isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id in self.mods:
            self.problem(n, f"weakref.{n.attr}", f"`weakref.{n.attr}`: an AOT program has `weakref.ref` only"
                         if n.attr != "ref" else "`weakref.ref` without an object or `[C]`")
            return
        for c in ast.iter_child_nodes(n):
            self.visit(c, fn, owner)

    def weak(self, e: ast.expr, fn: ast.FunctionDef, owner: str | None) -> bool:
        """`e` is a weak reference. Only an instance of a program's class is ever called in an AOT program: a name that is bound in the
        function, or an item, can be nothing else, and a method wins over a field of its name."""
        if isinstance(e, ast.Attribute):
            return e.attr in self.weak_fields
        if isinstance(e, ast.Name):
            if self.spelled(self.annotation_of(e, fn, owner)):
                return True
            return any(isinstance(s, ast.Assign) and any(isinstance(t, ast.Name) and t.id == e.id for t in s.targets)
                       and (isinstance(s.value, ast.Call) and (self.is_ref(s.value.func) or self.gives(s.value, fn, owner))
                            or isinstance(s.value, (ast.Name, ast.Attribute, ast.Subscript)) and not (
                                isinstance(s.value, ast.Name) and s.value.id == e.id) and self.weak(s.value, fn, owner))
                       or isinstance(s, ast.For) and isinstance(s.target, ast.Name) and s.target.id == e.id
                       and self.spelled(self.annotation_of(s.iter, fn, owner)) for s in ast.walk(fn))
        if isinstance(e, ast.Subscript):
            return self.spelled(self.annotation_of(e.value, fn, owner))
        if isinstance(e, ast.Call):
            return self.is_ref(e.func) or self.gives(e, fn, owner)
        return False

    def gives(self, c: ast.Call, fn: ast.FunctionDef, owner: str | None) -> bool:
        """The call of a function or a method that is declared to return a weak reference."""
        if isinstance(c.func, ast.Name):
            f = self.functions.get(c.func.id)
            return f is not None and self.spelled(f.returns)
        if isinstance(c.func, ast.Attribute):
            o = self.class_of(c.func.value, fn, owner)
            return o is not None and any(isinstance(m, ast.FunctionDef) and m.name == c.func.attr and self.spelled(m.returns)
                                         for m in self.classes[o].body)
        return False

    def make(self, n: ast.Call, fn: ast.FunctionDef | None, owner: str | None) -> None:
        if len(n.args) != 1 or n.keywords or isinstance(n.args[0], ast.Starred):
            self.problem(n, "weakref.ref", f"`{ast.unparse(n)}`: `weakref.ref` takes one object, and no callback, in an AOT program")
            return
        cls = self.class_of(n.args[0], fn, owner) if fn is not None else None
        if cls is None:
            self.problem(n, "weakref.ref", f"`{ast.unparse(n)}`: a weak reference is to an instance of a class of the program, and what "
                         f"`{ast.unparse(n.args[0])}` is cannot be read from the source: give it a name with an annotation first")
            return
        self.replace(n.func, f"{self.hidden(cls)}_of")
