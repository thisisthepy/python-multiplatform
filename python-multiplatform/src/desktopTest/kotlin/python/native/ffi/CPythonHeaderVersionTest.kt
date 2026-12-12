package python.native.ffi

import java.io.File
import java.util.Properties
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertTrue
import kotlin.test.fail

/**
 * The CPython headers the desktop tests read ([CPythonHeaders]) must describe the CPython the build ships.
 *
 * Two suites treat that header text as the truth about the C API:
 *
 * - [EmbedApiSurfaceTest] derives the `Py_DEPRECATED(...)` schedule the `expect` surface is checked against.
 * - [JniCallConventionClassificationTest] derives the `PyAPI_FUNC` prototypes that decide each JNI
 *   registration's call convention.
 *
 * Since #634 the headers are the ones of the CPython the build downloads for the host, selected by
 * `pythonVersion`, so they follow the version by construction. This test keeps the comparison because it is
 * what once caught the two apart: a checked-in copy read `PY_VERSION "3.13.0+"` while `gradle.properties`
 * said `3.14.7` (`expected:<[3.14.7]> but was:<[3.13.0]>`), and both suites passed, judging 3.14 from 3.13's
 * text. A wrong directory in the system property would do the same.
 *
 * It compares versions, not contents. [theEvidenceThisTestReadsIsPresentAndNotVacuous] is the canary for the
 * other direction: a parser that silently found nothing would make the version comparison pass for the wrong
 * reason.
 */
class CPythonHeaderVersionTest {

    @Test
    fun theHeadersAreTheSameCPythonTheBuildShips() {
        val header = vendoredVersion()
        assertEquals(
            configuredPythonVersion,
            header,
            "the CPython headers at $includeRoot are version $header, but gradle.properties declares " +
                "pythonVersion=$configuredPythonVersion. Two test suites (EmbedApiSurfaceTest, " +
                "JniCallConventionClassificationTest) read that tree as their source of truth about the C API: " +
                "a deprecation or signature change between the two versions would be judged from the wrong " +
                "headers, and both suites would still pass. The desktopTest task names the directory in " +
                "-D${CPythonHeaders.PROPERTY}."
        )
    }

    /**
     * Canary. Every assertion above is a comparison of two strings pulled out of files by regex;
     * if either regex stops matching, the comparison becomes vacuous rather than failing. So the
     * inputs are checked to exist and to be non-empty first.
     */
    @Test
    fun theEvidenceThisTestReadsIsPresentAndNotVacuous() {
        assertTrue(includeRoot.isDirectory, "no CPython header tree at $includeRoot")
        assertTrue(
            File(includeRoot, "Python.h").isFile,
            "$includeRoot has no Python.h; this is not a CPython header tree"
        )
        val headerCount = includeRoot.walkTopDown().count { it.isFile && it.extension == "h" }
        assertTrue(
            headerCount > 100,
            "only $headerCount .h files under $includeRoot; the two suites that derive the " +
                "deprecation schedule and the JNI call conventions from this tree would be " +
                "reading a fraction of the C API and passing for that reason"
        )
        assertTrue(
            configuredPythonVersion.matches(Regex("""\d+\.\d+\.\d+""")),
            "pythonVersion in gradle.properties is '$configuredPythonVersion', which is not a " +
                "three-part version; the comparison in the other test would be against garbage"
        )
        assertTrue(
            vendoredVersion().matches(Regex("""\d+\.\d+\.\d+""")),
            "could not parse PY_MAJOR/MINOR/MICRO_VERSION out of $patchlevel"
        )
    }

    private companion object {

        /** `python-multiplatform/`, found by walking up from wherever Gradle started the JVM. */
        val moduleDirectory: File by lazy {
            val marker = "src/commonMain/kotlin/python/native/ffi/EmbedAPI.kt"
            var candidate: File? = File(System.getProperty("user.dir")).absoluteFile
            while (candidate != null) {
                if (File(candidate, marker).isFile) return@lazy candidate
                val nested = File(candidate, "python-multiplatform")
                if (File(nested, marker).isFile) return@lazy nested
                candidate = candidate.parentFile
            }
            fail(
                "could not find python-multiplatform/$marker by walking up from " +
                    "${System.getProperty("user.dir")}; this test reads gradle.properties beside " +
                    "the sources and cannot run from a packaged artefact"
            )
        }

        val includeRoot: File get() = CPythonHeaders.includeRoot

        val patchlevel: File by lazy { File(includeRoot, "patchlevel.h") }

        /**
         * `pythonVersion` from the root `gradle.properties` -- the one variable the build derives
         * both the header include path and the linked library from.
         */
        val configuredPythonVersion: String by lazy {
            val properties = File(moduleDirectory.parentFile, "gradle.properties")
            assertTrue(properties.isFile, "no gradle.properties at $properties")
            val loaded = Properties().apply { properties.inputStream().use { load(it) } }
            loaded.getProperty("pythonVersion")
                ?: fail("gradle.properties at $properties declares no pythonVersion")
        }

        /**
         * `PY_MAJOR/MINOR/MICRO_VERSION` rather than `PY_VERSION`: the string form carries build
         * suffixes (the tree this test was written against read `"3.13.0+"`), and comparing those
         * to a plain `3.14.7` would fail for the wrong reason on any legitimate `+` build.
         */
        fun vendoredVersion(): String {
            assertTrue(patchlevel.isFile, "no patchlevel.h at $patchlevel")
            val text = patchlevel.readText()
            fun define(name: String): String =
                Regex("""^\s*#\s*define\s+$name\s+(\d+)\s*$""", RegexOption.MULTILINE)
                    .find(text)?.groupValues?.get(1)
                    ?: fail("no #define $name in $patchlevel")
            return "${define("PY_MAJOR_VERSION")}.${define("PY_MINOR_VERSION")}.${define("PY_MICRO_VERSION")}"
        }
    }
}
