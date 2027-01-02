"""TypedPython C back end: `ir.Module` -> one C source file (a CPython extension, PEP 489).

The contract is `ir.py`; this file implements each node exactly as its docstring says, and reaches
anything with Python semantics only through the runtime helpers of `runtime/API.md`
(`tp_runtime.h`). What the generated file contains:

Module shape (ir.py "Module shape"). Multi-phase init. The exec slot runs the module's ORIGINAL
source (read at build time and embedded as a C string literal, compiled with its own path as the
filename) in the extension module's own dict, so every name, class and global is the interpreted
one. It then stores each compiled function's interpreted original in `__typedpython_interpreted__`
(a dict), sets `__typedpython_deopts__ = 0`, and replaces the global `f` with a C function
(METH_FASTCALL | METH_KEYWORDS) bound to the module.

Per function `f`:
  `static int tp_impl_f(PyObject *tp_module, <params>, <ret> *tp_out)` returns 0 ok, 1 deopt,
  -1 error. Scalars are passed by value, OBJ params borrowed (the impl takes its own reference),
  array params as `tp_*_array *`.
  `tp_wrap_f` is the Python-visible function: wrong arity or any keyword -> the interpreted
  function (CPython raises its own TypeError); entry guards (exact scalar types through
  tp_unbox_*, the array aliasing guard tp_any_same, then tp_*_array_enter); the impl; then
  tp_*_array_exit on every path (ok, error, deopt) before returning or redoing. A deopt (failed
  guard, or the impl's 1 in a pure function) increments `__typedpython_deopts__` and calls
  `__typedpython_interpreted__[f]` with the original arguments.

Free-threaded CPython 3.15t (issue #159; runtime/API.md "Free-threaded CPython" holds the table of
every piece of shared state). The module slots declare `{Py_mod_gil, Py_MOD_GIL_NOT_USED}` (under
`#ifdef Py_GIL_DISABLED`), so importing it keeps the GIL off. In `tp_wrap_f`, a function with list
parameters holds the lists' critical section (`tp_cs_begin`, one list or two) from before the first
copy-in to after the last write-back: `tp_cs_end` is part of the same `exits` that run the
write-back on every path (ok, error, deopt, the last before the interpreted redo), and is a no-op on
a path that left before locking. Every StoreIndex into a list parameter is `tp_*_array_st` (#391):
on a free-threaded build it also stores into the list at once, so element reads of other threads,
which take no lock, see the stores in program order; a parallel region's worker only marks its slots
and the caller writes them through after the join (`_emit_region`). More than two list parameters
are never copied in (CPython has no three-object critical section): with three or more (#255,
`ir.direct_lists`) the lists are not copied, every Index is `tp_list_ld_*` (`PyList_GetItemRef` in
program order), every Len the current length, and no lock is taken; in a pure function an element
of another type deopts. In a function with an effect (`ir.direct_writer`, #255 (d2), agent
proposal, not confirmed) every StoreIndex into such a list is `tp_list_st_*` (`PyList_SetItem` of a
new object at once, in program order), a scalar module global is `Unbox(Global)` read at its use
(`tp_gcache_global`), and an element of another type, a failed Unbox and a callee's deopt all leave
through the statement exit of the statement being emitted (`_stmt_exit`; one shared exit tail per IR
statement, emitted after it): no snapshot, no write-back, the impl returns 2 with `tp_my->result`
set. The per-statement rule is re-checked here: an exit of a source statement that has already
stored or bound a local its continuation receives (`_commits`) is a CGenError, and so is a callee
that is not pure or has an entry global (`_check_direct_lists`). Such a function polls the eval
breaker as one without lists (no snapshot); a fast twin counts its frames around the continuation
call (`tp_depth_py_begin`). A function that holds an array polls
only at loop tops that have an OSR-style exit (#152, `snap_poll`: write back, end the sections,
poll, take them again, copy in again); a loop without one does not poll, so it delays other threads'
stop-the-world requests until it returns: a liveness delay, results unaffected. Nothing inside the
lists' critical section may wait for another lock (#390): a wait detaches the thread, which suspends
the section, and another thread's list write would then be overwritten by the write-back. So the
entry globals of such a function are read before the section (`tp_eg_snapshot`: in the module dict's
section, with `tp_globals_epoch`), and the epoch is re-checked after the copy-in (`tp_eg_current`,
else deopt; the names are in `tp_watch_names`, and an unwatched module deopts); the snapshot poll
does the same. A covered callee entry global is passed from the caller's snapshot; any other dict
lookup in the call tree (Global, IsExact, CheckMethod, a callee entry global read at the call) is
refused (`_window_wait`, `verify/array-wait`). No interpreted callee runs inside the section either
(#390 item 5): in a function with an effect that holds lists, a Call whose callee reports a deopt
(tp_s == 1: an overflow, a class check, the trace check of an impure caller) leaves through a
statement exit (`_stmt_exit`): the lists are written back with `tp_*_array_exit` (with a GIL the dirty
elements; free-threaded builds stored through already), the section ends, and the statement's
continuation (`ir.Resume.stmt`, resume.py) re-executes the statement holding the Call, interpreted,
then the rest of the function; the impl returns 2 with `tp_my->result` set, as after a poll exit
(`_osr_leave` is the tail both use). The callee's own wrapper then counts its deopt, outside any
window. Asked for an in-window redo (a Call without a statement exit, which the verifier refuses),
cgen raises CGenError. A pure function holding lists propagates the deopt: its wrapper redoes the
whole call after the write-back. The `__typedpython_deopts__` read-add-write of `tp_cg_redo` runs in
the module dict's critical section. Module state is written only by the exec
slot; the class guards are atomic (tp_runtime.h).

Entry globals and later shared reads (#414, SPEC N-8, design 4.3.6 아; agent proposal, not
confirmed). An entry global is read once at entry (a callee's at the Call); the interpreter reads it
at every use, so another thread that rebinds it and then writes something the function reads later
could make the function combine the old value with the new state. `_shared_reads` lists those later
reads (an OBJ Global, IsExact / New / CheckMethod, FieldGet, an element or length of a list read
element by element, a callee entry global the caller does not hold). A pure function that holds no
list copy and whose call tree reads two or more entry-global names, or one and any shared read
(`_needs_epoch`), runs under the dict-watcher epoch: its wrapper (or, for a Call from an impure
caller without entry globals of its own, that Call site) reads the epoch and its entry globals in
the module dict's critical section (`tp_eg_snapshot`; an unwatched module deopts), and requires
`tp_eg_unchanged` before the result or the exception counts; a change deopts (the exception is
cleared, unless a poll raised it, below): the interpreted redo is then the whole execution. Inside a
pure caller a callee's entry global is read from the module dict only (`tp_eg_read`); every name of an
epoch tree is in `tp_watch_names`. The check sits at the frame that entered the tree from outside
(wrapper, impure Call site), never in an impl, so the fast twin and every C to C callee inside are
covered by it.
Polls inside such a call (leader decision 2026-11-15: postponing signals and stop-the-world requests
until the call returns changes Python's behaviour and is not accepted; the means are an agent proposal,
not owner-confirmed). No snapshot depth is raised around the call, and its entry globals do not make a
function that runs under the epoch a snapshot holder (`snapshot`), so every poll in the tree runs the eval
breaker. The entering frame publishes the epoch it read in `tp_tls.tree_epoch` (with `poll_raised`
cleared) for the impl call and restores the outer values right after it. Every member of an epoch tree
(`_ModGen.tree_member`: pure, in a root's call tree; `_FnGen.tree`) polls with `tp_epoch_poll` (impl
entry) / `tp_epoch_poll_slow` (loops, fast twins and region variants alike): the breaker runs with the
tree epoch hidden, then a moved epoch returns 1, a deopt the member propagates (it is pure) up to the
entering frame, which redoes the call interpreted, so a loop whose exit depends on a global a handler or
another thread rebinds ends; an exception the breaker raised sets `poll_raised`, and the end check keeps
it even when the epoch moved (the interpreter could raise it at that point). A holder inside a tree (a
root holding a buffer, #149) runs no breaker but still compares (`tp_epoch_moved`). A pure function
without list copies that has an entry global and is a member of an epoch tree runs under the epoch
itself (`_init_epoch`): it polls in the tree, so outside one its polls need the epoch too. Any other
wrapper whose call tree reaches a member sets the tree epoch to 0 around its impl (`touches_tree`), since a
finalizer can run it inside a tree. Wrappers and polls of functions outside every epoch tree are
unchanged (the benchmarks' generated C is byte-identical). `_poll_epoch_check` is the mutation point.
A function with entry globals that cannot redo (an effect, or list copies) reads them at one
instant (the #390 snapshot validated after the copy-in, or one `tp_eg_snapshot` for two or more, also
at a poll) and has no shared read after entry anywhere in its call tree (`_check_entry_order`,
CGenError; the verifier's `verify/entry-global-order`). `_epoch_check` is the mutation point.

Buffer arrays (issue #149, identity-safe part). A parameter annotated `array.array[float]`,
`array.array[int]` is an `ArrayParam` with `buffer` "array"; `NDArray[np.float64]` / `NDArray[np.int64]`
(#220) is one with `buffer` "numpy" (exact `numpy.ndarray`, an out-of-range index raises numpy's
IndexError text). A numpy element is an np.float64 / np.int64 in the interpreter: `Box.np` boxes
the matching numpy scalar when its run-time flag is true, a local handed to a continuation at a poll
exit or a statement exit is boxed the same way from its own flag (`_osr_value`, #426;
`_exit_numpy_scalars` is the mutation point), and `BinOp.np` deopts a non-finite float
`+ - *` result so the interpreter emits numpy's RuntimeWarning (taint.py). `tp_wrap_f` does not copy it: after the scalar guards, `tp_buf_enter`
checks the exact type (captured in `tp_state.buf_types` by the exec slot), takes one `Py_buffer`
export (C-contiguous, 1-D, 8-byte items, format `d` / `q` / `l`, aligned, writable when the function
stores) and any mismatch deopts before an effect. The export is released by `tp_buf_exit`, part of the
same `exits` as the list write-back, so every path (ok, error, deopt before the interpreted redo)
releases it. Index/StoreIndex are `tp_buf_ld_*` / `tp_buf_st_*`: one relaxed atomic 8-byte access on
the buffer memory (`-DTP_BUFFER_PLAIN` makes them plain, for measuring the atomics only), so there is
no copy-in, no write-back, no critical section, no aliasing guard and no limit on their number; two
buffers that share memory see each other's writes in program order. Closedness (#203) is required as
for lists. OPEN POINT (decision pending in #149): holding the export makes another thread's `append`
/ `resize` of the same array.array raise BufferError during the call; what a concurrent resize
should observe is not decided here and nothing relies on it. A function holding a buffer does not poll
the eval breaker (it counts as a snapshot holder, conservatively); inside an epoch tree (#414) its loops
still compare the tree's epoch.

Depth (issue #57): every impl function calls `tp_enter_call()` before it owns anything (a refusal
returns -1 directly: RecursionError set, nothing counted) and `tp_leave_call()` in the one exit
block, so ok, error and deopt exits all leave exactly once. The wrapper brackets its impl call with
`tp_depth_seg_begin` / `tp_depth_seg_end` (#125): the Python depth is measured at the first check of
that call and reused by every later check until a wrapper of this module returns inside it
(tp_runtime.h "Segments"); the recursion limit and the C-stack guard are still read per frame.

Fast entry (issue #147). A *bounded* function (`_bounded_functions`: no call cycle, every callee
bounded, no node that can run Python code) has a call tree of at most k compiled frames. Its
`tp_impl_f` first tests `tp_depth_room(k)`: with room for all k frames it runs `tp_fimpl_f`, the
twin with the same body and no tp_enter_call / tp_leave_call / entry poll, whose Calls go to the
callees' twins (a `static inline` function in the same unit, so the C compiler can inline it);
without room the counted path runs and raises RecursionError exactly where it always did. Frames
of a fast tree are not in `tp_depth.count`, so every twin takes `int tp_fd`, the number of the
tree's frames active including itself (1 from the precheck, `tp_fd + 1` into a callee twin), and
the two points where a fast tree can run Python code, a `redo` Call and the loop poll's
`tp_poll_slow` (`tp_epoch_poll_slow` in an epoch tree, #414) (a signal handler, a finalizer, another
compiled call), are wrapped in
`tp_depth_py_begin(tp_fd)` / `tp_depth_py_end(tp_fd)`, which add and remove `tp_fd` from the count:
whatever runs there sees the count the counted path would have had.
An exit to a continuation (OSR-style or statement exit) counts `tp_fd - 1`: the continuation's own
Python frame stands for the function that leaves. On the counted path the same exit takes this
function's frame out of the count for the continuation call (`tp_depth_py_begin(-1)`, #426).

Ownership rule (ir.py "Safety"), implemented by the `_own_*` emit helpers below and nowhere else:
  1. every OBJ local, including each OBJ parameter, which the impl copies with a new reference at
     entry, owns one strong reference, or is NULL;
  2. every OBJ-typed expression evaluates into a fresh temporary that owns a new reference;
     temporaries are NULL at every statement boundary;
  3. a temporary is consumed exactly once: moved into a local (the local's old reference is
     released), moved into `*tp_out` by Return, moved into the slots of a fresh object by
     `tp_new_fixed_move` (then emptied, `_moved_temps`), or released (`tp_release`) right after the
     helper that borrowed it returns;
  3a. an operand that a helper only borrows for its own duration, the two sides of Is, the object of
     a FieldGet or IsExact and the OBJ arguments of a C to C Call, names a plain OBJ local itself
     (`l_x`, or `Py_None` for the None constant) instead of a copy: no Py_NewRef, no release
     (`_borrow_operand`, `_operand_release`). The local's own reference keeps the object alive for
     the helper's whole duration, whatever other threads do (it is this frame's reference), and a
     local changes only at a statement boundary (the IR has no assignment expression), so reading
     the name when the helper runs is reading it when the operand was evaluated. CPython 3.14+ does
     the same for these operands (LOAD_FAST_BORROW). Issue #125;
     design 4.3.4 "참조 옮기기와 빌린 피연산자";
  4. every exit of the impl, return, error, deopt, goes through one exit block that releases
     every OBJ local and temporary.
  The generated code never decrements a reference except through `tp_release` (API.md); the only
  increment is `Py_NewRef` when an OBJ local is read as a value (not as a borrowed operand, 3a) or
  an OBJ parameter is adopted.

Local arrays (ir.NewArray / CopyArray, `Function` docstring "Local arrays"). A local of an array type
is a `tp_i64_array` / `tp_f64_array` struct held by value in the impl, zero-initialised at entry
(`{0}`), with `list == NULL` and `dirty == NULL`. It is owned by the function:
  1. `Assign(local, NewArray | CopyArray)` builds the new array in a zeroed temporary struct
     (`tp_*_array_new` / `_iota` / `_copy`), and only when that succeeded frees the old array
     (`tp_*_array_free`) and moves the temporary into the slot, so a failed allocation leaves the
     old binding intact, as `a = [0] * n` does, and `a = a[:]` copies before it frees;
  2. every exit of the impl, return, error, deopt, frees every local array and every array
     temporary in the same exit block that releases the OBJ locals (a deopt of a pure function
     frees them before the wrapper redoes the call interpreted);
  3. local arrays never go through `tp_*_array_enter/exit` (there is no list to write back to) and
     a store into one sets no dirty bit.
`Index` / `StoreIndex` / `Len` use the same slot helper and `proven` handling as array params.
`Tuple` evaluates each element into an owned temporary, builds the tuple with `tp_tuple` (which
steals nothing), then releases the temporaries.

Fixed-layout classes (SPEC N-11, ir.ClassDecl). The module state holds, per ClassDecl, a strong
reference to the class object, a `cls_ok` flag and one captured `PyMemberDef *` per field. The exec
slot fills them AFTER the original source ran (`tp_class_capture`: a heap type made by `type`, base
object, no __dict__, every field a writable object slot made for that very class); a class that fails
any check is "not compiled" (`cls_ok = 0`) and is never touched through memory:
  1. every wrapper first tests `cls_ok` of every class its function uses *or reaches through C to C
     Calls* (`_ModGen.uses`), else it takes the interpreted path (a static property of the module, so
     callees need no check of their own);
  2. a `Param.cls` guard (`type(x) is C`, or `x is None` when optional) runs in the wrapper AND at the
     top of the impl, before tp_enter_call and before anything is owned: the wrapper's copy serves
     impure functions (whose impl may never return 1), the impl's copy serves C to C Calls, where a
     failure is a deopt, so a Call of a function with a `Param.cls` parameter counts as a node that
     can deopt (`_can_deopt`), exactly like a callee with entry_globals;
  3. FieldGet / FieldSet / New go through `tp_field_get` / `tp_field_set` / `tp_new_fixed_move`
     (tp_new_fixed's stores, with the argument temporaries' references moved in, #125) with the
     captured descriptors; CheckExact deopts (return 1) on mismatch and is legal only in a pure
     function; Is is a plain BOOL.

Classes changed after init (the class, the module global or an instance's __class__). The entry
guards above only select the path; correctness never depends on them, because user code can change
a class between calls or, in an impure function, between entry and the access. Every access
re-proves what it relies on, right where CPython would look:
  4. FieldGet / FieldSet: `tp_class_current(obj, ...)`, `type(obj) is C` and C's tp_version_tag is
     the tag captured at init (or re-proved by `tp_class_refresh`, which adopts a new tag when every
     field is still the very member descriptor and __init__ the very function captured at init:
     `Node.counter = 1` costs one refresh, not a slow path forever). One type compare and one tag
     compare when nothing changed.
  5. New: `tp_class_global_ok` BEFORE the arguments are evaluated (CPython's LOAD_GLOBAL comes first:
     `Node(cb(), b)` builds the class bound when Node was loaded), then `tp_class_current(NULL, ...)`
     after them (type.__call__ sees __init__ as it is at the call). The global test is one compare
     while a dict watcher on the module dict (`tp_globals_watch`, its id in the module state) has not
     reported a change of a class-name key (`tp_globals_epoch`); without a free watcher id it is a
     dict lookup per New (`watch_id1 == 0`, the conservative path).
  6. IsExact: `type(obj) is C` with C looked up as a global (`tp_class_global_ok`, then the current
     binding on the slow path).
  When a check fails: in an impure function, the slow path with CPython's semantics and no deopt
  (FieldGet -> tp_getattr, FieldSet -> tp_setattr, New -> call what the global held when it was
  loaded, IsExact -> compare with the current global); in a pure function, a deopt (return 1),
  running the property or __init__ there could repeat its effect if a later node deopted and the
  call were redone. A pure function may thus return 1 even when `may_deopt` is False, so:
  7. an impure caller of a pure callee that uses classes, in a Call without `redo`, redoes that
     callee interpreted on a 1 (`_redo_call`, any return type), the callee deopted before running
     any user code, so the redo is unobservable; the impure caller itself never deopts;
  8. an impure function with entry globals (closed: it runs no user code, ir.Function.entry_globals)
     checks at entry, in the wrapper, that every class it reaches is current and every class global
     it reads is still bound: then no check inside can fail, so no slow path can run user code that
     rebinds an entry global after its snapshot. A failure there is a deopt before any effect.
     (#414: on a free-threaded build another thread can still change a class after this check, so
     the premise does not hold by itself. What keeps the slow paths out: FieldGet, New and IsExact
     are shared reads such a function may not have anywhere in its call tree (_check_entry_order);
     and a closed function's only effect is a store into an array parameter, whose holder refuses
     FieldGet and New anyway (verify/array-open).)
  `__typedpython_class_info__()` reports, per class, the captured and current tags, the slow-path
  and refresh counters and whether the module dict is watched (introspection for tests).

Methods (SPEC N-11, issue #155). An `ir.Function` with an `owner` is a method of that compiled class.
It has an impl and a wrapper like any function (its `self` is `Param(OBJ, cls=owner)`, guarded through
`TP_SELF_EXACT`, so a `self` that is not exactly the class runs the original), but the module dict is
not touched. The exec slot, after the class captures and for each class that is compiled
(`cls_ok`): takes the class's OWN dict entry (it must be a plain Python function, else the class is
marked not compiled), stores it in `__typedpython_interpreted__["C.m"]`, creates a `tp_method_obj`
(`_TEMPLATE_METHOD_TYPE`: an immutable heap type, vectorcall, `tp_descr_get` like a function,
`__name__`/`__qualname__`/`__doc__`/`__module__` forwarded, `__wrapped__` the original), replaces the
dict entry with it, and finally `tp_class_retag` adopts the class's new version tag as the proved tag
(the fields and `__init__` were not touched). `ir.CheckMethod` (`ev_CheckMethod`) is how a pure caller
reaches the impl directly: `tp_methods_current` = `type(obj) is C` and (one tag compare against
`cls_rt[k].mtag`, else `tp_methods_refresh`) every installed method still is, in C's own dict, the very
descriptor installed (`tp_st->mdescrs`), and the class shape is unchanged; a failure is a deopt (pure
functions only). Module-state fields `mtype` and `mdescrs[]` are written by the exec slot only.

Generated arithmetic is in separate C statements and the file sets `#pragma STDC FP_CONTRACT OFF`
(cbuild also passes -ffp-contract=off): a fused multiply-add would round differently from CPython.
"""
from __future__ import annotations

import re
from pathlib import Path

from typedpython import ir, resume, taint
from typedpython.ir import Type


class CGenError(Exception):
    """The IR cannot be lowered as specified (a contract violation by the producer of the IR)."""


_CT = {Type.I64: "int64_t", Type.F64: "double", Type.BOOL: "int", Type.OBJ: "PyObject *",
       Type.INT: "tp_int"}
_ARRAY_CT = {Type.F64_ARRAY: "tp_f64_array", Type.I64_ARRAY: "tp_i64_array"}
# Buffer arrays (#149): `ArrayParam.buffer` -> the exact type the guard compares against (the index
# into the module state's `buf_types`), and the format strings the export must carry.
_BUFFER_KINDS = {None: None, "array": 0, "numpy": 1, "memoryview": None}
# buf_types slots 2..4: the numpy scalar types a Box.np makes (np.float64, np.int64, np.bool_)
_NP_SLOT = {Type.F64: 2, Type.I64: 3, Type.BOOL: 4}
_BUFFER_FMT = {Type.F64_ARRAY: ('"d"', "NULL"), Type.I64_ARRAY: ('"q"', '"l"'), Type.BOOL_ARRAY: ('"?"', "NULL")}
_BUFFER_SFX = {Type.F64_ARRAY: "f64", Type.I64_ARRAY: "i64", Type.BOOL_ARRAY: "bool"}
_CT_ARRAY_REV = {"tp_f64_array": Type.F64_ARRAY, "tp_i64_array": Type.I64_ARRAY}
_ARRAY_ELEM = {Type.F64_ARRAY: Type.F64, Type.I64_ARRAY: Type.I64, Type.BOOL_ARRAY: Type.BOOL}
_ARRAY_PFX = {Type.F64_ARRAY: "tp_f64_array", Type.I64_ARRAY: "tp_i64_array"}
_UNBOX = {Type.I64: "tp_unbox_i64", Type.F64: "tp_unbox_f64", Type.BOOL: "tp_unbox_bool"}
_BOX = {Type.I64: "tp_box_i64", Type.F64: "tp_box_f64", Type.BOOL: "tp_box_bool"}
_PYCMP = {ir.CompareKind.EQ: "Py_EQ", ir.CompareKind.NE: "Py_NE", ir.CompareKind.LT: "Py_LT",
          ir.CompareKind.LE: "Py_LE", ir.CompareKind.GT: "Py_GT", ir.CompareKind.GE: "Py_GE"}
_I64_OP = {ir.BinOpKind.ADD: "tp_add_i64", ir.BinOpKind.SUB: "tp_sub_i64",
           ir.BinOpKind.MUL: "tp_mul_i64", ir.BinOpKind.FLOORDIV: "tp_floordiv_i64",
           ir.BinOpKind.MOD: "tp_mod_i64", ir.BinOpKind.TRUEDIV: "tp_truediv_i64",
           ir.BinOpKind.LSHIFT: "tp_lshift_i64", ir.BinOpKind.RSHIFT: "tp_rshift_i64",
           ir.BinOpKind.POW: "tp_pow_i64"}
_I64_BITWISE = {ir.BinOpKind.AND: "&", ir.BinOpKind.OR: "|", ir.BinOpKind.XOR: "^"}   # SPEC N-16
_F64_OP = {ir.BinOpKind.TRUEDIV: "tp_truediv_f64", ir.BinOpKind.FLOORDIV: "tp_floordiv_f64",
           ir.BinOpKind.MOD: "tp_mod_f64", ir.BinOpKind.POW: "tp_pow_f64"}
_NP_I64_OP = {ir.BinOpKind.TRUEDIV: "tp_np_truediv_i64", ir.BinOpKind.FLOORDIV: "tp_np_floordiv_i64",
              ir.BinOpKind.MOD: "tp_np_mod_i64"}
_NP_F64_CODE = {k: f"TP_NP_{k.name}" for k in (
    ir.BinOpKind.ADD, ir.BinOpKind.SUB, ir.BinOpKind.MUL, ir.BinOpKind.TRUEDIV,
    ir.BinOpKind.FLOORDIV, ir.BinOpKind.MOD)}
_NP_F64_CODE[ir.BinOpKind.TRUEDIV] = "TP_NP_DIV"
_NP_NAME = {ir.BinOpKind.ADD: "add", ir.BinOpKind.SUB: "subtract", ir.BinOpKind.MUL: "multiply",
            ir.BinOpKind.TRUEDIV: "divide", ir.BinOpKind.FLOORDIV: "floor_divide",
            ir.BinOpKind.MOD: "remainder"}
_F64_INLINE = {ir.BinOpKind.ADD: "+", ir.BinOpKind.SUB: "-", ir.BinOpKind.MUL: "*"}
_OBJ_OP = {k: f"TP_BINOP_{k.name}" for k in ir.BinOpKind}
# SPEC N-13: the INT operations (tp_runtime.h "Native ints"); TRUEDIV of ints is an OBJ operation
_INT_OP = {ir.BinOpKind.ADD: "tp_int_add", ir.BinOpKind.SUB: "tp_int_sub",
           ir.BinOpKind.MUL: "tp_int_mul", ir.BinOpKind.FLOORDIV: "tp_int_floordiv",
           ir.BinOpKind.MOD: "tp_int_mod", ir.BinOpKind.LSHIFT: "tp_int_lshift",
           ir.BinOpKind.RSHIFT: "tp_int_rshift", ir.BinOpKind.AND: "tp_int_and",
           ir.BinOpKind.OR: "tp_int_or", ir.BinOpKind.XOR: "tp_int_xor"}
_MATH = {ir.MathFunc.SQRT: 1, ir.MathFunc.EXP: 1, ir.MathFunc.LOG: 1, ir.MathFunc.SIN: 1,
         ir.MathFunc.COS: 1, ir.MathFunc.TAN: 1, ir.MathFunc.FABS: 1, ir.MathFunc.ATAN2: 2,
         ir.MathFunc.HYPOT: 2, ir.MathFunc.ROUND_N: 2}
# I64 operations whose helper can return 1 (API.md): MOD never overflows (MIN % -1 == 0).
_I64_DEOPT = {ir.BinOpKind.ADD, ir.BinOpKind.SUB, ir.BinOpKind.MUL, ir.BinOpKind.FLOORDIV,
              ir.BinOpKind.TRUEDIV, ir.BinOpKind.LSHIFT, ir.BinOpKind.RSHIFT}
_INT64_MIN, _INT64_MAX = -(2 ** 63), 2 ** 63 - 1
# `proven` on an I64 op (ir.BinOp.proven): ADD/SUB/MUL cannot overflow; FLOORDIV/MOD by a Const
# power of two of a value >= 0 become a shift / mask.
_SHIFT_OPS = {ir.BinOpKind.FLOORDIV, ir.BinOpKind.MOD}
_PROVEN_OPS = {ir.BinOpKind.ADD, ir.BinOpKind.SUB, ir.BinOpKind.MUL} | _SHIFT_OPS


def _pow2_shift(divisor: ir.Expr) -> int | None:
    """k when `divisor` is the Const 2**k (k >= 0), else None."""
    v = divisor.value if isinstance(divisor, ir.Const) and divisor.type is Type.I64 else None
    if type(v) is int and v >= 1 and v & (v - 1) == 0:
        return v.bit_length() - 1
    return None


# --- C literals and identifiers ------------------------------------------------------------------

def c_string(data: str | bytes) -> str:
    """A C string literal for `data` (UTF-8). Octal escapes only (hex escapes are greedy), `?`
    escaped against trigraphs; split after each newline so long sources stay readable."""
    raw = data.encode("utf-8") if isinstance(data, str) else data
    out, pieces = [], []
    for b in raw:
        ch = chr(b)
        if ch in '\\"?':
            out.append("\\" + ch)
        elif 0x20 <= b < 0x7F:
            out.append(ch)
        else:
            out.append("\\%03o" % b)
        if b == 0x0A:
            pieces.append('"' + "".join(out) + '"')
            out = []
    if out or not pieces:
        pieces.append('"' + "".join(out) + '"')
    return "\n    ".join(pieces)


# cl.exe rejects a string literal longer than 65535 bytes (C2026); stay well under it.
MSVC_LITERAL_LIMIT = 60000


def c_source_init(data: str) -> str:
    """The initialiser of `tp_source`: a string literal, or for a source too long for MSVC's
    literal limit a brace list of byte values (still NUL-terminated, so `Py_CompileString` reads it)."""
    raw = data.encode("utf-8")
    if len(raw) <= MSVC_LITERAL_LIMIT:
        return c_string(data)
    rows = [", ".join(str(b) for b in raw[i:i + 24]) for i in range(0, len(raw), 24)]
    return "{\n    " + ",\n    ".join(rows) + ",\n    0\n}"


def _ident(prefix: str, name: str) -> str:
    """A C identifier for a Python name: ASCII names keep their spelling, others are hex-encoded
    under a distinct prefix so the two forms cannot collide."""
    if name.isascii() and name.isidentifier():
        return f"{prefix}_{name}"
    return f"{prefix}x_{name.encode('utf-8').hex()}"


def _vfield(local: str, k: int) -> str:
    """The name of field `k` of the virtual object held by `local` (not a Python identifier)."""
    return f"{local}\x00v{k}"


def _assigns(body):
    for s in body:
        if isinstance(s, ir.Assign):
            yield s
        for nested in (getattr(s, "then", ()), getattr(s, "orelse", ()), getattr(s, "body", ())):
            yield from _assigns(nested)


def _i64_lit(v: int) -> str:
    if isinstance(v, bool) or not isinstance(v, int) or not (_INT64_MIN <= v <= _INT64_MAX):
        raise CGenError(f"I64 constant out of range or not an int: {v!r}")
    if v == _INT64_MIN:
        return "(-INT64_C(9223372036854775807) - 1)"
    return f"INT64_C({v})"


def _f64_lit(v: float) -> str:
    v = float(v)
    if v != v:
        return "(-Py_NAN)" if _sign_bit(v) else "Py_NAN"
    if v in (float("inf"), float("-inf")):
        return "Py_HUGE_VAL" if v > 0 else "(-Py_HUGE_VAL)"
    return f"({v.hex()})"


def _sign_bit(v: float) -> bool:
    import struct
    return struct.pack(">d", v)[0] >> 7 == 1


# --- IR walks ------------------------------------------------------------------------------------

def _exprs_of_stmt(s: ir.Stmt):
    if isinstance(s, ir.Assign):
        yield s.value
    elif isinstance(s, ir.StoreIndex):
        yield s.value
        yield s.index
    elif isinstance(s, ir.FieldSet):
        yield s.value
        yield s.obj
    elif isinstance(s, ir.StoreItem):
        yield s.value
        yield s.obj
        yield s.index
    elif isinstance(s, ir.ObjListAppend):
        yield s.obj
        yield s.value
    elif isinstance(s, ir.ForObj):
        yield s.iter
    elif isinstance(s, ir.ExprStmt):
        yield s.value
    elif isinstance(s, ir.If):
        yield s.cond
    elif isinstance(s, ir.While):
        yield s.cond
    elif isinstance(s, ir.ForRange):
        yield s.start
        yield s.stop
    elif isinstance(s, ir.Return) and s.value is not None:
        yield s.value


def _children(s: ir.Stmt):
    if isinstance(s, ir.If):
        return s.then + s.orelse
    if isinstance(s, (ir.While, ir.ForRange, ir.ForObj)):
        return s.body
    return ()


def _walk_stmts(body):
    for s in body:
        yield s
        yield from _walk_stmts(_children(s))


def _sub_exprs(e: ir.Expr):
    for name in ("left", "right", "operand", "index", "obj", "callee", "length", "fill"):
        v = getattr(e, name, None)
        if isinstance(v, ir.Expr):
            yield v
    for v in getattr(e, "args", ()) or ():
        yield v
    for v in getattr(e, "elements", ()) or ():
        yield v


def _walk_exprs(e: ir.Expr):
    yield e
    for c in _sub_exprs(e):
        yield from _walk_exprs(c)


def _all_exprs(f: ir.Function):
    for s in _walk_stmts(f.body):
        for e in _exprs_of_stmt(s):
            yield from _walk_exprs(e)


def _traced_call(mg: "_ModGen", f: ir.Function, then: str) -> str:
    """`then` when a call of `f` has to run interpreted: tp_traced for its original (SPEC N-14), and a local event on
    a function the call reaches with no check of its own (#708, `_unchecked_callees`). The code objects are strong
    references in the module state, filled at module exec."""
    codes = "((tp_state *)PyModule_GetState(tp_module))->orig_code"
    own = f"tp_traced(tp_module, tp_ts, tp_t, (PyCodeObject *){codes}[{mg.name_index(f.name)}])"
    tree = [mg.name_index(g.name) for g in _unchecked_callees(f, mg.functions, mg.bounded)]
    if not tree:
        return f"if ({own}) {then}"
    return (f"{{ static const unsigned short tp_tree[] = {{{', '.join(map(str, tree))}}}; "
            f"if ({own} || tp_tree_monitored({codes}, tp_tree, {len(tree)})) {then} }}")


def _unchecked_callees(f: ir.Function, functions: dict[str, ir.Function], bounded: dict[str, int]) -> list[ir.Function]:
    """The functions a call of `f` reaches by C to C calls that do not look at the callee's monitors: those made by a pure
    function or a fast twin (`ev_Call`). They run no user code, so what the check at the entry saw still holds."""
    out: list[ir.Function] = []
    seen, todo = {f.name}, [f]
    while todo:
        g = todo.pop()
        if not g.pure and g.name not in bounded:
            continue                            # it checks each callee at the call
        for e in _all_exprs(g):
            if isinstance(e, ir.Call) and e.function in functions and e.function not in seen:
                seen.add(e.function)
                out.append(functions[e.function])
                todo.append(functions[e.function])
    return out


def _can_deopt(e: ir.Expr, functions: dict[str, ir.Function]) -> bool:
    if isinstance(e, ir.BinOp) and e.left.type is Type.I64 and e.op in _I64_DEOPT:
        return not e.proven              # a proven op cannot deopt (no overflow, or a shift / mask)
    if isinstance(e, ir.UnaryOp) and e.op is ir.UnaryOpKind.NEG and e.operand.type is Type.I64:
        return not e.proven
    if isinstance(e, (ir.Unbox, ir.CheckExact, ir.CheckMethod, ir.StrQuery, ir.StrSplit, ir.ListSize, ir.ListItem)):
        return True
    if isinstance(e, ir.Call):
        if e.redo:
            return False                 # the callee's deopt is absorbed by its interpreted redo
        callee = functions.get(e.function)
        # a callee's entry-global guard runs at the call (`_FnGen.ev_Call`) and can fail there
        return callee is not None and (callee.may_deopt or bool(callee.entry_globals)
                                       or _has_cls_param(callee))
    return False


def _has_cls_param(f: ir.Function) -> bool:
    """A Param.cls guard runs at every call of `f`, C to C included, and a failure is a deopt."""
    return any(isinstance(p, ir.Param) and p.cls is not None for p in f.params)


def _direct_classes(f: ir.Function) -> set[str]:
    out = {p.cls for p in f.params if isinstance(p, ir.Param) and p.cls is not None}
    for e in _all_exprs(f):
        if isinstance(e, (ir.IsExact, ir.CheckExact, ir.CheckMethod, ir.FieldGet, ir.New)):
            out.add(e.cls)
    for s in _walk_stmts(f.body):
        if isinstance(s, ir.FieldSet):
            out.add(s.cls)
    return out


def _param_cls_fail(obj_c: str, k: int, optional: bool, method_self: bool = False) -> str:
    """The C condition under which a `Param.cls` guard FAILS for the borrowed argument `obj_c`
    (class slot `k` of the module state): not exactly the class, and not None when optional.
    Emitted both in the wrapper and at the top of the impl (module docstring). `method_self`: the
    `self` of a compiled method, guarded through the single mutation point TP_SELF_EXACT."""
    test = "TP_SELF_EXACT" if method_self else "tp_is_exact"
    exact = f"{test}({obj_c}, (PyTypeObject *)tp_st->classes[{k}])"
    return f"!({exact} || {obj_c} == Py_None)" if optional else f"!{exact}"


def _class_current_expr(obj_c: str, k: int, fields_c: str, n: int, descrs_c: str) -> str:
    """The per-access check of FieldGet / FieldSet (`obj_c` a C object) and New (`obj_c` "NULL"):
    1 current, 0 slow path, -1 error (module docstring, rules 4 and 5)."""
    return (f"tp_class_current({obj_c}, tp_st->classes[{k}], &tp_st->cls_rt[{k}], "
            f"{fields_c}, {n}, {descrs_c})")


def _moved_temps(items: list[str]) -> str:
    """After `tp_new_fixed_move` succeeded: the object owns the argument temporaries' references, so
    the temporaries are emptied instead of released (module docstring, rule 3; #125). The single
    mutation point of the move: returning "" releases them anyway and must fail the tests."""
    return " ".join(f"{t} = NULL;" for t in items)


def _operand_release(name: str, owned: bool) -> str | None:
    """The temporary to release after a helper borrowed operand `name`: an owned temporary, never a
    borrowed OBJ local (rule 3a; #125). The single mutation point of the borrow: releasing every
    operand drops a reference the local still owns and must fail the tests."""
    return name if owned else None


def _watch_event_stmt() -> str:
    """The body of the module's dict-watcher callback (module docstring, rule 5)."""
    return "return tp_globals_watch_event(event, key, tp_watch_names);"


def _redo_inside_window() -> bool:
    """#390 item 5: the single mutation point of the statement exit. True emits the old in-window
    interpreted redo in a function holding lists; tests set it to see the window observations fail.
    Always False in a build."""
    return False


def _exit_numpy_scalars() -> bool:
    """#426: the single mutation point of the numpy scalars a continuation receives (`_osr_value`).
    False boxes every scalar local as a float / int / bool whatever its taint flag says; tests set it to
    see the type comparisons after an exit fail. Always True in a build."""
    return True


def _is_effect(e: ir.Expr) -> bool:
    if isinstance(e, (ir.GetAttr, ir.CallObject, ir.Truth, ir.CompareObj, ir.ObjToFloat,
                      ir.GetItem, ir.Contains, ir.Format)):
        return True
    return isinstance(e, ir.BinOp) and e.type is Type.OBJ



# --- bounded functions (fast entry, issue #147) ----------------------------------------------------

# Nodes that can run Python code (and so create Python frames the compiled frame count must see):
# their slow paths call getattr, the class, __bool__, __float__, a Python callable, a descriptor.
_RUNS_PYTHON = (ir.CallObject, ir.GetAttr, ir.Truth, ir.CompareObj, ir.ObjToFloat, ir.FieldGet,
                ir.FieldSet, ir.New, ir.GetItem, ir.Contains, ir.Format, ir.StoreItem, ir.ForObj)


def _runs_no_python(f: ir.Function) -> bool:
    """Conservative: False when `f` has any node that can run Python code, or touches an object
    other than a fresh exact int, float or bool made by Box of a scalar (an OBJ parameter, local,
    result or any other OBJ expression: releasing one can run a finalizer). A `redo` Call is
    allowed (its callee is bounded, checked by the caller): the redo is one of the two points where
    a fast tree runs Python code, and `_redo_call` counts the tree's frames around it."""
    if f.returns is Type.OBJ or f.entry_globals and any(g.type is Type.OBJ for g in f.entry_globals):
        return False
    if any(isinstance(p, ir.Param) and p.type is Type.OBJ for p in f.params):
        return False
    if any(t in (Type.OBJ, Type.INT) for t in f.locals.values()):
        return False
    for s in _walk_stmts(f.body):
        if isinstance(s, (ir.FieldSet, ir.StoreItem, ir.ForObj)):
            return False
    for e in _all_exprs(f):
        if isinstance(e, _RUNS_PYTHON):
            return False
        if e.type is Type.INT or (e.type is Type.OBJ and not (isinstance(e, ir.Box)
                                                              and e.operand.type in ir.SCALARS)):
            return False
    return True


def _bounded_functions(functions: dict[str, ir.Function]) -> dict[str, int]:
    """name -> k for every bounded function (module docstring, "Fast entry"): in no call cycle,
    every callee bounded, `_runs_no_python`. k(f) = 1 + max(k(callee)), 1 without callees: the most
    compiled frames a call of `f` can have in flight at once.
    A `fastmath` function is never given an `inline` fast twin (`tp_fimpl_*`) when some other
    function in the module calls it without `fastmath`, so a non-fastmath caller can never inline
    a fastmath body (#332)."""
    callees: dict[str, set[str]] = {}
    for name, f in functions.items():
        callees[name] = {e.function for e in _all_exprs(f) if isinstance(e, ir.Call)}
    called_from_exact = {
        c
        for caller_name, cs in callees.items()
        if not functions[caller_name].fastmath
        for c in cs
    }
    k: dict[str, int | None] = {}                 # None: not bounded (also while on the DFS stack)

    def visit(name: str) -> int | None:
        if name in k:
            return k[name]
        k[name] = None                            # on the stack: reaching it again is a cycle
        f = functions[name]
        if not _runs_no_python(f) or (f.fastmath and name in called_from_exact):
            return None
        deepest = 0
        for c in callees[name]:
            if c not in functions:
                return None
            kc = visit(c)
            if kc is None:
                return None
            deepest = max(deepest, kc)
        k[name] = deepest + 1
        return k[name]

    for name in functions:
        visit(name)
    return {n: v for n, v in k.items() if v is not None}


# --- module --------------------------------------------------------------------------------------

class _ModGen:
    def __init__(self, module: ir.Module):
        self.module = module
        self.display_path = ""
        self.functions = {f.name: f for f in module.functions}
        # SPEC N-15: any ForRange.par in the module (the module then exports __typedpython_parallel__)
        self.has_par = any(isinstance(st, ir.ForRange) and st.par is not None
                           for f in module.functions for st in _walk_stmts(f.body))
        if len(self.functions) != len(module.functions):
            raise CGenError("duplicate compiled function names")
        self.names: list[str] = []
        self.kwtuples: list[tuple[str, ...]] = []
        self.classes = {cd.name: cd for cd in module.classes}
        if len(self.classes) != len(module.classes):
            raise CGenError("duplicate ClassDecl names")
        self.class_index = {cd.name: i for i, cd in enumerate(module.classes)}
        self.slot_base: dict[str, int] = {}
        total = 0
        for cd in module.classes:
            if len(set(cd.fields)) != len(cd.fields):
                raise CGenError(f"class {cd.name}: duplicate field names")
            self.slot_base[cd.name] = total
            total += len(cd.fields)
        self.n_slots = total
        # Methods (module docstring, "Methods"): compiled functions with an `owner`. They are installed
        # in their class's dict, not in the module dict, and have no PyMethodDef.
        self.plain = [f for f in module.functions if f.owner is None]
        self.methods_of: dict[str, list[ir.Function]] = {cd.name: [] for cd in module.classes}
        for f in module.functions:
            if f.owner is not None:
                if f.owner not in self.classes:
                    raise CGenError(f"{f.name}: owner {f.owner!r} has no ClassDecl in the module")
                if f.name != f"{f.owner}.{f.name[len(f.owner) + 1:]}" or not f.name[len(f.owner) + 1:].isidentifier():
                    raise CGenError(f"{f.name}: a method of {f.owner} is named {f.owner}.<identifier>")
                p0 = f.params[0] if f.params else None
                if not (isinstance(p0, ir.Param) and p0.type is Type.OBJ and p0.cls == f.owner
                        and not p0.optional):
                    raise CGenError(f"{f.name}: the first parameter of a method must be self guarded {f.owner}")
                self.methods_of[f.owner].append(f)
        self.method_base: dict[str, int] = {}
        total_methods = 0
        for cd in module.classes:
            self.method_base[cd.name] = total_methods
            total_methods += len(self.methods_of[cd.name])
        self.n_methods = total_methods
        self.int_consts: list[int] = []          # module-state boxed int constants (SPEC N-13)
        self.gnames: list[str] = []              # cached global/builtin reads, one tp_gslot each
        self._uses: dict[str, set[str]] = {}
        # #414: functions that run under the dict-watcher epoch, the members of their call trees, and
        # per function whether its call tree reaches a member (`_init_epoch`, computed on first use)
        self._roots: set[str] | None = None
        self._members: set[str] = set()
        self._touches: dict[str, bool] = {}
        self.bounded = _bounded_functions(self.functions)     # name -> k (module docstring, "Fast entry")
        # SPEC N-12b: producers and consumers that get an internal region entry, and per region class the
        # kind of each field ("i64", "f64", "bool", "ref"), read off the producers' `New`s.
        self.rvariants: set[str] = set()
        self.rfield: dict[str, tuple[str, ...]] = {}
        # SPEC N-12c step 3: per region class (node bytes, node alignment, byte offset of each field)
        self.rlayout: dict[str, tuple[int, int, tuple[int, ...]]] = {}
        self._init_regions()

    def _init_regions(self) -> None:
        cand = {n for n in self.module.region_variants if n in self.functions}
        used: set[str] = set()
        todo: list[str] = []

        def add(e) -> None:
            if isinstance(e, ir.Call) and e.function in cand and e.function not in used:
                used.add(e.function)
                todo.append(e.function)

        for f in self.module.functions:
            if f.regions:
                for e in _all_exprs(f):
                    add(e)
        while todo:
            for e in _all_exprs(self.functions[todo.pop()]):
                add(e)
        self.rvariants = used
        for n in sorted(used):
            for e in _all_exprs(self.functions[n]):
                if isinstance(e, ir.New):
                    kinds = tuple(ir.REGION_SCALAR_KINDS.get(a.operand.type) if isinstance(a, ir.Box)
                                  else "ref" for a in e.args)
                    if None in kinds or self.rfield.setdefault(e.cls, kinds) != kinds:
                        raise CGenError(f"{n}: New {e.cls} has no single region layout")
        self.rlayout = {c: _region_layout(k) for c, k in self.rfield.items()}

    def cls(self, fname: str, name: str) -> ir.ClassDecl:
        cd = self.classes.get(name)
        if cd is None:
            raise CGenError(f"{fname}: class {name!r} has no ClassDecl in the module")
        return cd

    def slot(self, fname: str, cls: str, field: str) -> str:
        cd = self.cls(fname, cls)
        if field not in cd.fields:
            raise CGenError(f"{fname}: class {cls} has no field {field!r}")
        return f"tp_st->slots[{self.slot_base[cls] + cd.fields.index(field)}]"

    def uses(self, f: ir.Function) -> list[str]:
        """Every class `f` uses or reaches through C to C Calls (module docstring, rule 1)."""
        if not self._uses:
            for g in self.module.functions:
                self._uses[g.name] = _direct_classes(g)
            changed = True
            while changed:
                changed = False
                for g in self.module.functions:
                    for e in _all_exprs(g):
                        if isinstance(e, ir.Call) and e.function in self._uses:
                            extra = self._uses[e.function] - self._uses[g.name]
                            if extra:
                                self._uses[g.name] |= extra
                                changed = True
        return sorted(self._uses[f.name], key=lambda n: self.class_index.get(n, -1))

    def fields_c(self, cls: str) -> tuple[str, int, str]:
        """(C fields array, field count, C descriptor-array pointer) of class `cls`."""
        cd = self.classes[cls]
        k, base = self.class_index[cls], self.slot_base[cls]
        return f"tp_fields_{k}", len(cd.fields), f"&tp_st->descrs[{base}]"

    def globals_read(self, f: ir.Function) -> list[str]:
        """Classes whose module global `f` reads (New, IsExact) itself or through C to C Calls."""
        out: set[str] = set()
        seen: set[str] = set()
        todo = [f.name]
        while todo:
            g = self.functions[todo.pop()]
            if g.name in seen:
                continue
            seen.add(g.name)
            for e in _all_exprs(g):
                if isinstance(e, (ir.New, ir.IsExact)):
                    out.add(e.cls)
                if isinstance(e, ir.Call) and e.function in self.functions:
                    todo.append(e.function)
        return sorted(out, key=lambda n: self.class_index.get(n, -1))

    def method(self, fname: str, cls: str, method: str) -> ir.Function:
        f = self.functions.get(f"{cls}.{method}")
        if f is None or f.owner != cls:
            raise CGenError(f"{fname}: CheckMethod names {cls}.{method}, which is not a compiled method")
        return f

    def methods_c(self, cls: str) -> tuple[str, int, str]:
        """(C array of the installed method names, their count, C descriptor-array pointer) of `cls`."""
        k = self.class_index[cls]
        return f"tp_mnames_{k}", len(self.methods_of[cls]), f"&tp_st->mdescrs[{self.method_base[cls]}]"

    def watches_globals(self) -> bool:
        return any(isinstance(e, (ir.New, ir.IsExact))
                   for f in self.module.functions for e in _all_exprs(f))

    def needs_watch(self) -> bool:
        """A dict watcher on the module dict (and the builtins dict): class guards, cached reads, or the
        entry globals of a function that holds lists (#390, re-checked through the epoch)."""
        return self.watches_globals() or bool(self.gnames) or bool(self.window_globals())

    def window_globals(self) -> list[str]:
        """#390: entry-global names of the functions that hold lists in a critical section (read
        before it, then re-checked by tp_globals_epoch, so the watcher must report their changes).
        #414: and every entry-global name in the call tree of a function that runs under the epoch
        (`_needs_epoch`)."""
        out: list[str] = []
        for f in self.module.functions:
            if f.entry_globals and _holds_lists(f):
                out += [g.name for g in f.entry_globals]
        for f in self.module.functions:
            if self.needs_epoch(f):
                out += _tree_globals(f, self.functions)
        return list(dict.fromkeys(out))

    def _init_epoch(self) -> None:
        """#414: the roots (functions that run under the epoch) and the members of their call trees.
        A root is `_needs_epoch`, or a pure function without list copies that has an entry global and is
        a member of a root's tree: inside the tree it must poll (leader decision 2026-11-15), which a
        snapshot holder does not, and outside a tree a function that polls with an entry global needs
        the epoch to notice a handler rebinding it. A new root's tree lies inside the tree it is a
        member of, so one pass is the closure."""
        base = [f for f in self.module.functions if _needs_epoch(f, self.functions)]
        members = {g.name for f in base for g in _tree(f, self.functions) if g.pure is True}
        self._roots = {f.name for f in base} | {
            n for n in members if self.functions[n].entry_globals and not _holds_lists(self.functions[n])}
        self._members = members

    def needs_epoch(self, f: ir.Function) -> bool:
        """#414: `f` runs under the dict-watcher epoch (`_init_epoch`)."""
        if self._roots is None:
            self._init_epoch()
        return f.name in self._roots

    def tree_member(self, f: ir.Function) -> bool:
        """#414: `f` is pure and in the call tree of a function that runs under the epoch, so its polls
        compare the tree epoch when one is published (`_FnGen.tree`)."""
        if self._roots is None:
            self._init_epoch()
        return f.name in self._members

    def touches_tree(self, f: ir.Function) -> bool:
        """#414: `f`'s call tree has a member of an epoch tree, so a wrapper of `f` that is not a root hides
        any outer epoch tree from it (a finalizer can run that wrapper inside one)."""
        if self._roots is None:
            self._init_epoch()
        if f.name not in self._touches:
            self._touches[f.name] = any(g.name in self._members for g in _tree(f, self.functions))
        return self._touches[f.name]

    def int_index(self, v: int) -> int:
        if v not in self.int_consts:
            self.int_consts.append(v)
        return self.int_consts.index(v)

    def gslot_index(self, name: str) -> int:
        if name not in self.gnames:
            self.gnames.append(name)
        return self.gnames.index(name)

    def name_index(self, s: str) -> int:
        if s not in self.names:
            self.names.append(s)
        return self.names.index(s)

    def kw_index(self, kw: tuple[str, ...]) -> int:
        for k in kw:
            self.name_index(k)
        if kw not in self.kwtuples:
            self.kwtuples.append(kw)
        return self.kwtuples.index(kw)


def generate(module: ir.Module, source_path: Path, display_path: str | None = None) -> str:
    """One C file implementing `module`; `source_path` is the original Python source, embedded.

    `display_path` is the path embedded as the code object's filename (tracebacks of the interpreted
    fallback): the module's path relative to the project root, posix separators (#112). It never
    defaults to the absolute host path, so the C does not depend on where the project was built;
    left out, it is the file name.
    """
    source_path = Path(source_path)
    display_path = source_path.name if display_path is None else display_path
    source = source_path.read_text(encoding="utf-8")
    # SPEC N-8 / #152: the continuations of every snapshot holder's loops run at import beside the
    # module's own code, so an OSR-style exit finds them in the module dict
    from typedpython import resume as _resume
    source = source + _resume.resume_sources(module)
    mg = _ModGen(module)
    mg.display_path = display_path       # the file name of a compiled numpy RuntimeWarning (#220)
    for f in module.functions:
        _check_function(f, mg.functions)
    for f in module.functions:
        mg.name_index(f.name)
    bodies = [_FnGen(mg, f).generate() for f in module.functions]
    bodies += [_FnGen(mg, mg.functions[n], rmode="p" if mg.functions[n].returns is Type.OBJ else "c").generate()
               for n in sorted(mg.rvariants)]
    init_name = module.name.rpartition(".")[2]
    if not (init_name.isascii() and init_name.isidentifier()):
        raise CGenError(f"module name {module.name!r} cannot name a PyInit_ function")

    out: list[str] = []
    w = out.append
    w(f"/* Generated by typedpython.cgen from {source_path.name}, do not edit. */")
    w("#define PY_SSIZE_T_CLEAN")
    w("#include <Python.h>")
    w("#include <stddef.h>")
    w("#include <stdint.h>")
    w("#if PY_VERSION_HEX < 0x030E0000")
    w('#error "typedpython extensions need CPython 3.14 or newer (tp_runtime.h reads the 3.14/3.15 _co_monitoring layout)"')
    w("#endif")
    w('#include "tp_runtime.h"')
    w("")
    w("#if !defined(_MSC_VER) || defined(__clang__)    /* cl.exe warns on an unknown pragma */")
    w("#pragma STDC FP_CONTRACT OFF")
    w("#endif")
    if any(f.fastmath for f in module.functions):
        w("/* SPEC N-8 (#153, #332): per-function `@compiled(fastmath=True)` opt-in (NOT CPython-identical). */")
        w("#if defined(__clang__)")
        w("#define TP_FASTMATH_BEGIN _Pragma(\"clang fp reassociate(on) contract(fast)\")")
        w("#define TP_FASTMATH_END _Pragma(\"clang fp reassociate(off) contract(off)\")")
        w("#elif defined(__GNUC__)")
        # The same scope as clang (#368): reassociation and FMA contraction only.
        # associative-math takes effect only with no-signed-zeros and no-trapping-math; never
        # fast-math, whose finite-math-only folds `x != x` and isnan away.
        w("#define TP_FASTMATH_BEGIN _Pragma(\"GCC push_options\") _Pragma(\"GCC optimize("
          "\\\"associative-math,no-signed-zeros,no-trapping-math,fp-contract=fast\\\")\")")
        w("#define TP_FASTMATH_END _Pragma(\"GCC pop_options\")")
        w("#elif defined(_MSC_VER)")
        # cl.exe has no reassociation-only switch: float_control(precise, off) is /fp:fast, which also
        # folds `x != x` away (Windows CI, #368). So MSVC gets FMA contraction only.
        w("#define TP_FASTMATH_BEGIN __pragma(fp_contract(on))")
        w("#define TP_FASTMATH_END __pragma(fp_contract(off))")
        w("#else")
        w("#define TP_FASTMATH_BEGIN")
        w("#define TP_FASTMATH_END")
        w("#endif")
    w("")
    w(f"static const char tp_source[] =\n    {c_source_init(source)};")
    w(f"static const char tp_source_path[] = {c_string(display_path)};")
    w("")
    n_names, n_kw = len(mg.names), len(mg.kwtuples)
    w("/* Module state: interned names (globals, attributes, keywords, function names) and the")
    w("   kwnames tuples of keyword calls. Owned by the module; released in tp_clear. */")
    w("typedef struct {")
    w(f"    PyObject *names[{n_names + 1}];")
    w(f"    PyObject *orig_code[{n_names + 1}];   /* strong: code of __typedpython_interpreted__[names[k]] (SPEC N-14) */")
    w(f"    PyObject *kwnames[{n_kw + 1}];")
    w(f"    PyObject *classes[{len(module.classes) + 1}];      /* strong refs; NULL when not compiled */")
    w(f"    int cls_ok[{len(module.classes) + 1}];")
    w(f"    PyMemberDef *slots[{mg.n_slots + 1}];     /* owned by the classes above */")
    w(f"    PyObject *descrs[{mg.n_slots + 1}];       /* strong: the member descriptor of each slot */")
    w(f"    tp_class_rt cls_rt[{len(module.classes) + 1}];  /* version-tag / global guard state */")
    w("    int watch_id1;                  /* dict watcher id + 1 on the module dict; 0 = none */")
    w("    PyObject *breaker;              /* `lambda: None`; calling it runs the eval breaker (#141) */")
    w(f"    PyObject *ints[{len(mg.int_consts) + 1}];             /* strong: the int constants boxed once (SPEC N-13) */")
    w(f"    tp_gslot gc[{len(mg.gnames) + 1}];             /* cached global/builtin reads (SPEC N-13) */")
    w("    PyObject *builtins;             /* strong: the builtins dict the module source ran with; NULL: none */")
    w("    PyObject *buf_types[5];         /* strong: array.array, numpy.ndarray, np.float64, np.int64, np.bool_ (buffer arrays #149, #220); NULL: not importable */")
    w("    PyObject *mtype;                /* strong: the descriptor type of compiled methods; NULL: none */")
    w(f"    PyObject *mdescrs[{mg.n_methods + 1}];        /* strong: the installed descriptor of each method */")
    w("    PyObject *math;                 /* strong: the math module captured at init (#673); NULL: none */")
    w("} tp_state;")
    w("")
    w("static const char *const tp_name_strings[] = {")
    for s in mg.names:
        w(f"    {c_string(s)},")
    w("    NULL")
    w("};")
    w("")
    for cd in module.classes:
        items = "".join(f"{c_string(x)}, " for x in cd.fields)
        w(f"static const char *const tp_fields_{mg.class_index[cd.name]}[] = {{{items}NULL}};")
    for cd in module.classes:
        items = "".join(f"{c_string(f.name[len(cd.name) + 1:])}, " for f in mg.methods_of[cd.name])
        w(f"static const char *const tp_mnames_{mg.class_index[cd.name]}[] = {{{items}NULL}};")
    names = "".join(f"{c_string(cd.name)}, " for cd in module.classes)
    w(f"static const char *const tp_class_names[] = {{{names}NULL}};")
    watch = ([cd.name for cd in module.classes] + list(mg.gnames) + (["__builtins__"] if mg.gnames else [])
             + mg.window_globals())
    w("static const char *const tp_watch_names[] = {" + "".join(f"{c_string(x)}, " for x in dict.fromkeys(watch)) + "NULL};")
    w("")
    if mg.n_methods:
        w(_TEMPLATE_METHOD_TYPE)
    if mg.needs_watch():
        w("/* Dict watcher of the module dict and its builtins dict (tp_globals_watch): a class name or a cached")
        w("   global changed. */")
        w("static int tp_watch_cb(PyDict_WatchEvent event, PyObject *dict, PyObject *key, PyObject *value)")
        w("{")
        w("    (void)dict; (void)value;")
        w(f"    {_watch_event_stmt()}")
        w("}")
        w("")
    for f in module.functions:
        w(_impl_signature(f) + ";")
        if f.name in mg.bounded:
            w(_impl_signature(f, fast=True) + ";")
    for n in sorted(mg.rvariants):
        w(_region_signature(mg.functions[n]) + ";")
    w("")
    w(_TEMPLATE_REDO)
    if any(f.imports_math for f in module.functions):
        w(_TEMPLATE_IMPORT_MATH)
    for b in bodies:
        w(b)
    # method table
    w("static PyMethodDef tp_methods[] = {")
    for f in mg.plain:
        w(f"    {{{c_string(f.name)}, (PyCFunction)(void (*)(void)){_ident('tp_wrap', f.name)}, "
          f"METH_FASTCALL | METH_KEYWORDS, NULL}},")
    w("#ifdef TP_TRACE_FAST")
    w('    {"__tp_trace_fast_hits__", (PyCFunction)tp_trace_fast_hits, METH_NOARGS, NULL},')
    w("#endif")
    w("    {NULL, NULL, 0, NULL}")
    w("};")
    w("")
    if module.classes:
        w(_class_info_function(mg))
    if mg.has_par:
        w(_par_stats_function())
    if mg.rvariants:
        w(_region_stats_functions())
    w(_exec_function(mg))
    w(_state_functions(mg))
    w("static PyModuleDef_Slot tp_slots[] = {")
    w("    {Py_mod_exec, (void *)tp_exec},")
    w("#ifdef Py_GIL_DISABLED")
    w("    {Py_mod_gil, Py_MOD_GIL_NOT_USED},  /* free-threaded safe: runtime/API.md \"Free-threaded CPython\" */")
    w("#endif")
    w("    {0, NULL}")
    w("};")
    w("")
    w("static struct PyModuleDef tp_moduledef = {")
    w(f"    PyModuleDef_HEAD_INIT, {c_string(module.name)}, NULL, sizeof(tp_state), NULL, tp_slots,")
    w("    tp_traverse, tp_clear, tp_free")
    w("};")
    w("")
    w(f"PyMODINIT_FUNC PyInit_{init_name}(void) {{ return PyModuleDef_Init(&tp_moduledef); }}")
    return "\n".join(out) + "\n"


def _check_function(f: ir.Function, functions: dict[str, ir.Function]) -> None:
    deopting = [e for e in _all_exprs(f) if _can_deopt(e, functions)]
    if ir.direct_writer(f):
        # #255 (d2): a failed Unbox leaves through the statement exit (`_FnGen._stmt_exit`)
        deopting = [e for e in deopting if not isinstance(e, ir.Unbox)]
    if deopting and not f.pure:
        raise CGenError(f"{f.name}: a node that can deopt ({type(deopting[0]).__name__}) in an "
                        "impure function (ir.py: only a pure function may deopt after entry)")
    if deopting and not f.may_deopt:
        raise CGenError(f"{f.name}: may_deopt is False but a node can deopt "
                        f"({type(deopting[0]).__name__})")
    effects = [e for e in _all_exprs(f) if _is_effect(e)]
    # a store into a local array is not an effect (ir.py "Local arrays"); into a parameter it is
    stores = [s for s in _walk_stmts(f.body)
              if (isinstance(s, ir.StoreIndex) and f.locals.get(s.array) not in ir.ARRAYS)
              or isinstance(s, (ir.FieldSet, ir.StoreItem, ir.ForObj, ir.ObjListAppend))]
    if f.pure and (effects or stores):
        what = type(effects[0]).__name__ if effects else type(stores[0]).__name__
        raise CGenError(f"{f.name}: marked pure but contains an effect ({what})")
    for e in _all_exprs(f):
        if isinstance(e, (ir.BinOp, ir.UnaryOp)) and e.proven:
            checked = (e.op in _PROVEN_OPS if isinstance(e, ir.BinOp)
                       else e.op is ir.UnaryOpKind.NEG)
            operand = e.left if isinstance(e, ir.BinOp) else e.operand
            if not checked or operand.type is not Type.I64:
                raise CGenError(f"{f.name}: proven is set on {e.op.name} of {operand.type} "
                                "(ir.py: I64 ADD/SUB/MUL, FLOORDIV/MOD by a power of two, and NEG "
                                "only)")
            if isinstance(e, ir.BinOp) and e.op in _SHIFT_OPS and _pow2_shift(e.right) is None:
                raise CGenError(f"{f.name}: proven {e.op.name} needs a Const power-of-two divisor "
                                f"(ir.py), got {e.right!r}")
        if isinstance(e, ir.Call):
            callee = functions.get(e.function)
            if callee is None:
                raise CGenError(f"{f.name}: Call of {e.function!r}, which is not compiled here")
            if any(isinstance(p, ir.ArrayParam) for p in callee.params):
                raise CGenError(f"{f.name}: Call of {e.function!r}, which takes array params")
            if e.redo:
                if callee.returns not in (Type.F64, Type.BOOL, Type.NONE) and not (
                        callee.returns is Type.I64 and e.type is Type.INT):
                    raise CGenError(f"{f.name}: redo Call of {e.function!r}, which returns "
                                    f"{callee.returns} (ir.py: F64, BOOL or NONE, or I64 as an INT)")
                if not callee.pure:
                    raise CGenError(f"{f.name}: redo Call of impure {e.function!r} "
                                    "(redoing it could repeat an effect)")
            elif (callee.may_deopt or callee.entry_globals or _has_cls_param(callee)) and not f.pure:
                raise CGenError(f"{f.name}: Call of deopting {e.function!r} from an impure caller "
                                "without redo")
    if f.entry_globals:
        _check_entry_globals(f, functions)
    n_arrays = sum(isinstance(p, ir.ArrayParam) and p.buffer is None for p in f.params)
    if ir.direct_lists(f):
        _check_direct_lists(f, functions)
    elif n_arrays > 2:
        raise CGenError(f"{f.name}: {n_arrays} array parameters; at most two (CPython offers one- and "
                        "two-object critical sections only, and a third lock could suspend the others)")
    if _holds_lists(f):
        why = _window_wait(f, functions)
        if why is not None:
            raise CGenError(f"{f.name}: {why} can wait inside the lists' critical section, which "
                            "would suspend it (#390)")
    _check_entry_order(f, functions)
    for p in f.params:
        if isinstance(p, ir.ArrayParam):
            if p.type not in ir.ARRAYS:
                raise CGenError(f"{f.name}: array param {p.name} has type {p.type}")
            if p.buffer not in _BUFFER_KINDS:
                raise CGenError(f"{f.name}: array param {p.name} has buffer kind {p.buffer!r}")
            if p.stored and f.pure:
                raise CGenError(f"{f.name}: array param {p.name} is stored into in a pure function")
        elif p.type not in _CT or p.type is Type.INT:
            raise CGenError(f"{f.name}: param {p.name} has type {p.type}")
        elif p.cls is not None and p.type is not Type.OBJ:
            raise CGenError(f"{f.name}: param {p.name} has a class guard but type {p.type}")
        elif p.optional and p.cls is None:
            raise CGenError(f"{f.name}: param {p.name} is optional without a class")


def _holds_lists(f: ir.Function) -> bool:
    """The wrapper copies list parameters in and holds their critical section (not ir.direct_lists)."""
    return not ir.direct_lists(f) and any(isinstance(p, ir.ArrayParam) and p.buffer is None
                                          for p in f.params)


def _window_wait(f: ir.Function, functions: dict[str, ir.Function], seen=None) -> str | None:
    """#390: a node in `f`'s call tree that can wait for another object's critical section while the
    caller holds its lists' section (a wait detaches and suspends that section): an OBJ Global (the
    cached read's fill and tp_global lock the module dict), IsExact and CheckMethod (their slow paths
    look the class or method up in a dict), or a Call of a function with an entry global the caller
    does not hold itself (read at the call; a held one is passed, `ev_Call`). The root's own entry
    globals are read before the lock (tp_eg_snapshot). A redo of a deopting callee is not a wait
    here: it never runs inside the window (#390 item 5, `_FnGen._stmt_exit`)."""
    seen = set() if seen is None else seen
    if f.name in seen:
        return None
    seen.add(f.name)
    for e in _all_exprs(f):
        if isinstance(e, ir.Global):
            return f"global {e.name}"
        if isinstance(e, (ir.IsExact, ir.CheckMethod)):
            return f"{type(e).__name__} of {e.cls}"
        if isinstance(e, ir.Call):
            callee = functions.get(e.function)
            if callee is None:
                continue
            own = {g.name: g.type for g in f.entry_globals}
            read = [g for g in callee.entry_globals if own.get(g.name) is not g.type]
            if read:
                return f"a call of {e.function}, whose entry global {read[0].name} is read there"
            why = _window_wait(callee, functions, seen)
            if why is not None:
                return f"{why} in {e.function}"
    return None


def _is_closed(f: ir.Function, functions: dict[str, ir.Function], seen=None) -> bool:
    """ir.Function.entry_globals: runs no user code, no effect node, Calls only to closed
    functions, so nothing can rebind a module global while it runs."""
    seen = set() if seen is None else seen
    if f.name in seen:
        return True
    seen.add(f.name)
    if any(isinstance(s, (ir.StoreItem, ir.ForObj)) for s in _walk_stmts(f.body)):
        return False
    for e in _all_exprs(f):
        if _is_effect(e):
            return False
        if isinstance(e, ir.Call):
            callee = functions.get(e.function)
            if callee is None or not _is_closed(callee, functions, seen):
                return False
    return True


def _epoch_check() -> bool:
    """#414: the single mutation point of the epoch check at the end of a call that runs under the
    epoch (wrapper and impure Call site). Tests set it to False to see the deterministic observations
    fail; False also turns off the same comparison at the polls (`_tree_polls`), so the mutant has no
    epoch check anywhere. Always True in a build."""
    return True


def _poll_epoch_check() -> bool:
    """#414 polls (leader decision 2026-11-15; agent proposal, not owner-confirmed): the single mutation
    point of the epoch comparison at the polls of an epoch tree and of the flag that keeps an exception a
    poll raised. False: polls in the tree run the breaker without comparing (a loop on a stale snapshot
    does not end), nothing publishes the tree epoch, and the end check clears any exception after a
    change (a handler's KeyboardInterrupt is lost). Tests set it to False; always True in a build."""
    return True


def _tree_polls() -> bool:
    """#414: the polls of an epoch tree compare its epoch (both mutation points on)."""
    return _poll_epoch_check() and _epoch_check()


def _tree(f: ir.Function, functions: dict[str, ir.Function]) -> list[ir.Function]:
    """`f` and every function its C to C Calls reach (each once)."""
    out, seen, todo = [], set(), [f]
    while todo:
        g = todo.pop()
        if g.name in seen:
            continue
        seen.add(g.name)
        out.append(g)
        todo += [functions[e.function] for e in _all_exprs(g)
                 if isinstance(e, ir.Call) and e.function in functions]
    return out


def _shared_reads(g: ir.Function, functions: dict[str, ir.Function]) -> list[str]:
    """#414: the nodes of `g`'s own body, other than its entry globals, that read state another thread
    can change, at their place in program order: an OBJ Global, the class global of IsExact and New, a
    class dict (CheckMethod), an object slot (FieldGet), an element or the length of a list read element
    by element (ir.direct_lists), and a Call of a callee with an entry global `g` does not hold itself
    (read at the Call). Not counted: list copies (their critical section freezes them), the buffer
    elements of `array.array` / numpy (CPython does not order them, design 4.3.6 사 (2)), guards whose
    failure only selects the interpreted path (Param.cls, CheckExact)."""
    out = []
    direct = {p.name for p in g.params if isinstance(p, ir.ArrayParam) and p.buffer is None} \
        if ir.direct_lists(g) else set()
    own = {p.name: p.type for p in g.entry_globals}
    for e in _all_exprs(g):
        if isinstance(e, ir.Global):
            out.append(f"the global {e.name}")
        elif isinstance(e, (ir.IsExact, ir.New, ir.CheckMethod)):
            out.append(f"{type(e).__name__} of {e.cls}")
        elif isinstance(e, ir.FieldGet):
            out.append(f"the field {e.cls}.{e.field}")
        elif isinstance(e, (ir.Index, ir.Len)) and e.array in direct:
            out.append(f"the list {e.array}")
        elif isinstance(e, ir.Call) and e.function in functions:
            read = [p for p in functions[e.function].entry_globals if own.get(p.name) is not p.type]
            if read:
                out.append(f"the entry global {read[0].name} of {e.function}, read at the call")
    return out


def _tree_globals(f: ir.Function, functions: dict[str, ir.Function]) -> list[str]:
    """Every entry-global name read in `f`'s call tree (at its entry or at a Call)."""
    return list(dict.fromkeys(p.name for g in _tree(f, functions) for p in g.entry_globals))


def _needs_epoch(f: ir.Function, functions: dict[str, ir.Function]) -> bool:
    """#414 (SPEC N-8; agent proposal, not confirmed): `f` is pure, holds no list copy, and its call
    tree reads more than one entry-global name, or one and any other shared state (`_shared_reads`,
    callee entry globals not counted twice). Such a call runs under the dict-watcher epoch and is redone
    interpreted when the epoch moved. One name and nothing else needs nothing: every read can be placed
    at the instant it was made (design 4.3.6 아, case 4)."""
    if f.pure is not True or _holds_lists(f):
        return False
    names = _tree_globals(f, functions)
    if not names:
        return False
    if len(names) > 1:
        return True
    return any(not why.startswith("the entry global ")
               for g in _tree(f, functions) for why in _shared_reads(g, functions))


def _check_entry_order(f: ir.Function, functions: dict[str, ir.Function]) -> None:
    """#414: a function with entry globals that cannot redo (it holds list copies, or has an effect)
    reads nothing else another thread can change after entry, anywhere in its call tree (the verifier's
    `verify/entry-global-order`, re-checked here)."""
    if not f.entry_globals or (f.pure is True and not _holds_lists(f)):
        return
    for g in _tree(f, functions):
        why = _shared_reads(g, functions)
        if why:
            where = "" if g is f else f" (in {g.name})"
            raise CGenError(f"{f.name}: its entry globals are read once at entry and {why[0]}{where} is "
                            "read after it, which another thread can write after rebinding one of them (#414)")


def _check_direct_lists(f: ir.Function, functions: dict[str, ir.Function]) -> None:
    """#255 (ir.direct_lists): what a function with three or more lists read element by element may
    not have. A pure one (d1) deopts on an element of another type; one with an effect
    (`ir.direct_writer`, d2) never deopts after entry and calls only pure callees without entry
    globals (the per-statement rule itself is checked where each exit is emitted, `_stmt_exit`)."""
    why = None
    writer = ir.direct_writer(f)
    calls = [functions.get(e.function) for e in _all_exprs(f) if isinstance(e, ir.Call)]
    if writer and f.may_deopt:
        why = "may_deopt is True (nothing may deopt after an effect; a failed read leaves instead)"
    elif not writer and not f.may_deopt:
        why = "may_deopt is False (every element read can deopt)"
    elif f.entry_globals:
        why = f"entry global {f.entry_globals[0].name} (it would be read once at entry)"
    elif any(isinstance(p, ir.ArrayParam) and (p.buffer is not None or (p.stored and not writer)
                                                or p.type not in _ARRAY_PFX) for p in f.params):
        why = "a buffer parameter, a stored list or a list of another element type"
    elif writer and any(c is None or c.pure is not True or c.entry_globals for c in calls):
        why = "a call of a callee that is not pure or has an entry global"
    elif any(isinstance(e, ir.CopyArray) and any(q.name == e.src for q in f.params) for e in _all_exprs(f)):
        why = "a CopyArray of a list parameter"
    elif any(isinstance(s, ir.ForRange) and s.par is not None for s in _walk_stmts(f.body)):
        why = "a parallel loop"
    if why is not None:
        raise CGenError(f"{f.name}: three or more list parameters are read element by element (#255), "
                        f"which rules out {why}")


def _check_entry_globals(f: ir.Function, functions: dict[str, ir.Function]) -> None:
    names = [g.name for g in f.entry_globals]
    if len(set(names)) != len(names):
        raise CGenError(f"{f.name}: entry_globals lists a name twice")
    taken = {p.name for p in f.params} | set(f.locals)
    for g in f.entry_globals:
        if not isinstance(g, ir.Param) or g.type not in ir.SCALARS:
            raise CGenError(f"{f.name}: entry global {g.name} must be a scalar Param, not {g.type}")
        if g.name in taken:
            raise CGenError(f"{f.name}: entry global {g.name} is also a parameter or local")
    for s in _walk_stmts(f.body):
        if isinstance(s, ir.Assign) and s.target in names:
            raise CGenError(f"{f.name}: assignment to entry global {s.target}")
        if isinstance(s, ir.ForRange) and s.var in names:
            raise CGenError(f"{f.name}: entry global {s.var} used as a range variable")
    if not _is_closed(f, functions):
        raise CGenError(f"{f.name}: entry_globals in a function that is not closed (it can run "
                        "user code, which could rebind the global between entry and use)")


def _impl_signature(f: ir.Function, fast: bool = False) -> str:
    params = ["PyObject *tp_module"]
    if fast:
        params.append("int tp_fd")              # compiled frames of this fast tree, itself included
    else:
        params.append("PyThreadState *tp_ts")   # the caller's one thread-state lookup (#125)
    params.append("tp_tls *tp_t")               # its one TLS-address lookup (#125)
    for p in f.params:
        if isinstance(p, ir.ArrayParam):
            params.append(f"{'tp_buf' if p.buffer else _ARRAY_CT[p.type]} *{_ident('l', p.name)}")
        elif p.type is Type.OBJ:
            params.append(f"PyObject *{_ident('p', p.name)}")
        else:
            params.append(f"{_CT[p.type]} {_ident('l', p.name)}")
    for g in f.entry_globals:                  # read and unboxed by the caller (wrapper or Call)
        params.append(f"{_CT[g.type]} {_ident('l', g.name)}")
    if f.returns is not Type.NONE:
        ct = _CT[f.returns]
        params.append(f"{ct}{'' if ct.endswith('*') else ' '}*tp_out")
    if fast:
        return f"static inline int {_ident('tp_fimpl', f.name)}({', '.join(params)})"
    return f"static int {_ident('tp_impl', f.name)}({', '.join(params)})"


def _impl_call_args(f: ir.Function, fd: str | None = None) -> str:
    """The arguments that forward an impl's own parameters to another impl of the same signature
    (`fd`: the value of a fast twin's `tp_fd`)."""
    args = ["tp_module"] + ([fd] if fd is not None else []) + ["tp_t"]
    for p in f.params:
        args.append(_ident("l" if isinstance(p, ir.ArrayParam) or p.type is not Type.OBJ else "p", p.name))
    args += [_ident("l", g.name) for g in f.entry_globals]
    if f.returns is not Type.NONE:
        args.append("tp_out")
    return ", ".join(args)


_RWIDTH = {"i64": 8, "f64": 8, "ref": 4, "bool": 1}
_RCT = {"i64": "int64_t", "f64": "double", "bool": "uint8_t"}


def _region_layout(kinds: tuple[str, ...]) -> tuple[int, int, tuple[int, ...]]:
    """SPEC N-12c step 3: the compact node layout of a region class. Fields are placed widest first (8-byte
    scalars, 4-byte links, 1-byte bools), so each is naturally aligned with no padding between them; the
    node is aligned to its widest field and to 4 at least (a link counts in 4-byte units) and padded to a
    multiple of that, and is never empty (two nodes never share an address)."""
    order = sorted(range(len(kinds)), key=lambda i: -_RWIDTH[kinds[i]])
    offs = [0] * len(kinds)
    pos = 0
    for i in order:
        offs[i] = pos
        pos += _RWIDTH[kinds[i]]
    align = max([4] + [_RWIDTH[k] for k in kinds])
    size = max(align, (pos + align - 1) // align * align)
    return size, align, tuple(offs)


def _rdest(node: str, off: int) -> str:
    """The link field at byte offset `off` of region node `node`: where a child's link is stored (SPEC
    N-12c steps 2 and 3). One helper so the tests can mutate it."""
    return f"(tp_rlink *)({node} + {off})"


def _rlink_store(dst: str, v: str) -> str:
    """C expression: store node `v` (or NULL) into link field `dst`; 0 when the offset leaves the extent
    (the caller deopts). One helper so the tests can mutate it."""
    return f"tp_rlink_set({dst}, {v})"


def _rlink_load(p: str, off: int) -> str:
    """C expression: the node (or NULL) that the link at byte offset `off` of node `p` holds."""
    return f"tp_rlink_get((const tp_rlink *)({p} + {off}))"


def _rscalar(p: str, off: int, kind: str) -> str:
    """C lvalue: the scalar field of kind `kind` at byte offset `off` of node `p`."""
    return f"*({_RCT[kind]} *)({p} + {off})"


def _region_signature(f: ir.Function) -> str:
    """The internal entry of a region producer (takes the region, returns a region pointer) or consumer
    (takes region pointers): no Python name, no wrapper, reachable only from compiled pure code
    (SPEC N-12b)."""
    params = ["PyObject *tp_module", "PyThreadState *tp_ts", "tp_tls *tp_t"]
    if f.returns is Type.OBJ:
        params.append("tp_region *tp_r")
    for p in f.params:
        params.append(f"tp_rptr {_ident('l', p.name)}" if p.type is Type.OBJ
                      else f"{_CT[p.type]} {_ident('l', p.name)}")
    params.append("tp_rptr *tp_out" if f.returns is Type.OBJ else f"{_CT[f.returns]} *tp_out")
    return f"static int {_ident('tp_rimpl', f.name)}({', '.join(params)})"


def _region_stats_functions() -> str:
    return "\n".join([
        "static PyObject *tp_region_stats_fn(PyObject *tp_module, PyObject *tp_unused)",
        "{",
        "    uint64_t tp_v[3];",
        "    (void)tp_module; (void)tp_unused;",
        "    tp_region_stats(tp_v);",
        "    return Py_BuildValue(\"(KKK)\", (unsigned long long)tp_v[0], (unsigned long long)tp_v[1], (unsigned long long)tp_v[2]);",
        "}",
        "",
        "static PyObject *tp_region_chunks_fn(PyObject *tp_module, PyObject *tp_unused)",
        "{",
        "    uint64_t tp_v[2];",
        "    (void)tp_module; (void)tp_unused;",
        "    tp_region_chunk_stats(tp_v);",
        "    return Py_BuildValue(\"(KK)\", (unsigned long long)tp_v[0], (unsigned long long)tp_v[1]);",
        "}",
        "",
        "static PyObject *tp_region_fail_fn(PyObject *tp_module, PyObject *tp_n)",
        "{",
        "    long long tp_v = PyLong_AsLongLong(tp_n);",
        "    (void)tp_module;",
        "    if (tp_v == -1 && PyErr_Occurred()) return NULL;",
        "    tp_region_set_fail((int64_t)tp_v);",
        "    Py_RETURN_NONE;",
        "}",
        "",
        "static PyMethodDef tp_region_stats_def = {\"__typedpython_region_stats__\", tp_region_stats_fn, METH_NOARGS, NULL};",
        "static PyMethodDef tp_region_chunks_def = {\"__typedpython_region_chunks__\", tp_region_chunks_fn, METH_NOARGS, NULL};",
        "static PyObject *tp_region_bytes_fn(PyObject *tp_module, PyObject *tp_unused)",
        "{",
        "    (void)tp_module; (void)tp_unused;",
        "    return PyLong_FromUnsignedLongLong((unsigned long long)tp_region_bytes());",
        "}",
        "",
        "static PyObject *tp_region_extent_fn(PyObject *tp_module, PyObject *tp_n)",
        "{",
        "    long long tp_v = PyLong_AsLongLong(tp_n);",
        "    (void)tp_module;",
        "    if (tp_v == -1 && PyErr_Occurred()) return NULL;",
        "    tp_region_set_extent((int64_t)tp_v);",
        "    Py_RETURN_NONE;",
        "}",
        "",
        "static PyMethodDef tp_region_bytes_def = {\"__typedpython_region_bytes__\", tp_region_bytes_fn, METH_NOARGS, NULL};",
        "static PyMethodDef tp_region_extent_def = {\"__typedpython_region_extent__\", tp_region_extent_fn, METH_O, NULL};",
        "static PyMethodDef tp_region_fail_def = {\"__typedpython_region_fail_after__\", tp_region_fail_fn, METH_O, NULL};",
        "",
    ])


# --- function bodies -----------------------------------------------------------------------------

class _FnGen:
    def __init__(self, mg: _ModGen, f: ir.Function, fast: bool = False, rmode: str | None = None):
        self.mg, self.f = mg, f
        self.fast = fast                            # the uncounted twin of a bounded function
        # SPEC N-12b: "p" / "c": the internal region entry of a producer / consumer (OBJ values are
        # region pointers, never counted references); `rgs`: the region variables of a host's sites
        self.rmode = rmode
        self.rgs: list[str] = []
        self.host = bool(f.regions) and not fast and rmode is None and bool(mg.rvariants)
        self.lines: list[str] = []
        self.depth = 1
        self.temps: list[tuple[str, str]] = []      # (C type, name)
        self.arrays = {p.name: p for p in f.params if isinstance(p, ir.ArrayParam)}
        # #255: a pure function with three or more lists reads them element by element (no copy-in)
        self.direct = {p.name for p in f.params if isinstance(p, ir.ArrayParam) and p.buffer is None} \
            if ir.direct_lists(f) else set()
        # #255 (d2): with an effect too; then a failed element read or Unbox leaves (`_stmt_exit`)
        self.writer = ir.direct_writer(f)
        self.par_defs: list[str] = []               # outlined region bodies (SPEC N-15), emitted before the impl
        self.in_par = False                         # emitting a region worker's body (no Python API)
        self.local_arrays: dict[str, Type] = {}       # name -> F64_ARRAY / I64_ARRAY
        self.brk: list = []                    # per open loop: goto label for `break`, or None
        self.label_n = 0
        self.used_labels: set = set()
        self.types: dict[str, Type] = {}
        for p in f.params:
            if not isinstance(p, ir.ArrayParam):
                self.types[p.name] = p.type
        for g in f.entry_globals:              # the body reads each as Local(name)
            self.types[g.name] = g.type
        for name, t in f.locals.items():
            if name in self.arrays or (name in self.types and self.types[name] is not t):
                raise CGenError(f"{f.name}: local {name} conflicts with a parameter")
            if t in ir.ARRAYS:
                if name in self.types:
                    raise CGenError(f"{f.name}: local array {name} conflicts with a parameter")
                self.local_arrays[name] = t
                continue
            if t not in _CT:
                raise CGenError(f"{f.name}: local {name} has type {t}")
            self.types[name] = t
        # SPEC N-12a: a virtual object lives as one OBJ C local per field (`_vfield`), no object
        self.virtual: dict[str, str] = {}
        for x in f.virtual:
            classes = {e.value.cls for e in _assigns(f.body) if e.target == x
                       and isinstance(e.value, ir.New)}
            if len(classes) != 1 or self.types.get(x) is not Type.OBJ:
                raise CGenError(f"{f.name}: virtual local {x} is not assigned one New class")
            self.virtual[x] = next(iter(classes))
            for k in range(len(mg.cls(f.name, self.virtual[x]).fields)):
                self.types[_vfield(x, k)] = Type.OBJ
        # SPEC N-8 / #152: a snapshot holder polls with an OSR-style exit when every loop has a
        # continuation and every continuation parameter maps to a live C value. Otherwise it keeps
        # the #141 rule (no poll), which is correct but starves other threads during its loops.
        self.osr_sites: dict[int, ir.Resume] = {}
        self.osr_ctx: list[tuple[int, str, str, int]] = []   # enclosing ForRange: (site, var, stop, step)
        self.osr = self._osr_plan()
        # SPEC N-12c step 1 (#440): a host's OBJ locals are region locals (`t = make(d); ... check(t)`),
        # proved by the verifier: each holds a region pointer, owns one region variable (reset at each
        # assignment, freed on every exit by tp_exit) and is read only as a consumer's region argument
        self.rlocals: dict[str, str] = {}
        if self.host:
            for name, t in f.locals.items():
                if t is Type.OBJ and name not in self.virtual:
                    self.rlocals[name] = f"tp_rgl{len(self.rlocals)}"
            if self.rlocals and (self.osr or f.entry_globals or f.resumes):
                raise CGenError(f"{f.name}: a region local in a function with a snapshot or continuation")
            self.rgs.extend(self.rlocals.values())
        # #414: a call that runs under the epoch is not a snapshot holder for its entry globals (`snapshot`):
        # its polls run the eval breaker (leader decision 2026-11-15) and a moved epoch deopts the whole
        # call there (it is pure), so it needs no OSR-style exit
        self.epoch = rmode is None and mg.needs_epoch(f)
        if self.epoch:
            self.osr = False
        # #414: a member of an epoch tree polls with the epoch comparison (`tp_epoch_poll_slow`): a deopt
        # return is legal in it (pure), and it returns 1 only while a tree epoch is published, that is
        # inside an epoch-checked call whose entering frame takes the 1 (`_poll_epoch_check` is the mutant)
        self.tree = _tree_polls() and f.pure is True and mg.tree_member(f)
        # #390 item 5: every Call of a function with an effect that holds lists leaves through the
        # statement exit of the source statement being emitted (`cur_stmt`, ir.Stmt.stmt)
        self.stmt_exits = rmode is None and resume.needs_stmt_exits(f)
        self.cur_stmt: int | None = None
        # the per-statement rule (#255 (d2), #390 item 5): source statements that have already
        # stored or bound a received local (in emission order); an exit of one of them is refused
        self.committed: set = set()
        self.exit_label: str | None = None    # the shared exit tail of the IR statement being emitted
        # #426: scalar local -> its numpy taint flag (taint.py); empty without a numpy buffer parameter
        self.np_flags = taint.flags(f) if _exit_numpy_scalars() else {}

    # emit primitives

    def emit(self, line: str) -> None:
        self.lines.append("    " * self.depth + line)

    def tmp(self, ctype: str) -> str:
        name = f"tp_t{len(self.temps)}"
        self.temps.append((ctype, name))
        return name

    def check(self, call: str) -> None:
        """A helper with the 0 / 1 deopt / -1 error convention."""
        self.emit(f"tp_s = {call};")
        self.emit("if (tp_s != 0) { tp_rc = tp_s; goto tp_exit; }")

    def fail(self) -> None:
        self.emit("{ tp_rc = -1; goto tp_exit; }")

    def st_Raise(self, s: ir.Raise) -> None:
        """#663: the error a builtin raises where comprehensions.py wrote its loop (`min()` / `max()` of an empty
        iterable): the builtin exception with CPython's fixed message, then the error exit."""
        if s.obj is not None or s.value is not None or s.kind != "ValueError":
            raise CGenError(f"{self.f.name}: the extension back end raises only a builtin's fixed ValueError")
        self.emit(f"PyErr_SetString(PyExc_ValueError, {c_string(s.message)});")
        self.fail()

    # ownership helpers, the only places that create or drop references (see module docstring)

    def _own_new(self, call: str) -> str:
        """A fresh temporary owning the new reference `call` returns (NULL -> error exit)."""
        t = self.tmp("PyObject *")
        self.emit(f"{t} = {call};")
        self.emit(f"if ({t} == NULL) {{ tp_rc = -1; goto tp_exit; }}")
        return t

    def _own_copy(self, local: str) -> str:
        """A fresh temporary owning a new reference to what an OBJ local holds."""
        t = self.tmp("PyObject *")
        self.emit(f"{t} = Py_NewRef({local});")
        return t

    def _own_move(self, dst: str, t: str) -> None:
        """Move temporary `t` into local `dst`, releasing the reference `dst` held."""
        self.emit(f"{{ PyObject *tp_old = {dst}; {dst} = {t}; {t} = NULL; tp_release(&tp_old); }}")

    def _own_move_out(self, t: str) -> None:
        """Move temporary `t` into the caller's `*tp_out` (Return of OBJ)."""
        self.emit(f"*tp_out = {t}; {t} = NULL;")

    def _own_release(self, *ts: str) -> None:
        for t in ts:
            self.emit(f"tp_release(&{t});")

    def _own_release_all(self) -> list[str]:
        if self.rmode:                       # region pointers are not counted references
            return []
        objs = [_ident("l", n) for n, t in self.types.items() if t is Type.OBJ and n not in self.rlocals]
        objs += [n for ct, n in self.temps if ct == "PyObject *"]
        out = [f"    tp_release(&{n});" for n in objs]
        ints = [_ident("l", n) for n, t in self.types.items() if t is Type.INT]
        ints += [n for ct, n in self.temps if ct == "tp_int"]
        out += [f"    tp_int_release(&{n});" for n in ints]
        # local arrays and array temporaries: freed on every exit (ok, error, deopt); idempotent
        arrs = [(_ident("l", n), t) for n, t in self.local_arrays.items()]
        arrs += [(n, _CT_ARRAY_REV[ct]) for ct, n in self.temps if ct in _CT_ARRAY_REV]
        out += [f"    {_ARRAY_PFX[t]}_free(&{n});" for n, t in arrs]
        return out

    # expressions: return a C expression naming the value (a literal, a scalar local, or a temp);
    # OBJ results are always owned temporaries.

    def ev(self, e: ir.Expr) -> str:
        if self.rmode and e.type is Type.OBJ:
            return self._rev(e)
        m = getattr(self, "ev_" + type(e).__name__, None)
        if m is None:
            raise CGenError(f"{self.f.name}: no lowering for {type(e).__name__}")
        return m(e)

    def ev_Const(self, e: ir.Const) -> str:
        if e.type is Type.BOOL:
            return "1" if e.value else "0"
        if e.type is Type.I64:
            return _i64_lit(e.value)
        if e.type is Type.F64:
            return _f64_lit(e.value)
        if e.type is Type.OBJ:
            if e.value is None:
                return self._own_copy("Py_None")
            if isinstance(e.value, bool):
                return self._own_copy("Py_True" if e.value else "Py_False")
            if type(e.value) is str and "\0" not in e.value:
                # a str constant: the interned object the module state holds (names table)
                return self._own_copy(f"tp_st->names[{self.mg.name_index(e.value)}]")
            raise CGenError(f"{self.f.name}: OBJ constant {e.value!r} (use Box of a scalar Const)")
        raise CGenError(f"{self.f.name}: constant of type {e.type}")

    def ev_Local(self, e: ir.Local) -> str:
        t = self.types.get(e.name)
        if t is None:
            raise CGenError(f"{self.f.name}: unknown local {e.name}")
        if t is not e.type:
            raise CGenError(f"{self.f.name}: local {e.name} is {t}, read as {e.type}")
        if t is Type.OBJ:
            return self._own_copy(_ident("l", e.name))
        if t is Type.INT:                 # an owned copy, like an OBJ local (the native case is two loads)
            c = self.tmp("tp_int")
            self.emit(f"tp_int_copy(&{c}, &{_ident('l', e.name)});")
            return c
        return _ident("l", e.name)

    def ev_BinOp(self, e: ir.BinOp) -> str:
        lt, rt = e.left.type, e.right.type
        if lt is not rt:
            raise CGenError(f"{self.f.name}: BinOp operands {lt} and {rt}")
        a, b = self.ev(e.left), self.ev(e.right)
        if lt is Type.INT:
            if e.op not in _INT_OP or e.proven or e.type is not Type.INT:
                raise CGenError(f"{self.f.name}: BinOp {e.op.name} on INT operands")
            t = self.tmp("tp_int")
            self.emit(f"tp_s = {_INT_OP[e.op]}(&{a}, &{b}, &{t});")
            self.emit(f"tp_int_release(&{a}); tp_int_release(&{b});")
            self.emit("if (tp_s != 0) { tp_rc = -1; goto tp_exit; }")
            return t
        if lt is Type.F64 and (e.op in _I64_BITWISE or e.op in (ir.BinOpKind.LSHIFT,
                                                                 ir.BinOpKind.RSHIFT)):
            raise CGenError(f"{self.f.name}: {e.op.value} on {lt} operands (an OBJ operation)")
        if lt is Type.I64 and e.op in _I64_BITWISE:
            if e.proven or e.type is not Type.I64:
                raise CGenError(f"{self.f.name}: BinOp {e.op.name} on I64 operands")
            t = self.tmp("int64_t")                 # SPEC N-16: no overflow, no deopt
            self.emit(f"{t} = {a} {_I64_BITWISE[e.op]} {b};")
            return t
        if lt is Type.I64:
            t = self.tmp("double" if e.op is ir.BinOpKind.TRUEDIV else "int64_t")
            if e.proven and e.op in _SHIFT_OPS:
                # a >= 0 and the divisor is 2**k (verifier): Python's // and % equal >> and &
                k = _pow2_shift(e.right)
                if e.op is ir.BinOpKind.FLOORDIV:
                    self.emit(f"{t} = {a} >> {k};")
                else:
                    self.emit(f"{t} = {a} & {_i64_lit((1 << k) - 1)};")
            elif e.proven:
                self.emit(f"tp_proven({e.op.name.lower()}, {a}, {b}, {t});")
            elif e.np and e.op in _NP_I64_OP:
                # #220: numpy's int64 / // % (division by zero, INT64_MIN // -1): a deopt, the
                # interpreter then warns (the verifier allows it in a pure function only)
                self.check(f"{_NP_I64_OP[e.op]}({a}, {b}, &{t})")
            else:
                self.check(f"{_I64_OP[e.op]}({a}, {b}, &{t})")
            return t
        if lt is Type.F64 and e.np:
            t = self.tmp("double")
            self.emit(f"tp_s = tp_np_f64({_NP_F64_CODE[e.op]}, {a}, {b}, &{t});")
            if self.f.pure:
                # #220: numpy would warn: the interpreter redoes the call and emits it
                self.emit("if (tp_s != 0) { tp_rc = 1; goto tp_exit; }")
            else:
                fi = self.mg.name_index(self.mg.display_path)
                self.emit(f"if (tp_s != 0 && tp_np_warn(tp_module, tp_s, \"{_NP_NAME[e.op]}\", "
                          f"tp_st->names[{fi}], {e.line}) != 0) {{ tp_rc = -1; goto tp_exit; }}")
            return t
        if lt is Type.F64:
            t = self.tmp("double")
            if e.op in _F64_INLINE:
                self.emit(f"{t} = {a} {_F64_INLINE[e.op]} {b};")
            else:
                self.check(f"{_F64_OP[e.op]}({a}, {b}, &{t})")
            return t
        if lt is Type.OBJ:
            t = self.tmp("PyObject *")
            op = _OBJ_OP[e.op] if not e.inplace else f"TP_BINOP_I{e.op.name}"
            self.emit(f"{t} = tp_binop_obj({a}, {b}, {op});")
            self._own_release(a, b)
            self.emit(f"if ({t} == NULL) {{ tp_rc = -1; goto tp_exit; }}")
            return t
        raise CGenError(f"{self.f.name}: BinOp on {lt}")

    def ev_UnaryOp(self, e: ir.UnaryOp) -> str:
        ot = e.operand.type
        v = self.ev(e.operand)
        if ot is Type.INT and e.op in (ir.UnaryOpKind.NEG, ir.UnaryOpKind.POS):
            if e.proven or e.type is not Type.INT:
                raise CGenError(f"{self.f.name}: {e.op} of INT")
            if e.op is ir.UnaryOpKind.POS:
                return v                    # the operand's temporary is the result
            t = self.tmp("tp_int")
            self.emit(f"tp_s = tp_int_neg(&{v}, &{t});")
            self.emit(f"tp_int_release(&{v});")
            self.emit("if (tp_s != 0) { tp_rc = -1; goto tp_exit; }")
            return t
        if e.op is ir.UnaryOpKind.INVERT:      # SPEC N-16
            if e.proven or e.type is not ot or ot not in (Type.I64, Type.INT):
                raise CGenError(f"{self.f.name}: INVERT of {ot}")
            if ot is Type.I64:
                t = self.tmp("int64_t")
                self.emit(f"{t} = ~({v});")
                return t
            t = self.tmp("tp_int")
            self.emit(f"tp_s = tp_int_invert(&{v}, &{t});")
            self.emit(f"tp_int_release(&{v});")
            self.emit("if (tp_s != 0) { tp_rc = -1; goto tp_exit; }")
            return t
        if e.op is ir.UnaryOpKind.NOT:
            if ot is not Type.BOOL:
                raise CGenError(f"{self.f.name}: NOT of {ot}")
            t = self.tmp("int")
            self.emit(f"{t} = !({v});")
            return t
        if ot is Type.I64 and e.op is ir.UnaryOpKind.NEG:
            t = self.tmp("int64_t")
            if e.proven:
                self.emit(f"tp_proven_neg({v}, {t});")
            else:
                self.check(f"tp_neg_i64({v}, &{t})")
            return t
        if ot is Type.F64 and e.op is ir.UnaryOpKind.NEG:
            t = self.tmp("double")
            self.emit(f"{t} = -({v});")
            return t
        if ot in (Type.I64, Type.F64) and e.op is ir.UnaryOpKind.POS:
            t = self.tmp(_CT[ot])
            self.emit(f"{t} = {v};")
            return t
        raise CGenError(f"{self.f.name}: {e.op} of {ot}")

    def ev_Compare(self, e: ir.Compare) -> str:
        lt, rt = e.left.type, e.right.type
        a, b = self.ev(e.left), self.ev(e.right)
        t = self.tmp("int")
        if lt is Type.INT and rt is Type.INT:
            self.emit(f"{t} = tp_int_cmp(&{a}, &{b}, {_PYCMP[e.op]});")
            self.emit(f"tp_int_release(&{a}); tp_int_release(&{b});")
            self.emit(f"if ({t} < 0) {{ tp_rc = -1; goto tp_exit; }}")
        elif lt is rt and lt in ir.SCALARS:
            self.emit(f"{t} = ({a}) {e.op.value} ({b});")
        elif (lt, rt) == (Type.I64, Type.F64):
            self.emit(f"{t} = tp_cmp_i64_f64({a}, {b}, {_PYCMP[e.op]});")
        elif (lt, rt) == (Type.F64, Type.I64):
            self.emit(f"{t} = tp_cmp_f64_i64({a}, {b}, {_PYCMP[e.op]});")
        else:
            raise CGenError(f"{self.f.name}: Compare of {lt} and {rt} (OBJ uses CompareObj)")
        return t

    def ev_CompareObj(self, e: ir.CompareObj) -> str:
        if e.left.type is not Type.OBJ or e.right.type is not Type.OBJ:
            raise CGenError(f"{self.f.name}: CompareObj operands must be OBJ (Box scalars)")
        a, b = self.ev(e.left), self.ev(e.right)
        t = self.tmp("int")
        self.emit(f"{t} = tp_compare_bool({a}, {b}, {_PYCMP[e.op]});")
        self._own_release(a, b)
        self.emit(f"if ({t} < 0) {{ tp_rc = -1; goto tp_exit; }}")
        return t

    def _short_circuit(self, e, take_right_if: str) -> str:
        if e.left.type is not Type.BOOL or e.right.type is not Type.BOOL:
            raise CGenError(f"{self.f.name}: And/Or on non-BOOL operands")
        t = self.tmp("int")
        a = self.ev(e.left)
        self.emit(f"{t} = {a};")
        self.emit(f"if ({take_right_if}{t}) {{")
        self.depth += 1
        b = self.ev(e.right)
        self.emit(f"{t} = {b};")
        self.depth -= 1
        self.emit("}")
        return t

    def ev_Cond(self, e: ir.Cond) -> str:
        """#677: `then if cond else orelse` of two ints, floats or bools: only the chosen branch is evaluated."""
        if e.type not in (Type.I64, Type.F64, Type.BOOL) or e.then.type is not e.type \
                or e.orelse.type is not e.type or e.cond.type is not Type.BOOL:
            raise CGenError(f"{self.f.name}: Cond of {e.type}")
        t = self.tmp(_CT[e.type])
        c = self.ev(e.cond)
        self.emit(f"if ({c}) {{")
        self.depth += 1
        a = self.ev(e.then)
        self.emit(f"{t} = {a};")
        self.depth -= 1
        self.emit("} else {")
        self.depth += 1
        b = self.ev(e.orelse)
        self.emit(f"{t} = {b};")
        self.depth -= 1
        self.emit("}")
        return t

    def ev_And(self, e: ir.And) -> str:
        return self._short_circuit(e, "")

    def ev_Or(self, e: ir.Or) -> str:
        return self._short_circuit(e, "!")

    def ev_Truth(self, e: ir.Truth) -> str:
        if e.operand.type is not Type.OBJ:
            raise CGenError(f"{self.f.name}: Truth of {e.operand.type}")
        o = self.ev(e.operand)
        t = self.tmp("int")
        self.emit(f"{t} = tp_truth({o});")
        self._own_release(o)
        self.emit(f"if ({t} < 0) {{ tp_rc = -1; goto tp_exit; }}")
        return t

    def ev_ToFloat(self, e: ir.ToFloat) -> str:
        if e.explicit and e.operand.type is Type.F64:
            return self.ev(e.operand)
        if e.operand.type is not Type.I64:
            raise CGenError(f"{self.f.name}: ToFloat of {e.operand.type}")
        v = self.ev(e.operand)
        t = self.tmp("double")
        self.emit(f"{t} = tp_i64_to_f64({v});")
        return t

    def ev_ToInt(self, e: ir.ToInt) -> str:
        if e.operand.type is not Type.I64 or e.type is not Type.INT:
            raise CGenError(f"{self.f.name}: ToInt of {e.operand.type}")
        v = self.ev(e.operand)
        t = self.tmp("tp_int")
        self.emit(f"{t}.v = {v}; {t}.big = NULL;")
        return t

    def ev_ObjToFloat(self, e: ir.ObjToFloat) -> str:
        if e.operand.type is not Type.OBJ:
            raise CGenError(f"{self.f.name}: ObjToFloat of {e.operand.type}")
        o = self.ev(e.operand)
        t = self.tmp("double")
        self.emit(f"tp_s = tp_obj_to_f64({o}, &{t});")
        self._own_release(o)
        self.emit("if (tp_s != 0) { tp_rc = -1; goto tp_exit; }")
        return t

    def ev_Box(self, e: ir.Box) -> str:
        ot = e.operand.type
        k = e.operand.operand if isinstance(e.operand, ir.ToInt) else e.operand
        if isinstance(k, ir.Const) and k.type is Type.I64 and ot in (Type.I64, Type.INT):
            # a constant is boxed once, at module exec (SPEC N-13), and read from module state
            return self._own_copy(f"tp_st->ints[{self.mg.int_index(k.value)}]")
        if ot is Type.INT:
            v = self.ev(e.operand)
            t = self._own_new(f"tp_int_box(&{v})")
            self.emit(f"tp_int_release(&{v});")
            return t
        if ot not in _BOX:
            raise CGenError(f"{self.f.name}: Box of {ot}")
        v = self.ev(e.operand)
        if e.np is not None:
            if e.np.type is not Type.BOOL:
                raise CGenError(f"{self.f.name}: Box np flag of {e.np.type}")
            flag = self.ev(e.np)
            return self._own_new(f"({flag} ? tp_box_np(tp_st->buf_types[{_NP_SLOT[ot]}], "
                                 f"{_BOX[ot]}({v})) : {_BOX[ot]}({v}))")
        return self._own_new(f"{_BOX[ot]}({v})")

    def ev_Unbox(self, e: ir.Unbox) -> str:
        if self.rmode:
            op = e.operand
            if not isinstance(op, ir.FieldGet):
                raise CGenError(f"{self.f.name}: region Unbox of {type(op).__name__}")
            idx = self.mg.cls(self.f.name, op.cls).fields.index(op.field)
            kind = self.mg.rfield.get(op.cls, ())[idx:idx + 1]
            if kind != (ir.REGION_SCALAR_KINDS.get(e.type),):
                raise CGenError(f"{self.f.name}: region field {op.cls}.{op.field} is {kind}, read as {e.type}")
            p = self._r_ptr_name(op.obj)
            self._rguard(op.cls)
            t = self.tmp(_CT[e.type])
            self.emit(f"{t} = {_rscalar(p, self.mg.rlayout[op.cls][2][idx], kind[0])};")
            return t
        if e.operand.type is not Type.OBJ or e.type not in _UNBOX:
            raise CGenError(f"{self.f.name}: Unbox {e.operand.type} -> {e.type}")
        if self.writer and isinstance(e.operand, ir.Global):
            # #255 (d2): a scalar module global read at its use (LOAD_GLOBAL: the module dict, then
            # builtins). Missing or of another type: leave at the start of this statement; the
            # interpreter then raises NameError or computes with the other type itself.
            k = self.mg.name_index(e.operand.name)
            g = self.mg.gslot_index(e.operand.name)
            o, t = self.tmp("PyObject *"), self.tmp(_CT[e.type])
            self.emit(f"{o} = tp_gcache_global(&tp_st->gc[{g}], tp_dict, tp_st->builtins, "
                      f"tp_st->names[{k}], tp_st->watch_id1 > 0);")
            self.emit(f"if ({o} == NULL) {{ if (!PyErr_ExceptionMatches(PyExc_NameError)) {{ tp_rc = -1; goto tp_exit; }} "
                      "PyErr_Clear(); tp_s = 1; }")
            self.emit(f"else {{ tp_s = {_UNBOX[e.type]}({o}, &{t}); tp_release(&{o}); }}")
            self._stmt_exit(f"the global {e.operand.name}")
            self.emit("if (tp_s != 0) { tp_rc = tp_s; goto tp_exit; }")
            return t
        o = self.ev(e.operand)
        t = self.tmp(_CT[e.type])
        self.emit(f"tp_s = {_UNBOX[e.type]}({o}, &{t});")
        self._own_release(o)
        if self.writer:
            self._stmt_exit("an Unbox")        # #255 (d2): leave, never deopt after an effect
        self.emit("if (tp_s != 0) { tp_rc = tp_s; goto tp_exit; }")
        return t

    def ev_MathCall(self, e: ir.MathCall) -> str:
        if len(e.args) != _MATH[e.func] or any(a.type is not Type.F64 for a in e.args):
            raise CGenError(f"{self.f.name}: math.{e.func.value} arguments")
        args = [self.ev(a) for a in e.args]
        t = self.tmp("double")
        a = e.args[0]
        of_int = "_of_int" if e.func is ir.MathFunc.LOG and isinstance(a, ir.ToFloat) and not a.explicit \
            and a.operand.type in (Type.I64, Type.INT) else ""
        self.check(f"tp_math_{e.func.value}{of_int}({', '.join(args)}, &{t})")
        return t

    def ev_Call(self, e: ir.Call) -> str | None:
        callee = self.mg.functions[e.function]
        if e.function in self.mg.rvariants:
            if self.rmode:
                return self._rcall(e)
            if self.host and callee.returns is not Type.OBJ and any(
                    (isinstance(a, ir.Call) and a.function in self.mg.rvariants and a.type is Type.OBJ)
                    or (isinstance(a, ir.Local) and a.name in self.rlocals) for a in e.args):
                return self._host_call(e)
        if len(e.args) != len(callee.params):
            raise CGenError(f"{self.f.name}: Call of {e.function} with {len(e.args)} args")
        args = []
        owned = []
        values = []                             # the evaluated arguments, for a redo
        int_args = []                           # INT arguments of an i64 parameter (redo only)
        for p, a in zip(callee.params, e.args):
            int_arg = a.type is Type.INT and p.type is Type.I64 and e.redo
            if a.type is not p.type and not int_arg:
                raise CGenError(f"{self.f.name}: Call {e.function} arg {p.name}: {a.type} for {p.type}")
            if a.type is Type.OBJ:
                vo = self._borrow_operand(a, "Call argument")      # rule 3a
                v = vo[0]
                owned.append(vo)
            else:
                v = self.ev(a)
            values.append(v)
            if int_arg:
                args.append(f"{v}.v")
                int_args.append(v)
            else:
                args.append(v)
        t = ti = None
        self.emit("tp_s = 0;")
        if not self.f.pure and not self.fast:
            # user code ran in this impure caller and may have started tracing since our own entry
            # (SPEC N-14): the callee runs interpreted, through the redo below
            self.emit(_traced_call(self.mg, callee, "tp_s = 1;"))
        for v in int_args:
            # a promoted INT does not fit the callee's i64 parameter: the callee's deopt, redone below
            self.emit(f"if ({v}.big != NULL) tp_s = 1;")
        # The callee's entry globals (ir.Function.entry_globals) are its entry guards: read them
        # here, at the callee's entry. A mismatch is the callee's deopt (tp_s = 1), handled below
        # exactly as a deopt inside the callee. One this caller also holds as an entry global of the
        # same type (verify `covers`) is passed from the caller's snapshot: not read again, so it
        # cannot wait for the module dict inside a lists' critical section (#390) and the callee sees
        # the value the caller sees.
        own = {g.name: g.type for g in self.f.entry_globals}
        # #414: an impure caller with no entry global of its own calling a function that runs under the
        # epoch: the epoch and the callee's entry globals are read here, in the module dict's section,
        # and checked when the callee returns (a change: the callee's deopt, redone below)
        epoch = (self.f.pure is not True and not self.f.entry_globals and not _holds_lists(self.f)
                 and self.mg.needs_epoch(callee))
        ce = None
        if epoch:
            ce = self.tmp("uint64_t")
            args += self._eg_snapshot(callee.entry_globals, ce)
        else:
            for g in callee.entry_globals:
                if own.get(g.name) is g.type:
                    args.append(_ident("l", g.name))
                else:
                    # #414: inside a pure caller the read is the module dict's only (an epoch tree
                    # watches the module dict, not builtins); a missing name is the callee's deopt
                    args.append(self._read_entry_global(g, "tp_s = 1;", module_only=self.f.pure is True))
        if callee.returns is not Type.NONE:
            t = self.tmp(_CT[callee.returns])
            args.append(f"&{t}")
        if e.type is Type.INT:
            if callee.returns is not Type.I64 or not e.redo:
                raise CGenError(f"{self.f.name}: Call {e.function} has type INT but is not a redo "
                                "Call of an i64 function")
            ti = self.tmp("tp_int")
        self.emit("if (tp_s == 0) {")
        self.depth += 1
        enter = epoch and _tree_polls()
        if epoch:
            self._eg_test_hook("tp_s = -1;")
            self.emit("if (tp_s == 0) {")
            self.depth += 1
            if enter:
                # #414 polls: this Call enters the epoch tree, as a root's wrapper does (`wrapper`)
                te, tx, px = self.tmp("uint64_t"), self.tmp("int"), self.tmp("int")
                self.emit(f"{te} = tp_t->tree_epoch; {tx} = tp_t->poll_raised;   /* #414: the outer tree */")
                self.emit(f"tp_t->tree_epoch = {ce}; tp_t->poll_raised = 0;")
        # Depth is counted by the callee itself (tp_enter_call at its entry, issue #57).
        if self.fast:
            # the fast twin's callees are bounded too (_bounded_functions): their fast twins, uncounted
            self.emit(f"tp_s = {_ident('tp_fimpl', e.function)}(tp_module, tp_fd + 1, tp_t{''.join(', ' + x for x in args)});")
        else:
            self.emit(f"tp_s = {_ident('tp_impl', e.function)}(tp_module, tp_ts, tp_t{''.join(', ' + x for x in args)});")
        if epoch:
            if enter:
                self.emit(f"{px} = tp_t->poll_raised; tp_t->tree_epoch = {te}; tp_t->poll_raised = {tx};")
            if _epoch_check():
                # #414: a result or an exception of the callee counts only if no watched global changed
                # since the snapshot; else the callee runs interpreted (it is pure: nothing happened). An
                # exception a poll raised (a handler's) is kept
                drop = f"tp_release(&{t}); " if callee.returns is Type.OBJ else ""
                self.emit(f"if (tp_s == 0 && !tp_eg_unchanged({ce})) {{ {drop}tp_s = 1; }}")
                kept = f"!{px} && " if enter else ""
                self.emit(f"else if (tp_s < 0 && {kept}!tp_eg_unchanged({ce})) {{ PyErr_Clear(); tp_s = 1; }}")
            self.depth -= 1
            self.emit("}")
        self.depth -= 1
        self.emit("}")
        if ti is not None:
            self.emit(f"if (tp_s == 0) {{ {ti}.v = {t}; {ti}.big = NULL; }}")
        if self.stmt_exits and not _redo_inside_window():
            self._stmt_exit(f"a deopt of {callee.name}")   # #390 item 5: never redo inside the lists' window
        elif e.redo:
            self._redo_call(callee, e.args, values, t, ti)
        elif not self.f.pure:
            # a pure callee using classes returns 1 when a class check fails (module docstring,
            # rule 7): redo it interpreted; this impure caller must not deopt
            self._redo_call(callee, e.args, values, t)
        self._release_operands(*owned)
        for v in int_args:
            self.emit(f"tp_int_release(&{v});")
        self.emit("if (tp_s != 0) { tp_rc = tp_s; goto tp_exit; }")
        return ti if ti is not None else t

    def _read_entry_global(self, g: ir.Param, on_mismatch: str, on_error: str = "tp_rc = -1; goto tp_exit;",
                           guard: str = "tp_s == 0", module_only: bool = False) -> str:
        """Emit the entry read of module global `g` (tp_global, exact-type unbox, release) guarded
        by `tp_s == 0`; on a wrong type or an unbound name run `on_mismatch` (a deopt: the
        interpreted function then sees the same binding and raises CPython's own NameError where
        CPython would). `module_only` (#414, a pure caller): the module dict only, a name that is
        not a module global is a mismatch. Returns the C scalar holding the value."""
        k = self.mg.name_index(g.name)
        gv, go = self.tmp(_CT[g.type]), self.tmp("PyObject *")
        self.emit(f"if ({guard}) {{")
        if module_only:
            # #414: the module dict only (tp_eg_read): absent is a mismatch, an error is an error
            self.emit(f"    int tp_gf = tp_eg_read(tp_dict, tp_st->names[{k}], &{go});")
            self.emit(f"    if (tp_gf <= 0) {{")
            self.emit(f"        if (tp_gf < 0) {{ {on_error} }}")
            self.emit(f"        {on_mismatch}")
        else:
            self.emit(f"    {go} = tp_global(tp_dict, tp_st->names[{k}]);")
            self.emit(f"    if ({go} == NULL) {{")
            self.emit(f"        if (!PyErr_ExceptionMatches(PyExc_NameError)) {{ {on_error} }}")
            self.emit(f"        PyErr_Clear(); {on_mismatch}")
        self.emit("    } else {")
        self.emit(f"        tp_s = {_UNBOX[g.type]}({go}, &{gv});")
        self.emit(f"        tp_release(&{go});")
        self.emit(f"        if (tp_s < 0) {{ {on_error} }}")
        self.emit(f"        if (tp_s != 0) {{ {on_mismatch} }}")
        self.emit("    }")
        self.emit("}")
        return gv

    def _eg_snapshot(self, eg, epoch: str) -> list[str]:
        """#414, at a Call (guarded by `tp_s == 0`): `epoch` and the entry globals `eg` read in the module
        dict's critical section (`tp_eg_snapshot`; none: the epoch alone, still in the section). An
        unwatched module, a name that is not a module global or a value of another type is the callee's
        deopt (tp_s = 1). Returns the C scalars holding the values."""
        vals = [self.tmp(_CT[g.type]) for g in eg]
        self.emit("if (tp_s == 0) {")
        self.depth += 1
        self.emit("if (tp_st->watch_id1 <= 0) tp_s = 1;   /* #414: unwatched, the callee runs interpreted */")
        self.emit("else {")
        self.depth += 1
        if eg:
            names = ", ".join(f"tp_st->names[{self.mg.name_index(g.name)}]" for g in eg)
            self.emit(f"PyObject *const tp_gn[{len(eg)}] = {{{names}}};")
            self.emit(f"PyObject *tp_go[{len(eg)}];")
            self.emit(f"tp_s = tp_eg_snapshot(tp_dict, tp_gn, {len(eg)}, tp_go, &{epoch});")
            for j, (g, v) in enumerate(zip(eg, vals)):
                self.emit(f"if (tp_s == 0) tp_s = {_UNBOX[g.type]}(tp_go[{j}], &{v});")
            self.emit(f"for (int tp_gi = 0; tp_gi < {len(eg)}; tp_gi++) Py_XDECREF(tp_go[tp_gi]);")
        else:
            self.emit(f"tp_s = tp_eg_snapshot(tp_dict, NULL, 0, NULL, &{epoch});")
        self.emit("if (tp_s < 0) { tp_rc = -1; goto tp_exit; }")
        self.depth -= 1
        self.emit("}")
        self.depth -= 1
        self.emit("}")
        return vals

    def _eg_test_hook(self, on_error: str) -> None:
        """Tests only (-DTP_TEST_EG_HOOK, #414): run the module-level `__tp_test_eg_hook__()` after the
        entry read of a call that runs under the epoch and before its body, where another thread could
        rebind a global and then write what the body reads. Guarded by `tp_s == 0`."""
        self.emit("#ifdef TP_TEST_EG_HOOK")
        self.emit("if (tp_s == 0) { PyObject *tp_hk = NULL;")
        self.emit("    if (PyDict_GetItemStringRef(tp_dict, \"__tp_test_eg_hook__\", &tp_hk) > 0) {")
        self.emit("        PyObject *tp_hr = PyObject_CallNoArgs(tp_hk); Py_DECREF(tp_hk);")
        self.emit(f"        if (tp_hr == NULL) {{ {on_error} }} else Py_DECREF(tp_hr); }} }}")
        self.emit("#endif")

    def _redo_call(self, callee: ir.Function, arg_exprs, values: list[str], t: str | None,
                   ti: str | None = None) -> None:
        """ir.Call.redo: on the callee's deopt (tp_s == 1) run `__typedpython_interpreted__[callee]`
        on the already-evaluated arguments (boxed), count the deopt, convert the result back, and
        continue in the caller. The callee is pure, so the redo is unobservable."""
        k = self.mg.name_index(callee.name)
        self.emit("if (tp_s == 1) {")
        self.depth += 1
        boxes = []
        av = []
        for a, v in zip(arg_exprs, values):
            if a.type is Type.OBJ:
                av.append(v)                    # still owned by the caller; released after
            elif a.type is Type.INT:
                b = self._own_new(f"tp_int_box(&{v})")
                boxes.append(b)
                av.append(b)
            else:
                b = self._own_new(f"{_BOX[a.type]}({v})")
                boxes.append(b)
                av.append(b)
        rr = self.tmp("PyObject *")
        # In a fast twin the interpreted callee (a Python frame) and whatever it calls must see the
        # frames of this fast tree: count them for exactly the span that can run Python code, from
        # the call to the release of its result (module docstring, "Fast entry").
        end = "tp_depth_py_end(tp_t, tp_fd); " if self.fast else ""
        if self.fast:
            self.emit("tp_depth_py_begin(tp_t, tp_fd);")
        if av:
            self.emit(f"{{ PyObject *tp_av[{len(av)}] = {{{', '.join(av)}}};")
            self.emit(f"  {rr} = tp_cg_redo(tp_module, {k}, tp_av, {len(av)}, NULL); }}")
        else:
            self.emit(f"{rr} = tp_cg_redo(tp_module, {k}, NULL, 0, NULL);")
        self._own_release(*boxes)
        self.emit(f"if ({rr} == NULL) {{ {end}tp_rc = -1; goto tp_exit; }}")
        rt = callee.returns
        if rt is Type.NONE:
            self.emit(f"tp_s = ({rr} == Py_None) ? 0 : 1;")
            what = "None"
        elif rt is Type.OBJ:
            self.emit(f"{t} = {rr}; {rr} = NULL; tp_s = 0;")   # moved: the temp owns it now
            what = "an object"
        elif ti is not None:
            # SPEC N-13: the redone value is any int: native, or kept as the PyLong it is
            self.emit(f"tp_s = tp_int_of_exact(&{ti}, {rr});")
            what = "an int"
        else:
            self.emit(f"tp_s = {_UNBOX[rt]}({rr}, &{t});")
            what = {Type.F64: "a float", Type.BOOL: "True or False", Type.I64: "an int in i64"}[rt]
        self._own_release(rr)
        if self.fast:
            self.emit("tp_depth_py_end(tp_t, tp_fd);")
        msg = c_string(f"typedpython: the interpreted redo of {callee.name} did not return {what}")
        self.emit(f"if (tp_s != 0) {{ PyErr_SetString(PyExc_SystemError, {msg}); tp_rc = -1; goto tp_exit; }}")
        self.depth -= 1
        self.emit("}")

    def _stmt_exit(self, what: str) -> None:
        """#390 item 5 (SPEC N-8 "statement exit"): on the callee's deopt (tp_s == 1) leave at the start
        of the source statement being emitted, for its continuation (`ir.Resume.stmt`), instead of
        redoing the callee interpreted inside the lists' critical section. In a direct writer (#255
        (d2)) also on an element read of another type and a failed Unbox (`what` names the node).
        The per-statement rule: the statement must not have stored or bound a received local yet
        (`committed`), else re-executing it would repeat that. Owned temporaries are released by the
        exit block, as on every `goto tp_exit`."""
        k = self.cur_stmt
        why = resume.exit_problem(self.f, k)
        if why is None and not self.osr:
            why = "the function has no OSR-style exit"
        if why is None and k in self.committed:
            why = f"statement {k} has already stored or bound a local its continuation receives (#255)"
        if why is not None:
            if self.writer:
                raise CGenError(f"{self.f.name}: {what} would have no statement exit (#255 (d2)): {why}")
            raise CGenError(f"{self.f.name}: {what} would be redone interpreted inside "
                            f"the lists' critical section (#390 item 5): {why}")
        if self.writer:
            # #255 (d2): one exit tail per IR statement, shared by its reads (`stmts` emits it after
            # the statement: the enclosing loops' state, all the continuation takes, is the same)
            if self.exit_label is None:
                self.exit_label = f"tp_sx{self.label_n}"
                self.label_n += 1
            self.emit(f"if (tp_s == 1) goto {self.exit_label};   /* #255: leave at the start of this statement */")
            return
        self._exit_block(k)

    def _exit_block(self, k: int) -> None:
        """The statement exit of source statement `k`: its continuation called, impl returns 2."""
        r = next(x for x in self.f.resumes if x.stmt == k)
        self.emit("if (tp_s == 1) {   /* #390: leave at the start of this statement (statement exit) */")
        self.depth += 1
        self.emit("if (tp_my == NULL) { PyErr_SetString(PyExc_SystemError, "
                  "\"typedpython: a statement exit without its context\"); tp_rc = -1; goto tp_exit; }")
        self._osr_leave(r, -1, "0", write_back=True)
        self.depth -= 1
        self.emit("}")

    def _obj_operand(self, e: ir.Expr, what: str) -> str:
        if e.type is not Type.OBJ:
            raise CGenError(f"{self.f.name}: {what} on {e.type}")
        return self.ev(e)

    def _borrow_operand(self, e: ir.Expr, what: str) -> tuple[str, bool]:
        """An OBJ operand the helper only borrows (module docstring, rule 3a): (C name, owned).
        A plain OBJ local (not virtual, not a region pointer) names itself and the None constant
        names Py_None, both borrowed; anything else is an owned temporary as `_obj_operand`."""
        if e.type is not Type.OBJ:
            raise CGenError(f"{self.f.name}: {what} on {e.type}")
        if not self.rmode:
            if (isinstance(e, ir.Local) and e.name not in self.virtual
                    and self.types.get(e.name) is Type.OBJ):
                return _ident("l", e.name), False
            if isinstance(e, ir.Const) and e.value is None:
                return "Py_None", False
        return self.ev(e), True

    def _release_operands(self, *ops: tuple[str, bool]) -> None:
        self._own_release(*[n for n in (_operand_release(name, owned) for name, owned in ops)
                            if n is not None])

    def ev_Is(self, e: ir.Is) -> str:
        if self.rmode:
            a, b = self._r_ptr_name(e.left), self._r_ptr_name(e.right)
            t = self.tmp("int")
            self.emit(f"{t} = ({a} {'!=' if e.negate else '=='} {b});")
            return t
        ao = self._borrow_operand(e.left, "Is")
        bo = self._borrow_operand(e.right, "Is")
        t = self.tmp("int")
        self.emit(f"{t} = ({ao[0]} {'!=' if e.negate else '=='} {bo[0]});")
        self._release_operands(ao, bo)
        return t

    def _current(self, obj_c: str, cls: str) -> str:
        k = self._class(cls)
        fields_c, n, descrs_c = self.mg.fields_c(cls)
        return _class_current_expr(obj_c, k, fields_c, n, descrs_c)

    def _global_ok(self, cls: str) -> str:
        k = self._class(cls)
        nk = self.mg.name_index(cls)
        return (f"tp_class_global_ok(tp_dict, tp_st->names[{nk}], tp_st->classes[{k}], "
                f"&tp_st->cls_rt[{k}], tp_st->watch_id1 > 0)")

    def _slow(self, cls: str) -> None:
        """Count a failed per-access check; in a pure function it is a deopt (module docstring)."""
        self.emit(f"tp_class_note_slow(&tp_st->cls_rt[{self._class(cls)}]);")
        if self.f.pure:
            self.emit("tp_rc = 1; goto tp_exit;")

    def ev_IsExact(self, e: ir.IsExact) -> str:
        if self.rmode:                      # a region pointer has one class: exact means not None
            p = self._r_ptr_name(e.obj)
            t = self.tmp("int")
            self.emit(f"{t} = ({p} != NULL);")
            return t
        k = self._class(e.cls)
        oo = self._borrow_operand(e.obj, "IsExact")
        o = oo[0]
        t = self.tmp("int")
        self.emit(f"tp_s = {self._global_ok(e.cls)};")
        self.emit("if (tp_s < 0) { tp_rc = -1; goto tp_exit; }")
        self.emit("if (tp_s) {")
        self.emit(f"    {t} = tp_is_exact({o}, (PyTypeObject *)tp_st->classes[{k}]);")
        self.emit("} else {")
        self.depth += 1
        self._slow(e.cls)
        if not self.f.pure:
            g = self._own_new(f"tp_global(tp_dict, tp_st->names[{self.mg.name_index(e.cls)}])")
            self.emit(f"{t} = tp_is_exact({o}, (PyTypeObject *){g});")
            self._own_release(g)
        self.depth -= 1
        self.emit("}")
        self._release_operands(oo)
        return t

    def ev_CheckExact(self, e: ir.CheckExact) -> str:
        k = self._class(e.cls)
        o = self._obj_operand(e.obj, "CheckExact")
        # a deopt: legal only in a pure function (_check_function); the exit block releases `o`
        self.emit(f"if (!tp_is_exact({o}, (PyTypeObject *)tp_st->classes[{k}])) {{ tp_rc = 1; goto tp_exit; }}")
        return o

    def _list_op(self, call: str, ctype: str, obj: ir.Expr, *args: str) -> str:
        """#670: `obj` is borrowed (rule 3a); a status 1 of the helper is a deopt."""
        o = self._borrow_operand(obj, call)
        t = self.tmp(ctype)
        self.emit(f"tp_s = {call}({', '.join((o[0], *args))}, &{t});")
        self._release_operands(o)
        self.emit("if (tp_s != 0) { tp_rc = tp_s; goto tp_exit; }")
        return t

    def ev_StrSplit(self, e: ir.StrSplit) -> str:
        return self._list_op("tp_str_split", "PyObject *", e.obj)

    def ev_ListSize(self, e: ir.ListSize) -> str:
        return self._list_op("tp_list_size", "int64_t", e.obj)

    def ev_ListItem(self, e: ir.ListItem) -> str:
        return self._list_op("tp_list_item", "PyObject *", e.obj, self.ev(e.index))

    def ev_StrQuery(self, e: ir.StrQuery) -> str:
        """#670: the operands are borrowed (rule 3a); a status 1 of the helper is a deopt."""
        ops = [self._borrow_operand(x, "StrQuery") for x in (e.length, e.obj, e.text) if x is not None]
        t = self.tmp("int64_t" if e.type is Type.I64 else "int")
        self.emit(f"tp_s = tp_str_{e.kind.value}({', '.join(n for n, _ in ops)}, &{t});")
        self._release_operands(*ops)
        self.emit("if (tp_s != 0) { tp_rc = tp_s; goto tp_exit; }")
        return t

    def ev_CheckMethod(self, e: ir.CheckMethod) -> str:
        """`obj.method` is still the compiled method: `type(obj) is C` and every installed method of C
        is still the object in C's own dict (tp_methods_current); else a deopt (legal in a pure
        function only, _check_function). The receiver is checked here, before the call's other
        operands are evaluated, where LOAD_ATTR is."""
        k = self._class(e.cls)
        self.mg.method(self.f.name, e.cls, e.method)
        o = self._obj_operand(e.obj, "CheckMethod")
        names_c, n, descrs_c = self.mg.methods_c(e.cls)
        self.emit(f"tp_s = tp_methods_current({o}, tp_st->classes[{k}], &tp_st->cls_rt[{k}], "
                  f"{names_c}, {n}, {descrs_c});")
        self.emit("if (tp_s < 0) { tp_rc = -1; goto tp_exit; }")
        self.emit(f"if (!tp_s) {{ tp_class_note_slow(&tp_st->cls_rt[{k}]); tp_rc = 1; goto tp_exit; }}")
        return o

    def ev_FieldGet(self, e: ir.FieldGet) -> str:
        if isinstance(e.obj, ir.Local) and e.obj.name in self.virtual:
            cd = self.mg.cls(self.f.name, e.cls)
            if e.cls != self.virtual[e.obj.name] or e.field not in cd.fields:
                raise CGenError(f"{self.f.name}: FieldGet {e.cls}.{e.field} on virtual {e.obj.name}")
            return self._own_copy(_ident("l", _vfield(e.obj.name, cd.fields.index(e.field))))
        slot = self.mg.slot(self.f.name, e.cls, e.field)
        oo = self._borrow_operand(e.obj, "FieldGet")
        o = oo[0]
        t = self.tmp("PyObject *")
        self.emit(f"tp_s = {self._current(o, e.cls)};")
        self.emit("if (tp_s < 0) { tp_rc = -1; goto tp_exit; }")
        self.emit("if (tp_s) {")
        self.emit(f"    {t} = tp_field_get({o}, {slot});")
        self.emit("} else {")
        self.depth += 1
        self._slow(e.cls)
        if not self.f.pure:                                 # LOAD_ATTR, whatever the class is now
            self.emit(f"{t} = tp_getattr({o}, tp_st->names[{self.mg.name_index(e.field)}]);")
        self.depth -= 1
        self.emit("}")
        self._release_operands(oo)
        self.emit(f"if ({t} == NULL) {{ tp_rc = -1; goto tp_exit; }}")
        return t

    def _assign_virtual(self, s: ir.Assign) -> None:
        """`x = New(C, args)` of a virtual local: the same guards and argument order as `ev_New`
        (LOAD_GLOBAL C first, then the arguments, then the class check; a failure is a deopt, the
        function is pure), but no object: each argument moves into the field local of `x`."""
        e = s.value
        cd = self.mg.cls(self.f.name, e.cls)
        if not isinstance(e, ir.New) or len(e.args) != len(cd.fields) or not self.f.pure:
            raise CGenError(f"{self.f.name}: virtual {s.target} needs a New of {len(cd.fields)} "
                            f"fields in a pure function")
        k = self._class(e.cls)
        self.emit(f"tp_s = {self._global_ok(e.cls)};")
        self.emit("if (tp_s < 0) { tp_rc = -1; goto tp_exit; }")
        self.emit("if (!tp_s) { tp_class_note_slow(&tp_st->cls_rt[%d]); tp_rc = 1; goto tp_exit; }" % k)
        items = [self._obj_operand(a, "New argument") for a in e.args]
        self.emit(f"tp_s = {self._current('NULL', e.cls)};")
        self.emit("if (tp_s < 0) { tp_rc = -1; goto tp_exit; }")
        self.emit("if (!tp_s) { tp_class_note_slow(&tp_st->cls_rt[%d]); tp_rc = 1; goto tp_exit; }" % k)
        for i, t in enumerate(items):
            self._own_move(_ident("l", _vfield(s.target, i)), t)

    def ev_New(self, e: ir.New) -> str:
        cd = self.mg.cls(self.f.name, e.cls)
        if not cd.trivial_init:
            raise CGenError(f"{self.f.name}: New of class {e.cls}, whose __init__ is not trivial")
        if len(e.args) != len(cd.fields):
            raise CGenError(f"{self.f.name}: New {e.cls} with {len(e.args)} args for "
                            f"{len(cd.fields)} fields")
        k = self._class(e.cls)
        # LOAD_GLOBAL C comes before the arguments (module docstring, rule 5)
        gk, g = self.tmp("int"), None
        self.emit(f"tp_s = {self._global_ok(e.cls)};")
        self.emit("if (tp_s < 0) { tp_rc = -1; goto tp_exit; }")
        self.emit(f"{gk} = tp_s;")
        self.emit(f"if (!{gk}) {{")
        self.depth += 1
        self._slow(e.cls)
        if not self.f.pure:
            g = self.tmp("PyObject *")
            self.emit(f"{g} = tp_global(tp_dict, tp_st->names[{self.mg.name_index(e.cls)}]);")
            self.emit(f"if ({g} == NULL) {{ tp_rc = -1; goto tp_exit; }}")
        self.depth -= 1
        self.emit("}")
        items = [self._obj_operand(a, "New argument") for a in e.args]
        t = self.tmp("PyObject *")
        base = self.mg.slot_base[e.cls]
        av = f"{{ PyObject *tp_av[{len(items)}] = {{{', '.join(items)}}};" if items else "{ PyObject **tp_av = NULL;"
        self.emit(f"tp_s = {gk} ? {self._current('NULL', e.cls)} : 0;")
        self.emit("if (tp_s < 0) { tp_rc = -1; goto tp_exit; }")
        self.emit(av)
        self.emit("  if (tp_s) {")
        self.emit(f"      {t} = tp_new_fixed_move((PyTypeObject *)tp_st->classes[{k}], "
                  f"{f'&tp_st->slots[{base}]' if items else 'NULL'}, tp_av, {len(items)});")
        if items:                           # the object owns them now (rule 3)
            self.emit(f"      if ({t} != NULL) {{ {_moved_temps(items)} }}")
        self.emit("  } else {")
        self.depth += 1
        if self.f.pure:
            self.emit(f"if ({gk}) {{ tp_class_note_slow(&tp_st->cls_rt[{k}]); }}")
            self.emit("tp_rc = 1; goto tp_exit;")          # (g is NULL here: pure never loads it)
        else:
            self.emit(f"if ({gk}) tp_class_note_slow(&tp_st->cls_rt[{k}]);")
            # call what the global held when it was loaded: the class itself, or the rebinding
            self.emit(f"  {t} = tp_call({gk} ? tp_st->classes[{k}] : {g}, tp_av, {len(items)}, NULL);")
        self.depth -= 1
        self.emit("  } }")
        self._own_release(*items)       # emptied when moved into the slots; released on the slow path
        if g is not None:
            self._own_release(g)
        self.emit(f"if ({t} == NULL) {{ tp_rc = -1; goto tp_exit; }}")
        return t

    # -- regions (SPEC N-12b) --

    def _rguard(self, cls: str) -> None:
        """The per-access class check of a real FieldGet (`ev_FieldGet`): the class is still the one
        captured at init (version tag, slot descriptors). A change (a property installed by a signal
        handler that tp_poll ran, or by another thread) is a deopt: the host is pure, so it frees its
        region and the call is redone interpreted."""
        self.emit(f"tp_s = {self._current('NULL', cls)};")
        self.emit("if (tp_s < 0) { tp_rc = -1; goto tp_exit; }")
        self.emit("if (!tp_s) { tp_class_note_slow(&tp_st->cls_rt[%d]); tp_rc = 1; goto tp_exit; }" % self._class(cls))

    def _rev(self, e: ir.Expr, dest: str | None = None) -> str:
        """An OBJ-typed expression of a region variant: a region pointer (never a counted reference).
        With `dest` (a C lvalue of type tp_rptr), a New or a producer call writes its pointer there."""
        if isinstance(e, ir.New):
            return self._rnew(e, dest)
        if isinstance(e, ir.Call):
            return self._rcall(e, dest)
        v = self._r_ptr_name(e)
        if dest is not None:
            self.emit(f"{dest} = {v};")
        return v

    def _r_ptr_name(self, e: ir.Expr) -> str:
        if isinstance(e, ir.Local) and self.types.get(e.name) is Type.OBJ:
            return _ident("l", e.name)
        if isinstance(e, ir.Const) and e.type is Type.OBJ and e.value is None:
            return "NULL"
        if isinstance(e, ir.CheckExact):         # type(p) is C for a pointer of one class: not None
            p = self._r_ptr_name(e.obj)
            self.emit(f"if ({p} == NULL) {{ tp_rc = 1; goto tp_exit; }}")
            return p
        if isinstance(e, ir.FieldGet):
            idx = self.mg.cls(self.f.name, e.cls).fields.index(e.field)
            if self.mg.rfield.get(e.cls, ())[idx:idx + 1] != ("ref",):
                raise CGenError(f"{self.f.name}: region field {e.cls}.{e.field} is not a pointer")
            p = self._r_ptr_name(e.obj)
            self._rguard(e.cls)
            return _rlink_load(p, self.mg.rlayout[e.cls][2][idx])
        raise CGenError(f"{self.f.name}: {type(e).__name__} is not a region pointer expression")

    def _rnew(self, e: ir.New, dest: str | None = None) -> str:
        """`New(C, args)` of a producer's region variant: the same class guards and argument order as
        `_assign_virtual`, then the node comes from the region. A failed allocation is a deopt.

        Destination passing (SPEC N-12c step 2): the node is allocated before its arguments are
        evaluated (an allocation is not Python-visible), its pointer is written to `dest` (the slot the
        caller holds the result in) at once, and each pointer argument is stored into its link field
        `_rdest(node, off)` right after it is built (SPEC N-12c step 3: a link is a 4-byte self-relative
        offset, so the parent encodes it; a link that leaves the extent is a deopt). Arguments are still
        evaluated left to right; the class guard after them stays where it was. A node is never read
        before the producer returned 0: any other exit frees the region and the host deopts."""
        kinds = self.mg.rfield.get(e.cls)
        if self.rmode != "p" or kinds is None or len(e.args) != len(kinds):
            raise CGenError(f"{self.f.name}: New {e.cls} is not a region New")
        k = self._class(e.cls)
        self.emit(f"tp_s = {self._global_ok(e.cls)};")
        self.emit("if (tp_s < 0) { tp_rc = -1; goto tp_exit; }")
        self.emit("if (!tp_s) { tp_class_note_slow(&tp_st->cls_rt[%d]); tp_rc = 1; goto tp_exit; }" % k)
        size, align, offs = self.mg.rlayout[e.cls]
        t = self.tmp("tp_rptr")
        self.emit(f"{t} = tp_region_alloc(tp_r, {size}, {align});")
        self.emit(f"if ({t} == NULL) {{ tp_rc = 1; goto tp_exit; }}")        # allocation failure: deopt
        if dest is not None:
            self.emit(f"{dest} = {t};")
        for i, (a, kind) in enumerate(zip(e.args, kinds)):
            if kind == "ref":
                v = self._rev(a)
                self.emit(f"if (!{_rlink_store(_rdest(t, offs[i]), v)}) {{ tp_rc = 1; goto tp_exit; }}")
            elif kind == "bool":
                self.emit(f"{_rscalar(t, offs[i], kind)} = (uint8_t)({self.ev(a.operand)} != 0);")
            else:
                self.emit(f"{_rscalar(t, offs[i], kind)} = {self.ev(a.operand)};")
        self.emit(f"tp_s = {self._current('NULL', e.cls)};")
        self.emit("if (tp_s < 0) { tp_rc = -1; goto tp_exit; }")
        self.emit("if (!tp_s) { tp_class_note_slow(&tp_st->cls_rt[%d]); tp_rc = 1; goto tp_exit; }" % k)
        return t

    def _rcall(self, e: ir.Call, dest: str | None = None) -> str:
        """A Call of a region variant from a region variant: producers share the caller's region. With
        `dest`, a producer writes its root pointer into that slot itself (destination passing)."""
        callee = self.mg.functions[e.function]
        args = ["tp_r"] if callee.returns is Type.OBJ else []
        for p, a in zip(callee.params, e.args):
            args.append(self._r_ptr_name(a) if p.type is Type.OBJ else self.ev(a))
        if dest is not None and callee.returns is Type.OBJ:
            t, out = dest, (dest[1:] if dest.startswith("*") else f"&{dest}")
        else:
            t = self.tmp("tp_rptr" if callee.returns is Type.OBJ else _CT[callee.returns])
            out = f"&{t}"
        self.emit(f"tp_s = {_ident('tp_rimpl', e.function)}(tp_module, tp_ts, tp_t"
                  f"{''.join(', ' + x for x in args)}, {out});")
        self.emit("if (tp_s != 0) { tp_rc = tp_s; goto tp_exit; }")
        return t

    def _host_call(self, e: ir.Call) -> str:
        """A region site: consumer call `check(make(d))` of a pure host. Each producer call argument gets
        a region variable of its own, opened right before the producer runs, ended right after the
        consumer returned (the value is a scalar, so no pointer outlives it) and freed on every exit by
        the common exit block."""
        callee = self.mg.functions[e.function]
        args, opened = [], []
        for p, a in zip(callee.params, e.args):
            if p.type is not Type.OBJ:
                args.append(self.ev(a))
                continue
            if isinstance(a, ir.Local) and a.name in self.rlocals:
                args.append(_ident("l", a.name))         # a region local: its region stays open
                continue
            if not (isinstance(a, ir.Call) and a.function in self.mg.rvariants):
                raise CGenError(f"{self.f.name}: region argument of {e.function} is not a producer call")
            rg = f"tp_rg{len(self.rgs)}"
            self.rgs.append(rg)
            pargs = [self.ev(x) for x in a.args]
            t = self.tmp("tp_rptr")
            self.emit(f"tp_region_open(&{rg});")
            self.emit(f"tp_s = {_ident('tp_rimpl', a.function)}(tp_module, tp_ts, tp_t, &{rg}"
                      f"{''.join(', ' + x for x in pargs)}, &{t});")
            self.emit("if (tp_s != 0) { tp_rc = tp_s; goto tp_exit; }")
            args.append(t)
            opened.append(rg)
        out = self.tmp(_CT[callee.returns])
        self.emit(f"tp_s = {_ident('tp_rimpl', e.function)}(tp_module, tp_ts, tp_t"
                  f"{''.join(', ' + x for x in args)}, &{out});")
        for rg in opened:
            self.emit(f"tp_region_end(&{rg});")
        self.emit("if (tp_s != 0) { tp_rc = tp_s; goto tp_exit; }")
        return out

    def _assign_rlocal(self, s: ir.Assign) -> None:
        """`t = make(...)` of a region local (SPEC N-12c step 1): the producer's arguments are evaluated
        first (they may read the old tree through a consumer), then the local's region is ended (counted)
        and reopened, which rewinds its chunks, and the producer builds the new tree in it. The old
        pointer is never read again: every read of `t` is after this assignment (verifier)."""
        a = s.value
        if not (isinstance(a, ir.Call) and a.function in self.mg.rvariants and a.type is Type.OBJ):
            raise CGenError(f"{self.f.name}: region local {s.target} is not assigned a producer call")
        rg = self.rlocals[s.target]
        pargs = [self.ev(x) for x in a.args]
        lt = _ident("l", s.target)
        self.emit(f"tp_region_end(&{rg});")
        self.emit(f"tp_region_open(&{rg});")
        self.emit(f"{lt} = NULL;")
        self.emit(f"tp_s = {_ident('tp_rimpl', a.function)}(tp_module, tp_ts, tp_t, &{rg}"
                  f"{''.join(', ' + x for x in pargs)}, &{lt});")
        self.emit("if (tp_s != 0) { tp_rc = tp_s; goto tp_exit; }")

    def _class(self, name: str) -> int:
        self.mg.cls(self.f.name, name)
        return self.mg.class_index[name]

    def ev_Global(self, e: ir.Global) -> str:
        # LOAD_GLOBAL through the per-name cache, revalidated by the dict-watcher epoch (SPEC N-13)
        k = self.mg.name_index(e.name)
        g = self.mg.gslot_index(e.name)
        return self._own_new(f"tp_gcache_global(&tp_st->gc[{g}], tp_dict, tp_st->builtins, "
                             f"tp_st->names[{k}], tp_st->watch_id1 > 0)")

    def ev_GetAttr(self, e: ir.GetAttr) -> str:
        if e.obj.type is not Type.OBJ:
            raise CGenError(f"{self.f.name}: GetAttr on {e.obj.type}")
        o = self.ev(e.obj)
        k = self.mg.name_index(e.name)
        t = self.tmp("PyObject *")
        self.emit(f"{t} = tp_getattr({o}, tp_st->names[{k}]);")
        self._own_release(o)
        self.emit(f"if ({t} == NULL) {{ tp_rc = -1; goto tp_exit; }}")
        return t

    def ev_CallObject(self, e: ir.CallObject) -> str:
        if e.callee.type is not Type.OBJ or any(a.type is not Type.OBJ for a in e.args):
            raise CGenError(f"{self.f.name}: CallObject operands must be OBJ")
        if len(e.kwnames) > len(e.args) or len(set(e.kwnames)) != len(e.kwnames):
            raise CGenError(f"{self.f.name}: CallObject kwnames {e.kwnames}")
        callee = self.ev(e.callee)                      # CPython evaluates the callee first
        args = [self.ev(a) for a in e.args]
        npos = len(e.args) - len(e.kwnames)
        kw = f"tp_st->kwnames[{self.mg.kw_index(tuple(e.kwnames))}]" if e.kwnames else "NULL"
        t = self.tmp("PyObject *")
        if args:
            self.emit(f"{{ PyObject *tp_av[{len(args)}] = {{{', '.join(args)}}};")
            self.emit(f"  {t} = tp_call({callee}, tp_av, {npos}, {kw}); }}")
        else:
            self.emit(f"{t} = tp_call({callee}, NULL, 0, NULL);")
        self._own_release(callee, *args)
        self.emit(f"if ({t} == NULL) {{ tp_rc = -1; goto tp_exit; }}")
        return t

    def _array(self, name: str) -> tuple[Type, str]:
        """(array type, C pointer expression) of an array parameter (already a pointer) or a local
        array (a struct held by value, so its address)."""
        a = self.arrays.get(name)
        if a is not None:
            return a.type, _ident("l", name)
        t = self.local_arrays.get(name)
        if t is None:
            raise CGenError(f"{self.f.name}: {name} is not an array parameter or local array")
        return t, f"(&{_ident('l', name)})"

    def ev_Len(self, e: ir.Len) -> str:
        _, ptr = self._array(e.array)
        t = self.tmp("int64_t")
        if e.array in self.direct:
            self.emit(f"{t} = (int64_t)PyList_GET_SIZE({ptr}->list);   /* #255: the current length */")
            return t
        self.emit(f"{t} = (int64_t){ptr}->len;")
        return t

    def _buffer(self, name: str) -> str | None:
        """`ArrayParam.buffer` of an array parameter ("array"), None for a list or local."""
        a = self.arrays.get(name)
        return a.buffer if a is not None else None

    def _slot(self, at: Type, ptr: str, index: ir.Expr, proven: bool, store: int,
              buffer: str | None = None) -> str:
        if index.type is not Type.I64:
            raise CGenError(f"{self.f.name}: index of type {index.type}")
        i = self.ev(index)
        if proven:
            return f"(Py_ssize_t)({i})"
        slot = self.tmp("Py_ssize_t")
        if buffer:
            self.check(f"tp_buf_slot({ptr}, {i}, {store}, &{slot})")
        else:
            self.check(f"{_ARRAY_PFX[at]}_slot({ptr}, {i}, {store}, &{slot})")
        return slot

    def ev_Index(self, e: ir.Index) -> str:
        at, ptr = self._array(e.array)
        if e.type is not _ARRAY_ELEM[at]:
            raise CGenError(f"{self.f.name}: Index of {at} typed {e.type}")
        if e.array in self.direct:
            # #255: one PyList_GetItemRef (the interpreter's read), in program order; IndexError, or a
            # deopt for an element of another type
            if e.index.type is not Type.I64:
                raise CGenError(f"{self.f.name}: index of type {e.index.type}")
            i = self.ev(e.index)
            t = self.tmp(_CT[e.type])
            sfx = "f64" if at is Type.F64_ARRAY else "i64"
            self.emit(f"tp_s = tp_list_ld_{sfx}({ptr}->list, {i}, &{t});")
            if self.writer:
                self._stmt_exit(f"a read of {e.array}")   # #255 (d2): an element of another type
            self.emit("if (tp_s != 0) { tp_rc = tp_s; goto tp_exit; }")
            return t
        buffer = self._buffer(e.array)
        slot = self._slot(at, ptr, e.index, e.proven, 0, buffer)
        t = self.tmp(_CT[e.type])
        if buffer:
            self.emit(f"{t} = tp_buf_ld_{_BUFFER_SFX[at]}({ptr}, {slot});")
        else:
            self.emit(f"{t} = {ptr}->data[{slot}];")
        return t

    def ev_NewArray(self, e: ir.NewArray) -> str:
        raise CGenError(f"{self.f.name}: NewArray is legal only as the value of an Assign to a "
                        "local array (ir.py)")

    def ev_CopyArray(self, e: ir.CopyArray) -> str:
        raise CGenError(f"{self.f.name}: CopyArray is legal only as the value of an Assign to a "
                        "local array (ir.py)")

    def ev_Tuple(self, e: ir.Tuple) -> str:
        if e.type is not Type.OBJ or any(x.type is not Type.OBJ for x in e.elements):
            raise CGenError(f"{self.f.name}: Tuple elements must be OBJ (Box scalars)")
        items = [self.ev(x) for x in e.elements]            # owned temporaries, evaluated in order
        t = self.tmp("PyObject *")
        if items:
            self.emit(f"{{ PyObject *tp_av[{len(items)}] = {{{', '.join(items)}}};")
            self.emit(f"  {t} = tp_tuple(tp_av, {len(items)}); }}")
        else:
            self.emit(f"{t} = tp_tuple(NULL, 0);")
        self._own_release(*items)                           # tp_tuple stole nothing
        self.emit(f"if ({t} == NULL) {{ tp_rc = -1; goto tp_exit; }}")
        return t

    def ev_GetItem(self, e: ir.GetItem) -> str:
        o = self._obj_operand(e.obj, "GetItem")                    # the container, then the index
        k = self._obj_operand(e.index, "GetItem index")
        t = self.tmp("PyObject *")
        self.emit(f"{t} = tp_getitem({o}, {k});")
        self._own_release(o, k)
        self.emit(f"if ({t} == NULL) {{ tp_rc = -1; goto tp_exit; }}")
        return t

    def ev_Contains(self, e: ir.Contains) -> str:
        a = self._obj_operand(e.left, "Contains")                  # CONTAINS_OP: left, then right
        b = self._obj_operand(e.right, "Contains")
        t = self.tmp("int")
        self.emit(f"{t} = tp_contains({b}, {a});")
        self._own_release(a, b)
        self.emit(f"if ({t} < 0) {{ tp_rc = -1; goto tp_exit; }}")
        if e.negate:
            self.emit(f"{t} = !{t};")
        return t

    def ev_NewList(self, e: ir.NewList) -> str:
        return self._own_new("tp_new_list()")

    def ev_NewDict(self, e: ir.NewDict) -> str:
        return self._own_new("tp_new_dict()")

    def ev_Format(self, e: ir.Format) -> str:
        if e.conversion not in (-1, 97, 114, 115) or (e.spec is not None and "\0" in e.spec):
            raise CGenError(f"{self.f.name}: Format conversion {e.conversion!r} / spec {e.spec!r}")
        o = self._obj_operand(e.operand, "Format")
        spec = "NULL" if e.spec is None else f"tp_st->names[{self.mg.name_index(e.spec)}]"
        t = self.tmp("PyObject *")
        self.emit(f"{t} = tp_format({o}, {spec}, {e.conversion});")
        self._own_release(o)
        self.emit(f"if ({t} == NULL) {{ tp_rc = -1; goto tp_exit; }}")
        return t

    def ev_BuildString(self, e: ir.BuildString) -> str:
        if len(e.elements) < 2:
            raise CGenError(f"{self.f.name}: BuildString of {len(e.elements)} elements")
        items = [self._obj_operand(x, "BuildString element") for x in e.elements]
        t = self.tmp("PyObject *")
        self.emit(f"{{ PyObject *tp_av[{len(items)}] = {{{', '.join(items)}}};")
        self.emit(f"  {t} = tp_build_string(tp_av, {len(items)}); }}")
        self._own_release(*items)
        self.emit(f"if ({t} == NULL) {{ tp_rc = -1; goto tp_exit; }}")
        return t

    def _assign_array(self, s: ir.Assign, at: Type) -> None:
        """`local = NewArray | CopyArray`: build into a zeroed temporary, then (only on success)
        free the old array and move the temporary in."""
        v = s.value
        pfx = _ARRAY_PFX[at]
        if v.type is not at:
            raise CGenError(f"{self.f.name}: {s.target} is {at}, assigned {v.type}")
        dst = _ident("l", s.target)
        new = self.tmp(_ARRAY_CT[at])
        if isinstance(v, ir.NewArray):
            if v.length.type is not Type.I64:
                raise CGenError(f"{self.f.name}: NewArray length of type {v.length.type}")
            if v.iota and v.start is not None:
                raise CGenError(f"{self.f.name}: a NewArray of a range's items is AOT only")
            if v.iota:
                if at is not Type.I64_ARRAY or v.fill is not None:
                    raise CGenError(f"{self.f.name}: iota NewArray must be I64_ARRAY with no fill")
                n = self.ev(v.length)
                self.check(f"{pfx}_iota(&{new}, {n})")
            else:
                if v.fill is None or v.fill.type is not _ARRAY_ELEM[at]:
                    raise CGenError(f"{self.f.name}: NewArray fill must be a "
                                    f"{_ARRAY_ELEM[at]} (got {None if v.fill is None else v.fill.type})")
                fill = self.ev(v.fill)                      # `[fill] * n`: fill first, then n
                n = self.ev(v.length)
                self.check(f"{pfx}_new(&{new}, {n}, {fill})")
        elif isinstance(v, ir.CopyArray):
            if self._buffer(v.src):
                raise CGenError(f"{self.f.name}: CopyArray of buffer array {v.src}")
            st, sptr = self._array(v.src)
            if st is not at:
                raise CGenError(f"{self.f.name}: CopyArray of {st} into {at}")
            self.check(f"{pfx}_copy(&{new}, {sptr})")
        else:
            raise CGenError(f"{self.f.name}: local array {s.target} may only be assigned a "
                            f"NewArray or CopyArray, not {type(v).__name__}")
        self.emit(f"{pfx}_free(&{dst});")
        self.emit(f"{dst} = {new}; {new} = ({_ARRAY_CT[at]}){{0}};")

    # statements

    def stmts(self, body) -> None:
        for s in body:
            m = getattr(self, "st_" + type(s).__name__, None)
            if m is None:
                raise CGenError(f"{self.f.name}: no lowering for {type(s).__name__}")
            outer, self.cur_stmt = self.cur_stmt, s.stmt
            label, self.exit_label = self.exit_label, None
            m(s)
            if self.exit_label is not None:          # #255 (d2): the shared exit tail of `s`
                end = f"{self.exit_label}_e"
                self.emit(f"goto {end};")
                self.emit(f"{self.exit_label}: {{")
                self.depth += 1
                self.emit("tp_s = 1;")
                self._exit_block(s.stmt)
                self.depth -= 1
                self.emit("}")
                self.emit(f"{end}: ;")
            self.exit_label = label
            if self.stmt_exits and self._commits(s):
                self.committed.add(s.stmt)
            self.cur_stmt = outer

    def _commits(self, s: ir.Stmt) -> bool:
        """IR statement `s` does something a re-execution of its source statement would repeat: a
        store into a parameter, a FieldSet / StoreItem, a Call of a callee that is not pure, or an
        Assign of a name the statement's continuation receives (the per-statement rule)."""
        if isinstance(s, ir.StoreIndex):
            return s.array not in self.local_arrays
        if isinstance(s, (ir.FieldSet, ir.StoreItem, ir.ObjListAppend)):
            return True
        if any(isinstance(e, ir.Call) and self.mg.functions[e.function].pure is not True
               for e in resume.own_exprs(s)):
            return True
        if isinstance(s, ir.Assign):
            r = next((x for x in self.f.resumes if x.stmt == s.stmt and s.stmt is not None), None)
            return r is not None and s.target in r.params
        return False

    def st_Assign(self, s: ir.Assign) -> None:
        if s.target in self.local_arrays:
            self._assign_array(s, self.local_arrays[s.target])
            return
        if s.target in self.virtual:
            self._assign_virtual(s)
            return
        if s.target in self.rlocals:
            self._assign_rlocal(s)
            return
        t = self.types.get(s.target)
        if t is None:
            raise CGenError(f"{self.f.name}: assignment to unknown local {s.target}")
        if s.value.type is not t:
            raise CGenError(f"{self.f.name}: {s.target} is {t}, assigned {s.value.type}")
        v = self.ev(s.value)
        if t is Type.OBJ and self.rmode:
            self.emit(f"{_ident('l', s.target)} = {v};")
        elif t is Type.OBJ:
            self._own_move(_ident("l", s.target), v)
        elif t is Type.INT:
            self.emit(f"tp_int_assign(&{_ident('l', s.target)}, &{v});")
        else:
            self.emit(f"{_ident('l', s.target)} = {v};")

    def st_StoreIndex(self, s: ir.StoreIndex) -> None:
        at, ptr = self._array(s.array)
        local = s.array in self.local_arrays
        if not local and not self.arrays[s.array].stored:
            raise CGenError(f"{self.f.name}: store into {s.array}, declared stored=False")
        if s.value.type is not _ARRAY_ELEM[at]:
            raise CGenError(f"{self.f.name}: store of {s.value.type} into {at}")
        v = self.ev(s.value)                    # CPython: value, then container, then index
        if s.array in self.direct:
            # #255 (d2): one PyList_SetItem of a new object, now, in program order (no copy)
            if s.index.type is not Type.I64:
                raise CGenError(f"{self.f.name}: index of type {s.index.type}")
            i = self.ev(s.index)
            self.check(f"tp_list_st_{'f64' if at is Type.F64_ARRAY else 'i64'}({ptr}->list, {i}, {v})")
            return
        buffer = self._buffer(s.array)
        slot = self._slot(at, ptr, s.index, s.proven, 1, buffer)
        if buffer:
            self.emit(f"tp_buf_st_{_BUFFER_SFX[at]}({ptr}, {slot}, {v});")
            return
        if local:                               # a local array has no list to write back to
            self.emit(f"{ptr}->data[{slot}] = {v};")
        elif self.in_par:
            # a parallel region's worker touches no Python object: it marks the slot, and the caller
            # writes the region's slots through after the join, in program order (_emit_region)
            self.emit(f"{ptr}->data[{slot}] = {v};")
            self.emit(f"{ptr}->dirty[{slot}] = 1;")
        else:
            # #391: written through at once on free-threaded builds (program order for readers that
            # take no lock), marked dirty for the write-back with a GIL (runtime/API.md)
            self.check(f"{_ARRAY_PFX[at]}_st({ptr}, {slot}, {v})")

    def st_ObjListAppend(self, s: ir.ObjListAppend) -> None:
        o = self._obj_operand(s.obj, "ObjListAppend")             # `xs.append`, then the value (CALL order)
        v = self._obj_operand(s.value, "ObjListAppend value")
        self.emit(f"tp_s = PyList_Append({o}, {v});")
        self._own_release(o, v)
        self.emit("if (tp_s < 0) { tp_rc = -1; goto tp_exit; }")

    def st_StoreItem(self, s: ir.StoreItem) -> None:
        v = self._obj_operand(s.value, "StoreItem value")          # STORE_SUBSCR: value, container, index
        o = self._obj_operand(s.obj, "StoreItem")
        k = self._obj_operand(s.index, "StoreItem index")
        self.emit(f"tp_s = tp_setitem({o}, {k}, {v});")
        self._own_release(o, k, v)
        self.emit("if (tp_s < 0) { tp_rc = -1; goto tp_exit; }")

    def st_ForObj(self, s: ir.ForObj) -> None:
        if not s.targets or len(set(s.targets)) != len(s.targets) or (not s.unpack and len(s.targets) != 1):
            raise CGenError(f"{self.f.name}: ForObj targets {s.targets!r} (unpack={s.unpack})")
        for name in s.targets:
            if self.types.get(name) is not Type.OBJ:
                raise CGenError(f"{self.f.name}: ForObj target {name} must be an OBJ local")
        o = self._obj_operand(s.iter, "ForObj iterable")
        it = self.tmp("PyObject *")          # the iterator: owned by this statement across iterations
        self.emit(f"{it} = tp_get_iter({o});")                # GET_ITER
        self._own_release(o)
        self.emit(f"if ({it} == NULL) {{ tp_rc = -1; goto tp_exit; }}")
        item = self.tmp("PyObject *")
        self.emit("for (;;) {")
        self.depth += 1
        self.poll()
        self.emit(f"{item} = tp_iter_next({it});")            # FOR_ITER (StopIteration ends the loop)
        self.emit(f"if ({item} == NULL) {{ if (PyErr_Occurred()) {{ tp_rc = -1; goto tp_exit; }} break; }}")
        if not s.unpack:
            self._own_move(_ident("l", s.targets[0]), item)
        else:
            n = len(s.targets)
            self.emit(f"{{ PyObject *tp_u[{n}] = {{0}};")
            self.emit(f"  tp_s = tp_unpack({item}, {n}, tp_u);")  # UNPACK_SEQUENCE; nothing owned on error
            self._own_release(item)
            self.emit("  if (tp_s < 0) { tp_rc = -1; goto tp_exit; }")
            for i, name in enumerate(s.targets):
                local = _ident("l", name)
                self.emit(f"  {{ PyObject *tp_old = {local}; {local} = tp_u[{i}]; tp_release(&tp_old); }}")
            self.emit("}")
        self.brk.append(None)
        self.stmts(s.body)
        self.brk.pop()
        self.depth -= 1
        self.emit("}")
        self._own_release(it)               # after the loop and after a `break`; a return/error exits via tp_exit

    def st_FieldSet(self, s: ir.FieldSet) -> None:
        slot = self.mg.slot(self.f.name, s.cls, s.field)
        v = self._obj_operand(s.value, "FieldSet value")      # CPython: value, then the object
        o = self._obj_operand(s.obj, "FieldSet")
        self.emit(f"tp_s = {self._current(o, s.cls)};")
        self.emit("if (tp_s < 0) { tp_rc = -1; goto tp_exit; }")
        self.emit("if (tp_s) {")
        self.emit(f"    tp_s = tp_field_set({o}, {slot}, {v});")
        self.emit("} else {")
        self.depth += 1
        self._slow(s.cls)                                   # FieldSet is never in a pure function
        self.emit(f"tp_s = tp_setattr({o}, tp_st->names[{self.mg.name_index(s.field)}], {v});")
        self.depth -= 1
        self.emit("}")
        self._own_release(o, v)
        self.emit("if (tp_s < 0) { tp_rc = -1; goto tp_exit; }")

    def st_ExprStmt(self, s: ir.ExprStmt) -> None:
        v = self.ev(s.value)
        if v is None:
            return
        if s.value.type is Type.OBJ:
            self._own_release(v)
        elif s.value.type is Type.INT:
            self.emit(f"tp_int_release(&{v});")
        else:
            self.emit(f"(void){v};")

    def _cond(self, e: ir.Expr) -> str:
        if e.type is not Type.BOOL:
            raise CGenError(f"{self.f.name}: condition of type {e.type} (use Truth/CompareObj)")
        return self.ev(e)

    def st_If(self, s: ir.If) -> None:
        c = self._cond(s.cond)
        self.emit(f"if ({c}) {{")
        self.depth += 1
        self.stmts(s.then)
        self.depth -= 1
        if s.orelse:
            self.emit("} else {")
            self.depth += 1
            self.stmts(s.orelse)
            self.depth -= 1
        self.emit("}")

    @property
    def snapshot(self) -> bool:
        """Holds an array copy-in or an entry-globals snapshot, so must not run user code (#141). Not for
        its entry globals a function that runs under the epoch (#414): a handler that rebinds one moves
        the epoch, which its polls compare (`tree`), and the call is then redone."""
        return (bool(self.f.entry_globals) and not self.epoch) or any(
            isinstance(p, ir.ArrayParam) and p.name not in self.direct for p in self.f.params)

    def poll(self, every_time: bool = False) -> None:
        """At the top of each loop iteration (#141): signals, pending calls, GIL hand-off.

        `every_time` skips the countdown: the caller already runs it once per TP_POLL_INTERVAL
        iterations (a chunked range loop, #206/#280), so the slow poll is due at every call.

        A member of an epoch tree (#414, `tree`) polls with `tp_epoch_poll_slow`: -1 (an exception, its
        flag set) and 1 (the tree's epoch moved: a deopt) are both returned as they are. A snapshot holder
        among them (a pure function holding a buffer, #149) runs no breaker and only compares
        (`tp_epoch_moved`), so its loops still end after a change."""
        if self.tree:
            if self.snapshot:
                body = "if (tp_epoch_moved(tp_t)) { tp_rc = 1; goto tp_exit; }"
            elif self.fast:
                body = ("tp_depth_py_begin(tp_t, tp_fd); "
                        "tp_s = tp_epoch_poll_slow(tp_t, tp_st->breaker); tp_depth_py_end(tp_t, tp_fd); "
                        "if (tp_s != 0) { tp_rc = tp_s; goto tp_exit; }")
            else:
                body = ("int tp_pq = tp_epoch_poll_slow(tp_t, tp_st->breaker); "
                        "if (tp_pq != 0) { tp_rc = tp_pq; goto tp_exit; }")
            self.emit(f"{{ {body} }}" if every_time else f"if (tp_pc_tick(&tp_pc)) {{ {body} }}")
            return
        if not self.snapshot:
            # A function-local countdown (kept in a register), not the module counter: a load and
            # store of a global on every iteration of a short inner loop cost fannkuch ~38%.
            if self.fast:
                # the poll can run a signal handler or another compiled call: count this fast tree
                body = ("tp_depth_py_begin(tp_t, tp_fd); "
                        "tp_s = tp_poll_slow(tp_t, tp_st->breaker); tp_depth_py_end(tp_t, tp_fd); "
                        "if (tp_s != 0) { tp_rc = -1; goto tp_exit; }")
                self.emit(f"{{ {body} }}" if every_time else f"if (tp_pc_tick(&tp_pc)) {{ {body} }}")
                return
            if every_time:
                self.emit("if (tp_poll_slow(tp_t, tp_st->breaker) != 0) { tp_rc = -1; goto tp_exit; }")
                return
            self.emit("if (tp_pc_tick(&tp_pc) && tp_poll_slow(tp_t, tp_st->breaker) != 0) "
                      "{ tp_rc = -1; goto tp_exit; }")

    def _osr_plan(self) -> bool:
        """OSR-style exits (#152): `resume.osr_problem` is the one rule (the verifier uses it too)."""
        f = self.f
        if self.rmode or resume.osr_problem(f) is not None:
            return False
        by_site = {r.site: r for r in f.resumes if r.stmt is None}     # the loop continuations
        for k, st in enumerate(resume.ir_loops(f.body)):
            self.osr_sites[id(st)] = by_site[k]
        self.osr_sites_by_site = by_site
        return True

    def _list_params(self) -> list[ir.ArrayParam]:
        return [p for p in self.f.params if isinstance(p, ir.ArrayParam) and p.buffer is None]

    def _osr_value(self, name: str, site: int, cur: str, stop: str = "0", step: int = 0) -> str:
        """A new reference to [name]'s value for the continuation of [site] (NULL on failure)."""
        for prefix in ("__tp_cur_", "__tp_stop_", "__tp_step_"):
            if name.startswith(prefix):
                k = int(name[len(prefix):])
                if k == site:
                    value = {"__tp_cur_": cur, "__tp_stop_": stop, "__tp_step_": str(step)}[prefix]
                    return f"PyLong_FromLongLong((long long)({value}))"
                ctx = next(c for c in self.osr_ctx if c[0] == k)
                value = {"__tp_cur_": ctx[1], "__tp_stop_": ctx[2], "__tp_step_": str(ctx[3])}[prefix]
                return f"PyLong_FromLongLong((long long)({value}))"
        if name in self.direct:
            return f"Py_NewRef({_ident('l', name)}->list)"     # #255: the list itself, never copied
        if name in self.arrays:
            p = self.arrays[name]
            if p.buffer is not None:
                return f"Py_NewRef({_ident('l', name)}->view.obj)"
            j = self._list_params().index(p)
            return f"Py_NewRef(tp_my->lists[{j}])"
        if name in self.local_arrays:
            sfx = "f64" if self.local_arrays[name] is Type.F64_ARRAY else "i64"
            v = _ident("l", name)
            return f"tp_list_from_{sfx}({v}.data, {v}.len)"
        t = self.types[name]
        is_param = any(q.name == name for q in self.f.params)
        if t is Type.OBJ:
            v = _ident("p" if is_param else "l", name)
            return f"Py_NewRef({v} != NULL ? {v} : tp_osent)"
        v = _ident("l", name)
        if t is Type.INT:
            return f"tp_int_box(&{v})"
        if t is Type.F64:
            plain = f"PyFloat_FromDouble({v})"
        elif t is Type.BOOL:
            plain = f"PyBool_FromLong({v})"
        else:
            plain = f"PyLong_FromLongLong((long long){v})"
        flag = self.np_flags.get(name)
        if flag is None:
            return plain
        # #426 (#220): a value derived from a numpy element is an np.float64 / np.int64 / np.bool in
        # the interpreter, so the continuation takes that scalar, as `ev_Box` boxes it for `Box.np`.
        # The flag is the local's own run-time flag: every Assign of the local is followed by the
        # Assign of its flag (taint.py), a poll exit sits between statements, and a statement exit
        # comes before its statement binds any local the continuation receives (`committed`).
        if t not in _NP_SLOT or self.types.get(flag) is not Type.BOOL:
            raise CGenError(f"{self.f.name}: numpy flag {flag} of {name} ({t}) at an exit (#426)")
        return f"({_ident('l', flag)} ? tp_box_np(tp_st->buf_types[{_NP_SLOT[t]}], {plain}) : {plain})"

    def snap_poll(self, site: int, cur: str, stop: str = "0", step: int = 0) -> None:
        """The poll of a snapshot holder (#152): write the lists back, end their critical section,
        poll, take it again, copy the lists in again and re-check every entry guard. Unchanged:
        continue. Changed: free the fresh copies, end the section and leave for the continuation of
        [site] (the impl returns 2 with tp_my->result set). Only the call its wrapper entered polls."""
        r = self.osr_sites_by_site[site]
        lists = self._list_params()
        self.emit("if (tp_my != NULL) {   /* #152: poll inside a snapshot holder */")
        self.depth += 1
        self.emit("int tp_och = 0;")
        for j, p in enumerate(lists):
            ptr = _ident("l", p.name)
            self.emit(f"Py_ssize_t tp_ol{j} = {ptr}->len;")
            self.emit(f"if ({_ARRAY_PFX[p.type]}_exit({ptr}) < 0) {{ tp_rc = -1; goto tp_exit; }}")
        if lists:
            self.emit("tp_cs_end(tp_my->lock);")
        self.emit("tp_t->snapshot_depth--;")
        self.emit("tp_s = tp_poll_slow(tp_t, tp_st->breaker);")
        # Tests only (-DTP_TEST_SNAP_HOOK): a module-level `__tp_test_snap_hook__()` runs here, in the
        # window where the lists are released, so a test can change them at an exact poll.
        self.emit("#ifdef TP_TEST_SNAP_HOOK")
        self.emit("if (tp_s == 0) { PyObject *tp_hk = NULL;")
        self.emit("    if (PyDict_GetItemStringRef(tp_dict, \"__tp_test_snap_hook__\", &tp_hk) > 0) {")
        self.emit("        PyObject *tp_hr = PyObject_CallNoArgs(tp_hk); Py_DECREF(tp_hk);")
        self.emit("        if (tp_hr == NULL) tp_s = -1; else Py_DECREF(tp_hr); } }")
        self.emit("#endif")
        self.emit("tp_t->snapshot_depth++;")
        self.emit("if (tp_s != 0) { tp_rc = -1; goto tp_exit; }")
        eg = self.f.entry_globals
        if lists and eg:
            # #390: as in the wrapper, the entry globals are re-read before the lists are locked again
            # (tp_eg_snapshot, nothing waits inside their section), and the epoch is re-checked after
            # the copy-in; unwatched, the poll leaves for the interpreter
            n_g = len(eg)
            names = ", ".join(f"tp_st->names[{self.mg.name_index(g.name)}]" for g in eg)
            self.emit("uint64_t tp_pe = 0;")
            self.emit("if (tp_st->watch_id1 <= 0) tp_och = 1;")
            self.emit(f"else {{ PyObject *const tp_gn[{n_g}] = {{{names}}};")
            self.emit(f"    PyObject *tp_go[{n_g}];")
            self.emit(f"    tp_s = tp_eg_snapshot(tp_dict, tp_gn, {n_g}, tp_go, &tp_pe);")
            self.emit("    if (tp_s > 0) tp_och = 1;")
            for j, g in enumerate(eg):
                lv = _ident("l", g.name)
                self.emit(f"    if (tp_s == 0) {{ {_CT[g.type]} tp_gv = 0; tp_s = {_UNBOX[g.type]}(tp_go[{j}], &tp_gv);")
                self.emit(f"        if (tp_s > 0 || (tp_s == 0 && memcmp(&tp_gv, &{lv}, sizeof tp_gv) != 0)) {{ tp_och = 1; tp_s = 0; }} }}")
            self.emit(f"    for (int tp_gi = 0; tp_gi < {n_g}; tp_gi++) Py_XDECREF(tp_go[tp_gi]);")
            self.emit("    if (tp_s < 0) { tp_rc = -1; goto tp_exit; } }")
        if lists:
            self.emit("tp_cs_begin(tp_my->lock, tp_my->lists[0], tp_my->lists[1]);")
        for j, p in enumerate(lists):
            ptr = _ident("l", p.name)
            self.emit(f"tp_s = {_ARRAY_PFX[p.type]}_enter(tp_my->lists[{j}], {ptr});")
            self.emit("if (tp_s < 0) { tp_cs_end(tp_my->lock); tp_rc = -1; goto tp_exit; }")
            self.emit(f"if (tp_s != 0 || {ptr}->len != tp_ol{j}) tp_och = 1;")
        if lists and eg:
            self.emit("if (!tp_och && !tp_eg_current(tp_pe)) tp_och = 1;   /* #390 */")
        if not lists and len(eg) > 1:
            # #414: as at entry, two or more are re-read at one instant (tp_eg_snapshot); any value
            # that differs, or a name that is not a module global, leaves for the interpreter
            n_g = len(eg)
            names = ", ".join(f"tp_st->names[{self.mg.name_index(g.name)}]" for g in eg)
            self.emit(f"{{ PyObject *const tp_gn[{n_g}] = {{{names}}};")
            self.emit(f"  PyObject *tp_go[{n_g}]; uint64_t tp_pe = 0;")
            self.emit(f"  tp_s = tp_eg_snapshot(tp_dict, tp_gn, {n_g}, tp_go, &tp_pe);")
            self.emit("  if (tp_s > 0) { tp_och = 1; tp_s = 0; }")
            self.emit("  else if (tp_s == 0) {")
            for j, g in enumerate(eg):
                lv = _ident("l", g.name)
                self.emit(f"    if (tp_s == 0) {{ {_CT[g.type]} tp_gv = 0; tp_s = {_UNBOX[g.type]}(tp_go[{j}], &tp_gv);")
                self.emit(f"        if (tp_s > 0 || (tp_s == 0 && memcmp(&tp_gv, &{lv}, sizeof tp_gv) != 0)) {{ tp_och = 1; tp_s = 0; }} }}")
            self.emit("  }")
            self.emit(f"  for (int tp_gi = 0; tp_gi < {n_g}; tp_gi++) Py_XDECREF(tp_go[tp_gi]);")
            self.emit("  if (tp_s < 0) { tp_rc = -1; goto tp_exit; } }")
        for g in (eg if not lists and len(eg) <= 1 else ()):
            k = self.mg.name_index(g.name)
            lv = _ident("l", g.name)
            self.emit(f"{{ PyObject *tp_go = tp_global(tp_dict, tp_st->names[{k}]);")
            self.emit("  if (tp_go == NULL) {")
            self.emit("      if (!PyErr_ExceptionMatches(PyExc_NameError)) { tp_cs_end(tp_my->lock); tp_rc = -1; goto tp_exit; }"
                      if lists else "      if (!PyErr_ExceptionMatches(PyExc_NameError)) { tp_rc = -1; goto tp_exit; }")
            self.emit("      PyErr_Clear(); tp_och = 1; }")
            self.emit(f"  else {{ {_CT[g.type]} tp_gv = 0; tp_s = {_UNBOX[g.type]}(tp_go, &tp_gv); Py_DECREF(tp_go);")
            self.emit(f"         if (tp_s < 0) {{ {'tp_cs_end(tp_my->lock); ' if lists else ''}tp_rc = -1; goto tp_exit; }}")
            self.emit(f"         if (tp_s != 0 || memcmp(&tp_gv, &{lv}, sizeof tp_gv) != 0) tp_och = 1; }} }}")
        self.emit("if (tp_och) {   /* leave for the interpreter at this iteration (OSR-style exit) */")
        self.depth += 1
        self._osr_leave(r, site, cur, stop, step, write_back=False)   # fresh copies: only freed
        self.depth -= 1
        self.emit("}")
        self.depth -= 1
        self.emit("}")

    def _osr_leave(self, r: ir.Resume, site: int, cur: str, stop: str = "0", step: int = 0,
                   write_back: bool = True) -> None:
        """The tail of an OSR-style exit (#152) and of a statement exit (#390 item 5): end the lists'
        copies and critical section, box every parameter of continuation `r` (`_osr_value`, `site`
        -1 for a statement continuation: all its hidden state is that of enclosing loops), call it
        with the snapshot depth released, set tp_my->result and return 2 (the wrapper's `exits` then
        find the copies freed and the section ended: both are idempotent). `write_back`: the copies
        may hold dirty elements (a GIL build defers list stores), so they are written back here,
        before the section ends and before any Python code runs; a failure there is an error exit
        (the wrapper writes back the rest and ends the section). Without it (a poll's fresh copies,
        which hold nothing dirty) the copies are only freed."""
        lists = [] if self.direct else self._list_params()      # #255: no copies, no section
        for j, p in enumerate(lists):
            if write_back:
                self.emit(f"if ({_ARRAY_PFX[p.type]}_exit({_ident('l', p.name)}) < 0) {{ tp_rc = -1; goto tp_exit; }}")
            else:
                self.emit(f"(void){_ARRAY_PFX[p.type]}_exit({_ident('l', p.name)});")
        if lists:
            self.emit("tp_cs_end(tp_my->lock);")
        n = len(r.params)
        self.emit(f"PyObject *tp_ofn = NULL, *tp_osent = NULL, *tp_oa[{max(n, 1)}] = {{0}};")
        self.emit(f"int tp_oe = PyDict_GetItemStringRef(tp_dict, \"{r.name}\", &tp_ofn) <= 0;")
        self.emit("if (!tp_oe) tp_oe = PyDict_GetItemStringRef(tp_dict, \"__tp_unbound\", &tp_osent) <= 0;")
        for i, name in enumerate(r.params):
            self.emit(f"if (!tp_oe) {{ tp_oa[{i}] = {self._osr_value(name, site, cur, stop, step)}; tp_oe = tp_oa[{i}] == NULL; }}")
        self.emit("if (!tp_oe) {")
        # The continuation is Python code, and its own Python frame stands for this function. While it
        # runs the depth count must hold the compiled frames around this one and not this one: the tree's
        # other tp_fd - 1 frames in a fast twin (none of them is counted), one less than now on the
        # counted path (tp_enter_call counted this frame; tp_leave_call in the exit block still pairs
        # with it). Counted twice, a compiled call made under the continuation raised RecursionError one
        # frame before the interpreter (CI run 43650072636 for the twin, #426 for the counted path).
        own = "tp_fd - 1" if self.fast else "-1"
        if not self.writer:
            self.emit("    tp_t->snapshot_depth--;")       # #255 (d2): a direct writer holds no snapshot
        self.emit(f"    tp_depth_py_begin(tp_t, {own});")
        self.emit(f"    tp_my->result = PyObject_Vectorcall(tp_ofn, tp_oa, {n}, NULL);")
        self.emit(f"    tp_depth_py_end(tp_t, {own});")
        if not self.writer:
            self.emit("    tp_t->snapshot_depth++;")
        self.emit("}")
        self.emit(f"for (int tp_oi = 0; tp_oi < {n}; tp_oi++) Py_XDECREF(tp_oa[tp_oi]);")
        self.emit("Py_XDECREF(tp_ofn); Py_XDECREF(tp_osent);")
        self.emit("if (tp_oe && !PyErr_Occurred()) PyErr_SetString(PyExc_SystemError, \"typedpython: continuation missing\");")
        self.emit("tp_rc = tp_my->result != NULL ? 2 : -1;")
        self.emit("goto tp_exit;")

    def st_While(self, s: ir.While) -> None:
        self.emit("for (;;) {")
        self.depth += 1
        r = self.osr_sites.get(id(s)) if self.osr and self.snapshot else None
        if r is not None:
            self.emit("if (tp_pc_tick(&tp_pc)) {")
            self.depth += 1
            self.snap_poll(r.site, "0")
            self.depth -= 1
            self.emit("}")
        else:
            self.poll()
        c = self._cond(s.cond)
        self.emit(f"if (!({c})) break;")
        self.brk.append(None)
        self.stmts(s.body)
        self.brk.pop()
        self.depth -= 1
        self.emit("}")

    def _vec_plan(self, s: ir.ForRange):
        """The element-wise buffer store loop `for i in range(a, b): x[i] = f(y[i], ..., k)` that
        may run two F64 lanes at a time (TP_BUF_VEC2, tp_runtime.h; design/typedpython.md
        "Vectorised buffer loops"). Returns the store statement, or None. Only step 1, one
        statement, a proven store at the loop variable into an F64 buffer array, and a value built
        from proven loads at the same variable, F64 locals and constants, + - * and negation.
        No division (it raises), no I64 (checked overflow), no other statement."""
        if s.step.value != 1 or len(s.body) != 1 or not isinstance(s.body[0], ir.StoreIndex):
            return None
        st = s.body[0]

        def at_var(ix, proven):
            return proven and isinstance(ix, ir.Local) and ix.name == s.var

        def ok(e):
            if e.type is not Type.F64:
                return False
            if isinstance(e, ir.Const):
                return True
            if isinstance(e, ir.Local):
                return e.name != s.var and self.types.get(e.name) is Type.F64
            if isinstance(e, ir.Index):
                a = self.arrays.get(e.array)
                return (a is not None and a.buffer and a.type is Type.F64_ARRAY
                        and at_var(e.index, e.proven))
            if isinstance(e, ir.BinOp):
                # a numpy operation reports FP flags per element (tp_np_f64); NEON lanes do not
                return (e.op in (ir.BinOpKind.ADD, ir.BinOpKind.SUB, ir.BinOpKind.MUL)
                        and not e.np and ok(e.left) and ok(e.right))
            if isinstance(e, ir.UnaryOp):
                return e.op is ir.UnaryOpKind.NEG and ok(e.operand)
            return False

        a = self.arrays.get(st.array)
        if a is None or not a.buffer or a.type is not Type.F64_ARRAY or not a.stored:
            return None
        if not at_var(st.index, st.proven) or not ok(st.value):
            return None
        return st

    def _vec_expr(self, e: ir.Expr, base: str, hoist: list[str]) -> str:
        if isinstance(e, (ir.Const, ir.Local)):
            v = self.tmp("double")
            hoist.append(f"{v} = {self.ev(e)};")
            return f"vdupq_n_f64({v})"
        if isinstance(e, ir.Index):
            _, ptr = self._array(e.array)
            return f"tp_buf_ld2_f64({ptr}, {base})"
        if isinstance(e, ir.UnaryOp):
            return f"vnegq_f64({self._vec_expr(e.operand, base, hoist)})"
        fn = {ir.BinOpKind.ADD: "vaddq_f64", ir.BinOpKind.SUB: "vsubq_f64",
              ir.BinOpKind.MUL: "vmulq_f64"}[e.op]
        return f"{fn}({self._vec_expr(e.left, base, hoist)}, {self._vec_expr(e.right, base, hoist)})"

    def _emit_vec_loop(self, st: ir.StoreIndex, ts: str, tk: str, limit: str) -> None:
        """Four lanes per step (two independent 2-lane loads, then two stores) while tk + 4 <=
        limit, then two lanes while tk + 2 <= limit; the scalar loop that follows takes the rest."""
        hoist: list[str] = []
        self.emit("#ifdef TP_BUF_VEC2")
        base = f"(Py_ssize_t)((uint64_t){ts} + {tk})"
        base2 = f"(Py_ssize_t)((uint64_t){ts} + {tk} + 2u)"
        e1 = self._vec_expr(st.value, base, hoist)
        e2 = self._vec_expr(st.value, base2, hoist)
        for h in hoist:
            self.emit(h)
        _, ptr = self._array(st.array)
        v1, v2 = "tp_vv1", "tp_vv2"
        self.emit(f"for (; {tk} + 4u <= {limit}; {tk} += 4u) {{")
        self.emit(f"    float64x2_t {v1} = {e1};")
        self.emit(f"    float64x2_t {v2} = {e2};")
        self.emit(f"    tp_buf_st2_f64({ptr}, {base}, {v1});")
        self.emit(f"    tp_buf_st2_f64({ptr}, {base2}, {v2});")
        self.emit("}")
        self.emit(f"for (; {tk} + 2u <= {limit}; {tk} += 2u) {{")
        self.emit(f"    tp_buf_st2_f64({ptr}, {base}, {e1});")
        self.emit("}")
        self.emit("#endif")

    def st_ForRange(self, s: ir.ForRange) -> None:
        if self.types.get(s.var) is not Type.I64:
            raise CGenError(f"{self.f.name}: range variable {s.var} must be an I64 local")
        if not isinstance(s.step, ir.Const) or s.step.type is not Type.I64 or s.step.value == 0:
            raise CGenError(f"{self.f.name}: range step must be a non-zero I64 Const")
        if s.start.type is not Type.I64 or s.stop.type is not Type.I64:
            raise CGenError(f"{self.f.name}: range bounds must be I64")
        step = s.step.value
        _i64_lit(step)
        ts, te = self.tmp("int64_t"), self.tmp("int64_t")
        a = self.ev(s.start)
        self.emit(f"{ts} = {a};")                     # range() evaluates its arguments once
        b = self.ev(s.stop)
        self.emit(f"{te} = {b};")
        tn, tk = self.tmp("uint64_t"), self.tmp("uint64_t")
        mag = f"UINT64_C({abs(step)})"
        var = _ident("l", s.var)
        # Iteration count computed in unsigned arithmetic, as range's length: no overflow for any
        # start/stop/step, and the variable stays between start and stop.
        if step > 0:
            self.emit(f"if ({ts} < {te}) {{")
            self.emit(f"    {tn} = ((uint64_t){te} - (uint64_t){ts} - 1u) / {mag} + 1u;")
            sign = "+"
        else:
            self.emit(f"if ({ts} > {te}) {{")
            self.emit(f"    {tn} = ((uint64_t){ts} - (uint64_t){te} - 1u) / {mag} + 1u;")
            sign = "-"
        self.depth += 1
        par_open = s.par is not None
        if par_open:
            self._emit_region(s, ts, tn, abs(step))
        vec = self._vec_plan(s) if step == 1 else None
        r = self.osr_sites.get(id(s)) if self.osr and self.snapshot and not par_open else None
        if self.snapshot and r is None and not self.tree:
            # no polling in a snapshot holder without an OSR-style exit (#141): a plain loop (a holder in
            # an epoch tree takes the chunked loop: its chunks compare the epoch, `poll`)
            self.emit(f"{tk} = 0;")
            if vec is not None:
                self._emit_vec_loop(vec, ts, tk, tn)
            self.emit(f"for (; {tk} < {tn}; {tk}++) {{")
            self.depth += 1
            self.brk.append(None)
        else:
            # Chunked polling (#206): the trip count is known, so poll once per TP_POLL_INTERVAL
            # iterations. `continue` stays inside the chunk loop; `break` must leave both loops.
            te2, label = self.tmp("uint64_t"), f"tp_brk{self.label_n}"
            self.label_n += 1
            self.emit(f"for ({tk} = 0; {tk} < {tn}; ) {{")
            self.depth += 1
            if r is not None:
                # Not before the first chunk: a loop shorter than TP_POLL_INTERVAL keeps its whole
                # critical section (still an execution CPython can produce); only a long loop detaches.
                self.emit(f"if ({tk} != 0) {{")
                self.depth += 1
                self.snap_poll(r.site, f"(int64_t)((uint64_t){ts} {sign} {tk} * {mag})", te, step)
                self.depth -= 1
                self.emit("}")
            else:
                self.poll(every_time=True)
            self.emit(f"{te2} = {tn} - {tk} > (uint64_t)TP_POLL_INTERVAL ? {tk} + (uint64_t)TP_POLL_INTERVAL : {tn};")
            if vec is not None:
                self._emit_vec_loop(vec, ts, tk, te2)
            self.emit(f"for (; {tk} < {te2}; {tk}++) {{")
            self.depth += 1
            self.brk.append(label)
        self.emit(f"{var} = (int64_t)((uint64_t){ts} {sign} {tk} * {mag});")
        site = self.osr_sites.get(id(s)).site if self.osr and id(s) in self.osr_sites else None
        if site is not None:
            self.osr_ctx.append((site, var, te, step))
        self.stmts(s.body)
        if site is not None:
            self.osr_ctx.pop()
        label = self.brk.pop()
        self.depth -= 1
        self.emit("}")
        if label is not None:
            self.depth -= 1
            self.emit("}")
            if label in self.used_labels:
                self.emit(f"{label}: ;")
        if par_open:
            self.emit("}")                  # the sequential `else` of the parallel region
        self.depth -= 1
        self.emit("}")

    def _par_collect(self, e: ir.Expr, scalars: set, arrays: set) -> None:
        if isinstance(e, ir.Local):
            scalars.add(e.name)
        elif isinstance(e, ir.Index):
            arrays.add(e.array)
            self._par_collect(e.index, scalars, arrays)
        elif isinstance(e, ir.ToFloat):
            self._par_collect(e.operand, scalars, arrays)
        elif isinstance(e, ir.BinOp):
            self._par_collect(e.left, scalars, arrays)
            self._par_collect(e.right, scalars, arrays)
        elif isinstance(e, ir.UnaryOp):
            self._par_collect(e.operand, scalars, arrays)
        elif not isinstance(e, ir.Const):
            raise CGenError(f"{self.f.name}: {type(e).__name__} in a parallel loop body")

    def _emit_region(self, s: ir.ForRange, ts: str, tn: str, mag: int) -> None:
        """SPEC N-15: opens `if (<big enough and threads> ) { region } else {`; the caller closes the
        else with the sequential loop it emits next. The body is the verified `par` loop body
        (StoreIndex statements of F64 arithmetic), outlined into `tp_pbody_*`, which declares the
        names it uses as locals copied from a context struct, so the existing statement and
        expression emitters produce its code unchanged. Nothing in it can fail, deopt or build an
        exception (the verifier's rule); cgen refuses text that tries."""
        f, info = self.f, s.par
        if not f.parallel or not isinstance(info, ir.ParInfo) or s.step.value <= 0:
            raise CGenError(f"{f.name}: ForRange.par on a loop that cannot be parallel (unmarked "
                            "function, bad step or no ParInfo)")
        scalars: set[str] = set()
        arrays: set[str] = set()
        reds: list[tuple[str, str, ir.Expr]] = []         # (accumulator, op name, the other operand)
        if info.reduce:
            if info.stored or len(info.reduce) != len(s.body):
                raise CGenError(f"{f.name}: parallel reduction loop with stores or a missing reduction")
            def key(x):
                return x.then[0].target if isinstance(x, ir.If) and len(x.then) == 1 else getattr(x, "target", "")
            for st, (acc, opn) in zip(sorted(s.body, key=key), info.reduce):
                if opn in ("MIN", "MAX"):
                    c = st.cond if isinstance(st, ir.If) else None
                    a = st.then[0] if isinstance(st, ir.If) and len(st.then) == 1 else None
                    if (not isinstance(c, ir.Compare) or not isinstance(a, ir.Assign) or st.orelse
                            or a.target != acc or acc == s.var or a.value.type not in (Type.I64, Type.F64)
                            or self.types.get(acc) is not a.value.type):
                        raise CGenError(f"{f.name}: parallel min/max statement is not `if e < acc: acc = e`")
                    reds.append((acc, opn, a.value))
                    self._par_collect(a.value, scalars, arrays)
                    continue
                v = st.value if isinstance(st, ir.Assign) else None
                if (not isinstance(v, ir.BinOp) or st.target != acc or v.op.name != opn
                        or opn not in ("ADD", "MUL", "AND", "OR", "XOR") or v.type is not Type.I64
                        or self.types.get(acc) is not Type.I64 or acc == s.var):
                    raise CGenError(f"{f.name}: parallel reduction statement is not `acc = acc op e`")
                if isinstance(v.left, ir.Local) and v.left.name == acc:
                    other = v.right
                elif isinstance(v.right, ir.Local) and v.right.name == acc:
                    other = v.left
                else:
                    raise CGenError(f"{f.name}: parallel reduction of {acc} does not read {acc}")
                reds.append((acc, opn, other))
                self._par_collect(other, scalars, arrays)
            if any(x in scalars for x, _, _ in reds):
                raise CGenError(f"{f.name}: a parallel reduction reads its accumulator")
        else:
            for st in s.body:
                if not isinstance(st, ir.StoreIndex):
                    raise CGenError(f"{f.name}: parallel loop body has a {type(st).__name__}")
                arrays.add(st.array)
                self._par_collect(st.value, scalars, arrays)
        scalars.discard(s.var)
        for a in arrays:
            if a not in self.arrays and a not in self.local_arrays:
                raise CGenError(f"{f.name}: parallel loop array {a} is not an array")
            if a in self.arrays and self.arrays[a].buffer:
                raise CGenError(f"{f.name}: parallel loop over buffer array {a}")
        for x in scalars:
            if self.types.get(x) not in (Type.F64, Type.I64):
                raise CGenError(f"{f.name}: parallel loop scalar {x} is not f64/i64")
        k = len(self.par_defs)
        tag = _ident("tp_par", f"{f.name}{'_fast' if self.fast else ''}_{k}")
        ctx_t, body_f = f"{tag}_ctx", f"{tag}_body"
        fields = ["    int64_t tp_ts;"]
        decls = ["    int64_t " + _ident("l", s.var) + " = 0;"]
        sets = []
        for a in sorted(arrays):
            at = self.arrays[a].type if a in self.arrays else self.local_arrays[a]
            ident = _ident("l", a)
            fields.append(f"    {_ARRAY_CT[at]} *{ident};")
            if a in self.arrays:                           # a parameter is already a pointer
                decls.append(f"    {_ARRAY_CT[at]} *{ident} = c->{ident};")
                sets.append(f"tp_pr.{ident} = {ident};")
            else:                                          # a local array is a struct: the worker's copy
                decls.append(f"    {_ARRAY_CT[at]} {ident} = *c->{ident};")
                sets.append(f"tp_pr.{ident} = &{ident};")
        for x in sorted(scalars):
            ident, ct = _ident("l", x), _CT[self.types[x]]
            fields.append(f"    {ct} {ident};")
            decls.append(f"    {ct} {ident} = c->{ident};")
            sets.append(f"tp_pr.{ident} = {ident};")
        if reds:
            fields += ["    unsigned char *tp_pst;"] + [f"    {_CT[self.types[a]]} *tp_part{j};"
                                                       for j, (a, _, _) in enumerate(reds)]
        saved = (self.lines, self.temps, self.depth, self.brk, self.in_par)
        self.lines, self.temps, self.depth, self.brk, self.in_par = [], [], 2, [], True
        try:
            if reds:
                # Assign statements go through the ordinary emitter; a MIN/MAX statement is emitted
                # here: the chunk folds from its own first element with strict < (> for max), and a
                # NaN element marks the chunk bad (the region is rerun sequentially, see tp_runtime.h).
                by_acc = {acc: (opn, e) for acc, opn, e in reds}
                for st in s.body:
                    if isinstance(st, ir.If):
                        acc = st.then[0].target
                        opn, e = by_acc[acc]
                        j = [r[0] for r in reds].index(acc)
                        v = self.ev(e)
                        ident, cmp = _ident("l", acc), "<" if opn == "MIN" else ">"
                        if e.type is Type.F64:
                            self.emit(f"if ({v} != {v}) {{ tp_rc = 1; goto tp_exit; }} /*tpmm*/")
                        self.emit(f"if (!tp_has{j}) {{ {ident} = {v}; tp_has{j} = 1; }} /*tpmm*/")
                        self.emit(f"else if ({v} {cmp} {ident}) {{ {ident} = {v}; }} /*tpmm*/")
                    else:
                        self.stmts((st,))
            else:
                self.stmts(s.body)
            body_lines, body_temps = self.lines, self.temps
        finally:
            self.lines, self.temps, self.depth, self.brk, self.in_par = saved
        text = "\n".join(ln for ln in body_lines if "/*tpmm*/" not in ln)
        if reds:
            # the one failure path a reduction body has: the sequential overflow check, which here
            # marks the chunk bad (the worker's own tp_rc / tp_exit); nothing else may remain
            text = re.sub(r"^\s*tp_s = tp_(add|sub|mul)_i64\(.*\);\n?", "", text, flags=re.M)
            text = re.sub(r"^\s*if \(tp_s != 0\) \{ tp_rc = tp_s; goto tp_exit; \}\n?", "", text, flags=re.M)
        for banned in ("goto", "tp_rc", "tp_s ", "return", "tp_st", "tp_dict", "PyObject", "tp_release"):
            if banned in text:
                raise CGenError(f"{f.name}: parallel loop body emitted `{banned}`")
        sign_var = _ident("l", s.var)
        out = [f"typedef struct {{", *fields, f"}} {ctx_t};", "",
               f"static void {body_f}(const void *tp_c, unsigned tp_ci, uint64_t tp_k0, uint64_t tp_k1)", "{",
               f"    const {ctx_t} *c = (const {ctx_t} *)tp_c;",
               "    uint64_t tp_k;", *decls]
        if reds:
            out += ["    int tp_rc = 0;", "    int tp_s = 0;"]
            out += [f"    {_CT[self.types[acc]]} {_ident('l', acc)} = { {'MUL': '1', 'AND': '-1'}.get(opn, '0') };"
                    for acc, opn, _ in reds]
            out += [f"    int tp_has{j} = 0;" for j, (_, opn, _) in enumerate(reds) if opn in ("MIN", "MAX")]
            out.append("    (void)tp_rc; (void)tp_s;")
        for ct, n in body_temps:
            out.append(f"    {ct}{'' if ct.endswith('*') else ' '}{n} = 0;")
        out.append("    (void)c;" + "".join(f" (void){_ident('l', x)};" for x in sorted(scalars)))
        out.append(f"    for (tp_k = tp_k0; tp_k < tp_k1; tp_k++) {{")
        out.append(f"        {sign_var} = (int64_t)((uint64_t)c->tp_ts + tp_k * UINT64_C({mag}));")
        out += body_lines
        out.append("    }")
        if reds:
            out += [f"    c->tp_part{j}[tp_ci] = {_ident('l', acc)};" for j, (acc, _, _) in enumerate(reds)]
            out += [f"    if (!tp_has{j}) goto tp_exit;" for j, (_, opn, _) in enumerate(reds) if opn in ("MIN", "MAX")]
            out += ["    c->tp_pst[tp_ci] = TP_PAR_OK;", "    return;", "tp_exit:",
                    "    c->tp_pst[tp_ci] = TP_PAR_BAD;"]
        out += ["}", ""]
        self.par_defs.append("\n".join(out))
        w = max(1, info.weight)
        pok = self.tmp("int") if reds else None
        if reds:
            self.emit(f"{pok} = 0;")
        # #391: the list parameters the body stores, in statement order, consecutive stores into the
        # same list taken as one (a reader may miss the first value: the interpreter state after the
        # last is a state it can see). After the join the caller writes each iteration's slots through
        # in that order, which is the interpreter's store order. A list stored again after a store
        # into another list (a, b, a) has a state no final-value write can show (new a with old b, or
        # the reverse), so then the region is not taken where stores are written through
        # (free-threaded) and the sequential loop runs. With the bound proof a body stores into one
        # list parameter at most (only the loop's own list is proven), so this gate is defensive.
        wlists: list[str] = []
        for st in ([] if reds else s.body):
            if st.array in self.arrays and (not wlists or wlists[-1] != st.array):
                wlists.append(st.array)
        twice = len(set(wlists)) != len(wlists)
        gate = "!TP_LIST_WRITE_THROUGH && " if twice else ""
        if wlists:
            # #278 (b): a region that writes back into a Python list is off unless
            # TP_PAR_LIST_WRITEBACK (tp_runtime.h): copy-in and write-back dominate, so it runs
            # sequentially and the tp_par counters stay untouched. Constant-folded away by the compiler.
            gate = "TP_PAR_LIST_WRITEBACK && " + gate
        self.emit(f"if ({gate}{tn} >= (uint64_t)((TP_PAR_MIN_WORK + {w - 1}) / {w}) && tp_par_threads() > 1) {{")
        self.depth += 1
        self.emit(f"{ctx_t} tp_pr;")
        if reds:
            self.emit("unsigned char tp_pst[TP_PAR_HARD_CAP] = {0};")
            for j, (acc, _, _) in enumerate(reds):
                self.emit(f"{_CT[self.types[acc]]} tp_pp{j}[TP_PAR_HARD_CAP];")
        self.emit(f"tp_pr.tp_ts = {ts};")
        for line in sets:
            self.emit(line)
        if reds:
            self.emit("tp_pr.tp_pst = tp_pst;")
            for j in range(len(reds)):
                self.emit(f"tp_pr.tp_part{j} = tp_pp{j};")
        self.emit(f"(void)tp_par_run({body_f}, &tp_pr, {tn});")
        if reds:
            # Combine in chunk order with the sequential checks. All or none: an overflow anywhere
            # (a chunk, or here) leaves every accumulator untouched and the sequential loop runs.
            self.emit(f"{pok} = 1;")
            for j, (acc, opn, _) in enumerate(reds):
                self.emit(f"{_CT[self.types[acc]]} tp_rv{j} = {_ident('l', acc)};")
                if opn in ("MIN", "MAX"):
                    fn = "tp_par_combine_ext_f64" if self.types[acc] is Type.F64 else "tp_par_combine_ext_i64"
                    self.emit(f"{pok} = {pok} && {fn}({1 if opn == 'MAX' else 0}, &tp_rv{j}, tp_pp{j}, tp_pst) == 0;")
                else:
                    self.emit(f"{pok} = {pok} && tp_par_combine(TP_PAR_OP_{opn}, &tp_rv{j}, tp_pp{j}, tp_pst) == 0;")
            self.emit(f"if ({pok}) {{")
            for j, (acc, _, _) in enumerate(reds):
                self.emit(f"    {_ident('l', acc)} = tp_rv{j};")
            self.emit(f"    {_ident('l', s.var)} = (int64_t)((uint64_t){ts} + ({tn} - 1u) * UINT64_C({mag}));")
            self.emit("} else {")
            self.emit("    tp_par_rerun_note();")
            self.emit("}")
            self.depth -= 1
            self.emit("}")
            self.emit(f"if (!{pok}) {{")
            return
        if wlists and not twice:
            self.emit("#if TP_LIST_WRITE_THROUGH")
            self.emit("{ uint64_t tp_kf;")
            self.emit(f"  for (tp_kf = 0; tp_kf < {tn}; tp_kf++) {{")
            self.emit(f"    Py_ssize_t tp_sf = (Py_ssize_t)((uint64_t){ts} + tp_kf * UINT64_C({mag}));")
            for a in wlists:
                at, ptr = self._array(a)
                self.emit(f"    if ({_ARRAY_PFX[at]}_flush1({ptr}, tp_sf) < 0) {{ tp_rc = -1; goto tp_exit; }}")
            self.emit("  } }")
            self.emit("#endif")
        self.emit(f"{_ident('l', s.var)} = (int64_t)((uint64_t){ts} + ({tn} - 1u) * UINT64_C({mag}));")
        self.depth -= 1
        self.emit("} else {")

    def st_Return(self, s: ir.Return) -> None:
        rt = self.f.returns
        if rt is Type.NONE:
            if s.value is not None and not (isinstance(s.value, ir.Const) and s.value.value is None):
                raise CGenError(f"{self.f.name}: returns None but Return has a value")
            self.emit("tp_rc = 0; goto tp_exit;")
            return
        if s.value is None or s.value.type is not rt:
            raise CGenError(f"{self.f.name}: Return type mismatch (function returns {rt})")
        if rt is Type.OBJ and self.rmode:             # destination passing: built into the caller's slot
            self._rev(s.value, "*tp_out")
            self.emit("tp_rc = 0; goto tp_exit;")
            return
        v = self.ev(s.value)
        if rt is Type.OBJ and self.rmode:
            self.emit(f"*tp_out = {v};")
        elif rt is Type.OBJ:
            self._own_move_out(v)
        else:
            self.emit(f"*tp_out = {v};")
        self.emit("tp_rc = 0; goto tp_exit;")

    def st_Break(self, s) -> None:
        target = self.brk[-1] if self.brk else None
        if target:
            self.used_labels.add(target)
        self.emit(f"goto {target};" if target else "break;")

    def st_Continue(self, s) -> None:
        self.emit("continue;")

    # whole function

    def impl(self) -> str:
        f = self.f
        prologue = []
        for p in f.params:
            if not isinstance(p, ir.ArrayParam) and p.type is Type.OBJ and not self.rmode:
                # adopt the borrowed argument: the local owns its own reference (rule 1)
                prologue.append(f"    {_ident('l', p.name)} = Py_NewRef({_ident('p', p.name)});")
        self.stmts(f.body)
        if f.returns is Type.NONE:
            self.emit("tp_rc = 0;")
        else:
            self.emit(f'PyErr_SetString(PyExc_SystemError, {c_string("compiled function " + f.name + " ended without a return")});')
            self.emit("tp_rc = -1;")
        self.emit("goto tp_exit;")

        out = [_region_signature(f) if self.rmode else _impl_signature(f, fast=self.fast), "{",
               "    int tp_rc = 0;",
               "    int tp_s = 0;",
               "    int tp_pc = TP_POLL_INTERVAL; /* loop poll countdown (#141) */",
               ]
        body_text = "\n".join(self.lines)
        if not self.fast or "tp_st" in body_text:
            out.append("    tp_state *tp_st = (tp_state *)PyModule_GetState(tp_module);")
        if not self.fast or "tp_dict" in body_text:
            out.append("    PyObject *tp_dict = PyModule_GetDict(tp_module); /* borrowed: owned by the module */")
        params = {p.name for p in f.params} | {g.name for g in f.entry_globals}
        for name, t in self.local_arrays.items():
            out.append(f"    {_ARRAY_CT[t]} {_ident('l', name)} = {{0}};")
        for name, t in self.types.items():
            if name in params and (t is not Type.OBJ or self.rmode):
                continue
            init = "NULL" if t is Type.OBJ else "{0, NULL}" if t is Type.INT else "0"
            ct = "tp_rptr" if (self.rmode or name in self.rlocals) and t is Type.OBJ else _CT[t]
            out.append(f"    {ct}{'' if ct.endswith('*') else ' '}{_ident('l', name)} = {init};")
        for ct, n in self.temps:
            init = ("NULL" if ct in ("PyObject *", "tp_rptr") else "{0}" if ct in _CT_ARRAY_REV
                    else "{0, NULL}" if ct == "tp_int" else "0")
            sep = "" if ct.endswith("*") else " "
            out.append(f"    {ct}{sep}{n} = {init};")
        for rg in self.rgs:                    # SPEC N-12b: one region variable per site of a host
            out.append(f"    tp_region {rg} = {{0}};")
        # (a fast twin declares tp_st / tp_dict only when its body reads them: PyModule_GetState and
        # PyModule_GetDict are external calls, and a leaf must stay free of them to inline well)
        out.append("    (void)tp_s; (void)tp_pc;" + (" (void)tp_fd;" if self.fast else " (void)tp_ts;") + " (void)tp_t;"
                   + (" (void)tp_st;" if not self.fast or "tp_st" in body_text else "")
                   + (" (void)tp_dict;" if not self.fast or "tp_dict" in body_text else "")
                   + "".join(f" (void){_ident('l', n)};" for n in self.types if n not in params)
                   + "".join(f" (void){_ident('l', n)};" for n in self.local_arrays))
        # Depth guard (issue #57): nothing is owned yet, so a refusal returns directly and counts
        # nothing; every other exit goes through tp_exit, which leaves exactly once.
        for p in f.params:
            if isinstance(p, ir.Param) and p.cls is not None and self.rmode:
                # a region pointer is of the one class the verifier proved; None is the only other value
                out.append(f"    if ({_ident('l', p.name)} == NULL) return 1;")
            elif isinstance(p, ir.Param) and p.cls is not None:
                k = self._class(p.cls)
                out.append(f"    if ({_param_cls_fail(_ident('p', p.name), k, p.optional, f.owner is not None and p is f.params[0])}) return 1;")
        k_bound = None if self.rmode else self.mg.bounded.get(f.name)
        if self.fast:
            # Fast twin of a bounded function (module docstring, "Fast entry"): the caller proved
            # room for every frame this call tree can have, so there is nothing to count or refuse.
            pass
        else:
            if k_bound is not None:
                # Precheck: room for the k frames of this whole call tree, then run its uncounted
                # twin. Without room, fall through to the counted path below, which raises
                # RecursionError at exactly the call where the interpreter would.
                out.append(f"    if (tp_depth_room(tp_ts, tp_t, {k_bound})) {{")
                out.append("        int tp_fr;")
                out.append("        tp_trace_fast_hit();")
                out.append(f"        tp_fr = {_ident('tp_fimpl', f.name)}({_impl_call_args(f, '1')});")
                out.append("        tp_depth_done(tp_t);")
                out.append("        return tp_fr;")
                out.append("    }")
            out.append("    if (tp_enter_call(tp_ts, tp_t) != 0) return -1;")
        # Eval breaker (#141): a snapshot-holding function never polls and defers others' polls.
        if self.snapshot:
            out.append("    tp_t->snapshot_depth++;")
            if self.osr:
                # #152: only the call the wrapper just entered gets the context; internal callees see NULL
                out.append("    tp_osr *tp_my = tp_t->osr; tp_t->osr = NULL;")
        else:
            if self.writer and self.osr:
                # #255 (d2): the statement exits' context, taken before the poll can run Python code
                out.append("    tp_osr *tp_my = tp_t->osr; tp_t->osr = NULL;")
            if not self.fast and self.tree:
                # #414: a member of an epoch tree: -1 an exception, 1 the tree's epoch moved (a deopt)
                out.append("    { int tp_pq = tp_epoch_poll(tp_t, tp_st->breaker); "
                           "if (tp_pq != 0) { tp_rc = tp_pq; goto tp_exit; } }")
            elif not self.fast:
                out.append("    if (tp_poll(tp_t, tp_st->breaker) != 0) { tp_rc = -1; goto tp_exit; }")
        if self.rmode == "c":
            # #431: tests only (-DTP_TEST_REGION_HOOK). The entry poll of a region consumer is where a
            # signal handler or another thread could change a class; it runs before any field read of
            # this activation. The module-level `__tp_test_region_hook__()` runs right after it, so a
            # test can make that change at an exact call, with no timer. It fires on every entry while
            # the module dict holds it (the test removes it once it has acted); an exception is an error.
            out += ["#ifdef TP_TEST_REGION_HOOK",
                    "    { PyObject *tp_hk = NULL;",
                    "      if (PyDict_GetItemStringRef(tp_dict, \"__tp_test_region_hook__\", &tp_hk) > 0) {",
                    "          PyObject *tp_hr = PyObject_CallNoArgs(tp_hk); Py_DECREF(tp_hk);",
                    "          if (tp_hr == NULL) { tp_rc = -1; goto tp_exit; }",
                    "          Py_DECREF(tp_hr); } }",
                    "#endif"]
        out += prologue
        out += self.lines
        out.append("tp_exit:")
        out += self._own_release_all()
        out += [f"    tp_region_free(&{rg});" for rg in self.rgs]
        if self.snapshot:
            out.append("    tp_t->snapshot_depth--;")
        if not self.fast:
            out.append("    tp_leave_call(tp_t);")
        out.append("    return tp_rc;")
        out.append("}")
        out.append("")
        return "\n".join(out)

    def generate(self) -> str:
        """The impl (preceded by its fast twin when bounded) and the wrapper."""
        parts = []
        if self.rmode:
            text = self.impl()
            return f"TP_FASTMATH_BEGIN\n{text}TP_FASTMATH_END\n" if self.f.fastmath else text
        if self.f.name in self.mg.bounded:
            twin = _FnGen(self.mg, self.f, fast=True)
            twin_text = twin.impl()
            parts += twin.par_defs
            parts.append(twin_text)
        impl_text = self.impl()
        parts += self.par_defs
        parts.append(impl_text)
        if self.f.fastmath:
            parts = ["TP_FASTMATH_BEGIN", *parts, "TP_FASTMATH_END"]
        parts.append(self.wrapper())
        return "\n".join(parts)

    def wrapper(self) -> str:
        f = self.f
        name_k = self.mg.name_index(f.name)
        n = len(f.params)
        L = [f"static PyObject *{_ident('tp_wrap', f.name)}(PyObject *tp_module, PyObject *const *tp_args, "
             "Py_ssize_t tp_nargs, PyObject *tp_kwnames)", "{",
             "    int tp_s = 0, tp_x = 0;",
             "    PyThreadState *tp_ts = PyThreadState_GetUnchecked(); /* the one lookup of this call (#125) */",
             "    tp_tls *tp_t = tp_tls_get(); /* and its one TLS-address lookup (#125) */"]
        if f.returns not in (Type.NONE,):
            init = "NULL" if f.returns is Type.OBJ else "0"
            L.append(f"    {_CT[f.returns]} tp_r = {init};")
        args = []
        arrays = []         # list parameters: copy-in / write-back under a critical section
        buffers = []        # buffer parameters: a Py_buffer export held for the whole call (#149)
        direct = []         # #255: lists read element by element (ir.direct_lists), no copy-in, no lock
        is_direct = ir.direct_lists(f)
        if any(isinstance(p, ir.ArrayParam) and p.buffer is None for p in f.params) and not is_direct:
            L.append("    tp_cs tp_lock = {0};")
        for i, p in enumerate(f.params):
            if isinstance(p, ir.ArrayParam):
                L.append(f"    {'tp_buf' if p.buffer else _ARRAY_CT[p.type]} tp_a{i} = {{0}};")
                args.append(f"&tp_a{i}")
                (buffers if p.buffer else direct if is_direct else arrays).append((i, p))
            elif p.type is Type.OBJ:
                args.append(f"tp_args[{i}]")            # borrowed for the call's duration
            else:
                L.append(f"    {_CT[p.type]} tp_a{i} = 0;")
                args.append(f"tp_a{i}")
        if f.returns is not Type.NONE:
            args.append("&tp_r")
        # PyBuffer_Release first (cannot fail), then the lists' write-back and the critical section
        exits = [f"    tp_buf_exit(&tp_a{i});" for i, p in buffers]
        exits += [f"    if ({_ARRAY_PFX[p.type]}_exit(&tp_a{i}) < 0) tp_x = -1;" for i, p in arrays]
        if arrays:
            exits.append("    tp_cs_end(&tp_lock);       /* after the write-back; a no-op if never taken */")
        has_exits = bool(arrays or buffers)
        L.append("    (void)tp_x;")
        # arity / keywords -> the interpreted function raises CPython's own TypeError
        # tracing, profiling or monitoring active (SPEC N-14): the interpreted original, before anything
        L.append("    " + _traced_call(self.mg, f, "goto tp_deopt;"))
        L.append(f"    if (tp_nargs != {n} || (tp_kwnames != NULL && PyTuple_GET_SIZE(tp_kwnames) != 0)) goto tp_deopt;")
        # fixed-layout classes: not compiled -> interpreted; Param.cls guards (before any effect)
        classes = self.mg.uses(f)
        cls_params = [(i, p) for i, p in enumerate(f.params)
                      if isinstance(p, ir.Param) and p.cls is not None]
        for cname in classes:
            self.mg.cls(f.name, cname)
        if classes:
            L.insert(3, "    tp_state *tp_st = (tp_state *)PyModule_GetState(tp_module);")
            L.append("    if (!(" + " && ".join(f"tp_st->cls_ok[{self.mg.class_index[n]}]"
                                                 for n in classes) + ")) goto tp_deopt;")
        for i, p in cls_params:
            L.append(f"    if ({_param_cls_fail(f'tp_args[{i}]', self._class(p.cls), p.optional, f.owner is not None and i == 0)}) goto tp_deopt;")
        if classes and f.entry_globals and not f.pure:
            # module docstring, rule 8: a closed impure function must not reach a slow path
            for cname in classes:
                L.append(f"    tp_s = {self._current('NULL', cname)};")
                L.append("    if (tp_s < 0) goto tp_error;")
                L.append("    if (!tp_s) goto tp_deopt;")
            for cname in self.mg.globals_read(f):
                L.append(f"    tp_s = {self._global_ok(cname)};")
                L.append("    if (tp_s < 0) goto tp_error;")
                L.append("    if (!tp_s) goto tp_deopt;")
        # scalar guards: exact type (and i64 range)
        for i, p in enumerate(f.params):
            if not isinstance(p, ir.ArrayParam) and p.type in _UNBOX:
                L.append(f"    tp_s = {_UNBOX[p.type]}(tp_args[{i}], &tp_a{i});")
                L.append("    if (tp_s < 0) goto tp_error;")
                L.append("    if (tp_s != 0) goto tp_deopt;")
        # buffer arrays: exact type, then one Py_buffer export each, held until every exit runs
        # `exits` (a failed guard leaves the struct zeroed, so its exit is a no-op)
        for i, p in buffers:
            fmt1, fmt2 = _BUFFER_FMT[p.type]
            kind = _BUFFER_KINDS[p.buffer]
            enter = {"numpy": "tp_buf_enter_np", "memoryview": "tp_buf_enter_mv"}.get(p.buffer, "tp_buf_enter")
            exact = ("(PyObject *)&PyMemoryView_Type" if p.buffer == "memoryview"
                     else f"((tp_state *)PyModule_GetState(tp_module))->buf_types[{kind}]")
            L.append(f"    tp_s = {enter}(tp_args[{i}], {exact}, "
                     f"{fmt1}, {fmt2}, {int(p.stored)}, &tp_a{i});")
            L.append("    if (tp_s < 0) goto tp_error;")
            L.append("    if (tp_s != 0) goto tp_deopt;")
        if direct:
            # #255: exact lists (a subclass may override __getitem__ / __len__), not copied; the
            # wrapper's arguments keep them alive for the call
            L.append("    if (" + " || ".join(f"!PyList_CheckExact(tp_args[{i}])" for i, _ in direct)
                     + ") goto tp_deopt;")
            for i, _ in direct:
                L.append(f"    tp_a{i}.list = tp_args[{i}];   /* borrowed; read by tp_list_ld_* */")
        gnames = []
        if f.entry_globals or self.epoch:
            L.insert(3, "    PyObject *tp_dict = PyModule_GetDict(tp_module); /* borrowed */")
            if not classes:
                L.insert(3, "    tp_state *tp_st = (tp_state *)PyModule_GetState(tp_module);")
        # #414: one instant for the entry globals: a call that runs under the epoch reads them with the
        # epoch (an unwatched module: always interpreted); an impure function holding no list reads two
        # or more in one snapshot too (it has no other shared read after entry, `_check_entry_order`)
        one_instant = not arrays and (self.epoch or len(f.entry_globals) > 1)
        if one_instant:
            n_g = len(f.entry_globals)
            L.append("    uint64_t tp_ge = 0;")
            for j, g in enumerate(f.entry_globals):
                L.append(f"    {_CT[g.type]} tp_g{j} = 0;")
                gnames.append(f"tp_g{j}")
            if self.epoch:
                L.append("    if (tp_st->watch_id1 <= 0) goto tp_deopt;")
            if n_g:
                names = ", ".join(f"tp_st->names[{self.mg.name_index(g.name)}]" for g in f.entry_globals)
                L.append(f"    {{ PyObject *const tp_gn[{n_g}] = {{{names}}};")
                L.append(f"      PyObject *tp_go[{n_g}];")
                L.append(f"      tp_s = tp_eg_snapshot(tp_dict, tp_gn, {n_g}, tp_go, &tp_ge);")
                for j, g in enumerate(f.entry_globals):
                    L.append(f"      if (tp_s == 0) tp_s = {_UNBOX[g.type]}(tp_go[{j}], &tp_g{j});")
                L.append(f"      for (int tp_gi = 0; tp_gi < {n_g}; tp_gi++) Py_XDECREF(tp_go[tp_gi]); }}")
            else:
                L.append("    tp_s = tp_eg_snapshot(tp_dict, NULL, 0, NULL, &tp_ge);")
            L.append("    if (tp_s < 0) goto tp_error;")
            L.append("    if (tp_s != 0) goto tp_deopt;")
            L.append("    (void)tp_ge;")
        if f.entry_globals and arrays:
            # #390: nothing inside the lists' critical section may wait (a wait detaches and suspends
            # the section), and a dict read can. So the entry globals are read here, before the lists
            # are locked, in the module dict's section with the epoch (tp_eg_snapshot); after the
            # copy-in the epoch must be unchanged (tp_eg_current), which makes the values current
            # inside the lists' section. Unwatched (no dict-watcher id): nothing to re-check, deopt.
            n_g = len(f.entry_globals)
            L.append("    uint64_t tp_ge = 0;")
            for j, g in enumerate(f.entry_globals):
                L.append(f"    {_CT[g.type]} tp_g{j} = 0;")
                gnames.append(f"tp_g{j}")
            L.append("    if (tp_st->watch_id1 <= 0) goto tp_deopt;")
            names = ", ".join(f"tp_st->names[{self.mg.name_index(g.name)}]" for g in f.entry_globals)
            L.append(f"    {{ PyObject *const tp_gn[{n_g}] = {{{names}}};")
            L.append(f"      PyObject *tp_go[{n_g}];")
            L.append(f"      tp_s = tp_eg_snapshot(tp_dict, tp_gn, {n_g}, tp_go, &tp_ge);")
            for j, g in enumerate(f.entry_globals):
                L.append(f"      if (tp_s == 0) tp_s = {_UNBOX[g.type]}(tp_go[{j}], &tp_g{j});")
            L.append(f"      for (int tp_gi = 0; tp_gi < {n_g}; tp_gi++) Py_XDECREF(tp_go[tp_gi]); }}")
            L.append("    if (tp_s < 0) goto tp_error;")
            L.append("    if (tp_s != 0) goto tp_deopt;")
        # aliasing guard, then copy-in
        if len(arrays) > 1:
            objs = ", ".join(f"tp_args[{i}]" for i, _ in arrays)
            L.append(f"    {{ PyObject *const tp_objs[{len(arrays)}] = {{{objs}}};")
            L.append(f"      if (tp_any_same(tp_objs, {len(arrays)})) goto tp_deopt; }}")
        if arrays:
            # Free-threaded (#159): the lists' critical section(s) from before the first copy-in to
            # after the last write-back (every exit runs `exits`). A non-list argument deopts here,
            # as tp_*_array_enter would, without being locked.
            L.append("    if (" + " || ".join(f"!PyList_CheckExact(tp_args[{i}])" for i, _ in arrays)
                     + ") goto tp_deopt;")
            second = f"tp_args[{arrays[1][0]}]" if len(arrays) == 2 else "NULL"
            L.append(f"    tp_cs_begin(&tp_lock, tp_args[{arrays[0][0]}], {second});")
        for i, p in arrays:
            L.append(f"    tp_s = {_ARRAY_PFX[p.type]}_enter(tp_args[{i}], &tp_a{i});")
            L.append("    if (tp_s < 0) goto tp_error;")
            L.append("    if (tp_s != 0) goto tp_deopt;")
        if f.entry_globals and arrays:
            L.append("    if (!tp_eg_current(tp_ge)) goto tp_deopt;   /* #390: a watched global changed */")
        for j, g in enumerate(f.entry_globals if not arrays and not one_instant else ()):
            # entry read of a module global: exact type or deopt (still before any effect)
            k = self.mg.name_index(g.name)
            L.append(f"    {_CT[g.type]} tp_g{j} = 0;")
            L.append(f"    {{ PyObject *tp_go = tp_global(tp_dict, tp_st->names[{k}]);")
            L.append("      if (tp_go == NULL) {")
            L.append("          if (!PyErr_ExceptionMatches(PyExc_NameError)) goto tp_error;")
            L.append("          PyErr_Clear(); goto tp_deopt; }")
            L.append(f"      tp_s = {_UNBOX[g.type]}(tp_go, &tp_g{j}); Py_DECREF(tp_go); }}")
            L.append("    if (tp_s < 0) goto tp_error;")
            L.append("    if (tp_s != 0) goto tp_deopt;")
            gnames.append(f"tp_g{j}")
        if gnames:
            at = len(args) - (1 if f.returns is not Type.NONE else 0)
            args[at:at] = gnames
        osr = self.osr
        if osr:
            lst = [i for i, p in arrays]
            l0 = f"tp_args[{lst[0]}]" if lst else "NULL"
            l1 = f"tp_args[{lst[1]}]" if len(lst) > 1 else "NULL"
            lock = "&tp_lock" if lst else "NULL"
            L.append(f"    tp_osr tp_ox = {{{lock}, {{{l0}, {l1}}}, NULL}};")
            L.append("    tp_t->osr = &tp_ox;      /* #152: taken by the impl at entry */")
        if self.epoch:
            # #414: tests only, the point where another thread could rebind a global and then write what
            # the body reads (-DTP_TEST_EG_HOOK)
            L.append("#ifdef TP_TEST_EG_HOOK")
            L.append("    { PyObject *tp_hk = NULL;")
            L.append("      if (PyDict_GetItemStringRef(tp_dict, \"__tp_test_eg_hook__\", &tp_hk) > 0) {")
            L.append("          PyObject *tp_hr = PyObject_CallNoArgs(tp_hk); Py_DECREF(tp_hk);")
            L.append("          if (tp_hr == NULL) goto tp_error;")
            L.append("          Py_DECREF(tp_hr); } }")
            L.append("#endif")
        # #414 polls (leader decision 2026-11-15): the polls inside the call run the eval breaker. This frame
        # enters the epoch tree: it publishes the epoch it read for the tree's polls (`tp_epoch_poll_slow`
        # compares it) with a cleared poll flag, and restores the outer values after the impl. A wrapper
        # that is no root but whose call tree reaches a tree member hides any outer tree from it (a
        # finalizer can run this wrapper inside one; its polls must not compare a tree it is not part of)
        enter = self.epoch and _tree_polls()
        hide = not self.epoch and _tree_polls() and self.mg.touches_tree(f)
        if enter:
            L.append("    uint64_t tp_te = tp_t->tree_epoch; int tp_tx = tp_t->poll_raised;   /* #414: the outer tree */")
            L.append("    tp_t->tree_epoch = tp_ge; tp_t->poll_raised = 0;")
        elif hide:
            L.append("    uint64_t tp_te = tp_t->tree_epoch; tp_t->tree_epoch = 0;   /* #414: in no epoch tree */")
        im = f.imports_math
        if im:
            # #673: the body's `import math`, once, after every guard (a deopt before it redoes the whole call,
            # which imports once). From here every redo is the continuation, which takes this import's result.
            if not f.pure or f.import_resume is None or arrays or buffers or direct or osr:
                raise CGenError(f"{f.name}: `import math` in a function that is not pure or holds lists (#673)")
            L.insert(3, "    PyObject *tp_m = NULL;   /* #673: what the body's `import math` returned */")
            L.append("    { tp_state *tp_mst = (tp_state *)PyModule_GetState(tp_module);")
            L.append("      if (tp_mst->builtins == NULL) goto tp_deopt;")
            L.append("      tp_m = tp_import_math(tp_mst->builtins, PyModule_GetDict(tp_module));")
            L.append("      if (tp_m == NULL) goto tp_error;")
            L.append("      if (tp_m != tp_mst->math) goto tp_cont; }")
        post = len(L)
        # #125: the impl call is one depth segment (tp_runtime.h "Segments"): reset before and after
        L.append("    tp_depth_seg_begin(tp_t);")
        L.append(f"    tp_s = {_ident('tp_impl', f.name)}(tp_module, tp_ts, tp_t{''.join(', ' + a for a in args)});")
        L.append("    tp_depth_seg_end(tp_t);")
        if enter:
            L.append("    int tp_px = tp_t->poll_raised;")
            L.append("    tp_t->tree_epoch = tp_te; tp_t->poll_raised = tp_tx;")
        elif hide:
            L.append("    tp_t->tree_epoch = tp_te;")
        if self.epoch:
            if _epoch_check():
                # #414: a result or an exception counts only if no watched global changed since the
                # snapshot (every read the call made is then a read at its own place); else redo. An
                # exception a poll raised (a handler's) is kept: the interpreter could raise it there
                drop = "tp_release(&tp_r); " if f.returns is Type.OBJ else ""
                L.append(f"    if (tp_s == 0 && !tp_eg_unchanged(tp_ge)) {{ {drop}goto tp_deopt; }}   /* #414 */")
                if enter:
                    L.append("    if (tp_s < 0 && !tp_px && !tp_eg_unchanged(tp_ge)) { PyErr_Clear(); goto tp_deopt; }")
                else:
                    L.append("    if (tp_s < 0 && !tp_eg_unchanged(tp_ge)) { PyErr_Clear(); goto tp_deopt; }")
        if osr:
            L.append("    tp_t->osr = NULL;")
            L.append("    if (tp_s == 2) {           /* left for the continuation: its result, lists already final */")
            L += ["  " + e for e in exits]
            L.append("        if (tp_x < 0) { Py_CLEAR(tp_ox.result); return NULL; }")
            L.append("        return tp_ox.result;")
            L.append("    }")
        if f.pure:
            L.append("    if (tp_s == 1) goto tp_deopt;")
            if im:
                L[post:] = [x.replace("goto tp_deopt", "goto tp_cont") for x in L[post:]]
                L.append("    if (tp_s < 0) goto tp_error;")
                L.append("    Py_CLEAR(tp_m);")
        else:
            # cgen proved there is no deopting node in an impure function; never redo after effects
            L.append("    if (tp_s == 1) { PyErr_SetString(PyExc_SystemError, "
                     "\"typedpython: deopt after an effect\"); goto tp_error; }")
        L.append("    if (tp_s < 0) goto tp_error;")
        # ok: write back, then box
        L += exits
        if f.returns is Type.OBJ:
            L.append("    if (tp_x < 0) { tp_release(&tp_r); return NULL; }")
            L.append("    return tp_r;")
        else:
            L.append("    if (tp_x < 0) return NULL;")
            if f.returns is Type.NONE:
                L.append("    return Py_NewRef(Py_None);")
            else:
                L.append(f"    return {_BOX[f.returns]}(tp_r);")
        L.append("tp_error:")
        if im:
            L.append("    Py_XDECREF(tp_m);")
        if has_exits:
            # keep CPython's exception; write-back still runs (partial updates stay visible)
            L.append("    { PyObject *tp_exc = PyErr_GetRaisedException();")
            L += ["  " + e for e in exits]
            L.append("      if (tp_x < 0) { PyObject *tp_exc2 = PyErr_GetRaisedException();")
            L.append("                      PyException_SetContext(tp_exc2, tp_exc); /* steals tp_exc */")
            L.append("                      PyErr_SetRaisedException(tp_exc2); }")
            L.append("      else PyErr_SetRaisedException(tp_exc); }")
        L.append("    return NULL;")
        L.append("tp_deopt:")
        L += exits
        L.append("    if (tp_x < 0) return NULL;")
        L.append(f"    return tp_cg_redo(tp_module, {name_k}, tp_args, tp_nargs, tp_kwnames);")
        if im:
            # #673: the rest of the body interpreted, given this call's arguments and the import's result
            r = f.import_resume
            L.append("tp_cont:")
            L.append(f"    {{ PyObject *tp_cf = NULL, *tp_ca[{n + 1}], *tp_cr = NULL;")
            L.append(f"      int tp_ck = PyDict_GetItemStringRef(PyModule_GetDict(tp_module), {c_string(r.name)}, &tp_cf);")
            L.append("      if (tp_ck == 0) PyErr_SetString(PyExc_SystemError, \"typedpython: continuation missing\");")
            L.append("      if (tp_ck > 0) {")
            for i in range(n):
                L.append(f"          tp_ca[{i}] = tp_args[{i}];")
            L.append(f"          tp_ca[{n}] = tp_m;")
            L.append(f"          tp_cr = PyObject_Vectorcall(tp_cf, tp_ca, {n + 1}, NULL);")
            L.append("          Py_DECREF(tp_cf); }")
            L.append("      Py_DECREF(tp_m);")
            L.append("      return tp_cr; }")
        L.append("}")
        L.append("")
        return "\n".join(L)


# --- fixed parts of the module -------------------------------------------------------------------

_TEMPLATE_IMPORT_MATH = r"""
/* #673: `import math` as the first statement of a compiled function, as CPython's IMPORT_NAME runs it in a
 * function: `__import__` from the function's builtins (ImportError when missing), called with ("math",
 * globals, None, None, 0) (a function frame has no locals mapping, so CPython passes None). The default
 * `__import__` is called as an object too: it imports exactly as PyImport_ImportModuleLevelObject does.
 * New reference, or NULL with the exception set. */
static PyObject *tp_import_math(PyObject *builtins, PyObject *globals)
{
    PyObject *imp = NULL, *name, *res;
    int k = PyDict_GetItemStringRef(builtins, "__import__", &imp);
    if (k < 0) return NULL;
    if (k == 0) {
        PyErr_SetString(PyExc_ImportError, "__import__ not found");
        return NULL;
    }
    name = PyUnicode_InternFromString("math");
    if (name == NULL) { Py_DECREF(imp); return NULL; }
    {
        PyObject *zero = PyLong_FromLong(0);
        PyObject *args[5] = {name, globals, Py_None, Py_None, zero};
        res = zero == NULL ? NULL : PyObject_Vectorcall(imp, args, 5, NULL);
        Py_XDECREF(zero);
    }
    Py_DECREF(name);
    Py_DECREF(imp);
    return res;
}
"""

_TEMPLATE_METHOD_TYPE = r'''
/* Compiled methods (module docstring, "Methods"). The type of the object that replaces a function
 * in a compiled class's dict. IMMUTABLE after tp_exec: the type has Py_TPFLAGS_IMMUTABLETYPE and each
 * object's fields are written once, by tp_method_new, before it is published in the class dict. */
typedef PyObject *(*tp_method_fn)(PyObject *module, PyObject *const *args, Py_ssize_t nargs,
                                  PyObject *kwnames);

typedef struct {
    PyObject_HEAD
    vectorcallfunc vectorcall;
    PyObject *module;       /* strong: the extension module (its state holds the class guards) */
    PyObject *func;         /* strong: the original Python function (`__wrapped__`) */
    tp_method_fn fn;        /* the generated wrapper: guards, impl, or the interpreted redo */
} tp_method_obj;

static PyObject *tp_method_vectorcall(PyObject *callable, PyObject *const *args, size_t nargsf,
                                      PyObject *kwnames)
{
    tp_method_obj *m = (tp_method_obj *)callable;
    return m->fn(m->module, args, PyVectorcall_NARGS(nargsf), kwnames);
}

/* Binds like a function (func_descr_get): C.m is the object itself, obj.m a bound method. */
static PyObject *tp_method_get(PyObject *self, PyObject *obj, PyObject *type)
{
    (void)type;
    if (obj == NULL || obj == Py_None) {
        return Py_NewRef(self);
    }
    return PyMethod_New(self, obj);
}

/* The attributes a function shows are the original function's (the five of SPEC N-11 / API.md
 * "Methods"); `__wrapped__` is a member. Looked up before the type's own `__doc__` / `__module__`. */
static PyObject *tp_method_getattro(PyObject *self, PyObject *name)
{
    if (PyUnicode_Check(name)
        && (PyUnicode_CompareWithASCIIString(name, "__name__") == 0
            || PyUnicode_CompareWithASCIIString(name, "__qualname__") == 0
            || PyUnicode_CompareWithASCIIString(name, "__doc__") == 0
            || PyUnicode_CompareWithASCIIString(name, "__module__") == 0)) {
        return PyObject_GetAttr(((tp_method_obj *)self)->func, name);
    }
    return PyObject_GenericGetAttr(self, name);
}

static PyObject *tp_method_repr(PyObject *self)
{
    PyObject *q = PyObject_GetAttrString(((tp_method_obj *)self)->func, "__qualname__"), *r;
    if (q == NULL) {
        return NULL;
    }
    r = PyUnicode_FromFormat("<compiled function %S at %p>", q, (void *)self);
    Py_DECREF(q);
    return r;
}

static int tp_method_traverse(PyObject *self, visitproc visit, void *arg)
{
    tp_method_obj *m = (tp_method_obj *)self;
    Py_VISIT(Py_TYPE(self));
    Py_VISIT(m->module);
    Py_VISIT(m->func);
    return 0;
}

static int tp_method_clear(PyObject *self)
{
    tp_method_obj *m = (tp_method_obj *)self;
    Py_CLEAR(m->module);
    Py_CLEAR(m->func);
    return 0;
}

static void tp_method_dealloc(PyObject *self)
{
    PyTypeObject *tp = Py_TYPE(self);
    PyObject_GC_UnTrack(self);
    (void)tp_method_clear(self);
    tp->tp_free(self);
    Py_DECREF(tp);
}

static PyMemberDef tp_method_members[] = {
    {"__vectorcalloffset__", Py_T_PYSSIZET, offsetof(tp_method_obj, vectorcall), Py_READONLY, NULL},
    {"__wrapped__", Py_T_OBJECT_EX, offsetof(tp_method_obj, func), Py_READONLY, NULL},
    {NULL, 0, 0, 0, NULL}
};

static PyType_Slot tp_method_slots[] = {
    {Py_tp_dealloc, (void *)tp_method_dealloc},
    {Py_tp_traverse, (void *)tp_method_traverse},
    {Py_tp_clear, (void *)tp_method_clear},
    {Py_tp_repr, (void *)tp_method_repr},
    {Py_tp_getattro, (void *)tp_method_getattro},
    {Py_tp_descr_get, (void *)tp_method_get},
    {Py_tp_call, (void *)PyVectorcall_Call},
    {Py_tp_members, (void *)tp_method_members},
    {0, NULL}
};

static PyType_Spec tp_method_spec = {
    "typedpython.compiled_function", sizeof(tp_method_obj), 0,
    Py_TPFLAGS_DEFAULT | Py_TPFLAGS_HAVE_GC | Py_TPFLAGS_IMMUTABLETYPE
        | Py_TPFLAGS_DISALLOW_INSTANTIATION | Py_TPFLAGS_METHOD_DESCRIPTOR
        | Py_TPFLAGS_HAVE_VECTORCALL,
    tp_method_slots
};

/* Install the descriptor for method `name` of `cls`: the class's own entry must be a plain Python
 * function. The original is stored in `table` under `qname` whatever it is. 0 = installed (*out is
 * the strong reference the module state keeps), 1 = not installed (absent or not a function: the
 * class is then not compiled), -1 = error. Init time only. */
static int tp_method_install(PyObject *type, PyObject *module, PyObject *cls, const char *name,
                             PyObject *qname, tp_method_fn fn, PyObject *table, PyObject **out)
{
    PyObject *orig = NULL;
    tp_method_obj *d = NULL;
    int found, rc = -1;

    found = tp_own_attr((PyTypeObject *)cls, name, &orig);
    if (found < 0) {
        return -1;
    }
    if (found == 0) {
        return 1;
    }
    if (PyDict_SetItem(table, qname, orig) < 0) {
        goto done;
    }
    if (!PyFunction_Check(orig)) {      /* exactly a Python function: no decorator wrapper */
        rc = 1;
        goto done;
    }
    d = PyObject_GC_New(tp_method_obj, (PyTypeObject *)type);
    if (d == NULL) {
        goto done;
    }
    d->vectorcall = tp_method_vectorcall;
    d->module = Py_NewRef(module);
    d->func = orig;
    orig = NULL;                        /* moved into the descriptor */
    d->fn = fn;
    PyObject_GC_Track((PyObject *)d);
    if (PyObject_SetAttrString(cls, name, (PyObject *)d) < 0) {
        Py_DECREF((PyObject *)d);
        goto done;
    }
    *out = (PyObject *)d;               /* the module state keeps the reference */
    rc = 0;
done:
    Py_XDECREF(orig);
    return rc;
}
'''

_TEMPLATE_REDO = r'''
/* Deopt: count it, then call __typedpython_interpreted__[name] with the original arguments. */
static PyObject *tp_cg_redo(PyObject *tp_module, int tp_name, PyObject *const *tp_args,
                            Py_ssize_t tp_nargs, PyObject *tp_kwnames)
{
    tp_state *tp_st = (tp_state *)PyModule_GetState(tp_module);
    PyObject *tp_dict = PyModule_GetDict(tp_module); /* borrowed: owned by the module */
    PyObject *tp_count = NULL, *tp_one = NULL, *tp_next = NULL, *tp_table = NULL, *tp_f = NULL;
    PyObject *tp_result = NULL;
    int tp_k;
    tp_one = PyLong_FromLong(1);
    if (tp_one == NULL) goto tp_done;
    /* The counter is a read-modify-write of a module global: under the module dict's critical
     * section, or concurrent deopts lose counts (#159). */
    tp_k = 0;
    Py_BEGIN_CRITICAL_SECTION(tp_dict);
    tp_k = PyDict_GetItemStringRef(tp_dict, "__typedpython_deopts__", &tp_count);
    if (tp_k == 0) PyErr_SetString(PyExc_RuntimeError, "typedpython: __typedpython_deopts__ is missing");
    if (tp_k > 0) {
        tp_next = PyNumber_Add(tp_count, tp_one);
        if (tp_next == NULL || PyDict_SetItemString(tp_dict, "__typedpython_deopts__", tp_next) < 0) tp_k = -1;
    }
    Py_END_CRITICAL_SECTION();
    if (tp_k <= 0) goto tp_done;
    tp_k = PyDict_GetItemStringRef(tp_dict, "__typedpython_interpreted__", &tp_table);
    if (tp_k == 0) PyErr_SetString(PyExc_RuntimeError, "typedpython: __typedpython_interpreted__ is missing");
    if (tp_k <= 0) goto tp_done;
    if (!PyDict_Check(tp_table)) {
        PyErr_SetString(PyExc_TypeError, "typedpython: __typedpython_interpreted__ is not a dict");
        goto tp_done;
    }
    tp_k = PyDict_GetItemRef(tp_table, tp_st->names[tp_name], &tp_f);
    if (tp_k == 0) PyErr_Format(PyExc_RuntimeError, "typedpython: no interpreted function %R", tp_st->names[tp_name]);
    if (tp_k <= 0) goto tp_done;
    tp_result = PyObject_Vectorcall(tp_f, tp_args, (size_t)tp_nargs, tp_kwnames);
tp_done:
    tp_release(&tp_count); tp_release(&tp_one); tp_release(&tp_next);
    tp_release(&tp_table); tp_release(&tp_f);
    return tp_result;
}
'''

def _state_functions(mg: _ModGen) -> str:
    """tp_traverse / tp_clear / tp_free of the module state. tp_clear also drops the dict watcher
    (module docstring, rule 5) while the module dict still exists: CPython calls m_clear and m_free
    before it releases md_dict (moduleobject.c module_clear / module_dealloc)."""
    L = [
        "static int tp_traverse(PyObject *tp_module, visitproc visit, void *arg)",
        "{",
        "    tp_state *tp_st = (tp_state *)PyModule_GetState(tp_module);",
        "    size_t i;",
        "    if (tp_st == NULL) return 0;",
        "    Py_VISIT(tp_st->breaker);",
        "    Py_VISIT(tp_st->builtins);",
        "    for (i = 0; i < sizeof(tp_st->ints) / sizeof(tp_st->ints[0]); i++) Py_VISIT(tp_st->ints[i]);",
        "    Py_VISIT(tp_st->mtype);",
        "    Py_VISIT(tp_st->math);",
        "    for (i = 0; i < sizeof(tp_st->mdescrs) / sizeof(tp_st->mdescrs[0]); i++) Py_VISIT(tp_st->mdescrs[i]);",
        "    for (i = 0; i < sizeof(tp_st->buf_types) / sizeof(tp_st->buf_types[0]); i++) Py_VISIT(tp_st->buf_types[i]);",
        "    for (i = 0; i < sizeof(tp_st->names) / sizeof(tp_st->names[0]); i++) Py_VISIT(tp_st->names[i]);",
        "    for (i = 0; i < sizeof(tp_st->orig_code) / sizeof(tp_st->orig_code[0]); i++) Py_VISIT(tp_st->orig_code[i]);",
        "    for (i = 0; i < sizeof(tp_st->kwnames) / sizeof(tp_st->kwnames[0]); i++) Py_VISIT(tp_st->kwnames[i]);",
        "    for (i = 0; i < sizeof(tp_st->classes) / sizeof(tp_st->classes[0]); i++) Py_VISIT(tp_st->classes[i]);",
        "    for (i = 0; i < sizeof(tp_st->descrs) / sizeof(tp_st->descrs[0]); i++) Py_VISIT(tp_st->descrs[i]);",
        "    for (i = 0; i < sizeof(tp_st->cls_rt) / sizeof(tp_st->cls_rt[0]); i++) Py_VISIT(tp_st->cls_rt[i].init);",
        "    return 0;",
        "}",
        "",
        "static int tp_clear(PyObject *tp_module)",
        "{",
        "    tp_state *tp_st = (tp_state *)PyModule_GetState(tp_module);",
        "    size_t i;",
        "    if (tp_st == NULL) return 0;",
        "    tp_globals_unwatch_builtins(tp_st->builtins, tp_st->watch_id1);",
        "    if (tp_st->watch_id1 > 0) tp_globals_unwatch(PyModule_GetDict(tp_module), &tp_st->watch_id1);",
        "    tp_release(&tp_st->breaker);",
        "    tp_release(&tp_st->builtins);",
        "    for (i = 0; i < sizeof(tp_st->ints) / sizeof(tp_st->ints[0]); i++) tp_release(&tp_st->ints[i]);",
        "    for (i = 0; i < sizeof(tp_st->gc) / sizeof(tp_st->gc[0]); i++) tp_gcache_clear(&tp_st->gc[i]);",
        "    for (i = 0; i < sizeof(tp_st->mdescrs) / sizeof(tp_st->mdescrs[0]); i++) tp_release(&tp_st->mdescrs[i]);",
        "    tp_release(&tp_st->mtype);",
        "    tp_release(&tp_st->math);",
        "    for (i = 0; i < sizeof(tp_st->buf_types) / sizeof(tp_st->buf_types[0]); i++) tp_release(&tp_st->buf_types[i]);",
        "    for (i = 0; i < sizeof(tp_st->orig_code) / sizeof(tp_st->orig_code[0]); i++) tp_release(&tp_st->orig_code[i]);",
        "    for (i = 0; i < sizeof(tp_st->names) / sizeof(tp_st->names[0]); i++) tp_release(&tp_st->names[i]);",
        "    for (i = 0; i < sizeof(tp_st->kwnames) / sizeof(tp_st->kwnames[0]); i++) tp_release(&tp_st->kwnames[i]);",
        "    for (i = 0; i < sizeof(tp_st->cls_ok) / sizeof(tp_st->cls_ok[0]); i++) tp_st->cls_ok[i] = 0;",
        "    for (i = 0; i < sizeof(tp_st->classes) / sizeof(tp_st->classes[0]); i++) tp_release(&tp_st->classes[i]);",
        "    for (i = 0; i < sizeof(tp_st->cls_rt) / sizeof(tp_st->cls_rt[0]); i++) tp_class_rt_clear(&tp_st->cls_rt[i], NULL, 0);",
        "    for (i = 0; i < sizeof(tp_st->descrs) / sizeof(tp_st->descrs[0]); i++) tp_release(&tp_st->descrs[i]);",
        "    return 0;",
        "}",
        "",
        "static void tp_free(void *tp_module) { (void)tp_clear((PyObject *)tp_module); }",
        "",
    ]
    return "\n".join(L)


def _par_stats_function() -> str:
    """`__typedpython_parallel__()`: (regions that used workers, workers started, failed thread
    creations, reduction regions rerun sequentially after an overflow) since import, so a test can prove the parallel path ran (SPEC N-15)."""
    return "\n".join([
        "static PyObject *tp_par_stats_fn(PyObject *tp_module, PyObject *tp_unused)",
        "{",
        "    int64_t tp_v[4];",
        "    (void)tp_module; (void)tp_unused;",
        "    tp_par_stats(tp_v);",
        "    return Py_BuildValue(\"(LLLL)\", (long long)tp_v[0], (long long)tp_v[1], (long long)tp_v[2], (long long)tp_v[3]);",
        "}",
        "",
        "static PyMethodDef tp_par_stats_def = {\"__typedpython_parallel__\", tp_par_stats_fn, METH_NOARGS, NULL};",
        "",
    ])


def _class_info_function(mg: _ModGen) -> str:
    """`__typedpython_class_info__()`: {class name: {compiled, captured_tag, tag, current, slow,
    refreshed, watched}}, introspection of the guards (module docstring)."""
    L = [
        "static PyObject *tp_class_info(PyObject *tp_module, PyObject *tp_unused)",
        "{",
        "    tp_state *tp_st = (tp_state *)PyModule_GetState(tp_module);",
        "    PyObject *tp_out = PyDict_New(), *tp_d;",
        "    PyObject *tp_c;",
        "    (void)tp_unused;",
        "    if (tp_out == NULL) return NULL;",
    ]
    for cd in mg.module.classes:
        k = mg.class_index[cd.name]
        L += [
            f"    tp_c = tp_st->classes[{k}];",
            "    tp_d = Py_BuildValue(\"{s:O,s:I,s:I,s:O,s:n,s:n,s:O,s:n,s:O}\",",
            f"        \"compiled\", tp_st->cls_ok[{k}] ? Py_True : Py_False,",
            f"        \"captured_tag\", tp_class_rt_tag(&tp_st->cls_rt[{k}]),",
            "        \"tag\", tp_class_tag(tp_c),",
            f"        \"current\", (tp_c != NULL && tp_class_tag(tp_c) == tp_class_rt_tag(&tp_st->cls_rt[{k}])) ? Py_True : Py_False,",
            f"        \"slow\", tp_class_rt_slow(&tp_st->cls_rt[{k}]), \"refreshed\", "
            f"tp_class_rt_refreshed(&tp_st->cls_rt[{k}]),",
            "        \"watched\", tp_st->watch_id1 > 0 ? Py_True : Py_False,",
            f"        \"methods\", (Py_ssize_t){len(mg.methods_of[cd.name])},",
            f"        \"methods_current\", (tp_c != NULL && tp_class_tag(tp_c) == tp_atomic_load_u32(&tp_st->cls_rt[{k}].mtag)) ? Py_True : Py_False);",
            f"    if (tp_d == NULL || PyDict_SetItemString(tp_out, {c_string(cd.name)}, tp_d) < 0) {{",
            "        Py_XDECREF(tp_d); Py_DECREF(tp_out); return NULL; }",
            "    Py_DECREF(tp_d);",
        ]
    L += [
        "    return tp_out;",
        "}",
        "",
        "static PyMethodDef tp_class_info_def = {\"__typedpython_class_info__\", tp_class_info, METH_NOARGS, NULL};",
        "",
    ]
    return "\n".join(L)


def _exec_function(mg: _ModGen) -> str:
    L = [
        "/* Exec slot: run the original source in this module's dict, then swap in the C functions. */",
        "static int tp_exec(PyObject *tp_module)",
        "{",
        "    tp_state *tp_st = (tp_state *)PyModule_GetState(tp_module);",
        "    PyObject *tp_dict = PyModule_GetDict(tp_module); /* borrowed: owned by the module */",
        "    PyObject *tp_code = NULL, *tp_res = NULL, *tp_table = NULL, *tp_zero = NULL;",
        "    PyObject *tp_modname = NULL, *tp_f = NULL, *tp_cf = NULL, *tp_c = NULL;",
        "    int tp_rc = -1, tp_k, tp_k2;",
        "    size_t i;",
        "    for (i = 0; tp_name_strings[i] != NULL; i++) {",
        "        tp_st->names[i] = PyUnicode_InternFromString(tp_name_strings[i]);",
        "        if (tp_st->names[i] == NULL) goto tp_done;",
        "    }",
    ]
    for k, kw in enumerate(mg.kwtuples):
        items = ", ".join(f"tp_st->names[{mg.name_index(x)}]" for x in kw)
        L.append(f"    tp_st->kwnames[{k}] = PyTuple_Pack({len(kw)}, {items});")
        L.append(f"    if (tp_st->kwnames[{k}] == NULL) goto tp_done;")
    for k, v in enumerate(mg.int_consts):
        L.append(f"    tp_st->ints[{k}] = PyLong_FromLongLong({_i64_lit(v)});")
        L.append(f"    if (tp_st->ints[{k}] == NULL) goto tp_done;")
    L += [
        "    tp_k = PyDict_ContainsString(tp_dict, \"__builtins__\");",
        "    if (tp_k < 0) goto tp_done;",
        "    if (tp_k == 0) {",
        "        PyObject *tp_b = PyImport_ImportModule(\"builtins\");",
        "        if (tp_b == NULL) goto tp_done;",
        "        tp_k = PyDict_SetItemString(tp_dict, \"__builtins__\", PyModule_GetDict(tp_b));",
        "        tp_release(&tp_b);",
        "        if (tp_k < 0) goto tp_done;",
        "    }",
        "    {   /* the builtins dict the module's functions run with (cached builtin reads, SPEC N-13) */",
        "        PyObject *tp_b = NULL;",
        "        tp_k = PyDict_GetItemStringRef(tp_dict, \"__builtins__\", &tp_b);",
        "        if (tp_k < 0) goto tp_done;",
        "        if (tp_k > 0 && PyModule_Check(tp_b)) {",
        "            PyObject *tp_bd = Py_NewRef(PyModule_GetDict(tp_b));",
        "            tp_release(&tp_b);",
        "            tp_b = tp_bd;",
        "        }",
        "        if (tp_k > 0 && tp_b != NULL && PyDict_Check(tp_b)) tp_st->builtins = tp_b; else tp_release(&tp_b);",
        "    }",
        "    tp_code = Py_CompileString(\"lambda: None\", \"<typedpython eval breaker>\", Py_eval_input);",
        "    if (tp_code == NULL) goto tp_done;",
        "    tp_st->breaker = PyEval_EvalCode(tp_code, tp_dict, tp_dict);",
        "    tp_release(&tp_code);",
        "    if (tp_st->breaker == NULL) goto tp_done;",
        "    tp_code = Py_CompileString(tp_source, tp_source_path, Py_file_input);",
        "    if (tp_code == NULL) goto tp_done;",
        "    tp_res = PyEval_EvalCode(tp_code, tp_dict, tp_dict);",
        "    if (tp_res == NULL) goto tp_done;",
    ]
    if any(f.imports_math for f in mg.module.functions):
        # #673: the math module the functions' own `import math` is compared with. Imported without the
        # builtins' `__import__` (a replaced one is observable); kept only if it is the C module, not an object
        # put in sys.modules in its place (NULL then: every such call runs its continuation)
        L += [
            "    tp_st->math = PyImport_ImportModuleLevel(\"math\", NULL, NULL, NULL, 0);",
            "    if (tp_st->math == NULL) goto tp_done;",
            "    if (!PyModule_Check(tp_st->math) || PyModule_GetDef(tp_st->math) == NULL) tp_release(&tp_st->math);",
        ]
    kinds = {p.buffer for f in mg.module.functions for p in f.params
             if isinstance(p, ir.ArrayParam) and p.buffer}
    # buffer arrays (#149): the exact types the entry guards compare against, taken after the
    # module source ran (so its own imports are done). Not importable: NULL, and every guard deopts.
    if "array" in kinds:
        L.append('    if (tp_import_attr("array", "array", &tp_st->buf_types[0]) < 0) goto tp_done;')
    if "numpy" in kinds:
        for slot, attr in ((1, "ndarray"), (2, "float64"), (3, "int64"), (4, "bool_")):
            L.append(f'    if (tp_import_attr("numpy", "{attr}", &tp_st->buf_types[{slot}]) < 0) goto tp_done;')
    L += [
        "    tp_table = PyDict_New();",
        "    if (tp_table == NULL || PyDict_SetItemString(tp_dict, \"__typedpython_interpreted__\", tp_table) < 0) goto tp_done;",
    ]
    for cd in mg.module.classes:
        j = mg.class_index[cd.name]
        L += [
            f"    tp_k = PyDict_GetItemStringRef(tp_dict, {c_string(cd.name)}, &tp_c);",
            "    if (tp_k < 0) goto tp_done;",
            "    if (tp_k == 1) {",
            f"        tp_k = tp_class_capture(tp_c, tp_fields_{j}, {len(cd.fields)}, "
            f"&tp_st->slots[{mg.slot_base[cd.name]}], &tp_st->descrs[{mg.slot_base[cd.name]}], "
            f"&tp_st->cls_rt[{j}]);",
            "        if (tp_k < 0) goto tp_done;",
            f"        if (tp_k == 1) {{ tp_st->classes[{j}] = tp_c; tp_c = NULL; tp_st->cls_ok[{j}] = 1; }}",
            "    }",
            "    tp_release(&tp_c);",
        ]
    if mg.n_methods:
        L += [
            "    tp_st->mtype = PyType_FromModuleAndSpec(tp_module, &tp_method_spec, NULL);",
            "    if (tp_st->mtype == NULL) goto tp_done;",
        ]
    for cd in mg.module.classes:
        ms = mg.methods_of[cd.name]
        if not ms:
            continue
        j = mg.class_index[cd.name]
        L += [f"    if (tp_st->cls_ok[{j}]) do {{"]
        for i, f in enumerate(ms):
            L += [
                f"        tp_k = tp_method_install(tp_st->mtype, tp_module, tp_st->classes[{j}], "
                f"{c_string(f.name[len(cd.name) + 1:])}, tp_st->names[{mg.name_index(f.name)}], "
                f"{_ident('tp_wrap', f.name)}, tp_table, &tp_st->mdescrs[{mg.method_base[cd.name] + i}]);",
                "        if (tp_k < 0) goto tp_done;",
                f"        if (tp_k > 0) {{ tp_st->cls_ok[{j}] = 0; break; }}",
            ]
        L += [
            f"        if (!tp_class_retag((PyTypeObject *)tp_st->classes[{j}], &tp_st->cls_rt[{j}])) "
            f"tp_st->cls_ok[{j}] = 0;",
            "    } while (0);",
        ]
    if mg.needs_watch():
        # after the source ran: from here a rebinding of a class name or of a cached global moves
        # tp_globals_epoch; the builtins dict is watched by the same watcher (cached builtin reads)
        L += [
            "    tp_globals_watch(tp_dict, tp_watch_cb, &tp_st->watch_id1);",
            "    if (tp_globals_watch_builtins(tp_st->builtins, tp_st->watch_id1) < 0) {",
            "        /* cannot watch the builtins: a patched builtin would go unseen, so cache nothing */",
            "        tp_globals_unwatch(tp_dict, &tp_st->watch_id1);",
            "    }",
        ]
    if mg.module.classes:
        L += [
            "    tp_cf = PyCFunction_NewEx(&tp_class_info_def, tp_module, NULL);",
            "    if (tp_cf == NULL || PyDict_SetItemString(tp_dict, \"__typedpython_class_info__\", tp_cf) < 0) goto tp_done;",
            "    tp_release(&tp_cf);",
        ]
    if mg.rvariants:
        L += [
            "    tp_cf = PyCFunction_NewEx(&tp_region_stats_def, tp_module, NULL);",
            "    if (tp_cf == NULL || PyDict_SetItemString(tp_dict, \"__typedpython_region_stats__\", tp_cf) < 0) goto tp_done;",
            "    tp_release(&tp_cf);",
            "    tp_cf = PyCFunction_NewEx(&tp_region_chunks_def, tp_module, NULL);",
            "    if (tp_cf == NULL || PyDict_SetItemString(tp_dict, \"__typedpython_region_chunks__\", tp_cf) < 0) goto tp_done;",
            "    tp_release(&tp_cf);",
            "    tp_cf = PyCFunction_NewEx(&tp_region_fail_def, tp_module, NULL);",
            "    if (tp_cf == NULL || PyDict_SetItemString(tp_dict, \"__typedpython_region_fail_after__\", tp_cf) < 0) goto tp_done;",
            "    tp_release(&tp_cf);",
            "    tp_cf = PyCFunction_NewEx(&tp_region_bytes_def, tp_module, NULL);",
            "    if (tp_cf == NULL || PyDict_SetItemString(tp_dict, \"__typedpython_region_bytes__\", tp_cf) < 0) goto tp_done;",
            "    tp_release(&tp_cf);",
            "    tp_cf = PyCFunction_NewEx(&tp_region_extent_def, tp_module, NULL);",
            "    if (tp_cf == NULL || PyDict_SetItemString(tp_dict, \"__typedpython_region_extent__\", tp_cf) < 0) goto tp_done;",
            "    tp_release(&tp_cf);",
        ]
    if mg.has_par:
        L += [
            "    tp_cf = PyCFunction_NewEx(&tp_par_stats_def, tp_module, NULL);",
            "    if (tp_cf == NULL || PyDict_SetItemString(tp_dict, \"__typedpython_parallel__\", tp_cf) < 0) goto tp_done;",
            "    tp_release(&tp_cf);",
        ]
    L += [
        "    tp_zero = PyLong_FromLong(0);",
        "    if (tp_zero == NULL || PyDict_SetItemString(tp_dict, \"__typedpython_deopts__\", tp_zero) < 0) goto tp_done;",
        "    tp_modname = PyModule_GetNameObject(tp_module);",
        "    if (tp_modname == NULL) goto tp_done;",
    ]
    for j, f in enumerate(mg.plain):
        k = mg.name_index(f.name)
        L += [
            f"    tp_k = PyDict_GetItemRef(tp_dict, tp_st->names[{k}], &tp_f);",
            f"    if (tp_k == 0) PyErr_Format(PyExc_ImportError, \"typedpython: the module source does not define %R\", tp_st->names[{k}]);",
            "    if (tp_k <= 0) goto tp_done;",
            f"    if (PyDict_SetItem(tp_table, tp_st->names[{k}], tp_f) < 0) goto tp_done;",
            *([f"    tp_cf = PyCFunction_NewEx(&tp_methods[{j}], tp_module, tp_modname);",
               f"    if (tp_cf == NULL || PyDict_SetItem(tp_dict, tp_st->names[{k}], tp_cf) < 0) goto tp_done;"]
              if f.exported else []),               # (else the name stays the Python function, cost.py)
            "    tp_release(&tp_f); tp_release(&tp_cf);",
        ]
    L += [
        "#ifdef TP_TRACE_FAST",
        f"    tp_cf = PyCFunction_NewEx(&tp_methods[{len(mg.plain)}], tp_module, tp_modname);",
        "    if (tp_cf == NULL || PyDict_SetItemString(tp_dict, \"__tp_trace_fast_hits__\", tp_cf) < 0) goto tp_done;",
        "    tp_release(&tp_cf);",
        "#endif",
        "#ifdef TP_TRACE_DEPTH",
        "    tp_cf = PyCFunction_NewEx(&tp_trace_frame_reads_def, tp_module, NULL);",
        "    if (tp_cf == NULL || PyDict_SetItemString(tp_dict, \"__tp_trace_frame_reads__\", tp_cf) < 0) goto tp_done;",
        "    tp_release(&tp_cf);",
        "#endif",
        # SPEC N-14: strong references to the originals' code objects, read by tp_traced at every entry
        f"    for (tp_k = 0; tp_k < {len(mg.names)}; tp_k++) {{",
        "        tp_k2 = PyDict_GetItemRef(tp_table, tp_st->names[tp_k], &tp_f);",
        "        if (tp_k2 < 0) goto tp_done;",
        "        if (tp_k2 > 0 && PyFunction_Check(tp_f)) tp_st->orig_code[tp_k] = Py_NewRef(PyFunction_GetCode(tp_f));",
        "        tp_release(&tp_f);",
        "    }",
        "    tp_rc = 0;",
        "tp_done:",
        "    tp_release(&tp_code); tp_release(&tp_res); tp_release(&tp_table); tp_release(&tp_zero);",
        "    tp_release(&tp_modname); tp_release(&tp_f); tp_release(&tp_cf); tp_release(&tp_c);",
        "    return tp_rc;",
        "}",
        "",
    ]
    return "\n".join(L)
