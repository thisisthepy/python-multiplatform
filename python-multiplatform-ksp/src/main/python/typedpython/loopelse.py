"""AOT mode: `else` on a loop, as the plain statements it means (#443, order approved by the leader 2026-12-23).

`else` runs when the loop ends without a `break` of its own. A loop with no such `break` is followed by the statements of
its `else`. One with a `break` gets a hidden bool:

    broke = False
    for x in xs:                    for x in xs:
        if found(x):                    if found(x):
            break                           broke = True
                                            break
    else:                           if not broke:
        print("none")                   print("none")

A `return` or `raise` in the body leaves both. A `break` in the `else` of an inner loop is one of the outer loop. It is the
first pass on the tree, so the passes that write loops with a `break` of their own (comprehensions.py, loops.py) come after.
"""
from __future__ import annotations

import ast

PREFIX = "_tp_broke_"
_LOOPS = (ast.For, ast.While)
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)


def desugar(tree: ast.Module) -> None:
    _Pass().visit(tree)


class _Pass(ast.NodeTransformer):
    def __init__(self) -> None:
        self.count = 0

    def _loop(self, node: ast.For | ast.While) -> list[ast.stmt]:
        self.generic_visit(node)                    # (inner loops first: their `else` is a plain `if` of this body then)
        if not node.orelse:
            return [node]
        after, node.orelse = node.orelse, []
        name = f"{PREFIX}{self.count}"
        breaks = _Breaks(name)
        node.body = breaks.block(node.body)
        if breaks.held:                             # (a `finally` or an `__exit__` may still stop the `break`)
            node.body = _Resets(name).block(node.body)
        if not breaks.found:
            return [node, *after]
        self.count += 1

        def at(new: ast.stmt, like: ast.AST) -> ast.stmt:
            return ast.fix_missing_locations(ast.copy_location(new, like))
        start = at(ast.AnnAssign(target=ast.Name(name, ast.Store()), annotation=ast.Name("bool", ast.Load()),
                                 value=ast.Constant(False), simple=1), node)
        test = ast.UnaryOp(op=ast.Not(), operand=ast.Name(name, ast.Load()))
        return [start, node, at(ast.If(test=test, body=after, orelse=[]), after[0])]

    visit_For = _loop
    visit_While = _loop


class _Own(ast.NodeTransformer):
    """A rewrite of the statements that belong to one loop (not to a loop inside it, whose `else` is gone by now)."""

    def __init__(self, name: str) -> None:
        self.name = name

    def mark(self, value: bool, like: ast.AST) -> ast.stmt:
        new = ast.Assign(targets=[ast.Name(self.name, ast.Store())], value=ast.Constant(value))
        return ast.fix_missing_locations(ast.copy_location(new, like))

    def block(self, body: list[ast.stmt]) -> list[ast.stmt]:
        out: list[ast.stmt] = []
        for s in body:
            new = self.visit(s)
            out += new if isinstance(new, list) else [new]
        return out

    def visit(self, node: ast.AST):                 # type: ignore[no-untyped-def]
        if isinstance(node, (*_LOOPS, *_SCOPES)):
            return node
        return super().visit(node)


class _Breaks(_Own):
    """Sets the flag at each `break`."""

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.found = self.held = False
        self.inside = 0                             # the `finally`s and `with`s around

    def visit_Break(self, node: ast.Break) -> list[ast.stmt]:
        self.found = True
        self.held |= self.inside > 0
        return [self.mark(True, node), node]

    def _around(self, node: ast.AST) -> ast.AST:
        around = isinstance(node, (ast.With, ast.AsyncWith)) or bool(getattr(node, "finalbody", []))
        self.inside += around
        self.generic_visit(node)
        self.inside -= around
        return node

    visit_Try = visit_TryStar = visit_With = visit_AsyncWith = _around


class _Resets(_Own):
    """Clears the flag where a `break` that was on its way out was stopped: in each `except` (a `finally` raised) and at a
    `continue`."""

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> ast.AST:
        self.generic_visit(node)
        node.body.insert(0, self.mark(False, node.body[0]))
        return node

    def visit_Continue(self, node: ast.Continue) -> list[ast.stmt]:
        return [self.mark(False, node), node]
