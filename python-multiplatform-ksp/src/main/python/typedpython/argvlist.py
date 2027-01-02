"""AOT mode: `sys.argv[1:]` and `sys.argv` as a list of str (#775), as reads of `sys.argv[i]`, which the back end has.

    for word in sys.argv[1:]: body      for i in range(1, len(sys.argv)): word = sys.argv[i]; body
    [f(t) for t in sys.argv[1:]]        [f(sys.argv[i]) for i in range(1, len(sys.argv))]
    "-v" in sys.argv[1:]                _tp_argv_has("-v", 1)
    any other place                     _tp_argv(1): a new list, as a slice is, (both functions are added to the program)

The bound is a whole number from 0 that is written in the program. `sys.argv` without a slice is a list only where it is looped over:
elsewhere it would be the list of `sys` itself, which the program could change. Nothing writes to `sys.argv` in an AOT program.
"""
from __future__ import annotations

import ast
import copy

PREFIX = "_tp_arg_"
MAKER, FINDER = "_tp_argv", "_tp_argv_has"
_HELPERS = {MAKER: f"""
def {MAKER}(first: int) -> list[str]:
    made: list[str] = []
    for i in range(first, len(sys.argv)):
        made.append(sys.argv[i])
    return made
""", FINDER: f"""
def {FINDER}(word: str, first: int) -> bool:
    for i in range(first, len(sys.argv)):
        if sys.argv[i] == word:
            return True
    return False
"""}


def _is_argv(e: ast.expr) -> bool:
    return isinstance(e, ast.Attribute) and e.attr == "argv" and isinstance(e.value, ast.Name) and e.value.id == "sys"


def _sliced(e: ast.expr) -> int | None:
    """The first index of `sys.argv[1:]`, or None."""
    if not (isinstance(e, ast.Subscript) and _is_argv(e.value) and isinstance(e.slice, ast.Slice)):
        return None
    if e.slice.upper is not None or e.slice.step is not None:
        return None
    lower = e.slice.lower
    if lower is None:
        return 0
    return lower.value if isinstance(lower, ast.Constant) and type(lower.value) is int else None


def _looped(e: ast.expr) -> int | None:
    return 0 if _is_argv(e) else _sliced(e)


def desugar(tree: ast.Module) -> None:
    for n in ast.walk(tree):                # a name `sys` of the program's own is left alone
        if (isinstance(n, ast.Name) and n.id == "sys" and not isinstance(n.ctx, ast.Load)) or (isinstance(n, ast.arg) and n.arg == "sys"):
            return
    found = _Pass()
    found.visit(tree)
    after = next((i for i, n in enumerate(tree.body) if isinstance(n, (ast.FunctionDef, ast.ClassDef, ast.If))), len(tree.body))
    for name, line in found.used.items():
        helper = ast.parse(_HELPERS[name]).body[0]
        for n in ast.walk(helper):
            if isinstance(n, (ast.expr, ast.stmt, ast.arg)):
                n.lineno = n.end_lineno = line
        tree.body.insert(after, helper)


class _Put(ast.NodeTransformer):
    """`name` as `sys.argv[index]`; not in a scope that has a `name` of its own."""

    def __init__(self, name: str, read: ast.expr) -> None:
        self.name, self.read = name, read

    def visit_Name(self, node: ast.Name) -> ast.expr:
        return copy.deepcopy(self.read) if node.id == self.name and isinstance(node.ctx, ast.Load) else node


class _Pass(ast.NodeTransformer):
    def __init__(self) -> None:
        self.count = 0
        self.used: dict[str, int] = {}          # the helpers, and the line of the first use

    def _index(self) -> str:
        self.count += 1
        return f"{PREFIX}{self.count - 1}"

    @staticmethod
    def _read(argv: ast.expr, index: str) -> ast.expr:
        return ast.Subscript(copy.deepcopy(argv), ast.Name(index, ast.Load()), ast.Load())

    @staticmethod
    def _range(argv: ast.expr, first: int) -> ast.expr:
        count = ast.Call(ast.Name("len", ast.Load()), [copy.deepcopy(argv)], [])
        return ast.Call(ast.Name("range", ast.Load()), [ast.Constant(first), count], [])

    @staticmethod
    def _argv(e: ast.expr) -> ast.expr:
        return e.value if isinstance(e, ast.Subscript) else e

    def visit_For(self, node: ast.For) -> ast.stmt:
        first = _looped(node.iter)
        if first is not None and isinstance(node.target, ast.Name):
            argv, index = self._argv(node.iter), self._index()
            bind = ast.AnnAssign(node.target, ast.Name("str", ast.Load()), self._read(argv, index), 1)
            node.body.insert(0, ast.copy_location(bind, node.target))
            node.target, node.iter = ast.Name(index, ast.Store()), ast.copy_location(self._range(argv, first), node.iter)
            ast.copy_location(node.target, node)
            ast.fix_missing_locations(node)
        self.generic_visit(node)
        return node

    def _comprehension(self, node: ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp) -> ast.expr:
        one = node.generators[0]
        first = _looped(one.iter)
        inner = [n for n in ast.walk(node) if isinstance(n, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp, ast.Lambda))]
        if first is not None and isinstance(one.target, ast.Name) and len(node.generators) == 1 and len(inner) == 1:
            argv, index = self._argv(one.iter), self._index()
            put = _Put(one.target.id, self._read(argv, index))
            one.target = ast.Name(index, ast.Store())
            one.iter = self._range(argv, first)
            one.ifs = [put.visit(c) for c in one.ifs]
            for part in ("elt", "key", "value"):
                if hasattr(node, part):
                    setattr(node, part, put.visit(getattr(node, part)))
            for n in ast.walk(node):
                if not hasattr(n, "lineno") and isinstance(n, (ast.expr, ast.stmt)):
                    ast.copy_location(n, node)
            ast.fix_missing_locations(node)
        self.generic_visit(node)
        return node

    visit_ListComp = visit_SetComp = visit_DictComp = visit_GeneratorExp = _comprehension

    def visit_Subscript(self, node: ast.Subscript) -> ast.expr:
        first = _sliced(node)
        if first is None:
            self.generic_visit(node)
            return node
        return self._call(node, MAKER, [ast.Constant(first)])

    def visit_Compare(self, node: ast.Compare) -> ast.expr:
        first = _looped(node.comparators[0])
        if first is None or len(node.ops) != 1 or not isinstance(node.ops[0], (ast.In, ast.NotIn)):
            self.generic_visit(node)
            return node
        found = self._call(node, FINDER, [self.visit(node.left), ast.Constant(first)])
        if isinstance(node.ops[0], ast.In):
            return found
        return ast.fix_missing_locations(ast.copy_location(ast.UnaryOp(ast.Not(), found), node))

    def _call(self, node: ast.expr, name: str, args: list[ast.expr]) -> ast.expr:
        self.used.setdefault(name, node.lineno)
        return ast.fix_missing_locations(ast.copy_location(ast.Call(ast.Name(name, ast.Load()), args, []), node))
