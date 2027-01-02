/* `extern.data("name")` of typedpython.extern (#443, SPEC N-17): the bytes of a file of the program, for a native library to read. They
 * lie in the executable (`--inside`, the table that `aotlink.py` writes) or in the file beside it, which is mapped once and stays.
 * Included after tp_aot.h, only by a program that calls it; one thread at a time calls these functions. */
#ifndef TP_AOT_DATA_H
#define TP_AOT_DATA_H

#include "tp_aot_beside.h"
#if !defined(_WIN32)
#include <fcntl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>
#endif

struct tpa_data { const char *name; int64_t length; const void *at; int64_t size; struct tpa_data *next; };

#if defined(TPA_INSIDE)
static const struct tpa_data *tpa_data_inside(void);        /* ends with a name that is NULL */
#endif

/* The bytes of the file `path`, or NULL: no such file, or the system cannot map it. An empty one is a place of no size. */
static const void *tpa_data_map(const char *path, int64_t *size)
{
    static const char empty[1];
    void *at = NULL;
#if defined(_WIN32)
    int room = MultiByteToWideChar(CP_UTF8, 0, path, -1, NULL, 0);
    wchar_t *w = room > 0 ? (wchar_t *)malloc((size_t)room * sizeof(wchar_t)) : NULL;
    HANDLE file, map;
    LARGE_INTEGER n;
    if (w == NULL) { return NULL; }
    MultiByteToWideChar(CP_UTF8, 0, path, -1, w, room);
    file = CreateFileW(w, GENERIC_READ, FILE_SHARE_READ, NULL, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    free(w);
    if (file == INVALID_HANDLE_VALUE) { return NULL; }
    if (GetFileSizeEx(file, &n)) {
        *size = (int64_t)n.QuadPart;
        if (*size == 0) { at = (void *)(intptr_t)empty; }
        else if ((map = CreateFileMappingW(file, NULL, PAGE_READONLY, 0, 0, NULL)) != NULL) {
            at = MapViewOfFile(map, FILE_MAP_READ, 0, 0, 0);
            CloseHandle(map);                               /* (the view keeps the file) */
        }
    }
    CloseHandle(file);
#else
    struct stat s;
    int file = open(path, O_RDONLY | O_CLOEXEC);
    if (file < 0) { return NULL; }
    if (fstat(file, &s) == 0 && S_ISREG(s.st_mode)) {
        *size = (int64_t)s.st_size;
        at = *size == 0 ? (void *)(intptr_t)empty : mmap(NULL, (size_t)s.st_size, PROT_READ, MAP_PRIVATE, file, 0);
        if (at == MAP_FAILED) { at = NULL; }
    }
    close(file);
#endif
    return at;
}

/* The entry of `name`; a file beside the program is mapped at its first use. NULL when there is none. */
static const struct tpa_data *tpa_data_find(const char *name, int64_t length)
{
    static struct tpa_data *mapped;
    struct tpa_data *d;
    char *path = NULL, *ended;
    int64_t n = -1;
#if defined(TPA_INSIDE)
    const struct tpa_data *in;
    for (in = tpa_data_inside(); in->name != NULL; in++) {
        if (in->length == length && memcmp(in->name, name, (size_t)length) == 0) { return in; }
    }
#endif
    for (d = mapped; d != NULL; d = d->next) {
        if (d->length == length && memcmp(d->name, name, (size_t)length) == 0) { return d; }
    }
    tpa_beside(name, length, &path, &n);
    if (path == NULL) { return NULL; }
    ended = (char *)realloc(path, (size_t)n + 1);
    d = (struct tpa_data *)calloc(1, sizeof *d);
    if (ended == NULL || d == NULL) { free(ended == NULL ? path : ended); free(d); return NULL; }
    ended[n] = '\0';
    d->at = tpa_data_map(ended, &d->size);
    if (d->at == NULL) { free(ended); free(d); return NULL; }
    d->name = ended + (n - length);                         /* (the path stays with the entry) */
    d->length = length;
    d->next = mapped;
    mapped = d;
    return d;
}

static int64_t tpa_data_at(const char *name, int64_t length)
{
    const struct tpa_data *d = tpa_data_find(name, length);
    return d == NULL ? 0 : (int64_t)(intptr_t)d->at;
}

static int64_t tpa_data_size(const char *name, int64_t length)
{
    const struct tpa_data *d = tpa_data_find(name, length);
    return d == NULL ? 0 : d->size;
}

#endif
