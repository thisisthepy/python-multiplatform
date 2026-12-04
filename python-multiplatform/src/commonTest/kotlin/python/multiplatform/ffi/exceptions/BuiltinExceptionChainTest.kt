package python.multiplatform.ffi.exceptions

import python.multiplatform.ffi.Python3
import python.multiplatform.ffi.PythonTestFixture
import python.multiplatform.ffi.exceptions.errors.BuiltinExceptions
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertTrue

/**
 * #524: the Kotlin superclass chain of every `Py<Name>` mirror equals CPython's `__mro__`. Each class
 * is a raised instance's class; for every pair (instance of A, mirror B) `is` must hold exactly when
 * B's name is in A's `__mro__`. `Exception` and `BaseException` have no mirror (both are [PyException]).
 */
class BuiltinExceptionChainTest {

    private val constructors = mapOf(
        "UnicodeDecodeError" to "UnicodeDecodeError('utf-8', b'', 0, 1, 'x')",
        "UnicodeEncodeError" to "UnicodeEncodeError('utf-8', '', 0, 1, 'x')",
        "UnicodeTranslateError" to "UnicodeTranslateError('', 0, 1, 'x')",
        "BaseExceptionGroup" to "BaseExceptionGroup('g', [KeyboardInterrupt()])",
        "ExceptionGroup" to "ExceptionGroup('g', [ValueError()])",
    )

    @Test
    fun theKotlinSuperclassChainOfEveryBuiltinExceptionMatchesItsPythonMro() = PythonTestFixture.withInterpreter {
        val names = BuiltinExceptions.names
        val mros = PythonTestFixture.eval(
            "'\\n'.join(n + ':' + ','.join(c.__name__ for c in v.__mro__) " +
                "for n, v in vars(__import__('builtins')).items() " +
                "if isinstance(v, type) and issubclass(v, BaseException) and n == v.__name__)",
        ).use { it.toString().lines() }.associate { it.substringBefore(':') to it.substringAfter(':').split(',') }

        val instances = names.associateWith { name ->
            assertFailsWith<PyException> { Python3.exec("raise ${constructors[name] ?: "$name()"}") }
        }
        for ((name, instance) in instances) {
            val mro = mros.getValue(name)
            for ((other, sample) in instances) {
                assertEquals(
                    other in mro,
                    sample::class.isInstance(instance),
                    "Py$name is Py$other, Python mro of $name = $mro",
                )
            }
            assertEquals(listOf("BaseException", "object"), mro.takeLast(2), "$name mro ends at BaseException, object")
        }
    }
}
