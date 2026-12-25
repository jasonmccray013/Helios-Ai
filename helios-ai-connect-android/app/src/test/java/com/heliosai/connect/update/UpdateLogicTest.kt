package com.heliosai.connect.update

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import java.nio.file.Files

class UpdateLogicTest {

    @Test
    fun parseReleaseTag_acceptsAndroidReleaseTags() {
        val parsed = UpdateLogic.parseReleaseTag("android-v0.1.12-1012")
        assertEquals("0.1.12", parsed?.versionName)
        assertEquals(1012, parsed?.versionCode)
    }

    @Test
    fun parseReleaseTag_rejectsOtherTags() {
        assertNull(UpdateLogic.parseReleaseTag("v1.2.3"))
        assertNull(UpdateLogic.parseReleaseTag("android-v0.1.12"))
        assertNull(UpdateLogic.parseReleaseTag("android-v0.1.12-0"))
        assertNull(UpdateLogic.parseReleaseTag("desktop-v1-5"))
        assertNull(UpdateLogic.parseReleaseTag(""))
    }

    @Test
    fun isUpdateAvailable_onlyWhenReleaseIsNewer() {
        assertTrue(UpdateLogic.isUpdateAvailable(installedVersionCode = 1, releaseVersionCode = 1012))
        assertFalse(UpdateLogic.isUpdateAvailable(installedVersionCode = 1012, releaseVersionCode = 1012))
        assertFalse(UpdateLogic.isUpdateAvailable(installedVersionCode = 1013, releaseVersionCode = 1012))
    }

    @Test
    fun parseChecksumFile_readsSha256sumFormat() {
        val hex = "a".repeat(64)
        assertEquals(hex, UpdateLogic.parseChecksumFile("$hex  heliosai-connect-1012.apk\n"))
        assertEquals(hex, UpdateLogic.parseChecksumFile(hex.uppercase()))
        assertNull(UpdateLogic.parseChecksumFile("not-a-checksum  file.apk"))
        assertNull(UpdateLogic.parseChecksumFile(""))
    }

    @Test
    fun parseGithubDigest_stripsPrefixAndValidates() {
        val hex = "0123456789abcdef".repeat(4)
        assertEquals(hex, UpdateLogic.parseGithubDigest("sha256:$hex"))
        assertEquals(hex, UpdateLogic.parseGithubDigest(hex))
        assertNull(UpdateLogic.parseGithubDigest("sha256:xyz"))
        assertNull(UpdateLogic.parseGithubDigest(null))
        assertNull(UpdateLogic.parseGithubDigest(""))
    }

    @Test
    fun checksumMatches_verifiesFileContents() {
        val file: File = Files.createTempFile("helios-update-test", ".apk").toFile()
        try {
            file.writeText("helios")
            // SHA-256("helios")
            val expected = UpdateLogic.sha256Hex(file)
            assertTrue(UpdateLogic.checksumMatches(file, expected))
            assertTrue(UpdateLogic.checksumMatches(file, expected.uppercase()))
            assertFalse(UpdateLogic.checksumMatches(file, "0".repeat(64)))
            assertFalse(UpdateLogic.checksumMatches(file, "not-hex"))
        } finally {
            file.delete()
        }
    }

    @Test
    fun sha256Hex_matchesKnownVector() {
        // SHA-256("") well-known vector.
        assertEquals(
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
            UpdateLogic.sha256Hex("".byteInputStream()),
        )
    }
}
