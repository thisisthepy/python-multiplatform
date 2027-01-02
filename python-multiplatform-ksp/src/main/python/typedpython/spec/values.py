"""Making values from a list of integer choices (SPEC N-18, #736).

A value is never made directly. `draw` asks a `Choices` for small integers, and the list it recorded is the only thing
that is stored, replayed and shrunk. Every choice is in 0..n-1 and 0 always means the simplest answer (0, "", [], False,
None, 0.0), so lowering a choice or deleting a span of choices gives a simpler value for every type.
"""
import dataclasses
import inspect
import math
import random
import string
import struct
import sys
import types
import typing


class SpecTypeError(TypeError):
    """A parameter has no type, or a type that cannot be drawn."""


class Choices:
    """Draws from `random.Random(seed)`, or replays `replay` (an exhausted list answers 0, the simplest). Records every
    answer in `chosen`. `run` and `edge_runs` steer `edge_pick`: the first `edge_runs` runs use edge values only, later
    runs mix them in. `near`: answers of an earlier run, most of which are given again."""

    def __init__(self, seed: int | str | None = None, replay: list[int] | None = None, run: int = 0, edge_runs: int = 0,
                 near: list[int] | None = None):
        self.rng = random.Random(seed)
        self.replay = None if replay is None else list(replay)
        self.pos = 0
        self.near = near or []
        self.turned = self.rng.randrange(len(self.near)) if self.near else 0
        self.chosen: list[int] = []
        self.forced: list[int] = []
        self.run = run
        self.edge_runs = edge_runs
        self.edge_count = 0

    def choice(self, n: int, skew: bool = False) -> int:
        if self.forced:
            v = self.forced.pop(0)
        elif self.replay is not None:
            v = self.replay[self.pos] if self.pos < len(self.replay) else 0
            self.pos += 1
        elif len(self.chosen) < len(self.near) and len(self.chosen) != self.turned and self.rng.randrange(4):
            v = self.near[len(self.chosen)]
        elif skew:  # log-uniform: small and large magnitudes are about equally likely
            v = self.rng.randrange(1 << self.rng.randrange(n.bit_length() + 1))
        else:
            v = self.rng.randrange(n)
        v = min(max(v, 0), n - 1)
        self.chosen.append(v)
        return v

    def force(self, values: list[int]) -> None:
        """The next choices answer `values`, in order, whatever they are asked (clamped to their range)."""
        self.forced.extend(values)

    def edge_pick(self, options: list):
        """One of `options` to try first, or None. Several edge-eligible draws in one run take different positions in
        their lists (offset 3 per draw), so the runs walk along the lists together, not through their product."""
        if self.forced or self.replay is not None or self.near:
            return None
        k = self.edge_count
        self.edge_count += 1
        if self.run < self.edge_runs:
            return options[(self.run + 3 * k) % len(options)]
        if self.rng.random() < 0.2:
            return options[self.rng.randrange(len(options))]
        return None


_MAX_BITS = 104  # magnitudes up to 2**104
_INT_EDGES_VALUES = [0, 1, -1, 2, 255, 256, 2**31 - 1, 2**31, -2**31, -2**31 - 1, 2**32 - 1, 2**32, 2**63 - 1, 2**63,
                     -2**63, -2**63 - 1, 2**64 - 1, 2**64, -2**64, 10**30, -10**30, 1000, -2]


class Draws:
    """The values of one search, run after run: the same for the same seed and the same answers to `met`. Where `assume` leaves
    out most of them, three runs of four change only a part of values that it let through before."""

    def __init__(self, seed: int, edge_runs: int) -> None:
        self.seed, self.edge_runs = seed, edge_runs
        self.run = 0
        self.good: list[list[int]] = []

    def next(self) -> Choices:
        run, good = self.run, self.good
        self.run += 1
        near = good[run % len(good)] if good and run > 4 * len(good) and run % 4 and run >= self.edge_runs else None
        return Choices(seed=f"{self.seed}:{run}", run=run, edge_runs=self.edge_runs, near=near)

    def met(self, ch: Choices) -> None:
        self.good.append(list(ch.chosen))


def _enc_int(v: int) -> list[int]:
    return [abs(v), 1 if v < 0 else 0]


_INT_EDGES = [_enc_int(v) for v in _INT_EDGES_VALUES]


def _int(ch: Choices) -> int:
    e = ch.edge_pick(_INT_EDGES)
    if e is not None:
        ch.force(e)
    magnitude = ch.choice(1 << _MAX_BITS, skew=True)
    return -magnitude if ch.choice(2) else magnitude


_SPECIALS = [math.nan, math.inf, -math.inf, -0.0, sys.float_info.max, -sys.float_info.max, sys.float_info.min,
             5e-324, -5e-324]


def _enc_float(x: float) -> list[int]:
    if math.isnan(x):
        return [3, 0]
    for i, s in enumerate(_SPECIALS):
        if x == s and math.copysign(1, x) == math.copysign(1, s):
            return [3, i]
    if x == 0.0:
        return [0]
    if x == int(x) and abs(x) < 2**60:
        return [1] + _enc_int(int(x))
    bits = struct.unpack("<Q", struct.pack("<d", abs(x)))[0]
    return [2, bits, 1 if x < 0 else 0]


_FLOAT_EDGES = [_enc_float(x) for x in [0.0, -0.0, math.nan, math.inf, -math.inf, 1.0, -1.0, 0.5, sys.float_info.max,
                                        -sys.float_info.max, sys.float_info.min, 5e-324, -5e-324, 0.1, 2.0**63, 1e300]]


def _float(ch: Choices) -> float:
    e = ch.edge_pick(_FLOAT_EDGES)
    if e is not None:
        ch.force(e)
    tag = ch.choice(4)
    if tag == 0:
        return 0.0
    if tag == 1:
        return float(_int(ch))
    if tag == 2:
        bits = ch.choice(0x7FF0000000000000)
        return struct.unpack("<d", struct.pack("<Q", bits | ch.choice(2) << 63))[0]
    return _SPECIALS[ch.choice(len(_SPECIALS))]


_HEAD = (string.ascii_lowercase + string.ascii_uppercase + string.digits + " _-.,:;!?'\"()[]{}<>/\\|@#$%^&*+=~`"
         + "\n\t\r\0\x7f\x1b")
_CHAR_EDGES = [[0, _HEAD.index(c)] for c in "\0 \n"] + [[5, 0xE9 - 0x80], [5, 0xD7FF - 0x80], [6, 0xFFFF - 0xE000],
                                                        [6, 0], [7, 0x1F600 - 0x10000], [7, 0xFFFFF]]


def _char(ch: Choices) -> str:
    e = ch.edge_pick(_CHAR_EDGES)
    if e is not None:
        ch.force(e)
    kind = max(ch.choice(8) - 4, 0)  # choices 0..4 are _HEAD, then BMP, upper BMP, non-BMP
    if kind == 0:
        return _HEAD[ch.choice(len(_HEAD))]
    if kind == 1:
        return chr(0x80 + ch.choice(0xD800 - 0x80))
    if kind == 2:
        return chr(0xE000 + ch.choice(0x10000 - 0xE000))
    return chr(0x10000 + ch.choice(0x100000))


def _byte(ch: Choices) -> int:
    e = ch.edge_pick([0, 255, 1, 128, 127])
    if e is not None:
        ch.force([e])
    return ch.choice(256)


def _bool(ch: Choices) -> bool:
    e = ch.edge_pick([0, 1])
    if e is not None:
        ch.force([e])
    return bool(ch.choice(2))


# (length, all elements equal): the shapes tried first
_SHAPES = [(0, False), (1, False), (2, True), (2, False), (3, False), (3, True)]
_CAP = 40


def _seq(ch: Choices, elem) -> list:
    """A list as "one more?" choices (0 stops), each followed by its element, so deleting a span removes elements."""
    shape = ch.edge_pick(_SHAPES)
    items: list = []
    first = (0, 0)
    while len(items) < _CAP:
        if shape is not None:
            ch.force([1 if len(items) < shape[0] else 0])
        if ch.choice(5) == 0:
            break
        start = len(ch.chosen)
        if shape is not None and shape[1] and items:
            ch.force(ch.chosen[first[0]:first[1]])
        items.append(elem(ch))
        if len(items) == 1:
            first = (start, len(ch.chosen))
    return items


def _union_options(args: tuple) -> list:
    return sorted(args, key=lambda a: a is not type(None))


def _is_union(origin) -> bool:
    return origin is typing.Union or origin is types.UnionType


def check(t, stack: tuple = ()) -> None:
    """Raises SpecTypeError (without the parameter's name) when `t` cannot be drawn."""
    origin, args = typing.get_origin(t), typing.get_args(t)
    if t in (int, float, bool, str, bytes, type(None), None):
        return
    if origin is list and len(args) == 1:
        return check(args[0], stack)
    if origin is dict and len(args) == 2:
        check(args[0], stack)
        return check(args[1], stack)
    if origin is tuple:
        if args == ((),):
            return
        for a in args:
            if a is not Ellipsis:
                check(a, stack)
        return
    if _is_union(origin):
        for a in args:
            check(a, stack)
        return
    if isinstance(t, type) and dataclasses.is_dataclass(t):
        if t in stack:
            raise SpecTypeError(f"the dataclass {t.__name__} contains itself")
        try:
            hints = typing.get_type_hints(t)
        except Exception as e:
            raise SpecTypeError(f"the fields of {t.__name__} cannot be resolved ({e})") from None
        for f in dataclasses.fields(t):
            if f.init:
                try:
                    check(hints[f.name], stack + (t,))
                except SpecTypeError as e:
                    raise SpecTypeError(f"field '{f.name}' of {t.__name__}: {e}") from None
        return
    raise SpecTypeError(f"{getattr(t, '__name__', t)!s} is not supported (use int, float, bool, str, bytes, "
                        f"list[T], dict[K, V], tuple[...], unions with None, or a dataclass of these)")


def draw(t, ch: Choices):
    origin, args = typing.get_origin(t), typing.get_args(t)
    if t is bool:
        return _bool(ch)
    if t is int:
        return _int(ch)
    if t is float:
        return _float(ch)
    if t is str:
        return "".join(_seq(ch, _char))
    if t is bytes:
        return bytes(_seq(ch, _byte))
    if t is None or t is type(None):
        return None
    if origin is list:
        return _seq(ch, lambda c: draw(args[0], c))
    if origin is dict:
        return dict(_seq(ch, lambda c: (draw(args[0], c), draw(args[1], c))))
    if origin is tuple:
        if args == ((),):
            return ()
        if len(args) == 2 and args[1] is Ellipsis:
            return tuple(_seq(ch, lambda c: draw(args[0], c)))
        return tuple(draw(a, ch) for a in args)
    if _is_union(origin):
        options = _union_options(args)
        e = ch.edge_pick(list(range(len(options))))
        if e is not None:
            ch.force([e])
        return draw(options[ch.choice(len(options))], ch)
    if isinstance(t, type) and dataclasses.is_dataclass(t):
        hints = typing.get_type_hints(t)
        return t(**{f.name: draw(hints[f.name], ch) for f in dataclasses.fields(t) if f.init})
    raise SpecTypeError(f"{t!r} is not supported")


def parameters(function) -> dict[str, object]:
    """name -> type of every parameter; a missing or unsupported type is an error that names the parameter."""
    fname = getattr(function, "__qualname__", repr(function))
    try:
        hints = typing.get_type_hints(function)
    except Exception as e:
        raise SpecTypeError(f"the annotations of {fname} cannot be resolved ({e})") from None
    result = {}
    for name, p in inspect.signature(function).parameters.items():
        if p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
            raise SpecTypeError(f"parameter '{name}' of {fname}: *args and **kwargs cannot be drawn")
        if name not in hints:
            raise SpecTypeError(f"parameter '{name}' of {fname} has no type; write e.g. `{name}: int`")
        try:
            check(hints[name])
        except SpecTypeError as e:
            raise SpecTypeError(f"parameter '{name}' of {fname}: {e}") from None
        result[name] = hints[name]
    return result
