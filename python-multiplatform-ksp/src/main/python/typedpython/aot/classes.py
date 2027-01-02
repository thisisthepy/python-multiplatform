"""Whole-program class immutability analysis and cycle-freedom proof (SPEC N-17, #486).

Single source of truth for PR-O1 (docs/design/typedpython-aot.md 6.3.1):
  1. Classifies every `(C, field)` as `immutable_after_init` iff no statement outside `C.__init__`
     anywhere in the program assigns to `field` on an instance of `C`, and `C.__init__` does not
     store `self` into any field or let `self` escape into any call.
  2. Proves cycle-freedom for every compiled class `C` by either type-graph acyclicity (Tarjan SCC)
     or `immutable_after_init` for every field that leads from a class of `C`'s SCC to another class of it
     (#735: a name or a count may change, it closes no cycle). A class proved by neither is *cyclic-capable*
     (`cyclic_classes`, with the reason in `cycle_reasons`): until PR-O2c that was the finding
     `aot/cycle-possible`; since PR-O2c (6.3.2 item 3, "Step 3 as implemented") such a class is compiled and
     tracked by the cycle collector of `runtime/tp_aot_gc.h`. Every class of the strongly connected component
     is cyclic-capable, not only its mutable members: trial deletion subtracts only the references between
     tracked objects, so an untracked class on a cycle would be a root that keeps the cycle forever.
     A `__del__` on a cyclic-capable class is `aot/cycle-del`.
  3. Provides the same `immutable_after_init` result to reference-counting elision (`aot/emit.py`, through
     `field_elidable`, which is off for every field of a cyclic-capable class: the safepoint invariant of
     the collector needs every reference to a tracked object counted) and library-mode safety
     (`aot/library.py`: `aot/library-mutable-class`).
"""
from __future__ import annotations

import dataclasses
import re
from dataclasses import dataclass, field

from typedpython import aotweak, ir
from typedpython.aot import acyclic
from typedpython.aotcheck import Finding
from typedpython.ir import Type


def _child_fields(base: type, seq: bool) -> tuple[str, ...]:
    """The names of the fields of every `base` node of the IR that hold an expression (`seq`: a tuple of them)."""
    nodes = [c for c in vars(ir).values() if isinstance(c, type)]
    names = {c.__name__ for c in nodes if issubclass(c, ir.Expr)}
    return tuple(sorted({f.name for c in nodes if issubclass(c, base) for f in dataclasses.fields(c)
                         if names & set(re.findall(r"\w+", str(f.type))) and ("tuple[" in str(f.type)) is seq}))


# The child expressions of every `ir.Expr` node, by attribute name: a single child (`EXPR_CHILD_ATTRS`,
# an `Expr` or None) and a tuple of children (`EXPR_CHILD_SEQS`); the same for the statements. Read from the IR itself, so a
# node is never invisible to a walker (review of #501; the nodes of a dict and a set were missing from a list kept by hand).
EXPR_CHILD_ATTRS, EXPR_CHILD_SEQS = _child_fields(ir.Expr, False), _child_fields(ir.Expr, True)
STMT_CHILD_ATTRS, STMT_CHILD_SEQS = _child_fields(ir.Stmt, False), _child_fields(ir.Stmt, True)
# The statements that hold a loop body.
LOOPS = (ir.ForRange, ir.While, ir.ForObj, ir.ForStr, ir.ForObjList, ir.ForDict, ir.ForDictList)


def _expr_uses_any(expr: ir.Expr, names: set[str]) -> bool:
    """True if `expr` references any local in `names`."""
    if isinstance(expr, ir.Local):
        return expr.name in names
    for attr in EXPR_CHILD_ATTRS:
        sub = getattr(expr, attr, None)
        if isinstance(sub, ir.Expr) and _expr_uses_any(sub, names):
            return True
    for attr in EXPR_CHILD_SEQS:
        subs = getattr(expr, attr, None)
        if isinstance(subs, tuple):
            for s in subs:
                if isinstance(s, ir.Expr) and _expr_uses_any(s, names):
                    return True
    return False


def _walk_stmts(stmts: tuple[ir.Stmt, ...]):
    """Yield every statement in `stmts` recursively."""
    for s in stmts:
        yield s
        if isinstance(s, ir.If):
            yield from _walk_stmts(s.then)
            yield from _walk_stmts(s.orelse)
        elif isinstance(s, ir.Try):                     # tier S3b
            yield from _walk_stmts(s.body)
            yield from _walk_stmts(s.orelse)
            for h in s.handlers:
                yield from _walk_stmts(h.body)
            yield from _walk_stmts(s.final)
        elif isinstance(s, LOOPS):
            yield from _walk_stmts(s.body)


def _check_init_escape(fn: ir.Function) -> str | None:
    """Return a reason string if `self` escapes in `C.__init__`, else None."""
    if not fn.params:
        return None
    self_name = fn.params[0].name
    aliases: set[str] = {self_name}
    all_stmts = list(_walk_stmts(fn.body))
    changed = True
    while changed:
        changed = False
        for s in all_stmts:
            if isinstance(s, ir.Assign) and isinstance(s.value, ir.Local) and s.value.name in aliases:
                if s.target not in aliases:
                    aliases.add(s.target)
                    changed = True

    def _expr_escapes(e: ir.Expr) -> str | None:
        if isinstance(e, (ir.Call, ir.New, ir.CallObject)):
            # an object call: `self` as the callee (a bound method) escapes like an argument
            operands = ((e.callee,) if isinstance(e, ir.CallObject) else ()) + e.args
            for a in operands:
                if _expr_uses_any(a, aliases):
                    return f"`self` escapes into a call in `{fn.name}`"
                sub = _expr_escapes(a)
                if sub is not None:
                    return sub
            return None
        if isinstance(e, (ir.ListDisplay, ir.ObjListDisplay, ir.DictDisplay)):
            for a in e.values if isinstance(e, ir.DictDisplay) else e.elements:
                if _expr_uses_any(a, aliases):
                    return f"`self` escapes into a list in `{fn.name}`"
                sub = _expr_escapes(a)
                if sub is not None:
                    return sub
            return None
        for attr in EXPR_CHILD_ATTRS:
            sub_e = getattr(e, attr, None)
            if isinstance(sub_e, ir.Expr):
                res = _expr_escapes(sub_e)
                if res is not None:
                    return res
        for attr in EXPR_CHILD_SEQS:
            subs = getattr(e, attr, None)
            if isinstance(subs, tuple):
                for sub_e in subs:
                    if isinstance(sub_e, ir.Expr):
                        res = _expr_escapes(sub_e)
                        if res is not None:
                            return res
        return None

    for s in all_stmts:
        if isinstance(s, ir.FieldSet):
            if _expr_uses_any(s.value, aliases):
                return f"`self` is stored into `{s.cls}.{s.field}` in `{fn.name}`"
            res = _expr_escapes(s.value)
            if res is not None:
                return res
        elif isinstance(s, ir.StoreIndex):
            if _expr_uses_any(s.value, aliases):
                return f"`self` is stored into a list in `{fn.name}`"
            res = _expr_escapes(s.value)
            if res is not None:
                return res
        elif isinstance(s, (ir.Assign, ir.ExprStmt, ir.Return)):
            val = getattr(s, "value", None)
            if isinstance(val, ir.Expr):
                res = _expr_escapes(val)
                if res is not None:
                    return res
        else:                                           # an item of a container, a condition, the source of a loop
            for e in _stmt_exprs(s):
                if isinstance(e, ir.Local) and e.name in aliases:
                    return f"`self` is stored into a container in `{fn.name}`"
                res = _expr_escapes(e)
                if res is not None:
                    return res
    return None


def _tarjan_scc(nodes: list[str], edges: dict[str, set[str]]) -> list[list[str]]:
    """Tarjan's strongly connected components algorithm."""
    index = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    sccs: list[list[str]] = []

    def strongconnect(v: str) -> None:
        nonlocal index
        indices[v] = index
        lowlink[v] = index
        index += 1
        stack.append(v)
        on_stack.add(v)
        for w in sorted(edges.get(v, ())):
            if w not in indices:
                strongconnect(w)
                lowlink[v] = min(lowlink[v], lowlink[w])
            elif w in on_stack:
                lowlink[v] = min(lowlink[v], indices[w])
        if lowlink[v] == indices[v]:
            comp: list[str] = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == v:
                    break
            sccs.append(comp)

    for v in nodes:
        if v not in indices:
            strongconnect(v)
    return sccs


@dataclass
class ClassAnalysis:
    """Whole-program class immutability, acyclicity, and layout metadata."""

    classes: dict[str, ir.ClassDecl] = field(default_factory=dict)
    field_map: dict[tuple[str, str], ir.FieldDecl] = field(default_factory=dict)
    immutable_fields: frozenset[tuple[str, str]] = field(default_factory=frozenset)
    immutable_ref_classes: frozenset[str] = field(default_factory=frozenset)
    immutable_all_classes: frozenset[str] = field(default_factory=frozenset)
    self_escapes: dict[str, str] = field(default_factory=dict)
    mutating_stores: dict[tuple[str, str], tuple[str, int]] = field(default_factory=dict)
    tail_field: dict[str, str | None] = field(default_factory=dict)
    cyclic_classes: frozenset[str] = field(default_factory=frozenset)      # PR-O2c: tracked by the collector
    cycle_reasons: dict[str, str] = field(default_factory=dict)           # why each of them may form a cycle
    del_set: frozenset[str] = field(default_factory=frozenset)            # PR-D1a: the del-reachable classes (6.3.4)
    del_fields: dict[str, tuple[str, ...]] = field(default_factory=dict)  # a class in `del_set`: its fields in `__init__` order
    # #735: a group of classes that can form a cycle -> (what is stored to, function, statement, line), for the error
    cycles: dict[frozenset[str], tuple[str, str, int | None, int]] = field(default_factory=dict)
    final_set: frozenset[str] = frozenset()                               # classes from which a `__del__` is reached
    weak_targets: frozenset[str] = frozenset()                            # #735: referenced by a `weakref.ref`
    findings: list[Finding] = field(default_factory=list)

    def field_immutable(self, cls: str, fname: str) -> bool:
        return (cls, fname) in self.immutable_fields

    def field_elidable(self, cls: str, fname: str) -> bool:
        """PR-O1's elision rules (3) and (4) may skip the retain of a read of `cls.fname`: the field is
        immutable-after-init and `cls` is not cyclic-capable (PR-O2c: at a collector safepoint no tracked
        object may be kept alive solely by an uncounted reference, so a tracked class's fields are always
        retained when read, immutable or not)."""
        return (cls not in self.cyclic_classes and cls not in self.del_set      # PR-D1a: counts are exact for DelSet
                and (cls, fname) in self.immutable_fields)

    def is_cyclic(self, cls: str) -> bool:
        return cls in self.cyclic_classes

    def class_immutable_for_library(self, cls: str) -> bool:
        seen: set[str] = set()
        stack: list[str] = [cls]
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            if cur not in self.immutable_all_classes:
                return False
            decl = self.classes.get(cur)
            if decl is not None:
                for fd in decl.field_decls:
                    if fd.type == Type.OBJ and fd.cls is not None and fd.cls in self.classes:
                        stack.append(fd.cls)
        return True


def _held_class(fd: ir.FieldDecl) -> str | None:
    """The class of the instances the field `fd` leads to: its own, or that of a list's items or a dict's values."""
    return ir.dict_vcls(fd.kinds) if fd.type is Type.DICT else fd.cls


def analyze_classes(module: ir.Module, rel: str, class_lines: dict[str, int] | None = None,
                    tagged_fields: set[tuple[str, str]] | None = None) -> ClassAnalysis:
    """Run the single whole-program immutability and cycle-freedom analysis on `module`."""
    classes = {c.name: c for c in module.classes}
    if not classes:
        return ClassAnalysis()
    lines = class_lines or {}
    tagged = tagged_fields or set()
    field_map: dict[tuple[str, str], ir.FieldDecl] = {}
    for c in module.classes:
        for fd in c.field_decls:
            field_map[(c.name, fd.name)] = fd

    # 1. Find all field stores outside C.__init__ (or on a non-self receiver inside C.__init__)
    mutating_stores: dict[tuple[str, str], tuple[str, int]] = {}
    funcs_by_name = {f.name: f for f in module.functions}
    for fn in module.functions:
        self_name = fn.params[0].name if fn.params else None
        for s in _walk_stmts(fn.body):
            if isinstance(s, ir.FieldSet):
                is_self_init = (
                    fn.name == f"{s.cls}.__init__"
                    and self_name is not None
                    and isinstance(s.obj, ir.Local)
                    and s.obj.name == self_name
                )
                if not is_self_init:
                    mutating_stores.setdefault((s.cls, s.field), (fn.name, fn.source_line))

    # 2. Check self escape in each C.__init__
    self_escapes: dict[str, str] = {}
    for cname in classes:
        init_fn = funcs_by_name.get(f"{cname}.__init__")
        if init_fn is not None:
            why = _check_init_escape(init_fn)
            if why is not None:
                self_escapes[cname] = why

    # 3. Classify immutable_fields, immutable_ref_classes, immutable_all_classes
    immutable_fields: set[tuple[str, str]] = set()
    for cname, decl in classes.items():
        if cname in self_escapes:
            continue
        for fd in decl.field_decls:
            # (tier S2a, the S2 review B4: a list field is never immutable-after-init, the list changes without any
            # field assignment)
            if (cname, fd.name) not in mutating_stores and fd.type not in (Type.OBJ_LIST, Type.DICT,    # (S2b: a dict)
                                                                           *ir.LIST_LISTS):           # (T1c: rows)
                immutable_fields.add((cname, fd.name))

    def _is_ref_field(cname: str, fd: ir.FieldDecl) -> bool:
        if fd.type == Type.OBJ:
            return True
        if fd.type in ir.ARRAYS or fd.type in (Type.STR, Type.STR_OPT, Type.OBJ_LIST, Type.DICT,   # (S1b; S2a; S2b)
                                               Type.BYTES, *ir.LIST_LISTS):                       # (#443 S2; T1c)
            return True
        if fd.type == Type.I64 and (cname, fd.name) in tagged:
            return True
        return False

    immutable_ref_classes: set[str] = set()
    immutable_all_classes: set[str] = set()
    for cname, decl in classes.items():
        if cname in self_escapes:
            continue
        if all((cname, fd.name) in immutable_fields for fd in decl.field_decls if _is_ref_field(cname, fd)):
            immutable_ref_classes.add(cname)
        if all((cname, fd.name) in immutable_fields for fd in decl.field_decls):
            immutable_all_classes.add(cname)

    # 4. Cycle-freedom proof via Tarjan SCC
    edges: dict[str, set[str]] = {c: set() for c in classes}
    for cname, decl in classes.items():
        for fd in decl.field_decls:
            if fd.type in (Type.OBJ, Type.OBJ_LIST) and fd.cls is not None and fd.cls in classes:
                edges[cname].add(fd.cls)        # (OBJ_LIST: the list's items, review B4: containers in the type graph)
            elif fd.type is Type.DICT and (vc := ir.dict_vcls(fd.kinds)) is not None and vc in classes:
                edges[cname].add(vc)            # (#443: the values of a dict of instances, B4 `dict[K, V] -> V`)

    sccs = _tarjan_scc(list(classes.keys()), edges)
    findings: list[Finding] = []
    cyclic_classes: set[str] = set()
    cycle_reasons: dict[str, str] = {}
    cycles: dict[frozenset[str], tuple[str, str, int | None, int]] = {}
    shown: acyclic.Result | None = None             # #735: the stores of the whole program, read at the first group that needs it
    groups = [set(comp) for comp in sccs if len(comp) > 1 or comp[0] in edges[comp[0]]]
    for comp in sccs:
        has_cycle = len(comp) > 1 or (len(comp) == 1 and comp[0] in edges[comp[0]])
        if not has_cycle:
            continue
        # Only a field that leads to a class of the component can close a cycle: a new object refers to older ones, so a
        # cycle needs such a field to change after `__init__` (#735). Another field may change (a name, a count).
        members = set(comp)
        closing = {c: [fd for fd in classes[c].field_decls
                       if fd.type in (Type.OBJ, Type.OBJ_LIST, Type.DICT) and _held_class(fd) in members
                       and (c, fd.name) not in immutable_fields]
                   for c in comp}
        culprits = [c for c in comp if closing[c]]
        if not culprits:
            continue
        if shown is None:
            shown = acyclic.analyze(module, groups, edges)
        if frozenset(members) in shown.shown:
            continue
        cycles[frozenset(members)] = shown.why.get(frozenset(members)) or (
            f"the stores of the program could not all be read ({shown.unknown})", "", None, lines.get(comp[0], 1))
        for cname in comp:
            culprit = cname if closing[cname] else culprits[0]
            if culprit in self_escapes:
                reason = self_escapes[culprit]
            else:
                mut = [fd for fd in closing[culprit] if (culprit, fd.name) in mutating_stores]
                if mut:
                    fname = f"{culprit}.{mut[0].name}"
                    where_fn, where_line = mutating_stores[(culprit, mut[0].name)]
                    if where_fn == f"{culprit}.__init__":
                        reason = f"field `{fname}` is mutated on another instance in `{where_fn}` (line {where_line})"
                    else:
                        reason = f"field `{fname}` is mutated outside `__init__` in `{where_fn}` (line {where_line})"
                else:
                    reason = f"field `{culprit}.{closing[culprit][0].name}` is a container, which can change after `__init__`"
            # PR-O2c: the class is compiled, tracked by the cycle collector (it was `aot/cycle-possible`)
            cyclic_classes.add(cname)
            cycle_reasons[cname] = reason
            if classes[cname].has_del:
                findings.append(Finding(
                    rel, lines.get(cname, 1), "error", None, "aot/cycle-del", cname,
                    f"class `{cname}` defines `__del__` but may form a reference cycle ({reason}); a finalizer "
                    "is permitted only on a class proved acyclic (an acyclic class graph or immutable-after-init "
                    "reference fields), because the collector that frees a cycle runs no user code",
                    None,
                ))

    # 5. Last self-referential field for tail-loop release
    tail_field: dict[str, str | None] = {}
    for cname, decl in classes.items():
        last_self: str | None = None
        for fd in decl.field_decls:
            if fd.type == Type.OBJ and fd.cls == cname:
                last_self = fd.name
        tail_field[cname] = last_self

    del_set, del_fields = _del_analysis(module, rel, lines, classes, field_map, edges, cyclic_classes,
                                        funcs_by_name, findings, cycle_reasons)

    return ClassAnalysis(
        cycles=cycles,
        del_set=frozenset(del_set),
        final_set=frozenset(c for c in del_set if any(classes[h].has_del for h in _leads_to(c, edges))),
        weak_targets=frozenset(t for c in classes if (t := aotweak.target(c)) is not None),
        del_fields=del_fields,
        classes=classes,
        field_map=field_map,
        immutable_fields=frozenset(immutable_fields),
        immutable_ref_classes=frozenset(immutable_ref_classes),
        immutable_all_classes=frozenset(immutable_all_classes),
        self_escapes=self_escapes,
        mutating_stores=mutating_stores,
        tail_field=tail_field,
        cyclic_classes=frozenset(cyclic_classes),
        cycle_reasons=cycle_reasons,
        findings=findings,
    )


# --- PR-D1a (#443, docs/design/typedpython-aot.md 6.3.4): the del-reachable classes and what a finalizer may do -----------

def _escapes_param(fns: dict[str, ir.Function], fn: ir.Function, index: int, memo: dict[tuple[str, int], bool]) -> bool:
    """True if parameter `index` of `fn` is stored, returned, captured or otherwise kept: any use but a field read or
    write on it, an identity test, or an argument position of a callee that does not keep it (an optimistic fixpoint
    on a recursive call: the escape itself appears at a direct site)."""
    key = (fn.name, index)
    if key in memo:
        return memo[key]
    memo[key] = False
    name = fn.params[index].name if index < len(fn.params) else None
    if name is None:
        memo[key] = True
        return True

    def esc(e: ir.Expr) -> bool:
        if isinstance(e, ir.Local):
            return e.name == name                     # a bare occurrence in a position nothing above made safe
        if isinstance(e, ir.FieldGet):
            if isinstance(e.obj, ir.Local) and e.obj.name == name:
                return False
            return esc(e.obj)
        if isinstance(e, ir.Is):
            return any(esc(x) for x in (e.left, e.right) if not (isinstance(x, ir.Local) and x.name == name))
        if isinstance(e, ir.Call):
            callee = fns.get(e.function)
            for i, a in enumerate(e.args):
                if isinstance(a, ir.Local) and a.name == name:
                    if callee is None or _escapes_param(fns, callee, i, memo):
                        return True
                elif esc(a):
                    return True
            return False
        for attr in EXPR_CHILD_ATTRS:
            sub = getattr(e, attr, None)
            if isinstance(sub, ir.Expr) and esc(sub):
                return True
        for attr in EXPR_CHILD_SEQS:
            subs = getattr(e, attr, None)
            if isinstance(subs, tuple) and any(isinstance(x, ir.Expr) and esc(x) for x in subs):
                return True
        return False

    for st in _walk_stmts(fn.body):
        if isinstance(st, ir.FieldSet):
            if not (isinstance(st.obj, ir.Local) and st.obj.name == name) and esc(st.obj):
                memo[key] = True
                return True
            if esc(st.value):
                memo[key] = True
                return True
            continue
        if isinstance(st, ir.Assign) and st.target == name:
            continue
        if any(esc(v) for v in _stmt_exprs(st)):
            memo[key] = True
            return True
    return False


def _reachable_calls(fns: dict[str, ir.Function], start: ir.Function) -> list[ir.Function]:
    seen: dict[str, ir.Function] = {}
    todo = [start]
    while todo:
        f = todo.pop()
        if f.name in seen:
            continue
        seen[f.name] = f
        for st in _walk_stmts(f.body):
            for n in _stmt_exprs(st):
                for sub in _all_exprs(n):
                    if isinstance(sub, ir.Call) and sub.function in fns:
                        todo.append(fns[sub.function])
    return list(seen.values())


def _all_exprs(e: ir.Expr):
    yield e
    for attr in EXPR_CHILD_ATTRS:
        sub = getattr(e, attr, None)
        if isinstance(sub, ir.Expr):
            yield from _all_exprs(sub)
    for attr in EXPR_CHILD_SEQS:
        subs = getattr(e, attr, None)
        if isinstance(subs, tuple):
            for x in subs:
                if isinstance(x, ir.Expr):
                    yield from _all_exprs(x)


def _stmt_exprs(st: ir.Stmt):
    """The expressions a statement itself evaluates (not those of the statements nested in it)."""
    for attr in STMT_CHILD_ATTRS + STMT_CHILD_SEQS:
        v = getattr(st, attr, None)
        for x in v if isinstance(v, tuple) else (v,):
            if isinstance(x, ir.Expr):
                yield x


def _leads_to(c: str, edges: dict[str, set[str]]) -> set[str]:
    """`c` and every class its fields lead to."""
    seen, todo = {c}, [c]
    while todo:
        for d in edges[todo.pop()]:
            if d not in seen:
                seen.add(d)
                todo.append(d)
    return seen


def _del_analysis(module: ir.Module, rel: str, lines: dict[str, int], classes: dict[str, ir.ClassDecl],
                  field_map: dict[tuple[str, str], ir.FieldDecl], edges: dict[str, set[str]],
                  cyclic: set[str], funcs_by_name: dict[str, ir.Function], findings: list[Finding],
                  reasons: dict[str, str]) -> tuple[set[str], dict[str, tuple[str, ...]]]:
    """DelSet: a class with `__del__` and every class that reaches one through a field (6.3.4). Every refusal of the
    design's subset that is about a class or a finalizer's body is reported here (the rest are the emitter's)."""
    roots = {c for c, d in classes.items() if d.has_del}
    # #735: a weak reference shows when its object dies, as `__del__` does: the same exact counts
    weak = {t for c in classes if (t := aotweak.target(c)) is not None}
    if not roots and not weak:
        return set(), {}

    def holding(of: set[str]) -> set[str]:
        out = set(of)
        changed = True
        while changed:
            changed = False
            for c, outs in edges.items():
                if c not in out and outs & out:
                    out.add(c)
                    changed = True
        return out

    final = holding(roots)
    del_set = holding(roots | weak)

    def report(line: int, rule: str, name: str, message: str) -> None:
        findings.append(Finding(rel, line, "error", None, rule, name, message, None))

    # reach: no cyclic-capable class may hold a DelSet class (the collector would release it at a moment CPython does
    # not choose)
    reach: dict[str, set[str]] = {}

    def reachable(c: str) -> set[str]:
        if c in reach:
            return reach[c]
        out: set[str] = set()
        todo = [c]
        while todo:
            x = todo.pop()
            for y in edges.get(x, ()):
                if y not in out:
                    out.add(y)
                    todo.append(y)
        reach[c] = out
        return out

    for c in sorted(cyclic):
        hit = sorted((reachable(c) & del_set) - {c})
        if c in del_set and not (final & (reachable(c) | {c})):
            tgt = c if c in weak else next(h for h in hit if h in weak)
            report(lines.get(c, 1), "aot/weak-cycle", c,
                   f"class `{c}` may form a reference cycle ({reasons[c]}) and "
                   + (f"is referenced weakly" if tgt == c else f"holds `{tgt}`, which is referenced weakly")
                   + ": when the cycle collector runs is not CPython's moment, and the weak reference would show it. Make the "
                   "field that leads back the weak one")
        elif hit or (c in del_set and not classes[c].has_del):
            tgt = hit[0] if hit else c
            report(lines.get(c, 1), "aot/del-cycle-reach", c,
                   f"class `{c}` may form a reference cycle and holds `{tgt}`, which has a finalizer; the cycle collector "
                   "runs when CPython's own thresholds say, so the finalizer's moment is not reproducible")
    # DelSet members: containers and exceptions are out of D1a/D1b
    for c in sorted(del_set):
        decl = classes[c]
        if decl.is_exc:
            report(lines.get(c, 1), "aot/del-exc-class", c, f"exception class `{c}` holds or has a finalizer: not supported")
        for fd in decl.field_decls:
            if fd.type in (Type.DICT, Type.DICT_LIST, Type.STR_LIST, Type.STR_OPT_LIST, Type.BYTES_LIST) \
                    or fd.type in ir.LIST_LISTS:
                if fd.cls in del_set:
                    report(lines.get(c, 1), "aot/del-container-op", f"{c}.{fd.name}",
                           f"field `{c}.{fd.name}` is a container of `{fd.cls}`: only a list of instances releases in a "
                           "measured order (D1c)")
        # field order: __init__ stores every field once, in straight line (trivial init), the order is the release order
        init_fn = funcs_by_name.get(f"{c}.__init__")
        if c not in final:
            order: tuple[str, ...] = ()
        elif init_fn is None:
            if decl.field_decls:
                report(lines.get(c, 1), "aot/del-field-order", c,
                       f"class `{c}` has fields but no `__init__`: the order its fields are stored in is not defined")
            order = ()
        else:
            order_l = [st.field for st in init_fn.body if isinstance(st, ir.FieldSet)]
            if not decl.trivial_init or len(order_l) != len(decl.field_decls) or len(set(order_l)) != len(order_l) \
                    or len(order_l) != len(init_fn.body):
                report(init_fn.source_line, "aot/del-field-order", c,
                       f"`{c}.__init__` must store every field exactly once, unconditionally, in straight-line "
                       "statements (a store of a parameter): the release order of the fields is that order")
            order = tuple(order_l)
        if c not in final:              # no `__del__` is reached from here: nothing sees in which order the fields go
            order = tuple(fd.name for fd in decl.field_decls)
        _DEL_FIELDS[c] = order
    for r in sorted(roots):
        fn = funcs_by_name.get(f"{r}.__del__")
        if fn is None:
            continue
        _check_finalizer(module, rel, r, fn, funcs_by_name, report)
    findings.extend(del_call_findings(module, rel, funcs_by_name))
    out_fields = {c: _DEL_FIELDS.pop(c) for c in list(_DEL_FIELDS)}
    return del_set, out_fields


_DEL_FIELDS: dict[str, tuple[str, ...]] = {}


def _check_finalizer(module: ir.Module, rel: str, cls: str, fn: ir.Function, fns: dict[str, ir.Function],
                     report) -> None:
    memo: dict[tuple[str, int], bool] = {}
    if _escapes_param(fns, fn, 0, memo):
        report(fn.source_line, "aot/del-resurrect", f"{cls}.__del__",
               f"`{cls}.__del__` lets `self` outlive the call (stored, returned, captured or passed to a function that "
               "keeps it): a resurrected object is outside the subset")
    for f in _reachable_calls(fns, fn):
        if f.name == f"{aotweak.PREFIX}{cls}._tp_get":      # #735: it would give `self` itself, which could then be kept
            report(fn.source_line, "aot/del-resurrect", f"{cls}.__del__",
                   f"`{cls}.__del__` reads a weak reference to a `{cls}`, which may be to the object being finalised: an object that "
                   "comes back is outside the subset")
        for st in _walk_stmts(f.body):
            if isinstance(st, ir.SysExit) or (isinstance(st, ir.Raise) and st.kind == "SystemExit"):
                report(f.source_line, "aot/del-exit", f"{cls}.__del__",
                       f"`sys.exit` or `raise SystemExit` is reachable from `{cls}.__del__` (CPython would print it as "
                       "an ignored exception)")
                return


def del_call_findings(module: ir.Module, rel: str, fns: dict[str, ir.Function]) -> list[Finding]:
    """An explicit `x.__del__()`: CPython would run the finalizer again at the release."""
    out: list[Finding] = []
    for f in module.functions:
        for st in _walk_stmts(f.body):
            for n in _stmt_exprs(st):
                for sub in _all_exprs(n):
                    if isinstance(sub, ir.Call) and sub.function.endswith(".__del__"):
                        out.append(Finding(rel, f.source_line, "error", None, "aot/del-call", sub.function,
                                           f"`{sub.function}` is called explicitly; the finalizer would run a second time "
                                           "at the release", f.name))
    return out
