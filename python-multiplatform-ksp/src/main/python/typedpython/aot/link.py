"""Programs of several modules: the source link (#699, part of #443, design section 3; agent proposal, the approach
approved by the leader 2026-12-23, not owner-confirmed).

`link(entry)` joins the entry module and the sibling modules it imports into one source, which the rest of the AOT mode
compiles as it compiles any program of one module. A module that imports no sibling is not touched (None).

* The modules come in the order CPython finishes running their bodies: depth first, at the first import, each once, the
  entry last. A body only binds functions, classes and constants (`program.analyze` refuses anything else), so nothing else of
  the order can be seen.
* Every top-level name of a module other than the entry gets a private spelling, `tpm<length>_<module>_<name>`, and
  every use of it (`m.f`, or a name bound by `from m import f as g`) becomes that spelling, on the text, in place: a
  line stays a line, so `Linked.locate` maps a joined line to its file and line. `shown` gives the original back, for
  diagnostics and for what the program prints (test_aot_shown_names.py lists those places).
* Names are resolved as Python does: a parameter or a local hides a module's name. A name that is bound nowhere in its
  own module is refused here, since joined it could find another module's import.
* `__name__` in an imported module is that module's name. Its `if __name__ == "__main__":` block is not run by an
  import, and is dropped.
* A library (`aot-lib`) is linked the same way; it exports functions of the entry module only.

Refused, each with its reason: an import cycle (direct or not, or through the entry), assigning to another module's name, a module used as a value, `import *`, a relative import, a package,
an import of a name the module does not have, a use at module level before the import that binds it.
"""
from __future__ import annotations

import ast
import builtins
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

from typedpython import frontend
from typedpython.aotcheck import PROVIDED_MODULES, Finding

_PRIVATE = re.compile(r"tpm(\d+)_")
_LINE = re.compile(r"\bline (\d+)")
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


def private(module: str, name: str) -> str:
    return f"tpm{len(module)}_{module}_{name}"


def owner(name: str) -> str | None:
    """The module of a private spelling; None for a name of the entry module."""
    m = _PRIVATE.match(name)
    return name[m.end():m.end() + int(m.group(1))] if m is not None else None


def shown(name: str, module: str | None = None, qualified: bool = True) -> str:
    """`name`, or any text that holds private spellings, with the original names: `m.f`, or `f` in the module `module`
    and with `qualified` False."""
    out, at = [], 0
    while (m := _PRIVATE.search(name, at)) is not None:
        end = m.end() + int(m.group(1))
        owner = name[m.end():end]
        out.append(name[at:m.start()])
        if len(owner) == int(m.group(1)) and name[end:end + 1] == "_":
            out.append(f"{owner}." if qualified and owner != module else "")
            at = end + 1
        else:
            out.append(m.group())
            at = m.end()
    return "".join(out) + name[at:]


@dataclass
class _Module:
    name: str
    path: Path
    source: str
    tree: ast.Module
    entry: bool
    # name -> what it is: ("own", spelling), ("module", name of a sibling), ("kept", the import's text)
    table: dict[str, tuple[str, str]] = field(default_factory=dict)
    line_of: dict[str, int] = field(default_factory=dict)       # the module-level line that binds the name
    edits: list[tuple[int, int, int, str]] = field(default_factory=list)      # (line, start, end (bytes), text)
    blank: list[ast.stmt] = field(default_factory=list)


@dataclass
class Linked:
    source: str
    findings: list[Finding]
    lines: list[tuple[str, int]] = field(default_factory=list)       # joined line - 1 -> (file name, line)
    modules: tuple[str, ...] = ()                                    # the names of the modules, when there are several
    declared: dict[tuple[str, str], str] = field(default_factory=dict)   # (joined hierarchy, field) -> the class that declares it

    def locate(self, line: int) -> tuple[str, int]:
        return self.lines[min(max(line, 1), len(self.lines)) - 1] if self.lines else ("", line)

    def original(self, f: Finding) -> Finding:
        """A finding on the joined source as one on the user's files."""
        path, line = self.locate(f.line)
        module = path.removesuffix(".py")

        def at(m: re.Match[str]) -> str:
            other, n = self.locate(int(m.group(1)))
            return f"line {n}" if other == path else f"line {n} of {other}"
        return Finding(path, line, f.kind, f.tier, f.rule, shown(f.name, module), shown(_LINE.sub(at, f.message), module),
                       None if f.function is None else shown(f.function, module))

    def report(self, text: str) -> str:
        """The text of a diagnostic (`--explain-lists`, `--explain-alloc`, `--report`) with the user's names and lines: a
        line of it may start with `function:line`, and `line N` is said of the entry module unless a file is named."""
        entry = self.lines[0][0]

        def at(m: re.Match[str]) -> str:
            path, n = self.locate(int(m.group(1)))
            return f"line {n}" if path == entry else f"line {n} of {path}"
        text = _LINE.sub(at, text)
        return shown(re.sub(r"(?m)^([\w.]+):(\d+) ", lambda m: f"{m.group(1)}:{self.locate(int(m.group(2)))[1]} ", text))


class _Refused(Exception):
    def __init__(self, module: _Module, line: int, rule: str, name: str, message: str) -> None:
        super().__init__(message)
        self.finding = Finding(module.path.name, line, "error", None, rule, name, message, None)


def _siblings(tree: ast.Module, root: Path) -> list[tuple[ast.stmt, str]]:
    """The module-level imports of modules beside the entry, in order, one entry per module named."""
    out = []
    for s in tree.body:
        names = [a.name for a in s.names] if isinstance(s, ast.Import) else \
            [s.module] if isinstance(s, ast.ImportFrom) and s.level == 0 and s.module else []
        for n in names:
            top = n.split(".")[0]
            if top not in PROVIDED_MODULES and top != "typedpython" \
                    and ((root / f"{top}.py").is_file() or (root / top / "__init__.py").is_file()):
                out.append((s, n))
    return out


def _parse(path: Path, name: str, entry: bool) -> _Module:
    source = path.read_text(encoding="utf-8")
    try:
        tree = ast.parse(source, filename=str(path))
    except SyntaxError as e:
        raise _Refused(_Module(name, path, source, ast.Module([], []), entry), e.lineno or 1, "aot/syntax", "SyntaxError",
                       f"the module does not parse ({e.msg})") from None
    return _Module(name, path, source, tree, entry)


def _load(entry: _Module) -> list[_Module]:
    """The modules in the order their bodies finish, the entry last."""
    root = entry.path.parent
    done: dict[str, _Module] = {}
    order: list[_Module] = []
    stack: list[_Module] = []

    def visit(m: _Module) -> None:
        stack.append(m)
        for s, name in _siblings(m.tree, root):
            if "." in name or not (root / f"{name}.py").is_file():
                raise _Refused(m, s.lineno, "aot/import", name, f"`{name}` is in a package; a program is the entry module "
                               "and the modules beside it")
            if name in sys.stdlib_module_names:
                raise _Refused(m, s.lineno, "aot/import", name, f"`{name}.py` has the name of a standard library module, "
                               "and which of the two CPython imports depends on what is loaded already: rename it")
            chain = [x.name for x in stack]
            if name in chain:
                cycle = " -> ".join([*chain[chain.index(name):], name])
                raise _Refused(m, s.lineno, "aot/import-cycle", name, f"the modules import each other ({cycle}): what a "
                               "name is then depends on how far each body has run")
            if name not in done:
                visit(_parse(root / f"{name}.py", name, False))
        stack.pop()
        done[m.name] = m
        order.append(m)

    visit(entry)
    return order


def _bound(node: ast.AST) -> set[str]:
    """The names the scope of `node` (a function, a class or a comprehension) binds."""
    names: set[str] = set()
    todo: list[ast.AST] = []
    if isinstance(node, _FUNCTIONS):
        a = node.args
        names |= {x.arg for x in (*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg) if x is not None}
        todo += node.body if isinstance(node.body, list) else [node.body]
    elif isinstance(node, _COMPREHENSIONS):
        return {n.id for g in node.generators for n in ast.walk(g.target) if isinstance(n, ast.Name)}
    else:
        todo += node.body                                                   # type: ignore[attr-defined]
    outer: set[str] = set()
    while todo:
        n = todo.pop()
        if isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load):
            names.add(n.id)
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(n.name)
            todo += n.decorator_list
            continue
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            names |= {(a.asname or a.name).split(".")[0] for a in n.names}
        elif isinstance(n, ast.ExceptHandler) and n.name:
            names.add(n.name)
        elif isinstance(n, (ast.MatchAs, ast.MatchStar)) and n.name:
            names.add(n.name)
        elif isinstance(n, ast.MatchMapping) and n.rest:
            names.add(n.rest)
        elif isinstance(n, ast.Global):
            outer |= set(n.names)
        elif isinstance(n, ast.Lambda):
            continue
        elif isinstance(n, _COMPREHENSIONS):
            # (its targets are its own; a `:=` inside binds here)
            todo += [x.target for x in ast.walk(n) if isinstance(x, ast.NamedExpr)]
            continue
        todo += ast.iter_child_nodes(n)
    return names - outer


class _Linker:
    def __init__(self, modules: list[_Module]) -> None:
        self.modules = {m.name: m for m in modules}
        self.kept: dict[str, str] = {}          # the text of an import left in the joined source -> its module
        for m in modules:
            self.collect(m)
        self.check_kept(modules)
        for m in modules:
            self.resolve(m)

    # -- what each module binds

    def collect(self, m: _Module) -> None:
        lines: dict[int, ast.stmt] = {}
        for i, s in enumerate(m.tree.body):
            if s.lineno in lines and (isinstance(s, (ast.Import, ast.ImportFrom))
                                      or isinstance(lines[s.lineno], (ast.Import, ast.ImportFrom))):
                raise _Refused(m, s.lineno, "aot/import", "import", "an import shares its line with another statement: put "
                               "each on a line of its own")
            for k in range(s.lineno, (s.end_lineno or s.lineno) + 1):
                lines[k] = s
            if (i == 0 and isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant) and isinstance(s.value.value, str)
                    or not m.entry and frontend.is_main_guard(s)):
                m.blank.append(s)                   # (the docstring of any module: it would stand inside the joined source)
                continue
            if isinstance(s, ast.Import):
                self.collect_import(m, s)
            elif isinstance(s, ast.ImportFrom):
                self.collect_from(m, s)
            elif isinstance(s, (ast.FunctionDef, ast.ClassDef, ast.AsyncFunctionDef)):
                self.bind(m, s.name, ("own", s.name if m.entry else private(m.name, s.name)), s.lineno)
            elif isinstance(s, (ast.Assign, ast.AnnAssign)):
                for t in (s.targets if isinstance(s, ast.Assign) else [s.target]):
                    for n in ast.walk(t):
                        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                            self.bind(m, n.id, ("own", n.id if m.entry else private(m.name, n.id)), s.lineno)
            elif m.entry and isinstance(s, (ast.If, ast.For, ast.While, ast.With, ast.Try)):
                # The block of the program itself: what its statements bind is a name of the module from this line on.
                imported = {(a.asname or a.name).split(".")[0] for n in ast.walk(s) if isinstance(n, (ast.Import, ast.ImportFrom))
                            for a in n.names}
                for name in sorted(_bound(ast.Module([s], [])) - imported):
                    self.bind(m, name, ("own", name), s.lineno)

    def bind(self, m: _Module, name: str, what: tuple[str, str], line: int) -> None:
        if name in m.table and "own" in (m.table[name][0], what[0]) and m.table[name] != what:
            raise _Refused(m, line, "aot/redefinition", name, f"`{name}` is bound twice in the module (first at line "
                           f"{m.line_of[name]}), once by an import: a name of a program of several modules has one meaning")
        if name in m.table and m.table[name] != what:
            raise _Refused(m, line, "aot/redefinition", name, f"`{name}` is imported twice, from different places")
        m.table[name] = what
        m.line_of.setdefault(name, line)

    def collect_import(self, m: _Module, s: ast.Import) -> None:
        ours = [a for a in s.names if a.name in self.modules]
        if not ours:
            self.keep(m, s, {(a.asname or a.name).split(".")[0] for a in s.names})
            return
        if len(ours) != len(s.names):
            raise _Refused(m, s.lineno, "aot/import", ast.unparse(s), "one import statement names a module of the program "
                           "and another module: write two statements")
        for a in ours:
            self.bind(m, a.asname or a.name, ("module", a.name), s.lineno)
        m.blank.append(s)

    def collect_from(self, m: _Module, s: ast.ImportFrom) -> None:
        if s.level:
            raise _Refused(m, s.lineno, "aot/import", "." * s.level + (s.module or ""), "a relative import needs a package; "
                           "a program is the entry module and the modules beside it")
        if s.module not in self.modules:
            self.keep(m, s, {a.asname or a.name for a in s.names})
            return
        source = self.modules[s.module]
        for a in s.names:
            if a.name == "*":
                raise _Refused(m, s.lineno, "aot/import", s.module, f"`from {s.module} import *` binds names that are not "
                               "written: import them by name")
            what = source.table.get(a.name)
            if what is None or what[0] == "kept":
                raise _Refused(m, s.lineno, "aot/import", a.name, f"`{s.module}` defines no function, class or constant "
                               f"`{a.name}`")
            self.bind(m, a.asname or a.name, what, s.lineno)
        m.blank.append(s)

    def keep(self, m: _Module, s: ast.Import | ast.ImportFrom, names: set[str]) -> None:
        """An import that is not of the program: left in the joined source once, for `program.analyze` to judge."""
        text = ast.unparse(s)
        for n in names:
            self.bind(m, n, ("kept", text), s.lineno)
        if text in self.kept:
            m.blank.append(s)
        self.kept.setdefault(text, m.name)

    def check_kept(self, modules: list[_Module]) -> None:
        """A name an import of one module binds is, in the joined source, seen by every other one."""
        kept = {n: (what, m) for m in modules for n, what in m.table.items() if what[0] == "kept"}
        for m in modules:
            for n in ast.walk(m.tree):
                name = n.id if isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load) else \
                    n.arg if isinstance(n, ast.arg) else n.name if isinstance(n, (ast.FunctionDef, ast.ClassDef)) else None
                if name in kept and m.table.get(name) != kept[name][0] \
                        and not (m.table.get(name, ("",))[0] == "own" and not m.entry):
                    raise _Refused(m, getattr(n, "lineno", 1), "aot/import", name, f"`{name}` is the name of an import of "
                                   f"`{kept[name][1].path.name}` too (`{kept[name][0][1]}`): rename one of them")
            for name, what in m.table.items():
                if name in kept and what[0] == "kept" and what != kept[name][0]:
                    raise _Refused(m, m.line_of[name], "aot/import", name, f"`{name}` is a different import in "
                                   f"`{kept[name][1].path.name}` (`{kept[name][0][1]}`): rename one of them")

    # -- the uses

    def resolve(self, m: _Module) -> None:
        dropped = {id(s) for s in m.blank}
        for n in ast.walk(m.tree):
            spelled = n.id if isinstance(n, ast.Name) else n.arg if isinstance(n, ast.arg) else \
                n.name if isinstance(n, (ast.FunctionDef, ast.ClassDef)) else ""
            if _PRIVATE.match(spelled or ""):
                raise _Refused(m, getattr(n, "lineno", 1), "aot/reserved", spelled, f"`{spelled}`: names that start with "
                               "`tpm`, a number and `_` are reserved for the names of imported modules")
        for s in m.tree.body:
            if id(s) in dropped or isinstance(s, (ast.Import, ast.ImportFrom)):
                continue
            self.visit(m, s, [], s.lineno)

    def visit(self, m: _Module, node: ast.AST, scopes: list[set[str]], now: int | None) -> None:
        """`scopes`: the names of the enclosing functions and comprehensions. `now`: the line of the module-level
        statement that evaluates `node` while the module body runs; None inside a function."""
        go = lambda ns, sc=scopes, at=now: [self.visit(m, n, sc, at) for n in ns if n is not None]     # noqa: E731
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not scopes and not m.entry and node.name in m.table:
                self.rename_def(m, node)
            a = node.args
            go([*node.decorator_list, *a.defaults, *a.kw_defaults])
            for x in (*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg):
                if x is not None and x.annotation is not None:
                    self.annotation(m, x.annotation, scopes, now)
            if node.returns is not None:
                self.annotation(m, node.returns, scopes, now)
            go(node.body, [*[s for s in scopes if not isinstance(s, _ClassScope)], _bound(node)], None)
        elif isinstance(node, ast.Lambda):
            go([*node.args.defaults, *node.args.kw_defaults])
            go([node.body], [*[s for s in scopes if not isinstance(s, _ClassScope)], _bound(node)], None)
        elif isinstance(node, ast.ClassDef):
            if not scopes and not m.entry and node.name in m.table:
                self.rename_def(m, node)
            go([*node.decorator_list, *node.bases, *[k.value for k in node.keywords]])
            go(node.body, [*scopes, _ClassScope(_bound(node))])
        elif isinstance(node, _COMPREHENSIONS):
            first, inner = node.generators[0], [*scopes, _bound(node)]
            go([first.iter])
            go([first.target, *first.ifs, *node.generators[1:]], inner)
            go([node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt], inner)
        elif isinstance(node, ast.AnnAssign):
            self.annotation(m, node.annotation, scopes, now)
            go([node.target, node.value])
        elif isinstance(node, ast.JoinedStr):
            before = len(m.edits)
            go(node.values)
            if len(m.edits) != before:
                self.debug_text(m, node, m.edits[before:])
        elif isinstance(node, ast.Global):
            for n in node.names:
                if m.table.get(n, ("",))[0] != "" and not (m.entry and m.table[n][0] == "own"):
                    raise _Refused(m, node.lineno, "aot/global", n, f"`global {n}`: a program of several modules does not "
                                   "assign a module's names after its body")
        elif isinstance(node, ast.Attribute):
            self.attribute(m, node, scopes, now)
        elif isinstance(node, ast.Name):
            self.name(m, node, scopes, now)
        else:
            go(ast.iter_child_nodes(node))

    def lookup(self, m: _Module, name: str, scopes: list[set[str]]) -> tuple[str, str] | None:
        return None if any(name in s for s in scopes) else m.table.get(name)

    def name(self, m: _Module, node: ast.Name, scopes: list[set[str]], now: int | None) -> None:
        if any(node.id in s for s in scopes):
            return
        what = m.table.get(node.id)
        if what is None:
            if node.id == "__name__" and not m.entry:
                self.replace(m, node, f"'{m.name}'")
            elif not hasattr(builtins, node.id) and not (node.id.startswith("__") and node.id.endswith("__")):
                raise _Refused(m, node.lineno, "aot/global", node.id, f"`{node.id}` is not defined in the module "
                               f"`{m.name}`")
            return
        if what[0] == "kept":
            return
        if what[0] == "module":
            raise _Refused(m, node.lineno, "aot/import", node.id, f"the module `{what[1]}` is used as a value: a program "
                           f"reads its names (`{node.id}.name`)")
        self.bound_yet(m, node, node.id, now)
        if what[1] != node.id:
            self.replace(m, node, what[1])

    def bound_yet(self, m: _Module, node: ast.expr, name: str, now: int | None) -> None:
        if now is not None and isinstance(node.ctx, ast.Load) and m.line_of[name] > now:       # type: ignore[attr-defined]
            raise _Refused(m, node.lineno, "aot/global", name, f"`{name}` is used while the module body runs, before line "
                           f"{m.line_of[name]} binds it")

    def attribute(self, m: _Module, node: ast.Attribute, scopes: list[set[str]], now: int | None) -> None:
        # the longest `a.b.c` whose parts are modules but the last: `m.f`, or `m.n.f` when `m` imports `n`
        what = self.module_path(m, node.value, scopes)
        if what is None:
            self.visit(m, node.value, scopes, now)
            return
        spelled = ast.unparse(node)
        base = node.value
        while isinstance(base, ast.Attribute):
            base = base.value
        self.bound_yet(m, base, base.id, now)                               # type: ignore[attr-defined]
        if not isinstance(node.ctx, ast.Load):
            raise _Refused(m, node.lineno, "aot/global", spelled, f"`{spelled}`: a program does not assign or delete a name "
                           "of another module")
        if node.attr == "__name__":
            self.replace(m, node, f"'{what}'")
            return
        found = self.modules[what].table.get(node.attr)
        if found is None or found[0] == "kept":
            raise _Refused(m, node.lineno, "aot/import", spelled, f"`{what}` defines no function, class or constant `{node.attr}`")
        if found[0] == "module":
            raise _Refused(m, node.lineno, "aot/import", spelled, f"the module `{found[1]}` is used as a value: a program "
                           f"reads its names (`{spelled}.name`)")
        self.replace(m, node, found[1])

    def module_path(self, m: _Module, e: ast.expr, scopes: list[set[str]]) -> str | None:
        if isinstance(e, ast.Name):
            what = self.lookup(m, e.id, scopes)
        elif isinstance(e, ast.Attribute) and (outer := self.module_path(m, e.value, scopes)) is not None:
            what = self.modules[outer].table.get(e.attr)
        else:
            return None
        return what[1] if what is not None and what[0] == "module" else None

    def annotation(self, m: _Module, node: ast.expr, scopes: list[set[str]], now: int | None) -> None:
        for n in ast.walk(node):
            if isinstance(n, ast.Constant) and isinstance(n.value, str):
                self.quoted(m, n, scopes)
        self.visit(m, node, scopes, now)

    def quoted(self, m: _Module, node: ast.Constant, scopes: list[set[str]]) -> None:
        """An annotation written as a string (`"Node | None"`): the names in it are edited as if it had no quotes."""
        try:
            inside = ast.parse(node.value, mode="eval")
        except SyntaxError:
            return                                  # (not a type: the passes after this one say so)
        text = _lines(m.source)[node.lineno - 1].encode()[node.col_offset:node.end_col_offset]
        plain = node.lineno == node.end_lineno and len(text) == len(node.value.encode()) + 2 \
            and text[1:-1] == node.value.encode()
        before = len(m.edits)
        self.visit(m, inside.body, scopes, None)    # (never evaluated: no name has to be bound yet)
        made, m.edits[before:] = m.edits[before:], []
        if made and not plain:
            raise _Refused(m, node.lineno, "aot/import", node.value, f"the annotation {node.value!r} names something of a "
                           "module and is not a plain string on one line: write it without quotes")
        m.edits += [(node.lineno, node.col_offset + 1 + a, node.col_offset + 1 + b, new) for _, a, b, new in made]

    # -- the text

    def replace(self, m: _Module, node: ast.expr, text: str) -> None:
        if node.lineno != node.end_lineno:
            raise _Refused(m, node.lineno, "aot/import", ast.unparse(node), f"`{ast.unparse(node)}` is written over several "
                           "lines: put it on one")
        m.edits.append((node.lineno, node.col_offset, node.end_col_offset or 0, text))

    def rename_def(self, m: _Module, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> None:
        line = _lines(m.source)[node.lineno - 1].encode()
        found = re.compile(rb"(?:(?:async\s+)?def|class)\s+").match(line, node.col_offset)
        name = node.name.encode()
        if found is None or line[found.end():found.end() + len(name)] != name:
            raise _Refused(m, node.lineno, "aot/import", node.name, f"the header of `{node.name}` is written over several "
                           "lines before its name: put the keyword and the name on one")
        m.edits.append((node.lineno, found.end(), found.end() + len(name), m.table[node.name][1]))

    def debug_text(self, m: _Module, node: ast.JoinedStr, edits: list[tuple[int, int, int, str]]) -> None:
        """`f"{m.K=}"` prints the text of its expression, which an edit would change."""
        lines = _lines(m.source)
        for v in ast.walk(node):
            if not isinstance(v, ast.FormattedValue):
                continue
            e = v.value
            after = lines[(e.end_lineno or 1) - 1].encode()[e.end_col_offset:].lstrip(b" \t)")
            inside = any((e.lineno, e.col_offset) <= (ln, a) and (ln, b) <= (e.end_lineno, e.end_col_offset)
                         for ln, a, b, _ in edits)
            if inside and after.startswith(b"=") and not after.startswith(b"=="):
                raise _Refused(m, e.lineno, "aot/import", ast.unparse(e), f"`{{{ast.unparse(e)}=}}` prints the text of an "
                               "expression that names something of an imported module: write the text and the value apart")


class _ClassScope(set):
    """The names of a class body, which its methods do not see."""


def _lines(source: str) -> list[str]:
    """The lines as `ast` counts them (`str.splitlines` also splits at a form feed and others)."""
    return re.split(r"\r\n|\r|\n", source)


def _text(m: _Module) -> list[str]:
    lines = [x.encode() for x in _lines(m.source)]
    for line, a, b, text in sorted(m.edits, reverse=True):
        lines[line - 1] = lines[line - 1][:a] + text.encode() + lines[line - 1][b:]
    for s in m.blank:
        for i in range(s.lineno, (s.end_lineno or s.lineno) + 1):
            lines[i - 1] = b""
    return [x.decode() for x in lines]


def link(entry: Path) -> Linked | None:
    """The program of the entry module `entry` as one source, or None when it imports no module beside it."""
    entry = Path(entry).resolve()
    try:
        first = _parse(entry, entry.stem, True)
    except _Refused:
        return None                                 # (`program.analyze` reports it)
    if not _siblings(first.tree, entry.parent):
        return None
    try:
        modules = _load(first)
        _Linker(modules)
    except _Refused as e:
        return Linked("", [e.finding])
    text = [""]                                     # line 1 is no module's: what is said of the whole program is said at
    where = [(entry.name, 1)]                       # line 1 (`aot/entry`, `aot/export`), and means the entry module
    for m in modules:
        own = _text(m)
        text += own
        where += [(m.path.name, i + 1) for i in range(len(own))]
    return Linked("\n".join(text), [], where, tuple(m.name for m in modules))
