"""AOT mode: `int | None`, `float | None` and `bool | None` (#443, item approved by the leader 2026-12-23; this form of it is
an agent proposal).

A value of `int | None` is None or an instance of a hidden class that holds the int, so everything the AOT mode does for a
`C | None` (parameters, returns, fields, locals, `is None`, the proof that a value is not None where it is used) holds for it:

    def find(...) -> int | None:            def find(...) -> _tpo_int | None:
        return i                                return _tpo_int(i)
    at = find(...)                          at: _tpo_int | None = find(...)
    if at is not None:                      if at is not None:
        print(at + 1, at)                       print(at.v + 1, _tpo_int_text(at))

Every rewrite is an edit inside its line, so lines are those of the file, and Pyrefly types the rewritten source. A use as an
int is always `.v`: the front end refuses it where the value is not proved not None, as for a class. The program itself was
type checked as written, before this. What is optional is known from annotations, and a local from what it is given.

`d.get(k)` of a dict of such numbers is one too (`_GET`): a lookup with a rare default, and another one only when that default
comes back. The answer is always that of one lookup, so with threads it is one the dict gave at some moment of the call, as in
CPython.
"""
from __future__ import annotations

import ast
import copy
import re
from dataclasses import dataclass

from typedpython import aotweak

PREFIX = "_tpo_"
KINDS = ("int", "float", "bool")

_HELPERS = """

class {C}:
    v: {T}

    def __init__(self, v: {T}) -> None:
        self.v = v


def {C}_text(x: {C} | None) -> str:
    if x is None:
        return "None"
    return str(x.v)


def {C}_true(x: {C} | None) -> bool:
    if x is None:
        return False
    return {TRUE}


def {C}_is(x: {C} | None, v: {T}) -> bool:
    if x is None:
        return False
    return x.v == v


def {C}_si(v: {T}, x: {C} | None) -> bool:
    if x is None:
        return False
    return v == x.v


def {C}_same(x: {C} | None, y: {C} | None) -> bool:
    if x is None or y is None:
        return x is None and y is None
    return x.v == y.v
"""
_OR = """

def {C}_or(x: {C} | None, y: {T}) -> {T}:
    if x is None:
        return y
    if {TRUE}:
        return x.v
    return y
"""
_GET = """

def {NAME}(d: dict[{K}, {T}], k: {K}) -> {C} | None:
    v = d.get(k, {RARE})
    if v != {RARE}:
        return {C}(v)
    if k not in d:
        return None
    try:
        return {C}(d[k])
    except KeyError:
        return None
"""
_RARE = {"int": "-4611686018427387847", "float": "-1.6e308", "bool": "False"}       # (any value is right; a rare one is fast)
_TRUE = {"int": "x.v != 0", "float": "x.v != 0.0", "bool": "x.v"}
_SPELLED = re.compile(r"(?:(int|float|bool)\|None|None\|(int|float|bool)|(?:typing\.)?Optional\[(int|float|bool)\])")
_AUG = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.FloorDiv: "//", ast.Mod: "%", ast.Div: "/", ast.Pow: "**",
        ast.BitAnd: "&", ast.BitOr: "|", ast.BitXor: "^", ast.LShift: "<<", ast.RShift: ">>"}


def kind_of(ann: ast.expr | None) -> str | None:
    """`int | None` (in any spelling, quoted or not) -> "int"."""
    if ann is None:
        return None
    text = ann.value if isinstance(ann, ast.Constant) and isinstance(ann.value, str) else ast.unparse(ann)
    m = _SPELLED.fullmatch(text.replace(" ", ""))
    return None if m is None else m.group(1) or m.group(2) or m.group(3)


def _dict_of(ann: ast.expr | None) -> tuple[str, str] | None:
    """`dict[str, int]` -> ("str", "int"), for the dicts whose values are numbers."""
    if isinstance(ann, ast.Constant) and isinstance(ann.value, str):
        try:
            ann = ast.parse(ann.value, mode="eval").body
        except SyntaxError:
            return None
    if not (isinstance(ann, ast.Subscript) and isinstance(ann.value, ast.Name) and ann.value.id == "dict"
            and isinstance(ann.slice, ast.Tuple) and len(ann.slice.elts) == 2):
        return None
    key, value = ann.slice.elts
    names = {n.id for n in ast.walk(key) if isinstance(n, ast.Name)}
    return (ast.unparse(key), value.id) if isinstance(value, ast.Name) and value.id in KINDS \
        and names <= {"int", "str", "bool", "tuple"} else None


def _is_get(n: ast.AST) -> bool:
    return isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "get" and len(n.args) == 1 \
        and not n.keywords and not isinstance(n.args[0], ast.Starred)


def held(cls: str | None) -> str | None:
    """"int" for the class that holds the int of an `int | None`; None for a class of the program."""
    return cls[len(PREFIX):] if cls is not None and cls.startswith(PREFIX) and cls[len(PREFIX):] in KINDS else None


def is_helper(s: ast.stmt) -> bool:
    return isinstance(s, (ast.ClassDef, ast.FunctionDef)) and s.name.startswith(PREFIX)


def shown(cls: str) -> str:
    """The name a message gives the class `cls`: `int` for the class that holds an int."""
    return cls[len(PREFIX):] if cls.startswith(PREFIX) else cls


def plain_words(message: str) -> str:
    """`message` with the hidden classes named as the types of the source."""
    message = re.sub(rf"{PREFIX}[a-z]+_get\d+\(([\w.]+), ", r"\1.get(", message)
    return re.sub(rf"{PREFIX}(int|float|bool)(_[a-z0-9_]+)?\b", r"\1 | None", message)


def rewrite(source: str) -> tuple[str, list[tuple[int, str]]]:
    """The source with every such value held as said above, and (line, what is wrong) for the uses that have no form."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return source, []
    if not any(kind_of(n) or _is_get(n) for n in ast.walk(tree) if isinstance(n, ast.expr)):
        return source, []
    p = _Pass(source, tree)
    text = p.run()
    if not p.used:
        return source, p.problems
    for k in KINDS:
        if k in p.used:
            text = text.rstrip("\n") + "\n" + _HELPERS.format(C=PREFIX + k, T=k, TRUE=_TRUE[k])
            if k in p.ors:
                text += _OR.format(C=PREFIX + k, T=k, TRUE=_TRUE[k])
            for (key, value), name in p.gets.items():
                if value == k:
                    text += _GET.format(NAME=name, C=PREFIX + k, T=k, K=key, RARE=_RARE[k])
    return text, p.problems


def hoist(tree: ast.Module) -> None:
    """The helpers `rewrite` put at the end of the file, moved before the program's first statement that is no import (the
    `if __name__ == "__main__":` block stays last)."""
    aotweak.mark(tree)                  # (#735: the hidden classes of weak references are put in the same place)
    made = [s for s in tree.body if is_helper(s) or aotweak.is_helper(s)]
    if made:
        rest = [s for s in tree.body if not (is_helper(s) or aotweak.is_helper(s))]
        at = next((k for k, s in enumerate(rest) if not isinstance(s, (ast.Import, ast.ImportFrom))
                   and not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))), len(rest))
        tree.body = rest[:at] + made + rest[at:]


def branches(tree: ast.Module) -> None:
    """`x = A if c else B` and `return A if c else B` where a branch is None or a held number: the `if` statement it means (the
    IR's conditional expression has no instances)."""
    _Branches().visit(tree)


def rebound_parameters(tree: ast.Module) -> None:
    """A parameter that holds such a number and is assigned in the body (`if n is None: n = 10`) is a local that starts as the
    parameter: `def f(_tpp_n): n = _tpp_n`. (After the calls lost their keywords. Not for a class of the program: the
    parameter would keep the first instance alive.)"""
    for fn in [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and not is_helper(n)]:
        stored = {n.id for s in fn.body for n in ast.walk(s) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
        first: list[ast.stmt] = []
        for a in fn.args.posonlyargs + fn.args.args + fn.args.kwonlyargs:
            if a.arg in stored and a.annotation is not None and ast.unparse(a.annotation).startswith(PREFIX):
                s = ast.AnnAssign(target=ast.Name(a.arg, ast.Store()), annotation=copy.deepcopy(a.annotation),
                                  value=ast.Name("_tpp_" + a.arg, ast.Load()), simple=1)
                first.append(ast.fix_missing_locations(ast.copy_location(s, a)))
                a.arg = "_tpp_" + a.arg
        fn.body[:0] = first


def held_constant(e: ast.expr) -> bool:
    """`_tpo_int(3)`: a constant default of an optional parameter."""
    return isinstance(e, ast.Call) and isinstance(e.func, ast.Name) and e.func.id.startswith(PREFIX) and len(e.args) == 1 \
        and isinstance(e.args[0].operand if isinstance(e.args[0], ast.UnaryOp) else e.args[0], ast.Constant)


class _Branches(ast.NodeTransformer):
    def visit_Assign(self, node: ast.Assign):               # type: ignore[no-untyped-def]
        if len(node.targets) != 1 or not _place(node.targets[0]):
            return node
        return self.split(node, node.value, lambda v: ast.Assign(targets=[copy.deepcopy(node.targets[0])], value=v))

    def visit_AnnAssign(self, node: ast.AnnAssign):         # type: ignore[no-untyped-def]
        if not isinstance(node.target, ast.Name) or node.value is None or not _held_branch(node.value):
            return node
        # (declared by a first None, which nothing can read before the value is given)
        first = ast.AnnAssign(target=node.target, annotation=node.annotation, value=ast.Constant(None), simple=1)
        ast.fix_missing_locations(ast.copy_location(first, node))
        return [first, self.split(node, node.value, lambda v: ast.Assign(
            targets=[ast.Name(node.target.id, ast.Store())], value=v))]                         # type: ignore[union-attr]

    def visit_Return(self, node: ast.Return):               # type: ignore[no-untyped-def]
        return node if node.value is None else self.split(node, node.value, lambda v: ast.Return(value=v))

    def split(self, node: ast.stmt, value: ast.expr, make) -> ast.stmt:                         # type: ignore[no-untyped-def]
        if not _held_branch(value):
            return node
        assert isinstance(value, ast.IfExp)

        def one(v: ast.expr) -> ast.stmt:
            s = ast.fix_missing_locations(ast.copy_location(make(v), node))
            return self.split(s, v, make)
        return ast.copy_location(ast.If(test=value.test, body=[one(value.body)], orelse=[one(value.orelse)]), node)


def _place(t: ast.expr) -> bool:
    return isinstance(t, ast.Name) or (isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name))


def _held_branch(e: ast.expr) -> bool:
    if not isinstance(e, ast.IfExp):
        return False
    return any(_none(b) or _held_branch(b) or (isinstance(b, ast.Call) and isinstance(b.func, ast.Name)
                                              and b.func.id.startswith(PREFIX)) for b in (e.body, e.orelse))


def _proved(e: ast.IfExp) -> ast.expr | None:
    """The branch of `e` that is the name the test proves not None."""
    t = e.test
    if isinstance(t, ast.Compare) and len(t.ops) == 1 and _none(t.comparators[0]) and isinstance(t.left, ast.Name):
        b = e.body if isinstance(t.ops[0], ast.IsNot) else e.orelse if isinstance(t.ops[0], ast.Is) else None
        return b if isinstance(b, ast.Name) and b.id == t.left.id else None
    return None


@dataclass
class _Sig:
    params: list[tuple[str, str | None]]
    returns: str | None
    scalar: str | None = None
    dict_: tuple[str, str] | None = None


class _Pass:
    def __init__(self, source: str, tree: ast.Module) -> None:
        self.data = source.encode()
        self.tree = tree
        starts = [0]
        for line in self.data.split(b"\n"):
            starts.append(starts[-1] + len(line) + 1)
        self.starts = starts
        self.edits: list[tuple[int, int, int, int, bytes]] = []     # (start, rank, order, end, text)
        self.problems: list[tuple[int, str]] = []
        self.used: set[str] = set()
        self.gets: dict[tuple[str, str], str] = {}                  # the kinds of a dict -> its helper for `get`
        self.ors: set[str] = set()
        self.dicts: dict[str, tuple[str, str]] = {}
        self.field_dicts: dict[str, tuple[str, str] | None] = {}
        self.functions: dict[str, _Sig] = {}
        self.methods: dict[str, _Sig | None] = {}
        self.fields: dict[str, str | None] = {}
        self.env: dict[str, str] = {}
        self.scalars: dict[str, str] = {}
        self.lists: dict[str, str] = {}
        self.returns: str | None = None
        self.annotate: dict[int, str] = {}

    # --- edits ---
    def at(self, line: int, col: int) -> int:
        return self.starts[line - 1] + col

    def span(self, n: ast.AST) -> tuple[int, int]:
        return self.at(n.lineno, n.col_offset), self.at(n.end_lineno, n.end_col_offset)     # type: ignore[attr-defined]

    def replace(self, start: int, end: int, text: str) -> None:
        self.edits.append((start, 1, len(self.edits), end, text.encode()))

    def wrap(self, n: ast.AST, before: str, after: str = ")") -> None:
        """Called before the edits inside `n`: an outer wrap opens first and closes last."""
        a, b = self.span(n)
        k = len(self.edits)
        self.edits.append((a, 0, k, a, before.encode()))
        self.edits.append((b, -1, -k, b, after.encode()))

    def token(self, left: ast.AST, right: ast.AST, old: str, new: str) -> None:
        a, b = self.span(left)[1], self.span(right)[0]
        found = re.search(old.encode(), self.data[a:b])
        assert found is not None, (old, self.data[a:b])
        self.replace(a + found.start(), a + found.end(), new)

    def cls(self, kind: str) -> str:
        self.used.add(kind)
        return PREFIX + kind

    def problem(self, n: ast.AST, text: str) -> None:
        self.problems.append((getattr(n, "lineno", 0), text))

    # --- the program ---
    def sig(self, fn: ast.FunctionDef, method: bool) -> _Sig:
        args = fn.args.posonlyargs + fn.args.args
        args = (args[1:] if method else args) + fn.args.kwonlyargs
        scalar = fn.returns.id if isinstance(fn.returns, ast.Name) and fn.returns.id in KINDS else None
        return _Sig([(a.arg, kind_of(a.annotation)) for a in args], kind_of(fn.returns), scalar,
                    _dict_of(fn.returns))

    def run(self) -> str:
        defs: list[ast.FunctionDef] = []
        for s in self.tree.body:
            if isinstance(s, ast.FunctionDef):
                self.functions[s.name] = self.sig(s, False)
                defs.append(s)
            elif isinstance(s, ast.ClassDef):
                for m in s.body:
                    for n in ast.walk(m) if isinstance(m, (ast.AnnAssign, ast.FunctionDef)) else ():
                        if isinstance(n, ast.AnnAssign) and (isinstance(n.target, ast.Attribute) or n is m):
                            at = n.target.attr if isinstance(n.target, ast.Attribute) else n.target.id  # type: ignore[union-attr]
                            of = _dict_of(n.annotation)     # (None when two classes differ)
                            self.field_dicts[at] = of if self.field_dicts.get(at, of) == of else None
                    if isinstance(m, ast.AnnAssign) and isinstance(m.target, ast.Name):
                        self.declare(self.fields, m.target.id, kind_of(m.annotation), m, "field")
                        if kind_of(m.annotation):
                            self.annotation(m.annotation)
                            if m.value is not None:
                                self.coerce(m.value, kind_of(m.annotation))                     # type: ignore[arg-type]
                    elif isinstance(m, ast.FunctionDef):
                        for n in ast.walk(m):                   # (`self.best: int | None = None`)
                            if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Attribute):
                                self.declare(self.fields, n.target.attr, kind_of(n.annotation), n, "field")
                        sig = self.sig(m, True)
                        if m.name == "__init__":
                            self.functions[s.name] = sig
                        else:
                            old = self.methods.get(m.name)
                            if old is not None and [k for _, k in old.params] + [old.returns] \
                                    != [k for _, k in sig.params] + [sig.returns]:
                                self.problem(m, f"two classes have a method `{m.name}`, one of them with an optional number "
                                                "where the other has none: give one of them another name")
                            self.methods[m.name] = sig
                        defs.append(m)
        for fn in defs:
            self.function(fn)
        self.env, self.scalars, self.dicts, self.returns = {}, {}, {}, None
        for s in self.tree.body:
            if not isinstance(s, (ast.FunctionDef, ast.ClassDef)):
                if isinstance(s, ast.If):
                    self.infer(s.body)
                self.stmt(s)
        out, pos = bytearray(), 0
        for start, _rank, _order, end, text in sorted(self.edits, key=lambda e: e[:3]):
            out += self.data[pos:start] + text
            pos = max(pos, end)
        return (bytes(out) + self.data[pos:]).decode()

    def declare(self, table: dict, name: str, kind: str | None, n: ast.AST, what: str) -> None:
        if name in table and table[name] != kind:
            self.problem(n, f"two classes have a {what} `{name}`, one of them an optional number: give one of them another name")
        table[name] = kind

    def annotation(self, ann: ast.expr) -> None:
        k = kind_of(ann)
        if k is not None:
            self.replace(*self.span(ann), f"{self.cls(k)} | None")

    def function(self, fn: ast.FunctionDef) -> None:
        self.env, self.scalars, self.lists, self.returns = {}, {}, {}, kind_of(fn.returns)
        self.dicts = {}
        a = fn.args
        args = a.posonlyargs + a.args + a.kwonlyargs
        for p in args:
            k = kind_of(p.annotation)
            if (item := _item(p.annotation)) is not None:
                self.lists[p.arg] = item
            if (of := _dict_of(p.annotation)) is not None:
                self.dicts[p.arg] = of
            if k is not None:
                self.env[p.arg] = k
                self.annotation(p.annotation)                                                   # type: ignore[arg-type]
            elif isinstance(p.annotation, ast.Name) and p.annotation.id in KINDS:
                self.scalars[p.arg] = p.annotation.id
        plain = a.posonlyargs + a.args
        for p, d in [*zip(plain[len(plain) - len(a.defaults):], a.defaults), *zip(a.kwonlyargs, a.kw_defaults)]:
            if d is not None and p.arg in self.env:
                self.coerce(d, self.env[p.arg])
        if fn.returns is not None:
            self.annotation(fn.returns)
        self.infer(fn.body)
        for s in fn.body:
            self.stmt(s)

    # --- which locals are optional ---
    def infer(self, body: list[ast.stmt]) -> None:
        nodes = [n for s in body for n in ast.walk(s)]
        declared: set[str] = set(self.env) | set(self.scalars)
        given: dict[str, list[ast.Assign]] = {}
        for n in nodes:
            if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
                declared.add(n.target.id)
                k = kind_of(n.annotation)
                if (item := _item(n.annotation)) is not None:
                    self.lists[n.target.id] = item
                if (of := _dict_of(n.annotation)) is not None:
                    self.dicts[n.target.id] = of
                if k is not None:
                    self.env[n.target.id] = k
                elif isinstance(n.annotation, ast.Name) and n.annotation.id in KINDS:
                    self.scalars[n.target.id] = n.annotation.id
            elif isinstance(n, ast.For) and isinstance(n.target, ast.Name) and isinstance(n.iter, ast.Call) \
                    and isinstance(n.iter.func, ast.Name) and n.iter.func.id == "range":
                self.scalars.setdefault(n.target.id, "int")
            elif isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
                given.setdefault(n.targets[0].id, []).append(n)
        for n in nodes:
            if isinstance(n, ast.For) and isinstance(n.target, ast.Name) and (item := self.item(n.iter)) is not None:
                self.scalars.setdefault(n.target.id, item)
        changed = True
        while changed:
            changed = False
            for name, sites in given.items():
                if name not in declared and name not in self.dicts and None not in (of := {self.dict_of(s.value) for s in sites}) \
                        and len(of) == 1:
                    self.dicts[name] = of.pop()                                                 # type: ignore[assignment]
                    changed = True
                if name in declared:
                    continue
                kinds = {self.opt(s.value) for s in sites} - {None}
                none = any(isinstance(s.value, ast.Constant) and s.value.value is None for s in sites)
                rest = {self.scalar(s.value) for s in sites if not _none(s.value) and self.opt(s.value) is None}
                if len(kinds) == 1:
                    k = next(iter(kinds))
                elif none and len(rest) == 1 and None not in rest:
                    k = next(iter(rest))
                elif not none and not kinds and len(rest) == 1 and None not in rest:
                    if name not in self.scalars:
                        self.scalars[name] = next(iter(rest))                                   # type: ignore[assignment]
                        changed = True
                    continue
                else:
                    continue
                if self.env.get(name) != k:
                    self.env[name] = k                                                          # type: ignore[assignment]
                    self.scalars.pop(name, None)
                    declared.add(name)
                    first = min(sites, key=lambda s: (s.lineno, s.col_offset))
                    self.annotate[id(first)] = k                                                # type: ignore[assignment]
                    changed = True

    def opt(self, e: ast.expr) -> str | None:
        """The kind of an expression that is an int (float, bool) or None."""
        if isinstance(e, ast.Name):
            return self.env.get(e.id)
        if isinstance(e, ast.Attribute):
            return self.fields.get(e.attr)
        if isinstance(e, ast.Call):
            if (of := self.got(e)) is not None:
                return of[1]
            s = self.called(e)
            return None if s is None else s.returns
        if isinstance(e, ast.IfExp):
            sure = _proved(e)                   # (`x if x is not None else 0` is a number)
            k = None if e.body is sure else self.opt(e.body)
            k = k or (None if e.orelse is sure else self.opt(e.orelse))
            if k is None and _none(e.body) != _none(e.orelse):
                k = self.scalar(e.orelse if _none(e.body) else e.body)
            return k
        return None

    def got(self, e: ast.expr) -> tuple[str, str] | None:
        """The kinds of the dict of `d.get(k)`, None for anything else."""
        return self.dict_of(e.func.value) if _is_get(e) else None               # type: ignore[attr-defined]

    def dict_of(self, e: ast.expr) -> tuple[str, str] | None:
        """The kinds of a dict of numbers: a name, a field, a call, or a display whose text shows them."""
        if isinstance(e, ast.Name):
            return self.dicts.get(e.id)
        if isinstance(e, ast.Attribute):
            return self.field_dicts.get(e.attr)
        if isinstance(e, ast.Call):
            s = self.called(e)
            return None if s is None else s.dict_
        if isinstance(e, ast.Dict) and e.keys:
            keys = {type(k.value).__name__ if isinstance(k, ast.Constant) else None for k in e.keys}
            values = {self.scalar(v) for v in e.values}
            if len(keys) == len(values) == 1 and keys <= {"int", "str", "bool"} and None not in values:
                return keys.pop(), values.pop()                                 # type: ignore[return-value]
        return None

    def called(self, e: ast.Call) -> _Sig | None:
        if isinstance(e.func, ast.Name):
            return None if e.func.id in self.env or e.func.id in self.scalars else self.functions.get(e.func.id)
        if isinstance(e.func, ast.Attribute):
            return self.methods.get(e.func.attr)
        return None

    def scalar(self, e: ast.expr) -> str | None:
        """The kind of a plain number, where the text alone shows it."""
        if isinstance(e, ast.Constant) and type(e.value).__name__ in KINDS:
            return type(e.value).__name__
        if isinstance(e, ast.Name):
            return self.scalars.get(e.id) or self.env.get(e.id)
        if isinstance(e, ast.Call):
            if isinstance(e.func, ast.Name) and e.func.id not in self.functions:
                return {"len": "int", "int": "int", "ord": "int", "float": "float", "bool": "bool"}.get(e.func.id)
            s = self.called(e)
            return None if s is None else s.scalar
        if isinstance(e, ast.UnaryOp) and isinstance(e.op, (ast.USub, ast.UAdd)):
            k = self.scalar(e.operand)
            return "int" if k == "bool" else k
        if isinstance(e, ast.BinOp) and isinstance(e.op, (ast.Add, ast.Sub, ast.Mult, ast.FloorDiv, ast.Mod)):
            pair = {self.scalar(e.left), self.scalar(e.right)}
            return None if None in pair else "float" if "float" in pair else "int"
        if isinstance(e, ast.Compare):
            return "bool"
        if isinstance(e, ast.IfExp):
            pair = {self.scalar(e.body), self.scalar(e.orelse)}
            return pair.pop() if len(pair) == 1 and self.opt(e) is None else None
        if isinstance(e, ast.Subscript) and not isinstance(e.slice, ast.Slice):
            return self.item(e.value)
        return None

    def item(self, e: ast.expr) -> str | None:
        """The kind of the items of a list of numbers, known by an annotation (a name, a field through the class is not)."""
        return self.lists.get(e.id) if isinstance(e, ast.Name) else None

    # --- statements ---
    def stmt(self, s: ast.stmt) -> None:
        if isinstance(s, ast.AnnAssign) and (k := kind_of(s.annotation)) is not None:
            self.annotation(s.annotation)
            if not isinstance(s.target, ast.Name):
                self.value(s.target)
            if s.value is not None:
                self.coerce(s.value, k)
        elif isinstance(s, ast.Assign):
            kinds = [self.env.get(t.id) if isinstance(t, ast.Name) else
                     self.fields.get(t.attr) if isinstance(t, ast.Attribute) else None for t in s.targets]
            for t in s.targets:
                self.target(t)
            if id(s) in self.annotate:
                self.replace(*(self.span(s.targets[0])[1],) * 2, f": {self.cls(self.annotate[id(s)])} | None")
            if any(kinds):
                if len(set(kinds)) > 1:
                    self.problem(s, f"`{_src(s)}` gives one value to an optional number and to something else: write two assignments")
                self.coerce(s.value, next(k for k in kinds if k))
            else:
                self.value(s.value)
        elif isinstance(s, ast.AugAssign) and (k := self.opt(s.target)) is not None:
            op = _AUG.get(type(s.op))
            if op is None or (isinstance(s.target, ast.Attribute) and not isinstance(s.target.value, ast.Name)):
                self.problem(s, f"`{_src(s)}` on an optional number is not in the AOT mode: write the assignment")
                return
            t = _src(s.target)
            self.replace(self.span(s.target)[1], self.span(s.value)[0], f" = {self.cls(k)}({t}.v {op} (")
            if self.data[self.span(s.target)[1]:self.span(s.value)[0]].count(b"("):
                self.problem(s, f"`{_src(s)}`: write the right side without parentheses around it, or as an assignment")
            self.edits.append((self.span(s.value)[1], -1, 1, self.span(s.value)[1], b"))"))
            self.value(s.value)
        elif isinstance(s, ast.Return) and self.returns is not None and s.value is not None:
            self.coerce(s.value, self.returns)
        elif isinstance(s, (ast.If, ast.While)):
            self.cond(s.test)
            for x in s.body + s.orelse:
                self.stmt(x)
        elif isinstance(s, ast.Assert):
            self.cond(s.test)
            if s.msg is not None:
                self.value(s.msg)
        else:
            if isinstance(s, (ast.For, ast.AsyncFor)):
                self.target(s.target, bind=True)
            for f, v in ast.iter_fields(s):
                if f == "target" and isinstance(s, ast.For):
                    continue
                for x in v if isinstance(v, list) else [v]:
                    if isinstance(x, ast.stmt):
                        self.stmt(x)
                    elif isinstance(x, ast.ExceptHandler):
                        for y in x.body:
                            self.stmt(y)
                    elif isinstance(x, ast.withitem):
                        self.value(x.context_expr)
                        if x.optional_vars is not None:
                            self.target(x.optional_vars, bind=True)
                    elif isinstance(x, ast.expr):
                        self.value(x)

    def target(self, t: ast.expr, bind: bool = False) -> None:
        if isinstance(t, (ast.Tuple, ast.List)):
            for x in t.elts:
                self.target(x, True)
        elif bind and self.opt(t) is not None:
            self.problem(t, f"`{_src(t)}` holds a {self.opt(t)} or None, and is bound by a loop or an unpacking here, which an "
                            "AOT program does not do: use another name and assign it")
        elif isinstance(t, ast.Attribute):
            self.value(t.value)
        elif not isinstance(t, ast.Name):
            self.value(t)

    # --- expressions ---
    def coerce(self, e: ast.expr, kind: str) -> None:
        """`e` where an optional of `kind` is wanted."""
        if _none(e):
            return
        if isinstance(e, ast.IfExp):
            self.cond(e.test)
            self.coerce(e.body, kind)
            self.coerce(e.orelse, kind)
            return
        k = self.opt(e)
        if k is None:
            got = self.scalar(e)
            if got is not None and got != kind:
                self.problem(e, f"`{_src(e)}` is {_a(got)} where `{kind} | None` is wanted (CPython keeps it {_a(got)}): "
                                f"write {_a(kind)}")
            self.wrap(e, self.cls(kind) + "(")
            self.value(e)
            return
        if k != kind:
            self.problem(e, f"`{_src(e)}` is `{k} | None` where `{kind} | None` is wanted")
        self.raw(e)

    def raw(self, e: ast.expr) -> None:
        """The optional expression `e` as it is (the object or None)."""
        if isinstance(e, ast.IfExp):
            self.coerce(e, self.opt(e))                                                         # type: ignore[arg-type]
        elif isinstance(e, ast.Attribute):
            self.value(e.value)
        elif isinstance(e, ast.Call) and (of := self.got(e)) is not None:
            d, key = e.func.value, e.args[0]                                    # type: ignore[attr-defined]
            name = self.gets.setdefault(of, f"{self.cls(of[1])}_get{len(self.gets)}")
            self.wrap(e, f"{name}(", "")
            self.value(d)
            self.token(d, key, r"\.\s*get\s*\(", ", ")
            self.value(key)
        elif isinstance(e, ast.Call):
            self.call(e)

    def cond(self, e: ast.expr) -> None:
        """`e` where only its truth is used."""
        k = self.opt(e)
        if k is not None:
            if isinstance(e, ast.Name):         # (spelled out: it proves `e` not None, as `if x:` does)
                true = {"int": f"{e.id}.v != 0", "float": f"{e.id}.v != 0.0", "bool": f"{e.id}.v"}[k]
                self.replace(*self.span(e), f"({e.id} is not None and {true})")
                return
            self.wrap(e, f"{self.cls(k)}_true(")
            self.raw(e)
        elif isinstance(e, ast.BoolOp):
            for v in e.values:
                self.cond(v)
        elif isinstance(e, ast.UnaryOp) and isinstance(e.op, ast.Not):
            self.cond(e.operand)
        else:
            self.value(e)

    def value(self, e: ast.expr) -> None:
        k = self.opt(e)
        if k is not None:
            if isinstance(e, ast.IfExp):
                self.problem(e, f"`{_src(e)}` is `{k} | None`, and is used as {_a(k)}: bind it to a name and test that it is not None")
                return
            self.wrap(e, "", ".v")
            self.raw(e)
        elif isinstance(e, ast.Call):
            self.call(e)
        elif isinstance(e, ast.Compare):
            self.compare(e)
        elif isinstance(e, ast.UnaryOp) and isinstance(e.op, ast.Not):
            self.cond(e.operand)
        elif isinstance(e, ast.IfExp):
            self.cond(e.test)
            self.value(e.body)
            self.value(e.orelse)
        elif isinstance(e, ast.BoolOp):
            self.boolop(e)
        elif isinstance(e, ast.FormattedValue):
            k = self.opt(e.value)
            if k is not None and e.format_spec is None:
                if self.data[self.span(e.value)[1]:].lstrip()[:1] == b"=":
                    self.problem(e, f"`{_src(e.value)}=` in an f-string of an optional number is not in the AOT mode: write its name")
                self.wrap(e.value, f"{self.cls(k)}_text(")
                self.raw(e.value)
                end = self.span(e.value)[1]
                shown = re.match(rb"[\s)]*(!r)", self.data[end:])
                if e.conversion == 114 and shown is not None:       # (the text is the repr already)
                    self.replace(end + shown.start(1), end + shown.end(1), "")
            else:
                self.value(e.value)
        elif isinstance(e, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp, ast.Lambda)):
            self.scope(e)
        else:
            for c in ast.iter_child_nodes(e):
                if isinstance(c, ast.expr):
                    self.value(c)
                elif isinstance(c, ast.keyword):
                    self.value(c.value)

    def scope(self, e: ast.expr) -> None:
        old = self.env
        if isinstance(e, ast.Lambda):
            self.env = {k: v for k, v in old.items() if k not in {a.arg for a in e.args.args}}
            self.value(e.body)
        else:
            gens = e.generators                                                                 # type: ignore[attr-defined]
            for g in gens:
                self.value(g.iter)
                bound = {n.id for n in ast.walk(g.target) if isinstance(n, ast.Name)}
                self.env = {k: v for k, v in self.env.items() if k not in bound}
                for c in g.ifs:
                    self.cond(c)
            for f in ("key", "value", "elt"):
                if isinstance(getattr(e, f, None), ast.expr):
                    self.value(getattr(e, f))
        self.env = old

    def boolop(self, e: ast.BoolOp) -> None:
        kinds = [self.opt(v) for v in e.values]
        if not any(kinds):
            for v in e.values:
                self.value(v)
            return
        first = e.values[0]
        if isinstance(e.op, ast.Or) and len(kinds) == 2 and isinstance(first, ast.Name) and kinds[0] and not kinds[1] \
                and not _none(e.values[1]):
            self.wrap(e, "(", ")")
            test = "" if kinds[0] == "bool" else " != 0" if kinds[0] == "int" else " != 0.0"
            self.replace(*self.span(first), f"{first.id}.v if {first.id} is not None and {first.id}.v{test}")
            self.token(first, e.values[1], r"\bor\b", "else")
            self.value(e.values[1])
            return
        if isinstance(e.op, ast.Or) and len(kinds) == 2 and kinds[0] and not kinds[1] \
                and self.scalar(e.values[1]) == kinds[0] and isinstance(e.values[1], (ast.Constant, ast.Name)):
            self.ors.add(kinds[0])              # (`d.get(k) or 0`: evaluating the second operand cannot be seen)
            self.wrap(e, f"{self.cls(kinds[0])}_or(")
            self.raw(first)
            self.token(first, e.values[1], r"\bor\b", ",")
            return
        self.problem(e, f"`{_src(e)}` gives an optional number or its other operand, which an AOT program does only for "
                        "`name or number`: write a conditional expression")

    def compare(self, e: ast.Compare) -> None:
        sides = [e.left, *e.comparators]
        kinds = [self.opt(x) for x in sides]
        if len(e.ops) == 1 and any(kinds):
            op, a, b = e.ops[0], e.left, e.comparators[0]
            equal = isinstance(op, (ast.Eq, ast.NotEq))
            if _none(a) or _none(b):
                if equal:
                    self.token(a, b, "==|!=", "is" if isinstance(op, ast.Eq) else "is not")
                if equal or isinstance(op, (ast.Is, ast.IsNot)):
                    self.raw(b if _none(a) else a)
                    return
            elif isinstance(op, (ast.Is, ast.IsNot)):
                self.problem(e, f"`{_src(e)}` compares the identity of numbers, which an AOT program does not have: write `==`")
                return
            elif equal:
                if all(kinds) and kinds[0] != kinds[1]:
                    self.problem(e, f"`{_src(e)}` compares optional numbers of two kinds")
                    return
                how = "same" if all(kinds) else "is" if kinds[0] else "si"
                c = self.cls(kinds[0] or kinds[1])                                              # type: ignore[arg-type]
                self.wrap(e, f"{'(not ' if isinstance(op, ast.NotEq) else ''}{c}_{how}(", "))" if isinstance(op, ast.NotEq) else ")")
                self.token(a, b, "==|!=", ",")
                want = kinds[0] or kinds[1]
                for x, k in zip(sides, kinds):
                    got = None if k else self.scalar(x)
                    if k:
                        self.raw(x)
                    elif want == "float" and isinstance(x, ast.Constant) and got == "int" and abs(x.value) <= 2 ** 53:
                        self.replace(*self.span(x), f"{x.value}.0")         # (`x == 1` of a float: the same number)
                    else:
                        if got is not None and got != want:
                            self.problem(e, f"`{_src(e)}` compares `{want} | None` with {_a(got)}, which an AOT program does "
                                            f"not do: compare it with {_a(want)}")                     # type: ignore[arg-type]
                        self.value(x)
                return
        for x, k in zip(sides, kinds):
            self.value(x)

    def call(self, e: ast.Call) -> None:
        name = e.func.id if isinstance(e.func, ast.Name) else None
        if name in ("print", "str", "repr") and name not in self.functions:
            if name == "repr" and len(e.args) == 1 and self.opt(e.args[0]) is not None:
                self.replace(*self.span(e.func), "str")         # (the text is the repr already)
            for a in e.args:
                k = self.opt(a)
                if k is None:
                    self.value(a)
                else:
                    self.wrap(a, f"{self.cls(k)}_text(")
                    self.raw(a)
            for w in e.keywords:
                self.value(w.value)
            return
        if name == "bool" and len(e.args) == 1 and not e.keywords and self.opt(e.args[0]) is not None:
            self.cond(e.args[0])
            return
        if isinstance(e.func, ast.Attribute):
            self.value(e.func.value)
        s = self.called(e)
        params = [] if s is None else s.params
        for i, a in enumerate(e.args):
            k = params[i][1] if i < len(params) else None
            self.coerce(a, k) if k else self.value(a)
        for w in e.keywords:
            k = dict(params).get(w.arg) if w.arg else None                                      # type: ignore[arg-type]
            self.coerce(w.value, k) if k else self.value(w.value)


def _item(ann: ast.expr | None) -> str | None:
    """`list[int]` -> "int"."""
    return ann.slice.id if isinstance(ann, ast.Subscript) and isinstance(ann.value, ast.Name) and ann.value.id == "list" \
        and isinstance(ann.slice, ast.Name) and ann.slice.id in KINDS else None


def _none(e: ast.expr) -> bool:
    return isinstance(e, ast.Constant) and e.value is None


def _a(kind: str) -> str:
    return "an int" if kind == "int" else f"a {kind}"


def _src(n: ast.AST) -> str:
    return ast.unparse(n)
