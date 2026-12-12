"""五开实战脚本（scripts/）离线单元测试。

全程 Mock 掉 mss / find_windows / _place / _kill_existing 等外部依赖，
不触发真实桌面、显示器或进程操作。
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for _p in (str(ROOT), str(SCRIPTS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import layout_real as L  # noqa: E402
import snap_slot as S  # noqa: E402

from pc_control.screen import WindowInfo  # noqa: E402


class _Stop(Exception):
    """用于跳出 snap_slot.main() 的无限监视循环。"""


def _win(hwnd: int, left: int, top: int, w: int, h: int, title: str = "补丁") -> WindowInfo:
    return WindowInfo(hwnd=hwnd, title=title, left=left, top=top, width=w, height=h)


# --------------------------------------------------------------------------- #
# layout_real.py
# --------------------------------------------------------------------------- #

def test_layout_real_declares_64bit_win32_signatures() -> None:
    assert L._WIN32_SIGNATURES_READY is True
    user32 = ctypes.windll.user32
    assert user32.SetWindowPos.argtypes is not None
    assert user32.SetWindowPos.restype is wintypes.BOOL
    assert user32.SetForegroundWindow.argtypes == [wintypes.HWND]
    assert user32.GetForegroundWindow.restype is wintypes.HWND
    assert user32.MonitorFromPoint.restype is wintypes.HMONITOR


def test_resolve_monitor_index_falls_back_to_primary() -> None:
    primary = {"left": 0, "top": 0, "width": 1920, "height": 1080}
    right = {"left": 1920, "top": 0, "width": 1920, "height": 1080}
    left = {"left": -1920, "top": 0, "width": 1920, "height": 1080}

    # PC_CONTROL_MONITOR=9 但只有一块屏 → 回退到虚拟屏 #0，不抛 IndexError
    assert L._resolve_monitor_index([primary], 9) == 0

    dual = [primary, right]
    assert L._resolve_monitor_index(dual, 9) == 1
    assert L._resolve_monitor_index(dual, 1) == 1

    triple = [primary, left, right]
    assert L._resolve_monitor_index(triple, 2) == 2
    assert L._resolve_monitor_index(triple, 9) == 1


def test_resolve_monitor_returns_dict_without_index_error() -> None:
    class _Sct:
        monitors = [{"left": 0, "top": 0, "width": 1920, "height": 1080}]

    mon = L._resolve_monitor(_Sct(), 9)
    assert mon == {"left": 0, "top": 0, "width": 1920, "height": 1080}
    assert mon is not _Sct.monitors[0]


def test_monitor_rect_out_of_range_does_not_raise(monkeypatch) -> None:
    class _Sct:
        monitors = [{"left": 0, "top": 0, "width": 1920, "height": 1080}]

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    fake_mss = type(sys)("mss")
    fake_mss.MSS = lambda: _Sct()
    monkeypatch.setitem(sys.modules, "mss", fake_mss)
    assert L._monitor_rect()["width"] == 1920


def test_shoo_patchers_moves_launcher_from_left_secondary(monkeypatch) -> None:
    """外接屏在主屏左侧（left=-1920）时，主屏的启动器仍应被识别并挪走。"""
    mon = {"left": -1920, "top": 0, "width": 1920, "height": 1080}
    monkeypatch.setattr(L, "_monitor_rect", lambda: mon)
    launcher = _win(100, left=100, top=50, w=800, h=600)
    monkeypatch.setattr(
        L, "find_windows",
        lambda key: [launcher] if key == L.PATCHER_TITLE_KEYS[0] else [],
    )
    placed: list[tuple[int, int, int, int, int]] = []
    monkeypatch.setattr(L, "_place", lambda *a: placed.append(a))

    L._shoo_patchers()

    assert placed == [(100, -1910, 10, 800, 600)]


def test_shoo_patchers_keeps_launcher_already_on_target(monkeypatch) -> None:
    mon = {"left": -1920, "top": 0, "width": 1920, "height": 1080}
    monkeypatch.setattr(L, "_monitor_rect", lambda: mon)
    inside = _win(101, left=-1900, top=50, w=800, h=600)
    monkeypatch.setattr(L, "find_windows", lambda key: [inside])
    placed: list[tuple] = []
    monkeypatch.setattr(L, "_place", lambda *a: placed.append(a))

    L._shoo_patchers()

    assert placed == []


def test_main_no_launch_does_not_kill_existing(monkeypatch, tmp_path) -> None:
    killed: list[bool] = []
    monkeypatch.setattr(L, "_kill_existing", lambda: killed.append(True))
    monkeypatch.setattr(L, "_wait_game", lambda *a, **k: [])
    monkeypatch.setattr(L, "LOG", tmp_path / "_layout_real.log")
    monkeypatch.setattr(sys, "argv", ["layout_real.py", "--no-launch"])

    L.main()

    assert killed == []


def test_main_restores_stdout_and_closes_log_on_error(monkeypatch, tmp_path) -> None:
    log = tmp_path / "_layout_real.log"

    def _boom(*_a, **_k):
        raise RuntimeError("boom")

    monkeypatch.setattr(L, "_wait_game", _boom)
    monkeypatch.setattr(L, "LOG", log)
    monkeypatch.setattr(sys, "argv", ["layout_real.py", "--no-launch"])

    before = sys.stdout
    with pytest.raises(RuntimeError):
        L.main()

    assert sys.stdout is before          # try/finally 已恢复 stdout
    content = log.read_text(encoding="utf-8")
    assert "等待游戏登录窗口出现" in content
    assert "RuntimeError: boom" in content  # except 在 _Tee 卸载前已把堆栈写入日志


# --------------------------------------------------------------------------- #
# snap_slot.py
# --------------------------------------------------------------------------- #

def test_snap_slot_declares_64bit_win32_signatures() -> None:
    user32 = ctypes.windll.user32
    for name in ("GetWindowRect", "IsWindowVisible", "IsIconic", "IsZoomed"):
        assert getattr(user32, name).argtypes, name
        assert getattr(user32, name).restype is wintypes.BOOL
    assert S.kernel32.GetConsoleWindow.restype is wintypes.HWND
    assert S._get_window_long.argtypes == [wintypes.HWND, ctypes.c_int]
    assert S._get_window_long.restype in (ctypes.c_ssize_t, ctypes.c_long)


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        ((0, 0, 10, 10), (5, 5, 10, 10), 25),
        ((0, 0, 10, 10), (0, 0, 10, 10), 100),
        ((0, 0, 10, 10), (20, 20, 10, 10), 0),
        ((0, 0, 10, 10), (10, 0, 5, 10), 0),   # 仅边界相接不算重叠
    ],
)
def test_overlap(a, b, expected) -> None:
    assert S._overlap(a, b) == expected
    assert S._overlap(b, a) == expected


def _patch_snap_env(monkeypatch):
    """把 snap_slot.main() 的布局依赖换成固定的 400x300 预留格 (100, 500)。"""
    monkeypatch.setattr(sys, "argv", ["snap_slot.py"])
    monkeypatch.setattr(S.L, "enable_dpi_awareness", lambda: True)
    monkeypatch.setattr(S.L, "_measure_size", lambda: (400, 300))
    monkeypatch.setattr(
        S.L, "compute_spots",
        lambda cw, ch: {"主号": (100, 100, cw, ch), "小号-左下": (100, 500, cw, ch)},
    )
    monkeypatch.setattr(S, "_enum_top_windows", lambda: [(777, "记事本")])

    clock = {"t": 0.0}

    def _fake_time() -> float:
        clock["t"] += 5.0
        return clock["t"]

    monkeypatch.setattr(S.time, "time", _fake_time)


def test_shadow_deviation_does_not_repeat_snap(monkeypatch, capsys) -> None:
    """吸附后残留 8px 阴影偏差时，不应在后续轮询里反复重排。"""
    _patch_snap_env(monkeypatch)
    state = {"rect": (100, 500, 408, 308)}
    monkeypatch.setattr(S, "_get_rect", lambda hwnd: state["rect"])

    placed: list[tuple] = []

    def _fake_place(hwnd, x, y, w, h) -> None:
        placed.append((hwnd, x, y, w, h))
        state["rect"] = (x, y, w + 8, h + 8)   # 阴影：宽高比目标多 8px

    monkeypatch.setattr(S.L, "_place", _fake_place)

    ticks = {"n": 0}

    def _fake_sleep(_interval: float) -> None:
        ticks["n"] += 1
        if ticks["n"] >= 4:
            raise _Stop

    monkeypatch.setattr(S.time, "sleep", _fake_sleep)

    with pytest.raises(_Stop):
        S.main()

    assert placed == [(777, 100, 500, 400, 300)]
    assert capsys.readouterr().out.count("吸附 '") == 1


def test_dragging_out_and_back_snaps_again(monkeypatch, capsys) -> None:
    _patch_snap_env(monkeypatch)
    state = {"rect": (100, 500, 408, 308)}
    monkeypatch.setattr(S, "_get_rect", lambda hwnd: state["rect"])

    placed: list[tuple] = []

    def _fake_place(hwnd, x, y, w, h) -> None:
        placed.append((hwnd, x, y, w, h))
        state["rect"] = (x, y, w + 8, h + 8)

    monkeypatch.setattr(S.L, "_place", _fake_place)

    ticks = {"n": 0}

    def _fake_sleep(_interval: float) -> None:
        ticks["n"] += 1
        if ticks["n"] == 1:
            state["rect"] = (0, 0, 400, 300)       # 用户把窗口拖离预留格
        elif ticks["n"] == 2:
            state["rect"] = (100, 500, 408, 308)   # 又拖回预留格
        elif ticks["n"] >= 5:
            raise _Stop

    monkeypatch.setattr(S.time, "sleep", _fake_sleep)

    with pytest.raises(_Stop):
        S.main()

    assert len(placed) == 2                      # 拖回后重新吸附一次
    assert capsys.readouterr().out.count("吸附 '") == 2
