English | [한국어](docs/locale/README_ko.md)

<div align="center">

# 🐍 python-multiplatform

**Real CPython inside Kotlin Multiplatform, Kotlin calls Python, Python calls Kotlin, on every target.**

[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![Kotlin Multiplatform](https://img.shields.io/badge/Kotlin-Multiplatform-7F52FF.svg?logo=kotlin&logoColor=white)](https://kotlinlang.org/docs/multiplatform.html)
[![CPython](https://img.shields.io/badge/CPython-3.15-3776AB.svg?logo=python&logoColor=white)](https://www.python.org/)
[![Platforms](https://img.shields.io/badge/platforms-JVM%20%7C%20Android%20%7C%20iOS%20%7C%20Android%20native%20%7C%20wasm%20(exp.)-lightgrey.svg)](#-platforms)

[Guide](https://thisisthepy.github.io/python-multiplatform/) ·
[Design notes](docs/design/) ·
[Roadmap](docs/roadmap/ROADMAP.md)

</div>

---

## 💡 Why

Python has the libraries; Kotlin Multiplatform has the reach, desktop, Android, iOS, the web.
python-multiplatform puts **the real CPython interpreter** inside a Kotlin Multiplatform app and
builds a two-way bridge across it:

- Kotlin gets a **typed, Kotlin-idiomatic object model** over Python: a `PyList` *is* a `MutableList`,
  a `PyDict` *is* a `MutableMap`, a Python error *is* a `Throwable`.
- Python gets **Kotlin classes as ordinary Python**: `Greeter('Kotlin').greet(2)`, `await` on a
  `suspend fun`, Kotlin extension functions as methods, all through a table generated at build time,
  so it works where reflection does not: Kotlin/Native and GraalVM native images.

It is CPython itself, not a re-implementation, so C extensions keep working.

## ✨ Features

- 🔌 **Downcalls**: the CPython Stable ABI (~330 functions) as one `expect` surface with an `actual`
  per platform: Panama `invokeExact` on desktop, `RegisterNatives` JNI on Android, cinterop on Native.
- 🧩 **Object model**: `PyObject`, `PyType`, `PyException`, basic types, `PyList` / `PyDict` /
  `PySet` / `PyTuple` implementing Kotlin collection interfaces, modules, callables, conversion.
- 🚀 **Upcalls**: a KSP processor generates a function table; Python constructs Kotlin classes, calls
  methods, reads and writes properties, and `await`s `suspend` functions with cancellation.
- 📦 **Bind prebuilt libraries**: the Gradle plugin walks jars (Compose included) and generates the
  bindings and `.pyi` stubs, with default-argument omission and value-class support.
- ♻️ **No manual memory management**: wrappers release their Python reference when collected. One known
  limit: a cycle through a `PyObject` field of a Kotlin object is not freed until the field is emptied (#737).
- 🧪 **Measured**: every boundary mechanism ships with overhead tests; the cost table is rendered from
  real runs ([cost table](docs/investigations/cost-table.md)).

## 🚀 Quick start

The libraries and the Gradle plugins are on Maven Central since 1 January 2027. `mavenCentral()` is the only repository
they need, for the plugins too; an Android target also needs `google()`:

| Coordinates | What |
|---|---|
| `org.thisisthepy:python-multiplatform:3.15.0-1` | the runtime and the object model, for every target |
| `org.thisisthepy:python-multiplatform-compose:3.15.0-1` | Compose from Python (Android, desktop, Kotlin/Native desktop) |
| plugin `org.thisisthepy.python.multiplatform.bindings`, `3.15.0-1` | generates the bindings Python sees |
| plugin `org.thisisthepy.python.multiplatform`, `1.0.1` | packs your Python code and its packages into the app ([toolchain](https://github.com/thisisthepy/toolchain)) |

```kotlin
// settings.gradle.kts
pluginManagement { repositories { mavenCentral(); google() } }                  // google(): Android only
dependencyResolutionManagement { repositories { mavenCentral(); google() } }

// build.gradle.kts
plugins {
    kotlin("multiplatform") version "2.4.20"
    id("org.thisisthepy.python.multiplatform.bindings") version "3.15.0-1"
}
kotlin {
    jvm("desktop")
    sourceSets.commonMain.dependencies { implementation("org.thisisthepy:python-multiplatform:3.15.0-1") }
}
```

Checked in an empty project with Kotlin 2.4.20 (the version the libraries are built with), Gradle 9.5.0, AGP 9.2.0 and JDK 21.

- When Python calls Kotlin in a Kotlin Multiplatform **app**, add `pythonBindings { role.set("app") }`. The module counts as
  a library otherwise, and `FunctionTable` is not generated. The guide's
  [Get started](https://thisisthepy.github.io/python-multiplatform/getting-started.html) has the whole example.
- **Android** needs `compileSdk` 37.1 in the app and in the shared module:
  `compileSdk { version = release(37) { minorApiLevel = 1 } }`. With 37 the build stops at `checkDebugAarMetadata`.
- The plugin `org.thisisthepy.python.multiplatform` needs [`uv`](https://docs.astral.sh/uv/) on the `PATH`, and it
  type-checks your own Python before it packs it: a function without annotations stops the build.

To run the sample app, build from source:

```bash
git clone https://github.com/thisisthepy/python-multiplatform
cd python-multiplatform
./gradlew :sample:run          # desktop demo app (JVM)
./gradlew :sample:runDebugExecutableMacosArm64   # Kotlin/Native desktop, the fork's AppKit window (#191)
./gradlew :sample:packageNativeImage -Psample.desktopOutput=NativeImage   # GraalVM native image, the fork's AWT-free window, macOS (#191)
```

### Kotlin → Python

```kotlin
import python.multiplatform.ffi.PyObject
import python.multiplatform.ffi.Python3
import python.multiplatform.ffi.types.basic.PyInt
import python.multiplatform.ffi.types.collections.PyList

fun main() {
    Python3.initialize()

    // A real Python list of real Python ints, published into __main__.
    val numbers = PyList.fromList(listOf(2L, 3L, 5L, 7L, 11L).map { PyInt.from(it) })
    Python3.import("__main__").setAttr("kotlin_numbers", numbers)

    // One expression, evaluated in __main__.
    val result: PyObject = Python3.eval("sum(kotlin_numbers) * 2")
    println("${result.Type.name}: $result")   // int: 56

    Python3.exec("print('hello from python')")
    // No close() anywhere: each wrapper releases its reference when it is collected.

    // Python buffers sys.stdout. finalize() flushes it and ends the interpreter (call it on the
    // thread that called initialize()); Python3.flush() flushes without ending it.
    Python3.finalize()
}
```

### Python → Kotlin

Any `public` Kotlin declaration is exposed (opt out with `@PythonInternal`):

```kotlin
package org.thisisthepy.python.multiplatform.demo.bindings

class Greeter(subject: String) {
    var subject: String = subject
    var greetings: Long = 0
        private set

    fun greet(times: Long): String { /* ... */ }
    suspend fun greetNow(times: Long): String = greet(times)
}
```

```python
from org.thisisthepy.python.multiplatform.demo.bindings import Greeter

g = Greeter('Kotlin')    # constructs the Kotlin object
g.greet(2)               # calls the Kotlin method
g.subject = 'Python'     # property setter
g.greetings = 99         # AttributeError: the Kotlin setter is private

async def main():
    return await g.greetNow(1)   # a Kotlin suspend fun, awaited
```

Both snippets come from the [`sample/`](sample/) app. The Kotlin package name is the Python module
name, unchanged.

A Kotlin property or parameter of a function type takes a Python function, which Kotlin then calls as often as it likes:

```kotlin
class Button {
    var onClick: (() -> Unit)? = null
    fun click() { onClick?.invoke() }
}
```

```python
button = Button()
button.onClick = lambda: print('clicked')
button.click()
button.click()           # every click, from any thread
button.onClick = None    # Kotlin lets go of the function
```

A callback that refers back to its own button, as `lambda: button.hide()` does, makes a cycle through both languages, and
neither collector frees it (#737). Set `button.onClick = None` when its window closes.

### TypedPython: compile a Python function

Mark a function `@compiled` and TypedPython builds it into a CPython extension module. The file
stays plain Python: it runs unchanged without TypedPython, and a function TypedPython cannot
prove is left interpreted, with the reason printed.

Needs CPython 3.14 or newer and a C compiler (clang, gcc or MSVC). The wheel is on the
[latest release](https://github.com/thisisthepy/python-multiplatform/releases/latest):

```bash
uv venv -p 3.14
uv pip install https://github.com/thisisthepy/python-multiplatform/releases/download/v3.15.0/typedpython-0.1.0-py3-none-any.whl
```

```python
# fib.py
@compiled
def fib(n: int) -> int:
    a = 0
    b = 1
    for _ in range(n):
        t = a + b
        a = b
        b = t
    return a
```

```bash
typedpython check fib.py           # type-check; exit 1 on an error
typedpython build --out . fib.py   # writes fib.cpython-314-<platform>.so next to fib.py
python -c "import fib; print(fib.fib(90))"   # imports the compiled module
```

`compiled` is a builtin once the wheel is installed, so the file needs no import. `typedpython
build` prints `no extension (interpreted)` and the line it stopped at when it compiles nothing.
The design is in [docs/design/typedpython.md](docs/design/typedpython.md).

### Platform setup

<details>
<summary><b>Desktop</b>, apply the Gradle plugin which brings CPython</summary>

```kotlin
plugins {
    kotlin("jvm")
    application
    id("org.thisisthepy.python.multiplatform.bindings") version "<version>"
}
```

The library carries no CPython on desktop: it loads `libpython` and the standard library from
`PYTHONHOME`. The Gradle plugin provides both. Without the plugin, set `PYTHONHOME` to a free-threaded
CPython 3.15 that has a shared `libpython`; the error at the start names the file it looked for.

`stagePythonHome` downloads the matching CPython build, verifies it against the release's
`SHA256SUMS`, caches it machine-wide and sets `PYTHONHOME` on `run` and `test`. A `PYTHONHOME` you set
yourself is never touched; disable staging with `pythonBindings { stagePythonHome.set(false) }`.
A Compose Desktop app packaged with `createDistributable` (or a `package*` task) carries the staged
stdlib and `libpython` in its resources and starts without `PYTHONHOME`
(`pythonBindings { packagePythonHome.set(false) }` turns that off); any other packaging can name its
prefix with `-Dpython.multiplatform.home=...`. See `docs/platforms/desktop-packaged-app.md`.
</details>

<details>
<summary><b>Android</b>, call <code>PythonBootstrap.initialize</code></summary>

```kotlin
import python.multiplatform.env.PythonBootstrap

class MainActivity : ComponentActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        PythonBootstrap.initialize(this)   // unpacks the stdlib once, then starts CPython
    }
}
```

The stdlib ships in the APK and is unpacked to app-private storage on first launch
(measured 237–480 ms on API 26–36), then skipped by a stamp check (4–28 ms). Idempotent.
</details>

## 🧭 Architecture at a glance

```mermaid
flowchart LR
    subgraph Kotlin
      K[Your Kotlin code] --> OM[Object model<br/>PyObject · PyList · PyDict …]
      OM --> FFI["EmbedAPI (expect)<br/>~330 Stable ABI functions"]
      T[Generated function table<br/>KSP · Gradle artifact walker]
    end
    subgraph CPython
      P[Your Python code] --> PX[Generated proxies<br/>Greeter · Modifier …]
    end
    FFI -- "downcall<br/>Panama · JNI · cinterop · wasm" --> CPython
    PX -- "upcall<br/>one entry point per platform" --> T
    T --> K
```

Behind each platform's single entry point, **every platform uses the same generated table**, there is
no per-platform Python → Kotlin binding code. Details: [design notes](docs/design/).

## 🌍 Platforms

| Platform | Downcall | Upcall | Status |
|---|---|---|---|
| Desktop JVM (macOS) | Panama FFM | FFM upcall stub | ✅ full suite, GraalVM native image verified |
| Desktop JVM (Linux, Windows) | Panama FFM | FFM upcall stub | 🟡 wired, never run |
| Android | JNI (`RegisterNatives`) | JNI | ✅ device-tested |
| iOS | cinterop | `@CName` | 🟡 shared suite on simulator |
| Android native | cinterop | `@CName` | 🟡 shared suite on device |
| wasmJs (browser, Node) | Emscripten CPython | `@WasmExport` | 🧪 experimental |

## 📊 Status

Honest summary, see the [roadmap](docs/roadmap/ROADMAP.md) for what is left to do.

| Area | State |
|---|---|
| Interpreter lifecycle, object model, downcall surface | ✅ implemented |
| Object lifetime | ✅ implemented · 🟡 cycles through a Kotlin field are not freed (#737) |
| Upcalls (classes, properties, `suspend`, cancellation) | ✅ desktop · 🟡 other targets |
| Binding prebuilt jars, Compose from Python | ✅ desktop · ⏳ Android / iOS / wasm |
| Binding Kotlin/Native klibs | 🟡 scanner only |
| `.pyi` stub generation | 🟡 partial |
| Python callbacks in function types of your own classes | ✅ desktop from the release after 3.15.0-1 · ❌ 3.15.0-1: `button.onClick = f` raises a cast error |
| Free-threaded CPython 3.15t (the only build on desktop since #158, on Android / iOS since #328 and on wasm since #175) | 🟡 desktop · 🟡 Android / iOS (compiled, not yet run on emulator or simulator) · ⏳ wasm |

## 🧱 The ecosystem

| Repository | Role |
|---|---|
| **python-multiplatform** | The language boundary (this repository) |
| [pythonx-compose](https://github.com/thisisthepy/pythonx-compose) | Pythonic packages over Compose, built on this binder |
| [toolchain](https://github.com/thisisthepy/toolchain) | Gradle vocabulary for building Python apps |
| [pypackpack](https://github.com/thisisthepy/pypackpack) | Python acquisition, dependency resolution, bundling |
| [torchnative](https://github.com/thisisthepy/torchnative) | The real PyTorch ecosystem on device |
| [Gemstone](https://github.com/LogitAI/Gemstone) | Independent project planning to adopt python-multiplatform |

## 📖 Documentation

- 🌐 **[Guide](https://thisisthepy.github.io/python-multiplatform/)** (English / 한국어), source in [`docs/guide/`](docs/guide/)
- 🏗 [Design notes](docs/design/), architecture, downcalls, upcalls, lifetime, threading, binding policy
- 📱 [Platform notes](docs/platforms/), Android FFM, wasm, CPython acquisition, GraalVM verification
- 🔬 [Investigations](docs/investigations/), measurements and audits
- 🗺 [Roadmap](docs/roadmap/ROADMAP.md)
- 🇰🇷 [README in Korean](docs/locale/README_ko.md)

## 🤝 Contributing

This project runs on intent-based, spec-driven, test-driven development: the intent bounds the spec,
the spec drives the tests, and tests are written red before the code. Read the
[contributing section of the guide](https://thisisthepy.github.io/python-multiplatform/#contributing)
before opening a pull request. Building iOS targets requires macOS with Xcode.

## 📄 License

[Apache-2.0](LICENSE) © 2024 thisisthepy
