package python.multiplatform.gradle

import groovy.json.JsonSlurper
import org.gradle.api.GradleException

/*
 * Kotlin wrappers for a TypedPython AOT library (SPEC N-17, #458).
 *
 * Provenance. That a build can produce a C-ABI library a Kotlin app calls without CPython is owner decision D5
 * (2026-11-16). That the desktop JVM comes first, and that the generated Kotlin is self-contained (java.lang.foreign
 * reached by reflection, pointers as JAVA_LONG, calls through invokeExact, no dependency on the CPython-embedding
 * library) are leader decisions of 2026-11-16, not owner-confirmed. The shape of the generated API (one object per
 * library, the list classes, the exception, the tuple data classes, the per-thread scratch memory) is an agent
 * proposal, not owner-confirmed.
 *
 * The input is the `<prefix>.json` description `python -m typedpython aot-lib` writes
 * (`typedpython/aot/library.py`); nothing else is read. These functions are pure: text in, text out.
 */

/**
 * The `abi_version` of the description this generator reads: 7, the only value, and every other value is rejected. There
 * are no deployed libraries of an earlier version, and the compiler in this repository (`typedpython/aot/library.py`)
 * writes 7 only, so no reader of an earlier version is kept. Version 2 added the type `int_list` and its `lists` entry
 * (#465; leader decision 2026-11-16, not owner-confirmed); version 3 the dict types `dict_i64_i64`, `dict_i64_f64`,
 * `dict_i64_bool` and the `dicts` object (#443, tier S2b; agent proposal, not owner-confirmed); version 4 the
 * list-of-lists types `int_list_list`, `f64_list_list` and the `nested_lists` object (#443; the shape is a leader
 * decision of 2026-11-30, not owner-confirmed); version 5 the types `str` (two C arguments, UTF-8 bytes and their
 * length; a result is two out pointers and is freed with `runtime.free`) and `str_list` with its `lists` entry (leader
 * decision of 2026-11-30, not owner-confirmed); version 6 the dict types `dict_str_i64`, `dict_str_f64`,
 * `dict_str_bool`, `dict_i64_str` and `dict_str_str`, whose str keys or values cross as a str does (leader decision of 2026-11-30, not
 * owner-confirmed); version 7 tuples (#443 S2 item 5; leader decision (A)+(B) of 2026-12-03, not owner-confirmed; the
 * names are agent proposals): a parameter entry may carry "tuple" and "index" (one entry per element of a tuple
 * parameter, or one list per element of a `list[tuple[...]]` parameter), and a function "returns_tuple_list" (its
 * results are the element lists of one returned `list[tuple[...]]`).
 */
const val AOT_LIBRARY_ABI_VERSION = 7

/** Out pointers of one function the per-thread scratch block of the helper holds (16 slots of 8 bytes). */
const val AOT_MAX_RETURNS = 16

/** The boundary vocabulary of `typedpython.aot.library.VOCABULARY`. */
val AOT_LIBRARY_TYPES: List<String> = listOf(
    "i64", "f64", "bool", "f64_list", "i64_list", "int_list", "dict_i64_i64", "dict_i64_f64", "dict_i64_bool",
    "int_list_list", "f64_list_list", "str", "str_list", "str_list_list",
    "dict_str_i64", "dict_str_f64", "dict_str_bool", "dict_i64_str", "str_opt", "str_opt_list", "dict_str_str",
    "str_opt_list_list",
)

/** The six C symbols of the `str_list` type of ABI version 5: each item is copied in and out as UTF-8. */
data class AotStrListSymbols(
    val new: String, val len: String, val get: String, val set: String, val retain: String, val release: String,
)

/** The list-of-lists types of ABI version 4: the boundary type of the rows of each. */
val AOT_NESTED_ROW: Map<String, String> = linkedMapOf(
    "int_list_list" to "int_list", "f64_list_list" to "f64_list", "str_list_list" to "str_list",
    "str_opt_list_list" to "str_opt_list",
)

/** The dict types (ABI version 3, and version 6 for a str key or value): the boundary type of the value of each. */
val AOT_DICT_VALUE: Map<String, String> = linkedMapOf(
    "dict_i64_i64" to "i64", "dict_i64_f64" to "f64", "dict_i64_bool" to "bool",
    "dict_str_i64" to "i64", "dict_str_f64" to "f64", "dict_str_bool" to "bool", "dict_i64_str" to "str",
    "dict_str_str" to "str",
)

/** The boundary type of the key of each dict type: `i64`, or `str` (ABI version 6). */
val AOT_DICT_KEY: Map<String, String> = AOT_DICT_VALUE.keys.associateWith { it.split('_')[1] }

/** [tuple] and [index] (ABI version 7): this C parameter is element [index] of the tuple (or list of tuples) parameter [tuple]. */
data class AotParam(val name: String, val type: String, val tuple: String? = null, val index: Int? = null)

/** [returnsTupleList] (ABI version 7): [returns] are the element lists of one returned `list[tuple[...]]`. */
data class AotFunction(
    val name: String,
    val symbol: String,
    val params: List<AotParam>,
    val returns: List<String>,
    val returnsTupleList: Boolean = false,
)

/** The list types an element of a list of tuples crosses as (ABI version 7), and the Kotlin type of that element. */
val AOT_TUPLE_LIST_ELEMENT: Map<String, String> =
    mapOf("i64_list" to "Long", "int_list" to "Long", "f64_list" to "Double", "str_list" to "String")

/** The scalar types an element of a tuple parameter crosses as (ABI version 7). */
val AOT_TUPLE_ELEMENT: Set<String> = setOf("i64", "f64", "bool", "str")

/** The five C symbols of one list type. */
data class AotListSymbols(val new: String, val len: String, val data: String, val retain: String, val release: String)

/** The six C symbols of the `int_list` type: it has `get` and `set` and no `data` (its elements are not int64 in memory). */
data class AotIntListSymbols(
    val new: String, val len: String, val get: String, val set: String, val retain: String, val release: String,
)

/** The eight C symbols of one dict type of ABI version 3 ([type] is one of [AOT_DICT_VALUE]'s keys). */
data class AotDictSymbols(
    val type: String, val new: String, val set: String, val get: String, val contains: String, val next: String,
    val len: String, val retain: String, val release: String,
)

/** The seven C symbols of one list-of-lists type of ABI version 4 ([type] is one of [AOT_NESTED_ROW]'s keys). */
data class AotNestedListSymbols(
    val type: String, val new: String, val append: String, val len: String, val get: String, val set: String,
    val retain: String, val release: String,
)

data class AotLibraryDescription(
    val prefix: String,
    val library: String,
    val init: String,
    val lastError: String,
    val functions: List<AotFunction>,
    val f64List: AotListSymbols,
    val i64List: AotListSymbols,
    /** Present only when some signature of the library uses the type `int_list`. */
    val intList: AotIntListSymbols? = null,
    /** One entry per dict type some signature uses (type name to symbols), in the order of [AOT_DICT_VALUE]. */
    val dicts: Map<String, AotDictSymbols> = emptyMap(),
    /** One entry per list-of-lists type some signature uses, in the order of [AOT_NESTED_ROW]. */
    val nestedLists: Map<String, AotNestedListSymbols> = emptyMap(),
    /** `runtime.free`: present only when some signature uses `str` or `str_list` (ABI version 5). */
    val free: String? = null,
    /** Present only when some signature uses the type `str_list` (ABI version 5). */
    val strList: AotStrListSymbols? = null,
    /** Present only when some signature uses the type `str_opt_list` (ABI version 6): a `list[str | None]`. */
    val strOptList: AotStrListSymbols? = null,
)

private fun fail(message: String): Nothing = throw GradleException(message)

/** Reads a description. Fails with a [GradleException] on another `abi_version`, a missing key, or a type outside [AOT_LIBRARY_TYPES]. */
fun parseAotLibraryDescription(json: String): AotLibraryDescription {
    val root = (try {
        JsonSlurper().parseText(json)
    } catch (e: Exception) {
        fail("the AOT library description is not valid JSON: ${e.message}")
    }) as? Map<*, *> ?: fail("the AOT library description is not a JSON object")

    val version = (root["abi_version"] as? Number)?.toInt()
        ?: fail("the AOT library description has no \"abi_version\"")
    if (version != AOT_LIBRARY_ABI_VERSION) {
        fail(
            "the AOT library description has abi_version $version; this generator reads abi_version " +
                "$AOT_LIBRARY_ABI_VERSION only (generate the Kotlin with a plugin that matches the compiler that wrote it)",
        )
    }
    fun text(map: Map<*, *>, key: String, where: String): String =
        map[key] as? String ?: fail("the AOT library description has no string \"$key\" in $where")

    val prefix = text(root, "prefix", "the description")
    val runtime = root["runtime"] as? Map<*, *> ?: fail("the AOT library description has no \"runtime\" object")
    val lists = root["lists"] as? Map<*, *> ?: fail("the AOT library description has no \"lists\" object")

    fun listSymbols(key: String): AotListSymbols {
        val entry = lists[key] as? Map<*, *> ?: fail("the AOT library description has no \"$key\" under \"lists\"")
        return AotListSymbols(
            text(entry, "new", key), text(entry, "len", key), text(entry, "data", key),
            text(entry, "retain", key), text(entry, "release", key),
        )
    }

    val intList = (lists["int_list"] as? Map<*, *>)?.let { entry ->
        AotIntListSymbols(
            text(entry, "new", "int_list"), text(entry, "len", "int_list"), text(entry, "get", "int_list"),
            text(entry, "set", "int_list"), text(entry, "retain", "int_list"), text(entry, "release", "int_list"),
        )
    }

    val rawDicts = root["dicts"]?.let { it as? Map<*, *> ?: fail("\"dicts\" of the AOT library description is not an object") }
    val dicts = linkedMapOf<String, AotDictSymbols>()
    for ((type, value) in AOT_DICT_VALUE) {
        val entry = rawDicts?.get(type) ?: continue
        val e = entry as? Map<*, *> ?: fail("\"$type\" under \"dicts\" is not an object")
        val key = AOT_DICT_KEY.getValue(type)
        if (text(e, "key", type) != key || text(e, "value", type) != value) {
            fail("\"$type\" under \"dicts\" has the key ${e["key"]} and the value ${e["value"]}, not $key and $value")
        }
        dicts[type] = AotDictSymbols(
            type, text(e, "new", type), text(e, "set", type), text(e, "get", type), text(e, "contains", type),
            text(e, "next", type), text(e, "len", type), text(e, "retain", type), text(e, "release", type),
        )
    }
    rawDicts?.keys?.firstOrNull { it !in AOT_DICT_VALUE }?.let { fail("\"dicts\" has the unknown type `$it`") }

    val rawNested = root["nested_lists"]?.let {
        it as? Map<*, *> ?: fail("\"nested_lists\" of the AOT library description is not an object")
    }
    val nestedLists = linkedMapOf<String, AotNestedListSymbols>()
    for ((type, row) in AOT_NESTED_ROW) {
        val entry = rawNested?.get(type) ?: continue
        val e = entry as? Map<*, *> ?: fail("\"$type\" under \"nested_lists\" is not an object")
        if (text(e, "row", type) != row) fail("\"$type\" under \"nested_lists\" has the row ${e["row"]}, not $row")
        nestedLists[type] = AotNestedListSymbols(
            type, text(e, "new", type), text(e, "append", type), text(e, "len", type), text(e, "get", type),
            text(e, "set", type), text(e, "retain", type), text(e, "release", type),
        )
    }
    rawNested?.keys?.firstOrNull { it !in AOT_NESTED_ROW }?.let { fail("\"nested_lists\" has the unknown type `$it`") }

    val strList = (lists["str_list"] as? Map<*, *>)?.let { entry ->
        if (text(entry, "element", "str_list") != "str") fail("\"str_list\" under \"lists\" has the element ${entry["element"]}, not str")
        AotStrListSymbols(
            text(entry, "new", "str_list"), text(entry, "len", "str_list"), text(entry, "get", "str_list"),
            text(entry, "set", "str_list"), text(entry, "retain", "str_list"), text(entry, "release", "str_list"),
        )
    }
    val strOptList = (lists["str_opt_list"] as? Map<*, *>)?.let { entry ->
        if (text(entry, "element", "str_opt_list") != "str_opt") {
            fail("\"str_opt_list\" under \"lists\" has the element ${entry["element"]}, not str_opt")
        }
        AotStrListSymbols(
            text(entry, "new", "str_opt_list"), text(entry, "len", "str_opt_list"), text(entry, "get", "str_opt_list"),
            text(entry, "set", "str_opt_list"), text(entry, "retain", "str_opt_list"), text(entry, "release", "str_opt_list"),
        )
    }
    val free = runtime["free"]?.let { it as? String ?: fail("\"free\" of \"runtime\" is not a string") }

    val rawFunctions = root["functions"] as? List<*> ?: fail("the AOT library description has no \"functions\" array")
    val functions = rawFunctions.map { raw ->
        val f = raw as? Map<*, *> ?: fail("an entry of \"functions\" is not an object")
        val name = text(f, "name", "a function")
        val params = (f["params"] as? List<*> ?: fail("function `$name` has no \"params\" array")).map { p ->
            val pm = p as? Map<*, *> ?: fail("a parameter of function `$name` is not an object")
            val type = text(pm, "type", "a parameter of `$name`")
            if (type !in AOT_LIBRARY_TYPES) {
                fail("function `$name` has a parameter of type `$type`, which is outside the boundary vocabulary $AOT_LIBRARY_TYPES")
            }
            val tuple = pm["tuple"]?.let { it as? String ?: fail("\"tuple\" of a parameter of `$name` is not a string") }
            val index = pm["index"]?.let { (it as? Number)?.toInt() ?: fail("\"index\" of a parameter of `$name` is not a number") }
            if ((tuple == null) != (index == null)) fail("a parameter of `$name` has only one of \"tuple\" and \"index\"")
            AotParam(text(pm, "name", "a parameter of `$name`"), type, tuple, index)
        }
        val returns = (f["returns"] as? List<*> ?: fail("function `$name` has no \"returns\" array")).map { r ->
            val type = r as? String ?: fail("a return type of function `$name` is not a string")
            if (type !in AOT_LIBRARY_TYPES) {
                fail("function `$name` returns type `$type`, which is outside the boundary vocabulary $AOT_LIBRARY_TYPES")
            }
            type
        }
        val tupleList = f["returns_tuple_list"]?.let { it as? Boolean ?: fail("\"returns_tuple_list\" of `$name` is not a boolean") } ?: false
        checkTuples(name, params, returns, tupleList)
        AotFunction(name, text(f, "symbol", "function `$name`"), params, returns, tupleList)
    }
    for (f in functions) {
        val missing = (f.params.map { it.type } + f.returns).firstOrNull { it in AOT_DICT_VALUE && it !in dicts }
        if (missing != null) fail("function `${f.name}` uses the type `$missing`, but the description has no \"$missing\" under \"dicts\"")
        val nested = (f.params.map { it.type } + f.returns).firstOrNull { it in AOT_NESTED_ROW && it !in nestedLists }
        if (nested != null) {
            fail("function `${f.name}` uses the type `$nested`, but the description has no \"$nested\" under \"nested_lists\"")
        }
    }
    for (f in functions) {
        val types = f.params.map { it.type } + f.returns
        if (free == null && ("str" in types || "str_list" in types)) {
            fail("function `${f.name}` uses the type `${if ("str" in types) "str" else "str_list"}`, but the description has no \"free\" under \"runtime\"")
        }
        val strOpt = types.firstOrNull { it == "str_opt" || it == "str_opt_list" }
        if (free == null && strOpt != null) {
            fail("function `${f.name}` uses the type `$strOpt`, but the description has no \"free\" under \"runtime\"")
        }
        if (strOptList == null && ("str_opt_list" in types || "str_opt_list_list" in types)) {
            fail("function `${f.name}` uses the type `${if ("str_opt_list" in types) "str_opt_list" else "str_opt_list_list"}`, but the description has no \"str_opt_list\" under \"lists\"")
        }
        if (free == null && "str_opt_list_list" in types) {
            fail("function `${f.name}` uses the type `str_opt_list_list`, but the description has no \"free\" under \"runtime\"")
        }
        val strDict = types.firstOrNull { it in AOT_DICT_VALUE && (AOT_DICT_KEY[it] == "str" || AOT_DICT_VALUE[it] == "str") }
        if (free == null && strDict != null) {
            fail("function `${f.name}` uses the type `$strDict`, but the description has no \"free\" under \"runtime\"")
        }
        if (free == null && "str_list_list" in types) {
            fail("function `${f.name}` uses the type `str_list_list`, but the description has no \"free\" under \"runtime\"")
        }
        if (strList == null && ("str_list" in types || "str_list_list" in types)) {
            fail("function `${f.name}` uses the type `${if ("str_list" in types) "str_list" else "str_list_list"}`, but the description has no \"str_list\" under \"lists\"")
        }
    }
    if (intList == null) {
        if ("int_list_list" in nestedLists) fail("\"int_list_list\" has rows of the type `int_list`, but the description has no \"int_list\" under \"lists\"")
        for (f in functions) {
            if (f.params.any { it.type == "int_list" } || "int_list" in f.returns) {
                fail("function `${f.name}` uses the type `int_list`, but the description has no \"int_list\" under \"lists\"")
            }
        }
    }
    return AotLibraryDescription(
        prefix = prefix,
        library = text(root, "library", "the description"),
        init = text(runtime, "init", "\"runtime\""),
        lastError = text(runtime, "last_error", "\"runtime\""),
        functions = functions,
        f64List = listSymbols("f64_list"),
        i64List = listSymbols("i64_list"),
        intList = intList,
        dicts = dicts,
        nestedLists = nestedLists,
        free = free,
        strList = strList,
        strOptList = strOptList,
    )
}

/**
 * ABI version 7: the element entries of one tuple parameter are adjacent, indexed 0, 1, ... in order, and all scalars
 * of [AOT_TUPLE_ELEMENT] (a tuple) or all lists of [AOT_TUPLE_LIST_ELEMENT] (a list of tuples); the tuple's name is not
 * another parameter's. A list-of-tuples result is one or more lists of [AOT_TUPLE_LIST_ELEMENT].
 */
private fun checkTuples(name: String, params: List<AotParam>, returns: List<String>, tupleList: Boolean) {
    val groups = aotParamGroups(params)
    val names = mutableSetOf<String>()
    for (g in groups) {
        val tuple = g.first().tuple
        val label = tuple ?: g.first().name
        if (!names.add(label)) fail("function `$name` has two parameters named `$label`")
        if (tuple == null) continue
        if (g.map { it.index } != g.indices.toList()) {
            fail("the elements of the tuple parameter `$tuple` of `$name` are not adjacent and indexed 0, 1, ... in order")
        }
        val lists = g.all { it.type in AOT_TUPLE_LIST_ELEMENT }
        if (!lists && !g.all { it.type in AOT_TUPLE_ELEMENT }) {
            fail("the tuple parameter `$tuple` of `$name` mixes element types outside one tuple or one list of tuples: ${g.map { it.type }}")
        }
    }
    if (tupleList && (returns.isEmpty() || returns.any { it !in AOT_TUPLE_LIST_ELEMENT })) {
        fail("function `$name` returns a list of tuples whose element lists $returns are not all of ${AOT_TUPLE_LIST_ELEMENT.keys}")
    }
}

/** The parameters of a function as Kotlin sees them: a plain parameter alone, the element entries of a tuple together. */
internal fun aotParamGroups(params: List<AotParam>): List<List<AotParam>> {
    val out = mutableListOf<MutableList<AotParam>>()
    for (p in params) {
        val last = out.lastOrNull()
        if (p.tuple != null && last != null && last.first().tuple == p.tuple) last.add(p) else out.add(mutableListOf(p))
    }
    return out
}

/** `TsumPTuple`: the data class of the tuple (or of one item of the list of tuples) parameter [param] of [functionName]. */
internal fun aotTupleClassName(functionName: String, param: String): String =
    aotResultClassName(functionName).removeSuffix("Result") +
        param.split('_').filter { it.isNotEmpty() }.joinToString("") { it.replaceFirstChar(Char::uppercaseChar) } + "Tuple"

private val KOTLIN_HARD_KEYWORDS = setOf(
    "as", "break", "class", "continue", "do", "else", "false", "for", "fun", "if", "in", "interface", "is", "null",
    "object", "package", "return", "super", "this", "throw", "true", "try", "typealias", "typeof", "val", "var",
    "when", "while",
)

/** Members of the generated object that an exported function must not take the name of. */
private val RESERVED_FUNCTION_NAMES = setOf("load", "native", "Handles", "toString", "hashCode", "equals")

private val IDENTIFIER = Regex("[A-Za-z_][A-Za-z0-9_]*")

/** A Kotlin identifier for `name`: backticked when it is a hard keyword. */
internal fun aotKotlinName(name: String): String = if (name in KOTLIN_HARD_KEYWORDS) "`$name`" else name

private fun kotlinType(type: String): String = when (type) {
    "i64" -> "Long"
    "f64" -> "Double"
    "bool" -> "Boolean"
    "f64_list" -> "F64List"
    "i64_list" -> "I64List"
    "int_list" -> "IntList"
    "str" -> "String"
    "str_list" -> "StrList"
    "str_opt" -> "String?"
    "str_opt_list" -> "StrOptList"
    in AOT_DICT_VALUE -> aotDictClassName(type)
    in AOT_NESTED_ROW -> aotDictClassName(type)        // IntListList, F64ListList
    else -> fail("unknown boundary type `$type`")
}

/** `DictI64I64`, `DictI64F64`, `DictI64Bool`: the Kotlin class of a dict type. */
internal fun aotDictClassName(type: String): String =
    type.split('_').joinToString("") { it.replaceFirstChar(Char::uppercaseChar) }

/** The carrier letter of a parameter in the helper's descriptor strings: `J` long, `D` double, `B` byte (`uint8_t`). */
internal fun aotCarrier(type: String): Char = when (type) {
    "i64", "f64_list", "i64_list", "int_list", "str_list", "str_opt_list", in AOT_DICT_VALUE, in AOT_NESTED_ROW -> 'J'
    "f64" -> 'D'
    "bool" -> 'B'
    else -> fail("unknown boundary type `$type`")
}

/** The carriers of one parameter: a `str` is two (the address of its UTF-8 bytes and their length), the others one. */
internal fun aotCarriers(type: String): String = if (type == "str" || type == "str_opt") "JJ" else aotCarrier(type).toString()

/** The 8-byte scratch slots of one result: a `str` has two (the address of its bytes and their length). */
internal fun aotSlots(type: String): Int = if (type == "str" || type == "str_opt") 2 else 1

/**
 * The descriptors of a dict type's `_set`, `_get`, `_contains` and `_next`: the handle, then the key (a str key is two
 * carriers), the value (likewise), and for `_get` / `_next` one `J` per out slot. For the int-keyed kinds of version 3
 * these are `(JJv)I`, `(JJJ)I`, `(JJ)I` and `(JJJJ)I`, as before.
 */
internal fun aotDictDescriptors(type: String): Map<String, String> {
    val k = AOT_DICT_KEY.getValue(type)
    val v = AOT_DICT_VALUE.getValue(type)
    val outs = { t: String -> "J".repeat(aotSlots(t)) }
    return linkedMapOf(
        "set" to "(J${aotCarriers(k)}${aotCarriers(v)})I",
        "get" to "(J${aotCarriers(k)}${outs(v)})I",
        "contains" to "(J${aotCarriers(k)})I",
        "next" to "(JJ${outs(k)}${outs(v)})I",
    )
}

/** The descriptor of an exported function's symbol: its parameters, then one `J` per out pointer, returning the `I` status. */
internal fun aotDescriptor(f: AotFunction): String =
    "(" + f.params.joinToString("") { aotCarriers(it.type) } + "J".repeat(f.returns.sumOf(::aotSlots)) + ")I"

/** A GraalVM foreign downcall descriptor in carrier names (`long`, `double`, `byte`, `int`, `void`). */
data class AotForeignDescriptor(val returnType: String, val parameterTypes: List<String>)

private fun carrierName(code: Char): String = when (code) {
    'J' -> "long"
    'D' -> "double"
    'B' -> "byte"
    'I' -> "int"
    'V' -> "void"
    else -> fail("unknown carrier type `$code`")
}

internal fun aotParseDescriptorSignature(signature: String): AotForeignDescriptor {
    val close = signature.indexOf(')')
    require(signature.startsWith("(") && close > 0 && close == signature.length - 2) {
        "malformed descriptor signature `$signature`"
    }
    val params = signature.substring(1, close).map(::carrierName)
    return AotForeignDescriptor(carrierName(signature[close + 1]), params)
}

/**
 * Every distinct foreign downcall descriptor the generated `Handles` class of [d] binds, sorted deterministically
 * (matching `GenerateReachabilityMetadata` in `python-multiplatform`).
 */
fun aotDowncallDescriptors(d: AotLibraryDescription): List<AotForeignDescriptor> {
    val signatures = LinkedHashSet<String>()
    signatures += "()I"      // init
    signatures += "(JJ)I"    // last_error
    signatures += "(J)J"     // f64_list / i64_list _new, _len, _data; int_list _new, _len
    signatures += "(J)V"     // f64_list / i64_list / int_list _retain, _release
    if (d.intList != null) {
        signatures += "(JJJ)I" // int_list _get, _set
    }
    for (s in d.dicts.values) {
        signatures += "()J"    // dict _new
        signatures += aotDictDescriptors(s.type).values
    }
    if (d.nestedLists.isNotEmpty()) {
        signatures += "()J"    // list of lists _new
        signatures += "(JJ)I"  // list of lists _append
        signatures += "(JJJ)I" // list of lists _get, _set
    }
    if (d.strList != null || d.strOptList != null) {
        signatures += "(JJJJ)I" // str_list / str_opt_list _get, _set
    }
    for (f in d.functions) {
        signatures += aotDescriptor(f)
    }
    return signatures
        .map(::aotParseDescriptorSignature)
        .distinct()
        .sortedWith(
            compareBy<AotForeignDescriptor>(
                { it.parameterTypes.size },
                { it.returnType },
                { it.parameterTypes.joinToString(",") },
            ),
        )
}

/** Classpath location where GraalVM native-image reads per-library reachability metadata automatically. */
fun aotReachabilityMetadataPath(packageName: String, prefix: String): String =
    "META-INF/native-image/$packageName/$prefix/reachability-metadata.json"

/**
 * The spelling GraalVM's foreign configuration parser accepts for a carrier type. It does not take Java type names:
 * `MemoryLayoutParser` looks each name up in `Linker.nativeLinker().canonicalLayouts()` (bool, char, short, int, long,
 * long long, float, double, void*, size_t, wchar_t) and only the return type may also be `void`
 * (`ForeignFunctionsConfigurationParser`, sources shipped in the NIK as lib/svm/builder/svm-foreign.src.zip).
 * `long long` is the 64-bit layout on every platform (`long` is 32-bit on Windows); `char` is `JAVA_BYTE`.
 */
internal fun aotGraalLayoutName(carrier: String): String = when (carrier) {
    "long" -> "long long"
    "double" -> "double"
    "byte" -> "char"
    "int" -> "int"
    "void" -> "void"
    else -> fail("unknown carrier type `$carrier`")
}

internal fun aotCarrierNameOfGraalLayout(layout: String): String = when (layout) {
    "long long" -> "long"
    "double" -> "double"
    "char" -> "byte"
    "int" -> "int"
    "void" -> "void"
    else -> fail("unknown GraalVM layout `$layout`")
}

/**
 * GraalVM `reachability-metadata.json` for [d]: every foreign downcall descriptor bound by `Handles` and every
 * `java.lang.foreign` reflection entry used once at link time by `AotFfmRuntime`.
 */
fun renderAotReachabilityMetadata(d: AotLibraryDescription): String = buildString {
    val downcalls = aotDowncallDescriptors(d)
    append("{\n")
    append("  \"foreign\": {\n")
    append("    \"downcalls\": [\n")
    downcalls.forEachIndexed { index, desc ->
        val params = desc.parameterTypes.joinToString(", ") { "\"${aotGraalLayoutName(it)}\"" }
        val comma = if (index < downcalls.lastIndex) "," else ""
        append("      { \"returnType\": \"${aotGraalLayoutName(desc.returnType)}\", \"parameterTypes\": [$params] }$comma\n")
    }
    append("    ]\n")
    append("  },\n")
    append("  \"reflection\": [\n")
    val entries = listOf(
        """    { "type": "java.lang.foreign.MemorySegment", "allPublicMethods": true, "allPublicFields": true }""",
        """    { "type": "java.lang.foreign.Arena", "allPublicMethods": true }""",
        """    { "type": "java.lang.foreign.Linker", "allPublicMethods": true }""",
        """    { "type": "java.lang.foreign.Linker${'$'}Option", "allPublicMethods": true }""",
        """    { "type": "java.lang.foreign.Linker${'$'}Option[]" }""",
        """    { "type": "java.lang.foreign.SymbolLookup", "allPublicMethods": true }""",
        """    { "type": "java.lang.foreign.FunctionDescriptor", "allPublicMethods": true }""",
        """    { "type": "java.lang.foreign.ValueLayout", "allPublicMethods": true, "allPublicFields": true }""",
        """    { "type": "java.lang.foreign.ValueLayout${'$'}OfLong", "allPublicMethods": true }""",
        """    { "type": "java.lang.foreign.ValueLayout${'$'}OfDouble", "allPublicMethods": true }""",
        """    { "type": "java.lang.foreign.ValueLayout${'$'}OfByte", "allPublicMethods": true }""",
        """    { "type": "java.lang.foreign.MemoryLayout", "allPublicMethods": true }""",
        """    { "type": "java.lang.foreign.MemoryLayout[]" }""",
    )
    entries.forEachIndexed { index, entry ->
        val comma = if (index < entries.lastIndex) "," else ""
        append(entry).append(comma).append('\n')
    }
    append("  ]\n")
    append("}\n")
}

internal fun aotResultClassName(functionName: String): String =
    functionName.split('_').filter { it.isNotEmpty() }.joinToString("") { it.replaceFirstChar(Char::uppercaseChar) } + "Result"

private fun validate(d: AotLibraryDescription, packageName: String, objectName: String) {
    if (packageName.isEmpty() || packageName.split('.').any { !IDENTIFIER.matches(it) || it in KOTLIN_HARD_KEYWORDS }) {
        fail("the package name `$packageName` is not a dotted Kotlin package name")
    }
    if (!IDENTIFIER.matches(objectName) || objectName in KOTLIN_HARD_KEYWORDS) {
        fail("the object name `$objectName` is not a Kotlin identifier")
    }
    if (objectName in setOf("F64List", "I64List", "IntList", "StrList", "StrOptList", "AotFfm", "AotFfmRuntime", "TypedPythonAotException") ||
        objectName in AOT_DICT_VALUE.keys.map(::aotDictClassName) || objectName in AOT_NESTED_ROW.keys.map(::aotDictClassName)
    ) {
        fail("the object name `$objectName` is one of the generated helper classes")
    }
    val seen = mutableSetOf<String>()
    val results = mutableMapOf<String, String>()
    for (f in d.functions) {
        if (!IDENTIFIER.matches(f.name)) fail("function `${f.name}` is not a Kotlin-compatible identifier")
        if (f.name in RESERVED_FUNCTION_NAMES) fail("function `${f.name}` has a name the generated object reserves")
        if (f.name.startsWith("__")) fail("function `${f.name}` starts with `__`, which the generated code reserves for its locals")
        if (!seen.add(f.name)) fail("function `${f.name}` is described twice")
        for (g in aotParamGroups(f.params).filter { it.first().tuple != null }) {
            val tuple = g.first().tuple!!
            if (!IDENTIFIER.matches(tuple)) fail("parameter `$tuple` of function `${f.name}` is not a Kotlin-compatible identifier")
            if (tuple.startsWith("__")) fail("parameter `$tuple` of function `${f.name}` starts with `__`, which the generated code reserves")
            val cls = aotTupleClassName(f.name, tuple)
            val other = results.put(cls, f.name)
            if (other != null) fail("functions `$other` and `${f.name}` would both generate the class `$cls`")
            if (cls == objectName) fail("function `${f.name}` would generate the class `$cls`, the name of the object")
        }
        for (p in f.params) {
            if (!IDENTIFIER.matches(p.name)) fail("parameter `${p.name}` of function `${f.name}` is not a Kotlin-compatible identifier")
            if (p.name.startsWith("__")) fail("parameter `${p.name}` of function `${f.name}` starts with `__`, which the generated code reserves")
        }
        if (f.returns.sumOf(::aotSlots) > AOT_MAX_RETURNS) {
            fail("function `${f.name}` returns ${f.returns.size} values in ${f.returns.sumOf(::aotSlots)} slots; the scratch block holds $AOT_MAX_RETURNS")
        }
        if (f.returns.size > 1 || f.returnsTupleList) {
            val cls = aotResultClassName(f.name)
            val other = results.put(cls, f.name)
            if (other != null) fail("functions `$other` and `${f.name}` would both generate the class `$cls`")
            if (cls == objectName) fail("function `${f.name}` would generate the class `$cls`, the name of the object")
        }
    }
}

private const val GENERATED = "// GENERATED by python-multiplatform-gradle-plugin (GenerateAotLibraryBindingsTask). Do not edit."

/**
 * The generated sources of one library, as relative file name to text: `AotFfm.kt` (the helper and the exception, the
 * same text for every library), `<objectName>.kt`, `F64List.kt` and `I64List.kt`, `IntList.kt` only when the description has the `int_list` entry,
 * `DictI64I64.kt` / `DictI64F64.kt` / `DictI64Bool.kt` for each entry of `dicts`, and `IntListList.kt` /
 * `F64ListList.kt` for each entry of `nested_lists`, all in
 * [packageName].
 */
fun renderAotLibraryBindings(d: AotLibraryDescription, packageName: String, objectName: String): Map<String, String> {
    validate(d, packageName, objectName)
    val files = linkedMapOf(
        "AotFfm.kt" to renderAotFfmHelper(packageName),
        "$objectName.kt" to renderAotObject(d, packageName, objectName),
        "F64List.kt" to renderAotList(packageName, objectName, "F64List", "f64", "Double", "DoubleArray", "Double", 8, "list[float]"),
        "I64List.kt" to renderAotList(packageName, objectName, "I64List", "i64", "Long", "LongArray", "Long", 8, "list[int]"),
    )
    if (d.intList != null) files["IntList.kt"] = renderAotIntList(packageName, objectName)
    if (d.strList != null) files["StrList.kt"] = renderAotStrList(packageName, objectName)
    if (d.strOptList != null) files["StrOptList.kt"] = renderAotStrOptList(packageName, objectName)
    for (type in d.dicts.keys) files["${aotDictClassName(type)}.kt"] = renderAotDict(packageName, objectName, type)
    for (type in d.nestedLists.keys) files["${aotDictClassName(type)}.kt"] = renderAotNestedList(packageName, objectName, type)
    return files
}

/** The text of the FFM helper: the same for every library but its package line. */
fun renderAotFfmHelper(packageName: String): String {
    val template = GenerateAotLibraryBindingsTask::class.java.getResourceAsStream("/aot/AotFfm.kt.txt")
        ?.use { it.readBytes().toString(Charsets.UTF_8) }
        ?: fail("the plugin jar is missing its resource /aot/AotFfm.kt.txt")
    return template.replace("%PACKAGE%", packageName)
}

private fun renderAotObject(d: AotLibraryDescription, packageName: String, objectName: String): String {
    val sb = StringBuilder()
    fun line(text: String = "") {
        sb.append(text).append('\n')
    }
    line(GENERATED)
    line("//")
    line("// Library `${d.prefix}` (${d.library}), description abi_version $AOT_LIBRARY_ABI_VERSION. Owner decision D5 (2026-11-16) is that the")
    line("// library output exists; desktop JVM first and a self-contained generated file are leader decisions of 2026-11-16,")
    line("// not owner-confirmed; the shape of this API is an agent proposal, not owner-confirmed.")
    line("@file:Suppress(\"unused\", \"FunctionName\", \"ClassName\")")
    line()
    line("package $packageName")
    line()
    line("import java.lang.invoke.MethodHandle")
    line()
    for (f in d.functions) {
        for (g in aotParamGroups(f.params).filter { it.first().tuple != null }) {
            val fields = g.mapIndexed { i, p -> "val v$i: ${AOT_TUPLE_LIST_ELEMENT[p.type] ?: kotlinType(p.type)}" }.joinToString(", ")
            val what = if (g.first().type in AOT_TUPLE_LIST_ELEMENT) "An item of the list of tuples" else "The tuple"
            line("/** $what `${g.first().tuple}` of `${f.name}` takes, in order (abi_version 7). */")
            line("data class ${aotTupleClassName(f.name, g.first().tuple!!)}($fields)")
            line()
        }
        if (f.returnsTupleList) {
            val fields = f.returns.mapIndexed { i, t -> "val v$i: ${AOT_TUPLE_LIST_ELEMENT.getValue(t)}" }.joinToString(", ")
            line("/** An item of the list of tuples `${f.name}` returns, in order (abi_version 7). */")
            line("data class ${aotResultClassName(f.name)}($fields)")
            line()
        } else if (f.returns.size > 1) {
            val fields = f.returns.mapIndexed { i, t -> "val v$i: ${kotlinType(t)}" }.joinToString(", ")
            line("/** The tuple `${f.name}` returns, in order. */")
            line("data class ${aotResultClassName(f.name)}($fields)")
            line()
        }
    }
    line("/**")
    line(" * The compiled library `${d.prefix}`: one function per export, with no CPython in the process.")
    line(" *")
    line(" * Call [load] once with the path of `${d.library}` before anything else. A failure inside the library")
    line(" * arrives as a [TypedPythonAotException] with the class name and message the Python language gives. A list")
    line(" * argument is borrowed for the call; the same list object passed twice is the same list inside, as in Python.")
    line(" * The functions may be called from several threads at once; the library holds no state.")
    line(" */")
    line("object $objectName {")
    line("    @Volatile")
    line("    private var loaded: Handles? = null")
    line()
    line("    /**")
    line("     * Loads the shared library at [libraryPath] into this JVM, binds every symbol once and calls `${d.init}`.")
    line("     * Idempotent and thread-safe: a second call with the same path returns, with another path it throws.")
    line("     */")
    line("    @Synchronized")
    line("    fun load(libraryPath: String) {")
    line("        val path = java.io.File(libraryPath).absoluteFile.normalize().path")
    line("        val current = loaded")
    line("        if (current != null) {")
    line("            check(current.path == path) { \"${d.prefix} is already loaded from \" + current.path + \", not from \" + path }")
    line("            return")
    line("        }")
    line("        val runtime = AotFfm.runtime()")
    line("        runtime.loadLibrary(path)")
    line("        val handles = Handles(runtime, path)")
    line("        val status = handles.aotInit.invokeExact() as Int")
    line("        if (status != 0) throw runtime.lastError(handles.lastError)")
    line("        loaded = handles")
    line("    }")
    line()
    line("    internal fun native(): Handles = loaded ?: throw IllegalStateException(\"${d.prefix}: call $objectName.load(path) first\")")
    line()
    line("    /** Every downcall handle, bound once by [load]. The descriptor strings are the carrier types: J long or pointer, D double, B byte, I int. */")
    line("    internal class Handles(val rt: AotFfmRuntime, val path: String) {")
    line("        val aotInit: MethodHandle = rt.downcall(\"${d.init}\", \"()I\")")
    line("        val lastError: MethodHandle = rt.downcall(\"${d.lastError}\", \"(JJ)I\")")
    for ((prefix, s) in listOf("f64" to d.f64List, "i64" to d.i64List)) {
        line("        val ${prefix}ListNew: MethodHandle = rt.downcall(\"${s.new}\", \"(J)J\")")
        line("        val ${prefix}ListLen: MethodHandle = rt.downcall(\"${s.len}\", \"(J)J\")")
        line("        val ${prefix}ListData: MethodHandle = rt.downcall(\"${s.data}\", \"(J)J\")")
        line("        val ${prefix}ListRetain: MethodHandle = rt.downcall(\"${s.retain}\", \"(J)V\")")
        line("        val ${prefix}ListRelease: MethodHandle = rt.downcall(\"${s.release}\", \"(J)V\")")
    }
    d.intList?.let { s ->
        line("        val intListNew: MethodHandle = rt.downcall(\"${s.new}\", \"(J)J\")")
        line("        val intListLen: MethodHandle = rt.downcall(\"${s.len}\", \"(J)J\")")
        line("        val intListGet: MethodHandle = rt.downcall(\"${s.get}\", \"(JJJ)I\")")
        line("        val intListSet: MethodHandle = rt.downcall(\"${s.set}\", \"(JJJ)I\")")
        line("        val intListRetain: MethodHandle = rt.downcall(\"${s.retain}\", \"(J)V\")")
        line("        val intListRelease: MethodHandle = rt.downcall(\"${s.release}\", \"(J)V\")")
    }
    for (s in d.dicts.values) {
        val h = aotDictClassName(s.type).replaceFirstChar(Char::lowercaseChar)
        val sig = aotDictDescriptors(s.type)
        line("        val ${h}New: MethodHandle = rt.downcall(\"${s.new}\", \"()J\")")
        line("        val ${h}Set: MethodHandle = rt.downcall(\"${s.set}\", \"${sig.getValue("set")}\")")
        line("        val ${h}Get: MethodHandle = rt.downcall(\"${s.get}\", \"${sig.getValue("get")}\")")
        line("        val ${h}Contains: MethodHandle = rt.downcall(\"${s.contains}\", \"${sig.getValue("contains")}\")")
        line("        val ${h}Next: MethodHandle = rt.downcall(\"${s.next}\", \"${sig.getValue("next")}\")")
        line("        val ${h}Len: MethodHandle = rt.downcall(\"${s.len}\", \"(J)J\")")
        line("        val ${h}Retain: MethodHandle = rt.downcall(\"${s.retain}\", \"(J)V\")")
        line("        val ${h}Release: MethodHandle = rt.downcall(\"${s.release}\", \"(J)V\")")
    }
    for (s in d.nestedLists.values) {
        val h = aotDictClassName(s.type).replaceFirstChar(Char::lowercaseChar)
        line("        val ${h}New: MethodHandle = rt.downcall(\"${s.new}\", \"()J\")")
        line("        val ${h}Append: MethodHandle = rt.downcall(\"${s.append}\", \"(JJ)I\")")
        line("        val ${h}Len: MethodHandle = rt.downcall(\"${s.len}\", \"(J)J\")")
        line("        val ${h}Get: MethodHandle = rt.downcall(\"${s.get}\", \"(JJJ)I\")")
        line("        val ${h}Set: MethodHandle = rt.downcall(\"${s.set}\", \"(JJJ)I\")")
        line("        val ${h}Retain: MethodHandle = rt.downcall(\"${s.retain}\", \"(J)V\")")
        line("        val ${h}Release: MethodHandle = rt.downcall(\"${s.release}\", \"(J)V\")")
    }
    d.free?.let { line("        val free: MethodHandle = rt.downcall(\"$it\", \"(J)V\")") }
    for ((h, s) in listOf("strList" to d.strList, "strOptList" to d.strOptList)) {
        if (s == null) continue
        line("        val ${h}New: MethodHandle = rt.downcall(\"${s.new}\", \"(J)J\")")
        line("        val ${h}Len: MethodHandle = rt.downcall(\"${s.len}\", \"(J)J\")")
        line("        val ${h}Get: MethodHandle = rt.downcall(\"${s.get}\", \"(JJJJ)I\")")
        line("        val ${h}Set: MethodHandle = rt.downcall(\"${s.set}\", \"(JJJJ)I\")")
        line("        val ${h}Retain: MethodHandle = rt.downcall(\"${s.retain}\", \"(J)V\")")
        line("        val ${h}Release: MethodHandle = rt.downcall(\"${s.release}\", \"(J)V\")")
    }
    for (f in d.functions) {
        line("        val f_${f.name}: MethodHandle = rt.downcall(\"${f.symbol}\", \"${aotDescriptor(f)}\")")
    }
    line()
    line("        fun handles(): Map<String, MethodHandle> = linkedMapOf(")
    line("            \"aotInit\" to aotInit,")
    line("            \"lastError\" to lastError,")
    for (prefix in listOf("f64", "i64")) {
        for (op in listOf("New", "Len", "Data", "Retain", "Release")) {
            line("            \"${prefix}List$op\" to ${prefix}List$op,")
        }
    }
    if (d.intList != null) {
        for (op in listOf("New", "Len", "Get", "Set", "Retain", "Release")) {
            line("            \"intList$op\" to intList$op,")
        }
    }
    for (type in d.dicts.keys) {
        val h = aotDictClassName(type).replaceFirstChar(Char::lowercaseChar)
        for (op in listOf("New", "Set", "Get", "Contains", "Next", "Len", "Retain", "Release")) {
            line("            \"$h$op\" to $h$op,")
        }
    }
    for (type in d.nestedLists.keys) {
        val h = aotDictClassName(type).replaceFirstChar(Char::lowercaseChar)
        for (op in listOf("New", "Append", "Len", "Get", "Set", "Retain", "Release")) {
            line("            \"$h$op\" to $h$op,")
        }
    }
    if (d.free != null) line("            \"free\" to free,")
    for ((h, s) in listOf("strList" to d.strList, "strOptList" to d.strOptList)) {
        if (s == null) continue
        for (op in listOf("New", "Len", "Get", "Set", "Retain", "Release")) {
            line("            \"$h$op\" to $h$op,")
        }
    }
    for (f in d.functions) {
        line("            \"f_${f.name}\" to f_${f.name},")
    }
    line("        )")
    line("    }")
    for (f in d.functions) {
        line()
        line(renderAotFunction(f))
    }
    line("}")
    return sb.toString()
}

private fun renderAotFunction(f: AotFunction): String {
    val groups = aotParamGroups(f.params)
    val params = groups.joinToString(", ") { g ->
        val tuple = g.first().tuple
        when {
            tuple == null -> "${aotKotlinName(g.first().name)}: ${kotlinType(g.first().type)}"
            g.first().type in AOT_TUPLE_LIST_ELEMENT -> "${aotKotlinName(tuple)}: List<${aotTupleClassName(f.name, tuple)}>"
            else -> "${aotKotlinName(tuple)}: ${aotTupleClassName(f.name, tuple)}"
        }
    }
    // ABI version 7: the Kotlin value of each C parameter (an element of a tuple is a field of it), and the element lists
    // of a list of tuples, built before the call and closed after it
    fun source(p: AotParam): String = if (p.tuple == null) aotKotlinName(p.name) else "${aotKotlinName(p.tuple)}.v${p.index}"
    val built = f.params.filter { it.tuple != null && it.type in AOT_TUPLE_LIST_ELEMENT }
    fun build(p: AotParam): String {
        val xs = aotKotlinName(p.tuple!!)
        return when (p.type) {
            "i64_list" -> "I64List.of(LongArray($xs.size) { $xs[it].v${p.index} })"
            "int_list" -> "IntList.of(LongArray($xs.size) { $xs[it].v${p.index} })"
            "f64_list" -> "F64List.of(DoubleArray($xs.size) { $xs[it].v${p.index} })"
            else -> "StrList.of($xs.map { it.v${p.index} })"
        }
    }
    val result = when {
        f.returnsTupleList -> ": List<${aotResultClassName(f.name)}>"
        f.returns.isEmpty() -> ""
        f.returns.size == 1 -> ": ${kotlinType(f.returns[0])}"
        else -> ": ${aotResultClassName(f.name)}"
    }
    fun slot(k: Int): String = if (k == 0) "__out" else "__out + ${k * 8}L"
    val firstSlot = f.returns.runningFold(0) { k, t -> k + aotSlots(t) }
    val strs = f.params.filter { it.type == "str" || it.type == "str_opt" }.map { "__s_${it.name}" }
    val args = f.params.map {
        val n = source(it)
        if (it.tuple != null && it.type in AOT_TUPLE_LIST_ELEMENT) "__l_${it.name}.pointer()" else when (it.type) {
            "bool" -> "(if ($n) 1 else 0).toByte()"
            "str", "str_opt" -> "__s_${it.name}.address, __s_${it.name}.length"
            "f64_list", "i64_list", "int_list", "str_list", "str_opt_list", in AOT_DICT_VALUE, in AOT_NESTED_ROW -> "$n.pointer()"
            else -> n
        }
    } + (0 until f.returns.sumOf(::aotSlots)).map(::slot)
    val read = f.returns.mapIndexed { i, t ->
        val at = slot(firstSlot[i])
        when (t) {
            "str" -> "__h.rt.takeUtf8(__h.free, __h.rt.readLong($at), __h.rt.readLong(${slot(firstSlot[i] + 1)}))"
            "str_opt" -> "__h.rt.takeUtf8Opt(__h.free, __h.rt.readLong($at), __h.rt.readLong(${slot(firstSlot[i] + 1)}))"
            "str_list" -> "StrList.owned(__h, __h.rt.readLong($at))"
            "str_opt_list" -> "StrOptList.owned(__h, __h.rt.readLong($at))"
            "i64" -> "__h.rt.readLong($at)"
            "f64" -> "__h.rt.readDouble($at)"
            "bool" -> "__h.rt.readByte($at).toInt() != 0"
            "f64_list" -> "F64List.owned(__h, __h.rt.readLong($at))"
            "i64_list" -> "I64List.owned(__h, __h.rt.readLong($at))"
            "int_list" -> "IntList.owned(__h, __h.rt.readLong($at))"
            in AOT_DICT_VALUE, in AOT_NESTED_ROW -> "${aotDictClassName(t)}.owned(__h, __h.rt.readLong($at))"
            else -> fail("unknown boundary type `$t`")
        }
    }
    val sb = StringBuilder()
    sb.append("    /** `${f.name}`, the C symbol `${f.symbol}`. */\n")
    sb.append("    fun ${aotKotlinName(f.name)}($params)$result {\n")
    sb.append("        val __h = native()\n")
    for (p in f.params.filter { it.type == "str" || it.type == "str_opt" }) {
        val conv = if (p.type == "str_opt") "utf8Opt" else "utf8"
        sb.append("        val __s_${p.name} = __h.rt.$conv(${source(p)})\n")
    }
    if (f.returns.isNotEmpty()) sb.append("        val __out = __h.rt.scratch()\n")
    if (built.isEmpty()) {
        sb.append("        val __rc = __h.f_${f.name}.invokeExact(${args.joinToString(", ")}) as Int\n")
    } else {
        var indent = "        "
        built.forEachIndexed { i, p ->
            sb.append("${indent}val __l_${p.name} = ${build(p)}\n")
            sb.append(if (i == 0) "${indent}val __rc = try {\n" else "${indent}try {\n")
            indent += "    "
        }
        sb.append("${indent}__h.f_${f.name}.invokeExact(${args.joinToString(", ")}) as Int\n")
        for (p in built.reversed()) {
            indent = indent.dropLast(4)
            sb.append("$indent} finally {\n")
            sb.append("$indent    __l_${p.name}.close()\n")
            sb.append("$indent}\n")
        }
    }
    for (n in strs) sb.append("        java.lang.ref.Reference.reachabilityFence($n)\n")
    sb.append("        if (__rc != 0) throw __h.rt.lastError(__h.lastError)\n")
    if (f.returnsTupleList) {
        f.returns.forEachIndexed { i, t ->
            val to = when (t) { "f64_list" -> "toDoubleArray()"; "str_list" -> "toList()"; else -> "toLongArray()" }
            sb.append("        val __e$i = ${read[i]}.use { it.$to }\n")
        }
        val fields = f.returns.indices.joinToString(", ") { "__e$it[__i]" }
        sb.append("        return List(__e0.size) { __i -> ${aotResultClassName(f.name)}($fields) }\n")
        sb.append("    }")
        return sb.toString()
    }
    when (f.returns.size) {
        0 -> {}
        1 -> sb.append("        return ${read[0]}\n")
        else -> sb.append("        return ${aotResultClassName(f.name)}(${read.joinToString(", ")})\n")
    }
    sb.append("    }")
    return sb.toString()
}

@Suppress("LongParameterList")
private fun renderAotList(
    packageName: String,
    objectName: String,
    cls: String,
    prefix: String,
    element: String,
    array: String,
    accessor: String,
    width: Int,
    pythonType: String,
): String {
    val sb = StringBuilder()
    fun line(text: String = "") {
        sb.append(text).append('\n')
    }
    val h = "${prefix}List"
    line(GENERATED)
    line("//")
    line("// The Kotlin side of the library's counted `$pythonType` handle. Agent proposal, not owner-confirmed.")
    line("@file:Suppress(\"unused\")")
    line()
    line("package $packageName")
    line()
    line("/**")
    line(" * A `$pythonType` of the compiled library: a fixed-length array of $element in native memory, behind a counted handle.")
    line(" *")
    line(" * - Create one with `$cls(size)` (all zero) or `$cls.of(array)`; a list an exported function returns is wrapped as an")
    line(" *   owned handle. The list never changes length.")
    line(" * - [close] gives up this object's ownership, once; calling it again does nothing. Use after [close] throws")
    line(" *   [IllegalStateException]. An unclosed list is not freed by the garbage collector (agent proposal).")
    line(" * - Passing the same object for two parameters passes the same handle, so the parameters alias as they do in Python.")
    line(" *   A function that returns its argument gives a new object over the same native list: a write through one is seen")
    line(" *   through the other, and each is closed on its own.")
    line(" * - Element writes from several threads to the same list are the caller's responsibility, exactly as for a Kotlin")
    line(" *   array: a racing read sees the old or the new value. Do not call [close] while another thread is using the list.")
    line(" */")
    line("class $cls private constructor(private val lib: $objectName.Handles, pointer: Long) : AutoCloseable {")
    line("    private val owner = java.util.concurrent.atomic.AtomicLong(pointer)")
    line()
    line("    /** The number of elements. */")
    line("    val size: Int = Math.toIntExact(lib.${h}Len.invokeExact(pointer) as Long)")
    line()
    line("    private val data: Long = lib.${h}Data.invokeExact(pointer) as Long")
    line()
    line("    /** A list of [size] zeros. Needs the library loaded. */")
    line("    constructor(size: Int) : this($objectName.native(), allocate($objectName.native(), size))")
    line()
    line("    /** True once [close] has run. */")
    line("    val isClosed: Boolean get() = owner.get() == 0L")
    line()
    line("    /** The native handle for a call; throws [IllegalStateException] when closed. */")
    line("    internal fun pointer(): Long {")
    line("        val p = owner.get()")
    line("        if (p == 0L) throw IllegalStateException(\"$cls is closed\")")
    line("        return p")
    line("    }")
    line()
    line("    operator fun get(index: Int): $element {")
    line("        pointer()")
    line("        checkIndex(index)")
    line("        return lib.rt.read$accessor(data + index.toLong() * ${width}L)")
    line("    }")
    line()
    line("    operator fun set(index: Int, value: $element) {")
    line("        pointer()")
    line("        checkIndex(index)")
    line("        lib.rt.write$accessor(data + index.toLong() * ${width}L, value)")
    line("    }")
    line()
    line("    /** A copy of the elements. */")
    line("    fun to$array(): $array {")
    line("        pointer()")
    line("        val out = $array(size)")
    line("        for (i in out.indices) out[i] = lib.rt.read$accessor(data + i.toLong() * ${width}L)")
    line("        return out")
    line("    }")
    line()
    line("    private fun checkIndex(index: Int) {")
    line("        if (index < 0 || index >= size) throw IndexOutOfBoundsException(\"index \" + index + \" out of bounds for length \" + size)")
    line("    }")
    line()
    line("    /** Gives up this object's ownership of the native list, once. */")
    line("    override fun close() {")
    line("        val p = owner.getAndSet(0L)")
    line("        if (p != 0L) lib.${h}Release.invokeExact(p) as Unit")
    line("    }")
    line()
    line("    override fun toString(): String = \"$cls(size=\" + size + (if (isClosed) \", closed\" else \"\") + \")\"")
    line()
    line("    companion object {")
    line("        /** A new list holding a copy of [values]. Needs the library loaded. */")
    line("        fun of(values: $array): $cls {")
    line("            val list = $cls(values.size)")
    line("            try {")
    line("                for (i in values.indices) list[i] = values[i]")
    line("            } catch (e: Throwable) {")
    line("                list.close()")
    line("                throw e")
    line("            }")
    line("            return list")
    line("        }")
    line()
    line("        /** Wraps a handle the library returned: the caller owns one count of it. */")
    line("        internal fun owned(lib: $objectName.Handles, pointer: Long): $cls = $cls(lib, pointer)")
    line()
    line("        private fun allocate(lib: $objectName.Handles, size: Int): Long {")
    line("            require(size >= 0) { \"size must not be negative: \" + size }")
    line("            val pointer = lib.${h}New.invokeExact(size.toLong()) as Long")
    line("            if (pointer == 0L) throw lib.rt.lastError(lib.lastError)")
    line("            return pointer")
    line("        }")
    line("    }")
    line("}")
    return sb.toString()
}

/**
 * `IntList.kt`: the Kotlin side of the library's `int_list` handle, a `list[int]` that may hold values outside 64 bits
 * (ABI version 2, #465; leader decision 2026-11-16, not owner-confirmed; the shape of the class is an agent proposal,
 * not owner-confirmed). Unlike the other list classes it has no memory to read: every element access is a call into
 * the library, and a failure of that call (an index out of range, an element that does not fit in 64 bits) is the
 * library's own error record as a [TypedPythonAotException], with no bounds check on the Kotlin side.
 */
private fun renderAotIntList(packageName: String, objectName: String): String {
    val sb = StringBuilder()
    fun line(text: String = "") {
        sb.append(text).append('\n')
    }
    line(GENERATED)
    line("//")
    line("// The Kotlin side of the library's counted `list[int]` handle that may hold big ints (abi_version 2). Leader decision")
    line("// 2026-11-16 for the kind, not owner-confirmed; the shape of this class is an agent proposal, not owner-confirmed.")
    line("@file:Suppress(\"unused\")")
    line()
    line("package $packageName")
    line()
    line("/**")
    line(" * A `list[int]` of the compiled library whose elements may be outside 64 bits: a counted handle with no memory of")
    line(" * its own that Kotlin can read. A parameter or result the library types as this kind takes and gives only this class.")
    line(" *")
    line(" * - Cost: [get] and [set] are each a call into the library through a method handle, slower than [I64List], which reads")
    line(" *   native memory directly. Use [I64List] where the library's signature says it, and this class where it says this.")
    line(" * - [get] of an element that does not fit in 64 bits throws [TypedPythonAotException] with class `OverflowError`")
    line(" *   (the message says the element does not fit in 64 bits); the same element reads fine after a [set] of a smaller")
    line(" *   value. [toLongArray] fails the same way if any element does not fit. An index out of range, [get] or [set], throws")
    line(" *   [TypedPythonAotException] with class `IndexError` and the messages of the source language; a negative index counts")
    line(" *   from the end, as in Python. There is no Kotlin-side bounds check.")
    line(" * - Create one with `IntList(size)` (all zero) or `IntList.of(array)`; a list an exported function returns is wrapped")
    line(" *   as an owned handle. The list never changes length.")
    line(" * - Not interchangeable with [I64List] or [F64List]: the types are the protection. Passing a handle of the wrong kind")
    line(" *   at the C level is memory corruption, and the generated functions accept only the kind their signature names.")
    line(" * - [close] gives up this object's ownership, once; calling it again does nothing. Use after [close] throws")
    line(" *   [IllegalStateException]. An unclosed list is not freed by the garbage collector (agent proposal).")
    line(" * - Passing the same object for two parameters passes the same handle, so the parameters alias as they do in Python.")
    line(" * - Threads: [get] and [set] of the same list from several threads are memory-safe. The library takes a small lock")
    line(" *   inside the list for each element access (agent proposal, not owner-confirmed), so a reader sees the old or the")
    line(" *   new element and no big integer is freed twice or used after being freed, unlike [I64List] and [F64List], whose")
    line(" *   racing reads and writes behave as a Kotlin array does. Which of two writers to the same element wins is the")
    line(" *   caller's responsibility. Do not call [close] while another thread is using the list.")
    line(" * - Which list kind a signature has follows from the whole program: a change in a helper that several exports share")
    line(" *   can turn another export's [I64List] into an [IntList], so regenerate and rebuild the callers together.")
    line(" */")
    line("class IntList private constructor(private val lib: $objectName.Handles, pointer: Long) : AutoCloseable {")
    line("    private val owner = java.util.concurrent.atomic.AtomicLong(pointer)")
    line()
    line("    /** The number of elements. */")
    line("    val size: Int = Math.toIntExact(lib.intListLen.invokeExact(pointer) as Long)")
    line()
    line("    /** A list of [size] zeros. Needs the library loaded. */")
    line("    constructor(size: Int) : this($objectName.native(), allocate($objectName.native(), size))")
    line()
    line("    /** True once [close] has run. */")
    line("    val isClosed: Boolean get() = owner.get() == 0L")
    line()
    line("    /** The native handle for a call; throws [IllegalStateException] when closed. */")
    line("    internal fun pointer(): Long {")
    line("        val p = owner.get()")
    line("        if (p == 0L) throw IllegalStateException(\"IntList is closed\")")
    line("        return p")
    line("    }")
    line()
    line("    /** The element at [index] (negative counts from the end); `OverflowError` if it does not fit in 64 bits, `IndexError` out of range. */")
    line("    operator fun get(index: Int): Long {")
    line("        val p = pointer()")
    line("        val out = lib.rt.scratch()")
    line("        val rc = lib.intListGet.invokeExact(p, index.toLong(), out) as Int")
    line("        if (rc != 0) throw lib.rt.lastError(lib.lastError)")
    line("        return lib.rt.readLong(out)")
    line("    }")
    line()
    line("    /** Stores [value] at [index] (negative counts from the end); `IndexError` out of range. */")
    line("    operator fun set(index: Int, value: Long) {")
    line("        val p = pointer()")
    line("        val rc = lib.intListSet.invokeExact(p, index.toLong(), value) as Int")
    line("        if (rc != 0) throw lib.rt.lastError(lib.lastError)")
    line("    }")
    line()
    line("    /** A copy of the elements; fails with `OverflowError` if any element does not fit in 64 bits. */")
    line("    fun toLongArray(): LongArray {")
    line("        pointer()")
    line("        val out = LongArray(size)")
    line("        for (i in out.indices) out[i] = get(i)")
    line("        return out")
    line("    }")
    line()
    line("    /** Gives up this object's ownership of the native list, once. */")
    line("    override fun close() {")
    line("        val p = owner.getAndSet(0L)")
    line("        if (p != 0L) lib.intListRelease.invokeExact(p) as Unit")
    line("    }")
    line()
    line("    override fun toString(): String = \"IntList(size=\" + size + (if (isClosed) \", closed\" else \"\") + \")\"")
    line()
    line("    companion object {")
    line("        /** A new list holding a copy of [values]. Needs the library loaded. */")
    line("        fun of(values: LongArray): IntList {")
    line("            val list = IntList(values.size)")
    line("            try {")
    line("                for (i in values.indices) list[i] = values[i]")
    line("            } catch (e: Throwable) {")
    line("                list.close()")
    line("                throw e")
    line("            }")
    line("            return list")
    line("        }")
    line()
    line("        /** Wraps a handle the library returned: the caller owns one count of it. */")
    line("        internal fun owned(lib: $objectName.Handles, pointer: Long): IntList = IntList(lib, pointer)")
    line()
    line("        private fun allocate(lib: $objectName.Handles, size: Int): Long {")
    line("            require(size >= 0) { \"size must not be negative: \" + size }")
    line("            val pointer = lib.intListNew.invokeExact(size.toLong()) as Long")
    line("            if (pointer == 0L) throw lib.rt.lastError(lib.lastError)")
    line("            return pointer")
    line("        }")
    line("    }")
    line("}")
    return sb.toString()
}

/**
 * `StrList.kt`: the Kotlin side of the library's `str_list` handle, a `list[str]` (ABI version 5; leader decision of
 * 2026-11-30, not owner-confirmed; the shape of the class is an agent proposal, not owner-confirmed). Every item access
 * is a call into the library that copies the item in or out as UTF-8; a failure is the library's error record as a
 * [TypedPythonAotException].
 */
private fun renderAotStrList(packageName: String, objectName: String): String {
    val sb = StringBuilder()
    fun line(text: String = "") {
        sb.append(text).append('\n')
    }
    line(GENERATED)
    line("//")
    line("// The Kotlin side of the library's counted `list[str]` handle (abi_version 5). Leader decision 2026-11-30 for the")
    line("// kind, not owner-confirmed; the shape of this class is an agent proposal, not owner-confirmed.")
    line("@file:Suppress(\"unused\")")
    line()
    line("package $packageName")
    line()
    line("/**")
    line(" * A `list[str]` of the compiled library: a counted handle whose items live in the library.")
    line(" *")
    line(" * - [get] copies the item out as a Kotlin [String]; [set] copies a [String] in. An item that holds a surrogate")
    line(" *   (U+D800..U+DFFF, which Python allows in a str) has no UTF-8 form: [get] of it throws [TypedPythonAotException]")
    line(" *   with class `UnicodeEncodeError`. A [String] with a lone surrogate throws the same before any call. An index out of")
    line(" *   range throws class `IndexError` with the messages of the source language; a negative index counts from the end.")
    line(" * - Create one with `StrList(size)` (empty strings) or `StrList.of(list)`; a list an exported function returns is")
    line(" *   wrapped as an owned handle. The library never changes the length of a list that crosses its boundary.")
    line(" * - [close] gives up this object's ownership, once; calling it again does nothing. Use after [close] throws")
    line(" *   [IllegalStateException]. An unclosed list is not freed by the garbage collector (agent proposal).")
    line(" * - Passing the same object for two parameters passes the same handle, so the parameters alias as they do in Python.")
    line(" * - Threads: each list has its own lock in the library, so [get], [set] and calls that read or store items of the")
    line(" *   same list may run on several threads at once: a reader sees the old or the new item, never a freed one. Which of")
    line(" *   two writers to the same item wins is the caller's responsibility. Do not call [close] while another thread is")
    line(" *   using the list.")
    line(" */")
    line("class StrList private constructor(private val lib: $objectName.Handles, pointer: Long) : AutoCloseable {")
    line("    private val owner = java.util.concurrent.atomic.AtomicLong(pointer)")
    line()
    line("    /** The number of items. */")
    line("    val size: Int = Math.toIntExact(lib.strListLen.invokeExact(pointer) as Long)")
    line()
    line("    /** A list of [size] empty strings. Needs the library loaded. */")
    line("    constructor(size: Int) : this($objectName.native(), allocate($objectName.native(), size))")
    line()
    line("    /** True once [close] has run. */")
    line("    val isClosed: Boolean get() = owner.get() == 0L")
    line()
    line("    /** The native handle for a call; throws [IllegalStateException] when closed. */")
    line("    internal fun pointer(): Long {")
    line("        val p = owner.get()")
    line("        if (p == 0L) throw IllegalStateException(\"StrList is closed\")")
    line("        return p")
    line("    }")
    line()
    line("    /** A copy of the item at [index] (negative counts from the end); `IndexError` out of range. */")
    line("    operator fun get(index: Int): String {")
    line("        val p = pointer()")
    line("        val out = lib.rt.scratch()")
    line("        val rc = lib.strListGet.invokeExact(p, index.toLong(), out, out + 8L) as Int")
    line("        if (rc != 0) throw lib.rt.lastError(lib.lastError)")
    line("        return lib.rt.takeUtf8(lib.free, lib.rt.readLong(out), lib.rt.readLong(out + 8L))")
    line("    }")
    line()
    line("    /** Stores a copy of [value] at [index] (negative counts from the end); `IndexError` out of range. */")
    line("    operator fun set(index: Int, value: String) {")
    line("        val p = pointer()")
    line("        val s = lib.rt.utf8(value)")
    line("        val rc = lib.strListSet.invokeExact(p, index.toLong(), s.address, s.length) as Int")
    line("        java.lang.ref.Reference.reachabilityFence(s)")
    line("        if (rc != 0) throw lib.rt.lastError(lib.lastError)")
    line("    }")
    line()
    line("    /** A copy of the items. */")
    line("    fun toList(): List<String> {")
    line("        pointer()")
    line("        return List(size) { get(it) }")
    line("    }")
    line()
    line("    /** Gives up this object's ownership of the native list, once. */")
    line("    override fun close() {")
    line("        val p = owner.getAndSet(0L)")
    line("        if (p != 0L) lib.strListRelease.invokeExact(p) as Unit")
    line("    }")
    line()
    line("    override fun toString(): String = \"StrList(size=\" + size + (if (isClosed) \", closed\" else \"\") + \")\"")
    line()
    line("    companion object {")
    line("        /** A new list holding a copy of [values]. Needs the library loaded. */")
    line("        fun of(values: List<String>): StrList {")
    line("            val list = StrList(values.size)")
    line("            try {")
    line("                for (i in values.indices) list[i] = values[i]")
    line("            } catch (e: Throwable) {")
    line("                list.close()")
    line("                throw e")
    line("            }")
    line("            return list")
    line("        }")
    line()
    line("        /** Wraps a handle the library returned: the caller owns one count of it. */")
    line("        internal fun owned(lib: $objectName.Handles, pointer: Long): StrList = StrList(lib, pointer)")
    line()
    line("        private fun allocate(lib: $objectName.Handles, size: Int): Long {")
    line("            require(size >= 0) { \"size must not be negative: \" + size }")
    line("            val pointer = lib.strListNew.invokeExact(size.toLong()) as Long")
    line("            if (pointer == 0L) throw lib.rt.lastError(lib.lastError)")
    line("            return pointer")
    line("        }")
    line("    }")
    line("}")
    return sb.toString()
}

/**
 * `StrOptList.kt`: the Kotlin side of the `str_opt_list` handle, a `list[str | None]` (ABI version 6; leader decision of
 * 2026-11-30, not owner-confirmed). The class of [renderAotStrList] with `String?` items: None is null, a new list holds
 * Nones, and the items cross with `utf8Opt` / `takeUtf8Opt`.
 */
private fun renderAotStrOptList(packageName: String, objectName: String): String {
    var t = renderAotStrList(packageName, objectName)
    for ((a, b) in listOf(
        "StrList" to "StrOptList", "strList" to "strOptList", "List<String>" to "List<String?>",
        "operator fun get(index: Int): String {" to "operator fun get(index: Int): String? {",
        "value: String)" to "value: String?)", "lib.rt.utf8(value)" to "lib.rt.utf8Opt(value)",
        "lib.rt.takeUtf8(" to "lib.rt.takeUtf8Opt(", "`list[str]`" to "`list[str | None]`", "(abi_version 5)" to "(abi_version 6)",
        "A list of [size] empty strings." to "A list of [size] Nones (null).", "(empty strings)" to "(all None)",
        "[get] copies the item out as a Kotlin [String]; [set] copies a [String] in." to
            "[get] copies the item out as a Kotlin [String], null for None; [set] copies a [String] or null in.",
    )) {
        check(a in t) { "StrOptList: `$a` is not in the StrList text" }
        t = t.replace(a, b)
    }
    return t
}

/**
 * `DictI64I64.kt` / `DictI64F64.kt` / `DictI64Bool.kt`: the Kotlin side of one dict handle of ABI version 3 (#443, tier
 * S2b; agent proposal, not owner-confirmed). Read-only on the Kotlin side: a dict is made whole by [of], and the library
 * never writes a dict that crosses its boundary, so no Kotlin code can race on one. Every access is a call into the
 * library; a failure is the library's error record as a [TypedPythonAotException].
 */
private fun renderAotDict(packageName: String, objectName: String, type: String): String {
    val cls = aotDictClassName(type)
    val h = cls.replaceFirstChar(Char::lowercaseChar)
    val value = AOT_DICT_VALUE.getValue(type)
    val key = AOT_DICT_KEY.getValue(type)
    val kt = kotlinType(value)
    val kk = kotlinType(key)
    val pyName = { t: String ->
        when (t) {
            "i64" -> "int"
            "f64" -> "float"
            "str" -> "str"
            else -> "bool"
        }
    }
    val py = "${pyName(key)}, ${pyName(value)}"
    val ver = if (key == "str" || value == "str") 6 else 3
    // a str result is two slots (address, length), read and freed by takeUtf8
    val read = { t: String, at: String ->
        when (t) {
            "i64" -> "lib.rt.readLong($at)"
            "f64" -> "lib.rt.readDouble($at)"
            "str" -> "lib.rt.takeUtf8(lib.free, lib.rt.readLong($at), lib.rt.readLong($at + 8L))"
            else -> "lib.rt.readByte($at).toInt() != 0"
        }
    }
    val carry = { v: String -> if (value == "bool") "(if ($v) 1 else 0).toByte()" else v }
    // the key as call arguments: a str key is converted once (`__k`) and kept reachable until the call returns
    val keyPrep = if (key == "str") "        val __k = lib.rt.utf8(key)\n" else ""
    val keyArgs = if (key == "str") "__k.address, __k.length" else "key"
    val keyFence = if (key == "str") "        java.lang.ref.Reference.reachabilityFence(__k)\n" else ""
    val keySlots = aotSlots(key) * 8L
    val valueAt = "s + ${8L + keySlots}L"
    val sb = StringBuilder()
    fun line(text: String = "") {
        sb.append(text).append('\n')
    }
    line(GENERATED)
    line("//")
    line("// The Kotlin side of the library's counted `dict[$py]` handle (abi_version $ver). Agent proposal, not owner-confirmed.")
    line("@file:Suppress(\"unused\")")
    line()
    line("package $packageName")
    line()
    line("/**")
    line(" * A `dict[$py]` of the compiled library, behind a counted handle: the items in their insertion order, as in Python.")
    line(" *")
    line(" * - Read-only here. Create one with `$cls.of(map)` (the items in the map's iteration order); a dict an exported function")
    line(" *   returns is wrapped as an owned handle. The library never writes a dict that crosses its boundary (a function that")
    line(" *   would is not exported), so one object may be read, and passed to calls, from several threads at once.")
    line(" * - Every access is a call into the library. [get] of a missing key is null; a key or value outside 64 bits (an int")
    line(" *   that grew inside the library) throws [TypedPythonAotException] with class `OverflowError`, from [get] and [toMap].")
    line(" * - [close] gives up this object's ownership, once; calling it again does nothing. Use after [close] throws")
    line(" *   [IllegalStateException]. An unclosed dict is not freed by the garbage collector (agent proposal).")
    line(" *   A function that returns its argument gives a new object over the same native dict; each is closed on its own.")
    line(" *   Do not call [close] while another thread is using the dict.")
    line(" */")
    line("class $cls private constructor(private val lib: $objectName.Handles, pointer: Long) : AutoCloseable {")
    line("    private val owner = java.util.concurrent.atomic.AtomicLong(pointer)")
    line()
    line("    /** True once [close] has run. */")
    line("    val isClosed: Boolean get() = owner.get() == 0L")
    line()
    line("    /** The native handle for a call; throws [IllegalStateException] when closed. */")
    line("    internal fun pointer(): Long {")
    line("        val p = owner.get()")
    line("        if (p == 0L) throw IllegalStateException(\"$cls is closed\")")
    line("        return p")
    line("    }")
    line()
    line("    /** The number of items. */")
    line("    val size: Int get() = Math.toIntExact(lib.${h}Len.invokeExact(pointer()) as Long)")
    line()
    line("    /** The value under [key], or null when there is none; `OverflowError` for an int value outside 64 bits. */")
    line("    operator fun get(key: $kk): $kt? {")
    line("        val p = pointer()")
    sb.append(keyPrep)
    line("        val out = lib.rt.scratch()")
    line("        val rc = lib.${h}Get.invokeExact(p, $keyArgs, ${if (value == "str") "out, out + 8L" else "out"}) as Int")
    sb.append(keyFence)
    line("        if (rc != 0) {")
    line("            val e = lib.rt.lastError(lib.lastError)")
    line("            if (e.className == \"KeyError\") return null")
    line("            throw e")
    line("        }")
    line("        return ${read(value, "out")}")
    line("    }")
    line()
    line("    /** `key in d`. */")
    line("    fun containsKey(key: $kk): Boolean {")
    line("        val p = pointer()")
    sb.append(keyPrep)
    line("        val rc = lib.${h}Contains.invokeExact(p, $keyArgs) as Int")
    sb.append(keyFence)
    line("        if (rc < 0) throw lib.rt.lastError(lib.lastError)")
    line("        return rc == 1")
    line("    }")
    line()
    line("    /** A copy of the items in their order; `OverflowError` if a key or value does not fit in 64 bits. */")
    line("    fun toMap(): Map<$kk, $kt> {")
    line("        val p = pointer()")
    line("        val out = LinkedHashMap<$kk, $kt>()")
    line("        val s = lib.rt.scratch()")
    line("        lib.rt.writeLong(s, 0L)")
    line("        while (true) {")
    val nextOuts = (listOf("s + 8L") + (1 until aotSlots(key) + aotSlots(value)).map { "s + ${8L + 8L * it}L" }).joinToString(", ")
    line("            val rc = lib.${h}Next.invokeExact(p, s, $nextOuts) as Int")
    line("            if (rc == 0) return out")
    line("            if (rc != 1) throw lib.rt.lastError(lib.lastError)")
    line("            val k: $kk = ${read(key, "s + 8L")}")
    line("            out[k] = ${read(value, valueAt)}")
    line("        }")
    line("    }")
    line()
    line("    /** Gives up this object's ownership of the native dict, once. */")
    line("    override fun close() {")
    line("        val p = owner.getAndSet(0L)")
    line("        if (p != 0L) lib.${h}Release.invokeExact(p) as Unit")
    line("    }")
    line()
    line("    override fun toString(): String = if (isClosed) \"$cls(closed)\" else \"$cls(size=\" + size + \")\"")
    line()
    line("    companion object {")
    line("        /** A new dict holding the items of [items], in its iteration order. Needs the library loaded. */")
    line("        fun of(items: Map<$kk, $kt>): $cls {")
    line("            val lib = $objectName.native()")
    line("            val pointer = lib.${h}New.invokeExact() as Long")
    line("            if (pointer == 0L) throw lib.rt.lastError(lib.lastError)")
    line("            val dict = $cls(lib, pointer)")
    line("            try {")
    line("                for (item in items) {")
    line("                    val k: $kk = item.key")
    line("                    val v: $kt = item.value")
    val setKey = if (key == "str") "__k.address, __k.length" else "k"
    val setValue = if (value == "str") "__v.address, __v.length" else carry("v")
    if (key == "str") line("                    val __k = lib.rt.utf8(k)")
    if (value == "str") line("                    val __v = lib.rt.utf8(v)")
    line("                    val rc = lib.${h}Set.invokeExact(pointer, $setKey, $setValue) as Int")
    if (key == "str") line("                    java.lang.ref.Reference.reachabilityFence(__k)")
    if (value == "str") line("                    java.lang.ref.Reference.reachabilityFence(__v)")
    line("                    if (rc != 0) throw lib.rt.lastError(lib.lastError)")
    line("                }")
    line("            } catch (e: Throwable) {")
    line("                dict.close()")
    line("                throw e")
    line("            }")
    line("            return dict")
    line("        }")
    line()
    line("        /** Wraps a handle the library returned: the caller owns one count of it. */")
    line("        internal fun owned(lib: $objectName.Handles, pointer: Long): $cls = $cls(lib, pointer)")
    line("    }")
    line("}")
    return sb.toString()
}

/**
 * `IntListList.kt` / `F64ListList.kt`: the Kotlin side of one list-of-lists handle of ABI version 4 (#443; the shape is a
 * leader decision of 2026-11-30, not owner-confirmed; the shape of the class is an agent proposal, not owner-confirmed).
 * The rows are the row kind's own class ([IntList] or [F64List]), shared as in Python: [get] gives a new object over the
 * same native row, which the caller closes. Every access is a call into the library; a failure is the library's error
 * record as a [TypedPythonAotException].
 */
private fun renderAotNestedList(packageName: String, objectName: String, type: String): String {
    val cls = aotDictClassName(type)
    val h = cls.replaceFirstChar(Char::lowercaseChar)
    val row = kotlinType(AOT_NESTED_ROW.getValue(type))
    val (array, py) = when (type) {
        "int_list_list" -> "LongArray" to "int"
        "str_list_list" -> "List<String>" to "str"          // ABI version 5: StrList rows
        "str_opt_list_list" -> "List<String?>" to "str | None"  // ABI version 6: StrOptList rows
        else -> "DoubleArray" to "float"
    }
    val copy = if (type == "str_list_list" || type == "str_opt_list_list") "toList" else "to$array"
    val sb = StringBuilder()
    fun line(text: String = "") {
        sb.append(text).append('\n')
    }
    line(GENERATED)
    line("//")
    line("// The Kotlin side of the library's counted `list[list[$py]]` handle (abi_version 4). Leader decision 2026-11-30 for the")
    line("// shape, not owner-confirmed; the shape of this class is an agent proposal, not owner-confirmed.")
    line("@file:Suppress(\"unused\")")
    line()
    line("package $packageName")
    line()
    line("/**")
    line(" * A `list[list[$py]]` of the compiled library, behind a counted handle: a list of [$row] rows, shared as in Python.")
    line(" *")
    line(" * - Create one with `$cls()` (empty) and [add], or `$cls.of(rows)`; a list an exported function returns is wrapped as an")
    line(" *   owned handle. [get] gives the row itself, not a copy, as a new [$row] object that you close; a change to its")
    line(" *   elements shows wherever the row is. [add] and [set] share the row you pass (close it afterwards as usual).")
    line(" * - An index out of range throws [TypedPythonAotException] with class `IndexError` and the messages of the source")
    line(" *   language; a negative index counts from the end, as in Python. There is no Kotlin-side bounds check.")
    line(" * - Threads: the library never writes a list of lists that crosses its boundary (a function that would is not exported),")
    line(" *   so one object may be read, and passed to calls, from several threads at once. Build it with [add] and [set] before")
    line(" *   you share it: an [add] or [set] while another thread uses the same list is a data race, the caller's to prevent.")
    line(" * - [close] gives up this object's ownership, once; calling it again does nothing. Use after [close] throws")
    line(" *   [IllegalStateException]. An unclosed list is not freed by the garbage collector (agent proposal).")
    line(" *   A function that returns its argument gives a new object over the same native list; each is closed on its own.")
    line(" *   Do not call [close] while another thread is using the list.")
    line(" */")
    line("class $cls private constructor(private val lib: $objectName.Handles, pointer: Long) : AutoCloseable {")
    line("    private val owner = java.util.concurrent.atomic.AtomicLong(pointer)")
    line()
    line("    /** An empty list. Needs the library loaded. */")
    line("    constructor() : this($objectName.native(), allocate($objectName.native()))")
    line()
    line("    /** True once [close] has run. */")
    line("    val isClosed: Boolean get() = owner.get() == 0L")
    line()
    line("    /** The native handle for a call; throws [IllegalStateException] when closed. */")
    line("    internal fun pointer(): Long {")
    line("        val p = owner.get()")
    line("        if (p == 0L) throw IllegalStateException(\"$cls is closed\")")
    line("        return p")
    line("    }")
    line()
    line("    /** The number of rows. */")
    line("    val size: Int get() = Math.toIntExact(lib.${h}Len.invokeExact(pointer()) as Long)")
    line()
    line("    /** The row at [index] (negative counts from the end), shared: a new object over the same native row, to close. */")
    line("    operator fun get(index: Int): $row {")
    line("        val p = pointer()")
    line("        val out = lib.rt.scratch()")
    line("        val rc = lib.${h}Get.invokeExact(p, index.toLong(), out) as Int")
    line("        if (rc != 0) throw lib.rt.lastError(lib.lastError)")
    line("        return $row.owned(lib, lib.rt.readLong(out))")
    line("    }")
    line()
    line("    /** `l[index] = row` (negative counts from the end), the row shared. */")
    line("    operator fun set(index: Int, row: $row) {")
    line("        val rc = lib.${h}Set.invokeExact(pointer(), index.toLong(), row.pointer()) as Int")
    line("        if (rc != 0) throw lib.rt.lastError(lib.lastError)")
    line("    }")
    line()
    line("    /** `l.append(row)`, the row shared. */")
    line("    fun add(row: $row) {")
    line("        val rc = lib.${h}Append.invokeExact(pointer(), row.pointer()) as Int")
    line("        if (rc != 0) throw lib.rt.lastError(lib.lastError)")
    line("    }")
    line()
    line("    /** A copy of the rows. */")
    line("    fun toList(): List<$array> {")
    line("        val out = ArrayList<$array>()")
    line("        for (i in 0 until size) get(i).use { out.add(it.$copy()) }")
    line("        return out")
    line("    }")
    line()
    line("    /** Gives up this object's ownership of the native list, once. */")
    line("    override fun close() {")
    line("        val p = owner.getAndSet(0L)")
    line("        if (p != 0L) lib.${h}Release.invokeExact(p) as Unit")
    line("    }")
    line()
    line("    override fun toString(): String = if (isClosed) \"$cls(closed)\" else \"$cls(size=\" + size + \")\"")
    line()
    line("    companion object {")
    line("        /** A new list holding a copy of each of [rows]. Needs the library loaded. */")
    line("        fun of(rows: List<$array>): $cls {")
    line("            val list = $cls()")
    line("            try {")
    line("                for (r in rows) $row.of(r).use { list.add(it) }")
    line("            } catch (e: Throwable) {")
    line("                list.close()")
    line("                throw e")
    line("            }")
    line("            return list")
    line("        }")
    line()
    line("        /** Wraps a handle the library returned: the caller owns one count of it. */")
    line("        internal fun owned(lib: $objectName.Handles, pointer: Long): $cls = $cls(lib, pointer)")
    line()
    line("        private fun allocate(lib: $objectName.Handles): Long {")
    line("            val pointer = lib.${h}New.invokeExact() as Long")
    line("            if (pointer == 0L) throw lib.rt.lastError(lib.lastError)")
    line("            return pointer")
    line("        }")
    line("    }")
    line("}")
    return sb.toString()
}
