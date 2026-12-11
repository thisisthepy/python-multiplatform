package python.multiplatform.env

import java.io.File
import java.io.IOException
import java.nio.file.FileVisitResult
import java.nio.file.Files
import java.nio.file.SimpleFileVisitor
import java.nio.file.attribute.BasicFileAttributes

/**
 * Deletes [path] and everything under it without following symbolic links (issue #227). Shared by
 * the Android and desktop payload staging (jvmMain).
 *
 * Kotlin's `File.deleteRecursively` descends into a directory symlink and deletes what it points
 * at. `Files.walkFileTree` without `FOLLOW_LINKS` reports a link as a file-like entry, so the link
 * itself is removed and its target is left alone. A missing path is not an error.
 *
 * Android API 24 and 25 (minSdk is 24, #606) have no `java.nio.file` and no `File.toPath()`: there
 * [deleteWithoutFollowingLinksLegacy] does the same walk with `java.io.File` alone.
 */
internal fun deleteWithoutFollowingLinks(path: File) {
    if (!nioFilesAvailable) return deleteWithoutFollowingLinksLegacy(path)
    val start = path.toPath()
    if (!Files.exists(start, java.nio.file.LinkOption.NOFOLLOW_LINKS)) return
    Files.walkFileTree(start, object : SimpleFileVisitor<java.nio.file.Path>() {
        override fun visitFile(file: java.nio.file.Path, attrs: BasicFileAttributes): FileVisitResult {
            Files.delete(file)
            return FileVisitResult.CONTINUE
        }

        override fun postVisitDirectory(dir: java.nio.file.Path, exc: IOException?): FileVisitResult {
            if (exc != null) throw exc
            Files.delete(dir)
            return FileVisitResult.CONTINUE
        }
    })
}

/** `File.toPath()` exists on every desktop JDK and on Android from API 26. */
private val nioFilesAvailable: Boolean = runCatching { File::class.java.getMethod("toPath") }.isSuccess

/**
 * The `java.io.File` form of [deleteWithoutFollowingLinks], for runtimes without `java.nio.file`.
 * A symbolic link (a dangling one included) is deleted as an entry and never descended into.
 */
internal fun deleteWithoutFollowingLinksLegacy(path: File) {
    if (!path.exists()) {
        // Missing, or a dangling link (exists() follows the link). delete() unlinks the link and
        // is a no-op for a missing path.
        path.delete()
        return
    }
    if (path.isDirectory && !isSymbolicLink(path)) {
        val children = path.listFiles() ?: throw IOException("Could not list $path")
        children.forEach { deleteWithoutFollowingLinksLegacy(it) }
    }
    if (!path.delete() && path.exists()) throw IOException("Could not delete $path")
}

/**
 * True when [file], which exists, is itself a symbolic link: its canonical path differs from its
 * path inside its canonical parent. A parent directory that is a link does not count, only the last name.
 */
private fun isSymbolicLink(file: File): Boolean {
    val parent = file.absoluteFile.parentFile ?: return false
    val inCanonicalParent = File(parent.canonicalFile, file.name)
    return inCanonicalParent.canonicalFile != inCanonicalParent.absoluteFile
}
