package com.heliosai.connect.sync

import android.content.Context
import android.content.SharedPreferences

/**
 * Explicit per-feature opt-ins for phone -> desktop sync.
 *
 * Every toggle defaults to OFF and is only ever flipped by the user in
 * SyncSettingsCard. Consent here is necessary but not sufficient: callers
 * must also hold the matching Android runtime permission / role before
 * anything is read or sent.
 */
class SyncConsentStore(context: Context) {
    private val prefs: SharedPreferences =
        context.applicationContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    var smsSyncEnabled: Boolean
        get() = prefs.getBoolean(KEY_SMS, false)
        set(value) = prefs.edit().putBoolean(KEY_SMS, value).apply()

    var locationSyncEnabled: Boolean
        get() = prefs.getBoolean(KEY_LOCATION, false)
        set(value) = prefs.edit().putBoolean(KEY_LOCATION, value).apply()

    /** Local call screening (blocklist). Requires the call-screening role. */
    var callScreeningEnabled: Boolean
        get() = prefs.getBoolean(KEY_CALL_SCREENING, false)
        set(value) = prefs.edit().putBoolean(KEY_CALL_SCREENING, value).apply()

    /** Reporting screened-call numbers/actions to the desktop. Separate opt-in. */
    var callReportEnabled: Boolean
        get() = prefs.getBoolean(KEY_CALL_REPORT, false)
        set(value) = prefs.edit().putBoolean(KEY_CALL_REPORT, value).apply()

    var callBlocklistRaw: String
        get() = prefs.getString(KEY_BLOCKLIST, "").orEmpty()
        set(value) = prefs.edit().putString(KEY_BLOCKLIST, value).apply()

    fun blocklist(): List<String> = SyncLogic.parseBlocklist(callBlocklistRaw)

    companion object {
        private const val PREFS_NAME = "heliosai_sync_consent"
        private const val KEY_SMS = "sms_sync_enabled"
        private const val KEY_LOCATION = "location_sync_enabled"
        private const val KEY_CALL_SCREENING = "call_screening_enabled"
        private const val KEY_CALL_REPORT = "call_report_enabled"
        private const val KEY_BLOCKLIST = "call_blocklist"
    }
}
