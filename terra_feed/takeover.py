"""Notices when the user takes the mouse, so the agent can hand control back.

Uses Raw Input, which only listens: it cannot delay or block the mouse. The agent's
own clicks and scrolls carry AGENT_INPUT_TAG, and SetCursorPos produces no raw input,
so everything else is the user.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import threading
import time
from typing import Callable

AGENT_INPUT_TAG = 0x54455252  # "TERR"
MOVE_THRESHOLD = 12      # mouse counts within MOVE_WINDOW; ignores a bumped desk
MOVE_WINDOW = 0.25
QUIET_BEFORE_ARMING = 0.7  # let the movement that launched the agent finish...
MAX_ARMING_DELAY = 3.0     # ...but never ignore the user for longer than this

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_WM_QUIT, _WM_INPUT = 0x0012, 0x00FF
_RID_INPUT = 0x10000003
_RIDEV_INPUTSINK = 0x00000100
_HWND_MESSAGE = wt.HWND(-3)


class UserTookControl(Exception):
    """Raised instead of sending input once the user has taken the mouse."""


class _RAWINPUTDEVICE(ctypes.Structure):
    _fields_ = [("usUsagePage", wt.USHORT), ("usUsage", wt.USHORT), ("dwFlags", wt.DWORD), ("hwndTarget", wt.HWND)]


class _RAWINPUTHEADER(ctypes.Structure):
    _fields_ = [("dwType", wt.DWORD), ("dwSize", wt.DWORD), ("hDevice", wt.HANDLE), ("wParam", wt.WPARAM)]


class _RAWMOUSE(ctypes.Structure):
    _fields_ = [
        ("usFlags", wt.USHORT), ("_pad", wt.USHORT), ("usButtonFlags", wt.USHORT), ("usButtonData", wt.USHORT),
        ("ulRawButtons", wt.ULONG), ("lLastX", wt.LONG), ("lLastY", wt.LONG), ("ulExtraInformation", wt.ULONG),
    ]


class _RAWINPUT(ctypes.Structure):
    _fields_ = [("header", _RAWINPUTHEADER), ("mouse", _RAWMOUSE)]


_user32.CreateWindowExW.restype = wt.HWND
_user32.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID]
_user32.DestroyWindow.argtypes = [wt.HWND]
_user32.RegisterRawInputDevices.argtypes = [ctypes.POINTER(_RAWINPUTDEVICE), wt.UINT, wt.UINT]
_user32.GetRawInputData.argtypes = [wt.HANDLE, wt.UINT, ctypes.c_void_p, ctypes.POINTER(wt.UINT), wt.UINT]
_user32.GetRawInputData.restype = wt.UINT
_user32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
_user32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
_user32.PostThreadMessageW.argtypes = [wt.DWORD, wt.UINT, wt.WPARAM, wt.LPARAM]


class UserTakeover:
    """Sets ``event`` (once) and calls ``on_takeover`` when the user uses the mouse."""

    def __init__(self, on_takeover: Callable[[], None] | None = None, event: threading.Event | None = None) -> None:
        self.event = event or threading.Event()
        self._on_takeover = on_takeover
        self._ready = threading.Event()
        self._error: BaseException | None = None
        self._thread_id = 0
        self._armed = False
        self._recent: list[tuple[float, float]] = []
        self._last_absolute: tuple[int, int] | None = None
        self._thread = threading.Thread(target=self._run, name="terra-user-takeover", daemon=True)

    def start(self) -> "UserTakeover":
        self._thread.start()
        if not self._ready.wait(5.0):
            raise RuntimeError("mouse monitor did not start")
        if self._error is not None:
            raise RuntimeError(f"mouse monitor failed: {self._error}") from self._error
        return self

    def stop(self) -> None:
        if self._thread.is_alive():
            _user32.PostThreadMessageW(self._thread_id, _WM_QUIT, 0, 0)
            self._thread.join(2.0)

    def _run(self) -> None:
        hwnd = None
        try:
            self._thread_id = _kernel32.GetCurrentThreadId()
            hwnd = _user32.CreateWindowExW(0, "Static", None, 0, 0, 0, 0, 0, _HWND_MESSAGE, None, None, None)
            if not hwnd:
                raise ctypes.WinError(ctypes.get_last_error())
            device = _RAWINPUTDEVICE(1, 2, _RIDEV_INPUTSINK, hwnd)  # generic desktop / mouse
            if not _user32.RegisterRawInputDevices(ctypes.byref(device), 1, ctypes.sizeof(device)):
                raise ctypes.WinError(ctypes.get_last_error())
            self._started = self._last_activity = time.perf_counter()
            self._ready.set()
            msg = wt.MSG()
            while _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == _WM_INPUT and not self.event.is_set():
                    self._read(msg.lParam)
                _user32.DispatchMessageW(ctypes.byref(msg))
        except BaseException as exc:
            self._error = exc
        finally:
            if hwnd:
                _user32.DestroyWindow(hwnd)
            self._ready.set()

    def _read(self, handle: int) -> None:
        data = _RAWINPUT()
        size = wt.UINT(ctypes.sizeof(data))
        got = _user32.GetRawInputData(handle, _RID_INPUT, ctypes.byref(data), ctypes.byref(size), ctypes.sizeof(_RAWINPUTHEADER))
        if got in (0, 0xFFFFFFFF) or data.header.dwType != 0 or data.mouse.ulExtraInformation == AGENT_INPUT_TAG:
            return
        mouse = data.mouse
        x, y = mouse.lLastX, mouse.lLastY
        if mouse.usFlags & 1:  # absolute device (remote desktop, tablet): 0..65535 across the screen
            last, self._last_absolute = self._last_absolute, (x, y)
            x, y = ((x - last[0]) // 32, (y - last[1]) // 32) if last else (0, 0)
        if mouse.usButtonFlags or x or y:
            self._activity(MOVE_THRESHOLD if mouse.usButtonFlags else (x * x + y * y) ** 0.5)

    def _activity(self, amount: float) -> None:
        now = time.perf_counter()
        if now - self._last_activity >= QUIET_BEFORE_ARMING or now - self._started >= MAX_ARMING_DELAY:
            self._armed = True
        self._last_activity = now
        if not self._armed:
            return
        self._recent = [(t, a) for t, a in self._recent if now - t <= MOVE_WINDOW]
        self._recent.append((now, amount))
        if sum(a for _, a in self._recent) >= MOVE_THRESHOLD:
            self.event.set()
            if self._on_takeover is not None:
                try:
                    self._on_takeover()
                except Exception:
                    pass
