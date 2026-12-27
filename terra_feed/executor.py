"""Guarded Win32 execution of native-style computer.* action dictionaries.

No third-party automation package is required. Coordinates are virtual-screen
pixels, independent of the downscaled JPEGs sent to Terra.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import math
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

from .takeover import AGENT_INPUT_TAG, UserTookControl

user32 = ctypes.WinDLL("user32", use_last_error=True)
ULONG_PTR = ctypes.c_size_t

# SendInput / mouse_event constants
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
KEYEVENTF_EXTENDEDKEY = 0x0001
MOUSE_LEFTDOWN, MOUSE_LEFTUP = 0x0002, 0x0004
MOUSE_RIGHTDOWN, MOUSE_RIGHTUP = 0x0008, 0x0010
MOUSE_MIDDLEDOWN, MOUSE_MIDDLEUP = 0x0020, 0x0040
MOUSE_XDOWN, MOUSE_XUP = 0x0080, 0x0100
MOUSEEVENTF_WHEEL, MOUSEEVENTF_HWHEEL = 0x0800, 0x01000
# button: (down flag, up flag, mouseData)
BUTTONS = {
    "left": (MOUSE_LEFTDOWN, MOUSE_LEFTUP, 0),
    "right": (MOUSE_RIGHTDOWN, MOUSE_RIGHTUP, 0),
    "middle": (MOUSE_MIDDLEDOWN, MOUSE_MIDDLEUP, 0),
    "back": (MOUSE_XDOWN, MOUSE_XUP, 1),
    "forward": (MOUSE_XDOWN, MOUSE_XUP, 2),
}
DRAG_SPEED = 2500.0  # pixels per second: quick, but slow enough for apps to follow

VK = {
    "ctrl": 0x11, "control": 0x11, "shift": 0x10, "alt": 0x12, "win": 0x5B,
    "windows": 0x5B, "cmd": 0x5B, "super": 0x5B, "meta": 0x5B,
    "enter": 0x0D, "return": 0x0D, "esc": 0x1B, "escape": 0x1B, "tab": 0x09, "space": 0x20,
    "backspace": 0x08, "delete": 0x2E, "del": 0x2E, "insert": 0x2D, "ins": 0x2D,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27, "home": 0x24, "end": 0x23,
    "pageup": 0x21, "pgup": 0x21, "pagedown": 0x22, "pgdn": 0x22,
}
VK.update({f"f{i}": 0x6F + i for i in range(1, 25)})
EXTENDED_VKS = {0x5B, 0x5C, 0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E}
MODIFIER_VK = {"ctrl": 0x11, "control": 0x11, "shift": 0x10, "alt": 0x12, "win": 0x5B, "windows": 0x5B, "cmd": 0x5B, "super": 0x5B, "meta": 0x5B}


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD), ("dwFlags", wt.DWORD), ("time", wt.DWORD), ("dwExtraInfo", ULONG_PTR)]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD), ("time", wt.DWORD), ("dwExtraInfo", ULONG_PTR)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT)]


class _INPUT(ctypes.Structure):
    _anonymous_ = ("u",)  # type: ignore[assignment]
    _fields_ = [("type", wt.DWORD), ("u", _INPUTUNION)]


user32.SendInput.argtypes = [wt.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
user32.SendInput.restype = wt.UINT
user32.GetSystemMetrics.argtypes = [ctypes.c_int]
user32.GetSystemMetrics.restype = ctypes.c_int
user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
user32.SetCursorPos.restype = wt.BOOL
user32.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
user32.GetCursorPos.restype = wt.BOOL
user32.MapVirtualKeyW.argtypes = [wt.UINT, wt.UINT]
user32.VkKeyScanW.argtypes = [wt.WCHAR]
user32.VkKeyScanW.restype = ctypes.c_short
user32.GetKeyState.argtypes = [ctypes.c_int]
user32.GetKeyState.restype = ctypes.c_short


class ActionExecutor(Protocol):
    bounds: tuple[int, int, int, int]  # x, y, width, height

    def perform(self, command: dict[str, Any]) -> dict[str, Any]: ...


@dataclass
class Win32Executor:
    """Executes only already-validated native ``computer.*`` commands.

    Held keys and mouse buttons are tracked and released on explicit release, stop, error, or close.
    No shell/process-launch capability is exposed to the model.
    """
    # None uses per-action settling tuned for responsiveness; an explicit value overrides it.
    settle_seconds: float | None = None
    dry_run: bool = False
    held_keys: list[int] = field(default_factory=list)
    held_buttons: dict[str, tuple[int, int]] = field(default_factory=dict)  # button: where it was pressed
    interrupt: threading.Event | None = None  # set when the user takes the mouse
    overlay: Any = None  # optional CursorOverlay; visual only, owned by the caller

    def __post_init__(self) -> None:
        try:
            # Use physical pixels from the start, as mss does later, so bounds,
            # screenshots and the overlay agree on scaled displays.
            ctypes.WinDLL("shcore").SetProcessDpiAwareness(2)
        except (OSError, AttributeError):
            pass
        self.bounds = (
            user32.GetSystemMetrics(76), user32.GetSystemMetrics(77),
            user32.GetSystemMetrics(78), user32.GetSystemMetrics(79),
        )

    def _check_point(self, x: int, y: int) -> None:
        vx, vy, vw, vh = self.bounds
        if not (vx <= x < vx + vw and vy <= y < vy + vh):
            raise ValueError(f"point ({x},{y}) is outside virtual screen ({vx},{vy},{vw},{vh})")

    def _check_control(self) -> None:
        if self.interrupt is not None and self.interrupt.is_set():
            raise UserTookControl("the user took the mouse")

    def _show(self, method: str, *args: Any) -> None:
        if self.overlay is not None:
            try:
                getattr(self.overlay, method)(*args)
            except Exception:
                pass  # the overlay is cosmetic; never fail an action because of it

    def _show_click(self) -> None:
        if self.overlay is None:
            return
        # Clicks land on the real pointer, so show the pulse there even if the user moved it.
        point = wt.POINT()
        if self.dry_run or not user32.GetCursorPos(ctypes.byref(point)):
            self._show("click", *self.overlay.position)
        else:
            self._show("click", point.x, point.y)

    def _mouse(self, flags: int, data: int = 0) -> None:
        if self.dry_run:
            return
        inp = _INPUT(type=INPUT_MOUSE, mi=_MOUSEINPUT(mouseData=data & 0xFFFFFFFF, dwFlags=flags, dwExtraInfo=AGENT_INPUT_TAG))
        if user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT)) != 1:
            raise ctypes.WinError(ctypes.get_last_error())

    def _button(self, button: str, up: bool = False) -> None:
        # Windows swaps injected buttons too when the user has a left-handed mouse.
        if user32.GetSystemMetrics(23):
            button = {"left": "right", "right": "left"}.get(button, button)
        down_flag, up_flag, data = BUTTONS[button]
        self._mouse(up_flag if up else down_flag, data)

    def _pointer(self) -> tuple[int, int]:
        point = wt.POINT()
        if not user32.GetCursorPos(ctypes.byref(point)):
            raise ctypes.WinError(ctypes.get_last_error())
        return point.x, point.y

    def _press_button(self, button: str) -> None:
        if button in self.held_buttons:
            raise ValueError(f"the {button} mouse button is already held")
        # Recorded first, so a failure right after the press still releases it.
        self.held_buttons[button] = self._pointer()
        self._show_click()
        self._button(button)

    def _release_button(self, button: str) -> None:
        self._button(button, up=True)
        self.held_buttons.pop(button, None)

    def _glide_to(self, x: int, y: int) -> None:
        """Move in small steps, as apps expect while a mouse button is held."""
        if self.dry_run:
            return
        x0, y0 = self._pointer()
        seconds = min(0.8, max(0.08, math.hypot(x - x0, y - y0) / DRAG_SPEED))
        steps = max(1, round(seconds / 0.01))
        for step in range(1, steps + 1):
            self._check_control()
            if not user32.SetCursorPos(round(x0 + (x - x0) * step / steps), round(y0 + (y - y0) * step / steps)):
                raise ctypes.WinError(ctypes.get_last_error())
            time.sleep(0.01)

    def _drag(self, button: str, points: list[tuple[int, int]]) -> None:
        self._move(*points[0])
        self._press_button(button)
        if not self.dry_run:
            time.sleep(0.08)
        for x, y in points[1:]:
            self._glide_to(x, y)
        if self.dry_run:
            self._show("move_to", *points[-1], points[0])
        else:
            time.sleep(0.12)  # let the drop target react before letting go
        self._check_control()
        self._show_click()
        self._release_button(button)

    def _wheel(self, notches: int, horizontal: bool = False) -> None:
        self._mouse(MOUSEEVENTF_HWHEEL if horizontal else MOUSEEVENTF_WHEEL, notches * 120)

    def _zoom(self, notches: int) -> None:
        """Ctrl + mouse wheel, the zoom gesture of browsers, maps, documents and photos."""
        ctrl = VK["ctrl"]
        press = ctrl not in self.held_keys
        if press:
            self._virtual_key(ctrl)
        try:
            for _ in range(abs(notches)):
                self._check_control()
                self._wheel(1 if notches > 0 else -1)
                if not self.dry_run:
                    time.sleep(0.03)
        finally:
            if press:
                self._virtual_key(ctrl, up=True)

    def _move(self, x: int, y: int) -> dict[str, Any]:
        self._check_point(x, y)
        result: dict[str, Any] = {"x": x, "y": y, "verified": True}
        start = None
        if not self.dry_run:
            start = self._pointer()
            if self.held_buttons:
                self._glide_to(x, y)
            elif not user32.SetCursorPos(x, y):
                raise ctypes.WinError(ctypes.get_last_error())
            actual = self._pointer()
            if actual != (x, y):
                self._check_control()
                raise RuntimeError(f"pointer move verification failed: requested ({x},{y}), observed ({actual[0]},{actual[1]})")
            result["observed"] = list(actual)
        if not self.held_buttons or self.dry_run:
            self._show("move_to", x, y, start)
        return result

    def _cancel_drag(self) -> None:
        """End an unfinished drag where it began, so nothing is dropped in a random place."""
        if not self.held_buttons:
            return
        if not self.dry_run:
            current, origin = self._pointer(), next(iter(self.held_buttons.values()))
            if current != origin:
                user32.SetCursorPos(*origin)
                time.sleep(0.03)
        else:
            current = None
        for button in list(self.held_buttons):
            self._release_button(button)
        if current is not None:
            user32.SetCursorPos(*current)

    def _key_unicode(self, unit: int, up: bool = False) -> None:
        if self.dry_run:
            return
        flags = KEYEVENTF_UNICODE | (KEYEVENTF_KEYUP if up else 0)
        inp = _INPUT(type=INPUT_KEYBOARD, ki=_KEYBDINPUT(wVk=0, wScan=unit, dwFlags=flags))
        if user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT)) != 1:
            raise ctypes.WinError(ctypes.get_last_error())

    def _virtual_key(self, vk: int, up: bool = False) -> None:
        if self.dry_run:
            return
        scan = user32.MapVirtualKeyW(vk, 0)
        flags = (KEYEVENTF_KEYUP if up else 0) | (KEYEVENTF_EXTENDEDKEY if vk in EXTENDED_VKS else 0)
        inp = _INPUT(type=INPUT_KEYBOARD, ki=_KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags))
        if user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT)) != 1:
            raise ctypes.WinError(ctypes.get_last_error())

    def _tap_virtual_key(self, vk: int) -> None:
        self._virtual_key(vk)
        time.sleep(0.025)
        self._virtual_key(vk, up=True)

    def _press_chord(self, chord: str) -> list[str]:
        parts = [p.strip().lower() for p in chord.split("+")]
        if len(parts) < 2 or len(parts) > 4 or not all(p in MODIFIER_VK for p in parts[:-1]):
            raise ValueError(f"invalid key chord {chord!r}")
        primary_name = parts[-1]
        if len(primary_name) == 1 and primary_name.isascii() and primary_name.isalnum():
            primary_vk = ord(primary_name.upper())
        elif primary_name in VK and primary_name not in MODIFIER_VK:
            primary_vk = VK[primary_name]
        else:
            raise ValueError(f"invalid primary key {primary_name!r} in chord {chord!r}")
        modifier_vks = [MODIFIER_VK[p] for p in parts[:-1]]
        pressed: list[int] = []
        try:
            for vk in modifier_vks:
                self._virtual_key(vk)
                pressed.append(vk)
                time.sleep(0.025)
            self._tap_virtual_key(primary_vk)
        finally:
            for vk in reversed(pressed):
                self._virtual_key(vk, up=True)
                time.sleep(0.015)
        return parts

    def _type_text(self, text: str) -> None:
        for ch in text.replace("\r\n", "\n"):
            self._check_control()
            if not self._type_key(ch):
                # Not on this keyboard layout (emoji, accents...): send the character itself.
                data = ch.encode("utf-16-le")
                for i in range(0, len(data), 2):
                    unit = int.from_bytes(data[i:i + 2], "little")
                    self._key_unicode(unit)
                    self._key_unicode(unit, up=True)
            if not self.dry_run:
                time.sleep(0.008)

    def _type_key(self, ch: str) -> bool:
        """Press the physical key for a character, as a person would. False if there is none."""
        if ch == "\n":
            vk, shift = VK["enter"], False
        else:
            scan = user32.VkKeyScanW(ch) if ord(ch) <= 0xFFFF else -1
            if scan == -1 or (scan >> 8) & ~1:  # no key, or it needs AltGr/Ctrl
                return False
            vk, shift = scan & 0xFF, bool(scan >> 8)
            if ch.isalpha() and user32.GetKeyState(0x14) & 1:  # Caps Lock inverts Shift for letters
                shift = not shift
        shift = shift and VK["shift"] not in self.held_keys
        if shift:
            self._virtual_key(VK["shift"])
        try:
            self._virtual_key(vk)
            self._virtual_key(vk, up=True)
        finally:
            if shift:
                self._virtual_key(VK["shift"], up=True)
        return True

    def release_all(self) -> None:
        for button in list(self.held_buttons):
            self._release_button(button)
        while self.held_keys:
            # Forget a key only once its key-up was sent, so close() can retry.
            self._virtual_key(self.held_keys[-1], up=True)
            self.held_keys.pop()

    def perform(self, command: dict[str, Any]) -> dict[str, Any]:
        try:
            self._check_control()
            result = self._perform(command)
            self._check_control()
            return result
        except BaseException:
            self.close()  # never leave keys or buttons held after a failed or interrupted action
            raise

    def _perform(self, command: dict[str, Any]) -> dict[str, Any]:
        kind = str(command.get("type"))
        if kind == "computer.move":
            x, y = int(command["x"]["absolute"]), int(command["y"]["absolute"])
            result = self._move(x, y)
        elif kind == "computer.click":
            button, count = command.get("button", "left"), command.get("count", 1)
            if button not in BUTTONS or not isinstance(count, int) or not 1 <= count <= 3:
                raise ValueError("computer.click requires a known button and a count of 1 to 3")
            for number in range(count):
                if number:
                    time.sleep(0.05)
                self._press_button(button)
                time.sleep(0.04)
                self._release_button(button)
            result = {"button": button, "count": count}
        elif kind == "computer.drag":
            button, points = command.get("button", "left"), [(int(x), int(y)) for x, y in command["points"]]
            if button not in BUTTONS or len(points) < 2:
                raise ValueError("computer.drag requires a known button and at least two points")
            for x, y in points:
                self._check_point(x, y)
            self._drag(button, points)
            result = {"button": button, "from": list(points[0]), "to": list(points[-1])}
        elif kind == "computer.mouse_down":
            self._press_button(command.get("button", "left"))
            result = {"button": command.get("button", "left")}
        elif kind == "computer.mouse_up":
            button = command.get("button", "left")
            if button not in self.held_buttons:
                raise ValueError(f"the {button} mouse button is not held")
            self._release_button(button)
            result = {"button": button}
        elif kind == "computer.zoom":
            direction, amount = command.get("direction"), command.get("amount", 1)
            if direction not in ("in", "out") or not isinstance(amount, int) or not 1 <= amount <= 10:
                raise ValueError("computer.zoom requires direction in/out and amount 1 to 10")
            self._zoom(amount if direction == "in" else -amount)
            result = {"direction": direction, "amount": amount}
        elif kind == "computer.scroll":
            direction, amount = command.get("direction"), command.get("amount", 3)
            if direction not in ("up", "down", "left", "right") or not isinstance(amount, int) or isinstance(amount, bool) or not 1 <= amount <= 20:
                raise ValueError("computer.scroll requires direction up/down/left/right and integer amount 1..20")
            self._wheel(amount if direction in ("up", "right") else -amount, horizontal=direction in ("left", "right"))
            result = {"direction": direction, "amount": amount}
        elif kind == "computer.text":
            text = str(command["text"])
            self._type_text(text)
            result = {"characters": len(text)}
        elif kind == "computer.press":
            ch = str(command["character"])
            if len(ch) == 1:
                self._type_text(ch)
                result = {"character": ch}
            elif "+" in ch:
                keys = self._press_chord(ch)
                result = {"keys": keys, "character": ch}
            else:
                name = ch.lower()
                if name not in VK:
                    raise ValueError(f"computer.press requires one typed character, a named key, or a chord such as Ctrl+L; got {ch!r}")
                self._tap_virtual_key(VK[name])
                result = {"key": name, "character": ch}
        elif kind == "computer.hold":
            name = str(command["key"]).lower()
            vk = VK[name]
            if vk in self.held_keys:
                raise ValueError(f"key {name} is already held")
            self._virtual_key(vk)
            self.held_keys.append(vk)
            result = {"key": name}
        elif kind == "computer.release":
            result = {"released_keys": len(self.held_keys), "released_buttons": list(self.held_buttons)}
            self.release_all()
        elif kind == "computer.inspect":
            result = {"observed": True}
        elif kind == "computer.wait":
            seconds = command.get("seconds")
            if not isinstance(seconds, int) or isinstance(seconds, bool) or not 1 <= seconds <= 15:
                raise ValueError("computer.wait requires integer seconds from 1 through 15")
            if not self.dry_run:
                if self.interrupt is not None:
                    self.interrupt.wait(seconds)
                else:
                    time.sleep(seconds)
            result = {"waited_seconds": seconds}
        elif kind == "computer.stop":
            self.release_all()
            result = {"stopped": True}
        else:
            raise ValueError(f"unsupported native command {kind!r}")
        if not self.dry_run:
            if self.settle_seconds is not None:
                delay = self.settle_seconds
            else:
                delay = {
                    "computer.move": 0.035, "computer.click": 0.14, "computer.drag": 0.20, "computer.mouse_down": 0.05, "computer.mouse_up": 0.14, "computer.zoom": 0.20, "computer.scroll": 0.08, "computer.text": 0.18,
                    "computer.press": 0.20, "computer.hold": 0.04, "computer.release": 0.04,
                    "computer.inspect": 0.0, "computer.stop": 0.0, "computer.wait": 0.0,
                }.get(kind, 0.10)
            if delay > 0:
                time.sleep(delay)
        return {"ok": True, "type": kind, **result}

    def close(self) -> None:
        for finish in (self._cancel_drag, self.release_all):
            try:
                finish()
            except Exception:
                pass
