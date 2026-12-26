package com.heliosai.connect.ui

import android.Manifest
import android.app.Activity
import android.app.role.RoleManager
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.provider.Settings
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.OutlinedTextFieldDefaults
import androidx.compose.material3.Switch
import androidx.compose.material3.SwitchDefaults
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalLifecycleOwner
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.core.content.ContextCompat
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import com.heliosai.connect.HeliosAiConnectForegroundService
import com.heliosai.connect.core.AgentStateStore
import com.heliosai.connect.core.ConnectionState
import com.heliosai.connect.sync.HeliosCallScreeningService
import com.heliosai.connect.sync.LocationSyncManager
import com.heliosai.connect.sync.SyncConsentStore
import com.heliosai.connect.sync.SyncEngine

/**
 * Consent-first controls for phone -> desktop sync.
 *
 * Every feature is off until the user flips its toggle here, and flipping
 * a toggle only records consent -- the matching Android permission/role
 * is then requested, and nothing is read or sent until BOTH are in place
 * (re-checked at event time in the receiver/service, not just here).
 * Status lines say plainly when something is on-but-blocked, queued, or
 * failed; "synced" is shown only after the desktop acknowledges.
 */
@Composable
fun SyncSettingsCard() {
    val context = LocalContext.current
    val consent = remember { SyncConsentStore(context) }
    var refreshTick by remember { mutableIntStateOf(0) }
    var localStatus by remember { mutableStateOf<String?>(null) }
    var blocklistText by remember { mutableStateOf(consent.callBlocklistRaw) }

    // Permission/role state can change in system Settings while we are
    // backgrounded; re-read it on every resume.
    val lifecycleOwner = LocalLifecycleOwner.current
    DisposableEffect(lifecycleOwner) {
        val observer = LifecycleEventObserver { _, event ->
            if (event == Lifecycle.Event.ON_RESUME) refreshTick++
        }
        lifecycleOwner.lifecycle.addObserver(observer)
        onDispose { lifecycleOwner.lifecycle.removeObserver(observer) }
    }

    @Suppress("UNUSED_EXPRESSION")
    refreshTick // read so recomposition re-checks permissions below
    val smsPermission = hasPermission(context, Manifest.permission.RECEIVE_SMS)
    val fineLocation = hasPermission(context, Manifest.permission.ACCESS_FINE_LOCATION)
    val coarseLocation = hasPermission(context, Manifest.permission.ACCESS_COARSE_LOCATION)
    val locationPermission = fineLocation || coarseLocation
    val screeningSupported = HeliosCallScreeningService.isSupported()
    val screeningRoleHeld = screeningSupported && isScreeningRoleHeld(context)

    val pendingCount by SyncEngine.pendingCount.collectAsState()
    val lastSynced by SyncEngine.lastSyncedText.collectAsState()
    val lastSyncError by SyncEngine.lastSyncError.collectAsState()
    val connectionState by AgentStateStore.connectionState.collectAsState()

    fun refreshService() {
        try {
            val intent = Intent(context, HeliosAiConnectForegroundService::class.java)
                .setAction(HeliosAiConnectForegroundService.ACTION_REFRESH_SYNC)
            ContextCompat.startForegroundService(context, intent)
        } catch (e: Exception) {
            localStatus = "Could not reach the Helios service: ${e.message ?: "unknown error"}"
        }
    }

    val smsPermissionLauncher = rememberLauncherForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { granted ->
        refreshTick++
        localStatus = if (granted) {
            "SMS permission granted. New incoming texts will sync to your PC."
        } else {
            "SMS permission denied. SMS sync stays off in practice: nothing is read or sent."
        }
    }
    val locationPermissionLauncher = rememberLauncherForActivityResult(
        ActivityResultContracts.RequestMultiplePermissions()
    ) { results ->
        refreshTick++
        val granted = results[Manifest.permission.ACCESS_FINE_LOCATION] == true ||
            results[Manifest.permission.ACCESS_COARSE_LOCATION] == true
        localStatus = if (granted) {
            "Location permission granted."
        } else {
            "Location permission denied. Location sync stays off in practice: nothing is sent."
        }
        refreshService()
    }
    val screeningRoleLauncher = rememberLauncherForActivityResult(
        ActivityResultContracts.StartActivityForResult()
    ) { result ->
        refreshTick++
        localStatus = if (result.resultCode == Activity.RESULT_OK) {
            "Call-screening role granted. Screening follows your toggle and blocklist below."
        } else {
            "Call-screening role not granted. Helios cannot screen calls; calls ring as usual."
        }
    }

    Card(
        modifier = Modifier.fillMaxWidth(),
        colors = CardDefaults.cardColors(
            containerColor = Color.Black.copy(alpha = 0.55f),
            contentColor = MaterialTheme.colorScheme.onSurface,
        ),
        border = androidx.compose.foundation.BorderStroke(
            1.dp, MaterialTheme.colorScheme.primary.copy(alpha = 0.3f)
        ),
    ) {
        Column(Modifier.padding(16.dp)) {
            Text("Phone sync to your PC", fontWeight = FontWeight.Bold)
            Spacer(Modifier.height(4.dp))
            Text(
                "Each feature below is off until you turn it on, and also needs " +
                    "its Android permission. Data goes only to your paired PC over " +
                    "your local network (the gateway connection is not encrypted, " +
                    "so keep it on a trusted Wi-Fi). Turning a toggle off stops " +
                    "that sync immediately.",
                style = MaterialTheme.typography.bodySmall,
            )
            Spacer(Modifier.height(8.dp))
            Text(
                when {
                    connectionState != ConnectionState.CONNECTED ->
                        "Not connected to your PC: sync items queue on the phone."
                    pendingCount > 0 ->
                        "$pendingCount sync item(s) waiting for your PC to confirm receipt."
                    else -> "Connected. Nothing waiting to sync."
                },
                style = MaterialTheme.typography.bodySmall,
            )
            lastSynced?.let {
                Text(it, style = MaterialTheme.typography.bodySmall)
            }
            lastSyncError?.let {
                Text(it, color = MaterialTheme.colorScheme.error, style = MaterialTheme.typography.bodySmall)
            }
            localStatus?.let {
                Text(it, style = MaterialTheme.typography.bodySmall)
            }

            Spacer(Modifier.height(16.dp))
            SyncToggleRow(
                title = "Sync incoming SMS",
                description = "Sends each new text's sender and message to your PC " +
                    "so Helios can show it there. Texts still arrive in your " +
                    "messaging app as normal. Unsent texts queue on this phone " +
                    "until your PC confirms receipt.",
                checked = consent.smsSyncEnabled,
                onCheckedChange = { enabled ->
                    consent.smsSyncEnabled = enabled
                    refreshTick++
                    if (enabled && !smsPermission) {
                        smsPermissionLauncher.launch(Manifest.permission.RECEIVE_SMS)
                    } else {
                        localStatus = if (enabled) {
                            "SMS sync on."
                        } else {
                            "SMS sync off. New texts will not be sent to your PC."
                        }
                    }
                },
            )
            if (consent.smsSyncEnabled && !smsPermission) {
                BlockedNote(
                    "On, but SMS permission is not granted, so nothing is being synced.",
                    onGrant = { smsPermissionLauncher.launch(Manifest.permission.RECEIVE_SMS) },
                    onOpenSettings = { openAppSettings(context) },
                )
            }

            Spacer(Modifier.height(16.dp))
            SyncToggleRow(
                title = "Sync location",
                description = "Sends this phone's location to your PC about once a " +
                    "minute while Helios is connected (only the latest fix is " +
                    "kept on the PC). No background-location permission is used; " +
                    "sync runs only while the Helios foreground service is up.",
                checked = consent.locationSyncEnabled,
                onCheckedChange = { enabled ->
                    consent.locationSyncEnabled = enabled
                    refreshTick++
                    if (enabled && !locationPermission) {
                        locationPermissionLauncher.launch(
                            arrayOf(
                                Manifest.permission.ACCESS_FINE_LOCATION,
                                Manifest.permission.ACCESS_COARSE_LOCATION,
                            )
                        )
                    } else {
                        localStatus = if (enabled) "Location sync on." else "Location sync off."
                        refreshService()
                    }
                },
            )
            if (consent.locationSyncEnabled && !locationPermission) {
                BlockedNote(
                    "On, but location permission is not granted, so nothing is being synced.",
                    onGrant = {
                        locationPermissionLauncher.launch(
                            arrayOf(
                                Manifest.permission.ACCESS_FINE_LOCATION,
                                Manifest.permission.ACCESS_COARSE_LOCATION,
                            )
                        )
                    },
                    onOpenSettings = { openAppSettings(context) },
                )
            }
            if (consent.locationSyncEnabled && locationPermission) {
                Text(
                    if (fineLocation) "Precise location permission granted."
                    else "Approximate location only: your PC gets a fuzzed position.",
                    style = MaterialTheme.typography.bodySmall,
                )
                Spacer(Modifier.height(8.dp))
                OutlinedButton(
                    onClick = { localStatus = LocationSyncManager(context).sendNow() },
                    modifier = Modifier.fillMaxWidth(),
                ) { Text("Send location now") }
            }

            Spacer(Modifier.height(16.dp))
            Text("Call screening", fontWeight = FontWeight.Bold)
            Spacer(Modifier.height(4.dp))
            if (!screeningSupported) {
                Text(
                    "Call screening needs Android 10 or newer. On this phone, " +
                        "call screening stays desktop-side; the Android companion " +
                        "does not screen calls.",
                    style = MaterialTheme.typography.bodySmall,
                )
            } else {
                Text(
                    "Helios can reject calls from numbers on your blocklist. " +
                        "Every other call, including unknown/withheld numbers, " +
                        "rings as usual. This needs Android's call-screening " +
                        "role; it does not give Helios your call audio.",
                    style = MaterialTheme.typography.bodySmall,
                )
                Spacer(Modifier.height(8.dp))
                if (!screeningRoleHeld) {
                    Button(
                        onClick = {
                            val intent = screeningRoleIntent(context)
                            if (intent != null) {
                                screeningRoleLauncher.launch(intent)
                            } else {
                                localStatus = "Call-screening role is unavailable on this device."
                            }
                        },
                        modifier = Modifier.fillMaxWidth(),
                    ) { Text("Allow Helios to screen calls") }
                    Spacer(Modifier.height(8.dp))
                } else {
                    Text(
                        "Call-screening role granted. To revoke it, use Android " +
                            "Settings > Apps > Default apps > Caller ID & spam app.",
                        style = MaterialTheme.typography.bodySmall,
                    )
                    Spacer(Modifier.height(8.dp))
                }
                SyncToggleRow(
                    title = "Block calls from my blocklist",
                    description = "Only numbers you list below are rejected. " +
                        "With this off, Helios allows every call even while it " +
                        "holds the screening role.",
                    checked = consent.callScreeningEnabled,
                    onCheckedChange = { enabled ->
                        consent.callScreeningEnabled = enabled
                        refreshTick++
                        localStatus = when {
                            enabled && !screeningRoleHeld ->
                                "Screening is on, but the call-screening role is not " +
                                    "granted yet, so no calls will be blocked."
                            enabled -> "Call screening on for your blocklist."
                            else -> "Call screening off. All calls ring as usual."
                        }
                    },
                )
                Spacer(Modifier.height(8.dp))
                OutlinedTextField(
                    value = blocklistText,
                    onValueChange = { blocklistText = it },
                    label = { Text("Blocked numbers (comma separated)") },
                    modifier = Modifier.fillMaxWidth(),
                    colors = OutlinedTextFieldDefaults.colors(
                        focusedBorderColor = MaterialTheme.colorScheme.primary,
                        unfocusedBorderColor = MaterialTheme.colorScheme.outline,
                        focusedLabelColor = MaterialTheme.colorScheme.primary,
                        unfocusedLabelColor = MaterialTheme.colorScheme.onSurfaceVariant,
                        cursorColor = MaterialTheme.colorScheme.primary,
                        focusedTextColor = MaterialTheme.colorScheme.onSurface,
                        unfocusedTextColor = MaterialTheme.colorScheme.onSurface,
                    ),
                )
                Spacer(Modifier.height(8.dp))
                OutlinedButton(
                    onClick = {
                        consent.callBlocklistRaw = blocklistText
                        val count = consent.blocklist().size
                        localStatus = if (count == 0) {
                            "Blocklist saved, but no usable numbers were found " +
                                "(need at least 7 digits each), so nothing will be blocked."
                        } else {
                            "Blocklist saved: $count number(s)."
                        }
                        refreshTick++
                    },
                    modifier = Modifier.fillMaxWidth(),
                ) { Text("Save blocklist") }
                Spacer(Modifier.height(8.dp))
                SyncToggleRow(
                    title = "Report screened calls to PC",
                    description = "Sends each screened call's number and whether " +
                        "it was allowed or blocked to your PC. Separate from " +
                        "screening itself; off means numbers never leave the phone.",
                    checked = consent.callReportEnabled,
                    onCheckedChange = { enabled ->
                        consent.callReportEnabled = enabled
                        refreshTick++
                        localStatus = if (enabled) {
                            "Screened-call reporting on."
                        } else {
                            "Screened-call reporting off."
                        }
                    },
                )
            }
        }
    }
}

@Composable
private fun SyncToggleRow(
    title: String,
    description: String,
    checked: Boolean,
    onCheckedChange: (Boolean) -> Unit,
) {
    Row(
        modifier = Modifier.fillMaxWidth(),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        Column(Modifier.weight(1f)) {
            Text(title, fontWeight = FontWeight.Bold)
            Text(description, style = MaterialTheme.typography.bodySmall)
        }
        Switch(
            checked = checked,
            onCheckedChange = onCheckedChange,
            colors = SwitchDefaults.colors(
                checkedThumbColor = MaterialTheme.colorScheme.onPrimary,
                checkedTrackColor = MaterialTheme.colorScheme.primary,
                checkedBorderColor = MaterialTheme.colorScheme.primary,
                uncheckedThumbColor = MaterialTheme.colorScheme.onSurfaceVariant,
                uncheckedTrackColor = MaterialTheme.colorScheme.surfaceVariant,
                uncheckedBorderColor = MaterialTheme.colorScheme.outline,
            ),
        )
    }
}

@Composable
private fun BlockedNote(text: String, onGrant: () -> Unit, onOpenSettings: () -> Unit) {
    Spacer(Modifier.height(4.dp))
    Text(text, color = MaterialTheme.colorScheme.error, style = MaterialTheme.typography.bodySmall)
    Spacer(Modifier.height(8.dp))
    Row(Modifier.fillMaxWidth()) {
        Button(onClick = onGrant, modifier = Modifier.weight(1f)) { Text("Grant permission") }
        Spacer(Modifier.padding(horizontal = 4.dp))
        OutlinedButton(onClick = onOpenSettings, modifier = Modifier.weight(1f)) {
            Text("App settings")
        }
    }
}

private fun hasPermission(context: Context, permission: String): Boolean =
    ContextCompat.checkSelfPermission(context, permission) == PackageManager.PERMISSION_GRANTED

private fun isScreeningRoleHeld(context: Context): Boolean {
    if (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q) return false
    val roleManager = context.getSystemService(RoleManager::class.java) ?: return false
    return roleManager.isRoleAvailable(RoleManager.ROLE_CALL_SCREENING) &&
        roleManager.isRoleHeld(RoleManager.ROLE_CALL_SCREENING)
}

private fun screeningRoleIntent(context: Context): Intent? {
    if (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q) return null
    val roleManager = context.getSystemService(RoleManager::class.java) ?: return null
    if (!roleManager.isRoleAvailable(RoleManager.ROLE_CALL_SCREENING)) return null
    if (roleManager.isRoleHeld(RoleManager.ROLE_CALL_SCREENING)) return null
    return roleManager.createRequestRoleIntent(RoleManager.ROLE_CALL_SCREENING)
}

private fun openAppSettings(context: Context) {
    val intent = Intent(
        Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
        Uri.fromParts("package", context.packageName, null),
    ).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
    context.startActivity(intent)
}
