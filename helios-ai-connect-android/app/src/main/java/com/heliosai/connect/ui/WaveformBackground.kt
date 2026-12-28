package com.heliosai.connect.ui

import androidx.compose.foundation.Canvas
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableFloatStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.runtime.withFrameNanos
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.drawscope.Stroke
import com.heliosai.connect.core.ConnectionState
import kotlin.math.PI
import kotlin.math.abs
import kotlin.math.exp
import kotlin.math.max
import kotlin.math.min
import kotlin.math.sin

/**
 * Ribbon waveform centerpiece (Jace-approved prototype
 * waveform-ribbons.html): 15 luminous strands, pinched at the edges and
 * swelling center-right, gradient cyan -> blue -> violet -> magenta-rose ->
 * pale rose-white -> gold tip, drifting particles over a deep navy glow.
 *
 * The phone has no live voice level, so amplitude is a gentle simulated
 * breathing level driven by connection state only (idle when connected,
 * thinking while connecting/reconnecting, dim when disconnected). It never
 * pretends to be real audio; the desktop HUD uses real PCM/FFT level.
 */
@Composable
fun WaveformBackground(connectionState: ConnectionState) {
    var time by remember { mutableFloatStateOf(0f) }
    LaunchedEffect(Unit) {
        var start = 0L
        while (true) {
            withFrameNanos { frame ->
                if (start == 0L) start = frame
                time = (frame - start) / 1_000_000_000f
            }
        }
    }

    val (amp, speed, spread, glow) = when (connectionState) {
        ConnectionState.CONNECTED -> listOf(0.42f, 0.6f, 0.65f, 0.85f)
        ConnectionState.CONNECTING,
        ConnectionState.RECONNECTING -> listOf(0.5f, 1.55f, 0.72f, 0.9f)
        ConnectionState.DISCONNECTED -> listOf(0.22f, 0.4f, 0.45f, 0.5f)
    }
    // Simulated breathing level (no phone audio source): slow swell only.
    val level = 0.18f + 0.14f * (0.5f + 0.5f * sin(time * 0.9f))

    Canvas(modifier = Modifier.fillMaxSize()) {
        val w = size.width
        val h = size.height
        // Deep navy radial glow, near-black edges.
        drawRect(
            brush = Brush.radialGradient(
                colors = listOf(Color(0xFF0A1E42), Color(0xFF06122C), Color(0xFF01030A)),
                center = Offset(w / 2f, h * 0.42f),
                radius = max(w, h) * 0.75f,
            )
        )
        val cx = w / 2f
        val cy = h * 0.40f
        val glowR = min(w, h) * (0.42f + level * 0.16f)
        drawCircle(
            brush = Brush.radialGradient(
                colors = listOf(
                    Color(0xFF286EFF).copy(alpha = 0.20f * glow + level * 0.10f),
                    Color(0xFF5A3CDC).copy(alpha = 0.10f * glow),
                    Color.Transparent,
                ),
                center = Offset(cx, cy),
                radius = glowR,
            ),
            radius = glowR,
            center = Offset(cx, cy),
        )

        // Sparse drifting particles (deterministic pseudo-random field).
        for (i in 0 until 90) {
            val px = frac(i * 0.6180339f) * w
            val py = frac(frac(i * 0.7548777f) - time * (0.008f + frac(i * 0.318f) * 0.03f)) * h
            val tw = 0.25f + 0.75f * abs(sin(time * 0.7f + i * 1.7f))
            drawCircle(
                color = Color(0xFFAAE6FF).copy(alpha = 0.35f * tw),
                radius = 0.6f + frac(i * 0.913f) * 1.7f,
                center = Offset(px, py),
            )
        }

        val span = w * 1.04f
        val x0 = cx - span / 2f
        val maxAmp = min(h * 0.21f, w * 0.30f) * amp * (0.55f + level * 0.85f)
        val steps = max(90, (w / 7f).toInt())
        val gradient = Brush.horizontalGradient(
            colorStops = arrayOf(
                0f to Color(0xFF40E0FF),
                0.30f to Color(0xFF50A0FF),
                0.52f to Color(0xFF966EFF),
                0.72f to Color(0xFFEB96FF),
                0.88f to Color(0xFFFFE1F0),
                1f to Color(0xFFFFBE5A), // gold tip only, as in the reference
            ),
            startX = x0,
            endX = x0 + span,
        )

        // Ribbons: wide soft pass, then bright core pass.
        for (pass in 0..1) {
            for (s in 0 until 15) {
                val f = s / 14f
                val phase = f * (PI.toFloat() * 2.2f)
                val freq = 1.55f + f * 1.5f
                val strandAmp = 0.45f + sin(f * PI.toFloat()) * 0.75f
                val drift = (f - 0.5f) * 0.9f
                val width = 0.7f + ((s * 37) % 5) * 0.28f
                val alpha = (0.34f + ((s * 53) % 7) * 0.09f) *
                    (if (pass == 0) 0.16f else 0.85f) * glow
                val path = Path()
                for (k in 0..steps) {
                    val u = k.toFloat() / steps
                    val x = x0 + u * span
                    val env = envelope(u)
                    val y = cy +
                        sin(u * freq * 6.283f + phase + time * speed * 1.6f + drift) *
                        maxAmp * strandAmp * env * spread +
                        sin(u * 11f - time * speed * 2.3f + phase * 2f) *
                        maxAmp * 0.16f * env * level
                    if (k == 0) path.moveTo(x, y) else path.lineTo(x, y)
                }
                drawPath(
                    path = path,
                    brush = gradient,
                    alpha = min(1f, alpha),
                    style = Stroke(
                        width = if (pass == 0) width * 5.2f else width,
                        cap = StrokeCap.Round,
                    ),
                )
            }
        }
    }
}

/** Envelope: pinched at edges, swelling center-right (matches reference). */
private fun envelope(u: Float): Float {
    val d = (u - 0.56f) / 0.34f
    return max(0f, exp(-d * d)) * (0.25f + 0.75f * sin(u.coerceIn(0f, 1f) * PI.toFloat()))
}

private fun frac(v: Float): Float = v - kotlin.math.floor(v)
