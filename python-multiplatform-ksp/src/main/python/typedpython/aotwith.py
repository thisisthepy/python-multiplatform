"""Tier S3e (#443, docs/design/typedpython-aot.md 4.3.4; agent proposal, not owner-confirmed): `with` on a context manager
class of the program.

`desugar(tree)` runs on the parsed module before the T1b and S3d desugarings (program check, `aot-check`, front end). A
`with` whose context expression is an instance of a compiled class of the program becomes CPython's own lowering of the
statement (PEP 343) in the S3 subset:

    _tp_wm1: C = E
    t = _tp_wm1._tp_cm_enter()
    _tp_wh1: bool = False
    try:
        try:
            BODY
        except BaseException as _tp_wx1:        # generated only here (`tp_with_all`): also SystemExit
            _tp_wh1 = True
            if not _tp_wm1._tp_cm_exit(_tp_exc_cls(_tp_wx1), _tp_exc_text(_tp_wx1)):
                raise
    finally:
        if not _tp_wh1:
            _tp_wm1._tp_cm_exit(0, "")

In a program that defines `__del__`, the statements from `__enter__` on go inside one more `try` whose `finally` is
`del _tp_wm1`: the manager is released right after `__exit__`, where CPython pops it from its value stack.

`__enter__` becomes the plain method `_tp_cm_enter`, `__exit__` becomes `_tp_cm_exit(self, _tp_xk: int, _tp_xs: str)` (the
class id of the exception, 0 for none, and its `str` text; then its repr and class name where some `__exit__` reads them)
with the uses of its three parameters rewritten. A class test in it is the marker `_tp_wcls(k, "C", ...)` /
`_tp_wis(k, "C")`, which `finish(tree)` (after `aotexc.desugar` assigned the ids of the user exception classes) turns into
class id range tests. The class of a context expression is read from the
program text, else from Pyrefly's inference (`_infer`). Every other `with` is left as it is: in a program that imports
`threading` it is T1b's `with lock:`, elsewhere the program check refuses it (`aot/with`)."""
from __future__ import annotations

import ast
import builtins
import copy

from typedpython import aotexc

ENTER, EXIT = "_tp_cm_enter", "_tp_cm_exit"
CLS_MARK, TEXT_MARK = "_tp_exc_cls", "_tp_exc_text"     # in a generated handler: the caught exception's class id / text
RANGE_MARK, IS_MARK = "_tp_wcls", "_tp_wis"             # in `_tp_cm_exit`: class tests, expanded by `finish`
TYPE_CHECK = "_tp_wtype"                                # issubclass(None, C) is CPython's TypeError
REPR_MARK, NAME_MARK = "_tp_exc_repr", "_tp_exc_name"  # in a generated handler: the caught exception's repr / class name
HIDDEN = ("_tp_wm", "_tp_wv")                           # the hidden locals holding a manager or an `__enter__` result
K, S, R, N = "_tp_xk", "_tp_xs", "_tp_xr", "_tp_xn"
PROBE = "_tp_wp"                                        # the probe names of the class inference (`_infer`)

Finding = tuple[int, str, str, str]

_EXIT_USE = ("the parameters of `__exit__` are not values of the AOT mode: only `x is None` / `x is not None`, "
             "`exc_type is C`, `issubclass(exc_type, C)`, `isinstance(exc, C)`, `str(exc)` / `f\"{exc}\"` / "
             "`print(exc)`, `repr(exc)`, `type(exc).__name__` and, where an exception is known to be present, "
             "`exc_type.__name__` / `exc_type.__qualname__` are compiled")


def _loc(node: ast.AST, like: ast.AST) -> ast.AST:
    for n in ast.walk(node):
        ast.copy_location(n, like)
        if hasattr(like, "end_lineno"):
            n.end_lineno, n.end_col_offset = like.end_lineno, like.end_col_offset     # type: ignore[attr-defined]
    return node


def _name(i: str, ctx: ast.expr_context | None = None) -> ast.Name:
    return ast.Name(id=i, ctx=ctx or ast.Load())


def _call(f: ast.expr, *args: ast.expr) -> ast.Call:
    return ast.Call(func=f, args=list(args), keywords=[])


def _method(obj: str, m: str, *args: ast.expr) -> ast.Call:
    return _call(ast.Attribute(value=_name(obj), attr=m, ctx=ast.Load()), *args)


def _ann_name(a: ast.expr | None) -> str | None:
    if isinstance(a, ast.Name):
        return a.id
    if isinstance(a, ast.Constant) and isinstance(a.value, str) and a.value.isidentifier():
        return a.value
    return None


class _Desugar:
    def __init__(self, tree: ast.Module) -> None:
        self.tree = tree
        self.found: list[Finding] = []
        self.classes = {s.name: s for s in tree.body if isinstance(s, ast.ClassDef)}
        self.functions = {s.name: s for s in tree.body if isinstance(s, ast.FunctionDef)}
        self.module_names = {n.id for s in tree.body for n in ast.walk(s) if isinstance(n, ast.Name)
                             and isinstance(n.ctx, ast.Store) and not isinstance(s, (ast.FunctionDef, ast.ClassDef))}
        self.module_names |= set(self.classes) | set(self.functions)
        self.module_names |= {a.asname or a.name.split(".")[0] for s in tree.body if isinstance(s, (ast.Import, ast.ImportFrom))
                              for a in s.names}
        self.threaded = any(isinstance(s, (ast.Import, ast.ImportFrom)) and (
            any(a.name.split(".")[0] in ("threading", "queue") for a in s.names) if isinstance(s, ast.Import)
            else (s.module or "").split(".")[0] in ("threading", "queue")) for s in tree.body)
        self.exc_classes = self._exception_classes()
        self.cm = {n for n, c in self.classes.items() if n not in self.exc_classes and any(
            isinstance(m, ast.FunctionDef) and m.name in ("__enter__", "__exit__") for m in c.body)}
        self.exit_ret: dict[str, str] = {}               # class -> "bool" | "None": the return of its `__exit__`
        self.count = 0
        self.need_type_check = False
        # a program with a finalizer: the hidden manager is released right after `__exit__` (`del`), as CPython pops it
        self.drop = any(isinstance(m, ast.FunctionDef) and m.name == "__del__" for c in self.classes.values() for m in c.body)
        self.inferred: dict[int, str] = {}              # id(context expression) -> its class, as Pyrefly infers it
        self.want_repr = self.want_name = False         # some `__exit__` reads `repr(exc)` / the class name

    def refuse(self, node: ast.AST, rule: str, name: str, message: str) -> None:
        self.found.append((getattr(node, "lineno", 1), rule, name, message))

    def _exception_classes(self) -> set[str]:
        out: set[str] = set()
        grew = True
        while grew:
            grew = False
            for n, c in self.classes.items():
                if n in out:
                    continue
                for b in c.bases:
                    if isinstance(b, ast.Name) and (b.id in out or (b.id in aotexc.ID and b.id not in self.module_names)
                                                    or b.id in aotexc.OUTSIDE):
                        out.add(n)
                        grew = True
                        break
        return out

    def exc_class_ok(self, n: str) -> bool:
        """A name an `__exit__` class test may name: a class of the exception table or a user exception class."""
        return n in self.exc_classes or (n in aotexc.ID and n not in self.module_names)

    # -- the class of a context expression, from the program text

    def field_class(self, cls: str, attr: str) -> str | None:
        c = self.classes.get(cls)
        if c is None:
            return None
        for s in c.body:
            if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name) and s.target.id == attr:
                return self.class_name(s.annotation)
        for m in c.body:
            if not isinstance(m, ast.FunctionDef):
                continue
            params = {a.arg: a.annotation for a in (*m.args.posonlyargs, *m.args.args)}
            for n in ast.walk(m):
                if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Attribute) and n.target.attr == attr \
                        and isinstance(n.target.value, ast.Name) and n.target.value.id == "self":
                    return self.class_name(n.annotation)
            for n in ast.walk(m):
                if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Attribute) \
                        and n.targets[0].attr == attr and isinstance(n.targets[0].value, ast.Name) \
                        and n.targets[0].value.id == "self":
                    v = n.value
                    if isinstance(v, ast.Name) and v.id in params:
                        return self.class_name(params[v.id])
                    if isinstance(v, ast.Call) and isinstance(v.func, ast.Name) and v.func.id in self.classes:
                        return v.func.id
        return None

    def class_name(self, a: ast.expr | None) -> str | None:
        n = _ann_name(a)
        return n if n in self.classes else None

    def resolve(self, e: ast.expr, scope: "_Scope", seen: frozenset[str] = frozenset()) -> str | None:
        got = self.resolve_text(e, scope, seen)
        return got if got is not None else self.inferred.get(id(e))

    def resolve_text(self, e: ast.expr, scope: "_Scope", seen: frozenset[str] = frozenset()) -> str | None:
        """The class of `e` from the program text (annotations), or None."""
        if isinstance(e, ast.Call) and isinstance(e.func, ast.Name):
            if e.func.id in self.classes and e.func.id not in scope.bound:
                return e.func.id
            if e.func.id in self.functions and e.func.id not in scope.bound:
                return self.class_name(self.functions[e.func.id].returns)
            return None
        if isinstance(e, ast.Call) and isinstance(e.func, ast.Attribute):
            owner = self.resolve(e.func.value, scope, seen)
            if owner is None:
                return None
            m = next((x for x in self.classes[owner].body if isinstance(x, ast.FunctionDef) and x.name == e.func.attr), None)
            return self.class_name(m.returns) if m is not None else None
        if isinstance(e, ast.Attribute):
            owner = self.resolve(e.value, scope, seen)
            return self.field_class(owner, e.attr) if owner is not None else None
        if isinstance(e, ast.Name):
            n = e.id
            if n in seen:
                return None
            if n in scope.params:
                return scope.params[n]
            if n in scope.annotated:
                return scope.annotated[n]
            values = scope.assigned.get(n)
            if values:
                got = {self.resolve(v, scope, seen | {n}) if v is not None else None for v in values}
                return got.pop() if len(got) == 1 else None
            if n not in scope.bound:
                for s in self.tree.body:
                    if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name) and s.target.id == n:
                        return self.class_name(s.annotation)
        return None

    # -- the methods of a context manager class

    def rewrite_class(self, c: ast.ClassDef) -> None:
        for i, m in enumerate(c.body):
            if not isinstance(m, ast.FunctionDef) or m.name not in ("__enter__", "__exit__"):
                continue
            if m.decorator_list:
                self.refuse(m, "aot/with-exit", f"{c.name}.{m.name}", f"`{m.name}` takes no decorator")
            a = m.args
            if m.name == "__enter__":
                if len(a.posonlyargs) + len(a.args) != 1 or a.vararg or a.kwonlyargs or a.kwarg:
                    self.refuse(m, "aot/with-exit", f"{c.name}.__enter__", "`__enter__` takes only `self` (CPython calls "
                                "it with no argument)")
                m.name = ENTER
                continue
            self.rewrite_exit(c, m)

    def rewrite_exit(self, c: ast.ClassDef, m: ast.FunctionDef) -> None:
        a = m.args
        pos = [*a.posonlyargs, *a.args]
        where = f"{c.name}.__exit__"
        names: list[str] = []
        star: str | None = None
        if len(pos) == 4 and a.vararg is None and not a.kwonlyargs and a.kwarg is None:
            names = [p.arg for p in pos[1:]]
        elif len(pos) == 1 and a.vararg is not None and not a.kwonlyargs and a.kwarg is None:
            star = a.vararg.arg
        else:
            self.refuse(m, "aot/with-exit", where, "`__exit__` takes `self` and three positional parameters (or "
                        "`*args`): CPython calls it with the exception's type, value and traceback")
            return
        r = m.returns
        if isinstance(r, ast.Name) and r.id == "bool":
            self.exit_ret[c.name] = "bool"
        elif isinstance(r, ast.Constant) and r.value is None:
            self.exit_ret[c.name] = "None"
        else:
            self.refuse(m, "aot/with-exit", where, "`__exit__` is annotated `-> bool` or `-> None` (its result is "
                        "tested for truth)")
            return
        rw = _ExitRewrite(self, names, star, where)
        m.body = rw.block(m.body)
        m.name = EXIT
        self_arg = pos[0]
        m.args = ast.arguments(posonlyargs=[], args=[self_arg, _loc(ast.arg(arg=K, annotation=_name("int")), m),
                                                     _loc(ast.arg(arg=S, annotation=_name("str")), m)],
                               vararg=None, kwonlyargs=[], kw_defaults=[], kwarg=None, defaults=[])
        ast.fix_missing_locations(m)

    def exit_params(self) -> None:
        """The repr and the class name of the exception are passed only in a program whose `__exit__` reads them (every
        `_tp_cm_exit` takes the same parameters: a subclass's method is called through the base's)."""
        extra = [x for x, on in ((R, self.want_repr), (N, self.want_name)) if on]
        for name in self.cm:
            for m in self.classes[name].body:
                if isinstance(m, ast.FunctionDef) and m.name == EXIT:
                    m.args.args += [_loc(ast.arg(arg=x, annotation=_name("str")), m) for x in extra]   # type: ignore[misc]

    def exit_args(self, exc: str | None) -> list[ast.expr]:
        """The arguments of a `_tp_cm_exit` call: of the caught exception `exc`, or (None) of no exception."""
        if exc is None:
            out: list[ast.expr] = [ast.Constant(0), ast.Constant("")]
            out += [ast.Constant("None")] if self.want_repr else []
            return out + ([ast.Constant("")] if self.want_name else [])
        out = [_call(_name(CLS_MARK), _name(exc)), _call(_name(TEXT_MARK), _name(exc))]
        out += [_call(_name(REPR_MARK), _name(exc))] if self.want_repr else []
        return out + ([_call(_name(NAME_MARK), _name(exc))] if self.want_name else [])

    # -- the statements

    def with_stmt(self, node: ast.With, scope: "_Scope") -> list[ast.stmt] | None:
        """The desugared statements of a one-item `with`, or None when it is left as it is."""
        item = node.items[0]
        cls = self.resolve(item.context_expr, scope)
        if cls is None or cls in self.exc_classes:
            return None
        self.count += 1
        k = self.count
        hold, hit, exc = f"_tp_wm{k}", f"_tp_wh{k}", f"_tp_wx{k}"
        c = self.classes[cls]
        methods = {m.name: m for m in c.body if isinstance(m, ast.FunctionDef)}
        has_exit = "__exit__" in methods or EXIT in methods
        has_enter = "__enter__" in methods or ENTER in methods
        out: list[ast.stmt] = [ast.AnnAssign(target=_name(hold, ast.Store()), annotation=_name(cls),
                                             value=item.context_expr, simple=1)]
        if not (has_exit and has_enter):
            missed = "__exit__" if not has_exit else "__enter__"
            msg = f"'{cls}' object does not support the context manager protocol (missed {missed} method)"
            if self.drop:                                        # CPython pops the manager as the TypeError propagates
                out.append(ast.Delete(targets=[_name(hold, ast.Del())]))
            out.append(ast.Raise(exc=_call(_name("TypeError"), ast.Constant(msg)), cause=None))
            return [_loc(s, node) for s in out]                  # type: ignore[misc]
        enter = methods.get("__enter__") or methods[ENTER]
        inner_pre: list[ast.stmt] = []
        t = item.optional_vars
        if t is None:
            out.append(ast.Expr(value=_method(hold, ENTER)))
        elif isinstance(t, ast.Name) and enter.returns is not None:
            out.append(ast.AnnAssign(target=t, annotation=copy.deepcopy(enter.returns), value=_method(hold, ENTER), simple=1))
        elif not any(isinstance(x, (ast.Subscript, ast.Starred)) for x in ast.walk(t)):
            # a name, a fixed tuple of names or a field: the store cannot fail (the shapes are checked when the program is
            # built), so it is made at once, as CPython makes it right after `__enter__`
            out.append(ast.Assign(targets=[t], value=_method(hold, ENTER)))
        else:
            if enter.returns is None:
                self.refuse(node, "aot/with-exit", f"{cls}.__enter__", "an `as` target that is not a name needs "
                            "`__enter__` annotated with its result type")
                return None
            v = f"_tp_wv{k}"
            out.append(ast.AnnAssign(target=_name(v, ast.Store()), annotation=copy.deepcopy(enter.returns),
                                     value=_method(hold, ENTER), simple=1))
            store: ast.stmt = ast.Assign(targets=[t], value=_name(v))
            if self.drop and self.class_name(enter.returns) is not None:
                # CPython holds the value on the stack only until the store, which consumes it even when it fails (before
                # `__exit__` runs): the hidden value goes right after the store, on both ways
                store = ast.Try(body=[store], handlers=[], orelse=[], finalbody=[ast.Delete(targets=[_name(v, ast.Del())])])
            inner_pre.append(store)
        out.append(ast.AnnAssign(target=_name(hit, ast.Store()), annotation=_name("bool"), value=ast.Constant(False),
                                 simple=1))
        call = _method(hold, EXIT, *self.exit_args(exc))
        if self.exit_ret.get(cls) == "None":
            hbody: list[ast.stmt] = [ast.Expr(value=call), ast.Raise(exc=None, cause=None)]
        else:
            hbody = [ast.If(test=ast.UnaryOp(op=ast.Not(), operand=call), body=[ast.Raise(exc=None, cause=None)], orelse=[])]
        handler = ast.ExceptHandler(type=_name("BaseException"), name=exc,
                                    body=[ast.Assign(targets=[_name(hit, ast.Store())], value=ast.Constant(True)), *hbody])
        inner = ast.Try(body=[*inner_pre, *node.body], handlers=[handler], orelse=[], finalbody=[])
        fin = ast.If(test=ast.UnaryOp(op=ast.Not(), operand=_name(hit)),
                     body=[ast.Expr(value=_method(hold, EXIT, *self.exit_args(None)))], orelse=[])
        outer = ast.Try(body=[inner], handlers=[], orelse=[], finalbody=[fin])
        if self.drop:
            # CPython holds the manager on the value stack: its last reference goes right after `__exit__` returns (or
            # raises), and also when `__enter__` raises, on every way out; the hidden local is emptied at that point
            entered, out = out[1:], out[:1]
            outer = ast.Try(body=[*entered, outer], handlers=[], orelse=[],
                            finalbody=[ast.Delete(targets=[_name(hold, ast.Del())])])
        for s in out:
            _loc(s, node)
        body_ids = {id(n) for s in node.body for n in ast.walk(s)} | {id(n) for n in ast.walk(item.context_expr)}
        if t is not None:
            body_ids |= {id(n) for n in ast.walk(t)}
        for n in ast.walk(outer):                                # the generated parts take the `with` line
            if id(n) not in body_ids and isinstance(n, (ast.stmt, ast.expr, ast.excepthandler)):
                ast.copy_location(n, node)
                n.end_lineno, n.end_col_offset = node.end_lineno, node.end_col_offset        # type: ignore[attr-defined]
        handler.tp_with_all = True                               # type: ignore[attr-defined]
        return [*out, outer]


class _Scope:
    """What the class resolution reads about one function (or the entry block): parameter and annotated classes, the values
    assigned to each unannotated name, and every name bound in it."""

    def __init__(self, d: _Desugar, body: list[ast.stmt], args: ast.arguments | None, owner: str | None) -> None:
        self.params: dict[str, str | None] = {}
        if args is not None:
            pos = [*args.posonlyargs, *args.args]
            for i, p in enumerate(pos):
                self.params[p.arg] = owner if (i == 0 and owner is not None and p.annotation is None) \
                    else d.class_name(p.annotation)
            for p in (*args.kwonlyargs, *(x for x in (args.vararg, args.kwarg) if x is not None)):
                self.params[p.arg] = None
        self.annotated: dict[str, str | None] = {}
        self.assigned: dict[str, list[ast.expr | None]] = {}
        self.bound: set[str] = set(self.params)
        for s in body:
            for n in _walk_scope(s):
                if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
                    self.annotated.setdefault(n.target.id, d.class_name(n.annotation))
                elif isinstance(n, ast.Assign):
                    for tg in n.targets:
                        if isinstance(tg, ast.Name):
                            self.assigned.setdefault(tg.id, []).append(n.value)
                        else:
                            for x in ast.walk(tg):
                                if isinstance(x, ast.Name):
                                    self.assigned.setdefault(x.id, []).append(None)
                elif isinstance(n, (ast.For, ast.AsyncFor, ast.AugAssign)):
                    for x in ast.walk(n.target):
                        if isinstance(x, ast.Name):
                            self.assigned.setdefault(x.id, []).append(None)
                elif isinstance(n, (ast.With, ast.AsyncWith)):
                    for it in n.items:
                        if it.optional_vars is not None:
                            for x in ast.walk(it.optional_vars):
                                if isinstance(x, ast.Name):
                                    self.assigned.setdefault(x.id, []).append(None)
                elif isinstance(n, ast.NamedExpr):
                    self.assigned.setdefault(n.target.id, []).append(None)
                elif isinstance(n, ast.ExceptHandler) and n.name:
                    self.assigned.setdefault(n.name, []).append(None)
        self.bound |= set(self.annotated) | set(self.assigned)


def _walk_scope(node: ast.AST):
    """`ast.walk` that does not enter a nested function, class or lambda."""
    todo = [node]
    while todo:
        n = todo.pop()
        yield n
        for c in ast.iter_child_nodes(n):
            if not isinstance(c, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                todo.append(c)


class _ExitRewrite(ast.NodeTransformer):
    """The uses of `__exit__`'s parameters, as tests on `_tp_xk` (class id, 0: no exception) and `_tp_xs` (text)."""

    def __init__(self, d: _Desugar, names: list[str], star: str | None, where: str) -> None:
        self.d = d
        self.typ, self.val, self.tb = (names + [None, None, None])[:3] if names else (None, None, None)
        self.params = {n for n in names if n}
        if star:
            self.params.add(star)
        self.where = where
        self.present = False            # an exception is known to be present here (a guard on the parameters holds)

    def bad(self, node: ast.AST, what: str) -> None:
        self.d.refuse(node, "aot/with-exit", self.where, f"{what}: {_EXIT_USE}")

    def is_param(self, e: ast.AST, *which: str | None) -> bool:
        return isinstance(e, ast.Name) and isinstance(e.ctx, ast.Load) and e.id in self.params and (
            not which or e.id in which)

    def k(self, like: ast.AST) -> ast.expr:
        return _loc(_name(K), like)                              # type: ignore[return-value]

    def text(self, like: ast.AST) -> ast.expr:
        return _loc(ast.IfExp(test=ast.Compare(left=_name(K), ops=[ast.Eq()], comparators=[ast.Constant(0)]),
                              body=ast.Constant("None"), orelse=_name(S)), like)    # type: ignore[return-value]

    def repr(self, like: ast.AST) -> ast.expr:
        self.d.want_repr = True                                 # (`"None"` is passed when there is no exception)
        return _loc(_name(R), like)                             # type: ignore[return-value]

    def name(self, like: ast.AST, of_type: bool) -> ast.expr:
        """`type(exc).__name__` (`'NoneType'` with no exception) or `exc_type.__name__` (only where an exception is known to
        be present: for None it is CPython's AttributeError, which the AOT exception table does not have)."""
        self.d.want_name = True
        if of_type:
            return _loc(ast.IfExp(test=ast.Compare(left=_name(K), ops=[ast.Eq()], comparators=[ast.Constant(0)]),
                                  body=ast.Constant("NoneType"), orelse=_name(N)), like)    # type: ignore[return-value]
        if not self.present:
            self.bad(like, f"`{ast.unparse(like)}` where `__exit__` may run with no exception (CPython raises "
                     "AttributeError for None, which is outside the AOT exception table): test `exc_type is not None` "
                     "first")
        return _loc(_name(N), like)                             # type: ignore[return-value]

    # -- where an exception is known to be present

    def implies(self, test: ast.expr) -> bool | None:
        """True when `test` being true means an exception is present, False when it means there is none, else None (read
        before the test is rewritten)."""
        if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
            got = self.implies(test.operand)
            return None if got is None else not got
        if isinstance(test, ast.BoolOp):
            got = [self.implies(v) for v in test.values]
            if isinstance(test.op, ast.And):
                return True if True in got else (False if False in got else None)
            return True if all(g is True for g in got) else (False if all(g is False for g in got) else None)
        if isinstance(test, ast.Compare) and len(test.ops) == 1:
            left, op, right = test.left, test.ops[0], test.comparators[0]
            if self.is_param(right):
                left, right = right, left
            if self.is_param(left):
                none = isinstance(right, ast.Constant) and right.value is None
                if none and isinstance(op, ast.IsNot):
                    return True
                if none and isinstance(op, ast.Is):
                    return False
                if not none and isinstance(op, (ast.Is, ast.Eq)) and isinstance(right, ast.Name):
                    return True                                 # `exc_type is C`
            return None
        if isinstance(test, ast.Call) and isinstance(test.func, ast.Name) and test.func.id in ("isinstance", "issubclass") \
                and len(test.args) == 2 and self.is_param(test.args[0]):
            return True
        return None

    def block(self, stmts: list[ast.stmt]) -> list[ast.stmt]:
        """The statements of a block; after `if <no exception>: return / raise` the rest knows one is present."""
        saved = self.present
        out: list[ast.stmt] = []
        for st in stmts:
            got = self.implies(st.test) if isinstance(st, ast.If) else None
            out.append(self.visit(st))
            if got is False and st.body and isinstance(st.body[-1], (ast.Return, ast.Raise, ast.Continue, ast.Break)):
                self.present = True
            elif got is True and st.orelse and isinstance(st.orelse[-1], (ast.Return, ast.Raise, ast.Continue, ast.Break)):
                self.present = True
        self.present = saved
        return out

    def visit_If(self, node: ast.If) -> ast.AST:
        got = self.implies(node.test)
        node.test = self.visit(node.test)
        saved = self.present
        self.present = saved or got is True
        node.body = self.block(node.body)
        self.present = saved or got is False
        node.orelse = self.block(node.orelse)
        self.present = saved
        return node

    def visit_IfExp(self, node: ast.IfExp) -> ast.AST:
        got = self.implies(node.test)
        node.test = self.visit(node.test)
        saved = self.present
        self.present = saved or got is True
        node.body = self.visit(node.body)
        self.present = saved or got is False
        node.orelse = self.visit(node.orelse)
        self.present = saved
        return node

    def visit_BoolOp(self, node: ast.BoolOp) -> ast.AST:
        saved = self.present
        values = []
        for v in node.values:
            got = self.implies(v)
            values.append(self.visit(v))
            if got is (isinstance(node.op, ast.And)):       # `x is not None and ...` / `x is None or ...`
                self.present = True
        node.values = values
        self.present = saved
        return node

    def visit_Attribute(self, node: ast.Attribute) -> ast.AST:
        if node.attr in ("__name__", "__qualname__") and isinstance(node.ctx, ast.Load):
            v = node.value
            if self.is_param(v, self.typ):
                return self.name(node, False)
            if isinstance(v, ast.Call) and isinstance(v.func, ast.Name) and v.func.id == "type" and self.builtin("type") \
                    and len(v.args) == 1 and not v.keywords and self.is_param(v.args[0], self.val):
                return self.name(node, True)
        return self.generic_visit(node)

    def classes(self, spec: ast.expr, node: ast.AST) -> list[str] | None:
        elts = spec.elts if isinstance(spec, ast.Tuple) else [spec]
        if not elts or not all(isinstance(x, ast.Name) and self.d.exc_class_ok(x.id) for x in elts):
            self.bad(node, "a class test names the built-in exception classes of the AOT table or the program's exception "
                     "classes, alone or in a tuple")
            return None
        return [x.id for x in elts]                              # type: ignore[union-attr]

    def builtin(self, n: str) -> bool:
        return n not in self.d.module_names and hasattr(builtins, n)

    def visit_Compare(self, node: ast.Compare) -> ast.AST:
        if len(node.ops) == 1:
            left, op, right = node.left, node.ops[0], node.comparators[0]
            if self.is_param(right) and not self.is_param(left):
                left, right = right, left
            if self.is_param(left):
                none = isinstance(right, ast.Constant) and right.value is None
                if none and isinstance(op, (ast.Is, ast.IsNot)):
                    return _loc(ast.Compare(left=self.k(node), ops=[ast.Eq() if isinstance(op, ast.Is) else ast.NotEq()],
                                            comparators=[ast.Constant(0)]), node)
                if self.is_param(left, self.typ) and isinstance(op, (ast.Is, ast.IsNot, ast.Eq, ast.NotEq)) \
                        and isinstance(right, ast.Name):
                    got = self.classes(right, node)
                    if got is None:
                        return node
                    test = _call(_name(IS_MARK), self.k(node), ast.Constant(got[0]))
                    if isinstance(op, (ast.IsNot, ast.NotEq)):
                        test = ast.UnaryOp(op=ast.Not(), operand=test)    # type: ignore[assignment]
                    return _loc(test, node)
                self.bad(node, f"`{ast.unparse(node)}`")
                return node
        return self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> ast.AST:
        f = node.func
        if isinstance(f, ast.Name) and not node.keywords and self.builtin(f.id):
            if f.id == "issubclass" and len(node.args) == 2 and self.is_param(node.args[0]):
                if not self.is_param(node.args[0], self.typ):
                    self.bad(node, "`issubclass` of the exception value or the traceback")
                    return node
                got = self.classes(node.args[1], node)
                if got is None:
                    return node
                self.d.need_type_check = True           # `_tp_wtype(k) != 0` raises CPython's TypeError for None
                check = ast.Compare(left=_call(_name(TYPE_CHECK), self.k(node)), ops=[ast.NotEq()],
                                    comparators=[ast.Constant(0)])
                return _loc(ast.BoolOp(op=ast.And(), values=[
                    check, _call(_name(RANGE_MARK), self.k(node), *[ast.Constant(n) for n in got])]), node)
            if f.id == "isinstance" and len(node.args) == 2 and self.is_param(node.args[0]):
                if not self.is_param(node.args[0], self.val):
                    self.bad(node, "`isinstance` of the exception type or the traceback")
                    return node
                got = self.classes(node.args[1], node)
                if got is None:
                    return node
                return _loc(_call(_name(RANGE_MARK), self.k(node), *[ast.Constant(n) for n in got]), node)
            if f.id == "str" and len(node.args) == 1 and self.is_param(node.args[0], self.val):
                return self.text(node)
            if f.id == "repr" and len(node.args) == 1 and self.is_param(node.args[0], self.val):
                return self.repr(node)
            if f.id == "print":
                node.args = [self.text(a) if self.is_param(a, self.val) else self.visit(a) for a in node.args]
                node.keywords = [self.visit(k) for k in node.keywords]
                return node
        return self.generic_visit(node)

    def visit_FormattedValue(self, node: ast.FormattedValue) -> ast.AST:
        if self.is_param(node.value, self.val) and node.format_spec is None and node.conversion in (-1, 115, 114):
            node.value = self.repr(node.value) if node.conversion == 114 else self.text(node.value)
            node.conversion = -1
            return node
        return self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> ast.AST:
        if node.id in self.params:
            self.bad(node, f"`{node.id}` used as a value" if isinstance(node.ctx, ast.Load) else f"`{node.id}` assigned")
        return node


def desugar(tree: ast.Module) -> list[Finding]:
    """Tier S3e, phase 1 (see the module docstring). Returns the refusals. A module with no context manager class and no
    `contextlib` is left untouched."""
    d = _Desugar(tree)
    for s in tree.body:
        if isinstance(s, ast.Import) and any(a.name.split(".")[0] == "contextlib" for a in s.names) or \
                isinstance(s, ast.ImportFrom) and (s.module or "").split(".")[0] == "contextlib":
            d.refuse(s, "aot/with-contextlib", "contextlib", "`contextlib` (a generator context manager, "
                     "`@contextmanager`) is outside the AOT mode, which has no generators: write a class with "
                     "`__enter__` and `__exit__`")
    for n in ast.walk(tree):
        if isinstance(n, ast.Attribute) and n.attr in ("__enter__", "__exit__") and isinstance(n.ctx, ast.Load):
            d.refuse(n, "aot/with-exit", n.attr, f"a direct use of `{n.attr}`: the AOT mode calls a context manager's "
                     "methods only from a `with` statement")
    if not d.classes or not any(isinstance(n, ast.With) for n in ast.walk(tree)) and not d.cm:
        return d.found
    if d.cm:
        _infer(d)                                # (before the methods are renamed: Pyrefly reads the protocol)
    for name in sorted(d.cm, key=lambda x: list(d.classes).index(x)):
        d.rewrite_class(d.classes[name])
    d.exit_params()

    def block(stmts: list[ast.stmt], scope: _Scope) -> list[ast.stmt]:
        out: list[ast.stmt] = []
        for s in stmts:
            out += stmt(s, scope)
        return out

    def stmt(s: ast.stmt, scope: _Scope) -> list[ast.stmt]:
        if isinstance(s, ast.With):
            if len(s.items) > 1 and not any(d.resolve(i.context_expr, scope) for i in s.items):
                s.body = block(s.body, scope)                    # (no item is ours: left whole, as T1b reads it)
                return [s]
            if len(s.items) > 1:                                 # `with a, b:` is `with a: with b:`
                inner = ast.With(items=s.items[1:], body=s.body, type_comment=None)
                _loc_shallow(inner, s.items[1].context_expr, s)
                s = ast.With(items=s.items[:1], body=[inner], type_comment=None)
                _loc_shallow(s, s.items[0].context_expr, inner)
            s.body = block(s.body, scope)
            got = d.with_stmt(s, scope)
            return [s] if got is None else got
        for fld in ("body", "orelse", "finalbody"):
            sub = getattr(s, fld, None)
            if isinstance(sub, list) and sub and isinstance(sub[0], ast.stmt) and not isinstance(
                    s, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                setattr(s, fld, block(sub, scope))
        if isinstance(s, ast.Try):
            for h in s.handlers:
                h.body = block(h.body, scope)
        if isinstance(s, ast.Match):
            for c in s.cases:
                c.body = block(c.body, scope)
        return [s]

    for s in tree.body:
        if isinstance(s, ast.FunctionDef):
            s.body = block(s.body, _Scope(d, s.body, s.args, None))
        elif isinstance(s, ast.ClassDef):
            for m in s.body:
                if isinstance(m, ast.FunctionDef):
                    m.body = block(m.body, _Scope(d, m.body, m.args, s.name))
        elif isinstance(s, ast.If):
            s.body = block(s.body, _Scope(d, s.body, None, None))
    if d.need_type_check:
        helper = ast.parse(f"def {TYPE_CHECK}(k: int) -> int:\n"
                           "    if k == 0:\n"
                           "        raise TypeError(\"issubclass() arg 1 must be a class\")\n"
                           "    return k\n").body[0]
        like = next(s for s in tree.body if isinstance(s, ast.ClassDef) and s.name in d.cm)
        _loc(helper, like)
        at = next((i for i, s in enumerate(tree.body) if isinstance(s, ast.ClassDef)), len(tree.body))
        tree.body.insert(at, helper)
    ast.fix_missing_locations(tree)
    return d.found


def _scopes(tree: ast.Module, d: _Desugar):
    """(statements, scope) of every function, method and entry block the desugaring reads."""
    for s in tree.body:
        if isinstance(s, ast.FunctionDef):
            yield s.body, _Scope(d, s.body, s.args, None)
        elif isinstance(s, ast.ClassDef):
            for m in s.body:
                if isinstance(m, ast.FunctionDef):
                    yield m.body, _Scope(d, m.body, m.args, s.name)
        elif isinstance(s, ast.If):
            yield s.body, _Scope(d, s.body, None, None)


_INFERRED: dict[str, dict[int, str]] = {}       # probe text -> probe number -> class (one Pyrefly run per program text)


def _infer(d: _Desugar) -> None:
    """The class of each context expression the program text does not give, as Pyrefly infers it (the local kinds the
    rest of the AOT mode reads come from the same report): a loop variable, a list or dict item, an unannotated local
    assigned from such a value. Each such expression is probed on a copy of the module, `with (_tp_wpN := E):` with a
    load of `_tp_wpN` first in the body, whose type is read; only a compiled context manager class of the program counts.
    Without Pyrefly nothing is inferred (the statement is refused as before)."""
    todo: list[ast.expr] = []
    for body, scope in _scopes(d.tree, d):
        for st in body:
            for n in _walk_scope(st):
                if isinstance(n, ast.With):
                    todo += [it.context_expr for it in n.items if d.resolve_text(it.context_expr, scope) is None]
    if not todo:
        return
    probe = copy.deepcopy(d.tree)
    pairs = dict(zip((id(e) for e in todo), range(len(todo))))
    originals = [n for n in ast.walk(d.tree) if isinstance(n, ast.With)]
    copies = [n for n in ast.walk(probe) if isinstance(n, ast.With)]
    for w, wc in zip(originals, copies):
        loads: list[ast.stmt] = []
        for it, itc in zip(w.items, wc.items):
            k = pairs.get(id(it.context_expr))
            if k is not None:
                itc.context_expr = ast.NamedExpr(target=_name(f"{PROBE}{k}", ast.Store()), value=itc.context_expr)
                loads.append(ast.Expr(value=_name(f"{PROBE}{k}")))
        wc.body = loads + wc.body
    text = ast.unparse(ast.fix_missing_locations(probe)) + "\n"
    if text not in _INFERRED:
        _INFERRED[text] = _run_probe(text)
    classes = _INFERRED[text]
    for e in todo:
        c = classes.get(pairs[id(e)])
        if c is not None and c in d.cm and c not in d.exc_classes:
            d.inferred[id(e)] = c


def _run_probe(text: str) -> dict[int, str]:
    import re
    import tempfile
    from pathlib import Path

    from typedpython import pyrefly
    stem = "_tp_with_probe"
    at: dict[tuple[int, int, int, int], int] = {}
    for n in ast.walk(ast.parse(text)):
        if isinstance(n, ast.Expr) and isinstance(n.value, ast.Name) and n.value.id.startswith(PROBE):
            v = n.value
            at[(v.lineno, v.col_offset + 1, v.end_lineno or v.lineno, (v.end_col_offset or 0) + 1)] = int(v.id[len(PROBE):])
    try:
        with tempfile.TemporaryDirectory(prefix="typedpython-with-") as work:
            f = Path(work) / f"{stem}.py"
            f.write_text(text, encoding="utf-8")
            report = pyrefly.run([f], [Path(work)])
            spans = next(iter(report.expression_spans.values()), {})
    except (pyrefly.PyreflyError, OSError):
        return {}
    out: dict[int, str] = {}
    for span, k in at.items():
        m = re.fullmatch(rf"{stem}\.(\w+)", spans.get(span, ""))
        if m:
            out[k] = m.group(1)
    return out


def _loc_shallow(node: ast.With, like: ast.AST, end: ast.AST) -> None:
    ast.copy_location(node, like)
    node.end_lineno, node.end_col_offset = end.end_lineno, end.end_col_offset     # type: ignore[attr-defined]


def finish(tree: ast.Module) -> None:
    """Tier S3e, phase 2 (after `aotexc.desugar`): the class test markers of `_tp_cm_exit` as class id range tests."""

    class _Expand(ast.NodeTransformer):
        def visit_Call(self, node: ast.Call) -> ast.AST:
            node = self.generic_visit(node)                      # type: ignore[assignment]
            f = node.func
            if not (isinstance(f, ast.Name) and f.id in (RANGE_MARK, IS_MARK)):
                return node
            k, names = node.args[0], [a.value for a in node.args[1:]]       # type: ignore[attr-defined]
            known = [n for n in names if n in aotexc.USER or n in aotexc.ID]

            def at(v: object) -> ast.Constant:
                return ast.Constant(v)
            if f.id == IS_MARK:
                if not known:
                    return _loc(ast.Constant(False), node)
                return _loc(ast.Compare(left=k, ops=[ast.Eq()], comparators=[at(aotexc.class_id(known[0]))]), node)
            pairs = list(aotexc.handler_ranges(tuple(known)))
            if not pairs:                                        # (a class the S3d desugaring refused: reported there)
                return _loc(ast.Constant(False), node)
            tests = [ast.Compare(left=at(a), ops=[ast.LtE(), ast.Lt()], comparators=[copy.deepcopy(k), at(a + b)])
                     for a, b in pairs]
            return _loc(tests[0] if len(tests) == 1 else ast.BoolOp(op=ast.Or(), values=tests), node)

    if not any(isinstance(n, ast.Name) and n.id in (RANGE_MARK, IS_MARK) for n in ast.walk(tree)):
        return
    _Expand().visit(tree)
    ast.fix_missing_locations(tree)
