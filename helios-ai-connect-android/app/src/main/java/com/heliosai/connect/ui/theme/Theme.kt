package com.heliosai.connect.ui.theme

import androidx.compose.material3.darkColorScheme
import androidx.compose.material3.MaterialTheme
import androidx.compose.runtime.Composable
import androidx.compose.ui.graphics.Color

// Helios palette: electric cyan primary on near-black, bright white-cyan
// secondary. No gold/amber anywhere (Jace's standing direction).
private val HeliosAiDarkColors = darkColorScheme(
    primary = Color(0xFF00E5FF),            // electric cyan
    onPrimary = Color(0xFF00181D),          // dark cyan-black, for contrast on cyan
    primaryContainer = Color(0xFF00363F),
    onPrimaryContainer = Color(0xFFC4EFFF),
    secondary = Color(0xFFC4EFFF),          // bright white-cyan
    onSecondary = Color(0xFF06222B),
    secondaryContainer = Color(0xFF0B2E3A),
    onSecondaryContainer = Color(0xFFE6F7FF),
    tertiary = Color(0xFFA855F7),           // thinking purple
    onTertiary = Color(0xFF1D0533),
    background = Color(0xFF020305),
    onBackground = Color(0xFFE6F7FF),
    surface = Color(0xFF0B0D12),
    onSurface = Color(0xFFF4F6F8),
    surfaceVariant = Color(0xFF10131A),
    onSurfaceVariant = Color(0xFF9FB6C4),
    outline = Color(0xFF1E3A44),
    outlineVariant = Color(0xFF14262E),
    error = Color(0xFFE05A52),              // muted red
    onError = Color(0xFF2B0705),
)

/** Agent-state colors, shared by the Compose UI and the waveform centerpiece. */
object HeliosStateColors {
    val Idle = Color(0xFFD9F6FF)        // bright white-cyan (standby)
    val Listening = Color(0xFF00E5FF)   // electric cyan
    val Thinking = Color(0xFFA855F7)    // purple
    val Executing = Color(0xFF34D399)   // green
    val Muted = Color(0xFFE05A52)       // muted red
}

@Composable
fun HeliosAiConnectTheme(content: @Composable () -> Unit) {
    MaterialTheme(
        colorScheme = HeliosAiDarkColors,
        typography = androidx.compose.material3.Typography(),
        content = content,
    )
}
