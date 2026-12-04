"""TypedPython AOT, tier T step 1a (PR-T1a, #443): `threading.Thread` and `threading.Lock` without shared mutable data
(docs/design/typedpython-aot.md 4.4.1 "T1a as built"; agent proposal, not owner-confirmed).

The AST is rewritten before every other pass (the way `aotexc.desugar` rewrites user exception classes), so the existing
class, call, field and list machinery of each pass handles a thread:

  * `Lock` is the compiled class `_tp_Lock` (no fields; its methods are written by the emitter, `native` "lock") and
    `Thread` the compiled class `_tp_Thread` (`native` "thread"), so a `list[threading.Thread]` is an ordinary list of
    instances and a handle is a local, a parameter or an element like any object;
  * `threading.Thread(target=f, args=(a, b), name="w", daemon=True)` becomes `_tp_spawn_k(_tp_Args_k(a, b))`: the carrier
    class `_tp_Args_k` holds the arguments as ordinary typed fields (the types are `f`'s parameter annotations) and its
    method `run` calls `f` and discards the result, so the types, the reference counts and the exceptions of the
    call are the compiler's own; `_tp_bind_k` (a native function) hands the carrier to the runtime (`tp_aot_thread.h`).

A program without `import threading` is not touched. Everything else T1a refuses is reported here as a finding
(`aot/thread-api`, `aot/thread-args`, `aot/thread-share`, `aot/library-thread`, `aot/thread-platform`).
"""
from __future__ import annotations

import ast
import copy
from dataclasses import dataclass

LOCK = "_tp_Lock"
THREAD = "_tp_Thread"
ARGS = "_tp_Args_"
BIND = "_tp_bind_"
SPAWN = "_tp_spawn_"

Finding = tuple[int, str, str, str]            # (line, rule, name, message)

_SCALARS = frozenset({"int", "float", "bool", "str", "str | None", "Optional[str]", LOCK})
# attributes of a Thread the first step does not provide; refused unless a class of the program defines the name itself
_THREAD_ONLY = frozenset({"is_alive", "ident", "native_id", "daemon", "name", "isDaemon", "setDaemon", "getName", "setName",
                          "run"})
_PRELUDE = f'''
class {LOCK}:
    def __init__(self) -> None:
        pass

    def acquire(self) -> bool:
        return True

    def try_acquire(self) -> bool:
        return True

    def release(self) -> None:
        pass

    def locked(self) -> bool:
        return True


class {THREAD}:
    def start(self) -> None:
        pass

    def join(self) -> None:
        pass
'''


@dataclass
class Site:
    """One `Thread(...)` construction: the index k of its generated names, its line, the target's name, the explicit name
    (None: counted `Thread-N (target)`), the daemon flag and the line of each argument."""

    index: int
    line: int
    target: str
    name: str | None
    daemon: bool

    @property
    def bind(self) -> str:
        return f"{BIND}{self.index}"

    @property
    def carrier(self) -> str:
        return f"{ARGS}{self.index}"


@dataclass
class Result:
    findings: list[Finding]
    sites: list[Site]
    used: bool = False                  # the program imports `threading` (a native class exists)


def _at(node: ast.AST, line: int) -> ast.AST:
    for n in ast.walk(node):
        if hasattr(n, "lineno"):
            n.lineno = n.end_lineno = line               # type: ignore[attr-defined]
            n.col_offset = 0                              # type: ignore[attr-defined]
            n.end_col_offset = 1                          # type: ignore[attr-defined]
    return node


def _parse(text: str, line: int) -> list[ast.stmt]:
    body = ast.parse(text).body
    for s in body:
        _at(s, line)
    return body


class _Names(ast.NodeTransformer):
    """Phase 1: every use of `threading.Lock` / `threading.Thread` (and the names imported from it) that is not the callee
    of a call becomes the name of the generated class; any other attribute of `threading` is refused."""

    def __init__(self, d: "_Desugar") -> None:
        self.d = d

    def visit_Attribute(self, node: ast.Attribute) -> ast.AST:
        d = self.d
        if isinstance(node.value, ast.Name) and node.value.id in d.mods:
            if node.attr in ("Lock", "Thread"):
                return ast.copy_location(ast.Name(id=LOCK if node.attr == "Lock" else THREAD, ctx=ast.Load()), node)
            d.refuse(node, "aot/thread-api", f"threading.{node.attr}",
                     f"`threading.{node.attr}` is outside the first threads step (`Thread` and `Lock` only; "
                     "`RLock`, `Condition`, `Semaphore`, `Timer`, `local`, `current_thread`, `get_ident`, `excepthook`, "
                     "`enumerate` and the rest are not provided)")
            return node
        node = self.generic_visit(node)                 # type: ignore[assignment]
        if isinstance(node, ast.Attribute) and node.attr in _THREAD_ONLY and node.attr not in d.user_members:
            d.refuse(node, "aot/thread-api", f".{node.attr}",
                     f"`.{node.attr}` of a Thread is outside the first threads step (`start()` and `join()` only: no "
                     "`name`, `daemon`, `ident`, `native_id`, `is_alive()`, `run()` and no `daemon` or `name` store)")
        return node

    def visit_Name(self, node: ast.Name) -> ast.AST:
        which = self.d.names.get(node.id)
        if which is not None and isinstance(node.ctx, ast.Load):
            return ast.copy_location(ast.Name(id=LOCK if which == "Lock" else THREAD, ctx=ast.Load()), node)
        return node

    def visit_Call(self, node: ast.Call) -> ast.AST:
        if self.d.callee(node.func) is not None:       # the callee is rewritten by phase 2; its arguments now
            node.args = [self.visit(a) for a in node.args]
            node.keywords = [self.visit(k) for k in node.keywords]
            return node
        return self.generic_visit(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> ast.AST:
        for b in node.bases:
            if self.d.callee(b) is not None or (isinstance(b, ast.Attribute) and isinstance(b.value, ast.Name)
                                                and b.value.id in self.d.mods):
                self.d.refuse(node, "aot/thread-api", node.name,
                              f"class `{node.name}` derives from `threading.Thread` (a subclass of Thread, with its own "
                              "`run`, is outside the first threads step)")
                node.bases = [x for x in node.bases if x is not b]
        return self.generic_visit(node)


class _Sites(ast.NodeTransformer):
    """Phase 2: the calls. `threading.Lock()`, `threading.Thread(...)`, `acquire(False)`, `join(timeout)`."""

    def __init__(self, d: "_Desugar") -> None:
        self.d = d
        self.hidden = 0
        self.pre: list[ast.stmt] = []                   # statements to run before the one being visited

    def visit(self, node: ast.AST):
        if not isinstance(node, ast.stmt):
            return super().visit(node)
        saved, self.pre = self.pre, []
        try:
            got = super().visit(node)
            if self.pre:
                got = [*self.pre, *(got if isinstance(got, list) else [got])]
            return got
        finally:
            self.pre = saved

    def visit_Expr(self, node: ast.Expr):
        """`threading.Thread(...).start()` as a statement: the handle is held in a hidden local first (a method is called on
        a name or a field, not on the result of a call)."""
        node = self.generic_visit(node)                 # type: ignore[assignment]
        v = node.value                                  # type: ignore[attr-defined]
        if isinstance(v, ast.Call) and isinstance(v.func, ast.Attribute) and isinstance(v.func.value, ast.Call) \
                and isinstance(v.func.value.func, ast.Name) and v.func.value.func.id.startswith(SPAWN):
            self.hidden += 1
            h = f"_tp_h{self.hidden}"
            like = node
            hold = ast.copy_location(ast.AnnAssign(target=ast.Name(id=h, ctx=ast.Store()),
                                                   annotation=ast.Name(id=THREAD, ctx=ast.Load()), value=v.func.value,
                                                   simple=1), like)
            call = ast.copy_location(ast.Expr(value=ast.Call(func=ast.Attribute(value=ast.Name(id=h, ctx=ast.Load()),
                                                                                 attr=v.func.attr, ctx=ast.Load()),
                                                             args=v.args, keywords=v.keywords)), like)
            return [_at_loc(hold, like), _at_loc(call, like)]
        return node

    def visit_Assign(self, node: ast.Assign) -> ast.AST:
        """`t = threading.Thread(...)` / `lock = threading.Lock()`: the local's class is written out (the type checker
        spells it `Thread` / `lock`, not the generated class)."""
        kind = self.d.callee(node.value.func) if isinstance(node.value, ast.Call) else None
        node = self.generic_visit(node)                 # type: ignore[assignment]
        if kind is not None and isinstance(node, ast.Assign) and len(node.targets) == 1 \
                and isinstance(node.targets[0], ast.Name) and isinstance(node.value, ast.Call) \
                and isinstance(node.value.func, ast.Name) and node.value.func.id.startswith("_tp_"):
            ann = ast.Name(id=LOCK if kind == "Lock" else THREAD, ctx=ast.Load())
            return ast.copy_location(ast.AnnAssign(target=node.targets[0], annotation=_at_loc(ann, node), value=node.value,
                                                   simple=1), node)
        return node

    def visit_Call(self, node: ast.Call) -> ast.AST:
        d = self.d
        kind = d.callee(node.func)
        if kind == "Lock":
            node = self.generic_visit(node)             # type: ignore[assignment]
            if node.args or node.keywords:              # type: ignore[attr-defined]
                d.refuse(node, "aot/thread-api", "Lock", "`Lock()` takes no argument")
            return ast.copy_location(ast.Call(func=ast.Name(id=LOCK, ctx=ast.Load()), args=[], keywords=[]), node)
        if kind == "Thread":
            node = self.generic_visit(node)             # type: ignore[assignment]
            d.pre = self.pre
            return d.thread_site(node)                  # type: ignore[arg-type]
        node = self.generic_visit(node)                 # type: ignore[assignment]
        f = node.func                                   # type: ignore[attr-defined]
        if isinstance(f, ast.Attribute):
            args, kws = node.args, node.keywords        # type: ignore[attr-defined]
            if f.attr == "acquire" and (args or kws):
                if "acquire" in d.user_members:
                    d.refuse(node, "aot/thread-api", "acquire",
                             "a class of this program defines `acquire`, so `acquire(<argument>)` cannot be told from "
                             "`Lock.acquire(False)`; use `lock.acquire()` or rename the method")
                    return node
                flag = None
                if len(args) == 1 and not kws and isinstance(args[0], ast.Constant) and isinstance(args[0].value, bool):
                    flag = args[0].value
                elif not args and len(kws) == 1 and kws[0].arg == "blocking" and isinstance(kws[0].value, ast.Constant) \
                        and isinstance(kws[0].value.value, bool):
                    flag = kws[0].value.value
                if flag is None:
                    d.refuse(node, "aot/thread-api", "acquire",
                             "`Lock.acquire` takes no argument, `False` or `True` (`blocking=` too); `timeout=` is outside "
                             "the first threads step")
                    return node
                node.args, node.keywords = [], []       # type: ignore[attr-defined]
                if not flag:
                    f.attr = "try_acquire"
            elif f.attr == "join" and "join" not in d.user_members and (
                    any(k.arg == "timeout" for k in kws)
                    or any(isinstance(a, ast.Constant) and (a.value is None or isinstance(a.value, (int, float)))
                           for a in args)):          # (`"x".join(items)` is the str method)
                d.refuse(node, "aot/thread-api", "join", "`Thread.join(timeout)` is outside the first threads step "
                         "(`join()` waits for the thread)")
        return node


class _Desugar:
    def __init__(self, tree: ast.Module) -> None:
        self.tree = tree
        self.found: list[Finding] = []
        self.mods: set[str] = set()                      # names bound to the module `threading`
        self.names: dict[str, str] = {}                  # local name -> "Thread" | "Lock" (from threading import ...)
        self.sites: list[Site] = []
        self.hidden_names = 0
        self.fns = {s.name: s for s in tree.body if isinstance(s, ast.FunctionDef)}
        self.classes = {s.name for s in tree.body if isinstance(s, ast.ClassDef)}
        self.user_members: set[str] = set()              # attributes some class of the program defines
        for c in tree.body:
            if isinstance(c, ast.ClassDef):
                for st in c.body:
                    if isinstance(st, ast.FunctionDef):
                        self.user_members.add(st.name)
                    elif isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name):
                        self.user_members.add(st.target.id)
                    for n in ast.walk(st):
                        if isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Store):
                            self.user_members.add(n.attr)
        self.defs: list[ast.stmt] = []
        self.pre: list[ast.stmt] = []

    def refuse(self, node: ast.AST | int, rule: str, name: str, message: str) -> None:
        line = node if isinstance(node, int) else getattr(node, "lineno", 1)
        self.found.append((line, rule, name, message))

    def callee(self, f: ast.expr) -> str | None:
        if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id in self.mods \
                and f.attr in ("Lock", "Thread"):
            return f.attr
        if isinstance(f, ast.Name) and f.id in self.names:
            return self.names[f.id]
        return None

    # -- imports

    def imports(self) -> int | None:
        """Take the `threading` imports out of the module. Returns the line of the first one (None: there is none)."""
        first = None
        body: list[ast.stmt] = []
        for s in self.tree.body:
            if isinstance(s, ast.Import) and any(a.name == "threading" for a in s.names):
                first = first or s.lineno
                for a in s.names:
                    if a.name == "threading":
                        self.mods.add(a.asname or "threading")
                rest = [a for a in s.names if a.name != "threading"]
                if rest:
                    s.names = rest
                    body.append(s)
            elif isinstance(s, ast.ImportFrom) and s.level == 0 and s.module == "threading":
                first = first or s.lineno
                for a in s.names:
                    if a.name in ("Thread", "Lock"):
                        self.names[a.asname or a.name] = a.name
                    else:
                        self.refuse(s, "aot/thread-api", f"threading.{a.name}",
                                    f"`threading.{a.name}` is outside the first threads step (`Thread` and `Lock` only)")
            else:
                body.append(s)
        self.tree.body = body
        return first

    # -- a Thread(...) construction

    def fresh(self, e: ast.expr) -> bool:
        """Is `e` a new allocation whose only reference is the thread's (R1's transfer)?"""
        if isinstance(e, (ast.List, ast.ListComp, ast.Dict, ast.DictComp, ast.Set, ast.SetComp)):
            return True
        if isinstance(e, ast.BinOp) and isinstance(e.op, (ast.Mult, ast.Add)):
            return isinstance(e.left, ast.List) or isinstance(e.right, ast.List)
        if isinstance(e, ast.Call) and isinstance(e.func, ast.Name) and e.func.id in self.classes \
                and not e.func.id.startswith("_tp_"):
            return True
        return False

    def thread_site(self, node: ast.Call) -> ast.AST:
        line = node.lineno
        kw = {k.arg: k.value for k in node.keywords if k.arg is not None}
        bad = False
        if node.args:
            self.refuse(node, "aot/thread-args", "Thread", "`Thread(...)` takes keyword arguments only here "
                        "(`target=`, `args=`, `name=`, `daemon=`)")
            bad = True
        for k in node.keywords:
            if k.arg is None or k.arg not in ("target", "args", "name", "daemon"):
                self.refuse(node, "aot/thread-api", f"Thread({k.arg or '**'}=)", f"`Thread({k.arg or '**'}=...)` is outside "
                            "the first threads step (`target=`, `args=`, `name=` and `daemon=` only; no `kwargs=`, `group=`)")
                bad = True
        target = kw.get("target")
        if not isinstance(target, ast.Name) or target.id not in self.fns:
            self.refuse(node, "aot/thread-args", "target", "`target=` is the name of a module-level function of the "
                        "program (not a lambda, a method, a local function or a class)")
            return node
        f = self.fns[target.id]
        fa = f.args
        if fa.vararg or fa.kwarg or fa.kwonlyargs or fa.posonlyargs or fa.defaults:
            self.refuse(node, "aot/thread-args", target.id, f"`{target.id}` takes a `*args`, `**kwargs`, a default or a "
                        "keyword-only parameter: a thread target takes plain positional parameters")
            return node
        argv = kw.get("args")
        if argv is None:
            elts: list[ast.expr] = []
        elif isinstance(argv, ast.Tuple) and not any(isinstance(e, ast.Starred) for e in argv.elts):
            elts = list(argv.elts)
        else:
            self.refuse(node, "aot/thread-args", "args", "`args=` is a tuple display `(a, b)`")
            return node
        if len(elts) != len(fa.args):
            self.refuse(node, "aot/thread-args", target.id,
                        f"`Thread(target={target.id}, args=...)` passes {len(elts)} argument(s) and `{target.id}` takes "
                        f"{len(fa.args)} (CPython would raise TypeError in the new thread)")
            return node
        name = None
        if "name" in kw:
            v = kw["name"]
            if isinstance(v, ast.Constant) and isinstance(v.value, str):
                name = v.value
            else:
                self.refuse(node, "aot/thread-args", "name", "`name=` is a str constant")
                bad = True
        daemon = False
        if "daemon" in kw:
            v = kw["daemon"]
            if isinstance(v, ast.Constant) and isinstance(v.value, bool):
                daemon = v.value
            else:
                self.refuse(node, "aot/thread-args", "daemon", "`daemon=` is the constant True or False")
                bad = True
        anns: list[ast.expr] = []
        for i, (p, e) in enumerate(zip(fa.args, elts)):
            if p.annotation is None:
                self.refuse(node, "aot/thread-args", target.id, f"the parameter `{p.arg}` of `{target.id}` has no type annotation")
                return node
            ann = copy.deepcopy(p.annotation)
            text = ast.unparse(ann)
            if text not in _SCALARS and not self.fresh(e):
                self.refuse(e, "aot/thread-share", p.arg,
                            f"argument {i} of `Thread(target={target.id})` (`{p.arg}: {text}`) is not an int, float, bool, "
                            "str, a Lock or a fresh allocation made in the call: a thread of this step shares no mutable "
                            "object with its creator")
                bad = True
            anns.append(ann)
        if bad:
            return node
        k = len(self.sites)
        site = Site(k, line, target.id, name, daemon)
        self.sites.append(site)
        if any(ast.unparse(a) not in _SCALARS for a in anns):
            # a list or an instance argument is held in a name first (the AOT mode creates a list only into a name)
            held: list[ast.expr] = []
            for a, e in zip(anns, elts):
                self.hidden_names += 1
                h = f"_tp_a{self.hidden_names}"
                self.pre.append(_at_loc(ast.AnnAssign(target=ast.Name(id=h, ctx=ast.Store()), annotation=copy.deepcopy(a),
                                                      value=e, simple=1), node))
                held.append(ast.Name(id=h, ctx=ast.Load()))
            elts = held
        fields = "".join(f"    a{i}: {ast.unparse(a)}\n" for i, a in enumerate(anns))
        params = "".join(f", a{i}: {ast.unparse(a)}" for i, a in enumerate(anns))
        stores = "".join(f"        self.a{i} = a{i}\n" for i in range(len(anns))) or "        pass\n"
        binds = "".join(f"        p{i}: {ast.unparse(a)} = self.a{i}\n" for i, a in enumerate(anns)
                        if ast.unparse(a) not in _SCALARS)
        call = ", ".join(f"self.a{i}" if ast.unparse(a) in _SCALARS else f"p{i}" for i, a in enumerate(anns))
        text = (f"class {site.carrier}:\n{fields}    def __init__(self{params}) -> None:\n{stores}"
                f"    def run(self) -> None:\n{binds}        {target.id}({call})\n"
                f"def {site.bind}(t: {THREAD}, c: {site.carrier}) -> None:\n    pass\n"
                f"def {SPAWN}{k}(c: {site.carrier}) -> {THREAD}:\n    t = {THREAD}()\n    {site.bind}(t, c)\n    return t\n")
        new = _parse(text, line)
        new[0].tp_native = "args"                         # type: ignore[attr-defined]
        self.defs += new
        carrier = ast.Call(func=ast.Name(id=site.carrier, ctx=ast.Load()), args=elts, keywords=[])
        spawn = ast.Call(func=ast.Name(id=f"{SPAWN}{k}", ctx=ast.Load()), args=[carrier], keywords=[])
        return ast.fix_missing_locations(_at_loc(spawn, node))

    # -- the whole module

    def run(self, library: bool, target: str | None) -> int | None:
        first = self.imports()
        if first is None:
            return None
        if library:
            self.refuse(first, "aot/library-thread", "threading",
                        "`threading` is not allowed in a library build (`aot-lib`): the host owns the threads")
            return first
        if target is not None and target.startswith("wasm"):
            self.refuse(first, "aot/thread-platform", "threading",
                        f"`threading` is not available for the target `{target}` (no thread primitive)")
            return first
        self.tree.body = _Names(self).visit(self.tree) .body                          # type: ignore[attr-defined]
        self.tree.body = _Sites(self).visit(self.tree).body                           # type: ignore[attr-defined]
        return first


def _at_loc(new: ast.AST, like: ast.AST) -> ast.AST:
    for n in ast.walk(new):
        ast.copy_location(n, like)
    return new


def desugar(tree: ast.Module, *, library: bool = False, target: str | None = None) -> Result:
    """Rewrite `tree` in place (see the module docstring). A module that does not import `threading` is left untouched."""
    d = _Desugar(tree)
    first = d.run(library, target)
    if first is None:
        return Result([], [])
    if library or (target is not None and target.startswith("wasm")):
        return Result(d.found, [], True)
    prelude = _parse(_PRELUDE, first)
    prelude[0].tp_native = "lock"                          # type: ignore[attr-defined]
    prelude[1].tp_native = "thread"                        # type: ignore[attr-defined]
    at = len(tree.body)
    for i, s in enumerate(tree.body):
        if isinstance(s, ast.If) and isinstance(s.test, ast.Compare) and isinstance(s.test.left, ast.Name) \
                and s.test.left.id == "__name__":
            at = i
            break
    tree.body[at:at] = prelude + d.defs
    ast.fix_missing_locations(tree)
    return Result(d.found, d.sites, True)
