"""AOT mode: `for line in sys.stdin`, as the `readline()` loop it is (#443, order approved by the leader 2026-12-23).

    text = ""                           (hidden)
    for line in sys.stdin:              while True:
        body                                text = sys.stdin.readline()
                                            if text == "":
                                                break
                                            line: str = text
                                            body

`line` keeps the last line after the loop, and is not bound by an empty input. It runs after loopelse.py, which needs to see
the breaks of the source only. A program without the plain `import sys` is refused as any other use of `sys`.
"""
from __future__ import annotations

import ast

PREFIX = "_tp_line_"


def is_stdin(e: ast.expr) -> bool:
    return (isinstance(e, ast.Attribute) and e.attr == "stdin" and isinstance(e.value, ast.Name) and e.value.id == "sys")


def desugar(tree: ast.Module) -> None:
    _Pass().visit(tree)


class _Pass(ast.NodeTransformer):
    def __init__(self) -> None:
        self.count = 0

    def visit_For(self, node: ast.For):             # type: ignore[no-untyped-def]
        self.generic_visit(node)
        if not (is_stdin(node.iter) and isinstance(node.target, ast.Name)):
            return node
        name = f"{PREFIX}{self.count}"
        self.count += 1
        load = ast.Name(name, ast.Load())
        read = ast.Call(func=ast.Attribute(node.iter, "readline", ast.Load()), args=[], keywords=[])
        end = ast.If(test=ast.Compare(left=load, ops=[ast.Eq()], comparators=[ast.Constant("")]), body=[ast.Break()], orelse=[])
        start = ast.AnnAssign(target=ast.Name(name, ast.Store()), annotation=ast.Name("str", ast.Load()),
                              value=ast.Constant(""), simple=1)
        loop = ast.While(test=ast.Constant(True), orelse=[], body=[
            ast.Assign(targets=[ast.Name(name, ast.Store())], value=read), end,
            ast.AnnAssign(target=node.target, annotation=ast.Name("str", ast.Load()), value=ast.Name(name, ast.Load()), simple=1),
            *node.body])
        return [ast.fix_missing_locations(ast.copy_location(s, node)) for s in (start, loop)]
