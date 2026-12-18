"""Songs on disk and the data model for a mix.

songs/<Song name>/audio/        the source audio files
songs/<Song name>/exports/      finished mixes
songs/<Song name>/project.json  mixer settings
"""
import json
import os
import re
import shutil
import sys
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

NUM_TRACKS = 8
AUDIO_EXTS = (".wav", ".mp3", ".flac", ".ogg", ".opus", ".aif", ".aiff", ".au", ".caf", ".w64")
RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"{p}{n}" for p in ("COM", "LPT") for n in range(1, 10))}


@dataclass
class Clip:
    file: str = ""         # file name inside the song's audio folder
    start: float = 0.0     # position on the timeline, seconds
    offset: float = 0.0    # seconds trimmed from the front of the file
    length: float = 0.0    # seconds played
    gain: float = 0.0      # dB
    fade_in: float = 0.0   # seconds
    fade_out: float = 0.0  # seconds

    @property
    def end(self):
        return self.start + self.length


@dataclass
class Track:
    name: str = ""
    volume: float = 0.0      # dB
    pan: float = 0.0         # -1 left .. +1 right
    mute: bool = False
    solo: bool = False
    low_cut: float = 0.0     # Hz, 0 = off
    eq_low: float = 0.0      # dB
    eq_mid: float = 0.0
    eq_high: float = 0.0
    comp_threshold: float = -18.0
    comp_ratio: float = 1.0  # 1 = off
    comp_makeup: float = 0.0
    reverb: float = 0.0      # send, 0..1
    delay: float = 0.0       # send, 0..1
    clips: list = field(default_factory=list)
    # Automation: sorted [seconds, value] pairs, added to the fader / pan setting.
    vol_auto: list = field(default_factory=list)
    pan_auto: list = field(default_factory=list)


@dataclass
class Song:
    master: float = 0.0
    limiter: bool = True
    reverb_size: float = 0.5
    delay_time: float = 0.35
    delay_feedback: float = 0.35
    tracks: list = field(default_factory=list)

    def __post_init__(self):
        while len(self.tracks) < NUM_TRACKS:
            self.tracks.append(Track(name=f"Track {len(self.tracks) + 1}"))

    @property
    def end(self):
        return max((c.end for t in self.tracks for c in t.clips), default=0.0)

    @property
    def files(self):
        return {c.file for t in self.tracks for c in t.clips}

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, data):
        tracks = []
        for raw in data.get("tracks", [])[:NUM_TRACKS]:
            track = _build(Track, raw)
            track.clips = [_build(Clip, c) for c in raw.get("clips", [])]
            for lane in ("vol_auto", "pan_auto"):
                setattr(track, lane, sorted([float(t), float(v)] for t, v in raw.get(lane, [])))
            tracks.append(track)
        song = _build(cls, data)
        song.tracks = tracks
        song.__post_init__()
        return song


def _build(cls, raw):
    """Create cls from a dict, ignoring unknown keys and coercing simple values."""
    out = cls()
    for f in fields(cls):
        if f.name in raw and f.type in (str, float, bool):
            setattr(out, f.name, f.type(raw[f.name]))
    return out


def songs_dir():
    """The songs folder sits next to the exe, or next to main.py when run from source."""
    if getattr(sys, "frozen", False):
        base = Path(sys.executable).resolve().parent
    else:
        base = Path(__file__).resolve().parent.parent
    path = base / "songs"
    path.mkdir(exist_ok=True)
    return path


def list_songs(root):
    return sorted((p.name for p in Path(root).iterdir() if p.is_dir()), key=str.lower)


def clean_name(name):
    """Turn user input into a safe Windows folder name ('' if nothing is left)."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", name).strip().rstrip(". ")[:100].rstrip(". ")
    return "" if name.split(".")[0].strip().upper() in RESERVED else name


class SongFolder:
    def __init__(self, path):
        self.path = Path(path)
        self.name = self.path.name
        self.audio = self.path / "audio"
        self.exports = self.path / "exports"
        self.project = self.path / "project.json"
        self.audio.mkdir(parents=True, exist_ok=True)
        self.exports.mkdir(exist_ok=True)

    def load(self):
        if not self.project.exists():
            return Song()
        return Song.from_dict(json.loads(self.project.read_text(encoding="utf-8")))

    def save(self, song):
        tmp = self.project.with_suffix(".tmp")
        tmp.write_text(json.dumps(song.to_dict(), indent=2), encoding="utf-8")
        os.replace(tmp, self.project)

    def audio_files(self):
        return sorted((p.name for p in self.audio.iterdir() if p.suffix.lower() in AUDIO_EXTS), key=str.lower)

    def import_file(self, src):
        """Copy src into the audio folder and return its name there."""
        src = Path(src)
        if src.resolve().parent == self.audio.resolve():
            return src.name
        dest, n = self.audio / src.name, 2
        while dest.exists():
            if dest.stat().st_size == src.stat().st_size and dest.read_bytes() == src.read_bytes():
                return dest.name  # already imported
            dest = self.audio / f"{src.stem} ({n}){src.suffix}"
            n += 1
        shutil.copy2(src, dest)
        return dest.name
