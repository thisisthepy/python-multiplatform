/*
 * TypedPython AOT mode, tier S step 1 (PR-S1a): the `str` value (docs/design/typedpython-aot.md 4.3.1; agent
 * proposal, not owner-confirmed; tier S is in 1.0, owner 2026-11-21 21:55).
 *
 * Included after tp_aot.h and tp_aot_int.h, only by a program that has a `str` value: a program without one
 * generates the C it generated before.
 *
 * Representation: CPython's PEP 393 layout without the object header. `kind` is 1, 2 or 4 bytes per code point and
 * is always the narrowest kind that holds the largest code point (every constructor here normalises), so two equal
 * strings have equal kinds and equal bytes. A lone surrogate (from surrogateescape, or chr(0xDC80)) is an ordinary
 * 2-byte code point, as in CPython. The code points follow the header (`TPA_STR_DATA`).
 *
 * Ownership, as the TAGGED ints of tp_aot_int.h: a function's str names and temporaries each own one reference;
 * an operation writes its result into an emptied slot only on success (0) and returns -1 with the exception
 * recorded otherwise. Literals and the constants below are static objects with an immortal count: retain and
 * release never write them, so threads may share them.
 */
#ifndef TP_AOT_STR_H
#define TP_AOT_STR_H

typedef struct tpa_str {
    tpa_rc_t rc;
    int64_t len;            /* code points */
    int64_t hash;           /* -1: not computed; reserved for S2's dict and set, nothing reads it in S1 */
    int64_t kind;           /* 1, 2 or 4 */
} tpa_str;                  /* 32 bytes, so the code points that follow are aligned for every kind */

#define TPA_STR_IMMORTAL ((int64_t)1 << 62)
#define TPA_STR_DATA(s) ((unsigned char *)(s) + sizeof(tpa_str))
#define TPA_STR_HEAD(n, kind) { TPA_STR_IMMORTAL, (n), -1, (kind) }

/* The generated literals: `static struct { tpa_str h; uint8_t d[3]; } tps_0 = {TPA_STR_HEAD(3, 1), {...}};` and the
 * value `&tps_0.h`. The header is 32 bytes, so `d` starts right after it for every element type. */

static TPA_UNUSED tpa_str tpa_str__empty = TPA_STR_HEAD(0, 1);

/* One-character strings of U+0000..U+00FF, as CPython caches them: indexing and iteration of a Latin-1 string
 * allocate nothing. */
typedef struct { tpa_str h; uint8_t d[8]; } tpa_str__ch;
#define TPA_STR__L1(c) { TPA_STR_HEAD(1, 1), { (uint8_t)(c) } }
#define TPA_STR__L4(c) TPA_STR__L1(c), TPA_STR__L1((c) + 1), TPA_STR__L1((c) + 2), TPA_STR__L1((c) + 3)
#define TPA_STR__L16(c) TPA_STR__L4(c), TPA_STR__L4((c) + 4), TPA_STR__L4((c) + 8), TPA_STR__L4((c) + 12)
#define TPA_STR__L64(c) TPA_STR__L16(c), TPA_STR__L16((c) + 16), TPA_STR__L16((c) + 32), TPA_STR__L16((c) + 48)
static TPA_UNUSED tpa_str__ch tpa_str__latin1[256] = {
    TPA_STR__L64(0), TPA_STR__L64(64), TPA_STR__L64(128), TPA_STR__L64(192)
};

static inline int tpa_str__immortal(tpa_str *s) { return TPA_RC_LOAD(s) >= TPA_STR_IMMORTAL; }

static inline void tpa_str_retain(tpa_str *s)
{
    if (s != NULL && !tpa_str__immortal(s)) {
        TPA_RC_INC(s);
    }
}

static inline void tpa_str_release(tpa_str *s)
{
    if (s != NULL && !tpa_str__immortal(s) && TPA_RC_DEC_IS_ZERO(s)) {
        free(s);
    }
}

/* A name takes the borrowed `v`: the new reference is held before the old one is given up (`s = s`). */
static inline void tpa_str_set(tpa_str **slot, tpa_str *v)
{
    tpa_str_retain(v);
    tpa_str_release(*slot);
    *slot = v;
}

static inline void tpa_str_clear(tpa_str **slot)
{
    tpa_str_release(*slot);
    *slot = NULL;
}

static inline uint32_t tpa_str_at(tpa_str *s, int64_t i)
{
    const unsigned char *d = TPA_STR_DATA(s);
    switch (s->kind) {
    case 1: return d[i];
    case 2: return ((const uint16_t *)d)[i];
    default: return ((const uint32_t *)d)[i];
    }
}

static inline void tpa_str__put(tpa_str *s, int64_t i, uint32_t c)
{
    unsigned char *d = TPA_STR_DATA(s);
    switch (s->kind) {
    case 1: d[i] = (unsigned char)c; break;
    case 2: ((uint16_t *)d)[i] = (uint16_t)c; break;
    default: ((uint32_t *)d)[i] = c; break;
    }
}

static inline int64_t tpa_str__kind_of(uint32_t maxc)
{
    return maxc < 0x100u ? 1 : (maxc < 0x10000u ? 2 : 4);
}

/* A fresh string of `len` code points of `kind`, count 1, contents unset. A size past the address space is a
 * MemoryError, never a wrapped small allocation. */
#if defined(TPA_FAIL_AT)
/* Tests only (-DTPA_FAIL_AT): the environment variable TPA_FAIL_AT=n makes the n-th string allocation (counting from 0)
 * of the process fail with MemoryError, to run every cleanup path of a program under the sanitizers. */
static int64_t tpa_fail_left = -2;
static int tpa_fail_now(void)
{
    if (tpa_fail_left == -2) {
        const char *v = getenv("TPA_FAIL_AT");
        tpa_fail_left = v != NULL ? (int64_t)atoll(v) : -1;
    }
    return tpa_fail_left >= 0 && tpa_fail_left-- == 0;
}
#endif

static int tpa_str__alloc(int64_t len, int64_t kind, tpa_str **out)
{
    tpa_str *s;
#if defined(TPA_FAIL_AT)
    if (tpa_fail_now()) {
        return tpa_raise(TPA_MemoryError, "");
    }
#endif
    if (len < 0 || len > (INT64_MAX - (int64_t)sizeof(tpa_str)) / kind) {
        return tpa_raise(TPA_MemoryError, "");
    }
    s = (tpa_str *)malloc(sizeof(tpa_str) + (size_t)(len * kind));
    if (s == NULL) {
        return tpa_raise(TPA_MemoryError, "");
    }
    s->rc = 1;
    s->len = len;
    s->hash = -1;
    s->kind = kind;
    *out = s;
    return 0;
}

/* `n` code points of `src` from `soff` into `dst` at `doff` (dst's kind is at least src's). */
static void tpa_str__copy(tpa_str *dst, int64_t doff, tpa_str *src, int64_t soff, int64_t n)
{
    int64_t i;
    if (n <= 0) {
        return;
    }
    if (dst->kind == src->kind) {
        memcpy(TPA_STR_DATA(dst) + doff * dst->kind, TPA_STR_DATA(src) + soff * src->kind, (size_t)(n * src->kind));
        return;
    }
    for (i = 0; i < n; i++) {
        tpa_str__put(dst, doff + i, tpa_str_at(src, soff + i));
    }
}

/* The one-character string of `c` (0 <= c <= 0x10FFFF). */
static int tpa_str__char(uint32_t c, tpa_str **out)
{
    tpa_str *s;
    if (c < 0x100u) {
        *out = &tpa_str__latin1[c].h;
        return 0;
    }
    if (tpa_str__alloc(1, tpa_str__kind_of(c), &s)) {
        return -1;
    }
    tpa_str__put(s, 0, c);
    *out = s;
    return 0;
}

static int tpa_str_from_ascii(const char *p, size_t n, tpa_str **out)
{
    tpa_str *s;
    if (n == 0) {
        *out = &tpa_str__empty;
        return 0;
    }
    if (tpa_str__alloc((int64_t)n, 1, &s)) {
        return -1;
    }
    memcpy(TPA_STR_DATA(s), p, n);
    *out = s;
    return 0;
}

static TPA_UNUSED int tpa_str_from_cps(const uint32_t *cp, size_t n, tpa_str **out)
{
    uint32_t maxc = 0;
    size_t i;
    tpa_str *s;
    if (n == 0) {
        *out = &tpa_str__empty;
        return 0;
    }
    if (n == 1) {
        return tpa_str__char(cp[0], out);
    }
    for (i = 0; i < n; i++) {
        maxc = cp[i] > maxc ? cp[i] : maxc;
    }
    if (tpa_str__alloc((int64_t)n, tpa_str__kind_of(maxc), &s)) {
        return -1;
    }
    for (i = 0; i < n; i++) {
        tpa_str__put(s, (int64_t)i, cp[i]);
    }
    *out = s;
    return 0;
}

/* ------------------------------------------------------------------------------------------
 * Operators
 * ------------------------------------------------------------------------------------------ */

/* a + b. (CPython hands back an operand when the other is empty; identity is not observable: `is` between two str
 * operands is the compile error aot/str-identity.) */
static TPA_UNUSED int tpa_str_concat(tpa_str *a, tpa_str *b, tpa_str **out)
{
    tpa_str *s;
    if (b->len == 0 || a->len == 0) {
        s = b->len == 0 ? a : b;
        tpa_str_retain(s);
        *out = s;
        return 0;
    }
    if (a->len > INT64_MAX - b->len) {
        return tpa_raise(TPA_OverflowError, "strings are too large to concat");
    }
    if (tpa_str__alloc(a->len + b->len, a->kind > b->kind ? a->kind : b->kind, &s)) {
        return -1;
    }
    tpa_str__copy(s, 0, a, 0, a->len);
    tpa_str__copy(s, a->len, b, 0, b->len);
    *out = s;
    return 0;
}

/* `s += b` for a name that owns its reference (the compiler calls it for nothing else): a count of 1 means nothing
 * else holds the string, so it grows in place, as CPython's unicode_concatenate does; otherwise a new string.
 * In place keeps the kind normalised: b's code points fit in s's kind, and s's kind was already the narrowest. */
static TPA_UNUSED int tpa_str_iadd(tpa_str **slot, tpa_str *b)
{
    tpa_str *a = *slot, *r = NULL;
    if (a != NULL && a != b && b->len > 0 && b->kind <= a->kind && !tpa_str__immortal(a)
            && TPA_RC_LOAD(a) == 1) {
        if (a->len > INT64_MAX - b->len
                || a->len + b->len > (INT64_MAX - (int64_t)sizeof(tpa_str)) / a->kind) {
            return a->len > INT64_MAX - b->len ? tpa_raise(TPA_OverflowError, "strings are too large to concat")
                                               : tpa_raise(TPA_MemoryError, "");
        }
        r = (tpa_str *)realloc(a, sizeof(tpa_str) + (size_t)((a->len + b->len) * a->kind));
        if (r == NULL) {
            return tpa_raise(TPA_MemoryError, "");
        }
        tpa_str__copy(r, r->len, b, 0, b->len);
        r->len += b->len;
        *slot = r;
        return 0;
    }
    if (tpa_str_concat(a, b, &r)) {
        return -1;
    }
    tpa_str_release(a);
    *slot = r;
    return 0;
}

/* s * n for an int64 count (the caller turns an int outside 64 bits into CPython's OverflowError first). */
static TPA_UNUSED int tpa_str_repeat(tpa_str *s, int64_t n, tpa_str **out)
{
    tpa_str *r;
    int64_t total, done;
    if (n <= 0 || s->len == 0) {
        *out = &tpa_str__empty;
        return 0;
    }
    if (n == 1) {
        tpa_str_retain(s);
        *out = s;
        return 0;
    }
    if (s->len > INT64_MAX / n) {
        return tpa_raise(TPA_OverflowError, "repeated string is too long");
    }
    total = s->len * n;
    if (tpa_str__alloc(total, s->kind, &r)) {
        return -1;
    }
    memcpy(TPA_STR_DATA(r), TPA_STR_DATA(s), (size_t)(s->len * s->kind));
    done = s->len;
    while (done < total) {
        int64_t k = done <= total - done ? done : total - done;
        memcpy(TPA_STR_DATA(r) + done * s->kind, TPA_STR_DATA(r), (size_t)(k * s->kind));
        done += k;
    }
    *out = r;
    return 0;
}

static TPA_UNUSED int tpa_str_eq(tpa_str *a, tpa_str *b)
{
    if (a == b) {
        return 1;
    }
    if (a->len != b->len || a->kind != b->kind) {
        return 0;
    }
    return memcmp(TPA_STR_DATA(a), TPA_STR_DATA(b), (size_t)(a->len * a->kind)) == 0;
}

/* Negative, zero or positive as a is before, equal to or after b in code point order (CPython's order). */
static TPA_UNUSED int tpa_str_cmp(tpa_str *a, tpa_str *b)
{
    int64_t n = a->len < b->len ? a->len : b->len, i;
    if (a->kind == 1 && b->kind == 1) {
        int c = n > 0 ? memcmp(TPA_STR_DATA(a), TPA_STR_DATA(b), (size_t)n) : 0;
        if (c != 0) {
            return c < 0 ? -1 : 1;
        }
    }
    else {
        for (i = 0; i < n; i++) {
            uint32_t x = tpa_str_at(a, i), y = tpa_str_at(b, i);
            if (x != y) {
                return x < y ? -1 : 1;
            }
        }
    }
    return a->len < b->len ? -1 : (a->len > b->len ? 1 : 0);
}

/* s[i] for an int64 index (an int outside 64 bits is CPython's IndexError, tpa_int_to_index, first). */
static TPA_UNUSED int tpa_str_index(tpa_str *s, int64_t i, tpa_str **out)
{
    if (i < 0) {
        i += s->len;
    }
    if (i < 0 || i >= s->len) {
        return tpa_raise(TPA_IndexError, "string index out of range");
    }
    return tpa_str__char(tpa_str_at(s, i), out);
}

/* A slice bound or step that is an int outside 64 bits: CPython clamps it (_PyEval_SliceIndex). */
static TPA_UNUSED int64_t tpa_int_clamp_index(tpa_int a)
{
    int64_t v;
    if (tpa_int_to_i64(a, &v) == 0) {
        return v;
    }
    return tpa_int__big(a)->neg ? INT64_MIN : INT64_MAX;
}

#ifndef TPA_SLICE_START                 /* (also defined by tp_aot.h for the list slices of tier S2a) */
#define TPA_SLICE_START 1
#define TPA_SLICE_STOP 2
#define TPA_SLICE_STEP 4
#endif

/* s[start:stop:step] with the bounds `has` names (TPA_SLICE_*), as PySlice_Unpack and PySlice_AdjustIndices. */
static TPA_UNUSED int tpa_str_slice(tpa_str *s, int64_t start, int64_t stop, int64_t step, int has, tpa_str **out)
{
    int64_t len = s->len, n = 0, i, k;
    uint32_t maxc = 0;
    tpa_str *r;
    if (!(has & TPA_SLICE_STEP)) {
        step = 1;
    }
    if (step == 0) {
        return tpa_raise(TPA_ValueError, "slice step cannot be zero");
    }
    if (step < -INT64_MAX) {
        step = -INT64_MAX;
    }
    if (!(has & TPA_SLICE_START)) {
        start = step < 0 ? INT64_MAX : 0;
    }
    if (!(has & TPA_SLICE_STOP)) {
        stop = step < 0 ? INT64_MIN : INT64_MAX;
    }
    if (start < 0) {
        start += len;
        if (start < 0) {
            start = step < 0 ? -1 : 0;
        }
    }
    else if (start >= len) {
        start = step < 0 ? len - 1 : len;
    }
    if (stop < 0) {
        stop += len;
        if (stop < 0) {
            stop = step < 0 ? -1 : 0;
        }
    }
    else if (stop >= len) {
        stop = step < 0 ? len - 1 : len;
    }
    if (step < 0) {
        if (stop < start) {
            n = (start - stop - 1) / (0 - step) + 1;
        }
    }
    else if (start < stop) {
        n = (stop - start - 1) / step + 1;
    }
    if (n <= 0) {
        *out = &tpa_str__empty;
        return 0;
    }
    if (step == 1 && n == len) {
        tpa_str_retain(s);
        *out = s;
        return 0;
    }
    if (n == 1) {
        return tpa_str__char(tpa_str_at(s, start), out);
    }
    for (i = 0, k = start; i < n; i++, k += step) {
        uint32_t c = tpa_str_at(s, k);
        maxc = c > maxc ? c : maxc;
    }
    if (tpa_str__alloc(n, tpa_str__kind_of(maxc), &r)) {
        return -1;
    }
    if (step == 1 && r->kind == s->kind) {
        memcpy(TPA_STR_DATA(r), TPA_STR_DATA(s) + start * s->kind, (size_t)(n * s->kind));
    }
    else {
        for (i = 0, k = start; i < n; i++, k += step) {
            tpa_str__put(r, i, tpa_str_at(s, k));
        }
    }
    *out = r;
    return 0;
}

/* The first index of `needle` in `hay`, or -1. A needle of a wider kind holds a code point above every one of hay's,
 * so it is never found. */
static TPA_UNUSED int64_t tpa_str_find(tpa_str *hay, tpa_str *needle)
{
    int64_t i, j, last;
    if (needle->len == 0) {
        return 0;
    }
    if (needle->kind > hay->kind || needle->len > hay->len) {
        return -1;
    }
    last = hay->len - needle->len;
    if (hay->kind == needle->kind) {
        const unsigned char *h = TPA_STR_DATA(hay), *nd = TPA_STR_DATA(needle);
        size_t w = (size_t)needle->kind, nb = (size_t)needle->len * w;
        for (i = 0; i <= last; i++) {
            if (memcmp(h + (size_t)i * w, nd, nb) == 0) {
                return i;
            }
        }
        return -1;
    }
    for (i = 0; i <= last; i++) {
        for (j = 0; j < needle->len && tpa_str_at(hay, i + j) == tpa_str_at(needle, j); j++) {
        }
        if (j == needle->len) {
            return i;
        }
    }
    return -1;
}

static inline int tpa_str_contains(tpa_str *hay, tpa_str *needle) { return tpa_str_find(hay, needle) >= 0; }

/* ------------------------------------------------------------------------------------------
 * Producers: str() and repr()
 * ------------------------------------------------------------------------------------------ */

static TPA_UNUSED int tpa_str_from_i64(int64_t v, tpa_str **out)
{
    char buf[32];
    int n = snprintf(buf, sizeof buf, "%lld", (long long)v);
    return tpa_str_from_ascii(buf, (size_t)n, out);
}

static TPA_UNUSED int tpa_str_from_int(tpa_int a, tpa_str **out)
{
    char *text = NULL;
    size_t n = 0;
    int rc;
    if (tpa_int_to_str(a, &text, &n)) {
        return -1;
    }
    rc = tpa_str_from_ascii(text, n, out);
    free(text);
    return rc;
}

static TPA_UNUSED int tpa_str_from_f64(double v, tpa_str **out)
{
    char buf[48];
    int n = tpa_repr_f64(v, buf);
    return tpa_str_from_ascii(buf, (size_t)n, out);
}

static TPA_UNUSED int tpa_str_from_bool(int v, tpa_str **out)
{
    return v ? tpa_str_from_ascii("True", 4, out) : tpa_str_from_ascii("False", 5, out);
}

/* The length of the escape of `c` in a repr quoted with `quote`, 1 when it stands as itself. */
static int tpa_str__repr_width(uint32_t c, uint32_t quote)
{
    if (c == quote || c == '\\' || c == '\t' || c == '\n' || c == '\r') {
        return 2;
    }
    if (tpa_int__printable(c)) {
        return 1;
    }
    return c <= 0xFFu ? 4 : (c <= 0xFFFFu ? 6 : 10);
}

/* repr(s): single quotes unless s holds ' and no "; escapes for \, the quote, \t \n \r and every code point that is
 * not printable (str.isprintable: \xNN, \uNNNN, \UNNNNNNNN). */
static TPA_UNUSED int tpa_str_repr(tpa_str *s, tpa_str **out)
{
    static const char hex[] = "0123456789abcdef";
    int has_single = 0, has_double = 0;
    uint32_t quote, maxc = '\'';
    int64_t i, n = 2, k = 0;
    tpa_str *r;
    for (i = 0; i < s->len; i++) {
        uint32_t c = tpa_str_at(s, i);
        has_single |= c == '\'';
        has_double |= c == '"';
    }
    quote = (has_single && !has_double) ? (uint32_t)'"' : (uint32_t)'\'';
    for (i = 0; i < s->len; i++) {
        uint32_t c = tpa_str_at(s, i);
        int w = tpa_str__repr_width(c, quote);
        if (n > INT64_MAX - 10) {
            return tpa_raise(TPA_OverflowError, "string is too large to make repr");
        }
        n += w;
        if (w == 1 && c > maxc) {
            maxc = c;
        }
    }
    if (tpa_str__alloc(n, tpa_str__kind_of(maxc), &r)) {
        return -1;
    }
    tpa_str__put(r, k++, quote);
    for (i = 0; i < s->len; i++) {
        uint32_t c = tpa_str_at(s, i);
        int w = tpa_str__repr_width(c, quote), d;
        if (w == 1) {
            tpa_str__put(r, k++, c);
            continue;
        }
        tpa_str__put(r, k++, '\\');
        if (w == 2) {
            tpa_str__put(r, k++, c == '\t' ? 't' : (c == '\n' ? 'n' : (c == '\r' ? 'r' : c)));
            continue;
        }
        tpa_str__put(r, k++, w == 4 ? 'x' : (w == 6 ? 'u' : 'U'));
        for (d = w - 2; d-- > 0;) {
            tpa_str__put(r, k++, (uint32_t)hex[(c >> (4 * d)) & 15u]);
        }
    }
    tpa_str__put(r, k, quote);
    *out = r;
    return 0;
}

/* The built-in round(x, n) of a float, n >= 0 (#443): CPython's double_round (Objects/floatobject.c) writes x with
 * n digits after the point, correctly rounded from its exact value (ties to even on that exact value), and reads
 * the text back: the same two steps here (tpa_format_f64_fixed, then strtod, correctly rounded in the C locale).
 * A NaN, an infinity and a zero are returned as they are. Never fails for n >= 0. Here and not in tp_aot.h, which
 * reads no float with the C library (#450); `float("...")` below reads one the same way. */
static TPA_UNUSED int tpa_math__tp_round_n(double x, double digits, double *out)
{
    char buf[400];
    int n;
    if (!isfinite(x) || x == 0.0) {
        *out = x;
        return 0;
    }
    n = tpa_format_f64_fixed(x, (int)digits, buf);
    buf[n] = '\0';
    *out = strtod(buf, NULL);
    return 0;
}

/* format(v, '.<prec>f') of a float (an f-string field `{v:.Nf}`), as tp_aot.h's print of it. */
static TPA_UNUSED int tpa_str_format_f64_fixed(double v, int prec, tpa_str **out)
{
    char buf[400];
    int n = tpa_format_f64_fixed(v, prec, buf);
    return tpa_str_from_ascii(buf, (size_t)n, out);
}

/* The concatenation of `n` strings at once (an f-string's parts): one allocation of the widest kind. */
static TPA_UNUSED int tpa_str_join(tpa_str *const *parts, size_t n, tpa_str **out)
{
    int64_t len = 0, kind = 1, at = 0;
    size_t i;
    tpa_str *r;
    for (i = 0; i < n; i++) {
        if (parts[i]->len > INT64_MAX - len) {
            return tpa_raise(TPA_OverflowError, "join() result is too long for a Python string");
        }
        len += parts[i]->len;
        kind = parts[i]->kind > kind ? parts[i]->kind : kind;
    }
    if (len == 0) {
        *out = &tpa_str__empty;
        return 0;
    }
    if (tpa_str__alloc(len, kind, &r)) {
        return -1;
    }
    for (i = 0; i < n; i++) {
        tpa_str__copy(r, at, parts[i], 0, parts[i]->len);
        at += parts[i]->len;
    }
    *out = r;
    return 0;
}

/* ------------------------------------------------------------------------------------------
 * Consumers: ord, chr, int(s), sys.argv[i]
 * ------------------------------------------------------------------------------------------ */

static TPA_UNUSED int tpa_str_ord(tpa_str *s, int64_t *out)
{
    char m[128];
    if (s->len != 1) {
        snprintf(m, sizeof m, "ord() expected a character, but string of length %lld found", (long long)s->len);
        return tpa_raise(TPA_TypeError, m);
    }
    *out = (int64_t)tpa_str_at(s, 0);
    return 0;
}

#define TPA_MSG_CHR_RANGE "chr() arg not in range(0x110000)"

static TPA_UNUSED int tpa_str_chr_i64(int64_t v, tpa_str **out)
{
    if (v < 0 || v > 0x10FFFF) {
        return tpa_raise(TPA_ValueError, TPA_MSG_CHR_RANGE);
    }
    return tpa_str__char((uint32_t)v, out);
}

/* chr() of an int that may be outside 64 bits: the same ValueError (observed for chr(2**70) on 3.15.0rc1t). */
static TPA_UNUSED int tpa_str_chr_int(tpa_int a, tpa_str **out)
{
    int64_t v;
    if (tpa_int_to_i64(a, &v) != 0) {
        return tpa_raise(TPA_ValueError, TPA_MSG_CHR_RANGE);
    }
    return tpa_str_chr_i64(v, out);
}

/* int(s): the parser of int(sys.argv[i]), with the reference's message for every string (tpa_int_from_cps). */
static TPA_UNUSED int tpa_str_to_int(tpa_str *s, tpa_int *out)
{
    uint32_t *cps;
    int64_t i;
    int rc;
    cps = (uint32_t *)malloc((size_t)(s->len + 1) * sizeof(uint32_t));
    if (cps == NULL) {
        return tpa_raise(TPA_MemoryError, "");
    }
    for (i = 0; i < s->len; i++) {
        cps[i] = tpa_str_at(s, i);
    }
    rc = tpa_int_from_cps(cps, (size_t)s->len, out);
    free(cps);
    return rc;
}

/* float(s), tier S2c (agent proposal, not owner-confirmed): CPython's float_from_string. Each character is first
 * made ASCII as _PyUnicode_TransformDecimalAndSpaceToASCII makes it (a Unicode space becomes ' ', a Unicode decimal
 * digit its ASCII digit, anything else non-ASCII '?'), surrounding ASCII whitespace is stripped, an underscore is
 * kept out only between two digits (_Py_string_to_number_with_underscores_for_float), and what is left must be
 * `[+-](inf|infinity|nan)` (any case) or `[+-]` digits `[.digits]` or `.digits`, with an optional
 * `(e|E)[+-]digits`; strtod (C locale, correctly rounded; an overflow is +-inf, as CPython gives it) reads it.
 * Anything else: ValueError "could not convert string to float: " + repr(s). */
static int tpa_str__float_invalid(tpa_str *s)
{
    static const char pre[] = "could not convert string to float: ";
    char m[sizeof tpa_exc.msg];
    size_t n = sizeof pre - 1;
    tpa_str *r = NULL;
    int64_t i;
    memcpy(m, pre, n);
    if (tpa_str_repr(s, &r)) {
        return -1;
    }
    for (i = 0; i < r->len; i++) {
        char b4[4];
        size_t w = tpa_int__utf8_put(tpa_str_at(r, i), b4);
        if (n + w >= sizeof m) {
            break;
        }
        memcpy(m + n, b4, w);
        n += w;
    }
    m[n] = '\0';
    tpa_str_release(r);
    return tpa_raise(TPA_ValueError, m);
}

static char tpa_str__float_ascii(uint32_t c)
{
    size_t k;
    if (c < 0x80) {
        return (char)c;
    }
    if (c == 0x85 || c == 0xA0 || c == 0x1680 || (c >= 0x2000 && c <= 0x200A) || c == 0x2028 || c == 0x2029
        || c == 0x202F || c == 0x205F || c == 0x3000) {
        return ' ';
    }
    for (k = 1; k < sizeof tpa_int__nd_zero / sizeof tpa_int__nd_zero[0]; k++) {
        if (c >= tpa_int__nd_zero[k] && c <= tpa_int__nd_zero[k] + 9) {
            return (char)('0' + (c - tpa_int__nd_zero[k]));
        }
    }
    return '?';
}

static int tpa_str__ascii_space(char c)
{
    return c == ' ' || (c >= 9 && c <= 13) || (c >= 0x1C && c <= 0x1F);
}

static int tpa_str__is_digit(char c) { return c >= '0' && c <= '9'; }

static TPA_UNUSED int tpa_str_to_f64(tpa_str *s, double *out)
{
    char *a, *b, *end;
    int64_t i, n = s->len, lo = 0, hi, k = 0, j;
    int ok = 1, digits = 0;
    a = (char *)malloc((size_t)n + 1);
    b = (char *)malloc((size_t)n + 1);
    if (a == NULL || b == NULL) {
        free(a);
        free(b);
        return tpa_raise(TPA_MemoryError, "");
    }
    for (i = 0; i < n; i++) {
        a[i] = tpa_str__float_ascii(tpa_str_at(s, i));
        if (a[i] == '\0') {
            ok = 0;                         /* an embedded NUL is never part of a float */
        }
    }
    hi = n;
    while (lo < hi && tpa_str__ascii_space(a[lo])) {
        lo += 1;
    }
    while (hi > lo && tpa_str__ascii_space(a[hi - 1])) {
        hi -= 1;
    }
    for (i = lo; i < hi && ok; i++) {
        if (a[i] == '_') {
            if (!(i > lo && tpa_str__is_digit(a[i - 1]) && i + 1 < hi && tpa_str__is_digit(a[i + 1]))) {
                ok = 0;
            }
            continue;
        }
        b[k++] = a[i];
    }
    b[k] = '\0';
    /* the grammar */
    j = 0;
    if (ok && (b[j] == '+' || b[j] == '-')) {
        j += 1;
    }
    if (ok) {
        const char *w = b + j;
        size_t rest = (size_t)(k - j), t;
        char low[9];
        for (t = 0; t < rest && t < 8; t++) {
            low[t] = (char)((w[t] >= 'A' && w[t] <= 'Z') ? w[t] + 32 : w[t]);
        }
        low[t] = '\0';
        if ((rest == 3 && (strcmp(low, "inf") == 0 || strcmp(low, "nan") == 0))
            || (rest == 8 && strcmp(low, "infinity") == 0)) {
            j = k;                          /* strtod reads these, in any case */
        }
        else {
            while (j < k && tpa_str__is_digit(b[j])) {
                j += 1;
                digits += 1;
            }
            if (j < k && b[j] == '.') {
                j += 1;
                while (j < k && tpa_str__is_digit(b[j])) {
                    j += 1;
                    digits += 1;
                }
            }
            if (digits == 0) {
                ok = 0;
            }
            if (ok && j < k && (b[j] == 'e' || b[j] == 'E')) {
                int ed = 0;
                j += 1;
                if (j < k && (b[j] == '+' || b[j] == '-')) {
                    j += 1;
                }
                while (j < k && tpa_str__is_digit(b[j])) {
                    j += 1;
                    ed += 1;
                }
                if (ed == 0) {
                    ok = 0;
                }
            }
            if (j != k) {
                ok = 0;
            }
        }
    }
    if (ok && k > 0) {
        *out = strtod(b, &end);
        ok = (end == b + k);
    }
    else {
        ok = 0;
    }
    free(a);
    free(b);
    if (!ok) {
        return tpa_str__float_invalid(s);
    }
    return 0;
}

#if !defined(TPA_LIBRARY)
/* sys.argv[i] for an int64 index, decoded as the reference decodes it (UTF-8 with surrogateescape on POSIX, the
 * UTF-16 `wmain` arguments on Windows); out of range is IndexError("list index out of range"). */
static TPA_UNUSED int tpa_str_argv(int64_t i, tpa_str **out)
{
    int64_t slot;
    size_t n = 0, m;
    uint32_t *cps;
    int rc;
    if (tpa_slot((int64_t)tpa_argc, i, 0, &slot) != 0) {
        return -1;
    }
#if defined(_WIN32)
    while (tpa_wargv[slot][n] != 0) {
        n += 1;
    }
#else
    n = strlen(tpa_argv[slot]);
#endif
    cps = (uint32_t *)malloc((n + 1) * sizeof(uint32_t));
    if (cps == NULL) {
        return tpa_raise(TPA_MemoryError, "");
    }
#if defined(_WIN32)
    m = tpa_int__wide_decode(tpa_wargv[slot], cps);
#else
    m = tpa_int__argv_decode(tpa_argv[slot], n, cps);
#endif
    rc = tpa_str_from_cps(cps, m, out);
    free(cps);
    return rc;
}
#endif

/* ------------------------------------------------------------------------------------------
 * Output. CPython 3.15 runs in UTF-8 mode (observed on 3.15.0rc1t: utf8_mode 1, stdout errors surrogateescape,
 * stderr errors backslashreplace). A write encodes its whole text before any byte of it is written.
 * ------------------------------------------------------------------------------------------ */

static inline int tpa_str__is_surrogate(uint32_t c) { return c >= 0xD800u && c <= 0xDFFFu; }

/* 0 when s encodes to UTF-8 with surrogateescape; otherwise CPython's UnicodeEncodeError. The encoder takes a run of
 * consecutive surrogates at once: the escapable ones (U+DC80..U+DCFF) at its start become bytes, and the error
 * covers the run from the first one that is not escapable to the run's end (stringlib/codecs.h, surrogateescape). */
static int tpa_str__raise_unicode(int kind, const char *m, const char *cls, tpa_str *obj, int obj_is_bytes,
                                  int64_t start, int64_t end, const char *why);
static int tpa_str__check_utf8(tpa_str *s)
{
    int64_t i = 0, end, k;
    char m[160];
    if (s->kind == 1) {
        return 0;
    }
    while (i < s->len) {
        if (!tpa_str__is_surrogate(tpa_str_at(s, i))) {
            i += 1;
            continue;
        }
        end = i + 1;
        while (end < s->len && tpa_str__is_surrogate(tpa_str_at(s, end))) {
            end += 1;
        }
        for (k = i; k < end && tpa_str_at(s, k) >= 0xDC80u && tpa_str_at(s, k) <= 0xDCFFu; k++) {
        }
        if (k < end) {
            if (end - k == 1) {
                snprintf(m, sizeof m, "'utf-8' codec can't encode character '\\u%04x' in position %lld: "
                         "surrogates not allowed", (unsigned)tpa_str_at(s, k), (long long)k);
            }
            else {
                snprintf(m, sizeof m, "'utf-8' codec can't encode characters in position %lld-%lld: "
                         "surrogates not allowed", (long long)k, (long long)(end - 1));
            }
            return tpa_str__raise_unicode(TPA_UnicodeEncodeError, m, "UnicodeEncodeError", s, 0, k, end,
                                          "surrogates not allowed");
        }
        i = end;
    }
    return 0;
}

/* Writes s to `f` as UTF-8; a surrogate becomes its raw byte (`escape`, surrogateescape: only U+DC80..U+DCFF reach
 * here, tpa_str__check_utf8 ran first) or its backslash escape (backslashreplace). */
#if defined(_WIN32)
/* Tier S2a (design 4.3.2, Windows console): when standard output or error is a console, CPython writes it through
 * _WindowsConsoleIO, as UTF-16 (WriteConsoleW) decoded from the UTF-8 the text encoded to, so a raw surrogateescape
 * byte shows as U+FFFD. A pipe or a file gets the UTF-8 bytes. Whether a stream is a console is asked once. stdio is
 * flushed first, so the numbers and text written through it keep their order with this text. 1: written here. */
static int tpa_str__console_write(FILE *f, const char *p, size_t n)
{
    static int is_console[2] = {-1, -1};
    int which = f == stderr ? 1 : 0;
    HANDLE h;
    DWORD mode, done;
    wchar_t w[4096];
    int units;
    if (f != stdout && f != stderr) {
        return 0;
    }
    h = GetStdHandle(which ? STD_ERROR_HANDLE : STD_OUTPUT_HANDLE);
    if (is_console[which] < 0) {
        is_console[which] = (h != NULL && h != INVALID_HANDLE_VALUE && GetConsoleMode(h, &mode)) ? 1 : 0;
    }
    if (!is_console[which]) {
        return 0;
    }
    fflush(f);
    if (n == 0) {
        return 1;
    }
    units = MultiByteToWideChar(CP_UTF8, 0, p, (int)n, w, (int)(sizeof w / sizeof w[0]));
    if (units > 0) {
        WriteConsoleW(h, w, (DWORD)units, &done, NULL);
    }
    return 1;
}
#endif

static void tpa_str__flush_text(FILE *f, const char *p, size_t n)
{
#if defined(_WIN32)
    if (tpa_str__console_write(f, p, n)) {
        return;
    }
#endif
    fwrite(p, 1, n, f);
}

static void tpa_str__write(tpa_str *s, FILE *f, int escape)
{
    static const char hex[] = "0123456789abcdef";
    char buf[4096];
    size_t n = 0;
    int64_t i;
    for (i = 0; i < s->len; i++) {
        uint32_t c = tpa_str_at(s, i);
        if (n > sizeof buf - 8) {
            tpa_str__flush_text(f, buf, n);
            n = 0;
        }
        if (!tpa_str__is_surrogate(c)) {
            n += tpa_int__utf8_put(c, buf + n);
        }
        else if (escape) {
            buf[n++] = (char)(c & 0xFFu);
        }
        else {
            buf[n++] = '\\';
            buf[n++] = 'u';
            buf[n++] = hex[(c >> 12) & 15u];
            buf[n++] = hex[(c >> 8) & 15u];
            buf[n++] = hex[(c >> 4) & 15u];
            buf[n++] = hex[c & 15u];
        }
    }
    tpa_str__flush_text(f, buf, n);
}

/* print's share of a str argument, and sys.stdout.write(s) (whose value is len(s)). */
static TPA_UNUSED int tpa_str_print(tpa_str *s)
{
    if (tpa_str__check_utf8(s)) {
        return -1;
    }
    tpa_str__write(s, stdout, 1);
    return 0;
}

#if !defined(TPA_LIBRARY)
/* Standard input (#443). CPython 3.15 reads it as UTF-8 with surrogateescape (UTF-8 mode, observed on 3.15.0rc1t), and
 * ends a line at LF only; on Windows CR LF and CR are read as LF (create_stdio: newline None there, "\n" elsewhere). A line
 * is read under the stream's lock. */
#if defined(_WIN32)
#define tpa_stdin__lock() _lock_file(stdin)
#define tpa_stdin__unlock() _unlock_file(stdin)

/* One byte. A console gives UTF-16, which arrives here as UTF-8; a line that starts with Ctrl-Z is the end. */
static int tpa_stdin__byte(void)
{
    static int console = -1;
    static char buf[4096];
    static int n = 0, at = 0;
    static wchar_t high = 0;
    if (console < 0) {
        DWORD mode;
        HANDLE h = GetStdHandle(STD_INPUT_HANDLE);
        console = (h != NULL && h != INVALID_HANDLE_VALUE && GetConsoleMode(h, &mode)) ? 1 : 0;
        if (!console) {
            _setmode(_fileno(stdin), _O_BINARY);
        }
    }
    if (!console) {
        return _getc_nolock(stdin);
    }
    while (at >= n) {
        wchar_t w[1024];
        DWORD got = 0, k = 0;
        if (high != 0) {
            w[k++] = high;
            high = 0;
        }
        if (!ReadConsoleW(GetStdHandle(STD_INPUT_HANDLE), w + k, 1000, &got, NULL) || got == 0 || w[k] == 0x1A) {
            return EOF;
        }
        got += k;
        if (w[got - 1] >= 0xD800 && w[got - 1] <= 0xDBFF) {
            high = w[--got];
        }
        at = 0;
        n = WideCharToMultiByte(CP_UTF8, 0, w, (int)got, buf, (int)sizeof buf, NULL, NULL);
    }
    return (unsigned char)buf[at++];
}

static int tpa_stdin__next(void)
{
    static int after_cr = 0;
    int c = tpa_stdin__byte();
    if (after_cr && c == '\n') {
        c = tpa_stdin__byte();
    }
    after_cr = c == '\r';
    return after_cr ? '\n' : c;
}
#else
#define tpa_stdin__lock() flockfile(stdin)
#define tpa_stdin__unlock() funlockfile(stdin)
#define tpa_stdin__next() getc_unlocked(stdin)
#endif

/* what: 0 input() (the line without its newline, EOFError at the end), 1 sys.stdin.readline(), 2 sys.stdin.read(). What was
 * printed is flushed first: a terminal shows it before the program waits. */
static TPA_UNUSED int tpa_stdin_read(int what, tpa_str **out)
{
    char *p = NULL;
    uint32_t *cps;
    size_t n = 0, cap = 0, m;
    int c = 0, rc, failed;
    fflush(stderr);
    fflush(stdout);
    tpa_stdin__lock();
    while ((what == 2 || c != '\n') && (c = tpa_stdin__next()) != EOF) {
        if (n == cap) {
            char *q = (char *)realloc(p, cap = cap ? cap * 2 : 128);
            if (q == NULL) {
                tpa_stdin__unlock();
                free(p);
                return tpa_raise(TPA_MemoryError, "");
            }
            p = q;
        }
        p[n++] = (char)c;
    }
    failed = ferror(stdin);
    if (c == EOF) {
        clearerr(stdin);            /* a terminal can go on after its end */
    }
    tpa_stdin__unlock();
    if (failed) {
        free(p);
        return tpa_raise(TPA_RuntimeError, "input(): lost sys.stdin");
    }
    if (n == 0) {
        free(p);
        return what == 0 ? tpa_raise(TPA_EOFError, "EOF when reading a line") : tpa_str_from_ascii("", 0, out);
    }
    if (what == 0 && p[n - 1] == '\n') {
        n -= 1;
    }
    cps = (uint32_t *)malloc((n + 1) * sizeof(uint32_t));
    if (cps == NULL) {
        free(p);
        return tpa_raise(TPA_MemoryError, "");
    }
    m = tpa_int__argv_decode(p, n, cps);
    rc = tpa_str_from_cps(cps, m, out);
    free(cps);
    free(p);
    return rc;
}
#endif

/* sys.stderr.write(s): backslashreplace, nothing to refuse. */
static TPA_UNUSED void tpa_str_write_err(tpa_str *s)
{
    tpa_str__write(s, stderr, 0);
}

/* Tier S3a (design 4.3.3): `raise C(text)` of a built-in class. The record keeps the text (a new reference); `msg`
 * keeps its UTF-8 cut at 1023 bytes for the library's last_error (a surrogate as its backslash escape, a NUL ends
 * it). Returns -1 like tpa_raise. */
static void tpa_str__exc_drop(tpa_str *s)
{
    tpa_str_release(s);
}

/* The uncaught report: `Class: text`, or `Class` when the text is empty, then a newline (CPython's last stderr line;
 * the text is written as stderr writes it, a surrogate backslash-escaped). */
static void tpa_str__exc_write(tpa_str *s)
{
    fputs(tpa_exc_name(tpa_exc.kind), stderr);
    if (s->len > 0) {
        fputs(": ", stderr);
        tpa_str__write(s, stderr, 0);
    }
    fputc('\n', stderr);
    fflush(stderr);
}

static TPA_UNUSED int tpa_raise_str(int kind, tpa_str *text)
{
    static const char hex[] = "0123456789abcdef";
    size_t n = 0;
    int64_t i;
    tpa_exc_text_drop = tpa_str__exc_drop;
    tpa_exc_text_write = tpa_str__exc_write;
    tpa_exc_clear_text();
    tpa_exc.kind = kind;
    tpa_exc.argk = kind == TPA_KeyError ? 3 : 1;         /* `raise C()` is tpa_raise(kind, ""): no argument */
    for (i = 0; i < text->len && n + 6 < sizeof tpa_exc.msg; i++) {
        uint32_t c = tpa_str_at(text, i);
        if (c == 0) {
            break;
        }
        if (tpa_str__is_surrogate(c)) {
            tpa_exc.msg[n++] = '\\';
            tpa_exc.msg[n++] = 'u';
            tpa_exc.msg[n++] = hex[(c >> 12) & 15u];
            tpa_exc.msg[n++] = hex[(c >> 8) & 15u];
            tpa_exc.msg[n++] = hex[(c >> 4) & 15u];
            tpa_exc.msg[n++] = hex[c & 15u];
        }
        else if (n + 4 < sizeof tpa_exc.msg) {
            n += tpa_int__utf8_put(c, tpa_exc.msg + n);
        }
    }
    tpa_exc.msg[n] = '\0';
    tpa_str_retain(text);
    tpa_exc.text = text;
    return -1;
}

/* Tier S3d: `raise E(...)` of a user exception class: the record takes a reference to the object, and its text and argument
 * kind (the hidden fields of the object, set by `__init__`). */
static TPA_UNUSED int tpa_raise_obj(int kind, void *obj)
{
    tpa_exc_hdr *h = (tpa_exc_hdr *)obj;
    tpa_str *text = h->text;
    int64_t argk = h->argk;
    TPA_RC_INC(h);                      /* held before the exception it replaces (maybe this object) is given up */
    if (text != NULL) {
        tpa_raise_str(kind, text);
    }
    else {
        tpa_raise(kind, "");
    }
    tpa_exc.argk = (int)argk;
    tpa_exc.obj = obj;
    return -1;
}

/* The exit status of a SystemExit record of argk 5: its text is the decimal of the status, or (tier S3e) CPython's `str`
 * of the code: `''` / `'None'` / `'False'` 0, `'True'` 1, an int the low 32 bits of its value, past 64 bits -1 (CPython's
 * PyLong_AsLong overflow). */
static TPA_UNUSED int tpa_exit_status_of(const char *m)
{
    long long v;
    char *end = NULL;
    if (strcmp(m, "True") == 0) {
        return 1;
    }
    if (m[0] == '\0' || strcmp(m, "None") == 0 || strcmp(m, "False") == 0) {
        return 0;
    }
    errno = 0;
    v = strtoll(m, &end, 10);
    if (errno == ERANGE) {
        return -1;
    }
    return (int)(uint32_t)(uint64_t)v;
}

#if !defined(TPA_LIBRARY)
/* `sys.exit("message")` (and `raise SystemExit("message")`): the text and a newline to standard error, status 1. */
static TPA_UNUSED void tpa_exit_str(tpa_str *s)
{
    tpa_str__write(s, stderr, 0);
    fputc('\n', stderr);
    tpa_exit_status(1);
}

/* Tier S3c: `sys.exit(n)` in a program with a `finally` is a SystemExit that unwinds first. The record keeps the status
 * as decimal text (argk 5) or the message of `sys.exit("message")` (argk 6, in `tpa_exc.text`); the entry ends the
 * process with it once every frame has released what it holds. */
static TPA_UNUSED int tpa_raise_exit(int status)
{
    char b[16];
    snprintf(b, sizeof b, "%d", status);
    tpa_raise(TPA_SystemExit, b);
    tpa_exc.argk = 5;
    return -1;
}

/* Tier S3e: `sys.exit(n)` whose record keeps CPython's `str` of the code, the exact decimal (an `__exit__` reads it). */
static TPA_UNUSED int tpa_raise_exit_i64(int64_t code)
{
    char b[24];
    snprintf(b, sizeof b, "%lld", (long long)code);
    tpa_raise(TPA_SystemExit, b);
    tpa_exc.argk = 5;
    return -1;
}

static TPA_UNUSED void tpa_exit_pending(void)
{
    int status;
    if (tpa_exc.argk == 6 && tpa_exc.text != NULL) {
        tpa_str__write(tpa_exc.text, stderr, 0);
        fputc('\n', stderr);
        status = 1;
    }
    else {
        status = tpa_exit_status_of(tpa_exc.msg);
    }
    {                                   /* PR-D1b: the frames SystemExit kept are released (their `__del__` runs) first */
        tpa_keep *k = tpa_exc.keep;
        tpa_exc.keep = NULL;
        tpa_keep_free(k);
    }
    tpa_exit_status(status);
}
#endif


/* Is c one of the code points of `set`? (strip's `chars`) */
static TPA_UNUSED int tpa_str__has(tpa_str *set, uint32_t c)
{
    int64_t i;
    for (i = 0; i < set->len; i++) {
        if (tpa_str_at(set, i) == c) {
            return 1;
        }
    }
    return 0;
}

/* ------------------------------------------------------------------------------------------
 * Tier S1b: the minimal list of str (what `split` and `join` need: a display, indexing, len, iteration, repr). A
 * counted object that owns one reference to each element; it never changes length in S1b (growth is tier S2,
 * which generalises this type). Same header order as tpa_i64_list: the count, then the length.
 * ------------------------------------------------------------------------------------------ */
#if defined(TPA_GROW_STR)
/* Tier S2a: the growable layout of a list of str (tp_aot.h, "Native lists"), for a program that changes the length
 * of one; a NULL-free block of owned references in [0, len). */
typedef struct tpa_str_list {
    tpa_rc_t rc;
    int64_t len;
    int64_t cap;
#if defined(TPA_THREADS)
    tpa_int_list_lock_t lock;               /* 0 free, 1 held; see "Threads" below */
#endif
    tpa_str **d;
} tpa_str_list;
#else
typedef struct tpa_str_list {
    tpa_rc_t rc;
    int64_t len;
#if defined(TPA_THREADS)
    tpa_int_list_lock_t lock;               /* 0 free, 1 held; see "Threads" below */
#endif
    tpa_str *d[];
} tpa_str_list;
#endif

/* Threads (library ABI version 5; leader decision 2026-11-30, not owner-confirmed; the helpers are an agent proposal).
 * Under TPA_THREADS (a library build) a list of str may be shared by threads: the caller's <p>_str_list_set and a
 * call that reads or stores into the same list. A slot is read ("load the pointer, then retain it") and written ("put
 * the new pointer, release the old one") in several steps, so each list carries the spin lock of tp_aot_int.h's
 * big-capable list (the same flag type, acquire and release, pause and yield). Every function of this header that
 * reads or writes the items of a list holds it: a single item (get, store), a loop that neither allocates nor
 * records an error nor takes another lock (contains, count, index, reverse; a comparison of two lists takes both
 * locks in address order), or, for anything that allocates or calls out (repr, join, concatenation, repetition,
 * slices, extend's source, set(), sort), a PIN: a private copy made under the lock (each item retained, nothing
 * allocated under it), worked on, released. A sort writes its sorted copy back under the lock, exchanging each slot,
 * and releases the old items after the unlock. A list that crosses the library boundary never changes length
 * (aot/library-resize), so the length is not under the lock. Without TPA_THREADS the field and every helper are
 * absent and the code is what it was. */
#if defined(TPA_THREADS)
static inline void tpa_str_list__lock(const tpa_str_list *l)
{
    tpa_int_list_lock_t *f = &((tpa_str_list *)l)->lock;      /* the lock is not part of the list's value */
    unsigned spins = 0;
#if defined(TPA_SHARED)
    if (tpa__io_is_held(l)) {                 /* T1c: the generated code holds it around the whole operation */
        return;
    }
#endif
    while (!TPA_INT_LIST__LOCK_TRY(f)) {
        TPA_INT_LIST__RELAX();
        if (++spins >= 64u) {
            TPA_INT_LIST__YIELD();
            spins = 0;
        }
    }
}

static inline void tpa_str_list__unlock(const tpa_str_list *l)
{
#if defined(TPA_SHARED)
    if (tpa__io_is_held(l)) {
        return;
    }
#endif
    TPA_INT_LIST__LOCK_CLEAR(&((tpa_str_list *)l)->lock);
}

/* Both lists' locks, the lower address first (no two threads wait on each other); one lock when a == b. */
static inline void tpa_str_list__lock2(const tpa_str_list *a, const tpa_str_list *b)
{
    if (a == b) {
        tpa_str_list__lock(a);
    }
    else if ((uintptr_t)a < (uintptr_t)b) {
        tpa_str_list__lock(a);
        tpa_str_list__lock(b);
    }
    else {
        tpa_str_list__lock(b);
        tpa_str_list__lock(a);
    }
}

static inline void tpa_str_list__unlock2(const tpa_str_list *a, const tpa_str_list *b)
{
    tpa_str_list__unlock(a);
    if (a != b) {
        tpa_str_list__unlock(b);
    }
}
#define TPA_STR_LIST__LOCK(l) tpa_str_list__lock(l)
#define TPA_STR_LIST__UNLOCK(l) tpa_str_list__unlock(l)
#define TPA_STR_LIST__LOCK2(a, b) tpa_str_list__lock2((a), (b))
#define TPA_STR_LIST__UNLOCK2(a, b) tpa_str_list__unlock2((a), (b))
#else
#define TPA_STR_LIST__LOCK(l) ((void)0)
#define TPA_STR_LIST__UNLOCK(l) ((void)0)
#define TPA_STR_LIST__LOCK2(a, b) ((void)0)
#define TPA_STR_LIST__UNLOCK2(a, b) ((void)0)
#endif

static TPA_UNUSED int tpa_str_list__alloc(int64_t n, tpa_str_list **out)
{
    tpa_str_list *l;
    if (n < 0 || n > (INT64_MAX - (int64_t)sizeof(tpa_str_list)) / (int64_t)sizeof(tpa_str *)) {
        return tpa_raise(TPA_MemoryError, "");
    }
#if defined(TPA_GROW_STR)
    l = (tpa_str_list *)calloc(1, sizeof(tpa_str_list));
    if (l == NULL) {
        return tpa_raise(TPA_MemoryError, "");
    }
    if (n > 0) {
        l->d = (tpa_str **)calloc((size_t)n, sizeof(tpa_str *));
        if (l->d == NULL) {
            free(l);
            return tpa_raise(TPA_MemoryError, "");
        }
    }
    l->cap = n;
#else
    l = (tpa_str_list *)calloc(1, sizeof(tpa_str_list) + (size_t)n * sizeof(tpa_str *));
    if (l == NULL) {
        return tpa_raise(TPA_MemoryError, "");
    }
#endif
    l->rc = 1;
    l->len = n;
    *out = l;
    return 0;
}

static inline void tpa_str_list_retain(tpa_str_list *l)
{
    if (l != NULL) {
        TPA_RC_INC(l);
    }
}

static TPA_UNUSED void tpa_str_list_release(tpa_str_list *l)
{
    int64_t i;
    if (l != NULL && TPA_RC_DEC_IS_ZERO(l)) {
        for (i = 0; i < l->len; i++) {
            tpa_str_release(l->d[i]);
        }
#if defined(TPA_GROW_STR)
        free(l->d);
#endif
        free(l);
    }
}

#if defined(TPA_THREADS)
/* A PIN of l (see Threads above): a private list of the same items, each retained under l's lock (allocated before
 * it); MemoryError on failure. */
static TPA_UNUSED int tpa_str_list__pin(const tpa_str_list *l, tpa_str_list **out)
{
    int64_t i;
    if (tpa_str_list__alloc(l->len, out)) {
        return -1;
    }
    TPA_STR_LIST__LOCK(l);
    for (i = 0; i < l->len; i++) {
        tpa_str_retain(l->d[i]);
        (*out)->d[i] = l->d[i];
    }
    TPA_STR_LIST__UNLOCK(l);
    return 0;
}

/* The items of the pin `p` (as long as l) become l's: each slot exchanged under l's lock, then the old items, now in
 * p, released with p after the unlock. */
static TPA_UNUSED void tpa_str_list__write_back(tpa_str_list *l, tpa_str_list *p)
{
    int64_t i;
    TPA_STR_LIST__LOCK(l);
    for (i = 0; i < l->len; i++) {
        tpa_str *t = l->d[i];
        l->d[i] = p->d[i];
        p->d[i] = t;
    }
    TPA_STR_LIST__UNLOCK(l);
    tpa_str_list_release(p);
}
#endif

static inline void tpa_str_list_set(tpa_str_list **slot, tpa_str_list *v)
{
    tpa_str_list_retain(v);
    tpa_str_list_release(*slot);
    *slot = v;
}

static inline void tpa_str_list_clear(tpa_str_list **slot)
{
    tpa_str_list_release(*slot);
    *slot = NULL;
}

/* [parts[0], ..., parts[n-1]] (borrowed parts: each is retained). */
static TPA_UNUSED int tpa_str_list_from(tpa_str *const *parts, int64_t n, tpa_str_list **out)
{
    int64_t i;
    if (tpa_str_list__alloc(n, out)) {
        return -1;
    }
    for (i = 0; i < n; i++) {
        tpa_str_retain(parts[i]);
        (*out)->d[i] = parts[i];
    }
    return 0;
}

/* l[i]: a new reference (list semantics: negative from the end, IndexError("list index out of range")). */
static TPA_UNUSED int tpa_str_list_get(tpa_str_list *l, int64_t i, tpa_str **out)
{
    int64_t slot;
    if (tpa_slot(l->len, i, 0, &slot)) {
        return -1;
    }
    TPA_STR_LIST__LOCK(l);
    tpa_str_retain(l->d[slot]);
    *out = l->d[slot];
    TPA_STR_LIST__UNLOCK(l);
    return 0;
}

/* Tier S2a: l[i] = v (v borrowed): the new reference is held before the old one is released; IndexError("list
 * assignment index out of range"). */
static TPA_UNUSED int tpa_str_list_store(tpa_str_list *l, int64_t i, tpa_str *v)
{
    int64_t slot;
    tpa_str *old;
    if (tpa_slot(l->len, i, 1, &slot)) {
        return -1;
    }
    tpa_str_retain(v);
    TPA_STR_LIST__LOCK(l);
    old = l->d[slot];
    l->d[slot] = v;
    TPA_STR_LIST__UNLOCK(l);
    tpa_str_release(old);           /* (after the unlock: a release may free) */
    return 0;
}

/* Tier S2a: searching a list of str (index / count / in), equality as str ==; the value is borrowed. index formats the
 * value: ValueError("list.index(x): x not in list") as CPython 3.14 and later. */
static TPA_UNUSED int tpa_str_list_contains(const tpa_str_list *l, tpa_str *v)
{
    int64_t i;
    int found = 0;
    TPA_STR_LIST__LOCK(l);
    for (i = 0; i < l->len && !found; i++) {
        found = tpa_str_eq(l->d[i], v);
    }
    TPA_STR_LIST__UNLOCK(l);
    return found;
}

static TPA_UNUSED int64_t tpa_str_list_count(const tpa_str_list *l, tpa_str *v)
{
    int64_t i, k = 0;
    TPA_STR_LIST__LOCK(l);
    for (i = 0; i < l->len; i++) {
        k += tpa_str_eq(l->d[i], v) ? 1 : 0;
    }
    TPA_STR_LIST__UNLOCK(l);
    return k;
}

static TPA_UNUSED int tpa_str_list_index(const tpa_str_list *l, tpa_str *v, int64_t *out)
{
    int64_t i, at = -1;
    TPA_STR_LIST__LOCK(l);
    for (i = 0; i < l->len && at < 0; i++) {
        if (tpa_str_eq(l->d[i], v)) {
            at = i;
        }
    }
    TPA_STR_LIST__UNLOCK(l);
    if (at >= 0) {
        *out = at;
        return 0;
    }
    return tpa_raise(TPA_ValueError, "list.index(x): x not in list");
}

#if defined(TPA_GROW_STR)
static int tpa_str_list__resize(tpa_str_list *l, int64_t n)
{
    uint64_t want;
    tpa_str **d;
    if (TPA__RESIZE_IN_PLACE && l->cap >= n && n >= (l->cap >> 1)) {
        l->len = n;
        return 0;
    }
    want = ((uint64_t)n + ((uint64_t)n >> 3) + 6u) & ~(uint64_t)3;
    if ((uint64_t)(n - l->len) > want - (uint64_t)n) {
        want = ((uint64_t)n + 3u) & ~(uint64_t)3;
    }
    if (n == 0) {
        want = 0;
    }
    if (want > (uint64_t)(SIZE_MAX / sizeof(tpa_str *)) || want > (uint64_t)INT64_MAX) {
        return tpa_raise(TPA_MemoryError, "");
    }
    if (want == 0) {
        free(l->d);
        d = NULL;
    }
    else {
        d = (tpa_str **)tpa__list_realloc(l->d, (size_t)want * sizeof(tpa_str *),
                                          (size_t)(l->len < n ? l->len : n) * sizeof(tpa_str *));
        if (d == NULL) {
            if (n < l->len) {           /* a shrink keeps the old block, which holds n items: no record */
                l->len = n;
                return 1;
            }
            return tpa_raise(TPA_MemoryError, "");
        }
    }
    l->d = d;
    l->cap = (int64_t)want;
    l->len = n;
    return 0;
}

static TPA_UNUSED int tpa_str_list_append(tpa_str_list *l, tpa_str *v)
{
    if (tpa_str_list__resize(l, l->len + 1)) {
        return -1;
    }
    tpa_str_retain(v);
    l->d[l->len - 1] = v;
    return 0;
}

static TPA_UNUSED int tpa_str_list_insert(tpa_str_list *l, int64_t i, tpa_str *v)
{
    int64_t n = l->len;
    if (i < 0) {
        i += n;
        if (i < 0) {
            i = 0;
        }
    }
    if (i > n) {
        i = n;
    }
    if (tpa_str_list__resize(l, n + 1)) {
        return -1;
    }
    memmove(l->d + i + 1, l->d + i, (size_t)(n - i) * sizeof(tpa_str *));
    tpa_str_retain(v);
    l->d[i] = v;
    return 0;
}

static TPA_UNUSED int tpa_str_list__extend(tpa_str_list *l, const tpa_str_list *o)
{
    int64_t n = l->len, m = o->len, k;
    if (m == 0) {
        return 0;
    }
    if (tpa_str_list__resize(l, n + m)) {
        return -1;
    }
    for (k = 0; k < m; k++) {
        tpa_str_retain(o->d[k]);
        l->d[n + k] = o->d[k];
    }
    return 0;
}

/* list.clear() (tpa_str_list_clear is the slot helper above) */
static TPA_UNUSED void tpa_str_list_lclear(tpa_str_list *l)
{
    int64_t i, n = l->len;
    tpa_str **d = l->d;
    l->d = NULL;
    l->len = 0;
    l->cap = 0;
    for (i = 0; i < n; i++) {
        tpa_str_release(d[i]);
    }
    free(d);
}

static TPA_UNUSED int tpa_str_list_pop(tpa_str_list *l, int has_index, int64_t i, tpa_str **out)
{
    int64_t n = l->len;
    tpa_str *v;
    if (n == 0) {
        return tpa_raise(TPA_IndexError, "pop from empty list");
    }
    if (!has_index) {
        i = n - 1;
    }
    if (i < 0) {
        i += n;
    }
    if (i < 0 || i >= n) {
        return tpa_raise(TPA_IndexError, "pop index out of range");
    }
    v = l->d[i];
    memmove(l->d + i, l->d + i + 1, (size_t)(n - i - 1) * sizeof(tpa_str *));
    if (tpa_str_list__resize(l, n - 1)) {
        l->len = n - 1;
    }
    tpa_str_release(*out);
    *out = v;                               /* the reference moves out of the list */
    return 0;
}

#define TPA__STR_RET(x) tpa_str_retain(x)
#define TPA__STR_REL(x) tpa_str_release(x)
TPA__DEF_LIST_SPLICE(tpa_str_list__sp_, tpa_str_list, tpa_str *, TPA__STR_RET, TPA__STR_REL, tpa_str_list__resize, TPA__NO_DOWN)
#define tpa_str_list_delitem tpa_str_list__sp_delitem
#define tpa_str_list_delslice tpa_str_list__sp_delslice
#if defined(TPA_THREADS)
static TPA_UNUSED int tpa_str_list_setslice(tpa_str_list *l, int64_t start, int64_t stop, int64_t step, int has,
                                            const tpa_str_list *o)
{
    tpa_str_list *p = NULL;
    int rc;
    if (tpa_str_list__pin(o, &p)) {
        return -1;
    }
    rc = tpa_str_list__sp_setslice(l, start, stop, step, has, p);
    tpa_str_list_release(p);
    return rc;
}
static TPA_UNUSED int tpa_str_list_extend(tpa_str_list *l, const tpa_str_list *o)
{
    tpa_str_list *p = NULL;
    int rc;
    if (tpa_str_list__pin(o, &p)) {
        return -1;
    }
    rc = tpa_str_list__extend(l, p);
    tpa_str_list_release(p);
    return rc;
}
#else
#define tpa_str_list_setslice tpa_str_list__sp_setslice
#define tpa_str_list_extend tpa_str_list__extend
#endif

static TPA_UNUSED int tpa_str_list_remove(tpa_str_list *l, tpa_str *v)
{
    int64_t i;
    tpa_str *got = NULL;
    for (i = 0; i < l->len; i++) {
        if (tpa_str_eq(l->d[i], v)) {
            tpa_str_list_pop(l, 1, i, &got);
            tpa_str_release(got);
            return 0;
        }
    }
    return tpa_raise(TPA_ValueError, "list.remove(x): x not in list");
}
#endif

#define TPA__OWN_STR(slot, v) ((slot) = (v))
/* Tier S2a: a + b, a * n and a[start:stop:step] of lists of str: new lists, each item retained (the slots of a fresh list
 * hold NULL until written, so a failure releases what was written). */
static TPA_UNUSED int tpa_str_list__concat(const tpa_str_list *a, const tpa_str_list *b, tpa_str_list **out)
{
    int64_t i;
    if (a->len > INT64_MAX - b->len) {
        return tpa_raise(TPA_MemoryError, "");
    }
    if (tpa_str_list__alloc(a->len + b->len, out)) {
        return -1;
    }
    for (i = 0; i < a->len; i++) {
        tpa_str_retain(a->d[i]);
        TPA__OWN_STR((*out)->d[i], a->d[i]);
    }
    for (i = 0; i < b->len; i++) {
        tpa_str_retain(b->d[i]);
        TPA__OWN_STR((*out)->d[a->len + i], b->d[i]);
    }
    return 0;
}

static TPA_UNUSED int tpa_str_list__repeat(const tpa_str_list *a, int64_t n, tpa_str_list **out)
{
    int64_t total, k;
    if (tpa__repeat_size(a->len, n, &total) || tpa_str_list__alloc(total, out)) {
        return -1;
    }
    for (k = 0; k < total; k++) {
        tpa_str_retain(a->d[k % a->len]);
        TPA__OWN_STR((*out)->d[k], a->d[k % a->len]);
    }
    return 0;
}

static TPA_UNUSED int tpa_str_list__slice(const tpa_str_list *a, int64_t start, int64_t stop, int64_t step, int has, tpa_str_list **out)
{
    int64_t first, by, n, k;
    if (tpa__slice(a->len, start, stop, step, has, &first, &by, &n) || tpa_str_list__alloc(n, out)) {
        return -1;
    }
    for (k = 0; k < n; k++) {
        tpa_str_retain(a->d[first + k * by]);
        TPA__OWN_STR((*out)->d[k], a->d[first + k * by]);
    }
    return 0;
}

/* Tier S2a: a op b of two lists of str (as tpa_i64_cmp; items by str == and code-point order) */
static TPA_UNUSED int tpa_str_list_cmp(const tpa_str_list *a, const tpa_str_list *b, int op)
{
    int64_t i, n = a->len < b->len ? a->len : b->len;
    int c = a->len < b->len ? -1 : a->len > b->len ? 1 : 0, ne = 0;
    TPA_STR_LIST__LOCK2(a, b);
    for (i = 0; i < n; i++) {
        if (!tpa_str_eq(a->d[i], b->d[i])) {
            ne = 1;
            c = tpa_str_cmp(a->d[i], b->d[i]);
            break;
        }
    }
    TPA_STR_LIST__UNLOCK2(a, b);
    if (ne && op <= 1) {
        return op == 1;
    }
    return tpa__cmp_outcome(op, c);
}

static TPA_UNUSED void tpa_str_list_reverse(tpa_str_list *l)
{
    int64_t i, j;
    TPA_STR_LIST__LOCK(l);
    for (i = 0, j = l->len - 1; i < j; i++, j--) {
        tpa_str *t = l->d[i];
        l->d[i] = l->d[j];
        l->d[j] = t;
    }
    TPA_STR_LIST__UNLOCK(l);
}

/* Tier S2c: list.sort() of a list[str], CPython's listsort (TPA__DEF_SORT in tp_aot.h) in code point order */
#define TPA__LT_STR(a, b) (tpa_str_cmp((a), (b)) < 0)
TPA__DEF_SORT(tpa_sort_str, tpa_str *, TPA__LT_STR)
static TPA_UNUSED int tpa_str_list_sort(tpa_str_list *l, int reverse)
{
#if defined(TPA_THREADS)
    tpa_str_list *p = NULL;
    if (tpa_str_list__pin(l, &p)) {
        return -1;
    }
    if (tpa_sort_str__listsort(p->d, p->len, reverse)) {
        tpa_str_list_release(p);
        return -1;
    }
    tpa_str_list__write_back(l, p);
    return 0;
#else
    return tpa_sort_str__listsort(l->d, l->len, reverse);
#endif
}
/* Tier S2c: sorting by str keys (TPA__DEF_KEYSORT in tp_aot.h), in code point order */
#define TPA__LT_KSTR(a, b) (tpa_str_cmp((a).k, (b).k) < 0)
TPA__DEF_KEYSORT(tpa_str_keysort, tpa_str *, tpa_str_list, TPA__LT_KSTR)
static TPA_UNUSED int tpa_str_col_cmp(const void *l, int64_t i, int64_t j)
{
    return tpa_str_cmp(((const tpa_str_list *)l)->d[i], ((const tpa_str_list *)l)->d[j]);
}

/* A growing list while split builds its result (a private buffer, not a value). */
typedef struct {
    tpa_str **d;
    int64_t n, cap;
} tpa_str__acc;

static int tpa_str__acc_push(tpa_str__acc *a, tpa_str *s)       /* takes the reference s */
{
    if (a->n == a->cap) {
        int64_t cap = a->cap ? a->cap * 2 : 8;
        tpa_str **d = (tpa_str **)realloc(a->d, (size_t)cap * sizeof(tpa_str *));
        if (d == NULL) {
            tpa_str_release(s);
            return tpa_raise(TPA_MemoryError, "");
        }
        a->d = d;
        a->cap = cap;
    }
    a->d[a->n++] = s;
    return 0;
}

static int tpa_str__acc_slice(tpa_str__acc *a, tpa_str *s, int64_t lo, int64_t hi)
{
    tpa_str *piece = NULL;
    if (tpa_str_slice(s, lo, hi, 1, TPA_SLICE_START | TPA_SLICE_STOP, &piece)) {
        return -1;
    }
    return tpa_str__acc_push(a, piece);
}

static int tpa_str__acc_finish(tpa_str__acc *a, int rc, tpa_str_list **out)
{
    int64_t i;
    if (rc == 0 && tpa_str_list__alloc(a->n, out) == 0) {
        for (i = 0; i < a->n; i++) {
            (*out)->d[i] = a->d[i];             /* the list takes each reference */
        }
        free(a->d);
        return 0;
    }
    for (i = 0; i < a->n; i++) {
        tpa_str_release(a->d[i]);
    }
    free(a->d);
    return -1;
}

/* repr(l): "['a', 'b']", each element's repr. */
static TPA_UNUSED int tpa_str_list__repr(tpa_str_list *l, tpa_str **out)
{
    int64_t i, k = 0, n = l->len == 0 ? 1 : 2 * l->len + 1;
    tpa_str **parts = (tpa_str **)calloc((size_t)n + 1, sizeof(tpa_str *));
    int rc = 0;
    if (parts == NULL) {
        return tpa_raise(TPA_MemoryError, "");
    }
    parts[k++] = &tpa_str__latin1['['].h;
    for (i = 0; i < l->len && rc == 0; i++) {
        if (i > 0) {
            rc = tpa_str_from_ascii(", ", 2, &parts[k++]);
        }
        if (rc == 0) {
            rc = tpa_str_repr(l->d[i], &parts[k++]);
        }
    }
    parts[k++] = &tpa_str__latin1[']'].h;
    if (rc == 0) {
        rc = tpa_str_join(parts, (size_t)k, out);
    }
    for (i = 0; i < k; i++) {
        tpa_str_release(parts[i]);
    }
    free(parts);
    return rc;
}

/* The pinned forms (see Threads above); without TPA_THREADS the names are the functions themselves. */
#if defined(TPA_THREADS)
static TPA_UNUSED int tpa_str_list_concat(const tpa_str_list *a, const tpa_str_list *b, tpa_str_list **out)
{
    tpa_str_list *pa = NULL, *pb = NULL;
    int rc = -1;
    if (tpa_str_list__pin(a, &pa) == 0 && tpa_str_list__pin(b, &pb) == 0) {
        rc = tpa_str_list__concat(pa, pb, out);
    }
    tpa_str_list_release(pa);
    tpa_str_list_release(pb);
    return rc;
}
static TPA_UNUSED int tpa_str_list_repeat(const tpa_str_list *a, int64_t n, tpa_str_list **out)
{
    tpa_str_list *p = NULL;
    int rc;
    if (tpa_str_list__pin(a, &p)) {
        return -1;
    }
    rc = tpa_str_list__repeat(p, n, out);
    tpa_str_list_release(p);
    return rc;
}
static TPA_UNUSED int tpa_str_list_slice(const tpa_str_list *a, int64_t start, int64_t stop, int64_t step, int has,
                                         tpa_str_list **out)
{
    tpa_str_list *p = NULL;
    int rc;
    if (tpa_str_list__pin(a, &p)) {
        return -1;
    }
    rc = tpa_str_list__slice(p, start, stop, step, has, out);
    tpa_str_list_release(p);
    return rc;
}
static TPA_UNUSED int tpa_str_list_repr(tpa_str_list *l, tpa_str **out)
{
    tpa_str_list *p = NULL;
    int rc;
    if (tpa_str_list__pin(l, &p)) {
        return -1;
    }
    rc = tpa_str_list__repr(p, out);
    tpa_str_list_release(p);
    return rc;
}
#else
#define tpa_str_list_concat tpa_str_list__concat
#define tpa_str_list_repeat tpa_str_list__repeat
#define tpa_str_list_slice tpa_str_list__slice
#define tpa_str_list_repr tpa_str_list__repr
#endif

/* Tier S2a: repr(l) of a list of float / int: "[1.5, -0.0, 3]", each item's repr (all ASCII), built in one byte
 * buffer. An int past the digit limit raises CPython's ValueError, as repr of the list does. */
typedef struct tpa__abuf { char *p; size_t n, cap; } tpa__abuf;

static int tpa__abuf_put(tpa__abuf *b, const char *s, size_t n)
{
    if (b->n + n + 1 > b->cap) {
        size_t cap = b->cap ? b->cap : 64;
        char *p;
        while (cap < b->n + n + 1) {
            if (cap > SIZE_MAX / 2) {
                return tpa_raise(TPA_MemoryError, "");
            }
            cap *= 2;
        }
        p = (char *)realloc(b->p, cap);
        if (p == NULL) {
            return tpa_raise(TPA_MemoryError, "");
        }
        b->p = p;
        b->cap = cap;
    }
    memcpy(b->p + b->n, s, n);
    b->n += n;
    return 0;
}

static int tpa__abuf_done(tpa__abuf *b, int rc, tpa_str **out)
{
    if (rc == 0) {
        rc = tpa__abuf_put(b, "]", 1);
    }
    if (rc == 0) {
        rc = tpa_str_from_ascii(b->p, b->n, out);
    }
    free(b->p);
    return rc;
}

static TPA_UNUSED int tpa_f64_list_repr(const tpa_f64_list *l, tpa_str **out)
{
    tpa__abuf b = {NULL, 0, 0};
    char buf[48];
    int64_t i;
    int rc = tpa__abuf_put(&b, "[", 1);
    for (i = 0; i < l->len && rc == 0; i++) {
        int n = tpa_repr_f64(l->d[i], buf);
        rc = (i > 0 ? tpa__abuf_put(&b, ", ", 2) : 0);
        if (rc == 0) {
            rc = tpa__abuf_put(&b, buf, (size_t)n);
        }
    }
    return tpa__abuf_done(&b, rc, out);
}

static TPA_UNUSED int tpa_i64_list_repr(const tpa_i64_list *l, tpa_str **out)
{
    tpa__abuf b = {NULL, 0, 0};
    char buf[32];
    int64_t i;
    int rc = tpa__abuf_put(&b, "[", 1);
    for (i = 0; i < l->len && rc == 0; i++) {
        int n = snprintf(buf, sizeof buf, "%lld", (long long)l->d[i]);
        rc = (i > 0 ? tpa__abuf_put(&b, ", ", 2) : 0);
        if (rc == 0) {
            rc = tpa__abuf_put(&b, buf, (size_t)n);
        }
    }
    return tpa__abuf_done(&b, rc, out);
}

/* Tier S2c: repr of a list[bool], held as 0 and 1 in an i64 list: `[True, False]`. */
static TPA_UNUSED int tpa_bool_list_repr(const tpa_i64_list *l, tpa_str **out)
{
    tpa__abuf b = {NULL, 0, 0};
    int64_t i;
    int rc = tpa__abuf_put(&b, "[", 1);
    for (i = 0; i < l->len && rc == 0; i++) {
        rc = (i > 0 ? tpa__abuf_put(&b, ", ", 2) : 0);
        if (rc == 0) {
            rc = l->d[i] ? tpa__abuf_put(&b, "True", 4) : tpa__abuf_put(&b, "False", 5);
        }
    }
    return tpa__abuf_done(&b, rc, out);
}

/* Tier S2c: lists of lists (list[list[int]] of big-capable int lists, list[list[float]], list[list[str]]): a
 * tpa_obj_list of rows. Each row kind gives the retain and release the list carries, its repr and its comparison. */
static TPA_UNUSED int tpa_int_list_repr(const tpa_int_list *l, tpa_str **out);
static TPA_UNUSED int tpa_int_list_cmp(const tpa_int_list *a, const tpa_int_list *b, int op);
static TPA_UNUSED void tpa_int_list__vret(void *l) { tpa_int_list_retain((tpa_int_list *)l); }
static TPA_UNUSED void tpa_int_list__vrel(void *l) { tpa_int_list_release((tpa_int_list *)l); }
static TPA_UNUSED void tpa_f64_list__vret(void *l) { tpa_f64_retain((tpa_f64_list *)l); }
static TPA_UNUSED void tpa_f64_list__vrel(void *l) { tpa_f64_release((tpa_f64_list *)l); }
static TPA_UNUSED void tpa_str_list__vret(void *l) { tpa_str_list_retain((tpa_str_list *)l); }
static TPA_UNUSED void tpa_str_list__vrel(void *l) { tpa_str_list_release((tpa_str_list *)l); }

typedef int (*tpa_row_repr_fn)(const void *row, tpa_str **out);
typedef int (*tpa_row_cmp_fn)(const void *a, const void *b, int op);
static TPA_UNUSED int tpa__row_repr_int(const void *r, tpa_str **out) { return tpa_int_list_repr((const tpa_int_list *)r, out); }
static TPA_UNUSED int tpa__row_repr_f64(const void *r, tpa_str **out) { return tpa_f64_list_repr((const tpa_f64_list *)r, out); }
static TPA_UNUSED int tpa__row_repr_str(const void *r, tpa_str **out) { return tpa_str_list_repr((tpa_str_list *)r, out); }
static TPA_UNUSED int tpa_str_opt_list_repr(tpa_str_list *l, tpa_str **out);
/* #443: a row of `str | None` items, None printed as None */
static TPA_UNUSED int tpa__row_repr_str_opt(const void *r, tpa_str **out)
{
    return tpa_str_opt_list_repr((tpa_str_list *)r, out);
}
static TPA_UNUSED int tpa__row_cmp_int(const void *a, const void *b, int op)
{
    return tpa_int_list_cmp((const tpa_int_list *)a, (const tpa_int_list *)b, op);
}
static TPA_UNUSED int tpa__row_cmp_str(const void *a, const void *b, int op)
{
    return tpa_str_list_cmp((const tpa_str_list *)a, (const tpa_str_list *)b, op);
}

/* repr of a list of lists: `[[1, 2], ['a']]`, each row's repr in turn (its code points as UTF-8). */
static TPA_UNUSED int tpa_rows_repr(const tpa_obj_list *l, tpa_row_repr_fn repr, tpa_str **out)
{
    tpa__abuf b = {NULL, 0, 0};
    int64_t i, k;
    int rc = tpa__abuf_put(&b, "[", 1);
    for (i = 0; i < l->len && rc == 0; i++) {
        tpa_str *r = NULL;
        rc = (i > 0 ? tpa__abuf_put(&b, ", ", 2) : 0);
        if (rc == 0) {
            rc = repr(l->d[i], &r);
        }
        for (k = 0; rc == 0 && k < r->len; k++) {
            char b4[4];
            size_t w = tpa_int__utf8_put(tpa_str_at(r, k), b4);
            rc = tpa__abuf_put(&b, b4, w);
        }
        if (r != NULL) {
            tpa_str_release(r);
        }
    }
    return tpa__abuf_done(&b, rc, out);
}

/* Rows compared as CPython's list compares items: identity, then ==; list_richcompare's order for two lists of
 * rows (the first unequal row decides, else the lengths). op: 0 ==, 1 !=, 2 <, 3 <=, 4 >, 5 >=. A comparison of two
 * rows cannot fail (an int or a str row). */
static int tpa_rows__eq(const void *a, const void *b, tpa_row_cmp_fn cmp)
{
    return a == b || cmp(a, b, 0);
}

static TPA_UNUSED int tpa_rows_cmp(const tpa_obj_list *a, const tpa_obj_list *b, int op, tpa_row_cmp_fn cmp)
{
    int64_t i, n;
    if (op <= 1 && a->len != b->len) {
        return op == 1;
    }
    n = a->len < b->len ? a->len : b->len;
    for (i = 0; i < n; i++) {
        if (!tpa_rows__eq(a->d[i], b->d[i], cmp)) {
            if (op <= 1) {
                return op == 1;
            }
            return cmp(a->d[i], b->d[i], op);
        }
    }
    return tpa__cmp_outcome(op, a->len < b->len ? -1 : a->len > b->len ? 1 : 0);
}

static TPA_UNUSED int tpa_rows_contains(const tpa_obj_list *l, const void *row, tpa_row_cmp_fn cmp)
{
    int64_t i;
    for (i = 0; i < l->len; i++) {
        if (tpa_rows__eq(l->d[i], row, cmp)) {
            return 1;
        }
    }
    return 0;
}

static TPA_UNUSED int64_t tpa_rows_count(const tpa_obj_list *l, const void *row, tpa_row_cmp_fn cmp)
{
    int64_t i, k = 0;
    for (i = 0; i < l->len; i++) {
        k += tpa_rows__eq(l->d[i], row, cmp);
    }
    return k;
}

static TPA_UNUSED int tpa_rows_index(const tpa_obj_list *l, const void *row, tpa_row_cmp_fn cmp, int64_t *out)
{
    int64_t i;
    for (i = 0; i < l->len; i++) {
        if (tpa_rows__eq(l->d[i], row, cmp)) {
            *out = i;
            return 0;
        }
    }
    return tpa_raise(TPA_ValueError, "list.index(x): x not in list");
}

static TPA_UNUSED int tpa_rows_remove(tpa_obj_list *l, const void *row, tpa_row_cmp_fn cmp)
{
    int64_t i;
    for (i = 0; i < l->len; i++) {
        if (tpa_rows__eq(l->d[i], row, cmp)) {
            void *got = NULL;
            if (tpa_obj_list_pop(l, 1, i, &got)) {
                return -1;
            }
            l->rel(got);
            return 0;
        }
    }
    return tpa_raise(TPA_ValueError, "list.remove(x): x not in list");
}

static TPA_UNUSED int tpa_int_list_repr(const tpa_int_list *l, tpa_str **out)
{
    tpa__abuf b = {NULL, 0, 0};
    int64_t i;
    int rc = tpa__abuf_put(&b, "[", 1);
    for (i = 0; i < l->len && rc == 0; i++) {
        char *digits = NULL;
        size_t n = 0;
        rc = (i > 0 ? tpa__abuf_put(&b, ", ", 2) : 0);
        if (rc == 0) {
            rc = tpa_int_to_str(l->d[i], &digits, &n);
        }
        if (rc == 0) {
            rc = tpa__abuf_put(&b, digits, n);
            free(digits);
        }
    }
    return tpa__abuf_done(&b, rc, out);
}

/* sep.join(l). */
static TPA_UNUSED int tpa_str__join_list(tpa_str *sep, tpa_str_list *l, tpa_str **out)
{
    int64_t i, k = 0;
    int rc;
    tpa_str **parts;
    if (l->len == 0) {
        *out = &tpa_str__empty;
        return 0;
    }
    if (l->len == 1) {
        tpa_str_retain(l->d[0]);
        *out = l->d[0];
        return 0;
    }
    parts = (tpa_str **)malloc((size_t)(2 * l->len) * sizeof(tpa_str *));
    if (parts == NULL) {
        return tpa_raise(TPA_MemoryError, "");
    }
    for (i = 0; i < l->len; i++) {
        if (i > 0) {
            parts[k++] = sep;
        }
        parts[k++] = l->d[i];
    }
    rc = tpa_str_join(parts, (size_t)k, out);
    free(parts);
    return rc;
}
#if defined(TPA_THREADS)
static TPA_UNUSED int tpa_str_join_list(tpa_str *sep, tpa_str_list *l, tpa_str **out)
{
    tpa_str_list *p = NULL;
    int rc;
    if (tpa_str_list__pin(l, &p)) {
        return -1;
    }
    rc = tpa_str__join_list(sep, p, out);
    tpa_str_list_release(p);
    return rc;
}
#else
#define tpa_str_join_list tpa_str__join_list
#endif

/* s.split(sep[, maxsplit]) with a str separator (stringlib split): ValueError("empty separator"). */
static TPA_UNUSED int tpa_str_split_sep(tpa_str *s, tpa_str *sep, int64_t maxsplit, tpa_str_list **out)
{
    tpa_str__acc a = {NULL, 0, 0};
    int64_t i = 0, rc = 0;
    if (sep->len == 0) {
        return tpa_raise(TPA_ValueError, "empty separator");
    }
    if (maxsplit < 0) {
        maxsplit = INT64_MAX;
    }
    while (maxsplit-- > 0 && rc == 0) {
        int64_t pos = -1, j, m;
        for (j = i; j + sep->len <= s->len; j++) {
            for (m = 0; m < sep->len && tpa_str_at(s, j + m) == tpa_str_at(sep, m); m++) {
            }
            if (m == sep->len) {
                pos = j;
                break;
            }
        }
        if (pos < 0) {
            break;
        }
        rc = tpa_str__acc_slice(&a, s, i, pos);
        i = pos + sep->len;
    }
    if (rc == 0) {
        rc = tpa_str__acc_slice(&a, s, i, s->len);
    }
    return tpa_str__acc_finish(&a, (int)rc, out);
}

#if defined(TPA_UCD_SPACE)
static inline int tpa_str__space(uint32_t c) { return tpa_ucd_isspace(c); }

/* s.split() / s.split(None, maxsplit) (stringlib split_whitespace). */
static TPA_UNUSED int tpa_str_split_ws(tpa_str *s, int64_t maxsplit, tpa_str_list **out)
{
    tpa_str__acc a = {NULL, 0, 0};
    int64_t i = 0, j, len = s->len;
    int rc = 0;
    if (maxsplit < 0) {
        maxsplit = INT64_MAX;
    }
    while (maxsplit-- > 0 && rc == 0) {
        while (i < len && tpa_str__space(tpa_str_at(s, i))) {
            i++;
        }
        if (i == len) {
            break;
        }
        j = i;
        i++;
        while (i < len && !tpa_str__space(tpa_str_at(s, i))) {
            i++;
        }
        rc = tpa_str__acc_slice(&a, s, j, i);
    }
    if (rc == 0 && i < len) {
        while (i < len && tpa_str__space(tpa_str_at(s, i))) {
            i++;
        }
        if (i != len) {
            rc = tpa_str__acc_slice(&a, s, i, len);
        }
    }
    return tpa_str__acc_finish(&a, rc, out);
}
#endif

/* strip / lstrip / rstrip of the code points of `chars` (`how`: 1 left, 2 right, 3 both). */
static TPA_UNUSED int tpa_str_strip(tpa_str *s, tpa_str *chars, int how, tpa_str **out)
{
    int64_t lo = 0, hi = s->len;
#define TPA__STRIPPED(c) tpa_str__has(chars, (c))
    if (how & 1) {
        while (lo < hi && TPA__STRIPPED(tpa_str_at(s, lo))) {
            lo++;
        }
    }
    if (how & 2) {
        while (hi > lo && TPA__STRIPPED(tpa_str_at(s, hi - 1))) {
            hi--;
        }
    }
#undef TPA__STRIPPED
    return tpa_str_slice(s, lo, hi, 1, TPA_SLICE_START | TPA_SLICE_STOP, out);
}

#if defined(TPA_UCD_SPACE)
/* strip() / lstrip() / rstrip() (and with chars None): the whitespace of str.isspace. */
static TPA_UNUSED int tpa_str_strip_ws(tpa_str *s, int how, tpa_str **out)
{
    int64_t lo = 0, hi = s->len;
    if (how & 1) {
        while (lo < hi && tpa_ucd_isspace(tpa_str_at(s, lo))) {
            lo++;
        }
    }
    if (how & 2) {
        while (hi > lo && tpa_ucd_isspace(tpa_str_at(s, hi - 1))) {
            hi--;
        }
    }
    return tpa_str_slice(s, lo, hi, 1, TPA_SLICE_START | TPA_SLICE_STOP, out);
}
#endif

static TPA_UNUSED int tpa_str_startswith(tpa_str *s, tpa_str *p)
{
    int64_t i;
    if (p->len > s->len) {
        return 0;
    }
    for (i = 0; i < p->len; i++) {
        if (tpa_str_at(s, i) != tpa_str_at(p, i)) {
            return 0;
        }
    }
    return 1;
}

static TPA_UNUSED int tpa_str_endswith(tpa_str *s, tpa_str *p)
{
    int64_t i, off = s->len - p->len;
    if (off < 0) {
        return 0;
    }
    for (i = 0; i < p->len; i++) {
        if (tpa_str_at(s, off + i) != tpa_str_at(p, i)) {
            return 0;
        }
    }
    return 1;
}

/* A code point buffer while a result is built (replace, lower, upper); tpa_str_from_cps normalises the kind. */
typedef struct {
    uint32_t *d;
    int64_t n, cap;
} tpa_str__cps;

static int tpa_str__cps_put(tpa_str__cps *b, uint32_t c)
{
    if (b->n == b->cap) {
        int64_t cap = b->cap ? b->cap * 2 : 64;
        uint32_t *d = (uint32_t *)realloc(b->d, (size_t)cap * sizeof(uint32_t));
        if (d == NULL) {
            return tpa_raise(TPA_MemoryError, "");
        }
        b->d = d;
        b->cap = cap;
    }
    b->d[b->n++] = c;
    return 0;
}

static int tpa_str__cps_str(tpa_str__cps *b, tpa_str *s, int64_t lo, int64_t hi)
{
    int64_t i;
    for (i = lo; i < hi; i++) {
        if (tpa_str__cps_put(b, tpa_str_at(s, i))) {
            return -1;
        }
    }
    return 0;
}

static int tpa_str__cps_done(tpa_str__cps *b, int rc, tpa_str **out)
{
    if (rc == 0) {
        rc = tpa_str_from_cps(b->d, (size_t)b->n, out);
    }
    free(b->d);
    return rc;
}

/* s.replace(old, new[, count]) (CPython's replace: an empty `old` inserts `new` before every code point and at the
 * end, up to `count` times; a negative count is no limit; a count of 0 is s). */
static TPA_UNUSED int tpa_str_replace(tpa_str *s, tpa_str *old, tpa_str *new_, int64_t count, tpa_str **out)
{
    tpa_str__cps b = {NULL, 0, 0};
    int64_t i = 0, done = 0;
    int rc = 0;
    if (count < 0) {
        count = INT64_MAX;
    }
    if (count == 0) {
        tpa_str_retain(s);
        *out = s;
        return 0;
    }
    if (old->len == 0) {
        for (i = 0; i <= s->len && rc == 0; i++) {
            if (done < count) {
                rc = tpa_str__cps_str(&b, new_, 0, new_->len);
                done++;
            }
            if (rc == 0 && i < s->len) {
                rc = tpa_str__cps_put(&b, tpa_str_at(s, i));
            }
        }
        return tpa_str__cps_done(&b, rc, out);
    }
    while (i < s->len && rc == 0) {
        int64_t m = 0;
        if (done < count && i + old->len <= s->len) {
            for (m = 0; m < old->len && tpa_str_at(s, i + m) == tpa_str_at(old, m); m++) {
            }
        }
        if (done < count && m == old->len && old->len > 0 && i + old->len <= s->len) {
            rc = tpa_str__cps_str(&b, new_, 0, new_->len);
            i += old->len;
            done++;
        }
        else {
            rc = tpa_str__cps_put(&b, tpa_str_at(s, i));
            i++;
        }
    }
    if (done == 0 && rc == 0) {
        free(b.d);
        tpa_str_retain(s);
        *out = s;
        return 0;
    }
    return tpa_str__cps_done(&b, rc, out);
}

#if defined(TPA_UCD_ALPHA)
static TPA_UNUSED int tpa_str_isalpha(tpa_str *s)
{
    int64_t i;
    for (i = 0; i < s->len; i++) {
        if (!tpa_ucd_isalpha(tpa_str_at(s, i))) {
            return 0;
        }
    }
    return s->len > 0;
}
#endif

#if defined(TPA_UCD_DIGIT)
static TPA_UNUSED int tpa_str_isdigit(tpa_str *s)
{
    int64_t i;
    for (i = 0; i < s->len; i++) {
        if (!tpa_ucd_isdigit(tpa_str_at(s, i))) {
            return 0;
        }
    }
    return s->len > 0;
}
#endif

#if defined(TPA_UCD_UPPER)
static TPA_UNUSED int tpa_str_upper(tpa_str *s, tpa_str **out)
{
    tpa_str__cps b = {NULL, 0, 0};
    uint32_t m[3];
    int64_t i;
    int k, n, rc = 0;
    for (i = 0; i < s->len && rc == 0; i++) {
        n = tpa_ucd_upper(tpa_str_at(s, i), m);
        for (k = 0; k < n && rc == 0; k++) {
            rc = tpa_str__cps_put(&b, m[k]);
        }
    }
    return tpa_str__cps_done(&b, rc, out);
}
#endif

#if defined(TPA_UCD_LOWER)
/* CPython's handle_capital_sigma: U+03A3 lowers to the final sigma U+03C2 when a cased code point precedes it
 * (case-ignorable ones skipped) and none follows it (the same), else to U+03C3. */
static uint32_t tpa_str__sigma(tpa_str *s, int64_t i)
{
    int64_t j;
    uint32_t c = 0;
    int final_sigma;
    for (j = i - 1; j >= 0; j--) {
        c = tpa_str_at(s, j);
        if (!tpa_ucd_isignorable(c)) {
            break;
        }
    }
    final_sigma = j >= 0 && tpa_ucd_iscased(c);
    if (final_sigma && i + 1 < s->len) {
        for (j = i + 1; j < s->len; j++) {
            c = tpa_str_at(s, j);
            if (!tpa_ucd_isignorable(c)) {
                break;
            }
        }
        final_sigma = j == s->len || !tpa_ucd_iscased(c);
    }
    return final_sigma ? 0x3C2u : 0x3C3u;
}

static TPA_UNUSED int tpa_str_lower(tpa_str *s, tpa_str **out)
{
    tpa_str__cps b = {NULL, 0, 0};
    uint32_t m[3];
    int64_t i;
    int k, n, rc = 0;
    for (i = 0; i < s->len && rc == 0; i++) {
        uint32_t c = tpa_str_at(s, i);
        if (c == 0x3A3u) {
            rc = tpa_str__cps_put(&b, tpa_str__sigma(s, i));
            continue;
        }
        n = tpa_ucd_lower(c, m);
        for (k = 0; k < n && rc == 0; k++) {
            rc = tpa_str__cps_put(&b, m[k]);
        }
    }
    return tpa_str__cps_done(&b, rc, out);
}
#endif


/* An int argument that CPython converts to Py_ssize_t (split's maxsplit, replace's count). */
/* (tpa_int_to_ssize: tp_aot_int.h) */

/* CPython's ADJUST_INDICES of find / startswith / endswith (`has`: TPA_SLICE_START | TPA_SLICE_STOP for given bounds;
 * a bound outside 64 bits is clamped first). start is never clamped upward. */
static void tpa_str__adjust(int64_t len, int64_t *start, int64_t *end, int has)
{
    if (!(has & TPA_SLICE_START)) {
        *start = 0;
    }
    if (!(has & TPA_SLICE_STOP)) {
        *end = INT64_MAX;
    }
    if (*end > len) {
        *end = len;
    }
    else if (*end < 0) {
        *end += len;
        if (*end < 0) {
            *end = 0;
        }
    }
    if (*start < 0) {
        *start += len;
        if (*start < 0) {
            *start = 0;
        }
    }
}

/* s.find(sub, start, end). */
static TPA_UNUSED int64_t tpa_str_find_range(tpa_str *s, tpa_str *sub, int64_t start, int64_t end, int has)
{
    int64_t i, m;
    tpa_str__adjust(s->len, &start, &end, has);
    if (end - start < sub->len) {
        return -1;
    }
    if (sub->len == 0) {
        return start;
    }
    for (i = start; i + sub->len <= end; i++) {
        for (m = 0; m < sub->len && tpa_str_at(s, i + m) == tpa_str_at(sub, m); m++) {
        }
        if (m == sub->len) {
            return i;
        }
    }
    return -1;
}

/* s.startswith(p, start, end) / (`suffix`) s.endswith(p, start, end): CPython's tailmatch. */
static TPA_UNUSED int tpa_str_tailmatch(tpa_str *s, tpa_str *p, int64_t start, int64_t end, int has, int suffix)
{
    int64_t off, i;
    tpa_str__adjust(s->len, &start, &end, has);
    end -= p->len;
    if (end < start) {
        return 0;
    }
    if (p->len == 0) {
        return 1;
    }
    off = suffix ? end : start;
    for (i = 0; i < p->len; i++) {
        if (tpa_str_at(s, off + i) != tpa_str_at(p, i)) {
            return 0;
        }
    }
    return 1;
}


/* ------------------------------------------------------------------------------------------
 * Tier S2a: `str | None`, a tpa_str * that is NULL for None.
 * ------------------------------------------------------------------------------------------ */
#if defined(TP_CHECK_PROVEN)
static TPA_UNUSED void tpa_str__narrow_failed(void)
{
    fflush(stdout);
    fprintf(stderr, "SystemError: a `str | None` value proved not None is None\n");
    abort();
}
#define TPA_STR_NARROW(x) ((x) != NULL ? (x) : (tpa_str__narrow_failed(), (x)))
#else
#define TPA_STR_NARROW(x) (x)
#endif

/* == of two `str | None` values: None equals only None. */
static TPA_UNUSED int tpa_str_eq_opt(tpa_str *a, tpa_str *b)
{
    if (a == NULL || b == NULL) {
        return a == b;
    }
    return tpa_str_eq(a, b);
}

/* str(x) / repr(x) of a `str | None`: "None", or the string / its repr. */
static TPA_UNUSED int tpa_str_of_opt(tpa_str *s, int repr, tpa_str **out)
{
    if (s == NULL) {
        return tpa_str_from_ascii("None", 4, out);
    }
    if (repr) {
        return tpa_str_repr(s, out);
    }
    tpa_str_retain(s);
    *out = s;
    return 0;
}

/* Tier S2a: a list[str | None] is a tpa_str_list whose None items are NULL. Every other list operation is the list[str]
 * one (retain and release take NULL); these are the ones that read an item's value. */

/* in / count / index / remove: an item equals the value as `str | None` == does (None equals only None; CPython's `y is
 * x or y == x` gives the same, since a str equals itself and None is one object). */
static TPA_UNUSED int tpa_str_opt_list_contains(const tpa_str_list *l, tpa_str *v)
{
    int64_t i;
    for (i = 0; i < l->len; i++) {
        if (tpa_str_eq_opt(l->d[i], v)) {
            return 1;
        }
    }
    return 0;
}

static TPA_UNUSED int64_t tpa_str_opt_list_count(const tpa_str_list *l, tpa_str *v)
{
    int64_t i, k = 0;
    for (i = 0; i < l->len; i++) {
        k += tpa_str_eq_opt(l->d[i], v) ? 1 : 0;
    }
    return k;
}

static TPA_UNUSED int tpa_str_opt_list_index(const tpa_str_list *l, tpa_str *v, int64_t *out)
{
    int64_t i;
    for (i = 0; i < l->len; i++) {
        if (tpa_str_eq_opt(l->d[i], v)) {
            *out = i;
            return 0;
        }
    }
    return tpa_raise(TPA_ValueError, "list.index(x): x not in list");
}

#if defined(TPA_GROW_STR)
static TPA_UNUSED int tpa_str_opt_list_remove(tpa_str_list *l, tpa_str *v)
{
    int64_t i;
    tpa_str *got = NULL;
    for (i = 0; i < l->len; i++) {
        if (tpa_str_eq_opt(l->d[i], v)) {
            tpa_str_list_pop(l, 1, i, &got);
            tpa_str_release(got);
            return 0;
        }
    }
    return tpa_raise(TPA_ValueError, "list.remove(x): x not in list");
}
#endif

/* a op b (op 0..5: == != < <= > >=): list_richcompare, the first pair of items that differ decides; an ordering of None
 * with a str raises CPython's TypeError ("'<' not supported between instances of 'NoneType' and 'str'"); -1 then. */
static TPA_UNUSED int tpa_str_opt_list_cmp(const tpa_str_list *a, const tpa_str_list *b, int op)
{
    static const char *const sym[] = {"==", "!=", "<", "<=", ">", ">="};
    int64_t i, n = a->len < b->len ? a->len : b->len;
    for (i = 0; i < n; i++) {
        tpa_str *x = a->d[i], *y = b->d[i];
        if (!tpa_str_eq_opt(x, y)) {
            if (op <= 1) {
                return op == 1;
            }
            if (x == NULL || y == NULL) {
                char m[96];
                snprintf(m, sizeof m, "'%s' not supported between instances of '%s' and '%s'", sym[op],
                         x == NULL ? "NoneType" : "str", y == NULL ? "NoneType" : "str");
                return tpa_raise(TPA_TypeError, m);
            }
            return tpa__cmp_outcome(op, tpa_str_cmp(x, y));
        }
    }
    return tpa__cmp_outcome(op, a->len < b->len ? -1 : a->len > b->len ? 1 : 0);
}

/* repr(l): "['a', None]". */
static TPA_UNUSED int tpa_str_opt_list_repr(tpa_str_list *l, tpa_str **out)
{
    int64_t i, k = 0, n = l->len == 0 ? 1 : 2 * l->len + 1;
    tpa_str **parts = (tpa_str **)calloc((size_t)n + 1, sizeof(tpa_str *));
    int rc = 0;
    if (parts == NULL) {
        return tpa_raise(TPA_MemoryError, "");
    }
    parts[k++] = &tpa_str__latin1['['].h;
    for (i = 0; i < l->len && rc == 0; i++) {
        if (i > 0) {
            rc = tpa_str_from_ascii(", ", 2, &parts[k++]);
        }
        if (rc == 0) {
            rc = tpa_str_of_opt(l->d[i], 1, &parts[k++]);
        }
    }
    parts[k++] = &tpa_str__latin1[']'].h;
    if (rc == 0) {
        rc = tpa_str_join(parts, (size_t)k, out);
    }
    for (i = 0; i < k; i++) {
        tpa_str_release(parts[i]);
    }
    free(parts);
    return rc;
}

/* ------------------------------------------------------------------------------------------
 * Tier S2c (design 4.3.2, agent proposal, not owner-confirmed): `bytes`. A bytes value is a `tpa_str` of kind 1 whose
 * code points are its bytes, so ownership, +, *, slicing, ==, ordering (unsigned bytes, as memcmp), `in` of a bytes
 * and len are the str functions above; a bytes literal is the static Latin-1 str of the same bytes. What differs is
 * here: an item is an int, repr is b'...', and the strict UTF-8 codec (Objects/stringlib/codecs.h of 3.15.0rc1).
 * ------------------------------------------------------------------------------------------ */

#define TPA_MSG_BYTE_RANGE "byte must be in range(0, 256)"
#define TPA_MSG_BYTES_RANGE "bytes must be in range(0, 256)"

/* b[i]: an int; CPython's IndexError("index out of range"). */
static TPA_UNUSED int tpa_bytes_index(tpa_str *b, int64_t i, int64_t *out)
{
    if (i < 0) {
        i += b->len;
    }
    if (i < 0 || i >= b->len) {
        return tpa_raise(TPA_IndexError, "index out of range");
    }
    *out = TPA_STR_DATA(b)[i];
    return 0;
}

/* `x in b` of an int x (an int outside 64 bits arrives clamped, as PyNumber_AsSsize_t(x, NULL) clamps it). */
static TPA_UNUSED int tpa_bytes_contains_int(tpa_str *b, int64_t x, int *out)
{
    if (x < 0 || x >= 256) {
        return tpa_raise(TPA_ValueError, TPA_MSG_BYTE_RANGE);
    }
    *out = b->len > 0 && memchr(TPA_STR_DATA(b), (int)x, (size_t)b->len) != NULL;
    return 0;
}

/* bytes(n): n zero bytes; CPython's ValueError("negative count"). */
static TPA_UNUSED int tpa_bytes_zeros(int64_t n, tpa_str **out)
{
    tpa_str *r;
    if (n < 0) {
        return tpa_raise(TPA_ValueError, "negative count");
    }
    if (tpa_str__alloc(n, 1, &r)) {
        return -1;
    }
    memset(TPA_STR_DATA(r), 0, (size_t)n);
    *out = r;
    return 0;
}

/* bytes(xs) of a list[int] whose items are int64 (`big` 0) or tagged ints (`big` 1); the first item outside
 * range(0, 256) raises CPython's ValueError. */
static TPA_UNUSED int tpa_bytes__from_items(const void *items, int big, int64_t n, tpa_str **out)
{
    tpa_str *r;
    int64_t i;
    if (tpa_str__alloc(n, 1, &r)) {
        return -1;
    }
    for (i = 0; i < n; i++) {
        int64_t v;
        if (big) {
            v = tpa_int_clamp_index(((const tpa_int *)items)[i]);
        }
        else {
            v = ((const int64_t *)items)[i];
        }
        if (v < 0 || v >= 256) {
            free(r);
            return tpa_raise(TPA_ValueError, TPA_MSG_BYTES_RANGE);
        }
        TPA_STR_DATA(r)[i] = (unsigned char)v;
    }
    *out = r;
    return 0;
}

static TPA_UNUSED int tpa_bytes_from_i64_list(tpa_i64_list *l, tpa_str **out)
{
    return tpa_bytes__from_items(l->d, 0, l->len, out);
}

static TPA_UNUSED int tpa_bytes_from_int_list(tpa_int_list *l, tpa_str **out)
{
    return tpa_bytes__from_items(l->d, 1, l->len, out);
}

/* repr(b), also str(b): PyBytes_Repr with smart quotes. */
static TPA_UNUSED int tpa_bytes_repr(tpa_str *b, tpa_str **out)
{
    static const char hex[] = "0123456789abcdef";
    const unsigned char *d = TPA_STR_DATA(b);
    int has_single = 0, has_double = 0;
    unsigned char quote;
    int64_t i, n = 3, k = 0;
    tpa_str *r;
    unsigned char *o;
    for (i = 0; i < b->len; i++) {
        has_single |= d[i] == '\'';
        has_double |= d[i] == '"';
    }
    quote = (has_single && !has_double) ? '"' : '\'';
    for (i = 0; i < b->len; i++) {
        unsigned char c = d[i];
        if (n > INT64_MAX - 4) {
            return tpa_raise(TPA_OverflowError, "bytes object is too large to make repr");
        }
        n += (c == quote || c == '\\' || c == '\t' || c == '\n' || c == '\r') ? 2 : (c < ' ' || c >= 0x7f) ? 4 : 1;
    }
    if (tpa_str__alloc(n, 1, &r)) {
        return -1;
    }
    o = TPA_STR_DATA(r);
    o[k++] = 'b';
    o[k++] = quote;
    for (i = 0; i < b->len; i++) {
        unsigned char c = d[i];
        if (c == quote || c == '\\') {
            o[k++] = '\\';
            o[k++] = c;
        }
        else if (c == '\t' || c == '\n' || c == '\r') {
            o[k++] = '\\';
            o[k++] = c == '\t' ? 't' : (c == '\n' ? 'n' : 'r');
        }
        else if (c < ' ' || c >= 0x7f) {
            o[k++] = '\\';
            o[k++] = 'x';
            o[k++] = (unsigned char)hex[c >> 4];
            o[k++] = (unsigned char)hex[c & 15u];
        }
        else {
            o[k++] = c;
        }
    }
    o[k] = quote;
    *out = r;
    return 0;
}

/* #443 S2: repr of a list[bytes] (a tpa_str_list whose items are kind-1 bytes): "[b'a', b'\\xe9']", each item as
 * repr(b). A list[bytes] stays inside an executable (no library handle), so it is not pinned. */
static TPA_UNUSED int tpa_bytes_list_repr(tpa_str_list *l, tpa_str **out)
{
    int64_t i, k = 0, n = l->len == 0 ? 1 : 2 * l->len + 1;
    tpa_str **parts = (tpa_str **)calloc((size_t)n + 1, sizeof(tpa_str *));
    int rc = 0;
    if (parts == NULL) {
        return tpa_raise(TPA_MemoryError, "");
    }
    parts[k++] = &tpa_str__latin1['['].h;
    for (i = 0; i < l->len && rc == 0; i++) {
        if (i > 0) {
            rc = tpa_str_from_ascii(", ", 2, &parts[k++]);
        }
        if (rc == 0) {
            rc = tpa_bytes_repr(l->d[i], &parts[k++]);
        }
    }
    parts[k++] = &tpa_str__latin1[']'].h;
    if (rc == 0) {
        rc = tpa_str_join(parts, (size_t)k, out);
    }
    for (i = 0; i < k; i++) {
        tpa_str_release(parts[i]);
    }
    free(parts);
    return rc;
}

/* Tier S3b: `Class('utf-8', <repr obj>, start, end, 'why')`, the repr of a UnicodeEncodeError or UnicodeDecodeError
 * (`obj` the str or bytes it is about, repr'd by `objrepr`). */
static int tpa_str__unicode_repr(const char *cls, tpa_str *objrepr, int64_t start, int64_t end, const char *why,
                                 tpa_str **out)
{
    char head[64], tail[200];
    tpa_str *parts[3] = {NULL, objrepr, NULL};
    int rc;
    snprintf(head, sizeof head, "%s('utf-8', ", cls);
    snprintf(tail, sizeof tail, ", %lld, %lld, '%s')", (long long)start, (long long)end, why);
    if (tpa_str_from_ascii(head, strlen(head), &parts[0])) {
        return -1;
    }
    if (tpa_str_from_ascii(tail, strlen(tail), &parts[2])) {
        tpa_str_release(parts[0]);
        return -1;
    }
    rc = tpa_str_join(parts, 3, out);
    tpa_str_release(parts[0]);
    tpa_str_release(parts[2]);
    return rc;
}

/* Records a UnicodeEncodeError / UnicodeDecodeError with its five-argument repr. */
static int tpa_str__raise_unicode(int kind, const char *m, const char *cls, tpa_str *obj, int obj_is_bytes,
                                  int64_t start, int64_t end, const char *why)
{
    tpa_str *objrepr = NULL, *rt = NULL;
    int rc;
    rc = obj_is_bytes ? tpa_bytes_repr(obj, &objrepr) : tpa_str_repr(obj, &objrepr);
    if (rc == 0) {
        rc = tpa_str__unicode_repr(cls, objrepr, start, end, why, &rt);
        tpa_str_release(objrepr);
    }
    if (rc != 0) {
        return -1;                          /* MemoryError is recorded */
    }
    tpa_raise(kind, m);
    tpa_exc_text_drop = tpa_str__exc_drop;
    tpa_exc.argk = 4;
    tpa_exc.rtext = rt;
    return -1;
}

/* s.encode() / s.encode("utf-8"): strict, so the first surrogate raises CPython's UnicodeEncodeError, whose range is
 * the run of consecutive surrogates it starts (unicode_encode_utf8, the strict handler). */
static TPA_UNUSED int tpa_str_encode(tpa_str *s, tpa_str **out)
{
    char m[160];
    char buf[4];
    int64_t i, n = 0, k = 0;
    tpa_str *r;
    if (s->kind == 1) {
        for (i = 0; i < s->len; i++) {
            n += tpa_str_at(s, i) < 0x80u ? 1 : 2;
        }
    }
    else {
        for (i = 0; i < s->len; i++) {
            uint32_t c = tpa_str_at(s, i);
            if (tpa_str__is_surrogate(c)) {
                int64_t end = i + 1;
                while (end < s->len && tpa_str__is_surrogate(tpa_str_at(s, end))) {
                    end += 1;
                }
                if (end - i == 1) {
                    snprintf(m, sizeof m, "'utf-8' codec can't encode character '\\u%04x' in position %lld: "
                             "surrogates not allowed", (unsigned)c, (long long)i);
                }
                else {
                    snprintf(m, sizeof m, "'utf-8' codec can't encode characters in position %lld-%lld: "
                             "surrogates not allowed", (long long)i, (long long)(end - 1));
                }
                return tpa_str__raise_unicode(TPA_UnicodeEncodeError, m, "UnicodeEncodeError", s, 0, i, end,
                                              "surrogates not allowed");
            }
            n += c < 0x80u ? 1 : (c < 0x800u ? 2 : (c < 0x10000u ? 3 : 4));
        }
    }
    if (tpa_str__alloc(n, 1, &r)) {
        return -1;
    }
    for (i = 0; i < s->len; i++) {
        size_t w = tpa_int__utf8_put(tpa_str_at(s, i), buf);
        memcpy(TPA_STR_DATA(r) + k, buf, w);
        k += (int64_t)w;
    }
    *out = r;
    return 0;
}

#define TPA__CONT(c) (((c) & 0xC0u) == 0x80u)

/* One step of stringlib's utf8_decode at d[*pos] (end: the length): 0 decoded (`*cp`, *pos advanced) or the data
 * ended inside a sequence, 1 invalid start byte, 2..4 invalid continuation byte after 1..3 bytes. *ended: 1 when 0
 * means the data ended (unexpected end of data). */
static int tpa_bytes__utf8_step(const unsigned char *d, int64_t end, int64_t *pos, uint32_t *cp, int *ended)
{
    int64_t s = *pos;
    uint32_t ch = d[s], ch2, ch3, ch4;
    *ended = 0;
    if (ch < 0x80u) {
        *cp = ch;
        *pos = s + 1;
        return 0;
    }
    if (ch < 0xE0u) {
        if (ch < 0xC2u) {
            return 1;
        }
        if (end - s < 2) {
            *ended = 1;
            return 0;
        }
        ch2 = d[s + 1];
        if (!TPA__CONT(ch2)) {
            return 2;
        }
        *cp = (ch << 6) + ch2 - ((0xC0u << 6) + 0x80u);
        *pos = s + 2;
        return 0;
    }
    if (ch < 0xF0u) {
        if (end - s < 3) {
            if (end - s < 2) {
                *ended = 1;
                return 0;
            }
            ch2 = d[s + 1];
            if (!TPA__CONT(ch2) || (ch2 < 0xA0u ? ch == 0xE0u : ch == 0xEDu)) {
                return 2;
            }
            *ended = 1;
            return 0;
        }
        ch2 = d[s + 1];
        ch3 = d[s + 2];
        if (!TPA__CONT(ch2) || (ch == 0xE0u && ch2 < 0xA0u) || (ch == 0xEDu && ch2 >= 0xA0u)) {
            return 2;
        }
        if (!TPA__CONT(ch3)) {
            return 3;
        }
        *cp = (ch << 12) + (ch2 << 6) + ch3 - ((0xE0u << 12) + (0x80u << 6) + 0x80u);
        *pos = s + 3;
        return 0;
    }
    if (ch < 0xF5u) {
        if (end - s < 4) {
            if (end - s < 2) {
                *ended = 1;
                return 0;
            }
            ch2 = d[s + 1];
            if (!TPA__CONT(ch2) || (ch2 < 0x90u ? ch == 0xF0u : ch == 0xF4u)) {
                return 2;
            }
            if (end - s < 3) {
                *ended = 1;
                return 0;
            }
            if (!TPA__CONT(d[s + 2])) {
                return 3;
            }
            *ended = 1;
            return 0;
        }
        ch2 = d[s + 1];
        ch3 = d[s + 2];
        ch4 = d[s + 3];
        if (!TPA__CONT(ch2) || (ch == 0xF0u && ch2 < 0x90u) || (ch == 0xF4u && ch2 >= 0x90u)) {
            return 2;
        }
        if (!TPA__CONT(ch3)) {
            return 3;
        }
        if (!TPA__CONT(ch4)) {
            return 4;
        }
        *cp = (ch << 18) + (ch2 << 12) + (ch3 << 6) + ch4 - ((0xF0u << 18) + (0x80u << 12) + (0x80u << 6) + 0x80u);
        *pos = s + 4;
        return 0;
    }
    return 1;
}

/* b.decode() / b.decode("utf-8"): strict; the first error raises CPython's UnicodeDecodeError with its reason and
 * range (unicode_decode_utf8: unexpected end of data covers the rest, an invalid start byte one byte, an invalid
 * continuation byte the bytes before it). */
static TPA_UNUSED int tpa_bytes_decode(tpa_str *b, tpa_str **out)
{
    const unsigned char *d = TPA_STR_DATA(b);
    int64_t pos = 0, n = 0, start, stop, k;
    uint32_t cp, maxc = 0;
    int rc, ended;
    const char *why;
    char m[200];
    tpa_str *r;
    while (pos < b->len) {                       /* pass 1: validate, count, find the kind */
        start = pos;
        rc = tpa_bytes__utf8_step(d, b->len, &pos, &cp, &ended);
        if (rc == 0 && !ended) {
            n += 1;
            if (cp > maxc) {
                maxc = cp;
            }
            continue;
        }
        if (rc == 0) {
            why = "unexpected end of data";
            stop = b->len;
        }
        else if (rc == 1) {
            why = "invalid start byte";
            stop = start + 1;
        }
        else {
            why = "invalid continuation byte";
            stop = start + rc - 1;
        }
        if (stop == start + 1) {
            snprintf(m, sizeof m, "'utf-8' codec can't decode byte 0x%02x in position %lld: %s", (unsigned)d[start],
                     (long long)start, why);
        }
        else {
            snprintf(m, sizeof m, "'utf-8' codec can't decode bytes in position %lld-%lld: %s", (long long)start,
                     (long long)(stop - 1), why);
        }
        return tpa_str__raise_unicode(TPA_UnicodeDecodeError, m, "UnicodeDecodeError", b, 1, start, stop, why);
    }
    if (tpa_str__alloc(n, tpa_str__kind_of(maxc), &r)) {
        return -1;
    }
    for (pos = 0, k = 0; pos < b->len; k++) {    /* pass 2: the code points (valid now) */
        tpa_bytes__utf8_step(d, b->len, &pos, &cp, &ended);
        tpa_str__put(r, k, cp);
    }
    *out = r;
    return 0;
}

/* A native library (#443, aotextern.py). What it gives back is memory of its own, which the generated code frees with
 * the library's `<name>_free` after these have copied it: so they never free it, and an error of theirs is raised after.
 * `who` is the message for a length or a pointer that is none. */
static TPA_UNUSED int tpa_extern_check(const void *p, int64_t n, const char *who)
{
    return n < 0 || (p == NULL && n > 0) ? tpa_raise(TPA_RuntimeError, who) : 0;
}

/* `n` bytes as a bytes, or (`text`) as the str they are the UTF-8 of. */
static TPA_UNUSED int tpa_extern_bytes(const char *p, int64_t n, int text, const char *who, tpa_str **out)
{
    tpa_str *b = NULL;
    int rc;
    if (tpa_extern_check(p, n, who)) {
        return -1;
    }
    if (n == 0) {
        *out = &tpa_str__empty;
        return 0;
    }
    if (tpa_str__alloc(n, 1, &b)) {
        return -1;
    }
    memcpy(TPA_STR_DATA(b), p, (size_t)n);
    if (!text) {
        *out = b;
        return 0;
    }
    rc = tpa_bytes_decode(b, out);
    tpa_str_release(b);
    return rc;
}

/* The error `which`: `message` of the library as the exception `kind`, or 0 for a class that was not declared: a RuntimeError
 * that names it. The library keeps both strings, so they are copied. `silent`: the library named no error. */
static TPA_UNUSED int tpa_extern_raise(int kind, const char *which, const char *message, const char *silent)
{
    size_t a = kind != 0 || which == NULL ? 0 : strlen(which) + 2, n = message == NULL ? 0 : strlen(message);
    tpa_str *b = NULL, *text = NULL, *shown = NULL;
    int rc;
    if (which == NULL || which[0] == 0) {
        return tpa_raise(TPA_RuntimeError, silent);
    }
    if (a + n == 0) {
        text = &tpa_str__empty;
    } else {
        if (tpa_str__alloc((int64_t)(a + n), 1, &b)) {
            return -1;
        }
        if (a != 0) {
            memcpy(TPA_STR_DATA(b), which, a - 2);
            memcpy(TPA_STR_DATA(b) + a - 2, ": ", 2);
        }
        if (n != 0) {
            memcpy(TPA_STR_DATA(b) + a, message, n);
        }
        rc = tpa_bytes_decode(b, &text);
        tpa_str_release(b);
        if (rc) {
            return -1;
        }
    }
    if (kind == TPA_KeyError) {                 /* its str is the repr of the message */
        rc = tpa_str_repr(text, &shown);
        tpa_str_release(text);
        if (rc) {
            return -1;
        }
        text = shown;
    }
    tpa_raise_str(kind != 0 ? kind : TPA_RuntimeError, text);
    tpa_str_release(text);
    return -1;
}

/* The elements of a list for a library: a place also when the list has none yet, as CPython's `ctypes` gives one. */
static TPA_UNUSED const void *tpa_extern_place(const void *d)
{
    static const int64_t none[1];
    return d != NULL ? d : none;
}

/* The `n` elements of 8 bytes of a list of numbers, in such a block; `len` is their number, not their bytes. */
static TPA_UNUSED int tpa_extern_copy(const void *d, int64_t n, tpa_str **out)
{
    if (tpa_str__alloc(n, 8, out)) {
        return -1;
    }
    if (n > 0) {
        memcpy(TPA_STR_DATA(*out), d, 8 * (size_t)n);
    }
    return 0;
}

/* The int64 elements of a big-capable list, in a block that is released like any str; `before` and `after` are the
 * message of an element that does not fit, around its index. */
static TPA_UNUSED int tpa_extern_ints(const tpa_int_list *l, const char *before, const char *after, tpa_str **out)
{
    int64_t i, v;
    char m[512];
    if (tpa_str__alloc(l->len, 8, out)) {
        return -1;
    }
    for (i = 0; i < l->len; i++) {
        if (tpa_int_to_i64(l->d[i], &v) != 0) {
            snprintf(m, sizeof m, "%s%lld%s", before, (long long)i, after);
            return tpa_raise(TPA_OverflowError, m);
        }
        memcpy(TPA_STR_DATA(*out) + 8 * i, &v, 8);
    }
    return 0;
}

#if defined(TPA_LIBRARY)
/* Library ABI version 5 (leader decision 2026-11-30, not owner-confirmed; the messages are agent proposals): a str
 * crosses the boundary as UTF-8 bytes and a length, strict in both directions, as CPython's utf-8 codec. An argument
 * is decoded as bytes.decode() decodes (CPython's UnicodeDecodeError); a NULL pointer with a length above 0, or a
 * negative length, is the ABI-level TypeError naming the argument (a NULL pointer with length 0 is ""). */
static TPA_UNUSED int tpa_lib_str_in(const char *p, int64_t n, const char *arg, tpa_str **out)
{
    char m[256];
    tpa_str *b = NULL;
    int rc;
    if (n < 0) {
        snprintf(m, sizeof m, "argument '%s' has a negative length", arg);
        return tpa_raise(TPA_TypeError, m);
    }
    if (p == NULL && n > 0) {
        snprintf(m, sizeof m, "argument '%s' is a null str pointer", arg);
        return tpa_raise(TPA_TypeError, m);
    }
    if (n == 0) {
        *out = &tpa_str__empty;
        return 0;
    }
    if (tpa_str__alloc(n, 1, &b)) {
        return -1;
    }
    memcpy(TPA_STR_DATA(b), p, (size_t)n);
    rc = tpa_bytes_decode(b, out);
    tpa_str_release(b);
    return rc;
}

/* A str result or item handed out: s.encode() (a surrogate is CPython's UnicodeEncodeError) into a new block the
 * caller frees with <p>_free, NUL-terminated after `*len` bytes (the text itself may hold NUL). */
static TPA_UNUSED int tpa_lib_str_out(tpa_str *s, char **out, int64_t *len)
{
    tpa_str *b = NULL;
    char *c;
    if (tpa_str_encode(s, &b)) {
        return -1;
    }
    c = (char *)malloc((size_t)b->len + 1);
    if (c == NULL) {
        tpa_str_release(b);
        return tpa_raise(TPA_MemoryError, "");
    }
    memcpy(c, TPA_STR_DATA(b), (size_t)b->len);
    c[b->len] = '\0';
    *out = c;
    *len = b->len;
    tpa_str_release(b);
    return 0;
}

/* `str | None` (ABI version 6, leader decision 2026-11-30, not owner-confirmed): a NULL pointer with length 0 is None
 * (*out NULL), any other pointer a str as tpa_lib_str_in reads it ("" is a non-NULL pointer with length 0). A None
 * result is NULL with length 0; a str result is a block as tpa_lib_str_out makes it (NUL-terminated, so never NULL). */
static TPA_UNUSED int tpa_lib_str_opt_in(const char *p, int64_t n, const char *arg, tpa_str **out)
{
    if (p == NULL && n == 0) {
        *out = NULL;
        return 0;
    }
    return tpa_lib_str_in(p, n, arg, out);
}

static TPA_UNUSED int tpa_lib_str_opt_out(tpa_str *s, char **out, int64_t *len)
{
    if (s == NULL) {
        *out = NULL;
        *len = 0;
        return 0;
    }
    return tpa_lib_str_out(s, out, len);
}
#endif

/* ------------------------------------------------------------------------------------------
 * Tier S3b (design 4.3.3): a handler that binds the exception, `raise` of a bound exception.
 * The exception of a handler is three names of the function: its text (`str(e)`), its class id and its argument kind
 * (tpa_exc_t.argk); `repr(e)` and `type(e).__name__` are made from them on demand.
 * ------------------------------------------------------------------------------------------ */

/* The str of a runtime message (UTF-8; a byte that is not part of a valid sequence, such as the cut of a long message,
 * is its Latin-1 character). */
static int tpa_exc__text_of_msg(tpa_str **out)
{
    const unsigned char *m = (const unsigned char *)tpa_exc.msg;
    uint32_t cps[sizeof tpa_exc.msg];
    size_t n = 0, i = 0, len = strlen(tpa_exc.msg);
    while (i < len) {
        uint32_t c = m[i];
        size_t w = c >= 0xF0u && c < 0xF8u ? 4 : (c >= 0xE0u ? 3 : (c >= 0xC2u ? 2 : 1));
        size_t k;
        if (c < 0x80u || c < 0xC2u || c >= 0xF8u || i + w > len) {
            w = 1;
        }
        if (w > 1) {
            uint32_t v = c & (w == 2 ? 0x1Fu : (w == 3 ? 0x0Fu : 0x07u));
            for (k = 1; k < w; k++) {
                if ((m[i + k] & 0xC0u) != 0x80u) {
                    w = 1;
                    break;
                }
                v = (v << 6) | (m[i + k] & 0x3Fu);
            }
            if (w > 1) {
                c = v;
            }
        }
        cps[n++] = c;
        i += w;
    }
    return tpa_str_from_cps(cps, n, out);
}

/* Enter a handler that binds: the pending exception moves into the three names (the record is then free: a handler
 * may raise and catch other exceptions). -1 only if the text cannot be built (MemoryError replaces the record). */
static TPA_UNUSED int tpa_exc_bind(tpa_str **text, int64_t *cls, int64_t *argk, tpa_str **rtext)
{
    tpa_str *t;
    if (tpa_exc.text != NULL) {
        t = tpa_exc.text;
        tpa_exc.text = NULL;
    }
    else if (tpa_exc__text_of_msg(&t)) {
        return -1;
    }
    tpa_str_release(*text);
    *text = t;
    tpa_str_release(*rtext);
    *rtext = tpa_exc.rtext;
    tpa_exc.rtext = NULL;
    *cls = tpa_exc.kind;
    *argk = tpa_exc.argk;
    tpa_exc.kind = 0;
    tpa_exc.msg[0] = '\0';
    return 0;
}

/* `raise` of a bound exception (a bare `raise` in its handler, `raise e`): the same exception is pending again. */
static TPA_UNUSED int tpa_exc_reraise(int64_t cls, int64_t argk, tpa_str *text, tpa_str *rtext)
{
    tpa_raise_str((int)cls, text);
    tpa_exc.argk = (int)argk;
    tpa_str_retain(rtext);
    tpa_exc.rtext = rtext;
    return -1;
}

/* `repr(e)`: `Class(...)` as CPython's BaseException.__repr__ writes it. */
static TPA_UNUSED int tpa_exc_repr(int64_t cls, int64_t argk, tpa_str *text, tpa_str *rtext, tpa_str **out)
{
    tpa_str *parts[4] = {NULL, NULL, NULL, NULL};
    const char *name = tpa_exc_short_name((int)cls);
    tpa_str *lp = NULL, *rp = NULL, *arg = NULL;
    int rc = -1;
    if (argk == 4) {
        tpa_str_retain(rtext);
        *out = rtext;
        return 0;
    }
    if (tpa_str_from_ascii(name, strlen(name), &parts[0])) {
        goto done;
    }
    if (argk == 0) {
        if (tpa_str_from_ascii("()", 2, &rp)) {
            goto done;
        }
        parts[1] = rp;
        rc = tpa_str_join(parts, 2, out);
        goto done;
    }
    if (argk == 2) {
        parts[1] = text;
        rc = tpa_str_join(parts, 2, out);
        goto done;
    }
    if (tpa_str_from_ascii("(", 1, &lp) || tpa_str_from_ascii(")", 1, &rp)) {
        goto done;
    }
    if (argk == 1 || argk == 6) {        /* (6: `SystemExit('message')`, tier S3e) */
        if (tpa_str_repr(text, &arg)) {
            goto done;
        }
    }
    else {
        arg = text;
        tpa_str_retain(arg);
    }
    parts[1] = lp;
    parts[2] = arg;
    parts[3] = rp;
    rc = tpa_str_join(parts, 4, out);
done:
    tpa_str_release(parts[0]);
    if (argk == 0) {
        tpa_str_release(rp);
    }
    else if (argk != 2) {
        tpa_str_release(lp);
        tpa_str_release(rp);
        tpa_str_release(arg);
    }
    return rc;
}

/* `type(e).__name__` */
static TPA_UNUSED int tpa_exc_type_name(int64_t cls, tpa_str **out)
{
    const char *name = tpa_exc_short_name((int)cls);
    return tpa_str_from_ascii(name, strlen(name), out);
}

#undef TPA__CONT

#endif /* TP_AOT_STR_H */
