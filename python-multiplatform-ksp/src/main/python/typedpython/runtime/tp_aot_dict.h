/*
 * TypedPython AOT mode, tier S step 2b (PR-S2b): `dict[K, V]` (docs/design/typedpython-aot.md 4.3.2, "dict and set";
 * agent proposal, not owner-confirmed; tier S is in 1.0, owner 2026-11-21 21:55).
 *
 * Included after tp_aot.h, tp_aot_int.h and tp_aot_str.h, only by a program that has a dict: a program without one
 * generates the C it generated before.
 *
 * Layout: CPython's compact dict (Objects/dictobject.c of the 3.15 reference interpreter): an index table of
 * 2**log2 slots (-1 empty, -2 a deleted slot, else an entry number) and an entry array in insertion order. A delete
 * leaves its entry empty in place; an insert appends. What a program can observe of the layout is the order of the
 * entries and the moments they are compacted (a resize), which decide what a loop that changes the dict visits and
 * where it raises; so every size rule is CPython's, cited where it is used:
 *   PyDict_MINSIZE 8, USABLE_FRACTION(n) = 2n/3, GROWTH_RATE = used * 3, calculate_log2_keysize,
 *   estimate_log2_keysize, dict_new_presized (displays), insert_to_emptydict, insertion_resize, dictresize
 *   (compacts), delitem_common, dict_popitem_impl (truncates the entry count), clear_lock_held (the empty table),
 *   copy_lock_held (the fast copy keeps the holes), dict_dict_merge (update), dictiter_iternext_threadsafe.
 * The hash function is not CPython's (CPython seeds str hashing per process, so no program can depend on slot
 * positions); equality is CPython's: an int key equals a bool key of the same value (`1 == True`), and the stored key
 * keeps the type it was first inserted with (the per-entry `kbool`), as CPython keeps the first key object.
 *
 * Keys and values are 64-bit words whose meaning the dict's kinds give (`tpa_dw`): an int64, a double's bits, a
 * tagged `tpa_int`, a `tpa_str *`. Owned kinds (TAGGED int, str) hold one reference per stored word. Every function
 * BORROWS the words it is given; a word it hands out (`get`, `pop`, an iterator step) is a NEW reference the caller
 * owns. Status codes as the rest of the runtime: 0 success, -1 with the exception recorded in `tpa_exc`.
 *
 * A value may be a dict (TPA_DV_DICT, a `tpa_dict *`, owned): its type is a part of the outer dict's type, so it
 * cannot hold the outer dict back, and reference counts free it (no cycle collector).
 *
 * A dict crosses a library boundary as `dict[int, int | float | bool]` (the TPA_LIBRARY block at the end).
 *
 * A value may be an instance of one compiled class (TPA_DV_OBJ, #443): the dict is then a `tpa_dict_obj`, the
 * `tpa_dict` followed by the class's retain and release functions (as a `tpa_obj_list` has them) and the functions
 * that make an empty dict of the same sort and free the block. A dict of a cyclic-capable class is a tracked object
 * (`tpa_gc_dict`, tp_aot_gc.h). Values compare by identity; the front end refuses the repr.
 *
 * Not here yet (later, each its own named test): lists as values.
 */
#ifndef TP_AOT_DICT_H
#define TP_AOT_DICT_H

#ifndef TP_AOT_STR_H
#error "tp_aot_dict.h must be included after tp_aot_str.h"
#endif

/* Key kinds. */
#define TPA_DK_I64 0     /* an int64 of a RAW int group; a bool key is 0 or 1 with the entry's kbool set */
#define TPA_DK_INT 1     /* a TAGGED tpa_int, owned */
#define TPA_DK_STR 2     /* a tpa_str *, owned */
#define TPA_DK_TUP 3     /* a tpa_dtup * (a tuple of ints, strs and bools), owned */
/* Value kinds. */
#define TPA_DV_I64 0
#define TPA_DV_F64 1
#define TPA_DV_BOOL 2
#define TPA_DV_INT 3     /* a TAGGED tpa_int, owned */
#define TPA_DV_STR 4     /* a tpa_str *, owned; NULL is None (a `str | None` value) */
#define TPA_DV_DICT 5    /* a tpa_dict *, owned (a dict held as a value) */
#define TPA_DV_OBJ 6     /* an instance of one compiled class, owned, never NULL; the dict is a tpa_dict_obj (#443) */
/* #443 S2: a flag on the kk / vk given to tpa_dict_new: the str keys / values are bytes (kind-1 tpa_str whose code
 * points are the bytes). They hash, compare and are held as strs; only their repr differs (b'...'). */
#define TPA_D_BYTES 0x40

typedef uint64_t tpa_dw;

#define TPA_DICT_MINSIZE 8
#define TPA_DICT_LOG_MINSIZE 3
#define TPA_DICT_USABLE(n) (((n) << 1) / 3)
#define TPA_DICT_EMPTY (-1)
#define TPA_DICT_DUMMY (-2)
#define TPA_DICT_PERTURB_SHIFT 5

typedef struct tpa_dict_entry {
    int64_t hash;
    tpa_dw key;
    tpa_dw value;
    int32_t live;        /* 0: a deleted entry (CPython's me_value == NULL) */
    int32_t kbool;       /* the key was a bool when it was inserted (printed True / False) */
} tpa_dict_entry;

typedef struct tpa_dict {
    tpa_rc_t rc;
    int64_t used;        /* live entries (ma_used) */
    int64_t usable;      /* dk_usable */
    int64_t nentries;    /* dk_nentries */
    int32_t log2;        /* 0: CPython's empty keys (no table, `index` and `e` NULL) */
    int8_t kk, vk;       /* the kinds (TPA_DK_*, TPA_DV_*) */
    uint8_t kbytes, vbytes;  /* #443 S2: the str keys / values are bytes (repr only); the layout's size is unchanged */
    int64_t *index;      /* 2**log2 slots */
    tpa_dict_entry *e;   /* USABLE_FRACTION(2**log2) entries */
#if defined(TPA_SHARED) && defined(TPA_THREADS)
    tpa_stripe_t lock;   /* T1c: the container lock of a dict or set another thread may reach (tp_aot.h `tpa_hold_io`) */
#endif
} tpa_dict;
/* #443: a dict whose values are instances of one compiled class (vk TPA_DV_OBJ). The `tpa_dict` comes first, so every
 * dict function takes it and no other dict's layout changes. */
typedef struct tpa_dict_obj tpa_dict_obj;
struct tpa_dict_obj {
    tpa_dict d;
    tpa_obj_fn ret;
    tpa_obj_fn rel;
    int (*like)(const tpa_dict_obj *o, tpa_dict **out);   /* a new empty dict of the same sort (copy) */
    void (*free_self)(tpa_dict *d);                       /* frees the block once the table is detached: plain, or (a
                                                           * dict of a cyclic-capable class, tp_aot_gc.h) untracked first */
};
#define TPA_DICT_OBJ(dp) ((tpa_dict_obj *)(void *)(dp))
#define TPA_DICT_OBJ_C(dp) ((const tpa_dict_obj *)(const void *)(dp))

/* the kinds of `d` with its bytes flags, as tpa_dict_new and tpa_dict__repr_word take them */
#define TPA__DKK(d) ((d)->kk | ((d)->kbytes ? TPA_D_BYTES : 0))
#define TPA__DVK(d) ((d)->vk | ((d)->vbytes ? TPA_D_BYTES : 0))

/* A tuple key (`dict[tuple[int, str], V]`): an immutable counted tuple of words whose kinds are a static string, one
 * letter an element: 'i' a TAGGED tpa_int (owned), 's' a tpa_str * (owned), 'b' a bool (0 or 1). A dict's tuple keys
 * all have its key type's kinds (the front end makes them so), so two tuples of one dict compare element by element. */
typedef struct tpa_dtup {
    tpa_rc_t rc;
    int32_t n;
    const char *kinds;
    int64_t hash;        /* -1 until computed */
    tpa_dw w[];
} tpa_dtup;

static TPA_UNUSED void tpa_dict_release(struct tpa_dict *d);
static TPA_UNUSED int tpa_dict_eq(const struct tpa_dict *a, const struct tpa_dict *b);
static TPA_UNUSED int tpa_dict_repr(const struct tpa_dict *d, tpa_str **out);

/* ------------------------------------------------------------------------------------------
 * Words: hashing, equality, ownership, repr
 * ------------------------------------------------------------------------------------------ */

static inline uint64_t tpa_dict__mix(uint64_t x)
{
    x ^= x >> 33;
    x *= 0xff51afd7ed558ccdULL;
    x ^= x >> 33;
    x *= 0xc4ceb9fe1a85ec53ULL;
    x ^= x >> 33;
    return x;
}

static int64_t tpa_dict__hash_str(tpa_str *s)
{
    uint64_t h = 1469598103934665603ULL;
    int64_t i;
    if (s->hash != -1) {
        return s->hash;
    }
    for (i = 0; i < s->len; i++) {
        uint32_t c = s->kind == 1 ? TPA_STR_DATA(s)[i]
                   : s->kind == 2 ? ((uint16_t *)TPA_STR_DATA(s))[i] : ((uint32_t *)TPA_STR_DATA(s))[i];
        h = (h ^ c) * 1099511628211ULL;
    }
    h = tpa_dict__mix(h) & 0x3fffffffffffffffULL;      /* never -1 */
#if !defined(TPA_THREADS)
    /* (a literal is shared and never written; in a library build no str is: one item of a list[str] may be hashed by
     * two threads at once, so the hash is computed each time there) */
    if (!tpa_str__immortal(s)) {
        s->hash = (int64_t)h;
    }
#endif
    return (int64_t)h;
}

static int64_t tpa_dtup__hash(tpa_dtup *t);
static int tpa_dtup__eq(const tpa_dtup *a, const tpa_dtup *b);

/* Equal ints hash equal, whatever their representation (a TAGGED small and an int64 of the same value never meet in
 * one dict, but a small and a big never hold one value either: the tagged form is canonical). */
static int64_t tpa_dict__hash(const tpa_dict *d, tpa_dw k)
{
    if (d->kk == TPA_DK_TUP) {
        return tpa_dtup__hash((tpa_dtup *)(uintptr_t)k);
    }
    if (d->kk == TPA_DK_STR) {
        return tpa_dict__hash_str((tpa_str *)(uintptr_t)k);
    }
    if (d->kk == TPA_DK_INT && !((tpa_int)k & 1u)) {
        tpa_big *b = tpa_int__big((tpa_int)k);
        uint64_t h = b->neg ? 0x9e3779b97f4a7c15ULL : 0;
        uint32_t i;
        for (i = 0; i < b->n; i++) {
            h = tpa_dict__mix(h ^ b->d[i]);
        }
        return (int64_t)(h & 0x3fffffffffffffffULL);
    }
    {
        int64_t v = d->kk == TPA_DK_INT ? tpa_int_small_value((tpa_int)k) : (int64_t)k;
        return (int64_t)(tpa_dict__mix((uint64_t)v) & 0x3fffffffffffffffULL);
    }
}

static int tpa_dict__key_eq(const tpa_dict *d, tpa_dw a, tpa_dw b)
{
    if (d->kk == TPA_DK_TUP) {
        return tpa_dtup__eq((const tpa_dtup *)(uintptr_t)a, (const tpa_dtup *)(uintptr_t)b);
    }
    if (d->kk == TPA_DK_STR) {
        return tpa_str_eq((tpa_str *)(uintptr_t)a, (tpa_str *)(uintptr_t)b);
    }
    if (d->kk == TPA_DK_INT) {
        return tpa_int_eq((tpa_int)a, (tpa_int)b);
    }
    return a == b;
}

static void tpa_dict__key_retain(const tpa_dict *d, tpa_dw k)
{
    if (d->kk == TPA_DK_TUP) {
        TPA_RC_INC((tpa_dtup *)(uintptr_t)k);
    }
    else if (d->kk == TPA_DK_STR) {
        tpa_str_retain((tpa_str *)(uintptr_t)k);
    }
    else if (d->kk == TPA_DK_INT) {
        tpa_int_retain((tpa_int)k);
    }
}

static TPA_UNUSED void tpa_dtup_release(tpa_dtup *t);

static void tpa_dict__key_release(const tpa_dict *d, tpa_dw k)
{
    if (d->kk == TPA_DK_TUP) {
        tpa_dtup_release((tpa_dtup *)(uintptr_t)k);
    }
    else if (d->kk == TPA_DK_STR) {
        tpa_str_release((tpa_str *)(uintptr_t)k);
    }
    else if (d->kk == TPA_DK_INT) {
        tpa_int_release((tpa_int)k);
    }
}

static void tpa_dict__value_retain(const tpa_dict *d, tpa_dw v)
{
    if (d->vk == TPA_DV_STR) {
        tpa_str_retain((tpa_str *)(uintptr_t)v);
    }
    else if (d->vk == TPA_DV_INT) {
        tpa_int_retain((tpa_int)v);
    }
    else if (d->vk == TPA_DV_DICT) {
        TPA_RC_INC((tpa_dict *)(uintptr_t)v);
    }
    else if (d->vk == TPA_DV_OBJ && v != 0) {         /* (0: None, the absent key of a `get` without a default) */
        TPA_DICT_OBJ_C(d)->ret((void *)(uintptr_t)v);
    }
}

static void tpa_dict__value_release(const tpa_dict *d, tpa_dw v)
{
    if (d->vk == TPA_DV_STR) {
        tpa_str_release((tpa_str *)(uintptr_t)v);
    }
    else if (d->vk == TPA_DV_INT) {
        tpa_int_release((tpa_int)v);
    }
    else if (d->vk == TPA_DV_DICT) {
        tpa_dict_release((tpa_dict *)(uintptr_t)v);
    }
    else if (d->vk == TPA_DV_OBJ && v != 0) {
        TPA_DICT_OBJ_C(d)->rel((void *)(uintptr_t)v);
    }
}

static TPA_UNUSED int tpa_dtup_repr(const tpa_dtup *t, tpa_str **out);

/* repr of a key (`kbool`: the key is a bool) or of a value, as a new str. */
static int tpa_dict__repr_word(int is_key, int kind, int kbool, tpa_dw w, tpa_str **out)
{
    if (kind & TPA_D_BYTES) {                /* #443 S2: a bytes key or value */
        return tpa_bytes_repr((tpa_str *)(uintptr_t)w, out);
    }
    if (is_key && kind == TPA_DK_TUP) {
        return tpa_dtup_repr((const tpa_dtup *)(uintptr_t)w, out);
    }
    if (is_key ? kbool : kind == TPA_DV_BOOL) {
        /* (a bool looking up a dict of TAGGED ints is the small int 0 or 1, whose word is not 0 or 1) */
        int64_t b = is_key && kind == TPA_DK_INT ? tpa_int_small_value((tpa_int)w) : (int64_t)w;
        return b ? tpa_str_from_ascii("True", 4, out) : tpa_str_from_ascii("False", 5, out);
    }
    if (is_key ? kind == TPA_DK_STR : kind == TPA_DV_STR) {
        tpa_str *s = (tpa_str *)(uintptr_t)w;
        return s == NULL ? tpa_str_from_ascii("None", 4, out) : tpa_str_repr(s, out);
    }
    if (is_key ? kind == TPA_DK_INT : kind == TPA_DV_INT) {
        return tpa_str_from_int((tpa_int)w, out);
    }
    if (!is_key && kind == TPA_DV_DICT) {
        return tpa_dict_repr((const tpa_dict *)(uintptr_t)w, out);
    }
    if (!is_key && kind == TPA_DV_F64) {
        double x;
        char buf[40];
        int n;
        memcpy(&x, &w, sizeof x);
        n = tpa_repr_f64(x, buf);
        return tpa_str_from_ascii(buf, (size_t)n, out);
    }
    return tpa_str_from_i64((int64_t)w, out);
}

/* KeyError(key): the message is the key's repr, as `str(KeyError(k))` is, in UTF-8 (a repr holds no surrogate: it
 * escapes them). The exception record keeps up to 1023 bytes of it (tp_aot.h); a longer repr is cut there. */
static int tpa_dict__key_error(const tpa_dict *d, tpa_dw k, int kbool)
{
    tpa_str *r = NULL;
    char m[sizeof tpa_exc.msg];
    size_t n = 0;
    int64_t i;
    if (tpa_dict__repr_word(1, TPA__DKK(d), kbool, k, &r)) {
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
    return tpa_raise(TPA_KeyError, m);
}

/* ------------------------------------------------------------------------------------------
 * Tuple keys
 * ------------------------------------------------------------------------------------------ */

/* A new tuple of the `n` words `w` (borrowed: each owned element is retained) whose kinds are `kinds`. */
static TPA_UNUSED int tpa_dtup_new(const char *kinds, int32_t n, const tpa_dw *w, tpa_dtup **out)
{
    int32_t i;
    tpa_dtup *t = (tpa_dtup *)malloc(sizeof(tpa_dtup) + (size_t)n * sizeof(tpa_dw));
    if (t == NULL) {
        return tpa_raise(TPA_MemoryError, "");
    }
    t->rc = 1;
    t->n = n;
    t->kinds = kinds;
    t->hash = -1;
    for (i = 0; i < n; i++) {
        t->w[i] = w[i];
        if (kinds[i] == 'i') {
            tpa_int_retain((tpa_int)w[i]);
        }
        else if (kinds[i] == 's') {
            tpa_str_retain((tpa_str *)(uintptr_t)w[i]);
        }
    }
    *out = t;
    return 0;
}

static TPA_UNUSED void tpa_dtup_release(tpa_dtup *t)
{
    if (t != NULL && TPA_RC_DEC_IS_ZERO(t)) {
        int32_t i;
        for (i = 0; i < t->n; i++) {            /* (tupledealloc releases the items last to first) */
            int32_t j = t->n - 1 - i;
            if (t->kinds[j] == 'i') {
                tpa_int_release((tpa_int)t->w[j]);
            }
            else if (t->kinds[j] == 's') {
                tpa_str_release((tpa_str *)(uintptr_t)t->w[j]);
            }
        }
        free(t);
    }
}

/* Element hashes as a key of that kind hashes (an int as an int key, a str as a str key, a bool as 0 or 1), mixed in
 * order: equal tuples hash equal. (Not CPython's xxHash: no program sees a hash, CPython seeds str hashing.) */
static int64_t tpa_dtup__hash(tpa_dtup *t)
{
    uint64_t h = 0x27d4eb2f165667c5ULL;
    int32_t i;
    if (t->hash != -1) {
        return t->hash;
    }
    for (i = 0; i < t->n; i++) {
        tpa_dict probe;
        memset(&probe, 0, sizeof probe);
        probe.kk = t->kinds[i] == 'i' ? TPA_DK_INT : t->kinds[i] == 's' ? TPA_DK_STR : TPA_DK_I64;
        h = tpa_dict__mix(h ^ (uint64_t)tpa_dict__hash(&probe, t->w[i]) ^ (uint64_t)i);
    }
    t->hash = (int64_t)(h & 0x3fffffffffffffffULL);
    return t->hash;
}

/* a == b of two tuples of the same kinds: element by element (tuplerichcompare; int, str and bool items compare by
 * value, which is what the identity-or-equality test gives for them). */
static int tpa_dtup__eq(const tpa_dtup *a, const tpa_dtup *b)
{
    int32_t i;
    if (a == b) {
        return 1;
    }
    if (a->n != b->n) {
        return 0;
    }
    for (i = 0; i < a->n; i++) {
        if (a->kinds[i] == 'i' ? !tpa_int_eq((tpa_int)a->w[i], (tpa_int)b->w[i])
            : a->kinds[i] == 's' ? !tpa_str_eq((tpa_str *)(uintptr_t)a->w[i], (tpa_str *)(uintptr_t)b->w[i])
            : a->w[i] != b->w[i]) {
            return 0;
        }
    }
    return 1;
}

/* repr(t): "(1, 'a')", "(True,)" (tuplerepr). */
static TPA_UNUSED int tpa_dtup_repr(const tpa_dtup *t, tpa_str **out)
{
    int32_t i;
    int64_t k = 0;
    tpa_str **parts = (tpa_str **)calloc((size_t)(2 * t->n + 2), sizeof(tpa_str *));
    int rc = 0;
    if (parts == NULL) {
        return tpa_raise(TPA_MemoryError, "");
    }
    parts[k++] = &tpa_str__latin1['('].h;
    for (i = 0; i < t->n && rc == 0; i++) {
        if (i > 0) {
            rc = tpa_str_from_ascii(", ", 2, &parts[k++]);
        }
        if (rc == 0) {
            char c = t->kinds[i];
            rc = c == 'i' ? tpa_str_from_int((tpa_int)t->w[i], &parts[k++])
               : c == 's' ? tpa_str_repr((tpa_str *)(uintptr_t)t->w[i], &parts[k++])
               : t->w[i] ? tpa_str_from_ascii("True", 4, &parts[k++]) : tpa_str_from_ascii("False", 5, &parts[k++]);
        }
    }
    if (rc == 0) {
        rc = t->n == 1 ? tpa_str_from_ascii(",)", 2, &parts[k++]) : 0;
        if (t->n != 1) {
            parts[k++] = &tpa_str__latin1[')'].h;
        }
    }
    if (rc == 0) {
        rc = tpa_str_join(parts, (size_t)k, out);
    }
    for (i = 0; i < (int32_t)k; i++) {
        tpa_str_release(parts[i]);
    }
    free(parts);
    return rc;
}

/* ------------------------------------------------------------------------------------------
 * The table
 * ------------------------------------------------------------------------------------------ */

static int tpa_dict__bit_length(uint64_t x)
{
    int n = 0;
    while (x) {
        n++;
        x >>= 1;
    }
    return n;
}

/* calculate_log2_keysize (CPython 3.14 and later; 3.13 rounded `minsize | 8` and gave 16 slots for 5): the smallest
 * table of at least `minsize` slots, at least 8. */
static int tpa_dict__log2_for(int64_t minsize)
{
    if (minsize < TPA_DICT_MINSIZE) {
        minsize = TPA_DICT_MINSIZE;
    }
    return tpa_dict__bit_length((uint64_t)minsize - 1);
}

/* estimate_log2_keysize: room for `n` entries without a resize. */
static int tpa_dict__log2_estimate(int64_t n)
{
    return tpa_dict__log2_for((n * 3 + 1) / 2);
}

/* new_keys_object: an empty table of 2**log2 slots, its usable count and no entries. */
static int tpa_dict__alloc_table(int log2, int64_t **index, tpa_dict_entry **e, int64_t *usable)
{
    int64_t size, n, i;
    if (log2 >= 62) {
        return tpa_raise(TPA_MemoryError, "");
    }
    size = (int64_t)1 << log2;
    n = TPA_DICT_USABLE(size);
    if ((uint64_t)size > SIZE_MAX / sizeof(int64_t) || (uint64_t)n > SIZE_MAX / sizeof(tpa_dict_entry)) {
        return tpa_raise(TPA_MemoryError, "");
    }
    *index = (int64_t *)malloc((size_t)size * sizeof(int64_t));
    *e = (tpa_dict_entry *)calloc((size_t)n, sizeof(tpa_dict_entry));
    if (*index == NULL || *e == NULL) {
        free(*index);
        free(*e);
        *index = NULL;
        *e = NULL;
        return tpa_raise(TPA_MemoryError, "");
    }
    for (i = 0; i < size; i++) {
        (*index)[i] = TPA_DICT_EMPTY;
    }
    *usable = n;
    return 0;
}

/* The slot of the index table holding entry `ix` (lookdict_index). */
static int64_t tpa_dict__slot_of(const tpa_dict *d, int64_t hash, int64_t ix)
{
    uint64_t mask = ((uint64_t)1 << d->log2) - 1, perturb = (uint64_t)hash, i = (uint64_t)hash & mask;
    for (;;) {
        if (d->index[i] == ix) {
            return (int64_t)i;
        }
        perturb >>= TPA_DICT_PERTURB_SHIFT;
        i = (i * 5 + perturb + 1) & mask;
    }
}

/* find_empty_slot: the first slot on the probe sequence that holds no entry (empty or deleted). */
static int64_t tpa_dict__free_slot(int64_t *index, int log2, int64_t hash)
{
    uint64_t mask = ((uint64_t)1 << log2) - 1, perturb = (uint64_t)hash, i = (uint64_t)hash & mask;
    while (index[i] >= 0) {
        perturb >>= TPA_DICT_PERTURB_SHIFT;
        i = (i * 5 + perturb + 1) & mask;
    }
    return (int64_t)i;
}

/* The entry number of `k`, or -1. */
static int64_t tpa_dict__lookup(const tpa_dict *d, tpa_dw k, int64_t hash)
{
    uint64_t mask, perturb, i;
    if (d->log2 == 0) {
        return -1;
    }
    mask = ((uint64_t)1 << d->log2) - 1;
    perturb = (uint64_t)hash;
    i = (uint64_t)hash & mask;
    for (;;) {
        int64_t ix = d->index[i];
        if (ix == TPA_DICT_EMPTY) {
            return -1;
        }
        if (ix >= 0 && d->e[ix].hash == hash && tpa_dict__key_eq(d, d->e[ix].key, k)) {
            return ix;
        }
        perturb >>= TPA_DICT_PERTURB_SHIFT;
        i = (i * 5 + perturb + 1) & mask;
    }
}

/* dictresize: a new table of 2**log2 slots holding the live entries in order, compacted. */
static int tpa_dict__resize(tpa_dict *d, int log2)
{
    int64_t *index = NULL, usable = 0, i, j = 0;
    tpa_dict_entry *e = NULL;
    if (tpa_dict__alloc_table(log2, &index, &e, &usable)) {
        return -1;
    }
    for (i = 0; i < d->nentries; i++) {
        if (d->e[i].live) {
            e[j] = d->e[i];
            index[tpa_dict__free_slot(index, log2, e[j].hash)] = j;
            j++;
        }
    }
    free(d->index);
    free(d->e);
    d->index = index;
    d->e = e;
    d->log2 = log2;
    d->usable = usable - j;
    d->nentries = j;
    return 0;
}

/* Appends a new entry (the key is not in the dict); takes the references the caller passes. insert_to_emptydict on
 * the empty table, insertion_resize when no entry is usable, then insert_combined_dict. */
static int tpa_dict__append(tpa_dict *d, tpa_dw k, int kbool, int64_t hash, tpa_dw v)
{
    tpa_dict_entry *ep;
    if (d->log2 == 0) {
        if (tpa_dict__alloc_table(TPA_DICT_LOG_MINSIZE, &d->index, &d->e, &d->usable)) {
            return -1;
        }
        d->log2 = TPA_DICT_LOG_MINSIZE;
        d->nentries = 0;
    }
    else if (d->usable <= 0 && tpa_dict__resize(d, tpa_dict__log2_for(d->used * 3))) {
        return -1;
    }
    d->index[tpa_dict__free_slot(d->index, d->log2, hash)] = d->nentries;
    ep = &d->e[d->nentries];
    ep->hash = hash;
    ep->key = k;
    ep->value = v;
    ep->live = 1;
    ep->kbool = kbool;
    d->usable--;
    d->nentries++;
    d->used++;
    return 0;
}

/* ------------------------------------------------------------------------------------------
 * Objects
 * ------------------------------------------------------------------------------------------ */

/* A new dict: `{}` (presize 0) or a display of `presize` pairs (dict_new_presized: up to USABLE_FRACTION(8) pairs
 * start from the empty table, more from a table that holds them all, at most 2**17 slots). */
static int tpa_dict__presize(tpa_dict *d, int64_t presize)
{
    if (presize > TPA_DICT_USABLE(TPA_DICT_MINSIZE)) {
        int log2 = presize > TPA_DICT_USABLE((int64_t)1 << 17) ? 17 : tpa_dict__log2_estimate(presize);
        if (tpa_dict__alloc_table(log2, &d->index, &d->e, &d->usable)) {
            return -1;
        }
        d->log2 = log2;
    }
    return 0;
}

static TPA_UNUSED int tpa_dict_new(int kk, int vk, int64_t presize, tpa_dict **out)
{
    tpa_dict *d = (tpa_dict *)calloc(1, sizeof(tpa_dict));
    if (d == NULL) {
        return tpa_raise(TPA_MemoryError, "");
    }
    d->rc = 1;
    d->kk = (int8_t)(kk & ~TPA_D_BYTES);
    d->vk = (int8_t)(vk & ~TPA_D_BYTES);
    d->kbytes = (uint8_t)((kk & TPA_D_BYTES) != 0);
    d->vbytes = (uint8_t)((vk & TPA_D_BYTES) != 0);
    if (tpa_dict__presize(d, presize)) {
        free(d);
        return -1;
    }
    *out = d;
    return 0;
}

/* #443: a new empty dict of instances (`ret` / `rel`: the class's retain and release). */
static void tpa_dict_obj__free_plain(tpa_dict *d)
{
    free(d);
}

static int tpa_dict_obj__like(const tpa_dict_obj *o, tpa_dict **out);

static void tpa_dict_obj__init(tpa_dict_obj *o, int kk, tpa_obj_fn ret, tpa_obj_fn rel)
{
    o->d.rc = 1;
    o->d.kk = (int8_t)(kk & ~TPA_D_BYTES);
    o->d.vk = TPA_DV_OBJ;
    o->d.kbytes = (uint8_t)((kk & TPA_D_BYTES) != 0);
    o->ret = ret;
    o->rel = rel;
    o->like = tpa_dict_obj__like;
    o->free_self = tpa_dict_obj__free_plain;
}

static TPA_UNUSED int tpa_dict_new_obj(int kk, int64_t presize, tpa_obj_fn ret, tpa_obj_fn rel, tpa_dict **out)
{
    tpa_dict_obj *o = (tpa_dict_obj *)calloc(1, sizeof(tpa_dict_obj));
    if (o == NULL) {
        return tpa_raise(TPA_MemoryError, "");
    }
    tpa_dict_obj__init(o, kk, ret, rel);
    if (tpa_dict__presize(&o->d, presize)) {
        free(o);
        return -1;
    }
    *out = &o->d;
    return 0;
}

static int tpa_dict_obj__like(const tpa_dict_obj *o, tpa_dict **out)
{
    return tpa_dict_new_obj(TPA__DKK(&o->d), 0, o->ret, o->rel, out);
}

/* The entries' references, in entry order (free_keys_object: each key, then its value). */
static void tpa_dict__drop_entries(const tpa_dict *d, tpa_dict_entry *e, int64_t n)
{
    int64_t i;
    for (i = 0; i < n; i++) {
        if (e[i].live) {
            tpa_dict__key_release(d, e[i].key);
            tpa_dict__value_release(d, e[i].value);
        }
    }
}

static inline void tpa_dict_retain(tpa_dict *d)
{
    if (d != NULL) {
        TPA_RC_INC(d);
    }
}

static TPA_UNUSED void tpa_dict_release(tpa_dict *d)
{
    if (d != NULL && TPA_RC_DEC_IS_ZERO(d)) {
        if (d->vk == TPA_DV_OBJ) {
            /* As tpa_obj_list_release: a tracked dict leaves the collector's list, and its block is freed, before the
             * value releases below cascade (they may free other tracked objects and their dicts). */
            tpa_dict_obj o = *TPA_DICT_OBJ(d);
            o.free_self(d);
            tpa_dict__drop_entries(&o.d, o.d.e, o.d.nentries);
            free(o.d.index);
            free(o.d.e);
            return;
        }
        tpa_dict__drop_entries(d, d->e, d->nentries);
        free(d->index);
        free(d->e);
        free(d);
    }
}

static TPA_UNUSED void tpa_dict_release_v(void *p) { tpa_dict_release((tpa_dict *)p); }       /* #735: a frame group item */

/* A float value's word and back (its bits). */
static inline tpa_dw tpa_dict_f64(double x)
{
    tpa_dw w;
    memcpy(&w, &x, sizeof w);
    return w;
}

static inline double tpa_dict_to_f64(tpa_dw w)
{
    double x;
    memcpy(&x, &w, sizeof x);
    return x;
}

/* `name = value` of a dict name (borrows v, as tpa_str_list_set): the new reference is held before the old one is
 * released. */
static inline void tpa_dict_set(tpa_dict **slot, tpa_dict *v)
{
    tpa_dict *old = *slot;
    tpa_dict_retain(v);
    *slot = v;
    tpa_dict_release(old);
}

/* Empties a dict slot (its reference released). */
static inline void tpa_dict_drop(tpa_dict **slot)
{
    tpa_dict *old = *slot;
    *slot = NULL;
    tpa_dict_release(old);
}

static inline int64_t tpa_dict_len(const tpa_dict *d) { return d->used; }

/* d[k] = v (borrows k and v). A new key is appended; an existing one keeps its key word (and its kbool) and gets the
 * new value, the old value released after the new one is stored (insertdict). */
static TPA_UNUSED int tpa_dict_setitem(tpa_dict *d, tpa_dw k, int kbool, tpa_dw v)
{
    int64_t hash = tpa_dict__hash(d, k), ix = tpa_dict__lookup(d, k, hash);
    if (ix >= 0) {
        tpa_dw old = d->e[ix].value;
        tpa_dict__value_retain(d, v);
        d->e[ix].value = v;
        tpa_dict__value_release(d, old);
        return 0;
    }
    tpa_dict__key_retain(d, k);
    tpa_dict__value_retain(d, v);
    if (tpa_dict__append(d, k, kbool, hash, v)) {
        tpa_dict__key_release(d, k);
        tpa_dict__value_release(d, v);
        return -1;
    }
    return 0;
}

/* d[k] (a new reference in *out), KeyError(repr(k)) when absent. */
static TPA_UNUSED int tpa_dict_getitem(const tpa_dict *d, tpa_dw k, int kbool, tpa_dw *out)
{
    int64_t ix = tpa_dict__lookup(d, k, tpa_dict__hash(d, k));
    if (ix < 0) {
        return tpa_dict__key_error(d, k, kbool);
    }
    tpa_dict__value_retain(d, d->e[ix].value);
    *out = d->e[ix].value;
    return 0;
}

/* k in d. */
static TPA_UNUSED int tpa_dict_contains(const tpa_dict *d, tpa_dw k)
{
    return tpa_dict__lookup(d, k, tpa_dict__hash(d, k)) >= 0;
}

/* d.get(k, dflt): the value or dflt, a new reference. */
static TPA_UNUSED void tpa_dict_get(const tpa_dict *d, tpa_dw k, tpa_dw dflt, tpa_dw *out)
{
    int64_t ix = tpa_dict__lookup(d, k, tpa_dict__hash(d, k));
    tpa_dw v = ix >= 0 ? d->e[ix].value : dflt;
    tpa_dict__value_retain(d, v);
    *out = v;
}

/* Removes entry ix (delitem_common): the slot becomes a deleted one, the entry empty in place, the key released,
 * then the value unless the caller takes it (`take`). */
static void tpa_dict__remove(tpa_dict *d, int64_t ix, tpa_dw *take)
{
    tpa_dict_entry *ep = &d->e[ix];
    tpa_dw k = ep->key, v = ep->value;
    d->index[tpa_dict__slot_of(d, ep->hash, ix)] = TPA_DICT_DUMMY;
    d->used--;
    ep->live = 0;
    ep->key = 0;
    ep->value = 0;
    ep->hash = 0;
    tpa_dict__key_release(d, k);
    if (take != NULL) {
        *take = v;
    }
    else {
        tpa_dict__value_release(d, v);
    }
}

/* del d[k]: KeyError(repr(k)) when absent. */
static TPA_UNUSED int tpa_dict_delitem(tpa_dict *d, tpa_dw k, int kbool)
{
    int64_t ix = tpa_dict__lookup(d, k, tpa_dict__hash(d, k));
    if (ix < 0) {
        return tpa_dict__key_error(d, k, kbool);
    }
    tpa_dict__remove(d, ix, NULL);
    return 0;
}

/* d.pop(k) (has_default 0: KeyError(repr(k)) when absent) or d.pop(k, dflt): the value, a new reference. */
static TPA_UNUSED int tpa_dict_pop(tpa_dict *d, tpa_dw k, int kbool, int has_default, tpa_dw dflt, tpa_dw *out)
{
    int64_t ix;
    if (d->used == 0) {
        ix = -1;                                     /* (_PyDict_Pop: an empty dict is not searched) */
    }
    else {
        ix = tpa_dict__lookup(d, k, tpa_dict__hash(d, k));
    }
    if (ix < 0) {
        if (!has_default) {
            return tpa_dict__key_error(d, k, kbool);
        }
        tpa_dict__value_retain(d, dflt);
        *out = dflt;
        return 0;
    }
    tpa_dict__remove(d, ix, out);
    return 0;
}

/* d.setdefault(k, dflt): the value now stored under k, a new reference (dflt inserted when absent). */
static TPA_UNUSED int tpa_dict_setdefault(tpa_dict *d, tpa_dw k, int kbool, tpa_dw dflt, tpa_dw *out)
{
    int64_t hash = tpa_dict__hash(d, k), ix = tpa_dict__lookup(d, k, hash);
    if (ix < 0) {
        tpa_dict__key_retain(d, k);
        tpa_dict__value_retain(d, dflt);
        if (tpa_dict__append(d, k, kbool, hash, dflt)) {
            tpa_dict__key_release(d, k);
            tpa_dict__value_release(d, dflt);
            return -1;
        }
        ix = d->nentries - 1;
    }
    tpa_dict__value_retain(d, d->e[ix].value);
    *out = d->e[ix].value;
    return 0;
}

/* d.popitem(): the last live entry, its key and value as new references (the caller owns both); the entry count
 * is truncated to it and nothing becomes usable (dict_popitem_impl). */
static TPA_UNUSED int tpa_dict_popitem(tpa_dict *d, tpa_dw *k, int *kbool, tpa_dw *v)
{
    int64_t i;
    tpa_dict_entry *ep;
    if (d->used == 0) {
        return tpa_raise(TPA_KeyError, "'popitem(): dictionary is empty'");
    }
    i = d->nentries - 1;
    while (i >= 0 && !d->e[i].live) {
        i--;
    }
    ep = &d->e[i];
    d->index[tpa_dict__slot_of(d, ep->hash, i)] = TPA_DICT_DUMMY;
    *k = ep->key;
    *kbool = ep->kbool;
    *v = ep->value;
    ep->live = 0;
    ep->key = 0;
    ep->value = 0;
    d->nentries = i;
    d->used--;
    return 0;
}

/* d.clear(): the empty table, then the old entries' references released in entry order (clear_lock_held). */
static TPA_UNUSED void tpa_dict_clear(tpa_dict *d)
{
    int64_t *index = d->index, n = d->nentries;
    tpa_dict_entry *e = d->e;
    if (d->log2 == 0) {
        return;
    }
    d->index = NULL;
    d->e = NULL;
    d->log2 = 0;
    d->used = 0;
    d->usable = 0;
    d->nentries = 0;
    tpa_dict__drop_entries(d, e, n);
    free(index);
    free(e);
}

/* A copy of the table of `src` with every live word retained (clone_combined_dict_keys: holes kept). */
static int tpa_dict__clone_into(tpa_dict *dst, const tpa_dict *src)
{
    int64_t size = (int64_t)1 << src->log2, n = TPA_DICT_USABLE(size), i;
    int64_t *index = (int64_t *)malloc((size_t)size * sizeof(int64_t));
    tpa_dict_entry *e = (tpa_dict_entry *)calloc((size_t)n, sizeof(tpa_dict_entry));
    if (index == NULL || e == NULL) {
        free(index);
        free(e);
        return tpa_raise(TPA_MemoryError, "");
    }
    memcpy(index, src->index, (size_t)size * sizeof(int64_t));
    memcpy(e, src->e, (size_t)src->nentries * sizeof(tpa_dict_entry));
    for (i = 0; i < src->nentries; i++) {
        if (e[i].live) {
            tpa_dict__key_retain(src, e[i].key);
            tpa_dict__value_retain(src, e[i].value);
        }
    }
    dst->index = index;
    dst->e = e;
    dst->log2 = src->log2;
    dst->usable = src->usable;
    dst->nentries = src->nentries;
    dst->used = src->used;
    return 0;
}

/* d.update(o) (dict_dict_merge with override 1): nothing for an empty o or o itself; into an empty d a clean, small
 * or dense o is cloned; else one resize first when o could not fit, then each of o's entries set in order. */
static TPA_UNUSED int tpa_dict_update(tpa_dict *d, const tpa_dict *o)
{
    int64_t i, size;
    if (o == d || o->used == 0) {
        return 0;
    }
    if (d->used == 0 && o->used == o->nentries
            && (o->log2 == TPA_DICT_LOG_MINSIZE || TPA_DICT_USABLE(((int64_t)1 << o->log2) / 2) < o->used)) {
        tpa_dict tmp;
        memset(&tmp, 0, sizeof tmp);
        if (tpa_dict__clone_into(&tmp, o)) {
            return -1;
        }
        tpa_dict_clear(d);                           /* (the empty table may still hold deleted entries) */
        d->index = tmp.index;
        d->e = tmp.e;
        d->log2 = tmp.log2;
        d->usable = tmp.usable;
        d->nentries = tmp.nentries;
        d->used = tmp.used;
        return 0;
    }
    size = d->log2 == 0 ? 1 : (int64_t)1 << d->log2;   /* (the empty table has one slot in CPython) */
    if (TPA_DICT_USABLE(size) < o->used && tpa_dict__resize(d, tpa_dict__log2_estimate(d->used + o->used))) {
        return -1;
    }
    for (i = 0; i < o->nentries; i++) {
        if (o->e[i].live && tpa_dict_setitem(d, o->e[i].key, o->e[i].kbool, o->e[i].value)) {
            return -1;
        }
    }
    return 0;
}

/* d.copy() / dict(d) (copy_lock_held): an empty dict for an empty d; the fast copy (the table as it is, holes kept)
 * when at most a third of the entries are deleted; else an empty dict updated from d. */
static TPA_UNUSED int tpa_dict_copy(const tpa_dict *d, tpa_dict **out)
{
    tpa_dict *c = NULL;
    if (d->vk == TPA_DV_OBJ ? TPA_DICT_OBJ_C(d)->like(TPA_DICT_OBJ_C(d), &c) : tpa_dict_new(TPA__DKK(d), TPA__DVK(d), 0, &c)) {
        return -1;
    }
    if (d->used != 0) {
        int rc = d->used >= (d->nentries * 2) / 3 ? tpa_dict__clone_into(c, d) : tpa_dict_update(c, d);
        if (rc) {
            tpa_dict_release(c);
            return -1;
        }
    }
    *out = c;
    return 0;
}

/* ------------------------------------------------------------------------------------------
 * Iteration (dictiter_iternext_threadsafe; one thread here): the iterator holds the dict, the used count it saw
 * at its creation, the next entry number and how many entries it may still produce.
 * ------------------------------------------------------------------------------------------ */
typedef struct tpa_dict_iter {
    tpa_dict *d;          /* held by the iterator; NULL once it is exhausted */
    int64_t used;
    int64_t pos;
    int64_t len;
} tpa_dict_iter;

static TPA_UNUSED void tpa_dict_iter_start(tpa_dict_iter *it, tpa_dict *d)
{
    tpa_dict_retain(d);
    it->d = d;
    it->used = d->used;
    it->pos = 0;
    it->len = d->used;
}

static TPA_UNUSED void tpa_dict_iter_end(tpa_dict_iter *it)
{
    tpa_dict_release(it->d);
    it->d = NULL;
}

/* 1 and the entry's key, kbool and value as new references (each out pointer may be NULL: not wanted); 0 at the
 * end; -1 with CPython's RuntimeError when the dict changed size since the iterator was made (sticky) or produced
 * more entries than it held. */
static TPA_UNUSED int tpa_dict_iter_next(tpa_dict_iter *it, tpa_dw *k, int *kbool, tpa_dw *v)
{
    tpa_dict *d = it->d;
    int64_t i;
    if (d == NULL) {
        return 0;
    }
    if (it->used != d->used) {
        it->used = -1;
        return tpa_raise(TPA_RuntimeError, "dictionary changed size during iteration");
    }
    i = it->pos;
    while (i < d->nentries && !d->e[i].live) {
        i++;
    }
    if (i >= d->nentries) {
        tpa_dict_iter_end(it);
        return 0;
    }
    if (it->len == 0) {
        tpa_dict_iter_end(it);
        return tpa_raise(TPA_RuntimeError, "dictionary keys changed during iteration");
    }
    it->pos = i + 1;
    it->len--;
    if (k != NULL) {
        tpa_dict__key_retain(d, d->e[i].key);
        *k = d->e[i].key;
    }
    if (kbool != NULL) {
        *kbool = d->e[i].kbool;
    }
    if (v != NULL) {
        tpa_dict__value_retain(d, d->e[i].value);
        *v = d->e[i].value;
    }
    return 1;
}

/* ------------------------------------------------------------------------------------------
 * Comparison and repr
 * ------------------------------------------------------------------------------------------ */

static int tpa_dict__value_eq(int vk, tpa_dw a, tpa_dw b)
{
    if (vk == TPA_DV_STR) {
        tpa_str *x = (tpa_str *)(uintptr_t)a, *y = (tpa_str *)(uintptr_t)b;
        return x == y || (x != NULL && y != NULL && tpa_str_eq(x, y));
    }
    if (vk == TPA_DV_INT) {
        return tpa_int_eq((tpa_int)a, (tpa_int)b);
    }
    if (vk == TPA_DV_DICT) {             /* (RichCompareBool: the same dict is equal, else dict_equal) */
        return tpa_dict_eq((const tpa_dict *)(uintptr_t)a, (const tpa_dict *)(uintptr_t)b);
    }
    return a == b;           /* (float values: the front end refuses `==`, CPython tests identity first; aot/identity) */
}

/* Tier T1c: the in-object lock of a dict a deep operation reads (a dict value of a dict, a dict of a list of dicts): taken
 * unless the generated code already holds it around the operation (`tpa__io_held`); two in address order. Absent without
 * TPA_SHARED (no program without a shared container defines it), so the code is what it was. */
#if defined(TPA_SHARED) && defined(TPA_THREADS)
static inline void tpa_dict__lock(const tpa_dict *d)
{
    if (!tpa__io_is_held(d)) {
        tpa__spin(TPA_IO((tpa_dict *)d));
    }
}

static inline void tpa_dict__unlock(const tpa_dict *d)
{
    if (!tpa__io_is_held(d)) {
        TPA__STRIPE_CLEAR(TPA_IO((tpa_dict *)d));
    }
}

static inline void tpa_dict__lock2(const tpa_dict *a, const tpa_dict *b)
{
    if ((uintptr_t)a < (uintptr_t)b) {
        tpa_dict__lock(a);
        tpa_dict__lock(b);
    }
    else {
        tpa_dict__lock(b);
        tpa_dict__lock(a);
    }
}

static inline void tpa_dict__unlock2(const tpa_dict *a, const tpa_dict *b)
{
    tpa_dict__unlock(a);
    tpa_dict__unlock(b);
}
#endif

/* a == b of two dicts of the same kinds (dict_equal): same length, then every key of a found in b with an equal
 * value. */
static int tpa_dict__eq(const tpa_dict *a, const tpa_dict *b);

static TPA_UNUSED int tpa_dict_eq(const tpa_dict *a, const tpa_dict *b)
{
#if defined(TPA_SHARED) && defined(TPA_THREADS)
    int r;
    if (a == b) {
        return 1;
    }
    tpa_dict__lock2(a, b);
    r = tpa_dict__eq(a, b);
    tpa_dict__unlock2(a, b);
    return r;
#else
    return tpa_dict__eq(a, b);
#endif
}

static int tpa_dict__eq(const tpa_dict *a, const tpa_dict *b)
{
    int64_t i;
    if (a == b) {
        return 1;
    }
    if (a->used != b->used) {
        return 0;
    }
    for (i = 0; i < a->nentries; i++) {
        if (a->e[i].live) {
            int64_t j = tpa_dict__lookup(b, a->e[i].key, a->e[i].hash);
            if (j < 0 || !tpa_dict__value_eq(a->vk, a->e[i].value, b->e[j].value)) {
                return 0;
            }
        }
    }
    return 1;
}

/* #443 S2: a list of dicts searched (`in`, list.index, list.count, list.remove) and compared (`==`, `!=`) as CPython does
 * (Objects/listobject.c with PyObject_RichCompareBool): each pair by identity first, then dict_equal. The dicts of one
 * list share their kinds (the front end checks the searched dict's, and refuses float values: aot/identity). Dict
 * equality runs no program code, so the list cannot change during the scan. */
static TPA_UNUSED int tpa_dict_list_contains(const tpa_obj_list *l, const tpa_dict *v)
{
    int64_t i;
    for (i = 0; i < l->len; i++) {
        if (tpa_dict_eq((const tpa_dict *)l->d[i], v)) {
            return 1;
        }
    }
    return 0;
}

static TPA_UNUSED int tpa_dict_list_index(const tpa_obj_list *l, const tpa_dict *v, int64_t *out)
{
    int64_t i;
    for (i = 0; i < l->len; i++) {
        if (tpa_dict_eq((const tpa_dict *)l->d[i], v)) {
            *out = i;
            return 0;
        }
    }
    return tpa_raise(TPA_ValueError, "list.index(x): x not in list");
}

static TPA_UNUSED int64_t tpa_dict_list_count(const tpa_obj_list *l, const tpa_dict *v)
{
    int64_t i, k = 0;
    for (i = 0; i < l->len; i++) {
        k += tpa_dict_eq((const tpa_dict *)l->d[i], v);
    }
    return k;
}

static TPA_UNUSED int tpa_dict_list_remove(tpa_obj_list *l, const tpa_dict *v)
{
    int64_t i;
    void *got = NULL;
    for (i = 0; i < l->len; i++) {
        if (tpa_dict_eq((const tpa_dict *)l->d[i], v)) {
            tpa_obj_list_pop(l, 1, i, &got);
            l->rel(got);
            return 0;
        }
    }
    return tpa_raise(TPA_ValueError, "list.remove(x): x not in list");
}

/* a == b (op 0) or a != b (op 1) of two lists of dicts (list_richcompare: the lengths, then every pair) */
static TPA_UNUSED int tpa_dict_list_cmp(const tpa_obj_list *a, const tpa_obj_list *b, int op)
{
    int64_t i;
    int eq = a->len == b->len;
    for (i = 0; eq && i < a->len; i++) {
        eq = tpa_dict_eq((const tpa_dict *)a->d[i], (const tpa_dict *)b->d[i]);
    }
    return op == 0 ? eq : !eq;
}

/* repr(d): "{1: 'a', 'b': 2.5}", "{}". (T1c: under the dict's lock, `tpa_dict__lock`, when another thread may hold it.) */
static int tpa_dict__repr(const tpa_dict *d, tpa_str **out);

static TPA_UNUSED int tpa_dict_repr(const tpa_dict *d, tpa_str **out)
{
#if defined(TPA_SHARED) && defined(TPA_THREADS)
    int r;
    tpa_dict__lock(d);
    r = tpa_dict__repr(d, out);
    tpa_dict__unlock(d);
    return r;
#else
    return tpa_dict__repr(d, out);
#endif
}

static int tpa_dict__repr(const tpa_dict *d, tpa_str **out)
{
    int64_t i, k = 0, n = d->used == 0 ? 2 : 4 * d->used + 1;
    tpa_str **parts = (tpa_str **)calloc((size_t)n + 1, sizeof(tpa_str *));
    int rc = 0;
    if (parts == NULL) {
        return tpa_raise(TPA_MemoryError, "");
    }
    parts[k++] = &tpa_str__latin1['{'].h;
    for (i = 0; i < d->nentries && rc == 0; i++) {
        if (!d->e[i].live) {
            continue;
        }
        if (k > 1) {
            rc = tpa_str_from_ascii(", ", 2, &parts[k++]);
        }
        if (rc == 0) {
            rc = tpa_dict__repr_word(1, TPA__DKK(d), d->e[i].kbool, d->e[i].key, &parts[k++]);
        }
        if (rc == 0) {
            rc = tpa_str_from_ascii(": ", 2, &parts[k++]);
        }
        if (rc == 0) {
            rc = tpa_dict__repr_word(0, TPA__DVK(d), 0, d->e[i].value, &parts[k++]);
        }
    }
    parts[k++] = &tpa_str__latin1['}'].h;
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
 * The view objects, where they are used at once (`len`, `in`, the repr): the dict's own table
 * ------------------------------------------------------------------------------------------ */

/* `v in d.values()` (dictvalues contains: some value equal to v, identity first; the front end refuses float
 * values, for which the identity test decides a NaN). */
static TPA_UNUSED int tpa_dict_has_value(const tpa_dict *d, tpa_dw v)
{
    int64_t i;
    for (i = 0; i < d->nentries; i++) {
        if (d->e[i].live && tpa_dict__value_eq(d->vk, d->e[i].value, v)) {
            return 1;
        }
    }
    return 0;
}

/* `(k, v) in d.items()` (dictitems_contains: the key looked up, then its value compared with v). */
static TPA_UNUSED int tpa_dict_has_item(const tpa_dict *d, tpa_dw k, tpa_dw v)
{
    int64_t ix = tpa_dict__lookup(d, k, tpa_dict__hash(d, k));
    return ix >= 0 && tpa_dict__value_eq(d->vk, d->e[ix].value, v);
}

/* repr(d.keys()) "dict_keys(['a', 'b'])", repr(d.values()) "dict_values([1, 2])", repr(d.items())
 * "dict_items([('a', 1), ('b', 2)])" (`which` 0, 1, 2: dictview_repr, the list of the view's items). */
static TPA_UNUSED int tpa_dict_view_repr(const tpa_dict *d, int which, tpa_str **out)
{
    static const char *heads[3] = {"dict_keys([", "dict_values([", "dict_items(["};
    int64_t i, k = 0, n = 6 * d->used + 2;
    tpa_str **parts = (tpa_str **)calloc((size_t)n + 1, sizeof(tpa_str *));
    int rc;
    if (parts == NULL) {
        return tpa_raise(TPA_MemoryError, "");
    }
    rc = tpa_str_from_ascii(heads[which], strlen(heads[which]), &parts[k++]);
    for (i = 0; i < d->nentries && rc == 0; i++) {
        const tpa_dict_entry *ep = &d->e[i];
        if (!ep->live) {
            continue;
        }
        if (k > 1) {
            rc = tpa_str_from_ascii(", ", 2, &parts[k++]);
        }
        if (rc == 0 && which == 2) {
            rc = tpa_str_from_ascii("(", 1, &parts[k++]);
        }
        if (rc == 0 && which != 1) {
            rc = tpa_dict__repr_word(1, TPA__DKK(d), ep->kbool, ep->key, &parts[k++]);
        }
        if (rc == 0 && which == 2) {
            rc = tpa_str_from_ascii(", ", 2, &parts[k++]);
        }
        if (rc == 0 && which != 0) {
            rc = tpa_dict__repr_word(0, TPA__DVK(d), 0, ep->value, &parts[k++]);
        }
        if (rc == 0 && which == 2) {
            rc = tpa_str_from_ascii(")", 1, &parts[k++]);
        }
    }
    if (rc == 0) {
        rc = tpa_str_from_ascii("])", 2, &parts[k++]);
    }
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
 * Sets (`set[T]`): a dict whose values are unused (value kind TPA_DV_BOOL, each 1). Only what does not depend on the
 * order of a set is in the AOT mode (membership, size, equality, subsets, the operators that make a set): a loop over
 * one, its repr and pop() follow CPython's set table, which this table is not (the front end refuses them,
 * aot/set-order). An element kept is the one first added, as CPython keeps it.
 * ------------------------------------------------------------------------------------------ */

static TPA_UNUSED int tpa_set_add(tpa_dict *s, tpa_dw k, int kbool)
{
    return tpa_dict_contains(s, k) ? 0 : tpa_dict_setitem(s, k, kbool, 1);
}

/* s.discard(x): no error when x is absent. */
static TPA_UNUSED int tpa_set_discard(tpa_dict *s, tpa_dw k, int kbool)
{
    return tpa_dict_contains(s, k) ? tpa_dict_delitem(s, k, kbool) : 0;
}

/* A new empty set of the kinds of `a`. */
static int tpa_set__new_like(const tpa_dict *a, tpa_dict **out)
{
    return tpa_dict_new(TPA__DKK(a), TPA__DVK(a), 0, out);
}

/* The keys of the dict `d` as a new set, in the dict's order (what `d.keys()` is as the operand of a set operator). */
static TPA_UNUSED int tpa_set_from_keys(const tpa_dict *d, tpa_dict **out)
{
    tpa_dict *r = NULL;
    int64_t i;
    if (tpa_dict_new(TPA__DKK(d), TPA_DV_BOOL, 0, &r)) {
        return -1;
    }
    for (i = 0; i < d->nentries; i++) {
        const tpa_dict_entry *ep = &d->e[i];
        if (ep->live && tpa_set_add(r, ep->key, ep->kbool)) {
            tpa_dict_release(r);
            return -1;
        }
    }
    *out = r;
    return 0;
}

/* The items of the dict `d` (int, str or bool keys and values) as a new set of 2-tuples, in the dict's order (what
 * `d.items()` is as the operand of a set operator or a comparison, #443 S2). `kv` is the tuple kinds, "is", "bb", ... */
static TPA_UNUSED int tpa_set_from_items(const tpa_dict *d, const char *kv, tpa_dict **out)
{
    tpa_dict *r = NULL;
    int64_t i;
    if (tpa_dict_new(TPA_DK_TUP, TPA_DV_BOOL, 0, &r)) {
        return -1;
    }
    for (i = 0; i < d->nentries; i++) {
        const tpa_dict_entry *ep = &d->e[i];
        if (ep->live) {
            tpa_dw w[2];
            tpa_dtup *t = NULL;
            w[0] = ep->key;
            w[1] = ep->value;
            if (tpa_dtup_new(kv, 2, w, &t)) {
                tpa_dict_release(r);
                return -1;
            }
            if (tpa_set_add(r, (tpa_dw)(uintptr_t)t, 0)) {
                tpa_dtup_release(t);
                tpa_dict_release(r);
                return -1;
            }
            tpa_dtup_release(t);
        }
    }
    *out = r;
    return 0;
}

/* `a | b`: a copy of a, then b's elements added (set_or: copy, then update). */
static TPA_UNUSED int tpa_set_or(const tpa_dict *a, const tpa_dict *b, tpa_dict **out)
{
    tpa_dict *r = NULL;
    if (tpa_dict_copy(a, &r) || tpa_dict_update(r, b)) {
        tpa_dict_release(r);
        return -1;
    }
    *out = r;
    return 0;
}

/* `a & b`: the elements of the smaller set (b when the sizes are equal) found in the other (set_intersection). */
static TPA_UNUSED int tpa_set_and(const tpa_dict *a, const tpa_dict *b, tpa_dict **out)
{
    const tpa_dict *small = a->used < b->used ? a : b, *big = small == a ? b : a;
    tpa_dict *r = NULL;
    int64_t i;
    if (tpa_set__new_like(a, &r)) {
        return -1;
    }
    for (i = 0; i < small->nentries; i++) {
        const tpa_dict_entry *ep = &small->e[i];
        if (ep->live && tpa_dict__lookup(big, ep->key, ep->hash) >= 0
            && tpa_set_add(r, ep->key, ep->kbool)) {
            tpa_dict_release(r);
            return -1;
        }
    }
    *out = r;
    return 0;
}

/* The elements of `a` not in `b`, added to `r`. */
static int tpa_set__add_missing(tpa_dict *r, const tpa_dict *a, const tpa_dict *b)
{
    int64_t i;
    for (i = 0; i < a->nentries; i++) {
        const tpa_dict_entry *ep = &a->e[i];
        if (ep->live && tpa_dict__lookup(b, ep->key, ep->hash) < 0 && tpa_set_add(r, ep->key, ep->kbool)) {
            return -1;
        }
    }
    return 0;
}

/* `a - b` (set_difference) and `a ^ b` (set_symmetric_difference: a - b, then b - a). */
static TPA_UNUSED int tpa_set_sub(const tpa_dict *a, const tpa_dict *b, int symmetric, tpa_dict **out)
{
    tpa_dict *r = NULL;
    if (tpa_set__new_like(a, &r) || tpa_set__add_missing(r, a, b) || (symmetric && tpa_set__add_missing(r, b, a))) {
        tpa_dict_release(r);
        return -1;
    }
    *out = r;
    return 0;
}

/* Every element of `a` is in `b`. */
static TPA_UNUSED int tpa_set_within(const tpa_dict *a, const tpa_dict *b)
{
    int64_t i;
    if (a->used > b->used) {
        return 0;
    }
    for (i = 0; i < a->nentries; i++) {
        if (a->e[i].live && tpa_dict__lookup(b, a->e[i].key, a->e[i].hash) < 0) {
            return 0;
        }
    }
    return 1;
}

/* a.isdisjoint(b): no element of the smaller set is in the other. */
static TPA_UNUSED int tpa_set_disjoint(const tpa_dict *a, const tpa_dict *b)
{
    const tpa_dict *small = a->used < b->used ? a : b, *big = small == a ? b : a;
    int64_t i;
    for (i = 0; i < small->nentries; i++) {
        if (small->e[i].live && tpa_dict__lookup(big, small->e[i].key, small->e[i].hash) >= 0) {
            return 0;
        }
    }
    return 1;
}

/* set(xs) of a list[str] / of a raw list[int] (its `d` and `len`) / of a big-capable list[int]: each item added in
 * the list's order (set_update_internal over the list's iterator; nothing runs between two items). */
static TPA_UNUSED int tpa_set__from_strs(const tpa_str_list *l, tpa_dict **out)
{
    tpa_dict *r = NULL;
    int64_t i;
    if (tpa_dict_new(TPA_DK_STR, TPA_DV_BOOL, 0, &r)) {
        return -1;
    }
    for (i = 0; i < l->len; i++) {
        if (tpa_set_add(r, (tpa_dw)(uintptr_t)l->d[i], 0)) {
            tpa_dict_release(r);
            return -1;
        }
    }
    *out = r;
    return 0;
}
#if defined(TPA_THREADS)                /* a list of str another thread may write: its pin (tp_aot_str.h, Threads) */
static TPA_UNUSED int tpa_set_from_strs(const tpa_str_list *l, tpa_dict **out)
{
    tpa_str_list *p = NULL;
    int rc;
    if (tpa_str_list__pin(l, &p)) {
        return -1;
    }
    rc = tpa_set__from_strs(p, out);
    tpa_str_list_release(p);
    return rc;
}
#else
#define tpa_set_from_strs tpa_set__from_strs
#endif

static TPA_UNUSED int tpa_set_from_i64s(const int64_t *d, int64_t n, tpa_dict **out)
{
    tpa_dict *r = NULL;
    int64_t i;
    if (tpa_dict_new(TPA_DK_INT, TPA_DV_BOOL, 0, &r)) {
        return -1;
    }
    for (i = 0; i < n; i++) {
        tpa_int x = 0;
        int rc = tpa_int_from_i64(d[i], &x) || tpa_set_add(r, (tpa_dw)x, 0);
        tpa_int_release(x);
        if (rc) {
            tpa_dict_release(r);
            return -1;
        }
    }
    *out = r;
    return 0;
}

static TPA_UNUSED int tpa_set_from_ints(const tpa_int_list *l, tpa_dict **out)
{
    tpa_dict *r = NULL;
    int64_t i;
    if (tpa_dict_new(TPA_DK_INT, TPA_DV_BOOL, 0, &r)) {
        return -1;
    }
    for (i = 0; i < l->len; i++) {
        tpa_int x = tpa_int_small(0);
        int rc;
        tpa_int_list_load(l, i, &x);
        rc = tpa_set_add(r, (tpa_dw)x, 0);
        tpa_int_release(x);
        if (rc) {
            tpa_dict_release(r);
            return -1;
        }
    }
    *out = r;
    return 0;
}

/* ------------------------------------------------------------------------------------------
 * A list of dicts (`list[dict[K, V]]`, ir DICT_LIST): a tpa_obj_list (tp_aot.h) whose items are dicts, each an owned
 * reference, never NULL. A dict holds no list, so a list of dicts is acyclic: reference counts free it.
 * ------------------------------------------------------------------------------------------ */

static TPA_UNUSED void tpa_dict__vret(void *d)
{
    tpa_dict_retain((tpa_dict *)d);
}

static TPA_UNUSED void tpa_dict__vrel(void *d)
{
    tpa_dict_release((tpa_dict *)d);
}

/* repr(l) of a list of dicts: "[{'a': 1}, {}]", "[]" (list_repr). */
static TPA_UNUSED int tpa_dict_list_repr(const tpa_obj_list *l, tpa_str **out)
{
    int64_t i, k = 0, n = l->len == 0 ? 2 : 2 * l->len + 1;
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
            rc = tpa_dict_repr((const tpa_dict *)l->d[i], &parts[k++]);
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

#if defined(TPA_LIBRARY)
/* ------------------------------------------------------------------------------------------
 * A dict across the library boundary (ABI version 3, #443; agent proposal, not owner-confirmed): the operations behind
 * <p>_dict_i64_<v>_new / _set / _get / _contains / _next of the generated library, for `dict[int, V]` with V int (TPA_DV_INT),
 * float (TPA_DV_F64) or bool (TPA_DV_BOOL). Keys are int64 at the boundary and TAGGED ints inside (TPA_DK_INT). Each takes
 * the dict's value kind `vk`; an int64 / double / uint8_t value goes in and out through `void *`, as the kind says.
 * Status codes as everywhere: 0 (or 1 for a present key / a next item), -1 with the exception in `tpa_exc`. On -1 nothing
 * is written to an out pointer. These functions do not clear the error record; _new does, as the list _new does.
 * Sharing: the library never writes a dict that crossed its boundary (aot/library-dict-write), so these reads may run on
 * several threads at once; _set on a dict another thread uses is the caller's race (the generated header says so).
 * ------------------------------------------------------------------------------------------ */

/* A NULL dict handle: the ABI-level TypeError that names the argument (as tpa_lib_null_handle for a list). */
static TPA_UNUSED int tpa_lib_null_dict(const char *arg)
{
    char m[256];
    snprintf(m, sizeof m, "argument '%s' is a null dict handle", arg);
    return tpa_raise(TPA_TypeError, m);
}

/* ABI version 6 (leader decision 2026-11-30, not owner-confirmed): a str key (TPA_DK_STR) or a str value (TPA_DV_STR,
 * never None at the boundary) crosses as the str of tp_aot_str.h does: in as `tpa_lib_sin` (UTF-8 bytes and a length,
 * decoded strictly), out as `tpa_lib_sout` (a block the caller frees with <p>_free, encoded strictly; on -1 the block
 * is NULL and the length 0). Every other key and value goes through `void *` as the C type of its kind. */
typedef struct { const char *p; int64_t n; } tpa_lib_sin;
typedef struct { char **p; int64_t *n; } tpa_lib_sout;

/* An empty dict of `kk` keys and `vk` values; NULL with a MemoryError record. */
static TPA_UNUSED tpa_dict *tpa_lib_dict_new_kv(int kk, int vk)
{
    tpa_dict *d = NULL;
    if (tpa_dict_new(kk, vk, 0, &d) != 0) {
        return NULL;
    }
    tpa_lib_clear_error();
    return d;
}

static TPA_UNUSED tpa_dict *tpa_lib_dict_new(int vk)
{
    return tpa_lib_dict_new_kv(TPA_DK_INT, vk);
}

static void tpa_lib_dict__sout_clear(const void *out)
{
    const tpa_lib_sout *o = (const tpa_lib_sout *)out;
    *o->p = NULL;
    *o->n = 0;
}

/* The word of a boundary key (a new reference the caller releases with tpa_lib_dict__key_drop). */
static int tpa_lib_dict__key_word(int kk, const void *in, tpa_dw *out)
{
    tpa_int k;
    tpa_str *s;
    if (kk == TPA_DK_STR) {
        const tpa_lib_sin *x = (const tpa_lib_sin *)in;
        if (tpa_lib_str_in(x->p, x->n, "key", &s) != 0) {
            return -1;
        }
        *out = (tpa_dw)(uintptr_t)s;
        return 0;
    }
    if (tpa_int_from_i64(*(const int64_t *)in, &k) != 0) {
        return -1;
    }
    *out = (tpa_dw)k;
    return 0;
}

static void tpa_lib_dict__key_drop(int kk, tpa_dw k)
{
    if (kk == TPA_DK_STR) {
        tpa_str_release((tpa_str *)(uintptr_t)k);
    }
    else {
        tpa_int_release((tpa_int)k);
    }
}

/* The word of a boundary value (a new reference for TPA_DV_INT and TPA_DV_STR: the caller releases it). */
static int tpa_lib_dict__word(int vk, const void *in, tpa_dw *out)
{
    tpa_int v;
    tpa_str *s;
    switch (vk) {
    case TPA_DV_INT:
        if (tpa_int_from_i64(*(const int64_t *)in, &v) != 0) {
            return -1;
        }
        *out = (tpa_dw)v;
        return 0;
    case TPA_DV_STR: {
        const tpa_lib_sin *x = (const tpa_lib_sin *)in;
        if (tpa_lib_str_in(x->p, x->n, "value", &s) != 0) {
            return -1;
        }
        *out = (tpa_dw)(uintptr_t)s;
        return 0;
    }
    case TPA_DV_F64:
        *out = tpa_dict_f64(*(const double *)in);
        return 0;
    default:
        *out = (tpa_dw)(*(const uint8_t *)in != 0);
        return 0;
    }
}

static void tpa_lib_dict__word_drop(int vk, tpa_dw v)
{
    if (vk == TPA_DV_INT) {
        tpa_int_release((tpa_int)v);
    }
    else if (vk == TPA_DV_STR) {
        tpa_str_release((tpa_str *)(uintptr_t)v);
    }
}

/* A borrowed word as the boundary value; an int outside 64 bits is the ABI-level OverflowError `what` (nothing
 * written). A str value is copied out (the only step here that allocates, so it is the last one a caller takes). */
static int tpa_lib_dict__value(int vk, tpa_dw w, void *out, const char *what)
{
    int64_t x;
    switch (vk) {
    case TPA_DV_INT:
        if (tpa_int_to_i64((tpa_int)w, &x) != 0) {
            return tpa_raise(TPA_OverflowError, what);
        }
        *(int64_t *)out = x;
        return 0;
    case TPA_DV_STR: {
        const tpa_lib_sout *o = (const tpa_lib_sout *)out;
        if (tpa_lib_str_out((tpa_str *)(uintptr_t)w, o->p, o->n) != 0) {
            tpa_lib_dict__sout_clear(out);
            return -1;
        }
        return 0;
    }
    case TPA_DV_F64:
        *(double *)out = tpa_dict_to_f64(w);
        return 0;
    default:
        *(uint8_t *)out = (uint8_t)(w != 0);
        return 0;
    }
}

#define TPA_LIB_DICT_VALUE_FIT "the value of the dict does not fit in 64 bits"
#define TPA_LIB_DICT_KEY_FIT "the key of the dict does not fit in 64 bits"

/* d[key] = value: a new key goes last, an existing key keeps its place and gets the value (insertdict). */
static TPA_UNUSED int tpa_lib_dict_set_kv(tpa_dict *d, const void *key, const void *value)
{
    tpa_dw k, v;
    int rc;
    if (d == NULL) {
        return tpa_lib_null_dict("d");
    }
    if (tpa_lib_dict__key_word(d->kk, key, &k) != 0) {
        return -1;
    }
    if (tpa_lib_dict__word(d->vk, value, &v) != 0) {
        tpa_lib_dict__key_drop(d->kk, k);
        return -1;
    }
    rc = tpa_dict_setitem(d, k, 0, v);                  /* borrows both */
    tpa_lib_dict__word_drop(d->vk, v);
    tpa_lib_dict__key_drop(d->kk, k);
    return rc;
}

static TPA_UNUSED int tpa_lib_dict_set(tpa_dict *d, int64_t key, const void *value)
{
    return tpa_lib_dict_set_kv(d, &key, value);
}

/* d[key] into *out: KeyError(key) when absent (CPython's message: the key's repr). */
static TPA_UNUSED int tpa_lib_dict_get_kv(const tpa_dict *d, const void *key, void *out)
{
    tpa_dw k, w;
    int rc;
    if (d == NULL) {
        rc = tpa_lib_null_dict("d");
    }
    else if (tpa_lib_dict__key_word(d->kk, key, &k) != 0) {
        rc = -1;
    }
    else {
        rc = tpa_dict_getitem(d, k, 0, &w);             /* a new reference in w */
        tpa_lib_dict__key_drop(d->kk, k);
        if (rc == 0) {
            rc = tpa_lib_dict__value(d->vk, w, out, TPA_LIB_DICT_VALUE_FIT);
            tpa_dict__value_release(d, w);
            return rc;
        }
    }
    if (d != NULL && d->vk == TPA_DV_STR) {
        tpa_lib_dict__sout_clear(out);
    }
    return rc;
}

static TPA_UNUSED int tpa_lib_dict_get(const tpa_dict *d, int64_t key, void *out)
{
    return tpa_lib_dict_get_kv(d, &key, out);
}

/* key in d: 1 or 0. */
static TPA_UNUSED int tpa_lib_dict_contains_kv(const tpa_dict *d, const void *key)
{
    tpa_dw k;
    int r;
    if (d == NULL) {
        return tpa_lib_null_dict("d");
    }
    if (tpa_lib_dict__key_word(d->kk, key, &k) != 0) {
        return -1;
    }
    r = tpa_dict_contains(d, k);
    tpa_lib_dict__key_drop(d->kk, k);
    return r;
}

static TPA_UNUSED int tpa_lib_dict_contains(const tpa_dict *d, int64_t key)
{
    return tpa_lib_dict_contains_kv(d, &key);
}

/* The items in insertion order: from entry *pos on, the next live entry; 1 with it and *pos past it, 0 at the end. A key
 * or value that cannot be handed out (outside 64 bits, a surrogate) is -1 with its error, *pos past that entry, so the
 * next call goes on; nothing is then written, and a str out is NULL with length 0. */
static TPA_UNUSED int tpa_lib_dict_next_kv(const tpa_dict *d, int64_t *pos, void *key, void *value)
{
    int64_t i, k = 0;
    union { int64_t i; double f; uint8_t b; } v;
    if (d == NULL) {
        return tpa_lib_null_dict("d");
    }
    for (i = *pos < 0 ? 0 : *pos; i < d->nentries; i++) {
        if (d->e[i].live) {
            *pos = i + 1;
            if (d->kk == TPA_DK_STR) {
                tpa_lib_dict__sout_clear(key);
            }
            if (d->vk == TPA_DV_STR) {
                tpa_lib_dict__sout_clear(value);
            }
            if (d->kk != TPA_DK_STR && tpa_int_to_i64((tpa_int)d->e[i].key, &k) != 0) {
                return tpa_raise(TPA_OverflowError, TPA_LIB_DICT_KEY_FIT);
            }
            if (d->vk != TPA_DV_STR && tpa_lib_dict__value(d->vk, d->e[i].value, &v, TPA_LIB_DICT_VALUE_FIT) != 0) {
                return -1;
            }
            /* at most one of the key and the value is a str (the kinds of version 6): its copy is the one step
             * that can still fail, taken before anything else is written */
            if (d->vk == TPA_DV_STR && tpa_lib_dict__value(d->vk, d->e[i].value, value, TPA_LIB_DICT_VALUE_FIT) != 0) {
                return -1;
            }
            if (d->kk == TPA_DK_STR) {
                const tpa_lib_sout *o = (const tpa_lib_sout *)key;
                if (tpa_lib_str_out((tpa_str *)(uintptr_t)d->e[i].key, o->p, o->n) != 0) {
                    tpa_lib_dict__sout_clear(key);
                    return -1;
                }
            }
            else {
                *(int64_t *)key = k;
            }
            switch (d->vk) {
            case TPA_DV_STR: break;
            case TPA_DV_INT: *(int64_t *)value = v.i; break;
            case TPA_DV_F64: *(double *)value = v.f; break;
            default: *(uint8_t *)value = v.b; break;
            }
            return 1;
        }
    }
    *pos = d->nentries;
    return 0;
}

static TPA_UNUSED int tpa_lib_dict_next(const tpa_dict *d, int64_t *pos, int64_t *key, void *value)
{
    return tpa_lib_dict_next_kv(d, pos, key, value);
}
#endif /* TPA_LIBRARY */

#endif /* TP_AOT_DICT_H */
