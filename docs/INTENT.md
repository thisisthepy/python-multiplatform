# Intent

This file says **why python-multiplatform exists, what it is for, and what it deliberately is not.**
It is the boundary for [`SPEC.md`](SPEC.md): the spec may describe only behaviour that serves the
intent below. Anything else needs a decision from the maintainer first.

Sources: the maintainer's statements (quoted, in the original Korean where they were given that way),
the user-authored `python_for_kotlin_binding.mermaid` and `sample/` app, and the design decisions in
`docs/design/`. Lines that are inference rather than a maintainer statement are marked.

---

## 1. Purpose

> "CPython 3.13 을 Kotlin Multiplatform 에 임베딩하여 Kotlin ↔ Python 상호운용"
>, *Embed CPython in Kotlin Multiplatform and provide Kotlin ↔ Python interoperability.*

python-multiplatform is the **language boundary** of the thisisthepy ecosystem. It puts a real
CPython interpreter inside a Kotlin Multiplatform application so that:

1. **Kotlin can use Python** (downcall) through a Kotlin-idiomatic, typed object model in which
   Python objects behave like Kotlin collections and values (`PyList` is a `MutableList`, `PyDict` a
   `MutableMap`, `PyException` a `Throwable`), as sketched in `python_for_kotlin_binding.mermaid`.
2. **Python can use Kotlin** (upcall): Python code imports Kotlin packages, constructs Kotlin
   classes, calls their methods and reads their properties, written the way Python is normally
   written (`Greeter('Kotlin').greet(2)` in `sample/`).
3. **The same code runs on every target** a Kotlin Multiplatform app ships to: desktop JVM, Android,
   iOS, Android native, and the web (wasm, experimental).
4. **The project's own Python is statically typed by default** (TypedPython). The maintainer's goal:

   > "파이썬을 컴파일 언어 및 타입 안정화, 정적 타입 검사, 컴파일 타임 타입검사를 지원할 수 있도록"
   >, *Support Python as a compiled language with type stability, static type checking and
   > compile-time type checking*, so that Python stays usable as AI-friendly languages such as Rust
   > and TypeScript gain ground.

   > "TypedPython을 별도 레포가 아니라 PythonMultiplatform의 기본 동작이 될거야"
   >, *TypedPython is not a separate repository; it will be PythonMultiplatform's default behaviour.*

   The maintainer chose the scope "검사만 기본, 컴파일은 opt-in" (2026-10-02): every user Python source
   is **checked** by default; **compiling** it to native code is opt-in. The compiled code still runs on
   the embedded CPython, as an extension module (`docs/design/typedpython.md`).

   TypedPython reaches plain Python users as a **distribution**, not as a new interpreter (maintainer,
   2026-10-30: "배포판 방식을 생각했다는거야"). The thisisthepy CPython build ships with TypedPython in
   it. The `typedpython` wheel is attached to the GitHub Release and is not published to PyPI
   ("그냥 github release로만 해도 충분한거라는거지 ... 그냥 우리 배포판으로 배포하면 되는거").

   **Develop interpreted, deploy compiled** (maintainer, 2026-11-16). Building Rust costs so much compute
   that many agents building at once exhaust a machine, so the model the maintainer wants is the one Dart
   has (tests on an interpreter, deployment ahead of time) without Dart's handicap of being chosen less for
   having a GC:

   > "개발은 일반 파이썬으로 여러 에이전트로 돌려도 문제 없고, 다 끝나면 배포는 rust만큼 최적화가
   > 가능하다면 최상인거지"
   >, *Development runs as plain Python, fine for many agents at once; once it is done, deployment
   > optimised as far as Rust would be the best outcome.*

   So TypedPython source is always valid Python that runs unchanged on the interpreter, which is how it
   is developed and tested with no build step; compiling it is the deployment step. The maintainer asked
   (2026-11-16, "그래 인텐트에 추가해") to record the safety and memory stance that goes with it, as the
   design already has it:

   - **Memory safety: compile only what is proven.** Not Rust's whole-program ownership proof, which
     Python's shared mutable aliasing would turn into `Rc<RefCell>` and `unsafe` (the reason C was chosen
     over Rust, `docs/design/typedpython.md` §4.3). The IR verifier proves a function safe before any C is
     emitted (definition before use, matching types, array bounds proven or checked at run time, one
     ownership rule for object references); a function it cannot prove stays interpreted, with the reason
     reported. Generated C touches memory and `PyObject` only through the runtime helpers, and leaving an
     assumption (overflow, a failed guard) falls back to the interpreter with CPython's result (§4.3.1).
     Sanitizers, differential tests against the interpreter, fuzzing and planted-mutant tests are the net
     outside the proof.
   - **GC: kept for Python's behaviour, avoided where it cannot be observed.** Compiled code computes what
     CPython computes, so the GC and reference counting are not removed. Their cost is avoided only where
     no Python code can tell the difference (`id`, `gc.get_objects`, `__del__` timing,
     `sys.getrefcount`): scalars and arrays are unboxed, objects local to a function are not created,
     reference counting is skipped for objects proven thread-local, and a tree that lives and dies inside
     compiled code is allocated in a region with no GC header (§4.3.4). Anything observable stays a real
     CPython object.

   **An opt-in AOT mode with no interpreter** (maintainer, 2026-11-16: "너가 제시한 AoT모드 좋은거 같아.
   도입하도록 해."). Because the default mode always ships CPython for its interpreted fallback, its binary
   size and baseline memory stay above Rust's. The AOT mode is chosen per build: when the whole program
   passes the verifier, it is emitted as a standalone binary that does not ship the interpreter, and code
   the verifier cannot prove is a **compile error** instead of an interpreted fallback. Its aim is binary
   size and baseline memory near Rust's. The default stays as it is: any Python runs, unprovable code is
   interpreted. A program accepted by the AOT mode must compute what CPython computes for it; the mode
   narrows which programs are accepted, never what an accepted program means.

   **No garbage collector in an AOT program by default** (maintainer, #735):

   > "GC를 기본적으로 안 쓰는 걸로 하고 컴파일 오류가 나는데 그게 우리 사용자가 작성한 코드 거가 아니라서 수정이 불가능한 경우에만 작은 GC를
   > 허용하는 형태로 돌 수 있도록 끄는 설정을 도입하는 게 더 낫지 않아?"
   >, *Would it not be better to use no GC by default, and when that gives a compile error in code our user did not write and so cannot
   > change, only then have a setting that allows a small GC?*

   On whether users may name their own modules too (2027-01-02):

   > "1번 기본적으로는 비허용 flag해서 사용자 코드도 느슨하게 가능하도록 허용 가능."
   >, *Not allowed by default; with a flag, user code may be allowed it as well, loosely.*

   So a class that can form a reference cycle is a compile error in an AOT build, and a setting allows the small collector for the modules it
   names, the user's own included. Reference counting stays. The default mode, which ships CPython, is not affected.

5. **High-performance kernels are written in Python too** (TypedPython tier 2). The maintainer first
   asked to explore it ("GPU 관련 최적화까지도 별도 언어 없이 지원할 방안을 모색해보자") and on
   2026-10-04 made it a commitment ("GPU 커널 등 탐색을 약속으로 올려"), so that TypedPython can stand
   where Mojo stands without leaving Python syntax:

   - **GPU kernels** are valid Python functions marked `@kernel`, compiled **ahead of time** for Vulkan
     (Android, desktop), Metal (iOS, macOS), WebGPU (web) and CUDA (desktop). iOS forbids runtime code
     generation, so nothing is compiled on the device.
   - **CPU SIMD** is part of the `@compiled` tier: vectorised native code for NEON and AVX from the
     same valid Python.
   - A kernel still runs unmodified on plain CPython, which is how it is debugged and how its numbers
     are checked.
   - Kernels land in the existing ecosystem as torch ops through torchnative, not in a separate tensor
     runtime.

   The backend choice is in `docs/design/typedpython.md` §5; the evidence is in
   `docs/investigations/typedpython-kernel-backend.md` and `typedpython-kernel-ir.md`.

The CPython version moved on from 3.13 (the build pins 3.14.x today and offers opt-in free-threaded 3.14t builds
on desktop only); the intent, embed **CPython itself**, not a re-implementation, is unchanged.

## 2. Principles

### 2.1 Upcalls must survive a closed world

> "업콜은 GraalVM 네이티브 이미지에서도 동작해야 한다, JVM 에서만 통과하는 업콜은 완료가 아니다."
>, *Upcalls must also work in a GraalVM native image. An upcall that passes only on the JVM is not
> complete.*

Kotlin/Native has no useful runtime reflection and GraalVM native image is closed-world. Therefore
the Python → Kotlin direction is driven by a **function table generated at build time**, never by
runtime reflection or name lookup.

### 2.2 Kotlin names are Kotlin names

> "바인더는 어떠한 경우에도 코틀린 쪽 네임스페이스를 다른 이름으로 바꿔서 내보내서는 안된다."
>, *The binder must never, in any case, export a Kotlin namespace under a different name.*

A Kotlin package is importable from Python under its own fully-qualified name and nothing else.
`androidx.compose.ui` in Python means the original Kotlin `androidx.compose.ui`.

### 2.3 Pythonic layers are real Python packages, built on top

> "pythonx 에는 실제 패키지가 존재해야 하고, pythonx 의 코드는 androidx 모듈을 가져와서 pythonic 하게
> 사용 가능하도록 구조를 수정"
>, *pythonx must exist as a real package, and its code imports the androidx modules and makes them
> usable in a Pythonic way.*

`pythonx` lives in the separate **pythonx-compose** repository. This repository supplies what such
a package needs, importable Kotlin packages, Kotlin extension functions reachable as Python methods,
type stubs, and must not stand in for it or prevent its files from loading.

### 2.4 Kotlin idioms appear as Python idioms

A Kotlin **extension function appears in Python as a method on the receiver's proxy**:
`Modifier.padding(16.dp)` in Kotlin is a method call on a `Modifier` proxy in Python, so chains such as
`Modifier.padding(16).size(24)` compose (`docs/design/kotlin-extensions-in-python.md`).

### 2.5 The cost of crossing is measured, not assumed

Every boundary mechanism is accompanied by measurement tests (per-call FFI cost, pointer boxing,
reference-count round trips, string marshalling, collection conversion). Overhead is a design input.

### 2.6 One table, every platform

Behind the per-platform entry point, every platform uses the same generated function table. There is
no per-platform Python → Kotlin binding code to maintain.

> Inferred, confirm with the maintainer: this "one mechanism everywhere" property is a goal, not
> only an implementation detail. It is stated as a decision in `PROJECT.md` and `docs/design/upcall.md`.

## 3. What it deliberately is NOT

| Not this | Why |
|---|---|
| A binder that renames namespaces (`androidx` → `pythonx`, or any other) | §2.2 |
| A replacement for the `pythonx` packages | §2.3, they are real packages in their own repository |
| Runtime-reflection or name-lookup based binding | §2.1, impossible under Kotlin/Native and native image |
| A hand-written wrapper per Kotlin function or class | Generic adaptation plus generated tables; per-declaration wrappers were tried in 2024 and rotted (`docs/archive/pythonx-adapter-design.md`) |
| A Python re-implementation, transpiler, or JVM-hosted Python | It embeds CPython itself, so C extensions keep working. TypedPython (§1.4) does not change this: checked code is ordinary Python, and compiled code is a CPython extension module, not a translation to another runtime |
| A build tool, dependency resolver or packager | That is pypackpack (the work) and toolchain (the Gradle vocabulary) |
| A sub-interpreter parallelism model | Rejected: extensions that do not declare multi-interpreter support fail to import; parallelism comes from free-threaded CPython |
| A vendored interpreter | The build downloads and verifies CPython per platform |
| Stubbed-out uniformity (`JClass` / `KClass` / `ObjcClass` faked where the platform lacks them) | Each works only where the platform really has it |

> Inferred, confirm with the maintainer: the build-tool and packager row is taken from
> `docs/design/ecosystem.md` ("ppp owns the work, toolchain owns the Gradle vocabulary, this
> repository owns the language boundary"), which states the intended division of labour rather than
> quoting the maintainer.

## 4. Who it is for

- Kotlin Multiplatform developers who want to use Python libraries from Kotlin on every target.
- Python developers who want to drive Kotlin libraries, Compose UI in particular, from Python,
  through pythonx-compose.
- The sibling thisisthepy projects (pythonx-compose, toolchain, pypackpack, torchnative, Gemstone)
  that build on this boundary.

> Inferred, confirm with the maintainer: the audience list is derived from the sample app, the
> README and `docs/design/ecosystem.md`; it was not stated as a list.
