"""8 Track Mixer.

Run with no arguments for the app, or render a saved song without opening it:
    main.py --render "Song name" output.wav
"""
import sys


def render_saved(name, output):
    from pathlib import Path
    from mixer import engine, project
    path = project.songs_dir() / name
    if not path.is_dir():
        raise SystemExit(f"No song called {name}")
    folder = project.SongFolder(path)
    song = folder.load()
    audio = {f: engine.load_audio(folder.audio / f) for f in song.files}
    ext = Path(output).suffix.lower()
    fmt = next((n for n, (e, _) in engine.EXPORT_FORMATS.items() if e == ext), None)
    if fmt is None:
        raise SystemExit(f"Cannot export {ext or 'a file with no extension'}")
    engine.export(song, audio, output, fmt)


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--render":
        render_saved(sys.argv[2], sys.argv[3])
    else:
        from mixer.app import App
        App().run()
