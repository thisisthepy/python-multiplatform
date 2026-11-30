"""#587 Work 1: the real-time check of the AOT mode (agent proposal, not owner-confirmed).

A module-level function marked `@realtime` (`program.Program.realtime`) and every compiled function it calls must run
without a pause the program could avoid:

- no heap allocation other than a scope region or a virtual object: every IR node that makes a list, a dict, a set, a
  str or bytes, a tuple key, or that may grow a container, is refused where it is;
- no object of a compiled class on the heap: an `ir.New` whose site the allocation plan (`aot/alloc.py`) puts on the
  heap (`heap-rc`) is refused, and a `heap-gc` site (a cyclic-capable class: it links the cycle collector) too;
- no interpreter call: an `ir.CallObject` / `ir.GetAttr` / `ir.Global` (a CPython object operation) is refused.

Each violation is the finding `aot/realtime` at the source line of the statement that holds it, naming the marked
function it is reached from (and the function it is in, when that is a callee). A site is reported once.
"""
from __future__ import annotations

import ast
import dataclasses

from typedpython import ir, resume
from typedpython.aotcheck import Finding

# IR nodes that allocate on the heap (a new container, str or bytes) or may (a container that grows)
_ALLOC = {
    "NewArray": "a new list", "CopyArray": "a list copy", "NewList": "a new list", "NewDict": "a new dict",
    "Format": "a formatted str", "BuildString": "a new str", "Box": "a boxed CPython object",
    "ListAppend": "a list that may grow", "ListInsert": "a list that may grow", "ListExtend": "a list that may grow",
    "ListConcat": "a new list", "ListRepeat": "a new list", "ListSlice": "a list slice", "ListStr": "a new str",
    "ListDisplay": "a new list", "ListSetSlice": "a list that may grow", "FString": "a new str",
    "StrConcat": "a new str", "StrRepeat": "a new str", "StrSlice": "a new str", "StrOf": "a new str",
    "StrEncode": "new bytes", "BytesDecode": "a new str", "BytesNew": "new bytes", "BytesFromList": "new bytes",
    "BytesDisplay": "new bytes", "StrChr": "a new str", "ArgvStr": "a new str", "ListListDisplay": "a new list",
    "ListListSlice": "a list slice", "StrMethod": "a new str", "StrWrite": "a new str",
    "StrListDisplay": "a new list", "ObjListDisplay": "a new list", "ObjListStore": "a list store",
    "StrListStore": "a list store", "DictDisplay": "a new dict", "DictStore": "a dict that may grow",
    "DictSetDefault": "a dict that may grow", "DictCopy": "a dict copy", "DictStr": "a new str",
    "DictUpdate": "a dict that may grow", "KeyTuple": "a tuple key", "DictListDisplay": "a new list",
    "DictListStore": "a list store", "DictView": "a dict view", "DictViewStr": "a new str",
    "SetFromList": "a new set", "SetDisplay": "a new set", "SetOp": "a new set", "SetAdd": "a set that may grow",
}
_INTERPRETER = {"CallObject": "a call through the interpreter", "GetAttr": "an attribute read through the interpreter",
                "Global": "a module global read through the interpreter"}


def _nodes(x):
    """Every IR node under `x` (itself included), depth first; statement bodies too."""
    if isinstance(x, (ir.Expr, ir.Stmt)):
        yield x
        for f in dataclasses.fields(x):
            yield from _nodes(getattr(x, f.name))
    elif isinstance(x, (tuple, list)):
        for y in x:
            yield from _nodes(y)


def _top_statements(body):
    """Every statement of a body, nested blocks included, each with its own expressions (not the nested statements)."""
    for st in body:
        yield st
        for f in dataclasses.fields(st):
            v = getattr(st, f.name)
            if isinstance(v, tuple) and v and all(isinstance(s, ir.Stmt) for s in v):
                yield from _top_statements(v)


def _own_nodes(st):
    """The nodes of one statement, not those of its nested statement blocks."""
    yield st
    for f in dataclasses.fields(st):
        v = getattr(st, f.name)
        if isinstance(v, tuple) and v and all(isinstance(s, ir.Stmt) for s in v):
            continue
        yield from _nodes(v)


def check(module: ir.Module, program, plan, only: set[str] | None = None) -> list[Finding]:
    """The `aot/realtime` findings of the marked functions of `program` in the verified `module`; `plan` is the
    allocation plan (`alloc.analyze_alloc`); `only` (a library: the functions it compiles) limits the marked roots."""
    if not program.realtime:
        return []
    fns = {f.name: f for f in module.functions}
    bodies = program.bodies()
    heap: dict[tuple[str, str], str] = {}          # (function, class) -> its heap strategy (the plan has no statement lines)
    for s in plan.sites:
        if s.strategy in ("heap-rc", "heap-gc") and heap.get((s.fn_name, s.cls_name)) != "heap-gc":
            heap[(s.fn_name, s.cls_name)] = s.strategy
    out: list[Finding] = []
    seen: set[tuple[int, str]] = set()

    def line_of(fn_name: str, st) -> int:
        node = bodies.get(fn_name)
        number = getattr(st, "stmt", None)
        if isinstance(node, ast.FunctionDef) and number is not None:
            stmts = resume.statements(node)
            if 0 <= number < len(stmts):
                return stmts[number].lineno
        return fns[fn_name].source_line

    def report(line: int, root: str, fn_name: str, what: str) -> None:
        if (line, what) in seen:
            return
        seen.add((line, what))
        where = "" if fn_name == root else f" in `{fn_name}`, which it calls,"
        out.append(Finding(program.rel, line, "error", None, "aot/realtime", root,
                           f"`{root}` is marked @realtime, but{where} this line makes {what}", root))

    for root in sorted(program.realtime, key=program.realtime.get):
        if only is not None and root not in only:
            continue
        todo, done = [root], set()
        while todo:
            name = todo.pop()
            if name in done or name not in fns:
                continue
            done.add(name)
            for st in _top_statements(fns[name].body):
                line = line_of(name, st)
                for n in _own_nodes(st):
                    kind = type(n).__name__
                    if kind in _ALLOC:
                        report(line, root, name, _ALLOC[kind])
                    elif kind in _INTERPRETER:
                        report(line, root, name, _INTERPRETER[kind])
                    elif isinstance(n, ir.New):
                        s = heap.get((name, n.cls))
                        if s == "heap-gc":
                            report(line, root, name, f"a `{n.cls}` on the heap, a cyclic-capable class (it links the "
                                                     "cycle collector)")
                        elif s is not None:
                            report(line, root, name, f"a `{n.cls}` on the heap (neither virtual nor in a region)")
                    elif isinstance(n, ir.Call):
                        todo.append(n.function)
    return out
