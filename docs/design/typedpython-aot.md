# TypedPython AOT mode: a standalone build with no interpreter

Design note for SPEC N-17 (#443). **No code exists for this mode.**

Provenance. What the owner decided (INTENT §1.4, 2026-11-16: "너가 제시한 AoT모드 좋은거 같아. 도입하도록
해."): the mode is opt-in per build; when the whole program passes the verifier it is emitted as a
standalone binary that does not ship the interpreter; code the verifier cannot prove is a compile error;
the aim is binary size and baseline memory near Rust's; the default mode is unchanged; an accepted
program must compute what CPython computes for it. Further decisions of 2026-11-16 on the options this
note first listed are recorded, with who made each, in section 10: the owner chose D4, D5 and D6; the
leader adopted the agent's proposal for D1, D2, D3, D7, D8, D9 and D10 (those stay marked not
owner-confirmed). **Everything else in this note is an agent proposal, not owner-confirmed.**

Facts about today's compiler come from a read-only inventory of develop at e48f33de (front end,
verifier, cgen, `runtime/tp_runtime.h`, SPEC N-1 to N-17, the benchmarks). Nothing in this note was
measured.

## 1. Where the default mode stands, and what AOT has to replace

| Area | Default mode today | Consequence for AOT |
|---|---|---|
| Program shape | Only module-level functions and classes marked `@compiled` are compiled. Module top-level code, and `main` in four of the five benchmarks, run interpreted | AOT must compile the whole program, including module bodies and the entry point |
| Scalars | `int` as checked i64, `float`, `bool` are native | Reused as they are |
| Unbounded ints | A pure function deopts on overflow; an impure one promotes to a CPython `PyLong` (N-13). There is no bignum of our own | Needs an answer with no CPython (section 5, decision D1) |
| Lists of numbers | `list[float]` / `list[int]` parameters are copied in and out of real Python lists, with guards for element types, aliasing and concurrent change | In a closed, typed program the guards have nothing to guard against (section 5) |
| Other containers | `dict`, `str`, general lists and tuples are generic C-API object operations | Need native representations (section 4) |
| Classes | A compiled class instance is a real CPython object with `__slots__`. Only N-12a virtual objects and N-12b regions avoid a `PyObject` | Needs a layout of our own (section 6) |
| Exceptions | Compiled code cannot `raise` or `try`. Runtime operations raise CPython's exceptions with CPython's messages | Needs an exception mechanism with no CPython (section 4.3) |
| Builtins | Native: `len` of an array, `float`, `range` in a `for`, nine `math` functions. `int`, `abs`, `min`, `max`, `print`, string methods are Python object calls | Each one the subset keeps needs a native implementation |
| Threads | `parallel=True` loops run on bare pthreads (Win32 threads on Windows) that touch no Python object | The workers are already CPython-free. The list copy-in around them is not |
| Runtime | `tp_runtime.h` and the generated C use about 300 distinct CPython API names: reference counts, exceptions, module and type setup, dicts | Regions (plain `malloc` chunks), checked arithmetic, local arrays and the parallel-loop workers do not depend on CPython and carry over |
| Measurement | `benchmarks/typedpython/run.py` measures wall time only | Binary size and RSS measurement must be added (section 9) |

Two things follow. First, AOT is not "the default mode minus the interpreter": most of what makes a
whole program run (entry point, printing, strings, containers, exceptions) is interpreted today.
Second, the closed world removes work: most run-time guards of the default mode exist because unknown
Python code can call a compiled function with anything, or change a class or a global behind its back.

## 2. Principles

1. **Meaning is CPython's.** For every accepted program, standard output, exit status and the values
   computed equal what CPython 3.15t produces. The mode narrows which programs are accepted, never what
   an accepted program means (INTENT §1.4). Anything that would need a different meaning is a compile
   error, not an approximation.
2. **Closed world.** The build sees every module of the program. There is no `eval`, `exec`, `import`
   by name at run time, monkey-patching, tracing or debugger. A property that the default mode guards
   at run time is either proved from the whole program or the construct is a compile error.
3. **The compiler is the type authority.** CPython does not enforce annotations, so AOT cannot trust
   them. Every value's type is established by construction (a literal, a constructor, the result type
   of a checked operation, a runtime function with a fixed result type), and an annotation that
   disagrees is a compile error. A program that passes computes the same thing under CPython, where the
   annotations are simply never checked.
4. **Pay only for what the program uses.** The runtime is a set of small pieces (bignum, strings, dict,
   cycle collection, threads) and a piece is linked only when the program needs it. A program of floats
   and arrays links none of them.
5. **One front end, one verifier.** AOT reuses the default mode's front end, IR and verifier. A
   function the default mode would leave interpreted is, in AOT, an error with the same reason text and
   location. This also gives the default mode an "AOT readiness" report for free.
6. **Differential tests decide.** Every accepted test program runs under CPython 3.15t and as an AOT
   binary; standard output and exit status must be identical. Runtime pieces that reimplement CPython
   behaviour (float formatting, bignum arithmetic, string operations, dict order) are also compared
   against CPython on generated inputs.

## 3. Program model

- **Input.** An entry module and the modules it imports, all inside the project. `import` of anything
  else is accepted only for the provided standard-library modules of section 4.5.
  First step in (#699, approach approved by the leader 2026-12-23, not owner-confirmed): `aot-build` joins the entry
  module and the modules beside it that it imports into one source (`typedpython/aot/link.py`). The names of an
  imported module get a private spelling, which diagnostics and the program's output never show, and each joined line
  maps to its file and line. Functions, classes and constants. `aot-lib` links the same way and exports
  functions of the entry module only (import cannot add an export). Refused: an import cycle
  (indirect too), assigning to another module's name, a module as a value, `import *`, relative imports, packages.
- **Module bodies.** Each module body compiles to an initialiser run once, in import order, before the
  entry module's body. `if __name__ == "__main__":` is resolved at compile time.
- **Globals.** A module global is a static slot with one type for the whole program. A global assigned
  values of two types, or assigned from outside its module, is a compile error at first. The dict
  watcher and the epoch of the default mode disappear: there is no module dict.
  A module-level list that is only read (#443; in 1.0 by the leader's decision of 2026-12-23, the form is an agent
  proposal, not owner-confirmed; `typedpython/aot/modlists.py`): `NAMES = ["a", "b"]`, a list of lists, `[0] * N`, or a
  comprehension of int arithmetic over `range`. It is one object, made at its first read and shared by every function and
  thread. A program that may change it is refused where it may (`aot/module-list`): a store, `del`, a changing method, or a
  use that lets it out (returned, stored in a field or a container, passed to a parameter that is not only read).
- **Functions.** Positional parameters with annotations, as today. Default values, keyword arguments
  and `*args` can be added later because every call site is visible; they are not needed for a first
  version.
- **Marking.** An AOT build compiles every function of the program; `@compiled` is needed only to pass
  `parallel=True` / `fastmath=True` (owner decision D6, 2026-11-16).
- **Output.** One C translation unit plus the runtime pieces in use, compiled by the same C compiler
  the default mode uses, linked with section garbage collection so unused runtime code is dropped.
  Two outputs from the start (owner decision D5, 2026-11-16): an executable, and a C-ABI library that a
  Kotlin Multiplatform app links without CPython (section 8).

## 4. The accepted subset (N-17 item 1)

Proposed in tiers, so that each tier is a complete, testable mode and the measurement of section 9 can
start early. Tier names are for this note only.

### 4.1 Tier K, the kernel (what is native today, made whole-program)

- Types: `int`, `float`, `bool`, `None` as a return, `list[float]` / `list[int]` of fixed length made by
  `[v] * n`, `list(range(n))`, `a[:]` and by a list display of scalars; fixed-shape tuples as return
  values and their unpacking at the call.
- Control flow: what the front end lowers today (`if`, `while`, `for ... in range`, `break`,
  `continue`, `return`), plus the conditional expression.
- Calls: compiled to compiled, recursion; `len`, `range`, `float`, `int` of a float or a string,
  `abs`, `min`, `max` of scalars; `math` (section 4.5).
- Output and arguments: `print` of scalars and strings, f-strings and `format` with constant format
  specs, `sys.argv`, `sys.exit`.
- Strings in this tier: literals, the results of formatting, and elements of `sys.argv`. No string
  operations beyond passing them to `print`, `int`, `float` and `len`.
- Enough for: nbody, spectral-norm and fannkuch as whole programs. Today their `main` and nbody's
  list-building helpers are interpreted ("list display is not supported", a list local that is not one
  of the three creation forms).

### 4.2 Tier O, objects

- Classes as in N-11: `@compiled` shape rules (fixed fields, no metaclass, no dynamic attribute
  hooks), any `__init__` whose body is in the subset, instance methods. Fields are typed and stored
  unboxed (section 6).
- `C | None` fields and locals, `is None`, `is` between instances of classes.
- `weakref.ref` of an instance of a class of the program (6.3.5, #735).
- Not accepted: `id()`, the default identity `hash()`, the rest of `weakref`, `__dict__`, `getattr` / `setattr`
  with a non-constant name, class attributes assigned after the class body, `is` between ints, floats
  or strings (its result depends on CPython's caching).
- **Inheritance** (#443; in 1.0 by the leader's decision of 2026-12-23, the form is an agent proposal, not
  owner-confirmed). Single inheritance between classes of the program, over several modules too, with overriding,
  `super()`, `Base.method(self, ...)`, `isinstance`, `ABC` and `@abstractmethod`. `typedpython/aot/inherit.py` turns a
  hierarchy into one class before any other pass reads the source: the fields of all its classes, and a number for the
  class of the object. An overridden method becomes one that tests the number and calls the method of that class; one
  nothing overrides stays a direct call. `isinstance` is a range test, since a class and those below it have
  consecutive numbers. Lists, dicts, `C | None`, reference counts, the cycle collector and threads need nothing new. The
  price is memory: an object has room for the fields of every class of its hierarchy, not only of its own.
  - One layout hides a wrong class from the later passes, so the program as written is type checked by Pyrefly
    first, once more with the narrowing of fields and items taken out (`isinstance(h.s, B)`, then a call that changes
    `h.s`, then `h.s.r`): bind the value to a name instead. `# type: ignore` has no effect there. #701 is
    checked for each class by itself.
  - A method that is only `raise NotImplementedError` counts as abstract when no object of the program runs it.
  - Refused with a reason: several base classes, `__eq__`, `__ne__` or `__del__` in a hierarchy, an override with other
    parameters, defaults or result, one field name with two types, a class of a hierarchy as a value (`type(x) is C`), an
    overridden `__enter__` or `__exit__`, and such a class in the signature of a library's export.
  - A program without inheritance is not touched, so the benchmarks' compiled set is what it was. User exception
    classes keep their own rewrite (4.3).
- `__del__`: accepted only on classes the compiler proves acyclic, where reference counting runs it at
  the same point CPython does (section 6.3). Otherwise a compile error.
- Enough for: binary-trees.

### 4.3 Tier S, strings, general containers and exceptions

- `str`: immutable, indexed by code point, with the operations the provided set names (`+`, `==`,
  ordering, `len`, indexing, slicing, `in`, and a fixed list of methods: `split`, `join`, `strip`,
  `lower`, `upper`, `startswith`, `endswith`, `find`, `replace`, `isalpha`, `isdigit`, `encode` to
  UTF-8). Each method is differential-tested against CPython; a method outside the list is a compile
  error.
- `list[T]` that grows (`append`, `pop`, `extend`, `insert`, slicing, `sort` of scalars and strings,
  `in`, iteration), `dict[K, V]` with `K` one of `int`, `str`, `bool`, fixed tuples of those
  (insertion ordered, as CPython), `tuple` values of fixed shape, `bytes` as immutable byte arrays.
- `set[K]`: membership, `add`, `discard`, `len`. Iterating a set is a compile error unless it is
  through `sorted(...)`, because the order CPython gives depends on its hash table and, for strings, on
  the per-process hash seed.
- Comprehensions over the above, `enumerate`, `zip`, `sorted`, `sum`, `any`, `all`, `reversed`,
  `ord`, `chr`, `str`, `repr` of scalars and strings.
- Exceptions: `raise` of a built-in exception class or a user subclass of `Exception` with a message,
  `try` / `except` (by class, with `as e`), `else`, `finally`, `assert`. Runtime operations raise
  exactly the class and message CPython raises (already the case for the default mode's native
  operations). An uncaught exception ends the program with CPython's exit status and the last line
  CPython prints, `ClassName: message`. The traceback lines above it are not reproduced (owner decision
  D4).
- Not accepted in any tier of this note: generators and `yield`, `async`, closures that outlive their
  defining call, `lambda` stored in data, decorators other than `@compiled`, `with` on user context
  managers, `match`, `global` rebinding from another module, numpy and `array.array` buffers (they are
  CPython objects). Calls to Kotlin are typed direct calls, not object calls (section 8).
- Enough for: wordfreq.

#### 4.3.1 Tier S step 1 (PR-S1): strings

Design for PR-S1 (agent proposal, written 2026-11-21 after the leader's order K5, M1, O1, O2, S1, S2, S3, T1 and the
1.0 scope answer of the same day, "Start S1 right after the 1.0 items if time remains"; not owner-confirmed, leader
review pending). Tier S is in 1.0 (owner, 2026-11-21 21:55: "191, 443, 175 전부 1.0에 넣어", relayed by the leader;
the earlier "after 1.0" is withdrawn). This step changes nothing in a program that has no `str` value.

**What a program can do with a `str` (the accepted subset of this step).**

- Values: literals, `+`, `+=`, `*` by an int, `==` `!=` `<` `<=` `>` `>=` (code point order, as CPython), `len`,
  indexing (`s[i]`, negative included), slicing (`s[a:b]`, `s[a:b:c]`, CPython's index adjustment), `in` / `not in`
  (substring), iteration (`for ch in s`), the conditional expression, `str` locals, parameters, results, fields of a
  class (an owned field, acyclic) and module constants.
- Producers: `str(x)` and `repr(x)` of `int`, `float`, `bool` and `str` (the int and float formatters the kernel already
  has). `repr` of a `str`, also what `{s!r}` uses: single quotes unless the string holds `'` and no `"`; escapes
  `\\`, `\n`, `\r`, `\t`, the quote in use, and for a code point that is not printable (`str.isprintable`, from
  the table below) `\xNN` below U+0100, `\uNNNN` below U+10000, `\UNNNNNNNN` above (observed:
  `repr("\x7f\u00ad\U0001F600\n") == "'\\x7f\\xad\U0001F600\\n'"` with the emoji printed as itself); `chr`, `sys.argv[i]` (decoded as CPython decodes it: UTF-8 with `surrogateescape` on
  POSIX, the UTF-16 `wmain` arguments on Windows, which the int parser already reads), f-strings anywhere (not only in
  `print`), with `{s}`, `{s!r}`, `{x!r}` and the existing `{e}` / `{e:.Nf}`.
- `__str__(self) -> str`, `__repr__(self) -> str` and `__eq__` of a class of the program (#443, approved by the leader
  2026-12-23): `print`, `str`, `repr` and f-strings call them (`str` falls back to `__repr__`), a `list[C]` shows the
  `__repr__` of its items, and `p == q` / `p != q` of two instances of one class calls `__eq__`, or is the identity without
  one. `print(a, p, b)` is written argument by argument, as CPython does, so what a `__str__` prints or raises comes in its
  place. `__eq__(self, other: object)` is compiled as `other: C`, with `isinstance(other, C)` folded (`typedpython/dunders.py`);
  comparing with anything but a `C` is refused. Refused too: the text of an instance with neither method (CPython shows its
  address) and of a `list[C]` when a class holds a `list[C]` (it could hold itself) (`aot/repr`).
- `int | None`, `float | None`, `bool | None` (#443, item approved by the leader 2026-12-23; this form of it is an agent
  proposal): the source is rewritten inside its lines (`typedpython/optionals.py`) so that a value is None or an instance of
  a hidden class holding the number, and everything said of a `C | None` holds for it: parameters (constant defaults too),
  returns, fields, locals (annotated, or given such a value or None and a number), and the proof that it is not None before
  it is used as a number. `==`, `!=`, truth, `print`, `str`, `repr` and f-strings take it unproved, as CPython does;
  `x or 0` gives a number. Refused: a field used as a number without a name, `is` between numbers, `x and y` as a value, a
  loop or unpacking that binds one, containers of them, and all of it in a library build. The hidden class has a C form
  of its own (#713, agent proposal): a number that fits beside a tag bit (an int inside 63 bits, a bool, a float whose
  magnitude is 0 or from 2**-511 up to 2**513) is in the pointer itself (`TPA_HELD`, `tp_aot.h`); any other is an object.
  `d.get(k)` without a default gives one for a dict of int, float or bool values whose type is annotated (a name, a field,
  a parameter, a result) or shown by its display, also in `d.get(k) or 0`. `x if x is not None else 0` is a number.
- Standard input (#443, order approved by the leader 2026-12-23): `input()`, `input(prompt)` with a `str`,
  `sys.stdin.readline()`, `sys.stdin.read()` and `for line in sys.stdin` (rewritten to a `readline()` loop,
  `typedpython/stdin.py`). As CPython 3.15 in its UTF-8 mode: a byte that is not UTF-8 is a lone surrogate, never an error; a
  line ends at LF (on Windows CR LF and CR are LF too); the end is `EOFError` for `input()` and `""` for the others. What was
  printed is flushed before each read. Not the same: a terminal has no line editing of its own, and a closed standard input
  is `RuntimeError` for every form, with another text than CPython's. A library build refuses them (`aot/library-input`).
- Consumers: `print` of a `str` (also with other values, `sep` and `end`), `sys.stdout.write` and `sys.stderr.write`
  (their int result is the length, as CPython's text stream returns), `ord`, `int(s)` for any `str` (the parser of
  `int(sys.argv[i])`, with the reference's `repr` of the string in the error message).
- Methods (the list of section 4.3; any other is the compile error `aot/str-method`): `split()` / `split(sep)` /
  `split(sep, maxsplit)`, `join`, `strip()` / `lstrip()` / `rstrip()` with and without a `chars` argument, `lower`,
  `upper`, `startswith` / `endswith` (a `str` or a tuple of `str`, no `start` / `end` yet), `find` (no `start` / `end`
  yet), `replace` (with and without `count`), `isalpha`, `isdigit`. `encode` waits for `bytes` (S2).
- `list[str]` only as far as `split` and `join` need it, as the same runtime list type S2 generalises (a counted list
  of owned `tpa_str *`, the shape of `tpa_i64_list`), so nothing is thrown away: a list display of `str`, `split`'s result, indexing, `len`,
  iteration, `join`'s argument, a local or parameter. Growth (`append`, ...) is S2 with the other containers; a growing
  use is `aot/container` (pending, tier S), as today.
- Compile errors that stay: `is` / `is not` between two `str` operands (`aot/str-identity`: CPython's answer
  depends on interning and constant folding, so a program that relies on it has no defined result to reproduce;
  `s is None` / `s is not None` on a `str | None` stays accepted), `%` formatting and `str.format`
  (`aot/str-format`, pending S2), a `str` argument or result of an `aot-lib` export (`aot/library-str`; the C-ABI
  string kind is a later step with its own ABI version), and every method outside the list.

**Representation (`runtime/tp_aot_str.h`, linked only by a program that has a `str` value).**

- `struct tpa_str { tpa_rc_t rc; uint8_t kind; int64_t len; int64_t hash; <data> }`: CPython's PEP 393 layout without
  the object header. `kind` is 1, 2 or 4 bytes per code point and is always the narrowest kind that holds the largest
  code point (every constructor normalises), so two equal strings have equal kinds and `==` compares `kind`, `len` and
  then the bytes. Indexing and slicing are O(1) per element, as in CPython. A lone surrogate (from `surrogateescape`
  or from `chr(0xDC80)`) is an ordinary 2-byte code point, as in CPython; UTF-8 storage cannot hold it, which is why
  this layout and not UTF-8.
- `hash` is reserved for S2's `dict` / `set` (`-1` until computed); nothing in S1 reads it.
- Reference counting as the O1 objects (`tpa_str_retain` / `tpa_str_release`, `TPA_RC_*` macros, atomic under
  `TPA_THREADS`). A `str` holds no reference, so it is acyclic and never tracked by the collector. Literals and module
  constants are static objects with an immortal count (`TPA_RC_IMMORTAL`, retain and release skip it), so the library
  build's threads may share them with no write.
- Not a region or virtual object in S1 (the allocation classifier reports `heap-rc (str)`); a region object's `str`
  field is an owned heap reference released by the region walk, as a list field is (PR-O2b's R4 relaxation).
- `s += t` resizes `s` in place only when the local `s` **owns** its reference (it is not an elided borrow: not a
  parameter under PR-O1 elision rule 1, not a local read from an immutable-after-init field under rule 3, and not
  the source of a single-consumption move that is still live) **and** the count is 1 and not immortal; otherwise
  it copies. Ownership is the condition, not the count: a borrowed `s` can show a count of 1 that belongs to the
  caller's local or to the field, and resizing it would rewrite the caller's string (review of #510, F1). CPython's
  interpreter does the same through `unicode_concatenate`, which requires the frame's own local and a count of 1;
  unobservable, since nothing else holds `s`.

**Unicode data.** `lower`, `upper`, `isalpha`, `isdigit`, the whitespace of `split()` / `strip()` and `repr`'s
printable test depend on CPython's Unicode database. The AOT compiler runs on the reference CPython (3.15t), so it
generates the tables the program needs from that interpreter, at build time: for each code point, the full mapping of
`chr(c).lower()` and `chr(c).upper()` (one to three code points: `'ß'.upper() == 'SS'`, `'İ'.lower()` is two code
points), and bit sets for `str.isalpha`, `str.isdigit`, `str.isspace` and `str.isprintable`, compressed as two-level
tables. Only the tables the program uses are emitted; the generated C records `unicodedata.unidata_version`, and the build refuses to combine tables (or, in S2, string
hashes) generated by a different reference interpreter than the one the rest of the build used, so an incremental
rebuild cannot mix two Unicode versions (review of #510, F5). Final
sigma: `lower` applies CPython's `handle_capital_sigma` rule (U+03A3 becomes U+03C2 at the end of a word), in the
runtime, since it depends on context. The tables therefore match the interpreter that built the program bit for bit;
a program built by a different CPython minor version gets that version's tables, which is what that version prints.

**Output.** CPython 3.15 runs in UTF-8 mode by default (observed on the reference 3.15.0rc1t:
`sys.flags.utf8_mode == 1`, `sys.stdout.errors == "surrogateescape"`, `sys.stderr.errors == "backslashreplace"`).
`print` and `sys.stdout.write` therefore encode to UTF-8 from the kind array into the existing buffered `stdout`, a
code point U+DC80..U+DCFF (what `surrogateescape` decoded from a non-UTF-8 argument byte) is written back as that
raw byte, and any other surrogate raises `UnicodeEncodeError: 'utf-8' codec can't encode character '\ud800' in
position N: surrogates not allowed` (observed). `print` encodes and writes its arguments one at a time, so the
arguments before the failing one are written, followed by the separator `print` writes before each argument after
the first, and the failing one writes nothing (observed: `print("a", "x\ud800")` writes `a ` and raises), as
CPython's `TextIOWrapper` does.
`sys.stderr.write` and the uncaught-exception line use `backslashreplace`. What the Windows console path needs
(CPython writes a console through its own console I/O) is decided in S1a with a test on the Windows job; the kernel
tier's output is ASCII, so the question did not arise before.

**Exact messages (each one in the differential tests).** `IndexError: string index out of range`;
`ValueError: empty separator`; `ValueError: chr() arg not in range(0x110000)` (also for an int outside 64 bits,
`chr(2**70)`, observed on 3.15.0rc1t);
`TypeError: ord() expected a character, but string of length N found`; `int()`'s
`ValueError: invalid literal for int() with base 10: <repr>` (already exact for `sys.argv`); `OverflowError: repeated
string is too long` / `MemoryError` for `*` past the size limit (D4 accepts the memory-exhaustion behaviour, not the
size check, which is reproduced).

**Free threading.** Strings are immutable after construction and constants are immortal; the in-place `+=` applies
only to a count of 1 (no other holder on any thread). Nothing in S1 shares a mutable string between threads.

**Tests (PR-S1, `test_aot_tier_s1.py`).** Every operation and method differential-tested against CPython over a corpus
of ASCII, Latin-1, BMP, astral and lone-surrogate strings and the empty string, including each error message above;
exhaustive table tests (`lower`, `upper`, `isalpha`, `isdigit`, `isspace`, `repr` over every code point
0..0x10FFFF, printed in chunks and compared with the interpreter); `sys.argv` with non-UTF-8 bytes; the in-place
`+=` with a second holder, on a parameter whose caller still holds the string, and on a local read from an
immutable field (each must copy, and the caller's or the field's string must be unchanged); `print` of U+DC80 (the raw byte) and of U+D800 (the arguments before it written, the error line, status 1); leaks
under LeakSanitizer and use after free under ASan for strings in class fields, lists of strings and region objects;
a mutant per table (one wrong entry must fail its exhaustive test); the acyclic and string-free programs generate the
C they generated before (no `tp_aot_str.h`).

**Order.** S1a: representation, literals, operators, `len`, indexing, slicing, `in`, iteration, `print`, f-strings,
`str()` / `repr()`, `ord`, `chr`, `sys.argv[i]`, `int(s)`, `sys.std*.write`. S1b: the methods, the generated Unicode
tables, the minimal `list[str]` and `str` fields of classes (the containers of a str: they share the owned-field and
region-walk work). S2 starts with `str | None` (it needs `is not None` narrowing in the front end, which S2's optional
containers need too) and the Windows console. Each step is one PR; CI runs per group (S1a+S1b, S2+S3, `__del__`+T1;
leader, 2026-11-21).

**As implemented in S1a (agent proposal, not owner-confirmed).** A STR value is `ir.Type.STR` (AOT mode only; the
default mode never produces it) and every operation is its own IR node (`StrConcat`, `StrRepeat`, `StrCompare`,
`StrContains`, `StrLen`, `StrIndex`, `StrSlice`, `StrOf`, `StrOrd`, `StrChr`, `ArgvStr`, `StrParseInt`,
`StrWrite`, `ForStr`, and an `FString` of type STR). The emitter follows the TAGGED ints: a str name and each str
temporary own one reference, an operation writes an emptied temporary only on success, and the cleanup point
releases them; a parameter is borrowed, and one the body assigns works on an owned copy, so every name owns its
reference and `+=` may grow in place exactly when the count is 1. Indexing and iteration of Latin-1 text allocate
nothing (256 immortal one-character strings, as CPython caches them). `print` writes a literal without a surrogate as
its UTF-8 bytes, as before, and an f-string of numbers piece by piece, as before; an f-string with a str field,
`!r`, or text with a surrogate is made in full first, as CPython makes it, so nothing of it is written when it
cannot be encoded. `repr` uses the printable table tp_aot_int.h already has (`int()`'s message); S1b generates the
tables from the reference interpreter. The Windows console (a console, not a pipe) is the one open output question:
CPython writes a console through WriteConsoleW, and this step writes UTF-8 bytes through the C runtime, which a
pipe (every test) receives exactly as CPython's; S2 settles the console with a test on the Windows job.

#### 4.3.2 Tier S step 2 (PR-S2a, S2b, S2c): str | None, containers that change, dict, set, tuple, bytes

Design for S2 (agent proposal, written 2026-11-22; not owner-confirmed, leader review pending). In 1.0 (owner,
2026-11-21 21:55). Three PRs, one CI group with S3 (leader, 2026-11-21): **S2a** `str | None`, the Windows console,
lists that change and tuple values; **S2b** `dict`, `set` and the hash they need; **S2c** comprehensions, the
iteration builtins, `sorted` / `list.sort`, and `bytes`. Every operation is differential-tested against the reference
with CPython's exact results and messages, as S1; a program without these constructs generates the C it generated
before.

**`str | None` (S2a).** `Type.STR_OPT`, the same `tpa_str *` with NULL for None (so a STR flows into a STR_OPT slot
as it is). Accepted: assignment of a str or None, `x is None` / `x is not None`, `==` / `!=` with a str or None,
passing and returning, `print` / `str` / `repr` / f-string fields (`None` or the string), fields of classes. Every
other use needs a str and is accepted only where the front end proves `x` is not None: inside `if x is not None:`,
after `if x is None:` whose branch leaves (return, break, continue, `sys.exit`, raise from S3), in `a if x is not None
else b`, and in `if x:` / `while x is not None:`; the tests combine through `and`, `or` and `not`. Only a local or a
parameter is narrowed, never a field expression `o.x` (CPython reads the field again, and a call between the test and
the use can rebind it; a program copies the field to a local first). The kill rule as implemented: a narrowing ends at
an assignment of the name (an assignment of a str or of a proved name makes it proved again), and a loop removes, at
its head, every name its body assigns, so `while n is not None: ...; n = n.next` is accepted. `assert x is not None`
is not a narrowing until S3 compiles `assert` (an `assert` is refused today). The read is
then `StrNarrow(x)` (no runtime work; under `-DTP_CHECK_PROVEN` it aborts on NULL, so the sanitizer job checks every
proof). An unproved use is the finding `aot/optional`, naming the line: Pyrefly reports the same program as a type
error, so a checked program never hits it. The same narrowing serves `C | None` class values, which today are read
without a check (a None there is a NULL read in the generated C, undefined behaviour; fixed here: an unproved field
read or method call through an optional class value becomes `aot/optional` too). This refuses programs that compiled
before (AGENTS brief rule 5): the guard is test_aot_tier_s2a.py (the finding, not a crash) and the benchmarks
`binary_trees.py` / `binary_trees_region.py`, which test their locals and still generate the same C.

**Answers to the S2 design review (fable-pmp, 2026-11-22; agent proposal, not confirmed).**
*B1, lengths that change.* A list kind takes the growable layout only when some function changes the length of a list
of that kind (above); the other kinds keep the tier K layout and every tier K proof and the measured kernels as they
are. For a growable kind: (1) the back end never keeps a list's `d` pointer or length across statements (every element
access reads `l->d` and checks `l->len` at its own point, and a `len()` of a growable kind is read in evaluation order);
(2) the verifier proves no bound for a list kind that any function can shrink (pop, clear, remove, and later `del` and
slice assignment), through any alias, so such an access keeps its check; growing keeps every proof, since a length only
rises; (3) a store evaluates its value before the slot is checked (`l[i] = f()` raises `IndexError: list assignment
index out of range` when `f()` popped); (4) the self-referential operations copy from the moved block
(`l.extend(l)`, `l += l`, `l.append(l.pop())`, `l.insert(0, l[-1])`, and slice assignment `l[a:b] = l` when it comes),
each with a named test; (5) under `-DTP_CHECK_PROVEN` (the sanitizer job) every resize allocates a new block and frees
the old one, so a stale item pointer is a use after free AddressSanitizer reports every time. The AOT back end has no
parallel loop (N-15 belongs to the default mode), so no partition by length exists to invalidate.
*B2, the library's thread promise.* Option (a) of the review: a list kind the library resizes cannot cross the export
boundary (`aot/library-resize`, at the export) until tier T adds per-list locking; a kind resized only inside the
library takes the growable layout there and never reaches the host. The boundary layout and the header's promise
("the list never changes length", `_data` valid while the handle is held) stay true, so the ABI version stays 2.
*B3, tracked containers at the boundary.* A container type the cycle collector tracks (below, B4) is refused at the
export boundary with `aot/library-mutable-class` until tier T, as a mutable class is: the collector's state is
thread-local under `TPA_THREADS`. No parallel body exists in the AOT mode (B1).
*B4, containers in the cycle analysis.* Containers become nodes of the type graph of 6.3.1 (`list[T] -> T`,
`tuple[...] ->` each member, `dict[K, V] -> K, V`, a class `->` its field types); a list or dict node is never
immutable-after-init (it changes without any field assignment); the cyclic-capable set is, as in 6.3.2, every member of
a component that has a cycle and a mutable member. So `children: list[Node]` makes `Node` cyclic-capable, while
`list[list[int]]` and `list[Leaf]` (scalar fields) are not tracked. An element of an owned kind (big int, str, class,
list, tuple, dict) read out of any container is a new reference, whatever field holds the container (elision rules 3
and 4 of 6.3.1 never apply through a container); `pop` moves its reference out.
*N1, NaN.* CPython's `in`, `index`, `count`, `remove` and list `==` test identity before equality, which unboxed
doubles do not have. The AOT mode refuses those operations on a float list or a container holding floats
(`aot/identity`) instead of answering differently; ordering (`<`) and printing are unaffected.

**Windows console (S2a).** When standard output or error is a console (`GetConsoleMode` succeeds on its handle),
the text is written as UTF-16 with `WriteConsoleW`, as CPython's `_WindowsConsoleIO` does; the encoded UTF-8 is
decoded first, so a raw surrogateescape byte becomes U+FFFD, as it does in CPython. A pipe or a file gets the UTF-8
bytes as now. The runtime already includes `windows.h` on Windows (lean), so the console functions are the system's declarations; stdio is flushed before each console write, so text and numbers keep their order.
Test: the Windows job runs a program under a pseudo-console where the runner allows it; elsewhere the decision rests
on the pipe tests and the code review.

**Lists that change (S2a).** A list that can change size has the runtime layout `{count, length, capacity, kind,
items *}`: the items live in a separate block, so `append` / `insert` / `extend` / `pop` / slice assignment can move
them while every name of the list keeps the same handle (CPython's aliasing: `a = b; b.append(1)` changes `a`). `kind`
says what an item slot holds: an IEEE double, an int64 (RAW group), a `tpa_int` (big-capable group, owned), a str, a
class instance, a list, a tuple (owned references). Which lists take this layout is decided per list type for the
whole program (a list can only flow into names of its own type, so every alias of a list has its layout): when any
operation of the program changes the length of a `list[float]`, every `list[float]` takes the growable layout, with
element access `items[i]` and the same bounds rule; likewise for `list[int]` (both the RAW and the big-capable kind),
`list[str]` and each other list type. A list type the program never resizes keeps the tier K layout (`{count,
length, d[]}`, element access `d[i]`). (Per list group, as `aot/rep.py` groups `list[int]` names, would be finer; it
can replace this rule later without a visible change.) So a program that never resizes a list generates the C it
generated before, and the tier K loops (nbody, spectral_norm) keep one load per element. (Amendment 2026-11-22,
agent proposal, not confirmed: the first text of this section moved every list to the new layout, which contradicted
the "generates the C it generated before" rule above and added an indirection to the tier K loops.) Growth by CPython's
over-allocation formula (`list_resize`), so `sys.getsizeof` would agree (not exposed; the formula only sets the
amortised cost). Operations: `append`, `pop()` / `pop(i)` (`IndexError: pop from empty list`, `pop index out of
range`), `insert` (CPython's clamping), `extend` of a list, `remove` (`ValueError: list.remove(x): x not in list`),
`index` (`ValueError: list.index(x): x not in list`, the message of CPython 3.14 and later, which does not
format the value; so `index` of a class instance needs no repr), `count`, `clear`, `reverse`, `copy`, `+`, `*`, `+=` (extends in place:
the same object), `==` / `!=` / `<` ... (element-wise, CPython's rich comparison order), `in`, slicing and slice
assignment (`ValueError: attempt to assign sequence of size N to extended slice of size M`), `del l[i]` and
`del l[a:b]`, `list(xs)` copy, `print` / `repr`. Iteration follows CPython's list iterator: index and length read at
each step, so appending inside the loop is seen. Element types: int, float, bool, str, `str | None`, compiled classes,
lists, tuples, dicts and sets (S2b). A list of lists is a list whose items are lists (owned references); a cycle
through lists is possible (`a.append(a)`), so a list that can hold a list or a class is tracked by the cycle
collector of tier O, like a cyclic-capable class (6.3.2 step 3). Library ABI: the list handles stay opaque; `_data`
returns the item block, valid until the next call that may resize the list; ABI version 2.

**Tuples (S2a).** A tuple value of a fixed shape `tuple[int, str, ...]` (the shape in the type; no `tuple[T, ...]` of
variable length until S2c) is an immutable counted object with one slot per element and the slot kinds known
statically. Construction, indexing by a constant or a variable (bounds checked, `IndexError: tuple index out of
range`), unpacking, `len`, `==` / ordering, `in`, hashing (S2b), `print` / `repr` (`(1,)` for one element). The fixed
tuple returns of tier K stay as they are (an unboxed multi-value return), and become values only where a tuple is
stored, passed or compared.

First step, as implemented (amendment 2026-11-22, agent proposal, not confirmed): a tuple of int, float, bool and str
held by a local or a parameter of a module function has no observable identity in the accepted subset (no `is`, never
in a container or a field), so the front end splits it into one local per element on the AST it lowers, after Pyrefly
has typed the source (`typedpython/tuples.py`); the IR, the verifier and the back end see the element locals, the
tier K multi-value return and one node, `TupleIndex`, for a variable index. Covered: displays, `t = u`, `t = f(...)`,
`t[k]` for a constant k, `t[i]` for any int index of a tuple whose elements share a type (`TupleIndex`: the index, its
slot by CPython's rule with `IndexError: tuple index out of range`, then the chosen element local), `len`, unpacking and
`a, b = b, a`, `==` / `!=` / `<` ... (CPython's first differing item, then the lengths), `in`, `for v in t` when the
elements share a kind, `print` / `str` / `repr` / f-strings, passing a tuple name or display to a tuple parameter, and
returning a tuple name or a tuple-returning call. A slice `t[a:b:c]` whose bounds are absent or int constants
(amendment 2026-11-25, agent proposal, not confirmed) has a static shape, so it is the tuple of the element locals it
takes (positions by Python's own slice rules: negative bounds, bounds past either end, a negative step, an empty
result printed `()`), accepted wherever a tuple name is (bound, unpacked, passed, returned, compared, searched, `len`,
printed). Refused with the reason: a variable index into a tuple whose element types differ (its type is a union,
which the AOT mode does not type), a slice with a bound that is not an int constant (its length is known only at run
time, a `tuple[T, ...]`, S2c) or a step of 0, `is`, a tuple
anywhere else as a value, a comparison or `in` with a float item (CPython tests identity first: NaN, `aot/identity`),
and a tuple parameter of a method. A tuple parameter crosses the library boundary since ABI version 7 (section 8, the
tuple row). A returned tuple may hold str elements (each a new reference the caller owns through its out slot).

Second step, lists of tuples (amendment 2026-11-23, agent proposal, not confirmed): a `list[tuple[int, str]]` local or
parameter of a module function whose elements are int, float or str is split the same way, into one list per element
position (`L__0: list[int]`, `L__1: list[str]`). A tuple read out of the list is an immutable value with no identity in
the accepted subset, so the parallel lists hold what CPython's list holds; every alias of the list (another name, a
parameter) holds the same parallel list objects, so a change through one is seen through all. Each list operation is
applied to every element list in turn, with the index and the values evaluated once, first, in CPython's order; one
that fails (IndexError) fails on the first element list, before any changed. Covered: a display, `[]`, another such
list, `+`, `+=`, `*`, a slice, `list(L)`; `append`, `insert`, `extend`, `pop` / `pop(i)` (a statement, bound or
unpacked), `clear`, `reverse`, `L[i] = t`, `del L[i]`, `del L[a:b]`; `len`, `L[i]` bound, unpacked, compared and indexed
by a constant (`L[i][0]` is `L__0[i]`); `for t in L` and `for a, b in L` (CPython's list iterator: the length read at
each step, an item appended in the body is visited); `print` / `str` / `repr` / f-strings (the repr is built in a loop
before the statement, so such a statement may call nothing else); passing to a `list[tuple[...]]` parameter of a module
function; `t in L`, `not in`, `L.count(t)`, `L.index(t)`, `L.remove(t)` (a loop over the element lists comparing each
item with `t` element by element, as CPython's tuple `==` does; the ValueError of `index` and `remove` is CPython's own,
raised by the same method of an empty `list[int]`, since an AOT program has no `raise` yet), and `==`, `!=`, `<`, `<=`,
`>`, `>=` of two such lists (`==` of each element list; an ordering finds the first index where the items differ, then
compares the lengths there or the two items as tuples). A search or an ordering is computed before its statement like a
repr, so the statement calls nothing else, a `while` condition may not hold one, and the tuple searched for is made of
names and constants. Refused with the reason: a float element in a search
or a comparison (CPython tests each pair by identity first, a NaN equals itself there: `aot/identity`), sorting (S2c) or
returning such a list: these come with tuple objects. A field of a list of tuples (#443 S2, agent proposal, not owner-confirmed) is one list field per element (`ps__0: list[int]`, `ps__1: list[str]`), stored by `o.ps = value` and read by binding it to a local (`xs: list[tuple[...]] = o.ps`), the same list objects; `list[str]` and `list[bool]` fields come with it. A list of tuples display passed straight to a list of tuples parameter (`f([(n, w)])`) is bound to a hidden list before the statement when every item is quiet (a name, a constant, or arithmetic that cannot raise); another is refused with the reason. A bool element (#443 S2, agent proposal, not owner-confirmed) is a list[bool] element list. Such a list is sorted (`L.sort()`, `sorted()`) with the bool element list as an int column of 0 and 1, the order and equality CPython gives False and True; a key of `sorted()` / `list.sort()` may give a bool or a tuple of int, str and bool too.
The same change gives `xs: list[int] = []` and `list[float]` (the creation `[v] * 0`), and `words[i] = s` for a list of
str (the new item held before the old one is released; `IndexError: list assignment index out of range`).
`list[str | None]` (amendment 2026-11-23, agent proposal, not confirmed): the list[str] layout (`tpa_str_list`) with
NULL for a None item, a type of its own (`STR_OPT_LIST`) because lists are invariant: a list[str] name is never passed
or bound where a list[str | None] is wanted, or the callee could store None into the caller's list of str (refused
with that reason); a display of str and None, or of str only, bound to one is one. An item reads as a `str | None`
(narrowed by `is None` / `is not None` as any other); stores, the list methods, `+`, `*`, slices, `list(xs)`, loops and
`len` are the list[str] ones. What reads an item's value has its own runtime function: `in`, `count`, `index` and
`remove` compare as `str | None` `==` does (None equals only None, CPython's identity-or-equality gives the same),
`==` / `!=` likewise, an ordering that reaches a None item raises CPython's `TypeError: '<' not supported between
instances of 'NoneType' and 'str'` (the operator and the two types in the order written), and `repr` prints `None`.
`sep.join(xs)` stays refused (`list[str]` is what join takes), and so does a list[str | None] field.
Tuple fields and method parameters (amendment 2026-11-25, agent proposal, not confirmed): a class field
`p: tuple[int, str]` (elements int, float, bool, str; also named in `__slots__`) is split into one field per element,
`p__0: int` and `p__1: str`, for the same reason (no identity in the accepted subset, so the fields hold what the one
field holds). `o.p` is rewritten by the attribute name alone, so a name is split only when every declaration of it in
the program's classes is a tuple field of one shape (Pyrefly has checked that `o.p` names a declared attribute); any
other tuple field leaves its class refused with the field's type. A field is read through a local name (`o.p`, `self.p`)
wherever a tuple name is accepted (bound, unpacked, passed, returned, compared, searched, sliced with constant bounds,
`len`, printed, indexed by a constant, or by a variable when its elements share a type and the index is a name or a
constant: `TupleIndex` evaluates the index before the elements, and CPython reads the field first, which an index
expression with a call could rebind), and stored by `o.p = value` (every element of the value evaluated first, then
each element field stored). A tuple parameter of a method is split as a module function's, and so is every argument
of a call `o.m(...)`: by the method name alone, so only when every declaration of `m` in the program's classes is a
method with the same parameter types; a tuple parameter of `__init__` likewise through the call `C(...)`. Refused with
the reason: a tuple field used as a value anywhere else (`for v in o.p`), a method whose name is declared differently
elsewhere, a list of tuples field or method parameter. Classes cross the library boundary as opaque handles with no
field accessors, so a split field changes nothing there.
A method declared `-> tuple[...]` returns its elements through out slots as a module function does; `a, b = o.m()`,
`t = o.m()` and `return o.m()` take them, by the method name alone when every class declares `m` with that return.
A module function declared `-> list[tuple[...]]` returns its list of tuples (#443 S2, agent proposal, not
owner-confirmed): the function returns every element list through an out slot, each a new reference to the list
object itself, and the caller binds them to the element lists of its name (`ps = f(...)`), so an alias is the same
list as in CPython (`qs = f(ps)` of a function that returns its parameter makes `qs` and `ps` one list, a change
through either seen through both). `return L`, `return f(...)` and any other list of tuples value (a display, `+`,
`*`, a slice, bound to a hidden name first) are returned; an int element list is in one representation group with
the list the caller binds (`aot/rep.py`, `RETURNED(i)`). The call is bound to a name or returned; any other use
(`print(f(...))`, an operand) is refused as "bind the call's value to a name first", and the library boundary does
not take one (aot/export). A list of tuples parameter of a method or of `__init__` is split as a module function's (#443 S2, agent
proposal, not owner-confirmed): one list parameter per element, by the method name alone when every declaration of
it in the program's classes is a method with the same parameter types (as a tuple parameter), and the call passes the
element lists themselves, so a change in the method is seen by the caller. Still to come in S2a: tuple objects where a
tuple must be one value (a list of tuples field, which needs `list[str]` fields first; dict keys in S2b).

Nested tuples (#443 S2 step A, agent proposal, leader approved 2026-12-03): a tuple element may itself be a fixed
tuple (`tuple[int, tuple[int, str]]`). It has no identity in the accepted subset either, so it is split recursively:
the nested element is a tuple local named as an element (`t__1`), itself split into its leaves (`t__1__0`,
`t__1__1`). Covered: displays, `t[k]` of a nested element (bound, printed, compared, returned), printing and
f-strings, `==` / `<` ... and `in` (leaf by leaf, the two sides of one structure), `a, (b, c) = t`, a nested tuple
parameter (one parameter per leaf) and a function declared to return one (its leaves, in order). Refused with the
reason, never answered differently from CPython: `is` (object identity), a float leaf in a comparison or a search
(aot/identity), and a comparison of two structures that differ.

A list of nested tuples (#443 S2, agent proposal, not owner-confirmed; `list[tuple[int, tuple[int, str]]]`) is split
as a list of tuples is, one element list per leaf in order, so a nested tuple compares, sorts and is searched leaf by
leaf, which is CPython's order and equality for two items of one structure. Covered: displays, `append`, `insert`,
`pop`, `remove`, `reverse`, `L[i] = t`, `+`, slices, `==`, `sort()`, `in` / `count` / `index` with a display of
names or a tuple name, `p = L[i]`, `for a, (b, w) in L`, `for t in L`, printing the list, a parameter and a function
returning one. An item read in place (`print(L[i])`, `L[i][k]`) is refused with "bind it to a name first", and a
float leaf in a sort or a search is refused as for a flat list (aot/identity).

Instances in tuples (#443 S2 step B, agent proposal, leader approved 2026-12-03): an element may be an instance of a
compiled class (`tuple[Box, int]`, `list[tuple[Box, int]]`). The element local (or the element list, a `list[Box]`)
holds a reference to the same object, so `t[0] is b` and a change through the element are as in CPython. Covered:
displays, `t[k]`, unpacking, a tuple parameter, a list of such tuples built, appended to and iterated, and a function
returning such a tuple: the instance element has an out slot of its class pointer that the callee fills with a new
reference (retained; the allocation analysis already counts a `ReturnTuple` value as escaping, so it is never a region
object) and `a, b = f()` moves it into a heap local of that class (an unpack into a region, virtual or borrowed local
is refused). Refused with the reason: printing one (an instance's repr holds its address), and ordering or sorting
one (CPython raises TypeError).

Variable-length tuples (#443 S2 step C, agent proposal, leader approved 2026-12-03): a `tuple[T, ...]` of int, float,
bool or str is never changed, so it is a `list[T]` that nothing changes (`typedpython/vartuples.py`, before the fixed
tuples are split): aliases sharing the list see what aliases of one tuple see. The annotation becomes `list[T]`,
`tuple(xs)` a copy `xs[:]`, a display where such a tuple is wanted a list display, and its text (print, `str`,
`repr`, an f-string field) is `(` + the list's repr without its brackets + `,` for one item + `)`. A slice or a `+` of
such tuples that is not the whole value of an assignment is bound to a hidden name first, only in a statement that
calls nothing else (otherwise the reason asks to bind the call first). Covered: parameters, locals, returns,
`tuple(xs)`, displays, indexing, slices, `+`, `len`, `in`, iteration, `==` / `<` of two such tuples. Refused with the
reason, never answered differently: `is` (object identity), comparing such a tuple with a list (never equal in
CPython), a search for a tuple in a container, a float element in `==` (identity first: aot/identity, as for a list).

**dict and set (S2b).** `dict[K, V]` with K int, str, bool or a tuple of those; V any S2 type. The layout is CPython's
compact dict (an index table of slots and an entry array in insertion order, open addressing with CPython's
perturbation probe), so iteration order is insertion order, as CPython guarantees. The hash function is not CPython's:
the str hash is seeded per process in CPython and so is unobservable (`hash()` stays `aot/identity`), and the int
hash only decides slot positions, never an order the program sees; equality is CPython's (`1 == True`, so a
`dict[int, ...]` keyed by `True` finds `1`, and the stored key keeps the type it was first inserted with, as CPython
keeps the first key object). Operations: `d[k]` (`KeyError: <repr of k>`), `d[k] = v`, `del d[k]`, `in`, `get`
(with default), `setdefault`, `pop` (with default), `keys` / `values` / `items` in loops and comprehensions,
`len`, `update` from a dict, `==`, `print` / `repr`, iteration (`RuntimeError: dictionary changed size during
iteration` exactly where CPython raises it). `set[K]`: `add`, `discard`, `remove` (`KeyError`), `in`, `len`, `|`
`&` `-` `^` into new sets, `==`; iterating a set, or printing it, depends on CPython's hash table and seed, so it is
`aot/set-order` except through `sorted(...)`, as section 4.3 says.

First step of S2b, as implemented (amendment 2026-11-25, agent proposal, not confirmed). The runtime
(`runtime/tp_aot_dict.h`) mirrors Objects/dictobject.c of CPython 3.14 and later rule for rule: the table sizes
(`calculate_log2_keysize` is the smallest power of two of at least `max(minsize, 8)`; 3.13 rounded `minsize | 8`
up, which gives other tables after a copy or an update), the presize of a display, the insertion resize, deleted
entries left in place until a resize compacts them, `popitem` truncating the entry count, `clear`, the clone and
merge paths of `copy` and `update`, and the iterator's two checks with CPython's messages. A test runs thousands of
random operation scripts on the runtime and on CPython's dict and compares what each prints, live iterators
included (`test_aot_dict_runtime.py`). The front end compiles `dict[K, V]` with K int, str or bool and V int, float,
bool, str or `str | None`, as locals, parameters and returns of module functions: displays, `d[k]`, `d[k] = v`,
`del d[k]`, `in` / `not in`, `get` (with a default; without one for str values), `setdefault`, `pop` (with and
without a default), `len`, truth, `update` from a dict, `copy()` and `dict(d)`, `clear()`, `==` / `!=`, `print`,
`str`, `repr` and f-strings, and `for` loops over the dict, `keys()`, `values()` and `items()`. A dict holds its
ints as `tpa_int` (any int; aot/rep.py), so a big int is a key like any other. A display is built as CPython's
bytecode builds it (chunks of 17 pairs; a chunk of at most 15 is presized, a longer one starts empty, later chunks
are merged), so a loop that changes the dict sees CPython's layout. `print` makes the repr of a dict (and of a list)
argument when it writes it, as CPython's print does. Refused with the reason: a value of another type than the
dict's (CPython keeps the object, so a bool in a `dict[str, int]` or an int in a `dict[str, float]` would print
differently), a bool key inserted into a dict of int (a loop would give a bool where the program reads an int; a
bool may look a key up), `==` of dicts of float values (CPython tests identity first: `aot/identity`), and a dict of
other kinds passed where a dict is wanted (dicts are invariant). Dict fields of classes, and dicts as method
parameters and returns, follow (same day): a field read of a dict is held for the operation, as a list field's, and
a class with a dict field is always a heap object. `popitem()` follows: unpacked into two names (`k, v =
d.popitem()`), bound to a tuple, returned from a function declared `-> tuple[K, V]`, or as a statement; it takes the
last entry, truncates the entry count as CPython does, and raises `KeyError: 'popitem(): dictionary is empty'`. A
dict may then be a dict's value (`dict[str, dict[int, int]]`, any depth): `d[k][j] = v`, `d.setdefault(k, {})[j] = v`,
methods and loops of `d[k]`, and an inner dict bound to a name is the same object (aliasing as in CPython). Its type is
a part of the outer type, so it cannot hold the outer dict back: no cycle, and reference counts free it. `d[k] op= v`
reads the dict and the key once, then `d[k]`, then the value, as CPython. A `list[dict[K, V]]` follows: a list of
counted dicts (the runtime's list of owned references), as a local, a parameter, a return and a field; displays (`[]`
where the type is known), `append`, `insert`, `pop`, `extend`, `clear`, `reverse`, `xs[i]` (the dict itself) and
`xs[i] = d`, `xs[i][k] = v`, `len`, `for d in xs` and the repr. Searching one (`in`, `index`, `count`, `remove`) compares
dicts by value with an identity test first, as CPython does (#443 S2, agent proposal, not owner-confirmed: `tpa_dict_list_*` in runtime/tp_aot_dict.h, each pair by identity, then dict_equal); `==` and `!=` of two lists of dicts of the same kinds likewise. Refused with the reason: dicts with float values (aot/identity), and ordering two lists of dicts (CPython's TypeError).

**Instances as dict values (#443 S2b; agent proposal, the leader approved the step on 2026-12-13, not
owner-confirmed).** `dict[K, C]`, C a compiled class and K any key type above. The paragraph "dict and set (S2b)" says
"V any S2 type"; this is the part of it that was not built, and `lru_cache`, the second object-heavy benchmark of
decision D9, needs it (`dict[int, Node]`).

- *Layout.* A value word is the instance's pointer, value kind `TPA_DV_OBJ`, one reference per stored word. The dict
  is a `tpa_dict_obj`: the `tpa_dict` first (so every dict function takes it, and the layout of every other dict is
  unchanged), then the class's retain and release functions, as a `tpa_obj_list` has them, and the function that frees
  the block. A value is never None (`dict[K, C | None]` is refused: `aot/type`).
- *The collector (B4).* The type graph gets the edge `dict[K, C] -> C`. When C is cyclic-capable the dict is a tracked
  object, as a list of C is (`tpa_gc_dict`: the collector's header, then the `tpa_dict_obj`; `traverse` visits the
  live values, `clear` is `tpa_dict_clear`). So `self.table: dict[int, Node]` in a class that a `Node` can reach is a
  cycle the collector finds. A dict of an acyclic class is counted only.
- *Operations.* `{}` where the type is known and displays of instances, `d[k]` (a new reference, never None;
  `KeyError`), `d[k] = v`, `del d[k]`, `k in d`, `d.get(k)` (type `C | None`, as `get` of a dict of str gives `str |
  None`), `d.get(k, default)`, `d.pop(k)` and `d.pop(k, default)`, `d.setdefault(k, default)`, `len`, truth,
  `clear()`, `copy()` / `dict(d)` (a dict of the same sort, tracked when d is), `update` from a dict of the same
  type, `popitem()` (unpacked into two names), and loops over the dict, `keys()`, `values()` and `items()` (the value
  variable is a C local that is never None). A field or method of a value is used through a name (`x = d[k]`, then
  `x.count`) or directly (`d[k].count`, the next paragraph). Locals, parameters, returns, and fields of classes.
- *The hidden temporary of a constructor call* (`d[k] = C(...)`; the value is evaluated before the dict and the key,
  so it is held in a temporary) now records its class. `xs[i] = C(...)` of a list of instances used the same
  temporary and failed with `` `_tp0` has the type obj `` before this step; it compiles now.
- *The order references are released in* is the dict's own (2026-11-25): a replaced value after the new one is stored,
  a deleted value after its key, `clear()` and the last release in entry order.
- *Refused, each with its reason.* `print`, `str`, `repr` and f-strings of the dict or of its `values()` / `items()`
  view (an instance prints its address, `<__main__.C object at 0x...>`, which no two runs share: the refusal a list
  of instances has); `==` / `!=` of two such dicts, `x in d.values()` and `(k, v) in d.items()` when C defines
  `__eq__` (the list search calls `__eq__` through generated helpers; the dict comparison has none yet), and by
  identity otherwise; a class with a finalizer (`aot/del-container-op`, as every container but a list of instances);
  set operators on `items()` (an instance is not a set element); an exception class or a `threading` object as the
  value; `dict[K, C | None]`; a `dict[K, C]` as a parameter or the result of an exported function of a library
  (`aot/export`; inside the library it compiles); a dict of instances as a value of another dict or as an item of a
  list.
- *Threads.* A `dict[K, C]` of an acyclic class may be shared between threads, as a list of instances may (4.4.1):
  every operation runs under the dict's lock, and a value read is retained there. Of a cyclic-capable class it is
  `aot/thread-cycle`, like any instance of one (the collector belongs to one thread). A program in which four threads
  store into, read, pop from and copy one dict runs clean under ThreadSanitizer (2026-12-13, macOS arm64, one run).
- *Tests.* `test_aot_dict_instances.py`.

**A field of an instance that is not a name (#443; agent proposal, not owner-confirmed).** Until 2026-12-13 the AOT
mode read an attribute of a name only: `xs[i].count`, `d[k].count`, `a.b.c` and `make().count` were `aot/attribute`,
a method call on them `aot/call`, and `obj.count += 1` was `aot/assign` even for a name (`self.count += by`). A
program had to bind every intermediate object to a name, which ordinary Python does not do.

- *Read.* `<expr>.field` where `<expr>` is an item of a list of instances, a value of a dict of instances, a field
  that holds an instance, or a call that returns one, to any depth. It is the `FieldGet` a name has, with the
  expression as its object: the verifier and the emitter took any object operand already.
- *Store.* `<expr>.field = v`. CPython evaluates the value, then the object, then stores (`pick(xs, 1).count =
  val(5)` prints `val 5` before `pick 1`): the value is held in a hidden temporary unless it is a name or a constant,
  then the object is lowered.
- *Method call.* `<expr>.m(args)`: the receiver once, before the arguments, held in a hidden temporary that records
  its class.
- *`obj.field op= v`* of an int, float or str field, through a name or an expression: the object once, the field
  read, then `v`, the operation and the store (LOAD_ATTR before the value, STORE_ATTR after). A field of another type
  is refused with the reason (`x = obj.items`, then change `x`).
- *Container fields through a chain* (`r.nodes[1].tags.append(x)`, `r.by_key[2].table["x"] += 2`, `for t in
  r.nodes[1].tags`) are the operations a `name.field` container has: the lookup of a field's declaration follows the
  chain.
- *The class of the expression* is not derived by a second set of rules: the front end lowers the expression, reads
  the class of the result and undoes the lowering (`obj_node_cls`, `snapshot` / `restore`: the hidden temporaries
  and the statements that bind them). The program check (`aot/program.py`) has its own name-to-class inference; it
  follows the same chains (`_infer_expr_class`, `_infer_list_class`, `_infer_dict_class`).
- *An object that may be None is refused* (`aot/optional`): a `C | None` field (`a.next.key`), `d.get(k)` with no
  default, a call of a function declared `-> C | None`. A name can be tested against None first, an expression
  cannot, so the message says to bind it to a name and test. Without this the read would crash where CPython raises
  AttributeError.
- *A class with a finalizer.* A field read or stored through a call result releases the temporary where CPython does
  (the emitter's PR-D1a path for a temporary object: `make("tmp").name` prints `make tmp`, `del tmp 0`, `tmp`). A
  method call or `op=` on a temporary of a class that has or reaches a finalizer needs a hidden temporary whose slot
  order CPython does not define, and is refused with that reason; through a name both compile.
- *An int stored into a float field is refused* (`self.ratio = 2`, `xs[0].ratio = 2`). Before this step the store
  converted the int, and `print(o.ratio)` wrote `2.0` where CPython writes `2`: a float local and a float parameter
  refused the int already, the field did not.
- *Checked (2026-12-13, macOS arm64).* Five programs print what CPython prints, also when built with ASan and UBSan;
  a ring of nodes built and walked through chains leaves `remaining=0` with the default trigger and with
  `-DTPA_GC_STRESS`; four threads reading and writing fields through chains report no ThreadSanitizer warning (one
  run).
- *Tests.* `test_aot_attribute_chains.py`.

**A list of numbers held by a field (#443; agent proposal, not owner-confirmed).** A `list[int]`, `list[float]` or
`list[bool]` is a native array that the front end knows by NAME (4.3.2, S2a): a field of that type could be bound to
a name (`ns = o.nums`) and bound from one, and nothing else. `o.nums[i]`, `len(o.nums)`, `o.nums.append(v)`, `for x
in o.nums` and `print(o.nums)` were refused, and `self.nums = []` or `[key]` reported an internal
`verify/array-escape`.

- *The field's list is held in a hidden list name* wherever a list name is read (`held_field`): a subscript (read,
  store, `op=`, slice), `len`, `sum`, `min`, `max`, `in`, a method, a loop, `print`, `sorted`, an operand of `+` and
  `*`, the argument of `extend`. The hidden name shares the list, as CPython's reference does: nothing is copied,
  and a store through it is a store into the field's list. It is the device a row of a list of lists already uses
  (`held_row`).
- *A list made in place* as the field's value (`self.nums = []`, `[a, b]`, `[0.5] * 2`, `xs[:]`) is bound to a hidden
  list name first, then stored: the verifier allows a list to be made only as the value of a binding to a list name.
- *Order.* The hidden name is bound before its statement, so the field is read at that point. That is CPython's
  order when nothing before the field in the statement can rebind it or be seen to run before it:
  the statement's first operand; or the object is a name or a chain of fields of names (reading it runs no code and
  cannot fail) and the statement's expressions call no program function, method or constructor, and the program has
  no `__eq__` and no `__del__` (code that runs with no call written). A stored value and a searched value are bound
  first (`pick(bs, 0).nums[val(0)] = val(3)` prints `val 3`, `pick 0`, `val 0`). Any other statement is refused with
  the reason and the rewrite (`x = o.nums` in a statement of its own): `print(a.swap(), a.nums)` prints the list
  `swap()` stored in CPython, and would print the old one here.
- *Checked (2026-12-13, macOS arm64).* Two programs covering the uses, aliasing, a field rebound in a method and the
  order print what CPython prints, also with ASan and UBSan; a cyclic pair holding such lists leaves `remaining=0`
  with the default trigger and with `-DTPA_GC_STRESS`; four threads storing into, appending to and measuring the
  list fields of one object report no ThreadSanitizer warning (one run).
- *Tests.* `test_aot_number_list_fields.py`.

**Defaults and keyword arguments (#443; agent proposal, not owner-confirmed).** Until 2026-12-13 a `def` with a
default was `aot/parameters` and every keyword argument of a program function `aot/keyword`. The compiled call is a
direct call with every argument in its parameter's position, so the source is made to say that before any other pass
reads it (`typedpython/aotargs.py`, called where `aotwith.desugar` is: the program check, the front end, the
readiness check): each call of a program function, a constructor or a method is rewritten to positional arguments,
a missing argument filled with the default, and the defaults are removed from the `def`. The program check, the
front end, the verifier and the emitter are unchanged.

- *A default is a constant*: an int, a float, a str, a bytes, a bool, None, or a negative number. CPython evaluates a
  default once, when the `def` runs, and every call that omits the argument gets that one object; for a constant that
  is the same as writing it at the call. `[]`, `{}`, a name or a call is `aot/parameters` (the function is left as
  written and the program check refuses it): one list shared by every call is what writing `[]` at each call would
  not be.
- *A user exception class is left as written* (`aot/exc-init`, `aot/exc-args` as before): `E()` and `E(1)` differ in
  `e.args`, and a keyword is not part of it, so filling a default or moving a keyword would change what `str(e)`
  prints.
- *Order.* CPython evaluates positional arguments left to right, then keyword values in the order they are written;
  the rewritten call evaluates in parameter order. They agree when the keywords are written in parameter order, or
  when of every two values that change places one is a constant. Otherwise `aot/keyword`, with the order to write.
- *A method call needs the receiver's class.* `self.m(...)` inside the class is rewritten by the pass. Any other
  receiver is rewritten where its class is known: the program check and the front end call `aotargs.method_args`
  with the class they inferred. So a class may define `get(self, key, default=7)` beside a real `dict.get(k)`: the
  dict call gains nothing.
- *Calls another pass writes* take the defaults too: the tuple of `Thread(target=f, args=(...))` is completed, and
  the `key(item)` call of `sorted(xs, key=f)` is filled when the front end lowers it.
- *Refused when compiled, where CPython raises TypeError when the call runs*: an unknown keyword, an argument given
  twice, a missing argument. One finding per call.
- *Not built*: keyword-only and positional-only parameters, `*args`, `**kwargs` (the program check refuses them as
  before); keyword arguments of built-in methods beyond the ones each tier lists; a default on a lambda.
- *A library* (`aot-lib`): an exported function's C signature has every parameter; a default is a property of the
  Python calls inside the library. Not run for this step.
- *Checked (2026-12-13, macOS arm64).* Four programs (every form with the order printed, an ordinary inventory
  program, a thread target, a key function) print what CPython prints, the first two also with ASan and UBSan.
- *Tests.* `test_aot_defaults_keywords.py`.

**round() (#443; agent proposal, not owner-confirmed).** Until 2026-12-13 every call of `round` was `aot/builtin`.

- *`round(x)` of a float* is an int: the nearest, a tie to the even one (`round(0.5)` is 0, `round(1.5)` is 2), as
  CPython's `float.__round__` with no digits. NaN is ValueError and an infinity OverflowError, with CPython's texts:
  the conversion `math.floor` uses.
- *`round(x, n)`*, n an int constant from 0 to 30, is a float: CPython writes x with n digits after the point,
  correctly rounded from its exact binary value, and reads the text back. The runtime does the same two steps
  (`tpa_format_f64_fixed`, which an f-string's `{x:.2f}` already uses, then `strtod`), so `round(2.675, 2)` is 2.67
  and `round(1.005, 2)` is 1.0, as in CPython. A NaN, an infinity and a zero come back as they are.
- *`round` of an int* is the int.
- *The IR* is two `MathFunc` members that are never attributes of `math` (`_tp_round`, `_tp_round_n`), so the
  verifier and the emitter treat the first as they treat `math.floor`.
- *A program that defines its own `round`*, or has a local of that name, compiles as before: `round` is not added
  to the names a program may not rebind.
- *Not built*: a negative number of digits (CPython rounds to tens: another algorithm), a computed number of digits,
  `round` of a bool, `ndigits=` as a keyword, `round(x, None)`.
- *Checked (2026-12-13, macOS arm64).* 22 written values at 0 to 30 digits, and 4000 generated values (decimal ties
  as written, exact binary ties, large and small magnitudes) at 0, 1, 2, 3, 7 and 12 digits: the same output as
  CPython 3.15, also when built with ASan and UBSan.
- *Tests.* `test_aot_round.py`.

**min() and max() of instances, by a key (#443; agent proposal, not owner-confirmed).** `min(xs, key=k)` and
`max(xs, key=k)` are the loop they mean (typedpython/comprehensions.py): the key of each item as it is read, the
item kept with its key, replaced by a strictly smaller (larger) key, so the first of equal keys stays. Until
2026-12-13 the loop started from a placeholder of the items' type (0, 0.0, "", False, a tuple of them), and an
instance of a program class has none, so `min(items, key=by_price)` was refused.

- *The best item so far is `C | None`*, None until the first item; `if best is None` is the test that was "no item
  seen yet", and the ValueError of an empty iterable (`min() iterable argument is empty`) is raised on it. The
  target is bound to it after that test, where it is a `C`.
- *Where*: the positions the loop already had: the whole value of an assignment (annotated or not) or of a
  `return`; the iterable a list, a list comprehension or a generator.
- *Refused, with the reason*: a class with a `__del__`, or one whose fields name such a class. The loop keeps the
  best item in a hidden name until the function returns; CPython would run the `__del__` where the program's own
  last name lets go. `default=` with instances, and `min(xs)` with no key (an instance has no order here).
- *Not built* (as before, for every item type): `min(xs, key=k)` as an operand of a larger expression
  (`min(xs, key=k).name`, an argument of `print`) when the key is a lambda.
- *Checked (2026-12-13, macOS arm64).* One program (function and lambda keys of float, int and str, equal keys, a
  generator, a comprehension, a return, an empty iterable) prints what CPython prints, also with ASan and UBSan.
- *Tests.* `test_aot_min_max_key_instances.py`.

A list of instances of a class with a user `__eq__` (#443 S2, agent proposal, not owner-confirmed) is searched (`in`,
`not in`, `index`, `count`, `remove`) and compared (`==`, `!=` of two such lists) as CPython does (Objects/listobject.c,
`PyObject_RichCompareBool(item, x, Py_EQ)`): each pair is identical (`item is x`, equal with no call) or `item.__eq__(x)`
runs, the item the receiver and the searched value the argument, so a print or a store in `__eq__` and an asymmetric
`__eq__` give CPython's calls in CPython's order; the list's length is read at every step, `remove` deletes at the
matched position only while it is still inside the list, and `==` compares the lengths first (no call when they
differ). The only `__eq__` compiled is `def __eq__(self, other: C) -> bool` (`self` and the result annotated as shown,
`other` annotated with its own class, a quoted name allowed): the lowering checks the body returns a bool, and a class
has no base in the AOT mode, so neither the reflected-operand priority of a subclass nor a `NotImplemented` fallback can
apply. The search is not a runtime function: the front end appends to the module, as ordinary source text,
the functions `_tpeq_contains_C`, `_tpeq_index_C`, `_tpeq_count_C`, `_tpeq_remove_C`, `_tpeq_cmp_C` for each such class
(`aot_eq_helpers`, frontend.py) and lowers the search to a call of one, so `__eq__` is a program function every analysis
sees. Refused with the reason: an `__eq__` of any other shape (`other: object`, no annotation, a result that is not
declared and proved `bool`, `NotImplemented`), `a == b` or `a in (a, b)` of the instances themselves (an object
comparison is not a condition), ordering two lists of instances (CPython's TypeError), and every other dunder method.

Tuple
keys follow (`dict[tuple[int, str], V]`, elements int, str or bool): a key tuple is a counted runtime tuple made from
its elements in order (`d[a, b]`, `d[t]`, `t in d`, `get` / `pop` / `setdefault`), with CPython's equality and repr
(`(1, 'a')`, `KeyError: (5, 0)`); a loop or `popitem` binds the key to a tuple name (split into its element locals, as
any tuple) or to one name per element (`for (i, j), v in d.items()`). An element of another type than the key's (a bool
for an int) is refused: the tuple would keep it. `set[T]` follows (T int, str, bool or a tuple of them): a dict whose
values are unused, as a local, a parameter, a return and a field; displays, `set()`, `set(s)`, `add`, `discard`,
`remove` (`KeyError(x)`), `clear`, `copy`, `update`, `in`, `len`, truth, `==`, the subset tests (`<=`, `<`, `>=`, `>`,
`issubset`, `issuperset`, `isdisjoint`) and `|`, `&`, `-`, `^` (and the one-set `union`, `intersection`, `difference`,
`symmetric_difference`). What depends on the order of a set (a loop over one, its repr, `pop()`) follows CPython's set
table, which this one is not: refused as aot/set-order. The view objects follow where they are used at once:
`len(d.keys())`, `x in d.keys()`, `v in d.values()`, `(k, v) in d.items()` (CPython's dictitems_contains; float values
refused, aot/identity) and the repr `dict_keys([...])` / `dict_values([...])` / `dict_items([...])`, made when print
writes it. A view may then be bound to a name (`ks = d.keys()`, and `values()`, `items()`; agent proposal, not
confirmed): the name holds the dict itself (a counted reference, `ir.DictView`), so the view shows the dict as it is
when it is used and keeps that dict when the dict's name is bound again, as CPython's view object does. A view name is
used as the views above are, and by a `for` loop (CPython's dict iterator, so a dict that changes size raises), its
truth (`if ks`, `not ks`, `bool(ks)`), and binding it to another view name of the same view and kinds. Anything else of
a view name (subscript, a dict method, putting it in a list or a dict; what the next paragraph leaves out of the set
operators, comparisons, `list()` and `dict()`) is refused naming the view. A view is also passed to a function and returned from one (agent proposal, not
confirmed): the parameter or result is annotated `KeysView[K]`, `ValuesView[V]` or `ItemsView[K, V]`, imported by
`from collections.abc import KeysView, ValuesView, ItemsView` (the one `from` import of an AOT program, for annotations
only), and it holds the view's dict as a view name does; a view of a dict made in the callee keeps that dict alive. A
KeysView does not name the values of its dict, nor a ValuesView its keys, and the view reads only its half, so a
`KeysView[str]` parameter takes the keys of a `dict[str, int]` and of a `dict[str, float]` alike (`ir.view_match`).
The argument is a view of that half (`d.keys()`, a view name, a call of a function returning one); a dict or another
view is refused naming both views. A call returning a view is used as a view is (a `for` loop, len(), `in`, its truth,
the repr, binding it to a view name, passing it on). A method returns a view the same way (`def names(self) ->
KeysView[str]: return self.items.keys()`, called as `obj.names()` on a local of the class, the call method_call
makes directly); a view does not cross the library boundary (aot/export).

What a dict view has beyond that (agent proposal, not owner-confirmed; #443 S2, `test_aot_dict_view_ops.py`), each
with CPython's result. `x = list(d.keys())`, `list(d.values())`, `list(d.items())` (the whole value of an assignment or
a return, written on the view call: the loop `[v for v in d.keys()]` it means, typedpython/comprehensions.py, so
`sorted(d.keys())` and `sorted(d.values())` take the same place; `sorted(d.items())` sorts tuples and stays refused).
`dict(d.items())` (also of an items view name) is a copy of `d` (`ir.DictCopy`, its order and its values as they are);
`dict(d.keys())` and `dict(d.values())` stay refused. A keys() view (`d.keys()`, a keys view name) is an operand of
`|`, `&`, `-`, `^` and of `==`, `!=`, `<=`, `<`, `>=`, `>` with another keys() view or a set of the same key type:
the view is the set of its dict's keys (`ir.DictKeys`, `tpa_set_from_keys`), taken where the operand is read, and the
result of an operator is a new set (as CPython's). CPython reads the dict when the operator runs, after both operands,
so an operand with a call in it (other than `x.keys()` of a name and `set()`) is refused; so is a key type that is not
the other operand's (an AOT set is of one type). `==` of a keys() view and a dict is False in CPython both ways and is
refused (it is not a set). `d.items() == e.items()` / `!=` of two dicts of the same kinds is the comparison of the
dicts (CPython tests each pair as dict_equal does; float values refused, aot/identity). An items() view (`d.items()`, an
items view name) is an operand of the same operators with another items() view or a set of tuples of the same
(key, value) types: the view is the set of its dict's `(key, value)` tuples (`ir.DictItems`, `tpa_set_from_items`),
taken where the operand is read, with the same call and type rules as a keys() view; a keys() view and an items() view
in one operator is refused. An items view is a set of tuples only where a tuple can hold and hash it as CPython does:
int, str and bool keys and values; float values (aot/identity), dict values (unhashable, a TypeError in CPython), `str |
None` and bytes values or keys and tuple keys stay refused. Still refused: a values() view in
a set operator or a comparison (CPython compares it by identity), `list()` of a view in an expression or of a view name, `sorted(d.items())`, `dict()` of keys() or values(). In a library an export may bind views of its dict
parameter: a view name is only read, so it is no write (aot/library-dict-write). `set(xs)` of a list[str] or list[int] name and `set([a, b])`
follow too. A dict crosses the library boundary as `dict[int, int]`, `dict[int, float]` and `dict[int, bool]` (8.1 to
8.3, ABI version 3): the library only reads a dict parameter of an export (aot/library-dict-write otherwise, through
the callees it is passed to), so one handle may be shared by threads without the per-dict lock of tier T. What S2b
listed is in place (agent proposal, not confirmed).

**S2c.** List, dict and set comprehensions (a hidden local per comprehension variable, Python 3 scoping, the
accumulator built in place). First step in (agent proposal, not confirmed): a comprehension that is the whole value
of an assignment to a name or of a `return` is rewritten into the loop it means before lowering
(typedpython/comprehensions.py). Each variable becomes a hidden local typed by Pyrefly at a probe (a
`[(x, y,) for x in xs for y in ys]` put before the statement in the copy Pyrefly types, the clauses without their
conditions, so a variable has its declared type). The accumulator is hidden and typed as its target, so the target is
bound once the comprehension is complete and `xs = [x + 1 for x in xs]` iterates the old list. The first iterable is
evaluated first, and a dict comprehension's key before its value (through a temporary of the key type). A
comprehension anywhere else (an operand, an argument) is refused as "bind it to a name first", and so are `:=` and a
comprehension, generator or lambda inside one. (#695: `sorted()` and the other reducer calls in the header of a `for`,
and a comprehension that is its whole iterable, are bound to a hidden name for the program. `sorted()` of tuples of
int, str and bool needs no key; of a dict's `items()` the dict's key decides, since no two are equal, so any value
type is taken. `sorted(s)` of a set visits the set only to build the list it then sorts, so the order of CPython's set
table is not seen; with a key, which can tie, it is still aot/set-order.) Second step in (agent proposal, not confirmed): `enumerate` and
`zip` as the iterable of a `for` loop or of a comprehension clause (typedpython/loops.py), each unpacked into names.
`for i, x in enumerate(it, start)` takes any iterable a loop takes and an int constant start; it is the loop over
`it` with a hidden counter bound to `i` before the body, so a `continue` counts and `i` keeps its last value after
the loop. `for a, b in zip(xs, ys)` takes lists or strs: a name, a str constant, or (2026-11-29, agent proposal, not owner-confirmed) any expression whose value is a list or a str, which, like a name the loop rebinds, is held in a hidden local bound before the loop, left to right, as CPython evaluates zip()'s arguments and keeps the objects (an operand holding a comprehension is refused: bind it to a name first);
it reads each by index while the index is below every length, the lengths read at each step left to right, so a
list that grows in the loop is seen growing as CPython's list iterator sees it. zip's names are typed as the
elements of the operands, from the type Pyrefly gives each operand in the `for` header. A dict or a set operand
is refused (zip reads by index), and so are `strict=`, a single name as the target, and enumerate or zip anywhere
else. `for x in reversed(xs)` (also inside enumerate()) takes the same operands and reads from the end, the index
checked against the length at every step as CPython's reversed list iterator checks it: a list that shrinks in the
loop ends it early, one that grows is not seen growing. A range object held in a name (`r = range(a, b, STEP)`,
typedpython/ranges.py) is its start and stop in hidden int locals, its length computed once per binding, and its
constant step; a `for` loop over it (also in a comprehension or an enumerate()), len(), `in`, its truth and its
repr (print, str, repr, an f-string) are rewritten into what CPython computes. A step that is not an int
constant, a step of 0 (CPython's ValueError at run time, refused at compile time here), a name bound to a range
and to anything else, and any other use (returning, slicing, list()) are refused. A parameter annotated `range` of a program function (not a library export) takes a range object (2026-11-29, agent proposal, not owner-confirmed): the call passes its start, stop and step (a name bound to a range, a range parameter, or `range(...)` of names and constants with a constant step), the callee computes the length at entry, and its uses are those of a range local with a step that is not a constant (a `for` loop becomes a counted loop, `in` divides by the step). `r[i]` is start + position * step, the position from ir.RangeIndex (a negative i counts from the end; outside, CPython's IndexError("range object index out of range"); a length outside 64 bits takes the big-int path) (2026-11-29, agent proposal, not owner-confirmed). A range (a name bound to one, or `range(...)` itself, held in a hidden name) is an operand of zip() and reversed() (2026-11-29, agent proposal, not owner-confirmed): the read at position k is start + k * step.
`sum(it[, start])`, `any(it)` and `all(it)` bound to a name or returned are the loop each means over any iterable a
`for` loop takes (typedpython/comprehensions.py): an int sum adds as CPython's int path does; a float sum takes a
float constant start (with the default int start an empty sum is the int 0, which a float cannot hold) and adds
with CPython's compensated summation (Neumaier, `cs_add` / `cs_to_double` in Python/bltinmodule.c), so
`sum([0.1] * 10, 0.0) == 1.0` as in CPython; any() and all() stop at the first true or false item; `min(it)` and `max(it)` keep the first item and replace it by
one that compares strictly smaller (larger), as CPython's `min_max` does (a NaN first stays), and of an empty
iterable raise CPython's `ValueError: min() iterable argument is empty` (an `ir.Raise` statement, made only by
this rewrite: a `raise` of the program stays refused); with `default=d` an empty iterable gives `d` instead (agent
proposal, not confirmed; `d` a constant or a name of the items' type, since the loop reads it before the iterable);
with `key=k` each item's key is computed as the item is read, and the item kept with its key is replaced by one whose
key compares strictly smaller (larger), as `min_max` does (agent proposal, not confirmed; items of int, float, str,
bool or tuples of them, keys of those types). A generator expression as the argument of such a call is
the loop it means (leader, 2026-11-28: "accept them as the argument of sum/any/all/min/max/sorted, rewritten into the
loop, as long as Python semantics (laziness, short-circuit for any/all) are preserved"): its first iterable is
evaluated first, each item is computed when the call would take it, so any() and all() stop computing at the first
true (false) item; a generator anywhere else stays refused (section 4). `sum(it, start)` with a start that is not a
constant or a name is refused unless the iterable is a name, since the loop reads the start first and CPython the
iterable first (a defect found here, for every iterable). Then `zip` and `reversed` of other iterables, range
objects passed and indexed, in `for` loops and comprehensions. `sorted(it, key=k)` and `xs.sort(key=k)` are in
(agent proposal, not confirmed): `k` is the name of a function or a lambda of one parameter, inlined where the key
is applied (its body binds nothing and makes no function). As `list_sort_impl` does, `reverse` is evaluated first,
then every key, left to right, into a hidden list (a key that raises stops the sort before any item moved), then
CPython's listsort orders (key, position) pairs by key only (`TPA__DEF_KEYSORT`, the same `TPA__DEF_SORT`, so the
pairs move as CPython moves its keys and values together) and each list is moved by the positions (one list, or
every element list of a list of tuples). Keys are int (raw or big), float or str, or (sorted() and list.sort() only) a tuple of int and str elements: the hidden list of keys is then a list of tuples, its element lists are the sort's columns, and `tpa_tuple_keysort` compares them as CPython compares tuples, the first column whose items differ deciding (agent proposal, not owner-confirmed). A list of tuples of int and str is sorted without a key too (`ps.sort()`, `ps.sort(reverse=r)`): its keys are copies of its element lists, compared as tuples, `reverse` evaluated first; a float element is refused (NaN) (agent proposal, not owner-confirmed). A float element is refused (NaN is not equal to itself, which tuple comparison's equality step depends on), and so is a tuple key of min() / max(). While
CPython computes the keys of `xs.sort` the list is empty, so a key that reaches `xs` sees `[]`: `xs.sort(key=k)` is
refused unless its items are int, float, str, bool, bytes, `str | None` or tuples of them and every name the key
reads that the function binds holds one of those (sort a copy with sorted() otherwise). Without a key it is in (agent proposal, not confirmed): `xs.sort(reverse=r)` of a list of int,
float or str, and `sorted(it, reverse=r)` bound to a name or returned (the list built by the loop, then sorted),
are CPython's own algorithm (timsort, `listsort` in Objects/listobject.c of 3.15.0rc1, the embedded version, ported
as it is in tp_aot.h as `TPA__DEF_SORT`; 3.15 takes a minrun per run, `minrun_next`, where 3.14 took one for the
list, which orders NaN differently), so the order of equal and of unordered elements (NaN) is CPython's, not
merely some stable order. A fuzz of the port against CPython 3.15.0rc1's sorted() over lists of floats with NaN
(lengths 0 to 3000) found no difference. `bytes` is in (agent proposal, not confirmed): `Type.BYTES`, an immutable
byte array held as a `tpa_str` of kind 1 whose code points are the bytes, so ownership, `+`, `*`, slicing,
comparison (by unsigned byte), `in` of a bytes and `len` are the str nodes and functions (a bytes literal is the
static Latin-1 str literal of the same bytes); a local, a parameter or a return value. Literals,
`s.encode()` / `encode("utf-8")` (strict: a surrogate raises CPython's UnicodeEncodeError, its range the run of
surrogates), `b.decode()` / `decode("utf-8")` (strict UTF-8, a port of stringlib's `utf8_decode` of 3.15.0rc1:
CPython's UnicodeDecodeError with its reason, invalid start byte, invalid continuation byte or unexpected end of
data, and its range), indexing (an int; `IndexError: index out of range`), `int in b` (`ValueError: byte must be in
range(0, 256)`), iteration (ints: the bytes held, an index loop), truth, `print` / `str` / `repr` / an f-string field
(`b'...'`, PyBytes_Repr's smart quotes and escapes), `bytes()`, `bytes(n)` (`ValueError: negative count`),
`bytes(xs)` of a list[int] and `bytes([...])` (`ValueError: bytes must be in range(0, 256)`). A fuzz of the C
decoder, encoder and repr against CPython 3.15.0rc1 (60,004 byte strings of up to 8 bytes) found no difference.
A list of bytes (#443 S2, agent proposal, not owner-confirmed) is `Type.BYTES_LIST`, a `tpa_str_list` whose items are kind-1 `tpa_str`: displays, `append`, indexing, slices, `sort()` (code point order, which is the bytes' order), `in` / `count` / `index`, `==` of two lists of bytes, iteration, a parameter and a result of a program function, and printing (`tpa_bytes_list_repr`, each item `b'...'`). Mixing it with a list of str (`==`, `in`, `str.join`) and the library boundary are refused with the reason.
A class field annotated `bytes` (#443 S2, agent proposal, not owner-confirmed) is an owned reference, as a str field is (acyclic: a bytes holds nothing); it is read, stored and released as a str field.
A dict or set with bytes keys or values (#443 S2, agent proposal, not owner-confirmed) holds them as it holds strs (`TPA_DK_STR` / `TPA_DV_STR`: a kind-1 `tpa_str` hashes and compares the same way); the flag `TPA_D_BYTES` given to `tpa_dict_new` marks them (`kbytes` / `vbytes`, in the bytes the `int16_t` kinds used, so the layout's size is unchanged) and only the repr reads it (`b'...'`, also in a KeyError). Looking a bytes dict up with a str, comparing it with a dict of str, and a bytes element of a tuple key are refused with the reason.
Refused, each with its reason: a bytes in a tuple key or across the library boundary, `bytes ==
str` (never equal in CPython), an encoding other than utf-8, `errors=`, the other bytes methods, `bytes(s, enc)`
and `%` formatting.

**Tests.** `test_aot_tier_s2a.py`, `_s2b.py`, `_s2c.py`: differential over generated cases (random operation
sequences on lists and dicts checked against the reference, every error message), aliasing (two names of one list,
a list in a class field, a list in a list), the in-loop mutation rules, the cycle collector on list cycles under
`TPA_GC_STRESS`, LeakSanitizer on everything, the library ABI v2 fixture, and a timsort mutant (one changed
`MIN_GALLOP` must change the order of a NaN-holding list).

#### 4.3.3 Tier S step 3 (PR-S3a to S3d): exceptions, `sys.exit` as `SystemExit`

Design for PR-S3 (agent proposal, written 2026-12-05; **not owner-confirmed**, leader review pending). Tier S3 is in
1.0 (owner, 2026-11-21 21:55). Facts about develop at 6d8745d3, read from the code:

- Runtime failures already work: every generated function returns 0 or -1 with `tpa_exc{kind, msg[1024]}`
  (thread-local, `runtime/tp_aot.h`), `FAIL` is `{ rc = -1; goto tp_cleanup; }`, and the one cleanup point per function
  releases every owned local. The ten kinds (`TPA_ZeroDivisionError` .. `TPA_UnicodeDecodeError`) are flat, with no
  hierarchy. `ir.Raise(kind, message)` exists only for the errors a rewrite of a builtin makes (`min([])`); a `raise`,
  `try` or `assert` of the program is refused by the front end (`aot/program.py` names them, `frontend.py` lines 364 to 366).
- An uncaught failure at the entry calls `tpa_report_uncaught()`: flush stdout, write `Class: message` (or `Class` for an
  empty message) and a newline to stderr, exit status 1. No traceback lines, as owner decision D4. The tests of every
  tier compare the exit status and the **last line** of stderr with CPython's (`_last()` in `test_aot_tier_s1.py` and
  the others); none compares the full stderr of a failing program.
- `sys.exit(n)` is `ir.SysExit` and a direct call of `tpa_exit_i64(n)` (status `n & 0xff`) after the exit hook
  (cycle collection) and `fflush`; it accepts an int, a bool or None only, and is refused in `aot-lib`. It runs no
  `finally` block and cannot be caught, which is correct only while the program has neither.

**The subset.**

- `raise`: `raise C(msg)`, `raise C()`, `raise C` and `raise e` where `C` is a built-in exception class of the table
  below or a user class, and `e` is a local, parameter or result of exception type. The argument list of a built-in is
  zero arguments or one `str` (so `str(e)` is that string, or `''`, and `e.args` is `(msg,)` or `()`); `KeyError(x)`
  takes one `int`, `str`, `bool` or fixed tuple of those (its `str` is the `repr`, as CPython). Any other argument type is
  the compile error `aot/exc-args`. `raise` of anything that is not an exception instance is `TypeError` in CPython;
  the verifier knows the static type, so it is a compile error here (`aot/exc-type`).
- User exception classes: `class E(B):` with `B` one of `Exception`, `ArithmeticError`, `LookupError`, `ValueError`,
  `TypeError`, `RuntimeError`, `AssertionError`, `IndexError`, `ZeroDivisionError`, `OverflowError`, or another user
  exception class (single inheritance only; the class id of section 4.2). Fields typed `int`, `float`, `bool`, `str`
  or `str | None`, set in `__init__` (which may call `super().__init__(msg)`), plain methods. Refused: a field of
  class or container type (keeps every exception acyclic and out of regions, section 6.3.2 R4), overriding `__str__`,
  `__repr__` or any inherited method other than `__init__` (`aot/exc-override`; a later step may allow `__str__`), a
  base of `KeyError`, `SystemExit`, `BaseException`, `KeyboardInterrupt`, `StopIteration`, `OSError` and the `Unicode*`
  family (their `str` and `args` rules differ; `aot/exc-base`), multiple inheritance, a metaclass.
- CPython subtlety kept exactly: `BaseException.__new__` records `args` from the arguments of the **call**, whether or
  not the user's `__init__` passes them on. `class E(Exception): def __init__(self, code: int): self.code = code` then
  `str(E(3))` is `'3'` and `str(E(3, 'a'))` would be `"(3, 'a')"` (a TypeError from `__init__` first, here). So the text
  of `str(e)` is computed at the construction site from the static types of the call arguments: no argument `''`, one
  argument `str(arg)` (the `repr` for `KeyError`), more than one the `repr` of their tuple.
- `try` / `except` / `else` / `finally`, any nesting, in any function, with `return`, `break` and `continue` inside
  any part. `except C:`, `except C as e:`, `except (C1, C2) as e:` (every class named, no expression computing the
  class). Handlers are tested in order, first match wins, as CPython. The name `e` is bound to the exception and is
  **unbound at the end of the handler** (CPython does `del e`); a read of `e` after the handler, or any rebinding of a
  name `e` that existed before, is `aot/exc-name`.
- Bare `raise` inside a handler (re-raises the exception being handled), `raise X from Y` and `raise X from None`: the
  cause expression is evaluated and released and `__cause__`, `__context__`, `__suppress_context__` are not
  readable (`aot/exc-chain`); they change only the traceback lines D4 already drops. A bare `raise` outside a handler is
  CPython's `RuntimeError: No active exception to reraise`, a compile error here (`aot/exc-reraise`).
- `assert cond` and `assert cond, msg` (`msg` of type `str`, `int`, `float`, `bool`: `AssertionError(str(msg))`,
  evaluated only when `cond` is false; no `-O`, the test is always on). `assert x is not None` becomes a narrowing
  (the open item S2a left for S3).
- The class table the compiler knows (ids below): `BaseException` (root, never caught: below), `Exception`,
  `ArithmeticError` > `ZeroDivisionError`, `OverflowError`; `LookupError` > `IndexError`, `KeyError`; `ValueError` >
  `UnicodeError` > `UnicodeEncodeError`, `UnicodeDecodeError`; `TypeError`; `RuntimeError`; `AssertionError`;
  `MemoryError`; `SystemExit`. A runtime operation raises the class and message it raises today, so `except
  LookupError` catches the `IndexError` of `s[9]` and the `KeyError` of `d[k]`, `except ArithmeticError` the
  `ZeroDivisionError` and `OverflowError`, and `except Exception` every one of them but `SystemExit`.
- `str(e)`, `repr(e)` (`ValueError('x')`, `E('x')`), `f"{e}"`, `type(e).__name__`, `e.field` of the class the handler
  names (the static class: a tuple of classes gives the common base, and a field of a subclass is a compile error);
  `isinstance(e, C)` for exception classes. `e.args` only as `tuple[str]` when every construction site of the class
  passes at most one `str` (decided by the closed world; otherwise `aot/exc-args`). Not accepted: `__traceback__`,
  `with_traceback`, `add_note` / `__notes__`, `e.__class__` assignment, `sys.exc_info`, `traceback`, `warnings`.
- `with`: refused (`aot/with`, as the other statements of section 4.3). There are no context managers in the provided
  library, and a user one needs `__enter__` / `__exit__` plus the suppression rule; a later step may add them on top
  of this design (it did: PR-S3e, section 4.3.4).
- Refused because the program could observe what AOT does not do (principle 1): a bare `except:` and `except
  BaseException` (they also catch `KeyboardInterrupt`, which AOT never raises, D4 and section 7: `aot/exc-base`),
  `except RecursionError` (recursion runs to the C stack limit, D4: `aot/exc-recursion`), `except SystemExit` (v1,
  `aot/exc-systemexit`; its `.code` is a union type), `except*` / `ExceptionGroup`, and an exception instance used as a dict key or set element (identity hash).

**`sys.exit` as `SystemExit`.** CPython's `sys.exit(arg)` raises `SystemExit(arg)`, so `finally` blocks run and
destructors run during the unwind. The lowering depends on the whole program, which the closed world gives:

1. A program with no `finally` anywhere and no handler that can catch `SystemExit` (none can, `except SystemExit`,
   bare and `BaseException` being refused) keeps the direct `tpa_exit_*` call: the generated C is unchanged, and so is
   every existing exit test.
2. A program with a `finally` lowers every `sys.exit` (and `raise SystemExit(...)`) as `tpa_raise(TPA_SystemExit, ...)`
   plus a normal `FAIL` with the code kept in the record. It unwinds through the `finally` blocks and cleanup points
   (so a `__del__` runs exactly when CPython runs it), and the entry function turns it into the status instead of an
   error line, as `Py_RunMain` does.

The status rules, each in a differential test: `None` or no argument 0; an `int` (and `bool`) the process status, with
CPython's `exit()` semantics (low 8 bits on POSIX, the full 32-bit `int` on Windows: the current `code & 0xff` must be
checked there, an open item for the Windows job); a `str` is printed to stderr with a newline and the status is 1
(`sys.exit("msg")`, a new accepted argument type; any other argument type `aot/exc-type`); `raise SystemExit` and
`raise SystemExit(n)` equal `sys.exit`. In a library (`aot-lib`) both stay refused (`aot/library-exit`, as today). An
unwind caused by `SystemExit` runs the same exit hook and `fflush` calls as today before `exit()`. `KeyboardInterrupt`
stays as section 7 and D4 say: not catchable, death by SIGINT.

**The uncaught exception: what is printed (the decision the owner has partly made already).** CPython prints
`Traceback (most recent call last):`, one `  File "...", line N, in f` line and the source line per frame, then
`Class: message`, and for a chained exception two more blocks with "The above exception was the direct cause" or
"During handling ... another exception occurred". Options:

- **(A) Final line only (recommended; this is decision D4 and what `tpa_report_uncaught` does today).** Standard
  error is `Class: message\n` (`Class\n` when the message is empty), exit status 1. Class naming is CPython's:
  a built-in without module, a class defined in the entry module without module (`__main__` is not printed), a class of
  another project module as `module.Class`. A message with a lone surrogate or non-ASCII text is written
  with `backslashreplace` (section 4.3.1). Justification: the owner answered the exact question on 2026-11-16 (D4 (1)):
  "the traceback lines of an uncaught exception" are an accepted difference, "the final `Class: message` line and the
  exit status are kept"; section 6.3.2 already relies on it (no traceback frames, so nothing keeps a region pointer
  alive). Standard output and the exit status are identical to CPython's, which is what the principle of section 2
  names and what every test compares. The only observer of the dropped lines is a parent process reading the whole
  stderr.
- (B) Also print the first line `Traceback (most recent call last):` before the final line. Cheap, but a header with no
  frame lines is a worse lie than no header (a parser sees an empty traceback), and D4 does not ask for it. Not
  recommended.
- (C) Full tracebacks: a static table of (function, file, line, source text) per call site and a frame list in the
  record. Needs the source text in the binary, a per-call-site line push on every status check (a cost on the hot
  path the benchmarks measure), the inlined and regioned functions to report as separate frames, and CPython 3.13+
  traceback details (the `~~~^^^` caret lines, which depend on the AST column ranges). It contradicts the size goal of the
  mode and D4's decision. Only if the owner withdraws D4(1).

Recommendation (A), with no new owner decision needed; the open question is only whether the owner reads D4(1) to cover
the chained-exception text too (it is a traceback line by line; this note assumes yes). The tests keep comparing the
last line, as every tier does.

**Runtime representation.**

- *Class ids.* Every exception class gets a dense id by a pre-order walk of the class tree (parents first, children
  in definition order), so a class and all its subclasses are the contiguous range `[id, id + subtree_size)`. `except
  C` is `tpa_exc.cls - C_id < C_size` (one unsigned subtraction and compare, no table, no loop), a tuple of classes is
  the same test per member. Only the classes a program names or raises are emitted (principle 4); the ten kinds of
  `tp_aot.h` change from flat ints to the built-in part of that numbering, with the same `tpa_exc_name` text (the
  library reads the name, never the number, so ABI v2 is unchanged).
- *The record.* `tpa_exc` (thread-local) becomes `{ int32 kind; char msg[1024]; tpa_exc_obj *obj; }`. A runtime
  operation keeps writing `kind` and `msg` through `tpa_raise` (no allocation, no change to the hundred raise sites,
  the failure path stays cheap). A **program** `raise` stores the exception instance in `obj` (owned reference) and sets
  `kind` to its class id. Materialisation is lazy: when a handler binds `as e`, or a bare `raise`, `raise e` or a
  `finally` must hold the exception while other code runs, the record is converted to an object by `tpa_exc_take()`
  (builds `tpa_exc_obj` from `kind` and `msg`, clears the record, moves ownership out). `except C:` with no `as` never
  allocates.
- *The object.* An exception instance is an ordinary tier O heap-reference-counted class instance
  (`tpa_rc_t rc; int32 cls;` then the base fields `tpa_str *text`, then the user fields), with the O1 rules (retain,
  release, `__del__` refused on exception classes) and the generated per-class destructor releasing `text` and `str`
  fields. It is acyclic by the field rule above, so it is never tracked by the collector and never a region or virtual
  object (the allocation classifier reports `heap-rc (exception)`); a failure to allocate it is the preallocated
  immortal `MemoryError` object, so raising under memory exhaustion cannot itself fail. `text` is `str(e)` computed at the construction site
  (rule above), so the final line and `str(e)` read one field. A long message is not truncated for a program raise
  (the `msg[1024]` buffer is only the runtime's fast path, whose messages are bounded as today).
- *Ownership.* The record owns at most one exception. `raise` moves the new reference in (an exception already
  pending is released first: a raise inside a handler replaces it, CPython keeps it only as `__context__`, which is
  unreadable here). `tpa_exc_take()` moves it out into the handler's `e` slot, a local of the function like any
  owned local, released at the handler's end on every path (fall through, `break`, `continue`, `return`, a new raise)
  and at `tp_cleanup`. The thread-local record never holds a pointer into a region (section 6.3.2): a region
  object is never a field of an exception.
- *Threads.* The record is per thread, as today; an exception that ends a worker is T1's concern (below). A
  `parallel=True` worker keeps today's rule: it touches no exception object.

**Codegen.**

- A `try` body is a lexically known set of failing operations. Inside it `self.fail()` returns
  `{ rc = -1; goto tp_catch_N; }` instead of `FAIL`; outside nothing changes (a function with no `try` generates the C it
  generated before, the guard every earlier tier used). The handler label, entered with the record set, runs
  `tpa_exc_take()` only if some handler binds `as`, then the tests in order; no match falls to the enclosing
  construct's label (the next outer `try`, or `tp_cleanup`, the status still -1), so a handler that does not match
  re-raises with no extra work.
- Named owned locals need nothing: they are released only at `tp_cleanup`, which is the existing design, so a jump
  from the middle of the body to a handler cannot leak or double-free them. The place that needs care is a **temporary**:
  today a failing operation jumps to cleanup, where every temporary is released; after S3 the function goes on running, so
  a temporary live at the failing operation must be released and cleared at handler entry (the emitter already knows
  each statement's temporaries) or the next write leaks it. Step S3b's test is LeakSanitizer with a failure injected at
  every status check of a corpus (`TPA_FAIL_AT=n`, tests only), the same technique `TPA_GC_STRESS` uses for collection
  points.
- `finally` is emitted **once**, not copied to each exit. Every way into it records why in a local `int tp_fin_k`:
  0 fall through, 1 exception pending (the exception object moved into a local `tp_fin_exc`, so the finally body may
  raise, catch and call freely with the thread-local record free), 2 `return` (the value kept in a local `tp_fin_ret`),
  3 `break`, 4 `continue` (one id per enclosing loop level). After the body a `switch` resumes the pending action. A
  `return`, `break`, `continue` or `raise` inside the `finally` body replaces the pending action, and the pending
  exception or return value is released: CPython's rule (a `return` in `finally` swallows the exception), differential-tested.
  `try`/`except`/`finally` is lowered as `try { try/except } finally` as CPython does, and an `else` clause runs only on
  fall through of the body, outside the handlers' coverage (an exception in `else` is not caught by that `try`'s handlers).
- Loops: `break` / `continue` out of a `try` body with a `finally` goes through the finally with the action code; with no
  `finally` it is the plain `goto`. `return` in a `try` body with a `finally` stores the value and jumps to the `finally`.
- `else` on a loop (#443, order approved by the leader 2026-12-23; `typedpython/loopelse.py`, the first pass on the tree): a
  hidden bool is set at each `break` of the loop, and the `else` is an `if not` after it. With a `break` inside a `finally`
  or `with`, the flag is cleared where the `break` was stopped (an `except` around, a `continue`). The verifier knows which
  names each value of the flag has assigned, so `for ...: r = x; break` with `else: return` leaves `r` assigned. The
  extension mode still leaves such a function interpreted.
- `assert` is `if (!cond) { raise AssertionError(msg) }` through the same `raise` path.
- Deopt, regions, guards: none involved. AOT has no deopt; a region-owning function frees its region once at `tp_cleanup`,
  which every exit, including a handled exception that continues the function, reaches exactly once (the rule of
  section 6.3.2 is unchanged; an exception handled **inside** the region's scope leaves the region alive, as CPython
  would leave the objects alive).
- Overflow and the `TP_CHECK_PROVEN` abort are not exceptions of the program (a wrong proof is a compiler bug) and stay
  as they are; the int promotions of section 5 raise `OverflowError` only where CPython does.
- Library build: an uncaught exception in an exported function is recorded and returned as -1 as today, whatever
  the `try`s inside it; the class name in `last_error` is the exception's CPython-style name (`E`, `mod.E`). Exception
  objects never cross the boundary (the Kotlin wrapper gets the name and text only, section 8.2), `raise SystemExit` and
  `sys.exit` stay refused, and an exception class in an exported signature is `aot/library-type`. An exported function whose
  caller catches the Kotlin exception sees what it saw before S3.

**What is not in S3, and what follows it.** `__del__` and "Exception ignored in" (acyclic `__del__`, step after S3):
a failure inside `__del__` is not propagated; CPython writes `Exception ignored in: <function C.__del__ at 0x...>`
plus a traceback to stderr and goes on. The first line holds an address, which no AOT binary can reproduce, so that
PR needs its own stderr rule (its own owner decision); S3 refuses `__del__` on exception classes so it does not
arise here. T1 (`threading`): an exception that ends a thread prints `Exception in thread Thread-1
(f):` plus a traceback and the process goes on with status 0 unless the main thread fails. Both reuse this record
and class table; both are separate designs.

**Tests (PR-S3, `test_aot_tier_s3.py`, `_s3b.py`, `_s3c.py`, `_s3d.py`).** The pattern of every tier: a corpus of programs run
under CPython 3.15t and as AOT binaries, comparing stdout bytes, exit status and the last stderr line (and, for
programs that catch everything, the full stdout); red first (every program refused with the `aot/exc-*` finding named
in the test); each refusal has its own test (finding code and line); leaks under LeakSanitizer and use after free
under ASan on every program; the failure-injection run above.

**Order (each step one PR, red tests first).**

- **S3a, `test_aot_tier_s3.py`: raise, uncaught, class table, `sys.exit`.** Hierarchy and numbering (the ten kinds
  renumbered, `tpa_exc_name` unchanged, library tests unchanged), `raise C(msg)` / `raise C()` of the built-in
  classes, `assert` and its narrowing, the final-line rules (empty message, class qualification, backslashreplace), the
  uncaught `raise` at the entry, `sys.exit` with a `str` argument and status rules (incl. `raise SystemExit`, direct
  `exit` kept when the program has no `finally`), the refusal findings. Done when: the corpus (every raise form with
  every message shape, exit statuses 0, 1, 2, 255, 256, a negative int, a str) matches CPython; the benchmarks'
  compiled-function set is unchanged (the bench check of the leader's list); every earlier AOT test file is green.
- **S3a as built (agent proposal, not owner-confirmed; `test_aot_tier_s3.py`).** What landed, and where it differs
  from the text above (each difference keeps CPython's behaviour or refuses):
  - *Class table*: `typedpython/aotexc.py` holds it (pre-order ids 1 to 17: `BaseException` 1, `Exception` 2,
    `ArithmeticError` 3, `ZeroDivisionError` 4, `OverflowError` 5, `LookupError` 6, `IndexError` 7, `KeyError` 8,
    `ValueError` 9, `UnicodeError` 10, `UnicodeEncodeError` 11, `UnicodeDecodeError` 12, `TypeError` 13, `RuntimeError`
    14, `AssertionError` 15, `MemoryError` 16, `SystemExit` 17, size = subtree length) and `runtime/tp_aot.h` carries the
    same numbers as `TPA_<Class>`; a test keeps the two and CPython's `__base__` chain equal. `tpa_exc_name` text and
    the library ABI are unchanged (the library reads the name, never the number).
  - *Record*: not `tpa_exc_obj *obj` yet (no handler can bind an exception before S3b). A program `raise C(arg)` stores
    the message `tpa_str` (owned, `tpa_exc.text`) and a UTF-8 copy cut at 1023 bytes in `msg` (a NUL ends it, a lone
    surrogate is its `\uXXXX` escape) for the library's `last_error`; the uncaught report writes the whole text, so a
    long message is not truncated there. Only a program that raises with an argument links the hooks (`tpa_raise_str`);
    a runtime `tpa_raise` and the library's clear release a stored text.
  - *`raise` accepted*: `raise C`, `raise C()` and `raise C(msg)` for every class of the table except `SystemExit`
    (below) and `UnicodeEncodeError` / `UnicodeDecodeError` (five constructor arguments in CPython, so
    `UnicodeEncodeError('x')` is a TypeError there: `aot/exc-args`). `msg` must be a `str` (not `str | None`); `KeyError`
    also takes an `int`, `float` or `bool` and its text is the `repr` (the fixed-tuple form of the text above is not
    taken: `aot/exc-args`). `raise BaseException(...)` compiles (its uncaught line is `BaseException: msg`).
  - *`assert`*: a rewrite of the parsed tree before lowering, `assert c, m` is `if c: pass / else: raise
    AssertionError(m)` with `str(m)` unless `m` is a `str` literal or f-string (`AssertionError(5)` has the text `5`,
    `AssertionError(None)` the text `None`; the message is evaluated only on failure). The `if` form (not `if not c`)
    keeps `assert a and b` of non-bool operands a condition, and the existing narrowing of a diverging branch gives
    `assert x is not None` (the open item S2a left) and `assert 0 <= i < n` for free. No `-O`.
  - *Uncaught*: option A as written; `tpa_report_uncaught` flushes stdout, writes `Class: text` (or `Class` when the
    text is empty) through the stderr writer (backslashreplace), status 1. The differential tests compare the status,
    stdout bytes and the last stderr line for every class with every message shape (empty, newline, non-ASCII, astral,
    lone surrogate, NUL, over 1024 bytes, f-string, `KeyError` reprs).
  - *`sys.exit` / `SystemExit`*: the direct `tpa_exit_*` call is kept (there is no `finally` yet, S3c decides the
    unwind). `sys.exit(str)` and `raise SystemExit(str)` write the text and a newline to stderr and exit with 1
    (the empty string writes an empty line, as CPython). `raise SystemExit`, `SystemExit()`, `SystemExit(n)`,
    `SystemExit(None)`, `SystemExit(bool)` equal `sys.exit`; `SystemExit(a, b)`, any other argument type
    (`sys.exit(1.5)`) and a keyword are refused; both stay `aot/library-exit` in `aot-lib`, where `raise` of the other
    classes and `assert` compile and the failure is returned as -1 with the class name and text.
  - *Refusal codes of S3a*: `aot/exc-args` (argument count or type, keyword, star, a non-raisable class form),
    `aot/exc-type` (anything that is not a built-in exception class: `raise 5`, `raise s`, `raise f`, a program class
    until S3d, an unknown name, `sys.exit` of a type that is not an int, bool, str or None), `aot/exc-reraise` (a bare
    `raise`, always outside a handler until S3b), `aot/exc-base` (a built-in class outside the table such as
    `KeyboardInterrupt`, `StopIteration`, `OSError`, `NotImplementedError`), `aot/exception` (`raise ... from ...`, and in
    `aot-check` a program class, both for S3b / S3d). `try`, `with`, and the other S3b to S3d forms keep their refusal
    (`aot/statement` in the build, `aot/exception` pending in `aot-check`).
- **S3b, `test_aot_tier_s3b.py`: try/except/else.** Labels and status checks, `except C`, `as e` (take, unbind,
  release), tuples, hierarchy matching (`LookupError` catches `KeyError` and `IndexError` from the runtime), bare
  `raise`, `raise ... from`, `str(e)`, `repr(e)`, handlers in loops with `break` / `continue` / `return`, nested `try`,
  re-raise from a handler, an exception in `else`, temporaries released (the failure-injection run). Done when: every
  runtime error message of tiers S1 to S2c is also caught and its `str(e)` equals CPython's; LeakSanitizer and ASan clean
  under failure injection at every status check of the corpus; a function with no `try` generates the C it did before.
- **S3b as built (agent proposal, not owner-confirmed; `test_aot_tier_s3b.py`).** What landed, and where it differs
  from the text above:
  - *Accepted*: `try` / `except` / `else` with `except C`, `except (A, B)`, `except C as e`; a handler matches by the
    contiguous id range of the class (`TPA_EXC_IN(id, size)`); a bare `raise` and `raise e` in a handler raise the
    caught exception again; `raise X from Y` evaluates the cause (its arguments) and drops it (a cause is not
    readable); `break`, `continue` and `return` in the body, handler and `else`; nested `try`; a `raise` inside a
    handler. A failure in the body jumps to the handler chain; no handler matching continues as a failure of the
    enclosing construct. `e` is unbound after the handler.
  - *Uses of `e`*: `str(e)`, `repr(e)`, `f"{e}"`, `f"{e!r}"`, `print(e)`, `type(e).__name__`, `isinstance(e, C)` and
    `isinstance(e, (A, B))` are compiled; any other use (`e.args`, `e.__traceback__`, `z = e`, a call argument, a
    comparison, a format spec) is `aot/exc-use`; a read after the handler, rebinding an existing name with `as`, or
    the same name in a nested handler is `aot/exc-name`.
  - *Representation*: no new expression nodes. New statements `Try`, `Handler`, `ExcBind`, `Reraise`. A caught
    exception is a set of hidden function locals (text, class id, `argk`, `rtext`, and a repr / name string when used)
    declared through the lowerer's temporaries; `aotexc.rewrite_function` rewrites the uses of `e` on the AST first.
    `argk` records how CPython built the arguments (0 none, 1 one str, 2 the raw tuple of the two OverflowError
    sites, 3 one non-str argument such as `KeyError(5)` or `AssertionError(7)`, 4 a finished repr in `rtext` for the
    two Unicode errors), so `repr(e)` is CPython's for every runtime error of S1 to S2c.
  - *Deviations*: temporaries stay owned by their function-level slots until rewritten or the function cleanup (no
    release at handler entry); a function with a `try` is not planned for virtual or region allocation (reason
    "function with try/except"); `tpa_raise_raw` gives the two `OverflowError(34, ...)` sites their tuple text.
  - *Test hook*: `-DTPA_FAIL_AT` with the environment variable `TPA_FAIL_AT=n` makes the n-th string allocation raise
    `MemoryError` (failure injection). LeakSanitizer is not available on macOS, so the leak half runs on Linux CI;
    ASan runs everywhere.
  - *Still refused*: `finally` (`aot/exception`, S3c), bare `except:` and `except BaseException` and an exception
    class outside the table (`aot/exc-base`), `except SystemExit` (`aot/exc-systemexit`), `except RecursionError`
    (`aot/exc-recursion`), `except*` and `with` (`aot/statement`), a user exception class (S3d), a non-class
    expression in `except` (`aot/exc-type`), a bare `raise` outside a handler (`aot/exc-reraise`), `e.args`.
  - *Unchanged C*: a function with no `try` generates byte-identical C (tested).
- **S3c, `test_aot_tier_s3c.py`: finally and the unwind of `sys.exit`.** The `tp_fin_k` lowering, every combination of
  `return` / `break` / `continue` / `raise` in body, handler and `finally`, a `return` in `finally`, `sys.exit` inside
  `try` / `finally` (the finally output appears, the status is CPython's), the exit hook after the unwind. Done when:
  a generated matrix of nested try/finally shapes (at least 500 programs, deterministic seed) matches CPython's
  stdout and status; no leak; the exit-hook order test passes.
- **S3c as built (agent proposal, not owner-confirmed; `test_aot_tier_s3c.py`).** What landed, and where it differs
  from the text above:
  - *Accepted*: `try / finally` and `try / except / else / finally`, any nesting, in any function (also an `aot-lib`
    export). `ir.Try` gained `final`; `handlers` may be empty. The `finally` block is emitted once. Each `try ... finally`
    has an `int` pending-action local (0 end, 1 exception, 2 return, 3 break, 4 continue). Every way out of the covered
    part (body, handlers, `else`) sets it and goes to the block; afterwards it raises the exception again, or repeats the
    return, `break` or `continue` outward (through an enclosing `finally` first). A scope stack of loops and `finally`
    constructs in the emitter decides where a jump goes; a `break` or `continue` stays a plain C jump when no `finally`
    lies between it and its loop.
  - *Pending exception*: moved into four hidden locals at the block's entry (`tpa_exc_bind`), so the block may raise and
    catch its own exceptions; an exception raised in the block replaces it; a `return`, `break` or `continue` in the block
    drops it (CPython 3.15 does the same).
  - *Pending return*: the value is stored in `*out` at the `return`, then the block runs. A `return`, `break`, `continue` or
    exception in the block releases that stored value first. A tuple return holding a str, list, instance or big int,
    inside a `try` with `finally` or in its `finally` block, is refused at build time (`aot/finally-return`; `aot-check`
    does not predict it); scalar tuples and every single-value return type are accepted.
  - *`sys.exit`*: a program that contains a `finally` anywhere lowers every `sys.exit` and `raise SystemExit` as a raise
    of `SystemExit` that unwinds through the `finally` blocks and cleanup points, and `main` turns it into the status
    (`tpa_exit_pending`, after the cycle collection the entry already ran). The status is the low 32 bits of the code (the
    OS keeps the low 8 on POSIX), -1 for an int outside 64 bits (255 on POSIX, 0xFFFFFFFF on Windows, as CPython), 1 with the message on stderr for a `str`. A program with
    no `finally` keeps the direct exit and byte-identical C. `except SystemExit` stays refused, and `except Exception` does
    not match it.
  - *PEP 765*: CPython 3.14 and later warn at compile time about `return`, `break` and `continue` that leave a `finally`
    block (SyntaxWarning on stderr). The AOT mode compiles those programs with CPython's runtime behaviour and does not
    write the warning, so a successful run differs from CPython only in that compile-time stderr text. The tests run the
    reference with `-W ignore::SyntaxWarning`.
  - *Still refused*: a bare `raise` in a `finally` outside a handler (`aot/exc-reraise`). The matrix generator avoids code
    on which Pyrefly infers `Never` (an assignment in a `finally` that no normal path reaches), which the front end
    reports as `aot/front-end`.
  - *Tests*: hand-written differential programs for every combination of `return` / `break` / `continue` / `raise` /
    `sys.exit` in body, handler and `finally`, every return type through a `finally`, the exit hook after the unwind,
    failure injection (`TPA_FAIL_AT`) over a corpus with pending returns and a pending exit, and a generated matrix of 520
    nested try / finally programs (seeded, 26 per compiled program, each run for five inputs in one process and once
    uncaught) compared with CPython on status, stdout and the last stderr line.
- **S3d, `test_aot_tier_s3d.py`: user exception classes.** Single inheritance of exception classes (the class id walk
  with user classes), fields, `__init__` with and without `super().__init__`, the `args` rule from the call, `e.field`,
  `isinstance`, `e.args`, a user class that subclasses a user class and is caught by the base, the library boundary
  names and `last_error` for user classes. Done when: the corpus matches CPython including `str` / `repr` / the final line
  of every constructor shape; the refusals (`aot/exc-override`, `aot/exc-base`, class-typed field) have tests; `test_aot_lib*.py`
  green.
- **S3d as built (agent proposal, not owner-confirmed; `test_aot_tier_s3d.py`).** What landed, and where it differs
  from the text above (each difference keeps CPython's behaviour or refuses):
  - *Representation*: not a new object model. `typedpython/aotexc.py` `desugar(tree)` runs on the parsed module (the program
    check, `aot-check` and the front end each call it) and turns every user exception class into a plain compiled class: no
    base, the hidden fields `_tp_text` (the `str(e)` text) and `_tp_argk` (how CPython built `args`, as `tpa_exc.argk`) first,
    then the fields of the whole chain (base fields first, so a pointer of a base class reads a subclass object), a flat
    `__init__` and the methods of the chain copied in. `super().__init__(...)` is inlined (a user base's body, its parameters
    bound to fresh locals) or, for a built-in base, becomes the marker statement `_tp_setargs(self, "E", args...)` that the
    front end lowers by the argument types. `raise E(a)` is `_tpN: E = E(a)` plus `raise _tpN`. New IR: `ClassDecl.is_exc` /
    `exc_id`, `Raise.obj`, `Reraise.obj`, `ExcObj`. Nothing else of the object model changed.
  - *Ids*: the built-ins keep 1 to 17 (the runtime constants and `tpa_exc_name` are unchanged); a user class gets the ids from
    18 in a pre-order walk of the user forest, its roots ordered by their built-in ancestor's id. So the user classes below
    one built-in class are one contiguous block and `except ValueError` tests the built-in range plus that block (at most two
    `TPA_EXC_IN` tests per class; a class with no user subclass is the single test as before). The design text asked for one
    range per class over a table that includes the user classes; renumbering the built-ins per program would have changed the
    constants of every runtime header, so it is two ranges instead.
  - *The args rule, exactly*: `BaseException.__new__` records the arguments of the call, so the flat `__init__` starts with
    `_tp_setargs(self, "E", <its parameters>)` (positional parameters only: a default, `*args`, a keyword at the call or a
    keyword to `super().__init__` is `aot/exc-init` or `aot/exc-args`, because a keyword does not reach `args`); every
    executed `super().__init__(a, ...)` that reaches the built-in base sets them again (CPython's `BaseException.__init__`).
    None gives `''`, one `str(a)`, more than one the repr of the tuple (`(1, 'x')`); `argk` is 0, 1 (one str), 3 (one int,
    float or bool), 2 (tuple), so `repr(e)` is `E(3)`, `E('x')`, `E(1, 'x')` as CPython writes it. An argument is a str, int,
    float or bool (`aot/exc-args` otherwise). A class with no `__init__` in its chain takes no argument or one str (`raise E`
    and `raise E()` have `argk` 0), as the built-in classes do.
  - *Uncaught name*: CPython 3.15 prints a class of the entry module without `__main__.`: `E: text`. In a library the class
    is `module.E` (the file's stem) in `last_error`; `type(e).__name__` and `repr(e)` use the bare name.
  - *Handlers*: `except E as e` (also a tuple, whose static class is the common base) gives `e.field` and `e.method()` of the
    static class, `str(e)`, `repr(e)`, `f"{e}"`, `print(e)`, `type(e).__name__`, `isinstance(e, C)` (C built-in or user) and
    `raise` / `raise e`. In a program with user exception classes a binding handler also takes the object into a hidden local
    of the static class (the pseudo class `_TpExc` for a built-in static class), so a re-raise keeps the object and an outer
    handler still reads its fields. A field of a subclass, a field of a built-in static class, `e.args`, `e` stored or passed
    are `aot/exc-use`.
  - *Objects*: refcounted heap objects `{rc, destructor, text, argk, fields}` released through the destructor stored in the
    object (the pointer of the handler's static class may hold a subclass object); the record holds a reference in
    `tpa_exc.obj`. Never virtual or in a region (`exception object`). An `int` field is TAGGED in every exception class once
    it is in one (the layout is shared with the base). Methods are copied into each subclass; overriding one is
    `aot/exc-override`.
  - *Refusals of S3d*: `aot/exc-override` (`__str__`, `__repr__`, any dunder, a method or field of the chain, `__del__`),
    `aot/exc-base` (a built-in base outside the allowed list, multiple inheritance), `aot/exc-field` (a field that is not an
    int, float, bool, str or `str | None`, no declared type, a name of `BaseException`), `aot/exc-init`, `aot/exc-args`,
    `aot/exc-use`, `aot/class` (a metaclass, another body statement). A user class as the cause of `raise X from C(...)` is
    built and dropped only after a user-class `raise`; `raise` of a local (`e = E(); raise e`) is `aot/exc-type`
    (an exception is not a value of the AOT mode yet).
  - *Not done*: `e.args` (refused), `raise` of a variable, a user class in `from` after a built-in `raise`, a user exception
    class in an exported signature (`aot/export`, as every class).
  - *Library*: the generated C of a library now emits its classes (the class declarations and constructors; before, a library
    with a class in it did not compile) and includes the `__init__` and methods of the exception classes in the emitted set.

**Decisions this step needs (agent proposal; none blocks S3a, which settles only what the owner has answered).**

1. D4(1) scope: does "the traceback lines" cover the chained-exception blocks ("The above exception was the direct
   cause of ...")? Assumed yes. Recommend (A) final line only, confirm in one line.
2. Is `except SystemExit` (and `.code`) in 1.0? Proposed refused in v1 (the union type of `.code`); `sys.exit` itself and
   `finally` around it are in.
3. Bare `except:` and `except BaseException`: proposed refused because they would catch a `KeyboardInterrupt` that AOT
   never raises (extends the D4 rule "a program that catches KeyboardInterrupt is a compile error"). `except Exception`
   is the supported broad catch.
4. `with` and user context managers: proposed refused in S3, a separate later step (not in the 1.0 list as worded).
5. `__str__` override on a user exception class: proposed refused in v1 (the final line would call user code in the
   reporting path); allow later as an ordinary method call.
6. `e.args`: proposed only as `tuple[str]` when closed-world analysis shows every construction passes at most one `str`;
   or defer `e.args` and keep `str(e)` / `repr(e)` only.
7. `sys.exit` exit status on Windows (CPython passes the full int; the current runtime masks `& 0xff`) and for ints
   outside 32 bits: proposed to follow the differential test on the Windows job rather than decide here.
8. `RecursionError`: proposed refused as an `except` target (D4(4)); an uncaught deep recursion stays a crash.
9. Order of the 1.0 work: S3a to S3d before `__del__` and T1 (leader's order), and whether the library boundary needs
   `SystemExit` support at all (proposed no).
#### 4.3.4 Design for PR-S3e: user context managers

Design (agent proposal, written 2026-12-11; **not owner-confirmed**). Decision 4 of section 4.3.3 left `with` and user
context managers to "a separate later step"; this is that step. Today the AOT mode accepts only `with lock:` of a
`threading.Lock` (tier T1b, a desugaring in `aotthreads.py`) and refuses every other `with` (`aot/statement` in the build,
`aot/with` in `aot-check`).

**What CPython does (measured on 3.15.0rc1t, macOS arm64).**

1. *Lookup on the type.* `with m:` evaluates `m`, then looks up `__exit__` and `__enter__` on `type(m)` (an instance
   attribute is not used). A missing method is `TypeError: 'C' object does not support the context manager protocol
   (missed __exit__ method)` (or `__enter__`); with both missing the message names `__exit__`. The context expression has
   already been evaluated; nothing is called.
2. *`as`.* The target is bound to the result of `__enter__()`. The store happens inside the protected region: a failing
   store (`as (a, b)` of a 3-tuple) is an exception the manager's `__exit__` sees and may suppress. Without `as`, the
   result is dropped at once (a `__del__` of it runs before the body).
3. *Several items.* `with A() as a, B() as b:` and the parenthesised form are `with A() as a: with B() as b:`: the second
   expression is evaluated after the first `__enter__`, the exits run in reverse order, and a failure of the second item
   (its expression, a missing method, its `__enter__`) is an exception inside the first, so the first `__exit__` sees it.
4. *`__exit__`'s arguments.* `(type(e), e, e.__traceback__)` for an exception `e` raised in the body, `(None, None, None)`
   on every other way out: the end of the body, `return` (after the return value is computed), `break`, `continue`.
5. *Suppression.* The result of `__exit__` is tested for truth (`1`, `[0]` suppress, `0`, `0.0`, `''`, `[]`, `None` do
   not). A suppressed exception ends the `with` statement normally; execution goes on after it.
6. *An exception in `__exit__`* replaces the one being handled (it becomes the new one's `__context__`). Uncaught, the last
   stderr line is the new exception's (`RuntimeError: from exit`), status 1. With no exception pending it simply propagates.
7. *`sys.exit` inside the body* raises `SystemExit`, which `__exit__` receives (`SystemExit(3)`, `str` `'3'`; `sys.exit()`
   gives `SystemExit()`, `str` `''`), and which a truthy result suppresses (the program goes on and ends with status 0).
8. *`finally`.* A `finally` around the `with` runs after `__exit__`; a `try/finally` inside the body runs before it.
9. *Lifetimes (D1).* The manager is held on the value stack, not in a slot: after `__exit__` returns, the manager's last
   reference goes at once (a `__del__` of the manager runs right after `__exit__`, before the next statement, also on a
   `return` through the `with`). The `__enter__` result bound with `as` lives in its slot like any local.
10. `issubclass(None, C)` is `TypeError: issubclass() arg 1 must be a class`; `isinstance(None, C)` is False.

**The subset (accepted).**

- `with E:`, `with E as t:`, several items and the parenthesised form, in any function, method, the entry block and an
  `aot-lib` export, any nesting with `try` / `except` / `finally`, loops, `return`, `break`, `continue`, `raise` and
  `sys.exit` inside the body.
- `E` is an instance of a compiled class `C` of the program that defines `__enter__` and `__exit__` in its own body (a
  context manager class). The class of `E` is read from the program text where it gives it (`C(...)`, a name annotated
  `C` (parameter or local) or assigned only `C(...)` or calls annotated `-> C`, `self.f` / `x.f` of a field annotated `C`,
  a call of a function or method annotated `-> C`), and otherwise inferred by Pyrefly (a loop variable over a list of
  managers, a list item `ms[i]`, an unannotated local assigned from such a value). An expression whose class is neither
  is `aot/with` (in a program that imports `threading` the statement is left to T1b, so a context expression that is not
  a `Lock` stays the type error it is today).
- A compiled class `C` that lacks `__enter__` or `__exit__`: the expression is evaluated and CPython's `TypeError` above is
  raised, with the same text.
- `def __enter__(self) -> T:` with no other parameter, any body; `T` is the type of the `as` target.
- `def __exit__(self, exc_type, exc, tb) -> bool:` or `-> None:` (any parameter names, any annotations, which are not
  read; or `def __exit__(self, *args)` whose tuple is not used). The three parameters are not values of the AOT mode;
  inside the body each may only be used as follows, and the rest is `aot/with-exit`:
  - `exc_type is None`, `exc_type is not None`, the same for `exc` and `tb` (and `None is x`);
  - `exc_type is C` / `is not C` / `== C` / `!= C` for a built-in exception class of the table or a user exception class;
  - `issubclass(exc_type, C)` and `issubclass(exc_type, (C1, C2))` (a `TypeError` as CPython when `exc_type` is None);
  - `isinstance(exc, C)` and `isinstance(exc, (C1, C2))` (False when `exc` is None);
  - `str(exc)`, `f"{exc}"` (no format spec, `!s` allowed), `exc` as an argument of `print` (`'None'` when there is no
    exception), also of a `SystemExit` (`''` for `sys.exit()`, the code's decimal, `'True'`, the message);
  - `repr(exc)` and `f"{exc!r}"` (`'None'` when there is no exception), `type(exc).__name__` and
    `type(exc).__qualname__` (`'NoneType'` when there is none);
  - `exc_type.__name__` and `exc_type.__qualname__` where an exception is known to be present: inside `if X is not None:`
    (or the `else` of `if X is None:`), after `if X is None: return ...` (or `raise`, `break`, `continue`), after
    `X is not None and` in a condition, or under a class test that holds only for an exception, for `X` any of the three
    parameters. Elsewhere `exc_type` may be None, for which CPython raises `AttributeError`, a class outside the AOT
    exception table: `aot/with-exit`.
  `exc.args`, fields of `exc`, other attributes (`exc_type.__doc__`), `raise exc`, storing or passing any of the three,
  and assigning to them are `aot/with-exit`. A return annotation other than `bool` or `None` is `aot/with-exit` (the
  result is tested for truth: a `bool` directly, `None` never suppresses).
- A direct call of `x.__enter__()` or `x.__exit__(...)` by the program is `aot/with-exit` (the methods are renamed).

**How it is compiled (a desugaring, `typedpython/aotwith.py`, like T1b's).** It runs on the parsed module before the T1b
and S3d desugarings, in the program check, `aot-check` and the front end. `__enter__` becomes the plain method
`_tp_cm_enter`; `__exit__` becomes `_tp_cm_exit(self, _tp_xk: int, _tp_xs: str)`, where `_tp_xk` is the class id of the
exception (0 for none) and `_tp_xs` its `str` text, and the uses above are rewritten to tests on them (the class tests
become id range tests after the S3d ids are assigned, as `isinstance(e, C)` of a handler does). In a program whose
`__exit__` reads them, every `_tp_cm_exit` also takes `_tp_xr: str` (the repr, `'None'` for no exception) and `_tp_xn:
str` (the class name), which the handler computes as an `except ... as e` handler does for `repr(e)` and
`type(e).__name__`. One item becomes

```python
_tp_wm1: C = E
t = _tp_wm1._tp_cm_enter()          # a target that is not a plain name: held, then stored inside the try
_tp_wh1: bool = False
try:
    try:
        BODY
    except BaseException as _tp_wx1:  # internal only: also SystemExit
        _tp_wh1 = True
        if not _tp_wm1._tp_cm_exit(<class id of _tp_wx1>, <text of _tp_wx1>):
            raise
finally:
    if not _tp_wh1:
        _tp_wm1._tp_cm_exit(0, "")
```

which is CPython's own lowering of `with` (PEP 343) in the S3 subset: the handler and the `finally` are the S3b and S3c
machinery, so `return`, `break`, `continue`, a pending return value, the unwinding `SystemExit` (a program with a
`with` has a `finally`, so `sys.exit` unwinds as in S3c), a re-raise keeping the class, text and object of the exception,
an exception from `__exit__` replacing the pending one, and the D1b frame groups and context chain all come from code that
is already tested. The handler that catches every class is generated only here (`except BaseException` stays refused in
programs). A `-> None` `__exit__` is called as a statement and the handler always re-raises.

**`__del__` (D1).** CPython holds the manager on the value stack, so its last reference goes right after `__exit__`
returns (fact 9). In a program that defines `__del__` anywhere, the desugaring empties the hidden local at that point:
the statements above (from `__enter__` on) go inside one more `try` whose `finally` is `del _tp_wm1`, so the manager is
released after `__exit__` on every way out (the end of the body, an exception passed on or suppressed, `return`,
`break`, `continue`, `sys.exit`, an exception from `__exit__`), and also when `__enter__` raises; a class without the
protocol is `_tp_wm1: C = E`, `del _tp_wm1`, then the `TypeError`. An `as` target that is not a plain name goes through
the hidden `_tp_wv1`, whose store is `try: t = _tp_wv1` / `finally: del _tp_wv1` (CPython's store consumes the value even
when it fails, before `__exit__` runs). The `del` of a hidden name is not the program's `del x` (PR-D1a): the emitter
releases the value if its class is in `DelSet` and writes nothing otherwise, so it is allowed in a `try` and a loop and
the name is never read again. What keeps the manager alive in CPython keeps it here too: an `as` name bound to it
(`__enter__` returning `self`), another name or a field, and the frame of `__enter__` or `__exit__` in the traceback of an
exception they raise (D1b's frame groups hold their `self` until the handler ends). Everything else (an object with
`__del__` bound by `as` to a name, created in the body, kept by the frames an exception through the `with` passes) follows
from the desugaring, whose release points are CPython's. A program without `__del__` gets no `del` (no `DelSet`, nothing to
observe), so its C is as before.

**Threads.** `with lock:` of T1b is unchanged and so is its generated C: the S3e desugaring takes only the statements
whose context expression is a context manager class of the program, and leaves the others to T1b. A program with no
`with` of a user class generates the C it generated before.

**Refusals.** `aot/with` (the class of the context expression is neither known from the program text nor inferred as a
compiled context manager class: `with 5:`, `with xs:`, `with open(...)`), `aot/with-exit` (the rules of `__exit__` above,
a direct call of the renamed methods, an `__enter__` with parameters), `aot/with-del` (only an `as` target that is not a
name whose `__enter__` returns something other than a class instance, such as a list, holding objects with `__del__`: that
hidden value has no release point at its store), `aot/with-contextlib` (`contextlib`, `@contextmanager`: a generator
context manager needs generators, which the AOT mode does not have), `aot/async` (`async with`, unchanged: no event loop).

**Tests (`test_aot_tier_s3e.py`).** Differential against CPython 3.15t (status, stdout bytes, last stderr line), red first
(every program refused before S3e): enter and exit order, `as` binding, several items and the parenthesised form with a
failing second item, each `__exit__` argument form, suppression by `True` and `False`, `-> None`, an exception in
`__exit__` (caught and uncaught), `return` with a value, `break`, `continue` through a `with`, `sys.exit` inside the body
(propagated and suppressed), `finally` inside and around, nesting with `try`, a failing `as` store, missing
`__enter__` / `__exit__`, `issubclass` / `isinstance` / `is` / `str` of the exception for built-in and user exception
classes, a `__del__` object bound by `as` and one kept by an exception that passes through, `with lock:` and a user
manager in one threaded program, an `aot-lib` export; each refusal with its rule and line; ASan (`TP_SANITIZE=1`) on the
corpus; the generated C of the T1b corpus and of a program without `with` unchanged.

**Decisions this step needs (agent proposal).**

1. The manager lives to the end of the function (refused with `__del__`, fact 9) rather than dying right after
   `__exit__`. Proposed: accept, refusal for `DelSet` managers; a later step may release it at CPython's point.
   *Lifted on 2026-12-11* under the team rule "never cut scope out of 1.0" (leader's instruction): the manager is released
   at CPython's point (`__del__` (D1) above).
2. `str(exc)` inside `__exit__` only in programs that never raise `SystemExit` (the exit status record cannot give
   CPython's `str` of `sys.exit()`'s argument). Proposed: accept as written. *Lifted on 2026-12-11* (same rule): the
   record keeps CPython's text (S3e as built).
3. The class of the context expression is resolved from the program text (annotations), not from inferred types.
   Proposed: accept; an unannotated local assigned from something else needs an annotation. *Lifted on 2026-12-11* (same
   rule): Pyrefly's inference is read where the text does not give the class.
4. `contextlib.contextmanager` stays refused (no generators in the AOT mode).

**S3e as built (agent proposal, not owner-confirmed; `typedpython/aotwith.py`, `test_aot_tier_s3e.py`).** What landed, and where
it differs from the text above (each difference keeps CPython's behaviour or refuses):

- *Desugaring.* As designed, in two phases: `aotwith.desugar` (before T1b and S3d, in the program check, `aot-check` and the
  front end) rewrites the statements and the two methods; `aotwith.finish` (after S3d assigned the user exception ids) turns the
  class test markers of `_tp_cm_exit` into id range tests. The generated handler is marked `tp_with_all`, which
  `aotexc.classify_except` reads as `BaseException` (the only place that class is caught); the marker calls `_tp_exc_cls(e)` and
  `_tp_exc_text(e)` become the handler's hidden class id and text locals (`aotexc._Rewrite`).
- *`issubclass(exc_type, C)`* is `_tp_wtype(k) != 0 and <range test>`, where the generated module function `_tp_wtype` raises
  CPython's `TypeError: issubclass() arg 1 must be a class` for no exception (a chained comparison around a call is not
  lowered, so the check is its own operand). `str(exc)` is `"None" if k == 0 else text`.
- *`as` targets.* A name, a fixed tuple of names or a field is stored right after `__enter__`, outside the protected region:
  in the AOT mode that store cannot fail (the tuple shape and the field are checked when the program is built), so this is
  CPython's order. A target with a subscript (whose store can raise) goes through the hidden local `_tp_wvN` annotated with
  `__enter__`'s return type and is stored inside the region, so `__exit__` sees its failure; it needs that annotation
  (`aot/with-exit` otherwise). A name target takes `__enter__`'s return annotation (it is not probed for inference).
- *Inferred classes.* Where the text does not give the class of a context expression, `aotwith._infer` asks Pyrefly, the
  source of the local kinds the rest of the AOT mode reads: on a copy of the module each such expression becomes
  `with (_tp_wpN := E):` with a load of `_tp_wpN` first in the body, and the type Pyrefly reports at that load counts when
  it is a compiled context manager class of the program (`_tp_with_probe.C`; a union such as `C | None` does not). One run
  per program text (cached in the process, so the program check, `aot-check` and the front end share it), only in a
  program that has a context manager class and a `with` the text does not resolve; without Pyrefly nothing is inferred
  and the statement is refused as before. Tested: a loop variable over a list of managers, `ms[i]`, `ms[len(ms) - 1]`, a
  local assigned a list item, an unannotated local assigned a call, a tuple unpacked from a call, and a loop variable
  beside `with lock:` in a threaded program (which `aot-check` still reports as pending tier T, as every `threading`
  program).
- *Several items.* `with a, b:` is split into nested statements only when one of its items is a manager of the program; a
  statement with only locks is left whole for T1b, so its C is unchanged (tested against the C with S3e switched off).
- *Function ends.* A function whose last statement is a `with` whose body returns still needs a `return` after it: the front
  end sees the path where `__exit__` suppresses, on which CPython returns None.
- *`__del__`.* The hidden manager is released right after `__exit__` as described in `__del__` (D1) above (the `del` is
  written only in a program that defines `__del__`; the emitter releases a hidden name of a `DelSet` class, or a list of
  them, and writes nothing for any other). In the entry block the hidden names are not module globals for PR-D1d's
  shutdown rule, and a failing frame keeps them in its frame group only while they are bound. Measured on CPython 3.15t and
  tested: the end of the body, suppression (the exception and the frames it kept go first, then the manager), an exception
  passed on (the manager goes before the outer handler runs, the frames of the body after it), `return`, `break`,
  `continue`, nested items, `sys.exit` suppressed and passed on, the entry block, an `as` name bound to the manager, a
  manager held by a name or a field, `__enter__` and `__exit__` raising (their frame keeps `self` until the handler ends),
  a class without `__exit__`, and a failing `as xs[n]` store (the value goes before `__exit__`). `aot/with-del` remains only
  for a hidden `as` value that is not a class instance (a list, say) holding such objects. The body's finalizers, an `as`
  value with `__del__` and the frames kept by an exception that `__exit__` suppresses come out in CPython's order (tested).
- *The text of a SystemExit.* In a program with a context manager class (`emit.exit_text`), `sys.exit` and `raise
  SystemExit` keep CPython's `str` of the instance in the record (argk 5): `''` for `sys.exit()`, `sys.exit(None)`, `raise
  SystemExit` and `SystemExit()`, `'None'` for `raise SystemExit(None)`, `'True'` / `'False'` for a bool, the exact decimal
  of an int (`tpa_raise_exit_i64`, a big int through `tpa_str_from_int`); a message is argk 6 as before. The status is
  read from that text when the program ends (`tpa_exit_status_of` in the runtime, which replaces `atoi` for every
  program: `''`, `'None'`, `'False'` 0, `'True'` 1, an int its low 32 bits, past 64 bits -1, as CPython's
  `PyLong_AsLong`), so the old decimal-status records give the same status as before. `repr` of a SystemExit is
  `SystemExit()`, `SystemExit(3)`, `SystemExit('message')` (`tpa_exc_repr` quotes argk 6 as argk 1). Programs without a
  context manager class keep their C.
- *`repr` and the class name.* `repr(exc)` and `f"{exc!r}"` read `_tp_xr`; `type(exc).__name__` / `__qualname__` is
  `"NoneType" if k == 0 else _tp_xn`; `exc_type.__name__` / `__qualname__` is `_tp_xn` where `_ExitRewrite` knows an
  exception is present (the guards in the subset) and `aot/with-exit` elsewhere. The texts are those of a handler's
  `repr(e)` and `type(e).__name__` (`tpa_exc_repr`, `tpa_exc_type_name`): built-in classes, user exception classes (bare
  names, their qualified names are the same at module level, the only place a class is defined) and SystemExit, tested
  against CPython for raised and runtime errors.
- *Refusal codes.* `aot/with` in the build (was `aot/statement` "with") and in `aot-check` for a statement S3e does not take,
  `aot/with-exit`, `aot/with-del`, `aot/with-contextlib` (an `import contextlib` / `from contextlib import ...` also keeps its
  `aot/import`). An exception class used as a manager stays `aot/with` (its dunders are S3d's `aot/exc-override`).
- *Fix found on the way.* A user exception object (S3d) passing a `finally` block (S3c) was raised again with its class and
  text only, so an outer handler read its fields through NULL. The `finally` path now keeps the object in a `void *` local
  (released at cleanup) and puts it back; a program without user exception classes generates the C it did before. Red test
  `test_a_user_exception_keeps_its_object_through_a_finally` in `test_aot_tier_s3d.py`.
- *Sanitizers.* `test_aot_tier_s3e.py` runs under ASan and UBSan (`TP_SANITIZE=1`) except the library test, which needs the
  ASan runtime preloaded into the interpreter (Linux CI only).
- *Not done (refused, with the reason).* `contextlib` (`aot/with-contextlib`: a generator context manager needs generators,
  which the AOT mode does not have), `async with` (`aot/async`: no event loop), `exc_type.__name__` where `__exit__` may
  run with no exception (`aot/with-exit`: CPython's `AttributeError` is not in the AOT exception table), a hidden `as`
  value that is not a class instance holding objects with `__del__` (`aot/with-del`), a context expression whose class
  Pyrefly does not infer as a context manager class of the program (`aot/with`).

### 4.4 Tier T, threads

Sections 4.4.1 (the design of PR-T1) and 7 (the model).

#### 4.4.1 Design for PR-T1 (PR-T1a, T1b, T1c): `threading` in the AOT mode

Design for T1 (agent proposal, written 2026-12-05; **not owner-confirmed**, leader review pending). Tier T1 is in 1.0
(owner). This section refines section 7 (the model: free-threaded, atomic counts and per-container locks only for shared
objects); where the two differ, this one governs, and the differences are named. Facts about develop at d1ef8e38, read
from the code, and about the S3 design (4.3.3, branch feat/443-s3-exceptions, not yet on develop):

- Runtime today has no thread start, join or program lock. `TPA_THREADS` (`tp_aot.h`) makes `tpa_rc_t` atomic and is
  defined for every library build; an executable "defines it from the day it can start threads". The big-capable
  `tpa_int_list` and `tpa_str_list` already carry a spin lock (`tpa_int_list__lock`, acquire/release, pause, yield after 64
  tries) and a protocol: retain the new reference first, exchange the slot under the lock, release the old one after
  the unlock; anything that allocates or calls out works on a PIN (a private copy made under the lock).
- The cycle collector's state is thread-local and "is not a stop-the-world collector" (`tp_aot_gc.h`): a tracked object
  must be touched by its creating thread only.
- Module globals have no run-time form: a function that assigns a module-level name makes a local, a read of a module
  global at run time is `aot/global` (`aot/emit.py`), module constants are folded. `global` is refused (`aot/program.py`).
- `tpa_exc` is thread-local, so an error in a thread cannot reach another thread's record. `sys.exit` is a direct
  `tpa_exit_*` call today (4.3.3 changes that when a program has a `finally`).
- Parallel loops (`@compiled(parallel=True)`, N-15) are C workers that touch no program object; they are unchanged and
  unrelated to this tier (no `Thread` object, no exception record, no shared analysis).

**The subset.**

- Imports: `import threading`, `from threading import Thread, Lock` (and `as`). Every other attribute of `threading`
  (`RLock`, `Condition`, `Semaphore`, `Timer`, `local`, `current_thread`, `get_ident`, `excepthook`, `settrace`,
  `enumerate`, ...) is `aot/thread-api`, naming the attribute. `concurrent.futures` and `multiprocessing` are not provided.
- `t = threading.Thread(target=f, args=(a, b))`. `target` is the name of a module-level function of the program (not a
  lambda, a method, a local function or a class); `args` is a tuple display (or absent when `f` takes no parameter)
  whose length and types match the parameters of `f` exactly, as a direct call would (`aot/thread-args` otherwise; CPython
  would raise `TypeError` in the new thread, here the shape is known and a mismatch is a compile error, section 2
  principle 3). Optional `name="..."` (a str constant, which also fixes the exception header below) and `daemon=True` /
  `daemon=False` (a bool constant). `kwargs=`, `group=`, a Thread subclass, `t.daemon = ...` (a store after construction),
  `t.name = ...`, `t.ident`, `t.native_id`, `t.is_alive()` are refused (`aot/thread-api`; `is_alive` and the `name` read
  are cheap and may follow). `Thread(...)` may also appear as a bare expression statement's receiver:
  `threading.Thread(target=f).start()`.
- `t.start()`: starts the thread. A second `start` is CPython's `RuntimeError: threads can only be started once`, a
  failure of the thread system `RuntimeError: can't start new thread`; both are ordinary runtime errors of 4.3.3.
- `t.join()` with no argument (`timeout=` refused with `is_alive`). `join` before `start` is `RuntimeError: cannot join
  thread before it is started`; a thread joining itself `RuntimeError: cannot join current thread`. Joining twice is
  fine and returns at once.
- `t` may be a local, a parameter, a field, and an element of `list[threading.Thread]` (the usual `ts = [...]; for t in
  ts: t.start()`). A handle is a counted, acyclic object (it releases its `args` when the target returns, as CPython
  deletes `_args`, so a thread whose arguments contain the list that holds its own handle is not a leak).
- **Return value.** The return value of `f` is discarded, as CPython's. `f` may have any accepted return type, including
  none. Results leave a thread only through a shared object (a list, a dict, an instance passed or reachable) or a print.
- **Locks.** `lock = threading.Lock()`, `lock.acquire()` and `lock.release()` as expression statements or with the
  `bool` result (`acquire` returns True), `lock.acquire(False)` / `acquire(blocking=False)` (returns whether it took
  it), `lock.locked()`. `timeout=` is refused. A lock is not owned by a thread (CPython's `Lock` may be released by
  another thread, and the runtime lock below is built so), `release()` of an unlocked lock is `RuntimeError: release
  unlocked lock`. Re-acquiring a held lock in the same thread blocks forever, as CPython's; AOT does not detect it.
  `Lock` values may be locals, parameters, fields of classes and thread arguments; a `Lock` is always a shared object.
- **`with lock:`** (the one `with` T1 accepts; every other `with` stays `aot/with`, whose message is changed to "only
  `with <Lock>:` is accepted"). The context expression must have the static type `Lock` (a name, a parameter, a field, a
  module-level slot). It is lowered in the front end, before the verifier, to what CPython's `Lock.__enter__` and
  `__exit__` mean:

  ```
  _l = <expr>                  # evaluated once, first
  _l.acquire()                 # __enter__; its True is bound to `as x` (x: bool) when present
  try: <body> finally: _l.release()      # __exit__ returns None, so it never suppresses
  ```

  so `return`, `break`, `continue` and a raise in the body release the lock through S3's `finally` lowering (4.3.3, which
  already handles all of them), a `release()` that fails in the `finally` (the body released it itself) raises
  `RuntimeError` in place of any pending exception as CPython's `__exit__` does, and `with a, b:` is `with a: with b:`.
  This is why `with` is refused in S3 and accepted here: S3 has no context-manager protocol and no `Lock`; T1 adds the
  single manager type whose protocol is known statically, with no `__enter__` / `__exit__` lookup and no suppression
  rule. It needs S3b (`try` / `finally`); until that is on develop `with lock` stays `aot/with`.
- `Event` (`set`, `clear`, `is_set`, `wait()` with no timeout) is in T1c, a mutex, a flag and a condition. `queue.Queue`,
  `RLock`, `Condition`, `Semaphore`, `Barrier`, `Timer`, `ThreadPoolExecutor` are not in T1 (open decision 2).
- **Daemon threads.** `daemon=True` threads are not waited for at exit (below); the program's output from a daemon
  after the main thread ends is nondeterministic in CPython too, so no test depends on it.
- **Globals.** Today a program has no mutable module-level state (section 3 allows only typed static slots and the
  library refuses them). Threads need shared state, so T1b adds **single-assignment module slots**: a module-level
  `name = <expression>` of container, instance or `Lock` type evaluated by the module initialiser, never rebound (the
  front end refuses a second assignment, `global`, and an assignment from another module as it does now, `aot/global`).
  Reads of the slot need no atomic load or store because there is no write after the initialiser; only the object it
  holds can race. This replaces section 7's "field and global reads and writes are atomic loads and stores" for globals
  (fields stay as below). A program that wants a shared counter holds it in a list or an instance field, as it does in
  CPython when it wants a shared counter that `global` would otherwise let it rebind.
- **Where `start()` may run.** Not in a module body that runs at import and not before every module slot of the entry
  module is assigned: `start()` is accepted in a function and in the body of the entry module's `if __name__ ==
  "__main__":` block (`aot/thread-start-site` otherwise). This gives a happens-before edge from every initialiser to every
  thread, so no module slot is read uninitialised (CPython's `NameError` cannot happen) and no thread is running while an
  `import` is in progress (CPython's import lock hazard).
- **Not in the library.** `aot-lib` refuses `Thread`, `Lock`, `Event` and `with` (`aot/library-thread`): the host owns
  the threads (library output already uses `TPA_THREADS` for host-made sharing, section 7). Targets without a thread
  primitive (wasm32 without the threads feature) refuse the same constructs with `aot/thread-platform`.

**Which objects are shared: the thread-escape analysis, concretely.** A new verifier pass, `aot/escape.py`, runs after
type inference and before allocation classification and emit, only when the program contains a `Thread(...)` construction
(principle 4: a program without threads is not touched, does not define `TPA_THREADS`, and generates the C it generated
before). It is a whole-program, flow-insensitive, context-insensitive inclusion-based points-to analysis (Andersen
style), which is cheap here because the IR has static calls only (no function values, `*args`, `getattr`, `eval`):

1. *Abstract objects* are allocation sites: a list, dict, set, tuple or bytes display or constructor call, a comprehension
   result, a class instantiation, `Lock()`, `Thread(...)`, and a str-producing operation (concatenation, slice, `join`,
   `format`) as far as a str can be reached from a shared object (below). A str literal is immortal and never shared in
   the counting sense; `int` and `float` values are not objects here (a big int's counted limb object is a site of the
   `tpa_int` kind). Field and element cells of a site are nodes `site.field` and `site.[]`.
2. *Variables* (locals, parameters, results, module slots) get a set of sites by the usual constraints: assignment copies,
   a store `x.f = y` / `x[i] = y` / `x.append(y)` / `d[k] = y` adds `pts(y)` to `site.f` for every `site` in `pts(x)`, a
   load reads it, a call copies arguments to parameters and the return to the result.
3. *Thread contexts.* The main context `M` runs the entry module body and everything it calls. Every `Thread(target=f)`
   construction that reaches a `start()` is a context `T_k` running `f` and everything `f` calls. A `T_k` whose
   construction can run more than once (inside a loop, or in a function that is called from a loop or from two places, or
   from another thread) is marked MANY: it stands for any number of threads. A function belongs to every context that
   reaches it; a module slot is *accessed* by the contexts of the functions that read it.
4. *Shared roots.* A site is shared when any of these holds, then the set is closed under step 5:
   - (R1) it flows to an element of the `args` tuple of a `Thread(...)`, **unless the argument is a transfer**: the
     argument expression is itself a fresh allocation (`args=([0] * n, k)`), whose only reference is then the thread's,
     so the creator cannot touch it afterwards (a later step may extend transfer to a name whose last use is the
     call, using O1's single-consumption analysis). A transferred object is owned by exactly one thread and is not
     shared, but it is still handed across a thread boundary and so must be heap-rc, acyclic and untracked (below);
   - (R2) it is held by a module slot accessed by two contexts, or by one MANY context, or by `M` and any `T_k` (a
     main thread that only reads after `join` is still counted shared: the cost is one atomic, the safety needs no
     reasoning about `join`);
   - (R3) it is a `Lock`, `Event` or `Thread` site (their state is always atomic);
   - (R4) it is an instance of a class with a field assigned a shared site, or a container that a shared site's
     method stores it in (step 5).
5. *Closure.* If `s` is shared then every site in `s.f` and `s.[]` is shared (an object reachable from a shared object
   may be reached by another thread through it), and so is every site stored into them by any store through a variable
   whose set contains a shared site (the points-to set of the store target already includes it, so this is the same
   rule read the other way; the fixpoint computes both).
6. *Result.* `shared(site)` for every site and, for each operation, the set of sites its operand may be: an operation is
   a **shared operation** when its operand's set contains a shared site, a **local operation** otherwise. Imprecision costs
   speed (an unneeded atomic, an unneeded lock), never correctness; the `--report` of the allocation classifier prints
   `heap-rc (shared)` and the first constraint that made the site shared (the root R1 to R4 and the line), so a user can
   see why.

*What a shared site is not allowed to be* (each a compile error naming the site and the reason, the analysis' result
being known only here, `aot/thread-share`): a **region** or **virtual** object (the allocation classifier consults the
shared set and forces `heap-rc`; `aot/thread-share` only if a source line demands a region), an object of a
**cyclic-capable** class or a container that can reach itself (`aot/thread-cycle`; the collector is not stop-the-world
and a tracked object must stay with its creator, so v1 refuses to hand a cyclic-capable object to a second thread,
transferred ones included: a program passes a plain acyclic value, or an id), a **`__del__`** object (the destructor
would run on whichever thread drops the last reference; the 6.3.2 rule `acyclic __del__` is single-threaded, refused
here), and a **borrowed** parameter crossing the boundary (the thread entry owns its parameters, so every `Thread` target
parameter is "owned", never elided under O1 rule 1).

*What the analysis changes in the generated C:*

- Reference counts: a retain or release whose operand set contains a shared site uses the atomic form
  (`atomic_fetch_add` / `fetch_sub` with the existing `TPA_RC_INC` and `TPA_RC_DEC_IS_ZERO`); every other uses a relaxed
  load and store (`tpa_rc_inc_local`), which compiles to the plain instruction on every target but keeps the field type
  `_Atomic` so a shared site's field is one type everywhere. No program is slower for a thread it does not use.
- Elision: O1's rule that a read skips the retain because nothing in between can release the source is unsound when the
  source is a shared container or a mutable field of a shared object (another thread may drop it); on those loads the
  retain is always kept (under the container lock below). The immutable-after-init rule (3) stays valid: a field never
  assigned after construction cannot change under a reader that holds a reference to the owner.
- Fields: a scalar field (`int`, `float`, `bool`) of a shared instance is loaded and stored with relaxed atomics
  (a racing reader sees the old or the new value, never a torn one, and the C program has no data race that the compiler
  may exploit). A reference field (`str`, `str | None`, a container, an instance) that is assigned after construction needs
  "load then retain" and "store, release the old one" to be atomic as pairs, so such a class gets one spin-lock flag
  (the `tpa_int_list__lock` helpers) that guards those fields only; a class whose reference fields are all immutable
  after init has none. The layout of a class that no shared site can be has no flag.
- Container locks (next section) and `print`'s output lock are present only when the program has a shared site of that
  type (or any thread, for `print`).
- Per-type granularity: the lock word is a field of the container *type's* layout, so if any site of `list[int]` is
  shared every `list[int]` of the program carries it (one word); an operation on a list that is local still skips it
  when its operand's set holds no shared site.

**Runtime: counts, locks, deadlock freedom, str.**

- *Counts.* As above. A str reachable from a shared object keeps atomic counts. The in-place `s += x` rule (count 1 and
  not immortal) stays valid for shared strs: a count of 1 means this variable is the only holder, because any other thread
  can obtain a reference only from a shared location that would itself hold one (count at least 2).
- *Str immutability.* A `tpa_str` is never changed after construction, so it has no lock, only counts. Nothing but its
  holder changes.
- *Per-container locks.* One spin lock flag per list, dict and set of a type that has a shared site (the existing helper
  and protocol; the `tpa_int_list` / `tpa_str_list` locks are the same helper and stay). The rule that matches CPython's
  free-threaded guarantee: every operation of the provided API on one built-in container is atomic with respect to the
  others on it, and a compound statement (`d[k] += 1`, `x = l[i]; l[i] = x + 1`, `if k in d: d[k]`) is several
  operations, so it races exactly as it does in CPython (lost updates are possible there as here; a test never asserts
  the opposite). Operations under the lock:
  - list: item read (load, retain), item store (retain new, exchange, unlock, release old), `append`, `extend` (source
    pinned, then destination locked), `insert`, `pop`, `remove`, `clear`, `reverse`, `del l[i]`, slice read and slice
    store, `copy`, `in` / `index` / `count` (loop with no callback; comparisons of ints, floats and strs allocate
    nothing), `==` of two lists (both locks, in address order), the step of a `for` loop (index and length re-read each
    step under the lock, as CPython's list iterator, so a growing list is seen growing), `sort`, `sorted()` of a shared
    list (a pinned copy).
  - dict: `d[k]`, `d[k] = v`, `del`, `get`, `pop`, `setdefault`, `update`, `clear`, `in`, `copy`, the step of a
    `keys()` / `values()` / `items()` / `for k in d` iteration. The existing "dictionary changed size during iteration"
    check is re-read per step under the lock: if another thread changed the size the iterating thread gets CPython's
    `RuntimeError`, which CPython gives too when the mutation lands between two steps.
  - set: `add`, `discard`, `remove`, `pop`, `clear`, `in`, the binary operations (the other operand pinned), the step
    of a loop.
  - `len(x)` is one relaxed atomic load of the length word, no lock (the length is written under the lock with a
    release store); it can be stale by the time it is used, as in CPython.
  - `sort` of a shared list holds the list's lock for the whole sort (the comparisons are of int, float and str keys
    and allocate nothing but the scratch buffer, which is taken under the lock; a `key=` was already computed into a
    hidden list before it). A concurrent reader sees the list before or after the sort (CPython shows an empty list
    while sorting, which is a different but also legal-looking state; a reader running before or after is a result CPython
    can also produce, which is all principle 1 asks), a concurrent mutator waits until the sort ends (CPython would
    raise `ValueError: list modified during sort` in the sorter; a mutation that lands after the sort is also a CPython
    result). This replaces the str list's copy-sort-write-back for shared lists: the copy-and-write-back protocol would
    silently lose a mutation made between the copy and the write-back, which no CPython interleaving does.
- *Deadlock freedom of container locks* (rules the code reviewer checks; a lint in the T1c test greps the runtime for
  them): (L1) a container lock is a leaf: while it is held the thread runs only runtime C code that takes no program
  `Lock`, no second container lock except in address order (the two-list comparison and `extend`/`update` from another
  shared container; dict and set binary operations pin the other operand instead; as built they lock both in address
  order, see "T1c as built"), blocks on nothing and runs no program
  code; (L2) every release of a reference that can reach zero (an old element, an overwritten field) happens after the
  unlock, because freeing runs a `__del__`, a destructor cascade and `free`, none of which may run under the lock; (L3)
  user callbacks do not exist under a lock (keys are computed first, hashes are those of the provided key types, and an
  instance key hashes by identity). With L1 the lock graph has no cycle (every wait is for a leaf held by a thread that
  waits for nothing, or for the next lock in address order), so container locks cannot deadlock by themselves. A
  program-level `Lock` is the user's: two program locks taken in opposite orders deadlock in AOT exactly as in CPython and
  the runtime does not try to detect it. A thread blocked on a program `Lock` never holds a container lock (L1).
- *The program `Lock`.* A thread library layer, `runtime/tp_aot_thread.h` (new, linked only by programs that use it):
  a flag plus a mutex and condition on POSIX (`pthread_*`) and an SRW lock and condition variable on Windows,
  `_beginthreadex` and `pthread_create` with an explicit 8 MiB stack (so deep recursion in a thread behaves as on a Linux
  main thread; D4(4) already accepts that the limit differs from CPython). A flag guarded by a mutex rather than a
  mutex itself, because CPython's `Lock` may be released by a thread other than the acquirer, and unlocking a mutex from
  another thread is undefined.
- *Standard output.* `print` and `sys.stdout.write` take a program-wide output lock around one whole call (all pieces of
  a `print`: CPython writes the pieces of one `print(a, b)` as separate `write` calls, so lines of two threads can
  interleave inside a `print` there; a `print` that is never torn is one of those interleavings, so it is a result
  CPython can produce). Standard error writes the full text of one message with one `write` under its own lock, so a
  thread's exception message is never torn.

**Uncaught exception in a thread.** CPython (`threading.excepthook`, default `_excepthook`) writes to standard error, for
an exception other than `SystemExit`:

```
Exception in thread Thread-1 (f):
Traceback (most recent call last):
  File "...", line N, in _bootstrap_inner
  ...
ValueError: msg
```

then ends that thread only; the other threads and the exit status are unaffected (a program whose only failure is in a
worker exits 0). A `SystemExit` raised in a thread (`sys.exit()` or `raise SystemExit`) ends that thread silently, prints
nothing and does not end the process. The thread name is `Thread-N (f)` where `N` counts constructions of unnamed
`Thread` objects of the whole process from 1 (the counter is incremented in `Thread.__init__`, not at `start`) and `f` is
the target's `__name__`; `name="w"` gives `w`; no `(f)` is added to an explicit name.

Options for what AOT prints (4.3.3's options A to C, applied to a thread):

- **(A) The header and the final line (recommended).** Standard error gets `Exception in thread Thread-1 (f):` and then
  the `Class: message` line, written together under the standard-error lock; no `Traceback (most recent call last):` line,
  no frame lines. This is 4.3.3's option A for the final line (decision D4(1): the traceback lines are an accepted
  difference, the final `Class: message` line is kept) plus the one line CPython prints before the traceback and that is
  not itself a traceback line: it is what tells a reader (and a parser) *which thread* failed, and a thread's failure,
  unlike the main thread's, does not end the process, so the line is the only evidence in the log of which worker died.
  4.3.3 rejects a lone `Traceback (most recent call last):` header because it announces frames that are not there; the
  `Exception in thread` header announces only the thread and is true. The first and the last line of the block equal
  CPython's, which is what a test compares (below).
- (B) The final line only. Loses which thread failed; with several workers failing the log cannot be attributed. Not
  recommended.
- (C) A full traceback. Rejected for the reasons of 4.3.3 (C); it would also need `_bootstrap_inner` frames that are
  CPython library internals.

Recommendation (A). Whether D4(1) is read to cover the header line is the question for the leader (open decision 1); it is
asked, not assumed. Mechanics: each `Thread` start site generates one trampoline (`static void tpa_thread_main_k(void
*p)`) that calls `f` with the stored arguments, and on a failure (4.3.3's status and record, thread-local, so no
other thread's record is touched) formats the block from the name stored in the handle and `tpa_exc_name` / the message
(`Class: msg`, `Class` when empty, class naming as 4.3.3), writes it, releases the exception and the arguments, and marks
the handle done; `SystemExit` (4.3.3 lowering 2, which a program with threads always uses, below) returns silently.

**`sys.exit`, the main thread's end and interpreter exit.**

- A program with a `Thread` construction lowers every `sys.exit` and `raise SystemExit` as 4.3.3's lowering 2 (a
  `SystemExit` failure that unwinds through `finally` blocks), never the direct `tpa_exit_*` call: the direct call would
  end the process from a worker while CPython only ends the worker, and from the main thread while CPython first waits for
  the non-daemon threads.
- When the main function returns, or ends with an uncaught exception (whose final line is printed first, as CPython does
  before it finalises), or with `SystemExit`, the entry calls `tpa_threads_shutdown()`: it joins every started
  non-daemon thread, looping until the registry is empty because a worker may start another while it is being waited for,
  as `threading._shutdown` does. Then it runs the existing exit hook (cycle collection), flushes standard output, and
  exits with the status (`SystemExit` code, 1 for an uncaught exception, else 0). Daemon threads are not waited for; if
  any daemon thread was ever started the exit hook is skipped (the collector sees only the main thread's objects and a
  running daemon may hold references), the buffers are flushed and the process exits, the daemons dying with it. A thread
  started after shutdown began, from a daemon, is `RuntimeError: can't create new thread at interpreter shutdown`, which
  the daemon's trampoline reports as any thread error.
- A non-daemon thread that never ends keeps the process alive, as CPython. Ctrl-C and signals: unchanged from section 7
  (death by SIGINT, no `KeyboardInterrupt`; blocked `join` and `acquire` are therefore not interruptible with a handler
  either way).

**Differential testing under nondeterminism.** A threaded program's output may depend on the interleaving. A test
declares which of three kinds it is, and the harness (`threaded_diff()` in the test helpers) checks accordingly:

1. *Interleaving-independent* (the majority, and every T1a test): threads write only to their own slot of a shared list or
   under a lock into a commutative result, `main` prints after `join`, or ordering is forced by `Lock` hand-offs
   (a lock acquired by the main thread and released by the worker gives a total order without `Event`). The harness
   compares CPython 3.15t's standard output and exit status with the AOT binary's exactly, and standard error after
   *reduction*: for each reference or AOT stderr, drop `Traceback` lines, frame lines (`  File ...`), source and caret
   lines, keep the first and last line of every `Exception in thread` block and the final line of an uncaught main
   exception; compare the multiset of kept lines (the order of two failing threads' blocks is itself an interleaving).
2. *Outcome-set* programs (a handful per PR, the racy ones): the test author states the set of legal results analytically
   as a predicate (`legal(stdout) -> bool`: "the final count is between 1 and `N*K`", "the lines are some permutation of
   these", "a reader saw the old or the new list, never a mix"). The harness (a) runs CPython 3.15t `R` times and requires
   every sample to satisfy the predicate (the predicate is not too strict), (b) runs the AOT binary `R` times (default
   20 per test, `TP_THREAD_REPEAT` to raise it) and requires every sample to satisfy it, and (c) for tests that also
   state a list of results that *must* occur (for forced-interleaving programs) requires each. CPython sampling alone cannot
   enumerate legal outcomes, which is why the predicate is written by hand from the language semantics, and CPython only
   guards the predicate against being wrong.
3. *Memory-safety stress* (T1b, T1c): heavy racy use of shared lists, dicts, sets, instance fields, strs and counts
   (append and pop in many threads, a swap in one thread against a read in another, a thread dropping the last reference
   while another reads) with invariants only (appended = popped + left, no element seen that nobody stored, the program
   ends). These run under **ThreadSanitizer**, AddressSanitizer and LeakSanitizer in the sanitizer job: a race the analysis
   missed (a local operation on an object that was shared) is a TSan report because local operations are plain loads and
   stores. TSan is the oracle for the escape analysis; the relaxed atomics of shared operations keep intentional races
   (the lost update of `n += 1`) from being reported.

  Because CI runs by dispatch only, one at a time (owner, 2026-11-14), the repeat counts are chosen for one dispatch; the
  tests are also runnable locally with a higher `TP_THREAD_REPEAT`.

**PR split.** Three PRs, in order, each landed by the rules of the other S and O steps (differential tests on every CI
platform that has threads: Linux, macOS, Windows x64 and arm64, plus the sanitizer job on Linux; no threaded construct
compiles on wasm). T1 needs S3a (the class ids, the exception record, `tpa_report_uncaught`, 4.3.3) for the
exception text and S3b (`try` / `finally` lowering, `SystemExit` lowering 2) for `with lock` and the exit rules.

- **T1a: threads with no shared mutable data.** `runtime/tp_aot_thread.h` (start, join, the registry, the `Lock`,
  the trampoline, the output locks, the 8 MiB stack, the name counter); the front end and verifier for `Thread` / `start`
  / `join` / `daemon` / `Lock` / `acquire` / `release` / `locked`; `TPA_THREADS` defined by the build for a program that
  has a `Thread` site; thread arguments restricted to values that need no escape analysis: `int`, `float`, `bool`,
  `str`, tuples of those, `Lock`, and a **transferred** fresh allocation (R1's exception, here the only way a container or
  instance may cross); any other argument (a name holding a container or an instance, a module slot) is `aot/thread-share`
  in T1a only; the exception header and `SystemExit` rules; `sys.exit` lowering 2 in a program with threads; the exit wait
  and daemons; the platform refusals. No shared containers, so no container locks. File: `test_aot_tier_t1a.py`, with
  `threaded_diff()` in the shared helpers. Cases: start/join of one and of N threads printing in a lock-forced order, a
  worker's return value discarded, a worker raising each of the ten built-in kinds and a user class (the reduced stderr,
  the exit status 0, the other threads unaffected), `sys.exit` in a worker (silent), `sys.exit(3)` in main with a running
  non-daemon thread (waits, then 3), an uncaught main exception with a running thread (final line first, then wait, 1),
  daemon thread not waited for (the program prints only before it starts it), the `Thread-N (f)` counter across constructions
  and an explicit `name=`, `start` twice, `join` before `start`, a Lock hand-off from the acquirer's peer, `acquire(False)`,
  release of an unlocked lock, ten `Lock` objects as arguments, a thread-handle list, the refusals (every `aot/thread-*`
  with its message), LeakSanitizer on everything (handles, `args`, exceptions freed), a mutant (replace `join` by a no-op:
  an output test must change). Done when: all of this passes on the CI platforms, the existing tiers' generated C is
  byte-identical for programs without `Thread` (the compile-set check of the benchmarks shows no change), and
  the library, wasm and `aot/with` refusals are tested.
- **T1b: the escape analysis, shared objects, `with lock`, module slots.** `aot/escape.py` (points-to, contexts, the
  shared set, the report line), the atomic and local retain and release forms, the field atomics and the per-class field
  lock, the lists of the existing kinds (`i64_list`, `f64_list`, `tpa_int_list`, `tpa_str_list`, lists of class
  instances and tuples) with the container lock around every operation listed above, the elision changes for loads
  from shared sources, the allocation classifier forcing `heap-rc` for shared sites, `aot/thread-cycle` and the `__del__`
  refusal, single-assignment module slots (`aot/global` message updated), `with lock` and `as`, the `aot/thread-start-site`
  rule. Files: `test_aot_tier_t1b.py` (differential and outcome-set: results collected in a shared list by index, a
  lock-protected counter held in a list and in an instance field, producer and consumer through a shared list and a
  lock hand-off, `with lock` with `return`, `break`, `continue`, an exception, a release inside the body, and `as x`;
  fresh and shared arguments side by side; a thread reading a module slot list main fills before `start`; the analysis
  report on each case (a site is `shared` exactly when the test says), and a negative set where the answer must be "not
  shared" so the optimisation is kept), `test_aot_threads_stress_t1b.py` (the memory-safety kind, under TSan, ASan and
  LeakSanitizer). Done when: every shared-site rule R1 to R4 has a positive and a negative test, the TSan job is clean
  on the stress file, the benchmarks' compile set and generated C are unchanged (the analysis does not run without
  `Thread`), and a mutant that makes the analysis return "nothing shared" is caught by TSan.
- **T1c: shared dict and set, the long tail, `Event`.** The dict and set container locks and iteration invalidation,
  `sort` and `sorted` under the lock, shared class instances with str and container fields (the field lock), a shared
  list of lists and of tuples, `Event` (`set`, `clear`, `is_set`, `wait()`), and the runtime lint for L1 to L3. Files:
  `test_aot_tier_t1c.py` and `test_aot_threads_stress_t1c.py`. Done when: dict and set operations are linearizable in the
  sanitizer stress (the invariants hold under TSan and ASan, including an iteration against a mutating thread giving only
  CPython's `RuntimeError`), the lint passes, an `Event`-ordered handshake program matches CPython exactly, and the
  documentation of tier T (section 4.4 and the README of the mode) lists the subset and every refusal.

**What this design does not decide.** Barrier-free memory ordering of plain `int` globals (there are none: slots are
single-assignment); a stop-the-world collector for cyclic shared objects (not planned; refused by `aot/thread-cycle`);
`concurrent.futures`; thread-local storage; `queue.Queue` (open decision 2); `threading.Timer`; the performance of the spin
lock under contention (the yield after 64 tries is the existing helper's; a parking lock is a later change inside the
same helper if a stress test shows starvation).

**Open decisions for the leader (T1).**

1. Header line for a thread's uncaught exception: print `Exception in thread Thread-1 (f):` and then the final
   `Class: message` line (recommended, section above), or the final line only. Does D4(1) ("the traceback lines of an
   uncaught exception") cover dropping the header too, or only the traceback block? This design prints the header.
2. Which of `Event`, `queue.Queue`, `RLock`, `Condition`, `Semaphore`, `Barrier`, `ThreadPoolExecutor` are 1.0. This design
   has `Lock` in T1a and `Event` in T1c and nothing else; `Queue` needs generic element types and blocking `get` and is the
   most asked-for of the others.
3. Single-assignment module slots (the only way a thread reaches shared state other than an argument) are a new piece of
   the program model (section 3 allows typed static slots, but today every module-global read is `aot/global`). Accept
   them inside T1b, or make them a separate PR first?
4. Shared objects of cyclic-capable classes are refused (`aot/thread-cycle`) in v1 instead of building a stop-the-world
   or per-thread-safe collector. Accept for 1.0?
5. `__del__` classes may not be shared or passed to a thread (the destructor would run on an arbitrary thread). Accept?
6. A `Thread` argument is shared unless it is a fresh allocation in the call (transfer). A name whose last use is the call
   is shared in v1 (a performance cost only). Accept, or add last-use transfer to T1b?
7. `sort` of a shared list holds the lock for the whole sort (a reader sees before or after, never CPython's empty list;
   a concurrent mutator waits). Accept this as "a result CPython can produce"?
8. `print` is atomic per call (a whole `print(a, b)` is never torn between threads), which CPython does not guarantee. Accept?
9. Threads are refused in the C-ABI library (`aot-lib`) and on wasm. Accept for 1.0, or does the Kotlin host need to call
   AOT code that starts threads?
10. A thread's stack is 8 MiB on every platform (an explicit attribute). Accept, or a different size?
11. `start()` only in a function or the entry module's `__main__` block. Accept the restriction (it removes the import-time
    hazards)?
12. The tests: outcome-set tests judge results by hand-written predicates guarded by CPython samples, not by enumeration;
    a ThreadSanitizer job is added to the sanitizer matrix for the stress files; the repeat count is a per-dispatch
    default of 20. Accept the new CI job and the cost of the repeats under the one-dispatch-at-a-time rule?
13. Order: T1 starts when S3a and S3b are on develop (T1a needs the exception record and class names, `with lock` needs
    `finally`). Confirm, or should T1a be built on today's flat exception kinds and gain user classes with S3?

- **T1a as built (agent proposal, not owner-confirmed; `test_aot_tier_t1a.py`).** What landed, and where it differs from
  the design above (each difference keeps CPython's behaviour or refuses):
  - *CPython facts, checked against the free-threaded 3.15.0rc1 the tests run on (the design was written from memory)*:
    the counter is incremented in `Thread.__init__` for an unnamed Thread only (a `name=` Thread does not take a number, a
    constructed-but-never-started one does), the name is `Thread-N (f)` with `f` the target's `__name__`, the stderr block
    starts with `Exception in thread Thread-1 (f):` and ends with `Class: message` (a user class of `__main__` is its bare
    name, `E` for no message, `E: m` otherwise; a KeyError message is the repr, `KeyError: 'k'`), a `SystemExit` in a thread
    prints nothing and the process status stays 0, `RuntimeError` messages are `threads can only be started once`, `cannot
    join thread before it is started`, `release unlocked lock`, and at the end of the main thread (normal return,
    `sys.exit(n)` or an uncaught exception, whose final line is written first) the process waits for the non-daemon threads
    and a daemon thread is not waited for. All of these agree with the text above.
  - *Representation*: `typedpython/aotthreads.py` `desugar(tree)` rewrites the parsed module (the program check and the
    front end each call it; a module that does not import `threading` is untouched, and the C of every other program is
    byte-identical, pinned by hash in the test). `Lock` and a Thread handle are the compiled classes `_tp_Lock` and
    `_tp_Thread` (`ir.ClassDecl.native` "lock" / "thread"; a counted heap object released through the destructor in the
    object, as an exception object, with the hidden pointer `nat` to the runtime block), so a `list[threading.Thread]`,
    a field, a parameter and a method call are the existing machinery; their methods have placeholder bodies and the
    emitter writes the C (`_Gen.native_body`). `threading.Thread(target=f, args=(a, b), name=, daemon=)` becomes
    `_tp_spawn_k(_tp_Args_k(a, b))`: the carrier class `_tp_Args_k` (`native` "args", always a heap object) holds the
    arguments as ordinary typed fields (the types are `f`'s parameter annotations) and its method `run` calls `f` and drops
    the result; `_tp_bind_k` hands the carrier to the runtime together with the name, the target's name and the daemon flag.
    So the types, counts and exceptions of the call are the compiler's own, and the arguments are released when the target
    returns, as CPython deletes `_args`. A list or instance argument is first bound to a hidden name (the AOT mode creates
    a list only into a name). `acquire(False)` and `acquire(blocking=False)` become the method `try_acquire`.
  - *Runtime* (`runtime/tp_aot_thread.h`, linked only by a program with a Thread or a Lock): `tpa_lock` (a flag, a mutex and
    a condition, so another thread may release it), `tpa_thread` (a counted control block held by the handle, the running
    thread and, for a non-daemon thread, the registry), `pthread_create` / `_beginthreadex` with an 8 MiB stack, `join` waits
    on the block's own condition (any number of joiners, twice is fine), finished threads are reaped before each start so
    500 short threads do not pile up stacks, and the exit (`tpa_threads_shutdown`) joins the registry until it is empty. A
    daemon thread is detached; when one ever started the exit does not collect cycles. The entry of a program with a Thread
    returns the status after the wait instead of calling `exit` from inside, and every `sys.exit` is the S3c SystemExit
    unwinding (`_Gen.unwind_exit` is true for a threaded program).
  - *Counts*: a program with a Thread defines `TPA_THREADS`, so every count (str, list, dict, instance, big int) is atomic:
    T1a has no escape analysis (T1b), and the strs and Locks that cross are the only shared objects. A Lock-only program
    does not define it.
  - *Output*: a `print` takes the C stream lock of standard output from its first piece to the newline (everything that can
    fail or allocate is made first, a failure inside gives the lock back), so a line is never torn between threads; the
    thread report takes the standard-error stream lock for the header and the final line. CPython does not tear less: its
    own lines can interleave inside a `print(a, b)`, which is why the torn-print test computes the expected multiset by hand.
  - *Open decision 1* (the header line): printed. It is one macro, `TPA_THREAD_EXC_HEADER`, at the top of the runtime header
    (`-DTPA_THREAD_EXC_HEADER=0` or one edit writes the final line only); a test pins that it is the only place.
  - *Arguments*: `int`, `float`, `bool`, `str`, `str | None` and `Lock` parameters take any expression (the call is checked
    as a direct call, so a wrong type is the existing `aot/call`, not `aot/thread-args`); a parameter of any other type
    needs a syntactically fresh argument (a list or dict display or comprehension, `[x] * n`, a class instantiation), else
    `aot/thread-share`. After the types are known the emitter refuses a carrier that holds anything but scalars, strs,
    Locks, flat lists and dicts of those, or an instance whose fields are all scalars or strs (`C(shared_list)` would alias
    it) with `aot/thread-share`, and an instance of a cyclic-capable class with `aot/thread-cycle` (the collector belongs to
    one thread). A thread that uses a cyclic-capable class inside itself collects its own cycles when it ends. A Thread
    handle as an argument is refused (so `join` of the current thread cannot be written; the message exists in the runtime).
  - *Refusals*: `aot/thread-api` (any other `threading` attribute, a `from threading import` of anything but Thread and
    Lock, a Thread subclass, `kwargs=` / `group=`, `daemon` / `name` / `ident` / `native_id` / `is_alive` / `run` of a
    handle, `join(timeout)`, `acquire(timeout=)`), `aot/thread-args` (target not a module function, a mismatched argument
    count, `args=` not a tuple display, positional Thread arguments, a non-constant `name=` or `daemon=`, a target parameter
    without an annotation), `aot/thread-share`, `aot/thread-cycle`, `aot/library-thread` (`aot-lib`), `aot/thread-platform`
    (`generate(..., target="wasm32")`, plus an `#error` in the runtime header for a target without a thread primitive; no wasm
    AOT target exists in the tree yet). `with lock:` stays `aot/statement` (named `with`) until T1b. A refused Thread call is
    left in place, so the program check may add `aot/call` and `aot/keyword` findings for it beside the real one.
  - *Not in T1a*: `aot/thread-start-site` (no module slots exist yet, so no start can see an unassigned one), the escape
    analysis, container locks and `Event`. A locals list of handles needs its annotation (`ts: list[threading.Thread] = []`),
    as every list of instances does; a method call on a list element (`locks[i].acquire()`) is the existing restriction, so a
    test binds the element to a name first.
  - *Tests*: 63 in `test_aot_tier_t1a.py`: `threaded_diff()` compares status and stdout exactly and stderr as the reduced
    multiset; the torn-print case computes its multiset by hand; a mutant whose `join` returns at once changes the output
    and is caught; the whole module also runs under `TP_SANITIZE=1` (ASan and UBSan). The existing sanitizer helper cannot
    build with ThreadSanitizer (it adds `address,undefined` only); a stress program (20-thread lock chain, str sharing, fresh
    list transfer, failing and exiting workers, 300 detached-style starts) was built by hand with `-fsanitize=thread` on
    macOS (clang) and ran with no report. LeakSanitizer exists only on Linux, so the leak check of handles, arguments and
    exceptions is the CI sanitizer job's.

- **T1b as built (agent proposal, not owner-confirmed; `test_aot_tier_t1b.py`, `test_aot_threads_stress_t1b.py`).** What
  landed on top of T1a, and where it differs from the design above. Shared objects are accepted; a program without a `Thread`
  generates the C it generated before (T1a pins hashes).
  - *Analysis* (`aot/escape.py`, run by the emitter only when the program has a `Thread`): the Andersen points-to analysis of
    the design, on the desugared module. Allocation sites are list, dict and set displays, comprehensions, `[x] * n`,
    class instantiations, `Lock()` and the Thread handle; a method call is resolved by the method name over every class
    that has it (types are not needed for soundness); a carrier's `run` is called by the runtime, so its `self` is seeded.
    Roots: R1 (an argument of a `Thread`), R2 (a module slot a thread target reads; it travels as an argument, so the
    root is read off the arguments, with its own report text), R3 (`Lock` and Thread sites), R4 (closure over fields and
    elements). `aot.explain_shared(entry)` and `python -m typedpython aot-build ENTRY.py --report` print, per site,
    `heap-rc (shared)` with the first root and its line, or `heap-rc (local)`, or `transfer`.
  - *Deviation, contexts*: there are no `M` / `T_k` / MANY contexts. They are only needed for R2, and a slot reaches a thread
    only through an argument here, so R1 and R2 cover it. A thread whose arguments are all fresh and content-free
    (`args=([0] * n, k)`) keeps its transfer; a fresh object that holds any reference (`C(row)`, `[a, b]` of instances) is
    not a transfer, because the reference may also be held by the creator.
  - *Deviation, counts*: reference counts of a threaded program are still all atomic (T1a's mode). Splitting them into atomic
    and local per site needs the emitter to pick the count macro at every retain and release; it is not done, and the
    analysis result is not used for counts. This costs speed in a threaded program only, never correctness.
  - *Deviation, locks*: the lock of a raw `list[int]` / `list[float]` / `list[bool]` and of an instance's reference fields is
    one of 64 cache-line spin flags chosen by the object's address (`tpa_lock_obj` in `tp_aot.h`), not a word in the
    object: the layout and the library ABI do not change. Every critical section touches one object, so two objects on a
    stripe only wait for each other (L1 holds). A big-capable `list[int]` and a `list[str]` use the flag they already
    carry (`tpa_int_list__lock`, `tpa_str_list__lock`), and the growable layout of a big-capable list gets that flag too (the
    `#error` stays for a library build). Element read, element store, `len`, `append`, `pop` and `print` of a shared
    list run under the lock with the bounds decided under it and IndexError raised after the unlock (L2). `len` of a
    growable shared list takes the lock too (the design had one relaxed load). A list that cannot change length reads its
    length without a lock.
  - *What a shared list may do*: the operations above and a `for` over it (an index loop). `insert`, `extend` / `+=`, `clear`,
    `sort`, `reverse`, `remove`, `del`, a slice (read or store), `index` / `count` / `in`, `+`, `*` and `==` / `<` on a raw
    or big-capable list that may be shared are `aot/thread-share` naming the operation; on a list of str only the length
    changing ones are (the reads are the pinned forms of `tp_aot_str.h`). A shared list of instances, of dicts or of lists,
    a shared dict or set (T1c) and a shared instance of a class with a field of those kinds are `aot/thread-share`; a shared
    instance of a cyclic-capable class is `aot/thread-cycle`; one of a class with `__del__` is `aot/thread-share`.
  - *Instances*: a class with a shared site is heap-rc everywhere (the allocation classifier is given the class set, so no
    site of it is virtual or region; this is per class, not per site). On a shared object a scalar field is loaded and
    stored with relaxed atomics (`tpa_fld_*`), a mutable reference field (str, container, instance, big int) under the
    stripe lock, the old value being released inside it (a deviation from L2: the release runs only runtime code that takes
    no lock). A field assigned only in `__init__` keeps the elided read (O1 rule 3 stays valid), and a read of a mutable
    field already retained into a slot, so elision is off for every load from a shared source that can change.
  - *Module slots* (decision 3, inside T1b): `NAME: T = expr` of a container, instance or Lock type (`NAME = Lock()` too)
    at module level is moved to the top of the entry block and each module function that reads it, or calls one that does, or
    starts a thread whose target does, takes it as an extra trailing parameter of the same name; calls and the `Thread`
    arguments pass it on. So the typed machinery and the analysis carry it, and there is no run-time global. A second
    assignment, `global`, a default or keyword parameter on a reader, a call of a reader with keywords and a read from a
    method are `aot/global`. `start()` outside a function or the entry block is `aot/thread-start-site`.
  - *`with lock:`* (only in a program that imports `threading`; otherwise `aot/with` as before) is `_w: Lock = expr; _w.acquire();
    try: body finally: _w.release()`, `as x` binds the result of `acquire`, `with a, b:` nests. A context expression that is not a
    Lock is the front end's type error.
  - *Not in T1b*: shared dict and set and `Event` (T1c; `Event` is `aot/thread-api`), `sort` and the other list operations
    above on a shared list, a shared list of instances, counts split by site, thread contexts.
  - *Tests*: `test_aot_tier_t1b.py` (differential with `threaded_diff`; `outcome_set` with a hand-written bound checked against
    CPython samples first; the report tests, R1 to R4 each positive and negative; refusals; a mutant whose analysis says
    nothing is shared) and `test_aot_threads_stress_t1b.py` (invariants of appends, pops, reference fields and scalar
    fields under many threads, run with `TP_SANITIZE=1`; `TP_SANITIZE=thread` is a new opt-in mode of `aot/cc.py` that builds
    with `-fsanitize=thread`, used on macOS clang).
- **T1c as built (agent proposal, not owner-confirmed; `test_aot_tier_t1c.py`, `test_aot_threads_stress_t1c.py`).** What
  landed on top of T1b, and where it differs from the design above. A program without a `Thread` still generates the C it
  generated before (the T1a hash pins and the benchmarks' generated C are unchanged).
  - *`Event`*: `threading.Event` and `from threading import Event` become `_tp_Event`, a native class like `_tp_Lock`
    (`tpa_event` in `tp_aot_thread.h`: a mutex, a condition and a flag; `set` broadcasts, `wait()` loops on the condition
    and returns True, `clear`, `is_set`). The prelude class is added only to a program that names `Event`, so no other
    program's C changes. An Event site is an R3 root in `aot/escape.py` (always shared, as a Lock); an Event may be a local,
    a field, a module slot (`ready = Event()`) or a Thread argument. `wait(timeout)` and `wait(timeout=...)` are
    `aot/thread-api`; `Event()` with an argument is `aot/thread-api`.
  - *Locks*: the two mechanisms of T1b are kept and extended. A raw `list[int]` / `list[float]` / `list[bool]`, a list of
    instances, of dicts or of lists, and an instance's reference fields use the address stripe (`tpa_lock_obj`); a
    big-capable `list[int]`, a `list[str]` and (new) a dict or a set use a flag in the object (`tpa_dict.lock`, present only
    under `TPA_SHARED` and `TPA_THREADS`, so the layout of an unthreaded program and of a library does not change). The
    emitter holds an in-object flag with `tpa_hold_io`, which records the object in a thread-local pair; the runtime's own
    lock of that object (`tpa_int_list__lock`, `tpa_str_list__lock`, `tpa_dict__lock`) is then a no-op, so a whole
    operation runs under one critical section and the runtime functions need no second, locking copy. Order (L1): stripes
    before in-object flags; two stripes in stripe order (`tpa_lock_obj2`, one lock when both fall on one stripe); two flags
    in address order (`tpa_hold_io2`); an inner flag is taken only by the runtime inside an operation on the object that
    holds it (a dict inside a list of dicts, a row inside a list of lists), so a nesting goes down the type and cannot
    cycle. An operation that would need more than two container locks at once is refused (`aot/thread-share`); none of
    the provided operations does.
  - *Shared dict and set*: every operation runs under the object's flag: `d[k]`, `d[k] = v`, `del`, `get`, `pop`,
    `setdefault`, `popitem`, `update` (both dicts, in address order), `clear`, `copy`, `in`, `len`, the views' repr,
    `==`, `set.add` / `discard` / `remove`, `|` / `&` / `-` / `^` and the comparisons (both sets), `set(list)` and
    `set(d)`. A loop over a dict reads each step under the flag; the iterator's size check is re-read there, so another
    thread's insertion or deletion gives CPython's `RuntimeError: dictionary changed size during iteration` (and a same-size
    change "dictionary keys changed during iteration"), never a crash. The loop holds its own reference to the dict.
    *Deviations*: `len` of a dict or set takes the flag instead of a relaxed atomic load (one code path, clean under
    ThreadSanitizer). The binary dict and set operations lock both operands in address order instead of pinning the other
    one. A loop over a set, its repr and `pop()` are `aot/set-order` in every AOT program (S2b), so the set iterator's
    "Set changed size during iteration" has no AOT form to show; the set tests use a set operation against a mutating
    thread instead (the result is one state of the set).
  - *The long tail of a shared list*: `insert`, `extend` / `+=`, `clear`, `sort` (the whole sort under the lock; for
    `sort(key=f)` the keys are computed first, without the lock (L3: `f` is program code), and a list whose length
    changed meanwhile gives CPython's `ValueError: list modified during sort`; a same-length store in between is
    sorted by the key of the old item, where CPython's other thread would see the list empty during the sort),
    `sorted()`, `reverse`, `remove`, `del a[i]` / `del a[i:j]`, a slice read and a slice store, `index` / `count` /
    `in`, `+`, `*`, `==` / `<` (two lists: both locks in order), `list(a)` / `a[:]`, `str(a)` and `print(a)` run under
    the list's lock. The str list's copy-sort-write-back pin is not used for a shared list. A `for x in xs` over a
    shared list (the S2a index loop) reads the length and the item in one locked step (`tpa_s_<kind>_next`), so a list
    another thread shortens ends the loop as CPython's list iterator does and never raises IndexError; the same holds
    for a loop over a shared list of instances, of dicts and of lists.
  - *Containers in containers*: a shared list of instances, of dicts and of lists is accepted. An item read retains the
    item under the list's lock (a row of a list of lists is retained into a slot of the function, where unthreaded code
    borrows it). A shared instance may have str, list, dict and list-of-lists fields; the field load retains under the
    stripe and the container's own operations take the container's lock. To make a list of lists a Thread argument, a
    class field of type `list[list[int]]` / `list[list[float]]` / `list[list[str]]` is now accepted (the carrier holds its
    arguments in fields), with `self.rows = []` and `self.names = []` for a `list[str]` field, and a loop over a local
    annotated `list[list[T]]` is lowered as one over a parameter is (S2c only saw parameters and Pyrefly-typed locals).
  - *A shared list of tuples.* A `list[tuple[...]]` is held as one list per element position (tuples.py), so a
    tuple-level operation is one operation per element list. Every operation on a list of tuples another thread may reach
    takes ONE lock that guards all its element lists: the address stripe of its first element list (`tpa_lock_obj`), the
    same object for every alias, parameter and Thread argument of the list. The thread-escape analysis answers for the
    list as one site (`aot/escape.py` maps an element list `ps__1` to `ps`), and the tuple pass, given that answer
    (`frontend.lower(..., tuple_shared=)`), writes a critical section (`ir.TupleLock`, start and end) around the element
    list statements of each operation: `append`, `insert`, `extend` / `+=`, `pop` (bound, unpacked or not), `clear`,
    `reverse`, `remove` (the search and the delete in one section), `L[i] = t`, `del`, `sort` / `sort(reverse=)` (the
    key copies and the sort) and the keyed sort, a slice, `+`, `*`, `list(L)`, the search loop of `in` / `count` /
    `index`, the repr loop of `print` / `str` / f-strings, `==` and the ordering comparisons (two lists: both locks in
    stripe order, `tpa_lock_obj2`). A whole item read inside an expression (`print(ps[i])`, `ps[i] == t`, `f(ps[i])`)
    is read into temporaries in one section just before the statement; an item read whole and bound (`t = ps[i]`, `a, b
    = ps.pop()`) is read in one section. One element of an item (`ps[i][0]`) and `len(ps)` take the lock around that one
    read. A `for a, b in ps` step reads the length and every element of the item in one section and runs the body
    outside it (CPython's list iterator: a list another thread shortens ends the loop, never an IndexError). Inside a
    section the element list operations take no lock of their own; the section runs no program code, prints nothing and
    takes no other container lock (the emitter checks the C it wrote for each section and refuses otherwise), a failure
    gives the lock back first (L2), and an old element a store or a `del` drops is released inside it, as for the other
    containers. A list of tuples field of a shared instance is one field per element position: binding it (`xs = o.ps`)
    and storing it (`o.ps = ys`) take the instance's stripe for all the element fields at once. A list of tuples the
    analysis keeps in one thread takes no lock, and a program without a Thread gets the C it got before.
    *Deviation*: an item of a shared list of tuples read whole inside a statement is read before the statement runs, so a
    program call evaluated earlier in the same statement (which could change the list) or a `while` condition
    (evaluated again at every step) is refused (the tuple pass leaves the function uncompiled, `aot/front-end`, with the
    message "bind the item to a name first"); comparing a shared list of tuples in an expression is read the same way.
  - *Releases under a lock (L2 deviation, as T1b's fields)*: an old element overwritten by a store, the items dropped by
    `clear` / `del` / a slice store and an old field value are released inside the critical section. The release runs
    only runtime code that takes no lock (a str, a list or dict of scalars and strs, an acyclic instance without
    `__del__`). With PR-D1 (acyclic `__del__`) a class with a finalizer compiles, so the batch that lands D1 with T1 keeps
    this safe by refusing to share one: an instance of a class with `__del__`, or of a class whose fields may hold one, that
    may be shared between threads (an argument, an element of a shared list, a field of a shared object) is
    `aot/thread-share` naming the root, so no shared container or field ever drops such an object under its lock
    (`test_aot_del_threads.py`). Inside one thread, and as a fresh Thread argument (a transfer), such an instance is
    accepted: the hidden name T1a hoists the argument into is deleted right after the `Thread(...)` statement (only for such
    a class, so every other program's C is unchanged), so the carrier holds the only reference, as CPython's `_args`, and
    the finalizer runs on the thread when the target returns, before `join` returns.
  - *Lint (L1 to L3)*: `test_aot_tier_t1c.py` scans the runtime headers for every span from a container lock to its unlock
    and fails on a call of program code (`tpf_`), a program Lock or Event, a join, a condition wait, a sleep, a counted
    release or `free`; it checks that the two-lock functions order by address, and the same rules on the helpers the
    emitter writes into a program.
  - *Found on the way (fixed)*: in an unthreaded program, `r = m.pop()` of a list of lists inside a loop released the
    previous row twice (the pop's out slot still held the row moved to `r`, and `pop` releases what the slot holds).
    `ev_ListPop` now empties the slot before every pop, threaded or not; `test_aot_tier_s2c.py`
    `test_popping_bound_rows_in_a_loop_releases_each_row_once` runs it under AddressSanitizer.
  - *The threads subset after T1c*: `threading.Thread(target=f, args=(...), name=..., daemon=...)` with `start()` and
    `join()`; `Lock` with `acquire()` / `acquire(blocking)`, `release()`, `locked()` and `with lock:`; `Event` with `set()`,
    `clear()`, `is_set()` and `wait()`; every container kind of the AOT mode shared between threads, a list of tuples
    included; module slots of those types. *Every refusal*: `aot/thread-api` (any other `threading` or `_thread` name, a
    Thread subclass, `kwargs=` / `group=`, `daemon` / `name` / `ident` / `native_id` / `is_alive` / `run` of a handle,
    `join(timeout)`, `acquire(timeout=)`, `Event.wait(timeout)`, an argument to `Lock()` or `Event()`), `aot/thread-args`
    (target not a module function, an argument count mismatch, `args=` not a tuple display, positional Thread arguments, a
    non-constant `name=` or `daemon=`, a target parameter without an annotation), `aot/thread-share` (an operation needing more
    than two container locks, or a container lock inside the section of a list of tuples), `aot/front-end` for an item
    of a shared list of tuples read whole after a program call in the same statement or in a `while` condition, `aot/thread-cycle` (an instance of a cyclic-capable class
    crossing threads), `aot/thread-start-site` (`start()` outside a function or the entry block), `aot/global` (the module
    slot forms of T1b), `aot/library-thread` (`aot-lib`), `aot/thread-platform` (wasm).
  - *Tests*: `test_aot_tier_t1c.py` (differential with `threaded_diff`; racy programs with `outcome_lines`, each predicate
    checked against CPython 3.15t first; refusals; the lint) and `test_aot_threads_stress_t1c.py` (dict, set and list
    churn, a str sort against appends, a list of lists and dict fields churn, an Event ping-pong; run plain, with
    `TP_SANITIZE=1` and with `TP_SANITIZE=thread`). A shared list of tuples: `test_aot_tier_t1c.py` (appends from many
    threads, every operation in a worker, whole items under a racing reader, a loop against pops, a list of tuples field
    of a shared instance, the one escape site, the lint of its sections) and `test_aot_threads_stress_t1c.py` (appends,
    inserts, pops and a sort against readers; every item seen is whole).

#### 4.4.2 Design for PR-T1d: `queue` and timed waits

Design for T1d (agent proposal, written 2026-12-11; **not owner-confirmed**, leader review pending). T1 decision 2 (section
4.4.1) asked which synchronisation primitives beyond `Lock` and `Event` are in 1.0 and named `queue.Queue` the most asked
for; it was never answered. T1d proposes `queue` plus the timed waits that `queue` needs anyway, which also lift three
T1a/T1c refusals (`join(timeout)`, `acquire(timeout=)`, `Event.wait(timeout)`). Facts below were measured on CPython
3.15.0rc1 free-threaded (macOS arm64).

**CPython facts the output must match.**

- `queue.Empty` is `_queue.Empty` (the C module's class): an uncaught one prints the final line `_queue.Empty`,
  `type(e).__name__` is `Empty`, `str(e)` is `''`. `queue.Full` and `queue.ShutDown` (3.13+) are defined in `queue.py`:
  uncaught lines `queue.Full` and `queue.ShutDown`. All three derive from `Exception` directly.
- `get_nowait()`, `get(False)` and `get(True, t)` past the timeout raise `Empty()`; `put_nowait(x)`, `put(x, False)` and
  `put(x, True, t)` on a full queue raise `Full()`.
- A negative timeout is `ValueError("'timeout' must be a non-negative number")`, for both `get` and `put`; one call too
  many of `task_done()` is `ValueError('task_done() called too many times')`.
- `maxsize <= 0` is unbounded (`Queue(-5)` takes any number of items and `full()` is False); `maxsize` is a plain
  attribute.
- After `shutdown()`, `put` raises `ShutDown`; `get` returns the remaining items and then raises `ShutDown`;
  `shutdown(immediate=True)` drops the items, wakes every waiter, and lets `join()` return.
- Order is FIFO for `Queue`, LIFO for `LifoQueue`, smallest first for `PriorityQueue` (heapq), and FIFO for
  `SimpleQueue`, which has no `maxsize`, `task_done`, `join` or `shutdown`. CPython does not promise which of several
  waiting getters gets an item, and AOT does not promise it either: tests judge such programs by outcome predicates, as in
  T1c.

**Accepted subset.**

1. `import queue` and `from queue import Queue, LifoQueue, PriorityQueue, SimpleQueue, Empty, Full, ShutDown`.
2. A queue's element type comes from an annotation, as a list's does: `q: queue.Queue[int] = queue.Queue()`, a
   parameter `q: Queue[Job]`, or a field. A queue with no element type anywhere is `aot/thread-queue-type`.
3. `Queue(maxsize)` takes an `int` expression or nothing; `SimpleQueue()` takes nothing.
4. Methods:
   - `put(x)`, `put(x, block)`, `put(x, block, timeout)`, and the same arguments by keyword.
   - `get()`, `get(block)`, `get(block, timeout)`, and the same arguments by keyword.
   - `put_nowait`, `get_nowait`, `qsize`, `empty`, `full`.
   - `task_done`, `join`, `shutdown()` and `shutdown(immediate)`.
   - The `maxsize` attribute.
   - A timeout is an `int`, a `float` or `None`.
5. Element types are every kind a shared list holds in T1b/T1c:
   - `int`, `float`, `bool`, `str`, `str | None`, `bytes`.
   - Instances of compiled classes.
   - `Lock`, `Event` and queues themselves.
   - Tuples of those, and lists, dicts and sets.

   `PriorityQueue` also needs elements that `<` compares in AOT: `int`, `float`, `str`, and tuples of those, compared
   lexicographically; any other element type is `aot/thread-queue-type`.
6. `except queue.Empty`, `except queue.Full`, `except queue.ShutDown`, and the same names imported bare. The three
   classes are also caught by `except Exception`.
7. Timed waits elsewhere:
   - `Thread.join(timeout)`.
   - `Lock.acquire(blocking, timeout)` and `Lock.acquire(timeout=t)`, which return a bool.
   - `Event.wait(timeout)`, which returns the flag.

   As measured:
   - `acquire(True, -1)` waits forever, since -1 is the default.
   - Any other negative timeout of `acquire` is `ValueError('timeout value must be a non-negative number')`.
   - A timeout with `blocking=False` is `ValueError("can't specify a timeout for a non-blocking call")`.
   - `join` and `wait` treat a negative timeout as 0.
   - `SimpleQueue` has only `put`, `put_nowait`, `get`, `get_nowait`, `qsize` and `empty`.

**How it is built.**

- *Desugar (aotthreads.py).* As `Lock`, `Event` and `Thread` are, each queue class becomes a compiled class added to the
  program only when the program names it.
  - There is one class per element kind: `_tp_Queue_<k>`, `_tp_LifoQueue_<k>`, `_tp_PriorityQueue_<k>` and
    `_tp_SimpleQueue_<k>`, where `<k>` is the mangled kind name used by the list kinds.
  - Each class's methods are written in Python in the prelude: a `list[T]` field `items`, a head index (so `get` is O(1)
    amortised, and the list is compacted when the head passes half), `maxsize`, `unfinished` and `is_shutdown`, and one
    native monitor field.
  - The classes are compiled by the AOT compiler itself, so element counting, release and the collector rules are the
    ones every list already has.
  - Keyword arguments and the optional `block`/`timeout` arguments are filled in at the call site by the desugar, since
    AOT has no default parameter values.
- *Native monitor (tp_aot_thread.h).* `tpa_qmon` holds one mutex and three conditions (`not_empty`, `not_full`,
  `all_tasks_done`), as CPython's `Queue` does. It has `enter`, `leave`, `wait(cond, deadline)`, `notify(cond)` and
  `notify_all(cond)`.
  - Deadlines use a monotonic clock:
    - Linux: `pthread_cond_timedwait` with `CLOCK_MONOTONIC` set through `pthread_condattr_setclock`.
    - macOS: `pthread_cond_timedwait_relative_np`.
    - Windows: `SleepConditionVariableSRW`, with the remaining milliseconds recomputed after each wake.
  - A wake before the deadline re-checks the predicate, as CPython's `Condition.wait_for` does.
  - The same timed wait gives `join(timeout)` (the thread's done condition), `acquire(timeout)` (a timed wait on the lock's
    condition) and `Event.wait(timeout)`.
- *Exceptions.* `Empty`, `Full` and `ShutDown` are prelude exception classes of S3d, with the qualified names `_queue.Empty`,
  `queue.Full` and `queue.ShutDown` in `TPA_EXC_USER_QUALS` and the bare names in `type(e).__name__`.
- *Sharing and escape (escape.py).*
  - A queue object is a synchronisation object like `Lock`: it may be a Thread argument, a module slot, a field or a
    list element, and its own state is guarded by its monitor, not by stripe locks.
  - An element passed to `put` escapes to every thread that can reach the queue. So an instance of a cyclic-capable class
    is `aot/thread-cycle` and an instance of a `__del__` class is `aot/thread-share`, as for a shared list.
  - A container element becomes a shared container, under the T1b/T1c locks.
- *Lock rules.* L1 to L3 gain the monitor: no monitor wait inside a container lock, and no container lock held across a
  monitor wait. `put` and `get` take only the monitor, and release a replaced or dropped element after `leave`.
  `shutdown(immediate=True)` releases the dropped items after `leave`. The T1c lint scans the new runtime functions.

**Refusals.**

- `aot/thread-queue-type`: a queue without an element type, or a `PriorityQueue` of an element type that `<` does not
  compare.
- `aot/thread-api`:
  - A subclass of a queue class.
  - The internal attributes `queue`, `mutex`, `not_empty`, `not_full`, `all_tasks_done`, `unfinished_tasks`, `_put`,
    `_get`, `_qsize` and `_init`.
  - `queue.Queue` used as a value other than a constructor call or an annotation.
- `aot/library-thread`: a queue anywhere in an `aot-lib` build. Threads are refused there.
- Everything T1a to T1c refuses stays refused.

**Tests.**

- `test_aot_tier_t1d.py`:
  - Differential with `threaded_diff`: producer and consumer, many producers into one consumer, the `maxsize` back
    pressure, `task_done` with `join`, `shutdown` in both forms, LIFO, priority and `SimpleQueue` order, `get_nowait` on
    empty and `put_nowait` on full, and every uncaught line.
  - Timeouts through outcome predicates checked against CPython 3.15t first, for example "`Empty` after at least the
    timeout".
  - The refusals.
  - The lint of the monitor functions.
- `test_aot_threads_stress_t1d.py`: a work queue with N producers and M consumers that sums every item exactly once, and a
  bounded queue under churn. It runs plain, with `TP_SANITIZE=1` and with `TP_SANITIZE=thread`.
- On Windows, the timed wait is checked by the same tests (the shard job). MinGW compiles the monitor in
  `test_threaded_c_compiles_for_windows_with_mingw`.

**Decisions this step needs (agent proposal).**

1. Is `queue` (all four classes) in 1.0, together with the timed waits? This is T1 decision 2. Proposed yes: the work is one
   native monitor plus prelude classes over the existing list machinery.
2. `PriorityQueue` limited to elements that AOT can order (numbers, `str`, tuples of those). Proposed yes; an instance
   element with `__lt__` waits for user rich comparison in AOT.
3. Wake order of several waiters: no promise beyond CPython's (none). Proposed yes.
4. One PR (T1d) after the `__del__` + T1 batch is on develop. Proposed yes.

- **T1d as built (agent proposal, not owner-confirmed; `test_aot_tier_t1d.py`, `test_aot_threads_stress_t1d.py`).** What
  landed, and where it differs from the design above.
  - *Timed waits*: one monotonic deadline wait, `tpa_cnd_wait_until` (Linux: `CLOCK_MONOTONIC` condition attribute;
    macOS: `pthread_cond_timedwait_relative_np` against `CLOCK_UPTIME_RAW`; Windows: `SleepConditionVariableSRW` with the
    remaining milliseconds). A timeout is converted as CPython converts it: NaN is `ValueError('Invalid value NaN (not a
    number)')`, a value past the 64-bit nanosecond clock is `OverflowError('timestamp out of range for C PyTime_t')`,
    `Lock.acquire` and `join` round away from zero and check `PY_TIMEOUT_MAX` (`OverflowError('timeout value is too
    large')`), `SimpleQueue.get` rounds up. The checks run in CPython's order (`join` of a thread not started is the
    RuntimeError first; `join(nan)` of a finished thread is still the ValueError). An `int` timeout goes through
    `float()` (AOT has no int to float parameter conversion), so an int past 2**53 is rounded first.
  - *NaN in `Condition.wait`*: CPython 3.15.2 (the release the CI runs) passes a timeout that is not `<= 0` to the
    waiter's `acquire`, so `Event.wait(nan)` of a clear event and a queue's timed `get`/`put` that would wait raise
    `ValueError('Invalid value NaN (not a number)')`; 3.15.0rc1 tried the waiter once and gave False (a queue spun). The
    runtime follows 3.15.2 (CI 48681479052; `test_nan_timeouts_raise_as_cpython_3_15_2`, skipped on a CPython without
    the check).
  - *Event.wait*, found on the way (fixed): it waited for the flag, so a `set()` followed at once by `clear()` could
    leave a waiter blocked for ever; CPython's waiter returns True. The event now counts its sets and a waiter returns
    when the count moves (`test_event_wait_returns_after_a_set_even_when_cleared_at_once`, red first).
  - *Monitor*: `tpa_qmon` (one mutex, three conditions) as designed; a queue's list field also takes its stripe lock
    inside the monitor (the generated field code always does; the lint holds, since nothing waits under a stripe lock).
    A wait with a timeout that is not positive unlocks, yields and relocks, as CPython's `Condition.wait(0)` does.
  - *Prelude*: each queue class's list field and its element methods are named after the class (`_tp_items_Queue_int`,
    `_tp_put_Queue_int`, `_tp_get_Queue_int`): the front end keys a list of tuples field and a method with a tuple
    parameter by name, so two queue classes may not share those names. The type checker's spelling of a queue type
    (`queue.Queue[int]`, `_queue.SimpleQueue[prog.Job]`) maps to its class (`aotthreads.SPELLED`), and the probes of a
    comprehension spell a rewritten call as the program wrote it, so `[q.get() for _ in range(n)]` is typed.
  - *Element types*: a queue (every family) holds `int`, `float`, `bool`, `str`, `bytes`, `str | None`, sets (every set
    kind AOT has; the tests take `set[int]`, `set[str]` and `set[bytes]`), instances, `Lock`,
    `Event`, queues, tuples, lists and dicts. A `PriorityQueue` takes `int`, `float`, `str`, `bytes` (lexicographic, as
    CPython), sets (`<` is the proper subset test; the heap makes CPython's calls in CPython's order, so the same items
    come out) and tuples of `int`, `float` and `str`. An instance of a `__del__` class is `aot/thread-queue-type` rather
    than `aot/thread-share`: the FIFO keeps a consumed item until it compacts its list, so the destructor would run later
    than CPython's. A shared queue whose items may hold it again (a cyclic-capable element class) is `aot/thread-cycle`.
    - The new kinds of a queue's list are built in the list machinery, so they also work outside queues: a class field
      `list[bytes]` or `list[str | None]` is a counted `tpa_str_list` as the `list[str]` field is (kind-1 items, or items
      that may be NULL), with the same operations and the same limits (`x in o.f`, `o.f.sort()`, `o.f[i] = v` and `==`
      on a field are not compiled, as for `list[str]`; bind the field to a name). `xs[i] = b` of a `list[bytes]` is
      compiled. A `str | None` method parameter takes `None`, as a module function's does. `list[set[T]]` is a list of
      dicts whose kinds are a set's (a local, a parameter, a return, a field); its repr (it would list each set in its
      table's order, `aot/set-order`) and its ordering (`xs < ys`, `xs.sort()`) are refused.
    - A set put into a queue is shared with every thread that holds the queue (R4, through the queue's list), so its
      operations take its in-object lock (T1c). Found on the way (fixed): the escape analysis did not bind a call of a
      queue's method to the prelude method, so no item of a queue (a dict, a list, an instance) was shared with the
      consumer and its operations ran unlocked (`test_queue_item_is_shared_with_the_consumer`, red first).
  - *Tuples with floats ordered (agent proposal, not owner-confirmed)*: `<`, `<=`, `>`, `>=` of tuples with float
    elements, in and out of a queue, as measured on CPython 3.15t. The tuple pass finds the first position whose pair is
    unequal (`!=`, so -0.0 equals 0.0 and the next element decides) and orders that pair; an `int` against a `float` is
    compared exactly, as every scalar comparison is (`(2**53 + 1, "a") < (2.0**53, "b")` is False). A NaN against a
    number is unequal and orders False either way, as in CPython. Two NaNs at one position have no answer AOT can give:
    CPython tests each pair by identity first, so one NaN object at both sides is equal there and the next position
    decides (`nan = float("nan"); (nan, 1) < (nan, 2)` is True), two NaN objects are unequal and the order is False
    (`(float("nan"), 1) < (float("nan"), 2)` is False), and the heap order of `(nan, i)` items differs between the two.
    A compiled program does not track float objects, so the pair test `tpa_nan_pair` stops the program there:
    `aot/identity: two tuples ordered with a NaN at the same position on both sides ...` on standard error, status 1,
    after the output written before it. This is the one remaining difference from CPython in this area: CPython would go
    on (with an answer that depends on object identity); AOT stops rather than give a possibly different answer. `==`
    and `!=` of tuples with a float element, `in` of one, and the comparison of lists of such tuples stay
    `aot/identity` at compile time. A tuple with a `bytes` element is not an AOT type yet (`aot/type`, the tuple pass
    splits only `int`, `float`, `bool`, `str` and instances), so a `PriorityQueue` of such tuples is not accepted.
  - *Existing limits that show here*: a `get` of a tuple queue is unpacked or bound (`k, v = q.get()`), as any method
    returning a tuple; a method of a `get` result is called on a bound name (`ev = q.get(); ev.is_set()`). `xs =
    o.method()` of a list now binds the list a method returns (it took only module functions).
  - *Library and wasm*: `import queue` alone is refused with its own name (`aot/library-thread`, `aot/thread-platform`).
  - *The threads subset after T1d*: the T1c subset; `join(timeout)`, `acquire(blocking, timeout)` /
    `acquire(timeout=t)` and `Event.wait(timeout)`; `queue.Queue`, `LifoQueue`, `PriorityQueue`, `SimpleQueue` with
    `put`, `get`, `put_nowait`, `get_nowait`, `qsize`, `empty`, `full`, `task_done`, `join`, `shutdown`, `maxsize`,
    `is_shutdown` and `Empty`, `Full`, `ShutDown`. *Refusals added*: `aot/thread-queue-type` (no element type, a family
    mismatch between annotation and constructor, a `__del__` class element, a `PriorityQueue` element AOT does not
    order: a dict, a list, `str | None`, an instance),
    `aot/thread-api` (a queue subclass, the internals, `SimpleQueue.maxsize`, a method a family lacks, `acquire(timeout=None)`,
    more arguments or out-of-order keywords with side effects). `join(timeout)`, `acquire(timeout=)` and
    `Event.wait(timeout)` leave the T1c refusal list.
  - *Tests*: `test_aot_tier_t1d.py` (timed forms and errors differential; timed waits and queue timeouts by outcome
    predicates checked against CPython 3.15t; queue order, Full, Empty, shutdown, checked timeouts, every uncaught line,
    element kinds, refusals) and `test_aot_threads_stress_t1d.py` (N producers and M consumers each item once, bounded
    LIFO and priority churn with timed puts and gets, `task_done`/`join` then an immediate shutdown, a SimpleQueue with
    timed Event and Lock waits; plain, `TP_SANITIZE=1`, `TP_SANITIZE=thread`). The T1c lint forbids the timed waits and
    the monitor under a container lock, and MinGW compiles both. The element kinds and the float tuple order:
    `test_queue_bytes_optional_str_and_set_elements`,
    `test_priority_queue_orders_bytes_float_tuples_and_sets`, `test_priority_queue_two_nans_at_one_position_stop_the_program`,
    `test_queue_item_is_shared_with_the_consumer` (t1d), `test_shared_set_items_bytes_optional_str_and_float_tuples`
    (stress), `test_list_of_optional_str_field` and the float tuple order tests (s2a), `test_list_of_sets_local_and_field`
    and its refusals (s2b), `test_list_of_bytes_field_and_item_store` (s2c); each red first.

#### 4.4.3 Design for PR-T1e: RLock, Condition, Semaphore, BoundedSemaphore, Barrier

Design for T1e (agent proposal, written 2026-12-11; **not owner-confirmed**, leader review pending). T1 decision 2 (section
4.4.1) asked which synchronisation primitives beyond `Lock`, `Event` and (T1d) `queue` are in 1.0. T1e adds the five that
are left in `threading` and that a program with threads reaches for next. Facts below were measured on CPython 3.15.2
free-threaded (the release the CI runs) and checked against 3.15.0rc1t (macOS arm64); where the two differ the text says so.

**CPython facts the output must match.**

- *Types and names.* `RLock` is `_thread.RLock`; `Condition`, `Semaphore`, `BoundedSemaphore` and `Barrier` are classes of
  `threading`, written in Python. `threading.BrokenBarrierError` derives from `RuntimeError`; an uncaught one prints the
  final line `threading.BrokenBarrierError` (its `str` is empty), and `type(e).__name__` is `BrokenBarrierError`.
- *RLock.* `acquire(blocking=True, timeout=-1)` is `Lock.acquire` with the owner's re-entry: the same thread acquires again
  without waiting and must release once for each acquire. The conversions and their errors are those of `Lock.acquire`
  (T1d): `ValueError("can't specify a timeout for a non-blocking call")`, `ValueError('timeout value must be a
  non-negative number')` for a negative timeout other than -1, `ValueError('Invalid value NaN (not a number)')`,
  `OverflowError('timestamp out of range for C PyTime_t')`, and `acquire(timeout=None)` is a `TypeError`. `release()` of a
  lock that is free, or held by another thread, is `RuntimeError('cannot release un-acquired lock')` (a plain `Lock`
  says `release unlocked lock` and may be released by any thread). `locked()` is True while any thread holds it.
- *Condition(lock=None).* With no lock it makes an `RLock`; the lock given must be a `Lock` or an `RLock`. Its `acquire`,
  `release` and `locked` are the lock's, and `with cond:` is `with lock:` (the `as` target is True).
  - `wait(timeout=None)` first checks the lock is owned: for an RLock, by the calling thread; for a Lock, by anybody
    (`_is_owned` tries `acquire(False)`). Else `RuntimeError('cannot wait on un-acquired lock')`. `notify` and `notify_all`
    say `cannot notify on un-acquired lock`. `wait_for` calls its predicate first, so it raises the `wait` error only when
    the predicate is false.
  - `wait` releases the lock completely (an RLock at any recursion depth) and takes it back with the depth restored,
    also when it raises. It returns True when it was notified, False on a timeout. A timeout <= 0 does not block and
    gives False; a NaN is `ValueError('Invalid value NaN (not a number)')` and +inf or 1e300 is `OverflowError('timestamp
    out of range for C PyTime_t')` (**3.15.2**: 3.15.0rc1 gives False for NaN and, in the loops below, spins), after the
    lock was released and taken again.
  - `notify(n=1)` wakes at most n waiters in the order they began to wait and is a no-op for n <= 0 or no waiter;
    `notify_all()` wakes all. A notified waiter is not guaranteed to run before another thread takes the lock.
  - `wait_for(predicate, timeout=None)` is the loop `result = predicate(); while not result: (timeout: endtime on the first
    pass, waittime = endtime - monotonic() later, break when <= 0); wait(waittime); result = predicate()` and returns the
    last result.
- *Semaphore(value=1) and BoundedSemaphore(value=1).* A negative value is `ValueError('semaphore initial value must be >=
  0')`. `acquire(blocking=True, timeout=None)`: `blocking=False` with a timeout (even 0) is `ValueError("can't specify
  timeout for non-blocking acquire")`; it returns True after taking one unit, False when the value is 0 and it is not
  blocking or the timeout has passed. A negative timeout is a timeout of 0. The waits are `Condition.wait`'s, so NaN and
  huge timeouts raise as above, only when it would wait. `release(n=1)`: n < 1 is `ValueError('n must be one or more')`;
  it adds n and wakes n waiters. `BoundedSemaphore.release` of more than the initial value is `ValueError('Semaphore
  released too many times')` (checked before the value is changed, after the n check). `with sem:` acquires and releases
  (the `as` target is True). No `Semaphore` has a maximum other than the bounded one.
- *Barrier(parties, action=None, timeout=None).* `parties < 1` is `ValueError('parties must be >= 1')`. `wait(timeout=None)`
  (None: the barrier's timeout) returns the arrival index 0..parties-1 (the thread that trips the barrier gets
  parties-1); the thread that trips it first runs `action()` while holding the barrier's lock; an exception of the action
  breaks the barrier and propagates from that thread's `wait`. A timeout (<= 0 included, also the barrier's own) breaks
  the barrier and raises `BrokenBarrierError` in the waiter; every other waiter of that generation gets
  `BrokenBarrierError` too, and so does every later `wait` until `reset()`. `abort()` breaks it; `reset()` makes waiting
  threads raise and returns it to the initial state. `parties`, `n_waiting` (0 unless filling) and `broken` are read
  without a lock. A NaN is the `ValueError` above (the barrier is not broken by it).

**Accepted subset.**

1. `import threading` with `threading.RLock`, `Condition`, `Semaphore`, `BoundedSemaphore`, `Barrier`,
   `BrokenBarrierError`, and the same names from `from threading import ...`, also as annotations (`threading.RLock`,
   `threading.Condition`, ...).
2. Constructors: `RLock()`; `Condition()` and `Condition(lock)`, where `lock` is an expression of known class `Lock` or
   `RLock` (a name, parameter, field or call whose annotation or constructor says it; the class is read the way T1d reads a
   queue's); `Semaphore()`, `Semaphore(v)`, `BoundedSemaphore(...)` with an `int` `v`; `Barrier(parties)`,
   `Barrier(parties, action, timeout)` and keywords, with `action` the name of a module-level function of no parameters and
   `timeout` a number or None. Each is a value like a `Lock`: a local, a parameter, a field, a list element, a module slot, a
   `Thread` argument.
3. Methods:
   - RLock: `acquire()`, `acquire(blocking)`, `acquire(blocking, timeout)` and keywords (as `Lock`), `release()`, `locked()`,
     `with`.
   - Condition: `acquire`/`release`/`locked`/`with` as its lock; `wait()`, `wait(timeout)`; `wait_for(pred)`,
     `wait_for(pred, timeout)` where `pred` is the name of a module-level function of no parameters returning a bool (it
     reads module slots, T1b); `notify()`, `notify(n)`, `notify_all()`.
   - Semaphore, BoundedSemaphore: `acquire()`, `acquire(blocking)`, `acquire(blocking, timeout)` with a `float`, `int` or
     None timeout and keywords; `release()`, `release(n)`; `with`.
   - Barrier: `wait()`, `wait(timeout)`; `abort()`; `reset()`; `parties`, `n_waiting`, `broken`.
4. `except threading.BrokenBarrierError`, the bare name, and `except RuntimeError` (it is one); `except Exception`.

**How it is built.**

- *RLock* shares `tpa_lock` (tp_aot_thread.h) with `Lock`: the block gains `owner` (a per-thread address, the thread-local
  `tpa_tid`) and `count`, used only when it was made recursive. `_tp_RLock` is a compiled native class like `_tp_Lock`;
  the acquire path is the T1d one with the predicate "free, or owned by me".
- *Condition* is a native class over `tpa_cond`: a mutex, a FIFO list of waiter records (each its own condition variable,
  on the waiter's stack), and a counted reference to the lock's `tpa_lock` (the block is reference-counted, so a
  `Condition(lock)` keeps it alive without the compiled object). `wait` appends its record, releases the lock completely
  (saving the depth), waits for its record to be notified or the deadline (T1d's monotonic deadline), takes itself off the
  list if it timed out, and takes the lock back with the depth restored, also on an error. `notify(n)` marks and signals
  the first n records. The timeout conversion and its errors are `Condition.wait`'s of 3.15.2 (`tpa_timeout_ns`,
  `tpa_timeout_max_ok`).
  - `wait_for(pred, t)` is desugared to a generated module function that holds the CPython loop and calls `pred`; the
    module slots `pred` reads travel as its extra parameters, exactly as T1b does for a thread target.
- *Semaphore, BoundedSemaphore, Barrier* are compiled prelude classes over `tpa_qmon`, as the queue classes are, whose
  methods follow threading.py line by line. A wait is `tpa_qmon_wait_s` (the same conversions as `Condition.wait`); a
  `release(n)` signals n times (the waiters re-check their predicate). `BrokenBarrierError` is a prelude exception class of S3d
  with the qualified name `threading.BrokenBarrierError` and the base `RuntimeError`. A Barrier's `action` is held as the
  number of the function in a generated dispatcher method (a program has no function values).
- *Sharing and escape.* A new kind of site, `Sync`, stands for all five: shared by every thread that holds it (R3), a Thread
  argument or element like a `Lock`. Their own state is guarded by their own mutex, not by stripe locks.
- *Lock rules.* No container lock is held across a wait of these classes; a Barrier's action runs with the barrier's mutex
  held (as CPython holds the condition lock), the order being the barrier's mutex, then a container lock if the action
  uses one, as a queue's monitor and its list. The T1c lint scans the new runtime functions.

**Refusals.**

- `aot/thread-api`:
  - A subclass of one of the five, `notifyAll`, `Condition.wait_for` with anything but a module-level function name
    (a lambda makes a closure, which the AOT mode does not have), `Condition(x)` where `x` is not known to be a `Lock`
    or `RLock`, `acquire(timeout=None)` of an RLock.
  - The internals `_lock`, `_cond`, `_value`, `_waiters`, `_is_owned`, `_release_save`, `_acquire_restore`, `_state`,
    `_count`, `_parties`, `_initial_value`.
  - A Barrier `action` that is not the name of a module-level function of no parameters, or that reads a module slot (a
    method cannot take a slot as a parameter).
- `aot/thread-args`: the wrong number of arguments of a constructor or a method.
- `aot/library-thread`, `aot/thread-platform`: as every other threads class.
- Everything T1a to T1d refuses stays refused.

**Tests.**

- `test_aot_tier_t1e.py`: differential (`threaded_diff`) for each primitive: errors and messages, re-entry and depth of an
  RLock across `wait`, producer/consumer on a Condition with `wait`, `wait_for`, `notify(n)`, `notify_all`, semaphores as
  a bounded pool and as a gate, a Barrier with and without an action, abort, reset, a timeout breaking the barrier, every
  uncaught line, the refusals, and the lint of the new runtime functions. Timeouts and NaN behaviour by outcome predicates
  checked against 3.15.2 (NaN tests skipped on a CPython without the 3.15.2 check, as T1d).
- `test_aot_threads_stress_t1e.py`: outcome-set predicates for a counter under an RLock with re-entry, a Condition-based
  bounded buffer, a semaphore pool never above its size, a barrier over many generations, and a `notify_all` storm. It runs
  plain, with `TP_SANITIZE=1` and `TP_SANITIZE=thread`, as T1d's does.
- MinGW compiles the new runtime (`test_threaded_c_compiles_for_windows_with_mingw`).

**Decisions this step needs (agent proposal).**

1. Are the five classes in 1.0? Proposed yes: they need one native block (`tpa_lock` extended), one new native object
   (`tpa_cond`) and prelude classes over the existing monitor.
2. A `wait_for` predicate is the name of a module-level function (no lambda: the AOT mode has no closures). Proposed yes.
3. A Barrier `action` the same, and it may not read a module slot. Proposed yes; lifting needs slots for methods.
4. Wake order of several waiters: FIFO for `Condition` as CPython; none promised for the rest. Proposed yes.
5. One PR (T1e) on top of S3e and T1d.

- **T1e as built (agent proposal, not owner-confirmed; `test_aot_tier_t1e.py`, `test_aot_threads_stress_t1e.py`).** What
  landed, and where it differs from the design above. (The stress file is named after the existing ones, `threads_stress`,
  not `tier_stress`.)
  - *Lock block*: `tpa_lock` is now counted (`rc`) and holds `rec`, `owner` and `count`; `_tp_RLock` is a native class with
    the Lock's methods over the same block (`tpa_lock_new(1)`), `release` of a block that is free or owned by another thread
    says `cannot release un-acquired lock` for an RLock and `release unlocked lock` for a Lock (`tpa_lock_release_raise`).
    The owner is the address of a thread-local byte (`tpa_tid`). `locked()` is True while any thread holds it, as CPython's.
  - *Condition*: `tpa_cond` (mutex, FIFO of stack-allocated waiter records with their own condition variables, a counted
    reference to the lock block). `Condition()` makes its own RLock block; `Condition(lock)` (and `lock=`, `None`) binds the
    block of a Lock or an RLock whose class the desugar reads off the annotations (`_tp_cond_new`, `_tp_cond_lock`,
    `_tp_cond_rlock` of the prelude; the native class has one body for both). Its `acquire`, `release`, `locked` and `with`
    are the lock's. `wait` follows threading.py, including the NaN, +inf and 1e300 errors only after the lock was released and
    taken back. `notify(n)` and `notify_all` check ownership first (`cannot notify on un-acquired lock`).
  - *wait_for*: a generated module function per (predicate, timed) holds the loop and calls the predicate inline; the module
    slots the predicate reads are its extra parameters and the call site passes them (`slots()` counts a `wait_for(pred)` as a
    call of `pred`, so the caller gets the slot parameters too). The predicate is a module-level function of no parameters that
    returns `bool` (annotated), else `aot/thread-api`; a lambda is refused (with `aot/expression`, as everywhere).
  - *Semaphore, BoundedSemaphore, Barrier*: compiled prelude classes over `tpa_qmon` as designed (`Semaphore` and
    `BoundedSemaphore` are two classes, not a subclass). `release(n)` signals n times, or broadcasts for n > 64
    (`tpa_qmon_notify_n`). `BrokenBarrierError` is `_tp_BrokenBarrierError(RuntimeError)` with the qualified name
    `threading.BrokenBarrierError`; `Barrier._release` has CPython's bare `except:` (it is also taken for `SystemExit`), which
    the compiler accepts only for the generated handler of a `with` and for this one (`tp_with_all`). The `action` is a
    number held in the barrier and a generated dispatcher method calls the function.
  - *Receivers*: the class of the receiver of `acquire(...)`, `release(n)`, `wait(...)`, `notify(n)` is read off the
    annotations as T1d reads a queue's. This step extends that reading to `p = C(...)` for a class of the program, a function
    annotated `-> C`, and `sem = p.sem` through a field. A semaphore's arguments mean something else than a lock's
    (`timeout=None` is allowed, a negative timeout is 0), so in a program that has a semaphore a receiver of unknown class is
    `aot/thread-api` (a list element `ss[0].acquire(False)` is one); without a semaphore, a receiver of unknown class is
    treated as a lock as before.
  - *Differences from CPython that no program can see*: a `Condition.wait` takes itself off the waiter list before it takes
    the lock back (CPython after), so a `notify` that races a timeout is not lost to a waiter that is about to return False;
    a notified waiter always returns True. `Condition.wait` returns whether it was notified, as CPython.
  - *Barrier reads*: `n_waiting` and `broken` take the barrier's mutex (CPython reads them without a lock). The action runs
    with the mutex held, as CPython runs it holding the condition's lock, so a read of either that the action can reach (a
    function it calls, a method of a class it calls) would wait for ever here and answer there: `aot/thread-api` (checked by
    name over the calls of the program). A store to `parties`, `n_waiting` or `broken` is `aot/thread-api` (CPython:
    AttributeError). An `action` that reads a module slot is `aot/thread-args` (a method cannot take a slot).
  - *Refusals added*: `notifyAll` (it warns), the internals of the five (`_lock`, `_cond`, `_value`, `_waiters`, `_is_owned`,
    `_release_save`, `_acquire_restore`, `_state`, `_count`, `_parties`, `_initial_value`, `_action`, `_timeout`, ...) unless a
    class of the program defines the name, a `Condition(x)` of an `x` whose class is not known, `wait_for` of anything but a
    `-> bool` module function, `acquire(timeout=None)` of an RLock, a `Barrier` action that is not a no-parameter module
    function.
  - *Found on the way*: an unannotated local bound to a prelude class in a prelude function (`c = _tp_Condition()`) left the
    front end unable to type the sibling locals of every function that also used a Lock (`x = lk.acquire()` became `obj`,
    `aot/type`): the prelude functions annotate their local (`test_condition_unowned_errors_and_timeouts`, red first).
  - *NaN*: as T1d, CPython 3.15.0rc1 spins on a NaN timeout of a `Condition` wait (a Semaphore, Condition or Barrier test with
    it would not return), 3.15.2 raises `ValueError`; the NaN tests carry `needs_nan_check` (skipped before 3.15.2).
  - *Tests*: `test_aot_tier_t1e.py` (34 tests: 30 on 3.15.0rc1t with the four NaN tests skipped, 34 on 3.15.2t; the errors,
    messages and uncaught lines of each primitive differential against CPython, RLock depth across `wait`, `wait_for` of a
    module function over a module slot, `notify(n)`, a barrier with and without an action, its timeout, abort and reset,
    the primitives as fields, list elements and slots, the refusals, the MinGW compile, the lint of the new runtime
    functions, and a program naming none of the five generating none of their C) and `test_aot_threads_stress_t1e.py` (six
    invariant programs: RLock re-entry, a Condition buffer, timed waits racing notifies, a semaphore pool, 400 barrier
    generations, a `notify_all` storm; plain, `TP_SANITIZE=1` and `TP_SANITIZE=thread` all pass). The T1a refusal list moved
    its `RLock` and `Condition` rows to `Timer` and `local`.
  - *Not done*: `Condition.wait_for` of a lambda or of a function with parameters, `Timer`, `local`, `current_thread`,
    `get_ident`, `Semaphore` subclasses; `repr` of the five.

**Open decisions for the leader (T1e).**

1. A `wait_for` predicate and a Barrier `action` are module-level functions (no lambda: the AOT mode has no closures). An
   `action` cannot read a module slot, because it is called from a method. Lifting that means passing the slots to the
   Barrier's constructor and keeping them in it: not done, proposed later if a program needs it.
2. In a program with a semaphore, an `acquire(...)` or `release(n)` on a receiver of unknown class is refused (the same text
   means two things). The alternative is to give every receiver a class from Pyrefly's inference, as S3e does for `with`.
3. `n_waiting` and `broken` take the mutex (above). A lock-free read would need atomic fields in the barrier.

### 4.5 Provided standard library

Principle: a provided module is written in the accepted subset itself wherever possible, so it goes
through the same verifier and the same differential tests; only what must touch the operating system
or libm is C.

| Module | Provided | Notes |
|---|---|---|
| builtins | the functions named in 4.1 to 4.3 | everything else is a compile error naming the builtin |
| `math` | `sqrt exp log sin cos tan fabs atan2 hypot` (native today), plus `floor ceil trunc pow log2 log10 asin acos atan sinh cosh tanh isnan isinf isfinite copysign fmod`, `pi e inf nan tau` | CPython calls the platform libm for these, so linking the same libm gives the same bits on the same platform. `fsum`, `gcd`, `factorial`, `comb` later (integer ones need D1) |
| `sys` | `argv`, `exit`, `stdout.write`, `stderr.write`, `maxsize` | no `settrace`, `setrecursionlimit`, `modules`, `getsizeof` |
| `time` | `perf_counter`, `monotonic`, `time`, `sleep` | |
| `threading` | tier T | |

This list is the first set (leader decision D8, not owner-confirmed).

## 5. Guards and overflow with no interpreter (N-17 item 3)

Every reason the default mode leaves compiled code, and what AOT does instead. "Gone" means the
condition cannot occur in a closed, typed program, so no check is emitted.

| Default-mode guard or deopt | AOT |
|---|---|
| Wrong arity, keywords, argument of another type or an `int` outside i64 at a wrapper | Gone. There are no Python callers; every call site is typed by the compiler. Program input enters through runtime functions (`sys.argv`, `int(s)`) with one result type and CPython's own errors (`ValueError: invalid literal for int() ...`) |
| List element of another type at copy-in or at an element read; `Unbox` of an object | Gone. A `list[float]` is a native array for its whole life; no store of another type compiles |
| Two list arguments are the same object | Not a deopt any more: with no copy-in, aliased lists are simply the same array, as in CPython |
| Class version tag, class global rebound, method descriptor changed | Gone when the verifier proves, program-wide, that no code assigns a class attribute, rebinds a class name or uses a dynamic attribute hook. A program that does is a compile error naming that statement |
| Entry global missing, of another type, or changed during the call (epoch) | Gone. Globals are typed static slots (section 3), read where the interpreter reads them |
| Tracing, profiling, monitoring active (N-14) | Gone. No `sys.settrace` or `sys.monitoring` in the provided `sys` |
| OSR-style and statement-start exits (N-8) | Gone. They exist to hand a function over to the interpreter when a guard fails after an effect; none of those guards remain |
| numpy non-finite results, buffer shape guards | Not applicable: numpy and buffer objects are outside the subset |
| Region allocation failure | Raises `MemoryError`. Behaviour at memory exhaustion may differ from CPython's (owner decision D4) |
| i64 overflow of `+ - * // << `, negation | See below (D1) |
| Index out of range, division by zero, math domain errors, unset slot, unbound local | Not deopts today either: they raise CPython's exception with CPython's message. Unchanged; a check the verifier proves away is not emitted, as today |
| Recursion deeper than the recursion limit | No depth count: recursion runs until the C stack limit, where the runtime reports a `RecursionError` if the platform lets it detect the overflow and otherwise the process ends (owner decision D4: the limit of 1000 frames is not kept). A program that relies on catching `RecursionError` is outside the subset |

**Integer overflow.** Python ints are unbounded, so an i64 operation that overflows has a defined
result in CPython. The front end's interval analysis already proves many operations inside i64 and the
verifier re-proves them. For the rest there are three possible rules:

- (a) An unproven operation is a compile error. Exact, smallest runtime, but rejects ordinary code: a
  counter in a `while` loop or a sum of input values is not provable.
- (b) An unproven `int` is a small-int / big-int value: 63 bits inline, a pointer to a magnitude array
  otherwise, with our own add, subtract, multiply, floor-divide, modulo, power, shifts, comparison and
  decimal conversion. Exact for every program; the bignum code is linked only when some operation is
  unproven. This is N-13 with CPython's `PyLong` replaced.
- (c) An unproven operation that overflows ends the program with an error. Small and fast, but it gives
  an accepted program a different meaning than CPython, which the owner's rule excludes.

Adopted: (b), with (a) available as a build option for programs that want a guarantee of no bignum
code; (c) is excluded because its result differs from CPython's (leader decision D1, 2026-11-16, not
owner-confirmed).

**What is implemented (#462; design decision D1 (a), leader 2026-11-16, not owner-confirmed; the representation was
approved by the leader on 2026-11-16, not owner-confirmed; everything below that is not so marked is an agent proposal,
not owner-confirmed).**

- *Representation.* An int is RAW (an `int64_t`, computed exactly as before) or TAGGED (`tpa_int` of
  `runtime/tp_aot_int.h`: owned references that are released at the function's cleanup point and when a local is
  rebound, as lists are; parameters are borrowed; a returned value is owned by the caller). A program decides per name,
  parameter, return and tuple element by a fixpoint over all its functions (`aot/rep.py`, which states the rule and is
  tested at the level of the IR). A value is RAW when it is an int constant, `len(...)`, the loop variable of a `range`
  loop whose bounds are RAW, an element read from a `list[int]` of a RAW list group (below), a call result whose callee returns RAW, a parameter
  whose every call site passes RAW (a library export also receives int64 from outside), or the result of an operation
  the IR marks proved AND the sound re-proof (below) proves AND whose operands are all RAW. Everything else is TAGGED:
  an unproved operation, any operation with a TAGGED operand, `int(sys.argv[i])`, an element read from a big-capable
  list, and what flows from them.
- *Lists of ints (#465; static classification: leader decision 2026-11-16, not owner-confirmed; the rules are agent
  proposals, not owner-confirmed).* A `list[int]` is not one kind of list. Each `list[int]` name of the program (a
  local, a parameter, the list a function returns, a call result, a creation) belongs to a GROUP, and the names that may
  denote one list object are merged: `b = a`; an argument and the parameter it is passed to, at every call site; the
  list a function returns and the call result that receives it; all the lists a name ever holds (a name assigned twice,
  the two branches of a conditional); a list that crosses a library boundary (an export's list parameter and result are
  nodes like the others, and the class of their group is what the generated signature says). A copy `b = a[:]` is a new
  object, so it is not merged with `a`, but its elements come from `a`: when the group of `a` is big-capable the group of
  `b` is too (one-way). A group is BIG-CAPABLE when a TAGGED value can be stored into a member (`a[i] = v`, `a[i] op= v`),
  when a member is created by `[v] * n` with a TAGGED `v` or by a display with a TAGGED element, when it is a copy of a
  big-capable list, or when the analysis does not understand how a name is bound; every other group is RAW. On any
  doubt, big-capable. The class and the int inference are one fixpoint (an element read from a RAW group is a RAW int, one
  from a big-capable group is TAGGED, and a stored value is TAGGED or not by the int inference); both only rise, so it
  ends. The sound re-proof asks the same oracle: an element of a RAW group is an int64, one of a big-capable group is
  unbounded, which is the one place the proof machinery assumed "list elements are int64", and is now conditional.
  A RAW list is exactly what it was (the array of `int64_t`, the generated C, the ABI's `i64_list`). A big-capable list
  is the same counted heap object with elements of the tagged value (`tpa_int_list` of `runtime/tp_aot_int.h`): creation
  retains what it takes, an element read is a new reference, an element store takes the new element and releases the
  old, and the release of the list releases every element before it frees; all at the same cleanup point as every other
  owned value. What it costs: a list in a big-capable group pays tagged element access (one
  word, a retain and a release per read and store, and a call into the big-integer code for the arithmetic on what is
  read), and one store of a TAGGED value into any list that may alias it makes all of them pay; a list that only ever
  receives proved values stays a plain `int64_t` array even when its elements are read into TAGGED arithmetic. What the
  classification cannot find: it is per name and per program, never per object or per path, so a list that receives a
  big value on one path only makes every list it may alias big-capable (speed, never exactness). The diagnostic
  `python -m typedpython aot-build ENTRY.py --explain-lists` (also `aot-lib ... --explain-lists`) builds nothing and prints
  each group with its members (function, name, line), its class, each merge with the statement and line that caused it,
  and for a big-capable group the statement and line of each cause. fannkuch.py builds with `count` big-capable (`r`
  starts as the argument, so `count[r - 1] = r` and `count[r] -= 1` store TAGGED values) and `perm1` and `perm` raw.
- *A proved flag is not enough.* The front end's and the verifier's proofs read every int as one inside 64 bits (an
  operation that is not proved is clamped to int64, "it would have deopted"; a parameter or a call result is "any
  int64"), which is false of a TAGGED value; a guard `if a < b:` cuts the interval of `a` by that false interval of a
  TAGGED `b`, and the length the verifier gives a list created with a TAGGED length lets a proved index skip its bounds
  check on a list that is shorter. So the proved flags are a candidate only: `verify.sound_proofs` walks the verified IR
  again with intervals that hold of unbounded integers, given the inference as its oracle (a RAW name or return is
  int64, a TAGGED one, `int(sys.argv[i])` and every operation that is not proved are unbounded, nothing is clamped), and
  an operation is RAW, and a proved index skips its check, only when it is proved there too. Inference and re-proof are
  one fixpoint (the re-proof runs again after every rise to TAGGED). This replaced a "taint" rule (a name compared with
  a TAGGED value could not be trusted) that missed the list-length path. Agent proposal, not owner-confirmed. The cases
  it exists for (a RAW addition that would wrap for each kind of guard, an index past the end of a shorter list) are in
  the IR-level and differential tests.
- *Exactness.* Operations on TAGGED values are the runtime's exact functions (`+ - *`, `//`, `%`, comparison chains,
  `abs`, `min` and `max`, truthiness, `range` loops with TAGGED bounds, list indexing with the reference's IndexError
  for an index that does not fit, `print` and f-strings with the 4300-digit limit's ValueError). `int / int` is accepted
  for every operand (correctly rounded; two RAW operands within plus or minus 2**53 are divided directly). An int meets a
  float as CPython does: arithmetic converts the int with its OverflowError (where the operation runs, after the other
  operand was evaluated), comparison is exact and never converts. `int(sys.argv[i])` is exact for every argument: the
  reference's `repr` of the string in the message (a table of the non-printable code points of Unicode 17.0 generated by
  `python-multiplatform-ksp/tools/gen_aot_nonprintable.py`), and bytes that are not valid UTF-8 as the lone surrogates
  the reference's argument decoding produces. On Windows the arguments arrive as UTF-16 (`wmain`); that path is reasoned
  from the reference's documentation, not observed on the machine that wrote it.
- *Strict mode.* `--strict-int` on `aot-build` and `aot-lib` (`strict_int=True`) makes any int the compiler cannot prove
  inside 64 bits a compile error, `aot/int-unproven`, with the message of the earlier step. It is off by default.
- *Still refused.* An int literal or a module constant outside 64 bits is still `aot/int-literal` / `aot/constant`.
  The finding `aot/int-list-store` no longer exists (a store of a TAGGED value makes its group big-capable).
  spectral_norm.py, nbody.py (reading `sys.argv`) and fannkuch.py build and run.

CPython limits conversion between an int and a decimal string to 4300 digits by default and raises
ValueError beyond that, in `str`, `print`, f-strings and `int(str)`. The AOT runtime reproduces that
limit and its messages exactly (leader, 2026-11-16). CPython lets a program change the limit with
`sys.set_int_max_str_digits`, the `-X int_max_str_digits` option or the `PYTHONINTMAXSTRDIGITS`
environment variable; the provided `sys` has no such function and the executable reads no such setting,
so an AOT program always runs with 4300. A program that calls `sys.set_int_max_str_digits` is a compile
error, and a program that relies on the option or the environment variable computes something else
under CPython than as an AOT binary: that is a stated limit of the mode, not an accepted difference.

### 5.1 Parameter intervals and narrow versions (#443; agent proposal, leader-approved 2026-12-13, built: #637, #638)

**What it is for.** Section 9.2 records spectral-norm at about 9 times Rust's time after the runtime's fast paths
were inlined. The rest is arithmetic that is TAGGED although every value in it is small. Three builds of the same
program on the Mac mini (macOS arm64, Apple clang 21, n = 2000, user time, one run each, the machine not quiet):

| Build | What the representation inference sees | Time |
|---|---|---|
| as written, `n = int(sys.argv[1])` | `n`, `i`, `j` and `eval_a`'s parameters TAGGED | 1.38 s |
| `n = 2000` in the source | `i`, `j` and `eval_a`'s parameters RAW, `eval_a`'s arithmetic TAGGED: every operand is converted with `tpa_int_from_i64` first | 2.16 s |
| `n = 2000`, `eval_a` written into the two loops by hand | the same, but the C compiler sees the whole expression | 0.46 s |
| Rust | `usize` | 0.15 s |

The second row is slower than the first: a RAW parameter is "any int64" to the sound re-proof (`verify.sound_proofs`),
so `i + j` is not proved and the body is TAGGED arithmetic on values converted from RAW at every use. Two things are
missing, and they are independent.

**(1) Parameter intervals from the call sites.** Today the re-proof gives a RAW parameter the interval of int64. The
proposal: the interval of a parameter is the join of the intervals of the arguments at every call site of the
program (an export of a library keeps int64, since a caller outside is not seen). It is one more component of the
fixpoint `aot/rep.py` already runs: intervals start empty (no call seen), a call site widens the callee's parameter
interval, and the re-proof of the callee runs again when an interval changed. Termination needs a widening, because
an interval can grow for ever through recursion (`f(n + 1)`): after a fixed number of growths of one parameter (3 is
enough for the usual patterns) the bound that grew goes to the int64 bound, which is what it is today. Soundness is
by the same induction as the RAW names: every value that reaches the parameter at run time is the value of an
argument expression whose interval was proved to hold of unbounded ints. Function returns get the same treatment
(the join of the intervals of the `return` expressions). With this alone the second row becomes fully RAW:
`i` and `j` are in `[0, 2000)`, so `(i + j) * (i + j + 1) // 2 + i + 1` is proved.

**(2) Narrow versions for values the program reads.** `int(sys.argv[1])` has no interval, and no analysis gives it
one. The proposal: a function with at least one TAGGED int parameter gets a second version, the narrow version, in
which those parameters are RAW with the interval `[-2**30, 2**30]`. At a call site with TAGGED arguments the generated
code tests each of them against that interval (one comparison of the word for a small int) and calls the narrow
version when all are inside, the general version otherwise. Inside a narrow version a call whose arguments are proved
inside the interval calls the callee's narrow version directly. For spectral-norm, `main` tests `n` once per call of
`mul_atav`; inside, `i` and `j` are in `[0, 2**30)`, and with (1) `eval_a`'s narrow version proves its expression,
whose largest intermediate value is below `2**62`.

- *Why `2**30`.* The bound decides only which version runs, never what is computed. `2**30` is the largest power
  of two for which the product of two sums of two such values stays inside int64, the commonest shape of index
  arithmetic. A program whose values are larger runs the general version, as today.
- *What a narrow version may differ in.* Nothing that can be observed: both versions are compiled from the same IR
  by the same rules, and the narrow one only has more operations proved. Its returns are converted to the
  representation the call site expects (a RAW return of the narrow version and a TAGGED one of the general version
  are the same int).
- *Size.* A narrow version is emitted only when it has at least one operation RAW that the general version has
  TAGGED, and never for a function the `@realtime` rules or a library export name. The size ratio of section 9 is
  measured before and after; the aim there is the owner's, so a program that grows by more than the measured gain
  justifies is a reason to restrict the rule (for example to functions that contain a loop).
- *Lists.* An index is still checked where the list's length is not related to the bound (`v[j]` with `j < n`: the
  length of `v` is `n` only in `main`). That check is one comparison and is left as it is.

**Order.** (1) first, on its own: it changes no generated function's shape, only which operations are RAW, and the
existing differential tests (`test_aot_int.py` and the tier tests, which compare every program with CPython) cover
it. (2) after it, with tests that run each program on both sides of the bound and at the bound itself
(`2**30`, `2**30 + 1`, `-2**30`, `-2**30 - 1`, a value beyond int64) and compare with CPython.

**(1) as built** (`verify.sound_proofs(closed=True)`, `aot/rep.py` `promoted`, `test_aot_param_intervals.py`;
agent proposal, not owner-confirmed).

- *Passes go down, not up.* The first pass assumes what the re-proof always assumed (a parameter is any int64, or
  unbounded). Each further pass takes the joins of the argument intervals the pass before computed. Every pass is
  sound on its own: if every parameter value lies inside what a pass assumed, every interval it computed holds, so
  every argument lies inside the joins. So there is no widening and the number of passes (at most 6) only decides
  how much is found. The price: a recursive parameter is not narrowed (`tri(n - 1)` under `n > 0` lowers the bound
  by one per pass). A fixpoint that climbs from the first call would find it; not built.
- *Which functions.* An executable only (`Program.main` is set; a library's exports are entered from outside). A
  module-level function that some `Call` names and whose every `Call` node the walk read. Not a method (entered by
  dispatch, by `New`, by a thread's start, by a finalizer), not the entry. A parameter the body may rebind is left
  out: the test is that its name is not carried by any node of the body other than a read.
- *Unmarked operations.* The front end marks `proven` one function at a time, so it never marked `i + j` in
  `eval_a`. In a whole program the re-proof also tries the unmarked `+ - *` and unary minus, and the back end emits
  one it proves as it emits a marked one. Under `TP_CHECK_PROVEN` (the sanitizer job) such an operation that
  overflows stops the program, as a marked one does.
- *Measured* (Mac mini, n = 2000, user time, one run each, not quiet): the `n = 2000` build of the table above goes
  from 2.16 s to 0.19 s (Rust 0.15 s); its `eval_a` is machine arithmetic. The build as written
  (`n = int(sys.argv[1])`) is unchanged at 1.38 s: that is (2).
- *Found on the way.* A value read from the command line and then guarded (`if 0 <= n < 1000: sq(n)`) has a known
  interval at the call, but `n` is a TAGGED name, so the parameter is TAGGED and the callee's arithmetic with it.
  Passing such an argument as an int64 (it is proved to fit) would make the callee RAW without a second version;
  it is a smaller step than (2) and is not built.

**(2) measured before building** (Mac mini, clang, load about 4.7, one run each; `wide` is the benchmark as
written, `const` has its size fixed in the source, which is what a narrow version can reach at best):

| benchmark | wide, user | const, user | wide `__text` | const `__text` | `tpa_int_` uses wide / const |
|---|---|---|---|---|---|
| spectral-norm 2000 | 1.46 s | 0.16 s | 27,116 B | 13,044 B | 84 / 0 |
| fannkuch 10 | 0.34 s | 0.37 s | 16,740 B | 10,792 B | 92 / 89 |
| nbody 500000 | 0.05 s | 0.05 s | 22,944 B | 14,536 B | 15 / 0 |

- Only spectral-norm gains from the parameter alone: up to 9 times. fannkuch does not, and nbody has nothing to
  gain. (This note first said fannkuch's big-integer uses were list and tuple elements. That was written without
  reading the generated C and was wrong; "fannkuch" below has what the C shows.)
- Size: a build with both versions holds at most the code of both, so for spectral-norm at most 40,160 B of code
  against 27,116 B (+48 %); less if only the functions whose representation differs get a second version. The
  stripped file is 84,088 B today.
- A third build, with the size reduced by `% 1073741824` in the source, changed nothing (1.45 s): the name read from
  the command line is TAGGED, so a narrow version has to take its parameter as an int64 after the test. That
  conversion at the call is the whole of (2); there is no smaller step that gains anything here.

**(2) as built** (`aot/narrow.py`, `aot/emit.py` `narrow_call`, `test_aot_narrow_versions.py`; agent proposal,
leader approved because behaviour is unchanged).

- *What is added.* For a function with a TAGGED int parameter, a copy of its IR named `<name>__narrow` whose int
  parameters are int64 values inside [-2**30, 2**30]. Nothing in the IR calls it; the back end enters it from a call
  of the function.
- *How a call enters it.* Where the re-proof proves every int argument inside the bound (`sound_proofs` records
  that for the `Call` node), the call is the narrow version's, with no test: this is how a narrow version calls the
  next one in a loop. Anywhere else the call tests its int arguments (`tpa_int_is_narrow`, `tpa_i64_is_narrow`) and
  enters the narrow version when all are inside, the function as it was otherwise.
- *Why it is the same program.* The copy is the same text under a stronger assumption, which every entry
  establishes. An operation the re-proof does not prove inside 64 bits under that assumption is big-integer
  arithmetic in the copy as well (`x * x * x` for an `x` up to 2**30).
- *Which functions.* Only those with a TAGGED int parameter (a function whose parameters are all int64 already is
  left alone, which is the "only where the representation differs" of the approval). Module-level, not the entry,
  returning nothing, a float, a bool or an int; an executable, not strict mode (with threads too since (3)). A copy whose int
  parameter is still TAGGED after the inference (the body assigns it a big value) is dropped.
- *Measured* (Mac mini, clang, alternating runs, user time): spectral-norm 2000 as written 1.33 s to 0.15 s (Rust
  0.15 s on this machine in 9.2), code 27,116 B to 28,328 B (+4.5 %), stripped file 84,088 B to 84,096 B. nbody
  5,000,000 steps 0.49 s to 0.47 s (one narrow version, of `advance`). fannkuch 10 unchanged, no narrow version.
- *Not done.* A function that returns a list, a str or an object, alone or in a tuple; the bound is one number for every
  parameter.

**(3) Threads, and ints that are no parameters, as built** (`aot/outline.py`, `escape.Result.copies`,
`test_aot_narrow_threads.py`; #443 item 6; agent proposal, leader approved 2026-12-27 because behaviour is unchanged).

- *Threads.* Programs with threads had no narrow versions. The arithmetic was not the reason: a call tests the caller's own
  values, which no other thread can change. The thread-escape analysis knew functions by their source names only and
  would have called every variable of a copy shared. It now answers for a copy as for the function it was copied from.
- *Loops.* `n = p.n` or `n = int(sys.argv[1])` is a local, so a loop over it had nothing to test at a call. Such a loop
  becomes a module function `<name>__loop<k>`: the locals it reads are the parameters, the locals read after it are the
  results. Its call enters the narrow version like any other. If the loop gets none, it is left where it was.
- *A field is never what is tested.* Another thread may write it between the test and the use. The value that was read
  into a local is tested. A loop that reads a field inside stays where it is, any-size.
- *Which loops.* Those that hold scalars only (arithmetic, comparisons, `if`, inner loops, calls of module functions with
  scalars) and read a TAGGED int they do not assign, in a function without a narrow version. Not a loop inside a `try`, a
  `with` or a loop over objects: there something could read what an unfinished loop had assigned. A name that is read
  after the loop must be assigned on every path before it, because the loop may run no iteration.
- *Measured* (Mac mini, 2026-12-27, not a quiet window, user time, three runs each): `thread_scaling` 10000 with one thread
  0.67 to 0.71 s before, 0.10 to 0.11 s after. The six benchmarks have the same functions as before and the same times.

**fannkuch** (leader approved (a) and (b): behaviour unchanged). What the generated C of the size-constant build
showed: the counter `r` was a big integer, and with it `count` (it stores `r`) and the `i` of
`for i in range(r)`, the loop that rotates `perm1`. `r` changes by `r -= 1` under `while r != 1` and by `r += 1`
after `if r == n: return`; neither comparison bounds it, so neither operation was proved. And `fannkuch` returns a
tuple, so it had no narrow version and `n` itself was a big integer in the build as written.

- *(a)* A function that returns a tuple of scalars gets a narrow version too; `a, b = f(...)` enters it the way a
  call does, converting an element the narrow version returns as an int64 where the function returns a big one.
- *(b)* A fact of the re-proof (`verify.py` `index_fact`): when the store `a[i] = v` has completed, `i` was inside
  [-len(a), len(a) - 1], and a length is at most 2**62. Where the index is a local, or a local plus or minus a
  constant, that bounds the local until it is assigned again, like the fact a comparison gives. So after
  `count[r - 1] = r` the `r -= 1` cannot leave 64 bits, and after `count[r] -= 1` neither can `r += 1`. The fact is
  not carried into an `except` handler (the store may not have completed) or out of a branch.
- *Measured* (Mac mini, clang, fannkuch 10, five runs each, load about 9): as it was 0.32 to 0.35 s, now 0.27 s,
  Rust 0.26 to 0.30 s. Code 16,740 B to 20,856 B (+25 %, the second version), stripped file 67,368 B both.
- *Still big integers in the narrow version:* `flips`, `checksum`, `perm_count`, `max_flips` (accumulators nothing
  bounds) and the elements of `count` (`count[r] -= 1` has no lower bound an interval can see).

**Not proposed.** Switching versions in the middle of a function (the default mode's deoptimisation has an
interpreter to fall back to; here both versions would need the same frame layout). Per-path representations of one
name (`aot/rep.py` "What this cannot find").

**Modulo by an int64 divisor (#443; agent proposal, not owner-confirmed).** `x % d` lies between zero and `d`, so
when `d` is an int64 the result is an int64 whatever `x` is. The representation rule (`aot/rep.py`) therefore makes
`%` RAW when its divisor is RAW, also when the left operand is TAGGED: `(s * 48271) % 2147483647` is RAW although the
product is not proved, and so are the names it flows into (`s`, and `a = s % KEYS`, `key = a * b // KEYS` after it).
The operation itself is unchanged: the left operand is computed as any int, and `tpa_int_mod_i64` (tp_aot_int.h)
takes the modulo, in int64 arithmetic when the left operand fits and through the big-integer division otherwise. A
zero divisor raises ZeroDivisionError as before.

- *Checked (2026-12-14, macOS arm64).* One program (a 200-bit left operand by 97, -97, 2**63 - 1 and its negative, a
  divisor that is a variable, the product of two 200-bit values, `-(2**63) % -1`, a zero divisor) prints what CPython
  prints, also with ASan and UBSan. In lru-cache and wordfreq the state, the two draws and the key are RAW now.
- *Measured (2026-12-14, macOS arm64, a shared machine, five runs each, not a quiet window).* lru-cache at
  2,000,000: 0.29 s before, 0.27 to 0.28 s after. wordfreq at 2,000,000: 0.42 to 0.43 s before, 0.40 to 0.41 s after
  (best runs). Small: what remains in both is the dictionary, the counts and, in `next_state`, the product, which
  is still computed as any int because the interval of a call result is not read yet.
- *Tests.* `test_aot_mod_int64.py`.


## 6. Objects and memory (N-17 items 2 and 4)

### 6.1 What can be observed

In CPython a program can observe an object's layout or lifetime only through: `id()`, the identity
`hash()`, `is` on values CPython caches, `sys.getsizeof`, `__dict__` / `__slots__` reflection, `gc`,
`weakref`, `__del__`, and running out of memory. Section 4 excludes all of them except `__del__` on
acyclic classes, `weakref.ref` (6.3.5) and memory exhaustion. So in an accepted program **nothing can observe where an object
lives, how large it is, or when it is freed**, with those three exceptions, and the compiler is free to
choose.

### 6.2 Layout

- No `PyObject` header. An instance is its fields in declaration order: `float` 8 bytes, `bool` 1 byte,
  an `int` field 8 bytes (native when its range is proved, the tagged small/big value of D1 otherwise),
  a reference 8 bytes, `C | None` as a nullable pointer.
- A reference count word precedes the fields only for objects that are reference counted (6.3). An
  object in a region or a virtual object has none.
- A class id word is present only for classes that take part in dynamic dispatch or `isinstance`
  (inheritance, exception classes).
- Inside a region the N-12c compact layout applies: links may be 1, 2 or 4 byte offsets checked against
  the region's extent.
- Strings: length, a kind (1, 2 or 4 bytes per code point, as CPython's flexible representation, so
  indexing is O(1) and matches CPython's code-point semantics), the characters. Literals live in
  read-only data with no count.
- Lists: a counted heap object, count and length and then the elements; `float` elements are unboxed `double`s.
  A `list[int]` is one of two kinds, decided for each group of list names that may be one list (section 5, "Lists of
  ints"): RAW, with unboxed `int64_t` elements, or BIG-CAPABLE, with one tagged word per element (the small-int /
  big-int value of D1, the list owns one reference to each element that is a big). The kind is static, so there is no
  check per element read for which kind it is, and a raw list pays nothing for the other. (Capacity belongs to the
  growable lists of tier S: a list of tier K never changes length.)
  Dicts: an insertion-ordered entry array plus an index table, the structure CPython uses, so iteration
  order is identical by construction.

### 6.3 Reclaiming memory

Three mechanisms, tried in this order for each allocation site:

1. **No object.** N-12a virtual objects: fields in C locals.
2. **Region.** N-12b and N-12c: the object lives in a bump region owned by a scope and is freed with
   it. In AOT the "nothing can observe" conditions of N-12b hold far more often, because the unknown
   calls, real-object fields and globals that end a region in the default mode are now typed code the
   escape analysis can follow.
3. **Reference counting**, with counts elided where ownership is static (a value consumed exactly once
   moves; a borrowed parameter is not counted). Non-atomic when the object is proved local to one
   thread, atomic otherwise (section 7).

Cycles. Reference counting does not free a cycle. A class whose instances are never mutated after
construction cannot be part of one (binary-trees' `Node` is such a class), and neither can a class
whose field types cannot reach the class again. For the remaining classes a small cycle collector is
linked, and only when the program has such a class (leader decision D2, 2026-11-16, not
owner-confirmed; a tracing collector for all objects was the rejected alternative, because its runtime
and baseline memory work against the aim).

`__del__` on an acyclic class runs when the count reaches zero, the same point as in CPython, because
CPython also frees such objects by reference count. That equivalence does not hold for objects in
regions or for elided counts, so a class with `__del__` is always reference counted with exact counts.

### 6.3.1 Tier O step 1 (PR-O1): headerless classes, reference counting, and acyclicity

Design for PR-O1 (`binary_trees.py`, before virtual objects and scope regions arrive in PR-O2; leader
review 2026-11-20, not owner-confirmed).

- **Struct layout.** Each compiled class `C` lowers to a plain C `struct tpa_cls_<C>` with no `PyObject`
  header and no class-id word (no inheritance or dynamic `isinstance` in PR-O1):
  - `tpa_rc_t rc` first (`int64_t` in an executable; `_Atomic int64_t` under `TPA_THREADS`).
  - Fields in declaration order: `float` as `double`, `bool` as `uint8_t`, `int` as `int64_t` (RAW) or
    `tpa_int` (TAGGED, owned), native lists as counted handles (owned), `D` as `tpa_cls_<D> *` (non-null,
    owned), and `D | None` as `tpa_cls_<D> *` (`NULL` represents `None`, owned).
  - No slot is read before it is stored (#701, leader-approved 2026-12-23, `typedpython/aot/fields.py`): a class whose
    `__init__` may return with a field unassigned, reads one first, or lets `self` out first is `aot/unset-field`.
    A path that raises is not asked, a method called on `self` is followed, and a field with a value in the class body
    or that nothing reads is left alone. A field assigned only after construction is refused, though CPython runs it.
  - Allocation sets `rc = 1` (failing with `MemoryError` on `NULL`). If `__init__` raises after setting
    some reference fields, the constructor releases those initialized fields and frees the struct.
  - Release decrements `rc`; at zero it releases owned reference fields and frees the struct. To avoid
    C stack overflow when freeing deep self-referential chains, the last self-referential field is
    released via a tail loop (`while (p != NULL)`). Every other field of a class type is released by a
    call, which nests; so the release of a class that has such a field counts its nesting depth on a
    thread-local counter, and past `TPA_TRASH_LIMIT` (1000) it parks the object (count zero, untracked)
    with the class's `_drop` function on a thread-local list that the outermost release drains (review of
    #508, F1; CPython's trashcan). A chain of any length through any field, or alternating between
    classes, is then freed with bounded C stack depth; only the order of frees beyond the limit changes,
    which nothing observes (AOT compiles no `__del__`, a freed object is unreachable). A class with no
    field of a class type keeps its release unchanged. Tests: `test_aot_release_depth.py` (500k chains,
    a mutant without the bound).
- **Single immutability analysis (shared source of truth).** One whole-program pass classifies each
  field `(C, field)` as **immutable-after-init** if and only if no statement outside `C.__init__`
  anywhere in the program assigns to that field, and `C.__init__` does not store `self` into any field
  or let `self` escape into another call. A class `C` is **immutable-after-init** when every reference
  field of `C` is immutable-after-init. Both the acyclicity proof and the reference-counting elision
  rules below read this exact same analysis result so the two cannot disagree.
- **Cycle-freedom proof (PR-O1).** Because PR-O1 has no cycle collector yet, a class `C` is accepted
  only if it is proved acyclic by at least one of:
  1. *Type-graph acyclicity*: in the directed graph where `C -> D` if `C` has a field of type `D` or
     `D | None`, `C`'s strongly connected component has no cycle.
  2. *Immutable-after-init*: every field that leads from a class of `C`'s SCC to a class of it is proved
     immutable-after-init by the shared analysis above (so every reference points strictly to an already-constructed object,
     forming a causal DAG, as in `binary_trees.py`'s `Node`).
  Any class that fails both conditions was a compile error (`aot/cycle-possible`, naming the class and
  the mutating field store outside `__init__`) until PR-O2c added the small cycle collector (6.3.2 item
  3, "Step 3 as implemented"): such a class now compiles, tracked by the collector.
- **Reference counting and elision rules.** Ownership follows the same convention as native lists and
  `tpa_int`: parameters are **borrowed**; locals, return values and struct fields are **owned**.
  Elision is permitted only under the following statically proved conditions, and every other site emits
  explicit `retain` / `release`:
  1. *Borrowed parameter reads*: reading or forwarding a borrowed parameter directly does not retain or
     release it.
  2. *Single-consumption move*: an owned temporary (constructor or call result) consumed once as a local
     initializer, `return` value, or field/constructor initializer transfers ownership with no extra
     `retain` / `release`.
  3. *Field read into a local*: a local initialized from `x.field` may be treated as borrowed (no
     `retain` / `release`) **only if** `(C, field)` is proved immutable-after-init program-wide by the
     shared analysis above (and `x` itself outlives the local, e.g. `x` is a borrowed parameter or an
     unrebound local). "No field write in this function" is **not** sufficient because a callee or an
     alias can mutate `x.field` and free the old object; any mutable field read must `retain`.
  4. *Field passed as a borrowed argument*: passing `x.field` directly to `f(x.field)` may pass it as
     borrowed **only if** `(C, field)` is proved immutable-after-init program-wide (and `x` outlives the
     call). If `(C, field)` is mutable, the caller must `retain` the value into a temporary before the
     call and `release` it after the call, so `f` mutating `x.field` (directly or through an alias)
     cannot free its own argument.
- **Library mode (`TPA_THREADS`) restriction before Tier T.** Under `TPA_THREADS`, a concurrent writer
  to a mutable reference field could release the old object between another thread's load and `retain`
  (the same race `tpa_int_list` solves with a per-list lock). Until Tier T adds shared-object locking,
  C-ABI class handles are not yet exported in PR-O1, and an `aot-lib` export whose parameter or return
  type is a class that is not transitively immutable-after-init (checking every class reachable from
  its fields) is a compile error (`aot/library-mutable-class`).
- **Verification plan (PR-O1 tests).**
  - Differential tests against CPython 3.15t for scalar/list/class/`C | None` fields, methods, `is None`
    / `is`, and `benchmarks/typedpython/py/binary_trees.py`.
  - Adversarial lifetime tests under ASan/UBSan (`typedpython.yml` `sanitizers` job) specifically
    exercising: (a) a local read from a mutable field whose owner is mutated through an alias or callee
    before the local is read again, (b) `f(x.field)` where `f` mutates `x.field` while using its
    parameter, (c) partial `__init__` failure cleanup, and (d) deep tree deallocation.
  - Acyclicity acceptance/rejection tests (type-graph acyclic mutable class accepted; immutable-after-init
    self-referential `Node` accepted; mutable self-referential class rejected with `aot/cycle-possible`;
    `__init__` `self` escape rejected; `aot-lib` mutable class rejected with `aot/library-mutable-class`).
  - `aot-check` sync: `binary_trees.py` reports 0 blocking findings.

**Temporaries of a statement (#443; agent proposal, not owner-confirmed).** An instance a call or a constructor
gives is held in a temporary of the function. For a class with no finalizer that temporary used to be released when it
was next written or when the function returned, so `stretch = check(make(depth))` kept the whole tree until `main`
returned. It is now released right after its statement when the statement cannot have kept a reference: an assignment
of an int, a float or a bool to a name of that type, or an expression statement of such a value or of None. CPython
drops the instance at the same place. A statement that binds or stores a reference (`kept = make(n)`,
`first = make(3).first()`) and the header of an `if`, a `while` or a `for` are as they were; a callee that keeps its
argument (an append to a list) holds its own count. Classes with a finalizer already had their own rule (6.3.4).

- *Measured (2026-12-14, macOS arm64).* binary-trees at depth 16: peak resident memory 18.3 MiB before, 9.9 MiB
  after (Rust 5.5 MiB; a node is 24 bytes here, with its count, and 16 there). CPU time is unchanged (0.55 s).
- *Where the rest of the CPU gap is (hand-edited copies of the generated C, same machine).* A hand-written C program
  with a count in each node takes 0.34 s, without one 0.28 s (Rust 0.26 s). Of the 0.20 s above that floor: the
  temporaries and the single cleanup point of `make` 0.08 s, moving the arguments into the constructor and the
  result out of the function instead of a retain and a release each 0.04 s, the tagged depth and count 0.04 s, the
  deferred-release counter 0.01 s. None of these is built.
- *Checked.* One program (a call argument, two arguments, a method and a field of a temporary, a comparison, an
  augmented assignment, an expression statement, the body of a `for`, the conditions of an `if` and a `while`, a big
  integer result, an instance a list keeps, an instance a name keeps) prints what CPython prints, also with ASan and
  UBSan.
- *Tests.* `test_aot_statement_temporaries.py`.


**Ownership of instances, step 1 (#443; agent proposal, leader-approved 2026-12-14).** For a class with no
finalizer (a class with one keeps the rules of 6.3.4), two changes to the generated C. Neither changes what a program
does: the order in which such instances are freed cannot be observed.

- *A returned temporary is moved.* When the value of a `return` is the temporary a call, a constructor or a field
  read of that statement just filled, the caller takes the reference the temporary holds: `*out = t; t = NULL;`.
  Before, the value was retained for the caller and the temporary released at the cleanup point. A returned name (a
  parameter, a local) is retained as before: the name keeps its own reference until the function ends.
- *The release is in line.* `tpa_cls_C_release` takes the count down in line and calls `tpa_cls_C_dead` only when it
  reached zero; `_dead` holds what the release did from there (leave the collector's list, the deferred-release
  counter, the fields, `free`, the loop down the tail field). Most releases of a program leave the object alive (a
  field store, a temporary of a field read), and they no longer pay a call.
- *The convention as it stands after this step.* A parameter is borrowed. A call result, a constructor result and a
  field read are owned by the temporary that receives them. A returned value is a reference the caller owns. A
  temporary is released when it is next written, after a statement that binds only a number (above), or at the
  cleanup point. Step 2 (not built) lets a constructor take over an argument that `__init__` stores once.
- *Not built, on purpose.* Skipping the release of the old value at the first store of a field in `__init__`, and
  the clearing of a temporary before its only write: with the release in line each is one test of a pointer.
- *Measured (2026-12-14, macOS arm64, instructions retired, since another session's build shared the machine).*
  binary-trees at depth 16: 8,180 M before, 7,670 M after (a hand-written C program with a count: 5,600 M).
  lru-cache at 2,000,000: 2,970 M before, 2,630 M after.
- *Checked.* One program (a returned constructor, call, parameter, local and field, a recursive builder, a method
  that returns a new instance, a cycle the collector frees, a list field) prints what CPython prints, also with ASan
  and UBSan; so do binary_trees, binary_trees_region and lru_cache.
- *Also fixed here.* A program whose only class has a finalizer and that has no str value did not compile: the
  entry calls `tpa_exit_pending`, which is in tp_aot_str.h, and that header was not included.
- *Tests.* `test_aot_instance_moves.py`.


### 6.3.2 Tier O step 2 (PR-O2): virtual objects, scope regions, cycle collector, and acyclic `__del__`

Design for PR-O2 (`binary_trees_region.py`, `binary_trees.py` region allocation, mutable cyclic classes,
and acyclic `__del__`; agent proposal, leader review 2026-11-20, not owner-confirmed).

Each allocation site (`New`) is classified statically in the following order. A class that defines
`__del__` skips steps 1 and 2 and always uses step 3 with exact reference counting so destructor timing
matches CPython.

1. **Virtual objects (N-12a, scalar replacement).**
   - *Conditions*: the instance never escapes its creating function (not returned, not stored in any
     field or container, not passed to another function), is not compared with `is` / `is not`, is not
     merged with another instance across a branch join (phi), and defines no `__del__`.
   - *Method calls*: a method call on a candidate virtual object is allowed **only if** the method is
     non-recursive and inlined at the call site; any non-inlined method call or recursion disqualifies
     the site and falls back to heap allocation (step 2 or 3).
   - *Layout*: no heap allocation and no C struct; each field is a plain C local variable, with owned
     fields following normal local cleanup.
2. **Scope bump regions (N-12b/c).**
   - *Layout*: region-allocated instances use a distinct C type `struct tpa_reg_<C>` with **no `rc`
     header** (zero reference counting). A region (`tpa_region`) owns a linked list of bump-allocated
     chunks and frees every chunk at once when its owning scope exits. Because `struct tpa_reg_<C> *`
     and `struct tpa_cls_<C> *` are incompatible C pointer types, mixing them is a compile-time error.
   - *Lifetime and non-escape invariants (dangling pointer prevention)*: an allocation site is promoted
     to a scope region `R` only when all five rules hold; violating any rule falls back to heap RC:
     - **(R1) No return escape**: the function owning `R` cannot return any pointer into `R` (or any
       struct/tuple containing one).
     - **(R2) No outliving store**: a pointer into `R` cannot be stored into any heap object, global
       slot, container, or **any other region (including an enclosing/outer region)** whose lifetime
       exceeds `R`. Storing an outer-region pointer into an inner-region object is safe and permitted,
       because the outer region outlives the inner region; the reverse direction is forbidden.
     - **(R3) Callee restriction**: a pointer into `R` may only be passed to non-escaping region
       specializations (e.g. `check__reg(tpa_reg_Node *n)`) that themselves satisfy (R1) and (R2).
     - **(R4) Destructor-free fields**: every field of a region-allocated class must be a scalar
       (`int64_t`, `double`, `bool`) or a pointer to a class in the same region `R` (or an enclosing
       region), so freeing `R`'s chunks requires zero per-object destructors and cannot leak heap
       references.
     - **(R5) Library boundary**: `aot-lib` exports never expose region pointers; a library may use a
       region only for a closed scope created and destroyed entirely inside an exported call.
   - *Exception safety*: every region-owning function frees `R` exactly once in its single `tp_cleanup:`
     exit block, covering both normal return and error (`rc != 0`) paths. Exceptions in AOT carry only
     `(class_id, message_string)` in the thread-local error record (`tpa_exc`), with no traceback frame
     objects (owner decision D4), so a region pointer can never be retained by an exception or traceback.
   - *Step 2 as implemented (PR-O2b, N-12b/c; agent proposal, not owner-confirmed)*: regions are
     intraprocedural. The unit of the decision is `(F, C)`: every non-virtual site of `C` in `F` and every
     local of `C` in `F` are region-typed together (`struct tpa_reg_<F>__<C>`, one region per `(F, C)`),
     or none is, so a local has one C type. R1 and R2 as written (a store into a virtual object counts as
     a heap store); R3 in its strict form, no callee at all (region specialisations such as `check__reg`
     are a later step, so `binary_trees.py` stays heap-rc with the reason reported); R4 relaxed: a region
     object's field of class `K` is a region pointer when `(F, K)` is region and an owned heap pointer
     otherwise, and lists and big ints are owned heap references; a generated per-class walk releases
     them when the region is freed or reset, which keeps "no heap object points into a region" and adds
     "a region object's heap references are released". The scope is the function body or one iteration of
     one loop (the innermost loop whose body holds every use of `C`, in which every local of `C` is
     definitely assigned before it is read, widened to the loop of any region object that holds pointers
     of `C`); a per-iteration region is reset at the top of each iteration and freed at `tp_cleanup:`,
     so `break`, `continue`, `return` and a failing operation need no path-specific code. Heap pointers of
     `C` flowing into `F` (a parameter, a call result, a field of a heap or virtual object) assigned to a
     local of `C`, or compared with `is` against a region pointer, make `(F, C)` heap-rc. A class with
     no fields is never region (review of #501): its region struct would be empty, every
     `tpa_region_alloc` of size 0 returns the same address, so `a is b` would be true for two objects
     (and MSVC rejects an empty struct); heap-rc is correct and costs nothing anyone measures. The
     expression walkers of `aot/alloc.py` and `aot/classes.py` share one list of child attributes
     (`EXPR_CHILD_ATTRS` / `EXPR_CHILD_SEQS`), so a node such as `NewArray` (`length`, `fill`) or
     `CallObject` (`callee`) cannot be skipped by one walker and seen by another.
3. **Reference counting + small cycle collector (D2) + acyclic `__del__`.**
   - *Pay only for what the program uses*: classes proved acyclic by the shared `aot/classes.py`
     analysis (PR-O1) keep zero GC overhead and do not link `runtime/tp_aot_gc.h`. Only when a program
     contains at least one potentially cyclic mutable class is `tp_aot_gc.h` included, and only those
     cyclic-capable classes carry the GC list header (`prev`, `next`, `gc_refs`).
   - *Safepoint invariant (borrowed references and RC elision)*: the trial-deletion collector requires
     that every live cyclic-capable object has at least one counted reference (`rc > 0`) at the moment
     collection runs. Collection is triggered **only at allocation safepoints** (entry to
     `tpa_cls_<C>_new` of a cyclic-capable class, after all constructor arguments have been retained as
     owned temporaries or are held by owned locals/fields in callers). Because every cyclic-capable
     class is mutable (not `immutable-after-init`), PR-O1's RC elision rules (3) and (4) are
     automatically disabled for every field of such a class: every field read into a local and every
     mutable field passed as a call argument is `retain`ed by the caller before any call. Therefore,
     at every allocation safepoint, no cyclic-capable object is kept alive solely by an uncounted
     borrowed reference.
   - *`__del__`*: permitted only on acyclic classes (always exact RC, no virtual/region/elision). A
     `__del__` on a cyclic-capable class is a compile error (`aot/cycle-del`).
   - *Step 3 as implemented (PR-O2c; agent proposal, not owner-confirmed)*: the cyclic-capable classes
     are every class of a strongly connected component of the type graph (edges `C -> D` for a field of
     type `D` or `D | None`, for a list of `D` and for a dict with values `D`) that has a cycle and at least one such
     field between two of its classes that is not immutable-after-init (a container never is). Other fields do not
     count (#735): a new object refers to older ones only, so a cycle needs one of these fields to change. It is the
     whole component, not only its mutable members, because trial deletion subtracts only the references
     between tracked objects, and an untracked class on a cycle would hold a reference that is never
     subtracted (a root), so the cycle would never be found. An untracked class cannot be on a cycle (its
     component has none, or is immutable-after-init throughout); its reference to a tracked object is a
     root while it lives, and it is freed by its count. The header is `tpa_gc_head` (`runtime/tp_aot_gc.h`:
     `gc_prev`, `gc_next`, `gc_refs`, and `gc_type`, the class's traverse and clear functions, one word the
     list above did not have), the first member of `struct tpa_cls_<C>` before `rc`, so the collector reads
     the count through the common prefix `tpa_gc_object`. A region struct `tpa_reg_<F>__<C>` and a virtual
     object of a cyclic-capable class are unchanged: a region pointer is never counted and never reaches
     the heap (R2), so a cycle inside a region is freed with the region, and a region object's or virtual
     object's heap fields are counted (PR-O2a/b), so they are roots. The collector is CPython's one
     generation of trial deletion over the list of every tracked object alive: `gc_refs = rc` (an atomic
     load under `TPA_THREADS`); for every tracked object, `traverse` visits its fields of cyclic-capable
     classes and decrements each referent's `gc_refs`; an object left with `gc_refs > 0` is a root
     (something outside the tracked set holds it) and the objects it reaches are moved back to the live
     list; the rest are garbage: each is held by one extra count while its `clear` releases every owned
     field (tracked objects, acyclic objects, lists, big ints; the slot is emptied before the release) and is
     freed when its count reaches zero (at once, or when the garbage that still held it is cleared). The
     pass repeats while it freed something (it ends with a pass that frees nothing): an untracked object
     that garbage owns is freed by its holder's `clear` and releases the tracked objects it held, a
     reference that was a root in the pass that freed it, so a cycle held only through such an object
     (`A -> U -> B1`, `B1 <-> B2`, `U` untracked) is garbage only for the next pass; the repeat is cheaper than
     tracking every class that reaches a cyclic-capable one, at the price of one extra pass over the
     tracked list whenever a collection frees anything. No user code runs during a collection (no `__del__` in AOT), so it cannot re-enter; a flag guards it
     anyway. The safepoint is `tpa_cls_<C>_new` of a cyclic-capable class, before `calloc`: every
     constructor argument is then an owned temporary, an owned local, a borrowed parameter whose caller
     holds it, or a field of a live object, and `__init__` has not started; `__init__` allocating another
     tracked object sees the half-initialised object as a root (held by `_new`'s own local, fields NULL or
     owned). The elision rules (3) and (4) are off for every field of a cyclic-capable class
     (`ClassAnalysis.field_elidable`), and `aot/cycle-del` is reported beside the front end's refusal of
     `__del__`. Trigger: tracked allocations net of tracked frees since the last collection reach
     `max(TPA_GC_THRESHOLD, live tracked objects after the last collection)` (2000 by default, CPython's
     first-generation threshold), which bounds the memory held by garbage to one more live set and keeps
     the amortised cost per allocation constant; `-DTPA_GC_STRESS` collects at every safepoint and
     `-DTPA_GC_STATS` prints the counts at exit (tests only). One more collection runs after `__main__`
     returns, when every frame has released its locals and only cycles can remain (CPython's shutdown
     collection; it keeps LeakSanitizer quiet), and the same collection runs on the `sys.exit` path:
     `tpa_exit_status` (`runtime/tp_aot.h`) calls `tpa_exit_hook` once before `exit()`, and the generated
     `main` of a program that links the collector sets it to `tpa_gc_exit` (review of #503, note 2). There
     the frames still hold their locals; those are counted, so they are roots and stay, and nothing reads
     an object afterwards; `tpa_exit_int` reads the status before the hook runs. Step 4 holds every garbage
     object by one extra count before it clears any of them, then drops the extra counts (review of #503,
     note 3): a clear's release of a garbage referent then only decrements it, so no release cascades from
     one garbage object into the next and a long garbage chain through a field that is not the release
     loop's tail field is cleared in constant C stack depth (CPython's `delete_garbage` uses the trashcan
     for the same reason). A garbage object is referenced only by garbage (a reference from an untracked or
     reachable object makes it a root), so after every clear its count is the extra one alone and the
     drop frees it; `-DTP_CHECK_PROVEN` turns the opposite case into a fatal error. Under `TPA_THREADS` the collector's state is thread-local:
     a tracked object is touched only by the thread that created it (`aot/library-mutable-class` keeps
     mutable classes, transitively, out of the library boundary; AOT has no mutable globals), so one
     thread's collection never sees another thread's objects. Tier T keeps this true: an instance of a
     cyclic-capable class never crosses threads, shared or as a fresh argument (`aot/thread-cycle`, 4.4.1),
     so this collector is not a stop-the-world collector. Under `TPA_THREADS` and `-DTP_CHECK_PROVEN` (the
     sanitizer job) the header records the state of the thread that tracked it and `tpa_gc_untrack` stops
     with a fatal error when another thread releases it, so the assumption is checked (review of #503,
     note 5; `test_aot_tier_o2c.py`). The trigger's `count` is floored at zero, so it counts allocations
     since it last touched zero, at least as eager as the plain net count (note 4). The library output
     never emitted class structs (before this step), so the collector is linked by executables only today;
     the runtime compiles in both builds.
4. **Diagnostics (`--explain-alloc` / `aot-check`).**
   - Every allocation site's chosen strategy (`virtual`, `region`, `heap-rc`, `heap-gc`) and the
     concrete reason for any fallback from `virtual` or `region` to `heap` (e.g. non-inlined method,
     R1 return escape, R2 outer-region/heap store, R4 heap-owned field, `__del__`) are reported via
     `python -m typedpython aot-build ENTRY.py --explain-alloc` (and surfaced in `aot-check`), so
     measurement runs can verify why an allocation did or did not stay off the heap.
   - PR-O2c: a heap site of a cyclic-capable class is reported as `heap-gc` with, after the virtual and
     region reasons, `[gc: <why the class may form a cycle>]` (the mutating store outside `__init__`, or
     the `self` escape in `__init__`, as `aot/cycle-possible` named it).

### 6.3.3 Real-time code: `@realtime` (#587, agent proposal, not owner-confirmed)

This section is for users who run control loops. It states what the compiler guarantees for a function marked
`@realtime`, what was measured, and what is not covered. The marker name is the issue's example.

**The marker.** `from typedpython import realtime`, then `@realtime` on a module-level function (in the default mode
together with `@compiled`). In CPython the marker is the identity, so the same source runs unchanged.

**What is guaranteed (a compile error otherwise).** For the marked function and every compiled function it calls:

- AOT mode (`aot/realtime`): no heap allocation other than a scope region or a virtual object (no new list, dict, set,
  str, bytes or tuple key, no container that may grow); no object of a compiled class on the heap (`heap-rc`), and no
  cyclic-capable class (`heap-gc`), so nothing in the call tree links or wakes the cycle collector; no call or
  attribute read through the interpreter.
- Default mode (`pipeline`, before any C is generated): all of the above, and no CPython object is created (no box, no
  tuple, no object arithmetic, no int that may grow past 64 bits, no instance of a compiled class, which is a CPython
  heap object), and no object operation that may run Python code (truth test, comparison, conversion, membership). The
  marked function itself must be compiled: one the front end, the verifier or the cost rule leaves interpreted is
  refused with the reason. An i64 operation the verifier cannot prove free of overflow (`+`, `-`, `*`, `//`, `<<`,
  `**`, unary `-`) is refused too: on overflow it would redo the call in the interpreter, the fallback #587 forbids.
  A loop counter of `range` and other operations proven in range are accepted. Unmarked functions keep the deopt.

Each error names the line, the marked function, and the callee the line is in.

**What is not guaranteed.**

- Default mode: other threads still run CPython code, and on the free-threaded build (3.15t) CPython's collector stops
  every thread, the marked one included, when it runs. The check makes the marked code create no garbage; it does
  not stop the rest of the process from triggering a collection.
- Both modes: the operating system. Scheduling, page faults on first touch, and timer resolution are outside the
  compiler. The wake lateness below is that part.
- Code outside the marked call tree (setup before the loop, the caller) may allocate freely, and its frees and
  collections can land between two ticks.

**Measured** (`benchmarks/typedpython/realtime/latency.py`, one local run on macOS arm64, Mac mini, results in
`benchmarks/typedpython/results/2026-12-01-realtime-latency-macos-arm64.json`; Linux and Android below).
Every number is per tick, in microseconds.

| Case | mean | p99.9 | max |
|---|---|---|---|
| 1 kHz control loop, `@realtime` step, AOT: step | 1.29 | 5.25 | 36.5 |
| same, default mode (extension called from CPython): step | 2.76 | 12.5 | 49.5 |
| wake lateness of the tick (OS), AOT / default | 19.0 / 23.3 | 3215 / 4011 | 6585 / 7279 |
| cycle collector, 1,000 live tracked objects | 0.12 | 1.9 | 75.5 |
| cycle collector, 10,000 | 0.12 | 1.2 | 749 |
| cycle collector, 100,000 | 0.14 | 1.1 | 10449 |
| freeing a reference-counted chain of 1,000 / 100,000 / 1,000,000 | 13.0 / 1287 / 13370 | | 14.2 / 1311 / 15500 |
| one object on the heap (malloc and free, `heap-rc`) | 0.058 | 0.50 | 49.3 |
| the same object kept virtual | 0.017 | 0.042 | 0.125 |

What the numbers say:

- The step itself is a few microseconds in both modes. Its rare maximum (tens of microseconds) is the same order as
  the operating system's noise, which dominates the loop's worst case on a desktop OS.
- The cycle collector's pause grows with the number of tracked objects alive (about 0.1 us each): a program with a
  cyclic-capable class and 100,000 live tracked objects can pause about 10 ms. `@realtime` refuses such classes in
  its call tree, but the collector can still run from code outside it.
- Freeing a reference-counted structure costs about 13 ns per object, all at the moment the last reference goes, and
  nothing splits a large free: dropping a 1,000,000-object chain is a 13 ms spike. Keep large structures alive across
  the loop, or drop them outside it.
- A heap object is about 3 times a virtual one on average, and its rare maximum is a malloc that went to the system.

**Measured on Linux** (the same script as the CI job of the ubuntu TypedPython workflow, GitHub-hosted runner, Linux
x86_64, Python 3.15.2, run 46951622934, results in
`benchmarks/typedpython/results/2026-12-02-realtime-latency-linux-x86_64.json`). Microseconds per tick.

| Case | mean | p99.9 | max |
|---|---|---|---|
| 1 kHz control loop, `@realtime` step, AOT: step | 0.83 | 1.00 | 1.10 |
| same, default mode (extension called from CPython): step | 1.93 | 3.96 | 9.13 |
| wake lateness of the tick (OS), AOT / default | 0.08 / 1.09 | 0.67 / 0.61 | 198 / 3944 |
| cycle collector, 1,000 live tracked objects | 0.15 | 4.8 | 88.2 |
| cycle collector, 10,000 | 0.16 | 2.2 | 807 |
| cycle collector, 100,000 | 0.15 | 1.9 | 9358 |
| freeing a reference-counted chain of 1,000 / 100,000 / 1,000,000 | 10.3 / 1087 / 10712 | | 10.4 / 1120 / 11530 |
| one object on the heap (malloc and free, `heap-rc`) | 0.03 | 0.14 | 0.3 |
| the same object kept virtual | 0.03 | 0.03 | 0.1 |

The Linux run agrees with the macOS one: the AOT step's worst case stays near its mean (1.1 us), the collector's
pause grows to about 9 ms at 100,000 tracked objects, and freeing a 1,000,000-object chain is an 11 ms spike. The
operating system's wake lateness is far smaller on this runner than on the desktop Mac, but its rare maximum (about
4 ms in the default-mode run) is still larger than any step. A shared CI runner is not a real-time system, so these
maxima are an upper bound of what the runner did, not a guarantee.

**Measured on Android** (`benchmarks/typedpython/realtime/latency_android.py`: the same AOT programs, cross-compiled
with the NDK's clang for aarch64 with `aot.build`'s flags and run over adb; Galaxy Z Flip4 SM-F721N, Android 16,
on USB power, screen state not controlled, 2026-12-03, results in
`benchmarks/typedpython/results/2026-12-03-realtime-latency-android-arm64.json`). The default-mode case is not run
there (it needs CPython on the device). Microseconds per tick.

| Case | mean | p99.9 | max |
|---|---|---|---|
| 1 kHz control loop, `@realtime` step, AOT: step | 5.95 | 58.7 | 328 |
| wake lateness of the tick (OS) | 5.58 | 1024 | 1378 |
| cycle collector, 1,000 live tracked objects | 0.34 | 25.2 | 209 |
| cycle collector, 10,000 | 0.36 | 10.2 | 1723 |
| cycle collector, 100,000 | 0.44 | 2.7 | 30721 |
| freeing a reference-counted chain of 1,000 / 100,000 / 1,000,000 | 36.3 / 3213 / 35424 | | 59.0 / 4131 / 36458 |
| one object on the heap (malloc and free, `heap-rc`) | 0.11 | 0.36 | 2.5 |
| the same object kept virtual | 0.06 | 0.11 | 0.26 |

On the phone everything costs about 3 to 7 times the desktop, and the step's own worst case is no longer near its
mean: the same 200-iteration step took up to 328 us, which is the scheduler moving or pausing the process (an
unpinned process on a big.LITTLE CPU with power management), not the code, since nothing in the step allocates or
collects. The collector's pause at 100,000 tracked objects reaches about 31 ms and freeing a 1,000,000-object chain
about 36 ms, so on a phone the rules above (no cyclic-capable class in the loop, no large structure dropped in it)
matter more than on a desktop. Pinning the thread to a big core or a real-time scheduling class was not tried.

The AOT runtime's `time.perf_counter` on macOS now reads the same nanosecond clock as CPython; it read whole
microseconds before, too coarse for these measurements.

### 6.3.4 Tier O step 3 (PR-D1a to D1d): acyclic `__del__`

Design for PR-D1, acyclic `__del__` (agent proposal, written 2026-12-05; **not owner-confirmed**, leader review
pending). Owner put acyclic `__del__` into 1.0, after S3 (exceptions; its design is section 4.3.3 on branch
`feat/443-s3-exceptions`, not yet on develop). Today the front end refuses `__del__` in AOT and 6.3.2 item 3 names
`aot/cycle-del` for the cyclic case. Principle 1 applies in full: the binary calls `__del__` at the same points, in the
same order, as CPython, or the build refuses the program. Everything below marked "measured" was run on 2026-12-05 on
CPython 3.15.0rc1 macOS arm64, the default build and the free-threaded build (3.15t, the reference of the tests); the two
builds agree on every in-function rule and disagree only at interpreter shutdown (below).

**What CPython does (the specification).** CPython calls `__del__` when the reference count of an instance reaches zero
(and, for cyclic garbage, from the collector, which the acyclic restriction keeps out of the picture). The point is
exact, so the events are listed, each one measured:

1. *Binding.* `x = new` stores the new value first and then releases the old one (a `__del__` that reads the owner sees
   the new value). `del x` empties the slot first, then releases. A field overwrite is the same as a local rebind.
2. *Function exit.* After the return value is computed, the frame releases its slots in **reverse slot order**: the last
   local first, the parameters last. The slot order is the one of `co_varnames` (parameters, then locals by first
   appearance). A loop variable is released when the next iteration rebinds it, not at loop end.
3. *Call arguments.* Arguments are owned by the callee's frame (the stack reference moves into it), so a temporary
   argument dies at the callee's exit, after the callee's own locals, in reverse parameter order (`g(D("p"), D("q"))`:
   `q`, then `p`), and a callee that rebinds or `del`s a parameter can free a temporary at that statement.
   `self` of a method called on a temporary is the same.
4. *Temporaries.* An unused call result is released right after the statement (`g()`, `D("x")` as a statement). A
   temporary whose only use is an attribute load is released right after the load (`print(D("a").n)` runs `__del__`
   before `print`). A temporary on the value stack when an exception starts to unwind is released before the handler
   runs, top of stack first (`f(D("s1"), boom())`: `s1` dies before `except` is entered).
5. *Releasing one object.* `__del__` runs first, with every field intact; then the fields are released in the order they
   were first stored in `__init__`; then the memory is freed. A field that holds the last reference to another instance
   runs that instance's `__del__` nested inside, so a chain `N(4) -> N(3) -> ...` runs `4, 3, 2, 1, 0`.
6. *Containers.* A list releases its elements from the highest index down when it dies, is `clear`ed, `l[:] = []`,
   `*= 0`, `del l[a:b]` or `l[a:b] = []`; `l[i] = v` stores `v` then releases the old element; `pop` and `remove`
   hand the element out. A tuple releases highest index first. A dict releases its entries in insertion order, key before
   value, when it dies or is `clear`ed; `del d[k]` and `d[k] = v` release the old value after the store.
7. *A traceback keeps frames alive.* A frame that an exception passes through stays alive, with its slots as they were at
   that moment, until the exception object dies: the end of the handler (`as e` or not), or, for an exception raised in a
   handler, until the new exception that holds it as `__context__` or `__cause__` dies. When it dies, the frames are
   released deepest first, each in reverse slot order (a catching frame that is also in the chain of a later
   exception is released with the last holder: measured `c1-z` before `c2-q`). Consequence: after `except E as e:` a
   local of the raising function is **not** released at the raise, and `o = None` in the handler does not free an object
   the callee's frame holds. `BaseException_clear` order: traceback, cause, context.
8. *Exceptions in `__del__`.* An exception that leaves `__del__` is not propagated. CPython 3.15 writes to stderr
   `Exception ignored while calling deallocator <function D.__del__ at 0x...>:` (the wording differs in older versions),
   the traceback (and, inside a handler, the `During handling ...` chain), and the final line `Class: message`; the exit
   status is untouched and execution goes on. A pending exception is saved around the call and restored.
9. *Interpreter shutdown.* Module globals still alive at the end are finalised by the garbage collector, not by
   reference counting, and the order is not specified: on the default build it follows the collector's list (the globals dict
   is still intact while the objects finalise, so it is not a clear in dict order), and on 3.15t it follows the heap walk (a different order for the same program). With
   several modules the order mixes the modules. A frame's objects kept by the exception that ended the program are
   released before this step. `sys.exit` unwinds as `SystemExit` through the same rule 7.
10. *Deep cascades.* CPython's trashcan defers a nested release past a depth that depends on the C stack: measured 51,870
    levels at 8 MB, and 50 in CPython 3.12. With a branching structure the order of `__del__` calls then differs from the
    nested order. Below the threshold the order is exactly the nested order.

**The subset (what the verifier accepts).** A class `C` may define `def __del__(self) -> None:` (exactly that
signature, no decorator, no other parameter; the body is the ordinary subset). Define the set **`DelSet`** of
*del-reachable types*: a class with `__del__`, and any class, `C | None`, native list, dict, tuple or exception record
whose field or element type is del-reachable (the type graph of 6.3.1, followed downward). Every rule below is about
`DelSet`; a program with an empty `DelSet` compiles to the C it compiled to before (the guard every tier uses).

- *Acyclic.* A class in `DelSet` is accepted only if it and everything it reaches pass the 6.3.1 proof (the type graph
  has no cycle through it, or its component is immutable-after-init; `__del__` counts as outside `__init__`, so an
  assignment in `__del__` is a mutation), **and** no cyclic-capable class (6.3.2 item 3) reaches it. The second clause
  matters: a `D` held by a collected cycle would be released when the collector runs, a moment CPython chooses by its
  own thresholds; it is `aot/del-cycle-reach`. A `__del__` on a cyclic-capable class stays `aot/cycle-del`.
- *Resurrection: refused.* In `__del__`, `self` may be read, may be the receiver of methods, and may be passed on only to
  functions whose escape summary says the parameter is not stored, returned or captured (the `__init__` `self` escape
  analysis of 6.3.1, extended to callees). Anything else, or storing a field's object elsewhere that would keep `self`
  reachable, is `aot/del-resurrect`. A resurrected object is a CPython feature (PEP 442: the finalizer runs once, the
  object lives on) the subset does not need; refusing it keeps "the count is 1 after `__del__`" provable, and a
  debug build checks it (`TP_CHECK_PROVEN`, fatal). Storing a **field's** object (`global_list.append(self.child)`) is not
  resurrection and is accepted: the child just lives on and has its own count.
- *Reads of the fields being released.* Fine: `__del__` runs before any field is released, with rc held at 1, so it sees
  exactly what CPython's finalizer sees. A `__del__` that reads state outside the object sees the state at that moment,
  which is exact because the release points are exact.
- *Other refusals.* `x.__del__()` called explicitly (`aot/del-call`; CPython would run it again at the release);
  `sys.exit` or `raise SystemExit` reachable from `__del__` (`aot/del-exit`); `__del__` on an exception class (S3's `aot/exc-...`, unchanged); inheritance from or of a class with
  `__del__` (`aot/del-inherit`, until tier O inheritance has its own design); a class in `DelSet` reachable from a
  `Thread` target or a `parallel=True` loop (`aot/del-thread`, until T1: with atomic counts the last release may happen on
  any thread, which CPython 3.15t also leaves unordered); an exception value that outlives its handler
  (`saved = e`, returned or stored: `aot/del-exc-escape`, so the frame-retention of rule 7 ends at the handler).
- *Field order.* Rule 5 needs the order of first store. A class in `DelSet` is accepted only if `__init__` assigns every
  field exactly once, unconditionally, in straight-line statements at its top level (no store in a branch or loop, no
  earlier `return`), and no other method introduces a field (`aot/del-field-order`). The release function releases fields in
  that order, whatever the C struct order is.
- *Containers of `DelSet` elements.* Only the operations of rule 6 are accepted; any other mutation of such a container
  (`sort`, `reverse`, `insert`, slice assignment with elements, `extend` of a computed iterable) is `aot/del-container-op`
  until the table of its release order is measured and tested. Dict and set keys of class type stay refused (identity
  hash, section 4.2).

**Allocation, counts, calling convention.**

- A class in `DelSet` is always heap reference counted: not virtual (N-12a), not in a region (N-12b/c), reported as
  `heap-rc (del)` by `--explain-alloc`. This is wider than 6.3.2, which names only a class with `__del__`: a region or
  virtual object that held a `D` field would release it when the region ends, not when the last reference goes.
  Region analysis therefore treats `DelSet` like the escape of R4 (a region object cannot hold one, and a class in
  `DelSet` is never allocated in a region), and the default mode's N-12 analysis keeps refusing regions for `__del__`
  classes (checked in PR-D1d, not assumed).
- Counts are exact for `DelSet`: 6.3.1 elision rules 3 and 4 (borrowed field reads and field arguments) are **off**
  (`ClassAnalysis.field_elidable` is false for every field of a class in `DelSet`), because the elided pair can move the
  final release to the owner's release, a different point from CPython's when the local outlives the owner in slot
  order. Rule 2 (a single consumption moves) stays; it changes no release point.
- **Owned parameters.** Parameters of a type in `DelSet` are owned by the callee, as in CPython: the caller passes +1
  (a temporary is moved, another value is retained), the callee releases them at exit after its locals in reverse slot
  order. The rest of the program keeps borrowed parameters. This is the one change of calling convention; it applies per
  parameter type, so the benchmarks' code is unchanged, and it is what makes rule 3 (a callee that rebinds a parameter
  frees a temporary) and rule 7 (the failing callee's frame holds its arguments) come out right.
- **Slot order from CPython itself.** The compiler runs in CPython 3.15, so for each function it takes `co_varnames` from
  `compile()` of the function's source: no re-implementation of the symtable order. The build records the CPython minor it
  used and a differential test pins the order.
- **Release points are emitted where CPython pops, not at statement end.** The emitter releases an owned temporary at its
  consumption (rule 4), a call's owned argument temporaries immediately after the call in reverse order (the callee
  releases them in CPython; here the callee already did if the parameter is owned), and the locals at `tp_cleanup:` in
  reverse slot order, not in the order the emitter happens to list them.
- **Releasing a class in `DelSet`: exact order, no deferral.** `TPA_TRASH_LIMIT` (6.3.1) parks an object when nesting is
  deep, which changes the order of frees and is invisible only because nothing observed it. For a class in `DelSet` it
  would be visible, so its release does not defer: it uses an explicit work stack on the heap (frame: object, next field
  index) and replays CPython's nested order exactly, in constant C stack. Classes outside `DelSet` keep the deferral (they
  cannot reach a `__del__`). A `__del__` that itself drops objects starts its own nested drain (C recursion bounded by the
  program's recursion, D4 (4)). CPython's own deferral (rule 10) is not copied: it depends on stack size and version, and
  differs from the nested order only beyond ~50,000 levels; this is an accepted, documented difference (open decision 2).
- **Running `__del__`.** The generated `drop` of a class with `__del__` sets rc to 1, calls `C___del__(self)`, checks rc is
  still 1 (the resurrection proof; fatal under `TP_CHECK_PROVEN`), then releases the fields in field order and frees. Before
  the call it saves the thread-local error record (and its `obj`, S3) into locals and restores it afterwards, so a release
  during an unwind does not lose or double the pending exception.

**An exception raised in `__del__`: the stderr rule.** The first line CPython writes holds an address
(`<function D.__del__ at 0x5fb0e3eac80>`), which no binary can reproduce, and its wording changed between versions
(`Exception ignored in:` before 3.15's `while calling deallocator`). Options:

- **(A) Final line only (recommended).** When `__del__` returns -1, the runtime writes the same line
  `tpa_report_uncaught` writes, `Class: message` (`Class` for an empty message, S3's class naming), to stderr, without
  flushing stdout and without exiting, clears the record, and the release continues. This is the D4 (1) rule applied to a
  second place, it equals CPython's **last** stderr line (the line the tests compare, which comes after the `During
  handling` chain too), and the exit status stays 0 as in CPython. The dropped lines are the header, the traceback and the
  chain text. D4 (1) names "the traceback lines of an uncaught exception"; this is an ignored exception, so the
  reading needs the owner's one-line confirmation (open decision 1).
- (B) Also write a header without the address, `Exception ignored while calling deallocator <function D.__del__>:`.
  Not recommended: it matches no CPython version byte for byte and invites a parser to trust it.
- (C) Full CPython text. Impossible (the address), and the traceback needs S3 option (C).

The frames kept by that exception (rule 7) are released right after the line is written, before the interrupted release
goes on, as CPython frees the exception when the unraisable hook returns. An exception raised in `__del__` while another
is propagating does not replace it (the save and restore above). `sys.exit` and `raise SystemExit` inside the code
`__del__` reaches are refused (`aot/del-exit`), because CPython would print `SystemExit` as ignored.

**Exceptions and frames (PR-D1b, needs S3).** Rule 7 is observable (`del` after `caught`), so in a program with a
non-empty `DelSet` the unwinding keeps frames:

- At `tp_cleanup` with rc = -1, a function does not release its owned slots of types in `DelSet` (parameters and
  locals); it moves them, in slot order, into a **frame group** `{rc, items[]}` appended to the pending exception's keep
  list (`tpa_exc_obj.keep`, the exception materialised through `tpa_exc_take()` when a group is non-empty: a runtime error
  with nothing to keep stays lazy). Slots that hold no `DelSet` value, and temporaries (released at the failure point, rule
  4, with the record saved), are as before.
- The exception object frees its groups deepest first (the order they were appended), each group's slots in reverse
  order, and clears them in the order of `BaseException_clear`: groups, cause, context. The chain pointers
  `__context__` and `__cause__` are kept **internally** (not readable, S3's `aot/exc-chain` unchanged) only in a program
  with a non-empty `DelSet`: a raise while a handler is active (the thread-local handled-exception pointer, set at handler
  entry, restored at exit) sets `ctx`, `raise X from Y` sets `cause`. A catching frame is added to the exception's chain
  as a shared group so that a frame in two chains is freed with the last holder (the `c1-z`, `c2-q` case).
- Handler end releases `e` (and an exception caught with no `as`), which runs the groups. An uncaught exception is
  printed (final line, D4), then its groups are released, then the program ends: no global is alive by the shutdown rule
  below, so the output after that point is empty. `sys.exit` is lowered as `raise SystemExit` unwinding to the entry
  (S3 point 2) whenever the `DelSet` is non-empty, so the kept frames and the exit status come out as above.
- A function that holds a `DelSet` slot and may fail is **not inlined** (an inlined frame has no group of its own).

**Shutdown and globals.** Rule 9 has no specification, so the verifier refuses what depends on it: a module global whose
type is in `DelSet` is `aot/del-global` unless the entry module's body unbinds it before it ends, on every path: a
top-level `del NAME`, or `NAME = None` for a `C | None` slot, placed unconditionally after the last statement that can
bind it. Objects then die by reference counting at a known point and nothing is left for the collector. Library modules
(not the entry) may not hold such a global at all (a module body runs once, so there is no later point). In practice
`def main():` with locals, called under the main guard, has no such global. The `del NAME` of a module global is a
front-end addition (open decision 3). Function defaults and class attributes holding a `DelSet` value are
`aot/del-global` too (CPython releases them at shutdown, in the same unordered phase).

**Library builds (`aot-lib`).** No class handle crosses the C-ABI yet (6.3.1), no module global may hold a `DelSet` value
(above), and an exported function runs to completion, so every instance dies inside the exported call, at the points
above, and `__del__` runs inside the downcall, on the calling thread. An error inside `__del__` follows the same rule
(A): the line goes to stderr, not into `last_error` (the call did not fail, as in CPython); a host that has no stderr
(Android) gets nothing, the same as `print` today (open decision 9 asks whether to add a hook). `sys.exit` stays refused.
An exported signature that mentions a class in `DelSet` is `aot/library-type` for now.

#### 6.3.5 Weak references (#735)

The way to keep a reference back without closing a cycle, which an AOT program needs once it has no cycle collector by default
(the owner's decision, #735). The form is Python's own; what follows is an agent proposal, agreed by the leader 2027-01-02.

- **Accepted:** `import weakref` or `from weakref import ref`; `weakref.ref[C]` in annotations, also with `| None`, in lists, parameters and
  returns; `weakref.ref(x)`; `r()`, which is `C | None`; `is` between references.
- **Refused** (`aot/weakref`): a callback, `proxy`, `finalize` and the weak containers; `==` between references; an `x` whose class the source
  does not say; a library (`aot-lib`), for now.
- **Form.** `typedpython/aotweak.py` rewrites the source before any other pass: `weakref.ref[C]` is the hidden class `_tpw_C`, whose two
  bodies the emitter writes. An object of `C` has one more word, the pointer to its weak reference, and that one points back; neither is
  counted, and whichever goes first empties the other's. So there is one reference object for an object, as in CPython. A class nobody
  refers to weakly has no such word, and a program without `weakref` generates the C it did.
- **When it dies.** `r()` shows the moment an object dies. So the classes referenced weakly, and those that hold one, are in DelSet
  (6.3.4): never virtual, never in a region, counted exactly. The order of a class's fields at its release matters only where a `__del__` can be reached,
  so the rule about `__init__` holds only there. The reference is emptied after `__del__` and before the fields are
  released, as CPython does: a part's `__del__` finds its dying owner gone.
- **Resurrection.** A `__del__` that can read a weak reference to its own class is `aot/del-resurrect`.
- **In a dict.** `dict[K, C]` of a class that is referenced weakly (or holds such a class) may be a field or a local name: reading, storing,
  `del`, `pop`, `popitem`, `clear`, `update`, `len`, `in` and loops give each value up where CPython does, also when an exception keeps the
  frame. Refused (`aot/del-container-op`): such a dict as a parameter or a result (hand over the object that holds it), `setdefault` and a dict
  made by an expression and used at once, a loop over one in a function with a `try`, and any dict of a class that reaches a `__del__`, as before.
  So an LRU cache needs no collector: the dict owns the entries, and `prev`, `next`, first and last are weak references (the last test there).
- **With the collector.** A class that may form a cycle and is referenced weakly, or holds such a class, is `aot/weak-cycle`: when a cycle is
  collected is not CPython's moment.
- **Threads.** An object referenced weakly is not shared between threads (`aot/thread-share`), for now: reading the reference while
  another thread drops the last count needs a step of its own.

Tests: `test_aot_weakref.py`, `test_aot_weakref_dict.py`.

#### 6.3.6 Stores that cannot close a cycle (#735)

6.3.1 shows a class acyclic when its fields that lead back to it never change after `__init__`. That leaves out most programs: a list that grows, a
tree with an `add`. Once the collector is off by default (the owner's decision, #735) such a program would be an error, so the analysis has to
see more. `aot/acyclic.py` does; the method is an agent proposal, agreed by the leader 2027-01-02.

**Why it is right.** A cycle comes into being at one moment, when `a.f = b` is stored (or `b` is put into a container `a`) and `b` already leads to
`a`. Take the first cycle of a run and the store that closed it: at that store `b` led to `a`. So if at every store that could close a cycle of a
group of classes `b` is shown not to lead to `a`, the group never has one. Each step may use that there is no cycle yet.

**What is known at a point of a function**, for the names that may hold such objects:

| | meaning | 
|---|---|
| `S`, a partition | objects in different parts are not connected by references in any direction |
| `W`, a coarser one | the same, when a weak reference connects too: `r()` may give any object of its part |
| `nr`, pairs (t, x) | inside a part: `t` does not lead to `x` (an object leads to itself) |

**Rules.** Each has a test, and a test that tries to make a cycle through it (by another name, through a call, through a weak reference, out of an exception
handler).

1. *A new object* is a part of its own. Python runs `__init__` with it, and that is read like any call.
2. *What lies below.* `x.f`, or an item of `x`, does not lead to `x`, nor to anything `x` does not lead to: the other way round there would be a cycle
   already. So `x.next = x.next.next` and `t.left = insert(t.left, v)` are shown.
3. *A store* `a.f = b` is shown when `a` and `b` are in different parts, or `(b, a)` is known. It joins the parts. `(t, x)` stays known
   unless `t` may lead to `a` and `b` may lead to `x`.
4. *A weak reference* joins `W` only. `r()` may give any object of its part of `W`, so those become one part of `S` and nothing is known inside.
5. *Where paths meet* (a branch, a loop, an exception that may leave from any point of a `try`) what holds on all of them stays.
6. *A call.* A function is read with what all its calls in the program have in common. What it does to its parameters and how its result is connected
   goes back to the callers. It cannot connect what nothing it was given leads to. Both start at the best case and only get worse until
   nothing changes, so recursive functions are read correctly.

Rule 6 is what makes the usual `def add(self, child)` pass: no call of it in the program gives it a child that is connected to `self`. The error for a
program in which one does names that store.

7. *Threads.* What is handed to a thread, a lock or a queue, and what comes out of one, is one part of which nothing is known. What a thread made and did not
   hand over is its own, and rules 1 to 6 hold for it.

**Where it gives up**, and the class counts as cyclic-capable as before: a `__del__` that stores references (it runs at any release), and an operation the
module does not know. A library reads its exports with nothing known about the parameters. A function nothing calls is not read; the target of a thread and the action of a
barrier are called by the runtime, and nothing is known about their parameters.

**How much it refuses** (2027-01-02): of our tests 30 programs still count as cyclic-capable, and in 26 CPython does find a cycle. Two are refused for
another reason as well, one connects two members of a pair after building it, and one only defines the function that would make the cycle. Of the 11
benchmarks `lru_cache.py` does, and its `prev` and `next` are a cycle.

**Correct programs it does not show:** a rotation in a tree and the reversal of a list in place (they need that an object has only one owner), and a graph
built from a list of its nodes.

**How it was checked:** besides the tests, random programs (branches, loops, exceptions, lists, weak references, calls that recurse), where every store is
watched in CPython: whenever a program makes a cycle the analysis must not say it has none.

**What this design does not cover.** `weakref` with threads and in libraries, `gc`, `atexit`, `sys.getrefcount` (not provided); `__del__` with
inheritance; objects shared between threads (T1); cyclic classes with `__del__` (PEP 442 finalization order); a `with`
statement (refused by S3).

**Order (each step one PR, red tests first, the pattern of every tier).** The tests live in
`python-multiplatform-ksp/src/test/python/`; each program runs under CPython 3.15t and as an AOT binary and compares
stdout bytes, exit status and the last stderr line.

- **D1a, `test_aot_tier_d1a.py`: front end, verifier, counts, normal control flow.** Accept `__del__`; `DelSet`; the
  acyclicity and resurrection proofs; refusals (`aot/del-cycle-reach`, `del-resurrect`, `del-call`, `del-inherit`,
  `del-field-order`, `del-global`, `del-thread`, one test each with the finding code and line); exact counts; owned
  parameters; temporaries released at consumption; locals in reverse slot order from `co_varnames`; fields in `__init__`
  order; the explicit-stack release with a 1,000,000 chain and a branching tree (order equals the nested order, ASan stack
  flat); no region or virtual for `DelSet`. Functions that hold a `DelSet` slot and may fail are `aot/del-unwind` until
  D1b, so D1a is not shipped alone.
- **D1b, `test_aot_tier_d1b.py`: unwinding, exceptions in `__del__`, `sys.exit`.** Frame groups, the handled-exception
  pointer, context and cause chain, uncaught and `SystemExit` paths, `finally`, the save and restore of the pending record,
  the rule (A) line, `TPA_FAIL_AT=n` injection with a balance counter (`-DTPA_DEL_STATS`: `__del__` calls equal
  constructions) and LeakSanitizer.
- **D1c, `test_aot_tier_d1c.py`: containers.** `list`, `tuple`, `dict` of class elements: every row of rule 6 as a
  program, plus `aot/del-container-op` for the rest.
- **D1d, `test_aot_tier_d1d.py`: library, shutdown, default-mode parity.** `aot-lib` build with `__del__` in an exported
  call; `del NAME` of globals and `aot/del-global`; a default-mode (`@compiled`) check that N-12 still refuses regions for
  `__del__` classes; `aot-check` sync (0 blocking findings on the benchmarks, the compile-set diff of the benchmarks
  against develop, no change in `binary_trees.py`).

**Done when.**

- A corpus of at least 80 programs (every numbered rule of the specification above, each with the rebinding, `del`,
  scope end, container, field overwrite, cascade, exception and `sys.exit` variants) prints the same stdout, exit status
  and last stderr line as CPython 3.15t; red first (every program refused with the finding named) then green.
- A mutant test per release rule (forward local order, statement-end temporaries, borrowed field elision, deferral past
  1000, groups released at the raise) fails the corpus, as `test_aot_release_depth.py` does for the bound.
- ASan, UBSan and LeakSanitizer (`typedpython.yml` `sanitizers` job) clean on the whole corpus, including the injected
  failures; no program leaves an object whose `__del__` did not run.
- The benchmarks' generated C and measured numbers are unchanged (a program with an empty `DelSet` is the guard).

**D1a/D1b as built (agent proposal, not owner-confirmed; `test_aot_tier_d1a.py`, `test_aot_tier_d1b.py`).** What landed, and
where it differs from the design above. Every choice marked "recommended" there was taken.

- *Landed.* `DelSet` (`classes.py`, `ClassAnalysis.del_set`), the refusals, heap counted classes (`alloc.py`: never virtual, never
  region, `heap-rc (del)`), elision off, owned parameters, release at the points of rules 1 to 5, the explicit work stack
  (`tpa_del_drop`, `tp_aot.h`), `rc` 1 around the call with the pending record saved and restored, rule (A) for an exception that
  leaves `__del__`, frame groups, the keep record with the context chain, handler and `finally` scopes, `sys.exit` as a
  SystemExit that unwinds, `del x`. D1c (containers) and D1d (library, shutdown) were refused in D1a and D1b:
  `aot/del-container`, `aot/del-library`, `aot/del-global` (D1d replaced the last two, below).
- *Slot order* comes from `compile()` of the function in CPython itself (`aot/delplan.py`); a name that is not one of its
  `co_varnames` is `aot/del-slot-order`.
- *Release points.* A temporary holding an instance is moved into its consumer (call argument, constructor argument, binding,
  field store, return), released at once after an identity test, or released at the end of its statement (an unused result). The
  front end refuses a method call and an augmented assignment on a call result or a constructor of such a class (4.3.2, "A field of
  an instance that is not a name"; a field read or store of one is the temporary the emitter releases at once), so no other
  temporary exists; any other shape of an instance expression is `aot/del-shape`. A failure releases the temporaries of its
  statement, newest first, before a handler runs or the frame is handed over.
- *`__init__` of a class in DelSet* must be the trivial one (`trivial_init`: each field stored once from the parameter of its
  slot), else `aot/del-field-order`: an `__init__` that can fail half way would run `__del__` on a half built object, whose
  fields CPython reports as missing attributes. The constructor owns the parameters of a class in DelSet (`tpa_cls_<C>_new`).
- *`del x`* (open decision 3 asked only for module globals): a front end addition for a local or parameter that holds an
  instance (`ir.Assign.unbind`). Accepted only outside loops and `try`, and only if the name is not read again later in the
  function (`aot/del-statement`); CPython would raise UnboundLocalError. A global is still `aot/del-global` (a module global
  holding an instance, or an instance in the main guard), with no top-level `del NAME` escape yet (D1d added it, below).
- *Frame groups.* A failing function moves its DelSet slots, in release order (last slot first, parameters last), into a group on
  the pending exception's keep record (`tpa_exc.keep`). A handler (with or without `as`) takes the record, so the frames live to
  the end of the handler; a function that catches shares one group with the exception it caught (`fgv`), so a frame that fails
  from its own handler is released with the last holder (`c1-z` before `c2-q`). The exception being handled is the context of
  the next one raised or passing a `finally`; a handler left by a failure hands its record to the new exception. The record is
  freed groups first, then cause, then context (`BaseException_clear`).
- *Uncaught chained exception.* Measured (CPython 3.15t, two exceptions, one context link): the frames of the context are released
  before those of the final exception (`del a1, del a2, del b`), the opposite of the handler-end order. `tpa_keep_free_uncaught`
  does that for one level of context; a longer chain at the top is untested.
- *Not covered, refused or vacuous.* `aot/del-thread`: no thread construct exists in this tree yet (T1 will have to add it).
  `aot/del-exc-escape`: S3 already refuses an exception value that outlives its handler (`aot/exc-use`). `aot/del-inherit`:
  AOT refuses every base class; the rule fires first for a class that defines or inherits `__del__`. `x.__del__()` is
  `aot/del-call`. A class with `__del__` that is an exception is S3's `aot/exc-override`. A `raise` that leaves a handler through
  `raise e` of an outer binding is not distinguished from a bare `raise` (the innermost handler's record is put back).
- *Test switches.* `-DTPA_DEL_STATS` (constructions and finalizers of a class with `__del__`, printed at exit), `-DTPA_DEL_DEFER=n`
  (the deferral mutant), `-DTPA_FAIL_AT` as before.

**D1d as built (agent proposal, not owner-confirmed; `test_aot_tier_d1d.py`).** Open decisions 3 and 9 were taken as
recommended: top-level `del NAME` and `NAME = None` are the way out of `aot/del-global`, and the ignored-exception line of a
library goes to standard error.

- *Shutdown.* A name of the main guard that holds an instance of a class in DelSet (or a list of them) is a module global. The
  entry (`_Fn.main_globals_unbound`, `aot/emit.py`) walks the guard's top-level statements in order: a top-level `del NAME`
  or `NAME = None` unbinds the global, any other assignment binds it, and an assignment inside a nested block (`if`, loop,
  `try`) binds it while a `del` there does not unbind it. A global still bound after the last statement is `aot/del-global`;
  so is a statement that can fail (one that emits a failure path) while two or more globals are bound, since an uncaught
  exception or `sys.exit` would leave both to shutdown, whose order is unspecified. With at most one bound, a failure keeps
  the global in the entry's frame group, which is released after the deeper frames (CPython: the kept frames first, then the
  globals). A normal end of the guard releases nothing (every global is proved unbound).
- *Defaults, class attributes, module globals.* A default value of a function or method, a class attribute and a module-level
  assignment whose expression constructs a class with a finalizer, or a class whose field annotations name one (the AST share
  of DelSet, `aotcheck.finalizer_classes`), are `aot/del-global`, in the AOT front end and in `aot-check`.
- *Library.* `aot/del-library` is gone. An exported signature (a parameter or the result, a list of them included) that
  names such a class is `aot/library-type`. The library compiles the methods of every class with a finalizer and of every
  class the reached code names (`library.reachable`; before D1d no user class could be used inside a library). A failed
  exported call releases the frames its exception kept before it returns (`tpa_lib_drop_keep`, in `tp_aot.h`, under
  `TPA_LIBRARY`); the class and message stay for `last_error`. An error that leaves `__del__` is written by rule (A) and
  does not set `last_error`.
- *Default mode.* N-12 still keeps a class with `__del__` out of a region (checked by a test, not assumed).
- *Benchmarks.* The compiled functions of every benchmark are the ones `origin/develop`'s emitter produces, and
  `binary_trees.py` generates the same C (its hash is pinned).

**Open decisions.**

1. Stderr rule for an exception raised in `__del__`: recommend (A), the final `Class: message` line only (D4 (1) names
   only uncaught exceptions; owner to confirm one line).
2. A cascade deeper than CPython's own trashcan threshold (51,870 levels at 8 MB measured, 50 in 3.12, stack-size
   dependent): AOT never defers for `DelSet` classes and keeps the nested order; accept as a documented difference?
3. Shutdown: refuse any `DelSet` global alive at the end (`aot/del-global`), with top-level `del NAME` or `= None` as
   the way out (CPython's order there is collector-driven and differs between the default and the free-threaded build).
   Add `del NAME` of a module global to the front end?
4. Frame retention by tracebacks (rule 7) and the internal `__context__` / `__cause__` chain: emulate (recommended,
   PR-D1b) or refuse every program that has both a `DelSet` and a `raise` inside a handler. This extends S3, which calls
   the chain unreadable.
5. An exception value outliving its handler: refuse (`aot/del-exc-escape`).
6. Explicit `x.__del__()`: refuse (`aot/del-call`).
7. Objects of `DelSet` shared with threads: refuse until T1 designs it.
8. Slot order taken from the host CPython 3.15 `co_varnames` at build time (recommended) versus re-implementing the
   symtable order.
9. Library builds: the ignored-exception line goes to stderr (recommended) or to a host hook; Android has no stderr.
10. Owned-parameter calling convention for `DelSet` types (a per-type change of the convention of 6.3.1): confirm.
11. Whether D1a may merge before D1b (recommended: no; 1.0 ships D1a to D1d together).

### 6.4 Exceptions

A function returns a status, as the generated C does today; the current exception (class id, message
string, optional fields) is a thread-local record. `try` is a test of the status and a jump. No unwind
tables are needed, which keeps the binary small and works the same on every target including wasm.

## 7. Threads on the free-threaded model

What CPython 3.15t guarantees and AOT must also give: a data race never corrupts memory or the
interpreter; each operation on a built-in container is atomic with respect to other operations on it;
which interleaving happens is unspecified. AOT must produce only results some CPython interleaving can
produce.

- **Parallel loops** (`@compiled(parallel=True)`, N-15) carry over unchanged: the workers already use
  only C and the platform's threads. With native lists there is no copy-in around the region.
- **`threading`.** `Thread(target=f, args=...)`, `start`, `join`, `Lock`, later `Event` and `Queue`.
  A thread-escape analysis marks each allocation site as thread-local or shared: an object is shared
  when it can be reached from a `Thread` argument, from a global that more than one thread function
  touches, or from another shared object.
  - Thread-local objects: plain operations, non-atomic counts.
  - Shared objects: atomic counts; each mutating container operation takes a lock inside the container
    (the role of CPython's per-object critical section); field and global reads and writes are atomic
    loads and stores, so a racing reader sees the old or the new value, never a torn one.
- **Signals.** With no eval breaker there is no point at which CPython-style signal handlers run.
  `signal` is not provided; Ctrl-C ends the process with the same exit status CPython gives for an
  uncaught `KeyboardInterrupt` (death by SIGINT), without the `KeyboardInterrupt` text (owner decision
  D4); a program that catches `KeyboardInterrupt` is a compile error.

The first version has parallel loops only; `threading` is tier T (leader decision D7, not
owner-confirmed).

**Lists that may hold big ints (#465), the one shared container that exists today.** A library build
(`TPA_THREADS`) lets any host thread hold the same list handle. For a raw `i64_list` or an `f64_list` a
racing read and write yields the old or the new value, the same as a C array. For a big-capable
`tpa_int_list` the element is a small int or a counted pointer to a big integer, and the two steps of a
read (load the word, then retain it) and of a store (put the new word, release the old one, freeing it at
zero) are not atomic as a pair: a reader could retain what a writer had just freed, and two writers
could free the old element twice. CPython stays memory-safe under the same race, so AOT must too. The
rule of this section (per-container locking for shared containers) is applied with one small lock inside
each `tpa_int_list` (agent proposal, not owner-confirmed; the rule it serves is the per-container lock
above and the leader's decision of 2026-11-16 that there is no library-wide lock):

- Only under `TPA_THREADS`; the lock field exists only there, so an executable has the layout and the
  code it had, and the code for raw and float lists is unchanged.
- A spin lock on one flag (atomic exchange to take, atomic store of 0 to release, a CPU pause and, after
  64 tries, a yield of the time slice where the platform has a portable one). It cannot deadlock: it is per
  list, no operation holds two (a copy locks only its source), and the code between lock and unlock is
  one load, one count increment or one word exchange, with no allocation, no free, no callback and no
  other lock.
- Element read: under the lock, load the word and retain it; unlock. Element store: take the new
  reference first, under the lock exchange the slot's word, unlock, then release the OLD word (a release
  may free memory, which is not done under the lock). `a[:]` of a big-capable list holds the source's lock
  for its loop of loads and retains; the conversions from a raw list and `[v] * n`, `range` and displays
  write a list no other thread can see yet and take none; the release at count zero has no other owner.
- Result: a reader sees the old or the new element; nothing is freed twice or used after free. Which of
  two writers to the same slot wins is still the caller's business.

## 8. The C-ABI library and the Kotlin call path

Owner decision D5 (2026-11-16): besides the executable, an AOT build produces a C-ABI library that a
Kotlin Multiplatform app links without CPython, from the first version. The shape below is an agent
proposal, not owner-confirmed. It follows rules this repository already has: no runtime reflection and
no lookup by name (AGENTS.md 12.3, 12.4), bindings generated at build time, and the per-platform
calling rules of AGENTS.md 16.

### 8.1 What the library exports

- One C function per exported Python function, `<prefix>_<function>` (as built by #455), with a C signature
  derived from the Python annotations. Which functions are exported is stated in the build (a list of
  entry functions); everything they reach is compiled, the rest of the program is dropped by the linker.
- `<prefix>_init()` runs the module initialisers of section 3 once (idempotent, safe to call from any
  thread) and `<prefix>_shutdown()` frees what they allocated.
- A generated C header and, beside it, a machine-readable description of the same signatures for the
  Kotlin side (8.3). No symbol is found by name at run time. The description's `abi_version` is 2 since #465 (leader
  decision 2026-11-16, not owner-confirmed): the type vocabulary gained `int_list` (8.2), and its `lists` section has an
  `int_list` entry only for a library whose signatures use that kind; a library with no big-capable list at its boundary
  has the C text, the header and the description it had under version 1, except that `abi_version` is 2 (and the comment
  at the top of the C text says so). It is 3 since #443 (tier S2b; agent proposal, not owner-confirmed, the leader
  decides the shape): the vocabulary gained `dict_i64_i64`, `dict_i64_f64` and `dict_i64_bool` (8.2), and the
  description a `dicts` object with one entry per dict kind a signature uses (`key`, `value` and the symbols `new`,
  `set`, `get`, `contains`, `next`, `len`, `retain`, `release`); a library with no dict at its boundary has the C text,
  the header and the description it had under version 2, except the `abi_version` number. It is 4 since #443 (the shape
  is a leader decision of 2026-11-30, not owner-confirmed; names and messages are agent proposals): the vocabulary gained
  `int_list_list` and `f64_list_list` (8.2), and the description a `nested_lists` object with one entry per kind a
  signature uses (`row` and the symbols `new`, `append`, `len`, `get`, `set`, `retain`, `release`).

### 8.2 Types at the boundary

| Python type | C ABI | Kotlin side |
|---|---|---|
| `int`, `float`, `bool` | `int64_t`, `double`, `uint8_t` | `Long`, `Double`, `Boolean` |
| `int` held as a big-integer-capable value inside the function (#462) | A parameter arrives as `int64_t` and is converted where the compiled function holds it so. A result (also an element of a tuple) is converted back with a fit check: one that does not fit `int64_t` fails the call with -1 and the error record `OverflowError`, message "the int result of `<function>` does not fit in 64 bits", and no out value is written. The same call with smaller inputs succeeds | `Long`; the failed call throws `TypedPythonAotException` as for any other error |
| `str` | pointer and length of UTF-8 bytes; an argument is borrowed for the call, a result is owned by the caller and released with `<prefix>_free` | `String`, copied at the boundary |
| `list[float]` / `list[int]`, as an argument and as a result | an opaque counted handle (`<prefix>_f64_list`, `<prefix>_i64_list`) made and read through exported list functions (`_new`, `_len`, `_data`, `_retain`, `_release`); an argument is borrowed for the call, a returned handle is owned by the caller | a class holding the handle, with `DoubleArray` / `LongArray` copied from or to the `_data` address as the app needs |
| a `list[int]` that the classification finds big-capable (#465), as an argument and as a result | the opaque counted handle `<prefix>_int_list`, with `_new` (n zeros), `_len`, `_retain`, `_release` as above and, because its elements are not `int64_t` in memory, `_get(l, i, &v)` and `_set(l, i, v)` instead of `_data`; both return 0 or -1 with the error record: an index out of range (a negative one counts from the end) is the source language's `IndexError` with its two messages, and `_get` of an element that does not fit `int64_t` fails with an `OverflowError` whose fixed message is "the element of the list does not fit in 64 bits" (nothing is written; after a `_set` of a smaller value the same element reads). Which kind a signature has follows from the classification: a list that crosses the boundary is one group with the outside, so the caller can only pass a handle of the kind the signature names, and a change in a helper that several exports share can change another export's list kind, so a header is regenerated and its callers rebuilt together. The two handle kinds are not interchangeable (a wrong one is memory corruption; only the C types prevent it). `_get` and `_set` take the list's own lock (section 7) | a class holding the handle with `get(i)` / `set(i, v)` (the generator's matching class is the next step) |
| `dict[int, int]`, `dict[int, float]`, `dict[int, bool]` (#443, tier S2b), as an argument and as a result | the opaque counted handle `<prefix>_dict_i64_i64` / `_dict_i64_f64` / `_dict_i64_bool` (the runtime's `tpa_dict`; its int keys and values are always big-capable inside, so there is no raw / big split) with `_new()` (empty; clears the error record), `_set(d, key, v)`, `_get(d, key, &v)` (a missing key is the source language's `KeyError`, message the key), `_contains(d, key)` (1 or 0), `_next(d, &pos, &key, &v)` (the items in insertion order from `pos = 0`: 1, then 0 at the end), `_len`, `_retain`, `_release`; a key or value outside `int64_t` cannot be read (`OverflowError` "the key of the dict does not fit in 64 bits" / "the value of the dict does not fit in 64 bits", nothing written, `_next` past the item); a NULL handle is `TypeError` "argument 'd' is a null dict handle". The library never writes a dict parameter of an export (`aot/library-dict-write`: a store, `del`, a method that changes it, binding it to another name, holding it in a list, field or dict, or passing it to a callee parameter that is not read-only by the same rule; a callee that returns its parameter is not read-only, an export that returns it gives back the same handle), so one handle may be read and passed to calls from several threads at once; the caller builds a dict with `_new` and `_set` before sharing it (a `_set` racing a reader is the caller's to prevent). str, bool and tuple keys, str, dict and set values, sets and lists of dicts do not cross yet. Agent proposal, not owner-confirmed | `DictI64I64` / `DictI64F64` / `DictI64Bool`, read-only (8.3) |
| `dict[str, int]`, `dict[str, float]`, `dict[str, bool]`, `dict[int, str]`, `dict[str, str]` (#443, ABI version 6), as an argument and as a result | the opaque counted handles `<prefix>_dict_str_i64` / `_dict_str_f64` / `_dict_str_bool` / `_dict_i64_str` / `_dict_str_str` with the functions of the row above; a str key or value is passed as a str is (`const char *key, int64_t key_len` in, strict UTF-8, CPython's UnicodeDecodeError; `char **key, int64_t *key_len` out, a copy freed with `_free`, strict, a surrogate is CPython's UnicodeEncodeError, and on -1 the pointer is NULL and the length 0). A missing str key is CPython's KeyError, message the key's repr. The library never writes such a dict parameter (`aot/library-dict-write`), so one handle may be read from several threads at once. `str \| None` values and bool or tuple keys do not cross yet. Leader decision 2026-11-30 for the kinds, read-only, and the version, not owner-confirmed (`dict[str, str]` chosen by the agent as the next 1.0 step after #585, not owner-confirmed); the names are agent proposals | `DictStrI64` / `DictStrF64` / `DictStrBool` / `DictI64Str` / `DictStrStr` (keys `String` or `Long`), read-only (8.3) |
| `list[list[int]]`, `list[list[float]]` (#443, ABI version 4), as an argument and as a result | the opaque counted handle `<prefix>_int_list_list` (rows `<prefix>_int_list`: an int row is always big-capable inside, so one kind; leader decision 2026-11-30) / `<prefix>_f64_list_list` (rows `<prefix>_f64_list`), the runtime's `tpa_obj_list` of row handles, with `_new()` (empty; clears the error record), `_append(l, row)`, `_get(l, i, &row)` (a new reference, CPython's convention), `_set(l, i, row)`, `_len`, `_retain`, `_release`; the rows are shared as in the source language; an index out of range is the source language's `IndexError`, a NULL handle `TypeError` "argument 'l' is a null list handle" (or 'row'). The library never writes a list-of-lists parameter of an export (`aot/library-nested-write`: the dict rule, with a store, a method that changes its length or order, another name for it, and a row read from it, also through a list that shares its rows, whose length changes or that is passed to a callee that may change it); it may write a row's elements by the rules of the row's kind. A big-capable `list[int]` (so any int row) whose length the library changes is `aot/library-resize` until tier T gives the growable kind its element lock. `list[list[str]]` is the handle `<prefix>_str_list_list` (rows `<prefix>_str_list`), ABI version 5 (see the `list[str]` row). Agent proposal, not owner-confirmed | `IntListList` / `F64ListList`, whose `get` gives the row's own class (`IntList`, `F64List`) over the same native row (8.3) |
| `str`, and `str` as an element of a returned tuple (#443, ABI version 5) | an argument is `const char *s, int64_t s_len`: UTF-8 decoded strictly as `bytes.decode()` (CPython's `UnicodeDecodeError`); a NULL pointer with length 0 is `""`, with a length above 0 (or a negative length) the ABI-level `TypeError`. A result is `char **out, int64_t *out_len`: a NUL-terminated copy the caller frees with `<prefix>_free`, encoded strictly as `str.encode()` (a surrogate is CPython's `UnicodeEncodeError`). Leader decision 2026-11-30 (strict UTF-8 both ways, copies and `_free`), not owner-confirmed; the messages are agent proposals | `String`; a Kotlin string with a lone surrogate throws `UnicodeEncodeError` with CPython's message before the call |
| `list[str]` (#443, ABI version 5) | the opaque counted handle `<prefix>_str_list` (the runtime's `tpa_str_list`) with `_new(n)` (n empty strings; clears the error record), `_len`, `_get(l, i, &s, &s_len)` (a copy, freed with `_free`), `_set(l, i, s, s_len)`, `_retain`, `_release`. In a library build each list has a spin lock (tp_aot_str.h, Threads): single items under it, short loops under it, and anything that allocates works on a pin (a private copy made under the lock); a sort writes back under it. The library never changes the length of a `list[str]` parameter (`aot/library-resize`). Leader decision 2026-11-30 for the per-list lock (free-threaded safety is the criterion), not owner-confirmed. `list[list[str]]` is `<prefix>_str_list_list`, a list of `<prefix>_str_list` rows with the functions above, Kotlin `StrListList` | `StrList` (`get`, `set`, `toList`, `of`) |
| `str \| None`, `list[str \| None]` (#443, ABI version 6) | a `str \| None` is two C values as a str is; None is a NULL pointer with length 0 (an argument NULL with a length above 0 is the TypeError of a str, and "" is any other pointer with length 0); a None result is NULL with length 0, a str result never NULL. `list[str \| None]` is the handle `<prefix>_str_opt_list` with the functions and the per-list lock of `<prefix>_str_list`; `_new(n)` is `[None] * n`, and `_get` / `_set` carry None as NULL. The length rule of `list[str]` (`aot/library-resize`) applies. `list[list[str \| None]]` stays outside. Leader decision 2026-11-30 (NULL = None), not owner-confirmed; that it is inside version 6, and the names, are agent proposals | `String?` and `StrOptList` (`get`, `set`, `toList`, `of`) |
| `list[list[str \| None]]` (#443, ABI version 6) | the opaque counted handle `<prefix>_str_opt_list_list` with the functions of the other lists of lists (new, append, len, get, set, retain, release), rows `<prefix>_str_opt_list` shared as in Python; read-only rows (`aot/library-nested-write`). Inside a compiled program the rows are built, popped, copied, looped over, indexed twice and printed with their None items; a row of `str \| None` is not compared or searched (as a `list[str \| None]` is not), refused before C. Agent choice as the next 1.0 step after #585 (leader approved the order 2026-12-01), not owner-confirmed; the names are agent proposals | `StrOptListList` of `StrOptList` rows (`List<List<String?>>`), read-only (8.3) |
| a tuple parameter `p: tuple[A, B, ...]` (elements int, float, bool, str), and `list[tuple[A, B, ...]]` (elements int, float, str) as an argument and as a result (#443 S2 item 5, ABI version 7) | a tuple parameter is one C parameter per element, each as that type crosses alone (a str element is `const char *, int64_t`), named `p__0`, `p__1`, ...; its description entries carry `"tuple": "p"` and `"index": i`. A list of tuples is one list handle per element position (`i64_list` or `int_list`, `f64_list`, `str_list`), the way the program holds it (`typedpython/tuples.py`): an argument's entries carry `"tuple"` and `"index"` too, and a function whose result is one has `"returns_tuple_list": true` with the element lists as its out pointers. The element lists of an argument must be distinct lists of one length, else the ABI-level `TypeError` "the element lists of argument 'xs' differ in length" / "... are one list". The list rules hold for each element list (its length fixed across the boundary, `aot/library-resize`). Refused at compile time with the reason (`aot/export`): a nested tuple, a tuple element of another kind (a list, a class), a bool element of a list of tuples (a `list[bool]` does not cross), and a returned `tuple[list[...], ...]` written as such. Leader decision (A)+(B) of 2026-12-03 for the shape, not owner-confirmed; the names, the JSON keys and the messages are agent proposals, not owner-confirmed | a data class per tuple parameter (`<Function><Param>Tuple(v0, v1, ...)`, the convention of the `<Function>Result` class of a returned tuple); a list of tuples is `List<that class>` as an argument (the element lists built, passed and closed by the wrapper) and `List<<Function>Result>` as a result (the element lists read, closed and zipped) |
| an instance of a compiled class, or any other container | an opaque handle (a counted reference) with `<prefix>_release(handle)` | a Kotlin class holding the handle, released deterministically (`close`) with a cleaner as a safety net |
| `None` result | `void` | `Unit` |

The int rows are an agent proposal, not owner-confirmed (the representation they serve, design decision D1 (a), was
approved by the leader on 2026-11-16, not owner-confirmed). The result rule is an ABI-level rule with no counterpart in
the source language, like the null-handle `TypeError`: the source language's int has no limit and the C ABI's has, and
the generated header says so in its Errors paragraph (only for a library that has such a result; the header of a library
whose ints are all proved inside 64 bits is what it was). The `int_list` row and its `OverflowError` are an agent
proposal, not owner-confirmed, and the element rule is, like the int result rule, ABI-level with no counterpart in the
source language; the header says so in a paragraph that exists only in a library that uses the kind.

The list row is a leader decision of 2026-11-16, not owner-confirmed. Reason: an AOT list carries a 16-byte
header (count and length) before its elements, so a foreign array cannot be passed as it is; a handle
also keeps Python's list identity across calls (a function that returns its argument returns the same list,
and two parameters may be one list, as two names are in the source).

Errors: every exported function returns a status; on failure the exception's class name and message
are read with `<prefix>_last_error` on the same thread, and the generated Kotlin wrapper throws a
Kotlin exception carrying both. Nothing unwinds across the boundary.

Threads (leader decision 2026-11-16, not owner-confirmed; the library output is owner decision D5):
there is no library-wide lock and TypedPython has no GIL-like single lock. An exported function may be
called from any Kotlin thread and from several at once, so exported functions are reentrant. The error
record behind `<prefix>_last_error` is thread-local. List counts are atomic in a library build (and stay
non-atomic in an executable build). Module-level mutable state is refused for a library (`aot/library-state`):
tier K has none, since module constants are folded at compile time and a function that assigns a
module-level name makes a local. Concurrent reads and writes of the elements of one list from several threads are
memory-safe for every list kind (agent proposal, not owner-confirmed; the correction of #465): for `i64_list` and
`f64_list` they are what a C or Kotlin array gives, a racing read sees the old or the new value; for `int_list` the
library takes a small per-list lock inside the list for each element access (section 7), because a big element is a
counted object that a racing write could free under a reader. Which of two writers to the same element wins is the
caller's business for every kind, and the generated header says so. This replaces the earlier proposal of one library
lock around each exported call and the earlier text that left every element race to the caller.

### 8.3 Kotlin calling Python (the downcall)

Provenance. That the library output exists is owner decision D5 (2026-11-16). That the desktop JVM
comes first and that the generated Kotlin is self-contained (it reaches `java.lang.foreign` by
reflection once at link time, uses pointers as `JAVA_LONG` and calls through `invokeExact`, and does
not depend on the CPython-embedding library) are leader decisions of 2026-11-16, not owner-confirmed.
Everything below about the shape of the generated API is an agent proposal, not owner-confirmed.

**What exists (#458, desktop JVM).** `GenerateAotLibraryBindingsTask` in the Gradle plugin reads the
`<prefix>.json` of 8.1 (`abi_version` must be 3, and every other value, 1 and 2 included, fails the task and
names the supported version: there are no deployed libraries of an earlier version and the compiler here writes 3
only; a type outside the vocabulary, `int_list` with no `lists.int_list` entry, or a dict type with no entry under
`dicts`, fails the task and names the function) and writes four Kotlin files into one package, plus `IntList.kt`
when the library uses `int_list` and one file per dict kind it uses:

- `AotFfm.kt`, the same text for every library: `TypedPythonAotException(className, message)` and a
  small runtime over `java.lang.foreign` (JDK 21 with `--enable-preview`, or JDK 22 and later). It
  resolves the API reflectively once, binds each symbol to a downcall handle whose type is made of
  `long`, `double`, `byte` and `int` only, and reads and writes native memory through handles bound once.
  Nothing outside `java.base`. A call afterwards is `invokeExact` and nothing else.
- `<Object>.kt`: an object with `load(libraryPath)` (idempotent, thread-safe: loads the library,
  binds every symbol, calls `<prefix>_init`) and one function per export. Names and parameter names
  are the Python names as they are (snake_case kept; a Kotlin hard keyword is backticked). Types:
  `Long`, `Double`, `Boolean`, the list classes, no result type for None, and a generated data
  class `<Name>Result(v0, v1, ...)` for a tuple (also for two elements, so there is one rule). A failed
  call (status -1) throws `TypedPythonAotException` built from `<prefix>_last_error` on the same thread.
- `F64List.kt`, `I64List.kt`: counted native handles with `size`, `get`/`set` (bounds checked on the
  Kotlin side), `toDoubleArray()`/`toLongArray()`, `of(array)`, and `close()` (releases once; use after
  close throws `IllegalStateException`). A list an exported function returns is wrapped as an owned
  handle; the same Kotlin list passed for two parameters is the same handle, so the parameters alias as
  in Python. An unclosed list is not freed by the garbage collector.
- `IntList.kt`, only for a library whose description has the `int_list` entry (#465; the kind and `abi_version`
  2 are a leader decision of 2026-11-16, not owner-confirmed; the class is an agent proposal, not
  owner-confirmed): the Kotlin side of a `list[int]` that may hold values outside 64 bits. It has `size`,
  `IntList(size)`, `IntList.of(LongArray)`, `get`/`set`, `toLongArray()` and `close()` with the ownership rules
  of the other two. It has no memory to read: every `get` and `set` is one `invokeExact` call into the
  library's `<prefix>_int_list_get` / `_set`, so it costs more than `I64List`, which reads native memory
  directly. A failure of that call is the library's error record as a `TypedPythonAotException`: an index out
  of range is `IndexError` with the messages of the source language (there is no Kotlin-side bounds check, so
  the caller sees the same exception as in Python; a negative index counts from the end), an element that does
  not fit in 64 bits is `OverflowError` "the element of the list does not fit in 64 bits" (also from
  `toLongArray()`), and use after `close()` stays an `IllegalStateException`. A signature that takes an
  `int_list` accepts only `IntList`, one that takes an `i64_list` only `I64List`: the classes share no type,
  because handing the library a handle of the wrong kind is memory corruption, so the Kotlin type system is
  the protection. A library with no `int_list` in its description generates the Kotlin it did under version 1,
  except for the `abi_version` number in the comment of the object file. An `int` result that does not fit in
  64 bits is `OverflowError` "the int result of `<function>` does not fit in 64 bits", through the ordinary
  status check, with no special case in the generator.
- `DictI64I64.kt`, `DictI64F64.kt`, `DictI64Bool.kt`, one per entry of `dicts` (#443, `abi_version` 3; agent
  proposal, not owner-confirmed): the Kotlin side of a `dict[int, int | float | bool]`, read-only. It has `size`,
  `get(key)` (null for a missing key, the library's `KeyError`), `containsKey(key)`, `toMap()` (a `LinkedHashMap` in
  the insertion order), `of(Map)` (`_new`, then `_set` in the map's iteration order) and `close()` with the ownership
  rules of the lists. There is no `set`: the library never writes a dict that crossed its boundary, and with no write
  from Kotlin either, one object may be read and passed to calls from several threads at once. A key or value outside
  64 bits is the library's `OverflowError`, from `get` and `toMap()`. Every access is one `invokeExact` call.

Out pointers are per-thread scratch memory: one 128-byte block per thread, allocated on first use from
an automatic arena that the garbage collector frees once the thread is gone. A call costs no
allocation and two threads never share a slot. A function may have at most 16 results.
The helper and the list classes have fixed names, so each library takes its own package.

**How the fixture uses it.** `python-multiplatform-ksp/fixtures/aot` declares the bindings plugin with
`apply false` and registers the task class itself, so no KSP, no `PYTHONHOME` staging and no dependency
on `python-multiplatform` come with it. A front-end-only Python step writes the JSON, the task
generates Kotlin from it into the test source set (and, via `resourceOutputDirectory`, writes
`META-INF/native-image/<packageName>/<prefix>/reachability-metadata.json` with every foreign downcall
descriptor and the `java.lang.foreign` reflection surface for GraalVM native-image without a tracing
agent), and `python -m typedpython aot-lib` links the library as a dependency of the test task only. The
test (`fixture.aot.AotLibraryCallTest`) calls the `nbody` kernels and a small library of failures and
list functions, compares floats bit for bit with CPython, checks exception classes and messages, runs two
threads, checks that every bound `MethodHandle` descriptor matches the generated metadata, and asserts
that no class of the CPython-embedding library is on the classpath and that the process loads no
libpython (Linux: the process's maps; macOS: `vmmap` when it can examine the JVM, otherwise the
classpath check only). The same 36 scenarios are also compiled by `aotNativeCompile` into a standalone
GraalVM native image (`AotNativeImageMainKt`, verified by `aotNativeRun` in `.github/workflows/typedpython.yml`
with `JAVA_HOME` and `PYTHONHOME` removed, #456).

**Not done.** Other platforms (Android `RegisterNatives`, Kotlin/Native cinterop, wasm); packaging of
the library and the generated Kotlin into an app (waits for the owner decision of #25 step 3).

### 8.4 Python calling Kotlin (the upcall)

Today an upcall goes through a function table generated at build time and marshals `PyObject`s. In an
AOT library the same table holds typed C function pointers, filled by the host at `<prefix>_init`:
a Python-side call to a Kotlin function whose stub gives it a signature in the types of 8.2 compiles to
an indirect C call through its table slot. This is the direct call of `typedpython.md` section 4.4,
whose stated prerequisite (stubs generated from the real Kotlin surface) is not done yet. A Kotlin
function with a signature outside 8.2, and every use of a Kotlin library through dynamic Python objects
(the `androidx` binder modules, Compose), is outside the subset and a compile error. So the first
library form serves compute code called from a Kotlin app, not Python-written UI.

A static table of function pointers has no reflection in it, so it fits the GraalVM native-image rule
(AGENTS.md 13); that it works there has to be shown by building the image, as for every upcall.

### 8.5 Platform order, coexistence, packaging

Desktop JVM is the first platform of the library form, then iOS and Android; an AOT library and the
default mode's CPython may coexist in one app (section 10, leader decisions of 2026-11-16). Open: the
artefact's packaging (static library, shared library, or both per target) and how pypackpack and the
toolchain carry it, which waits for the owner decision of #25 step 3.

## 9. Measurement plan

**What is measured** (N-17): binary size, baseline and peak RSS, CPU time, thread scaling. Each beside
the best safe Rust and beside the default mode.

| Metric | How | Notes |
|---|---|---|
| Binary size | size of the stripped executable; also unstripped, and the list of runtime pieces linked | Rust: `--release`, LTO, stripped, as `benchmarks/typedpython/rust/Cargo.toml` builds today. Default mode: the compiled extension plus the CPython runtime and standard library the app ships |
| Baseline RSS | peak RSS of an empty program and of `print("hello")` | this is the number the owner's aim names; the design note for the default mode quotes about 7.6 MB for an empty interpreter and 1.4 MB for an empty Rust program (an earlier investigation, not re-measured here) |
| Peak RSS | maximum resident set of each benchmark run (`getrusage` of the child, or `/usr/bin/time -l` / `-v`) | same input sizes as the time runs |
| CPU time | user plus system time and wall time, median of interleaved runs, as `run.py interleaved` does for wall time today | |
| Thread scaling | speedup at 1, 2, 4, 8 threads for the parallel-loop benchmarks, and for a `threading` workload once tier T exists | Rust column: `std::thread::scope` over the same chunks, no `unsafe` |

**Programs.** The five registered benchmarks (nbody, spectral-norm, fannkuch-redux, binary-trees,
wordfreq), `binary_trees_region.py`, plus an empty program and hello world for the baseline. Each
benchmark's Rust counterpart exists and contains no `unsafe`.

SPEC N-12c and N-17 refer to "an object-heavy benchmark" that no file identified. Leader decision D9
(2026-11-16, not owner-confirmed): binary-trees and one more, proposed by this note and to be added to
the repository. Proposal: **`lru_cache`**, a fixed-capacity least-recently-used cache simulated over a
stream of pseudo-random integer keys: a `dict[int, Node]` plus a doubly linked list of `Node(key,
value, prev, next)`, with a hit moving the node to the front and a miss evicting the tail. Why this
one: binary-trees only allocates immutable, acyclic nodes that die together, which is the best case
for regions. `lru_cache` is the opposite on each count: objects are mutated after construction, the
`prev` / `next` links form cycles (so it exercises the cycle analysis and the collector of 6.3),
lifetimes are individual rather than nested, and a container holds the objects. The best safe Rust
for it is an index arena (`Vec<Node>` with integer links) or `Rc<RefCell<..>>`; both are measured and
the faster one is "the best safe Rust". It needs tiers O and S. A dispatch-heavy program (richards) is
a later addition once inheritance exists.

**Measured today by `run.py aot-measure`** (the CI artifact `typedpython-aot-measure-ubuntu`): empty, hello, nbody,
spectral-norm, fannkuch-redux, and since 2026-12-13 binary-trees (tier O) and wordfreq (tier S: str and a dict).
`lru-cache` (`py/lru_cache.py`) followed the same day, once a dict could hold instances (4.3.2): its Rust column is
the index arena (`rust/src/bin/lru_cache.rs`); the reference-counted shape is `rust/src/bin/lru_cache_rc.rs`, built
with the others and not in the table. Not yet: `binary_trees_region.py` (it has no Rust counterpart of its own).

**Tooling.** `run.py aot-measure` records size, RSS and time in CI. `quiet_aot.py` records time on a quiet machine and thread
scaling: `build` first, at any time, then `measure --write` alone in the quiet window. Its scaling program is
`py/thread_scaling.py` beside `rust/src/bin/thread_scaling.rs`, one sum split over 1, 2, 4 and 8 threads. Read its
speedup, not its ratio to Rust: its ints come from the command line, so no bound is proved and they stay Python's ints of any
size, where the Rust program uses `i64`.

**Where** (leader decision D9, not owner-confirmed). Binary size is measured in CI. RSS is recorded in
CI and also measured once locally, alone, by the coordinating session. Time and scaling need a quiet
machine and are run by the coordinating session alone, as AGENTS.md requires for measurements.

**Targets** are recorded as ratios to Rust per metric and benchmark (leader decision D9). No ratio is
fixed in this note: the first recorded numbers are the Rust and default-mode columns, and "near Rust"
is the owner's phrase.

### 9.1 First recorded Tier K measurements (PR-M1, shared CI runner)

Recorded from CI run `44599101214` (artifact `typedpython-aot-measure-ubuntu`, `#479` / PR `#483`),
on a **shared GitHub Actions runner** (ratios to Rust only; no absolute-time conclusion is drawn from
shared-runner runs):

- **Commit**: `497765876cde1c3a9520f478955eb7e21693f057`
- **Runner image**: `ubuntu26 20261116.202.1`
- **CPU**: `INTEL(R) XEON(R) PLATINUM 8573C`
- **Toolchains**: `Python 3.15.2`, `rustc 1.100.0 (0ef1bc386 2026-11-09)` (`--release`, LTO, stripped), `repeat=3`

| Benchmark | Size | AOT stripped | Rust stripped | Size ratio (AOT/Rust) | RSS ratio (AOT/Rust) | CPU ratio (AOT/Rust) | Wall ratio (AOT/Rust) |
|---|---|---|---|---|---|---|---|
| `empty` | - | 14,464 B | 287,664 B | 0.050x | 1.000x | 0.733x | 0.788x |
| `hello` | - | 14,464 B | 290,912 B | 0.050x | 1.000x | 0.834x | 0.816x |
| `nbody` | 200000 | 47,304 B | 317,800 B | 0.149x | 1.000x | 3.324x | 3.311x |
| `spectral-norm` | 400 | 55,496 B | 317,384 B | 0.175x | 1.000x | 11.849x | 11.719x |
| `fannkuch-redux` | 9 | 35,016 B | 295,848 B | 0.118x | 1.000x | 3.284x | 3.279x |

Note on `max_rss_bytes` in this run: every child reported 38,531,072 B (37,628 KiB), which is the
parent Python process's own resident set inherited across `fork` before `exec` under Linux
`os.wait4(..., ru_maxrss)`. A follow-up should measure child RSS via `/usr/bin/time -f %M` or
`posix_spawn` so the child's own RSS is isolated from the harness process.

### 9.2 Measurements with the child's own RSS (shared CI runner, 2026-12-13)

Recorded from CI run `49032781844` (artifact `typedpython-aot-measure-ubuntu`), after the harness measured each
child's own peak RSS (#488, the follow-up 9.1 asks for). Shared GitHub Actions runner: ratios to Rust only.

- **Commit**: `4c53577e04bdc4472d282b10733302f1ce26346c`
- **Runner image**: `ubuntu26 20261129.15.1`
- **CPU**: `AMD EPYC 9V45 96-Core Processor`
- **Toolchains**: `Python 3.15.3`, `rustc 1.100.1 (20ddd0171 2026-11-25)` (`--release`, LTO, stripped), `repeat=3`

| Benchmark | Size | AOT stripped | Rust stripped | Size ratio (AOT/Rust) | AOT RSS | Rust RSS | CPython RSS | RSS ratio (AOT/Rust) | Wall ratio (AOT/Rust) |
|---|---|---|---|---|---|---|---|---|---|
| `empty` | - | 14,464 B | 287,648 B | 0.050x | 1,416 KiB | 1,872 KiB | 19,312 KiB | 0.756x | 0.789x |
| `hello` | - | 14,464 B | 290,928 B | 0.050x | 1,412 KiB | 1,892 KiB | 19,196 KiB | 0.746x | 0.859x |
| `nbody` | 200000 | 47,304 B | 317,800 B | 0.149x | 1,444 KiB | 2,004 KiB | 20,244 KiB | 0.721x | 3.222x |
| `spectral-norm` | 400 | 55,496 B | 317,384 B | 0.175x | 1,820 KiB | 2,044 KiB | 19,936 KiB | 0.890x | 10.782x |
| `fannkuch-redux` | 9 | 39,112 B | 295,848 B | 0.132x | 1,440 KiB | 1,916 KiB | 19,464 KiB | 0.752x | 2.684x |

The three programs print the same text in all three columns. Size and baseline memory, the owner's aim, are below
Rust's on every row. The CPU column is left out: the runs are tens of milliseconds and the harness reads CPU time in
10 ms steps, so only the wall ratio says anything, and on a shared runner not much.

**Why spectral-norm is 10 times Rust's time, and what was done.** `n = int(sys.argv[1])` is any integer, so `n`, the
two loop variables and everything `eval_a` computes are TAGGED (`aot/rep.py`): every `+`, `*` and `//` is a
small-int test with a big-integer path behind it, where Rust computes in `usize`. That part is the price of exact
ints and stays. The other part was not: at `-O2` Clang inlined the big-integer code into `tpa_int_add`,
`tpa_int_floordiv` and their like, found them too large to inline, and called them from the inner loop (a profile of
the run shows `tpa_int_add` on top). The slow paths are now `TPA_COLD` (out of line) and the fast paths `TPA_INLINE`
(`runtime/tp_aot.h`). Measured on the Mac mini (macOS arm64, Apple clang 21, user time, one run each, the machine
not quiet, load about 3.5, so these are not a recorded measurement in the sense of AGENTS.md):

| Benchmark | Argument | Before | After | Rust | Stripped size before | after |
|---|---|---|---|---|---|---|
| `spectral-norm` | 2000 | 3.65 s | 1.38 s | 0.15 s | 84,064 B | 84,080 B |
| `fannkuch-redux` | 10 | 0.61 s | 0.34 s | not run | 67,352 B | 67,368 B |
| `nbody` | 2000000 | 0.26 s | 0.24 s | not run | 83,944 B | 67,448 B |

What is left of the gap on spectral-norm (about 9 times) is the TAGGED arithmetic itself and that Rust vectorises
the division. Closing it needs a representation that proves `i` and `j` inside 64 bits when `n` came from the command
line (for example a version of the loop guarded by a test of `n` at run time); it is not designed here.
(Since then designed and built as the narrow versions of 5.1: spectral-norm 2000 ran in 0.15 s beside Rust's 0.15 s on
the same machine, not quiet; 5.1 "(2) as built" has the numbers.)

### 9.3 Time and thread scaling on a quiet machine (2026-12-27)

Recorded by `quiet_aot.py measure --write` on the Mac mini (Apple silicon, 8 cores, macOS 26.5.1), alone, from 02:08 to
02:18. The load average was 0.99 at the start. The file is
`benchmarks/typedpython/results/2026-12-27-irackui-Macmini.local-aot-quiet.json`; it holds every run's load as well.

- **Commit** of the binaries: `b328ba826`. The later commits of the pull request change how module-level lists
  compile; none of these programs has one.
- **Toolchains**: `Python 3.15.0rc1`, `rustc 1.98.0` (`--release`, LTO, stripped).
- AOT and Rust ran in alternating pairs, 7 of each. A ratio is the median of the pairs, with the least and the greatest.

| Benchmark | Argument | AOT | Rust | CPython | AOT / Rust (min to max) | AOT RSS | Rust RSS |
|---|---|---|---|---|---|---|---|
| `nbody` | 5000000 | 0.468 s | 0.276 s | 24.65 s | 1.69x (1.68 to 1.70) | 1,360 KiB | 1,424 KiB |
| `spectral-norm` | 3000 | 0.343 s | 0.343 s | 44.00 s | 1.00x (0.99 to 1.00) | 1,456 KiB | 1,520 KiB |
| `fannkuch-redux` | 11 | 2.997 s | 2.827 s | 72.09 s | 1.06x (1.06 to 1.07) | 1,408 KiB | 1,440 KiB |
| `binary-trees` | 18 | 2.335 s | 1.175 s | 9.25 s | 1.99x (1.98 to 2.00) | 34,352 KiB | 17,952 KiB |
| `wordfreq` | 5000000 | 0.676 s | 0.229 s | 3.64 s | 2.95x (2.94 to 2.98) | 8,768 KiB | 6,656 KiB |
| `lru-cache` | 5000000 | 0.623 s | 0.235 s | 3.06 s | 2.66x (2.63 to 2.67) | 2,960 KiB | 2,224 KiB |

The three programs that only compute use no more memory than Rust's. The three with objects or a dict use 1.3 to 1.9
times as much and take 2 to 3 times as long.

**Threads**: `thread_scaling` with 20000 rows, the speedup against the same program with one thread.

| Threads | AOT | Speedup | Rust | Speedup |
|---|---|---|---|---|
| 1 | 2.274 s | 1.00x | 0.387 s | 1.00x |
| 2 | 1.157 s | 1.97x | 0.200 s | 1.93x |
| 4 | 0.599 s | 3.80x | 0.104 s | 3.70x |
| 8 | 0.519 s | 4.38x | 0.073 s | 5.31x |

Up to 4 threads both programs scale alike. The row for 8 is weaker evidence: the load average rose from 2.2 to 3.4
during it, and the pairs of its ratio lie further apart (6.6 to 8.0; 5.7 to 5.9 with 1 to 4 threads).

**Why one thread takes 5.9 times Rust's time here, when `spectral-norm` computes nearly the same expression as fast as
Rust.** The difference was the narrow versions of 5.1: on that day a program with threads got none. `n` comes from
the command line, so nothing proves `i`, `j` and the product inside 64 bits, and every `+`, `*` and `//` of the inner loop
was any-size arithmetic: a small-int test with a big-integer path behind it. `spectral-norm` as written had the same cost
before it had narrow versions (9.2: about 9 times Rust's time). It was a limit of the compiler, not a cost of threads. Since
then programs with threads have narrow versions, and so have loops over ints that were read from a field (5.1 "(3)");
this table has not been measured again on a quiet machine.

## 10. Decisions

The first draft of this note listed ten choices as options. They were answered on 2026-11-16 (relayed
by the leader in a team message of that date). Who decided is part of the record; a leader decision
adopts the agent's proposal and is **not owner-confirmed**.

**Owner decisions (2026-11-16, choices among the options asked).** "What a program computes differs in
nothing" stays as it is.

- **D4. Differences from CPython that are accepted: all four.** (1) The traceback lines of an uncaught
  exception; the final `Class: message` line and the exit status are kept. (2) Behaviour at memory
  exhaustion. (3) Ctrl-C without the `KeyboardInterrupt` text. (4) The recursion limit: recursion runs
  to the C stack limit instead of stopping at 1000 frames.
- **D5. What is built: (b).** The executable, and from the start also a C-ABI library that a Kotlin app
  links without CPython (section 8).
- **D6. Marking: (a).** An AOT build compiles every function of the program automatically; `@compiled`
  is for the `parallel` / `fastmath` options.

**Leader decisions (2026-11-16; agent proposal adopted, not owner-confirmed).**

- **D1. Integers that cannot be proved inside i64: (a).** Our own small-int / big-int value, linked
  only when needed, plus a strict build option that makes an unproven operation a compile error. Ending
  the program on overflow is excluded: its result differs from CPython's.
- **D2. Reclaiming memory: (a).** No object, then regions, then reference counting with static
  elision; a small cycle collector only when the program has a class that can form cycles.
- **D3. Order of the tiers: (a).** K, then O, then S, then T, measuring after each.
- **D7. Threads in the first version: (a).** Parallel loops only; `threading` is tier T.
- **D8. Provided standard library.** The first list of section 4.5 (part of builtins, `math`, `sys`,
  `time`), and the principle that a provided module is written in the subset itself where possible.
- **D9. Measurement.** Object-heavy benchmarks: binary-trees and one more proposed in section 9
  (`lru_cache`), added to the repository. Targets recorded as ratios to Rust. Size in CI; RSS in CI and
  once locally, alone, by the coordinating session.
- **D10. Runtime language: (a) C.** The leader notes that C rather than Rust is a direction the owner
  had already confirmed.

- **Lists of ints: static classification (leader decision 2026-11-16, not owner-confirmed).** Each group of
  `list[int]` names is RAW or big-capable by a whole-program classification that runs in the same fixpoint as the int
  representations (section 5, "Lists of ints"); a big-capable list has tagged elements, and the C ABI gets the
  `int_list` kind and `abi_version` 2 (section 8.2). The side-table design approved earlier the same day is
  withdrawn. Reason: a side table on every int list would make every element read a tagged value, which breaks
  the assumption the representation inference and the sound re-proof rest on (an element of a raw list is an int64, so
  `a[i] + 1` over a list nothing big ever reached stays plain machine arithmetic), and it would have cost every
  list, including the ones of spectral_norm, nbody and fannkuch's `perm`, a lookup that only a few lists need.

**First code after this note** (agreed by the leader): the check-only mode of section 11, which changes
no behaviour and reports every construct of a program that would be an AOT compile error.

**Leader decisions on the points left open (2026-11-16, not owner-confirmed).**

- First platform of the library form: desktop JVM (the cheapest to verify in CI); iOS and Android next.
- One app may hold both an AOT library and the default mode's embedded CPython. Neither passes its
  objects to the other (the boundary is the types of section 8.2 only) and each is initialised on its
  own.
- `lru_cache` is the second object-heavy benchmark.
- Packaging of the library artefact stays open: it waits for the same owner decision as #25 step 3.
- Verifying the Kotlin downcall inside a GraalVM native image is issue #456 and a completion condition of tier K
  (leader, 2026-11-16, not owner-confirmed; AGENTS.md 13 applies to the library as it does to upcalls).

## 11. What this note does not establish

- When this note was first written no size, memory or time number for AOT existed. Sections 9.1 and 9.2 now record
  size, RSS and wall ratios from shared CI runners, and 9.3 time, RSS and thread scaling on a quiet Mac, with the
  object-heavy `lru_cache`. What is still not recorded: a quiet machine other than that Mac, and more than 8 threads.
- Float formatting (`repr`, f-string specs) must reproduce CPython's digits exactly. A shortest
  round-trip algorithm gives the same `repr` digits; fixed-precision formatting through the platform's
  `printf` is correctly rounded on current glibc, musl, Apple libc and UCRT, but that has to be shown
  by differential tests on each target, or replaced by our own conversion.
- The thread-escape analysis of section 7 is designed in 4.4.1 (agent proposal, not owner-confirmed); the cycle
  analysis of section 6.3 has its own sections 6.3.1 and 6.3.2.
- How much of the default mode's verifier can be reused unchanged for whole-program typing (principle
  3) is not known until the front end is run over whole benchmark programs in a check-only mode. That
  check-only mode is the suggested first piece of code once the decisions above are made: it changes
  no behaviour and reports, per program, every construct that is an AOT compile error.
