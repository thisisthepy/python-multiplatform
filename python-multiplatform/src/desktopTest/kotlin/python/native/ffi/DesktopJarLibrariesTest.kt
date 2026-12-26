package python.native.ffi

import java.io.File
import java.util.zip.ZipFile
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertNotNull
import kotlin.test.assertTrue

/**
 * SPEC L-9a (#729): the desktop jar holds no native library. CPython is loaded from the prefix its
 * standard library is in, and a copy for four platforms was 30.9 of the jar's 33.3 MB.
 */
class DesktopJarLibrariesTest {
    @Test
    fun theJarHoldsNoNativeLibrary() {
        val path = assertNotNull(System.getProperty("pm.desktopJar"), "desktopTest must depend on desktopJar")
        assertTrue(File(path).isFile, "desktop jar not built: $path")
        val names = ZipFile(path).use { zip -> zip.entries().asSequence().map { it.name }.toList() }
        assertTrue(names.any { it.endsWith(".class") }, "$path holds no class")
        val native = Regex("""\.(so(\.\d+)*|dylib|dll)$""")
        assertEquals(emptyList(), names.filter { it.startsWith("lib/") || native.containsMatchIn(it) })
    }

    /** What this JVM runs on: nothing on the test's class path supplies the library either. */
    @Test
    fun theClassPathHoldsNoLibPython() {
        val platforms = listOf("macos-aarch64", "macos-x86_64", "linux-x86_64", "windows-x86_64")
        assertEquals(emptyList(), platforms.filter { javaClass.getResource("/lib/$it") != null })
    }
}
