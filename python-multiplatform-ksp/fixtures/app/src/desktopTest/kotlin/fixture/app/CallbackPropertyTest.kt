package fixture.app

import fixture.library.Button
import fixture.library.onQuit
import python.multiplatform.ffi.Python3
import python.multiplatform.ffi.exceptions.PyException
import python.multiplatform.ffi.pythonx.PythonxAdapter
import python.multiplatform.ffi.upcall.PythonProxySource
import python.multiplatform.ffi.upcall.UpcallBootstrap
import python.multiplatform.generated.FunctionTable
import python.multiplatform.reflection.HandleTable
import python.multiplatform.reflection.UpcallTable
import kotlin.concurrent.thread
import kotlin.test.AfterTest
import kotlin.test.BeforeTest
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertTrue

/**
 * SPEC B-5d (#737): a Python callable in a property or a parameter of a function type of a class bound by KSP.
 *
 * Red before: `b.onClick = f` raised "python.multiplatform.ffi.PyObject cannot be cast to kotlin.jvm.functions.Function0".
 */
class CallbackPropertyTest {

    @BeforeTest
    fun install() {
        Python3.initialize(silent = true)
        UpcallTable.clear()
        HandleTable.releaseAll()
        UpcallTable.install(FunctionTable.fragments)
        check(UpcallBootstrap.publishToGlobals()) { "UpcallBootstrap.publishToGlobals() failed" }
        PythonProxySource.install()
        Python3.exec(
            """
            import gc, sys
            from fixture.library import Button, Counter
            _hits = []
            # An object, not a function: a free-threaded build does not count every reference to a function.
            class _Callback:
                def __call__(self, *values):
                    _hits.append(values)
            _f = _Callback()
            _b = Button()
            """.trimIndent(),
        )
    }

    @AfterTest
    fun cleanup() {
        onQuit = null
        Python3.exec("_b = _f = _hits = None\ngc.collect()")
        UpcallTable.clear()
        HandleTable.releaseAll()
    }

    private val button: Button
        get() = HandleTable.resolveRaw(Python3.eval("_b._pm_handle").toString().toLong()) as Button

    private fun hits(): String = Python3.eval("repr(_hits)").toString()

    private fun references(): Int = Python3.eval("sys.getrefcount(_f)").toString().toInt()

    /** Kotlin gives a reference back when it collects its holder: collect until the count is [expected]. */
    private fun assertReferences(expected: Int, message: String) {
        val end = System.nanoTime() + 20_000_000_000
        while (references() != expected && System.nanoTime() < end) {
            System.gc()
            Thread.sleep(20)
        }
        assertEquals(expected, references(), message)
    }

    @Test
    fun aCallbackRunsOnEveryClick() {
        Python3.exec("_b.onClick = _f\n_b.click()\n_b.click()")
        button.click()
        System.gc()
        thread { button.click() }.join()
        assertEquals("[(), (), (), ()]", hits())
    }

    @Test
    fun theArgumentsArriveAsPythonValues() {
        Python3.exec("_b.onMove = _f\n_b.move(3, 1.5, 'a')\n_b.move(-1, None, 'b')")
        assertEquals("[(3, 1.5, 'a'), (-1, None, 'b')]", hits())
    }

    @Test
    fun aKotlinObjectArrivesInItsProxyAndIsReleasedWithIt() {
        Python3.exec("_c = Counter(5)\n_b.onCount = lambda c: _hits.append((type(c) is Counter, c.count))")
        val before = HandleTable.liveCount
        Python3.exec("_b.count(_c)\n_b.count(_c)\ngc.collect()")
        assertEquals("[(True, 5), (True, 5)]", hits())
        assertEquals(before, HandleTable.liveCount, "the proxies of the arguments must give their handles back")
        Python3.exec("_c = None")
    }

    @Test
    fun aPropertyOutsideAClassTakesACallable() {
        Python3.exec("import fixture.library\nfixture.library.onQuit = _f")
        onQuit!!.invoke()
        onQuit!!.invoke()
        assertEquals("[(), ()]", hits())
    }

    @Test
    fun anOverwrittenCallbackIsReleasedOnce() {
        val before = references()
        Python3.exec("_b.onClick = _f")
        assertEquals(before + 1, references(), "the property must hold the callable")
        Python3.exec("_b.onClick = lambda: None")
        assertReferences(before, "the callable that was replaced must be released")
        repeat(5) { System.gc(); Thread.sleep(20) }
        assertEquals(before, references(), "and only once")
    }

    @Test
    fun aCallbackSetToNoneOnAnotherThreadIsReleasedOnce() {
        val before = references()
        thread { Python3.exec("_b.onClick = _f") }.join()
        Python3.exec("_b.click()")
        thread { Python3.exec("_b.onClick = None") }.join()
        assertReferences(before, "the callable must be released")
        repeat(5) { System.gc(); Thread.sleep(20) }
        assertEquals(before, references(), "and only once")
        Python3.exec("_b.click()")
        assertEquals("[()]", hits())
    }

    /** Why the release waits for the collection: the function may live on outside the property. */
    @Test
    fun aCopyOfTheFunctionOutlivesTheProperty() {
        val before = references()
        Python3.exec("_b.onClick = _f")
        var copy: (() -> Unit)? = button.onClick
        Python3.exec("_b.onClick = None")
        repeat(5) { System.gc(); Thread.sleep(20) }
        copy!!.invoke()
        assertEquals("[()]", hits())
        @Suppress("UNUSED_VALUE")
        copy = null
        assertReferences(before, "the copy's end must release the callable")
    }

    @Test
    fun aKotlinFunctionStillFillsTheProperty() {
        Python3.exec("_b.onClick = _f\n_d = Button()\n_d.onClick = _b.onClick\n_d.click()\n_d = None")
        assertEquals("[()]", hits())
    }

    @Test
    fun whatIsNotCallableIsRefusedAndTheOldCallbackStays() {
        val error = assertFailsWith<Exception> { Python3.exec("_b.onClick = 'no'") }
        assertTrue("callable" in error.message.orEmpty(), error.message)
        Python3.exec("_b.onClick = _f")
        assertFailsWith<Exception> { Python3.exec("_b.onClick = []") }
        Python3.exec("_b.click()")
        assertEquals("[()]", hits())
    }

    @Test
    fun aParameterAndAConstructorTakeACallableToo() {
        val before = references()
        Python3.exec("_b.listen(_f)\n_b.click()\n_b.click()\nfrom fixture.library import Dialog\n_c = Dialog(_f)\n_c.close()\n_c = None\n_b.onClick = None")
        assertEquals("[(), (), ()]", hits())
        assertReferences(before, "both must be released")
    }

    private val withResults = """
        from fixture.library import anyOf, applyToInt, applyToLong, countOf, joined
        _hits.append(applyToLong(3, lambda x: x * 10))
        _hits.append(applyToInt(3, lambda x: x + 1))
        _hits.append(applyToInt(3, lambda x: None))
        _hits.append(joined(lambda i, x: str(i) + ':' + str(x) + ' '))
        _hits.append(anyOf(lambda s: s == 'b'))
        _hits.append(countOf(lambda c: Counter(c.count + 4)))
    """.trimIndent()

    @Test
    fun aFunctionTypeWithAResultTakesACallable() {
        val before = HandleTable.liveCount
        Python3.exec(withResults)
        assertEquals("[300, '4', 'null', '1:0.5 2:1.5 ', True, 7]", hits())
        Python3.exec("gc.collect()")
        assertEquals(before, HandleTable.liveCount, "no handle may stay behind")
    }

    /** The same calls when the binding layer serves the module, which checks arguments itself. */
    @Test
    fun theBindingLayerLetsTheCallableThrough() {
        PythonxAdapter.install()
        Python3.exec(withResults)
        assertEquals("[300, '4', 'null', '1:0.5 2:1.5 ', True, 7]", hits())
    }

    @Test
    fun aResultOfAnotherTypeIsAnError() {
        Python3.exec("from fixture.library import applyToLong")
        assertFailsWith<Exception> { Python3.exec("applyToLong(3, lambda x: 'three')") }
        assertFailsWith<Exception> { Python3.exec("applyToLong(3, lambda x: None)") }
        Python3.exec("_hits.append(applyToLong(3, lambda x: x))")
        assertEquals("[3]", hits())
    }

    @Test
    fun whatTheCallbackRaisesIsAPyExceptionInKotlin() {
        Python3.exec("def _bad():\n    raise ValueError('for Kotlin')\n_b.onClick = _bad")
        var caught: Throwable? = null
        thread { caught = assertFailsWith<PyException> { button.click() } }.join()
        assertTrue("for Kotlin" in caught?.message.orEmpty(), caught.toString())
    }

    @Test
    fun whatTheCallbackRaisesReachesTheCaller() {
        Python3.exec(
            """
            def _bad():
                raise ValueError('from the callback')
            _b.onClick = _bad
            try:
                _b.click()
            except ValueError as e:
                _hits.append(str(e))
            """.trimIndent(),
        )
        assertEquals("['from the callback']", hits())
    }
}
