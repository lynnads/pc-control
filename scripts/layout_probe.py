"""外接屏五开布局探测：主号占满中间整列，四个小号两两叠在左右两侧。

底部预留出系统任务栏（工作区）高度，让任务栏保持可见。
在同一进程内做 DPI 感知、摆窗与截图，避免跨进程 DPI 坐标系不一致。
"""
import ctypes
import os
import sys
import tkinter as tk
from ctypes import wintypes
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pc_control.screen import enable_dpi_awareness, capture_screen  # noqa: E402

enable_dpi_awareness()

import mss  # noqa: E402

MONITOR_INDEX = int(os.environ.get("PC_CONTROL_MONITOR", "2"))  # 0=全部,1=主屏,2=外接屏
SIDE_W_RATIO = 0.28    # 左右两侧小号列宽度占屏宽（主号 = 中间余下）
OUT = Path(__file__).resolve().parent / "_probe_ext.png"

PAD_X, PAD_Y = 12, 40  # 预留标题栏/边框占位


class _RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", _RECT),
                ("rcWork", _RECT), ("dwFlags", wintypes.DWORD)]


def _resolve_monitor_index(monitors: list, monitor_index: int) -> int:
    """把显示器序号钳制到合法 mss 下标，越界时安全回退到主屏（不抛 IndexError）。"""
    if 1 <= monitor_index < len(monitors):
        return monitor_index
    fallback = 1 if len(monitors) > 1 else 0
    available = ", ".join(
        f"#{i}({m['width']}x{m['height']})" for i, m in enumerate(monitors)
    )
    print(f"显示器序号 {monitor_index} 越界，可用显示器：{available}；回退到 #{fallback}。",
          flush=True)
    return fallback


def _work_area_at(x: int, y: int) -> tuple[_RECT, _RECT]:
    """返回包含点 (x, y) 的显示器的 完整区域 与 工作区（排除任务栏）。"""
    user32 = ctypes.windll.user32
    hmon = user32.MonitorFromPoint(wintypes.POINT(x, y), 2)  # MONITOR_DEFAULTTONEAREST
    mi = _MONITORINFO()
    mi.cbSize = ctypes.sizeof(_MONITORINFO)
    user32.GetMonitorInfoW(hmon, ctypes.byref(mi))
    return mi.rcMonitor, mi.rcWork


def _make_window(parent: tk.Tk, title: str, text: str, x: int, y: int,
                 w: int, h: int, bg: str, fg: str, font_size: int) -> tk.Toplevel:
    win = tk.Toplevel(parent)
    win.title(title)
    win.geometry(f"{w}x{h}+{x}+{y}")
    win.configure(bg=bg)
    win.attributes("-topmost", True)
    tk.Label(win, text=text, fg=fg, bg=bg,
             font=("Microsoft YaHei", font_size, "bold")).pack(expand=True)
    return win


def main() -> None:
    with mss.MSS() as sct:
        idx = _resolve_monitor_index(sct.monitors, MONITOR_INDEX)
        mon = sct.monitors[idx]
    left, top, width, height = mon["left"], mon["top"], mon["width"], mon["height"]

    mon_rect, work_rect = _work_area_at(left + 10, top + 10)
    usable_h = work_rect.bottom - work_rect.top   # 扣掉底部任务栏
    print(f"外接屏 {left},{top} {width}x{height} | 工作区高 {usable_h} "
          f"(任务栏 {height - usable_h}px)", flush=True)

    cw = round(width * SIDE_W_RATIO)   # 侧边小号宽度
    ch = usable_h // 2                 # 每侧上下各占工作区半高

    lx = left
    rx = left + width - cw
    by = top + usable_h - ch

    spots = {
        "小号-左上": (lx, top, cw, ch),
        "小号-左下": (lx, by, cw, ch),
        "小号-右上": (rx, top, cw, ch),
        "小号-右下": (rx, by, cw, ch),
        "主号":      (left + cw, top, width - 2 * cw, usable_h),
    }

    for name, (x, y, w, h) in spots.items():
        print(f"  {name}: +{x}+{y}  {w}x{h}", flush=True)

    root = tk.Tk()
    root.withdraw()

    # 先摆四个小号
    for name in ("小号-左上", "小号-左下", "小号-右上", "小号-右下"):
        x, y, w, h = spots[name]
        _make_window(root, f"窗口 {name}", f"【{name}】\n{x},{y}",
                     x, y, w - PAD_X, h - PAD_Y, "#16311f", "#8fe", 22)

    # 后摆主号（最后创建 → 位于最上层）
    x, y, w, h = spots["主号"]
    _make_window(root, "窗口 主号", f"【主号】居中整列\n{x},{y}",
                 x, y, w - PAD_X, h - PAD_Y, "#221b33", "#b8f", 44)

    def shot() -> None:
        img, info = capture_screen(idx)
        img.save(OUT)
        print(f"captured {info.width}x{info.height} -> {OUT}", flush=True)

    root.after(2500, shot)
    root.mainloop()


if __name__ == "__main__":
    main()
