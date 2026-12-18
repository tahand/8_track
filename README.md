# 8 Track Mixer

An 8-track song mixer for Windows. Add audio files, change volume and pan over time on each track, add
effects, and export a final mix.

## Build the exe

Needs Python 3.11 or newer.

    build.bat

This creates `dist\8TrackMixer.exe`. Songs are kept in a `songs` folder next to the exe, so move the two
together. Rebuilding does not touch your songs.

To run from source instead, use `.venv\Scripts\python main.py`. That uses the `songs` folder in this
directory, not the one in `dist`.

## Song folders

    songs/
      My Song/
        audio/         source files (added files are copied here)
        exports/       finished mixes
        project.json   mixer settings

WAV, MP3, FLAC, OGG, Opus and AIFF files work. M4A/AAC does not; convert those first.

## Mixing

- **Clips**: drag to move (also between tracks), drag the ends to trim, double-click for start, gain and fades.
- **Volume over time / Pan over time**: click a track to add points and drag them. Double-click a point for exact
  values, right-click to delete it. The line is added to the track's Vol or Pan slider, so the slider still moves
  the whole track.
- **FX**: low cut, 3-band EQ, compressor, reverb and echo for each track.
- **Master**: volume, limiter, reverb size, echo time and repeats.
- **Export Mix**: WAV (16, 24 or 32-bit), MP3, FLAC or OGG, at 44.1 kHz.

| Key | Action |
| --- | --- |
| Space | Play / stop |
| Home | Back to start |
| S | Split the selected clip at the playhead |
| Ctrl+D / Delete | Duplicate / delete the selected clip |
| Ctrl+Z / Ctrl+Y | Undo / redo |
| Ctrl+S | Save |

## Tests

    .venv\Scripts\python -m unittest discover tests
