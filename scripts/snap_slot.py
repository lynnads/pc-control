"""预留格自动吸附：把被拖进「下排正中预留格」的窗口自动对齐、缩放铺满该格。

配合 layout_real.py 的 3x2 布局：
    上排：小号-左上 / 主号 / 小号-右上
    下排：小号-左下 / [预留格] / 小号-右下
预留格空着，任何被拖进这一格（覆盖该格 ≥50%）的窗口都会被吸附到该格尺寸。

用法：
    python scripts\\snap_slot.py              # 常驻监视，Ctrl+C 退出
    python scripts\\snap_slot.py --dry-run    # 只报告，不移动窗口
"""
from __future__ import annotations

import argparse
import ctypes
import sys
import time
from ctypes import wintypes
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import layout_real as L  # noqa: E402  复用布局/几何/放置逻辑（导入即启用 DPI 感知）

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
TOL = 4                      # 判定「已对齐」的像素容差
PATCHER_TITLES = ("梦幻西游ONLINE",)   # 启动器/补丁窗口，不参与吸附

SKIP_CLASSES = {
    "Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd",
    "TaskListThumbnailWnd", "Windows.UI.Core.CoreWindow", "MultitaskingViewFrame",
    "ForegroundStaging", "XamlExplorerHostIslandWindow", "SysShadow",
    "IME", "MSCTFIME UI",
}
SKIP_TITLES = {"Program Manager", "Default IME", "MSCTFIME UI"}


def _enum_top_windows() -> list[tuple[int, str]]:
    """枚举可见、有标题、非工具窗口的顶层窗口 (hwnd, title)。"""
    out: list[tuple[int, str]] = []
    self_hwnd = kernel32.GetConsoleWindow()

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _cb(hwnd: int, _lp: int) -> bool:
        if hwnd == self_hwnd:
            return True
        if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd) or user32.IsZoomed(hwnd):
            return True
        if user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE) & WS_EX_TOOLWINDOW:
            return True
        n = user32.GetWindowTextLengthW(hwnd)
        if n <= 0:
            return True
        tbuf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, tbuf, n + 1)
        title = tbuf.value.strip()
        if not title or title in SKIP_TITLES:
            return True
        cbuf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, cbuf, 256)
        if cbuf.value in SKIP_CLASSES:
            return True
        out.append((int(hwnd), title))
        return True

    user32.EnumWindows(_cb, 0)
    return out


def _get_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    r = wintypes.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(r)):
        return None
    return (r.left, r.top, r.right - r.left, r.bottom - r.top)


def _overlap(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> int:
    ox = max(0, min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0]))
    oy = max(0, min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1]))
    return ox * oy


def main() -> None:
    ap = argparse.ArgumentParser(description="把拖进预留格的窗口吸附到该格")
    ap.add_argument("--dry-run", action="store_true", help="只报告命中的窗口，不移动")
    ap.add_argument("--interval", type=float, default=0.4, help="轮询间隔秒（默认 0.4）")
    args = ap.parse_args()

    L.enable_dpi_awareness()
    cw, ch = L._measure_size()
    spots = L.compute_spots(cw, ch)
    cx, cy = spots["主号"][0], spots["小号-左下"][1]
    cell = (cx, cy, cw, ch)
    cell_area = float(cw * ch)
    print(f"监视预留格 +{cx}+{cy} {cw}x{ch}：窗口覆盖该格 ≥50% 即自动吸附。Ctrl+C 退出。",
          flush=True)

    cooldown: dict[int, float] = {}
    while True:
        try:
            for hwnd, title in _enum_top_windows():
                if L.TITLE_KEY in title or any(k in title for k in PATCHER_TITLES):
                    continue
                rect = _get_rect(hwnd)
                if rect is None:
                    continue
                if _overlap(rect, cell) * 2 < cell_area:
                    continue
                if all(abs(a - b) <= TOL for a, b in zip(rect, cell)):
                    continue
                now = time.time()
                if now - cooldown.get(hwnd, 0.0) < 1.0:   # 防止与顽固窗口来回拉扯刷屏
                    continue
                cooldown[hwnd] = now
                if args.dry_run:
                    print(f"[dry] {title!r} {rect} -> {cell}", flush=True)
                else:
                    L._place(hwnd, cx, cy, cw, ch)
                    print(f"吸附 {title!r} {rect} -> +{cx}+{cy} {cw}x{ch}", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"监视异常：{e!r}", flush=True)
        time.sleep(args.interval)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
