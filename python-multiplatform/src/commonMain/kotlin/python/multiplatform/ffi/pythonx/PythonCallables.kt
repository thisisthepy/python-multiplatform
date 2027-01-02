package python.multiplatform.ffi.pythonx

import python.multiplatform.ffi.PyObject
import python.multiplatform.ffi.Python3
import python.multiplatform.ffi.exceptions.PyException
import python.multiplatform.ffi.exceptions.isNoneObject
import python.multiplatform.ffi.types.basic.PyBool
import python.multiplatform.ffi.types.basic.PyFloat
import python.multiplatform.ffi.types.basic.PyInt
import python.multiplatform.ffi.types.basic.PyNone
import python.multiplatform.ffi.types.basic.PyString
import python.multiplatform.ffi.upcall.KotlinSurface
import python.multiplatform.ffi.upcall.PendingCall
import python.multiplatform.reflection.ExposedCallable
import python.multiplatform.reflection.FunctionTableFragment
import python.multiplatform.ffi.withGIL
import python.multiplatform.reflection.HandleTable
import python.multiplatform.reflection.ObjectReference
import python.multiplatform.reflection.PlatformMutex
import python.multiplatform.reflection.TypeTag
import python.multiplatform.reflection.withLock
import kotlin.coroutines.Continuation
import kotlin.coroutines.coroutineContext
import kotlin.coroutines.resume
import kotlin.coroutines.resumeWithException
import kotlin.coroutines.suspendCoroutine

/**
 * The other direction: **a Python callable arriving at a Kotlin function-typed parameter.**
 *
 * `docs/archive/pythonx-adapter-design.md` §6 opens by saying the mechanism is half present already --
 * `UpcallTrampoline.toKotlinObject` wraps anything Python sends that is not an integer handle as a
 * `PyObject`, so a `lambda:` does reach Kotlin with a reference of its own. What it reaches is a
 * `PyObject`, and every container composable's `content` slot wants a `kotlin.jvm.functions.FunctionN`.
 * That gap is the whole of why `Column`, `Row`, `Box` and `Button` were reachable only with `content`
 * defaulted -- and `Column`'s `content` declares no default at all, so it was not reachable.
 *
 * ### Why the wrapper can be built without Compose on the classpath
 *
 * A lowered `@Composable ColumnScope.() -> Unit` is, in the compiled form the thunk calls,
 * `Function3<ColumnScope, Composer, Integer, Unit>` -- and generics erase. The thunk's `CHECKCAST` is
 * to `kotlin/jvm/functions/Function3`, and Compose's own call is
 * `Function3.invoke(Object, Object, Object)`. So a Kotlin lambda of type `(Any?, Any?, Any?) -> Unit`
 * written in `commonMain` **is** an admissible `content`, and nothing here has to name `Composer`,
 * `ColumnScope` or any other Compose type. That is what keeps this file in `commonMain`, where the
 * `pythonx` layer it serves already lives, rather than in a Compose-aware module.
 *
 * ### What separates a `Function0` from a composable lambda, and how it is known
 *
 * Not by guessing at the arity. `ArtifactScanner.functionSlotTypeName` compares the two arities the
 * walker already has -- the declared `kotlin.FunctionN` from `@Metadata` against the
 * `Lkotlin/jvm/functions/FunctionM;` in the JVM descriptor -- and a composable lambda is exactly the
 * case `M == N + 2`, because the Compose plugin appends a `Composer` and one `$changed` to the
 * *function type* just as it does to a function. `Button`'s `onClick` is `Function0` in both, so it
 * is plain; `Column`'s `content` is `Function1` declared and `Function3` compiled, so it is lowered.
 * The walker writes the answer into the type name it already carries, and `pythonx` reads it there.
 *
 * The consequence for a caller is the one that matters: a **composable** lambda is invoked with the
 * composer its container established, which is threaded back into `pythonx`'s composer stack for the
 * duration of the call, so a `content` may itself call composables. A **plain** one is not, and
 * receives nothing.
 *
 * ### Lifetime: the scope is the holder, and it is the only one that can be
 *
 * Compose stores a `content` in the slot table and calls it again on later recompositions, so the
 * Python callable has to outlive the call that passed it -- `Column(content=lambda: ...)` drops
 * Python's last reference at the end of the statement. Something on the Kotlin side must hold one.
 *
 * Four candidates, and three of them do not work:
 *
 * | holder | why not |
 * |---|---|
 * | the `PyObject`'s own cleaner | it fires when the *Kotlin* wrapper is collected, which is whenever the collector gets round to it and never on a target without one. `docs/design/object-lifetime.md`'s point exactly |
 * | `HandleTable` | a strong root nothing gives back: the handle reaches Kotlin as a slot value and is never handed to Python, so there is no `__del__` to hang the release off (`HandleTable`'s own KDoc: "this table leaks by construction") |
 * | the composition **pass** | ends long before Compose stops calling the content |
 * | **[PythonCallableScope]** | lives exactly as long as the composition, because a Compose-side `RememberObserver` closes it in `onForgotten` |
 *
 * So this file owns the first three quarters of that -- creating, holding and releasing -- and the
 * one Compose type involved, `RememberObserver`, stays in the module that has Compose
 * (`:python-multiplatform-compose:fixtures:compose`'s `PythonComposition`). `docs/archive/pythonx-adapter-design.md` §6 item 1 names
 * `onForgotten` as "the one that fails silently and should be tested first"; the seam is here and the
 * test is there.
 *
 * One exception has a holder of its own: a `Runnable` / `() -> Unit` crossing with no scope open is a
 * [PythonRunOnce], released by its single run (SPEC B-5c), for callbacks posted to a dispatcher from
 * outside any composition.
 *
 * ### Interning, and what the holder costs without it
 *
 * The scope releases everything at once, which settles *whether* a callable comes back and says
 * nothing about how much is held meanwhile. `RecompositionAccumulationTest` measured that: one
 * `content=` composed twelve times held **twelve** wrappers, twelve `HandleTable` roots and twelve
 * Python references, all of them until disposal. Linear in frames, and a UI recomposes several times
 * a second.
 *
 * So a crossing now asks the scope for a wrapper it already made before making one. What counts as
 * "already made" is `PythonxAdapter._intern_key`, and it is neither `id()` nor `==`: a `lambda:` is a
 * new object every pass *and* `PythonComposition` `exec`s a source string, so it is a newly compiled
 * one. The key is what the callable is made of -- its code by value, its captures and defaults by
 * address, and the slot it is going into. [PythonCallableScope.reuseCount] reports how many crossings
 * that answered, so "the count stopped growing" cannot be confused with "nothing crossed".
 *
 * Two callables that are genuinely different still get two wrappers, and one closing over a value
 * that changes between passes is genuinely different -- sharing there would leave Compose calling
 * the first pass's capture forever. That case still accumulates, and it is the one a release point
 * would have to solve; `RecompositionAccumulationTest` states its number rather than leaving it to be
 * discovered.
 *
 * ### The release point, and why nothing releases early yet
 *
 * `RememberObserver` is not it and cannot be: a `content` is a *parameter*, not a remembered value,
 * so nothing reports the slot being dropped. The candidate that remains is a sweep at the end of each
 * composition pass -- give back every wrapper the pass neither built nor reused -- and its
 * precondition was measured rather than assumed:
 * `RecompositionAccumulationTest.everyLiveWrapperIsResuppliedOnEveryPassEvenWhenNested` shows a
 * nested `content` re-supplying **both** its wrappers on every pass, so nothing Compose holds goes
 * untouched. That test is the guard a sweep would be built on.
 *
 * It is not built, and the reason was a shape nothing had measured: a slot Compose *retains across a
 * re-supply*. `LaunchedEffect(key) { block }` keeps the block it has when `key` is unchanged, so a
 * pass supplying a different wrapper would leave the retained one untouched and still live -- and a
 * wrapper released while Compose still calls it is `agent-rules` §14's failure, arriving somewhere
 * else. Interning bounds the case that actually recurs; the sweep needed that measurement first.
 *
 * **That measurement now exists, and the verdict is that a same-pass sweep is unsafe.**
 * `:python-multiplatform-compose:fixtures:compose`'s `RetainedSlotSweepPreconditionTest
 * .aRetainingSlotKeepsPassZerosWrapperWhileLaterPassesCrossAndGoUntouched` drives a real
 * `remember(key)` (the mechanism `LaunchedEffect(key)` is built on) with a constant key across six
 * recompositions of one composition, each supplying a callable with a distinct capture -- so each
 * pass crosses a genuinely different wrapper, exactly `aCapturedValueThatChangesIsADifferentCallable
 * AndIsNotShared`'s shape. Measured over those six passes: `remember(key)` returns pass 0's wrapper
 * on every one of them (confirmed against the real Compose runtime, not assumed from its docs), while
 * [PythonCallableScope.liveCount] grows by exactly one new wrapper per pass and
 * [PythonCallableScope.reuseCount] stays at zero throughout -- meaning pass 0's wrapper is *never
 * touched again* (neither rebuilt nor reused) from pass 1 on, which is precisely the criterion a
 * same-pass "untouched" sweep would release it under. Pass 0's underlying Python callable's own
 * refcount is confirmed unmoved across all six passes, so the reference the scope is holding for it
 * is real, single, and still exactly what `remember(key)` is still hands out on the last pass -- not
 * already gone, which is why releasing it would be worse than the current leak rather than merely
 * redundant.
 *
 * So: **a sweep keyed on "built or reused this pass" must not be built as the only criterion.** It
 * would release a wrapper a retaining slot is still returning, the first time a composition contains
 * one. Closing the leak this file otherwise documents needs the sweep to also recognise (or otherwise
 * exempt) a retained slot's wrapper -- which this measurement did not attempt, since implementing the
 * sweep was not its task.
 *
 * ### Double release
 *
 * [PythonCallableScope.close] reports how many wrappers it released and answers `0` for every call
 * after the first, which is what `PythonxCallableTest` asserts against rather than only asserting
 * that the count came back. `agent-rules` §14 is the reason the two are separate assertions: a
 * reference released twice does not fail where it happens.
 *
 * A wrapper invoked after its scope closed **refuses**. Calling through a released `PyObject` would
 * not raise -- it would decrement whatever now occupies that address.
 */
object PythonCallables {

    /**
     * The scopes currently open **on the calling thread**, innermost last.
     *
     * Per thread, not global: composition runs on one thread and a scope is ambient for the extent
     * of one `withScope` block on it. A global stack let two threads composing at once interleave
     * their pushes and pops ("closed out of order") and made [current] answer another thread's
     * scope. A thread with no scope open sees no scope, even while another thread has one open.
     * The list itself is only ever touched by its own thread, so it needs no lock.
     */
    private val open: ArrayList<PythonCallableScope> get() = ambientScopeStack()

    /** The scope a callable crossing right now on this thread belongs to, or `null` if this thread has none open. */
    val current: PythonCallableScope? get() = open.lastOrNull()

    /** How many scopes are open. A composition that leaked one leaves this non-zero. */
    val openScopeCount: Int get() = open.size

    /** A new, empty scope. Nothing is ambient until it is passed to [withScope]. */
    fun newScope(): PythonCallableScope = PythonCallableScope()

    /**
     * Makes [scope] the ambient one for [block].
     *
     * Nested rather than replaced, because a `content` that is itself a container establishes an
     * inner composition-shaped region while an outer one is still running. Innermost wins, which is
     * the same rule `pythonx`'s composer stack uses and for the same reason.
     */
    inline fun <T> withScope(scope: PythonCallableScope, block: () -> T): T {
        push(scope)
        try {
            return block()
        } finally {
            pop(scope)
        }
    }

    /** @suppress internal to [withScope], which is the only supported way to nest a scope. */
    @PublishedApi
    internal fun push(scope: PythonCallableScope) {
        open.add(scope)
    }

    /** @suppress see [push]. */
    @PublishedApi
    internal fun pop(scope: PythonCallableScope) {
        val last = open.removeAt(open.size - 1)
        check(last === scope) { "pythonx callable scopes were closed out of order" }
    }

    /**
     * What `pythonx._make_function` calls: wrap [body] as a Kotlin `FunctionN` of [jvmArity].
     *
     * @param body the Python callable, already holding a reference of its own -- the trampoline's
     *   `PyObject(value, borrowed = true)`. The scope takes ownership of that reference and is what
     *   gives it back.
     * @param jvmArity how many arguments the *compiled* function type takes: 0 for `() -> Unit`, 1
     *   for `(Float) -> Unit`, 3 for a lowered `@Composable ColumnScope.() -> Unit`.
     * @param composable whether the last two of those are `$composer` and `$changed`.
     * @param argTags one [TypeTag] name per **forwarded** argument, comma-separated and possibly
     *   empty -- see [marshalArgument] for why this is passed rather than derived here.
     * @return the raw [ObjectReference] the wrapper is rooted under, which Python puts straight into
     *   the OBJECT slot as a bare handle.
     */
    /**
     * The cached wrapper for [internKey] in the open scope, or `0` if there is none.
     *
     * Asked **before** the thunk is built, which is the whole point of it being a separate entry: on
     * a hit the Python side skips `inspect.signature` and the closure allocation entirely, and a
     * recomposing composition takes that path every time after the first. Routing the question
     * through [newFunction] instead would mean paying for both on every pass and then throwing the
     * result away.
     *
     * `0` rather than an exception for "no scope is open": a lookup that cannot find a scope has not
     * found a wrapper either, and the caller's next step is [newFunction], which raises the message
     * that explains what a scope is. Two places saying it would let them drift.
     */
    internal fun findFunction(internKey: String): Long {
        if (internKey.isEmpty()) return ObjectReference.NONE_RAW
        return current?.reuse(internKey) ?: ObjectReference.NONE_RAW
    }

    internal fun newFunction(
        body: PyObject,
        jvmArity: Int,
        composable: Boolean,
        argTags: String,
        internKey: String,
    ): Long {
        val scope = current ?: run {
            // SPEC B-5c: a `Runnable` / `() -> Unit` with no scope open is a one-shot, its own holder,
            // released after its single run. Source: leader decision 2026-11-21 18:30 (team report
            // fable-pmp.md, "## Leader answer (2026-11-21 18:30)", item 2).
            if (jvmArity == 0 && !composable) return newRunOnce(body, argTags)
            // Closed here rather than leaked: the trampoline already took a reference for this
            // wrapper and nothing downstream exists to give it back.
            body.close()
            throw IllegalStateException(
                "no pythonx callable scope is open, so a Python callable has nowhere to live: a " +
                    "callable can only cross into Kotlin from inside a composition (or an explicit " +
                    "PythonCallables.withScope), because Compose keeps calling it after the call " +
                    "that passed it has returned; only a Runnable / () -> Unit may cross without " +
                    "one, as a one-shot (SPEC B-5c)",
            )
        }
        // Asked again even though `findFunction` was asked first: that call is an optimisation the
        // Python side may skip (it does, for a callable with no structure to key on), and a second
        // entry under one key would be a wrapper the scope holds and nothing can ever reach.
        val cached = scope.reuse(internKey)
        if (cached != ObjectReference.NONE_RAW) {
            body.close()
            return cached
        }
        if (composable && jvmArity < 2) {
            body.close()
            throw IllegalArgumentException(
                "a lowered composable lambda takes at least a \$composer and a \$changed, so arity " +
                    "$jvmArity cannot be one",
            )
        }
        val tags = if (argTags.isEmpty()) emptyList() else argTags.split(',')
        val forwarded = jvmArity - if (composable) COMPOSABLE_LOWERED_SLOTS else 0
        if (tags.size != forwarded) {
            body.close()
            // Not a diagnostic: the two sides marshal from the *same* list, and this is the check
            // that they are in fact the same list. A short one would silently pair a `Float` with an
            // OBJECT rule and hand Python a handle to a boxed number.
            throw IllegalArgumentException(
                "a Kotlin function type of compiled arity $jvmArity forwards $forwarded argument(s), " +
                    "but ${tags.size} marshalling tag(s) were given: '$argTags'",
            )
        }
        val function = PythonFunction(scope, body, composable, tags)
        val erased = try {
            function.erasedAs(jvmArity)
        } catch (t: Throwable) {
            // Nothing has taken ownership yet, so the reference the trampoline took for this
            // wrapper is this frame's to give back.
            body.close()
            throw t
        }
        return scope.add(body, erased, internKey)
    }

    /**
     * The no-scope crossing of a `Runnable` / `() -> Unit` (SPEC B-5c): [body] wrapped as a
     * [PythonRunOnce], rooted under a [HandleTable] handle of its own, which the one-shot releases
     * after its run. Not interned: a one-shot cannot be shared, since the first run releases it.
     *
     * Reference convention: takes ownership of [body]'s reference (the trampoline's), and closes it
     * itself when it refuses.
     */
    private fun newRunOnce(body: PyObject, argTags: String): Long {
        if (argTags.isNotEmpty()) {
            body.close()
            throw IllegalArgumentException(
                "a Kotlin function type of compiled arity 0 forwards no argument, but marshalling " +
                    "tags were given: '$argTags'",
            )
        }
        val once = PythonRunOnce(body)
        val erased: () -> Unit = { once.run() }
        val root = HandleTable.register(erased)
        once.rootedUnder(root)
        return root.raw
    }

    /**
     * [body] as a Kotlin `FunctionN` of [jvmArity] for a **property** (SPEC B-5d, #737). The function owns [body]: it
     * runs any number of times, with no scope open too, and [body]'s cleaner gives the reference back once Kotlin has
     * dropped the function. The handle answered is only for the assignment; the caller releases it after that.
     *
     * Reference convention: takes ownership of [body]'s reference, and closes it itself when it refuses.
     */
    internal fun newPropertyFunction(body: PyObject, jvmArity: Int, argTags: String): Long {
        val tags = if (argTags.isEmpty()) emptyList() else argTags.split(',')
        val erased = try {
            require(tags.size == jvmArity) { "a function type of arity $jvmArity was given the marshalling tags '$argTags'" }
            PythonFunction(current, body, composable = false, tags, ownsBody = true).erasedAs(jvmArity)
        } catch (t: Throwable) {
            body.close()
            throw t
        }
        return HandleTable.register(erased).raw
    }

    /**
     * Wraps a Python callable [body] as a Kotlin `suspend` function (`SuspendFunctionN`) of
     * [arity] (0..5) inside the open [PythonCallableScope] (SPEC U-5a; issue #164, item 7).
     *
     * Lifecycle and interning follow [newFunction]: [scope] owns [body] and the [HandleTable] root.
     * Each invocation acquires its own extra [PyObject] reference to [body] under the scope lock
     * and releases it when the invocation finishes, so closing [scope] while an `await` is in
     * flight is safe.
     */
    internal fun newSuspendFunction(
        body: PyObject,
        arity: Int,
        argTags: String,
        returnTypeName: String,
        internKey: String,
    ): Long {
        val scope = current ?: run {
            body.close()
            throw IllegalStateException(
                "no pythonx callable scope is open, so a Python callable has nowhere to live: a " +
                    "callable can only cross into Kotlin from inside a composition (or an explicit " +
                    "PythonCallables.withScope), because Compose keeps calling it after the call " +
                    "that passed it has returned",
            )
        }
        val cached = scope.reuse(internKey)
        if (cached != ObjectReference.NONE_RAW) {
            body.close()
            return cached
        }
        val tags = if (argTags.isEmpty()) emptyList() else argTags.split(',')
        if (tags.size != arity) {
            body.close()
            throw IllegalArgumentException(
                "a Kotlin suspend function type of arity $arity forwards $arity argument(s), " +
                    "but ${tags.size} marshalling tag(s) were given: '$argTags'",
            )
        }
        val function = PythonSuspendFunction(scope, body, tags, returnTypeName)
        val erased = try {
            function.erasedAs(arity)
        } catch (t: Throwable) {
            body.close()
            throw t
        }
        return scope.add(body, erased, internKey)
    }

    /**
     * Resumes a parked [PythonSuspendFunction] continuation (SPEC U-5a) or a [PyAwait] (SPEC U-5d)
     * from Python's asyncio done callback.
     *
     * Runs on the target asyncio loop thread with the GIL held. Releases the [HandleTable] root,
     * then hands [ok] and [payload] (the result, or the exception instance) to the pending object,
     * which unmarshals or maps it (`PyException.toKotlinException`) and resumes its continuation.
     * A handle that resolves to neither (already released, or never one of these) is ignored.
     */
    internal fun completeSuspendCall(
        pendingHandle: Long,
        ok: Boolean,
        payload: PyObject?,
    ) {
        when (val pending = HandleTable.resolveRaw(pendingHandle)) {
            is PendingSuspendInvocation -> {
                HandleTable.release(ObjectReference(pendingHandle))
                pending.complete(ok, payload)
            }
            is PyAwait -> {
                HandleTable.release(ObjectReference(pendingHandle))
                pending.complete(ok, payload)
            }
            else -> return
        }
    }

    /** How many of a lowered composable lambda's compiled arguments are the compiler's rather than
     * the declaration's: the `$composer` and the one `$changed`. Mirrors
     * `ArtifactScanner.COMPOSABLE_LOWERED_SLOTS`, and the two are checked against each other by the
     * arity/tag-count agreement above rather than by being shared, since they are in different
     * modules. */
    private const val COMPOSABLE_LOWERED_SLOTS = 2

    /**
     * The table entry [newFunction] is reached through.
     *
     * A fragment rather than a new `_pm_*` entry point on five bootstraps: this is one ordinary
     * Kotlin function called from Python, which is precisely what the upcall table is, and adding a
     * fourth C shape to `UpcallStub`, `bindings.kt` and three native bootstraps to carry it would be
     * platform work for no new capability. [PythonxAdapter.install] registers it, so the layer that
     * needs the service is the layer that declares it.
     *
     * Each entry is named by its **true Kotlin fully-qualified name**
     * (`python.multiplatform.ffi.pythonx.PythonCallables.newFunction`). It used to be
     * `pythonx.runtime.newFunction`, which made the proxy layer create a `pythonx` module in
     * `sys.modules` -- a binder-made name squatting on the real pythonx package -- and exported a
     * Kotlin declaration under a name that was not its own. Neither is allowed (`AGENTS.md` §12.1,
     * §12.2).
     */
    internal object Fragment : FunctionTableFragment {

        override val moduleName: String = "python_multiplatform_runtime"

        override fun entries(): List<ExposedCallable> = listOf(
            ExposedCallable(
                name = NEW_FUNCTION,
                arity = 5,
                paramTypes = listOf(TypeTag.OBJECT, TypeTag.INT, TypeTag.BOOLEAN, TypeTag.STRING, TypeTag.STRING),
                returnType = TypeTag.INT,
                paramNames = listOf("body", "jvmArity", "composable", "argTags", "internKey"),
                // `body` is declared as the Python object type here, not `kotlin.Any` -- the
                // callable below does `args[0] as PyObject`, and `PythonProxySource.argValues`
                // (`PY_OBJECT`) unwraps every OBJECT slot to its raw handle *except* one declared
                // exactly this name. `kotlin.Any` would make a proxy passed as `body` through a
                // rendered call site get unwrapped to the Kotlin object behind it, and fail this
                // cast -- `PythonCallablesProxyArgumentTest` pins the reproduction and the fix.
                paramTypeNames = listOf(
                    "python.multiplatform.ffi.PyObject", "kotlin.Int", "kotlin.Boolean", "kotlin.String",
                    "kotlin.String",
                ),
                paramHasDefault = listOf(false, false, false, false, false),
                callable = { args ->
                    newFunction(
                        args[0] as PyObject,
                        (args[1] as Long).toInt(),
                        args[2] as Boolean,
                        args[3] as String,
                        args[4] as String,
                    )
                },
            ),
            ExposedCallable(
                name = NEW_PROPERTY_FUNCTION,
                arity = 3,
                paramTypes = listOf(TypeTag.OBJECT, TypeTag.INT, TypeTag.STRING),
                returnType = TypeTag.INT,
                paramNames = listOf("body", "jvmArity", "argTags"),
                paramTypeNames = listOf("python.multiplatform.ffi.PyObject", "kotlin.Int", "kotlin.String"),
                paramHasDefault = listOf(false, false, false),
                callable = { args -> newPropertyFunction(args[0] as PyObject, (args[1] as Long).toInt(), args[2] as String) },
            ),
            ExposedCallable(
                name = FIND_FUNCTION,
                arity = 1,
                paramTypes = listOf(TypeTag.STRING),
                returnType = TypeTag.INT,
                paramNames = listOf("internKey"),
                paramTypeNames = listOf("kotlin.String"),
                paramHasDefault = listOf(false),
                callable = { args -> findFunction(args[0] as String) },
            ),
            ExposedCallable(
                name = NEW_SUSPEND_FUNCTION,
                arity = 5,
                paramTypes = listOf(TypeTag.OBJECT, TypeTag.INT, TypeTag.STRING, TypeTag.STRING, TypeTag.STRING),
                returnType = TypeTag.INT,
                paramNames = listOf("body", "arity", "argTags", "returnTypeName", "internKey"),
                paramTypeNames = listOf(
                    "python.multiplatform.ffi.PyObject", "kotlin.Int", "kotlin.String", "kotlin.String",
                    "kotlin.String",
                ),
                paramHasDefault = listOf(false, false, false, false, false),
                callable = { args ->
                    newSuspendFunction(
                        args[0] as PyObject,
                        (args[1] as Long).toInt(),
                        args[2] as String,
                        args[3] as String,
                        args[4] as String,
                    )
                },
            ),
            ExposedCallable(
                name = COMPLETE_SUSPEND_CALL,
                arity = 3,
                paramTypes = listOf(TypeTag.INT, TypeTag.BOOLEAN, TypeTag.OBJECT),
                returnType = TypeTag.UNIT,
                paramNames = listOf("pendingHandle", "ok", "payload"),
                paramTypeNames = listOf("kotlin.Long", "kotlin.Boolean", "python.multiplatform.ffi.PyObject"),
                paramHasDefault = listOf(false, false, false),
                callable = { args ->
                    completeSuspendCall(
                        args[0] as Long,
                        args[1] as Boolean,
                        args[2] as PyObject?,
                    )
                },
            ),
            // Issue #69: a Python scalar written into a `kotlin.Any` slot, boxed as the Kotlin type
            // `PythonxAdapter._box_scalar` chose. Each takes the primitive tag that already carries
            // that value exactly, and answers with the handle of the box (see [boxScalar]).
            boxEntry(BOX_INT, TypeTag.INT, "kotlin.Int") { (it as Long).toInt() },
            boxEntry(BOX_LONG, TypeTag.INT, "kotlin.Long") { it as Long },
            boxEntry(BOX_DOUBLE, TypeTag.FLOAT, "kotlin.Double") { it as Double },
            boxEntry(BOX_BOOLEAN, TypeTag.BOOLEAN, "kotlin.Boolean") { it as Boolean },
            boxEntry(BOX_STRING, TypeTag.STRING, "kotlin.String") { it as String },
            ExposedCallable(
                name = UNBOX_SCALAR,
                arity = 1,
                // INT, not OBJECT: this needs the handle *number*, to release it, and an OBJECT
                // slot would hand over only the object it resolves to.
                paramTypes = listOf(TypeTag.INT),
                returnType = TypeTag.OBJECT,
                paramNames = listOf("handle"),
                paramTypeNames = listOf("kotlin.Long"),
                // No return type name, like the two entries above: the result is a Python scalar or
                // `None`, never a handle, so no producer may try to own it.
                paramHasDefault = listOf(false),
                callable = { args -> unboxScalar(args[0] as Long) },
            ),
            // SPEC U-4: two proxies are `==` when they hold the same Kotlin object (identity), and hash by
            // its identity hash; Kotlin `equals`/`hashCode` are not used. Both take raw handle numbers (INT) and release nothing.
            ExposedCallable(
                name = SAME_OBJECT,
                arity = 2,
                paramTypes = listOf(TypeTag.INT, TypeTag.INT),
                returnType = TypeTag.BOOLEAN,
                paramNames = listOf("left", "right"),
                paramTypeNames = listOf("kotlin.Long", "kotlin.Long"),
                paramHasDefault = listOf(false, false),
                callable = { args -> sameObject(args[0] as Long, args[1] as Long) },
            ),
            ExposedCallable(
                name = HASH_OF,
                arity = 1,
                paramTypes = listOf(TypeTag.INT),
                returnType = TypeTag.INT,
                paramNames = listOf("handle"),
                paramTypeNames = listOf("kotlin.Long"),
                paramHasDefault = listOf(false),
                callable = { args -> hashOf(args[0] as Long) },
            ),
        )

        private fun boxEntry(name: String, tag: TypeTag, typeName: String, box: (Any?) -> Any): ExposedCallable =
            ExposedCallable(
                name = name,
                arity = 1,
                paramTypes = listOf(tag),
                returnType = TypeTag.INT,
                paramNames = listOf("value"),
                paramTypeNames = listOf(typeName),
                paramHasDefault = listOf(false),
                callable = { args -> boxScalar(box(args[0])) },
            )
    }

    /**
     * Roots [value] -- a Kotlin box the binding layer asked for -- and returns its raw handle.
     *
     * ### Why a box crosses as a handle at all
     *
     * The value is on its way into an `OBJECT` slot, and the only thing an `OBJECT` slot reads a
     * Python `int` as is a [HandleTable] handle (`UpcallTrampoline.toKotlinObject`). So the box is
     * made here, rooted, and its handle is what Python then puts in the slot; the slot resolves it to
     * this very object, and whatever Kotlin stores it in holds it from then on by an ordinary
     * reference.
     *
     * ### Who gives the root back
     *
     * Python, as soon as the argument tuple the handle sits in is gone: `PythonxAdapter
     * ._BoxedArgument` is an `int` whose `__del__` releases it, so the root lives exactly as long as
     * the one call it was made for. Releasing here instead would hand the slot a stale handle.
     */
    internal fun boxScalar(value: Any): Long = HandleTable.register(value).raw

    /**
     * What a handle Python read out of a `kotlin.Any` slot means, if it is a boxed scalar.
     *
     * @return a [python.multiplatform.ffi.upcall.ScalarResult] -- which the trampoline marshals as
     *   the Python scalar, as a new reference -- **after releasing [raw]**, because the Python side
     *   keeps no proxy over a scalar and the handle has no other owner; or `null` (`None`) for any
     *   other object, whose handle is left rooted for the proxy Python then builds over it. A stale
     *   [raw] is `null` too: there is nothing to release, and the proxy built over it refuses on use.
     */
    internal fun unboxScalar(raw: Long): Any? {
        val held = HandleTable.resolveRaw(raw) ?: return null
        when (held) {
            is Boolean, is Int, is Long, is Short, is Byte, is Double, is Float, is String, is Char -> Unit
            else -> return null
        }
        HandleTable.release(ObjectReference(raw))
        return python.multiplatform.ffi.upcall.ScalarResult(held)
    }

    /** Reference identity (`===`) of the objects two live handles name; a stale or null handle is nothing. */
    internal fun sameObject(left: Long, right: Long): Boolean {
        val a = HandleTable.resolveRaw(left) ?: return false
        val b = HandleTable.resolveRaw(right) ?: return false
        return a === b
    }

    /** Identity hash of the object a live handle names; a stale handle hashes to 0. Kotlin `hashCode` is not used. */
    internal fun hashOf(raw: Long): Long =
        (HandleTable.resolveRaw(raw)?.let { python.multiplatform.reflection.identityHashOf(it) } ?: 0).toLong()

    /** The name the binding layer resolves. Shared so the Python source and the entry cannot drift. */
    internal const val NEW_FUNCTION: String = "python.multiplatform.ffi.pythonx.PythonCallables.newFunction"

    /** @see newPropertyFunction */
    internal const val NEW_PROPERTY_FUNCTION: String =
        "python.multiplatform.ffi.pythonx.PythonCallables.newPropertyFunction"

    /** @see findFunction */
    internal const val FIND_FUNCTION: String = "python.multiplatform.ffi.pythonx.PythonCallables.findFunction"

    /** @see newSuspendFunction */
    internal const val NEW_SUSPEND_FUNCTION: String = "python.multiplatform.ffi.pythonx.PythonCallables.newSuspendFunction"

    /** @see completeSuspendCall */
    internal const val COMPLETE_SUSPEND_CALL: String = "python.multiplatform.ffi.pythonx.PythonCallables.completeSuspendCall"

    /** @see boxScalar */
    internal const val BOX_INT: String = "python.multiplatform.ffi.pythonx.PythonCallables.boxInt"

    /** @see boxScalar */
    internal const val BOX_LONG: String = "python.multiplatform.ffi.pythonx.PythonCallables.boxLong"

    /** @see boxScalar */
    internal const val BOX_DOUBLE: String = "python.multiplatform.ffi.pythonx.PythonCallables.boxDouble"

    /** @see boxScalar */
    internal const val BOX_BOOLEAN: String = "python.multiplatform.ffi.pythonx.PythonCallables.boxBoolean"

    /** @see boxScalar */
    internal const val BOX_STRING: String = "python.multiplatform.ffi.pythonx.PythonCallables.boxString"

    /** @see sameObject */
    internal const val SAME_OBJECT: String = "python.multiplatform.ffi.pythonx.PythonCallables.sameObject"

    /** @see hashOf */
    internal const val HASH_OF: String = "python.multiplatform.ffi.pythonx.PythonCallables.hashOf"

    /** @see unboxScalar */
    internal const val UNBOX_SCALAR: String = "python.multiplatform.ffi.pythonx.PythonCallables.unboxScalar"
}

/**
 * Everything one composition handed to Kotlin, and the single point that gives it all back.
 *
 * Created by [PythonCallables.newScope], made ambient by [PythonCallables.withScope], and closed by
 * whoever owns the composition -- on Compose that is a `RememberObserver`, whose `onForgotten` is the
 * only hook that reports a slot being dropped.
 */
class PythonCallableScope internal constructor() {

    // Threading rules: every field below is guarded by [lock]. Composition (add, reuse), invocation
    // and close() reach one scope from different threads. A critical section touches only Kotlin
    // collections and counters, plus HandleTable.register (its own mutex, taken inside this one,
    // never the reverse). It never calls Python and never closes a PyObject: those happen after the
    // lock is released, so the scope lock is never held while waiting for the GIL.
    private val lock = PlatformMutex()

    private val bodies = ArrayList<PyObject>()
    private val roots = ArrayList<ObjectReference>()

    /**
     * The wrappers this scope can hand out again, by the key `PythonxAdapter._intern_key` computed
     * for the callable and its slot.
     *
     * ### Why the table is here and not in Python
     *
     * The value is a `HandleTable` root, and a root outlives its scope by exactly nothing -- [close]
     * releases it. A Python-side cache would have to be told when that happened, which is the same
     * "who says it is over" problem the wrapper itself has, one level up. Here the answer is free:
     * the map dies with the thing it describes.
     *
     * ### Why the key can contain `id()`s and still be sound
     *
     * `_intern_key` is built out of the addresses of a callable's code object, its captured values
     * and its defaults, and an address is only unambiguous while the object at it is alive. It is:
     * every entry in this map is a root over a wrapper that holds the `PyObject` for the callable,
     * which holds all of them. So no key in this table can name a freed object, and the id reuse
     * that would make two different callables collide cannot happen while the entry exists.
     * `HandleTable.register`'s own KDoc says registration is *not* interning and that two proxies
     * over one object need not agree -- that stays true, and this is the layer above it that does
     * intern, for the one case where the object crossing is a callable Compose will call again.
     */
    private val interned = HashMap<String, Long>()

    private var closed = false
    private var reused = 0

    /** How many callables this scope is currently holding a Python reference for. */
    val liveCount: Int get() = lock.withLock { bodies.size }

    /**
     * How many crossings were answered out of [interned] instead of building a wrapper.
     *
     * Reported so that "the count stopped growing" and "nothing crossed at all" are distinguishable:
     * a `content=` that stopped reaching Kotlin would leave [liveCount] at 1 as well, and only this
     * says the later passes were served rather than skipped.
     */
    val reuseCount: Int get() = lock.withLock { reused }

    /** Whether [close] has already run. A wrapper checks this before touching its `PyObject`. */
    val isClosed: Boolean get() = lock.withLock { closed }

    /** The handle already issued for [internKey], or [ObjectReference.NONE_RAW]. */
    internal fun reuse(internKey: String): Long = lock.withLock { reuseLocked(internKey) }

    private fun reuseLocked(internKey: String): Long {
        if (internKey.isEmpty() || closed) return ObjectReference.NONE_RAW
        val found = interned[internKey] ?: return ObjectReference.NONE_RAW
        reused++
        return found
    }

    /**
     * Stores [body] and its wrapper, and answers the handle.
     *
     * Reference convention: this call takes ownership of [body]'s reference only when it stores it.
     * In the two cases where it does not, it closes [body] itself (outside the lock): the key was
     * filled by a concurrent add, in which case the existing handle is answered; or the scope was
     * closed before this call got the lock, in which case it throws [IllegalStateException] and
     * nothing was registered (the same failure a callable gets with no scope open).
     */
    internal fun add(body: PyObject, erased: Any, internKey: String): Long {
        var existing = ObjectReference.NONE_RAW
        var rejected = false
        var raw = ObjectReference.NONE_RAW
        lock.withLock {
            if (closed) {
                rejected = true
            } else {
                existing = reuseLocked(internKey)
                if (existing == ObjectReference.NONE_RAW) {
                    val root = HandleTable.register(erased)
                    bodies.add(body)
                    roots.add(root)
                    // An empty key is "this callable has no structure to key on" -- a C builtin, say. It gets a
                    // wrapper per crossing, which is what everything got before this table existed.
                    if (internKey.isNotEmpty()) interned[internKey] = root.raw
                    raw = root.raw
                }
            }
        }
        if (rejected) {
            body.close()
            throw IllegalStateException(
                "the pythonx callable scope was closed while a Python callable was being added to it",
            )
        }
        if (existing != ObjectReference.NONE_RAW) {
            body.close()
            return existing
        }
        return raw
    }

    /**
     * Takes a reference of the caller's own on the body, or
     * throws if the scope is closed. The closed check and the reference are taken under one lock
     * hold, so [close] cannot decref [body] between them. The caller must be attached to Python
     * (it is inside [withGIL]) and owns the returned wrapper: it must close it.
     */
    internal fun acquire(body: PyObject): PyObject = lock.withLock {
        check(!closed) {
            "this Python callable was released with its composition and cannot be invoked: the " +
                "scope that held it is closed"
        }
        // borrowed = true: the constructor takes a new reference for this wrapper.
        PyObject(body.pointer, borrowed = true)
    }

    /**
     * Releases every wrapper and body. Idempotent, safe from any thread; the call that wins the
     * lock does the releasing and answers the count, every other answers `0`.
     *
     * Under the lock only the state is taken (flag set, collections snapshotted and cleared); the
     * releases run after it, so no Python call happens while the lock is held.
     */
    fun close(): Int {
        var rootsSnapshot: List<ObjectReference> = emptyList()
        var bodiesSnapshot: List<PyObject> = emptyList()
        lock.withLock {
            if (closed) return 0
            closed = true
            rootsSnapshot = ArrayList(roots)
            bodiesSnapshot = ArrayList(bodies)
            roots.clear()
            bodies.clear()
            // Cleared in the same hold: a key left behind would name a released root.
            interned.clear()
        }
        for (root in rootsSnapshot) HandleTable.release(root)
        // `PyObject.close()` runs the registered cleanup action, which every platform's cleaner
        // performs at most once -- so the decref here cannot be doubled by a later collection of the
        // same wrapper.
        for (body in bodiesSnapshot) body.close()
        return bodiesSnapshot.size
    }
}

/**
 * One Python callable, and the invocation convention its slot implied.
 *
 * Kept separate from the erased lambda [erasedAs] produces so that the state -- the scope, the
 * `PyObject`, whether a composer is threaded -- exists once regardless of arity, and the per-arity
 * part is a lambda with nothing in it but a call.
 */
internal class PythonFunction(
    private val scope: PythonCallableScope?,
    internal val body: PyObject,
    private val composable: Boolean,
    /** One [TypeTag] name per forwarded argument, in order. See [marshalArgument]. */
    private val argTags: List<String>,
    /**
     * Whether this function holds [body] itself (SPEC B-5d) and not [scope]. [scope] is then only the one that was open
     * at the assignment: a run has it open again as long as it is not closed, and goes on without it afterwards.
     */
    private val ownsBody: Boolean = false,
) {

    /**
     * This callable as a `kotlin.FunctionN` of [jvmArity].
     *
     * A `when` over the arities rather than one generic shape, because there is no generic shape: a
     * JVM `Function3` is a different interface from a `Function2`, and the thunk's `CHECKCAST` names
     * one of them. The ceiling is where measurement stops rather than where the technique does --
     * `androidx.compose.foundation.layout` and `material3` declare no lowered content lambda wider
     * than this, and a wider one refuses by name instead of being cast to the wrong interface.
     */
    fun erasedAs(jvmArity: Int): Any {
        // One `return` per arity rather than a `when` expression: the branches of a `when` are
        // unified against each other, and `(Any?) -> Unit` and `(Any?, Any?) -> Unit` are unrelated
        // types. Each `return` is checked against `Any` on its own instead.
        when (jvmArity) {
            0 -> return fun() { invoke(emptyArray()) }
            1 -> return fun(a: Any?) { invoke(arrayOf(a)) }
            2 -> return fun(a: Any?, b: Any?) { invoke(arrayOf(a, b)) }
            3 -> return fun(a: Any?, b: Any?, c: Any?) { invoke(arrayOf(a, b, c)) }
            4 -> return fun(a: Any?, b: Any?, c: Any?, d: Any?) { invoke(arrayOf(a, b, c, d)) }
            5 -> return fun(a: Any?, b: Any?, c: Any?, d: Any?, e: Any?) { invoke(arrayOf(a, b, c, d, e)) }
        }
        throw IllegalArgumentException(
            "a Kotlin function type of arity $jvmArity is not bound: nothing measured declares one, " +
                "and guessing at the interface would be a ClassCastException at the call site",
        )
    }

    private fun invoke(args: Array<Any?>) {
        // Attached before the scope lock is taken, so the lock is never waited on while holding the
        // GIL's attach in the other order. The extra reference (a wrapper of this frame's own, taken
        // under the scope lock together with the closed check) keeps the body alive across the call
        // even if close() runs now; it is closed in the finally below.
        // A body of its own is alive as long as this function, which is running: no scope can release it.
        val held = withGIL { if (ownsBody) PyObject(body.pointer, borrowed = true) else scope!!.acquire(body) }
        try {
          inScope {
            // The composer Compose established for *this* invocation, which is not necessarily the
            // one that was ambient when the lambda crossed. `$changed` -- the last argument -- is
            // the caller's claim about argument staticness and is not Python's to read. Everything
            // before those two is the declaration's own, and is Python's.
            val composerRoot = if (!composable) null else HandleTable.register(
                args[args.size - 2]
                    ?: throw IllegalStateException("a composable lambda was invoked with a null \$composer"),
            )
            try {
                // Built before the call and closed after it, all of them, so that a failure part way
                // through the marshalling does not leave the earlier ones to a collector that may
                // not exist on this target.
                val marshalled = ArrayList<PyObject>(argTags.size + 1)
                try {
                    // The push and the pop are Python's, in `pythonx._callable_thunk`: doing it here
                    // would mean two more boundary crossings per invocation to reach `push_composer`
                    // and `pop_composer`, and the `finally` that guarantees the pop belongs next to
                    // the call it guards.
                    if (composerRoot != null) marshalled += PyInt.from(composerRoot.raw)
                    for (i in argTags.indices) marshalled += marshalAn(argTags[i], args[i])
                    held(*marshalled.toTypedArray()).close()
                } finally {
                    for (value in marshalled) value.close()
                }
            } finally {
                if (composerRoot != null) HandleTable.release(composerRoot)
            }
          }
        } finally {
            // Closes the wrapper made by acquire: the extra reference is released exactly once.
            held.close()
        }
    }

    private inline fun inScope(block: () -> Unit) {
        if (scope == null || ownsBody && scope.isClosed) block() else PythonCallables.withScope(scope, block)
    }

    /**
     * One Kotlin argument on its way into the Python callable.
     *
     * ### Why the tag comes from the walker rather than from the value
     *
     * A `when (value) { is Float -> ...; is String -> ... }` would need no tag at all and is wrong,
     * because **the Python side has to make the same decision independently** -- an OBJECT arrives as
     * a handle integer and has to be given a proxy of the declared type, and a `kotlin.Int` arrives
     * as an integer that must stay one. Deciding from the runtime type here and from the declared
     * name there is two rules that can disagree, and the case where they do is silent: a slot
     * declared `kotlin.Number` holding an `Int` would be marshalled as a number and then wrapped as
     * a proxy over the "handle" 5. Both sides therefore read the *same* list, which
     * [PythonCallables.newFunction] checks the length of.
     *
     * Nullability is not in the tag and does not need to be: `null` is `None` whatever the slot
     * said, which is the rule `UpcallTrampoline.toKotlin` already applies in the other direction.
     */
    private fun marshalAn(tag: String, value: Any?): PyObject {
        // A reference of this frame's own rather than `PyNone.get()` itself: that is a cached
        // singleton *wrapper*, and the caller closes everything it is given -- closing it would
        // release the one every later `get()` hands back. `borrowed = true` is what makes the
        // constructor take a reference instead of adopting one it was not given.
        if (value == null) return PyObject(PyNone.get().pointer, borrowed = true)
        return when (tag) {
            "INT" -> PyInt.from((value as Number).toLong())
            "FLOAT" -> PyFloat.from((value as Number).toDouble())
            "BOOLEAN" -> PyBool.from(value as Boolean)
            "STRING" -> PyString.from(value as String)
            // Rooted, and **not** released here. The proxy `pythonx._adapt_arguments` builds over
            // this handle is what gives it back, through the `__del__` every `_proxy_type` carries
            // -- which is `HandleTable`'s stated contract for a handle that reaches Python, and the
            // reason the thunk wraps every forwarded argument before it drops the ones the callable
            // did not ask for. Releasing it here as well would be the double release `agent-rules`
            // §14 is about; releasing it here *instead* would hand Python a stale handle for the
            // duration of a callback that is allowed to keep it.
            "OBJECT" -> PyInt.from(HandleTable.register(value).raw)
            else -> throw IllegalArgumentException(
                "a Kotlin function type argument tagged '$tag' has no marshalling rule",
            )
        }
    }
}

/**
 * A Python callable that crossed into a `Runnable` / `() -> Unit` slot with no [PythonCallableScope]
 * open (SPEC B-5c): its own holder, released by its single run.
 *
 * ### Why the first run is the release point
 *
 * A scope is released by whoever owns the composition; here nothing owns anything, and nothing tells
 * the binder that Kotlin dropped the `Runnable` it was given. The one event the binder does see is
 * the run. A `Runnable` handed to a dispatcher runs exactly once (pythonx-concurrent's
 * `KotlinEventLoop` posts `call_soon` callbacks that way), so releasing there frees everything at the
 * earliest point that is still safe. A Kotlin API that keeps a callback and runs it again gets a
 * refusal by name from the second run on, never a call through a released `PyObject`; such a callback
 * has to cross inside a scope. A one-shot that is never run keeps its callable for the life of the
 * process.
 *
 * ### Exactly once
 *
 * [run] takes the body and the root out under [lock], so of any number of concurrent runs exactly one
 * finds them; the rest refuse. The call and both releases happen after the lock is released, so the
 * lock is never held while waiting for the GIL (the rule [PythonCallableScope] follows too).
 *
 * No scope is opened around the call: a `Runnable` the callable posts in turn is a one-shot too,
 * which is what a callback scheduling the next callback needs.
 */
internal class PythonRunOnce(body: PyObject) {
    private val lock = PlatformMutex()
    private var body: PyObject? = body
    private var root: ObjectReference? = null
    private var ran = false

    /** Records the [HandleTable] root the wrapper was registered under, which [run] releases. */
    fun rootedUnder(root: ObjectReference) {
        val releaseNow = lock.withLock {
            if (ran) true else {
                this.root = root
                false
            }
        }
        // Only reachable if the wrapper ran before its own handle was recorded; the run had no root
        // to release, so this one is given back here.
        if (releaseNow) HandleTable.release(root)
    }

    fun run() {
        val taken = lock.withLock {
            val held = body ?: throw IllegalStateException(ALREADY_RAN)
            ran = true
            body = null
            val r = root
            root = null
            held to r
        }
        val (held, r) = taken
        try {
            held().close()
        } finally {
            if (r != null) HandleTable.release(r)
            held.close()
        }
    }

    private companion object {
        const val ALREADY_RAN: String =
            "this Python callable crossed into a Runnable / () -> Unit with no pythonx callable scope " +
                "open, so it is a one-shot (SPEC B-5c) and already ran: its callable was released after " +
                "that run. A Kotlin API that runs a callback more than once needs it passed inside " +
                "PythonCallables.withScope (or a composition)"
    }
}

/**
 * Tracks one in-flight suspended invocation of a [PythonSuspendFunction] while the Python
 * awaitable runs on its asyncio loop.
 *
 * Holds [heldBody] (an extra [PyObject] reference acquired from the [PythonCallableScope] when the
 * invocation started) so that closing the scope while the await is still in flight does not free
 * the callable before [complete] finishes.
 */
internal class PendingSuspendInvocation(
    private val continuation: Continuation<Any?>,
    private val heldBody: PyObject,
    private val returnTypeName: String,
) {
    private val lock = PlatformMutex()
    private var completed = false
    private var disposeCancelListener: (() -> Unit)? = null

    /**
     * Keeps the disposer of the [PendingCall.onCancelled] registration made for this invocation
     * and runs it as soon as [complete] has run, or right away if it already has.
     *
     * The registration is made after the awaitable was submitted, on the submitting thread;
     * [complete] runs on the loop thread, and under a `ContinuationInterceptor` the two are
     * different threads, so the task can finish before the disposer arrives here. Whichever comes
     * second runs it, under [lock], so a completed invocation never leaves its listener on the
     * call (a collect registers one per suspended emission for as long as it runs).
     */
    fun attachCancelListenerDisposer(dispose: () -> Unit) {
        val runNow = lock.withLock {
            if (completed) {
                true
            } else {
                disposeCancelListener = dispose
                false
            }
        }
        if (runNow) dispose()
    }

    fun complete(ok: Boolean, payload: PyObject?) {
        val dispose = lock.withLock {
            completed = true
            disposeCancelListener.also { disposeCancelListener = null }
        }
        // Before resuming: the continuation may complete or cancel the call inline, and the
        // listener for an invocation that is over has nothing left to cancel.
        dispose?.invoke()
        try {
            if (ok) {
                val value = unmarshalSuspendReturn(returnTypeName, payload)
                continuation.resume(value)
            } else {
                val err = if (payload != null) {
                    val pyExc = try {
                        // Raise-and-capture through PyException.fromCurrentError() so type, value,
                        // traceback, cause and context are populated identically to any other
                        // Python exception crossing into Kotlin.
                        python.native.ffi.Py_IncRef(payload.pointer)
                        python.native.ffi.PyErr_SetRaisedException(payload.pointer)
                        PyException.fromCurrentError() ?: PyException(payload.toString())
                    } catch (_: Throwable) {
                        PyException(payload.toString())
                    }
                    pyExc.toKotlinException()
                } else {
                    IllegalStateException("Python suspend callable failed without an exception")
                }
                continuation.resumeWithException(err)
            }
        } catch (t: Throwable) {
            continuation.resumeWithException(t)
        } finally {
            heldBody.close()
        }
    }
}

/**
 * One Python callable wrapped as a Kotlin `suspend` function (`SuspendFunctionN`, arity 0..5)
 * (SPEC U-5a; issue #164, item 7).
 */
internal class PythonSuspendFunction(
    private val scope: PythonCallableScope,
    internal val body: PyObject,
    private val argTags: List<String>,
    private val returnTypeName: String,
) {
    fun erasedAs(arity: Int): Any {
        when (arity) {
            0 -> return suspend { invokeSuspend(emptyArray()) }
            1 -> return suspend { a: Any? -> invokeSuspend(arrayOf(a)) }
            2 -> return suspend { a: Any?, b: Any? -> invokeSuspend(arrayOf(a, b)) }
            3 -> return suspend { a: Any?, b: Any?, c: Any? -> invokeSuspend(arrayOf(a, b, c)) }
            4 -> return suspend { a: Any?, b: Any?, c: Any?, d: Any? -> invokeSuspend(arrayOf(a, b, c, d)) }
            5 -> return suspend { a: Any?, b: Any?, c: Any?, d: Any?, e: Any? -> invokeSuspend(arrayOf(a, b, c, d, e)) }
        }
        throw IllegalArgumentException(
            "a Kotlin suspend function type of arity $arity is not bound (supported arities: 0..5)",
        )
    }

    private suspend fun invokeSuspend(args: Array<Any?>): Any? {
        // The call this invocation belongs to, read before any suspension: its cancellation is
        // forwarded to the Python awaitable below (SPEC U-5a, in-flight cancellation).
        val call = coroutineContext[PendingCall]
        // Acquire our own extra reference to `body` under the scope lock before invoking Python.
        // If `scope.close()` runs while this invocation is suspended awaiting Python, `held` keeps
        // the callable alive until `PendingSuspendInvocation.complete` (or the fast-path finally)
        // closes it.
        val held = withGIL { scope.acquire(body) }
        var handedOff = false
        try {
            val fastOrAwaitable: Pair<Boolean, Any?> = withGIL {
                val marshalled = ArrayList<PyObject>(argTags.size)
                val returned = try {
                    for (i in argTags.indices) marshalled += marshalSuspendArg(argTags[i], args[i])
                    try {
                        held(*marshalled.toTypedArray())
                    } catch (e: PyException) {
                        throw e.toKotlinException()
                    }
                } finally {
                    for (value in marshalled) value.close()
                }
                val isAwaitable = returned.getAttrOrNull("__await__") != null
                if (!isAwaitable) {
                    val unmarshalled = try {
                        unmarshalSuspendReturn(returnTypeName, returned)
                    } finally {
                        returned.close()
                    }
                    true to unmarshalled
                } else {
                    false to returned
                }
            }
            if (fastOrAwaitable.first) {
                return fastOrAwaitable.second
            }
            val awaitable = fastOrAwaitable.second as PyObject
            // Suspend the Kotlin coroutine without holding the GIL: `withGIL` inside
            // `suspendCoroutine` submits `awaitable` to the resolved delivery loop and attaches
            // the done callback, then exits `withGIL` before `suspendCoroutine` parks.
            return suspendCoroutine { cont ->
                val pending = PendingSuspendInvocation(cont, held, returnTypeName)
                val pendingHandle = HandleTable.register(pending)
                // Mark handedOff BEFORE submitting: if `_schedule()` runs inline on the same
                // thread and finishes synchronously, or if `_submit_suspend_awaitable` fails and
                // we release `pendingHandle` in the catch block below, ownership of `held` is
                // accounted for in exactly one place.
                handedOff = true
                val submitted = try {
                    withGIL {
                        try {
                            submitAwaitableToLoop(awaitable, pendingHandle.raw)
                        } finally {
                            awaitable.close()
                        }
                    }
                    true
                } catch (t: Throwable) {
                    HandleTable.release(pendingHandle)
                    held.close()
                    val mapped = if (t is PyException) t.toKotlinException() else t
                    cont.resumeWithException(mapped)
                    false
                }
                // The Python side cancelled the outer call (`Future.cancel()` -> `_pm_cancel` ->
                // `PendingCall.cancel`, SPEC U-5b): cancel the awaitable's task too, so the done
                // callback resumes this continuation with `CancellationException` instead of
                // leaving the Kotlin coroutine parked here for as long as the Python `await`
                // lasts, with `held` kept alive. A `Job` cannot reach this suspension point
                // (`suspendCoroutine`, no `kotlinx`), so the seam is the call's own listener.
                // Runs on the cancelling thread, which holds the GIL on every path that cancels
                // (`_pm_cancel`, `AsyncUpcall.deliver`, `AsyncUpcall.resolve`); `withGIL` is
                // re-entrant there and takes the GIL for a direct Kotlin caller. Non-blocking: the
                // Python side only hands the cancel to the loop with `call_soon_threadsafe`, and
                // the loop's FIFO puts it after the `_schedule` the submission queued, so a cancel
                // from any thread, even one that lands before the task exists, is applied on the
                // loop and never lost. An invocation that is already done is a no-op on the
                // Python side (its handle is gone from the map). Registered after a successful
                // submission only; a call that is already cancelled runs the action inline, which
                // cancels the task the loop is about to start. The registration is disposed when
                // this invocation completes (`PendingSuspendInvocation.complete`), so a collect
                // that suspends on every emission does not accumulate one listener per emission.
                if (submitted) {
                    val dispose = call?.onCancelled {
                        withGIL { cancelAwaitableOnLoop(pendingHandle.raw) }
                    }
                    if (dispose != null) pending.attachCancelListenerDisposer(dispose)
                }
            }
        } finally {
            if (!handedOff) {
                held.close()
            }
        }
    }

    private fun submitAwaitableToLoop(awaitable: PyObject, pendingHandleRaw: Long) {
        val binding = Python3.import(PythonxAdapter.MODULE_NAME)
        val submit = binding.getAttr("_submit_suspend_awaitable")
        submit.invoke(awaitable, PyInt.from(pendingHandleRaw))
    }

    /** `_cancel_suspend_awaitable(handle)`: hands the loop the awaitable of [pendingHandleRaw] runs
     * on a `Task.cancel` for it, if the invocation is still in flight; nothing otherwise. Caller
     * holds the GIL. Never cancels on the calling thread. */
    private fun cancelAwaitableOnLoop(pendingHandleRaw: Long) {
        val binding = Python3.import(PythonxAdapter.MODULE_NAME)
        val cancel = binding.getAttr("_cancel_suspend_awaitable")
        cancel.invoke(PyInt.from(pendingHandleRaw))
    }

    private fun marshalSuspendArg(tag: String, value: Any?): PyObject {
        if (value == null) return PyObject(PyNone.get().pointer, borrowed = true)
        return when (tag) {
            "INT" -> PyInt.from((value as Number).toLong())
            "FLOAT" -> PyFloat.from((value as Number).toDouble())
            "BOOLEAN" -> PyBool.from(value as Boolean)
            "STRING" -> PyString.from(value as String)
            "OBJECT" -> PyInt.from(HandleTable.register(value).raw)
            else -> throw IllegalArgumentException(
                "a Kotlin suspend function type argument tagged '$tag' has no marshalling rule",
            )
        }
    }
}

/**
 * Unmarshals a Python result returned by a [PythonSuspendFunction] into the Kotlin type named by
 * [returnTypeName]. Caller must hold the GIL.
 */
internal fun unmarshalSuspendReturn(returnTypeName: String, value: PyObject?): Any? {
    if (returnTypeName == "kotlin.Unit") return Unit
    if (value == null || value.pointer.isNoneObject()) return null
    return when (returnTypeName) {
        "kotlin.Boolean" -> value.isTruthy
        "kotlin.Byte" -> value.toString().toLong().toByte()
        "kotlin.Short" -> value.toString().toLong().toShort()
        "kotlin.Int" -> value.toString().toLong().toInt()
        "kotlin.Long" -> value.toString().toLong()
        "kotlin.Float" -> value.toString().toDouble().toFloat()
        "kotlin.Double" -> value.toString().toDouble()
        "kotlin.String" -> value.toString()
        "kotlin.Char" -> value.toString().single()
        else -> {
            // If Python returned a Kotlin proxy (with `_pm_handle`), resolve the Kotlin object;
            // otherwise return a new owned PyObject wrapper.
            val handleAttr = value.getAttrOrNull("_pm_handle")
            if (handleAttr != null && !handleAttr.pointer.isNoneObject()) {
                val raw = handleAttr.toString().toLong()
                HandleTable.resolveRaw(raw)
            } else {
                PyObject(value.pointer, borrowed = true)
            }
        }
    }
}
