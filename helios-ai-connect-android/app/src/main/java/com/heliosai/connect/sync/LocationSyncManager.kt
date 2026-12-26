package com.heliosai.connect.sync

import android.Manifest
import android.content.Context
import android.content.pm.PackageManager
import android.location.Location
import android.location.LocationListener
import android.location.LocationManager
import android.os.Build
import android.os.Bundle
import android.os.Looper
import androidx.core.content.ContextCompat
import com.heliosai.connect.core.AgentStateStore

/**
 * Foreground-only location sync.
 *
 * No ACCESS_BACKGROUND_LOCATION is requested, ever. Updates run only
 * while the Helios foreground service is up (with the location FGS type,
 * see HeliosAiConnectForegroundService), the user's location opt-in is
 * on, and fine/coarse permission is currently granted -- all re-checked
 * on every fix, so revoking either stops sync at the next fix.
 *
 * Uses the platform LocationManager (no Play Services dependency, works
 * on de-Googled phones). Coarse-only grants still work: providers just
 * return fuzzed fixes, which is exactly what the user consented to.
 */
class LocationSyncManager(context: Context) : LocationListener {

    private val appContext = context.applicationContext
    private val locationManager =
        appContext.getSystemService(Context.LOCATION_SERVICE) as? LocationManager
    @Volatile private var running = false

    fun hasPermission(): Boolean =
        ContextCompat.checkSelfPermission(appContext, Manifest.permission.ACCESS_FINE_LOCATION) ==
            PackageManager.PERMISSION_GRANTED ||
            ContextCompat.checkSelfPermission(appContext, Manifest.permission.ACCESS_COARSE_LOCATION) ==
            PackageManager.PERMISSION_GRANTED

    /** True when the user opted in AND permission is granted right now. */
    fun isAllowed(): Boolean =
        SyncConsentStore(appContext).locationSyncEnabled && hasPermission()

    /**
     * Start periodic updates if allowed. Returns a human-readable status
     * for the UI; never claims success it did not get.
     */
    fun start(): String {
        if (running) return "Location sync already running."
        if (!SyncConsentStore(appContext).locationSyncEnabled) {
            return "Location sync is off."
        }
        if (!hasPermission()) {
            return "Location sync is on but location permission is not granted."
        }
        val manager = locationManager ?: return "Location service unavailable on this device."
        val providers = listOf(LocationManager.GPS_PROVIDER, LocationManager.NETWORK_PROVIDER)
            .filter { provider ->
                try {
                    manager.isProviderEnabled(provider)
                } catch (_: Exception) {
                    false
                }
            }
        if (providers.isEmpty()) {
            return "No location provider is enabled (turn on device Location)."
        }
        return try {
            providers.forEach { provider ->
                manager.requestLocationUpdates(
                    provider,
                    MIN_INTERVAL_MS,
                    MIN_DISTANCE_M,
                    this,
                    Looper.getMainLooper(),
                )
            }
            running = true
            // Seed with the last known fix so the desktop is not empty
            // until the first fresh fix arrives.
            providers.firstNotNullOfOrNull { provider ->
                try {
                    manager.getLastKnownLocation(provider)
                } catch (_: SecurityException) {
                    null
                }
            }?.let { onLocationChanged(it) }
            "Location sync running (${providers.joinToString()})."
        } catch (e: SecurityException) {
            running = false
            "Location permission was revoked; location sync stopped."
        } catch (e: Exception) {
            running = false
            "Location sync failed to start: ${e.message ?: "unknown error"}"
        }
    }

    fun stop() {
        if (!running) return
        running = false
        try {
            locationManager?.removeUpdates(this)
        } catch (_: Exception) {
            // Already unregistered; stopping must not crash the service.
        }
    }

    fun isRunning(): Boolean = running

    /** One-shot fix for the "Send location now" button. */
    fun sendNow(): String {
        if (!SyncConsentStore(appContext).locationSyncEnabled) {
            return "Turn on location sync first."
        }
        if (!hasPermission()) {
            return "Location permission is not granted."
        }
        val manager = locationManager ?: return "Location service unavailable on this device."
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            val provider = listOf(LocationManager.GPS_PROVIDER, LocationManager.NETWORK_PROVIDER)
                .firstOrNull { p ->
                    try {
                        manager.isProviderEnabled(p)
                    } catch (_: Exception) {
                        false
                    }
                } ?: return "No location provider is enabled (turn on device Location)."
            return try {
                manager.getCurrentLocation(provider, null, appContext.mainExecutor) { location ->
                    if (location != null) {
                        onLocationChanged(location)
                    } else {
                        AgentStateStore.setError("Could not get a location fix.")
                    }
                }
                "Requesting a location fix..."
            } catch (e: SecurityException) {
                "Location permission was revoked; fix not sent."
            }
        }
        val last = listOf(LocationManager.GPS_PROVIDER, LocationManager.NETWORK_PROVIDER)
            .firstNotNullOfOrNull { provider ->
                try {
                    manager.getLastKnownLocation(provider)
                } catch (_: SecurityException) {
                    null
                }
            } ?: return "No location fix available yet."
        onLocationChanged(last)
        return "Location queued for desktop sync (pending desktop ack)."
    }

    override fun onLocationChanged(location: Location) {
        // Re-check consent + permission on every fix: either one being
        // revoked stops sync immediately, mid-stream.
        if (!isAllowed()) {
            stop()
            AgentStateStore.addLog("Location sync stopped: consent or permission no longer granted.")
            return
        }
        if (!SyncLogic.isValidCoordinate(location.latitude, location.longitude)) return
        SyncEngine.init(appContext)
        SyncEngine.enqueueLocation(
            latitude = location.latitude,
            longitude = location.longitude,
            accuracyM = if (location.hasAccuracy()) location.accuracy else null,
            provider = location.provider,
            capturedAtMs = location.time,
        )
    }

    @Deprecated("Required on older APIs; provider state is checked at start()")
    override fun onProviderEnabled(provider: String) = Unit

    @Deprecated("Required on older APIs; provider state is checked at start()")
    override fun onProviderDisabled(provider: String) {
        AgentStateStore.addLog("Location provider disabled: $provider")
    }

    @Deprecated("Required on older APIs")
    override fun onStatusChanged(provider: String?, status: Int, extras: Bundle?) = Unit

    companion object {
        private const val MIN_INTERVAL_MS = 60_000L
        private const val MIN_DISTANCE_M = 25f
    }
}
