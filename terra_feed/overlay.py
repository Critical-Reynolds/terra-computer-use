"""Click-through overlay that draws the agent's branded cursor on the desktop.

The overlay is purely visual. It is a small transparent, always-on-top window that
never takes focus and lets every mouse event through; real input is still sent by
``executor.Win32Executor``. It is hidden from screen capture, so the screenshots the
model receives are unchanged. It appears on the main monitor only.

With ``follow_pointer`` the real pointer itself temporarily becomes the branded cursor.
Windows draws it above everything, including the Start menu, which no ordinary overlay
can cover. The overlay window then only adds the glide and the click ring.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import queue
import subprocess
import sys
import threading
import time
from typing import Any, Callable

from PIL import Image, ImageChops, ImageDraw

# Branding: change these to restyle the cursor.
BRAND_NAME = "Terra"
BRAND_COLOR = (64, 210, 180)

SIZE = (40, 40)  # leaves room for the click ring; the arrowhead itself is about 19 px, like the Windows arrow
HOTSPOT = (16, 16)  # pixel inside the image that sits exactly on the target
GLIDE_SECONDS = 0.045  # visual only: the real pointer jumps straight to the target
PULSE_SECONDS = 0.18

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

_WS_POPUP = 0x80000000
_GWL_EXSTYLE = -20
_WS_EX_LAYERED = 0x00080000  # see-through
# TRANSPARENT (click-through) | TOPMOST | TOOLWINDOW (no taskbar) | NOACTIVATE
_EX_STYLE = 0x00000020 | 0x00000008 | 0x00000080 | 0x08000000
_SW_HIDE, _SW_SHOWNOACTIVATE = 0, 4
_SWP_KEEP_PLACE = 0x0001 | 0x0002 | 0x0010  # NOSIZE | NOMOVE | NOACTIVATE
_HWND_TOPMOST = wt.HWND(-1)
_WDA_EXCLUDEFROMCAPTURE = 0x11
_ULW_ALPHA = 2


class _BLENDFUNCTION(ctypes.Structure):
    _fields_ = [("BlendOp", ctypes.c_ubyte), ("BlendFlags", ctypes.c_ubyte), ("SourceConstantAlpha", ctypes.c_ubyte), ("AlphaFormat", ctypes.c_ubyte)]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG), ("biPlanes", wt.WORD), ("biBitCount", wt.WORD),
        ("biCompression", wt.DWORD), ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG),
        ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD),
    ]


def _declare(dll: Any, name: str, restype: Any, *argtypes: Any) -> None:
    fn = getattr(dll, name)
    fn.restype, fn.argtypes = restype, list(argtypes)


_declare(_user32, "CreateWindowExW", wt.HWND, wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID)
_declare(_user32, "DestroyWindow", wt.BOOL, wt.HWND)
_declare(_user32, "ShowWindow", wt.BOOL, wt.HWND, ctypes.c_int)
_declare(_user32, "SetWindowPos", wt.BOOL, wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT)
_declare(_user32, "SetWindowDisplayAffinity", wt.BOOL, wt.HWND, wt.DWORD)
_declare(_user32, "UpdateLayeredWindow", wt.BOOL, wt.HWND, wt.HDC, ctypes.POINTER(wt.POINT), ctypes.POINTER(wt.SIZE), wt.HDC, ctypes.POINTER(wt.POINT), wt.COLORREF, ctypes.POINTER(_BLENDFUNCTION), wt.DWORD)
_declare(_user32, "PeekMessageW", wt.BOOL, ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT)
_declare(_user32, "TranslateMessage", wt.BOOL, ctypes.POINTER(wt.MSG))
_declare(_user32, "DispatchMessageW", ctypes.c_ssize_t, ctypes.POINTER(wt.MSG))
_declare(_user32, "SetWindowLongW", wt.LONG, wt.HWND, ctypes.c_int, wt.LONG)
_declare(_user32, "GetSystemMetrics", ctypes.c_int, ctypes.c_int)
_declare(_user32, "CreateIconIndirect", wt.HICON, ctypes.c_void_p)
_declare(_user32, "GetIconInfo", wt.BOOL, wt.HANDLE, ctypes.c_void_p)
_declare(_user32, "LoadCursorW", wt.HANDLE, wt.HINSTANCE, ctypes.c_void_p)
_declare(_user32, "SetSystemCursor", wt.BOOL, wt.HANDLE, wt.DWORD)
_declare(_user32, "DestroyCursor", wt.BOOL, wt.HANDLE)
_declare(_user32, "SystemParametersInfoW", wt.BOOL, wt.UINT, wt.UINT, ctypes.c_void_p, wt.UINT)
_declare(_gdi32, "CreateBitmap", wt.HBITMAP, ctypes.c_int, ctypes.c_int, wt.UINT, wt.UINT, ctypes.c_void_p)
_declare(_user32, "GetCursorPos", wt.BOOL, ctypes.POINTER(wt.POINT))
_declare(_gdi32, "CreateCompatibleDC", wt.HDC, wt.HDC)
_declare(_gdi32, "DeleteDC", wt.BOOL, wt.HDC)
_declare(_gdi32, "CreateDIBSection", wt.HBITMAP, wt.HDC, ctypes.POINTER(_BITMAPINFOHEADER), wt.UINT, ctypes.POINTER(ctypes.c_void_p), wt.HANDLE, wt.DWORD)
_declare(_gdi32, "SelectObject", wt.HGDIOBJ, wt.HDC, wt.HGDIOBJ)
_declare(_gdi32, "DeleteObject", wt.BOOL, wt.HGDIOBJ)


class _ICONINFO(ctypes.Structure):
    _fields_ = [("fIcon", wt.BOOL), ("xHotspot", wt.DWORD), ("yHotspot", wt.DWORD), ("hbmMask", wt.HBITMAP), ("hbmColor", wt.HBITMAP)]


# Runs as a separate process so the pointer is restored even if the agent is killed.
# Its stdin closes when the agent exits or dies: restore now. If it gets a byte first,
# the agent finished normally: keep the branded pointer until the next mouse or key input.
_WATCHDOG = """
import ctypes, sys, time
u = ctypes.WinDLL("user32")
class Info(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint), ("tick", ctypes.c_uint)]
def last_input():
    info = Info(8, 0)
    u.GetLastInputInfo(ctypes.byref(info))
    return info.tick
try:
    if sys.stdin.buffer.read(1):
        before = last_input()
        while last_input() == before:
            time.sleep(0.03)
finally:
    u.SystemParametersInfoW(0x57, 0, None, 0)
"""


class _BrandedPointer:
    """Temporarily gives the real pointer the branded look.

    Nothing is saved to the user's settings: restoring reloads their own cursor scheme.
    A small watchdog process does that even if this one is killed.
    """

    # arrow, text, busy, link hand, busy arrow; resize and other special shapes stay as they are
    SHAPES = (32512, 32513, 32514, 32649, 32650)
    HOTSPOT = 4

    def __init__(self) -> None:
        self.active = False
        self._next_check = 0.0
        self._watchdog: subprocess.Popen | None = None

    def set_active(self, active: bool) -> None:
        if active == self.active:
            now = time.perf_counter()
            if not active or now < self._next_check:
                return
            # Windows or another program can reload the normal pointers; put ours back.
            self._next_check = now + 1.0
            if self._in_place():
                return
        if not active:
            self._restore()
            return
        if self._watchdog is None:
            flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            self._watchdog = subprocess.Popen([sys.executable, "-I", "-c", _WATCHDOG], creationflags=flags, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.active = True
        for shape in self.SHAPES:
            cursor = self._create()
            if cursor and not _user32.SetSystemCursor(cursor, shape):  # on success Windows owns it
                _user32.DestroyCursor(cursor)

    def _restore(self) -> None:
        _user32.SystemParametersInfoW(0x57, 0, None, 0)  # SPI_SETCURSORS
        self.active = False

    def close(self, linger: bool = False) -> None:
        watchdog, self._watchdog = self._watchdog, None
        if linger and self.active and watchdog is not None:
            try:
                watchdog.stdin.write(b"k")
                watchdog.stdin.close()
                watchdog.returncode = 0  # it outlives us on purpose; nothing to reap on Windows
                return
            except OSError:
                pass  # helper is gone: restore here instead
        if self.active:
            self._restore()
        if watchdog is not None:
            watchdog.kill()
            watchdog.wait(2)
            watchdog.stdin.close()

    def _in_place(self) -> bool:
        info = _ICONINFO()
        if not _user32.GetIconInfo(_user32.LoadCursorW(None, self.SHAPES[0]), ctypes.byref(info)):
            return True
        for bitmap in (info.hbmMask, info.hbmColor):
            if bitmap:
                _gdi32.DeleteObject(bitmap)
        return (info.xHotspot, info.yHotspot) == (self.HOTSPOT, self.HOTSPOT)

    @classmethod
    def _create(cls) -> Any:
        size, hot = 32, cls.HOTSPOT
        image = render_cursor().crop((HOTSPOT[0] - hot, HOTSPOT[1] - hot, HOTSPOT[0] + 28 - hot, HOTSPOT[1] + 28 - hot))
        canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        canvas.paste(image, (0, 0))
        r, g, b, a = canvas.split()
        color = _gdi32.CreateBitmap(size, size, 1, 32, Image.merge("RGBA", (b, g, r, a)).tobytes())
        mask = _gdi32.CreateBitmap(size, size, 1, 1, b"\xff" * (size * size // 8))
        try:
            return _user32.CreateIconIndirect(ctypes.byref(_ICONINFO(False, hot, hot, mask, color)))
        finally:
            _gdi32.DeleteObject(color)
            _gdi32.DeleteObject(mask)


def render_cursor(pressed: bool = False, arrow: bool = True) -> Image.Image:
    """Draw the branded cursor (RGBA) with its tip at HOTSPOT."""
    s = 8  # supersample, then shrink for smooth edges
    img = Image.new("RGBA", (SIZE[0] * s, SIZE[1] * s), (*BRAND_COLOR, 0))
    d = ImageDraw.Draw(img)
    hx, hy = HOTSPOT[0] * s, HOTSPOT[1] * s
    if pressed:
        r = 14 * s
        d.ellipse((hx - r, hy - r, hx + r, hy + r), fill=(*BRAND_COLOR, 70), outline=(*BRAND_COLOR, 255), width=2 * s)
    if not arrow:
        return img.resize(SIZE, Image.Resampling.LANCZOS)
    # Arrowhead with rounded corners: fat round strokes around a smaller shape.
    # The offset keeps the outermost point of the rounded tip on the hotspot.
    points = [(hx + (x + 2.3) * s, hy + (y + 2.3) * s) for x, y in ((0, 0), (4, 14), (6.7, 6.7), (14, 4))]
    for radius, color in ((3.2 * s, (255, 255, 255, 255)), (2 * s, (*BRAND_COLOR, 255))):
        d.polygon(points, fill=color)
        for (x1, y1), (x2, y2) in zip(points, points[1:] + points[:1]):
            d.line((x1, y1, x2, y2), fill=color, width=round(2 * radius))
            d.ellipse((x1 - radius, y1 - radius, x1 + radius, y1 + radius), fill=color)
    return img.resize(SIZE, Image.Resampling.LANCZOS)


def _premultiplied_bgra(image: Image.Image) -> bytes:
    r, g, b, a = image.split()
    r, g, b = (ImageChops.multiply(c, a) for c in (r, g, b))
    return Image.merge("RGBA", (b, g, r, a)).tobytes()


class CursorOverlay:
    """Owns the overlay window on its own thread. All public methods are thread-safe."""

    def __init__(self, *, follow_pointer: bool = False) -> None:
        self.follow_pointer = follow_pointer
        self._pointer: _BrandedPointer | None = None
        self._linger = False
        self.hwnd: int | None = None
        self.position = (0, 0)  # latest target, updated immediately
        self.hidden_from_capture = False
        self._drawn = (0, 0)
        self._visible = False
        self._pulse_until: float | None = None
        self._bitmaps: list[tuple[Any, Any, Any]] = []
        self._commands: queue.Queue[Callable[[], None] | None] = queue.Queue()
        self._ready = threading.Event()
        self._error: BaseException | None = None
        self._thread = threading.Thread(target=self._run, name="terra-cursor-overlay", daemon=True)

    def start(self) -> "CursorOverlay":
        self._thread.start()
        if not self._ready.wait(5.0):
            raise RuntimeError("cursor overlay did not start")
        if self._error is not None:
            raise RuntimeError(f"cursor overlay failed: {self._error}") from self._error
        return self

    def move_to(self, x: int, y: int, start: tuple[int, int] | None = None) -> None:
        """Dart to a virtual-screen point. Never waits, so it adds no delay to the agent."""
        self.position = (x, y)
        self._commands.put(lambda: self._glide(x, y, start))

    def click(self, x: int, y: int) -> None:
        """Show a click pulse at the point. Never waits."""
        self.position = (x, y)
        self._commands.put(lambda: self._pulse(x, y))

    def dismiss(self) -> None:
        """Remove the cursor and give back the real pointer, without waiting."""
        self._commands.put(None)

    def stop(self, *, linger: bool = False) -> None:
        """Remove the overlay. With linger, the pointer stays branded until the user's next input."""
        if self._thread.is_alive():
            self._linger = linger
            self.dismiss()
            self._thread.join(2.0)

    # ---- everything below runs on the overlay thread ----------------------------
    def _run(self) -> None:
        try:
            self._create()
        except BaseException as exc:
            self._error = exc
            self._destroy()
            self._ready.set()
            return
        self._ready.set()
        try:
            self._loop()
        finally:
            self._destroy()

    def _create(self) -> None:
        # The built-in "Static" class avoids registering a window class for every run.
        self.hwnd = _user32.CreateWindowExW(_EX_STYLE, "Static", f"{BRAND_NAME} cursor", _WS_POPUP, 0, 0, *SIZE, None, None, None, None)
        if not self.hwnd:
            raise ctypes.WinError(ctypes.get_last_error())
        # Order matters: Windows 10 refuses this on a window that is already layered.
        # Before Windows 10 2004 the cursor simply appears in screenshots.
        self.hidden_from_capture = bool(_user32.SetWindowDisplayAffinity(self.hwnd, _WDA_EXCLUDEFROMCAPTURE))
        _user32.SetWindowLongW(self.hwnd, _GWL_EXSTYLE, _EX_STYLE | _WS_EX_LAYERED)
        self._normal = self._bitmap(render_cursor())
        self._pressed = self._bitmap(render_cursor(pressed=True, arrow=not self.follow_pointer))
        self._image = self._normal
        pt = wt.POINT()
        _user32.GetCursorPos(ctypes.byref(pt))
        self.position = (pt.x, pt.y)
        if self.follow_pointer:
            self._pointer = _BrandedPointer()
        else:
            self._draw(pt.x, pt.y)

    def _bitmap(self, image: Image.Image) -> Any:
        """Load an image into a memory DC that can be drawn repeatedly."""
        pixels = _premultiplied_bgra(image)
        header = _BITMAPINFOHEADER(biSize=ctypes.sizeof(_BITMAPINFOHEADER), biWidth=image.width, biHeight=-image.height, biPlanes=1, biBitCount=32)
        bits = ctypes.c_void_p()
        dc = _gdi32.CreateCompatibleDC(None)
        bitmap = _gdi32.CreateDIBSection(dc, ctypes.byref(header), 0, ctypes.byref(bits), None, 0)
        if not bitmap:
            error = ctypes.WinError(ctypes.get_last_error())
            _gdi32.DeleteDC(dc)
            raise error
        ctypes.memmove(bits, pixels, len(pixels))
        self._bitmaps.append((dc, bitmap, _gdi32.SelectObject(dc, bitmap)))
        return dc

    def _loop(self) -> None:
        msg = wt.MSG()
        while True:
            while _user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                _user32.TranslateMessage(ctypes.byref(msg))
                _user32.DispatchMessageW(ctypes.byref(msg))
            try:
                if self._pulse_until is not None and time.perf_counter() >= self._pulse_until:
                    self._pulse_until = None
                    self._image = self._normal
                    self._rest()
                if self.follow_pointer:
                    self._follow()
                action = self._commands.get(timeout=0.03)
                if action is None:
                    return
                action()
            except queue.Empty:
                continue
            except Exception:
                pass  # a cosmetic failure must not affect the agent

    def _follow(self) -> None:
        """Brand the real pointer on the main monitor only."""
        pt = wt.POINT()
        if _user32.GetCursorPos(ctypes.byref(pt)):  # fails on the lock/UAC screen
            self.position = (pt.x, pt.y)
            self._pointer.set_active(self._on_main_monitor(pt.x, pt.y))

    @staticmethod
    def _on_main_monitor(x: int, y: int) -> bool:
        # The main monitor always starts at (0, 0).
        return 0 <= x < _user32.GetSystemMetrics(0) and 0 <= y < _user32.GetSystemMetrics(1)

    def _hide(self) -> None:
        if self._visible:
            _user32.ShowWindow(self.hwnd, _SW_HIDE)
            self._visible = False

    def _rest(self) -> None:
        """Settle after a glide or pulse; the real pointer is the cursor when it is branded."""
        if self.follow_pointer:
            self._hide()
        else:
            self._draw(*self._drawn)

    def _draw(self, x: int, y: int) -> None:
        self._drawn = (x, y)
        width, height = _user32.GetSystemMetrics(0), _user32.GetSystemMetrics(1)
        if not self._on_main_monitor(x, y):
            self._hide()
            return
        # Crop at the edges so nothing spills onto a neighboring monitor.
        left, top = x - HOTSPOT[0], y - HOTSPOT[1]
        x0, y0 = max(left, 0), max(top, 0)
        size = wt.SIZE(min(left + SIZE[0], width) - x0, min(top + SIZE[1], height) - y0)
        blend = _BLENDFUNCTION(0, 0, 255, 1)
        if not _user32.UpdateLayeredWindow(self.hwnd, None, ctypes.byref(wt.POINT(x0, y0)), ctypes.byref(size), self._image, ctypes.byref(wt.POINT(x0 - left, y0 - top)), 0, ctypes.byref(blend), _ULW_ALPHA):
            raise ctypes.WinError(ctypes.get_last_error())
        if not self._visible:
            _user32.ShowWindow(self.hwnd, _SW_SHOWNOACTIVATE)
            self._visible = True

    def _raise(self) -> None:
        # Stay above windows opened since the last action.
        _user32.SetWindowPos(self.hwnd, _HWND_TOPMOST, 0, 0, 0, 0, _SWP_KEEP_PLACE)

    def _glide(self, x: int, y: int, origin: tuple[int, int] | None = None) -> None:
        self._raise()
        x0, y0 = origin or self._drawn
        self._image, self._pulse_until = self._normal, None
        started = time.perf_counter()
        while (x0, y0) != (x, y) and (t := (time.perf_counter() - started) / GLIDE_SECONDS) < 1:
            e = 1 - (1 - t) ** 3  # ease out
            self._draw(round(x0 + (x - x0) * e), round(y0 + (y - y0) * e))
            time.sleep(0.004)
        self._drawn = (x, y)
        self._rest()

    def _pulse(self, x: int, y: int) -> None:
        self._raise()
        self._image = self._pressed
        self._pulse_until = time.perf_counter() + PULSE_SECONDS
        self._draw(x, y)

    def _destroy(self) -> None:
        if self._pointer is not None:
            self._pointer.close(linger=self._linger)
        if self.hwnd:
            _user32.DestroyWindow(self.hwnd)
            self.hwnd = None
        for dc, bitmap, previous in self._bitmaps:
            _gdi32.SelectObject(dc, previous)
            _gdi32.DeleteObject(bitmap)
            _gdi32.DeleteDC(dc)
        self._bitmaps.clear()
