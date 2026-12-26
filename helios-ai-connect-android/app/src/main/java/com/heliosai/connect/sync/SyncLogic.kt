package com.heliosai.connect.sync

/**
 * Pure decision/validation logic for phone -> desktop sync.
 *
 * No Android imports on purpose: this is the part unit tests can prove.
 * Everything here defaults to NOT sending / NOT blocking; consent and
 * permission checks live in the callers and must both pass first.
 */
object SyncLogic {
    const val MAX_OUTBOX_ITEMS = 50
    const val MAX_SMS_BODY_CHARS = 10_000
    const val MAX_SENDER_CHARS = 64

    enum class CallDecision { ALLOW, BLOCK }

    /** Digits only, keeping a leading '+' out; used for blocklist matching. */
    fun normalizeNumber(raw: String?): String =
        raw.orEmpty().filter { it.isDigit() }

    /**
     * Parse the user-entered blocklist (comma / semicolon / newline separated).
     * Entries with fewer than 7 digits are dropped: too short to match safely.
     */
    fun parseBlocklist(raw: String?): List<String> =
        raw.orEmpty()
            .split(',', ';', '\n')
            .map { normalizeNumber(it) }
            .filter { it.length >= 7 }
            .distinct()

    /**
     * Block only on an exact normalized match, or when one side is the
     * other with a country-code prefix (suffix match where the shorter
     * side has at least 10 digits, so short codes never match).
     */
    fun isBlocked(number: String?, blocklist: List<String>): Boolean {
        val candidate = normalizeNumber(number)
        if (candidate.length < 7) return false
        return blocklist.any { entry ->
            entry == candidate ||
                (minOf(entry.length, candidate.length) >= 10 &&
                    (entry.endsWith(candidate) || candidate.endsWith(entry)))
        }
    }

    /**
     * Call-screening decision. Screening off, or an empty blocklist, always
     * allows: holding the screening role must never silently change how
     * calls behave. Unknown/withheld numbers are allowed (no number to
     * match, and blocking them would also block legitimate withheld calls).
     */
    fun decideCall(
        screeningEnabled: Boolean,
        number: String?,
        blocklist: List<String>,
    ): CallDecision {
        if (!screeningEnabled) return CallDecision.ALLOW
        if (number.isNullOrBlank()) return CallDecision.ALLOW
        return if (isBlocked(number, blocklist)) CallDecision.BLOCK else CallDecision.ALLOW
    }

    /** True only when an SMS is well-formed enough to queue for sync. */
    fun isSyncableSms(sender: String?, body: String?): Boolean =
        !sender.isNullOrBlank() &&
            sender.trim().length <= MAX_SENDER_CHARS &&
            !body.isNullOrEmpty() &&
            body.length <= MAX_SMS_BODY_CHARS

    fun isValidCoordinate(latitude: Double, longitude: Double): Boolean =
        latitude.isFinite() && longitude.isFinite() &&
            latitude in -90.0..90.0 && longitude in -180.0..180.0

    /**
     * Outbox admission: reject duplicates by id, and when full drop the
     * oldest item. Returns the new list plus how many items were dropped
     * so the caller can surface the loss instead of hiding it.
     */
    fun admitToOutbox(existingIds: List<String>, newId: String, max: Int = MAX_OUTBOX_ITEMS): Pair<List<String>, Int> {
        if (newId in existingIds) return existingIds to 0
        val next = existingIds + newId
        val overflow = (next.size - max).coerceAtLeast(0)
        return next.drop(overflow) to overflow
    }
}
