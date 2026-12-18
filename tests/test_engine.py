import sys
import tempfile
import time
import unittest
from pathlib import Path

import numpy as np
import soundfile as sf

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from mixer import engine as e
from mixer.project import Clip, Song, SongFolder, clean_name


def tone(seconds=2.0, freq=440, amp=0.25):
    return (amp * np.sin(2 * np.pi * freq * np.arange(int(seconds * e.SR)) / e.SR)).astype(np.float32)[:, None]


def song_with(data, **track):
    song = Song()
    song.tracks[0].clips = [Clip("a", length=len(data) / e.SR)]
    for k, v in track.items():
        setattr(song.tracks[0], k, v)
    return song


def rms(x):
    return float(np.sqrt(np.mean(np.square(x))))


class EngineTests(unittest.TestCase):
    def mix(self, data=None, **track):
        data = tone() if data is None else data
        return e.render(song_with(data, **track), {"a": data})

    def test_flat_mix_is_identical_to_source(self):
        data = tone()
        out = self.mix(data)
        self.assertEqual(out.shape, (len(data), 2))
        np.testing.assert_allclose(out, np.repeat(data, 2, axis=1), atol=1e-6)

    def test_volume_automation_changes_over_time(self):
        out = self.mix(vol_auto=[[0.5, 0.0], [1.0, -20.0]])
        ref = rms(tone())
        self.assertAlmostEqual(rms(out[:20000]) / ref, 1.0, places=2)
        self.assertAlmostEqual(rms(out[50000:]) / ref, 0.1, places=2)

    def test_pan_automation_moves_left_to_right(self):
        out = self.mix(pan_auto=[[0.9, -1.0], [1.1, 1.0]])
        a, b = out[:30000], out[60000:]
        self.assertLess(rms(a[:, 1]), 1e-6)
        self.assertGreater(rms(a[:, 0]), 0.1)
        self.assertLess(rms(b[:, 0]), 1e-6)
        self.assertGreater(rms(b[:, 1]), 0.1)

    def test_mute_solo_and_fader_off(self):
        self.assertEqual(np.abs(self.mix(mute=True)).max(), 0)
        self.assertEqual(np.abs(self.mix(volume=-60.0)).max(), 0)
        data = tone()
        song = song_with(data)
        song.tracks[1].solo = True
        self.assertEqual(np.abs(e.render(song, {"a": data})).max(), 0)

    def test_eq_response(self):
        for setting, freq, gain in (("eq_low", 40, 12), ("eq_mid", 1200, -12), ("eq_high", 15000, 12)):
            data = tone(freq=freq, amp=0.1)
            change = 20 * np.log10(rms(self.mix(data, **{setting: gain})[20000:]) / rms(data[20000:]))
            self.assertAlmostEqual(change, gain, delta=1.0, msg=setting)
        self.assertLess(rms(self.mix(tone(freq=30), low_cut=200.0)[20000:]), 0.01)

    def test_compressor_reduces_by_ratio(self):
        out = self.mix(tone(amp=1.0), comp_threshold=-20.0, comp_ratio=4.0)
        self.assertAlmostEqual(20 * np.log10(np.abs(out[40000:]).max()), -15, delta=0.7)

    def test_limiter_never_exceeds_ceiling(self):
        noise = np.random.default_rng(1).normal(0, 1, (e.SR, 2)).astype(np.float32)
        noise[::5000] = 20
        self.assertLessEqual(np.abs(self.mix(noise)).max(), e.CEILING + 1e-6)

    def test_delay_timing_and_tail(self):
        click = np.zeros((e.SR // 10, 1), np.float32)
        click[0] = 0.5
        out = self.mix(click, delay=1.0)
        lag = int(0.35 * e.SR)
        self.assertAlmostEqual(out[lag, 0], 0.5, places=3)
        self.assertAlmostEqual(out[2 * lag, 0], 0.175, places=3)

    def test_reverb_is_sane_and_decays(self):
        noise = np.random.default_rng(1).normal(0, 0.1, (e.SR, 1)).astype(np.float32)
        wet = self.mix(noise, reverb=1.0)
        added = rms(wet[20000:e.SR] - noise[20000:])
        print(f"\nreverb level vs dry: {20 * np.log10(added / 0.1):.1f} dB, tail {len(wet) / e.SR - 1:.1f}s")
        self.assertTrue(0.02 < added < 0.2)
        self.assertGreater(len(wet), e.SR * 1.3)
        self.assertLess(len(wet), e.SR * 10)

    def test_clip_position_trim_and_fades(self):
        data = np.ones((e.SR, 1), np.float32) * 0.5
        song = Song()
        song.tracks[3].clips = [Clip("a", start=1, offset=0.25, length=0.5, fade_in=0.1, fade_out=0.1)]
        out = e.render(song, {"a": data})[:, 0]
        self.assertEqual(len(out), int(1.5 * e.SR))
        self.assertEqual(np.abs(out[:e.SR]).max(), 0)
        self.assertAlmostEqual(out[e.SR + 2205], 0.25, places=2)
        self.assertAlmostEqual(out[e.SR + 11025], 0.5, places=3)
        self.assertLess(out[-1], 0.01)

    def test_missing_audio_is_silent(self):
        self.assertEqual(np.abs(e.render(song_with(tone()), {})).max(), 0)

    def test_realtime_headroom(self):
        data = np.repeat(tone(5), 2, axis=1)
        song = Song()
        for t in song.tracks:
            t.clips = [Clip("a", length=5)]
            t.low_cut, t.eq_low, t.eq_mid, t.eq_high, t.comp_ratio = 80.0, 3.0, 3.0, 3.0, 4.0
            t.reverb = t.delay = 0.3
            t.vol_auto, t.pan_auto = [[0, 0], [5, -10]], [[0, -1], [5, 1]]
        mixer = e.Mixer(song, {"a": data})
        worst, t0 = 0, time.perf_counter()
        for _ in range(200):
            t = time.perf_counter()
            mixer.process()
            worst = max(worst, time.perf_counter() - t)
        load = (time.perf_counter() - t0) / (200 * e.BLOCK / e.SR)
        print(f"\n8 tracks, everything on: {load:.0%} of real time, worst block {worst * 1000:.1f} ms of 23.2")
        self.assertLess(load, 0.6)


class FileTests(unittest.TestCase):
    def test_export_and_reload_every_format(self):
        data = tone()
        with tempfile.TemporaryDirectory() as tmp:
            for fmt, (ext, _) in e.EXPORT_FORMATS.items():
                path = Path(tmp) / ("mix" + ext)
                e.export(song_with(data), {"a": data}, path, fmt, normalize=True)
                back = e.load_audio(path)
                self.assertAlmostEqual(len(back) / e.SR, 2.0, delta=0.06, msg=fmt)
                self.assertAlmostEqual(float(np.abs(back[5000:-5000]).max()), 10 ** (-1 / 20), delta=0.03, msg=fmt)
                path.unlink()
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_resamples_to_project_rate(self):
        with tempfile.TemporaryDirectory() as tmp:
            sf.write(f"{tmp}/a.wav", np.zeros(48000), 48000)
            self.assertEqual(len(e.load_audio(f"{tmp}/a.wav")), e.SR)

    def test_project_round_trip_and_import(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "x.wav"
            src.write_bytes(b"one")
            folder = SongFolder(Path(tmp) / "Söng")
            self.assertEqual([folder.import_file(src), folder.import_file(src)], ["x.wav", "x.wav"])
            src.write_bytes(b"two")
            self.assertEqual(folder.import_file(src), "x (2).wav")
            song = song_with(tone(), pan_auto=[[0.0, -1.0]], mute=True, name="Väx")
            folder.save(song)
            self.assertEqual(folder.load(), song)

    def test_clean_name(self):
        self.assertEqual(clean_name(' ../My: Song?. '), "..My Song")
        self.assertEqual(clean_name(".."), "")
        self.assertEqual(clean_name("con"), "")


if __name__ == "__main__":
    unittest.main()
