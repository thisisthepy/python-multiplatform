"""IR to C for the AOT mode (SPEC N-17, #448, #451; agent proposal, not owner-confirmed).

Input: the verified IR of the front end's AOT mode (`frontend.lower(path, aot=True)`,
`verify.verify(m, aot=True)`, `ir.py`). Output: one C translation unit that includes `runtime/tp_aot.h`
and nothing else (no interpreter header, no interpreter API).

The calling convention: a function returns `int` (0 ok, -1 an exception is recorded in `tpa_exc`) and
writes its result through an out pointer (one per element of a returned tuple), as the default mode's
impl functions do, without the deopt code 1: nothing in an AOT build can deopt, so an operation that could
(an int operation the IR does not mark as proved to stay inside 64 bits) is a compile error instead (rule
`aot/int-unproven`).

Lists (agent proposal, not owner-confirmed; design note 4.1, 6.2, 6.3). A `list[float]` / `list[int]` is a
pointer to a counted native array (`tpa_f64_list`, `tpa_i64_list`), non-atomic count. Rules:
  * a creation (`[a, b]`, `[v] * n`, `list(range(n))`, `a[:]`) and a call that returns a list give a
    fresh list with count 1, which the receiver owns;
  * a list parameter is borrowed: the caller keeps it alive for the call, and it is the caller's own
    list, so two parameters may be one list;
  * binding a list name to a local (`b = a`) adds an owner; rebinding a local releases the old list
    after the new one is held; a returned list is a new reference (a local's own is retained, so the
    release below is uniform);
  * every function leaves through ONE cleanup point (`tp_cleanup`): every exit, a `return` in the
    middle, the end of the body and each failing operation (`goto tp_cleanup` with `rc = -1`), releases
    every list local, so an uncaught exception reaching `main` leaves nothing allocated.
  An array-valued temporary (a creation or a call result) is never live across an operation that can
  fail: it is created, then stored or returned at once, so it needs no release of its own.

A `list[int]` is RAW (`tpa_i64_list`, elements `int64_t`, everything above) or BIG-CAPABLE (`tpa_int_list`, elements
`tpa_int`), decided per group of names by `aot/rep.py` (#465; leader decision 2026-11-16, not owner-confirmed). A
big-capable list is the same counted heap object: a creation retains each element it takes, an element read is a new
reference (into a TAGGED slot), an element store takes the new element and releases the old one, and the release of the
list releases every element and then frees it, at the same cleanup point. A raw list generates exactly what it did.

Ints (#462; design decision D1 (a), representation approved by the leader on 2026-11-16, not owner-confirmed; the
rest agent proposal, not owner-confirmed). An int is RAW (`int64_t`, as above) or TAGGED (`tpa_int` of
runtime/tp_aot_int.h), decided per program by `aot/rep.py`. A TAGGED value is an owned reference with the lifetime of a
list: a local is released at the function's cleanup point and when it is rebound (`tpa_int_set`), a parameter is
borrowed (a parameter the body assigns is copied into an owned local at entry), a returned value is a new reference
the caller owns. A TAGGED temporary is a slot of the function, empty (`TPA_INT_ZERO`) until written, cleared before each
write (so a loop reuses it) and released at the cleanup point; an operation writes its slot only on success, so the
cleanup point never releases a dangling word. A RAW expression generates exactly what it generated before this step: a
program whose ints are all proved is byte-identical to the output of the previous step and does not include the
big-integer header. In strict mode (`--strict-int`, `strict_int=True`) nothing is TAGGED and an operation that is not
proved is the finding `aot/int-unproven`, as before.

Every node the emitter cannot give CPython's exact result for is a finding, never an approximation.
"""
from __future__ import annotations

import ast
import contextlib
import dataclasses
import functools
import re

from typedpython import aotextern, aotweak, ir, optionals, resume
from typedpython.aot import alloc as alloc_mod
from typedpython.aot import classes as classes_mod
from typedpython.aot import escape as escape_mod
from typedpython.aot import delplan, link
from typedpython.aot import outline as outline_mod
from typedpython.aot import rep as rep_mod
from typedpython.aot import unicode as unicode_mod
from typedpython.aot.alloc import AllocPlan
from typedpython.aot.program import MAIN, Program
from typedpython.aot.rep import RAW, RETURNED, TAGGED
from typedpython.aotcheck import Finding
from typedpython.extern import element_message, overflow_message, result_message, silent_message
from typedpython.aotthreads import QUEUE_EXC_NAMES
from typedpython.aotwith import EXIT as EXIT_WITH, HIDDEN as HIDDEN_WITH
from typedpython.ir import Type

CTYPE = {Type.I64: "int64_t", Type.F64: "double", Type.BOOL: "int"}
# tier T1d: the methods of a queue class the emitter writes (aotthreads.py `_Q_NATIVES`)
_QMON = frozenset({"_tp_mon_new", "_tp_enter", "_tp_leave", "_tp_wait", "_tp_wait_s", "_tp_notify", "_tp_notify_all", "_tp_now",
                   "_tp_sq_timeout", "_tp_notify_n"})
# a native list type -> (the runtime's name for it, its element's C type, its element type)
LIST = {Type.F64_ARRAY: ("f64", "double", Type.F64), Type.I64_ARRAY: ("i64", "int64_t", Type.I64),
        Type.BOOL_ARRAY: ("i64", "int64_t", Type.BOOL)}     # (tier S2c: a list[bool] holds 0 and 1 in an i64 list)
FAIL = "{ rc = -1; goto tp_cleanup; }"
_NAT = ("lock", "thread", "event", "queue", "cond", aotweak.NATIVE)      # tier T1a (T1c: event, T1d: queue): the native classes whose objects hold the
#                                                 runtime's block (`nat`)
STR_LISTS = (Type.STR_LIST, Type.STR_OPT_LIST, Type.BYTES_LIST)     # (#443 S2: list[bytes], kind-1 items)
TUPLE_LISTS = (Type.I64_ARRAY, Type.F64_ARRAY, Type.BOOL_ARRAY, Type.STR_LIST)   # #443 S2: list elements of a returned tuple     # the `tpa_str_list` types: list[str] (S1b), list[str | None] (S2a)
# tier S2b: the runtime's key and value kinds of a dict (runtime/tp_aot_dict.h). An int is held TAGGED (any int); a bool
# dict holds the words 0 and 1, every key marked a bool.
DICT_KK = {Type.I64: "TPA_DK_INT", Type.STR: "TPA_DK_STR", Type.BOOL: "TPA_DK_I64",
           Type.BYTES: "(TPA_DK_STR | TPA_D_BYTES)"}           # (#443 S2: held as a str, printed as bytes)
DICT_VK = {Type.BYTES: "(TPA_DV_STR | TPA_D_BYTES)", Type.I64: "TPA_DV_INT", Type.F64: "TPA_DV_F64", Type.BOOL: "TPA_DV_BOOL", Type.STR: "TPA_DV_STR",
           Type.STR_OPT: "TPA_DV_STR", Type.DICT: "TPA_DV_DICT", Type.NONE: "TPA_DV_BOOL"}   # (NONE: a set, every
#                                                                                           value 1, never read)


# the kinds of list the runtime has: `f64`, `i64` (a raw `list[int]`) and `int` (a big-capable `list[int]`: tagged
# elements, tp_aot_int.h `tpa_int_list`)
LIST_C = {"f64": "tpa_f64_list", "i64": "tpa_i64_list", "int": "tpa_int_list"}


# tier S2c: a list of lists' rows: (C type, the retain / release wrapper stem, the repr and comparison suffix)
ROWS_C = {Type.LIST_LIST: ("tpa_int_list", "tpa_int_list", "int"), Type.F64_LIST_LIST: ("tpa_f64_list", "tpa_f64_list", "f64"),
          Type.STR_LIST_LIST: ("tpa_str_list", "tpa_str_list", "str"),
          Type.STR_OPT_LIST_LIST: ("tpa_str_list", "tpa_str_list", "str_opt")}  # (no row comparison: verify refuses it)


def list_ptr(kind: str) -> str:
    return f"{LIST_C[kind]} *"


def lfn(kind: str, op: str) -> str:
    """The runtime function `op` (alloc, fill, copy, iota, retain, release) of a list of `kind`."""
    return f"tpa_int_list_{op}" if kind == "int" else f"tpa_{kind}_{op}"
_EXACT_FLOAT = 2**53
_I64_MIN = -2**63

_AST_OP = {
    ir.BinOpKind.ADD: ast.Add, ir.BinOpKind.SUB: ast.Sub, ir.BinOpKind.MUL: ast.Mult,
    ir.BinOpKind.TRUEDIV: ast.Div, ir.BinOpKind.FLOORDIV: ast.FloorDiv, ir.BinOpKind.MOD: ast.Mod,
}
_CMP_CODE = {
    ir.CompareKind.LT: "TPA_LT", ir.CompareKind.LE: "TPA_LE", ir.CompareKind.EQ: "TPA_EQ",
    ir.CompareKind.NE: "TPA_NE", ir.CompareKind.GT: "TPA_GT", ir.CompareKind.GE: "TPA_GE",
}


def mangle(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]", lambda m: f"_x{ord(m.group()):x}_", name)


def _i64(v: int) -> str:
    if v == _I64_MIN:
        return "(-INT64_C(9223372036854775807) - 1)"
    return f"INT64_C({v})" if v >= 0 else f"(-INT64_C({-v}))"


def _unwrap(c: str) -> str:
    """`(a == b)` as `a == b` for an `if (...)`: one pair of outer parentheses, when the first closes at
    the end (clang warns about `if ((a == b))`)."""
    if c.startswith("(") and c.endswith(")"):
        depth = 0
        for i, ch in enumerate(c):
            depth += (ch == "(") - (ch == ")")
            if depth == 0:
                return c[1:-1] if i == len(c) - 1 else c
    return c


def _f64(v: float) -> str:
    if v != v:
        return "NAN"
    if v in (float("inf"), float("-inf")):
        return "HUGE_VAL" if v > 0 else "(-HUGE_VAL)"
    return f"({v!r})"


def _plain_text(text: str) -> bool:
    """Tier S1: may `text` be written as its UTF-8 bytes (`tpa_print_str`)? Unless it holds a surrogate, which
    must go through the str runtime's encoder (surrogateescape or CPython's UnicodeEncodeError)."""
    return not any(0xD800 <= ord(c) <= 0xDFFF for c in text)


def _c_string(text: str) -> tuple[str, int]:
    """A C string literal for the UTF-8 bytes of `text` and their count. Printable ASCII is written as it
    is, anything else (and `"`, `\\`, `?` against trigraphs) as a three-digit octal escape."""
    data = text.encode("utf-8")
    out = []
    for b in data:
        c = chr(b)
        if 0x20 <= b < 0x7F and c not in '"\\?':
            out.append(c)
        else:
            out.append(f"\\{b:03o}")
    return '"' + "".join(out) + '"', len(data)


# --- the position of a finding -------------------------------------------------------------------

def _roots(stmt: ast.stmt) -> list[ast.expr]:
    if isinstance(stmt, (ast.If, ast.While)):
        return [stmt.test]
    if isinstance(stmt, ast.For):
        return [stmt.iter]
    if isinstance(stmt, ast.Assign):
        return [stmt.value, *stmt.targets]                # a target's own index (`count[r - 1] = x`) is an operation too
    if isinstance(stmt, ast.AugAssign):
        return [stmt.value, stmt.target]
    if isinstance(stmt, (ast.Return, ast.AnnAssign, ast.Expr)):
        return [stmt.value] if stmt.value is not None else []
    return []


def _ir_text(e: ir.Expr) -> str:
    if isinstance(e, ir.Local):
        return e.name
    if isinstance(e, ir.Const):
        return e.name if e.name is not None else repr(e.value)
    if isinstance(e, ir.BinOp):
        return f"{_ir_text(e.left)}{e.op.value}{_ir_text(e.right)}"
    if isinstance(e, ir.UnaryOp):
        return f"{e.op.value}{_ir_text(e.operand)}"
    if isinstance(e, (ir.ToFloat, ir.ToInt, ir.Box)):
        return _ir_text(e.operand)
    if isinstance(e, ir.Call):
        return f"{e.function}({','.join(_ir_text(a) for a in e.args)})"
    if isinstance(e, ir.Index):
        return f"{e.array}[{_ir_text(e.index)}]"
    if isinstance(e, ir.Len):
        return f"len({e.array})"
    return "?"


def _plain(c: ast.AST) -> str:
    """The text of an operation: `x += e` is the operation `x + e`."""
    if isinstance(c, ast.AugAssign):
        return ast.unparse(ast.BinOp(left=c.target, op=c.op, right=c.value))
    return ast.unparse(c)


def _norm(s: str) -> str:
    return re.sub(r"[\s()]", "", s)


# --- one function --------------------------------------------------------------------------------

def assigned_names(f: ir.Function) -> set[str]:
    """Every name the body of `f` assigns (an assignment, a loop variable, an unpacking target)."""
    out: set[str] = set()
    for s in f.body:
        for n in rep_mod.walk(s):
            if isinstance(n, ir.Assign):
                out.add(n.target)
            elif isinstance(n, (ir.ForRange, ir.ForStr, ir.ForObjList, ir.ForDictList)):
                out.add(n.var)
            elif isinstance(n, (ir.ForDict, ir.DictPopItem)):
                out.update(v for v, _ in ir.dict_bound(n))
            elif isinstance(n, ir.Unpack):
                out.update(n.targets)
            elif isinstance(n, ir.ExcBind):         # tier S3b
                out.update(t for t in (n.text, n.cls, n.argk, n.rtext, n.repr, n.name) if t is not None)
    return out


# the names of the big-integer runtime: a program whose generated text names none of them does not include it
_INT_USE = re.compile(r"\b(?:tpa_int|tpa_argv_int|tpa_truediv_i64|tpa_cmp_int_f64|tpa_cmp_f64_int|tpa_slot_int|"
                      r"tpa_print_int|TPA_INT_)")


def _tup_kinds(kt: tuple[Type, ...]) -> str:
    """The runtime kinds string of a tuple key (tp_aot_dict.h tpa_dtup): 'i' int, 's' str, 'b' bool."""
    return "".join({Type.I64: "i", Type.STR: "s", Type.BOOL: "b"}[t] for t in kt)


def needs_int_runtime(text: str) -> bool:
    return _INT_USE.search(text) is not None


def _extern_call(f: ir.Function) -> ir.ExternCall | None:
    """The call of a native library that is all `f` does (aotextern.py), or None."""
    only = f.body[0] if len(f.body) == 1 else None
    return only.value if isinstance(only, ir.Return) and isinstance(only.value, ir.ExternCall) else None


_EXTERN_SCALAR = {Type.I64: "int64_t", Type.F64: "double", Type.BOOL: "uint8_t"}
_EXTERN_MEMORY = {Type.STR: "char", Type.BYTES: "char", Type.I64_ARRAY: "int64_t", Type.F64_ARRAY: "double"}


def _extern_declaration(f: ir.Function) -> list[str]:
    call = _extern_call(f)
    assert call is not None
    if call.symbol == "tpa_beside":                     # (`extern.beside`: a function of the runtime)
        return ['#include "tp_aot_beside.h"', "#define tpn_tpa_beside tpa_beside", "#define tpn_tpa_beside_free tpa_beside_free"]
    if call.symbol.startswith("tpa_data_"):             # (`extern.data`)
        return ['#include "tp_aot_data.h"', *(f"#define tpn_tpa_data_{f} tpa_data_{f}" for f in ("at", "size"))]
    kinds = call.kinds or "-" * (len(call.args) + 1)
    takes = [t for a, k in zip(call.args, kinds) for t in (["void *"] if k == "h" else [_EXTERN_SCALAR[a.type]]
                                                           if a.type in _EXTERN_SCALAR
                                                           else [f"const {_EXTERN_MEMORY[a.type]} *", "int64_t"])]
    last = [] if call.last_error is None else [_foreign("int32_t", call.last_error, ["const char **", "const char **"])]
    status = "int32_t" if last else "void"
    if call.free is not None:
        return [_foreign(status, call.symbol, [*takes, f"{_EXTERN_MEMORY[call.type]} **", "int64_t *"]),
                _foreign("void", call.free, ["void *"]), *last]
    if kinds[-1] == "v":
        return [_foreign(status, call.symbol, takes), *last]
    c = "void *" if kinds[-1] == "h" else _EXTERN_SCALAR[call.type]
    return [_foreign(status, call.symbol, [*takes, f"{c} *"]), *last] if last else [_foreign(c, call.symbol, takes)]


def _foreign(result: str, symbol: str, takes: list[str]) -> str:
    """The declaration of the C function `symbol` as `tpn_<symbol>`: its own name may be one of the generated code (`rc`) or
    one that a C header declares with other types (`abs`). MSVC cannot rename a symbol: a function of ours calls it there, and
    a name of a header stays an error of the compiler."""
    types = ", ".join(takes) or "void"
    given = [f"a{i}" for i in range(len(takes))]
    own = ", ".join(f"{t} {a}" for t, a in zip(takes, given)) or "void"
    back = "" if result == "void" else "return "
    return (f"#if defined(_MSC_VER) && !defined(__clang__)\nextern {result} {symbol}({types});\n"
            f"static {result} tpn_{symbol}({own}) {{ {back}{symbol}({', '.join(given)}); }}\n"
            f"#else\nextern {result} tpn_{symbol}({types}) __asm__(TPA_LABEL({symbol}));\n#endif")


class _Gen:
    def __init__(self, module: ir.Module, program: Program, strict: bool = False,
                 alloc_plan: AllocPlan | None = None) -> None:
        self.list_elem_classes: set[str] = set()      # tier S2a: element classes of the lists of instances made
        self.program = program
        self.strict = strict
        # Narrow versions (aot/narrow.py), also of loops (aot/outline.py): an executable, not in strict mode (nothing is
        # TAGGED there), and not where the caller planned the allocations of the module as it was
        self.versions: dict[str, str] = {}
        self.loops: dict[str, str] = {}         # the function of a loop -> the function it was taken from
        if program.main is not None and not strict and alloc_plan is None:
            module, self.reps, self.versions, self.loops = outline_mod.expand(module)
        else:
            self.reps = rep_mod.infer(module, strict=strict, closed=program.main is not None)
        self.module = module
        self.fns = {f.name: f for f in module.functions}
        self.bodies = dict(program.bodies())
        for name, origin in self.loops.items():
            if origin in self.bodies:
                self.bodies[name] = self.bodies[origin]         # (its statements keep the numbers they have there)
        for name, version in self.versions.items():
            if name in self.bodies:
                self.bodies[version] = self.bodies[name]
        self.findings: list[Finding] = []
        self.chunks: list[str] = []
        self.argv_int = False           # some function reads `int(sys.argv[i])`: the entry point must keep the arguments whole
        self.uses_str = False           # tier S1: some function has a str value (links tp_aot_str.h)
        # tier S3c: a program with a `finally` lowers `sys.exit` as a SystemExit that unwinds through the `finally` blocks;
        # a program without one keeps the direct exit (the C is as it was)
        # tier T1a: a program with a Thread lowers it too (a worker's `sys.exit` ends the worker only, the main thread's waits
        # for the non-daemon threads first)
        self.threaded = bool(getattr(program, "threads", None))
        self.native = {c.name: c.native for c in module.classes if c.native}
        self.unwind_exit = self.threaded or any(isinstance(n, ir.Try) and n.final for f in module.functions
                                                for s in f.body for n in rep_mod.walk(s))
        self.uses_dict = False          # tier S2b: some function has a dict (links tp_aot_dict.h, which needs the str runtime)
        self.str_lits: dict[str, str] = {}      # tier S1: literal text -> the name of its static object
        self.ucd: set[str] = set()              # tier S1b: the Unicode tables the program's str methods read (aot/unicode.py)
        tagged_fields = {k for k, v in self.reps.field_reps.items() if v == TAGGED}
        class_lines = {c.name: c.lineno for c in program.classes}
        self.cls_analysis = classes_mod.analyze_classes(module, program.rel, class_lines, tagged_fields)
        self.findings.extend(self.cls_analysis.findings)
        # tier T1b: the thread-escape analysis (aot/escape.py): which sites, and so which variables, may be shared
        self.escape = escape_mod.analyze(program.tree, program.threads) if self.threaded else escape_mod.Result()
        self.escape.copies = {version: name for name, version in self.versions.items()}
        self.shared_classes = escape_mod.shared_classes(self.escape)
        self.alloc_plan = alloc_plan if alloc_plan is not None else alloc_mod.analyze_alloc(
            module, self.cls_analysis, self.shared_classes)
        self.extern_locks: dict[str, str] = {}  # a native library that one thread at a time may call -> the name of its lock
        self.uses_shared = False                # tier T1b: some operation takes a stripe lock (the program defines TPA_SHARED)
        self.shared_ops: set[tuple[str, str]] = set()
        self.shared_raw: set[str] = set()       # the raw list kinds ("i64", "f64") some operation uses the locked helpers of
        self.del_set: frozenset[str] = self.cls_analysis.del_set        # PR-D1a: empty for most programs, C unchanged then
        self.user_exc = any(c.is_exc for c in module.classes)             # tier S3d: the program has user exception classes
        if self.del_set:
            self.unwind_exit = True     # PR-D1b: `sys.exit` is a SystemExit that unwinds, so the frames it keeps are released
            self.uses_str = True        # the entry's `tpa_exit_pending` is in tp_aot_str.h (a program with no str value too)
        # tier S3e: an `__exit__` may read the SystemExit, so its record keeps CPython's `str` of the code, not the status
        self.exit_text = any(f.name.endswith("." + EXIT_WITH) for f in module.functions)
        self.del_slot_cache: dict[str, list[str] | None] = {}

    def del_dict(self, kinds: ir.DictKinds | None) -> str | None:
        """#735: the class of the values of a dict whose releases have to be exact, None for any other dict."""
        c = ir.dict_vcls(kinds) if kinds is not None else None
        return c if c in self.del_set else None

    def del_class(self, cls: str | None) -> bool:
        return cls is not None and cls in self.del_set

    def del_owned_param(self, f: ir.Function, p: object) -> bool:
        """PR-D1a: a parameter whose class is in DelSet is owned by the callee, as in CPython (the caller passes +1, a
        temporary is moved); `__init__`'s `self` is the constructor's own reference and stays borrowed."""
        if isinstance(p, ir.Param) and p.type is Type.OBJ_LIST and p.cls in self.del_set \
                and not f.name.endswith(".__init__"):
            return True            # PR-D1c: a list of such instances is owned by the callee too (a constructor borrows it)
        return (isinstance(p, ir.Param) and p.type is Type.OBJ and p.cls in self.del_set
                and not (f.name.endswith(".__init__") and f.params and p is f.params[0]))

    def del_slots(self, f: ir.Function) -> list[str] | None:
        if f.name not in self.del_slot_cache:
            node = self.bodies.get(f.name)
            self.del_slot_cache[f.name] = delplan.slot_order(node) if isinstance(node, ast.FunctionDef) else None
        return self.del_slot_cache[f.name]

    def cls_ptr(self, cls: str) -> str:
        return f"tpa_cls_{mangle(cls)} *"

    # -- tier T1a: the native classes (`threading.Lock`, a Thread handle, the carrier of a thread's arguments)

    def native_body(self, f: ir.Function) -> list[str] | None:
        """The C function of a method the emitter writes (aotthreads.py leaves a placeholder body), or None."""
        if not self.native:
            return None
        n = f.name
        sig = self.signature(f)
        lock = "tpa_lock *l = (tpa_lock *)v_self->nat;"
        rec = n.startswith("_tp_RLock.")                 # tier T1e: an RLock is the Lock's block made recursive
        if rec:
            n = "_tp_Lock." + n.split(".", 1)[1]
        cond = "((tpa_cond *)v_self->nat)"
        if n.startswith("_tp_Condition."):               # tier T1e: a Condition's lock methods are its lock's
            m = n.split(".", 1)[1]
            if m in ("acquire", "try_acquire", "release", "locked", "_tp_acquire_t"):
                n = "_tp_Lock." + m
                lock = f"tpa_lock *l = {cond}->lk;"
        if (made := aotweak.maker(n)) is not None:       # #735: the one weak reference of the object, made at the first call
            w, x = f"tpa_cls_{mangle(aotweak.PREFIX + made)}", f"tpa_cls_{mangle(made)}"
            return [sig, "{", "    int rc = 0;", f"    if (v_x->wk != NULL) {{ {w}_retain(v_x->wk); }}",
                    f"    else if ((rc = {w}_new(&v_x->wk)) == 0) {{ v_x->wk->nat = v_x; }}",
                    "    if (rc == 0) { *out = v_x->wk; }", f"    {x}_release(v_x);", "    return rc;", "}"]
        if (of := aotweak.target(n.partition(".")[0])) is not None and n.endswith("._tp_get"):
            x = f"tpa_cls_{mangle(of)}"
            return [sig, "{", f"    *out = ({x} *)v_self->nat;", f"    {x}_retain(*out);", "    return 0;", "}"]
        if n == "_tp_Lock.__init__":
            body = [f"v_self->nat = tpa_lock_new({1 if rec else 0});",
                    'if (v_self->nat == NULL) { return tpa_raise(TPA_MemoryError, ""); }', "return 0;"]
        elif n == "_tp_Lock.acquire":
            body = [lock, "*out = tpa_lock_acquire(l, 1);", "return 0;"]
        elif n == "_tp_Lock.try_acquire":
            body = [lock, "*out = tpa_lock_acquire(l, 0);", "return 0;"]
        elif n == "_tp_Lock.release":
            body = [lock, "return tpa_lock_release_raise(l);"]
        elif n == "_tp_Lock.locked":
            body = [lock, "*out = tpa_lock_locked(l);", "return 0;"]
        elif n == "_tp_Lock._tp_acquire_t":          # tier T1d: acquire(blocking, timeout), CPython's checks in the runtime
            body = [lock, "int got = 0;", "if (tpa_lock_acquire_timed(l, v_blocking ? 1 : 0, v_timeout, &got) != 0) { return -1; }",
                    "*out = got;", "return 0;"]
        elif n == "_tp_Event._tp_wait_t":            # tier T1d: wait(timeout), the flag (whether a set came in time)
            body = ["int got = 0;", "if (tpa_event_wait_timed((tpa_event *)v_self->nat, v_timeout, &got) != 0) { return -1; }",
                    "*out = got;", "return 0;"]
        elif n == "_tp_Thread._tp_join_t":           # tier T1d: join(timeout)
            body = ["int r = tpa_thread_join_timed((tpa_thread *)v_self->nat, v_timeout);",
                    'if (r == -1) { return tpa_raise(TPA_RuntimeError, "cannot join thread before it is started"); }',
                    'if (r == -2) { return tpa_raise(TPA_RuntimeError, "cannot join current thread"); }',
                    "if (r != 0) { return tpa_timeout_raise(-2 - r); }", "return 0;"]
        elif n == "_tp_Condition._tp_bind_new":        # tier T1e: Condition() makes its own RLock
            body = ["v_self->nat = tpa_cond_new(NULL);", 'if (v_self->nat == NULL) { return tpa_raise(TPA_MemoryError, ""); }',
                    "return 0;"]
        elif n in ("_tp_Condition._tp_bind_lock", "_tp_Condition._tp_bind_rlock"):
            body = ["v_self->nat = tpa_cond_new((tpa_lock *)v_lk->nat);",
                    'if (v_self->nat == NULL) { return tpa_raise(TPA_MemoryError, ""); }', "return 0;"]
        elif n == "_tp_Condition.wait":
            body = ["int got = 0;", f"if (tpa_cond_wait({cond}, 0, 0.0, &got) != 0) {{ return -1; }}", "*out = got;", "return 0;"]
        elif n == "_tp_Condition._tp_wait_t":
            body = ["int got = 0;", f"if (tpa_cond_wait({cond}, 1, v_timeout, &got) != 0) {{ return -1; }}", "*out = got;",
                    "return 0;"]
        elif n == "_tp_Condition.notify":
            body = [f"return tpa_cond_notify({cond}, 1);"]
        elif n == "_tp_Condition._tp_notify_n":
            body = [f"return tpa_cond_notify({cond}, v_n);"]
        elif n == "_tp_Condition.notify_all":
            body = [f"return tpa_cond_notify({cond}, INT64_MAX);"]
        elif n == "_tp_Condition._tp_now":
            body = ["*out = tpa_mono_s();", "return 0;"]
        elif n == "_tp_Event.__init__":                # tier T1c: threading.Event (tp_aot_thread.h)
            body = ["v_self->nat = tpa_event_new();", 'if (v_self->nat == NULL) { return tpa_raise(TPA_MemoryError, ""); }',
                    "return 0;"]
        elif n == "_tp_Event.set":
            body = ["tpa_event_set((tpa_event *)v_self->nat);", "return 0;"]
        elif n == "_tp_Event.clear":
            body = ["tpa_event_clear((tpa_event *)v_self->nat);", "return 0;"]
        elif n == "_tp_Event.is_set":
            body = ["*out = tpa_event_is_set((tpa_event *)v_self->nat);", "return 0;"]
        elif n == "_tp_Event.wait":
            body = ["*out = tpa_event_wait((tpa_event *)v_self->nat);", "return 0;"]
        elif n == "_tp_Thread.start":
            body = ["int r = tpa_thread_start((tpa_thread *)v_self->nat);",
                    'if (r == -1) { return tpa_raise(TPA_RuntimeError, "threads can only be started once"); }',
                    'if (r != 0) { return tpa_raise(TPA_RuntimeError, "can\'t start new thread"); }', "return 0;"]
        elif n == "_tp_Thread.join":
            body = ["int r = tpa_thread_join((tpa_thread *)v_self->nat);",
                    'if (r == -1) { return tpa_raise(TPA_RuntimeError, "cannot join thread before it is started"); }',
                    'if (r != 0) { return tpa_raise(TPA_RuntimeError, "cannot join current thread"); }', "return 0;"]
        elif self.native.get(n.rsplit(".", 1)[0]) == "queue" and n.rsplit(".", 1)[1] in _QMON:
            # tier T1d: the monitor of a queue class (tp_aot_thread.h `tpa_qmon`); the rest of the class is compiled Python
            q = "(tpa_qmon *)v_self->nat"
            body = {
                "_tp_mon_new": ["v_self->nat = tpa_qmon_new();",
                                'if (v_self->nat == NULL) { return tpa_raise(TPA_MemoryError, ""); }', "return 0;"],
                "_tp_enter": [f"tpa_qmon_enter({q});", "return 0;"],
                "_tp_leave": [f"tpa_qmon_leave({q});", "return 0;"],
                "_tp_wait": [f"tpa_qmon_wait({q}, v_c);", "return 0;"],
                "_tp_wait_s": [f"return tpa_qmon_wait_s({q}, v_c, v_s, v_check ? 1 : 0);"],
                "_tp_notify": [f"tpa_qmon_notify({q}, v_c);", "return 0;"],
                "_tp_notify_all": [f"tpa_qmon_notify_all({q}, v_c);", "return 0;"],
                "_tp_notify_n": [f"tpa_qmon_notify_n({q}, v_c, v_n);", "return 0;"],      # tier T1e
                "_tp_now": ["*out = tpa_mono_s();", "return 0;"],
                "_tp_sq_timeout": ["int nz = 0;", "if (tpa_sq_timeout(v_timeout, &nz) != 0) { return -1; }", "*out = nz;",
                                   "return 0;"],
            }[n.rsplit(".", 1)[1]]
        elif n in self.sites_by_bind:
            site = self.sites_by_bind[n]
            body = [f"tpa_thread *t = tpa_thread_new({_c_string(site.name)[0] if site.name is not None else 'NULL'}, "
                    f"{_c_string(link.shown(site.target, qualified=False))[0]}, {1 if site.daemon else 0}, (void *)v_c, tpa_thr_run_{mangle(site.carrier)}, "
                    f"tpa_thr_drop_{mangle(site.carrier)});",
                    'if (t == NULL) { return tpa_raise(TPA_MemoryError, ""); }',
                    f"tpa_cls_{mangle(site.carrier)}_retain(v_c);",       # the control block's reference
                    "v_t->nat = t;", "return 0;"]
        else:
            return None
        return [sig, "{", *("    " + b for b in body), "}"]

    @functools.cached_property
    def sites_by_bind(self) -> dict[str, object]:
        return dict(getattr(self.program, "threads", {}) or {})

    def thread_carrier_findings(self) -> list[Finding]:
        """What may be shared between threads (tier T1b and T1c, design 4.4.1): every container kind has its lock (T1c), so
        what stays refused is an instance of a cyclic-capable class (`aot/thread-cycle`: the collector belongs to one
        thread) and an instance of a class with a `__del__`, which would run on whichever thread drops the last reference
        (`aot/thread-share`)."""
        out: list[Finding] = []
        esc = self.escape
        if not esc.threads:
            return out
        classes = {c.name: c for c in self.module.classes}
        for site in esc.sites:
            if site.kind == "Queue" and site.id in esc.shared and self.cls_analysis.is_cyclic(site.cls or ""):
                # tier T1d: a queue whose elements may reach it again is tracked by the creating thread's collector
                out.append(Finding(self.program.rel, site.line, "error", None, "aot/thread-cycle", site.cls,
                                   f"a queue whose items may hold it again (a cyclic-capable class) is shared between "
                                   f"threads ({esc.shared[site.id]}): the cycle collector belongs to one thread", None))
                continue
            if (site.id not in esc.shared and site.id not in esc.transfers) or (site.cls or "").startswith("_tp_"):
                continue
            why = esc.shared.get(site.id) or esc.transfers[site.id]       # (a transfer crosses to another thread too)
            if site.id not in esc.shared and not (site.kind == "inst" and site.cls in classes
                                                  and self.cls_analysis.is_cyclic(site.cls)):
                continue
            if site.kind in ("dict", "set"):
                continue                            # tier T1c: a dict or a set has its container lock
            elif site.kind == "inst" and site.cls in classes:
                if self.cls_analysis.is_cyclic(site.cls):
                    out.append(Finding(self.program.rel, site.line, "error", None, "aot/thread-cycle", site.cls,
                                       f"an instance of the cyclic-capable class `{site.cls}` is shared between threads "
                                       f"({why}): the cycle collector belongs to one thread, so such an object cannot be "
                                       "handed to another (pass a plain acyclic value, or an id)", None))
                elif site.cls in self.cls_analysis.weak_targets or aotweak.target(site.cls) is not None:
                    out.append(Finding(self.program.rel, site.line, "error", None, "aot/thread-share", site.cls,
                                       f"`{site.cls}` is used through weak references and shared between threads ({why}): an AOT "
                                       "program reads a weak reference on one thread only", None))
                elif f"{site.cls}.__del__" in self.fns:
                    out.append(Finding(self.program.rel, site.line, "error", None, "aot/thread-share", site.cls,
                                       f"an instance of `{site.cls}`, which defines `__del__`, is shared between threads "
                                       f"({why}): the destructor would run on whichever thread drops the last reference",
                                       None))
        return out

    def thread_trampolines(self) -> list[str]:
        """One trampoline pair per Thread construction: the thread body (calls the carrier's `run`) and the carrier's release."""
        out: list[str] = []
        for site in self.sites_by_bind.values():
            mc = mangle(site.carrier)                                  # type: ignore[attr-defined]
            out.append(f"static int tpa_thr_run_{mc}(void *c) {{ return tpf_{mangle(site.carrier + '.run')}"     # type: ignore[attr-defined]
                       f"((tpa_cls_{mc} *)c); }}")
            out.append(f"static void tpa_thr_drop_{mc}(void *c) {{ tpa_cls_{mc}_release((tpa_cls_{mc} *)c); }}")
        return out

    # -- tier T1b: the locked helpers of a raw list shared between threads

    def shared_helpers(self) -> list[str]:
        """The wrappers of a raw list kind (`i64`, `f64`) that run one operation under the object's stripe lock (tp_aot.h):
        an element read and store with the bounds decided under the lock and the IndexError raised after it, `append` and `pop`
        (which may move the items), the length, and a copy for `print`."""
        out: list[str] = []
        if "int" in self.shared_raw:
            used = self.shared_ops
            idx = ["    if (i < 0) { i += l->len; }"]
            if ("int", "get") in used:
                out += ["static int tpa_s_int_get(tpa_int_list *l, int64_t i, tpa_int *out)", "{", "    int ok = 1;",
                        "    tpa_int w = TPA_INT_ZERO;", "    tpa_int_list__lock(l);", *idx,
                        "    if (i < 0 || i >= l->len) { ok = 0; } else { w = l->d[i]; tpa_int_retain(w); }",
                        "    tpa_int_list__unlock(l);",
                        '    if (!ok) { return tpa_raise(TPA_IndexError, "list index out of range"); }',
                        "    tpa_int_release(*out);", "    *out = w;", "    return 0;", "}"]
            if ("int", "set") in used:
                out += ["static int tpa_s_int_set(tpa_int_list *l, int64_t i, tpa_int v)", "{", "    int ok = 1;",
                        "    tpa_int old = TPA_INT_ZERO;", "    tpa_int_retain(v);", "    tpa_int_list__lock(l);", *idx,
                        "    if (i < 0 || i >= l->len) { ok = 0; } else { old = l->d[i]; l->d[i] = v; }",
                        "    tpa_int_list__unlock(l);",
                        '    if (!ok) { tpa_int_release(v); return tpa_raise(TPA_IndexError, "list assignment index out of range"); }',
                        "    tpa_int_release(old);", "    return 0;", "}"]
            if ("int", "append") in used:
                out += ["static int tpa_s_int_append(tpa_int_list *l, tpa_int v)", "{", "    int r;", "    tpa_int_list__lock(l);",
                        "    r = tpa_int_list_append(l, v);", "    tpa_int_list__unlock(l);", "    return r;", "}"]
            if ("int", "pop") in used:
                out += ["static int tpa_s_int_pop(tpa_int_list *l, int has, int64_t idx, tpa_int *out)", "{", "    int r;",
                        "    tpa_int_list__lock(l);", "    r = tpa_int_list_pop(l, has, idx, out);",
                        "    tpa_int_list__unlock(l);", "    return r;", "}"]
            if ("int", "copy") in used:
                out += ["static int tpa_s_int_copy(tpa_int_list *l, tpa_int_list **out)", "{",
                        "    return tpa_int_list_copy(l, out);", "}"]          # (it locks the source itself)
            if ("int", "next") in used:                  # tier T1c: a `for` step (no IndexError: the end of the loop)
                out += ["static int tpa_s_int_next(tpa_int_list *l, int64_t i, tpa_int *out)", "{", "    int ok;",
                        "    tpa_int w = TPA_INT_ZERO;", "    tpa_int_list__lock(l);", "    ok = i >= 0 && i < l->len;",
                        "    if (ok) { w = l->d[i]; tpa_int_retain(w); }", "    tpa_int_list__unlock(l);",
                        "    if (ok) { tpa_int_release(*out); *out = w; }", "    return ok;", "}"]
            if ("int", "len") in used:
                out += ["static int64_t tpa_s_int_len(tpa_int_list *l)", "{", "    int64_t n;", "    tpa_int_list__lock(l);",
                        "    n = l->len;", "    tpa_int_list__unlock(l);", "    return n;", "}"]
        if "str" in self.shared_raw:
            used = self.shared_ops
            idx = ["    if (i < 0) { i += l->len; }"]
            if ("str", "get") in used:
                out += ["static int tpa_s_str_get(tpa_str_list *l, int64_t i, tpa_str **out)", "{", "    int ok = 1;",
                        "    tpa_str *w = NULL;", "    tpa_str_list__lock(l);", *idx,
                        "    if (i < 0 || i >= l->len) { ok = 0; } else { w = l->d[i]; tpa_str_retain(w); }",
                        "    tpa_str_list__unlock(l);",
                        '    if (!ok) { return tpa_raise(TPA_IndexError, "list index out of range"); }',
                        "    *out = w;", "    return 0;", "}"]
            if ("str", "set") in used:
                out += ["static int tpa_s_str_set(tpa_str_list *l, int64_t i, tpa_str *v)", "{", "    int ok = 1;",
                        "    tpa_str *old = NULL;", "    tpa_str_retain(v);", "    tpa_str_list__lock(l);", *idx,
                        "    if (i < 0 || i >= l->len) { ok = 0; } else { old = l->d[i]; l->d[i] = v; }",
                        "    tpa_str_list__unlock(l);",
                        '    if (!ok) { tpa_str_release(v); return tpa_raise(TPA_IndexError, "list assignment index out of range"); }',
                        "    tpa_str_release(old);", "    return 0;", "}"]
            if ("str", "append") in used:
                out += ["static int tpa_s_str_append(tpa_str_list *l, tpa_str *v)", "{", "    int r;", "    tpa_str_list__lock(l);",
                        "    r = tpa_str_list_append(l, v);", "    tpa_str_list__unlock(l);", "    return r;", "}"]
            if ("str", "pop") in used:
                out += ["static int tpa_s_str_pop(tpa_str_list *l, int has, int64_t idx, tpa_str **out)", "{", "    int r;",
                        "    tpa_str_list__lock(l);", "    r = tpa_str_list_pop(l, has, idx, out);",
                        "    tpa_str_list__unlock(l);", "    return r;", "}"]
            if ("str", "next") in used:                  # tier T1c: a `for` step
                out += ["static int tpa_s_str_next(tpa_str_list *l, int64_t i, tpa_str **out)", "{", "    int ok;",
                        "    tpa_str *w = NULL;", "    tpa_str_list__lock(l);", "    ok = i >= 0 && i < l->len;",
                        "    if (ok) { w = l->d[i]; tpa_str_retain(w); }", "    tpa_str_list__unlock(l);",
                        "    if (ok) { tpa_str_release(*out); *out = w; }", "    return ok;", "}"]
            if ("str", "len") in used:
                out += ["static int64_t tpa_s_str_len(tpa_str_list *l)", "{", "    int64_t n;", "    tpa_str_list__lock(l);",
                        "    n = l->len;", "    tpa_str_list__unlock(l);", "    return n;", "}"]
        for k, (lt, et) in (("i64", ("tpa_i64_list", "int64_t")), ("f64", ("tpa_f64_list", "double"))):
            if k not in self.shared_raw:
                continue
            used = self.shared_ops
            def add(op: str, *lines: str) -> None:
                if (k, op) in used:
                    out.extend(lines)
            add("get", f"static int tpa_s_{k}_get({lt} *l, int64_t i, {et} *out)",
                "{", "    int ok = 1;", "    tpa_lock_obj(l);", "    if (i < 0) { i += l->len; }",
                "    if (i < 0 || i >= l->len) { ok = 0; } else { *out = l->d[i]; }", "    tpa_unlock_obj(l);",
                '    return ok ? 0 : tpa_raise(TPA_IndexError, "list index out of range");', "}")
            add("set", f"static int tpa_s_{k}_set({lt} *l, int64_t i, {et} v)",
                "{", "    int ok = 1;", "    tpa_lock_obj(l);", "    if (i < 0) { i += l->len; }",
                "    if (i < 0 || i >= l->len) { ok = 0; } else { l->d[i] = v; }", "    tpa_unlock_obj(l);",
                '    return ok ? 0 : tpa_raise(TPA_IndexError, "list assignment index out of range");', "}")
            add("append", f"static int tpa_s_{k}_append({lt} *l, {et} v)",
                "{", "    int r;", "    tpa_lock_obj(l);", f"    r = tpa_{k}_append(l, v);", "    tpa_unlock_obj(l);",
                "    return r;", "}")
            add("pop", f"static int tpa_s_{k}_pop({lt} *l, int has, int64_t idx, {et} *out)",
                "{", "    int r;", "    tpa_lock_obj(l);", f"    r = tpa_{k}_pop(l, has, idx, out);", "    tpa_unlock_obj(l);",
                "    return r;", "}")
            add("copy", f"static int tpa_s_{k}_copy({lt} *l, {lt} **out)",
                "{", "    int r;", "    tpa_lock_obj(l);", f"    r = tpa_{k}_copy(l, out);", "    tpa_unlock_obj(l);",
                "    return r;", "}")
            add("next", f"static int tpa_s_{k}_next({lt} *l, int64_t i, {et} *out)",       # tier T1c: a `for` step
                "{", "    int ok;", "    tpa_lock_obj(l);", "    ok = i >= 0 && i < l->len;", "    if (ok) { *out = l->d[i]; }",
                "    tpa_unlock_obj(l);", "    return ok;", "}")
            add("len", f"static int64_t tpa_s_{k}_len({lt} *l)",
                "{", "    int64_t n;", "    tpa_lock_obj(l);", "    n = l->len;", "    tpa_unlock_obj(l);", "    return n;", "}")
        return out

    # -- tier S1 (PR-S1a): str literals

    def str_lit(self, text: str) -> str:
        """The C expression of the immortal static string `text` (runtime/tp_aot_str.h)."""
        self.uses_str = True
        if text == "":
            return "(&tpa_str__empty)"
        if len(text) == 1 and ord(text) < 0x100:
            return f"(&tpa_str__latin1[{ord(text)}].h)"
        name = self.str_lits.get(text)
        if name is None:
            name = self.str_lits[text] = f"tps_{len(self.str_lits)}"
        return f"(&{name}.h)"

    def emit_str_lits(self) -> list[str]:
        """The static objects of the literals, in first-use order: the code points of each in the narrowest kind."""
        out = []
        for text, name in self.str_lits.items():
            cps = [ord(c) for c in text]
            kind = 1 if max(cps) < 0x100 else 2 if max(cps) < 0x10000 else 4
            ct = {1: "uint8_t", 2: "uint16_t", 4: "uint32_t"}[kind]
            out.append(f"static TPA_UNUSED struct {{ tpa_str h; {ct} d[{len(cps)}]; }} {name} = "
                       f"{{ TPA_STR_HEAD({len(cps)}, {kind}), {{")
            for i in range(0, len(cps), 16):
                out.append("    " + ", ".join(f"0x{c:x}" for c in cps[i:i + 16]) + ",")
            out.append("} };")
        return out

    def field_ctype(self, cls: str, fd: ir.FieldDecl) -> str:
        if fd.type is Type.F64:
            return "double"
        if fd.type is Type.BOOL:
            return "uint8_t"
        if fd.type is Type.I64:
            return "tpa_int" if self.reps.field(cls, fd.name) == TAGGED else "int64_t"
        if fd.type is Type.F64_ARRAY:
            return "tpa_f64_list *"
        if fd.type is Type.I64_ARRAY:
            return "tpa_int_list *" if self.reps.field_list_big(cls, fd.name) else "tpa_i64_list *"
        if fd.type is Type.BOOL_ARRAY:
            return "tpa_i64_list *"                        # #443 S2: a list[bool] field, 0 and 1
        if fd.type in (Type.STR, Type.STR_OPT, Type.BYTES):
            self.uses_str = True
            return "tpa_str *"
        if fd.type in STR_LISTS:
            self.uses_str = True
            return "tpa_str_list *"                        # #443 S2: a list[str] field (T1d: list[str | None], list[bytes])
        if fd.type is Type.OBJ_LIST:
            return "tpa_obj_list *"                        # tier S2a: a list of instances (fd.cls their class)
        if fd.type is Type.DICT:
            self.uses_str = self.uses_dict = True
            return "tpa_dict *"                            # tier S2b
        if fd.type in (Type.DICT_LIST, *ir.LIST_LISTS):
            self.uses_str = self.uses_dict = True
            return "tpa_obj_list *"                        # tier S2b: a list of dicts
        assert fd.cls is not None
        return self.cls_ptr(fd.cls)

    # -- PR-O2b scope regions (docs/design/typedpython-aot.md 6.3.2 item 2, "Step 2 as implemented")

    def region_struct(self, fn_name: str, cls: str) -> str:
        """The C type of the region objects of class `cls` in function `fn_name`: no count, and a field of a
        class that is region in the same function is a region pointer (so the field types are per function)."""
        return f"tpa_reg_{mangle(fn_name)}__{mangle(cls)}"

    def reg_field_ctype(self, fn_name: str, cls: str, fd: ir.FieldDecl) -> str:
        if fd.type is Type.OBJ:
            assert fd.cls is not None
            if self.alloc_plan.is_region(fn_name, fd.cls):
                return f"{self.region_struct(fn_name, fd.cls)} *"
            return self.cls_ptr(fd.cls)
        return self.field_ctype(cls, fd)

    def emit_region_decls(self) -> list[str]:
        """One struct per region (function, class), after the heap structs (a heap-typed field names one), and
        its `_free` / `_reset`: a class whose region objects own heap references (lists, big ints, heap-rc
        objects) first releases them with a walk over every object of the region (`_drop`); a region pointer
        field is never released (the object it names is freed with its own region)."""
        keys = sorted(self.alloc_plan.regions)
        if not keys:
            return []
        out: list[str] = []
        for fn_name, cls in keys:
            rs = self.region_struct(fn_name, cls)
            out.append(f"typedef struct {rs} {rs};")
        out.append("")
        for fn_name, cls in keys:
            rs = self.region_struct(fn_name, cls)
            decl = self.cls_analysis.classes[cls]
            out.append(f"struct {rs} {{")
            for fd in decl.field_decls:
                ft = self.reg_field_ctype(fn_name, cls, fd)
                sep = "" if ft.endswith("*") else " "
                out.append(f"    {ft}{sep}f_{mangle(fd.name)};")
            out.append("};")
        out.append("")
        for fn_name, cls in keys:
            rs = self.region_struct(fn_name, cls)
            decl = self.cls_analysis.classes[cls]
            owned: list[str] = []
            for fd in decl.field_decls:
                if fd.type is Type.OBJ:
                    if fd.cls is not None and not self.alloc_plan.is_region(fn_name, fd.cls):
                        owned.append(f"        tpa_cls_{mangle(fd.cls)}_release(p->f_{mangle(fd.name)});")
                else:
                    self._emit_field_release(owned, "        ", cls, fd)
            if owned:
                out.append(f"static void {rs}_drop(tpa_region *r) TPA_UNUSED;")
                out.append(f"static void {rs}_drop(tpa_region *r)")
                out.append("{")
                out.append(f"    TPA_REGION_FOREACH({rs}, p, r) {{")
                out += owned
                out.append("    }")
                out.append("}")
            for op in ("free", "reset"):
                out.append(f"static void {rs}_{op}(tpa_region *r) TPA_UNUSED;")
                out.append(f"static void {rs}_{op}(tpa_region *r)")
                out.append("{")
                if owned:
                    out.append(f"    {rs}_drop(r);")
                out.append(f"    tpa_region_{op}(r);")
                out.append("}")
        out.append("")
        return out

    def gc_class(self, cls: str) -> bool:
        """PR-O2c: `cls` is cyclic-capable, its heap objects are tracked by the cycle collector."""
        return self.cls_analysis.is_cyclic(cls)

    def emit_class_decls(self) -> list[str]:
        """Headerless struct definitions, retain/release helpers (PR-O1, docs/design/typedpython-aot.md 6.3.1).
        PR-O2c: the struct of a cyclic-capable class starts with the collector's header (`tpa_gc_head gc;`
        before `rc`, the layout `tp_aot_gc.h` reads the count through), its release untracks the object when
        the count reaches zero, and the class gets its `_gc_traverse` (the fields of cyclic-capable classes,
        the collector's edges), `_gc_clear` (every owned field emptied and released) and `_gc_type`."""
        if not self.module.classes:
            return []
        out: list[str] = []
        for decl in self.module.classes:
            mc = mangle(decl.name)
            out.append(f"typedef struct tpa_cls_{mc} tpa_cls_{mc};")
        out.append("")
        for decl in self.module.classes:
            mc = mangle(decl.name)
            out.append(f"struct tpa_cls_{mc} {{")
            if self.gc_class(decl.name):
                out.append("    tpa_gc_head gc;")
            out.append("    tpa_rc_t rc;")
            if decl.is_exc or decl.native in _NAT:   # tier S3d: released through its own destructor (tp_aot.h `tpa_exc_hdr`)
                out.append("    void (*xdtor)(void *);")
            if decl.native in _NAT:                  # tier T1a: the runtime's lock or thread control block
                out.append("    void *nat;")
            if decl.name in self.cls_analysis.weak_targets:      # #735: its weak reference, not counted
                out.append(f"    tpa_cls_{mangle(aotweak.PREFIX + decl.name)} *wk;")
            for fd in decl.field_decls:
                ft = self.field_ctype(decl.name, fd)
                sep = "" if ft.endswith("*") else " "
                out.append(f"    {ft}{sep}f_{mangle(fd.name)};")
            out.append("};")
        out.append("")
        for decl in self.module.classes:
            mc = mangle(decl.name)
            # (#713: the number of an `int | None` is in the pointer itself when it fits; that is no object to count)
            there = "p != NULL && !TPA_HELD(p)" if optionals.held(decl.name) else "p != NULL"
            out.append(f"static inline void tpa_cls_{mc}_retain(tpa_cls_{mc} *p) TPA_UNUSED;")
            out.append(f"static inline void tpa_cls_{mc}_retain(tpa_cls_{mc} *p) {{ if ({there}) {{ TPA_RC_INC(p); }} }}")
            if decl.is_exc or decl.native in _NAT or decl.name in self.del_set:
                out.append(f"static void tpa_cls_{mc}_release(tpa_cls_{mc} *p) TPA_UNUSED;")
            else:
                # The count is taken down in line, and only an object whose count reached zero pays a call (`_dead`):
                # most releases of a program leave the object alive (a field store, a name going out of use).
                out.append(f"{'TPA_COLD' if optionals.held(decl.name) else 'static'} void tpa_cls_{mc}_dead(tpa_cls_{mc} *p);")
                out.append(f"static inline void tpa_cls_{mc}_release(tpa_cls_{mc} *p) TPA_UNUSED;")
                out.append(f"static inline void tpa_cls_{mc}_release(tpa_cls_{mc} *p) "
                           f"{{ if ({there} && TPA_RC_DEC_IS_ZERO(p)) {{ tpa_cls_{mc}_dead(p); }} }}")
        out.append("")
        for decl in self.module.classes:
            mc = mangle(decl.name)
            if decl.is_exc or decl.native in _NAT:
                # tier S3d: an exception object is counted and acyclic; its release runs the destructor stored in the object
                # (a pointer of a base class may hold a subclass object), which releases every field of the object's class
                # (tier T1a: a Lock or Thread handle is the same, and gives its runtime block up)
                out.append(f"static void tpa_cls_{mc}_dtor(void *v) TPA_UNUSED;")
                out.append(f"static void tpa_cls_{mc}_dtor(void *v)")
                out.append("{")
                out.append(f"    tpa_cls_{mc} *p = (tpa_cls_{mc} *)v;")
                if decl.native == "lock":
                    out.append("    tpa_lock_free(p->nat);")
                elif decl.native == "event":
                    out.append("    tpa_event_free(p->nat);")
                elif decl.native == "queue":
                    out.append("    tpa_qmon_free(p->nat);")
                elif decl.native == "cond":
                    out.append("    tpa_cond_free(p->nat);")
                elif decl.native == "thread":
                    out.append("    tpa_thread_unref(p->nat);")
                elif decl.native == aotweak.NATIVE:
                    out.append(f"    if (p->nat != NULL) {{ ((tpa_cls_{mangle(aotweak.target(decl.name))} *)p->nat)->wk = NULL; }}")
                for fd in decl.field_decls:
                    self._emit_field_release(out, "    ", decl.name, fd)
                out.append("    free(p);")
                out.append("}")
                out.append(f"static void tpa_cls_{mc}_release(tpa_cls_{mc} *p)")
                out.append("{")
                out.append("    if (p == NULL) return;")
                out.append("    if (!TPA_RC_DEC_IS_ZERO(p)) return;")
                out.append("    p->xdtor(p);")
                out.append("}")
                continue
            if decl.name in self.del_set:
                # PR-D1a (6.3.4): exact release, `__del__` first, then the fields in `__init__` order; no deferral
                out.append(f"static const tpa_del_vt tpa_cls_{mc}_dt;")
                out.append(f"static void tpa_cls_{mc}_release(tpa_cls_{mc} *p)")
                out.append("{")
                out.append("    if (p == NULL) return;")
                out.append("    if (!TPA_RC_DEC_IS_ZERO(p)) return;")
                out.append(f"    tpa_del_drop(p, &tpa_cls_{mc}_dt);")
                out.append("}")
                out.append(f"static void tpa_cls_{mc}_release_v(void *p) TPA_UNUSED;")
                out.append(f"static void tpa_cls_{mc}_release_v(void *p) {{ tpa_cls_{mc}_release((tpa_cls_{mc} *)p); }}")
                continue
            tf = self.cls_analysis.tail_field.get(decl.name)
            # review of #508, F1: a class with a field of a class type releases it by a call, which nests; its
            # release counts the depth and parks the object past TPA_TRASH_LIMIT (`tpa_trash_*`, tp_aot.h), the
            # parked object freed later by `_drop`. A class with no such field cannot nest and is unchanged.
            # (tier S2a: a list of instances releases them by calls too, one list frame per level)
            trash = any(fd.type in (Type.OBJ, Type.OBJ_LIST) and fd.cls is not None for fd in decl.field_decls)
            if trash:
                out.append(f"static void tpa_cls_{mc}_drop(void *v);")
            rare = "TPA_COLD" if optionals.held(decl.name) else "static"         # (#713: most have no object)
            out.append(f"{rare} void tpa_cls_{mc}_dead(tpa_cls_{mc} *p)")        # the count of `p` reached zero
            out.append("{")
            if tf is not None:
                out.append("    for (;;) {")
                if self.gc_class(decl.name):
                    out.append("        tpa_gc_untrack(&p->gc);")
                if trash:
                    out.append(f"        if (!tpa_trash_enter(p, tpa_cls_{mc}_drop)) return;")
                out.append(f"        tpa_cls_{mc} *next = p->f_{mangle(tf)};")
                for fd in decl.field_decls:
                    if fd.name == tf:
                        continue
                    self._emit_field_release(out, "        ", decl.name, fd)
                out.append("        free(p);")
                if trash:
                    out.append("        tpa_trash_leave();")
                out.append("        p = next;")
                out.append("        if (p == NULL || !TPA_RC_DEC_IS_ZERO(p)) return;")
                out.append("    }")
            else:
                if self.gc_class(decl.name):
                    out.append("    tpa_gc_untrack(&p->gc);")
                if trash:
                    out.append(f"    if (!tpa_trash_enter(p, tpa_cls_{mc}_drop)) return;")
                for fd in decl.field_decls:
                    self._emit_field_release(out, "    ", decl.name, fd)
                out.append("    free(p);")
                if trash:
                    out.append("    tpa_trash_leave();")
            out.append("}")
            if trash:
                # a parked object: its count is zero and it is untracked; free its fields and itself (and continue
                # down the tail field as the release loop would)
                out.append(f"static void tpa_cls_{mc}_drop(void *v)")
                out.append("{")
                out.append(f"    tpa_cls_{mc} *p = (tpa_cls_{mc} *)v;")
                if tf is not None:
                    out.append(f"    tpa_cls_{mc} *next = p->f_{mangle(tf)};")
                for fd in decl.field_decls:
                    if fd.name == tf:
                        continue
                    self._emit_field_release(out, "    ", decl.name, fd)
                out.append("    free(p);")
                if tf is not None:
                    out.append(f"    tpa_cls_{mc}_release(next);")
                out.append("}")
        out.append("")
        for decl in self.module.classes:
            if self.gc_class(decl.name):
                out += self._emit_gc_functions(decl)
        return out

    def _emit_gc_functions(self, decl: ir.ClassDecl) -> list[str]:
        """PR-O2c, one cyclic-capable class: `traverse` visits every field that holds a tracked object (a field
        of a cyclic-capable class; NULL skipped), `clear` empties every owned field before releasing what it held
        (so a release that reaches this object again finds nothing), and the type record the collector calls."""
        mc = mangle(decl.name)
        out: list[str] = []
        out.append(f"static void tpa_cls_{mc}_gc_traverse(tpa_gc_head *h, tpa_gc_visit visit, void *arg) TPA_UNUSED;")
        out.append(f"static void tpa_cls_{mc}_gc_traverse(tpa_gc_head *h, tpa_gc_visit visit, void *arg)")
        out.append("{")
        out.append(f"    tpa_cls_{mc} *p = (tpa_cls_{mc} *)h;")
        edges = [fd for fd in decl.field_decls
                 if (fd.type in (Type.OBJ, Type.OBJ_LIST) and fd.cls is not None and self.gc_class(fd.cls))
                 or (fd.type is Type.DICT and (vc := ir.dict_vcls(fd.kinds)) is not None and self.gc_class(vc))]
        for fd in edges:
            mf = mangle(fd.name)
            if fd.type is Type.DICT:            # #443: a dict of a cyclic-capable class is tracked (tp_aot_gc.h)
                out.append(f"    if (p->f_{mf} != NULL) visit(&TPA_GC_DICT_OF(p->f_{mf})->gc, arg);")
            elif fd.type is Type.OBJ_LIST:        # tier S2a: a list of a cyclic-capable class is tracked (tp_aot_gc.h)
                out.append(f"    if (p->f_{mf} != NULL) visit(&TPA_GC_LIST_OF(p->f_{mf})->gc, arg);")
            else:
                out.append(f"    if (p->f_{mf} != NULL) visit(&p->f_{mf}->gc, arg);")
        if not edges:
            out.append("    (void)p; (void)visit; (void)arg;")
        out.append("}")
        out.append(f"static void tpa_cls_{mc}_gc_clear(tpa_gc_head *h) TPA_UNUSED;")
        out.append(f"static void tpa_cls_{mc}_gc_clear(tpa_gc_head *h)")
        out.append("{")
        out.append(f"    tpa_cls_{mc} *p = (tpa_cls_{mc} *)h;")
        cleared = 0
        for fd in decl.field_decls:
            cleared += self._emit_field_clear(out, "    ", decl.name, fd)
        if not cleared:
            out.append("    (void)p;")
        out.append("}")
        out.append(f"static const tpa_gc_type tpa_cls_{mc}_gc_type = {{ tpa_cls_{mc}_gc_traverse, tpa_cls_{mc}_gc_clear }};")
        out.append("")
        return out

    def _emit_field_clear(self, out: list[str], ind: str, cls: str, fd: ir.FieldDecl) -> int:
        """`clear` of one field: the slot is emptied first, then what it held is released. Returns 1 for an
        owned field, 0 for a scalar."""
        mf = mangle(fd.name)
        if fd.type is Type.OBJ and fd.cls is not None:
            ptr, rel = self.cls_ptr(fd.cls), f"tpa_cls_{mangle(fd.cls)}_release"
        elif fd.type is Type.F64_ARRAY:
            ptr, rel = "tpa_f64_list *", "tpa_f64_release"
        elif fd.type in (Type.STR, Type.STR_OPT, Type.BYTES):
            ptr, rel = "tpa_str *", "tpa_str_release"
        elif fd.type in STR_LISTS:
            ptr, rel = "tpa_str_list *", "tpa_str_list_release"
        elif fd.type is Type.BOOL_ARRAY:
            ptr, rel = "tpa_i64_list *", "tpa_i64_release"
        elif fd.type is Type.OBJ_LIST:
            ptr, rel = "tpa_obj_list *", "tpa_obj_list_release"
        elif fd.type is Type.DICT:
            ptr, rel = "tpa_dict *", "tpa_dict_release"
        elif fd.type in (Type.DICT_LIST, *ir.LIST_LISTS):
            ptr, rel = "tpa_obj_list *", "tpa_obj_list_release"
        elif fd.type is Type.I64_ARRAY:
            big = self.reps.field_list_big(cls, fd.name)
            ptr, rel = ("tpa_int_list *", "tpa_int_list_release") if big else ("tpa_i64_list *", "tpa_i64_release")
        elif fd.type is Type.I64 and self.reps.field(cls, fd.name) == TAGGED:
            out.append(f"{ind}tpa_int_clear(&p->f_{mf});")
            return 1
        else:
            return 0
        out.append(f"{ind}{{")
        out.append(f"{ind}    {ptr}f = p->f_{mf};")
        out.append(f"{ind}    p->f_{mf} = NULL;")
        out.append(f"{ind}    {rel}(f);")
        out.append(f"{ind}}}")
        return 1

    def _emit_field_release(self, out: list[str], ind: str, cls: str, fd: ir.FieldDecl) -> None:
        mf = mangle(fd.name)
        if fd.type is Type.OBJ and fd.cls is not None:
            out.append(f"{ind}tpa_cls_{mangle(fd.cls)}_release(p->f_{mf});")
        elif fd.type is Type.F64_ARRAY:
            out.append(f"{ind}tpa_f64_release(p->f_{mf});")
        elif fd.type in (Type.STR, Type.STR_OPT, Type.BYTES):
            out.append(f"{ind}tpa_str_release(p->f_{mf});")
        elif fd.type in STR_LISTS:
            out.append(f"{ind}tpa_str_list_release(p->f_{mf});")
        elif fd.type is Type.BOOL_ARRAY:
            out.append(f"{ind}tpa_i64_release(p->f_{mf});")
        elif fd.type is Type.OBJ_LIST:
            out.append(f"{ind}tpa_obj_list_release(p->f_{mf});")
        elif fd.type is Type.DICT:
            out.append(f"{ind}tpa_dict_release(p->f_{mf});")
        elif fd.type in (Type.DICT_LIST, *ir.LIST_LISTS):
            out.append(f"{ind}tpa_obj_list_release(p->f_{mf});")
        elif fd.type is Type.I64_ARRAY:
            fn = "tpa_int_list_release" if self.reps.field_list_big(cls, fd.name) else "tpa_i64_release"
            out.append(f"{ind}{fn}(p->f_{mf});")
        elif fd.type is Type.I64 and self.reps.field(cls, fd.name) == TAGGED:
            out.append(f"{ind}tpa_int_release(p->f_{mf});")

    def emit_class_ctors(self) -> list[str]:
        """Constructor wrappers `tpa_cls_<C>_new(...)` (after function prototypes so they can call `__init__`)."""
        if not self.module.classes:
            return []
        out: list[str] = []
        for decl in self.module.classes:
            mc = mangle(decl.name)
            init_fn = self.fns.get(f"{decl.name}.__init__")
            c_params: list[str] = []
            call_args: list[str] = ["obj"]
            if init_fn is not None:
                for p in init_fn.params[1:]:
                    if isinstance(p, ir.ArrayParam) and p.type in LIST:
                        c_params.append(f"{list_ptr(self.array_kind(init_fn.name, p.name, p.type))}a_{mangle(p.name)}")
                    elif isinstance(p, ir.Param) and p.type is Type.OBJ and p.cls is not None:
                        c_params.append(f"{self.cls_ptr(p.cls)}a_{mangle(p.name)}")
                    elif isinstance(p, ir.Param) and p.type in (Type.STR, Type.STR_OPT, Type.BYTES):
                        c_params.append(f"tpa_str *a_{mangle(p.name)}")          # borrowed, as `__init__` takes it
                    elif isinstance(p, ir.Param) and p.type in STR_LISTS:
                        c_params.append(f"tpa_str_list *a_{mangle(p.name)}")
                    elif isinstance(p, ir.Param) and p.type is Type.OBJ_LIST:
                        c_params.append(f"tpa_obj_list *a_{mangle(p.name)}")      # tier S2a, borrowed
                    elif isinstance(p, ir.Param) and p.type is Type.DICT:
                        c_params.append(f"tpa_dict *a_{mangle(p.name)}")          # tier S2b, borrowed
                    elif isinstance(p, ir.Param) and p.type in (Type.DICT_LIST, *ir.LIST_LISTS):
                        c_params.append(f"tpa_obj_list *a_{mangle(p.name)}")      # tier S2b (T1c: rows), borrowed
                    elif isinstance(p, ir.Param) and p.type in CTYPE:
                        ct = "tpa_int" if self.tagged_param(init_fn, p) else CTYPE[p.type]
                        c_params.append(f"{ct} a_{mangle(p.name)}")
                    call_args.append(f"a_{mangle(p.name)}")
            c_params.append(f"tpa_cls_{mc} **out")
            kind = optionals.held(decl.name)
            if kind is not None:
                out += self._emit_held(mc, kind, kind == "int" and self.reps.field(decl.name, "v") == TAGGED)
                continue
            out.append(f"static int tpa_cls_{mc}_new({', '.join(c_params)}) TPA_UNUSED;")
            out.append(f"static int tpa_cls_{mc}_new({', '.join(c_params)})")
            out.append("{")
            if self.gc_class(decl.name):
                # PR-O2c: the collector's safepoint, before the allocation: every argument is held by the caller
                # (an owned temporary, an owned local, a borrowed parameter its caller holds, a field of a live
                # object) and `__init__` has not started
                out.append(f"    tpa_cls_{mc} *obj;")
                out.append("    tpa_gc_safepoint();")
                out.append(f"    obj = (tpa_cls_{mc} *)calloc(1, sizeof(tpa_cls_{mc}));")
            else:
                out.append(f"    tpa_cls_{mc} *obj = (tpa_cls_{mc} *)calloc(1, sizeof(tpa_cls_{mc}));")
            out.append("    if (obj == NULL) {")
            if init_fn is not None:
                for p in init_fn.params[1:]:
                    if self.del_owned_param(init_fn, p):         # PR-D1a: the constructor owns what it was given
                        out.append(f"        tpa_cls_{mangle(p.cls)}_release(a_{mangle(p.name)});")
            out.append('        tpa_raise(TPA_MemoryError, "");')
            out.append("        return -1;")
            out.append("    }")
            out.append("    obj->rc = 1;")
            if decl.has_del:
                out.append("    TPA_DEL_NEW();")
            if decl.is_exc or decl.native in _NAT:
                out.append(f"    obj->xdtor = tpa_cls_{mc}_dtor;")
            if self.gc_class(decl.name):
                out.append(f"    tpa_gc_track(&obj->gc, &tpa_cls_{mc}_gc_type);")
            for fd in decl.field_decls:
                if fd.type is Type.I64 and self.reps.field(decl.name, fd.name) == TAGGED:
                    out.append(f"    obj->f_{mangle(fd.name)} = TPA_INT_ZERO;")
            if init_fn is not None:
                out.append(f"    if (tpf_{mangle(init_fn.name)}({', '.join(call_args)}) != 0) {{")
                out.append(f"        tpa_cls_{mc}_release(obj);")
                out.append("        return -1;")
                out.append("    }")
            out.append("    *out = obj;")
            out.append("    return 0;")
            out.append("}")
            if decl.name in self.del_set:
                out += self._emit_del_vt(decl)
        out.append("")
        return out

    def _emit_held(self, mc: str, kind: str, tagged: bool) -> list[str]:
        """#713: the value of an `int | None` (`float`, `bool`) that is not None, without an allocation when the number fits
        beside a tag bit (`TPA_HELD*`, tp_aot.h): the word is then no pointer. A number that does not fit is a counted
        object as any instance is."""
        t = f"tpa_cls_{mc}"
        ct = "tpa_int" if tagged else {"int": "int64_t", "float": "double", "bool": "int"}[kind]
        if tagged:              # (a small `tpa_int` is a tagged word already)
            fits, word, back = "tpa_int_is_small(v)", "(uint64_t)v", "(tpa_int)(uintptr_t)p"
        elif kind == "int":
            fits, word, back = "TPA_HELD_I64_FITS(v)", "TPA_HELD_I64(v)", "TPA_HELD_TO_I64(p)"
        elif kind == "float":
            fits, word, back = "tpa_held_f64_fits(v)", "tpa_held_f64(v)", "tpa_held_to_f64((uint64_t)(uintptr_t)p)"
        else:
            fits, word, back = "1", "TPA_HELD_I64(v)", "(int)TPA_HELD_TO_I64(p)"
        return [f"static inline {ct} {t}_get(const {t} *p) TPA_UNUSED;",
                f"static inline {ct} {t}_get(const {t} *p) {{ return TPA_HELD(p) ? {back} : p->f_v; }}",
                f"static inline int {t}_new({ct} v, {t} **out) TPA_UNUSED;",
                f"TPA_COLD int {t}_box({ct} v, {t} **out)", "{",
                f"    {t} *obj = ({t} *)calloc(1, sizeof({t}));",
                "    if (obj == NULL) {", '        return tpa_raise(TPA_MemoryError, "");', "    }",
                "    obj->rc = 1;",
                "    tpa_int_retain(v);" if tagged else "",
                "    obj->f_v = v;", "    *out = obj;", "    return 0;", "}",
                f"static inline int {t}_new({ct} v, {t} **out)", "{",
                f"    if ({fits}) {{ *out = ({t} *)(uintptr_t)({word}); return 0; }}",
                f"    return {t}_box(v, out);", "}"]

    def _emit_del_vt(self, decl: ir.ClassDecl) -> list[str]:
        """PR-D1a: the class record the explicit-stack release reads (runtime `tpa_del_drop`): the finalizer call and the
        fields' release in `__init__` order (a class-typed field of a class in DelSet hands the object back when its
        count reached zero; everything else is released in place)."""
        mc = mangle(decl.name)
        order = self.cls_analysis.del_fields.get(decl.name, ())
        cases: list[list[str]] = []
        if decl.name in self.cls_analysis.weak_targets:     # #735: after `__del__`, before the fields, as CPython clears them
            cases.append(["if (p->wk != NULL) { p->wk->nat = NULL; p->wk = NULL; }", "return NULL;"])
        for fname in order:
            fd = self.cls_analysis.field_map[(decl.name, fname)]
            mf = mangle(fd.name)
            body: list[str] = []
            if fd.type is Type.OBJ and fd.cls in self.del_set:
                cm = mangle(fd.cls)
                body += [f"tpa_cls_{cm} *c = p->f_{mf};", f"p->f_{mf} = NULL;",
                         f"if (c != NULL && TPA_RC_DEC_IS_ZERO(c)) {{ *cvt = &tpa_cls_{cm}_dt; return c; }}", "return NULL;"]
            else:
                tmp: list[str] = []
                self._emit_field_release(tmp, "", decl.name, fd)
                if not tmp:
                    continue
                body += tmp + ["return NULL;"]
            cases.append(body)
        out = [f"static void *tpa_cls_{mc}_dfield(void *v, unsigned i, const tpa_del_vt **cvt) TPA_UNUSED;",
               f"static void *tpa_cls_{mc}_dfield(void *v, unsigned i, const tpa_del_vt **cvt)", "{",
               f"    tpa_cls_{mc} *p = (tpa_cls_{mc} *)v;", "    (void)p; (void)cvt;", "    switch (i) {"]
        for i, body in enumerate(cases):
            out.append(f"    case {i}: {{")
            out += [f"        {x}" for x in body]
            out.append("    }")
        out += ["    default: return NULL;", "    }", "}"]
        run = "NULL"
        if decl.has_del:
            run = f"tpa_cls_{mc}_drun"
            fn = f"tpf_{mangle(decl.name + '.__del__')}"
            out += [f"static void tpa_cls_{mc}_drun(void *v)", "{",
                    f"    tpa_cls_{mc} *p = (tpa_cls_{mc} *)v;", "    tpa_del_ctx c;", "    int st;",
                    "    tpa_del_enter(&c);",
                    "    TPA_RC_INC(p);                          /* the count is 1 during the call */",
                    "    TPA_RC_INC(p);                          /* ... and the callee owns `self` */",
                    f"    st = {fn}(p);", "    tpa_del_leave(&c, st);",
                    "    if (TPA_RC_LOAD(p) != 1) { tpa_del_resurrected(); }", "    TPA_DEL_FREED();", "}"]
        out.append(f"static const tpa_del_vt tpa_cls_{mc}_dt = {{ {run}, tpa_cls_{mc}_dfield, {len(cases)}u }};")
        return out

    def tuple_kinds(self, f: ir.Function) -> tuple[Type, ...] | None:
        """The element types of the tuple `f` returns, when it does and they are scalars."""
        if f.returns is not Type.OBJ:
            return None
        kinds = ir.aot_tuple_kinds(f)
        # (str: S2a; #443 S2: the element lists of a returned list of tuples)
        return kinds if kinds is not None and all(
            k in CTYPE or k in TUPLE_LISTS or k is Type.STR
            or (k is Type.OBJ and i < len(f.tuple_cls) and f.tuple_cls[i] is not None)     # #443 S2 step B
            for i, k in enumerate(kinds)) else None

    def tuple_list_kind(self, f: ir.Function, i: int, k: Type) -> str:
        """#443 S2: the kind of the list element `i` (of type `k`) of the tuple `f` returns."""
        if k is Type.STR_LIST:
            return "str"
        if k is Type.I64_ARRAY:
            return "int" if self.reps.list_big(f.name, RETURNED(i)) else "i64"
        return LIST[k][0]

    def obj_list_wrappers(self) -> list[str]:
        """Tier S2a: the `void *` retain / release a list of each element class carries."""
        out = []
        for cls in sorted(self.list_elem_classes):
            mc = mangle(cls)
            out.append(f"static void tpa_cls_{mc}__vret(void *p) {{ tpa_cls_{mc}_retain((tpa_cls_{mc} *)p); }}")
            out.append(f"static void tpa_cls_{mc}__vrel(void *p) {{ tpa_cls_{mc}_release((tpa_cls_{mc} *)p); }}")
        return out

    @functools.cached_property
    def grown(self) -> frozenset[str]:
        return frozenset(self.grown_kinds())

    def grown_kinds(self) -> list[str]:
        """Tier S2a: the list kinds ("f64", "i64", "int") some function changes the length of, sorted."""
        kinds = set()
        for f in self.fns.values():
            types = {p.name: p.type for p in f.params if isinstance(p, ir.ArrayParam)
                     or (isinstance(p, ir.Param) and p.type in STR_LISTS)}     # (a list[str] parameter grows too)
            types.update(f.locals)
            for s in f.body:
                for n in rep_mod.walk(s):
                    if isinstance(n, ir.LIST_GROW_NODES + ir.LIST_SHRINK_NODES) \
                            and (types.get(n.array) in LIST or types.get(n.array) in STR_LISTS):
                        # (a list of class instances, OBJ_LIST, is always growable: no define)
                        kinds.add(self.array_kind(f.name, n.array, types[n.array]))
        return sorted(kinds)

    def array_kind(self, fn: str, name: str, t: Type) -> str:
        """The kind of the list `name` of function `fn` (of array type `t`)."""
        if t in STR_LISTS:
            return "str"                                     # tier S2a
        if t is Type.I64_ARRAY:
            return "int" if self.reps.list_big(fn, name) else "i64"
        return LIST[t][0]

    def ret_kind(self, f: ir.Function) -> str:
        """The kind of the list function `f` returns."""
        if f.returns is Type.I64_ARRAY:
            return "int" if self.reps.return_big(f.name) else "i64"
        return LIST[f.returns][0]

    def tagged_param(self, f: ir.Function, p: object) -> bool:
        return isinstance(p, ir.Param) and p.type is Type.I64 and self.reps.name(f.name, p.name) == TAGGED

    def owned_param(self, f: ir.Function, p: object) -> bool:
        """A TAGGED or class parameter the body assigns: the caller's value is borrowed, so the body works on an owned copy."""
        if self.tagged_param(f, p):
            return p.name in assigned_names(f)                                   # type: ignore[attr-defined]
        if isinstance(p, ir.Param) and p.type is Type.OBJ and p.cls is not None:
            if self.del_owned_param(f, p):
                return False                       # PR-D1a: owned by the callee already, no borrowed original
            return p.name in assigned_names(f)
        if isinstance(p, ir.Param) and p.type is Type.OBJ_LIST and self.del_owned_param(f, p):
            return False                           # PR-D1c: owned by the callee already, no borrowed original
        if isinstance(p, ir.Param) and p.type in (Type.STR, *STR_LISTS, Type.STR_OPT, Type.BYTES, Type.OBJ_LIST, Type.DICT,
                                                  Type.DICT_LIST, *ir.LIST_LISTS):
            return p.name in assigned_names(f)                                   # tier S1, S2a, S2b
        return False

    def param_c(self, f: ir.Function, p: object) -> str:
        """The C name of a parameter (`pv_` for the borrowed original of an owned one)."""
        return ("pv_" if self.owned_param(f, p) else "v_") + mangle(p.name)       # type: ignore[attr-defined]

    def out_ctype(self, f: ir.Function, kind: Type, rep: str, i: int = 0) -> str:
        if kind is Type.OBJ and i < len(f.tuple_cls) and f.tuple_cls[i] is not None:
            return self.cls_ptr(f.tuple_cls[i])     # #443 S2 step B: an instance element, a new reference
        if kind is Type.STR_LIST:
            self.uses_str = True
            return "tpa_str_list *"                 # #443 S2: an element list, a new reference
        if kind in LIST:
            return list_ptr(self.tuple_list_kind(f, i, kind))
        if kind is Type.STR:
            self.uses_str = True
            return "tpa_str *"                      # tier S2a: a str element of a returned tuple, a new reference
        return "tpa_int" if kind is Type.I64 and rep == TAGGED else CTYPE[kind]

    def signature(self, f: ir.Function) -> str:
        params = []
        for p in f.params:
            if isinstance(p, ir.ArrayParam) and p.type in LIST:
                params.append(f"{list_ptr(self.array_kind(f.name, p.name, p.type))}v_{mangle(p.name)} TPA_UNUSED")
            elif isinstance(p, ir.Param) and p.type is Type.OBJ and p.cls is not None:
                params.append(f"{self.cls_ptr(p.cls)}{self.param_c(f, p)} TPA_UNUSED")
            elif isinstance(p, ir.Param) and p.type in (Type.STR, Type.STR_OPT, Type.BYTES):
                self.uses_str = True
                params.append(f"tpa_str *{self.param_c(f, p)} TPA_UNUSED")     # borrowed from the caller
            elif isinstance(p, ir.Param) and p.type in STR_LISTS:
                self.uses_str = True
                params.append(f"tpa_str_list *{self.param_c(f, p)} TPA_UNUSED")
            elif isinstance(p, ir.Param) and p.type is Type.OBJ_LIST:
                params.append(f"tpa_obj_list *{self.param_c(f, p)} TPA_UNUSED")      # tier S2a, borrowed
            elif isinstance(p, ir.Param) and p.type is Type.DICT:
                self.uses_str = self.uses_dict = True
                params.append(f"tpa_dict *{self.param_c(f, p)} TPA_UNUSED")          # tier S2b, borrowed
            elif isinstance(p, ir.Param) and p.type in (Type.DICT_LIST, *ir.LIST_LISTS):
                self.uses_str = self.uses_dict = True
                params.append(f"tpa_obj_list *{self.param_c(f, p)} TPA_UNUSED")      # tier S2b, borrowed
            elif isinstance(p, ir.Param) and p.type in CTYPE:
                ct = "tpa_int" if self.tagged_param(f, p) else CTYPE[p.type]
                params.append(f"{ct} {self.param_c(f, p)} TPA_UNUSED")
            else:
                params.append(f"int v_{mangle(p.name)} TPA_UNUSED")        # reported by `_Fn.run`
        kinds = self.tuple_kinds(f)
        if f.returns in LIST:
            params.append(f"{list_ptr(self.ret_kind(f))}*out")
        elif f.returns is Type.OBJ and f.return_cls is not None:
            params.append(f"{self.cls_ptr(f.return_cls)}*out")
        elif f.returns in (Type.STR, Type.STR_OPT, Type.BYTES):
            self.uses_str = True
            params.append("tpa_str **out")                                    # a new reference the caller owns
        elif f.returns in STR_LISTS:
            self.uses_str = True
            params.append("tpa_str_list **out")
        elif f.returns is Type.OBJ_LIST:
            params.append("tpa_obj_list **out")                               # tier S2a, a new reference
        elif f.returns is Type.DICT:
            self.uses_str = self.uses_dict = True
            params.append("tpa_dict **out")                                   # tier S2b, a new reference
        elif f.returns in (Type.DICT_LIST, *ir.LIST_LISTS):
            self.uses_str = self.uses_dict = True
            params.append("tpa_obj_list **out")                               # tier S2b, a new reference
        elif kinds is not None:
            params += [f"{self.out_ctype(f, k, self.reps.element(f.name, i), i)} *out{i}" for i, k in enumerate(kinds)]
        elif f.returns in CTYPE:
            params.append(f"{self.out_ctype(f, f.returns, self.reps.returns(f.name))} *out")
        return f"static int tpf_{mangle(f.name)}({', '.join(params) or 'void'})"

    def prototype(self, f: ir.Function) -> str:
        return self.signature(f) + " TPA_UNUSED;"


MODULE_LIST = "tplist"                                 # #443: modlists.PREFIX
_TP_TEMP = re.compile(r"_tp[tfr]\d+(?:__\d+)*")        # tier T1c: the tuple pass's hidden lists (fresh, never shared)
_COL_READS = frozenset({"Len", "Index", "StrListLen", "StrListIndex", "ObjListLen", "ObjListIndex"})
# what a critical section of a list of tuples never runs (L1 to L3): program code, a print, a program Lock or Event, a wait,
# a second container lock
_REGION_FORBIDDEN = re.compile(r"\btpf_\w+|\btpa_print\w*|\bfwrite\(|\bputs\(|\btpa_lock_acquire\(|\btpa_event_wait\(|"
                               r"\btpa_thread_join\(|\btpa_lock_obj2?\(|\btpa_hold_io2?\(|\btpa_s_\w+\(")
_LOOPS = classes_mod.LOOPS

# tier S3c: what a `try ... finally` was asked to do after its `finally` block, held in the statement's `pend` local
PEND_EXC, PEND_RET, PEND_BREAK, PEND_CONTINUE = 1, 2, 3, 4


@dataclasses.dataclass
class _Fin:
    """One `try ... finally` being emitted (tier S3c): its pending-action local, the four locals that hold a pending
    exception while the `finally` block runs (the record is free for the block's own handlers), its labels, and what
    the covered part asked of it (`needs`: "return", "break", "continue")."""

    n: int
    pend: str
    text: str
    rtext: str
    cls: str
    argk: str
    needs: set[str] = dataclasses.field(default_factory=set)
    kp: str = ""            # PR-D1b: the pending exception's keep record while the `finally` block runs, and the handled pointer saved
    saved: str = ""
    obj: str = ""           # tier S3d: the pending exception's object (a user exception class instance) while the block runs

    @property
    def catch(self) -> str:
        return f"tp_fcatch{self.n}"

    @property
    def fin(self) -> str:
        return f"tp_fin{self.n}"

    @property
    def discard(self) -> str:
        return f"tp_fdisc{self.n}"

    @property
    def done(self) -> str:
        return f"tp_fdone{self.n}"


# What a temporary or a name of exact release may hold besides an instance: a list (`[]` + class) or a dict (`{}` + class) of them
_WHOLE_DICT = (ir.DictHasValue, ir.DictHasItem, ir.DictView, ir.DictViewStr, ir.DictItems, ir.DictCompare, ir.DictStr, ir.DictCopy,
               ir.DictSetDefault)
_HELD = {"[]": ("tpa_obj_list *", "tpa_obj_list_release"), "{}": ("tpa_dict *", "tpa_dict_release")}


class _Fn:
    def __init__(self, g: _Gen, f: ir.Function) -> None:
        self.g = g
        self.f = f
        self.lines: list[str] = []
        self.depth = 1
        self.temps: list[tuple[str, str, str]] = []        # (C type, name, initialiser)
        self.cur: int | None = None
        self.cleanup_used = False
        self.catches: list[str] = []            # tier S3b: the labels of the enclosing `try` bodies (innermost last)
        self.catch_used: set[str] = set()
        self.tries = 0
        # tier S3c: the loops and `finally` constructs around the statement being emitted (innermost last): ("loop", None),
        # ("fin", _Fin) while the covered part of a `try ... finally` is emitted, ("finbody", _Fin) in its `finally` block
        self.scopes: list[tuple[str, "_Fin | None"]] = []
        self.bind_kind: str | None = None       # the kind of the list a creation on the right of an assignment or a return becomes
        self.held: list[str] = []               # tier T1c: the unlock statements of the container locks held (innermost last)
        self.loop_next: tuple[str, str] | None = None   # tier T1c: (list, index) of the `for` step being emitted under the lock
        # tier T1c: the element lists of the lists of tuples of this function (tuples.py) -> (their group, may it be
        # shared); a shared group is guarded by ONE lock, the stripe of its first element list, held by the critical
        # sections the tuple pass wrote (ir.TupleLock) or by a single element read (`col_hold`)
        groups = getattr(g.module, "tuple_groups", {}).get(f.name, {})
        self.tcols_all: dict[str, tuple[str, ...]] = {c: grp for c, (grp, _) in groups.items()}
        self.tgroups: dict[str, tuple[str, ...]] = {c: grp for c, (grp, sh) in groups.items() if sh}
        self.held_cols: set[str] = set()
        self.held_objs: set[str] = set()
        self.tregions: list[tuple[str, list[str], list[str], int] | None] = []
        self.tregion_ended: dict[tuple[str, ...], tuple[str, list[str], list[str], int] | None] = {}
        body = g.bodies.get(f.name)
        self.orig: list[ast.stmt] = resume.statements(body) if body is not None else []   # type: ignore[arg-type]
        self.found: list[Finding] = []
        self.types: dict[str, Type] = {}
        for p in f.params:
            if isinstance(p, (ir.Param, ir.ArrayParam)):
                self.types[p.name] = p.type
        self.types.update(f.locals)
        self.tagged_slots: list[str] = []        # TAGGED temporaries: released at the cleanup point
        self.str_slots: list[str] = []           # `char *` temporaries (a formatted TAGGED int): freed there too
        self.obj_slots: list[tuple[str, str]] = []   # (cls, slot_name) class temporaries: released at cleanup
        self.stmt_oslots: list[tuple[str, str]] = []  # the class temporaries the statement being emitted wrote (no finalizer)
        self.stmt_omark = 0                           # where the innermost statement's part of `stmt_oslots` starts
        self.list_slots: list[tuple[str, str]] = []  # (kind, slot_name) retained mutable list field reads
        self.pystr_slots: list[str] = []         # tier S1: `tpa_str *` temporaries, each owns its value; released at cleanup
        self.excobj_slots: list[str] = []        # tier S3d: exception objects a `finally` holds; released at cleanup
        self.objlist_slots: list[str] = []       # tier S2a: `tpa_obj_list *` temporaries, released at cleanup
        self.strlist_slots: list[str] = []       # tier S1b: `tpa_str_list *` temporaries, the same
        self.dict_slots: list[str] = []          # tier S2b: `tpa_dict *` temporaries, the same
        self.dictiter_slots: list[str] = []      # ... and `tpa_dict_iter` loop iterators, ended there
        self.dtup_slots: list[str] = []          # ... and `tpa_dtup *` tuple keys, released there
        self.dslots: list[tuple[str, str]] = []  # PR-D1a: (cls, slot) of the DelSet temporaries the current statement holds
        self.stored_once = self.hidden_stores()
        self.carried: list[str] = []             # #735: the slots of `stored_once` names of the current source statement
        self.hidden_pending: list[str] = []      # PR-D1c: hidden list names bound in the current source statement
        # PR-D1b: the handlers (and `finally` blocks passing an exception) being emitted, innermost last: (the keep record
        # variable, the saved handled-exception variable); the depth of that stack at each enclosing catch label / scope
        self.hscopes: list[tuple[str, str]] = []
        self.catch_hdepth: list[int] = []
        self.scope_hdepth: list[int] = []
        self.fgv: str | None = None              # the frame group a catching frame shares with the exception it caught
        # PR-D1d: the entry's top-level statements, each with whether it can fail (the shutdown check of its globals)
        self.top: list[tuple[ir.Stmt, int | None, bool]] = []
        self.fails = 0
        self.nest = 0                            # the statements being emitted around the current one
        self.assigned: set[str] = assigned_names(f)
        self.regions = g.alloc_plan.fn_regions(f.name)      # PR-O2b: class -> its region in this function
        self.borrowed_locals: set[str] = self._find_borrowed_locals(f)

    def _find_borrowed_locals(self, f: ir.Function) -> set[str]:
        """Elision condition 3: a class local initialized once at top level from an immutable field of
        an unrebound owner (param or local) may be borrowed with no retain/release."""
        if not f.local_classes:
            return set()
        counts: dict[str, int] = {}
        for s in f.body:
            for n in rep_mod.walk(s):
                if isinstance(n, ir.Assign):
                    counts[n.target] = counts.get(n.target, 0) + 1
        out: set[str] = set()
        for s in f.body:
            if isinstance(s, ir.Assign) and s.target in f.local_classes and counts.get(s.target, 0) == 1 \
                    and not self.is_region_local(s.target):
                v = s.value
                if (isinstance(v, ir.FieldGet) and v.type is Type.OBJ
                        and self.g.cls_analysis.field_elidable(v.cls, v.field)
                        and isinstance(v.obj, ir.Local) and v.obj.name not in self.assigned
                        and not self.is_region_local(v.obj.name)):
                    out.add(s.target)
        return out

    # -- tier T1b: shared operands

    def shared_name(self, name: str) -> bool:
        """May the variable `name` hold an object shared between threads? (False in a program without threads.)
        Tier T1c: an element list of a shared list of tuples answers False: its lock is the list of tuples' one lock,
        which the tuple pass's critical sections (or `col_hold`) take, never the element list's own; the pass's own
        hidden lists (fresh copies and displays, `_tpt` / `_tpf` / `_tpr`) are never shared."""
        if not self.g.threaded:
            return False
        if name in self.tgroups:
            return False
        if _TP_TEMP.fullmatch(name) and (self.types.get(name) in LIST or self.types.get(name) in STR_LISTS
                                          or self.types.get(name) in (Type.OBJ_LIST, Type.DICT_LIST)):
            return False
        shared = self.g.escape.shared_var(self.f.name, name)
        if shared and name in self.tcols_all:
            self.bad("aot/thread-share", name, f"`{name}` is an element list of a list of tuples the thread-escape "
                     "analysis says another thread may reach, but the tuple pass wrote no lock for it (an internal "
                     "disagreement; please report it)")
        return shared

    def shared_expr(self, e: ir.Expr) -> bool:
        """The same for an expression: a local by its name, anything else (a field read, a call) conservatively when its
        class may be shared."""
        if not self.g.threaded:
            return False
        if isinstance(e, ir.Local):
            return self.shared_name(e.name)
        return True

    def shared_str_list(self, e: ir.Expr) -> bool:
        """Is the list of str `e` possibly shared (the locked growth helpers of tier T1b apply)?"""
        if not self.shared_expr(e):
            return False
        self.g.shared_raw.add("str")
        self.g.uses_shared = True
        return True

    def shared_raw_list(self, name: str) -> str | None:
        """The kind ("i64", "f64", "int" or "str") when `name` is a list that may be shared and whose operations take the locked
        helpers (a raw list; a big-capable or str list only when some function changes the length of that kind: a list of fixed
        length is guarded by its own lock in tp_aot_int.h and tp_aot_str.h), else None."""
        if not self.shared_name(name):
            return None
        t = self.types.get(name)
        if t not in LIST and t not in STR_LISTS:
            return None
        kind = self.kind(name)
        if kind in ("int", "str") and kind not in self.g.grown:
            return None                       # a fixed-length big-capable list: its own helpers lock (tp_aot_int.h)
        self.g.shared_raw.add(kind)
        self.g.uses_shared = True
        return kind

    # -- tier T1c: container locks around one whole operation

    def lk_list(self, name: str) -> tuple[str, str] | None:
        """The lock of the list `name` when another thread may reach it: ("v_name", "io") for a list that carries its
        own flag (a big-capable list of int, a list of str), ("v_name", "obj") for one guarded by its address's stripe
        (a raw list of int, float or bool, a list of instances, of dicts, of lists); None for a list no thread shares."""
        if not self.shared_name(name):
            return None
        t = self.types.get(name)
        ptr = f"v_{mangle(name)}"
        if t in STR_LISTS:
            return ptr, "io"
        if t in LIST:
            return ptr, ("io" if self.kind(name) == "int" else "obj")
        if t in (Type.OBJ_LIST, Type.DICT_LIST) or t in ir.LIST_LISTS:
            return ptr, "obj"
        return None

    def lk_dict(self, e: ir.Expr, c: str) -> tuple[str, str] | None:
        """The in-object lock of the dict or set `e` (C expression `c`) when another thread may reach it."""
        return (c, "io") if self.shared_expr(e) else None

    def lk_objlist(self, e: ir.Expr, c: str) -> tuple[str, str] | None:
        """The stripe lock of the list of instances, dicts or lists `e` (C expression `c`) when another thread may reach it."""
        if isinstance(e, ir.Local) and e.name in self.tgroups:     # tier T1c: an element list of a list of tuples
            return None if e.name in self.held_cols else (f"v_{mangle(self.tgroups[e.name][0])}", "obj")
        return (c, "obj") if self.shared_expr(e) else None

    @contextlib.contextmanager
    def guard(self, *items: tuple[str, str] | None):
        """Emit the statements of the block under the container locks of `items` (design 4.4.1, tier T1c): the stripes
        first (two in stripe order), then the in-object locks (two in address order, held so the runtime's own locking of
        the same flag is skipped); a failure inside gives them back (`fail`). Nothing for a container no thread shares."""
        objs: list[str] = []
        ios: list[str] = []
        for it in items:
            if it is None:
                continue
            bucket = objs if it[1] == "obj" else ios
            if it[0] not in bucket:
                bucket.append(it[0])
        if not objs and not ios:
            yield
            return
        if self.held_cols or self.held_objs:
            self.bad("aot/thread-share", objs[0] if objs else ios[0], "a container lock taken inside the critical "
                     "section of a list of tuples has no lock order here")
            yield
            return
        if len(objs) > 2 or len(ios) > 2:
            self.bad("aot/thread-share", objs[0] if objs else ios[0], "an operation on more than two containers another "
                     "thread may reach at once has no lock order here")
            yield
            return
        self.g.uses_shared = True
        locks: list[str] = []
        unlocks: list[str] = []
        if len(objs) == 1:
            locks.append(f"tpa_lock_obj({objs[0]});")
            unlocks.append(f"tpa_unlock_obj({objs[0]});")
        elif objs:
            locks.append(f"tpa_lock_obj2({objs[0]}, {objs[1]});")
            unlocks.append(f"tpa_unlock_obj2({objs[0]}, {objs[1]});")
        if len(ios) == 1:
            locks.append(f"tpa_hold_io(TPA_IO({ios[0]}), {ios[0]});")
            unlocks.insert(0, f"tpa_unhold_io(TPA_IO({ios[0]}), {ios[0]});")
        elif ios:
            a, b = ios[0], ios[1]
            locks.append(f"tpa_hold_io2(TPA_IO({a}), {a}, TPA_IO({b}), {b});")
            unlocks.insert(0, f"tpa_unhold_io2(TPA_IO({a}), {a}, TPA_IO({b}), {b});")
        for x in locks:
            self.emit(x)
        self.held.append(" ".join(unlocks))
        try:
            yield
        finally:
            self.held.pop()
            self.emit(" ".join(unlocks))

    def lguard(self, *names: str):
        """`guard` of the lists `names` (each when shared)."""
        return self.guard(*(self.lk_list(n) for n in names))

    # -- tier T1c: a shared list of tuples, one lock for all its element lists

    def obj_shared(self, name: str) -> bool:
        return self.g.threaded and self.g.escape.shared_var(self.f.name, name)

    def st_TupleLock(self, s: ir.TupleLock) -> None:
        """The critical section the tuple pass wrote around one operation on lists of tuples (or one list of tuples
        field): the stripe of each shared list of tuples' first element list (two in stripe order), or the instance's
        stripe. Nothing for a list or an instance no other thread reaches. Inside, the element list operations take no
        lock of their own; a failure gives the lock back first (`fail`), as every container lock does (L2)."""
        if not s.acquire and s.other_path:
            r = self.tregion_ended.get(s.names)
            if r is not None:
                self.emit(r[0])
            return
        if not s.acquire:
            r = self.tregions.pop() if self.tregions else None
            self.tregion_ended[s.names] = r
            if r is None:
                return
            unlock, cols, objs, start = r
            self.held.pop()
            self.held_cols.difference_update(cols)
            self.held_objs.difference_update(objs)
            self.emit(unlock)
            # (L1 to L3 for the section just written: no program code, no print, no other container lock, no wait)
            body = "\n".join(self.lines[start:-1])
            m = _REGION_FORBIDDEN.search(body)
            if m is not None:
                self.bad("aot/thread-share", s.names[0], f"the operation on `{s.names[0]}` (a list of tuples another "
                         f"thread may reach) would run `{m.group(0)}` under its lock (program code, a print, a wait or a "
                         "second container lock); bind the value to a name first")
            return
        if self.held_cols or self.held_objs or self.held:
            self.tregions.append(None)
            self.bad("aot/thread-share", s.names[0], "a list of tuples operation inside another critical section has no "
                     "lock order here")
            return
        if s.obj:
            o = s.names[0]
            if not self.obj_shared(o):
                self.tregions.append(None)
                return
            ptr = f"v_{mangle(o)}"
            lock, unlock, cols, objs = f"tpa_lock_obj({ptr});", f"tpa_unlock_obj({ptr});", [], [ptr]
        else:
            grps: list[tuple[str, ...]] = []
            for n in s.names:
                g = self.tgroups.get(n)
                if g is not None and g not in grps:
                    grps.append(g)
            if not grps:
                self.tregions.append(None)
                return
            if len(grps) > 2:
                self.tregions.append(None)
                self.bad("aot/thread-share", s.names[0], "an operation on more than two lists of tuples another thread "
                         "may reach at once has no lock order here")
                return
            ptrs = [f"v_{mangle(g[0])}" for g in grps]
            if len(ptrs) == 1:
                lock, unlock = f"tpa_lock_obj({ptrs[0]});", f"tpa_unlock_obj({ptrs[0]});"
            else:
                lock, unlock = f"tpa_lock_obj2({ptrs[0]}, {ptrs[1]});", f"tpa_unlock_obj2({ptrs[0]}, {ptrs[1]});"
            cols, objs = [c for g in grps for c in g], []
        self.g.uses_shared = True
        self.emit(lock)
        self.held.append(unlock)
        self.held_cols.update(cols)
        self.held_objs.update(objs)
        self.tregions.append((unlock, cols, objs, len(self.lines)))

    def col_free(self, name: str) -> tuple[str, ...] | None:
        """The group of `name` when it is an element list of a shared list of tuples whose lock is not held here."""
        g = self.tgroups.get(name)
        if g is None or name in self.held_cols:
            return None
        return g

    def col_free_e(self, e: ir.Expr) -> tuple[str, ...] | None:
        return self.col_free(e.name) if isinstance(e, ir.Local) else None

    @contextlib.contextmanager
    def col_hold(self, group: tuple[str, ...]):
        """One element read (or a length) of a shared list of tuples outside the pass's sections: under the list of
        tuples' lock, the value taken (retained) into a temporary before the unlock."""
        if self.held:
            self.bad("aot/thread-share", group[0], "an element of a list of tuples another thread may reach is read "
                     "under another container lock, which has no lock order here")
        ptr = f"v_{mangle(group[0])}"
        self.g.uses_shared = True
        self.emit(f"tpa_lock_obj({ptr});")
        self.held.append(f"tpa_unlock_obj({ptr});")
        self.held_cols.update(group)
        try:
            yield
        finally:
            self.held.pop()
            self.held_cols.difference_update(group)
            self.emit(f"tpa_unlock_obj({ptr});")

    def col_op_check(self, node: object) -> None:
        """A guard of the emitter itself: an operation on an element list of a shared list of tuples other than a read
        happens only inside one of the tuple pass's critical sections (else a tuple could be seen half changed)."""
        kind = type(node).__name__
        if kind in _COL_READS:
            return
        for fl in dataclasses.fields(node):                                 # type: ignore[arg-type]
            v = getattr(node, fl.name)
            names: tuple = ()
            if fl.name in ("array", "src", "other", "left", "right") and isinstance(v, str):
                names = (v,)
            elif fl.name == "arrays" and isinstance(v, tuple):
                names = tuple(x for x in v if isinstance(x, str))
            elif fl.name == "value" and isinstance(v, ir.Local) and kind.startswith(("StrList", "ObjList", "ForObjList")):
                names = (v.name,)
            for n in names:
                if n in self.tgroups and n not in self.held_cols:
                    self.bad("aot/thread-share", n, f"`{n}`, an element list of a list of tuples another thread may "
                             f"reach, is changed ({kind}) outside the list's lock (an internal error; please report it)")

    # -- PR-O2b scope regions

    def is_region_local(self, name: str) -> bool:
        """A local of a class that is region in this function (never a parameter, never a virtual local): its
        C type is the region pointer, it is never counted and never released."""
        return (name in self.f.local_classes and not self.is_virtual(name)
                and self.f.local_classes[name][0] in self.regions)

    def expr_region_cls(self, e: ir.Expr) -> str | None:
        """The class of `e` when `e` is a region pointer (the emitter's twin of `alloc._RegionAnalysis.region_valued`)."""
        if isinstance(e, ir.Local):
            return self.f.local_classes[e.name][0] if self.is_region_local(e.name) else None
        if isinstance(e, ir.FieldGet):
            if self.expr_region_cls(e.obj) is None:
                return None
            fd = self.g.cls_analysis.field_map.get((e.cls, e.field))
            return fd.cls if fd is not None and fd.cls is not None and fd.cls in self.regions else None
        if isinstance(e, ir.New):
            return e.cls if e.cls in self.regions else None
        return None

    def reg_ptr(self, cls: str) -> str:
        return f"{self.g.region_struct(self.f.name, cls)} *"

    def region_var(self, cls: str) -> str:
        return f"rg_{mangle(cls)}"

    def no_region(self, e: ir.Expr, what: str) -> bool:
        """The analysis keeps region pointers away from `what`; a slip is a finding, never wrong C."""
        if self.expr_region_cls(e) is not None:
            self.bad("aot/region", what, f"a region pointer reaches {what}, which the region analysis must prevent")
            return False
        return True

    def region_value_ok(self, e: ir.Expr, cls: str, what: str) -> bool:
        """`e`, stored into a region pointer of class `cls` (a region local or a region object's field), is a region
        pointer of that class or None."""
        if (isinstance(e, ir.Const) and e.value is None) or self.expr_region_cls(e) == cls:
            return True
        self.bad("aot/region", what, f"a heap pointer reaches {what}, which the region analysis must prevent")
        return False

    def loop_prologue(self, loop: ir.Stmt) -> None:
        """The top of an iteration of `loop`: every region this iteration owns is released and reset."""
        for cls, info in self.regions.items():
            if info.loop is loop:
                self.emit(f"{self.g.region_struct(self.f.name, cls)}_reset(&{self.region_var(cls)});")

    def oslot(self, cls: str) -> str:
        t = self.tmp(self.g.cls_ptr(cls), "NULL")
        self.obj_slots.append((cls, t))
        if cls in self.g.del_set:
            self.dslots.append((cls, t))
        else:
            self.stmt_oslots.append((cls, t))
        return t

    def dlslot(self, cls: str) -> str:
        """PR-D1c: a list-of-instances temporary of a class in DelSet, emptied now: like an instance temporary it is moved into
        its consumer or released at the end of its statement (never kept to the end of the function)."""
        t = self.olslot()
        self.dslots.append(("[]" + cls, t))
        return t

    @staticmethod
    def drel(key: str) -> str:
        """The release function of what a `dslots` entry holds: an instance of the class `key`, or a list (`[]` + class)."""
        return _HELD[key[:2]][1] if key[:2] in _HELD else f"tpa_cls_{mangle(key)}_release"

    def dslot_type(self, key: str) -> str:
        return _HELD[key[:2]][0] if key[:2] in _HELD else self.g.cls_ptr(key)

    def list_cls(self, e: ir.Expr) -> str | None:
        """The element class of the list `e` (an OBJ_LIST expression), when the front end says."""
        if isinstance(e, ir.ObjListDisplay):
            return e.cls
        if isinstance(e, ir.Local):
            c = self.f.list_classes.get(e.name)
            if c is not None:
                return c
            return next((p.cls for p in self.f.params if isinstance(p, ir.Param) and p.name == e.name), None)
        if isinstance(e, ir.Call):
            callee = self.g.fns.get(e.function)
            return callee.return_cls if callee is not None else None
        if isinstance(e, ir.FieldGet):
            fd = self.g.cls_analysis.field_map.get((e.cls, e.field))
            return fd.cls if fd is not None else None
        return None

    def dlist(self, e: ir.Expr) -> str | None:
        """The DelSet element class of the list `e` evaluates to (None when `e` is not such a list)."""
        if not self.g.del_set or e.type is not Type.OBJ_LIST:
            return None
        c = self.list_cls(e)
        return c if c in self.g.del_set else None

    def dlist_name(self, name: str) -> str | None:
        """The DelSet element class of the list local or parameter `name`."""
        if not self.g.del_set or self.types.get(name) is not Type.OBJ_LIST:
            return None
        c = self.f.list_classes.get(name) or next(
            (p.cls for p in self.f.params if isinstance(p, ir.Param) and p.name == name), None)
        return c if c in self.g.del_set else None

    # -- PR-D1a (6.3.4): exact counts for the classes in DelSet. A temporary that holds a DelSet object is released where
    # CPython pops it: moved into its consumer (a call argument, a binding, a field store, a return), or released at once
    # after its last use (an attribute load, an identity test), or at the end of the statement (an unused result).

    def expr_class(self, e: ir.Expr) -> str | None:
        """The class of the instance `e` evaluates to, when the front end says (None otherwise)."""
        if isinstance(e, ir.Local):
            if e.name in self.f.local_classes:
                return self.f.local_classes[e.name][0]
            for p in self.f.params:
                if isinstance(p, ir.Param) and p.name == e.name:
                    return p.cls
            return None
        if isinstance(e, ir.FieldGet):
            fd = self.g.cls_analysis.field_map.get((e.cls, e.field))
            return fd.cls if fd is not None else None
        if isinstance(e, ir.New):
            return e.cls
        if isinstance(e, ir.Call):
            callee = self.g.fns.get(e.function)
            return callee.return_cls if callee is not None else None
        if isinstance(e, ir.ObjListIndex):
            return e.cls
        if isinstance(e, (ir.DictGet, ir.DictPop, ir.DictSetDefault)):
            return e.cls                            # #443: a value of a dict of instances
        if isinstance(e, ir.ListPop):
            return self.dlist_name(e.array) and self.f.list_classes.get(e.array) or next(
                (p.cls for p in self.f.params if isinstance(p, ir.Param) and p.name == e.array), None)
        return None

    def dcls(self, e: ir.Expr) -> str | None:
        """The DelSet class of the instance `e` evaluates to (None when `e` is not one)."""
        if not self.g.del_set or e.type is not Type.OBJ:
            return None
        c = self.expr_class(e)
        return c if c in self.g.del_set else None

    def drelease(self, cls: str, slot: str) -> None:
        """Give up the reference a DelSet temporary holds, now (the slot is emptied first, as CPython's pop is)."""
        mc = mangle(cls)
        self.dslots = [x for x in self.dslots if x[1] != slot]
        t = self.tmp(self.g.cls_ptr(cls), "NULL")
        self.emit(f"{t} = {slot}; {slot} = NULL; tpa_cls_{mc}_release({t});")

    def own_obj(self, e: ir.Expr) -> str:
        """A C expression holding an owned reference to the DelSet instance `e` (a slot, or `NULL` for None): a name is
        retained into a fresh slot, a field read, a constructor and a call already left their reference in a slot."""
        if isinstance(e, ir.Const) and e.value is None:
            return "NULL"
        if e.type is Type.DICT:                     # #735: a dict of such instances
            found = self.dict_of(e, "the dict bound") if not isinstance(e, ir.DictDisplay) else (self.ev(e), e.kinds)
            if found is None:
                return "NULL"
            if isinstance(e, ir.Local):
                t = self.dslot()
                self.emit(f"tpa_dict_set(&{t}, {found[0]});")
                self.dslots.append(("{}" + (self.g.del_dict(found[1]) or ""), t))
                return t
            return found[0]
        lc = self.dlist(e)
        if lc is not None:                          # PR-D1c: a list of instances of a class in DelSet
            if isinstance(e, ir.Local):
                t = self.dlslot(lc)
                self.emit(f"{t} = {self.ev(e)}; tpa_obj_list_retain({t});")
                return t
            if isinstance(e, (ir.ObjListDisplay, ir.Call, ir.FieldGet)):
                v = self.ev(e)
                if not any(x[1] == v for x in self.dslots):
                    self.bad("aot/del-container-op", "list", "a list of a class with a finalizer is not held by a counted slot")
                    return "NULL"
                return v
            self.bad("aot/del-container-op", "list", "a list of a class with a finalizer is used in a way the exact release "
                     "rules do not cover")
            return "NULL"
        cls = self.dcls(e)
        if cls is None:
            self.bad("aot/del-shape", "instance", "a value of a class with a finalizer is used in a way the exact release "
                     "rules do not cover")
            return "NULL"
        if isinstance(e, ir.Local):
            t = self.oslot(cls)
            self.emit(f"{t} = {self.ev(e)}; tpa_cls_{mangle(cls)}_retain({t});")
            return t
        if isinstance(e, (ir.FieldGet, ir.New, ir.Call, ir.ObjListIndex, ir.ListPop, ir.DictGet, ir.DictPop)):
            v = self.ev(e)
            if not any(x[1] == v for x in self.dslots):
                self.bad("aot/del-shape", "instance", "a field read of a class with a finalizer is not held by a counted slot")
                return "NULL"
            return v
        self.bad("aot/del-shape", "instance", "a value of a class with a finalizer is used in a way the exact release "
                 "rules do not cover")
        return "NULL"

    def take(self, slot: str) -> str:
        """Move the reference out of `slot` into a fresh variable (the consumer owns it from here)."""
        if slot == "NULL":
            return "NULL"
        key = next(c for c, n in self.dslots if n == slot)
        self.dslots = [x for x in self.dslots if x[1] != slot]
        t = self.tmp(self.dslot_type(key), "NULL")
        self.emit(f"{t} = {slot}; {slot} = NULL;")
        return t

    def flush_dslots(self, mark: int) -> None:
        """The end of a statement: what is still held by a DelSet temporary is released, newest first."""
        pending = self.dslots[mark:]
        del self.dslots[mark:]
        for cls, slot in reversed(pending):
            self.emit(f"{self.drel(cls)}({slot}); {slot} = NULL;")

    def is_virtual(self, name: str) -> bool:
        return self.g.alloc_plan.is_virtual(self.f.name, name)

    def vfield(self, name: str, fname: str) -> str:
        return f"v_{mangle(name)}__f_{mangle(fname)}"

    # -- representation

    def rep(self, e: ir.Expr) -> str:
        return self.g.reps.of(self.f.name, e)

    def tagged_name(self, name: str) -> bool:
        return self.types.get(name) is Type.I64 and self.g.reps.name(self.f.name, name) == TAGGED

    def trusted(self, node: ir.Index | ir.StoreIndex) -> bool:
        """May the proved index `node` skip its bounds check? (aot/rep.py "The sound re-proof")"""
        return self.g.reps.trusted(self.f.name, node)

    def tslot(self) -> str:
        """A TAGGED temporary: empty until written, released at the cleanup point."""
        t = self.tmp("tpa_int", "TPA_INT_ZERO")
        self.tagged_slots.append(t)
        return t

    def sslot(self) -> str:
        t = self.tmp("char *", "NULL")
        self.str_slots.append(t)
        return t

    # -- tier S1 (PR-S1a): str values. `ev` of a STR node is a borrowed `tpa_str *`: a name, a literal, or a slot that
    # owns the value until the slot is next written or the function leaves.

    def pslot(self) -> str:
        """A str temporary, emptied now; an operation writes it only on success (`@` in `pstr`)."""
        self.g.uses_str = True
        t = self.tmp("tpa_str *", "NULL")
        self.pystr_slots.append(t)
        self.emit(f"tpa_str_clear(&{t});")
        return t

    def pstr(self, call: str) -> str:
        t = self.pslot()
        self.emit(f"if ({call.replace('@', '&' + t)}) {self.fail()}")
        return t

    def olslot(self) -> str:
        """A list-of-instances temporary, emptied now (tier S2a)."""
        t = self.tmp("tpa_obj_list *", "NULL")
        self.objlist_slots.append(t)
        self.emit(f"tpa_obj_list_release({t}); {t} = NULL;")
        return t

    def obj_fns(self, cls: str) -> str:
        """The retain and release a list of `cls` carries (generated `void *` wrappers, `_Gen.obj_list_wrappers`)."""
        self.g.list_elem_classes.add(cls)
        return f"tpa_cls_{mangle(cls)}__vret, tpa_cls_{mangle(cls)}__vrel"

    def ev_ObjListDisplay(self, e: ir.ObjListDisplay) -> str:
        if e.cls in self.g.del_set:
            vals = [self.own_obj(x) for x in e.elements]       # PR-D1c: each element's reference moves into the list
        else:
            vals = [self.ev(x) for x in e.elements]            # (each a borrowed instance, held by its own slot)
        if self.found:
            return "NULL"
        t = self.olslot()
        alloc = "tpa_obj_list_alloc_gc" if self.g.gc_class(e.cls) else "tpa_obj_list_alloc"     # (review B4)
        self.emit(f"if ({alloc}({len(vals)}, {self.obj_fns(e.cls)}, &{t})) {self.fail()}")
        for i, v in enumerate(vals):
            if e.cls in self.g.del_set:
                self.emit(f"{t}->d[{i}] = {v}; {v} = NULL;")
                self.dslots = [x for x in self.dslots if x[1] != v]
            else:
                self.emit(f"tpa_cls_{mangle(e.cls)}_retain({v}); {t}->d[{i}] = {v};")
        if e.cls in self.g.del_set:
            self.emit(f"{t}->down = 1;")             # PR-D1c: released from the highest index down
            self.dslots.append(("[]" + e.cls, t))     # ... the statement releases it (or moves it), not the function's end
        return t

    def dlist_operand(self, value: ir.Expr, what: str) -> bool:
        """PR-D1c: the operand of `len`, an index or a loop is a list name, or (#735) a list read from a field, which `pop_list`
        releases where CPython pops it."""
        cls = self.dlist(value)
        if cls is None or isinstance(value, ir.Local):
            return True
        if isinstance(value, ir.FieldGet) and (what != "a loop" or cls not in self.g.cls_analysis.final_set
                                               and not any(isinstance(n, ir.Try) for s in self.f.body for n in rep_mod.walk(s))):
            return True
        self.bad("aot/del-container-op", what, f"a temporary list of a class with a finalizer is the operand of {what}: "
                 "bind it to a name first")
        return False

    def pop_list(self, value: ir.Expr, slot: str) -> None:
        """Release the temporary list `slot` that `value` of a class in DelSet was read into, after its one use."""
        if self.dlist(value) is not None and any(x[1] == slot for x in self.dslots):
            self.emit(f"tpa_obj_list_release({self.take(slot)});")

    def ev_ObjListLen(self, e: ir.ObjListLen) -> str:
        if not self.dlist_operand(e.value, "len()"):
            return "0"
        v = self.ev(e.value)
        t = self.tmp("int64_t")
        with self.guard(self.lk_objlist(e.value, v)):     # tier T1c
            self.emit(f"{t} = ({v})->len;")                 # read in evaluation order (the list can change length)
        self.pop_list(e.value, v)
        return t

    def ev_ObjListIndex(self, e: ir.ObjListIndex) -> str:
        if not self.dlist_operand(e.value, "an index"):
            return "NULL"
        lst = self.ev(e.value)
        idx = self.index_c(e.index, "tpa_int_to_ssize") if self.rep(e.index) != TAGGED else None
        big = self.ev(e.index) if idx is None else None
        t = self.oslot(e.cls)
        self.emit("{")
        self.emit("    void *tpa_v_ = NULL;")
        with self.guard(self.lk_objlist(e.value, lst)):   # tier T1c: the bounds and the retain under the list's lock
            if idx is None:                                 # an index outside int64: IndexError, as a list read's
                idx = self.tmp("int64_t")
                self.emit(f"if (tpa_slot_int(({lst})->len, {big}, 0, &{idx})) {self.fail()}")
            self.emit(f"    if (tpa_obj_list_get({lst}, {idx}, &tpa_v_)) {self.fail()}")
        self.emit(f"    tpa_cls_{mangle(e.cls)}_release({t}); {t} = ({self.g.cls_ptr(e.cls).strip()})tpa_v_;")
        self.emit("}")
        self.pop_list(e.value, lst)
        return t

    def st_ObjListStore(self, s: ir.ObjListStore) -> None:
        v = self.ev(s.value)
        idx = self.ev(s.index)
        with self.lguard(s.array):                          # tier T1c
            if self.rep(s.index) == TAGGED:
                n = self.tmp("int64_t")
                self.emit(f"if (tpa_slot_int(v_{mangle(s.array)}->len, {idx}, 1, &{n})) {self.fail()}")
                idx = n
            self.emit(f"if (tpa_obj_list_store(v_{mangle(s.array)}, {idx}, {v})) {self.fail()}")

    def st_StrListStore(self, s: ir.StrListStore) -> None:
        v = self.ev(s.value)
        idx = self.ev(s.index)
        if self.rep(s.index) == TAGGED:
            n = self.tmp("int64_t")
            self.emit(f"if (tpa_slot_int(v_{mangle(s.array)}->len, {idx}, 1, &{n})) {self.fail()}")
            idx = n
        if "str" in self.g.grown and self.shared_name(s.array):         # tier T1b: bounds and store under the list's lock
            self.g.shared_raw.add("str")
            self.g.shared_ops.add(("str", "set"))
            self.emit(f"if (tpa_s_str_set(v_{mangle(s.array)}, {idx}, {v})) {self.fail()}")
            return
        self.emit(f"if (tpa_str_list_store(v_{mangle(s.array)}, {idx}, {v})) {self.fail()}")

    def st_ForObjList(self, s: ir.ForObjList) -> None:
        """`for var in value` over a list of instances: the list is held for the loop, its length read at every step,
        `var` takes a new reference to each item in turn (CPython's list iterator)."""
        held = self.tmp("tpa_obj_list *", "NULL")
        hidden_held = False
        if self.dlist(s.value) is not None:
            # PR-D1c: the name holds the list for the whole loop (the body may not rebind it), so the iterator borrows it:
            # a count it kept would release the list after the locals instead of with its name
            if not self.dlist_operand(s.value, "a loop") or isinstance(s.value, ir.Local) \
                    and self.loop_rebinds(s.value.name, s.body):
                if not self.found:
                    self.bad("aot/del-container-op", "loop", "the body of a loop over a list of a class with a finalizer "
                             "rebinds that list")
                return
            if not isinstance(s.value, ir.Local):
                self.objlist_slots.append(held)                   # (#735: a field's list, held by the loop alone)
                self.emit(f"{held} = {self.take(self.ev(s.value))};")
                hidden_held = True
            elif self.hidden_list(s.value.name):
                self.objlist_slots.append(held)                   # (a hidden name is released inside the body: the loop holds it)
                self.emit(f"tpa_obj_list_set(&{held}, {self.ev(s.value)});")
                hidden_held = True
            else:
                self.emit(f"{held} = {self.ev(s.value)};")
        else:
            self.objlist_slots.append(held)
            self.emit(f"tpa_obj_list_set(&{held}, {self.ev(s.value)});")
        cls = self.f.local_classes.get(s.var, (None, False))[0]
        if cls is None:
            self.bad("aot/type", s.var, f"the class of the loop variable `{s.var}` is not known")
            return
        k = self.tmp("int64_t")
        if self.lk_objlist(s.value, held) is not None:
            # tier T1c: the step reads the length and the item under the list's lock (CPython's list iterator), the old
            # value of the variable is released after it
            p = self.tmp("void *", "NULL")
            self.g.uses_shared = True
            self.emit(f"for ({k} = 0;; {k}++) {{")
            self.depth += 1
            self.emit(f"tpa_lock_obj({held}); {p} = {k} < {held}->len ? {held}->d[{k}] : NULL; "
                      f"if ({p} != NULL) {{ tpa_cls_{mangle(cls)}_retain(({self.g.cls_ptr(cls).strip()}){p}); }} "
                      f"tpa_unlock_obj({held});")
            self.emit(f"if ({p} == NULL) break;")
            self.emit(f"tpa_cls_{mangle(cls)}_release(v_{mangle(s.var)});")
            self.emit(f"v_{mangle(s.var)} = ({self.g.cls_ptr(cls).strip()}){p};")
        else:
            self.emit(f"for ({k} = 0; {k} < {held}->len; {k}++) {{")
            self.depth += 1
            self.emit(f"tpa_cls_{mangle(cls)}_retain(({self.g.cls_ptr(cls).strip()}){held}->d[{k}]);")
            self.emit(f"tpa_cls_{mangle(cls)}_release(v_{mangle(s.var)});")
            self.emit(f"v_{mangle(s.var)} = ({self.g.cls_ptr(cls).strip()}){held}->d[{k}];")
        self.loop_prologue(s)
        self.stmts(s.body)
        self.depth -= 1
        self.emit("}")
        if hidden_held:
            self.emit(f"tpa_obj_list_release({held}); {held} = NULL;")

    @staticmethod
    def loop_rebinds(name: str, body) -> bool:
        """Does a statement of `body` bind the name `name` (an assignment, an unpacking or a loop variable)?"""
        for st in body:
            for n in rep_mod.walk(st):
                if isinstance(n, ir.Assign) and n.target == name:
                    return True
                if isinstance(n, ir.Unpack) and name in n.targets:
                    return True
                if isinstance(n, (ir.ForRange, ir.ForObjList, ir.ForDictList, ir.ForStr, ir.ForObj)) and getattr(n, "var", None) == name:
                    return True
                if isinstance(n, (ir.ForDict, ir.DictPopItem)) and any(v == name for v, _ in ir.dict_bound(n)):
                    return True
        return False

    # -- tier S2b: dicts (runtime/tp_aot_dict.h). `ev` of a DICT node is a borrowed `tpa_dict *`: a name, or a slot that
    # owns the dict until the slot is next written or the function leaves. A key or a value crosses the runtime as a
    # word (`tpa_dict_dw`): an int TAGGED, a float's bits, a bool 0 or 1, a str pointer (NULL for None).

    def dslot(self) -> str:
        """A dict temporary, emptied now."""
        self.g.uses_str = self.g.uses_dict = True
        t = self.tmp("tpa_dict *", "NULL")
        self.dict_slots.append(t)
        self.emit(f"tpa_dict_drop(&{t});")
        return t

    def dict_kinds(self, e: ir.Expr) -> ir.DictKinds | None:
        if isinstance(e, (ir.DictDisplay, ir.DictCopy, ir.SetDisplay, ir.SetFromList, ir.DictKeys, ir.DictItems)):
            return e.kinds
        if isinstance(e, ir.SetOp):
            return self.dict_kinds(e.left)
        if isinstance(e, ir.DictView):
            return self.dict_kinds(e.dict)
        if isinstance(e, ir.Local):
            return self.f.dict_kinds.get(e.name)
        if isinstance(e, ir.FieldGet):
            fd = self.g.cls_analysis.field_map.get((e.cls, e.field))
            return fd.kinds if fd is not None else None
        if isinstance(e, ir.Call):
            callee = self.g.fns.get(e.function)
            return callee.return_kinds if callee is not None else None
        if isinstance(e, ir.Cond):
            return self.dict_kinds(e.then)
        if isinstance(e, (ir.DictGet, ir.DictPop, ir.DictSetDefault)):     # a dict held as a value of a dict
            outer = self.dict_kinds(e.dict)
            return outer[1] if outer is not None and isinstance(outer[1], tuple) else None
        if isinstance(e, ir.DictListIndex):                                 # a dict of a list of dicts
            return self.dict_kinds(e.value)
        if isinstance(e, ir.ListPop):
            return self.f.dict_kinds.get(e.array)
        if isinstance(e, ir.DictListDisplay):
            return e.kinds
        return None

    def dict_of(self, e: ir.Expr, what: str) -> tuple[str, ir.DictKinds] | None:
        """The borrowed C expression of the dict `e` and its kinds; None after a finding."""
        kinds = self.dict_kinds(e)
        if e.type is not Type.DICT or kinds is None:
            self.bad("aot/type", what, f"{what} is not a dict of known key and value types")
            return None
        self.g.uses_str = self.g.uses_dict = True
        if self.g.del_dict(kinds) is not None and not isinstance(e, (ir.Local, ir.FieldGet)):
            self.bad("aot/del-container-op", "dict", f"{what} is a dict of a class whose instances are referenced weakly, made by an "
                     "expression: only a name, a field or a display `{{...}}` bound to one is supported")
            return None
        return self.ev(e), kinds

    def pop_dict(self, e: ir.Expr, slot: str) -> None:
        """#735: a field's dict that was read for one use is given up after it, as CPython pops it."""
        if any(x[1] == slot for x in self.dslots):
            self.emit(f"tpa_dict_release({self.take(slot)});")

    def word(self, c: str) -> str:
        """`c` read now into a word temporary (a later operand may change what it reads)."""
        t = self.tmp("tpa_dw")
        self.emit(f"{t} = {c};")
        return t

    def key_word(self, e: ir.Expr, kt: Type | tuple[Type, ...]) -> tuple[str, str]:
        """(the word of the key `e` of a dict whose keys are `kt`, its bool mark), the word borrowed."""
        if isinstance(kt, tuple):                   # a tuple key: the elements in order, then a new tuple of them
            if not isinstance(e, ir.KeyTuple) or len(e.elements) != len(kt):
                self.bad("aot/type", "dict", "a key of a dict of tuples is not a tuple of its element types")
                return "0", "0"
            words = [self.key_word(x, t)[0] for x, t in zip(e.elements, kt)]
            t = self.tmp("tpa_dtup *", "NULL")
            self.dtup_slots.append(t)
            self.emit(f"tpa_dtup_release({t}); {t} = NULL;")
            self.emit("{")
            self.emit(f"    tpa_dw w_[{len(words)}];")
            for i, w in enumerate(words):
                self.emit(f"    w_[{i}] = {w};")
            self.emit(f'    if (tpa_dtup_new("{_tup_kinds(kt)}", {len(words)}, w_, &{t})) {self.fail()}')
            self.emit("}")
            return f"(tpa_dw)(uintptr_t){t}", "0"
        if kt in (Type.STR, Type.BYTES):
            return self.word(f"(tpa_dw)(uintptr_t)({self.str_value(e, 'a dict key')})"), "0"
        if kt is Type.BOOL:
            if e.type is not Type.BOOL:
                self.bad("aot/type", "dict", "a key of a dict of bool is not a bool")
            return self.word(f"(tpa_dw)({self.ev(e)})"), "1"
        if e.type is Type.BOOL:                     # a bool looking up a dict of int: the small int, marked
            return self.word(f"(tpa_dw)tpa_int_small((int64_t)({self.ev(e)}))"), "1"
        return self.word(f"(tpa_dw)({self.tagged(e)})"), "0"

    def value_word(self, e: ir.Expr, vt: Type | ir.DictKinds) -> str:
        """The word of the value `e` of a dict whose values are `vt`, borrowed."""
        if isinstance(vt, tuple):
            found = self.dict_of(e, "a dict value")
            return self.word(f"(tpa_dw)(uintptr_t)({found[0] if found is not None else 'NULL'})")
        if isinstance(vt, ir.Inst):                 # #443: an instance, borrowed (its slot or its name holds it)
            if e.type is not Type.OBJ or self.expr_class(e) != vt.cls:
                self.bad("aot/type", "dict", f"a value of a dict of `{vt.cls}` is not known to be a `{vt.cls}` instance")
                return "0"
            return self.word(f"(tpa_dw)(uintptr_t)({self.ev(e)})")
        if vt is Type.I64:
            return self.word(f"(tpa_dw)({self.tagged(e)})")
        if vt is Type.F64:
            return self.word(f"tpa_dict_f64({self.ev(e)})")
        if vt is Type.BOOL:
            return self.word(f"(tpa_dw)({self.ev(e)})")
        if vt in (Type.STR, Type.BYTES):
            return self.word(f"(tpa_dw)(uintptr_t)({self.str_value(e, 'a dict value')})")
        return self.word(f"(tpa_dw)(uintptr_t)({self.opt_str_value(e, 'a dict value')})")

    def dict_out_g(self, e: ir.Expr, d: str, t: Type, call: str, fallible: bool = True, cls: str | None = None) -> str:
        """`dict_out` under the lock of the dict `e` (C `d`) when another thread may reach it (tier T1c)."""
        lk = self.lk_dict(e, d)
        if lk is None:
            out = self.dict_out(t, call, fallible, cls)
            self.pop_dict(e, d)
            return out
        with self.guard(lk):
            return self.dict_out(t, call, fallible, cls)

    def dict_out(self, t: Type, call: str, fallible: bool = True, cls: str | None = None) -> str:
        """The value a dict call writes as a new reference to the word `@`, held by a slot of type `t` (`cls`, #443:
        the class of an instance, type OBJ)."""
        if t is Type.OBJ:
            if cls is None:
                return self.bad("aot/type", "dict", "the class of a value of a dict of instances is not known")
            slot = self.oslot(cls)
            self.emit(f"tpa_cls_{mangle(cls)}_release({slot}); {slot} = NULL;")
            conv = f"({self.g.cls_ptr(cls).strip()})(uintptr_t)w_"
        elif t is Type.I64:
            slot = self.tslot()
            self.emit(f"tpa_int_clear(&{slot});")
            conv = "(tpa_int)w_"
        elif t in (Type.STR, Type.STR_OPT, Type.BYTES):
            slot = self.pslot()
            conv = "(tpa_str *)(uintptr_t)w_"
        elif t is Type.F64:
            slot = self.tmp("double")
            conv = "tpa_dict_to_f64(w_)"
        elif t is Type.DICT:                         # a dict held as a value: the slot owns the new reference
            slot = self.dslot()
            conv = "(tpa_dict *)(uintptr_t)w_"
        else:
            slot = self.tmp("int")
            conv = "(int)w_"
        c = call.replace("@", "&w_")
        self.emit("{")
        self.emit("    tpa_dw w_ = 0;")
        self.emit(f"    if ({c}) {self.fail()}" if fallible else f"    {c};")
        self.emit(f"    {slot} = {conv};")
        self.emit("}")
        return slot

    def dict_new(self, kinds: ir.DictKinds, words: list[tuple[str, str, str]], target: str) -> None:
        """`target` (an emptied slot) := a dict of `words` (key, bool mark, value), built as CPython's BUILD_MAP /
        MAP_ADD / DICT_UPDATE of a display builds it: chunks of 17 pairs; a chunk of at most 15 is presized
        (BUILD_MAP n), a longer one starts empty (BUILD_MAP 0, MAP_ADD); every chunk after the first is merged into the
        first (DICT_UPDATE). So a later loop that changes the dict sees CPython's layout."""
        kk = "TPA_DK_TUP" if isinstance(kinds[0], tuple) else DICT_KK[kinds[0]]
        vcls = ir.dict_vcls(kinds)
        if vcls is not None and vcls in self.g.cls_analysis.final_set:
            self.bad("aot/del-container-op", "dict", f"a dict of `{vcls}`, a class with a finalizer (or one that holds "
                     "one): only a list of instances releases in a measured order (D1c)")
            return
        vk = None if vcls is not None else DICT_VK[ir.dict_vtype(kinds[1])]
        chunks = [words[i:i + 17] for i in range(0, len(words), 17)] or [[]]
        for ci, chunk in enumerate(chunks):
            into = target if ci == 0 else self.dslot()
            presize = len(chunk) if len(chunk) <= 15 else 0
            if vcls is not None:                    # #443: a dict of instances; tracked when the class is cyclic-capable
                new = "tpa_dict_new_obj_gc" if self.g.gc_class(vcls) else "tpa_dict_new_obj"
                self.emit(f"if ({new}({kk}, {presize}, {self.obj_fns(vcls)}, &{into})) {self.fail()}")
            else:
                self.emit(f"if (tpa_dict_new({kk}, {vk}, {presize}, &{into})) {self.fail()}")
            for kw, kb, vw in chunk:
                self.emit(f"if (tpa_dict_setitem({into}, {kw}, {kb}, {vw})) {self.fail()}")
            if ci:
                self.emit(f"if (tpa_dict_update({target}, {into})) {self.fail()}")
                self.emit(f"tpa_dict_drop(&{into});")

    # -- tier S2b: sets, dicts whose values are unused (runtime tpa_set_*)

    def ev_DictHasValue(self, e: ir.DictHasValue) -> str:
        kinds = self.dict_kinds(e.dict)
        if kinds is None:
            return self.bad("aot/type", "in", "`in` of the values of a dict of unknown kinds")
        vw = self.value_word(e.value, kinds[1])             # the value first, then the dict (CPython's order)
        found = self.dict_of(e.dict, "the dict whose values are searched")
        if found is None:
            return "0"
        t = self.tmp("int")
        with self.guard(self.lk_dict(e.dict, found[0])):     # tier T1c
            self.emit(f"{t} = {'!' if e.negate else ''}tpa_dict_has_value({found[0]}, {vw});")
        return t

    def ev_DictHasItem(self, e: ir.DictHasItem) -> str:
        kinds = self.dict_kinds(e.dict)
        if kinds is None:
            return self.bad("aot/type", "in", "`in` of the items of a dict of unknown kinds")
        kw, _ = self.key_word(e.key, kinds[0])              # the key, the value, then the dict
        vw = self.value_word(e.value, kinds[1])
        found = self.dict_of(e.dict, "the dict whose items are searched")
        if found is None:
            return "0"
        t = self.tmp("int")
        with self.guard(self.lk_dict(e.dict, found[0])):     # tier T1c
            self.emit(f"{t} = {'!' if e.negate else ''}tpa_dict_has_item({found[0]}, {kw}, {vw});")
        return t

    def ev_DictView(self, e: ir.DictView) -> str:
        """A view bound to a name is its dict (borrowed; the Assign takes the view local's own reference)."""
        found = self.dict_of(e.dict, "the dict of a view")
        return found[0] if found is not None else "NULL"

    def ev_DictViewStr(self, e: ir.DictViewStr) -> str:
        found = self.dict_of(e.dict, "the dict of a view")
        if found is None:
            return "NULL"
        which = {"keys": 0, "values": 1, "items": 2}[e.view]
        with self.guard(self.lk_dict(e.dict, found[0])):     # tier T1c
            return self.pstr(f"tpa_dict_view_repr({found[0]}, {which}, @)")

    def ev_SetFromList(self, e: ir.SetFromList) -> str:
        found = self.grow_list(e.array, "set()")
        if found is None:
            return "NULL"
        lst, kind = found
        t = self.dslot()
        call = {"str": f"tpa_set_from_strs({lst}, &{t})", "int": f"tpa_set_from_ints({lst}, &{t})"}.get(
            kind, f"tpa_set_from_i64s({lst}->d, {lst}->len, &{t})")
        with self.lguard(e.array):                          # tier T1c
            self.emit(f"if ({call}) {self.fail()}")
        return t

    def ev_DictKeys(self, e: ir.DictKeys) -> str:
        found = self.dict_of(e.dict, "the dict whose keys are taken")
        if found is None:
            return "NULL"
        t = self.dslot()
        with self.guard(self.lk_dict(e.dict, found[0])):     # tier T1c
            self.emit(f"if (tpa_set_from_keys({found[0]}, &{t})) {self.fail()}")
        return t

    def ev_DictItems(self, e: ir.DictItems) -> str:
        found = self.dict_of(e.dict, "the dict whose items are taken")
        if found is None:
            return "NULL"
        t = self.dslot()
        kv = _tup_kinds(e.kinds[0])
        with self.guard(self.lk_dict(e.dict, found[0])):     # tier T1c
            self.emit(f'if (tpa_set_from_items({found[0]}, "{kv}", &{t})) {self.fail()}')
        return t

    def ev_SetDisplay(self, e: ir.SetDisplay) -> str:
        words = [self.key_word(x, e.kinds[0]) for x in e.elements]      # the elements in order
        t = self.dslot()
        kk = "TPA_DK_TUP" if isinstance(e.kinds[0], tuple) else DICT_KK[e.kinds[0]]
        self.emit(f"if (tpa_dict_new({kk}, TPA_DV_BOOL, 0, &{t})) {self.fail()}")
        for kw, kb in words:
            self.emit(f"if (tpa_set_add({t}, {kw}, {kb})) {self.fail()}")
        return t

    def ev_SetOp(self, e: ir.SetOp) -> str:
        a = self.dict_of(e.left, "the left operand of a set operator")
        b = self.dict_of(e.right, "the right operand of a set operator")
        if a is None or b is None:
            return "NULL"
        t = self.dslot()
        call = {"|": f"tpa_set_or({a[0]}, {b[0]}, &{t})", "&": f"tpa_set_and({a[0]}, {b[0]}, &{t})",
                "-": f"tpa_set_sub({a[0]}, {b[0]}, 0, &{t})", "^": f"tpa_set_sub({a[0]}, {b[0]}, 1, &{t})"}[e.op]
        with self.guard(self.lk_dict(e.left, a[0]), self.lk_dict(e.right, b[0])):    # tier T1c: both, in address order
            self.emit(f"if ({call}) {self.fail()}")
        return t

    def ev_SetCompare(self, e: ir.SetCompare) -> str:
        a = self.dict_of(e.left, "the left operand of a set comparison")
        b = self.dict_of(e.right, "the right operand of a set comparison")
        if a is None or b is None:
            return "0"
        x, y = a[0], b[0]
        t = self.tmp("int")
        test = {"<=": f"tpa_set_within({x}, {y})", "<": f"({x}->used < {y}->used && tpa_set_within({x}, {y}))",
                ">=": f"tpa_set_within({y}, {x})", ">": f"({y}->used < {x}->used && tpa_set_within({y}, {x}))",
                "disjoint": f"tpa_set_disjoint({x}, {y})",
                "==": f"({x}->used == {y}->used && tpa_set_within({x}, {y}))",
                "!=": f"({x}->used != {y}->used || !tpa_set_within({x}, {y}))"}[e.op]
        with self.guard(self.lk_dict(e.left, x), self.lk_dict(e.right, y)):     # tier T1c
            self.emit(f"{t} = {test};")
        return t

    def st_SetAdd(self, s: ir.SetAdd) -> None:
        found = self.dict_of(s.set, "the set added to")
        if found is None:
            return
        kw, kb = self.key_word(s.key, found[1][0])
        with self.guard(self.lk_dict(s.set, found[0])):      # tier T1c
            self.emit(f"if (tpa_set_add({found[0]}, {kw}, {kb})) {self.fail()}")

    def st_SetRemove(self, s: ir.SetRemove) -> None:
        found = self.dict_of(s.set, "the set removed from")
        if found is None:
            return
        kw, kb = self.key_word(s.key, found[1][0])
        fn = "tpa_set_discard" if s.discard else "tpa_dict_delitem"       # (remove: KeyError(repr(x)), as del d[x])
        with self.guard(self.lk_dict(s.set, found[0])):      # tier T1c
            self.emit(f"if ({fn}({found[0]}, {kw}, {kb})) {self.fail()}")

    def ev_DictDisplay(self, e: ir.DictDisplay) -> str:
        kt, vt = e.kinds
        words = []
        for k, v in zip(e.keys, e.values):          # k0, v0, k1, v1, ...: CPython's order
            kw, kb = self.key_word(k, kt)
            words.append((kw, kb, self.value_word(v, vt)))
        t = self.dslot()
        self.dict_new(e.kinds, words, t)
        if (c := self.g.del_dict(e.kinds)) is not None:
            self.dslots.append(("{}" + c, t))
        return t

    def ev_DictGet(self, e: ir.DictGet) -> str:
        found = self.dict_of(e.dict, "the dict read")
        if found is None:
            return "0"
        d, (kt, vt) = found
        kw, kb = self.key_word(e.key, kt)
        if not e.get:
            return self.dict_out_g(e.dict, d, e.type, f"tpa_dict_getitem({d}, {kw}, {kb}, @)", cls=e.cls)
        dflt = "0" if e.default is None else self.value_word(e.default, vt)      # (no default: None, a NULL str)
        return self.dict_out_g(e.dict, d, e.type, f"tpa_dict_get({d}, {kw}, {dflt}, @)", fallible=False, cls=e.cls)

    def ev_DictContains(self, e: ir.DictContains) -> str:
        kinds = self.dict_kinds(e.dict)
        if kinds is None:
            return self.bad("aot/type", "in", "`in` of a dict of unknown key and value types")
        kw, _ = self.key_word(e.key, kinds[0])                 # the key, then the dict, as CPython evaluates `a in b`
        found = self.dict_of(e.dict, "the dict searched")
        if found is None:
            return "0"
        d = found[0]
        t = self.tmp("int")
        with self.guard(self.lk_dict(e.dict, d)):            # tier T1c
            self.emit(f"{t} = {'!' if e.negate else ''}tpa_dict_contains({d}, {kw});")
        self.pop_dict(e.dict, d)
        return t

    def ev_DictLen(self, e: ir.DictLen) -> str:
        found = self.dict_of(e.dict, "the argument of len()")
        if found is None:
            return "0"
        t = self.tmp("int64_t")
        with self.guard(self.lk_dict(e.dict, found[0])):     # tier T1c: under the lock (a plain read would race)
            self.emit(f"{t} = tpa_dict_len({found[0]});")   # read in evaluation order (the dict can change)
        self.pop_dict(e.dict, found[0])
        return t

    def ev_DictPop(self, e: ir.DictPop) -> str:
        found = self.dict_of(e.dict, "the dict popped")
        if found is None:
            return "0"
        d, (kt, vt) = found
        kw, kb = self.key_word(e.key, kt)
        if e.default is None:
            return self.dict_out_g(e.dict, d, e.type, f"tpa_dict_pop({d}, {kw}, {kb}, 0, 0, @)", cls=e.cls)
        dv = self.value_word(e.default, vt)
        return self.dict_out_g(e.dict, d, e.type, f"tpa_dict_pop({d}, {kw}, {kb}, 1, {dv}, @)", cls=e.cls)

    def ev_DictSetDefault(self, e: ir.DictSetDefault) -> str:
        found = self.dict_of(e.dict, "the dict of setdefault()")
        if found is None:
            return "0"
        d, (kt, vt) = found
        kw, kb = self.key_word(e.key, kt)
        dv = self.value_word(e.default, vt)
        return self.dict_out_g(e.dict, d, e.type, f"tpa_dict_setdefault({d}, {kw}, {kb}, {dv}, @)", cls=e.cls)

    def ev_DictCopy(self, e: ir.DictCopy) -> str:
        found = self.dict_of(e.value, "the dict copied")
        if found is None:
            return "NULL"
        t = self.dslot()
        with self.guard(self.lk_dict(e.value, found[0])):    # tier T1c
            self.emit(f"if (tpa_dict_copy({found[0]}, &{t})) {self.fail()}")
        return t

    def ev_DictCompare(self, e: ir.DictCompare) -> str:
        a = self.dict_of(e.left, "the left operand of ==")
        b = self.dict_of(e.right, "the right operand of ==")
        if a is None or b is None:
            return "0"
        t = self.tmp("int")
        self.emit(f"{t} = {'!' if e.negate else ''}tpa_dict_eq({a[0]}, {b[0]});")
        return t

    def ev_DictStr(self, e: ir.DictStr) -> str:
        if e.value.type is Type.DICT_LIST:                  # a list of dicts: its list_repr
            self.g.uses_str = self.g.uses_dict = True
            lst = self.ev(e.value)
            with self.guard(self.lk_objlist(e.value, lst)):  # tier T1c (each dict's repr takes its own lock)
                return self.pstr(f"tpa_dict_list_repr({lst}, @)")
        found = self.dict_of(e.value, "the dict printed")
        if found is None:
            return "NULL"
        return self.pstr(f"tpa_dict_repr({found[0]}, @)")

    def st_DictStore(self, s: ir.DictStore) -> None:
        kinds = self.dict_kinds(s.dict)
        if kinds is None:
            self.bad("aot/type", "dict", "a store into a dict of unknown key and value types")
            return
        vw = self.value_word(s.value, kinds[1])                # the value, then the dict, then the key
        found = self.dict_of(s.dict, "the dict stored into")
        if found is None:
            return
        kw, kb = self.key_word(s.key, kinds[0])
        with self.guard(self.lk_dict(s.dict, found[0])):     # tier T1c
            self.emit(f"if (tpa_dict_setitem({found[0]}, {kw}, {kb}, {vw})) {self.fail()}")

    def st_DictDelete(self, s: ir.DictDelete) -> None:
        found = self.dict_of(s.dict, "the dict deleted from")
        if found is None:
            return
        kw, kb = self.key_word(s.key, found[1][0])
        with self.guard(self.lk_dict(s.dict, found[0])):     # tier T1c
            self.emit(f"if (tpa_dict_delitem({found[0]}, {kw}, {kb})) {self.fail()}")

    def st_DictUpdate(self, s: ir.DictUpdate) -> None:
        a = self.dict_of(s.dict, "the dict updated")
        b = self.dict_of(s.other, "the argument of update()")
        if a is not None and b is not None:
            with self.guard(self.lk_dict(s.dict, a[0]), self.lk_dict(s.other, b[0])):    # tier T1c: both, in order
                self.emit(f"if (tpa_dict_update({a[0]}, {b[0]})) {self.fail()}")

    def st_DictClear(self, s: ir.DictClear) -> None:
        found = self.dict_of(s.dict, "the dict cleared")
        if found is not None:
            with self.guard(self.lk_dict(s.dict, found[0])):     # tier T1c
                self.emit(f"tpa_dict_clear({found[0]});")

    def st_DictPopItem(self, s: ir.DictPopItem) -> None:
        """`k, v = d.popitem()` / `d.popitem()`: the last entry's key and value come out as new references, each bound
        to its variable (or released when there is none)."""
        found = self.dict_of(s.dict, "the dict of popitem()")
        if found is None:
            return
        d, (kt, vt) = found
        kw, kb, vw = self.tmp("tpa_dw"), self.tmp("int"), self.tmp("tpa_dw")
        with self.guard(self.lk_dict(s.dict, d)):            # tier T1c
            self.emit(f"if (tpa_dict_popitem({d}, &{kw}, &{kb}, &{vw})) {self.fail()}")
        if s.key_var is None:
            self.drop_word(kt, kw, True)
            self.drop_word(vt, vw, False)
            return
        if self.bind_key(s.key_var, kt, kw):
            self.bind_word(s.value_var, ir.dict_vtype(vt), vw)

    def drop_word(self, t: object, w: str, is_key: bool) -> None:
        """Release the word `w` (a new reference) of a key or a value of the type `t` that no name takes."""
        if is_key and isinstance(t, tuple):
            self.emit(f"tpa_dtup_release((tpa_dtup *)(uintptr_t){w});")
        elif t is Type.I64:
            self.emit(f"tpa_int_release((tpa_int){w});")
        elif t in (Type.STR, Type.STR_OPT, Type.BYTES):
            self.emit(f"tpa_str_release((tpa_str *)(uintptr_t){w});")
        elif isinstance(t, tuple):
            self.emit(f"tpa_dict_release((tpa_dict *)(uintptr_t){w});")
        elif isinstance(t, ir.Inst):
            mc = mangle(t.cls)
            self.emit(f"tpa_cls_{mc}_release((tpa_cls_{mc} *)(uintptr_t){w});")

    def bind_key(self, var: object, kt: object, w: str) -> bool:
        """The key word `w` (a new reference) bound to `var`; a tuple key to one name per element, left to right, then
        the tuple released."""
        if not isinstance(kt, tuple):
            return self.bind_word(var, kt, w)                       # type: ignore[arg-type]
        if not isinstance(var, tuple) or len(var) != len(kt):
            self.bad("aot/type", "dict", "a tuple key is not bound to one name per element")
            return False
        tw = f"((tpa_dtup *)(uintptr_t){w})"
        for i, (name, et) in enumerate(zip(var, kt)):
            ew = f"{tw}->w[{i}]"
            if et is Type.I64:
                self.emit(f"tpa_int_retain((tpa_int){ew});")
            elif et is Type.STR:
                self.emit(f"tpa_str_retain((tpa_str *)(uintptr_t){ew});")
            if not self.bind_word(name, et, ew):
                return False
        self.emit(f"tpa_dtup_release({tw});")
        return True

    def bind_word(self, var: str, t: Type, w: str) -> bool:
        """`var` (a local of the type `t`) takes the dict word `w`, a new reference for an int or a str."""
        v = f"v_{mangle(var)}"
        if t is Type.I64:
            if not self.tagged_name(var):
                self.bad("aot/type", var, f"`{var}`, bound to an int of a dict, is not a TAGGED name")
                return False
            self.emit(f"tpa_int_release({v}); {v} = (tpa_int){w};")
        elif t in (Type.STR, Type.STR_OPT, Type.BYTES):
            self.emit(f"tpa_str_release({v}); {v} = (tpa_str *)(uintptr_t){w};")
        elif t is Type.F64:
            self.emit(f"{v} = tpa_dict_to_f64({w});")
        elif t is Type.DICT:
            self.emit(f"tpa_dict_release({v}); {v} = (tpa_dict *)(uintptr_t){w};")
        elif t is Type.OBJ:                          # #443: a value of a dict of instances, a new reference
            cls = self.f.local_classes.get(var, (None, False))[0]
            if cls is None:
                self.bad("aot/type", var, f"the class of `{var}`, bound to a value of a dict of instances, is not known")
                return False
            self.emit(f"tpa_cls_{mangle(cls)}_release({v}); {v} = ({self.g.cls_ptr(cls).strip()})(uintptr_t){w};")
        else:
            self.emit(f"{v} = (int){w};")
        return True

    def st_ForDict(self, s: ir.ForDict) -> None:
        """`for k in d` / `for v in d.values()` / `for k, v in d.items()`: CPython's dict iterator (it holds the dict;
        each step raises CPython's RuntimeError when the dict changed size or produced more keys than it held); each
        variable takes a new reference to the entry's key or value."""
        found = self.dict_of(s.value, "the iterable of the loop")
        if found is None:
            return
        d, (kt, vt) = found
        it = self.tmp("tpa_dict_iter", "{NULL, 0, 0, 0}")
        self.dictiter_slots.append(it)
        self.emit(f"tpa_dict_iter_end(&{it});")
        with self.guard(self.lk_dict(s.value, d)):      # tier T1c: the size it starts from is read under the lock
            self.emit(f"tpa_dict_iter_start(&{it}, {d});")
        exact = self.g.del_dict((kt, vt)) is not None
        if exact:
            self.pop_dict(s.value, d)
            if any(isinstance(n, ir.Try) for st in self.f.body for n in rep_mod.walk(st)):
                self.bad("aot/del-container-op", "loop", "a loop over a dict of a class whose instances are referenced weakly, in a "
                         "function with a `try`: move the loop to a function of its own")
        kw, kb, vw, st = self.tmp("tpa_dw"), self.tmp("int"), self.tmp("tpa_dw"), self.tmp("int")
        outs = (f"&{kw}" if s.key_var is not None else "NULL", f"&{kb}",
                f"&{vw}" if s.value_var is not None else "NULL")
        lk = self.lk_dict(s.value, d)
        held = None
        if lk is not None:
            # tier T1c: each step under the dict's lock (the size check is re-read there: another thread's change is
            # CPython's RuntimeError). The lock word is in the dict, so the
            # loop holds its own reference (the iterator drops its one at the end, inside the step).
            held = self.dslot()
            self.emit(f"{held} = {it}.d; tpa_dict_retain({held});")
        self.emit("for (;;) {")
        self.depth += 1
        if held is not None:
            nxt = f"tpa_dict_iter_next(&{it}, {', '.join(outs)})"     # (a loop over a set is aot/set-order)
            self.g.uses_shared = True
            self.emit(f"tpa_hold_io(TPA_IO({held}), {held}); {st} = {nxt}; tpa_unhold_io(TPA_IO({held}), {held});")
        else:
            self.emit(f"{st} = tpa_dict_iter_next(&{it}, {', '.join(outs)});")
        self.emit(f"if ({st} < 0) {self.fail()}")
        self.emit(f"if ({st} == 0) break;")
        if s.key_var is not None and not self.bind_key(s.key_var, kt, kw):
            return
        if s.value_var is not None and not self.bind_word(s.value_var, ir.dict_vtype(vt), vw):
            return
        self.loop_prologue(s)
        self.stmts(s.body)
        self.depth -= 1
        self.emit("}")
        if exact:
            self.emit(f"tpa_dict_iter_end(&{it});")         # (a `break` leaves it open)

    # -- tier S2b: lists of dicts, a tpa_obj_list whose items are `tpa_dict *` (tpa_dict__vret / __vrel)

    def ev_DictListDisplay(self, e: ir.DictListDisplay) -> str:
        vals = []
        for x in e.elements:                                # (each a borrowed dict, held by its own slot)
            found = self.dict_of(x, "an item of a list of dicts")
            vals.append(found[0] if found is not None else "NULL")
        self.g.uses_str = self.g.uses_dict = True
        t = self.olslot()
        self.emit(f"if (tpa_obj_list_alloc({len(vals)}, tpa_dict__vret, tpa_dict__vrel, &{t})) {self.fail()}")
        for i, v in enumerate(vals):
            self.emit(f"tpa_dict_retain({v}); {t}->d[{i}] = {v};")
        return t

    def ev_DictListLen(self, e: ir.DictListLen) -> str:
        v = self.ev(e.value)
        t = self.tmp("int64_t")
        with self.guard(self.lk_objlist(e.value, v)):     # tier T1c
            self.emit(f"{t} = ({v})->len;")                 # read in evaluation order (the list can change length)
        return t

    def ev_DictListIndex(self, e: ir.DictListIndex) -> str:
        lst = self.ev(e.value)
        idx = self.index_c(e.index, "tpa_int_to_ssize") if self.rep(e.index) != TAGGED else None
        big = self.ev(e.index) if idx is None else None
        t = self.dslot()
        self.emit("{")
        self.emit("    void *tpa_v_ = NULL;")
        with self.guard(self.lk_objlist(e.value, lst)):   # tier T1c
            if idx is None:                                 # an index outside int64: IndexError, as a list read's
                idx = self.tmp("int64_t")
                self.emit(f"if (tpa_slot_int(({lst})->len, {big}, 0, &{idx})) {self.fail()}")
            self.emit(f"    if (tpa_obj_list_get({lst}, {idx}, &tpa_v_)) {self.fail()}")
        self.emit(f"    {t} = (tpa_dict *)tpa_v_;")
        self.emit("}")
        return t

    def st_DictListStore(self, s: ir.DictListStore) -> None:
        found = self.dict_of(s.value, "the dict stored into a list")
        if found is None:
            return
        idx = self.ev(s.index)
        with self.lguard(s.array):                          # tier T1c
            if self.rep(s.index) == TAGGED:
                n = self.tmp("int64_t")
                self.emit(f"if (tpa_slot_int(v_{mangle(s.array)}->len, {idx}, 1, &{n})) {self.fail()}")
                idx = n
            self.emit(f"if (tpa_obj_list_store(v_{mangle(s.array)}, {idx}, {found[0]})) {self.fail()}")

    def st_ForDictList(self, s: ir.ForDictList) -> None:
        """`for d in ds` over a list of dicts: the list is held for the loop, its length read at every step, `d` takes
        a new reference to each dict in turn (CPython's list iterator)."""
        held = self.tmp("tpa_obj_list *", "NULL")
        self.objlist_slots.append(held)
        self.emit(f"tpa_obj_list_set(&{held}, {self.ev(s.value)});")
        k = self.tmp("int64_t")
        v = f"v_{mangle(s.var)}"
        if self.lk_objlist(s.value, held) is not None:     # tier T1c: the step under the list's lock
            p = self.tmp("void *", "NULL")
            self.g.uses_shared = True
            self.emit(f"for ({k} = 0;; {k}++) {{")
            self.depth += 1
            self.emit(f"tpa_lock_obj({held}); {p} = {k} < {held}->len ? {held}->d[{k}] : NULL; "
                      f"if ({p} != NULL) {{ tpa_dict_retain((tpa_dict *){p}); }} tpa_unlock_obj({held});")
            self.emit(f"if ({p} == NULL) break;")
            self.emit(f"tpa_dict_release({v}); {v} = (tpa_dict *){p};")
        else:
            self.emit(f"for ({k} = 0; {k} < {held}->len; {k}++) {{")
            self.depth += 1
            self.emit(f"tpa_dict_retain((tpa_dict *){held}->d[{k}]);")
            self.emit(f"tpa_dict_release({v}); {v} = (tpa_dict *){held}->d[{k}];")
        self.loop_prologue(s)
        self.stmts(s.body)
        self.depth -= 1
        self.emit("}")

    def lslot(self) -> str:
        """A list-of-str temporary, emptied now (tier S1b)."""
        self.g.uses_str = True
        t = self.tmp("tpa_str_list *", "NULL")
        self.strlist_slots.append(t)
        self.emit(f"tpa_str_list_clear(&{t});")
        return t

    def ev_StrListDisplay(self, e: ir.StrListDisplay) -> str:
        parts = [self.opt_str_value(x, "an element of a list of str | None") if e.type is Type.STR_OPT_LIST
                 else self.str_value(x, "an element of a list of str") for x in e.elts]
        if not parts:
            return self.lpstr("tpa_str_list__alloc(0, @)")
        t = self.lslot()
        self.emit("{")
        self.emit(f"    tpa_str *parts_[{len(parts)}];")
        for i, v in enumerate(parts):
            self.emit(f"    parts_[{i}] = {v};")
        self.emit(f"    if (tpa_str_list_from(parts_, {len(parts)}, &{t})) {self.fail()}")
        self.emit("}")
        return t

    def ev_StrListLen(self, e: ir.StrListLen) -> str:
        v = self.ev(e.value)
        grp = self.col_free_e(e.value)
        if grp is not None:                                   # tier T1c: under the list of tuples' one lock
            t = self.tmp("int64_t")
            with self.col_hold(grp):
                self.emit(f"{t} = ({v})->len;")
            return t
        if "str" in self.g.grown and self.shared_str_list(e.value):       # tier T1b: under the list's lock
            t = self.tmp("int64_t")
            self.g.shared_ops.add(("str", "len"))
            self.emit(f"{t} = tpa_s_str_len({v});")
            return t
        if "str" in self.g.grown:            # tier S2a: a length that can change is read in evaluation order
            t = self.tmp("int64_t")
            self.emit(f"{t} = ({v})->len;")
            return t
        return f"(({v})->len)"

    def ev_StrListIndex(self, e: ir.StrListIndex) -> str:
        if self.loop_next is not None and isinstance(e.value, ir.Local) and self.loop_next[0] == e.value.name \
                and isinstance(e.index, ir.Local) and e.index.name == self.loop_next[1]:   # tier T1c: a `for` step
            out = self.pslot()
            self.loop_step(e.value.name, e.index.name, out)
            return out
        lst = self.ev(e.value)
        i = self.raw_index(e.index)
        grp = self.col_free_e(e.value)
        if grp is not None:                                   # tier T1c: under the list of tuples' one lock
            with self.col_hold(grp):
                return self.pstr(f"tpa_str_list_get({lst}, {i}, @)")
        if "str" in self.g.grown and self.shared_str_list(e.value):       # tier T1b: bounds and read under the list's lock
            self.g.shared_ops.add(("str", "get"))
            return self.pstr(f"tpa_s_str_get({lst}, {i}, @)")
        return self.pstr(f"tpa_str_list_get({lst}, {i}, @)")

    def ssize(self, e: ir.Expr) -> str:
        """An int argument CPython converts to Py_ssize_t (OverflowError outside 64 bits)."""
        v = self.ev(e)
        if self.rep(e) == RAW:
            return v
        n = self.tmp("int64_t")
        self.emit(f"if (tpa_int_to_ssize({v}, &{n})) {self.fail()}")
        return n

    def bounds(self, start: ir.Expr | None, end: ir.Expr | None) -> tuple[str, str, str]:
        """find / startswith / endswith bounds: (start, end, the TPA_SLICE_* flags of the given ones), clamped."""
        s = "0" if start is None else self.clamp(start)
        en = "0" if end is None else self.clamp(end)
        has = [f for f, b in (("TPA_SLICE_START", start), ("TPA_SLICE_STOP", end)) if b is not None]
        return s, en, " | ".join(has) or "0"

    def ev_StrMethod(self, e: ir.StrMethod) -> str:
        s = self.str_value(e.recv, f"the receiver of str.{e.name}")
        a = list(e.args)
        n = e.name
        if n == "split":
            sep = None if not a or a[0] is None else self.str_value(a[0], "split's sep")
            maxsplit = "-1" if len(a) < 2 or a[1] is None else self.ssize(a[1])
            if sep is None:
                self.g.ucd.add("space")
                return self.lpstr(f"tpa_str_split_ws({s}, {maxsplit}, @)")
            return self.lpstr(f"tpa_str_split_sep({s}, {sep}, {maxsplit}, @)")
        if n == "join":
            return self.pstr(f"tpa_str_join_list({s}, {self.ev(a[0])}, @)")
        if n in ("strip", "lstrip", "rstrip"):
            how = {"strip": 3, "lstrip": 1, "rstrip": 2}[n]
            if not a or a[0] is None:
                self.g.ucd.add("space")
                return self.pstr(f"tpa_str_strip_ws({s}, {how}, @)")
            chars = self.str_value(a[0], f"{n}'s chars")
            return self.pstr(f"tpa_str_strip({s}, {chars}, {how}, @)")
        if n in ("lower", "upper"):
            self.g.ucd.add(n)
            return self.pstr(f"tpa_str_{n}({s}, @)")
        if n in ("isalpha", "isdigit"):
            self.g.ucd.add(n[2:])
            return f"tpa_str_{n}({s})"
        if n == "find":
            sub = self.str_value(a[0], "find's sub")
            st, en, has = self.bounds(a[1] if len(a) > 1 else None, a[2] if len(a) > 2 else None)
            t = self.tmp("int64_t")
            self.emit(f"{t} = tpa_str_find_range({s}, {sub}, {st}, {en}, {has});")
            return t
        if n == "replace":
            old = self.str_value(a[0], "replace's old")
            new = self.str_value(a[1], "replace's new")
            count = "-1" if len(a) < 3 or a[2] is None else self.ssize(a[2])
            return self.pstr(f"tpa_str_replace({s}, {old}, {new}, {count}, @)")
        if n in ("startswith", "endswith"):
            prefixes = [self.str_value(x, f"{n}'s prefix") for x in a[2:]]      # evaluated first, as in the source
            st, en, has = self.bounds(a[0], a[1])
            suffix = 1 if n == "endswith" else 0
            tests = [f"tpa_str_tailmatch({s}, {x}, {st}, {en}, {has}, {suffix})" for x in prefixes]
            return "(" + " || ".join(tests) + ")"
        return self.bad("aot/str-method", n, f"str.{n} has no AOT form")

    def lpstr(self, call: str) -> str:
        t = self.lslot()
        self.emit(f"if ({call.replace('@', '&' + t)}) {self.fail()}")
        return t

    def str_value(self, e: ir.Expr, what: str) -> str:
        """A borrowed `tpa_str *` of a str, or of a bytes (tier S2c: the same object, kind 1; the verifier has checked
        which of the two each node takes)."""
        if e.type not in (Type.STR, Type.BYTES):
            return self.bad("aot/type", what, f"{what} is a {getattr(e.type, 'value', '?')}, not a str")
        return self.ev(e)

    def opt_str_value(self, e: ir.Expr, what: str) -> str:
        """A `str | None` value (a str too): a borrowed `tpa_str *`, NULL for None (tier S2a)."""
        if e.type not in (Type.STR, Type.STR_OPT, Type.BYTES):
            return self.bad("aot/type", what, f"{what} is a {getattr(e.type, 'value', '?')}, not a str or None")
        return self.ev(e)

    def clamp(self, e: ir.Expr) -> str:
        """A slice bound or step: an int64 as it is, an int outside 64 bits clamped (CPython's _PyEval_SliceIndex)."""
        v = self.ev(e)
        return v if self.rep(e) == RAW else f"tpa_int_clamp_index({v})"

    def str_of(self, x: ir.Expr, repr_: bool) -> str:
        """`str(x)` / `repr(x)` of an int, float, bool, str or list of str as a borrowed str."""
        if x.type is Type.STR_LIST:
            return self.pstr(f"tpa_str_list_repr({self.ev(x)}, @)")      # str() of a list is its repr
        if x.type is Type.STR_OPT_LIST:
            return self.pstr(f"tpa_str_opt_list_repr({self.ev(x)}, @)")  # tier S2a: None items print as None
        if x.type is Type.BYTES_LIST:
            return self.pstr(f"tpa_bytes_list_repr({self.ev(x)}, @)")    # #443 S2: b'...' items
        if x.type is Type.STR_OPT:
            return self.pstr(f"tpa_str_of_opt({self.ev(x)}, {1 if repr_ else 0}, @)")
        if x.type is Type.STR:
            v = self.ev(x)
            return self.pstr(f"tpa_str_repr({v}, @)") if repr_ else v
        if x.type is Type.BYTES:                                         # tier S2c: str(b) is repr(b)
            return self.pstr(f"tpa_bytes_repr({self.ev(x)}, @)")
        v = self.ev(x)
        if x.type is Type.I64:
            if self.rep(x) == TAGGED:
                return self.pstr(f"tpa_str_from_int({v}, @)")
            return self.pstr(f"tpa_str_from_i64({v}, @)")
        if x.type is Type.F64:
            return self.pstr(f"tpa_str_from_f64({v}, @)")
        if x.type is Type.BOOL:
            return self.pstr(f"tpa_str_from_bool({v}, @)")
        return self.bad("aot/type", "str", f"str() of a {getattr(x.type, 'value', '?')} has no AOT form")

    def ev_StrNarrow(self, e: ir.StrNarrow) -> str:
        return f"TPA_STR_NARROW({self.ev(e.value)})"

    def ev_StrConcat(self, e: ir.StrConcat) -> str:
        a = self.str_value(e.left, "the left operand of +")
        b = self.str_value(e.right, "the right operand of +")
        return self.pstr(f"tpa_str_concat({a}, {b}, @)")

    def ev_StrRepeat(self, e: ir.StrRepeat) -> str:
        if e.count_first:
            n_val = self.ev(e.count)
            s = self.str_value(e.value, "the str operand of *")
        else:
            s = self.str_value(e.value, "the str operand of *")
            n_val = self.ev(e.count)
        if self.rep(e.count) == TAGGED:            # CPython's OverflowError for a count outside 64 bits
            n = self.tmp("int64_t")
            self.emit(f"if (tpa_int_to_count({n_val}, &{n})) {self.fail()}")
        else:
            n = n_val
        return self.pstr(f"tpa_str_repeat({s}, {n}, @)")

    def ev_StrCompare(self, e: ir.StrCompare) -> str:
        if Type.STR_OPT in (e.left.type, e.right.type):       # tier S2a: None equals only None
            a, b = self.ev(e.left), self.ev(e.right)
            return f"({'!' if e.op is ir.CompareKind.NE else ''}tpa_str_eq_opt({a}, {b}))"
        a = self.str_value(e.left, "a str comparison")
        b = self.str_value(e.right, "a str comparison")
        if e.op is ir.CompareKind.EQ:
            return f"tpa_str_eq({a}, {b})"
        if e.op is ir.CompareKind.NE:
            return f"(!tpa_str_eq({a}, {b}))"
        return f"(tpa_str_cmp({a}, {b}) {e.op.value} 0)"

    def ev_StrContains(self, e: ir.StrContains) -> str:
        needle = self.str_value(e.needle, "the left operand of `in`")
        hay = self.str_value(e.hay, "the right operand of `in`")
        return f"({'!' if e.negate else ''}tpa_str_contains({hay}, {needle}))"

    def ev_StrLen(self, e: ir.StrLen) -> str:
        return f"(({self.str_value(e.value, 'the argument of len()')})->len)"

    def ev_StrIndex(self, e: ir.StrIndex) -> str:
        s = self.str_value(e.value, "the indexed str")
        i = self.raw_index(e.index)                # an int outside 64 bits: CPython's IndexError
        return self.pstr(f"tpa_str_index({s}, {i}, @)")

    def ev_StrSlice(self, e: ir.StrSlice) -> str:
        s = self.str_value(e.value, "the sliced str")
        vals, has = [], []
        for b, flag in ((e.start, "TPA_SLICE_START"), (e.stop, "TPA_SLICE_STOP"), (e.step, "TPA_SLICE_STEP")):
            if b is None:
                vals.append("0")
            else:
                vals.append(self.clamp(b))
                has.append(flag)
        return self.pstr(f"tpa_str_slice({s}, {vals[0]}, {vals[1]}, {vals[2]}, {' | '.join(has) or '0'}, @)")

    def ev_StrOf(self, e: ir.StrOf) -> str:
        return self.str_of(e.value, e.repr)

    # -- tier S2c: bytes (a `tpa_str` of kind 1)

    def ev_BytesIndex(self, e: ir.BytesIndex) -> str:
        b = self.str_value(e.value, "the indexed bytes")
        i = self.raw_index(e.index)                # an int outside 64 bits: CPython's IndexError
        return self.fallible("int64_t", f"tpa_bytes_index({b}, {i}, @)")

    def ev_RangeIndex(self, e: ir.RangeIndex) -> str:
        if self.rep(e) == TAGGED:                  # a length outside 64 bits: the position is a big-capable int
            i = self.tagged(e.index)
            return self.fallible_int(f"tpa_range_index_big({i}, {self.tagged(e.length)}, @)")
        i = self.raw_index(e.index)                # an int outside 64 bits: CPython's IndexError
        n = self.raw_index(e.length)
        return self.fallible("int64_t", f"tpa_range_index({i}, {n}, @)")

    def ev_BytesContainsInt(self, e: ir.BytesContainsInt) -> str:
        x = self.clamp(e.needle)                   # an int outside 64 bits clamps (PyNumber_AsSsize_t(x, NULL))
        b = self.str_value(e.hay, "the right operand of `in`")
        found = self.fallible("int", f"tpa_bytes_contains_int({b}, {x}, @)")
        return f"(!{found})" if e.negate else found

    def ev_StrEncode(self, e: ir.StrEncode) -> str:
        return self.pstr(f"tpa_str_encode({self.str_value(e.value, 'the receiver of encode()')}, @)")

    def ev_BytesDecode(self, e: ir.BytesDecode) -> str:
        return self.pstr(f"tpa_bytes_decode({self.str_value(e.value, 'the receiver of decode()')}, @)")

    def ev_BytesNew(self, e: ir.BytesNew) -> str:
        v = self.ev(e.count)
        if self.rep(e.count) == TAGGED:            # CPython's OverflowError for a count outside 64 bits
            n = self.tmp("int64_t")
            self.emit(f"if (tpa_int_to_count({v}, &{n})) {self.fail()}")
        else:
            n = v
        return self.pstr(f"tpa_bytes_zeros({n}, @)")

    def ev_BytesFromList(self, e: ir.BytesFromList) -> str:
        found = self.grow_list(e.array, "bytes()")
        if found is None:
            return "0"
        fn = "tpa_bytes_from_int_list" if found[1] == "int" else "tpa_bytes_from_i64_list"
        return self.pstr(f"{fn}({found[0]}, @)")

    def ev_BytesDisplay(self, e: ir.BytesDisplay) -> str:
        if not e.items:
            return self.g.str_lit("")
        vals = [self.clamp(x) for x in e.items]   # every item first, left to right (an int outside 64 bits clamps)
        t = self.pslot()
        self.emit("{")
        self.emit(f"    int64_t items_[{len(vals)}];")
        for i, v in enumerate(vals):
            self.emit(f"    items_[{i}] = {v};")
        self.emit(f"    if (tpa_bytes__from_items(items_, 0, {len(vals)}, &{t})) {self.fail()}")
        self.emit("}")
        return t

    def ev_StrOrd(self, e: ir.StrOrd) -> str:
        s = self.str_value(e.value, "the argument of ord()")
        return self.fallible("int64_t", f"tpa_str_ord({s}, @)")

    def ev_StrChr(self, e: ir.StrChr) -> str:
        v = self.ev(e.value)
        if self.rep(e.value) == TAGGED:
            return self.pstr(f"tpa_str_chr_int({v}, @)")
        return self.pstr(f"tpa_str_chr_i64({v}, @)")

    def ev_ArgvStr(self, e: ir.ArgvStr) -> str:
        self.g.argv_int = True                      # the entry keeps the arguments whole (UTF-16 on Windows)
        i = self.raw_index(e.index)
        return self.pstr(f"tpa_str_argv({i}, @)")

    def ev_StrParseInt(self, e: ir.StrParseInt) -> str:
        s = self.str_value(e.value, "the argument of int()")
        return self.fallible_int(f"tpa_str_to_int({s}, @)")

    def ev_StrParseFloat(self, e: ir.StrParseFloat) -> str:
        s = self.str_value(e.value, "the argument of float()")       # tier S2c
        return self.fallible("double", f"tpa_str_to_f64({s}, @)")

    def ev_StrWrite(self, e: ir.StrWrite) -> str:
        s = self.str_value(e.value, "the argument of write()")
        if e.err:
            self.emit(f"tpa_str_write_err({s});")
        else:
            self.emit(f"if (tpa_str_print({s})) {self.fail()}")
        return f"(({s})->len)"

    def ev_StdinRead(self, e: ir.StdinRead) -> str:
        if e.prompt is not None:
            self.emit(f"if (tpa_str_print({self.str_value(e.prompt, 'the prompt of input()')})) {self.fail()}")
        return self.pstr(f"tpa_stdin_read({('input', 'readline', 'read').index(e.what)}, @)")

    def fstring_parts(self, f: ir.FString) -> list[str] | None:
        """Every part of an f-string as a borrowed str, evaluated in order (all of them before anything is built)."""
        parts = []
        for part in f.parts:
            if isinstance(part, ir.Const) and isinstance(part.value, str):
                parts.append(self.g.str_lit(part.value))
            elif isinstance(part, ir.FormatField):
                if part.precision is not None:
                    v = self.ev(part.value)
                    parts.append(self.pstr(f"tpa_str_format_f64_fixed({v}, {part.precision}, @)"))
                else:
                    parts.append(self.str_of(part.value, part.repr))
            else:
                self.bad("aot/f-string", "f-string", "an f-string part has a form the AOT mode does not know")
                return None
        return parts

    def join(self, parts: list[str]) -> str:
        if not parts:
            return self.g.str_lit("")
        if len(parts) == 1:
            return parts[0]
        self.emit("{")
        self.emit(f"    tpa_str *parts_[{len(parts)}];")
        for i, v in enumerate(parts):
            self.emit(f"    parts_[{i}] = {v};")
        t = self.pslot()
        self.emit(f"    if (tpa_str_join(parts_, {len(parts)}, &{t})) {self.fail()}")
        self.emit("}")
        return t

    def ev_FString(self, e: ir.FString) -> str:
        """An f-string that is a str value: every field is evaluated, in order, then the string is made."""
        parts = self.fstring_parts(e)
        return "NULL" if parts is None else self.join(parts)

    def fallible_int(self, call: str) -> str:
        """A TAGGED result: the slot is emptied, then written only by a successful call (`@` is its address)."""
        t = self.tslot()
        self.emit(f"tpa_int_clear(&{t});")
        self.emit(f"if ({call.replace('@', '&' + t)}) {self.fail()}")
        return t

    def tagged(self, e: ir.Expr) -> str:
        """The C expression of the int `e` as a borrowed TAGGED value (a RAW one is converted)."""
        if self.rep(e) == RAW and isinstance(e, ir.Const) and e.type is Type.I64 \
                and -(2**62) <= int(e.value) < 2**62:
            return f"tpa_int_small({_i64(int(e.value))})"
        v = self.ev(e)
        if self.rep(e) == TAGGED or e.type is not Type.I64:
            if e.type is Type.BOOL:
                return f"tpa_int_small((int64_t)({v}))"
            return v
        return self.fallible_int(f"tpa_int_from_i64({v}, @)")

    def raw_index(self, e: ir.Expr) -> str:
        """An int64 C expression for an index or a count: a RAW value as it is, a TAGGED one through the check that
        raises the reference's IndexError when it does not fit."""
        v = self.ev(e)
        if self.rep(e) == RAW:
            return v
        t = self.tmp("int64_t")
        self.emit(f"if (tpa_int_to_index({v}, &{t})) {self.fail()}")
        return t

    # -- helpers

    def line(self) -> int:
        if self.cur is not None and 0 <= self.cur < len(self.orig):
            return self.orig[self.cur].lineno
        return self.f.source_line

    def display(self) -> str:
        return "__main__" if self.f.name == MAIN else self.f.name

    def bad(self, rule: str, name: str, message: str) -> str:
        self.found.append(Finding(self.g.program.rel, self.line(), "error", None, rule, name, message,
                                  self.display()))
        return "0"

    def emit(self, s: str) -> None:
        self.lines.append("    " * self.depth + s)

    def tmp(self, ctype: str, init: str = "0") -> str:
        n = f"t{len(self.temps)}"
        self.temps.append((ctype, n, init))
        return n

    def list_tmp(self, kind: str) -> str:
        return self.tmp(list_ptr(kind).strip(), "NULL")

    def kind(self, name: str) -> str:
        """The kind of the list name `name` of this function."""
        return self.g.array_kind(self.f.name, name, self.types[name])

    def value_kind(self, e: ir.Expr) -> str | None:
        """The kind of the list a list name or a call gives (None for a creation or a copy, which take their target's)."""
        if isinstance(e, ir.Local) and e.name in self.types and self.types[e.name] in LIST:
            return self.kind(e.name)
        if isinstance(e, ir.Call):
            callee = self.g.fns.get(e.function)
            if callee is not None and callee.returns in LIST:
                return self.g.ret_kind(callee)
        return None

    def kinds_agree(self, e: ir.Expr, kind: str, what: str) -> bool:
        """A list name or a call result bound to a list of `kind` must be a list of that kind: the classification merges
        them, so a mismatch is a defect of the analysis, reported instead of generating a wrong access."""
        got = ({Type.I64_ARRAY: "int", Type.F64_ARRAY: "f64"}.get(e.type) if isinstance(e, ir.ListRow)
               else self.value_kind(e))                         # (tier S2c: an int row is big-capable)
        if got is not None and got != kind:
            self.bad("aot/type", what, f"a list of kind {got} is used where one of kind {kind} is needed (the list "
                     "classification did not merge them)")
            return False
        return True

    def fail(self) -> str:
        self.fails += 1
        pre = ""
        if self.g.del_set:
            # PR-D1b: the temporaries on the value stack are released first (before any handler runs), newest first;
            # a handler or `finally` block this failure leaves hands its exception to the new one as its context
            pre = "".join(f"{self.drel(c)}({n}); {n} = NULL; " for c, n in reversed(self.dslots))
            depth = self.catch_hdepth[-1] if self.catches else 0
            pre += self.leave_scopes(depth, failing=True)
        if self.catches:                        # tier S3b: inside a `try` body a failure goes to its handlers
            self.catch_used.add(self.catches[-1])
            target = f"goto {self.catches[-1]};"
        else:
            self.cleanup_used = True
            target = "rc = -1; goto tp_cleanup;"
        # tier T1c: a failure under a container lock gives the lock back first; then (PR-D1b) the value stack is released,
        # outside the lock (L2: a release that can reach zero runs no `__del__` under a container lock)
        unlock = " ".join(reversed(self.held)) + " " if self.held else ""
        if not unlock and not pre and not self.catches:
            return FAIL
        return "{ " + unlock + pre + target + " }"

    def leave_scopes(self, depth: int, failing: bool = False) -> str:
        """PR-D1b: the C text that leaves the handler scopes above `depth` (innermost first): the handled-exception pointer is
        restored and the handled exception's keep record is released, or, leaving by a failure, handed to the new
        pending exception as its context."""
        out = ""
        for kp, saved in reversed(self.hscopes[depth:]):
            out += f"tpa_handled = {saved}; "
            out += (f"tpa_keep_leave_failing({kp}); {kp} = NULL; " if failing else f"tpa_keep_free({kp}); {kp} = NULL; ")
        return out

    def push_scope(self, what: str, fin: "_Fin | None") -> None:
        self.scopes.append((what, fin))
        self.scope_hdepth.append(len(self.hscopes))

    def pop_scope(self) -> None:
        self.scopes.pop()
        self.scope_hdepth.pop()

    def leave(self) -> None:
        """Leave the function with status 0 through the one cleanup point (tier S3c: through the `finally` blocks around)."""
        self.jump("return")

    def capture(self, fn):
        """Run `fn()` one level deeper and return (its result, the lines it emitted)."""
        saved, self.lines = self.lines, []
        self.depth += 1
        try:
            r = fn()
            return r, self.lines
        finally:
            self.depth -= 1
            self.lines = saved

    def fallible(self, ctype: str, call: str) -> str:
        t = self.tmp(ctype)
        self.emit(f"if ({call.replace('@', '&' + t)}) {self.fail()}")
        return t

    def ctype(self, t: Type, what: str) -> str:
        if t in CTYPE:
            return CTYPE[t]
        self.bad("aot/type", what, f"`{what}` has the type {t.value}, which is outside the first AOT step")
        return "int64_t"

    # -- finding the source text of an operation

    def expr_text(self, e: ir.Expr, op_cls: type) -> str | None:
        if self.cur is None or not 0 <= self.cur < len(self.orig):
            return None
        stmt = self.orig[self.cur]
        cands: list[ast.AST] = []
        for root in _roots(stmt):
            for n in ast.walk(root):
                if isinstance(n, ast.BinOp) and isinstance(n.op, op_cls) and op_cls is not ast.USub:
                    cands.append(n)
                elif isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.USub) and op_cls is ast.USub:
                    cands.append(n)
                elif (op_cls is ast.USub and isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                      and n.func.id == "abs" and len(n.args) == 1):
                    cands.append(n)             # abs(x) is `-x` where x is negative
        if isinstance(stmt, ast.AugAssign) and isinstance(stmt.op, op_cls) and op_cls is not ast.USub:
            cands.append(stmt)
        if len(cands) > 1:
            want = _norm(_ir_text(e))
            exact = [c for c in cands if _norm(_plain(c)) == want]
            cands = exact if exact else cands
        if len(cands) > 1 and len({_plain(c) for c in cands}) == 1:
            cands = cands[:1]                  # the same text twice (`(i + j) * (i + j + 1)`): either names it
        if len(cands) != 1:
            return None
        return ast.get_source_segment(self.g.program.source, cands[0])

    def unproven(self, e: ir.Expr, rule: str, symbol: str, op_cls: type, why: str) -> str:
        text = self.expr_text(e, op_cls)
        what = f"`{text}`" if text else f"the `{symbol}` at line {self.line()}"
        return self.bad(rule, symbol, f"the int operation {what} is not proved to stay inside 64 bits"
                        f"{why}; big integers arrive in a later step")

    # -- expressions

    def ev(self, e: ir.Expr) -> str:
        m = getattr(self, "ev_" + type(e).__name__, None)
        if m is None:
            return self.node_error(e)
        if self.g.del_set and isinstance(e, _WHOLE_DICT) and any(
                x is not None and self.g.del_dict(self.dict_kinds(x)) is not None
                for x in (getattr(e, n, None) for n in ("dict", "value", "left", "right"))
                if isinstance(x, ir.Expr) and x.type is Type.DICT):
            return self.bad("aot/del-container-op", "dict", f"`{type(e).__name__}` of a dict of a class whose instances are referenced "
                            "weakly is not supported: loop over it instead")
        if self.g.del_set and e.type is Type.OBJ and not isinstance(
                e, (ir.Local, ir.FieldGet, ir.New, ir.Call, ir.Const, ir.ExcObj, ir.ObjListIndex, ir.ListPop, ir.DictGet, ir.DictPop)):
            return self.bad("aot/del-shape", type(e).__name__, "an instance expression of this shape is outside what the exact "
                            "release rules of a class with a finalizer cover")
        if self.tgroups:
            self.col_op_check(e)
        return m(e)

    def node_error(self, e: object) -> str:
        n = type(e).__name__
        if isinstance(e, ir.CallObject):
            callee = e.callee.name if isinstance(e.callee, ir.Global) else "an object"
            if callee in self.g.fns:
                return self.bad("aot/call", callee, f"the call of `{callee}` passes arguments whose types differ from "
                                "its annotations (CPython passes them unconverted), so it is not a direct call")
            return self.bad("aot/call", callee, f"the call of {callee} is not compiled without CPython (the first AOT step "
                            "calls the program's functions, float, the math functions and print)")
        if isinstance(e, ir.Global):
            return self.bad("aot/global", e.name, f"`{e.name}` is read as a Python global, which has no form without CPython")
        if isinstance(e, ir.Box):
            return self.bad("aot/object", n, "a value is turned into a Python object, which has no form without CPython")
        return self.bad("aot/ir-node", n, f"the IR node {n} needs CPython objects and has no AOT form in the first step")

    def ev_Const(self, e: ir.Const) -> str:
        if e.type is Type.I64:
            return _i64(int(e.value))
        if e.type is Type.F64:
            return _f64(float(e.value))
        if e.type is Type.BOOL:
            return "1" if e.value else "0"
        if e.type is Type.NONE:
            return "0"
        if e.type in (Type.OBJ, Type.STR_OPT) and e.value is None:
            return "NULL"
        if e.type is Type.STR and isinstance(e.value, str):
            return self.g.str_lit(e.value)
        if e.type is Type.BYTES and isinstance(e.value, bytes):
            return self.g.str_lit(e.value.decode("latin-1"))    # tier S2c: the same static object, kind 1
        return self.bad("aot/str", "str", "a string object other than a str value has no AOT form")

    def ev_Is(self, e: ir.Is) -> str:
        if self.g.del_set and (self.dcls(e.left) or self.dcls(e.right)):
            vals = [(x, self.ev(x)) for x in (e.left, e.right)]
            t = self.tmp(CTYPE[Type.BOOL])
            self.emit(f"{t} = ({vals[0][1]} {'!=' if e.negate else '=='} {vals[1][1]});")
            for x, v in reversed(vals):
                c = self.dcls(x)
                if c is not None and not isinstance(x, ir.Local):
                    self.drelease(c, v)               # an identity test pops its operands at once
            return t
        left = self.ev(e.left)
        right = self.ev(e.right)
        return f"({left} != {right})" if e.negate else f"({left} == {right})"

    def emit_guarded(self, lk: str, ul: str, *stmts: str) -> None:
        """`stmts` as separate lines (the code of a program without threads), or on one line inside the lock."""
        if lk:
            self.emit(lk + " ".join(stmts) + ul)
        else:
            for st in stmts:
                self.emit(st)

    def fld_guard(self, obj_e: ir.Expr, cls: str, obj: str, fd: ir.FieldDecl) -> tuple[str, str]:
        """Tier T1b: the lock and unlock statements (empty text when none is needed) around the read or the write of a field
        whose object may be shared between threads: a mutable reference field (a load that retains, a store that exchanges
        and releases) is guarded by the object's stripe lock, a scalar field by relaxed atomic accesses (the empty text
        here, the caller picks the atomic form). A field no thread can reach is not touched."""
        if cls not in self.g.shared_classes or not self.shared_expr(obj_e):
            return "", ""
        if obj in self.held_objs:                   # tier T1c: a list of tuples field, under the instance's lock already
            return "", ""
        self.g.uses_shared = True
        return f"tpa_lock_obj({obj}); ", f" tpa_unlock_obj({obj});"

    def ev_FieldGet(self, e: ir.FieldGet) -> str:
        if not self.g.del_set or e.cls not in self.g.del_set or isinstance(e.obj, ir.Local) or self.dcls(e.obj) is None:
            return self.field_get(e)
        # PR-D1a: the object is a temporary (a call result, a constructor, another field read): CPython pops it right
        # after the load, so what was read is copied out and the temporary released at once
        obj = self.ev(e.obj)
        if not any(x[1] == obj for x in self.dslots):
            return self.bad("aot/del-shape", e.field, "an attribute of a temporary that no counted slot holds")
        fd = self.g.cls_analysis.field_map.get((e.cls, e.field))
        r = self.field_get(e, obj)
        mf = mangle(e.field)
        if fd is not None and r == f"({obj}->f_{mf})":
            ct = CTYPE[fd.type] if fd.type in CTYPE else "int64_t"
            t = self.tmp(ct)
            self.emit(f"{t} = {r};")
            r = t
        self.drelease(self.dcls(e.obj) or "", obj)
        return r

    def field_get(self, e: ir.FieldGet, pre: str | None = None) -> str:
        fd = self.g.cls_analysis.field_map.get((e.cls, e.field))
        if fd is None:
            return self.bad("aot/type", e.field, f"unknown field `{e.cls}.{e.field}`")
        if isinstance(e.obj, ir.Local) and self.is_virtual(e.obj.name):
            vf = self.vfield(e.obj.name, e.field)
            if fd.type in (Type.F64, Type.BOOL):
                return vf
            if fd.type is Type.I64:
                if self.g.reps.field(e.cls, e.field) == TAGGED:
                    t = self.tslot()
                    self.emit(f"tpa_int_set(&{t}, {vf});")
                    return t
                return vf
            if fd.type in LIST:
                kind = "f64" if fd.type is Type.F64_ARRAY else (
                    "int" if self.g.reps.field_list_big(e.cls, e.field) else "i64")
                t = self.tmp(list_ptr(kind), "NULL")
                self.list_slots.append((kind, t))
                self.emit(f"{lfn(kind, 'release')}({t}); {t} = {vf}; {lfn(kind, 'retain')}({t});")
                return t
            if fd.type in (Type.STR, Type.STR_OPT, Type.BYTES):
                t = self.pslot()
                self.emit(f"tpa_str_set(&{t}, {vf});")
                return t
            if fd.type is Type.OBJ_LIST:                 # (not reached: a class with a list is never virtual)
                t = self.olslot()
                self.emit(f"tpa_obj_list_set(&{t}, {vf});")
                return t
            assert fd.cls is not None
            t = self.oslot(fd.cls)
            mc = mangle(fd.cls)
            self.emit(f"tpa_cls_{mc}_release({t}); {t} = {vf}; tpa_cls_{mc}_retain({t});")
            return t
        region_obj = self.expr_region_cls(e.obj) is not None      # PR-O2b: the object lives in a region
        obj = pre if pre is not None else self.ev(e.obj)
        mf = mangle(e.field)
        if optionals.held(e.cls) is not None:           # #713: never changes, so no lock
            got = f"tpa_cls_{mangle(e.cls)}_get({obj})"
            if fd.type is Type.I64 and self.g.reps.field(e.cls, e.field) == TAGGED:
                t = self.tslot()
                self.emit(f"tpa_int_set(&{t}, {got});")
                return t
            return got
        lk, ul = self.fld_guard(e.obj, e.cls, obj, fd)               # tier T1b: a field of an object that may be shared
        if fd.type in (Type.F64, Type.BOOL):
            if lk:
                return f"{'tpa_fld_ld_f64' if fd.type is Type.F64 else 'tpa_fld_ld_u8'}(&{obj}->f_{mf})"
            return f"({obj}->f_{mf})"
        if fd.type is Type.I64:
            if self.g.reps.field(e.cls, e.field) == TAGGED:
                t = self.tslot()
                self.emit(f"{lk}tpa_int_set(&{t}, {obj}->f_{mf});{ul}")
                return t
            if lk:
                return f"tpa_fld_ld_i64(&{obj}->f_{mf})"
            return f"({obj}->f_{mf})"
        if fd.type is Type.OBJ_LIST:
            # tier S2a: a list field is never immutable (review B4/S1): the list is held by a counted slot while it is
            # in use, so a call that rebinds the field cannot free it under the expression
            t = self.olslot()
            self.emit(f"{lk}tpa_obj_list_set(&{t}, {obj}->f_{mf});{ul}")
            if fd.cls in self.g.del_set:
                self.dslots.append(("[]" + fd.cls, t))     # PR-D1c: released with its statement
            return t
        if fd.type is Type.DICT:
            t = self.dslot()                               # tier S2b: held as a list field is, for the same reason
            self.emit(f"{lk}tpa_dict_set(&{t}, {obj}->f_{mf});{ul}")
            if (c := self.g.del_dict(fd.kinds)) is not None:
                self.dslots.append(("{}" + c, t))
            return t
        if fd.type in (Type.DICT_LIST, *ir.LIST_LISTS):
            t = self.olslot()                              # tier S2b: a list of dicts, held as a list field is
            self.emit(f"{lk}tpa_obj_list_set(&{t}, {obj}->f_{mf});{ul}")
            return t
        if fd.type in STR_LISTS:
            t = self.lslot()                               # #443 S2: a list of str, held as a list field is
            self.emit(f"{lk}tpa_str_list_set(&{t}, {obj}->f_{mf});{ul}")
            return t
        if fd.type in (Type.STR, Type.STR_OPT, Type.BYTES):
            # a field that may be rebound while the value is in use is held by a slot; an immutable field of an
            # object the function cannot drop is borrowed (as a list field, PR-O1 elision rule 3)
            if (not region_obj and self.g.cls_analysis.field_elidable(e.cls, e.field)
                    and isinstance(e.obj, ir.Local) and e.obj.name not in self.assigned):
                return f"({obj}->f_{mf})"
            t = self.pslot()
            self.emit(f"{lk}tpa_str_set(&{t}, {obj}->f_{mf});{ul}")
            return t
        if fd.type in LIST:
            kind = "f64" if fd.type is Type.F64_ARRAY else (
                "int" if self.g.reps.field_list_big(e.cls, e.field) else "i64")
            if (not region_obj and self.g.cls_analysis.field_elidable(e.cls, e.field)
                    and isinstance(e.obj, ir.Local) and e.obj.name not in self.assigned):
                return f"({obj}->f_{mf})"
            t = self.tmp(list_ptr(kind), "NULL")
            self.list_slots.append((kind, t))
            self.emit(f"{lk}{lfn(kind, 'release')}({t}); {t} = {obj}->f_{mf}; {lfn(kind, 'retain')}({t});{ul}")
            return t
        assert fd.cls is not None
        if region_obj:
            if fd.cls in self.regions:
                return f"({obj}->f_{mf})"          # a region pointer: no count, nothing to retain
            # an owned heap object held by a region object: a mutable field, retained into a temporary
            t = self.oslot(fd.cls)
            mc = mangle(fd.cls)
            self.emit(f"{lk}tpa_cls_{mc}_release({t}); {t} = {obj}->f_{mf}; tpa_cls_{mc}_retain({t});{ul}")
            return t
        if (self.g.cls_analysis.field_elidable(e.cls, e.field)
                and isinstance(e.obj, ir.Local) and e.obj.name not in self.assigned):
            return f"({obj}->f_{mf})"
        # Mutable class field read, or any field of a cyclic-capable class (PR-O2c): MUST retain into a
        # temporary (elision conditions 3 and 4).
        t = self.oslot(fd.cls)
        mc = mangle(fd.cls)
        self.emit(f"{lk}tpa_cls_{mc}_release({t}); {t} = {obj}->f_{mf}; tpa_cls_{mc}_retain({t});{ul}")
        return t

    def ev_New(self, e: ir.New) -> str:
        if e.cls in self.regions:
            return self._emit_region_new(e)
        init_fn = self.g.fns.get(f"{e.cls}.__init__")
        args: list[str] = []
        moves: list[tuple[int, str]] = []
        if init_fn is not None:
            ok = True
            for p, a in zip(init_fn.params[1:], e.args):
                if isinstance(p, ir.ArrayParam):
                    if not (isinstance(a, ir.Local) and a.type is p.type and a.name in self.types):
                        ok = False
                        self.bad("aot/type", init_fn.name, f"the argument for list parameter `{p.name}` of "
                                 f"`{init_fn.name}` is not a list of its type")
                    elif self.kind(a.name) != self.g.array_kind(init_fn.name, p.name, p.type):
                        ok = False
                        self.bad("aot/type", init_fn.name, f"the list `{a.name}` and the parameter `{p.name}` of "
                                 f"`{init_fn.name}` are lists of different kinds")
                    else:
                        args.append(f"v_{mangle(a.name)}")
                elif isinstance(p, ir.Param) and self.g.tagged_param(init_fn, p):
                    args.append(self.tagged(a))
                elif self.g.del_owned_param(init_fn, p):
                    moves.append((len(args), self.own_obj(a)))       # PR-D1a: the constructor owns it
                    args.append("NULL")
                else:
                    if not self.no_region(a, f"the {e.cls} constructor (a heap object)"):
                        ok = False
                    args.append(self.ev(a))
                    if a.type is Type.I64 and self.rep(a) == TAGGED:
                        ok = False
                        self.bad("aot/type", init_fn.name, f"a TAGGED int is passed for the RAW parameter "
                                 f"`{p.name}` of `{init_fn.name}` (the representation did not converge)")
            if not ok:
                return "NULL"
            for i, slot in moves:
                args[i] = self.take(slot)
        else:
            for a in e.args:
                if not self.no_region(a, f"the {e.cls} constructor (a heap object)"):
                    return "NULL"
                args.append(self.ev(a))
        t = self.oslot(e.cls)
        mc = mangle(e.cls)
        self.emit(f"tpa_cls_{mc}_release({t}); {t} = NULL;")
        self.emit(f"if (tpa_cls_{mc}_new({', '.join(args + ['&' + t])})) {self.fail()}")
        return t

    def _is_class_local(self, name: str) -> bool:
        if name in self.f.local_classes:
            return True
        return any(isinstance(p, ir.Param) and p.name == name and p.cls is not None for p in self.f.params)

    def ev_Local(self, e: ir.Local) -> str:
        if e.type not in CTYPE and e.type not in LIST and e.type not in (Type.STR, *STR_LISTS, Type.STR_OPT, Type.BYTES,
                                                                          Type.OBJ_LIST, Type.DICT, Type.DICT_LIST,
                                                                          *ir.LIST_LISTS) \
                and not (e.type is Type.OBJ and self._is_class_local(e.name)):
            self.ctype(e.type, e.name)
        return f"v_{mangle(e.name)}"

    def ev_ToFloat(self, e: ir.ToFloat) -> str:
        v = self.ev(e.operand)
        if e.operand.type is Type.F64:
            return v
        if e.operand.type is Type.I64 and self.rep(e.operand) == TAGGED:
            # float(n): correctly rounded, OverflowError "int too large to convert to float" (tpa_int_to_f64)
            return self.fallible("double", f"tpa_int_to_f64({v}, @)")
        if e.operand.type in (Type.I64, Type.BOOL):
            return f"((double){v})"                     # round to nearest even, as CPython's int to float
        return self.bad("aot/type", "float", f"float() of a {e.operand.type.value} is outside the first AOT step")

    def lazy_float(self, x: ir.Expr) -> tuple[str, bool]:
        """An operand of a float operation: its value, and whether its conversion from a TAGGED int is still to do.
        CPython evaluates both operands of `a + b` first and converts the int where the operation runs (so a call on
        the right runs, and may raise, before an int on the left is found too large for a float); `float(n)` written
        in the source converts at once, and so does a call argument."""
        if isinstance(x, ir.ToFloat) and not x.explicit and x.operand.type is Type.I64 \
                and self.rep(x.operand) == TAGGED:
            return self.ev(x.operand), True
        return self.ev(x), False

    def float_args(self, xs) -> list[str]:
        """The values of the operands `xs` of one float operation: all evaluated, then each TAGGED int converted in order."""
        vals = [self.lazy_float(x) for x in xs]
        return [self.fallible("double", f"tpa_int_to_f64({v}, @)") if pending else v for v, pending in vals]

    def ev_And(self, e: ir.And) -> str:
        return self.shortcut(e, "&&", "")

    def ev_Or(self, e: ir.Or) -> str:
        return self.shortcut(e, "||", "!")

    def shortcut(self, e, c_op: str, negate: str) -> str:
        a = self.ev(e.left)
        b, pre = self.capture(lambda: self.ev(e.right))
        if not pre:
            return f"({a} {c_op} {b})"
        t = self.tmp("int")
        self.emit(f"{t} = {a};")
        self.emit(f"if ({negate}{t}) {{")
        self.lines.extend(pre)
        self.emit(f"    {t} = {b};")
        self.emit("}")
        return t

    def ev_Cond(self, e: ir.Cond) -> str:
        """`then if cond else orelse`: only the chosen branch runs (a branch that emits statements, an element
        read or a fallible operation, makes this an `if` statement into a temporary)."""
        if e.type in (Type.STR, Type.STR_OPT, Type.BYTES):
            c = self.ev(e.cond)
            a, pre_a = self.capture(lambda: self.ev(e.then))
            b, pre_b = self.capture(lambda: self.ev(e.orelse))
            t = self.tmp("tpa_str *", "NULL")          # borrows the chosen branch's value for this statement
            self.emit(f"if ({_unwrap(c)}) {{")
            self.lines.extend(pre_a)
            self.emit(f"    {t} = {a};")
            self.emit("} else {")
            self.lines.extend(pre_b)
            self.emit(f"    {t} = {b};")
            self.emit("}")
            return t
        if e.type not in CTYPE:
            return self.ctype(e.type, "conditional expression") and "0"
        c = self.ev(e.cond)
        if e.type is Type.I64 and self.rep(e) == TAGGED:
            a, pre_a = self.capture(lambda: self.tagged(e.then))
            b, pre_b = self.capture(lambda: self.tagged(e.orelse))
            t = self.tslot()
            self.emit(f"if ({_unwrap(c)}) {{")
            self.lines.extend(pre_a)
            self.emit(f"    tpa_int_set(&{t}, {a});")
            self.emit("} else {")
            self.lines.extend(pre_b)
            self.emit(f"    tpa_int_set(&{t}, {b});")
            self.emit("}")
            return t
        a, pre_a = self.capture(lambda: self.ev(e.then))
        b, pre_b = self.capture(lambda: self.ev(e.orelse))
        if not pre_a and not pre_b:
            return f"({c} ? {a} : {b})"
        t = self.tmp(CTYPE[e.type])
        self.emit(f"if ({_unwrap(c)}) {{")
        self.lines.extend(pre_a)
        self.emit(f"    {t} = {a};")
        self.emit("} else {")
        self.lines.extend(pre_b)
        self.emit(f"    {t} = {b};")
        self.emit("}")
        return t

    def ev_TupleIndex(self, e: ir.TupleIndex) -> str:
        """`t[i]` of a split tuple: the index, its slot (IndexError("tuple index out of range")), then the chosen
        element local, read as `ev_Cond` reads a branch."""
        i = self.raw_index(e.index)
        k = self.tmp("int64_t")
        self.emit(f"if (tpa_tuple_slot({len(e.elements)}, {i}, &{k})) {self.fail()}")
        if e.type is Type.I64 and self.rep(e) == TAGGED:
            t = self.tslot()
            self.emit(f"switch ({k}) {{")
            for n, x in enumerate(e.elements):
                v, pre = self.capture(lambda x=x: self.tagged(x))
                self.emit(f"case {n}:")
                self.lines.extend(pre)
                self.emit(f"    tpa_int_set(&{t}, {v});")
                self.emit("    break;")
            self.emit("}")
            return t
        if e.type is not Type.STR and e.type not in CTYPE:
            return self.ctype(e.type, "tuple element") and "0"
        t = self.tmp("tpa_str *", "NULL") if e.type is Type.STR else self.tmp(CTYPE[e.type])
        self.emit(f"switch ({k}) {{")             # (a str element is borrowed from its local for this statement)
        for n, x in enumerate(e.elements):
            v, pre = self.capture(lambda x=x: self.ev(x))
            self.emit(f"case {n}:")
            self.lines.extend(pre)
            self.emit(f"    {t} = {v};")
            self.emit("    break;")
        self.emit("}")
        return t

    def ev_UnaryOp(self, e: ir.UnaryOp) -> str:
        t = e.operand.type
        if e.op is ir.UnaryOpKind.NOT and t is Type.BOOL:
            return f"(!{self.ev(e.operand)})"
        if e.op is ir.UnaryOpKind.POS and t in (Type.I64, Type.F64):
            return self.ev(e.operand)
        if e.op is ir.UnaryOpKind.NEG and t is Type.F64:
            return f"(-{self.ev(e.operand)})"
        if e.op is ir.UnaryOpKind.NEG and t is Type.I64:
            if self.rep(e) == TAGGED:
                return self.fallible_int(f"tpa_int_neg({self.tagged(e.operand)}, @)")
            v = self.ev(e.operand)
            if e.proven or self.g.reps.promoted(e):
                return f"tpa_pneg_i64({v})"
            return self.unproven(e, "aot/int-unproven", "-", ast.USub, "")
        if e.op is ir.UnaryOpKind.INVERT and t is Type.I64:
            if self.rep(e) == TAGGED:
                return self.fallible_int(f"tpa_int_invert({self.tagged(e.operand)}, @)")
            return f"(~({self.ev(e.operand)}))"
        return self.bad("aot/operator", e.op.value, f"the unary `{e.op.value}` on a {t.value} is outside the first AOT step")

    def ev_Compare(self, e: ir.Compare) -> str:
        lt, rt = e.left.type, e.right.type
        a, b = self.ev(e.left), self.ev(e.right)
        op = e.op.value
        scalar = (Type.I64, Type.F64, Type.BOOL)
        if lt not in scalar or rt not in scalar:
            return self.bad("aot/type", op, f"a comparison of a {lt.value} and a {rt.value} is outside the first AOT step")
        tl = lt is Type.I64 and self.rep(e.left) == TAGGED
        tr = rt is Type.I64 and self.rep(e.right) == TAGGED
        if tl or tr:
            return self.compare_tagged(e, a, b, tl, tr)
        if lt is rt or (Type.BOOL in (lt, rt) and Type.F64 not in (lt, rt)):
            return f"({a} {op} {b})"
        code = _CMP_CODE[e.op]
        # an int against a float compares exactly (CPython's float_richcompare), a bool as the int 0 or 1
        if lt is Type.F64:
            return f"tpa_cmp_f64_i64({a}, (int64_t)({b}), {code})"
        return f"tpa_cmp_i64_f64((int64_t)({a}), {b}, {code})"

    def compare_tagged(self, e: ir.Compare, a: str, b: str, tl: bool, tr: bool) -> str:
        """A comparison with a TAGGED int operand, exact for every value: int with int through the runtime's
        comparison, int with float exactly (never through a conversion of the int), a bool as the int 0 or 1."""
        lt, rt = e.left.type, e.right.type
        code = _CMP_CODE[e.op]
        if tl and tr:
            if e.op is ir.CompareKind.EQ:
                return f"tpa_int_eq({a}, {b})"
            if e.op is ir.CompareKind.NE:
                return f"(!tpa_int_eq({a}, {b}))"
            return f"(tpa_int_cmp({a}, {b}) {e.op.value} 0)"
        if tl:                                      # the right operand is a RAW int, a bool or a float
            if rt is Type.F64:
                return f"tpa_cmp_int_f64({a}, {b}, {code})"
            return f"(tpa_int_cmp_i64({a}, (int64_t)({b})) {e.op.value} 0)"
        if lt is Type.F64:                          # the left operand is a float, the right a TAGGED int
            return f"tpa_cmp_f64_int({a}, {b}, {code})"
        swapped = {"<": ">", "<=": ">=", ">": "<", ">=": "<=", "==": "==", "!=": "!="}[e.op.value]
        return f"(tpa_int_cmp_i64({b}, (int64_t)({a})) {swapped} 0)"

    def ev_BinOp(self, e: ir.BinOp) -> str:
        lt, rt = e.left.type, e.right.type
        k = e.op
        if e.np or e.inplace:
            return self.bad("aot/ir-node", "BinOp", "a numpy or in-place operation is outside the first AOT step")
        if lt is Type.F64 and rt is Type.F64 and e.type is Type.F64:
            a, b = self.float_args((e.left, e.right))
            if k in (ir.BinOpKind.ADD, ir.BinOpKind.SUB, ir.BinOpKind.MUL):
                return f"({a} {k.value} {b})"
            fn = {
                ir.BinOpKind.TRUEDIV: "truediv",
                ir.BinOpKind.FLOORDIV: "floordiv",
                ir.BinOpKind.MOD: "mod",
                ir.BinOpKind.POW: "pow",
            }.get(k)
            if fn is None:
                return self.bad("aot/operator", k.value, f"the float operator `{k.value}` is outside the first AOT step")
            return self.fallible("double", f"tpa_{fn}_f64({a}, {b}, @)")
        if lt is Type.I64 and rt is Type.I64:
            return self.int_op(e)
        return self.bad("aot/type", k.value, f"the operator `{k.value}` on a {lt.value} and a {rt.value} is outside "
                        "the first AOT step")

    def int_op(self, e: ir.BinOp) -> str:
        k = e.op
        sym = k.value
        if k is ir.BinOpKind.TRUEDIV:
            la, ra = e.left, e.right
            if (isinstance(la, ir.Const) and isinstance(ra, ir.Const)
                    and abs(la.value) <= _EXACT_FLOAT and abs(ra.value) <= _EXACT_FLOAT):
                return self.fallible("double", f"tpa_truediv_small_i64({self.ev(la)}, {self.ev(ra)}, @)")
            if not self.g.strict:
                # int / int of anything: the correctly rounded quotient, exactly as CPython (no conversion of the
                # operands to double first); two RAW operands within plus or minus 2**53 are divided directly
                if self.rep(la) == RAW and self.rep(ra) == RAW:
                    a, b = self.ev(la), self.ev(ra)
                    return self.fallible("double", f"tpa_truediv_i64({a}, {b}, @)")
                a, b = self.tagged(la), self.tagged(ra)
                return self.fallible("double", f"tpa_int_truediv({a}, {b}, @)")
            self.ev(la), self.ev(ra)
            text = self.expr_text(e, ast.Div)
            what = f"`{text}`" if text else f"the `/` at line {self.line()}"
            return self.bad("aot/int-true-division", "/", f"the int true division {what} is not proved to have both "
                            "operands inside plus or minus 2**53, where the C division equals CPython's correctly "
                            "rounded quotient; big integers arrive in a later step")
        if self.rep(e) == TAGGED:
            fn = {
                "+": "add", "-": "sub", "*": "mul", "//": "floordiv", "%": "mod",
                "&": "and", "|": "or", "^": "xor", "<<": "lshift", ">>": "rshift", "**": "pow",
            }.get(sym)
            if fn is not None:
                a, b = self.tagged(e.left), self.tagged(e.right)
                return self.fallible_int(f"tpa_int_{fn}({a}, {b}, @)")
            return self.bad("aot/operator", sym, f"the int operator `{sym}` is outside the first AOT step")
        if k in (ir.BinOpKind.ADD, ir.BinOpKind.SUB, ir.BinOpKind.MUL):
            a, b = self.ev(e.left), self.ev(e.right)
            if not e.proven and not self.g.reps.promoted(e):
                return self.unproven(e, "aot/int-unproven", sym, _AST_OP[k], "")
            name = {"+": "add", "-": "sub", "*": "mul"}[sym]
            return f"tpa_p{name}_i64({a}, {b})"
        if k in (ir.BinOpKind.AND, ir.BinOpKind.OR, ir.BinOpKind.XOR):
            a, b = self.ev(e.left), self.ev(e.right)
            return f"({a} {sym} {b})"
        if k is ir.BinOpKind.RSHIFT:
            return self.fallible("int64_t", f"tpa_rshift_i64({self.ev(e.left)}, {self.ev(e.right)}, @)")
        if k is ir.BinOpKind.LSHIFT:
            a, b = self.ev(e.left), self.ev(e.right)
            if not e.proven:
                return self.unproven(e, "aot/int-unproven", "<<", ast.LShift, "")
            return self.fallible("int64_t", f"tpa_plshift_i64({a}, {b}, @)")
        if k is ir.BinOpKind.MOD:
            # the result lies between 0 and the divisor, so it always fits in 64 bits (not marked `proven`)
            if self.rep(e.left) == TAGGED:                  # any int modulo an int64: an int64 (aot/rep.py)
                return self.fallible("int64_t", f"tpa_int_mod_i64({self.tagged(e.left)}, {self.ev(e.right)}, @)")
            return self.fallible("int64_t", f"tpa_mod_i64({self.ev(e.left)}, {self.ev(e.right)}, @)")
        if k is ir.BinOpKind.FLOORDIV:
            r = e.right
            a, b = self.ev(e.left), self.ev(r)
            # a divisor that is a constant other than -1 cannot make INT64_MIN // d overflow (d = 0 raises)
            if e.proven or (isinstance(r, ir.Const) and r.value != -1):
                return self.fallible("int64_t", f"tpa_floordiv_i64({a}, {b}, @)")
            return self.unproven(e, "aot/int-unproven", "//", ast.FloorDiv,
                                 " (the divisor may be -1, and INT64_MIN // -1 is 2**63)")
        return self.bad("aot/operator", sym, f"the int operator `{sym}` is outside the first AOT step")

    def log_of_int(self, func: str, n: ir.Expr) -> str:
        """`math.log(n)` of an int: CPython answers it also where the int is too large for a float, and has another message."""
        v = self.ev(n)
        if n.type is Type.I64 and self.rep(n) == TAGGED:
            x, e2 = self.tmp("double"), self.tmp("int64_t")
            self.emit(f"if (tpa_int_log_arg({v}, &{x}, &{e2})) {self.fail()}")
            t = self.fallible("double", f"tpa_math_{func}({x}, @)")
            self.emit(f"if ({e2} != 0) {{ double l_ = 0; (void)tpa_math_{func}(2.0, &l_); {t} = fma(l_, (double){e2}, {t}); }}")
            return t
        self.emit(f"if (({v}) <= 0) {{ tpa_raise(TPA_ValueError, TPA_MATH_MSG_POSITIVE_INT); {self.fail()} }}")
        return self.fallible("double", f"tpa_math_{func}((double)({v}), @)")

    def ev_MathCall(self, e: ir.MathCall) -> str:
        if e.func in (ir.MathFunc.LOG, ir.MathFunc.LOG2, ir.MathFunc.LOG10) and isinstance(e.args[0], ir.ToFloat) \
                and not e.args[0].explicit and e.args[0].operand.type in (Type.I64, Type.BOOL):
            return self.log_of_int(e.func.value, e.args[0].operand)
        args = self.float_args(e.args)
        if any(a.type is not Type.F64 for a in e.args):
            return self.bad("aot/type", e.func.value, "a math function takes floats")
        if e.func in (ir.MathFunc.ISNAN, ir.MathFunc.ISINF, ir.MathFunc.ISFINITE):
            return f"tpa_math_{e.func.value}({args[0]})"
        if e.func is ir.MathFunc.NAN_PAIR:
            return f"tpa_nan_pair({args[0]}, {args[1]})"     # #443 T1d: two ordered tuples (tuples.py)
        if e.func is ir.MathFunc.ROUND_N:
            self.g.uses_str = True          # (#443: round(x, n) reads its decimal back with tp_aot_str.h's strtod)
        if e.func in (ir.MathFunc.FLOOR, ir.MathFunc.CEIL, ir.MathFunc.TRUNC, ir.MathFunc.ROUND):
            return self.fallible_int(f"tpa_math_{e.func.value}({args[0]}, @)")
        return self.fallible("double", f"tpa_math_{e.func.value}({', '.join(args)}, @)")

    # -- lists

    def list_of(self, name: str, what: str) -> tuple[str, Type] | None:
        t = self.types.get(name)
        if t not in LIST:
            self.bad("aot/type", name, f"`{name}` is not a list, but is used by {what}")
            return None
        return f"v_{mangle(name)}", t

    def ev_Len(self, e: ir.Len) -> str:
        if self.types.get(e.array) in ir.LIST_LISTS and self.lk_list(e.array) is not None:
            t = self.tmp("int64_t")                           # tier T1c: a shared list of lists, under its lock
            with self.lguard(e.array):
                self.emit(f"{t} = v_{mangle(e.array)}->len;")
            return t
        found = self.list_of(e.array, "len()")
        if not found:
            return "0"
        grp = self.col_free(e.array)
        if grp is not None:                                   # tier T1c: under the list of tuples' one lock
            t = self.tmp("int64_t")
            with self.col_hold(grp):
                self.emit(f"{t} = {found[0]}->len;")
            return t
        if self.kind(e.array) in self.g.grown and self.shared_raw_list(e.array):
            t = self.tmp("int64_t")                           # tier T1b: the length of a shared list, read under its lock
            self.g.shared_ops.add((self.kind(e.array), "len"))
            self.emit(f"{t} = tpa_s_{self.kind(e.array)}_len({found[0]});")
            return t
        if self.kind(e.array) in self.g.grown:
            # tier S2a: a length that can change is read here, in evaluation order (`print(len(a), a.pop())` prints
            # the length before the pop), as an element read is
            t = self.tmp("int64_t")
            self.emit(f"{t} = {found[0]}->len;")
            return t
        return f"({found[0]}->len)"

    def ev_Index(self, e: ir.Index) -> str:
        """`a[i]`: the element is read into a temporary at this point, in order, so that a call evaluated
        later in the same statement (which may store into the list) cannot change what was read."""
        found = self.list_of(e.array, "indexing")
        idx = self.ev(e.index)
        if found is None:
            return "0"
        arr, t = found
        if self.loop_next is not None and self.loop_next[0] == e.array and isinstance(e.index, ir.Local) \
                and e.index.name == self.loop_next[1]:        # tier T1c: a `for` step over a shared list
            out = self.tslot() if self.kind(e.array) == "int" else self.tmp(LIST[t][1])
            self.loop_step(e.array, e.index.name, out)
            return out
        grp = self.col_free(e.array)
        if grp is not None:                                   # tier T1c: under the list of tuples' one lock
            with self.col_hold(grp):
                return self.index_plain(e, arr, t, idx)
        shared = self.shared_raw_list(e.array)
        if shared:                                            # tier T1b: bounds and read under the list's lock
            at = idx
            if self.rep(e.index) == TAGGED:
                at = self.tmp("int64_t")
                self.emit(f"if (tpa_int_to_index({idx}, &{at})) {self.fail()}")
            out = self.tslot() if shared == "int" else self.tmp(LIST[t][1])
            self.g.shared_ops.add((shared, "get"))
            self.emit(f"if (tpa_s_{shared}_get({arr}, {at}, &{out})) {self.fail()}")
            return out
        return self.index_plain(e, arr, t, idx)

    def index_plain(self, e: ir.Index, arr: str, t: Type, idx: str) -> str:
        """The element read of `ev_Index` with no lock of its own, into a temporary or a slot."""
        if self.kind(e.array) == "int":
            return self.index_big(e, arr, idx)
        elem = LIST[t][1]
        out = self.tmp(elem)
        if self.rep(e.index) == TAGGED:
            # an index that fits is used with the usual check; one that does not raises the reference's IndexError
            slot = self.tmp("int64_t")
            self.emit(f"if (tpa_slot_int({arr}->len, {idx}, 0, &{slot})) {self.fail()}")
            self.emit(f"{out} = {arr}->d[{slot}];")
        elif e.proven and self.trusted(e):
            self.emit(f"{out} = {arr}->d[{idx}];")
        else:
            slot = self.tmp("int64_t")
            self.emit(f"if (tpa_slot({arr}->len, {idx}, 0, &{slot})) {self.fail()}")
            self.emit(f"{out} = {arr}->d[{slot}];")
        return out

    def index_big(self, e: ir.Index, arr: str, idx: str) -> str:
        """`a[i]` of a big-capable list: the element is a new reference, held by a TAGGED slot. The read goes through
        `tpa_int_list_load` (tp_aot_int.h), which takes the list's lock in a library build (agent proposal, not
        owner-confirmed; design note section 7)."""
        out = self.tslot()
        if self.rep(e.index) == TAGGED:
            slot = self.tmp("int64_t")
            self.emit(f"if (tpa_slot_int({arr}->len, {idx}, 0, &{slot})) {self.fail()}")
            self.emit(f"tpa_int_list_load({arr}, {slot}, &{out});")
        elif e.proven and self.trusted(e):
            self.emit(f"tpa_int_list_load({arr}, {idx}, &{out});")
        else:
            slot = self.tmp("int64_t")
            self.emit(f"if (tpa_slot({arr}->len, {idx}, 0, &{slot})) {self.fail()}")
            self.emit(f"tpa_int_list_load({arr}, {slot}, &{out});")
        return out

    def ev_NewArray(self, e: ir.NewArray) -> str:
        if e.type not in LIST:
            return self.bad("aot/type", "list", f"a list of {e.type.value} is outside the AOT mode")
        kind = self.bind_kind
        if kind is None:
            return self.bad("aot/type", "list", "a list is created where no list name receives it")
        t = self.list_tmp(kind)
        if e.iota and e.start is not None and e.step is not None:
            n = self.length_value(e.length, "tpa_int_to_range_len")
            if kind == "int":
                lo, st = self.tagged(e.start), self.tagged(e.step)
            else:
                lo, st = self.ev(e.start), self.ev(e.step)
            self.emit(f"if ({lfn(kind, 'range_list')}({lo}, {n}, {st}, &{t})) {self.fail()}")
        elif e.iota:
            n = self.length_value(e.length, "tpa_int_to_range_len")
            self.emit(f"if ({lfn(kind, 'iota')}({n}, &{t})) {self.fail()}")
        else:
            assert e.fill is not None
            if kind == "int":
                fill = self.tagged(e.fill)               # `[v] * n` evaluates v, then n
            else:
                fill = self.ev(e.fill)
                if e.type is Type.I64_ARRAY and e.fill.type is Type.I64 and self.rep(e.fill) == TAGGED:
                    self.bad("aot/type", "list", "a TAGGED value fills a raw list (the list classification did not "
                             "converge)")
            n = self.length_value(e.length, "tpa_int_to_count")
            self.emit(f"if ({lfn(kind, 'fill')}({n}, {fill}, &{t})) {self.fail()}")
        return t

    def length_value(self, e: ir.Expr, convert: str) -> str:
        """The int64 length of a new list: a RAW value as it is; a TAGGED one that fits is used, and one that does
        not raises what the reference raises (`convert`, tp_aot_int.h)."""
        n = self.ev(e)
        if self.rep(e) == RAW:
            return n
        t = self.tmp("int64_t")
        self.emit(f"if ({convert}({n}, &{t})) {self.fail()}")
        return t

    def ev_CopyArray(self, e: ir.CopyArray) -> str:
        found = self.list_of(e.src, "a `[:]` copy")
        if found is None:
            return "NULL"
        arr, t = found
        src, dst = self.kind(e.src), self.bind_kind
        if dst is None:
            return self.bad("aot/type", "list", "a copy is made where no list name receives it")
        if src == dst:
            fn = lfn(dst, "copy")
        elif (src, dst) == ("i64", "int"):
            fn = "tpa_int_list_from_i64"                    # a raw list copied into a big-capable one: each element converted
        else:
            return self.bad("aot/type", e.src, f"a list of kind {src} is copied into one of kind {dst} (the list "
                            "classification did not converge)")
        out = self.list_tmp(dst)
        with self.lguard(e.src):                    # tier T1c
            self.emit(f"if ({fn}({arr}, &{out})) {self.fail()}")
        return out

    def ev_ListDisplay(self, e: ir.ListDisplay) -> str:
        if e.type not in LIST:
            return self.bad("aot/type", "list", f"a list of {e.type.value} is outside the AOT mode")
        kind = self.bind_kind
        if kind is None:
            return self.bad("aot/type", "list", "a list is created where no list name receives it")
        if kind == "int":
            vals = [self.tagged(v) for v in e.elements]      # every element is evaluated before the list exists
        else:
            vals = [self.ev(v) for v in e.elements]
            if e.type is Type.I64_ARRAY and any(v.type is Type.I64 and self.rep(v) == TAGGED for v in e.elements):
                self.bad("aot/type", "list", "a TAGGED value is displayed in a raw list (the list classification did "
                         "not converge)")
        t = self.list_tmp(kind)
        self.emit(f"if ({lfn(kind, 'alloc')}({len(vals)}, &{t})) {self.fail()}")
        for i, v in enumerate(vals):
            self.emit(f"tpa_int_list_init({t}, {i}, {v});" if kind == "int" else f"{t}->d[{i}] = {v};")
        return t

    def call_args(self, callee: ir.Function, e: ir.Call, narrow: bool = False) -> list[str] | None:
        """The C arguments of the call `e` of `callee`. `narrow`: `callee` is a narrow version entered without a test
        (the re-proof proves every int argument inside the narrow bound), so a TAGGED argument is a small int and is
        passed as its value."""
        if len(callee.params) != len(e.args):
            self.bad("aot/type", e.function, f"the arguments of `{e.function}` do not match its parameters")
            return None
        out: list[str] = []
        ok = True
        moves: list[tuple[int, str]] = []
        for p, a in zip(callee.params, e.args):
            if not self.no_region(a, f"the call of {e.function}"):
                ok = False
            if self.g.del_owned_param(callee, p):
                # PR-D1a: the callee owns the parameter; the reference moves in, after every argument is evaluated
                moves.append((len(out), self.own_obj(a)))
                out.append("NULL")
                continue
            if isinstance(p, ir.ArrayParam):
                if not (isinstance(a, ir.Local) and a.type is p.type and a.name in self.types):
                    ok = False
                    self.bad("aot/type", e.function, f"the argument for list parameter `{p.name}` of `{e.function}` "
                             "is not a list of its type")
                elif self.kind(a.name) != self.g.array_kind(callee.name, p.name, p.type):
                    ok = False
                    self.bad("aot/type", e.function, f"the list `{a.name}` and the parameter `{p.name}` of "
                             f"`{e.function}` are lists of different kinds (the list classification did not merge them)")
                else:
                    out.append(f"v_{mangle(a.name)}")
            elif not isinstance(p, ir.Param) or (p.type is not a.type
                                                  and not (p.type is Type.STR_OPT and a.type is Type.STR)):
                ok = False
                self.ev(a)
                self.bad("aot/type", e.function, f"the arguments of `{e.function}` do not match its parameter types")
            elif self.g.tagged_param(callee, p):
                out.append(self.tagged(a))                 # a RAW value is converted; the callee borrows the argument
            elif narrow and a.type is Type.I64 and self.rep(a) == TAGGED:
                out.append(f"tpa_int_small_value({self.ev(a)})")
            else:
                out.append(self.ev(a))
                if a.type is Type.I64 and self.rep(a) == TAGGED:
                    ok = False
                    self.bad("aot/type", e.function, f"a TAGGED int is passed for the RAW parameter `{p.name}` of "
                             f"`{e.function}` (the representation did not converge)")
        for i, slot in moves:
            out[i] = self.take(slot)
        return out if ok else None

    def ev_Call(self, e: ir.Call) -> str:
        callee = self.g.fns.get(e.function)
        if callee is None or e.redo:
            return self.bad("aot/call", e.function, f"the call of `{e.function}` has no AOT form")
        version = self.narrow_version(callee)
        if version is not None:
            return self.narrow_call(callee, version, e)
        args = self.call_args(callee, e)
        if args is None:
            return "0"
        name = f"tpf_{mangle(e.function)}"
        if callee.returns is Type.NONE:
            self.emit(f"if ({name}({', '.join(args)})) {self.fail()}")
            return "0"
        if callee.returns in LIST:
            t = self.list_tmp(self.g.ret_kind(callee))
            self.emit(f"if ({name}({', '.join(args + ['&' + t])})) {self.fail()}")
            return t                                       # a new reference: the receiver owns it
        if callee.returns in (Type.STR, Type.STR_OPT, Type.BYTES):
            t = self.pslot()
            self.emit(f"if ({name}({', '.join(args + ['&' + t])})) {self.fail()}")
            return t                                       # the slot owns the new reference
        if callee.returns in STR_LISTS:
            t = self.lslot()
            self.emit(f"if ({name}({', '.join(args + ['&' + t])})) {self.fail()}")
            return t
        if callee.returns is Type.OBJ_LIST:
            t = self.olslot()
            self.emit(f"if ({name}({', '.join(args + ['&' + t])})) {self.fail()}")
            if callee.return_cls in self.g.del_set:
                self.dslots.append(("[]" + callee.return_cls, t))       # PR-D1c: released with its statement, or moved
            return t
        if callee.returns is Type.DICT:
            t = self.dslot()
            self.emit(f"if ({name}({', '.join(args + ['&' + t])})) {self.fail()}")
            return t
        if callee.returns in (Type.DICT_LIST, *ir.LIST_LISTS):
            t = self.olslot()
            self.emit(f"if ({name}({', '.join(args + ['&' + t])})) {self.fail()}")
            return t
        if callee.returns is Type.OBJ and callee.return_cls is not None:
            mc = mangle(callee.return_cls)
            t = self.oslot(callee.return_cls)
            self.emit(f"tpa_cls_{mc}_release({t}); {t} = NULL;")
            self.emit(f"if ({name}({', '.join(args + ['&' + t])})) {self.fail()}")
            return t
        if callee.returns in CTYPE:
            if callee.returns is Type.I64 and self.g.reps.returns(callee.name) == TAGGED:
                t = self.tslot()                           # the callee writes a new reference; the slot owns it
                self.emit(f"tpa_int_clear(&{t});")
            else:
                t = self.tmp(CTYPE[callee.returns])
            self.emit(f"if ({name}({', '.join(args + ['&' + t])})) {self.fail()}")
            return t
        return self.bad("aot/call", e.function, f"`{e.function}` returns a tuple, which only `a, b = {e.function}(...)` "
                        "can use")

    def narrow_version(self, callee: ir.Function) -> ir.Function | None:
        """The narrow version of `callee` (aot/narrow.py) a call can enter: its list parameters are of the kinds the
        callee's are, and it owns the parameters the callee owns."""
        version = self.g.fns.get(self.g.versions.get(callee.name, ""))
        if version is None or len(version.params) != len(callee.params):
            return None
        for p, q in zip(callee.params, version.params):
            if isinstance(p, ir.ArrayParam) and self.g.array_kind(callee.name, p.name, p.type) \
                    != self.g.array_kind(version.name, q.name, q.type):
                return None
            if self.g.del_owned_param(callee, p) != self.g.del_owned_param(version, q):
                return None
        return version

    def narrow_call(self, callee: ir.Function, version: ir.Function, e: ir.Call) -> str:
        """A call of a function that has a narrow version. Proved inside the bound: the narrow version's call. Else
        the int arguments are tested: all inside, the narrow version with their values; otherwise the function as it
        was. The result has the representation the caller expects, the function's own."""
        wide_tagged = callee.returns is Type.I64 and self.g.reps.returns(callee.name) == TAGGED
        narrow_tagged = version.returns is Type.I64 and self.g.reps.returns(version.name) == TAGGED
        t = "0"
        outs: list[tuple[bool, str]] = []
        if callee.returns is not Type.NONE:
            if wide_tagged:
                t = self.tslot()
                self.emit(f"tpa_int_clear(&{t});")
            else:
                t = self.tmp(CTYPE[callee.returns])
            outs = [(wide_tagged, t)]
        self.narrow_enter(callee, version, e, outs, [narrow_tagged])
        return t

    def narrow_enter(self, callee: ir.Function, version: ir.Function, e: ir.Call, outs: list[tuple[bool, str]],
                     thin_tagged: list[bool]) -> bool:
        """The call itself. `outs`: where the function writes each result and whether that result is TAGGED (the slots
        are emptied by the caller); `thin_tagged`: whether the narrow version's result is. A result the narrow version
        returns as an int64 where the function returns a TAGGED one is converted."""
        proved = self.g.reps.proofs.get(id(e), False)
        args = self.call_args(version if proved else callee, e, narrow=proved)
        if args is None:
            return False
        ints = [i for i, p in enumerate(callee.params) if isinstance(p, ir.Param) and p.type is Type.I64]
        if proved:
            tests, values = [], args
        else:
            values = list(args)
            tests = []
            for i in ints:
                if self.g.tagged_param(callee, callee.params[i]):
                    tests.append(f"tpa_int_is_narrow({args[i]})")
                    values[i] = f"tpa_int_small_value({args[i]})"
                else:
                    tests.append(f"tpa_i64_is_narrow({args[i]})")
        wide, thin = f"tpf_{mangle(callee.name)}", f"tpf_{mangle(version.name)}"
        out = ["&" + t for _, t in outs]
        thin_out = list(out)
        after = ""
        for i, ((is_tagged, t), thin_is) in enumerate(zip(outs, thin_tagged)):
            if is_tagged and not thin_is:
                v = self.tmp("int64_t")
                thin_out[i] = "&" + v
                after += f" if (tpa_int_from_i64({v}, &{t})) {self.fail()}"
        enter = f"if ({thin}({', '.join(values + thin_out)})) {self.fail()}{after}"
        if proved:
            self.emit(enter)
        else:
            self.emit(f"if ({' && '.join(tests)}) {{ {enter} }} "
                      f"else {{ if ({wide}({', '.join(args + out)})) {self.fail()} }}")
        return True

    def ev_ArgvInt(self, e: ir.ArgvInt) -> str:
        """`int(sys.argv[i])`: the value is any int CPython parses, so it is TAGGED. Strict mode: not proved to stay
        inside 64 bits, a finding as before."""
        if self.g.strict:
            self.ev(e.index)
            text = None
            if self.cur is not None and 0 <= self.cur < len(self.orig):
                calls = [n for root in _roots(self.orig[self.cur]) for n in ast.walk(root)
                         if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "int"]
                if len(calls) == 1:
                    text = ast.get_source_segment(self.g.program.source, calls[0])
            what = f"`{text}`" if text else f"the `int(sys.argv[...])` at line {self.line()}"
            return self.bad("aot/int-unproven", "int", f"the int operation {what} is not proved to stay inside 64 "
                            "bits; big integers arrive in a later step")
        self.g.argv_int = True
        idx = self.raw_index(e.index)                      # sys.argv[i]: i a TAGGED int that does not fit is an IndexError
        t = self.tslot()
        self.emit(f"tpa_int_clear(&{t});")
        self.emit(f"if (tpa_argv_int({idx}, &{t})) {self.fail()}")
        return t

    def ev_ArgvLen(self, e: ir.ArgvLen) -> str:
        return "((int64_t)tpa_argc)"

    def ev_FloatToInt(self, e: ir.FloatToInt) -> str:
        return self.fallible_int(f"tpa_int_from_f64({self.ev(e.operand)}, @)")

    def ev_BoolToInt(self, e: ir.BoolToInt) -> str:
        return f"((int64_t)({self.ev(e.operand)}))"

    def ev_StrToInt(self, e: ir.StrToInt) -> str:
        lit, n = _c_string(e.text)
        return self.fallible_int(f"tpa_int_parse_literal({lit}, {n}U, @)")

    def ev_ExternCall(self, e: ir.ExternCall) -> str:
        """The C call (aotextern.py). An int argument that is a big integer now is CPython's `OverflowError` of `extern`."""
        args: list[str] = []
        shown = link.shown(e.function.removeprefix(aotextern.INNER), qualified=False)
        for i, a in enumerate(e.args):
            v = self.ev(a)
            if a.type not in _EXTERN_SCALAR:
                if a.type in (Type.STR, Type.BYTES):
                    b = self.pstr(f"tpa_str_encode({v}, @)") if a.type is Type.STR else v
                    args += [f"(const char *)TPA_STR_DATA({b})", f"({b})->len"]
                elif self.kind(a.name) == "int" or self.g.threaded:                         # type: ignore[attr-defined]
                    # a copy; with threads of any list, for another one could move the elements while the library reads
                    before, after = (_c_string(m)[0] for m in element_message(shown, a.name))   # type: ignore[attr-defined]
                    with self.lguard(a.name):                                               # type: ignore[attr-defined]
                        b = self.pstr(f"tpa_extern_ints({v}, {before}, {after}, @)" if self.kind(a.name) == "int"   # type: ignore[attr-defined]
                                      else f"tpa_extern_copy(({v})->d, ({v})->len, @)")
                    args += [f"(const {_EXTERN_MEMORY[a.type]} *)(const void *)TPA_STR_DATA({b})", f"({b})->len"]
                else:
                    args += [f"(const {_EXTERN_MEMORY[a.type]} *)tpa_extern_place(({v})->d)", f"({v})->len"]
                continue
            if a.type is Type.I64 and self.rep(a) == TAGGED:
                n = self.tmp("int64_t")
                message = _c_string(overflow_message(shown, a.name))[0]   # type: ignore[attr-defined]
                self.emit(f"if (tpa_int_to_i64({v}, &{n}) != 0) {{ tpa_raise(TPA_OverflowError, {message}); {self.fail()} }}")
                v = n
            args.append(f"(void *)(intptr_t)({v})" if e.kinds[i:i + 1] == "h" else f"(uint8_t)({v})" if a.type is Type.BOOL else v)
        with self.extern_turn(e.lock):
            return self.extern_run(e, args, shown)

    @contextlib.contextmanager
    def extern_turn(self, library: str):
        """The block runs while no other thread calls `library`. The lock is an RLock: an exception that the error of the
        library replaces may hold the last reference to a handle, whose release is a call too."""
        if not library or not self.g.threaded:
            yield
            return
        lock = self.g.extern_locks.setdefault(library, f"tpnl_{len(self.g.extern_locks)}")
        self.emit(f"tpa_lock_acquire({lock}, 1);")
        self.held.append(f"tpa_lock_release({lock});")
        try:
            yield
        finally:
            self.held.pop()
            self.emit(f"tpa_lock_release({lock});")

    def extern_run(self, e: ir.ExternCall, args: list[str], shown: str) -> str:
        """The call with its C arguments; the value is a name that holds the result."""
        gives = e.kinds[-1:]
        if e.free is not None:
            return self.extern_memory(e, args, _c_string(result_message(shown))[0])
        t = self.tmp(CTYPE[e.type])
        if gives == "v":
            if e.last_error is not None:
                self.extern_try(e, args)
            else:
                self.emit(f"tpn_{e.symbol}({', '.join(args)});")
            self.emit(f"{t} = 0;")
            return t
        if gives == "h":
            p = self.tmp("void *", "NULL")
            if e.last_error is not None:
                self.extern_try(e, [*args, f"&{p}"])
            else:
                self.emit(f"{p} = tpn_{e.symbol}({', '.join(args)});")
            self.emit(f"if ({p} == NULL) {{ tpa_raise(TPA_RuntimeError, {_c_string(result_message(shown))[0]}); {self.fail()} }}")
            self.emit(f"{t} = (int64_t)(intptr_t){p};")
            return t
        if e.last_error is not None:
            got = self.tmp(_EXTERN_SCALAR[e.type], "0")
            self.extern_try(e, [*args, f"&{got}"])
            self.emit(f"{t} = {got} != 0;" if e.type is Type.BOOL else f"{t} = {got};")
            return t
        call = f"tpn_{e.symbol}({', '.join(args)})"
        self.emit(f"{t} = {call} != 0;" if e.type is Type.BOOL else f"{t} = {call};")
        return t

    def extern_try(self, e: ir.ExternCall, args: list[str]) -> None:
        """The call of a function that may fail; its error is raised before anything reads what it gave."""
        self.g.uses_str = True                      # (the helper is in tp_aot_str.h)
        silent = _c_string(silent_message(link.shown(e.function.removeprefix(aotextern.INNER), qualified=False)))[0]
        which, message, known = self.tmp("const char *"), self.tmp("const char *"), self.tmp("int")
        self.emit(f"if (tpn_{e.symbol}({', '.join(args)}) != 0) {{")
        self.emit(f"{which} = {message} = NULL;")
        self.emit(f"if (tpn_{e.last_error}(&{which}, &{message}) != 0) {{ {which} = NULL; }}")
        self.emit(f"{known} = {which} == NULL ? 0")
        for name in e.raises:
            self.emit(f'    : strcmp({which}, "{name}") == 0 ? TPA_{name}')
        self.emit("    : 0;")
        self.emit(f"tpa_extern_raise({known}, {which}, {message}, {silent});")
        self.emit(self.fail())
        self.emit("}")

    def extern_memory(self, e: ir.ExternCall, args: list[str], who: str) -> str:
        """The call of a function whose result is memory of the library: it is copied and given back, then an error of the
        copy is raised."""
        self.g.uses_str = True                      # (the helpers are in tp_aot_str.h)
        c = _EXTERN_MEMORY[e.type]
        p, n, bad = self.tmp(f"{c} *", "NULL"), self.tmp("int64_t"), self.tmp("int")
        kind = None if e.type in (Type.STR, Type.BYTES) else self.bind_kind
        if kind is None and e.type in LIST:
            return self.bad("aot/type", "list", "a list is made where no list name receives it")
        t = self.pslot() if kind is None else self.list_tmp(kind)
        self.emit(f"{n} = 0;")
        args = [*args, "&" + p, "&" + n]
        if e.last_error is not None:
            self.extern_try(e, args)
        else:
            self.emit(f"tpn_{e.symbol}({', '.join(args)});")
        if kind is None:
            self.emit(f"{bad} = tpa_extern_bytes({p}, {n}, {int(e.type is Type.STR)}, {who}, &{t});")
        else:
            self.emit(f"{bad} = tpa_extern_check({p}, {n}, {who}) || {lfn(kind, 'alloc')}({n}, &{t});")
            i = self.tmp("int64_t")
            if kind == "int":
                self.emit(f"for ({i} = 0; !{bad} && {i} < {n}; {i}++) {{ {bad} = tpa_int_from_i64({p}[{i}], &{t}->d[{i}]); }}")
                self.emit(f"if ({bad}) {{ tpa_int_list_release({t}); {t} = NULL; }}")
            else:
                self.emit(f"for ({i} = 0; !{bad} && {i} < {n}; {i}++) {{ {t}->d[{i}] = {p}[{i}]; }}")
        self.emit(f"if ({p} != NULL) {{ tpn_{e.free}({p}); }}")
        self.emit(f"if ({bad}) {self.fail()}")
        return t

    def ev_TimeCall(self, e: ir.TimeCall) -> str:
        return f"tpa_time_{e.func.value}()"

    def st_TimeSleep(self, s: ir.TimeSleep) -> None:
        v = self.ev(s.seconds)
        self.emit(f"if (tpa_time_sleep({v}) != 0) {{ {self.fail()} }}")

    def st_Raise(self, s: ir.Raise) -> None:
        if s.obj is not None:               # tier S3d: `raise E(...)` of a user exception class
            decl = self.g.cls_analysis.classes.get(s.kind)
            obj = self.ev(s.obj)
            self.emit(f"tpa_raise_obj({decl.exc_id if decl is not None else 0}, {obj});")
            self.emit(self.fail())
            return
        if s.value is not None:             # tier S3a: `raise C(arg)`: the text is str(arg), repr(arg) for a KeyError
            text = self.str_of(s.value, s.repr_value)
            self.emit(f"tpa_raise_str(TPA_{s.kind}, {text});")
            if s.raw:
                self.emit("tpa_exc.argk = 3;")
            self.emit(self.fail())
            return
        msg = s.message.replace("\\", "\\\\").replace('"', '\\"')
        self.emit(f'tpa_raise(TPA_{s.kind}, "{msg}");')
        self.emit(self.fail())

    def st_Try(self, s: ir.Try) -> None:
        if s.final:
            self.try_final(s)
        else:
            self.try_plain(s)

    # -- tier S3c: `finally`

    def out_discard(self) -> list[str]:
        """The lines that give up the return value already stored in `*out` (a `return` in a `try` body stores it before the
        `finally` block runs; a `return` or an exception of that block replaces it). Empty for a scalar."""
        f = self.f
        r = f.returns
        if r is Type.OBJ and f.return_cls is not None:
            return [f"if (*out != NULL) {{ tpa_cls_{mangle(f.return_cls)}_release(*out); *out = NULL; }}"]
        if r in LIST:
            return [f"if (*out != NULL) {{ {lfn(self.g.ret_kind(f), 'release')}(*out); *out = NULL; }}"]
        if r is Type.OBJ_LIST or r in (Type.DICT_LIST, *ir.LIST_LISTS):
            return ["if (*out != NULL) { tpa_obj_list_release(*out); *out = NULL; }"]
        if r is Type.DICT:
            return ["if (*out != NULL) { tpa_dict_release(*out); *out = NULL; }"]
        if r in STR_LISTS:
            return ["if (*out != NULL) { tpa_str_list_release(*out); *out = NULL; }"]
        if r in (Type.STR, Type.STR_OPT, Type.BYTES):
            return ["if (*out != NULL) { tpa_str_release(*out); *out = NULL; }"]
        if r is Type.I64 and self.g.reps.returns(f.name) == TAGGED:
            return ["tpa_int_release(*out); *out = TPA_INT_ZERO;"]
        return []

    def emit_discard(self, fins: list[_Fin]) -> None:
        """A jump out of the `finally` block of each of `fins` while it holds a pending `return` drops that return."""
        lines = self.out_discard()
        for fin in fins:
            if "return" in fin.needs and lines:
                self.emit(f"if ({fin.pend} == {PEND_RET}) {{")
                for ln in lines:
                    self.emit("    " + ln)
                self.emit("}")

    def crossed(self, kind: str) -> list[_Fin]:
        """The `finally` blocks being emitted that a `kind` jump leaves (`break` and `continue` stop at their loop)."""
        out: list[_Fin] = []
        for what, fin in reversed(self.scopes):
            if what == "loop" and kind != "return":
                break
            if what == "fin":
                break
            if what == "finbody":
                out.append(fin)                              # type: ignore[arg-type]
        return out

    def jump(self, kind: str) -> None:
        """`return`, `break` or `continue`: the plain jump, unless a `try ... finally` lies between here and its target,
        which sets its pending action and runs its `finally` block first (that block then repeats the jump)."""
        for idx in range(len(self.scopes) - 1, -1, -1):
            what, fin = self.scopes[idx]
            if what == "loop" and kind != "return":
                self.emit_leave(self.scope_hdepth[idx])        # PR-D1b: the handlers of the loop body this jump leaves
                break
            if what == "fin":
                assert fin is not None
                self.emit_leave(self.scope_hdepth[idx])
                fin.needs.add(kind)
                code = {"return": PEND_RET, "break": PEND_BREAK, "continue": PEND_CONTINUE}[kind]
                self.emit(f"{fin.pend} = {code};")
                self.emit(f"goto {fin.fin};")
                return
        else:
            self.emit_leave(0)
        if kind == "return":
            self.cleanup_used = True
            self.emit("rc = 0;")
            self.emit("goto tp_cleanup;")
        else:
            self.emit(f"{kind};")

    def emit_leave(self, depth: int) -> None:
        """PR-D1b: a `return`, `break` or `continue` that leaves handlers ends the exceptions they were handling."""
        if self.g.del_set and len(self.hscopes) > depth:
            self.emit(self.leave_scopes(depth).rstrip())

    def in_fin_scope(self) -> bool:
        return any(what in ("fin", "finbody") for what, _ in self.scopes)

    def try_final(self, s: ir.Try) -> None:
        """Tier S3c (design 4.3.3 "S3c as built"): `try / except / else / finally`. The `finally` block is emitted once. Every
        way out of the covered part (body, handlers, `else`) sets the statement's `pend` local and goes to it: 0 the end,
        1 an exception (moved into four locals, as a handler that binds does, so the block's own handlers may use the
        record), 2 a `return` (the value is already in `*out`), 3 `break`, 4 `continue`. After the block `pend` says what
        to do: an exception is raised again, a return, break or continue goes on (to an enclosing `finally`, or out). A
        `return`, `break`, `continue` or an exception of the block itself replaces the pending action."""
        self.g.uses_str = True
        n = self.tries
        self.tries += 1
        t = self.tmp("tpa_str *", "NULL")
        rt = self.tmp("tpa_str *", "NULL")
        self.pystr_slots += [t, rt]
        fin = _Fin(n, self.tmp("int", "0"), t, rt, self.tmp("int64_t"), self.tmp("int64_t"))
        if self.g.del_set:
            fin.kp = self.tmp("tpa_keep *", "NULL")
            fin.saved = self.tmp("tpa_keep *", "NULL")
        if self.g.user_exc:             # tier S3d: the object goes with the class and text (no user class: the C is as it was)
            fin.obj = self.tmp("void *", "NULL")
            self.excobj_slots.append(fin.obj)
        self.emit(f"{fin.pend} = 0;")
        self.push_scope("fin", fin)
        self.push_catch(fin.catch)
        if s.handlers:
            self.try_plain(ir.Try(s.body, s.handlers, s.orelse))
        else:
            self.stmts(s.body)
        self.pop_catch()
        self.pop_scope()
        self.emit(f"goto {fin.fin};")
        if fin.catch in self.catch_used:
            self.emit(f"{fin.catch}:;")
            self.emit(f"{fin.pend} = {PEND_EXC};")
            if fin.kp:
                self.emit(f"{fin.kp} = tpa_keep_take();")           # PR-D1b: the exception, and its frames, pass the block
            self.emit(f"if (tpa_exc_bind(&{fin.text}, &{fin.cls}, &{fin.argk}, &{fin.rtext})) {self.fail()}")
            if fin.obj:
                self.emit(f"tpa_exc_obj_release({fin.obj}); {fin.obj} = tpa_exc_take_obj();")
        self.emit(f"{fin.fin}:;")
        if fin.kp:
            self.emit(f"{fin.saved} = tpa_handled; if ({fin.pend} == {PEND_EXC}) {{ tpa_handled = {fin.kp}; }}")
            self.hscopes.append((fin.kp, fin.saved))
        discard = bool(self.out_discard()) and "return" in fin.needs
        self.push_scope("finbody", fin)
        if discard:
            self.push_catch(fin.discard)
        self.stmts(s.final)
        if discard:
            self.pop_catch()
        self.pop_scope()
        if fin.kp:
            self.hscopes.pop()
            self.emit(f"tpa_handled = {fin.saved};")
        if discard and fin.discard in self.catch_used:
            self.emit(f"goto {fin.done};")
            self.emit(f"{fin.discard}:;")
            self.emit_discard([fin])
            self.emit(self.fail())
            self.emit(f"{fin.done}:;")
        if fin.catch in self.catch_used:
            self.emit(f"if ({fin.pend} == {PEND_EXC}) {{")
            self.depth += 1
            self.emit(f"tpa_exc_reraise({fin.cls}, {fin.argk}, {fin.text}, {fin.rtext});")
            if fin.obj:
                self.emit(f"tpa_exc_set_obj({fin.obj}); tpa_exc_obj_release({fin.obj}); {fin.obj} = NULL;")
            if fin.kp:
                self.emit(f"tpa_keep_put({fin.kp}); {fin.kp} = NULL;")
            self.emit(self.fail())
            self.depth -= 1
            self.emit("}")
        for kind, code in (("return", PEND_RET), ("break", PEND_BREAK), ("continue", PEND_CONTINUE)):
            if kind in fin.needs:
                self.emit(f"if ({fin.pend} == {code}) {{")
                self.depth += 1
                self.jump(kind)
                self.depth -= 1
                self.emit("}")

    def try_plain(self, s: ir.Try) -> None:
        """Tier S3b (design 4.3.3): a failure in the body is `goto tp_catchN`; the handlers test the class range in order and
        the first that matches runs, a handler that matches none lets the failure go on (`self.fail()` of the enclosing
        construct). The `else` part and the handlers are outside the body's coverage. Every owned name and every
        temporary is released once, at `tp_cleanup`, so a jump out of the middle of the body leaks nothing."""
        n = self.tries
        self.tries += 1
        catch, end = f"tp_catch{n}", f"tp_end{n}"
        self.push_catch(catch)
        self.stmts(s.body)
        self.pop_catch()
        self.stmts(s.orelse)
        if catch not in self.catch_used:        # nothing in the body can fail: no handler can run
            return
        self.emit(f"goto {end};")
        self.emit(f"{catch}:;")
        for i, h in enumerate(s.handlers):
            test = " || ".join(f"TPA_EXC_IN({c}, {size})" for c, size in h.ranges)
            self.emit(f"{'if' if i == 0 else '} else if'} ({test}) {{")
            self.depth += 1
            if self.g.del_set:
                self.handler_enter()                 # PR-D1b: the exception, and the frames it kept, live until the handler ends
            if not (h.body and isinstance(h.body[0], ir.ExcBind)):
                self.emit("tpa_exc_clear();")
            self.stmts(h.body)
            if self.g.del_set:
                self.handler_exit()
            self.depth -= 1
        self.emit("} else {")
        self.emit("    " + self.fail())
        self.emit("}")
        self.emit(f"{end}:;")

    def push_catch(self, label: str) -> None:
        self.catches.append(label)
        self.catch_hdepth.append(len(self.hscopes))

    def pop_catch(self) -> None:
        self.catches.pop()
        self.catch_hdepth.pop()

    def handler_enter(self) -> None:
        kp, saved = self.tmp("tpa_keep *", "NULL"), self.tmp("tpa_keep *", "NULL")
        self.emit(f"{kp} = tpa_keep_take();")
        if self.del_names():
            if self.fgv is None:
                self.fgv = self.tmp("tpa_fgroup *", "NULL")
            self.emit(f"if ({self.fgv} == NULL) {{ {self.fgv} = tpa_fgroup_new(); }}")
            self.emit(f"tpa_keep_add_group({kp}, {self.fgv});")       # this frame is in the exception's traceback too
        self.emit(f"{saved} = tpa_handled; tpa_handled = {kp};")
        self.hscopes.append((kp, saved))

    def handler_exit(self) -> None:
        kp, saved = self.hscopes.pop()
        self.emit(f"tpa_handled = {saved}; tpa_keep_free({kp}); {kp} = NULL;")

    def del_names(self) -> list[tuple[str, str]]:
        """The parameters and locals of this function that hold an instance of a class in DelSet: (name, class); a list of such
        instances (PR-D1c) is (name, `[]` + class)."""
        f = self.f
        if not self.g.del_set:
            return []
        names = [(p.name, ("[]" + p.cls) if p.type is Type.OBJ_LIST else p.cls) for p in f.params
                 if self.g.del_owned_param(f, p)]
        names += [(n, f.local_classes[n][0]) for n in f.locals if n in f.local_classes
                  and f.local_classes[n][0] in self.g.del_set and not self.is_virtual(n) and n not in self.stored_once]
        names += [(n, "[]" + f.list_classes[n]) for n in f.locals if f.locals[n] is Type.OBJ_LIST
                  and f.list_classes.get(n) in self.g.del_set and not self.hidden_list(n)]
        names += [(n, "{}" + c) for n in f.locals if (c := self.g.del_dict(f.dict_kinds.get(n))) is not None]
        return names

    def st_ExcBind(self, s: ir.ExcBind) -> None:
        self.g.uses_str = True
        t, k, a, rt = (f"v_{mangle(x)}" for x in (s.text, s.cls, s.argk, s.rtext))
        self.emit(f"if (tpa_exc_bind(&{t}, &{k}, &{a}, &{rt})) {self.fail()}")
        if s.repr is not None:
            r = self.pstr(f"tpa_exc_repr({k}, {a}, {t}, {rt}, @)")
            self.emit(f"tpa_str_set(&v_{mangle(s.repr)}, {r});")
        if s.name is not None:
            r = self.pstr(f"tpa_exc_type_name({k}, @)")
            self.emit(f"tpa_str_set(&v_{mangle(s.name)}, {r});")

    def ev_ExcObj(self, e: ir.ExcObj) -> str:
        mc = mangle(e.cls)
        t = self.oslot(e.cls)
        self.emit(f"tpa_cls_{mc}_release({t}); {t} = (tpa_cls_{mc} *)tpa_exc_take_obj();")
        return t

    def st_Reraise(self, s: ir.Reraise) -> None:
        self.g.uses_str = True
        self.emit(f"tpa_exc_reraise(v_{mangle(s.cls)}, v_{mangle(s.argk)}, v_{mangle(s.text)}, v_{mangle(s.rtext)});")
        if s.obj is not None:
            self.emit(f"tpa_exc_set_obj((void *)v_{mangle(s.obj)});")
        if self.hscopes:
            self.emit(f"tpa_keep_put({self.hscopes[-1][0]}); {self.hscopes[-1][0]} = NULL;")   # PR-D1b: the same exception again
        self.emit(self.fail())

    def st_SysExit(self, s: ir.SysExit) -> None:
        if self.g.unwind_exit:
            self.unwinding_exit(s)
            return
        if s.code is None:
            self.emit("tpa_exit_i64(0);")
        elif s.code.type is Type.STR:        # tier S3a: `sys.exit("message")`
            v = self.ev(s.code)
            self.emit(f"tpa_exit_str({v});")
        elif self.rep(s.code) == TAGGED:
            v = self.ev(s.code)
            self.emit(f"tpa_exit_int({v});")
        else:
            v = self.ev(s.code)
            self.emit(f"tpa_exit_i64({v});")

    def unwinding_exit(self, s: ir.SysExit) -> None:
        """Tier S3c: in a program with a `finally`, `sys.exit` is a SystemExit that unwinds through the `finally` blocks and
        the cleanup points. The record holds the exit status as decimal text (argk 5) or, for `sys.exit("message")`, the
        message (argk 6); the entry turns it into the status (`tpa_exit_pending`)."""
        self.g.uses_str = True
        if self.g.exit_text and s.code is None:
            # tier S3e: the record keeps CPython's `str` of the instance (`''`, `'None'`, `'True'`, the code's exact decimal);
            # the status is read from it when the program ends (`tpa_exit_status_of`)
            self.emit(f'tpa_raise(TPA_SystemExit, "{s.text or ""}");')
            self.emit("tpa_exc.argk = 5;")
        elif self.g.exit_text and s.code.type is not Type.STR:
            if s.text == "bool":
                v = self.ev(s.code.operand if isinstance(s.code, ir.BoolToInt) else s.code)
                self.emit(f'tpa_raise(TPA_SystemExit, ({v}) ? "True" : "False");')
                self.emit("tpa_exc.argk = 5;")
            elif self.rep(s.code) == TAGGED:
                t = self.pstr(f"tpa_str_from_int({self.ev(s.code)}, @)")
                self.emit(f"tpa_raise_str(TPA_SystemExit, {t});")
                self.emit("tpa_exc.argk = 5;")
            else:
                self.emit(f"tpa_raise_exit_i64({self.ev(s.code)});")
        elif s.code is None:
            self.emit('tpa_raise(TPA_SystemExit, "0");')
            self.emit("tpa_exc.argk = 5;")
        elif s.code.type is Type.STR:
            v = self.ev(s.code)
            self.emit(f"tpa_raise_str(TPA_SystemExit, {v});")
            self.emit("tpa_exc.argk = 6;")
        else:
            if self.rep(s.code) == TAGGED:
                v = f"tpa_exit_int_status({self.ev(s.code)})"
            else:
                v = f"(int)(uint32_t)(uint64_t)({self.ev(s.code)})"
            self.emit(f"tpa_raise_exit({v});")
        self.emit(self.fail())

    # -- statements

    def stmts(self, ss) -> None:
        if not self.g.del_set:
            for s in ss:
                self.stmt(s)
            return
        ss = list(ss)
        for i, s in enumerate(ss):
            self.stmt(s)
            if self.hidden_pending and (i + 1 >= len(ss) or ss[i + 1].stmt != s.stmt):
                for n in self.hidden_pending:      # PR-D1c: the source statement is over: a list the front end held in a hidden
                    self.emit(f"tpa_obj_list_release(v_{mangle(n)}); v_{mangle(n)} = NULL;")      # name goes where CPython pops it
                self.hidden_pending = []
            if self.carried and (i + 1 >= len(ss) or ss[i + 1].stmt != s.stmt):
                for t in self.carried:
                    if any(x[1] == t for x in self.dslots):
                        self.emit(f"{self.drel(next(c for c, n in self.dslots if n == t))}({t}); {t} = NULL;")
                self.dslots = [x for x in self.dslots if x[1] not in self.carried]
                self.carried = []

    def hidden_stores(self) -> set[str]:
        """#735: the hidden names whose one use is the value of `d[k] = C(...)`: CPython has the instance on its stack from before
        the dict and the key are evaluated to the store, so it is held by a temporary for those statements, and by no name."""
        if not self.g.del_set:
            return set()
        uses: dict[str, int] = {}
        stores: dict[str, int] = {}
        for st in self.f.body:
            for n in rep_mod.walk(st):
                if isinstance(n, ir.Local) and n.name.startswith("_tp"):
                    uses[n.name] = uses.get(n.name, 0) + 1
                elif isinstance(n, ir.DictStore) and isinstance(n.value, ir.Local):
                    stores[n.value.name] = stores.get(n.value.name, 0) + 1
        return {n for n, k in stores.items() if uses.get(n) == k and self.f.local_classes.get(n, (None,))[0] in self.g.del_set}

    def hidden_list(self, name: str) -> bool:
        """PR-D1c: a list of a class in DelSet that the front end holds in a hidden name (`_tpN`, a field read it needs twice):
        CPython holds it on the value stack until its statement is over, so the name is released there, not in slot order."""
        if not name.startswith("_tp") or self.dlist_name(name) is None:
            return False
        order = self.g.del_slots(self.f)
        return order is not None and name not in order

    def stmt(self, s: ir.Stmt) -> None:
        if s.stmt is not None:
            self.cur = s.stmt
        m = getattr(self, "st_" + type(s).__name__, None)
        if m is None:
            n = type(s).__name__
            self.bad("aot/ir-node", n, f"the IR statement {n} needs CPython objects and has no AOT form in the first step")
            return
        if self.tgroups:
            self.col_op_check(s)
        mark = len(self.dslots)
        omark = len(self.stmt_oslots)
        fails = self.fails
        top, cur = self.nest == 0, self.cur
        self.nest += 1
        outer_omark, self.stmt_omark = self.stmt_omark, omark
        try:
            if isinstance(s, _LOOPS):
                self.push_scope("loop", None)
                try:
                    m(s)
                finally:
                    self.pop_scope()
            else:
                m(s)
        finally:
            self.nest -= 1
            self.stmt_omark = outer_omark
        if len(self.stmt_oslots) > omark:
            if self.scalar_statement(s) and not self.found:
                # An instance a call or a constructor gave this statement, and nothing holds once the statement is over
                # (the statement binds a number, or nothing): CPython drops it here, so the memory goes back here and not
                # at the end of the function. A statement that binds or stores a reference keeps the slot as before.
                for cls, t in self.stmt_oslots[omark:]:
                    self.emit(f"tpa_cls_{mangle(cls)}_release({t}); {t} = NULL;")
            del self.stmt_oslots[omark:]
        if top and self.f.name == MAIN and self.g.del_set:
            self.top.append((s, cur, self.fails > fails))
        if len(self.dslots) > mark:
            if isinstance(s, (ir.If, ir.Try, *_LOOPS)):
                self.bad("aot/del-shape", "instance", "a temporary instance of a class with a finalizer is held by a "
                         "condition or loop header")
                del self.dslots[mark:]
            else:
                kept = [x for x in self.dslots[mark:] if x[1] in self.carried]
                self.dslots[mark:] = [x for x in self.dslots[mark:] if x[1] not in self.carried]
                self.flush_dslots(mark)                  # PR-D1a: an unused result is released right after its statement
                self.dslots += kept

    def scalar_statement(self, s: ir.Stmt) -> bool:
        """`s` is one simple statement whose value is a number, a bool or nothing: an assignment to such a name, or an
        expression statement of such a value. No name and no container can hold a reference this statement made."""
        scalar = (Type.I64, Type.F64, Type.BOOL)
        if isinstance(s, ir.Assign):
            return not s.unbind and self.types.get(s.target) in scalar and s.value.type in scalar
        if isinstance(s, ir.ExprStmt):
            return s.value.type in (*scalar, Type.NONE)
        return False

    def block(self, ss) -> None:
        self.depth += 1
        self.stmts(ss)
        self.depth -= 1

    def list_value(self, e: ir.Expr, want: Type) -> tuple[str, bool]:
        """(the C expression of the list `e`, whether it is a new reference the receiver owns): a list
        name is borrowed, a creation or a call gives an owned list."""
        if e.type is not want or want not in LIST:
            self.bad("aot/type", "list", f"a {getattr(e.type, 'value', '?')} is used where a {want.value} list is needed")
            return "NULL", True
        if isinstance(e, (ir.Local, ir.FieldGet)):
            return self.ev(e), False
        if isinstance(e, ir.ListRow):
            return self.ev(e), False                                # tier S2c: the row itself, borrowed
        return self.ev(e), True

    def ev_ListRow(self, e: ir.ListRow) -> str:
        """`m[i]` of a list[list[int]]: the row, borrowed from the list (the name it is bound to retains it)."""
        lst = f"v_{mangle(e.array)}"
        idx = self.index_c(e.index, "tpa_int_to_ssize") if self.rep(e.index) != TAGGED else None
        if idx is None:
            v, n = self.ev(e.index), self.tmp("int64_t")
            self.emit(f"if (tpa_slot_int(({lst})->len, {v}, 0, &{n})) {self.fail()}")
            idx = n
        # (read the slot, not tpa_obj_list_get: that gives a new reference, and the row is borrowed here)
        n = self.tmp("int64_t")
        ct = ROWS_C[self.types[e.array]][0]
        if self.loop_next is not None and self.loop_next[0] == e.array and isinstance(e.index, ir.Local) \
                and e.index.name == self.loop_next[1]:
            # tier T1c: a `for row in m` step over a shared list of lists: the length and the row (retained) under the
            # list's lock, so a list another thread shortens ends the loop as CPython's iterator does
            self.loop_next = None
            t = self.lslot() if ct == "tpa_str_list" else self.list_tmp("f64" if ct == "tpa_f64_list" else "int")
            if ct != "tpa_str_list":
                self.list_slots.append(("f64" if ct == "tpa_f64_list" else "int", t))
            p = self.tmp("void *", "NULL")
            self.g.uses_shared = True
            self.emit(f"tpa_lock_obj({lst}); {p} = {idx} >= 0 && {idx} < ({lst})->len ? ({lst})->d[{idx}] : NULL; "
                      f"if ({p} != NULL) {{ ({lst})->ret({p}); }} tpa_unlock_obj({lst});")
            self.emit(f"if ({p} == NULL) break;")
            rel = "tpa_str_list_release" if ct == "tpa_str_list" else lfn("f64" if ct == "tpa_f64_list" else "int", "release")
            self.emit(f"{rel}({t}); {t} = ({ct} *){p};")
            return t
        if self.lk_list(e.array) is not None:
            # tier T1c: another thread may pop the row and drop it: it is retained under the list's lock into a slot of
            # this function (released at the cleanup point), so the borrowed row stays alive
            t = self.lslot() if ct == "tpa_str_list" else self.list_tmp("f64" if ct == "tpa_f64_list" else "int")
            if ct != "tpa_str_list":
                self.list_slots.append(("f64" if ct == "tpa_f64_list" else "int", t))
            p = self.tmp("void *", "NULL")
            with self.lguard(e.array):
                self.emit(f"if (tpa_slot(({lst})->len, {idx}, 0, &{n})) {self.fail()}")
                self.emit(f"{p} = ({lst})->d[{n}]; ({lst})->ret({p});")
            rel = "tpa_str_list_release" if ct == "tpa_str_list" else lfn("f64" if ct == "tpa_f64_list" else "int", "release")
            self.emit(f"{rel}({t}); {t} = ({ct} *){p};")
            return t
        self.emit(f"if (tpa_slot(({lst})->len, {idx}, 0, &{n})) {self.fail()}")
        return f"(({ct} *)({lst})->d[{n}])"

    def ev_ListListSlice(self, e: ir.ListListSlice) -> str:
        vals, has = [], []
        for b, flag in ((e.start, "TPA_SLICE_START"), (e.stop, "TPA_SLICE_STOP"), (e.step, "TPA_SLICE_STEP")):
            if b is None:
                vals.append("0")
            else:
                vals.append(self.clamp(b))
                has.append(flag)
        self.g.uses_str = self.g.uses_dict = True
        t = self.olslot()
        with self.lguard(e.src):                            # tier T1c
            self.emit(f"if (tpa_obj_list_slice(v_{mangle(e.src)}, {', '.join(vals)}, {' | '.join(has) or '0'}, &{t})) "
                      f"{self.fail()}")
        return t

    def ev_ListListDisplay(self, e: ir.ListListDisplay) -> str:
        self.g.uses_str = self.g.uses_dict = True
        t = self.olslot()
        ct, stem, _ = ROWS_C[e.type]
        self.emit(f"if (tpa_obj_list_alloc({len(e.rows)}, {stem}__vret, {stem}__vrel, &{t})) {self.fail()}")
        for i, r in enumerate(e.rows):
            if e.type is Type.LIST_LIST and self.kind(r) != "int":
                self.bad("aot/type", r, "a row of a list[list[int]] is not big-capable (the list classification did "
                         "not mark it)")
            self.emit(f"{stem}__vret(v_{mangle(r)}); {t}->d[{i}] = v_{mangle(r)};")
        return t

    def st_Assign(self, s: ir.Assign) -> None:
        want = self.types.get(s.target)
        if s.unbind and s.target.startswith(HIDDEN_WITH):
            # tier S3e: the hidden manager of a `with` is let go right after `__exit__` (CPython pops it from its stack);
            # nothing is read from it later, so the place (a `finally`, a loop) needs no check; a value with no finalizer
            # in it needs no release before the function's end, and its C is as it was
            if self.g.del_class(self.target_class(s.target)):
                self.assign_del(s)
            elif self.dlist_name(s.target):
                self.assign_del_list(s)
            return
        if s.unbind:
            self.check_unbind(s)
            if self.found:
                return
        if want is Type.STR_OPT:                       # tier S2a: a str, None or another `str | None`
            self.emit(f"tpa_str_set(&v_{mangle(s.target)}, {self.ev(s.value)});")
            return
        if want in (Type.DICT_LIST, *ir.LIST_LISTS):    # tier S2b / S2c: a list of dicts or of lists, shared
            if s.value.type is not want:
                self.bad("aot/type", s.target, f"`{s.target}` is a list of dicts but is assigned a {s.value.type.value}")
                return
            self.emit(f"tpa_obj_list_set(&v_{mangle(s.target)}, {self.ev(s.value)});")
            return
        if want is Type.DICT and s.value.type in (Type.DICT, Type.NONE, Type.OBJ) and self.g.del_dict(self.f.dict_kinds.get(s.target)) is not None:
            self.assign_moved(s, "tpa_dict *", "tpa_dict_release")
            return
        if want is Type.DICT:                           # tier S2b: a dict, shared by the name
            if s.value.type is not Type.DICT:
                self.bad("aot/type", s.target, f"`{s.target}` is a dict but is assigned a {s.value.type.value}")
                return
            self.emit(f"tpa_dict_set(&v_{mangle(s.target)}, {self.ev(s.value)});")
            return
        if want is Type.OBJ_LIST and self.dlist_name(s.target) and (s.unbind or s.value.type is Type.OBJ_LIST):
            self.assign_del_list(s)                     # PR-D1c: bind by moving, then release what the name held
            return
        if want is Type.OBJ_LIST:                       # tier S2a: a list of class instances, shared by the name
            if s.value.type is not Type.OBJ_LIST:
                self.bad("aot/type", s.target, f"`{s.target}` is a list of class instances but is assigned a "
                         f"{s.value.type.value}")
                return
            self.emit(f"tpa_obj_list_set(&v_{mangle(s.target)}, {self.ev(s.value)});")
            return
        if want in STR_LISTS:
            if s.value.type is not want:
                self.bad("aot/type", s.target, f"`{s.target}` is a {want.value} but is assigned a {s.value.type.value}")
                return
            self.emit(f"tpa_str_list_set(&v_{mangle(s.target)}, {self.ev(s.value)});")
            return
        if want in (Type.STR, Type.BYTES):                 # (tier S2c: a bytes name is held as a str name is)
            target = f"v_{mangle(s.target)}"
            v = s.value
            if isinstance(v, ir.StrConcat) and isinstance(v.left, ir.Local) and v.left.name == s.target:
                # `s += t` (or `s = s + t`): the name owns its reference (every str name does: a parameter the body
                # assigns works on an owned copy), so a count of 1 means nothing else holds the string and it grows
                # in place (design 4.3.1; review of #510, F1)
                b = self.str_value(v.right, "the right operand of +")
                self.emit(f"if (tpa_str_iadd(&{target}, {b})) {self.fail()}")
                return
            val = self.str_value(v, s.target)
            self.emit(f"tpa_str_set(&{target}, {val});")       # the new reference is held before the old is released
            return
        if want in LIST:
            x = self.kind(s.target)
            if not self.kinds_agree(s.value, x, s.target):
                return
            self.bind_kind = x
            try:
                val, owned = self.list_value(s.value, want)
            finally:
                self.bind_kind = None
            if not owned:
                self.emit(f"{lfn(x, 'retain')}({val});")        # a second name for the one list
            self.emit(f"{lfn(x, 'release')}(v_{mangle(s.target)});")   # the old binding, after the new one is held
            self.emit(f"v_{mangle(s.target)} = {val};")
            return
        if want is Type.OBJ and self.g.del_class(self.target_class(s.target)):
            self.assign_del(s)                          # PR-D1a: bind by moving, then release what the name held
            return
        if want is Type.OBJ and s.target in self.f.local_classes:
            cls = self.f.local_classes[s.target][0]
            if self.is_virtual(s.target) and isinstance(s.value, ir.New):
                self._emit_virtual_init(s.target, cls, s.value)
                return
            val = self.ev(s.value)
            if self.is_region_local(s.target):
                # a region pointer: a plain assignment, nothing is counted (PR-O2b)
                if self.region_value_ok(s.value, cls, f"the region local `{s.target}`"):
                    self.emit(f"v_{mangle(s.target)} = {val};")
                return
            if not self.no_region(s.value, f"the heap local `{s.target}`"):
                return
            if s.target in self.borrowed_locals:
                self.emit(f"v_{mangle(s.target)} = {val};")
            else:
                mc = mangle(cls)
                tmp = self.tmp(self.g.cls_ptr(cls), "NULL")
                self.emit(f"{tmp} = {val};")
                self.emit(f"tpa_cls_{mc}_retain({tmp});")
                self.emit(f"tpa_cls_{mc}_release(v_{mangle(s.target)});")
                self.emit(f"v_{mangle(s.target)} = {tmp};")
            return
        if want is None or want is not s.value.type:
            self.bad("aot/type", s.target, f"`{s.target}` is assigned a {s.value.type.value} but is a "
                     f"{want.value if want else 'name the front end did not type'}")
            return
        self.ctype(want, s.target)
        if self.tagged_name(s.target):
            # a TAGGED name owns a reference: take the new one, give up the old one
            self.emit(f"tpa_int_set(&v_{mangle(s.target)}, {self.tagged(s.value)});")
            return
        v = self.ev(s.value)
        if want is Type.I64 and self.rep(s.value) == TAGGED:
            self.bad("aot/type", s.target, f"a TAGGED int is assigned to the RAW name `{s.target}` (the representation "
                     "did not converge)")
            return
        self.emit(f"v_{mangle(s.target)} = {v};")

    def check_unbind(self, s: ir.Assign) -> None:
        """PR-D1a: `del x`. Only the release rules are built: the name must hold an instance of a class in DelSet, the
        statement must not be inside a loop or a `try`, and the name must not be read again in the function."""
        if not self.g.del_class(self.target_class(s.target)) and not self.dlist_name(s.target):
            self.bad("aot/del-statement", s.target, f"`del {s.target}`: only a name that holds an instance of a class with a "
                     "finalizer, or a list of them, is supported")
            return
        if self.scopes or self.catches:
            self.bad("aot/del-statement", s.target, f"`del {s.target}` inside a loop or `try` is not supported")
            return
        for st in self.f.body:
            for n, cur in rep_mod.walk_stmts(st):
                if isinstance(n, ir.Local) and n.name == s.target and s.stmt is not None and cur is not None \
                        and cur > s.stmt:
                    self.bad("aot/del-statement", s.target, f"`{s.target}` is read after `del {s.target}` (CPython would "
                             "raise UnboundLocalError)")
                    return

    def target_class(self, name: str) -> str | None:
        if name in self.f.local_classes:
            return self.f.local_classes[name][0]
        for p in self.f.params:
            if isinstance(p, ir.Param) and p.name == name:
                return p.cls
        return None

    def assign_del_list(self, s: ir.Assign) -> None:
        """PR-D1c: `l = value` (or `del l`) for a list of instances of a class in DelSet: as `assign_del`, the new list is
        held first, then it moves into the name and the old list is released, its items from the highest index down."""
        self.assign_moved(s, "tpa_obj_list *", "tpa_obj_list_release")
        if not self.found and self.hidden_list(s.target) and s.target not in self.hidden_pending:
            self.hidden_pending.append(s.target)

    def assign_moved(self, s: ir.Assign, ptr: str, release: str) -> None:
        slot = self.own_obj(s.value)
        if self.found:
            return
        old = self.tmp(ptr, "NULL")
        self.emit(f"{old} = v_{mangle(s.target)}; v_{mangle(s.target)} = {slot};")
        if slot != "NULL":
            self.emit(f"{slot} = NULL;")
            self.dslots = [x for x in self.dslots if x[1] != slot]
        self.emit(f"{release}({old});")

    def assign_del(self, s: ir.Assign) -> None:
        """`x = value` for a name of a DelSet class: the new value is held first, then it moves into the name and the old
        value is released (a `__del__` that reads the owner sees the new one; CPython's STORE_FAST)."""
        cls = self.target_class(s.target) or ""
        mc = mangle(cls)
        slot = self.own_obj(s.value)
        if self.found:
            return
        if s.target in self.stored_once:
            self.emit(f"v_{mangle(s.target)} = {slot};")           # (borrowed: the slot gives it up after the store)
            if slot != "NULL":
                self.carried.append(slot)
            return
        old = self.tmp(self.g.cls_ptr(cls), "NULL")
        self.emit(f"{old} = v_{mangle(s.target)}; v_{mangle(s.target)} = {slot};")
        if slot != "NULL":
            self.emit(f"{slot} = NULL;")
            self.dslots = [x for x in self.dslots if x[1] != slot]
        self.emit(f"tpa_cls_{mc}_release({old});")

    def _eval_new_args(self, cls: str, e: ir.New, init_fn: ir.Function | None
                       ) -> list[tuple[str, bool, str | None]] | None:
        """The arguments of a site with a simple `__init__` (virtual or region), evaluated in order:
        (C value, whether it is TAGGED, the kind of a list argument). None after a finding."""
        eval_args: list[tuple[str, bool, str | None]] = []
        if init_fn is None:
            return eval_args
        ok = True
        for p, a in zip(init_fn.params[1:], e.args):
            if isinstance(p, ir.ArrayParam):
                if not (isinstance(a, ir.Local) and a.type is p.type and a.name in self.types):
                    ok = False
                    self.bad("aot/type", init_fn.name, f"the argument for list parameter `{p.name}` of "
                             f"`{init_fn.name}` is not a list of its type")
                elif self.kind(a.name) != self.g.array_kind(init_fn.name, p.name, p.type):
                    ok = False
                    self.bad("aot/type", init_fn.name, f"the list `{a.name}` and the parameter `{p.name}` of "
                             f"`{init_fn.name}` are lists of different kinds")
                else:
                    eval_args.append((f"v_{mangle(a.name)}", False, self.kind(a.name)))
            elif a.type is Type.I64 and self.rep(a) == TAGGED:
                eval_args.append((self.tagged(a), True, None))
            else:
                eval_args.append((self.ev(a), False, None))
        return eval_args if ok else None

    def _emit_init_stores(self, cls: str, e: ir.New, init_fn: ir.Function | None,
                          eval_args: list[tuple[str, bool, str | None]], lval, region_obj: bool) -> None:
        """The field stores of a simple `__init__`, in its order, into `lval(field)`: the per-field locals of a
        virtual object or the fields of a fresh region object. A class field of a region object whose class is
        region in this function takes the region pointer as it is; every other class field, list field and big
        int field takes an owned reference (the fresh object held nothing, so the release of the old value is a
        no-op that keeps one code shape)."""
        init_map = self.g.alloc_plan.init_maps.get(cls, ())
        for fname, src in init_map:
            fd = self.g.cls_analysis.field_map.get((cls, fname))
            if fd is None:
                continue
            vf = lval(fname)
            if fd.type in (Type.F64, Type.BOOL):
                val = eval_args[src][0] if isinstance(src, int) else self.ev(src)
                self.emit(f"{vf} = {val};")
            elif fd.type is Type.I64:
                if self.g.reps.field(cls, fname) == TAGGED:
                    if isinstance(src, int):
                        val, is_tagged, _ = eval_args[src]
                        tval = val if is_tagged else self.fallible_int(f"tpa_int_from_i64({val}, @)")
                    else:
                        tval = self.tagged(src)
                    self.emit(f"tpa_int_set(&{vf}, {tval});")
                else:
                    if isinstance(src, int):
                        val, is_tagged, _ = eval_args[src]
                        if is_tagged:
                            assert init_fn is not None
                            p = init_fn.params[1 + src]
                            self.bad("aot/type", init_fn.name, f"a TAGGED int is passed for the RAW parameter "
                                     f"`{p.name}` of `{init_fn.name}` (the representation did not converge)")
                            continue
                    else:
                        val = self.ev(src)
                    self.emit(f"{vf} = {val};")
            elif fd.type in (Type.STR, Type.STR_OPT, Type.BYTES):
                val = eval_args[src][0] if isinstance(src, int) else self.ev(src)
                self.emit(f"tpa_str_set(&{vf}, {val});")
            elif fd.type is Type.OBJ_LIST:                                   # tier S2a: the field shares the list
                val = eval_args[src][0] if isinstance(src, int) else self.ev(src)
                self.emit(f"tpa_obj_list_set(&{vf}, {val});")
            elif fd.type in LIST:
                assert isinstance(src, int)
                val, _, arg_kind = eval_args[src]
                kind = arg_kind or ("f64" if fd.type is Type.F64_ARRAY else (
                    "int" if self.g.reps.field_list_big(cls, fname) else "i64"))
                self.emit(f"{lfn(kind, 'retain')}({val});")
                self.emit(f"{lfn(kind, 'release')}({vf});")
                self.emit(f"{vf} = {val};")
            else:
                assert fd.cls is not None
                arg = e.args[src] if isinstance(src, int) else src
                val = eval_args[src][0] if isinstance(src, int) else self.ev(src)
                if region_obj and fd.cls in self.regions:
                    if self.region_value_ok(arg, fd.cls, f"the field `{cls}.{fname}`"):
                        self.emit(f"{vf} = {val};")
                    continue
                if not self.no_region(arg, f"the field `{cls}.{fname}`"):
                    continue
                mc = mangle(fd.cls)
                tmp = self.tmp(self.g.cls_ptr(fd.cls), "NULL")
                self.emit(f"{tmp} = {val};")
                self.emit(f"tpa_cls_{mc}_retain({tmp});")
                self.emit(f"tpa_cls_{mc}_release({vf});")
                self.emit(f"{vf} = {tmp};")

    def _emit_virtual_init(self, target: str, cls: str, e: ir.New) -> None:
        """Scalar-replaced constructor: evaluate args in order and assign directly to virtual field locals."""
        init_fn = self.g.fns.get(f"{cls}.__init__")
        eval_args = self._eval_new_args(cls, e, init_fn)
        if eval_args is None:
            return
        self._emit_init_stores(cls, e, init_fn, eval_args, lambda fname: self.vfield(target, fname), False)

    def _emit_region_new(self, e: ir.New) -> str:
        """A site of a region class (PR-O2b): the arguments are evaluated first, in order (a failing one leaves
        before anything is allocated), then the object is bump-allocated, zeroed, in the region of its class;
        its big-int fields are set to the small int 0 before any store can fail (the word 0 is not a value), so
        a conversion that fails between two stores leaves an object whose unset fields release as nothing. The
        result is a region pointer in a temporary that nothing counts or releases."""
        cls = e.cls
        init_fn = self.g.fns.get(f"{cls}.__init__")
        eval_args = self._eval_new_args(cls, e, init_fn)
        if eval_args is None:
            return "NULL"
        rs = self.g.region_struct(self.f.name, cls)
        t = self.tmp(f"{rs} *", "NULL")
        self.emit(f"if (({t} = ({rs} *)tpa_region_alloc(&{self.region_var(cls)}, sizeof({rs}))) == NULL) "
                  f"{self.fail()}")
        decl = self.g.cls_analysis.classes[cls]
        for fd in decl.field_decls:
            if fd.type is Type.I64 and self.g.reps.field(cls, fd.name) == TAGGED:
                self.emit(f"{t}->f_{mangle(fd.name)} = TPA_INT_ZERO;")
            elif fd.type in (Type.STR, Type.STR_OPT, Type.OBJ_LIST, Type.BYTES):   # (#443 S2: a bytes field)
                self.emit(f"{t}->f_{mangle(fd.name)} = NULL;")      # (region memory is not zeroed)
        self._emit_init_stores(cls, e, init_fn, eval_args, lambda fname: f"{t}->f_{mangle(fname)}", True)
        return t

    def st_FieldSet(self, s: ir.FieldSet) -> None:
        fd = self.g.cls_analysis.field_map.get((s.cls, s.field))
        if fd is None:
            self.bad("aot/type", s.field, f"unknown field `{s.cls}.{s.field}`")
            return
        region_obj = self.expr_region_cls(s.obj) is not None      # as ev_FieldGet: a region object, however it is named
        if fd.type is Type.OBJ and self.g.del_class(fd.cls):
            # PR-D1a: the value is evaluated first (CPython), moves into the field, the old value is released after the store
            slot = self.own_obj(s.value)
            obj = self.ev(s.obj)
            if self.found:
                return
            old = self.tmp(self.g.cls_ptr(fd.cls), "NULL")
            self.emit(f"{old} = {obj}->f_{mangle(s.field)}; {obj}->f_{mangle(s.field)} = {slot};")
            if slot != "NULL":
                self.emit(f"{slot} = NULL;")
                self.dslots = [x for x in self.dslots if x[1] != slot]
            self.emit(f"tpa_cls_{mangle(fd.cls)}_release({old});")
            return
        exact = self.g.del_dict(fd.kinds) is not None if fd.type is Type.DICT else fd.cls in self.g.del_set
        if exact and fd.type in (Type.OBJ_LIST, Type.DICT):
            # PR-D1c: the list moves into the field, the old list is released after the store (its items highest first)
            ptr, rel = _HELD["{}" if fd.type is Type.DICT else "[]"]
            slot = self.own_obj(s.value)
            obj = self.ev(s.obj)
            if self.found:
                return
            old = self.tmp(ptr, "NULL")
            self.emit(f"{old} = {obj}->f_{mangle(s.field)}; {obj}->f_{mangle(s.field)} = {slot};")
            if slot != "NULL":
                self.emit(f"{slot} = NULL;")
                self.dslots = [x for x in self.dslots if x[1] != slot]
            self.emit(f"{rel}({old});")
            return
        if isinstance(s.obj, ir.Local) and self.is_virtual(s.obj.name):
            lval = self.vfield(s.obj.name, s.field)
            lk = ul = ""
        else:
            obj = self.ev(s.obj)
            lval = f"{obj}->f_{mangle(s.field)}"
            lk, ul = self.fld_guard(s.obj, s.cls, obj, fd)         # tier T1b
        if fd.type in (Type.F64, Type.BOOL):
            val = self.ev(s.value)
            if lk:
                self.emit(f"{'tpa_fld_st_f64' if fd.type is Type.F64 else 'tpa_fld_st_u8'}(&{lval}, {val});")
            else:
                self.emit(f"{lval} = {val};")
        elif fd.type is Type.I64:
            if self.g.reps.field(s.cls, s.field) == TAGGED:
                val = self.tagged(s.value)
                self.emit(f"{lk}tpa_int_set(&{lval}, {val});{ul}")
            else:
                val = self.ev(s.value)
                if lk:
                    self.emit(f"tpa_fld_st_i64(&{lval}, {val});")
                else:
                    self.emit(f"{lval} = {val};")
        elif fd.type in (Type.STR, Type.STR_OPT, Type.BYTES):
            val = self.ev(s.value) if fd.type is Type.STR_OPT else self.str_value(s.value, f"the value stored into .{s.field}")
            self.emit(f"{lk}tpa_str_set(&{lval}, {val});{ul}")         # the new reference is held before the old is released
        elif fd.type is Type.OBJ_LIST:
            val = self.ev(s.value)
            self.emit(f"{lk}tpa_obj_list_set(&{lval}, {val});{ul}")    # tier S2a (the new reference first)
        elif fd.type is Type.DICT:
            val = self.ev(s.value)
            self.emit(f"{lk}tpa_dict_set(&{lval}, {val});{ul}")        # tier S2b (the new reference first)
        elif fd.type in (Type.DICT_LIST, *ir.LIST_LISTS):
            val = self.ev(s.value)
            self.emit(f"{lk}tpa_obj_list_set(&{lval}, {val});{ul}")    # tier S2b (the new reference first)
        elif fd.type in STR_LISTS:
            val = self.ev(s.value)
            self.emit(f"{lk}tpa_str_list_set(&{lval}, {val});{ul}")    # #443 S2 (the new reference first)
        elif fd.type in LIST:
            kind = "f64" if fd.type is Type.F64_ARRAY else (
                "int" if self.g.reps.field_list_big(s.cls, s.field) else "i64")
            self.bind_kind = kind
            try:
                val, owned = self.list_value(s.value, fd.type)
            finally:
                self.bind_kind = None
            if not owned:
                self.emit(f"{lfn(kind, 'retain')}({val});")
            self.emit_guarded(lk, ul, f"{lfn(kind, 'release')}({lval});", f"{lval} = {val};")
        else:
            assert fd.cls is not None
            mc = mangle(fd.cls)
            val = self.ev(s.value)
            if region_obj and fd.cls in self.regions:
                # a region pointer field of a region object: a plain store (PR-O2b)
                if self.region_value_ok(s.value, fd.cls, f"the field `{s.cls}.{s.field}`"):
                    self.emit(f"{lval} = {val};")
                return
            if not self.no_region(s.value, f"the field `{s.cls}.{s.field}`"):
                return
            tmp = self.tmp(self.g.cls_ptr(fd.cls), "NULL")
            self.emit(f"{tmp} = {val};")
            self.emit(f"tpa_cls_{mc}_retain({tmp});")
            self.emit_guarded(lk, ul, f"tpa_cls_{mc}_release({lval});", f"{lval} = {tmp};")

    def st_StoreIndex(self, s: ir.StoreIndex) -> None:
        """`a[i] = v`: CPython evaluates the value, then the list, then the index; an out-of-range index
        raises after that (IndexError("list assignment index out of range"))."""
        found = self.list_of(s.array, "an element store")
        big = found is not None and self.kind(s.array) == "int"
        val = self.tagged(s.value) if big else self.ev(s.value)
        idx = self.ev(s.index)
        if found is None:
            return
        arr, t = found
        if not big and t is Type.I64_ARRAY and s.value.type is Type.I64 and self.rep(s.value) == TAGGED:
            self.bad("aot/type", s.array, f"a TAGGED value is stored into the raw list `{s.array}` (the list "
                     "classification did not converge)")
            return

        shared = self.shared_raw_list(s.array)
        if shared:                                            # tier T1b: bounds and store under the list's lock
            at = idx
            if self.rep(s.index) == TAGGED:
                at = self.tmp("int64_t")
                self.emit(f"if (tpa_int_to_index({idx}, &{at})) {self.fail()}")
            self.g.shared_ops.add((shared, "set"))
            self.emit(f"if (tpa_s_{shared}_set({arr}, {at}, {val})) {self.fail()}")
            return

        def put(at: str) -> None:
            # a big-capable list takes a new reference to the element and gives up the one it held (under the list's
            # lock in a library build, `tpa_int_list_store`)
            self.emit(f"tpa_int_list_store({arr}, {at}, {val});" if big else f"{arr}->d[{at}] = {val};")
        if self.rep(s.index) == TAGGED:
            slot = self.tmp("int64_t")
            self.emit(f"if (tpa_slot_int({arr}->len, {idx}, 1, &{slot})) {self.fail()}")
            put(slot)
        elif s.proven and self.trusted(s):
            put(idx)
        else:
            slot = self.tmp("int64_t")
            self.emit(f"if (tpa_slot({arr}->len, {idx}, 1, &{slot})) {self.fail()}")
            put(slot)

    # --- tier S2a: lists that change length (design 4.3.2) ---

    def grow_list(self, name: str, what: str) -> tuple[str, str] | None:
        """(C name, kind) of the list `name` an append / insert / extend / pop / clear / reverse works on: a
        list[float] / list[int] or a list[str]."""
        if self.types.get(name) in STR_LISTS:
            self.g.uses_str = True
            return f"v_{mangle(name)}", "str"
        if self.types.get(name) is Type.OBJ_LIST:
            return f"v_{mangle(name)}", "obj"                    # tier S2a: a list of class instances
        if self.types.get(name) in ir.LIST_LISTS:
            self.g.uses_str = self.g.uses_dict = True
            return f"v_{mangle(name)}", "obj"                    # tier S2c: a list of int lists
        if self.types.get(name) is Type.DICT_LIST:
            self.g.uses_str = self.g.uses_dict = True
            return f"v_{mangle(name)}", "dict"                   # tier S2b: a list of dicts (a tpa_obj_list)
        found = self.list_of(name, what)
        return None if found is None else (found[0], self.kind(name))

    @staticmethod
    def lop(kind: str, op: str) -> str:
        """The runtime function of the list method `op` for `kind` (a list of str: tpa_str_list_*, where `clear` is
        `lclear`, tpa_str_list_clear being the slot helper)."""
        if kind == "str":
            return f"tpa_str_list_{'lclear' if op == 'clear' else op}"
        if kind in ("obj", "dict"):
            return f"tpa_obj_list_{op}"
        return lfn(kind, op)

    def list_item_c(self, e: ir.Expr, name: str) -> str:
        """An item given to a list method: borrowed TAGGED for a big-capable list (the list takes its own reference),
        the native value for a raw or float list."""
        if self.types.get(name) is Type.STR_LIST:
            return self.str_value(e, f"the item given to a method of `{name}`")
        if self.types.get(name) is Type.STR_OPT_LIST:
            return self.opt_str_value(e, f"the item given to a method of `{name}`")
        if self.types.get(name) in (Type.OBJ_LIST, Type.DICT_LIST):
            return self.ev(e)
        if self.types.get(name) in ir.LIST_LISTS:
            if self.types[name] is Type.LIST_LIST and self.kind(e.name) != "int":                       # type: ignore[attr-defined]
                self.bad("aot/type", name, "a row of a list[list[int]] is not big-capable (the list classification "
                         "did not mark it)")
            return self.ev(e)                                     # a row, borrowed (the list retains it)                                     # an instance or a dict, borrowed (the list retains it)
        if self.types.get(name) in LIST and self.kind(name) == "int":
            return self.tagged(e)
        if e.type is Type.I64 and self.rep(e) == TAGGED:
            self.bad("aot/type", name, f"a TAGGED value is stored into the raw list `{name}` (the list classification "
                     "did not converge)")
        return self.ev(e)

    def st_ListAppend(self, s: ir.ListAppend) -> None:
        v = self.list_item_c(s.value, s.array)
        found = self.grow_list(s.array, "an append")
        if found is not None:
            if self.shared_raw_list(s.array):      # tier T1b: under the list's lock
                self.g.shared_ops.add((found[1], "append"))
                self.emit(f"if (tpa_s_{found[1]}_append({found[0]}, {v})) {self.fail()}")
                return
            with self.lguard(s.array):              # tier T1c: a list of instances, dicts or lists
                self.emit(f"if ({self.lop(found[1], 'append')}({found[0]}, {v})) {self.fail()}")

    def st_ListInsert(self, s: ir.ListInsert) -> None:
        idx = self.index_c(s.index)                         # CPython evaluates the index, then the item
        v = self.list_item_c(s.value, s.array)
        found = self.grow_list(s.array, "an insert")
        if found is not None:
            with self.lguard(s.array):              # tier T1c
                self.emit(f"if ({self.lop(found[1], 'insert')}({found[0]}, {idx}, {v})) {self.fail()}")

    def st_ListExtend(self, s: ir.ListExtend) -> None:
        found = self.grow_list(s.array, "an extend")
        other = self.grow_list(s.other, "an extend source")
        if found is not None and other is not None:
            if other[1] != found[1]:
                self.bad("aot/type", s.array, f"`{s.array}.extend({s.other})` joins lists of two kinds (the list "
                         "classification did not merge them)")
                return
            with self.lguard(s.array, s.other):     # tier T1c: both lists, in order
                self.emit(f"if ({self.lop(found[1], 'extend')}({found[0]}, {other[0]})) {self.fail()}")

    def slice_args(self, s) -> str:
        vals, has = [], []
        for b, flag in ((s.start, "TPA_SLICE_START"), (s.stop, "TPA_SLICE_STOP"), (s.step, "TPA_SLICE_STEP")):
            if b is None:
                vals.append("0")
            else:
                vals.append(self.clamp(b))
                has.append(flag)
        return ", ".join(vals) + ", " + (" | ".join(has) or "0")

    def st_ListDelete(self, s: ir.ListDelete) -> None:
        if s.is_slice:
            args = self.slice_args(s)
            found = self.grow_list(s.array, "a del")
            if found is not None:
                with self.lguard(s.array):          # tier T1c
                    self.emit(f"if ({self.lop(found[1], 'delslice')}({found[0]}, {args})) {self.fail()}")
            return
        v = self.ev(s.index)
        found = self.grow_list(s.array, "a del")
        if found is None:
            return
        with self.lguard(s.array):                  # tier T1c: the length read and the delete under one lock
            if self.rep(s.index) == TAGGED:            # an index outside int64: IndexError, as an element store's
                slot = self.tmp("int64_t")
                self.emit(f"if (tpa_slot_int({found[0]}->len, {v}, 1, &{slot})) {self.fail()}")
                v = slot
            self.emit(f"if ({self.lop(found[1], 'delitem')}({found[0]}, {v})) {self.fail()}")

    def st_ListSetSlice(self, s: ir.ListSetSlice) -> None:
        args = self.slice_args(s)
        found = self.grow_list(s.array, "a slice assignment")
        other = self.grow_list(s.other, "a slice assignment source")
        if found is None or other is None:
            return
        if other[1] != found[1]:
            self.bad("aot/type", s.array, f"`{s.array}[...] = {s.other}` joins lists of two kinds (the list "
                     "classification did not merge them)")
            return
        with self.lguard(s.array, s.other):         # tier T1c
            self.emit(f"if ({self.lop(found[1], 'setslice')}({found[0]}, {args}, {other[0]})) {self.fail()}")

    def st_ListClear(self, s: ir.ListClear) -> None:
        found = self.grow_list(s.array, "a clear")
        if found is not None:
            with self.lguard(s.array):              # tier T1c
                self.emit(f"{self.lop(found[1], 'clear')}({found[0]});")

    def st_ListSort(self, s: ir.ListSort) -> None:
        rev = self.ev(s.reverse)
        found = self.grow_list(s.array, "a sort")
        if found is None:
            return
        if found[1] in ("obj", "dict") or self.types.get(s.array) is Type.STR_OPT_LIST:
            self.bad("aot/ir-node", "ListSort", f"the sort of `{s.array}`: only a list of int, float or str is sorted")
            return
        with self.lguard(s.array):                  # tier T1c: the whole sort under the list's lock (a str list's pin
            #                                         and write-back run inside it, so no store is lost)
            self.emit(f"if ({self.lop(found[1], 'sort')}({found[0]}, {rev})) {self.fail()}")

    def st_ListSortKeyed(self, s: ir.ListSortKeyed) -> None:
        """The keyed sort (tp_aot.h `TPA__DEF_KEYSORT`, `tpa_tuple_keysort` for a tuple key's columns): every list as
        long as the keys (else CPython's ValueError), the positions sorted by key, then every list moved by them."""
        rev = self.ev(s.reverse)
        keys = [self.grow_list(k, "the keys of a sort") for k in s.keys]
        lists = [self.grow_list(a, "a keyed sort") for a in s.arrays]
        if any(k is None for k in keys) or any(x is None for x in lists):
            return
        tuple_key = len(s.keys) > 1
        fn = {"i64": "tpa_i64_keysort", "f64": "tpa_f64_keysort", "int": "tpa_int_keysort", "str": "tpa_str_keysort"}
        col = {"i64": "tpa_i64_col_cmp", "int": "tpa_int_col_cmp", "str": "tpa_str_col_cmp"}
        for k, (_, kind) in zip(s.keys, keys):                              # type: ignore[misc]
            if kind not in (col if tuple_key else fn) or self.types.get(k) is Type.STR_OPT_LIST:
                self.bad("aot/ir-node", "ListSortKeyed", f"the keys `{k}`: only int, float or str keys, or tuples of "
                         "int and str, are sorted by")
                return
        first = lists[0][0]                                                 # type: ignore[index]
        with self.lguard(*s.arrays):            # tier T1c: the keys were computed before; the sort runs under the lock
            self.keysort_body(s, rev, keys, lists, tuple_key, fn, col, first)

    def keysort_body(self, s, rev, keys, lists, tuple_key, fn, col, first) -> None:
        self.emit("{")
        self.emit("    tpa_perm tpa_pm;")
        self.emit(f"    size_t tpa_esz = sizeof {first}->d[0];")
        for c, _ in lists[1:]:                                              # type: ignore[misc]
            self.emit(f"    if (sizeof {c}->d[0] > tpa_esz) tpa_esz = sizeof {c}->d[0];")
            self.emit(f"    if (tpa_sort_len_check({c}->len, {first}->len)) {self.fail()}")
        if tuple_key:
            cols = ", ".join(f"{{{col[kind]}, (const void *){c}}}" for c, kind in keys)   # type: ignore[misc]
            self.emit(f"    const tpa_kcol tpa_kc[{len(keys)}] = {{{cols}}};")
            for c, _ in keys:                                               # type: ignore[misc]
                self.emit(f"    if (tpa_sort_len_check({c}->len, {first}->len)) {self.fail()}")
            self.emit(f"    if (tpa_tuple_keysort(&tpa_pm, tpa_kc, {len(keys)}, {rev}, {first}->len, tpa_esz)) "
                      f"{self.fail()}")
        else:
            self.emit(f"    if ({fn[keys[0][1]]}(&tpa_pm, {keys[0][0]}, {rev}, {first}->len, tpa_esz)) "  # type: ignore[index]
                      f"{self.fail()}")
        # a library build (ABI version 5): a list of str another thread may read is permuted as its pin and written
        # back under its lock (tp_aot_str.h, Threads); every pin is made before any list moves
        pins = {}
        if getattr(self.g, "library", False):
            for c, kind in lists:                                           # type: ignore[misc]
                if kind == "str" and c not in pins:
                    pins[c] = self.tmp("tpa_str_list *", "NULL")
                    self.strlist_slots.append(pins[c])
                    self.emit(f"    if (tpa_str_list__pin({c}, &{pins[c]})) {{ tpa_perm_free(&tpa_pm); {self.fail()} }}")
        for c, _ in lists:                                                  # type: ignore[misc]
            d = pins.get(c, c)
            self.emit(f"    tpa_perm_apply(&tpa_pm, (void *){d}->d, sizeof {d}->d[0]);")
        for c, pc in pins.items():
            self.emit(f"    tpa_str_list__write_back({c}, {pc}); {pc} = NULL;")
        self.emit("    tpa_perm_free(&tpa_pm);")
        self.emit("}")

    def st_ListReverse(self, s: ir.ListReverse) -> None:
        found = self.grow_list(s.array, "a reverse")
        if found is not None:
            with self.lguard(s.array):              # tier T1c
                self.emit(f"{self.lop(found[1], 'reverse')}({found[0]});")

    def search_value(self, value: ir.Expr, kind: str, name: str) -> str | None:
        """The searched value in the form the list's kind compares: TAGGED for a big-capable list, a RAW int64 for a
        raw one (a TAGGED value searched in a raw list is not in the AOT mode yet)."""
        if kind == "int":
            return self.tagged(value)
        if kind == "str" and self.types.get(name) is Type.STR_OPT_LIST:
            return self.opt_str_value(value, f"the value searched in `{name}`")
        if kind == "str":
            return self.str_value(value, f"the str searched in `{name}`")
        if kind in ("obj", "dict"):
            return self.ev(value)
        if kind == "i64" and not (value.type is Type.I64 and self.rep(value) == TAGGED):
            return self.ev(value)
        self.ev(value)
        self.bad("aot/type", name, f"the raw list `{name}` is searched for an int that is not proved inside int64 (not "
                 "in the AOT mode yet)")
        return None

    def st_ListRemove(self, s: ir.ListRemove) -> None:
        if self.types.get(s.array) in ir.LIST_LISTS:              # tier S2c: the first row equal by value
            cmp = ROWS_C[self.types[s.array]][2]
            row = self.list_item_c(s.value, s.array)
            with self.lguard(s.array):              # tier T1c (the rows compare under their own locks)
                self.emit(f"if (tpa_rows_remove(v_{mangle(s.array)}, {row}, tpa__row_cmp_{cmp})) {self.fail()}")
            return
        found = self.grow_list(s.array, "a remove")
        if found is None:
            return
        v = self.search_value(s.value, found[1], s.array)
        if v is not None:
            fn = "tpa_str_opt_list_remove" if self.types.get(s.array) is Type.STR_OPT_LIST else (
                "tpa_dict_list_remove" if found[1] == "dict" else self.lop(found[1], "remove"))
            with self.lguard(s.array):              # tier T1c
                self.emit(f"if ({fn}({found[0]}, {v})) {self.fail()}")

    def index_c(self, e: ir.Expr, convert: str = "tpa_int_to_ssize") -> str:
        """An int argument of insert / pop (a Py_ssize_t parameter: OverflowError outside it) or a repeat count
        (`convert` tpa_int_to_count) as an int64."""
        v = self.ev(e)
        if self.rep(e) != TAGGED:
            return v
        n = self.tmp("int64_t")
        self.emit(f"if ({convert}({v}, &{n})) {self.fail()}")
        return n

    def ev_ListPop(self, e: ir.ListPop) -> str:
        idx = self.index_c(e.index) if e.index is not None else "0"
        found = self.grow_list(e.array, "a pop")
        if found is None:
            return "0"
        kind = found[1]
        has = 0 if e.index is None else 1
        if self.types.get(e.array) in ir.LIST_LISTS:              # tier S2c: the row's reference moves out
            ct = ROWS_C[self.types[e.array]][0]
            p = self.tmp("void *", "NULL")
            # the row of the last pop moved to the name it is bound to (or was released); pop() releases what its out
            # slot holds, so the slot starts empty on every pass (in a loop it would release that row a second time)
            self.emit(f"{p} = NULL;")
            with self.lguard(e.array):              # tier T1c
                self.emit(f"if (tpa_obj_list_pop({found[0]}, {has}, {idx}, &{p})) {self.fail()}")
            if self.types[e.array] in (Type.STR_LIST_LIST, Type.STR_OPT_LIST_LIST):         # a list[str] row: held by a slot, retained by a name
                t = self.lslot()
                self.emit(f"{t} = ({ct} *){p};")
                return t
            if self.bind_kind is None:                            # (a pop whose row is not bound: let it go)
                self.emit(f"{ct}_release(({ct} *){p}); {p} = NULL;".replace("tpa_f64_list_release", "tpa_f64_release"))
                return "NULL"
            if self.types[e.array] is Type.F64_LIST_LIST:
                return f"((tpa_f64_list *){p})"
            if self.bind_kind != "int":
                self.bad("aot/type", e.array, "a row popped from a list[list[int]] is bound to a list that is not "
                         "big-capable (the list classification did not mark it)")
            return f"((tpa_int_list *){p})"
        if kind == "dict":                                        # tier S2b: the dict's reference moves out
            t = self.dslot()
            self.emit("{")
            self.emit("    void *tpa_v_ = NULL;")
            with self.lguard(e.array):              # tier T1c
                self.emit(f"    if (tpa_obj_list_pop({found[0]}, {has}, {idx}, &tpa_v_)) {self.fail()}")
            self.emit(f"    {t} = (tpa_dict *)tpa_v_;")
            self.emit("}")
            return t
        if kind == "obj":                                         # tier S2a: the instance's reference moves out
            cls = self.f.list_classes.get(e.array) or next(
                (p.cls for p in self.f.params if isinstance(p, ir.Param) and p.name == e.array), None)
            t = self.oslot(cls)
            self.emit("{")
            self.emit("    void *tpa_v_ = NULL;")
            with self.lguard(e.array):              # tier T1c
                self.emit(f"    if (tpa_obj_list_pop({found[0]}, {has}, {idx}, &tpa_v_)) {self.fail()}")
            self.emit(f"    tpa_cls_{mangle(cls)}_release({t}); {t} = ({self.g.cls_ptr(cls).strip()})tpa_v_;")
            self.emit("}")
            return t
        t = (self.tslot() if kind == "int" else self.pslot() if kind == "str"
             else self.tmp("double" if kind == "f64" else "int64_t"))
        if self.shared_raw_list(e.array):          # tier T1b: under the list's lock
            self.g.shared_ops.add((kind, "pop"))
            self.emit(f"if (tpa_s_{kind}_pop({found[0]}, {has}, {idx}, &{t})) {self.fail()}")
            return t
        with self.lguard(e.array):                  # tier T1c
            self.emit(f"if ({self.lop(kind, 'pop')}({found[0]}, {has}, {idx}, &{t})) {self.fail()}")
        return t

    def list_make_into(self, e: ir.Expr, names: tuple[str, ...], call: str) -> str:
        """A new list made from the lists `names` (tier S2a): a list[str] into a list-of-str slot, a list[float] /
        list[int] into a list temporary of the receiving name's kind (as a copy)."""
        found = [self.grow_list(n, f"a {type(e).__name__}") for n in names]
        if any(x is None for x in found):
            return "NULL"
        kinds = {x[1] for x in found}                                   # type: ignore[index]
        if e.type in STR_LISTS:
            with self.lguard(*names):               # tier T1c
                return self.lpstr(call.format(*[x[0] for x in found], fn=self.lop("str", "")) )   # type: ignore[index]
        dst = self.bind_kind
        if dst is None:
            return self.bad("aot/type", "list", "a list is made where no list name receives it")
        if kinds != {dst}:
            return self.bad("aot/type", names[0], f"a list of kind {sorted(kinds)} is made into one of kind {dst} (the "
                            "list classification did not merge them)")
        out = self.list_tmp(dst)
        text = call.format(*[x[0] for x in found], fn=self.lop(dst, "")).replace("@", "&" + out)  # type: ignore[index]
        with self.lguard(*names):                   # tier T1c: the source lists, in order
            self.emit(f"if ({text}) {self.fail()}")
        return out

    def ev_ListConcat(self, e: ir.ListConcat) -> str:
        return self.list_make_into(e, (e.left, e.right), "{fn}concat({0}, {1}, @)")

    def ev_ListRepeat(self, e: ir.ListRepeat) -> str:
        n = self.index_c(e.count, "tpa_int_to_count")
        return self.list_make_into(e, (e.src,), "{fn}repeat({0}, " + n + ", @)")

    def ev_ListSlice(self, e: ir.ListSlice) -> str:
        vals, has = [], []
        for b, flag in ((e.start, "TPA_SLICE_START"), (e.stop, "TPA_SLICE_STOP"), (e.step, "TPA_SLICE_STEP")):
            if b is None:
                vals.append("0")
            else:
                vals.append(self.clamp(b))
                has.append(flag)
        return self.list_make_into(e, (e.src,), "{fn}slice({0}, " + ", ".join(vals) + ", "
                                   + (" | ".join(has) or "0") + ", @)")

    def ev_ListCompare(self, e: ir.ListCompare) -> str:
        if self.types.get(e.left) in ir.LIST_LISTS:               # tier S2c: rows compared by value, in turn
            op = ["EQ", "NE", "LT", "LE", "GT", "GE"].index(e.op.name)
            cmp = ROWS_C[self.types[e.left]][2]
            if self.g.threaded and (self.shared_name(e.left) or self.shared_name(e.right)):
                t = self.tmp("int")                 # tier T1c: both lists under their locks, in order
                with self.lguard(e.left, e.right):
                    self.emit(f"{t} = tpa_rows_cmp(v_{mangle(e.left)}, v_{mangle(e.right)}, {op}, tpa__row_cmp_{cmp});")
                return t
            return f"tpa_rows_cmp(v_{mangle(e.left)}, v_{mangle(e.right)}, {op}, tpa__row_cmp_{cmp})"
        a = self.grow_list(e.left, "a comparison")
        b = self.grow_list(e.right, "a comparison")
        if a is None or b is None:
            return "0"
        if a[1] == b[1] == "dict" and e.op.name in ("EQ", "NE"):   # #443 S2: the dicts by value, identity first
            if self.g.threaded and (self.shared_name(e.left) or self.shared_name(e.right)):
                t = self.tmp("int")                 # tier T1c
                with self.lguard(e.left, e.right):
                    self.emit(f"{t} = tpa_dict_list_cmp({a[0]}, {b[0]}, {0 if e.op.name == 'EQ' else 1});")
                return t
            return f"tpa_dict_list_cmp({a[0]}, {b[0]}, {0 if e.op.name == 'EQ' else 1})"
        if a[1] != b[1] or a[1] not in ("i64", "int", "str"):
            self.bad("aot/type", e.left, f"`{e.left}` and `{e.right}` are lists of two kinds (the list classification "
                     "did not merge them)")
            return "0"
        op = ["EQ", "NE", "LT", "LE", "GT", "GE"].index(e.op.name)
        t = self.tmp("int")
        fn = "tpa_str_opt_list_cmp" if self.types.get(e.left) is Type.STR_OPT_LIST else self.lop(a[1], "cmp")
        with self.lguard(e.left, e.right):          # tier T1c: both lists, in order
            self.emit(f"if (({t} = {fn}({a[0]}, {b[0]}, {op})) < 0) {self.fail()}")
        return t

    def ev_ListStr(self, e: ir.ListStr) -> str:
        """repr of a list[float] / list[int], a new str held by a slot (borrowed by the expression that reads it)."""
        if self.types.get(e.array) in ir.LIST_LISTS:                    # tier S2c: `[[1, 2], [3]]`
            self.g.uses_str = self.g.uses_dict = True
            with self.lguard(e.array):              # tier T1c
                return self.pstr(f"tpa_rows_repr(v_{mangle(e.array)}, tpa__row_repr_{ROWS_C[self.types[e.array]][2]}, @)")
        found = self.list_of(e.array, "str()")
        if found is None:
            return "NULL"
        self.g.uses_str = True
        shared = self.shared_raw_list(e.array)
        if shared:                                    # tier T1b: the text of a copy made under the list's lock
            lt = LIST_C[shared]
            c = self.tmp(f"{lt} *", "NULL")
            self.list_slots.append((shared, c))
            self.g.shared_ops.add((shared, "copy"))
            self.emit(f"{lfn(shared, 'release')}({c}); {c} = NULL;")      # (the copy of the loop's last turn)
            self.emit(f"if (tpa_s_{shared}_copy({found[0]}, &{c})) {self.fail()}")
            found = (c, found[1])
        if self.types.get(e.array) is Type.BOOL_ARRAY:
            fn = "tpa_bool_list_repr"                                   # tier S2c: True / False
        elif self.types.get(e.array) is Type.BYTES_LIST:
            fn = "tpa_bytes_list_repr"                                  # #443 S2: b'...' items
        else:
            fn = lfn(self.kind(e.array), 'list_repr') if self.kind(e.array) != 'int' else 'tpa_int_list_repr'
        with self.guard(None if shared else self.lk_list(e.array)):    # tier T1c: a fixed-length big-capable or str list
            return self.pstr(f"{fn}({found[0]}, @)")

    def ev_ListSearch(self, e: ir.ListSearch) -> str:
        if self.types.get(e.array) in ir.LIST_LISTS:              # tier S2c: rows compared by value
            lst, row = f"v_{mangle(e.array)}", self.list_item_c(e.value, e.array)
            cmp = f"tpa__row_cmp_{ROWS_C[self.types[e.array]][2]}"
            if e.op in ("count", "in"):
                t = self.tmp("int64_t")
                with self.lguard(e.array):          # tier T1c
                    self.emit(f"{t} = tpa_rows_{'count' if e.op == 'count' else 'contains'}({lst}, {row}, {cmp});")
                return t
            t = self.tmp("int64_t")
            with self.lguard(e.array):
                self.emit(f"if (tpa_rows_index({lst}, {row}, {cmp}, &{t})) {self.fail()}")
            return t
        found = self.grow_list(e.array, f"list.{e.op}")
        if found is None:
            return "0"
        kind = found[1]
        v = self.search_value(e.value, kind, e.array)
        if v is None:
            return "0"
        op = (lambda m: f"tpa_str_opt_list_{m}") if self.types.get(e.array) is Type.STR_OPT_LIST else (
            (lambda m: f"tpa_dict_list_{m}") if kind == "dict" else     # #443 S2: dicts by value, identity first
            lambda m: self.lop(kind, m))                         # tier S2a: None items compare as None
        if e.op in ("count", "in") and self.lk_list(e.array) is not None:
            t = self.tmp("int64_t")                 # tier T1c: under the list's lock
            with self.lguard(e.array):
                self.emit(f"{t} = {op('count' if e.op == 'count' else 'contains')}({found[0]}, {v});")
            return t
        if e.op == "count":
            return f"{op('count')}({found[0]}, {v})"
        if e.op == "in":
            return f"{op('contains')}({found[0]}, {v})"
        t = self.tmp("int64_t")
        with self.lguard(e.array):                  # tier T1c
            self.emit(f"if ({op('index')}({found[0]}, {v}, &{t})) {self.fail()}")
        return t

    def st_ExprStmt(self, s: ir.ExprStmt) -> None:
        if isinstance(s.value, ir.Const):
            return                # a docstring or another constant: nothing to evaluate
        v = self.ev(s.value)      # a fallible operation or a call has been emitted; what remains has no effect
        if s.value.type in LIST:
            callee = self.g.fns.get(s.value.function) if isinstance(s.value, ir.Call) else None
            if callee is None:
                self.bad("aot/type", "list", "a list value is dropped that is not a call result")
                return
            self.emit(f"{lfn(self.g.ret_kind(callee), 'release')}({v});")      # a returned list nobody binds

    def st_Print(self, s: ir.Print) -> None:
        """`print(...)`: every argument (every field of an f-string), then `sep` and `end`, is evaluated first, in
        order (a fallible one may leave), then the text is written. A TAGGED int is formatted where CPython formats it:
        a field of an f-string when the f-string is built (so nothing of the call is written if it raises), a plain
        argument when `print` writes it (so the arguments before it are already written when the digit limit
        raises). A str is encoded when it is written (tier S1): the arguments before one that cannot be encoded are
        written, with the separator, and it writes nothing, as CPython's text stream does. The repr of a list or a dict
        argument is made when it is written too, so a later argument that changes it shows (`print(d, d.pop(k))`)."""
        args: list[list[tuple[str, object]]] = []
        for a in s.args:
            if isinstance(a, ir.Const) and a.type is Type.OBJ and isinstance(a.value, str):
                args.append([("str", a.value)])
            elif isinstance(a, ir.Const) and a.type is Type.STR and isinstance(a.value, str) and _plain_text(a.value):
                args.append([("str", a.value)])                         # ASCII-safe text: written as its UTF-8
            elif isinstance(a, ir.FString) and self.fstring_by_parts(a):
                items: list[tuple[str, object]] = []
                for part in a.parts:
                    if isinstance(part, ir.Const) and isinstance(part.value, str):
                        items.append(("str", part.value))
                    elif isinstance(part, ir.FormatField) and part.value.type in CTYPE:
                        v = self.ev(part.value)
                        if part.precision is None:
                            if part.value.type is Type.I64 and self.rep(part.value) == TAGGED:
                                buf, n = self.sslot(), self.tmp("size_t")
                                self.emit(f"if (tpa_int_to_str({v}, &{buf}, &{n})) {self.fail()}")
                                items.append(("owned", (buf, n)))
                            else:
                                items.append((CTYPE[part.value.type], v))
                        else:
                            items.append(("fixed", (v, part.precision)))
                    else:
                        self.bad("aot/f-string", "f-string", "an f-string field has a form the AOT mode does not know")
                        return
                args.append(items)
            elif isinstance(a, ir.FString):
                # a str field, `!r`, or text that is not plain: the whole f-string is made first, as CPython makes it
                parts = self.fstring_parts(a)
                if parts is None:
                    return
                args.append([("pystr", self.join(parts))])
            elif isinstance(a, ir.DictViewStr):
                found = self.dict_of(a.dict, "the dict of a view printed")   # its repr made when print writes it
                if found is None:
                    return
                which = {"keys": 0, "values": 1, "items": 2}[a.view]
                args.append([("repr", f"tpa_dict_view_repr({found[0]}, {which}, @)")])
            elif isinstance(a, ir.DictStr) and a.value.type is Type.DICT_LIST:
                self.g.uses_str = self.g.uses_dict = True       # a list of dicts: evaluated here, its repr below
                args.append([("repr", f"tpa_dict_list_repr({self.ev(a.value)}, @)")])
            elif isinstance(a, ir.DictStr):
                # a container's repr is made when print writes it (CPython's print converts each argument then, after
                # every argument is evaluated): the dict is evaluated here, its repr below
                found = self.dict_of(a.value, "the dict printed")
                if found is None:
                    return
                args.append([("repr", f"tpa_dict_repr({found[0]}, @)")])
            elif isinstance(a, ir.ListStr):
                args.append([("liststr", a)])            # (a list name: nothing to evaluate before print writes it)
            elif a.type is Type.STR:
                args.append([("pystr", self.ev(a))])
            elif a.type in STR_LISTS:
                fn = "tpa_str_opt_list_repr" if a.type is Type.STR_OPT_LIST else (
                    "tpa_bytes_list_repr" if a.type is Type.BYTES_LIST else "tpa_str_list_repr")    # (#443 S2)
                args.append([("repr", f"{fn}({self.ev(a)}, @)")])
            elif a.type is Type.STR_OPT:
                args.append([("pystr", self.str_of(a, False))])
            elif a.type in CTYPE:
                v = self.ev(a)
                if a.type is Type.I64 and self.rep(a) == TAGGED:
                    args.append([("tagged", v)])
                else:
                    args.append([(CTYPE[a.type], v)])
            else:
                known = len(self.found)
                self.ev(a)                 # names the operation that made the object, when it can
                if len(self.found) == known:
                    self.bad("aot/print-arg", "print", "print takes ints, floats, bools and strs only")
                return
        sep = None if s.sep is None else self.str_value(s.sep, "print's sep")
        end = None if s.end is None else self.str_value(s.end, "print's end")
        fail = self.fail
        if self.g.threaded:
            # tier T1a: one print is never torn by another thread's: everything that can fail or allocate is made first, then the
            # output lock is held from the first piece to the newline (a failure inside gives it back first)
            for items in args:
                for j, (kind, val) in enumerate(items):
                    if kind == "repr":
                        items[j] = ("pystr", self.pstr(val))                          # type: ignore[arg-type]
                    elif kind == "liststr":
                        items[j] = ("pystr", self.ev(val))                            # type: ignore[arg-type]
            self.emit("tpa_out_lock();")
            fail = lambda: "{ tpa_out_unlock(); " + self.fail() + " }"                # noqa: E731
        for i, items in enumerate(args):
            if i:
                if sep is None:
                    self.emit("tpa_print_sep();")
                else:
                    self.emit(f"if (tpa_str_print({sep})) {fail()}")
            for kind, val in items:
                if kind == "str":
                    lit, n = _c_string(val)                              # type: ignore[arg-type]
                    self.emit(f"tpa_print_str({lit}, {n});")
                elif kind == "pystr":
                    self.emit(f"if (tpa_str_print({val})) {fail()}")
                elif kind == "repr":
                    self.emit(f"if (tpa_str_print({self.pstr(val)})) {fail()}")       # type: ignore[arg-type]
                elif kind == "liststr":
                    self.emit(f"if (tpa_str_print({self.ev(val)})) {fail()}")      # type: ignore[arg-type]
                elif kind == "int64_t":
                    self.emit(f"tpa_print_i64({val});")
                elif kind == "double":
                    self.emit(f"tpa_print_f64({val});")
                elif kind == "fixed":
                    v, prec = val                                        # type: ignore[misc]
                    self.emit(f"tpa_print_f64_fixed({v}, {prec});")
                elif kind == "tagged":
                    self.emit(f"if (tpa_print_int({val})) {fail()}")
                elif kind == "owned":
                    buf, n = val                                         # type: ignore[misc]
                    self.emit(f"tpa_print_str({buf}, {n});")
                    self.emit(f"free({buf});")
                    self.emit(f"{buf} = NULL;")
                else:
                    self.emit(f"tpa_print_bool({val});")
        if end is None:
            self.emit("tpa_print_end();")
        else:
            self.emit(f"if (tpa_str_print({end})) {fail()}")
        if s.flush:
            self.emit("fflush(stdout);")
        if self.g.threaded:
            self.emit("tpa_out_unlock();")

    def fstring_by_parts(self, f: ir.FString) -> bool:
        """May `print` write this f-string piece by piece (the form before tier S1)? Only when every part is plain
        text or a number or bool field without `!r`: then nothing in it can fail to encode."""
        for part in f.parts:
            if isinstance(part, ir.Const):
                if not (isinstance(part.value, str) and _plain_text(part.value)):
                    return False
            elif not (isinstance(part, ir.FormatField) and part.value.type in CTYPE and not part.repr):
                return False
        return True

    def st_ForStr(self, s: ir.ForStr) -> None:
        """`for var in value` over a str: the string is held for the loop, `var` takes each character in turn."""
        is_list = s.value.type in STR_LISTS
        held = self.tmp("tpa_str_list *" if is_list else "tpa_str *", "NULL")
        (self.strlist_slots if is_list else self.pystr_slots).append(held)
        v = self.ev(s.value)
        self.emit(f"{'tpa_str_list_set' if is_list else 'tpa_str_set'}(&{held}, {v});")
        k = self.tmp("int64_t")
        ch = self.tmp("tpa_str *", "NULL")
        self.emit(f"for ({k} = 0; {k} < {held}->len; {k}++) {{")
        self.depth += 1
        get = "tpa_str_list_get" if is_list else "tpa_str_index"
        self.emit(f"if ({get}({held}, {k}, &{ch})) {self.fail()}")
        self.emit(f"tpa_str_release(v_{mangle(s.var)});")
        self.emit(f"v_{mangle(s.var)} = {ch};")
        self.loop_prologue(s)
        self.stmts(s.body)
        self.depth -= 1
        self.emit("}")

    def st_If(self, s: ir.If) -> None:
        self.emit(f"if ({_unwrap(self.ev(s.cond))}) {{")
        self.block(s.then)
        if s.orelse:
            self.emit("} else {")
            self.block(s.orelse)
        self.emit("}")

    def list_loop(self, s: ir.While) -> tuple[str, str] | None:
        """Tier T1c: (list, index) when `s` is the lowering of `for v in xs` (`i = 0; while i < len(xs): v = xs[i]; ...`,
        frontend `for_list`) over a list another thread may reach: its step reads the length and the item under the
        list's lock in one call, as CPython's list iterator (a list shortened by another thread ends the loop, never an
        IndexError)."""
        c = s.cond
        if not self.g.threaded or not isinstance(c, ir.Compare) or c.op is not ir.CompareKind.LT \
                or not isinstance(c.left, ir.Local) or not s.body or not isinstance(s.body[0], ir.Assign):
            return None
        idx = c.left.name
        if isinstance(c.right, ir.Len):
            arr = c.right.array
        elif isinstance(c.right, ir.StrListLen) and isinstance(c.right.value, ir.Local):
            arr = c.right.value.name
        else:
            return None
        v = s.body[0].value
        if isinstance(v, (ir.Index, ir.ListRow)):
            same = v.array == arr and isinstance(v.index, ir.Local) and v.index.name == idx
        elif isinstance(v, ir.StrListIndex):
            same = isinstance(v.value, ir.Local) and v.value.name == arr and isinstance(v.index, ir.Local) \
                and v.index.name == idx
        else:
            same = False
        if not same or not self.shared_name(arr):
            return None
        t = self.types.get(arr)
        if t not in LIST and t not in STR_LISTS and t not in ir.LIST_LISTS:
            return None
        return arr, idx

    def loop_step(self, arr: str, idx: str, out: str) -> None:
        """The fused step of `list_loop`: `out` takes the item at `idx`, or the loop ends."""
        kind = "str" if self.types.get(arr) in STR_LISTS else self.kind(arr)
        self.g.shared_raw.add(kind)
        self.g.shared_ops.add((kind, "next"))
        self.g.uses_shared = True
        self.loop_next = None
        self.emit(f"if (!tpa_s_{kind}_next(v_{mangle(arr)}, v_{mangle(idx)}, &{out})) break;")

    def st_While(self, s: ir.While) -> None:
        fused = self.list_loop(s)
        if fused is not None:
            self.emit("for (;;) {")
            self.depth += 1
            self.loop_prologue(s)
            self.loop_next = fused
            self.stmts(s.body)
            self.loop_next = None
            self.depth -= 1
            self.emit("}")
            return
        c, pre = self.capture(lambda: self.ev(s.cond))
        if not pre:
            self.emit(f"while ({_unwrap(c)}) {{")
        else:
            self.emit("for (;;) {")
            self.lines.extend(pre)
            self.emit(f"    if (!({_unwrap(c)})) break;")
        self.depth += 1
        self.loop_prologue(s)
        self.stmts(s.body)
        self.depth -= 1
        self.emit("}")

    def st_ForRange(self, s: ir.ForRange) -> None:
        if self.types.get(s.var) is not Type.I64 or s.start.type is not Type.I64 or s.stop.type is not Type.I64:
            self.bad("aot/type", "range", "a range loop needs int bounds and an int variable")
            return
        if self.rep(s.start) == TAGGED or self.rep(s.stop) == TAGGED:
            self.for_range_tagged(s)
            return
        step = s.step.value
        ts, te = self.tmp("int64_t"), self.tmp("int64_t")
        tn, tk = self.tmp("uint64_t"), self.tmp("uint64_t")
        self.emit(f"{ts} = {self.ev(s.start)};")                     # range() evaluates its arguments once, in order
        self.emit(f"{te} = {self.ev(s.stop)};")
        mag = f"UINT64_C({abs(step)})"
        if step > 0:
            self.emit(f"if ({ts} < {te}) {{")
            self.emit(f"    {tn} = ((uint64_t){te} - (uint64_t){ts} - 1u) / {mag} + 1u;")
            sign = "+"
        else:
            self.emit(f"if ({ts} > {te}) {{")
            self.emit(f"    {tn} = ((uint64_t){ts} - (uint64_t){te} - 1u) / {mag} + 1u;")
            sign = "-"
        self.emit(f"    for ({tk} = 0; {tk} < {tn}; {tk}++) {{")
        value = f"(int64_t)((uint64_t){ts} {sign} {tk} * {mag})"
        if self.tagged_name(s.var):
            # RAW bounds but a TAGGED variable (the name is also assigned TAGGED values elsewhere)
            self.emit(f"        tpa_int_clear(&v_{mangle(s.var)});")
            self.emit(f"        if (tpa_int_from_i64({value}, &v_{mangle(s.var)})) {self.fail()}")
        else:
            self.emit(f"        v_{mangle(s.var)} = {value};")
        self.depth += 2
        self.loop_prologue(s)
        self.stmts(s.body)
        self.depth -= 2
        self.emit("    }")
        self.emit("}")

    def for_range_tagged(self, s: ir.ForRange) -> None:
        """`for var in range(start, stop, step)` with a TAGGED bound: exact for any bounds (a loop that leaves early
        from a range of 10**30 values runs the iterations it runs). range() evaluates its arguments once, in order, so
        both bounds are held in slots of their own (the body may assign the names they were read from); the counter
        is a third slot, advanced at the top of every iteration but the first, which is where `continue` goes."""
        if not self.tagged_name(s.var):
            self.bad("aot/type", "range", f"the loop variable `{s.var}` of a range with a TAGGED bound is RAW "
                     "(the representation did not converge)")
            return
        step = int(s.step.value)
        start = self.tagged(s.start)
        stop = self.tagged(s.stop)
        cur, end, nxt = self.tslot(), self.tslot(), self.tslot()
        first = self.tmp("int", "0")
        self.emit(f"tpa_int_set(&{cur}, {start});")
        self.emit(f"tpa_int_set(&{end}, {stop});")
        self.emit(f"{first} = 1;")
        if -(2**62) <= step < 2**62:
            stepv = f"tpa_int_small({_i64(step)})"
        else:
            stepv = self.tslot()
            self.emit(f"tpa_int_clear(&{stepv});")
            self.emit(f"if (tpa_int_from_i64({_i64(step)}, &{stepv})) {self.fail()}")
        test = "<" if step > 0 else ">"
        self.emit("for (;;) {")
        self.emit(f"    if ({first}) {{")
        self.emit(f"        {first} = 0;")
        self.emit("    } else {")
        self.emit(f"        tpa_int_clear(&{nxt});")
        self.emit(f"        if (tpa_int_add({cur}, {stepv}, &{nxt})) {self.fail()}")
        self.emit(f"        tpa_int_set(&{cur}, {nxt});")
        self.emit("    }")
        self.emit(f"    if (!(tpa_int_cmp({cur}, {end}) {test} 0)) break;")
        self.emit(f"    tpa_int_set(&v_{mangle(s.var)}, {cur});")
        self.depth += 1
        self.loop_prologue(s)
        self.stmts(s.body)
        self.depth -= 1
        self.emit("}")

    def st_Return(self, s: ir.Return) -> None:
        self.emit_discard(self.crossed("return"))       # tier S3c: a `return` in a `finally` block drops a pending one
        self.ret(s)

    def ret(self, s: ir.Return) -> None:
        returns = self.f.returns
        if s.value is None:
            if returns is not Type.NONE:
                self.bad("aot/type", "return", "a bare return in a function that returns a value")
            self.leave()
            return
        if returns is Type.OBJ and self.f.return_cls is not None:
            cls = self.f.return_cls
            mc = mangle(cls)
            if cls in self.g.del_set:
                slot = self.own_obj(s.value)             # PR-D1a: the caller gets the reference this slot holds
                if self.found:
                    return
                self.emit(f"*out = {slot};")
                if slot != "NULL":
                    self.emit(f"{slot} = NULL;")
                    self.dslots = [x for x in self.dslots if x[1] != slot]
                self.leave()
                return
            val = self.ev(s.value)
            if not self.no_region(s.value, "a return"):
                return
            if any(t == val for _, t in self.stmt_oslots[self.stmt_omark:]):
                # the value is the temporary a call or a constructor of this statement just filled: the caller takes
                # the reference the temporary holds (no retain here and no release at the cleanup point)
                self.emit(f"*out = {val}; {val} = NULL;")
                self.leave()
                return
            tmp = self.tmp(self.g.cls_ptr(cls), "NULL")
            self.emit(f"{tmp} = {val};")
            self.emit(f"tpa_cls_{mc}_retain({tmp});")
            self.emit(f"*out = {tmp};")
            self.leave()
            return
        if returns in LIST:
            x = self.g.ret_kind(self.f)
            if not self.kinds_agree(s.value, x, "return"):
                return
            self.bind_kind = x
            try:
                val, owned = self.list_value(s.value, returns)
            finally:
                self.bind_kind = None
            if not owned:
                self.emit(f"{lfn(x, 'retain')}({val});")   # the caller gets its own reference
            self.emit(f"*out = {val};")
            self.leave()
            return
        if returns is Type.OBJ_LIST and self.f.return_cls in self.g.del_set:
            slot = self.own_obj(s.value)                  # PR-D1c: the caller gets the reference this slot holds
            if self.found:
                return
            self.emit(f"*out = {slot};")
            if slot != "NULL":
                self.emit(f"{slot} = NULL;")
                self.dslots = [x for x in self.dslots if x[1] != slot]
            self.leave()
            return
        if returns is Type.OBJ_LIST:
            v = self.ev(s.value)
            self.emit(f"tpa_obj_list_retain({v});")
            self.emit(f"*out = {v};")
            self.leave()
            return
        if returns in (Type.DICT_LIST, *ir.LIST_LISTS):
            v = self.ev(s.value)
            self.emit(f"tpa_obj_list_retain({v});")                    # the caller gets its own reference
            self.emit(f"*out = {v};")
            self.leave()
            return
        if returns is Type.DICT:
            v = self.ev(s.value)
            self.emit(f"tpa_dict_retain({v});")                        # the caller gets its own reference
            self.emit(f"*out = {v};")
            self.leave()
            return
        if returns in STR_LISTS:
            v = self.ev(s.value)
            self.emit(f"tpa_str_list_retain({v});")
            self.emit(f"*out = {v};")
            self.leave()
            return
        if returns in (Type.STR, Type.STR_OPT, Type.BYTES):
            v = self.ev(s.value) if returns is Type.STR_OPT else self.str_value(s.value, "the return value")
            self.emit(f"tpa_str_retain({v});")                         # the caller gets its own reference
            self.emit(f"*out = {v};")
            self.leave()
            return
        if s.value.type is Type.NONE or returns is Type.NONE:
            self.ev(s.value)
            self.leave()
            return
        if s.value.type is not returns:
            self.bad("aot/type", "return", f"a {s.value.type.value} is returned from a function declared "
                     f"to return {returns.value}")
            return
        if returns is Type.I64 and self.g.reps.returns(self.f.name) == TAGGED:
            v = self.tagged(s.value)
            self.emit(f"tpa_int_retain({v});")                         # the caller gets its own reference
            self.emit(f"*out = {v};")
            self.leave()
            return
        v = self.ev(s.value)
        if returns is Type.I64 and self.rep(s.value) == TAGGED:
            self.bad("aot/type", "return", "a TAGGED int is returned from a RAW function (the representation did not "
                     "converge)")
            return
        self.emit(f"*out = {v};")
        self.leave()

    def st_ReturnTuple(self, s: ir.ReturnTuple) -> None:
        if self.in_fin_scope() and any(v.type not in (Type.F64, Type.BOOL) and not (
                v.type is Type.I64 and self.g.reps.element(self.f.name, i) != TAGGED) for i, v in enumerate(s.values)):
            for v in s.values:
                self.ev(v)
            self.bad("aot/finally-return", "return", "a tuple that holds a str, list, instance or big int is returned from a "
                     "`try` with a `finally` (or from its `finally` block); return a tuple of ints, floats and bools, or "
                     "move the return after the `try` statement")
            return
        kinds = self.g.tuple_kinds(self.f)
        if kinds is None or len(kinds) != len(s.values) or any(v.type is not k for v, k in zip(s.values, kinds)):
            for v in s.values:
                self.ev(v)
            self.bad("aot/type", "return", "a tuple of ints, floats and bools of one shape is returned")
            return
        vals = []
        for i, v in enumerate(s.values):
            if v.type in LIST:
                # #443 S2: an element list of a returned list of tuples, the list object itself
                x = self.g.tuple_list_kind(self.f, i, v.type)
                if isinstance(v, ir.Local) and not self.kinds_agree(v, x, f"element {i} of the returned tuple"):
                    return
                val, owned = self.list_value(v, v.type)
                vals.append(("" if owned else lfn(x, "retain"), val))
            elif v.type is Type.STR_LIST:
                if not isinstance(v, ir.Local):
                    self.bad("aot/type", "return", "a list[str] element of a returned tuple is a name")
                    return
                vals.append(("tpa_str_list_retain", self.ev(v)))
            elif v.type is Type.I64 and self.g.reps.element(self.f.name, i) == TAGGED:
                vals.append(("int", self.tagged(v)))
            elif v.type is Type.STR:
                vals.append(("str", self.str_value(v, f"element {i} of the returned tuple")))
            elif v.type is Type.OBJ:
                # #443 S2 step B: an instance element; the allocation analysis keeps it off a region (it escapes)
                cls = self.f.tuple_cls[i]
                if cls in self.g.del_set:
                    slot = self.own_obj(v)               # PR-D1c: the caller gets the reference this slot holds
                    if self.found:
                        return
                    vals.append(("move", slot))
                    continue
                val = self.ev(v)
                if cls is None or not self.no_region(v, f"element {i} of the returned tuple"):
                    return
                tmp = self.tmp(self.g.cls_ptr(cls), "NULL")
                self.emit(f"{tmp} = {val};")
                vals.append((f"tpa_cls_{mangle(cls)}_retain", tmp))
            else:
                vals.append(("", self.ev(v)))
        for i, (held, v) in enumerate(vals):     # (every value evaluated first: nothing is written on a failure)
            if held == "move":
                self.emit(f"*out{i} = {v}; {v} = NULL;")
                self.dslots = [x for x in self.dslots if x[1] != v]
                continue
            if held == "int":
                self.emit(f"tpa_int_retain({v});")
            elif held == "str":
                self.emit(f"tpa_str_retain({v});")                         # the caller gets its own reference
            elif held:
                self.emit(f"{held}({v});")                                 # #443 S2: a list, the caller's reference
            self.emit(f"*out{i} = {v};")
        self.leave()

    def st_Unpack(self, s: ir.Unpack) -> None:
        call = s.call
        callee = self.g.fns.get(call.function)
        if callee is None:
            self.bad("aot/call", call.function, f"the call of `{call.function}` has no AOT form")
            return
        kinds = self.g.tuple_kinds(callee)
        version = self.narrow_version(callee)           # aot/narrow.py: a tuple of scalars only
        if version is not None and (kinds is None or len(kinds) != len(s.targets) or any(k not in CTYPE for k in kinds)):
            version = None
        args = self.call_args(callee, call) if version is None else []
        if kinds is None or args is None or len(kinds) != len(s.targets):
            self.bad("aot/type", call.function, f"`{call.function}` does not return a tuple of {len(s.targets)} scalars")
            return
        outs = []
        for i, k in enumerate(kinds):
            if k in TUPLE_LISTS:
                # #443 S2: the callee writes a new reference to an element list; it moves into the target name
                t = self.tmp(self.g.out_ctype(callee, k, RAW, i).strip(), "NULL")
                self.emit(f"{t} = NULL;")
                outs.append((False, t))
            elif k is Type.I64 and self.g.reps.element(callee.name, i) == TAGGED:
                outs.append((True, self.tslot()))
            elif k is Type.STR:
                outs.append((False, self.pslot()))      # tier S2a: owns the element the callee writes (emptied now)
            elif k is Type.OBJ:
                # #443 S2 step B: the callee writes a new reference to an instance; it moves into the target name
                t = self.tmp(self.g.out_ctype(callee, k, RAW, i).strip(), "NULL")
                self.emit(f"{t} = NULL;")
                outs.append((False, t))
            else:
                outs.append((False, self.tmp(CTYPE[k])))
        for is_tagged, t in outs:
            if is_tagged:
                self.emit(f"tpa_int_clear(&{t});")
        if version is not None:
            thin = [k is Type.I64 and self.g.reps.element(version.name, i) == TAGGED for i, k in enumerate(kinds)]
            if not self.narrow_enter(callee, version, call, outs, thin):
                return
        else:
            self.emit(f"if (tpf_{mangle(call.function)}({', '.join(args + ['&' + t for _, t in outs])})) {self.fail()}")
        for i, (target, k, (is_tagged, t)) in enumerate(zip(s.targets, kinds, outs)):
            if self.types.get(target) is not k:
                self.bad("aot/type", target, f"`{target}` is not a {k.value}, which `{call.function}` returns there")
                continue
            if k is Type.OBJ:
                cls = callee.tuple_cls[i]
                if self.f.local_classes.get(target, (None,))[0] != cls or self.is_region_local(target) \
                        or self.is_virtual(target) or target in self.borrowed_locals:
                    self.bad("aot/type", target, f"`{target}` is not a heap local of class `{cls}`, which "
                             f"`{call.function}` returns there")
                    continue
                if cls in self.g.del_set:             # PR-D1c: the element is stored first, the old value released after
                    old = self.tmp(self.g.cls_ptr(cls), "NULL")       # type: ignore[arg-type]
                    self.emit(f"{old} = v_{mangle(target)}; v_{mangle(target)} = {t}; {t} = NULL;")
                    self.emit(f"tpa_cls_{mangle(cls)}_release({old});")
                    continue
                self.emit(f"tpa_cls_{mangle(cls)}_release(v_{mangle(target)});")      # type: ignore[arg-type]
                self.emit(f"v_{mangle(target)} = {t};")
                self.emit(f"{t} = NULL;")
                continue
            if k in TUPLE_LISTS:
                x = "str" if k is Type.STR_LIST else self.kind(target)
                if x != self.g.tuple_list_kind(callee, i, k):
                    self.bad("aot/type", target, f"the list `{target}` and element {i} of `{call.function}` differ in "
                             "kind (the representation did not converge)")
                    continue
                rel = "tpa_str_list_release" if k is Type.STR_LIST else lfn(x, "release")
                self.emit(f"{rel}(v_{mangle(target)});")
                self.emit(f"v_{mangle(target)} = {t};")
                self.emit(f"{t} = NULL;")
                continue
            if self.tagged_name(target):
                if is_tagged:
                    self.emit(f"tpa_int_set(&v_{mangle(target)}, {t});")
                else:
                    conv = self.tslot()
                    self.emit(f"tpa_int_clear(&{conv});")
                    self.emit(f"if (tpa_int_from_i64({t}, &{conv})) {self.fail()}")
                    self.emit(f"tpa_int_set(&v_{mangle(target)}, {conv});")
            elif is_tagged:
                self.bad("aot/type", target, f"a TAGGED int is unpacked into the RAW name `{target}` (the representation "
                         "did not converge)")
            elif k is Type.STR:
                self.emit(f"tpa_str_set(&v_{mangle(target)}, {t});")
            else:
                self.emit(f"v_{mangle(target)} = {t};")

    def st_Break(self, s: ir.Break) -> None:
        self.emit_discard(self.crossed("break"))
        self.jump("break")

    def st_Continue(self, s: ir.Continue) -> None:
        self.emit_discard(self.crossed("continue"))
        self.jump("continue")

    # -- the function

    def run(self) -> list[str] | None:
        f = self.f
        nat = self.g.native_body(f)               # tier T1a: a method of a native class is written by the emitter
        if nat is not None:
            return nat
        for p in f.params:
            ok = ((isinstance(p, ir.Param) and p.type in CTYPE and p.cls is None)
                  or (isinstance(p, ir.Param) and p.type in (Type.STR, *STR_LISTS, Type.STR_OPT, Type.BYTES, Type.OBJ_LIST,
                                                             Type.DICT, Type.DICT_LIST, *ir.LIST_LISTS))
                  or (isinstance(p, ir.Param) and p.type is Type.OBJ and p.cls is not None)
                  or (isinstance(p, ir.ArrayParam) and p.type in LIST and p.buffer is None))
            if not ok:
                self.bad("aot/type", getattr(p, "name", "?"), f"the parameter `{getattr(p, 'name', '?')}` is not an "
                         "int, float, bool, list[float], list[int] or compiled class")
        if f.returns not in CTYPE and f.returns not in LIST and f.returns is not Type.NONE \
                and f.returns not in (Type.STR, *STR_LISTS, Type.STR_OPT, Type.BYTES, Type.OBJ_LIST, Type.DICT, Type.DICT_LIST,
                                      *ir.LIST_LISTS) \
                and not (f.returns is Type.OBJ and f.return_cls is not None) \
                and self.g.tuple_kinds(f) is None:
            self.bad("aot/type", f.name, f"the return type {f.returns.value} is outside the AOT mode (int, float, "
                     "bool, None, list[float], list[int], compiled class and a tuple of ints, floats and bools)")
        for p in f.entry_globals:
            self.bad("aot/global", p.name, f"the module global `{p.name}` is read at entry, which has no AOT form")
        if self.g.del_set:
            # tier S3e: a manager (or `as` value) a `with` holds in a hidden local is emptied right after `__exit__`, where
            # CPython pops it from its stack (the `del` aotwith.py writes); a hidden value with no such point is refused
            dropped = {n.target for st in f.body for n, _ in rep_mod.walk_stmts(st) if isinstance(n, ir.Assign) and n.unbind}
            held = [(name, c) for name, (c, _) in f.local_classes.items() if c in self.g.del_set]
            held += [(name, c) for name, c in f.list_classes.items() if c in self.g.del_set]
            for name, c in held:
                if name.startswith(HIDDEN_WITH) and name not in dropped:
                    self.bad("aot/with-del", c, f"the `as` value of class `{c}` (which has or holds an object with "
                             "`__del__`) held for a target that is not a name would be released at the end of the function, "
                             "not at its store as in CPython")
            for kinds in [f.return_kinds, *(p.kinds for p in f.params if isinstance(p, ir.Param) and p.type is Type.DICT)]:
                if (c := self.g.del_dict(kinds)) is not None:
                    self.bad("aot/del-container-op", "dict", f"a dict of `{c}`, whose instances are referenced weakly, as a parameter or a "
                             "result: hand over the object that holds it")
        for name, t in f.locals.items():
            if t in (Type.STR, *STR_LISTS, Type.STR_OPT, Type.BYTES):
                self.g.uses_str = True
            elif t is Type.OBJ_LIST:
                pass                                                     # tier S2a
            elif t in (Type.DICT, Type.DICT_LIST, *ir.LIST_LISTS):
                self.g.uses_str = self.g.uses_dict = True                # tier S2b
            elif t not in LIST and not (t is Type.OBJ and name in f.local_classes):
                self.ctype(t, name)
        owned = [p for p in f.params if self.g.owned_param(f, p)]
        for p in owned:                      # a TAGGED, class or str parameter the body assigns: work on an owned copy
            if isinstance(p, ir.Param) and p.type in (Type.STR, Type.STR_OPT, Type.BYTES):
                self.emit(f"tpa_str_set(&v_{mangle(p.name)}, pv_{mangle(p.name)});")
            elif isinstance(p, ir.Param) and p.type in STR_LISTS:
                self.emit(f"tpa_str_list_set(&v_{mangle(p.name)}, pv_{mangle(p.name)});")
            elif isinstance(p, ir.Param) and p.type is Type.OBJ_LIST:
                self.emit(f"tpa_obj_list_set(&v_{mangle(p.name)}, pv_{mangle(p.name)});")
            elif isinstance(p, ir.Param) and p.type is Type.DICT:
                self.emit(f"tpa_dict_set(&v_{mangle(p.name)}, pv_{mangle(p.name)});")
            elif isinstance(p, ir.Param) and p.type in (Type.DICT_LIST, *ir.LIST_LISTS):
                self.emit(f"tpa_obj_list_set(&v_{mangle(p.name)}, pv_{mangle(p.name)});")
            elif isinstance(p, ir.Param) and p.type is Type.OBJ and p.cls is not None:
                mc = mangle(p.cls)
                self.emit(f"v_{mangle(p.name)} = pv_{mangle(p.name)};")
                self.emit(f"tpa_cls_{mc}_retain(v_{mangle(p.name)});")
            else:
                self.emit(f"tpa_int_set(&v_{mangle(p.name)}, pv_{mangle(p.name)});")     # type: ignore[union-attr]
        self.stmts(f.body)
        del_rel = self.del_releases()
        if self.found:
            return None
        decls = []
        releases = []
        for p in owned:
            if isinstance(p, ir.Param) and p.type in (Type.STR, Type.STR_OPT, Type.BYTES):
                decls.append(f"    tpa_str *v_{mangle(p.name)} TPA_UNUSED = NULL;")
                releases.append(f"    tpa_str_release(v_{mangle(p.name)});")
            elif isinstance(p, ir.Param) and p.type in STR_LISTS:
                decls.append(f"    tpa_str_list *v_{mangle(p.name)} TPA_UNUSED = NULL;")
                releases.append(f"    tpa_str_list_release(v_{mangle(p.name)});")
            elif isinstance(p, ir.Param) and p.type is Type.OBJ_LIST:
                decls.append(f"    tpa_obj_list *v_{mangle(p.name)} TPA_UNUSED = NULL;")
                releases.append(f"    tpa_obj_list_release(v_{mangle(p.name)});")
            elif isinstance(p, ir.Param) and p.type is Type.DICT:
                decls.append(f"    tpa_dict *v_{mangle(p.name)} TPA_UNUSED = NULL;")
                releases.append(f"    tpa_dict_release(v_{mangle(p.name)});")
            elif isinstance(p, ir.Param) and p.type in (Type.DICT_LIST, *ir.LIST_LISTS):
                decls.append(f"    tpa_obj_list *v_{mangle(p.name)} TPA_UNUSED = NULL;")
                releases.append(f"    tpa_obj_list_release(v_{mangle(p.name)});")
            elif isinstance(p, ir.Param) and p.type is Type.OBJ and p.cls is not None:
                mc = mangle(p.cls)
                decls.append(f"    tpa_cls_{mc} *v_{mangle(p.name)} TPA_UNUSED = NULL;")
                releases.append(f"    tpa_cls_{mc}_release(v_{mangle(p.name)});")
            else:
                decls.append(f"    tpa_int v_{mangle(p.name)} TPA_UNUSED = TPA_INT_ZERO;")        # type: ignore[union-attr]
                releases.append(f"    tpa_int_release(v_{mangle(p.name)});")                       # type: ignore[union-attr]
        for name, t in f.locals.items():
            if t in (Type.STR, Type.STR_OPT, Type.BYTES):
                decls.append(f"    tpa_str *v_{mangle(name)} TPA_UNUSED = NULL;")
                releases.append(f"    tpa_str_release(v_{mangle(name)});")
                continue
            if t in STR_LISTS:
                decls.append(f"    tpa_str_list *v_{mangle(name)} TPA_UNUSED = NULL;")
                releases.append(f"    tpa_str_list_release(v_{mangle(name)});")
                continue
            if t is Type.OBJ_LIST:
                decls.append(f"    tpa_obj_list *v_{mangle(name)} TPA_UNUSED = NULL;")
                if f.list_classes.get(name) not in self.g.del_set or self.hidden_list(name):   # (PR-D1c: a list of DelSet items goes in slot order)
                    releases.append(f"    tpa_obj_list_release(v_{mangle(name)});")
                continue
            if t is Type.DICT:
                decls.append(f"    tpa_dict *v_{mangle(name)} TPA_UNUSED = NULL;")
                if self.g.del_dict(f.dict_kinds.get(name)) is None:                 # (#735: else it goes in slot order)
                    releases.append(f"    tpa_dict_release(v_{mangle(name)});")
                continue
            if t in (Type.DICT_LIST, *ir.LIST_LISTS):
                decls.append(f"    tpa_obj_list *v_{mangle(name)} TPA_UNUSED = NULL;")
                releases.append(f"    tpa_obj_list_release(v_{mangle(name)});")
                continue
            if t in LIST:
                kind = self.kind(name)
                decls.append(f"    {list_ptr(kind)}v_{mangle(name)} TPA_UNUSED = NULL;")
                releases.append(f"    {lfn(kind, 'release')}(v_{mangle(name)});")
            elif t is Type.OBJ and name in f.local_classes:
                cls = f.local_classes[name][0]
                if self.is_virtual(name):
                    decl = self.g.cls_analysis.classes.get(cls)
                    if decl is not None:
                        for fd in decl.field_decls:
                            vf = self.vfield(name, fd.name)
                            if fd.type in (Type.F64, Type.BOOL):
                                decls.append(f"    {CTYPE[fd.type]} {vf} TPA_UNUSED = 0;")
                            elif fd.type is Type.I64:
                                if self.g.reps.field(cls, fd.name) == TAGGED:
                                    decls.append(f"    tpa_int {vf} TPA_UNUSED = TPA_INT_ZERO;")
                                    releases.append(f"    tpa_int_release({vf});")
                                else:
                                    decls.append(f"    int64_t {vf} TPA_UNUSED = 0;")
                            elif fd.type in LIST:
                                kind = "f64" if fd.type is Type.F64_ARRAY else (
                                    "int" if self.g.reps.field_list_big(cls, fd.name) else "i64")
                                decls.append(f"    {list_ptr(kind)}{vf} TPA_UNUSED = NULL;")
                                releases.append(f"    {lfn(kind, 'release')}({vf});")
                            elif fd.type in (Type.STR, Type.STR_OPT, Type.BYTES):
                                decls.append(f"    tpa_str *{vf} TPA_UNUSED = NULL;")
                                releases.append(f"    tpa_str_release({vf});")
                            elif fd.type is Type.OBJ_LIST:
                                decls.append(f"    tpa_obj_list *{vf} TPA_UNUSED = NULL;")
                                releases.append(f"    tpa_obj_list_release({vf});")
                            else:
                                assert fd.cls is not None
                                fmc = mangle(fd.cls)
                                decls.append(f"    tpa_cls_{fmc} *{vf} TPA_UNUSED = NULL;")
                                releases.append(f"    tpa_cls_{fmc}_release({vf});")
                elif self.is_region_local(name):
                    decls.append(f"    {self.reg_ptr(cls)}v_{mangle(name)} TPA_UNUSED = NULL;")     # never counted
                else:
                    mc = mangle(cls)
                    decls.append(f"    tpa_cls_{mc} *v_{mangle(name)} TPA_UNUSED = NULL;")
                    if name not in self.borrowed_locals and cls not in self.g.del_set:
                        releases.append(f"    tpa_cls_{mc}_release(v_{mangle(name)});")
            elif self.tagged_name(name):
                decls.append(f"    tpa_int v_{mangle(name)} TPA_UNUSED = TPA_INT_ZERO;")
                releases.append(f"    tpa_int_release(v_{mangle(name)});")
            else:
                decls.append(f"    {CTYPE[t]} v_{mangle(name)} TPA_UNUSED = 0;")
        for ct, n, init in self.temps:
            decls.append(f"    {ct} {n} TPA_UNUSED = {init};")
        for n in self.tagged_slots:
            releases.append(f"    tpa_int_release({n});")
        for n in self.str_slots:
            releases.append(f"    free({n});")
        for n in self.pystr_slots:
            releases.append(f"    tpa_str_release({n});")
        for n in self.excobj_slots:
            releases.append(f"    tpa_exc_obj_release({n});")
        for n in self.strlist_slots:
            releases.append(f"    tpa_str_list_release({n});")
        for n in self.objlist_slots:
            releases.append(f"    tpa_obj_list_release({n});")
        for n in self.dictiter_slots:
            releases.append(f"    tpa_dict_iter_end(&{n});")
        for n in self.dict_slots:
            releases.append(f"    tpa_dict_release({n});")
        for n in self.dtup_slots:
            releases.append(f"    tpa_dtup_release({n});")
        for cls, n in self.obj_slots:
            releases.append(f"    tpa_cls_{mangle(cls)}_release({n});")
        for kind, n in self.list_slots:
            releases.append(f"    {lfn(kind, 'release')}({n});")
        for cls in sorted(self.regions):
            # PR-O2b: one region per (function, class), freed once here on every exit (the heap references its
            # objects own are released first, by the class's walk); a per-iteration region is also reset at the
            # top of each iteration of its loop (`loop_prologue`)
            decls.append(f"    tpa_region {self.region_var(cls)} TPA_UNUSED = TPA_REGION_INIT;")
            releases.append(f"    {self.g.region_struct(f.name, cls)}_free(&{self.region_var(cls)});")
        tail = ["tp_cleanup:"] if self.cleanup_used else []
        return [self.g.signature(f), "{", "    int rc = 0;", *decls, *self.lines, *tail, *del_rel, *releases, "    return rc;", "}"]

    def main_globals_unbound(self, names: list[str]) -> bool:
        """PR-D1d: the shutdown rule (design 6.3.4, rule 9). A name of the entry's main guard is a module global, and CPython
        releases the globals still bound at the end at interpreter shutdown, in no defined order. So each global that holds
        an instance of a class in DelSet (or a list of them) must be unbound, by a top-level `del NAME` or `NAME = None`,
        after the last statement that binds it; and where the entry can fail (an uncaught exception or `sys.exit` releases
        the frames it kept first, then the globals) at most one may be bound. True when the rule holds (else the findings
        are `aot/del-global`)."""
        want = set(names)
        bound: dict[str, int | None] = {}            # bound global -> the statement that last bound it
        ok = True

        def unbinds(n: ir.Stmt) -> bool:
            return n.unbind or (isinstance(n.value, ir.Const) and n.value.value is None)    # type: ignore[attr-defined]
        for s, cur, can_fail in self.top:
            inside: dict[str, int | None] = {}
            if isinstance(s, ir.Assign):
                pass
            else:
                for n in rep_mod.walk(s):
                    if isinstance(n, ir.Assign) and n.target in want and not unbinds(n):
                        inside[n.target] = cur
            alive = set(bound) | set(inside)
            if can_fail and len(alive) > 1 and ok:
                self.cur = cur
                shown = ", ".join(f"`{x}`" for x in sorted(alive))
                self.bad("aot/del-global", sorted(alive)[0], f"the module globals {shown} hold instances of a class with a "
                         "finalizer while this statement can fail: an uncaught exception or `sys.exit` would leave both to "
                         "interpreter shutdown, which finalises them in no defined order (unbind one first)")
                ok = False
            if isinstance(s, ir.Assign) and s.target in want:
                if unbinds(s):
                    bound.pop(s.target, None)
                else:
                    bound[s.target] = cur
            bound.update(inside)
        for name, cur in bound.items():
            self.cur = cur
            self.bad("aot/del-global", name, f"the module global `{name}` holds an instance of a class with a finalizer "
                     "at the end of the main guard, where CPython finalises it at interpreter shutdown in no defined "
                     f"order: unbind it with a top-level `del {name}` (or `{name} = None`) after its last binding")
            ok = False
        return ok

    def del_releases(self) -> list[str]:
        """PR-D1a: the release of the names that hold a DelSet instance at function exit: the last name first and the
        parameters last, the reverse of CPython's `co_varnames` (read from CPython itself, `delplan`)."""
        f = self.f
        if not self.g.del_set:
            return []
        names = self.del_names()
        if not names:
            return []
        if f.name == MAIN:
            # (a hidden `with` local is no global of CPython's: it is emptied right after `__exit__`)
            if not self.main_globals_unbound([n for n, _ in names if not n.startswith(HIDDEN_WITH)]):
                return []
            order = [n for n, _ in names]        # (at most one is bound where the entry can fail: the order is moot)
        else:
            order = self.g.del_slots(f)
        missing = [n for n, _ in names if order is None or n not in order]
        if missing:
            node = self.g.bodies.get(f.name)
            if isinstance(node, ast.FunctionDef) and any(isinstance(n, (ast.ListComp, ast.SetComp, ast.DictComp,
                                                                         ast.GeneratorExp)) for n in ast.walk(node)):
                self.bad("aot/del-container-op", missing[0], "a comprehension over a container of a class with a "
                         "finalizer: the release order of its hidden iteration state is not measured")
                return []
            if re.fullmatch(r"\w+__\d+", missing[0]):
                self.bad("aot/del-container-op", missing[0], "a tuple held in a name, with a member of a class with a "
                         "finalizer: only `a, b = f()` of a returned tuple is supported")
                return []
            self.bad("aot/del-slot-order", missing[0], f"the slot order of `{missing[0]}` is not known (it is not one of "
                     "CPython's `co_varnames` of the function)")
            return []
        names.sort(key=lambda x: -order.index(x[0]))                       # type: ignore[union-attr]
        normal = [f"        {self.drel(c)}(v_{mangle(n)});" for n, c in names]
        if f.name == MAIN:
            normal = []           # PR-D1d: `main_globals_unbound` proved every global unbound at the end; nothing is left
        if self.fgv is not None:
            normal.append(f"        tpa_fgroup_release({self.fgv}); {self.fgv} = NULL;")
        if not self.cleanup_used:
            return [x[4:] for x in normal]                       # no failure can reach the cleanup: nothing to keep
        # PR-D1b: leaving by a failure, the frame stays alive with the exception (a traceback holds it): the slots move, in
        # release order, into a frame group on the pending exception; a normal exit releases them
        failing = ["    if (rc != 0) {"]
        if self.fgv is not None:
            failing.append(f"        tpa_fgroup *tp_fg = {self.fgv} != NULL ? {self.fgv} : tpa_fgroup_new();")
            failing.append(f"        {self.fgv} = NULL;")
        else:
            failing.append("        tpa_fgroup *tp_fg = tpa_fgroup_new();")
        for n, c in names:
            rv = self.drel(c) + "_v"
            failing.append(f"        if (v_{mangle(n)} != NULL) {{ tpa_fgroup_add(tp_fg, v_{mangle(n)}, {rv}); "
                           f"v_{mangle(n)} = NULL; }}")
        failing.append("        tpa_keep_frame(tp_fg);")
        failing.append("    } else {")
        return failing + normal + ["    }"]


# --- the module ----------------------------------------------------------------------------------

# Issue #464: turn floating-point contraction off in the generated C itself (not only by compiler flags),
# so `--emit-c` or an external build without aot/cc.py flags still computes CPython's floats.
FP_CONTRACT_PRAGMA: tuple[str, ...] = (
    "#if defined(__clang__)",
    "#pragma STDC FP_CONTRACT OFF",
    "#elif defined(__GNUC__)",
    "#pragma STDC FP_CONTRACT OFF",
    '#pragma GCC optimize("fp-contract=off")',
    "#elif defined(_MSC_VER)",
    "#pragma float_control(precise, on)",
    "#pragma fp_contract(off)",
    "#else",
    "#pragma STDC FP_CONTRACT OFF",
    "#endif",
)


def exc_names_defs(module: ir.Module, qualifier: str) -> list[str]:
    """Tier S3d: the names of the user exception classes by class id (`tp_aot.h` reads them): `TPA_EXC_USER_NAMES` the bare
    names (`type(e).__name__`, `repr(e)`) and `TPA_EXC_USER_QUALS` CPython's qualified names (the uncaught line and a
    library's `last_error`: a class of the entry module is bare, a class of an imported module is `module.Class`)."""
    named = {c.exc_id: c.name for c in module.classes if c.is_exc and c.exc_id > 0}
    if not named:
        return []
    q = (qualifier + ".") if qualifier else ""
    ids = range(min(named), max(named) + 1)
    first = min(named)
    assert first == 19, first                      # the ids after the 18 built-ins (aotexc.CLASSES)

    def bare(i: int) -> str:
        n = named.get(i, "SystemError")
        return QUEUE_EXC_NAMES[n][0] if n in QUEUE_EXC_NAMES else link.shown(n, qualified=False)

    def qual(i: int) -> str:                       # (tier T1d: `queue.Empty` is `_queue.Empty`, the others `queue.X`)
        n = named.get(i, "SystemError")
        original = link.shown(n)                   # (#699: a class of an imported module, already `module.Class`)
        return QUEUE_EXC_NAMES[n][1] if n in QUEUE_EXC_NAMES else original if original != n else q + n
    return ["#define TPA_EXC_USER_NAMES " + ", ".join(f'"{bare(i)}"' for i in ids),
            "#define TPA_EXC_USER_QUALS " + ", ".join(f'"{qual(i)}"' for i in ids)]


def extern_declarations(g: _Gen) -> list[str]:
    """The functions of native libraries that the functions of `g` call."""
    # (two functions may call one symbol; MSVC's form is a definition, which stands once)
    foreign = list(dict.fromkeys(d for f in g.fns.values() if _extern_call(f) is not None for d in _extern_declaration(f)))
    return foreign and ["#define TPA_LABEL_(prefix, name) #prefix #name", "#define TPA_LABEL__(prefix, name) TPA_LABEL_(prefix, name)",
                        "#define TPA_LABEL(name) TPA_LABEL__(__USER_LABEL_PREFIX__, name)", *foreign]


def once(g: _Gen, f: ir.Function, text: list[str]) -> list[str]:
    """#443: the function that makes a module-level list (modlists.py) runs its body at the first call; later ones give the
    same list. With threads two first calls may both make one, and the one that stores it second drops its own."""
    if not f.name.startswith(MODULE_LIST):
        return text
    name, head = f"tpf_{mangle(f.name)}", g.signature(f)
    k = next(i for i, x in enumerate(text) if x.startswith(head))
    kind = head.partition("(")[2].removesuffix("**out)").strip()          # tpa_str_list, tpa_obj_list, tpa_<kind>_list
    op = "tpa_int_list" if kind == "tpa_int_list" else kind if kind in ("tpa_str_list", "tpa_obj_list") else kind[:-len("_list")]
    return [*text[:k], text[k].replace(f"{name}(", f"{name}__make("), *text[k + 1:], "", head, "{",
            f"    static TPA_ONCE_T({kind}) list_;",
            f"    {kind} *l = TPA_ONCE_GET({kind}, list_);",
            "    if (l == NULL) {",
            f"        if ({name}__make(&l)) return -1;",
            f"        if (!TPA_ONCE_SET({kind}, list_, l)) {{",
            f"            {op}_release(l);",
            f"            l = TPA_ONCE_GET({kind}, list_);",
            "        }",
            "    }",
            f"    {op}_retain(l);",
            "    *out = l;",
            "    return 0;",
            "}"]


def emit(module: ir.Module, program: Program, *, strict_int: bool = False,
         alloc_plan: AllocPlan | None = None) -> tuple[str | None, list[Finding]]:
    """The C text of the module and no findings, or None and the findings (every finding of every
    function). `strict_int`: no TAGGED int, an operation that is not proved is the finding `aot/int-unproven`."""
    g = _Gen(module, program, strict_int, alloc_plan=alloc_plan)
    bodies: list[list[str]] = []
    for f in g.fns.values():
        fn = _Fn(g, f)
        text = fn.run()
        g.findings.extend(fn.found)
        if text is not None:
            bodies.append(once(g, f, text))
    if MAIN not in g.fns:
        return None, g.findings or [Finding(program.rel, 1, "error", None, "aot/entry", "__main__",
                                            "the `__main__` block was not compiled", None)]
    g.findings.extend(g.thread_carrier_findings())          # tier T1a: what may cross to a thread
    if g.findings:
        return None, g.findings
    class_decls = g.emit_class_decls() + g.emit_region_decls() + g.obj_list_wrappers()     # (wrappers: tier S2a)
    class_ctors = g.emit_class_ctors()
    prototypes = [g.prototype(f) for f in g.fns.values()]
    body_text = "\n".join(class_decls + prototypes + class_ctors + [line for b in bodies for line in b])
    out = [
        "/* Generated by typedpython.aot (SPEC N-17, #448). No interpreter header, no interpreter API. */",
        # tier S2a: a list kind whose length the program changes takes the growable layout (none: the C as before)
        *[f"#define TPA_GROW_{k.upper()} 1" for k in g.grown_kinds()],
        *(["#define TPA_THREADS 1"] if g.threaded else []),          # tier T1a: a program that starts a thread counts atomically
        *(["#define TPA_SHARED 1"] if g.threaded and g.uses_shared else []),      # tier T1b: stripe locks and field atomics
        *exc_names_defs(module, ""),
        '#include "tp_aot.h"',
    ]
    if any(c.is_exc for c in module.classes) or g.native:
        g.uses_str = True                         # tier S3d: the hidden `text` field of an exception object is a str
        #                                           (tier T1a: a thread's report and `sys.exit`'s record use the str runtime)
    if needs_int_runtime(body_text) or g.uses_str:
        out.append('#include "tp_aot_int.h"')
    if g.uses_str:
        out += unicode_mod.tables_c(g.ucd)           # tier S1b: the tables the str methods read, from this interpreter
        out.append('#include "tp_aot_str.h"')        # tier S1: only a program with a str value links the str runtime
    if g.uses_dict:
        out.append('#include "tp_aot_dict.h"')       # tier S2b: only a program with a dict links the dict runtime
    gc = bool(g.cls_analysis.cyclic_classes)
    if gc:
        out.append('#include "tp_aot_gc.h"')      # PR-O2c: only a program with a cyclic-capable class links the collector
    if set(g.native.values()) - {aotweak.NATIVE} or g.extern_locks:
        out.append('#include "tp_aot_thread.h"')   # (only a program with a Thread or a Lock links it)
    out += ["", *FP_CONTRACT_PRAGMA, ""]
    out += g.emit_str_lits()
    out += class_decls
    out += extern_declarations(g)
    out += [f"static tpa_lock *{lock};" for lock in g.extern_locks.values()]
    out += prototypes
    out.append("")
    out += class_ctors
    out += g.shared_helpers()                      # tier T1b: the locked operations of a shared raw list
    out += g.thread_trampolines()
    for b in bodies:
        out += [*b, ""]
    if g.argv_int:
        # `int(sys.argv[i])` must see every argument exactly: on Windows the arguments arrive as UTF-16 (`wmain`), and
        # anywhere else as the bytes of the command line (decoded as the reference decodes them, tp_aot_int.h)
        head = [
            "#if defined(_WIN32)",
            "#if defined(_MSC_VER)",
            "int wmain(int argc, wchar_t **argv)",
            "#else",
            '#error "int(sys.argv[i]) needs the program arguments as UTF-16: build with MSVC or clang-cl on Windows"',
            "#endif",
            "#else",
            "int main(int argc, char **argv)",
            "#endif",
            "{",
            "    int rc;",
            "    tpa_argc = argc;",
            "#if defined(_WIN32)",
            "    tpa_wargv = argv;",
            "#else",
            "    tpa_argv = argv;",
            "#endif",
        ]
    else:
        head = [
            "int main(int argc, char **argv)",
            "{",
            "    int rc;",
            "    tpa_argc = argc;",
            "    tpa_argv = argv;",
        ]
    out += head
    out += [
        "    setvbuf(stdout, NULL, _IOFBF, 1 << 16);",
    ]
    if g.threaded:
        # tier T1a: a SystemExit that left `__main__` is the status (after the threads are waited for); an uncaught
        # exception is reported first, as CPython does before `threading._shutdown`; daemons are not waited for, and when
        # one ever started the exit does not collect cycles (it may hold objects)
        out.append("    int status = 0;")
        for lock in g.extern_locks.values():
            out += [f"    if (({lock} = tpa_lock_new(1)) == NULL) {{", "        abort();", "    }"]
        if gc:
            out.append("    tpa_thread_exit_hook = tpa_gc_exit;            /* a worker collects the cycles it made */")
        out += [f"    rc = tpf_{mangle(MAIN)}();",
                "    if (rc != 0) {",
                "        status = tpa_exc.kind == TPA_SystemExit ? tpa_thread_exit_status() : tpa_report_uncaught();",
                "    }",
                "    tpa_threads_shutdown();"]
        if gc:
            out += ["    if (!tpa_threads_daemons()) {",
                    "        tpa_gc_exit();",
                    "    }"]
        out += ["    fflush(stdout);", "    fflush(stderr);", "    return status;", "}", ""]
        return "\n".join(out), []
    if gc:
        out.append("    tpa_exit_hook = tpa_gc_exit;")  # sys.exit collects the cycles alive too (REVIEW-503 note 2)
    out += [
        f"    rc = tpf_{mangle(MAIN)}();",
    ]
    if gc:
        out.append("    tpa_gc_exit();")          # every frame has released its locals: the cycles that remain are freed
    out += ["    if (rc != 0) {"]
    if g.unwind_exit:                            # tier S3c: a SystemExit that left `__main__` is the exit status
        out += ["        if (tpa_exc.kind == TPA_SystemExit) {",
                "            tpa_exit_hook = NULL;       /* the collection above is the exit hook's */",
                "            tpa_exit_pending();",
                "        }"]
    if g.del_set:
        # PR-D1b: the exception is printed, then the frames it kept are released (their `__del__` runs), then the program ends
        out += ["        {",
                "            int status = tpa_report_uncaught();",
                "            tpa_keep_free_uncaught();",
                "            tpa_exc_clear();",
                "            fflush(stdout);",
                "            return status;",
                "        }"]
    else:
        out += ["        return tpa_report_uncaught();"]
    out += [
        "    }",
        "    fflush(stdout);",
        "    return 0;",
        "}",
        "",
    ]
    return "\n".join(out), []


def emit_functions(module: ir.Module, program: Program, names: set[str], *, strict_int: bool = False
                   ) -> tuple[_Gen, list[list[str]], list[Finding]]:
    """The library's share of the emitter (#455; agent proposal, not owner-confirmed): only the functions named
    in `names` (the exports and what they reach) are emitted, each as the same `static int tpf_<name>(...)` an
    executable has, and there is no entry. The representation of the ints is decided over those functions alone (a
    function nothing reachable calls has no say). Returns the generator (its `fns` are the emitted functions), the
    function bodies, and every finding of those functions."""
    reachable = dataclasses.replace(module, functions=tuple(f for f in module.functions if f.name in names))
    g = _Gen(reachable, program, strict_int)
    g.library = True                    # ABI version 5: a list of str's keyed sort goes through its pin
    if any(c.is_exc for c in module.classes):
        g.uses_str = True               # tier S3d: the hidden `text` field of an exception object is a str
    bodies: list[list[str]] = []
    for f in g.fns.values():
        fn = _Fn(g, f)
        text = fn.run()
        g.findings.extend(fn.found)
        if text is not None:
            bodies.append(once(g, f, text))
    return g, bodies, g.findings
