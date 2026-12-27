"""The Terra pill: a small bar at the top of the main monitor for text and voice.

Type a task and press Enter, or turn on the microphone and say it. Everything also works
from the keyboard, anywhere in Windows (see HOTKEYS). The pill is hidden from screenshots,
and while the agent works, clicks pass straight through it so it is never in the way.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import queue
import threading
import tkinter as tk
import tkinter.font
import winreg
from typing import Any, Callable

from PIL import Image, ImageDraw, ImageTk

from .overlay import BRAND_COLOR, BRAND_NAME
from .voice import Dictation

FILL = (12, 18, 30)
TRANSPARENT = "#0a1019"  # darker than FILL, so no shading inside the pill can match it and become a hole
TEXT, HINT, ERROR = "#ffffff", "#a9b7c6", "#ff9d9d"
WIDTH, HEIGHT, TOP = 520, 48, 10
PLACEHOLDER = f"Tell {BRAND_NAME} what to do..."

_CTRL_ALT = 0x0002 | 0x0001 | 0x4000  # MOD_CONTROL | MOD_ALT | MOD_NOREPEAT
HOTKEYS = {1: ("type", ord("T"), "Ctrl+Alt+T"), 2: ("voice", ord("V"), "Ctrl+Alt+V"), 3: ("stop", ord("S"), "Ctrl+Alt+S")}

_user32 = ctypes.WinDLL("user32", use_last_error=True)
for _name, _result, _arguments in (
    ("GetAncestor", wt.HWND, [wt.HWND, wt.UINT]),
    ("GetForegroundWindow", wt.HWND, []),
    ("SetForegroundWindow", wt.BOOL, [wt.HWND]),
    ("SetWindowDisplayAffinity", wt.BOOL, [wt.HWND, wt.DWORD]),
    ("GetWindowLongW", wt.LONG, [wt.HWND, ctypes.c_int]),
    ("SetWindowLongW", wt.LONG, [wt.HWND, ctypes.c_int, wt.LONG]),
    ("RegisterHotKey", wt.BOOL, [wt.HWND, ctypes.c_int, wt.UINT, wt.UINT]),
    ("UnregisterHotKey", wt.BOOL, [wt.HWND, ctypes.c_int]),
    ("GetMessageW", wt.BOOL, [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]),
    ("PostThreadMessageW", wt.BOOL, [wt.DWORD, wt.UINT, wt.WPARAM, wt.LPARAM]),
):
    getattr(_user32, _name).restype, getattr(_user32, _name).argtypes = _result, _arguments

RunTask = Callable[[str, threading.Event, Callable[[str], None]], int]


def _hex(color: tuple[int, int, int]) -> str:
    return "#%02x%02x%02x" % color


def text_scale() -> float:
    """The user's 'Make text bigger' setting from Windows accessibility options."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Accessibility") as key:
            return min(2.25, max(1.0, winreg.QueryValueEx(key, "TextScaleFactor")[0] / 100))
    except OSError:
        return 1.0


def _smooth(size: tuple[int, int], background: str, draw: Callable[[ImageDraw.ImageDraw, int], None]) -> Image.Image:
    image = Image.new("RGB", (size[0] * 4, size[1] * 4), background)
    draw(ImageDraw.Draw(image), 4)
    return image.resize(size, Image.Resampling.BOX)  # never overshoots into TRANSPARENT


def draw_body(width: int, height: int, scale: float) -> Image.Image:
    def draw(d: ImageDraw.ImageDraw, s: int) -> None:
        d.rounded_rectangle((0, 0, width * s - 1, height * s - 1), radius=height * s // 2, fill=FILL, outline=BRAND_COLOR, width=round(1.5 * scale * s))
    return _smooth((width, height), TRANSPARENT, draw)


def draw_mic(size: int, on: bool, focused: bool, level: float = 0.0) -> Image.Image:
    def draw(d: ImageDraw.ImageDraw, s: int) -> None:
        u = size * s / 32  # icon units
        c = 16 * u
        r = (11.5 + 3.5 * level) * u if on else 12 * u
        d.ellipse((c - r, c - r, c + r, c + r), fill=BRAND_COLOR if on else (38, 50, 68))
        if focused:
            d.ellipse((0.5 * u, 0.5 * u, 31.5 * u, 31.5 * u), outline=(255, 255, 255), width=round(1.5 * u))
        ink, w = (FILL if on else (255, 255, 255)), round(1.7 * u)
        d.rounded_rectangle((13.2 * u, 8.5 * u, 18.8 * u, 17.5 * u), radius=2.8 * u, fill=ink)
        d.arc((10.7 * u, 10.5 * u, 21.3 * u, 20.8 * u), 0, 180, fill=ink, width=w)
        d.line((c, 20.4 * u, c, 23.4 * u), fill=ink, width=w)
        d.line((12.8 * u, 23.4 * u, 19.2 * u, 23.4 * u), fill=ink, width=w)
    return _smooth((size, size), _hex(FILL), draw)


def draw_close(size: int, focused: bool) -> Image.Image:
    def draw(d: ImageDraw.ImageDraw, s: int) -> None:
        u = size * s / 32
        if focused:
            d.ellipse((4 * u, 4 * u, 28 * u, 28 * u), outline=(255, 255, 255), width=round(1.5 * u))
        for a, b in ((12, 20), (20, 12)):
            d.line((a * u, 12 * u, b * u, 20 * u), fill=(169, 183, 198), width=round(2 * u))
    return _smooth((size, size), _hex(FILL), draw)


class Hotkeys:
    """System-wide shortcuts, delivered to a callback by action name."""

    def __init__(self, callback: Callable[[str], None]) -> None:
        self._callback = callback
        self.unavailable: list[str] = []
        self._ready = threading.Event()
        self._thread_id = 0
        self._thread = threading.Thread(target=self._run, name="terra-hotkeys", daemon=True)

    def start(self) -> "Hotkeys":
        self._thread.start()
        self._ready.wait(2)
        return self

    def _run(self) -> None:
        self._thread_id = ctypes.WinDLL("kernel32").GetCurrentThreadId()
        for number, (_action, key, label) in HOTKEYS.items():
            if not _user32.RegisterHotKey(None, number, _CTRL_ALT, key):
                self.unavailable.append(label)
        self._ready.set()
        msg = wt.MSG()
        while _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == 0x0312 and msg.wParam in HOTKEYS:
                self._callback(HOTKEYS[msg.wParam][0])
        for number in HOTKEYS:
            _user32.UnregisterHotKey(None, number)

    def stop(self) -> None:
        if self._thread.is_alive():
            _user32.PostThreadMessageW(self._thread_id, 0x0012, 0, 0)
            self._thread.join(1)


class Pill:
    def __init__(self, run_task: RunTask, *, voice_factory: Callable[..., Any] = Dictation, hotkeys: bool = True) -> None:
        self._run_task, self._voice_factory = run_task, voice_factory
        self._events: queue.Queue[Callable[[], None]] = queue.Queue()  # work for the UI thread
        self._task = ""
        self._next_task = ""
        self._task_stop = threading.Event()
        self._task_thread: threading.Thread | None = None
        self._last_summary = ""
        self._voice: Any = None
        self._previous_window: int | None = None
        self._status_job: str | None = None
        self._closing = False
        self._build()
        self._hotkeys = Hotkeys(lambda action: self._events.put(lambda: self._hotkey(action))).start() if hotkeys else None
        if self._hotkeys and self._hotkeys.unavailable:
            print(f"[pill] already used by another program: {', '.join(self._hotkeys.unavailable)}")

    # ---- window ------------------------------------------------------------------
    def _build(self) -> None:
        try:
            ctypes.WinDLL("shcore").SetProcessDpiAwareness(2)
        except (OSError, AttributeError):
            pass
        self.root = root = tk.Tk()
        root.withdraw()
        root.title(BRAND_NAME)
        root.overrideredirect(True)
        screen = root.winfo_screenwidth()  # main monitor
        self.scale = min(root.winfo_fpixels("1i") / 96 * text_scale(), (screen - 20) / WIDTH)
        px = lambda value: round(value * self.scale)
        width, height, icon = px(WIDTH), px(HEIGHT), px(32)
        self._icon = icon
        root.geometry(f"{width}x{height}+{(screen - width) // 2}+{px(TOP)}")
        root.configure(bg=TRANSPARENT)
        root.update_idletasks()
        self.hwnd = _user32.GetAncestor(root.winfo_id(), 2)
        # Must come before the window becomes layered; see overlay.py.
        self.hidden_from_capture = bool(_user32.SetWindowDisplayAffinity(self.hwnd, 0x11))
        root.attributes("-topmost", True)
        root.attributes("-transparentcolor", TRANSPARENT)

        self._body = ImageTk.PhotoImage(draw_body(width, height, self.scale), master=root)
        self.canvas = tk.Canvas(root, width=width, height=height, bg=TRANSPARENT, highlightthickness=0, bd=0)
        self.canvas.place(x=0, y=0)
        self.canvas.create_image(0, 0, image=self._body, anchor="nw")
        font = ("Segoe UI", -px(16))
        self._left, self._text_width = px(24), width - px(24) - 2 * icon - px(26)
        self._status = self.canvas.create_text(self._left, height // 2, anchor="w", font=font, fill=TEXT, text="")
        self._measure = tk.font.Font(root=root, font=font)
        self.entry = tk.Entry(root, font=font, bg=_hex(FILL), fg=TEXT, insertbackground=_hex(BRAND_COLOR), selectbackground="#2b6f64", relief="flat", bd=0, highlightthickness=0)
        self.mic = tk.Label(root, bg=_hex(FILL), bd=0, takefocus=1, cursor="hand2")
        self.close_button = tk.Label(root, bg=_hex(FILL), bd=0, takefocus=1, cursor="hand2")
        self.mic.place(x=width - 2 * icon - px(12), y=(height - icon) // 2)
        self.close_button.place(x=width - icon - px(10), y=(height - icon) // 2)

        self.entry.bind("<Return>", lambda _e: self._submit())
        self.entry.bind("<Escape>", lambda _e: self._leave())
        self.entry.bind("<FocusIn>", lambda _e: self._placeholder(False))
        self.entry.bind("<FocusOut>", lambda _e: self._placeholder(True))
        self.canvas.bind("<Button-1>", lambda _e: self.focus_text())
        for widget, action in ((self.mic, self.toggle_voice), (self.close_button, self.close)):
            for event in ("<Button-1>", "<Return>", "<space>"):
                widget.bind(event, lambda _e, run=action: run())
            widget.bind("<Escape>", lambda _e: self._leave())
            widget.bind("<FocusIn>", lambda _e: self._icons())
            widget.bind("<FocusOut>", lambda _e: self._icons())
        self._placeholder_shown = False
        self._show_entry()
        self._placeholder(True)
        self._icons()
        root.deiconify()
        root.after(40, self._tick)

    def _icons(self, level: float = 0.0) -> None:
        focus = self.root.focus_get()
        self._mic_image = ImageTk.PhotoImage(draw_mic(self._icon, self._voice is not None, focus is self.mic, level), master=self.root)
        self.mic.configure(image=self._mic_image)
        self._close_image = ImageTk.PhotoImage(draw_close(self._icon, focus is self.close_button), master=self.root)
        self.close_button.configure(image=self._close_image)

    def _placeholder(self, show: bool) -> None:
        if show and not self.entry.get():
            self.entry.insert(0, PLACEHOLDER)
            self.entry.configure(fg=HINT)
            self._placeholder_shown = True
        elif not show and self._placeholder_shown:
            self.entry.delete(0, "end")
            self.entry.configure(fg=TEXT)
            self._placeholder_shown = False

    def _show_entry(self) -> None:
        self._status_job = None
        if self._task:
            self.show_status(self._last_summary or self._task)
            return
        self.canvas.itemconfigure(self._status, text="")
        self.entry.place(x=self._left, rely=0.5, anchor="w", width=self._text_width)

    def show_status(self, text: str, *, color: str = TEXT, seconds: float | None = None) -> None:
        """Replace the text box with a message, optionally only for a while."""
        if self._status_job is not None:
            self.root.after_cancel(self._status_job)
            self._status_job = None
        text = " ".join(text.split())
        fits = lambda value: self._measure.measure(value) <= self._text_width
        if not fits(text):
            while text and not fits(text + "..."):
                text = text[:-1]
            text = text.rstrip() + "..."
        self.entry.place_forget()
        self.canvas.itemconfigure(self._status, text=text, fill=color)
        if seconds is not None:
            self._status_job = self.root.after(int(seconds * 1000), self._show_entry)

    def _click_through(self, enabled: bool) -> None:
        style = _user32.GetWindowLongW(self.hwnd, -20)
        _user32.SetWindowLongW(self.hwnd, -20, style | 0x20 if enabled else style & ~0x20)

    def _tick(self) -> None:
        if self._closing:
            return
        foreground = _user32.GetForegroundWindow()
        if foreground and foreground != self.hwnd:
            self._previous_window = foreground
        while True:
            try:
                action = self._events.get_nowait()
            except queue.Empty:
                break
            action()
            if self._closing:
                return
        if self._voice is not None:
            self._icons(self._voice.segmenter.level)
        self.root.after(40, self._tick)

    # ---- user actions --------------------------------------------------------------
    def _hotkey(self, action: str) -> None:
        if action == "stop":
            self.stop_task()
        elif action == "voice":
            self.toggle_voice()
        elif not self._task:
            self.focus_text()

    def focus_text(self) -> None:
        if self._task:
            return
        if self._status_job is not None:
            self.root.after_cancel(self._status_job)
        self._show_entry()
        self.root.lift()
        _user32.SetForegroundWindow(self.hwnd)
        self.entry.focus_force()

    def _leave(self) -> None:
        """Give the keyboard back to the program the user was in."""
        self.canvas.focus_set()
        if self._previous_window:
            _user32.SetForegroundWindow(self._previous_window)

    def _submit(self) -> None:
        text = "" if self._placeholder_shown else self.entry.get().strip()
        if text:
            self.entry.delete(0, "end")
            self._leave()
            self.start_task(text)

    def toggle_voice(self) -> None:
        if self._voice is not None:
            voice, self._voice = self._voice, None
            voice.stop()
            self._icons()
            self._show_entry()
            return
        holder: list[Any] = []
        voice = self._voice_factory(
            on_state=lambda state, text: self._events.put(lambda: self._voice_state(holder[0], state, text)),
            on_task=lambda task: self._events.put(lambda: self.start_task(task)),
            on_stop_task=lambda: self._events.put(self.stop_task),
            current_task=lambda: self._task,
        )
        holder.append(voice)
        self._voice = voice
        self._icons()
        voice.start()

    def _voice_state(self, voice: Any, state: str, text: str) -> None:
        if voice is not self._voice:
            return  # from dictation that was already switched off
        if state == "error":
            print(f"[voice] {text}")
            self._voice = None
            self._icons()
            self.show_status(f"Voice: {text}", color=ERROR, seconds=6)
        elif state == "off":
            self._voice = None
            self._icons()
        elif state == "heard":
            self.show_status(f"“{text}”", seconds=6)
        elif not self._task:
            labels = {"connecting": "Starting microphone...", "listening": "Listening...", "thinking": "Understanding..."}
            if not (state == "listening" and self._status_job is not None):  # let the last message be read
                self.show_status(labels[state], color=HINT, seconds=2.5 if state == "listening" else None)

    # ---- tasks -----------------------------------------------------------------------
    def start_task(self, task: str) -> None:
        if self._task:
            self._next_task = task  # replace the running task as soon as it has stopped
            self._task_stop.set()
            return
        self._task, self._last_summary = task, ""
        self._task_stop = stop = threading.Event()
        self._click_through(True)
        self.show_status(task)

        def summary(text: str) -> None:
            self._events.put(lambda: self._progress(text))

        def work() -> None:
            try:
                code = self._run_task(task, stop, summary)
            except BaseException as exc:
                print(f"[pill] task failed: {type(exc).__name__}: {exc}")
                code = 1
            self._events.put(lambda: self._finished(code))

        self._task_thread = threading.Thread(target=work, name="terra-task", daemon=True)
        self._task_thread.start()

    def _progress(self, text: str) -> None:
        if self._task and text:
            self._last_summary = text
            self.show_status(text)

    def stop_task(self) -> None:
        self._next_task = ""
        self._task_stop.set()

    def _finished(self, code: int) -> None:
        summary, self._task = self._last_summary, ""
        self._click_through(False)
        following, self._next_task = self._next_task, ""
        if following:
            self.start_task(following)
            return
        message = {
            0: summary or "Done.",
            3: "I ran out of time before finishing.",
            4: "Stopped. You have control.",
        }.get(code, "Something went wrong, so I stopped.")
        self.show_status(message, color=TEXT if code in (0, 4) else ERROR, seconds=6)
        if self._voice is not None:
            self._voice.task_finished(message)

    # ---- lifetime ----------------------------------------------------------------------
    def close(self) -> None:
        if self._closing:
            return
        self._closing = True
        self._task_stop.set()
        if self._voice is not None:
            self._voice.stop()
        if self._hotkeys is not None:
            self._hotkeys.stop()
        self.root.withdraw()
        self.root.update_idletasks()
        if self._task_thread is not None:
            self._task_thread.join(5)  # lets the agent release keys and restore the pointer
        self.root.destroy()

    def run(self) -> None:
        try:
            self.root.mainloop()
        except KeyboardInterrupt:
            self.close()
