/**
 * The demo's Android application: the manifest, the launcher resources and `MainActivity`.
 *
 * AGP 9 does not apply `com.android.application` beside the Kotlin Multiplatform plugin in one module
 * (#631), so the app is this module and `:sample` is the Kotlin Multiplatform library it depends on:
 * the shared UI, the Python-facing declarations and the generated upcall table all stay there.
 */
plugins {
    alias(libs.plugins.android.application)
    alias(libs.plugins.jetpack.compose)
    alias(libs.plugins.compose.compiler)
}

android {
    namespace = "io.github.thisisthepy.python.multiplatform.demo"
    // 37.1: Compose 1.13's Android artifacts ask for it in their AAR metadata (#349).
    compileSdk {
        version = release(libs.versions.android.compileSdk.get().toInt()) { minorApiLevel = 1 }
    }

    defaultConfig {
        applicationId = "io.github.thisisthepy.python.multiplatform.demo"
        minSdk = libs.versions.android.minSdk.get().toInt()
        targetSdk = libs.versions.android.targetSdk.get().toInt()
        versionCode = 1
        versionName = "1.0"
        ndk {
            abiFilters.addAll(listOf("arm64-v8a", "x86_64"))
        }
    }
    // AGP's default ignoreAssetsPattern minus `<dir>_*`: an application applies its own pattern when
    // it merges the library's assets, and the default dropped 110 of the 1784 stdlib files
    // (`zipfile/_path`, `_pyrepl`, ...) from this APK (#546, toolchain #166).
    androidResources {
        ignoreAssetsPattern = "!.svn:!.git:!.ds_store:!*.scc:.*:!CVS:!thumbs.db:!picasa.ini:!*~"
    }
    packaging {
        resources {
            excludes += "/META-INF/{AL2.0,LGPL2.1}"
        }
    }
    buildTypes {
        getByName("release") {
            isMinifyEnabled = false
        }
    }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
}

dependencies {
    implementation(projects.sample)
    implementation(compose.runtime)
    implementation(compose.ui)
    implementation(libs.androidx.activity.compose)
    debugImplementation(compose.uiTooling)
}
