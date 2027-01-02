"""TypedPython IR safety verifier (SPEC N-9, #41; maintainer decision 2026-10-03).

`verify(module)` proves, per function and on the IR alone, the properties listed in the "Safety"
section of `ir.py`. A function it cannot prove is removed from `Module.functions` and moved to
`Module.skipped` with the reason, so it stays interpreted; every reason is also returned as a
`Diagnostic`. A proved function comes back with each `Index`/`StoreIndex` whose bounds were proved
marked `proven=True`; every other access has `proven=False` (an input `proven` is never trusted).

The verifier reads nothing but `ir`, it is independent of the front end, and it trusts no flag
the front end set (`pure`, `may_deopt`, `ArrayParam.stored`, node `type`s): each is recomputed from
the body and compared.

Rules (the `rule` of a Diagnostic):

  verify/definite-assignment  a local may be read before it is assigned on some path
  verify/missing-return       a function returning a value can reach the end of its body
  verify/type                 an operand, result, declaration, constant, or call signature is wrong
  verify/ownership            an OBJ is produced by a node that does not create a new reference, or
                              crosses into a scalar slot without Unbox (or a scalar into an OBJ
                              slot without Box)
  verify/deopt-impure         a node that can deopt appears in an impure function
  verify/flag-may-deopt       `may_deopt` differs from what the body computes
  verify/flag-pure            `pure` is set but the body has an effect
  verify/array-use            an array parameter is used other than by Index/StoreIndex/Len (or as a
                              CopyArray source), or those nodes name something that is not an array
  verify/array-stored         `ArrayParam.stored` differs from the body
  verify/array-escape         a local array is used other than by Index/StoreIndex/Len and as a
                              CopyArray source (returned, passed, boxed, stored in a tuple, aliased,
                              compared...), or NewArray/CopyArray stand anywhere but as the value of
                              an Assign to a local array
  verify/unknown-node         a node (or enum field) that `ir` does not define
  verify/call-unresolved      a Call names a function that is not compiled in this module
  verify/call-unverified      a Call names a function that the verifier rejected
  verify/condition-only       a CompareObj outside a condition (If/While cond, or an And/Or
                              operand that is itself in a condition): its rich-comparison result
                              need not be a bool, so only its truth value may be used
  verify/structure            break/continue outside a loop, the ForRange var assigned in its body,
                              a zero or non-constant step, duplicate names, bad declarations, an
                              entry global that collides with a parameter/local/other entry global or
                              is assigned in the body, or more than two array parameters in a
                              function that is not pure (the lists are locked from copy-in to
                              write-back: one- and two-object critical sections only, #159)
  verify/proven-overflow      `proven` is set on an op the verifier cannot prove stays inside i64 (or
                              on a node `proven` does not apply to, or it is not a bool)
  verify/redo                 `Call.redo` where it is not legal (see below)
  verify/entry-global-open    a function with entry_globals is not closed
  verify/array-open           a function with an ArrayParam runs user code (#203)
  verify/array-wait           a function that holds one or two lists in a critical section has, in
                              its call tree, a node that can wait for another object's critical
                              section inside that window (#390): an OBJ Global, IsExact, CheckMethod,
                              or a Call of a function with an entry global the caller does not
                              hold itself (read at the call); or it has an effect and a Call without
                              a statement exit (#390 item 5, `_stmt_exit_problem`)
  verify/array-direct         a function with three or more list parameters (#255,
                              `ir.direct_lists`: read element by element) has an entry global, a
                              buffer parameter, a CopyArray of a list parameter or a parallel loop;
                              or, with an effect (`ir.direct_writer`, (d2)), a node that can leave
                              (element read, Unbox, Call) without a statement exit or after the first
                              effect of its source statement (`_stmt_exit_problem`), a Call of a
                              callee that is not pure, or a callee with an entry global in its call
                              tree (`_writer_callee_problem`)
  verify/entry-global-order   a function with entry globals that holds list copies or is not pure reads,
                              anywhere in its call tree, other state another thread can change after
                              entry (a Global, IsExact, New, CheckMethod, FieldGet, or a callee's entry
                              global it does not hold itself, #414)
  verify/buffer               a malformed `ArrayParam.buffer` (None, "array", "numpy", "memoryview"), or a
                              CopyArray of a buffer array (#149)
  verify/par-loop             a `ForRange.par` (SPEC N-15, #277) that the verifier does not recompute to
                              the same value: the function is not marked `parallel`, or the loop is
                              not eligible (see "Parallel loops" below)
  verify/class                a class named by FieldGet/FieldSet/New/IsExact/CheckExact/Param.cls is not
                              a (valid) ClassDecl of the module, a field is not one of its fields, a
                              New names a class without trivial_init or has the wrong arity, or a
                              ClassDecl itself is malformed (bad name/fields, duplicates)
  verify/field-unproved       a FieldGet/FieldSet whose object is not proved to be exactly the class
  verify/region-escape        `Function.regions` (or `Module.region_variants`) names a producer the
                              analysis of SPEC N-12b does not find confined to one statement of a pure
                              host (see "Regions" below `_REGION_OK`)

Fixed-layout classes (SPEC N-11). The verifier never trusts the front end for them either:

  * Every class named anywhere must be a valid `ClassDecl` of `Module.classes`; every field named
    must be one of that class's `fields`; `New` needs `trivial_init` and exactly len(fields) OBJ
    arguments; `Param.cls` only on an OBJ parameter (`optional` only together with `cls`).
  * Exact-type proof for FieldGet/FieldSet (`verify/field-unproved` otherwise). The object must be
    one of exactly these forms, for the same class C as the access:
      (a) a `Local` that is a parameter with cls=C and optional=False, until the local is assigned;
      (b) a `CheckExact(x, C)` node used directly as the object;
      (c) a `New(C, ...)` node used directly as the object;
      (d) a `Local` proved exact-C by control flow, with no assignment of it in between: inside the
          `then` of `If(IsExact(Local, C), ...)`, or its `orelse` when the condition is false
          (`Not(IsExact)`), and inside the right operand of an `And` whose left operand is
          such a test (an `Or`'s right operand: when the left is false); or
          `Is(Local x, Const(None, OBJ), negate=True)` (true, or `negate=False` false) when x is
          an `optional` parameter of class C that the function never assigns anywhere; or
          after `if <not exact>: return/break/continue` (the facts of the branches that fall
          through are intersected); or a local assigned from (b), (c) or another proved local
          (`x = New(C, ..)`, `x = CheckExact(y, C)`, `x = y`) from there until it is assigned again;
      (e) a `Local` that is not a parameter, entry global or loop var, and whose every Assign in the
          function is a `New(C, ...)` of that same class: whatever is read from it (definite
          assignment is proved separately) is a C created by New. Flow-insensitive, so one other kind
          of assignment anywhere in the function ends the form.
    Facts are killed by any assignment of the local (and, in a loop, by an assignment anywhere in
    the loop body for the whole loop, the loop var included). Nothing else is accepted: not
    isinstance, not a fact about another local, not a fact through a call, GetAttr or FieldGet.
  * A `Call` of a compiled callee whose parameter has cls=C (the callee's entry guard) with an
    argument not proved exact-C by the forms above can fail that guard in the middle of the caller:
    it counts toward `may_deopt` (so it is legal only in a pure function) unless it is a legal redo.
  * Purity/deopt: CheckExact can deopt (like every Unbox): only in a pure function, and it counts
    toward `may_deopt` even when redundant. FieldSet is an effect (and makes the function not
    *closed*: replacing a slot may drop the last reference to the old value, whose `__del__` is user
    code). FieldGet, Is, IsExact, New are not effects.
  * Typing: Is/IsExact give BOOL over OBJ operands; FieldGet/New/CheckExact give OBJ; `Const(None,
    OBJ)` is the only OBJ constant (anything else `verify/type`) and counts as a reference creator
    (a new reference to the None singleton) wherever an OBJ may flow: an operand of Is, a returned
    value, an argument.
  * Ownership: New, FieldGet and CheckExact are reference creators. CheckExact is read as the IR says,
    "`obj` itself ... after checking": the result is a new reference to the operand (the back end
    increfs it); the operand's own reference is untouched.

Methods (SPEC N-11, #155). A `Function` with an `owner` must name a valid ClassDecl, be called
`<owner>.<identifier>` (not a slot name) and take `self` as its first parameter, `Param(OBJ, cls=owner,
optional=False)` (`verify/class` otherwise). `CheckMethod(obj, C, m)` is CheckExact plus a callee edge to
`C.m`: it deopts (pure functions only, counts toward `may_deopt`), names a compiled method of C
(`verify/call-unresolved` otherwise; a rejected or removed method rejects the caller) and is an exact-C
proof like CheckExact.

Objects, str and dict code (#150). GetItem, Contains, Format, StoreItem and ForObj run user code
(`__getitem__`, `__hash__`, `__eq__`, `__format__`, `__iter__`, `__next__`, `__setitem__`): each is an
effect and makes the function not closed (so it can hold no array, no buffer and no entry global),
like CallObject. NewList, NewDict and BuildString run none. They are OBJ producers (new references)
with the OBJ operand slots below; an OBJ Const is None or a plain str (UTF-8, no NUL); a ForObj's
targets are distinct declared OBJ locals, assigned by the loop (so definitely assigned inside the
body, and not after it unless assigned before: a loop of zero iterations binds nothing), killing
any exact-type fact about them; `unpack` false means exactly one target; `BinOp.inplace` only on an
OBJ operation; `Format.conversion` is -1, 97, 114 or 115 and `spec` None or a plain str.

Proven i64 operations. The verifier never trusts `BinOp.proven` / `UnaryOp.proven`: for every I64
expression it computes an interval [lo, hi] (exact Python ints) and accepts `proven=True` only on an
I64 ADD/SUB/MUL (BinOp) or NEG (UnaryOp) whose exact result interval lies inside [-2**63, 2**63-1],
or on an I64 FLOORDIV/MOD whose divisor is a Const power of two >= 1 and whose dividend interval lies
inside [0, 2**63-1] (the back end then emits a shift / mask, #148);
anything else (a different op, a non-I64 node, a result that may leave i64, a dividend that may be
negative, another divisor, a non-bool flag) is rejected, and so is the whole function. A proven op is not a deopting node (an impure function may
contain it; a pure one does not count it toward `may_deopt`); every unproven I64 ADD/SUB/MUL/NEG
still deopts. The interval rules, exactly:

  Const v                      [v, v]
  Local, a ForRange var inside its own loop body:
      step > 0                 [lo(start), max(lo(start), hi(stop) - 1)]
      step < 0                 [min(hi(start), lo(stop) + 1), hi(start)]
                               (the bounds are the intervals of the start/stop expressions, both
                               evaluated before the loop; then intersected with the i64 range)
  Local, any other I64 local   see "Local variables and guards" below
  Len(array)                   [0, 2**62]
  ADD / SUB / MUL              interval arithmetic on the operand intervals (for MUL the min/max of
                               the four endpoint products); a proven op must fit i64 exactly, an
                               unproven one is clamped to i64 (a result outside it deopts, so only
                               in-range values flow on)
  NEG / POS                    [-hi, -lo] / [lo, hi]
  INVERT                       [~hi, ~lo] (~x == -x - 1, always in i64)
  AND                          an operand with lo >= 0: [0, min of the hi of the non-negative operands]
  MOD                          divisor interval > 0: [0, hi(b) - 1]; < 0: [lo(b) + 1, 0]; else
                               [-(d - 1), d - 1] with d = max |b|
  FLOORDIV                     divisor interval that keeps its sign: the min/max of the four
                               corner quotients; else [-m, m] with m = max |a| (all clamped to i64:
                               -2**63 // -1 deopts, so it yields no value)
  everything else              the full i64 range: I64 params and entry globals, a loop var after
                               its loop, Index elements, Unbox, Call results, TRUEDIV

Local variables and guards (#148). Two flow facts narrow what a read of an I64 local can be; both
are computed here, never taken from the front end.

  * Assigned values. A local that is not a parameter, entry global, array or ForRange var of the
    function, and is assigned by Assign statements, has the join of the intervals of every value
    assigned to it (an unproven op counts clamped to i64, as above). The intervals are a fixed point:
    `_prove` walks the body again and again, each walk reading the intervals the previous one found,
    until no interval grows; from the fourth walk a bound that still grows jumps to the i64 limit,
    and after 16 walks every such local is full range. The fixed point means each assigned value
    lies inside its local's interval, whichever path ran. An assignment that reads a local with no
    interval yet (the first walks) adds nothing that walk. So `x = 1; x + 1` is proven, and a counter
    that starts at 0 and only grows (`k = 0 ... k = k + 1`) is in [0, 2**63-1], not "any i64".
  * Guards. Inside the then-branch of `If(c)` (the else-branch for `c` false), the body of
    `While(c)`, and after an `If` one branch of which cannot complete (return, break, continue), a
    Local that is a side of an I64 comparison with the other side's interval [lo, hi] is narrowed:
    `x < e` gives x <= hi - 1, `x <= e` x <= hi, `x > e` x >= lo + 1, `x >= e` x >= lo, `x == e`
    [lo, hi]; the Local may be either side; And (true) and Or (false) apply both links, Not flips,
    the negation of a comparison is the opposite comparison, `!=` and anything else give nothing.
    A guard on `x` ends at the next Assign to `x`; entering a loop drops the guards on every local
    the loop body assigns (the back edge brings other values); a While's condition is re-read at
    each iteration, so it narrows the top of every iteration. A read is the assigned-values interval
    narrowed by the guard (and a ForRange var's interval is narrowed by it too).
  So `if n > 0: return n - 1` and `while lo < hi: lo += 1; hi -= 1` need no check, `n <= 0` early
  return then `n - 1` likewise.

Local arrays (NewArray / CopyArray, ir.Function "Local arrays"). A local of an array type holds a
native array the function owns. The verifier proves, never trusting the front end:

  * NewArray/CopyArray are the value of an Assign to a local declared with the same array type, and
    nowhere else (`verify/array-escape` elsewhere, `verify/type` on a type mismatch). NewArray: length
    I64; fill absent iff `iota` (a bool), `iota` only for I64_ARRAY; a fill has the element type.
    CopyArray: the source is a local or parameter array of the same type.
  * No escape: a local array is read only by Index/StoreIndex/Len and as a CopyArray source. Any
    `Local` naming it (a return value, a Call/CallObject/Box/Tuple operand, another assignment...) is
    `verify/array-escape`. It cannot be a loop variable, a parameter, or an entry global.
  * Purity: a StoreIndex into a local array is not an effect (and does not set `stored`, which is
    for ArrayParams); a function whose only stores are into local arrays can be `pure`. A store into
    an array parameter still is. `pure` and `may_deopt` are recomputed as before and compared.
  * Definite assignment: the allocation's operands are read before the array is assigned, and every
    Index/StoreIndex/Len/CopyArray source of a local array needs it assigned on every path.
  * Bounds. (1) The ForRange rule (var over range(c >= 0, Len(a), step > 0)) now also covers a local
    array, but only if the loop body never assigns that array (a reassignment may change its
    length; the stop is evaluated once). (2) A local array assigned by exactly one Assign statement
    in the whole body has a known length interval [lo, hi]: for NewArray the interval of the length
    expression clamped at 0 below (a negative length is an empty array), for CopyArray the interval
    of the source if the source is itself such a local (otherwise [0, 2**62]). Then Len(a) has that
    interval, and an Index/StoreIndex whose index interval lies inside [0, lo - 1] is proven. That
    proves constant indices and bounded index expressions; a negative index is never proven (the
    `proven` flag means 0 <= index < len). An array assigned twice or more has no known length.

Parallel loops (SPEC N-15, #277; step 1). `ForRange.par` is never trusted: `_par_info` recomputes it
for every loop; a declared value (the front end declares none) must equal it, else `verify/par-loop`. A loop
is eligible only if ALL of these hold:
  * the function is marked (`Function.parallel`);
  * the loop is `range(c >= 0, len(A), step > 0)` over an array `A` the body does not reassign (the
    same condition that lets the verifier prove bounds, so every access below is `proven`);
  * the body is a non-empty sequence of `StoreIndex` statements and nothing else (no Assign, no
    nested loop, no If, no Break/Continue/Return, no call);
  * every store is `a[var] = value` with the loop variable itself as index, `proven`, into an F64
    list or local array (not a buffer), so distinct iterations write distinct elements;
  * `value` is built from F64 Const, an F64 scalar Local (nothing in the body assigns it), a ToFloat
    of an I64 Const or Local, `Index(b, var)` proven on an F64 non-buffer array, F64 ADD/SUB/MUL
    (not `np`), and F64 NEG. No division (ZeroDivisionError), no I64 arithmetic (overflow), no
    comparison, no call, no object. So no node can fail, deopt or touch a Python object, and a read
    of `b[var]` where `b` is another array cannot alias a written element (array parameters are
    distinct lists by the entry guard, local arrays are distinct allocations), and a read of the
    stored array itself is the same element the iteration writes.
  * Step 2 (reductions): or the body is a non-empty sequence of `acc = acc op e` (`_par_reduce`): op
    ADD, MUL, AND, OR or XOR, each `acc` a distinct i64 local, definitely assigned before the loop, not an array,
    loop variable or entry global, and read nowhere else in the body (not in any `e`); `e` built from
    i64 Const, i64 Local (the loop variable, or a scalar nothing in the body assigns), `b[var]`
    proven on an i64 non-buffer list or local array, and i64 + - * & | ^ and ~ (step 4; no shifts). Stores and reductions are never
    mixed in one loop. Those nodes can overflow, which is not a failure of the region: the runtime
    discards it and reruns the loop sequentially. Step 4: acc & | ^ e never overflow (identity -1 for &,
    0 for | and ^); only an overflow inside `e` reruns.
  * Step 3 (min/max): a statement of the reduction body may be `if e < acc: acc = e` / `e > acc` (either
    operand order, no else), `acc` an i64 or f64 local, `e` of its type (`_par_minmax`). That is Python's
    `min(acc, e)`; the f64 NaN case reruns sequentially at run time (SPEC N-15).
Anything else compiles sequentially, unchanged. This cannot find other eligible shapes (stencils,
calls, nested tiles, `min()` calls); those are later steps.

Tuple. `Tuple(OBJ, elements)`: a tuple of OBJ expressions (a scalar needs Box), result OBJ, a
reference creator in the ownership rule. Building one is not an effect.

What this cannot prove: relations between variables (`i < n` bounds `i`, not `i + n`, and says
nothing about `j` when `j` is not compared), the range of a counter that is bounded only by how
often a loop runs (`k += 1` in `while c`), values through array elements, calls or Unbox, a loop var
after the loop, a guard on a local the guarded code assigns before the use, or `range` bounds that
are themselves full-range (`range(n)` bounds the var only by i64). A function needing such a proof
keeps its checked, deopting ops (and is then legal only if pure).

Call.redo. Legal only if the caller is impure, the callee is pure and may_deopt, and the callee
returns F64, BOOL, NONE or I64 (`verify/redo` otherwise); a redo Call of an I64-returning callee has
type INT (below). A redo call is not a deopting node in the caller: the callee alone is redone,
unobservably, since it is pure.

Native ints (SPEC N-13, #232). `Type.INT` is a Python int that is a native i64 or, once an operation
left the i64 range, a PyLong. It lives only in locals and temporaries (never a parameter, entry global
or return value). It is produced only by `ToInt` (of an I64), by BinOp/UnaryOp over INT operands, by
an INT local, and by a redo Call of an I64-returning callee (an INT argument may stand for an I64
parameter of a redo callee: a promoted value does not fit, which is the callee's deopt, redone).
BinOp on INT: both operands INT, ADD/SUB/MUL/FLOORDIV/MOD/LSHIFT/RSHIFT/AND/OR/XOR, result INT; TRUEDIV of ints is an
OBJ operation on boxed values; `proven` is never legal on it. UnaryOp NEG/POS of INT is INT. Compare of two
INTs is BOOL. An INT crosses into an object slot only through `Box`, and an I64 into an INT slot only
through `ToInt`; an INT never flows into an I64 slot. None of these nodes can deopt (they promote), run
user code or make a function impure, so an impure function may contain them freely, and they do not
affect `may_deopt`, `pure` or closedness. Bitwise operators (SPEC N-16, #289): I64 AND/OR/XOR and
UnaryOp INVERT of I64 / INT are legal and cannot deopt; I64 LSHIFT/RSHIFT are unproven deopting ops
(overflow, a negative count), so a function holding one is not impure-safe unless it is pure; they
are built in pure functions only (an impure function shifts INTs). None exists on F64.

Function.entry_globals. Scalar `Param`s (I64/F64/BOOL), read once at entry as part of the guards;
assigned at entry for definite assignment; the body reads them as `Local(name)` of that type and may
not assign them; their names collide with no parameter, local or other entry global. The function
must be *closed*: no GetAttr, CallObject, Truth, CompareObj, ObjToFloat or OBJ BinOp, and Calls only
to closed functions (a fixpoint over the call graph), else `verify/entry-global-open`. Beyond that
rule (conservative, not in ir.py): a Call of a function that has entry globals can fail the callee's
entry guard in the middle of the caller, which is a deopt there unless the caller is itself guarded
the same way (it lists the same name and type as an entry global, and being closed cannot see it
rebound) or the call is a legal `redo`.

AOT mode (`verify(module, aot=True)`, SPEC N-17, #451; agent proposal, not owner-confirmed). The
standalone build of `typedpython.aot` has no interpreter to redo a call in. These things differ, and
nothing else (with the flag off every rule above is exactly as it was):

  * the `Print` statement is defined (it is an unknown node otherwise): arguments are I64, F64, BOOL
    or OBJ expressions (an OBJ one has no AOT form, the back end names what made it); it is not an effect, so it does not make a function
    impure;
  * `verify/deopt-impure` is not raised. That rule keeps a deopting node out of an impure function
    because the redo in the interpreter would repeat the function's effects. With no interpreter
    there is no redo: an int operation not proved to stay inside 64 bits, or an operation the back
    end cannot compute exactly, is the back end's own business (since #462 an unproved int is a big-integer-capable
    value; under `--strict-int` it is the finding `aot/int-unproven`; `aot/call`, ...);
  * the AOT-only nodes are defined (`ir.py` "AOT-only nodes"): `ReturnTuple`, `Unpack`, `ListDisplay`, `Cond` of a str
    or a bytes (an int, float or bool `Cond` is in both modes, #677; checked under the guard facts of its test, as the
    branches of an `If`), `TupleIndex` (an int index and elements
    of the node's type, tier S2a), `ArgvInt`, `ArgvLen`, and the `FString` argument of a `Print`;
  * a list is a value where `array_value` allows one: the right-hand side of an assignment to a list local
    (a list name or a call that returns a list; the creations go through `allocation`), a `Return` of a
    list-returning function, an argument for a list parameter (a list name of the parameter's type). A
    list local or parameter read anywhere else is still `verify/array-use` / `verify/array-escape`;
  * lists are never copied in, so the rules that exist because of a copy-in are off: reading three or more
    list parameters element by element (`verify/array-direct`), more than two array parameters, a list
    holding user code open (`verify/array-open`), a lock wait inside a copy-in (`verify/array-wait`) and the
    statement exits (an AOT build has no interpreter to leave for);
  * a name assigned by an `Unpack` is not an interval-tracked local: its value is whatever the callee
    returned.

The sound re-proof of the AOT mode (`sound_proofs`, #462; agent proposal, not owner-confirmed). `verify(m,
aot=True)` keeps the interval rules above, which read every I64 value as one inside 64 bits (an operation that
leaves them "would have deopted"). In an AOT build an int that is not proved is a big-integer-capable value
(`aot/rep.py`), so those intervals are not true of it, and a proof read from them is not a proof. `sound_proofs`
walks the verified IR again with the same checker and intervals that hold of unbounded integers, given which names
and returns `aot/rep.py` holds as int64 (its oracle); it is called by `aot/rep.py` only, never by `verify()`, so
nothing above changes. Its interval rules differ from the table above in these, and only these:

  * an interval may be unbounded on either side (`-inf` / `inf`; an endpoint beyond 2**128 is read as unbounded);
  * the base of a local that is not interval-tracked (a parameter, an `Unpack` target, a loop variable after its
    loop) and of a `Call` is the i64 range only when the oracle holds the name / the callee's return as int64,
    else unbounded; `ArgvInt` is unbounded; an `Index` element is the i64 range when the oracle holds the
    list's group as RAW (every value stored into such a list is an int64), else unbounded (#465); `ArgvLen` and
    `Len` are as above;
  * every read of a local the oracle holds as int64 is also narrowed to the i64 range;
  * ADD / SUB / MUL / NEG are exact and never clamped (no operation deopts; one that leaves 64 bits is a
    big-integer operation and its value is the exact one); FLOORDIV / MOD are clamped to the i64 range only when
    both operand intervals lie inside it and `-2**63 // -1` cannot occur, FLOORDIV with an unbounded operand is
    unbounded; AND of a non-negative operand is [0, its hi]; OR / XOR of two i64 operands is the i64 range,
    RSHIFT of an i64 operand too, anything else unbounded;
  * a ForRange var lies between its bounds, not clamped;
  * a guard `x < e` gives x no lower bound (not the i64 minimum), and so on for each comparison;
  * the fixed point widens a growing bound first to the i64 limit and then, if it still grows, to unbounded; a
    local the walks never gave an interval, and every local when the walks do not settle, is unbounded.

It records, for each node of the verified IR (by identity), whether a `proven` ADD / SUB / MUL / NEG (or
FLOORDIV / MOD) is re-proved under these intervals and whether an Index / StoreIndex is proved in bounds. What
this cannot find: a fact the ordinary rules cannot prove either (it proves less, never more), except in a whole
program:

Parameter intervals (`sound_proofs(closed=True)`, #443, design typedpython-aot.md 5.1; agent proposal, not
owner-confirmed). For an executable the module is the whole program, so a module-level function is entered only
through the `Call` nodes of the module. The base of an int parameter the body never rebinds is then the join of the
intervals of the arguments at every `Call` of the function (met with the i64 range when the oracle holds it as
int64), and the re-proof also tries the ADD / SUB / MUL / NEG the front end left unmarked, since the front end
proves one function at a time and could not know that interval. `aot/rep.py` (`promoted`) reads those verdicts.
A method, the entry and a function with a `Call` the walk did not read keep the rule above; so does everything in
a library build, whose exports are entered from outside. `sound_proofs` says why any number of passes is sound.

Every other rule is on in AOT mode, among them types, definite assignment, ownership, structure,
`proven` re-proof (the interval proof is what makes an int operation acceptable to the AOT back end),
`verify/flag-pure` and `verify/flag-may-deopt` (the flags are still recomputed and compared).
"""
from __future__ import annotations

import dataclasses
from dataclasses import dataclass

from . import aotexc, ir, loopelse, resume
from .extern import RAISES
from .ir import (
    And, ArrayParam, Assign, BinOp, BinOpKind, Box, Break, Call, CallObject, Compare, CompareKind,
    CompareObj, Const, Continue, CopyArray, ExprStmt, ForRange, Function, GetAttr, Global, If, Index, Len,
    Local, MathCall, MathFunc, Module, NewArray, ObjToFloat, Or, Param, Return, StoreIndex, ToFloat,
    ToInt, Truth, Tuple, Type, Unbox, UnaryOp, UnaryOpKind, While,
)
from .ir import (
    ArgvInt, ArgvLen, BoolToInt, Cond, ExternCall, FloatToInt, FormatField, FString, ListDisplay, Print,
    ReturnTuple, StrToInt, SysExit, TimeCall, TimeFunc, TimeSleep, Unpack, Raise,
)
from .ir import ExcBind, ExcObj, Handler, Reraise, Try   # tier S3b, S3d
from .ir import (
    ArgvStr, ForStr, StrChr, StrCompare, StrConcat, StrContains, StrIndex, StrLen, StrOf, StrOrd, StrParseInt, StrParseFloat, ListRow, ListListDisplay, ListListSlice,
    StdinRead, StrRepeat, StrSlice, StrWrite, StrMethod, StrListDisplay, StrListLen, StrListIndex, StrNarrow,
)
from .ir import BytesContainsInt, BytesDecode, BytesDisplay, BytesFromList, BytesIndex, BytesNew, StrEncode
from .ir import RangeIndex
from .ir import ListItem, ListSize, StrQuery, StrQueryKind, StrSplit, CheckExact, CheckMethod, ClassDecl, FieldGet, FieldSet, Is, IsExact, New
from .ir import BuildString, Contains, ForObj, Format, GetItem, NewDict, NewList, ObjListAppend, StoreItem
from .ir import ParInfo
from .ir import ListAppend, ListClear, ListExtend, ListInsert, ListPop, ListRemove, ListReverse, ListSearch, ListStr
from .ir import ListSort, ListSortKeyed, TupleLock
from .ir import ListCompare, ListConcat, ListRepeat, ListSlice, ListDelete, ListSetSlice
from .ir import ForObjList, ObjListDisplay, ObjListIndex, ObjListLen, ObjListStore, StrListStore, TupleIndex
from .ir import (
    DictClear, DictCompare, DictContains, DictCopy, DictDelete, DictDisplay, DictGet, DictLen, DictPop, DictSetDefault,
    DictPopItem, DictStore, DictStr, DictUpdate, ForDict, DictListDisplay, DictListIndex, DictListLen, DictListStore,
    ForDictList, KeyTuple, SetAdd, SetCompare, SetDisplay, SetOp, SetRemove, DictHasValue, DictHasItem, DictViewStr,
    DictView, SetFromList, DictKeys, DictItems,
)

DA = "verify/definite-assignment"
MISSING_RETURN = "verify/missing-return"
TYPE = "verify/type"
OWNERSHIP = "verify/ownership"
DEOPT = "verify/deopt-impure"
FLAG_DEOPT = "verify/flag-may-deopt"
FLAG_PURE = "verify/flag-pure"
ARRAY_USE = "verify/array-use"
ARRAY_STORED = "verify/array-stored"
ESCAPE = "verify/array-escape"
UNKNOWN = "verify/unknown-node"
UNRESOLVED = "verify/call-unresolved"
UNVERIFIED = "verify/call-unverified"
STRUCTURE = "verify/structure"
CONDITION_ONLY = "verify/condition-only"
PROVEN = "verify/proven-overflow"
VIRTUAL = "verify/virtual-escape"
REGION_ESCAPE = "verify/region-escape"
REDO = "verify/redo"
ENTRY_OPEN = "verify/entry-global-open"
ARRAY_OPEN = "verify/array-open"
ARRAY_WAIT = "verify/array-wait"
ARRAY_DIRECT = "verify/array-direct"
ENTRY_ORDER = "verify/entry-global-order"
BUFFER = "verify/buffer"
CLASS = "verify/class"
FIELD = "verify/field-unproved"
PAR_LOOP = "verify/par-loop"


# SPEC N-15 steps 2 and 4: the reduction operators, and the i64 operators allowed in an element expression
# (no shifts: their deopt is not a worker failure).
_PAR_RED_OPS = (BinOpKind.ADD, BinOpKind.MUL, BinOpKind.AND, BinOpKind.OR, BinOpKind.XOR)
_PAR_I64_OPS = (BinOpKind.ADD, BinOpKind.SUB, BinOpKind.MUL, BinOpKind.AND, BinOpKind.OR, BinOpKind.XOR)


@dataclass(frozen=True)
class Diagnostic:
    function: str
    rule: str
    message: str
    source_line: int


# Exact classes, not isinstance: a subclass of an ir node is not an ir node (its meaning is not
# the one the back end implements).
_EXPRS = frozenset({Const, Local, BinOp, UnaryOp, Compare, And, Or, ToFloat, ToInt, Box, Unbox, MathCall,
                    Call, Global, GetAttr, CallObject, Truth, CompareObj, ObjToFloat, Len, Index,
                    NewArray, CopyArray, Tuple, Is, IsExact, CheckExact, CheckMethod, FieldGet, New,
                    GetItem, Contains, NewList, NewDict, Format, BuildString,
                    StrSplit, ListSize, ListItem, StrQuery,     # (#670: len(s), len(s.split()), s.startswith("..") of a str parameter)
                    Cond})     # (#677: a conditional expression of two int, float or bool branches)
_STMTS = frozenset({Assign, StoreIndex, ExprStmt, If, While, ForRange, Return, Break, Continue,
                    FieldSet, StoreItem, ForObj, ObjListAppend})
# The builtin exceptions an `ir.Raise` names (each a `TPA_` kind of the runtime)
RAISE_KINDS = frozenset(aotexc.RAISABLE)
# ... and those the extension back end raises with a fixed message (cgen.py `st_Raise`, #663)
_EXT_RAISE_KINDS = frozenset({"ValueError"})
# The statements and expressions only the AOT mode (`verify(m, aot=True)`) accepts. (An `FString` and its
# `FormatField`s are checked by `s_Print`, which is the only place one may stand.)
_AOT_STMTS = frozenset({Print, ReturnTuple, Unpack, TimeSleep, SysExit, Raise, ForStr, Try, ExcBind, Reraise,
                        ListAppend, ListInsert, ListExtend, ListClear, ListReverse, ListSort, ListSortKeyed, ListRemove,
                        ListDelete, ListSetSlice, ObjListStore, StrListStore, ForObjList,     # tier S2a
                        TupleLock,                                                            # tier T1c
                        *ir.DICT_STMTS})                                                      # tier S2b
_AOT_EXPRS = frozenset({ListDisplay, ExternCall, ArgvInt, ArgvLen, FloatToInt, BoolToInt, StrToInt, TimeCall,
                        # tier S1 (PR-S1a): the STR nodes, and an f-string that is a str value
                        StrConcat, StrRepeat, StrCompare, StrContains, StrLen, StrIndex, StrSlice, StrOf, StrOrd,
                        StrChr, ArgvStr, StrParseInt, StrParseFloat, StrWrite, StdinRead, FString, ListRow, ListListDisplay, ListListSlice,
                        # tier S2c: bytes (the str nodes above also take two BYTES operands)
                        BytesIndex, RangeIndex, BytesContainsInt, StrEncode, BytesDecode, BytesNew, BytesFromList, BytesDisplay,
                        # tier S1b
                        StrMethod, StrListDisplay, StrListLen, StrListIndex,
                        StrNarrow, ListPop, ListSearch, ListStr, ListCompare, ListConcat, ListRepeat, ListSlice,
                        ObjListDisplay, ObjListLen, ObjListIndex, TupleIndex,  # tier S2a
                        ExcObj,                                                # tier S3d
                        *ir.DICT_EXPRS})                                       # tier S2b
# Nodes whose OBJ result is a new reference (ir.py "ownership": Box, Global, GetAttr, CallObject,
# OBJ BinOp, Tuple), plus reads of an OBJ local (the local owns its reference; the back end increfs or
# borrows under that rule) and Calls of a compiled function returning OBJ (which returns a new
# reference by the same rule).
_OBJ_PRODUCERS = frozenset({Box, Global, GetAttr, CallObject, BinOp, Local, Call, Tuple, New,
                            FieldGet, CheckExact, CheckMethod, Const,      # an OBJ Const is None or a str (e_Const)
                            GetItem, NewList, NewDict, Format, BuildString, StrSplit, ListItem,
                            ObjListIndex, ListPop, ExcObj,       # (tier S2a: a new reference to an item of a list[C])
                            DictGet, DictPop, DictSetDefault})   # (#443: ... to a value of a dict of instances)
_CONVERSIONS = (-1, 97, 114, 115)          # Format.conversion: none, !a, !r, !s
_VALUE_TYPES = (Type.I64, Type.F64, Type.BOOL, Type.OBJ)        # what a local may hold
_AOT_STR_TYPES = (Type.STR, Type.STR_LIST, Type.STR_OPT, Type.STR_OPT_LIST, Type.BYTES_LIST)    # AOT mode, tier S1/S2a: what a local
#                                                                                   may also hold
_STR_LISTS = (Type.STR_LIST, Type.STR_OPT_LIST, Type.BYTES_LIST)   # (#443 S2: list[bytes]) the two `tpa_str_list` types (list[str] S1b, list[str | None] S2a)
_AOT_VALUE_TYPES = (*_AOT_STR_TYPES, Type.OBJ_LIST, Type.DICT, Type.DICT_LIST, *ir.LIST_LISTS,     # ... and a list[C] (tier S2a), a
                    Type.BYTES)                                                     # dict and a list of dicts (S2b),
#                                                                                     a bytes (S2c)
_LOCAL_TYPES = _VALUE_TYPES + (Type.INT,)       # an INT lives only in a local or a temporary (SPEC N-13)
_RETURN_TYPES = _VALUE_TYPES + (Type.NONE,)
# The nodes that produce an INT (an owned tp_int: native, or a PyLong once promoted).
_INT_PRODUCERS = frozenset({ToInt, BinOp, UnaryOp, Local, Call})
_INT_OPS = frozenset({BinOpKind.ADD, BinOpKind.SUB, BinOpKind.MUL, BinOpKind.FLOORDIV,
                      BinOpKind.MOD, BinOpKind.LSHIFT, BinOpKind.RSHIFT, BinOpKind.AND,
                      BinOpKind.OR, BinOpKind.XOR})
_BITWISE_OPS = frozenset({BinOpKind.AND, BinOpKind.OR, BinOpKind.XOR})   # SPEC N-16
_ELEMENT = {Type.F64_ARRAY: Type.F64, Type.I64_ARRAY: Type.I64, Type.BOOL_ARRAY: Type.BOOL,
            Type.STR_LIST: Type.STR, Type.OBJ_LIST: Type.OBJ,     # (STR_LIST: tier S2a, the items of a list[str] method)
            Type.STR_OPT_LIST: Type.STR_OPT, Type.DICT_LIST: Type.DICT, Type.BYTES_LIST: Type.BYTES, **ir.ROW_TYPE}
_MATH_ARITY = {
    MathFunc.ATAN2: 2, MathFunc.HYPOT: 2, MathFunc.POW: 2, MathFunc.COPYSIGN: 2, MathFunc.FMOD: 2, MathFunc.ROUND_N: 2,
    MathFunc.NAN_PAIR: 2,
}            # every other MathFunc: 1
_MATH_BOOL_FUNCS = frozenset({MathFunc.ISNAN, MathFunc.ISINF, MathFunc.ISFINITE, MathFunc.NAN_PAIR})
_MATH_INT_FUNCS = frozenset({MathFunc.FLOOR, MathFunc.CEIL, MathFunc.TRUNC, MathFunc.ROUND})
_I64_DEOPT_OPS = frozenset({BinOpKind.ADD, BinOpKind.SUB, BinOpKind.MUL, BinOpKind.FLOORDIV,
                            BinOpKind.MOD, BinOpKind.TRUEDIV, BinOpKind.LSHIFT, BinOpKind.RSHIFT,
                            BinOpKind.POW})
_I64_MIN, _I64_MAX = -2 ** 63, 2 ** 63 - 1
_FULL = (_I64_MIN, _I64_MAX)
_LEN_MAX = 2 ** 62
_PROVABLE_OPS = frozenset({BinOpKind.ADD, BinOpKind.SUB, BinOpKind.MUL})
_NP_F64_OPS = frozenset({BinOpKind.ADD, BinOpKind.SUB, BinOpKind.MUL, BinOpKind.TRUEDIV,
                         BinOpKind.FLOORDIV, BinOpKind.MOD})
_POW2_OPS = frozenset({BinOpKind.FLOORDIV, BinOpKind.MOD})   # `proven` means shift / mask
_NEGATE = {CompareKind.EQ: CompareKind.NE, CompareKind.NE: CompareKind.EQ,
           CompareKind.LT: CompareKind.GE, CompareKind.GE: CompareKind.LT,
           CompareKind.LE: CompareKind.GT, CompareKind.GT: CompareKind.LE}
_SWAP = {CompareKind.EQ: CompareKind.EQ, CompareKind.NE: CompareKind.NE,
         CompareKind.LT: CompareKind.GT, CompareKind.GT: CompareKind.LT,
         CompareKind.LE: CompareKind.GE, CompareKind.GE: CompareKind.LE}
_ROUNDS = 16          # rounds of the local-interval fixpoint before every local is full range
_WIDEN_FROM = 3       # from this round on a bound that still grows jumps to the i64 limit
# The sound re-proof of the AOT mode (`sound_proofs`, module docstring): an unbounded endpoint, the interval that
# says nothing, and the magnitude beyond which an endpoint is read as unbounded (keeps the numbers small).
_INF = float("inf")
_WIDE = (-_INF, _INF)
_SOUND_CAP = 2 ** 128

# Definite assignment uses `None` for "unreachable" (bottom: every name counts as assigned).
# (AOT mode, #443, loopelse.py: beside the names it holds pairs `(flag, name)`, "if the bool local `flag` is true, `name` is
# assigned". False assigned to the flag makes every pair hold, True those of the names assigned by then.)
_State = frozenset[str] | None


def _shrinking_list_types(functions, nodes=ir.LIST_SHRINK_NODES) -> frozenset:
    """AOT mode, tier S2a: the list types (F64_ARRAY, I64_ARRAY) some function shrinks (ir.LIST_SHRINK_NODES), or
    with `nodes=ir.LIST_GROW_NODES` grows."""
    out = set()
    for f in functions:
        if type(f) is not Function:
            continue
        types = {p.name: p.type for p in f.params if type(p) is ArrayParam}
        types.update(f.locals if isinstance(f.locals, dict) else {})
        for n in _nodes(f.body):
            if isinstance(n, nodes):
                t = types.get(n.array)
                if t is not None:
                    out.add(t)
    return frozenset(out)


def _broke_flags(node: object, last: bool = False) -> tuple[set[str], set[str]]:
    """The hidden flags of loopelse.py assigned under `node`: (all of them, those with an assignment that something other
    than leaving the loop at once may follow)."""
    every: set[str] = set()
    loose: set[str] = set()
    if isinstance(node, tuple):
        for i, s in enumerate(node):
            if type(s) is Assign and s.target.startswith(loopelse.PREFIX):
                rest = [x for x in node[i + 1:] if type(x) is not TupleLock]
                every.add(s.target)
                if not (rest and type(rest[0]) is Break and type(s.value) is Const and s.value.value is True):
                    loose.add(s.target)
            elif not isinstance(s, (ir.Expr, str, int)):
                a, b = _broke_flags(s)
                every |= a
                loose |= b
    elif dataclasses.is_dataclass(node) and not isinstance(node, ir.Expr):
        for fl in dataclasses.fields(node):
            v = getattr(node, fl.name)
            if isinstance(v, tuple) and v and not isinstance(v[0], (ir.Expr, str, int)):
                a, b = _broke_flags(v)
                every |= a
                loose |= b
    return every, loose


_resized: tuple[tuple, tuple[frozenset, frozenset]] = ((), (frozenset(), frozenset()))


def _resized_list_types(signatures) -> tuple[frozenset, frozenset]:
    """What the functions shrink and what they grow. The answer is one for the module, and the proof of each function in
    every pass asks for it, so the last one is kept: for the same Function objects (held here, so an id is not reused)."""
    global _resized
    functions = tuple(signatures.values())
    known, answer = _resized
    if len(known) != len(functions) or any(a is not b for a, b in zip(known, functions)):
        answer = _shrinking_list_types(functions), _shrinking_list_types(functions, ir.LIST_GROW_NODES)
        _resized = functions, answer
    return answer


def _meet(a: _State, b: _State) -> _State:
    if a is None:
        return b
    if b is None:
        return a
    return a & b


class _Loop:
    def __init__(self, var: str | None, bounds_array: str | None):
        self.var = var                      # ForRange var (None for While)
        self.bounds_array = bounds_array    # array whose indices by `var` are in bounds
        self.interval = _FULL               # the values `var` takes inside the body
        self.bottom = False                 # fixpoint round: start/stop not known yet
        self.breaks: list[_State] = []


class _Checker:
    """Checks one function against the module's signatures. Collects diagnostics; rebuilds the
    body with proven bounds."""

    def __init__(self, function: Function, signatures: dict[str, Function],
                 classes: dict[str, ClassDecl] | None = None,
                 var_ivs: dict[str, tuple[int, int]] | None = None, fixing: bool = False,
                 aot: bool = False, sound=None):
        self.fn = function
        self.aot = aot      # AOT mode (module docstring "AOT mode"); False: every rule as it always was
        # The sound re-proof (`sound_proofs`; only with aot): the oracle of which names and returns are int64, and
        # what it found (id of a node of the input IR -> re-proved). None: every interval rule as it always was.
        self.sound = sound
        self.sound_ok: dict[int, bool] = {}
        # the re-proof of a whole program (`sound_proofs(closed=True)`): it also tries the + - * and unary minus
        # the front end did not mark `proven`, which the parameter intervals may now prove
        self.sound_wider = getattr(sound, "param_interval", None) is not None
        # AOT mode: a list is the caller's own array, never copied in, so no list is "read element by element"
        self.direct = ir.direct_lists(function) and not aot   # #255: lists read element by element
        # #255 (d2): with an effect a node that fails to continue natively leaves through the
        # statement exit instead of deopting (checked after the walk, `_stmt_exit_problem`)
        self.writer = ir.direct_writer(function) and not aot
        self.array_ok = False       # AOT mode: the next expression may be a list value (see `array_value`)
        self.arr_here = False       # ... as read by the expression being checked
        self.unpacking = False      # AOT mode: checking the call of an `Unpack`
        # Local intervals (module docstring "Local variables and guards"): `var_ivs` is the interval
        # of every eligible local; `fixing` says this walk is a round of the fixpoint that computes
        # them (a local without an interval yet is then "bottom": `bottom` is set when one is read).
        self.var_ivs = dict(var_ivs or {})
        self.fixing = fixing
        self.eligible: frozenset[str] = frozenset()
        self.contrib: dict[str, tuple[int, int]] = {}
        # The sound re-proof, parameter intervals (`sound_proofs`): (callee, parameter) -> the join of the intervals
        # of the arguments this function passes, and the Call nodes (by id) that were read for it.
        self.call_ivs: dict[tuple[str, str], tuple] = {}
        self.call_seen: set[int] = set()
        self.bottom = False
        self.dead = 0                        # >0: inside code that is bottom in this round
        self.refine: dict[str, tuple[int, int]] = {}   # guard facts at this point
        self.sigs = signatures
        # AOT mode, tier S2a: the list types some function of the program can shrink (pop, clear, remove), through
        # any alias; no length fact about a list of such a type outlives the statement that read it
        self.shrinking, self.growing = _resized_list_types(signatures) if aot else (frozenset(), frozenset())
        self.classes = classes or {}
        self.facts: dict[str, str] = {}      # local -> class it is proved exactly (see docstring)
        self.optional: dict[str, str] = {}   # optional-class parameter -> class
        self.reassigned: frozenset[str] = frozenset()
        self.new_only: dict[str, str] = {}   # local whose every assignment is New(C, ..) -> C
        self.diags: list[Diagnostic] = []
        self.can_deopt = False
        self.effects: list[str] = []         # reasons the body is impure
        self.stored: set[str] = set()
        self.callees: set[str] = set()
        self.loops: list[_Loop] = []
        self.scalars: dict[str, Type] = {}   # name -> type of every scalar/OBJ variable
        self.arrays: dict[str, Type] = {}    # name -> array type of every ArrayParam
        self.buffers: set[str] = set()       # names of every buffer ArrayParam
        self.larrays: dict[str, Type] = {}   # name -> array type of every local array
        self.assigns: dict[str, int] = {}    # local array -> number of Assign statements to it
        self.lens: dict[str, tuple[int, int]] = {}   # single-assignment local array -> length
        self.entry: dict[str, Type] = {}     # name -> type of every entry global
        self.opens: list[str] = []           # reasons the function is not closed
        self.slow_user: list[str] = []       # slow paths that can run user code (FieldGet, New)
        self.waits: list[str] = []           # nodes that can wait for another object's lock (#390)
        self.shared: list[str] = []          # reads of state another thread can change (#414)

    def error(self, rule: str, message: str) -> None:
        d = Diagnostic(self.fn.name, rule, message, self.fn.source_line)
        if d not in self.diags:
            self.diags.append(d)

    # --- declarations -------------------------------------------------------------------------

    def declarations(self) -> frozenset[str]:
        fn = self.fn
        params: set[str] = set()
        for p in fn.params:
            if type(p) is ArrayParam:
                if p.type not in ir.ARRAYS:
                    self.error(TYPE, f"array parameter '{p.name}' has non-array type {p.type}")
                elif not isinstance(p.stored, bool):
                    self.error(TYPE, f"array parameter '{p.name}' has a non-bool `stored`")
                elif p.buffer not in (None, "array", "numpy", "memoryview"):
                    self.error(BUFFER, f"array parameter '{p.name}' has buffer kind {p.buffer!r}")
                else:
                    self.arrays[p.name] = p.type
                    if p.buffer:
                        self.buffers.add(p.name)
            elif type(p) is Param:
                if p.type not in _VALUE_TYPES and not (self.aot and p.type in _AOT_VALUE_TYPES):
                    self.error(TYPE, f"parameter '{p.name}' has type {p.type}; arrays must be "
                                     f"ArrayParam")
                else:
                    self.scalars[p.name] = p.type
                    self.param_class(p)
            else:
                self.error(UNKNOWN, f"parameter {p!r} is not an ir Param/ArrayParam")
                continue
            if p.name in params:
                self.error(STRUCTURE, f"parameter '{p.name}' appears twice")
            params.add(p.name)
        if self.direct:
            if not self.writer:
                self.can_deopt = True  # every element read checks the element's type (#255)
            if isinstance(fn.entry_globals, tuple) and fn.entry_globals:
                self.error(ARRAY_DIRECT, "three or more list parameters are read element by element "
                                         "(#255), so an entry global cannot be read once at entry")
            if any(type(p) is ArrayParam and p.buffer is not None for p in fn.params):
                self.error(ARRAY_DIRECT, "three or more list parameters are read element by element "
                                         "(#255); a buffer parameter beside them is not supported")
        elif not self.aot and sum(type(p) is ArrayParam and p.buffer is None for p in fn.params) > 2:
            self.error(STRUCTURE, "more than two array parameters: compiled code holds each list's "
                                  "critical section from copy-in to write-back, and free-threaded "
                                  "CPython has no section for more than two objects (#159)")
        eg = fn.entry_globals
        if not isinstance(eg, tuple):
            self.error(STRUCTURE, "entry_globals is not a tuple")
            eg = ()
        for p in eg:
            if type(p) is ArrayParam:
                self.error(TYPE, f"entry global '{p.name}' is an array")
                continue
            if type(p) is not Param:
                self.error(UNKNOWN, f"entry global {p!r} is not an ir Param")
                continue
            if p.type not in ir.SCALARS:
                self.error(TYPE, f"entry global '{p.name}' has type {p.type}; only i64, f64 and "
                                 f"bool globals can be read at entry")
                continue
            if p.cls is not None or p.optional is not False:
                self.error(TYPE, f"entry global '{p.name}' carries a class annotation")
                continue
            if p.name in params or p.name in self.entry:
                self.error(STRUCTURE, f"entry global '{p.name}' collides with a parameter or "
                                      f"another entry global")
                continue
            self.entry[p.name] = p.type
            self.scalars[p.name] = p.type
        params |= set(self.entry)
        if not isinstance(fn.locals, dict):
            self.error(STRUCTURE, "locals is not a dict")
            return frozenset(params)
        for name, t in fn.locals.items():
            if name in self.entry:
                self.error(STRUCTURE, f"local '{name}' collides with an entry global")
            elif name in self.arrays:
                self.error(ARRAY_USE, f"local '{name}' shadows array parameter '{name}'")
            elif t in ir.ARRAYS:
                if name in self.scalars:
                    self.error(TYPE, f"local array '{name}' collides with a scalar parameter")
                else:
                    self.larrays[name] = t
            elif t not in _LOCAL_TYPES and not (self.aot and t in _AOT_VALUE_TYPES):
                self.error(TYPE, f"local '{name}' has type {t}")
            elif name in self.scalars and self.scalars[name] is not t:
                self.error(TYPE, f"local '{name}' declared {t} but parameter is "
                                 f"{self.scalars[name]}")
            else:
                self.scalars[name] = t
        if fn.returns not in _RETURN_TYPES and not (self.aot and fn.returns in (Type.F64_ARRAY, Type.I64_ARRAY, Type.BOOL_ARRAY,
                                                                               *_AOT_VALUE_TYPES)):
            self.error(TYPE, f"return type {fn.returns} is not a value type")
        for flag in ("pure", "may_deopt"):
            if not isinstance(getattr(fn, flag), bool):
                self.error(TYPE, f"`{flag}` is not a bool")
        return frozenset(params)

    def dict_declarations(self) -> None:
        """AOT mode, tier S2b: every DICT parameter and local has its key and value types in `Function.dict_kinds`
        (a parameter's are its `Param.kinds`), each an allowed kind; a DICT return has `return_kinds`."""
        fn = self.fn
        kinds = getattr(fn, "dict_kinds", None)
        if not isinstance(kinds, dict):
            self.error(STRUCTURE, "dict_kinds is not a dict")
            return
        for p in fn.params:
            if type(p) is Param and p.type in (Type.DICT, Type.DICT_LIST) and p.kinds != kinds.get(p.name):
                self.error(TYPE, f"dict parameter '{p.name}' has kinds {p.kinds!r} but dict_kinds says "
                                 f"{kinds.get(p.name)!r}")
        for name, t in self.scalars.items():
            if t in (Type.DICT, Type.DICT_LIST) and not self.good_kinds(kinds.get(name)):
                self.error(TYPE, f"dict local '{name}' has no valid key and value types ({kinds.get(name)!r})")
        if fn.returns in (Type.DICT, Type.DICT_LIST) and not self.good_kinds(fn.return_kinds):
            self.error(TYPE, f"'{fn.name}' returns a dict with no valid key and value types ({fn.return_kinds!r})")

    @staticmethod
    def good_kinds(k: object) -> bool:
        return ir.good_dict_kinds(k)

    def dict_kinds(self, e: object) -> ir.DictKinds | None:
        """The key and value types of the DICT expression `e` (already checked), or None after an error."""
        cls = type(e)
        if cls in (DictDisplay, DictCopy, SetDisplay, SetFromList, DictKeys, DictItems):
            return e.kinds if self.good_kinds(e.kinds) else None
        if cls is SetOp:
            return self.dict_kinds(e.left)
        if cls is DictView:
            return self.dict_kinds(e.dict)
        if cls is Local:
            return self.fn.dict_kinds.get(e.name)
        if cls is FieldGet:
            decl = self.classes.get(e.cls)
            fd = next((f for f in decl.field_decls if f.name == e.field), None) if decl is not None else None
            return fd.kinds if fd is not None and self.good_kinds(fd.kinds) else None
        if cls is Call:
            callee = self.sigs.get(e.function)
            return callee.return_kinds if callee is not None else None
        if cls is Cond:
            a, b = self.dict_kinds(e.then), self.dict_kinds(e.orelse)
            if a != b:
                self.error(TYPE, f"a conditional dict is a {a!r} or a {b!r}")
            return a
        if cls is DictListIndex:                             # a dict of a list of dicts
            return self.list_kinds(e.value)
        if cls is ListPop and isinstance(e.array, str) and self.scalars.get(e.array) is Type.DICT_LIST:
            return self.fn.dict_kinds.get(e.array)
        if cls in (DictGet, DictPop, DictSetDefault):        # a dict held as a value of a dict
            outer = self.dict_kinds(e.dict)
            if outer is not None and isinstance(outer[1], tuple):
                return outer[1]
        self.error(TYPE, f"{cls.__name__} is not a dict value")
        return None

    def list_kinds(self, e: object) -> ir.DictKinds | None:
        """The kinds of the dicts of the DICT_LIST expression `e` (already checked), or None after an error."""
        cls = type(e)
        if cls is DictListDisplay:
            return e.kinds if self.good_kinds(e.kinds) else None
        if cls is Local:
            return self.fn.dict_kinds.get(e.name)
        if cls is FieldGet:
            decl = self.classes.get(e.cls)
            fd = next((f for f in decl.field_decls if f.name == e.field), None) if decl is not None else None
            return fd.kinds if fd is not None and self.good_kinds(fd.kinds) else None
        if cls is Call:
            callee = self.sigs.get(e.function)
            return callee.return_kinds if callee is not None else None
        self.error(TYPE, f"{cls.__name__} is not a list of dicts")
        return None

    def kinds_any(self, e: object) -> ir.DictKinds | None:
        """The kinds of a DICT or of the dicts of a DICT_LIST expression."""
        return self.list_kinds(e) if getattr(e, "type", None) is Type.DICT_LIST else self.dict_kinds(e)

    def set_operand(self, e: object, state: _State, what: str) -> tuple[ir.Expr, ir.DictKinds | None]:
        """A DICT operand that is a set (kinds `(T, NONE)`)."""
        value, kinds = self.dict_operand(e, state, what)
        if kinds is not None and not ir.is_set(kinds):
            self.error(TYPE, f"{what} is a dict, not a set")
        return value, kinds

    def no_set(self, kinds: ir.DictKinds | None, what: str) -> None:
        """`what` is a dict operation a set does not have (or one that depends on the order of a set)."""
        if kinds is not None and ir.is_set(kinds):
            self.error(TYPE, f"{what} of a set")

    def view_values(self, kinds: ir.DictKinds | None, what: str) -> None:
        if kinds is not None and (kinds[1] is Type.F64 or (isinstance(kinds[1], tuple)
                                                           and ir.dict_has_float(kinds[1]))):
            self.error(TYPE, f"{what}: a search of float values (CPython tests identity first)")

    def e_DictHasValue(self, e: DictHasValue, state: _State) -> ir.Expr:
        value = self.expr(e.value, state)               # (the value first, as CPython evaluates `a in b`)
        d, kinds = self.dict_operand(e.dict, state, "the dict of values() searched")
        self.no_set(kinds, "DictHasValue")
        self.view_values(kinds, "DictHasValue")
        if kinds is not None and not isinstance(kinds[1], tuple):
            self.slot(value, ir.dict_vtype(kinds[1]), "the value searched in values()")
        if type(e.negate) is not bool:
            self.error(STRUCTURE, "DictHasValue.negate is a bool")
        self.result(e, Type.BOOL)
        return dataclasses.replace(e, value=value, dict=d)

    def e_DictHasItem(self, e: DictHasItem, state: _State) -> ir.Expr:
        key = self.expr(e.key, state)
        value = self.expr(e.value, state)
        d, kinds = self.dict_operand(e.dict, state, "the dict of items() searched")
        self.no_set(kinds, "DictHasItem")
        self.view_values(kinds, "DictHasItem")
        if kinds is not None:
            self.key_fits(key, kinds[0], "the key searched in items()", insert=False)
            if not isinstance(kinds[1], tuple):
                self.slot(value, ir.dict_vtype(kinds[1]), "the value searched in items()")
        if type(e.negate) is not bool:
            self.error(STRUCTURE, "DictHasItem.negate is a bool")
        self.result(e, Type.BOOL)
        return dataclasses.replace(e, key=key, value=value, dict=d)

    def e_DictViewStr(self, e: DictViewStr, state: _State) -> ir.Expr:
        d, kinds = self.dict_operand(e.dict, state, "the dict of a view printed")
        self.no_set(kinds, "DictViewStr")
        if e.view not in ("keys", "values", "items"):
            self.error(STRUCTURE, f"DictViewStr of {e.view!r}")
        self.result(e, Type.STR)
        return dataclasses.replace(e, dict=d)

    def e_DictView(self, e: DictView, state: _State) -> ir.Expr:
        d, kinds = self.dict_operand(e.dict, state, "the dict of a view")
        self.no_set(kinds, "DictView")
        if e.view not in ("keys", "values", "items"):
            self.error(STRUCTURE, f"DictView of {e.view!r}")
        self.result(e, Type.DICT)
        return dataclasses.replace(e, dict=d)

    def e_SetFromList(self, e: SetFromList, state: _State) -> ir.Expr:
        at = self.list_of(e.array, "set()", state)
        want = {Type.STR_LIST: Type.STR, Type.I64_ARRAY: Type.I64}.get(at)  # type: ignore[arg-type]
        if want is None or e.kinds != (want, Type.NONE):
            self.error(TYPE, f"SetFromList of '{e.array}' ({getattr(at, 'value', at)}) as {e.kinds!r}")
        self.result(e, Type.DICT)
        return e

    def e_DictKeys(self, e: DictKeys, state: _State) -> ir.Expr:
        d, kinds = self.dict_operand(e.dict, state, "the dict whose keys are taken")
        if kinds is not None:
            self.no_set(kinds, "DictKeys")
            if e.kinds != (kinds[0], Type.NONE):
                self.error(TYPE, f"DictKeys of a dict of {kinds!r} as {e.kinds!r}")
        self.result(e, Type.DICT)
        return dataclasses.replace(e, dict=d)

    def e_DictItems(self, e: DictItems, state: _State) -> ir.Expr:
        d, kinds = self.dict_operand(e.dict, state, "the dict whose items are taken")
        if kinds is not None:
            self.no_set(kinds, "DictItems")
            ok = (Type.I64, Type.STR, Type.BOOL)
            if kinds[0] not in ok or kinds[1] not in ok:
                self.error(TYPE, f"DictItems of a dict of {kinds!r}: a tuple element is an int, a str or a bool")
            if not (isinstance(e.kinds, tuple) and e.kinds == ((kinds[0], kinds[1]), Type.NONE)):
                self.error(TYPE, f"DictItems of a dict of {kinds!r} as {e.kinds!r}")
        self.result(e, Type.DICT)
        return dataclasses.replace(e, dict=d)

    def e_SetDisplay(self, e: SetDisplay, state: _State) -> ir.Expr:
        if not isinstance(e.elements, tuple):
            self.error(STRUCTURE, "SetDisplay has a tuple of elements")
            return e
        kinds = e.kinds if self.good_kinds(e.kinds) and ir.is_set(e.kinds) else None
        if kinds is None:
            self.error(TYPE, f"SetDisplay has no valid set kinds ({e.kinds!r})")
        elements = tuple(self.dict_key(x, kinds, state, "an element of a set display", insert=True)
                         for x in e.elements)
        self.result(e, Type.DICT)
        return dataclasses.replace(e, elements=elements)

    def e_SetOp(self, e: SetOp, state: _State) -> ir.Expr:
        a, ka = self.set_operand(e.left, state, "the left operand of a set operator")
        b, kb = self.set_operand(e.right, state, "the right operand of a set operator")
        self.dict_same(kb, ka, "the right operand of a set operator")
        if e.op not in ("|", "&", "-", "^"):
            self.error(STRUCTURE, f"SetOp {e.op!r}")
        self.result(e, Type.DICT)
        return dataclasses.replace(e, left=a, right=b)

    def e_SetCompare(self, e: SetCompare, state: _State) -> ir.Expr:
        a, ka = self.set_operand(e.left, state, "the left operand of a set comparison")
        b, kb = self.set_operand(e.right, state, "the right operand of a set comparison")
        self.dict_same(kb, ka, "the right operand of a set comparison")
        if e.op not in ("<=", "<", ">=", ">", "disjoint", "==", "!="):
            self.error(STRUCTURE, f"SetCompare {e.op!r}")
        self.result(e, Type.BOOL)
        return dataclasses.replace(e, left=a, right=b)

    def s_SetAdd(self, s: SetAdd, state: _State):
        d, kinds = self.set_operand(s.set, state, "the set added to")
        key = self.dict_key(s.key, kinds, state, "the element added", insert=True)
        self.effects.append("adds to a set")
        return dataclasses.replace(s, set=d, key=key), state

    def s_SetRemove(self, s: SetRemove, state: _State):
        d, kinds = self.set_operand(s.set, state, "the set removed from")
        key = self.dict_key(s.key, kinds, state, "the element removed", insert=False)
        if type(s.discard) is not bool:
            self.error(STRUCTURE, "SetRemove.discard is a bool")
        self.effects.append("removes from a set")
        return dataclasses.replace(s, set=d, key=key), state

    def dict_operand(self, e: object, state: _State, what: str) -> tuple[ir.Expr, ir.DictKinds | None]:
        value = self.expr(e, state)
        if getattr(value, "type", None) is not Type.DICT:
            self.error(TYPE, f"{what} is not a dict")
            return value, None
        return value, self.dict_kinds(value)

    def dict_key(self, e: object, kinds: ir.DictKinds | None, state: _State, what: str, insert: bool) -> ir.Expr:
        """A key of a dict of `kinds`: of the key type, or a bool for a dict of int when it only looks up (`insert`
        False: CPython keeps a new key as it came, ir.ForDict)."""
        key = self.expr(e, state)
        if kinds is None:
            return key
        self.key_fits(key, kinds[0], what, insert)
        return key

    def key_fits(self, key: object, kt: object, what: str, insert: bool) -> None:
        got = getattr(key, "type", None)
        if isinstance(kt, tuple):                       # a tuple key: a KeyTuple of exactly the element types
            if type(key) is not KeyTuple or tuple(getattr(x, "type", None) for x in key.elements) != kt:
                self.error(TYPE, f"{what}: not a tuple of {[t.value for t in kt]} for a dict whose keys are tuples")
        elif got is not kt and not (not insert and got is Type.BOOL and kt is Type.I64):
            self.error(TYPE, f"{what}: a {getattr(got, 'value', got)} key of a dict whose keys are {kt.value}")

    def e_KeyTuple(self, e: KeyTuple, state: _State) -> ir.Expr:
        if not isinstance(e.elements, tuple) or not e.elements:
            self.error(STRUCTURE, "KeyTuple has a tuple of elements")
            return e
        elements = tuple(self.expr(x, state) for x in e.elements)
        for k, x in enumerate(elements):
            if getattr(x, "type", None) not in ir.DICT_KEYS:
                self.error(TYPE, f"element {k + 1} of a tuple key is not an int, a str or a bool")
        self.result(e, Type.KEY_TUPLE)
        return dataclasses.replace(e, elements=elements)

    def dict_value(self, e: object, kinds: ir.DictKinds | None, state: _State, what: str) -> ir.Expr:
        value = self.expr(e, state)
        if kinds is not None and isinstance(kinds[1], tuple):
            if getattr(value, "type", None) is not Type.DICT:
                self.error(TYPE, f"{what} is not a dict")
            else:
                self.dict_same(self.dict_kinds(value), kinds[1], what)
        elif kinds is not None and isinstance(kinds[1], ir.Inst):     # #443: an instance of the dict's class
            self.known_class(kinds[1].cls, what)
            self.slot(value, Type.OBJ, what)
        elif kinds is not None:
            if kinds[1] is Type.STR_OPT or getattr(value, "type", None) is not kinds[1]:
                self.slot(value, kinds[1], what)
        return value

    @staticmethod
    def key_names_fit(key_var: object, kinds: object) -> bool:
        """A tuple key is bound to one name per element, any other key to one name (or none)."""
        kt = kinds[0] if isinstance(kinds, tuple) and len(kinds) == 2 else None
        if isinstance(key_var, tuple):
            return isinstance(kt, tuple) and len(key_var) == len(kt)
        return key_var is None or (isinstance(key_var, str) and not isinstance(kt, tuple))

    def bound_var(self, var: str, want: "Type | ir.DictKinds", what: str) -> None:
        """`var` is a declared local that can hold a key or a value of the type `want`."""
        if var in self.arrays or var in self.larrays or self.scalars.get(var) is not ir.dict_vtype(want) \
                or (isinstance(want, tuple) and self.fn.dict_kinds.get(var) != want):
            self.error(TYPE, f"{what} target {var!r} must be a declared {ir.dict_vtype(want).value} local"
                             + (f" of kinds {want!r}" if isinstance(want, tuple) else ""))

    def dict_same(self, a: ir.DictKinds | None, b: ir.DictKinds | None, what: str, view: str | None = None) -> None:
        """`a` is `b`; of a view (`Param.view`, `Function.return_view`, a DictView value), the half the view reads."""
        if a is not None and b is not None and not ir.view_match(view, a, b):
            self.error(TYPE, f"{what}: a dict of {a!r} where a dict of {b!r} is wanted")

    def param_class(self, p: Param) -> None:
        """`Param.cls`/`optional`: only on an OBJ parameter, naming a ClassDecl of the module. A
        non-optional one is an exact-C fact at entry (the entry guard); an optional one is C or None."""
        if type(p.optional) is not bool:
            self.error(TYPE, f"parameter '{p.name}' has a non-bool `optional`")
            return
        if p.cls is None:
            if p.optional:
                self.error(TYPE, f"parameter '{p.name}' is optional but names no class")
            return
        if self.aot and p.type is Type.OBJ_LIST:
            self.known_class(p.cls, f"parameter '{p.name}'")   # tier S2a: the element class of a list[C]
            return
        if p.type is not Type.OBJ:
            self.error(TYPE, f"parameter '{p.name}' names class {p.cls!r} but is "
                             f"{p.type.value}, not obj")
        elif not self.known_class(p.cls, f"parameter '{p.name}'"):
            return
        elif p.optional:
            self.optional[p.name] = p.cls
        else:
            self.facts[p.name] = p.cls

    def known_class(self, cls: object, what: str) -> bool:
        if not isinstance(cls, str) or cls not in self.classes:
            self.error(CLASS, f"{what} names class {cls!r}, which is not a compiled class of this "
                              f"module")
            return False
        return True

    def known_field(self, cls: str, field: object, what: str) -> bool:
        if not self.known_class(cls, what):
            return False
        if not isinstance(field, str) or field not in self.classes[cls].fields:
            self.error(CLASS, f"{what}: '{field}' is not a field of class '{cls}' "
                              f"(fields: {', '.join(self.classes[cls].fields)})")
            return False
        return True

    # --- exact-type facts ---------------------------------------------------------------------

    def new_only_locals(self, params: frozenset[str]) -> dict[str, str]:
        """Form (e): locals (not parameters, entry globals, loop vars or arrays) every Assign of
        which is a `New` of one and the same declared class."""
        values: dict[str, list[object]] = {}
        _assigned_values(self.fn.body, values)
        loop_vars = _loop_vars(self.fn.body)
        out: dict[str, str] = {}
        for name, vs in values.items():
            if name in params or name in loop_vars or name in self.larrays:
                continue
            classes = {v.cls for v in vs if type(v) is New and isinstance(v.cls, str)}
            if (len(classes) == 1 and all(type(v) is New for v in vs)
                    and next(iter(classes)) in self.classes):
                out[name] = next(iter(classes))
        return out

    def exact_of(self, e: object) -> str | None:
        """The class `e` is proved to be exactly (forms (a)-(d) of the module docstring)."""
        cls = type(e)
        if cls is Local:
            return self.facts.get(e.name) or self.new_only.get(e.name)
        if cls is CheckExact or cls is CheckMethod or cls is New:
            return e.cls if isinstance(e.cls, str) and e.cls in self.classes else None
        return None

    def _none_test(self, c: Is) -> str | None:
        """`x is None` / `x is not None` on an optional-C parameter never assigned: the name."""
        for a, b in ((c.left, c.right), (c.right, c.left)):
            if (type(a) is Local and type(b) is Const and b.type is Type.OBJ and b.value is None
                    and a.name in self.optional and a.name not in self.reassigned):
                return a.name
        return None

    def facts_if(self, c: object, truth: bool) -> dict[str, str]:
        """The exact-type facts that hold when condition `c` evaluated to `truth`."""
        cls = type(c)
        if cls is IsExact:
            if truth and type(c.obj) is Local and c.cls in self.classes:
                return {c.obj.name: c.cls}
            return {}
        if cls is Is and type(c.negate) is bool:
            name = self._none_test(c)
            if name is not None and truth is c.negate:     # `is not None` true, or `is None` false
                return {name: self.optional[name]}
            return {}
        if cls is UnaryOp and c.op is UnaryOpKind.NOT:
            return self.facts_if(c.operand, not truth)
        if (cls is And and truth) or (cls is Or and not truth):
            return {**self.facts_if(c.left, truth), **self.facts_if(c.right, truth)}
        return {}

    def proved(self, obj: ir.Expr, cls: str, what: str) -> None:
        if self.exact_of(obj) != cls:
            self.error(FIELD, f"{what}: the object is not proved to be exactly '{cls}' (needs an "
                              f"exact-{cls} parameter, a CheckExact, a New, or a dominating "
                              f"IsExact / `is not None` of an optional parameter on the same local, "
                              f"with no assignment in between)")

    # --- expressions --------------------------------------------------------------------------

    def slot(self, e: ir.Expr, want: Type, what: str) -> None:
        """`e` flows into a slot of type `want` (already checked as an expression)."""
        got = getattr(e, "type", None)
        if got is want:
            return
        if got is Type.STR and want is Type.STR_OPT and self.aot:
            return                              # tier S2a: the same pointer, never NULL
        if want is Type.STR_OPT and self.aot and type(e) is Const and e.value is None:
            return                              # None into a `str | None` (NULL)
        if got is Type.INT and want is Type.OBJ:
            self.error(OWNERSHIP, f"{what}: int flows into an OBJ slot without Box")
        elif want is Type.INT and got in (Type.I64, Type.OBJ):
            self.error(TYPE if got is Type.I64 else OWNERSHIP,
                       f"{what}: {got.value} flows into an int slot without ToInt")
        elif got is Type.INT and want in ir.SCALARS:
            self.error(TYPE, f"{what}: an int (native or promoted) cannot flow into a {want.value} "
                             f"slot")
        elif got is Type.OBJ and want in ir.SCALARS:
            self.error(OWNERSHIP, f"{what}: OBJ flows into a {want.value} slot without Unbox")
        elif want is Type.OBJ and got in ir.SCALARS:
            self.error(OWNERSHIP, f"{what}: {got.value} flows into an OBJ slot without Box")
        elif got in ir.ARRAYS:
            pass    # reported as array-use where the array was read
        else:
            self.error(TYPE, f"{what}: expected {want.value}, got "
                             f"{got.value if isinstance(got, Type) else got!r}")

    def expr(self, e: object, state: _State, cond: bool = False) -> ir.Expr:
        """Check `e`, returning it rebuilt (with proven bounds). `state` is the definitely
        assigned set at this point; `cond` says `e` is used only for its truth value (an If/While
        condition, or an And/Or operand in one)."""
        cls = type(e)
        self.arr_here, self.array_ok = self.array_ok, False
        if cls not in _EXPRS and not (self.aot and cls in _AOT_EXPRS):
            self.error(UNKNOWN, f"expression node {cls.__name__} is not defined by ir")
            return e  # type: ignore[return-value]
        t = e.type
        if not isinstance(t, Type):
            self.error(UNKNOWN, f"{cls.__name__} has non-Type type {t!r}")
            return e
        if t is Type.OBJ and cls not in _OBJ_PRODUCERS:
            self.error(OWNERSHIP, f"{cls.__name__} cannot produce an OBJ (only Box, Global, GetAttr, CallObject, OBJ "
                                  f"BinOp, Tuple, OBJ locals and OBJ-returning Calls create "
                                  f"references)")
        if t is Type.INT and cls not in _INT_PRODUCERS:
            self.error(OWNERSHIP, f"{cls.__name__} cannot produce an int (only ToInt, int BinOp/UnaryOp, "
                                  f"int locals and redo Calls of i64 functions do)")
        if cls is CompareObj and not cond:
            self.error(CONDITION_ONLY, "CompareObj outside a condition: the rich comparison's "
                                       "result object would be kept, and it need not be a bool")
        method = getattr(self, "e_" + cls.__name__)
        if cls in (And, Or):
            return method(e, state, cond)
        return method(e, state)

    def e_Const(self, e: Const, state: _State) -> ir.Expr:
        v, t = e.value, e.type
        ok = ((t is Type.I64 and type(v) is int and _I64_MIN <= v <= _I64_MAX)
              or (t is Type.F64 and type(v) is float)
              or (t is Type.BOOL and type(v) is bool)
              or (t is Type.NONE and v is None))
        if t is Type.OBJ:
            ok = v is None or _plain_str(v)   # None, or a str the C source can carry exactly
        if t is Type.STR:
            ok = self.aot and type(v) is str  # tier S1: any text (the back end embeds its code points)
        if t is Type.STR_OPT:
            ok = self.aot and v is None       # tier S2a: None of a `str | None`
        if t is Type.BYTES:
            ok = self.aot and type(v) is bytes   # tier S2c: any bytes (the back end embeds them)
        if not ok:
            self.error(TYPE, f"constant {v!r} does not match type {t.value}")
        return e

    def e_Local(self, e: Local, state: _State) -> ir.Expr:
        name = e.name
        if self.aot and self.arr_here and (name in self.arrays or name in self.larrays):
            # AOT mode: a list name is a value where `array_value` allows one (the right-hand side of an
            # assignment to a list local, a return value, an argument for a list parameter)
            t = self.arrays.get(name) or self.larrays.get(name)
            if e.type is not t:
                self.error(TYPE, f"list '{name}' is {t.value} but read as {e.type.value}")
            if name in self.larrays and state is not None and name not in state:
                self.error(DA, f"local array '{name}' may be read before it is assigned")
            return e
        if name in self.arrays:
            self.error(ARRAY_USE, f"array parameter '{name}' is used as a value (only Index, "
                                  f"StoreIndex and Len may use it)")
            return e
        if name in self.larrays:
            self.error(ESCAPE, f"local array '{name}' is used as a value (only Index, StoreIndex, "
                               f"Len and CopyArray may use it)")
            return e
        declared = self.scalars.get(name)
        if declared is None:
            self.error(TYPE, f"local '{name}' is not declared")
            return e
        if declared is not e.type:
            self.error(TYPE, f"local '{name}' is {declared.value} but read as {e.type.value}")
        if state is not None and name not in state:
            self.error(DA, f"local '{name}' may be read before it is assigned")
        return e

    def interval(self, e: ir.Expr) -> tuple[int, int]:
        """The interval rules in the module docstring: [lo, hi] bounding every value `e` (an I64
        expression, already checked) can take when it completes without deopting."""
        if self.sound is not None:
            return self.sound_interval(e)
        cls = type(e)
        if getattr(e, "type", None) is not Type.I64:
            return _FULL
        if cls is Const:
            return (e.value, e.value) if type(e.value) is int else _FULL
        if cls is Local:
            for loop in reversed(self.loops):
                if loop.var == e.name:
                    if loop.bottom:
                        self.bottom = True
                    return _meet_interval(loop.interval, self.refine.get(e.name))
            base = _FULL
            if e.name in self.eligible:
                known = self.var_ivs.get(e.name)
                if known is not None:
                    base = known
                elif self.fixing:
                    self.bottom = True
            return _meet_interval(base, self.refine.get(e.name))
        if cls in (StrLen, StrQuery, ListSize, StrWrite, StrListLen, DictLen, DictListLen):
            return (0, _LEN_MAX)            # tier S1: a length (tier S2b: a dict's)
        if cls is StrOrd:
            return (0, 0x10FFFF)
        if cls is BytesIndex:
            return (0, 255)                 # tier S2c: a byte
        if cls is Len:
            return self.len_interval(e.array)
        if cls is Cond:          # AOT mode: either branch
            a, b = self.interval(e.then), self.interval(e.orelse)
            return (min(a[0], b[0]), max(a[1], b[1]))
        if cls is TupleIndex:    # AOT mode: any element
            ivs = [self.interval(x) for x in e.elements]
            return (min(iv[0] for iv in ivs), max(iv[1] for iv in ivs))
        if cls is BinOp and e.op in _PROVABLE_OPS:
            lo, hi = _exact(e.op, self.interval(e.left), self.interval(e.right))
            return (max(lo, _I64_MIN), min(hi, _I64_MAX))
        if cls is BinOp and e.op in _POW2_OPS:
            lo, hi = _div_interval(e.op, self.interval(e.left), self.interval(e.right))
            return (max(lo, _I64_MIN), min(hi, _I64_MAX))
        if cls is BinOp and e.op is BinOpKind.AND:
            # SPEC N-16: a non-negative operand bounds an AND to [0, its hi] (the sign bit clears)
            his = [iv[1] for iv in (self.interval(e.left), self.interval(e.right)) if iv[0] >= 0]
            return (0, min(his)) if his else _FULL
        if cls is UnaryOp and e.op is UnaryOpKind.INVERT:
            lo, hi = self.interval(e.operand)          # ~x == -x - 1, monotone decreasing
            return (~hi, ~lo)
        if cls is UnaryOp and e.op in (UnaryOpKind.NEG, UnaryOpKind.POS):
            lo, hi = self.interval(e.operand)
            lo, hi = (-hi, -lo) if e.op is UnaryOpKind.NEG else (lo, hi)
            return (max(lo, _I64_MIN), min(hi, _I64_MAX))
        return _FULL

    def sound_interval(self, e: ir.Expr) -> tuple:
        """The sound re-proof's interval of `e` (module docstring "The sound re-proof of the AOT mode"): it holds of
        the exact value of `e` whatever the size of the ints it reads, given the oracle (`self.sound`)."""
        cls = type(e)
        if getattr(e, "type", None) is not Type.I64:
            return _WIDE
        if cls is Const:
            return (e.value, e.value) if type(e.value) is int else _WIDE
        if cls is Local:
            raw = self.sound.raw_name(self.fn.name, e.name)
            iv = None
            for loop in reversed(self.loops):
                if loop.var == e.name:
                    if loop.bottom:
                        self.bottom = True
                    iv = loop.interval
                    break
            if iv is None:
                iv = _FULL if raw else _WIDE
                if e.name in self.eligible:
                    known = self.var_ivs.get(e.name)
                    if known is not None:
                        iv = known
                    else:
                        iv = _WIDE
                        if self.fixing:
                            self.bottom = True
                else:
                    of_param = getattr(self.sound, "param_interval", None)
                    if of_param is not None:        # a parameter that is never rebound: what its call sites pass
                        iv = _meet_interval(iv, of_param(self.fn.name, e.name))
            iv = _meet_interval(iv, self.refine.get(e.name))
            return _meet_interval(iv, _FULL) if raw else iv
        if cls in (StrLen, StrWrite, StrListLen, DictLen, DictListLen):
            return (0, _LEN_MAX)            # tier S1: a length (tier S2b: a dict's)
        if cls is StrOrd:
            return (0, 0x10FFFF)
        if cls is BytesIndex:
            return (0, 255)                 # tier S2c: a byte
        if cls is Len:
            return self.len_interval(e.array)
        if cls is Index:
            # an element of a RAW list group is an int64; one of a big-capable group is any int (aot/rep.py "Lists of ints")
            return _FULL if self.sound.raw_element(self.fn.name, e.array) else _WIDE
        if cls is ArgvLen or cls is ExternCall:
            return _FULL                    # argc, and what a native function returns, is an int64
        if cls is BoolToInt:
            return (0, 1)
        if cls is Call:
            return _FULL if self.sound.raw_return(e.function) else _WIDE
        if cls is Cond:
            a, b = self.interval(e.then), self.interval(e.orelse)
            return (min(a[0], b[0]), max(a[1], b[1]))
        if cls is TupleIndex:
            ivs = [self.interval(x) for x in e.elements]
            return (min(iv[0] for iv in ivs), max(iv[1] for iv in ivs))
        if cls is BinOp and e.op in _PROVABLE_OPS:
            return _sound_cap(_exact_sound(e.op, self.interval(e.left), self.interval(e.right)))
        if cls is BinOp and e.op in _POW2_OPS:
            a, b = self.interval(e.left), self.interval(e.right)
            if e.op is BinOpKind.FLOORDIV and _INF in (abs(a[0]), abs(a[1]), abs(b[0]), abs(b[1])):
                return _WIDE
            lo, hi = _div_interval(e.op, a, b)
            if _inside(a) and _inside(b) and not (a[0] == _I64_MIN and b[0] <= -1 <= b[1]):
                lo, hi = max(lo, _I64_MIN), min(hi, _I64_MAX)     # an int64 result, or an exception
            return _sound_cap((lo, hi))
        if cls is BinOp:
            a, b = self.interval(e.left), self.interval(e.right)
            if e.op is BinOpKind.AND:
                his = [iv[1] for iv in (a, b) if iv[0] >= 0]
                if his:
                    return (0, min(his))
                return _FULL if _inside(a) and _inside(b) else _WIDE
            if e.op in (BinOpKind.OR, BinOpKind.XOR):
                return _FULL if _inside(a) and _inside(b) else _WIDE
            if e.op is BinOpKind.RSHIFT:
                return _FULL if _inside(a) else _WIDE
            return _WIDE
        if cls is UnaryOp and e.op is UnaryOpKind.INVERT:
            lo, hi = self.interval(e.operand)          # ~x == -x - 1, monotone decreasing
            return _sound_cap((-hi - 1, -lo - 1))
        if cls is UnaryOp and e.op is UnaryOpKind.NEG:
            lo, hi = self.interval(e.operand)
            return _sound_cap((-hi, -lo))
        if cls is UnaryOp and e.op is UnaryOpKind.POS:
            return self.interval(e.operand)
        return _WIDE        # ArgvInt (any int CPython parses), and anything else

    def sound_record(self, node: object, ok: bool) -> None:
        """The sound re-proof: `node` (of the input IR) is re-proved, or not; a node met twice must hold both times."""
        if self.sound is not None:
            self.sound_ok[id(node)] = self.sound_ok.get(id(node), True) and ok

    def refinements(self, c: ir.Expr, truth: bool) -> dict[str, tuple[int, int]]:
        """The intervals that hold of locals when condition `c` evaluated to `truth` (module
        docstring "Local variables and guards"). A comparison of two I64 operands one of which is a
        `Local` bounds that local by the interval of the other; And (true) / Or (false) combine
        both links; Not flips; anything else gives nothing."""
        cls = type(c)
        if cls is Compare and type(c.op) is CompareKind:
            l, r = c.left, c.right
            if getattr(l, "type", None) is not Type.I64 or getattr(r, "type", None) is not Type.I64:
                return {}
            kind = c.op if truth else _NEGATE[c.op]
            out: dict[str, tuple[int, int]] = {}
            bound = _bound if self.sound is None else _bound_sound
            if type(l) is Local:
                _narrow(out, l.name, bound(kind, self.interval(r)))
            if type(r) is Local:
                _narrow(out, r.name, bound(_SWAP[kind], self.interval(l)))
            return out
        if cls is UnaryOp and c.op is UnaryOpKind.NOT:
            return self.refinements(c.operand, not truth)
        if (cls is And and truth) or (cls is Or and not truth):
            out = self.refinements(c.left, truth)
            for name, iv in self.refinements(c.right, truth).items():
                _narrow(out, name, iv)
            return out
        return {}

    def narrowed(self, c: ir.Expr, truth: bool) -> tuple[dict[str, tuple[int, int]], bool]:
        """(the current guard facts narrowed by `c` being `truth`, whether the narrowing read a local
        whose interval is not known yet in this fixpoint round)."""
        self.bottom = False
        found = self.refinements(c, truth)
        bottom, self.bottom = self.bottom, False
        out = dict(self.refine)
        for name, iv in found.items():
            _narrow(out, name, iv)
        return out, bottom

    def check_proven(self, shape_ok: bool, interval: tuple[int, int], what: str) -> bool:
        """`proven=True` (already known to be a bool) is accepted only if re-proved. Returns
        whether the node counts as non-deopting."""
        if not shape_ok:
            self.error(PROVEN, f"`proven` is set on {what}, which has no i64 overflow to prove")
        elif not (_I64_MIN <= interval[0] and interval[1] <= _I64_MAX):
            self.error(PROVEN, f"`proven` is set on {what} but its result interval "
                               f"[{interval[0]}, {interval[1]}] is not inside i64")
        else:
            return True
        return False

    def check_shift(self, op: BinOpKind, left: ir.Expr, right: ir.Expr) -> bool:
        """`proven` on an I64 FLOORDIV / MOD: the divisor is a Const power of two >= 1 and the
        dividend lies in [0, 2**63-1], so the back end may emit a shift / mask (Python's floor
        semantics and C's agree there). Returns whether the node counts as non-deopting."""
        d = right.value if type(right) is Const and type(right.value) is int else None
        if d is None or d < 1 or d & (d - 1) != 0:
            self.error(PROVEN, f"`proven` is set on i64 {op.value} but the divisor is not a "
                               f"Const power of two >= 1")
        elif self.interval(left)[0] < 0:
            self.error(PROVEN, f"`proven` is set on i64 {op.value} by {d} but the dividend may be "
                               f"negative (its interval starts at {self.interval(left)[0]})")
        else:
            return True
        return False

    def e_BinOp(self, e: BinOp, state: _State) -> ir.Expr:
        if type(e.op) is not BinOpKind:
            self.error(UNKNOWN, f"BinOp op {e.op!r} is not a BinOpKind")
            return e
        left, right = self.expr(e.left, state), self.expr(e.right, state)
        lt, rt = getattr(left, "type", None), getattr(right, "type", None)
        if type(e.inplace) is not bool:
            self.error(TYPE, f"BinOp `inplace` {e.inplace!r} is not a bool")
        elif e.inplace and lt is not Type.OBJ:
            self.error(TYPE, "BinOp `inplace` is set on a non-OBJ operation (it is PyNumber_InPlace*)")
        proven = False
        if type(e.proven) is not bool:
            self.error(TYPE, f"BinOp `proven` {e.proven!r} is not a bool")
        elif e.proven:
            both = e.type is Type.I64 and lt is Type.I64 and rt is Type.I64
            if both and e.op in _POW2_OPS:
                proven = self.check_shift(e.op, left, right)
            else:
                shape = both and e.op in _PROVABLE_OPS
                exact = ((_exact if self.sound is None else _exact_sound)(e.op, self.interval(left),
                                                                          self.interval(right))
                         if shape else _FULL)
                proven = self.check_proven(shape, exact, f"{e.type.value} {e.op.value}")
            self.sound_record(e, proven)
        elif (self.sound_wider and e.type is Type.I64 and lt is Type.I64 and rt is Type.I64
              and e.op in _PROVABLE_OPS):
            # a whole program: an operation the front end did not mark, proved under the parameter intervals
            self.sound_record(e, _inside(_exact_sound(e.op, self.interval(left), self.interval(right))))
        if type(e.np) is not bool:
            self.error(TYPE, f"BinOp `np` {e.np!r} is not a bool")
        elif e.np:
            f64_op = e.type is Type.F64 and lt is Type.F64 and rt is Type.F64
            i64_op = (lt is Type.I64 and rt is Type.I64 and not e.proven and e.op in (
                BinOpKind.TRUEDIV, BinOpKind.FLOORDIV, BinOpKind.MOD)
                and e.type is (Type.F64 if e.op is BinOpKind.TRUEDIV else Type.I64))
            if not (f64_op or i64_op):
                self.error(TYPE, "BinOp `np` is set on something other than an f64 operation or an "
                                 "unproven i64 / // % (#220)")
            elif f64_op and e.op not in _NP_F64_OPS:
                self.error(TYPE, f"BinOp `np` on an f64 {e.op.value}")
            elif i64_op or self.fn.pure is True:
                self.can_deopt = True        # a warning / int64 division by zero: the interpreter redoes
        shift = e.op in (BinOpKind.LSHIFT, BinOpKind.RSHIFT)
        if lt is Type.INT:
            # SPEC N-13: both operands INT, result INT, never deopts (it promotes in place)
            if rt is not Type.INT:
                self.slot(right, Type.INT, f"right operand of {e.op.value}")
            elif e.op not in _INT_OPS:
                self.error(TYPE, f"int {e.op.value} has no INT form (box the operands: it is an OBJ "
                                 f"operation)")
            elif e.type is not Type.INT:
                self.error(TYPE, f"int {e.op.value} int is int, node says {e.type.value}")
        elif lt not in (Type.I64, Type.F64, Type.OBJ):
            self.error(TYPE if lt is not Type.OBJ else OWNERSHIP,
                       f"BinOp {e.op.value} on {getattr(lt, 'value', lt)} operands")
        elif lt is not rt:
            self.slot(right, lt, f"right operand of {e.op.value}")
        elif (shift or e.op in _BITWISE_OPS) and lt is Type.F64:
            self.error(TYPE, f"{e.op.value} on f64 operands: CPython raises TypeError (an OBJ "
                             f"operation)")
        else:
            want = Type.F64 if (lt is Type.I64 and e.op is BinOpKind.TRUEDIV) else lt
            if e.type is not want:
                self.error(TYPE, f"{lt.value} {e.op.value} {rt.value} is {want.value}, node says "
                                 f"{e.type.value}")
            if lt is Type.I64 and e.op in _I64_DEOPT_OPS and not proven:
                self.can_deopt = True
            if lt is Type.F64 and e.op is BinOpKind.POW and not self.aot:
                self.can_deopt = True       # #679: where CPython raises or gives a complex
            if lt is Type.OBJ:
                self.effects.append(f"OBJ {e.op.value} (runs user methods)")
                self.opens.append(f"OBJ {e.op.value} (runs user methods)")
        if e.proven and lt is Type.INT:
            self.error(PROVEN, f"`proven` is set on an int {e.op.value}, which promotes instead")
        return dataclasses.replace(e, left=left, right=right)

    def e_UnaryOp(self, e: UnaryOp, state: _State) -> ir.Expr:
        if type(e.op) is not UnaryOpKind:
            self.error(UNKNOWN, f"UnaryOp op {e.op!r} is not a UnaryOpKind")
            return e
        operand = self.expr(e.operand, state)
        ot = getattr(operand, "type", None)
        proven = False
        if type(e.proven) is not bool:
            self.error(TYPE, f"UnaryOp `proven` {e.proven!r} is not a bool")
        elif e.proven:
            shape = e.type is Type.I64 and ot is Type.I64 and e.op is UnaryOpKind.NEG
            lo, hi = self.interval(operand) if shape else _FULL
            proven = self.check_proven(shape, (-hi, -lo) if shape else _FULL,
                                       f"unary {e.op.value} of {getattr(ot, 'value', ot)}")
            self.sound_record(e, proven)
        elif self.sound_wider and e.type is Type.I64 and ot is Type.I64 and e.op is UnaryOpKind.NEG:
            lo, hi = self.interval(operand)
            self.sound_record(e, _inside((-hi, -lo)))
        if e.op is UnaryOpKind.NOT:
            self.slot(operand, Type.BOOL, "operand of not")
            if e.type is not Type.BOOL:
                self.error(TYPE, f"not gives bool, node says {e.type.value}")
        elif ot is Type.INT:
            if e.type is not Type.INT:
                self.error(TYPE, f"unary {e.op.value} of int is int, node says {e.type.value}")
            if e.proven:
                self.error(PROVEN, f"`proven` is set on unary {e.op.value} of an int, which "
                                   f"promotes instead")
        else:
            if ot is Type.OBJ:
                self.error(OWNERSHIP, f"unary {e.op.value} on OBJ has no IR form")
            elif ot not in (Type.I64, Type.F64):
                self.error(TYPE, f"unary {e.op.value} on {getattr(ot, 'value', ot)}")
            elif e.type is not ot:
                self.error(TYPE, f"unary {e.op.value} of {ot.value} is {ot.value}, node says "
                                 f"{e.type.value}")
            elif ot is Type.F64 and e.op is UnaryOpKind.INVERT:
                self.error(TYPE, "unary ~ on f64")
            elif ot is Type.I64 and e.op is UnaryOpKind.NEG and not proven:
                self.can_deopt = True
        return dataclasses.replace(e, operand=operand)

    def e_Compare(self, e: Compare, state: _State) -> ir.Expr:
        if type(e.op) is not CompareKind:
            self.error(UNKNOWN, f"Compare op {e.op!r} is not a CompareKind")
            return e
        left, right = self.expr(e.left, state), self.expr(e.right, state)
        lt, rt = getattr(left, "type", None), getattr(right, "type", None)
        numeric = (Type.I64, Type.F64)
        if lt is Type.INT or rt is Type.INT:
            if lt is not rt:
                self.error(TYPE, f"Compare of {getattr(lt, 'value', lt)} and "
                                 f"{getattr(rt, 'value', rt)}: both sides of an int comparison are "
                                 f"INT (ToInt widens an i64)")
        elif Type.OBJ in (lt, rt):
            self.error(OWNERSHIP, "Compare on an OBJ operand (rich comparison returns an object, "
                                  "not a bool)")
        elif not ((lt in numeric and rt in numeric) or (lt is Type.BOOL and rt is Type.BOOL)):
            self.error(TYPE, f"Compare of {getattr(lt, 'value', lt)} and "
                             f"{getattr(rt, 'value', rt)}")
        if e.type is not Type.BOOL:
            self.error(TYPE, f"Compare gives bool, node says {e.type.value}")
        return dataclasses.replace(e, left=left, right=right)

    def _bool_pair(self, e: And | Or, state: _State, cond: bool = False) -> ir.Expr:
        name = type(e).__name__
        left = self.expr(e.left, state, cond)
        saved = self.facts
        # the right operand runs only when the left was true (And) / false (Or)
        self.facts = {**saved, **self.facts_if(left, type(e) is And)}
        right = self.expr(e.right, state, cond)
        self.facts = saved
        self.slot(left, Type.BOOL, f"left operand of {name}")
        self.slot(right, Type.BOOL, f"right operand of {name}")
        if e.type is not Type.BOOL:
            self.error(TYPE, f"{name} gives bool, node says {e.type.value}")
        return dataclasses.replace(e, left=left, right=right)

    e_And = _bool_pair
    e_Or = _bool_pair

    def e_ToFloat(self, e: ToFloat, state: _State) -> ir.Expr:
        operand = self.expr(e.operand, state)
        if type(e.explicit) is not bool:
            self.error(TYPE, f"ToFloat `explicit` {e.explicit!r} is not a bool")
        self.slot(operand, Type.F64 if e.explicit and getattr(operand, "type", None) is Type.F64
                  else Type.I64, "operand of ToFloat")
        if e.type is not Type.F64:
            self.error(TYPE, f"ToFloat gives f64, node says {e.type.value}")
        return dataclasses.replace(e, operand=operand)

    def e_ToInt(self, e: ToInt, state: _State) -> ir.Expr:
        operand = self.expr(e.operand, state)
        self.slot(operand, Type.I64, "operand of ToInt")
        if e.type is not Type.INT:
            self.error(TYPE, f"ToInt gives int, node says {e.type.value}")
        return dataclasses.replace(e, operand=operand)

    def e_Box(self, e: Box, state: _State) -> ir.Expr:
        operand = self.expr(e.operand, state)
        ot = getattr(operand, "type", None)
        if ot is Type.INT:
            pass
        elif ot is Type.OBJ:
            self.error(OWNERSHIP, "Box of an OBJ (it is already an object)")
        elif ot not in ir.SCALARS and ot not in ir.ARRAYS:
            self.error(TYPE, f"Box of {getattr(ot, 'value', ot)}")
        if e.type is not Type.OBJ:
            self.error(TYPE, f"Box gives obj, node says {e.type.value}")
        np_flag = e.np
        if np_flag is not None:
            np_flag = self.expr(e.np, state)
            if ot not in ir.SCALARS:
                self.error(TYPE, "Box `np` is set on a Box of something other than a scalar")
            self.slot(np_flag, Type.BOOL, "`np` flag of Box")
        return dataclasses.replace(e, operand=operand, np=np_flag)

    def e_Unbox(self, e: Unbox, state: _State) -> ir.Expr:
        operand = self.expr(e.operand, state)
        ot = getattr(operand, "type", None)
        if ot in ir.SCALARS:
            self.error(OWNERSHIP, f"Unbox of a {ot.value} (only an OBJ can be unboxed)")
        elif ot is not Type.OBJ and ot not in ir.ARRAYS:
            self.error(TYPE, f"Unbox of {getattr(ot, 'value', ot)}")
        if e.type not in ir.SCALARS:
            self.error(TYPE, f"Unbox gives a scalar, node says {e.type.value}")
        elif not self.writer:
            self.can_deopt = True       # every Unbox checks its operand's exact type (#271)
        # (in a direct writer a mismatch leaves through the statement exit, #255 (d2))
        return dataclasses.replace(e, operand=operand)

    def e_MathCall(self, e: MathCall, state: _State) -> ir.Expr:
        if type(e.func) is not MathFunc:
            self.error(UNKNOWN, f"MathCall func {e.func!r} is not a MathFunc")
            return e
        args = self.args(e.args, state, f"math.{e.func.value}")
        arity = _MATH_ARITY.get(e.func, 1)
        if len(args) != arity:
            self.error(TYPE, f"math.{e.func.value} takes {arity} argument(s), got {len(args)}")
        for k, a in enumerate(args):
            self.slot(a, Type.F64, f"argument {k + 1} of math.{e.func.value}")
        want = Type.F64
        if self.aot and e.func in _MATH_BOOL_FUNCS:
            want = Type.BOOL
        elif self.aot and e.func in _MATH_INT_FUNCS:
            want = Type.I64
        if e.type is not want:
            self.error(TYPE, f"math.{e.func.value} gives {want.value}, node says {e.type.value}")
        return dataclasses.replace(e, args=args)

    def args(self, args: object, state: _State, what: str) -> tuple[ir.Expr, ...]:
        if not isinstance(args, tuple):
            self.error(STRUCTURE, f"arguments of {what} are not a tuple")
            return ()
        return tuple(self.expr(a, state) for a in args)

    def array_value(self, e: object, state: _State) -> ir.Expr:
        """AOT mode: check `e` where a list value is allowed (the right-hand side of an assignment to a list
        local, a return value, an argument for a list parameter): a list name or a `Call` that returns a
        list. The creations (NewArray, CopyArray, ListDisplay) go through `allocation` instead."""
        self.array_ok = True
        out = self.expr(e, state)
        self.array_ok = False
        return out

    def e_Call(self, e: Call, state: _State) -> ir.Expr:
        here = self.arr_here
        callee = self.sigs.get(e.function)
        if (self.aot and callee is not None and isinstance(e.args, tuple)
                and len(e.args) == len(callee.params)):
            # AOT mode: an argument for a list parameter is a list name (the caller's own list is passed)
            args = tuple(self.array_value(a, state) if type(p) is ArrayParam else self.expr(a, state)
                         for a, p in zip(e.args, callee.params))
        else:
            args = self.args(e.args, state, f"call of '{e.function}'")
        if self.aot and callee is not None:
            if callee.returns in ir.ARRAYS and not here:
                self.error(ESCAPE, f"the list '{e.function}' returns is used as a value (a returned list may only be "
                                   f"assigned to a list local or returned)")
            if callee.returns is Type.OBJ and callee.return_cls is None and not self.unpacking:
                self.error(TYPE, f"'{e.function}' returns a tuple, which only an Unpack may use")
        if callee is None:
            self.error(UNRESOLVED, f"call of '{e.function}', which is not a compiled function of "
                                   f"this module")
            return dataclasses.replace(e, args=args)
        self.callees.add(e.function)
        if self.sound is not None:
            self.note_call_intervals(e, callee)
        if isinstance(callee.entry_globals, tuple) and callee.entry_globals and not self.covers(callee):
            # read at the call (cgen ev_Call); a covered one is passed from this function's snapshot
            g0 = getattr(callee.entry_globals[0], "name", "?")
            self.waits.append(f"a call of '{e.function}', whose entry global {g0} is read at the call")
            self.shared.append(f"the entry global {g0} of '{e.function}', read at the call")
        if len(args) != len(callee.params):
            self.error(TYPE, f"'{e.function}' takes {len(callee.params)} argument(s), got "
                             f"{len(args)}")
        redo_ok = type(e.redo) is bool and e.redo and self.fn.pure is not True
        for k, (a, p) in enumerate(zip(args, callee.params)):
            if type(p) is ArrayParam and self.aot:
                if type(a) is not Local or a.type is not p.type:
                    self.error(ARRAY_USE, f"argument {k + 1} of '{e.function}' must be a {p.type.value} list name")
            elif type(p) is ArrayParam:
                self.error(ARRAY_USE, f"'{e.function}' takes array parameter '{p.name}'; an array "
                                      f"cannot be passed by Call (the entry guard and write-back "
                                      f"belong to the Python-level call)")
            elif (redo_ok and p.type is Type.I64 and getattr(a, "type", None) is Type.INT):
                pass        # SPEC N-13: a promoted INT does not fit the parameter: the callee's deopt, redone
            else:
                self.slot(a, p.type, f"argument {k + 1} of '{e.function}'")
                if self.aot and type(p) is Param and p.type in (Type.DICT, Type.DICT_LIST) \
                        and getattr(a, "type", None) is p.type:
                    self.dict_same(self.kinds_any(a), p.kinds, f"argument {k + 1} of '{e.function}'", p.view)
        # SPEC N-13: a redo Call of an i64-returning callee gives an INT (the redone value is any int)
        int_result = (redo_ok and callee.returns is Type.I64 and e.type is Type.INT)
        if e.type is not callee.returns and not int_result:
            self.error(TYPE, f"'{e.function}' returns {callee.returns.value}, node says "
                             f"{e.type.value}")
        redo = False
        if type(e.redo) is not bool:
            self.error(TYPE, f"Call `redo` {e.redo!r} is not a bool")
        elif e.redo:
            if self.fn.pure is True:
                self.error(REDO, f"redo call of '{e.function}' in a pure function (a pure caller "
                                 f"propagates the deopt instead)")
            elif callee.pure is not True or callee.may_deopt is not True:
                self.error(REDO, f"redo call of '{e.function}', which is not a pure may_deopt "
                                 f"function")
            elif callee.returns not in (Type.F64, Type.BOOL, Type.NONE, Type.I64):
                self.error(REDO, f"redo call of '{e.function}' returning "
                                 f"{getattr(callee.returns, 'value', callee.returns)}: only f64, "
                                 f"bool, none and i64 (as an int) results are exactly reproducible")
            elif callee.returns is Type.I64 and e.type is not Type.INT:
                self.error(REDO, f"redo call of '{e.function}' returning i64 must have type int "
                                 f"(the redone value may be a big int)")
            elif ir.redo_changes_type(callee, self.sigs):
                self.error(REDO, f"redo call of '{e.function}', whose result in the interpreter may have another "
                                 f"type than {callee.returns.value}")      # #688
            else:
                redo = True
        if not redo and not self.aot:
            for p in callee.params:
                # The callee's entry guard `type(x) is C` may fail, even for an argument that is a
                # just-allocated `New(C)` local: on free-threaded CPython another thread can find
                # the object through gc.get_objects() and assign `__class__` (SPEC N-12). So
                # exact_of must not exempt the guard; cgen's `_can_deopt` is equally conservative.
                if type(p) is Param and p.cls is not None:
                    self.can_deopt = True
        if callee.may_deopt is True and not redo:
            self.can_deopt = True
        if not redo and not self.covers(callee):
            self.can_deopt = True
        if callee.pure is not True:
            self.effects.append(f"calls impure '{e.function}'")
        return dataclasses.replace(e, args=args)

    def covers(self, callee: Function) -> bool:
        """Every entry global of `callee` is also an entry global of this function with the same
        type: the callee's entry guard cannot fail mid-caller (this function, being closed,
        cannot see the global rebound)."""
        eg = callee.entry_globals
        if not isinstance(eg, tuple):
            return False
        return all(type(p) is Param and self.entry.get(p.name) is p.type for p in eg)

    def obj_operand(self, e: object, state: _State, what: str) -> ir.Expr:
        x = self.expr(e, state)
        self.slot(x, Type.OBJ, what)
        return x

    def result(self, e: ir.Expr, want: Type) -> None:
        if e.type is not want:
            self.error(TYPE, f"{type(e).__name__} gives {want.value}, node says {e.type.value}")

    def e_Global(self, e: Global, state: _State) -> ir.Expr:
        if not isinstance(e.name, str):
            self.error(TYPE, f"Global name {e.name!r} is not a str")
        self.result(e, Type.OBJ)
        # #390: the cached read's fill (and tp_global) can wait for the module dict's lock
        self.waits.append(f"global {e.name}")
        self.shared.append(f"the global {e.name}")
        return e        # a read alone has no effect (ir.Global)

    def e_GetAttr(self, e: GetAttr, state: _State) -> ir.Expr:
        obj = self.obj_operand(e.obj, state, f"object of .{e.name}")
        if not isinstance(e.name, str):
            self.error(TYPE, f"GetAttr name {e.name!r} is not a str")
        self.result(e, Type.OBJ)
        self.effects.append(f"GetAttr .{e.name} (a property may have effects)")
        self.opens.append(f"GetAttr .{e.name}")
        return dataclasses.replace(e, obj=obj)

    def note_call_intervals(self, e: Call, callee: Function) -> None:
        """The sound re-proof, parameter intervals (`sound_proofs`): the interval of each int argument of this call,
        joined into what this function passes to that parameter. Where the interval is not known in this walk
        (code that is bottom in this round, a local without an interval yet) the argument counts as unbounded."""
        self.call_seen.add(id(e))
        if not isinstance(e.args, tuple) or len(e.args) != len(callee.params):
            return
        bottom = self.bottom
        narrow = True
        for p, a in zip(callee.params, e.args):
            if type(p) is not Param or p.type is not Type.I64:
                continue
            iv = _WIDE
            if not self.dead and getattr(a, "type", None) is Type.I64:
                self.bottom = False
                iv = self.interval(a)
                if self.bottom:
                    iv = _WIDE
            key = (e.function, p.name)
            self.call_ivs[key] = _join_interval(self.call_ivs.get(key), iv)
            narrow = narrow and -NARROW_BOUND <= iv[0] and iv[1] <= NARROW_BOUND
        self.bottom = bottom
        if self.sound_wider:
            self.sound_record(e, narrow)        # every int argument is proved inside the narrow bound (NARROW_BOUND)

    def e_CallObject(self, e: CallObject, state: _State) -> ir.Expr:
        callee = self.obj_operand(e.callee, state, "callee of CallObject")
        args = self.args(e.args, state, "CallObject")
        for k, a in enumerate(args):
            self.slot(a, Type.OBJ, f"argument {k + 1} of CallObject")
        kw = e.kwnames
        if not (isinstance(kw, tuple) and all(isinstance(n, str) for n in kw)):
            self.error(TYPE, f"CallObject kwnames {kw!r} is not a tuple of str")
        elif len(kw) > len(args) or len(set(kw)) != len(kw):
            self.error(TYPE, f"CallObject has {len(kw)} keyword name(s) {kw!r} for {len(args)} "
                             f"argument(s) (they must name distinct trailing arguments)")
        self.result(e, Type.OBJ)
        self.effects.append("CallObject")
        self.opens.append("CallObject")
        return dataclasses.replace(e, callee=callee, args=args)

    def e_Truth(self, e: Truth, state: _State) -> ir.Expr:
        operand = self.obj_operand(e.operand, state, "operand of Truth")
        self.result(e, Type.BOOL)
        self.effects.append("Truth (runs __bool__/__len__)")
        self.opens.append("Truth")
        return dataclasses.replace(e, operand=operand)

    def e_CompareObj(self, e: CompareObj, state: _State) -> ir.Expr:
        if type(e.op) is not CompareKind:
            self.error(UNKNOWN, f"CompareObj op {e.op!r} is not a CompareKind")
            return e
        left, right = self.expr(e.left, state), self.expr(e.right, state)
        types = (getattr(left, "type", None), getattr(right, "type", None))
        if Type.OBJ not in types:
            self.error(TYPE, "CompareObj without an OBJ operand (use Compare)")
        for t in types:
            if t is not Type.OBJ and t not in ir.SCALARS and t not in ir.ARRAYS:
                self.error(TYPE, f"CompareObj operand of type {getattr(t, 'value', t)}")
        self.result(e, Type.BOOL)
        self.effects.append("CompareObj (runs rich comparison)")
        self.opens.append("CompareObj")
        return dataclasses.replace(e, left=left, right=right)

    def e_ObjToFloat(self, e: ObjToFloat, state: _State) -> ir.Expr:
        operand = self.obj_operand(e.operand, state, "operand of ObjToFloat")
        self.result(e, Type.F64)
        self.effects.append("ObjToFloat (runs __float__/__index__)")
        self.opens.append("ObjToFloat")
        return dataclasses.replace(e, operand=operand)

    def array(self, name: str, node: str, state: _State = None) -> Type | None:
        """The array type of `name` (an array parameter or a local array); a local array must be
        definitely assigned."""
        t = self.arrays.get(name)
        if t is not None:
            return t
        t = self.larrays.get(name)
        if t is None:
            self.error(ARRAY_USE, f"{node} of '{name}', which is not an array")
        elif state is not None and name not in state:
            self.error(DA, f"local array '{name}' may be used ({node}) before it is assigned")
        return t

    def e_Len(self, e: Len, state: _State) -> ir.Expr:
        self.array(e.array, "len", state)
        if e.type is not Type.I64:
            self.error(TYPE, f"len gives i64, node says {e.type.value}")
        return e

    def index(self, array: str, index: object, state: _State, node: str
              ) -> tuple[ir.Expr, Type | None, bool]:
        at = self.array(array, node, state)
        idx = self.expr(index, state)
        self.slot(idx, Type.I64, f"index of {node} '{array}'")
        return idx, (_ELEMENT[at] if at else None), self.in_bounds(array, idx)

    def e_Index(self, e: Index, state: _State) -> ir.Expr:
        idx, element, proven = self.index(e.array, e.index, state, "index")
        if self.direct and e.array in self.arrays and e.array not in self.buffers:
            # #255: another thread can resize the list between two reads, so no bound is proved,
            # and an element of another type deopts (a direct writer: leaves, `_stmt_exit_problem`)
            proven = False
            if not self.writer:
                self.can_deopt = True
        if element is not None and e.type is not element and e.type is not Type.OBJ:
            self.error(TYPE, f"element of '{e.array}' is {element.value}, node says "
                             f"{e.type.value}")
        self.sound_record(e, proven)
        return dataclasses.replace(e, index=idx, proven=proven)

    def len_interval(self, array: str) -> tuple[int, int]:
        """The length of the list `array`: as created, for a single-assignment local of a list type no function
        changes; a type some function grows has no upper bound and one it shrinks no lower bound (tier S2a: append,
        pop ... change a length with no assignment)."""
        lo, hi = self.lens.get(array, (0, _LEN_MAX))
        t = self.arrays.get(array) or self.larrays.get(array)
        if t in self.growing:
            hi = _LEN_MAX
        if t in self.shrinking:
            lo = 0
        return (lo, hi)

    def in_bounds(self, array: str, idx: ir.Expr) -> bool:
        """0 <= idx < len(array): idx is the var of an enclosing ForRange over
        range(c >= 0, len(array), step > 0) (for a local array, one whose body never assigns it), or
        -- for a local array of known length -- idx has an interval inside [0, minimum length - 1].
        The var is never assigned in the body (checked), the stop is evaluated once, and no IR node
        shrinks an array (AOT tier S2a: a list type the program can shrink anywhere proves nothing here; growing
        keeps every fact, a length only rises)."""
        if (self.arrays.get(array) or self.larrays.get(array)) in self.shrinking:
            return False
        if array in self.lens and getattr(idx, "type", None) is Type.I64:
            lo, hi = self.interval(idx)
            if 0 <= lo and hi < self.lens[array][0]:
                return True
        if type(idx) is not Local or not (array in self.arrays or array in self.larrays):
            return False
        for loop in reversed(self.loops):
            if loop.var == idx.name:
                return loop.bounds_array == array
        return False

    # --- fixed-layout classes -----------------------------------------------------------------

    def e_GetItem(self, e: GetItem, state: _State) -> ir.Expr:
        obj = self.obj_operand(e.obj, state, "container of GetItem")
        index = self.obj_operand(e.index, state, "index of GetItem")
        self.result(e, Type.OBJ)
        self.effects.append("GetItem (runs __getitem__, __hash__, __eq__, __index__)")
        self.opens.append("GetItem")
        return dataclasses.replace(e, obj=obj, index=index)

    def e_Contains(self, e: Contains, state: _State) -> ir.Expr:
        left = self.obj_operand(e.left, state, "left operand of in")
        right = self.obj_operand(e.right, state, "right operand of in")
        if type(e.negate) is not bool:
            self.error(TYPE, f"Contains `negate` {e.negate!r} is not a bool")
        self.result(e, Type.BOOL)
        self.effects.append("Contains (runs __contains__, __iter__, __eq__)")
        self.opens.append("Contains")
        return dataclasses.replace(e, left=left, right=right)

    def e_NewList(self, e: NewList, state: _State) -> ir.Expr:
        self.result(e, Type.OBJ)
        return e

    def e_NewDict(self, e: NewDict, state: _State) -> ir.Expr:
        self.result(e, Type.OBJ)
        return e

    def e_Format(self, e: Format, state: _State) -> ir.Expr:
        operand = self.obj_operand(e.operand, state, "operand of Format")
        if e.spec is not None and not _plain_str(e.spec):
            self.error(TYPE, f"Format spec {e.spec!r} is not None or a plain str")
        if e.conversion not in _CONVERSIONS or type(e.conversion) is not int:
            self.error(TYPE, f"Format conversion {e.conversion!r} is not one of {_CONVERSIONS}")
        self.result(e, Type.OBJ)
        self.effects.append("Format (runs __format__, __str__, __repr__)")
        self.opens.append("Format")
        return dataclasses.replace(e, operand=operand)

    def e_BuildString(self, e: BuildString, state: _State) -> ir.Expr:
        if not isinstance(e.elements, tuple) or len(e.elements) < 2:
            self.error(STRUCTURE, "BuildString elements are not a tuple of at least two")
            return e
        elements = tuple(self.obj_operand(x, state, f"element {k + 1} of BuildString")
                         for k, x in enumerate(e.elements))
        for k, x in enumerate(elements):
            if not (type(x) is Format or (type(x) is Const and type(x.value) is str)):
                self.error(TYPE, f"element {k + 1} of BuildString is not a Format or a str Const")
        self.result(e, Type.OBJ)
        return dataclasses.replace(e, elements=elements)

    def e_Is(self, e: Is, state: _State) -> ir.Expr:
        if self.aot and getattr(e.left, "type", None) is Type.STR_OPT:     # tier S2a: `x is None`
            left = self.expr(e.left, state)
            right = self.expr(e.right, state)
            if not (type(right) is Const and right.value is None):
                self.error(TYPE, "a `str | None` is compared by identity with None only")
            self.result(e, Type.BOOL)
            return dataclasses.replace(e, left=left, right=right)
        left = self.obj_operand(e.left, state, "left operand of is")
        right = self.obj_operand(e.right, state, "right operand of is")
        if type(e.negate) is not bool:
            self.error(TYPE, f"Is `negate` {e.negate!r} is not a bool")
        self.result(e, Type.BOOL)
        return dataclasses.replace(e, left=left, right=right)

    def e_IsExact(self, e: IsExact, state: _State) -> ir.Expr:
        obj = self.obj_operand(e.obj, state, "operand of IsExact")
        self.known_class(e.cls, "IsExact")
        self.waits.append(f"IsExact of {e.cls} (looks the class up in the module dict)")
        self.shared.append(f"the class global of IsExact {e.cls}")
        self.result(e, Type.BOOL)
        return dataclasses.replace(e, obj=obj)

    def e_CheckExact(self, e: CheckExact, state: _State) -> ir.Expr:
        obj = self.obj_operand(e.obj, state, "operand of CheckExact")
        self.known_class(e.cls, "CheckExact")
        self.result(e, Type.OBJ)
        self.can_deopt = True       # a wrong type deopts, even if the check is redundant
        return dataclasses.replace(e, obj=obj)

    def e_StrSplit(self, e: StrSplit, state: _State) -> ir.Expr:
        obj = self.obj_operand(e.obj, state, "operand of StrSplit")
        self.result(e, Type.OBJ)
        self.can_deopt = True
        return dataclasses.replace(e, obj=obj)

    def e_ListSize(self, e: ListSize, state: _State) -> ir.Expr:
        obj = self.obj_operand(e.obj, state, "operand of ListSize")
        self.result(e, Type.I64)
        self.can_deopt = True
        return dataclasses.replace(e, obj=obj)

    def e_ListItem(self, e: ListItem, state: _State) -> ir.Expr:
        obj = self.obj_operand(e.obj, state, "operand of ListItem")
        index = self.expr(e.index, state)
        self.slot(index, Type.I64, "index of ListItem")
        self.result(e, Type.OBJ)
        self.can_deopt = True
        return dataclasses.replace(e, obj=obj, index=index)

    def e_StrQuery(self, e: StrQuery, state: _State) -> ir.Expr:
        """#670: a deopt unless `type(obj) is str` (and, for the lengths, unless `len` is the interpreter's own)."""
        if type(e.kind) is not StrQueryKind:
            self.error(UNKNOWN, f"StrQuery kind {e.kind!r} is not a StrQueryKind")
            return e
        length = text = None
        if e.kind in (StrQueryKind.LEN, StrQueryKind.WORDS, StrQueryKind.ITEMS):
            if type(e.length) is not Global or e.length.name != "len" or e.text is not None:
                self.error(TYPE, f"StrQuery {e.kind.value} needs the read of `len`, and no text")
                return e
            length = self.obj_operand(e.length, state, "`len` of StrQuery")
        else:
            if type(e.text) is not Const or type(e.text.value) is not str or e.length is not None:
                self.error(TYPE, f"StrQuery {e.kind.value} needs a str constant, and no `len`")
                return e
            text = self.obj_operand(e.text, state, "text of StrQuery")
        obj = self.obj_operand(e.obj, state, "operand of StrQuery")
        self.result(e, Type.I64 if length is not None else Type.BOOL)
        self.can_deopt = True
        return dataclasses.replace(e, obj=obj, length=length, text=text)

    def e_CheckMethod(self, e: CheckMethod, state: _State) -> ir.Expr:
        """Methods (SPEC N-11, #155): the check is a deopt, like CheckExact, and names a compiled
        method of the class: the callee edge makes a rejected or removed method reject this function
        too (the back end's descriptors are built from the methods that are compiled)."""
        obj = self.obj_operand(e.obj, state, "operand of CheckMethod")
        self.result(e, Type.OBJ)
        self.can_deopt = True
        self.waits.append(f"CheckMethod of {e.cls} (looks the method up in the class dict)")
        self.shared.append(f"the class dict of CheckMethod {e.cls}")
        if self.known_class(e.cls, "CheckMethod"):
            q = f"{e.cls}.{e.method}" if isinstance(e.method, str) else None
            callee = self.sigs.get(q) if q is not None else None
            if callee is None or callee.owner != e.cls:
                self.error(UNRESOLVED, f"CheckMethod names method {e.method!r} of '{e.cls}', which "
                                       f"is not a compiled method of this module")
            else:
                self.callees.add(q)
        return dataclasses.replace(e, obj=obj)

    def e_FieldGet(self, e: FieldGet, state: _State) -> ir.Expr:
        obj = self.obj_operand(e.obj, state, f"object of .{e.field}")
        if self.aot:
            expected = Type.OBJ
            if self.known_field(e.cls, e.field, f"FieldGet .{e.field}"):
                decl = self.classes[e.cls]
                fd = next((f for f in decl.field_decls if f.name == e.field), None)
                if fd is not None:
                    expected = fd.type
            self.result(e, expected)
            return dataclasses.replace(e, obj=obj)
        self.result(e, Type.OBJ)
        if self.known_field(e.cls, e.field, f"FieldGet .{e.field}"):
            self.proved(obj, e.cls, f"FieldGet {e.cls}.{e.field}")
        # a slot read runs no user code: not an effect. Its slow path after a class change (getattr)
        # can, which matters to array functions (#203).
        self.slow_user.append(f"FieldGet .{e.field} (generic getattr after a class change)")
        self.shared.append(f"the field .{e.field}")
        return dataclasses.replace(e, obj=obj)

    def e_New(self, e: New, state: _State) -> ir.Expr:
        if self.aot:
            expected_types: list[Type] = []
            if self.known_class(e.cls, "New"):
                decl = self.classes[e.cls]
                init_sig = self.sigs.get(f"{e.cls}.__init__")
                if init_sig is not None:
                    expected_types = [p.type for p in init_sig.params[1:]]
                else:
                    expected_types = [fd.type for fd in decl.field_decls]
            if not isinstance(e.args, tuple):
                self.error(SHAPE, f"New {e.cls} args {e.args!r} is not a tuple")
                args: tuple[ir.Expr, ...] = ()
            else:
                checked: list[ir.Expr] = []
                for k, a in enumerate(e.args):
                    if k < len(expected_types) and expected_types[k] in ir.ARRAYS:
                        checked.append(self.array_value(a, state))
                    else:
                        checked.append(self.expr(a, state))
                args = tuple(checked)
            self.result(e, Type.OBJ)
            if e.cls in self.classes:
                if len(args) != len(expected_types):
                    self.error(CLASS, f"New of '{e.cls}' has {len(args)} argument(s) for "
                                      f"{len(expected_types)} parameter(s)")
                else:
                    for k, (a, et) in enumerate(zip(args, expected_types)):
                        self.slot(a, et, f"argument {k + 1} of New {e.cls}")
                        init_sig = self.sigs.get(f"{e.cls}.__init__")
                        if et in (Type.DICT, Type.DICT_LIST) and init_sig is not None \
                                and getattr(a, "type", None) is et:
                            self.dict_same(self.kinds_any(a), init_sig.params[k + 1].kinds,
                                           f"argument {k + 1} of New {e.cls}")
            return dataclasses.replace(e, args=args)
        self.slow_user.append(f"New {e.cls} (calls the class after a class change)")
        self.shared.append(f"the class global of New {e.cls}")
        args = self.args(e.args, state, f"New {e.cls}")
        for k, a in enumerate(args):
            self.slot(a, Type.OBJ, f"argument {k + 1} of New {e.cls}")
        self.result(e, Type.OBJ)
        if self.known_class(e.cls, "New"):
            decl = self.classes[e.cls]
            if decl.trivial_init is not True:
                self.error(CLASS, f"New of '{e.cls}', whose __init__ is not trivial (it must be "
                                  f"called as an object)")
            if len(args) != len(decl.fields):
                self.error(CLASS, f"New of '{e.cls}' has {len(args)} argument(s) for "
                                  f"{len(decl.fields)} field(s)")
        return dataclasses.replace(e, args=args)

    # --- tuples and local arrays --------------------------------------------------------------

    def e_Tuple(self, e: Tuple, state: _State) -> ir.Expr:
        if not isinstance(e.elements, tuple):
            self.error(STRUCTURE, "Tuple elements are not a tuple")
            return e
        elements = tuple(self.obj_operand(x, state, f"element {k + 1} of Tuple")
                         for k, x in enumerate(e.elements))
        self.result(e, Type.OBJ)
        return dataclasses.replace(e, elements=elements)

    def e_NewArray(self, e: NewArray, state: _State) -> ir.Expr:
        return self.stray(e, state)

    def e_CopyArray(self, e: CopyArray, state: _State) -> ir.Expr:
        return self.stray(e, state)

    def e_ListDisplay(self, e: ListDisplay, state: _State) -> ir.Expr:
        return self.stray(e, state)

    # --- AOT-only expressions (module docstring "AOT mode") --------------------------------------

    def e_TupleIndex(self, e: TupleIndex, state: _State) -> ir.Expr:
        """`t[i]` of a split tuple: an int index, then elements of the node's type (a scalar or a str)."""
        index = self.int_operand(e.index, state, "index of a tuple")
        if not isinstance(e.elements, tuple) or not e.elements:
            self.error(STRUCTURE, "TupleIndex has a non-empty tuple of elements")
            return e
        elements = tuple(self.expr(x, state) for x in e.elements)
        if e.type not in ir.SCALARS and e.type is not Type.STR:
            self.error(TYPE, f"a tuple element read by index is a scalar or a str, node says "
                             f"{getattr(e.type, 'value', e.type)}")
        else:
            for x in elements:
                self.slot(x, e.type, "an element of an indexed tuple")
        self.result(e, e.type)
        return dataclasses.replace(e, index=index, elements=elements)

    def e_Cond(self, e: Cond, state: _State) -> ir.Expr:
        """`then if cond else orelse`: scalars of the node's type. Each branch is checked under the guard
        facts the test gives, as the branches of an `If` are."""
        cond = self.expr(e.cond, state, cond=True)
        self.slot(cond, Type.BOOL, "condition of a conditional expression")
        entry, base = self.refine, self.facts
        self.facts = {**base, **self.facts_if(cond, True)}
        self.refine, dead = self.narrowed(cond, True)
        self.dead += dead
        then = self.expr(e.then, state)
        self.dead -= dead
        self.facts = {**base, **self.facts_if(cond, False)}
        self.refine = entry
        self.refine, dead = self.narrowed(cond, False)
        self.dead += dead
        orelse = self.expr(e.orelse, state)
        self.dead -= dead
        self.refine, self.facts = entry, base
        if not self.aot and e.type not in (Type.I64, Type.F64, Type.BOOL):
            self.error(TYPE, f"a conditional expression is an int, a float or a bool (#677), node says "
                             f"{getattr(e.type, 'value', e.type)}")
        elif e.type not in ir.SCALARS and e.type not in (Type.STR, Type.STR_OPT, Type.BYTES):
            self.error(TYPE, f"a conditional expression is a scalar, a str or a bytes, node says "
                             f"{getattr(e.type, 'value', e.type)}")
        else:
            self.slot(then, e.type, "the value of a conditional expression")
            self.slot(orelse, e.type, "the else value of a conditional expression")
        return dataclasses.replace(e, cond=cond, then=then, orelse=orelse)

    def e_ArgvInt(self, e: ArgvInt, state: _State) -> ir.Expr:
        index = self.expr(e.index, state)
        self.slot(index, Type.I64, "index of sys.argv")
        self.result(e, Type.I64)
        return dataclasses.replace(e, index=index)

    def e_ArgvLen(self, e: ArgvLen, state: _State) -> ir.Expr:
        self.result(e, Type.I64)
        return e

    def e_FloatToInt(self, e: FloatToInt, state: _State) -> ir.Expr:
        op = self.expr(e.operand, state)
        self.slot(op, Type.F64, "operand of int(float)")
        self.result(e, Type.I64)
        return dataclasses.replace(e, operand=op)

    def e_BoolToInt(self, e: BoolToInt, state: _State) -> ir.Expr:
        op = self.expr(e.operand, state)
        self.slot(op, Type.BOOL, "operand of int(bool)")
        self.result(e, Type.I64)
        return dataclasses.replace(e, operand=op)

    def e_StrToInt(self, e: StrToInt, state: _State) -> ir.Expr:
        if not isinstance(e.text, str):
            self.error(STRUCTURE, f"StrToInt text {e.text!r} is not a str")
        self.result(e, Type.I64)
        return e

    # --- tier S1 (PR-S1a): str nodes ---

    def e_FString(self, e: FString, state: _State) -> ir.Expr:
        """An f-string that is a str value (anywhere but a Print argument, which `s_Print` checks)."""
        if e.type is not Type.STR:
            self.error(TYPE, "an FString outside a Print argument is a str")
        return self.fstring(e, state)

    def str_operand(self, x: ir.Expr, state: _State, what: str, want: Type = Type.STR) -> ir.Expr:
        x = self.expr(x, state)
        self.slot(x, want, what)
        return x

    @staticmethod
    def flavour(t: object) -> Type:
        """The operand type of a str node (tier S2c): BYTES when the node is about bytes, else STR."""
        return Type.BYTES if t is Type.BYTES else Type.STR

    def bytes_operand(self, x: ir.Expr, state: _State, what: str) -> ir.Expr:
        return self.str_operand(x, state, what, Type.BYTES)

    def int_operand(self, x: ir.Expr, state: _State, what: str) -> ir.Expr:
        x = self.expr(x, state)
        self.slot(x, Type.I64, what)
        return x

    def e_StrConcat(self, e: StrConcat, state: _State) -> ir.Expr:
        want = self.flavour(e.type)                      # tier S2c: two bytes give a bytes
        left = self.str_operand(e.left, state, "left operand of str +", want)
        right = self.str_operand(e.right, state, "right operand of str +", want)
        self.result(e, want)
        return dataclasses.replace(e, left=left, right=right)

    def e_StrRepeat(self, e: StrRepeat, state: _State) -> ir.Expr:
        if type(e.count_first) is not bool:
            self.error(TYPE, "StrRepeat `count_first` is not a bool")
        want = self.flavour(e.type)                      # tier S2c: a bytes repeated is a bytes
        if e.count_first:
            count = self.int_operand(e.count, state, "count of str *")
            value = self.str_operand(e.value, state, "str operand of *", want)
        else:
            value = self.str_operand(e.value, state, "str operand of *", want)
            count = self.int_operand(e.count, state, "count of str *")
        self.result(e, want)
        return dataclasses.replace(e, value=value, count=count)

    def e_StrCompare(self, e: StrCompare, state: _State) -> ir.Expr:
        if type(e.op) is not CompareKind:
            self.error(UNKNOWN, f"StrCompare op {e.op!r} is not a CompareKind")
        want = self.flavour(getattr(e.left, "type", None))     # tier S2c: two bytes compare as bytes
        if e.op in (CompareKind.EQ, CompareKind.NE) and want is Type.STR:   # tier S2a: also of a `str | None`
            left, right = self.expr(e.left, state), self.expr(e.right, state)
            for x in (left, right):
                if getattr(x, "type", None) not in (Type.STR, Type.STR_OPT):
                    self.error(TYPE, "a str equality compares two str or `str | None` values")
        else:
            left = self.str_operand(e.left, state, "left operand of a str comparison", want)
            right = self.str_operand(e.right, state, "right operand of a str comparison", want)
        self.result(e, Type.BOOL)
        return dataclasses.replace(e, left=left, right=right)

    def e_StrContains(self, e: StrContains, state: _State) -> ir.Expr:
        if type(e.negate) is not bool:
            self.error(TYPE, "StrContains `negate` is not a bool")
        want = self.flavour(getattr(e.hay, "type", None))      # tier S2c: a bytes in a bytes
        needle = self.str_operand(e.needle, state, "left operand of `in`", want)
        hay = self.str_operand(e.hay, state, "right operand of `in`", want)
        self.result(e, Type.BOOL)
        return dataclasses.replace(e, needle=needle, hay=hay)

    def e_StrLen(self, e: StrLen, state: _State) -> ir.Expr:
        value = self.str_operand(e.value, state, "argument of len()", self.flavour(getattr(e.value, "type", None)))
        self.result(e, Type.I64)
        return dataclasses.replace(e, value=value)

    def e_StrIndex(self, e: StrIndex, state: _State) -> ir.Expr:
        value = self.str_operand(e.value, state, "indexed str")
        index = self.int_operand(e.index, state, "index of a str")
        self.result(e, Type.STR)
        return dataclasses.replace(e, value=value, index=index)

    def e_StrSlice(self, e: StrSlice, state: _State) -> ir.Expr:
        want = self.flavour(e.type)                      # tier S2c: a slice of a bytes is a bytes
        value = self.str_operand(e.value, state, "sliced str", want)
        bounds = [None if b is None else self.int_operand(b, state, "bound of a str slice")
                  for b in (e.start, e.stop, e.step)]
        self.result(e, want)
        return dataclasses.replace(e, value=value, start=bounds[0], stop=bounds[1], step=bounds[2])

    def e_StrOf(self, e: StrOf, state: _State) -> ir.Expr:
        if type(e.repr) is not bool:
            self.error(TYPE, "StrOf `repr` is not a bool")
        value = self.expr(e.value, state)
        if getattr(value, "type", None) not in ir.SCALARS and getattr(value, "type", None) not in (*_AOT_STR_TYPES,
                                                                                                   Type.BYTES):
            self.error(TYPE, "str() and repr() take an i64, f64, bool, str, list[str] or bytes")
        self.result(e, Type.STR)
        return dataclasses.replace(e, value=value)

    # --- tier S2c: bytes ---

    def e_BytesIndex(self, e: BytesIndex, state: _State) -> ir.Expr:
        value = self.bytes_operand(e.value, state, "indexed bytes")
        index = self.int_operand(e.index, state, "index of a bytes")
        self.result(e, Type.I64)
        return dataclasses.replace(e, value=value, index=index)

    def e_RangeIndex(self, e: RangeIndex, state: _State) -> ir.Expr:
        index = self.int_operand(e.index, state, "index of a range object")
        length = self.int_operand(e.length, state, "length of a range object")
        self.result(e, Type.I64)
        return dataclasses.replace(e, index=index, length=length)

    def e_BytesContainsInt(self, e: BytesContainsInt, state: _State) -> ir.Expr:
        if type(e.negate) is not bool:
            self.error(TYPE, "BytesContainsInt `negate` is not a bool")
        needle = self.int_operand(e.needle, state, "left operand of `in` (an int)")
        hay = self.bytes_operand(e.hay, state, "right operand of `in` (a bytes)")
        self.result(e, Type.BOOL)
        return dataclasses.replace(e, needle=needle, hay=hay)

    def e_StrEncode(self, e: StrEncode, state: _State) -> ir.Expr:
        value = self.str_operand(e.value, state, "receiver of str.encode()")
        self.result(e, Type.BYTES)
        return dataclasses.replace(e, value=value)

    def e_BytesDecode(self, e: BytesDecode, state: _State) -> ir.Expr:
        value = self.bytes_operand(e.value, state, "receiver of bytes.decode()")
        self.result(e, Type.STR)
        return dataclasses.replace(e, value=value)

    def e_BytesNew(self, e: BytesNew, state: _State) -> ir.Expr:
        count = self.int_operand(e.count, state, "argument of bytes()")
        self.result(e, Type.BYTES)
        return dataclasses.replace(e, count=count)

    def e_BytesFromList(self, e: BytesFromList, state: _State) -> ir.Expr:
        at = self.list_of(e.array, "bytes", state)
        if at is not Type.I64_ARRAY and at is not None:
            self.error(TYPE, f"bytes() of '{e.array}' ({at.value}): only a list of int")
        self.result(e, Type.BYTES)
        return e

    def e_BytesDisplay(self, e: BytesDisplay, state: _State) -> ir.Expr:
        if not isinstance(e.items, tuple):
            self.error(STRUCTURE, "BytesDisplay items are not a tuple")
            return e
        items = tuple(self.int_operand(x, state, f"item {k + 1} of bytes([...])") for k, x in enumerate(e.items))
        self.result(e, Type.BYTES)
        return dataclasses.replace(e, items=items)

    def e_StrOrd(self, e: StrOrd, state: _State) -> ir.Expr:
        value = self.str_operand(e.value, state, "argument of ord()")
        self.result(e, Type.I64)
        return dataclasses.replace(e, value=value)

    def e_StrChr(self, e: StrChr, state: _State) -> ir.Expr:
        value = self.int_operand(e.value, state, "argument of chr()")
        self.result(e, Type.STR)
        return dataclasses.replace(e, value=value)

    def e_ArgvStr(self, e: ArgvStr, state: _State) -> ir.Expr:
        index = self.int_operand(e.index, state, "index of sys.argv")
        self.result(e, Type.STR)
        return dataclasses.replace(e, index=index)

    def e_StrParseInt(self, e: StrParseInt, state: _State) -> ir.Expr:
        value = self.str_operand(e.value, state, "argument of int()")
        self.result(e, Type.I64)
        return dataclasses.replace(e, value=value)

    def e_StrParseFloat(self, e: StrParseFloat, state: _State) -> ir.Expr:
        value = self.str_operand(e.value, state, "argument of float()")
        self.result(e, Type.F64)
        return dataclasses.replace(e, value=value)

    def e_StrWrite(self, e: StrWrite, state: _State) -> ir.Expr:
        if type(e.err) is not bool:
            self.error(TYPE, "StrWrite `err` is not a bool")
        value = self.str_operand(e.value, state, "argument of write()")
        self.result(e, Type.I64)
        return dataclasses.replace(e, value=value)

    def e_StdinRead(self, e: StdinRead, state: _State) -> ir.Expr:
        if e.what not in ("input", "readline", "read") or (e.prompt is not None and e.what != "input"):
            self.error(TYPE, f"StdinRead of {e.what!r}")
        prompt = None if e.prompt is None else self.str_operand(e.prompt, state, "prompt of input()")
        self.result(e, Type.STR)
        return dataclasses.replace(e, prompt=prompt)

    # tier S1b
    _METHOD_ARGS = {      # name -> the types of its arguments in IR order (None: may be absent / None), the result
        "split": ((Type.STR, Type.I64), Type.STR_LIST), "join": ((Type.STR_LIST,), Type.STR),
        "strip": ((Type.STR,), Type.STR), "lstrip": ((Type.STR,), Type.STR), "rstrip": ((Type.STR,), Type.STR),
        "lower": ((), Type.STR), "upper": ((), Type.STR), "find": ((Type.STR, Type.I64, Type.I64), Type.I64),
        "replace": ((Type.STR, Type.STR, Type.I64), Type.STR), "isalpha": ((), Type.BOOL),
        "isdigit": ((), Type.BOOL), "startswith": (None, Type.BOOL), "endswith": (None, Type.BOOL),
    }

    def e_StrMethod(self, e: StrMethod, state: _State) -> ir.Expr:
        spec = self._METHOD_ARGS.get(e.name)
        recv = self.str_operand(e.recv, state, f"receiver of str.{e.name}")
        if spec is None or not isinstance(e.args, tuple) or type(e.any_of) is not bool:
            self.error(STRUCTURE, f"StrMethod {e.name!r} is not one of the str methods of tier S1")
            return e
        params, result = spec
        if params is None:                  # startswith / endswith: start, end, then at least one prefix
            params = (Type.I64, Type.I64) + (Type.STR,) * max(1, len(e.args) - 2)
            if len(e.args) < 3 or any(a is None for a in e.args[2:]):
                self.error(STRUCTURE, f"str.{e.name} needs a prefix")
        if len(e.args) > len(params):
            self.error(STRUCTURE, f"str.{e.name} takes at most {len(params)} arguments")
        args = []
        order = list(range(len(e.args)))
        if e.name in ("startswith", "endswith"):
            order = order[2:] + order[:2]   # the prefixes are evaluated first
        checked: dict[int, object] = {}
        for i in order:
            a = e.args[i]
            if a is None:
                checked[i] = None
                continue
            x = self.expr(a, state)
            self.slot(x, params[i] if i < len(params) else Type.STR, f"argument {i + 1} of str.{e.name}")
            checked[i] = x
        args = [checked[i] for i in range(len(e.args))]
        if e.name in ("join", "replace") and any(a is None for a in e.args[:1 if e.name == "join" else 2]):
            self.error(STRUCTURE, f"str.{e.name} needs its leading arguments")
        self.result(e, result)
        return dataclasses.replace(e, recv=recv, args=tuple(args))

    def e_StrNarrow(self, e: StrNarrow, state: _State) -> ir.Expr:
        """A `str | None` read the front end proved not None (the proof is checked at run time under
        TP_CHECK_PROVEN, not here)."""
        value = self.expr(e.value, state)
        self.slot(value, Type.STR_OPT, "operand of StrNarrow")
        self.result(e, Type.STR)
        return dataclasses.replace(e, value=value)

    def e_StrListDisplay(self, e: StrListDisplay, state: _State) -> ir.Expr:
        if not isinstance(e.elts, tuple):
            self.error(STRUCTURE, "StrListDisplay elements are a tuple")
            return e
        if e.type is Type.STR_OPT_LIST:                 # tier S2a: str and None items
            elts = tuple(self.expr(x, state) for x in e.elts)
            for x in elts:
                self.slot(x, Type.STR_OPT, "element of a list of str | None")
        else:
            want = Type.BYTES if e.type is Type.BYTES_LIST else Type.STR        # (#443 S2: a list of bytes)
            elts = tuple(self.str_operand(x, state, "element of a list of str", want) for x in e.elts)
        self.result(e, e.type if e.type in _STR_LISTS else Type.STR_LIST)
        return dataclasses.replace(e, elts=elts)

    def e_StrListLen(self, e: StrListLen, state: _State) -> ir.Expr:
        value = self.expr(e.value, state)
        if getattr(value, "type", None) not in (Type.STR_OPT_LIST, Type.BYTES_LIST):     # (#443 S2: list[bytes])
            self.slot(value, Type.STR_LIST, "argument of len()")
        self.result(e, Type.I64)
        return dataclasses.replace(e, value=value)

    def e_StrListIndex(self, e: StrListIndex, state: _State) -> ir.Expr:
        value = self.expr(e.value, state)
        opt = getattr(value, "type", None) is Type.STR_OPT_LIST            # tier S2a: an item may be None
        byt = getattr(value, "type", None) is Type.BYTES_LIST              # #443 S2: a bytes item
        if not opt and not byt:
            self.slot(value, Type.STR_LIST, "indexed list of str")
        index = self.int_operand(e.index, state, "index of a list of str")
        self.result(e, Type.STR_OPT if opt else Type.BYTES if byt else Type.STR)
        return dataclasses.replace(e, value=value, index=index)

    # --- AOT mode, tier S2b: dict[K, V] (ir.py "dict[K, V]") ---

    def e_DictDisplay(self, e: DictDisplay, state: _State) -> ir.Expr:
        if not (isinstance(e.keys, tuple) and isinstance(e.values, tuple) and len(e.keys) == len(e.values)):
            self.error(STRUCTURE, "DictDisplay has two tuples of the same length")
            return e
        kinds = e.kinds if self.good_kinds(e.kinds) and not ir.is_set(e.kinds) else None
        if kinds is None:
            self.error(TYPE, f"DictDisplay has no valid key and value types ({e.kinds!r}; a set is a SetDisplay)")
        keys, values = [], []
        for k, v in zip(e.keys, e.values):          # (k0, v0, k1, v1, ...: CPython's order)
            keys.append(self.dict_key(k, kinds, state, "a key of a dict display", insert=True))
            values.append(self.dict_value(v, kinds, state, "a value of a dict display"))
        self.result(e, Type.DICT)
        return dataclasses.replace(e, keys=tuple(keys), values=tuple(values))

    def e_DictGet(self, e: DictGet, state: _State) -> ir.Expr:
        d, kinds = self.dict_operand(e.dict, state, "the dict read")
        self.no_set(kinds, "DictGet")
        key = self.dict_key(e.key, kinds, state, "the key read", insert=False)
        default = None
        if e.default is not None:
            default = self.dict_value(e.default, kinds, state, "the default of get()")
        if type(e.get) is not bool or (e.default is not None and not e.get):
            self.error(STRUCTURE, "DictGet has a default only as get()")
        if kinds is not None:
            want = ir.dict_vtype(kinds[1])
            if e.get and e.default is None and want is Type.OBJ:
                pass                                 # #443: `C | None` of a dict of instances
            elif e.get and e.default is None:
                if want not in (Type.STR, Type.STR_OPT):
                    self.error(TYPE, "get() without a default of a dict whose values are not str")
                want = Type.STR_OPT
            self.value_cls(e, kinds, "DictGet")
            self.result(e, want)
        return dataclasses.replace(e, dict=d, key=key, default=default)

    def value_cls(self, e: object, kinds: ir.DictKinds, what: str) -> None:
        """#443: `cls` of a read of a dict is the class of the dict's values (None unless they are instances)."""
        if getattr(e, "cls", None) != ir.dict_vcls(kinds):
            self.error(STRUCTURE, f"{what}.cls is {getattr(e, 'cls', None)!r} for a dict of kinds {kinds!r}")

    def e_DictContains(self, e: DictContains, state: _State) -> ir.Expr:
        key = self.expr(e.key, state)                # (the key first, as CPython evaluates `a in b`)
        d, kinds = self.dict_operand(e.dict, state, "the dict searched")
        if kinds is not None:
            self.key_fits(key, kinds[0], "the key searched", insert=False)
        if type(e.negate) is not bool:
            self.error(STRUCTURE, "DictContains.negate is a bool")
        self.result(e, Type.BOOL)
        return dataclasses.replace(e, key=key, dict=d)

    def e_DictLen(self, e: DictLen, state: _State) -> ir.Expr:
        d, _ = self.dict_operand(e.dict, state, "the argument of len()")
        self.result(e, Type.I64)
        return dataclasses.replace(e, dict=d)

    def e_DictPop(self, e: DictPop, state: _State) -> ir.Expr:
        d, kinds = self.dict_operand(e.dict, state, "the dict popped")
        self.no_set(kinds, "DictPop")
        key = self.dict_key(e.key, kinds, state, "the key popped", insert=False)
        default = None if e.default is None else self.dict_value(e.default, kinds, state, "the default of pop()")
        self.effects.append("pops from a dict")
        if kinds is not None:
            self.value_cls(e, kinds, "DictPop")
            self.result(e, ir.dict_vtype(kinds[1]))
        return dataclasses.replace(e, dict=d, key=key, default=default)

    def e_DictSetDefault(self, e: DictSetDefault, state: _State) -> ir.Expr:
        d, kinds = self.dict_operand(e.dict, state, "the dict of setdefault()")
        self.no_set(kinds, "DictSetDefault")
        key = self.dict_key(e.key, kinds, state, "the key of setdefault()", insert=True)
        default = self.dict_value(e.default, kinds, state, "the default of setdefault()")
        self.effects.append("inserts into a dict")
        if kinds is not None:
            self.value_cls(e, kinds, "DictSetDefault")
            self.result(e, ir.dict_vtype(kinds[1]))
        return dataclasses.replace(e, dict=d, key=key, default=default)

    def e_DictCopy(self, e: DictCopy, state: _State) -> ir.Expr:
        d, kinds = self.dict_operand(e.value, state, "the dict copied")
        if not self.good_kinds(e.kinds):
            self.error(TYPE, f"DictCopy has no valid key and value types ({e.kinds!r})")
        else:
            self.dict_same(kinds, e.kinds, "the dict copied")
        self.result(e, Type.DICT)
        return dataclasses.replace(e, value=d)

    def e_DictCompare(self, e: DictCompare, state: _State) -> ir.Expr:
        a, ka = self.dict_operand(e.left, state, "the left operand of a dict comparison")
        b, kb = self.dict_operand(e.right, state, "the right operand of a dict comparison")
        self.dict_same(kb, ka, "the right operand of a dict comparison")
        if ka is not None and ir.dict_has_float(ka):
            self.error(TYPE, "a comparison of dicts of float (CPython tests the values by identity first)")
        if type(e.negate) is not bool:
            self.error(STRUCTURE, "DictCompare.negate is a bool")
        self.result(e, Type.BOOL)
        return dataclasses.replace(e, left=a, right=b)

    def e_DictStr(self, e: DictStr, state: _State) -> ir.Expr:
        if self.aot and getattr(e.value, "type", None) is Type.DICT_LIST:
            d = self.expr(e.value, state)                       # a list of dicts: its list_repr
        else:
            d, kinds = self.dict_operand(e.value, state, "the dict printed")
            self.no_set(kinds, "DictStr (the repr lists the set's table order)")
        self.result(e, Type.STR)
        return dataclasses.replace(e, value=d)

    # --- AOT mode, tier S2b: lists of dicts (DICT_LIST) ---

    def e_ListListDisplay(self, e: ListListDisplay, state: _State) -> ir.Expr:
        if not isinstance(e.rows, tuple):
            self.error(STRUCTURE, "ListListDisplay has a tuple of rows")
            return e
        row = ir.ROW_TYPE.get(e.type)
        if row is None:
            self.error(TYPE, f"ListListDisplay of type {getattr(e.type, 'value', e.type)}")
        for r in e.rows:
            if self.list_of(r, "a row of a list of lists display", state) is not row:
                self.error(TYPE, f"row '{r}' of a {getattr(e.type, 'value', '?')} display is not a "
                                 f"{getattr(row, 'value', '?')}")
        self.result(e, e.type)
        return e

    def e_ListListSlice(self, e: ListListSlice, state: _State) -> ir.Expr:
        if self.list_of(e.src, "a slice", state) is not e.type or e.type not in ir.LIST_LISTS:
            self.error(TYPE, f"a slice of '{e.src}', which is not a list[list[int]]")
        bounds = []
        for b in (e.start, e.stop, e.step):
            if b is None:
                bounds.append(None)
                continue
            v = self.expr(b, state)
            self.slot(v, Type.I64, f"a bound of a slice of '{e.src}'")
            bounds.append(v)
        self.result(e, e.type)
        return dataclasses.replace(e, start=bounds[0], stop=bounds[1], step=bounds[2])

    def e_ListRow(self, e: ListRow, state: _State) -> ir.Expr:
        if not self.arr_here and e.type not in _STR_LISTS:    # (a list[str] row is a value, retained by its name)
            self.error(ESCAPE, f"the row of '{e.array}' is used other than as the value bound to a list name")
        at = self.list_of(e.array, "a row read", state)
        if at not in ir.LIST_LISTS or ir.ROW_TYPE[at] is not e.type:
            self.error(TYPE, f"a row read of '{e.array}' ({getattr(at, 'value', at)}) gives "
                             f"{getattr(e.type, 'value', e.type)}")
        index = self.expr(e.index, state)
        self.slot(index, Type.I64, f"index of a row of '{e.array}'")
        self.result(e, e.type)
        return dataclasses.replace(e, index=index)

    def e_DictListDisplay(self, e: DictListDisplay, state: _State) -> ir.Expr:
        if not isinstance(e.elements, tuple):
            self.error(STRUCTURE, "DictListDisplay has a tuple of elements")
            return e
        if not self.good_kinds(e.kinds):
            self.error(TYPE, f"DictListDisplay has no valid key and value types ({e.kinds!r})")
        elements = []
        for x in e.elements:
            v, kinds = self.dict_operand(x, state, "an item of a list of dicts")
            if self.good_kinds(e.kinds):
                self.dict_same(kinds, e.kinds, "an item of a list of dicts")
            elements.append(v)
        self.result(e, Type.DICT_LIST)
        return dataclasses.replace(e, elements=tuple(elements))

    def e_DictListLen(self, e: DictListLen, state: _State) -> ir.Expr:
        value = self.expr(e.value, state)
        if getattr(value, "type", None) not in ir.LIST_LISTS:     # (tier S2c: the same count of a list of lists)
            self.slot(value, Type.DICT_LIST, "argument of len()")
        self.result(e, Type.I64)
        return dataclasses.replace(e, value=value)

    def e_DictListIndex(self, e: DictListIndex, state: _State) -> ir.Expr:
        value = self.expr(e.value, state)
        self.slot(value, Type.DICT_LIST, "indexed list of dicts")
        idx = self.expr(e.index, state)
        self.slot(idx, Type.I64, "index of a list of dicts")
        self.result(e, Type.DICT)
        return dataclasses.replace(e, value=value, index=idx)

    def s_DictListStore(self, s: DictListStore, state: _State):
        at = self.list_changed(s.array, "store", state)
        if at is not None and at is not Type.DICT_LIST:
            self.error(TYPE, f"DictListStore into '{s.array}' ({at.value})")
        value = self.list_item(s.value, at, "a store", s.array, state)
        idx = self.expr(s.index, state)
        self.slot(idx, Type.I64, f"index of a store into '{s.array}'")
        return dataclasses.replace(s, index=idx, value=value), state

    def s_ForDictList(self, s: ForDictList, state: _State):
        """`for var in value` over a list of dicts: as ForObjList, `var` a DICT local of the list's kinds."""
        value = self.expr(s.value, state)
        kinds = None
        if getattr(value, "type", None) is not Type.DICT_LIST:
            self.error(TYPE, "ForDictList iterates a list of dicts")
        else:
            kinds = self.list_kinds(value)
        var = s.var
        if not isinstance(var, str):
            self.error(TYPE, f"ForDictList target {var!r} is not a name")
        elif kinds is not None:
            self.bound_var(var, kinds, "ForDictList")
        for outer in self.loops:
            if outer.var == var:
                self.error(STRUCTURE, f"loop variable '{var}' is assigned in its loop body (by an inner loop)")
        loop = _Loop(None, None)
        self.loops.append(loop)
        head = self.loop_facts(s.body, (var,))
        self.facts = dict(head)
        killed = _assigned_names(s.body) | {var}
        head_refine = {k: v for k, v in self.refine.items() if k not in killed}
        self.refine = head_refine
        body, _ = self.block(s.body, None if state is None else state | {var})
        self.loops.pop()
        self.refine = dict(head_refine)
        self.facts = dict(head)
        after: _State = state
        for br in loop.breaks:
            after = _meet(after, br)
        return dataclasses.replace(s, value=value, body=body), after

    def s_DictStore(self, s: DictStore, state: _State):
        d, kinds = self.dict_operand(s.dict, state, "the dict stored into")
        self.no_set(kinds, "DictStore")
        value = self.dict_value(s.value, kinds, state, "the value stored into a dict")
        key = self.dict_key(s.key, kinds, state, "the key stored", insert=True)
        self.effects.append("stores into a dict")
        return dataclasses.replace(s, dict=d, key=key, value=value), state

    def s_DictDelete(self, s: DictDelete, state: _State):
        d, kinds = self.dict_operand(s.dict, state, "the dict deleted from")
        self.no_set(kinds, "DictDelete")
        key = self.dict_key(s.key, kinds, state, "the key deleted", insert=False)
        self.effects.append("deletes from a dict")
        return dataclasses.replace(s, dict=d, key=key), state

    def s_DictUpdate(self, s: DictUpdate, state: _State):
        d, kinds = self.dict_operand(s.dict, state, "the dict updated")
        other, ko = self.dict_operand(s.other, state, "the argument of update()")
        self.dict_same(ko, kinds, "the argument of update()")
        self.effects.append("updates a dict")
        return dataclasses.replace(s, dict=d, other=other), state

    def s_DictClear(self, s: DictClear, state: _State):
        d, _ = self.dict_operand(s.dict, state, "the dict cleared")
        self.effects.append("clears a dict")
        return dataclasses.replace(s, dict=d), state

    def s_DictPopItem(self, s: DictPopItem, state: _State):
        """`k, v = d.popitem()` (or no names): the variables declared locals of the dict's key and value types, assigned
        after the dict is evaluated (no interval of their own, as an Unpack target)."""
        d, kinds = self.dict_operand(s.dict, state, "the dict of popitem()")
        self.no_set(kinds, "DictPopItem")
        if not self.good_kinds(s.kinds):
            self.error(TYPE, f"DictPopItem has no valid key and value types ({s.kinds!r})")
        else:
            self.dict_same(kinds, s.kinds, "the dict of popitem()")
        bound = ir.dict_bound(s)
        names = [v for v, _ in bound]
        if (s.key_var is None) != (s.value_var is None) or len(set(names)) != len(names) \
                or not all(isinstance(v, str) for v in names) or not self.key_names_fit(s.key_var, s.kinds):
            self.error(STRUCTURE, "DictPopItem binds no name, or a key (a name per element of a tuple key) and a value "
                                  "to distinct names")
            names, bound = [], []
        if self.good_kinds(s.kinds):
            for var, want in bound:
                self.bound_var(var, want, "DictPopItem")
        for var in names:
            if var in self.entry:
                self.error(STRUCTURE, f"entry global '{var}' is assigned by popitem()")
            for loop in self.loops:
                if loop.var == var:
                    self.error(STRUCTURE, f"loop variable '{var}' is assigned in its loop body")
            self.refine.pop(var, None)
            self.facts.pop(var, None)
        self.effects.append("pops an item of a dict")
        return dataclasses.replace(s, dict=d), (None if state is None else state | set(names))

    def s_ForDict(self, s: ForDict, state: _State):
        """`for k in d` / `for v in d.values()` / `for k, v in d.items()`: as ForStr, the variables declared locals of
        the dict's key and value types; zero iterations leave them as they were."""
        value, kinds = self.dict_operand(s.value, state, "the iterable of ForDict")
        if s.sorted_after:
            # (#695: `sorted(s)`: the loop may do nothing but append what it binds, so only the list sees the order)
            own = {v for v, _ in ir.dict_bound(s)}
            if not s.body or not all(type(x) is ListAppend and type(x.value) is Local and x.value.name in own
                                     for x in s.body):
                self.error(STRUCTURE, "ForDict in a set's order does more than append its item to a list")
        else:
            self.no_set(kinds, "ForDict (a loop in the order of the set's table)")
        if not self.good_kinds(s.kinds):
            self.error(TYPE, f"ForDict has no valid key and value types ({s.kinds!r})")
            kinds = None
        else:
            self.dict_same(kinds, s.kinds, "the iterable of ForDict")
            kinds = s.kinds
        bound = ir.dict_bound(s)
        names = [v for v, _ in bound]
        if not names or len(set(names)) != len(names) or not all(isinstance(v, str) for v in names) \
                or not self.key_names_fit(s.key_var, s.kinds):
            self.error(STRUCTURE, "ForDict binds a key (a name per element of a tuple key), a value or both, to "
                                  "distinct names")
            names = [v for v in names if isinstance(v, str)]
        if kinds is not None:
            for var, want in bound:
                if isinstance(var, str):
                    self.bound_var(var, want, "ForDict")
        for var in names:
            if var in self.entry:
                self.error(STRUCTURE, f"entry global '{var}' is assigned by the loop")
            for outer in self.loops:
                if outer.var == var:
                    self.error(STRUCTURE, f"loop variable '{var}' is assigned in its loop body (by an inner loop)")
        loop = _Loop(None, None)
        self.loops.append(loop)
        head = self.loop_facts(s.body, tuple(names))
        self.facts = dict(head)
        killed = _assigned_names(s.body) | set(names)
        head_refine = {k: v for k, v in self.refine.items() if k not in killed}
        self.refine = head_refine
        body, _ = self.block(s.body, None if state is None else state | set(names))
        self.loops.pop()
        self.refine = dict(head_refine)
        self.facts = dict(head)
        after: _State = state
        for br in loop.breaks:
            after = _meet(after, br)
        return dataclasses.replace(s, value=value, body=body), after

    # --- AOT mode, tier S2a: lists of class instances (OBJ_LIST) ---

    def e_ObjListDisplay(self, e: ObjListDisplay, state: _State) -> ir.Expr:
        if not self.aot or not isinstance(e.elements, tuple):
            self.error(UNKNOWN, "ObjListDisplay is an AOT-mode node with a tuple of elements")
            return e
        self.known_class(e.cls, "ObjListDisplay")
        elements = tuple(self.expr(x, state) for x in e.elements)
        for k, x in enumerate(elements):
            if getattr(x, "type", None) is not Type.OBJ:
                self.error(TYPE, f"element {k + 1} of a list of {e.cls} is not an instance")
        self.result(e, Type.OBJ_LIST)
        return dataclasses.replace(e, elements=elements)

    def e_ObjListLen(self, e: ObjListLen, state: _State) -> ir.Expr:
        value = self.expr(e.value, state)
        self.slot(value, Type.OBJ_LIST, "argument of len()")
        self.result(e, Type.I64)
        return dataclasses.replace(e, value=value)

    def e_ObjListIndex(self, e: ObjListIndex, state: _State) -> ir.Expr:
        value = self.expr(e.value, state)
        self.slot(value, Type.OBJ_LIST, "indexed list of class instances")
        idx = self.expr(e.index, state)
        self.slot(idx, Type.I64, "index of a list of class instances")
        self.known_class(e.cls, "ObjListIndex")
        self.result(e, Type.OBJ)
        return dataclasses.replace(e, value=value, index=idx)

    def s_ObjListStore(self, s: ObjListStore, state: _State):
        at = self.list_changed(s.array, "store", state)
        if at is not None and at not in (Type.OBJ_LIST, *ir.LIST_LISTS):
            self.error(TYPE, f"ObjListStore into '{s.array}' ({at.value})")
        if at in ir.LIST_LISTS:                         # tier S2c: a row, a list name the list shares
            value = self.list_item(s.value, at, "store", s.array, state)
        else:
            value = self.expr(s.value, state)
            if getattr(value, "type", None) is not Type.OBJ:
                self.error(TYPE, f"value stored into '{s.array}' is not an instance")
        idx = self.expr(s.index, state)
        self.slot(idx, Type.I64, f"index of a store into '{s.array}'")
        return dataclasses.replace(s, index=idx, value=value), state

    def s_StrListStore(self, s: StrListStore, state: _State):
        at = self.list_changed(s.array, "store", state)
        if at is not None and at not in _STR_LISTS:
            self.error(TYPE, f"StrListStore into '{s.array}' ({at.value})")
        value = self.expr(s.value, state)
        self.slot(value, Type.STR_OPT if at is Type.STR_OPT_LIST else Type.BYTES if at is Type.BYTES_LIST else Type.STR,
                  f"value stored into '{s.array}'")      # (#443 T1d: a bytes item of a list[bytes])
        idx = self.expr(s.index, state)
        self.slot(idx, Type.I64, f"index of a store into '{s.array}'")
        return dataclasses.replace(s, index=idx, value=value), state

    def s_ForObjList(self, s: ForObjList, state: _State):
        """`for var in value` over a list of class instances: as ForStr, `var` an OBJ local."""
        value = self.expr(s.value, state)
        if getattr(value, "type", None) is not Type.OBJ_LIST:
            self.error(TYPE, "ForObjList iterates a list of class instances")
        var = s.var
        if not isinstance(var, str) or self.scalars.get(var) is not Type.OBJ:
            self.error(TYPE, f"ForObjList target {var!r} must be a declared object local")
        for outer in self.loops:
            if outer.var == var:
                self.error(STRUCTURE, f"loop variable '{var}' is assigned in its loop body (by an inner loop)")
        loop = _Loop(None, None)
        self.loops.append(loop)
        head = self.loop_facts(s.body, (var,))
        self.facts = dict(head)
        killed = _assigned_names(s.body) | {var}
        head_refine = {k: v for k, v in self.refine.items() if k not in killed}
        self.refine = head_refine
        body, _ = self.block(s.body, None if state is None else state | {var})
        self.loops.pop()
        self.refine = dict(head_refine)
        self.facts = dict(head)
        after: _State = state
        for br in loop.breaks:
            after = _meet(after, br)
        return dataclasses.replace(s, value=value, body=body), after

    def s_ForStr(self, s: ForStr, state: _State):
        """`for var in value` over a str (AOT mode): `var` is a declared str local; zero iterations leave it as it
        was, so the state after the loop is the entry state met with every break state."""
        value = self.expr(s.value, state)
        vt = getattr(value, "type", None)
        if vt not in (Type.STR, *_STR_LISTS):
            self.error(TYPE, "ForStr iterates a str or a list of str")
        var = s.var
        want = Type.STR_OPT if vt is Type.STR_OPT_LIST else Type.BYTES if vt is Type.BYTES_LIST else Type.STR  # (S2a, #443)
        if not isinstance(var, str) or self.scalars.get(var) is not want:
            self.error(TYPE, f"ForStr target {var!r} must be a declared {want.value} local")
        if var in self.entry:
            self.error(STRUCTURE, f"entry global '{var}' is assigned by the loop")
        for outer in self.loops:
            if outer.var == var:
                self.error(STRUCTURE, f"loop variable '{var}' is assigned in its loop body (by an inner loop)")
        loop = _Loop(None, None)
        self.loops.append(loop)
        head = self.loop_facts(s.body, (var,))
        self.facts = dict(head)
        killed = _assigned_names(s.body) | {var}
        head_refine = {k: v for k, v in self.refine.items() if k not in killed}
        self.refine = head_refine
        body, _ = self.block(s.body, None if state is None else state | {var})
        self.loops.pop()
        self.refine = dict(head_refine)
        self.facts = dict(head)
        after: _State = state
        for br in loop.breaks:
            after = _meet(after, br)
        return dataclasses.replace(s, value=value, body=body), after

    def e_ExternCall(self, e: ExternCall, state: _State) -> ir.Expr:
        params = tuple(self.fn.params)
        if not (len(self.fn.body) == 1 and type(self.fn.body[0]) is ir.Return and self.fn.body[0].value is e
                and len(e.args) == len(params)
                and all(type(a) is Local and type(p) in (ir.Param, ir.ArrayParam) and a.name == p.name for a, p in zip(e.args, params))):
            self.error(UNKNOWN, "ExternCall is not the one statement of its function, with its parameters in order")
        if self.fn.pure:
            self.error(UNKNOWN, "ExternCall in a function that is marked pure")
        args = tuple(self.array_value(a, state) if a.type in ir.ARRAYS else self.expr(a, state) for a in e.args)
        for a in args:
            if a.type not in ir.EXTERN_TYPES:
                self.error(TYPE, f"argument of ExternCall is {a.type.value}")
        if e.type not in ir.EXTERN_TYPES or e.type is not self.fn.returns:
            self.error(TYPE, f"ExternCall gives {getattr(e.type, 'value', e.type)}")
        if (e.free is None) is not (e.type in (Type.I64, Type.F64, Type.BOOL)):
            self.error(UNKNOWN, "ExternCall names a `free` exactly when its result is memory of the library")
        if not set(e.raises) <= set(RAISES) or (e.raises and e.last_error is None):
            self.error(UNKNOWN, "ExternCall raises a class that a library cannot name, or has no `last_error`")
        if e.kinds and (len(e.kinds) != len(args) + 1 or any(k not in "-h" + "v" * (i == len(args)) or (k != "-" and t is not Type.I64)
                        for i, (k, t) in enumerate(zip(e.kinds, (*(a.type for a in args), e.type))))):
            self.error(UNKNOWN, "ExternCall has kinds that do not fit its arguments and its result")
        self.result(e, e.type)
        return dataclasses.replace(e, args=args)

    def e_TimeCall(self, e: TimeCall, state: _State) -> ir.Expr:
        if type(e.func) is not TimeFunc:
            self.error(UNKNOWN, f"TimeCall func {e.func!r} is not a TimeFunc")
        self.result(e, Type.F64)
        return e

    def s_TimeSleep(self, s: TimeSleep, state: _State):
        secs = self.expr(s.seconds, state)
        self.slot(secs, Type.F64, "argument of time.sleep")
        return dataclasses.replace(s, seconds=secs), state

    def s_Try(self, s: Try, state: _State):
        """Tier S3b: the body may stop anywhere, so a handler starts from the state at the head of the `try` (what the
        body assigned is not known to be assigned) with the guard facts of the names nothing in the statement assigns;
        the state after is the meet of the end of the body and its `else` and the ends of the handlers."""
        handlers = s.handlers
        final = s.final
        if not (isinstance(handlers, tuple) and (handlers or final) and all(type(h) is Handler for h in handlers)
                and isinstance(final, tuple)):
            self.error(STRUCTURE, "a Try needs a non-empty tuple of Handler or a finally block")
            return s, state
        killed = _assigned_names(s.body) | _assigned_names(s.orelse) | _assigned_names(final)
        for h in handlers:
            killed |= _assigned_names(h.body)
        base_facts, base_refine = self.facts, self.refine
        body, st = self.block(s.body, state)
        orelse, st_else = self.block(s.orelse, st)
        ends: _State = st_else
        out = []
        for h in handlers:
            ranges = h.ranges
            if not (isinstance(ranges, tuple) and ranges and all(
                    isinstance(r, tuple) and len(r) == 2 and all(type(x) is int for x in r) and r[0] >= 1 and r[1] >= 1
                    and r[0] + r[1] - 1 <= aotexc.max_id() for r in ranges)):
                self.error(STRUCTURE, f"Handler ranges {ranges!r} are not (class id, size) pairs of the class table")
            self.facts = {k: v for k, v in base_facts.items() if k not in killed}
            self.refine = {k: v for k, v in base_refine.items() if k not in killed}
            hb, sh = self.block(h.body, state)
            ends = _meet(ends, sh)
            out.append(dataclasses.replace(h, body=hb))
        self.facts = {k: v for k, v in base_facts.items() if k not in killed}
        self.refine = {k: v for k, v in base_refine.items() if k not in killed}
        if final:
            # tier S3c: the `finally` block runs after the body stopped anywhere, so it starts from the state at the head of
            # the `try`; what it assigns is assigned afterwards, and a block that cannot end ends the statement
            fb, sf = self.block(final, state)
            if sf is None:
                ends = None
            elif ends is not None and state is not None:
                ends = ends | (sf - state)
            return dataclasses.replace(s, body=body, handlers=tuple(out), orelse=orelse, final=fb), ends
        return dataclasses.replace(s, body=body, handlers=tuple(out), orelse=orelse), ends

    def s_ExcBind(self, s: ExcBind, state: _State):
        names = []
        for name, want in ((s.text, Type.STR), (s.cls, Type.I64), (s.argk, Type.I64), (s.rtext, Type.STR),
                           (s.repr, Type.STR), (s.name, Type.STR)):
            if name is None:
                continue
            if self.scalars.get(name) is not want:
                self.error(TYPE, f"ExcBind target '{name}' must be a declared {want.value} local")
            self.refine.pop(name, None)
            self.facts.pop(name, None)
            names.append(name)
        if s.text is None or s.cls is None or s.argk is None or s.rtext is None:
            self.error(STRUCTURE, "ExcBind needs the text, class and argument kind locals")
        return s, (None if state is None else state | set(names))

    def s_Reraise(self, s: Reraise, state: _State):
        for name, want in ((s.text, Type.STR), (s.cls, Type.I64), (s.argk, Type.I64), (s.rtext, Type.STR)):
            if self.scalars.get(name) is not want:
                self.error(TYPE, f"Reraise of '{name}', which is not a declared {want.value} local")
            elif state is not None and name not in state:
                self.error(STRUCTURE, f"Reraise reads '{name}' before it is assigned")
        if s.obj is not None and state is not None and s.obj not in state:
            self.error(STRUCTURE, f"Reraise reads '{s.obj}' before it is assigned")
        return s, None

    def e_ExcObj(self, e: ExcObj, state: _State) -> ir.Expr:
        if not self.known_class(e.cls, "ExcObj") or not self.classes[e.cls].is_exc:
            self.error(CLASS, f"ExcObj of '{e.cls}', which is not an exception class")
        self.result(e, Type.OBJ)
        return e

    def s_Raise(self, s: Raise, state: _State):
        if s.obj is not None:               # tier S3d: `raise E(...)` of a user exception class
            obj = self.expr(s.obj, state)
            if self.known_class(s.kind, "Raise") and not self.classes[s.kind].is_exc:
                self.error(CLASS, f"Raise of '{s.kind}', which is not an exception class")
            if getattr(obj, "type", None) is not Type.OBJ:
                self.error(TYPE, f"the object of raise {s.kind} is a {getattr(obj, 'type', None)}")
            return dataclasses.replace(s, obj=obj), None
        if s.kind not in RAISE_KINDS:
            self.error(TYPE, f"Raise of {s.kind!r}: the AOT runtime raises only {', '.join(sorted(RAISE_KINDS))}")
        if s.value is not None:             # tier S3a: the program's `raise C(arg)`
            value = self.expr(s.value, state)
            want = (Type.STR, Type.I64, Type.F64, Type.BOOL) if s.kind == "KeyError" else (Type.STR,)
            if getattr(value, "type", None) not in want:
                self.error(TYPE, f"the argument of raise {s.kind} is a {getattr(value, 'type', None)}")
            s = dataclasses.replace(s, value=value)
        return s, None                      # the path ends here (a function may end in a raise)

    def s_SysExit(self, s: SysExit, state: _State):
        if s.code is None:
            return s, state
        code = self.expr(s.code, state)
        self.slot(code, Type.STR if getattr(code, "type", None) is Type.STR and self.aot else Type.I64,
                  "argument of sys.exit")
        return dataclasses.replace(s, code=code), state

    def stray(self, e: NewArray | CopyArray, state: _State) -> ir.Expr:
        self.error(ESCAPE, f"{type(e).__name__} is only legal as the value of an Assign to a local "
                           f"array")
        return e

    def allocation(self, e: NewArray | CopyArray, target: str, state: _State) -> ir.Expr:
        """`e` is the value of `Assign(target, e)`. Checks the operands, and that the node's type
        is an array type equal to the target's declared one."""
        name = type(e).__name__
        want = self.larrays.get(target)
        if not isinstance(e.type, Type) or e.type not in ir.ARRAYS:
            self.error(TYPE, f"{name} gives an array, node says "
                             f"{getattr(e.type, 'value', e.type)}")
        elif want is not None and e.type is not want:
            self.error(TYPE, f"{name} gives {e.type.value} but local array '{target}' is "
                             f"{want.value}")
        element = _ELEMENT.get(e.type)
        if isinstance(e, ir.LIST_MAKERS):
            return self.list_make(e, state)
        if type(e) is ExternCall:
            return self.e_ExternCall(e, state)
        if type(e) is ListDisplay:
            if not (isinstance(e.elements, tuple) and e.elements):
                self.error(STRUCTURE, "ListDisplay has no elements")
                return e
            elements = tuple(self.expr(x, state) for x in e.elements)
            for k, x in enumerate(elements):
                if element is not None:
                    self.slot(x, element, f"element {k + 1} of ListDisplay")
            return dataclasses.replace(e, elements=elements)
        if type(e) is CopyArray:
            src = self.arrays.get(e.src) or self.larrays.get(e.src)
            if not isinstance(e.src, str) or src is None:
                self.error(ARRAY_USE, f"CopyArray of '{e.src}', which is not an array")
            elif e.src in self.buffers:
                self.error(BUFFER, f"CopyArray of buffer array '{e.src}': a buffer array is never "
                                   "copied)")
            elif self.direct and e.src in self.arrays:
                self.error(ARRAY_DIRECT, f"CopyArray of list parameter '{e.src}' in a function that reads "
                                         "its three or more lists element by element (#255)")
            else:
                self.array(e.src, "copy", state)
                if src is not e.type:
                    self.error(TYPE, f"CopyArray of {src.value} '{e.src}' gives {e.type.value}")
            return e
        length = self.expr(e.length, state)
        self.slot(length, Type.I64, "length of NewArray")
        fill = e.fill
        if type(e.iota) is not bool:
            self.error(TYPE, f"NewArray `iota` {e.iota!r} is not a bool")
        elif e.iota:
            if e.type is not Type.I64_ARRAY:
                self.error(TYPE, "NewArray iota is only for i64 arrays")
            if fill is not None:
                self.error(TYPE, "NewArray iota takes no fill")
        elif fill is None:
            self.error(TYPE, "NewArray needs a fill unless it is iota")
        if fill is not None:
            fill = self.expr(fill, state)
            if element is not None:
                self.slot(fill, element, "fill of NewArray")
        start, step = e.start, e.step
        if (start is None) != (step is None) or (start is not None and not e.iota):
            self.error(TYPE, "NewArray start and step come together, and only with iota")
        if start is not None:
            start, step = self.expr(start, state), self.expr(step, state)
            self.slot(start, Type.I64, "start of NewArray")
            self.slot(step, Type.I64, "step of NewArray")
        return dataclasses.replace(e, length=length, fill=fill, start=start, step=step)

    def length_of(self, e: NewArray | CopyArray) -> tuple[int, int]:
        """The interval of the length of the array `e` creates (the operands are checked)."""
        if type(e) is CopyArray:
            return self.len_interval(e.src)
        if type(e) is ListDisplay:
            return (len(e.elements), len(e.elements))
        if isinstance(e, ir.LIST_MAKERS):
            return (0, _LEN_MAX)                 # tier S2a: a + b, a * n, a[i:j] (no length proved)
        if getattr(e.length, "type", None) is not Type.I64:
            return (0, _LEN_MAX)
        lo, hi = self.interval(e.length)
        return (min(max(lo, 0), _LEN_MAX), min(max(hi, 0), _LEN_MAX))

    # --- statements ---------------------------------------------------------------------------

    def block(self, body: object, state: _State) -> tuple[tuple[ir.Stmt, ...], _State]:
        if not isinstance(body, tuple):
            self.error(STRUCTURE, "a statement block is not a tuple")
            return (), state
        out = []
        for s in body:
            s2, state = self.stmt(s, state)
            out.append(s2)
        return tuple(out), state

    def stmt(self, s: object, state: _State) -> tuple[ir.Stmt, _State]:
        cls = type(s)
        # #663: the extension mode raises a builtin's fixed error too (`min()` of an empty iterable), nothing else
        ext_raise = cls is Raise and s.obj is None and s.value is None and s.kind in _EXT_RAISE_KINDS  # type: ignore[attr-defined]
        if cls not in _STMTS and not (self.aot and cls in _AOT_STMTS) and not ext_raise:
            self.error(UNKNOWN, f"statement node {cls.__name__} is not defined by ir")
            return s, state  # type: ignore[return-value]
        if self.aot and state and cls is not If and (hasattr(s, "body") or hasattr(s, "handlers")) \
                and any(type(x) is tuple for x in state):
            # a loop comes back to its head, and a handler runs from any point of the body: a pair holds there only if the
            # flag was not set on the way (a loop is left right after its own flag is set)
            every, loose = _broke_flags(s)
            gone = every if cls is Try else loose
            state = frozenset(x for x in state if type(x) is not tuple or x[0] not in gone)
        return getattr(self, "s_" + cls.__name__)(s, state)

    def s_Assign(self, s: Assign, state: _State):
        target = s.target
        alloc = type(s.value) in (NewArray, CopyArray) or (self.aot and type(s.value) is ListDisplay) \
            or (self.aot and isinstance(s.value, ir.LIST_MAKERS) and s.value.type in ir.ARRAYS)
        if alloc:
            if target in self.larrays:
                value = self.allocation(s.value, target, state)
                if self.assigns.get(target) == 1:
                    self.lens[target] = self.length_of(value)
            else:
                value = self.allocation(s.value, target, state)
                self.error(ESCAPE, f"{type(s.value).__name__} is assigned to '{target}', which is "
                                   f"not a local array")
        elif self.aot and target in self.larrays:
            # AOT mode: also another list's name (both names then mean the one list) or a call that
            # returns a list
            value = self.array_value(s.value, state)
            if type(value) not in (Local, Call, FieldGet, ListRow) \
                    and not (type(value) is ListPop and self.scalars.get(value.array) in ir.LIST_LISTS):
                self.error(ESCAPE, f"local array '{target}' may be assigned a creation, a list name, a call or a field, "
                                   f"not {type(value).__name__}")
            elif getattr(value, "type", None) is not self.larrays[target]:
                self.error(TYPE, f"local array '{target}' is {self.larrays[target].value} but is assigned "
                                 f"{getattr(getattr(value, 'type', None), 'value', '?')}")
        else:
            value = self.expr(s.value, state)
            if target in self.larrays:
                self.error(TYPE, f"local array '{target}' may only be assigned NewArray or "
                                 f"CopyArray")
            if self.aot and getattr(value, "type", None) in ir.ARRAYS:
                self.error(TYPE, f"a list is assigned to '{target}', which is not a list local")
        if target in self.larrays:
            pass
        elif target in self.arrays:
            self.error(ARRAY_USE, f"assignment to array parameter '{target}'")
        elif target not in self.scalars:
            self.error(TYPE, f"assignment to undeclared local '{target}'")
        elif not alloc:
            self.slot(value, self.scalars[target], f"assignment to '{target}'")
            if self.aot and self.scalars[target] in (Type.DICT, Type.DICT_LIST) \
                    and getattr(value, "type", None) is self.scalars[target]:
                self.dict_same(self.kinds_any(value), self.fn.dict_kinds.get(target), f"assignment to '{target}'",
                               value.view if isinstance(value, DictView) else None)
            if getattr(value, "type", None) is Type.NONE:
                self.error(TYPE, f"None assigned to '{target}'")
        if target in self.entry:
            self.error(STRUCTURE, f"entry global '{target}' is assigned in the body")
        if (target in self.eligible and not alloc and not self.dead
                and getattr(value, "type", None) is Type.I64):
            self.bottom = False
            iv = self.interval(value)
            if not self.bottom:
                self.contrib[target] = _join_interval(self.contrib.get(target), iv)
            self.bottom = False
        self.refine.pop(target, None)         # a guard on `target` ends at its assignment
        proved = None if alloc else self.exact_of(value)
        if proved is not None:
            self.facts[target] = proved
        else:
            self.facts.pop(target, None)
        for loop in self.loops:
            if loop.var == target:
                self.error(STRUCTURE, f"loop variable '{target}' is assigned in its loop body")
        if self.aot and state is not None and target.startswith(loopelse.PREFIX):
            state = frozenset(x for x in state if type(x) is not tuple or x[0] != target)
            if type(value) is Const:
                names = {x for x in state if type(x) is str} if value.value else {*self.scalars, *self.larrays}
                state |= {(target, n) for n in names}                   # type: ignore[arg-type]
        return dataclasses.replace(s, value=value), (None if state is None else state | {target})

    def s_StoreIndex(self, s: StoreIndex, state: _State):
        idx, element, proven = self.index(s.array, s.index, state, "store")
        if self.direct and s.array in self.arrays and s.array not in self.buffers:
            proven = False      # #255 (d2): the length can change between two accesses
        value = self.expr(s.value, state)
        if element is not None:
            self.slot(value, element, f"value stored into '{s.array}'")
        if s.array not in self.larrays:     # a local array is the function's own: not an effect
            self.stored.add(s.array)
            self.effects.append(f"stores into '{s.array}'")
        self.sound_record(s, proven)
        self.index_fact(s.index)
        return dataclasses.replace(s, index=idx, value=value, proven=proven), state

    def index_fact(self, index: object) -> None:
        """The sound re-proof (AOT mode): the store `a[index] = v` has completed, so `index` was inside
        [-len(a), len(a) - 1], and a length is at most `_LEN_MAX`. Where `index` is a local, or a local plus or minus a
        constant, that bounds the local until it is assigned again (a guard fact, as a comparison gives one): `r - 1`
        after `count[r - 1] = r` cannot leave 64 bits, whatever `r` was. It says nothing about the list afterwards."""
        if self.sound is None:
            return
        name, off = None, 0
        if type(index) is Local and index.type is Type.I64:
            name = index.name
        elif type(index) is BinOp and index.op in (BinOpKind.ADD, BinOpKind.SUB) and type(index.left) is Local \
                and index.left.type is Type.I64 and type(index.right) is Const and type(index.right.value) is int \
                and abs(index.right.value) <= 2 ** 32:
            name = index.left.name
            off = index.right.value if index.op is BinOpKind.ADD else -index.right.value
        if name is not None:
            # a new dict: the one in `self.refine` may be the saved state of an enclosing statement (a `try` hands it to
            # its handlers, where this store may not have completed)
            self.refine = dict(self.refine)
            _narrow(self.refine, name, (-_LEN_MAX - off, _LEN_MAX - 1 - off))

    # --- AOT mode, tier S2a: lists that change length (ir.ListAppend ...) ---

    def list_of(self, array: str, node: str, state: _State) -> Type | None:
        """The list type of `array`: an array (list[float] / list[int]) or a list[str] local or parameter."""
        if array in self.arrays or array in self.larrays:
            return self.array(array, node, state)
        if self.scalars.get(array) in (*_STR_LISTS, Type.OBJ_LIST, Type.DICT_LIST, *ir.LIST_LISTS):
            if state is not None and array not in state:
                self.error(DA, f"list '{array}' may be used ({node}) before it is assigned")
            return self.scalars[array]
        self.error(ARRAY_USE, f"{node} of '{array}', which is not a list")
        return None

    def list_changed(self, array: str, node: str, state: _State) -> Type | None:
        if not self.aot:
            self.error(UNKNOWN, f"{node} is an AOT-mode node")
        at = self.list_of(array, node, state)
        if array in self.arrays:           # a parameter's list is the caller's: an effect, as a store is
            self.stored.add(array)
        if array not in self.larrays:
            self.effects.append(f"{node} on '{array}'")
        return at

    def list_item(self, value: object, at: Type | None, node: str, array: str, state: _State) -> ir.Expr:
        if at in ir.LIST_LISTS:                     # tier S2c: a row is a list name, shared by the list
            v = self.array_value(value, state)
            if type(v) is not Local or v.type is not ir.ROW_TYPE[at]:
                self.error(TYPE, f"item given to {node} of '{array}' is not a {ir.ROW_TYPE[at].value} name")
            return v
        v = self.expr(value, state)
        if at is not None:
            self.slot(v, _ELEMENT[at], f"item given to {node} of '{array}'")
        if at is Type.DICT_LIST and getattr(v, "type", None) is Type.DICT:
            self.dict_same(self.dict_kinds(v), self.fn.dict_kinds.get(array), f"item given to {node} of '{array}'")
        return v

    def s_ListAppend(self, s: ListAppend, state: _State):
        at = self.list_changed(s.array, "append", state)
        return dataclasses.replace(s, value=self.list_item(s.value, at, "append", s.array, state)), state

    def s_ListInsert(self, s: ListInsert, state: _State):
        at = self.list_changed(s.array, "insert", state)
        idx = self.expr(s.index, state)
        self.slot(idx, Type.I64, f"index of insert into '{s.array}'")
        return dataclasses.replace(s, index=idx, value=self.list_item(s.value, at, "insert", s.array, state)), state

    def s_ListExtend(self, s: ListExtend, state: _State):
        at = self.list_changed(s.array, "extend", state)
        other = self.list_of(s.other, "extend source", state)
        if at is not None and other is not None and at is not other:
            self.error(TYPE, f"extend of '{s.array}' ({at.value}) by '{s.other}' ({other.value})")
        return s, state

    def list_bounds(self, s, state: _State) -> dict:
        out = {}
        for k in ("start", "stop", "step"):
            b = getattr(s, k)
            if b is not None:
                b = self.expr(b, state)
                self.slot(b, Type.I64, f"{k} of a slice of '{s.array}'")
            out[k] = b
        return out

    def s_ListDelete(self, s: ListDelete, state: _State):
        self.list_changed(s.array, "del", state)
        if type(s.is_slice) is not bool or (s.is_slice != (s.index is None)):
            self.error(STRUCTURE, "ListDelete has an index or is a slice, not both")
        if s.is_slice:
            return dataclasses.replace(s, **self.list_bounds(s, state)), state
        idx = self.expr(s.index, state)
        self.slot(idx, Type.I64, f"index deleted from '{s.array}'")
        return dataclasses.replace(s, index=idx), state

    def s_ListSetSlice(self, s: ListSetSlice, state: _State):
        at = self.list_changed(s.array, "slice assignment", state)
        other = self.list_of(s.other, "slice assignment source", state)
        if at is not None and other is not None and at is not other:
            self.error(TYPE, f"slice of '{s.array}' ({at.value}) assigned from '{s.other}' ({other.value})")
        return dataclasses.replace(s, **self.list_bounds(s, state)), state

    def s_TupleLock(self, s: TupleLock, state: _State):
        """Tier T1c: a critical section's start or end (tuples.py); it reads and changes no local."""
        return s, state

    def s_ListClear(self, s: ListClear, state: _State):
        self.list_changed(s.array, "clear", state)
        return s, state

    def s_ListReverse(self, s: ListReverse, state: _State):
        self.list_changed(s.array, "reverse", state)
        return s, state

    def s_ListSort(self, s: ListSort, state: _State):
        reverse = self.expr(s.reverse, state)
        self.slot(reverse, Type.BOOL, f"reverse of the sort of '{s.array}'")
        at = self.list_changed(s.array, "sort", state)
        if at not in (Type.I64_ARRAY, Type.F64_ARRAY, Type.STR_LIST, Type.BOOL_ARRAY, Type.BYTES_LIST) \
                and at is not None:
            self.error(TYPE, f"sort of '{s.array}' ({at.value}): only a list of int, float or str is sorted")
        return dataclasses.replace(s, reverse=reverse), state

    def s_ListSortKeyed(self, s: ListSortKeyed, state: _State):
        reverse = self.expr(s.reverse, state)
        self.slot(reverse, Type.BOOL, f"reverse of the keyed sort of '{s.keys[0] if s.keys else ''}'")
        if not s.keys:
            self.error(TYPE, "keyed sort with no keys")
        allowed = (Type.I64_ARRAY, Type.STR_LIST, Type.BOOL_ARRAY) if len(s.keys) > 1 \
            else (Type.I64_ARRAY, Type.F64_ARRAY, Type.STR_LIST, Type.BOOL_ARRAY)   # #443 S2: bool keys are 0 and 1
        for k in s.keys:
            kt = self.list_of(k, "keyed sort", state)
            if kt not in allowed and kt is not None:
                self.error(TYPE, f"keys '{k}' of a sort ({kt.value}): only int, float or str keys, or tuples of int "
                                 "and str, are sorted by")
        if not s.arrays:
            self.error(TYPE, f"keyed sort by '{s.keys}' of no list")
        for a in s.arrays:
            self.list_changed(a, "sort", state)
        return dataclasses.replace(s, reverse=reverse), state

    def s_ListRemove(self, s: ListRemove, state: _State):
        at = self.list_changed(s.array, "remove", state)
        if at not in (Type.I64_ARRAY, *_STR_LISTS, Type.OBJ_LIST, Type.BOOL_ARRAY, Type.LIST_LIST, Type.STR_LIST_LIST,
                      Type.DICT_LIST) and at is not None:     # (#443 S2: dicts by value, identity first)
            self.error(TYPE, f"remove from '{s.array}' ({at.value}): only a list of int is searched")
        return dataclasses.replace(s, value=self.list_item(s.value, at, "remove", s.array, state)), state

    def e_ListPop(self, e: ListPop, state: _State) -> ir.Expr:
        at = self.list_changed(e.array, "pop", state)
        idx = None
        if e.index is not None:
            idx = self.expr(e.index, state)
            self.slot(idx, Type.I64, f"index of pop from '{e.array}'")
        if at is not None and e.type is not _ELEMENT[at]:
            self.error(TYPE, f"pop of '{e.array}' gives {_ELEMENT[at].value}, node says {e.type.value}")
        return dataclasses.replace(e, index=idx)

    def list_make(self, e, state: _State) -> ir.Expr:
        """Tier S2a: the operands of ListConcat / ListRepeat / ListSlice: list names of the node's own type, an int
        count, int bounds."""
        if not self.aot:
            self.error(UNKNOWN, f"{type(e).__name__} is an AOT-mode node")
        names = (e.left, e.right) if type(e) is ListConcat else (e.src,)
        for n in names:
            t = self.list_of(n, type(e).__name__, state)
            if t is not None and t is not e.type:
                self.error(TYPE, f"{type(e).__name__} of '{n}' ({t.value}) gives {getattr(e.type, 'value', e.type)}")
        if type(e) is ListRepeat:
            count = self.expr(e.count, state)
            self.slot(count, Type.I64, "count of a list repeat")
            return dataclasses.replace(e, count=count)
        if type(e) is ListSlice:
            bounds = {}
            for k in ("start", "stop", "step"):
                b = getattr(e, k)
                if b is not None:
                    b = self.expr(b, state)
                    self.slot(b, Type.I64, f"{k} of a list slice")
                bounds[k] = b
            return dataclasses.replace(e, **bounds)
        return e

    def e_ListConcat(self, e: ListConcat, state: _State) -> ir.Expr:
        return self.list_value_make(e, state)

    def e_ListRepeat(self, e: ListRepeat, state: _State) -> ir.Expr:
        return self.list_value_make(e, state)

    def e_ListSlice(self, e: ListSlice, state: _State) -> ir.Expr:
        return self.list_value_make(e, state)

    def list_value_make(self, e, state: _State) -> ir.Expr:
        """A list[str] creation is a value; a list[float] / list[int] one stands only where `allocation` takes it."""
        if e.type in _STR_LISTS:
            return self.list_make(e, state)
        return self.stray(e, state)

    def e_ListCompare(self, e: ListCompare, state: _State) -> ir.Expr:
        if not self.aot:
            self.error(UNKNOWN, "ListCompare is an AOT-mode node")
        a = self.list_of(e.left, "comparison", state)
        b = self.list_of(e.right, "comparison", state)
        if a is not None and b is not None and (a is not b or a not in (Type.I64_ARRAY, *_STR_LISTS, Type.BOOL_ARRAY, Type.LIST_LIST,
                                                                  Type.STR_LIST_LIST, Type.DICT_LIST)
                                                    or a is Type.DICT_LIST and e.op.name not in ("EQ", "NE")):
            self.error(TYPE, f"comparison of '{e.left}' ({a.value}) and '{e.right}' ({b.value}): two lists of int or "
                             "two lists of str")
        if e.type is not Type.BOOL or type(e.op) is not CompareKind:
            self.error(TYPE, "ListCompare gives bool by a CompareKind")
        return e

    def e_ListStr(self, e: ListStr, state: _State) -> ir.Expr:
        if not self.aot:
            self.error(UNKNOWN, "ListStr is an AOT-mode node")
        if self.scalars.get(e.array) in ir.LIST_LISTS:
            self.list_of(e.array, "str", state)            # tier S2c: a list[list[int]]
        else:
            self.array(e.array, "str", state)
        if e.type is not Type.STR:
            self.error(TYPE, f"str of a list gives str, node says {getattr(e.type, 'value', e.type)}")
        return e

    def e_ListSearch(self, e: ListSearch, state: _State) -> ir.Expr:
        if not self.aot:
            self.error(UNKNOWN, "ListSearch is an AOT-mode node")
        at = self.list_of(e.array, e.op, state)
        if at not in (Type.I64_ARRAY, *_STR_LISTS, Type.OBJ_LIST, Type.BOOL_ARRAY, Type.LIST_LIST, Type.STR_LIST_LIST,
                      Type.DICT_LIST) and at is not None:     # (#443 S2: dicts by value, identity first)
            self.error(TYPE, f"{e.op} of '{e.array}' ({at.value}): only a list of int or of str is searched")
        want = Type.BOOL if e.op == "in" else Type.I64
        if e.op not in ("index", "count", "in") or e.type is not want:
            self.error(TYPE, f"ListSearch {e.op!r} gives {want.value}, node says {getattr(e.type, 'value', e.type)}")
        if at in ir.LIST_LISTS:                     # tier S2c: a row, a list name compared by value
            return dataclasses.replace(e, value=self.list_item(e.value, at, e.op, e.array, state))
        v = self.expr(e.value, state)
        # (a list[bool] holds 0 and 1, searched for an int as CPython compares `2 in [True]`: tier S2c)
        self.slot(v, Type.I64 if at is Type.BOOL_ARRAY else _ELEMENT.get(at, Type.I64), f"value searched in '{e.array}'")
        return dataclasses.replace(e, value=v)

    def s_ExprStmt(self, s: ExprStmt, state: _State):
        if self.aot and type(s.value) is Call:
            # AOT mode: a call whose list result nobody binds (the back end releases it)
            return dataclasses.replace(s, value=self.array_value(s.value, state)), state
        return dataclasses.replace(s, value=self.expr(s.value, state)), state

    def s_Print(self, s: Print, state: _State):
        """AOT mode: each argument is an I64, F64 or BOOL expression, an OBJ `Const` holding a str, or
        any other OBJ expression (which has no AOT form: the back end reports the operation that made
        it, so the verifier lets it through). Not an effect (`self.effects` is not touched): the output cannot be redone, but nothing in an
        AOT build redoes anything."""
        if not isinstance(s.args, tuple):
            self.error(STRUCTURE, "Print arguments are not a tuple")
            return s, state
        args = []
        for k, a in enumerate(s.args):
            if type(a) is FString:
                args.append(self.fstring(a, state))
                continue
            a2 = self.expr(a, state)
            t = getattr(a2, "type", None)
            if t not in ir.SCALARS and t not in (Type.OBJ, *_AOT_STR_TYPES):
                self.error(TYPE, f"argument {k + 1} of Print is {getattr(t, 'value', t)}, not an i64, "
                                 f"f64, bool, str, list[str] or obj")
            args.append(a2)
        extra = {}
        for key in ("sep", "end"):
            v = getattr(s, key, None)
            if v is not None:
                v = self.expr(v, state)
                self.slot(v, Type.STR, f"`{key}` of Print")
            extra[key] = v
        return dataclasses.replace(s, args=tuple(args), **extra), state

    def fstring(self, f: FString, state: _State) -> ir.Expr:
        """An f-string argument of Print (AOT mode): constant text and fields, each field an I64, F64 or BOOL
        value (printed as `str` of it) or an F64 with a precision from 0 to 20 (`format(x, '.Nf')`)."""
        if f.type not in (Type.OBJ, Type.STR) or not isinstance(f.parts, tuple):
            self.error(STRUCTURE, "FString is an obj (a print argument) or a str with a tuple of parts")
            return f
        parts = []
        for k, part in enumerate(f.parts):
            if type(part) is Const and part.type is Type.OBJ and _plain_str(part.value):
                parts.append(part)
            elif type(part) is Const and part.type is Type.STR and type(part.value) is str:
                parts.append(part)
            elif type(part) is FormatField and part.type is Type.OBJ:
                value = self.expr(part.value, state)
                t = getattr(value, "type", None)
                p = part.precision
                if type(getattr(part, "repr", False)) is not bool:
                    self.error(TYPE, f"field {k + 1} of an f-string has a non-bool `repr`")
                if t not in ir.SCALARS and t not in (Type.STR, Type.STR_OPT):
                    self.error(TYPE, f"field {k + 1} of an f-string is {getattr(t, 'value', t)}, not an i64, f64, "
                                     "bool or str")
                elif p is not None and part.repr:
                    self.error(TYPE, f"field {k + 1} of an f-string has both a precision and `!r`")
                elif p is not None:
                    if type(p) is not int or isinstance(p, bool) or not 0 <= p <= 20:
                        self.error(TYPE, f"field {k + 1} of an f-string has the precision {p!r}, not an int from 0 to 20")
                    elif t is not Type.F64:
                        self.error(TYPE, f"field {k + 1} of an f-string takes `.{p}f` but is {t.value}, not f64")
                parts.append(dataclasses.replace(part, value=value))
            else:
                self.error(TYPE, f"part {k + 1} of an f-string is neither a str Const nor a FormatField")
                parts.append(part)
        return dataclasses.replace(f, parts=tuple(parts))

    def s_ReturnTuple(self, s: ReturnTuple, state: _State):
        """`return a, b` (AOT mode): scalars, in a function whose IR return type is OBJ; every ReturnTuple
        of the function has the same element types."""
        if not (isinstance(s.values, tuple) and s.values):
            self.error(STRUCTURE, "ReturnTuple has no values")
            return s, None
        # #443 S2 (AOT): an element list of a returned list of tuples is a list name or a call returning one, handed
        # to the caller as a list return value is
        values = tuple(self.array_value(v, state) if self.aot and getattr(v, "type", None) in (
            Type.I64_ARRAY, Type.F64_ARRAY, Type.BOOL_ARRAY) else self.expr(v, state) for v in s.values)
        for k, v in enumerate(values):
            t = getattr(v, "type", None)
            if t in (Type.I64_ARRAY, Type.F64_ARRAY, Type.BOOL_ARRAY) and type(v) not in (Local, Call):
                self.error(ESCAPE, f"value {k + 1} of ReturnTuple is a list that is not a name or a call")
            if t is Type.OBJ and self.aot and k < len(self.fn.tuple_cls) and self.fn.tuple_cls[k] is not None:
                continue                # #443 S2 step B: an instance element (the back end checks its class)
            if t not in ir.SCALARS and t is not Type.STR and not (self.aot and t in (
                    Type.I64_ARRAY, Type.F64_ARRAY, Type.BOOL_ARRAY, Type.STR_LIST)):
                self.error(TYPE, f"value {k + 1} of ReturnTuple is {getattr(t, 'value', '?')}, "
                                 "not an i64, f64, bool or str (or, AOT, a list of int, float, bool or str)")
        if self.fn.returns is not Type.OBJ:
            self.error(TYPE, f"ReturnTuple in a function returning {getattr(self.fn.returns, 'value', self.fn.returns)}")
        first = ir.aot_tuple_kinds(self.fn)
        if first is not None and first != tuple(getattr(v, "type", None) for v in values):
            self.error(TYPE, "the ReturnTuples of a function return tuples of different element types")
        return dataclasses.replace(s, values=values), None

    def s_Unpack(self, s: Unpack, state: _State):
        """`a, b = f(args)` (AOT mode): `f` returns a tuple of scalars; each target is a scalar local of
        the element type."""
        targets = s.targets
        if not (isinstance(targets, tuple) and targets and all(isinstance(t, str) for t in targets)
                and len(set(targets)) == len(targets)):
            self.error(STRUCTURE, f"Unpack targets {targets!r} are not distinct names")
            return s, state
        if type(s.call) is not Call:
            self.error(STRUCTURE, "Unpack of something that is not a Call")
            return s, state
        self.unpacking = True
        call = self.expr(s.call, state)
        self.unpacking = False
        callee = self.sigs.get(s.call.function)
        kinds = ir.aot_tuple_kinds(callee) if callee is not None else None
        if kinds is None:
            self.error(TYPE, f"Unpack of '{s.call.function}', which does not return a tuple")
        elif len(kinds) != len(targets):
            self.error(TYPE, f"Unpack of {len(targets)} names from the {len(kinds)} values of "
                             f"'{s.call.function}'")
        for k, t in enumerate(targets):
            if self.aot and t in self.larrays:
                # #443 S2: an element list of a returned list of tuples, bound as `t = call` binds a list local
                if kinds is not None and k < len(kinds) and self.larrays[t] is not kinds[k]:
                    self.error(TYPE, f"Unpack target '{t}' is {self.larrays[t].value} but '{s.call.function}' returns "
                                     f"{kinds[k].value} there")
            elif t in self.arrays or t in self.larrays:
                self.error(ARRAY_USE, f"Unpack target '{t}' is a list")
            elif self.aot and self.scalars.get(t) is Type.STR_LIST:
                if kinds is not None and k < len(kinds) and kinds[k] is not Type.STR_LIST:
                    self.error(TYPE, f"Unpack target '{t}' is list[str] but '{s.call.function}' returns "
                                     f"{kinds[k].value} there")
            elif self.aot and self.scalars.get(t) is Type.OBJ and callee is not None \
                    and k < len(callee.tuple_cls) and callee.tuple_cls[k] is not None:
                pass                    # #443 S2 step B: an instance element into an instance local
            elif self.scalars.get(t) not in ir.SCALARS and self.scalars.get(t) is not Type.STR:
                self.error(TYPE, f"Unpack target '{t}' is not a declared scalar or str local")
            elif kinds is not None and k < len(kinds) and self.scalars[t] is not kinds[k]:
                self.error(TYPE, f"Unpack target '{t}' is {self.scalars[t].value} but '{s.call.function}' returns "
                                 f"{kinds[k].value} there")
            if t in self.entry:
                self.error(STRUCTURE, f"entry global '{t}' is assigned by an Unpack")
            for loop in self.loops:
                if loop.var == t:
                    self.error(STRUCTURE, f"loop variable '{t}' is assigned in its loop body")
            self.refine.pop(t, None)
            self.facts.pop(t, None)
        return dataclasses.replace(s, call=call), (None if state is None else state | set(targets))

    def cond(self, c: object, state: _State, what: str) -> ir.Expr:
        c2 = self.expr(c, state, cond=True)
        self.slot(c2, Type.BOOL, f"condition of {what}")
        return c2

    def s_FieldSet(self, s: FieldSet, state: _State):
        obj = self.obj_operand(s.obj, state, f"object of .{s.field} =")
        if self.aot:
            expected = Type.OBJ
            if self.known_field(s.cls, s.field, f"FieldSet .{s.field}"):
                decl = self.classes[s.cls]
                fd = next((f for f in decl.field_decls if f.name == s.field), None)
                if fd is not None:
                    expected = fd.type
            value = self.array_value(s.value, state) if expected in ir.ARRAYS else self.expr(s.value, state)
            self.slot(value, expected, f"value stored into .{s.field}")
            if expected in (Type.DICT, Type.DICT_LIST) and getattr(value, "type", None) is expected:       # tier S2b
                fd = next((f for f in self.classes[s.cls].field_decls if f.name == s.field), None)
                self.dict_same(self.kinds_any(value), getattr(fd, "kinds", None), f"value stored into .{s.field}")
            self.effects.append(f"FieldSet .{s.field} (a store)")
            return dataclasses.replace(s, obj=obj, value=value), state
        value = self.expr(s.value, state)
        self.slot(value, Type.OBJ, f"value stored into .{s.field}")
        if self.known_field(s.cls, s.field, f"FieldSet .{s.field}"):
            self.proved(obj, s.cls, f"FieldSet {s.cls}.{s.field}")
        self.effects.append(f"FieldSet .{s.field} (a store)")
        self.opens.append(f"FieldSet .{s.field}")      # dropping the old value may run its __del__
        return dataclasses.replace(s, obj=obj, value=value), state

    def s_ObjListAppend(self, s: ObjListAppend, state: _State):
        if not isinstance(s.obj, Local):
            self.error(STRUCTURE, "ObjListAppend of other than a local list")
        obj = self.obj_operand(s.obj, state, "list of ObjListAppend")
        value = self.obj_operand(s.value, state, "value of ObjListAppend")
        self.effects.append("ObjListAppend (changes a list)")      # (PyList_Append runs no Python code: not open)
        return dataclasses.replace(s, obj=obj, value=value), state

    def s_StoreItem(self, s: StoreItem, state: _State):
        obj = self.obj_operand(s.obj, state, "container of StoreItem")
        index = self.obj_operand(s.index, state, "index of StoreItem")
        value = self.obj_operand(s.value, state, "value of StoreItem")
        self.effects.append("StoreItem (runs __setitem__, __hash__, __eq__)")
        self.opens.append("StoreItem")
        return dataclasses.replace(s, obj=obj, index=index, value=value), state

    def s_ForObj(self, s: ForObj, state: _State):
        it = self.obj_operand(s.iter, state, "iterable of ForObj")
        targets = s.targets
        ok = (isinstance(targets, tuple) and targets and all(isinstance(t, str) for t in targets)
              and len(set(targets)) == len(targets))
        if not ok:
            self.error(STRUCTURE, f"ForObj targets {targets!r} are not distinct names")
            targets = ()
        if type(s.unpack) is not bool:
            self.error(TYPE, f"ForObj `unpack` {s.unpack!r} is not a bool")
        elif not s.unpack and len(targets) != 1 and ok:
            self.error(STRUCTURE, "ForObj without unpack has exactly one target")
        for t in targets:
            if t in self.arrays or t in self.larrays:
                self.error(ARRAY_USE, f"ForObj target '{t}' is an array")
            elif self.scalars.get(t) is not Type.OBJ:
                self.error(TYPE, f"ForObj target '{t}' must be a declared obj local")
            if t in self.entry:
                self.error(STRUCTURE, f"entry global '{t}' is assigned by the loop")
            for outer in self.loops:
                if outer.var == t:
                    self.error(STRUCTURE, f"loop variable '{t}' is assigned in its loop body "
                                          f"(by an inner loop)")
        self.effects.append("ForObj (runs __iter__ and __next__)")
        self.opens.append("ForObj")
        loop = _Loop(None, None)
        self.loops.append(loop)
        head = self.loop_facts(s.body, tuple(targets))
        self.facts = dict(head)
        killed = _assigned_names(s.body) | set(targets)
        head_refine = {k: v for k, v in self.refine.items() if k not in killed}
        self.refine = head_refine
        body, _ = self.block(s.body, None if state is None else state | set(targets))
        self.loops.pop()
        self.refine = dict(head_refine)
        self.facts = dict(head)
        # Zero iterations leave the targets as they were: the state after the loop is the entry
        # state, met with every break state (each a superset of it).
        after: _State = state
        for br in loop.breaks:
            after = _meet(after, br)
        return dataclasses.replace(s, iter=it, body=body), after

    def s_If(self, s: If, state: _State):
        cond = self.cond(s.cond, state, "if")
        base = self.facts
        entry = self.refine
        self.facts = {**base, **self.facts_if(cond, True)}
        self.refine, dead = self.narrowed(cond, True)
        self.dead += dead
        then, st = self.block(s.then, state)
        self.dead -= dead
        then_facts, then_refine = self.facts, self.refine
        self.facts = {**base, **self.facts_if(cond, False)}
        self.refine = entry
        self.refine, dead = self.narrowed(cond, False)
        self.dead += dead
        if state is not None and type(cond) is UnaryOp and type(cond.operand) is Local \
                and cond.operand.name.startswith(loopelse.PREFIX):      # `if not flag:`, and here the flag is true
            state = state | {x[1] for x in state if type(x) is tuple and x[0] == cond.operand.name}
        orelse, se = self.block(s.orelse, state)
        self.dead -= dead
        else_facts, else_refine = self.facts, self.refine
        if st is None and se is None:
            self.refine = entry
        elif st is None:
            self.refine = else_refine
        elif se is None:
            self.refine = then_refine
        else:
            self.refine = {k: (min(v[0], else_refine[k][0]), max(v[1], else_refine[k][1]))
                           for k, v in then_refine.items() if k in else_refine}
        if st is None and se is None:
            self.facts = base
        elif st is None:
            self.facts = else_facts
        elif se is None:
            self.facts = then_facts
        else:
            self.facts = {k: v for k, v in then_facts.items() if else_facts.get(k) == v}
        return dataclasses.replace(s, cond=cond, then=then, orelse=orelse), _meet(st, se)

    def loop_facts(self, body: object, extra: tuple[str, ...] = ()) -> dict[str, str]:
        """The facts that hold at the head of every iteration: those of the entry that nothing in
        the loop body (or its loop var) assigns."""
        killed = _assigned_names(body) | set(extra)
        return {k: v for k, v in self.facts.items() if k not in killed}

    def s_While(self, s: While, state: _State):
        head = self.loop_facts(s.body)
        self.facts = head
        killed = _assigned_names(s.body)
        head_refine = {k: v for k, v in self.refine.items() if k not in killed}
        self.refine = head_refine
        cond = self.cond(s.cond, state, "while")
        loop = _Loop(None, None)
        self.facts = {**head, **self.facts_if(cond, True)}
        self.refine, dead = self.narrowed(cond, True)
        self.dead += dead
        self.loops.append(loop)
        # Assignments only add names, so the loop-head state is the entry state (the meet of the
        # entry, end-of-body and continue states equals the entry state).
        body, _ = self.block(s.body, state)
        self.loops.pop()
        self.dead -= dead
        self.refine = dict(head_refine)
        self.facts = dict(head)       # leaving by the condition or a break: no more than the head's facts
        forever = type(s.cond) is Const and s.cond.type is Type.BOOL and s.cond.value is True
        after: _State = None if forever else state
        for br in loop.breaks:
            after = _meet(after, br)
        return dataclasses.replace(s, cond=cond, body=body), after

    def s_ForRange(self, s: ForRange, state: _State):
        start = self.expr(s.start, state)
        stop = self.expr(s.stop, state)
        self.slot(start, Type.I64, "range start")
        self.slot(stop, Type.I64, "range stop")
        step = s.step
        step_ok = (type(step) is Const and step.type is Type.I64 and type(step.value) is int
                   and step.value != 0 and _I64_MIN <= step.value <= _I64_MAX)
        if not step_ok:
            self.error(STRUCTURE, f"range step must be a non-zero i64 Const, got {step!r}")
        var = s.var
        if var in self.arrays:
            self.error(ARRAY_USE, f"loop variable '{var}' is an array parameter")
        elif self.scalars.get(var) is not Type.I64:
            self.error(TYPE, f"loop variable '{var}' must be a declared i64 local")
        if var in self.entry:
            self.error(STRUCTURE, f"entry global '{var}' is assigned by the loop")
        for outer in self.loops:
            if outer.var == var:
                self.error(STRUCTURE, f"loop variable '{var}' is assigned in its loop body "
                                      f"(by an inner loop)")
        bounds = None
        if (step_ok and step.value > 0 and type(start) is Const and start.type is Type.I64
                and type(start.value) is int and start.value >= 0 and type(stop) is Len
                and (stop.array in self.arrays
                     or (stop.array in self.larrays
                         and stop.array not in _assigned(s.body)))):
            bounds = stop.array
        loop = _Loop(var, bounds)
        if (step_ok and getattr(start, "type", None) is Type.I64
                and getattr(stop, "type", None) is Type.I64):
            self.bottom = False
            (slo, shi), (elo, ehi) = self.interval(start), self.interval(stop)
            loop.bottom, self.bottom = self.bottom, False
            if step.value > 0:
                lo = slo
                hi = max(lo, ehi - 1)
            else:
                hi = shi
                lo = min(hi, elo + 1)
            # (the sound re-proof: between its bounds, which may lie outside 64 bits; not clamped)
            loop.interval = (max(lo, _I64_MIN), min(hi, _I64_MAX)) if self.sound is None else (lo, hi)
        self.loops.append(loop)
        head = self.loop_facts(s.body, (var,))
        self.facts = dict(head)
        killed = _assigned_names(s.body) | {var}
        head_refine = {k: v for k, v in self.refine.items() if k not in killed}
        self.refine = head_refine
        body, _ = self.block(s.body, None if state is None else state | {var})
        self.loops.pop()
        self.refine = dict(head_refine)
        self.facts = dict(head)
        # Zero iterations leave `var` (and everything the body assigns) as it was: the state after
        # the loop is the entry state, met with every break state (each a superset of it).
        after: _State = state
        for br in loop.breaks:
            after = _meet(after, br)
        par = self._par_info(s, step_ok, body, loop, state)
        if self.direct and (par is not None or s.par is not None):
            self.error(ARRAY_DIRECT, "a parallel loop in a function that reads its three or more lists "
                                     "element by element (#255)")
            par = None
        elif s.par is not None and s.par != par:
            self.error(PAR_LOOP, f"ForRange over '{var}' declares par={s.par!r}, but the verifier "
                                 f"computes {par!r} (SPEC N-15)")
        return dataclasses.replace(s, start=start, stop=stop, body=body, par=par), after

    def _par_info(self, s: ForRange, step_ok: bool, body: tuple, loop: _Loop,
                  state: _State = None) -> ParInfo | None:
        """SPEC N-15 steps 1 and 2: the ParInfo of this loop, or None (see "Parallel loops" above)."""
        if self.fn.parallel is not True or not step_ok or loop.bounds_array is None:
            return None
        if self.diags or not isinstance(body, tuple) or not body:
            return None
        var = s.var
        stored: list[str] = []
        read: list[str] = []
        weight = [0]

        def array_ok(name: str, want: Type = Type.F64_ARRAY) -> bool:
            t = self.arrays.get(name) or self.larrays.get(name)
            return t is want and name not in self.buffers

        def at_var(ix: object, proven: object) -> bool:
            return proven is True and type(ix) is Local and ix.name == var and ix.type is Type.I64

        def ok(e: object) -> bool:
            weight[0] += 1
            t = type(e)
            if t is Const:
                return e.type is Type.F64 and type(e.value) is float
            if t is Local:
                return (e.type is Type.F64 and e.name != var and e.name not in self.arrays
                        and e.name not in self.larrays and (e.name in self.scalars or e.name in self.entry))
            if t is ToFloat:
                o = e.operand
                return (e.type is Type.F64 and getattr(o, "type", None) is Type.I64
                        and ((type(o) is Local and o.name not in self.arrays
                              and o.name not in self.larrays)
                             or (type(o) is Const and type(o.value) is int)))
            if t is Index:
                if e.type is Type.F64 and array_ok(e.array) and at_var(e.index, e.proven):
                    read.append(e.array)
                    return True
                return False
            if t is BinOp:
                return (e.type is Type.F64 and e.left.type is Type.F64 and e.right.type is Type.F64
                        and e.op in (BinOpKind.ADD, BinOpKind.SUB, BinOpKind.MUL) and not e.np
                        and e.inplace is False and ok(e.left) and ok(e.right))
            if t is UnaryOp:
                return e.type is Type.F64 and e.op is UnaryOpKind.NEG and ok(e.operand)
            return False

        if type(body[0]) in (Assign, If):
            return self._par_reduce(s, body, state, weight, array_ok, at_var, ok)
        for st in body:
            if type(st) is not StoreIndex or not array_ok(st.array) or not at_var(st.index, st.proven):
                return None
            weight[0] += 2
            if not ok(st.value) or st.value.type is not Type.F64:
                return None
            stored.append(st.array)
        return ParInfo(tuple(sorted(set(stored))), tuple(sorted(set(read))), weight[0])

    def _par_reduce(self, s: ForRange, body: tuple, state: _State, weight: list, array_ok,
                    at_var, ok_f64=None) -> ParInfo | None:
        """SPEC N-15 step 2: a body of only `acc = acc op e` (op ADD or MUL, either operand order), each
        `acc` a distinct i64 local of this function (not a loop variable, array or entry global) that
        is definitely assigned before the loop and appears nowhere else in the body, and `e` built
        from i64 Const, i64 Local (the loop variable, or any scalar the body does not assign), `b[var]`
        proven on an i64 non-buffer list or local array, and i64 + - * . Any of those nodes can overflow:
        the runtime then discards the region and reruns the loop sequentially. No store is allowed in
        the same loop (a rerun then needs no restore).

        Step 3 (min/max): a statement may instead be `if e < acc: acc = e` (MIN) or `if e > acc: acc = e`
        (MAX), either operand order, no else, the assigned value equal to the compared `e`, `acc` an
        I64 or F64 local like the others and `e` of the accumulator's type (F64: the step 1 float
        expression set). That is Python's `min(acc, e)` / `max(acc, e)`: strict `<` keeps the first
        element on ties. `<=` / `>=` are not it (the last of equal elements, which differs for -0.0)."""
        var = s.var
        if state is None:
            return None
        accs: dict[str, str] = {}
        mm: dict[str, object] = {}                     # acc -> e, for MIN / MAX statements
        for st in body:
            if type(st) is If:
                hit = self._par_minmax(st)
                if hit is None or hit[0] in accs:
                    return None
                accs[hit[0]] = hit[1]
                mm[hit[0]] = hit[2]
                continue
            if (type(st) is not Assign or type(st.value) is not BinOp or st.value.type is not Type.I64
                    or st.value.op not in _PAR_RED_OPS or st.value.np
                    or st.target in accs):
                return None
            accs[st.target] = st.value.op.name
        for acc in accs:
            want = mm[acc].type if acc in mm else Type.I64
            if (self.scalars.get(acc) is not want or acc == var or acc in self.arrays
                    or acc in self.larrays or acc in self.entry or acc not in state):
                return None
        read: list[str] = []

        def ok(e: object) -> bool:
            weight[0] += 1
            t = type(e)
            if t is Const:
                return e.type is Type.I64 and type(e.value) is int
            if t is Local:
                return (e.type is Type.I64 and e.name not in accs and e.name not in self.arrays
                        and e.name not in self.larrays
                        and (e.name == var or e.name in self.scalars or e.name in self.entry))
            if t is Index:
                if e.type is Type.I64 and array_ok(e.array, Type.I64_ARRAY) and at_var(e.index, e.proven):
                    read.append(e.array)
                    return True
                return False
            if t is BinOp:
                return (e.type is Type.I64 and e.left.type is Type.I64 and e.right.type is Type.I64
                        and e.op in _PAR_I64_OPS and not e.np
                        and ok(e.left) and ok(e.right))
            if t is UnaryOp:                          # ~x of an i64: cannot fail (SPEC N-16)
                return e.type is Type.I64 and e.op is UnaryOpKind.INVERT and ok(e.operand)
            return False

        def reads_acc(e: object) -> bool:
            if type(e) is Local:
                return e.name in accs
            return any(reads_acc(x) for x in _exprs_of(e))

        for st in body:
            weight[0] += 2
            if type(st) is If:
                e = mm[st.then[0].target]
                if reads_acc(e) or not (ok(e) if e.type is Type.I64 else (ok_f64 is not None and ok_f64(e))):
                    return None
                continue
            b = st.value
            if type(b.left) is Local and b.left.name == st.target and b.left.type is Type.I64:
                other = b.right
            elif type(b.right) is Local and b.right.name == st.target and b.right.type is Type.I64:
                other = b.left
            else:
                return None
            if not ok(other):
                return None
        return ParInfo((), tuple(sorted(set(read))), weight[0], tuple(sorted(accs.items())))

    @staticmethod
    def _par_minmax(st: If):
        """(acc, "MIN" | "MAX", e) for `if e < acc: acc = e` and its mirrored spellings, else None."""
        c = st.cond
        if (type(c) is not Compare or st.orelse or len(st.then) != 1 or type(st.then[0]) is not Assign
                or c.op not in (CompareKind.LT, CompareKind.GT)):
            return None
        a = st.then[0]
        if type(c.right) is Local and c.right.name == a.target:
            e, kind = c.left, "MIN" if c.op is CompareKind.LT else "MAX"       # e < acc, e > acc
        elif type(c.left) is Local and c.left.name == a.target:
            e, kind = c.right, "MIN" if c.op is CompareKind.GT else "MAX"      # acc > e, acc < e
        else:
            return None
        if e != a.value or e.type is not c.left.type or e.type is not c.right.type \
                or e.type not in (Type.I64, Type.F64):
            return None
        return a.target, kind, e

    def s_Return(self, s: Return, state: _State):
        returns = self.fn.returns
        if s.value is None:
            if returns is not Type.NONE:
                self.error(TYPE, f"return without a value in a function returning "
                                 f"{getattr(returns, 'value', returns)}")
            return s, None
        if self.aot and returns in (Type.F64_ARRAY, Type.I64_ARRAY, Type.BOOL_ARRAY):
            if type(s.value) in (NewArray, CopyArray, ListDisplay, ExternCall) or isinstance(s.value, ir.LIST_MAKERS):
                value = self.allocation(s.value, None, state)       # a fresh list, handed to the caller
            else:
                value = self.array_value(s.value, state)             # a list name or a call that returns one
                if type(value) not in (Local, Call):
                    self.error(ESCAPE, f"a list return value is a creation, a list name or a call, not "
                                       f"{type(value).__name__}")
            if getattr(value, "type", None) is not returns:
                self.error(TYPE, f"returning {getattr(getattr(value, 'type', None), 'value', '?')} from a function "
                                 f"returning {returns.value}")
            return dataclasses.replace(s, value=value), None
        value = self.expr(s.value, state)
        if isinstance(returns, Type):
            self.slot(value, returns, "return value")
            if self.aot and returns in (Type.DICT, Type.DICT_LIST) and getattr(value, "type", None) is returns:
                self.dict_same(self.kinds_any(value), self.fn.return_kinds, "the return value", self.fn.return_view)
        if self.aot and getattr(value, "type", None) in ir.ARRAYS:
            self.error(TYPE, f"a list is returned from a function returning {getattr(returns, 'value', returns)}")
        return dataclasses.replace(s, value=value), None

    def _jump(self, s: Break | Continue, state: _State):
        if not self.loops:
            self.error(STRUCTURE, f"{type(s).__name__.lower()} outside a loop")
        elif type(s) is Break:
            self.loops[-1].breaks.append(state)
        return s, None

    s_Break = _jump
    s_Continue = _jump

    # --- the function -------------------------------------------------------------------------

    def run(self) -> Function:
        fn = self.fn
        params = self.declarations()
        if self.aot:
            self.dict_declarations()
        self.reassigned = frozenset(_assigned_names(fn.body))
        assigned: dict[str, list[object]] = {}
        _assigned_values(fn.body, assigned)
        loop_vars = _loop_vars(fn.body)
        unpacked = {t for vs in assigned.values() for v in vs if type(v) is Unpack for t in v.targets
                    if isinstance(v.targets, tuple)}
        unpacked |= {t for vs in assigned.values() for v in vs if type(v) is DictPopItem
                     for t, _ in ir.dict_bound(v) if isinstance(t, str)}
        unpacked |= {t for t, vs in assigned.items() if any(type(v) is ExcBind for v in vs)}      # tier S3b
        self.eligible = frozenset(
            n for n in assigned
            if self.scalars.get(n) is Type.I64 and n not in params and n not in loop_vars
            and n not in self.arrays and n not in self.larrays and n not in unpacked)
        self.new_only = self.new_only_locals(params)
        if self.larrays:
            counts: dict[str, int] = {}
            _assigned(fn.body, counts)
            self.assigns = {n: counts.get(n, 0) for n in self.larrays}
        body, end = self.block(fn.body, params)
        if end is not None and fn.returns is not Type.NONE:
            self.error(MISSING_RETURN, f"the end of '{fn.name}' is reachable but it returns "
                                       f"{getattr(fn.returns, 'value', fn.returns)}")
        # deopt placement and flags
        if self.can_deopt and fn.pure is not True and not self.aot:
            # (not in AOT mode: there is no interpreter to redo the call in, so where a deopt sits
            # does not matter; an operation the back end cannot compute is its own finding)
            self.error(DEOPT, "a node that can deopt (checked i64 arithmetic, i64 negation, Unbox to "
                              "i64, or a call of a may_deopt function) is in an impure function; a redo "
                              "would repeat its effects")
        if fn.may_deopt is not self.can_deopt:
            if fn.pure is True or fn.may_deopt is True:
                self.error(FLAG_DEOPT, f"may_deopt is {fn.may_deopt} but the body "
                                       f"{'can' if self.can_deopt else 'cannot'} deopt")
        if fn.pure is True and self.effects:
            self.error(FLAG_PURE, "pure is set but the body " + "; ".join(sorted(set(self.effects))))
        for p in fn.params:
            if type(p) is ArrayParam and p.name in self.arrays and p.stored is not (p.name in
                                                                                 self.stored):
                self.error(ARRAY_STORED, f"array '{p.name}' has stored={p.stored} but the body "
                                         f"{'stores' if p.name in self.stored else 'never stores'}"
                                         f" into it")
        virtual = _virtual_locals(fn, body) if not self.diags else {}
        if fn.virtual and set(fn.virtual) != set(virtual):
            self.error(VIRTUAL, f"virtual locals {sorted(fn.virtual)} declared, but only "
                                f"{sorted(virtual)} are provably virtual (SPEC N-12a)")
        return dataclasses.replace(fn, body=body, virtual=tuple(sorted(virtual)))


# --- virtual objects (SPEC N-12a) ----------------------------------------------------------------------

# The expression nodes a function may contain for its objects to be virtual: none of them runs user
# code, reads a global or an attribute, or calls anything (a Call can redo in the interpreter), so
# nothing can observe a live virtual object. OBJ BinOp is excluded in `_virtual_locals`.
_VIRTUAL_OK = frozenset({Const, Local, BinOp, UnaryOp, Compare, And, Or, ToFloat, ToInt, Box, Unbox,
                         MathCall, Len, Index, NewArray, CopyArray, Is, IsExact, CheckExact,
                         FieldGet, New})
_VIRTUAL_STMTS = frozenset({Assign, StoreIndex, If, While, ForRange, Return, Break, Continue})


def _exprs_of(node: object):
    """Every ir expression directly under `node` (an expression or statement), in field order."""
    for f in dataclasses.fields(node):
        v = getattr(node, f.name)
        for x in (v if isinstance(v, tuple) else (v,)):
            if isinstance(x, ir.Expr):
                yield x


def _virtual_locals(fn: Function, body: tuple) -> dict[str, str]:
    """local -> class of the virtual objects of `fn` (SPEC N-12a), or {}. A local is virtual when
    `fn` is pure and contains only `_VIRTUAL_OK` nodes (no unknown code at all), and the local is
    never a parameter, is only assigned `New(C, args)` of one class with args that cannot run a
    finalizer when dropped (Box of a scalar, a str/None Const, an OBJ parameter), and is read only as
    the object of a `FieldGet` of C. Anything else stays an ordinary object (N-11)."""
    if fn.pure is not True or not isinstance(body, tuple):
        return {}
    params = {p.name for p in fn.params}
    safe_reads: dict[str, list[str]] = {}
    other_reads: set[str] = set()
    ok = True

    def expr(e: object) -> None:
        nonlocal ok
        if type(e) not in _VIRTUAL_OK or (type(e) is BinOp and e.type is Type.OBJ):
            ok = False
            return
        if type(e) is FieldGet and type(e.obj) is Local:
            safe_reads.setdefault(e.obj.name, []).append(e.cls)
            return
        if type(e) is Local:
            other_reads.add(e.name)
        for x in _exprs_of(e):
            expr(x)

    def block(stmts: object) -> None:
        nonlocal ok
        if not isinstance(stmts, tuple):
            ok = False
            return
        for st in stmts:
            if type(st) not in _VIRTUAL_STMTS:
                ok = False
                return
            for x in _exprs_of(st):
                expr(x)
            for nested in (getattr(st, "then", ()), getattr(st, "orelse", ()), getattr(st, "body", ())):
                block(nested)

    block(body)
    if not ok:
        return {}
    assigned: dict[str, list[object]] = {}
    _assigned_values(body, assigned)
    out: dict[str, str] = {}
    for name, values in assigned.items():
        if (fn.locals.get(name) is not Type.OBJ or name in params or name in other_reads
                or name not in safe_reads):
            continue
        if not all(type(v) is New and isinstance(v.cls, str) for v in values):
            continue
        classes = {v.cls for v in values}
        if len(classes) != 1 or set(safe_reads[name]) != classes:
            continue
        if not all(_virtual_arg(a, params) for v in values for a in v.args):
            continue
        out[name] = next(iter(classes))
    return out


def _virtual_arg(a: object, params: set[str]) -> bool:
    if type(a) is Box:
        return a.operand.type in ir.SCALARS
    if type(a) is Const:
        return a.type is Type.OBJ
    return type(a) is Local and a.type is Type.OBJ and a.name in params


# --- regions (SPEC N-12b, #268) --------------------------------------------------------------------------

# The nodes a producer, a consumer or a host may contain: the virtual-object set plus a Call of a pure
# compiled function. None of them runs user code, so nothing can observe a region object. The scan
# below narrows it further (no array node, no OBJ value outside the three allowed shapes).
_REGION_OK = _VIRTUAL_OK | frozenset({Call})
_REGION_STMTS = frozenset({Assign, If, While, ForRange, Return, Break, Continue})
_REGION_SCALARS = (Type.I64, Type.F64, Type.BOOL)
_REGION_ARRAY_NODES = frozenset({Len, Index, NewArray, CopyArray})


def _nodes(x: object):
    """Every ir node under `x` (an expression, a statement or a tuple of them), `x` itself first."""
    if isinstance(x, tuple):
        for y in x:
            yield from _nodes(y)
    elif isinstance(x, (ir.Expr, ir.Stmt)):
        yield x
        for f in dataclasses.fields(x):
            yield from _nodes(getattr(x, f.name))


def _is_none(x: object) -> bool:
    return type(x) is Const and x.type is Type.OBJ and x.value is None


class _RegionScan:
    """One function checked against one role: "p" producer, "c" consumer, "h" host. `ok` is False as
    soon as something outside the shapes of SPEC N-12b appears. That is the escape rule: a value of a
    region class may be built by a producer (`New`, `Call` of a producer, as a `Return` value or a `New`
    argument), passed by a host straight to a consumer, and read by a consumer (`FieldGet`, `Is None`,
    passed on to a consumer); nothing else, so it is never returned, stored, boxed, compared by identity
    or handed to unknown code. `sites` are the (producer, consumer) calls a host makes."""

    def __init__(self, fn: Function, role: str, funcs: dict[str, Function], cds: dict[str, ClassDecl],
                 R: dict[str, tuple], P: dict[str, str], K: set[str]):
        self.fn, self.role, self.funcs, self.cds, self.R, self.P, self.K = fn, role, funcs, cds, R, P, K
        self.ok = True
        self.sites: list[tuple[str, str]] = []
        self.ptr: dict[str, str | None] = {}            # consumer: pointer parameter / local -> class
        self.scalars = {p.name: p.type for p in fn.params if isinstance(p, Param)}
        self.scalars.update(fn.locals)
        # SPEC N-12c step 1 (#440): a host's OBJ locals are region locals (`t = make(d); ... check(t)`):
        # local -> its producers; `defined` is the set definitely assigned at the statement being scanned
        self.rlocals: dict[str, set[str]] = {}
        self.defined: set[str] = set()

    def fail(self) -> None:
        self.ok = False

    def lfail(self) -> None:
        """A refusal of the region-local rule (SPEC N-12c step 1): kept apart so a mutation test can
        disable exactly this rule."""
        self.fail()

    def init_rlocals(self) -> None:
        """A host's OBJ local is a region local only when every assignment to it is a plain `Assign` of a
        producer `Call` (one class for all of them) and the function holds no snapshot, no continuation
        and no virtual object (no path can write it back to an interpreter frame). Its reads are checked
        where they appear: only as the region argument of a consumer call, after a definite assignment."""
        fn = self.fn
        objs = [n for n, t in fn.locals.items() if t is Type.OBJ]
        if not objs:
            return
        if self.role != "h" or fn.entry_globals or fn.resumes or fn.virtual:
            self.lfail()
            return
        for n in objs:
            self.rlocals[n] = set()
        for st in _nodes(fn.body):
            if type(st) is Assign and st.target in self.rlocals:
                v = st.value
                if type(v) is Call and v.function in self.P and v.type is Type.OBJ and not v.redo \
                        and len(v.args) == len(self.funcs[v.function].params):
                    self.rlocals[st.target].add(v.function)
                else:
                    self.lfail()
            elif isinstance(st, ir.Stmt) and getattr(st, "target", None) in self.rlocals:
                self.lfail()                     # bound by anything but an Assign (a loop variable, ...)
        for n, ps in self.rlocals.items():
            if len({self.P[p] for p in ps}) != 1:
                self.lfail()                     # never assigned, or producers of two classes

    def field_kind(self, cls: str, field: str):
        lay, cd = self.R.get(cls), self.cds.get(cls)
        if lay is None or cd is None or field not in cd.fields:
            return None
        return lay[cd.fields.index(field)]

    # -- pointer expressions (consumer only) --

    def ptrclass(self, e: object) -> tuple[bool, str | None]:
        """(True, class | None) when `e` is a pointer expression of a consumer: a pointer parameter or
        local, a `CheckExact` of one (a NULL test), or a pointer-kind `FieldGet` of one."""
        t = type(e)
        if self.role != "c":
            return False, None
        if t is Local and e.type is Type.OBJ and e.name in self.ptr:
            return True, self.ptr[e.name]
        if t is CheckExact:
            ok, c = self.ptrclass(e.obj)
            return (True, c) if ok and c is not None and c == e.cls else (False, None)
        if t is FieldGet:
            ok, c = self.ptrclass(e.obj)
            kind = self.field_kind(e.cls, e.field) if ok and c == e.cls else None
            if kind is not None and kind[0] == "ref":
                return True, kind[1]
        return False, None

    def infer_ptrs(self) -> None:
        for p in self.fn.params:
            if isinstance(p, Param) and p.type is Type.OBJ:
                if p.cls in self.R and not p.optional:
                    self.ptr[p.name] = p.cls
                else:
                    self.fail()
        for _ in range(8):
            changed = False
            for st in _nodes(self.fn.body):
                if type(st) is Assign and self.scalars.get(st.target) is Type.OBJ and st.target not in self.ptr:
                    ok, c = self.ptrclass(st.value)
                    if ok:
                        self.ptr[st.target] = c
                        changed = True
            if not changed:
                break
        for st in _nodes(self.fn.body):          # every assignment agrees with the one class of its target
            if type(st) is Assign and self.scalars.get(st.target) is Type.OBJ:
                ok, c = self.ptrclass(st.value)
                if not ok or self.ptr.get(st.target, "?") != c:
                    self.fail()
        for name, t in self.scalars.items():
            if t is Type.OBJ and name not in self.ptr:
                self.fail()

    # -- expressions --

    def sc(self, e: object) -> None:
        """A scalar-valued expression."""
        t = type(e)
        et = getattr(e, "type", None)
        if t not in _REGION_OK or t in _REGION_ARRAY_NODES or et not in _REGION_SCALARS:
            self.fail()
            return
        if t is Const or t is Local:
            return
        if t is Unbox:
            op = e.operand
            if type(op) is FieldGet:
                ok, c = self.ptrclass(op.obj)
                kind = self.field_kind(op.cls, op.field) if ok and c == op.cls else None
                if kind is not None and kind == ir.REGION_SCALAR_KINDS.get(e.type):
                    return
            self.fail()
            return
        if t is Call:
            self.call(e)
            return
        if t is Is:
            if (_is_none(e.right) and self.ptrclass(e.left)[0]) or (_is_none(e.left) and self.ptrclass(e.right)[0]):
                return
            self.fail()
            return
        if t is IsExact:
            ok, c = self.ptrclass(e.obj)
            if not (ok and c == e.cls):
                self.fail()
            return
        for x in _exprs_of(e):
            self.sc(x)

    def call(self, e: Call) -> None:
        g = self.funcs.get(e.function)
        if g is None or e.redo or len(e.args) != len(g.params) or e.function in self.P:
            self.fail()                         # (a producer's value is only a New / Return / site argument)
            return
        if e.function in self.K:
            if self.role == "p":
                self.fail()
                return
            for p, a in zip(g.params, e.args):
                if not isinstance(p, Param):
                    self.fail()
                elif p.type is Type.OBJ:
                    if self.role == "c":
                        ok, c = self.ptrclass(a)
                        if not (ok and c == p.cls):
                            self.fail()
                    elif (self.role == "h" and type(a) is Local and a.name in self.rlocals
                          and a.type is Type.OBJ and self.rlocals[a.name]
                          and {self.P[x] for x in self.rlocals[a.name]} == {p.cls}):
                        if a.name not in self.defined:
                            self.lfail()         # read before a definite assignment
                        self.sites.extend((x, e.function) for x in sorted(self.rlocals[a.name]))
                    elif (type(a) is Call and a.function in self.P and self.P[a.function] == p.cls
                          and a.type is Type.OBJ and not a.redo
                          and len(a.args) == len(self.funcs[a.function].params)):
                        for x in a.args:
                            self.sc(x)
                        self.sites.append((a.function, e.function))
                    else:
                        self.fail()
                else:
                    self.sc(a)
            return
        # any other pure compiled function with scalar parameters and a scalar result
        if not (g.pure is True and g.returns in _REGION_SCALARS
                and all(isinstance(p, Param) and p.type in _REGION_SCALARS for p in g.params)):
            self.fail()
            return
        for a in e.args:
            self.sc(a)

    def ref(self, e: object, cls: str | None) -> None:
        """A value of a region class built here (a producer's `Return`, a `New` argument): a `New`, or a
        `Call` of a producer, of class `cls`."""
        t = type(e)
        if t is New and e.cls in self.R and (cls is None or e.cls == cls):
            lay = self.R[e.cls]
            if len(e.args) != len(lay):
                self.fail()
                return
            for a, kind in zip(e.args, lay):
                if isinstance(kind, str):
                    if type(a) is Box and a.np is None and ir.REGION_SCALAR_KINDS.get(a.operand.type) == kind:
                        self.sc(a.operand)
                    else:
                        self.fail()
                elif not _is_none(a):
                    self.ref(a, kind[1])
            return
        if t is Call and e.function in self.P and (cls is None or self.P[e.function] == cls) \
                and e.type is Type.OBJ and not e.redo and len(e.args) == len(self.funcs[e.function].params):
            for a in e.args:
                self.sc(a)
            return
        self.fail()

    # -- statements --

    def block(self, body: object) -> None:
        if not isinstance(body, tuple):
            self.fail()
            return
        for st in body:
            t = type(st)
            if t not in _REGION_STMTS:
                self.fail()
            elif t is Assign:
                target = self.scalars.get(st.target)
                if target is Type.OBJ and st.target in self.rlocals:
                    for x in st.value.args if type(st.value) is Call else ():
                        self.sc(x)               # (the shape was checked by init_rlocals)
                    self.defined.add(st.target)
                elif target is Type.OBJ:
                    if not self.ptrclass(st.value)[0]:
                        self.fail()
                elif target in _REGION_SCALARS:
                    self.sc(st.value)
                else:
                    self.fail()
            elif t is If:
                self.sc(st.cond)
                before = set(self.defined)
                self.block(st.then)
                then = self.defined
                self.defined = set(before)
                self.block(st.orelse)
                self.defined &= then             # definitely assigned after: on both branches
            elif t is While:
                self.sc(st.cond)
                before = set(self.defined)
                self.block(st.body)
                self.defined = before            # the body may run zero times
            elif t is ForRange:
                if st.par is not None or self.scalars.get(st.var) not in _REGION_SCALARS:
                    self.fail()
                self.sc(st.start)
                self.sc(st.stop)
                before = set(self.defined)
                self.block(st.body)
                self.defined = before
            elif t is Return:
                if st.value is None:
                    self.fail()
                elif self.role == "p":
                    self.ref(st.value, self.P.get(self.fn.name))
                else:
                    self.sc(st.value)

    def run(self) -> "_RegionScan":
        """Every condition is checked, none returns early: `fail` is the one place a function is refused."""
        fn = self.fn
        if fn.pure is not True or fn.owner is not None or (fn.entry_globals and self.role != "h"):
            self.fail()
        for p in fn.params:
            if not isinstance(p, Param) or (p.type not in _REGION_SCALARS and not (
                    p.type is Type.OBJ and self.role == "c" and p.cls is not None)):
                self.fail()
        if any(t not in _REGION_SCALARS and t is not Type.OBJ for t in fn.locals.values()):
            self.fail()
        if self.role == "h":
            self.init_rlocals()
        elif self.role == "p" and any(t is Type.OBJ for t in fn.locals.values()):
            self.fail()
        if (fn.returns is Type.OBJ) != (self.role == "p") or (
                self.role != "p" and fn.returns not in _REGION_SCALARS):
            self.fail()
        if self.role == "c":
            self.infer_ptrs()
        self.block(fn.body)
        return self


def _producer_class(fn: Function, known: dict[str, str]) -> str | None:
    """The one class every `Return` of `fn` builds: a `New`, or a `Call` of a producer whose class is
    already `known`; a `Call` of a not yet known one is skipped, anything else is no producer."""
    classes: set = set()
    for st in _nodes(fn.body):
        if type(st) is Return:
            v = st.value
            if type(v) is New:
                classes.add(v.cls)
            elif type(v) is Call:
                if v.function in known:
                    classes.add(known[v.function])
            else:
                return None
    return next(iter(classes)) if len(classes) == 1 else None


def _region_analysis(funcs: dict[str, Function], cds: dict[str, ClassDecl]
                     ) -> tuple[dict[str, tuple[str, ...]], tuple[str, ...]]:
    """(host -> the producers it opens a region for, the producers and consumers that need a region
    entry), recomputed from the proved functions alone (SPEC N-12b). A greatest fixpoint: start from every
    class and function of the right shape, remove what fails a scan, repeat until nothing changes."""
    written = {n.cls for f in funcs.values() for n in _nodes(f.body) if type(n) is FieldSet}
    R: dict[str, tuple] = {n: () for n, cd in cds.items()
                           if cd.trivial_init and cd.fields and not cd.has_del and n not in written}
    P: dict[str, str] = {}
    K: set[str] = set()
    for n, f in funcs.items():
        if f.pure is True and f.owner is None and isinstance(f.body, tuple):
            if f.returns is Type.OBJ and all(isinstance(p, Param) and p.type in _REGION_SCALARS
                                             for p in f.params):
                P[n] = ""
            elif f.returns in _REGION_SCALARS and any(isinstance(p, Param) and p.type is Type.OBJ
                                                      for p in f.params):
                K.add(n)
    while True:
        before = (frozenset(R), frozenset(P), frozenset(K))
        known: dict[str, str] = {}
        for _ in range(len(P) + 1):
            for n in P:
                c = _producer_class(funcs[n], known)
                if c is not None:
                    known[n] = c
        P = {n: c for n, c in known.items() if c in R and n in P}

        def ref_class(a: object):
            if type(a) is New:
                return a.cls if a.cls in R else None
            return P.get(a.function) if type(a) is Call else None

        kinds = ir.region_field_kinds(funcs.values(), ref_class)
        for c in list(R):
            lay = ir.region_field_layout(kinds[c]) if c in kinds else None
            if lay is None or any(isinstance(k, tuple) and k[1] is not None and k[1] not in R for k in lay):
                del R[c]
            else:
                R[c] = lay
        for n in list(P):
            if not _RegionScan(funcs[n], "p", funcs, cds, R, P, K).run().ok:
                del P[n]
        for n in list(K):
            if not _RegionScan(funcs[n], "c", funcs, cds, R, P, K).run().ok:
                K.discard(n)
        if before == (frozenset(R), frozenset(P), frozenset(K)):
            break
    hosts: dict[str, tuple[str, ...]] = {}
    used: set[str] = set()
    if P and K:
        for n, f in funcs.items():
            s = _RegionScan(f, "h", funcs, cds, R, P, K).run()
            if s.ok and s.sites:
                hosts[n] = tuple(sorted({p for p, _ in s.sites}))
                used.update(x for site in s.sites for x in site)
    todo = list(used)
    while todo:
        for x in _nodes(funcs[todo.pop()].body):
            if type(x) is Call and (x.function in P or x.function in K) and x.function not in used:
                used.add(x.function)
                todo.append(x.function)
    return hosts, tuple(sorted(used))


def _assigned(body: object, counts: dict[str, int] | None = None) -> dict[str, int]:
    """Every name assigned by an Assign statement anywhere in `body` (nested blocks included), with
    the number of Assign statements. Tolerates a malformed body (the checker reports it)."""
    counts = {} if counts is None else counts
    if isinstance(body, tuple):
        for st in body:
            cls = type(st)
            if cls is Assign:
                counts[st.target] = counts.get(st.target, 0) + 1
            elif cls is If:
                _assigned(st.then, counts)
                _assigned(st.orelse, counts)
            elif cls in (While, ForRange, ForObj, ForStr, ForObjList, ForDict, ForDictList):
                _assigned(st.body, counts)
            elif cls is Try:                                # tier S3b
                _assigned(st.body, counts)
                _assigned(st.orelse, counts)
                for h in st.handlers:
                    _assigned(h.body, counts)
                _assigned(st.final, counts)
    return counts


def _assigned_values(body: object, out: dict[str, list[object]]) -> None:
    """Every Assign value in `body`, by target (tolerates a malformed body)."""
    if isinstance(body, tuple):
        for st in body:
            cls = type(st)
            if cls is Assign:
                out.setdefault(st.target, []).append(st.value)
            elif cls is Unpack:
                for t in st.targets if isinstance(st.targets, tuple) else ():
                    out.setdefault(t, []).append(st)    # AOT mode: not an expression, no interval of its own
            elif cls is If:
                _assigned_values(st.then, out)
                _assigned_values(st.orelse, out)
            elif cls is Try:                                # tier S3b
                _assigned_values(st.body, out)
                _assigned_values(st.orelse, out)
                for h in st.handlers:
                    _assigned_values(h.body, out)
                _assigned_values(st.final, out)
            elif cls is ExcBind:
                for t in (st.text, st.cls, st.argk, st.rtext, st.repr, st.name):
                    if t is not None:
                        out.setdefault(t, []).append(st)    # filled by the runtime: no interval of its own
            elif cls in (While, ForRange, ForStr, ForObjList, ForDictList):
                _assigned_values(st.body, out)
            elif cls is ForDict:
                for t, _ in ir.dict_bound(st):
                    if isinstance(t, str):
                        out.setdefault(t, []).append(st)    # bound by the loop: no interval of its own
                _assigned_values(st.body, out)
            elif cls is DictPopItem:
                for t, _ in ir.dict_bound(st):
                    if isinstance(t, str):
                        out.setdefault(t, []).append(st)    # an entry of the dict: no interval of its own
            elif cls is ForObj:
                for t in st.targets if isinstance(st.targets, tuple) else ():
                    out.setdefault(t, []).append(st)   # not a New: ends form (e) for the target
                _assigned_values(st.body, out)


def _loop_vars(body: object) -> set[str]:
    out: set[str] = set()
    if isinstance(body, tuple):
        for st in body:
            cls = type(st)
            if cls is If:
                out |= _loop_vars(st.then) | _loop_vars(st.orelse)
            elif cls is Try:                                # tier S3b
                out |= _loop_vars(st.body) | _loop_vars(st.orelse)
                for h in st.handlers:
                    out |= _loop_vars(h.body)
                out |= _loop_vars(st.final)
            elif cls in (While, ForObj, ForObjList):
                out |= _loop_vars(st.body)
            elif cls is ForDictList:
                out |= ({st.var} if isinstance(st.var, str) else set()) | _loop_vars(st.body)
            elif cls in (ForStr, ForDict):
                out |= {v for v in (getattr(st, "var", None), getattr(st, "key_var", None),
                                    getattr(st, "value_var", None)) if isinstance(v, str)}
                if cls is ForDict:
                    out |= {v for v, _ in ir.dict_bound(st) if isinstance(v, str)}
                out |= _loop_vars(st.body)
            elif cls is ForRange:
                out.add(st.var)
                out |= _loop_vars(st.body)
    return out


def _assigned_names(body: object) -> set[str]:
    """Every local assigned anywhere in `body` by an Assign or as a loop variable."""
    out: set[str] = set()
    if isinstance(body, tuple):
        for st in body:
            cls = type(st)
            if cls is Assign:
                out.add(st.target)
            elif cls is Unpack:
                out |= set(st.targets) if isinstance(st.targets, tuple) else set()
            elif cls is DictPopItem:
                out |= {v for v, _ in ir.dict_bound(st) if isinstance(v, str)}
            elif cls is If:
                out |= _assigned_names(st.then) | _assigned_names(st.orelse)
            elif cls is Try:                                # tier S3b
                out |= _assigned_names(st.body) | _assigned_names(st.orelse)
                for h in st.handlers:
                    out |= _assigned_names(h.body)
                out |= _assigned_names(st.final)
            elif cls is ExcBind:
                out |= {t for t in (st.text, st.cls, st.argk, st.rtext, st.repr, st.name) if t is not None}
            elif cls is While:
                out |= _assigned_names(st.body)
            elif cls is ForObj:
                out |= set(st.targets) if isinstance(st.targets, tuple) else set()
                out |= _assigned_names(st.body)
            elif cls is ForRange:
                out.add(st.var)
                out |= _assigned_names(st.body)
            elif cls in (ForStr, ForObjList, ForDict, ForDictList):     # AOT mode: the variables, and what the body assigns
                out |= {v for v in (getattr(st, "var", None), getattr(st, "key_var", None),
                                    getattr(st, "value_var", None)) if isinstance(v, str)}
                if cls is ForDict:
                    out |= {v for v, _ in ir.dict_bound(st) if isinstance(v, str)}
                out |= _assigned_names(st.body)
    return out


def _plain_str(v: object) -> bool:
    """A str the generated C source carries exactly: it encodes to UTF-8 and has no NUL."""
    if type(v) is not str or "\0" in v:
        return False
    try:
        v.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _meet_interval(a: tuple[int, int], b: tuple[int, int] | None) -> tuple[int, int]:
    """`a` narrowed by `b`; an empty meet (unreachable code) leaves `a`, which is still sound."""
    if b is None:
        return a
    lo, hi = max(a[0], b[0]), min(a[1], b[1])
    return (lo, hi) if lo <= hi else a


def _narrow(facts: dict[str, tuple[int, int]], name: str, iv: tuple[int, int] | None) -> None:
    if iv is None:
        return
    cur = facts.get(name)
    facts[name] = iv if cur is None else _meet_interval(cur, iv)


def _bound(kind: CompareKind, other: tuple[int, int]) -> tuple[int, int] | None:
    """The interval of `x` when `x <kind> e` is true and `e` lies in `other`."""
    lo, hi = other
    if kind is CompareKind.LT:
        out = (_I64_MIN, hi - 1)
    elif kind is CompareKind.LE:
        out = (_I64_MIN, hi)
    elif kind is CompareKind.GT:
        out = (lo + 1, _I64_MAX)
    elif kind is CompareKind.GE:
        out = (lo, _I64_MAX)
    elif kind is CompareKind.EQ:
        out = (lo, hi)
    else:
        return None
    return out if out[0] <= out[1] else None


def _div_interval(op: BinOpKind, a: tuple[int, int], b: tuple[int, int]) -> tuple[int, int]:
    """The result interval of I64 FLOORDIV / MOD (an operation that completes: a zero divisor
    raises and -2**63 // -1 deopts, so neither yields a value). MOD: [0, hi(b) - 1] for a positive
    divisor, [lo(b) + 1, 0] for a negative one, else |result| < max |b|. FLOORDIV: for a divisor
    that keeps its sign the extremes are at the corners; else |result| <= max |a|."""
    if op is BinOpKind.MOD:
        if b[0] > 0:
            return (0, b[1] - 1)
        if b[1] < 0:
            return (b[0] + 1, 0)
        d = max(abs(b[0]), abs(b[1]), 1)
        return (-(d - 1), d - 1)
    if b[0] > 0 or b[1] < 0:
        corners = [x // y for x in a for y in b]
        return (min(corners), max(corners))
    m = max(abs(a[0]), abs(a[1]))
    return (-m, m)


def _join_interval(a: tuple[int, int] | None, b: tuple[int, int]) -> tuple[int, int]:
    return b if a is None else (min(a[0], b[0]), max(a[1], b[1]))


def _exact(op: BinOpKind, a: tuple[int, int], b: tuple[int, int]) -> tuple[int, int]:
    """The exact (unbounded) result interval of ADD/SUB/MUL on operand intervals."""
    if op is BinOpKind.ADD:
        return a[0] + b[0], a[1] + b[1]
    if op is BinOpKind.SUB:
        return a[0] - b[1], a[1] - b[0]
    products = (a[0] * b[0], a[0] * b[1], a[1] * b[0], a[1] * b[1])
    return min(products), max(products)


def _bound_sound(kind: CompareKind, other: tuple) -> tuple | None:
    """`_bound` for the sound re-proof: the side a comparison does not bound is unbounded."""
    lo, hi = other
    if kind is CompareKind.LT:
        out = (-_INF, hi - 1)
    elif kind is CompareKind.LE:
        out = (-_INF, hi)
    elif kind is CompareKind.GT:
        out = (lo + 1, _INF)
    elif kind is CompareKind.GE:
        out = (lo, _INF)
    elif kind is CompareKind.EQ:
        out = (lo, hi)
    else:
        return None
    return out if out[0] <= out[1] else None


def _exact_sound(op: BinOpKind, a: tuple, b: tuple) -> tuple:
    """`_exact` on intervals that may be unbounded (a zero endpoint times an unbounded one is zero: every value of
    the intervals is an integer, so x * 0 == 0 for each)."""
    if op is BinOpKind.ADD:
        return a[0] + b[0], a[1] + b[1]
    if op is BinOpKind.SUB:
        return a[0] - b[1], a[1] - b[0]

    def mul(x, y):
        return 0 if x == 0 or y == 0 else x * y
    products = (mul(a[0], b[0]), mul(a[0], b[1]), mul(a[1], b[0]), mul(a[1], b[1]))
    return min(products), max(products)


def _sound_cap(iv: tuple) -> tuple:
    """An endpoint beyond +-2**128 is unbounded (sound: it only widens); a malformed interval says nothing."""
    lo, hi = iv
    if lo != lo or hi != hi or lo == _INF or hi == -_INF:      # NaN, or an endpoint on the wrong side
        return _WIDE
    if lo < -_SOUND_CAP:
        lo = -_INF
    if hi > _SOUND_CAP:
        hi = _INF
    return (lo, hi)


def _inside(iv: tuple) -> bool:
    """The interval lies inside the i64 range."""
    return _I64_MIN <= iv[0] and iv[1] <= _I64_MAX


def _prove(g: Function, sigs: dict[str, Function], classes: dict[str, ClassDecl],
           aot: bool = False, sound=None) -> tuple[_Checker, Function]:
    """Check `g`, first computing the interval of every eligible local (Local variables and
    guards): walks of the body repeat, each reading the intervals found by the one before, until
    they stop growing (a bound still growing from round `_WIDEN_FROM` jumps to the i64 limit). The
    result is a fixed point, so every assigned value lies inside its local's interval. If it does
    not settle in `_ROUNDS` walks, every eligible local is full range."""
    known: dict[str, tuple[int, int]] = {}
    for rnd in range(_ROUNDS):
        c = _Checker(g, sigs, classes, known, True, aot=aot, sound=sound)
        rebuilt = c.run()
        if not c.eligible:
            return c, rebuilt
        grown = dict(known)
        for name in c.eligible:
            iv = c.contrib.get(name)
            if iv is None:
                continue
            old = known.get(name)
            if old is None:
                grown[name] = iv
                continue
            if sound is None:
                lo = old[0] if iv[0] >= old[0] else (_I64_MIN if rnd >= _WIDEN_FROM else iv[0])
                hi = old[1] if iv[1] <= old[1] else (_I64_MAX if rnd >= _WIDEN_FROM else iv[1])
            else:
                # the sound re-proof: to the i64 limit while the value found fits, then unbounded
                lo = old[0] if iv[0] >= old[0] else (iv[0] if rnd < _WIDEN_FROM else
                                                     _I64_MIN if iv[0] >= _I64_MIN else -_INF)
                hi = old[1] if iv[1] <= old[1] else (iv[1] if rnd < _WIDEN_FROM else
                                                     _I64_MAX if iv[1] <= _I64_MAX else _INF)
            grown[name] = (lo, hi)
        if grown == known:
            absent = c.eligible - set(known)
            if not absent:
                return c, rebuilt
            for name in absent:         # never given an interval: nothing is known about it
                grown[name] = _FULL if sound is None else _WIDE
        known = grown
    c = _Checker(g, sigs, classes, {}, False, aot=aot, sound=sound)
    return c, c.run()


_PARAM_ROUNDS = 6     # passes of `sound_proofs` that narrow the parameter intervals
# Narrow versions (#443, design typedpython-aot.md 5.1 (2); `aot/narrow.py`): the int parameters of the second version
# of a function lie inside [-NARROW_BOUND, NARROW_BOUND]; a call enters it only after testing its arguments, or where
# the re-proof proves them inside (`sound_proofs` records that for the `Call` node). runtime/tp_aot_int.h has the
# same number.
NARROW_BOUND = 2 ** 30


def _ir_nodes(node):
    """`node` and every IR node under it (fields that are nodes, or tuples of nodes, to any depth)."""
    yield node
    for fl in dataclasses.fields(node):
        stack = [getattr(node, fl.name)]
        while stack:
            v = stack.pop()
            if isinstance(v, tuple):
                stack.extend(v)
            elif isinstance(v, (ir.Expr, ir.Stmt)):
                yield from _ir_nodes(v)


def _names_bound(node) -> set[str]:
    """Every string a node under `node` other than a `Local` carries (a name, or a tuple of names, to any depth): a
    superset of the names the code can bind. A parameter that is not among them is never rebound."""
    out: set[str] = set()
    for n in _ir_nodes(node):
        if type(n) is Local:
            continue
        for fl in dataclasses.fields(n):
            stack = [getattr(n, fl.name)]
            while stack:
                v = stack.pop()
                if isinstance(v, str):
                    out.add(v)
                elif isinstance(v, tuple):
                    stack.extend(v)
    return out


class _WithParamIntervals:
    """The oracle of `sound_proofs` with the parameter intervals of one pass added."""

    def __init__(self, oracle, intervals: dict[tuple[str, str], tuple]) -> None:
        self.raw_name = oracle.raw_name
        self.raw_return = oracle.raw_return
        self.raw_element = oracle.raw_element
        self.intervals = intervals

    def param_interval(self, fn: str, name: str):
        return self.intervals.get((fn, name))


def sound_proofs(module: Module, oracle, closed: bool = False,
                 seeds: dict[tuple[str, str], tuple] | None = None) -> dict[int, bool]:
    """The sound re-proof of the AOT mode (module docstring, #462): `module` is the output of `verify(m, aot=True)`;
    `oracle.raw_name(function, name)` / `oracle.raw_return(function)` say which I64 names and returns hold an
    int64, `oracle.raw_element(function, list)` whether the elements of a list do (`aot/rep.py`). Returns, for every `proven` int operation and every Index / StoreIndex of the module's
    functions (by `id` of the node), whether it is proved under intervals that hold of unbounded integers. Only
    `aot/rep.py` calls this; `verify()` never does."""
    sigs = {f.name: f for f in module.functions}
    classes, _ = _check_classes(module, set(sigs), [])

    def one_pass(o):
        out: dict[int, bool] = {}
        passed: dict[tuple[str, str], tuple] = {}
        seen: set[int] = set()
        for g in module.functions:
            c, _ = _prove(g, sigs, classes, True, o)
            out.update(c.sound_ok)
            seen |= c.call_seen
            for key, iv in c.call_ivs.items():
                passed[key] = _join_interval(passed.get(key), iv)
        return out, passed, seen

    if not closed:
        return one_pass(oracle)[0]
    # Parameter intervals (#443, design typedpython-aot.md 5.1; agent proposal, not owner-confirmed). `closed`: the
    # module is a whole program (an executable), so a module-level function is entered only through the `Call` nodes
    # of the module. The interval of an int parameter of such a function is then the join of the intervals of the
    # arguments at all of them. A pass computes those joins under the intervals of the pass before; the first pass
    # has none (a parameter is "any int64" or unbounded, as it always was). Every pass is sound on its own, by
    # induction over the execution: if every parameter value lies inside the intervals a pass assumed, every interval
    # that pass computed holds, so every argument, and with it the next parameter value, lies inside the joins. So
    # stopping after any pass is sound, and no widening is needed.
    # Left as they were: a method (entered by dispatch, `New`, a thread's start, a finalizer), a function no `Call`
    # names (the entry), a function with a `Call` node the walk did not read, and a parameter the body may rebind.
    calls: dict[str, set[int]] = {}
    for g in module.functions:
        for s in g.body:
            for n in _ir_nodes(s):
                if type(n) is Call:
                    calls.setdefault(n.function, set()).add(id(n))
    stable: dict[str, set[str]] = {}
    for g in module.functions:
        if g.owner is None and "." not in g.name and g.name in calls:
            bound: set[str] = set()
            for s in g.body:
                bound |= _names_bound(s)
            stable[g.name] = {p.name for p in g.params
                              if type(p) is Param and p.type is Type.I64 and p.name not in bound}
    # `seeds` (narrow versions, `aot/narrow.py`): intervals that hold of a parameter by construction, because every
    # entry of that function tests them or is proved inside them. They hold in every pass. A seeded parameter the
    # body may rebind is left out, as above.
    fixed: dict[tuple[str, str], tuple] = {}
    for g in module.functions:
        mine = [p for p in g.params if type(p) is Param and p.type is Type.I64 and (g.name, p.name) in (seeds or {})]
        if mine:
            bound = set()
            for s in g.body:
                bound |= _names_bound(s)
            fixed.update({(g.name, p.name): seeds[(g.name, p.name)] for p in mine if p.name not in bound})
    intervals: dict[tuple[str, str], tuple] = dict(fixed)
    out, passed, seen = one_pass(_WithParamIntervals(oracle, intervals))
    for _ in range(_PARAM_ROUNDS):
        found = {(fn, p): passed[(fn, p)] for fn, names in stable.items() if calls[fn] <= seen
                 for p in names if (fn, p) in passed and passed[(fn, p)] != _WIDE}
        found.update(fixed)
        if found == intervals:
            break
        intervals = found
        out, passed, seen = one_pass(_WithParamIntervals(oracle, intervals))
    return out


def verify(module: Module, *, aot: bool = False) -> tuple[Module, list[Diagnostic]]:
    """Prove each function of `module`; return the module of proved functions (with proven bounds
    marked) and every diagnostic. Rejected functions move to `skipped` with the reason. `aot=True` is
    the AOT mode (module docstring "AOT mode"), for IR from `frontend.lower(path, aot=True)`."""
    diags: list[Diagnostic] = []
    reasons: dict[str, str] = {}
    functions = module.functions if isinstance(module.functions, tuple) else ()

    def reject(fn_name: str, line: int, rule: str, message: str) -> None:
        d = Diagnostic(fn_name, rule, message, line)
        if d not in diags:
            diags.append(d)
        reasons.setdefault(fn_name, f"{rule}: {message}")

    named: dict[str, list[Function]] = {}
    for g in functions:
        if type(g) is not Function:
            reject(getattr(g, "name", repr(g)), getattr(g, "source_line", 0), UNKNOWN,
                   f"{type(g).__name__} is not an ir Function")
            continue
        named.setdefault(g.name, []).append(g)
    for name, gs in named.items():
        if len(gs) > 1:
            for g in gs:
                reject(name, g.source_line, STRUCTURE, f"function '{name}' is defined "
                                                       f"{len(gs)} times")
    sigs = {name: gs[0] for name, gs in named.items() if len(gs) == 1}
    classes, skipped_classes = _check_classes(module, set(named), diags)
    for name, g in sigs.items():
        problem = _owner_problem(g, classes)
        if problem is not None:
            reject(name, g.source_line, CLASS, problem)

    checked: dict[str, Function] = {}
    callees: dict[str, set[str]] = {}
    open_why: dict[str, str] = {}          # a function that runs user code -> why
    slow_why: dict[str, str] = {}          # a function whose slow paths can run user code -> why
    wait_why: dict[str, str] = {}          # a function with a node that can wait for a lock (#390)
    shared_why: dict[str, str] = {}        # a function that reads state another thread can change (#414)
    for name, g in sigs.items():
        c, rebuilt = _prove(g, sigs, classes, aot)
        for d in c.diags:
            reject(d.function, d.source_line, d.rule, d.message)
        checked[name] = rebuilt
        callees[name] = c.callees
        if c.opens:
            open_why[name] = c.opens[0]
        if c.slow_user:
            slow_why[name] = c.slow_user[0]
        if c.waits:
            wait_why[name] = c.waits[0]
        if c.shared:
            shared_why[name] = c.shared[0]

    # Closedness (entry_globals): a fixpoint over the call graph.
    changed = True
    while changed:
        changed = False
        for name, cs in callees.items():
            if name not in open_why:
                bad = sorted(c for c in cs if c in open_why)
                if bad:
                    open_why[name] = f"calls '{bad[0]}', which runs user code ({open_why[bad[0]]})"
                    changed = True
    for name, g in sigs.items():
        if name in open_why and isinstance(g.entry_globals, tuple) and g.entry_globals:
            reject(name, g.source_line, ENTRY_OPEN,
                   f"has entry globals but is not closed: {open_why[name]}")

    # ArrayParam (#203): the list is copied in and written back, so nothing may run user code while
    # the copy is live: user code could read or change the list. Closed as above, and also no
    # FieldGet/New, whose slow paths run user code after a class change, anywhere in the call tree.
    array_why = dict(open_why)
    for name, why in slow_why.items():
        array_why.setdefault(name, why)
    changed = True
    while changed:
        changed = False
        for name, cs in callees.items():
            if name not in array_why:
                bad = sorted(c for c in cs if c in array_why)
                if bad:
                    array_why[name] = f"calls '{bad[0]}', which can run user code ({array_why[bad[0]]})"
                    changed = True
    for name, g in sigs.items():
        if not aot and name in array_why and any(isinstance(p, ArrayParam) for p in g.params):
            reject(name, g.source_line, ARRAY_OPEN,
                   f"holds a list copy-in but can run user code: {array_why[name]}")

    # #390: a function holding one or two lists keeps their critical section from the copy-in to the
    # write-back. A wait for another object's lock inside that window detaches the thread, which
    # suspends the section (CPython releases it), so another thread could write the list and the
    # write-back would overwrite it. Its own entry globals are read before the lock (cgen); nothing in
    # its call tree may look up a dict. A Call whose callee deopts must not redo it interpreted inside
    # the window either (item 5): such a function with an effect leaves through a statement exit, and
    # one that has none for a Call stays interpreted (`_stmt_exit_problem`).
    changed = True
    while changed:
        changed = False
        for name, cs in callees.items():
            if name not in wait_why:
                bad = sorted(c for c in cs if c in wait_why)
                if bad:
                    wait_why[name] = f"{wait_why[bad[0]]}, in '{bad[0]}'"
                    changed = True
    for name, g in sigs.items():
        if not aot and name in wait_why and not ir.direct_lists(g) and any(
                isinstance(p, ArrayParam) and p.buffer is None for p in g.params):
            reject(name, g.source_line, ARRAY_WAIT,
                   f"holds its lists' critical section, and {wait_why[name]} can wait for another "
                   f"object's critical section inside it, which would suspend it")

    # #414 (SPEC N-8, agent proposal, not confirmed): entry globals are read once at entry, the
    # interpreter reads a global at every use. A function that cannot redo its call (it holds list
    # copies, or has an effect) may therefore read nothing else that another thread can change after
    # entry, anywhere in its call tree: a thread that rebinds the global and then writes that state would
    # let it combine the old value with the new state. A pure function without lists is checked at run
    # time instead (cgen: the dict-watcher epoch around the call). With lists every such read is refused
    # by array-wait / array-open already; this rule keeps that true if those are relaxed.
    changed = True
    while changed:
        changed = False
        for name, cs in callees.items():
            if name not in shared_why:
                bad = sorted(c for c in cs if c in shared_why)
                if bad:
                    shared_why[name] = f"{shared_why[bad[0]]}, in '{bad[0]}'"
                    changed = True
    for name, g in sigs.items():
        eg = g.entry_globals if isinstance(g.entry_globals, tuple) else ()
        if eg and name in shared_why and (g.pure is not True or resume.holds_lists(g)):
            reject(name, g.source_line, ENTRY_ORDER,
                   f"reads its entry globals once at entry and {shared_why[name]} after it, which another "
                   f"thread can write after rebinding one of them; this function cannot redo the call "
                   f"(#414)")

    for name, g in checked.items():
        if not aot and resume.needs_stmt_exits(g):
            why = _stmt_exit_problem(g, sigs)
            if ir.direct_writer(g):
                # #255 (d2): the same statement exits, for element reads and globals too
                why = why if why is not None else _writer_callee_problem(name, callees, sigs)
                if why is not None:
                    reject(name, g.source_line, ARRAY_DIRECT,
                           f"reads and stores its three or more lists element by element and {why}")
            elif why is not None:
                reject(name, g.source_line, ARRAY_WAIT,
                       f"holds its lists' critical section and {why}")

    # A call cycle (direct or mutual recursion) is legal: every compiled impl function counts its
    # frame at entry (tp_enter_call), so recursion ends in RecursionError where CPython raises it
    # and the C stack cannot overflow (issue #57). Purity and may_deopt flow through the cycle as
    # through any Call: each flag is proved on the function's own body against its callees'
    # declared flags, so a cycle through a may_deopt callee is legal only in a pure function.

    # A call into a function that is not compiled cannot be a C call: propagate to a fixpoint. Then the
    # regions (SPEC N-12b) are recomputed over the survivors; a function that declares regions the
    # analysis does not find is rejected, which can reject its callers, so both repeat until stable.
    region_hosts: dict[str, tuple[str, ...]] = {}
    region_variants: tuple[str, ...] = ()
    while True:
        changed = True
        while changed:
            changed = False
            for name, cs in callees.items():
                if name in reasons:
                    continue
                bad = sorted(c for c in cs if c in reasons)
                if bad:
                    reject(name, sigs[name].source_line, UNVERIFIED,
                           f"calls '{bad[0]}', which is not compiled ({reasons[bad[0]]})")
                    changed = True
        alive = {n: checked[n] for n in checked if n not in reasons}
        region_hosts, region_variants = _region_analysis(alive, classes)
        forged = [n for n, g in alive.items()
                  if isinstance(g.regions, tuple) and g.regions and g.regions != region_hosts.get(n, ())]
        for n in forged:
            reject(n, alive[n].source_line, REGION_ESCAPE,
                   f"regions {sorted(alive[n].regions)} declared, but only "
                   f"{sorted(region_hosts.get(n, ()))} are provably confined to one statement (SPEC N-12b)")
        if not forged:
            break
    if isinstance(module.region_variants, tuple) and module.region_variants \
            and module.region_variants != region_variants:
        d = Diagnostic(module.name, REGION_ESCAPE,
                       f"region_variants {sorted(module.region_variants)} declared, but the analysis finds "
                       f"{sorted(region_variants)} (SPEC N-12b)", 0)
        if d not in diags:
            diags.append(d)
    kept = tuple(dataclasses.replace(checked[g.name], regions=region_hosts.get(g.name, ()))
                 if region_hosts.get(g.name) else checked[g.name]
                 for g in functions
                 if type(g) is Function and g.name in checked and g.name not in reasons)
    skipped = dict(module.skipped)
    for name, reason in {**skipped_classes, **reasons}.items():
        skipped.setdefault(name, reason)
    return Module(module.name, kept, skipped, tuple(classes.values()), region_variants,
                  tuple_groups=module.tuple_groups), diags


# Nodes that are an effect or run user code (an impure Call is checked against the callee's signature).
_EFFECT_NODES = (GetAttr, CallObject, Truth, CompareObj, ObjToFloat, GetItem, Contains, Format)


def _effect_node(exprs, sigs: dict[str, Function], one_call_ok: bool = False) -> str | None:
    """An effect among `exprs`, or None. `one_call_ok`: a Call of a callee that is not pure is
    allowed when it is the only Call there (the statement's own Call: its deopt signal comes before
    the callee's first effect, from the callee's entry guards or the caller's trace check, so the
    exit repeats nothing; another Call deopting after it had run would repeat its effect)."""
    calls = [e for e in exprs if type(e) is Call]
    for e in exprs:
        if isinstance(e, _EFFECT_NODES) or (type(e) is BinOp and e.type is Type.OBJ):
            return type(e).__name__
        if type(e) is Call and getattr(sigs.get(e.function), "pure", None) is not True \
                and not (one_call_ok and len(calls) == 1):
            return f"a call of '{e.function}', which is not pure"
    return None


def _stmt_exit_problem(g: Function, sigs: dict[str, Function]) -> str | None:
    """#390 item 5 (SPEC N-8 "statement exit"; agent proposal, not confirmed). In a function with an
    effect that holds list copies, every C to C Call can come back with the callee's deopt (an i64
    overflow, a class check, tracing started, cgen `ev_Call`), and the interpreted redo must not run
    inside the lists' critical section. The function leaves instead at the start of the source
    statement S holding the Call (`ir.Stmt.stmt` of the IR statement T that evaluates the Call) and
    the interpreter re-executes S. Sound when nothing S did before the Call is observable. Required,
    for every IR statement T that evaluates a Call itself:
      1. S has a statement exit (`resume.exit_problem`: the function has OSR-style exits, S has a
         continuation, each of its parameters has a C value);
      2. no node T evaluates is an effect or runs user code: Calls only of pure callees, except one
         Call of a callee declared impure when it is T's only Call (it signals a deopt only before its
         first effect: its entry guards, or the caller's trace check, run first). In a function
         holding lists anything else is refused as user code already, so this guards against IR the
         front end does not produce (its callees there are pure);
      3. what S's IR ran before T is only temporaries: the statements of T's block before T that carry
         S's number form one run right before T, each an Assign of a name the continuation does not
         receive, with no effect node; when the statement whose body holds T also carries S's number
         (a `while` whose test needs temporaries), every statement before T in that body is in the run
         and the same holds one level up.
    A store of S (`out[i] = f(x)`, `a[i] += f(x)`) is T itself and happens after its expressions, as
    in CPython's evaluation order. Reads done before the Call are discarded: a read has no effect and
    the interpreter's re-read at a later instant is an interleaving.
    In a direct writer (#255 (d2), `ir.direct_writer`; agent proposal, not confirmed) the same three
    conditions hold for every IR statement T that evaluates any exit node (`resume.exit_nodes`: a
    Call, an element read of a list parameter, an Unbox), with 2 strict: every Call there is of a
    pure callee. Together they are the per-statement rule: in each source statement every node that
    can leave is evaluated before the statement's first effect (a store, which is always the last
    thing its IR statement does) and before any assignment of a local the continuation receives.
    Returns why not, or None."""

    def walk(block, owners):
        for i, s in enumerate(block):
            yield s, block, i, owners
            for fl in dataclasses.fields(s):
                v = getattr(s, fl.name)
                if isinstance(v, tuple) and v and all(isinstance(x, ir.Stmt) for x in v):
                    yield from walk(v, owners + ((s, block, i),))

    writer = ir.direct_writer(g)
    for s, block, i, owners in walk(g.body, ()):
        exprs = resume.own_exprs(s)
        leaving = resume.exit_nodes(g, s)
        if not leaving:
            continue
        first = leaving[0]
        if type(first) is Call:
            what = (f"calls '{first.function}', whose deopt " +
                    ("cannot deopt the call after an effect" if writer
                     else "would run interpreted code inside it"))
        else:
            what = f"evaluates {_leaving_what(first)}, which leaves for the interpreter when it fails"
        k = s.stmt
        why = resume.exit_problem(g, k)
        if why is not None:
            return f"{what}; it has no statement exit: {why}"
        received = set(next(r for r in g.resumes if r.stmt == k).params)
        bad = _effect_node(exprs, sigs, one_call_ok=not writer)
        if bad is not None:
            return f"{what}; its statement exit needs a statement without effects, but it has {bad}"
        level, chain = (s, block, i), list(owners)
        while True:
            _, blk, j = level
            run = j
            while run > 0 and blk[run - 1].stmt == k:
                run -= 1
            if any(x.stmt == k for x in blk[:run]):
                return f"{what}; statement {k} is not one run of IR statements"
            owner = chain.pop() if chain else None
            if owner is not None and owner[0].stmt == k and run != 0:
                return f"{what}; statement {k} runs other statements before the call"
            for x in blk[run:j]:
                if type(x) is not Assign or x.target in received:
                    return (f"{what}; statement {k} stores or assigns {getattr(x, 'target', getattr(x, 'array', type(x).__name__))} "
                            "before it, which the statement exit would repeat")
                bad = _effect_node(resume.own_exprs(x), sigs)
                if bad is not None:
                    return f"{what}; statement {k} evaluates {bad} before it"
            if owner is None or owner[0].stmt != k:
                break
            bad = _effect_node(resume.own_exprs(owner[0]), sigs)
            if bad is not None:
                return f"{what}; statement {k} evaluates {bad} before it"
            level = owner
    return None


def _leaving_what(e) -> str:
    if type(e) is Index:
        return f"an element of '{e.array}'"
    if type(e) is Unbox and type(e.operand) is Global:
        return f"the global '{e.operand.name}'"
    return type(e).__name__


def _writer_callee_problem(name: str, callees: dict[str, set[str]], sigs: dict[str, Function]) -> str | None:
    """#255 (d2): a direct writer's call tree has no entry global. A callee reads its entry globals
    once at its entry (at the Call); with other shared reads around them in the caller (the lists)
    that read can disagree with every interpreted order when another thread rebinds the global (#414,
    open), and the caller has no snapshot of its own to pass. Returns why not, or None."""
    seen, todo = {name}, sorted(callees.get(name, ()))
    while todo:
        c = todo.pop()
        if c in seen:
            continue
        seen.add(c)
        callee = sigs.get(c)
        eg = getattr(callee, "entry_globals", ())
        if isinstance(eg, tuple) and eg:
            return (f"calls '{c}', whose entry global '{getattr(eg[0], 'name', '?')}' would be read once at "
                    "its entry, not at its use (#414)")
        todo.extend(sorted(callees.get(c, ())))
    return None


def _owner_problem(g: Function, classes: dict[str, ClassDecl]) -> str | None:
    """Why `g.owner` is not a legal method declaration (ir.Function.owner), or None."""
    owner = g.owner
    if owner is None:
        return None
    if not isinstance(owner, str) or owner not in classes:
        return f"owner {owner!r} is not a compiled class of this module"
    prefix = f"{owner}."
    if not (g.name.startswith(prefix) and g.name[len(prefix):].isidentifier()):
        return f"a method of '{owner}' must be named '{owner}.<identifier>', not '{g.name}'"
    first = g.params[0] if g.params else None
    if not (type(first) is Param and first.type is Type.OBJ and first.cls == owner
            and first.optional is False):
        return f"the first parameter of method '{g.name}' must be `self` guarded exactly '{owner}'"
    if classes[owner].fields and g.name[len(prefix):] in classes[owner].fields:
        return f"method '{g.name}' has the name of a slot of '{owner}'"
    return None


def _check_classes(module: Module, function_names: set[str], diags: list[Diagnostic]
                   ) -> tuple[dict[str, ClassDecl], dict[str, str]]:
    """The valid ClassDecls of the module by name, and the reason for each invalid one."""
    declared = module.classes if isinstance(module.classes, tuple) else ()
    names: dict[str, int] = {}
    for c in declared:
        if type(c) is ClassDecl and isinstance(c.name, str):
            names[c.name] = names.get(c.name, 0) + 1
    valid: dict[str, ClassDecl] = {}
    bad: dict[str, str] = {}
    for c in declared:
        problem = None
        if type(c) is not ClassDecl:
            problem = f"{type(c).__name__} is not an ir ClassDecl"
        elif not (isinstance(c.name, str) and c.name.isidentifier()):
            problem = f"class name {c.name!r} is not an identifier"
        elif names[c.name] > 1:
            problem = f"class '{c.name}' is declared {names[c.name]} times"
        elif c.name in function_names:
            problem = f"class '{c.name}' has the name of a function of the module"
        elif not (isinstance(c.fields, tuple) and all(isinstance(f, str) and f.isidentifier()
                                                      for f in c.fields)):
            problem = f"fields of class '{c.name}' are not a tuple of identifiers"
        elif len(set(c.fields)) != len(c.fields):
            problem = f"class '{c.name}' lists a field twice"
        elif type(c.trivial_init) is not bool:
            problem = f"`trivial_init` of class '{c.name}' is not a bool"
        name = getattr(c, "name", repr(c))
        if problem is None:
            valid[c.name] = c
        else:
            d = Diagnostic(str(name), CLASS, problem, 0)
            if d not in diags:
                diags.append(d)
            bad.setdefault(str(name), f"{CLASS}: {problem}")
    return valid, bad
