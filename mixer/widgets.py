"""Small dark-themed widgets."""
import math
import tkinter as tk

from .engine import db_to_pos, pos_to_db

BG, PANEL, LANE, LINE = "#16181d", "#20232a", "#1b1e24", "#343944"
TEXT, DIM, ACCENT, WARN = "#e6e8ec", "#98a0ae", "#4da3ff", "#ff5c5c"
COLORS = ("#ff7a6b", "#ffb04d", "#e8d24f", "#7ed36b", "#4fd0c0", "#5aa9ff", "#a58bff", "#f07fc4")
FONT, SMALL = ("Segoe UI", 9), ("Segoe UI", 8)


def fmt_db(v):
    return "Off" if v <= -60 else f"{v:+.1f} dB"


def fmt_pan(v):
    n = round(abs(v) * 100)
    return "Centre" if n == 0 else f"{'L' if v < 0 else 'R'} {n}"


def fmt_time(t):
    tenths = int(round(t * 10))
    return f"{tenths // 600}:{tenths // 10 % 60:02d}.{tenths % 10}"


def button(parent, text, command, **kw):
    opts = dict(bg="#2d323c", fg=TEXT, activebackground="#3c4350", activeforeground=TEXT, relief="flat",
                bd=0, padx=9, pady=3, font=FONT, takefocus=0, cursor="hand2", disabledforeground="#5b6270")
    return tk.Button(parent, text=text, command=command, **{**opts, **kw})


class Slider(tk.Canvas):
    """Horizontal slider: drag, mouse wheel, double-click to reset.

    get/set read and write the model; done runs once when a gesture ends.
    """

    def __init__(self, parent, label, get, set, done, lo=0.0, hi=1.0, default=0.0, fmt=str,
                 fader=False, scale=1.0, width=200, label_width=34, value_width=52, bg=PANEL):
        self.s = scale
        super().__init__(parent, width=int(width * scale), height=int(20 * scale), bg=bg,
                         highlightthickness=0, cursor="hand2")
        self.label, self.get, self.set, self.done = label, get, set, done
        self.lo, self.hi, self.default, self.fmt, self.fader = lo, hi, default, fmt, fader
        self.x0, self.value_width = int(label_width * scale), int(value_width * scale)
        self.wheel_job = None
        self.bind("<Button-1>", self._drag)
        self.bind("<B1-Motion>", self._drag)
        self.bind("<ButtonRelease-1>", lambda e: self.done())
        self.bind("<Double-Button-1>", self._reset)
        self.bind("<MouseWheel>", self._wheel)
        self.bind("<Configure>", lambda e: self.refresh())

    def _to_pos(self, v):
        return float(db_to_pos(v)) if self.fader else (v - self.lo) / (self.hi - self.lo)

    def _to_value(self, pos, snap=True):
        pos = min(1.0, max(0.0, pos))
        # Stick to the default so centre / 0 dB is easy to hit.
        if snap and abs(pos - self._to_pos(self.default)) < 0.015:
            return float(self.default)
        return float(pos_to_db(pos)) if self.fader else self.lo + pos * (self.hi - self.lo)

    def _span(self):
        return self.x0 + 5 * self.s, self.winfo_width() - self.value_width - 5 * self.s

    def _drag(self, e):
        a, b = self._span()
        self.set(self._to_value((e.x - a) / max(1, b - a)))
        self.refresh()

    def _reset(self, _):
        self.set(float(self.default))
        self.refresh()
        return "break"

    def _wheel(self, e):
        pos = self._to_pos(self.get()) + (0.02 if e.delta > 0 else -0.02)
        self.set(self._to_value(pos))
        self.refresh()
        if self.wheel_job:
            self.after_cancel(self.wheel_job)
        self.wheel_job = self.after(400, self._wheel_done)
        return "break"

    def _wheel_done(self):
        self.wheel_job = None
        self.done()

    def refresh(self):
        self.delete("all")
        s, (a, b), y = self.s, self._span(), self.winfo_height() / 2
        if b <= a:
            return
        value = self.get()
        x = a + min(1, max(0, self._to_pos(value))) * (b - a)
        home = a + self._to_pos(self.default) * (b - a)
        self.create_text(0, y, text=self.label, anchor="w", fill=DIM, font=SMALL)
        self.create_line(a, y, b, y, fill="#3a404c", width=3 * s)
        self.create_line(home, y, x, y, fill=ACCENT, width=3 * s)
        self.create_line(home, y - 5 * s, home, y + 5 * s, fill="#59606e")
        self.create_oval(x - 5 * s, y - 5 * s, x + 5 * s, y + 5 * s, fill=TEXT, outline="")
        self.create_text(self.winfo_width() - 2, y, text=self.fmt(value), anchor="e", fill=TEXT, font=SMALL)


class Meter(tk.Canvas):
    """Peak meter with one bar per channel, -60..0 dB."""

    def __init__(self, parent, channels=1, scale=1.0, width=100, height=4):
        super().__init__(parent, width=int(width * scale), height=int(height * scale), bg="#101216",
                         highlightthickness=0)
        self.levels = [0.0] * channels
        self.bars = [self.create_rectangle(0, 0, 0, 0, outline="") for _ in range(channels)]

    def show(self, peaks):
        w, h = self.winfo_width(), self.winfo_height() / len(self.bars)
        for i, (bar, peak) in enumerate(zip(self.bars, peaks)):
            level = max(peak, self.levels[i] * 0.85)
            self.levels[i] = level = level if level > 1e-3 else 0.0
            color = WARN if level > 0.97 else "#e8d24f" if level > 0.5 else "#5fcf80"
            db = 20 * math.log10(level) if level else -60.0
            self.coords(bar, 0, i * h, w * float(db_to_pos(db)) / 0.75, (i + 1) * h - (len(self.bars) > 1))
            self.itemconfigure(bar, fill=color)
