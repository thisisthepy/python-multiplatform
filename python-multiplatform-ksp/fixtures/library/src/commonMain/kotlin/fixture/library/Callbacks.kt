package fixture.library

/** A class of the app's own with callbacks (SPEC B-5d), as a view model or a hand-written widget has them. */
class Button {
    var onClick: (() -> Unit)? = null
    var onMove: (Long, Double?, String) -> Unit = { _, _, _ -> }
    var onCount: ((Counter) -> Unit)? = null

    fun listen(callback: () -> Unit) {
        onClick = callback
    }

    fun click() {
        onClick?.invoke()
    }

    fun move(by: Long, angle: Double?, name: String) {
        onMove(by, angle, name)
    }

    fun count(counter: Counter) {
        onCount?.invoke(counter)
    }
}

class Dialog(private val onClose: () -> Unit) {
    fun close() = onClose()
}

/** Callbacks that return something, once for each way a value crosses. */
fun applyToLong(value: Long, f: (Long) -> Long): Long = f(f(value))

fun applyToInt(value: Int, f: (Int) -> Int?): String = f(value).toString()

fun joined(f: (Int, Float) -> String): String = f(1, 0.5f) + f(2, 1.5f)

fun anyOf(f: (String) -> Boolean): Boolean = listOf("a", "b").any(f)

fun countOf(f: (Counter) -> Counter): Long = f(Counter(3)).count

/** A callback outside any class. */
var onQuit: (() -> Unit)? = null
