package com.heliosai.connect.update

import java.io.File
import java.io.InputStream
import java.security.MessageDigest

/**
 * Pure update logic, kept free of Android APIs so it is unit-testable on the JVM.
 *
 * Release contract (produced by .github/workflows/android-build.yml):
 *  - Tag: `android-v<versionName>-<versionCode>`, e.g. `android-v0.1.12-1012`.
 *  - Assets: `heliosai-connect-<versionCode>.apk` and
 *    `heliosai-connect-<versionCode>.apk.sha256` (sha256sum format:
 *    `<hex>  <filename>`).
 * The versionCode in the tag is the single source of truth for comparison;
 * it must be greater than the installed BuildConfig.VERSION_CODE to update.
 */
object UpdateLogic {

    private val TAG_PATTERN = Regex("""^android-v(.+)-(\d+)$""")
    private val SHA256_PATTERN = Regex("""^[0-9a-fA-F]{64}$""")

    data class ReleaseVersion(val versionName: String, val versionCode: Int)

    /** Parse `android-v<versionName>-<versionCode>`; null for any other tag. */
    fun parseReleaseTag(tag: String): ReleaseVersion? {
        val match = TAG_PATTERN.matchEntire(tag.trim()) ?: return null
        val versionCode = match.groupValues[2].toIntOrNull() ?: return null
        if (versionCode <= 0) return null
        return ReleaseVersion(versionName = match.groupValues[1], versionCode = versionCode)
    }

    fun isUpdateAvailable(installedVersionCode: Int, releaseVersionCode: Int): Boolean =
        releaseVersionCode > installedVersionCode

    /**
     * Extract the expected SHA-256 hex digest from a `.sha256` asset body
     * (sha256sum format) or a bare digest. Null when no valid digest is present.
     */
    fun parseChecksumFile(content: String): String? {
        val firstToken = content.trim().split(Regex("\\s+")).firstOrNull() ?: return null
        return firstToken.lowercase().takeIf { SHA256_PATTERN.matches(it) }
    }

    /** Normalize a GitHub asset `digest` value (`sha256:<hex>`) to bare hex, or null. */
    fun parseGithubDigest(digest: String?): String? {
        if (digest.isNullOrBlank()) return null
        val hex = digest.trim().removePrefix("sha256:").lowercase()
        return hex.takeIf { SHA256_PATTERN.matches(it) }
    }

    fun sha256Hex(input: InputStream): String {
        val digest = MessageDigest.getInstance("SHA-256")
        val buffer = ByteArray(64 * 1024)
        while (true) {
            val read = input.read(buffer)
            if (read < 0) break
            if (read > 0) digest.update(buffer, 0, read)
        }
        return digest.digest().joinToString("") { "%02x".format(it) }
    }

    fun sha256Hex(file: File): String = file.inputStream().use { sha256Hex(it) }

    /** Constant-shape comparison; both sides normalized to lowercase hex. */
    fun checksumMatches(file: File, expectedSha256: String): Boolean {
        val expected = expectedSha256.trim().lowercase()
        if (!SHA256_PATTERN.matches(expected)) return false
        return sha256Hex(file) == expected
    }
}
