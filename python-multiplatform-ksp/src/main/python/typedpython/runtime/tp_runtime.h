/* tp_runtime.h -- the C runtime API generated TypedPython code may call (SPEC N-8, API.md).
 *
 * Header-only, `static inline`, C99 + the CPython C API (3.12+; exception messages follow CPython
 * 3.13 and 3.14, which differ -- see TP_MSG_* below). Every helper implements the CPython
 * behaviour named in ir.py; the differential tests in src/test/python/test_runtime.py compare each
 * helper with CPython itself, bit for bit and message for message.
 *
 * Return convention unless stated: 0 ok, 1 deopt (no Python error set, nothing to undo),
 * -1 Python error set.
 */
#ifndef TP_RUNTIME_H
#define TP_RUNTIME_H

#include <Python.h>
#include <stdint.h>
#include <math.h>
#include <fenv.h>
#include <errno.h>
#include <string.h>
#include <stdlib.h>

#if PY_VERSION_HEX < 0x030C0000
#error "tp_runtime.h needs CPython 3.12 or newer (PyErr_GetRaisedException)"
#endif

/* ------------------------------------------------------------------------------------------
 * Free-threaded CPython (3.15t is the only supported build; issue #159, runtime/API.md
 * "Free-threaded CPython"). Without a GIL every static, every module-state field and every
 * object another thread can reach is shared. Each piece of shared mutable state is one of:
 *   thread-local   TP_THREAD_LOCAL (tp_depth, tp_poll_countdown, tp_snapshot_depth, and the #414
 *                  tree_epoch / poll_raised of tp_tls)
 *   atomic         tp_atomic_* below (tp_globals_epoch, tp_class_rt tag / bad_tag / gepoch /
 *                  counters, tp_version_tag reads)
 *   immutable      written only by the module's exec slot (or by tp_clear, when no call can run)
 *   locked         a critical section on the object (array parameters, the module dict, the
 *                  deopt counter)
 * and a borrowed reference is never held across anything another thread could free: containers
 * are read through the strong-reference API (PyDict_GetItemRef ...) or under a critical section.
 * ------------------------------------------------------------------------------------------ */
/* MSVC (cl.exe, not clang-cl) has no __atomic builtins. These macros give it the few forms used
 * below, with the GCC names, so every call site stays the same. The size of the pointee picks the
 * access width; loads return unsigned __int64 (cast at a site that needs a signed or pointer
 * result), stores take any integer or pointer. Memory orders are all treated as sequentially
 * consistent fences around volatile accesses (x64 needs only the compiler barrier; ARM64 gets a
 * real DMB). Windows on x64 and ARM64 are the only targets; both have 8-byte pointers. */
#if defined(_MSC_VER) && !defined(__clang__)
#include <intrin.h>
#define TP_MSVC_ATOMICS 1
#define __ATOMIC_RELAXED 0
#define __ATOMIC_ACQUIRE 2
#define __ATOMIC_RELEASE 3
#define __ATOMIC_ACQ_REL 4
static __forceinline void tp_msvc_fence(void)
{
    _ReadWriteBarrier();
#if defined(_M_ARM64) || defined(_M_ARM)
    __dmb(0xB);
#endif
}
static __forceinline unsigned __int64 tp_msvc_ld8(const volatile void *p)
{ unsigned __int64 v = (unsigned char)__iso_volatile_load8((const volatile char *)p); tp_msvc_fence(); return v; }
static __forceinline unsigned __int64 tp_msvc_ld32(const volatile void *p)
{ unsigned __int64 v = (unsigned int)__iso_volatile_load32((const volatile int *)p); tp_msvc_fence(); return v; }
static __forceinline unsigned __int64 tp_msvc_ld64(const volatile void *p)
{ unsigned __int64 v = (unsigned __int64)__iso_volatile_load64((const volatile __int64 *)p); tp_msvc_fence(); return v; }
static __forceinline void tp_msvc_st8(volatile void *p, unsigned __int64 v)
{ tp_msvc_fence(); __iso_volatile_store8((volatile char *)p, (char)v); tp_msvc_fence(); }
static __forceinline void tp_msvc_st32(volatile void *p, unsigned __int64 v)
{ tp_msvc_fence(); __iso_volatile_store32((volatile int *)p, (int)v); tp_msvc_fence(); }
static __forceinline void tp_msvc_st64(volatile void *p, unsigned __int64 v)
{ tp_msvc_fence(); __iso_volatile_store64((volatile __int64 *)p, (__int64)v); tp_msvc_fence(); }
#define __atomic_load_n(p, mo) \
    (sizeof(*(p)) == 8 ? tp_msvc_ld64(p) : sizeof(*(p)) == 4 ? tp_msvc_ld32(p) : tp_msvc_ld8(p))
#define __atomic_store_n(p, v, mo) \
    (sizeof(*(p)) == 8 ? tp_msvc_st64((p), (unsigned __int64)(v)) \
     : sizeof(*(p)) == 4 ? tp_msvc_st32((p), (unsigned __int64)(v)) \
     : tp_msvc_st8((p), (unsigned __int64)(v)))
#define __atomic_fetch_add(p, v, mo) \
    (sizeof(*(p)) == 8 ? (unsigned __int64)_InterlockedExchangeAdd64((volatile __int64 *)(p), (__int64)(v)) \
     : (unsigned __int64)(unsigned int)_InterlockedExchangeAdd((volatile long *)(p), (long)(v)))
#define __atomic_sub_fetch(p, v, mo) (__atomic_fetch_add((p), -(v), (mo)) - (unsigned __int64)(v))
/* pointer-sized only (the region arena cache, 64-bit Windows) */
#define __atomic_exchange_n(p, v, mo) \
    ((void *)_InterlockedExchange64((volatile __int64 *)(p), (__int64)(v)))
static __forceinline int tp_msvc_cas64(volatile void *p, void *expect, unsigned __int64 desired)
{
    __int64 e = *(__int64 *)expect;
    __int64 o = _InterlockedCompareExchange64((volatile __int64 *)p, (__int64)desired, e);
    if (o == e) return 1;
    *(__int64 *)expect = o;
    return 0;
}
#define __atomic_compare_exchange_n(p, e, v, weak, so, fo) tp_msvc_cas64((p), (e), (unsigned __int64)(v))
#endif

#if defined(__GNUC__) || defined(__clang__) || defined(TP_MSVC_ATOMICS)
static inline unsigned int tp_atomic_load_u32(const unsigned int *p)
{ return __atomic_load_n(p, __ATOMIC_RELAXED); }
static inline void tp_atomic_store_u32(unsigned int *p, unsigned int v)
{ __atomic_store_n(p, v, __ATOMIC_RELAXED); }
static inline uint64_t tp_atomic_load_u64(const uint64_t *p)
{ return __atomic_load_n(p, __ATOMIC_RELAXED); }
static inline void tp_atomic_store_u64(uint64_t *p, uint64_t v)
{ __atomic_store_n(p, v, __ATOMIC_RELAXED); }
static inline void tp_atomic_add_u64(uint64_t *p, uint64_t v)
{ (void)__atomic_fetch_add(p, v, __ATOMIC_ACQ_REL); }
static inline Py_ssize_t tp_atomic_load_ssize(const Py_ssize_t *p)
{ return __atomic_load_n(p, __ATOMIC_RELAXED); }
static inline void tp_atomic_add_ssize(Py_ssize_t *p, Py_ssize_t v)
{ (void)__atomic_fetch_add(p, v, __ATOMIC_RELAXED); }
#else
#error "tp_runtime.h needs the GCC/Clang __atomic builtins or MSVC (see cbuild.py)"
#endif

/* cls->tp_version_tag: CPython clears and reassigns it from any thread (PyType_Modified, under the
 * type's lock); every read here is an atomic load, as CPython's own (FT_ATOMIC_LOAD_UINT_RELAXED). */
static inline unsigned int tp_type_tag(const PyTypeObject *cls)
{
    return tp_atomic_load_u32(&cls->tp_version_tag);
}

#if defined(_MSC_VER)
#define TP_THREAD_LOCAL __declspec(thread)
#else
#define TP_THREAD_LOCAL __thread
#endif

/* Critical sections for array parameters (tp_cs_*): from before the copy-in to after the
 * write-back, on every exit path. One list or two (CPython offers one- and two-object sections
 * only; a function with more list parameters stays interpreted). With a GIL they are no-ops. */
typedef struct {
    int n;                       /* 0 = not held, 1 or 2 objects locked */
#ifdef Py_GIL_DISABLED
    PyCriticalSection2 cs;
#endif
} tp_cs;

static inline void tp_cs_begin(tp_cs *c, PyObject *a, PyObject *b)
{
#ifdef Py_GIL_DISABLED
    if (b == NULL) {
        PyCriticalSection_Begin((PyCriticalSection *)&c->cs, a);
        c->n = 1;
    }
    else {
        PyCriticalSection2_Begin(&c->cs, a, b);
        c->n = 2;
    }
#else
    (void)a;
    c->n = b == NULL ? 1 : 2;
#endif
}

/* idempotent: a no-op when nothing is held */
static inline void tp_cs_end(tp_cs *c)
{
#ifdef Py_GIL_DISABLED
    if (c->n == 1) {
        PyCriticalSection_End((PyCriticalSection *)&c->cs);
    }
    else if (c->n == 2) {
        PyCriticalSection2_End(&c->cs);
    }
#endif
    c->n = 0;
}

/* ------------------------------------------------------------------------------------------
 * Exception messages that CPython changed between 3.13 and 3.14.
 *   3.13: "integer division or modulo by zero" (int //), "integer modulo by zero" (int %),
 *         "float division by zero" / "float floor division by zero" / "float modulo by zero",
 *         "math domain error" for every math-domain ValueError.
 *   3.14: "division by zero" for all of them; math_1 domain errors name the argument
 *         ("expected a nonnegative input, got -1.0", "expected a finite input, got inf",
 *          "expected a positive input, got 0.0").
 * ------------------------------------------------------------------------------------------ */
#if PY_VERSION_HEX >= 0x030E0000
#define TP_MSG_INT_FLOORDIV_ZERO "division by zero"
#define TP_MSG_INT_MOD_ZERO "division by zero"
#define TP_MSG_FLOAT_DIV_ZERO "division by zero"
#define TP_MSG_FLOAT_FLOORDIV_ZERO "division by zero"
#define TP_MSG_FLOAT_MOD_ZERO "division by zero"
#else
#define TP_MSG_INT_FLOORDIV_ZERO "integer division or modulo by zero"
#define TP_MSG_INT_MOD_ZERO "integer modulo by zero"
#define TP_MSG_FLOAT_DIV_ZERO "float division by zero"
#define TP_MSG_FLOAT_FLOORDIV_ZERO "float floor division by zero"
#define TP_MSG_FLOAT_MOD_ZERO "float modulo by zero"
#endif
#define TP_MSG_INT_TRUEDIV_ZERO "division by zero" /* long_true_divide: same in 3.13 and 3.14 */

#define TP_MATH_MSG_NONNEG "expected a nonnegative input, got %s"
#define TP_MATH_MSG_FINITE "expected a finite input, got %s"
#define TP_MATH_MSG_POSITIVE "expected a positive input, got %s"

/* ir.BinOpKind (names, not positions), for tp_binop_obj */
#define TP_BINOP_ADD 0
#define TP_BINOP_SUB 1
#define TP_BINOP_MUL 2
#define TP_BINOP_TRUEDIV 3
#define TP_BINOP_FLOORDIV 4
#define TP_BINOP_MOD 5
/* the augmented forms `a op= b` (PyNumber_InPlace*): ir.BinOp.inplace */
#define TP_BINOP_IADD 6
#define TP_BINOP_ISUB 7
#define TP_BINOP_IMUL 8
#define TP_BINOP_ITRUEDIV 9
#define TP_BINOP_IFLOORDIV 10
#define TP_BINOP_IMOD 11
#define TP_BINOP_LSHIFT 12
#define TP_BINOP_RSHIFT 13
#define TP_BINOP_ILSHIFT 14
#define TP_BINOP_IRSHIFT 15
#define TP_BINOP_AND 16
#define TP_BINOP_OR 17
#define TP_BINOP_XOR 18
#define TP_BINOP_IAND 19
#define TP_BINOP_IOR 20
#define TP_BINOP_IXOR 21
#define TP_BINOP_POW 22         /* #679 */
#define TP_BINOP_IPOW 23

/* ------------------------------------------------------------------------------------------
 * Integers (int64_t)
 * ------------------------------------------------------------------------------------------ */
#if (defined(__GNUC__) || defined(__clang__)) && !defined(TP_RUNTIME_FORCE_PORTABLE_OVERFLOW)
#define TP_RUNTIME_PORTABLE_OVERFLOW 0
#else
#define TP_RUNTIME_PORTABLE_OVERFLOW 1
#endif

static inline int tp_add_i64(int64_t a, int64_t b, int64_t *out)
{
#if !TP_RUNTIME_PORTABLE_OVERFLOW
    return __builtin_add_overflow(a, b, out) ? 1 : 0;
#else
    if ((b > 0 && a > INT64_MAX - b) || (b < 0 && a < INT64_MIN - b)) {
        return 1;
    }
    *out = a + b;
    return 0;
#endif
}

static inline int tp_sub_i64(int64_t a, int64_t b, int64_t *out)
{
#if !TP_RUNTIME_PORTABLE_OVERFLOW
    return __builtin_sub_overflow(a, b, out) ? 1 : 0;
#else
    if ((b < 0 && a > INT64_MAX + b) || (b > 0 && a < INT64_MIN + b)) {
        return 1;
    }
    *out = a - b;
    return 0;
#endif
}

static inline int tp_mul_i64(int64_t a, int64_t b, int64_t *out)
{
#if !TP_RUNTIME_PORTABLE_OVERFLOW
    return __builtin_mul_overflow(a, b, out) ? 1 : 0;
#else
    if (a == 0 || b == 0) {
        *out = 0;
        return 0;
    }
    if (a == -1) {
        if (b == INT64_MIN) return 1;
        *out = -b;
        return 0;
    }
    if (b == -1) {
        if (a == INT64_MIN) return 1;
        *out = -a;
        return 0;
    }
    if (a > 0) {
        if (b > 0 ? a > INT64_MAX / b : b < INT64_MIN / a) return 1;
    }
    else {
        if (b > 0 ? a < INT64_MIN / b : a < INT64_MAX / b) return 1;
    }
    *out = a * b;
    return 0;
#endif
}

static inline int tp_neg_i64(int64_t a, int64_t *out)
{
    if (a == INT64_MIN) {
        return 1;
    }
    *out = -a;
    return 0;
}

/* Shifts of i64 (SPEC N-16, ir.BinOp LSHIFT / RSHIFT on I64). Return 0, or 1 = deopt: a negative count
 * (the interpreter raises ValueError("negative shift count")) and, for <<, a result outside i64 (the
 * interpreter computes the big int). Never shift by a count outside [0, 63] and never left-shift a
 * signed value: the shift runs on uint64_t, and the overflow test shifts the result back. */
static inline int tp_lshift_i64(int64_t a, int64_t b, int64_t *out)
{
    if (b < 0) {
        return 1;
    }
    if (a == 0) {
        *out = 0;
        return 0;
    }
    if (b >= 64) {
        return 1;                 /* a != 0: bit 63 or more is lost */
    }
    uint64_t r = (uint64_t)a << b;
    if ((int64_t)r >> b != a) {
        return 1;
    }
    *out = (int64_t)r;
    return 0;
}

static inline int tp_rshift_i64(int64_t a, int64_t b, int64_t *out)
{
    if (b < 0) {
        return 1;
    }
    *out = b >= 64 ? (a < 0 ? -1 : 0) : (a >> b);
    return 0;
}

/* Proven i64 operations (ir.BinOp.proven / UnaryOp.proven): the verifier showed the result fits in
 * i64, so the generated code does the arithmetic with no check (unsigned wrap-around, which is plain
 * machine arithmetic and has no undefined behaviour). Built with -DTP_CHECK_PROVEN, each of them is
 * the checked helper again and a wrong proof is a SystemError, never a deopt: that is for the tests
 * and for debugging a verifier change. The macros use the generated function's `tp_s`, `tp_rc` and
 * `tp_exit`. */
static inline int64_t tp_padd_i64(int64_t a, int64_t b) { return (int64_t)((uint64_t)a + (uint64_t)b); }
static inline int64_t tp_psub_i64(int64_t a, int64_t b) { return (int64_t)((uint64_t)a - (uint64_t)b); }
static inline int64_t tp_pmul_i64(int64_t a, int64_t b) { return (int64_t)((uint64_t)a * (uint64_t)b); }
static inline int64_t tp_pneg_i64(int64_t a) { return (int64_t)(0 - (uint64_t)a); }
#ifdef TP_CHECK_PROVEN
#define tp_proven_fail()                                                                          \
    do {                                                                                          \
        PyErr_SetString(PyExc_SystemError, "typedpython: proven operation overflowed");           \
        tp_rc = -1;                                                                               \
        goto tp_exit;                                                                             \
    } while (0)
#define tp_proven(op, a, b, t)                                                                    \
    do {                                                                                          \
        tp_s = tp_##op##_i64((a), (b), &(t));                                                     \
        if (tp_s != 0) tp_proven_fail();                                                          \
    } while (0)
#define tp_proven_neg(a, t)                                                                       \
    do {                                                                                          \
        tp_s = tp_neg_i64((a), &(t));                                                             \
        if (tp_s != 0) tp_proven_fail();                                                          \
    } while (0)
#else
#define tp_proven(op, a, b, t) ((t) = tp_p##op##_i64((a), (b)))
#define tp_proven_neg(a, t) ((t) = tp_pneg_i64(a))
#endif

/* Python floor division: the quotient rounds toward negative infinity. */
static inline int tp_floordiv_i64(int64_t a, int64_t b, int64_t *out)
{
    if (b == 0) {
        PyErr_SetString(PyExc_ZeroDivisionError, TP_MSG_INT_FLOORDIV_ZERO);
        return -1;
    }
    if (b == -1) {
        if (a == INT64_MIN) {
            return 1; /* 2**63 does not fit */
        }
        *out = -a;
        return 0;
    }
    int64_t q = a / b;
    int64_t r = a % b;
    if (r != 0 && ((r < 0) != (b < 0))) {
        q -= 1;
    }
    *out = q;
    return 0;
}

/* Python modulo: the result has the sign of the divisor. */
static inline int tp_mod_i64(int64_t a, int64_t b, int64_t *out)
{
    if (b == 0) {
        PyErr_SetString(PyExc_ZeroDivisionError, TP_MSG_INT_MOD_ZERO);
        return -1;
    }
    if (b == -1) {
        *out = 0; /* also INT64_MIN % -1, which traps in C */
        return 0;
    }
    int64_t r = a % b;
    if (r != 0 && ((r < 0) != (b < 0))) {
        r += b;
    }
    *out = r;
    return 0;
}

/* CPython rounds int/int correctly; the C double division is the correctly rounded quotient when
 * both operands are exactly representable, i.e. |x| <= 2**53. Otherwise: deopt. A zero divisor is
 * an error whatever the dividend. */
static inline int tp_truediv_i64(int64_t a, int64_t b, double *out)
{
    const int64_t lim = (int64_t)1 << 53;
    if (b == 0) {
        PyErr_SetString(PyExc_ZeroDivisionError, TP_MSG_INT_TRUEDIV_ZERO);
        return -1;
    }
    if (a > lim || a < -lim || b > lim || b < -lim) {
        return 1;
    }
    *out = (double)a / (double)b;
    return 0;
}

/* float(int): the C conversion rounds to nearest, ties to even in the default rounding mode. */
static inline double tp_i64_to_f64(int64_t a)
{
    return (double)a;
}

/* ------------------------------------------------------------------------------------------
 * Floats (double)
 * ------------------------------------------------------------------------------------------ */
static inline int tp_truediv_f64(double a, double b, double *out)
{
    if (b == 0.0) {
        PyErr_SetString(PyExc_ZeroDivisionError, TP_MSG_FLOAT_DIV_ZERO);
        return -1;
    }
    *out = a / b;
    return 0;
}

/* floatobject.c: _float_div_mod */
static inline void tp__float_div_mod(double vx, double wx, double *floordiv, double *mod)
{
    double div;
    *mod = fmod(vx, wx);
    div = (vx - *mod) / wx;
    if (*mod) {
        if ((wx < 0) != (*mod < 0)) {
            *mod += wx;
            div -= 1.0;
        }
    }
    else {
        *mod = copysign(0.0, wx);
    }
    if (div) {
        *floordiv = floor(div);
        if (div - *floordiv > 0.5) {
            *floordiv += 1.0;
        }
    }
    else {
        *floordiv = copysign(0.0, vx / wx);
    }
}

static inline int tp_floordiv_f64(double a, double b, double *out)
{
    double mod, floordiv;
    if (b == 0.0) {
        PyErr_SetString(PyExc_ZeroDivisionError, TP_MSG_FLOAT_FLOORDIV_ZERO);
        return -1;
    }
    tp__float_div_mod(a, b, &floordiv, &mod);
    *out = floordiv;
    return 0;
}

/* floatobject.c: float_rem */
static inline int tp_mod_f64(double a, double b, double *out)
{
    double mod;
    if (b == 0.0) {
        PyErr_SetString(PyExc_ZeroDivisionError, TP_MSG_FLOAT_MOD_ZERO);
        return -1;
    }
    mod = fmod(a, b);
    if (mod) {
        if ((b < 0) != (mod < 0)) {
            mod += b;
        }
    }
    else {
        mod = copysign(0.0, b);
    }
    *out = mod;
    return 0;
}

/* #679: int ** int in i64. A negative exponent (a float in CPython) or a result past i64 is a
 * deopt: the interpreter redoes the call. */
static inline int tp_pow_i64(int64_t a, int64_t b, int64_t *out)
{
    int64_t r = 1;
    if (b < 0) return 1;
    while (b > 0) {
        if (b & 1) {
            if (tp_mul_i64(r, a, &r)) return 1;
        }
        b >>= 1;
        if (b > 0 && tp_mul_i64(a, a, &a)) return 1;
    }
    *out = r;
    return 0;
}

static inline int tp__f64_is_odd_integer(double x)
{
    return isfinite(x) && floor(x) == x && fmod(fabs(x), 2.0) == 1.0;
}

/* #679: floatobject.c float_pow. Where CPython raises (zero to a negative power, an overflow) or
 * leaves float (a negative number to a fractional power is a complex): a deopt, the interpreter
 * redoes the call and does exactly that. */
static inline int tp_pow_f64(double iv, double iw, double *out)
{
    double r;
    int negate_result = 0;
    if (iw == 0.0) {
        *out = 1.0;
        return 0;
    }
    if (isnan(iv) || isnan(iw)) {
        *out = (iv == 1.0) ? 1.0 : NAN;
        return 0;
    }
    if (isinf(iw)) {
        iv = fabs(iv);
        if (iv == 1.0) *out = 1.0;
        else if ((iw > 0.0) == (iv > 1.0)) *out = fabs(iw);
        else *out = 0.0;
        return 0;
    }
    if (isinf(iv)) {
        int odd = tp__f64_is_odd_integer(iw);
        if (iw > 0.0) *out = odd ? iv : fabs(iv);
        else *out = odd ? copysign(0.0, iv) : 0.0;
        return 0;
    }
    if (iv == 0.0) {
        if (iw < 0.0) return 1;
        *out = tp__f64_is_odd_integer(iw) ? iv : 0.0;
        return 0;
    }
    if (iv < 0.0) {
        if (iw != floor(iw)) return 1;
        iv = -iv;
        negate_result = tp__f64_is_odd_integer(iw);
    }
    r = pow(iv, iw);
    if (isinf(r)) return 1;
    *out = negate_result ? -r : r;
    return 0;
}

/* ------------------------------------------------------------------------------------------
 * numpy scalar arithmetic (#220, step 2). An operation on a value derived from a numpy element is
 * numpy's, not CPython's: no ZeroDivisionError, inf / nan results, int64 division by zero, and a
 * RuntimeWarning per floating-point exception. tp_np_f64 returns the exceptions that numpy reports
 * (TP_NP_* bits). A pure function deopts on any bit (the interpreter then warns); an impure one calls
 * tp_np_warn. The algorithms are numpy's (npymath: npy_divmod / npy_floor_divide / npy_remainder).
 * ------------------------------------------------------------------------------------------ */

#define TP_NP_DIVZERO 1
#define TP_NP_OVERFLOW 2
#define TP_NP_INVALID 4
enum { TP_NP_ADD, TP_NP_SUB, TP_NP_MUL, TP_NP_DIV, TP_NP_FLOORDIV, TP_NP_MOD };

#if defined(__GNUC__) || defined(__clang__)
#define TP_NOINLINE __attribute__((noinline, unused))
#elif defined(_MSC_VER)
#define TP_NOINLINE __declspec(noinline)
#else
#define TP_NOINLINE
#endif

static inline double tp_np_divmod(double a, double b, double *modulus)
{
    double div, mod, floordiv;
    mod = fmod(a, b);
    if (!b) {
        *modulus = mod;
        return a / b;
    }
    div = (a - mod) / b;
    if (mod) {
        if (isless(b, 0.0) != isless(mod, 0.0)) {
            mod += b;
            div -= 1.0;
        }
    }
    else {
        mod = copysign(0.0, b);
    }
    if (div) {
        floordiv = floor(div);
        if (isgreater(div - floordiv, 0.5)) {
            floordiv += 1.0;
        }
    }
    else {
        floordiv = copysign(0.0, a / b);
    }
    *modulus = mod;
    return floordiv;
}

static inline double tp_np_mod_only(double a, double b)
{
    double mod = fmod(a, b);
    if (mod) {
        if (isless(b, 0.0) != isless(mod, 0.0)) {
            mod += b;
        }
    }
    else {
        mod = copysign(0.0, b);
    }
    return mod;
}

/* The volatile operands and result keep the compiler from moving, folding or sharing the operation
 * across the flag clear and test (the function is also noinline). */
static TP_NOINLINE int tp_np_f64(int op, double a, double b, double *out)
{
    volatile double va = a, vb = b, vr = 0.0;
    double mod;
    int flags;
    feclearexcept(FE_ALL_EXCEPT);
    switch (op) {
    case TP_NP_ADD: vr = va + vb; break;
    case TP_NP_SUB: vr = va - vb; break;
    case TP_NP_MUL: vr = va * vb; break;
    case TP_NP_DIV: vr = va / vb; break;
    case TP_NP_FLOORDIV:
        if (!vb) {
            vr = va / vb;                        /* numpy: plain division, only its flags */
        }
        else {
            vr = tp_np_divmod(va, vb, &mod);
        }
        break;
    default:
        if (!vb) {
            vr = fmod(va, vb);                   /* numpy: plain fmod, the platform libm's flags */
        }
        else {
            /* numpy's npy_remainder returns only the modulus of npy_divmod. Whether the dead quotient
             * (a - mod) / b still runs depends on numpy's own build: the macOS wheel (clang) keeps it, and so
             * does the Windows wheel (CI, numpy on windows-latest), so 1.0 % 1e-310 warns overflow + invalid there; the Linux wheel (gcc) drops it and is silent.
             * Observed with numpy 2.5.4; mirror each. */
#if defined(__APPLE__) || defined(_WIN32)
            volatile double vd = tp_np_divmod(va, vb, &mod);   /* volatile: the quotient must really run */
            (void)vd;
            vr = mod;
#else
            vr = tp_np_mod_only(va, vb);
#endif
        }
        break;
    }
    flags = 0;
    {
        int f = fetestexcept(FE_DIVBYZERO | FE_OVERFLOW | FE_INVALID);
        flags = ((f & FE_DIVBYZERO) ? TP_NP_DIVZERO : 0) | ((f & FE_OVERFLOW) ? TP_NP_OVERFLOW : 0)
                | ((f & FE_INVALID) ? TP_NP_INVALID : 0);
    }
    *out = vr;
    return flags;
}

/* numpy's RuntimeWarning for each bit of `flags`, in numpy's order, attributed to `file`:`line` (the
 * operation's own source position, as the interpreter's frame would give). 0, or -1 with the
 * exception set (a warning turned into an error). `op` is numpy's scalar name ("add", "divide"...). */
static TP_NOINLINE int tp_np_warn(PyObject *tp_module, int flags, const char *op, PyObject *file, int line)
{
    PyObject *dict = PyModule_GetDict(tp_module);          /* borrowed */
    PyObject *reg = NULL, *modname = NULL;
    static const struct { int bit; const char *text; } kinds[3] = {
        {TP_NP_DIVZERO, "divide by zero"}, {TP_NP_OVERFLOW, "overflow"}, {TP_NP_INVALID, "invalid value"}};
    int k, rc = 0;
    if (PyDict_GetItemStringRef(dict, "__warningregistry__", &reg) < 0) {
        return -1;
    }
    if (reg == NULL) {
        PyObject *fresh = PyDict_New(), *key = PyUnicode_FromString("__warningregistry__"), *got = NULL;
        int rr = -1;
        if (fresh != NULL && key != NULL) {
            rr = PyDict_SetDefaultRef(dict, key, fresh, &got);
        }
        Py_XDECREF(fresh);
        Py_XDECREF(key);
        if (rr < 0) {
            return -1;
        }
        reg = got;
    }
    if (PyDict_GetItemStringRef(dict, "__name__", &modname) < 0) {
        Py_DECREF(reg);
        return -1;
    }
    for (k = 0; k < 3 && rc == 0; k++) {
        if (flags & kinds[k].bit) {
            PyObject *msg = PyUnicode_FromFormat("%s encountered in scalar %s", kinds[k].text, op);
            if (msg == NULL) {
                rc = -1;
                break;
            }
            rc = PyErr_WarnExplicitObject(PyExc_RuntimeWarning, msg, file, line, modname, reg);
            Py_DECREF(msg);
        }
    }
    Py_XDECREF(modname);
    Py_DECREF(reg);
    return rc;
}

/* int64 on the numpy path (pure functions): 0 ok, 1 deopt (the interpreter warns). */
static inline int tp_np_truediv_i64(int64_t a, int64_t b, double *out)
{
    if (b == 0) {
        return 1;
    }
    *out = (double)a / (double)b;          /* numpy converts both to double; CPython rounds exactly */
    return 0;
}

static inline int tp_np_floordiv_i64(int64_t a, int64_t b, int64_t *out)
{
    if (b == 0) {
        return 1;
    }
    return tp_floordiv_i64(a, b, out);     /* INT64_MIN // -1 is 1 (numpy's overflow warning) */
}

static inline int tp_np_mod_i64(int64_t a, int64_t b, int64_t *out)
{
    if (b == 0) {
        return 1;
    }
    return tp_mod_i64(a, b, out);
}

/* ------------------------------------------------------------------------------------------
 * Comparisons: exact int/float comparison (float_richcompare), never via (double)int.
 * ------------------------------------------------------------------------------------------ */
static inline int tp__apply_cmp(int c, int op)
{
    switch (op) {
    case Py_LT: return c < 0;
    case Py_LE: return c <= 0;
    case Py_EQ: return c == 0;
    case Py_NE: return c != 0;
    case Py_GT: return c > 0;
    case Py_GE: return c >= 0;
    }
    return 0;
}

/* three-way compare of an int64 with a non-NaN double: -1, 0, 1 */
static inline int tp__cmp3_i64_f64(int64_t a, double b)
{
    if (b >= 9223372036854775808.0) return -1;  /* b >= 2**63 > any int64 (also +inf) */
    if (b < -9223372036854775808.0) return 1;   /* b < -2**63 <= any int64 (also -inf) */
    int64_t bi = (int64_t)b;                    /* truncation toward zero, b in range */
    if (a < bi) return -1;
    if (a > bi) return 1;
    double frac = b - (double)bi;               /* exact: bi is b with the fraction dropped */
    if (frac > 0.0) return -1;                  /* b = a + frac */
    if (frac < 0.0) return 1;
    return 0;
}

static inline int tp_cmp_i64_f64(int64_t a, double b, int op)
{
    if (b != b) {
        return op == Py_NE;
    }
    return tp__apply_cmp(tp__cmp3_i64_f64(a, b), op);
}

static inline int tp_cmp_f64_i64(double a, int64_t b, int op)
{
    if (a != a) {
        return op == Py_NE;
    }
    return tp__apply_cmp(-tp__cmp3_i64_f64(b, a), op);
}

/* ------------------------------------------------------------------------------------------
 * math (mathmodule.c: math_1 / math_2 / is_error rules)
 * ------------------------------------------------------------------------------------------ */
static inline void tp__math_domain_error(double x, const char *msg314)
{
#if PY_VERSION_HEX >= 0x030E0000
    if (msg314) {
        char *buf = PyOS_double_to_string(x, 'r', 0, Py_DTSF_ADD_DOT_0, NULL);
        if (buf) {
            PyErr_Format(PyExc_ValueError, msg314, buf);
            PyMem_Free(buf);
        }
        return;
    }
#else
    (void)x;
    (void)msg314;
#endif
    PyErr_SetString(PyExc_ValueError, "math domain error");
}

/* mathmodule.c is_error: 1 if an exception was set, 0 if the errno is to be ignored */
static inline int tp__math_is_error(double x)
{
    int result = 1;
    if (errno == EDOM) {
        PyErr_SetString(PyExc_ValueError, "math domain error");
    }
    else if (errno == ERANGE) {
        if (fabs(x) < 1.5) {
            result = 0;
        }
        else {
            PyErr_SetString(PyExc_OverflowError, "math range error");
        }
    }
    else {
        PyErr_SetFromErrno(PyExc_ValueError);
    }
    return result;
}

/* math_1: x is the argument, r the libm result computed with errno cleared just before */
static inline int tp__math_1_finish(double x, double r, int can_overflow, const char *msg314,
                                    double *out)
{
    if (isnan(r) && !isnan(x)) {
        tp__math_domain_error(x, msg314);
        return -1;
    }
    if (isinf(r) && isfinite(x)) {
        if (can_overflow) {
            PyErr_SetString(PyExc_OverflowError, "math range error");
        }
        else {
            tp__math_domain_error(x, msg314);
        }
        return -1;
    }
    if (isfinite(r) && errno && tp__math_is_error(r)) {
        return -1;
    }
    *out = r;
    return 0;
}

/* mathmodule.c m_log */
static inline double tp__m_log(double x)
{
    if (isfinite(x)) {
        if (x > 0.0) return log(x);
        errno = EDOM;
        if (x == 0.0) return -HUGE_VAL;
        return NAN;
    }
    else if (isnan(x)) {
        return x;
    }
    else if (x > 0.0) {
        return x;
    }
    errno = EDOM;
    return NAN;
}

#define TP__DEF_MATH1(NAME, CALL, CAN_OVERFLOW, MSG)                                          \
    static inline int tp_math_##NAME(double x, double *out)                                    \
    {                                                                                          \
        double r;                                                                              \
        errno = 0;                                                                             \
        r = CALL;                                                                              \
        return tp__math_1_finish(x, r, CAN_OVERFLOW, MSG, out);                                \
    }
TP__DEF_MATH1(sqrt, sqrt(x), 0, TP_MATH_MSG_NONNEG)
TP__DEF_MATH1(exp, exp(x), 1, NULL)
TP__DEF_MATH1(log, tp__m_log(x), 0, TP_MATH_MSG_POSITIVE)
TP__DEF_MATH1(sin, sin(x), 0, TP_MATH_MSG_FINITE)
TP__DEF_MATH1(cos, cos(x), 0, TP_MATH_MSG_FINITE)
TP__DEF_MATH1(tan, tan(x), 0, TP_MATH_MSG_FINITE)
TP__DEF_MATH1(fabs, fabs(x), 0, NULL)
#undef TP__DEF_MATH1

/* math.log of an int (converted to x): since 3.14 an int that is not positive has a message of its own (mathmodule.c loghelper) */
static inline int tp_math_log_of_int(double x, double *out)
{
#if PY_VERSION_HEX >= 0x030E0000
    if (x <= 0.0) {
        PyErr_SetString(PyExc_ValueError, "expected a positive input");
        return -1;
    }
#endif
    return tp_math_log(x, out);
}

/* mathmodule.c m_atan2: the special values are defined here, the rest is libm */
static inline double tp__m_atan2(double y, double x)
{
    const double pi = 3.14159265358979323846;
    if (isnan(x) || isnan(y)) return NAN;
    if (isinf(y)) {
        if (isinf(x)) {
            if (copysign(1., x) == 1.) return copysign(0.25 * pi, y);
            return copysign(0.75 * pi, y);
        }
        return copysign(0.5 * pi, y);
    }
    if (isinf(x) || y == 0.) {
        if (copysign(1., x) == 1.) return copysign(0., y);
        return copysign(pi, y);
    }
    return atan2(y, x);
}

/* math_2 rules for atan2 */
static inline int tp_math_atan2(double y, double x, double *out)
{
    double r;
    errno = 0;
    r = tp__m_atan2(y, x);
    if (isnan(r)) {
        errno = (!isnan(x) && !isnan(y)) ? EDOM : 0;
    }
    else if (isinf(r)) {
        errno = (isfinite(x) && isfinite(y)) ? ERANGE : 0;
    }
    if (errno && tp__math_is_error(r)) {
        return -1;
    }
    *out = r;
    return 0;
}

#define TP__DBL_MIN 2.2250738585072014e-308 /* DBL_MIN, without <float.h> */

/* mathmodule.c vector_norm (3.13 and 3.14 are identical): the correctly rounded hypot */
typedef struct { double hi; double lo; } tp__dl;

static inline tp__dl tp__dl_fast_sum(double a, double b)
{
    double x = a + b;
    double y = (a - x) + b;
    tp__dl r = {x, y};
    return r;
}

static inline tp__dl tp__dl_mul(double x, double y)
{
    double z = x * y;
    double zz = fma(x, y, -z);
    tp__dl r = {z, zz};
    return r;
}

static inline double tp__vector_norm(Py_ssize_t n, double *vec, double max, int found_nan)
{
    double x, h, scale, csum = 1.0, frac1 = 0.0, frac2 = 0.0;
    tp__dl pr, sm;
    int max_e;
    Py_ssize_t i;

    if (isinf(max)) return max;
    if (found_nan) return NAN;
    if (max == 0.0 || n <= 1) return max;
    frexp(max, &max_e);
    if (max_e < -1023) {
        for (i = 0; i < n; i++) {
            vec[i] /= TP__DBL_MIN;
        }
        return TP__DBL_MIN * tp__vector_norm(n, vec, max / TP__DBL_MIN, found_nan);
    }
    scale = ldexp(1.0, -max_e);
    for (i = 0; i < n; i++) {
        x = vec[i];
        x *= scale;
        pr = tp__dl_mul(x, x);
        sm = tp__dl_fast_sum(csum, pr.hi);
        csum = sm.hi;
        frac1 += pr.lo;
        frac2 += sm.lo;
    }
    h = sqrt(csum - 1.0 + (frac1 + frac2));
    pr = tp__dl_mul(-h, h);
    sm = tp__dl_fast_sum(csum, pr.hi);
    csum = sm.hi;
    frac1 += pr.lo;
    frac2 += sm.lo;
    x = csum - 1.0 + (frac1 + frac2);
    h += x / (2.0 * h);
    return h / scale;
}

/* round(x, n) of a float, n an int constant from 0 to 30: CPython's own float.__round__ (the correctly
 * rounded decimal), on an exact float it made itself, so no user code runs. */
/* round(x, n). The result is the double nearest to k / 10**n, where k is x * 10**n rounded, a tie to even, on the exact value
 * of x (float.__round__ goes through the decimal text). The native way answers when it is certain of k: 0 <= n <= 22, so
 * 10**n is a double exactly; |k| < 2**52, so k is one too and one correctly rounded division gives that nearest double; and
 * the product is further from a tie than its own rounding error (half an ulp, at most |y| * 2**-53). Else CPython's own. */
static inline int tp_math__tp_round_n(double x, double n, double *out)
{
    static const double tens[] = {1e0, 1e1, 1e2, 1e3, 1e4, 1e5, 1e6, 1e7, 1e8, 1e9, 1e10, 1e11, 1e12, 1e13, 1e14, 1e15, 1e16,
                                  1e17, 1e18, 1e19, 1e20, 1e21, 1e22};
    if (n >= 0 && n <= 22) {
        const double ten = tens[(int)n], y = x * ten;
        if (fabs(y) < 4503599627370496.0) {             /* 2**52 (false for a nan) */
            const double k = rint(y);
            if (0.5 - fabs(y - k) > fabs(y) * 0x1p-52) {
                *out = k == 0 ? copysign(0.0, x) : k / ten;
                return 0;
            }
        }
    }
    PyObject *f = PyFloat_FromDouble(x), *d = NULL, *r = NULL;
    if (f != NULL) d = PyLong_FromLong((long)n);
    if (d != NULL) r = PyObject_CallMethod(f, "__round__", "O", d);
    Py_XDECREF(f);
    Py_XDECREF(d);
    if (r == NULL) return -1;
    *out = PyFloat_AsDouble(r);
    Py_DECREF(r);
    return 0;
}

static inline int tp_math_hypot(double x, double y, double *out)
{
    double vec[2];
    double max = 0.0;
    int found_nan;
    vec[0] = fabs(x);
    vec[1] = fabs(y);
    found_nan = isnan(vec[0]) | isnan(vec[1]);
    if (vec[0] > max) max = vec[0];
    if (vec[1] > max) max = vec[1];
    *out = tp__vector_norm(2, vec, max, found_nan);
    return 0;
}

/* ------------------------------------------------------------------------------------------
 * Boxing
 * ------------------------------------------------------------------------------------------ */
static inline PyObject *tp_box_i64(int64_t v) { return PyLong_FromLongLong((long long)v); }
static inline PyObject *tp_box_f64(double v) { return PyFloat_FromDouble(v); }
static inline PyObject *tp_box_bool(int v) { return PyBool_FromLong(v ? 1 : 0); }
/* The numpy scalar of type `t` (np.float64 / np.int64 / np.bool_) holding the Python value `o` (a new
 * reference, consumed); NULL with an exception set. Box.np (#220). */
static inline PyObject *tp_box_np(PyObject *t, PyObject *o)
{
    PyObject *r;
    if (o == NULL) {
        return NULL;
    }
    if (t == NULL) {
        Py_DECREF(o);
        PyErr_SetString(PyExc_SystemError, "typedpython: numpy scalar type is unavailable");
        return NULL;
    }
    r = PyObject_CallOneArg(t, o);
    Py_DECREF(o);
    return r;
}

static inline int tp_unbox_i64(PyObject *o, int64_t *out)
{
    int overflow = 0;
    long long v;
    if (!PyLong_CheckExact(o)) {
        return 1;
    }
    v = PyLong_AsLongLongAndOverflow(o, &overflow);
    if (overflow) {
        return 1;
    }
    if (v == -1 && PyErr_Occurred()) {
        PyErr_Clear(); /* cannot happen for an exact int; deopt rather than leak an error */
        return 1;
    }
    *out = (int64_t)v;
    return 0;
}

static inline int tp_unbox_f64(PyObject *o, double *out)
{
    if (!PyFloat_CheckExact(o)) {
        return 1;
    }
    *out = PyFloat_AS_DOUBLE(o);
    return 0;
}

static inline int tp_unbox_bool(PyObject *o, int *out)
{
    if (o == Py_True) {
        *out = 1;
        return 0;
    }
    if (o == Py_False) {
        *out = 0;
        return 0;
    }
    return 1;
}

/* ------------------------------------------------------------------------------------------
 * Native arrays for list[float] / list[int] parameters (ir.ArrayParam)
 *
 * enter: rc 0 -> the struct holds the copy; rc 1 or -1 -> the struct is zeroed (so exit is a safe
 * no-op) and nothing was changed. `list` is borrowed: the caller keeps the argument alive.
 *
 * Free-threaded (#159): the CALLER holds the list's critical section (tp_cs_begin) from before
 * enter to after exit, on every exit path. enter and exit read and write the list's items through
 * borrowed references (PyList_GET_ITEM) and rely on that lock: no other thread can change the list
 * between the copy-in and the write-back, and an operation that takes the list's lock (list(a),
 * slicing, comparison, a + b, another compiled call) sees the call as one step (CPython can produce
 * that interleaving). Element reads that take no lock (a[i], iteration, sum(), `in`) do see stores
 * made inside the call, so on free-threaded builds every store is written through at once, in
 * program order (tp_*_array_st, #391): such a reader sees what it would see of the interpreter's
 * one-by-one stores.
 * Polls (issue #152, #335, SPEC N-8): a function holding an array polls once per TP_POLL_INTERVAL
 * at the top of a loop iteration: it writes the array back with exit, ends the critical section,
 * polls, and enters again (re-taking the section and re-checking the list), so each poll costs a
 * full write-back and copy-in of the list (#406).
 * exit: writes the dirty slots back as new objects (PyList_SetItem steals the new reference and, on
 * failure, drops it), always frees, and zeroes the struct. On a write-back failure it stops,
 * frees, and returns -1 with that error set (MemoryError, or IndexError if the list shrank).
 * ------------------------------------------------------------------------------------------ */
typedef struct { PyObject *list; Py_ssize_t len; double *data; unsigned char *dirty; } tp_f64_array;
typedef struct { PyObject *list; Py_ssize_t len; int64_t *data; unsigned char *dirty; } tp_i64_array;

static inline int tp_f64_array_enter(PyObject *obj, tp_f64_array *a)
{
    Py_ssize_t n, i;
    a->list = NULL;
    a->len = 0;
    a->data = NULL;
    a->dirty = NULL;
    if (!PyList_CheckExact(obj)) {
        return 1;
    }
    n = PyList_GET_SIZE(obj);
    for (i = 0; i < n; i++) {
        if (!PyFloat_CheckExact(PyList_GET_ITEM(obj, i))) {
            return 1;
        }
    }
    a->data = (double *)malloc(((size_t)n ? (size_t)n : 1) * sizeof(double));
    a->dirty = (unsigned char *)calloc((size_t)n ? (size_t)n : 1, 1);
    if (a->data == NULL || a->dirty == NULL) {
        free(a->data);
        free(a->dirty);
        a->data = NULL;
        a->dirty = NULL;
        PyErr_NoMemory();
        return -1;
    }
    for (i = 0; i < n; i++) {
        a->data[i] = PyFloat_AS_DOUBLE(PyList_GET_ITEM(obj, i));
    }
    a->list = obj;
    a->len = n;
    return 0;
}

static inline int tp_i64_array_enter(PyObject *obj, tp_i64_array *a)
{
    Py_ssize_t n, i;
    a->list = NULL;
    a->len = 0;
    a->data = NULL;
    a->dirty = NULL;
    if (!PyList_CheckExact(obj)) {
        return 1;
    }
    n = PyList_GET_SIZE(obj);
    a->data = (int64_t *)malloc(((size_t)n ? (size_t)n : 1) * sizeof(int64_t));
    a->dirty = (unsigned char *)calloc((size_t)n ? (size_t)n : 1, 1);
    if (a->data == NULL || a->dirty == NULL) {
        free(a->data);
        free(a->dirty);
        a->data = NULL;
        a->dirty = NULL;
        PyErr_NoMemory();
        return -1;
    }
    for (i = 0; i < n; i++) {
        if (tp_unbox_i64(PyList_GET_ITEM(obj, i), &a->data[i]) != 0) {
            free(a->data);
            free(a->dirty);
            a->data = NULL;
            a->dirty = NULL;
            return 1;
        }
    }
    a->list = obj;
    a->len = n;
    return 0;
}

/* list indexing: a negative index counts from the end; out of range -> IndexError */
static inline int tp__array_slot(Py_ssize_t len, int64_t i, int store, Py_ssize_t *slot)
{
    if (i < 0) {
        if (i < -(int64_t)len) goto out_of_range;
        i += (int64_t)len;
    }
    else if (i >= (int64_t)len) {
        goto out_of_range;
    }
    *slot = (Py_ssize_t)i;
    return 0;
out_of_range:
    PyErr_SetString(PyExc_IndexError,
                    store ? "list assignment index out of range" : "list index out of range");
    return -1;
}

static inline int tp_f64_array_slot(const tp_f64_array *a, int64_t i, int store, Py_ssize_t *slot)
{
    return tp__array_slot(a->len, i, store, slot);
}

static inline int tp_i64_array_slot(const tp_i64_array *a, int64_t i, int store, Py_ssize_t *slot)
{
    return tp__array_slot(a->len, i, store, slot);
}

static inline int tp_f64_array_exit(tp_f64_array *a)
{
    int rc = 0;
    if (a->data != NULL && a->dirty != NULL && a->list != NULL) {
        Py_ssize_t i;
        for (i = 0; i < a->len; i++) {
            PyObject *v;
            if (!a->dirty[i]) {
                continue;
            }
            v = PyFloat_FromDouble(a->data[i]);
            if (v == NULL || PyList_SetItem(a->list, i, v) < 0) {
                rc = -1; /* SetItem consumed v on failure; the error is set */
                break;
            }
        }
    }
    free(a->data);
    free(a->dirty);
    a->list = NULL;
    a->len = 0;
    a->data = NULL;
    a->dirty = NULL;
    return rc;
}

static inline int tp_i64_array_exit(tp_i64_array *a)
{
    int rc = 0;
    if (a->data != NULL && a->dirty != NULL && a->list != NULL) {
        Py_ssize_t i;
        for (i = 0; i < a->len; i++) {
            PyObject *v;
            if (!a->dirty[i]) {
                continue;
            }
            v = PyLong_FromLongLong((long long)a->data[i]);
            if (v == NULL || PyList_SetItem(a->list, i, v) < 0) {
                rc = -1;
                break;
            }
        }
    }
    free(a->data);
    free(a->dirty);
    a->list = NULL;
    a->len = 0;
    a->data = NULL;
    a->dirty = NULL;
    return rc;
}

/* ------------------------------------------------------------------------------------------
 * Stores into a list parameter (#391; design/typedpython.md 4.3.6 사).
 *
 * Free-threaded builds read list elements without the list's lock (PyList_GetItemRef, the
 * interpreter's a[i], list iteration): a release store in PyList_SetItem / STORE_SUBSCR_LIST_INT and
 * a seq_cst load in _Py_TryXGetRef. A reader that sees one store of the interpreter therefore sees
 * every earlier store of the same thread. A deferred write-back in index order breaks that when the
 * function stored a higher index first (`a[1] = x; a[0] = y`: a reader could see the new a[0] with
 * the old a[1]). So with TP_LIST_WRITE_THROUGH every store also goes into the list at once, in
 * program order, under the critical section the wrapper already holds (PyList_SetItem's own section
 * is skipped: the top section holds that mutex, Python/critical_section.c:29-45). The copy stays the
 * source of reads: no other thread can store while the section is held.
 * With a GIL no other thread runs during the call, so the store only marks the slot dirty and the
 * write-back at exit stores it (as before #391).
 * st: 0, or -1 with MemoryError (the list keeps its old element; the interpreter would fail when
 * creating the value, before its store). flush1: writes one slot a parallel region stored (dirty) and
 * clears its dirty bit; a no-op without TP_LIST_WRITE_THROUGH. Both REQUIRE the critical section.
 * TP_LIST_WRITE_THROUGH is the single mutation point the tests turn off and must see fail.
 * ------------------------------------------------------------------------------------------ */
#if defined(Py_GIL_DISABLED)
#define TP_LIST_WRITE_THROUGH 1
#else
#define TP_LIST_WRITE_THROUGH 0
#endif

static inline int tp_f64_array_st(tp_f64_array *a, Py_ssize_t slot, double v)
{
    a->data[slot] = v;
#if TP_LIST_WRITE_THROUGH
    {
        PyObject *o = PyFloat_FromDouble(v);
        if (o == NULL || PyList_SetItem(a->list, slot, o) < 0) {
            return -1;          /* SetItem consumed o on failure; the error is set */
        }
    }
#else
    a->dirty[slot] = 1;
#endif
    return 0;
}

static inline int tp_i64_array_st(tp_i64_array *a, Py_ssize_t slot, int64_t v)
{
    a->data[slot] = v;
#if TP_LIST_WRITE_THROUGH
    {
        PyObject *o = PyLong_FromLongLong((long long)v);
        if (o == NULL || PyList_SetItem(a->list, slot, o) < 0) {
            return -1;
        }
    }
#else
    a->dirty[slot] = 1;
#endif
    return 0;
}

static inline int tp_f64_array_flush1(tp_f64_array *a, Py_ssize_t slot)
{
#if TP_LIST_WRITE_THROUGH
    if (a->dirty[slot]) {
        PyObject *o = PyFloat_FromDouble(a->data[slot]);
        a->dirty[slot] = 0;
        if (o == NULL || PyList_SetItem(a->list, slot, o) < 0) {
            return -1;
        }
    }
#else
    (void)a;
    (void)slot;
#endif
    return 0;
}

static inline int tp_i64_array_flush1(tp_i64_array *a, Py_ssize_t slot)
{
#if TP_LIST_WRITE_THROUGH
    if (a->dirty[slot]) {
        PyObject *o = PyLong_FromLongLong((long long)a->data[slot]);
        a->dirty[slot] = 0;
        if (o == NULL || PyList_SetItem(a->list, slot, o) < 0) {
            return -1;
        }
    }
#else
    (void)a;
    (void)slot;
#endif
    return 0;
}

/* ------------------------------------------------------------------------------------------
 * Lists read element by element (#255, ir.direct_lists): a pure function with three or more list
 * parameters does not copy them in. The wrapper sets only `list` of each tp_*_array (borrowed; the
 * call's arguments keep it alive) and every Index is one of these, in program order: the list's own
 * PyList_GetItemRef, which is the read the interpreter's `a[i]` does (Objects/listobject.c
 * list_get_item_ref; Python/bytecodes.c _BINARY_OP_SUBSCR_LIST_INT), so each read is atomic and no
 * lock is held between two reads. A negative index counts from the length at that read, as in the
 * interpreter. rc 0 = *out set; -1 = IndexError("list index out of range"); 1 = deopt (the element
 * is not exactly float / not exactly an int within i64; nothing has happened: the function is pure).
 * Len is PyList_GET_SIZE at that point (an atomic load on free-threaded builds).
 * ------------------------------------------------------------------------------------------ */
static inline PyObject *tp__list_item_ref(PyObject *list, int64_t i)
{
    if (i < 0) {
        i += (int64_t)PyList_GET_SIZE(list);
    }
    if (i < 0 || i > (int64_t)PY_SSIZE_T_MAX) {
        PyErr_SetString(PyExc_IndexError, "list index out of range");
        return NULL;
    }
    return PyList_GetItemRef(list, (Py_ssize_t)i);    /* new reference, or NULL + IndexError */
}

static inline int tp_list_ld_f64(PyObject *list, int64_t i, double *out)
{
    PyObject *v = tp__list_item_ref(list, i);
    if (v == NULL) {
        return -1;
    }
    if (!PyFloat_CheckExact(v)) {
        Py_DECREF(v);
        return 1;
    }
    *out = PyFloat_AS_DOUBLE(v);
    Py_DECREF(v);
    return 0;
}

static inline int tp_list_ld_i64(PyObject *list, int64_t i, int64_t *out)
{
    int rc;
    PyObject *v = tp__list_item_ref(list, i);
    if (v == NULL) {
        return -1;
    }
    rc = tp_unbox_i64(v, out);
    Py_DECREF(v);
    return rc < 0 ? -1 : rc > 0 ? 1 : 0;
}

/* Stores element by element (#255 (d2), ir.direct_writer; agent proposal, not confirmed): a function
 * with an effect and three or more list parameters stores each `a[i] = v` at once, in program order,
 * as the interpreter does (STORE_SUBSCR: the value exists first; list_ass_subscript normalises a
 * negative index against the length at that moment; list_ass_item / PyList_SetItem checks the bounds
 * inside the list's own critical section and stores with a release store). The new object is made
 * first, then the index is normalised, then PyList_SetItem, which steals the reference also when it
 * fails. rc 0 = stored; -1 = MemoryError, or IndexError("list assignment index out of range"). Never
 * 1: a store cannot deopt. Dropping the old element can run its finalizer, at the same point as in
 * the interpreter. */
static inline int tp__list_store(PyObject *list, int64_t i, PyObject *o)
{
    if (o == NULL) {
        return -1;
    }
    if (i < 0) {
        i += (int64_t)PyList_GET_SIZE(list);
    }
    if (i < 0 || i > (int64_t)PY_SSIZE_T_MAX) {
        Py_DECREF(o);
        PyErr_SetString(PyExc_IndexError, "list assignment index out of range");
        return -1;
    }
    return PyList_SetItem(list, (Py_ssize_t)i, o) < 0 ? -1 : 0;   /* steals o, also on failure */
}

static inline int tp_list_st_f64(PyObject *list, int64_t i, double v)
{
    return tp__list_store(list, i, PyFloat_FromDouble(v));
}

static inline int tp_list_st_i64(PyObject *list, int64_t i, int64_t v)
{
    return tp__list_store(list, i, PyLong_FromLongLong((long long)v));
}

/* ------------------------------------------------------------------------------------------
 * Buffer arrays (issue #149; ir.ArrayParam.buffer): an exact array.array argument
 * is NOT copied. tp_buf_enter takes one Py_buffer export and tp_buf_exit releases it; the wrapper
 * calls exit on every path (ok, error, deopt), so the export, which forbids a resize of the
 * array.array, is held exactly as long as the compiled call.
 *
 * enter(obj, exact, fmt1, fmt2, writable, b): rc 0 = held (b->data, b->len set); rc 1 = deopt, b
 * is zeroed and nothing is held, nothing changed, no exception left; rc -1 = MemoryError set.
 * Deopt (never memory access) unless ALL hold: `exact` is non-NULL and Py_IS_TYPE(obj, exact)
 * (a subclass could override __getitem__), PyObject_GetBuffer succeeds with C_CONTIGUOUS | FORMAT
 * (| WRITABLE when the function stores), ndim == 1, itemsize == 8, no suboffsets, shape[0] * 8 ==
 * view.len, the format is exactly fmt1 or fmt2 ("d"; "q" or "l": the 8-byte signed ints, a byte
 * order prefix or an unsigned/other format fails), and the data is 8-byte aligned (the access is
 * an 8-byte atomic). An empty buffer is held too (len 0, no element is ever touched).
 *
 * Element access (tp_buf_ld_* / tp_buf_st_*): one relaxed atomic 8-byte load or store of the bit
 * pattern on the buffer memory, bit-cast with memcpy. Another thread may write the same element concurrently: that is a data race in the program, and
 * the atomic makes it a torn-value-free one (an element is read or written whole), the closest a
 * compiled loop gets to what the interpreter's own element read/write does. -DTP_BUFFER_PLAIN
 * replaces the atomics with plain loads and stores; it exists only to measure what the atomics
 * cost, it is not a supported configuration for threads. len is the export's shape[0], fixed for
 * the call (the export forbids resizing).
 * ------------------------------------------------------------------------------------------ */
typedef struct { Py_buffer view; Py_ssize_t len; void *data; int held; int np; } tp_buf;

/* `mod.attr` as a new reference in *out; not importable (or no such attribute): *out stays NULL
 * and the error is cleared, so every guard against it deopts. -1 only for MemoryError. */
static inline int tp_import_attr(const char *mod, const char *attr, PyObject **out)
{
    PyObject *m = PyImport_ImportModule(mod);
    *out = NULL;
    if (m != NULL) {
        *out = PyObject_GetAttrString(m, attr);
        Py_DECREF(m);
    }
    if (*out == NULL) {
        if (PyErr_ExceptionMatches(PyExc_MemoryError)) {
            return -1;
        }
        PyErr_Clear();
    }
    return 0;
}

static inline void tp_buf_exit(tp_buf *b)
{
    if (b->held) {
        PyBuffer_Release(&b->view);
    }
    memset(b, 0, sizeof(*b));
}

static inline int tp__buf_enter(PyObject *obj, PyObject *exact, const char *fmt1, const char *fmt2,
                                int writable, Py_ssize_t isz, tp_buf *b)
{
    int flags = PyBUF_C_CONTIGUOUS | PyBUF_FORMAT;
    memset(b, 0, sizeof(*b));
    if (exact == NULL || !Py_IS_TYPE(obj, (PyTypeObject *)exact)) {
        return 1;
    }
    if (writable) {
        flags |= PyBUF_WRITABLE;
    }
    if (PyObject_GetBuffer(obj, &b->view, flags) != 0) {
        if (PyErr_ExceptionMatches(PyExc_MemoryError)) {
            return -1;
        }
        PyErr_Clear();                       /* read-only, not contiguous, ...: the object path */
        memset(b, 0, sizeof(*b));
        return 1;
    }
    b->held = 1;
    if (b->view.ndim != 1 || b->view.itemsize != isz || b->view.shape == NULL
            || b->view.suboffsets != NULL || b->view.shape[0] < 0
            || b->view.shape[0] * isz != b->view.len || b->view.format == NULL
            || !(strcmp(b->view.format, fmt1) == 0 || (fmt2 != NULL && strcmp(b->view.format, fmt2) == 0))
            || (writable && b->view.readonly)
            || (b->view.shape[0] > 0 && (b->view.buf == NULL || ((uintptr_t)b->view.buf & (uintptr_t)(isz - 1)) != 0))) {
        tp_buf_exit(b);
        return 1;
    }
    b->len = b->view.shape[0];
    b->data = b->view.buf;
    return 0;
}

/* The item size follows the format: "?" (numpy bool_, #261) has 1-byte items, every other format 8. */
static inline int tp_buf_enter(PyObject *obj, PyObject *exact, const char *fmt1, const char *fmt2,
                               int writable, tp_buf *b)
{
    return tp__buf_enter(obj, exact, fmt1, fmt2, writable, strcmp(fmt1, "?") == 0 ? 1 : 8, b);
}

/* A numpy array (#220): the same guard on the exact `numpy.ndarray`; `np` selects numpy's IndexError
 * text. The format check already refuses a byte-order prefix and every dtype but float64 / int64. */
static inline int tp_buf_enter_np(PyObject *obj, PyObject *exact, const char *fmt1, const char *fmt2,
                                  int writable, tp_buf *b)
{
    int rc = tp_buf_enter(obj, exact, fmt1, fmt2, writable, b);
    if (rc == 0) {
        b->np = 1;
    }
    return rc;
}

/* A memoryview (#149): the same guard on the exact builtin memoryview (the export is taken on the
 * view itself, so its release() raises BufferError while the call runs); `np` 2 selects
 * memoryview's IndexError text. Elements are Python floats / ints, as for array.array. */
static inline int tp_buf_enter_mv(PyObject *obj, PyObject *exact, const char *fmt1, const char *fmt2,
                                  int writable, tp_buf *b)
{
    int rc = tp_buf_enter(obj, exact, fmt1, fmt2, writable, b);
    if (rc == 0) {
        b->np = 2;
    }
    return rc;
}

/* index: a negative index counts from the end; out of range -> IndexError with the text CPython's
 * own array.array uses ("array index out of range" / "array assignment index out of range"),
 * numpy's (np 1) or memoryview's (np 2) */
static inline int tp_buf_slot(const tp_buf *b, int64_t i, int store, Py_ssize_t *slot)
{
    int64_t orig = i;
    if (i < 0) {
        i += (int64_t)b->len;
        if (i < 0) goto out_of_range;
    }
    else if (i >= (int64_t)b->len) {
        goto out_of_range;
    }
    *slot = (Py_ssize_t)i;
    return 0;
out_of_range:
    if (b->np == 2) {
        PyErr_SetString(PyExc_IndexError, "index out of bounds on dimension 1");
        return -1;
    }
    if (b->np) {
        PyErr_Format(PyExc_IndexError, "index %lld is out of bounds for axis 0 with size %zd",
                     (long long)orig, b->len);
        return -1;
    }
    PyErr_SetString(PyExc_IndexError,
                    store ? "array assignment index out of range" : "array index out of range");
    return -1;
}

#ifdef TP_BUFFER_PLAIN
static inline double tp_buf_ld_f64(const tp_buf *b, Py_ssize_t i) { return ((const double *)b->data)[i]; }
static inline int64_t tp_buf_ld_i64(const tp_buf *b, Py_ssize_t i) { return ((const int64_t *)b->data)[i]; }
static inline void tp_buf_st_f64(const tp_buf *b, Py_ssize_t i, double v) { ((double *)b->data)[i] = v; }
static inline void tp_buf_st_i64(const tp_buf *b, Py_ssize_t i, int64_t v) { ((int64_t *)b->data)[i] = v; }
static inline int tp_buf_ld_bool(const tp_buf *b, Py_ssize_t i) { return ((const uint8_t *)b->data)[i] != 0; }
static inline void tp_buf_st_bool(const tp_buf *b, Py_ssize_t i, int v) { ((uint8_t *)b->data)[i] = v != 0; }
#else
static inline int tp_buf_ld_bool(const tp_buf *b, Py_ssize_t i)
{
    return __atomic_load_n((const uint8_t *)b->data + i, __ATOMIC_RELAXED) != 0;
}

static inline void tp_buf_st_bool(const tp_buf *b, Py_ssize_t i, int v)
{
    __atomic_store_n((uint8_t *)b->data + i, (uint8_t)(v != 0), __ATOMIC_RELAXED);
}

static inline double tp_buf_ld_f64(const tp_buf *b, Py_ssize_t i)
{
    uint64_t u = __atomic_load_n((const uint64_t *)b->data + i, __ATOMIC_RELAXED);
    double d;
    memcpy(&d, &u, sizeof d);
    return d;
}

static inline int64_t tp_buf_ld_i64(const tp_buf *b, Py_ssize_t i)
{
    uint64_t u = __atomic_load_n((const uint64_t *)b->data + i, __ATOMIC_RELAXED);
    int64_t v;
    memcpy(&v, &u, sizeof v);
    return v;
}

static inline void tp_buf_st_f64(const tp_buf *b, Py_ssize_t i, double v)
{
    uint64_t u;
    memcpy(&u, &v, sizeof u);
    __atomic_store_n((uint64_t *)b->data + i, u, __ATOMIC_RELAXED);
}

static inline void tp_buf_st_i64(const tp_buf *b, Py_ssize_t i, int64_t v)
{
    uint64_t u;
    memcpy(&u, &v, sizeof u);
    __atomic_store_n((uint64_t *)b->data + i, u, __ATOMIC_RELAXED);
}

/* Two-lane F64 access for the vectorised element-wise store loop (cgen.py _vec_plan; issue #226;
 * design/typedpython.md "Vectorised buffer loops"). aarch64 only: LDR/STR Qt on an address
 * aligned to the 8-byte element (tp_buf_enter guarantees 8-byte alignment of the data) is two
 * element accesses, each single-copy atomic (Arm ARM DDI 0487 B2.2.1: a 64-bit aligned read/write of
 * a 128-bit SIMD&FP register is a pair of single-copy atomic 64-bit accesses; check the wording
 * against the manual revision). Written as inline asm (ldr/str q), not NEON intrinsics, so the
 * compiler sees no plain C access it could split, merge or reorder. Neither lane is
 * ever split below 8 bytes. Other targets (x86-64 included: the Intel SDM Vol. 3A 8.1.1 lists
 * 128-bit SSE accesses as NOT guaranteed atomic) get no TP_BUF_VEC2 and keep the scalar relaxed
 * atomic loop above. */
#if defined(__aarch64__) && defined(__ARM_NEON) && !defined(TP_NO_BUF_VEC)
#include <arm_neon.h>
#define TP_BUF_VEC2 1
static inline float64x2_t tp_buf_ld2_f64(const tp_buf *b, Py_ssize_t i)
{
    float64x2_t v;                  /* inline asm: no C-level non-atomic access exists to split or merge */
    const double *p = (const double *)b->data + i;
    __asm__ volatile("ldr %q0, %1" : "=w"(v) : "Q"(*(const double (*)[2])p));
    return v;
}
static inline void tp_buf_st2_f64(const tp_buf *b, Py_ssize_t i, float64x2_t v)
{
    double *p = (double *)b->data + i;
    __asm__ volatile("str %q1, %0" : "=Q"(*(double (*)[2])p) : "w"(v));
}
#endif
#endif

/* ------------------------------------------------------------------------------------------
 * Local arrays (ir.NewArray / CopyArray): owned by the function, no list object behind them.
 * Same structs as above with list == NULL and dirty == NULL; the slot helpers work on them
 * unchanged. rc 0 ok, -1 MemoryError (the struct is then zeroed, so _free is still safe).
 * n < 0 gives an empty array, like CPython's [x] * -1 == []. A size that overflows
 * n * sizeof(element) is a MemoryError, not a wrapped small allocation. _free never writes
 * anything back, zeroes the struct and is idempotent. _exit on a local array is defined to
 * behave exactly like _free (nothing to write back since list == NULL, rc 0), so a stray _exit
 * is harmless; local arrays are still released with _free.
 * ------------------------------------------------------------------------------------------ */
static inline void *tp__local_alloc(int64_t n, size_t elem, Py_ssize_t *len)
{
    void *p;
    if (n < 0) {
        n = 0;
    }
    if (n > (int64_t)PY_SSIZE_T_MAX || (uint64_t)n > (uint64_t)(SIZE_MAX / elem)) {
        PyErr_NoMemory();
        return NULL;
    }
    p = malloc(n ? (size_t)n * elem : elem);
    if (p == NULL) {
        PyErr_NoMemory();
        return NULL;
    }
    *len = (Py_ssize_t)n;
    return p;
}

static inline int tp_i64_array_new(tp_i64_array *a, int64_t n, int64_t fill)
{
    Py_ssize_t len = 0, i;
    int64_t *p;
    a->list = NULL; a->len = 0; a->data = NULL; a->dirty = NULL;
    p = (int64_t *)tp__local_alloc(n, sizeof(int64_t), &len);
    if (p == NULL) {
        return -1;
    }
    for (i = 0; i < len; i++) {
        p[i] = fill;
    }
    a->data = p;
    a->len = len;
    return 0;
}

static inline int tp_i64_array_iota(tp_i64_array *a, int64_t n)
{
    Py_ssize_t len = 0, i;
    int64_t *p;
    a->list = NULL; a->len = 0; a->data = NULL; a->dirty = NULL;
    p = (int64_t *)tp__local_alloc(n, sizeof(int64_t), &len);
    if (p == NULL) {
        return -1;
    }
    for (i = 0; i < len; i++) {
        p[i] = (int64_t)i;
    }
    a->data = p;
    a->len = len;
    return 0;
}

static inline int tp_f64_array_new(tp_f64_array *a, int64_t n, double fill)
{
    Py_ssize_t len = 0, i;
    double *p;
    a->list = NULL; a->len = 0; a->data = NULL; a->dirty = NULL;
    p = (double *)tp__local_alloc(n, sizeof(double), &len);
    if (p == NULL) {
        return -1;
    }
    for (i = 0; i < len; i++) {
        p[i] = fill;
    }
    a->data = p;
    a->len = len;
    return 0;
}

/* dst is overwritten (not freed); src may be a parameter array or a local one; dst is local */
static inline int tp_i64_array_copy(tp_i64_array *dst, const tp_i64_array *src)
{
    Py_ssize_t len = 0;
    int64_t *p = (int64_t *)tp__local_alloc((int64_t)src->len, sizeof(int64_t), &len);
    dst->list = NULL; dst->len = 0; dst->data = NULL; dst->dirty = NULL;
    if (p == NULL) {
        return -1;
    }
    if (len > 0) {
        memcpy(p, src->data, (size_t)len * sizeof(int64_t));
    }
    dst->data = p;
    dst->len = len;
    return 0;
}

static inline int tp_f64_array_copy(tp_f64_array *dst, const tp_f64_array *src)
{
    Py_ssize_t len = 0;
    double *p = (double *)tp__local_alloc((int64_t)src->len, sizeof(double), &len);
    dst->list = NULL; dst->len = 0; dst->data = NULL; dst->dirty = NULL;
    if (p == NULL) {
        return -1;
    }
    if (len > 0) {
        memcpy(p, src->data, (size_t)len * sizeof(double));
    }
    dst->data = p;
    dst->len = len;
    return 0;
}

static inline void tp_i64_array_free(tp_i64_array *a)
{
    free(a->data);
    free(a->dirty);
    a->list = NULL; a->len = 0; a->data = NULL; a->dirty = NULL;
}

static inline void tp_f64_array_free(tp_f64_array *a)
{
    free(a->data);
    free(a->dirty);
    a->list = NULL; a->len = 0; a->data = NULL; a->dirty = NULL;
}

/* a new tuple of the n items; the items are borrowed (each gets its own new reference) */
static inline PyObject *tp_tuple(PyObject *const *items, Py_ssize_t n)
{
    Py_ssize_t i;
    PyObject *t = PyTuple_New(n);
    if (t == NULL) {
        return NULL;
    }
    for (i = 0; i < n; i++) {
        Py_INCREF(items[i]);
        PyTuple_SET_ITEM(t, i, items[i]);
    }
    return t;
}

/* aliasing guard: 1 if any two of the n objects are the same object */
static inline int tp_any_same(PyObject *const *objs, Py_ssize_t n)
{
    Py_ssize_t i, j;
    for (i = 0; i < n; i++) {
        for (j = i + 1; j < n; j++) {
            if (objs[i] == objs[j]) {
                return 1;
            }
        }
    }
    return 0;
}

/* ------------------------------------------------------------------------------------------
 * Opaque objects (Kotlin interop and any Python object). All return new references or NULL with
 * CPython's exception set; none deopts.
 * ------------------------------------------------------------------------------------------ */

/* LOAD_GLOBAL: module globals, then builtins, looked up now; NameError("name 'x' is not defined")
 * with .name set, as ceval's format_exc_check_arg does. `module_dict` is the module's __dict__;
 * its "__builtins__" (a module or a dict) is searched next, the interpreter's builtins if absent. */
static inline PyObject *tp_global(PyObject *module_dict, PyObject *name)
{
    PyObject *v = NULL, *builtins = NULL;
    int rc;
    /* strong references only (PyDict_GetItemRef): another thread may rebind or delete the name,
     * or replace __builtins__, at any moment */
    rc = PyDict_GetItemRef(module_dict, name, &v);
    if (rc > 0) {
        return v;
    }
    if (rc < 0) {
        return NULL;
    }
    rc = PyDict_GetItemStringRef(module_dict, "__builtins__", &builtins);   /* errors ignored */
    if (rc < 0) {
        PyErr_Clear();
        builtins = NULL;
    }
    if (builtins != NULL && PyModule_Check(builtins)) {
        PyObject *d = PyModule_GetDict(builtins);          /* borrowed: owned by `builtins`, which we hold */
        Py_XINCREF(d);
        Py_DECREF(builtins);
        builtins = d;
    }
    if (builtins == NULL || !PyDict_Check(builtins)) {
        Py_XDECREF(builtins);
        builtins = PyEval_GetFrameBuiltins();              /* new reference */
        if (builtins == NULL) {
            PyErr_Clear();
        }
    }
    if (builtins != NULL) {
        rc = PyDict_GetItemRef(builtins, name, &v);
        Py_DECREF(builtins);
        if (rc > 0) {
            return v;
        }
        if (rc < 0) {
            return NULL;
        }
    }
    {
        PyObject *exc;
        PyErr_Format(PyExc_NameError, "name '%.200U' is not defined", name);
        exc = PyErr_GetRaisedException();
        if (exc != NULL) {
            if (PyObject_SetAttrString(exc, "name", name) < 0) {
                PyErr_Clear();
            }
            PyErr_SetRaisedException(exc);
        }
    }
    return NULL;
}

static inline PyObject *tp_getattr(PyObject *obj, PyObject *name)
{
    return PyObject_GetAttr(obj, name);
}

/* vectorcall: the last len(kwnames) of the nargs values are keyword values */
static inline PyObject *tp_call(PyObject *callee, PyObject *const *args, size_t nargs,
                                PyObject *kwnames)
{
    return PyObject_Vectorcall(callee, args, nargs, kwnames);
}

static inline int tp_truth(PyObject *obj)
{
    return PyObject_IsTrue(obj);
}

/* A comparison in a condition, as CPython's `if a < b:` runs it: the rich comparison, then the truth
 * value of its result. NOT PyObject_RichCompareBool: that one short-circuits `a is b` for == and !=
 * (so a NaN would equal itself), which `if x == x:` does not. */
static inline int tp_compare_bool(PyObject *a, PyObject *b, int op)
{
    int r;
    PyObject *res = PyObject_RichCompare(a, b, op);
    if (res == NULL) {
        return -1;
    }
    r = PyObject_IsTrue(res);
    Py_DECREF(res);
    return r;
}

/* float(obj): PyNumber_Float, then the double of the result */
static inline int tp_obj_to_f64(PyObject *obj, double *out)
{
    PyObject *f = PyNumber_Float(obj);
    if (f == NULL) {
        return -1;
    }
    *out = PyFloat_AS_DOUBLE(f);
    Py_DECREF(f);
    return 0;
}

/* Fast-path guards (issue #150). A fast path may replace a generic C API call only when the
 * operand is exactly the type for which the fast path is what the generic call ends up in:
 * subclasses (which can override __getitem__, __setitem__, __add__, ...) always take the generic
 * call. These two macros are the only places where "exactly" is decided; the mutation tests in
 * test_str_dict.py widen each to PyDict_Check / PyUnicode_Check and must fail. */
#define TP_FASTPATH_GUARD_DICT(o) PyDict_CheckExact(o)
#define TP_FASTPATH_GUARD_STR(o) PyUnicode_CheckExact(o)

/* op is an ir.BinOpKind: TP_BINOP_ADD .. TP_BINOP_MOD (declaration order), or its in-place form
 * TP_BINOP_IADD .. TP_BINOP_IMOD. `str + str` (both exactly str) is PyUnicode_Concat, which is what
 * PyNumber_Add ends in for two strs (str has no nb_add, its sq_concat is PyUnicode_Concat), and
 * what the interpreter's BINARY_OP_ADD_UNICODE calls. */
static inline PyObject *tp_binop_obj(PyObject *a, PyObject *b, int op)
{
    switch (op) {
    case TP_BINOP_ADD:
        if (TP_FASTPATH_GUARD_STR(a) && TP_FASTPATH_GUARD_STR(b)) {
            return PyUnicode_Concat(a, b);
        }
        return PyNumber_Add(a, b);
    case TP_BINOP_SUB: return PyNumber_Subtract(a, b);
    case TP_BINOP_MUL: return PyNumber_Multiply(a, b);
    case TP_BINOP_TRUEDIV: return PyNumber_TrueDivide(a, b);
    case TP_BINOP_FLOORDIV: return PyNumber_FloorDivide(a, b);
    case TP_BINOP_MOD: return PyNumber_Remainder(a, b);
    case TP_BINOP_IADD: return PyNumber_InPlaceAdd(a, b);
    case TP_BINOP_ISUB: return PyNumber_InPlaceSubtract(a, b);
    case TP_BINOP_IMUL: return PyNumber_InPlaceMultiply(a, b);
    case TP_BINOP_ITRUEDIV: return PyNumber_InPlaceTrueDivide(a, b);
    case TP_BINOP_IFLOORDIV: return PyNumber_InPlaceFloorDivide(a, b);
    case TP_BINOP_IMOD: return PyNumber_InPlaceRemainder(a, b);
    case TP_BINOP_LSHIFT: return PyNumber_Lshift(a, b);
    case TP_BINOP_RSHIFT: return PyNumber_Rshift(a, b);
    case TP_BINOP_ILSHIFT: return PyNumber_InPlaceLshift(a, b);
    case TP_BINOP_IRSHIFT: return PyNumber_InPlaceRshift(a, b);
    case TP_BINOP_AND: return PyNumber_And(a, b);
    case TP_BINOP_OR: return PyNumber_Or(a, b);
    case TP_BINOP_XOR: return PyNumber_Xor(a, b);
    case TP_BINOP_IAND: return PyNumber_InPlaceAnd(a, b);
    case TP_BINOP_IOR: return PyNumber_InPlaceOr(a, b);
    case TP_BINOP_IXOR: return PyNumber_InPlaceXor(a, b);
    case TP_BINOP_POW: return PyNumber_Power(a, b, Py_None);
    case TP_BINOP_IPOW: return PyNumber_InPlacePower(a, b, Py_None);
    }
    PyErr_SetString(PyExc_SystemError, "tp_binop_obj: unknown operator");
    return NULL;
}

/* ------------------------------------------------------------------------------------------
 * str and dict code (issue #150; API.md "Objects: subscript, in, f-strings, iteration"). Each
 * helper makes the C API call the interpreter's bytecode makes; the fast paths are guarded by the
 * exact type (TP_FASTPATH_GUARD_*). All return new references or NULL / -1 with CPython's exception.
 * ------------------------------------------------------------------------------------------ */

/* BINARY_OP []: PyObject_GetItem. For an object that is exactly a dict: PyDict_GetItemRef (a strong
 * reference, free-threaded safe) and KeyError(key) when absent, which is what dict_subscript does
 * for an exact dict (BINARY_OP_SUBSCR_DICT in the interpreter). */
static inline PyObject *tp_getitem(PyObject *obj, PyObject *key)
{
    if (TP_FASTPATH_GUARD_DICT(obj)) {
        PyObject *v = NULL;
        int rc = PyDict_GetItemRef(obj, key, &v);
        if (rc > 0) {
            return v;
        }
        if (rc == 0) {
            PyObject *exc = PyObject_CallOneArg(PyExc_KeyError, key);   /* _PyErr_SetKeyError */
            if (exc != NULL) {
                PyErr_SetObject((PyObject *)Py_TYPE(exc), exc);
                Py_DECREF(exc);
            }
        }
        return NULL;
    }
    return PyObject_GetItem(obj, key);
}

/* STORE_SUBSCR: PyObject_SetItem; an exact dict's mp_ass_subscript is PyDict_SetItem. 0 / -1. */
static inline int tp_setitem(PyObject *obj, PyObject *key, PyObject *value)
{
    if (TP_FASTPATH_GUARD_DICT(obj)) {
        return PyDict_SetItem(obj, key, value);
    }
    return PyObject_SetItem(obj, key, value);
}

/* CONTAINS_OP: PySequence_Contains(container, needle). 1 / 0 / -1. */
static inline int tp_contains(PyObject *container, PyObject *needle)
{
    return PySequence_Contains(container, needle);
}

static inline PyObject *tp_new_list(void)
{
    return PyList_New(0);
}

static inline PyObject *tp_new_dict(void)
{
    return PyDict_New();
}

/* One f-string field (CONVERT_VALUE, then FORMAT_SIMPLE or FORMAT_WITH_SPEC): `conversion` is -1,
 * 's', 'r' or 'a'; `spec` is NULL or the format spec str. */
static inline PyObject *tp_format(PyObject *value, PyObject *spec, int conversion)
{
    PyObject *converted, *result;
    switch (conversion) {
    case -1: converted = Py_NewRef(value); break;
    case 's': converted = PyObject_Str(value); break;
    case 'r': converted = PyObject_Repr(value); break;
    case 'a': converted = PyObject_ASCII(value); break;
    default:
        PyErr_SetString(PyExc_SystemError, "tp_format: unknown conversion");
        return NULL;
    }
    if (converted == NULL) {
        return NULL;
    }
    if (spec == NULL && PyUnicode_CheckExact(converted)) {
        return converted;                      /* FORMAT_SIMPLE: an exact str is its own format */
    }
    result = PyObject_Format(converted, spec);
    Py_DECREF(converted);
    return result;
}

/* BUILD_STRING: the join of n strs with the empty separator. */
static inline PyObject *tp_build_string(PyObject *const *parts, Py_ssize_t n)
{
    PyObject *seq = tp_tuple(parts, n);
    PyObject *empty, *result;
    if (seq == NULL) {
        return NULL;
    }
    empty = PyUnicode_New(0, 0);               /* the empty-string singleton */
    if (empty == NULL) {
        Py_DECREF(seq);
        return NULL;
    }
    result = PyUnicode_Join(empty, seq);
    Py_DECREF(empty);
    Py_DECREF(seq);
    return result;
}

/* GET_ITER: PyObject_GetIter. */
static inline PyObject *tp_get_iter(PyObject *obj)
{
    return PyObject_GetIter(obj);
}

/* FOR_ITER: the next item (a new reference), or NULL with no error set at the end (a StopIteration
 * is the end and is cleared), or NULL with the exception set. */
static inline PyObject *tp_iter_next(PyObject *iter)
{
    return PyIter_Next(iter);
}

/* UNPACK_SEQUENCE (no star) of `v` into the n slots `out`, each a new reference. An exact tuple of
 * length n is taken directly (immutable, so the items cannot change under us); anything else goes
 * through its iterator, with the interpreter's unpack_iterable errors. 0 ok; -1 error, with no
 * reference left in `out`. */
static inline int tp_unpack(PyObject *v, Py_ssize_t n, PyObject **out)
{
    PyObject *it, *w;
    Py_ssize_t i;
    if (PyTuple_CheckExact(v) && PyTuple_GET_SIZE(v) == n) {
        for (i = 0; i < n; i++) {
            out[i] = Py_NewRef(PyTuple_GET_ITEM(v, i));
        }
        return 0;
    }
    it = PyObject_GetIter(v);
    if (it == NULL) {
        if (PyErr_ExceptionMatches(PyExc_TypeError) && Py_TYPE(v)->tp_iter == NULL
                && !PySequence_Check(v)) {
            PyErr_Format(PyExc_TypeError, "cannot unpack non-iterable %.200s object",
                         Py_TYPE(v)->tp_name);
        }
        return -1;
    }
    for (i = 0; i < n; i++) {
        w = PyIter_Next(it);
        if (w == NULL) {
            if (!PyErr_Occurred()) {
                PyErr_Format(PyExc_ValueError,
                             "not enough values to unpack (expected %zd, got %zd)", n, i);
            }
            goto fail;
        }
        out[i] = w;
    }
    w = PyIter_Next(it);
    if (w == NULL) {
        if (PyErr_Occurred()) {
            goto fail;
        }
        Py_DECREF(it);
        return 0;
    }
    Py_DECREF(w);
    if (PyList_CheckExact(v) || PyTuple_CheckExact(v) || PyDict_CheckExact(v)) {
        Py_ssize_t ll = PyDict_CheckExact(v) ? PyDict_Size(v) : Py_SIZE(v);
        PyErr_Format(PyExc_ValueError, "too many values to unpack (expected %zd, got %zd)", n, ll);
    }
    else {
        PyErr_Format(PyExc_ValueError, "too many values to unpack (expected %zd)", n);
    }
fail:
    while (i > 0) {
        Py_CLEAR(out[--i]);
    }
    Py_DECREF(it);
    return -1;
}

/* Py_CLEAR: the only way generated code drops a reference */
static inline void tp_release(PyObject **slot)
{
    Py_CLEAR(*slot);
}

/* ------------------------------------------------------------------------------------------
 * Native ints in impure functions (SPEC N-13, ir.Type.INT; API.md "Native ints").
 * A tp_int is a Python int that is a native i64 (`big == NULL`) or, after an operation left the
 * i64 range, a PyLong (`big` an owned reference to an exact int, `v` unused). Every operation is
 * the native one when both operands are native and the result fits, else CPython's PyNumber_* on
 * the two ints (exact ints, so no user code runs) with the result narrowed back to native when it
 * fits. Nothing deopts. The generated code owns each tp_int temporary and local, releases `big` on
 * every exit and moves a temporary into a local with tp_int_assign.
 * ------------------------------------------------------------------------------------------ */
typedef struct {
    int64_t v;
    PyObject *big;
} tp_int;

/* The single mutation points of the overflow checks (the mutation tests in test_native_int_impure.py
 * replace each by a wrapping operation and must fail). */
#if defined(__GNUC__) || defined(__clang__)
#define TP_INT_ADD_OVF(a, b, r) __builtin_add_overflow((a), (b), (r))
#define TP_INT_SUB_OVF(a, b, r) __builtin_sub_overflow((a), (b), (r))
#define TP_INT_MUL_OVF(a, b, r) __builtin_mul_overflow((a), (b), (r))
#else
/* no builtin (MSVC): the portable checks above; *r is read only when they report no overflow */
#define TP_INT_ADD_OVF(a, b, r) tp_add_i64((a), (b), (r))
#define TP_INT_SUB_OVF(a, b, r) tp_sub_i64((a), (b), (r))
#define TP_INT_MUL_OVF(a, b, r) tp_mul_i64((a), (b), (r))
#endif

static inline void tp_int_release(tp_int *a)
{
    if (a->big != NULL) {
        Py_CLEAR(a->big);
    }
}

static inline void tp_int_copy(tp_int *dst, const tp_int *src)
{
    dst->v = src->v;
    dst->big = src->big != NULL ? Py_NewRef(src->big) : NULL;
}

/* *dst takes the value of *src (src is left empty); the reference *dst held is released */
static inline void tp_int_assign(tp_int *dst, tp_int *src)
{
    tp_int old = *dst;
    *dst = *src;
    src->v = 0;
    src->big = NULL;
    tp_int_release(&old);
}

/* a new reference to the int */
static inline PyObject *tp_int_box(const tp_int *a)
{
    return a->big != NULL ? Py_NewRef(a->big) : PyLong_FromLongLong((long long)a->v);
}

/* *out = the int `o` (a new reference, stolen): native when it fits i64, else kept as the PyLong.
 * NULL (the operation failed) or anything but an exact int -> -1 with the exception set. */
static inline int tp_int_take(tp_int *out, PyObject *o)
{
    int overflow = 0;
    long long v;
    if (o == NULL) {
        return -1;
    }
    if (!PyLong_CheckExact(o)) {
        Py_DECREF(o);
        PyErr_SetString(PyExc_SystemError, "typedpython: an int operation did not produce an int");
        return -1;
    }
    v = PyLong_AsLongLongAndOverflow(o, &overflow);
    if (overflow == 0) {
        if (v == -1 && PyErr_Occurred()) {
            Py_DECREF(o);
            return -1;
        }
        out->v = (int64_t)v;
        out->big = NULL;
        Py_DECREF(o);
        return 0;
    }
    out->v = 0;
    out->big = o;
    return 0;
}

/* *out = the exact int `o` (borrowed; a new reference is taken when it does not fit i64):
 * 0 ok, 1 not an exact int (nothing set, no exception) */
static inline int tp_int_of_exact(tp_int *out, PyObject *o)
{
    if (!PyLong_CheckExact(o)) {
        return 1;
    }
    return tp_int_take(out, Py_NewRef(o)) == 0 ? 0 : -1;
}

/* the general case: a op b with CPython's own operator on the two ints */
static int tp_int_binop_slow(int op, const tp_int *a, const tp_int *b, tp_int *out)
{
    PyObject *x = tp_int_box(a), *y, *r;
    if (x == NULL) {
        return -1;
    }
    y = tp_int_box(b);
    if (y == NULL) {
        Py_DECREF(x);
        return -1;
    }
    r = tp_binop_obj(x, y, op);
    Py_DECREF(x);
    Py_DECREF(y);
    return tp_int_take(out, r);
}

#define TP_INT_NATIVE2(a, b) ((a)->big == NULL && (b)->big == NULL)

static inline int tp_int_add(const tp_int *a, const tp_int *b, tp_int *out)
{
    int64_t r;
    if (TP_INT_NATIVE2(a, b) && !TP_INT_ADD_OVF(a->v, b->v, &r)) {
        out->v = r;
        out->big = NULL;
        return 0;
    }
    return tp_int_binop_slow(TP_BINOP_ADD, a, b, out);
}

static inline int tp_int_sub(const tp_int *a, const tp_int *b, tp_int *out)
{
    int64_t r;
    if (TP_INT_NATIVE2(a, b) && !TP_INT_SUB_OVF(a->v, b->v, &r)) {
        out->v = r;
        out->big = NULL;
        return 0;
    }
    return tp_int_binop_slow(TP_BINOP_SUB, a, b, out);
}

static inline int tp_int_mul(const tp_int *a, const tp_int *b, tp_int *out)
{
    int64_t r;
    if (TP_INT_NATIVE2(a, b) && !TP_INT_MUL_OVF(a->v, b->v, &r)) {
        out->v = r;
        out->big = NULL;
        return 0;
    }
    return tp_int_binop_slow(TP_BINOP_MUL, a, b, out);
}

/* floor semantics; a zero divisor and -2**63 // -1 take the general path (CPython's own error / the
 * PyLong 2**63) */
static inline int tp_int_floordiv(const tp_int *a, const tp_int *b, tp_int *out)
{
    int64_t r;
    if (TP_INT_NATIVE2(a, b) && b->v != 0 && !(b->v == -1 && a->v == INT64_MIN)
        && tp_floordiv_i64(a->v, b->v, &r) == 0) {
        out->v = r;
        out->big = NULL;
        return 0;
    }
    return tp_int_binop_slow(TP_BINOP_FLOORDIV, a, b, out);
}

static inline int tp_int_mod(const tp_int *a, const tp_int *b, tp_int *out)
{
    int64_t r;
    if (TP_INT_NATIVE2(a, b) && b->v != 0 && tp_mod_i64(a->v, b->v, &r) == 0) {
        out->v = r;
        out->big = NULL;
        return 0;
    }
    return tp_int_binop_slow(TP_BINOP_MOD, a, b, out);
}

/* a << b natively for 0 <= b <= 63 when no bit is lost (shifting back gives a); anything else,
 * including a negative count (ValueError) and a huge one, is CPython's */
static inline int tp_int_lshift(const tp_int *a, const tp_int *b, tp_int *out)
{
    if (TP_INT_NATIVE2(a, b) && b->v >= 0 && b->v <= 63) {
        int64_t r = (int64_t)((uint64_t)a->v << b->v);
        if ((r >> b->v) == a->v) {
            out->v = r;
            out->big = NULL;
            return 0;
        }
    }
    return tp_int_binop_slow(TP_BINOP_LSHIFT, a, b, out);
}

static inline int tp_int_rshift(const tp_int *a, const tp_int *b, tp_int *out)
{
    if (TP_INT_NATIVE2(a, b) && b->v >= 0) {
        out->v = b->v >= 64 ? (a->v < 0 ? -1 : 0) : (a->v >> b->v);
        out->big = NULL;
        return 0;
    }
    return tp_int_binop_slow(TP_BINOP_RSHIFT, a, b, out);
}

/* & | ^ (SPEC N-16): native two's complement when both are native (it equals Python's infinite one),
 * else CPython's own operator */
#define TP_INT_BITWISE(name, OPCODE, CEXPR)                                                       \
static inline int tp_int_##name(const tp_int *a, const tp_int *b, tp_int *out)                    \
{                                                                                                  \
    if (TP_INT_NATIVE2(a, b)) {                                                                    \
        out->v = CEXPR;                                                                            \
        out->big = NULL;                                                                           \
        return 0;                                                                                  \
    }                                                                                              \
    return tp_int_binop_slow(OPCODE, a, b, out);                                                   \
}
TP_INT_BITWISE(and, TP_BINOP_AND, a->v & b->v)
TP_INT_BITWISE(or, TP_BINOP_OR, a->v | b->v)
TP_INT_BITWISE(xor, TP_BINOP_XOR, a->v ^ b->v)

static inline int tp_int_invert(const tp_int *a, tp_int *out)
{
    PyObject *x, *r;
    if (a->big == NULL) {
        out->v = ~a->v;
        out->big = NULL;
        return 0;
    }
    x = tp_int_box(a);
    if (x == NULL) {
        return -1;
    }
    r = PyNumber_Invert(x);
    Py_DECREF(x);
    return tp_int_take(out, r);
}

static inline int tp_int_neg(const tp_int *a, tp_int *out)
{
    PyObject *x, *r;
    if (a->big == NULL && a->v != INT64_MIN) {
        out->v = -a->v;
        out->big = NULL;
        return 0;
    }
    x = tp_int_box(a);
    if (x == NULL) {
        return -1;
    }
    r = PyNumber_Negative(x);
    Py_DECREF(x);
    return tp_int_take(out, r);
}

/* a <op> b as a condition: 0 / 1, -1 error. `op` is Py_EQ .. Py_GE. */
static inline int tp_int_cmp(const tp_int *a, const tp_int *b, int op)
{
    PyObject *x, *y;
    int r;
    if (TP_INT_NATIVE2(a, b)) {
        switch (op) {
        case Py_LT: return a->v < b->v;
        case Py_LE: return a->v <= b->v;
        case Py_EQ: return a->v == b->v;
        case Py_NE: return a->v != b->v;
        case Py_GT: return a->v > b->v;
        default: return a->v >= b->v;
        }
    }
    x = tp_int_box(a);
    if (x == NULL) {
        return -1;
    }
    y = tp_int_box(b);
    if (y == NULL) {
        Py_DECREF(x);
        return -1;
    }
    r = tp_compare_bool(x, y, op);
    Py_DECREF(x);
    Py_DECREF(y);
    return r;
}

/* ------------------------------------------------------------------------------------------
 * Fixed-layout classes (SPEC N-11, ir.ClassDecl; API.md "Fixed-layout classes"). A compiled class
 * is a plain heap type whose instances keep every field in an object slot at a fixed offset; the
 * slots are reached through the PyMemberDef of the member descriptor captured at module init.
 * Nothing here runs user code: PyMember_GetOne/SetOne touch the slot only.
 *
 * A class can change after init (a property replaces a field, __init__ is replaced, the module
 * global is rebound, an instance's __class__ is assigned). Compiled code therefore re-proves its
 * preconditions at EVERY FieldGet / FieldSet / New:
 *   - the class is unchanged: cls->tp_version_tag equals the tag captured (or re-proved) for it.
 *     CPython clears the tag to 0 on every change of the type (PyType_Modified /
 *     type_modified_unlocked) and a later lookup assigns a NEW one from a per-interpreter counter
 *     that only grows and stops at 0 when exhausted (typeobject.c assign_version_tag), so an old
 *     tag never comes back and a tag of 0 never matches (the captured tag is never 0).
 *     (Py_TPFLAGS_VALID_VERSION_TAG is "Unused. Legacy flag" in 3.14's object.h and is never set:
 *     it cannot be part of the test.)
 *   - FieldGet / FieldSet: Py_IS_TYPE(obj, cls) (covers `obj.__class__ = Other`).
 *   - New: the module global still is the class (tp_class_global_ok).
 * When a check fails the generated code takes a slow path with CPython's own semantics (or, in a
 * pure function, deopts); see cgen.py "Fixed-layout classes".
 * ------------------------------------------------------------------------------------------ */

/* Per-class guard state, one per ClassDecl in the module state (zeroed = not compiled). */
typedef struct {
    unsigned int tag;       /* tp_version_tag at which the slots were proved; never 0 while compiled.
                               ATOMIC (tp_atomic_*): any thread reads and refreshes it */
    unsigned int bad_tag;   /* a tag at which tp_class_refresh failed (0: none); not retried. ATOMIC */
    uint64_t gepoch;        /* tp_globals_epoch at which module_dict[name] was last seen to be cls.
                               ATOMIC */
    PyObject *init;         /* strong: the class's own __init__ at capture, or NULL if it had none.
                               IMMUTABLE after tp_class_capture */
    Py_ssize_t slow;        /* per-access checks that failed (introspection only). ATOMIC */
    Py_ssize_t refreshed;   /* new tags adopted by tp_class_refresh (introspection only). ATOMIC */
    unsigned int mtag;      /* tp_version_tag at which every compiled method installed in the class was
                               the very object in the class's own dict (tp_methods_refresh); 0 until
                               tp_class_retag. ATOMIC */
    unsigned int mbad_tag;  /* a tag at which tp_methods_refresh failed (0: none); not retried. ATOMIC */
} tp_class_rt;

/* Moves whenever a watched module dict changes a key that is (or may be) a compiled class name, is
 * cleared, cloned or deallocated (tp_globals_watch_event). Static: one counter per extension, shared
 * by every instance of the module in the process; an instance re-proves its own globals after any
 * move. ATOMIC (tp_atomic_*): the watcher callback runs on whichever thread changes the dict, and
 * the module declares Py_mod_gil = Py_MOD_GIL_NOT_USED. The module declares no
 * Py_mod_multiple_interpreters slot, so CPython loads it only into interpreters sharing the main
 * one. */
static uint64_t tp_globals_epoch = 1;


/* ------------------------------------------------------------------------------------------
 * Cached global and builtin reads (SPEC N-13; API.md "Global cache"). LOAD_GLOBAL of a name an
 * impure function reads: the object is remembered per name in a tp_gslot and reused while
 * tp_globals_epoch has not moved. The epoch moves when the watcher (tp_globals_watch_event) sees
 * a change of any watched name in the module dict or the builtins dict, a clear, or a rebinding of
 * `__builtins__` (which also turns the cache off for good, tp_gcache_off).
 * The slot holds a BORROWED pointer: it extends no lifetime, so a rebound function, type or module
 * is freed (and its `__del__`s run) exactly when CPython would free it. A hit must therefore take
 * its own reference safely:
 *   GIL build:       nothing runs between the epoch check and the incref, and the epoch moves
 *                    before the dict drops its reference, so an unchanged epoch means the dict
 *                    still holds the object.
 *   free-threaded:   the fill calls PyUnstable_EnableTryIncRef(obj), which delays the object's
 *                    memory past a quiescent state, so PyUnstable_TryIncRef on a just-freed object
 *                    fails safely; after a successful incref the epoch is read again, and an
 *                    unchanged epoch (the watcher bumps it BEFORE the dict store) means the dict
 *                    still held the object when the reference was taken.
 * Needs CPython 3.14+ when free-threaded (the TryIncRef API); 3.13t does not cache.
 * ------------------------------------------------------------------------------------------ */
#define TP_GCACHE_FRESH(slot_epoch, epoch) ((slot_epoch) == (epoch))
#if !defined(Py_GIL_DISABLED) || PY_VERSION_HEX >= 0x030E0000
#define TP_GCACHE_AVAILABLE 1
#else
#define TP_GCACHE_AVAILABLE 0
#endif

typedef struct {
    PyObject *obj;                          /* BORROWED; ATOMIC, written under the module dict's lock */
    uint64_t epoch;                         /* tp_globals_epoch at which obj was read; 0 = empty. ATOMIC */
} tp_gslot;

static unsigned int tp_gcache_off = 0;      /* ATOMIC: 1 after `__builtins__` was rebound */

static inline void tp_gcache_clear(tp_gslot *s)
{
    s->epoch = 0;
    s->obj = NULL;
}

/* the slow path: look the name up (module dict, then the builtins dict captured at exec) inside both
 * dicts' critical sections, so the epoch read and the lookup cannot straddle a change, and remember
 * the (borrowed) object. A new reference, or NULL with the exception (NameError from tp_global when
 * the name is unbound). */
static PyObject *tp_gcache_fill(tp_gslot *slot, PyObject *module_dict, PyObject *builtins,
                                PyObject *name)
{
    PyObject *v = NULL;
    uint64_t epoch = 0;
    int rc;
    if (!TP_GCACHE_AVAILABLE || builtins == NULL || tp_atomic_load_u32(&tp_gcache_off)) {
        return tp_global(module_dict, name);
    }
    Py_BEGIN_CRITICAL_SECTION2(module_dict, builtins);
    epoch = tp_atomic_load_u64(&tp_globals_epoch);
    rc = PyDict_GetItemRef(module_dict, name, &v);
    if (rc == 0) {
        rc = PyDict_GetItemRef(builtins, name, &v);
    }
    if (rc > 0) {
#if defined(Py_GIL_DISABLED) && PY_VERSION_HEX >= 0x030E0000
        PyUnstable_EnableTryIncRef(v);
#endif
        __atomic_store_n(&slot->obj, v, __ATOMIC_RELEASE);      /* borrowed: v stays ours to return */
        __atomic_store_n(&slot->epoch, epoch, __ATOMIC_RELEASE);
    }
    Py_END_CRITICAL_SECTION2();
    if (rc < 0) {
        return NULL;
    }
    if (rc == 0) {
        return tp_global(module_dict, name);
    }
    return v;
}

/* LOAD_GLOBAL through the cache. `watched`: a dict watcher is installed (without one no change would
 * be seen, and every read looks up). */
static inline PyObject *tp_gcache_global(tp_gslot *slot, PyObject *module_dict, PyObject *builtins,
                                         PyObject *name, int watched)
{
    if (watched && TP_GCACHE_AVAILABLE) {
        uint64_t e = __atomic_load_n(&tp_globals_epoch, __ATOMIC_ACQUIRE);
        if (TP_GCACHE_FRESH(__atomic_load_n(&slot->epoch, __ATOMIC_ACQUIRE), e)) {
            PyObject *p = (PyObject *)__atomic_load_n(&slot->obj, __ATOMIC_ACQUIRE);
#if defined(Py_GIL_DISABLED) && PY_VERSION_HEX >= 0x030E0000
            if (p != NULL && PyUnstable_TryIncRef(p)) {
                if (__atomic_load_n(&tp_globals_epoch, __ATOMIC_ACQUIRE) == e) {
                    return p;
                }
                Py_DECREF(p);
            }
#else
            if (p != NULL) {
                return Py_NewRef(p);
            }
#endif
        }
    }
    if (!watched) {
        return tp_global(module_dict, name);
    }
    return tp_gcache_fill(slot, module_dict, builtins, name);
}

/* `name` in cls's OWN dict (not through the MRO). 1 found (*out a new reference), 0 absent, -1 error. */
static inline int tp_own_attr(PyTypeObject *cls, const char *name, PyObject **out)
{
    PyObject *dict = PyType_GetDict(cls);
    int found;

    *out = NULL;
    if (dict == NULL) {
        return -1;
    }
    found = PyDict_GetItemStringRef(dict, name, out);
    Py_DECREF(dict);
    return found;
}

/* Look up `field` in cls's OWN dict (not through the MRO: a subclass or an instance attribute must
 * not be consulted) and capture its PyMemberDef. It must be a member descriptor made for exactly
 * this class (d_type == cls), of an object slot (Py_T_OBJECT_EX), writable, of that name, whose
 * offset lies inside the instance. 0 = captured (*out set, *descr a new reference to the descriptor),
 * 1 = not a plain slot (the class is not compiled), -1 = error. The PyMemberDef lives in
 * cls->tp_members: the caller must keep `cls` alive for as long as the pointer is used (the
 * generated module holds a strong reference). */
static inline int tp_slot_capture(PyTypeObject *cls, const char *field, PyMemberDef **out,
                                  PyObject **descr_out)
{
    PyObject *descr = NULL;
    int found, rc = 1;
    PyMemberDescrObject *md;
    PyMemberDef *m;

    *descr_out = NULL;
    found = tp_own_attr(cls, field, &descr);
    if (found < 0) {
        return -1;
    }
    if (found == 0) {
        return 1;
    }
    if (Py_IS_TYPE(descr, &PyMemberDescr_Type)) {
        md = (PyMemberDescrObject *)descr;
        m = md->d_member;
        if (md->d_common.d_type == cls && m != NULL && m->name != NULL
            && strcmp(m->name, field) == 0 && m->type == Py_T_OBJECT_EX
            && (m->flags & Py_READONLY) == 0 && m->offset >= (Py_ssize_t)sizeof(PyObject)
            && m->offset + (Py_ssize_t)sizeof(PyObject *) <= cls->tp_basicsize) {
            *out = m;
            *descr_out = descr;          /* the reference moves to the caller */
            return 0;
        }
    }
    Py_DECREF(descr);
    return rc;
}

/* The type-level conditions of ClassDecl: a heap type made by `type` (no metaclass), base `object`,
 * no instance __dict__, no variable size, object's own tp_new and tp_alloc (so tp_new_fixed is what
 * `C(...)` does for a trivial __init__), and the generic attribute protocol (no __getattribute__,
 * __getattr__, __setattr__ or __delattr__: those would run instead of, or after, the slot access). */
static inline int tp_class_shape_ok(PyTypeObject *cls)
{
    return (cls->tp_flags & Py_TPFLAGS_HEAPTYPE) && Py_TYPE(cls) == &PyType_Type
        && cls->tp_base == &PyBaseObject_Type && cls->tp_dictoffset == 0
        && cls->tp_itemsize == 0 && cls->tp_new == PyBaseObject_Type.tp_new
        && cls->tp_alloc == PyType_GenericAlloc && !(cls->tp_flags & Py_TPFLAGS_IS_ABSTRACT)
        && cls->tp_getattro == PyObject_GenericGetAttr
        && cls->tp_setattro == PyObject_GenericSetAttr;
}

static inline void tp_class_rt_clear(tp_class_rt *rt, PyObject **descrs, Py_ssize_t n)
{
    Py_ssize_t i;
    for (i = 0; i < n; i++) {
        Py_CLEAR(descrs[i]);
    }
    Py_CLEAR(rt->init);
    rt->tag = 0;
    rt->bad_tag = 0;
    rt->gepoch = 0;
    rt->mtag = 0;
    rt->mbad_tag = 0;
}

/* At module init: the class object must be what ClassDecl promises (tp_class_shape_ok) and every
 * field a plain slot. slots[i] receives the PyMemberDef of fields[i], descrs[i] a strong reference
 * to its member descriptor, rt->init a strong reference to the class's own __init__ (or NULL), and
 * rt->tag the class's version tag (PyUnstable_Type_AssignVersionTag assigns one if it has none; a
 * class that cannot get a tag is not compiled). 1 = compiled, 0 = not (nothing kept), -1 = error
 * (nothing kept). */
static inline int tp_class_capture(PyObject *cls_obj, const char *const *fields, Py_ssize_t n,
                                   PyMemberDef **slots, PyObject **descrs, tp_class_rt *rt)
{
    PyTypeObject *cls;
    Py_ssize_t i;
    int rc;

    if (!PyType_Check(cls_obj)) {
        return 0;
    }
    cls = (PyTypeObject *)cls_obj;
    if (!tp_class_shape_ok(cls)) {
        return 0;
    }
    for (i = 0; i < n; i++) {
        rc = tp_slot_capture(cls, fields[i], &slots[i], &descrs[i]);
        if (rc != 0) {
            tp_class_rt_clear(rt, descrs, i);
            return rc < 0 ? -1 : 0;
        }
    }
    if (tp_own_attr(cls, "__init__", &rt->init) < 0) {
        tp_class_rt_clear(rt, descrs, n);
        return -1;
    }
    if (!PyUnstable_Type_AssignVersionTag(cls) || tp_type_tag(cls) == 0) {
        tp_class_rt_clear(rt, descrs, n);
        return 0;
    }
    /* init time: the class has not been handed to compiled code yet, plain stores are enough (the
     * import completing publishes them) */
    rt->tag = tp_type_tag(cls);
    rt->bad_tag = 0;
    rt->gepoch = 0;
    rt->slow = 0;
    rt->refreshed = 0;
    return 1;
}

/* The class's tag moved (or is 0). Re-prove what the captured slots rely on, without running user
 * code: get a tag (none left: 0), the shape still holds, every field's own-dict entry is the very
 * member descriptor object captured at init, and __init__ is the very object captured at init. Then
 * adopt the new tag (1). Otherwise remember the tag as bad (0), so the next access with that tag
 * does not search again. -1 = error (a failed dict lookup). */
static inline int tp_class_refresh(PyTypeObject *cls, tp_class_rt *rt, const char *const *fields,
                                   Py_ssize_t n, PyObject *const *descrs)
{
    unsigned int tag;
    Py_ssize_t i;
    PyObject *d;
    int found;

    if (!PyUnstable_Type_AssignVersionTag(cls) || tp_type_tag(cls) == 0) {
        return 0;                                /* tags exhausted for this class */
    }
    /* The tag is read BEFORE the dict is examined: a change after the read gives the class a new
     * tag, so a tag adopted below is stale at once and the next access refreshes again. Two
     * threads refreshing at the same time adopt the same or an older tag; both are safe. */
    tag = tp_type_tag(cls);
    if (tag == tp_atomic_load_u32(&rt->tag)) {
        return 1;
    }
    if (tag == tp_atomic_load_u32(&rt->bad_tag)) {
        return 0;
    }
    if (!tp_class_shape_ok(cls)) {
        goto bad;
    }
    for (i = 0; i < n; i++) {
        found = tp_own_attr(cls, fields[i], &d);
        if (found < 0) {
            return -1;
        }
        Py_XDECREF(d);                           /* identity only; descrs[i] keeps it alive */
        if (d != descrs[i]) {
            goto bad;
        }
    }
    found = tp_own_attr(cls, "__init__", &d);
    if (found < 0) {
        return -1;
    }
    Py_XDECREF(d);
    if (d != rt->init) {
        goto bad;
    }
    tp_atomic_store_u32(&rt->tag, tag);
    tp_atomic_add_ssize(&rt->refreshed, 1);
    return 1;
bad:
    tp_atomic_store_u32(&rt->bad_tag, tag);
    return 0;
}

/* A failed per-access check was taken (introspection counter). */
static inline void tp_class_note_slow(tp_class_rt *rt)
{
    tp_atomic_add_ssize(&rt->slow, 1);
}

/* introspection reads (__typedpython_class_info__) */
static inline unsigned int tp_class_rt_tag(const tp_class_rt *rt) { return tp_atomic_load_u32(&rt->tag); }
static inline Py_ssize_t tp_class_rt_slow(const tp_class_rt *rt) { return tp_atomic_load_ssize(&rt->slow); }
static inline Py_ssize_t tp_class_rt_refreshed(const tp_class_rt *rt)
{
    return tp_atomic_load_ssize(&rt->refreshed);
}

/* cls's current tp_version_tag, 0 for NULL (introspection: __typedpython_class_info__). */
static inline unsigned int tp_class_tag(PyObject *cls)
{
    return cls != NULL ? tp_type_tag((PyTypeObject *)cls) : 0u;
}

/* The per-access check of FieldGet / FieldSet (obj != NULL) and New (obj == NULL): 1 = the captured
 * slots are what `obj.f` / `C(...)` reach now (obj is exactly cls, and cls is unchanged since the
 * slots were proved, or re-proved by tp_class_refresh), 0 = take the slow path, -1 = error. The
 * fast case is one type compare and one tag compare. */
static inline int tp_class_current(PyObject *obj, PyObject *cls_obj, tp_class_rt *rt,
                                   const char *const *fields, Py_ssize_t n, PyObject *const *descrs)
{
    PyTypeObject *cls = (PyTypeObject *)cls_obj;
    if (cls == NULL || (obj != NULL && !Py_IS_TYPE(obj, cls))) {
        return 0;
    }
    if (tp_type_tag(cls) == tp_atomic_load_u32(&rt->tag)) {   /* rt->tag != 0 while cls != NULL */
        return 1;
    }
    return tp_class_refresh(cls, rt, fields, n, descrs);
}

/* Methods (SPEC N-11, #155). At module init, after the module installed its descriptors in the class
 * dict (which moved the class's version tag): adopt the new tag as the proved tag of the slots (the
 * fields and __init__ were not touched) and of the methods. Init time, plain stores. 1 = done, 0 = the
 * class cannot get a tag (the caller marks it not compiled). */
static inline int tp_class_retag(PyTypeObject *cls, tp_class_rt *rt)
{
    if (!PyUnstable_Type_AssignVersionTag(cls) || tp_type_tag(cls) == 0) {
        return 0;
    }
    rt->tag = tp_type_tag(cls);
    rt->bad_tag = 0;
    rt->mtag = rt->tag;
    rt->mbad_tag = 0;
    return 1;
}

/* The tag moved (or is 0). Re-prove that `obj.m` still finds the compiled method for every installed
 * method: the shape still holds (no __getattribute__ / __setattr__ ... added since: they would run
 * instead of the plain lookup), and the class's own dict entry of each name is the very descriptor
 * object the module installed (identity, descrs[i] keeps it alive). No user code runs. The tag is
 * read BEFORE the dict is examined, as in tp_class_refresh. 1 = current (tag adopted), 0 = not,
 * -1 = error (a failed dict lookup). */
static inline int tp_methods_refresh(PyTypeObject *cls, tp_class_rt *rt, const char *const *names,
                                     Py_ssize_t n, PyObject *const *descrs)
{
    unsigned int tag;
    Py_ssize_t i;
    PyObject *d;
    int found;

    if (!PyUnstable_Type_AssignVersionTag(cls) || tp_type_tag(cls) == 0) {
        return 0;
    }
    tag = tp_type_tag(cls);
    if (tag == tp_atomic_load_u32(&rt->mtag)) {
        return 1;
    }
    if (tag == tp_atomic_load_u32(&rt->mbad_tag)) {
        return 0;
    }
    if (!tp_class_shape_ok(cls)) {
        goto bad;
    }
    for (i = 0; i < n; i++) {
        found = tp_own_attr(cls, names[i], &d);
        if (found < 0) {
            return -1;
        }
        Py_XDECREF(d);
        if (d != descrs[i]) {
            goto bad;
        }
    }
    tp_atomic_store_u32(&rt->mtag, tag);
    return 1;
bad:
    tp_atomic_store_u32(&rt->mbad_tag, tag);
    return 0;
}

/* CheckMethod: `type(obj) is cls` and `obj.m` finds the compiled method installed for it, for every
 * name in `names`. 1 = yes, 0 = no (deopt), -1 = error. Fast case: one type compare, one tag compare. */
static inline int tp_methods_current(PyObject *obj, PyObject *cls_obj, tp_class_rt *rt,
                                     const char *const *names, Py_ssize_t n, PyObject *const *descrs)
{
    PyTypeObject *cls = (PyTypeObject *)cls_obj;
    unsigned int mtag;
    if (cls == NULL || !Py_IS_TYPE(obj, cls)) {
        return 0;
    }
    mtag = tp_atomic_load_u32(&rt->mtag);
    if (mtag != 0 && tp_type_tag(cls) == mtag) {               /* mtag is 0 until tp_class_retag */
        return 1;
    }
    return tp_methods_refresh(cls, rt, names, n, descrs);
}

/* LOAD_GLOBAL of a class name, as an identity test: 1 = module_dict[name] is cls, 0 = it is not (or
 * the name is not a module global: the slow path then asks tp_global), -1 = error. With a dict
 * watcher on module_dict (`watched`), a 1 is remembered in rt->gepoch until tp_globals_epoch moves,
 * so the steady state is one compare; without one (no watcher id was free) every call looks up. */
static inline int tp_class_global_ok(PyObject *module_dict, PyObject *name, PyObject *cls,
                                     tp_class_rt *rt, int watched)
{
    PyObject *v = NULL;
    uint64_t epoch;
    int rc;
    if (cls == NULL) {
        return 0;
    }
    if (watched && tp_atomic_load_u64(&rt->gepoch) == tp_atomic_load_u64(&tp_globals_epoch)) {
        return 1;
    }
    /* The epoch is read and the dict looked up inside the dict's critical section. The watcher
     * runs BEFORE a change is stored and under the same lock, so either the change finished (the
     * lookup sees it) or it has not begun (its epoch move comes later and invalidates what is
     * remembered below). Without the lock a thread could read the epoch after the move but look up
     * before the store, and remember a stale binding as current for good. */
    Py_BEGIN_CRITICAL_SECTION(module_dict);
    epoch = tp_atomic_load_u64(&tp_globals_epoch);
    rc = PyDict_GetItemRef(module_dict, name, &v);     /* strong */
    Py_END_CRITICAL_SECTION();
    if (rc <= 0) {
        return rc;                                     /* 0 absent, -1 error */
    }
    rc = (v == cls);
    Py_DECREF(v);
    if (rc && watched) {
        tp_atomic_store_u64(&rt->gepoch, epoch);
    }
    return rc;
}

/* The entry globals of a function that holds lists (#390), read BEFORE the lists' critical section:
 * nothing may wait inside that section, and a dict read can (its lock-free path falls back to the
 * dict's critical section, dictobject.c _Py_dict_lookup_threadsafe `read_failed` and
 * ensure_shared_on_read; a wait detaches and suspends every section the thread holds). The n names
 * are looked up in module_dict (not in builtins) inside the dict's critical section, together with
 * tp_globals_epoch, so the values and *epoch belong to one moment: the watcher moves the epoch under
 * the same lock before a change is stored (as in tp_class_global_ok). The caller unboxes out[] (strong
 * references, NULL-filled on a non-zero return), takes the lists' section, copies in, and then
 * requires the epoch to be unchanged: no watched name changed since the read, so the values are still
 * current at that point, inside the lists' section. The names must be watched (tp_watch_names) and the
 * dict must be watched (watch_id1 > 0), else the caller deopts. Returns 0, 1 = deopt (a name is not a
 * module global: the interpreted function looks in builtins or raises NameError), -1 = error. */
static inline int tp_eg_snapshot(PyObject *module_dict, PyObject *const *names, Py_ssize_t n,
                                 PyObject **out, uint64_t *epoch)
{
    Py_ssize_t i;
    int rc = 0;
    for (i = 0; i < n; i++) {
        out[i] = NULL;
    }
    Py_BEGIN_CRITICAL_SECTION(module_dict);
    *epoch = __atomic_load_n(&tp_globals_epoch, __ATOMIC_ACQUIRE);
    /* the dict's own fallback section on the mutex we hold is skipped, not waited for
       (critical_section.c _PyCriticalSection_BeginSlow: the top-most section holds it) */
    for (i = 0; i < n && rc == 0; i++) {
        int found = PyDict_GetItemRef(module_dict, names[i], &out[i]);
        rc = found < 0 ? -1 : found == 0 ? 1 : 0;
    }
    Py_END_CRITICAL_SECTION();
    if (rc != 0) {
        for (i = 0; i < n; i++) {
            Py_CLEAR(out[i]);
        }
    }
    return rc;
}

/* After the copy-in, inside the lists' section: the epoch read by tp_eg_snapshot is still current. */
static inline int tp_eg_current(uint64_t epoch)
{
    return __atomic_load_n(&tp_globals_epoch, __ATOMIC_ACQUIRE) == epoch;
}

/* #414 (SPEC N-8 "Entry globals and later shared reads"; agent proposal, not confirmed): at the end of
 * a call that runs under the epoch, before its result or exception is returned. `epoch` was read by
 * tp_eg_snapshot (n may be 0: then it only reads the epoch, still inside the module dict's section, so
 * no store whose watcher already moved the epoch can still be pending: that store holds the same lock
 * until it is done). The acquire fence orders every read the call made before it (a slot, a list
 * element, a dict lookup) before the epoch load: if one of them saw a write that another thread made
 * after rebinding a watched global, the watcher's move, which came before that rebinding's store and so
 * before the write, is visible here. 1 = no watched global changed since the snapshot. The polls inside
 * such a call make the same comparison (tp_epoch_poll_slow, below), so a call that does not end still
 * leaves after a change. */
static inline int tp_eg_unchanged(uint64_t epoch)
{
#if defined(TP_MSVC_ATOMICS)
    tp_msvc_fence();
#else
    __atomic_thread_fence(__ATOMIC_ACQUIRE);
#endif
    return __atomic_load_n(&tp_globals_epoch, __ATOMIC_ACQUIRE) == epoch;
}

/* #414: a callee's entry global read at the Call inside a call that runs under the epoch: the module
 * dict only (the builtins dict is not watched for it). PyDict_GetItemRef: 1 found (*out strong),
 * 0 absent (the caller deopts: the interpreted function then looks in builtins or raises NameError),
 * -1 error. No lock: the epoch read in the dict's section before it covers this read (tp_eg_unchanged). */
static inline int tp_eg_read(PyObject *module_dict, PyObject *name, PyObject **out)
{
    return PyDict_GetItemRef(module_dict, name, out);
}

/* The body of a module's PyDict_WatchCallback: move tp_globals_epoch when `key` is one of the
 * NULL-terminated class `names` (an exact str compared by content), may equal one (any other key
 * type, a str subclass), or is NULL (cleared / cloned / deallocated). Never raises; returns 0. */
static inline int tp_globals_watch_event(PyDict_WatchEvent event, PyObject *key,
                                         const char *const *names)
{
    Py_ssize_t i;
    (void)event;
    if (key != NULL && PyUnicode_CheckExact(key)) {
#if PY_VERSION_HEX >= 0x030D0000
        for (i = 0; names[i] != NULL; i++) {
            if (PyUnicode_EqualToUTF8(key, names[i])) {
                if (PyUnicode_EqualToUTF8(key, "__builtins__")) {
                    tp_atomic_store_u32(&tp_gcache_off, 1);     /* the builtins dict we watch may be replaced */
                }
                tp_atomic_add_u64(&tp_globals_epoch, 1);
                return 0;
            }
        }
        return 0;
#else
        (void)i;
        (void)names;
#endif
    }
    tp_atomic_add_u64(&tp_globals_epoch, 1);
    return 0;
}

/* Watch module_dict with `cb` (a function calling tp_globals_watch_event). *id1 = watcher id + 1, or
 * 0 when no dict-watcher id is free (8 per interpreter, 2 reserved by CPython, shared with every
 * other extension) or PyDict_Watch failed: the caller then takes the conservative path (a dict
 * lookup per New). Never leaves an error set. */
static inline void tp_globals_watch(PyObject *module_dict, PyDict_WatchCallback cb, int *id1)
{
    int id;
    *id1 = 0;
    id = PyDict_AddWatcher(cb);
    if (id < 0) {
        PyErr_Clear();
        return;
    }
    if (PyDict_Watch(id, module_dict) < 0) {
        PyErr_Clear();
        if (PyDict_ClearWatcher(id) < 0) {
            PyErr_Clear();
        }
        return;
    }
    *id1 = id + 1;
}

/* Watch the builtins dict with the module's watcher (cached builtin reads, SPEC N-13). Returns 0, or -1
 * when it cannot be watched (no exception left): the caller then drops the watcher, so nothing is cached. */
static inline int tp_globals_watch_builtins(PyObject *builtins, int id1)
{
    if (id1 <= 0 || builtins == NULL) {
        return 0;
    }
    if (PyDict_Watch(id1 - 1, builtins) < 0) {
        PyErr_Clear();
        return -1;
    }
    return 0;
}

static inline void tp_globals_unwatch_builtins(PyObject *builtins, int id1)
{
    PyObject *exc;
    if (id1 <= 0 || builtins == NULL) {
        return;
    }
    exc = PyErr_GetRaisedException();
    if (PyDict_Unwatch(id1 - 1, builtins) < 0) {
        PyErr_Clear();
    }
    PyErr_SetRaisedException(exc);
}

/* Undo tp_globals_watch (module clear / free): unwatch module_dict (if still there) and release the
 * watcher id. Idempotent; keeps any exception that was already set. */
static inline void tp_globals_unwatch(PyObject *module_dict, int *id1)
{
    PyObject *exc;
    if (*id1 <= 0) {
        return;
    }
    exc = PyErr_GetRaisedException();
    if (module_dict != NULL && PyDict_Unwatch(*id1 - 1, module_dict) < 0) {
        PyErr_Clear();
    }
    if (PyDict_ClearWatcher(*id1 - 1) < 0) {
        PyErr_Clear();
    }
    *id1 = 0;
    PyErr_SetRaisedException(exc);
}

/* obj.field of a proved-exact instance: a new reference, or CPython's AttributeError for an unset
 * slot ("'C' object has no attribute 'f'"). */
static inline PyObject *tp_field_get(PyObject *obj, PyMemberDef *m)
{
    return PyMember_GetOne((const char *)obj, m);
}

/* obj.field = v: the slot takes its own reference to v and releases the old one. 0 or -1. */
static inline int tp_field_set(PyObject *obj, PyMemberDef *m, PyObject *v)
{
    return PyMember_SetOne((char *)obj, m, v);
}

/* The slow path of FieldSet: STORE_ATTR (PyObject_SetAttr). 0 or -1. */
static inline int tp_setattr(PyObject *obj, PyObject *name, PyObject *v)
{
    return PyObject_SetAttr(obj, name, v);
}

/* The observable result of a trivial __init__: allocate with cls's tp_alloc and set slots[i] to
 * values[i] (new references; the caller keeps its own). NULL with the error set on failure; the
 * half-built object is released (its unset slots are NULL, which dealloc handles).
 *
 * Issue #125: each slot is filled by a release store of a new reference, which is what
 * PyMember_SetOne does for a Py_T_OBJECT_EX slot (FT_ATOMIC_STORE_PTR_RELEASE of Py_XNewRef(v)
 * under the object's critical section, then Py_XDECREF of the old value), minus the critical section
 * and the old value. Why that is the same result:
 *  - every slot was checked at capture (tp_class_capture): Py_T_OBJECT_EX, writable, offset inside
 *    tp_basicsize; so SetOne's READONLY and type dispatch are decided already;
 *  - tp_alloc zeroed the object, so the old value is NULL and there is nothing to release;
 *  - nothing between tp_alloc and the last store can reach a safepoint (no call that detaches the
 *    thread state, no eval-breaker check), so no stop-the-world (gc.get_objects, gc.get_referrers)
 *    can hand the object to another thread before it is filled. The critical section, which could
 *    detach when contended, protected nothing here. A reader that did find it (none can) would see
 *    NULL or the stored value, as with SetOne's release store.
 * A NULL value (the generator never passes one) keeps SetOne's result: AttributeError for deleting
 * an unset Py_T_OBJECT_EX slot. */
static inline PyObject *tp_new_fixed(PyTypeObject *cls, PyMemberDef *const *slots,
                                     PyObject *const *values, Py_ssize_t n)
{
    Py_ssize_t i;
    PyObject *obj = cls->tp_alloc(cls, 0);

    if (obj == NULL) {
        return NULL;
    }
    for (i = 0; i < n; i++) {
        if (values[i] == NULL) {
            PyErr_SetString(PyExc_AttributeError, slots[i]->name);
            Py_DECREF(obj);
            return NULL;
        }
        __atomic_store_n((PyObject **)((char *)obj + slots[i]->offset), Py_NewRef(values[i]),
                         __ATOMIC_RELEASE);
    }
    return obj;
}

/* tp_new_fixed with the caller's references moved into the slots (#125, design 4.3.4 "참조 옮기기"):
 * on success the object owns values[i] (the caller drops its pointers without releasing them); on
 * failure nothing was taken and the caller still owns every values[i].
 *
 * Same stores, same object, same allocation as tp_new_fixed; what is gone is a Py_NewRef of each
 * value here and the caller's Py_CLEAR of its temporary right after, a +1/-1 pair on the same object
 * with nothing in between that can run code or reach a safepoint. Every reference count another
 * thread can read during the call is one it could read with the pair (outside the pair's window), so
 * no observation tells the two apart; the count after the call is the same. On failure the slots
 * already written are emptied again before the half-built object is released, so its dealloc drops
 * no reference the caller still owns.
 * TP_MOVED_REF is the single mutation point: test_alloc_preserving.py builds with -DTP_MUTANT_COPY_MOVED,
 * which defines it as Py_NewRef (a copy instead of a move), leaks one reference per slot and must fail. */
#ifndef TP_MOVED_REF
#ifdef TP_MUTANT_COPY_MOVED   /* the mutation: a copy instead of a move (an object-like switch, as cl.exe
                                * cannot define a function-like macro on its command line) */
#define TP_MOVED_REF(v) Py_NewRef(v)
#else
#define TP_MOVED_REF(v) (v)
#endif
#endif
static inline PyObject *tp_new_fixed_move(PyTypeObject *cls, PyMemberDef *const *slots,
                                          PyObject *const *values, Py_ssize_t n)
{
    Py_ssize_t i, j;
    PyObject *obj = cls->tp_alloc(cls, 0);

    if (obj == NULL) {
        return NULL;
    }
    for (i = 0; i < n; i++) {
        if (values[i] == NULL) {
            for (j = 0; j < i; j++) {       /* give the moved references back to the caller */
                *(PyObject **)((char *)obj + slots[j]->offset) = NULL;
            }
            PyErr_SetString(PyExc_AttributeError, slots[i]->name);
            Py_DECREF(obj);
            return NULL;
        }
        __atomic_store_n((PyObject **)((char *)obj + slots[i]->offset), TP_MOVED_REF(values[i]),
                         __ATOMIC_RELEASE);
    }
    return obj;
}

/* type(obj) is cls */
static inline int tp_is_exact(PyObject *obj, PyTypeObject *cls)
{
    return Py_IS_TYPE(obj, cls);
}

/* #670: questions about an object that is exactly a str (ir.StrQuery). 0, or 1: deopt (another type, or
 * a `len` that is not the interpreter's own). All operands are borrowed; no user code runs. */
static inline int tp__is_builtin_len(PyObject *fn)
{
    if (!PyCFunction_CheckExact(fn)) return 0;
    PyObject *self = PyCFunction_GET_SELF(fn);
    return strcmp(((PyCFunctionObject *)fn)->m_ml->ml_name, "len") == 0 && self != NULL
           && PyModule_CheckExact(self) && PyModule_GetDef(self) != NULL
           && strcmp(PyModule_GetDef(self)->m_name, "builtins") == 0;
}

static inline int tp_str_len(PyObject *fn, PyObject *s, int64_t *out)
{
    if (!PyUnicode_CheckExact(s) || !tp__is_builtin_len(fn)) return 1;
    *out = (int64_t)PyUnicode_GET_LENGTH(s);
    return 0;
}

/* len(s.split()): the runs of characters str.split() keeps, without making them */
static inline int tp_str_words(PyObject *fn, PyObject *s, int64_t *out)
{
    if (!PyUnicode_CheckExact(s) || !tp__is_builtin_len(fn)) return 1;
    const Py_ssize_t n = PyUnicode_GET_LENGTH(s);
    const int kind = PyUnicode_KIND(s);
    const void *data = PyUnicode_DATA(s);
    int64_t words = 0;
    int in_word = 0;
    for (Py_ssize_t i = 0; i < n; i++) {
        const int space = Py_UNICODE_ISSPACE(PyUnicode_READ(kind, data, i));
        words += !space && !in_word;
        in_word = !space;
    }
    *out = words;
    return 0;
}

/* len(words): 1 (deopt) when `list` is not exactly a list */
static inline int tp_str_items(PyObject *fn, PyObject *list, int64_t *out)
{
    if (!PyList_CheckExact(list) || !tp__is_builtin_len(fn)) return 1;
    *out = (int64_t)PyList_Size(list);
    return 0;
}

/* s.split(): a new list */
static inline int tp_str_split(PyObject *s, PyObject **out)
{
    if (!PyUnicode_CheckExact(s)) return 1;
    *out = PyUnicode_Split(s, NULL, -1);
    return *out == NULL ? -1 : 0;
}

/* The two reads of a `for` over a list: its current length, and an item (a new reference) */
static inline int tp_list_size(PyObject *list, int64_t *out)
{
    if (!PyList_CheckExact(list)) return 1;
    *out = (int64_t)PyList_Size(list);
    return 0;
}

static inline int tp_list_item(PyObject *list, int64_t i, PyObject **out)
{
    if (!PyList_CheckExact(list)) return 1;
    *out = PyList_GetItemRef(list, (Py_ssize_t)i);
    if (*out != NULL) return 0;
    if (!PyErr_ExceptionMatches(PyExc_IndexError)) return -1;
    PyErr_Clear();                      /* shrunk since the length was read: the interpreter decides */
    return 1;
}

static inline int tp__str_tail(PyObject *s, PyObject *text, int end, int *out)
{
    if (!PyUnicode_CheckExact(s)) return 1;
    const Py_ssize_t r = PyUnicode_Tailmatch(s, text, 0, PY_SSIZE_T_MAX, end ? 1 : -1);
    if (r < 0) return -1;
    *out = r != 0;
    return 0;
}

static inline int tp_str_startswith(PyObject *s, PyObject *text, int *out) { return tp__str_tail(s, text, 0, out); }
static inline int tp_str_endswith(PyObject *s, PyObject *text, int *out) { return tp__str_tail(s, text, 1, out); }

/* The exact-type guard of the `self` of a compiled method (wrapper and impl). A single definition so
 * a test can show that it matters (a header where it is always true is caught). */
#define TP_SELF_EXACT(o, cls) tp_is_exact(o, cls)

/* ------------------------------------------------------------------------------------------
 * Call depth (issue #57): compiled frames have no Python frame, so a recursion made of them would
 * neither raise RecursionError nor stop before the C stack ends. tp_enter_call / tp_leave_call
 * bracket every compiled impl function. See API.md "Call depth".
 * ------------------------------------------------------------------------------------------ */
typedef struct {
    Py_ssize_t count;       /* compiled frames in flight on this thread (this module) */
    PyObject *frame;        /* strong ref: the top Python frame when `pydepth` was measured */
    Py_ssize_t pydepth;     /* Python frames below and including `frame` */
    Py_ssize_t seg;         /* Python depth of the current segment, -1 until measured (tp_seg_depth) */
} tp_depth_state;

#ifndef TP_POLL_INTERVAL
#define TP_POLL_INTERVAL 4096
#endif

/* All per-thread state of the compiled code in ONE thread-local, so a compiled call looks its address
 * up once (tp_tls_get, in the wrapper) and passes the pointer down (#125). */
/* A local array as a new list, for an OSR-style exit (#152): a local array never escapes, so the
 * continuation gets a fresh list with the same elements. NULL with an exception on failure. */
static inline PyObject *tp_list_from_f64(const double *d, Py_ssize_t n)
{
    PyObject *l = PyList_New(n);
    Py_ssize_t i;
    if (l == NULL) {
        return NULL;
    }
    for (i = 0; i < n; i++) {
        PyObject *v = PyFloat_FromDouble(d[i]);
        if (v == NULL) {
            Py_DECREF(l);
            return NULL;
        }
        PyList_SET_ITEM(l, i, v);
    }
    return l;
}

static inline PyObject *tp_list_from_i64(const int64_t *d, Py_ssize_t n)
{
    PyObject *l = PyList_New(n);
    Py_ssize_t i;
    if (l == NULL) {
        return NULL;
    }
    for (i = 0; i < n; i++) {
        PyObject *v = PyLong_FromLongLong((long long)d[i]);
        if (v == NULL) {
            Py_DECREF(l);
            return NULL;
        }
        PyList_SET_ITEM(l, i, v);
    }
    return l;
}

/* OSR-style exit (#152, SPEC N-8). A snapshot-holding function's wrapper fills one of these on its own
 * stack and points tp_tls.osr at it right before calling its impl; the impl takes it at entry and sets
 * tp_tls.osr back to NULL, so only that one call (not an internal callee, not a recursive call) polls
 * with these lists. `lock` and `lists` are the wrapper's: the impl ends and re-takes the critical
 * section around each poll. `result` is set (strong) when the impl left for the continuation and
 * returned 2; the wrapper then returns it, with its write-back already done. */
typedef struct tp_osr {
    tp_cs *lock;                    /* the wrapper's critical section, or NULL (no list parameter) */
    PyObject *lists[2];             /* the list arguments in critical-section order (borrowed), or NULL */
    PyObject *result;               /* strong, after an exit: what the continuation returned */
} tp_osr;

typedef struct {
    tp_depth_state depth;           /* compiled frames in flight (see above) */
    int poll_countdown;             /* eval-breaker poll countdown (#141) */
    Py_ssize_t snapshot_depth;      /* snapshot-holding functions in flight (#141) */
    tp_osr *osr;                    /* the OSR context for the impl about to be entered (#152), or NULL */
    /* #414 polls (tp_epoch_poll_slow): the epoch E0 of the epoch-checked call this thread runs inside, 0
     * outside every one. Written only by the frame that enters such a call (wrapper or impure Call site:
     * saved, set, restored after the impl) and set to 0 around the impl of any other wrapper whose call
     * tree reaches a member of an epoch tree, and around the breaker call of a poll. */
    uint64_t tree_epoch;
    int poll_raised;                /* #414: a poll of that call raised (its handler's exception); same owner */
    /* tp_traced's cache (SPEC N-14), this thread's own: the monitoring version it last checked, whether a tool
     * listened at that version, and the PyMonitoringState PyMonitoring_EnterScope writes. One cache shared by
     * every thread was a data race under free-threading: two checks that ended together could leave the newer
     * version with the older answer, kept until the version moved again. */
    uint64_t mon_ver;
    int mon_on;
    PyMonitoringState mon_state[1];
} tp_tls;

static TP_THREAD_LOCAL tp_tls tp_tls_v = {{0, NULL, 0, -1}, TP_POLL_INTERVAL, 0, NULL, 0, 0, 0, 0, {{0}}};

static inline tp_tls *tp_tls_get(void)
{
    return &tp_tls_v;
}

#ifdef TP_TRACE_DEPTH
/* Test builds only (-DTP_TRACE_DEPTH): how many times tp_python_depth read the top frame. */
static Py_ssize_t tp_trace_frame_reads_count = 0;
#define TP_TRACE_FRAME_READ() (tp_trace_frame_reads_count++)
#else
#define TP_TRACE_FRAME_READ() ((void)0)
#endif

/* Python frame depth of the running thread: public API only. The walk is O(depth), so it is cached
 * by the identity of a frame. Only a measurement with no compiled frame in flight (`count == 0`: the
 * first check of the outermost compiled call) stores the cache: its top frame is below every compiled
 * frame, so it outlives the cache, which tp_leave_call / tp_depth_done drop when `count` is 0 again,
 * and holding it never makes a frame object outlive its frame. A measurement with compiled frames in
 * flight (a nested compiled call from a callback g) walks from the top down to the cached frame and
 * stores nothing: caching g's frame object would keep it alive after g returned, and then the frame
 * object takes g's locals (`take_ownership`, Python/frame.c) and they die late (#125, design 4.3.3b,
 * difference (2), fixed). The walk stops at the cached frame, so its length is the Python frames above
 * the outermost compiled call, not the whole stack; with no cached frame it walks to the bottom.
 * One exception to "no compiled frame in flight" (review of #508, F2): an exit of the outermost counted
 * frame to its continuation (#426) lowers `count` to 0 around the continuation call, so a compiled call
 * made from the continuation caches the continuation's frame; `tp_depth_py_end(-1)` and the frame's own
 * `tp_leave_call` drop it right after the continuation returns, with no Python code in between, so that
 * frame object outlives its frame only by that epilogue (as on develop before #125). */
static inline Py_ssize_t tp_python_depth(PyThreadState *ts, tp_tls *t)
{
    TP_TRACE_FRAME_READ();
    PyFrameObject *top = PyThreadState_GetFrame(ts);    /* new ref or NULL */
    if (top == NULL) {
        return 0;
    }
    if (t->depth.frame == (PyObject *)top) {
        Py_DECREF(top);
        return t->depth.pydepth;
    }
    int outermost = t->depth.count == 0;
    PyObject *anchor = outermost ? NULL : t->depth.frame;
    Py_ssize_t depth = 0;
    PyFrameObject *cur = top;
    if (outermost) {
        Py_INCREF(cur);                     /* the reference from GetFrame goes to the cache */
    }
    while (cur != NULL) {
        if ((PyObject *)cur == anchor) {
            depth += t->depth.pydepth;
            Py_DECREF(cur);
            break;
        }
        depth++;
        PyFrameObject *back = PyFrame_GetBack(cur);
        Py_DECREF(cur);
        cur = back;
    }
    if (outermost) {
        PyObject *old = t->depth.frame;
        t->depth.frame = (PyObject *)top;
        t->depth.pydepth = depth;
        Py_XDECREF(old);
    }
    return depth;
}

/* Segments (#125, design 4.3.3b, agent proposal, not confirmed). A segment is one impl call made
 * by its wrapper, up to the return of any wrapper of this module called inside it. Within a
 * segment the Python frames below the compiled frames do not change: whatever Python code runs in
 * between (a callback, a __del__, a signal handler, a redo) pushes frames and pops every one of them
 * before it returns to C, and the frames below cannot return while C above them runs. So the first
 * depth check of a segment measures (tp_python_depth: one PyThreadState_GetFrame, and the walk when
 * the top frame changed) and every later check reuses `seg`: exactly the value tp_python_depth would
 * return there, with the frame cache in exactly the state it would leave. The wrapper resets `seg`
 * right before its impl call (a nested wrapper must not take the outer segment's depth) and right
 * after it (the outer segment then measures again at its next check, where it measured before
 * segments existed). Not moved, per frame as before: Py_GetRecursionLimit (a __del__ or a callback can call
 * sys.setrecursionlimit between two frames) and Py_EnterRecursiveCall (the C-stack guard compares
 * this frame's stack address). Thread-local like `count`; both assume calls nest in LIFO order on a
 * thread's C stack. */
static inline Py_ssize_t tp_seg_depth(PyThreadState *ts, tp_tls *t)
{
    if (t->depth.seg < 0) {
        t->depth.seg = tp_python_depth(ts, t);
    }
    return t->depth.seg;
}

static inline void tp_depth_seg_begin(tp_tls *t) { t->depth.seg = -1; }
static inline void tp_depth_seg_end(tp_tls *t) { t->depth.seg = -1; }

/* A refused entry counts nothing, so no tp_leave_call follows it: the outermost one (count 0) drops the
 * frame its check cached, which would otherwise keep the caller's frame object (and, after the caller
 * returns, its locals) alive until a later compiled call on this thread (#125). The caller is still
 * running, so this decref frees nothing. */
static inline void tp_enter_failed(tp_tls *t)
{
    if (t->depth.count == 0) {
        Py_CLEAR(t->depth.frame);
    }
}

static inline int tp_enter_call(PyThreadState *ts, tp_tls *t)
{
    if (tp_seg_depth(ts, t) + t->depth.count + 1 > Py_GetRecursionLimit()) {
        PyErr_SetString(PyExc_RecursionError, "maximum recursion depth exceeded");
        tp_enter_failed(t);
        return -1;
    }
    if (Py_EnterRecursiveCall(" in compiled code")) {
        tp_enter_failed(t);
        return -1;
    }
    t->depth.count++;
    return 0;
}

static inline void tp_leave_call(tp_tls *t)
{
    Py_LeaveRecursiveCall();
    if (--t->depth.count == 0) {
        Py_CLEAR(t->depth.frame);
    }
}

/* Fast entry (issue #147). A *bounded* compiled function (cgen: no call cycle, bounded callees, no
 * node that can run Python code) has a call tree of at most k compiled frames, k known at build time.
 * `tp_depth_room(k)` is true exactly when tp_enter_call would accept all k nested frames, the same
 * comparison with the deepest frame's count (depth + count + k <= limit); then the whole tree runs
 * through its uncounted twins (`tp_fimpl_*`: no tp_enter_call, no tp_leave_call), which the C
 * compiler can inline. When it is false the caller takes the counted path, so RecursionError is raised
 * at exactly the call where it is raised without the fast entry, never earlier.
 *
 * Skipping Py_EnterRecursiveCall on the fast path is safe because the tree is bounded: at most k
 * small compiled frames (no recursion, no Python callbacks except at the two points below), so they
 * use a bounded amount of C stack on top of the entry's.
 *
 * The frames of a fast tree are not in `tp_depth.count`. A bounded tree runs Python code at exactly
 * two points: a `redo` Call (the interpreted original) and the eval-breaker poll in a loop (signal
 * handler, finalizer, another compiled call). Around each, the twin brackets the code with
 * tp_depth_py_begin(tp_fd) / tp_depth_py_end(tp_fd), `tp_fd` being the tree's active frames (itself
 * included), so the count is exactly what the counted path would have there: Python frames and
 * compiled calls started from it see the true depth. */
static inline int tp_depth_room(PyThreadState *ts, tp_tls *t, Py_ssize_t k)
{
    return tp_seg_depth(ts, t) + t->depth.count + k <= Py_GetRecursionLimit();
}

/* After a fast tree: tp_python_depth may have cached the top frame (a strong reference) and, with
 * no counted frame in flight, nothing else would drop it, as tp_leave_call does at count 0. */
static inline void tp_depth_done(tp_tls *t)
{
    if (t->depth.count == 0) {
        Py_CLEAR(t->depth.frame);
    }
}

/* Around a point of a fast tree that can run Python code: the count includes the tree's `fd` active
 * frames. begin/end are balanced. end also drops the cached top frame when no compiled frame is
 * counted any more (the code in between may have cached another frame, as tp_leave_call would). */
/* `fd` is -1 at an exit of a counted frame to its continuation (#426): the continuation's Python frame
 * stands for that frame, so it leaves the count for the call and returns to it after (the count never
 * goes below 0: the frame itself was counted by tp_enter_call). */
static inline void tp_depth_py_begin(tp_tls *t, int fd)
{
    t->depth.count += fd;
}

static inline void tp_depth_py_end(tp_tls *t, int fd)
{
    t->depth.count -= fd;
    tp_depth_done(t);
}

#ifdef TP_TRACE_FAST
/* Test builds only (-DTP_TRACE_FAST): how many entries took the fast path. */
static Py_ssize_t tp_trace_fast_hits_count = 0;
static inline void tp_trace_fast_hit(void) { tp_trace_fast_hits_count++; }
static PyObject *tp_trace_fast_hits(PyObject *tp_module, PyObject *tp_unused)
{
    (void)tp_module; (void)tp_unused;
    return PyLong_FromSsize_t(tp_trace_fast_hits_count);
}
#else
static inline void tp_trace_fast_hit(void) {}
#endif

#ifdef TP_TRACE_DEPTH
/* Test builds only: `__tp_trace_frame_reads__()`, installed by the exec slot. */
static PyObject *tp_trace_frame_reads(PyObject *tp_module, PyObject *tp_unused)
{
    (void)tp_module; (void)tp_unused;
    return PyLong_FromSsize_t(tp_trace_frame_reads_count);
}
static PyMethodDef tp_trace_frame_reads_def = {"__tp_trace_frame_reads__", tp_trace_frame_reads, METH_NOARGS, NULL};
#endif

/* ------------------------------------------------------------------------------------------
 * Eval breaker (issue #141). The interpreter checks between bytecodes for signals, pending calls,
 * GIL drop requests, async exceptions and scheduled collections; compiled code has no bytecodes.
 * So at the top of every loop iteration and at every impl entry `tp_poll` counts down a module
 * counter (one decrement under the GIL), and every TP_POLL_INTERVAL polls `tp_poll_slow` calls a
 * Python no-op (`lambda: None`, made by the module's exec slot). Its RESUME runs CPython's own
 * eval-breaker handling, so everything the interpreter would do there happens, the same way
 * (forced GIL switching to a waiting thread, KeyboardInterrupt, gc). Public API only.
 *
 * Signal handlers, pending calls and other threads are user code that may change lists and
 * globals. A function holding an array copy-in or an entry-globals snapshot runs no user code while
 * it holds them (ir.ArrayParam, ir.Function.entry_globals): while one is active
 * (`tp_snapshot_depth > 0`, counted at its entry and exit) the slow path does nothing and the event
 * stays pending. Its own polls (#152, #335) first write the arrays back and lower the depth, so the
 * handler runs there with the lists up to date, and the function copies them in again after.
 *
 * Epoch-checked calls (#414; leader decision 2026-11-15: postponing signals and stop-the-world requests
 * until such a call returns is not accepted; the means below are an agent proposal, not owner-confirmed).
 * A pure function that runs under the dict-watcher epoch is not a snapshot holder for its entry globals:
 * every poll in its call tree is tp_epoch_poll (impl entry) or tp_epoch_poll_slow (loop tops, once per
 * TP_POLL_INTERVAL iterations), which runs the breaker as tp_poll_slow does and then, when this thread is
 * inside an epoch-checked call (tp_tls.tree_epoch != 0), compares the epoch with that call's E0: moved,
 * it returns 1 and the call deopts (it is pure: redone interpreted from the start; a handler that already
 * ran is as if it had run before the call's first bytecode), so a loop that exits on a global a handler or
 * another thread rebinds ends. An exception the breaker raised sets tp_tls.poll_raised; the entering
 * frame keeps that exception even when the epoch moved (the interpreter could raise it at that point),
 * while an exception of the call's own computation after a change is still cleared and redone.
 * ------------------------------------------------------------------------------------------ */
#ifndef TP_POLL_INTERVAL
#define TP_POLL_INTERVAL 4096
#endif

/* Per thread (#159): a shared counter would make threads poll for each other and, worse, let one
 * thread's snapshot-holding function suppress another thread's polls. */

/* Kept out of line and marked cold: inlined into every loop body it bloated short inner loops
 * (fannkuch paid ~11% with it inline). */
#if defined(__GNUC__) || defined(__clang__)
#define TP_COLD __attribute__((noinline, cold, unused))
#define TP_UNLIKELY(x) __builtin_expect(!!(x), 0)
#else
#if defined(_MSC_VER)
#define TP_COLD __declspec(noinline)
#else
#define TP_COLD
#endif
#define TP_UNLIKELY(x) (x)
#endif

static TP_COLD int tp_poll_slow(tp_tls *t, PyObject *breaker)
{
    PyObject *r;
    t->poll_countdown = TP_POLL_INTERVAL;
    if (t->snapshot_depth > 0 || breaker == NULL) {
        return 0;
    }
    r = PyObject_CallNoArgs(breaker);
    if (r == NULL) {
        return -1;
    }
    Py_DECREF(r);
    return 0;
}

/* A loop's poll countdown (a local of the impl, kept in a register): 1 when the slow path is due,
 * which also resets the countdown. Inline, with the rare case marked unlikely. */
static inline int tp_pc_tick(int *pc)
{
    if (TP_UNLIKELY(--*pc == 0)) {
        *pc = TP_POLL_INTERVAL;
        return 1;
    }
    return 0;
}

/* 0 = continue, -1 = exception set (e.g. KeyboardInterrupt from a signal handler). */
static inline int tp_poll(tp_tls *t, PyObject *breaker)
{
    if (!TP_UNLIKELY(--t->poll_countdown <= 0)) {
        return 0;
    }
    return tp_poll_slow(t, breaker);
}

/* #414: the slow poll of a function that is a member of an epoch tree (cgen `_FnGen.tree`; agent
 * proposal, not owner-confirmed). Outside an epoch-checked call (tree_epoch 0) it is tp_poll_slow. Inside
 * one: the breaker runs with tree_epoch set to 0 (what a handler runs, a compiled call included, is not
 * part of this call), then tree_epoch is restored; an exception it raised marks poll_raised and returns
 * -1; else the epoch is compared with E0 (tp_eg_unchanged: an acquire fence, then the load), and a move
 * returns 1, the caller's deopt. Cold: once per TP_POLL_INTERVAL iterations, so the comparison costs
 * nothing in the per-iteration path. 0 = continue, -1 = exception set, 1 = deopt. */
static TP_COLD int tp_epoch_poll_slow(tp_tls *t, PyObject *breaker)
{
    uint64_t e = t->tree_epoch;
    int rc;
    if (e == 0) {
        return tp_poll_slow(t, breaker);
    }
    t->tree_epoch = 0;
    rc = tp_poll_slow(t, breaker);
    t->tree_epoch = e;
    if (rc != 0) {
        t->poll_raised = 1;
        return -1;
    }
    return tp_eg_unchanged(e) ? 0 : 1;
}

/* #414: tp_poll of an epoch-tree member (its impl entry): the countdown, then tp_epoch_poll_slow. */
static inline int tp_epoch_poll(tp_tls *t, PyObject *breaker)
{
    if (!TP_UNLIKELY(--t->poll_countdown <= 0)) {
        return 0;
    }
    return tp_epoch_poll_slow(t, breaker);
}

/* #414: the loop poll of a snapshot holder inside an epoch tree (a pure function holding a buffer, which
 * runs no user code, #149): no breaker, only the comparison, so its loop still ends when the epoch moved.
 * 1 = moved (the caller's deopt). Cold, once per TP_POLL_INTERVAL iterations. */
static TP_COLD int tp_epoch_moved(tp_tls *t)
{
    return t->tree_epoch != 0 && !tp_eg_unchanged(t->tree_epoch);
}

/* Tracing, profiling and monitoring (issue #142, SPEC N-14). A compiled function has no Python
 * frame, so it emits no settrace / setprofile / sys.monitoring events. At entry (and before a
 * direct call of a compiled callee from an impure caller) `tp_traced` says whether any of them is
 * active, and then the interpreted original runs instead, so the events are CPython's own.
 *
 * "Active" = this thread has a trace or profile function (public PyThreadState members), or any
 * sys.monitoring tool (ids 0..5) has a global event. Global monitoring events are read with the
 * public PyMonitoring_EnterScope, which updates a version number that changes whenever the global
 * events change and returns at once when it did not; the answer is recomputed in Python
 * (`sys.monitoring.get_events`) only when the version moved. The entry check is thus one call that
 * compares two integers plus a few loads and a branch. Local events (set_local_events, used by pdb
 * 3.14+ and debugpy for breakpoints) do not move that version, so they are read from the ORIGINAL
 * function's code object: PyCodeObject._co_monitoring (a public member in cpython/code.h) points to
 * a _PyCoMonitoringData (internal header), whose first member `local_monitors` is 16 bytes, one
 * tool mask per event. Any non-zero byte means a tool listens on that code object. That layout is
 * mirrored below for CPython 3.14 and 3.15 only; any other version stops the build with a named #error. A
 * tracer enabled by another thread during an entry is a benign race.
 * A monitoring tool turned on while a compiled function runs sees that function from its next call
 * on (SPEC N-14, known difference). */
static const uint8_t tp_mon_event[1] = {PY_MONITORING_EVENT_PY_START};

#if PY_VERSION_HEX >= 0x030F0000 && PY_VERSION_HEX < 0x03100000
#define TP_LOCAL_EVENTS 16      /* 3.15: _PY_MONITORING_UNGROUPED_EVENTS */
#elif PY_VERSION_HEX >= 0x030E0000 && PY_VERSION_HEX < 0x030F0000
#define TP_LOCAL_EVENTS 11      /* 3.14: _PY_MONITORING_LOCAL_EVENTS */
#else
#error "typedpython: tp_traced reads the CPython 3.14/3.15 _co_monitoring layout"
#endif
/* The head of _PyCoMonitoringData (Include/internal/pycore_instruments.h): the local_monitors table,
 * one tool mask per local event. 3.14 and 3.15 only; the build target is 3.15t, 3.14 is the embedded
 * runtime that test_cgen compiles against. */
typedef struct { uint8_t tools[TP_LOCAL_EVENTS]; } tp_co_local_monitors;

static TP_COLD int tp_mon_scan(PyObject *module)
{
    int on = 1;     /* anything unexpected: the interpreter, which is always correct */
    PyObject *exc = PyErr_GetRaisedException();
    /* not an import: PyImport_ImportModule calls builtins.__import__, which a program can replace and count */
    PyObject *mon = Py_XNewRef(PySys_GetObject("monitoring"));
    (void)module;
    if (mon != NULL) {
        on = 0;
        for (int tool = 0; tool < 6 && !on; tool++) {
            PyObject *r = PyObject_CallMethod(mon, "get_events", "i", tool);
            if (r == NULL || PyLong_AsLong(r) != 0) {
                on = 1;
            }
            Py_XDECREF(r);
        }
    }
    Py_XDECREF(mon);
    PyErr_Clear();
    PyErr_SetRaisedException(exc);
    return on;
}

/* 1 = a tool listens on `code` itself (a local event: a breakpoint). */
static inline int tp_code_monitored(const PyCodeObject *code)
{
    const tp_co_local_monitors *lm = (const tp_co_local_monitors *)code->_co_monitoring;
    uint8_t any = 0;
    if (lm == NULL) {
        return 0;
    }
    for (int i = 0; i < TP_LOCAL_EVENTS; i++) {
        any |= lm->tools[i];
    }
    return TP_UNLIKELY(any != 0);
}

/* The same for the `n` functions a call reaches without another check of its own (`tree`: their places in
 * `codes`): the direct callees of a function that runs no user code, and theirs (#708). */
static inline int tp_tree_monitored(PyObject *const *codes, const unsigned short *tree, int n)
{
    for (int i = 0; i < n; i++) {
        const PyCodeObject *code = (const PyCodeObject *)codes[tree[i]];
        if (TP_UNLIKELY(code == NULL || (code->_co_monitoring != NULL && tp_code_monitored(code)))) {
            return 1;
        }
    }
    return 0;
}

static inline int tp_traced(PyObject *module, PyThreadState *ts, tp_tls *t, PyCodeObject *code)
{
    uint64_t v = t->mon_ver;
    /* sys.settrace / sys.setprofile (and PyEval_SetTrace / SetProfile): per thread, as in CPython.
     * c_tracefunc / c_profilefunc are public members of PyThreadState (cpython/pystate.h; coverage's
     * C tracer and Cython read them), the only internal-looking read here. */
    if (TP_UNLIKELY(ts->c_tracefunc != NULL || ts->c_profilefunc != NULL)) {
        return 1;
    }
    PyMonitoring_EnterScope(t->mon_state, &v, tp_mon_event, 1);
    if (TP_UNLIKELY(v != t->mon_ver)) {
        t->mon_on = tp_mon_scan(module);
        t->mon_ver = v;
    }
    if (TP_UNLIKELY(t->mon_on || code == NULL)) {
        return 1;
    }
    return tp_code_monitored(code);
}

/* ---- Parallel regions (SPEC N-15, #151, #277; runtime/API.md "Parallel regions") ------------------
 * A generated `ForRange` the verifier marked `par` hands its trip count to `tp_par_run`, which splits
 * it into contiguous chunks and runs them on per-region C threads, joined before it returns. The
 * chunk function touches no Python object and calls no Python API (the verifier proves the body is
 * F64 arithmetic on raw arrays), so the workers need no thread state. The calling thread keeps its
 * attached thread state, its critical section and its place in the call: it runs the first chunk
 * itself. A thread that cannot be created is not an error: its chunk runs on the calling thread.
 * Without pthreads (TP_NO_THREADS, wasm) tp_par_threads() is 1 and the region is dead code. */
#ifndef TP_PAR_MIN_WORK
/* Units are "weighted loop iterations" (trip count times the loop's node count `ParInfo.weight`).
 * Measured 2026-12-13 on the Mac mini (8 cores, alone; #278, design/typedpython-parallel-loops.md 8.3,
 * benchmarks/typedpython/results/2026-12-13-par-threshold-macmini.json): the largest crossover of the
 * three loop shapes that run on threads, a local-array map loop of weight 39 at 131072 iterations.
 * (65536 before, a placeholder that started threads 78 times below that crossover.) */
#define TP_PAR_MIN_WORK 5111808
#endif
#ifndef TP_PAR_MAX_THREADS
/* Default cap; TYPEDPYTHON_THREADS overrides, up to TP_PAR_HARD_CAP. Same measurement: the local-array
 * loop gains nothing from 4 to 8 threads (2.59x, 2.58x) and the reductions nothing past 2. (8 before.) */
#ifdef __ANDROID__
/* Android: one thread unless TYPEDPYTHON_THREADS says otherwise. Inside a foreground app on a Flip4 the
 * threads lost up to 45 % where TP_PAR_MIN_WORK starts them and gained at most 9 % (one device, one run;
 * design 8.4, results/2026-12-13-par-threshold-android-arm64-app.json). */
#define TP_PAR_MAX_THREADS 1
#else
#define TP_PAR_MAX_THREADS 4
#endif
#endif
#define TP_PAR_HARD_CAP 64
#ifndef TP_PAR_MIN_CHUNK                /* overridable like TP_PAR_MIN_WORK: benchmarks/typedpython/par_threshold.py (#278) */
#define TP_PAR_MIN_CHUNK 16384u     /* fewest iterations worth a thread of their own: the measured crossover / 8 threads (#278; 1024 before) */
#endif
#ifndef TP_PAR_LIST_WRITEBACK
/* #278 option (b): 0 = a parallel loop that stores into a list parameter (copy-in plus PyFloat
 * write-back on the calling thread) runs sequentially; never faster on Flip4 arm64 up to 2^22
 * elements (benchmarks/typedpython/results/2026-12-04-par-threshold-android-arm64.json). Loops that
 * only read lists, reductions and local-array loops keep TP_PAR_MIN_WORK. 1 re-enables the region
 * (tests of the thread machinery, threshold measurements). Sequential is always a valid schedule. */
#define TP_PAR_LIST_WRITEBACK 0
#endif
#define TP_PAR_ALIGN 8u             /* chunk starts are multiples of 8 iterations = one 64-byte line of doubles */

#if !defined(TP_NO_THREADS) && (defined(__unix__) || defined(__APPLE__)) && !defined(__EMSCRIPTEN__)
#define TP_PAR_HAVE_THREADS 1
#include <pthread.h>
#include <signal.h>
#include <unistd.h>
#elif !defined(TP_NO_THREADS) && defined(_WIN32)
#define TP_PAR_HAVE_THREADS 1
#define TP_PAR_WIN32 1
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#endif

typedef void (*tp_par_fn)(const void *ctx, unsigned ci, uint64_t lo, uint64_t hi);

static int tp_par_cap_v = 0;                  /* 0: not read yet; then the thread cap (>= 1), set once */
static int64_t tp_par_regions_v = 0;          /* regions that ran with at least one worker */
static int64_t tp_par_started_v = 0;          /* worker threads started */
static int64_t tp_par_failed_v = 0;           /* pthread_create calls that failed (their chunk ran on the caller) */
static int64_t tp_par_reruns_v = 0;           /* reduction regions discarded (overflow) and rerun sequentially */

/* The thread cap: TYPEDPYTHON_THREADS (a positive integer, 1 disables), else min(cores, 8); read once,
 * immutable afterwards. Two threads racing on the first call compute the same value. */
static inline int tp_par_threads(void)
{
    int c = __atomic_load_n(&tp_par_cap_v, __ATOMIC_RELAXED);
    if (c != 0) {
        return c;
    }
    c = 1;
#ifdef TP_PAR_HAVE_THREADS
    {
        const char *e = getenv("TYPEDPYTHON_THREADS");
        long v = 0;
        if (e != NULL && e[0] != '\0') {
            char *end = NULL;
            v = strtol(e, &end, 10);
            if (end == e || *end != '\0' || v < 1) {
                v = 0;                         /* not a positive integer: the default */
            }
        }
        if (v == 0) {
#ifdef TP_PAR_WIN32
            SYSTEM_INFO si;
            long cores;
            GetSystemInfo(&si);
            cores = (long)si.dwNumberOfProcessors;
#else
            long cores = sysconf(_SC_NPROCESSORS_ONLN);
#endif
            v = cores < 1 ? 1 : cores;
            if (v > TP_PAR_MAX_THREADS) {
                v = TP_PAR_MAX_THREADS;
            }
        }
        if (v > TP_PAR_HARD_CAP) {
            v = TP_PAR_HARD_CAP;
        }
        c = (int)v;
    }
#endif
    __atomic_store_n(&tp_par_cap_v, c, __ATOMIC_RELAXED);
    return c;
}

/* out[0] regions that used workers, out[1] workers started, out[2] failed thread creations,
 * out[3] reduction regions discarded and rerun sequentially */
static inline void tp_par_stats(int64_t out[4])
{
    out[3] = __atomic_load_n(&tp_par_reruns_v, __ATOMIC_RELAXED);
    out[0] = __atomic_load_n(&tp_par_regions_v, __ATOMIC_RELAXED);
    out[1] = __atomic_load_n(&tp_par_started_v, __ATOMIC_RELAXED);
    out[2] = __atomic_load_n(&tp_par_failed_v, __ATOMIC_RELAXED);
}

#ifdef TP_PAR_HAVE_THREADS
typedef struct { tp_par_fn fn; const void *ctx; unsigned ci; uint64_t lo, hi; } tp_par_job;

#ifdef TP_PAR_WIN32
static DWORD WINAPI tp_par_worker(LPVOID p)
{
    const tp_par_job *j = (const tp_par_job *)p;
    j->fn(j->ctx, j->ci, j->lo, j->hi);
    return 0;
}
#else
static void *tp_par_worker(void *p)
{
    const tp_par_job *j = (const tp_par_job *)p;
    j->fn(j->ctx, j->ci, j->lo, j->hi);
    return NULL;
}
#endif
#endif

/* Runs fn(ctx, lo, hi) over [0, n) in contiguous chunks and returns after every chunk is done (always
 * the whole range, whatever the thread creation does). Returns the number of workers started (0: the
 * range ran on the calling thread alone). The chunks are disjoint and `fn` must be safe to run on
 * any thread for any chunk; results do not depend on the chunking. */
static inline int tp_par_run(tp_par_fn fn, const void *ctx, uint64_t n)
{
#ifdef TP_PAR_HAVE_THREADS
    int t = tp_par_threads();
    uint64_t maxt = n / TP_PAR_MIN_CHUNK;
    if ((uint64_t)t > maxt) {
        t = (int)maxt;
    }
    if (t > 1) {
        tp_par_job jobs[TP_PAR_HARD_CAP];
#ifdef TP_PAR_WIN32
        HANDLE th[TP_PAR_HARD_CAP];
#else
        pthread_t th[TP_PAR_HARD_CAP];
#endif
        unsigned char live[TP_PAR_HARD_CAP];
        uint64_t chunk = (n + (uint64_t)t - 1u) / (uint64_t)t;
        int k, started = 0, jn = 0;
#ifndef TP_PAR_WIN32
        sigset_t all, old;
#endif
        chunk = (chunk + (TP_PAR_ALIGN - 1u)) & ~(uint64_t)(TP_PAR_ALIGN - 1u);
        for (k = 0; k < t; k++) {
            uint64_t lo = (uint64_t)k * chunk;
            if (lo >= n) {
                break;
            }
            jobs[jn].fn = fn;
            jobs[jn].ctx = ctx;
            jobs[jn].ci = (unsigned)jn;
            jobs[jn].lo = lo;
            jobs[jn].hi = lo + chunk < n ? lo + chunk : n;
            live[jn] = 0;
            jn++;
        }
        /* workers start with every signal blocked, so a handler only ever runs on a Python thread */
#ifndef TP_PAR_WIN32
        sigfillset(&all);
        pthread_sigmask(SIG_SETMASK, &all, &old);
#endif
        for (k = 1; k < jn; k++) {
            int rc;
#ifdef TP_PAR_TEST_FAIL_CREATE
            rc = 11;                           /* EAGAIN: tests make every creation fail */
#else
#ifdef TP_PAR_WIN32
            th[k] = CreateThread(NULL, 0, tp_par_worker, &jobs[k], 0, NULL);
            rc = th[k] != NULL ? 0 : 11;
#else
            rc = pthread_create(&th[k], NULL, tp_par_worker, &jobs[k]);
#endif
#endif
            if (rc == 0) {
                live[k] = 1;
                started++;
            } else {
                __atomic_fetch_add(&tp_par_failed_v, 1, __ATOMIC_RELAXED);
            }
        }
#ifndef TP_PAR_WIN32
        pthread_sigmask(SIG_SETMASK, &old, NULL);
#endif
        fn(ctx, 0, jobs[0].lo, jobs[0].hi);
        for (k = 1; k < jn; k++) {
            if (!live[k]) {
                fn(ctx, (unsigned)k, jobs[k].lo, jobs[k].hi);   /* creation failed: this chunk runs here */
            }
        }
        for (k = 1; k < jn; k++) {
            if (live[k]) {
#ifdef TP_PAR_WIN32
                WaitForSingleObject(th[k], INFINITE);
                CloseHandle(th[k]);
#else
                pthread_join(th[k], NULL);
#endif
            }
        }
        if (started > 0) {
            __atomic_fetch_add(&tp_par_regions_v, 1, __ATOMIC_RELAXED);
            __atomic_fetch_add(&tp_par_started_v, started, __ATOMIC_RELAXED);
        }
        return started;
    }
#endif
    fn(ctx, 0, 0, n);
    return 0;
}

/* Reductions (step 2, #277). A reduction chunk function writes its partial (the op applied from the
 * op's identity, with the sequential code's overflow checks) into part[ci] and sets st[ci] to
 * TP_PAR_OK, or sets st[ci] = TP_PAR_BAD when a check failed (the partial is then meaningless).
 * st[] is zero-initialised by the caller, so chunks that never ran stay TP_PAR_NONE. Chunks are a
 * prefix 0..m-1 of the 64 slots. */
#define TP_PAR_NONE 0
#define TP_PAR_OK 1
#define TP_PAR_BAD 2
#define TP_PAR_OP_ADD 0
#define TP_PAR_OP_MUL 1
#define TP_PAR_OP_AND 2
#define TP_PAR_OP_OR 3
#define TP_PAR_OP_XOR 4

static inline int64_t tp_par_identity(int op)
{
    return op == TP_PAR_OP_MUL ? 1 : op == TP_PAR_OP_AND ? -1 : 0;
}

/* acc = acc op part[0] op part[1] ... in chunk order, checked like the sequential code. Returns 0 and
 * stores the result in *acc, or 1 (a chunk failed or the combination overflowed) leaving *acc alone. */
static inline int tp_par_combine(int op, int64_t *acc, const int64_t *part, const unsigned char *st)
{
    int64_t v = *acc, w;
    int k;
    for (k = 0; k < TP_PAR_HARD_CAP; k++) {
        if (st[k] == TP_PAR_BAD) {
            return 1;
        }
    }
    for (k = 0; k < TP_PAR_HARD_CAP && st[k] == TP_PAR_OK; k++) {
        if (op >= TP_PAR_OP_AND) {                 /* bitwise: exact, never overflows */
            v = op == TP_PAR_OP_AND ? (v & part[k]) : op == TP_PAR_OP_OR ? (v | part[k]) : (v ^ part[k]);
            continue;
        }
        if (op == TP_PAR_OP_MUL ? tp_mul_i64(v, part[k], &w) : tp_add_i64(v, part[k], &w)) {
            return 1;
        }
        v = w;
    }
    *acc = v;
    return 0;
}

/* min / max (the conditional update `if e < acc: acc = e`, `>` for max). Each part[k] is its chunk's
 * extreme taken from the chunk's own first element with the same strict comparison. Combining in chunk
 * order with the earlier value on the left gives the sequential chain's result exactly for an i64 (a
 * total order: the first of equal elements wins in either grouping) and for an f64 WITHOUT NaN (ties,
 * including +0.0 / -0.0, keep the earlier chunk's element because the comparison is strict). With a NaN
 * the chain is not associative ([1.0] | [nan, 0.0]: chunks give 1.0, the sequential loop gives 0.0), so
 * a chunk that saw a NaN element is marked bad by the worker, and a NaN initial accumulator is refused
 * here: both return 1 and the caller reruns the loop sequentially. */
static inline int tp_par_combine_ext_i64(int is_max, int64_t *acc, const int64_t *part, const unsigned char *st)
{
    int64_t v = *acc;
    int k;
    for (k = 0; k < TP_PAR_HARD_CAP; k++) {
        if (st[k] == TP_PAR_BAD) {
            return 1;
        }
    }
    for (k = 0; k < TP_PAR_HARD_CAP && st[k] == TP_PAR_OK; k++) {
        if (is_max ? part[k] > v : part[k] < v) {
            v = part[k];
        }
    }
    *acc = v;
    return 0;
}

static inline int tp_par_combine_ext_f64(int is_max, double *acc, const double *part, const unsigned char *st)
{
    double v = *acc;
    int k;
    if (v != v) {
        return 1;
    }
    for (k = 0; k < TP_PAR_HARD_CAP; k++) {
        if (st[k] == TP_PAR_BAD) {
            return 1;
        }
    }
    for (k = 0; k < TP_PAR_HARD_CAP && st[k] == TP_PAR_OK; k++) {
        if (is_max ? part[k] > v : part[k] < v) {
            v = part[k];
        }
    }
    *acc = v;
    return 0;
}

static inline void tp_par_rerun_note(void)
{
    __atomic_fetch_add(&tp_par_reruns_v, 1, __ATOMIC_RELAXED);
}

/* ---- Regions (SPEC N-12b, #268; API.md "Regions") ----
 * The objects of a region class that a pure compiled host builds and consumes inside one statement are
 * header-less C nodes in bump chunks: no PyObject header, no refcount, no GC, no thread but the host's can
 * reach them. A region is a C stack value of the host (one per site); the chunks it grew are reused by
 * the next statement execution and freed once, on the host's exit. Counters are relaxed atomics (the
 * only shared state).
 *
 * Compact layout (SPEC N-12c step 3): a node's fields are packed with natural alignment (i64 / f64 8
 * bytes, a link 4 bytes, a bool 1 byte; nodes 4-aligned at least). A link to another node of the region
 * is a self-relative int32 in 4-byte units: target = (char *)field + 4 * d; d == 0 is None (no node
 * links to itself at its own field address: a New's arguments cannot name the node). Every store is
 * checked against the extent (|d| <= tp_region_extent_v, default INT32_MAX): a link that does not fit
 * is a deopt, exactly like an allocation failure, so Python behaviour never changes. */
typedef char *tp_rptr;
typedef int32_t tp_rlink;

/* Where the nodes live. A link must reach from any node of a region to any other, but separate mallocs
 * land in different allocator zones far more than 8 GiB apart (macOS: 4 KiB and 2 MiB blocks ~30 GiB
 * apart). So on 64-bit POSIX / Windows a region is ONE contiguous arena: TP_REGION_RESERVE bytes of
 * address space reserved (no memory), committed from the start in steps as it grows (4 KiB, doubling,
 * at most 8 MiB per step), and on release trimmed to TP_REGION_KEEP and parked in a small lock-free cache
 * for the next host (or unmapped when the cache is full). Its first TP_REGION_HDR bytes record how far
 * it is really committed. Every distance inside it is < 4 GiB, so
 * every link fits. Elsewhere (32-bit pointers: every distance fits anyway; or no virtual memory API)
 * a region is the list of malloc'd chunks of N-12b. The "chunk" counters count commit steps / chunks. */
#if UINTPTR_MAX > 0xFFFFFFFFu && !defined(__EMSCRIPTEN__) && !defined(TP_REGION_NO_ARENA) && (defined(__unix__) || defined(__APPLE__) || defined(_WIN32))
#define TP_REGION_ARENA 1
#ifdef _WIN32
#include <windows.h>
#else
#include <sys/mman.h>
#include <unistd.h>
#ifndef MAP_NORESERVE
#define MAP_NORESERVE 0
#endif
#endif
#endif

#define TP_REGION_FIRST_BYTES 4096u           /* first chunk / commit step: 4 KiB */
#define TP_REGION_MAX_BYTES (1u << 23)        /* steps double up to 8 MiB */

#ifdef TP_REGION_ARENA
typedef struct { char *base; size_t used; size_t committed; uint64_t segs; uint64_t objs; int open; } tp_region;
#ifndef TP_REGION_RESERVE
#if defined(__APPLE__)
#include <TargetConditionals.h>
#endif
#if defined(__ANDROID__) || (defined(__APPLE__) && defined(TARGET_OS_IPHONE) && TARGET_OS_IPHONE)
/* Mobile: iOS limits a process's reserved address space and some Android devices have a 39-bit VA, so a
 * region reserves 256 MiB there; a region that outgrows it, or a failed reserve, deopts as an allocation
 * failure does (agent proposal, not owner-confirmed). */
#define TP_REGION_RESERVE ((size_t)1 << 28)
#else
#define TP_REGION_RESERVE ((size_t)1 << 32)   /* 64-bit desktop: 4 GiB of address space, |link| < 2^30 units */
#endif
#endif
#define TP_REGION_CACHE 16
#define TP_REGION_KEEP ((size_t)1 << 20)      /* a parked arena keeps up to 1 MiB of its pages */
#define TP_REGION_HDR 16u                     /* arena header: the bytes it has really committed */
static char *tp_region_cache_v[TP_REGION_CACHE];
#else
typedef struct tp_rchunk { struct tp_rchunk *next; size_t cap; size_t used; } tp_rchunk;   /* bytes follow */
typedef struct { tp_rchunk *head; tp_rchunk *cur; uint64_t objs; int open; } tp_region;
#endif

static uint64_t tp_region_opened_v = 0, tp_region_freed_v = 0, tp_region_objs_v = 0;
static uint64_t tp_region_chunks_v = 0, tp_region_chunks_freed_v = 0;   /* chunks malloc'd / freed */
static uint64_t tp_region_bytes_v = 0;        /* node bytes used by ended statements */
static int64_t tp_region_fail_v = -1;         /* test hook: the nth allocation fails; -1 off */
static int64_t tp_region_extent_v = INT32_MAX;   /* largest |link| in 4-byte units (test hook narrows it) */

static inline void tp_region_stats(uint64_t out[3])
{
    out[0] = __atomic_load_n(&tp_region_opened_v, __ATOMIC_RELAXED);
    out[1] = __atomic_load_n(&tp_region_freed_v, __ATOMIC_RELAXED);
    out[2] = __atomic_load_n(&tp_region_objs_v, __ATOMIC_RELAXED);
}

static inline void tp_region_chunk_stats(uint64_t out[2])
{
    out[0] = __atomic_load_n(&tp_region_chunks_v, __ATOMIC_RELAXED);
    out[1] = __atomic_load_n(&tp_region_chunks_freed_v, __ATOMIC_RELAXED);
}

static inline uint64_t tp_region_bytes(void)
{
    return __atomic_load_n(&tp_region_bytes_v, __ATOMIC_RELAXED);
}

static inline void tp_region_set_fail(int64_t n)
{
    __atomic_store_n(&tp_region_fail_v, n, __ATOMIC_RELAXED);
}

static inline void tp_region_set_extent(int64_t n)
{
    __atomic_store_n(&tp_region_extent_v, n < 0 || n > INT32_MAX ? (int64_t)INT32_MAX : n, __ATOMIC_RELAXED);
}

/* The node a link field holds, or NULL for None. */
static inline tp_rptr tp_rlink_dec(const char *base, tp_rlink d)
{
    return d != 0 ? (tp_rptr)(uintptr_t)((intptr_t)(uintptr_t)base + (intptr_t)d * 4) : NULL;
}

static inline tp_rptr tp_rlink_get(const tp_rlink *f)
{
    return tp_rlink_dec((const char *)f, *f);
}

/* Store node v (or NULL) into link field f: 1, or 0 when the offset does not fit the extent (deopt). */
static inline int tp_rlink_set(tp_rlink *f, tp_rptr v)
{
    intptr_t d;
    int64_t lim;
    if (v == NULL) {
        *f = 0;
        return 1;
    }
    d = ((intptr_t)(uintptr_t)v - (intptr_t)(uintptr_t)f) >> 2;   /* exact: both 4-aligned */
    lim = __atomic_load_n(&tp_region_extent_v, __ATOMIC_RELAXED);
    if (TP_UNLIKELY(d == 0 || d > lim || d < -lim)) {
        return 0;
    }
    *f = (tp_rlink)d;
    return 1;
}

#ifdef TP_REGION_ARENA
static size_t tp_rmem_page(void)
{
    static size_t pg = 0;
    size_t v = __atomic_load_n(&pg, __ATOMIC_RELAXED);
    if (v == 0) {
#ifdef _WIN32
        SYSTEM_INFO si;
        GetSystemInfo(&si);
        v = (size_t)si.dwPageSize;
#else
        long r = sysconf(_SC_PAGESIZE);
        v = r > 0 ? (size_t)r : 4096u;
#endif
        __atomic_store_n(&pg, v, __ATOMIC_RELAXED);
    }
    return v;
}

static char *tp_rmem_reserve(void)
{
#ifdef _WIN32
    return (char *)VirtualAlloc(NULL, TP_REGION_RESERVE, MEM_RESERVE, PAGE_NOACCESS);
#else
    void *p = mmap(NULL, TP_REGION_RESERVE, PROT_NONE, MAP_PRIVATE | MAP_ANON | MAP_NORESERVE, -1, 0);
    return p == MAP_FAILED ? NULL : (char *)p;
#endif
}

/* Make [base + a, base + b) usable (whole pages around it): 1, or 0 on failure. */
static int tp_rmem_commit(char *base, size_t a, size_t b)
{
    size_t pg = tp_rmem_page();
    a &= ~(pg - 1u);
    b = (b + pg - 1u) & ~(pg - 1u);
#ifdef _WIN32
    return VirtualAlloc(base + a, b - a, MEM_COMMIT, PAGE_READWRITE) != NULL;
#else
    return mprotect(base + a, b - a, PROT_READ | PROT_WRITE) == 0;
#endif
}

/* Give the pages from byte a (rounded up to a page) to b back to the system: 1, or 0 on failure. */
static int tp_rmem_decommit(char *base, size_t a, size_t b)
{
    size_t pg = tp_rmem_page();
    a = (a + pg - 1u) & ~(pg - 1u);
    b = (b + pg - 1u) & ~(pg - 1u);
    if (a >= b) {
        return 1;
    }
#ifdef _WIN32
    return VirtualFree(base + a, b - a, MEM_DECOMMIT) != 0;
#else
    return mmap(base + a, b - a, PROT_NONE, MAP_PRIVATE | MAP_ANON | MAP_NORESERVE | MAP_FIXED, -1, 0) != MAP_FAILED;
#endif
}

static void tp_rmem_release(char *base)
{
#ifdef _WIN32
    (void)VirtualFree(base, 0, MEM_RELEASE);
#else
    (void)munmap(base, TP_REGION_RESERVE);
#endif
}

static inline void tp_region_open(tp_region *r)
{
    r->used = r->base != NULL ? TP_REGION_HDR : 0;
    r->objs = 0;
    r->open = 1;
    (void)__atomic_fetch_add(&tp_region_opened_v, 1, __ATOMIC_RELAXED);
}

/* Slow path of tp_region_alloc: take an arena (cache, else a new reservation) and commit up to off + n. */
static tp_rptr tp_region_grow(tp_region *r, size_t off, size_t n)
{
    size_t need = off + n, step;
    int k;
    if (r->base == NULL) {
        char *b = NULL;
        for (k = 0; k < TP_REGION_CACHE && b == NULL; k++) {
            if (__atomic_load_n(&tp_region_cache_v[k], __ATOMIC_RELAXED) != NULL) {
                b = __atomic_exchange_n(&tp_region_cache_v[k], (char *)NULL, __ATOMIC_ACQUIRE);
            }
        }
        if (b == NULL) {
            b = tp_rmem_reserve();
            if (b == NULL) {
                return NULL;
            }
            if (!tp_rmem_commit(b, 0, TP_REGION_FIRST_BYTES)) {
                tp_rmem_release(b);
                return NULL;
            }
            *(size_t *)(void *)b = TP_REGION_FIRST_BYTES;
        }
        r->base = b;
        r->committed = TP_REGION_FIRST_BYTES;
        r->segs = 1;
        (void)__atomic_fetch_add(&tp_region_chunks_v, 1, __ATOMIC_RELAXED);
        if (off < TP_REGION_HDR) {           /* a fresh region: nodes start after the header */
            off = TP_REGION_HDR;
            need = off + n;
        }
    }
    if (need < off || need > TP_REGION_RESERVE) {
        return NULL;
    }
    while (r->committed < need) {
        step = r->committed < TP_REGION_MAX_BYTES ? r->committed : TP_REGION_MAX_BYTES;
        if (step > TP_REGION_RESERVE - r->committed) {
            step = TP_REGION_RESERVE - r->committed;
        }
        if (r->committed + step > *(size_t *)(void *)r->base) {     /* pages kept by a parked arena */
            if (!tp_rmem_commit(r->base, r->committed, r->committed + step)) {
                return NULL;
            }
            *(size_t *)(void *)r->base = r->committed + step;
        }
        r->committed += step;
        r->segs++;
        (void)__atomic_fetch_add(&tp_region_chunks_v, 1, __ATOMIC_RELAXED);
    }
    r->used = need;
    r->objs++;
    return r->base + off;
}

/* One node of n bytes aligned to `align` (a power of two <= 8), or NULL on failure: the caller deopts
 * and the interpreter redoes the call. */
static inline tp_rptr tp_region_alloc(tp_region *r, size_t n, size_t align)
{
    size_t off;
    if (TP_UNLIKELY((int64_t)__atomic_load_n(&tp_region_fail_v, __ATOMIC_RELAXED) >= 0)) {
        if (__atomic_sub_fetch(&tp_region_fail_v, 1, __ATOMIC_RELAXED) == 0) {
            __atomic_store_n(&tp_region_fail_v, -1, __ATOMIC_RELAXED);
            return NULL;
        }
    }
    off = (r->used + (align - 1u)) & ~(align - 1u);
    if (off + n <= r->committed) {
        r->used = off + n;
        r->objs++;
        return r->base + off;
    }
    return tp_region_grow(r, off, n);
}

/* The statement is over: count it and its node bytes. The arena stays for the next execution. Idempotent. */
static inline void tp_region_end(tp_region *r)
{
    if (r->open) {
        r->open = 0;
        (void)__atomic_fetch_add(&tp_region_freed_v, 1, __ATOMIC_RELAXED);
        (void)__atomic_fetch_add(&tp_region_objs_v, r->objs, __ATOMIC_RELAXED);
        (void)__atomic_fetch_add(&tp_region_bytes_v, (uint64_t)(r->used > TP_REGION_HDR ? r->used - TP_REGION_HDR : 0),
                                 __ATOMIC_RELAXED);
        r->objs = 0;
    }
}

/* Every exit of the host: end the open statement, if any, give back its pages beyond TP_REGION_KEEP and
 * park it in the cache (or unmap it). Idempotent. The logical steps restart at the first one, so the
 * chunk counters do not depend on what a parked arena kept. */
static inline void tp_region_free(tp_region *r)
{
    char *b = r->base;
    int k, parked = 0;
    tp_region_end(r);
    if (b != NULL) {
        (void)__atomic_fetch_add(&tp_region_chunks_freed_v, r->segs, __ATOMIC_RELAXED);
        size_t phys = *(size_t *)(void *)b;
        int ok = 1;
        if (phys > TP_REGION_KEEP) {
            ok = tp_rmem_decommit(b, TP_REGION_KEEP, phys);
            *(size_t *)(void *)b = (TP_REGION_KEEP + tp_rmem_page() - 1u) & ~(tp_rmem_page() - 1u);
        }
        if (ok) {
            for (k = 0; k < TP_REGION_CACHE && !parked; k++) {
                char *expect = NULL;
                parked = __atomic_compare_exchange_n(&tp_region_cache_v[k], &expect, b, 0,
                                                     __ATOMIC_RELEASE, __ATOMIC_RELAXED);
            }
        }
        if (!parked) {
            tp_rmem_release(b);
        }
    }
    r->base = NULL;
    r->used = 0;
    r->committed = 0;
    r->segs = 0;
}
#else
static inline void tp_region_open(tp_region *r)
{
    r->cur = r->head;
    if (r->cur != NULL) {
        r->cur->used = 0;
    }
    r->objs = 0;
    r->open = 1;
    (void)__atomic_fetch_add(&tp_region_opened_v, 1, __ATOMIC_RELAXED);
}

/* The next chunk with room for n bytes (reused when the list has one, else a new malloc'd one), or NULL.
 * A chunk's bytes start 8-aligned (the header is three words), so offset 0 suits every node. */
static inline tp_rptr tp_region_grow(tp_region *r, size_t n)
{
    tp_rchunk *c = r->cur;
    tp_rchunk *nx = c != NULL ? c->next : r->head;
    size_t cap;
    if (nx != NULL && nx->cap >= n) {
        nx->used = 0;
    } else {
        cap = c == NULL ? TP_REGION_FIRST_BYTES : c->cap * 2u;
        if (cap > TP_REGION_MAX_BYTES) {
            cap = TP_REGION_MAX_BYTES;
        }
        if (cap < n) {
            cap = n;
        }
        nx = (tp_rchunk *)malloc(sizeof(tp_rchunk) + cap);
        if (nx == NULL) {
            return NULL;
        }
        nx->cap = cap;
        nx->used = 0;
        (void)__atomic_fetch_add(&tp_region_chunks_v, 1, __ATOMIC_RELAXED);
        if (c != NULL) {
            nx->next = c->next;          /* keep the chunks that were already grown */
            c->next = nx;
        } else {
            nx->next = r->head;
            r->head = nx;
        }
    }
    r->cur = nx;
    nx->used = n;
    r->objs++;
    return (tp_rptr)(void *)(nx + 1);
}

/* One node of n bytes aligned to `align` (a power of two <= 8), or NULL on failure: the caller deopts
 * and the interpreter redoes the call. */
static inline tp_rptr tp_region_alloc(tp_region *r, size_t n, size_t align)
{
    tp_rchunk *c = r->cur;
    size_t off;
    if (TP_UNLIKELY((int64_t)__atomic_load_n(&tp_region_fail_v, __ATOMIC_RELAXED) >= 0)) {
        if (__atomic_sub_fetch(&tp_region_fail_v, 1, __ATOMIC_RELAXED) == 0) {
            __atomic_store_n(&tp_region_fail_v, -1, __ATOMIC_RELAXED);
            return NULL;
        }
    }
    if (c != NULL) {
        off = (c->used + (align - 1u)) & ~(align - 1u);
        if (off <= c->cap && c->cap - off >= n) {
            c->used = off + n;
            r->objs++;
            return (tp_rptr)(void *)(c + 1) + off;
        }
    }
    return tp_region_grow(r, n);
}

/* The statement is over: count it (and the node bytes its chunks used). The chunks stay for the next
 * execution. Idempotent. */
static inline void tp_region_end(tp_region *r)
{
    if (r->open) {
        uint64_t bytes = 0;
        tp_rchunk *c = r->head;
        r->open = 0;
        while (c != NULL && r->cur != NULL) {
            bytes += c->used;
            if (c == r->cur) {
                break;
            }
            c = c->next;
        }
        (void)__atomic_fetch_add(&tp_region_freed_v, 1, __ATOMIC_RELAXED);
        (void)__atomic_fetch_add(&tp_region_objs_v, r->objs, __ATOMIC_RELAXED);
        (void)__atomic_fetch_add(&tp_region_bytes_v, bytes, __ATOMIC_RELAXED);
        r->objs = 0;
    }
}

/* Every exit of the host: end the open statement, if any, and free all chunks. Idempotent. */
static inline void tp_region_free(tp_region *r)
{
    tp_rchunk *c = r->head;
    tp_region_end(r);
    while (c != NULL) {
        tp_rchunk *nx = c->next;
        free(c);
        (void)__atomic_fetch_add(&tp_region_chunks_freed_v, 1, __ATOMIC_RELAXED);
        c = nx;
    }
    r->head = NULL;
    r->cur = NULL;
}
#endif /* TP_REGION_ARENA */

#endif /* TP_RUNTIME_H */
