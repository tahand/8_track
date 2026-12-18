"""The timeline canvas: waveforms, clip editing and automation lanes."""
import tkinter as tk
from dataclasses import replace

import numpy as np

from .engine import SR, db_to_pos, pos_to_db
from .widgets import ACCENT, BG, COLORS, DIM, LANE, LINE, SMALL, TEXT, WARN, fmt_db, fmt_pan, fmt_time

PEAK_BIN = 256
MIN_CLIP = 0.05


def make_peaks(data):
    """Min/max per PEAK_BIN samples, for drawing."""
    mono = data.mean(axis=1) if data.shape[1] > 1 else data[:, 0]
    mono = np.pad(mono, (0, -len(mono) % PEAK_BIN)).reshape(-1, PEAK_BIN)
    return mono.min(axis=1), mono.max(axis=1)


class Timeline(tk.Canvas):
    """`app` supplies song, peaks, missing, player, seek(), commit() and the edit dialogs."""

    def __init__(self, parent, app, scale, ruler):
        super().__init__(parent, bg=BG, highlightthickness=0)
        self.app, self.s, self.ruler = app, scale, ruler
        self.row_h = 60
        self.mode = "clips"   # clips | volume | pan
        self.pps = 20.0       # pixels per second
        self.left = 0.0       # time at the left edge
        self.selected = None  # (track index, clip)
        self.drag = None
        self.redraw_job = None
        self.on_scroll = lambda first, last: None
        self.bind("<Button-1>", self._press)
        self.bind("<B1-Motion>", self._motion)
        self.bind("<ButtonRelease-1>", self._release)
        self.bind("<Double-Button-1>", self._double)
        self.bind("<Button-3>", self._menu)
        self.bind("<Motion>", self._hover)
        self.bind("<MouseWheel>", lambda e: self.scroll(-e.delta / 120 * 80 / self.pps))
        self.bind("<Control-MouseWheel>", lambda e: self.zoom(1.25 if e.delta > 0 else 0.8, e.x))

    # -- coordinates ---------------------------------------------------
    def x_of(self, t):
        return (t - self.left) * self.pps

    def t_of(self, x):
        return max(0.0, self.left + x / self.pps)

    def row_of(self, y):
        return min(len(self.app.song.tracks) - 1, max(0, int((y - self.ruler) // self.row_h)))

    def _lane(self, row):
        top = self.ruler + row * self.row_h
        return top + 8 * self.s, top + self.row_h - 8 * self.s

    def _value_y(self, row, value):
        a, b = self._lane(row)
        pos = float(db_to_pos(value)) if self.mode == "volume" else (1 - value) / 2
        return b - pos * (b - a)

    def _y_value(self, row, y):
        a, b = self._lane(row)
        pos = min(1.0, max(0.0, (b - y) / (b - a)))
        value = float(pos_to_db(pos)) if self.mode == "volume" else 1 - 2 * pos
        return 0.0 if abs(y - self._value_y(row, 0.0)) < 3 * self.s else round(value, 3)

    def _points(self, row):
        track = self.app.song.tracks[row]
        return track.vol_auto if self.mode == "volume" else track.pan_auto

    def _set_points(self, row, points):
        # Always a new list: the audio thread may be reading the old one.
        setattr(self.app.song.tracks[row], "vol_auto" if self.mode == "volume" else "pan_auto", points)

    # -- view ----------------------------------------------------------
    def total(self):
        return max(30.0, self.app.song.end + 10)

    def scroll(self, seconds):
        self.scroll_to(self.left + seconds)

    def scroll_to(self, left):
        self.left = max(0.0, min(left, self.total() - self.winfo_width() / self.pps))
        self.redraw()

    def scrollbar(self, action, amount, unit=None):
        if action == "moveto":
            self.scroll_to(float(amount) * self.total())
        else:
            page = self.winfo_width() / self.pps
            self.scroll(int(amount) * page * (0.9 if unit == "pages" else 0.1))

    def zoom(self, factor, x=None):
        x = self.winfo_width() / 2 if x is None else x
        t = self.t_of(x)
        self.pps = max(0.5, min(1000.0, self.pps * factor))
        self.scroll_to(t - x / self.pps)

    def fit(self):
        self.pps = max(0.5, min(1000.0, self.winfo_width() / max(5.0, self.app.song.end * 1.03)))
        self.left = 0.0
        self.redraw()

    def redraw(self):
        if self.redraw_job is None:
            self.redraw_job = self.after_idle(self._draw)

    def _draw(self):
        self.redraw_job = None
        self.delete("all")
        w, s, tracks = self.winfo_width(), self.s, self.app.song.tracks
        bottom = self.ruler + self.row_h * len(tracks)
        self.create_rectangle(0, 0, w, self.ruler, fill="#262a33", outline="")
        for row in range(len(tracks)):
            top = self.ruler + row * self.row_h
            self.create_rectangle(0, top, w, top + self.row_h, fill=LANE if row % 2 else "#1f2229", outline=LINE)
        step = next((n for n in (0.1, 0.5, 1, 2, 5, 10, 15, 30, 60, 120, 300) if n * self.pps >= 70 * s), 600)
        n = int(self.left / step)
        while self.x_of(n * step) < w:
            x = self.x_of(n * step)
            self.create_line(x, self.ruler, x, bottom, fill="#2a2e37")
            self.create_line(x, self.ruler * 0.6, x, self.ruler, fill=DIM)
            self.create_text(x + 3, self.ruler * 0.45, text=fmt_time(n * step), anchor="w", fill=DIM, font=SMALL)
            n += 1
        for row, track in enumerate(tracks):
            for clip in track.clips:
                self._draw_clip(row, clip, w)
            if self.mode != "clips":
                self._draw_lane(row, w)
        self.create_line(0, 0, 0, 0, fill="#ffffff", width=max(1, round(s)), tags="playhead")
        self.move_playhead(self.app.player.time)
        if self.drag and self.drag[0] == "point":
            self._show_point(*self.drag[1:])
        self.on_scroll(self.left / self.total(), min(1.0, (self.left + w / self.pps) / self.total()))

    def _draw_clip(self, row, clip, w):
        x0, x1 = self.x_of(clip.start), self.x_of(clip.end)
        if x1 < 0 or x0 > w:
            return
        s, editing = self.s, self.mode == "clips"
        y0, y1 = self.ruler + row * self.row_h + 3 * s, self.ruler + (row + 1) * self.row_h - 3 * s
        chosen = editing and self.selected is not None and self.selected[1] is clip
        self.create_rectangle(max(x0, -5), y0, min(x1, w + 5), y1, fill="#2b303a",
                              outline=TEXT if chosen else "#454c5a", width=2 if chosen else 1)
        peaks = self.app.peaks.get(clip.file)
        if peaks is None:
            missing = clip.file in self.app.missing
            self.create_text(max(x0, 0) + 8 * s, (y0 + y1) / 2, anchor="w", font=SMALL, fill=WARN if missing else DIM,
                             text=f"{clip.file}: {'cannot be read' if missing else 'loading...'}")
            return
        a, b = int(max(x0, 0)), int(min(x1, w))
        if b - a >= 2:
            times = clip.offset + (np.arange(a, b + 1) - x0) / self.pps
            bins = np.clip((times * SR / PEAK_BIN).astype(int), 0, len(peaks[0]) - 1)
            gain = 10 ** (clip.gain / 20)
            mid, half = (y0 + y1) / 2, (y1 - y0) / 2 - 2 * s
            # reduceat gives the range between neighbouring bins, or one bin when zoomed in.
            top = mid - np.clip(np.maximum.reduceat(peaks[1], bins)[:-1] * gain, 0, 1) * half
            low = mid - np.clip(np.minimum.reduceat(peaks[0], bins)[:-1] * gain, -1, 0) * half + 1
            xs = np.arange(a, b)
            outline = np.concatenate([np.column_stack([xs, top]), np.column_stack([xs, low])[::-1]])
            self.create_polygon(outline.ravel().tolist(), fill=_mix(COLORS[row], LANE, 0.85 if editing else 0.4))
        for x, fade, sign in ((x0, clip.fade_in, 1), (x1, clip.fade_out, -1)):
            if fade > 0:
                self.create_line(x, y1, x + sign * fade * self.pps, y0, fill=TEXT)
        if editing and x1 - x0 > 60 * s:
            label = self.create_text(max(x0, 0) + 5 * s, y0 + 2 * s, anchor="nw", text=clip.file, fill=TEXT, font=SMALL)
            if self.bbox(label)[2] > x1:
                self.delete(label)

    def _draw_lane(self, row, w):
        points, s = self._points(row), self.s
        zero = self._value_y(row, 0.0)
        if not points:
            self.create_line(0, zero, w, zero, fill=COLORS[row], width=max(1, round(1.5 * s)))
            return
        self.create_line(0, zero, w, zero, fill="#525a69", dash=(3, 4))
        line = [min(0, self.x_of(points[0][0])), self._value_y(row, points[0][1])]
        for t, v in points:
            line += [self.x_of(t), self._value_y(row, v)]
        line += [max(w, line[-2]), line[-1]]
        self.create_line(line, fill=COLORS[row], width=max(1, round(2 * s)))
        r = 4.5 * s
        for t, v in points:
            x, y = self.x_of(t), self._value_y(row, v)
            if -r < x < w + r:
                self.create_oval(x - r, y - r, x + r, y + r, fill=TEXT, outline=BG)

    def move_playhead(self, t, follow=False):
        x = self.x_of(t)
        if follow and not self.drag and not 0 <= x <= self.winfo_width() * 0.97:
            self.scroll_to(t - 0.05 * self.winfo_width() / self.pps)
        self.coords("playhead", x, 0, x, self.ruler + self.row_h * len(self.app.song.tracks))

    def _show_point(self, row, i):
        t, v = self._points(row)[i]
        x, y = self.x_of(t), self._value_y(row, v)
        text = f"{fmt_time(t)}   {fmt_db(v) if self.mode == 'volume' else fmt_pan(v)}"
        left = x < self.winfo_width() - 150 * self.s
        item = self.create_text(x + (12 if left else -12), max(y - 6, self.ruler + 18 * self.s), text=text,
                                anchor="sw" if left else "se", fill=TEXT, font=SMALL)
        a, b, c, d = self.bbox(item)
        self.create_rectangle(a - 4, b - 2, c + 4, d + 2, fill="#000000", outline=ACCENT)
        self.tag_raise(item)

    # -- hit tests -----------------------------------------------------
    def _clip_at(self, x, y):
        if y < self.ruler:
            return None
        row, grab = self.row_of(y), 5 * self.s
        for clip in reversed(self.app.song.tracks[row].clips):
            x0, x1 = self.x_of(clip.start), self.x_of(clip.end)
            if x0 - grab <= x <= x1 + grab:
                edge = min(grab, (x1 - x0) / 4)
                part = "left" if x < x0 + edge else "right" if x > x1 - edge else "body"
                return row, clip, part
        return None

    def _point_at(self, x, y):
        if y < self.ruler:
            return None
        row, reach = self.row_of(y), 8 * self.s
        near = []
        for i, (t, v) in enumerate(self._points(row)):
            dx, dy = abs(self.x_of(t) - x), abs(self._value_y(row, v) - y)
            if max(dx, dy) <= reach:
                near.append((dx + dy, i))
        return (row, min(near)[1]) if near else None

    def _hover(self, e):
        cursor = ""
        if self.mode == "clips":
            hit = self._clip_at(e.x, e.y)
            if hit:
                cursor = "fleur" if hit[2] == "body" else "sb_h_double_arrow"
        elif e.y >= self.ruler:
            cursor = "hand2" if self._point_at(e.x, e.y) else "crosshair"
        self.configure(cursor=cursor)

    # -- mouse ---------------------------------------------------------
    def _press(self, e):
        self.focus_set()
        if not self.app.folder:
            return
        if e.y < self.ruler:
            self.drag = ("seek",)
            self.app.seek(self.t_of(e.x))
        elif self.mode == "clips":
            hit = self._clip_at(e.x, e.y)
            if hit:
                row, clip, part = hit
                self.selected = (row, clip)
                self.drag = (part, clip, replace(clip), e.x)
            else:
                self.selected = None
                self.app.seek(self.t_of(e.x))
        else:
            hit = self._point_at(e.x, e.y)
            if not hit:
                row = self.row_of(e.y)
                new = [self.t_of(e.x), self._y_value(row, e.y)]
                points = sorted(self._points(row) + [new])
                self._set_points(row, points)
                hit = row, next(i for i, p in enumerate(points) if p is new)
            self.drag = ("point", *hit)
        self.redraw()

    def _motion(self, e):
        if not self.drag:
            return
        kind = self.drag[0]
        if kind == "seek":
            self.app.seek(self.t_of(e.x))
            return
        if kind == "point":
            _, row, i = self.drag
            points = list(self._points(row))
            # A point stays between its neighbours.
            lo = points[i - 1][0] if i else 0.0
            hi = points[i + 1][0] if i + 1 < len(points) else float("inf")
            points[i] = [max(lo, min(hi, self.t_of(e.x))), self._y_value(row, e.y)]
            self._set_points(row, points)
        else:
            self._drag_clip(kind, e)
        self.redraw()

    def _drag_clip(self, kind, e):
        _, clip, orig, x = self.drag
        dt = (e.x - x) / self.pps
        if kind == "body":
            clip.start = max(0.0, orig.start + dt)
            old, new = self.selected[0], self.row_of(e.y)
            if new != old:
                tracks = self.app.song.tracks
                tracks[old].clips = [c for c in tracks[old].clips if c is not clip]
                tracks[new].clips = tracks[new].clips + [clip]
                self.selected = (new, clip)
        elif kind == "left":
            dt = max(-orig.offset, -orig.start, min(dt, orig.length - MIN_CLIP))
            clip.start, clip.offset, clip.length = orig.start + dt, orig.offset + dt, orig.length - dt
        else:
            longest = self.app.file_length(clip.file, orig.offset + orig.length) - orig.offset
            clip.length = max(MIN_CLIP, min(longest, orig.length + dt))

    def _release(self, _):
        changed = self.drag and self.drag[0] != "seek"
        self.drag = None
        if changed:
            self.app.commit()
            self.redraw()

    def _double(self, e):
        if self.mode == "clips":
            hit = self._clip_at(e.x, e.y)
            if hit:
                self.app.edit_clip(hit[1])
        else:
            hit = self._point_at(e.x, e.y)
            if hit:
                self.app.edit_point(self.mode, *hit)

    def _menu(self, e):
        menu = tk.Menu(self, tearoff=0)
        if self.mode == "clips":
            hit = self._clip_at(e.x, e.y)
            if not hit:
                return
            self.selected = hit[:2]
            self.redraw()
            menu.add_command(label="Clip settings...", command=lambda: self.app.edit_clip(hit[1]))
            menu.add_command(label="Split at playhead (S)", command=self.split_selected)
            menu.add_command(label="Duplicate (Ctrl+D)", command=self.duplicate_selected)
            menu.add_command(label="Delete (Del)", command=self.delete_selected)
        else:
            hit = self._point_at(e.x, e.y)
            row = hit[0] if hit else self.row_of(e.y)
            if hit:
                menu.add_command(label="Set exact value...", command=lambda: self.app.edit_point(self.mode, *hit))
                menu.add_command(label="Delete point", command=lambda: self._edit_points(
                    row, [p for i, p in enumerate(self._points(row)) if i != hit[1]]))
            elif self._points(row):
                menu.add_command(label=f"Clear all {self.mode} points on this track",
                                 command=lambda: self._edit_points(row, []))
            else:
                return
        menu.tk_popup(e.x_root, e.y_root)

    def _edit_points(self, row, points):
        self._set_points(row, points)
        self.app.commit()
        self.redraw()

    # -- clip commands -------------------------------------------------
    def _selection(self):
        """The selected (track, clip), if there is one and clips are being edited."""
        if self.selected and self.mode == "clips":
            track = self.app.song.tracks[self.selected[0]]
            if any(c is self.selected[1] for c in track.clips):
                return track, self.selected[1]
        return None

    def _replace_selected(self, *new):
        """Swap the selected clip for new ones and select the last of them."""
        track, clip = self._selection()
        track.clips = [c for c in track.clips if c is not clip] + list(new)
        self.selected = (self.selected[0], new[-1]) if new else None
        self.app.commit()
        self.redraw()

    def delete_selected(self):
        if self._selection():
            self._replace_selected()

    def duplicate_selected(self):
        found = self._selection()
        if found:
            clip = found[1]
            self._replace_selected(clip, replace(clip, start=clip.end))

    def split_selected(self):
        found, t = self._selection(), self.app.player.time
        if found and found[1].start + MIN_CLIP < t < found[1].end - MIN_CLIP:
            clip = found[1]
            cut = t - clip.start
            self._replace_selected(
                replace(clip, length=cut, fade_out=0.0),
                replace(clip, start=t, offset=clip.offset + cut, length=clip.length - cut, fade_in=0.0))


def _mix(a, b, amount):
    pa, pb = ([int(c[i:i + 2], 16) for i in (1, 3, 5)] for c in (a, b))
    return "#" + "".join(f"{round(x * amount + y * (1 - amount)):02x}" for x, y in zip(pa, pb))
