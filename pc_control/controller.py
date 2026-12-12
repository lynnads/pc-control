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
