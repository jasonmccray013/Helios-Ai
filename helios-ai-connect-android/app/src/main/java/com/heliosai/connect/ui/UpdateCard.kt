package com.heliosai.connect.ui

import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import com.heliosai.connect.update.AndroidRelease
import com.heliosai.connect.update.HeliosUpdater
import com.heliosai.connect.update.UpdateCheckResult
import com.heliosai.connect.update.UpdateDownloadResult
import kotlinx.coroutines.launch
import java.io.File

private sealed interface UpdateUiState {
    data object Idle : UpdateUiState
    data object Checking : UpdateUiState
    data class UpToDate(val message: String) : UpdateUiState
    data class Available(val release: AndroidRelease) : UpdateUiState
    data class Downloading(val release: AndroidRelease, val percent: Int) : UpdateUiState
    data class NeedsInstallPermission(val apkFile: File, val release: AndroidRelease) : UpdateUiState
    data class ReadyToInstall(val apkFile: File, val release: AndroidRelease) : UpdateUiState
    data class Failed(val message: String) : UpdateUiState
}

/**
 * "Check for updates" card for the home screen. Shows the installed version,
 * checks GitHub Releases, downloads + verifies the APK, then hands off to
 * the system installer. Errors are shown verbatim; no fake success states.
 */
@Composable
fun UpdateCard() {
    val context = LocalContext.current
    val updater = remember { HeliosUpdater(context) }
    val scope = rememberCoroutineScope()
    var state by remember { mutableStateOf<UpdateUiState>(UpdateUiState.Idle) }

    fun install(apkFile: File, release: AndroidRelease) {
        if (updater.canInstallPackages()) {
            updater.launchInstaller(apkFile)
            state = UpdateUiState.ReadyToInstall(apkFile, release)
        } else {
            state = UpdateUiState.NeedsInstallPermission(apkFile, release)
        }
    }

    Card(
        modifier = Modifier.fillMaxWidth(),
        colors = CardDefaults.cardColors(
            containerColor = Color.Black.copy(alpha = 0.55f),
            contentColor = MaterialTheme.colorScheme.onSurface,
        ),
        border = BorderStroke(1.dp, MaterialTheme.colorScheme.primary.copy(alpha = 0.3f)),
    ) {
        Column(Modifier.padding(16.dp)) {
            Text("App Updates", fontWeight = FontWeight.Bold)
            Spacer(Modifier.height(4.dp))
            Text(
                "Installed: v${updater.installedVersionName} (${updater.installedVersionCode})",
                color = MaterialTheme.colorScheme.onSurfaceVariant,
            )
            Spacer(Modifier.height(12.dp))

            when (val s = state) {
                UpdateUiState.Idle -> {
                    Button(
                        onClick = {
                            state = UpdateUiState.Checking
                            scope.launch {
                                state = when (val result = updater.checkForUpdate()) {
                                    is UpdateCheckResult.UpdateAvailable ->
                                        UpdateUiState.Available(result.release)
                                    is UpdateCheckResult.UpToDate -> UpdateUiState.UpToDate(
                                        "You're on the latest version" +
                                            (result.latest?.let { " (v${it.versionName}, ${it.versionCode})" } ?: "") +
                                            "."
                                    )
                                    is UpdateCheckResult.Failed -> UpdateUiState.Failed(result.message)
                                }
                            }
                        },
                        modifier = Modifier.fillMaxWidth(),
                    ) { Text("Check for Updates") }
                }

                UpdateUiState.Checking -> {
                    Text("Checking GitHub Releases…")
                    Spacer(Modifier.height(8.dp))
                    LinearProgressIndicator(
                        modifier = Modifier.fillMaxWidth(),
                        color = MaterialTheme.colorScheme.primary,
                        trackColor = MaterialTheme.colorScheme.surfaceVariant,
                    )
                }

                is UpdateUiState.UpToDate -> {
                    Text(s.message, color = MaterialTheme.colorScheme.primary)
                    Spacer(Modifier.height(12.dp))
                    OutlinedButton(onClick = { state = UpdateUiState.Idle }, modifier = Modifier.fillMaxWidth()) {
                        Text("Check Again")
                    }
                }

                is UpdateUiState.Available -> {
                    Text(
                        "Update available: v${s.release.versionName} (${s.release.versionCode})",
                        color = MaterialTheme.colorScheme.primary,
                        fontWeight = FontWeight.Bold,
                    )
                    Spacer(Modifier.height(12.dp))
                    Button(
                        onClick = {
                            state = UpdateUiState.Downloading(s.release, -1)
                            scope.launch {
                                when (val result = updater.downloadAndVerify(s.release) { percent ->
                                    state = UpdateUiState.Downloading(s.release, percent)
                                }) {
                                    is UpdateDownloadResult.ReadyToInstall ->
                                        install(result.apkFile, result.release)
                                    is UpdateDownloadResult.Failed ->
                                        state = UpdateUiState.Failed(result.message)
                                }
                            }
                        },
                        modifier = Modifier.fillMaxWidth(),
                    ) { Text("Download & Install") }
                }

                is UpdateUiState.Downloading -> {
                    Text(
                        if (s.percent in 0..100) "Downloading v${s.release.versionName}… ${s.percent}%"
                        else "Downloading v${s.release.versionName}…"
                    )
                    Spacer(Modifier.height(8.dp))
                    if (s.percent in 0..100) {
                        LinearProgressIndicator(
                            progress = { s.percent / 100f },
                            modifier = Modifier.fillMaxWidth(),
                            color = MaterialTheme.colorScheme.primary,
                            trackColor = MaterialTheme.colorScheme.surfaceVariant,
                        )
                    } else {
                        LinearProgressIndicator(
                            modifier = Modifier.fillMaxWidth(),
                            color = MaterialTheme.colorScheme.primary,
                            trackColor = MaterialTheme.colorScheme.surfaceVariant,
                        )
                    }
                }

                is UpdateUiState.NeedsInstallPermission -> {
                    Text(
                        "Download verified. Android needs your permission to let Helios-Ai Connect install updates.",
                        color = MaterialTheme.colorScheme.error,
                    )
                    Spacer(Modifier.height(12.dp))
                    Button(
                        onClick = { updater.openInstallPermissionSettings() },
                        modifier = Modifier.fillMaxWidth(),
                    ) { Text("Allow Installs") }
                    Spacer(Modifier.height(8.dp))
                    OutlinedButton(
                        onClick = { install(s.apkFile, s.release) },
                        modifier = Modifier.fillMaxWidth(),
                    ) { Text("I've Allowed It — Install") }
                }

                is UpdateUiState.ReadyToInstall -> {
                    Text(
                        "Installer opened for v${s.release.versionName}. Confirm the install in Android's prompt; your pairing and data are kept.",
                        color = MaterialTheme.colorScheme.primary,
                    )
                    Spacer(Modifier.height(12.dp))
                    OutlinedButton(
                        onClick = { install(s.apkFile, s.release) },
                        modifier = Modifier.fillMaxWidth(),
                    ) { Text("Open Installer Again") }
                }

                is UpdateUiState.Failed -> {
                    Text(s.message, color = MaterialTheme.colorScheme.error)
                    Spacer(Modifier.height(12.dp))
                    OutlinedButton(onClick = { state = UpdateUiState.Idle }, modifier = Modifier.fillMaxWidth()) {
                        Text("Try Again")
                    }
                }
            }
        }
    }
}
