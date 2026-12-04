"""The exception class table of the AOT mode and the shape of a `raise` (docs/design/typedpython-aot.md 4.3.3, tier S3;
agent proposal, not owner-confirmed).

Every class gets a dense id by a pre-order walk of the class tree (parents first, children in definition order), so a
class and all its subclasses are the contiguous range `[id, id + size)`: `except C` (S3b) is one unsigned subtraction
and compare. The ids are the `TPA_<Class>` numbers of `runtime/tp_aot.h` (a test keeps the two equal). Pure `ast`, no
imports of the rest of the package, so the front end, the program checker and `aotcheck` can all use it."""
from __future__ import annotations

import ast
from dataclasses import dataclass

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
                     "ImportError", "ModuleNotFoundError", "EOFError", "FloatingPointError", "BufferError",
                     "GeneratorExit", "SyntaxError", "SystemError", "ReferenceError", "FileNotFoundError",
                     "PermissionError", "TimeoutError", "ExceptionGroup", "BaseExceptionGroup", "Warning",
                     "UserWarning", "DeprecationWarning", "RuntimeWarning"})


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
                       "(user exception classes are not compiled yet, #443 S3d; anything else that is not an "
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
        if not is_builtin(n) or not (n in ID or n in OUTSIDE):
            return Refusal("aot/exc-type", n, f"`except {n}`: `{n}` is not a built-in exception class (user exception "
                           "classes are not compiled yet, #443 S3d)")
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
        r = (ID[n], SIZE[n])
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
    names: dict[str, str]                # "text" "cls" "argk" "repr" "name" -> hidden local, once used
    used: bool = False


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
            self.hidden[f.names[what]] = "int" if what in ("cls", "argk") else "str"
        f.used = True
        return f.names[what]

    def load(self, f: _Frame, what: str, like: ast.AST) -> ast.Name:
        return ast.copy_location(ast.Name(id=self.hid(f, what), ctx=ast.Load()), like)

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
        self.frames.append(frame)
        h.body = [self.visit(s) for s in h.body]
        self.frames.pop()
        h.tp_bind = None
        if frame.used:
            for what in ("text", "cls", "argk", "rtext"):
                self.hid(frame, what)
            h.tp_bind = tuple(frame.names.get(w) for w in ("text", "cls", "argk", "rtext", "repr", "name"))

    def visit_Raise(self, node: ast.Raise) -> ast.AST:
        if node.exc is None and self.frames:
            f = self.frames[-1]
            node.tp_reraise = (self.hid(f, "text"), self.hid(f, "cls"), self.hid(f, "argk"), self.hid(f, "rtext"))
            return node
        if isinstance(node.exc, ast.Name) and self.frame_of(node.exc.id) is not None:
            f = self.frame_of(node.exc.id)
            assert f is not None
            node.tp_reraise = (self.hid(f, "text"), self.hid(f, "cls"), self.hid(f, "argk"), self.hid(f, "rtext"))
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
        return self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> ast.AST:
        fn = node.func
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
                    if elts and all(isinstance(x, ast.Name) and x.id in ID and self.is_builtin(x.id) for x in elts):
                        cls = self.load(f, "cls", node)
                        def at(v: object) -> ast.Constant:
                            return ast.copy_location(ast.Constant(v), node)

                        tests = [ast.copy_location(ast.Compare(left=at(ID[x.id]), ops=[ast.LtE(), ast.Lt()],
                                                               comparators=[cls, at(ID[x.id] + SIZE[x.id])]), node)
                                 for x in elts]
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
