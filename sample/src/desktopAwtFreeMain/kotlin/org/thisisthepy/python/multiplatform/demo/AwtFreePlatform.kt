package org.thisisthepy.python.multiplatform.demo

import org.graalvm.nativeimage.c.function.CFunction
import org.thisisthepy.compose.window.WindowPlatform
import org.thisisthepy.compose.window.graalvm.macos.AppKitWindowPlatform
import org.thisisthepy.compose.window.graalvm.macos.appKitWindowSurface
import org.thisisthepy.compose.window.graalvm.macos.installApplicationMenu
import org.thisisthepy.compose.window.scene.WindowSurface

// macOS only so far (build.gradle.kts refuses NativeImage elsewhere); Linux follows with graalvm-linux.

internal fun newPlatform(): WindowPlatform = AppKitWindowPlatform()

internal fun newSurface(platform: WindowPlatform): WindowSurface? {
    installApplicationMenu("Python Multiplatform")
    return appKitWindowSurface(platform)
}

@CFunction("pthread_main_np")
private external fun pthreadMainNp(): Int

internal fun onFirstThread(): Boolean = pthreadMainNp() != 0
