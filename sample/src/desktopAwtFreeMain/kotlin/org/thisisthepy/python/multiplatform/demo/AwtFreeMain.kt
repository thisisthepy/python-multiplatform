package org.thisisthepy.python.multiplatform.demo

import org.thisisthepy.compose.window.WindowConfig
import org.thisisthepy.compose.window.scene.ComposeWindowHost
import org.thisisthepy.python.multiplatform.demo.ui.App
import kotlin.system.exitProcess

/**
 * `./gradlew :sample:packageNativeImage -Psample.desktopOutput=NativeImage`, the extended GraalVM path
 * of #191: the same [App] as `desktopMain/main.kt`, in the fork's AWT-free window
 * (`org.thisisthepy.compose.window:graalvm-macos` / `graalvm-linux` with `scene`), built the way the
 * fork's `hello-awtfree` is. Only compiled into `desktopMain` when that property is set.
 *
 * `SAMPLE_RUN_SECONDS=<n>` keeps the window up for n seconds and exits 0 when Compose content was
 * presented at the window's size, so CI can run the image without a person closing it.
 */
fun main() {
    if (!onFirstThread()) {
        System.err.println("sample: main is not on the process's first thread, which the window's calls need")
        exitProcess(3)
    }
    PythonDemo.start()
    println("runtime : ${PythonDemo.runtimeSummary()}")
    println("eval    : ${PythonDemo.DEFAULT_EXPRESSION} -> ${PythonDemo.evaluate(PythonDemo.DEFAULT_EXPRESSION)}")
    println("table   : ${UpcallDemo.tableSummary()}")
    println("upcall  : ${UpcallDemo.callFromPython()}")

    val platform = newPlatform()
    val host = ComposeWindowHost(
        platform = platform,
        config = WindowConfig("Python Multiplatform", 800, 900, minWidth = 320, minHeight = 240),
        surfaceFor = ::newSurface,
        content = { App() },
    )
    if (!host.open()) {
        System.err.println("sample: the window did not open")
        exitProcess(2)
    }
    val stay = System.getenv("SAMPLE_RUN_SECONDS")?.toLongOrNull()
    if (stay == null) {
        host.run()
        return
    }
    val until = System.nanoTime() + stay * 1_000_000_000L
    try {
        while (!host.closed && System.nanoTime() < until) {
            host.requestFrame()
            host.turn(16)
        }
    } finally {
        host.close()
    }
    val log = host.presentLog
    println("scene: presented ${log.frames} frames, ${log.mismatched} at a size other than the window's")
    exitProcess(if (log.frames > 0 && log.mismatched <= 2) 0 else 1)
}
