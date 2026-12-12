# `:python-multiplatform-compose:fixtures:notebook-native`: `UI.ipynb` on Kotlin/Native desktop

Issue #191. The scenarios of [`notebook-e2e`](../notebook-e2e/README.md) (pythonx-compose's
`UI.ipynb`, cells 5 to 40) run on the Kotlin/Native desktop path instead of the JVM:

- the host is the same `PythonAppView(module = "pythonx.compose.runtime", attribute = "app_root")`,
  from `python-multiplatform-compose`'s common code;
- the Python side is the same installed pythonx-compose **wheel** and the same application module
  (`../notebook-e2e/src/desktopTest/python/main.py`);
- the bindings come from the fork's Compose klibs, walked by `KlibScanner`. Every composable past
  B1's 6 defaults (`Text`, `Button`, `Card`, `Icon`, `TextField`) is called through the B3 compiler
  plugin's rewrite (`docs/design/klib-composable-and-defaults.md`);
- each screen is drawn offscreen and compared pixel for pixel with the same composables drawn from
  Kotlin, as on the JVM.

One test has no JVM counterpart: `NotebookWindowTest` (macosArm64 only, SPEC B-10a) runs the app
in a real window, the fork's AppKit and Metal window (`org.thisisthepy.compose.window:native-macos`),
and reads what the window shows the way a screen reader does: the initial message, cell 12's write
and cell 15's redeclared root, each checked absent before the cell that produces it. It opens a
window on the desktop, so it needs a logged-in session (a GitHub-hosted macOS runner has one).

The test sources are notebook-e2e's, with two changes in `NotebookHost`: its inputs arrive as
environment variables set by the test task (`NOTEBOOK_E2E_*`) instead of JVM system properties,
and the check that the wheel was unpacked runs in Python.

## Running

Build the wheel as notebook-e2e's README says, then:

```bash
./gradlew :python-multiplatform-compose:fixtures:notebook-native:macosArm64Test --rerun \
    -PpythonxComposeWheel=.cache/pythonx-compose-dist --console=plain > .cache/notebook-native.log 2>&1; echo "EXIT=$?"
```

The inputs (`-PpythonxComposeWheel`, `-PpythonxComposeVersion`, `-PnotebookE2e.skip=true`) and the
rule that a missing wheel is a failure, not a skip, are notebook-e2e's. Linking libpython 3.15t and
`PYTHONHOME` for the test task come from the bindings plugin (SPEC L-9c).

## Targets

| Target | State |
|---|---|
| `macosArm64` | runs every scenario, plus the AppKit window test (`NotebookWindowTest`, the fork's `window:native-macos`). |
| `linuxX64` | runs every scenario (CI job `notebook-native-linux`). Cell 5 imports `DefaultIcons` (`Icons.Default`): the fork publishes `material-icons-core` for linuxX64 since 1.13.0-rc01-ext.2, built against its own `ui`. JetBrains' 1.7.3 had no linuxX64 klib and named upstream Compose, so macOS used to link a copy with its manifest rewritten; that is gone. |
| `mingwX64` | not yet: the klibs exist, but the Windows Kotlin/Native test executable is not run in CI, and the window layer waits on the fork's `window:native-windows` (core-extended#343). |
