/* tp_aot_thread.h: `threading.Thread`, `threading.Lock` and `threading.Event` of the TypedPython AOT mode (SPEC N-17,
 * tier T, PR-T1a and T1c; docs/design/typedpython-aot.md 4.4.1 "T1a as built", "T1c as built"; agent proposal, not
 * owner-confirmed).
 *
 * Included by a generated program only when it uses `Thread` or `Lock`; every other program generates the C it
 * generated before. T1a has no shared mutable data: a thread receives its arguments (ints, floats, bools, strs,
 * Locks, fresh allocations it alone owns) and shares nothing but the counted, immutable strs and the Locks, so there
 * are no container locks here.
 *
 * Contents:
 *   - tpa_lock: a flag guarded by a mutex and a condition (CPython's Lock may be released by a thread other than the
 *     acquirer, and unlocking a mutex from another thread is undefined, so the lock itself is not a mutex);
 *   - tpa_event (T1c): a flag, a mutex and a condition (`set`, `clear`, `is_set`, `wait()`, T1d `wait(timeout)`);
 *   - the timed waits of T1d (a deadline on the monotonic clock; `join(timeout)`, `acquire(blocking, timeout)`) and
 *     tpa_qmon, the monitor of the `queue` classes (one mutex, three conditions);
 *   - tpa_thread: the control block of one Thread (counted: the handle object, the running thread and the registry
 *     each hold a reference), start, join, the registry of the threads the exit waits for, and the 8 MiB stack;
 *   - the exception report of a thread (`Exception in thread <name>:` and the `Class: message` line, written together
 *     under the standard-error lock) and the silent end of a SystemExit;
 *   - the output lock `tpa_out_lock` (one print is never torn);
 *   - the name counter (`Thread-N (f)`, counted at construction of an unnamed Thread, as `Thread.__init__` does).
 */
#ifndef TP_AOT_THREAD_H
#define TP_AOT_THREAD_H

#if defined(__EMSCRIPTEN__) || (defined(__wasm__) && !defined(__wasm_atomics__))
#error "aot/thread-platform: this target has no thread primitive; a program with threading.Thread cannot be built for it"
#endif

/* One flag, one place: does a thread's uncaught exception print the line `Exception in thread <name>:` before the
 * final `Class: message` line (open decision 1 of the T1 design: recommended, kept)? Build with
 * -DTPA_THREAD_EXC_HEADER=0 (or change the default here) to write the final line only. */
#ifndef TPA_THREAD_EXC_HEADER
#define TPA_THREAD_EXC_HEADER 1
#endif

#if defined(_WIN32)
#include <process.h>
#define tpa_thread_yield() ((void)SwitchToThread())
#else
#include <pthread.h>
#include <sched.h>
#define tpa_thread_yield() ((void)sched_yield())
#endif

#define TPA_THREAD_STACK (8u * 1024u * 1024u)

/* ---- mutex and condition ------------------------------------------------------------------------------------------ */
#if defined(_WIN32)
typedef SRWLOCK tpa_mtx_t;
typedef CONDITION_VARIABLE tpa_cnd_t;
static inline void tpa_mtx_init(tpa_mtx_t *m) { InitializeSRWLock(m); }
static inline void tpa_mtx_destroy(tpa_mtx_t *m) { (void)m; }
static inline void tpa_mtx_lock(tpa_mtx_t *m) { AcquireSRWLockExclusive(m); }
static inline void tpa_mtx_unlock(tpa_mtx_t *m) { ReleaseSRWLockExclusive(m); }
static inline void tpa_cnd_init(tpa_cnd_t *c) { InitializeConditionVariable(c); }
static inline void tpa_cnd_destroy(tpa_cnd_t *c) { (void)c; }
static inline void tpa_cnd_wait(tpa_cnd_t *c, tpa_mtx_t *m) { SleepConditionVariableSRW(c, m, INFINITE, 0); }
static inline void tpa_cnd_broadcast(tpa_cnd_t *c) { WakeAllConditionVariable(c); }
static inline void tpa_cnd_signal(tpa_cnd_t *c) { WakeConditionVariable(c); }
#define TPA_STATIC_MTX_INIT SRWLOCK_INIT
#else
typedef pthread_mutex_t tpa_mtx_t;
typedef pthread_cond_t tpa_cnd_t;
static inline void tpa_mtx_init(tpa_mtx_t *m) { pthread_mutex_init(m, NULL); }
static inline void tpa_mtx_destroy(tpa_mtx_t *m) { pthread_mutex_destroy(m); }
static inline void tpa_mtx_lock(tpa_mtx_t *m) { pthread_mutex_lock(m); }
static inline void tpa_mtx_unlock(tpa_mtx_t *m) { pthread_mutex_unlock(m); }
#if defined(__APPLE__)
static inline void tpa_cnd_init(tpa_cnd_t *c) { pthread_cond_init(c, NULL); }
#else
/* tier T1d: a timed wait measures its deadline on the monotonic clock (a change of the wall clock moves no timeout) */
static inline void tpa_cnd_init(tpa_cnd_t *c)
{
    pthread_condattr_t a;
    pthread_condattr_init(&a);
    pthread_condattr_setclock(&a, CLOCK_MONOTONIC);
    pthread_cond_init(c, &a);
    pthread_condattr_destroy(&a);
}
#endif
static inline void tpa_cnd_destroy(tpa_cnd_t *c) { pthread_cond_destroy(c); }
static inline void tpa_cnd_wait(tpa_cnd_t *c, tpa_mtx_t *m) { pthread_cond_wait(c, m); }
static inline void tpa_cnd_broadcast(tpa_cnd_t *c) { pthread_cond_broadcast(c); }
static inline void tpa_cnd_signal(tpa_cnd_t *c) { pthread_cond_signal(c); }
#define TPA_STATIC_MTX_INIT PTHREAD_MUTEX_INITIALIZER
#endif

/* ---- timed waits (tier T1d) -----------------------------------------------------------------------------------------
 * A deadline is a time of the monotonic clock in nanoseconds (`tpa_mono_ns`). `tpa_cnd_wait_until` waits on the condition
 * until it is signalled, a spurious wake, or the deadline; it returns 1 when the deadline has passed, else 0, and every
 * caller re-checks its predicate in a loop, as CPython's `Condition.wait_for` does.
 *   Linux and the other POSIX systems: `pthread_cond_timedwait` on a condition whose clock is CLOCK_MONOTONIC;
 *   macOS: `pthread_cond_timedwait_relative_np` with the time left (its conditions have no clock attribute);
 *   Windows: `SleepConditionVariableSRW` with the milliseconds left, recomputed after every wake. */
static inline int64_t tpa_mono_ns(void)
{
#if defined(_WIN32)
    LARGE_INTEGER f, c;
    QueryPerformanceFrequency(&f);
    QueryPerformanceCounter(&c);
    return (int64_t)(c.QuadPart / f.QuadPart) * 1000000000 + (int64_t)((c.QuadPart % f.QuadPart) * 1000000000 / f.QuadPart);
#elif defined(__APPLE__)
    return (int64_t)clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
#else
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (int64_t)ts.tv_sec * 1000000000 + (int64_t)ts.tv_nsec;
#endif
}

/* `time.monotonic()` of the queue's deadlines (CPython's `queue` imports `monotonic as time`), in seconds */
static inline double tpa_mono_s(void)
{
    return (double)tpa_mono_ns() * 1e-9;
}

static TPA_UNUSED int tpa_cnd_wait_until(tpa_cnd_t *c, tpa_mtx_t *m, int64_t deadline)
{
    int64_t left = deadline - tpa_mono_ns();
    if (left <= 0) {
        return 1;
    }
#if defined(_WIN32)
    {
        int64_t ms = (left + 999999) / 1000000;               /* rounded up: never wake before the deadline for good */
        if (ms >= (int64_t)INFINITE) {
            ms = (int64_t)INFINITE - 1;
        }
        SleepConditionVariableSRW(c, m, (DWORD)ms, 0);
    }
#elif defined(__APPLE__)
    {
        struct timespec rel;
        rel.tv_sec = (time_t)(left / 1000000000);
        rel.tv_nsec = (long)(left % 1000000000);
        pthread_cond_timedwait_relative_np(c, m, &rel);
    }
#else
    {
        struct timespec abs_t;
        abs_t.tv_sec = (time_t)(deadline / 1000000000);
        abs_t.tv_nsec = (long)(deadline % 1000000000);
        pthread_cond_timedwait(c, m, &abs_t);
    }
#endif
    return tpa_mono_ns() >= deadline ? 1 : 0;
}

/* The deadline `left` nanoseconds from now, saturated (a wait of 292 years is a wait for ever, as near as matters). */
static inline int64_t tpa_deadline_after(int64_t left)
{
    int64_t now = tpa_mono_ns();
    return left > INT64_MAX - now ? INT64_MAX : now + left;
}

/* CPython's conversion of a timeout in seconds to its 64-bit nanosecond clock (`_PyTime_FromSecondsObject` of a float):
 * 0 converted, 1 NaN (`ValueError: Invalid value NaN (not a number)`), 2 out of range (`OverflowError: timestamp out of
 * range for C PyTime_t`). `away`: rounded away from zero (`_PyTime_ROUND_TIMEOUT`, what `Lock.acquire`, `Condition.wait`
 * and `Thread.join` use), else towards +inf (`_PyTime_ROUND_CEILING`, `SimpleQueue.get`). */
static TPA_UNUSED int tpa_timeout_ns(double s, int away, int64_t *out)
{
    volatile double d;
    if (isnan(s)) {
        return 1;
    }
    d = s;
    d *= 1e9;
    d = (away && d < 0) ? floor(d) : ceil(d);
    if (!((double)INT64_MIN <= d && d < -(double)INT64_MIN)) {
        return 2;
    }
    *out = (int64_t)d;
    return 0;
}

/* The largest timeout of a lock wait (`PY_TIMEOUT_MAX`, in microseconds): `OverflowError: timeout value is too large` past
 * it. On Windows a wait is a 32-bit count of milliseconds. */
#if defined(_WIN32)
#define TPA_TIMEOUT_MAX_US ((int64_t)0xFFFFFFFE * 1000)
#else
#define TPA_TIMEOUT_MAX_US (INT64_MAX / 1000)
#endif

/* The checks of a timed lock wait (`lock_acquire_parse_args` after the conversion): 0, or 3 when the timeout is too large. */
static inline int tpa_timeout_max_ok(int64_t ns)
{
    int64_t us = ns / 1000 + (ns % 1000 != 0 ? 1 : 0);        /* `_PyTime_AsMicroseconds(t, _PyTime_ROUND_TIMEOUT)` */
    return us > TPA_TIMEOUT_MAX_US ? 3 : 0;
}

/* Raises the error of a failed conversion or check (1, 2 or 3 above); returns -1. */
static TPA_UNUSED int tpa_timeout_raise(int why)
{
    if (why == 1) {
        return tpa_raise(TPA_ValueError, "Invalid value NaN (not a number)");
    }
    if (why == 2) {
        return tpa_raise(TPA_OverflowError, "timestamp out of range for C PyTime_t");
    }
    return tpa_raise(TPA_OverflowError, "timeout value is too large");
}

/* ---- the output locks --------------------------------------------------------------------------------------------- */
/* A C stream lock is recursive, so the single `fwrite`s of the runtime (each takes the lock itself) run inside it. */
#if defined(_WIN32)
#define tpa_stream_lock(f) _lock_file(f)
#define tpa_stream_unlock(f) _unlock_file(f)
#else
#define tpa_stream_lock(f) flockfile(f)
#define tpa_stream_unlock(f) funlockfile(f)
#endif
#define tpa_out_lock() tpa_stream_lock(stdout)
#define tpa_out_unlock() tpa_stream_unlock(stdout)

/* ---- Lock and RLock ----------------------------------------------------------------------------------------------- */
/* tier T1e: the identity of the running thread (the address of a thread-local byte), the owner of an RLock */
static TPA_THREAD_LOCAL char tpa_tid_mark;
static inline uintptr_t tpa_tid(void) { return (uintptr_t)&tpa_tid_mark; }

/* One block for `Lock` and `RLock` (`rec`): counted, so a `Condition` keeps the block of its lock alive (T1e). An RLock is
 * held by `owner` with `count` levels; the same thread acquires again without waiting, any other waits. */
typedef struct tpa_lock {
    tpa_rc_t rc;
    tpa_mtx_t m;
    tpa_cnd_t c;
    int held;
    int rec;
    uintptr_t owner;
    int64_t count;
} tpa_lock;

static TPA_UNUSED tpa_lock *tpa_lock_new(int rec)
{
    tpa_lock *l = (tpa_lock *)calloc(1, sizeof *l);
    if (l != NULL) {
        l->rc = 1;
        l->rec = rec;
        tpa_mtx_init(&l->m);
        tpa_cnd_init(&l->c);
    }
    return l;
}

static TPA_UNUSED void tpa_lock_ref(tpa_lock *l)
{
    TPA_RC_INC(l);
}

/* gives one reference up (the compiled object's, or a Condition's) */
static TPA_UNUSED void tpa_lock_free(void *p)
{
    tpa_lock *l = (tpa_lock *)p;
    if (l != NULL && TPA_RC_DEC_IS_ZERO(l)) {
        tpa_cnd_destroy(&l->c);
        tpa_mtx_destroy(&l->m);
        free(l);
    }
}

/* with the mutex held: takes the flag (an RLock: for the calling thread, one level) */
static inline void tpa_lock__take(tpa_lock *l)
{
    l->held = 1;
    if (l->rec) {
        l->owner = tpa_tid();
        l->count = 1;
    }
}

/* with the mutex held: an RLock the caller holds is acquired again (one more level) */
static inline int tpa_lock__reenter(tpa_lock *l)
{
    if (l->rec && l->held && l->owner == tpa_tid()) {
        l->count++;
        return 1;
    }
    return 0;
}

/* blocking: waits until the flag is free and takes it, 1; non-blocking: 1 when it took it, 0 when it was held. */
static TPA_UNUSED int tpa_lock_acquire(tpa_lock *l, int blocking)
{
    int got = 1;
    tpa_mtx_lock(&l->m);
    if (tpa_lock__reenter(l)) {
        tpa_mtx_unlock(&l->m);
        return 1;
    }
    if (blocking) {
        while (l->held) {
            tpa_cnd_wait(&l->c, &l->m);
        }
    }
    else if (l->held) {
        got = 0;
    }
    if (got) {
        tpa_lock__take(l);
    }
    tpa_mtx_unlock(&l->m);
    return got;
}

/* tier T1d: `acquire(blocking, timeout)` after CPython's checks (the emitter's `_tp_acquire_t`): `ns` < 0 waits for ever,
 * 0 tries once, else waits at most `ns` nanoseconds. 1 when it took the flag, else 0. */
static TPA_UNUSED int tpa_lock_acquire_ns(tpa_lock *l, int64_t ns)
{
    int got;
    int64_t deadline;
    if (ns < 0) {
        return tpa_lock_acquire(l, 1);
    }
    if (ns == 0) {
        return tpa_lock_acquire(l, 0);
    }
    deadline = tpa_deadline_after(ns);
    tpa_mtx_lock(&l->m);
    if (tpa_lock__reenter(l)) {
        tpa_mtx_unlock(&l->m);
        return 1;
    }
    while (l->held) {
        if (tpa_cnd_wait_until(&l->c, &l->m, deadline) && l->held) {
            break;
        }
    }
    got = !l->held;
    if (got) {
        tpa_lock__take(l);
    }
    tpa_mtx_unlock(&l->m);
    return got;
}

/* `Lock.acquire(blocking, timeout)` (`lock_acquire_parse_args`): the timeout is converted first, then a timeout with a
 * non-blocking call and a negative timeout other than -1 (the default, "no timeout") are ValueErrors, then a timeout
 * past PY_TIMEOUT_MAX is an OverflowError. 0 and the result in `*got`, or -1 with the error raised. (An RLock's are the
 * same.) */
static TPA_UNUSED int tpa_lock_acquire_timed(tpa_lock *l, int blocking, double timeout, int *got)
{
    int64_t ns = 0;
    int why = tpa_timeout_ns(timeout, 1, &ns);
    const int64_t unset = -1000000000;
    if (why != 0) {
        return tpa_timeout_raise(why);
    }
    if (!blocking && ns != unset) {
        return tpa_raise(TPA_ValueError, "can't specify a timeout for a non-blocking call");
    }
    if (ns < 0 && ns != unset) {
        return tpa_raise(TPA_ValueError, "timeout value must be a non-negative number");
    }
    if (!blocking) {
        ns = 0;
    }
    else if (ns != unset && tpa_timeout_max_ok(ns) != 0) {
        return tpa_timeout_raise(3);
    }
    *got = tpa_lock_acquire_ns(l, ns == unset ? -1 : ns);
    return 0;
}

/* 0 released (an RLock: one level; the flag is free when the last goes), -1 it was not locked (`RuntimeError: release
 * unlocked lock`; an RLock not held by the caller: `cannot release un-acquired lock`). */
static TPA_UNUSED int tpa_lock_release(tpa_lock *l)
{
    int ok = 1;
    tpa_mtx_lock(&l->m);
    if (l->rec) {
        if (!l->held || l->owner != tpa_tid()) {
            ok = 0;
        }
        else if (--l->count == 0) {
            l->held = 0;
            l->owner = 0;
            tpa_cnd_broadcast(&l->c);
        }
    }
    else if (l->held) {
        l->held = 0;
        tpa_cnd_broadcast(&l->c);
    }
    else {
        ok = 0;
    }
    tpa_mtx_unlock(&l->m);
    return ok ? 0 : -1;
}

/* `release()` of the compiled class: 0, or -1 with CPython's RuntimeError raised */
static TPA_UNUSED int tpa_lock_release_raise(tpa_lock *l)
{
    if (tpa_lock_release(l) != 0) {
        return tpa_raise(TPA_RuntimeError, l->rec ? "cannot release un-acquired lock" : "release unlocked lock");
    }
    return 0;
}

static TPA_UNUSED int tpa_lock_locked(tpa_lock *l)
{
    int v;
    tpa_mtx_lock(&l->m);
    v = l->held;
    tpa_mtx_unlock(&l->m);
    return v;
}

/* Condition's view of its lock (`_is_owned`, `_release_save`, `_acquire_restore`): an RLock is owned by the thread that
 * holds it, a Lock by whoever does. `release_save` frees the lock completely and returns its depth; `acquire_restore`
 * waits for it and sets the depth back. */
static TPA_UNUSED int tpa_lock_is_owned(tpa_lock *l)
{
    int v;
    tpa_mtx_lock(&l->m);
    v = l->held && (!l->rec || l->owner == tpa_tid());
    tpa_mtx_unlock(&l->m);
    return v;
}

static TPA_UNUSED int tpa_lock_release_save(tpa_lock *l, int64_t *saved)
{
    int ok = 1;
    tpa_mtx_lock(&l->m);
    if (l->held && (!l->rec || l->owner == tpa_tid())) {
        *saved = l->rec ? l->count : 1;
        l->held = 0;
        l->owner = 0;
        l->count = 0;
        tpa_cnd_broadcast(&l->c);
    }
    else {
        ok = 0;
    }
    tpa_mtx_unlock(&l->m);
    return ok ? 0 : -1;
}

static TPA_UNUSED void tpa_lock_acquire_restore(tpa_lock *l, int64_t saved)
{
    tpa_mtx_lock(&l->m);
    while (l->held) {
        tpa_cnd_wait(&l->c, &l->m);
    }
    tpa_lock__take(l);
    if (l->rec) {
        l->count = saved;
    }
    tpa_mtx_unlock(&l->m);
}

/* ---- Event (tier T1c) ---------------------------------------------------------------------------------------------
 * `threading.Event`: a flag, a mutex and a condition, as CPython's (a Condition around a bool). `set` raises the flag and
 * wakes every waiter, `clear` lowers it, `is_set` reads it, `wait()` (no timeout: `wait(timeout)` is refused by the front
 * end) blocks until the flag is up and returns True, as CPython's `wait` with no timeout does. A waiter holds no container
 * lock (design L1: a container lock is never held across program code, and `wait` is called only by program code). */
typedef struct tpa_event {
    tpa_mtx_t m;
    tpa_cnd_t c;
    int flag;
    uint64_t gen;                   /* tier T1d: the number of `set` calls, so a waiter knows it was notified */
} tpa_event;

static TPA_UNUSED tpa_event *tpa_event_new(void)
{
    tpa_event *e = (tpa_event *)calloc(1, sizeof *e);
    if (e != NULL) {
        tpa_mtx_init(&e->m);
        tpa_cnd_init(&e->c);
    }
    return e;
}

static TPA_UNUSED void tpa_event_free(void *p)
{
    tpa_event *e = (tpa_event *)p;
    if (e != NULL) {
        tpa_cnd_destroy(&e->c);
        tpa_mtx_destroy(&e->m);
        free(e);
    }
}

static TPA_UNUSED void tpa_event_set(tpa_event *e)
{
    tpa_mtx_lock(&e->m);
    e->flag = 1;
    e->gen++;
    tpa_cnd_broadcast(&e->c);
    tpa_mtx_unlock(&e->m);
}

static TPA_UNUSED void tpa_event_clear(tpa_event *e)
{
    tpa_mtx_lock(&e->m);
    e->flag = 0;
    tpa_mtx_unlock(&e->m);
}

static TPA_UNUSED int tpa_event_is_set(tpa_event *e)
{
    int v;
    tpa_mtx_lock(&e->m);
    v = e->flag;
    tpa_mtx_unlock(&e->m);
    return v;
}

/* `wait()`: True at once when the flag is up, else after the next `set`, even when a `clear` ran before this waiter woke
 * (CPython's `Event.wait` returns what `Condition.wait` returns: whether it was notified, not the flag at wake-up). */
static TPA_UNUSED int tpa_event_wait(tpa_event *e)
{
    uint64_t g;
    tpa_mtx_lock(&e->m);
    if (!e->flag) {
        g = e->gen;
        while (e->gen == g) {
            tpa_cnd_wait(&e->c, &e->m);
        }
    }
    tpa_mtx_unlock(&e->m);
    return 1;
}

/* tier T1d: `wait(timeout)`. The flag up: True. Else `Condition.wait(timeout)` of CPython 3.15.2: a timeout <= 0 does not
 * wait and gives False; any other (a NaN included, `ValueError: Invalid value NaN (not a number)` since 3.15.2, where the
 * waiter's `acquire` rejects it) is converted as `Lock.acquire` converts it (errors as there) and the result is whether a
 * `set` came before the deadline. 0 and the result in `*out`, or -1 with the error raised. */
static TPA_UNUSED int tpa_event_wait_timed(tpa_event *e, double timeout, int *out)
{
    uint64_t g;
    int64_t ns = 0, deadline;
    int why;
    tpa_mtx_lock(&e->m);
    if (e->flag) {
        tpa_mtx_unlock(&e->m);
        *out = 1;
        return 0;
    }
    if (timeout <= 0) {
        tpa_mtx_unlock(&e->m);
        *out = 0;
        return 0;
    }
    why = tpa_timeout_ns(timeout, 1, &ns);
    if (why == 0) {
        why = tpa_timeout_max_ok(ns);
    }
    if (why != 0) {
        tpa_mtx_unlock(&e->m);
        return tpa_timeout_raise(why);
    }
    deadline = tpa_deadline_after(ns);
    g = e->gen;
    while (e->gen == g) {
        if (tpa_cnd_wait_until(&e->c, &e->m, deadline) && e->gen == g) {
            break;
        }
    }
    *out = e->gen != g;
    tpa_mtx_unlock(&e->m);
    return 0;
}

/* ---- the queue monitor (tier T1d) ---------------------------------------------------------------------------------
 * `queue.Queue` and its kin (`LifoQueue`, `PriorityQueue`, `SimpleQueue`) are compiled classes written in Python in the
 * desugar's prelude (aotthreads.py); their state is guarded by this monitor, as CPython's `Queue` guards its deque with one
 * mutex and three conditions over it: 0 `not_empty`, 1 `not_full`, 2 `all_tasks_done`. The prelude's methods enter the
 * monitor, wait on a condition (which leaves it while waiting) and leave it before they return or raise; a waiter holds no
 * container lock (L1: a container lock is a leaf, never held across program code, and these functions are called only by
 * program code), and the elements a `get` or a `shutdown` drops are released after the monitor is left (L2). */
typedef struct tpa_qmon {
    tpa_mtx_t m;
    tpa_cnd_t c[3];
} tpa_qmon;

static TPA_UNUSED tpa_qmon *tpa_qmon_new(void)
{
    tpa_qmon *q = (tpa_qmon *)calloc(1, sizeof *q);
    if (q != NULL) {
        tpa_mtx_init(&q->m);
        tpa_cnd_init(&q->c[0]);
        tpa_cnd_init(&q->c[1]);
        tpa_cnd_init(&q->c[2]);
    }
    return q;
}

static TPA_UNUSED void tpa_qmon_free(void *p)
{
    tpa_qmon *q = (tpa_qmon *)p;
    if (q != NULL) {
        tpa_cnd_destroy(&q->c[0]);
        tpa_cnd_destroy(&q->c[1]);
        tpa_cnd_destroy(&q->c[2]);
        tpa_mtx_destroy(&q->m);
        free(q);
    }
}

static TPA_UNUSED void tpa_qmon_enter(tpa_qmon *q) { tpa_mtx_lock(&q->m); }
static TPA_UNUSED void tpa_qmon_leave(tpa_qmon *q) { tpa_mtx_unlock(&q->m); }
static TPA_UNUSED void tpa_qmon_wait(tpa_qmon *q, int64_t k) { tpa_cnd_wait(&q->c[k], &q->m); }
static TPA_UNUSED void tpa_qmon_notify(tpa_qmon *q, int64_t k) { tpa_cnd_signal(&q->c[k]); }
static TPA_UNUSED void tpa_qmon_notify_all(tpa_qmon *q, int64_t k) { tpa_cnd_broadcast(&q->c[k]); }
/* tier T1e: `Condition.notify(n)`: n signals, or all of them for a large n (a woken waiter re-checks its predicate, so an
 * extra wake is harmless) */
static TPA_UNUSED void tpa_qmon_notify_n(tpa_qmon *q, int64_t k, int64_t n)
{
    if (n > 64) {
        tpa_cnd_broadcast(&q->c[k]);
        return;
    }
    while (n-- > 0) {
        tpa_cnd_signal(&q->c[k]);
    }
}

/* `Condition.wait(s)` inside the monitor (CPython 3.15.2): a time <= 0 does not block (CPython's waiter lock is tried
 * once), so the monitor is only left and entered again; a positive time is converted as a lock wait converts
 * it (`check`: with the PY_TIMEOUT_MAX check of `Lock.acquire`, which a `Condition` makes and `SimpleQueue` does not) and
 * waited for once, up to that long. The caller re-checks its predicate. 0, or -1 with the error raised (the monitor is
 * still held, as CPython's `Condition.wait` holds its lock again when it raises). */
static TPA_UNUSED int tpa_qmon_wait_s(tpa_qmon *q, int64_t k, double s, int check)
{
    int64_t ns = 0;
    int why;
    if (s <= 0) {                    /* a NaN goes on to the conversion: ValueError, as 3.15.2's waiter `acquire` */
        tpa_mtx_unlock(&q->m);
        tpa_thread_yield();
        tpa_mtx_lock(&q->m);
        return 0;
    }
    why = tpa_timeout_ns(s, 1, &ns);
    if (why == 0 && check) {
        why = tpa_timeout_max_ok(ns);
    }
    if (why != 0) {
        return tpa_timeout_raise(why);
    }
    tpa_cnd_wait_until(&q->c[k], &q->m, tpa_deadline_after(ns));
    return 0;
}

/* `SimpleQueue.get(True, timeout)`'s conversion (`_PyTime_ROUND_CEILING`): NaN and out of range as everywhere, then a
 * negative time is `ValueError: 'timeout' must be a non-negative number`. 0 and `*nonzero` (0 when it converted to 0 ns,
 * which does not wait), or -1 with the error raised. */
static TPA_UNUSED int tpa_sq_timeout(double s, int *nonzero)
{
    int64_t ns = 0;
    int why = tpa_timeout_ns(s, 0, &ns);
    if (why != 0) {
        return tpa_timeout_raise(why);
    }
    if (ns < 0) {
        return tpa_raise(TPA_ValueError, "'timeout' must be a non-negative number");
    }
    *nonzero = ns != 0;
    return 0;
}

/* ---- Condition (tier T1e) -----------------------------------------------------------------------------------------
 * `threading.Condition` over a `Lock` or an `RLock` (a `tpa_lock`, counted here so the condition keeps the block of its lock
 * alive). The waiters are a FIFO list of records, each on its waiter's stack with its own condition variable, guarded by the
 * condition's mutex: `notify(n)` marks and signals the first n, a timed-out waiter takes itself off the list. `wait` follows
 * threading.py: the lock must be owned (`_is_owned`), the record is appended before the lock is released completely
 * (`_release_save`, an RLock at any depth), and the lock comes back with its depth (`_acquire_restore`) also when the wait
 * raises. A waiter holds no container lock (L1: `wait` is called only by program code). */
typedef struct tpa_cwait {
    struct tpa_cwait *next;
    tpa_cnd_t c;
    int notified;
} tpa_cwait;

typedef struct tpa_cond {
    tpa_mtx_t m;
    tpa_lock *lk;
    tpa_cwait *head;
    tpa_cwait *tail;
} tpa_cond;

/* takes one reference of `lk` (a new RLock when it is NULL: `Condition()`) */
static TPA_UNUSED tpa_cond *tpa_cond_new(tpa_lock *lk)
{
    tpa_cond *cv = (tpa_cond *)calloc(1, sizeof *cv);
    if (cv == NULL) {
        return NULL;
    }
    if (lk == NULL) {
        lk = tpa_lock_new(1);
        if (lk == NULL) {
            free(cv);
            return NULL;
        }
    }
    else {
        tpa_lock_ref(lk);
    }
    cv->lk = lk;
    tpa_mtx_init(&cv->m);
    return cv;
}

static TPA_UNUSED void tpa_cond_free(void *p)
{
    tpa_cond *cv = (tpa_cond *)p;
    if (cv != NULL) {
        tpa_lock_free(cv->lk);
        tpa_mtx_destroy(&cv->m);
        free(cv);
    }
}

/* with `cv->m` held: takes `w` off the list (a no-op when a notify took it) */
static void tpa_cond__unlink(tpa_cond *cv, tpa_cwait *w)
{
    tpa_cwait **pp = &cv->head, *prev = NULL;
    while (*pp != NULL) {
        if (*pp == w) {
            *pp = w->next;
            if (cv->tail == w) {
                cv->tail = prev;
            }
            return;
        }
        prev = *pp;
        pp = &(*pp)->next;
    }
}

/* `Condition.wait(timeout)`: `has` false is no timeout. 0 and whether it was notified in `*out`, or -1 with the error raised. */
static TPA_UNUSED int tpa_cond_wait(tpa_cond *cv, int has, double timeout, int *out)
{
    tpa_cwait w;
    int64_t saved = 0, ns = 0;
    int why = 0;
    if (!tpa_lock_is_owned(cv->lk)) {
        return tpa_raise(TPA_RuntimeError, "cannot wait on un-acquired lock");
    }
    w.next = NULL;
    w.notified = 0;
    tpa_cnd_init(&w.c);
    tpa_mtx_lock(&cv->m);
    if (cv->tail != NULL) {
        cv->tail->next = &w;
    }
    else {
        cv->head = &w;
    }
    cv->tail = &w;
    tpa_mtx_unlock(&cv->m);
    if (tpa_lock_release_save(cv->lk, &saved) != 0) {
        tpa_mtx_lock(&cv->m);
        tpa_cond__unlink(cv, &w);
        tpa_mtx_unlock(&cv->m);
        tpa_cnd_destroy(&w.c);
        return tpa_raise(TPA_RuntimeError, "release unlocked lock");
    }
    tpa_mtx_lock(&cv->m);
    if (!has) {
        while (!w.notified) {
            tpa_cnd_wait(&w.c, &cv->m);
        }
    }
    else if (timeout > 0 || timeout != timeout) {       /* a NaN is not <= 0: the waiter's acquire rejects it (3.15.2) */
        why = tpa_timeout_ns(timeout, 1, &ns);
        if (why == 0) {
            why = tpa_timeout_max_ok(ns);
        }
        if (why == 0) {
            int64_t deadline = tpa_deadline_after(ns);
            while (!w.notified) {
                if (tpa_cnd_wait_until(&w.c, &cv->m, deadline) && !w.notified) {
                    break;
                }
            }
        }
    }
    *out = w.notified;
    if (!w.notified) {
        tpa_cond__unlink(cv, &w);
    }
    tpa_mtx_unlock(&cv->m);
    tpa_cnd_destroy(&w.c);
    tpa_lock_acquire_restore(cv->lk, saved);
    return why != 0 ? tpa_timeout_raise(why) : 0;
}

/* `notify(n)` (`notify_all`: n = INT64_MAX): 0, or -1 with `RuntimeError: cannot notify on un-acquired lock` */
static TPA_UNUSED int tpa_cond_notify(tpa_cond *cv, int64_t n)
{
    if (!tpa_lock_is_owned(cv->lk)) {
        return tpa_raise(TPA_RuntimeError, "cannot notify on un-acquired lock");
    }
    tpa_mtx_lock(&cv->m);
    while (cv->head != NULL && n > 0) {
        tpa_cwait *w = cv->head;
        cv->head = w->next;
        if (cv->head == NULL) {
            cv->tail = NULL;
        }
        w->notified = 1;
        tpa_cnd_signal(&w->c);
        n--;
    }
    tpa_mtx_unlock(&cv->m);
    return 0;
}

/* ---- Thread ------------------------------------------------------------------------------------------------------- */
typedef struct tpa_thread {
    tpa_rc_t rc;                    /* the handle object, the running thread and the registry each hold one */
    tpa_mtx_t m;
    tpa_cnd_t c;
    int started;
    int done;
    int daemon;
    char *name;                     /* UTF-8, `Thread-N (f)` or the explicit name */
    void *carrier;                  /* the argument object of the site; given up when the target returns */
    int (*run)(void *);             /* the site's trampoline: calls the target, 0 or -1 with the record set */
    void (*cdrop)(void *);
    struct tpa_thread *next;        /* the registry */
#if defined(_WIN32)
    HANDLE th;
#else
    pthread_t th;
#endif
} tpa_thread;

static TPA_THREAD_LOCAL tpa_thread *tpa_thread__self;           /* the control block of the running thread (NULL: main) */
static int64_t tpa_thread__counter;                             /* `Thread-N`: unnamed Threads constructed so far */
static tpa_mtx_t tpa_thread__reg_lock = TPA_STATIC_MTX_INIT;
static tpa_thread *tpa_thread__reg;                             /* started non-daemon threads not yet joined */
static int tpa_thread__daemon_started;

static TPA_UNUSED int64_t tpa_thread__next_number(void)
{
    int64_t n;
    tpa_mtx_lock(&tpa_thread__reg_lock);
    n = ++tpa_thread__counter;
    tpa_mtx_unlock(&tpa_thread__reg_lock);
    return n;
}

static TPA_UNUSED void tpa_thread_unref(void *p)
{
    tpa_thread *t = (tpa_thread *)p;
    if (t == NULL || !TPA_RC_DEC_IS_ZERO(t)) {
        return;
    }
    if (t->carrier != NULL) {                    /* never started (or never ran): its arguments are still here */
        void *c = t->carrier;
        t->carrier = NULL;
        t->cdrop(c);
    }
    tpa_cnd_destroy(&t->c);
    tpa_mtx_destroy(&t->m);
    free(t->name);
    free(t);
}

/* Constructs the control block (`Thread.__init__`): the name is `name` or, for an unnamed Thread, `Thread-N (target)` with
 * N the next number. The carrier is retained by the caller before this call and is the control block's. */
static TPA_UNUSED tpa_thread *tpa_thread_new(const char *name, const char *target, int daemon, void *carrier,
                                             int (*run)(void *), void (*cdrop)(void *))
{
    tpa_thread *t = (tpa_thread *)calloc(1, sizeof *t);
    char buf[512];
    if (t == NULL) {
        return NULL;
    }
    if (name != NULL) {
        snprintf(buf, sizeof buf, "%s", name);
    }
    else {
        snprintf(buf, sizeof buf, "Thread-%lld (%s)", (long long)tpa_thread__next_number(), target);
    }
    t->name = (char *)malloc(strlen(buf) + 1);
    if (t->name == NULL) {
        free(t);
        return NULL;
    }
    memcpy(t->name, buf, strlen(buf) + 1);
    t->rc = 1;
    tpa_mtx_init(&t->m);
    tpa_cnd_init(&t->c);
    t->daemon = daemon;
    t->carrier = carrier;
    t->run = run;
    t->cdrop = cdrop;
    return t;
}

/* The report of a thread whose target ended with an exception (or SystemExit). SystemExit ends the thread silently. */
static TPA_UNUSED void tpa_thread__report(tpa_thread *t)
{
    if (tpa_exc.kind != TPA_SystemExit) {
        tpa_stream_lock(stderr);
#if TPA_THREAD_EXC_HEADER
        fprintf(stderr, "Exception in thread %s:\n", t->name);
#else
        (void)t;
#endif
        if (tpa_exc.text != NULL) {
            tpa_exc_text_write(tpa_exc.text);        /* `Class: text` or `Class` when the text is empty, then a newline */
        }
        else if (tpa_exc.msg[0] != '\0') {
            fprintf(stderr, "%s: %s\n", tpa_exc_name(tpa_exc.kind), tpa_exc.msg);
        }
        else {
            fprintf(stderr, "%s\n", tpa_exc_name(tpa_exc.kind));
        }
        fflush(stderr);
        tpa_stream_unlock(stderr);
    }
    tpa_exc_clear();
}

/* set by the generated program when it links the cycle collector: collects the cycles this thread made */
static void (*tpa_thread_exit_hook)(void);

#if defined(_WIN32)
static unsigned __stdcall tpa_thread__main(void *p)
#else
static void *tpa_thread__main(void *p)
#endif
{
    tpa_thread *t = (tpa_thread *)p;
    void *c;
    tpa_thread__self = t;
    if (t->run(t->carrier) != 0) {
        tpa_thread__report(t);
    }
    c = t->carrier;                              /* CPython deletes `_args` when the target returns */
    t->carrier = NULL;
    t->cdrop(c);
    if (tpa_thread_exit_hook != NULL) {
        tpa_thread_exit_hook();
    }
    tpa_mtx_lock(&t->m);
    t->done = 1;
    tpa_cnd_broadcast(&t->c);
    tpa_mtx_unlock(&t->m);
    tpa_thread_unref(t);                         /* the running thread's reference */
#if defined(_WIN32)
    return 0;
#else
    return NULL;
#endif
}

/* Waits for the started, non-daemon threads that have ended and gives their resources back (a program that starts
 * many short threads does not keep their stacks until exit). Called before each start. */
static TPA_UNUSED void tpa_thread__reap(void)
{
    tpa_thread *keep = NULL, *dead = NULL, *t;
    tpa_mtx_lock(&tpa_thread__reg_lock);
    t = tpa_thread__reg;
    while (t != NULL) {
        tpa_thread *next = t->next;
        int done;
        tpa_mtx_lock(&t->m);
        done = t->done;
        tpa_mtx_unlock(&t->m);
        if (done) {
            t->next = dead;
            dead = t;
        }
        else {
            t->next = keep;
            keep = t;
        }
        t = next;
    }
    tpa_thread__reg = keep;
    tpa_mtx_unlock(&tpa_thread__reg_lock);
    while (dead != NULL) {
        tpa_thread *next = dead->next;
#if defined(_WIN32)
        WaitForSingleObject(dead->th, INFINITE);
        CloseHandle(dead->th);
#else
        pthread_join(dead->th, NULL);
#endif
        tpa_thread_unref(dead);                  /* the registry's reference */
        dead = next;
    }
}

/* 0 started, -1 a second start (`threads can only be started once`), -2 the system could not (`can't start new thread`). */
static TPA_UNUSED int tpa_thread_start(tpa_thread *t)
{
    int rc;
    tpa_mtx_lock(&t->m);
    if (t->started) {
        tpa_mtx_unlock(&t->m);
        return -1;
    }
    t->started = 1;
    tpa_mtx_unlock(&t->m);
    tpa_thread__reap();
    TPA_RC_INC(t);                               /* the running thread's */
    if (!t->daemon) {
        TPA_RC_INC(t);                           /* the registry's */
    }
#if defined(_WIN32)
    {
        unsigned id;
        t->th = (HANDLE)_beginthreadex(NULL, TPA_THREAD_STACK, tpa_thread__main, t, 0, &id);
        rc = t->th == 0 ? -1 : 0;
    }
#else
    {
        pthread_attr_t attr;
        pthread_attr_init(&attr);
        pthread_attr_setstacksize(&attr, TPA_THREAD_STACK);
        rc = pthread_create(&t->th, &attr, tpa_thread__main, t);
        pthread_attr_destroy(&attr);
    }
#endif
    if (rc != 0) {
        tpa_mtx_lock(&t->m);
        t->started = 0;
        tpa_mtx_unlock(&t->m);
        tpa_thread_unref(t);
        if (!t->daemon) {
            tpa_thread_unref(t);
        }
        return -2;
    }
    if (t->daemon) {
        tpa_thread__daemon_started = 1;
#if defined(_WIN32)
        CloseHandle(t->th);
#else
        pthread_detach(t->th);
#endif
    }
    else {
        tpa_mtx_lock(&tpa_thread__reg_lock);
        t->next = tpa_thread__reg;
        tpa_thread__reg = t;
        tpa_mtx_unlock(&tpa_thread__reg_lock);
    }
    return 0;
}

/* 0 joined, -1 not started (`cannot join thread before it is started`), -2 the thread joins itself. */
static TPA_UNUSED int tpa_thread_join(tpa_thread *t)
{
    int started;
    tpa_mtx_lock(&t->m);
    started = t->started;
    tpa_mtx_unlock(&t->m);
    if (!started) {
        return -1;
    }
    if (tpa_thread__self == t) {
        return -2;
    }
    tpa_mtx_lock(&t->m);
    while (!t->done) {
        tpa_cnd_wait(&t->c, &t->m);
    }
    tpa_mtx_unlock(&t->m);
    return 0;
}

/* tier T1d: `join(timeout)`: as `join()` for the two RuntimeErrors, then `timeout = max(timeout, 0)` (a NaN stays NaN) is
 * converted (the errors of `tpa_timeout_ns`: -3 NaN, -4 out of range) and the thread is waited for at most that long.
 * 0 when it returned (whether or not the thread ended, as CPython's `join` returns None either way). */
static TPA_UNUSED int tpa_thread_join_timed(tpa_thread *t, double timeout)
{
    int started, why;
    int64_t ns = 0, deadline;
    tpa_mtx_lock(&t->m);
    started = t->started;
    tpa_mtx_unlock(&t->m);
    if (!started) {
        return -1;
    }
    if (tpa_thread__self == t) {
        return -2;
    }
    if (timeout < 0) {
        timeout = 0;
    }
    why = tpa_timeout_ns(timeout, 1, &ns);
    if (why != 0) {
        return -2 - why;
    }
    deadline = tpa_deadline_after(ns);
    tpa_mtx_lock(&t->m);
    while (!t->done) {
        if (tpa_cnd_wait_until(&t->c, &t->m, deadline)) {
            break;
        }
    }
    tpa_mtx_unlock(&t->m);
    return 0;
}

/* The end of the program (`threading._shutdown`): waits for every started non-daemon thread, looping because a worker
 * may start another while it is waited for. Daemon threads are not waited for. */
static TPA_UNUSED void tpa_threads_shutdown(void)
{
    for (;;) {
        tpa_thread *t;
        tpa_mtx_lock(&tpa_thread__reg_lock);
        t = tpa_thread__reg;
        if (t != NULL) {
            tpa_thread__reg = t->next;
        }
        tpa_mtx_unlock(&tpa_thread__reg_lock);
        if (t == NULL) {
            break;
        }
#if defined(_WIN32)
        WaitForSingleObject(t->th, INFINITE);
        CloseHandle(t->th);
#else
        pthread_join(t->th, NULL);
#endif
        tpa_thread_unref(t);
    }
}

/* Was a daemon thread ever started? Then the program's exit does not collect cycles (a running daemon may hold objects). */
static TPA_UNUSED int tpa_threads_daemons(void)
{
    return tpa_thread__daemon_started;
}

/* The exit status of a SystemExit that left the main function (tier S3c's record: argk 5 the status as text, argk 6 the
 * message of `sys.exit("message")`): the message goes to standard error and the status is 1. */
static TPA_UNUSED int tpa_thread_exit_status(void)
{
    int status;
    if (tpa_exc.argk == 6 && tpa_exc.text != NULL) {
        tpa_str__write(tpa_exc.text, stderr, 0);
        fputc('\n', stderr);
        fflush(stderr);
        status = 1;
    }
    else {
        status = tpa_exit_status_of(tpa_exc.msg);
    }
    tpa_exc_clear();
    return status;
}

#endif
