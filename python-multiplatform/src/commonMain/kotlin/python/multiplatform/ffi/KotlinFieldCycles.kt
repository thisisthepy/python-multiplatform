package python.multiplatform.ffi

/**
 * Whether the proxy type's `tp_traverse` shows CPython the `PyObject` fields of the Kotlin object behind a proxy.
 *
 * It does not, on any target (SPEC M-3, issue #737). `tp_traverse` cannot tell whether Kotlin code holds that object
 * as well. While it reported the fields regardless, `gc.collect()` took a list or a closure in such a field for
 * garbage and emptied it, although Kotlin could still reach it. Without the report a cycle that closes through a
 * Kotlin field is never freed, which loses memory and no data.
 *
 * The generated traverse functions stay, for a repair that knows who holds the object. The tests of the slots
 * themselves switch this on.
 */
internal object KotlinFieldCycles {
    var visible: Boolean = false
}
