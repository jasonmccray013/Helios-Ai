package com.heliosai.connect.sync

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class SyncLogicTest {

    @Test
    fun `screening off always allows even blocklisted numbers`() {
        val blocklist = SyncLogic.parseBlocklist("+1 (555) 123-4567")
        assertEquals(
            SyncLogic.CallDecision.ALLOW,
            SyncLogic.decideCall(screeningEnabled = false, number = "+15551234567", blocklist = blocklist),
        )
    }

    @Test
    fun `blocklisted number is blocked when screening on`() {
        val blocklist = SyncLogic.parseBlocklist("555-123-4567, 5559998888")
        assertEquals(
            SyncLogic.CallDecision.BLOCK,
            SyncLogic.decideCall(true, "+1 555 123 4567", blocklist),
        )
        assertEquals(
            SyncLogic.CallDecision.ALLOW,
            SyncLogic.decideCall(true, "+15550001111", blocklist),
        )
    }

    @Test
    fun `unknown and withheld numbers are allowed`() {
        val blocklist = SyncLogic.parseBlocklist("5551234567")
        assertEquals(SyncLogic.CallDecision.ALLOW, SyncLogic.decideCall(true, null, blocklist))
        assertEquals(SyncLogic.CallDecision.ALLOW, SyncLogic.decideCall(true, "", blocklist))
        assertEquals(SyncLogic.CallDecision.ALLOW, SyncLogic.decideCall(true, "12345", blocklist))
    }

    @Test
    fun `short blocklist entries are dropped and never suffix match`() {
        assertEquals(emptyList<String>(), SyncLogic.parseBlocklist("911, 123"))
        assertFalse(SyncLogic.isBlocked("+15551234567", listOf("4567")))
    }

    @Test
    fun `sms syncable only when sender and body present within limits`() {
        assertTrue(SyncLogic.isSyncableSms("+15551234567", "hello"))
        assertFalse(SyncLogic.isSyncableSms("", "hello"))
        assertFalse(SyncLogic.isSyncableSms("+15551234567", ""))
        assertFalse(SyncLogic.isSyncableSms("+15551234567", "x".repeat(10_001)))
        assertFalse(SyncLogic.isSyncableSms(null, "hello"))
    }

    @Test
    fun `coordinates validated`() {
        assertTrue(SyncLogic.isValidCoordinate(47.6, -117.4))
        assertFalse(SyncLogic.isValidCoordinate(91.0, 0.0))
        assertFalse(SyncLogic.isValidCoordinate(0.0, Double.NaN))
    }

    @Test
    fun `outbox dedupes and drops oldest when full reporting count`() {
        val (same, droppedSame) = SyncLogic.admitToOutbox(listOf("a", "b"), "a", max = 3)
        assertEquals(listOf("a", "b"), same)
        assertEquals(0, droppedSame)
        val (next, dropped) = SyncLogic.admitToOutbox(listOf("a", "b", "c"), "d", max = 3)
        assertEquals(listOf("b", "c", "d"), next)
        assertEquals(1, dropped)
    }
}
