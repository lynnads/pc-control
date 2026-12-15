"""Elevated input helper: executes mouse/keyboard commands as Administrator.

Pure ctypes (no numpy / pyautogui imports) so it stays tiny even when the system
is low on memory. Start once from an elevated PowerShell / terminal:

    python tools/elevated_input_helper.py --queue-dir <queue_dir>

It polls ``cmd.json`` in the queue directory and writes ``result.json``.
Send ``{"actions":[{"action":"quit"}]}`` to stop it.
"""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import struct
import sys
import time
import traceback

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_QUEUE_DIR = ROOT / "traces" / "_elevated_queue"
user32 = ctypes.windll.user32


def enable_dpi_awareness() -> None:
    try:
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            pass


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def get_cursor_pos() -> list[int] | None:
    pt = wintypes.POINT()
    if not user32.GetCursorPos(ctypes.byref(pt)):
        return None
    return [int(pt.x), int(pt.y)]


# --- mouse -------------------------------------------------------------------
_MOUSEEVENTF_MOVE = 0x0001
_MOUSEEVENTF_LEFTDOWN = 0x0002
_MOUSEEVENTF_LEFTUP = 0x0004
_MOUSEEVENTF_RIGHTDOWN = 0x0008
_MOUSEEVENTF_RIGHTUP = 0x0010
_MOUSEEVENTF_MIDDLEDOWN = 0x0020
_MOUSEEVENTF_MIDDLEUP = 0x0040
_MOUSEEVENTF_WHEEL = 0x0800
_MOUSEEVENTF_ABSOLUTE = 0x8000
_MOUSEEVENTF_VIRTUALDESK = 0x4000

_BUTTON_EVENTS = {
    "left": (_MOUSEEVENTF_LEFTDOWN, _MOUSEEVENTF_LEFTUP),
    "right": (_MOUSEEVENTF_RIGHTDOWN, _MOUSEEVENTF_RIGHTUP),
    "middle": (_MOUSEEVENTF_MIDDLEDOWN, _MOUSEEVENTF_MIDDLEUP),
}
_BUTTON_FLAGS = {"left", "right", "middle"}


def _mouse_event(flags: int, dx: int = 0, dy: int = 0, data: int = 0) -> None:
    user32.mouse_event(flags, int(dx), int(dy), int(data), 0)


def _send_mouse_move_abs(x: int, y: int) -> bool:
    """Move the cursor via SendInput absolute movement (visible to Raw Input / DirectInput)."""
    vx = user32.GetSystemMetrics(76)
    vy = user32.GetSystemMetrics(77)
    vw = user32.GetSystemMetrics(78) or user32.GetSystemMetrics(0) or 1
    vh = user32.GetSystemMetrics(79) or user32.GetSystemMetrics(1) or 1
    nx = int(round((int(x) - vx) * 65535 / max(1, vw - 1)))
    ny = int(round((int(y) - vy) * 65535 / max(1, vh - 1)))
    flags = _MOUSEEVENTF_MOVE | _MOUSEEVENTF_ABSOLUTE | _MOUSEEVENTF_VIRTUALDESK
    event = _INPUT(
        type=0,  # INPUT_MOUSE
        union=_INPUT_UNION(
            mi=_MOUSEINPUT(
                dx=nx,
                dy=ny,
                mouseData=0,
                dwFlags=flags,
                time=0,
                dwExtraInfo=0,
            )
        ),
    )
    arr = (_INPUT * 1)(event)
    sent = user32.SendInput(1, arr, ctypes.sizeof(_INPUT))
    return sent == 1


def _move_checked(x: int, y: int, tolerance: int = 2) -> None:
    x, y = int(x), int(y)
    # Prefer real input events: games reading Raw Input / DirectInput ignore SetCursorPos.
    try:
        _send_mouse_move_abs(x, y)
    except Exception:
        pass
    actual = get_cursor_pos()
    for _ in range(5):
        if actual is not None and abs(actual[0] - x) <= tolerance and abs(actual[1] - y) <= tolerance:
            return
        time.sleep(0.02)
        actual = get_cursor_pos()
    # Fallback: SetCursorPos for environments where SendInput did not move the cursor.
    user32.SetCursorPos(x, y)
    actual = get_cursor_pos()
    for _ in range(5):
        if actual is not None and abs(actual[0] - x) <= tolerance and abs(actual[1] - y) <= tolerance:
            return
        time.sleep(0.02)
        actual = get_cursor_pos()
    if actual is not None:
        raise RuntimeError(f"cursor did not reach ({x},{y}); actual={actual}")


def _mouse_click(x: int, y: int, button: str, clicks: int) -> None:
    key = str(button).lower()
    if key not in _BUTTON_FLAGS:
        raise ValueError(f"unsupported mouse button: {button!r}")
    down, up = _BUTTON_EVENTS[key]
    _move_checked(x, y)
    for index in range(max(1, int(clicks))):
        _mouse_event(down)
        time.sleep(0.06)
        _mouse_event(up)
        if index + 1 < clicks:
            time.sleep(0.08)


def _mouse_drag(x1: int, y1: int, x2: int, y2: int, button: str) -> None:
    key = str(button).lower()
    if key not in _BUTTON_FLAGS:
        raise ValueError(f"unsupported mouse button: {button!r}")
    down, up = _BUTTON_EVENTS[key]
    _move_checked(x1, y1)
    _mouse_event(down)
    steps = 16
    for index in range(1, steps + 1):
        cx = round(x1 + (x2 - x1) * index / steps)
        cy = round(y1 + (y2 - y1) * index / steps)
        user32.SetCursorPos(cx, cy)
        time.sleep(0.01)
    _mouse_event(up)


# --- keyboard ----------------------------------------------------------------
_KEYEVENTF_KEYUP = 0x0002
_KEYEVENTF_UNICODE = 0x0004
_INPUT_KEYBOARD = 1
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


_SPECIAL_VK = {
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
for _index in range(1, 13):
    _SPECIAL_VK[f"f{_index}"] = 0x6F + _index


def _vk_for_key(key: str) -> int:
    name = str(key).strip().lower()
    if not name:
        raise ValueError("empty key name")
    if name in _SPECIAL_VK:
        return _SPECIAL_VK[name]
    if len(name) == 1 and name.isascii() and name.isalnum():
        return ord(name.upper())
    raise ValueError(f"unsupported key: {key!r}")


def _key_event(vk: int, up: bool = False) -> None:
    user32.keybd_event(int(vk), 0, _KEYEVENTF_KEYUP if up else 0, 0)
    time.sleep(0.02)


def _hotkey(keys: list[str]) -> None:
    vks = [_vk_for_key(k) for k in keys]
    for vk in vks:
        _key_event(vk, up=False)
    for vk in reversed(vks):
        _key_event(vk, up=True)


def _send_unicode_char(ch: str) -> None:
    if not ch:
        return
    if ch == "\n":
        _key_event(0x0D, up=False)
        _key_event(0x0D, up=True)
        return
    if ch == "\t":
        _key_event(0x09, up=False)
        _key_event(0x09, up=True)
        return
    raw = ch.encode("utf-16-le")
    units = struct.unpack(f"<{len(raw) // 2}H", raw)
    events: list[_INPUT] = []
    for unit in units:
        for flags in (_KEYEVENTF_UNICODE, _KEYEVENTF_UNICODE | _KEYEVENTF_KEYUP):
            events.append(
                _INPUT(
                    type=_INPUT_KEYBOARD,
                    union=_INPUT_UNION(
                        ki=_KEYBDINPUT(
                            wVk=0,
                            wScan=unit,
                            dwFlags=flags,
                            time=0,
                            dwExtraInfo=0,
                        )
                    ),
                )
            )
    arr = (_INPUT * len(events))(*events)
    sent = user32.SendInput(len(events), arr, ctypes.sizeof(_INPUT))
    if sent != len(events):
        raise RuntimeError(f"SendInput sent {sent}/{len(events)} events for char {ch!r}")


def _type_text(text: str, press_enter: bool) -> None:
    for ch in text:
        _send_unicode_char(ch)
        time.sleep(0.005)
    if press_enter:
        _key_event(0x0D, up=False)
        _key_event(0x0D, up=True)


_WM_MOUSEMOVE = 0x0200
_WM_LBUTTONDOWN = 0x0201
_WM_LBUTTONUP = 0x0202
_WM_LBUTTONDBLCLK = 0x0203
_WM_RBUTTONDOWN = 0x0204
_WM_RBUTTONUP = 0x0205
_WM_RBUTTONDBLCLK = 0x0206


def _post_click_client(hwnd: int, x: int, y: int, button: str = "left", clicks: int = 1) -> None:
    """Post WM_MOUSE* messages directly to a window using its client coordinates."""
    post = user32.PostMessageW
    post.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    post.restype = wintypes.BOOL
    handle = wintypes.HWND(int(hwnd))
    lp = ((int(y) & 0xFFFF) << 16) | (int(x) & 0xFFFF)
    key = str(button).lower()
    if key == "right":
        down, up, dbl = _WM_RBUTTONDOWN, _WM_RBUTTONUP, _WM_RBUTTONDBLCLK
        flag = 0x0002
    else:
        down, up, dbl = _WM_LBUTTONDOWN, _WM_LBUTTONUP, _WM_LBUTTONDBLCLK
        flag = 0x0001
    post(handle, _WM_MOUSEMOVE, 0, lp)
    time.sleep(0.05)
    total = max(1, int(clicks))
    post(handle, down, flag, lp)
    time.sleep(0.05)
    post(handle, up, 0, lp)
    for index in range(1, total):
        time.sleep(0.08)
        post(handle, dbl if index == 1 else down, flag, lp)
        time.sleep(0.05)
        post(handle, up, 0, lp)


def _get_mouse_params() -> list[int] | None:
    """Return Windows mouse [threshold1, threshold2, acceleration] settings."""
    try:
        arr = (ctypes.c_int * 3)()
        ok = user32.SystemParametersInfoW(0x0003, 0, arr, 0)
        return [int(arr[0]), int(arr[1]), int(arr[2])] if ok else None
    except Exception:
        return None


def _set_mouse_params(values: list[int]) -> bool:
    try:
        arr = (ctypes.c_int * 3)(int(values[0]), int(values[1]), int(values[2]))
        return bool(user32.SystemParametersInfoW(0x0004, 0, arr, 0))
    except Exception:
        return False


def force_foreground(hwnd: int) -> bool:
    """Bring a window to the foreground reliably (works from an elevated process)."""
    kernel32 = ctypes.windll.kernel32
    handle = wintypes.HWND(int(hwnd))
    if not user32.IsWindow(handle):
        raise RuntimeError(f"hwnd {hwnd} is not a valid window")
    if user32.IsIconic(handle):
        user32.ShowWindow(handle, 9)  # SW_RESTORE
    current_tid = kernel32.GetCurrentThreadId()
    fg = user32.GetForegroundWindow()
    fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
    target_tid = user32.GetWindowThreadProcessId(handle, None)
    attached: list[int] = []
    for tid in {fg_tid, target_tid}:
        if tid and tid != current_tid:
            if user32.AttachThreadInput(current_tid, tid, True):
                attached.append(tid)
    try:
        user32.BringWindowToTop(handle)
        user32.SetForegroundWindow(handle)
        user32.SetFocus(handle)
    finally:
        for tid in attached:
            user32.AttachThreadInput(current_tid, tid, False)
    time.sleep(0.25)
    return int(user32.GetForegroundWindow()) == int(hwnd)


def execute_actions(actions: list[object], hwnd: int | None, focus: bool) -> list[str]:
    logs: list[str] = []
    if hwnd is not None and focus:
        ok = force_foreground(int(hwnd))
        logs.append(f"focus({hwnd})={'ok' if ok else 'FAILED'}")
        if not ok:
            raise RuntimeError(f"Could not bring window {hwnd} to the foreground")

    # Disable pointer acceleration while injecting relative moves so the game (which
    # consumes unaccelerated raw deltas) and the OS cursor stay in sync.
    saved_mouse = _get_mouse_params()
    if saved_mouse and (saved_mouse[0] != 0 or saved_mouse[1] != 0 or saved_mouse[2] != 0):
        if _set_mouse_params([0, 0, 0]):
            logs.append(f"mouse_accel_disabled (was {saved_mouse})")
    try:
        for item in actions:
            if not isinstance(item, dict):
                raise ValueError("each action must be a JSON object")
            name = str(item.get("action", "")).strip().lower()
            if name == "click":
                x, y = int(item["x"]), int(item["y"])
                button = str(item.get("button", "left"))
                clicks = int(item.get("clicks", 1))
                _mouse_click(x, y, button, clicks)
                cur = get_cursor_pos()
                logs.append(f"click({x},{y},{button},clicks={clicks}) cursor={cur}")
            elif name == "click_client":
                target = int(item.get("hwnd", hwnd) if item.get("hwnd") is not None else hwnd)
                if not target:
                    raise ValueError("click_client requires a target hwnd")
                cx, cy = int(item["x"]), int(item["y"])
                _post_click_client(
                    target,
                    cx,
                    cy,
                    str(item.get("button", "left")),
                    int(item.get("clicks", 1)),
                )
                logs.append(f"click_client(hwnd={target},x={cx},y={cy})")
            elif name == "move":
                x, y = int(item["x"]), int(item["y"])
                _move_checked(x, y)
                logs.append(f"move({x},{y})")
            elif name == "hotkey":
                keys = [str(k) for k in item.get("keys", [])]
                if not keys:
                    raise ValueError("hotkey requires non-empty 'keys'")
                _hotkey(keys)
                logs.append(f"hotkey({keys})")
            elif name == "type_text":
                text = str(item.get("text", ""))
                _type_text(text, bool(item.get("press_enter", False)))
                logs.append(f"type_text({text!r})")
            elif name == "scroll":
                amount = int(item["amount"])
                x = item.get("x")
                y = item.get("y")
                if x is not None and y is not None:
                    _move_checked(int(x), int(y))
                _mouse_event(_MOUSEEVENTF_WHEEL, 0, 0, amount * 120)
                logs.append(f"scroll({amount})")
            elif name == "drag":
                _mouse_drag(
                    int(item["x1"]),
                    int(item["y1"]),
                    int(item["x2"]),
                    int(item["y2"]),
                    str(item.get("button", "left")),
                )
                logs.append("drag()")
            elif name == "wait":
                time.sleep(max(0.0, float(item.get("seconds", 0.5))))
                logs.append(f"wait({item.get('seconds', 0.5)})")
            else:
                raise ValueError(f"unknown action: {name!r}")
    finally:
        if saved_mouse:
            _set_mouse_params(saved_mouse)
    return logs


def _write_result(path: Path, payload: dict[str, object]) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Elevated input helper for pc-control")
    parser.add_argument("--queue-dir", default=str(DEFAULT_QUEUE_DIR))
    parser.add_argument("--log", default=None)
    args = parser.parse_args(argv)
    queue_dir = Path(args.queue_dir).resolve()
    cmd_path = queue_dir / "cmd.json"
    result_path = queue_dir / "result.json"
    ready_path = queue_dir / "helper_ready.json"
    log_path = Path(args.log).resolve() if args.log else queue_dir / "helper.log"

    enable_dpi_awareness()
    queue_dir.mkdir(parents=True, exist_ok=True)

    def log(message: str) -> None:
        line = f"{time.strftime('%H:%M:%S')} {message}"
        try:
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except Exception:
            pass
        try:
            print(line, flush=True)
        except Exception:
            pass

    admin = is_admin()
    ready_path.write_text(
        json.dumps(
            {"pid": os.getpid(), "admin": admin, "ts": time.time(), "queue": str(queue_dir)},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    log(f"helper ready pid={os.getpid()} admin={admin} queue={queue_dir}")
    if not admin:
        log("WARNING: not running as administrator; UIPI may still block game input")

    last_id: str | None = None
    while True:
        try:
            cmd = None
            if cmd_path.exists():
                try:
                    cmd = json.loads(cmd_path.read_text(encoding="utf-8"))
                except Exception as exc:  # noqa: BLE001
                    log(f"read cmd failed: {type(exc).__name__}: {exc}")
                    cmd = None
                    time.sleep(0.2)
                    continue
            if not isinstance(cmd, dict):
                time.sleep(0.05)
                continue
            cmd_id = str(cmd.get("id", ""))
            if cmd_id == last_id:
                time.sleep(0.05)
                continue
            log(f"received cmd id={cmd_id} actions={cmd.get('actions')}")
            try:
                cmd_path.unlink()
            except FileNotFoundError:
                pass
            except Exception as exc:  # noqa: BLE001
                log(f"unlink cmd failed: {type(exc).__name__}: {exc}")
            actions = cmd.get("actions") or []
            if not isinstance(actions, list):
                _write_result(result_path, {"id": cmd_id, "ok": False, "error": "'actions' must be a list"})
                last_id = cmd_id
                continue
            if any(isinstance(a, dict) and str(a.get("action", "")).lower() == "quit" for a in actions):
                _write_result(
                    result_path,
                    {"id": cmd_id, "ok": True, "logs": ["bye"], "cursor": get_cursor_pos()},
                )
                log("helper exiting by request")
                return 0
            hwnd = cmd.get("hwnd")
            focus = bool(cmd.get("focus", True))
            try:
                logs = execute_actions(actions, int(hwnd) if hwnd is not None else None, focus)
                result: dict[str, object] = {
                    "id": cmd_id,
                    "ok": True,
                    "logs": logs,
                    "cursor": get_cursor_pos(),
                }
            except Exception as exc:  # noqa: BLE001 - report failures back to the caller
                result = {
                    "id": cmd_id,
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}",
                    "cursor": get_cursor_pos(),
                }
                log(f"cmd failed: {result['error']}")
            _write_result(result_path, result)
            log(f"result written id={cmd_id} ok={result.get('ok')} cursor={result.get('cursor')}")
            last_id = cmd_id
        except Exception:  # noqa: BLE001 - keep the helper alive no matter what
            log("loop error:\n" + traceback.format_exc())
            time.sleep(0.2)


if __name__ == "__main__":
    raise SystemExit(main())
