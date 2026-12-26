"""Thread-escape analysis of the TypedPython AOT mode, tier T step 1b (PR-T1b, #443; design 4.4.1 "Which objects are shared",
agent proposal, not owner-confirmed).

Whole-program, flow-insensitive, context-insensitive, inclusion-based points-to analysis (Andersen) over the desugared
module (`aotthreads.desugar` has already turned `Thread(...)` into `_tp_spawn_k(_tp_Args_k(...))`, `with lock:` into
acquire / try / finally release and module slots into extra parameters). It is cheap because the program has only static
calls: a call names a module function, a class, or a method (a method call is resolved by the method's name over every
class that defines it, as the receiver's class is not needed for soundness).

Abstract objects are allocation sites: a list, dict, set display or constructor, a comprehension, `[x] * n`, a copy, a class
instantiation, `Lock()` and the Thread handle. Field and element cells of a site are nodes `(site, field)` (`[]` is the
element cell of a container). A site is *shared* when one of these roots holds, closed under reachability:

  R1  it is reachable from an argument of a `Thread(...)`, unless that argument is a *transfer*: a fresh allocation
      whose contents hold no other object (its only reference is the thread's);
  R2  it is a module slot a thread target reads (the slot travels to the thread as an extra argument, so this is R1 by
      another path; it is reported as R2: the slot is accessed by the main program and by a thread);
  R3  it is a `Lock`, an `Event` (T1c), a queue (T1d) or a Thread handle (their state is always atomic or under
      their own lock);
  R4  it is stored into (or reachable from) a shared site.

Differences from the design text, named in "T1b as built": there are no thread contexts `M` / `T_k` / MANY (a slot reaches a
thread only through an argument, so the root R2 is read off the arguments), a transfer is accepted only when the fresh
object holds no reference at all, and the answer is per allocation site for the report and per variable name for the
emitter (an operation is shared when its operand name may hold a shared site; a name the analysis does not know is shared).
Imprecision costs speed, never correctness.
"""
from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field

from typedpython.aotthreads import ARGS, EVENT, LOCK, QUEUE_FAMILIES, SYNC_CLASSES, THREAD

MUTANT_NOTHING_SHARED = False           # test hook: the analysis answers "nothing is shared" (a mutant the tests must catch)
MAIN_FN = "__tp_main"                   # frontend.AOT_ENTRY: the `if __name__ == "__main__":` block

_BUILTIN_NEW = {"list": "list", "sorted": "list", "reversed": "list", "dict": "dict", "set": "set", "zip": "list",
                "enumerate": "list", "tuple": "list", "frozenset": "set"}
_STORE_METHODS = frozenset({"append", "insert", "add", "appendleft"})
_BULK_METHODS = frozenset({"extend", "update"})
_LOAD_METHODS = frozenset({"pop", "get", "setdefault", "popitem", "popleft", "copy", "keys", "values", "items"})
ELEM = "[]"
# tier T1c: an element local of a tuple or an element list of a list of tuples (typedpython/tuples.py, which runs after
# this analysis's tree was taken): `ps__1` of `ps`, `t__0__1` of `t`
_ELEMENT = re.compile(r"(.+?)(?:__\d+)+")


@dataclass
class Site:
    id: int
    kind: str                           # list, dict, set, inst, Lock, Thread, Event
    cls: str | None
    fn: str
    line: int
    target: str | None                  # the name it is first assigned to
    node: ast.AST | None = None

    def desc(self) -> str:
        if self.kind == "Queue":                       # `_tp_Queue_int` -> `Queue()`
            what = (self.cls or "_tp_Queue").split("_")[2] + "()"
        else:
            what = {"inst": f"{self.cls}(...)", "Lock": "Lock", "Thread": "Thread", "Event": "Event",
                    "Sync": (self.cls or "_tp_Sync")[len("_tp_"):] + "()"}.get(self.kind, self.kind)
        return f"{self.target} = {what}" if self.target else what


@dataclass
class Result:
    sites: list[Site] = field(default_factory=list)
    shared: dict[int, str] = field(default_factory=dict)             # site id -> the first root that made it shared
    transfers: dict[int, str] = field(default_factory=dict)          # site id -> why it is a transfer
    var_pts: dict[tuple[str, str], frozenset[int]] = field(default_factory=dict)
    threads: bool = False
    # function -> the function of the source it is a copy of (`aot/narrow.py`): the same text on the same objects
    copies: dict[str, str] = field(default_factory=dict)

    def is_shared_site(self, i: int) -> bool:
        return i in self.shared

    def shared_var(self, fn: str, name: str) -> bool:
        """May the variable `name` of function `fn` hold a shared object? Unknown names say yes (a compiler temporary)."""
        if not self.threads:
            return False
        fn = self.copies.get(fn, fn)
        key = MAIN_FN if fn.endswith("__tp_main") else fn
        pts = self.var_pts.get((key, name))
        if pts is None:
            # tier T1c: a list of tuples is one site (the list display or the parameter the analysis saw); its element
            # lists, which the tuple pass names `ps__0`, `ps__1`, ..., are shared exactly when it is (and the elements
            # of a tuple when the tuple's own points-to set says so)
            m = _ELEMENT.fullmatch(name)
            if m is not None:
                pts = self.var_pts.get((key, m.group(1)))
        if pts is None:
            return True
        return any(i in self.shared for i in pts)

    def kinds_shared(self) -> set[str]:
        return {s.kind if s.kind != "inst" else f"inst:{s.cls}" for s in self.sites if s.id in self.shared}

    def report(self) -> str:
        if not self.threads:
            return "no threads\n"
        lines: list[str] = []
        for s in self.sites:
            if s.cls is not None and s.cls.startswith(ARGS):
                continue
            if s.kind == "inst" and (s.cls or "").startswith("_tp_"):
                continue
            shown = "main" if s.fn == MAIN_FN else s.fn
            if s.id in self.shared:
                lines.append(f"{shown}:{s.line} {s.desc()} -> heap-rc (shared) [{self.shared[s.id]}]")
            elif s.id in self.transfers:
                lines.append(f"{shown}:{s.line} {s.desc()} -> heap-rc (local) [transfer: {self.transfers[s.id]}]")
            else:
                lines.append(f"{shown}:{s.line} {s.desc()} -> heap-rc (local) [no thread can reach it]")
        return "\n".join(lines) + "\n"


class _Analysis:
    def __init__(self, tree: ast.Module, sites_info: dict[str, object]) -> None:
        self.tree = tree
        self.info = sites_info                                       # carrier class name -> aotthreads.Site
        self.fns: dict[str, ast.FunctionDef] = {}
        self.classes: dict[str, ast.ClassDef] = {}
        self.methods: dict[str, list[tuple[str, ast.FunctionDef]]] = {}
        self.sites: list[Site] = []
        self.site_of: dict[int, int] = {}                            # id(ast node) -> site id
        self.pts: dict[tuple, set[int]] = {}
        self.target_name: dict[int, str] = {}
        self.changed = False
        self.fn = ""
        self.holds: dict[str, dict[str, ast.expr]] = {}              # function -> hidden `_tp_a` name -> its assigned expression
        self.carriers: list[tuple[Site, ast.Call, str]] = []         # (carrier site, construction call, function)
        self.lines: dict[int, int] = {}
        for s in tree.body:
            if isinstance(s, ast.FunctionDef):
                self.fns[s.name] = s
            elif isinstance(s, ast.ClassDef):
                self.classes[s.name] = s
                for m in s.body:
                    if isinstance(m, ast.FunctionDef):
                        self.methods.setdefault(m.name, []).append((s.name, m))
            elif isinstance(s, ast.If) and isinstance(s.test, ast.Compare) and isinstance(s.test.left, ast.Name) \
                    and s.test.left.id == "__name__":
                fd = ast.FunctionDef(name=MAIN_FN, args=ast.arguments(posonlyargs=[], args=[], kwonlyargs=[], kw_defaults=[],
                                                                      defaults=[]), body=s.body, decorator_list=[])
                self.fns[MAIN_FN] = fd

    # -- node sets

    def get(self, key: tuple) -> set[int]:
        return self.pts.setdefault(key, set())

    def add(self, key: tuple, vals: set[int] | frozenset[int]) -> None:
        cur = self.get(key)
        n = len(cur)
        cur |= vals
        if len(cur) != n:
            self.changed = True

    def new_site(self, node: ast.AST, kind: str, cls: str | None = None) -> int:
        i = self.site_of.get(id(node))
        if i is None:
            i = len(self.sites)
            self.site_of[id(node)] = i
            self.sites.append(Site(i, kind, cls, self.fn, getattr(node, "lineno", 0), self.target_name.get(id(node)), node))
            self.changed = True
        return i

    def elems(self, sites: set[int]) -> set[int]:
        out: set[int] = set()
        for s in sites:
            out |= self.get(("f", s, ELEM))
        return out

    def load_field(self, sites: set[int], name: str) -> set[int]:
        out: set[int] = set()
        for s in sites:
            out |= self.get(("f", s, name))
        return out

    def store_field(self, sites: set[int], name: str, vals: set[int]) -> None:
        if vals:
            for s in sites:
                self.add(("f", s, name), vals)

    # -- calls

    def bind_call(self, fname: str, f: ast.FunctionDef, args: list[ast.expr], recv: set[int] | None = None) -> set[int]:
        params = [a.arg for a in f.args.args]
        off = 0
        if recv is not None and params:
            self.add(("v", fname, params[0]), recv)
            off = 1
        for p, a in zip(params[off:], args):
            self.add(("v", fname, p), self.ev(a))
        return set(self.get(("r", fname)))

    def ev_call(self, e: ast.Call) -> set[int]:
        f = e.func
        if isinstance(f, ast.Name):
            n = f.id
            if n in self.fns and n != MAIN_FN:
                return self.bind_call(n, self.fns[n], list(e.args))
            if n in self.classes:
                kind = "Lock" if n == LOCK else "Thread" if n == THREAD else "Event" if n == EVENT else \
                    "Sync" if n in SYNC_CLASSES else "Queue" if _is_queue(n) else "inst"
                s = self.new_site(e, kind, n)
                site = {s}
                init = f"{n}.__init__"
                for cn, m in self.methods.get("__init__", []):
                    if cn == n:
                        self.bind_call(init, m, list(e.args), site)
                if n.startswith(ARGS):
                    if not any(c[1] is e for c in self.carriers):
                        self.carriers.append((self.sites[s], e, self.fn))
                else:
                    for a in e.args:
                        self.ev(a)
                return site
            if n in _BUILTIN_NEW:
                s = self.new_site(e, _BUILTIN_NEW[n])
                for a in e.args:
                    v = self.ev(a)
                    self.add(("f", s, ELEM), self.elems(v) | v)
                return {s}
            for a in e.args:
                self.ev(a)
            if n in ("min", "max", "sum", "next", "iter", "abs"):
                out: set[int] = set()
                for a in e.args:
                    out |= self.elems(self.ev(a))
                return out
            return set()
        if isinstance(f, ast.Attribute):
            recv = self.ev(f.value)
            out = set()
            name = f.attr
            args = list(e.args)
            for cn, m in self.methods.get(name, []):
                # (#443 T1d: a queue's methods too, so an item `put` reaches the queue's list and is shared with it, R4)
                mine = {s for s in recv if self.sites[s].kind in ("inst", "Lock", "Thread", "Event", "Queue", "Sync")
                        and self.sites[s].cls == cn}
                if mine:
                    out |= self.bind_call(f"{cn}.{name}", m, args, mine)
            vals = [self.ev(a) for a in args]
            containers = {s for s in recv if self.sites[s].kind in ("list", "dict", "set")}
            if containers:
                if name in _STORE_METHODS:
                    allv: set[int] = set()
                    for v in vals:
                        allv |= v
                    self.store_field(containers, ELEM, allv)
                elif name in _BULK_METHODS:
                    allv = set()
                    for v in vals:
                        allv |= self.elems(v) | v
                    self.store_field(containers, ELEM, allv)
                if name in _LOAD_METHODS or name in _STORE_METHODS and name == "setdefault":
                    if name == "copy":
                        s = self.new_site(e, "list" if any(self.sites[c].kind == "list" for c in containers) else "dict")
                        self.add(("f", s, ELEM), self.elems(containers))
                        out.add(s)
                    elif name in ("keys", "values", "items"):
                        out |= containers
                    else:
                        out |= self.elems(containers)
                        if name == "setdefault":
                            for v in vals[1:]:
                                self.store_field(containers, ELEM, v)
            return out
        for a in e.args:
            self.ev(a)
        return set()

    # -- expressions

    def own(self, e: ast.expr) -> int | None:
        return self.site_of.get(id(e))

    def ev(self, e: ast.expr | None) -> set[int]:
        if e is None:
            return set()
        if isinstance(e, ast.Name):
            return set(self.get(("v", self.fn, e.id)))
        if isinstance(e, ast.Call):
            return self.ev_call(e)
        if isinstance(e, ast.Attribute):
            return self.load_field(self.ev(e.value), e.attr)
        if isinstance(e, ast.Subscript):
            base = self.ev(e.value)
            if isinstance(e.slice, ast.Slice):
                s = self.new_site(e, "list")
                self.add(("f", s, ELEM), self.elems(base))
                return {s}
            return self.elems(base)
        if isinstance(e, (ast.List, ast.Set)):
            s = self.new_site(e, "list" if isinstance(e, ast.List) else "set")
            for x in e.elts:
                self.add(("f", s, ELEM), self.ev(x))
            return {s}
        if isinstance(e, ast.Dict):
            s = self.new_site(e, "dict")
            for k, v in zip(e.keys, e.values):
                self.add(("f", s, ELEM), self.ev(k) | self.ev(v))
            return {s}
        if isinstance(e, ast.Tuple):
            out: set[int] = set()
            for x in e.elts:
                out |= self.ev(x)
            return out
        if isinstance(e, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            s = self.new_site(e, "dict" if isinstance(e, ast.DictComp) else "set" if isinstance(e, ast.SetComp) else "list")
            for g in e.generators:
                it = self.ev(g.iter)
                for n in ast.walk(g.target):
                    if isinstance(n, ast.Name):
                        self.add(("v", self.fn, n.id), self.elems(it))
                for c in g.ifs:
                    self.ev(c)
            if isinstance(e, ast.DictComp):
                self.add(("f", s, ELEM), self.ev(e.key) | self.ev(e.value))
            else:
                self.add(("f", s, ELEM), self.ev(e.elt))
            return {s}
        if isinstance(e, ast.BinOp) and isinstance(e.op, (ast.Add, ast.Mult)):
            left, right = self.ev(e.left), self.ev(e.right)
            if isinstance(e.left, ast.List) or isinstance(e.right, ast.List):
                s = self.new_site(e, "list")
                self.add(("f", s, ELEM), self.elems(left) | self.elems(right))
                return {s}
            return left | right
        if isinstance(e, ast.IfExp):
            self.ev(e.test)
            return self.ev(e.body) | self.ev(e.orelse)
        if isinstance(e, ast.BoolOp):
            out = set()
            for v in e.values:
                out |= self.ev(v)
            return out
        if isinstance(e, ast.NamedExpr):
            v = self.ev(e.value)
            self.add(("v", self.fn, e.target.id), v)
            return v
        if isinstance(e, (ast.Compare, ast.UnaryOp, ast.BinOp, ast.JoinedStr, ast.FormattedValue)):
            for c in ast.iter_child_nodes(e):
                if isinstance(c, ast.expr):
                    self.ev(c)
            return set()
        return set()

    # -- statements

    def assign_to(self, t: ast.expr, vals: set[int]) -> None:
        if isinstance(t, ast.Name):
            self.add(("v", self.fn, t.id), vals)
        elif isinstance(t, ast.Attribute):
            self.store_field(self.ev(t.value), t.attr, vals)
        elif isinstance(t, ast.Subscript):
            self.store_field(self.ev(t.value), ELEM, vals)
        elif isinstance(t, (ast.Tuple, ast.List)):
            for x in t.elts:
                self.assign_to(x, vals)

    def name_site(self, target: ast.expr, value: ast.expr | None) -> None:
        if isinstance(target, ast.Name) and value is not None:
            for n in ast.walk(value):
                self.target_name.setdefault(id(n), target.id)
                break

    def stmt(self, s: ast.stmt) -> None:
        if isinstance(s, ast.Assign):
            for t in s.targets:
                self.name_site(t, s.value)
            v = self.ev(s.value)
            for t in s.targets:
                self.assign_to(t, v)
        elif isinstance(s, ast.AnnAssign):
            self.name_site(s.target, s.value)
            if s.value is not None:
                if isinstance(s.target, ast.Name) and s.target.id.startswith("_tp_a"):
                    self.holds.setdefault(self.fn, {})[s.target.id] = s.value
                self.assign_to(s.target, self.ev(s.value))
        elif isinstance(s, ast.AugAssign):
            v = self.ev(s.value)
            cur = self.ev(s.target)
            self.store_field(cur, ELEM, self.elems(v) | v)
            if isinstance(s.target, ast.Name) and v:
                self.assign_to(s.target, v)
        elif isinstance(s, ast.Return):
            self.add(("r", self.fn), self.ev(s.value))
        elif isinstance(s, ast.Expr):
            self.ev(s.value)
        elif isinstance(s, ast.For):
            it = self.ev(s.iter)
            self.assign_to(s.target, self.elems(it) | (it if isinstance(s.iter, ast.Call) else set()))
            for b in s.body + s.orelse:
                self.stmt(b)
        elif isinstance(s, (ast.While, ast.If)):
            self.ev(s.test)
            for b in s.body + s.orelse:
                self.stmt(b)
        elif isinstance(s, ast.Try):
            for b in s.body + s.orelse + s.finalbody:
                self.stmt(b)
            for h in s.handlers:
                for b in h.body:
                    self.stmt(b)
        elif isinstance(s, ast.Raise):
            self.ev(s.exc)
        elif isinstance(s, ast.With):
            for b in s.body:
                self.stmt(b)

    def solve(self) -> None:
        bodies: list[tuple[str, list[ast.stmt]]] = [(n, f.body) for n, f in self.fns.items()]
        for cn, c in self.classes.items():
            for m in c.body:
                if isinstance(m, ast.FunctionDef):
                    bodies.append((f"{cn}.{m.name}", m.body))
        for _ in range(60):
            self.changed = False
            for site in list(self.sites):               # the runtime calls a carrier's `run` (no call is written)
                if site.kind == "inst" and (site.cls or "").startswith(ARGS):
                    self.add(("v", f"{site.cls}.run", "self"), {site.id})
            for name, body in bodies:
                self.fn = name
                for s in body:
                    self.stmt(s)
            if not self.changed:
                break

    # -- the roots

    def fresh(self, e: ast.expr, fn: str) -> tuple[ast.expr, list[ast.expr]] | None:
        """(the allocation, the expressions that fill it) when `e` (or the hidden name holding it) is a fresh allocation."""
        if isinstance(e, ast.Name):
            held = self.holds.get(fn, {}).get(e.id)
            if held is None:
                return None
            return self.fresh(held, fn)
        if isinstance(e, (ast.List, ast.Set)):
            return e, list(e.elts)
        if isinstance(e, ast.Dict):
            return e, [x for x in (*e.keys, *e.values) if x is not None]
        if isinstance(e, (ast.ListComp, ast.SetComp)):
            return e, [e.elt]
        if isinstance(e, ast.DictComp):
            return e, [e.key, e.value]
        if isinstance(e, ast.BinOp) and isinstance(e.op, (ast.Add, ast.Mult)) and (isinstance(e.left, ast.List)
                                                                                    or isinstance(e.right, ast.List)):
            parts: list[ast.expr] = []
            for side in (e.left, e.right):
                if isinstance(side, ast.List):
                    parts += side.elts
                else:
                    parts.append(side)
            return e, parts
        if isinstance(e, ast.Call) and isinstance(e.func, ast.Name) and e.func.id in self.classes \
                and not e.func.id.startswith("_tp_"):
            return e, list(e.args)
        return None

    def roots(self) -> Result:
        res = Result(sites=self.sites, threads=bool(self.info))
        shared = res.shared
        for s in self.sites:
            if s.kind in ("Lock", "Thread", "Event", "Queue", "Sync"):
                shared[s.id] = f"R3: a {s.kind} is shared by every thread that holds it ({_where(s)})"
        for site, call, fn in self.carriers:
            info = self.info.get(site.cls or "")
            tgt = getattr(info, "target", "?")
            line = getattr(info, "line", site.line)
            slots = getattr(info, "slots", {})
            fields = self.classes[site.cls].body if site.cls in self.classes else []
            names = [st.target.id for st in fields if isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name)]
            self.fn = fn
            for i, arg in enumerate(call.args):
                vals = self.ev(arg)
                if not vals:
                    continue
                if i in slots:
                    why = f"R2: the module slot `{slots[i]}` is read by the thread target `{tgt}` and by the main program " \
                          f"(it travels to the thread as argument {i}; Thread at line {line})"
                else:
                    why = f"R1: argument {i} of Thread(target={tgt}) at line {line}"
                fr = self.fresh(arg, fn)
                if fr is not None and i not in slots:
                    top, parts = fr
                    if not any(self.ev(p) for p in parts):
                        own = self.own(top)
                        if own is not None:
                            res.transfers[own] = f"a fresh argument {i} of Thread(target={tgt}) at line {line}, held only by the thread"
                            continue
                for v in vals:
                    shared.setdefault(v, why)
        changed = True
        while changed:
            changed = False
            for key, vals in list(self.pts.items()):
                if key[0] == "f" and key[1] in shared:
                    for v in vals:
                        if v not in shared:
                            holder = self.sites[key[1]]
                            part = "its elements" if key[2] == ELEM else f"its field `{key[2]}`"
                            shared[v] = f"R4: stored in {part} of the shared {holder.desc()} ({_where(holder)})"
                            changed = True
        for key, vals in self.pts.items():
            if key[0] == "v":
                res.var_pts[(key[1], key[2])] = frozenset(vals)
        if MUTANT_NOTHING_SHARED:
            shared.clear()
        return res


def _where(s: Site) -> str:
    return f"{'main' if s.fn == MAIN_FN else s.fn}:{s.line}"


def shared_classes(res: Result) -> frozenset[str]:
    """The user classes with at least one shared instance site: their sites are heap-rc and their fields guarded."""
    return frozenset(s.cls for s in res.sites if (s.kind == "inst" or s.kind == "Queue") and s.id in res.shared and s.cls
                     and (not s.cls.startswith("_tp_") or s.kind == "Queue"))


def _is_queue(cls: str) -> bool:
    """Tier T1d: a generated queue class (`_tp_Queue_int`, `_tp_PriorityQueue_float`, ...)."""
    return any(cls.startswith(f"_tp_{f}_") for f in QUEUE_FAMILIES)


def analyze(tree: ast.Module, threads: dict[str, object] | None) -> Result:
    """The escape result of the desugared module `tree`; `threads` maps the generated names to the `aotthreads.Site`s (a
    program with none is not analysed: the result says "no threads" and nothing is shared)."""
    if not threads:
        return Result()
    info = {s.carrier: s for s in threads.values()}                                    # type: ignore[attr-defined]
    a = _Analysis(tree, info)
    a.solve()
    return a.roots()
