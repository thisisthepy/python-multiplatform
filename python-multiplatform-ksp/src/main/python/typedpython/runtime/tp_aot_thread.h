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
 *   - tpa_event (T1c): a flag, a mutex and a condition (`set`, `clear`, `is_set`, `wait()`);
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
#else
#include <pthread.h>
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
#define TPA_STATIC_MTX_INIT SRWLOCK_INIT
#else
typedef pthread_mutex_t tpa_mtx_t;
typedef pthread_cond_t tpa_cnd_t;
static inline void tpa_mtx_init(tpa_mtx_t *m) { pthread_mutex_init(m, NULL); }
static inline void tpa_mtx_destroy(tpa_mtx_t *m) { pthread_mutex_destroy(m); }
static inline void tpa_mtx_lock(tpa_mtx_t *m) { pthread_mutex_lock(m); }
static inline void tpa_mtx_unlock(tpa_mtx_t *m) { pthread_mutex_unlock(m); }
static inline void tpa_cnd_init(tpa_cnd_t *c) { pthread_cond_init(c, NULL); }
static inline void tpa_cnd_destroy(tpa_cnd_t *c) { pthread_cond_destroy(c); }
static inline void tpa_cnd_wait(tpa_cnd_t *c, tpa_mtx_t *m) { pthread_cond_wait(c, m); }
static inline void tpa_cnd_broadcast(tpa_cnd_t *c) { pthread_cond_broadcast(c); }
#define TPA_STATIC_MTX_INIT PTHREAD_MUTEX_INITIALIZER
#endif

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

/* ---- Lock --------------------------------------------------------------------------------------------------------- */
typedef struct tpa_lock {
    tpa_mtx_t m;
    tpa_cnd_t c;
    int held;
} tpa_lock;

static TPA_UNUSED tpa_lock *tpa_lock_new(void)
{
    tpa_lock *l = (tpa_lock *)calloc(1, sizeof *l);
    if (l != NULL) {
        tpa_mtx_init(&l->m);
        tpa_cnd_init(&l->c);
    }
    return l;
}

static TPA_UNUSED void tpa_lock_free(void *p)
{
    tpa_lock *l = (tpa_lock *)p;
    if (l != NULL) {
        tpa_cnd_destroy(&l->c);
        tpa_mtx_destroy(&l->m);
        free(l);
    }
}

/* blocking: waits until the flag is free and takes it, 1; non-blocking: 1 when it took it, 0 when it was held. */
static TPA_UNUSED int tpa_lock_acquire(tpa_lock *l, int blocking)
{
    int got = 1;
    tpa_mtx_lock(&l->m);
    if (blocking) {
        while (l->held) {
            tpa_cnd_wait(&l->c, &l->m);
        }
    }
    else if (l->held) {
        got = 0;
    }
    if (got) {
        l->held = 1;
    }
    tpa_mtx_unlock(&l->m);
    return got;
}

/* 0 released, -1 it was not locked (`RuntimeError: release unlocked lock`). */
static TPA_UNUSED int tpa_lock_release(tpa_lock *l)
{
    int ok = 1;
    tpa_mtx_lock(&l->m);
    if (l->held) {
        l->held = 0;
        tpa_cnd_broadcast(&l->c);
    }
    else {
        ok = 0;
    }
    tpa_mtx_unlock(&l->m);
    return ok ? 0 : -1;
}

static TPA_UNUSED int tpa_lock_locked(tpa_lock *l)
{
    int v;
    tpa_mtx_lock(&l->m);
    v = l->held;
    tpa_mtx_unlock(&l->m);
    return v;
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

static TPA_UNUSED int tpa_event_wait(tpa_event *e)
{
    tpa_mtx_lock(&e->m);
    while (!e->flag) {
        tpa_cnd_wait(&e->c, &e->m);
    }
    tpa_mtx_unlock(&e->m);
    return 1;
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
        status = atoi(tpa_exc.msg);
    }
    tpa_exc_clear();
    return status;
}

#endif
