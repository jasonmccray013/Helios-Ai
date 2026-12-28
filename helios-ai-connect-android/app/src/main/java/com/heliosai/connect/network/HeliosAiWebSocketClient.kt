package com.heliosai.connect.network

import android.Manifest
import android.content.Context
import android.content.pm.PackageManager
import android.os.SystemClock
import com.heliosai.connect.commands.DeviceCommandHandler
import com.heliosai.connect.core.AgentStateStore
import com.heliosai.connect.core.HeliosAiProtocol
import com.heliosai.connect.core.ChatMessage
import com.heliosai.connect.core.CommandResult
import com.heliosai.connect.core.ConnectionState
import com.heliosai.connect.core.DeviceCredential
import com.heliosai.connect.core.DeviceSnapshot
import com.heliosai.connect.core.GatewayEndpoint
import com.heliosai.connect.core.PairingOffer
import androidx.core.content.ContextCompat
import com.heliosai.connect.pairing.PairingStorage
import com.heliosai.connect.sync.SyncConsentStore
import com.heliosai.connect.sync.SyncEngine
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import org.json.JSONArray
import org.json.JSONObject
import java.util.concurrent.TimeUnit
import kotlin.math.min

class HeliosAiWebSocketClient(
    private val context: Context,
    private val storage: PairingStorage,
    private val commandHandler: DeviceCommandHandler,
) {
    private val client = OkHttpClient.Builder()
        .retryOnConnectionFailure(true)
        .pingInterval(30, TimeUnit.SECONDS)
        .build()

    private var socket: WebSocket? = null
    private var currentEndpoint: GatewayEndpoint? = null
    private var currentOffer: PairingOffer? = null
    private var currentCredential: DeviceCredential? = null
    private var manualDisconnect = false
    @Volatile private var authenticated = false
    private var reconnectAttempt = 0
    private var lastConnectUptime = 0L

    fun connect(endpoint: GatewayEndpoint, credential: DeviceCredential? = storage.loadCredential(), offer: PairingOffer? = null) {
        if (socket != null && currentEndpoint == endpoint && authenticated) {
            currentCredential = credential ?: currentCredential
            currentOffer = offer ?: currentOffer
            AgentStateStore.setGateway(endpoint)
            return
        }
        // Not authenticated yet (e.g. retry, or a pairing code was just
        // entered): fall through and reconnect so HELLO/PAIR_REQUEST is
        // actually re-sent instead of silently keeping the old socket.
        authenticated = false
        currentEndpoint = endpoint
        currentCredential = credential
        currentOffer = offer
        manualDisconnect = false
        reconnectAttempt = 0
        lastConnectUptime = SystemClock.elapsedRealtime()
        AgentStateStore.setGateway(endpoint)
        AgentStateStore.setConnectionState(ConnectionState.CONNECTING)
        AgentStateStore.setStatus("Connecting to ${endpoint.name}")

        socket?.close(1000, "Reconnecting")
        socket = client.newWebSocket(
            Request.Builder().url("ws://${endpoint.host}:${endpoint.port}/ws").build(),
            HeliosAiSocketListener(),
        )
    }

    fun disconnect() {
        authenticated = false
        onUnauthenticated()
        manualDisconnect = true
        socket?.close(1000, "Disconnected by user")
        socket = null
        AgentStateStore.setConnectionState(ConnectionState.DISCONNECTED)
        AgentStateStore.setStatus("Disconnected")
    }

    private fun reconnectLater() {
        if (manualDisconnect) return
        val endpoint = currentEndpoint ?: return
        reconnectAttempt += 1
        AgentStateStore.setConnectionState(ConnectionState.RECONNECTING)
        val delayMs = min(30_000L, 1_000L * (1 shl min(reconnectAttempt, 5)))
        AgentStateStore.setStatus("Reconnecting in ${delayMs / 1000}s")
        Thread {
            try {
                Thread.sleep(delayMs)
            } catch (_: InterruptedException) {
                return@Thread
            }
            if (!manualDisconnect && currentEndpoint == endpoint) {
                connect(endpoint, currentCredential, currentOffer)
            }
        }.start()
    }

    private fun send(json: JSONObject) {
        socket?.send(json.toString())
    }

    private fun hasPermission(permission: String): Boolean =
        ContextCompat.checkSelfPermission(context, permission) == PackageManager.PERMISSION_GRANTED

    /**
     * SyncEngine sender. Returns false unless authenticated with a live
     * socket, so queued items stay visibly pending instead of vanishing
     * into a dead connection. True means handed to the socket only --
     * SyncEngine still waits for the desktop SYNC_ACK.
     */
    private fun sendSync(type: String, requestId: String, payload: JSONObject): Boolean {
        val activeSocket = socket ?: return false
        if (!authenticated) return false
        return activeSocket.send(
            HeliosAiProtocol.envelope(type, payload, requestId = requestId).toString()
        )
    }

    private fun onAuthenticated() {
        SyncEngine.init(context)
        SyncEngine.setSender { type, requestId, payload -> sendSync(type, requestId, payload) }
    }

    private fun onUnauthenticated() {
        SyncEngine.setSender(null)
    }

    private fun batterySnapshot(): Pair<Int, Boolean> {
        val battery = commandHandler.handle("get_battery", emptyMap()).data
        val percentage = (battery["percentage"] as? Int) ?: -1
        val charging = (battery["charging"] as? Boolean) ?: false
        return percentage to charging
    }

    private fun buildSnapshot(): DeviceSnapshot {
        val credential = currentCredential
        val (percentage, charging) = batterySnapshot()
        return DeviceSnapshot(
            deviceId = credential?.deviceId,
            deviceName = credential?.deviceName ?: android.os.Build.MODEL ?: "Android",
            androidVersion = android.os.Build.VERSION.RELEASE ?: "Unknown",
            agentVersion = "1.0.0",
            batteryPercentage = percentage,
            charging = charging,
            wifiEnabled = true,
            capabilities = buildList {
                addAll(
                    listOf(
                        "device_info",
                        "battery",
                        "flashlight",
                        "volume",
                        "media",
                        "launch_app",
                        "apps",
                        "open_url",
                        "wifi_state",
                    )
                )
                // Sync capabilities are advertised only while the user has
                // opted in AND the matching permission is granted.
                val consent = SyncConsentStore(context)
                if (consent.smsSyncEnabled && hasPermission(Manifest.permission.RECEIVE_SMS)) {
                    add("sms_sync")
                }
                if (consent.locationSyncEnabled &&
                    (hasPermission(Manifest.permission.ACCESS_FINE_LOCATION) ||
                        hasPermission(Manifest.permission.ACCESS_COARSE_LOCATION))
                ) {
                    add("location_sync")
                }
                if (consent.callScreeningEnabled) {
                    add("call_screening")
                }
            },
            permissions = buildList {
                if (hasPermission(Manifest.permission.RECEIVE_SMS)) add("receive_sms")
                if (hasPermission(Manifest.permission.ACCESS_FINE_LOCATION)) add("fine_location")
                if (hasPermission(Manifest.permission.ACCESS_COARSE_LOCATION)) add("coarse_location")
            },
        )
    }

    private fun sendHello() {
        send(HeliosAiProtocol.hello(buildSnapshot()))
        AgentStateStore.setStatus("Awaiting approval")
    }

    private fun sendPairRequest() {
        val offer = currentOffer ?: run {
            sendHello()
            return
        }
        val snapshot = buildSnapshot().toJson()
            .put("pairing_token", offer.pairingToken)
            .put("pairing_code", offer.pairingCode)
        send(HeliosAiProtocol.envelope(HeliosAiProtocol.PAIR_REQUEST, snapshot))
        AgentStateStore.setStatus("Pairing request sent")
    }

    private fun sendAuthenticate() {
        val credential = currentCredential ?: storage.loadCredential()
        if (credential == null) {
            sendHello()
            return
        }
        currentCredential = credential
        send(HeliosAiProtocol.authenticate(credential))
        AgentStateStore.setStatus("Authenticating")
    }

    private fun handleCommandMessage(root: JSONObject) {
        val requestId = root.optString("request_id")
        if (requestId.isBlank()) {
            AgentStateStore.addLog("Dropped EXECUTE without request_id")
            return
        }
        val result = if (!authenticated) {
            // Never run device commands before pairing/authentication completes.
            CommandResult(false, errorCode = "UNAUTHENTICATED",
                error = "EXECUTE received before authentication")
        } else try {
            val payload = root.optJSONObject("payload") ?: JSONObject()
            val action = payload.optString("action")
            val params = payload.optJSONObject("parameters") ?: JSONObject()
            val parameterMap = buildMap<String, Any?> {
                params.keys().forEach { key -> put(key, params.opt(key)) }
            }
            commandHandler.handle(action, parameterMap)
        } catch (e: Exception) {
            CommandResult(false, errorCode = "INTERNAL", error = e.message ?: "Command failed")
        }
        val response = HeliosAiProtocol.envelope(
            HeliosAiProtocol.RESULT,
            result.toJson(),
            requestId = requestId,
        )
        send(response)
    }

    private fun handlePairApproved(root: JSONObject) {
        val payload = root.optJSONObject("payload") ?: JSONObject()
        val device = payload.optJSONObject("device") ?: JSONObject()
        val secret = payload.optString("device_secret")
        val deviceId = device.optString("device_id")
        val deviceName = device.optString("name", android.os.Build.MODEL ?: "Android")
        val credential = DeviceCredential(
            deviceId = deviceId,
            deviceSecret = secret,
            deviceName = deviceName,
            gatewayHost = currentEndpoint?.host.orEmpty(),
            gatewayPort = currentEndpoint?.port ?: 8765,
        )
        if (deviceId.isBlank() || secret.isBlank()) {
            AgentStateStore.setError("Pairing response missing device credentials")
            return
        }
        storage.saveCredential(credential)
        currentCredential = credential
        // Server already registered this socket as authenticated before
        // sending PAIR_APPROVED; re-authenticating would replace the
        // connection state and can orphan in-flight command futures.
        authenticated = true
        onAuthenticated()
        AgentStateStore.setCredential(credential)
        AgentStateStore.setConnectionState(ConnectionState.CONNECTED)
        AgentStateStore.setStatus("Connected")
    }

    private inner class HeliosAiSocketListener : WebSocketListener() {
        override fun onOpen(webSocket: WebSocket, response: okhttp3.Response) {
            authenticated = false
            socket = webSocket
            reconnectAttempt = 0
            AgentStateStore.setConnectionState(ConnectionState.CONNECTING)
            if (currentCredential != null || storage.loadCredential() != null) {
                sendAuthenticate()
            } else if (currentOffer != null) {
                sendPairRequest()
            } else {
                sendHello()
            }
        }

        override fun onMessage(webSocket: WebSocket, text: String) {
            if (webSocket !== socket) return
            runCatching {
                val root = JSONObject(text)
                val type = root.optString("type")
                when (type) {
                    HeliosAiProtocol.PAIR_REQUEST -> {
                        AgentStateStore.setStatus("Waiting for approval")
                    }
                    HeliosAiProtocol.PAIR_APPROVED -> handlePairApproved(root)
                    HeliosAiProtocol.DEVICE_ONLINE -> {
                        val onlineId = root.optJSONObject("payload")
                            ?.optJSONObject("device")?.optString("device_id").orEmpty()
                        val expectedId = currentCredential?.deviceId
                        if (onlineId.isNotBlank() && (expectedId == null || onlineId == expectedId)) {
                            authenticated = true
                            onAuthenticated()
                            AgentStateStore.setConnectionState(ConnectionState.CONNECTED)
                            AgentStateStore.setStatus("Connected")
                        }
                    }
                    HeliosAiProtocol.CAPABILITIES -> {
                        AgentStateStore.addLog("Capabilities synced")
                    }
                    HeliosAiProtocol.EXECUTE -> handleCommandMessage(root)
                    HeliosAiProtocol.SYNC_ACK -> {
                        SyncEngine.onAck(root.optString("request_id"))
                    }
                    HeliosAiProtocol.PING -> {
                        send(HeliosAiProtocol.envelope(HeliosAiProtocol.PONG, JSONObject().put("status", "ok"), requestId = root.optString("request_id")))
                    }
                    HeliosAiProtocol.ERROR -> {
                        val payload = root.optJSONObject("payload")
                        if (payload?.has("pending_id") == true) {
                            // Credential-less HELLO queued for admin approval:
                            // waiting, not an error.
                            AgentStateStore.setStatus("Waiting for approval on PC")
                        } else {
                            if (payload?.optString("error") == "Authentication failed.") {
                                authenticated = false
                                onUnauthenticated()
                            }
                            val errorRequestId = root.optString("request_id")
                            if (SyncEngine.isPending(errorRequestId)) {
                                // Desktop rejected a queued sync item: drop
                                // it and surface why (no silent retry loop).
                                SyncEngine.onRejected(
                                    errorRequestId,
                                    payload?.optString("error").orEmpty()
                                        .ifBlank { "unknown error" },
                                )
                            } else {
                                AgentStateStore.setError(payload?.optString("error"))
                            }
                        }
                    }
                    HeliosAiProtocol.CHAT_MESSAGE -> {
                        val payload = root.optJSONObject("payload") ?: return
                        val role = payload.optString("role", "system")
                        val text = payload.optString("text", "")
                        val msgId = root.optString("request_id")
                        val timestamp = System.currentTimeMillis()
                        val msg = ChatMessage(msgId, role, text, timestamp, "Sent")
                        AgentStateStore.addChatMessage(msg)
                    }
                }
            }.onFailure {
                AgentStateStore.setError(it.message)
            }
        }

        override fun onMessage(webSocket: WebSocket, bytes: ByteString) {
            onMessage(webSocket, bytes.utf8())
        }

        override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
            if (webSocket !== socket) return
            authenticated = false
            onUnauthenticated()
            socket = null
            AgentStateStore.addLog("Socket closed: $code $reason")
            AgentStateStore.setConnectionState(ConnectionState.DISCONNECTED)
            AgentStateStore.setStatus("Disconnected")
            reconnectLater()
        }

        override fun onFailure(webSocket: WebSocket, t: Throwable, response: okhttp3.Response?) {
            if (webSocket !== socket) return
            authenticated = false
            onUnauthenticated()
            socket = null
            AgentStateStore.addLog("Socket failure: ${t.message}")
            AgentStateStore.setConnectionState(ConnectionState.DISCONNECTED)
            AgentStateStore.setStatus("Connection failed")
            reconnectLater()
        }
    }

    fun sendChatMessage(text: String) {
        val payload = HeliosAiProtocol.chatMessage(text)
        val msgId = payload.getString("request_id")
        val timestamp = System.currentTimeMillis()
        val pending = ChatMessage(msgId, "user", text, timestamp, "Sending...")
        AgentStateStore.addChatMessage(pending)
        send(payload)
        val sent = pending.copy(status = "Sent")
        AgentStateStore.addChatMessage(sent)
    }
}
