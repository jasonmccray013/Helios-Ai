package com.heliosai.connect.update

import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.provider.Settings
import androidx.core.content.FileProvider
import com.heliosai.connect.BuildConfig
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import okhttp3.OkHttpClient
import okhttp3.Request
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.io.IOException

/** One Android release published on GitHub, per the contract in [UpdateLogic]. */
data class AndroidRelease(
    val tag: String,
    val versionName: String,
    val versionCode: Int,
    val apkUrl: String,
    val apkName: String,
    val checksumUrl: String?,
    val digestSha256: String?,
)

sealed interface UpdateCheckResult {
    data class UpToDate(val installedVersionCode: Int, val latest: AndroidRelease?) : UpdateCheckResult
    data class UpdateAvailable(val release: AndroidRelease) : UpdateCheckResult
    data class Failed(val message: String) : UpdateCheckResult
}

sealed interface UpdateDownloadResult {
    data class ReadyToInstall(val apkFile: File, val release: AndroidRelease) : UpdateDownloadResult
    data class Failed(val message: String) : UpdateDownloadResult
}

/**
 * In-app updater: checks GitHub Releases for a newer Android build, downloads
 * the APK, verifies its SHA-256, and hands it to the system installer.
 *
 * It lists recent releases and picks the highest `android-v*` versionCode
 * rather than using `/releases/latest`, so a future desktop-only release can
 * never break or confuse the Android update channel.
 *
 * Every failure is returned explicitly; nothing here reports success it did
 * not verify (checksum mismatch deletes the download and fails).
 */
class HeliosUpdater(
    context: Context,
    private val client: OkHttpClient = OkHttpClient(),
) {
    private val appContext = context.applicationContext

    val installedVersionCode: Int get() = BuildConfig.VERSION_CODE
    val installedVersionName: String get() = BuildConfig.VERSION_NAME

    suspend fun checkForUpdate(): UpdateCheckResult = withContext(Dispatchers.IO) {
        try {
            val releases = fetchAndroidReleases()
            val latest = releases.maxByOrNull { it.versionCode }
            when {
                latest == null -> UpdateCheckResult.Failed(
                    "No Android release (android-v*) found on GitHub yet."
                )
                UpdateLogic.isUpdateAvailable(installedVersionCode, latest.versionCode) ->
                    UpdateCheckResult.UpdateAvailable(latest)
                else -> UpdateCheckResult.UpToDate(installedVersionCode, latest)
            }
        } catch (e: Exception) {
            UpdateCheckResult.Failed("Update check failed: ${e.message ?: e.javaClass.simpleName}")
        }
    }

    /**
     * Download [release]'s APK into the app cache and verify its SHA-256
     * against the `.sha256` asset (preferred) or the GitHub asset digest.
     * [onProgress] receives 0..100, or -1 when the size is unknown.
     */
    suspend fun downloadAndVerify(
        release: AndroidRelease,
        onProgress: (Int) -> Unit = {},
    ): UpdateDownloadResult = withContext(Dispatchers.IO) {
        try {
            val expectedSha256 = fetchExpectedSha256(release)
                ?: return@withContext UpdateDownloadResult.Failed(
                    "Release ${release.tag} has no SHA-256 checksum to verify against; refusing to install."
                )

            val updatesDir = File(appContext.cacheDir, "updates").apply { mkdirs() }
            val apkFile = File(updatesDir, release.apkName)
            downloadTo(release.apkUrl, apkFile, onProgress)

            if (!UpdateLogic.checksumMatches(apkFile, expectedSha256)) {
                apkFile.delete()
                return@withContext UpdateDownloadResult.Failed(
                    "Downloaded APK failed SHA-256 verification and was deleted. Try again."
                )
            }
            UpdateDownloadResult.ReadyToInstall(apkFile, release)
        } catch (e: Exception) {
            UpdateDownloadResult.Failed("Download failed: ${e.message ?: e.javaClass.simpleName}")
        }
    }

    /** True when Android will let this app start a package install. */
    fun canInstallPackages(): Boolean =
        Build.VERSION.SDK_INT < Build.VERSION_CODES.O ||
            appContext.packageManager.canRequestPackageInstalls()

    /** Open the system "install unknown apps" screen for this app. */
    fun openInstallPermissionSettings() {
        val intent = Intent(
            Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
            Uri.parse("package:${appContext.packageName}"),
        ).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        appContext.startActivity(intent)
    }

    /**
     * Hand a verified APK to the system installer. Android still shows its
     * own install confirmation; an update over the same signing key keeps
     * app data and pairing.
     */
    fun launchInstaller(apkFile: File) {
        val uri = FileProvider.getUriForFile(
            appContext,
            "${appContext.packageName}.fileprovider",
            apkFile,
        )
        val intent = Intent(Intent.ACTION_VIEW).apply {
            setDataAndType(uri, "application/vnd.android.package-archive")
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
        }
        appContext.startActivity(intent)
    }

    private fun fetchAndroidReleases(): List<AndroidRelease> {
        val request = Request.Builder()
            .url(RELEASES_URL)
            .header("Accept", "application/vnd.github+json")
            .header("User-Agent", "HeliosAiConnect/${BuildConfig.VERSION_NAME}")
            .build()
        client.newCall(request).execute().use { response ->
            if (!response.isSuccessful) {
                throw IOException("GitHub returned HTTP ${response.code}")
            }
            val body = response.body?.string() ?: throw IOException("Empty response from GitHub")
            val array = JSONArray(body)
            val releases = mutableListOf<AndroidRelease>()
            for (i in 0 until array.length()) {
                parseRelease(array.getJSONObject(i))?.let { releases.add(it) }
            }
            return releases
        }
    }

    private fun parseRelease(json: JSONObject): AndroidRelease? {
        if (json.optBoolean("draft", false) || json.optBoolean("prerelease", false)) return null
        val tag = json.optString("tag_name")
        val version = UpdateLogic.parseReleaseTag(tag) ?: return null
        val assets = json.optJSONArray("assets") ?: return null

        var apkUrl: String? = null
        var apkName: String? = null
        var checksumUrl: String? = null
        var digest: String? = null
        for (i in 0 until assets.length()) {
            val asset = assets.getJSONObject(i)
            val name = asset.optString("name")
            val url = asset.optString("browser_download_url")
            when {
                name.endsWith(".apk.sha256") -> checksumUrl = url
                name.endsWith(".apk") -> {
                    apkName = name
                    apkUrl = url
                    digest = UpdateLogic.parseGithubDigest(asset.optString("digest").ifBlank { null })
                }
            }
        }
        if (apkUrl.isNullOrBlank() || apkName.isNullOrBlank()) return null
        return AndroidRelease(
            tag = tag,
            versionName = version.versionName,
            versionCode = version.versionCode,
            apkUrl = apkUrl,
            apkName = apkName,
            checksumUrl = checksumUrl,
            digestSha256 = digest,
        )
    }

    private fun fetchExpectedSha256(release: AndroidRelease): String? {
        release.checksumUrl?.let { url ->
            val request = Request.Builder()
                .url(url)
                .header("User-Agent", "HeliosAiConnect/${BuildConfig.VERSION_NAME}")
                .build()
            client.newCall(request).execute().use { response ->
                if (!response.isSuccessful) {
                    throw IOException("Checksum download returned HTTP ${response.code}")
                }
                val text = response.body?.string()
                    ?: throw IOException("Empty checksum response")
                return UpdateLogic.parseChecksumFile(text)
                    ?: throw IOException("Checksum file did not contain a valid SHA-256 digest")
            }
        }
        return release.digestSha256
    }

    private fun downloadTo(url: String, target: File, onProgress: (Int) -> Unit) {
        val request = Request.Builder()
            .url(url)
            .header("User-Agent", "HeliosAiConnect/${BuildConfig.VERSION_NAME}")
            .build()
        client.newCall(request).execute().use { response ->
            if (!response.isSuccessful) {
                throw IOException("APK download returned HTTP ${response.code}")
            }
            val body = response.body ?: throw IOException("Empty APK response")
            val total = body.contentLength()
            var downloaded = 0L
            body.byteStream().use { input ->
                target.outputStream().use { output ->
                    val buffer = ByteArray(64 * 1024)
                    while (true) {
                        val read = input.read(buffer)
                        if (read < 0) break
                        output.write(buffer, 0, read)
                        downloaded += read
                        onProgress(if (total > 0) ((downloaded * 100) / total).toInt() else -1)
                    }
                }
            }
        }
    }

    companion object {
        const val RELEASES_URL =
            "https://api.github.com/repos/jasonmccray013/Helios-Ai/releases?per_page=30"
    }
}
