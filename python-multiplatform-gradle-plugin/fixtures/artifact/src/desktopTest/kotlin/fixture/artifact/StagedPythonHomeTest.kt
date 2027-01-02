package fixture.artifact

import org.junit.Assume.assumeTrue
import python.multiplatform.ffi.Python3
import java.io.File
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertTrue

/**
 * SPEC L-4, end to end: this module applies the bindings plugin and sets no `PYTHONHOME`, so the interpreter of
 * its tests runs on the prefix that `stagePythonHome` downloaded, checked and unpacked.
 */
class StagedPythonHomeTest {

    @Test
    fun theInterpreterRunsOnTheStagedPrefix() {
        val home = File(requireNotNull(System.getenv("PYTHONHOME")) { "the plugin set no PYTHONHOME for this test task" })
        // `<Gradle user home>/<cache>/<version>+<release>-freethreaded/<platform>/python`. Somebody who runs the
        // build with a PYTHONHOME of their own keeps it, and then there is nothing staged to look at.
        val staged = home.name == "python" && "-freethreaded" in home.parentFile.parentFile.name
        assumeTrue("PYTHONHOME is the user's own ($home): nothing staged", staged)
        assertTrue(home.isDirectory, "$home is not there")

        Python3.initialize(silent = true)
        Python3.exec(
            """
            import encodings, os, sys, sysconfig
            _home = os.path.realpath(os.environ["PYTHONHOME"])
            assert os.path.realpath(sys.prefix) == _home, (sys.prefix, _home)
            assert os.path.realpath(encodings.__file__).startswith(_home + os.sep), encodings.__file__
            assert sysconfig.get_config_var("Py_GIL_DISABLED"), "not the free-threaded build"
            """.trimIndent(),
        )
        val embedded = requireNotNull(Python3::class.java.getResource("/META-INF/python-multiplatform/python.properties")).readText()
        val version = home.parentFile.parentFile.name.substringBefore('+')
        assertEquals("pythonVersion=$version", embedded.lines().first(), "the staged version is not the one this library embeds")
    }
}
