"""Variable-length tuples `tuple[T, ...]` in the AOT mode (#443 S2 step C, docs/design/typedpython-aot.md; agent
proposal, leader approved 2026-12-03).

A `tuple[T, ...]` of int, float, bool or str is never changed, so in the AOT program it is a list of T that nothing
changes: aliases sharing one list see what CPython's aliases of one tuple see. This pass rewrites such a name into a
`list[T]` on the AST the lowering reads, after Pyrefly has typed the source:

- the annotation `tuple[T, ...]` (a parameter, a local, a return) becomes `list[T]`, and so do the inferred kinds;
- `tuple(x)` becomes a copy `x[:]` (a later change of the list `x` is not seen through the tuple);
- a tuple display where such a tuple is wanted becomes a list display;
- printing one (`print`, `str`, `repr`, an f-string field) is the tuple's text: `(` + the list's repr without its
  brackets + `,` for one item + `)`, the items' reprs being the same in both;
- a slice or a `+` of such tuples that is not the whole value of an assignment is bound to a hidden name first,
  which only a statement that calls nothing else may do (otherwise: bind it to a name first).

What would answer differently from CPython is refused with the reason, never changed (leader 2026-12-03): `is`
(object identity), comparing such a tuple with a list (never equal in CPython, equal as two lists), and a search of
a tuple in a list.
"""
from __future__ import annotations

import ast
import copy

Kinds = dict[str, dict[str, list[tuple[int, str]]]]

ELEMENTS = ("int", "float", "bool", "str")
_PRINTERS = ("print", "str", "repr")
_QUIET_CALLS = ("print", "len", "str", "repr", "tuple")


class _Problem(Exception):
    def __init__(self, line: int, message: str) -> None:
        super().__init__(message)
        self.line, self.message = line, message


def element_of(kind: str | None) -> str | None:
    """`tuple[int, ...]` -> "int"; None for anything else."""
    if not kind:
        return None
    try:
        e = ast.parse(kind.replace("typing.LiteralString", "str").replace("LiteralString", "str"), mode="eval").body
    except SyntaxError:
        return None
    return _ann_element(e)


def _ann_element(e: ast.expr | None) -> str | None:
    if isinstance(e, ast.Subscript) and isinstance(e.value, ast.Name) and e.value.id == "tuple" \
            and isinstance(e.slice, ast.Tuple) and len(e.slice.elts) == 2 \
            and isinstance(e.slice.elts[1], ast.Constant) and e.slice.elts[1].value is Ellipsis \
            and isinstance(e.slice.elts[0], ast.Name) and e.slice.elts[0].id in ELEMENTS:
        return e.slice.elts[0].id
    return None


def _list_ann(k: str) -> ast.expr:
    return ast.Subscript(value=ast.Name(id="list", ctx=ast.Load()), slice=ast.Name(id=k, ctx=ast.Load()),
                         ctx=ast.Load())


def _name(n: str, ctx: ast.expr_context | None = None) -> ast.Name:
    return ast.Name(id=n, ctx=ctx or ast.Load())


def rewrite(functions: list[tuple[str, ast.FunctionDef]], kinds: Kinds) -> dict[str, str]:
    """Rewrite every function in place; the functions this step cannot compile -> the reason ("line N: ...")."""
    returns = {q.rsplit(".", 1)[-1] if "." not in q else q: k for q, fn in functions
               if (k := _ann_element(fn.returns)) is not None}
    top_returns = {q: k for q, k in returns.items() if "." not in q}
    params = {q: [_ann_element(a.annotation) for a in fn.args.args] for q, fn in functions if "." not in q}
    problems: dict[str, str] = {}
    for q, fn in functions:
        work = _Function(q, fn, kinds.setdefault(q, {}), top_returns, params)
        if not work.names and q not in returns and not work.mentions():
            continue
        original = copy.deepcopy(fn)
        try:
            work.run()
        except _Problem as p:
            fn.args, fn.body, fn.returns = original.args, original.body, original.returns
            problems[q] = f"line {p.line}: {p.message}"
    return problems


class _Function:
    def __init__(self, q: str, fn: ast.FunctionDef, kinds: dict[str, list[tuple[int, str]]],
                 returns: dict[str, str], params: dict[str, list[str | None]]) -> None:
        self.q, self.fn, self.kinds, self.returns, self.params = q, fn, kinds, returns, params
        self.names: dict[str, str] = {}             # vartuple name -> element kind
        for a in fn.args.args:
            k = _ann_element(a.annotation)
            if k is not None:
                self.names[a.arg] = k
        for n in ast.walk(fn):
            if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
                k = _ann_element(n.annotation)
                if k is not None:
                    self.names[n.target.id] = k
        for name, seen in kinds.items():
            ks = {element_of(k) for _, k in seen}
            if len(ks) == 1 and None not in ks:
                self.names.setdefault(name, next(iter(ks)))   # type: ignore[arg-type]
        self.ret = _ann_element(fn.returns)
        self.temp_n = 0
        self.taken = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name)} | {a.arg for a in fn.args.args}
        self.pre: list[ast.stmt] = []

    def mentions(self) -> bool:
        return any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in ("tuple", *self.returns)
                   for n in ast.walk(self.fn))

    # -- types

    def var(self, e: ast.expr) -> str | None:
        """The element kind of `e` when it is such a tuple: a name, a call returning one, a slice, a `+`."""
        if isinstance(e, ast.Name):
            return self.names.get(e.id)
        if isinstance(e, ast.Call) and isinstance(e.func, ast.Name) and e.func.id in self.returns:
            return self.returns[e.func.id]
        if isinstance(e, ast.Subscript) and isinstance(e.slice, ast.Slice):
            return self.var(e.value)
        if isinstance(e, ast.BinOp) and isinstance(e.op, ast.Add):
            return self.var(e.left) or self.var(e.right)
        if isinstance(e, ast.Call) and isinstance(e.func, ast.Name) and e.func.id == "tuple" and len(e.args) == 1:
            return self.list_kind(e.args[0]) or self.var(e.args[0])
        return None

    def list_kind(self, e: ast.expr) -> str | None:
        """The element kind of a plain list `e` (a list local by its inferred kind, or a list display)."""
        if isinstance(e, ast.Name) and e.id not in self.names:
            ks = {k for _, k in self.kinds.get(e.id, [])}
            for k in ks:
                if k.startswith("list[") and k[5:-1] in ELEMENTS:
                    return k[5:-1]
            for a in self.fn.args.args:
                if a.arg == e.id and isinstance(a.annotation, ast.Subscript) and isinstance(a.annotation.value, ast.Name) \
                        and a.annotation.value.id == "list" and isinstance(a.annotation.slice, ast.Name):
                    return a.annotation.slice.id
        return None

    def temp(self, k: str, line: int) -> str:
        while True:
            n = f"_tpv{self.temp_n}"
            self.temp_n += 1
            if n not in self.taken:
                break
        self.taken.add(n)
        self.kinds.setdefault(n, []).append((line, f"list[{k}]"))
        return n

    # -- the rewrite

    def run(self) -> None:
        for a in self.fn.args.args:
            k = _ann_element(a.annotation)
            if k is not None:
                a.annotation = _list_ann(k)
        if self.ret is not None:
            self.fn.returns = _list_ann(self.ret)
        for name, k in self.names.items():
            seen = self.kinds.get(name)
            if seen:
                self.kinds[name] = [(line, f"list[{k}]" if element_of(kind) else kind) for line, kind in seen]
        self.fn.body = self.block(self.fn.body)

    def block(self, body: list[ast.stmt]) -> list[ast.stmt]:
        out: list[ast.stmt] = []
        for s in body:
            saved, self.pre = self.pre, []
            new = self.stmt(s)
            if self.pre:
                calls = [n for n in ast.walk(s) if isinstance(n, ast.Call) and not (
                    isinstance(n.func, ast.Name) and n.func.id in _QUIET_CALLS)]
                if calls:
                    raise _Problem(s.lineno, f"`{ast.unparse(calls[0])}` is called in a statement that makes a "
                                             "variable-length tuple before it (a slice, a `+` or printing), so bind "
                                             "the call's value to a name first")
                new = self.pre + new
            self.pre = saved
            for n in new:
                ast.copy_location(n, s)
                ast.fix_missing_locations(n)
            out += new
        return out

    def stmt(self, s: ast.stmt) -> list[ast.stmt]:
        line = s.lineno
        if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name):
            k = _ann_element(s.annotation)
            if k is not None:
                s.annotation = _list_ann(k)
                if s.value is not None:
                    s.value = self.whole(s.value, k, line)
                return [s]
        if isinstance(s, ast.Assign) and len(s.targets) == 1 and isinstance(s.targets[0], ast.Name) \
                and s.targets[0].id in self.names:
            s.value = self.whole(s.value, self.names[s.targets[0].id], line)
            return [s]
        if isinstance(s, ast.Return) and s.value is not None and self.ret is not None:
            v = self.whole(s.value, self.ret, line)
            if not isinstance(v, ast.Name):
                t = self.temp(self.ret, line)
                self.pre.append(ast.Assign(targets=[_name(t, ast.Store())], value=v))
                v = _name(t)
            s.value = v
            return [s]
        if isinstance(s, (ast.If, ast.While)):
            s.test = self.expr(s.test, line)
            s.body = self.block(s.body)
            s.orelse = self.block(s.orelse)
            return [s]
        if isinstance(s, ast.Try):                      # tier S3b: the blocks of a try statement
            s.body = self.block(s.body)
            for h in s.handlers:
                h.body = self.block(h.body)
            s.orelse = self.block(s.orelse)
            s.finalbody = self.block(s.finalbody)
            return [s]
        if isinstance(s, ast.For):
            s.iter = self.operand(s.iter, line) if self.var(s.iter) else self.expr(s.iter, line)
            s.body = self.block(s.body)
            s.orelse = self.block(s.orelse)
            return [s]
        for f in ("value", "test"):
            if isinstance(getattr(s, f, None), ast.expr):
                setattr(s, f, self.expr(getattr(s, f), line))
        if isinstance(s, ast.Assign):
            s.value = self.expr(s.value, line)
        return [s]

    def whole(self, v: ast.expr, k: str, line: int) -> ast.expr:
        """The value of an assignment to (or a return of) such a tuple: a list expression of element kind `k`."""
        if isinstance(v, ast.Tuple):
            if any(isinstance(e, ast.Starred) for e in v.elts):
                raise _Problem(line, f"`{ast.unparse(v)}`: a starred item in a variable-length tuple display is not in "
                                     "this step")
            return ast.List(elts=[self.expr(e, line) for e in v.elts], ctx=ast.Load())
        if isinstance(v, ast.Call) and isinstance(v.func, ast.Name) and v.func.id == "tuple" and len(v.args) == 1 \
                and not v.keywords:
            src = v.args[0]
            if not isinstance(src, ast.Name):
                raise _Problem(line, f"`{ast.unparse(v)}`: an AOT program makes a tuple of a list name (bind the list to "
                                     "a name first)")
            return ast.Subscript(value=_name(src.id), slice=ast.Slice(), ctx=ast.Load())    # a copy
        if isinstance(v, ast.BinOp) and isinstance(v.op, ast.Add):
            return ast.BinOp(left=self.operand(v.left, line), op=ast.Add(), right=self.operand(v.right, line))
        if isinstance(v, ast.Subscript) and isinstance(v.slice, ast.Slice):
            v.value = self.operand(v.value, line)
            return v
        return self.expr(v, line)

    def operand(self, e: ast.expr, line: int) -> ast.expr:
        """`e` (such a tuple) as a name: a name itself, else bound to a hidden name before the statement."""
        k = self.var(e)
        if isinstance(e, ast.Name):
            return e
        if isinstance(e, ast.Tuple) and k is None:
            raise _Problem(line, f"`{ast.unparse(e)}` is used as a variable-length tuple of unknown element type")
        if k is None:
            return self.expr(e, line)
        t = self.temp(k, line)
        self.pre.append(ast.Assign(targets=[_name(t, ast.Store())], value=self.whole(e, k, line)))
        return _name(t)

    def text(self, e: ast.expr, line: int) -> ast.expr:
        """The str of such a tuple: `(` + the list's repr without its brackets + `,` for one item + `)`."""
        n = self.operand(e, line)
        body = ast.Subscript(value=ast.Call(func=_name("repr"), args=[copy.deepcopy(n)], keywords=[]),
                             slice=ast.Slice(lower=ast.Constant(1), upper=ast.UnaryOp(op=ast.USub(),
                                                                                       operand=ast.Constant(1))),
                             ctx=ast.Load())
        one = ast.IfExp(test=ast.Compare(left=ast.Call(func=_name("len"), args=[copy.deepcopy(n)], keywords=[]),
                                         ops=[ast.Eq()], comparators=[ast.Constant(1)]),
                        body=ast.Constant(","), orelse=ast.Constant(""))
        out: ast.expr = ast.Constant("(")
        for part in (body, one, ast.Constant(")")):
            out = ast.BinOp(left=out, op=ast.Add(), right=part)
        return out

    def expr(self, e: ast.expr, line: int) -> ast.expr:
        f = self

        class _V(ast.NodeTransformer):
            def visit_Call(self, node: ast.Call) -> ast.expr:
                fn = node.func
                if isinstance(fn, ast.Name) and fn.id == "print":
                    node.args = [f.text(a, line) if f.var(a) else self.visit(a) for a in node.args]
                    return node
                if isinstance(fn, ast.Name) and fn.id in ("str", "repr") and len(node.args) == 1 and f.var(node.args[0]):
                    return f.text(node.args[0], line)
                if isinstance(fn, ast.Name) and fn.id == "tuple":
                    k = f.var(node)
                    if k is None:
                        raise _Problem(line, f"`{ast.unparse(node)}`: an AOT program makes a tuple of a list of int, "
                                             "float, bool or str")
                    return f.operand(node, line)
                if isinstance(fn, ast.Name) and fn.id in f.params:
                    kinds = f.params[fn.id]
                    node.args = [f.operand(f.whole(a, k, line), line) if k is not None else self.visit(a)
                                 for a, k in zip(node.args, kinds)] + [self.visit(a) for a in node.args[len(kinds):]]
                    return node
                self.generic_visit(node)
                return node

            def visit_JoinedStr(self, node: ast.JoinedStr) -> ast.expr:
                for i, v in enumerate(node.values):
                    if isinstance(v, ast.FormattedValue) and f.var(v.value) and v.format_spec is None \
                            and v.conversion in (-1, ord("s"), ord("r")):
                        node.values[i] = ast.FormattedValue(value=f.text(v.value, line), conversion=-1,
                                                            format_spec=None)
                    else:
                        node.values[i] = self.visit(v)
                return node

            def visit_Compare(self, node: ast.Compare) -> ast.expr:
                parts = [node.left, *node.comparators]
                if not any(f.var(p) for p in parts):
                    self.generic_visit(node)
                    return node
                if len(node.ops) != 1:
                    raise _Problem(line, f"`{ast.unparse(node)}`: a chained comparison of tuples is not in this step")
                op, a, b = node.ops[0], node.left, node.comparators[0]
                if isinstance(op, (ast.Is, ast.IsNot)):
                    raise _Problem(line, f"`{ast.unparse(node)}`: `is` of tuples asks for object identity, which an "
                                         "AOT program does not have")
                if isinstance(op, (ast.In, ast.NotIn)):
                    if f.var(a):
                        raise _Problem(line, f"`{ast.unparse(node)}`: searching for a tuple in a container is not in "
                                             "this step")
                    node.left = self.visit(a)
                    node.comparators = [f.operand(b, line)]
                    return node
                for x, y in ((a, b), (b, a)):
                    if f.var(x) and not f.var(y) and not isinstance(y, ast.Tuple):
                        raise _Problem(line, f"`{ast.unparse(node)}` compares a tuple with a list (or another value), "
                                             "which CPython never finds equal; this step does not compile it")
                k = f.var(a) or f.var(b)
                assert k is not None
                node.left = f.operand(f.whole(a, k, line) if isinstance(a, ast.Tuple) else a, line)
                node.comparators = [f.operand(f.whole(b, k, line) if isinstance(b, ast.Tuple) else b, line)]
                return node

            def visit_Subscript(self, node: ast.Subscript) -> ast.expr:
                if isinstance(node.slice, ast.Slice) and f.var(node.value):
                    return f.operand(node, line)
                self.generic_visit(node)
                return node

            def visit_BinOp(self, node: ast.BinOp) -> ast.expr:
                if isinstance(node.op, ast.Add) and f.var(node):
                    return f.operand(node, line)
                self.generic_visit(node)
                return node

        return _V().visit(e)
