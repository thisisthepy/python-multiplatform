package python.native.ffi

import python.multiplatform.OSType
import python.multiplatform.Versions
import python.multiplatform.currentPlatform
import kotlin.test.Test
import kotlin.test.assertNotNull
import kotlin.test.assertTrue

/**
 * SPEC L-9a: the desktop's CPython library is found inside `PYTHONHOME`. If `libraryUnder` stops
 * finding it there (a renamed directory in the standalone build, a changed version string), every
 * start fails with an `UnsatisfiedLinkError`.
 */
class SidecarLibraryLookupTest {

    @Test
    fun resolvesCPythonUnderPythonHome() {
        val pythonHome = System.getenv("PYTHONHOME")
        assertNotNull(
            pythonHome,
            "PYTHONHOME is unset for desktopTest; the lookup has nothing to resolve against"
        )

        // `taggedVersionString`, not `compactVersionString`: desktop embeds the free-threaded
        // build (issue #158), so PYTHONHOME contains `libpython3.15t.dylib` and no `libpython3.15.dylib`, so asking for
        // the un-suffixed name resolves nothing. This mirrors what `manager.loadLibPython` builds.
        val tagged = Versions.currentVersion.taggedVersionString
        val libraryName = if (currentPlatform.os == OSType.Windows) {
            "python" + tagged.replace(".", "")
        } else {
            "python$tagged"
        }

        val resolved = manager.libraryUnder(pythonHome, libraryName)
        assertNotNull(
            resolved,
            "no ${System.mapLibraryName(libraryName)} found under PYTHONHOME ($pythonHome)"
        )
        assertTrue(resolved.isFile, "${resolved.absolutePath} is not a regular file")
    }

    /** The message names the file, every path tried and what to do, whichever prefix was looked in. */
    @Test
    fun theErrorNamesTheFileThePathsAndTheFix() {
        val file = System.mapLibraryName("python3.15t")
        val missing = manager.missingLibrary("python3.15t", "/no/prefix", "PYTHONHOME")
        for (part in listOf(file, java.io.File("/no/prefix", "lib/$file").path, java.io.File("/no/prefix", file).path,
            "org.thisisthepy.python.multiplatform.bindings", "PYTHONHOME", "PYTHON_MULTIPLATFORM_LIBPYTHON")) {
            assertTrue(part in missing, "'$part' is not in: $missing")
        }
        val unset = manager.missingLibrary("python3.15t", null, "PYTHONHOME")
        assertTrue("PYTHONHOME is not set" in unset && file in unset, unset)
    }
}
