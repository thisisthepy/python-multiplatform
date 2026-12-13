package python.native.ffi

import java.io.File
import kotlin.test.fail

/**
 * The CPython C headers the desktop tests read as their evidence about the C API.
 *
 * They are the headers of the CPython this build downloaded for the host (python-build-standalone, pinned by
 * `pythonVersion` and `python-checksums.properties`, extracted under `build/python-standalone`), the same tree
 * `desktopTest` runs against as `PYTHONHOME`. The `desktopTest` task names the directory in the
 * `python.multiplatform.cpythonInclude` system property.
 *
 * Until #634 a copy of the headers was checked in under `src/nativeInterop/cinterop/include`. It had to be
 * refreshed by hand whenever `pythonVersion` moved, and once sat at 3.13 while the build shipped 3.14.7.
 */
internal object CPythonHeaders {
    const val PROPERTY = "python.multiplatform.cpythonInclude"

    val includeRoot: File by lazy {
        val path = System.getProperty(PROPERTY)
            ?: fail("no -D$PROPERTY: these tests read the downloaded CPython headers, whose directory the desktopTest task names")
        File(path).also {
            if (!File(it, "Python.h").isFile) fail("$it has no Python.h; it is not a CPython header directory ($PROPERTY)")
        }
    }
}
