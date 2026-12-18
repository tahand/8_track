"""Audio engine: decoding, mixing, effects, playback and export.

Playback and export both run through Mixer.process(), so the exported file is
what you hear.
"""
import copy
import math
import os
import traceback
from pathlib import Path

import numpy as np
import sounddevice as sd
import soundfile as sf
import soxr
from scipy.signal import lfilter, sosfilt

SR = 44100
BLOCK = 1024
SUB = 64                  # dynamics are computed once per 64 samples
NSUB = BLOCK // SUB
SILENCE_DB = -60.0        # faders at the bottom are fully off
CEILING = 10 ** (-0.3 / 20)
_RAMP = np.arange(1, BLOCK + 1) / BLOCK
_IDX = np.arange(BLOCK)

# Fader taper: more travel around 0 dB.
_POS = np.array([0.0, 0.1, 0.3, 0.5, 0.75, 1.0])
_DB = np.array([SILENCE_DB, -40.0, -20.0, -10.0, 0.0, 10.0])


def db_to_pos(db):
    return np.interp(db, _DB, _POS)


def pos_to_db(pos):
    return np.interp(pos, _POS, _DB)


def db_to_gain(db):
    return np.where(np.asarray(db) <= SILENCE_DB, 0.0, 10.0 ** (np.asarray(db) / 20.0))


def load_audio(path):
    """Decode a file to float32 (frames, 1 or 2 channels) at SR."""
    data, rate = sf.read(str(path), dtype="float32", always_2d=True)
    data = data[:, :2]
    if rate != SR:
        data = soxr.resample(data, rate, SR)
    return np.ascontiguousarray(data, dtype=np.float32)


def ramp(old, new):
    """Per-sample glide from old to new, which avoids clicks when a control moves."""
    return new if old is None or old == new else old + (new - old) * _RAMP


# ---------------------------------------------------------------- EQ

def _biquad(kind, freq, gain_db=0.0, q=0.707):
    """RBJ cookbook biquad as one second-order section."""
    w = 2 * math.pi * freq / SR
    cw, alpha, a = math.cos(w), math.sin(w) / (2 * q), 10 ** (gain_db / 40)
    if kind == "highpass":
        b = [(1 + cw) / 2, -(1 + cw), (1 + cw) / 2]
        d = [1 + alpha, -2 * cw, 1 - alpha]
    elif kind == "peak":
        b = [1 + alpha * a, -2 * cw, 1 - alpha * a]
        d = [1 + alpha / a, -2 * cw, 1 - alpha / a]
    else:
        s = 1 if kind == "lowshelf" else -1
        r = 2 * math.sqrt(a) * alpha
        b = [a * ((a + 1) - s * (a - 1) * cw + r), 2 * s * a * ((a - 1) - s * (a + 1) * cw),
             a * ((a + 1) - s * (a - 1) * cw - r)]
        d = [(a + 1) + s * (a - 1) * cw + r, -2 * s * ((a - 1) + s * (a + 1) * cw),
             (a + 1) + s * (a - 1) * cw - r]
    return [v / d[0] for v in b + d]


def eq_sections(low_cut, low, mid, high):
    flat = [1.0, 0, 0, 1.0, 0, 0]
    return np.array([
        _biquad("highpass", low_cut) if low_cut >= 20 else flat,
        _biquad("lowshelf", 120, low) if low else flat,
        _biquad("peak", 1200, mid, 0.8) if mid else flat,
        _biquad("highshelf", 7000, high) if high else flat,
    ])


# ---------------------------------------------------------------- effects

class _Ring:
    """Fixed-length delay line; blocks must not be longer than the delay."""

    def __init__(self, size, shape=()):
        self.buf = np.zeros((size, *shape))
        self.pos = 0

    def swap(self, n, make):
        """Read the n oldest samples and replace them with make(old)."""
        idx = (self.pos + _IDX[:n]) % len(self.buf)
        old = self.buf[idx]
        self.buf[idx] = make(old)
        self.pos = (self.pos + n) % len(self.buf)
        return old


class Delay:
    def __init__(self):
        self.buf = np.zeros((SR * 2, 2))
        self.pos = 0

    def process(self, x, seconds, feedback):
        lag = min(max(int(seconds * SR), BLOCK), len(self.buf) - BLOCK)
        write = (self.pos + _IDX) % len(self.buf)
        y = self.buf[(write - lag) % len(self.buf)]
        self.buf[write] = x + y * min(feedback, 0.9)
        self.pos = (self.pos + BLOCK) % len(self.buf)
        return y


class Reverb:
    """Freeverb-style: parallel damped combs into series allpasses, per side."""
    COMBS = (1116, 1188, 1277, 1356, 1422, 1491, 1557, 1617)
    ALLPASSES = (556, 441, 341, 225)
    DAMP = 0.3

    def __init__(self):
        self.sides = [([[_Ring(n + s), np.zeros(1)] for n in self.COMBS],
                       [_Ring(n + s) for n in self.ALLPASSES]) for s in (0, 23)]

    def process(self, x, size):
        feedback = 0.7 + 0.27 * size
        mono = x.sum(axis=1) * 0.03
        out = np.empty((BLOCK, 2))
        for ch, (combs, allpasses) in enumerate(self.sides):
            wet = np.zeros(BLOCK)
            for comb in combs:
                def feed(old, comb=comb):
                    damped, comb[1] = lfilter([1 - self.DAMP], [1, -self.DAMP], old, zi=comb[1])
                    return mono + damped * feedback
                wet += comb[0].swap(BLOCK, feed)
            for ring in allpasses:
                for i in range(0, BLOCK, len(ring.buf)):
                    part = wet[i:i + len(ring.buf)].copy()
                    wet[i:i + len(part)] = ring.swap(len(part), lambda old: part + old * 0.5) - part
            out[:, ch] = wet
        return out


class Compressor:
    ATTACK = 1 - math.exp(-SUB / (0.010 * SR))
    RELEASE = 1 - math.exp(-SUB / (0.150 * SR))
    NODES = np.arange(NSUB + 1) * SUB

    def __init__(self):
        self.reduction = 0.0  # dB

    def process(self, x, threshold, ratio, makeup):
        if ratio <= 1.0 and self.reduction < 0.01:
            self.reduction = 0.0
            return x * 10 ** (makeup / 20) if makeup else x
        peaks = np.abs(x).reshape(NSUB, SUB, 2).max(axis=(1, 2))
        over = np.maximum(0, 20 * np.log10(np.maximum(peaks, 1e-6)) - threshold)
        nodes = [self.reduction]
        for target in (over * (1 - 1 / max(ratio, 1.0))).tolist():
            now = nodes[-1]
            nodes.append(now + (target - now) * (self.ATTACK if target > now else self.RELEASE))
        self.reduction = nodes[-1]
        gain = 10 ** ((makeup - np.interp(_IDX, self.NODES, nodes)) / 20)
        return x * gain[:, None]


class Limiter:
    """Brickwall limiter. Looks SUB samples ahead, so it delays audio by SUB."""
    RELEASE = 1 - math.exp(-SUB / (0.100 * SR))

    def __init__(self):
        self.held = np.zeros((SUB, 2))
        self.env = self.node = 1.0

    def process(self, x, enabled):
        data = np.concatenate([self.held, x])
        self.held = data[BLOCK:]
        peaks = np.abs(x).reshape(NSUB, SUB, 2).max(axis=(1, 2)).tolist()
        # Gain at each sub-block edge is the lower of its neighbours' limits, so
        # the straight line between edges never exceeds either limit.
        nodes = [self.node]
        for peak in peaks:
            need = CEILING / peak if enabled and peak > CEILING else 1.0
            env = min(need, self.env + (1 - self.env) * self.RELEASE)
            nodes.append(min(self.env, env))
            self.env = env
        self.node = nodes[-1]
        return data[:BLOCK] * np.interp(_IDX, Compressor.NODES, nodes)[:, None]


# ---------------------------------------------------------------- mixer

class _Channel:
    """Running state for one track."""

    def __init__(self):
        self.eq_key = None
        self.eq_state = np.zeros((4, 2, 2))
        self.comp = Compressor()
        self.gain = self.pan = self.reverb = self.delay = None

    def process(self, x, track, times, audible):
        """Return (post-fader stereo audio, reverb send, delay send)."""
        key = (track.low_cut, track.eq_low, track.eq_mid, track.eq_high)
        if key != self.eq_key:
            self.eq_key, self.sos = key, eq_sections(*key)
        x, self.eq_state = sosfilt(self.sos, x, axis=0, zi=self.eq_state)
        x = self.comp.process(x, track.comp_threshold, track.comp_ratio, track.comp_makeup)

        target = float(db_to_gain(track.volume)) if audible else 0.0
        gain, self.gain = ramp(self.gain, target), target
        pan, self.pan = ramp(self.pan, track.pan), track.pan
        if track.vol_auto:
            gain = gain * db_to_gain(volume_at(track.vol_auto, times))
        if track.pan_auto:
            pan = pan + pan_at(track.pan_auto, times)
        # Equal-power pan, unity gain at centre.
        angle = (np.clip(pan, -1, 1) + 1) * math.pi / 4
        left, right = gain * math.sqrt(2) * np.cos(angle), gain * math.sqrt(2) * np.sin(angle)
        x = np.column_stack([x[:, 0] * left, x[:, 1] * right])

        sends = []
        for name in ("reverb", "delay"):
            new = getattr(track, name)
            level = ramp(getattr(self, name), new)
            setattr(self, name, new)
            sends.append(x * (level[:, None] if isinstance(level, np.ndarray) else level))
        return x, sends[0], sends[1]


def volume_at(points, t):
    """Volume automation in dB at t. Straight on screen (fader travel) between points."""
    ts, vs = zip(*points)
    return pos_to_db(np.interp(t, ts, db_to_pos(vs)))


def pan_at(points, t):
    ts, vs = zip(*points)
    return np.interp(t, ts, vs)


class Mixer:
    def __init__(self, song, audio):
        self.song = song
        self.audio = audio  # file name -> decoded array
        self._seek = None
        self.reset(0)

    def reset(self, frame):
        self.pos = frame
        self.channels = [_Channel() for _ in self.song.tracks]
        self.reverb, self.delay, self.limiter = Reverb(), Delay(), Limiter()
        self.master = None
        self.peaks = [0.0] * len(self.channels)
        self.master_peaks = [0.0, 0.0]

    def seek(self, frame):
        """Safe to call from another thread; applied at the next block."""
        self._seek = max(0, int(frame))

    def _clip_audio(self, track):
        out = np.zeros((BLOCK, 2))
        for clip in track.clips:
            data = self.audio.get(clip.file)
            if data is None:
                continue
            start, skip = round(clip.start * SR), round(clip.offset * SR)
            length = min(round(clip.length * SR), len(data) - skip)
            a, b = max(self.pos, start), min(self.pos + BLOCK, start + length)
            if a >= b:
                continue
            part = data[a - start + skip:b - start + skip] * 10 ** (clip.gain / 20)
            if clip.fade_in > 0 or clip.fade_out > 0:
                t = (np.arange(a, b) - start) / SR
                env = np.ones(b - a)
                if clip.fade_in > 0:
                    env = np.minimum(env, t / clip.fade_in)
                if clip.fade_out > 0:
                    env = np.minimum(env, (length / SR - t) / clip.fade_out)
                part = part * np.clip(env, 0, 1)[:, None]
            out[a - self.pos:b - self.pos] += part  # mono broadcasts to both sides
        return out

    def process(self):
        """Render the next BLOCK frames as float32 stereo."""
        if self._seek is not None:
            frame, self._seek = self._seek, None
            self.reset(frame)
        song = self.song
        times = (self.pos + _IDX) / SR
        any_solo = any(t.solo for t in song.tracks)
        mix, to_reverb, to_delay = (np.zeros((BLOCK, 2)) for _ in range(3))
        for i, (track, channel) in enumerate(zip(song.tracks, self.channels)):
            audible = not track.mute and (track.solo or not any_solo)
            dry, rev, dly = channel.process(self._clip_audio(track), track, times, audible)
            mix += dry
            to_reverb += rev
            to_delay += dly
            self.peaks[i] = max(self.peaks[i], float(np.abs(dry).max()))
        mix += self.delay.process(to_delay, song.delay_time, song.delay_feedback)
        mix += self.reverb.process(to_reverb, song.reverb_size)
        target = float(db_to_gain(song.master))
        gain, self.master = ramp(self.master, target), target
        mix *= gain[:, None] if isinstance(gain, np.ndarray) else gain
        mix = self.limiter.process(mix, song.limiter)
        for ch in (0, 1):
            self.master_peaks[ch] = max(self.master_peaks[ch], float(np.abs(mix[:, ch]).max()))
        self.pos += BLOCK
        return mix.astype(np.float32)

    def take_peaks(self):
        """Peaks since the last call: ([per track], [left, right])."""
        result = self.peaks, self.master_peaks
        self.peaks, self.master_peaks = [0.0] * len(self.channels), [0.0, 0.0]
        return result


# ---------------------------------------------------------------- export

class Cancelled(Exception):
    pass


def render(song, audio, progress=lambda fraction: None):
    """Render the whole song, letting reverb and echoes ring out. Returns float32 stereo."""
    mixer = Mixer(copy.deepcopy(song), audio)
    end = math.ceil(song.end * SR)
    if not end:
        raise ValueError("There is no audio on the tracks yet.")
    max_tail = SR * 20 if any(t.reverb or t.delay for t in song.tracks) else 0
    blocks, done, quiet = [], 0, 0
    while done < end + SUB + max_tail and (done < end + SUB or quiet < SR * 2):
        block = mixer.process()
        quiet = 0 if np.abs(block).max() > 1e-4 else quiet + BLOCK
        blocks.append(block)
        done += BLOCK
        progress(min(1.0, done / end))
    data = np.concatenate(blocks)[SUB:]  # drop the limiter's look-ahead delay
    loud = np.flatnonzero(np.abs(data[end:]).max(axis=1) > 1e-4) if max_tail else []
    return data[:end + (loud[-1] + 1 if len(loud) else 0)]


EXPORT_FORMATS = {
    "WAV 24-bit": (".wav", dict(format="WAV", subtype="PCM_24")),
    "WAV 16-bit (CD)": (".wav", dict(format="WAV", subtype="PCM_16")),
    "WAV 32-bit float": (".wav", dict(format="WAV", subtype="FLOAT")),
    "MP3 320 kbps": (".mp3", dict(format="MP3", subtype="MPEG_LAYER_III",
                                  bitrate_mode="CONSTANT", compression_level=0.0)),
    "FLAC 24-bit": (".flac", dict(format="FLAC", subtype="PCM_24")),
    "OGG Vorbis": (".ogg", dict(format="OGG", subtype="VORBIS", compression_level=0.2)),
}


def export(song, audio, path, fmt, normalize=False, progress=lambda fraction: None):
    data = render(song, audio, progress)
    peak = float(np.abs(data).max())
    if normalize and peak > 0:
        data = data * (10 ** (-1 / 20) / peak)
    options = EXPORT_FORMATS[fmt][1]
    if options["subtype"] == "PCM_16":  # dither
        rng = np.random.default_rng(0)
        data = data + (rng.random(data.shape, np.float32) - rng.random(data.shape, np.float32)) / 32768
    if options["subtype"] != "FLOAT":
        data = np.clip(data, -1, 1)
    tmp = Path(str(path) + ".part")
    try:
        with sf.SoundFile(str(tmp), "w", samplerate=SR, channels=2, **options) as out:
            # Small chunks: libsndfile's Vorbis encoder overflows the stack on big writes.
            for i in range(0, len(data), 4096):
                out.write(data[i:i + 4096])
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


# ---------------------------------------------------------------- playback

class Player:
    def __init__(self, mixer):
        self.mixer = mixer
        self.stream = None
        self.start_time = 0.0
        self.error = None

    @property
    def playing(self):
        return self.stream is not None

    @property
    def time(self):
        """Where the listener is, in seconds."""
        if not self.playing or self.mixer._seek is not None:
            return self.start_time
        return max(self.start_time, self.mixer.pos / SR - self.stream.latency)

    def seek(self, seconds):
        self.start_time = max(0.0, seconds)
        self.mixer.seek(self.start_time * SR)

    def play(self):
        if self.playing:
            return
        self.error = None
        self.mixer.seek(self.start_time * SR)
        sd._terminate()  # rescan, so newly plugged-in headphones are found
        sd._initialize()
        stream = sd.OutputStream(samplerate=SR, blocksize=BLOCK, channels=2, dtype="float32",
                                 latency=0.15, callback=self._callback)
        stream.start()
        self.stream = stream

    def stop(self):
        if self.playing:
            self.start_time = self.time
            stream, self.stream = self.stream, None
            stream.abort()
            stream.close()

    def _callback(self, out, frames, _time, _status):
        try:
            out[:] = np.clip(self.mixer.process(), -1, 1)
        except Exception:
            self.error = traceback.format_exc()
            out.fill(0)
            raise sd.CallbackAbort
