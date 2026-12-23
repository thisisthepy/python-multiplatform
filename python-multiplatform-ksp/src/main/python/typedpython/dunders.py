"""AOT mode: the shapes of `__str__`, `__repr__` and `__eq__` an AOT program compiles (#443, approved by the leader 2026-12-23).

`__str__(self) -> str` and `__repr__(self) -> str` are methods that `print`, `str`, `repr` and f-strings call
(`frontend._Lowerer.inst_text`). An `__eq__(self, other: object) -> bool` is rewritten here to `other: C`: an AOT program
compares an instance only with one of its own class (anything else is refused), so in the body `isinstance(other, C)` is True,
and what follows from that is folded:

    if not isinstance(other, C):        (gone)
        return NotImplemented
    return self.x == other.x            return self.x == other.x

A body that keeps a `NotImplemented`, or binds `other`, is left as it is, and refused with the other special methods.
"""
from __future__ import annotations

import ast
import copy

TEXT = ("__str__", "__repr__")


def text_shape(fn: ast.FunctionDef) -> bool:
    """`def __str__(self) -> str` or `def __repr__(self) -> str`, no decorator."""
    a = fn.args
    return fn.name in TEXT and not fn.decorator_list and len(a.posonlyargs + a.args) == 1 and not a.kwonlyargs \
        and a.vararg is None and a.kwarg is None and isinstance(fn.returns, ast.Name) and fn.returns.id == "str"


def normalise(tree: ast.Module) -> None:
    """Runs first on a parsed module. Every `==` and `!=` of the source is marked (`written`): one that a later pass makes for
    a tuple is not, because CPython compares the items of a tuple by identity before `__eq__`."""
    for n in ast.walk(tree):
        if isinstance(n, ast.Compare):
            n._tp_written = True            # type: ignore[attr-defined]
    for c in tree.body:
        if isinstance(c, ast.ClassDef):
            for k, fn in enumerate(c.body):
                if isinstance(fn, ast.FunctionDef) and fn.name == "__eq__":
                    c.body[k] = _of_object(c.name, fn) or fn


def written(node: ast.Compare) -> bool:
    return getattr(node, "_tp_written", False)


def _of_object(cls: str, fn: ast.FunctionDef) -> ast.FunctionDef | None:
    a = fn.args
    if fn.decorator_list or a.posonlyargs or a.kwonlyargs or a.vararg or a.kwarg or a.defaults or len(a.args) != 2:
        return None
    ann = a.args[1].annotation
    if not (isinstance(ann, ast.Name) and ann.id == "object"):
        return None
    other = a.args[1].arg
    names = [n for n in ast.walk(fn) if isinstance(n, ast.Name)]
    if any(n.id in (other, "isinstance", cls) and not isinstance(n.ctx, ast.Load) for n in names):
        return None
    new = copy.deepcopy(fn)
    fold = _Fold(cls, other)
    new.body = fold.block(new.body)
    if not new.body or any(isinstance(n, ast.Name) and n.id == "NotImplemented" for n in ast.walk(new)):
        return None
    new.args.args[1].annotation = ast.copy_location(ast.Name(cls, ast.Load()), ann)
    return new


def _const(e: ast.expr) -> bool | None:
    return e.value if isinstance(e, ast.Constant) and isinstance(e.value, bool) else None


class _Fold(ast.NodeTransformer):
    def __init__(self, cls: str, other: str) -> None:
        self.cls, self.other = cls, other

    def visit_Call(self, node: ast.Call) -> ast.expr:
        self.generic_visit(node)
        if isinstance(node.func, ast.Name) and node.func.id == "isinstance" and len(node.args) == 2 and not node.keywords \
                and isinstance(node.args[0], ast.Name) and node.args[0].id == self.other \
                and isinstance(node.args[1], ast.Name) and node.args[1].id == self.cls:
            return ast.copy_location(ast.Constant(True), node)
        return node

    def visit_UnaryOp(self, node: ast.UnaryOp) -> ast.expr:
        self.generic_visit(node)
        v = _const(node.operand) if isinstance(node.op, ast.Not) else None
        return node if v is None else ast.copy_location(ast.Constant(not v), node)

    def visit_BoolOp(self, node: ast.BoolOp) -> ast.expr:
        """`True and x` is x, `False or x` is x; a constant that decides ends the list."""
        self.generic_visit(node)
        ends = isinstance(node.op, ast.Or)
        kept: list[ast.expr] = []
        for k, v in enumerate(node.values):
            c = _const(v)
            if c is None or c is ends or k == len(node.values) - 1:
                kept.append(v)
            if c is ends:
                break
        node.values = kept
        return kept[0] if len(kept) == 1 else node

    def visit_IfExp(self, node: ast.IfExp) -> ast.expr:
        self.generic_visit(node)
        v = _const(node.test)
        return node if v is None else node.body if v else node.orelse

    def block(self, body: list[ast.stmt]) -> list[ast.stmt]:
        out: list[ast.stmt] = []
        for s in body:
            s = self.visit(s)
            v = _const(s.test) if isinstance(s, ast.If) else None
            if isinstance(s, ast.If):
                s.body, s.orelse = self.block(s.body), self.block(s.orelse)
                if v is not None:
                    out += s.body if v else s.orelse
                else:
                    s.body = s.body or [ast.copy_location(ast.Pass(), s)]
                    out.append(s)
            else:
                out.append(s)
            if out and isinstance(out[-1], (ast.Return, ast.Raise)):
                break
        return out
