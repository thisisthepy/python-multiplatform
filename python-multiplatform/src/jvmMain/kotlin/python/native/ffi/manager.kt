package python.native.ffi

import python.multiplatform.OSType
import python.multiplatform.Versions
import python.multiplatform.currentPlatform
import python.multiplatform.env.PackagedPythonHome
import java.io.File


/**
 * Loads CPython's shared library (SPEC L-9a).
 *
 * No artefact of ours carries it for the desktop: a CPython prefix has to be on disk anyway, because
 * `Py_Initialize` needs the standard library in it, and the library in the same prefix cannot be of
 * another build than that. The desktop jar used to hold a copy for four platforms, 30.9 of its 33.3 MB
 * (#729).
 */
internal object manager {
    /**
     * Absolute path to a CPython shared library, overriding every other lookup. Set this when the
     * library is not inside the prefix (a relocated install, a system CPython, a test harness
     * pointing at a specific build).
     */
    private const val LIBPYTHON_OVERRIDE_ENV = "PYTHON_MULTIPLATFORM_LIBPYTHON"

    @Synchronized
    fun loadLibPython() {
        when (currentPlatform.os) {
            // Android ships the library in the APK's jniLibs, where the loader finds it by name.
            OSType.Android -> System.loadLibrary("multiplatform_python" + Versions.currentVersion.taggedVersionString)
            OSType.Windows -> {
                val library = desktopLibrary()
                // The MSVC runtime has to be resident before python*.dll resolves. Loading
                // python*.dll by absolute path does not add its own directory to the dependency
                // search, so the siblings are loaded explicitly.
                for (name in listOf("vcruntime140", "vcruntime140_1")) {
                    val sibling = File(library.parentFile, System.mapLibraryName(name))
                    if (sibling.isFile) System.load(sibling.absolutePath)
                }
                System.load(library.absolutePath)
            }
            else -> System.load(desktopLibrary().absolutePath)
        }
    }

    /**
     * The library this process loads: [LIBPYTHON_OVERRIDE_ENV], else the one in the prefix CPython
     * will take its standard library from. That is `PYTHONHOME`, or a packaged application's own
     * prefix ([PackagedPythonHome], SPEC L-9), which resolves to nothing while `PYTHONHOME` is set.
     */
    internal fun desktopLibrary(): File {
        // `taggedVersionString`, not `compactVersionString`: a free-threaded install ships
        // `libpython3.14t.dylib` and has no `libpython3.14.dylib` at all.
        val tagged = Versions.currentVersion.taggedVersionString
        val libraryName = "python" + if (currentPlatform.os == OSType.Windows) tagged.replace(".", "") else tagged
        val override = System.getenv(LIBPYTHON_OVERRIDE_ENV)
        if (!override.isNullOrBlank()) {
            val file = File(override)
            if (!file.isFile) {
                throw UnsatisfiedLinkError("$LIBPYTHON_OVERRIDE_ENV points at $override, which is not a file")
            }
            return file
        }
        val packaged = PackagedPythonHome.resolve()
        val home = packaged?.path ?: System.getenv("PYTHONHOME")?.takeIf { it.isNotBlank() }
        return home?.let { libraryUnder(it, libraryName) }
            ?: throw UnsatisfiedLinkError(missingLibrary(libraryName, home, packaged?.source ?: "PYTHONHOME"))
    }

    /** What to tell a user whose prefix [home], named by [source], has no [libraryName]; null: there is no prefix. */
    internal fun missingLibrary(libraryName: String, home: String?, source: String): String {
        val fileName = System.mapLibraryName(libraryName)
        val where = if (home == null) {
            "PYTHONHOME is not set and this application was packaged without a CPython prefix"
        } else {
            "looked for " + candidates(home, fileName).joinToString(" and ") + " (prefix from $source)"
        }
        return "CPython's shared library $fileName was not found: $where. Apply the Gradle plugin " +
            "org.thisisthepy.python.multiplatform.bindings, which downloads the matching CPython and sets " +
            "PYTHONHOME, or point PYTHONHOME at a CPython ${Versions.currentVersion.taggedVersionString} " +
            "prefix that contains the file, or set $LIBPYTHON_OVERRIDE_ENV to the file's absolute path."
    }

    /**
     * [libraryName]'s shared library under the prefix [home]; null if absent. The standalone builds
     * put it in a different place per platform: `lib/` on macOS and Linux, the prefix root on Windows.
     * Both are probed rather than branching on the OS, since either layout is valid input.
     */
    internal fun libraryUnder(home: String, libraryName: String): File? =
        candidates(home, System.mapLibraryName(libraryName)).firstOrNull { it.isFile }

    private fun candidates(home: String, fileName: String): List<File> =
        listOf(File(home, "lib/$fileName"), File(home, fileName))
}
