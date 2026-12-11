"""PR-D1a (#443, docs/design/typedpython-aot.md 6.3.4): the slot order of a function, taken from CPython itself.

CPython releases a frame's slots in reverse `co_varnames` order at function exit (parameters last), so the emitter needs
that order. The compiler runs in CPython 3.15, so the order is read from `compile()` of the function's own source: no
re-implementation of the symtable."""
from __future__ import annotations

import ast
import copy
import sys
import warnings


def slot_order(fn: ast.FunctionDef) -> list[str] | None:
    """`co_varnames` of `fn` as CPython compiles it (None when it does not compile standalone)."""
    node = copy.deepcopy(fn)
    node.decorator_list = []
    mod = ast.Module(body=[node], type_ignores=[])
    ast.fix_missing_locations(mod)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")           # (`return` in a `finally` block warns; the order is what is wanted)
            code = compile(mod, "<del-slots>", "exec")
    except (SyntaxError, ValueError):
        return None
    for const in code.co_consts:
        if hasattr(const, "co_varnames") and const.co_name == fn.name:
            return list(const.co_varnames)
    return None


def host_minor() -> str:
    """The CPython minor the order was taken from (a differential test pins the order per minor)."""
    return f"{sys.version_info.major}.{sys.version_info.minor}"
