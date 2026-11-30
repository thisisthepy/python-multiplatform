package org.thisisthepy.python.multiplatform.demo

import org.thisisthepy.compose.window.WindowConfig
import org.thisisthepy.compose.window.WindowEvent
import org.thisisthepy.compose.window.WindowListener
import org.thisisthepy.compose.window.macos.MacosWindowPlatform
import org.thisisthepy.python.multiplatform.demo.ui.App
import platform.AppKit.NSApplication
import platform.AppKit.NSApplicationActivationPolicy

/**
 * `./gradlew :sample:runDebugExecutableMacosArm64`, the Kotlin/Native desktop path of #191.
 *
 * The same [App] as `desktopMain/main.kt`, in the extended fork's AppKit window
 * (`org.thisisthepy.compose.window:native-macos`, Metal, no JVM). The interpreter is linked and its
 * `python-multiplatform-home/` is staged beside the executable by the bindings plugin (SPEC L-9c), so
 * nothing here names a Python path.
 */
fun main() {
    PythonDemo.start()
    println("runtime : ${PythonDemo.runtimeSummary()}")
    println("eval    : ${PythonDemo.DEFAULT_EXPRESSION} -> ${PythonDemo.evaluate(PythonDemo.DEFAULT_EXPRESSION)}")
    println("table   : ${UpcallDemo.tableSummary()}")
    println("upcall  : ${UpcallDemo.callFromPython()}")

    val application = NSApplication.sharedApplication()
    // An executable outside a bundle is not, by default, something the system shows in front.
    application.setActivationPolicy(NSApplicationActivationPolicy.NSApplicationActivationPolicyRegular)
    var open = true
    val listener = object : WindowListener {
        override fun onEvent(event: WindowEvent) {}
        override fun onCloseRequested(): Boolean {
            open = false
            return true
        }
    }
    val platform = MacosWindowPlatform { App() }
    check(platform.open(WindowConfig("Python Multiplatform", 800, 900), listener)) {
        "the fork's AppKit window did not open"
    }
    application.activateIgnoringOtherApps(true)
    while (open) {
        platform.requestFrame()
        platform.pump(16)
    }
}
