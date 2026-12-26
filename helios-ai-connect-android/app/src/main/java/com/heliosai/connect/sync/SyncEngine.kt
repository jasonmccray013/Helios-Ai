package com.heliosai.connect.sync

import android.content.Context
import com.heliosai.connect.core.AgentStateStore
import com.heliosai.connect.core.HeliosAiProtocol
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.time.Instant
import java.util.UUID

/**
 * Outbox + delivery tracking for phone -> desktop sync.
 *
 * Honesty rules:
 * - An item counts as synced only when the desktop's SYNC_ACK for its
 *   request_id comes back. Sending into a socket is not success.
 * - SMS / screened-call items persist in an app-private outbox file until
 *   acked, so a disconnected gateway delays them instead of losing them.
 *   (allowBackup=false; the file is deleted entry-by-entry on ack.)
 * - Location items are transient and latest-only: a stale queued fix is
 *   worthless, so a new fix replaces any un-acked older one.
 * - A desktop ERROR for a queued item drops it and surfaces the error in
 *   the UI instead of retrying a poison message forever.
 * - Nothing is enqueued unless the caller already verified consent +
 *   permission; this engine never reads SMS/location/calls itself.
 */
object SyncEngine {

    data class PendingItem(
        val requestId: String,
        val type: String,
        val payload: JSONObject,
        val persisted: Boolean,
    )

    /** Returns true only if the frame was handed to an authenticated socket. */
    fun interface Sender {
        fun send(type: String, requestId: String, payload: JSONObject): Boolean
    }

    private val lock = Any()
    private val pending = LinkedHashMap<String, PendingItem>()
    @Volatile private var sender: Sender? = null
    @Volatile private var appContext: Context? = null
    private var outboxLoaded = false

    private val _pendingCount = MutableStateFlow(0)
    val pendingCount: StateFlow<Int> = _pendingCount.asStateFlow()

    private val _lastSyncedText = MutableStateFlow<String?>(null)
    val lastSyncedText: StateFlow<String?> = _lastSyncedText.asStateFlow()

    private val _lastSyncError = MutableStateFlow<String?>(null)
    val lastSyncError: StateFlow<String?> = _lastSyncError.asStateFlow()

    fun init(context: Context) {
        synchronized(lock) {
            appContext = context.applicationContext
            loadOutboxLocked()
            publishCountLocked()
        }
    }

    /** Called by the WebSocket client when authenticated; null on disconnect. */
    fun setSender(newSender: Sender?) {
        sender = newSender
        if (newSender != null) flush()
    }

    fun enqueueSms(senderNumber: String, body: String, receivedAtMs: Long) {
        enqueue(
            HeliosAiProtocol.SMS_RECEIVED,
            JSONObject()
                .put("sender", senderNumber)
                .put("body", body)
                .put("received_at_ms", receivedAtMs),
            persisted = true,
        )
    }

    fun enqueueCallScreened(number: String, action: String, screenedAtMs: Long) {
        enqueue(
            HeliosAiProtocol.CALL_SCREENED,
            JSONObject()
                .put("number", number)
                .put("action", action)
                .put("screened_at_ms", screenedAtMs),
            persisted = true,
        )
    }

    fun enqueueLocation(
        latitude: Double,
        longitude: Double,
        accuracyM: Float?,
        provider: String?,
        capturedAtMs: Long,
    ) {
        val payload = JSONObject()
            .put("latitude", latitude)
            .put("longitude", longitude)
            .put("provider", provider.orEmpty())
            .put("captured_at_ms", capturedAtMs)
        if (accuracyM != null) payload.put("accuracy_m", accuracyM.toDouble())
        synchronized(lock) {
            // Latest-only: drop any un-acked older fix.
            pending.values.removeAll { it.type == HeliosAiProtocol.LOCATION_UPDATE }
        }
        enqueue(HeliosAiProtocol.LOCATION_UPDATE, payload, persisted = false)
    }

    fun onAck(requestId: String) {
        val item = synchronized(lock) {
            val removed = pending.remove(requestId)
            if (removed != null && removed.persisted) saveOutboxLocked()
            publishCountLocked()
            removed
        } ?: return
        _lastSyncedText.value = "${labelFor(item.type)} synced at ${Instant.now()}"
        _lastSyncError.value = null
        AgentStateStore.addLog("Sync acked: ${labelFor(item.type)}")
    }

    /** Desktop rejected this item: drop it and show why, never retry silently. */
    fun onRejected(requestId: String, error: String) {
        val item = synchronized(lock) {
            val removed = pending.remove(requestId)
            if (removed != null && removed.persisted) saveOutboxLocked()
            publishCountLocked()
            removed
        } ?: return
        val message = "Desktop rejected ${labelFor(item.type)} sync: $error"
        _lastSyncError.value = message
        AgentStateStore.setError(message)
        AgentStateStore.addLog(message)
    }

    fun isPending(requestId: String): Boolean = synchronized(lock) { pending.containsKey(requestId) }

    fun clearError() {
        _lastSyncError.value = null
    }

    private fun enqueue(type: String, payload: JSONObject, persisted: Boolean) {
        val requestId = UUID.randomUUID().toString().replace("-", "")
        var dropped = 0
        synchronized(lock) {
            loadOutboxLocked()
            val (keptIds, overflow) = SyncLogic.admitToOutbox(pending.keys.toList(), requestId)
            dropped = overflow
            if (overflow > 0) {
                pending.keys.retainAll(keptIds.toSet())
            }
            pending[requestId] = PendingItem(requestId, type, payload, persisted)
            if (persisted) saveOutboxLocked()
            publishCountLocked()
        }
        if (dropped > 0) {
            val message = "Sync outbox full: dropped $dropped oldest unsynced item(s)."
            _lastSyncError.value = message
            AgentStateStore.addLog(message)
        }
        flush()
    }

    private fun flush() {
        val activeSender = sender ?: return
        val items = synchronized(lock) { pending.values.toList() }
        for (item in items) {
            val handedOff = try {
                activeSender.send(item.type, item.requestId, item.payload)
            } catch (e: Exception) {
                _lastSyncError.value = "Sync send failed: ${e.message ?: "unknown error"}"
                false
            }
            if (!handedOff) {
                // Not authenticated / socket gone: stays queued, visibly pending.
                return
            }
        }
    }

    private fun labelFor(type: String): String = when (type) {
        HeliosAiProtocol.SMS_RECEIVED -> "SMS"
        HeliosAiProtocol.LOCATION_UPDATE -> "Location"
        HeliosAiProtocol.CALL_SCREENED -> "Screened call"
        else -> type
    }

    private fun publishCountLocked() {
        _pendingCount.value = pending.size
    }

    private fun outboxFile(): File? =
        appContext?.let { File(it.filesDir, OUTBOX_FILE_NAME) }

    private fun loadOutboxLocked() {
        if (outboxLoaded) return
        val file = outboxFile() ?: return
        outboxLoaded = true
        if (!file.exists()) return
        try {
            val array = JSONArray(file.readText())
            for (i in 0 until array.length()) {
                val entry = array.optJSONObject(i) ?: continue
                val requestId = entry.optString("request_id")
                val type = entry.optString("type")
                val payload = entry.optJSONObject("payload") ?: continue
                if (requestId.isBlank() || type.isBlank()) continue
                if (pending.size >= SyncLogic.MAX_OUTBOX_ITEMS) break
                pending[requestId] = PendingItem(requestId, type, payload, persisted = true)
            }
        } catch (e: Exception) {
            val message = "Could not read sync outbox: ${e.message ?: "unknown error"}"
            _lastSyncError.value = message
            AgentStateStore.addLog(message)
        }
    }

    private fun saveOutboxLocked() {
        val file = outboxFile() ?: return
        try {
            val array = JSONArray()
            pending.values.filter { it.persisted }.forEach { item ->
                array.put(
                    JSONObject()
                        .put("request_id", item.requestId)
                        .put("type", item.type)
                        .put("payload", item.payload)
                )
            }
            if (array.length() == 0) {
                file.delete()
            } else {
                file.writeText(array.toString())
            }
        } catch (e: Exception) {
            val message = "Could not persist sync outbox: ${e.message ?: "unknown error"}"
            _lastSyncError.value = message
            AgentStateStore.addLog(message)
        }
    }

    private const val OUTBOX_FILE_NAME = "sync_outbox.json"
}
