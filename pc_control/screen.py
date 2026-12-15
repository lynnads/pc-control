"""DPI awareness, multi-monitor & window capture, frame diff, and coordinate mapping."""

from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, replace
import io
import sys
import time

import mss
import numpy as np
from PIL import Image


@dataclass(frozen=True)
class MonitorInfo:
    """Physical pixel bounds of a captured monitor or window region."""

    index: int
    left: int
    top: int
    width: int
    height: int


@dataclass(frozen=True)
class WindowInfo:
    """Metadata and physical pixel bounds of a desktop window."""

    hwnd: int
    title: str
    left: int
    top: int
    width: int
    height: int
    is_minimized: bool = False
    pid: int = 0

    def to_monitor_info(self) -> MonitorInfo:
        """Convert window bounds into a MonitorInfo region."""
        return MonitorInfo(
            index=-1,
            left=self.left,
            top=self.top,
            width=self.width,
            height=self.height,
        )


def parse_hwnd(value: str | int) -> int:
    """Parse a window handle given as decimal or 0x-prefixed hex string/int."""
    if isinstance(value, int):
        hwnd = value
    else:
        raw = str(value).strip().lower()
        if not raw:
            raise ValueError("Empty window handle")
        hwnd = int(raw, 16) if raw.startswith("0x") else int(raw, 10)
    if hwnd <= 0:
        raise ValueError(f"Invalid window handle: {value!r}")
    return hwnd


def enable_dpi_awareness() -> bool:
    """Enable Per-Monitor DPI awareness so capture and mouse coordinates align 1:1.

    Returns True if DPI awareness was successfully set on Windows.
    """
    if sys.platform != "win32":
        return False
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4 (Windows 10 1703+)
        res = ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        if res:
            return True
    except Exception:
        pass
    try:
        return bool(ctypes.windll.user32.SetProcessDPIAware())
    except Exception:
        return False


def _get_window_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    """Return (left, top, width, height) using DWM extended frame bounds when available."""
    if sys.platform != "win32":
        return None
    rect = wintypes.RECT()
    try:
        dwmapi = ctypes.windll.dwmapi
        # DWMWA_EXTENDED_FRAME_BOUNDS = 9
        hr = dwmapi.DwmGetWindowAttribute(
            wintypes.HWND(hwnd),
            wintypes.DWORD(9),
            ctypes.byref(rect),
            ctypes.sizeof(rect),
        )
        if hr == 0:
            w = int(rect.right - rect.left)
            h = int(rect.bottom - rect.top)
            if w > 0 and h > 0:
                return int(rect.left), int(rect.top), w, h
    except Exception:
        pass

    try:
        if ctypes.windll.user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
            w = int(rect.right - rect.left)
            h = int(rect.bottom - rect.top)
            if w > 0 and h > 0:
                return int(rect.left), int(rect.top), w, h
    except Exception:
        pass
    return None


def _is_sliver_window(win: WindowInfo) -> bool:
    """Return True for thin non-minimized helper overlays/menus (<50px wide or tall)."""
    return not win.is_minimized and (win.width < 50 or win.height < 50)


def rank_windows(windows: list[WindowInfo], title_substring: str = "") -> list[WindowInfo]:
    """Rank windows when searching by title: exact/prefix matches first, filtering tiny slivers."""
    needle = title_substring.strip().lower()
    if not needle:
        return list(windows)

    non_slivers = [w for w in windows if not _is_sliver_window(w)]
    candidates = non_slivers if non_slivers else list(windows)

    def _win_key(w: WindowInfo) -> tuple[int, int, int, int]:
        tl = w.title.strip().lower()
        if tl == needle:
            match_tier = 0
        elif tl.startswith(needle):
            match_tier = 1
        else:
            match_tier = 2
        sliver_penalty = 1 if _is_sliver_window(w) else 0
        min_penalty = 1 if w.is_minimized else 0
        area_neg = -(w.width * w.height)
        return (match_tier, sliver_penalty, min_penalty, area_neg)

    return sorted(candidates, key=_win_key)


def find_windows(title_substring: str = "", visible_only: bool = True) -> list[WindowInfo]:
    """Enumerate desktop windows matching title_substring (case-insensitive)."""
    if sys.platform != "win32":
        return []

    user32 = ctypes.windll.user32
    needle = title_substring.strip().lower()
    results: list[WindowInfo] = []

    enum_proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _callback(hwnd: int, _lparam: int) -> bool:
        handle = wintypes.HWND(hwnd)
        if visible_only and not user32.IsWindowVisible(handle):
            return True
        length = user32.GetWindowTextLengthW(handle)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(handle, buf, length + 1)
        title = buf.value.strip()
        if not title:
            return True
        if needle and needle not in title.lower():
            return True
        bounds = _get_window_rect(hwnd)
        if bounds is None:
            return True
        left, top, width, height = bounds
        if width <= 0 or height <= 0:
            return True
        is_minimized = bool(user32.IsIconic(handle)) or left <= -30000 or top <= -30000
        pid = wintypes.DWORD(0)
        try:
            user32.GetWindowThreadProcessId(handle, ctypes.byref(pid))
        except Exception:
            pass
        results.append(
            WindowInfo(
                hwnd=int(hwnd),
                title=title,
                left=left,
                top=top,
                width=width,
                height=height,
                is_minimized=is_minimized,
                pid=int(pid.value),
            )
        )
        return True

    user32.EnumWindows(enum_proc_type(_callback), 0)
    return rank_windows(results, title_substring)


def window_from_hwnd(hwnd: int) -> WindowInfo | None:
    """Build WindowInfo for a specific top-level window handle, or None if invalid."""
    if sys.platform != "win32":
        return None
    user32 = ctypes.windll.user32
    handle = wintypes.HWND(int(hwnd))
    if not user32.IsWindow(handle):
        return None
    length = user32.GetWindowTextLengthW(handle)
    buf = ctypes.create_unicode_buffer(max(1, length + 1))
    user32.GetWindowTextW(handle, buf, len(buf))
    title = buf.value.strip()
    bounds = _get_window_rect(int(hwnd))
    if bounds is None:
        return None
    left, top, width, height = bounds
    if width <= 0 or height <= 0:
        return None
    pid = wintypes.DWORD(0)
    try:
        user32.GetWindowThreadProcessId(handle, ctypes.byref(pid))
    except Exception:
        pass
    is_minimized = bool(user32.IsIconic(handle)) or left <= -30000 or top <= -30000
    return WindowInfo(
        hwnd=int(hwnd),
        title=title,
        left=left,
        top=top,
        width=width,
        height=height,
        is_minimized=is_minimized,
        pid=int(pid.value),
    )


def focus_window(hwnd: int) -> bool:
    """Restore if minimized and bring the target window to the foreground."""
    if sys.platform != "win32":
        return False
    user32 = ctypes.windll.user32
    handle = wintypes.HWND(hwnd)
    try:
        was_minimized = bool(user32.IsIconic(handle))
        if was_minimized:
            # SW_RESTORE = 9
            user32.ShowWindow(handle, 9)
        ok = bool(user32.SetForegroundWindow(handle))
        time.sleep(0.35 if was_minimized else 0.15)
        return ok
    except Exception:
        return False


def capture_screen(monitor_index: int = 1) -> tuple[Image.Image, MonitorInfo]:
    """Capture the specified monitor and return a PIL RGB image plus its bounds."""
    with mss.mss() as sct:
        if monitor_index < 0 or monitor_index >= len(sct.monitors):
            raise ValueError(
                f"Invalid monitor_index {monitor_index}; available 0..{len(sct.monitors) - 1}"
            )
        raw_mon = sct.monitors[monitor_index]
        raw = sct.grab(raw_mon)
        img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
        info = MonitorInfo(
            index=monitor_index,
            left=int(raw_mon["left"]),
            top=int(raw_mon["top"]),
            width=int(raw_mon["width"]),
            height=int(raw_mon["height"]),
        )
        return img, info


def _capture_window_info(
    win: WindowInfo,
    focus: bool = True,
) -> tuple[Image.Image, MonitorInfo, WindowInfo]:
    """Focus (optionally), refresh bounds, and screen-capture a WindowInfo region."""
    if focus:
        focus_window(win.hwnd)
        # Re-read bounds in case restoring from minimized changed geometry
        updated = _get_window_rect(win.hwnd)
        if updated is not None and (updated[0] <= -30000 or updated[1] <= -30000):
            time.sleep(0.3)
            updated = _get_window_rect(win.hwnd)
        if updated is not None:
            on_screen = updated[0] > -30000 and updated[1] > -30000
            win = replace(
                win,
                left=updated[0],
                top=updated[1],
                width=updated[2],
                height=updated[3],
                is_minimized=False if on_screen else win.is_minimized,
            )
    region = {
        "left": win.left,
        "top": win.top,
        "width": win.width,
        "height": win.height,
    }
    with mss.mss() as sct:
        raw = sct.grab(region)
        img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
    return img, win.to_monitor_info(), win


def capture_window(
    title_substring: str,
    focus: bool = True,
) -> tuple[Image.Image, MonitorInfo, WindowInfo]:
    """Capture the first visible window whose title contains title_substring."""
    matches = find_windows(title_substring, visible_only=True)
    if not matches:
        raise LookupError(f"No visible window matching {title_substring!r}")
    return _capture_window_info(matches[0], focus=focus)


def capture_window_by_hwnd(
    hwnd: int,
    focus: bool = True,
) -> tuple[Image.Image, MonitorInfo, WindowInfo]:
    """Capture a specific top-level window by its HWND (stable for multi-instance windows)."""
    win = window_from_hwnd(hwnd)
    if win is None:
        raise LookupError(f"No valid window for handle: {hwnd}")
    return _capture_window_info(win, focus=focus)


def compute_frame_diff(img_a: Image.Image, img_b: Image.Image) -> float:
    """Compute normalized mean absolute grayscale difference in [0.0, 1.0]."""
    size = (160, 90)
    a = np.asarray(img_a.convert("L").resize(size, Image.Resampling.BILINEAR), dtype=np.float32)
    b = np.asarray(img_b.convert("L").resize(size, Image.Resampling.BILINEAR), dtype=np.float32)
    return float(np.mean(np.abs(a - b)) / 255.0)


def normalized_to_screen(nx: float, ny: float, monitor: MonitorInfo) -> tuple[int, int]:
    """Convert normalized [0..1000] coordinates into physical screen pixel coordinates."""
    clamped_x = max(0.0, min(1000.0, float(nx)))
    clamped_y = max(0.0, min(1000.0, float(ny)))

    max_x = monitor.left + max(0, monitor.width - 1)
    max_y = monitor.top + max(0, monitor.height - 1)

    px = monitor.left + round((clamped_x / 1000.0) * max(0, monitor.width - 1))
    py = monitor.top + round((clamped_y / 1000.0) * max(0, monitor.height - 1))

    return max(monitor.left, min(max_x, px)), max(monitor.top, min(max_y, py))


def image_to_base64(
    image: Image.Image,
    fmt: str = "JPEG",
    quality: int = 85,
    max_width: int = 1920,
) -> tuple[str, float]:
    """Encode a PIL Image to base64, resizing down if wider than max_width.

    Returns (base64_string, scale_factor) where original_coord = resized_coord / scale_factor.
    """
    scale = 1.0
    target = image
    if max_width > 0 and image.width > max_width:
        scale = max_width / float(image.width)
        new_height = max(1, round(image.height * scale))
        target = image.resize((max_width, new_height), Image.Resampling.LANCZOS)

    buf = io.BytesIO()
    save_kwargs = {"quality": quality} if fmt.upper() in {"JPEG", "JPG", "WEBP"} else {}
    target.save(buf, format=fmt, **save_kwargs)
    return base64.b64encode(buf.getvalue()).decode("ascii"), scale
