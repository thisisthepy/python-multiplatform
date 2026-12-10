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
from dataclasses import dataclass, field

LOCK = "_tp_Lock"
THREAD = "_tp_Thread"
EVENT = "_tp_Event"                    # tier T1c: threading.Event
_CLASS = {"Lock": LOCK, "Thread": THREAD, "Event": EVENT}
ARGS = "_tp_Args_"
BIND = "_tp_bind_"
SPAWN = "_tp_spawn_"

Finding = tuple[int, str, str, str]            # (line, rule, name, message)

_SCALARS = frozenset({"int", "float", "bool", "str", "str | None", "Optional[str]", LOCK, EVENT})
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
# tier T1c: added only to a program that names `Event` (every other program keeps the C it had)
_PRELUDE_EVENT = f'''
class {EVENT}:
    def __init__(self) -> None:
        pass

    def set(self) -> None:
        pass

    def clear(self) -> None:
        pass

    def is_set(self) -> bool:
        return True

    def wait(self) -> bool:
        return True
'''


# tier T1d: the timed forms, added to their class only in a program that uses them (every other program keeps its C)
_TIMED = {
    "acquire": (LOCK, "    def _tp_acquire_t(self, blocking: bool, timeout: float) -> bool:\n        return True\n"),
    "join": (THREAD, "    def _tp_join_t(self, timeout: float) -> None:\n        pass\n"),
    "wait": (EVENT, "    def _tp_wait_t(self, timeout: float) -> bool:\n        return True\n"),
}


def _prelude(d: "_Desugar") -> str:
    text = _PRELUDE + (_PRELUDE_EVENT if d.event_used else "")
    for what in sorted(d.timed):
        cls, method = _TIMED[what]
        if cls == EVENT and not d.event_used:
            continue
        head = f"class {cls}:\n"
        at = text.index(head) + len(head)
        text = text[:at] + method + "\n" + text[at:]
    return text


@dataclass
class Site:
    """One `Thread(...)` construction: the index k of its generated names, its line, the target's name, the explicit name
    (None: counted `Thread-N (target)`), the daemon flag and the line of each argument."""

    index: int
    line: int
    target: str
    name: str | None
    daemon: bool
    slots: dict[int, str] = field(default_factory=dict)     # T1b: argument index -> the module slot passed implicitly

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
            if node.attr in _CLASS:
                d.event_used |= node.attr == "Event"
                return ast.copy_location(ast.Name(id=_CLASS[node.attr], ctx=ast.Load()), node)
            d.refuse(node, "aot/thread-api", f"threading.{node.attr}",
                     f"`threading.{node.attr}` is outside the threads tier (`Thread`, `Lock` and `Event` only; "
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
            self.d.event_used |= which == "Event"
            return ast.copy_location(ast.Name(id=_CLASS[which], ctx=ast.Load()), node)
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
        self.post: list[ast.stmt] = []                  # ... and after it
        self.scope: dict[str, str] | None = None        # tier T1d: name -> class of the function being visited
        self.cls: str | None = None                     # ... and the class whose method it is

    def visit(self, node: ast.AST):
        if not isinstance(node, ast.stmt):
            return super().visit(node)
        saved, self.pre = self.pre, []
        saved_post, self.post = self.post, []
        try:
            got = super().visit(node)
            if self.pre or self.post:
                got = [*self.pre, *(got if isinstance(got, list) else [got]), *self.post]
            return got
        finally:
            self.pre = saved
            self.post = saved_post

    def visit_With(self, node: ast.With):
        """T1b: `with lock:` is `_l = lock; _l.acquire(); try: body finally: _l.release()` (4.4.1; CPython's `Lock.__enter__`
        returns True and `__exit__` returns None, so nothing is suppressed). `with a, b:` is `with a: with b:`. The hidden
        name is annotated `Lock`, so a context expression of another type is a type error of the front end."""
        node = self.generic_visit(node)                  # type: ignore[assignment]
        body: list[ast.stmt] = list(node.body)           # type: ignore[attr-defined]
        for item in reversed(node.items):                # type: ignore[attr-defined]
            self.d.with_count += 1
            h = f"_tp_w{self.d.with_count}"
            like = node

            def name(ctx: ast.expr_context) -> ast.Name:
                return ast.Name(id=h, ctx=ctx)

            def method(attr: str) -> ast.Call:
                return ast.Call(func=ast.Attribute(value=name(ast.Load()), attr=attr, ctx=ast.Load()), args=[], keywords=[])
            hold = ast.AnnAssign(target=name(ast.Store()), annotation=ast.Name(id=LOCK, ctx=ast.Load()),
                                 value=item.context_expr, simple=1)
            if item.optional_vars is not None:
                enter: ast.stmt = ast.Assign(targets=[item.optional_vars], value=method("acquire"))
            else:
                enter = ast.Expr(value=method("acquire"))
            leave = ast.Try(body=body, handlers=[], orelse=[], finalbody=[ast.Expr(value=method("release"))])
            body = [_at_loc(x, like) for x in (hold, enter, leave)]       # type: ignore[misc]
        return body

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
            ann = ast.Name(id=_CLASS[kind], ctx=ast.Load())
            return ast.copy_location(ast.AnnAssign(target=node.targets[0], annotation=_at_loc(ann, node), value=node.value,
                                                   simple=1), node)
        return node

    def visit_Call(self, node: ast.Call) -> ast.AST:
        d = self.d
        kind = d.callee(node.func)
        if kind in ("Lock", "Event"):
            d.event_used |= kind == "Event"
            node = self.generic_visit(node)             # type: ignore[assignment]
            if node.args or node.keywords:              # type: ignore[attr-defined]
                d.refuse(node, "aot/thread-api", kind, f"`{kind}()` takes no argument")
            return ast.copy_location(ast.Call(func=ast.Name(id=_CLASS[kind], ctx=ast.Load()), args=[], keywords=[]), node)
        if kind == "Thread":
            node = self.generic_visit(node)             # type: ignore[assignment]
            d.pre = self.pre
            d.post = self.post
            return d.thread_site(node)                  # type: ignore[arg-type]
        node = self.generic_visit(node)                 # type: ignore[assignment]
        f = node.func                                   # type: ignore[attr-defined]
        if isinstance(f, ast.Attribute):
            args, kws = node.args, node.keywords        # type: ignore[attr-defined]
            recv = self.kind_of(f.value)
            if f.attr == "acquire" and (args or kws) and recv in (LOCK, None):
                return self.acquire(node, f, recv)          # type: ignore[arg-type]
            elif f.attr == "wait" and (args or kws) and (recv == EVENT or (recv is None and "wait" not in d.user_members)):
                got = _params(node, ("timeout",))           # type: ignore[arg-type]
                if got is None:
                    d.refuse(node, "aot/thread-api", "wait", "`Event.wait` takes one argument, `timeout`")
                    return node
                t = got["timeout"]
                if _is_none(t):
                    node.args, node.keywords = [], []   # type: ignore[attr-defined]
                    return node
                d.timed.add("wait")                         # tier T1d: `wait(timeout)` returns the flag
                return _at_loc(ast.Call(func=ast.Attribute(value=f.value, attr="_tp_wait_t", ctx=ast.Load()),
                                        args=[_as_float(t)], keywords=[]), node)
            elif f.attr == "join" and (args or kws) and (recv == THREAD or (recv is None and "join" not in d.user_members and (
                    any(k.arg == "timeout" for k in kws)
                    or any(isinstance(a, ast.Constant) and (a.value is None or isinstance(a.value, (int, float)))
                           for a in args)))):            # (`"x".join(items)` is the str method)
                got = _params(node, ("timeout",))           # type: ignore[arg-type]
                if got is None:
                    d.refuse(node, "aot/thread-api", "join", "`Thread.join` takes one argument, `timeout`")
                    return node
                t = got["timeout"]
                if _is_none(t):
                    node.args, node.keywords = [], []   # type: ignore[attr-defined]
                    return node
                d.timed.add("join")                         # tier T1d: `join(timeout)` returns None, ended or not
                return _at_loc(ast.Call(func=ast.Attribute(value=f.value, attr="_tp_join_t", ctx=ast.Load()),
                                        args=[_as_float(t)], keywords=[]), node)
        return node

    def acquire(self, node: ast.Call, f: ast.Attribute, recv: str | None) -> ast.AST:
        """`Lock.acquire(blocking)`, `acquire(blocking, timeout)` and the keyword forms. A constant `blocking` with no timeout
        is T1a's `acquire()` / `try_acquire()`; anything else is `_tp_acquire_t(blocking, timeout)` (tier T1d), whose C makes
        CPython's checks, with -1 (the default, no timeout) when the timeout is not given."""
        d = self.d
        if recv is None and "acquire" in d.user_members:
            d.refuse(node, "aot/thread-api", "acquire",
                     "a class of this program defines `acquire`, so `acquire(<argument>)` cannot be told from "
                     "`Lock.acquire(False)`; use `lock.acquire()` or rename the method")
            return node
        got = _params(node, ("blocking", "timeout"))
        if got is None:
            d.refuse(node, "aot/thread-api", "acquire", "`Lock.acquire` takes `blocking` and `timeout`, in that order when "
                     "both are given by keyword and are not names or constants")
            return node
        b, t = got.get("blocking"), got.get("timeout")
        if t is None and (b is None or (isinstance(b, ast.Constant) and isinstance(b.value, bool))):
            node.args, node.keywords = [], []
            if b is not None and not b.value:                       # type: ignore[attr-defined]
                f.attr = "try_acquire"
            return node
        if t is not None and _is_none(t):
            d.refuse(node, "aot/thread-api", "acquire", "`Lock.acquire(timeout=None)` is a TypeError in CPython (the timeout "
                     "is a number; -1, the default, waits for ever)")
            return node
        d.timed.add("acquire")
        blocking = b if b is not None else ast.Constant(value=True)
        if not (isinstance(blocking, ast.Constant) and isinstance(blocking.value, bool)):
            blocking = ast.Call(func=ast.Name(id="bool", ctx=ast.Load()), args=[blocking], keywords=[])
        timeout = _as_float(t) if t is not None else ast.Constant(value=-1.0)
        return _at_loc(ast.Call(func=ast.Attribute(value=f.value, attr="_tp_acquire_t", ctx=ast.Load()),
                                args=[blocking, timeout], keywords=[]), node)

    # -- tier T1d: what a receiver is, read off the annotations (the desugar runs before the types are known)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.AST:
        saved = self.scope
        self.scope = self.d.scope_kinds(node.body, node.args.args, self.cls)
        try:
            return self.generic_visit(node)
        finally:
            self.scope = saved

    def visit_ClassDef(self, node: ast.ClassDef) -> ast.AST:
        saved = self.cls
        self.cls = node.name
        try:
            return self.generic_visit(node)
        finally:
            self.cls = saved

    def visit_If(self, node: ast.If) -> ast.AST:
        if self.scope is None and isinstance(node.test, ast.Compare) and isinstance(node.test.left, ast.Name) \
                and node.test.left.id == "__name__":
            self.scope = self.d.scope_kinds(node.body, [], None)
            try:
                return self.generic_visit(node)
            finally:
                self.scope = None
        return self.generic_visit(node)

    def kind_of(self, e: ast.expr) -> str | None:
        """The class of `e` when the annotations say it (a name of this scope, `self.f`, `x.f`), else None."""
        if isinstance(e, ast.Name):
            return (self.scope or {}).get(e.id)
        if isinstance(e, ast.Attribute):
            owner = self.cls if isinstance(e.value, ast.Name) and e.value.id == "self" and self.cls else self.kind_of(e.value)
            if owner is not None:
                return self.d.fields.get(owner, {}).get(e.attr)
        return None


def _params(node: ast.Call, names: tuple[str, ...]) -> dict[str, ast.expr] | None:
    """The arguments of a call by parameter name, or None when they do not fit `names` (too many, unknown or repeated
    keywords, or keywords whose written order differs from the parameter order while one of them may have an effect, which
    a positional call would evaluate in another order)."""
    if len(node.args) > len(names) or any(isinstance(a, ast.Starred) for a in node.args):
        return None
    out = dict(zip(names, node.args))
    order = []
    for k in node.keywords:
        if k.arg is None or k.arg not in names or k.arg in out:
            return None
        out[k.arg] = k.value
        order.append(names.index(k.arg))
    if order != sorted(order) and not all(isinstance(k.value, (ast.Name, ast.Constant)) for k in node.keywords):
        return None
    return out


def _is_none(e: ast.expr) -> bool:
    return isinstance(e, ast.Constant) and e.value is None


def _as_float(e: ast.expr) -> ast.expr:
    """A timeout as the float the runtime takes (an int constant folded, anything else through `float(...)`)."""
    if isinstance(e, ast.Constant) and isinstance(e.value, (int, float)) and not isinstance(e.value, bool):
        return ast.Constant(value=float(e.value))
    return ast.Call(func=ast.Name(id="float", ctx=ast.Load()), args=[e], keywords=[])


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
        self.post: list[ast.stmt] = []
        # PR-D1 with T1: the classes whose instances hold, or may hold, an object with a finalizer
        from typedpython.aotcheck import finalizer_classes          # (aotcheck imports frontend, which imports this module)
        self.finalizers = finalizer_classes(tree.body)
        self.with_count = 0
        self.event_used = False                          # T1c: the program names threading.Event
        self.needs: dict[str, list[str]] = {}            # T1b: function -> the module slots it reads (they are its extra params)
        self.timed: set[str] = set()                     # T1d: "acquire", "wait", "join": the timed forms the program uses
        self.fields: dict[str, dict[str, str]] = {}      # T1d: class -> field -> the class its annotation names

    def refuse(self, node: ast.AST | int, rule: str, name: str, message: str) -> None:
        line = node if isinstance(node, int) else getattr(node, "lineno", 1)
        self.found.append((line, rule, name, message))

    def callee(self, f: ast.expr) -> str | None:
        if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id in self.mods \
                and f.attr in _CLASS:
            return f.attr
        if isinstance(f, ast.Name) and f.id in self.names:
            return self.names[f.id]
        return None

    # -- tier T1d: the class of a name or a field, read off the annotations

    def kind_of_value(self, v: ast.expr | None, known: dict[str, str]) -> str | None:
        if isinstance(v, ast.Call):
            k = self.callee(v.func)
            if k is not None:
                return _CLASS[k]
            if isinstance(v.func, ast.Name) and v.func.id.startswith("_tp_") and v.func.id[:1] == "_":
                return v.func.id
        if isinstance(v, ast.Name):
            return known.get(v.id)
        return None

    def scope_kinds(self, body: list[ast.stmt], params: list[ast.arg], cls: str | None) -> dict[str, str]:
        """name -> the class of the name, for the names of one function (or of the `__main__` block) whose annotation, or
        whose value (a constructor of a threads class, another such name, the loop over a list of them), says it."""
        known: dict[str, str] = {}
        for a in params:
            if a.annotation is not None:
                known[a.arg] = ast.unparse(a.annotation)
        for _ in range(2):                              # (a name bound from a name bound later in the text)
            for n in (x for st in body for x in ast.walk(st)):
                if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
                    known[n.target.id] = ast.unparse(n.annotation)
                elif isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
                    k = self.kind_of_value(n.value, known)
                    if k is not None:
                        known.setdefault(n.targets[0].id, k)
                elif isinstance(n, ast.For) and isinstance(n.target, ast.Name):
                    it = n.iter
                    seq = known.get(it.id) if isinstance(it, ast.Name) else (
                        self.fields.get(cls or "", {}).get(it.attr) if isinstance(it, ast.Attribute)
                        and isinstance(it.value, ast.Name) and it.value.id == "self" else None)
                    if seq is not None and seq.startswith("list[") and seq.endswith("]"):
                        known.setdefault(n.target.id, seq[5:-1])
        return known

    def class_fields(self) -> None:
        for c in self.tree.body:
            if not isinstance(c, ast.ClassDef):
                continue
            got: dict[str, str] = {}
            for st in c.body:
                if isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name):
                    got[st.target.id] = ast.unparse(st.annotation)
            for n in ast.walk(c):
                if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Attribute) \
                        and isinstance(n.target.value, ast.Name) and n.target.value.id == "self":
                    got.setdefault(n.target.attr, ast.unparse(n.annotation))
                elif isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Attribute) \
                        and isinstance(n.targets[0].value, ast.Name) and n.targets[0].value.id == "self":
                    k = self.kind_of_value(n.value, {})
                    if k is not None:
                        got.setdefault(n.targets[0].attr, k)
            self.fields[c.name] = got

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
                    if a.name in _CLASS:
                        self.names[a.asname or a.name] = a.name
                    else:
                        self.refuse(s, "aot/thread-api", f"threading.{a.name}",
                                    f"`threading.{a.name}` is outside the threads tier (`Thread`, `Lock` and `Event` only)")
            else:
                body.append(s)
        self.tree.body = body
        return first

    # -- T1b: single-assignment module slots

    def slot_ann(self, s: ast.stmt) -> tuple[str, ast.expr] | None:
        """(name, annotation) when `s` is a module slot: `X: T = <expr>` of a container or instance type, or `X = Lock()`."""
        if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name) and s.value is not None:
            if isinstance(s.value, ast.Constant) or ast.unparse(s.annotation) in ("int", "float", "bool", "str"):
                return None
            return s.target.id, s.annotation
        if isinstance(s, ast.Assign) and len(s.targets) == 1 and isinstance(s.targets[0], ast.Name) \
                and isinstance(s.value, ast.Call) and self.callee(s.value.func) in ("Lock", "Event"):
            return s.targets[0].id, ast.Name(id=_CLASS[self.callee(s.value.func)], ctx=ast.Load())      # type: ignore[index]
        return None

    def slots(self) -> None:
        """A module-level `name: T = <expression>` of container, instance or Lock type is evaluated once, at the top of the
        entry block, and never rebound. Each function that reads it (directly or through a call, or by starting a thread
        whose target does) takes it as an extra trailing parameter of the same name and every call passes it on, so the
        existing typed machinery (parameters, borrowing, counts) carries it and the escape analysis sees where it goes."""
        tree = self.tree
        slot: dict[str, tuple[ast.stmt, ast.expr]] = {}
        order: list[str] = []
        for s in tree.body:
            got = self.slot_ann(s)
            if got is not None:
                if got[0] in slot or got[0] in self.fns or got[0] in self.classes:
                    self.refuse(s, "aot/global", got[0], f"the module slot `{got[0]}` is assigned twice: a slot is assigned once")
                    continue
                slot[got[0]] = (s, got[1])
                order.append(got[0])
        if not slot:
            return
        direct: dict[str, set[str]] = {}
        calls: dict[str, set[str]] = {}
        for fname, f in self.fns.items():
            params = {a.arg for a in f.args.args}
            stored = {n.id for n in ast.walk(f) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
            for n in ast.walk(f):
                if isinstance(n, ast.Global) and any(x in slot for x in n.names):
                    self.refuse(n, "aot/global", ", ".join(n.names), "a module slot is never rebound (`global` is refused): "
                                "keep a changing value inside the list or the instance it holds")
            direct[fname] = {n.id for n in ast.walk(f) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)
                             and n.id in slot and n.id not in params and n.id not in stored}
            c: set[str] = set()
            for n in ast.walk(f):
                if isinstance(n, ast.Call):
                    if isinstance(n.func, ast.Name) and n.func.id in self.fns:
                        c.add(n.func.id)
                    if self.callee(n.func) == "Thread":
                        for k in n.keywords:
                            if k.arg == "target" and isinstance(k.value, ast.Name) and k.value.id in self.fns:
                                c.add(k.value.id)
            calls[fname] = c
        need = {f: set(d) for f, d in direct.items()}
        changed = True
        while changed:
            changed = False
            for f, cs in calls.items():
                for g in cs:
                    if not need[g] <= need[f]:
                        need[f] |= need[g]
                        changed = True
        for c in tree.body:
            if isinstance(c, ast.ClassDef):
                for n in ast.walk(c):
                    if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and (n.id in slot or (n.id in self.fns and need.get(n.id))):
                        self.refuse(n, "aot/global", n.id, f"`{n.id}` needs a module slot, which only module-level functions "
                                    "can read here (a method cannot take it as a parameter): pass the object in")
        for fname, f in self.fns.items():
            if not need[fname]:
                continue
            if f.args.defaults or f.args.kwonlyargs or f.args.vararg or f.args.kwarg:
                self.refuse(f, "aot/global", fname, f"`{fname}` reads a module slot and takes a default, keyword-only, `*args` or "
                            "`**kwargs` parameter: a slot reader takes plain positional parameters")
                continue
            mine = [n for n in order if n in need[fname]]
            self.needs[fname] = mine
            for n in mine:
                f.args.args.append(ast.arg(arg=n, annotation=copy.deepcopy(slot[n][1])))
        main_if = None
        for s in tree.body:
            if isinstance(s, ast.If) and isinstance(s.test, ast.Compare) and isinstance(s.test.left, ast.Name) \
                    and s.test.left.id == "__name__":
                main_if = s
        scopes: list[list[ast.stmt]] = [f.body for f in self.fns.values()]
        if main_if is not None:
            scopes.append(main_if.body)

        class Pass(ast.NodeTransformer):
            def visit_Call(self_, node: ast.Call) -> ast.AST:          # noqa: N805
                node = self_.generic_visit(node)                       # type: ignore[assignment]
                if isinstance(node.func, ast.Name) and node.func.id in self.needs:       # type: ignore[attr-defined]
                    if node.keywords:                                                   # type: ignore[attr-defined]
                        self.refuse(node, "aot/global", node.func.id, "a call of a module-slot reader passes its arguments "   # type: ignore[attr-defined]
                                    "by position")
                    else:
                        node.args = list(node.args) + [ast.Name(id=n, ctx=ast.Load()) for n in self.needs[node.func.id]]   # type: ignore[attr-defined]
                return node

        for body in scopes:
            for i, st in enumerate(body):
                body[i] = Pass().visit(st)
        moved = [slot[n][0] for n in order]
        tree.body = [s for s in tree.body if not any(s is m for m in moved)]
        if main_if is not None:
            main_if.body[0:0] = moved
        else:
            tree.body.extend(moved)

    def start_sites(self) -> None:
        """`Thread(...)` is started in a function or in the `if __name__ == "__main__":` block, never in a module body that
        runs at import (4.4.1: no thread runs while an import is in progress, and every module slot is assigned first)."""
        for s in self.tree.body:
            if isinstance(s, (ast.FunctionDef, ast.ClassDef, ast.Import, ast.ImportFrom)):
                continue
            if isinstance(s, ast.If) and isinstance(s.test, ast.Compare) and isinstance(s.test.left, ast.Name) \
                    and s.test.left.id == "__name__":
                continue
            for n in ast.walk(s):
                if isinstance(n, ast.Call) and self.callee(n.func) == "Thread":
                    self.refuse(n, "aot/thread-start-site", "Thread", "a thread is created and started in a function or in "
                                "the `if __name__ == \"__main__\":` block, not in a module body that runs at import")
                    break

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
        slots = self.needs.get(target.id, [])           # T1b: the module slots the target reads travel as extra arguments
        if len(elts) != len(fa.args) - len(slots):
            self.refuse(node, "aot/thread-args", target.id,
                        f"`Thread(target={target.id}, args=...)` passes {len(elts)} argument(s) and `{target.id}` takes "
                        f"{len(fa.args) - len(slots)} (CPython would raise TypeError in the new thread)")
            return node
        elts = elts + [ast.Name(id=n, ctx=ast.Load()) for n in slots]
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
            anns.append(copy.deepcopy(p.annotation))
        if bad:
            return node
        k = len(self.sites)
        site = Site(k, line, target.id, name, daemon, {len(elts) - len(slots) + i: n for i, n in enumerate(slots)})
        self.sites.append(site)
        if any(ast.unparse(a) not in _SCALARS for a in anns):
            # a list or an instance argument is held in a name first (the AOT mode creates a list only into a name)
            held: list[ast.expr] = []
            for a, e in zip(anns, elts):
                if isinstance(e, (ast.Name, ast.Constant)):
                    held.append(e)
                    continue
                self.hidden_names += 1
                h = f"_tp_a{self.hidden_names}"
                self.pre.append(_at_loc(ast.AnnAssign(target=ast.Name(id=h, ctx=ast.Store()), annotation=copy.deepcopy(a),
                                                      value=e, simple=1), node))
                held.append(ast.Name(id=h, ctx=ast.Load()))
                from typedpython.aotcheck import annotation_names
                if annotation_names(a) & self.finalizers:
                    # CPython holds the argument only in the Thread's `_args`, which `run` deletes when the target returns,
                    # so the finalizer runs on the thread then; the hidden name must not keep it alive until it goes out of
                    # scope (only for such a class, so the C of every other program is unchanged)
                    self.post.append(_at_loc(ast.Delete(targets=[ast.Name(id=h, ctx=ast.Del())]), node))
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
        self.start_sites()
        self.slots()
        self.tree.body = _Names(self).visit(self.tree) .body                          # type: ignore[attr-defined]
        self.class_fields()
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
    prelude = _parse(_prelude(d), first)
    prelude[0].tp_native = "lock"                          # type: ignore[attr-defined]
    prelude[1].tp_native = "thread"                        # type: ignore[attr-defined]
    if d.event_used:
        prelude[2].tp_native = "event"                     # type: ignore[attr-defined]  (tier T1c)
    at = len(tree.body)
    for i, s in enumerate(tree.body):
        if isinstance(s, ast.If) and isinstance(s.test, ast.Compare) and isinstance(s.test.left, ast.Name) \
                and s.test.left.id == "__name__":
            at = i
            break
    tree.body[at:at] = prelude + d.defs
    ast.fix_missing_locations(tree)
    return Result(d.found, d.sites, True)
