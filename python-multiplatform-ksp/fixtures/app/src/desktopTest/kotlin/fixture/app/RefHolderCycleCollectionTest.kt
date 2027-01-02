package fixture.app

import fixture.library.ClickTarget
import fixture.library.RefHolder
import python.multiplatform.ffi.Python3
import python.multiplatform.ffi.upcall.PythonProxySource
import python.multiplatform.ffi.upcall.UpcallBootstrap
import python.multiplatform.generated.FunctionTable
import python.multiplatform.reflection.ClassLookup
import python.multiplatform.reflection.HandleTable
import python.multiplatform.reflection.UpcallTable
import kotlin.test.AfterTest
import kotlin.test.BeforeTest
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertTrue

/**
 * What happens to a cycle that closes through a Kotlin object's own `PyObject` field (SPEC M-3, #737): the collector
 * leaves it, because Kotlin may hold the object too. The history below is of the time when it was freed.
 *
 * ROADMAP §7's last open item, proved against a *real* KSP-exposed class rather than the
 * hand-built proxy `CycleCollectionTest` (python-multiplatform desktopTest) constructs through
 * direct C-API calls.
 *
 * `fixture.library.RefHolder(var primary: PyObject?, var secondary: PyObject?)` was written
 * specifically to exercise the generator's `tp_traverse` field-detection path
 * (`GeneratedTableTest.aClassWithPyObjectFieldsGetsAGeneratedTraverseThatVisitsTheirRawPointers`
 * proves the generator's half). What that test does not prove is whether the *rendered proxy
 * class* -- `PythonProxySource`'s `class RefHolder(_PmObject):` -- ever lets CPython's collector
 * reach that traverse function at all. It does not: `_PmObject` is a plain Python class with no
 * `tp_traverse` override, so a cycle that closes only through the Kotlin object's own `primary`
 * field (as opposed to through a Python-visible attribute) is invisible to `gc.collect()` and
 * leaks forever. `ProxyHandleLifetimeTest.aProxyInsideAReferenceCycleStillGivesItsHandleBackWhen...`
 * does not catch this: its cycle (`c.box -> box -> c`) closes entirely through ordinary Python
 * attributes that `subtype_traverse` already walks, so it passes today without exercising the gap
 * at all.
 *
 * This test builds the cycle the other one cannot: `_rh.primary = [_rh]`, a reference back to
 * `_rh` stored inside a plain Python list that only the *Kotlin* object's own field points at.
 * The edge `list -> _rh` is ordinary and every collector already walks it; the edge that decides
 * this test is `_rh -> (opaque handle) -> Kotlin field -> list`, which no Python-visible attribute
 * carries. (A direct `_rh.primary = _rh` was tried first and hit a different, pre-existing bug:
 * `_pm_unwrap` unwrapped *any* `_PmObject`-derived argument to its raw handle before a call, which
 * is right for an owned-result argument but wrong for a `PyObject`-typed parameter -- passing `_rh`
 * itself resolved to the underlying Kotlin object and failed the property's own cast. That bug is
 * fixed and [ProxyObjectArgumentTest] pins both sides of it: the unwrapping decision is now made
 * when the call is rendered, from the parameter's declared Kotlin type. The `list` stays here
 * regardless -- it is what makes the cycle's only edge back to `_rh` live on the Kotlin heap, which
 * is the whole point of this test and is not something the direct assignment would show.)
 */
class RefHolderCycleCollectionTest {

    @BeforeTest
    fun install() {
        Python3.initialize(silent = true)
        UpcallTable.clear()
        HandleTable.releaseAll()
        UpcallTable.install(FunctionTable.fragments)
        check(UpcallBootstrap.publishToGlobals()) { "UpcallBootstrap.publishToGlobals() failed" }
        PythonProxySource.install()
    }

    @AfterTest
    fun cleanup() {
        Python3.exec("import gc\n_rh = None\ngc.collect()")
        UpcallTable.clear()
        HandleTable.releaseAll()
    }

    private fun settledBaseline(): Int {
        Python3.exec("import gc\n_rh = None\ngc.collect()")
        return HandleTable.liveCount
    }

    @Test
    fun aSelfCycleThroughAKotlinFieldIsNotFreedUntilTheFieldIsEmptied() {
        assertTrue(
            ClassLookup.require("fixture.library.RefHolder").hasTraverse,
            "premise: RefHolder must carry a generated traverse function or this proves nothing",
        )

        val baseline = settledBaseline()

        // The cycle: _rh (a Python proxy) -> its own _pm_handle -> the Kotlin RefHolder object ->
        // .primary (a PyObject field) -> a plain list -> back to _rh. Nothing here is reachable
        // from _rh through an ordinary Python attribute -- the only edge back to _rh's Kotlin
        // object lives on the Kotlin heap, invisible to a traverse that does not reach it.
        Python3.exec(
            """
            from fixture.library import RefHolder
            _rh = RefHolder(None, None)
            _rh.primary = [_rh]
            """.trimIndent(),
        )
        assertEquals(
            baseline + 1, HandleTable.liveCount,
            "constructing one RefHolder must root exactly one Kotlin object",
        )

        val held = HandleTable.resolveRaw(Python3.eval("_rh._pm_handle").toString().toLong()) as RefHolder
        Python3.exec("_rh = None\nimport gc\ngc.collect()")
        assertEquals(
            baseline + 1, HandleTable.liveCount,
            "the collector cannot know whether Kotlin holds the object too, so it must leave the cycle (SPEC M-3, #737)",
        )

        held.primary!!.close()
        held.primary = null
        assertEquals(baseline, HandleTable.liveCount, "emptying the field must free the object")
    }

    /**
     * The same cycle while Kotlin still holds the object. What Kotlin can reach is not garbage: the list in
     * `primary` must keep its content, whether or not Python has a name left for the proxy.
     */
    @Test
    fun aCycleWhoseObjectKotlinStillHoldsKeepsItsPythonSide() {
        settledBaseline()
        Python3.exec(
            """
            from fixture.library import RefHolder
            _rh = RefHolder(None, None)
            _rh.primary = [_rh, "kept"]
            """.trimIndent(),
        )
        val handle = Python3.eval("_rh._pm_handle").toString().toLong()
        val held = HandleTable.resolveRaw(handle) as RefHolder  // as a Kotlin singleton would hold it

        Python3.exec("_rh = None\nimport gc\ngc.collect()")

        assertTrue(
            held.primary.toString().endsWith("'kept']"),
            "gc.collect() emptied a list that Kotlin still reaches through RefHolder.primary: ${held.primary}",
        )
        held.primary = null
    }

    /**
     * CPython runs the finalisers of a cycle before it looks whether the cycle survives, so keeping the object alive is not
     * enough: an object in use must not be closed either (docs/design/object-lifetime.md, why weak handles are refused).
     */
    @Test
    fun whatKotlinStillHoldsIsNotFinalised() {
        settledBaseline()
        Python3.exec(
            """
            import gc, weakref
            from fixture.library import RefHolder
            class _File:
                def __del__(self): _ran.append("__del__")
            _ran = []
            _rh = RefHolder(None, None)
            _rh.primary = _file = _File()
            _file.owner = _rh
            weakref.finalize(_file, _ran.append, "weakref.finalize")
            _listeners = weakref.WeakSet([_file])
            """.trimIndent(),
        )
        val handle = Python3.eval("_rh._pm_handle").toString().toLong()
        val held = HandleTable.resolveRaw(handle) as RefHolder

        Python3.exec("_rh = _file = None\nfor _ in range(3): gc.collect()")

        assertEquals("[]", Python3.eval("_ran").toString(), "a finaliser ran on an object that Kotlin still holds")
        assertEquals("1", Python3.eval("len(_listeners)").toString(), "its weak references were cleared")
        held.primary = null
    }

    /**
     * The same with a callback: its closure names the proxy, as a handler does that changes the widget it sits on.
     * Only a field declared as `PyObject` is concerned. A Kotlin function type is not a field `tp_traverse` knows.
     */
    @Test
    fun aCallbackKotlinHoldsKeepsItsClosure() {
        settledBaseline()
        Python3.exec(
            """
            from fixture.library import RefHolder
            def _make():
                button = RefHolder(None, None)
                def clicked():
                    return button is not None
                button.primary = clicked
                return button
            _rh = _make()
            """.trimIndent(),
        )
        val held = HandleTable.resolveRaw(Python3.eval("_rh._pm_handle").toString().toLong()) as RefHolder

        Python3.exec("_rh = None\nimport gc\ngc.collect()")

        val callback = held.primary!!
        // Looked at before the call: calling a function whose closure was cleared can end the process.
        assertTrue(
            callback.getAttr("__closure__").toString().startsWith("(<cell"),
            "gc.collect() cleared the closure of a callback Kotlin still holds",
        )
        assertEquals("True", callback().toString())
        held.primary = null
    }

    /**
     * The same button with a callback of a Kotlin function type, as UI code declares it. No traverse function names
     * such a field, so the collector never cleared it: this holds with `KotlinFieldCycles` switched on as well.
     */
    @Test
    fun aCallbackOfAKotlinFunctionTypeKeepsItsClosureEitherWay() {
        assertFalse(ClassLookup.require("fixture.library.ClickTarget").hasTraverse)
        for (visible in listOf(true, false)) {
            fieldsVisible(visible)
            try {
                settledBaseline()
                Python3.exec(
                    """
                    from fixture.library import ClickTarget
                    clicks = []
                    def _make():
                        button = ClickTarget()
                        def clicked():
                            clicks.append(button is not None)
                        button.clickedBy(clicked)
                        return button
                    _rh = _make()
                    """.trimIndent(),
                )
                val held = HandleTable.resolveRaw(Python3.eval("_rh._pm_handle").toString().toLong()) as ClickTarget

                Python3.exec("_rh = None\nimport gc\ngc.collect()")

                held.onClick()
                assertEquals("[True]", Python3.eval("clicks").toString(), "fields visible: $visible")
            } finally {
                fieldsVisible(false)
            }
        }
    }

    /** `KotlinFieldCycles.visible`, which is internal to another module. */
    private fun fieldsVisible(on: Boolean) {
        val switch = Class.forName("python.multiplatform.ffi.KotlinFieldCycles")
        switch.getMethod("setVisible", Boolean::class.java).invoke(switch.getField("INSTANCE").get(null), on)
    }

    /** Negative control: no cycle, so refcounting alone -- not tp_traverse -- must release it. */
    @Test
    fun aNonCyclicRefHolderIsReleasedByOrdinaryRefcountingAlone() {
        val baseline = settledBaseline()

        Python3.exec(
            """
            from fixture.library import RefHolder
            _rh = RefHolder(None, None)
            """.trimIndent(),
        )
        assertEquals(baseline + 1, HandleTable.liveCount)

        // No gc.collect() here on purpose: if this needed the collector to run, the cycle-closing
        // test above would prove nothing about the ordinary path being intact.
        Python3.exec("_rh = None")
        assertEquals(
            baseline, HandleTable.liveCount,
            "an object with no cycle must be released by refcounting alone",
        )
    }

    /** Negative control: an unregistered class's proxy is unaffected -- nothing here should ever
     * touch the ordinary (non-`hasTraverse`) proxy shape. */
    @Test
    fun anOrdinaryClassWithNoPyObjectFieldsKeepsRenderingOnTheOldOwner() {
        val source = PythonProxySource.render(UpcallTable.entries(), ClassLookup.all())
        assertTrue(
            source.contains("class Counter(_PmObject):"),
            "Counter has no PyObject-typed field, so hasTraverse is false and it must keep the " +
                "plain owner -- changing this would widen the blast radius far past RefHolder:\n$source",
        )
    }
}
