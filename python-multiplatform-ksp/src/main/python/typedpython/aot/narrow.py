"""Narrow versions (#443, design typedpython-aot.md 5.1 (2); agent proposal, leader approved: behaviour unchanged).

An int parameter is TAGGED when some call passes a TAGGED value, and then every int the function computes from it
is TAGGED too: `n = int(sys.argv[1])` makes the whole of a program that is called with `n` big-integer arithmetic,
though `n` is 2000 on every run anybody makes.

For a function with a TAGGED int parameter this adds a second version to the module, `<name>__narrow`: a copy of
its IR whose int parameters are int64 values inside [-2**30, 2**30] (`verify.NARROW_BOUND`). Nothing in the IR calls
it. The back end enters it from a `Call` of the function, in one of two ways (`aot/emit.py` `ev_Call`):

- where the re-proof proves every int argument inside the bound, the call is the narrow version's, with no test;
- anywhere else the call tests its int arguments at run time and enters the narrow version when they are all
  inside, the function as it was otherwise.

So the parameters of a narrow version lie inside the bound by construction, which is what `seeds` tells the re-proof.
The copy is the same program text under a stronger assumption, so it computes the same values and raises the same
exceptions: an operation the re-proof does not prove inside 64 bits is big-integer arithmetic in the copy as well.

Which functions: a module-level function (not a method, not the entry) that returns nothing, a float, a bool, an
int or a tuple of those. In a program with threads the arguments a call tests are the caller's own values, which no other
thread can change, and the thread-escape analysis answers for a copy as for the function (`escape.Result.copies`). A copy whose
int parameter the inference still makes TAGGED (the body assigns it a TAGGED value) is dropped. Only an executable:
a library's exports are entered from outside.

What this does not do: a function that returns a list, a str or an object (alone or in a tuple) has no narrow
version; an int that is TAGGED because the re-proof cannot bound it stays TAGGED in the copy.
"""
from __future__ import annotations

import copy
import dataclasses

from typedpython import ir, verify
from typedpython.aot import rep as rep_mod
from typedpython.aot.program import MAIN
from typedpython.ir import Type

SUFFIX = "__narrow"
_SCALARS = (Type.F64, Type.BOOL, Type.I64)


def _int_params(f: ir.Function) -> list[str]:
    return [p.name for p in f.params if isinstance(p, ir.Param) and p.type is Type.I64]


def _returns_scalars(f: ir.Function) -> bool:
    """`f` returns nothing, one scalar, or a tuple of scalars (which `a, b = f(...)` unpacks)."""
    if f.returns is Type.NONE or f.returns in _SCALARS:
        return True
    kinds = ir.aot_tuple_kinds(f) if f.returns is Type.OBJ else None
    return kinds is not None and all(k in _SCALARS for k in kinds)


def _result_widens(reps: rep_mod.Representation, f: ir.Function) -> bool:
    """Some int result of the narrow version of `f` is TAGGED where the function's own is RAW (not expected: the copy
    computes under a stronger assumption; a call could not convert it, so such a copy is dropped)."""
    thin = f.name + SUFFIX
    if reps.returns(thin) == rep_mod.TAGGED and reps.returns(f.name) != rep_mod.TAGGED:
        return True
    kinds = ir.aot_tuple_kinds(f) if f.returns is Type.OBJ else None
    return any(k is Type.I64 and reps.element(thin, i) == rep_mod.TAGGED and reps.element(f.name, i) != rep_mod.TAGGED
               for i, k in enumerate(kinds or ()))


def expand(module: ir.Module) -> tuple[ir.Module, rep_mod.Representation, dict[str, str]]:
    """`module` with the narrow versions added, its representations, and function -> the name of its narrow version.
    A module with no candidate is returned as it is, with the representations any caller would infer for it."""
    base = rep_mod.infer(module, closed=True)
    names = {f.name for f in module.functions}
    chosen = [f for f in module.functions
              if getattr(f, "owner", None) is None and "." not in f.name and f.name != MAIN
              and f.name not in module.region_variants and _returns_scalars(f)
              and f.name + SUFFIX not in names and not f.name.endswith(SUFFIX)
              and any(base.name(f.name, p) == rep_mod.TAGGED for p in _int_params(f))]
    while chosen:
        clones = [dataclasses.replace(copy.deepcopy(f), name=f.name + SUFFIX) for f in chosen]
        groups = dict(module.tuple_groups)
        for f in chosen:
            if f.name in groups:
                groups[f.name + SUFFIX] = groups[f.name]
        wider = dataclasses.replace(module, functions=(*module.functions, *clones), tuple_groups=groups)
        bound = (-verify.NARROW_BOUND, verify.NARROW_BOUND)
        seeds = {(c.name, p): bound for c in clones for p in _int_params(c)}
        reps = rep_mod.infer(wider, closed=True, seeds=seeds)
        kept = [f for f in chosen
                if all(reps.name(f.name + SUFFIX, p) == rep_mod.RAW for p in _int_params(f))
                and not _result_widens(reps, f)]
        if len(kept) == len(chosen):
            return wider, reps, {f.name: f.name + SUFFIX for f in chosen}
        chosen = kept
    return module, base, {}
