package com.heliosai.connect

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import androidx.core.app.NotificationCompat
import com.heliosai.connect.commands.DeviceCommandHandler
import com.heliosai.connect.core.AgentStateStore
import com.heliosai.connect.core.ConnectionState
import com.heliosai.connect.network.HeliosAiWebSocketClient
import com.heliosai.connect.pairing.PairingStorage
import com.heliosai.connect.sync.LocationSyncManager
import com.heliosai.connect.sync.SyncEngine
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.launch
import kotlinx.coroutines.flow.collect

class HeliosAiConnectForegroundService : Service() {
    private val scope = CoroutineScope(Job() + Dispatchers.IO)
    private lateinit var storage: PairingStorage
    private lateinit var client: HeliosAiWebSocketClient
    private lateinit var locationSync: LocationSyncManager
    private var started = false

    override fun onCreate() {
        super.onCreate()
        storage = PairingStorage(this)
        client = HeliosAiWebSocketClient(this, storage, DeviceCommandHandler(this))
        locationSync = LocationSyncManager(this)
        SyncEngine.init(this)
        createNotificationChannel()
        if (!enterForeground()) {
            stopSelf()
            return
        }
        refreshLocationSync()
        scope.launch {
            AgentStateStore.connectionState.collect {
                updateNotification()
            }
        }
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_STOP -> {
                client.disconnect()
                stopForeground(STOP_FOREGROUND_REMOVE)
                stopSelf()
                return START_NOT_STICKY
            }
            ACTION_SEND_CHAT -> {
                val text = intent.getStringExtra(EXTRA_CHAT_TEXT)
                if (!text.isNullOrBlank()) {
                    client.sendChatMessage(text)
                }
                return START_STICKY
            }
            ACTION_REFRESH_SYNC -> {
                // Consent/permission changed in the UI: re-evaluate the
                // foreground-service type and location updates now.
                enterForeground()
                refreshLocationSync()
                connectIfPossible()
                return START_STICKY
            }
        }
        connectIfPossible()
        return START_STICKY
    }

    /**
     * Foreground with dataSync always, plus the location type only while
     * location sync is opted in AND permission is granted. Android 14+
     * rejects startForeground with the location type when its permission
     * prerequisite is missing, so the type must follow consent state --
     * never declare-and-hope. Falls back to dataSync-only (and says so)
     * if the platform still refuses.
     */
    private fun enterForeground(): Boolean {
        val notification = buildNotification("Helios-Ai Connect", "Starting connection")
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q) {
            return try {
                startForeground(NOTIFICATION_ID, notification)
                true
            } catch (t: Throwable) {
                false
            }
        }
        var type = ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC
        if (::locationSync.isInitialized && locationSync.isAllowed()) {
            type = type or ServiceInfo.FOREGROUND_SERVICE_TYPE_LOCATION
        }
        return try {
            startForeground(NOTIFICATION_ID, notification, type)
            true
        } catch (security: SecurityException) {
            AgentStateStore.addLog(
                "Foreground service location type refused (${security.message}); " +
                    "continuing data-sync only, location sync will not run in background."
            )
            try {
                startForeground(
                    NOTIFICATION_ID,
                    notification,
                    ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC,
                )
                true
            } catch (t: Throwable) {
                false
            }
        } catch (t: Throwable) {
            false
        }
    }

    private fun refreshLocationSync() {
        if (!::locationSync.isInitialized) return
        if (locationSync.isAllowed()) {
            val status = locationSync.start()
            AgentStateStore.addLog(status)
            if (!locationSync.isRunning()) {
                AgentStateStore.setError(status)
            }
        } else {
            locationSync.stop()
        }
    }

    private fun connectIfPossible() {
        val endpoint = AgentStateStore.gateway.value ?: return
        val credential = storage.loadCredential()
        val offer = AgentStateStore.pairingOffer.value ?: storage.loadGatewayHint()
        if (!started) {
            started = true
        }
        client.connect(endpoint, credential, offer)
        AgentStateStore.setConnectionState(ConnectionState.CONNECTING)
    }

    private fun updateNotification() {
        val state = AgentStateStore.connectionState.value
        val text = when (state) {
            ConnectionState.CONNECTED -> "Connected to Helios-Ai"
            ConnectionState.CONNECTING -> "Connecting to Helios-Ai"
            ConnectionState.RECONNECTING -> "Reconnecting"
            ConnectionState.DISCONNECTED -> "Disconnected"
        }
        val manager = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        manager.notify(NOTIFICATION_ID, buildNotification("Helios-Ai Connect", text))
    }

    private fun buildNotification(title: String, text: String): Notification {
        return NotificationCompat.Builder(this, CHANNEL_ID)
            .setSmallIcon(R.drawable.ic_heliosai_launcher)
            .setContentTitle(title)
            .setContentText(text)
            .setOngoing(true)
            .setPriority(NotificationCompat.PRIORITY_LOW)
            .build()
    }

    private fun createNotificationChannel() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O) return
        val channel = NotificationChannel(CHANNEL_ID, "Helios-Ai Connect", NotificationManager.IMPORTANCE_LOW)
        val manager = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        manager.createNotificationChannel(channel)
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onDestroy() {
        if (::locationSync.isInitialized) locationSync.stop()
        SyncEngine.setSender(null)
        client.disconnect()
        super.onDestroy()
    }

    companion object {
        const val ACTION_STOP = "com.heliosai.connect.action.STOP"
        const val ACTION_SEND_CHAT = "com.heliosai.connect.action.SEND_CHAT"
        const val ACTION_REFRESH_SYNC = "com.heliosai.connect.action.REFRESH_SYNC"
        const val EXTRA_CHAT_TEXT = "com.heliosai.connect.extra.CHAT_TEXT"
        private const val CHANNEL_ID = "heliosai_connect"
        private const val NOTIFICATION_ID = 4201
    }
}
