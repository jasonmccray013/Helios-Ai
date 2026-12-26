package com.heliosai.connect.sync

import android.os.Build
import android.telecom.Call
import android.telecom.CallScreeningService
import com.heliosai.connect.core.AgentStateStore

/**
 * On-phone call screening, correct within Android's role requirements:
 *
 * - Declared in the manifest with BIND_SCREENING_SERVICE and the
 *   android.telecom.CallScreeningService intent-filter.
 * - Only ever invoked by the system after the user grants this app the
 *   ROLE_CALL_SCREENING role (requested from SyncSettingsCard via
 *   RoleManager on API 29+; the feature is unavailable below that).
 *   Holding the role does not make this the default dialer and does not
 *   grant access to call audio or recordings -- screening sees the
 *   incoming number and answers allow/block, nothing more.
 * - Every call gets a respondToCall() immediately from local rules.
 *   There is deliberately no desktop round-trip here: the system gives
 *   a screening service only a few seconds, and a LAN hop must never
 *   decide whether a call rings.
 * - Default behavior is allow-everything. A call is rejected only when
 *   the user turned screening on AND the number matches their own
 *   blocklist (see SyncLogic.decideCall). Unknown/withheld numbers ring.
 * - Reporting the number/action to the desktop is a separate opt-in;
 *   with it off, screened calls never leave the phone.
 */
class HeliosCallScreeningService : CallScreeningService() {

    override fun onScreenCall(callDetails: Call.Details) {
        val number = callDetails.handle?.schemeSpecificPart
        val consent = SyncConsentStore(this)
        val decision = SyncLogic.decideCall(
            screeningEnabled = consent.callScreeningEnabled,
            number = number,
            blocklist = consent.blocklist(),
        )
        val response = CallResponse.Builder()
        when (decision) {
            SyncLogic.CallDecision.BLOCK -> {
                response
                    .setDisallowCall(true)
                    .setRejectCall(true)
                    .setSkipCallLog(false)
                    .setSkipNotification(true)
            }
            SyncLogic.CallDecision.ALLOW -> {
                response
                    .setDisallowCall(false)
                    .setRejectCall(false)
                    .setSkipCallLog(false)
                    .setSkipNotification(false)
            }
        }
        respondToCall(callDetails, response.build())

        val action = if (decision == SyncLogic.CallDecision.BLOCK) "blocked" else "allowed"
        AgentStateStore.addLog("Call screening: $action incoming call.")
        if (consent.callReportEnabled && !number.isNullOrBlank()) {
            SyncEngine.init(this)
            SyncEngine.enqueueCallScreened(number, action, System.currentTimeMillis())
        }
    }

    companion object {
        /** ROLE_CALL_SCREENING exists from API 29 (Android 10). */
        fun isSupported(): Boolean = Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q
    }
}
