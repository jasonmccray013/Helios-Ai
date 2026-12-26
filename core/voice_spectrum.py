import numpy as np


STATE_COLORS = {
    # Standby/idle: bright white-cyan. Listening/capturing/speaking:
    # electric cyan. Thinking: purple. Executing: green. Muted: red.
    "idle": "#e0fbff",
    "standby": "#e0fbff",
    "listening": "#00e5ff",
    "capturing": "#00e5ff",
    "speaking": "#00e5ff",
    "thinking": "#a855f7",
    "reasoning": "#a855f7",
    "processing": "#a855f7",
    "executing": "#22c55e",
    "working": "#22c55e",
    "muted": "#ff3b30",
    "error": "#ff3b30",
}


def pcm_frame_to_bins(frame, sample_rate=16000, bins=9):
    """Return normalized levels for logarithmically spaced PCM frequency bands."""
    if isinstance(frame, (bytes, bytearray, memoryview)):
        samples = np.frombuffer(frame, dtype=np.int16).astype(np.float32)
    else:
        samples = np.asarray(frame, dtype=np.float32).reshape(-1).copy()
    if samples.size < 2 or sample_rate <= 0 or bins <= 0:
        return [0.0] * bins
    samples -= samples.mean()
    if not np.any(samples):
        return [0.0] * bins

    spectrum = np.abs(np.fft.rfft(samples * np.hanning(samples.size)))
    frequencies = np.fft.rfftfreq(samples.size, 1.0 / sample_rate)
    edges = np.geomspace(60.0, min(8000.0, sample_rate / 2.0), bins + 1)
    levels = []
    for low, high in zip(edges[:-1], edges[1:]):
        mask = (frequencies >= low) & (frequencies < high)
        levels.append(float(spectrum[mask].max()) if np.any(mask) else 0.0)
    reference = samples.size * 32767.0 * 0.25
    if reference <= 1e-8:
        return [0.0] * bins
    return [min(1.0, level / reference) for level in levels]


def state_color(state):
    return STATE_COLORS.get((state or "idle").strip().lower(), STATE_COLORS["idle"])


def state_rgb(state):
    color = state_color(state).lstrip("#")
    return tuple(int(color[index:index + 2], 16) for index in (0, 2, 4))
