package python.multiplatform.ffi.pythonx

import python.multiplatform.ffi.Python3
import python.multiplatform.ffi.upcall.UpcallBootstrap
import python.multiplatform.reflection.CallableKind
import python.multiplatform.reflection.ExposedCallable
import python.multiplatform.reflection.FunctionTableFragment
import python.multiplatform.reflection.HandleTable
import python.multiplatform.reflection.TypeTag
import python.multiplatform.reflection.UpcallTable
import kotlin.test.AfterTest
import kotlin.test.BeforeTest
import kotlin.test.Test
import kotlin.test.assertEquals

/**
 * SPEC B-5d (#737) for a class of a walked library, whose rows name the function type's signature.
 *
 * Red before: with no scope open the second run raised "this Python callable crossed into a Runnable / () -> Unit ... and
 * already ran", a function with arguments was refused, and with a scope open the callback ended with the scope.
 */
class CallbackPropertyAdapterTest {

    class Widget {
        var onClick: (() -> Unit)? = null
        var onDrag: ((Float) -> Unit)? = null
    }

    private val widget = Widget()

    private fun setter(name: String, type: String, set: (Any?) -> Unit) = ExposedCallable(
        name = "widgets.Widget.$name=",
        arity = 1,
        paramTypes = listOf(TypeTag.OBJECT),
        returnType = TypeTag.UNIT,
        kind = CallableKind.SETTER,
        paramNames = listOf("value"),
        paramTypeNames = listOf(type),
        returnTypeName = "kotlin.Unit",
        receiverTypeName = "widgets.Widget",
        paramHasDefault = listOf(false),
    ) { args -> set(args[1]) }

    private fun getter(name: String, type: String, get: () -> Any?) = ExposedCallable(
        name = "widgets.Widget.$name",
        arity = 0,
        paramTypes = emptyList(),
        returnType = TypeTag.OBJECT,
        kind = CallableKind.GETTER,
        paramNames = emptyList(),
        paramTypeNames = emptyList(),
        returnTypeName = type,
        receiverTypeName = "widgets.Widget",
    ) { get() }

    private val fragment = object : FunctionTableFragment {
        override val moduleName: String = "test_callback_property"

        @Suppress("UNCHECKED_CAST")
        override fun entries(): List<ExposedCallable> = listOf(
            ExposedCallable(
                name = "widgets.theWidget",
                arity = 0,
                paramTypes = emptyList(),
                returnType = TypeTag.OBJECT,
                paramNames = emptyList(),
                paramTypeNames = emptyList(),
                returnTypeName = "widgets.Widget",
                paramHasDefault = emptyList(),
            ) { widget },
            getter("onClick", CLICK) { widget.onClick },
            setter("onClick", CLICK) { widget.onClick = it as (() -> Unit)? },
            getter("onDrag", DRAG) { widget.onDrag },
            setter("onDrag", DRAG) { widget.onDrag = it as ((Float) -> Unit)? },
        )
    }

    @BeforeTest
    fun install() {
        Python3.initialize(silent = true)
        UpcallTable.clear()
        HandleTable.releaseAll()
        UpcallTable.install(listOf(fragment))
        check(UpcallBootstrap.publishToGlobals()) { "UpcallBootstrap.publishToGlobals() failed" }
        PythonxAdapter.install()
        Python3.exec(
            """
            import gc, sys
            from widgets import theWidget
            _hits = []
            # An object, not a function: a free-threaded build does not count every reference to a function.
            class _Callback:
                def __call__(self, *values):
                    _hits.append(values)
            _f = _Callback()
            _w = theWidget()
            """.trimIndent(),
        )
    }

    @AfterTest
    fun cleanup() {
        Python3.exec("_w = _f = _hits = None\ngc.collect()")
        UpcallTable.clear()
        HandleTable.releaseAll()
    }

    private fun hits(): String = Python3.eval("repr(_hits)").toString()

    private fun references(): Int = Python3.eval("sys.getrefcount(_f)").toString().toInt()

    @Test
    fun aCallbackRunsAnyNumberOfTimesWithNoScopeOpen() {
        val roots = HandleTable.liveCount
        Python3.exec("_w.onClick = _f\n_w.onDrag = _f")
        assertEquals(roots, HandleTable.liveCount, "the property alone holds the function")
        repeat(3) { widget.onClick!!() }
        widget.onDrag!!(1.5f)
        assertEquals("[(), (), (), (1.5,)]", hits())
    }

    @Test
    fun aCallbackSetInsideAScopeOutlivesIt() {
        val scope = PythonCallables.newScope()
        PythonCallables.withScope(scope) { Python3.exec("_w.onClick = _f") }
        widget.onClick!!()
        scope.close()
        widget.onClick!!()
        assertEquals("[(), ()]", hits())
    }

    @Test
    fun anOverwrittenCallbackIsReleasedOnce() {
        val before = references()
        Python3.exec("_w.onClick = _f")
        assertEquals(before + 1, references())
        Python3.exec("_w.onClick = None")
        val end = System.nanoTime() + 20_000_000_000
        while (references() != before && System.nanoTime() < end) {
            System.gc()
            Thread.sleep(20)
        }
        repeat(5) { System.gc(); Thread.sleep(20) }
        assertEquals(before, references())
    }

    private companion object {
        const val CLICK = "kotlin.Function0()->kotlin.Unit"
        const val DRAG = "kotlin.Function1(kotlin.Float)->kotlin.Unit"
    }
}
