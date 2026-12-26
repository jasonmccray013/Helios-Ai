package com.heliosai.connect.sync

import android.Manifest
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.provider.Telephony
import androidx.core.content.ContextCompat
import com.heliosai.connect.core.AgentStateStore

/**
 * Incoming-SMS sync entry point.
 *
 * Declared in the manifest with android:permission=BROADCAST_SMS so only
 * the system can deliver to it. Even then, nothing is read or queued
 * unless BOTH the user's SMS-sync opt-in is on AND RECEIVE_SMS is
 * currently granted -- checked here at delivery time, not just in the UI,
 * so turning the toggle off stops sync immediately even if the Android
 * permission is still granted. The message itself is never aborted or
 * modified; the user's messaging app still receives it normally.
 */
class SmsReceiver : BroadcastReceiver() {

    override fun onReceive(context: Context, intent: Intent) {
        if (intent.action != Telephony.Sms.Intents.SMS_RECEIVED_ACTION) return
        val consent = SyncConsentStore(context)
        if (!consent.smsSyncEnabled) return
        if (ContextCompat.checkSelfPermission(context, Manifest.permission.RECEIVE_SMS)
            != PackageManager.PERMISSION_GRANTED
        ) {
            AgentStateStore.addLog("SMS sync is on but RECEIVE_SMS is not granted; message not synced.")
            return
        }
        val messages = try {
            Telephony.Sms.Intents.getMessagesFromIntent(intent)
        } catch (e: Exception) {
            AgentStateStore.addLog("SMS sync could not parse incoming message: ${e.message}")
            return
        }
        if (messages.isNullOrEmpty()) return

        // Multi-part SMS arrives as several PDUs from one sender: join them.
        val sender = messages.firstNotNullOfOrNull { it.displayOriginatingAddress } ?: return
        val body = messages.joinToString(separator = "") { it.displayMessageBody.orEmpty() }
        val receivedAtMs = messages.maxOf { it.timestampMillis }
        if (!SyncLogic.isSyncableSms(sender, body)) {
            AgentStateStore.addLog("Incoming SMS not synced: missing sender/body or over size limit.")
            return
        }
        SyncEngine.init(context)
        SyncEngine.enqueueSms(sender.trim(), body, receivedAtMs)
        AgentStateStore.addLog("SMS queued for desktop sync (pending desktop ack).")
    }
}
