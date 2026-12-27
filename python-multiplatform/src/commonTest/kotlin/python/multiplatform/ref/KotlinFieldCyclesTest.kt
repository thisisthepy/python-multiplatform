package python.multiplatform.ref

import python.multiplatform.ffi.KotlinFieldCycles
import python.multiplatform.ffi.ProxyTypeFactory
import python.multiplatform.ffi.PyObject
import python.multiplatform.ffi.Python3
import python.multiplatform.ffi.PythonTestFixture
import python.multiplatform.reflection.ClassLookup
import python.multiplatform.reflection.HandleTable
import python.multiplatform.reflection.ReflectedClass
import python.native.ffi.toRawValue
import kotlin.test.AfterTest
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertNotNull
import kotlin.test.assertNull
import kotlin.test.assertTrue

class KotlinFieldHolder(var held: PyObject? = null)

/**
 * SPEC M-3 on every target: what a Kotlin object holds in a `PyObject` field is not emptied by `gc.collect()`, also
 * when it leads back to the object's own proxy and Python has no other way to it (#737).
 */
class KotlinFieldCyclesTest {

    @AfterTest
    fun tearDown() {
        KotlinFieldCycles.visible = false
        HandleTable.releaseAll()
    }

    /** Builds holder -> list -> proxy -> holder, drops Python's names, collects, and says what is left of the list. */
    private fun collect(holder: KotlinFieldHolder): Pair<String, Long> {
        ClassLookup.register(
            ReflectedClass(
                name = KotlinFieldHolder::class.qualifiedName!!,
                memberNames = emptyList(),
                traverse = { obj, visit -> (obj as KotlinFieldHolder).held?.let { visit(it.pointer.toRawValue()) } },
            ),
        )
        assertTrue(ProxyTypeFactory.installGcBase(), "installGcBase failed")
        val handle = HandleTable.register(holder).raw
        Python3.exec("class _KfProxy(_pm_proxy_base): pass\n_kf = _KfProxy()\n_kf._pm_handle = $handle\n_kf_list = ['kept', _kf]")
        holder.held = Python3.eval("_kf_list")
        Python3.exec("import gc\ndel _kf, _kf_list\ngc.collect()")
        return holder.held.toString() to handle
    }

    @Test
    fun whatKotlinHoldsKeepsItsContent() = PythonTestFixture.withInterpreter {
        val holder = KotlinFieldHolder()
        val (list, handle) = collect(holder)
        assertTrue(list.startsWith("['kept', "), "gc.collect() emptied what a Kotlin field holds: $list")
        assertNotNull(HandleTable.resolveRaw(handle), "the proxy in the list lost its Kotlin object")

        // The known limit: only emptying the field ends the cycle.
        holder.held?.close()
        holder.held = null
        assertNull(HandleTable.resolveRaw(handle), "the cycle was broken by hand and still holds the object")
    }

    /** The control: with the fields shown to CPython this very cycle is taken apart, so the test above can fail. */
    @Test
    fun theSameCycleIsEmptiedWhenTheFieldsAreVisible() = PythonTestFixture.withInterpreter {
        KotlinFieldCycles.visible = true
        val holder = KotlinFieldHolder()
        assertEquals("[]", collect(holder).first)
        holder.held?.close()
        holder.held = null
    }
}
