"""Main window."""
import copy
import ctypes
import os
import queue
import threading
import tkinter as tk
import traceback
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk

from . import engine
from .project import AUDIO_EXTS, NUM_TRACKS, Clip, Song, SongFolder, clean_name, list_songs, songs_dir
from .timeline import Timeline, make_peaks
from .widgets import (ACCENT, BG, COLORS, DIM, FONT, PANEL, SMALL, TEXT, WARN, Meter, Slider, button, fmt_db, fmt_pan,
                      fmt_time)

APP = "8 Track Mixer"
OFF, ON = "#2d323c", "#2f6db3"  # toggle button colours


def percent(v):
    return f"{round(v * 100)}%"


class App:
    def __init__(self, root_dir=None):
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (AttributeError, OSError):
            pass
        self.root = tk.Tk()
        self.root.title(APP)
        self.root.configure(bg=BG)
        self.s = self.root.winfo_fpixels("1i") / 96
        self.songs = Path(root_dir) if root_dir else songs_dir()
        self.folder = None
        self.song = Song()
        self.audio, self.peaks, self.missing = {}, {}, set()
        self.player = engine.Player(engine.Mixer(self.song, self.audio))
        self.undo_stack, self.redo_stack = [], []
        self.snapshot = self.saved = self.song.to_dict()
        self.results = queue.Queue()  # callables sent from worker threads to the UI
        self.generation = 0           # drops results that belong to a song we left
        self.pending = 0
        self.exporting = False
        self.sliders, self.fx_windows = [], {}
        self._style()
        self._build()
        self._keys()
        self.root.report_callback_exception = self._crash
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self._enable(False)
        names = list_songs(self.songs)
        if names:
            self.root.after(50, lambda: self.open_song(names[0]))
        else:
            self.status("Click New Song to start. Each song gets its own folder inside the songs folder.")
        self._tick()

    def run(self):
        self.root.mainloop()

    # -- layout --------------------------------------------------------
    def _style(self):
        st = ttk.Style(self.root)
        st.theme_use("clam")
        st.configure("TCombobox", fieldbackground=OFF, background=OFF, foreground=TEXT, arrowcolor=TEXT,
                     bordercolor="#454c5a", lightcolor=OFF, darkcolor=OFF)
        st.map("TCombobox", fieldbackground=[("readonly", OFF)], foreground=[("readonly", TEXT)],
               selectbackground=[("readonly", OFF)], selectforeground=[("readonly", TEXT)])
        st.configure("Horizontal.TScrollbar", background="#3a404c", troughcolor=BG, bordercolor=BG, arrowcolor=TEXT,
                     lightcolor="#3a404c", darkcolor="#3a404c")
        st.configure("Horizontal.TProgressbar", background=ACCENT, troughcolor="#101216", bordercolor=BG)
        self.root.option_add("*TCombobox*Listbox.background", OFF)
        self.root.option_add("*TCombobox*Listbox.foreground", TEXT)

    def _build(self):
        s, root = self.s, self.root
        width = min(int(1380 * s), root.winfo_screenwidth() - 40)
        height = min(int(800 * s), root.winfo_screenheight() - int(100 * s))
        root.geometry(f"{width}x{height}+20+20")
        root.minsize(min(int(1080 * s), width), min(int(600 * s), height))
        self.song_buttons = []  # disabled until a song is open

        def tool(parent, text, command, side="left", song=True, **kw):
            b = button(parent, text, command, **kw)
            b.pack(side=side, padx=3)
            if song:
                self.song_buttons.append(b)
            return b

        bar = tk.Frame(root, bg=PANEL, padx=8, pady=7)
        bar.pack(side="top", fill="x")
        tk.Label(bar, text="Song", bg=PANEL, fg=DIM, font=FONT).pack(side="left")
        self.song_box = ttk.Combobox(bar, state="readonly", width=22, font=FONT, takefocus=0,
                                     postcommand=lambda: self.song_box.configure(values=list_songs(self.songs)))
        self.song_box.pack(side="left", padx=5)
        self.song_box.bind("<<ComboboxSelected>>", self._song_picked)
        tool(bar, "New Song", self.new_song, song=False)
        tool(bar, "Save", self.save)
        tool(bar, "Folder", lambda: os.startfile(self.folder.path))
        tk.Frame(bar, bg=PANEL, width=int(14 * s)).pack(side="left")
        tool(bar, "|<", lambda: self.seek(0))
        self.play_button = tool(bar, "Play", self.toggle_play, bg=ACCENT, fg="#08121f", width=6)
        self.clock = tk.Label(bar, text="0:00.0 / 0:00.0", bg=PANEL, fg=TEXT, font=("Consolas", 12), width=17)
        self.clock.pack(side="left", padx=6)
        tool(bar, "+ Add Audio", lambda: self.browse(None))
        tool(bar, "Export Mix", self.export_dialog, side="right", bg="#3f9d5f", fg="#ffffff")
        tool(bar, "Fit", lambda: self.timeline.fit(), side="right")
        tool(bar, "+", lambda: self.timeline.zoom(1.5), side="right")
        tool(bar, "-", lambda: self.timeline.zoom(1 / 1.5), side="right")
        tk.Label(bar, text="Zoom", bg=PANEL, fg=DIM, font=FONT).pack(side="right")

        modes = tk.Frame(root, bg=BG, padx=8, pady=5)
        modes.pack(side="top", fill="x")
        tk.Label(modes, text="Edit", bg=BG, fg=DIM, font=FONT).pack(side="left", padx=(0, 4))
        self.mode_buttons = {
            mode: tool(modes, text, lambda m=mode: self.set_mode(m), song=False)
            for mode, text in (("clips", "Clips"), ("volume", "Volume over time"), ("pan", "Pan over time"))}
        self.hint = tk.Label(modes, bg=BG, fg=DIM, font=SMALL, anchor="w")
        self.hint.pack(side="left", padx=10)

        self.status_label = tk.Label(root, bg=BG, fg=DIM, font=SMALL, anchor="w", padx=8, pady=2)
        self.status_label.pack(side="bottom", fill="x")
        self._build_master()

        body = tk.Frame(root, bg=BG)
        body.pack(side="top", fill="both", expand=True)
        self.headers = tk.Frame(body, bg=BG, width=int(330 * s))
        self.headers.pack(side="left", fill="y")
        right = tk.Frame(body, bg=BG)
        right.pack(side="left", fill="both", expand=True)
        scroll = ttk.Scrollbar(right, orient="horizontal")
        scroll.pack(side="bottom", fill="x")
        self.timeline = Timeline(right, self, s, int(22 * s))
        self.timeline.pack(side="top", fill="both", expand=True)
        self.timeline.on_scroll = scroll.set
        scroll.configure(command=self.timeline.scrollbar)
        self.rows = [self._build_row(i) for i in range(NUM_TRACKS)]
        self.timeline.bind("<Configure>", self._resize)
        self.set_mode("clips")

    def slider(self, parent, label, owner, attr, lo=0.0, hi=1.0, default=0.0, fmt=percent, **kw):
        """A slider for an attribute. owner() is looked up each time because undo replaces the song."""
        w = Slider(parent, label, lambda: getattr(owner(), attr), lambda v: setattr(owner(), attr, v),
                   self.commit, lo, hi, default, fmt, scale=self.s, **kw)
        self.sliders.append(w)
        return w

    def _build_row(self, i):
        row = tk.Frame(self.headers, bg=PANEL)
        tk.Frame(row, bg=COLORS[i], width=int(5 * self.s)).pack(side="left", fill="y")
        inner = tk.Frame(row, bg=PANEL, padx=6)
        inner.pack(side="left", fill="both", expand=True)
        top = tk.Frame(inner, bg=PANEL)
        top.pack(side="top", fill="x", pady=(3, 0))
        name = tk.Entry(top, bg="#2a2e37", fg=TEXT, insertbackground=TEXT, relief="flat", font=FONT, width=14,
                        disabledbackground="#2a2e37", disabledforeground=DIM)
        name.insert(0, self.song.tracks[i].name)
        name.pack(side="left", fill="x", expand=True, padx=(0, 5))
        name.bind("<FocusOut>", lambda e: self.commit())
        name.bind("<Return>", lambda e: self.timeline.focus_set())

        def toggle(attr):
            track = self.song.tracks[i]
            setattr(track, attr, not getattr(track, attr))
            self.commit()
            self.refresh()
        small = dict(padx=6, pady=0, font=SMALL)
        buttons = {
            "mute": button(top, "M", lambda: toggle("mute"), **small),
            "solo": button(top, "S", lambda: toggle("solo"), **small),
            "fx": button(top, "FX", lambda: self.open_fx(i), **small),
            "add": button(top, "+ Audio", lambda: self.add_menu(i), **small),
        }
        for b in buttons.values():
            b.pack(side="left", padx=1)
        self.song_buttons += [*buttons.values(), name]
        faders = tk.Frame(inner, bg=PANEL)
        faders.pack(side="top", fill="x")
        self.slider(faders, "Vol", lambda: self.song.tracks[i], "volume", fmt=fmt_db, fader=True, width=165,
                    label_width=22).pack(side="left", fill="x", expand=True)
        self.slider(faders, "Pan", lambda: self.song.tracks[i], "pan", -1, 1, fmt=fmt_pan, width=135, label_width=26,
                    value_width=40).pack(side="left", padx=(6, 0))
        meter = Meter(inner, scale=self.s)
        meter.pack(side="top", fill="x", pady=(1, 0))
        return dict(frame=row, name=name, meter=meter, **buttons)

    def _build_master(self):
        def song():
            return self.song
        bar = tk.Frame(self.root, bg=PANEL, padx=8, pady=6)
        bar.pack(side="bottom", fill="x")
        tk.Label(bar, text="MASTER", bg=PANEL, fg=TEXT, font=("Segoe UI", 9, "bold")).pack(side="left", padx=(0, 8))
        self.slider(bar, "Vol", song, "master", fmt=fmt_db, fader=True, width=190, label_width=22).pack(side="left")
        self.master_meter = Meter(bar, 2, self.s, width=110, height=12)
        self.master_meter.pack(side="left", padx=8)
        self.limiter_button = button(bar, "Limiter", self._toggle_limiter, font=SMALL, pady=1)
        self.limiter_button.pack(side="left", padx=4)
        self.song_buttons.append(self.limiter_button)
        self.slider(bar, "Reverb size", song, "reverb_size", default=0.5, width=180, label_width=62,
                    value_width=34).pack(side="left", padx=8)
        self.slider(bar, "Echo time", song, "delay_time", 0.06, 1.5, 0.35, lambda v: f"{v * 1000:.0f} ms", width=190,
                    label_width=56).pack(side="left", padx=8)
        self.slider(bar, "Echo repeats", song, "delay_feedback", 0, 0.9, 0.35, width=190, label_width=70,
                    value_width=34).pack(side="left", padx=8)

    def _resize(self, _):
        tl = self.timeline
        tl.row_h = max(int(54 * self.s), (tl.winfo_height() - tl.ruler) // NUM_TRACKS)
        for i, row in enumerate(self.rows):
            row["frame"].place(x=0, y=tl.ruler + i * tl.row_h, relwidth=1, height=tl.row_h - 1)
        tl.redraw()

    def _keys(self):
        def key(seq, action):
            def run(_):
                # Leave typing alone, and ignore shortcuts while no song is open.
                if self.folder and not isinstance(self.root.focus_get(), tk.Entry):
                    action()
                    return "break"
            self.root.bind(seq, run)
        key("<space>", self.toggle_play)
        key("<Home>", lambda: self.seek(0))
        key("<Delete>", self.timeline.delete_selected)
        key("<Control-z>", self.undo)
        key("<Control-y>", self.redo)
        key("<Control-d>", self.timeline.duplicate_selected)
        key("s", self.timeline.split_selected)
        self.root.bind("<Control-s>", lambda e: self.folder and self.save())

    # -- state ---------------------------------------------------------
    def status(self, text, error=False):
        self.status_label.configure(text=text, fg=WARN if error else DIM)

    def _enable(self, on):
        for b in self.song_buttons:
            b.configure(state="normal" if on else "disabled")

    def _read_names(self):
        for track, row in zip(self.song.tracks, self.rows):
            track.name = row["name"].get()

    def commit(self):
        """Record an undo step if anything changed."""
        if not self.folder:
            return
        self._read_names()
        now = self.song.to_dict()
        if now != self.snapshot:
            self.undo_stack = self.undo_stack[-199:] + [self.snapshot]
            self.redo_stack = []
            self.snapshot = now
            self._title()

    def undo(self):
        self.commit()
        self._step(self.undo_stack, self.redo_stack)

    def redo(self):
        self.commit()
        self._step(self.redo_stack, self.undo_stack)

    def _step(self, source, dest):
        if source and not self.timeline.drag:
            dest.append(self.snapshot)
            self.snapshot = source.pop()
            self.song = Song.from_dict(self.snapshot)
            self.player.mixer.song = self.song
            self.timeline.selected = None
            self.refresh()
            self.load_files()

    def _title(self):
        star = "*" if self.snapshot != self.saved else ""
        self.root.title(f"{star}{self.folder.name} - {APP}" if self.folder else APP)

    def refresh(self):
        """Show the current song state in every control."""
        self.sliders = [w for w in self.sliders if w.winfo_exists()]
        for w in self.sliders:
            w.refresh()
        for track, row in zip(self.song.tracks, self.rows):
            if row["name"].get() != track.name:
                row["name"].delete(0, "end")
                row["name"].insert(0, track.name)
            row["mute"].configure(bg=WARN if track.mute else OFF)
            row["solo"].configure(bg="#c9a227" if track.solo else OFF)
        self._refresh_fx()
        self.limiter_button.configure(bg=ON if self.song.limiter else OFF)
        self.timeline.redraw()
        self._title()

    def _refresh_fx(self):
        """Light the FX button on tracks that use effects."""
        for t, row in zip(self.song.tracks, self.rows):
            active = any((t.low_cut >= 20, t.eq_low, t.eq_mid, t.eq_high, t.comp_ratio > 1, t.comp_makeup, t.reverb,
                          t.delay))
            if row["fx"]["bg"] != (ON if active else OFF):
                row["fx"].configure(bg=ON if active else OFF)

    def _toggle_limiter(self):
        self.song.limiter = not self.song.limiter
        self.commit()
        self.refresh()

    def set_mode(self, mode):
        self.timeline.mode = mode
        for m, b in self.mode_buttons.items():
            b.configure(bg=ON if m == mode else OFF)
        self.hint.configure(text={
            "clips": "Drag to move, drag the ends to trim, double-click for gain and fades, right-click for more. "
                     "Ctrl+wheel zooms.",
            "volume": "Click a track to add a point, drag to shape. Dashed line = same as the Vol fader. "
                      "Right-click a point to delete it.",
            "pan": "Click a track to add a point. Up = left, down = right, dashed line = same as the Pan slider. "
                   "Right-click a point to delete it.",
        }[mode])
        self.timeline.redraw()

    # -- songs ---------------------------------------------------------
    def _confirm_leave(self):
        """Offer to save. False means stay."""
        self.commit()
        if not self.folder or self.snapshot == self.saved:
            return True
        answer = messagebox.askyesnocancel(APP, f"Save changes to {self.folder.name}?")
        return answer is False or (answer is True and self.save())

    def _song_picked(self, _):
        name = self.song_box.get()
        self.timeline.focus_set()
        current = self.folder.name if self.folder else ""
        if name != current:
            if self._confirm_leave():
                self.open_song(name)
            else:
                self.song_box.set(current)

    def new_song(self):
        raw = simpledialog.askstring("New Song", "Song name:", parent=self.root)
        if raw is None:
            return
        name = clean_name(raw)
        if not name:
            messagebox.showerror(APP, "That name can't be used for a folder. Try another.")
        elif (self.songs / name).exists():
            messagebox.showerror(APP, f"There is already a song called {name}.")
        elif self._confirm_leave():
            self.open_song(name)
            if self.folder and self.folder.name == name:
                self.save()

    def open_song(self, name):
        try:
            folder = SongFolder(self.songs / name)
            song = folder.load()
        except Exception as err:
            messagebox.showerror(APP, f"Could not open {name}.\n\n{err}")
            self.song_box.set(self.folder.name if self.folder else "")
            return
        self.stop()
        for w in self.fx_windows.values():
            w.destroy()
        self.generation += 1
        self.pending = 0
        self.folder, self.song = folder, song
        self.audio, self.peaks, self.missing = {}, {}, set()
        self.player = engine.Player(engine.Mixer(song, self.audio))
        self.undo_stack, self.redo_stack = [], []
        self.snapshot = self.saved = song.to_dict()
        self.timeline.selected = None
        self.song_box.set(name)
        self._enable(True)
        self.refresh()
        self.status(f"Opened {name}")
        self.load_files()
        self.timeline.fit()

    def save(self):
        self.commit()
        try:
            self.folder.save(self.song)
        except OSError as err:
            messagebox.showerror(APP, f"Could not save.\n\n{err}")
            return False
        self.saved = self.snapshot
        self._title()
        self.status(f"Saved {self.folder.name}")
        return True

    # -- audio files ---------------------------------------------------
    def _work(self, job, done):
        """Run job() on a thread, then done(result, error) on the UI thread."""
        generation = self.generation
        self.pending += 1

        def finish(result, error):
            if generation == self.generation:
                self.pending -= 1
                done(result, error)

        def run():
            try:
                result, error = job(), None
            except Exception as err:
                result, error = None, err
            self.results.put(lambda: finish(result, error))
        threading.Thread(target=run, daemon=True).start()

    def load_files(self):
        """Decode every file the song uses that is not in memory yet."""
        wanted = [f for f in sorted(self.song.files) if f not in self.audio and f not in self.missing]
        if not wanted:
            return
        folder = self.folder

        def job():  # one file at a time, to keep memory use down
            out = []
            for name in wanted:
                try:
                    data = engine.load_audio(folder.audio / name)
                    out.append((name, data, make_peaks(data)))
                except Exception:
                    out.append((name, None, None))
            return out

        def done(result, _error):
            for name, data, peaks in result or []:
                if data is None:
                    self.missing.add(name)
                else:
                    self.audio[name], self.peaks[name] = data, peaks
            if self.missing:
                self.status("Could not read from the audio folder: " + ", ".join(sorted(self.missing)), True)
            else:
                self.status(f"Opened {folder.name}")
            self.timeline.redraw()
        self.status("Loading audio...")
        self._work(job, done)

    def file_length(self, name, default):
        data = self.audio.get(name)
        return default if data is None else len(data) / engine.SR

    def add_menu(self, i):
        menu = tk.Menu(self.root, tearoff=0)
        menu.add_command(label="Browse for audio files...", command=lambda: self.browse(i))
        files = self.folder.audio_files()
        if files:
            menu.add_separator()
            menu.add_command(label="In this song's audio folder:", state="disabled")
            for name in files[:40]:
                menu.add_command(label=name, command=lambda n=name: self.add_files([self.folder.audio / n], i))
        b = self.rows[i]["add"]
        menu.tk_popup(b.winfo_rootx(), b.winfo_rooty() + b.winfo_height())

    def browse(self, i):
        paths = filedialog.askopenfilenames(
            parent=self.root, title="Add audio",
            filetypes=[("Audio files", " ".join("*" + x for x in AUDIO_EXTS)), ("All files", "*.*")])
        if paths:
            self.add_files(paths, i)

    def add_files(self, paths, i=None):
        """Import files. The first goes on track i, the others on the next empty tracks."""
        folder = self.folder

        def job():
            added, failed = [], []
            for path in paths:
                try:
                    # Decode before copying so unreadable files never enter the song folder.
                    data = engine.load_audio(path)
                    if not len(data):
                        raise ValueError("the file is empty")
                    added.append((folder.import_file(path), data, make_peaks(data)))
                except Exception as err:
                    failed.append(f"{Path(path).name}: {err}")
            return added, failed

        def done(result, error):
            added, failed = result or ([], [str(error)])
            target = i
            for name, data, peaks in added:
                self.audio[name], self.peaks[name] = data, peaks
                self.missing.discard(name)
                if target is None:
                    target = next((n for n, t in enumerate(self.song.tracks) if not t.clips), NUM_TRACKS - 1)
                track, entry = self.song.tracks[target], self.rows[target]["name"]
                if not track.clips and entry.get() == f"Track {target + 1}":
                    entry.delete(0, "end")
                    entry.insert(0, Path(name).stem[:30])
                start = max((c.end for c in track.clips), default=0.0)
                track.clips = track.clips + [Clip(name, start=start, length=len(data) / engine.SR)]
                target = None
            self.commit()
            self.refresh()
            if added:
                self.timeline.fit()
            self.status(f"Added {len(added)} file{'' if len(added) == 1 else 's'}")
            if failed:
                messagebox.showerror(APP, "These files could not be added:\n\n" + "\n".join(failed))
        self.status("Adding audio...")
        self._work(job, done)

    # -- transport -----------------------------------------------------
    def toggle_play(self):
        if self.player.playing:
            self.stop()
            return
        if not self.song.end:
            self.status("Add some audio to a track first.")
            return
        if self.player.time >= self.song.end:
            self.player.seek(0)
        try:
            self.player.play()
        except Exception as err:
            messagebox.showerror(APP, f"Could not open the sound output.\n\n{err}")
            return
        self.play_button.configure(text="Stop")

    def stop(self):
        self.player.stop()
        self.play_button.configure(text="Play")

    def seek(self, t):
        self.player.seek(t)
        self.timeline.move_playhead(t)

    def _tick(self):
        self.root.after(33, self._tick)
        while not self.results.empty():
            self.results.get()()
        player = self.player
        if player.playing:
            self.timeline.move_playhead(player.time, follow=True)
            tail = 4 if any(t.reverb or t.delay for t in self.song.tracks) else 0.2
            if player.error:
                error, player.error = player.error, None
                self.stop()
                messagebox.showerror(APP, f"Playback stopped because of an error.\n\n{error}")
            elif player.time > self.song.end + tail or not player.stream.active:
                self.stop()
        tracks, master = player.mixer.take_peaks() if player.playing else ([0.0] * NUM_TRACKS, [0.0, 0.0])
        for row, peak in zip(self.rows, tracks):
            row["meter"].show([peak])
        self.master_meter.show(master)
        self.clock.configure(text=f"{fmt_time(player.time)} / {fmt_time(self.song.end)}")
        self._refresh_fx()

    # -- dialogs -------------------------------------------------------
    def _window(self, title):
        win = tk.Toplevel(self.root, bg=PANEL, padx=16, pady=12)
        win.title(title)
        win.transient(self.root)
        win.resizable(False, False)
        win.geometry(f"+{self.root.winfo_rootx() + int(360 * self.s)}+{self.root.winfo_rooty() + int(110 * self.s)}")
        win.bind("<Escape>", lambda e: win.destroy())
        return win

    def open_fx(self, i):
        if i in self.fx_windows and self.fx_windows[i].winfo_exists():
            self.fx_windows[i].lift()
            return
        win = self.fx_windows[i] = self._window(f"Track {i + 1} effects - {self.song.tracks[i].name}")

        def db(v):
            return f"{v:+.1f} dB"
        groups = (
            ("EQ", (("Low cut", "low_cut", 0, 400, 0, lambda v: "Off" if v < 20 else f"{v:.0f} Hz"),
                    ("Bass", "eq_low", -15, 15, 0, db), ("Mid", "eq_mid", -15, 15, 0, db),
                    ("Treble", "eq_high", -15, 15, 0, db))),
            ("Compressor", (("Ratio", "comp_ratio", 1, 12, 1, lambda v: "Off" if v <= 1 else f"{v:.1f} : 1"),
                            ("Threshold", "comp_threshold", -50, 0, -18, db),
                            ("Make-up gain", "comp_makeup", 0, 18, 0, db))),
            ("Sends", (("Reverb", "reverb", 0, 1, 0, percent), ("Echo", "delay", 0, 1, 0, percent))),
        )
        for title, items in groups:
            tk.Label(win, text=title, bg=PANEL, fg=COLORS[i], font=("Segoe UI", 9, "bold")).pack(anchor="w", pady=(6, 2))
            for label, attr, lo, hi, default, fmt in items:
                self.slider(win, label, lambda: self.song.tracks[i], attr, lo, hi, default, fmt, width=360,
                            label_width=84, value_width=60).pack(pady=1)
        tk.Label(win, text="Double-click a slider to reset it.", bg=PANEL, fg=DIM, font=SMALL).pack(anchor="w", pady=(8, 0))
        win.bind("<space>", lambda e: self.toggle_play())

    def _form(self, title, rows, apply):
        """Number entry dialog. rows: (label, initial, lo, hi); apply gets the values."""
        win, entries = self._window(title), []
        for n, (label, value, _lo, _hi) in enumerate(rows):
            tk.Label(win, text=label, bg=PANEL, fg=TEXT, font=FONT).grid(row=n, column=0, sticky="w", pady=3)
            entry = tk.Entry(win, bg=OFF, fg=TEXT, insertbackground=TEXT, relief="flat", font=FONT, width=12)
            entry.insert(0, f"{value:.3f}".rstrip("0").rstrip("."))
            entry.grid(row=n, column=1, padx=(14, 0), pady=3)
            entries.append(entry)
        message = tk.Label(win, bg=PANEL, fg=WARN, font=SMALL)
        message.grid(row=len(rows), column=0, columnspan=2, sticky="w")

        def ok(_=None):
            values = []
            for entry, (label, _value, lo, hi) in zip(entries, rows):
                try:
                    value = float(entry.get().replace(",", "."))
                except ValueError:
                    value = None
                if value is None or not lo <= value <= hi:
                    message.configure(text=f"{label}: enter a number from {lo:g} to {hi:g}")
                    entry.focus_set()
                    return
                values.append(value)
            win.destroy()
            apply(values)
            self.commit()
            self.timeline.redraw()
        button(win, "OK", ok, bg=ACCENT, fg="#08121f", width=8).grid(row=len(rows) + 1, column=1, sticky="e", pady=(6, 0))
        win.bind("<Return>", ok)
        entries[0].focus_set()
        entries[0].select_range(0, "end")
        win.grab_set()

    def edit_clip(self, clip):
        def apply(values):
            clip.start, clip.gain, clip.fade_in, clip.fade_out = values
        self._form(f"Clip - {clip.file}", [("Start (seconds)", clip.start, 0, 36000), ("Gain (dB)", clip.gain, -60, 24),
                                           ("Fade in (seconds)", clip.fade_in, 0, 600),
                                           ("Fade out (seconds)", clip.fade_out, 0, 600)], apply)

    def edit_point(self, mode, row, i):
        track, attr = self.song.tracks[row], "vol_auto" if mode == "volume" else "pan_auto"
        points = getattr(track, attr)
        t, v = points[i]
        value = ("Change (dB)", v, -60, 10) if mode == "volume" else ("Pan (-100 left, 100 right)", v * 100, -100, 100)

        def apply(values):
            new = [values[0], values[1] if mode == "volume" else values[1] / 100]
            setattr(track, attr, sorted(points[:i] + [new] + points[i + 1:]))
        self._form(f"{mode.title()} point", [("Time (seconds)", t, 0, 36000), value], apply)

    def export_dialog(self):
        if not self.song.end:
            messagebox.showinfo(APP, "Add some audio to a track first.")
            return
        if self.pending:
            messagebox.showinfo(APP, "Audio is still loading. Try again in a moment.")
            return
        lost = sorted(self.song.files & self.missing)
        if lost and not messagebox.askokcancel(APP, "These files can't be read and will be silent in the mix:\n\n" +
                                               "\n".join(lost) + "\n\nExport anyway?"):
            return
        win = self._window("Export final mix")
        tk.Label(win, text="Format", bg=PANEL, fg=TEXT, font=FONT).grid(row=0, column=0, sticky="w")
        fmt = ttk.Combobox(win, state="readonly", values=list(engine.EXPORT_FORMATS), font=FONT, width=20)
        fmt.current(0)
        fmt.grid(row=0, column=1, padx=(12, 0), pady=4)
        normalize = tk.BooleanVar(win, True)
        tk.Checkbutton(win, text="Bring the loudest peak to -1 dB", variable=normalize, bg=PANEL, fg=TEXT, font=FONT,
                       selectcolor=OFF, activebackground=PANEL, activeforeground=TEXT).grid(
            row=1, column=0, columnspan=2, sticky="w", pady=4)

        def go():
            name = fmt.get()
            ext = engine.EXPORT_FORMATS[name][0]
            path = filedialog.asksaveasfilename(parent=win, title="Export final mix", initialdir=self.folder.exports,
                                                initialfile=f"{self.folder.name} mix{ext}", defaultextension=ext,
                                                filetypes=[(name, "*" + ext)])
            if path:
                level = normalize.get()
                win.destroy()
                self.export(Path(path), name, level)
        button(win, "Export...", go, bg="#3f9d5f", fg="#ffffff").grid(row=2, column=1, sticky="e", pady=(8, 0))
        win.grab_set()

    def export(self, path, fmt, normalize):
        self.stop()
        self.exporting = True
        # The grab keeps the rest of the window inactive until the export ends.
        win = self._window("Exporting")
        tk.Label(win, text=f"Writing {path.name}", bg=PANEL, fg=TEXT, font=FONT).pack(anchor="w")
        bar = ttk.Progressbar(win, length=int(340 * self.s), maximum=1.0)
        bar.pack(pady=10)
        cancelled = threading.Event()
        button(win, "Cancel", cancelled.set).pack(anchor="e")
        win.protocol("WM_DELETE_WINDOW", cancelled.set)
        win.bind("<Escape>", lambda e: cancelled.set())
        win.grab_set()
        win.focus_set()
        fraction_done = [0.0]

        def show():
            if win.winfo_exists():
                bar["value"] = fraction_done[0]
                win.after(100, show)
        show()

        def progress(fraction):
            fraction_done[0] = fraction
            if cancelled.is_set():
                raise engine.Cancelled

        def done(_result, error):
            self.exporting = False
            win.destroy()
            if isinstance(error, engine.Cancelled):
                self.status("Export cancelled")
            elif error:
                messagebox.showerror(APP, f"Export failed.\n\n{error}")
            else:
                self.status(f"Exported {path}")
                if messagebox.askyesno(APP, f"Exported {path.name}.\n\nOpen its folder?"):
                    os.startfile(path.parent)
        song, audio = copy.deepcopy(self.song), self.audio
        self._work(lambda: engine.export(song, audio, path, fmt, normalize, progress), done)

    # -- shutdown ------------------------------------------------------
    def _crash(self, kind, value, tb):
        messagebox.showerror(APP, "Something went wrong.\n\n" + "".join(traceback.format_exception(kind, value, tb))[-1500:])

    def close(self):
        if not self.exporting and self._confirm_leave():
            self.player.stop()
            self.root.destroy()
