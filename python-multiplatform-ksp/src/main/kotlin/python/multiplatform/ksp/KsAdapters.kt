package python.multiplatform.ksp

import com.google.devtools.ksp.getAllSuperTypes
import com.google.devtools.ksp.symbol.ClassKind
import com.google.devtools.ksp.symbol.KSClassDeclaration
import com.google.devtools.ksp.symbol.KSFunctionDeclaration
import com.google.devtools.ksp.symbol.KSType
import com.google.devtools.ksp.symbol.KSTypeAlias
import com.google.devtools.ksp.symbol.KSTypeParameter
import com.google.devtools.ksp.symbol.KSTypeReference
import com.google.devtools.ksp.symbol.Modifier
import com.google.devtools.ksp.symbol.Variance

private const val PY_OBJECT_QUALIFIED_NAME = "python.multiplatform.ffi.PyObject"

/**
 * Reduces a resolved KSP type to the plain data [castExpression]/[wrapReturnExpression] work on.
 *
 * When [allowTopLevelSuspendFunction] is `true` (parameter positions of functions/constructors,
 * SPEC U-5a, #164 item 7), a `suspend` function type is rendered as a `suspend (...) -> ...` cast
 * target and carries `kotlin.coroutines.SuspendFunctionN(Arg1,...)->Ret` as its slot metadata name.
 */
fun KSType.toShape(
    allowTopLevelSuspendFunction: Boolean = false,
    typeParameters: Map<String, KSType?> = emptyMap(),
): TypeShape {
    val expanded = expandTypeAlias(this)
    val ownParam = expanded.declaration as? KSTypeParameter
    if (ownParam != null) {
        val name = ownParam.name.asString()
        if (name in typeParameters) {
            val bound = typeParameters[name]
            if (bound == null) {
                return TypeShape("kotlin.Any", nullable = true, rendered = "kotlin.Any")
            }
            val boundShape = bound.toShape(allowTopLevelSuspendFunction = false)
            return boundShape.copy(nullable = boundShape.nullable || isMarkedNullable || expanded.isMarkedNullable)
        }
    }
    if (allowTopLevelSuspendFunction && expanded.isSuspendFunctionType) {
        val arity = expanded.arguments.size - 1
        val argTypes = expanded.arguments.dropLast(1).mapNotNull { it.type?.resolve() }
        val retType = expanded.arguments.lastOrNull()?.type?.resolve()
        if (arity in 0..MAX_SUSPEND_FUNCTION_ARITY && argTypes.size == arity && retType != null) {
            val argShapes = argTypes.map { it.toShape(allowTopLevelSuspendFunction = false, typeParameters = typeParameters) }
            val retShape = retType.toShape(allowTopLevelSuspendFunction = false, typeParameters = typeParameters)
            val argNames = argShapes.map { it.qualifiedName }
            val retName = retShape.qualifiedName
            val slotName = "kotlin.coroutines.SuspendFunction$arity(" +
                argNames.joinToString(",") + ")->" + retName
            val renderedArgs = argShapes.joinToString(", ") { s ->
                s.rendered + if (s.nullable) "?" else ""
            }
            val renderedRet = retShape.rendered + if (retShape.nullable) "?" else ""
            val castType = "(suspend ($renderedArgs) -> $renderedRet)"
            return TypeShape(
                qualifiedName = castType,
                nullable = isMarkedNullable || expanded.isMarkedNullable,
                rendered = castType,
                slotTypeName = slotName,
            )
        }
    }
    val qualifiedName = declaration.qualifiedName?.asString() ?: "kotlin.Any"
    if (allowTopLevelSuspendFunction) {
        suspendSamShapeOrNull(expanded, isMarkedNullable || expanded.isMarkedNullable, typeParameters)?.let { return it }
    }
    return TypeShape(qualifiedName, isMarkedNullable, rendered = renderWithArguments(qualifiedName, typeParameters))
}

internal fun KSType.mentionsTypeParameter(): Boolean {
    val expanded = expandTypeAlias(this)
    if (expanded.declaration is KSTypeParameter) return true
    return expanded.arguments.any { arg ->
        arg.type?.resolve()?.mentionsTypeParameter() == true
    }
}

/**
 * A `fun interface` whose single abstract method is `suspend` (SPEC U-5c, #164 item 3), as a slot
 * that takes both a Kotlin handle of the interface and a Python callable: the read expression
 * checks `v is kotlin.Function(N+1)<*, ...>` (what a `suspend (...) -> R` value is at run time) and
 * wraps it in a SAM lambda, otherwise casts to the interface.
 *
 * [typeParameters] is the enclosing declaration's substitution map (SPEC U-11, #492): a generic
 * member's `FlowCollector<T>` renders `T` through it exactly as every other parameter of that
 * member does, so the cast target and the SAM lambda's parameter agree with the receiver cast.
 * The interface's own type parameters are substituted from the use site's arguments wherever
 * they occur in the method's signature, nested (`take(batch: List<T>)`) or at the top, and the
 * use-site argument is itself resolved through [typeParameters]. Resolving a nested occurrence
 * through the enclosing map instead bound the interface's `T` only when the enclosing declaration
 * happened to use the same name, and rendered it `kotlin.Any` beside an interface cast of
 * `Sink<kotlin.Any?>` otherwise, which does not compile. A star projection at the use site reads
 * as `kotlin.Any?`.
 */
private fun suspendSamShapeOrNull(
    expanded: KSType,
    nullable: Boolean,
    typeParameters: Map<String, KSType?>,
): TypeShape? {
    val cls = expanded.declaration as? KSClassDeclaration ?: return null
    if (cls.classKind != ClassKind.INTERFACE || Modifier.FUN !in cls.modifiers) return null
    val abstractMethods = cls.declarations.filterIsInstance<KSFunctionDeclaration>()
        .filter { it.isAbstract }
        .toList()
    val method = abstractMethods.singleOrNull() ?: return null
    if (Modifier.SUSPEND !in method.modifiers) return null
    val arity = method.parameters.size
    if (arity !in 0..MAX_SUSPEND_FUNCTION_ARITY) return null
    val qualified = cls.qualifiedName?.asString() ?: return null
    val interfaceType = expanded.renderWithArguments(qualified, typeParameters)
    // The interface's own type parameters, bound to what the use site says (`null` is a star
    // projection or a missing argument: unbounded, `kotlin.Any?`). The abstract method of a
    // `fun interface` has no type parameters of its own, so these are the only ones its
    // signature can mention.
    val typeArgMap: Map<String, KSType?> = cls.typeParameters.mapIndexed { idx, tp ->
        val argument = expanded.arguments.getOrNull(idx)
        tp.name.asString() to if (argument == null || argument.variance == Variance.STAR) null else argument.type?.resolve()
    }.toMap()
    // Substitutes the interface's type parameters at any depth (`take(batch: List<T>)`), each
    // through its use-site argument and that through [typeParameters], the way the artifact
    // walker's `substituteKmTypeParams` recurses by id. A flat map could not do this: the
    // use-site argument may itself mention an enclosing type parameter (`Sink<List<E>>`), and
    // the enclosing declaration may reuse the interface's name for a different parameter.
    fun renderSamType(type: KSType): TypeShape {
        val expandedType = expandTypeAlias(type)
        val nullable = type.isMarkedNullable || expandedType.isMarkedNullable
        val ownParam = expandedType.declaration as? KSTypeParameter
        if (ownParam != null) {
            val name = ownParam.name.asString()
            if (name !in typeArgMap) return TypeShape("kotlin.Any", nullable, rendered = "kotlin.Any")
            val useSite = typeArgMap[name] ?: return TypeShape("kotlin.Any", nullable = true, rendered = "kotlin.Any")
            val shape = useSite.toShape(allowTopLevelSuspendFunction = false, typeParameters = typeParameters)
            return shape.copy(nullable = shape.nullable || nullable)
        }
        val classDeclaration = expandedType.declaration as? KSClassDeclaration
            ?: return expandedType.toShape(allowTopLevelSuspendFunction = false, typeParameters = typeParameters)
        val name = classDeclaration.qualifiedName?.asString() ?: "kotlin.Any"
        if (expandedType.arguments.isEmpty()) return TypeShape(name, nullable, rendered = name)
        val renderedArguments = expandedType.arguments.joinToString(", ") { argument ->
            if (argument.variance == Variance.STAR) return@joinToString "*"
            val argumentType = argument.type?.resolve() ?: return@joinToString "*"
            val shape = renderSamType(argumentType)
            shape.rendered + if (shape.nullable) "?" else ""
        }
        return TypeShape(name, nullable, rendered = "$name<$renderedArguments>")
    }
    fun resolveSamType(ref: KSTypeReference?): Pair<String, String> {
        val resolved = ref?.resolve() ?: return "kotlin.Unit" to "kotlin.Unit"
        val shape = renderSamType(resolved)
        return shape.qualifiedName to shape.rendered + if (shape.nullable) "?" else ""
    }
    val params = method.parameters.map { resolveSamType(it.type) }
    val (retName, retRendered) = resolveSamType(method.returnType)
    val slotName = "$qualified|kotlin.coroutines.SuspendFunction$arity(" +
        params.joinToString(",") { it.first } + ")->" + retName
    val suspendFnType = "(suspend (${params.joinToString(", ") { it.second }}) -> $retRendered)"
    val fnCheck = "kotlin.Function${arity + 1}<" + List(arity + 2) { "*" }.joinToString(", ") + ">"
    val names = (0 until arity).map { "p$it" }
    val arrow = if (arity == 0) "" else names.joinToString(", ", postfix = " -> ")
    val convert = "v -> if (v is $fnCheck) $interfaceType { $arrow(v as $suspendFnType).invoke(${names.joinToString(", ")}) } else v as $interfaceType"
    val readTemplate = if (nullable) "((%s)?.let { $convert })" else "((%s).let { $convert })"
    return TypeShape(
        qualifiedName = qualified,
        nullable = nullable,
        rendered = interfaceType,
        slotTypeName = slotName,
        customReadTemplate = readTemplate,
    )
}

/**
 * The shape of a **property or a parameter** (SPEC B-5d, #737). A function type, other than a `suspend` or a `@Composable`
 * one, takes a Kotlin handle and a Python callable: the callable becomes a Kotlin lambda of the declared type around a
 * `PythonCallback`, which owns it. Any other type is answered as [toShape] answers it.
 */
internal fun KSType.toWritableShape(
    allowTopLevelSuspendFunction: Boolean = false,
    typeParameters: Map<String, KSType?> = emptyMap(),
): TypeShape {
    val shape = toShape(allowTopLevelSuspendFunction, typeParameters)
    val expanded = expandTypeAlias(this)
    if (!expanded.isFunctionType) return shape
    // A `@Composable` lambda needs a composer, which only the binding layer has.
    if (expanded.annotations.any { it.shortName.asString() == "Composable" }) return shape
    val types = expanded.arguments.map { (it.type?.resolve() ?: return shape).toShape(typeParameters = typeParameters) }
    return callbackShape(
        shape.copy(nullable = shape.nullable || expanded.isMarkedNullable),
        expanded.toShape(typeParameters = typeParameters).rendered,
        types.dropLast(1),
        types.last(),
    )
}

private const val MAX_SUSPEND_FUNCTION_ARITY = 5

private tailrec fun expandTypeAlias(type: KSType): KSType {
    val alias = type.declaration as? KSTypeAlias ?: return type
    return expandTypeAlias(alias.type.resolve())
}

/**
 * `pkg.Type` for a plain type, `pkg.Type<pkg.Arg, *>` for a generic one -- what a cast in
 * generated source needs, since `x as kotlin.collections.List` does not compile.
 *
 * Use-site variance (`Array<out String>`) is deliberately dropped: the cast is unchecked either
 * way, and an invariant cast target still satisfies a projected parameter. A star projection
 * stays a star, because there is nothing else to write for it. A type argument that is itself a
 * type *parameter* (`T`) has no qualified name and would render as an unresolved reference;
 * [BindingPolicy] rejects every declaration that can produce one before this is reached, and the
 * fallbacks to `*` here are the belt to that pair of braces.
 */
private fun KSType.renderWithArguments(
    qualifiedName: String,
    typeParameters: Map<String, KSType?> = emptyMap(),
): String {
    if (arguments.isEmpty()) return qualifiedName
    val renderedArguments = arguments.joinToString(", ") { argument ->
        if (argument.variance == Variance.STAR) return@joinToString "*"
        val argumentType = argument.type?.resolve() ?: return@joinToString "*"
        if (argumentType.declaration is KSTypeParameter) {
            val shape = argumentType.toShape(allowTopLevelSuspendFunction = false, typeParameters = typeParameters)
            return@joinToString shape.rendered + if (shape.nullable) "?" else ""
        }
        if (argumentType.declaration !is KSClassDeclaration) return@joinToString "*"
        val inner = argumentType.declaration.qualifiedName?.asString() ?: return@joinToString "*"
        argumentType.renderWithArguments(inner, typeParameters) + if (argumentType.isMarkedNullable) "?" else ""
    }
    return "$qualifiedName<$renderedArguments>"
}

fun KSTypeReference.toShape(
    allowTopLevelSuspendFunction: Boolean = false,
    typeParameters: Map<String, KSType?> = emptyMap(),
): TypeShape = resolve().toShape(allowTopLevelSuspendFunction, typeParameters)

/**
 * Whether [type] can be named in generated source as a classifier Python can actually reach a
 * call or member surface through -- not merely one the Kotlin compiler happens to accept.
 *
 * A `suspend` function type (`suspend (Long) -> Long`) is a legitimate `KSType`
 * ([KSType.isSuspendFunctionType] is true) but its declaration
 * (`kotlin.coroutines.SuspendFunctionN`) is compiler-synthesized, not something this
 * compilation's KSP scan ever visits as source. It gets no `ReflectedClass`, so `invoke` has no
 * table entry -- the generated cast (`args[0] as kotlin.coroutines.SuspendFunction1<...>`)
 * compiles and the runtime checkcast passes regardless (`docs/design/upcall.md` §5.3,
 * `GeneratedSuspendTest`), so nothing downstream catches this. What would cross is a handle
 * Python can hold and hand back and nothing else.
 *
 * Recurses into type arguments so `List<suspend () -> Unit>` is caught the same way a bare
 * `suspend (Long) -> Long` is: the generated cast nests the same unusable classifier one level
 * down (`kotlin.collections.List<kotlin.coroutines.SuspendFunction0<kotlin.Unit>>`), and it
 * compiles the same way -- observed, not assumed.
 *
 * A `typealias` for a suspend function type (`typealias LongHandler = suspend (Long) -> Long`)
 * needs its own step: measured, not assumed like the case above -- [KSType.isSuspendFunctionType]
 * answers `false` for the alias-typed `KSType` itself (its [KSType.declaration] is the
 * [KSTypeAlias], and the check does not look through it), so without expanding the alias here
 * `runsHandler(handler: LongHandler)` would cast to `fixture.library.LongHandler`, a real
 * source-level classifier, and pass every check while still being uncallable underneath. Expanding
 * one level of alias (not substituting a generic typealias's own type parameters, which this
 * codebase has none of) is enough to make [KSType.isSuspendFunctionType] answer for the real
 * shape.
 */
fun isExposableType(type: KSType): Boolean {
    val aliasDeclaration = type.declaration as? KSTypeAlias
    if (aliasDeclaration != null) return isExposableType(aliasDeclaration.type)
    if (type.isSuspendFunctionType) return false
    return type.arguments.all { argument ->
        val argumentType = argument.type?.resolve() ?: return@all true
        isExposableType(argumentType)
    }
}

/**
 * [isExposableType] for a **parameter** position (SPEC U-5a; #164 item 7): allows a top-level
 * `suspend` function type of arity `0..5` (including nullable forms and `typealias`es thereof)
 * whose own argument and return types are exposable. Return types, properties, and `suspend`
 * function types nested inside generic type arguments remain rejected by [isExposableType].
 */
fun isExposableParameterType(type: KSType): Boolean {
    val expanded = expandTypeAlias(type)
    if (expanded.isSuspendFunctionType) {
        // Extension suspend function types (`suspend R.() -> T`) are excluded for now (SPEC U-5a).
        if (expanded.annotations.any { it.shortName.asString() == "ExtensionFunctionType" }) return false
        val arity = expanded.arguments.size - 1
        if (arity !in 0..MAX_SUSPEND_FUNCTION_ARITY) return false
        return expanded.arguments.all { argument ->
            val argumentType = argument.type?.resolve() ?: return@all false
            isExposableType(argumentType)
        }
    }
    return isExposableType(expanded)
}

/** [isExposableParameterType] from a parameter's [KSTypeReference]. */
fun isExposableParameterType(typeRef: KSTypeReference): Boolean = isExposableParameterType(typeRef.resolve())

/** [isExposableType] from the [KSTypeReference] a parameter, return type or property carries. */
fun isExposableType(typeRef: KSTypeReference): Boolean = isExposableType(typeRef.resolve())

/**
 * Whether [type] is [python.multiplatform.ffi.PyObject] or one of its subclasses (`PyInt`,
 * `PyList`, ... every wrapper the object model exposes). A field of this type is a Python
 * reference the Kotlin object holds, and `tp_traverse` must see it -- see
 * `docs/design/object-lifetime.md`'s "Cycle collection is part of the table's job".
 */
fun isPyObjectType(type: KSType): Boolean {
    val declaration = type.declaration
    if (declaration.qualifiedName?.asString() == PY_OBJECT_QUALIFIED_NAME) return true
    val classDeclaration = declaration as? KSClassDeclaration ?: return false
    return classDeclaration.getAllSuperTypes().any {
        it.declaration.qualifiedName?.asString() == PY_OBJECT_QUALIFIED_NAME
    }
}
