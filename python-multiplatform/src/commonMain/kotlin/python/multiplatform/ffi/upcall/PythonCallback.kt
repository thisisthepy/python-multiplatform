package python.multiplatform.ffi.upcall

import python.multiplatform.ffi.PyObject
import python.multiplatform.ffi.withGIL
import python.multiplatform.reflection.TypeTag
import python.native.ffi.toNativePointer

/**
 * A Python callable in a Kotlin property or parameter of a function type (SPEC B-5d, #737), as generated code makes it:
 * `button.onClick = f` stores a lambda of the declared type around one of these.
 *
 * It owns [body]. No scope and no [python.multiplatform.reflection.HandleTable] entry holds it, so it lives as long as
 * Kotlin keeps the lambda: through any number of runs, from any thread. When Kotlin has dropped the lambda, [body]'s own
 * cleaner gives the reference back, once. That is at Kotlin's next collection and not at the assignment of another value,
 * since Kotlin code may have copied the function out of the property.
 *
 * @param types for each parameter, and last for the result, its [TypeTag]'s name and its Kotlin type.
 */
class PythonCallback(private val body: PyObject, private val types: List<Pair<String, String>>) {

    init {
        require(body.isCallable) { "expected a Python callable for a Kotlin function type" }
    }

    /**
     * Calls the Python callable. Answers what it returns as an argument of an upcall is read (`Long` for every integer
     * type, `Double` for both floating ones), or `null` for a function type that returns `Unit`. What the callable raises
     * is thrown as a [python.multiplatform.ffi.exceptions.PyException].
     */
    fun call(vararg values: Any?): Any? = withGIL {
        val arguments = ArrayList<PyObject>(values.size)
        try {
            for (i in values.indices) arguments += argument(types[i], values[i])
            val returned = body(*arguments.toTypedArray())
            try {
                result(returned)
            } finally {
                returned.close()
            }
        } finally {
            for (argument in arguments) argument.close()
        }
    }

    /** One argument, as a function's result reaches Python: a Kotlin object in the proxy that releases its handle. */
    private fun argument(declared: Pair<String, String>, value: Any?): PyObject {
        val (tag, type) = declared
        val raw = PyObject(UpcallTrampoline.marshalResult(TypeTag.valueOf(tag), value).toNativePointer()!!, borrowed = false)
        if (value == null || value is PyObject || tag != TypeTag.OBJECT.name) return raw
        return PythonProxySource.owned(raw, type)
    }

    private fun result(returned: PyObject): Any? {
        val (tag, type) = types.last()
        if (tag == TypeTag.OBJECT.name && type != PY_OBJECT) {
            // A proxy stands for the Kotlin object its handle names.
            returned.getAttrOrNull("_pm_handle")?.let { handle ->
                try {
                    return UpcallTrampoline.toKotlin(TypeTag.OBJECT, handle.pointer, type)
                } finally {
                    handle.close()
                }
            }
        }
        return UpcallTrampoline.toKotlin(TypeTag.valueOf(tag), returned.pointer, type)
    }

    private companion object {
        const val PY_OBJECT = "python.multiplatform.ffi.PyObject"
    }
}
