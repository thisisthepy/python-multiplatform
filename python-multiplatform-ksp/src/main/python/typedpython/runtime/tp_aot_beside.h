/* `extern.beside("name")` of typedpython.extern (#443, SPEC N-17): the path of a file in the folder of the running executable.
 * Included after tp_aot.h, only by a program that calls it. */
#ifndef TP_AOT_BESIDE_H
#define TP_AOT_BESIDE_H

#include <stdlib.h>
#include <string.h>
#if defined(__APPLE__)
#include <limits.h>
#include <mach-o/dyld.h>
#elif !defined(_WIN32)
#include <unistd.h>
#endif

/* The executable's own path, without links, as malloc'd bytes (UTF-8 on Windows); NULL when the system does not tell. */
static char *tpa_beside_self(void)
{
#if defined(_WIN32)
    DWORD room = 512, n;
    wchar_t *w = NULL, *more;
    char *out = NULL;
    int bytes;
    for (;; room *= 2) {                        /* (a path that does not fit is cut, and says so) */
        more = (wchar_t *)realloc(w, (size_t)room * sizeof(wchar_t));
        if (more == NULL || room > 65536) { free(more == NULL ? w : more); return NULL; }
        w = more;
        n = GetModuleFileNameW(NULL, w, room);
        if (n == 0) { free(w); return NULL; }
        if (n < room) { break; }
    }
    bytes = WideCharToMultiByte(CP_UTF8, 0, w, -1, NULL, 0, NULL, NULL);
    if (bytes > 0 && (out = (char *)malloc((size_t)bytes)) != NULL) { WideCharToMultiByte(CP_UTF8, 0, w, -1, out, bytes, NULL, NULL); }
    free(w);
    return out;
#elif defined(__APPLE__)
    uint32_t room = 0;
    char *given, *out = NULL;
    (void)_NSGetExecutablePath(NULL, &room);
    given = (char *)malloc((size_t)room + 1);
    if (given != NULL && _NSGetExecutablePath(given, &room) == 0) { out = realpath(given, NULL); }
    free(given);
    return out;
#else
    size_t room = 512;
    char *out = NULL, *more;
    for (;; room *= 2) {
        ssize_t n;
        more = (char *)realloc(out, room);
        if (more == NULL) { free(out); return NULL; }
        out = more;
        n = readlink("/proc/self/exe", out, room);
        if (n < 0) { free(out); return NULL; }
        if ((size_t)n < room) { out[n] = '\0'; return out; }
    }
#endif
}

/* As a function of a library whose result is a str: memory for tpa_beside_free, and a length below 0 when there is none. */
static void tpa_beside(const char *name, int64_t length, char **out, int64_t *n)
{
    char *self = tpa_beside_self(), *path;
    size_t folder = 0, i;
    *out = NULL;
    *n = -1;
    if (self == NULL) { return; }
    for (i = 0; self[i] != '\0'; i++) {
        if (self[i] == '/'
#if defined(_WIN32)
            || self[i] == '\\'
#endif
        ) { folder = i + 1; }
    }
    path = (char *)realloc(self, folder + (size_t)length + 1);
    if (path == NULL) { free(self); return; }
    memcpy(path + folder, name, (size_t)length);
    *out = path;
    *n = (int64_t)folder + length;
}

static void tpa_beside_free(void *p) { free(p); }

#endif
