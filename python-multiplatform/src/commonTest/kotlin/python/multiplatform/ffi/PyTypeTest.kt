package python.multiplatform.ffi

import python.multiplatform.ffi.exceptions.PyException
import python.multiplatform.ffi.exceptions.errors.PyTypeError
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertTrue

/**
 * Functional tests for [PyType]: name/base-type introspection, MRO,
 * `isInstance`/`isSubtypeOf`, construction via `invoke`, and the `__dict__`
 * namespace.
 *
 * This header used to say the members were `TODO` stubs expected to fail with
 * [NotImplementedError]. They are all implemented now, so every test here is a
 * regression test and any failure is a real one.
 */
class PyTypeTest {

    @Test
    fun nameReflectsThePythonTypeName() = PythonTestFixture.withInterpreter {
        val intType = PythonTestFixture.eval("42").Type
        assertEquals("int", intType.name)

        val strType = PythonTestFixture.eval("'x'").Type
        assertEquals("str", strType.name)
    }

    @Test
    fun baseTypeOfIntIsObject() = PythonTestFixture.withInterpreter {
        val intType = PythonTestFixture.eval("42").Type
        assertEquals("object", intType.baseType.name)
    }

    @Test
    fun baseTypesOfBoolIncludesInt() = PythonTestFixture.withInterpreter {
        val boolType = PythonTestFixture.eval("True").Type
        val baseNames = boolType.baseTypes.map { it.name }
        assertTrue("int" in baseNames, "expected bool.__bases__ to include int, got $baseNames")
    }

    @Test
    fun mroOfBoolIncludesIntAndObject() = PythonTestFixture.withInterpreter {
        val boolType = PythonTestFixture.eval("True").Type
        val mroNames = boolType.mro.map { it.name }
        assertTrue(mroNames.containsAll(listOf("bool", "int", "object")), "expected bool.__mro__ to include bool/int/object, got $mroNames")
    }

    @Test
    fun isSubtypeOfReflectsPythonSubclassing() = PythonTestFixture.withInterpreter {
        val boolType = PythonTestFixture.eval("True").Type
        val intType = PythonTestFixture.eval("42").Type
        assertTrue(boolType.isSubtypeOf(intType), "bool should be a subtype of int in Python")
    }

    @Test
    fun isInstanceRecognisesActualInstances() = PythonTestFixture.withInterpreter {
        val intType = PythonTestFixture.eval("42").Type
        val fortyTwo = PythonTestFixture.eval("42")
        val hello = PythonTestFixture.eval("'hello'")
        assertTrue(intType.isInstance(fortyTwo))
        assertTrue(!intType.isInstance(hello))
    }

    @Test
    fun invokeConstructsANewInstance() = PythonTestFixture.withInterpreter {
        val intType = PythonTestFixture.eval("42").Type
        val result = intType.invoke(PythonTestFixture.eval("'7'"))
        assertEquals("7", result.toString())
    }

    @Test
    fun castRaisesForIncompatibleObjects() = PythonTestFixture.withInterpreter {
        val intType = PythonTestFixture.eval("42").Type
        val notAnInt = PythonTestFixture.eval("'not an int'")
        assertFailsWith<PyTypeError> {
            intType.cast(notAnInt)
        }
    }

    /**
     * `type.__dict__` is a **`mappingproxy`**, not a `dict`. Handing that pointer to a [PyDict]
     * is not merely inelegant, it is actively corrupting: `PyDict_Size`/`PyDict_Items` reject a
     * non-dict with `PyErr_BadInternalCall()`, so every read returns a sentinel (`-1`/`NULL`)
     * *and leaves the error indicator set* for whatever Python call runs next -- the same class
     * of silent poisoning the `*OrNull` helpers on [PyObject] exist to avoid.
     *
     * The names asserted here are the ones the probe class declares, so this fails both if the
     * mapping comes back empty (the sentinel path) and if it is somebody else's namespace.
     */
    @Test
    fun dictExposesTheTypesOwnNamespace() = PythonTestFixture.withInterpreter {
        Python3.exec(
            """
            class PyTypeDictProbe:
                probe_marker = 7
                def probe_method(self):
                    return 1
            py_type_dict_probe_instance = PyTypeDictProbe()
            """.trimIndent()
        )
        val probeType = PythonTestFixture.eval("py_type_dict_probe_instance").Type
        assertEquals("PyTypeDictProbe", probeType.name)

        val namespace = probeType.dict
        val keyNames = namespace.keys.map { it.toString() }
        assertTrue(
            keyNames.containsAll(listOf("probe_marker", "probe_method")),
            "expected PyTypeDictProbe.__dict__ to carry the names the class declares, got $keyNames"
        )
        assertEquals(
            keyNames.size, namespace.size,
            "size must agree with the entries actually readable; a mismatch means PyDict_Size " +
                "returned its -1 error sentinel"
        )
    }

    /**
     * A read of `__dict__` must not leave the error indicator set. If it does, the *next*
     * unrelated Python call is the one that fails, which is why this asserts on a call made
     * afterwards rather than on the read itself.
     */
    @Test
    fun readingDictLeavesNoPendingError() = PythonTestFixture.withInterpreter {
        val intType = PythonTestFixture.eval("42").Type
        val namespace = intType.dict
        assertTrue(namespace.size > 0, "int.__dict__ is not empty")
        // Would surface the leftover SystemError from PyErr_BadInternalCall if one were pending.
        assertEquals("3", PythonTestFixture.eval("1 + 2").toString())
    }

    /** An Enum class and an ABC have a metaclass of their own, derived from `type`. */
    @Test
    fun typeOfAnInstanceWhoseClassHasAMetaclass() = PythonTestFixture.withInterpreter {
        val color = PythonTestFixture.eval("__import__('enum').Enum('ProbeColor', 'RED GREEN').RED").Type
        assertEquals("ProbeColor", color.name)
        assertEquals("EnumType", color.Type.name)
        assertEquals("type", color.Type.Type.name)

        val abstract = PythonTestFixture.eval("type(__import__('abc').ABC)('ProbeAbc', (__import__('abc').ABC,), {})()").Type
        assertEquals("ProbeAbc", abstract.name)
        assertEquals("ABCMeta", abstract.Type.name)
    }

    /** A class named `type`, and an object that claims to be a type through `__class__`, are not types. */
    @Test
    fun anObjectThatOnlyLooksLikeATypeIsRefused() = PythonTestFixture.withInterpreter {
        for (expr in listOf(
            "42",
            "type('type', (), {})()",
            "type('Claims', (), {'__class__': property(lambda self: type)})()",
        )) {
            val obj = PythonTestFixture.eval(expr)
            // getInstance takes over a reference only when it accepts the object: a refusal leaves `obj` as it was
            assertFailsWith<PyException>(expr) { PyType.getInstance(obj.pointer) }
        }
        assertEquals("3", PythonTestFixture.eval("1 + 2").toString())
    }

    /** `iter(Color)`: the members, in definition order. */
    @Test
    fun getIteratorWalksTheMembersOfAnEnumType() = PythonTestFixture.withInterpreter {
        val color = PythonTestFixture.eval("__import__('enum').Enum('ProbeColor', 'RED GREEN').RED").Type
        val names = mutableListOf<String>()
        for (member in color.getIterator()) names += member.toString()
        assertEquals(listOf("ProbeColor.RED", "ProbeColor.GREEN"), names)
    }

    /** `iter(list)` is a TypeError: a type is not iterable because its instances are. */
    @Test
    fun getIteratorOfATypeThatIsNotIterableThrows() = PythonTestFixture.withInterpreter {
        val listType = PythonTestFixture.eval("[]").Type
        assertFailsWith<PyTypeError> { listType.getIterator() }
        assertEquals("3", PythonTestFixture.eval("1 + 2").toString())
    }
}
