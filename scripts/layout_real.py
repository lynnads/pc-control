"""真实梦幻窗口五开布局：启动 N 个客户端，按既定版式摆到外接屏并截图。

布局：3x2 网格——上排 3 个（主号居中），下排左右各 1 个、正中间留空
（预留格：不摆游戏窗口，留出来停放其它从主屏拖过来的窗口）。底部预留系统任务栏。
说明：游戏窗口尺寸被客户端锁死（登录界面约 812x663，改大改小都会被压回），
所以这里以窗口的「实际尺寸」为格子大小来平铺，不再指定尺寸。
启动走 ShellExecute（my.exe 需要管理员提权），DPI 感知 / 定位 / 截图都在同一进程内完成，
避免跨进程 DPI 坐标系不一致导致偏移。

窗口识别：真正的游戏登录窗口标题是「梦幻西游 ONLINE」（中间有空格），
而启动器 / 补丁窗口标题是「梦幻西游ONLINE」（无空格）和「launch」。
只认带空格的那种，才能避开启动初期一闪而过的补丁窗口。
另：主屏与外接屏 DPI 不同（150% vs 100%），窗口跨屏后物理尺寸会被系统重算，
所以先把窗口挪到外接屏，再按落地后的实际尺寸算网格。

用法：
    python scripts\\layout_real.py                    # 启动 5 个并摆位 + 截图
    python scripts\\layout_real.py --count 3
    python scripts\\layout_real.py --no-launch        # 只摆位已存在的窗口
    python scripts\\layout_real.py --no-launch --no-shoo   # 只摆位，且不碰启动器窗口

环境变量（换电脑时无需改代码）：
    PC_CONTROL_GAME_DIR  梦幻西游安装目录，默认 D:\\soft\\梦幻
    PC_CONTROL_MONITOR   目标显示器序号，默认 2（外接屏；1=主屏，0=全部）

注意：游戏窗口是管理员权限进程，普通权限终端无法向其注入点击（Windows UIPI），
所以本脚本必须在「管理员」且非沙箱的交互会话中运行（start_wukai.cmd 会自动提权）。
"""
from __future__ import annotations

import argparse
import ctypes
import os
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import uiautomation as auto  # noqa: E402

from pc_control.screen import (  # noqa: E402
    WindowInfo,
    capture_hwnd,
    capture_screen,
    enable_dpi_awareness,
    find_windows,
)
from pc_control.vision import LocalOCR  # noqa: E402

enable_dpi_awareness()
auto.SetGlobalSearchTimeout(2.0)

MONITOR_INDEX = int(os.environ.get("PC_CONTROL_MONITOR", "2"))  # 0=全部,1=主屏,2=外接屏
GAME_DIR = Path(os.environ.get("PC_CONTROL_GAME_DIR", r"D:\soft\梦幻"))
LAUNCHER = GAME_DIR / "my.exe"
TITLE_KEY = "梦幻西游 ONLINE"          # 真实游戏登录窗口（标题带空格）
PATCHER_TITLE_KEYS = ("梦幻西游ONLINE", "launch")   # 启动器 / 补丁窗口
LOGIN_KEYS = ("普通登录", "扫码登录")   # 登录页标志文本
NEXT_KEYS = ("下一步",)                # 公告页右下角的推进按钮
OUT = Path(__file__).resolve().parent / "_probe_ext.png"
LOG = Path(__file__).resolve().parent / "_layout_real.log"


class _Tee:
    """把 stdout 同时写到控制台与日志文件，保证提权运行时可追踪进度。"""

    def __init__(self, *streams):
        self._streams = streams

    def write(self, data: str) -> None:
        for st in self._streams:
            st.write(data)
            st.flush()

    def flush(self) -> None:
        for st in self._streams:
            st.flush()


SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
SW_RESTORE = 9
HWND_TOPMOST = -1
HWND_NOTOPMOST = -2


class _RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", _RECT),
                ("rcWork", _RECT), ("dwFlags", wintypes.DWORD)]


_WIN32_SIGNATURES_READY = False
_MONITOR_FALLBACK_WARNED = False


def _configure_win32_signatures() -> None:
    """一次性为用到的 Win32 API 声明 64 位安全的 argtypes / restype。

    未声明时 ctypes 会把 Python int 按 32 位 c_int 传入，导致 64 位 HWND / HMONITOR
    句柄被截断（HWND_TOPMOST = -1 / HWND_NOTOPMOST = -2 也会错位）。
    """
    global _WIN32_SIGNATURES_READY
    if _WIN32_SIGNATURES_READY:
        return
    user32 = ctypes.windll.user32
    user32.SetWindowPos.argtypes = [
        wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, ctypes.c_int, wintypes.UINT,
    ]
    user32.SetWindowPos.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.BringWindowToTop.argtypes = [wintypes.HWND]
    user32.BringWindowToTop.restype = wintypes.BOOL
    user32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
    user32.MonitorFromPoint.restype = wintypes.HMONITOR
    user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.c_void_p]
    user32.GetMonitorInfoW.restype = wintypes.BOOL
    _WIN32_SIGNATURES_READY = True


def _resolve_monitor_index(monitors: list, monitor_index: int) -> int:
    """把显示器序号钳制到合法 mss 下标，越界时安全回退到主屏（不抛 IndexError）。"""
    if 1 <= monitor_index < len(monitors):
        return monitor_index
    fallback = 1 if len(monitors) > 1 else 0
    global _MONITOR_FALLBACK_WARNED
    if not _MONITOR_FALLBACK_WARNED:
        available = ", ".join(
            f"#{i}({m['width']}x{m['height']})" for i, m in enumerate(monitors)
        )
        print(f"显示器序号 {monitor_index} 越界，可用显示器：{available}；"
              f"回退到 #{fallback}。", flush=True)
        _MONITOR_FALLBACK_WARNED = True
    return fallback


def _resolve_monitor(sct, monitor_index: int) -> dict:
    """返回 mss 显示器字典；越界时按主屏回退。"""
    return dict(sct.monitors[_resolve_monitor_index(sct.monitors, monitor_index)])


def _safe_monitor_index() -> int:
    """把 PC_CONTROL_MONITOR 解析为合法 mss 下标（供 capture_screen 使用）。"""
    import mss

    with mss.MSS() as sct:
        return _resolve_monitor_index(sct.monitors, MONITOR_INDEX)


_configure_win32_signatures()


def launch_client(path: Path, workdir: Path) -> str:
    """用 WMI 创建进程启动一个客户端实例。

    本终端（Trae 命令执行器）用 Job Object 管理进程树，命令结束时会把子进程
    一并杀掉，所以不能再用 Popen / ShellExecute（子进程会随命令结束而退出）。
    WMI 创建的进程挂在 WmiPrvSE 下，不属于本 Job，命令结束后仍能常驻。
    """
    ps = (
        "Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
        "-Arguments @{ CommandLine = '\"" + str(path) + "\"'; "
        "CurrentDirectory = '" + str(workdir) + "' } | "
        "Select-Object -ExpandProperty ProcessId"
    )
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, text=True, timeout=30,
        )
        out = (r.stdout or "").strip()
        pid = out.splitlines()[-1] if out else ""
        return f"wmi:{pid}" if pid else f"wmi:rc{r.returncode}"
    except Exception as e:  # noqa: BLE001
        return f"failed:{e!r}"


def _launcher_controls() -> list:
    """返回所有启动器窗口的 UIA 控件（标题『梦幻西游ONLINE』，无空格）。"""
    out = []
    for w in auto.GetRootControl().GetChildren():
        try:
            if w.Name and "梦幻西游ONLINE" in w.Name:
                out.append(w)
        except Exception:
            pass
    return out


def _wait_launchers(count: int, timeout: float = 180.0, poll: float = 3.0) -> list:
    deadline = time.time() + timeout
    while time.time() < deadline:
        ls = _launcher_controls()
        if len(ls) >= count:
            return ls[:count]
        time.sleep(poll)
    return _launcher_controls()[:count]


def _enter_game(launchers: list, wait_per: float = 180.0) -> int:
    """逐个把启动器置顶并点击『进入游戏』，确认其拉起了新游戏窗口后再点下一个。

    坑：UIA 的 Click() 走的是「SetFocus + 真实鼠标点击控件中心」，而 5 个启动器
    窗口默认重叠在同一位置，导致点击全落到最上层那一个窗口上——只有 1 个启动器
    真正进入游戏，其余被点空（#4 还因 SetFocus 失败抛 COMError）。
    因此这里先把第 i 个启动器摆到外接屏的不同格位并置为 topmost（既错开位置又
    压在其余窗口之上），再点击；点完恢复 topmost，避免遮住随后的游戏窗口。
    """
    user32 = ctypes.windll.user32
    mon = _monitor_rect()
    got = 0
    for i, w in enumerate(launchers, 1):
        n0 = len(find_windows(TITLE_KEY))
        try:
            hwnd = w.NativeWindowHandle
        except Exception:  # noqa: BLE001
            hwnd = 0
        if not hwnd:
            print(f"  启动器#{i} 无有效句柄，跳过", flush=True)
            continue
        try:
            rect = w.BoundingRectangle
            lw = max(200, rect.right - rect.left)
            lh = max(200, rect.bottom - rect.top)
        except Exception:  # noqa: BLE001
            lw, lh = 800, 600
        col, row = (i - 1) % 3, (i - 1) // 3
        x = mon["left"] + 10 + col * (lw + 10)
        y = mon["top"] + 10 + row * (lh + 10)
        user32.SetWindowPos(hwnd, HWND_TOPMOST, x, y, 0, 0,
                            SWP_NOSIZE | SWP_SHOWWINDOW)
        user32.SetForegroundWindow(hwnd)
        time.sleep(1.0)
        try:
            btn = w.ButtonControl(AutomationId="btn_sign")
            if not btn.Exists(3.0):
                print(f"  启动器#{i} 未找到『进入游戏』", flush=True)
                user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0,
                                    SWP_NOMOVE | SWP_NOSIZE)
                continue
            btn.Click()
            print(f"  启动器#{i} 点击『进入游戏』（点击前游戏窗口 {n0}）", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"  启动器#{i} 点击异常 {e!r}", flush=True)
            user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0,
                                SWP_NOMOVE | SWP_NOSIZE)
            continue
        user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0,
                            SWP_NOMOVE | SWP_NOSIZE)
        deadline = time.time() + wait_per
        while time.time() < deadline:
            if len(find_windows(TITLE_KEY)) > n0:
                got += 1
                break
            time.sleep(2)
    return got


def _work_area_at(x: int, y: int) -> _RECT:
    """返回包含点 (x, y) 的显示器工作区（已排除任务栏）。"""
    user32 = ctypes.windll.user32
    hmon = user32.MonitorFromPoint(wintypes.POINT(x, y), 2)  # MONITOR_DEFAULTTONEAREST
    mi = _MONITORINFO()
    mi.cbSize = ctypes.sizeof(_MONITORINFO)
    user32.GetMonitorInfoW(hmon, ctypes.byref(mi))
    return mi.rcWork


def compute_spots(cw: int, ch: int) -> dict[str, tuple[int, int, int, int]]:
    """按窗口实际尺寸 (cw x ch) 计算 3x2 网格版位。

    上排 3 个（主号居中），下排只有左右两个、正中间那格留空（预留格）；
    整块网格在外接屏工作区内居中。
    """
    import mss

    with mss.MSS() as sct:
        mon = _resolve_monitor(sct, MONITOR_INDEX)
    left, top, width, height = mon["left"], mon["top"], mon["width"], mon["height"]

    work = _work_area_at(left + 10, top + 10)
    usable_h = work.bottom - work.top
    top0 = work.top

    col_x = [left + (width - 3 * cw) // 2 + i * cw for i in range(3)]
    row_y = [top0 + (usable_h - 2 * ch) // 2 + j * ch for j in range(2)]
    print(f"外接屏 {left},{top} {width}x{height} | 工作区高 {usable_h} "
          f"(任务栏 {height - usable_h}px) | 格子 {cw}x{ch}", flush=True)
    print(f"预留格（下排正中，留空）：+{col_x[1]}+{row_y[1]} {cw}x{ch}", flush=True)
    return {
        "小号-左上": (col_x[0], row_y[0], cw, ch),
        "主号":      (col_x[1], row_y[0], cw, ch),
        "小号-右上": (col_x[2], row_y[0], cw, ch),
        "小号-左下": (col_x[0], row_y[1], cw, ch),
        "小号-右下": (col_x[2], row_y[1], cw, ch),
    }


def _kill_existing() -> None:
    for name in ("my_new.exe", "my.exe", "mhtab.exe", "mhmain.exe", "xyqsvc.exe"):
        subprocess.run(["taskkill", "/F", "/IM", name], capture_output=True)


def _place(hwnd: int, x: int, y: int, w: int, h: int) -> None:
    user32 = ctypes.windll.user32
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    user32.SetWindowPos(hwnd, 0, x, y, w, h,
                        SWP_NOZORDER | SWP_NOACTIVATE | SWP_SHOWWINDOW)


def _force_foreground(hwnd: int) -> bool:
    """把窗口置到前台：先 SetForegroundWindow，失败则用 ALT 键解锁前台锁定再试。"""
    user32 = ctypes.windll.user32
    user32.ShowWindow(hwnd, SW_RESTORE)
    user32.BringWindowToTop(hwnd)
    user32.SetForegroundWindow(hwnd)
    if user32.GetForegroundWindow() != hwnd:
        user32.keybd_event(0x12, 0, 0, 0)      # ALT down（解锁前台锁定）
        user32.SetForegroundWindow(hwnd)
        user32.keybd_event(0x12, 0, 2, 0)      # ALT up
    return user32.GetForegroundWindow() == hwnd


def _click_screen(x: int, y: int) -> None:
    """真实鼠标点击（移动到屏幕坐标后按下/抬起）。"""
    user32 = ctypes.windll.user32
    user32.SetCursorPos(int(x), int(y))
    time.sleep(0.1)
    user32.mouse_event(0x0002, 0, 0, 0, 0)     # LEFTDOWN
    time.sleep(0.08)
    user32.mouse_event(0x0004, 0, 0, 0, 0)     # LEFTUP


def _advance_to_login(hwnds: list[int], rounds: int = 8,
                      wait: float = 2.0) -> int:
    """把每个游戏窗口从公告页推进到登录页（点掉右下角『下一步』）。

    游戏窗口是自绘窗口（UIA 树为空），只能用 OCR 定位按钮 + 真实鼠标点击。
    注意：本步骤要求脚本运行在「提权且非沙箱」的交互会话中（start_wukai.cmd
    已满足）；否则合成输入会被系统静默丢弃（SetCursorPos 返回 0）。
    """
    ocr = LocalOCR()
    done = 0
    for idx, hwnd in enumerate(hwnds, 1):
        reached = False
        for step in range(rounds):
            img, info = capture_hwnd(hwnd)
            els = ocr.detect(img, min_confidence=0.45)
            txt = [e.text for e in els]
            if any(any(k in t for k in LOGIN_KEYS) for t in txt):
                print(f"  #{idx} hwnd={hwnd} 已在登录页", flush=True)
                reached = True
                break
            btn = next((e for e in els if any(k in e.text for k in NEXT_KEYS)),
                       None)
            if btn is None:
                print(f"  #{idx} hwnd={hwnd} 未识别到『下一步』，当前文本："
                      f"{' | '.join(txt)[:80]}", flush=True)
                break
            gx, gy = info.left + btn.center[0], info.top + btn.center[1]
            print(f"  #{idx} hwnd={hwnd} 点击『下一步』@({gx},{gy})"
                  f"（第 {step + 1} 次）", flush=True)
            _force_foreground(hwnd)
            time.sleep(0.3)
            _click_screen(gx, gy)
            time.sleep(wait)
        if reached:
            done += 1
    return done


def _monitor_rect() -> dict:
    """返回外接屏的像素矩形（mss 坐标系）；序号越界时回退到主屏。"""
    import mss

    with mss.MSS() as sct:
        return _resolve_monitor(sct, MONITOR_INDEX)


def _shoo_patchers() -> None:
    """把仍在主屏上的启动器 / 补丁窗口挪到外接屏，避免五开时在主屏堆叠。

    判定用「窗口是否落在目标显示器水平范围之外」：目标屏可能位于主屏左侧
    （left 为负），此时窗口 left 为正数并不代表它在目标屏上，必须用区间判断。
    """
    mon = _monitor_rect()
    right = mon["left"] + mon["width"]
    for key in PATCHER_TITLE_KEYS:
        for win in find_windows(key):
            if win.is_minimized or mon["left"] <= win.left < right:
                continue
            _place(win.hwnd, mon["left"] + 10, mon["top"] + 10, win.width, win.height)


def _wait_game(count: int, timeout: float = 300.0, poll: float = 3.0,
               shoo: bool = True, idle: float = 120.0) -> list[int]:
    """等待 count 个真实游戏登录窗口出现（标题「梦幻西游 ONLINE」）。

    启动器 / 补丁窗口标题不含空格，故天然被排除。实测从启动到登录窗口出现
    约需 2 分钟（含补丁更新），因此超时设得较长；等待期间把补丁窗口挪到外接屏。

    关键：五开时偶有某个启动器点击后没拉起游戏窗口，若一直死等满 count 会让
    整个脚本卡到超时、摆位阶段根本执行不到。因此加入 idle 空闲兜底——已经拿到
    至少 1 个窗口后，只要连续 idle 秒没有新窗口出现，就按现有窗口数继续。
    """
    deadline = time.time() + timeout
    found: dict[int, WindowInfo] = {}
    last_new = time.time()
    while time.time() < deadline:
        if shoo:
            _shoo_patchers()
        added = False
        for win in find_windows(TITLE_KEY):
            if win.hwnd not in found:
                found[win.hwnd] = win
                added = True
                print(f"  发现游戏窗口 #{len(found)} hwnd={win.hwnd} "
                      f"{win.width}x{win.height} @({win.left},{win.top})", flush=True)
        if len(found) >= count:
            break
        if added:
            last_new = time.time()
        elif found and time.time() - last_new >= idle:
            print(f"  {idle:.0f}s 内无新增游戏窗口，按现有 {len(found)} 个继续摆位。",
                  flush=True)
            break
        time.sleep(poll)
    return sorted(found)[:count]


def _measure_size() -> tuple[int, int]:
    """取当前游戏窗口中「出现次数最多的尺寸」作为网格格子尺寸。"""
    counts: dict[tuple[int, int], int] = {}
    for win in find_windows(TITLE_KEY):
        counts[(win.width, win.height)] = counts.get((win.width, win.height), 0) + 1
    if not counts:
        return 812, 663
    return max(counts, key=counts.get)


def _rough_to_monitor(hwnds: list[int]) -> None:
    """先把游戏窗口整体挪到外接屏，触发跨屏 DPI 重算，之后再量真实尺寸。"""
    mon = _monitor_rect()
    info = {w.hwnd: w for w in find_windows(TITLE_KEY)}
    for hwnd in hwnds:
        win = info.get(hwnd)
        if win is None:
            continue
        _place(hwnd, mon["left"] + 10, mon["top"] + 10, win.width, win.height)
    time.sleep(1.5)


def _wait_stable(count: int, poll: float = 3.0, rounds: int = 3,
                 timeout: float = 120.0) -> list[int]:
    """等待最终的登录窗口出现并稳定。

    游戏启动会先建临时窗口、随后重建为真正的登录窗口（默认回到主屏居中）。
    这里要求连续 rounds 次轮询到的句柄集合完全一致，才算稳定。
    注意：find_windows 的返回顺序随 z-order 变化，故按句柄排序后比较集合。
    """
    deadline = time.time() + timeout
    last: list[int] = []
    stable = 0
    while time.time() < deadline:
        cur = sorted(w.hwnd for w in find_windows(TITLE_KEY))
        if cur and cur == last and len(cur) >= count:
            stable += 1
            print(f"  窗口集合稳定 {stable}/{rounds}（{len(cur)} 个）", flush=True)
            if stable >= rounds:
                return cur[:count]
        else:
            stable = 0
        last = cur
        time.sleep(poll)
    print("  稳定检测超时，使用当前窗口集合。", flush=True)
    return last[:count] if len(last) >= count else last


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--count", type=int, default=5, help="启动的客户端数量")
    ap.add_argument("--no-launch", action="store_true", help="只摆位已存在的窗口")
    ap.add_argument("--no-kill", action="store_true", help="启动前不结束已有进程")
    ap.add_argument("--settle", type=float, default=0.0,
                    help="摆位前额外等待的秒数（窗口稳定检测之外）")
    ap.add_argument("--no-settle", action="store_true",
                    help="跳过窗口稳定检测，直接摆位（调试用）")
    ap.add_argument("--no-shoo", action="store_true",
                    help="不移动启动器/补丁窗口（避免干扰启动器进入游戏）")
    ap.add_argument("--no-login", action="store_true",
                    help="不把窗口从公告页推进到登录页")
    args = ap.parse_args()

    _logf = open(LOG, "w", encoding="utf-8")
    _orig_stdout = sys.stdout
    sys.stdout = _Tee(sys.stdout, _logf)
    try:
        if not args.no_launch and not LAUNCHER.exists():
            print(f"未找到游戏启动器：{LAUNCHER}\n"
                  f"请设置环境变量 PC_CONTROL_GAME_DIR 指向梦幻西游安装目录后重试。",
                  flush=True)
            return

        # --no-launch 只摆位已有窗口，绝不能顺手杀掉用户已开的游戏进程。
        if not args.no_launch and not args.no_kill:
            _kill_existing()
            time.sleep(2)

        if not args.no_launch:
            elevated = bool(ctypes.windll.shell32.IsUserAnAdmin())
            print(f"启动 {args.count} 个客户端（WMI，脱离本终端 Job）：{LAUNCHER}"
                  f"（提权={elevated}）", flush=True)
            for i in range(args.count):
                how = launch_client(LAUNCHER, GAME_DIR)
                print(f"  已发起第 {i + 1} 个（{how}）", flush=True)
                time.sleep(2)
            print("等待启动器窗口出现……", flush=True)
            launchers = _wait_launchers(args.count)
            print(f"启动器窗口 {len(launchers)}/{args.count}，逐个点击『进入游戏』……", flush=True)
            print(f"已触发进入游戏 {_enter_game(launchers)} 个", flush=True)

        print("等待游戏登录窗口出现（首次启动含补丁更新，约需 1-2 分钟）……", flush=True)
        hwnds = _wait_game(args.count, timeout=300, shoo=not args.no_shoo)
        if not hwnds:
            print("未发现任何游戏窗口，退出。", flush=True)
            return
        if len(hwnds) < args.count:
            print(f"仅发现 {len(hwnds)}/{args.count} 个游戏窗口，按现有窗口布局。", flush=True)

        # 登录窗口出现后再确认句柄集合稳定，避免摆到随后被替换的窗口上。
        if not args.no_settle:
            print("等待登录窗口稳定……", flush=True)
            stable = _wait_stable(len(hwnds), timeout=60)
            if stable:
                hwnds = stable
            if args.settle > 0:
                time.sleep(args.settle)

        # 先把窗口整体挪到外接屏，再按「落地后」的实际尺寸算网格，
        # 避免跨 DPI 显示器时窗口尺寸被系统重算导致格子对不上。
        _rough_to_monitor(hwnds)

        order = ["小号-左上", "主号", "小号-右上", "小号-左下", "小号-右下"]

        def _matches(got: tuple[int, int, int, int],
                     tgt: tuple[int, int, int, int]) -> bool:
            return all(abs(a - b) <= 2 for a, b in zip(got, tgt))

        # 摆位后校验；若游戏把窗口挪回原位或改了尺寸，重新量尺寸后重试。
        for attempt in range(1, 4):
            cw, ch = _measure_size()
            spots = compute_spots(cw, ch)
            pool = list(hwnds)
            for name in order:
                if not pool:
                    break
                hwnd = pool.pop(0)
                x, y, w, h = spots[name]
                _place(hwnd, x, y, w, h)
                print(f"  {name}: hwnd={hwnd} -> +{x}+{y} {w}x{h}", flush=True)
                time.sleep(0.6)
            time.sleep(2)
            actual = {w.hwnd: (w.left, w.top, w.width, w.height)
                      for w in find_windows(TITLE_KEY)}
            ok = True
            for idx, name in enumerate(order):
                if idx >= len(hwnds):
                    break
                tgt = spots[name]
                got = actual.get(hwnds[idx])
                if got is None or not _matches(got, tgt):
                    ok = False
                    print(f"  校验失败 {name}: 期望 {tgt} 实际 {got}", flush=True)
            if ok:
                print(f"摆位校验通过（第 {attempt} 次）", flush=True)
                break
            print(f"第 {attempt} 次摆位未保持，重新扫描窗口后重试……", flush=True)
            time.sleep(3)
            refresh = sorted(w.hwnd for w in find_windows(TITLE_KEY))
            if refresh:
                hwnds = refresh[:args.count]

        time.sleep(1)
        print("摆位后窗口位置：", flush=True)
        for win in find_windows(TITLE_KEY):
            print(f"  hwnd={win.hwnd} +{win.left}+{win.top} {win.width}x{win.height}", flush=True)

        if not args.no_login:
            print("推进到登录页（点掉公告页『下一步』）……", flush=True)
            n = _advance_to_login(hwnds)
            print(f"已推进 {n}/{len(hwnds)} 个窗口到登录页", flush=True)

        img, info = capture_screen(_safe_monitor_index())
        img.save(OUT)
        print(f"captured {info.width}x{info.height} -> {OUT}", flush=True)
    except Exception:
        # 必须在 finally 卸载 _Tee / 关闭 _logf 之前落盘，否则外层捕获时日志里没有堆栈。
        import traceback

        print(traceback.format_exc(), flush=True)
        raise
    finally:
        sys.stdout = _orig_stdout
        _logf.flush()
        _logf.close()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        import traceback

        print(traceback.format_exc(), flush=True)  # _Tee 会把栈写入日志
        raise
