"""DPI awareness, multi-monitor & window capture, frame diff, and coordinate mapping."""

from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, replace
import io
import re
import sys
import threading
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


def _get_window_rect_raw(hwnd: int) -> tuple[int, int, int, int] | None:
    """Return the raw Win32 `GetWindowRect` (left, top, width, height).

    Unlike `_get_window_rect` this does NOT use the DWM extended frame bounds, so the
    rectangle includes the invisible resize/shadow margins that `PrintWindow` actually
    renders. Using it as the bitmap size keeps the `GetClientRect` crop offset aligned
    and removes the 7-8px transparent shadow shift seen on Win10/11.
    """
    if sys.platform != "win32":
        return None
    rect = wintypes.RECT()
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


_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200d\ufeff]+")


def _clean_window_title(text: str) -> str:
    return _ZERO_WIDTH_RE.sub("", text).strip()


def split_dynamic_window_title(title_query: str) -> tuple[str, str] | None:
    """Split '<doc/tab title> - <App Name>' into (doc_prefix, app_suffix) when applicable."""
    cleaned = _clean_window_title(title_query)
    if not cleaned:
        return None
    parts = re.split(r"\s+[-—–]\s+", cleaned)
    if len(parts) < 2:
        return None
    doc_prefix = " - ".join(parts[:-1]).strip()
    app_clean = re.sub(r"\s*\[[^\]]*\]\s*$", "", parts[-1]).strip()
    if (
        not doc_prefix
        or len(app_clean) < 3
        or app_clean.isdigit()
        or app_clean in _SYSTEM_OVERLAY_TITLES
    ):
        return None
    return doc_prefix, app_clean


def rank_app_fallback_windows(
    windows: list[WindowInfo],
    doc_prefix: str,
    app_suffix: str,
) -> list[WindowInfo]:
    """Rank app-suffix fallback windows, preferring titles matching doc_prefix."""
    filtered = [w for w in windows if _clean_window_title(w.title) not in _SYSTEM_OVERLAY_TITLES]
    base_ranked = rank_windows(filtered, app_suffix)
    prefix_full = doc_prefix.strip().lower()
    prefix_head = doc_prefix.split(" - ", 1)[0].strip().lower()

    def _prefix_tier(w: WindowInfo) -> int:
        tl = _clean_window_title(w.title).lower()
        if prefix_full and prefix_full in tl:
            return 0
        if prefix_head and prefix_head in tl:
            return 1
        return 2

    return sorted(base_ranked, key=_prefix_tier)


def find_windows(title_substring: str = "", visible_only: bool = True) -> list[WindowInfo]:
    """Enumerate desktop windows matching title_substring (case-insensitive)."""
    if sys.platform != "win32":
        return []

    user32 = ctypes.windll.user32
    needle = _clean_window_title(title_substring).lower()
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
        title = _clean_window_title(buf.value)
        if not title:
            return True
        if needle and needle not in title.lower():
            return True
        is_iconic = bool(user32.IsIconic(handle))
        bounds = _get_window_rect(hwnd)
        if bounds is None or bounds[2] <= 0 or bounds[3] <= 0:
            if not is_iconic:
                return True
            left, top, width, height = -32000, -32000, 160, 28
        else:
            left, top, width, height = bounds
        is_minimized = is_iconic or left <= -30000 or top <= -30000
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


TRANSIENT_SHELL_TITLES: frozenset[str] = frozenset(
    {
        "TaskbarExtendedUIFlyout",
        "Task Switching",
        "Windows Shell Experience Host",
        "XamlExplorerHostIslandWindow",
    }
)
_SYSTEM_OVERLAY_TITLES: frozenset[str] = (
    frozenset({"Program Manager", "Windows 输入体验", "Microsoft Text Input Application"})
    | TRANSIENT_SHELL_TITLES
)
_TRANSIENT_SHELL_CLASSES: frozenset[str] = frozenset(
    {
        "TaskListThumbnailWnd",
        "XamlExplorerHostIslandWindow",
        "MultitaskingViewFrame",
        "ForegroundStaging",
        "TopLevelWindowForOverflowXamlIsland",
    }
)
_SHELL_WINDOW_CLASSES: frozenset[str] = (
    frozenset({"Shell_TrayWnd", "Shell_SecondaryTrayWnd", "Progman", "WorkerW"})
    | _TRANSIENT_SHELL_CLASSES
)


def transient_shell_at_point(x: int, y: int) -> str | None:
    """Return the transient shell flyout title/class at (x, y) if one is under the cursor."""
    if sys.platform != "win32":
        return None
    user32 = ctypes.windll.user32
    try:
        win_from_pt = user32.WindowFromPoint
        win_from_pt.argtypes = [wintypes.POINT]
        win_from_pt.restype = wintypes.HWND
        get_ancestor = user32.GetAncestor
        get_ancestor.argtypes = [wintypes.HWND, wintypes.UINT]
        get_ancestor.restype = wintypes.HWND

        hwnd = win_from_pt(wintypes.POINT(int(x), int(y)))
        if not hwnd:
            return None
        root_hwnd = get_ancestor(hwnd, 2) or hwnd
        handle = wintypes.HWND(root_hwnd)
        cls_buf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(handle, cls_buf, 256)
        cls_name = cls_buf.value.strip()

        title = ""
        length = user32.GetWindowTextLengthW(handle)
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(handle, buf, length + 1)
            title = buf.value.strip()

        if title in TRANSIENT_SHELL_TITLES or cls_name in _TRANSIENT_SHELL_CLASSES:
            return title or cls_name
    except Exception:
        return None
    return None


def window_at_point(x: int, y: int) -> WindowInfo | None:
    """Return the top-level visible window containing physical screen point (x, y)."""
    if sys.platform != "win32":
        return None

    user32 = ctypes.windll.user32
    try:
        win_from_pt = user32.WindowFromPoint
        win_from_pt.argtypes = [wintypes.POINT]
        win_from_pt.restype = wintypes.HWND
        get_ancestor = user32.GetAncestor
        get_ancestor.argtypes = [wintypes.HWND, wintypes.UINT]
        get_ancestor.restype = wintypes.HWND

        hwnd = win_from_pt(wintypes.POINT(int(x), int(y)))
        if hwnd:
            # GA_ROOT = 2 resolves child controls to their top-level owner window.
            root_hwnd = get_ancestor(hwnd, 2) or hwnd
            handle = wintypes.HWND(root_hwnd)
            cls_buf = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(handle, cls_buf, 256)
            if cls_buf.value in _SHELL_WINDOW_CLASSES:
                return None
            if user32.IsWindowVisible(handle):
                length = user32.GetWindowTextLengthW(handle)
                if length > 0:
                    buf = ctypes.create_unicode_buffer(length + 1)
                    user32.GetWindowTextW(handle, buf, length + 1)
                    title = buf.value.strip()
                    if title in TRANSIENT_SHELL_TITLES:
                        return None
                    bounds = _get_window_rect(int(root_hwnd))
                    if title and title not in _SYSTEM_OVERLAY_TITLES and bounds is not None:
                        left, top, width, height = bounds
                        if width > 0 and height > 0:
                            is_min = bool(user32.IsIconic(handle)) or left <= -30000 or top <= -30000
                            return WindowInfo(
                                hwnd=int(root_hwnd),
                                title=title,
                                left=left,
                                top=top,
                                width=width,
                                height=height,
                                is_minimized=is_min,
                            )
    except Exception:
        pass

    for win in find_windows("", visible_only=True):
        if win.is_minimized or win.title in _SYSTEM_OVERLAY_TITLES:
            continue
        if win.left <= x < win.left + win.width and win.top <= y < win.top + win.height:
            return win
    return None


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


def foreground_window_title() -> str:
    """Return the title of the current foreground window, or '' if unavailable."""
    if sys.platform != "win32":
        return ""
    user32 = ctypes.windll.user32
    try:
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return ""
        handle = wintypes.HWND(hwnd)
        length = user32.GetWindowTextLengthW(handle)
        if length <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(handle, buf, length + 1)
        title = buf.value.strip()
        return "" if title in _SYSTEM_OVERLAY_TITLES else title
    except Exception:
        return ""


_thread_local = threading.local()


def _get_thread_mss() -> mss.base.MSSBase:
    """Return a persistent per-thread `mss` instance, rebuilding it on failure."""
    sct = getattr(_thread_local, "sct", None)
    if sct is None:
        sct = mss.mss()
        _thread_local.sct = sct
    return sct


def _grab_region(left: int, top: int, width: int, height: int) -> Image.Image:
    """Grab a physical screen region into a PIL RGB image using the thread-local mss."""
    region = {"left": int(left), "top": int(top), "width": int(width), "height": int(height)}
    try:
        raw = _get_thread_mss().grab(region)
    except Exception:
        # Rebuild the thread-local (possibly broken) mss instance and retry once.
        _thread_local.sct = mss.mss()
        raw = _thread_local.sct.grab(region)
    return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")


def capture_screen(monitor_index: int = 1) -> tuple[Image.Image, MonitorInfo]:
    """Capture the specified monitor and return a PIL RGB image plus its bounds."""
    sct = _get_thread_mss()
    if monitor_index < 0 or monitor_index >= len(sct.monitors):
        raise ValueError(
            f"Invalid monitor_index {monitor_index}; available 0..{len(sct.monitors) - 1}"
        )
    raw_mon = sct.monitors[monitor_index]
    try:
        raw = sct.grab(raw_mon)
    except Exception:
        _thread_local.sct = mss.mss()
        raw = _thread_local.sct.grab(raw_mon)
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
    img = _grab_region(region["left"], region["top"], region["width"], region["height"])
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


def get_client_rect_screen(hwnd: int) -> tuple[int, int, int, int] | None:
    """Return (left, top, width, height) of the window's inner client area in physical pixels.

    Uses Win32 GetClientRect + ClientToScreen((0, 0)). Returns None when invalid or empty.
    """
    if sys.platform != "win32":
        return None
    user32 = ctypes.windll.user32
    try:
        handle = wintypes.HWND(hwnd)
        if not user32.IsWindow(handle):
            return None
        rect = wintypes.RECT()
        if not user32.GetClientRect(handle, ctypes.byref(rect)):
            return None
        width = int(rect.right - rect.left)
        height = int(rect.bottom - rect.top)
        if width <= 0 or height <= 0:
            return None
        point = wintypes.POINT(0, 0)
        if not user32.ClientToScreen(handle, ctypes.byref(point)):
            return None
        return int(point.x), int(point.y), width, height
    except Exception:
        return None


def is_black_frame(image: Image.Image, max_mean: float = 3.0, max_std: float = 2.0) -> bool:
    """Return True if the image is nearly completely black/empty.

    Detects minimized GDI failures or crashed renders where PrintWindow returns an
    all-black bitmap.
    """
    gray = np.asarray(image.convert("L"), dtype=np.float32)
    if gray.size == 0:
        return True
    return bool(float(gray.mean()) <= max_mean and float(gray.std()) <= max_std)


_GDI_API_READY = False
# Serializes the one-time ctypes signature setup: concurrent first screenshots from the
# multi-window worker pool would otherwise race on `argtypes`/`restype` (BUG-14b).
_GDI_API_LOCK = threading.Lock()


def _configure_print_window_api() -> None:
    """Declare 64-bit-safe `argtypes`/`restype` for the Win32 GDI calls used by PrintWindow.

    Without explicit signatures ctypes defaults to 32-bit `c_int`, which silently
    truncates `HWND`/`HDC`/`HBITMAP` handles on 64-bit Windows. This runs once.
    """
    global _GDI_API_READY
    if _GDI_API_READY:
        return
    with _GDI_API_LOCK:
        if _GDI_API_READY:
            return
        user32 = ctypes.windll.user32
        gdi32 = ctypes.windll.gdi32

        user32.GetWindowDC.argtypes = [wintypes.HWND]
        user32.GetWindowDC.restype = wintypes.HDC
        user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        user32.ReleaseDC.restype = ctypes.c_int
        user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
        user32.PrintWindow.restype = wintypes.BOOL
        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        user32.GetWindowRect.restype = wintypes.BOOL

        gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
        gdi32.CreateCompatibleDC.restype = wintypes.HDC
        gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
        gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
        gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
        gdi32.SelectObject.restype = wintypes.HGDIOBJ
        gdi32.GetDIBits.argtypes = [
            wintypes.HDC,
            wintypes.HBITMAP,
            wintypes.UINT,
            wintypes.UINT,
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.UINT,
        ]
        gdi32.GetDIBits.restype = ctypes.c_int
        gdi32.DeleteDC.argtypes = [wintypes.HDC]
        gdi32.DeleteDC.restype = wintypes.BOOL
        gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        gdi32.DeleteObject.restype = wintypes.BOOL

        _GDI_API_READY = True


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", ctypes.c_long),
        ("biHeight", ctypes.c_long),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", ctypes.c_long),
        ("biYPelsPerMeter", ctypes.c_long),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


def _print_window(
    hwnd: int,
    width: int,
    height: int,
    crop_box: tuple[int, int, int, int] | None = None,
) -> Image.Image | None:
    """Render a window into a bitmap via PrintWindow(PW_RENDERFULLCONTENT); None on failure.

    This works even when the window is partially occluded, and the optional `crop_box`
    extracts the client area from the full window bitmap.
    """
    if sys.platform != "win32":
        return None
    _configure_print_window_api()
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    hwnd_dc = None
    mem_dc = None
    bitmap = None
    old_obj = None
    try:
        if width <= 0 or height <= 0:
            return None
        hwnd_dc = user32.GetWindowDC(wintypes.HWND(hwnd))
        if not hwnd_dc:
            return None
        mem_dc = gdi32.CreateCompatibleDC(hwnd_dc)
        bitmap = gdi32.CreateCompatibleBitmap(hwnd_dc, int(width), int(height))
        if not mem_dc or not bitmap:
            return None
        old_obj = gdi32.SelectObject(mem_dc, bitmap)
        # PW_RENDERFULLCONTENT = 2 (Windows 8.1+)
        if not user32.PrintWindow(wintypes.HWND(hwnd), mem_dc, 2):
            return None
        # GetDIBits requires the bitmap NOT be selected into a DC; restore the old object first.
        gdi32.SelectObject(mem_dc, old_obj)
        old_obj = None

        bmi = _BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.biWidth = int(width)
        bmi.biHeight = -int(height)  # negative -> top-down rows
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0  # BI_RGB
        buf = ctypes.create_string_buffer(int(width) * int(height) * 4)
        got = gdi32.GetDIBits(
            mem_dc, bitmap, 0, int(height), buf, ctypes.byref(bmi), 0
        )
        if got == 0:
            return None
        img = Image.frombytes("RGB", (int(width), int(height)), buf.raw, "raw", "BGRX")
        if crop_box is not None:
            img = img.crop(crop_box)
        return img
    except Exception:
        return None
    finally:
        try:
            if mem_dc and old_obj:
                gdi32.SelectObject(mem_dc, old_obj)
        except Exception:
            pass
        try:
            if bitmap:
                gdi32.DeleteObject(bitmap)
        except Exception:
            pass
        try:
            if mem_dc:
                gdi32.DeleteDC(mem_dc)
        except Exception:
            pass
        try:
            if hwnd_dc:
                user32.ReleaseDC(wintypes.HWND(hwnd), hwnd_dc)
        except Exception:
            pass


def capture_hwnd(
    hwnd: int,
    client_only: bool = True,
    focus: bool = False,
    roi: tuple[float, float, float, float] | None = None,
    prefer_background: bool = True,
) -> tuple[Image.Image, MonitorInfo]:
    """Capture a specific window by HWND without title ambiguity.

    Verifies `IsWindow(hwnd)` (raising `LookupError` if invalid), optionally focuses the
    window, prefers a background `PrintWindow(PW_RENDERFULLCONTENT)` render (falling back
    to an mss screen grab on failure or all-black frames), and finally crops the requested
    normalized `roi` while adjusting the returned `MonitorInfo` to the cropped region.
    """
    if sys.platform != "win32":
        raise LookupError(f"Invalid HWND: {hwnd}")
    user32 = ctypes.windll.user32
    try:
        valid = bool(user32.IsWindow(wintypes.HWND(hwnd)))
    except Exception:
        valid = False
    if not valid:
        raise LookupError(f"Invalid HWND: {hwnd}")

    if focus:
        focus_window(hwnd)

    win_rect = _get_window_rect(hwnd)
    raw_rect = _get_window_rect_raw(hwnd)
    client_rect = get_client_rect_screen(hwnd) if client_only else None
    bounds = client_rect or raw_rect or win_rect
    if bounds is None:
        raise LookupError(f"Invalid HWND: {hwnd}")
    left, top, width, height = bounds

    img: Image.Image | None = None
    # PrintWindow renders the full window including the invisible shadow margins, so the
    # bitmap size and the client crop offset must both be based on the raw GetWindowRect.
    print_rect = raw_rect or win_rect
    if prefer_background and print_rect is not None:
        crop_box: tuple[int, int, int, int] | None = None
        if client_only and client_rect is not None:
            off_x = client_rect[0] - print_rect[0]
            off_y = client_rect[1] - print_rect[1]
            box = (off_x, off_y, off_x + client_rect[2], off_y + client_rect[3])
            if box[0] >= 0 and box[1] >= 0 and box[2] <= print_rect[2] and box[3] <= print_rect[3]:
                crop_box = box
        img = _print_window(hwnd, print_rect[2], print_rect[3], crop_box)
        if img is not None and is_black_frame(img):
            img = None

    if img is None:
        img = _grab_region(left, top, width, height)

    if roi is not None:
        from pc_control.vision import crop_roi

        img, (off_x, off_y) = crop_roi(img, roi)
        left += off_x
        top += off_y
        width, height = img.size

    info = MonitorInfo(
        index=-1,
        left=int(left),
        top=int(top),
        width=int(img.width),
        height=int(img.height),
    )
    return img, info
