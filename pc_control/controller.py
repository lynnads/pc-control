"""Foreground Windows input controller with Win32 Unicode support and failsafe."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import struct
import sys
import threading
import time
from typing import Callable

import pyautogui
import pyperclip


class EmergencyStopError(RuntimeError):
    """Raised when the user triggers the global emergency stop hotkey."""


# Win32 SendInput structures with full union members so sizeof(_INPUT) == 40 on 64-bit Windows.
_INPUT_KEYBOARD = 1
_KEYEVENTF_UNICODE = 0x0004
_KEYEVENTF_KEYUP = 0x0002
_ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", _MOUSEINPUT),
        ("ki", _KEYBDINPUT),
        ("hi", _HARDWAREINPUT),
    ]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("union", _INPUT_UNION)]


def _send_unicode_char(ch: str) -> bool:
    """Send a Unicode character (including surrogate pairs) via Win32 SendInput."""
    if not ch:
        return True
    raw = ch.encode("utf-16-le")
    code_units = struct.unpack(f"<{len(raw) // 2}H", raw)
    events: list[_INPUT] = []
    for unit in code_units:
        events.append(
            _INPUT(
                type=_INPUT_KEYBOARD,
                union=_INPUT_UNION(
                    ki=_KEYBDINPUT(
                        wVk=0,
                        wScan=unit,
                        dwFlags=_KEYEVENTF_UNICODE,
                        time=0,
                        dwExtraInfo=0,
                    )
                ),
            )
        )
        events.append(
            _INPUT(
                type=_INPUT_KEYBOARD,
                union=_INPUT_UNION(
                    ki=_KEYBDINPUT(
                        wVk=0,
                        wScan=unit,
                        dwFlags=_KEYEVENTF_UNICODE | _KEYEVENTF_KEYUP,
                        time=0,
                        dwExtraInfo=0,
                    )
                ),
            )
        )
    arr = (_INPUT * len(events))(*events)
    sent = ctypes.windll.user32.SendInput(len(events), arr, ctypes.sizeof(_INPUT))
    return sent == len(events)


class FailsafeGuard:
    """Context manager listening for a global emergency stop hotkey (default: F12)."""

    def __init__(self, stop_key: str = "f12") -> None:
        self.stop_key = stop_key.lower()
        self.stop_event = threading.Event()
        self._listener: object | None = None

    def _on_press(self, key: object) -> None:
        name = getattr(key, "name", None)
        char = getattr(key, "char", None)
        pressed = (name or char or "").lower()
        if pressed == self.stop_key:
            self.stop_event.set()

    def __enter__(self) -> FailsafeGuard:
        from pynput import keyboard

        self._listener = keyboard.Listener(on_press=self._on_press)
        self._listener.start()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        if self._listener is not None:
            self._listener.stop()
            self._listener = None


class InputController:
    """High-level foreground mouse and keyboard controller."""

    def __init__(
        self,
        stop_event: threading.Event | None = None,
        pause: float = 0.05,
        confirm_callback: Callable[[str], bool] | None = None,
    ) -> None:
        pyautogui.FAILSAFE = True
        pyautogui.PAUSE = pause
        self._stop_event = stop_event
        self._confirm_callback = confirm_callback

    def check_stop(self) -> None:
        """Raise EmergencyStopError if the stop event is triggered."""
        if self._stop_event is not None and self._stop_event.is_set():
            raise EmergencyStopError("Execution stopped by user failsafe hotkey.")

    def _confirm(self, description: str) -> None:
        if self._confirm_callback is not None and not self._confirm_callback(description):
            raise EmergencyStopError(f"Action rejected by confirmation hook: {description}")

    def move_to(self, x: int, y: int, duration: float = 0.15) -> None:
        self.check_stop()
        pyautogui.moveTo(x, y, duration=duration)

    def click(
        self,
        x: int,
        y: int,
        button: str = "left",
        clicks: int = 1,
        duration: float = 0.12,
    ) -> None:
        self.check_stop()
        self._confirm(f"click({x}, {y}, button={button}, clicks={clicks})")
        pyautogui.moveTo(x, y, duration=duration)
        pyautogui.click(x=x, y=y, clicks=clicks, interval=0.08, button=button)

    def drag(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        duration: float = 0.35,
        button: str = "left",
    ) -> None:
        self.check_stop()
        self._confirm(f"drag({x1}, {y1} -> {x2}, {y2})")
        pyautogui.moveTo(x1, y1, duration=0.1)
        pyautogui.dragTo(x2, y2, duration=duration, button=button)

    def scroll(self, amount: int, x: int | None = None, y: int | None = None) -> None:
        self.check_stop()
        self._confirm(f"scroll({amount}, x={x}, y={y})")
        if x is not None and y is not None:
            pyautogui.moveTo(x, y, duration=0.08)
        pyautogui.scroll(amount)

    def _paste_via_clipboard(self, text: str) -> None:
        """Paste text via Ctrl+V while preserving and restoring the previous clipboard."""
        old_clip: str | None = None
        has_old = False
        try:
            old_clip = pyperclip.paste()
            has_old = True
        except Exception:
            has_old = False

        try:
            pyperclip.copy(text)
            pyautogui.hotkey("ctrl", "v")
            time.sleep(0.08)
        finally:
            if has_old and old_clip is not None:
                try:
                    pyperclip.copy(old_clip)
                except Exception:
                    pass

    def type_text(
        self,
        text: str,
        press_enter: bool = False,
        use_clipboard: bool = False,
    ) -> None:
        """Type arbitrary Unicode/Chinese/Emoji text safely."""
        self.check_stop()
        self._confirm(f"type_text({text!r})")

        if use_clipboard or sys.platform != "win32":
            self._paste_via_clipboard(text)
        else:
            for idx, ch in enumerate(text):
                self.check_stop()
                if ch == "\n":
                    pyautogui.press("enter")
                elif ch == "\t":
                    pyautogui.press("tab")
                else:
                    if not _send_unicode_char(ch):
                        self._paste_via_clipboard(text[idx:])
                        break
                    time.sleep(0.005)

        if press_enter:
            pyautogui.press("enter")

    def hotkey(self, *keys: str) -> None:
        self.check_stop()
        self._confirm(f"hotkey({', '.join(keys)})")
        pyautogui.hotkey(*keys)

    def wait(self, seconds: float) -> None:
        end = time.monotonic() + max(0.0, seconds)
        while time.monotonic() < end:
            self.check_stop()
            time.sleep(min(0.1, end - time.monotonic()))


# --- Background (window-message) input support ---------------------------------
_WM_MOUSEMOVE = 0x0200
_WM_LBUTTONDOWN = 0x0201
_WM_LBUTTONUP = 0x0202
_WM_LBUTTONDBLCLK = 0x0203
_WM_RBUTTONDOWN = 0x0204
_WM_RBUTTONUP = 0x0205
_WM_RBUTTONDBLCLK = 0x0206
_WM_MBUTTONDOWN = 0x0207
_WM_MBUTTONUP = 0x0208
_WM_MBUTTONDBLCLK = 0x0209
_WM_MOUSEWHEEL = 0x020A
_WM_KEYDOWN = 0x0100
_WM_KEYUP = 0x0101
_WM_CHAR = 0x0102
_MK_LBUTTON = 0x0001
_MK_RBUTTON = 0x0002
_MK_MBUTTON = 0x0010
_WHEEL_DELTA = 120

_MOUSE_BUTTON_MESSAGES: dict[str, tuple[int, int, int, int]] = {
    "left": (_WM_LBUTTONDOWN, _WM_LBUTTONUP, _WM_LBUTTONDBLCLK, _MK_LBUTTON),
    "right": (_WM_RBUTTONDOWN, _WM_RBUTTONUP, _WM_RBUTTONDBLCLK, _MK_RBUTTON),
    "middle": (_WM_MBUTTONDOWN, _WM_MBUTTONUP, _WM_MBUTTONDBLCLK, _MK_MBUTTON),
}

_SPECIAL_KEY_VK: dict[str, int] = {
    "enter": 0x0D,
    "return": 0x0D,
    "esc": 0x1B,
    "escape": 0x1B,
    "tab": 0x09,
    "space": 0x20,
    "backspace": 0x08,
    "delete": 0x2E,
    "del": 0x2E,
    "insert": 0x2D,
    "up": 0x26,
    "down": 0x28,
    "left": 0x25,
    "right": 0x27,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pagedown": 0x22,
    "pgup": 0x21,
    "pgdn": 0x22,
    "ctrl": 0x11,
    "control": 0x11,
    "alt": 0x12,
    "shift": 0x10,
    "win": 0x5B,
    "minus": 0xBD,
    "-": 0xBD,
    "=": 0xBB,
    "[": 0xDB,
    "]": 0xDD,
    "\\": 0xDC,
    ";": 0xBA,
    "'": 0xDE,
    ",": 0xBC,
    ".": 0xBE,
    "/": 0xBF,
    "`": 0xC0,
}
for _f_index in range(1, 13):
    _SPECIAL_KEY_VK[f"f{_f_index}"] = 0x6F + _f_index


def _key_to_vk(key: str) -> int:
    """Translate a pyautogui-style key name into a Windows virtual-key code."""
    name = str(key).strip().lower()
    if not name:
        raise ValueError("Empty key name")
    if name in _SPECIAL_KEY_VK:
        return _SPECIAL_KEY_VK[name]
    if len(name) == 1 and name.isascii() and name.isalnum():
        return ord(name.upper())
    raise ValueError(f"Unsupported key for background input: {key!r}")


class BackgroundInputController(InputController):
    """Send mouse/keyboard messages directly to a target window via Win32 PostMessage.

    Uses WM_MOUSEMOVE / WM_LBUTTONDOWN / WM_CHAR / WM_KEYDOWN etc., so it does not move
    the physical cursor or steal foreground focus — useful for scripting several windows
    (e.g. multiple game clients). Standard Win32 controls honor posted messages; apps or
    games that read Raw Input / DirectInput directly may ignore them, in which case use
    the foreground InputController instead.
    """

    def __init__(
        self,
        hwnd: int,
        stop_event: threading.Event | None = None,
        pause: float = 0.05,
        confirm_callback: Callable[[str], bool] | None = None,
    ) -> None:
        if sys.platform != "win32":
            raise RuntimeError("BackgroundInputController is only supported on Windows")
        super().__init__(
            stop_event=stop_event,
            pause=pause,
            confirm_callback=confirm_callback,
        )
        self.hwnd = int(hwnd)

    def _post(self, message: int, wparam: int = 0, lparam: int = 0) -> bool:
        """Post a window message to the bound window handle."""
        user32 = ctypes.windll.user32
        post = user32.PostMessageW
        post.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        post.restype = wintypes.BOOL
        return bool(
            post(
                wintypes.HWND(self.hwnd),
                message,
                wintypes.WPARAM(wparam),
                wintypes.LPARAM(lparam),
            )
        )

    def _client_point(self, x: int, y: int) -> tuple[int, int] | None:
        """Convert physical screen coordinates into client coordinates of the bound window."""
        user32 = ctypes.windll.user32
        pt = wintypes.POINT(int(x), int(y))
        if not user32.ScreenToClient(wintypes.HWND(self.hwnd), ctypes.byref(pt)):
            return None
        return int(pt.x), int(pt.y)

    def _client_center_screen(self) -> tuple[int, int] | None:
        """Return screen coordinates of the client-area center of the bound window."""
        user32 = ctypes.windll.user32
        rect = wintypes.RECT()
        if not user32.GetClientRect(wintypes.HWND(self.hwnd), ctypes.byref(rect)):
            return None
        pt = wintypes.POINT(
            (int(rect.left) + int(rect.right)) // 2,
            (int(rect.top) + int(rect.bottom)) // 2,
        )
        if not user32.ClientToScreen(wintypes.HWND(self.hwnd), ctypes.byref(pt)):
            return None
        return int(pt.x), int(pt.y)

    @staticmethod
    def _pack_xy(x: int, y: int) -> int:
        return ((int(y) & 0xFFFF) << 16) | (int(x) & 0xFFFF)

    def _post_key(self, vk: int, key_down: bool) -> None:
        scan = 0
        try:
            scan = int(ctypes.windll.user32.MapVirtualKeyW(int(vk), 0)) & 0xFF
        except Exception:
            pass
        lparam = 1 | (scan << 16)
        if not key_down:
            lparam |= (1 << 30) | (1 << 31)
        self._post(_WM_KEYDOWN if key_down else _WM_KEYUP, vk, lparam)

    def move_to(self, x: int, y: int, duration: float = 0.15) -> None:
        self.check_stop()
        pt = self._client_point(x, y)
        if pt is None:
            raise RuntimeError(f"Failed to map screen point ({x}, {y}) for hwnd {self.hwnd}")
        self._post(_WM_MOUSEMOVE, 0, self._pack_xy(*pt))

    def click(
        self,
        x: int,
        y: int,
        button: str = "left",
        clicks: int = 1,
        duration: float = 0.12,
    ) -> None:
        self.check_stop()
        self._confirm(f"click({x}, {y}, button={button}, clicks={clicks})")
        messages = _MOUSE_BUTTON_MESSAGES.get(str(button).lower())
        if messages is None:
            raise ValueError(f"Unsupported mouse button: {button!r}")
        down, up, dblclk, flag = messages
        pt = self._client_point(x, y)
        if pt is None:
            raise RuntimeError(f"Failed to map screen point ({x}, {y}) for hwnd {self.hwnd}")
        lp = self._pack_xy(*pt)
        self._post(_WM_MOUSEMOVE, 0, lp)
        total = max(1, int(clicks))
        self._post(down, flag, lp)
        self._post(up, 0, lp)
        for index in range(1, total):
            self._post(dblclk if index == 1 else down, flag, lp)
            self._post(up, 0, lp)

    def drag(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        duration: float = 0.35,
        button: str = "left",
    ) -> None:
        self.check_stop()
        self._confirm(f"drag({x1}, {y1} -> {x2}, {y2})")
        messages = _MOUSE_BUTTON_MESSAGES.get(str(button).lower())
        if messages is None:
            raise ValueError(f"Unsupported mouse button: {button!r}")
        down, up, _dblclk, flag = messages
        start = self._client_point(x1, y1)
        end = self._client_point(x2, y2)
        if start is None or end is None:
            raise RuntimeError("Failed to map drag coordinates for background window")
        self._post(_WM_MOUSEMOVE, 0, self._pack_xy(*start))
        self._post(down, flag, self._pack_xy(*start))
        steps = max(2, min(60, int(max(0.05, duration) / 0.02)))
        for step in range(1, steps + 1):
            self.check_stop()
            cx = round(start[0] + (end[0] - start[0]) * step / steps)
            cy = round(start[1] + (end[1] - start[1]) * step / steps)
            self._post(_WM_MOUSEMOVE, flag, self._pack_xy(cx, cy))
            self.wait(0.01)
        self._post(up, 0, self._pack_xy(*end))

    def scroll(self, amount: int, x: int | None = None, y: int | None = None) -> None:
        self.check_stop()
        if x is None or y is None:
            center = self._client_center_screen()
            if center is None:
                raise RuntimeError("Failed to resolve background window client center")
            screen_x, screen_y = center
        else:
            screen_x, screen_y = int(x), int(y)
        delta = int(round(float(amount) * _WHEEL_DELTA))
        if delta == 0:
            return
        max_step = _WHEEL_DELTA * 12
        remaining = delta
        while remaining != 0:
            self.check_stop()
            step = max(-max_step, min(max_step, remaining))
            remaining -= step
            wparam = (step & 0xFFFF) << 16
            self._post(_WM_MOUSEWHEEL, wparam, self._pack_xy(screen_x, screen_y))

    def type_text(
        self,
        text: str,
        press_enter: bool = False,
        use_clipboard: bool = False,
    ) -> None:
        """Post Unicode WM_CHAR messages to the target window."""
        self.check_stop()
        self._confirm(f"type_text({text!r})")
        raw = text.encode("utf-16-le")
        code_units = struct.unpack(f"<{len(raw) // 2}H", raw)
        for unit in code_units:
            self.check_stop()
            if unit == 0x0A:
                self._post_key(0x0D, True)
                self._post_key(0x0D, False)
            else:
                self._post(_WM_CHAR, unit, 1)
        if press_enter:
            self._post_key(0x0D, True)
            self._post_key(0x0D, False)

    def hotkey(self, *keys: str) -> None:
        self.check_stop()
        self._confirm(f"hotkey({', '.join(keys)})")
        vks = [_key_to_vk(key) for key in keys]
        for vk in vks:
            self._post_key(vk, True)
        for vk in reversed(vks):
            self._post_key(vk, False)
