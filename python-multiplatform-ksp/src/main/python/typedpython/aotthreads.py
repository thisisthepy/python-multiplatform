"""TypedPython AOT, tier T step 1a (PR-T1a, #443): `threading.Thread` and `threading.Lock` without shared mutable data
(docs/design/typedpython-aot.md 4.4.1 "T1a as built"; agent proposal, not owner-confirmed).

The AST is rewritten before every other pass (the way `aotexc.desugar` rewrites user exception classes), so the existing
class, call, field and list machinery of each pass handles a thread:

  * `Lock` is the compiled class `_tp_Lock` (no fields; its methods are written by the emitter, `native` "lock") and
    `Thread` the compiled class `_tp_Thread` (`native` "thread"), so a `list[threading.Thread]` is an ordinary list of
    instances and a handle is a local, a parameter or an element like any object;
  * `threading.Thread(target=f, args=(a, b), name="w", daemon=True)` becomes `_tp_spawn_k(_tp_Args_k(a, b))`: the carrier
    class `_tp_Args_k` holds the arguments as ordinary typed fields (the types are `f`'s parameter annotations) and its
    method `run` calls `f` and discards the result, so the types, the reference counts and the exceptions of the
    call are the compiler's own; `_tp_bind_k` (a native function) hands the carrier to the runtime (`tp_aot_thread.h`).

A program without `import threading` is not touched. Everything else T1a refuses is reported here as a finding
(`aot/thread-api`, `aot/thread-args`, `aot/thread-share`, `aot/library-thread`, `aot/thread-platform`).
"""
from __future__ import annotations

import ast
import copy
import re
from dataclasses import dataclass, field

LOCK = "_tp_Lock"
THREAD = "_tp_Thread"
EVENT = "_tp_Event"                    # tier T1c: threading.Event
RLOCK = "_tp_RLock"                    # tier T1e: threading.RLock, Condition, Semaphore, BoundedSemaphore, Barrier
COND = "_tp_Condition"
SEM = "_tp_Semaphore"
BSEM = "_tp_BoundedSemaphore"
BARRIER = "_tp_Barrier"
_CLASS = {"Lock": LOCK, "Thread": THREAD, "Event": EVENT, "RLock": RLOCK, "Condition": COND, "Semaphore": SEM,
          "BoundedSemaphore": BSEM, "Barrier": BARRIER}
# tier T1e: the classes added to the program only when it names them (Event, T1c, is added the same way)
SYNC = ("RLock", "Condition", "Semaphore", "BoundedSemaphore", "Barrier")
SYNC_CLASSES = frozenset(_CLASS[k] for k in SYNC)
BROKEN = "_tp_BrokenBarrierError"
ARGS = "_tp_Args_"
BIND = "_tp_bind_"
SPAWN = "_tp_spawn_"

Finding = tuple[int, str, str, str]            # (line, rule, name, message)

_SCALARS = frozenset({"int", "float", "bool", "str", "str | None", "Optional[str]", LOCK, EVENT} | SYNC_CLASSES)
# attributes of a Thread the first step does not provide; refused unless a class of the program defines the name itself
_THREAD_ONLY = frozenset({"is_alive", "ident", "native_id", "daemon", "name", "isDaemon", "setDaemon", "getName", "setName",
                          "run"})
_PRELUDE = f'''
class {LOCK}:
    def __init__(self) -> None:
        pass

    def acquire(self) -> bool:
        return True

    def try_acquire(self) -> bool:
        return True

    def release(self) -> None:
        pass

    def locked(self) -> bool:
        return True


class {THREAD}:
    def start(self) -> None:
        pass

    def join(self) -> None:
        pass
'''
# tier T1e: the compiled classes of the other synchronisation primitives (each added when the program names it)
_PRELUDE_RLOCK = f'''
class {RLOCK}:
    def __init__(self) -> None:
        pass

    def acquire(self) -> bool:
        return True

    def try_acquire(self) -> bool:
        return True

    def release(self) -> None:
        pass

    def locked(self) -> bool:
        return True
'''
_PRELUDE_COND = f'''
class {COND}:
    def __init__(self) -> None:
        pass

    def _tp_bind_new(self) -> None:
        pass

    def _tp_bind_lock(self, lk: {LOCK}) -> None:
        pass

    def acquire(self) -> bool:
        return True

    def try_acquire(self) -> bool:
        return True

    def _tp_acquire_t(self, blocking: bool, timeout: float) -> bool:
        return True

    def release(self) -> None:
        pass

    def locked(self) -> bool:
        return True

    def wait(self) -> bool:
        return True

    def _tp_wait_t(self, timeout: float) -> bool:
        return True

    def notify(self) -> None:
        pass

    def _tp_notify_n(self, n: int) -> None:
        pass

    def notify_all(self) -> None:
        pass

    def _tp_now(self) -> float:
        return 0.0


def _tp_cond_new() -> {COND}:
    c: {COND} = {COND}()
    c._tp_bind_new()
    return c


def _tp_cond_lock(lk: {LOCK}) -> {COND}:
    c: {COND} = {COND}()
    c._tp_bind_lock(lk)
    return c
'''
# (the same for a Condition over an RLock; the native class has one body for both, the types differ)
_PRELUDE_COND_RLOCK = f'''
def _tp_cond_rlock(lk: {RLOCK}) -> {COND}:
    c: {COND} = {COND}()
    c._tp_bind_rlock(lk)
    return c
'''
# tier T1c: added only to a program that names `Event` (every other program keeps the C it had)
_PRELUDE_EVENT = f'''
class {EVENT}:
    def __init__(self) -> None:
        pass

    def set(self) -> None:
        pass

    def clear(self) -> None:
        pass

    def is_set(self) -> bool:
        return True

    def wait(self) -> bool:
        return True
'''


# --- tier T1d: `queue` -----------------------------------------------------------------------------------------------
# The four classes of `queue`, one compiled class per element type (`_tp_Queue_<k>` ...), written here in Python over a
# `list[T]` and the native monitor (`tpa_qmon`, tp_aot_thread.h), as CPython's queue.py writes them over a deque and a
# `Condition` (the method bodies follow queue.py 3.15 line by line). A method enters the monitor, and a `finally` leaves it,
# as CPython's `with self.not_empty:`; what a `get` or a `shutdown` drops is held by a local until after the monitor is
# left (L2). The `_tp_` names (the list, the head index, the unfinished count, the monitor's natives) are not the names
# CPython has, so a program cannot reach them; `maxsize` and `is_shutdown` are CPython's own attributes.
QUEUE_FAMILIES = ("Queue", "LifoQueue", "PriorityQueue", "SimpleQueue")
QUEUE_EXC = {"Empty": "_tp_Empty", "Full": "_tp_Full", "ShutDown": "_tp_ShutDown"}
# the bare name (`type(e).__name__`, `repr(e)`) and CPython's qualified name (the uncaught line) of each
QUEUE_EXC_NAMES = {"_tp_Empty": ("Empty", "_queue.Empty"), "_tp_Full": ("Full", "queue.Full"),
                   "_tp_BrokenBarrierError": ("BrokenBarrierError", "threading.BrokenBarrierError"),
                   "_tp_ShutDown": ("ShutDown", "queue.ShutDown")}
QUEUE_INTERNAL = frozenset({"queue", "mutex", "not_empty", "not_full", "all_tasks_done", "unfinished_tasks", "_put", "_get",
                            "_qsize", "_init"})
QUEUE_METHODS = {
    "Queue": frozenset({"put", "put_nowait", "get", "get_nowait", "qsize", "empty", "full", "task_done", "join", "shutdown"}),
    "SimpleQueue": frozenset({"put", "put_nowait", "get", "get_nowait", "qsize", "empty"}),
}

_Q_EXC_PRELUDE = '''
class _tp_Empty(Exception):
    pass


class _tp_Full(Exception):
    pass


class _tp_ShutDown(Exception):
    pass
'''

# the natives every queue class has (the emitter writes their C: `_Gen.native_body`)
_Q_NATIVES = '''
    def _tp_mon_new(self) -> None:
        pass

    def _tp_enter(self) -> None:
        pass

    def _tp_leave(self) -> None:
        pass

    def _tp_wait(self, c: int) -> None:
        pass

    def _tp_wait_s(self, c: int, s: float, check: bool) -> None:
        pass

    def _tp_notify(self, c: int) -> None:
        pass

    def _tp_notify_all(self, c: int) -> None:
        pass

    def _tp_now(self) -> float:
        return 0.0
'''

_Q_HEAD = '''
class {C}:
    _tp_items: list[{T}]
    _tp_head: int
    maxsize: int
    _tp_unfinished: int
    is_shutdown: bool

    def __init__(self, maxsize: int) -> None:
        self._tp_mon_new()
        self.maxsize = maxsize
        items: list[{T}] = []
        self._tp_items = items
        self._tp_head = 0
        self._tp_unfinished = 0
        self.is_shutdown = False
''' + _Q_NATIVES + '''
    def _tp_qsize(self) -> int:
        items: list[{T}] = self._tp_items
        return len(items) - self._tp_head

    def task_done(self) -> None:
        self._tp_enter()
        try:
            unfinished: int = self._tp_unfinished - 1
            if unfinished <= 0:
                if unfinished < 0:
                    raise ValueError("task_done() called too many times")
                self._tp_notify_all(2)
            self._tp_unfinished = unfinished
        finally:
            self._tp_leave()

    def join(self) -> None:
        self._tp_enter()
        try:
            while self._tp_unfinished != 0:
                self._tp_wait(2)
        finally:
            self._tp_leave()

    def qsize(self) -> int:
        self._tp_enter()
        n: int = self._tp_qsize()
        self._tp_leave()
        return n

    def empty(self) -> bool:
        self._tp_enter()
        n: int = self._tp_qsize()
        self._tp_leave()
        return n == 0

    def full(self) -> bool:
        self._tp_enter()
        n: int = self._tp_qsize()
        m: int = self.maxsize
        self._tp_leave()
        return 0 < m and m <= n

    def _tp_put(self, item: {T}, block: bool, has_timeout: bool, timeout: float) -> None:
        self._tp_enter()
        try:
            if self.is_shutdown:
                raise _tp_ShutDown()
            if self.maxsize > 0:
                if not block:
                    if self._tp_qsize() >= self.maxsize:
                        raise _tp_Full()
                elif not has_timeout:
                    while self._tp_qsize() >= self.maxsize:
                        self._tp_wait(1)
                        if self.is_shutdown:
                            raise _tp_ShutDown()
                elif timeout < 0:
                    raise ValueError("'timeout' must be a non-negative number")
                else:
                    endtime: float = self._tp_now() + timeout
                    while self._tp_qsize() >= self.maxsize:
                        remaining: float = endtime - self._tp_now()
                        if remaining <= 0.0:
                            raise _tp_Full()
                        self._tp_wait_s(1, remaining, True)
                        if self.is_shutdown:
                            raise _tp_ShutDown()
            items: list[{T}] = self._tp_items
{PUT}
            self._tp_unfinished = self._tp_unfinished + 1
            self._tp_notify(0)
        finally:
            self._tp_leave()

    def _tp_get(self, block: bool, has_timeout: bool, timeout: float) -> {T}:
        self._tp_enter()
        try:
            if self.is_shutdown and self._tp_qsize() == 0:
                raise _tp_ShutDown()
            if not block:
                if self._tp_qsize() == 0:
                    raise _tp_Empty()
            elif not has_timeout:
                while self._tp_qsize() == 0:
                    self._tp_wait(0)
                    if self.is_shutdown and self._tp_qsize() == 0:
                        raise _tp_ShutDown()
            elif timeout < 0:
                raise ValueError("'timeout' must be a non-negative number")
            else:
                endtime: float = self._tp_now() + timeout
                while self._tp_qsize() == 0:
                    remaining: float = endtime - self._tp_now()
                    if remaining <= 0.0:
                        raise _tp_Empty()
                    self._tp_wait_s(0, remaining, True)
                    if self.is_shutdown and self._tp_qsize() == 0:
                        raise _tp_ShutDown()
{GET}
        finally:
            self._tp_leave()
        return item

    def _tp_shutdown(self, immediate: bool) -> None:
        self._tp_enter()
        try:
            self.is_shutdown = True
            if immediate:
                n: int = self._tp_qsize()
                if n > 0:
                    dropped: list[{T}] = self._tp_items
                    empty: list[{T}] = []
                    self._tp_items = empty
                    self._tp_head = 0
                    if self._tp_unfinished > n:
                        self._tp_unfinished = self._tp_unfinished - n
                    else:
                        self._tp_unfinished = 0
                self._tp_notify_all(2)
            self._tp_notify_all(0)
            self._tp_notify_all(1)
        finally:
            self._tp_leave()
'''

# `_put` and `_get` of each kind, inside the monitor (the indentation of the `try` body); `_get` leaves the item in
# `item`, returned after the `finally` (a tuple holding a str is not returned from inside a `try` with a `finally`)
_Q_PUT = {
    "Queue": "            items.append(item)",
    "LifoQueue": "            items.append(item)",
    "PriorityQueue": "            items.append(item)\n            self._tp_siftdown(items, 0, len(items) - 1)",
}
# FIFO: a head index (`get` is O(1)); the list is copied without its consumed head once that is more than half of it, the
# old list held by `dropped` until after the monitor is left (L2)
_Q_GET = {
    "Queue": '''            dropped: list[{T}] = self._tp_items
            item: {T} = dropped[self._tp_head]
            self._tp_head = self._tp_head + 1
            if self._tp_head >= 16 and self._tp_head * 2 >= len(dropped):
                rest: list[{T}] = []
                k: int = self._tp_head
                while k < len(dropped):
                    rest.append(dropped[k])
                    k = k + 1
                self._tp_items = rest
                self._tp_head = 0
            self._tp_notify(1)''',
    "LifoQueue": '''            items: list[{T}] = self._tp_items
            item: {T} = items.pop()
            self._tp_notify(1)''',
    # heapq.heappop, then `not_full.notify()`
    "PriorityQueue": '''            items: list[{T}] = self._tp_items
            lastelt: {T} = items.pop()
            item: {T} = lastelt
            if len(items) > 0:
                item = items[0]
                items[0] = lastelt
                self._tp_siftup(items, 0)
            self._tp_notify(1)''',
}

# heapq's `_siftdown` and `_siftup` (the C module `_heapq` makes the same comparisons in the same order)
_Q_HEAP = '''
    def _tp_siftdown(self, heap: list[{T}], startpos: int, pos: int) -> None:
        newitem: {T} = heap[pos]
        while pos > startpos:
            parentpos: int = (pos - 1) >> 1
            parent: {T} = heap[parentpos]
            if newitem < parent:
                heap[pos] = parent
                pos = parentpos
            else:
                break
        heap[pos] = newitem

    def _tp_siftup(self, heap: list[{T}], pos: int) -> None:
        endpos: int = len(heap)
        startpos: int = pos
        newitem: {T} = heap[pos]
        childpos: int = 2 * pos + 1
        while childpos < endpos:
            rightpos: int = childpos + 1
            if rightpos < endpos:
                left: {T} = heap[childpos]
                right: {T} = heap[rightpos]
                if not left < right:
                    childpos = rightpos
            child: {T} = heap[childpos]
            heap[pos] = child
            pos = childpos
            childpos = 2 * pos + 1
        heap[pos] = newitem
        self._tp_siftdown(heap, startpos, pos)
'''

# `_queue.SimpleQueue` (C): no bound, no task count, no shutdown; `put` ignores `block` and `timeout`; `get` converts its
# timeout first (`_PyTime_ROUND_CEILING`, a negative one is a ValueError) and then waits
_Q_SIMPLE = '''
class {C}:
    _tp_items: list[{T}]
    _tp_head: int

    def __init__(self) -> None:
        self._tp_mon_new()
        items: list[{T}] = []
        self._tp_items = items
        self._tp_head = 0
''' + _Q_NATIVES + '''
    def _tp_sq_timeout(self, timeout: float) -> bool:
        return True

    def _tp_qsize(self) -> int:
        items: list[{T}] = self._tp_items
        return len(items) - self._tp_head

    def qsize(self) -> int:
        self._tp_enter()
        n: int = self._tp_qsize()
        self._tp_leave()
        return n

    def empty(self) -> bool:
        self._tp_enter()
        n: int = self._tp_qsize()
        self._tp_leave()
        return n == 0

    def _tp_put(self, item: {T}, block: bool, has_timeout: bool, timeout: float) -> None:
        self._tp_enter()
        items: list[{T}] = self._tp_items
        items.append(item)
        self._tp_notify(0)
        self._tp_leave()

    def _tp_get(self, block: bool, has_timeout: bool, timeout: float) -> {T}:
        waits: bool = block
        if block and has_timeout:
            waits = self._tp_sq_timeout(timeout)
        self._tp_enter()
        try:
            if self._tp_qsize() == 0:
                if not waits:
                    raise _tp_Empty()
                if not has_timeout:
                    while self._tp_qsize() == 0:
                        self._tp_wait(0)
                else:
                    endtime: float = self._tp_now() + timeout
                    while self._tp_qsize() == 0:
                        remaining: float = endtime - self._tp_now()
                        if remaining <= 0.0:
                            raise _tp_Empty()
                        self._tp_wait_s(0, remaining, False)
''' + _Q_GET["Queue"].replace("\n            self._tp_notify(1)", "") + '''
        finally:
            self._tp_leave()
        return item
'''


# --- tier T1e: `Semaphore` and `BoundedSemaphore`, `Barrier` -----------------------------------------------------------
# Compiled classes over the native monitor (the queue's `tpa_qmon`, one condition), their methods threading.py's line by
# line (a `with self._cond:` is the monitor entered and a `finally` that leaves it; `Condition.wait(timeout)` is
# `_tp_wait_s`, whose conversions and errors are 3.15.2's, and `wait()` is `_tp_wait`). The `_tp_` names are not CPython's,
# so a program cannot reach them.
_SYNC_NATIVES = _Q_NATIVES + '''
    def _tp_notify_n(self, c: int, n: int) -> None:
        pass
'''

_SEM_TEXT = '''
class {C}:
    _tp_value: int
{FIELD}
    def __init__(self, value: int) -> None:
        if value < 0:
            raise ValueError("semaphore initial value must be >= 0")
        self._tp_mon_new()
        self._tp_value = value
{INIT}''' + _SYNC_NATIVES + '''
    def acquire(self) -> bool:
        return self._tp_acquire(True, False, 0.0)

    def try_acquire(self) -> bool:
        return self._tp_acquire(False, False, 0.0)

    def _tp_acquire(self, blocking: bool, has_timeout: bool, timeout: float) -> bool:
        if (not blocking) and has_timeout:
            raise ValueError("can't specify timeout for non-blocking acquire")
        rc: bool = False
        self._tp_enter()
        try:
            broke: bool = False
            have_end: bool = False
            endtime: float = 0.0
            while self._tp_value == 0 and not broke:
                if not blocking:
                    broke = True
                else:
                    if has_timeout:
                        if not have_end:
                            endtime = self._tp_now() + timeout
                            have_end = True
                        else:
                            timeout = endtime - self._tp_now()
                            if timeout <= 0.0:
                                broke = True
                    if not broke:
                        if has_timeout:
                            self._tp_wait_s(0, timeout, True)
                        else:
                            self._tp_wait(0)
            if not broke:
                self._tp_value = self._tp_value - 1
                rc = True
        finally:
            self._tp_leave()
        return rc

    def release(self) -> None:
        self._tp_release_n(1)

    def _tp_release_n(self, n: int) -> None:
        if n < 1:
            raise ValueError("n must be one or more")
        self._tp_enter()
        try:
{CHECK}            self._tp_value = self._tp_value + n
            self._tp_notify_n(0, n)
        finally:
            self._tp_leave()
'''


def sem_class_text(bounded: bool) -> str:
    text = _SEM_TEXT.replace("{C}", BSEM if bounded else SEM)
    if bounded:
        text = text.replace("{FIELD}", "    _tp_initial: int\n").replace("{INIT}", "        self._tp_initial = value\n")
        text = text.replace("{CHECK}", "            if self._tp_value + n > self._tp_initial:\n"
                            "                raise ValueError(\"Semaphore released too many times\")\n")
    else:
        text = text.replace("{FIELD}", "").replace("{INIT}", "").replace("{CHECK}", "")
    return text


_BROKEN_PRELUDE = '''
class _tp_BrokenBarrierError(RuntimeError):
    pass
'''

# threading.Barrier, line by line (`Condition(Lock())` is the monitor, `wait_for(lambda: self._state != 0, timeout)` is
# `_tp_wait_state`, an `action` is the number of a function that `_tp_run_action` calls; `parties`, `n_waiting` and `broken`
# are a field and two methods (the desugar turns the two reads into calls)).
_BARRIER_TEXT = '''
class _tp_Barrier:
    parties: int
    _tp_state: int
    _tp_count: int
    _tp_act: int
    _tp_has_timeout: bool
    _tp_timeout: float

    def __init__(self, parties: int, act: int, has_timeout: bool, timeout: float) -> None:
        if parties < 1:
            raise ValueError("parties must be >= 1")
        self._tp_mon_new()
        self.parties = parties
        self._tp_state = 0
        self._tp_count = 0
        self._tp_act = act
        self._tp_has_timeout = has_timeout
        self._tp_timeout = timeout
''' + _SYNC_NATIVES + '''
    def _tp_run_action(self) -> None:
        a: int = self._tp_act
{ACTIONS}        if a < 0:
            a = 0

    def wait(self) -> int:
        return self._tp_wait_x(False, 0.0)

    def _tp_wait_t(self, timeout: float) -> int:
        return self._tp_wait_x(True, timeout)

    def _tp_wait_x(self, has: bool, timeout: float) -> int:
        if not has:
            has = self._tp_has_timeout
            timeout = self._tp_timeout
        index: int = 0
        self._tp_enter()
        try:
            self._tp_barrier_enter()
            index = self._tp_count
            self._tp_count = index + 1
            try:
                if index + 1 == self.parties:
                    self._tp_release()
                else:
                    self._tp_barrier_wait(has, timeout)
            finally:
                self._tp_count = self._tp_count - 1
                self._tp_exit()
        finally:
            self._tp_leave()
        return index

    def _tp_barrier_enter(self) -> None:
        while self._tp_state == -1 or self._tp_state == 1:
            self._tp_wait(0)
        if self._tp_state < 0:
            raise _tp_BrokenBarrierError()

    def _tp_release(self) -> None:
        try:
            if self._tp_act != 0:
                self._tp_run_action()
            self._tp_state = 1
            self._tp_notify_all(0)
        except BaseException:
            self._tp_break()
            raise

    def _tp_barrier_wait(self, has: bool, timeout: float) -> None:
        if not self._tp_wait_state(has, timeout):
            self._tp_break()
            raise _tp_BrokenBarrierError()
        if self._tp_state < 0:
            raise _tp_BrokenBarrierError()

    def _tp_wait_state(self, has: bool, timeout: float) -> bool:
        result: bool = self._tp_state != 0
        waittime: float = timeout
        endtime: float = 0.0
        have_end: bool = False
        brk: bool = False
        while (not result) and not brk:
            if has:
                if not have_end:
                    endtime = self._tp_now() + waittime
                    have_end = True
                else:
                    waittime = endtime - self._tp_now()
                    if waittime <= 0.0:
                        brk = True
            if not brk:
                if has:
                    self._tp_wait_s(0, waittime, True)
                else:
                    self._tp_wait(0)
                result = self._tp_state != 0
        return result

    def _tp_exit(self) -> None:
        if self._tp_count == 0:
            if self._tp_state == -1 or self._tp_state == 1:
                self._tp_state = 0
                self._tp_notify_all(0)

    def reset(self) -> None:
        self._tp_enter()
        try:
            if self._tp_count > 0:
                if self._tp_state == 0:
                    self._tp_state = -1
                elif self._tp_state == -2:
                    self._tp_state = -1
            else:
                self._tp_state = 0
            self._tp_notify_all(0)
        finally:
            self._tp_leave()

    def abort(self) -> None:
        self._tp_enter()
        try:
            self._tp_break()
        finally:
            self._tp_leave()

    def _tp_break(self) -> None:
        self._tp_state = -2
        self._tp_notify_all(0)

    def _tp_n_waiting(self) -> int:
        self._tp_enter()
        n: int = 0
        if self._tp_state == 0:
            n = self._tp_count
        self._tp_leave()
        return n

    def _tp_broken(self) -> bool:
        self._tp_enter()
        b: bool = self._tp_state == -2
        self._tp_leave()
        return b
'''


def barrier_class_text(actions: list[str]) -> str:
    return _BARRIER_TEXT.replace("{ACTIONS}", "".join(f"        if a == {i + 1}:\n            {f}()\n" for i, f in enumerate(actions)))


def queue_class_text(family: str, cls: str, elem: str) -> str:
    """The prelude class `cls` of `family[elem]`. Its list field is named after the class: the tuple pass of the front end
    keys a list-of-tuples field by its name, so two classes may not share the name with different types (and the methods
    that take or return an element are each class's own, `queue_member`)."""
    if family == "SimpleQueue":
        text = _Q_SIMPLE
    else:
        text = _Q_HEAD.replace("{PUT}", _Q_PUT[family]).replace("{GET}", _Q_GET[family])
        if family == "PriorityQueue":
            text += _Q_HEAP
    text = text.replace("{C}", cls).replace("{T}", elem)
    return re.sub(r"\b(_tp_items|_tp_put|_tp_get|_tp_siftdown|_tp_siftup)\b", lambda m: queue_member(m.group(1), cls), text)


def queue_member(name: str, cls: str) -> str:
    """The name of a prelude member that takes or returns an element (`_tp_put` of `_tp_Queue_int` is
    `_tp_put_Queue_int`): a method with a tuple parameter is resolved by its name over all classes, so each class's is its
    own."""
    return f"{name}_{cls[len('_tp_'):]}"


# How the type checker spells a queue type (`queue.Queue[int]`, `_queue.SimpleQueue[prog.Job]`, `queue.Queue[_thread.lock]`)
# -> the generated class, for a local whose type is inferred (`x = qs.get()` of a queue of queues). Filled by `desugar`
# for the module being compiled (replaced by every call, as `aotexc.USER`).
SPELLED: dict[str, str] = {}
_NATIVE_SPELLING = {LOCK: "Lock", THREAD: "Thread", EVENT: "Event", "lock": "Lock", "LockType": "Lock"}


def queue_spelling(kind: str) -> str:
    """A type's spelling without blanks and module qualifiers (`queue.Queue[q.Job]` -> `Queue[Job]`)."""
    out = re.sub(r"\b[A-Za-z_][A-Za-z0-9_]*\.", "", kind.replace(" ", "").strip("'\""))
    return re.sub(r"\b(_tp_Lock|_tp_Thread|_tp_Event|lock|LockType)\b", lambda m: _NATIVE_SPELLING[m.group(1)], out)


# tier T1d: the timed forms, added to their class only in a program that uses them (every other program keeps its C)
_TIMED = {
    "acquire": ((LOCK, RLOCK), "    def _tp_acquire_t(self, blocking: bool, timeout: float) -> bool:\n        return True\n"),
    "join": ((THREAD,), "    def _tp_join_t(self, timeout: float) -> None:\n        pass\n"),
    "wait": ((EVENT,), "    def _tp_wait_t(self, timeout: float) -> bool:\n        return True\n"),
}


def _prelude(d: "_Desugar") -> str:
    text = _PRELUDE + (_PRELUDE_EVENT if d.event_used else "") + (_PRELUDE_RLOCK if "RLock" in d.sync else "")
    if "Condition" in d.sync:
        text += _PRELUDE_COND
        if "RLock" in d.sync:
            text += _PRELUDE_COND_RLOCK
            head = f"class {COND}:\n"
            at = text.index(head) + len(head)
            text = text[:at] + f"    def _tp_bind_rlock(self, lk: {RLOCK}) -> None:\n        pass\n\n" + text[at:]
    for what in sorted(d.timed):
        classes, method = _TIMED[what]
        for cls in classes:
            head = f"class {cls}:\n"
            if head not in text:                         # (a class the program does not name)
                continue
            at = text.index(head) + len(head)
            text = text[:at] + method + "\n" + text[at:]
    return text


@dataclass
class Site:
    """One `Thread(...)` construction: the index k of its generated names, its line, the target's name, the explicit name
    (None: counted `Thread-N (target)`), the daemon flag and the line of each argument."""

    index: int
    line: int
    target: str
    name: str | None
    daemon: bool
    slots: dict[int, str] = field(default_factory=dict)     # T1b: argument index -> the module slot passed implicitly

    @property
    def bind(self) -> str:
        return f"{BIND}{self.index}"

    @property
    def carrier(self) -> str:
        return f"{ARGS}{self.index}"


@dataclass
class Result:
    findings: list[Finding]
    sites: list[Site]
    used: bool = False                  # the program imports `threading` (a native class exists)


def _at(node: ast.AST, line: int) -> ast.AST:
    for n in ast.walk(node):
        if hasattr(n, "lineno"):
            n.lineno = n.end_lineno = line               # type: ignore[attr-defined]
            n.col_offset = 0                              # type: ignore[attr-defined]
            n.end_col_offset = 1                          # type: ignore[attr-defined]
    return node


def _parse(text: str, line: int) -> list[ast.stmt]:
    body = ast.parse(text).body
    for s in body:
        _at(s, line)
    return body


class _Names(ast.NodeTransformer):
    """Phase 1: every use of `threading.Lock` / `threading.Thread` (and the names imported from it) that is not the callee
    of a call becomes the name of the generated class; any other attribute of `threading` is refused."""

    def __init__(self, d: "_Desugar") -> None:
        self.d = d

    def visit_Attribute(self, node: ast.Attribute) -> ast.AST:
        d = self.d
        if isinstance(node.value, ast.Name) and node.value.id in d.qmods:          # tier T1d: `queue.X`
            return self.queue_name(node, node.attr)
        if isinstance(node.value, ast.Name) and node.value.id in d.mods:
            if node.attr in _CLASS:
                d.note(node.attr)
                return ast.copy_location(ast.Name(id=_CLASS[node.attr], ctx=ast.Load()), node)
            if node.attr == "BrokenBarrierError":
                d.broken_used = True
                return ast.copy_location(ast.Name(id=BROKEN, ctx=ast.Load()), node)
            d.refuse(node, "aot/thread-api", f"threading.{node.attr}",
                     f"`threading.{node.attr}` is outside the threads tier (`Thread`, `Lock` and `Event` only; "
                     "`RLock`, `Condition`, `Semaphore`, `Timer`, `local`, `current_thread`, `get_ident`, `excepthook`, "
                     "`enumerate` and the rest are not provided)")
            return node
        node = self.generic_visit(node)                 # type: ignore[assignment]
        if isinstance(node, ast.Attribute) and node.attr in _THREAD_ONLY and node.attr not in d.user_members:
            d.refuse(node, "aot/thread-api", f".{node.attr}",
                     f"`.{node.attr}` of a Thread is outside the first threads step (`start()` and `join()` only: no "
                     "`name`, `daemon`, `ident`, `native_id`, `is_alive()`, `run()` and no `daemon` or `name` store)")
        return node

    def queue_name(self, node: ast.expr, attr: str) -> ast.AST:
        """A `queue` name used as a value: an exception class is the generated one; a queue class is a constructor or an
        annotation only (`visit_Call`, `visit_Subscript`); anything else of the module is outside the tier."""
        if attr in QUEUE_EXC:
            return ast.copy_location(ast.Name(id=QUEUE_EXC[attr], ctx=ast.Load()), node)
        if attr in QUEUE_FAMILIES:
            self.d.refuse(node, "aot/thread-api", f"queue.{attr}",
                          f"`queue.{attr}` is used as a value: it is called (`queue.{attr}()`) or written as an annotation with "
                          f"its element type (`queue.{attr}[int]`)")
            return node
        self.d.refuse(node, "aot/thread-api", f"queue.{attr}",
                      f"`queue.{attr}` is outside the threads tier (`Queue`, `LifoQueue`, `PriorityQueue`, `SimpleQueue`, "
                      "`Empty`, `Full` and `ShutDown` only)")
        return node

    def visit_Subscript(self, node: ast.Subscript) -> ast.AST:
        fam = self.d.qref(node.value)
        if fam in QUEUE_FAMILIES:                       # tier T1d: `queue.Queue[T]` is the generated class of T
            elem = self.visit(node.slice)
            return ast.copy_location(ast.Name(id=self.d.qclass(fam, elem, node), ctx=ast.Load()), node)  # type: ignore[arg-type]
        return self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> ast.AST:
        if node.id in self.d.qnames and isinstance(node.ctx, ast.Load):
            return self.queue_name(node, self.d.qnames[node.id])
        if node.id in self.d.excs and isinstance(node.ctx, ast.Load):
            self.d.broken_used = True
            return ast.copy_location(ast.Name(id=BROKEN, ctx=ast.Load()), node)
        which = self.d.names.get(node.id)
        if which is not None and isinstance(node.ctx, ast.Load):
            self.d.note(which)
            return ast.copy_location(ast.Name(id=_CLASS[which], ctx=ast.Load()), node)
        return node

    def visit_Call(self, node: ast.Call) -> ast.AST:
        if self.d.callee(node.func) is not None or self.d.qref(node.func) in QUEUE_FAMILIES:
            # the callee is rewritten by phase 2 (a queue constructor: by the annotation it is assigned to); its arguments now
            node.args = [self.visit(a) for a in node.args]
            node.keywords = [self.visit(k) for k in node.keywords]
            return node
        return self.generic_visit(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> ast.AST:
        for b in node.bases:
            fam = self.d.qref(b.value if isinstance(b, ast.Subscript) else b)
            if fam in QUEUE_FAMILIES:
                self.d.refuse(node, "aot/thread-api", node.name, f"class `{node.name}` derives from `queue.{fam}` (a subclass "
                              "of a queue class is outside the threads tier)")
                node.bases = [x for x in node.bases if x is not b]
                continue
            if self.d.callee(b) is not None or (isinstance(b, ast.Attribute) and isinstance(b.value, ast.Name)
                                                and b.value.id in self.d.mods):
                self.d.refuse(node, "aot/thread-api", node.name,
                              f"class `{node.name}` derives from `threading.Thread` (a subclass of Thread, with its own "
                              "`run`, is outside the first threads step)")
                node.bases = [x for x in node.bases if x is not b]
        return self.generic_visit(node)


class _Sites(ast.NodeTransformer):
    """Phase 2: the calls. `threading.Lock()`, `threading.Thread(...)`, `acquire(False)`, `join(timeout)`."""

    def __init__(self, d: "_Desugar") -> None:
        self.d = d
        self.hidden = 0
        self.pre: list[ast.stmt] = []                   # statements to run before the one being visited
        self.post: list[ast.stmt] = []                  # ... and after it
        self.scope: dict[str, str] | None = None        # tier T1d: name -> class of the function being visited
        self.cls: str | None = None                     # ... and the class whose method it is
        self.ret: ast.expr | None = None                # ... and its return annotation

    def visit(self, node: ast.AST):
        if not isinstance(node, ast.stmt):
            return super().visit(node)
        saved, self.pre = self.pre, []
        saved_post, self.post = self.post, []
        try:
            got = super().visit(node)
            if self.pre or self.post:
                got = [*self.pre, *(got if isinstance(got, list) else [got]), *self.post]
            return got
        finally:
            self.pre = saved
            self.post = saved_post

    def visit_With(self, node: ast.With):
        """T1b: `with lock:` is `_l = lock; _l.acquire(); try: body finally: _l.release()` (4.4.1; CPython's `Lock.__enter__`
        returns True and `__exit__` returns None, so nothing is suppressed). `with a, b:` is `with a: with b:`. The hidden
        name is annotated `Lock`, so a context expression of another type is a type error of the front end."""
        node = self.generic_visit(node)                  # type: ignore[assignment]
        body: list[ast.stmt] = list(node.body)           # type: ignore[attr-defined]
        for item in reversed(node.items):                # type: ignore[attr-defined]
            self.d.with_count += 1
            h = f"_tp_w{self.d.with_count}"
            like = node

            def name(ctx: ast.expr_context) -> ast.Name:
                return ast.Name(id=h, ctx=ctx)

            def method(attr: str) -> ast.Call:
                return ast.Call(func=ast.Attribute(value=name(ast.Load()), attr=attr, ctx=ast.Load()), args=[], keywords=[])
            hold = ast.AnnAssign(target=name(ast.Store()), annotation=ast.Name(id=self.with_class(item.context_expr), ctx=ast.Load()),
                                 value=item.context_expr, simple=1)
            if item.optional_vars is not None:
                enter: ast.stmt = ast.Assign(targets=[item.optional_vars], value=method("acquire"))
            else:
                enter = ast.Expr(value=method("acquire"))
            leave = ast.Try(body=body, handlers=[], orelse=[], finalbody=[ast.Expr(value=method("release"))])
            body = [_at_loc(x, like) for x in (hold, enter, leave)]       # type: ignore[misc]
        return body

    def with_class(self, e: ast.expr) -> str:
        """The class of a context expression of `with`: a Lock unless the annotations say it is one of the T1e classes (each
        has `acquire()` and `release()`, which is what `with` is, and True is what `as` gets)."""
        k = self.kind_of(e)
        if k is None and isinstance(e, ast.Call):
            c = self.d.callee(e.func)
            k = _CLASS[c] if c is not None else (e.func.id if isinstance(e.func, ast.Name) and e.func.id.startswith("_tp_") else None)
        return k if k in SYNC_CLASSES else LOCK

    def visit_Expr(self, node: ast.Expr):
        """`threading.Thread(...).start()` as a statement: the handle is held in a hidden local first (a method is called on
        a name or a field, not on the result of a call)."""
        node = self.generic_visit(node)                 # type: ignore[assignment]
        v = node.value                                  # type: ignore[attr-defined]
        if isinstance(v, ast.Call) and isinstance(v.func, ast.Attribute) and isinstance(v.func.value, ast.Call) \
                and isinstance(v.func.value.func, ast.Name) and v.func.value.func.id.startswith(SPAWN):
            self.hidden += 1
            h = f"_tp_h{self.hidden}"
            like = node
            hold = ast.copy_location(ast.AnnAssign(target=ast.Name(id=h, ctx=ast.Store()),
                                                   annotation=ast.Name(id=THREAD, ctx=ast.Load()), value=v.func.value,
                                                   simple=1), like)
            call = ast.copy_location(ast.Expr(value=ast.Call(func=ast.Attribute(value=ast.Name(id=h, ctx=ast.Load()),
                                                                                 attr=v.func.attr, ctx=ast.Load()),
                                                             args=v.args, keywords=v.keywords)), like)
            return [_at_loc(hold, like), _at_loc(call, like)]
        return node

    # -- tier T1d: a queue constructor takes its class from what it is assigned to, returned as or passed to

    def expect(self, e: ast.expr | None, ann: ast.expr | str | None) -> None:
        if isinstance(e, ast.Call) and self.d.qref(e.func) in QUEUE_FAMILIES and ann is not None:
            name = ann if isinstance(ann, str) else ann.id if isinstance(ann, ast.Name) else None
            if name in self.d.qfamily:
                e.tp_qcls = name                        # type: ignore[attr-defined]

    def visit_AnnAssign(self, node: ast.AnnAssign) -> ast.AST:
        self.expect(node.value, node.annotation)
        return self.generic_visit(node)

    def visit_Return(self, node: ast.Return) -> ast.AST:
        self.expect(node.value, self.ret)
        return self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign) -> ast.AST:
        """`t = threading.Thread(...)` / `lock = threading.Lock()`: the local's class is written out (the type checker
        spells it `Thread` / `lock`, not the generated class)."""
        if len(node.targets) == 1:
            self.expect(node.value, self.kind_of(node.targets[0]))
        kind = self.d.callee(node.value.func) if isinstance(node.value, ast.Call) else None
        node = self.generic_visit(node)                 # type: ignore[assignment]
        if kind is not None and isinstance(node, ast.Assign) and len(node.targets) == 1 \
                and isinstance(node.targets[0], ast.Name) and isinstance(node.value, ast.Call) \
                and isinstance(node.value.func, ast.Name) and node.value.func.id.startswith("_tp_"):
            ann = ast.Name(id=_CLASS[kind], ctx=ast.Load())
            return ast.copy_location(ast.AnnAssign(target=node.targets[0], annotation=_at_loc(ann, node), value=node.value,
                                                   simple=1), node)
        return node

    def visit_Call(self, node: ast.Call) -> ast.AST:
        d = self.d
        kind = d.callee(node.func)
        if kind in ("Lock", "Event", "RLock"):
            d.note(kind)
            node = self.generic_visit(node)             # type: ignore[assignment]
            if node.args or node.keywords:              # type: ignore[attr-defined]
                d.refuse(node, "aot/thread-api", kind, f"`{kind}()` takes no argument")
            return ast.copy_location(ast.Call(func=ast.Name(id=_CLASS[kind], ctx=ast.Load()), args=[], keywords=[]), node)
        if kind == "Condition":
            return self.cond_new(node)
        if kind == "Barrier":
            return self.barrier_new(node)
        if kind in ("Semaphore", "BoundedSemaphore"):
            d.note(kind)
            node = self.generic_visit(node)             # type: ignore[assignment]
            got = _params(node, ("value",))             # type: ignore[arg-type]
            if got is None:
                d.refuse(node, "aot/thread-args", kind, f"`{kind}` takes one argument, `value`")
                return node
            return ast.copy_location(ast.Call(func=ast.Name(id=_CLASS[kind], ctx=ast.Load()),
                                              args=[got.get("value") or ast.Constant(value=1)], keywords=[]), node)
        if kind == "Thread":
            kw = {k.arg: k.value for k in node.keywords if k.arg is not None}
            tgt, argv = kw.get("target"), kw.get("args")
            if isinstance(tgt, ast.Name) and tgt.id in d.fns and isinstance(argv, ast.Tuple):
                for a, p in zip(argv.elts, d.fns[tgt.id].args.args):
                    self.expect(a, p.annotation)
            node = self.generic_visit(node)             # type: ignore[assignment]
            d.pre = self.pre
            d.post = self.post
            return d.thread_site(node)                  # type: ignore[arg-type]
        fam = d.qref(node.func)
        if fam in QUEUE_FAMILIES or (isinstance(node.func, ast.Name) and node.func.id in d.qfamily):
            return _src_of(self.queue_new(node, fam), ast.unparse(node))
        if isinstance(node.func, ast.Attribute) and node.func.attr in _REWRITTEN:
            src = ast.unparse(node)                     # (T1d: what the program wrote, for the type checker's probes)
            got = self.visit_call_attr(node)
            return _src_of(got, src) if got is not node else got
        return self.visit_call_attr(node)

    def visit_call_attr(self, node: ast.Call) -> ast.AST:
        d = self.d
        if isinstance(node.func, ast.Name) and node.func.id in d.fns:
            for a, p in zip(node.args, d.fns[node.func.id].args.args):
                self.expect(a, p.annotation)
        node = self.generic_visit(node)                 # type: ignore[assignment]
        f = node.func                                   # type: ignore[attr-defined]
        if isinstance(f, ast.Attribute):
            args, kws = node.args, node.keywords        # type: ignore[attr-defined]
            recv = self.kind_of(f.value)
            if recv in d.qfamily:
                return self.queue_method(node, f, d.qfamily[recv])     # type: ignore[arg-type]
            if recv in (SEM, BSEM) or (recv is None and f.attr in ("acquire", "release") and (args or kws)
                                       and d.sync & {"Semaphore", "BoundedSemaphore"}):
                return self.sem_method(node, f, recv)                  # type: ignore[arg-type]
            if f.attr == "acquire" and (args or kws) and recv in (LOCK, RLOCK, None):
                return self.acquire(node, f, recv)          # type: ignore[arg-type]
            elif f.attr == "wait_for" and recv in (COND, None) and "wait_for" not in d.user_members:
                return self.wait_for(node, f)                      # tier T1e
            elif f.attr == "notify" and (args or kws) and recv in (COND, None) and "notify" not in d.user_members:
                got = _params(node, ("n",))                        # type: ignore[arg-type]
                if got is None or "n" not in got:
                    d.refuse(node, "aot/thread-args", "notify", "`Condition.notify` takes one argument, `n`")
                    return node
                return _at_loc(ast.Call(func=ast.Attribute(value=f.value, attr="_tp_notify_n", ctx=ast.Load()),
                                        args=[got["n"]], keywords=[]), node)
            elif f.attr == "wait" and (args or kws) and (recv in (EVENT, COND, BARRIER) or (recv is None and "wait" not in d.user_members)):
                got = _params(node, ("timeout",))           # type: ignore[arg-type]
                if got is None:
                    d.refuse(node, "aot/thread-api", "wait", "`Event.wait` takes one argument, `timeout`")
                    return node
                t = got["timeout"]
                if _is_none(t):
                    node.args, node.keywords = [], []   # type: ignore[attr-defined]
                    return node
                d.timed.add("wait")                         # tier T1d: `wait(timeout)` returns the flag
                return _at_loc(ast.Call(func=ast.Attribute(value=f.value, attr="_tp_wait_t", ctx=ast.Load()),
                                        args=[_as_float(t)], keywords=[]), node)
            elif f.attr == "join" and (args or kws) and (recv == THREAD or (recv is None and "join" not in d.user_members and (
                    any(k.arg == "timeout" for k in kws)
                    or any(isinstance(a, ast.Constant) and (a.value is None or isinstance(a.value, (int, float)))
                           for a in args)))):            # (`"x".join(items)` is the str method)
                got = _params(node, ("timeout",))           # type: ignore[arg-type]
                if got is None:
                    d.refuse(node, "aot/thread-api", "join", "`Thread.join` takes one argument, `timeout`")
                    return node
                t = got["timeout"]
                if _is_none(t):
                    node.args, node.keywords = [], []   # type: ignore[attr-defined]
                    return node
                d.timed.add("join")                         # tier T1d: `join(timeout)` returns None, ended or not
                return _at_loc(ast.Call(func=ast.Attribute(value=f.value, attr="_tp_join_t", ctx=ast.Load()),
                                        args=[_as_float(t)], keywords=[]), node)
        return node

    def queue_new(self, node: ast.Call, fam: str | None) -> ast.AST:
        """`queue.Queue(maxsize)` (the class from the annotation it is assigned to, returned as or passed to) or
        `queue.Queue[T](maxsize)`: the generated class, with `maxsize` given (0 when it is not: no bound)."""
        d = self.d
        cls = node.func.id if fam is None else getattr(node, "tp_qcls", None)          # type: ignore[attr-defined]
        node = self.generic_visit(node)                 # type: ignore[assignment]
        fam = fam or d.qfamily[cls]                     # type: ignore[index]
        if cls is None:
            d.refuse(node, "aot/thread-queue-type", f"queue.{fam}",
                     f"`queue.{fam}()` has no element type: assign it to a name, a field or a parameter annotated with one "
                     f"(`q: queue.{fam}[int] = queue.{fam}()`), or write it (`queue.{fam}[int]()`)")
            return node
        if d.qfamily[cls] != fam:
            d.refuse(node, "aot/thread-queue-type", f"queue.{fam}",
                     f"`queue.{fam}()` is assigned to a `{d.qfamily[cls]}[{d.qelem[cls]}]`: annotate a queue with its own class")
            return node
        if fam == "SimpleQueue":
            if node.args or node.keywords:
                d.refuse(node, "aot/thread-api", "SimpleQueue", "`SimpleQueue()` takes no argument")
            args: list[ast.expr] = []
        else:
            got = _params(node, ("maxsize",))
            if got is None:
                d.refuse(node, "aot/thread-api", fam, f"`{fam}(maxsize)` takes one argument, `maxsize`")
                return node
            args = [got.get("maxsize", ast.Constant(value=0))]
        return _at_loc(ast.Call(func=ast.Name(id=cls, ctx=ast.Load()), args=args, keywords=[]), node)

    def queue_method(self, node: ast.Call, f: ast.Attribute, fam: str) -> ast.AST:
        """A method of a queue (tier T1d): the optional and keyword arguments are written out, since AOT has no default
        parameter values; `put_nowait(x)` is `put(x, False)` and `get_nowait()` is `get(False)`, as in queue.py."""
        d = self.d
        allowed = QUEUE_METHODS["SimpleQueue" if fam == "SimpleQueue" else "Queue"]
        m = f.attr
        if m not in allowed:
            if m in QUEUE_METHODS["Queue"] or m in QUEUE_INTERNAL:
                d.refuse(node, "aot/thread-api", f"{fam}.{m}",
                         f"`{fam}.{m}` is not provided (a `{fam}` has {', '.join(sorted(allowed))})")
            return node
        spec = {"put": ("item", "block", "timeout"), "put_nowait": ("item",), "get": ("block", "timeout"), "get_nowait": (),
                "shutdown": ("immediate",)}.get(m, ())
        got = _params(node, spec)
        if got is None or (m in ("put", "put_nowait") and "item" not in got):
            d.refuse(node, "aot/thread-api", f"{fam}.{m}", f"`{fam}.{m}` takes {', '.join(spec) or 'no argument'}"
                     + (" (keywords in that order unless they are names or constants)" if spec else ""))
            return node

        cls = self.kind_of(f.value) or ""

        def call(name: str, args: list[ast.expr]) -> ast.AST:
            if name in ("_tp_put", "_tp_get"):
                name = queue_member(name, cls)
            return _at_loc(ast.Call(func=ast.Attribute(value=f.value, attr=name, ctx=ast.Load()), args=args, keywords=[]),
                           node)

        def timed() -> list[ast.expr]:
            t = got.get("timeout")                      # type: ignore[union-attr]
            if t is None or _is_none(t):
                return [ast.Constant(value=False), ast.Constant(value=0.0)]
            return [ast.Constant(value=True), _as_float(t)]
        if m == "put":
            return call("_tp_put", [got["item"], _bool(got.get("block", ast.Constant(value=True))), *timed()])
        if m == "put_nowait":
            return call("_tp_put", [got["item"], ast.Constant(value=False), ast.Constant(value=False),
                                    ast.Constant(value=0.0)])
        if m == "get":
            return call("_tp_get", [_bool(got.get("block", ast.Constant(value=True))), *timed()])
        if m == "get_nowait":
            return call("_tp_get", [ast.Constant(value=False), ast.Constant(value=False), ast.Constant(value=0.0)])
        if m == "shutdown":
            return call("_tp_shutdown", [_bool(got.get("immediate", ast.Constant(value=False)))])
        return node

    def visit_Attribute(self, node: ast.Attribute) -> ast.AST:
        """The internal attributes of CPython's `Queue` (`queue`, `mutex`, the conditions, `unfinished_tasks`, `_put`, ...)
        and an attribute a `SimpleQueue` does not have are refused (tier T1d)."""
        d = self.d
        if d.queue_used:
            recv = self.kind_of(node.value)
            fam = d.qfamily.get(recv or "")
            if (node.attr in QUEUE_INTERNAL and (fam is not None or (recv is None and node.attr not in d.user_members))) \
                    or (fam == "SimpleQueue" and node.attr in ("maxsize", "is_shutdown")):
                d.refuse(node, "aot/thread-api", f".{node.attr}",
                         f"`.{node.attr}` of a {fam or 'queue'} is not provided (the internals of CPython's queue classes are "
                         "not part of the threads tier)")
        return self.barrier_property(self.generic_visit(node))      # type: ignore[arg-type]

    def acquire(self, node: ast.Call, f: ast.Attribute, recv: str | None) -> ast.AST:
        """`Lock.acquire(blocking)`, `acquire(blocking, timeout)` and the keyword forms. A constant `blocking` with no timeout
        is T1a's `acquire()` / `try_acquire()`; anything else is `_tp_acquire_t(blocking, timeout)` (tier T1d), whose C makes
        CPython's checks, with -1 (the default, no timeout) when the timeout is not given."""
        d = self.d
        if recv is None and "acquire" in d.user_members:
            d.refuse(node, "aot/thread-api", "acquire",
                     "a class of this program defines `acquire`, so `acquire(<argument>)` cannot be told from "
                     "`Lock.acquire(False)`; use `lock.acquire()` or rename the method")
            return node
        got = _params(node, ("blocking", "timeout"))
        if got is None:
            d.refuse(node, "aot/thread-api", "acquire", "`Lock.acquire` takes `blocking` and `timeout`, in that order when "
                     "both are given by keyword and are not names or constants")
            return node
        b, t = got.get("blocking"), got.get("timeout")
        if t is None and (b is None or (isinstance(b, ast.Constant) and isinstance(b.value, bool))):
            node.args, node.keywords = [], []
            if b is not None and not b.value:                       # type: ignore[attr-defined]
                f.attr = "try_acquire"
            return node
        if t is not None and _is_none(t):
            d.refuse(node, "aot/thread-api", "acquire", "`Lock.acquire(timeout=None)` is a TypeError in CPython (the timeout "
                     "is a number; -1, the default, waits for ever)")
            return node
        d.timed.add("acquire")
        blocking = b if b is not None else ast.Constant(value=True)
        if not (isinstance(blocking, ast.Constant) and isinstance(blocking.value, bool)):
            blocking = ast.Call(func=ast.Name(id="bool", ctx=ast.Load()), args=[blocking], keywords=[])
        timeout = _as_float(t) if t is not None else ast.Constant(value=-1.0)
        return _at_loc(ast.Call(func=ast.Attribute(value=f.value, attr="_tp_acquire_t", ctx=ast.Load()),
                                args=[blocking, timeout], keywords=[]), node)

    def barrier_new(self, node: ast.Call) -> ast.AST:
        """`Barrier(parties, action=None, timeout=None)`: `action` is the name of a module-level function of no parameters
        (held as its number), `timeout` a number or None."""
        d = self.d
        d.note("Barrier")
        node = self.generic_visit(node)                 # type: ignore[assignment]
        got = _params(node, ("parties", "action", "timeout"))        # type: ignore[arg-type]
        if got is None or "parties" not in got:
            d.refuse(node, "aot/thread-args", "Barrier", "`Barrier` takes `parties`, `action` and `timeout`")
            return node
        act = got.get("action")
        number = 0
        if act is not None and not _is_none(act):
            fn = d.fns.get(act.id) if isinstance(act, ast.Name) else None
            if fn is None or fn.args.args or fn.args.defaults or fn.args.vararg or fn.args.kwarg or fn.args.kwonlyargs \
                    or d.needs.get(act.id):                           # type: ignore[union-attr]
                d.refuse(node, "aot/thread-args", "action", "`action=` is the name of a module-level function of no "
                         "parameters that reads no module slot (a Barrier's method calls it, and a method cannot take a slot "
                         "as a parameter)")
                return node
            if act.id not in d.actions:                               # type: ignore[union-attr]
                d.actions.append(act.id)                              # type: ignore[union-attr]
            number = d.actions.index(act.id) + 1                      # type: ignore[union-attr]
        t = got.get("timeout")
        timed = t is not None and not _is_none(t)
        return ast.copy_location(ast.Call(func=ast.Name(id=BARRIER, ctx=ast.Load()),
                                          args=[got["parties"], ast.Constant(value=number), ast.Constant(value=timed),
                                                _as_float(t) if timed else ast.Constant(value=0.0)], keywords=[]), node)

    def barrier_property(self, node: ast.AST) -> ast.AST:
        """`barrier.n_waiting` and `barrier.broken` are properties: calls of the generated methods (a receiver whose class
        is not known is taken for a Barrier unless a class of the program has such an attribute)."""
        if isinstance(node, ast.Attribute) and node.attr in ("n_waiting", "broken") and isinstance(node.ctx, ast.Load) \
                and "Barrier" in self.d.sync:
            recv = self.kind_of(node.value)
            if recv == BARRIER or (recv is None and node.attr not in self.d.user_members):
                return _at_loc(ast.Call(func=ast.Attribute(value=node.value, attr="_tp_" + node.attr, ctx=ast.Load()),
                                        args=[], keywords=[]), node)
        return node

    def cond_new(self, node: ast.Call) -> ast.AST:
        """`Condition()` (its own RLock), `Condition(None)` and `Condition(lock)` of a lock whose class (Lock or RLock) the
        annotations give: a call of the prelude function that binds the native condition to that lock's block."""
        d = self.d
        d.note("Condition")
        node = self.generic_visit(node)                 # type: ignore[assignment]
        got = _params(node, ("lock",))                  # type: ignore[arg-type]
        if got is None:
            d.refuse(node, "aot/thread-args", "Condition", "`Condition` takes one argument, `lock`")
            return node
        lk = got.get("lock")
        if lk is None or _is_none(lk):
            fn = "_tp_cond_new"
            args: list[ast.expr] = []
        else:
            k = self.kind_of(lk)
            if k is None and isinstance(lk, ast.Call):
                c = d.callee(lk.func)
                k = _CLASS[c] if c is not None else None
            if k == LOCK:
                fn = "_tp_cond_lock"
            elif k == RLOCK:
                fn, d.sync = "_tp_cond_rlock", d.sync | {"RLock"}
            else:
                d.refuse(node, "aot/thread-api", "Condition", "`Condition(lock)`: the class of `lock` (Lock or RLock) is not "
                         "known here; annotate the name, the parameter or the field, or write the constructor call")
                return node
            args = [lk]
        return ast.copy_location(ast.Call(func=ast.Name(id=fn, ctx=ast.Load()), args=args, keywords=[]), node)

    def wait_for(self, node: ast.Call, f: ast.Attribute) -> ast.AST:
        """`cond.wait_for(pred[, timeout])` with `pred` the name of a module-level function of no parameters that returns a
        bool: a call of a generated module function that is threading.py's loop (`pred` called inline; the module slots it
        reads are its extra parameters, as for a thread target)."""
        d = self.d
        got = _params(node, ("predicate", "timeout"))   # type: ignore[arg-type]
        pred = got.get("predicate") if got else None
        if got is None or pred is None:
            d.refuse(node, "aot/thread-args", "wait_for", "`wait_for` takes `predicate` and `timeout`")
            return node
        fn = d.fns.get(pred.id) if isinstance(pred, ast.Name) else None
        slots = d.needs.get(pred.id, []) if isinstance(pred, ast.Name) else []
        if fn is None or len(fn.args.args) != len(slots) or fn.args.defaults or fn.args.vararg or fn.args.kwarg \
                or fn.args.kwonlyargs:
            d.refuse(node, "aot/thread-api", "wait_for", "`wait_for(predicate)`: the predicate is the name of a module-level "
                     "function of no parameters (a lambda makes a closure, which the AOT mode does not have; keep the state "
                     "the predicate reads in a module-level list or object)")
            return node
        if fn.returns is None or ast.unparse(fn.returns) != "bool":
            d.refuse(node, "aot/thread-api", "wait_for", f"`{pred.id}` is a predicate: annotate it `-> bool` (the result of "
                     "`wait_for` is its last result)")
            return node
        t = got.get("timeout")
        timed = t is not None and not _is_none(t)
        key = (pred.id, timed)
        if key not in d.waitfors:
            d.waitfors[key] = f"_tp_wf_{len(d.waitfors)}"
            params = "".join(f", {a.arg}: {ast.unparse(a.annotation)}" for a in fn.args.args)
            call = f"{pred.id}({', '.join(a.arg for a in fn.args.args)})"
            clock = ("        if not have_end:\n"
                     "            endtime = c._tp_now() + waittime\n"
                     "            have_end = True\n"
                     "        else:\n"
                     "            waittime = endtime - c._tp_now()\n"
                     "            if waittime <= 0.0:\n"
                     "                brk = True\n") if timed else ""
            wait = "c._tp_wait_t(waittime)" if timed else "c.wait()"
            text = (f"def {d.waitfors[key]}(c: {COND}, timeout: float{params}) -> bool:\n"
                    "    endtime: float = 0.0\n    have_end: bool = False\n    waittime: float = timeout\n"
                    f"    brk: bool = False\n    result: bool = {call}\n"
                    f"    while (not result) and not brk:\n{clock}"
                    f"        if not brk:\n            {wait}\n            result = {call}\n    return result\n")
            d.defs += _parse(text, node.lineno)
        args = [f.value, _as_float(t) if timed else ast.Constant(value=0.0)] + [ast.Name(id=n, ctx=ast.Load()) for n in slots]
        return _at_loc(ast.Call(func=ast.Name(id=d.waitfors[key], ctx=ast.Load()), args=args, keywords=[]), node)

    def sem_method(self, node: ast.Call, f: ast.Attribute, recv: str | None) -> ast.AST:
        """`Semaphore.acquire(blocking, timeout)` and `release(n)` of a receiver of a known class (a Semaphore's `timeout` is
        None by default and a negative one is 0, unlike a Lock's, so the receiver must be known where a program also has
        semaphores)."""
        d = self.d
        args, kws = node.args, node.keywords
        if recv is None:
            d.refuse(node, "aot/thread-api", f.attr, f"the class of the receiver of `.{f.attr}(...)` is not known, and this "
                     "program uses a semaphore, whose arguments mean something else than a lock's: annotate the name, the "
                     "parameter or the field")
            return node
        if f.attr == "release":
            if not (args or kws):
                return node
            got = _params(node, ("n",))
            if got is None or "n" not in got:
                d.refuse(node, "aot/thread-args", "release", "`release` takes one argument, `n`")
                return node
            return _at_loc(ast.Call(func=ast.Attribute(value=f.value, attr="_tp_release_n", ctx=ast.Load()),
                                    args=[got["n"]], keywords=[]), node)
        if f.attr != "acquire" or not (args or kws):
            return node
        got = _params(node, ("blocking", "timeout"))
        if got is None:
            d.refuse(node, "aot/thread-api", "acquire", "`acquire` takes `blocking` and `timeout`, in that order when both "
                     "are given by keyword and are not names or constants")
            return node
        b, t = got.get("blocking"), got.get("timeout")
        timed = t is not None and not _is_none(t)
        if not timed and (b is None or (isinstance(b, ast.Constant) and isinstance(b.value, bool))):
            node.args, node.keywords = [], []
            if b is not None and not b.value:                       # type: ignore[attr-defined]
                f.attr = "try_acquire"
            return node
        blocking = b if b is not None else ast.Constant(value=True)
        if not (isinstance(blocking, ast.Constant) and isinstance(blocking.value, bool)):
            blocking = ast.Call(func=ast.Name(id="bool", ctx=ast.Load()), args=[blocking], keywords=[])
        return _at_loc(ast.Call(func=ast.Attribute(value=f.value, attr="_tp_acquire", ctx=ast.Load()),
                                args=[blocking, ast.Constant(value=timed), _as_float(t) if timed else ast.Constant(value=0.0)],
                                keywords=[]), node)

    # -- tier T1d: what a receiver is, read off the annotations (the desugar runs before the types are known)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.AST:
        saved, saved_ret = self.scope, self.ret
        self.scope = self.d.scope_kinds(node.body, node.args.args, self.cls)
        self.ret = node.returns
        try:
            return self.generic_visit(node)
        finally:
            self.scope, self.ret = saved, saved_ret

    def visit_ClassDef(self, node: ast.ClassDef) -> ast.AST:
        saved = self.cls
        self.cls = node.name
        try:
            return self.generic_visit(node)
        finally:
            self.cls = saved

    def visit_If(self, node: ast.If) -> ast.AST:
        if self.scope is None and isinstance(node.test, ast.Compare) and isinstance(node.test.left, ast.Name) \
                and node.test.left.id == "__name__":
            self.scope = self.d.scope_kinds(node.body, [], None)
            try:
                return self.generic_visit(node)
            finally:
                self.scope = None
        return self.generic_visit(node)

    def kind_of(self, e: ast.expr) -> str | None:
        """The class of `e` when the annotations say it (a name of this scope, `self.f`, `x.f`), else None."""
        if isinstance(e, ast.Name):
            return (self.scope or {}).get(e.id)
        if isinstance(e, ast.Attribute):
            owner = self.cls if isinstance(e.value, ast.Name) and e.value.id == "self" and self.cls else self.kind_of(e.value)
            if owner is not None:
                return self.d.fields.get(owner, {}).get(e.attr)
        return None


def _orderable(e: ast.expr) -> bool:
    """Is `e` an element type that `<` compares in the AOT mode (a PriorityQueue's)?"""
    if isinstance(e, ast.Name):
        return e.id in ("int", "float", "str", "bytes")
    if isinstance(e, ast.Subscript) and isinstance(e.value, ast.Name) and e.value.id == "tuple":
        # (#443 T1d: a float element is ordered as CPython orders it; two NaNs at one position, whose order depends on
        # whether they are one float object, stop the program: tuples.py `_tp_nan_pair`)
        parts = e.slice.elts if isinstance(e.slice, ast.Tuple) else [e.slice]
        return bool(parts) and all(isinstance(p, ast.Name) and p.id in ("int", "float", "str") for p in parts)
    if isinstance(e, ast.Subscript) and isinstance(e.value, ast.Name) and e.value.id == "set":
        return True             # (#443 T1d: `<` of sets is the proper subset test, CPython's heap makes the same calls)
    return False


# element types a queue's list cannot hold in the AOT mode (no `list[...]` field of them: `bytes`, `str | None`, sets)
_NOT_QUEUE_ELEM = re.compile(r"\b(bytearray|frozenset)\b")


def _bool(e: ast.expr) -> ast.expr:
    """A `block` or `immediate` argument as the bool the prelude takes (CPython reads its truth)."""
    if isinstance(e, ast.Constant):
        return ast.Constant(value=bool(e.value))
    return ast.Call(func=ast.Name(id="bool", ctx=ast.Load()), args=[e], keywords=[])


def _params(node: ast.Call, names: tuple[str, ...]) -> dict[str, ast.expr] | None:
    """The arguments of a call by parameter name, or None when they do not fit `names` (too many, unknown or repeated
    keywords, or keywords whose written order differs from the parameter order while one of them may have an effect, which
    a positional call would evaluate in another order)."""
    if len(node.args) > len(names) or any(isinstance(a, ast.Starred) for a in node.args):
        return None
    out = dict(zip(names, node.args))
    order = []
    for k in node.keywords:
        if k.arg is None or k.arg not in names or k.arg in out:
            return None
        out[k.arg] = k.value
        order.append(names.index(k.arg))
    if order != sorted(order) and not all(isinstance(k.value, (ast.Name, ast.Constant)) for k in node.keywords):
        return None
    return out


# tier T1d: the methods whose calls the desugar may rewrite (`tp_src` keeps the call as written)
_REWRITTEN = frozenset({"put", "put_nowait", "get", "get_nowait", "shutdown", "acquire", "wait", "join", "release", "wait_for",
                        "notify"})


def _src_of(node: ast.AST, src: str) -> ast.AST:
    """`node` (a rewritten call) remembers the call as written (`comprehensions._src`, the type checker's probes)."""
    if isinstance(node, ast.Call):
        node.tp_src = src                               # type: ignore[attr-defined]
    return node


def _is_none(e: ast.expr) -> bool:
    return isinstance(e, ast.Constant) and e.value is None


def _as_float(e: ast.expr) -> ast.expr:
    """A timeout as the float the runtime takes (an int constant folded, anything else through `float(...)`)."""
    if isinstance(e, ast.Constant) and isinstance(e.value, (int, float)) and not isinstance(e.value, bool):
        return ast.Constant(value=float(e.value))
    return ast.Call(func=ast.Name(id="float", ctx=ast.Load()), args=[e], keywords=[])


class _Desugar:
    def __init__(self, tree: ast.Module) -> None:
        self.tree = tree
        self.found: list[Finding] = []
        self.mods: set[str] = set()                      # names bound to the module `threading`
        self.names: dict[str, str] = {}                  # local name -> "Thread" | "Lock" (from threading import ...)
        self.sites: list[Site] = []
        self.hidden_names = 0
        self.fns = {s.name: s for s in tree.body if isinstance(s, ast.FunctionDef)}
        self.classes = {s.name for s in tree.body if isinstance(s, ast.ClassDef)}
        self.user_members: set[str] = set()              # attributes some class of the program defines
        for c in tree.body:
            if isinstance(c, ast.ClassDef):
                for st in c.body:
                    if isinstance(st, ast.FunctionDef):
                        self.user_members.add(st.name)
                    elif isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name):
                        self.user_members.add(st.target.id)
                    for n in ast.walk(st):
                        if isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Store):
                            self.user_members.add(n.attr)
        self.defs: list[ast.stmt] = []
        self.pre: list[ast.stmt] = []
        self.post: list[ast.stmt] = []
        # PR-D1 with T1: the classes whose instances hold, or may hold, an object with a finalizer
        from typedpython.aotcheck import finalizer_classes          # (aotcheck imports frontend, which imports this module)
        self.finalizers = finalizer_classes(tree.body)
        self.with_count = 0
        self.event_used = False                          # T1c: the program names threading.Event
        self.sync: set[str] = set()                      # T1e: the SYNC classes the program names
        self.broken_used = False                         # T1e: the program names threading.BrokenBarrierError
        self.excs: dict[str, str] = {}                   # T1e: local name -> "BrokenBarrierError" (from threading import)
        self.actions: list[str] = []                     # T1e: the functions named as a Barrier's `action`, by number - 1
        self.waitfors: dict[tuple[str, bool], str] = {}  # T1e: (predicate, timed) -> the generated `wait_for` function
        self.needs: dict[str, list[str]] = {}            # T1b: function -> the module slots it reads (they are its extra params)
        self.timed: set[str] = set()                     # T1d: "acquire", "wait", "join": the timed forms the program uses
        self.qmods: set[str] = set()                     # T1d: names bound to the module `queue`
        self.qnames: dict[str, str] = {}                 # T1d: local name -> "Queue", ..., "Empty", ... (from queue import)
        self.qclasses: dict[tuple[str, str], str] = {}   # T1d: (family, element annotation) -> the generated class
        self.qfamily: dict[str, str] = {}                # T1d: generated class -> "Queue" | "LifoQueue" | ...
        self.qelem: dict[str, str] = {}                  # T1d: generated class -> its element annotation
        self.queue_used = False                          # T1d: the program imports `queue`
        self.fields: dict[str, dict[str, str]] = {}      # T1d: class -> field -> the class its annotation names

    def refuse(self, node: ast.AST | int, rule: str, name: str, message: str) -> None:
        line = node if isinstance(node, int) else getattr(node, "lineno", 1)
        self.found.append((line, rule, name, message))

    def note(self, kind: str) -> None:
        """The program names `threading.<kind>`: its prelude class is added."""
        self.event_used |= kind == "Event"
        if kind in SYNC:
            self.sync.add(kind)

    def callee(self, f: ast.expr) -> str | None:
        if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id in self.mods \
                and f.attr in _CLASS:
            return f.attr
        if isinstance(f, ast.Name) and f.id in self.names:
            return self.names[f.id]
        return None

    # -- tier T1d: `queue`

    def qref(self, e: ast.expr) -> str | None:
        """"Queue", ..., "Empty", ... when `e` names one of the `queue` classes, else None."""
        if isinstance(e, ast.Attribute) and isinstance(e.value, ast.Name) and e.value.id in self.qmods \
                and (e.attr in QUEUE_FAMILIES or e.attr in QUEUE_EXC):
            return e.attr
        if isinstance(e, ast.Name) and e.id in self.qnames:
            return self.qnames[e.id]
        return None

    def qclass(self, family: str, elem: ast.expr, at: ast.AST) -> str:
        """The generated class of a `family[elem]` (one per family and element annotation)."""
        text = ast.unparse(elem)
        key = (family, text)
        if key in self.qclasses:
            return self.qclasses[key]
        base = f"_tp_{family}_" + (re.sub(r"[^0-9A-Za-z]+", "_", text).strip("_") or "x")
        name = base
        while name in self.qfamily:
            name = f"{base}_{len(self.qfamily)}"
        self.qclasses[key] = name
        self.qfamily[name] = family
        self.qelem[name] = text
        from typedpython.aotcheck import annotation_names
        if annotation_names(elem) & self.finalizers:
            self.refuse(at, "aot/thread-queue-type", f"{family}[{text}]",
                        f"a `{family}` of `{text}`, which holds an instance of a class with `__del__`: the queue's list may "
                        "keep a reference to an item after `get` returned it, so the finalizer could run later than in CPython")
        if _NOT_QUEUE_ELEM.search(text):
            self.refuse(at, "aot/thread-queue-type", f"{family}[{text}]",
                        f"a `{family}` of `{text}`: the AOT mode keeps a queue's items in a `list[{text}]` field, which it "
                        "does not have for `bytes`, `str | None` and sets (a queue holds `int`, `float`, `bool`, `str`, "
                        "instances, `Lock`, `Event`, queues, tuples, lists and dicts)")
        elif family == "PriorityQueue" and not _orderable(elem):
            self.refuse(at, "aot/thread-queue-type", f"PriorityQueue[{text}]",
                        f"a `PriorityQueue` of `{text}`: its elements are compared with `<`, which the AOT mode does for `int`, "
                        "`float`, `str`, `bytes`, sets and tuples of `int`, `float` and `str`")
        return name

    # -- tier T1d: the class of a name or a field, read off the annotations

    def kind_of_value(self, v: ast.expr | None, known: dict[str, str]) -> str | None:
        if isinstance(v, ast.Call):
            k = self.callee(v.func)
            if k is not None:
                return _CLASS[k]
            if isinstance(v.func, ast.Name) and v.func.id in self.qfamily:
                return v.func.id
            if isinstance(v.func, ast.Name) and v.func.id in self.classes and not v.func.id.startswith("_tp_"):
                return v.func.id                                  # (T1e: `p = Pool(2)`, so `p.sem` is a field of Pool)
            if isinstance(v.func, ast.Name) and v.func.id in self.fns and self.fns[v.func.id].returns is not None:
                return ast.unparse(self.fns[v.func.id].returns)   # (a function annotated `-> C`)
            f = v.func
            if isinstance(f, ast.Attribute) and f.attr in ("get", "get_nowait"):      # an item of a queue of queues
                recv = known.get(f.value.id) if isinstance(f.value, ast.Name) else None
                if recv in self.qelem:
                    return self.qelem[recv]
        if isinstance(v, ast.Name):
            return known.get(v.id)
        if isinstance(v, ast.Attribute) and isinstance(v.value, ast.Name):        # (T1e: `sem = p.sem`)
            owner = known.get(v.value.id)
            if owner is not None:
                return self.fields.get(owner, {}).get(v.attr)
        return None

    def scope_kinds(self, body: list[ast.stmt], params: list[ast.arg], cls: str | None) -> dict[str, str]:
        """name -> the class of the name, for the names of one function (or of the `__main__` block) whose annotation, or
        whose value (a constructor of a threads class, another such name, the loop over a list of them), says it."""
        known: dict[str, str] = {}
        for a in params:
            if a.annotation is not None:
                known[a.arg] = ast.unparse(a.annotation)
        for _ in range(2):                              # (a name bound from a name bound later in the text)
            for n in (x for st in body for x in ast.walk(st)):
                if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
                    known[n.target.id] = ast.unparse(n.annotation)
                elif isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
                    k = self.kind_of_value(n.value, known)
                    if k is not None:
                        known.setdefault(n.targets[0].id, k)
                elif isinstance(n, ast.For) and isinstance(n.target, ast.Name):
                    it = n.iter
                    seq = known.get(it.id) if isinstance(it, ast.Name) else (
                        self.fields.get(cls or "", {}).get(it.attr) if isinstance(it, ast.Attribute)
                        and isinstance(it.value, ast.Name) and it.value.id == "self" else None)
                    if seq is not None and seq.startswith("list[") and seq.endswith("]"):
                        known.setdefault(n.target.id, seq[5:-1])
        return known

    def class_fields(self) -> None:
        for c in self.tree.body:
            if not isinstance(c, ast.ClassDef):
                continue
            got: dict[str, str] = {}
            for st in c.body:
                if isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name):
                    got[st.target.id] = ast.unparse(st.annotation)
            for n in ast.walk(c):
                if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Attribute) \
                        and isinstance(n.target.value, ast.Name) and n.target.value.id == "self":
                    got.setdefault(n.target.attr, ast.unparse(n.annotation))
                elif isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Attribute) \
                        and isinstance(n.targets[0].value, ast.Name) and n.targets[0].value.id == "self":
                    k = self.kind_of_value(n.value, {})
                    if k is not None:
                        got.setdefault(n.targets[0].attr, k)
            self.fields[c.name] = got

    # -- imports

    def imports(self) -> int | None:
        """Take the `threading` imports out of the module. Returns the line of the first one (None: there is none)."""
        first = None
        body: list[ast.stmt] = []
        for s in self.tree.body:
            if isinstance(s, ast.Import) and any(a.name == "threading" for a in s.names):
                first = first or s.lineno
                for a in s.names:
                    if a.name == "threading":
                        self.mods.add(a.asname or "threading")
                rest = [a for a in s.names if a.name != "threading"]
                if rest:
                    s.names = rest
                    body.append(s)
            elif isinstance(s, ast.Import) and any(a.name == "queue" for a in s.names):
                first = first or s.lineno                 # tier T1d
                self.queue_used = True
                for a in s.names:
                    if a.name == "queue":
                        self.qmods.add(a.asname or "queue")
                rest = [a for a in s.names if a.name != "queue"]
                if rest:
                    s.names = rest
                    body.append(s)
            elif isinstance(s, ast.ImportFrom) and s.level == 0 and s.module == "queue":
                first = first or s.lineno
                self.queue_used = True
                for a in s.names:
                    if a.name in QUEUE_FAMILIES or a.name in QUEUE_EXC:
                        self.qnames[a.asname or a.name] = a.name
                    else:
                        self.refuse(s, "aot/thread-api", f"queue.{a.name}",
                                    f"`queue.{a.name}` is outside the threads tier (`Queue`, `LifoQueue`, `PriorityQueue`, "
                                    "`SimpleQueue`, `Empty`, `Full` and `ShutDown` only)")
            elif isinstance(s, ast.ImportFrom) and s.level == 0 and s.module == "threading":
                first = first or s.lineno
                for a in s.names:
                    if a.name in _CLASS:
                        self.names[a.asname or a.name] = a.name
                    elif a.name == "BrokenBarrierError":
                        self.excs[a.asname or a.name] = a.name
                    else:
                        self.refuse(s, "aot/thread-api", f"threading.{a.name}",
                                    f"`threading.{a.name}` is outside the threads tier (`Thread`, `Lock` and `Event` only)")
            else:
                body.append(s)
        self.tree.body = body
        return first

    # -- T1b: single-assignment module slots

    def slot_ann(self, s: ast.stmt) -> tuple[str, ast.expr] | None:
        """(name, annotation) when `s` is a module slot: `X: T = <expr>` of a container or instance type, or `X = Lock()`."""
        if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name) and s.value is not None:
            if isinstance(s.value, ast.Constant) or ast.unparse(s.annotation) in ("int", "float", "bool", "str"):
                return None
            return s.target.id, s.annotation
        if isinstance(s, ast.Assign) and len(s.targets) == 1 and isinstance(s.targets[0], ast.Name) \
                and isinstance(s.value, ast.Call) and self.callee(s.value.func) in ("Lock", "Event") + SYNC:
            return s.targets[0].id, ast.Name(id=_CLASS[self.callee(s.value.func)], ctx=ast.Load())      # type: ignore[index]
        return None

    def slots(self) -> None:
        """A module-level `name: T = <expression>` of container, instance or Lock type is evaluated once, at the top of the
        entry block, and never rebound. Each function that reads it (directly or through a call, or by starting a thread
        whose target does) takes it as an extra trailing parameter of the same name and every call passes it on, so the
        existing typed machinery (parameters, borrowing, counts) carries it and the escape analysis sees where it goes."""
        tree = self.tree
        slot: dict[str, tuple[ast.stmt, ast.expr]] = {}
        order: list[str] = []
        for s in tree.body:
            got = self.slot_ann(s)
            if got is not None:
                if got[0] in slot or got[0] in self.fns or got[0] in self.classes:
                    self.refuse(s, "aot/global", got[0], f"the module slot `{got[0]}` is assigned twice: a slot is assigned once")
                    continue
                slot[got[0]] = (s, got[1])
                order.append(got[0])
        if not slot:
            return
        direct: dict[str, set[str]] = {}
        calls: dict[str, set[str]] = {}
        for fname, f in self.fns.items():
            params = {a.arg for a in f.args.args}
            stored = {n.id for n in ast.walk(f) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
            for n in ast.walk(f):
                if isinstance(n, ast.Global) and any(x in slot for x in n.names):
                    self.refuse(n, "aot/global", ", ".join(n.names), "a module slot is never rebound (`global` is refused): "
                                "keep a changing value inside the list or the instance it holds")
            direct[fname] = {n.id for n in ast.walk(f) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)
                             and n.id in slot and n.id not in params and n.id not in stored}
            c: set[str] = set()
            for n in ast.walk(f):
                if isinstance(n, ast.Call):
                    if isinstance(n.func, ast.Name) and n.func.id in self.fns:
                        c.add(n.func.id)
                    if isinstance(n.func, ast.Attribute) and n.func.attr == "wait_for" and n.args \
                            and isinstance(n.args[0], ast.Name) and n.args[0].id in self.fns:
                        c.add(n.args[0].id)             # (T1e: the generated loop calls the predicate where this is called)
                    if self.callee(n.func) == "Thread":
                        for k in n.keywords:
                            if k.arg == "target" and isinstance(k.value, ast.Name) and k.value.id in self.fns:
                                c.add(k.value.id)
            calls[fname] = c
        need = {f: set(d) for f, d in direct.items()}
        changed = True
        while changed:
            changed = False
            for f, cs in calls.items():
                for g in cs:
                    if not need[g] <= need[f]:
                        need[f] |= need[g]
                        changed = True
        for c in tree.body:
            if isinstance(c, ast.ClassDef):
                for n in ast.walk(c):
                    if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and (n.id in slot or (n.id in self.fns and need.get(n.id))):
                        self.refuse(n, "aot/global", n.id, f"`{n.id}` needs a module slot, which only module-level functions "
                                    "can read here (a method cannot take it as a parameter): pass the object in")
        for fname, f in self.fns.items():
            if not need[fname]:
                continue
            if f.args.defaults or f.args.kwonlyargs or f.args.vararg or f.args.kwarg:
                self.refuse(f, "aot/global", fname, f"`{fname}` reads a module slot and takes a default, keyword-only, `*args` or "
                            "`**kwargs` parameter: a slot reader takes plain positional parameters")
                continue
            mine = [n for n in order if n in need[fname]]
            self.needs[fname] = mine
            for n in mine:
                f.args.args.append(ast.arg(arg=n, annotation=copy.deepcopy(slot[n][1])))
        main_if = None
        for s in tree.body:
            if isinstance(s, ast.If) and isinstance(s.test, ast.Compare) and isinstance(s.test.left, ast.Name) \
                    and s.test.left.id == "__name__":
                main_if = s
        scopes: list[list[ast.stmt]] = [f.body for f in self.fns.values()]
        if main_if is not None:
            scopes.append(main_if.body)

        class Pass(ast.NodeTransformer):
            def visit_Call(self_, node: ast.Call) -> ast.AST:          # noqa: N805
                node = self_.generic_visit(node)                       # type: ignore[assignment]
                if isinstance(node.func, ast.Name) and node.func.id in self.needs:       # type: ignore[attr-defined]
                    if node.keywords:                                                   # type: ignore[attr-defined]
                        self.refuse(node, "aot/global", node.func.id, "a call of a module-slot reader passes its arguments "   # type: ignore[attr-defined]
                                    "by position")
                    else:
                        node.args = list(node.args) + [ast.Name(id=n, ctx=ast.Load()) for n in self.needs[node.func.id]]   # type: ignore[attr-defined]
                return node

        for body in scopes:
            for i, st in enumerate(body):
                body[i] = Pass().visit(st)
        moved = [slot[n][0] for n in order]
        tree.body = [s for s in tree.body if not any(s is m for m in moved)]
        if main_if is not None:
            main_if.body[0:0] = moved
        else:
            tree.body.extend(moved)

    def start_sites(self) -> None:
        """`Thread(...)` is started in a function or in the `if __name__ == "__main__":` block, never in a module body that
        runs at import (4.4.1: no thread runs while an import is in progress, and every module slot is assigned first)."""
        for s in self.tree.body:
            if isinstance(s, (ast.FunctionDef, ast.ClassDef, ast.Import, ast.ImportFrom)):
                continue
            if isinstance(s, ast.If) and isinstance(s.test, ast.Compare) and isinstance(s.test.left, ast.Name) \
                    and s.test.left.id == "__name__":
                continue
            for n in ast.walk(s):
                if isinstance(n, ast.Call) and self.callee(n.func) == "Thread":
                    self.refuse(n, "aot/thread-start-site", "Thread", "a thread is created and started in a function or in "
                                "the `if __name__ == \"__main__\":` block, not in a module body that runs at import")
                    break

    # -- a Thread(...) construction

    def fresh(self, e: ast.expr) -> bool:
        """Is `e` a new allocation whose only reference is the thread's (R1's transfer)?"""
        if isinstance(e, (ast.List, ast.ListComp, ast.Dict, ast.DictComp, ast.Set, ast.SetComp)):
            return True
        if isinstance(e, ast.BinOp) and isinstance(e.op, (ast.Mult, ast.Add)):
            return isinstance(e.left, ast.List) or isinstance(e.right, ast.List)
        if isinstance(e, ast.Call) and isinstance(e.func, ast.Name) and e.func.id in self.classes \
                and not e.func.id.startswith("_tp_"):
            return True
        return False

    def thread_site(self, node: ast.Call) -> ast.AST:
        line = node.lineno
        kw = {k.arg: k.value for k in node.keywords if k.arg is not None}
        bad = False
        if node.args:
            self.refuse(node, "aot/thread-args", "Thread", "`Thread(...)` takes keyword arguments only here "
                        "(`target=`, `args=`, `name=`, `daemon=`)")
            bad = True
        for k in node.keywords:
            if k.arg is None or k.arg not in ("target", "args", "name", "daemon"):
                self.refuse(node, "aot/thread-api", f"Thread({k.arg or '**'}=)", f"`Thread({k.arg or '**'}=...)` is outside "
                            "the first threads step (`target=`, `args=`, `name=` and `daemon=` only; no `kwargs=`, `group=`)")
                bad = True
        target = kw.get("target")
        if not isinstance(target, ast.Name) or target.id not in self.fns:
            self.refuse(node, "aot/thread-args", "target", "`target=` is the name of a module-level function of the "
                        "program (not a lambda, a method, a local function or a class)")
            return node
        f = self.fns[target.id]
        fa = f.args
        if fa.vararg or fa.kwarg or fa.kwonlyargs or fa.posonlyargs or fa.defaults:
            self.refuse(node, "aot/thread-args", target.id, f"`{target.id}` takes a `*args`, `**kwargs`, a default or a "
                        "keyword-only parameter: a thread target takes plain positional parameters")
            return node
        argv = kw.get("args")
        if argv is None:
            elts: list[ast.expr] = []
        elif isinstance(argv, ast.Tuple) and not any(isinstance(e, ast.Starred) for e in argv.elts):
            elts = list(argv.elts)
        else:
            self.refuse(node, "aot/thread-args", "args", "`args=` is a tuple display `(a, b)`")
            return node
        slots = self.needs.get(target.id, [])           # T1b: the module slots the target reads travel as extra arguments
        if len(elts) != len(fa.args) - len(slots):
            self.refuse(node, "aot/thread-args", target.id,
                        f"`Thread(target={target.id}, args=...)` passes {len(elts)} argument(s) and `{target.id}` takes "
                        f"{len(fa.args) - len(slots)} (CPython would raise TypeError in the new thread)")
            return node
        elts = elts + [ast.Name(id=n, ctx=ast.Load()) for n in slots]
        name = None
        if "name" in kw:
            v = kw["name"]
            if isinstance(v, ast.Constant) and isinstance(v.value, str):
                name = v.value
            else:
                self.refuse(node, "aot/thread-args", "name", "`name=` is a str constant")
                bad = True
        daemon = False
        if "daemon" in kw:
            v = kw["daemon"]
            if isinstance(v, ast.Constant) and isinstance(v.value, bool):
                daemon = v.value
            else:
                self.refuse(node, "aot/thread-args", "daemon", "`daemon=` is the constant True or False")
                bad = True
        anns: list[ast.expr] = []
        for i, (p, e) in enumerate(zip(fa.args, elts)):
            if p.annotation is None:
                self.refuse(node, "aot/thread-args", target.id, f"the parameter `{p.arg}` of `{target.id}` has no type annotation")
                return node
            anns.append(copy.deepcopy(p.annotation))
        if bad:
            return node
        k = len(self.sites)
        site = Site(k, line, target.id, name, daemon, {len(elts) - len(slots) + i: n for i, n in enumerate(slots)})
        self.sites.append(site)
        if any(ast.unparse(a) not in _SCALARS for a in anns):
            # a list or an instance argument is held in a name first (the AOT mode creates a list only into a name)
            held: list[ast.expr] = []
            for a, e in zip(anns, elts):
                if isinstance(e, (ast.Name, ast.Constant)):
                    held.append(e)
                    continue
                self.hidden_names += 1
                h = f"_tp_a{self.hidden_names}"
                self.pre.append(_at_loc(ast.AnnAssign(target=ast.Name(id=h, ctx=ast.Store()), annotation=copy.deepcopy(a),
                                                      value=e, simple=1), node))
                held.append(ast.Name(id=h, ctx=ast.Load()))
                from typedpython.aotcheck import annotation_names
                if annotation_names(a) & self.finalizers:
                    # CPython holds the argument only in the Thread's `_args`, which `run` deletes when the target returns,
                    # so the finalizer runs on the thread then; the hidden name must not keep it alive until it goes out of
                    # scope (only for such a class, so the C of every other program is unchanged)
                    self.post.append(_at_loc(ast.Delete(targets=[ast.Name(id=h, ctx=ast.Del())]), node))
            elts = held
        fields = "".join(f"    a{i}: {ast.unparse(a)}\n" for i, a in enumerate(anns))
        params = "".join(f", a{i}: {ast.unparse(a)}" for i, a in enumerate(anns))
        stores = "".join(f"        self.a{i} = a{i}\n" for i in range(len(anns))) or "        pass\n"
        binds = "".join(f"        p{i}: {ast.unparse(a)} = self.a{i}\n" for i, a in enumerate(anns)
                        if ast.unparse(a) not in _SCALARS)
        call = ", ".join(f"self.a{i}" if ast.unparse(a) in _SCALARS else f"p{i}" for i, a in enumerate(anns))
        text = (f"class {site.carrier}:\n{fields}    def __init__(self{params}) -> None:\n{stores}"
                f"    def run(self) -> None:\n{binds}        {target.id}({call})\n"
                f"def {site.bind}(t: {THREAD}, c: {site.carrier}) -> None:\n    pass\n"
                f"def {SPAWN}{k}(c: {site.carrier}) -> {THREAD}:\n    t = {THREAD}()\n    {site.bind}(t, c)\n    return t\n")
        new = _parse(text, line)
        new[0].tp_native = "args"                         # type: ignore[attr-defined]
        self.defs += new
        carrier = ast.Call(func=ast.Name(id=site.carrier, ctx=ast.Load()), args=elts, keywords=[])
        spawn = ast.Call(func=ast.Name(id=f"{SPAWN}{k}", ctx=ast.Load()), args=[carrier], keywords=[])
        return ast.fix_missing_locations(_at_loc(spawn, node))

    # -- the whole module

    def run(self, library: bool, target: str | None) -> int | None:
        first = self.imports()
        if first is None:
            return None
        mod = "threading" if self.mods or self.names else "queue"     # (tier T1d: `queue` is refused with it)
        if library:
            self.refuse(first, "aot/library-thread", mod,
                        f"`{mod}` is not allowed in a library build (`aot-lib`): the host owns the threads")
            return first
        if target is not None and target.startswith("wasm"):
            self.refuse(first, "aot/thread-platform", mod,
                        f"`{mod}` is not available for the target `{target}` (no thread primitive)")
            return first
        self.start_sites()
        self.slots()
        self.tree.body = _Names(self).visit(self.tree) .body                          # type: ignore[attr-defined]
        self.class_fields()
        self.tree.body = _Sites(self).visit(self.tree).body                           # type: ignore[attr-defined]
        if self.sync:
            self.internals()
        return first

    def internals(self) -> None:
        """T1e: the attributes of the five classes that are not part of the subset (CPython's internals, `notifyAll`)."""
        for n in ast.walk(self.tree):
            if isinstance(n, ast.Attribute) and n.attr in _SYNC_REFUSED and n.attr not in self.user_members:
                self.refuse(n, "aot/thread-api", f".{n.attr}", f"`.{n.attr}` is " + _SYNC_REFUSED[n.attr])
            if isinstance(n, ast.Attribute) and isinstance(n.ctx, (ast.Store, ast.Del)) and n.attr in ("parties", "n_waiting", "broken") \
                    and n.attr not in self.user_members and "Barrier" in self.sync:
                self.refuse(n, "aot/thread-api", f".{n.attr}", f"`.{n.attr}` of a Barrier is read-only (CPython: AttributeError)")
        if self.actions:
            self.action_reads()

    def action_reads(self) -> None:
        """A Barrier's action runs with the barrier's mutex held, as CPython runs it holding the condition's lock; CPython's
        `n_waiting` and `broken` take no lock, the generated methods do, so a read of either that the action can reach
        would block for ever here and answer there: refused."""
        calls: dict[str, set[str]] = {}
        methods: dict[str, list[ast.AST]] = {}
        for c in self.tree.body:
            if isinstance(c, ast.ClassDef) and not c.name.startswith("_tp_"):
                for st in c.body:
                    if isinstance(st, ast.FunctionDef):
                        methods.setdefault(st.name, []).append(st)
        todo = list(self.actions)
        seen: set[str] = set()
        while todo:
            name = todo.pop()
            if name in seen or name not in self.fns:
                continue
            seen.add(name)
            bodies: list[ast.AST] = [self.fns[name]]
            while bodies:
                body = bodies.pop()
                for n in ast.walk(body):
                    if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in self.fns:
                        todo.append(n.func.id)
                    elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in methods:
                        bodies += [m for m in methods.pop(n.func.attr)]
                    if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in ("_tp_n_waiting", "_tp_broken"):
                        self.refuse(n, "aot/thread-api", n.func.attr[4:], f"`{n.func.attr[4:]}` of a Barrier is read where the "
                                    "barrier's action can run, with the barrier's mutex held (CPython reads it without a lock; "
                                    "here it would wait for the mutex for ever)")


_INTERNAL = "an internal of `threading` (not part of the AOT subset)"
_SYNC_REFUSED = {"notifyAll": "deprecated (it warns): use `notify_all()`"} | {
    a: _INTERNAL for a in ("_lock", "_cond", "_value", "_waiters", "_is_owned", "_release_save", "_acquire_restore",
                           "_state", "_count", "_parties", "_initial_value", "_action", "_timeout", "_at_fork_reinit",
                           "_enter", "_exit", "_break", "_release")}
_TAGS = {LOCK: "lock", THREAD: "thread", EVENT: "event", RLOCK: "lock", COND: "cond"}


def _at_loc(new: ast.AST, like: ast.AST) -> ast.AST:
    for n in ast.walk(new):
        ast.copy_location(n, like)
    return new


def module_slots(tree: ast.Module) -> tuple[set[str], bool] | None:
    """The names `slots` takes at the module level of a program with threads, and whether it takes every use of them; None for
    a program without threads. `tree` is left as it is."""
    d = _Desugar(copy.deepcopy(tree))
    if d.imports() is None:
        return None
    names = {got[0] for s in d.tree.body if (got := d.slot_ann(s)) is not None}
    before = len(d.found)
    d.slots()
    return names, len(d.found) == before


def desugar(tree: ast.Module, *, library: bool = False, target: str | None = None) -> Result:
    """Rewrite `tree` in place (see the module docstring). A module that does not import `threading` is left untouched."""
    d = _Desugar(tree)
    first = d.run(library, target)
    if first is None:
        return Result([], [])
    if library or (target is not None and target.startswith("wasm")):
        return Result(d.found, [], True)
    prelude = _parse(_prelude(d), first)
    for c in prelude:                                      # the classes whose methods the emitter writes
        if isinstance(c, ast.ClassDef) and c.name in _TAGS:
            c.tp_native = _TAGS[c.name]                    # type: ignore[attr-defined]
    SPELLED.clear()
    for cls, fam in d.qfamily.items():

        def spelled(text: str) -> str:
            for c2, f2 in d.qfamily.items():                 # a queue of queues: the inner class as the checker spells it
                text = re.sub(rf"\b{c2}\b", f"{f2}[{d.qelem[c2]}]", text)
            return text
        SPELLED[queue_spelling(f"{fam}[{spelled(d.qelem[cls])}]")] = cls
    if d.queue_used:                                       # tier T1d: the exceptions and the queue classes the program names
        prelude += _parse(_Q_EXC_PRELUDE, first)
        for cls, fam in d.qfamily.items():
            got = _parse(queue_class_text(fam, cls, d.qelem[cls]), first)
            got[0].tp_native = "queue"                     # type: ignore[attr-defined]
            prelude += got
    if "Barrier" in d.sync or d.broken_used:                # tier T1e
        prelude += _parse(_BROKEN_PRELUDE, first)
    if "Barrier" in d.sync:
        got = _parse(barrier_class_text(d.actions), first)
        got[0].tp_native = "queue"                         # type: ignore[attr-defined]
        for n in ast.walk(got[0]):
            if isinstance(n, ast.ExceptHandler):           # `_release`'s `except:` (also SystemExit), as a `with`'s handler
                n.tp_with_all = True                       # type: ignore[attr-defined]
        prelude += got
    for kind, bounded in (("Semaphore", False), ("BoundedSemaphore", True)):          # tier T1e
        if kind in d.sync:
            got = _parse(sem_class_text(bounded), first)
            got[0].tp_native = "queue"                     # type: ignore[attr-defined]  (the monitor's natives)
            prelude += got
    at = len(tree.body)
    for i, s in enumerate(tree.body):
        if isinstance(s, ast.If) and isinstance(s.test, ast.Compare) and isinstance(s.test.left, ast.Name) \
                and s.test.left.id == "__name__":
            at = i
            break
    tree.body[at:at] = prelude + d.defs
    ast.fix_missing_locations(tree)
    return Result(d.found, d.sites, True)
