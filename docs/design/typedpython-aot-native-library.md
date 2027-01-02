# TypedPython AOT: calling a native library (#443, for torchnative #710)

Status: design note, agent proposal, not confirmed by the owner. Steps 1 to 6 are written as draft
pull requests (#761, #763, #766, #767, #768, #770, #771); section 10 says where they differ from this note. It is the "AOT lacks to call a native
library" part of torchnative `docs/design/native-program.md` sections 3, 4, 9 and 10 (branch `docs/710-native-program`),
answered for TypedPython. Rules it must stay inside: INTENT 1.4 (the source is valid Python and runs unchanged on CPython;
compiling is the deployment step), SPEC N-17 (AOT accepts a narrower program, and what it computes equals CPython's;
`docs/SPEC.md:2034`). Order of work: this note, then SPEC text, then tests, then code (AGENTS.md section 5).

## 0. What exists today

- `aot-build` and `aot-lib` are in `python-multiplatform-ksp/src/main/python/typedpython/__main__.py:61-107`. One C file, the
  host compiler, `-lm` and nothing else: `aot/cc.py:90-98` (executable), `aot/cc.py:108-129` (shared library, `-dynamiclib` on
  macOS at `:127`, MSVC at `:115-123`). No input for objects, libraries, search paths or frameworks.
- The only "target" is a name passed to `aot.generate` and `aot.build`; it only makes `wasm` refuse threads
  (`aot/__init__.py:202-209`, `:273-280`). There is no cross compile in the tool. Android was cross compiled by a benchmark
  script (`docs/design/typedpython-aot.md:3362`). There is no iOS step. So "targets aot-build has" means: the host (macOS,
  Linux, Windows with MSVC).
- Imports: only `math`, `sys`, `time` and `collections.abc` views (`aot/program.py:1596-1605`, message
  `aot/import`). A call to anything else is `aot/call` (`aot/emit.py:3284`). One precedent for a name that is real Python and
  understood by the front end: `from typedpython import realtime` (`typedpython/__init__.py:7`, `aot/program.py:1499-1513`).
- The reverse direction exists: the C-ABI library of section 8 of the design (`typedpython-aot.md:3828-3908`). Its rules are reused
  below. The library never sees a foreign function; a program never calls one. This note adds that.

## 1. What the user writes

Constraint: valid Python, runs in CPython, accepted by pyrefly, CPython behaviour unchanged. A program that says
`import ctypes` is a valid Python program, so AOT must not quietly treat it differently.

Three forms, each a whole program. Each calls `int64_t add(int64_t, int64_t)` of `libmathlib`.

Form A, ctypes in the source (`_l = ctypes.CDLL("libmathlib.dylib")`, then `argtypes`, `restype`, `print(_l.add(2, 3))`):
AOT would have to read `CDLL`, attribute stores and a library name that is a run-time string. It cannot prove the types and
needs a shared library, not a static one. Rejected. In AOT it stays the refusal it is today (`aot/import`, section 7).

Form B, a decorator on a stub function (recommended):
```python
from typedpython import extern
lib = extern.library("mathlib")

@lib.function("add")
def add(a: int, b: int) -> int: ...

if __name__ == "__main__":
    print(add(2, 3))
```
CPython: `typedpython.extern` (new, a few dozen lines of pure Python) loads the shared library with `ctypes` on the first
call, sets `argtypes` and `restype` from the annotations, and returns the stub's own signature to the type checker
(`Callable[P, R] -> Callable[P, R]`, so pyrefly sees `add(int, int) -> int`; one trial file with this shape gave
`0 errors` under pyrefly in the `basic` preset; not run under the project's own configuration). AOT: the front end blanks
the import, reads the decorator, and emits a direct C call of symbol `add`, as it does for `@realtime`. The stub body must be
`...`. Reason: one place states the signature, the checker sees it, CPython and AOT read the same text.

Form C, a declaration file beside the source (`add = extern.load("mathlib.decl", "add")`, the file holding
`int64 add(int64, int64)`; cffi ABI mode and Cython `cdef extern` work like this): two sources of truth, a new language to
parse, and pyrefly sees `add` untyped. Rejected. See [cffi](https://cffi.readthedocs.io/en/stable/overview.html) and
[Cython](https://cython.readthedocs.io/en/latest/src/userguide/external_C_code.html).

What CPython does when the library is missing: the first call raises `ImportError("extern library 'mathlib' not found;
searched: ...")`. Not at import, so a test that only imports the module, and pyrefly, still work. CPython needs a shared library
(`libmathlib.dylib`, `.so`, `mathlib.dll`); AOT needs a static library or object. The Rust crate builds both
(`crate-type = ["staticlib", "cdylib"]`). CPython looks in the directory of the source file, then in each directory of
`TYPEDPYTHON_EXTERN_PATH`.

The set of types: `int` (int64), `float`, `bool`, `str`, `bytes`, `list[int]`, `list[float]`, and a handle. Example with a handle
and a pull function, the shape torchnative needs:
```python
@lib.handle(release="tn_model_free")
class Model: ...

@lib.function("tn_model_open", fallible=True, raises=(OSError, ValueError))
def open_model(path: str) -> Model: ...
@lib.function("tn_model_prefill", fallible=True, raises=(ValueError,))
def prefill(m: Model, ids: list[int]) -> int: ...       # returns how many tokens it took
@lib.function("tn_model_next", fallible=True, raises=(ValueError,))
def next_token(m: Model) -> int: ...                    # -1 when the model is done
```
A handle is a class with no fields. In CPython `release` is called when the last reference goes (refcount, so deterministic)
and by `with` (it gets `__enter__`, `__exit__`); in AOT it is a compiled class with an acyclic `__del__`, which AOT already
runs at count zero in proved order (`docs/SPEC.md:2044`, design 6.3.4). A handle is never copied or made from an int.

## 2. The C boundary

The program calls the library, so the library is the callee. Rules reuse section 8.2 (`typedpython-aot.md:3857-3892`), mirrored.

| Python | C argument | C result |
|---|---|---|
| `int`, `float`, `bool` | `int64_t`, `double`, `uint8_t` | same, in `out` |
| `str`, `bytes` | `const char *s, int64_t n`: UTF-8 (`bytes`: raw), no NUL needed (`:3869`) | `char **out, int64_t *n`: a copy the program frees with the library's `free` |
| `list[int]`, `list[float]` | `const int64_t *p, int64_t n` / `const double *p, int64_t n`, read only | `T **out, int64_t *n`, a copy, freed as above |
| handle | `void *` | `void **out`, released by `release` |

- A `list` argument is a borrowed, read-only view for the length of the call; the library must not keep the pointer. In a
  program that uses `threading` the list is copied for the call, under the list's own lock: another thread could append to it
  and move the elements while the library reads them. CPython copies always (a ctypes array), so both see the same numbers. A raw
  `int` list has a 16-byte header before its elements (`typedpython-aot.md:3885`), so the element address is passed, not the
  list. A big-capable `int` list (`#465`) is copied to a temporary array first; an element outside 64 bits raises
  `OverflowError` ("element i of the list argument of `f` does not fit in 64 bits", same wording rule as `:3862`). The library
  cannot write to a list it got; that is the declaration's promise, and the only way to get numbers back is a result.
  Reason: the verifier and the list classification (#465) stay as they are.
- `int` arguments that are big integers inside the program: `OverflowError`, as for a result (`:3862`).
- Strings are decoded as today: invalid UTF-8 from the library is `UnicodeDecodeError` (`:3869`); a lone surrogate going out is
  `UnicodeEncodeError`.
- Error. Default (`fallible=False`): the C function returns the value and cannot fail. `fallible=True`: it returns `int32_t`
  (0 ok, -1 failed), the result goes through `out`, and the library also exports `<lib>_last_error(const char **class_name,
  const char **message)` for the calling thread, the same function `aot-lib` exports (`aot/library.py:1399-1401`). The class
  name must be one of `raises=(...)`; any other name becomes `RuntimeError("<class>: <message>")`. With the same message in
  CPython (ctypes) and AOT the behaviours equal. A missing `_last_error` is refused at build time (section 7).
- Unwinding. Rust builds the library with `panic = "abort"`; a Rust `extern "C"` function never lets a panic out
  ([Rustonomicon, FFI](https://doc.rust-lang.org/nomicon/ffi.html)). A C++ exception or `longjmp` across the boundary is a
  library bug. An abort ends the process with SIGABRT in CPython and in AOT alike.
- Signal, Ctrl-C. AOT has no handler: the process dies by SIGINT at once (`typedpython-aot.md:3794-3797`, owner decision D4),
  also while the library runs. CPython runs the handler only after the C call returns, then raises `KeyboardInterrupt`. This is
  a difference that already exists between the two and is not widened; it is why a long job is many short calls (section 3).
  The library must install no signal handler and must not block signals.

## 3. Streaming: pull, not callback

Recommended: pull (`next_token(m) -> int` above, one call per token). Reason:
- A callback needs a function pointer into the program. AOT has no closures (`docs/SPEC.md:2054`), CPython needs a ctypes
  callback that takes the GIL back, and an exception raised inside the callback cannot cross a `panic = "abort"` Rust frame: it
  would have to be stored and raised after return, which is the pull loop done the hard way.
- With pull, the error of each call is the ordinary error of section 2, the program stops with a normal `break` or
  exception, and a Ctrl-C ends CPython between two tokens.
- Cost: one foreign call per token (not measured here).
Callbacks stay refused (section 7).

## 4. Threads

Default: two Python threads may call the same library function at once only if the declaration says so. Without
`thread_safe=True` the declaration is serialised by one lock per `extern.library(...)`, in CPython (`threading.Lock`
around the ctypes call, which releases the GIL) and in AOT (a lock that exists only when the program uses
`threading`, design 4.4). The lock may be taken again by the thread that has it: the last reference to a handle can go while
an argument of another call is made, and its `release` is a call too. With `thread_safe=True` no lock is taken: the library author says any thread may call it. The
library author also states which handles may be shared; the compiler assumes that one handle is used by one thread at a
time (the escape analysis, `aot/escape.py:202-279`, does not mark handles shared unless they reach a `Thread`). Reason: the same
text means the same thing in both modes, and the safe default costs nothing in a single-threaded program such as torchnative's
first slice. The error record behind `_last_error` is thread-local (as `:3894`).

## 5. Linking, targets, files beside the program

Link inputs (a program with none is built exactly as today). On the command line of `aot-build` and `aot-lib`:
`--link-object FILE`, `--link-lib FILE_OR_NAME` (a path to `libx.a` or `x.lib`, or a name for `-lx`), `-L DIR`,
`--framework NAME` (macOS, iOS), `--link-arg ARG` (one flag, checked against a short list: `-l*`, `-L*`, `-framework`,
`-Wl,-rpath,*`; anything else is refused). Beside the source, a file `<entry>.link.toml` (read with `tomllib`), with the same
keys, in tables `[common]` and `[macos-arm64]`, `[macos-x86_64]`, `[linux-x86_64]`, `[linux-aarch64]`, `[windows-x86_64]`. The
command line adds to the file; a path in the file is relative to the file. Reason: a program that is built by CI and by
hand has its libraries in one versioned place, and a command line alone is lost.
What a Rust static library needs beyond itself is printed by `rustc --print native-static-libs`
([rustc](https://doc.rust-lang.org/rustc/command-line-arguments.html)); the user copies it to `[common]` or the target table.
AOT's C compiler command gets these in `aot/cc.py:command` and `library_command` (in front of the existing `-lm`); on MSVC they
are passed after `/link`. The shared-library output (`aot-lib`) may link the same inputs.

Refused: a shared library as a link input of `aot-build` (the executable would need it at run time, under CPython's
search rules); a target table the file lacks for the host; a link input file that does not exist.

Targets, stated plainly: `aot-build` builds for the host only. macOS arm64 (first, the owner's Mac), Linux and Windows
(MSVC) are the same command on that host. Android needs an NDK compiler; iOS needs `xcrun`; both are out of this note
(torchnative step 7), and the link file keys are named so that they can be added.

Files beside the program (0.35 GB weights). AOT has no `os`, no `__file__`, no file I/O (`typedpython-aot.md:4002-4008` and
the provided modules at `:2616-2630`). `sys.argv[0]` is what the shell passed (`aot/emit.py:6604-6626`, `tpa_argv`), may be
relative or found through `PATH`, and is the script in CPython, so it is not used. Recommended: `extern.beside("model.gguf")`,
a call with a literal string, returning `str`. CPython: the directory of the file of the calling module. AOT: the directory
of the running executable, read from the OS (macOS `_NSGetExecutablePath` then `realpath`; Linux `readlink("/proc/self/exe")`;
Windows `GetModuleFileNameW`), which the runtime does not do yet. The two can differ (source dir and build dir), so `aot-build`
gets `--beside FILE` (repeatable), which copies or links the file next to the executable and is refused when the file is missing. The
library opens and maps the file, not the program. Phones (later): iOS resources are in the app bundle and Android assets are
not files, so `beside` there returns the directory the host gives at start, a separate decision.

## 6. What the compiler assumes about an extern function

Each point is stated in the declaration and is the library's promise; TypedPython cannot check C.
- Result. An `int` result is any int64. The interval pass (design section 5) gives `[-2^63, 2^63-1]`, so no bound or overflow
  proof leans on the library; a later index with it is checked or unproved as for a value read from `sys.argv`.
- A result `str`, `bytes` or `list` is a fresh copy that aliases nothing. A handle is a fresh object with no fields. It cannot
  close a cycle, so the acyclic proof (`aot/acyclic.py`) treats the class as acyclic without a walk.
- Arguments. Not written, not kept, not freed: borrowed. `aot/escape.py:275-277` already treats an unknown call as evaluating its
  arguments and returning no site; an extern call is the same, and its list arguments are marked "read" only. A library that
  writes a list argument breaks that promise and may corrupt the program, as unsafe Rust does.
- Raises. Only the classes of `raises=(...)`, plus `RuntimeError` and the `OverflowError` and `UnicodeError` of section 2. A
  non-`fallible` function raises nothing (and may not be declared with `raises`). The exception model of design 6.4 (a status and a
  thread-local record) carries these classes out of the call.
- Effects. The call is not pure: it is not removed, reordered or merged, and it may not call back into the program.
- It may run for a long time and it may block. `@realtime` (design 6.3.3) refuses it (`aot/realtime`, as it refuses a call of
  CPython).

## 7. What is refused (wording is an agent proposal)

- `aot/extern-stub`: "the body of extern function `f` must be `...`".
- `aot/extern-type`: "`f` has a parameter or result of type `X`; an extern function takes int, float, bool, str, bytes,
  list[int], list[float] and a handle". Also a `dict`, a tuple, `int | None`, a compiled class that is not a handle.
- `aot/extern-callback`: "`f` takes a function; a library is pulled, not called back (use one call per step)".
- `aot/extern-raises`: "`f` is not `fallible` but declares `raises`".
- `aot/extern-library`: "library `mathlib` has no link input (`--link-lib`, `--link-object` or `mathlib` in `.link.toml`)"; at link
  time also "symbol `add` not found in the linked inputs" (the linker's message is shown).
- `aot/extern-last-error`: "library `x` declares a fallible function but no `x_last_error` was found".
- `aot/extern-dynamic`: "the library name and the symbol of an extern declaration must be string literals".
- `aot/import` (as today) for `import ctypes`, `import cffi`, `os`, `pathlib`: the message adds "use `typedpython.extern`".
- `aot-lib` accepts extern calls; the host owns its threads and the lock of section 4 applies (no new refusal).
- `aot/link-arg`: "link argument `X` is not allowed" and `aot/link-target`: "no `[target]` table in `<file>` for `<target>`".
- Build, not run: `--link-lib` of a shared library; `--beside` with a missing file.

## 8. Tests first, and steps

Tests (written from SPEC text, seen red first), in `python-multiplatform-ksp/src/test/python/`, each with the same source run in
CPython and AOT and compared by exit code and output, as `test_aot_build.py` does:
1. `test_aot_extern_add.py`: a 5-line C file built into `libmathlib.a` and `libmathlib.dylib` (or `.so`), the Form B program
   above, its output `5` in both; pyrefly accepts the file.
2. Missing library: CPython `ImportError` with the searched directories; AOT `aot/extern-library` at build.
3. Types: `float`, `bool`, `str` (with a NUL and non-ASCII), `bytes`, `list[int]` (including a big-capable one, the
   `OverflowError`), `list[float]`, results as copies freed by the library's `free` (a counting `free` checks it).
4. Errors: a fallible function for each class of `raises`, an unknown class (`RuntimeError`), a missing `_last_error`.
5. Handle: release at the last reference, inside `with`, on an exception, and exactly once (a counter in the C library).
6. Threads: `thread_safe=False` serialised (a C function that fails if entered twice); `True` not serialised.
7. Link: file and command line give the same command; each refusal of section 7 with its message.
8. `beside`: a file next to the executable and next to the source; run from another directory.
9. Sanitizer and the differential job (`TP_SANITIZE=1`, `aot/cc.py:26-33`) run the extern tests too.

Steps, each one to three days, each ending with merged green tests:
1. Form B, `add` from a static library, macOS arm64: `typedpython.extern` (CPython side), front end reads the decorator, `--link-lib`
   and `-L`, int/float/bool only. Done when test 1 passes, AOT and CPython print the same, no `ctypes` in the executable.
2. `str`, `bytes`, `list[int]`, `list[float]` arguments and results, `free`, the verifier rules of section 6 (tests 3).
3. `fallible`, `raises`, `_last_error`, and the refusals (tests 2, 4, 7 partly).
4. Handle and `with` (test 5); threads and the lock (test 6).
5. `<entry>.link.toml` and target tables, Linux and Windows link commands (test 7), frameworks.
6. `beside` and `--beside`, the three OS paths (test 8).
7. torchnative step 4 on this: its Rust crate as `staticlib` and `cdylib`, a program that prints step 2's tokens. Then SPEC
   N-17 gets the "Libraries" line for a foreign library.

## 9. Questions for the owner (public API only)

1. The names: `from typedpython import extern`, `extern.library("x")`, `@lib.function(...)`, `@lib.handle(...)`,
   `extern.beside(...)`. Recommended as written: short, one import, and the type checker sees plain Python. Alternative: a
   top-level `@extern_function` with the library in each call.
2. Is a link file beside the source allowed (`<entry>.link.toml`), or the command line only? Recommended: the file, with the
   command line adding to it, so CI and hand builds agree.
3. `beside()` means the directory of the source in CPython and of the executable in AOT, with `aot-build --beside` bringing the
   files across. Recommended: yes. Alternative: the same path rule in both (the directory the process starts in), which is
   simple and breaks when the program is started from another directory.

## 10. Where the code differs from this note

What `docs/SPEC.md` N-17 says holds; the sections above keep the reasoning.

- `raises` takes twelve built-in classes of AOT (`extern.RAISES`). `OSError` is not one of them, since AOT has no such class; a
  library's own class becomes `RuntimeError("CLASS: MESSAGE")`.
- A missing `_last_error` has no message of its own: it is the linker's error in AOT and an `ImportError` in CPython.
- There is no `--link-object` (`--link-lib` takes an object file too) and no `--link-arg`. What a library needs of the system is
  named: `--system-lib NAME` and `--framework NAME`. So no linker flag is passed through.
- The link file has the keys `link-lib`, `link-folder`, `system-lib`, `framework` and `beside`, and tables for a system (`[linux]`) as
  well as for a system with a processor (`[linux-arm64]`, which the note calls `linux-aarch64`).
- `extern.beside` takes one file name without a folder. `--beside` leaves a file that is there with the same size and time.
- A type checker does not see `with` on a handle class, whose body is `...`.
- `aot-lib` refuses extern functions for now.
