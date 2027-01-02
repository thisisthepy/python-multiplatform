# Specification

The behavioural contract of python-multiplatform. It must stay inside [`INTENT.md`](INTENT.md).

**How to read the status.**

| Status | Meaning |
|---|---|
| `implemented` | Tests in this repository assert the behaviour; the test files are cited. |
| `partial` | Some of it is asserted, or only on some platforms, or only against a synthetic fixture. What is missing is named. |
| `planned` | Intended, not asserted by any test. |

Status here was assigned from the test sources at the time of writing (2026-10). "Implemented" means
"a test asserts it", not "a test was observed passing in this revision", this document was written
without running Gradle. Tests that only print `SKIP` when no interpreter is available are not counted
as evidence. Paths are relative to the repository root; `PM` = `python-multiplatform/src`,
`GP` = `python-multiplatform-gradle-plugin/src/test/kotlin/python/multiplatform/gradle`.

A behaviour change starts here: edit the item (or add one marked `planned`), write the test, watch it
fail, then implement.

---

## 0. Platforms

| Platform | Kotlin target(s) | Downcall mechanism | Upcall entry | Test path |
|---|---|---|---|---|
| Desktop JVM (macOS, Linux, Windows) | `jvm("desktop")` | Panama FFM, `invokeExact` | FFM upcall stub | `desktopTest → jvmTest → commonTest` |
| Desktop native (macOS Arm64, Linux x86_64, Windows x86_64) | `macosArm64`, `linuxX64`, `mingwX64` | cinterop | `@CName` symbol | `{macosArm64Test, linuxX64Test, mingwX64Test} → desktopNativeTest → nativeTest → commonTest` |
| Android (ART) | `androidTarget` | JNI via `RegisterNatives` | JNI upcall | `androidDeviceTest → jvmTest → commonTest` (device) |
| iOS | `iosArm64`, `iosSimulatorArm64`, `iosX64` | cinterop | `@CName` symbol | `iosSimulatorArm64Test → nativeTest → commonTest` |
| Android native | `androidNativeArm64`, `androidNativeX64` | cinterop | `@CName` symbol | `androidNativeArm64Test → artTest → nativeTest → commonTest` (device, via adb) |
| Web (experimental) | `wasmJs` (Node, browser) | JS / Emscripten CPython | `@WasmExport` | `wasmJsTest` (Node suite; browser subset) |

- **P-1** The library compiles for every target above. `Status: implemented` for desktop, `macosArm64`, `linuxX64`, Android,
  iosSimulatorArm64, androidNativeArm64 and wasmJs (each has a test source set). `partial` for
  `iosArm64`, `iosX64`, `androidNativeX64` (compile-wired, no tests run there).
- **P-1a** (#191) `mingwX64`, the Windows Kotlin/Native desktop target (owner, 2026-11-21: in 1.0, "mingwX64
  is a core target", relayed by the leader in team report `pmp-binder.md`). It embeds python-build-standalone's
  free-threaded `x86_64-pc-windows-msvc` prefix (the archive the desktop's `PYTHONHOME` on Windows is staged from):
  cinterop compiles `Python.h` with `-DPy_GIL_DISABLED=1`, because the Windows `pyconfig.h` serves both builds
  and does not define it, and binaries link the import library `libs/python315t.lib`. At run time
  `python315t.dll` is found beside the executable or on `PATH`, and the prefix is resolved as on the other
  desktop native targets (L-9c), with the Windows stdlib layout `Lib/` (L-3). `mingwX64Main` and `mingwX64Test`
  depend on `desktopNativeMain` / `desktopNativeTest`; `mingwX64Test` runs on a Windows host with `PYTHONHOME`
  set to the prefix and the prefix on `PATH`. `Status: implemented`, `PM/desktopNativeTest/.../DesktopNativeFreeThreadedBuildTest.kt`
  (on `mingwX64Test`; `ci.yml` run 52159109192, job "Desktop Kotlin/Native Tests (Windows x86_64)").
- **P-2** Linux and Windows desktop: the build downloads and links the right CPython archive.
  `Status: implemented`, `desktop.yml` runs `:python-multiplatform:desktopTest` on `ubuntu-latest` and `windows-latest`
  and the Kotlin/Native suites on `linuxX64` and `mingwX64` (`ci.yml` run 52159109192, all four jobs green).
- **P-3** The interpreter is not vendored: Gradle downloads, verifies and extracts CPython per
  platform; the version is set in `gradle.properties`. `Status: implemented` (build logic;
  `GP/PythonHomeStagingTest.kt` covers the naming, URL, checksum and stamp decisions).

## 1. Interpreter lifecycle

- **L-1** `Python3.initialize()` starts CPython; it is idempotent; `Python3.isInitialized` reports it.
  `Python3.exec(source)` runs statements, `Python3.eval(expr, mode, globals, locals)` returns a
  `PyObject`, `Python3.import(name)` returns a `PyModule`. Python errors surface as `PyException`
  carrying the real Python exception (not a printed-and-cleared one).
  `Status: implemented`, `PM/commonTest/.../ffi/Python3Test.kt`, `SmokeTest.kt`, `VersionsTest.kt`.
- **L-1a** (issue #339) A consumer can end the interpreter and get the one-argument evaluation it
  needs without reaching for C API constants. `Python3.eval(expression)` evaluates one expression in
  `__main__`'s namespace (`Py_eval_input`) and returns a new `PyObject`. `Python3.flush()` flushes
  `sys.stdout` and `sys.stderr` (a stream that is `None` or has no `flush` is skipped; an error in
  `flush` surfaces as `PyException`), so output Python buffered is not lost when the process exits
  without finalizing. `Python3.finalize()` is public: it runs `Py_FinalizeEx()` (which flushes the
  standard streams itself), returns its status (0, or -1 when flushing buffered data failed), sets
  `isInitialized` to false, and does nothing (returns 0) when the interpreter is not running. It must
  run on the thread that called `initialize()`; from any other thread, or when this binding did not
  start the interpreter, it throws `IllegalStateException` and leaves the interpreter running. Starting
  the interpreter again in the same process after it is not supported.
  `Status: implemented`, `PM/commonTest/.../ffi/Python3Test.kt`, `PM/desktopTest/.../ffi/InterpreterShutdownTest.kt`.
- **L-2** `Python3.runMain` / `runApp` run a module or `-c` source with argv, map `sys.exit` status to
  a return value, restore argv, and do not finalize the shared interpreter. `runApp(argc: Int, argv: Array<String>): Int`
  has the owner's signature (`python_for_kotlin_binding.mermaid`; pre-agent code f33bcef8: `runApp(argv: Array<String>)`,
  "Run Python script as an application (Automatically initializes Python)"; issue #524 item 7): `argv[0]` is the program
  name and is not parsed, only the first `argc` elements are read (an `argc` outside `0..argv.size` is
  `IllegalArgumentException`), and the interpreter is started first when it is not running. What follows the program
  name is the reduced `python` command line documented on `runApp` (`-c`, `-m`, a script path, `--`); that grammar is
  agent-designed, not the owner's.
  `Status: implemented`, `PM/commonTest/.../RunMainTest.kt`, `RunAppTest.kt`.
- **L-3** Before `Py_Initialize`, a `PYTHONHOME` pre-flight check turns a missing or unusable stdlib
  into a catchable `IllegalStateException` naming the path and version, instead of CPython's process
  abort. `Status: implemented` on desktop (`PM/desktopTest/.../env/PythonHomeCheckTest.kt`);
  smoke-tested on all targets (`PM/commonTest/.../PythonHomeCheckSmokeTest.kt`).
- **L-0** Coordinates (#95, maintainer decision 2026-10-03, following JetBrains): libraries and the Gradle
  plugin are published under the Maven group `org.thisisthepy` (`org.thisisthepy:python-multiplatform`,
  `-ksp`, `-compose`, `-gradle-plugin`; plugin ID `org.thisisthepy.python.multiplatform.bindings`), shipped
  apps under `io.github.thisisthepy` (the sample's application and bundle ID
  `io.github.thisisthepy.python.multiplatform.demo`). Kotlin code packages (`python.*`, the sample's
  `org.thisisthepy.python.multiplatform.demo.*`) do not change. The generated table fragment of a module is
  named from its Maven group and project path (`deriveModuleName`), so since #95 it is
  `Fragment_org_thisisthepy_<path>` (before: `Fragment_io_github_thisisthepy_<path>`); discovery scans the
  whole package, so only the name changed. `Status: implemented`, `GP/PublishedVersionTest.kt`, `GP/WiringTest.kt`.
- **L-4** Desktop: applying the Gradle plugin `org.thisisthepy.python.multiplatform.bindings`
  registers `stagePythonHome`, which downloads the matching CPython, verifies it against the release
  `SHA256SUMS`, caches it machine-wide and sets `PYTHONHOME` on `run`/`test`. A user-set `PYTHONHOME`
  is never overridden; `pythonBindings { stagePythonHome.set(false) }` disables it.
  `Status: implemented`, decisions are unit-tested (`GP/PythonHomeStagingTest.kt`); end to end,
  `python-multiplatform-gradle-plugin/fixtures/artifact/.../StagedPythonHomeTest.kt` asserts that the interpreter runs on the
  staged free-threaded prefix (`desktop.yml` runs it).
- **L-5** Android: `PythonBootstrap.initialize(context)` unpacks the stdlib shipped in the APK assets
  to app-private storage once (a stamp written last decides re-unpacking, including after APK
  upgrades). The files every ABI shares are in `assets/python-common/lib/python<X.Y>/` once, the others in
  `assets/<abi>/lib/python<X.Y>/`; the unpacked tree is both, and is that ABI's own stdlib byte for byte (#729,
  checked by `copyAndroidPythonAssets` when it stages them). It then sets `PYTHONHOME` and starts the interpreter. `Status: implemented` (needs a device),
  `PM/androidDeviceTest/.../env/PythonBootstrapTest.kt`, `PythonPayloadStagingTest.kt`.
- **L-5b** Android: `PythonBootstrap.initialize(context)` gives `ssl` the device's CA certificates, so
  `ssl.create_default_context()` verifies HTTPS servers. The embedded CPython has no CA store of its own,
  and every HTTPS request failed with `CERTIFICATE_VERIFY_FAILED` (torchnative on a Galaxy Z Flip4,
  2026-11-27, #548). `SSL_CERT_DIR` cannot point at the system store, because Android names those files by
  OpenSSL's old subject hash and OpenSSL looks them up by the new one (torchnative tried it on the device).
  So the bootstrap writes the PEM certificates of one store into `<cacheDir>/python-multiplatform-cacerts.pem`
  and sets `SSL_CERT_FILE` to it. The store is `/apex/com.android.conscrypt/cacerts` when it holds
  certificates (Android 14+), otherwise `/system/etc/security/cacerts`. The two are not merged, because
  the APEX store is the updatable one and a CA removed from it must stay removed (leader approval,
  2026-11-27, of the proposal and this reason). User-installed CAs are not included (apps cannot read them). An app that already set
  `SSL_CERT_FILE` keeps its value. `Status: implemented` (needs a device),
  `PythonBootstrapTest.initializeGivesSslTheDeviceCaCertificates` and `CaCertificateBundleTest.kt`.
- **L-6** A consumer's Python payload (jar resource on desktop, APK asset on Android) is extracted once
  and put on `sys.path` before the first import. `Status: implemented` on desktop
  (`PM/desktopTest/.../env/PythonPayloadTest.kt`) and Android (`PythonPayloadStagingTest.kt`).
- **L-7** iOS: the framework carries no stdlib, so `PYTHONHOME` must point at one; the test build
  extracts it. `Status: partial`, exercised by the shared suite on the simulator; no iOS-specific
  lifecycle test beyond `PM/iosSimulatorArm64Test/.../AsyncioAvailabilityProbeTest.kt`. An installed
  app carries its own stdlib: L-11.
- **L-8** Initialisation sets `builtins.compiled` to an identity decorator accepting both `@compiled` (`compiled(f)`) and `@compiled(**opts)` (`compiled(**opts)(f)`), leaving an existing `builtins.compiled` alone, so `@compiled` needs no import on any platform (N-7, issue #42, #358). `Status: implemented`, `PM/commonTest/.../ffi/BuiltinCompiledTest.kt`.
- **L-9** Desktop: a packaged application starts with no `PYTHONHOME` in its environment (issue #60,
  ROADMAP §15.4). The Gradle plugin copies the prefix `stagePythonHome` stages into Compose Desktop's
  application resources (every `prepare*AppResources` task, so `createDistributable` and the
  `package*` tasks built on it) under `python-multiplatform-home/`: the standard library
  (`lib/python<X.Y>/`, or `Lib/` and `DLLs/` on Windows) and the shared library, without
  `__pycache__`, headers, `bin/` or Tcl/Tk. `pythonBindings { packagePythonHome.set(false) }` turns
  this off. At run time, before `Py_Initialize`, desktop takes the first of: `PYTHONHOME` from the
  environment (CPython reads it itself and nothing else happens); the system property
  `python.multiplatform.home`; `<compose.application.resources.dir>/python-multiplatform-home` when
  that directory exists; and, inside a GraalVM native image only (`org.graalvm.nativeimage.imagecode`
  is `runtime`; on a JVM the executable is `java`), `<directory of the executable>/python-multiplatform-home`
  when that directory exists (#246). The plugin stages that one with `stageNativeImagePythonHome`, a
  copy of the same pruned prefix into `<pythonBindings.nativeImageDirectory>/python-multiplatform-home`,
  which does nothing unless `nativeImageDirectory` is set. A prefix taken from a property or a directory goes through L-3's check (a catchable
  `IllegalStateException` naming the path and where it came from), is handed to CPython with
  `Py_SetPythonHome`, and is where `libpython` is loaded from when it contains one.
  `Status: partial`, `GP/PackagedPythonHomeTest.kt` (what is copied, which tasks, the switch);
  `PM/desktopTest/.../env/PackagedPythonHomeTest.kt` (resolution order, `wchar_t` encoding, library
  lookup) and `PackagedPythonHomeLaunchTest.kt` (a child JVM with `PYTHONHOME` removed imports `json`
  from the prefix a property names, or from a Compose resources directory). The
  `createDistributable` run itself is a manual check,
  `docs/platforms/desktop-packaged-app.md`.
- **L-9a** (#74, #729) Desktop loading of `libpython`: no artefact carries it. The JVM loads it from the prefix the
  standard library comes from: `PYTHONHOME`, or a packaged application's own prefix (L-9), in `lib/` or, on
  Windows, at the prefix root with the MSVC runtime beside it. `PYTHON_MULTIPLATFORM_LIBPYTHON` names another file and
  wins. When the file is not there, start-up fails with an `IllegalStateException` that names the file, the paths
  tried and what to do. (Until 3.15.0 the desktop jar held a second copy for four platforms, 30.9 of its 33.3 MB, which was
  extracted to a user cache.) The prefix is python-build-standalone's `install_only_stripped` flavour (#86; URL and
  SHA-256 pinned in `python-checksums.properties`); no host `strip` is involved. `stagePythonHome` extracts the
  archive itself and materialises every symlink/hard link as a copy of its in-archive target (Gradle's `tarTree`
  yields 0-byte files), and the packaged copy fails the build on any 0-byte `libpython*`.
  `Status: implemented` -- `PM/desktopTest/.../ffi/DesktopJarLibrariesTest.kt`, `SidecarLibraryLookupTest.kt`,
  `PM/desktopTest/.../env/PackagedPythonHomeLaunchTest.kt`, `GP/StagedPrefixLinksTest.kt`.
- **L-9c** (#191) Kotlin/Native desktop consumers (`macosArm64`, `linuxX64`). Leader decision 2026-10-25 on #191
  (item 3): "K/N CPython: libpython is shipped beside the executable (dynamic)". At run time (in
  `desktopNativeMain`, `DesktopNativePythonHome`), before `Py_Initialize`, a desktop native binary takes the first
  of: `PYTHONHOME` from the environment (CPython reads it itself); `<directory of the executable>/python-multiplatform-home`
  when that directory exists; `<directory of the executable>/../Resources/python-multiplatform-home` (a macOS `.app`).
  For a consumer applying the Gradle plugin, for each such target the plugin:
  1. registers `stagePythonHome<Target>` (L-9's staging, for that target's platform `macos-aarch64` or
     `linux-x86_64`, whatever the host), in the same per-machine cache;
  2. links every executable and test binary of the target against the staged `libpython<X.Y>t`
     (`-L<prefix>/lib -lpython<X.Y>t`), with the run-time search path
     `@executable_path/python-multiplatform-home/lib` (macOS) or `$ORIGIN/python-multiplatform-home/lib` (Linux), and,
     for debug and test binaries only, also the staged prefix's own `lib` (so a build path never ends up in a
     release binary); the link tasks depend on the staging;
  3. gives the target's host test task (`<target>Test`) `PYTHONHOME=<staged prefix>`, unless `PYTHONHOME` is
     already set (L-9's rule);
  4. after linking each executable, copies the packaged prefix (L-9's includes and excludes) to
     `<the executable's output directory>/python-multiplatform-home`, unless `packagePythonHome` is false.
  On Windows (`mingwX64`, SPEC P-1a) the rule differs where the loader does: binaries link the import library
  `<prefix>/libs/python3XYt.lib` and carry no search path; packaging puts the prefix's `*.dll` (the interpreter
  and the MSVC runtime) beside the executable, where Windows looks, and `Lib/` and `DLLs/` into
  `python-multiplatform-home`; `mingwX64Test` also gets the staged prefix on `PATH`.
  The library's own klib carries no libpython link option; a consumer that does not apply the plugin links it
  itself. `Status: implemented` (#191), `GP/DesktopNativeConsumerWiringTest.kt`, and the fixture
  `python-multiplatform-gradle-plugin/fixtures/desktop-native-consumer/` (`ProbeTest`) on `macosArm64Test`, `linuxX64Test` and `mingwX64Test`
  (`ci.yml` run 52159109192, `desktop.yml`).
- **L-10** Desktop: the library uses no JDK module beyond `java.base`, so it runs on a `jlink`ed
  runtime such as the one Compose Desktop's `createDistributable` bundles (issue #77). In particular
  native memory is reached through `java.lang.foreign`, never `sun.misc.Unsafe` (module
  `jdk.unsupported`): the proxy heap type (`ProxyTypeFactory.createProxyType`, `_pm_proxy_base`) is
  built, and its handle slot read and cleared on deallocation, on a runtime limited to `java.base`.
  `Status: implemented`, `PM/desktopTest/.../ffi/JlinkedRuntimeProxyTypeTest.kt` (a child JVM with
  `--limit-modules java.base` installs the proxy base, and a dropped subclass instance releases its
  handle). The packaged sample's own log is a manual check,
  `docs/platforms/desktop-packaged-app.md`.
- **L-11** iOS: an installed app starts with no `PYTHONHOME` in its environment, and
  `Python.xcframework` carries no standard library (issue #59, ROADMAP §13.1). The library build
  stages one prefix per slice (`iphoneos-arm64`, `iphonesimulator-arm64`, `iphonesimulator-x86_64`):
  the shared `Python.xcframework/lib/python<X.Y>/` merged with that slice's
  `lib-<arch>/python<X.Y>/` (`lib-dynload/`, `_sysconfigdata`), without `__pycache__`,
  `libpython*.dylib`, or the top-level packages `test`, `idlelib`, `tkinter`, `turtledemo` and
  `ensurepip`; `stageIosPythonHomeForXcode` picks the slice from Xcode's `EFFECTIVE_PLATFORM_NAME`
  and `ARCHS` and prints `PYTHON_HOME_DIR=` and `PYTHON_DYLIB_INFO_TEMPLATE=`. An Xcode Run Script
  phase (the plugin's `install-python.sh`, installed by `installPythonXcodeScript`, after Copy Bundle Resources and before Embed Frameworks)
  copies that prefix into `<app>/python-multiplatform-home/` and the consumer's payload (L-6) into
  `<app>/python/`, and moves every `.so` under either into `Frameworks/<dotted.name>.framework`,
  leaving a `.fwork` placeholder, as CPython's `AppleFrameworkLoader` and Apple's rule against loose
  binaries require. At run time, before `Py_Initialize`, iOS takes the first of: `PYTHONHOME` from
  the environment (CPython reads it itself and nothing else happens);
  `<NSBundle.mainBundle.resourcePath>/python-multiplatform-home` when that directory exists. A
  bundled prefix goes through L-3's check (a catchable `IllegalStateException` naming the path and
  where it came from) and is handed to CPython with `Py_SetPythonHome`. With neither, nothing is set
  and behaviour is as before. `Status: partial`, `GP/IosPythonHomeLayoutTest.kt` (slice choice,
  source directories, file selection, a staged fake tree); `PM/iosSimulatorArm64Test/.../env/IosPythonHomeTest.kt`
  (resolution order; the simulator test task's `PYTHONHOME` still wins). The installed-app run on the
  simulator is a manual check, `docs/platforms/ios-app-bundle.md`.
- **L-12** The dev agent (#233; toolchain `docs/design/live-connection.md`, option B): when the launcher sets
  `PYTHON_MULTIPLATFORM_DEV_AGENT` to `port=<n>;token=<t>[;overlay=<dir>]` **and** an installed payload root
  holds the marker `python_multiplatform_devagent.enable`, `Python3.initialize()` loads the embedded agent
  (`src/commonMain/python/python_multiplatform_devagent.py`, generated into Kotlin by `generateDevAgentSource`)
  as the module `python_multiplatform_devagent` and it listens on 127.0.0.1 only. The marker is the build-time
  switch: this library is one artifact for debug and release, so the app's build decides, and toolchain stages
  the marker into debug variants only. Without it the variable is ignored with a warning and no port opens. When
  the variable is unset, the marker's content is the request, in the same grammar and with the same token check,
  because an installed Android or iOS app is given no environment variable (toolchain #154, its Decision 15 (a),
  toolchain team report 2026-11-25 relayed by the leader; #543). The variable wins when set, and an empty marker
  means no agent. The default overlay is `tempfile.mkdtemp()`, which is writable on Android because
  `PythonBootstrap` sets `TMPDIR` to the app's `cacheDir` (`PythonBootstrapTest.initializeLeavesTempfileUsable`). The
  token must be at least 43 characters (`secrets.token_urlsafe(32)`), or the agent refuses to start. The listening
  socket cannot be bound by another socket while it listens: `SO_EXCLUSIVEADDRUSE` on Windows; on POSIX,
  `SO_REUSEADDR` only so that a restarted app can rebind the launcher's port past TIME_WAIT. A connection's first
  message must be `hello` with the token. Then, one JSON object per line: `execute` runs code in `__main__`'s
  persistent namespace, streams stdout and stderr, returns the last expression's value and reports errors with
  their traceback; `complete` completes from that namespace; `push` writes `.py` files (relative `/`-separated paths with no
  `.`, `..`, backslash or drive, resolving inside the overlay, on every OS) into a writable overlay first on `sys.path` and re-imports the loaded ones, children first, through `typedpython.importgate` when the
  app has it (N-7b), keeping the old module when a re-import is refused or fails. A malformed request is printed
  and does not stop the app. `Status: partial`: desktop
  (`PM/desktopTest/.../env/PythonDevAgentTest.kt`: the embedded agent answers over loopback; a child JVM with the
  marker and the variable has an agent on that port, one without the variable has none, one without the marker
  (a release build) opens no port with the variable set, and a short token opens no port; with the variable unset,
  one whose marker holds the request has an agent on that port, the variable wins over the marker, and a marker
  with a short token opens no port; the protocol, token
  length, port takeover and restart: `python-multiplatform/src/test/python/test_devagent.py`, CI `Dev agent
  protocol tests` on macOS and the `dev-agent` job on ubuntu and windows (#238; with `SO_EXCLUSIVEADDRUSE`
  removed, the Windows takeover test fails, checked once); toolchain stages the marker for `enableHotReload`
  builds and passes the variable to the desktop run tasks (toolchain#105), but nothing writes the
  request into an Android or iOS marker in develop yet (toolchain #154, M2; M3); no interrupt; `execute` runs on the agent's thread (no main-thread dispatch yet).

## 2. Low-level C API (downcall surface)

- **C-1** The CPython Stable ABI is declared once as `expect` functions in `EmbedAPI.kt` (≈330) with an
  `actual` on every platform; no CPython-deprecated symbol is declared. `Status: implemented`,
  `PM/desktopTest/.../ffi/EmbedApiSurfaceTest.kt` (source scan), `PM/commonTest/.../ffi/EmbedApiLowLevelTest.kt`
  (round trips, borrowed vs. new references, error indicator).
- **C-2** Desktop calls go through `MethodHandle.invokeExact`, pointers as `JAVA_LONG`; every
  `FunctionDescriptor` linked is declared in the native-image reachability metadata.
  `Status: implemented`, `PM/desktopTest/.../ffi/ReachabilityMetadataTest.kt`.
- **C-3** Android binds through `RegisterNatives` with the calling convention chosen per function;
  re-entrant functions are never `@CriticalNative`. `Status: implemented`,
  `PM/desktopTest/.../ffi/JniCallConventionClassificationTest.kt`, `PM/androidDeviceTest/.../JniWiringTest.kt`.
- **C-4** Every C API call holds the GIL. `Status: partial`, enforced by convention and README rules.
  On a free-threaded build (desktop since #158, see T-2) there is no global lock, and "holds the GIL"
  means the calling thread has an attached thread state (`PyGILState_Ensure`); the rule and `withGIL`
  are unchanged.
  The GIL is released once `Python3.initialize` returns (it saves the main thread state with
  `PyEval_SaveThread`), so every entry into Python goes through `withGIL`, and `withoutGIL` gives it
  up while waiting in Kotlin. Tests: `PM/jvmTest/.../ffi/GilReleaseTest.kt` (desktop and Android
  instrumented), `PM/nativeTest/.../ffi/GilReleaseNativeTest.kt` (iOS simulator, androidNative); a
  second thread runs Python while the first waits in Kotlin, with bounded waits. The "every call holds
  the GIL" half has only `PM/commonTest/.../GilParkingTest.kt` (asserts "does not crash").
- **C-5** A thread CPython creates can upcall into ART: it is attached once per thread and detached when
  it dies. `Status: implemented` on Android, `PM/androidDeviceTest/.../UpcallThreadAttachTest.kt`.
- **C-6** wasm: `Py_ssize_t` boundaries and the `-1` error return are handled at the 32-bit ABI.
  `Status: implemented`, `PM/wasmJsTest/.../WasmPySsizeTBoundaryTest.kt`.

## 3. Object model (Kotlin uses Python)

All in `PM/commonTest`, so they run wherever the interpreter loads.

- **O-1** `PyObject`: `getAttr`, `setAttr`, `delAttr`, `getAttrOrNull`, call (`invoke`), `equals` /
  `hashCode` / `toString` delegate to Python. `Status: implemented`, `PyObjectTest.kt`.
- **O-2** `PyType`: name, bases, MRO, `isSubtypeOf`, `isInstance`, construct by call, `cast` refuses an
  incompatible object. `Status: implemented`, `PyTypeTest.kt`.
- **O-3** `PyException` is a Kotlin `Throwable` carrying the Python exception type and message.
  `PyException.isCancelledError()` is `true` when the underlying Python exception is an instance of
  `asyncio.CancelledError` (`concurrent.futures.CancelledError`), and `PyException.toKotlinException()`
  returns a `kotlin.coroutines.cancellation.CancellationException` with `this` as its `cause` for a
  cancelled error and `this` otherwise (#164). `PyException.toPyObject()` is the exception as a Python object
  (issue #524 item 1; owner answer 2026-11-22, relayed by the leader: "Exception + toPyObject()", keep `: Exception`
  with the Python object reachable via `toPyObject()` as in the pre-agent sketch at f33bcef8; `kotlin.Throwable` and
  `PyObject` are both classes, so the mermaid's "implements Throwable and extends PyObject" cannot be one Kotlin
  class): the original Python exception for one that came from Python, otherwise `type(message)`, or with no
  type the built-in class its Kotlin class mirrors (`PyTypeError("x")` gives `TypeError('x')`, O-3a; agent
  proposal), or `RuntimeError(message)`, built once and the same object on every later call. `PyException.kotlinThrowable` is the original Kotlin
  `Throwable` when the Python exception is a `python_multiplatform.KotlinThrowable` proxy (U-2), the same
  instance, and `null` otherwise.
  `Status: implemented`, `PyExceptionTest.kt`; `toPyObject`: `implemented`, `PyExceptionTest.kt`; `kotlinThrowable`: `implemented`, `PM/commonTest/.../KotlinThrowableProxyTest.kt`.
- **O-3a** (#524, owner 2026-11-22: restore the pre-agent object model and implement its skeleton
  types) A raised Python exception is the Kotlin class of its built-in Python class: every built-in
  exception of CPython 3.15 has a `Py<Name>` class under `ffi.exceptions.errors` whose Kotlin superclass
  is its Python base (`PyKeyError : PyLookupError`), so `catch (e: PyLookupError)` catches a `KeyError`.
  A Python subclass of a built-in exception becomes the nearest built-in class in its MRO; one derived
  only from `Exception` stays a plain `PyException`. `BaseException` is `PyException` itself, and
  `Exception` has no class of its own (single inheritance). `PyStopIteration.returnValue`,
  `PySystemExit.code`, `PyOSError.errno` / `strerror` / `filename`, `PySyntaxError.filename` /
  `lineNumber` / `offset` / `text`, `PyImportError.moduleName` / `path`, `PyNameError.name` and
  `PyAttributeError.name` read the instance's attributes.
  `Status: implemented`, `BuiltinExceptionsTest.kt`, `BuiltinExceptionChainTest.kt`.
- **O-4** Basic types `PyInt`, `PyFloat`, `PyBool`, `PyString`, `PyNone`, bytes round-trip with Kotlin
  values. `Status: implemented`, `PyBasicTypesTest.kt`, `PyValueBytesConversionTest.kt`.
- **O-5** Collections implement the Kotlin collection interfaces: `PyList` (`MutableList`, `fromList`,
  views), `PyDict` (`MutableMap`), `PySet` (`MutableSet`, set algebra, frozenset), `PyTuple` (`List`),
  plus iterators. `Status: implemented`, `PyListTest.kt`, `PyDictTest.kt`, `PySetTest.kt`,
  `PyTupleTest.kt`, `PyIteratorTest.kt`.
  **The hierarchy and element types are the owner's** (issue #524 items 3 and 4; owner, 2026-11-22: restore the code
  shapes agents changed without approval to the pre-agent baseline f33bcef8 and `python_for_kotlin_binding.mermaid`).
  `PyIterable` is an interface that is a Kotlin `Collection<Any?>` whose `iterator()` is a `PyIterator`;
  `PyMutableIterable` is an abstract class extending `PyObject`, implementing `PyIterable` and `MutableCollection<Any?>`;
  `PyList` (also `MutableList<Any?>`) and `PySet` (also `MutableSet<Any?>`) extend `PyMutableIterable`; `PyTuple`
  (`List<Any?>`), `PyFrozenSet` (`Set<Any?>`, not in the mermaid) and `PyRange` are `PyObject`s implementing `PyIterable`;
  `PyDict` is a `PyObject` and a `MutableMap<Any?, Any?>`. `PyIterator` is an interface (`hasNext`, `next(): PyObject`,
  `remove`, a Kotlin `MutableIterator<Any?>`); a Python iterator object is a `PyIteratorObject`, whose `remove()` throws
  `UnsupportedOperationException`, and a list's or set's iterator removes from the container. Elements are `Any?`
  (the mermaid's members take and return `Any`): a write (`add`, `set`, `put`, `contains`, `indexOf`, `remove`,
  `fromList` / `fromSet` / `fromMap`) stores a `PyObject` as itself, `null` as `None`, a Kotlin `Boolean`, integer,
  floating-point number, `String` or `ByteArray` as the Python value, and a Kotlin `List` / `Set` / `Map` as a new
  `list` / `set` / `dict` of converted elements, and refuses anything else with `PyTypeError`; a read (`get`, `removeAt`,
  iteration, a dict's values) answers a `PyObject`. The recursive native projections are the mermaid's names again:
  `PyList.toList()`, `PyTuple.toList()`, `PySet.toSet()`, `PyFrozenSet.toSet()`, `PyDict.toMap()` (members, so they win
  over the standard library's `Iterable.toList()`; that rename to `toNativeList()` was an agent change). `PyDict` also has
  the mermaid's `operator set(key, value)`. Agent proposals, not confirmed by the owner: `Any?` rather than `Any` (so
  `null` can stand for `None`), reads answering `PyObject` rather than a converted value, the name `PyIteratorObject`,
  and the container conversions. The mermaid's `forEach(Consumer)` and `spliterator()` are JVM-only and cannot be
  declared in common code; Kotlin's common `forEach` covers the first. `draft` for this paragraph,
  `PM/commonTest/.../types/collections/IterableHierarchyTest.kt`.
- **O-6** Modules, builtins, callables (bound methods, class/static methods), utilities (range, slice,
  ellipsis), import and GC helpers. `Status: implemented`, `PyModuleTest.kt`, `BuiltinsTest.kt`,
  `PyCallablesTest.kt`, `PyUtilitiesTest.kt`, `PyImportTest.kt`, `PyGCTest.kt`.
- **O-6a** (#524, as O-3a) The baseline's skeleton types are implemented, each a `PyObject` with a
  type-checked `from(PyObject)` that takes its own reference: `PyGenerator` (`send`, `next`,
  `throwInto`, `finish` = `close()`, frame, code, running / suspended), `PyCoroutine` (the same over
  `cr_*`, `awaiting`), `PyAsyncGenerator` (`next` / `send` / `throwInto` / `finish` return awaitables),
  `PyCell` (`contents`, empty cell, `clear`, `of`), `PyCode` (`co_*`: names, argument counts, flags),
  `PyFrame` (code, line, `back`, globals, locals, builtins), `PyWeakRef` (`of` with a callback, `get`
  is `null` once the referent is gone, `proxy`), `PyMemberDescriptor` / `PyGetSetDescriptor` /
  `PyProperty` (`get` / `set` / `delete` on an instance through `PyDescriptor`; a property's getter,
  setter, deleter, `of`, `withSetter`) and `PyPackage` (`path`, `submodule`, `subpackage`). A
  generator's or coroutine's end is `PyStopIteration` with its return value. With no Stable ABI
  accessors for these types, each member reads the documented Python attribute or calls the Python
  method. `Status: implemented`, `PyGeneratorTest.kt`, `PyCodeTest.kt`, `PyWeakRefTest.kt`,
  `PyDescriptorsTest.kt`, `PyPackageTest.kt`.
- **O-7** Conversion: `PyValue` with selectable conversion strategies (`withContext`), lazily cached
  snapshots invalidated on demand; buffer-view types and types with no Kotlin counterpart are refused.
  `Status: implemented`, `ConversionTest.kt`, `PyValueLazyConversionTest.kt`.

## 4. Object lifetime

- **M-1** A Kotlin wrapper owns one Python reference and releases it when the wrapper becomes
  unreachable, no `close()` needed; explicit release is idempotent and runs exactly once.
  `Status: implemented`, `PM/commonTest/.../ref/GCLeakTest.kt`, `RefCountTest.kt`,
  `OwnershipLeakTest.kt`, `DoubleReleaseTest.kt`, `EvalCheckpointTest.kt`.
- **M-2** On Android below API 33 (no `java.lang.ref.Cleaner`), a `PhantomReference` path does the same.
  `Status: implemented`, `PM/jvmTest/.../PhantomCleanerRegistryTest.kt`,
  `PM/androidDeviceTest/.../AndroidCleanerPathTest.kt`.
- **M-3** What a Kotlin object holds in a `PyObject` field is never cleared by Python's cyclic GC. A cycle that
  closes through such a field (field → list or callback → proxy → the same Kotlin object) is therefore **not freed**,
  on any target. CPython cannot see whether Kotlin holds the object too, and until #737 it emptied lists and
  callbacks that Kotlin still used. The way out is the application's: set the field to `null`, `close()` the
  `PyObject`, or let the callback hold the proxy by `weakref`. Cycles through ordinary Python attributes of a
  proxy are collected as before, including on threads CPython created and for Python subclasses of proxies. A
  Kotlin function-type field was never visited and behaves the same.
  `Status: implemented`, `PM/commonTest/.../ref/KotlinFieldCyclesTest.kt`,
  `python-multiplatform-ksp/fixtures/app/.../RefHolderCycleCollectionTest.kt`; the slots themselves:
  `PM/desktopTest/.../ref/CycleCollectionTest.kt`, its native and Android copies, and
  `PM/wasmJsTest/.../WasmCycleCollectionTest.kt`. Nor does Python's GC
  run the finalisers (`__del__`, `weakref.finalize`) of an object that Kotlin holds. Freeing these cycles without breaking
  either rule is open (#737); why weak handles are refused: `docs/design/object-lifetime.md`.
- **M-4** Handles given to Python never alias a reused slot; owned results release when Python drops
  them. `Status: implemented`, `PM/commonTest/.../reflection/HandleTableTest.kt`,
  `ProxyHandleLifetimeTest.kt`, `OwnedResultLifetimeTest.kt`.

## 5. Upcalls (Python uses Kotlin)

- **U-1** A KSP processor generates, at build time, a function table for every `public` Kotlin
  declaration in a module; `@PythonInternal` excludes a class or member. Fragments from several
  modules aggregate; a name claimed twice is an error. No runtime reflection is used.
  `Status: implemented`, `PM/commonTest/.../reflection/UpcallTableTest.kt`,
  `python-multiplatform-ksp/fixtures/app/src/desktopTest/.../GeneratedTableTest.kt`, `python-multiplatform-ksp/src/test/.../SourceRenderingTest.kt`.
- **U-2** One entry point per platform marshals arguments (int, float, bool, str, bytes with NUL,
  objects), turns a Kotlin exception into a Python exception and a `Unit` return into `None`.
  When an `OBJECT` parameter declares `python.multiplatform.ffi.PyObject` in `paramTypeNames`,
  `UpcallTrampoline` passes the Python object itself (including `int` and `bool`) as a `PyObject`
  without consulting `HandleTable` (#480).
  Exception mapping across the upcall boundary (#164):
  - a `PyException` with a live Python exception value (`value != null`), or a Kotlin
    `CancellationException` whose `cause` is a `PyException` with `isCancelledError() == true` and a live
    `value`, restores that original Python exception unchanged;
  - a Kotlin `kotlin.coroutines.cancellation.CancellationException` maps to Python's
    `asyncio.CancelledError` (leaving any exception Python already raised on the indicator untouched; on a
    target where `asyncio` cannot be imported, it falls back to `RuntimeError`);
  - a `PyException` with no live value is raised as its own Python class: its `type` when it has one,
    otherwise the built-in class its Kotlin class mirrors (`PyTypeError` raises `TypeError`, O-3a), with
    `errMsg` as the message and its Kotlin `cause`, if any, on `__cause__`; a plain `PyException` with no
    `type` falls through to the next rule (#524; agent proposal, not confirmed by the owner).
    `Status: implemented`, `PM/commonTest/.../upcall/KotlinRaisedPyExceptionTest.kt`.
  - any other Kotlin `Throwable` maps to `RuntimeError(message)` with `__cause__` set to a `BaseException`
    representing the original Kotlin throwable (`str()` of it is `"<KotlinSimpleClassName>: <message>"`,
    recursively chaining Kotlin `cause` onto `__cause__`, or restoring a nested `PyException` cause's live
    `value` as `__cause__`).
  - **The Kotlin throwable on `__cause__` is its proxy** (#164 item 6; owner decision 2026-11-22, relayed by the
    leader: "a Kotlin Throwable seen from Python is a Python exception class that IS the proxy of the original
    Throwable object (no copied kotlin_class/kotlin_message/kotlin_stack strings). Its message/cause/stackTrace
    are read as ordinary members of the original Throwable through the normal proxy; returning it to Kotlin
    yields the same Throwable instance (identity)"; it mirrors `PyException` in the owner's
    `python_for_kotlin_binding.mermaid`, which implements Kotlin `Throwable` and extends `PyObject`). Each such
    `__cause__` node is an instance of `python_multiplatform.KotlinThrowable`, a subclass of `RuntimeError`
    that owns one `HandleTable` root over the original `Throwable` and releases it when the Python exception
    dies. Nothing of the throwable is copied: `message` (a `str` or `None`), `cause` (the cause's proxy, the
    original Python exception when the cause is a `PyException` with a live `value`, or `None`),
    `stackTraceToString()` (also `stack_trace_to_string()`, rule 12.1's snake_case name) and `str()` ask the
    original object at the time they are read. Passed to a Kotlin parameter, the proxy is unwrapped like any
    other owner, so Kotlin receives the same `Throwable` instance; a `PyException` built from such a Python
    exception answers that instance as `PyException.kotlinThrowable` (`null` for every other Python
    exception). With the binding layer installed (`PythonxAdapter`), any other attribute is answered by the
    ordinary proxy of the throwable's runtime class over the same object, so members a walked table declares
    for that class are reachable too. Agent proposal, not confirmed by the owner: the class name
    `KotlinThrowable`, the property name `kotlinThrowable`, and the fallback: when the upcall entry points are
    not published in `__main__` (`UpcallBootstrap.publishToGlobals()` was never called), the node is the plain
    `RuntimeError("<KotlinSimpleClassName>: <message>")` it was before, with no handle.
  When Python raises `asyncio.CancelledError` inside a callback or C API call invoked by `UpcallTrampoline`,
  `UpcallTrampoline` throws `kotlin.coroutines.cancellation.CancellationException` with the `PyException` as
  its `cause` into Kotlin.
  `Status: implemented`, `PM/commonTest/.../UpcallEntryTest.kt`, `UpcallTrampolineTest.kt`,
  `PM/nativeTest/.../UpcallRawEntryPointTest.kt`.
- **U-3** Generated Python proxies let Python write ordinary Python against Kotlin: construct a class,
  call methods, get/set properties (a `private set` is read-only), read companion / static members.
  A Kotlin package is importable under its own name. Under `PythonProxySource` alone (without
  `PythonxAdapter`), a child module that shares its name with a function or static property already
  published on the parent module (`kotlinx.coroutines.Job` alongside `kotlinx.coroutines.Job.Key`, or
  `kotlinx.coroutines.channels.Channel.Factory` alongside `Channel.Factory.BUFFERED`) is reachable only
  through `sys.modules` (`from kotlinx.coroutines.channels.Channel.Factory import BUFFERED`,
  `importlib.import_module(...)`, `sys.modules[...]`), while the parent attribute stays the function or
  static property descriptor so dotted access (`kotlinx.coroutines.Job.Key`, and
  `import kotlinx.coroutines.Job as m; m.Key` which CPython compiles to `getattr(kotlinx.coroutines, 'Job')`)
  raises `AttributeError` (when `PythonxAdapter` is installed, U-8 makes the child module itself callable).
  `Status: implemented` on desktop,
  `PM/commonTest/.../upcall/PythonProxyInstallTest.kt`, `PM/commonTest/.../upcall/PythonProxySourceTest.kt`,
  `python-multiplatform-ksp/fixtures/app/.../GeneratedDeclarationKindsTest.kt`,
  `GeneratedStaticPropertyProxyTest.kt`, and on the iOS simulator
  `python-multiplatform-gradle-plugin/fixtures/klib-artifact/.../WalkedKlibArtifactHandleTest.kt`; `partial` elsewhere, only `python-multiplatform-ksp/fixtures/app/.../NativeSmokeTest.kt`
  (androidNative) and `python-multiplatform-ksp/fixtures/android/.../GeneratedAndroidTableTest.kt` run outside desktop.
- **U-4** Declaration kinds: objects, companions, interfaces (not constructible), enum entries as
  statics, abstract classes (no constructor), nested classes. Not exposed: annotation classes,
  generic constructors and generic top-level/extension declarations with bounded or reified type
  parameters, data-class synthetics. `Status: implemented` on desktop,
  `GeneratedDeclarationKindsTest.kt`.
  - **U-4a** **Generic class members** (#164, item 3; leader decision 2026-11-20): a public generic
    `class` or `interface` whose type parameters are all non-reified and each has either no upper
    bound (`Any?`) or a single bindable, non-recursive upper bound (`T : Bound`, such as `T : Number`
    or `T : Any`) exposes its public member properties (getters and setters) and public member
    functions across KSP, the jar walker (B-1), and the klib walker (B-2). Each class type parameter
    is substituted with its upper bound (or `kotlin.Any?` when unbounded) in member signatures.
    Read-only property access casts the receiver with star projections (`Owner<*, ...>`); write
    positions (`var` setters and member functions on generic classes) cast the receiver to
    `Owner<BoundOrAny, ...>` (covered by file-level `@Suppress("UNCHECKED_CAST")`). When a type
    parameter has an explicit upper bound `Bound`, the value slot is checked against `Bound`; when
    unbounded (`kotlin.Any?`), Python's dynamic typing and Kotlin type erasure mean passing a value
    of the wrong runtime type may surface as `ClassCastException` at the Kotlin consumption site.
    Still declined: generic constructors, `reified` type parameters, F-bounded or mutually recursive
    upper bounds (`T : Comparable<T>`), multiple upper bounds, and unbindable upper bounds.
    `Status: implemented` on desktop, `python-multiplatform-ksp/fixtures/app/.../GeneratedDeclarationKindsTest.kt`
    (`genericClassMembersAreExposedWhileGenericConstructorsAndTopLevelGenericsStayHidden`),
    `GP/artifact/MemberFunctionBindingTest.kt` and `GP/artifact/KlibScannerTest.kt` (the walkers).
  **A companion object is a value** (#322): the public companion object of a public class is the value
  `Owner.Companion` (`Owner.<CompanionName>` for a named companion), read as an attribute of the owner's
  proxy class or of its module. When the companion lists the owner as a direct supertype in its Kotlin
  metadata (`Modifier.Companion : Modifier`) the value is an `Owner` proxy instance (`isinstance` holds),
  otherwise a proxy of the companion's own type. An explicit `import pkg.Owner` of the same-named module keeps the class on the parent package (the module stays in `sys.modules`), so `import pkg.Owner as M` binds the class (#323). Each read returns a new handle to the same Kotlin object. Two proxies are `==` when they hold the same
  Kotlin object (reference identity) and hash by its identity hash; `is` is not guaranteed; Kotlin
  `equals` and `hashCode` are not used (value equality is not provided). On wasmJs, which has no
  identity hash, the hash is the object's `hashCode()`, so there a mutable object that overrides it
  should not be used as a dict key or set member. A non-public companion
  binds nothing; a generic owner is named without type arguments. A class-level constant of the
  companion is reachable through the proxy class (`Owner.Default`). `register_empty(type, factory)`
  takes the type as its Kotlin name or its proxy class, and the factory as a Kotlin function name (string)
  or a Python callable returning an owned proxy (`register_empty(Modifier, lambda: Modifier.Companion)`);
  both forms work. `Status: implemented` on desktop,
  `GP/artifact/CompanionHandleBindingTest.kt` (walker), `GP/stubs/CompanionHandleStubTest.kt` (stub),
  `PM/desktopTest/.../pythonx/CompanionHandleTest.kt` (runtime),
  `python-multiplatform-gradle-plugin/fixtures/artifact/.../WalkedArtifactCompanionHandleTest.kt`,
  `python-multiplatform-compose/fixtures/compose/.../ProxyClassArgumentRenderTest.kt`.
- **U-5** `suspend` functions are awaitable from Python (`await g.greetNow(1)`); a function that never
  suspends completes without a Future; cancelling the Python future cancels the Kotlin coroutine.
  A failure in a `suspend` function (before or after suspension) applies U-2's exception mapping (#164):
  a Kotlin `CancellationException` thrown by the coroutine when the Python `Future` is not already settled
  delivers `asyncio.CancelledError` (with any Kotlin `cause` attached as `__cause__`) to the awaiting
  coroutine, while any other Kotlin `Throwable` delivers `RuntimeError(message)` with the original Kotlin
  throwable attached as `__cause__`.
  **Named delivery loop when the calling thread has no running loop** (#164, item 10):
  When an exposed `suspend` function suspends (`PendingCall.isDone` is `false`), `AsyncUpcall` resolves the
  target `asyncio` event loop in priority order:
  1. `asyncio.get_running_loop()` on the calling thread, when a loop is currently running there (a running
     loop on the calling thread always wins so an `await` inside that loop never receives a `Future` bound
     to another loop);
  2. the task-scoped loop set by `with python_multiplatform.use_delivery_loop(loop):`, stored in a
     `contextvars.ContextVar` so a coroutine stepped across threads inside `contextvars.Context.run` keeps
     its target loop;
  3. the process-wide fallback loop set by `python_multiplatform.set_delivery_loop(loop)` (`None` clears it
     and returns the previous value; `python_multiplatform.get_delivery_loop()` returns the configured loop
     from (2) or (3), or `None`).
  A non-`None` argument to `use_delivery_loop` or `set_delivery_loop` must expose callable `create_future`,
  `call_soon_threadsafe` and `is_closed` attributes, or `TypeError` is raised when configuring it. If no
  loop is running on the calling thread and no loop is configured (or the configured loop's `is_closed()` is
  `True`), `AsyncUpcall.deliver` cancels the already-started `PendingCall` (`call.cancel()`) before raising
  `RuntimeError` (`"no running event loop"` / `"delivery event loop is closed"`), so a cooperating Kotlin
  body stops at its next `ensureActive()` checkpoint.
  When the call resolves its loop from (2) or (3) on a thread where that loop is not running, the `Future`
  and its `_pm_watch` cancellation callback are created on the target loop via
  `target_loop.call_soon_threadsafe` and waited for while releasing the GIL (`withoutGIL`), so
  `loop.create_future()` and `Future.add_done_callback` run only on the target loop's own thread. In Python
  `coro.send(None)` (as in `pythonx-concurrent` S7.9's Kotlin-mode driver), `await _pm_r` inside the
  generated `async def` proxy calls `_pm_r.__await__()`, which yields that `asyncio.Future` bound to the
  target loop out of `coro.send()`; the driver (or a task scheduled on the target loop) subscribes or awaits
  it on that loop, and Kotlin's completion resolves it via `target_loop.call_soon_threadsafe(_pm_settle, ...)`.
  The fast path (`PendingCall.isDone` is `true` before `deliver` returns) never consults `get_running_loop()`
  or the configured delivery loop and builds no `Future`.
  **Resuming from a Kotlin/Native thread** (iOS and androidNative; #164 item 11, pythonx-concurrent S9.6;
  leader decision 2026-11-21, in 1.0, not owner-confirmed): any thread may resume a parked continuation,
  provided it holds `withGIL` while it resumes (`PendingCall`'s contract, since the resumption runs the
  delivery listener inline): a bare `pthread` the runtime never attached, a Kotlin/Native `Worker`, or a
  `kotlinx.coroutines` dispatcher thread, which is a `Worker` underneath. The thread attaches on entry to
  the scope and is detached when it ends (depth back to 0); the sample's iOS section 7 does it with a
  `Worker` (`sample/src/nativeMain/.../ProxyDemo.native.kt`).
  `Status: implemented` on desktop and Kotlin/Native, `PM/desktopTest/.../upcall/AsyncUpcallDeliveryTest.kt`,
  `AsyncUpcallCancellationTest.kt`, `AsyncUpcallEarlyCancellationTest.kt`, `PM/nativeTest/.../AsyncUpcallNative*Test.kt`,
  `PM/nativeTest/.../AsyncUpcallWorkerDeliveryTest.kt` (the `Worker` rule),
  `python-multiplatform-ksp/fixtures/app/.../GeneratedSuspendTest.kt`; `planned` on wasm (no threads).
- **U-5a** (`suspend` function-typed parameters, #164 item 7):
  An exposed Kotlin function, method or constructor may declare a top-level parameter of a `suspend`
  function type (`suspend () -> R`, `suspend (A1, ..., AN) -> R`, nullable forms and `typealias`es thereof,
  for arities `0..5`, matching `PythonCallables.newFunction`). Return types, properties, and `suspend`
  function types nested inside generic type arguments (`List<suspend () -> Unit>`) remain unexposed with a
  KSP warning.
  - **Table metadata:** KSP and the artifact walker record the parameter's declared type name as
    `kotlin.coroutines.SuspendFunctionN(Arg1,...)->Ret` (with `TypeTag.OBJECT`), and the generated Kotlin
    thunk casts `args[i]` to the declared `suspend` function type.
  - **Python surface and lifetime:** Inside an active `PythonCallableScope` (the same scope requirement as
    ordinary function slots), passing a Python callable (`async def` or a callable returning an awaitable or
    plain value) into a `SuspendFunctionN` slot wraps it through `PythonCallables.newSuspendFunction` into a
    Kotlin `suspend` lambda of matching arity, owned and interned by that scope. An invocation that has
    already started acquires its own extra `PyObject` reference to the callable (and releases it when the
    invocation finishes), so closing the `PythonCallableScope` while an `await` is still in flight is safe.
  - **Invocation, return unmarshalling, and GIL discipline:** When Kotlin invokes the wrapped `suspend`
    lambda:
    1. Under `withGIL`, arguments are marshalled to Python and the Python callable is called.
    2. If the return value is not awaitable (`!hasattr(r, '__await__')`), it is unmarshalled according to
       `Ret` (`kotlin.Unit`, `kotlin.Boolean`, `kotlin.Int`, `kotlin.Long`, `kotlin.Float`, `kotlin.Double`,
       `kotlin.String`, or `PyObject`/handle for `OBJECT`) and returned immediately without suspending (fast
       path).
    3. If the return value is awaitable, it is submitted to the target `asyncio` loop resolved by U-5's
       delivery-loop order (`get_running_loop` → `use_delivery_loop` → `set_delivery_loop`, failing with
       `IllegalStateException` if no open loop is available), a done callback is attached, and the `withGIL`
       scope exits **before** the Kotlin coroutine suspends (`kotlin.coroutines.suspendCoroutine`) so the
       GIL is never held across suspension.
    4. When the Python task/future finishes, the callback unmarshals the result (or converts a Python
       exception via `PyException.toKotlinException()`, mapping `asyncio.CancelledError` to
       `CancellationException`) and resumes the Kotlin `Continuation`.
  - **Out of scope here:** `python-multiplatform` keeps no `kotlinx.coroutines` dependency (uses stdlib
    `suspendCoroutine` only). Propagating Kotlin `Job` cancellation back to `Task.cancel()` goes through
    the `PyAwait.submit` primitive of U-5d (#164 item 2), over which a `kotlinx.coroutines`-aware wrapper
    is written outside this library.
  - **In-flight cancellation (leader's task 2026-11-20, agent proposal, not owner-confirmed):** when
    the `PendingCall` a `SuspendFunctionN` invocation runs under is cancelled (U-5b) while the Python
    awaitable is still running, the adapter cancels the awaitable's asyncio task
    (`_cancel_suspend_awaitable`, scheduled with `call_soon_threadsafe` from the call's `onCancelled`
    listener), and the task's done callback resumes the Kotlin continuation with `CancellationException`
    and releases the in-flight `PyObject` reference. Before this, the Kotlin coroutine stayed parked for
    as long as the Python `await` lasted, since no `Job` reaches a `suspendCoroutine` suspension. The
    listener only hands the cancel to the loop (`call_soon_threadsafe`); the task is cancelled on the
    loop thread, after the callback that created it (one FIFO), so a cancel from any thread, including
    one that lands before the task exists, is applied and never lost. The listener is unregistered
    when the invocation completes (`PendingCall.onCancelled`'s disposer), so a collect holds one per
    emission *in flight*, not one per emission it ever saw.
  `Status: implemented` on desktop, `PM/desktopTest/.../pythonx/SuspendFunctionParameterTest.kt`.
- **U-5b** (`CoroutineContext` for exposed `suspend` calls, #164 item 1):
  An exposed `suspend` function may run with a caller-supplied `kotlin.coroutines.CoroutineContext` (such as
  a `ContinuationInterceptor` / `CoroutineDispatcher`, a `Job`, or any custom `CoroutineContext.Element`)
  without adding a `kotlinx.coroutines` dependency to `python-multiplatform`.
  - **Kotlin API (`PendingCall`):**
    - `PendingCall.start(context: CoroutineContext, block: suspend () -> Any?): PendingCall` runs `block`
      with `context + call` as its `CoroutineContext` (so `coroutineContext[PendingCall]` is always `call`,
      and every element in `context` is visible to `block` and its callees). Direct Kotlin callers outside an
      active Python upcall use this overload with an explicit `context` (never consulting Python's
      `ContextVar`).
    - `PendingCall.start(block: suspend () -> Any?): PendingCall` (the zero-context overload emitted by KSP,
      which runs inside an `UpcallTrampoline.attached` frame holding the GIL) merges the ambient
      Python `CoroutineContext` configured via `use_coroutine_context` / `set_coroutine_context` when
      `UpcallTrampoline.attached` is active on the current thread (and not inside `withoutGIL`), and falls back
      to `EmptyCoroutineContext` when called from pure Kotlin with no interpreter, outside an upcall, or inside
      `withoutGIL`.
    - `PendingCall.onCancelled(action: () -> Unit): () -> Unit` registers a cancellation listener invoked
      once when `PendingCall.cancel()` transitions the call to cancelled (or inline if already cancelled),
      and returns a disposer that unregisters that one registration (a no-op after `cancel()`, after
      completion, when called twice, or for a registration that ran inline). Calling `onCancelled` after
      `isDone` is already `true` (and not cancelled) is a no-op. All four state transitions (`complete`,
      `onCompleted`, `cancel`, `onCancelled`) and the disposer are synchronised under `PlatformMutex`,
      with listeners invoked outside the lock. A body that registers one listener per step disposes
      each when its step is over (U-5a's in-flight invocations do), since the call keeps every live
      registration until it completes or is cancelled.
      **Threading, GIL and exception contract for `onCancelled`:** the listener runs synchronously on
      whichever thread calls `PendingCall.cancel()` (for Python `Future.cancel()`, that is the asyncio loop
      thread inside `_pm_cancel` with the GIL held), so the listener **must be non-blocking** (for example
      calling `job.cancel()` or setting a flag) and must never wait on another thread that needs the GIL. Any
      exception thrown by a cancellation listener is caught and recorded in `PendingCall.cancellationFailure`
      (same pattern as `PendingCall.deliveryFailure`, recorded on the call rather than propagated into C or
      aborting remaining listeners).
  - **Python API (`python_multiplatform` root module, mirroring `use_delivery_loop` / `set_delivery_loop`):**
    - `python_multiplatform.use_coroutine_context(ctx)`: context manager (`contextvars.ContextVar`) binding a
      Kotlin `CoroutineContext` proxy (or `None` for `EmptyCoroutineContext`) for the current task/context.
    - `python_multiplatform.set_coroutine_context(ctx)` / `get_coroutine_context()`: process-wide fallback
      and reader (`use_coroutine_context` takes precedence over `set_coroutine_context`).
    - Passing a non-`None` object that does not carry a live Kotlin `CoroutineContext` handle (`_pm_handle`
      or integer handle) raises `TypeError` at set time; a stale or released handle surfaces as an exception
      at the upcall site.
  - **Fast path and GIL discipline:**
    - When `context` is `EmptyCoroutineContext` (default) and no Python `CoroutineContext` is set, no
      `ContinuationInterceptor` is present and a body that never suspends completes inline on the fast path.
    - When `context` carries a `ContinuationInterceptor` that dispatches to another thread, `startCoroutine`
      dispatches even the first slice onto the interceptor's thread **without the GIL from its first
      instruction** (so the fast path is skipped, any body touching raw `PyObject`s must take `withGIL` itself,
      and `PendingCall.complete` runs on that thread too). `AsyncUpcall.resolve` acquires `withGIL` to deliver
      the result back to the target `asyncio` loop.
  `Status: implemented` on desktop, `PM/commonTest/.../upcall/PendingCallTest.kt`,
  `PM/desktopTest/.../upcall/CoroutineContextUpcallTest.kt`.
- **U-5c** (`suspend` SAM `fun interface` parameters, #164 item 3, leader decision 2026-11-20):
  A parameter whose declared type is a Kotlin `fun interface` (including generic `fun interface`s such as
  `kotlinx.coroutines.flow.FlowCollector<in T>`) whose single abstract method is `suspend` (arity `0..5`)
  binds as a SAM slot accepting both a Kotlin handle of that interface and a Python callable (`async def`
  or callable returning an awaitable or plain value).
  - **Table metadata:** KSP and the artifact walker record the slot's type name as
    `<Interface>|kotlin.coroutines.SuspendFunctionN(Arg1,...)->Ret` (using the same `|` separator as #216
    regular SAM slots). The interface's type parameters are substituted from the use site at any depth
    of the method's signature (`take(batch: List<T>)` as `BatchSink<E>` reads as
    `List<kotlin.Any?>` with `E` unbounded), in both generators. The abstract method must be declared
    on the `fun interface` itself: one inherited from a super-interface (`fun interface Child : Parent`
    with `Parent`'s `suspend fun`) is seen by neither generator (KSP reads the declaring class's own
    declarations, the walker the declaring `KmClass`'s functions), and such a parameter stays a plain
    handle slot.
  - **Generated adapter:** The generated read expression checks `if (v is kotlin.Function(N+1)<*, ...>)`
    and wraps `v` in a SAM lambda (`Interface<Args> { p0, ... -> (v as (suspend (...) -> Ret)).invoke(p0, ...) }`),
    otherwise casts `v as Interface<Args>`.
  - **Lifetime:** `PythonxAdapter` routes the `|`-separated `SuspendFunctionN` target through
    `_make_suspend_function` (`PythonCallables.newSuspendFunction`), so the exact same lifetime rules as
    U-5a apply (an active `PythonCallableScope` is required; in-flight invocations hold their own extra
    `PyObject` reference).
  - **Cancellation (U-5b applied to a collect; leader's task 2026-11-20, agent proposal, not
    owner-confirmed):** an exposed `suspend fun` that collects a `kotlinx` flow forwards
    `PendingCall`'s cancellation to its `Job` (`currentPendingCall()?.onCancelled { job.cancel() }`);
    cancelling the `asyncio.Future` from Python then ends the collect with `CancellationException`
    whether the Kotlin coroutine is parked inside `collect` or inside the adapter while the Python
    collector is itself awaiting (U-5a's in-flight cancellation). The library takes no `kotlinx`
    dependency for this: `kotlinx-coroutines-core` is a `desktopTest`-only dependency of
    `python-multiplatform`, for the end-to-end test alone.
  `Status: implemented` on desktop; written and compile-checked, run in CI (the first version of the
  end-to-end test called a `pythonx.callable_scope()` that exists in no repository and never ran).
  `GP/artifact/SamParameterBindingTest.kt`, `KSP/fixtures/app/.../GeneratedSuspendTest.kt`
  (`aSuspendSamFunInterfaceParameterBindsAsASlotTakingALambdaOrAHandle`,
  `aSuspendSamWhoseTypeParameterIsNestedInItsMethodSignatureIsSubstitutedAtAnyDepth`),
  `PM/desktopTest/.../pythonx/FlowCollectUpcallTest.kt`
  (`pythonAsyncCollectorCollectsAColdFlowAndStateFlowReadsAndWrites`,
  `passingAPythonCollectorOutsideAScopeRefusesByName`,
  `cancellingTheFutureWhileCollectWaitsForTheNextEmissionCancelsTheJobAndEndsTheCollect`,
  `cancellingTheFutureWhileThePythonCollectorIsAwaitingCancelsTheCollectorTaskAndEndsTheCollect`,
  `aCompletedSuspendedEmissionLeavesNoCancelListenerOnTheCollect`,
  `cancellingTheFutureWhileADispatchedCollectorIsAwaitingEndsTheCollectOnTheDispatcherThread`).
- **U-5d** (a Python awaitable awaited from Kotlin, #164 item 2; leader's task 2026-11-20, agent
  proposal, not owner-confirmed):
  `suspend fun PyObject.await(): PyObject` (package `python.multiplatform.ffi.pythonx`) suspends the
  calling Kotlin coroutine until the receiver, any object with `__await__` (a coroutine, an
  `asyncio.Future` or `Task`, any awaitable), has run to completion on an `asyncio` loop, and returns
  its result as a new owned `PyObject`. It is built on `PyAwait.submit(awaitable, onComplete)`, a public
  callback primitive that submits once and reports once, with `PyAwait.cancel()`, so that a wrapper
  which does depend on `kotlinx.coroutines` (pythonx-concurrent) can forward `Job` cancellation to the
  task through `suspendCancellableCoroutine` + `invokeOnCancellation { pyAwait.cancel() }`.
  `python-multiplatform` itself keeps no `kotlinx` dependency (`kotlin.coroutines.suspendCoroutine`).
  - **Requires the binding module.** The completion crosses Python → Kotlin through the upcall table
    (`PythonCallables.completeSuspendCall`, the entry U-5a already uses), so `PythonxAdapter.install()`
    must have run. Without it `await()` throws `IllegalStateException` naming the module before
    submitting anything, and a receiver without `__await__` throws `IllegalArgumentException` likewise;
    in both cases nothing was scheduled, no handle was registered and the receiver is untouched.
  - **Which loop.** The same order as U-5 (#164 item 10): the loop running on the calling thread
    (`asyncio.get_running_loop()`), else the task-scoped `python_multiplatform.use_delivery_loop(loop)`
    (a `contextvars.ContextVar`, so it reaches a Kotlin thread only inside an upcall made from within
    that scope), else the process-wide `set_delivery_loop(loop)`. No loop, or a closed one, is
    `IllegalStateException` thrown out of `await()` before it suspends (`"no running event loop and no
    configured delivery loop"` / `"delivery event loop is closed"`); a caller started by `PendingCall`
    sees that call fail with it.
  - **Submission, from any thread.** Under `withGIL` (attachment, not exclusion on 3.15t) the
    receiver and a `HandleTable` handle on the pending await are handed to
    `python_multiplatform.binding._submit_suspend_awaitable`, which queues one `_schedule` callback on
    the target loop (`call_soon` when that loop runs on the calling thread, `call_soon_threadsafe`
    otherwise) and returns. The task is created on the loop thread only (`asyncio.ensure_future(awaitable,
    loop=loop)` inside `_schedule`), never off it. The `withGIL` scope exits before `suspendCoroutine`
    parks: the GIL is never held across the suspension. Python's closure holds the receiver from the
    submit on and the task holds it after `_schedule`, so the Kotlin wrapper takes no extra reference
    and the caller keeps ownership of its own.
  - **Resumption, on the loop thread.** The task's done callback resumes the Kotlin continuation on
    the loop thread, inside an upcall frame (`UpcallTrampoline.attached`, so the GIL is held and the
    thread is attached), exactly once: it releases the handle, then resumes with the result (a new
    reference taken on that thread; the caller owns the returned `PyObject`), with the `PyException`
    the task raised (type, value, traceback, `__cause__` and `__context__` captured as for any Python
    exception crossing into Kotlin), or, for a cancelled task, with `CancellationException` whose
    `cause` is the `PyException` of the `asyncio.CancelledError` (`PyException.toKotlinException()`,
    U-5a's mapping). The code after `await()` therefore runs on the loop thread and blocks the loop
    for as long as it runs; a `ContinuationInterceptor` in the coroutine's context moves it off (the
    resumption is dispatched through the interceptor, as `suspendCoroutine` intercepts its
    continuation).
  - **Cancellation, to `Task.cancel()`, exactly once.** `PyAwait.cancel()` hands the cancel to the loop
    at most once (`call_soon_threadsafe(_cancel_suspend_on_loop)`); the first call returns `true` when the
    await is still in flight, every later call, and any call after completion, returns `false` and does
    nothing. `_schedule` and the cancel share the loop's FIFO, so a cancel that lands before the task
    exists cancels the task the loop is about to create (its body never runs); a cancel after the task
    finished finds nothing. The task's done callback then resumes the continuation with
    `CancellationException` (above), or with the value if the coroutine caught `CancelledError` and
    returned one, which is `asyncio`'s own contract. When the target loop is already closed at
    `cancel()`, nothing on it will ever run again, so the await completes itself with
    `CancellationException("the delivery loop is closed")` on the cancelling thread, under the same
    exactly-once guard. `await()` registers `coroutineContext[PendingCall]?.onCancelled { pyAwait.cancel() }`
    after a successful submit and disposes it on completion: cancelling the Python `Future` of an
    exposed `suspend fun` that is awaiting (U-5b), or `PendingCall.cancel()` from Kotlin on a call
    started with `PendingCall.start`, cancels the task. A coroutine with no `PendingCall` and no
    kotlinx wrapper has no cancellation source and waits for the task.
  - **Awaiting inside an upcall on the loop thread never deadlocks, by construction.** An exposed
    `suspend fun` called from a coroutine on loop `L` that calls `pyObject.await()` resolves `L` as the
    running loop, queues `_schedule` with `call_soon`, exits `withGIL` and suspends; `PendingCall.start`
    returns with `isDone == false`, `AsyncUpcall.deliver` hands the Python caller an `asyncio.Future`
    and the upcall frame returns. The loop then runs the task, its done callback resumes the Kotlin
    body on `L`'s thread, and the body's completion settles the outer `Future` through
    `call_soon_threadsafe(_pm_settle)`. No thread ever waits for another: the Python caller observes a
    `Future`, not a value, exactly as for any suspending upcall (the fast path cannot apply, since
    `await()` always suspends).
  - **What is not covered.** A loop that stops (not closes) with the task pending strands the
    continuation, as it strands every Python coroutine awaiting on that loop; nothing resumes it until
    the loop runs again. An awaitable bound to a different loop than the resolved one fails inside
    `_schedule` (`ValueError`, delivered as the `PyException`). `wasmJs` has no threads and no default
    loop: `planned` there.
  `Status: implemented` on desktop, `PM/desktopTest/.../pythonx/PyAwaitTest.kt`
  (`aPythonCoroutineIsAwaitedFromAKotlinCoroutineStartedOnANonPythonThread`,
  `cancellingThePendingCallFromKotlinCancelsTheAsyncioTaskExactlyOnce`,
  `aCancelThatLandsBeforeTheTaskExistsCancelsTheTaskTheLoopIsAboutToCreate`,
  `aPythonExceptionResumesTheKotlinCoroutineWithThePyException`,
  `awaitingFromInsideAnUpcallOnTheLoopThreadHandsPythonAFutureAndDoesNotDeadlock`,
  `theContinuationIsDispatchedThroughTheCallersInterceptorNotRunOnTheLoopThread`,
  `aKotlinxJobCancellationReachesTaskCancelThroughTheSubmitPrimitive`,
  `aReceiverWithoutAwaitOrNoLoopFailsBeforeAnythingIsScheduled`).
- **U-5e** (stepping a Python coroutine from Kotlin, #164 item 13, pythonx-concurrent S7.9/S7.10/S7.13;
  fable-pmp's task 2026-11-21, agent proposal, not owner-confirmed):
  `fun PyObject.step(value: PyObject? = null, context: PyObject? = null): PyStep` and
  `fun PyObject.throwInto(exception: PyObject, context: PyObject? = null): PyStep` /
  `throwInto(exception: Throwable, context)` (package `python.multiplatform.ffi.pythonx`) run **one step** of
  the receiver, a coroutine, a generator or any object with the method used: `receiver.send(value)` (`None`
  when `value` is null) or `receiver.throw(exception)`, inside `context.run(...)` when a
  `contextvars.Context` is given, else in the calling thread's current context (a `ContextVar.set` inside
  the coroutine then stays in that thread's context). They need nothing but the interpreter: no binding
  module, no upcall table, no event loop; no loop is set running during a step (pythonx-concurrent §11
  item 6 is that library's decision).
  - **One attachment, no suspension.** The whole step is one `withGIL` scope on the calling thread,
    whichever thread that is (a thread CPython never saw attaches for the call and is detached on return,
    the nesting depth back to what it was). The library code inside the scope contains no suspension point
    and runs no caller-supplied Kotlin code, so the GIL (attachment on 3.15t) is never held across a Kotlin
    suspension and on a JVM virtual thread the step is one pinned call (#161). A Python upcall into Kotlin
    from inside the coroutine runs under the step's frame as any upcall does.
  - **The outcome is a sealed `PyStep`.** `Yielded(value)`: the object the coroutine suspended on (for an
    `await` of an `asyncio` future, the future itself; for U-5's proxies, the `Future` the binder handed
    out), a new owned reference the caller closes. `Returned(value)`: the coroutine returned; the
    `StopIteration` value, owned by the caller (`None` for a bare return; an exhausted generator reports
    `Returned(None)` again, as its `StopIteration` does). `Raised(exception)`: the step raised, with the
    `PyException` (type, value, traceback, `__context__`, `__cause__`) and the error indicator cleared;
    this includes `RuntimeError("cannot reuse already awaited coroutine")` for a finished coroutine,
    `ValueError("coroutine already executing")` for a step that overlaps another, and
    `RuntimeError("cannot enter context: ... is already entered")` when the given context is in use
    (the coroutine untouched in that case). A `Raised` whose `exception.isCancelledError()` is the
    cancellation signal; `exception.toKotlinException()` applies U-2's mapping.
  - **Throwing in.** `throwInto(PyObject)` throws that exception instance (or class) into the coroutine at
    its suspension point. `throwInto(Throwable)` builds the Python exception with U-2's mapping: a Kotlin
    `CancellationException` arrives as `asyncio.CancelledError` with any Kotlin cause as `__cause__`, a
    `PyException` as its original Python instance, any other throwable as `RuntimeError(message)` with
    the Kotlin cause chain on `__cause__`.
  - **Refusals before anything runs** (`IllegalArgumentException`, the receiver untouched): a receiver
    without the method used (`send` / `throw`), a `context` that is not a `contextvars.Context`.
  - **Threads.** Two steps of one coroutine never overlap: the driver sequences them (S7.11); each may
    run on a different thread, and `threading.get_ident()` inside the coroutine changes with the thread
    while `contextvars` stay with the `Context` the driver passes. Reference counting: the receiver and
    the arguments are the caller's and are not retained beyond the call; the bound method, the argument
    tuple and a `StopIteration` instance are released inside the scope; only the result is handed out.
  `Status: implemented` on desktop and Kotlin/Native (commonTest, so every target compiles and runs the
  thread-free part), `PM/commonTest/.../pythonx/PyCoroutineStepTest.kt`
  (`aCoroutineIsSteppedWithSendValuesUntilItsReturnValueArrivesAndNothingLeaks`,
  `eachStepRunsInsideTheGivenContextAndWritesStayInIt`,
  `aKotlinThrowableThrownIntoTheCoroutineArrivesMappedAndTheOutcomeIsReported`,
  `aFinishedCoroutineAnExhaustedGeneratorAndANonCoroutineAreReportedWithoutLeavingAnErrorIndicator`),
  `PM/desktopTest/.../pythonx/PyCoroutineStepThreadTest.kt`
  (`eachStepMayRunOnADifferentThreadCPythonNeverSawAndLeavesItDetached`,
  `aStepOnAVirtualThreadCompletesAndLeavesTheCarrierDetached`),
  `PM/nativeTest/.../pythonx/PyCoroutineStepNativeTest.kt`
  (`aStepFromAThreadTheRuntimeNeverAttachedCompletesTheCoroutine`); `planned` on wasm for the thread
  claims only (no threads there; the commonTest part runs).
- **U-6** Upcalls work in a GraalVM native image (desktop). `Status: implemented` with manual
  verification, procedure and record in `docs/platforms/graal-native-image-verification.md`
  (`:sample:nativeCompile`, Liberica NIK), guarded automatically by `ReachabilityMetadataTest.kt` (C-2).
  The notebook scenarios also run in a native image in CI (N-5).
- **U-7** A Kotlin extension function is a method on its receiver's proxy, so chains compose
  (`Modifier.padding(16).size(24)`). `Status: partial`, asserted against a hand-written,
  Compose-shaped table (`PM/commonTest/.../pythonx/PythonxAdapterTest.kt`
  `anExtensionIsAMethodOnItsReceiverAndTheChainComposes`) and against the real Compose jars through
  the artifact walker (`python-multiplatform-gradle-plugin/fixtures/artifact/.../WalkedArtifactComposeModifierTest.kt`); not
  asserted for KSP-generated proxies.
  A proxy **class** written where an object value goes (`describeModifier(Modifier)`,
  `Card(modifier=Modifier)`) is that type's registered empty value: for a type whose class is the
  parameter's type or a subtype of it, passing the class == passing `Cls.empty()`; it equals omitting the
  argument only where Kotlin's own default is that empty value. Without a registered factory the
  `TypeError` of `empty()` (naming `register_empty`) propagates; a class of an unrelated type is refused;
  an overload vote counts only the type match. `PM/commonTest/.../pythonx/PythonxAdapterTest.kt`
  `aProxyClassPassedAsAnObjectArgumentIsItsEmptyValue`.
- **U-8** A function on a Kotlin-named module carries Kotlin's surface: the Kotlin declaration name,
  keyword arguments by **Kotlin parameter names**, Kotlin defaults for omitted parameters, overload sets
  under the base name, and its signature as public metadata (`inspect.signature`,
  `python_multiplatform.describe`; contract in `KotlinSurface.kt`'s KDoc) - and, beside each Kotlin
  name, its Pythonic alias (U-12).
  An `int` reaches an integral parameter only inside that Kotlin type's range, and when an overload
  set still ties, the candidate whose integral parameters are each argument's Kotlin literal type
  (`Int` if it fits in 32 bits, else `Long`) is called, as `kotlinc` resolves `Color(0xFFFFFFFF)` to
  `Color(Long)` and `Color(0x11223344)` to `Color(Int)` (#146). `Status: implemented`,
  `PM/commonTest/.../pythonx/PythonxAdapterTest.kt` `anIntArgumentPicksTheOverloadItsKotlinLiteralWould`.
  `describe(module, name)` describes any bound name, a named constant (`STATIC_GETTER`) included,
  without evaluating it (#36). A module's `dir()` lists its direct child packages/objects and reading
  one as an attribute imports it (#35) - Kotlin names only (the U-12 aliases are served, not listed). It lists nothing else: a type is listed where reading it serves its proxy class (an extension receiver), and a type with only members or properties, reached through a value's proxy, is not, so every listed name can be read (#191; agent proposal, not confirmed: pmp-binder 2026-11-23, after NotebookPracticeTest cell 36 on macosArm64, `PythonxMethodTest.aModuleListsOnlyTheNamesItServes`).
  No namespace is renamed; the binder creates no `pythonx` module and a real `pythonx` package
  on disk is what `import pythonx` loads. The answer is the same whichever installer
  (`PythonProxySource`, `PythonxAdapter`) ran first for a table. **A name that is both a function and a
  module is callable** (#78): Kotlin has `TextRange(2)` (a top-level factory) and `TextRange.Zero` (a
  companion constant), so the module `androidx.compose.ui.text.TextRange` is itself callable, calling it
  runs the function or overload set of that name in its parent package, while its attributes stay the
  companion's constants and functions. One rule with the class case (#73): a Kotlin name that is a
  constructor or factory is what calling it does, whatever else lives under that name. `Status:
  implemented` on desktop,
  `PM/desktopTest/.../pythonx/KotlinNamedSurfaceTest.kt`, `BinderNamespaceTest.kt`, `python-multiplatform-compose/fixtures/compose/.../KotlinSignatureMetadataTest.kt`.
- **U-9** A Pythonic package can serve extra member names on a Kotlin proxy through one hook,
  `python_multiplatform.binding.add_member_resolver(fn)`, `fn(kotlin_type_name, requested_name,
  kotlin_member_names) -> kotlin_name | (kotlin_name, keyword_map) | None`, asked when no Kotlin member
  of that name exists, and, for a Kotlin-named member, only when a call passes keywords and only for
  its `{python_kw: kotlinParam}` keyword map (#34).
  Resolvers are asked before the binder's own U-12 alias, so a resolver still decides a name it
  answers; with none answering, the U-12 alias is served, and a name that is no alias is an
  `AttributeError`. Aliases are cached in the registry, not written on the proxy class (`dir()` stays
  Kotlin-only). Contract in `KotlinSurface.kt`'s
  KDoc. `Status: implemented` on desktop, `PM/desktopTest/.../pythonx/MemberResolverTest.kt`,
  `python-multiplatform-compose/fixtures/compose/.../MemberResolverComposeTest.kt`.
  A resolver (or anything else) reads a member's declaration rows from the receiver type alone with
  `python_multiplatform.describe_member(kotlin_type_name, kotlin_member_name)`: `describe()`'s
  tuple-of-dicts for every extension overload or the property getter/setter that type's proxy serves
  under that name, supertypes included, invoking nothing; `AttributeError` for a name it does not
  serve (#54). `Status: implemented`, `PM/commonTest/.../pythonx/PythonxPropertyTest.kt`.
- **U-10** A Kotlin property is an attribute of its receiver's proxy (#38): a member `val`/`var` of a
  public class or interface reads (and, for a public setter, writes) as a Python `property`, an
  extension property's getter reads the same way on its receiver (`Icons.Default.Add`), and both are
  found on the type and then on every type the table says it is a. A property is never a module
  attribute and makes no package. `None` written for a slot with no default is Kotlin's `null` for a
  reference type; a Kotlin proxy written into a `kotlin.Any?` slot is the Kotlin object, and any other
  Python object is held by Kotlin as itself. A Python **scalar** written into a `kotlin.Any`/`kotlin.Any?`
  slot, a function argument or a property write, is boxed into the Kotlin type it means (#69): `bool`
  → `kotlin.Boolean` (checked before `int`); `int` → `kotlin.Int` when it fits in 32 bits, else
  `kotlin.Long`, and outside 64 bits refused with a reason; `float` → `kotlin.Double`; `str` →
  `kotlin.String`. `None` is `null` for `Any?`; for a non-null `Any` it is Kotlin's own refusal (the
  table does not carry nullability). Reading a `kotlin.Any`/`kotlin.Any?` value back, a property, a
  function result, or a callback argument, gives the Python scalar for a Kotlin `Int`/`Long`/`Short`/`Byte`
  (`int`), `Double`/`Float` (`float`), `Boolean` (`bool`), `String`/`Char` (`str`), and a proxy for any
  other Kotlin object. `Status: implemented`,
  `PM/commonTest/.../pythonx/PythonxPropertyTest.kt`, `python-multiplatform-compose/fixtures/compose/.../PythonAppViewRenderTest.kt`,
  `AnySlotScalarRenderTest.kt`, `MaterialIconsRenderTest.kt`.
- **U-11** A KSP-bound function, method or property whose declared return type is a Kotlin class that
  has a generated proxy returns an instance of **that class's proxy** (#94), not a generic owner: its
  methods and properties work and `isinstance(result, TheClass)` holds. The class is found by the declared
  return type's Kotlin name; a return type with no generated proxy stays a generic owner object. The
  result's ownership is the same as for any owned result. `Status: implemented`,
  `python-multiplatform-ksp/fixtures/app/.../KspClassResultProxyTest.kt` (red until #94 lands).
- **U-12** Pythonic names (#131). On a Kotlin-named module every declaration, proxy member and keyword
  parameter is reachable by its Kotlin name **and** by its Pythonic name; the Kotlin name keeps
  working. The namespace is never converted: `androidx.compose.material3` is a module under exactly
  that name, and no package segment gets an alias (AGENTS §12.1, §12.2).
  - **Rule** (pythonx-compose 0.1.0a1's `_reexport.py`, character for character; `python_multiplatform.
    python_name`/`snake_case`): a name starting upper-case is unchanged - types, objects, composables,
    PascalCase constants (`Checkbox`, `Modifier`, `Alignment.End`). Any other name is snake_case, a run
    of capitals counting as one word (`rememberTextFieldState` → `remember_text_field_state`,
    `toURLString` → `to_url_string`, `zIndex` → `z_index`). An explicit overload key converts its base
    and keeps its `__Types` suffix (`paddingFromBaseline__TextUnit` → `padding_from_baseline__TextUnit`).
    A keyword is `snake_case` of its Kotlin parameter name (`onCheckedChange=` → `on_checked_change=`).
  - **Scope.** Module functions, overload base names, explicit overload keys, lower-case-first module
    constants, functions and constants of a Kotlin `object` (a module here: `Arrangement.spacedBy` →
    `Arrangement.spaced_by`), extension methods and properties on a proxy (read and write:
    `state.selected_index = 2` writes `selectedIndex`), and the keyword parameters of every function,
    method and constructor-shaped function (`TextFieldState(initial_text=...)`). Served by the binding
    layer (`PythonxAdapter`) for names and keywords, and by the proxy layer (`PythonProxySource`) alone
    for module names and keywords of what it renders. Not converted: classes rendered by KSP
    (`PythonProxySource.renderClass`), whose constructors and methods are positional and whose members
    keep their Kotlin names.
  - **Collisions.** An alias is served only when it is unambiguous in its namespace - one module (its
    bound names and child packages), one proxy type (its members and every supertype's), one
    declaration's parameters. An alias that is already a Kotlin name there belongs to that Kotlin name
    (`foo_bar` is the Kotlin `foo_bar`, never `fooBar`); an alias two Kotlin names map to (`toURL`,
    `toUrl` → `to_url`) is not served at all, and both stay reachable by their Kotlin names. Decided
    from the table, independent of order. Writing both spellings of one parameter is "two values".
  - **Listing.** `dir()` of a module and of a proxy lists Kotlin names only, so each declaration is
    listed once; an alias is resolved on a miss and never written onto a proxy class. A layer that
    converts `dir()` by the same rule (pythonx-compose 0.1.0a1's `_name_table`) therefore sees no
    collision.
  - **Metadata.** `inspect.signature` shows each parameter under its Pythonic keyword (the Kotlin name
    where no alias is served) - it is the call surface Python tools read; `describe()` keeps the Kotlin
    declaration's names in `name` and adds the Pythonic keyword as `python_name`;
    `describe(module, alias)` and `describe_member(type, alias)` describe the Kotlin declaration the
    alias is served for.
  - **Stubs** (B-7) carry the same names.
  `Status: implemented` on desktop (tests written first, not yet run at the time of writing) -
  `PM/commonTest/.../pythonx/PythonicNameTest.kt`,
  `PythonxAdapterTest.kt` (`theNameRuleConvertsKotlinToPythonAndEitherSpellingReachesOneDeclaration`,
  `everyBoundNameSurvivesTheRoundTripThroughItsPythonicName`), `PM/desktopTest/.../pythonx/KotlinNamedSurfaceTest.kt`,
  `PythonxComposeCompatibilityTest.kt`, `MemberResolverTest.kt`, and the Compose render tests written
  with Pythonic names (`python-multiplatform-compose/fixtures/compose/.../M3ProofRenderTest.kt`, `CallbackDrivenRenderTest.kt`,
  `TextFieldStateRenderTest.kt`).

## 6. Binding prebuilt libraries (Gradle plugin)

- **B-1** The artifact walker binds declarations from prebuilt **jars** (Kotlin metadata read with ASM,
  overloads suffixed, multi-file facades reachable) by generating Kotlin source that `kotlinc`
  compiles, never by JVM name lookup. KSP and the walker share one Python namespace.
  `Status: implemented` on desktop, `GP/artifact/ArtifactScannerTest.kt`,
  `python-multiplatform-gradle-plugin/fixtures/artifact/.../WalkedArtifactTableTest.kt`, `WalkedArtifactPythonImportTest.kt`.
  Beside functions and object constants it binds (#38): generic functions whose type parameters are
  unbounded and not reified, each read as `kotlin.Any?` and written out at the call
  (`mutableStateOf<kotlin.Any?>(...)`), a bounded or reified one still declined; member properties of
  public classes and interfaces that cross as object handles, as `GETTER` entries `Owner.prop` and,
  for a public setter with every class type parameter unbounded, `SETTER` entries `Owner.prop=`; and
  top-level extension property getters (`pkg.prop`, receiver in `receiverTypeName`). Properties take no
  part in overload naming or in a constructor's name check; a property key another binding already
  holds is declined, and so is a property or an extension function whose receiver has a supertype missing from the consumer's compile classpath (kotlinc cannot build its member scope; the reason names the missing supertype, #66). `Status: implemented`, `GP/artifact/PropertyBindingTest.kt` (properties and, #66, extension functions).
  The public instance functions of a Kotlin-public `object` bind under the object's name like a
  static (`Arrangement.spacedBy`, #53), except `Any`'s members and ones that also exist as a
  `@JvmStatic` static; an `internal` or file-private object is skipped. A `@Composable` one
  (`ButtonDefaults.buttonColors`, `CardDefaults.cardColors`, #307) binds like a top-level composable,
  synthetic `$composer`/`$changed`/`$default` slots included, through a generated thunk that loads the
  object's `INSTANCE` and calls the member with `INVOKEVIRTUAL` (the name and descriptor are copied from
  the walked method, never looked up); its return value crosses as any other. `Status: implemented`, `GP/artifact/ObjectMemberBindingTest.kt`.
  The public **member functions** (including `suspend` members, #164 item 3) of a Kotlin-public
  `class`, `interface` or `enum class`
  that crosses as an object handle bind as `METHOD` entries `Owner.name` (#215), the shape KSP's
  members already have: `args[0]` is the receiver, uncounted in `arity`, and the generated call is
  `(args[0] as Owner).name(...)` (wrapped in `PendingCall.start { ... }` with `isSuspend = true` for
  `suspend` members, matching U-5, across both the jar walker and the klib walker). The binding layer serves them as methods of the receiver's proxy
  (supertypes included), ahead of an extension of the same name, because Kotlin resolves a member
  first, and never as a module attribute; they take no part in a constructor's name check. Overloads
  within one class are told apart as functions are (`Owner.add__Int`). Declined, each with its reason:
  a `@Composable` member, a member of a generic class whose type parameter has
  an unsupported bound (U-4a), and a member that
  shares its name with a property of the class (the property is kept). A `suspend` member of a type annotated
  `@kotlin.coroutines.RestrictsSuspension`, or of one with such a supertype, is declined too, in every walker (it is callable only inside its own scope, so `PendingCall.start { receiver.member() }` cannot compile). `Any`'s members, statics and
  synthetic methods are not bound. A member's default arguments are not omittable yet: Python passes
  every argument. A member's stub is a method of the receiver's stub class whose docstring carries
  `Kotlin member: <key>` (or a comment with that marker where the class has no stub). Klibs bind no
  class member of any kind (B-2). `Status: implemented` on desktop (the walker reads jars),
  `GP/artifact/MemberFunctionBindingTest.kt`, `GP/stubs/MemberFunctionStubTest.kt`,
  `python-multiplatform-gradle-plugin/fixtures/artifact/.../WalkedArtifactMemberFunctionTest.kt`
  (and `WalkedArtifactStubTest`'s key check); the binding-layer half,
  `PM/commonTest/.../pythonx/PythonxMethodTest.kt`, also passes on Kotlin/Native (iOS simulator).
  Not verified: a GraalVM native image (§13); the entries are generated lambdas with no reflection.
  A public constructor of a public, non-abstract, non-generic class binds under the class's own name
  (`pkg.Class`), including one with a value-class parameter, which `kotlinc` compiles to a private
  `<init>` behind a public synthetic bridge ending in `DefaultConstructorMarker` (the descriptor
  `@Metadata` records); a `@Deprecated(level = HIDDEN)` constructor, whose bridge carries that
  annotation, is skipped (#73). A declared `kotlin.CharSequence` **result**, of a function, a property
  getter or an object constant, crosses as a Python `str` (the generated body returns Kotlin's
  `toString()` of it; `null` stays `None` for `CharSequence?`); a `CharSequence` parameter is still
  declined (#73). `Status: implemented`, `GP/artifact/TextStateBindingTest.kt`,
  `python-multiplatform-compose/fixtures/compose/.../TextFieldStateRenderTest.kt`.
- **B-2** The walker on **klibs** (Kotlin/Native libraries). `Status: partial`. It reads `.knm`
  (`linkdata/`) metadata through `KlibKnmScanner` (`ToolingSingleFileKlibResolveStrategy` +
  `parseModuleHeader`/`parsePackageFragment` in the pinned `kotlin-compiler-embeddable:2.0.20`), falling
  back to `LibraryAbiReader` when `.knm` metadata is unavailable, and binds top-level functions (including
  extension functions and `@Composable` functions with at most 6 defaulted parameters), top-level
  constants (`STATIC_GETTER`) and extension properties (`GETTER`), **member functions** (#237), **member
  properties** (`GETTER` and `SETTER`), **constructors** of non-abstract, non-sealed classes, **`object`
  / `Companion` handles, constants (`STATIC_GETTER`) and functions (`FUNCTION`)**, and `@JvmInline value
  class` parameters and returns (#191 Phase B). A member function binds as #215's `METHOD` `Owner.name`
  (receiver in `args[0]`, `(args[0] as Owner).name(...)`, served on the proxy, never a module attribute)
  and a member property binds as #38's `GETTER` `Owner.prop` (and `SETTER` `Owner.prop=` when writable)
  when its class is public and can cross as a handle: `.knm` metadata carries exact `PUBLIC` vs
  `PROTECTED` visibility (`Flags.VISIBILITY`), so public members and constructors of `open` and
  `abstract` classes bind while `protected` ones are skipped. An `object`'s constants and functions bind
  under the object's qualified name (`Dispatchers.Default`, `NonDisposableHandle.dispose`), and a nested
  `Companion` object (`ProtoBuf.Class.Kind.COMPANION_OBJECT`) binds its singleton handle as
  `Owner.Companion` (`isCompanionHandle = true`) and its constants and factory functions under `Owner`
  (`SharingStarted.Eagerly`, `SharingStarted.WhileSubscribed`). Under `PythonProxySource` alone (without
  `PythonxAdapter`), when a child module shares its name with a top-level function or static property on
  the parent module (`kotlinx.coroutines.Job` and `kotlinx.coroutines.Job.Key`, or
  `kotlinx.coroutines.channels.Channel.Factory` and `Channel.Factory.BUFFERED`), the parent attribute
  stays the function or static property descriptor so dotted access (`kotlinx.coroutines.Job.Key`) raises
  `AttributeError`, and the child module is reached only through `sys.modules`
  (`from kotlinx.coroutines.channels.Channel.Factory import BUFFERED`,
  `sys.modules['kotlinx.coroutines.channels.Channel.Factory'].BUFFERED`). Parameter names (`parameterNamesKnown =
  true`) and default-value flags (`Flags.DECLARES_DEFAULT_VALUE`) come from `.knm`, enabling keyword
  dispatch and default-argument omission (`<= 6` defaults, B-3). As B-1 does on jars (#38), a top-level or
  `object` function whose type parameters are unbounded and not reified binds whether `@Composable` or
  not, each read as `kotlin.Any?` and written out at the call (`mutableStateOf<kotlin.Any?>(...)`), whether
  the klib refers to the type parameter by id (K2) or by name (K1); a nullable `String` or `ByteArray`
  crosses as `STRING`/`BYTES` with `None` as `null` (a nullable number or `Boolean` stays declined), so
  material3's `Icon(..., contentDescription: String?)` binds; a `kotlin.Any?` slot, and a handle
  type whose arguments are `kotlin.Any?` or star projections (`MutableState<*>`), cross as object handles;
  and a project dependency, which the Kotlin Gradle Plugin resolves to an unpacked klib
  directory (`<name>/default/manifest`) rather than a `.klib` file, is walked like one (#191, batch run
  45027744672: `mutableStateOf` and `rememberSaveableWrapper` were missing on Kotlin/Native);
  `GP/artifact/KlibGenericFunctionTest.kt`. A `@JvmInline value class` whose single
  constructor and underlying property are both `public` (`Dp`) unboxes to its underlying boundary tag,
  while one with a non-public constructor (`Color`, `TextUnit`, `Duration`) crosses as an `OBJECT`
  handle. A `@Composable` top-level or `object` function with at most 6 defaulted parameters binds in
  pure Kotlin source (`@androidx.compose.runtime.Composable () -> R` cast to
  `kotlin.Function2<androidx.compose.runtime.Composer?, kotlin.Int, R>`, B1); a `@Composable` function
  with more than 6 defaulted parameters binds through a marker call
  (`__pympDefaultCall(f(...), mask...)`, with `__pympOmitted()` for each omitted argument) that the
  consumer-side compiler plugin `python-multiplatform-compiler-plugin` rewrites, after Compose's
  lowering, into the call of the lowered function with the mask as its `$default` argument; every
  declared default is omittable, and the bindings plugin puts the compiler plugin on the module's
  Kotlin/Native compilations whenever the artefact walker is configured (B3; owner decision
  2026-11-19, python-multiplatform#191). It runs in CI on every full batch (`desktop.yml`): `:python-multiplatform-compose:fixtures:compose-native` `macosArm64Test` (job "Artifact walker fixture (desktop)") and `linuxX64Test` (job "Desktop Kotlin/Native Tests (Linux x86_64)"), whose `Text` and `Button` bindings go through it, and `notebook-native:macosArm64Test` (job "Notebook E2E", 21 tests, 21 passed in run 46334771810, 2026-11-30); mingwX64 is compiled only.
  Also declined, with reasons: members of a generic class, `suspend`, `@Deprecated`, `@PublishedApi`
  (including declarations inside an `@PublishedApi internal` class), a `@Composable` member function or
  getter, member extensions and context receivers, a member named like a property, data-class
  `copy`/`componentN`, and anything without a klib boundary type; `Any`'s members and an enum's static
  `valueOf`/`values`/`entries` are not bound. From `kotlinx-coroutines-core` this binds
  `CompletableJob.complete`, `Job.start`, `Job.isActive`, `CoroutineName`, `CoroutineName.name`,
  `Dispatchers.Default`, `Dispatchers.IO`, `SharingStarted.Eagerly`, `SharingStarted.WhileSubscribed`,
  `Semaphore.availablePermits`, `Semaphore.tryAcquire`/`release`, `CloseableCoroutineDispatcher.close`,
  `CoroutineScope.ensureActive`, `CoroutineScope.isActive` and others;
  `GP/artifact/KlibMemberFunctionTest.kt`, `GP/artifact/KlibClassAndObjectBindingTest.kt`,
  `GP/artifact/KlibKnmScannerTest.kt`, and on the iOS simulator `WalkedKlibArtifactMemberFunctionTest`.
  Since #234 a **Kotlin object crosses as a handle**: a type whose class is a public, non-generic
  `class`, `interface`, `enum class` or `object` of the walked klib (or of any `.klib` on its resolved
  `classpath`, #191 Phase B) that does not unbox as a primitive value class is an `OBJECT` slot or
  result, non-null or nullable (except nullable value classes, which box and stay declined), cast in
  generated source as the jar producer casts one, and a handle result carries its ancestry from the
  klib classpath's supertypes. Handles are the common trampoline's and `HandleTable`'s, under the jar
  side's rules: passing one back into Kotlin takes no second slot, and dropping it releases it exactly
  once. Still declined, each with its reason: a type not on the klib `classpath`, a class of package
  `kotlin` other than the boundary's primitives, and any `@Deprecated` declaration (a `HIDDEN` one, such
  as `kotlinx.coroutines.Job0`, cannot be called from source). From `kotlinx-coroutines-core` this binds
  `Job`, `SupervisorJob`, `MainScope`, `Mutex`, `Semaphore`, `newSingleThreadContext` and
  `newFixedThreadPoolContext`. `GP/artifact/KlibScannerTest.kt`, `GP/artifact/KlibObjectHandleTest.kt`,
  `GP/artifact/KlibClassAndObjectBindingTest.kt`;
  `python-multiplatform-gradle-plugin/fixtures/klib-artifact` builds `androidNativeArm64` and
  `iosSimulatorArm64` from one table in `nativeMain`, and its suite (`WalkedKlibArtifactHandleTest`,
  `WalkedKlibArtifactTableTest`, `WalkedKlibArtifactPythonImportTest`) runs through Gradle on the iOS
  simulator (`iosSimulatorArm64Test`, and on CI in `ios.yml`'s `klib-fixture` job, #240); on
  androidNative it is linked by the build and run by hand.
- **B-3** Default arguments can be omitted from Python (a call per subset of defaulted parameters,
  ambiguous omissions refused). `Status: implemented`, `GP/artifact/DefaultOmissionTest.kt`,
  `python-multiplatform-gradle-plugin/fixtures/artifact/.../WalkedArtifactDefaultOmissionTest.kt`, `PM/commonTest/.../PythonxDefaultsTest.kt`.
  A declaration with more than 6 defaulted parameters (`lightColorScheme`, `darkColorScheme`,
  `ColorScheme.copy`, 48 each) binds with every parameter required, because the omission plan is
  `2^n` (`ArtifactScanner.MAX_OMITTABLE_PARAMETERS`). A colour scheme is built from Python with the
  `ColorScheme` constructor, all 48 arguments (`ComposableRenderTest.aColorSchemeBuiltByItsConstructorPaintsThePrimaryItWasGiven`,
  `colorSchemeCopyIsBoundWithEveryParameterRequired`); a keyword factory that fills the rest is
  pythonx-compose's job (#309).
- **B-4** Value classes round-trip; only allow-listed ones (e.g. `Dp`) may be written as their raw
  primitive. `Status: implemented`, `GP/artifact/ComposableValueClassSlotTest.kt`,
  `WalkedArtifactPythonImportTest.kt`. A value class is opened as its raw primitive only when both its
  constructor and its underlying property are public; otherwise (`TextUnitType`) it crosses as a boxed
  handle, so a parameter of it takes the boxed value of its own class
  (`TextUnit(30, TextUnitType.Sp)`) and a raw number is refused (#168,
  `python-multiplatform-gradle-plugin/fixtures/artifact/.../WalkedArtifactValueClassBoxTest.kt`).
- **B-5** Python callables can fill Kotlin function-typed parameters (arity and callability checked).
  `Status: partial`, `python-multiplatform-gradle-plugin/fixtures/artifact/.../WalkedArtifactCallbackTest.kt`; a value-returning slot
  (`() -> Float`) does not yet accept a Python callable (`M3ProofRenderTest.kt`
  `aValueReturningFunctionSlotDoesNotYetAcceptAPythonCallable`).
  The klib walker (B-2) builds the same slot for a plain function-typed parameter of any declaration,
  not only of a `@Composable` one, so `derivedStateOf`, `snapshotFlow` and
  `CoroutineExceptionHandler(handler)` bind on Kotlin/Native as on the JVM (#191,
  `GP/artifact/KlibFunctionSlotTest.kt`). A `@Composable` lambda still needs a `@Composable` owner,
  and a `suspend` one is declined on both walkers.
  The klib walker also reads the Kotlin/Native stdlib for types only (the distribution's
  `klib/common/stdlib`, found through `kotlin.native.home` or the konan data directory and the applied
  Kotlin version), so a signature naming `CoroutineContext`, `KProperty<*>` or `Throwable` binds as the
  jar walker binds it (`collectAsState`, `getValue`/`setValue`, `CoroutineExceptionHandler`; #191,
  `GP/artifact/KotlinNativeStdlibTest.kt`, `klib-artifact` `WalkedKlibArtifactTableTest`). Agent proposal,
  not confirmed by the owner: when the stdlib is not found, the walk proceeds without it, as before.
  A parameter typed as a **functional interface** (a Java interface with one abstract method, such as
  `java.lang.Runnable`, or a Kotlin `fun interface`) whose method returns `Unit`/`void` and which is
  not generic takes a Python callable as well as a Kotlin handle (#216). Its slot type name is the
  interface, `|`, and the equivalent `kotlin.FunctionN` (`java.lang.Runnable|kotlin.Function0()->kotlin.Unit`):
  the binding layer makes a callable into that function type and checks a handle against the
  interface, and generated source converts a wrapper with a SAM lambda (`java.lang.Runnable { f() }`)
  and casts anything else, with no reflection. A JDK interface is read from the JDK the build runs
  on, any other from the consumer's jars. The stub shows the slot as a `Callable`. A functional
  interface whose method returns a value, or a generic one, is left as it was: a handle parameter
  (Compose's `Alignment` is one). The artifact walker is the one producer of this slot: the KSP
  processor renders a non-`suspend` `fun interface` parameter as the bare interface, a handle-only
  slot (observed 2026-11-20, CI run 44690216556 on #497; the control in
  `KSP/fixtures/app/.../GeneratedSuspendTest.kt` asserts the bare name). Only the `suspend` case of
  U-5c is produced by both generators. `Status: implemented` on desktop (walker), `GP/artifact/SamParameterBindingTest.kt`,
  `python-multiplatform-gradle-plugin/fixtures/artifact/.../WalkedArtifactSamParameterTest.kt`.
- **B-5a** The ambient pythonx callable scope (`PythonCallables.withScope`) is per thread (#301). A
  Python callable crossing into Kotlin on a thread with no open scope gets the "no pythonx callable
  scope is open" error (except a `Runnable` / `() -> Unit` slot, which becomes B-5c's one-shot), even
  while another thread has a scope open, and `PythonCallables.current`
  answers `null` there. One scope may be added to, reused, invoked and closed from different
  threads: `close()` releases every root and body exactly once, a callable added after the close is
  rejected (`IllegalStateException`, its body released), and an invocation holds a reference of its
  own on the body, so a concurrent close cannot free it mid-call. `Status: implemented`,
  `PM/desktopTest/.../pythonx/PythonCallablesConcurrencyTest.kt`
  (`twoThreadsOpeningScopesConcurrentlyKeepTheirOwnStacks`, `aThreadWithNoScopeSeesNoneWhileAnotherHasOneOpen`,
  `concurrentAddAndReuseAgainstCloseReleasesEveryRootOnce`).
- **B-5b** (#164 items 4 and 5, pythonx-concurrent SPEC S12) Opaque Kotlin objects and dispatcher
  callbacks. A Kotlin object a walked declaration returns (a `kotlinx.coroutines.CoroutineDispatcher`
  such as `Dispatchers.Default`, a `Job`) is a handle in Python and fills any parameter of its type or a
  supertype (`Job(parent)`, `dispatch(context, block)` with a `Job` as the `CoroutineContext`), reaching
  the same Kotlin object (`Job.cancel()` from Python cancels it and its children). A member function's declared defaults may be left out from Python, as a top-level function's may (the walker's default omission, applied to members), An override takes the defaults of the declaration it overrides, as in Kotlin (`AbsoluteCutCornerShape.copy()` as `CornerBasedShape.copy()`), and an omission an inherited overload of the same name would also accept is refused, since the call could then resolve against either. A `suspend` member's omitting calls run inside its pending call (U-5). A parameter type
  that expands to a `java.*` class (through a typealias, as `kotlinx.coroutines.CancellationException`
  does in `Job.cancel(cause: CancellationException? = null)`) is nameable: the class file is read from
  the JDK the walk runs on, since no walked jar holds it; `javax.*`, `jdk.*` and `sun.*` stay declined.
  A Python callable passed as the `Runnable` of `CoroutineDispatcher.dispatch` runs on the
  dispatcher's own threads after `dispatch` returns; the binder attaches each thread for the call
  (inside an open scope it lives while the scope is open, B-5a; with no scope open it is B-5c's
  one-shot). Not provided: a plain Kotlin
  `object` (such as `kotlin.coroutines.EmptyCoroutineContext`) as a value; only companions are values
  (U-4), so a caller passes a `Job` or a dispatcher where a `CoroutineContext` is needed.
  `Status: implemented` on desktop (walker), `GP/artifact/SamParameterBindingTest.kt`
  (`aJdkClassParameterSpelledThroughATypealiasIsBound`, `aJavaxClassParameterStaysDeclined`),
  `python-multiplatform-gradle-plugin/fixtures/artifact/.../WalkedArtifactCoroutinesTest.kt`.
- **B-5c** (#164 item 5, a callback posted from outside any scope) A Python callable crossing into a
  slot of compiled arity 0 that is not composable (a `Runnable`, a `() -> Unit`) on a thread with no
  open scope becomes a **one-shot**: the wrapper holds its own reference to the callable and its own
  `HandleTable` root, and gives both back after its first invocation, whether the callable returns or
  raises (the exception reaches whoever invoked it, for a dispatcher worker its uncaught-exception
  handler; that exception's traceback can hold the callable through its frames until the exception
  itself is released, for a Kotlin `PyException` when the JVM collects it). Exactly once under concurrent invocations: one invocation runs the callable, and every
  other one, concurrent or later, raises `IllegalStateException` saying the one-shot already ran,
  without touching the released callable. A one-shot invocation opens no scope, so a `Runnable` the
  callable posts in turn is a one-shot too. Inside an open scope nothing changes (B-5a), and with no
  scope open every other slot (one that takes arguments, a composable lambda, a `suspend` function of
  U-5a) is still refused.
  Why re-running raises: nothing tells the binder that Kotlin dropped a `Runnable` it was given, so the
  first run is the only release point there is. A `Runnable` handed to a dispatcher runs exactly once,
  which is the case this serves (pythonx-concurrent `KotlinEventLoop` posting `call_soon` callbacks from
  threads with no composition). A Kotlin API that keeps a callback and runs it again (a listener, a
  repeating timer) needs the crossing made inside a scope (`PythonCallables.withScope`, or a
  composition). Not provided: a one-shot that is never invoked holds its callable for the life of the
  process (no release by the Kotlin garbage collector).
  Source: leader decision 2026-11-21 18:30 (team report `fable-pmp.md`, "## Leader answer (2026-11-21
  18:30)", item 2): "Item 5 lifetime: (b) approved (leader decision): a one-shot RunOnce wrapper for
  Runnable / () -> Unit slots that cross outside a PythonCallableScope, releasing its body after the
  first invocation; record the rule in SPEC with this line as the source."
  `Status: implemented` on desktop, `PM/desktopTest/.../pythonx/PythonRunOnceTest.kt`,
  `python-multiplatform-gradle-plugin/fixtures/artifact/.../WalkedArtifactCoroutinesTest.kt`
  (`aCallablePostedWithNoScopeOpenRunsOnceAndReleasesEverything`,
  `aCallableThatRaisesOnTheWorkerLeavesTheDispatcherWorking`),
  `.../WalkedArtifactCallbackTest.kt` (`aUnitCallableWithNoScopeOpenRunsOnceAndRootsNothingAfter`).
- **B-5d** (#737, a callback that Kotlin keeps; agreed with the team leader 2027-01-02, agent proposal, not
  owner-confirmed) A Python callable becomes a Kotlin function that **owns** it, in a **property** of a function type
  (`button.onClick = clicked`) of any bound class, and in a **parameter** of one (`button.listen(clicked)`, constructors
  included) of a declaration bound by KSP. It runs any number of times, from any thread, with or without an open scope,
  and outlives a scope that was open when it crossed. No scope and no `HandleTable` entry holds it. The callable's
  reference is given back exactly once, when Kotlin collects the function after nothing holds it any more. Overwriting the
  property or setting it to `None` is therefore not yet the release: Kotlin code may have copied the function
  (`val f = button.onClick`), and the copy keeps working.
  Arguments and results are converted as in an upcall, in the other direction: an argument arrives as a function's result
  does (U-11), a Python scalar or the proxy of a Kotlin object, and a result is read as an argument is. What the callable
  raises reaches the Kotlin caller as a `PyException`. A value that is neither callable, `None` nor a Kotlin function is
  refused, and a property keeps what it had. Too few parameters raise at the run, as in Python.
  For a walked library the property's function type has to return `Unit`, the callable may take fewer arguments than the
  type has, and one that cannot take them is refused at the assignment, as in B-5; parameters there keep B-5a and B-5c.
  Not provided: a `@Composable` function type (B-5a's scope stays) and a `suspend` property. A cycle through the callback
  (`button.onClick = lambda: button.hide()`) is not freed until the property is emptied (M-3).
  In 3.15.0-1 no Python callable could cross into a function type of a class bound by KSP (a cast error), and in a walked
  library's property it ran once. `Status: implemented` on desktop,
  `KSP/fixtures/app/.../CallbackPropertyTest.kt`, `PM/desktopTest/.../pythonx/CallbackPropertyAdapterTest.kt`.
- **B-6** `@Composable` functions are callable from Python inside a composition; a Python click reaches
  a Kotlin callback and the redraw shows it. `Status: implemented` on desktop,
  `python-multiplatform-compose/fixtures/compose/src/desktopTest/` (`ComposableRenderTest.kt`, `M3ProofRenderTest.kt`,
  `CallbackDrivenRenderTest.kt`, pointer/drag render tests), `GP/artifact/ComposableBindingTest.kt`;
  `planned` on Android, iOS and wasm.
- **B-6b** (#191, from #172 item 5) Input-method composition reaches a Python `TextField(state=...)` through a real
  desktop window: a Swing `JFrame` with a `ComposePanel`, where Compose's AWT layer decodes each
  `java.awt.event.InputMethodEvent` (attributed text, committed-character count) into `commitText` /
  `setComposingText`. A Hangul sequence (ㅎ, 하, 한 composing, 한 committed) leaves the Kotlin `TextFieldState`
  Python created with each composing text and its range, then `한` with no composition, and Python reads `한`.
  The offscreen half (the calls below the AWT layer) is `notebook-e2e`'s `InputMethodScene`. `Status: implemented`,
  `python-multiplatform-compose/fixtures/compose/.../window/RealWindowInputMethodTest.kt`, run by `desktopWindowTest`
  (a display is required).
- **B-8** A host draws a Python-declared application root with
  `python.multiplatform.compose.PythonAppView(modifier, module, attribute)` (or `PythonWidget(composableName, modifier, moduleName)` or `PythonWidget(root: PyObject)`, inside a `PythonLauncher { }` that starts the interpreter),
  from the `python-multiplatform-compose` module (`python-multiplatform` itself does not depend on
  Compose). The root is a Python callable, or a Compose `State` that Python holds whose value is that
  callable. The state is read inside the composition, so a Python write into it replaces the root on
  the next frame with no host call; Python callables a root passed into composables are released when
  that root is replaced or the composition is disposed. The entry point names no library.
  `Status: implemented` on desktop, `python-multiplatform-compose/fixtures/compose/.../PythonAppViewRenderTest.kt`; the module
  compiles for Android, nothing runs there yet. It also compiles for the Kotlin/Native desktop targets
  `macosArm64` and `linuxX64` (#386, `commonMain -> desktopNativeMain -> {macosArm64Main, linuxX64Main}`;
  `linuxX64` exists only on the fork, upstream Compose publishes no `ui` klib for it); nothing runs there yet
  (#191 Phase B: the klib walker and a K/N app).
- **B-9** A Python root keeps state across the recreation of its composition with
  `python.multiplatform.compose.rememberSaveableWrapper(initial)` (the pycomposeui function of that name),
  callable from Python inside a composition. A Python `int` (32 bit) becomes `rememberSaveable { mutableIntStateOf }`,
  a larger one `mutableLongStateOf`, a `float` `mutableDoubleStateOf`, a `bool` or `str` `mutableStateOf`; the
  returned `MutableState` is read and written through `.value`. A value written from Python survives
  `SaveableStateRegistry.performSave()` and a new composition over a registry built from the saved map; without
  a registry the new composition starts at `initial`. Any other value (a Python `list`) raises an error that
  names its type. `Status: implemented` on desktop (#174),
  `python-multiplatform-compose/fixtures/compose/.../RememberSaveableRenderTest.kt`.
- **B-7** The plugin generates `.pyi` stubs for the Kotlin-named modules only, under Kotlin names
  plus their U-12 Pythonic aliases (`fill_max_width = fillMaxWidth` beside each module `def`, a second
  `ClassVar` or `@property` on a receiver's class, a second member of a callable module), parameters
  written under the keyword `inspect.signature` shows (the Pythonic one; a stub can name a parameter
  once, so a Kotlin keyword type-checks as an error although it runs), `= ...` for a Kotlin default,
  receiver positional-only; a class module folded for a case-insensitive filesystem (#44) carries no
  aliases. Types are
  the declared Kotlin types: one stub class per bound type in the module of its own package, `Dp | float`
  for a value class bound as its primitive, `Callable[...]` for a function type, `| None` for a nullable;
  an extension function is also a callable attribute of its receiver's class; an overload set is
  `@overload`ed under its base name in table-key order; a required parameter after a defaulted one is
  keyword-only like `inspect.signature`. It emits nothing under `pythonx` and converts no namespace. `Status: implemented` on desktop - `GP/stubs/PyiRenderingTest.kt`,
  `GP/stubs/TypedStubTest.kt`, `GP/stubs/KotlinNamesOnlyStubTest.kt`,
  `python-multiplatform-gradle-plugin/fixtures/artifact/.../WalkedArtifactStubTest.kt`, `.../StubSignatureAgreesWithRuntimeTest.kt`,
  `GP/stubs/CompanionFactoryStubTest.kt` (#78: a name that is both a function and a Kotlin-named
  module is stubbed in its parent package as one attribute whose type has `__call__` (the function or
  its `@overload`s) and the module's constants and functions as members, never as a bare `def`, which
  would hide `TextRange.Zero` from a checker),
  `.github/scripts/stubs/check-stubs.sh` (mypy over the Compose stubs). A class whose name is also a function in
  its module (Kotlin's factory idiom, `kotlinx.coroutines.Job` and `fun Job()`) is stubbed under the
  stub-private name `_<Name>` (#217): the function keeps `Job`, as at run time, and every use of the
  type, the factory's result included, is `_Job`, a class with the type's properties and member
  functions; nothing at run time is named `_Job`. Except that a class's own bound constructor is that class's `__init__`
  (`@overload`ed for several), so the class keeps its stub, members and properties; a single one's
  docstring carries its table key after `Kotlin constructor: `; its `__`-suffixed table-key spellings
  stay module functions; a value class bound as its primitive keeps its constructor as a module function
  returning the primitive (#73, `GP/artifact/TextStateBindingTest.kt`,
  `python-multiplatform-gradle-plugin/fixtures/artifact/.../WalkedArtifactStubTest.kt`). In Python the class name is the constructor,
  as `Typography(...)` already was (`M3ProofRenderTest.kt`). A property is a `@property` (with a setter for a `var`) of its receiver's stub
  class, its docstring carrying its table key after `Kotlin property: `; where that class has no stub,
  a comment with the same marker says so (`GP/stubs/PropertyStubTest.kt`). An object constant is annotated with its
  declared type even when that type is nested in the object (`Alignment.End: Horizontal`, a class of the
  object's own module; elsewhere `androidx.compose.ui.Alignment.Horizontal`); the object's own type
  stays `Any` (#53, `GP/stubs/ObjectStubTest.kt`). An extension property whose receiver is a type nested in such an object is a `@property` of that nested class in the object's module (`Icons.Default: Filled`, `Filled.Add: ImageVector`, #68), not a marker comment in the package module.
  A stub class lists **every** Kotlin supertype that has a stub class as a base, not only the first
  (`Arrangement.HorizontalOrVertical(Horizontal, Vertical)`, so a `Vertical` slot accepts it): `Any`
  and `java.lang.*` are dropped, and a base already implied by another listed base's known ancestry
  is dropped, so the order is a valid Python MRO (#71, `GP/stubs/SupertypeStubTest.kt`, and the
  `Column`/`Row` `SpaceBetween` lines of `.github/scripts/stubs/consumer.py`).
- **B-8** CI generates the stubs over the Compose version the build resolves and publishes them
  (`.github/workflows/stubs.yml`): workflow artifact `kotlin-stubs` on every `ci.yml` run, with a
  README naming the Compose version and the commit, and `kotlin-stubs.zip` on every `v*` tag's release.
  `Status: implemented`, the workflow ran green in `ci.yml` run 52159109192 (jobs "Generate stubs" and "Generate stubs
  (macOS, case-insensitive)", mypy over the Compose stubs) and on the tag `v3.15.0-1` (run 53104433405, which attached `kotlin-stubs.zip`).
- **B-9** When a configuration named `typedpythonStubs` exists (toolchain's plugin creates it), every
  stubs task's output directory is added to it, with the task dependency travelling with the files, in
  either plugin application order. Without that configuration nothing happens and none is created.
  `Status: implemented`, `GP/TypedPythonStubsWiringTest.kt` (a `ProjectBuilder` project; the toolchain
  side that consumes the configuration is toolchain#23 and is not exercised here).
- **B-10** pythonx-compose's `UI.ipynb` scenarios run end to end on desktop (#26), in the spellings
  pythonx-compose decided: with the pythonx-compose **wheel** installed (a path or version input; no
  wheel fails every scenario by name unless `-PnotebookE2e.skip=true` disables them) and the host
  drawing `PythonAppView(module = "pythonx.compose.runtime", attribute = "app_root")` (B-8): `import main` draws the root it
  declares; the notebook reads and writes the state the screen shows and the screen follows within four
  frames; a cell that redeclares the root with `@app` puts it on screen within four frames with no
  update call, and disabling the replacement wiring (a stub `@app`, or a host handed the root once)
  leaves the screen unchanged; each practice cell (Text, Button, Card, Icon, Column, Row, Arrangement,
  Spacer) draws exactly what the same composables draw from Kotlin; `TextField(state=...)` takes a
  Hangul input-method composition with no Python function started and the root not rerun, holds the
  composing range in Compose, and the notebook reads the committed text; a write from Python outside
  the composition reaches the screen within four frames. Notebook content with no decided or Kotlin
  counterpart is listed, not imitated. `Status: implemented` on desktop: `python-multiplatform-compose/fixtures/notebook-e2e/` (20 tests, and a
  README with the cell map, the wheel commands and the gaps), 20 passed, 0 failed against the
  pythonx-compose `develop` wheel on 2026-10-04 (after #146, #168 and pythonx-compose #88), and again
  with the notebook's own state spelling (`main.App.messages.getValue()` / `setValue(...)`, #174)
  against pythonx-compose f6dd3e2. CI runs it on every push to `develop`
  (`desktop.yml`, job `notebook-e2e`, #213), against a wheel built from pythonx-compose `develop`.
  **In a GraalVM native image on macOS** (#249, #191's first milestone): `NotebookE2eMain` runs the
  same 20 scenarios by direct calls, and `notebookE2eNativeRun` requires 20 passed with `JAVA_HOME`
  and `PYTHONHOME` removed and no `libjvm` linked (only system frameworks); the prefix
  (`stageNativeImagePythonHome`, L-9), the wheel and the app are staged beside the executable. 20
  passed, 0 failed on 2026-10-17 (Liberica NIK 25.0.4.1, a 129 MB image), also from a relocated copy
  under `env -i`. The image takes `ui`, `ui-text` and `foundation` from compose-multiplatform-core-extended
  (`composeExtended.*` in `gradle.properties`, one place), because upstream Compose dispatches its
  main-thread work to skiko's Swing queue, which starts AWT, and AWT in an image needs the JDK's
  `libawt`, which links `libjvm`; the fork sends it to `Dispatchers.Main` when
  `compose.main.dispatcher=coroutines`, and the fixture supplies a single-thread one with no AWT.
  CI runs it on every push to `develop` (`desktop.yml`, job `notebook-e2e-native-image`, #251).
- **B-10a** (#191, the Kotlin/Native desktop path; owner, 2026-11-21 21:55: "191, 443, 175 전부 1.0에
  넣어", relayed by the leader. Using the fork's window module for this test is an agent proposal, not
  confirmed.) On Kotlin/Native macOS the notebook's application runs in a real window: the fork's
  AppKit and Metal window (`org.thisisthepy.compose.window:native-macos`, `MacosWindowPlatform`) hosts
  `PythonAppView(module = "pythonx.compose.runtime", attribute = "app_root")` as its content. Read
  through the window's own accessibility elements (what a screen reader is told; walked in process,
  since a reader outside the process needs a trust a CI runner lacks), `import main` puts the initial
  message in the window with the root composed once; cell 12's state write replaces it with no host
  call and recomposes the root once; cell 15's `@app` redeclaration replaces the root; and every
  presented frame was drawn at the window's size. Each new text is checked absent before the cell
  that produces it. `Status: implemented` on macosArm64,
  `python-multiplatform-compose/fixtures/notebook-native/src/macosArm64Test/.../NotebookWindowTest.kt`: passed
  locally on 2026-11-25 (12 frames, none at another size), and in CI (`desktop.yml` job "Notebook E2E", run 46334771810: 21 tests, 21 passed), and failed with an empty reader when the window's
  content was replaced by an empty composable. linuxX64 (`native-linux`) waits on the same icons klib as
  the rest of notebook-native; mingwX64 has no fork window layer yet (`native-windows`).
- **B-11** (#192) The artifact walker skips every declaration whose package has an `internal` segment
  (`*.internal` and `*.internal.*`, as in `androidx.compose.ui.internal`), on jars and on klibs. That is the
  Kotlin `.api` dump convention: a library that puts a declaration in such a package has declared it
  non-public API even though it is public in bytecode. The walker also honours
  `pythonBindings.excludePackages`, with the namespace matching the KSP side uses (a package equal to an
  entry, or below it). A skipped declaration gets no binding and no `.pyi` stub, and no declined
  `DeclarationModel` either: it is not part of the library's surface. The rule is a blacklist (decision 12.7
  in `AGENTS.md`): everything else that is public stays bound; it is not a list of what to expose. A segment
  must equal `internal` exactly (`internals` and `internal_api` are ordinary packages).
  `Status: implemented`, `GP/artifact/InternalPackageExclusionTest.kt`.
- **B-12** (#408) The Compose fixtures (`python-multiplatform-compose/fixtures/compose`, whose stubs are the
  `kotlin-stubs` artefact of B-8, and `fixtures/notebook-e2e`) depend on the fork's design systems,
  `org.thisisthepy.compose.designsystem:designsystem` and `designsystem-{material3, breeze, cupertino, deepin,
  fluent, gnome, liquid-glass}` at `compose-libraries` (`gradle/libs.versions.toml`, `1.11.1-ext.4`), and walk
  their Kotlin packages `org.thisisthepy.compose.{designsystem, material3, breeze, cupertino, deepin, fluent,
  gnome, liquidglass}` under those names (decision 12.1). pythonx-compose puts `org.thisisthepy.compose.material3`
  in front of `androidx.compose.material3` and exposes each design system as `pythonx.compose.<name>`
  (pythonx-compose #152; leader decision 2026-11-13 on pythonx-compose #54 that they become a dependency here once
  published). The design systems build against the fork's Compose at their own version, so these two fixtures
  resolve the fork's Compose at 1.11.1-ext.4.
  `Status: implemented`:
  `fixtures/compose/.../DesignSystemBindingTest.kt` and the `org.thisisthepy.compose.material3` lines of
  `.github/scripts/stubs/consumer.py`.

## 7. Threading and builds

- **T-1** Which CPython build each platform embeds. Maintainer decision on #158 (2026-10-04): "Free-threaded
  is the default and the only build. The GIL build is not kept as an option. Baseline is CPython 3.15t."
  Leader instruction (2026-11-13): "flip the desktop default to 3.15t now, before the #377 alpha03
  release"; mobile follows under #328 (leader decision 2026-11-13 on #328: no opt-in flag on mobile,
  3.15t is the only build; the owner approved the x86_64 Android 3.15t build on 2026-11-13, so
  arm64-v8a and x86_64 both stay supported), wasm under #175. So today:
  desktop JVM, `macosArm64` and `linuxX64` embed the free-threaded CPython 3.15t, with no GIL option
  (`-PpythonFreeThreaded` is removed and the build fails if it is passed); Android (ART on arm64-v8a
  and x86_64, and androidNative) and iOS embed the project's own free-threaded CPython 3.15t (T-2), with
  no GIL option either; wasm (wasmJs) embeds the project's own free-threaded CPython 3.15t built with
  pthreads by `python-multiplatform/scripts/wasm/build-cpython.sh` (#175; owner, 2026-10-04: "The wasm
  interpreter is also 3.15t, built by us ... with pthreads"; leader, Decision 10 (a) a1, 2026-11-26), and
  in a browser needs a cross-origin isolated page (T-8). The fact is per platform
  (`embedsFreeThreadedPython`, an `expect`/`actual`), and
  `Versions.abiFlags` (`t` or empty) and every name derived from it (`libpython3.15t`, `lib/python3.15t/`,
  `libmultiplatform_python3.15t.so`) follow it.
  `Status: implemented` on desktop, Android and iOS (CI run 44889681538, 2026-11-21: the Android x86_64
  emulator, API 34, ran the instrumented suite on 3.15t, 539 tests, 0 failed, `AndroidFreeThreadedBuildTest`
  among them; the iOS simulator ran the library suite on 3.15t, 513 tests, 0 failed, `IosFreeThreadedBuildTest`
  among them, and the plugin-staged `ios-consumer` app printed `IOS_CONSUMER_PROBE stdlib=ok ext=ok payload=ok
  ft=ok`; jobs `android-native.yml` `emulator` and `ios.yml` `ios-consumer`, owner-approved 2026-11-21, #328);
  and on wasm (`ci.yml` batch run 45848955214, 2026-11-26, `wasm.yml`'s test job building the runtime itself:
  `wasmJsNodeTest` 599 tests with `WasmFreeThreadedBuildTest` among them, the one failure the expected
  `WasmCompiledWheelTest`, Decision 10 (c) c1; `wasmJsBrowserTest` 10 tests, 0 failures; #542);
  `partial` on androidNative (compiled against 3.15t, its `artTest` not run on a device or emulator),
  `PM/desktopTest/.../DesktopFreeThreadedBuildTest.kt` (ABI flags, `Py_GIL_DISABLED` of the loaded
  interpreter, checkpoint default), `PM/desktopNativeTest/.../DesktopNativeFreeThreadedBuildTest.kt`,
  `PM/androidDeviceTest/.../AndroidFreeThreadedBuildTest.kt` (ABI flags, stdlib path, the AAR's
  `python.properties`, `Py_GIL_DISABLED` of the loaded interpreter, checkpoint default),
  `PM/artTest/.../AndroidNativeFreeThreadedBuildTest.kt`, `PM/iosSimulatorArm64Test/.../IosFreeThreadedBuildTest.kt`,
  `PM/wasmJsTest/.../WasmFreeThreadedBuildTest.kt` (ABI flags, `Py_GIL_DISABLED` of the loaded
  interpreter, `sys._is_gil_enabled()`),
  `PM/commonTest/.../VersionsTest.kt`; the release after initialisation is tested by `GilReleaseTest` /
  `GilReleaseNativeTest` (see C-4).
- **T-1a** On desktop, Python may be entered from a JVM virtual thread (#161 option B, user decision):
  the outermost `withGIL` runs pinned to its OS carrier from `PyGILState_Ensure` to `Release`, so a
  virtual thread that parks inside the scope (sleep, lock, blocking I/O) stays on the OS thread that
  holds the thread state. The pin is a native frame (the block runs as the comparator of C's `bsearch`
  over one element, an FFM upcall); its result or exception is passed through. `withGIL`'s and
  `Python3.withPython`'s blocks are therefore `crossinline` (no non-local `return` from them).
  Platform threads, Android, native and wasm run the block directly. A pinned virtual thread holds its
  carrier while it waits inside the scope, as any pinned virtual thread does. `Status: implemented`,
  `PM/desktopTest/.../VirtualThreadGILTest.kt` (without the pin the JVM aborts in `PyGILState_Release`).
- **T-2** The desktop build acquires python-build-standalone's free-threaded asset
  (`...-freethreaded-install_only_stripped`), unpacks it under `<target>-freethreaded`, links desktop
  Kotlin/Native against `libpython3.15t`, and the Gradle plugin stages a free-threaded `PYTHONHOME` by
  default (`pythonBindings.pythonFreeThreaded` defaults to `true`). `Status: implemented` on macOS, Linux
  and Windows (`ci.yml` run 52159109192, 2026-12-27: `desktop.yml` "Desktop Tests (macos-latest)",
  "(ubuntu-latest)" and "(windows-latest)" ran `:python-multiplatform:desktopTest` on 3.15t green, and so did
  the Kotlin/Native desktop tests on Linux x86_64 and Windows x86_64; the first Linux and Windows runs had
  failed, #551, fixed by #552). `GP/PythonHomeStagingTest.kt`,
  `PM/desktopTest/.../FreeThreadedGCGateTest.kt`, `PM/desktopTest/.../DesktopFreeThreadedBuildTest.kt`.
  `Py_LIMITED_API` is not defined, so `abi3t` is not a blocker.
  The library's Android and iOS builds (#328 step 2) acquire the project's own free-threaded archives
  from the GitHub release `cpython-<version>t-mobile` (#163, `build-ft-mobile.yml`), each verified against
  its SHA-256 in `python-checksums.properties` (`android-aarch64-<version>-freethreaded`,
  `android-x86_64-<version>-freethreaded`, `ios-<version>-freethreaded`; the release's `SHA256SUMS` agrees)
  and against its own headers (`PY_VERSION`, and `Py_GIL_DISABLED 1` in every `pyconfig` header).
  Android unpacks under `android-<arch>-freethreaded/`, links androidNative against `-lpython3.15t`
  (`include/python3.15t`), names its JNI library `libmultiplatform_python3.15t.so` and packages
  `libpython3.15t.so` and the stdlib (L-5) into the AAR for arm64-v8a and x86_64; iOS
  compiles and links against the 3.15t `Python.xcframework` and gives the simulator test binary
  `lib/python3.15t/`. python.org's and BeeWare's GIL mobile archives are no longer acquired.
  `Status: implemented` for Android (x86_64 emulator) and iOS (simulator), CI run 44889681538 (see T-1),
  observed again in batch run 45973628546 (2026-11-27: the x86_64 emulator ran 610 instrumented tests,
  0 failed, `AndroidFreeThreadedBuildTest` among them; the iOS simulator ran 579 library tests, 0 failed,
  `IosFreeThreadedBuildTest` among them); arm64-v8a and androidNative are compiled and packaged but not
  run on a device in CI.
- **T-2a** Free-threaded CPython on mobile through the Gradle plugin (#328 step 1; owner decision #158 of
  2026-10-04, "Free-threaded is the default and the only build", baseline 3.15t; leader decision of
  2026-11-13 on #328: no opt-in `pythonBindings.ios.freeThreaded` flag, 3.15t is the only build). There
  is no switch and no GIL iOS archive in the plugin. The plugin's iOS consumer wiring (#90, L-11) always
  acquires the project's own free-threaded `Python.xcframework`, `python-<version>t-iOS-XCframework.tar.gz`
  from the GitHub release `cpython-<version>t-mobile` of `thisisthepy/python-multiplatform`, verified
  against the SHA-256 pinned in `python-checksums.properties` under `ios-<version>-freethreaded` and baked
  into the plugin at plugin build time (a missing pin fails the plugin build, a mismatch fails
  `downloadPython_ios`). Every per-slice prefix holds `lib/python<X.Y>t/`: the shared
  `Python.xcframework/lib/python<X.Y>t/` merged with `<slice>/lib-<arch>/python<X.Y>t/`, with L-11's
  exclusions (so no `libpython<X.Y>t.dylib`), and the staging task fails unless `lib/python<X.Y>t/os.py` is
  staged. The library's own iOS klib is built against the same 3.15t framework (T-2, #328 step 2), so a
  consumer never pairs a GIL klib with a 3.15t framework. Android: the plugin stages nothing for Android
  (libpython and the stdlib travel inside the library's AAR, L-5); the library acquires both Android
  archives itself (T-2). `Status: implemented` (unit tests, `GP/IosConsumerWiringTest.kt` and
  `GP/IosPythonHomeLayoutTest.kt`, and the simulator run of
  `python-multiplatform-gradle-plugin/fixtures/ios-consumer` in `ios.yml` `ios-consumer`, whose probe line also
  checks the staged build is 3.15t (#328): `IOS_CONSUMER_PROBE stdlib=ok ext=ok payload=ok ft=ok` in CI run
  44889681538 and again in batch run 45973628546).
- **T-3** `python-multiplatform` publishes per-target, per-flavour CPython include directories as
  `Provider<Directory>` carrying the extraction task (`cpythonIncludeDirectories` extension; see
  `docs/platforms/python-version-acquisition.md` §7). The default flavour of every accessor is the one
  the library embeds for that target (`CPythonIncludeLayout.embeddedFlavour`: free-threaded on every
  target; agent proposal, not confirmed). Only the embedded flavour is extracted: Android and iOS have no GIL layout, and
  the headers of the GIL build on the desktop are not a goal. `Status: implemented`,
  `GP/CPythonIncludeDirectoriesTest.kt`.
- **T-4** `python-multiplatform` publishes the CPython version it embeds: extension `pythonMultiplatform`,
  Gradle attributes `org.thisisthepy.python.version` / `org.thisisthepy.python.free-threaded` on every
  consumable `*Elements` configuration, and the resource `META-INF/python-multiplatform/python.properties`
  in the jar and AAR (see `docs/platforms/python-version-acquisition.md` "Published version"),
  `GP/EmbeddedPythonVersionTest.kt`. Per T-1 the free-threaded claim is per variant: `true` on the
  desktop, `macosArm64`, `linuxX64`, Android, androidNative and iOS variants and in the jar's and the
  AAR's resources, `false` on the wasm variants, absent on shared metadata variants; the extension
  carries the free-threaded value (the metadata and extension rules are agent proposals, not
  confirmed). `Status: partial`, `GP/EmbeddedPythonVersionTest.kt`
  (`freeThreadedIsDecidedPerVariant`), `PM/desktopTest/.../PublishedPythonVersionResourceTest.kt`,
  `PM/androidDeviceTest/.../AndroidFreeThreadedBuildTest.kt` (`theAarSaysItIsFreeThreaded`, run on
  the x86_64 emulator in CI run 44889681538 and batch run 45973628546).
- **T-5** Every acquired CPython reports the pinned version: `PY_VERSION` in each target's `patchlevel.h`
  equals `pythonVersion`, and a `downloadPython_*` task fails the build, naming the target and both
  versions, when it does not (issue #47: iOS shipped 3.14.6 under `pythonVersion=3.14.7`). The iOS
  extraction is stamped with its lock key so bumping the pinned archive discards the old tree.
  `Status: implemented`, `GP/AcquiredHeaderVersionTest.kt` (the real-tree case needs the trees from
  `downloadAllPythonBuilds`; it skips when nothing was acquired).
- **T-6** One published version for the library, the KSP processor, the Compose host and the Gradle
  plugin (#70): `$pythonVersion-$libraryVersionSuffix`, or `$pythonVersion` alone when the suffix is
  empty. The version names the CPython the library embeds. Owner decision (2026-11-21, asked through
  the leader, answer "3.15.0 (추천)"): the stable release is plain `3.15.0`; the path is `3.15.0-alpha03`
  (first Maven Central upload, #377), then `3.15.0`; the planned `3.15.0-rc1` step was skipped
  (leader, 2026-12-11); a library-only follow-up on the
  same CPython is `3.15.0-1`, `3.15.0-2` (Maven orders them after `3.15.0`); a CPython patch release
  is `3.15.1`. The release tag is `v` plus that version. `Status: implemented` for the derivation
  (root `build.gradle.kts`, the plugin build, `python-multiplatform/build.gradle.kts`, and the sed
  form `libraryVersionSuffix=(.+)` in `maven-central.yml`, `desktop-release.yml`, `central-bundle.sh`,
  `assemble-desktop-release.sh`), `GP/PublishedVersionTest.kt`. `v3.15.0` is the one release with an empty suffix: it is on GitHub, not on
  Maven Central. The first version meant for Central is `3.15.0-1`.
- **T-7** (#175 step 1) The Kotlin/Wasm module imports CPython's shared memory. Owner decision 2026-11-21, via
  the leader (team report `pmp-binder.md`, "## Owner decision (2026-11-21, via the leader): #175 is back in
  1.0"): "빌드 뒤에 .wasm을 고치기 >> 이걸로 가자", with the requirements relayed in that note: "the patch
  is a small, tested binary rewrite of the import section only (a unit test on a fixture .wasm, and a check
  that fails the build if the Kotlin output's memory section is not the shape the patch expects, so a Kotlin
  upgrade that changes it is caught instead of silently mis-patched); keep it removable once Kotlin gains an
  option". Kotlin/Wasm emits its memory import `intrinsics.memory` as non-shared with no maximum
  (`WasmCompiledModuleFragment.createAndExportMemory`, checked 2026-11-14), which a shared memory cannot
  satisfy (`LinkError`, #411's probe). So when the CPython runtime it is staged beside has a shared memory,
  the build rewrites that one import of the linked `.wasm` to shared, minimum 0, maximum 65536 pages (the
  wasm32 ceiling, so any runtime maximum fits); every other byte of the import section is copied, every
  other section is copied unchanged, and the section's size is re-encoded (in its original width when it
  fits). The limits grow by 3 bytes, so the module's later byte offsets move by 3 (4 when the size needs
  one more byte), and the generated source map's offsets are moved with them. The check runs on every link whatever the runtime: the build fails unless
  the module has exactly one memory, imported as `intrinsics.memory`, either in Kotlin's shape
  (non-shared, minimum 0, no maximum) or in the rewritten shape; anything else (a defined memory, a second
  memory, other limits, an import section that does not parse) fails with a message saying the rewrite may
  no longer be needed. Applied in two places: the library's own `wasmJsNodeTest` / `wasmJsBrowserTest`
  staging, and a consumer's `wasmJs*Webpack` through the Gradle plugin. Removing it, once Kotlin has an
  option, is deleting `WasmSharedMemoryImport` and its two calls. `Status: implemented` (unit tests on
  hand-assembled modules, `GP/WasmSharedMemoryImportTest.kt`; and the rewrite and its check run on every real
  Kotlin link against the pthreads runtime `wasm.yml` builds, `ci.yml` run 52159109192, job "WasmJS Node +
  browser tests (CPython 3.15t built here)").
- **T-8** (#175) A browser page that is not cross-origin isolated fails at start-up with an explanation,
  when the staged runtime has a shared memory. Owner decision 2026-10-04 on #175: "The runtime checks
  crossOriginIsolated at start and fails with an explanation if it is false." A shared memory needs
  `SharedArrayBuffer`, which a browser grants only to a cross-origin isolated page (COOP `same-origin`
  with COEP `require-corp` or `credentialless`); without the check the Emscripten glue fails later with an
  error that does not name the cause. The staging that writes `cpython-config.mjs` records whether the
  runtime's `python.wasm` has a shared memory (`SHARED_MEMORY`, read from its memory import with
  `WasmSharedMemoryImport.hasSharedMemory`). Before the Emscripten factory runs, `cpython.mjs` throws when
  the host is a browser, `SHARED_MEMORY` is true and `globalThis.crossOriginIsolated` is not `true`; the
  message names `crossOriginIsolated`, the two headers and their values, and the service-worker fallback
  for hosts that cannot set headers. Node is never checked (it has no such restriction), and a runtime
  without a shared memory (the GIL build) is never checked, so a page that works today keeps working.
  `Status: implemented` on wasmJs (`WasmCrossOriginIsolationTest` covers the decision and that `SHARED_MEMORY`
  matches the staged runtime; the browser suite ran on a cross-origin isolated page with that runtime, `ci.yml` run
  52159109192; a page that is not isolated is decided by the same function, not loaded in a real browser). Generating the headers and the
  service-worker fallback is toolchain's part of the same decision.

## 8. Measurement

- **X-1** Measurement tests record the cost of FFI calls, upcalls, string marshalling and generated
  proxies per platform; `docs/investigations/cost-table.md` is rendered from them.
  `Status: implemented` as instrumentation (`PM/commonTest/.../BenchmarkTest.kt`,
  `UpcallOverheadTest.kt`, `GeneratedProxyCostTest.kt`, `PM/desktopTest/.../DesktopOverheadBenchmark.kt`,
  `PM/androidDeviceTest/.../JniOverheadBenchmark.kt`, `PM/wasmJsTest/.../WasmMarshallingOverheadTest.kt`).
  These record numbers; they assert no thresholds. One is `@Ignore`d
  (`DesktopOverheadBenchmark.stringMarshallingShareOfARealisticCall`, aborts after 200k calls).

## 9. Planned

- **N-1** Sub-interpreter-free parallelism on free-threaded CPython on every platform (3.15t only on
  desktop since #158, on Android, androidNative and iOS since #328, and on wasm since #175 (#542); run on
  the x86_64 emulator and the iOS simulator, not on an arm64-v8a device or through androidNative's
  `artTest`; see T-1, T-2 and ROADMAP §9). `Status: partial`.
- **N-2** Compose through Python on Android, iOS and wasm. `Status: planned`.
- **N-3** Binding Kotlin/Native klib declarations at run time (B-2). `Status: planned`.
- **N-4** Linux and Windows desktop runs in CI (P-2). `Status: implemented`, `desktop.yml` (`ci.yml` run 52159109192).
- **N-5** Native-image upcall verification as an automated test (U-6). `Status: implemented` on macOS, `notebookE2eNativeRun`
  (20 of 20 scenarios in a native image, `desktop.yml` job "Notebook E2E in a native image (macOS)", `ci.yml` run 52159109192).
- **N-6** Compose state created and written from Python through the binder:
  `androidx.compose.runtime.mutableStateOf(x)` callable, and `.value` of the returned `MutableState`
  readable and writable on its proxy. Implemented by #38 (B-1, U-10); B-8's test now writes its root
  through `state.value = root` and the KSP-bound stand-in is gone. `Status: implemented`.
- **N-7** TypedPython soundness gate (INTENT §1.4; `docs/design/typedpython.md` §4.2): checking a set of
  user Python files reports every Pyrefly type error, the Any-leak kinds (`implicit-any-parameter`,
  `unannotated-return`, `unknown-variable-type`, `no-any-return-implicit`, `no-any-return-explicit`,
  `explicit-any`) and any user-code expression of type `Any` outside `cast()` (`any-flow`) as errors;
  except a `return` of exactly one `x ** y` of ints or floats from a function declared to return that numeric
  type (#681: typeshed types it `Any`, the compiled function checks the result at run time);
  the forbidden list (`eval`/`exec`, computed-name `getattr`/`setattr`/`delattr`, patching an imported
  module or a module-level class, rebinding an unannotated name to a different type, and a list/set/dict
  display whose inferred element type is a union) as warnings in `checked` mode and errors in
  `compiled` mode. Nothing
  inside dependencies is reported. `python -m typedpython check` exits 0 / 1 / 2 for clean / errors /
  tool failure. `Status: implemented`, asserted by `python-multiplatform-ksp/src/test/python/`. It runs in
  every consumer build: `python-multiplatform-ksp` publishes the gate as `typedpython-gate@zip` (#212) and
  toolchain's `typedpythonCheck` installs it with pinned hashes before each `buildPython` (toolchain #91;
  #20). Rebinding and mixed containers are found by a second Pyrefly pass over a
  probed copy (design §6.1), which runs only when a file has a name assigned twice or a container
  display; `for` targets and comprehension variables are not probed.
- **N-7b** The type gate also runs when a module is imported in development mode (maintainer decision
  2026-10-04, agent-first): in a notebook cell, a hot reload or a debug run, importing a project module
  first checks it with the N-7 gate, and a type error stops the import with the gate's diagnostics before
  any of the module's code runs. Release builds rely on the build gate (#20) and skip it. Results are cached
  by file content, so an unchanged module is not checked again. There are no per-call runtime type checks:
  compiled and interpreted code behave exactly as CPython does (N-8). Form: `typedpython.importgate.install(source_roots)`
  puts a meta path finder first on `sys.meta_path` (`uninstall()` removes it; `install_from_env()` installs it
  when `TYPEDPYTHON_IMPORT_GATE` lists source roots). Only modules whose source file lies under a root are
  checked; the stdlib and dependencies never are. A gate error raises `ImportGateError` (an `ImportError`
  with `.diagnostics`) before the module runs. Results are cached in memory by file content hash, failures
  included. `Status: implemented`, `python-multiplatform-ksp/src/test/python/test_importgate.py`.
- **N-8** TypedPython compilation to C (INTENT §1.4; design §4.3; #41). `@compiled` (a builtin name, no
  import, #42) is the only mark for functions (the first-line module pragma was removed, #353); the compiler lowers them
  through the typed IR (`typedpython/ir.py`) to C against the CPython C API and builds an extension with
  the platform C compiler. Compiled functions return what CPython returns (IR contract: checked i64
  with deopt to the interpreted function, Python floor division/modulo, exact int/float comparison,
  CPython's exception types and messages; tracebacks are the one accepted difference). Call cycles
  (direct and mutual recursion) are compiled: every compiled function counts its frame (`tp_enter_call` /
  `tp_leave_call`, added to the Python frame depth and compared with `sys.getrecursionlimit()`), so recursion
  past the limit raises `RecursionError('maximum recursion depth exceeded')` where CPython does, and a C-stack
  guard keeps the process alive at any limit (#57). The depth check holds a strong reference only to the
  Python frame below the outermost compiled call (which outlives it), never to a callback's frame, so no
  frame's locals outlive its return (#125; a continuation's frame on the #426 exit path is held until the
  compiled frame's epilogue right after the continuation returns, with no Python code in between). **Known difference** (#125, recorded with the leader's OK of
  2026-11-21, not owner-confirmed): a pure-Python frame running above compiled frames (a callback, or code
  it calls) is checked by the interpreter's own counter, which does not count the compiled frames below
  it, so a recursion of Python frames from a callback reaches `RecursionError` up to that many frames later
  than in the interpreter. CPython 3.15 has no public API that adds frames to the interpreter's counter
  (`py_recursion_remaining` is a private field of the thread state), so this cannot be fixed with the
  public API only. Compiled loops check the eval breaker so signals
  (`KeyboardInterrupt`), pending calls and GIL hand-off reach Python during long compiled work (#141): a
  `while` loop counts down once per iteration; a `for ... in range(...)` loop, whose trip count is known,
  runs in chunks of `TP_POLL_INTERVAL` iterations and polls once per chunk (#206), with `break`,
  `continue` and `return` meaning exactly what they mean without chunking (trip counts just below, at and
  above a multiple of the interval, negative steps, empty ranges and ranges spanning the i64 limits all
  behave as CPython's `range`). A function holding an array copy-in or entry-globals snapshot polls too (#152, option (i)): at the top of a loop iteration, once per `TP_POLL_INTERVAL`, it writes its copied lists back (CPython's own stores would already be visible there), ends their critical sections, polls, takes the critical sections again, copies the lists in again and re-checks the entry guards (list lengths, exact element types, entry globals). Unchanged: it continues compiled, which is an execution CPython can produce, since every list operation of another thread now falls before or after this point. Changed: it leaves for the interpreter at that point (an OSR-style exit) and does not deopt or raise: a continuation function generated from the function's own source, holding the rest of the function from that loop iteration (the innermost loop from its current index; each enclosing loop's remaining body, then its remaining iterations; then the statements after), receives every live local (a native value as its Python object, a local array as a new list) and each enclosing `range`'s already evaluated bounds, and the compiled call returns what it returns or raises what it raises. The continuation keeps the original file, line numbers and function name, so a traceback reads as the interpreted function's.
  List parameters (#159, #255): a function with one or two holds the lists' critical section from its copy-in to its write-back, so every list operation of another thread that takes the list's lock falls before or after the call (or a poll above): `list(a)`, slicing, comparison, `a + b`, a store, another compiled call's copy-in. Element reads that take no lock (`a[i]`, iteration, `sum`, `in`, `PyList_GetItemRef`) are not held off: on a free-threaded build every store into a list parameter is therefore written into the list at once, in program order (`tp_*_array_st`; a parallel region's stores after its join, in the body's order), so such a reader sees the states the interpreter's one-by-one stores pass through (#391; design 4.3.6 사). With a GIL the stores are written back at exit. Entry globals and later shared reads (#414, design 4.3.6 아; agent proposal, not confirmed): an entry global is read once at entry (a callee's at the Call), the interpreter reads it at every use, so another thread that rebinds it and then writes state the function reads later (a callee's entry global, an object field, a list element read without a copy, a class or object global, another entry global used first) could make the function combine the old value with the newer state, which no interleaving produces. A pure function whose call tree reads more than one entry-global name, or one name and any other shared state (a `Global`, `IsExact`, `New`, `CheckMethod`, `FieldGet`, an element or length of a list read element by element), and that holds no list copy, therefore runs under the dict-watcher epoch: its wrapper reads the epoch and its own entry globals in the module dict's critical section (`tp_eg_snapshot`, module dict only; a name that is not a module global, or a module without a free dict-watcher id, runs the call interpreted), every entry-global name of the tree is watched, a callee's entry global is read from the module dict only, and before it returns a result or raises, the epoch must be unchanged; changed, the exception (if any) is discarded and the call runs interpreted. The polls inside the call run the eval breaker as anywhere else (signal handlers, pending calls, stop-the-world requests; leader decision 2026-11-15: postponing them until the call returns changes Python's behaviour and is not accepted) and then compare the epoch with the snapshot's: a move redoes the call interpreted at once, so a loop whose exit depends on a global that a handler or another thread rebinds ends as it does interpreted; an exception the breaker raised (a handler's KeyboardInterrupt) propagates even when the epoch moved, since the interpreter could raise it at that point. A function with an entry global inside such a call tree runs under the epoch itself, so it polls there too. Agent proposal, not owner-confirmed: these means (the published tree epoch, the poll flag, #414). This is valid because the watcher moves the epoch under the dict's lock before each store, so an unchanged epoch means no watched global changed from the snapshot to the end: every interpreted read of one at its own place sees the snapshot's value, every other read happened at its own place in program order (what a handler stored is read after the poll that ran it, as the interpreter would after the bytecode where it ran), and the function has no effect, so discarding its result or its own computation's exception and redoing the call interpreted is an execution CPython can produce; a handler that already ran is not run again, which is the execution where it ran before the call's first bytecode. Comparing the values at the end would not be enough (another thread's `G = 2; x = 2; y = 7; G = 1`). An impure caller (no entry global of its own) of such a function does the same around that Call, and on a change redoes the callee interpreted. One entry-global name and no other shared read needs nothing: every read can be placed at the instant the value was read. A function that holds one or two list copies, or has an effect, cannot redo: its entry globals and covered callee globals are read at one instant (the snapshot validated after the copy-in, or one `tp_eg_snapshot` for two or more), and no other shared read may occur in its call tree after entry (`verify/entry-global-order`, also cgen CGenError): with lists every other one is already refused (`verify/array-wait`, `verify/array-open`), and an impure function holding only buffers that would read one stays interpreted. A function with an effect and three or more lists has no entry global and reads globals at their use (above). Element reads of `array.array` / numpy buffers are not ordered by CPython itself and are outside this rule. Nothing inside that window waits for another lock (#390): a wait detaches the thread and CPython then releases the section, so another thread's list write could be overwritten by the write-back. The function's entry globals are therefore read before the lists are locked, in the module dict's critical section together with the dict-watcher epoch, and the epoch must be unchanged after the copy-in (else the call runs interpreted; a module without a free dict-watcher id always does); a poll re-reads them the same way. A function holding lists whose call tree reads an object global, tests `type(x) is C`, checks a compiled method or calls a function with an entry global the caller does not hold itself stays interpreted (`verify/array-wait`). Agent proposal, not confirmed: this read order and the refusals (#390). A Call inside that window whose callee reports a deopt (an i64 overflow, a class check, tracing started) does not run the interpreted callee inside the window (#390 item 5): an interpreted frame can detach (eval breaker, stop-the-world, a lock wait) or hand the GIL over while the copy is live. The function leaves instead through a statement exit, the OSR-style exit generalised to the start of a statement: it writes its lists back (with a GIL the dirty elements, before the section ends and before any Python code runs; free-threaded builds have already written every store through), ends their critical section, and calls a continuation that re-executes, interpreted, the statement holding the Call from its start (an `if` or `while` statement re-evaluates its test, a `for` statement its `range` bounds), then the rest of the function as the loop exit does; the callee's own deopt is then counted by its own wrapper, outside any window. This is valid because nothing that statement did before the Call is observable: in a function holding lists every callee is pure (anything else is refused as user code), so the only nodes evaluated before the Call are reads and pure computations, whose results are discarded, and a store of the statement (`out[i] = f(x)`, `a[i] += f(x)`) happens after the Call in CPython's evaluation order; the re-executed reads see the lists at a later instant, an interleaving. A function holding one or two lists that has an effect and a Call stays interpreted (`verify/array-wait`) unless every such Call has a statement exit: the function has OSR-style exits at all (no parallel loop, no loop without a continuation, every live local mappable), the statement has a continuation, and, of the IR the front end lowered from that statement, nothing before the Call is a store or an assignment of a source-level local the continuation receives. Free-threaded and GIL builds take the same path. A function holding a snapshot but no list copy (entry globals only, buffers only) keeps the redo in place. Agent proposal, not confirmed: the statement exit and this refusal (#390 item 5, design 4.3.6). A function with three or more list parameters (`ir.direct_lists`) does not copy them in and takes no lock (CPython's critical sections lock one or two objects; no other lock is used, leader decision 2026-11-13): each `a[i]` is one `PyList_GetItemRef`, the interpreter's own read, in program order, a negative index counting from the length at that read, `len(a)` the length at that point. In a pure one an element of another type deopts (the call runs interpreted, nothing having happened). Such a function has no entry global, no buffer parameter, no `a[:]` of a list parameter and no parallel loop (`verify/array-direct`). A function with an effect and three or more (`ir.direct_writer`, #255 (d2)) is compiled the same way, extended to stores: each `a[i] = v` is one `PyList_SetItem` of a new float or int at once, in program order, its index normalised against the length at that store (out of range: `IndexError("list assignment index out of range")`); `a[i] op= e` reads, computes and stores with the index evaluated once, as the interpreter does, so every interleaving of other threads' operations between these reads and stores is one CPython can produce, and the same list passed twice needs no guard. A module global of a scalar type it reads is read at each use, at its place in evaluation order (the module dict, then builtins, as LOAD_GLOBAL), and unboxed; it has no entry global. Nothing deopts the call after entry: an element read that finds an element of another type (or an int outside i64), a global that is missing or of another type, and a Call whose callee reports a deopt each leave through the statement exit of the statement being executed: its continuation re-executes that statement, interpreted, from its start, then the rest of the function. This is valid by the per-statement rule, enforced by the verifier (`verify/array-direct`) and again by cgen (CGenError): in each source statement every node that can leave (an element read of a list parameter, an Unbox, a Call) is evaluated before the statement's first effect (a list store) and before any assignment of a local its continuation receives, so what the statement did before it left is reads and pure computation only, whose results are discarded (the re-executed reads are a later interleaving). For an assignment, an augmented assignment, a subscript store, a return, an expression statement, an `if` / `while` test and `for` bounds this holds by construction: the store or the binding is the last thing CPython does in the statement. Calls only of pure callees with no entry global in their call tree; every statement holding such a node needs a statement exit (`resume.exit_problem`), else the function stays interpreted. Errors the interpreter raises at an operation (IndexError of a read or store, ZeroDivisionError, a math domain error) are raised there, after the earlier stores. The eval breaker is polled as in a function without lists. Agent proposal, not confirmed: this path and its rule (#255 (d2), design 4.3.6). nbody: `energy`, `advance` and `offset_momentum` compile this way.
  **Floating-point exactness and `@compiled(fastmath=True)` (#153, #332, owner decision 2026-10-25):**
  by default (`fastmath=False`), floating-point compilation is bit-identical to CPython (`#pragma STDC
  FP_CONTRACT OFF` in the generated C, `-ffp-contract=off -fno-fast-math` on GCC/Clang, `/fp:precise`
  on MSVC). A module-level function marked `@compiled(fastmath=True)` opts into floating-point
  reassociation and FMA contraction for that function only (never on by default, never applied to an
  unmarked function or another function in the same module, and never inlined into a non-fastmath
  caller without fastmath): **this is the one path in TypedPython that is explicitly NOT
  CPython-identical** (a sum or fused multiply-add in a `@compiled(fastmath=True)` function may round
  differently from the interpreter so float reductions and FMA loops can vectorise).
  No compiler goes beyond reassociation and FMA contraction (#368). Clang uses
  `#pragma clang fp reassociate(on) contract(fast)`, GCC
  `optimize("associative-math,no-signed-zeros,no-trapping-math,fp-contract=fast")` (the two extra
  options are what associative-math needs to take effect), MSVC `fp_contract(on)` only: cl.exe has no
  reassociation-only switch, and `float_control(precise, off)` (`/fp:fast`) also folds `x != x`
  away, so on MSVC a fastmath function contracts but does not reassociate. None of them assumes finite
  values, so a NaN check (`x != x`, `isnan`) in a fastmath function still works; GCC's `fast-math` is
  not used (`test_pipeline.py`: the macro test, the NaN-check test on the host compiler of every CI OS
  including MSVC on Windows, and the same under a real GCC on Linux CI).
  `Status: implemented` for desktop host builds
  (`test_pipeline.py`, `test_cgen*.py`, `test_recursion.py`, `test_eval_breaker.py`, `test_fast_entry.py`,
  `test_free_threaded.py`; free-threaded 3.15t, #159). Not yet: shipping compiled modules in an app through
  pypackpack (#25), methods of fixed-layout classes (#155). Native ints in impure functions are N-13 (#232).
- **N-9** TypedPython memory safety is proved on the IR before C is generated (#41; maintainer decision
  2026-10-03). Each property, and what happens when it cannot be proved:

  | Property proved on the IR | If not proved |
  |---|---|
  | No local read before assignment on every path | function not compiled; diagnostic names the local |
  | Every node's operand types match; no implicit conversion | not compiled; diagnostic |
  | No deopting node in an impure function | not compiled; diagnostic |
  | Array access in bounds, or a runtime bounds check kept | the check stays (never an unchecked access) |
  | Array parameters only indexed, stored, `len`-ed; no aliasing (entry guard) | not compiled; diagnostic |
  | Integer ops proven safe by the verifier's intervals (constants, `len`, `range` variables, guards such as `if x < e` / `while lo < hi`, joined local assignments, `//` and `%` by constants) | emitted unchecked (a shift/mask for `//`/`%` by a power of two of a non-negative value); the sanitizer CI run builds with `TP_CHECK_PROVEN` and turns a wrong proof into a SystemError (#148) |
  | `array.array[float]` / `array.array[int]` parameters (exact `array.array`, typecode `d` or `q`/`l`, 8-byte items) are read and written in place: the buffer export is held for the call and released on every exit, and every element access is one relaxed atomic 8-byte load or store, so each access is atomic like the interpreter's `a[i]`; no copy-in and no limit on the number of buffers. While the export is held, a resize of that array (`append`, `extend`, `del a[i]`, ... from another thread) raises BufferError, exactly as CPython does for any held export; the compiled call never sees a resize. Concurrent writes from another thread to the same elements are not synchronised: as in CPython, no ordering between the two threads' element accesses is guaranteed, only that each access is whole (no torn element). `memoryview[float]` / `memoryview[int]` parameters (#149: exact `memoryview`, 1-D, C-contiguous, format `d` or `q`/`l`, 8-byte aligned, writable when stored to; any exporter: an `array.array`, a numpy array, a `bytearray` cast with `.cast('d')`) take the same path with array.array's element semantics (an element is a Python float / int); the export is taken on the memoryview, so while the call runs `release()` on it raises BufferError, as CPython does for an exported view. An out-of-range index raises memoryview's `IndexError("index out of bounds on dimension 1")`. A released, read-only (when stored to), non-contiguous, multi-dimensional or other-format view deopts: the interpreter raises or runs it. numpy arrays: see the next row | anything else: object path |
  | numpy `npt.NDArray[np.float64]` / `NDArray[np.int64]` parameters (exact `numpy.ndarray`, 1-D, C-contiguous, native byte order, writable when stored to) take the same buffer path (#220, step 1) when the function accesses the array purely by element (`x[i]`, `len(x)`); a function that uses it as a whole object (`np.sum(x)`, `x.T`, passing `x` on, a slice) compiles as before with the parameter an opaque object. `NDArray[np.bool_]` (#261) is the same path with 1-byte items (buffer format `?`; a `uint8` or other array deopts): an element read is a native bool, boxed as `np.bool` when it escapes; a store compiles only for a bool value (`x[i] = v`, `v: bool`), because numpy converts an int or float by truthiness and that function stays interpreted. Other dtypes are opaque objects. Results follow the interpreter: a value derived from an element is a numpy scalar there, so it is boxed as `np.float64` / `np.int64` / `np.bool` when it escapes (return, `Box`), decided per value at run time by a taint flag; a local that is live at a poll exit or a statement exit (N-8) is handed to the interpreted continuation as that numpy scalar too, from the same flag, and a function whose flag could not follow the value (a name ending in `__np`, which the flags use) stays interpreted (#426; leader decision 2026-11-15, not owner-confirmed: `__np` is a reserved name suffix in a function with a numpy buffer parameter); a `for ... in range` variable that is also assigned a value derived from an element compiles, its flag reset at each iteration's binding (the loop binds an int; a loop that runs zero times leaves the earlier value and flag), so a Box and an exit see the interpreter's type (#428; agent proposal, not owner-confirmed); a function declared `-> float` / `int` / `bool` that holds a numpy array returns the interpreter's object. `float(v)` of such a value is a plain float. An out-of-range index raises numpy's `IndexError("index i is out of bounds for axis 0 with size n")`. Arithmetic on a value derived from an element follows numpy's scalar semantics (#220, step 2): float `/`, `//`, `%` never raise ZeroDivisionError (inf / nan, with numpy's result bits and sign rules, `//` and `%` as numpy's `divmod`), int64 `//` and `%` by zero give 0, int64 `/` converts both operands to double. numpy's RuntimeWarning (category and text exactly as numpy's, e.g. `overflow encountered in scalar add`, `divide by zero encountered in scalar divide`, `invalid value encountered in scalar floor_divide`) is emitted once per flagged operation, with the source file and line of the operation. A pure function does not emit it itself: on any floating-point exception (overflow, invalid, divide by zero) or int64 wrap or division by zero it deopts, so the interpreter emits it; an impure function cannot deopt after an effect, so the compiled code emits the warning (`PyErr_WarnExplicitObject`, honouring `warnings` filters and the module's `__warningregistry__`). Float `+ - * / // %` on such values is compiled in both kinds of function, including a store of the result into the array (`x[i] -= d * m`); int64 `/ // %` is compiled in a pure function only. Int64 `+ - *` and `// %` of an element in an impure function (a native INT would have to be a numpy scalar) stay on the object path | anything else: object path |
  | A function holding an array parameter runs no user code: closed, and no slot read or `C(args)` whose slow path runs user code, in its whole call tree (#203) | not compiled; diagnostic |
  | More than two list parameters are read and stored element by element: no entry global, no buffer parameter, no CopyArray of a list parameter, no parallel loop, no proven (unchecked) index into them; with an effect, in each source statement every node that can leave (element read, Unbox, Call) comes before the first store and before any assignment of a received local, Calls only of pure callees without entry globals in their call tree, and every such statement has a statement exit (#255; (d2) agent proposal, not confirmed) | not compiled; diagnostic (`verify/structure`, `verify/array-direct`) |
  | OBJ references follow one ownership rule; no IR form for free, borrowed alias or NULL read | not compiled; diagnostic |
  | Integer overflow checked and promoted (deopt); an op marked `proven` must re-prove its interval fits i64 | not compiled; diagnostic `verify/proven-overflow` |
  | `Call.redo` only from an impure caller to a pure, may-deopt callee returning F64/BOOL/NONE | not compiled; diagnostic `verify/redo` |
  | `entry_globals` only in a closed function (no user code runs); a call of a function with entry globals is a deopt point in its caller unless it is a legal redo or the caller snapshots the same globals | not compiled; diagnostic `verify/entry-global-open` / `verify/deopt-impure` |
  | A function with an entry global that holds list copies or has an effect reads no other shared state after entry anywhere in its call tree (no `Global`, `IsExact`, `New`, `CheckMethod`, `FieldGet`, no callee entry global it does not hold itself); a pure one without lists runs under the dict-watcher epoch instead (N-8, #414; agent proposal, not confirmed) | not compiled; diagnostic `verify/entry-global-order` |

  Generated C reaches memory and `PyObject`s only through the runtime helpers. ASan/UBSan CI,
  differential tests against the interpreter and fuzzing back the proof. `Status: implemented`
  (`verify.py`; `test_verify*.py`, including the mutation fuzzing; the ASan/UBSan CI job, which also
  re-checks every proven op with `TP_CHECK_PROVEN`).
- **N-10** TypedPython incremental compilation (#41; maintainer decision 2026-10-03). The unit is a module.
  Its cache key is the source hash, the interface hashes (typed signatures) of the modules it depends
  on, the compiler version, the target platform and the build flags; a body-only change leaves the
  interface hash unchanged, so dependent modules are not recompiled. C objects are cached per module.
  The Gradle task declares exact inputs and outputs so up-to-date checks and the build cache apply.
  Tests: changing one function body recompiles that module only; an unchanged rebuild spends ~0 s in
  the compile step. `Status: partial`: the per-module cache and its key are implemented in Python
  (`incremental.py`, `pipeline.compile_project`; `test_incremental.py`, `test_pipeline_incremental.py`),
  and the Gradle `emit-c` task with declared inputs and outputs is implemented in
  `python-multiplatform-gradle-plugin` (#25, step 2; `TypedPythonEmitCTask.kt`,
  `TypedPythonEmitCTaskTest.kt`); wiring the resulting `nativeModules` / `notNativeModules` into
  pypackpack's compile slot in the bundler (#25, step 3) remains.
  For that slot, `pipeline.generate_project` caches source to C instead of source to extension (#113):
  one `.c` per compiled module plus the directory of the header-only `tp_runtime.h`; its key is the
  source, the dependency interface hashes and the compiler version (which covers the runtime header),
  with no platform, C compiler or flag in it, because the C depends on none of them. The slot caches
  C to extension itself. Tests (`test_generate_project.py`): an unchanged module is reused with a
  byte-identical `.c`, a fresh cache produces the same bytes, a body change regenerates that module
  only, changing toolchain flags or platform reuses every entry, the C compiler is never run, and the
  emitted `.c` built by `cbuild` behaves as `compile_project`'s extension. `compile_project` keeps
  building in process.
  `python -m typedpython emit-c PATHS... --root DIR --cache DIR --manifest FILE` (#25, step 1) runs
  `generate_project` and writes a JSON manifest that maps one to one onto pypackpack's
  `BundleRequest.nativeModules` (`ExtensionModuleSource`: `moduleName`, `sources`, `includeDirs`,
  `defines`) and `notNativeModules` (`NotNativeModule`: `module`, `kind` `NOT_MARKED` or
  `NOTHING_COMPILED`, `items`). Every developer module given is in exactly one list except a package
  `__init__`, which is in neither; a compiled module's `sources` is its one `.c` and its
  `includeDirs` the runtime header directory; paths are absolute. Exit status 0 (manifest written), 1
  (a gate error; no manifest), 2 (the gate could not run). The C compiler is never run. The format is
  fixed in `docs/design/typedpython.md` §4.3.2a. Tests: `test_emit_c.py`.
  `TypedPythonEmitCTask` in `python-multiplatform-gradle-plugin` (#25, step 2) runs
  `python -m typedpython emit-c` with declared Gradle inputs (`@InputFiles` `sources` with
  `PathSensitivity.RELATIVE` and `@SkipWhenEmpty`, `@Input` `pythonExecutable` and `@Optional @InputFiles`
  `pythonPath` with `PathSensitivity.RELATIVE`) and outputs (`@OutputDirectory` `cacheDirectory` and
  `@OutputFile` `manifestFile`), fails with `GradleException` naming the stderr diagnostics on exit 1 or 2,
  and parses the written v1 manifest into `TypedPythonEmitCManifest` (`nativeModules` mapped to
  `ExtensionModuleSource(moduleName, sources, includeDirs, defines)` and `notNativeModules` mapped to
  `NotNativeModule(module, kind, items)` with `SkippedItem(name, file, line, message)`). Setting
  `pythonBindings.typedPythonSourceDir` registers `emitTypedPythonC` (`TypedPythonEmitCTask`, with
  `typedPythonRootDir` defaulting to `typedPythonSourceDir`, `typedPythonExecutable` defaulting to
  `"python3"`, optional `typedPythonPath`, `cacheDirectory` at `build/typedpython/c-cache` and
  `manifestFile` at `build/typedpython/emit-c-manifest.json`); leaving `typedPythonSourceDir` unset
  registers no task. Tests: `TypedPythonEmitCTaskTest.kt`, `TypedPythonKotlinCallTest.kt`.
- **N-11** TypedPython fixed-layout classes (M2b, 2026-11-21; design §4.3.3). A class compiles to fixed
  field access only when its layout is fixed **in CPython too**: it declares `__slots__` listing exactly
  its annotated instance fields, has no base but `object`, no metaclass, no decorator but `@compiled`,
  and (gate, compiled mode) nothing in the project subclasses it or assigns its class attributes. The
  compiler never adds `__slots__` itself, that would change what CPython does (`__dict__`, `vars()`,
  adding attributes). What is compiled, keeping CPython's results:
  - field reads/writes on a value guarded `type(x) is C` go straight to the slot (the member descriptor's
    offset, captured and checked at module init); an unset slot raises CPython's AttributeError; values
    are objects (no unboxing of fields in impure code);
  - a slot read is not an effect (no user code runs: the attribute is a member descriptor, checked at
    init, and the exact-type guard rules out subclasses), so a function that only reads fields can stay pure;
  - `C(args)` whose `__init__` only assigns each slot once from its parameters is lowered to allocate and
    fill the slots directly (the same observable result as running that `__init__`); any other `__init__`
    is called as an object;
  - methods compile like functions with `self` guarded `type(self) is C`; anything else on the class stays
    interpreted;
  - a function that writes a slot is never "closed" (no `entry_globals` snapshot): overwriting a slot can
    drop the last reference to the old value, and its `__del__` is user code that can rebind globals. This
    is stricter than the IR contract requires, on purpose;
  - a change after init keeps CPython's results: every slot access checks `type(x) is C` and the
    class's `tp_version_tag` against the one captured at init (a tag is never reused; 0 never matches),
    and every `C(args)` checks that the module global still is the captured class (a module-dict
    watcher, or a dict lookup per call when no watcher id is free). On a mismatch an impure function
    takes the generic path (`getattr`/`setattr`/calling the current global) and a pure one deopts.
    A class that defines `__getattr__`, `__getattribute__`, `__setattr__` or `__delattr__` is not
    compiled.
  A class outside these rules stays interpreted with a reason. Plain instance methods of such a class
  compile too (#155): `self` is guarded `type(self) is C` like a `Param.cls` parameter, so a subclass
  instance or a foreign `self` runs the original function; the class dict holds a descriptor whose
  bound method behaves like a function's, and a compiled method calling a method of a compiled class is
  a direct C call under the same per-access class checks. Decorated methods (static, class, property),
  dunders and methods that use `super` stay interpreted with a reason.
  `Status: implemented (module-level functions and plain instance methods)`.
- **N-12** TypedPython object cost: virtual objects, refcount elision, region allocation (design §4.3.4).
  Every execution of compiled code must be indistinguishable from some valid CPython execution. An object
  of an N-11 class without `__del__` and without a `__weakref__` slot may live as a C struct (a virtual
  object) and is turned into a real object (materialised) just before any observation point:
  - leaving the function, or being stored into a global, a container or a real object's field;
  - being passed to unknown code, or reaching `id()` or the default `hash`/`repr`;
  - **any call into unknown code while it is alive**, because `gc.get_objects()` and `tracemalloc` see it
    without being passed it. At such a call every live virtual object is materialised, in allocation order.
  `is`, `type()` and `isinstance` on virtual objects are decided statically. An increment/decrement pair is
  elided only when another owned reference keeps the object alive throughout and no unknown code runs in
  between, so every refcount that can be observed is exact. **On free-threaded 3.15t (no GIL), the only build (#158), no real object is thread-local** (#143 step 2,
  #193, decision D5 revisited 2026-10-25): even an object the function has just allocated and never passed
  anywhere is reachable from another thread through `gc.get_objects()` or `gc.get_referrers()`, which can
  replace its fields and free the old value between a borrowed read and its use. So every field read of a
  real object takes a strong reference (`PyMember_GetOne`) and no increment/decrement pair on a real object
  is elided; borrowed reads and pair elision apply only to N-12a virtual objects, which have no object a
  collector can find. There is no separate GIL-build path. A field read takes a real reference, or reads inside CPython's per-object critical section (`Py_BEGIN_CRITICAL_SECTION`) when a
  sequence of reads must be consistent. A free-threaded stress test (one thread reading a field, another
  replacing it) under ASan/TSan is part of N-12's tests. A second one has a thread find a function's freshly allocated object through `gc.get_objects()` and replace its field while the function reads it; a borrowed-read mutant of the field read must fail it. Virtual objects whose count is unbounded live in
  a region tied to one activation (the innermost scope that bounds their lifetime) and are freed together;
  real objects are never placed in a region. A failed region allocation raises `MemoryError` where CPython
  would. The verifier proves non-escape, materialisation before every observation point, a keeping
  reference for every elided pair, and region lifetimes; anything unproved compiles as N-11. Differential
  tests include `id`, `gc.get_objects` count and order, `gc.get_referrers`, `sys.getrefcount`,
  `tracemalloc`, `is` between virtual and real objects, and `MemoryError` during construction.
  **Outside the identity: when the cyclic garbage collector runs** (user decision, 2026-10-04). Not
  allocating changes when collections are scheduled, and so when finalisers, weakref callbacks and
  `gc.callbacks` of *unrelated* cyclic garbage run. The language reference leaves this to the
  implementation ("An implementation is allowed to postpone garbage collection or omit it
  altogether", Data model §3.1), and CPython itself changed it in 3.14 (incremental GC). Everything
  else above stays exact. `Status: N-12a, N-12b's first step and N-12c's steps 1, 2 and 3 implemented (below); the rest planned (design)`.
  **N-12a (first step, #143): function-local virtual objects by scalar replacement.** In a `pure` function
  whose every node is one of Const, Local, scalar BinOp/UnaryOp/Compare/And/Or, ToFloat, ToInt, Box,
  Unbox, MathCall, Len, Index, NewArray, CopyArray, Is, IsExact, CheckExact, FieldGet, New (so no call,
  no global or attribute read, no user code at all), an OBJ local whose every assignment is `New(C, ...)`
  of one N-11 class, whose New arguments are `Box` of a scalar, a `str`/`None` Const or an OBJ parameter,
  and whose every read is the object of a `FieldGet` of C, is virtual: no object is allocated and its
  fields live in C locals. The class guard of `New` is kept (a changed class is a deopt, as before).
  Because the function has no unknown code, nothing can observe a virtual object (`id`, `gc`,
  `tracemalloc`, `getrefcount`) before it dies; a field read returns the very object that was stored,
  so `is` on field values is unchanged. The verifier recomputes the set (`Function.virtual`, never
  trusted from the front end; a forged entry is `verify/virtual-escape`); anything else compiles as
  N-11. **Known difference:** an object whose allocation was removed raises no `MemoryError` where
  CPython's allocation would (same nature as escape analysis in PyPy). Impure functions, `FieldSet` on a
  virtual object, escape with materialisation, borrowed reads and regions are not part of N-12a.
  **N-12b (#268): regions for unbounded virtual objects.** `Status: first step implemented` (design:
  `docs/design/typedpython-regions.md`; tests: `test_regions.py`). N-12a
  cannot hold an unbounded number of objects (a tree built by recursion). In a **pure** compiled host,
  objects of a region class that are built by compiled producers and consumed by compiled consumers live
  as C structs in a bump region owned by one statement of that host; no PyObject exists for them, so no
  other thread, `gc.get_objects()`, `gc.get_referrers()` or `tracemalloc` can find one. Real objects are
  never placed in a region (N-12), so a tree that escapes (returned, stored, passed to unknown code, kept
  in a global or container, interpreted caller) is built by the ordinary N-11 entry as before. Facts the
  verifier recomputes (never trusted from the front end; a forged entry is `verify/region-escape`):
  - a **region class** is an N-11 class without `__del__` and `__weakref__`, no `FieldSet` anywhere in the
    project, whose every `New` argument is a scalar `Box`, a `None` Const or a value of a region class
    (fields are scalars, `None` and region pointers only; no other object reference is ever stored, so
    freeing the region runs no user code and needs no refcount; a field that mixes kinds, or points to two
    classes, is not a region class);
  - a **producer** is a pure function returning a region class whose every `Return` is a `New` or a
    `Call` of a producer; a **consumer** is a pure function with a region-class parameter that returns a
    scalar, reads that parameter only through `FieldGet`, `Is None`, and passes it or its fields only to
    consumers; both use no node outside `_REGION_OK` (the `_VIRTUAL_OK` set plus `Call` of a pure
    compiled function and `Return`, no unknown code);
  - a **host** is a pure function (only pure functions host a region) in which a producer `Call` result is used only as the region argument
    of consumer `Call`s in the same statement (`check(make(d))`; the local form
    `t = make(d); ... check(t)` is N-12c step 1), and the statement's value is a scalar. The region is
    opened at the producer call and freed when the statement ends, on every exit (return, exception, deopt).
  A producer and a consumer get a second, internal entry that takes the region (producer) or a region
  pointer (consumer); their Python-visible entry is unchanged, so an interpreted caller always gets real
  objects. Cases:
  - **Deopt.** The host is pure, so a deopt anywhere in the span (a guard, an overflow, a changed class
    checked by every region `New`, an allocation failure) frees the region, discards its objects (none
    was ever observable) and redoes the host call interpreted from its arguments.
  - **MemoryError.** A failed region allocation is a deopt, so the interpreter's redo raises `MemoryError`
    itself where CPython would. **Known difference** (same nature as N-12a, maintainer decision
    2026-10-25): a region node is smaller than a PyObject, so a call may succeed where CPython's
    allocation would fail. **Known difference** (same decision): `tracemalloc` peak and
    `sys.getallocatedblocks` during the call differ, because no PyObject exists for the tree (region
    memory is plain `malloc`); both return to their starting values after the call.
  - **Free-threading.** Region memory is reachable only from the host's C stack. No atomics, critical
    sections or refcounts are involved because no region object holds a reference. The host span is
    atomic for other threads (they observe the state before the first node or after the last free), which
    is a valid CPython interleaving.
  - **N-14.** A traced call enters the interpreted host, so events are CPython's; internal region entries
    are not re-checked (the host is pure, as for any pure callee).
  - **Differential tests.** `id`, `is` between nodes, default `hash`/`repr`: not applicable, a host
    using any of them is not a region (negative cases in `test_regions.py`, with a mutation test).
    `gc.get_objects` count and order, `gc.get_referrers`: unchanged before and after a call, and a
    thread scanning `gc.get_objects()` during calls never finds a node. `sys.getrefcount`: no object
    reference is stored in a region node, so no refcount changes. `tracemalloc`: current memory returns to
    the start; the peak is the known difference above. `MemoryError` during construction: injected
    allocation failure equals the interpreter. Results equal the interpreter for every depth.
  **N-12c (#440): compile-time placement inside proven regions.** `Status: step 1 implemented: scope-bump
  regions (agent proposal, not owner-confirmed; design: docs/design/typedpython-regions.md section 11;
  tests: test_regions_scope.py); steps 2 (destination-passing returns, test_regions_dest.py) and 3 (compact layout, test_regions_compact.py) implemented too`
  (maintainer, 2026-11-16: "스펙으로만 넣어놔줘", after reviewing the Goose language, which has no heap
  and places dynamic data on compiler-managed stacks). Goose's restrictions (no closures, no dynamic
  dispatch, no shared memory between threads, nested lifetimes only) cannot be imposed on Python, so these
  techniques apply **only where N-12b already proves no Python code can observe the objects**; every other
  object stays a CPython object and nothing in this item changes what CPython would compute:
  - **Scope-bump regions.** A region is owned by a scope of the host (a statement, a block, the host body)
    rather than only one statement; allocation bumps a pointer and the whole region is reset when that
    scope ends, on every exit. This widens N-12b's host form (for example `t = make(d); ... check(t)`). Step 1 (implemented): a host's OBJ
    local is a region local when every assignment to it is a producer call (one class), every read is the
    region argument of a consumer call after a definite assignment, and the host holds no snapshot,
    continuation or virtual object; the region is owned by the host body, reset at each assignment of the
    local and freed by the common exit on every edge (return, break/continue, exception, deopt). Anything
    else keeps real objects. A deopt redoes the whole host call interpreted, as in N-12b.
  - **Destination-passing returns.** A producer called by a host writes its result directly where the
    host will hold it, so a returned region value is neither copied nor separately allocated.
    Status: step 2 implemented: destination-passing returns (agent proposal, not owner-confirmed). A
    producer's `tp_out` is the destination; a returned New is allocated before its arguments are
    evaluated (still left to right) and each child New or producer call is built straight into
    `&parent[i].p`. Design: docs/design/typedpython-regions.md section 11; tests:
    `test_regions_dest.py`.
  - **Compact layout.** Region nodes carry no PyObject header; fields are laid out contiguously, and
    links between nodes of one region may be 1-, 2- or 4-byte offsets checked against the region's extent
    instead of 8-byte pointers.
    Status: step 3 implemented: compact layout (agent proposal, not owner-confirmed). Fields are packed
    widest first with natural alignment (i64 / f64 8 bytes, a link 4 bytes, a bool 1 byte), so the
    binary-trees node is 8 bytes instead of 16. A link is a self-relative int32 in 4-byte units (0 is
    None); every store is checked against the extent and a link that does not fit is a deopt, like an
    allocation failure. On 64-bit POSIX and Windows a region is one contiguous reserved arena (every
    distance fits); elsewhere it stays a chunk list. Since step 3 a child is built into a pointer
    temporary and linked right after (step 2's in-place child destination became a checked link store);
    `tp_out` destinations are unchanged. 1- and 2-byte links are not implemented (documented
    extension). Design: docs/design/typedpython-regions.md section 12; tests: `test_regions_compact.py`.
  Measurement target when implemented: binary-trees and an object-heavy benchmark against the best safe
  Rust, beside the interpreter, with the N-12b differential tests unchanged.
- **N-13** TypedPython native ints in impure functions (#232; INTENT §1.4: compiled code computes what
  CPython computes). An impure function cannot deopt after an effect, so its `int` locals were CPython
  objects and every `+`, `//`, `%` and comparison was a generic `PyNumber_*` / `PyObject_RichCompare`
  call, slower than CPython 3.15's specialising interpreter. The IR has a type `INT` for them: a Python
  int that is **either a native i64 or, after an overflow, a PyLong carried for the rest of that value's
  life**. A function never deopts because of an `INT`; it promotes in place.
  - **Where an `INT` is.** An `int`-typed local of an impure function (not a `range` target, not a
    parameter) whose every assignment lowers to an `INT` (an arithmetic result on `INT`/i64 operands, an
    int literal, a native i64 value widened by `ToInt`, or the result of a redo `Call`, below). A local
    that is also assigned from an object (a call of an unknown callable, a global, `int(x)`) stays an
    object, as before. An `INT` is created only inside a function; parameters, returns and entry globals
    stay i64 or object, so the signature and the entry guards are unchanged.
  - **Arithmetic.** `+ - * // % << >>` and unary `-` and `+` on `INT` operands run natively when both
    operands are native and the result fits i64. When an operand is a PyLong, or the native result does
    not fit (`2**63-1 + 1`, `-2**63 - 1`, `2**62 * 4`, `-(-2**63)`, `-2**63 // -1`, a left shift past
    bit 63), the operation is CPython's own `PyNumber_*` on the two values as exact ints, and the result
    is native again if it fits i64, else a PyLong. The result is bit-for-bit what the interpreter
    computes, including after side effects; nothing is redone and nothing deopts. `//` and `%` use
    floor semantics (sign of the divisor), a zero divisor raises CPython's `ZeroDivisionError` with the
    running interpreter's message, a negative shift count raises `ValueError('negative shift count')`,
    a shift by a huge count raises CPython's `OverflowError` / `MemoryError`. `/` of ints is not an
    `INT` operation: both operands are boxed and `PyNumber_TrueDivide` runs (the result is a float
    object).
  - **Comparison.** `==`, `!=`, `<`, `<=`, `>`, `>=` of two `INT`s is a native compare when both are
    native, else the exact comparison of the two ints; the result is a bool. `if x:` on an `INT` is
    `x != 0`.
  - **Boxing.** An `INT` becomes an object only at an object boundary (an argument of an object call,
    a store into a container, an f-string field, a return value, an operand of an object operation):
    a native value is boxed with `PyLong_FromLongLong`, a promoted one is the PyLong it already is. A
    constant used as an object is built once, at module exec, and read from module state (a new
    reference per use), not boxed per use.
  - **Calls.** A direct call from an impure function of a pure compiled callee that may deopt and
    returns i64 is a redo call (SPEC N-8, `Call.redo`): the callee's deopt, including an argument that is
    a promoted `INT` (it does not fit the callee's i64 parameter), is absorbed by running the
    interpreted callee on the boxed arguments (unobservable, the callee is pure). The result is an `INT`:
    exactly an `int` object (a native or a promoted value); any other object raises `SystemError`
    (`typedpython: the interpreted redo of f did not return an int`), as the existing redo does.
  - **Globals and builtins.** A module global or builtin read in an impure function (`Global`) is cached
    per name in module state and revalidated by the dict-watcher epoch (N-11): the cached object is used
    while no watched key of the module dict (or of the builtins dict) has changed, and any change to a
    cached name, a clear, a rebinding of `__builtins__`, or a failed watcher registration sends every
    read back to the full lookup (`tp_global`). The cache holds a borrowed pointer and takes its own
    reference on each hit, so it extends no lifetime: a rebound function, type or module is freed, and
    the `__del__` of anything it holds runs, exactly when CPython would run them (free-threaded builds
    take the reference with `PyUnstable_TryIncRef`, CPython 3.14+). The result is what LOAD_GLOBAL would
    return at that moment; a name that is unbound still raises `NameError`. This also removes the
    per-call creation of the `"__builtins__"` string.
  - **Cost rule (#150, #707).** A module function that is slower compiled than interpreted stays interpreted. `cost.py`
    adds up what one call gains and loses, in nanoseconds measured by `benchmarks/typedpython/cost_policy.py`: a call from
    Python into C costs about 26 ns more than a call of a Python function, a native operation (`INT` arithmetic included)
    gains about 8, most object operations lose. So `x * y` stays interpreted, `a * b % m` compiles (the interpreter
    reduces a product past 2**30 slowly) and a loop of native work compiles; a function
    that takes a list and has no loop stays interpreted, because the whole list is copied. A function that only compiled
    functions gain from is compiled for them, and the module's name stays the Python function (`ir.Function.exported`).
    `type(m.f)` is then `function`, not `builtin_function_or_method` (leader-approved 2026-12-23).
    `parallel`, `fastmath` and `@realtime` ask for the C whatever it costs. Methods keep the rule of #150: native work in a
    loop, or no loop. The weights are a model: where the argument decides (the sum of an empty list) one call can be slower.
    wordfreq's `word_of` and `main` are compiled.
  - **Proof.** The verifier checks the types of every `INT` node (an `INT` operation takes `INT`
    operands and gives an `INT`; `proven` is never set on one; an `INT` flows into an object slot only
    through `Box`; a `INT` local is declared and definitely assigned like any other) and the call rule
    above. The generated C releases an `INT`'s PyLong on every exit, as for any owned reference.
  - **Tests.** `test_native_int_impure.py`: i64 locals in impure functions; the i64 boundary for add,
    sub, mul, neg, floordiv, mod and shifts, after side effects and with no deopt, each equal to the
    interpreter; constants pre-boxed; global and builtin reads cached and invalidated by rebinding;
    wordfreq's `word_of` and `main` compile and print what CPython prints. `Status: implemented`.
- **N-14** TypedPython tracing, profiling and monitoring (#142; design §4.3.4 마.3). A compiled function
  has no Python frame, so at entry it checks whether tracing is active and, if so, runs the interpreted
  original (`__typedpython_interpreted__`, the deopt path), so the events are CPython's own. Active means:
  the calling thread has a `sys.settrace` / `sys.setprofile` function (per thread, as in CPython), or any
  `sys.monitoring` tool (ids 0..5) has a global event (any event type). A direct call from an impure compiled
  function to a compiled callee re-checks, because user code in the caller may have started tracing; a pure
  function runs no user code, so its callees are not re-checked: its entry looks at the local events of every function
  it reaches that way as well (#708), which costs a load for each of them. Local events (`set_local_events`, which pdb
  3.14+ and debugpy use for breakpoints) are read from the original function's code object
  (`_co_monitoring`, first member `local_monitors`); the layout is mirrored for CPython 3.14 and 3.15 and any
  other version stops the build with the `#error` "typedpython: tp_traced reads the 3.15 _co_monitoring
  layout". Cost: one public C-API call (`PyMonitoring_EnterScope`, version compare), two `PyThreadState`
  member loads and a pointer load plus a short byte scan; the Python-level query runs only when the global
  monitoring events changed. Known difference: `sys.monitoring` turned on while a compiled function is
  running produces events for that function from its next call on (CPython instruments the running frame;
  `settrace` agrees with CPython here, it affects new frames only). A fallback run counts as a deopt in
  `__typedpython_deopts__`, and clearing the events returns calls to the compiled path.
  `Status: implemented` -- `test_tracing.py` (events equal between compiled and
  interpreted for settrace, setprofile and monitoring; the `known_difference` test pins the one difference; local-only tools and their clearing).
- **N-15** TypedPython parallel execution of order-independent loops on free-threaded CPython (#151;
  `docs/design/typedpython-parallel-loops.md`). A compiled `for ... in range(...)` loop may run its
  iterations on several threads only if its result cannot depend on iteration order, in a function the
  user marked `@compiled(parallel=True)` (#358; the earlier `# typedpython: parallel` comment line was removed); module-level functions only, and then the
  result, the exception, the partial writes and the deopt behaviour are bit-for-bit those of the
  sequential loop (INTENT §1.4; N-12: every execution is indistinguishable from some valid CPython
  execution).
  - **Qualifying loop** (proved by the verifier, recomputed and rejected on mismatch like `proven`;
    anything unproved stays sequential, with a diagnostic): the function is closed and the loop body
    calls nothing; each stored array element is written by one iteration only (affine index `c*i+k`,
    `c` non-zero, no overflow) and read only at the same index; locals assigned in the body are
    iteration-private and dead after the loop; no `break`, no `return`; stored arrays do not alias.
    Only `list` (copy-in) and local-array loops are parallel: loops over an `array.array` buffer stay
    sequential.
  - **Failure rule.** Workers touch no Python object. Any exception, deopt, overflow or `INT` promotion
    in a worker abandons the region, restores the arrays it wrote (a `list` is untouched until
    write-back; a local array is snapshotted if it is read) and reruns the loop sequentially, so the
    first failing iteration and the writes before it are CPython's. A buffer array is written in place
    and cannot be restored, which is why buffer loops are not parallelised.
  - **Reductions.** Only operations that are exactly associative and commutative are chunked: i64
    `+ * & | ^` and `min`/`max`, the latter only if exactly equal to Python's:
    `min(a, b)` compares with `<` and keeps the first element in iteration order on ties (including
    `+0.0` versus `-0.0`), NaN behaviour depends on position because comparisons with NaN are false,
    and chunked combination must reproduce that chain bit for bit; if an implementation cannot, they
    are left to a later step. Step 2 implements `+` and `*` (min/max follow in step 3, `& | ^` in step 4 below).
    **Bitwise (step 4).** `acc = acc & e`, `acc | e`, `acc ^ e` (either operand order; the augmented
    `acc &= e` lowers to the same shape) on an i64 accumulator, with `e` the step 2 i64 expression set
    extended with the N-16 operators `& | ^` and `~`. Shifts are not accepted in `e`: their overflow
    and negative-count deopt is not a worker failure, so such a loop stays sequential. A chunk folds
    from the identity (-1 for `&`, 0 for `|` and `^`) and the partials combine in chunk order; these
    operators are exactly associative and commutative and never overflow, so the combination cannot
    fail. Only an overflow inside `e` (for example `xs[i] * c`) discards the region and reruns the loop
    sequentially, as for `+`. They may share a loop with `+ *` and min/max accumulators. The accumulator
    rules are step 2's (read nowhere else in the body, one operator per accumulator).
    **`min`/`max` (step 3).** The compiled subset has no `min(a, b)` / `max(a, b)` call (it stays a
    generic object call, sequential). What it does compile is Python's own definition of
    `min(acc, e)`, the conditional update `if e < acc: acc = e` (`e > acc` for max; `acc > e` and
    `acc < e` are the same comparisons; no `else`, one statement, the assigned value is the compared
    `e`). `<=` and `>=` are not min/max (the last of equal elements wins) and stay sequential. The
    accumulator is a function-local i64 or f64 read nowhere else in the loop and assigned before it, `e` has
    the accumulator's type and is built as for `+`/`*` (f64: constants, locals, `float(i)`, `b[i]`, `+ - *`,
    negation). A loop may mix `+ *` and min/max statements. Each chunk folds from its own first element
    with the same strict comparison; the partials combine in chunk order on the calling thread with the
    earlier value on the left, so ties keep the first element in iteration order (including `+0.0` versus
    `-0.0`). i64 is exact under any such grouping. **f64 is chunked only when no NaN is involved**: the
    chain is not associative with a NaN (`[1.0] | [nan, 0.0]` folds to 1.0 chunked, 0.0 sequentially), so a
    chunk that meets a NaN element (including one produced by `e`), or a NaN initial accumulator, discards
    the region and the sequential loop runs, exactly as for an i64 overflow. Result and exception are
    therefore Python's bit for bit for every NaN and signed-zero placement and thread count.
    A reduction loop is `acc = acc op e` statements only (no element-wise stores in the same loop, so
    a rerun needs no restore), each `acc` a function-local i64 read nowhere else in the loop and
    assigned before it, `e` built from i64 constants, locals, `b[i]` of a list or local int array
    and i64 `+ - *`. Each chunk computes its partial from the identity with the sequential code's
    overflow checks; an overflow in any chunk, in an element expression, or in the combination
    discards the region (no accumulator written) and the sequential loop runs from its start state,
    which deopts or promotes exactly as it does today, so the result is Python's unbounded int. The
    exact integer result of a region that does not overflow equals the sequential one; a region may
    complete where the sequential order would have overflowed in an intermediate prefix and the
    interpreter's redo would have given the same value (the deopt counter is not part of the identity). **Float `+` and `*` reductions are excluded in v1**: chunked evaluation
    is a different expression tree and not bit-identical. This is not permanent: a fastmath opt-in
    (#153) awaits the owner's decision, and N-15 follows it. Partials combine in chunk order.
  - **Observability.** N-14 holds (a traced call runs the interpreted function, never a region);
    workers are not Python threads; the calling thread stays attached and polls the eval breaker
    between micro-chunks when the function polls today (step 1 does not poll inside a region: a
    signal waits until the region ends); the calling thread stays attached for the whole region, so a
    stop-the-world waits for it too; list writes become visible only at the existing write-back. Outside the identity (like N-12's cyclic GC timing): the OS thread count, CPU
    time versus wall time, the multi-thread `os.fork()` warning while a region is active, and
    profilers seeing non-Python threads.
  - **Threads and cost.** v1 creates workers per region and joins them before the call returns (no
    pool, no thread outlives the call: nothing at fork or interpreter shutdown). Cap
    `TYPEDPYTHON_THREADS` (positive integer, 1 disables; default min(cores, 8); hard cap 64). A thread
    that cannot be created is not an error: its chunk runs on the calling thread. Workers start with all
    signals blocked. A region runs only above a measured work threshold (`TP_PAR_MIN_WORK`), which counts
    weighted iterations (the trip count times the loop body's node count); a region also needs at least
    1024 iterations per thread. The threshold is measured together with thread creation cost in a quiet
    window and recorded on #151; below it the sequential code runs. Platforms without threads compile it out.
  - **Tests** (written first): differential vs the interpreter (bit-exact, boundaries of trip count and
    chunk, NaN/inf/-0.0), identical bytes for every thread count, failure at first/middle/last
    iteration, negative qualification cases, disabled-path test, reductions, race and GC tests,
    TSan/ASan, N-14, signals, fork and shutdown, and measurement tests for the threshold.
  `Status: steps 1, 2, 3a and 4 implemented (#277): element-wise F64 stores a[i] = <F64 + - * and negation of constants, locals and b[i]> into list copy-in or local arrays (no failure path: eligible loops cannot fail or deopt); i64 reductions acc += e and acc *= e with the overflow rerun above (stores and reductions never in one loop); i64 and f64 min/max as `if e < acc: acc = e` (f64 with a NaN reruns sequentially); i64 bitwise reductions acc &= e, |= e, ^= e (identity -1 for &, 0 for | and ^; no shifts in e; test_parallel_loops.py bitwise tests); fork, signal and shutdown tests; float + and * reductions, the poll inside a region and the rest planned (design)`.

- **N-16** TypedPython bitwise operators on ints (#289; INTENT §1.4: compiled code computes what CPython
  computes). `&`, `|`, `^`, unary `~`, `<<`, `>>` and the augmented forms `&= |= ^= <<= >>=` are in the compiled
  subset, with the results of Python ints (infinite two's complement).
  - **`& | ^ ~` never overflow.** On i64 operands they are the native operations (a two's complement i64
    equals Python's infinite two's complement for every value in range, including `~(-2**63) == 2**63-1`);
    they never deopt, in a pure or an impure function. Any operand that is an `INT` (N-13) makes the
    operation an `INT` operation: native when both operands are native, else CPython's `PyNumber_And` /
    `Or` / `Xor` / `Invert` on the two ints, narrowed back to native when the result fits. An object
    operand makes it the object operation (`PyNumber_*`, `PyNumber_InPlace*` for the augmented form), so
    `set | set` and a user `__or__` behave as in the interpreter. A float operand is the object operation
    too (CPython's `TypeError`).
  - **`>>`** is the arithmetic floor shift: `a >> n` is `a // 2**n` for `n >= 0`; a count of 64 or more gives
    `0` for `a >= 0` and `-1` for `a < 0`.
  - **`<<`** `a << n` is exact. A result outside i64 follows the i64 overflow rule: in a pure function the
    call deopts (the interpreter then computes the big int); in an impure function the operation is an `INT`
    operation and promotes to a PyLong (N-13). `0 << n` is `0` for every `n >= 0`; a count of 64 or more
    with a non-zero operand overflows. A huge count on an `INT` operand is CPython's own result
    (`OverflowError` / `MemoryError`).
  - **Negative count.** `a << n` and `a >> n` with `n < 0` raise `ValueError('negative shift count')`, as
    CPython does. In a pure function the compiled code deopts and the interpreter raises the error (the
    function has no effect to redo, so it is unobservable, and a numpy scalar operand keeps numpy's own
    behaviour); in an impure function the `INT` operation raises it.
  - **No undefined behaviour.** The generated C never shifts by a count outside `[0, 63]` and never
    left-shifts a signed negative value (shifts are done on `uint64_t`, the right shift on a signed value
    only with a count in range).
  - **`bool` operands are not supported.** `True & False` is a `bool` in Python and `~True` is `-2`; the
    subset types no bitwise result as `bool`, so a function using a `bool` operand of a bitwise operator
    or a shift is skipped (as arithmetic on `bool` already is), and runs interpreted.
  - **Proof.** The verifier checks the operand and result types of every new node (i64 `& | ^ ~` give
    i64 and cannot deopt; i64 `<< >>` can deopt; `INT` forms give `INT`; `proven` is never set on them) and
    the interval of an i64 `&` with a non-negative operand (`[0, hi]`) and of `~`.
  - **Tests.** `test_bitwise.py`: differential vs the interpreter over a grid of values (0, 1, -1, i64
    min/max, random) and counts (0, 1, 62, 63, 64, 65, 1000, negative) in a pure and an impure function;
    `<<` overflow equals Python's big int, with the deopt counter moving in the pure case and not in the
    impure one; `ValueError` with the same message; augmented forms; INT and object operands; `bool` and
    float operands skipped or `TypeError`. `Status: implemented`.
- **N-17** TypedPython AOT mode: a standalone build with no interpreter (#443; INTENT §1.4, maintainer
  decision 2026-11-16). `Status: implemented, opt-in` (2026-12-26, #443; the design is
  `docs/design/typedpython-aot.md`). The front end is `python -m typedpython` with `aot-check`, `aot-build` and `aot-lib`.

  **What an AOT program may use now** (each with its limits in the design section named; anything else is a compile error with
  its reason and line):
  - *Numbers:* `int` of any size, `float`, `bool`, `int | None`, `float | None`, `bool | None` (4.1, 4.3.1).
  - *Text and bytes:* `str`, `str | None`, `bytes`, f-strings, the str methods of 4.3.1.
  - *Containers:* `list`, `dict`, `set`, fixed tuples, `tuple[T, ...]`, dict views, slices, comprehensions, `sorted` with a
    key, `zip`, `enumerate`, `reversed`, and `d.get(k)` with and without a default (4.3.2).
  - *Classes:* fields, methods, defaults and keyword arguments, `C | None`, `__str__`, `__repr__`, `__eq__`, `__del__` where the
    order of finalisation is proved, `weakref.ref` (on one thread; design 6.3.5), `with`, and single inheritance with overriding, `super()`, `isinstance` and abstract
    methods (4.2). Objects are virtual, in a region, reference counted, or collected when their class can form a cycle.
  - *Exceptions:* `try` with `except`, `else` and `finally`, `raise ... from`, exception classes of the program, the last line of an
    uncaught error and the exit status as CPython's (4.3.3).
  - *Threads:* `threading.Thread`, `Lock` and `Event`, and `queue.Queue` (4.4).
  - *Programs:* several modules in one directory, module constants, module-level lists that are only read, `sys.argv`,
    standard input, `math`, `time` (3, 4.5).
  - *Libraries:* a shared library with a C header and a JSON description of its exports (8).
  - *Native libraries* (agent proposal, the names are not confirmed; `docs/design/typedpython-aot-native-library.md`): `from typedpython import
    extern`, `lib = extern.library("name")` and `@lib.function("symbol")` on a function whose body is `...`, with plain parameters without
    defaults. `aot-build --link-lib FILE_OR_NAME [-L FOLDER]` links the static library and never a shared one; the executable calls it
    directly. What that library needs of the system is `--system-lib NAME` and, on macOS, `--framework NAME`. The file `<entry>.link.toml`
    beside the program can hold the same, as lists of strings under `link-lib`, `link-folder`, `system-lib`, `framework`, `beside` and `inside`, in the table
    `[common]` and in tables of targets (`[macos]`, `[linux]`, `[windows]`, also with `-arm64` or `-x86_64`); the command line adds to it,
    and a path in it starts at its folder. An unknown table or key, and a file with tables of targets but none for this computer, are
    errors (`aot/link-file`, `aot/link-target`). `extern.beside("name")`, with a string literal that names a file without a folder,
    is the path of that file in the folder of the executable, and in CPython in the folder of the file that calls it. The path is without
    links; whether the file is there is not looked at. `aot-build --beside FILE`, or `beside` in the link file, copies a file there, and
    leaves one that has the same size and time. `extern.data("name")` names a file in the same way and is an `extern.Data`, a type that only a
    parameter of a declared function has; the C function gets `const void *, int64_t`, the bytes of the file, which are not copied. They are
    mapped read only at the first use, a library must not write there, and stay until the program ends; a file that is not there is a `ValueError`. `aot-build --inside FILE`, or `inside` in
    the link file, puts the file into the executable instead, and the same text finds it there
    first; on Windows all of them together must be below 2 GB. A library may rely on an address that is a multiple of 4,096 on every platform, for a file that is mapped and for one
    that is inside; on macOS and Linux one that is inside begins at a multiple of 16,384. A function that no linked library has is the error `aot/link-symbol` with its name. In CPython a declared function calls the shared library through `ctypes` at the first call, from the folder of the source file or of
    `TYPEDPYTHON_EXTERN_PATH`. Types: `int` (int64), `float`, `bool`; `str` and `bytes` as `const char *, int64_t` (UTF-8 of a str, no NUL
    after it); `list[int]` and `list[float]` as `const int64_t *` or `const double *` and the count; the pointer of an empty one is not null. One C function is declared once. A result of these last four is
    memory of the library through two more parameters, `T **out, int64_t *n`: it is copied and given back with the library's
    `void <name>_free(void *)`, also when the copy raises. The same errors in both: `OverflowError` for an int argument or a list element
    outside 64 bits, `UnicodeEncodeError` and `UnicodeDecodeError`, `RuntimeError` for a negative length or a null pointer with a length. An
    argument is read only, for the length of the call. `fallible=True` declares a C function that returns `int32_t`, 0 for success, and
    gives any result through `out`, which is not read after a failure. The error is then what the library's `int32_t
    <name>_last_error(const char **class_name, const char **message)` tells for the calling thread: the class if `raises=(...)` names it,
    else `RuntimeError("<class>: <message>")`. `raises` takes the built-in classes that an AOT program has, so not `OSError`. A
    class with `...` as its body under `@lib.handle(release="symbol")` stands for an object of the library, `void *` in C: functions of that
    library take and give it, and `void symbol(void *)` gets the pointer once, when the last reference goes or at the end of a `with`. A use
    after that is a `ValueError`, `copy` and `pickle` of one a `TypeError`, a null pointer as a result a `RuntimeError`; only the library makes one. A function may return `None`
    (`void` in C). In a program with threads
    one thread at a time calls a library, its `free`, `release` and `last_error` included, unless it is declared with
    `thread_safe=True`; and a list argument is copied under the lock of the list. Not yet: `aot-lib`. Test: `test_aot_extern.py`.

  **Not in it:** `global`, closures, generators, `async`, `match`, several base classes, `eval` and `exec`, any import but `math`,
  `sys`, `time`, `threading`, `queue`, `abc`, `collections.abc` (for annotations), `typedpython` (`realtime`, `extern`) and the program's own modules.

  **Measured:** size, memory and time beside Rust, design section 9.

  The rest of this entry is the record of the steps, in the order they were built. A limit an early step states may be gone
  since; the list above and the design are what holds.

  *First steps.* A check-only mode exists (`python -m typedpython aot-check <entry.py>`): it builds nothing and reports every construct an AOT build would refuse, as an error or as pending with its tier (K, O, S or T), and a ready status per function (#446; agent proposal, not owner-confirmed). A first AOT build step exists (`python -m typedpython aot-build`): single-module programs with an `if __name__ == "__main__"` entry, scalar functions, native `list[float]` / `list[int]` values (counted, passed, returned and aliased by name), fixed tuples of scalars returned and unpacked, `print` with f-strings (`{e}` and `{e:.Nf}`), the conditional expression, `abs`, `min` and `max`, `len(sys.argv)`, and module constants (`NAME = <constant expression>`, also annotated `int`, `float` or `bool`), exact integers (#462; design decision D1 (a), leader 2026-11-16, not owner-confirmed): an int proved inside 64 bits is a plain `int64_t` and generates the code it always generated, and any other int is a small-int / big-integer value of `runtime/tp_aot_int.h`, with CPython's results, exception classes and messages for `+ - *`, `//`, `%`, comparisons (also with floats, exactly), `/` of two ints, `float()`, `abs`, `min`, `max`, `range` loops, list indexing, `print` and f-strings (the 4300-digit limit included), and `int(sys.argv[i])` for every argument (the reference's `repr` of the string in the message, non-UTF-8 bytes as the reference decodes them); `--strict-int` keeps the earlier rule that an operation not proved inside 64 bits is `aot/int-unproven`; a `list[int]` is a raw `int64_t` array or, where a value not proved to fit 64 bits can be stored into it, a big-capable list of those values, decided for each group of list names that may be one list by a whole-program classification (#465; leader decision 2026-11-16, not owner-confirmed: merged by assignment, argument and parameter, returned list and call result, and a name assigned more than once; a copy of a big-capable list is big-capable; when in doubt, big-capable; a raw list generates exactly the code it did, `python -m typedpython aot-build ENTRY.py --explain-lists` shows each group, why it was merged and why it is big-capable, and the finding `aot/int-list-store` is gone); differential-tested against CPython (spectral_norm.py, nbody.py and fannkuch.py as they are build and print what CPython prints for valid and invalid arguments; the three give the earlier `aot/int-unproven` sets under `--strict-int`); the front end and verifier read the file itself in an AOT mode that is off by default (#448, #451; agent proposal, not owner-confirmed). The library output exists (`python -m typedpython aot-lib <module.py> --export f,g --prefix <p> -o <dir>`): it writes a shared library, a C header and a JSON description of the same signatures (exports with int, float, bool and list arguments as counted handles, a `list[int]` that is big-capable as an `int_list` handle read and written through `_get` and `_set` (ABI version 2, #465, leader decision 2026-11-16, not owner-confirmed; `_get` of an element outside 64 bits fails with an ABI-level `OverflowError`, as for an int result), a `dict[int, int]`, `dict[int, float]` or `dict[int, bool]` as a counted dict handle with `_new`, `_set`, `_get`, `_contains`, `_next` and Kotlin classes that only read it (ABI version 3, #443; agent proposal, not owner-confirmed: the library never writes a dict parameter of an export, which is refused as `aot/library-dict-write`, so one handle may be read from several threads), results through out pointers, a thread-local `<p>_last_error`, no library-wide lock; an `int` result that is outside 64 bits fails the call with an `OverflowError` that says so, an ABI-level rule with no counterpart in the source language, #462), and is tested through a C-ABI consumer that compares every export with CPython (#455; owner decision D5 for its existence, shape per leader decisions of 2026-11-16, not owner-confirmed). The big-integer runtime exists (`runtime/tp_aot_int.h`), is differential-tested against the reference interpreter (#460; design decision D1 (a), leader 2026-11-16, not owner-confirmed), and the back end includes it only in a program that has an int not proved inside 64 bits (#462).
  - **Selection.** Opt-in per build; the default mode (N-1 to N-16, interpreted fallback) is unchanged.
  - **Acceptance.** The whole program must pass the verifier. Every construct that the default mode would
    leave interpreted or deopt from (unknown calls, unproven bounds or overflow without a compiled
    fallback, dynamic attributes, `eval`/`exec`, imports outside the accepted set) is a compile error that
    names the construct and its location, instead of a fallback.
  - **Output.** A standalone binary that does not ship CPython. What an accepted program computes equals
    what CPython computes for it; the mode only narrows which programs are accepted.
  - **Fixed by the design note** (its sections 4 to 7; written before any code; agent proposal, not confirmed): the accepted
    subset (types, classes, containers, exceptions, the standard-library modules provided); the runtime
    that replaces CPython for that subset (allocation, strings, exceptions, threads on the free-threaded
    model); how a guard or overflow that deopts in the default mode is handled without an interpreter
    (proved away, or a compile error); how N-12 objects are laid out when nothing can observe them.
  - **Measurement.** Binary size, baseline and peak RSS, CPU time and thread scaling, each beside the best
    safe Rust and beside the default mode, on the N-12c benchmarks.
  - **Tier K PR5 (#476)** (agent proposal, not confirmed): adds integer bitwise and shift operators
    (`&`, `|`, `^`, `<<`, `>>`, `~`, and augmented forms), power (`**`, `**=`) on `int` and `float`
    (two differences from CPython, each a `ValueError`: a negative `float` to a fraction, which is a `complex` there, and an `int`
    to a negative `int`, which is a `float` there),
    `int(x)` for float/int/bool/string literals, `bool(x)` for scalars and lists, `sys.exit([code])`
    (refused in `aot-lib` as `aot/library-exit`) and `sys.maxsize`, the remaining `math` functions and
    constants (`floor`, `ceil`, `trunc`, `pow`, `log2`, `log10`, `asin`, `acos`, `atan`, `sinh`, `cosh`,
    `tanh`, `isnan`, `isinf`, `isfinite`, `copysign`, `fmod`; `pi`, `e`, `inf`, `nan`, `tau`), and the
    `time` module (`perf_counter`, `monotonic`, `time`, `sleep`).
  - **Tier O PR-O1 (#486)** (leader review 2026-11-20, not owner-confirmed): adds headerless compiled
    classes (`struct tpa_cls_<C>` with `tpa_rc_t rc` and typed fields), `C | None`, `is` / `is not`,
    `__init__` and instance methods, tail-loop release for self-referential fields (and, since the
    review of #508, a release whose nesting depth is bounded for every other class-typed field, the
    deeper frees deferred to the outermost release, so a chain of any length and shape is freed), a single
    whole-program immutability analysis shared by the cycle-freedom proof (`aot/cycle-possible`),
    reference-counting elision rules, and library-mode safety (`aot/library-mutable-class`), compiling
    `benchmarks/typedpython/py/binary_trees.py` with 0 `aot-check` findings.
  - **Tier O PR-O2a (#493)** (leader review 2026-11-20, not owner-confirmed): adds virtual objects /
    scalar replacement (`aot/alloc.py`) promoting non-escaping single-assignment class locals with
    simple `__init__` and no `__del__` to per-field C locals (zero heap allocation, owned fields
    released at `tp_cleanup:`), falling back to `heap-rc` with an explicit reason for every escape
    (return, call, non-inlined method call, identity `is`, alias, reassignment/branch merge, or
    temporary), plus `typedpython.aot.explain_alloc(...)` and `python -m typedpython aot-build
    --explain-alloc`.
  - **Tier O PR-O2b (N-12b/c step 2, scope regions)** (agent proposal, not owner-confirmed): adds scope
    bump regions (`aot/alloc.py` region analysis, `tpa_region` in `runtime/tp_aot.h`). In a function `F`,
    every allocation site of a class `C` that is not virtual, where `C` has a simple `__init__`, no
    `__del__` and at least one field (a class with no fields stays heap-rc: a zero-size region object
    would give every object one address, and `is` must tell them apart), is region-allocated (a distinct C type `struct tpa_reg_<F>__<C>` with no reference count,
    bump-allocated in one region per `(F, C)` that `F`'s body owns, or one iteration of one loop of `F`
    owns, and freed together at `tp_cleanup:` on every exit: the end of the body, an early `return`, a
    failing operation; a per-iteration region is released and reset at the top of every iteration) if and
    only if, in `F`: no region pointer of `C` is returned (R1), stored into a heap object, a virtual
    object, a container or a region object whose region outlives `C`'s (R2), or passed to any call, a
    method call included (R3); no heap pointer of `C` (a parameter, a call result, a field of a heap or
    virtual object) is assigned to a local of `C` or stored into a region object's field of class `C`
    (so a local of `C` has exactly one C type); and `is` never compares a region pointer with a heap
    pointer. A region object's field of class `K` is a region pointer when `(F, K)` is region, else an
    owned heap reference; owned heap references held by region objects (lists, big ints, heap-rc objects)
    are released by a per-class walk when the region is freed or reset (R4 relaxed to that; a region
    pointer is never stored where a heap object could reach it). The scope is the innermost loop whose
    body holds every use of `C` in `F` and in which every local of `C` is definitely assigned before it
    is read, widened to the loop of any region object that holds `C` pointers, else the function body.
    Region pointers never reach a library export (R5 holds by R1 and R3). `--explain-alloc` reports
    `region (function scope)` or `region (per-iteration scope of the <for|while> loop, depth <k>)` for a
    region site and, after a heap-rc site's reason, `[region: R1 ...]`. The escape rules see every
    sub-expression of a statement, the length and fill of a `[v] * n` and the callee and arguments of
    an object call included.
    Not in this step: region specialisations of callees (R3 with `make__reg` / `check__reg`), so
    `benchmarks/typedpython/py/binary_trees.py` stays heap-rc (`[region: R1: escapes via return]`), and
    the cycle collector (step 3).
  - **No cycle collector by default (#735)** (decisions of the owner, INTENT 4; on 2027-01-02: "1번 기본적으로는 비허용 flag해서 사용자
    코드도 느슨하게 가능하도록 허용 가능."): an AOT program contains no cycle collector, and a
    class that can form a reference cycle is the error `aot/cycle-possible`. Whether it can is decided over the whole program: a store that
    cannot close a cycle (a fresh object, an object apart from the one it is stored in, a weak reference) is accepted, by the rules of design
    6.3.6; what cannot be shown is refused. The error names the class, the fields that can close the cycle, the function and line of the first
    store that was not shown, and the ways out (`weakref.ref`, or storing an object made there). Reference counting stays and is no error.
    **Where cycles are wanted, or the code cannot be changed**, `--allow-collector <module>` (`aot-check`, `aot-build`, `aot-lib`; repeatable; `allow_collector=` in
    `typedpython.aot`) names a module of the program, the entry module included, whose classes may form cycles. The program then has the collector of PR-O2c below, and the
    build prints which modules brought it in. It is the module that declares the field that
    counts: a field a user's class adds to a class of an allowed module is the user's. A named module that forms no cycle brings nothing in. A cycle through a class of a module that is
    not named stays an error, and says which of the fields are the user's. A name that is no module of the program is the error
    `aot/allow-collector`.
    Tests: `test_aot_no_collector.py`, `test_aot_acyclic_stores.py`.
  - **Tier O PR-O2c (step 3, the cycle collector at a safepoint)** (agent proposal, not owner-confirmed;
    design 6.3.2 item 3, leader decision D2 for a small collector): a class that PR-O1 refused with
    `aot/cycle-possible` compiles when its module is allowed the collector (#735, above). The shared analysis of `aot/classes.py` marks as *cyclic-capable*
    every class of a strongly connected component of the type graph that has a cycle and a field between two of its
    classes that is not immutable-after-init (the whole component, so that every class on a possible cycle is
    tracked). Another field, such as a name, may change: it closes no cycle (#735, `test_aot_cycle_fields.py`).
    A class whose every store is shown, over the whole program, to close no cycle is not one either (#735, the rules
    and their argument in design 6.3.6, `aot/acyclic.py`, `test_aot_acyclic_stores.py`).
    A program with no cyclic-capable class generates the C it generated before (no `runtime/tp_aot_gc.h`,
    no header word, the same `main`). A cyclic-capable class's heap struct starts with the collector's
    header (`gc_prev`, `gc_next`, `gc_refs`, the class's traverse and clear functions) before `rc`; its
    region struct (PR-O2b) and its virtual form (PR-O2a) are unchanged, and a cycle inside a region is
    freed with the region. The collector is CPython's trial deletion over the list of every tracked
    object alive: `gc_refs = rc` less one per reference from a tracked object's field to a tracked
    object; an object with `gc_refs > 0` is a root and what it reaches is kept; the rest is cleared (every
    owned field released, lists and big ints included) and freed, every garbage object held by one extra
    count until all of them are cleared, so a clear never frees another garbage object and the C stack
    depth of a collection does not grow with the length of a garbage chain (a 500k-node ring linked
    through a field the release loop does not follow; review of #503, note 3); the pass repeats while it freed
    something, because a reference from an untracked object that garbage owns is a root in the pass that
    frees that object, and the tracked cycle it held is garbage only for the next pass (a cycle held
    through an untracked object is reclaimed by the same collection, and the exit collection leaves
    nothing). It runs only at a safepoint: inside
    `tpa_cls_<C>_new` of a cyclic-capable class, before the allocation, when every constructor argument is
    held by the caller, and once at the end of the program: after `__main__` returns, when no frame holds
    anything, and on the `sys.exit` path before `exit()` (the frames' counted locals stay alive; the
    status is unchanged; review of #503, note 2). `sys.exit` does not unwind the frames between the call
    and `__main__` (CPython raises `SystemExit`, which does); nothing observes the difference today, since
    AOT compiles no `__del__` and no `finally`, and tier S's exceptions (S3) must lower `sys.exit` as the
    `SystemExit` it is before `finally` is accepted (review of #508, F3). `sys.exit` runs only on the
    main thread today (no parallel loops in AOT, `sys.exit` refused in the library). At a safepoint
    no cyclic-capable object is kept alive solely by an uncounted reference: PR-O1's elision rules (3) and
    (4) are off for every field of a cyclic-capable class (`field_elidable`), and references from region
    objects, virtual objects, untracked objects, locals and temporaries are counted and never
    subtracted. A collection runs when the tracked allocations net of tracked frees since the last one
    reach `max(TPA_GC_THRESHOLD, live tracked objects after the last collection)` (2000 by default), so
    the amortised cost is linear; `-DTPA_GC_STRESS` collects at every safepoint and `-DTPA_GC_STATS`
    prints the counts to stderr at exit (build-time switches for the tests; no program output changes
    without them; `typedpython.aot.build(..., defines=...)` passes them). Under `TPA_THREADS` the
    collector's state is thread-local and the `rc` read is atomic; a cyclic-capable object never crosses
    a thread today (`aot/library-mutable-class`, no mutable globals). A `__del__` on a cyclic-capable
    class is `aot/cycle-del` (beside the front end's refusal of `__del__`, which AOT does not compile
    yet). `--explain-alloc` reports `heap-gc` for a heap site of a cyclic-capable class, with the reason
    the class may form a cycle after the virtual and region reasons. The tests are
    `test_aot_tier_o2c.py`, in the ASan/UBSan job with the leak checker on for the built programs.
    Not in this step: acyclic `__del__`, classes in the library output (never emitted there), generations.
  - **Tier S PR-S1a (#443, the `str` value)** (agent proposal, not owner-confirmed; tier S is in 1.0, owner
    2026-11-21 21:55: "191, 443, 175 전부 1.0에 넣어"; design typedpython-aot.md 4.3.1): a `str` is a counted
    PEP 393 string without the object header (`runtime/tp_aot_str.h`, linked only by a program that has a
    `str` value; a program without one generates the C it generated before). Compiled: `str` locals,
    parameters, results and module constants (`NAME = "..."`, `NAME: str = ...`, folded with Python's own
    operators), literals (any text, NUL and lone surrogates included: immortal static objects), `+`, `+=`
    (in place when the name owns the string and nothing else holds it), `*` by an int on either side,
    `== != < <= > >=` (code point order), `in` / `not in`, `len`, indexing, slicing with any bounds and step,
    `for ch in s`, truth value, the conditional expression, `min` / `max` of two strs, `str()` / `repr()`
    of an int (any size), float, bool or str, `ord`, `chr`, `sys.argv[i]` (decoded as CPython decodes it), `sys.argv[n:]` with a whole number from 0 written there, and a loop or `in` over
    `sys.argv` itself (#775), `print(..., flush=True)`,
    `int(s)`, f-strings anywhere with `{e}`, `{e!s}`, `{e!r}`, `{e=}` and `{e:.Nf}`, `print` of strs with
    `sep=` and `end=`, `sys.stdout.write` and `sys.stderr.write` (their value is the length). Output is
    CPython 3.15's UTF-8 mode: standard output encodes with surrogateescape (U+DC80..U+DCFF become their raw
    byte; any other surrogate raises CPython's `UnicodeEncodeError` with its message, after the arguments
    before it and the separator are written), standard error with backslashreplace. Every exception is
    CPython's, with its message: `IndexError: string index out of range`, `IndexError: cannot fit 'int' into
    an index-sized integer`, `ValueError: slice step cannot be zero`, `TypeError: ord() expected a
    character, but string of length N found`, `ValueError: chr() arg not in range(0x110000)` (also for an
    int outside 64 bits), `OverflowError: cannot fit 'int' into an index-sized integer` and `OverflowError:
    repeated string is too long` for `*`, `int()`'s invalid-literal message. Compile errors that stay:
    `is` / `is not` on a str (`aot/str-identity`, a front-end finding: CPython's answer depends on
    interning), `%` formatting (`aot/str-format`, S2), the f-string conversion `!a`, a comparison of a str
    with another type, and a str parameter or result of an `aot-lib` export (`aot/library-str`). The tests
    are `test_aot_tier_s1.py` (differential against the reference, bytes of stdout compared), in every job
    of the typedpython group, the ASan/UBSan job with the leak checker on.
    Not in this step (S1b, the next PR): the str methods, the Unicode tables generated from the reference
    interpreter, `list[str]`, `str` fields of classes and `str | None`.
  - **Tier S PR-S1b (#443)** (agent proposal, not owner-confirmed): the str methods `split()` / `split(sep)` /
    `split(sep, maxsplit)` (keywords `sep`, `maxsplit`), `join`, `strip` / `lstrip` / `rstrip` with and without
    `chars`, `lower` (with CPython's final-sigma rule), `upper` (full mappings: `'ß'.upper() == 'SS'`),
    `startswith` / `endswith` (a str or a tuple of str, with `start` / `end`), `find` (with `start` / `end`),
    `replace` (with `count`, keyword too), `isalpha`, `isdigit`, with CPython's results and errors
    (`ValueError: empty separator`, `OverflowError: Python int too large to convert to C ssize_t` for a count
    outside 64 bits). The Unicode tables they read (`aot/unicode.py`) are generated from the interpreter that
    builds the program, only those the program uses, with `TPA_UNIDATA_VERSION` in the C; the Cased and
    Case_Ignorable properties of the final-sigma rule are read through `lower()` itself. `list[str]` (a
    counted list of owned strs, fixed length until S2): locals, parameters, results, displays (`[]` where a
    list of str is expected), `split`'s result, indexing, `len`, truth value, `for s in xs`, `join`'s
    argument, `print` / `str` / `repr` (the list's repr). `str` fields of compiled classes (heap, region and
    virtual objects; a field that may be rebound is read into an owned temporary). A method outside the list
    stays a finding (`aot/call`). Two defects fixed on the way: Pyrefly reports positions in UTF-8 bytes, and
    the rebinding probe counted characters, so a local assigned on a line with non-ASCII text was untyped
    (both modes); an inferred class comes back module-qualified (`prog.Node`), which the AOT front end did not
    resolve. Tests: `test_aot_tier_s1b.py`, `test_rebinding.py`. Moved to S2 (in 1.0): `str | None` (needs the
    front end's `is not None` narrowing) and the Windows console output (WriteConsoleW).

- **N-18** TypedPython `@spec`: a requirement that is also a test, stage 1, plain CPython half (#736; design
  `docs/design/spec-framework.md` on branch `feat/736-spec-design`, 12 row 1). `Status: implemented`; the comparison with the compiled code is the
  next item.
  - **Owner decisions (2027-01-02):** `@spec` is part of TypedPython, not a separate package and not on PyPI; the command is
    `typedpython spec`; the package `typedpython/spec/` imports nothing else of typedpython and nothing outside the standard
    library; no Hypothesis, as a dependency or optional, and no code taken from it or another project (values and shrinking are
    written here).
  - **Implemented** (agent proposal, not confirmed, unless stated above):
    - `from typedpython.spec import spec, assume`. `@spec("sentence", id="SORT-1", why="")` returns the function itself with
      `__typedpython_spec__ = Spec(sentence, id, why, function, module, line, unwritten, path)`. `assume(c)` raises `Rejected`
      (a BaseException). A body of only `...`, a docstring or `pass` is `unwritten`.
    - Values (`values.py`): a value comes from a list of integer choices, 0 always the simplest (0, "", [], False, None, 0.0),
      a list is "one more?" choices so deleting a span removes elements. Types: `int`, `float`, `bool`, `str`, `bytes`,
      `list`, `dict`, `tuple` (fixed and `T, ...`), unions with `None`, dataclasses (nested). A missing or unsupported type
      is an error naming the parameter. Edge values come first (ends of i32/i64 and one beyond, 2**64, nan, inf, -0.0,
      "", "\0", non-BMP, no lone surrogate, empty/one/repeated elements); several parameters walk their edge lists together,
      not as a product, then edge and random values are mixed.
    - Shrinking (`shrink.py`): works on the choices, never on the value: delete spans, zero spans, lower a choice (0, small
      values, bisection); accepted when it fails with the same exception type at the same line in the spec or below it;
      at most 1500 reruns. Equal choices are also lowered together, so that two equal letters become `'aa'` (#775).
    - `run_spec(spec, seed=, count=200, timeout=10.0, replay=)` gives a `Result(id, status, tries, seed, arguments, error,
      choices, detail)`; status is `tested`, `violated`, `unwritten`, `no-value` (assume never held, with the number tried;
      at most 10 tries per wanted value), `timeout` or `error`. The spec runs in a child process that the parent kills when
      a value gives no answer for `timeout` seconds; the value is known to the parent. The child runs without `-O` whatever the
      parent does, so `assert` always works; `sys.exit` in the body is a violation; where `assume` leaves out most values, three runs of
      four change only a part of values that it let through (#775), and a run that still tries fewer than asked says so; values are drawn afresh for each run, so
      a spec that mutates its argument reports the original; the child's `PYTHONHASHSEED` is 0 unless set.
    - `collect(paths)`: files named `spec_*.py` or `*_spec.py` in directories and any file named explicitly; an error for
      two equal ids or none.
    - `typedpython spec [paths] [ID ...] [--seed N] [--count N] [--timeout S] [--value CHOICES]`: exit 0 when nothing is
      violated, 1 for a violation, timeout or error, 2 for usage; a violation prints the values, the error, the seed and
      the command that replays exactly that example.
    - pytest: `-p typedpython.spec.pytest_plugin`; one spec is one item (also in `test_*.py`); a violation, timeout, error
      and `no-value` fail (the last differs from the command line, which exits 0 for it); unwritten ones are a separate
      category in the summary.
  - **Not done:** numbers and proofs (stages 3 to 5); stage 2 is the next item.
  - Tests: `test_spec_values.py`, `test_spec_run.py` (17 shrink cases, design bugs 1 to 3 for 20 seeds, traps 1 and 2),
    `test_spec_pytest.py`.
- **N-18, compiled half** `@spec` against the compiler (#736, `docs/design/spec-framework.md` sections 4, 5;
  agent proposal, not owner-confirmed). `typedpython spec --compiled [aot|module] [--compiler DIR]` runs each spec
  that holds in CPython again on compiled code, on the values `run_spec` draws for the same seed, and a
  different outcome (normal end, skipped by `assume`, failed `assert`, exception type and message, the argument
  `sys.exit` gives to C `exit()`) is the status `compiler-differs`, shrunk by the package's shrinker, with a
  replay command. `aot` builds one standalone program per spec, once, and feeds it the values on standard
  input; a compiler too old for that gets the values in `argv` and a return code instead (int, float, bool only).
  `module` builds what the spec calls as an extension module and runs the spec function, which stays Python
  because the mode compiles no `assert`, on it. The program is built together with the modules beside the spec's file that it imports (#775). What a mode cannot compile is `not-compiled: <reason>`, never a
  pass; a `@dataclass` is lowered to a plain class with `__init__`, `__eq__` and its own methods (one with a base class,
  `__post_init__` or an option but `eq` is not compiled). Module
  `typedpython/spec_compiled.py`; `typedpython/spec/` imports none of it. Tests: `test_spec_compiled.py`
  (bug 9 and the `sys.exit` bugs 1, 2 with the compilers before their fixes; bug 3 needs CPython 3.15.2, which
  raises on a NaN timeout, so the test models it).
- **N-18, stage 2** `@spec` kept results and the list of requirements (#736, `docs/design/spec-framework.md` sections 5, 6, 7,
  10, 12; agent proposal, not owner-confirmed; the design decisions are the maintainer's brief of 2027-01-02). Modules
  `typedpython/spec/kept.py` (fingerprint, results file) and `typedpython/spec/registry.py` (`specs.toml`), standard library only.
  - **Kept results.** `typedpython spec` does not run a spec again when it passed before and nothing in its fingerprint
    changed. Only a pass is kept: `tested`, and the pass of `--compiled` as an entry of its own (per mode). A violation,
    timeout, error and `no-value` always run again, and take back an earlier pass with the same fingerprint. The unit is the source file: the fingerprint holds, each item by name
    (so a run can say what changed): the spec's qualname; the content hash of its file and of every project file it reaches
    (newlines normalised, so a checkout with CRLF is the same); Python's version, implementation, GIL or free-threaded build,
    platform and machine; `PYTHONOPTIMIZE` and the hash seed the child uses; the content of `typedpython/spec/*.py`; for
    `--compiled` also the mode, the content of every `.py` and `.h` of the `typedpython` package, the C compiler's version
    text and its flags.
  - **Reach and the reasons to run always.** What a spec reaches is found twice: statically (the import statements, also in
    functions, followed through project files) and in the child at the end of the run (the files of `sys.modules`); a
    project file only the run shows makes the spec "always runs" with that reason. A spec also always runs, with the reason
    named, when a reached project file imports a module that is neither a project file nor on the list of deterministic
    standard modules (`kept.ALLOWED`), or uses `exec`, `eval`, `compile`, `__import__`, `open`, `input`, `id`, `globals`, `vars`, `__builtins__`, or
    `getattr`/`setattr` with a name that is no literal; or when the child's audit hook (installed before the spec's file is
    imported) sees a file opened that is not a Python source or bytecode file, a socket, a subprocess or a dlopen. Every
    third-party package therefore runs always. In doubt, run.
  - **No old bytecode.** The spec's file and the project's modules are compiled from their source in every run (`spec/source.py`),
    and no `__pycache__` is written for them: CPython takes the bytecode of a file that was edited within the same second to
    a text of the same length, and a pass of the old code would be kept for the new text. The standard library and installed
    packages keep theirs.
  - **Python 3.13.** `typedpython spec` and `--compiled` with a program of its own (AOT) run on it; the mode that compiles an
    extension module needs CPython 3.14, as the package itself asks, and says so (`not compiled`).
  - **When a kept pass answers.** Only when its asked count is at least the count asked now and no seed was given (`--seed` and
    `--value` run); the line says `kept` with the seed and count, the summary says how many were kept; `--rerun` ignores kept
    results and writes new ones. The results are in `.typedpython-spec/results.json` in the root, beside a `.gitignore` of
    `*` the tool writes; the file is replaced atomically; a file that cannot be read or has another format number counts as
    empty, with no error. An entry records the git commit of the pass, when git is there; a violated spec then shows
    `last held: <commit>, changed since: <items>`. The pytest plugin uses kept results only with `--spec-kept`.
  - **The root** is the nearest parent folder of the first given path that holds `specs.toml`, else the nearest with `.git`,
    else the folder itself.
  - **The list of requirements, `specs.toml`.** Without the file nothing of this is checked and a plain run creates nothing but
    the results folder. `typedpython spec --update` writes it: one table per id, sorted, with `sentence`, `state` (`draft`,
    `agreed`, `withdrawn`), `why`, `file` and `text` (a hash of the sentence and of the function's tokens, without
    comments, the `@spec` decorator and so its `why`); fields it does not know are kept; an id that left the code stays. The
    tool never writes `agreed`; a changed sentence or text puts the state back to `draft` and says the promise may have
    become weaker and that this is not checked yet. With the file present a plain run reports as errors (exit 1): an id in
    the code that is not in the list; a changed sentence or text; an id of the list gone from the code that is neither
    `withdrawn` nor has `successor = "ID"` of an id in the list; `agreed` with an empty `why`; a withdrawn id used again. An id
    is "gone" only when its `file` was among the files looked at or no longer exists, so a run on some paths is no error.
    `--against REF` reads `specs.toml` of that git revision and reports every id that is not in the present file.
  - Tests: `test_spec_kept.py` (each item of the fingerprint and each reason to run always changes or triggers and the spec
    runs again; a kept result does not start the child), `test_spec_registry.py`.
- **N-18, stage 3** `typedpython spec --prove` (#736, `docs/design/spec-framework.md` sections 3, 4, 5, 12; agent
  proposal, not owner-confirmed). Modules `typedpython/spec_prove.py` and `typedpython/spec_linear.py`, standard library only.
  - **Order.** Each spec runs in CPython, then compiled (`--compiled aot`), and only one that holds in both is looked at. One
    that is not proved stays `tested only`, with the reason after "not proved:"; that is no failure and never the word "wrong".
  - **`PROVED`**: for every value of the arguments no `assert` fails and no exception leaves the spec. **`PROVED, IF`**: the same
    if the named loops end. Both say what is trusted: the step from Python to the IR, and the meaning the prover gives to its
    nodes. Time, memory and the depth of calls are not part of it.
  - **What it reads.** Parameters that are int (without limit), bool or `list[int]`; `+ - *`, `//` and `%`, `>>`, `<<` by a number,
    `& (2**n - 1)`, comparisons, `and`, `or`, `not`, `if`, `while`, `for` over `range`, `break`, `continue`, `return`, `try`, and
    calls that are not recursive. A product of two unknowns is any number. Anything else, more than 4,000 ways through the
    code and more than 10 seconds end the attempt with "not proved".
    Of a list it knows the length, which names are the same list, where an index is outside, and that a place read twice has one
    value while the list does not change, and comparisons that hold for each element before some place (`x <= best` for each `x`);
    such a comparison is tried for the lists and numbers that a loop changes. Two arguments that are lists are two lists. New lists,
    slices without a step, `append`, `insert`, `pop`, `del`, `clear`, `sort`, `reverse`, `+=`, `in` and `count` are read.
  - **Proofs.** A way through the code is left out only when its conditions cannot be true together: `refute` gives the reason as
    sums of the conditions, and `check`, which only adds, multiplies and rounds, must accept it. After a loop only what every
    turn keeps is used. A loop ends when a whole number that is never negative goes down in each turn.
  - Not yet: comparisons between neighbours (that a list is sorted), str, float, dicts, objects, the extension-module mode, proofs kept between runs. Test: `test_spec_prove.py` (the three traps
    of the design are not proved; of specs made by chance one that is proved must hold for every small value).

---

## Outside intent, needs a decision

Findings where current behaviour is not covered by, or appears to conflict with, `INTENT.md`.
Unless marked resolved, nothing here was changed; each needs the maintainer's call.

Items 1–2 were resolved on 2026-10-02: stubs no longer turn `androidx.*` into `pythonx.*`, and the
binder no longer creates a `pythonx` module (U-8, B-7). Item 3 (member names in snake_case) was
answered by the maintainer the other way: converting member and parameter names is python-multiplatform's
own feature, and only namespaces are never converted. It was removed with items 1–2 by mistake and
restored by #131 (U-12).

4. **`pythonx` adapter machinery lives in this repository** (`PM/commonMain/.../ffi/pythonx/`). INTENT
   §2.3 places `pythonx` in pythonx-compose. Whether the generic adapter belongs here (as a service
   pythonx uses) or there is not stated.
