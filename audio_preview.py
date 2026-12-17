"""
Flute (and future instrument) audio preview engine.
100% pure Python standard library (wave, array, math, ctypes). Zero numpy/scipy.
Loads 7 note samples from samples/<instrument>/{A,S,D,F,J,K,L}.wav,
or synthesizes warm flute tones if samples are not yet recorded.
"""

from array import array
import ctypes
import math
import os
import random
import shutil
import struct
import subprocess
import sys
import tempfile
import wave
from typing import Iterable

from midi_parser import shape_performance

# 22050 Hz gives >11 kHz Nyquist (far above our 3.2 kHz warm flute filter)
# while keeping pure-Python preview rendering fast and lightweight.
SAMPLE_RATE = 22050
KEY_ORDER = ["A", "S", "D", "F", "J", "K", "L"]
# C5 D5 E5 F5 G5 A5 B5 (cozy flute register)
FLUTE_FREQS = {
    "A": 523.25,
    "S": 587.33,
    "D": 659.25,
    "F": 698.46,
    "J": 783.99,
    "K": 880.00,
    "L": 987.77,
}

BASE_DIR = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
SAMPLES_DIR = os.path.join(BASE_DIR, "samples")

_winmm = ctypes.windll.winmm if sys.platform == "win32" else None


def _mci(cmd: str) -> str:
    if _winmm is None:
        return ""
    buf = ctypes.create_unicode_buffer(512)
    _winmm.mciSendStringW(cmd, buf, 511, 0)
    return buf.value


def get_instrument_dir(instrument: str = "flute") -> str:
    return os.path.join(SAMPLES_DIR, instrument)


def has_recorded_samples(instrument: str = "flute") -> bool:
    d = get_instrument_dir(instrument)
    return all(os.path.exists(os.path.join(d, f"{k}.wav")) for k in KEY_ORDER)


def _butter_lowpass_2nd(sig: list[float], cutoff_hz: float = 3200.0, sr: int = SAMPLE_RATE) -> list[float]:
    """2nd-order Butterworth low-pass biquad filter (Direct Form II Transposed)."""
    if not sig or cutoff_hz >= sr * 0.45:
        return list(sig)

    w0 = 2.0 * math.pi * cutoff_hz / sr
    cos_w0 = math.cos(w0)
    sin_w0 = math.sin(w0)
    alpha = sin_w0 / math.sqrt(2.0)

    a0 = 1.0 + alpha
    b0 = ((1.0 - cos_w0) * 0.5) / a0
    b1 = (1.0 - cos_w0) / a0
    b2 = b0
    a1 = (-2.0 * cos_w0) / a0
    a2 = (1.0 - alpha) / a0

    out = [0.0] * len(sig)
    z1 = 0.0
    z2 = 0.0
    for i, x in enumerate(sig):
        y = b0 * x + z1
        z1 = b1 * x - a1 * y + z2
        z2 = b2 * x - a2 * y
        out[i] = y
    return out


def _synthesize_flute_note(freq: float, duration: float = 0.85) -> list[float]:
    """Synthesize a soft, breathy, cozy game-style flute tone (mono float list)."""
    n = int(SAMPLE_RATE * duration)
    two_pi = 2.0 * math.pi
    inv_sr = 1.0 / SAMPLE_RATE
    rng = random.Random(int(freq * 100))

    release_len = int(SAMPLE_RATE * 0.12)
    release_start = max(0, n - release_len)

    out = [0.0] * n
    acc = 0.0
    alpha = 0.15

    for i in range(n):
        t = i * inv_sr
        # Gentle vibrato after attack
        vib_ramp = min(1.0, max(0.0, (t - 0.08) * 5.0))
        vib_depth = 0.004 * vib_ramp
        phase = two_pi * freq * (t + vib_depth * math.sin(two_pi * 5.2 * t) / (two_pi * 5.2))

        tone = (
            0.78 * math.sin(phase)
            + 0.18 * math.sin(2.0 * phase)
            + 0.05 * math.sin(3.0 * phase)
        )

        # Subtle breathy air puff on attack (1-pole lowpass noise)
        noise = rng.gauss(0.0, 1.0)
        acc = acc + alpha * (noise - acc)
        breath = acc * math.exp(-t * 14.0) * 0.14

        # Smooth ADSR envelope
        attack = min(1.0, t / 0.045)
        decay = math.exp(-max(0.0, t - 0.045) * 2.2)
        env = attack * decay
        if i >= release_start and release_len > 1:
            env *= (n - 1 - i) / (release_len - 1)

        out[i] = (tone * env + breath) * 0.55

    return out


def _float_to_pcm16_bytes(sig: list[float]) -> bytes:
    pcm = array("h")
    pcm_append = pcm.append
    for v in sig:
        iv = int(v * 32767.0)
        if iv > 32767:
            iv = 32767
        elif iv < -32768:
            iv = -32768
        pcm_append(iv)
    if sys.byteorder != "little":
        pcm.byteswap()
    return pcm.tobytes()


def ensure_default_flute_samples(overwrite: bool = False) -> None:
    """Populate samples/flute/*.wav from samples/flute_default (or synthesize if absent)."""
    d = get_instrument_dir("flute")
    default_dir = os.path.join(SAMPLES_DIR, "flute_default")
    os.makedirs(d, exist_ok=True)
    for key in KEY_ORDER:
        p = os.path.join(d, f"{key}.wav")
        if overwrite or not os.path.exists(p):
            backup = os.path.join(default_dir, f"{key}.wav")
            if os.path.exists(backup):
                shutil.copy2(backup, p)
                continue
            sig = _synthesize_flute_note(FLUTE_FREQS[key])
            with wave.open(p, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(SAMPLE_RATE)
                wf.writeframes(_float_to_pcm16_bytes(sig))


def restore_default_samples(instrument: str = "flute") -> None:
    """Restore default samples for an instrument (prefers samples/<instrument>_default)."""
    if instrument == "flute":
        ensure_default_flute_samples(overwrite=True)


def _load_wav_mono_float(path: str) -> list[float]:
    with wave.open(path, "rb") as wf:
        ch = wf.getnchannels()
        sw = wf.getsampwidth()
        sr = wf.getframerate()
        raw = wf.readframes(wf.getnframes())

    if sw == 2:
        arr = array("h")
        arr.frombytes(raw)
        if sys.byteorder != "little":
            arr.byteswap()
        scale = 1.0 / 32768.0
        raw_floats = [v * scale for v in arr]
    elif sw == 4:
        arr = array("i")
        arr.frombytes(raw)
        if sys.byteorder != "little":
            arr.byteswap()
        scale = 1.0 / 2147483648.0
        raw_floats = [v * scale for v in arr]
    elif sw == 1:
        raw_floats = [(b - 128.0) / 128.0 for b in raw]
    elif sw == 3:
        # 24-bit signed little-endian PCM
        raw_floats = []
        scale = 1.0 / 8388608.0
        for i in range(0, len(raw) - 2, 3):
            b0, b1, b2 = raw[i], raw[i + 1], raw[i + 2]
            val = b0 | (b1 << 8) | (b2 << 16)
            if val & 0x800000:
                val -= 0x1000000
            raw_floats.append(val * scale)
    else:
        raise ValueError(f"Unsupported WAV sample width: {sw}")

    if ch > 1:
        inv_ch = 1.0 / ch
        data = [
            sum(raw_floats[i : i + ch]) * inv_ch
            for i in range(0, len(raw_floats) - ch + 1, ch)
        ]
    else:
        data = raw_floats

    if sr != SAMPLE_RATE and len(data) > 1:
        old_len = len(data)
        new_len = max(1, int(old_len * SAMPLE_RATE / sr))
        ratio = (old_len - 1) / max(1, new_len - 1)
        resampled = [0.0] * new_len
        for i in range(new_len):
            pos = i * ratio
            idx = int(pos)
            frac = pos - idx
            if idx + 1 < old_len:
                resampled[i] = data[idx] * (1.0 - frac) + data[idx + 1] * frac
            else:
                resampled[i] = data[idx]
        data = resampled

    return data


def load_instrument_samples(instrument: str = "flute") -> dict[str, list[float]]:
    if instrument == "flute":
        ensure_default_flute_samples()
    d = get_instrument_dir(instrument)
    samples: dict[str, list[float]] = {}
    for key in KEY_ORDER:
        p = os.path.join(d, f"{key}.wav")
        if os.path.exists(p):
            s = _load_wav_mono_float(p)
        else:
            s = _synthesize_flute_note(FLUTE_FREQS[key])

        # Soft 8ms attack to avoid any harsh transient click
        att = min(int(0.008 * SAMPLE_RATE), len(s))
        if att > 1:
            inv_att = 1.0 / (att - 1)
            for i in range(att):
                s[i] *= i * inv_att

        # Apply warm 3.2 kHz low-pass once per sample (linear filter -> equivalent to filtering mix!)
        samples[key] = _butter_lowpass_2nd(s, cutoff_hz=3200.0, sr=SAMPLE_RATE)
    return samples


def _shape_sample_duration(sample: list[float], hold_sec: float) -> list[float]:
    """Shape a recorded/synthesized note sample to match `hold_sec` smoothly."""
    release_sec = 0.095
    target_len = max(int(0.06 * SAMPLE_RATE), int((hold_sec + release_sec) * SAMPLE_RATE))

    if target_len <= len(sample):
        out = sample[:target_len]
    else:
        # Smoothly loop the steady middle body with ping-pong crossfade for sustained long notes
        n = len(sample)
        loop_start = int(n * 0.22)
        loop_end = int(n * 0.72)
        if loop_end - loop_start < int(0.06 * SAMPLE_RATE):
            out = list(sample)
        else:
            body = sample[loop_start:loop_end]
            xf = min(int(0.025 * SAMPLE_RATE), len(body) // 4)
            rev = body[::-1]
            if xf > 1:
                inv_xf = 1.0 / (xf - 1)
                seam1 = [
                    body[len(body) - xf + i] * (1.0 - i * inv_xf) + rev[i] * (i * inv_xf)
                    for i in range(xf)
                ]
                seam2 = [
                    rev[len(rev) - xf + i] * (1.0 - i * inv_xf) + body[i] * (i * inv_xf)
                    for i in range(xf)
                ]
                cycle = body[:-xf] + seam1 + rev[xf:-xf] + seam2
            else:
                cycle = body + rev

            head = sample[:loop_start]
            needed = max(0, target_len - len(head))
            cyc_len = max(1, len(cycle))
            decay_rate = -0.45 / SAMPLE_RATE
            sustain_part = [
                cycle[i % cyc_len] * math.exp(i * decay_rate)
                for i in range(needed)
            ]
            out = head + sustain_part

    # Smooth cosine fade-out release tail
    rel_len = min(int(release_sec * SAMPLE_RATE), len(out))
    if rel_len > 1:
        half_pi_step = (math.pi * 0.5) / (rel_len - 1)
        start = len(out) - rel_len
        for i in range(rel_len):
            out[start + i] *= math.cos(i * half_pi_step)
    return out


def render_preview_wav(
    notes: Iterable[tuple[float, str]] | Iterable[tuple[float, str, float]],
    speed: float = 1.0,
    instrument: str = "flute",
    sustain: bool = True,
    humanize: bool = True,
) -> tuple[str, float]:
    """Mix notes into a temporary WAV file and return (wav_path, duration_seconds)."""
    note_list = list(notes)
    if not note_list:
        raise ValueError("Không có nốt nhạc để nghe thử.")

    perf_notes = shape_performance(
        note_list,
        speed=speed,
        sustain=sustain,
        humanize=humanize,
    )
    samples = load_instrument_samples(instrument)
    max_end = max(t + max(h, len(samples[k]) / SAMPLE_RATE) for t, k, h in perf_notes if k in samples)
    total_dur = max_end + 0.25
    mix_len = int(total_dur * SAMPLE_RATE) + 1
    mix = [0.0] * mix_len

    rng = random.Random(1337)
    for note_t, key, hold_sec in perf_notes:
        s = samples.get(key)
        if s is None:
            continue
        shaped_s = _shape_sample_duration(s, hold_sec) if sustain else s
        gain = rng.uniform(0.92, 1.06) if humanize else 1.0
        start_idx = int(note_t * SAMPLE_RATE)
        end_idx = min(mix_len, start_idx + len(shaped_s))
        span = end_idx - start_idx
        if span <= 0:
            continue
        if gain == 1.0:
            for i in range(span):
                mix[start_idx + i] += shaped_s[i]
        else:
            for i in range(span):
                mix[start_idx + i] += shaped_s[i] * gain

    peak = 0.0
    for v in mix:
        av = abs(v)
        if av > peak:
            peak = av

    if peak > 0.01:
        scale = 0.38 / peak
        mix = [v * scale for v in mix]

    fd, tmp_path = tempfile.mkstemp(prefix="midi_preview_", suffix=".wav")
    os.close(fd)
    with wave.open(tmp_path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(_float_to_pcm16_bytes(mix))

    return tmp_path, perf_notes[-1][0] + perf_notes[-1][2] + 0.25


class AudioPreviewPlayer:
    """Async WAV preview player (Windows MCI / macOS afplay)."""

    ALIAS = "midi_auto_preview"

    def __init__(self) -> None:
        self._current_path: str | None = None
        self._proc: subprocess.Popen | None = None
        self.is_playing = False

    def play(self, wav_path: str) -> None:
        self.stop()
        self._current_path = wav_path
        if sys.platform == "win32":
            _mci(f'open "{wav_path}" type waveaudio alias {self.ALIAS}')
            _mci(f"play {self.ALIAS}")
        elif sys.platform == "darwin":
            self._proc = subprocess.Popen(["afplay", wav_path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            self._proc = subprocess.Popen(["aplay", wav_path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.is_playing = True

    def mode(self) -> str:
        if not self.is_playing:
            return "stopped"
        if sys.platform == "win32":
            return _mci(f"status {self.ALIAS} mode").strip().lower()
        if self._proc is None or self._proc.poll() is not None:
            return "stopped"
        return "playing"

    def stop(self) -> None:
        if sys.platform == "win32":
            if self.is_playing or self._current_path:
                _mci(f"stop {self.ALIAS}")
                _mci(f"close {self.ALIAS}")
        elif self._proc is not None:
            if self._proc.poll() is None:
                self._proc.terminate()
            self._proc = None
        self.is_playing = False
        if self._current_path and os.path.exists(self._current_path):
            try:
                os.remove(self._current_path)
            except OSError:
                pass
        self._current_path = None
