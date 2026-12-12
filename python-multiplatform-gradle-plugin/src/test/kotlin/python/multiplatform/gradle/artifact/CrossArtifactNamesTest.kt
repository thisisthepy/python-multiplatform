package python.multiplatform.gradle.artifact

import kotlin.test.Test
import kotlin.test.assertEquals

/** [settleNamesAcrossArtifacts]: one name claimed by two artefacts (#349, Compose 1.13's `asComposeRenderEffect`). */
class CrossArtifactNamesTest {

    private data class Entry(val name: String?, val receiver: String?, val kind: String = "FUNCTION", val declined: String? = null)

    private fun settle(vararg perArtifact: List<Entry>): List<List<Entry>> = settleNamesAcrossArtifacts(
        perArtifact.toList(),
        bindingName = { entry -> entry.name.takeIf { entry.kind == "FUNCTION" } },
        receiverTypeName = { it.receiver },
        rename = { entry, name -> entry.copy(name = name) },
        decline = { entry, reason -> entry.copy(name = null, declined = reason) },
    )

    private val name = "androidx.compose.ui.graphics.asComposeRenderEffect"

    @Test
    fun anExtensionSplitAcrossTwoArtefactsIsNamedByItsReceiverInEach() {
        val graphics = listOf(Entry(name, "androidx.compose.ui.graphics.platform.PlatformRenderEffect"), Entry("androidx.compose.ui.graphics.Color", null))
        val skiko = listOf(Entry(name, "org.jetbrains.skia.ImageFilter"))
        val (g, s) = settle(graphics, skiko)
        assertEquals(listOf("${name}__PlatformRenderEffect", "androidx.compose.ui.graphics.Color"), g.map { it.name })
        assertEquals(listOf("${name}__ImageFilter"), s.map { it.name })
    }

    @Test
    fun claimantsTheReceiverCannotSeparateAreAllDeclined() {
        val (a, b) = settle(listOf(Entry("p.f", null)), listOf(Entry("p.f", null)))
        assertEquals(listOf(null), a.map { it.name })
        assertEquals(listOf(null), b.map { it.name })
        assertEquals(true, a.single().declined!!.contains("p.f"))

        val (c, d) = settle(listOf(Entry("p.g", "x.T")), listOf(Entry("p.g", "y.T")))
        assertEquals(listOf(null), c.map { it.name })
        assertEquals(listOf(null), d.map { it.name })
    }

    @Test
    fun aNameOneArtefactClaimsAndAPropertyAreLeftAlone() {
        val one = listOf(Entry("p.f", "x.A"), Entry("p.prop", "x.A", kind = "GETTER"))
        val two = listOf(Entry("p.h", "x.B"), Entry("p.prop", "x.B", kind = "GETTER"))
        assertEquals(listOf(one, two), settle(one, two))
    }

    @Test
    fun aReceiverSuffixIsAnIdentifierFragment() {
        assertEquals("ImageFilter", receiverSuffix("org.jetbrains.skia.ImageFilter"))
        assertEquals("List", receiverSuffix("kotlin.collections.List<kotlin.Int>"))
        assertEquals("Modifier", receiverSuffix("androidx/compose/ui/Modifier?"))
        assertEquals(null, receiverSuffix(null))
    }
}
