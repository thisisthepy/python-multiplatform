"""The exception class table of the AOT mode and the shape of a `raise` (docs/design/typedpython-aot.md 4.3.3, tier S3;
agent proposal, not owner-confirmed).

Every class gets a dense id by a pre-order walk of the class tree (parents first, children in definition order), so a
class and all its subclasses are the contiguous range `[id, id + size)`: `except C` (S3b) is one unsigned subtraction
and compare. The ids are the `TPA_<Class>` numbers of `runtime/tp_aot.h` (a test keeps the two equal). Pure `ast`, no
imports of the rest of the package, so the front end, the program checker and `aotcheck` can all use it."""
from __future__ import annotations

import ast
import copy
from dataclasses import dataclass, field

# (class, parent) in definition order. `SystemExit` is a child of BaseException and not of Exception, as in CPython.
_TREE: tuple[tuple[str, str | None], ...] = (
    ("BaseException", None),
    ("Exception", "BaseException"),
    ("ArithmeticError", "Exception"),
    ("ZeroDivisionError", "ArithmeticError"),
    ("OverflowError", "ArithmeticError"),
    ("LookupError", "Exception"),
    ("IndexError", "LookupError"),
    ("KeyError", "LookupError"),
    ("ValueError", "Exception"),
    ("UnicodeError", "ValueError"),
    ("UnicodeEncodeError", "UnicodeError"),
    ("UnicodeDecodeError", "UnicodeError"),
    ("TypeError", "Exception"),
    ("RuntimeError", "Exception"),
    ("AssertionError", "Exception"),
    ("MemoryError", "Exception"),
    ("EOFError", "Exception"),
    ("SystemExit", "BaseException"),
)


def _numbering() -> tuple[dict[str, int], dict[str, int], dict[str, str | None]]:
    children: dict[str | None, list[str]] = {}
    for name, parent in _TREE:
        children.setdefault(parent, []).append(name)
    ids: dict[str, int] = {}
    sizes: dict[str, int] = {}

    def walk(name: str) -> None:
        ids[name] = len(ids) + 1                       # 0 is "no exception"
        for c in children.get(name, ()):
            walk(c)
        sizes[name] = len(ids) + 1 - ids[name]

    for root in children[None]:
        walk(root)
    return ids, sizes, dict(_TREE)


ID, SIZE, PARENT = _numbering()
CLASSES = tuple(sorted(ID, key=ID.__getitem__))

# Classes the program may raise: a constructor of zero arguments or one message. The Unicode* errors take five
# arguments in CPython (`UnicodeEncodeError("x")` is a TypeError), so they are not raisable here.
RAISABLE = frozenset(CLASSES) - {"SystemExit", "UnicodeEncodeError", "UnicodeDecodeError"}

# builtin exception classes outside the table (their str / args / exit rules differ, or AOT never raises them)
OUTSIDE = frozenset({"KeyboardInterrupt", "StopIteration", "StopAsyncIteration", "OSError", "IOError", "EnvironmentError",
                     "RecursionError", "NotImplementedError", "AttributeError", "NameError", "UnboundLocalError",
                     "ImportError", "ModuleNotFoundError", "FloatingPointError", "BufferError",
                     "GeneratorExit", "SyntaxError", "SystemError", "ReferenceError", "FileNotFoundError",
                     "PermissionError", "TimeoutError", "ExceptionGroup", "BaseExceptionGroup", "Warning",
                     "UserWarning", "DeprecationWarning", "RuntimeWarning"})


# --- user exception classes (tier S3d, docs/design/typedpython-aot.md 4.3.3 "S3d as built") ---------------------------
# `desugar(tree)` fills `USER` (the classes of the module being compiled; replaced by every call). A user class gets the
# ids after the built-ins, in a pre-order walk of the user forest whose roots are ordered by their built-in ancestor's
# id, so the user classes below any built-in class are one contiguous block: a class is one or two `(id, size)` ranges.

ALLOWED_BASES = frozenset({"Exception", "ArithmeticError", "LookupError", "ValueError", "TypeError", "RuntimeError",
                           "AssertionError", "IndexError", "ZeroDivisionError", "OverflowError"})
SETARGS = "_tp_setargs"          # marker statement: `_tp_setargs(self, "Class", *args)` (the args of BaseException.__init__)
EXC_TAKE = "_tp_exc_take"        # marker expression: `_tp_exc_take("Class")`, the pending exception object
TEXT_FIELD, ARGK_FIELD = "_tp_text", "_tp_argk"
PSEUDO = "_TpExc"                # the class of a handler's object slot when the handler names no user class
# tier S3e (aotwith.py): marker calls in a generated handler
WITH_MARKS = {"_tp_exc_cls": "cls", "_tp_exc_text": "text", "_tp_exc_repr": "repr", "_tp_exc_name": "name"}


@dataclass
class UserClass:
    name: str
    base: str                                    # parent class: a built-in or another user class
    id: int = 0
    size: int = 1
    anc: str = ""                                # nearest built-in ancestor
    fields: dict[str, ast.expr] = field(default_factory=dict)       # flat, base fields first (annotation nodes)
    methods: dict[str, ast.FunctionDef] = field(default_factory=dict)
    own_init: ast.FunctionDef | None = None
    builtin_init: bool = True                    # no `__init__` anywhere in the chain: the built-in one takes a message


USER: dict[str, UserClass] = {}


def max_id() -> int:
    return len(CLASSES) + len(USER)


def parent_of(name: str) -> str | None:
    return USER[name].base if name in USER else PARENT.get(name)


def ancestors(name: str) -> list[str]:
    out = []
    n: str | None = name
    while n is not None:
        out.append(n)
        n = parent_of(n)
    return out


def class_id(name: str) -> int:
    return USER[name].id if name in USER else ID[name]


def class_pairs(name: str) -> list[tuple[int, int]]:
    """The `(id, size)` ranges of a class and its subclasses: the built-in range, then the user block below it."""
    if name in USER:
        return [(USER[name].id, USER[name].size)]
    out = [(ID[name], SIZE[name])]
    ids = sorted(u.id for u in USER.values() if ID[name] <= ID[u.anc] < ID[name] + SIZE[name])
    if ids:
        out.append((ids[0], len(ids)))
    return out


def common_class(names: tuple[str, ...]) -> str:
    chains = [ancestors(n) for n in names]
    for c in chains[0]:
        if all(c in ch for ch in chains):
            return c
    return "BaseException"


def user_names() -> list[tuple[str, int]]:
    return sorted(((u.name, u.id) for u in USER.values()), key=lambda t: t[1])


def _assign_ids(order: list[str]) -> None:
    kids: dict[str, list[str]] = {}
    for n in order:
        u = USER[n]
        kids.setdefault(u.base, []).append(n)
        a = u.base
        while a in USER:
            a = USER[a].base
        u.anc = a
    roots = sorted((n for n in order if USER[n].base not in USER), key=lambda n: (ID.get(USER[n].base, 0), order.index(n)))
    nxt = len(CLASSES) + 1

    def walk(n: str) -> None:
        nonlocal nxt
        USER[n].id = nxt
        nxt += 1
        for c in kids.get(n, ()):
            walk(c)
        USER[n].size = nxt - USER[n].id

    for r in roots:
        walk(r)


@dataclass(frozen=True)
class RaiseForm:
    """`raise C`, `raise C()` or `raise C(arg)`: `cls` the class, `args` the call's arguments (at most one). A bare
    `raise` (inside a handler) has `cls` "" and `via` None; `raise e` of a name a handler bound has `cls` "" and
    `via` that name. `cause` (tier S3b): None for no `from`, "none" for `from None`, a handler's name (str) or the
    RaiseForm of `from C(...)`: the cause is evaluated and dropped (`__cause__` is not readable)."""

    cls: str
    args: tuple[ast.expr, ...]
    via: str | None = None
    cause: "RaiseForm | str | None" = None


@dataclass(frozen=True)
class Refusal:
    rule: str
    name: str
    message: str


def classify_raise(node: ast.Raise, is_builtin, handlers: frozenset[str] | None = None) -> RaiseForm | Refusal:
    """The form of a `raise` statement, or why it is refused. `is_builtin(name)`: the name is the builtin (not bound
    by the program: a parameter, a local, a function, a class or a constant of that name). `handlers`: None outside
    every `except` handler, else the names the enclosing handlers bind (`except C as e`)."""
    if node.exc is None:
        if handlers is None:
            return Refusal("aot/exc-reraise", "raise", "a bare `raise` outside an `except` handler is CPython's "
                           "RuntimeError (`No active exception to reraise`)")
        if node.cause is not None:
            return Refusal("aot/exc-type", "raise", "`raise from` needs an exception to raise")
        return RaiseForm("", ())
    cause: RaiseForm | str | None = None
    if node.cause is not None:
        c = node.cause
        if isinstance(c, ast.Constant) and c.value is None:
            cause = "none"
        elif isinstance(c, ast.Name) and handlers is not None and c.id in handlers:
            cause = c.id
        else:
            sub = classify_raise(ast.copy_location(ast.Raise(exc=c, cause=None), node), is_builtin, handlers)
            if isinstance(sub, Refusal):
                return sub
            if sub.cls == "" or sub.cls == "SystemExit":
                return Refusal("aot/exc-type", "raise from", f"`from {ast.unparse(c)}`: the cause of a `raise` is "
                               "`None`, an exception a handler bound, or `C`, `C()` or `C(message)` of a built-in class")
            cause = sub
    ur = getattr(node, "tp_user_raise", None)
    if ur is not None:                                  # tier S3d: `desugar` made `raise E(...)` into `_tpN = E(...)`, `raise _tpN`
        return RaiseForm(ur, (), None, cause)
    e = node.exc
    if isinstance(e, ast.Name) and handlers is not None and e.id in handlers:
        return RaiseForm("", (), e.id, cause)
    name, args, kws = (e.func.id, tuple(e.args), e.keywords) if isinstance(e, ast.Call) and isinstance(e.func, ast.Name) \
        else (e.id, (), []) if isinstance(e, ast.Name) else (None, (), [])
    if name is None:
        return Refusal("aot/exc-type", "raise", f"`raise {ast.unparse(e)}`: only `raise C`, `raise C()` and "
                       "`raise C(message)` of a built-in exception class are compiled (anything else that is not "
                       "an exception instance is CPython's TypeError)")
    if not is_builtin(name) or not (name in ID or name in OUTSIDE):
        return Refusal("aot/exc-type", name, f"`raise {name}`: `{name}` is not a built-in exception class "
                       "(a user class of the program is raised as `raise C(...)`; anything else that is not an "
                       "exception is CPython's TypeError)")
    if name in OUTSIDE:
        return Refusal("aot/exc-base", name, f"`{name}` is outside the exception table of the AOT mode (its text and "
                       "exit rules differ, or the AOT mode never raises it)")
    if kws or any(isinstance(a, ast.Starred) for a in args):
        return Refusal("aot/exc-args", name, f"`{name}(...)` takes positional arguments only")
    if name == "SystemExit":
        if len(args) > 1:
            return Refusal("aot/exc-args", name, "`SystemExit` takes at most one argument (a tuple code is printed by CPython)")
    elif name not in RAISABLE or len(args) > 1:
        return Refusal("aot/exc-args", name, f"`{name}` takes no argument or one message in the AOT mode")
    return RaiseForm(name, args, None, cause)


@dataclass(frozen=True)
class HandlerForm:
    """`except C`, `except (A, B)`, either with `as name`: the class names, in order."""

    classes: tuple[str, ...]
    name: str | None


def classify_except(h: ast.ExceptHandler, is_builtin) -> HandlerForm | Refusal:
    """The form of an `except` clause, or why it is refused (tier S3b). The classes a clause may name are the table's:
    what AOT never raises (`KeyboardInterrupt`) or cannot show faithfully (`SystemExit`, `RecursionError`) is refused, and
    so is a clause that would catch them (a bare `except:`, `BaseException`)."""
    if getattr(h, "tp_with_all", False):               # tier S3e: the handler a `with` statement is lowered to (aotwith.py)
        return HandlerForm(("BaseException",), h.name)
    t = h.type
    if t is None:
        return Refusal("aot/exc-base", "except", "a bare `except:` also catches KeyboardInterrupt, which the AOT mode "
                       "never raises (name the classes)")
    elts = list(t.elts) if isinstance(t, ast.Tuple) else [t]
    if not elts:
        return Refusal("aot/exc-type", "except", "an empty tuple of classes catches nothing")
    names: list[str] = []
    for x in elts:
        if not isinstance(x, ast.Name):
            return Refusal("aot/exc-type", "except", f"`except {ast.unparse(t)}`: only the names of built-in exception "
                           "classes, alone or in a tuple, are compiled (no expression computes the class)")
        n = x.id
        if n in USER:
            names.append(n)
            continue
        if not is_builtin(n) or not (n in ID or n in OUTSIDE):
            return Refusal("aot/exc-type", n, f"`except {n}`: `{n}` is not a built-in or user exception class of the program")
        if n == "BaseException":
            return Refusal("aot/exc-base", n, "`except BaseException` also catches KeyboardInterrupt, which the AOT mode "
                           "never raises (name the classes, `Exception` for all errors)")
        if n == "SystemExit":
            return Refusal("aot/exc-systemexit", n, "`except SystemExit` is outside the AOT mode (its `code` is a union "
                           "type, and `sys.exit` is a direct exit)")
        if n == "RecursionError":
            return Refusal("aot/exc-recursion", n, "`except RecursionError` is outside the AOT mode (recursion runs to the "
                           "C stack limit)")
        if n in OUTSIDE:
            return Refusal("aot/exc-base", n, f"`{n}` is outside the exception table of the AOT mode (the AOT mode "
                           "never raises it)")
        names.append(n)
    return HandlerForm(tuple(names), h.name)


def handler_ranges(names: tuple[str, ...]) -> tuple[tuple[int, int], ...]:
    """The `(id, size)` ranges a clause tests, a class already covered by an earlier one of the tuple left out."""
    out: list[tuple[int, int]] = []
    for n in names:
        for r in class_pairs(n):
            if not any(a <= r[0] < a + b for a, b in out):
                out = [(a, b) for a, b in out if not (r[0] <= a < r[0] + r[1])] + [r]
    return tuple(out)


# --- the names a handler binds (tier S3b) ---------------------------------------------------------------------------

_USE = ("`{n}` is an exception bound by `except ... as {n}`: only `str({n})`, `repr({n})`, `f\"{{{n}}}\"`, `print({n})`, "
        "`type({n}).__name__`, `isinstance({n}, C)` and `raise {n}` are compiled (not `{n}.args`, `__traceback__`, "
        "`__cause__`, comparisons, storing or passing it)")


@dataclass
class _Frame:
    var: str | None
    base: str                            # the prefix of its hidden locals
    names: dict[str, str]                # "text" "cls" "argk" "repr" "name" "obj" -> hidden local, once used
    used: bool = False
    static: str = ""                     # the class the handler names (the common base of a tuple); tier S3d


class _Rewrite(ast.NodeTransformer):
    """The uses of the names `except ... as e` binds, as the hidden locals `ExcBind` fills (design 4.3.3 "S3b as built").
    Sets `tp_bind` on each handler, `tp_reraise` on each `raise` that re-raises, and records the first refusal."""

    def __init__(self, fn: ast.FunctionDef, is_builtin) -> None:
        self.fn = fn
        self.is_builtin = lambda n: is_builtin(n) and n not in self.stored
        self.frames: list[_Frame] = []
        self.hidden: dict[str, str] = {}
        self.count = 0
        self.refusal: tuple[int, str] | None = None
        self.bound = {h.name for n in ast.walk(fn) if isinstance(n, ast.Try) for h in n.handlers if h.name}
        stored = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del))}
        stored |= {a.arg for a in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs)}
        self.stored = stored

    def refuse(self, node: ast.AST, rule: str, message: str) -> None:
        if self.refusal is None:
            self.refusal = (getattr(node, "lineno", self.fn.lineno), f"{message} ({rule})")

    def frame_of(self, name: str) -> _Frame | None:
        for f in reversed(self.frames):
            if f.var == name:
                return f
        return None

    def hid(self, f: _Frame, what: str) -> str:
        if what not in f.names:
            f.names[what] = f"{f.base}_{what}"
            if what != "obj":
                self.hidden[f.names[what]] = "int" if what in ("cls", "argk") else "str"
        f.used = True
        return f.names[what]

    def load(self, f: _Frame, what: str, like: ast.AST) -> ast.Name:
        return ast.copy_location(ast.Name(id=self.hid(f, what), ctx=ast.Load()), like)

    def held(self, f: _Frame) -> tuple[str | None, ...]:
        """What a re-raise puts back: the text, class id, argument kind and repr text, and (tier S3d) the object."""
        return (self.hid(f, "text"), self.hid(f, "cls"), self.hid(f, "argk"), self.hid(f, "rtext"),
                self.hid(f, "obj") if USER else None)

    def var_arg(self, node: ast.AST) -> _Frame | None:
        return self.frame_of(node.id) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) else None

    def visit_Try(self, node: ast.Try) -> ast.AST:
        node.body = [self.visit(s) for s in node.body]
        for h in node.handlers:
            self.handler(h)
        node.orelse = [self.visit(s) for s in node.orelse]
        node.finalbody = [self.visit(s) for s in node.finalbody]
        return node

    def handler(self, h: ast.ExceptHandler) -> None:
        if h.name is not None:
            if h.name in self.stored:
                self.refuse(h, "aot/exc-name", f"`except ... as {h.name}`: `{h.name}` is also bound by an assignment or a "
                            "parameter of the function, and CPython unbinds it when the handler ends")
            if self.frame_of(h.name) is not None:
                self.refuse(h, "aot/exc-name", f"`except ... as {h.name}` inside a handler that binds `{h.name}`: CPython "
                            "unbinds the outer name when the inner handler ends")
        self.count += 1
        frame = _Frame(h.name, f"_tpx{self.count}", {})
        form = classify_except(h, self.is_builtin)
        if USER and not isinstance(form, Refusal):
            frame.static = common_class(form.classes)
        self.frames.append(frame)
        h.body = [self.visit(s) for s in h.body]
        self.frames.pop()
        h.tp_bind = None
        if frame.used:
            for what in ("text", "cls", "argk", "rtext"):
                self.hid(frame, what)
            h.tp_bind = tuple(frame.names.get(w) for w in ("text", "cls", "argk", "rtext", "repr", "name"))
            if USER:                                # tier S3d: the object moves into a local of the handler's class
                obj = self.hid(frame, "obj")
                cls = frame.static if frame.static in USER else PSEUDO
                take = ast.AnnAssign(target=ast.Name(id=obj, ctx=ast.Store()), annotation=ast.Name(id=cls, ctx=ast.Load()),
                                     value=ast.Call(func=ast.Name(id=EXC_TAKE, ctx=ast.Load()),
                                                    args=[ast.Constant(cls)], keywords=[]), simple=1)
                for n in ast.walk(take):
                    ast.copy_location(n, h)
                h.body = [take, *h.body]

    def visit_Raise(self, node: ast.Raise) -> ast.AST:
        if node.exc is None and self.frames:
            f = self.frames[-1]
            node.tp_reraise = self.held(f)
            return node
        if isinstance(node.exc, ast.Name) and self.frame_of(node.exc.id) is not None:
            f = self.frame_of(node.exc.id)
            assert f is not None
            node.tp_reraise = self.held(f)
        elif node.exc is not None:
            node.exc = self.visit(node.exc)
        if isinstance(node.cause, ast.Name) and self.frame_of(node.cause.id) is not None:
            return node                          # `raise X from e`: nothing of `e` is read
        if node.cause is not None:
            node.cause = self.visit(node.cause)
        return node

    def visit_Name(self, node: ast.Name) -> ast.AST:
        if isinstance(node.ctx, ast.Load):
            if self.frame_of(node.id) is not None:
                self.refuse(node, "aot/exc-use", _USE.format(n=node.id))
            elif node.id in self.bound:
                self.refuse(node, "aot/exc-name", f"`{node.id}` is read where no `except ... as {node.id}` handler is "
                            "running: CPython unbinds it when the handler ends")
        elif self.frame_of(node.id) is not None:
            self.refuse(node, "aot/exc-name", f"`{node.id}` is assigned inside the handler that binds it")
        return node

    def visit_Attribute(self, node: ast.Attribute) -> ast.AST:
        v = node.value
        if node.attr == "__name__" and isinstance(v, ast.Call) and isinstance(v.func, ast.Name) \
                and v.func.id == "type" and len(v.args) == 1 and not v.keywords and self.is_builtin("type"):
            f = self.var_arg(v.args[0])
            if f is not None:
                return self.load(f, "name", node)
        f = self.var_arg(v)
        if f is not None and USER:                      # tier S3d: `e.field` of the class the handler names
            u = USER.get(f.static)
            if u is not None and node.attr in u.fields and not node.attr.startswith("_tp") or (
                    u is not None and node.attr in u.methods):
                return ast.copy_location(ast.Attribute(value=self.load(f, "obj", v), attr=node.attr, ctx=node.ctx), node)
            self.refuse(node, "aot/exc-use", f"`{v.id}.{node.attr}`: only the fields and methods of the user exception "
                        f"class the handler names (`{f.static}`) are read (not `args`, `__traceback__`, the fields of a "
                        "subclass or of a built-in class)")
            return node
        return self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> ast.AST:
        fn = node.func
        if isinstance(fn, ast.Name) and fn.id in WITH_MARKS and len(node.args) == 1:
            f = self.var_arg(node.args[0])                  # tier S3e: the class id / text of a `with`'s caught exception
            if f is not None:
                return self.load(f, WITH_MARKS[fn.id], node)
        if isinstance(fn, ast.Name) and not node.keywords and self.is_builtin(fn.id):
            if fn.id in ("str", "repr") and len(node.args) == 1:
                f = self.var_arg(node.args[0])
                if f is not None:
                    return self.load(f, "text" if fn.id == "str" else "repr", node)
            if fn.id == "isinstance" and len(node.args) == 2:
                f = self.var_arg(node.args[0])
                spec = node.args[1]
                if f is not None:
                    elts = spec.elts if isinstance(spec, ast.Tuple) else [spec]
                    if elts and all(isinstance(x, ast.Name) and (x.id in USER or x.id in ID and self.is_builtin(x.id))
                                    for x in elts):
                        cls = self.load(f, "cls", node)
                        def at(v: object) -> ast.Constant:
                            return ast.copy_location(ast.Constant(v), node)

                        pairs = [r for x in elts for r in class_pairs(x.id)]
                        tests = [ast.copy_location(ast.Compare(left=at(a), ops=[ast.LtE(), ast.Lt()],
                                                               comparators=[cls, at(a + b)]), node) for a, b in pairs]
                        return tests[0] if len(tests) == 1 else ast.copy_location(
                            ast.BoolOp(op=ast.Or(), values=tests), node)
                    self.refuse(node, "aot/exc-use", "`isinstance(e, ...)` takes the names of built-in exception classes "
                                "of the AOT table, alone or in a tuple")
                    return node
            if fn.id == "print":
                node.args = [self.load(f, "text", a) if (f := self.var_arg(a)) is not None else self.visit(a)
                             for a in node.args]
                node.keywords = [self.visit(k) for k in node.keywords]
                return node
        return self.generic_visit(node)

    def visit_FormattedValue(self, node: ast.FormattedValue) -> ast.AST:
        f = self.var_arg(node.value)
        if f is not None and node.format_spec is None and node.conversion in (-1, 115, 114):
            node.value = self.load(f, "repr" if node.conversion == 114 else "text", node.value)
            node.conversion = -1
            return node
        return self.generic_visit(node)


def rewrite_function(fn: ast.FunctionDef, is_builtin) -> None:
    """Tier S3b: rewrite the uses of the names the `except ... as e` clauses of `fn` bind into hidden locals, and leave on
    `fn` what the lowering needs: `tp_hidden` (hidden local -> "str" or "int") and `tp_refusal` ((line, message with its
    `aot/exc-*` code) or None). Does nothing for a function with no `try`."""
    if not any(isinstance(n, ast.Try) for n in ast.walk(fn)):
        return
    r = _Rewrite(fn, is_builtin)
    fn.body = [r.visit(s) for s in fn.body]
    fn.tp_hidden = r.hidden                         # type: ignore[attr-defined]
    fn.tp_refusal = r.refusal                       # type: ignore[attr-defined]


# --- the desugaring of user exception classes (tier S3d) ---------------------------------------------------------------
#
# A user exception class `class E(B)` becomes a plain compiled class: no base, the hidden fields `_tp_text` (the `str(e)`
# text) and `_tp_argk` (how CPython built the arguments, as `tpa_exc.argk`) first, then every field of the chain (base
# fields first, so a base class's field is at the same place in every subclass: a pointer of the base class reads a
# subclass object), a flat `__init__` and the methods of the chain copied in. Its `super().__init__(...)` calls are
# inlined (a user base's body, with its parameters bound to fresh locals) or, for a built-in base, become the marker
# statement `_tp_setargs(self, "E", args...)`, which the front end lowers by the argument types (`BaseException.__init__`
# sets `args` to what it is given: the text is `''`, `str(a)` or the repr of the tuple). `raise E(a)` becomes
# `_tpN: E = E(a)` and `raise _tpN` (marked `tp_user_raise`). The result is what the existing class, call and field
# machinery of every pass already handles; the parts only exceptions need are the marker statements, `ir.Raise.obj`,
# `ir.ExcObj` and `ir.ClassDecl.is_exc`.

Finding = tuple[int, str, str, str]            # (line, rule, name, message)

_FIELD_TYPES = frozenset({"int", "float", "bool", "str", "str | None", "Optional[str]"})
_BUILTIN_ATTRS = frozenset({"args", "with_traceback", "add_note", "__traceback__", "__cause__", "__context__",
                            "__suppress_context__", "__notes__"})


def _loc(node: ast.AST, like: ast.AST) -> ast.AST:
    for n in ast.walk(node):
        ast.copy_location(n, like)
    return node


def _name(i: str, like: ast.AST, ctx: ast.expr_context | None = None) -> ast.Name:
    return _loc(ast.Name(id=i, ctx=ctx or ast.Load()), like)       # type: ignore[return-value]


def _is_super_init(st: ast.stmt) -> ast.Call | None:
    if isinstance(st, ast.Expr) and isinstance(st.value, ast.Call):
        f = st.value.func
        if isinstance(f, ast.Attribute) and f.attr == "__init__" and isinstance(f.value, ast.Call) \
                and isinstance(f.value.func, ast.Name) and f.value.func.id == "super" and not f.value.args \
                and not f.value.keywords:
            return st.value
    return None


class _Desugar:
    def __init__(self, tree: ast.Module) -> None:
        self.tree = tree
        self.found: list[Finding] = []
        self.counter = 0
        self.module_names = {n.id for s in tree.body for n in ast.walk(s) if isinstance(n, ast.Name)
                             and isinstance(n.ctx, ast.Store) and not isinstance(s, (ast.FunctionDef, ast.ClassDef))}
        self.module_names |= {s.name for s in tree.body if isinstance(s, (ast.FunctionDef, ast.ClassDef))}
        self.defs: dict[str, ast.ClassDef] = {}              # the original ClassDef of each user class (before flattening)
        self.root_cache: dict[str, tuple[str, ast.FunctionDef] | None] = {}

    def refuse(self, node: ast.AST, rule: str, name: str, message: str) -> None:
        self.found.append((getattr(node, "lineno", 1), rule, name, message))

    def builtin_exc(self, name: str) -> bool:
        import builtins
        v = getattr(builtins, name, None)
        return name not in self.module_names and isinstance(v, type) and issubclass(v, BaseException)

    # -- finding the classes

    def collect(self) -> list[ast.ClassDef]:
        order: list[ast.ClassDef] = []
        for s in self.tree.body:
            if not isinstance(s, ast.ClassDef) or not s.bases:
                continue
            names = [b.id for b in s.bases if isinstance(b, ast.Name)]
            parents = [n for n in names if n in USER or self.builtin_exc(n)]
            if not parents:
                continue
            if len(s.bases) != 1 or not isinstance(s.bases[0], ast.Name):
                self.refuse(s, "aot/exc-base", s.name, f"class `{s.name}`: an exception class has exactly one base class "
                            "(multiple inheritance is outside the AOT mode)")
                s.bases = []
                continue
            b = s.bases[0].id
            if b not in USER and b not in ALLOWED_BASES:
                self.refuse(s, "aot/exc-base", s.name, f"class `{s.name}({b})`: the base `{b}` has its own `str` and `args` "
                            "rules or is never raised by the AOT mode; a user exception class derives from `Exception`, "
                            "`ArithmeticError`, `LookupError`, `ValueError`, `TypeError`, `RuntimeError`, `AssertionError`, "
                            "`IndexError`, `ZeroDivisionError`, `OverflowError` or another user exception class")
                s.bases = []
                continue
            USER[s.name] = UserClass(s.name, b)
            self.defs[s.name] = copy.deepcopy(s)
            order.append(s)
        _assign_ids([c.name for c in order])
        return order

    # -- one class

    def own_init(self, c: ast.ClassDef) -> ast.FunctionDef | None:
        init = None
        for st in c.body:
            if isinstance(st, ast.FunctionDef) and st.name == "__init__":
                init = st
        return init

    def check_init(self, c: ast.ClassDef, init: ast.FunctionDef) -> bool:
        a = init.args
        ok = True
        if init.decorator_list or a.vararg or a.kwarg or a.kwonlyargs or a.posonlyargs or a.defaults or a.kw_defaults \
                or not a.args:
            self.refuse(init, "aot/exc-init", f"{c.name}.__init__", "an exception class's `__init__` takes `self` and plain "
                        "positional parameters (no defaults, `*args`, keyword-only or decorators): the text of `str(e)` "
                        "comes from the arguments of the call")
            return False
        for p in a.args[1:]:
            if p.annotation is None:
                self.refuse(init, "aot/exc-init", f"{c.name}.__init__", f"the parameter `{p.arg}` has no type annotation")
                ok = False
        for n in ast.walk(init):
            if isinstance(n, ast.Return):
                self.refuse(n, "aot/exc-init", f"{c.name}.__init__", "`return` in an exception class's `__init__` (its body "
                            "is inlined into the subclasses' `__init__`)")
                ok = False
            elif isinstance(n, ast.Name) and n.id == "super":
                call = [st for st in ast.walk(init) if isinstance(st, ast.Expr) and _is_super_init(st) is not None
                        and any(x is n for x in ast.walk(st))]
                if not call:
                    self.refuse(n, "aot/exc-init", "super", "`super()` is compiled only as the statement "
                                "`super().__init__(args)`")
                    ok = False
        for st in ast.walk(init):
            call2 = _is_super_init(st) if isinstance(st, ast.Expr) else None
            if call2 is not None and (call2.keywords or any(isinstance(x, ast.Starred) for x in call2.args)):
                self.refuse(st, "aot/exc-args", "super", "`super().__init__` takes positional arguments only")
                ok = False
        return ok

    def build(self, c: ast.ClassDef) -> None:
        u = USER[c.name]
        base = USER.get(u.base)
        fields: dict[str, ast.expr] = dict(base.fields) if base else {}
        methods: dict[str, ast.FunctionDef] = dict(base.methods) if base else {}
        init = self.own_init(c)
        init_ok = init is None or self.check_init(c, init)
        own_fields: dict[str, ast.expr] = {}
        own_methods: dict[str, ast.FunctionDef] = {}
        doc: list[ast.stmt] = []
        for st in c.body:
            if isinstance(st, ast.Expr) and isinstance(st.value, ast.Constant) and isinstance(st.value.value, str):
                doc = [st]
            elif isinstance(st, ast.Pass):
                continue
            elif isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name) and st.value is None:
                own_fields[st.target.id] = st.annotation
            elif isinstance(st, ast.FunctionDef):
                if st.name == "__init__":
                    continue
                if st.name.startswith("__") and st.name.endswith("__") or st.name in _BUILTIN_ATTRS or st.name in methods \
                        or st.name in fields:
                    self.refuse(st, "aot/exc-override", f"{c.name}.{st.name}", f"`{c.name}.{st.name}` overrides or replaces "
                                "an inherited attribute (`__str__`, `__repr__`, an inherited method or field): an exception "
                                "class adds only `__init__`, new methods and new fields")
                    continue
                if st.decorator_list:
                    self.refuse(st, "aot/decorator", f"{c.name}.{st.name}", "a method of an exception class has no decorator")
                    continue
                own_methods[st.name] = st
            else:
                self.refuse(st, "aot/class", c.name, f"class `{c.name}`: an exception class body has annotated fields, "
                            "`__init__` and methods only")
        if init is not None and init_ok:
            self_name = init.args.args[0].arg
            params = {p.arg: p.annotation for p in init.args.args[1:]}
            for n in ast.walk(init):
                tgt = None
                if isinstance(n, ast.Assign) and len(n.targets) == 1:
                    tgt = n.targets[0]
                    ann = params.get(n.value.id) if isinstance(n.value, ast.Name) else None
                elif isinstance(n, ast.AnnAssign):
                    tgt, ann = n.target, n.annotation
                else:
                    continue
                if isinstance(tgt, ast.Attribute) and isinstance(tgt.value, ast.Name) and tgt.value.id == self_name:
                    if tgt.attr not in own_fields and tgt.attr not in fields:
                        if ann is None:
                            self.refuse(n, "aot/exc-field", f"{c.name}.{tgt.attr}", f"the field `{tgt.attr}` has no declared "
                                        "type: annotate it in the class body (`name: int`)")
                        else:
                            own_fields[tgt.attr] = ann
        for fname, ann in own_fields.items():
            text = ast.unparse(ann)
            if text not in _FIELD_TYPES:
                self.refuse(c, "aot/exc-field", f"{c.name}.{fname}", f"the field `{c.name}.{fname}: {text}` must be an int, "
                            "float, bool, str or str | None (a field of class or container type is refused: an exception "
                            "stays acyclic and out of regions)")
            if fname in _BUILTIN_ATTRS or fname.startswith("_tp"):
                self.refuse(c, "aot/exc-field", f"{c.name}.{fname}", f"`{fname}` is an attribute of BaseException")
            if fname in fields and ast.dump(fields[fname]) != ast.dump(ann):
                self.refuse(c, "aot/exc-field", f"{c.name}.{fname}", f"the field `{fname}` is redeclared with another type")
            fields.setdefault(fname, ann)
        methods.update(own_methods)
        u.fields, u.methods, u.own_init = fields, methods, init if init_ok else None
        u.builtin_init = (init is None and (base is None or base.builtin_init))
        self.defs[c.name] = c                         # keep the declared form: `root_init` reads the original bodies
        self.defs[c.name] = copy.deepcopy(c)
        c.tp_doc = doc                                # type: ignore[attr-defined]

    # -- the flat __init__

    def root_init(self, name: str) -> tuple[str, ast.FunctionDef] | None:
        n: str | None = name
        while n in USER:
            if USER[n].own_init is not None:
                return n, USER[n].own_init           # type: ignore[return-value]
            n = USER[n].base
        return None

    def fresh(self) -> int:
        self.counter += 1
        return self.counter

    def setargs(self, self_name: str, cls: str, args: list[ast.expr], like: ast.AST) -> ast.stmt:
        call = ast.Call(func=ast.Name(id=SETARGS, ctx=ast.Load()),
                        args=[ast.Name(id=self_name, ctx=ast.Load()), ast.Constant(cls), *args], keywords=[])
        return _loc(ast.Expr(value=call), like)       # type: ignore[return-value]

    def expand(self, cls: str, owner: str, init: ast.FunctionDef, rename: dict[str, str], self_name: str,
               like: ast.AST) -> list[ast.stmt]:
        """The statements of `owner.__init__` (the original `init`) run on `self_name`, its parameters renamed by `rename`
        (the root class's own parameters keep their names), its `super().__init__` calls expanded."""
        d = self

        class Rn(ast.NodeTransformer):
            def visit_Name(self, node: ast.Name) -> ast.AST:
                return ast.copy_location(ast.Name(id=rename.get(node.id, node.id), ctx=node.ctx), node)

        out: list[ast.stmt] = []
        body = init.body[1:] if init.body and isinstance(init.body[0], ast.Expr) and isinstance(init.body[0].value, ast.Constant) \
            and isinstance(init.body[0].value.value, str) else init.body

        def block(stmts: list[ast.stmt]) -> list[ast.stmt]:
            res: list[ast.stmt] = []
            for st in stmts:
                st = copy.deepcopy(st)
                call = _is_super_init(st)
                if call is not None:
                    args = [Rn().visit(a) for a in call.args]
                    res += d.super_call(cls, owner, args, self_name, st)
                    continue
                if isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Attribute):
                    st = ast.copy_location(ast.Assign(targets=[st.target], value=st.value), st)
                    ast.fix_missing_locations(st)
                for fld in ("body", "orelse"):
                    if isinstance(st, (ast.If, ast.While, ast.For)) and getattr(st, fld, None):
                        setattr(st, fld, block(getattr(st, fld)))
                    elif isinstance(st, ast.Try):
                        pass
                st = Rn().visit(st)
                res.append(st)
            return res

        out = block(list(body))
        return out

    def super_call(self, cls: str, owner: str, args: list[ast.expr], self_name: str, like: ast.AST) -> list[ast.stmt]:
        base = USER[owner].base
        root = self.root_init(base) if base in USER else None
        if root is None:                                   # the built-in `BaseException.__init__`
            return [self.setargs(self_name, cls, args, like)]
        rcls, rinit = root
        params = rinit.args.args[1:]
        if len(params) != len(args):
            self.refuse(like, "aot/exc-init", "super", f"`{rcls}.__init__` takes {len(params)} argument(s), "
                        f"`super().__init__` gives {len(args)}")
            return []
        n = self.fresh()
        rename = {rinit.args.args[0].arg: self_name}
        out: list[ast.stmt] = []
        for p, a in zip(params, args):
            fresh = f"_tps{n}_{p.arg}"
            rename[p.arg] = fresh
            out.append(_loc(ast.AnnAssign(target=ast.Name(id=fresh, ctx=ast.Store()), annotation=copy.deepcopy(p.annotation),
                                          value=a, simple=1), like))        # type: ignore[arg-type]
        return out + self.expand(cls, rcls, rinit, rename, self_name, like)

    def flat_init(self, c: ast.ClassDef) -> ast.FunctionDef:
        u = USER[c.name]
        root = self.root_init(c.name)
        like = c
        if root is None:
            args = ast.arguments(posonlyargs=[], args=[ast.arg(arg="self"), ast.arg(arg="_tp_msg", annotation=ast.Name(id="str", ctx=ast.Load()))],
                                 kwonlyargs=[], kw_defaults=[], defaults=[])
            body: list[ast.stmt] = [self.setargs("self", c.name, [ast.Name(id="_tp_msg", ctx=ast.Load())], like)]
        else:
            rcls, rinit = root
            args = copy.deepcopy(rinit.args)
            self_name = args.args[0].arg
            body = [self.setargs(self_name, c.name, [ast.Name(id=p.arg, ctx=ast.Load()) for p in args.args[1:]], like)]
            body += self.expand(c.name, rcls, rinit, {}, self_name, like)
        fn = ast.FunctionDef(name="__init__", args=args, body=body or [ast.Pass()], decorator_list=[],
                             returns=ast.Constant(None), type_comment=None)
        _loc(fn, root[1] if root else c)
        for n in ast.walk(fn):
            if not hasattr(n, "lineno"):
                ast.copy_location(n, fn)
        return fn

    def flatten(self, c: ast.ClassDef) -> None:
        u = USER[c.name]
        like = c
        body: list[ast.stmt] = list(getattr(c, "tp_doc", []))
        body.append(_loc(ast.AnnAssign(target=ast.Name(id=TEXT_FIELD, ctx=ast.Store()), annotation=ast.Name(id="str", ctx=ast.Load()),
                                       value=None, simple=1), like))        # type: ignore[arg-type]
        body.append(_loc(ast.AnnAssign(target=ast.Name(id=ARGK_FIELD, ctx=ast.Store()), annotation=ast.Name(id="int", ctx=ast.Load()),
                                       value=None, simple=1), like))        # type: ignore[arg-type]
        for fname, ann in u.fields.items():
            body.append(_loc(ast.AnnAssign(target=ast.Name(id=fname, ctx=ast.Store()), annotation=copy.deepcopy(ann),
                                           value=None, simple=1), like))    # type: ignore[arg-type]
        body.append(self.flat_init(self.defs[c.name]))
        for m in u.methods.values():
            body.append(copy.deepcopy(m))
        c.bases = []
        c.body = body
        c.tp_exc_id = u.id                                  # type: ignore[attr-defined]

    # -- the raise sites

    def raise_sites(self) -> None:
        d = self

        def block(stmts: list[ast.stmt]) -> list[ast.stmt]:
            out: list[ast.stmt] = []
            for st in stmts:
                if isinstance(st, ast.Raise) and st.exc is not None:
                    out += d.raise_stmt(st)
                    continue
                for fld in ("body", "orelse", "finalbody"):
                    sub = getattr(st, fld, None)
                    if isinstance(sub, list) and sub and isinstance(sub[0], ast.stmt) and not isinstance(st, ast.ClassDef):
                        setattr(st, fld, block(sub))
                if isinstance(st, ast.Try):
                    for h in st.handlers:
                        h.body = block(h.body)
                out.append(st)
            return out

        for s in self.tree.body:
            if isinstance(s, ast.FunctionDef):
                s.body = block(s.body)
            elif isinstance(s, ast.ClassDef):
                for m in s.body:
                    if isinstance(m, ast.FunctionDef):
                        m.body = block(m.body)
            elif isinstance(s, ast.If):
                s.body = block(s.body)
                s.orelse = block(s.orelse)

    def raise_stmt(self, st: ast.Raise) -> list[ast.stmt]:
        e = st.exc
        if isinstance(e, ast.Call) and isinstance(e.func, ast.Name):
            name, args, kws = e.func.id, list(e.args), e.keywords
        elif isinstance(e, ast.Name):
            name, args, kws = e.id, [], []
        else:
            return [st]
        if name not in USER or name in self.local_names:
            return [st]
        u = USER[name]
        if kws or any(isinstance(a, ast.Starred) for a in args):
            self.refuse(st, "aot/exc-args", name, f"`{name}(...)` takes positional arguments only (a keyword argument "
                        "does not reach `args`, so the text differs)")
            return [st]
        zero_fix = False
        if u.builtin_init:
            if len(args) > 1:
                self.refuse(st, "aot/exc-args", name, f"`{name}` has no `__init__` of its own: it takes no argument or one "
                            "message in the AOT mode")
                return [st]
            if not args:
                args, zero_fix = [ast.Constant("")], True
        out: list[ast.stmt] = self.construct(st, name, args, u, zero_fix)
        v = out[0].target.id if isinstance(out[0], ast.AnnAssign) else ""       # type: ignore[union-attr]
        cause = st.cause
        if isinstance(cause, (ast.Call, ast.Name)):
            cname = cause.func.id if isinstance(cause, ast.Call) and isinstance(cause.func, ast.Name) else \
                cause.id if isinstance(cause, ast.Name) else None
            if cname in USER and not (isinstance(cause, ast.Call) and (cause.keywords or any(
                    isinstance(a, ast.Starred) for a in cause.args))):
                cu = USER[cname]                        # `from C(...)`: built (after the exception, as CPython evaluates it) and dropped
                cargs = list(cause.args) if isinstance(cause, ast.Call) else []
                zero = False
                if not (cu.builtin_init and len(cargs) > 1):
                    if cu.builtin_init and not cargs:
                        cargs, zero = [ast.Constant("")], True
                    out += self.construct(st, cname, cargs, cu, zero)
                    cause = None
        new = ast.copy_location(ast.Raise(exc=_name(v, st), cause=cause), st)
        new.tp_user_raise = name                            # type: ignore[attr-defined]
        return out + [new]

    def construct(self, st: ast.stmt, name: str, args: list[ast.expr], u: UserClass, zero_fix: bool) -> list[ast.stmt]:
        n = self.fresh()
        v = f"_tpr{n}"
        ctor = ast.Call(func=ast.Name(id=name, ctx=ast.Load()), args=args, keywords=[])
        if u.builtin_init:
            ctor.tp_builtin_init = True                     # type: ignore[attr-defined]   (the front end checks the argument is a str)
        make = _loc(ast.AnnAssign(target=ast.Name(id=v, ctx=ast.Store()), annotation=ast.Name(id=name, ctx=ast.Load()),
                                  value=ctor, simple=1), st)
        out: list[ast.stmt] = [make]                        # type: ignore[list-item]
        if zero_fix:
            out.append(_loc(ast.Assign(targets=[ast.Attribute(value=ast.Name(id=v, ctx=ast.Load()), attr=ARGK_FIELD,
                                                              ctx=ast.Store())], value=ast.Constant(0)), st))  # type: ignore[arg-type]
        return out

    local_names: set[str] = set()


def desugar(tree: ast.Module) -> list[Finding]:
    """Tier S3d: fill `USER` from `tree`, flatten its user exception classes and rewrite their `raise` sites (see above).
    Returns the refusals (line, rule, name, message). A module with no user exception class is left untouched."""
    USER.clear()
    d = _Desugar(tree)
    order = d.collect()
    if not order:
        return d.found
    for c in order:
        d.build(c)
    for c in order:
        d.flatten(c)
    first = next((i for i, s in enumerate(tree.body) if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))), 0)
    like = order[0]
    pseudo = ast.ClassDef(name=PSEUDO, bases=[], keywords=[], decorator_list=[], body=[
        _loc(ast.AnnAssign(target=ast.Name(id=TEXT_FIELD, ctx=ast.Store()), annotation=ast.Name(id="str", ctx=ast.Load()),
                           value=None, simple=1), like),
        _loc(ast.AnnAssign(target=ast.Name(id=ARGK_FIELD, ctx=ast.Store()), annotation=ast.Name(id="int", ctx=ast.Load()),
                           value=None, simple=1), like)], type_params=[])
    _loc(pseudo, like)
    pseudo.tp_exc_id = 0                                    # type: ignore[attr-defined]
    tree.body.insert(first, pseudo)
    d.raise_sites()
    ast.fix_missing_locations(tree)
    return d.found
