# TypedPython region allocation (SPEC N-12b, #268)

Status: first step implemented (#268). Tests: `python-multiplatform-ksp/src/test/python/test_regions.py`.
Parent design: `typedpython.md` §4.3.4. Intent: INTENT §1.4, compiled code computes what CPython computes.

## 1. The problem and the scope the issue settled on

N-12a scalar-replaces function-local objects: one C local per field, so the count of objects is fixed by
the source text. A tree built by recursion (`make(d)`) has a count that depends on the data.

The completion criterion was changed on 2026-10-25: binary-trees as written (`main` is interpreted and
receives `make(d)`) cannot use a region, because the tree escapes to an interpreted caller and real objects
are never placed in a region (on 3.15t every real object is reachable by `gc.get_objects()`). The target
is therefore the case where the whole life of the tree is inside compiled code:

    def tree_sum(d: int) -> int:
        return check(make(d))          # make and check compiled, tree_sum compiled and pure

This design cannot find, and does not claim, a speed-up for an interpreted `main` that holds the tree.
That stays N-11 plus whatever N-12 refcount work can prove.

## 2. Why a region object is unobservable

A region object is a C struct in malloc'd chunks. No `PyObject` header exists, so it is not in any GC
generation, has no `id`, no refcount, no `__class__` that any code can ask. The only references are C
pointers on the host's stack and inside other region structs. For it to be observable, some code must
(a) obtain it, or (b) enumerate objects.

- (a) is excluded by verifier facts (section 3): the pointer never reaches a return, a global, a container,
  a real object's field, a call to unknown code, `id`/`hash`/`repr`/`is`.
- (b) `gc.get_objects`, `gc.get_referrers`, `tracemalloc` and other threads can only run during the span
  if the host calls unknown code or another thread runs. The host contains no unknown code (pure), and
  other threads cannot see anything (no PyObject), so they observe the world before the first node or after
  the last free, both valid CPython interleavings. This is the same argument as N-12a, applied to a span
  with a loop or recursion in it. It is why N-12b is restricted to pure hosts: an impure host would have
  to materialise the whole tree at every unknown call (the N-12 rule), and a tree of 2^20 nodes
  materialised for a `print` is a cost and an order-of-allocation question this step does not take on.

## 3. Verifier facts (recomputed, never trusted)

Names as implemented: `Function.regions` (the producers a host opens a region for), `Module.region_variants`
(the producers and consumers with an internal entry), `ClassDecl.has_del`, `verify._REGION_OK`,
`verify._RegionScan` (the escape check), rule `verify/region-escape`. The front end sets none of them
(`has_del` aside, which is a fact about the source); `verify` recomputes the rest and rejects a function
whose declared `regions` differ, and reports a module whose declared `region_variants` differ.

1. **Region class** C: N-11 class, no `__del__` (`ClassDecl.has_del`), no `__weakref__` slot (the exact
   `__slots__` rule already excludes it), no `FieldSet` on C anywhere in the
   project (the compiled project is closed-world in compiled mode, N-11 gate), and every `New(C, args)`
   argument is `Box` of a scalar, a `None` Const, or an expression of a region class. Stored values are
   therefore scalars or other region pointers: no refcount, nothing to run on free.
   Per-field kind is the join over all `New` sites: `i64`, `f64`, `bool`, or a pointer to one class (NULL is
   `None`). A field that is `None` at one site and `i64` at another is not a region class (no tagged unions
   in step 1), nor is a pointer field that points to two classes (a pointer has no class tag).
2. **Producer** P: pure function, return type a region class, node set within `_REGION_OK`, every `Return`
   is a `New` of a region class or a `Call` to a producer (itself: `make` is self-recursive).
3. **Consumer** K: pure function with a non-optional region-class parameter `n`, scalar return, `n` used only
   as the object of `FieldGet`, as the operand of `Is None`, or as an argument at a consumer's region
   parameter; `FieldGet` results of pointer kind are locals used under the same restriction. Reading a scalar
   field (`Unbox(FieldGet)`) yields the same value the unboxed path would. The front end cannot express that
   read today (`c.val` lowers to an object and `v: int = c.val` is refused), so scalar fields are covered
   by hand-built IR in `test_regions.py`; classes with pointer fields are covered end to end.
4. **Host** H: pure function, node set `_REGION_OK`, and in some statement a producer `Call` result is an
   argument at a consumer's region parameter, with nothing else holding it. The statement's value is a
   scalar (the region cannot be returned by construction). A region scope = that statement.
5. **Escape** is whatever fails 1-4: `Return` of the value, `Assign` to a global/field/container, any
   `CallObject`/`GetAttr`/`Global` read, `Is` between two nodes (`make(d) is make(d)`), `id`. Anything
   unproved compiles as N-11.

`_REGION_OK` = `_VIRTUAL_OK` plus `Call`; `_RegionScan` narrows it (no array node, no OBJ value outside the
three shapes above, no `Is` except against `None`). A `Call` is allowed here (it was
not in N-12a) because it is a pure compiled call: no user code runs. A pure callee can deopt, which is
handled in section 6.

The verifier computes producers, consumers and hosts together as a fixpoint over the module: a function is
a producer only if every `Call` in its body is to a producer or consumer or a plain pure function.

## 4. Mechanism: two entry points, region as a hidden parameter of the internal one only

Options considered:

| Option | Verdict |
|---|---|
| One entry per function, region as a hidden parameter | No. The exported entry must keep its Python signature, and an interpreted caller (`main`) calls it. A hidden parameter would need a NULL-means-real-objects mode on every `New` and every field read. |
| **Two entries**: the Python-visible one unchanged (real objects, N-11), and an internal `make__r(region*, depth)` / `check__r(node*)` with no Python-visible name | **Chosen.** The internal entry cannot be reached from Python, so a region pointer can never leak. Code size doubles for producers and consumers only. |
| Only when every call site is a compiled caller that keeps the result inside | Not needed: the two-entry scheme keeps correctness for all call sites, the region is used only at the call sites the host fact proves. |

A producer's `New(C, args)` in the region variant becomes `tp_region_alloc(r, sizeof(C_r))` plus field
stores. The class guard of `New` is kept (a changed class is a deopt, section 6). A consumer's `FieldGet`
becomes a struct member load: scalar kinds are loaded unboxed (`Unbox` of the `Box` the front end put there
folds away), `REF` kinds give a pointer. `Is None` is a NULL test.

Struct layout (as implemented): fields in declaration order, one 8-byte slot per field (a union of `i64`,
`f64`, pointer; `bool` is stored in the integer member), no header, so `Node` is 16 bytes. Chunks: the first is
4 KiB, each next one doubles up to 8 MiB; a bump pointer. A region is a C stack value of the host, one per
site (`tp_rgK`): `tp_region_open` right before the producer runs (reuses the chunks the previous execution of
the site grew), `tp_region_end` right after the consumer returned (the statement is over, the value is a
scalar), and `tp_region_free` in the host's common exit block, which every exit edge (return, deopt, error)
reaches. In a loop the chunks are therefore grown once and reused by every iteration. A bounded host (one
with a fast twin) uses real objects in the twin; the verifier's facts do not depend on that.

## 5. Lifetime and loops

The region belongs to a statement, not to the function. In `for _ in range(n): t += check(make(d))` the
region is freed (chunks kept for reuse, bump pointer reset) at the end of each statement, so memory is
bounded by one tree. The local form `t = make(d)` assigned once and read by consumers only is the same
fact over a longer span and is deferred to a second step: it adds "no read after reassignment" and
"freed at last use or function exit".

## 6. Deopt, errors, free-threading, tracing

- **Deopt in a pure host.** The existing contract: a pure function that deopts redoes the call interpreted
  from its arguments, because it has had no effect. A region object was never observable, so nothing has to
  be materialised: the host frees the region and returns the deopt signal. A deopt in a producer/consumer
  variant (int overflow in `check`, a changed class in a `New`, an argument guard) propagates exactly as a
  pure callee's deopt does today.
- **MemoryError.** `tp_region_alloc` fails when `malloc` of a chunk fails: this is a deopt, not a raise.
  The redo runs the interpreter, which raises `MemoryError` where CPython's own allocation fails, so the
  exception, its traceback and its timing come from the real thing. Known differences: a region node
  (about 16 bytes for `Node`) is smaller than a PyObject node (about 56), so a call may succeed where
  CPython would fail; and `tracemalloc` peak differs. Same nature as N-12a. A test hook
  (`__typedpython_region_fail_after__(n)`) fails the nth node allocation once to test the path; counters are
  `__typedpython_region_stats__()` = (opened, freed, objects) and `__typedpython_region_chunks__()` =
  (allocated, freed) chunks.
- **Recursion.** `make`/`check` recursion depth is the same as for compiled recursion today
  (`test_recursion.py`); a region does not change the C stack use of a frame by more than one pointer.
- **Free-threading (3.15t).** Region memory is reachable only from one thread's C stack. No refcount, no
  critical section, no atomic. The "no real object is thread-local" paragraph of N-12 does not apply
  because there is no real object. The counters used by tests are the only shared state (relaxed atomics).
  Tests: four threads call the host while a fifth scans `gc.get_objects()` for `Node`; it must find none.
- **N-14 tracing.** A traced thread's call of the host enters the interpreted function, so every event
  comes from CPython's frames. The internal region entries have no Python frame and are only reachable from
  a compiled pure host, which N-14 already says does not re-check on internal calls. If tracing starts
  while a host runs (only possible from another thread's `sys.monitoring` global event), behaviour is the
  documented N-14 known difference.

## 7. Which differential observations apply

| Observation | Applies? | Why / test |
|---|---|---|
| `id(x)`, default `hash`, `repr` | No: no region object can be passed to them; a host using them is not a region | negatives `ident`, `same` + mutation test |
| `is` between region nodes | No: `Is` of two producer results is outside the facts | `same` |
| `gc.get_objects` count/order, `gc.get_referrers` | Yes | count unchanged after calls; a scanner thread never finds a `Node` |
| `sys.getrefcount` | Trivially: no object reference is stored, so no counted reference changes | no field holds an object reference by fact 1 |
| `tracemalloc` current/peak | current: yes (no leak). peak: known difference | test pins the difference (peak far below the interpreter's) |
| `MemoryError` during construction | Yes | injected failure equals the interpreter |
| Results, exceptions | Yes | every depth equals the interpreter, deopt cases |
| Timing of cyclic GC | Outside the identity (user decision 2026-10-04) | not tested |

## 8. First implementation step (done)

Exactly the shape of `test_regions.py`: `tree_sum(d) = check(make(d))` and the loop form, `make`/`check` as
module-level compiled functions of one region class (`Node` with two pointer fields). Done: verifier facts
and `Function.regions` / `Module.region_variants`; cgen variants (`tp_rimpl_<name>`, no wrapper, no Python
name); runtime `tp_region_*`; counters, the failure hook, the deopt, error and thread tests; a benchmark
variant (`benchmarks/typedpython/py/binary_trees_region.py`). Not done: the native-image check (rule 13: the
region runtime is plain C, no reflection, but the image build has not been run for this change).
Out of scope for step 1: local-variable form, consumers returning region pointers, mixed field kinds,
methods (`n.check()`), impure hosts, region classes with object-typed fields, `FieldSet`.

## 9. What this audit cannot find

The criterion "can the tree be proved unobservable inside one pure compiled statement" cannot find
speed-ups for trees that cross an interpreted boundary (binary-trees `main`), for impure hosts, or for
classes with object-typed fields. Those are real losses, not an absence of work; see the open questions.

## 10. Decisions (maintainer, 2026-10-25)

1. **Only pure functions host a region.** An impure host (it prints, or calls Kotlin) is not a region host;
   no materialisation of a region is specified.
2. **A failed region allocation deopts and the interpreter's redo raises `MemoryError`.** That a region call
   can succeed where CPython would fail (the nodes are smaller) is a known difference, recorded in SPEC
   N-12b next to N-12a's.
3. **Fields are scalars, `None` and region pointers only.** Object-typed fields (strings, ints beyond i64)
   would be a separate issue later.
4. **`tracemalloc` peak and `sys.getallocatedblocks` differences during a call are a known difference,**
   recorded in SPEC N-12b.
5. **`benchmarks/typedpython/py/binary_trees.py` stays unchanged.** A separate file,
   `benchmarks/typedpython/py/binary_trees_region.py`, has a compiled `check_made(d) = check(make(d))` helper
   that the main loop calls. `run.py` takes its benchmarks from the hard-coded `BENCHMARKS` table, not from
   a directory listing, so the extra file changes no output of `run.py verify` or `measure` until someone
   registers it; no CI workflow or test reads the directory (`test_frontend*.py` name their files).

## 11. Destination-passing returns (SPEC N-12c step 2, #440; agent proposal, not owner-confirmed)

A region producer `tp_rimpl_<name>(..., tp_region *r, <args>, tp_rptr *tp_out)` already receives
the slot its result is held in. Before this step a `return Node(make(d - 1), make(d - 1))` evaluated
each child into a temporary through its own `&tmp`, allocated the parent, copied the temporaries into
the fields, and finally stored the parent into `*tp_out`. Now:

- `return <New or producer call>` passes `*tp_out` itself as the destination.
- A region New allocates its node right after the class-global guard, writes the pointer to its
  destination at once, then evaluates its arguments left to right: a pointer argument that is a New or
  a producer call is built straight into `&node[i].p` (`cgen._rdest`); other pointer arguments
  (locals, `None`, field reads) and scalar fields are stored as before.
- The class-current guard after the arguments stays where it was.

```c
t1 = tp_region_alloc(tp_r, 2);
if (t1 == NULL) { tp_rc = 1; goto tp_exit; }
*tp_out = t1;
tp_s = tp_rimpl_make(..., tp_r, t2, &t1[0].p);   /* was: &t5, then t1[0].p = t5 */
tp_s = tp_rimpl_make(..., tp_r, t3, &t1[1].p);
```

Why this is safe: allocation is not Python-visible, so moving it before the arguments changes no
observable order (arguments are still evaluated left to right, and a producer is pure). A node whose
fields are not all written yet is reachable only from its destination; any non-zero return (deopt,
allocation failure, exception) makes every caller up to the host exit at once, the host frees the
region and the call is redone interpreted, so a partially built node is never read. Node counts and
chunk counts are unchanged (the same nodes are allocated, parent before children instead of after).

Fallbacks: a host's consumer-call site (`_host_call`) keeps its own temporary (it already is the
destination); a pointer field whose argument is not a New or producer call is stored as a value, as
before.


## 12. Compact layout (SPEC N-12c step 3, #440; agent proposal, not owner-confirmed)

Before this step every field of a region node was an 8-byte `tp_rslot` union, so the binary-trees
`Node(left, right)` took 16 bytes. Now:

- **Field layout** (`cgen._region_layout`). Fields are placed widest first: 8-byte i64 / f64 scalars,
  then 4-byte links, then 1-byte bools. Each field is naturally aligned with no padding between them;
  the node is aligned to its widest field and to 4 at least, padded to a multiple of that, and never
  empty. `Node(left, right)` is 8 bytes; `Cell(val: i64, w: f64, ok: bool, next)` is 24 (was 32).
- **Links.** A pointer field is a self-relative `int32_t` in 4-byte units: the target is
  `(char *)field + 4 * d`, and `d == 0` is None (a New's arguments cannot name the node being built,
  so no field links to its own address). Self-relative offsets need no region base, so consumers keep
  plain node pointers and their signatures are unchanged.
- **Check on every store** (`tp_rlink_set`). The offset is computed and compared with the extent
  (`|d| <= tp_region_extent_v`, default `INT32_MAX`); a link that does not fit returns 0 and the
  producer deopts (`tp_rc = 1`), exactly like an allocation failure: the host frees the region and the
  call is redone interpreted, so Python behaviour never changes. The test hook
  `__typedpython_region_extent__(n)` narrows the extent; `__typedpython_region_bytes__()` reports the
  node bytes used by ended statements.

```c
static inline int tp_rlink_set(tp_rlink *f, tp_rptr v)
{
    if (v == NULL) { *f = 0; return 1; }
    intptr_t d = ((intptr_t)v - (intptr_t)f) >> 2;            /* both 4-aligned */
    int64_t lim = __atomic_load_n(&tp_region_extent_v, __ATOMIC_RELAXED);
    if (d == 0 || d > lim || d < -lim) return 0;             /* caller deopts */
    *f = (tp_rlink)d;
    return 1;
}
/* make: t1 = tp_region_alloc(tp_r, 8, 4); *tp_out = t1;
 *       tp_s = tp_rimpl_make(..., tp_r, t2, &t5); if (tp_s != 0) ...;
 *       if (!tp_rlink_set((tp_rlink *)(t1 + 0), t5)) { tp_rc = 1; goto tp_exit; } */
```

- **Why one contiguous arena.** Separate mallocs land in different allocator zones: on this Mac a
  4 KiB block and a 2 MiB block were about 30 GiB apart, so links between chunks of a chunk list would
  overflow and deopt on every tree larger than one chunk (measured: the first build deopted). On 64-bit
  POSIX and Windows a region is therefore one arena: 4 GiB of address space reserved with no access
  (`mmap PROT_NONE` / `VirtualAlloc MEM_RESERVE`), committed from its start in the old chunk steps
  (4 KiB, doubling, at most 8 MiB a step; the chunk counters count these steps), so every distance in
  it is under 4 GiB and every link fits; a region that outgrows the reservation is an allocation
  failure (deopt). The 4 GiB reservation is for 64-bit desktops; iOS and Android reserve 256 MiB
  (`TP_REGION_RESERVE`, a build may override it), because iOS limits reserved address space and some
  Android devices have a 39-bit address space; a failed reserve or a larger tree deopts the same way
  (agent proposal, not owner-confirmed). On release the arena gives back its pages beyond 1 MiB and is parked in a 16-entry
  lock-free cache for the next host (else unmapped), so a host that runs many small trees does not pay
  a system call and page faults per call. With 32-bit pointers (every distance fits) or without a
  virtual memory API, a region stays the malloc'd chunk list of N-12b (`-DTP_REGION_NO_ARENA` forces
  it).
- **Destination passing (step 2).** A child can no longer be written as a full pointer into its
  parent's field, so it is built into a pointer temporary and the parent stores the checked link right
  after the call. The parent is still allocated before its children, `tp_out` destinations (a returned
  New or producer call, a host's temporary) are unchanged.
- **Unobservability** is unchanged: no region node reaches Python; the two new names are test hooks.
- **1- and 2-byte links** are not implemented. A 2-byte link reaches 128 KiB, so any tree over a few
  thousand nodes would need a provable bound or deopt often; the store check costs the same as for 4
  bytes. Measured on this Mac (load 2.5 to 3), dropping even the extent load from the check moved the
  benchmark by about 2%, inside the noise, so narrower links would save little time; they stay a
  documented extension for classes whose extent is provable.

Measurement (binary-trees region variant, `benchmarks/typedpython/py/binary_trees_region.py`, one
process per run, alternated before/after, Mac load average 2.2 to 3.2): n = 17, five pairs: 0.84 s
before vs 0.88 s after (median), peak RSS 40.6 MB vs 33.3 MB; n = 20, three pairs: 8.5 to 10.9 s vs
8.9 to 11.2 s (noise dominated), peak RSS 190 MB vs 132 MB. Tests: `test_regions_compact.py`.

## 13. N-12c step 1: scope-bump regions (implemented, agent proposal, not owner-confirmed)

SPEC N-12c (#440) widens the host form from `check(make(d))` in one statement to a local:
`t = make(d); ... check(t)`.

- **Proof rule** (`_RegionScan.init_rlocals` and the consumer-argument case of `_RegionScan.call`, role
  "h"; recomputed by the verifier, a forged `regions` entry is still `verify/region-escape`). A host's OBJ
  local is a region local only when: every assignment to it is a plain `Assign` of a producer `Call`
  (all producers of one region class); every read of it is the region argument of a consumer call (no
  return, store, alias to another local, `is`, non-consumer call, unknown code: each of those already
  fails the scan); every read follows a definite assignment (both branches of an `If`, never only a loop
  body); and the host holds no entry-global snapshot, no continuation (`resumes`) and no virtual object,
  so no path writes the local back to an interpreter frame. Otherwise the function is an ordinary compiled
  function and the local holds real objects. The front end already refuses list and tuple displays, and
  the verifier already drops a function that may read an unbound local; the region rule repeats the
  definite-assignment check so it does not depend on either.
- **Codegen.** Each region local `t` is a `tp_rptr l_t` (never a counted reference, never released) with
  its own `tp_region tp_rglN`. `t = make(args)` evaluates the producer arguments first, then
  `tp_region_end` (counted, idempotent) and `tp_region_open` (rewinds the chunks), then calls
  `tp_rimpl_make(..., &tp_rglN, args, &l_t)`. A consumer call passes `l_t` without opening anything. The
  common `tp_exit` block calls `tp_region_free(&tp_rglN)`, so every edge (return mid-scope, an exception
  between the producer and the consumer, `break`, `continue`, deopt) frees it. The scope that owns the
  region is the host body: it is reset at each assignment of the local (so a loop reuses one chunk per
  iteration) and freed at the host's exit.
- **Deopt.** Unchanged from section 6: the host is pure, so a deopt anywhere after `t` is built frees the
  region and redoes the whole host call interpreted from its arguments; the interpreter never needs the
  tree.
- **`mixed`** (`t = make(d); return check(make(d)) + check(t)`) was a non-host under N-12b and is a host
  now, with two regions per call (one for the same-statement site, one for `t`).
- Tests: `test_regions_scope.py` (hosts, negatives, a mutant of `lfail`, counters on every exit edge, a
  loop that grows one chunk, `sys.getrefcount` and `gc.get_referrers` unchanged around host calls).
