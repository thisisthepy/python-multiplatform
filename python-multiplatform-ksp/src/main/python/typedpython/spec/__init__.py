"""`@spec`: a requirement that is also a test (SPEC N-18, #736).

Standard library only. It imports nothing else of typedpython, so the code under test need not be compiled.
"""
from typedpython.spec.collect import SpecError, collect
from typedpython.spec.core import Rejected, Spec, assume, spec
from typedpython.spec.run import Result, run_spec

__all__ = ["spec", "assume", "Spec", "Rejected", "Result", "run_spec", "collect", "SpecError"]
