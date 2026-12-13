package python.multiplatform.gradle.artifact

/**
 * Settles a binding name that more than one artefact claims.
 *
 * Each artefact is walked on its own ([ArtifactScanner.scanJar], [KlibScanner]), and an overload set
 * that lives in one artefact is already given one name per member there
 * ([ArtifactScanner.disambiguateOverloads]). An overload set split across two artefacts was not:
 * Compose 1.13 declares `androidx.compose.ui.graphics.asComposeRenderEffect` on
 * `PlatformRenderEffect` in `ui-graphics` and on `org.jetbrains.skia.ImageFilter` in `ui-skiko`, so
 * two fragments registered one name (`UpcallTable`: "duplicate exposed name") and the stub defined
 * it twice (mypy `no-redef`), #349.
 *
 * Same rule as the in-artefact one, by the receiver: a name claimed by more than one artefact
 * becomes `<name>__<Receiver>` for each claimant, the receiver's simple name, which is what
 * [ArtifactScanner.disambiguateOverloads]'s receiver scheme gives an overload set whose members
 * differ only in what they extend. When the receivers do not tell the claimants apart (no receiver,
 * or the same one), none of them is bound: a sort order must not pick which one Python reaches.
 *
 * Only calls (`FUNCTION`) take part: a property or a member is served on its receiver's proxy rather
 * than reached by name, and the callers pass no name for one.
 *
 * Generic over the element so that the bindings task (an [ArtifactCallable] per binding) and the
 * stubs task (a `DeclarationModel` per declaration) apply the one rule and cannot name a binding
 * differently.
 */
internal fun <T> settleNamesAcrossArtifacts(
    perArtifact: List<List<T>>,
    bindingName: (T) -> String?,
    receiverTypeName: (T) -> String?,
    rename: (T, String) -> T,
    decline: (T, String) -> T?,
): List<List<T>> {
    val artifactsByName = HashMap<String, MutableSet<Int>>()
    perArtifact.forEachIndexed { index, entries ->
        entries.forEach { entry -> bindingName(entry)?.let { artifactsByName.getOrPut(it) { HashSet() } += index } }
    }
    val shared = artifactsByName.filterValues { it.size > 1 }.keys
    if (shared.isEmpty()) return perArtifact

    // Per shared name: the suffix of every claimant, or null when two claimants would get the same one.
    val suffixes: Map<String, Boolean> = shared.associateWith { name ->
        val claimants = perArtifact.flatten().filter { bindingName(it) == name }
        val chosen = claimants.map { receiverSuffix(receiverTypeName(it)) }
        chosen.none { it == null } && chosen.toSet().size == chosen.size
    }
    return perArtifact.map { entries ->
        entries.mapNotNull { entry ->
            val name = bindingName(entry)
            if (name == null || name !in shared) return@mapNotNull entry
            if (suffixes.getValue(name)) {
                rename(entry, "${name}__${receiverSuffix(receiverTypeName(entry))}")
            } else {
                decline(entry, "one of several artefacts' declarations named $name that no receiver separates")
            }
        }
    }
}

/** A receiver's simple name as a Python identifier fragment, or null when there is no receiver. */
internal fun receiverSuffix(typeName: String?): String? {
    if (typeName.isNullOrBlank()) return null
    val simple = typeName.substringBefore('<').removeSuffix("?").substringAfterLast('/').substringAfterLast('.')
    return simple.map { if (it.isLetterOrDigit()) it else '_' }.joinToString("").ifEmpty { null }
}
