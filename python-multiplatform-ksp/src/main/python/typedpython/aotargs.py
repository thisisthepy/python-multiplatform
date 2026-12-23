"""AOT mode (#443): default parameter values and keyword arguments of the program's own functions.

The compiled calls of an AOT program are direct calls with every argument in its parameter's position (design
4.3.2). This pass makes the source say that before any other pass reads it (the way `aotwith.desugar` and
`aotexc.desugar` rewrite their forms): every call of a program function, a constructor or a method is rewritten to
positional arguments only, a missing argument filled with the parameter's default, and the defaults are then removed
from the `def`. Nothing else changes, so the program check, the front end and the emitter see the calls they
already compile.

What keeps this equal to CPython:

  - A default is a constant (an int, a float, a str, a bytes, a bool, None, or a negative number). CPython evaluates
    a default once, when the `def` runs, and every call that omits the argument gets that one object: for a constant
    that is the same as writing the constant at the call. A function with any other default (`[]`, `{}`, a name, a
    call) is left as written and the program check refuses it (`aot/parameters`): one shared list is exactly what
    writing `[]` at each call would not be.
  - CPython evaluates the positional arguments left to right, then the keyword arguments in the order they are
    WRITTEN. The rewritten call evaluates them in parameter order. The two are the same when the keywords are
    written in parameter order, or when every argument that moves ahead of another is a constant; anything else is
    refused (`aot/keyword`) with the order to write.
  - A method call needs the receiver's class. `self.m(...)` inside a class is rewritten here. Any other receiver
    (`x.m(...)`, `xs[i].m(...)`) is rewritten where its class is known: the program check and the front end call
    `method_args` with the class they inferred (`SIGS` keeps the signatures this pass read), so `d.get(k)` of a
    dict never gains an argument from a class's `get`.
  - What CPython reports as a TypeError when the call runs (an unknown keyword, an argument given twice, a missing
    argument) is refused when the program is compiled.

Keyword-only and positional-only parameters, `*args` and `**kwargs` are not handled here; the program check refuses
them as before.
"""
from __future__ import annotations

import ast
import copy
from dataclasses import dataclass

from typedpython import optionals

Finding = tuple[int, str, str, str]         # (line, rule, name, message), as aotwith / aotexc

# The signatures of the methods of the module `desugar` last read, by "C.m": what `method_args` fills a call from.
SIGS: dict[str, "_Sig"] = {}


@dataclass
class _Sig:
    owner: str                              # "f", "C" (its `__init__`) or "C.m"
    params: list[str]                       # without `self`
    defaults: dict[str, ast.expr]
    node: ast.FunctionDef
    plain: bool                             # only plain positional parameters (the form this pass handles)


def _is_constant(e: ast.expr) -> bool:
    if optionals.held_constant(e):          # (`n: int | None = 3`: an immutable value, made at each call)
        return True
    if isinstance(e, ast.UnaryOp) and isinstance(e.op, (ast.USub, ast.UAdd)):
        e = e.operand
        return isinstance(e, ast.Constant) and type(e.value) in (int, float)
    return isinstance(e, ast.Constant) and (e.value is None or type(e.value) in (int, float, str, bytes, bool))


def _sig(owner: str, fn: ast.FunctionDef, method: bool) -> _Sig:
    a = fn.args
    names = [x.arg for x in a.args]
    plain = not (a.posonlyargs or a.kwonlyargs or a.vararg or a.kwarg) \
        and not any(isinstance(d, ast.Name) and d.id in ("staticmethod", "classmethod") for d in fn.decorator_list) \
        and (not method or bool(names))
    defaults = dict(zip(names[len(names) - len(a.defaults):], a.defaults)) if a.defaults else {}
    return _Sig(owner, names[1:] if method and names else names, defaults, fn, plain)


class _Pass:
    def __init__(self, tree: ast.Module) -> None:
        self.tree = tree
        self.findings: list[Finding] = []
        self.functions: dict[str, _Sig] = {}
        self.inits: dict[str, _Sig] = {}
        self.methods: dict[str, _Sig] = {}              # "C.m"
        self.class_nodes: list[ast.ClassDef] = []
        self.classes: set[str] = set()
        for s in tree.body:
            if isinstance(s, ast.FunctionDef):
                self.functions[s.name] = _sig(s.name, s, False)
            elif isinstance(s, ast.ClassDef) and not s.bases:
                # (a class with a base is a user exception: `E()` and `E(1)` differ in `e.args`, and a keyword is
                # not part of it, so its constructor takes what is written; aotexc reports the rest)
                self.classes.add(s.name)
                self.class_nodes.append(s)
                for m in s.body:
                    if not isinstance(m, ast.FunctionDef):
                        continue
                    sig = _sig(f"{s.name}.{m.name}", m, True)
                    if m.name == "__init__":
                        self.inits[s.name] = _sig(s.name, m, True)
                    elif not m.name.startswith("__"):
                        self.methods[sig.owner] = sig

    def refuse(self, node: ast.AST, rule: str, name: str, message: str) -> None:
        self.findings.append((getattr(node, "lineno", 1), rule, name, message))

    def all_sigs(self) -> list[_Sig]:
        return [*self.functions.values(), *self.inits.values(), *self.methods.values()]

    def check_defaults(self) -> None:
        for sig in self.all_sigs():
            if not sig.defaults:
                continue
            if not sig.plain:
                continue                    # (the program check refuses the parameter forms)
            if not all(_is_constant(d) for d in sig.defaults.values()):
                # (left as written: the program check reports it, and what else reads a default still sees it)
                sig.plain = False
                sig.defaults = {}

    # --- one call ---------------------------------------------------------------------------------

    def positional(self, call: ast.Call, sig: _Sig, report: bool) -> list[ast.expr] | None:
        """The arguments of `call` in the parameter order of `sig`, or None when the call cannot be rewritten (a
        finding when `report`)."""
        def no(rule: str, message: str) -> None:
            if report:
                self.refuse(call, rule, sig.owner, message)
                call.tp_args_refused = True         # type: ignore[attr-defined]  (the program check reports no more)
            return None

        shown = f"`{sig.owner}`"
        if len(call.args) > len(sig.params):
            return None                     # (too many arguments: the program check and the front end report it)
        given: dict[str, ast.expr] = dict(zip(sig.params, call.args))
        written: list[str] = []
        for k in call.keywords:
            assert k.arg is not None
            if k.arg not in sig.params:
                return no("aot/keyword", f"{shown} has no parameter `{k.arg}` (a TypeError when CPython runs the call)")
            if k.arg in given:
                return no("aot/keyword", f"{shown} is given `{k.arg}` twice (a TypeError when CPython runs the call)")
            given[k.arg] = k.value
            written.append(k.arg)
        for p in sig.params:
            if p not in given:
                if p not in sig.defaults:
                    return no("aot/keyword" if call.keywords else "aot/parameters",
                              f"the call of {shown} gives no `{p}`, which has no default (a TypeError when CPython "
                              "runs the call)")
                given[p] = ast.copy_location(copy.deepcopy(sig.defaults[p]), call)
                ast.fix_missing_locations(given[p])
        # CPython's order: the positional arguments, then the keywords as written. Ours: the parameter order.
        ours = [p for p in sig.params if p in written]
        swapped = [(p, q) for i, p in enumerate(written) for q in written[i + 1:]
                   if sig.params.index(q) < sig.params.index(p)]
        if any(not _is_constant(given[p]) and not _is_constant(given[q]) for p, q in swapped):
            order = ", ".join(f"{p}=..." for p in ours)
            return no("aot/keyword",
                      f"the keyword arguments of the call of {shown} are not written in the order of its "
                      f"parameters: CPython evaluates them as written, an AOT program in parameter order "
                      f"(write `{order}`, or bind the values to names first)")
        return [given[p] for p in sig.params]

    def needs(self, call: ast.Call, sig: _Sig) -> bool:
        return bool(call.keywords) or len(call.args) < len(sig.params)

    def rewrite_call(self, call: ast.Call) -> None:
        if any(isinstance(a, ast.Starred) for a in call.args) or any(k.arg is None for k in call.keywords):
            return                          # (`*args`, `**kwargs`: the program check refuses them)
        f = call.func
        if isinstance(f, ast.Name):
            sig = self.inits.get(f.id) if f.id in self.classes else self.functions.get(f.id)
            if sig is None or not sig.plain or not self.needs(call, sig):
                return
            args = self.positional(call, sig, True)
            if args is not None:
                call.args, call.keywords = args, []
            return

    def rewrite_self_calls(self) -> None:
        """`self.m(...)` in a method of the class that defines `m`: the receiver's class is known here."""
        for c in self.class_nodes:
            for m in c.body:
                if not isinstance(m, ast.FunctionDef) or not m.args.args:
                    continue
                me = m.args.args[0].arg
                if any(isinstance(n, ast.Name) and n.id == me and isinstance(n.ctx, ast.Store) for n in ast.walk(m)):
                    continue                # (`self` rebound: not this pass's business)
                for n in ast.walk(m):
                    if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) \
                            and isinstance(n.func.value, ast.Name) and n.func.value.id == me:
                        sig = self.methods.get(f"{c.name}.{n.func.attr}")
                        if sig is None or not sig.plain or not self.needs(n, sig) or self.starred(n):
                            continue
                        args = self.positional(n, sig, True)
                        if args is not None:
                            n.args, n.keywords = args, []

    def fill_thread_args(self) -> None:
        """`Thread(target=f, args=(a, b))`: the new thread calls `f(a, b)`, so the tuple is completed with `f`'s
        defaults, as a call of `f` is."""
        for n in ast.walk(self.tree):
            if not isinstance(n, ast.Call):
                continue
            kw = {k.arg: k.value for k in n.keywords if k.arg is not None}
            target, args = kw.get("target"), kw.get("args")
            if not (isinstance(target, ast.Name) and target.id in self.functions and "target" in kw):
                continue
            sig = self.functions[target.id]
            if not sig.plain or not sig.defaults:
                continue
            if args is None:
                args = ast.copy_location(ast.Tuple(elts=[], ctx=ast.Load()), n)
                n.keywords.append(ast.keyword(arg="args", value=args))
            if not isinstance(args, ast.Tuple) or any(isinstance(e, ast.Starred) for e in args.elts):
                continue
            for p in sig.params[len(args.elts):]:
                if p not in sig.defaults:
                    break                   # (a missing argument: aot/thread-args reports it)
                d = ast.copy_location(copy.deepcopy(sig.defaults[p]), args)
                ast.fix_missing_locations(d)
                args.elts.append(d)

    @staticmethod
    def starred(call: ast.Call) -> bool:
        return any(isinstance(a, ast.Starred) for a in call.args) or any(k.arg is None for k in call.keywords)

    def run(self) -> list[Finding]:
        SIGS.clear()
        sigs = self.all_sigs()
        names = {owner.rsplit(".", 1)[1] for owner in self.methods}
        any_default = any(s.defaults for s in sigs)
        known = set(self.functions) | self.classes
        any_keyword = any(
            isinstance(n, ast.Call) and n.keywords and (
                (isinstance(n.func, ast.Name) and n.func.id in known)
                or (isinstance(n.func, ast.Attribute) and n.func.attr in names))
            for n in ast.walk(self.tree))
        if not any_default and not any_keyword:
            return []                       # (a module with neither is left untouched)
        self.check_defaults()
        for n in ast.walk(self.tree):
            if isinstance(n, ast.Call):
                self.rewrite_call(n)
        self.rewrite_self_calls()
        self.fill_thread_args()
        for s in sigs:
            if s.plain:
                s.node.args.defaults = []
        SIGS.update({owner: s for owner, s in self.methods.items() if s.plain})
        SIGS.update({name: s for name, s in self.functions.items() if s.plain})     # (calls a later pass writes)
        return self.findings


def desugar(tree: ast.Module) -> list[Finding]:
    """Rewrite the calls of `tree` to positional arguments and remove the defaults (module docstring). Returns the
    refusals. A module with no default and no keyword call of its own functions is left untouched."""
    return _Pass(tree).run()


def method_args(call: ast.Call, owner: str) -> str | None:
    """`call` is a call of the method `owner` ("C.m"), or of the function `owner`, of the module `desugar` last read:
    rewrite it in place to positional arguments, defaults filled. Returns the reason when it cannot be (what `desugar` would report), None
    when the call is rewritten or needs nothing."""
    sig = SIGS.get(owner)
    if sig is None or _Pass.starred(call):
        return None
    if not call.keywords and len(call.args) >= len(sig.params):
        return None
    probe = _Pass.__new__(_Pass)
    probe.findings = []
    args = probe.positional(call, sig, True)
    if args is None:
        return probe.findings[0][3] if probe.findings else None
    call.args, call.keywords = args, []
    return None
