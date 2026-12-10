"""Toggle play/pause on the Douyin desktop window at a fixed interval.

Uses pure local Win32/DPI-aware window targeting and interruptible waiting
(zero VLM overhead; press F12 at any time for emergency stop).
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

# Allow running directly via `python examples/douyin_toggle.py` without editable install.
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from pc_control.controller import EmergencyStopError, FailsafeGuard, InputController
from pc_control.screen import capture_window, enable_dpi_awareness


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="定时切换抖音窗口的播放/暂停状态（支持 F12 随时急停）"
    )
    parser.add_argument(
        "--window",
        default="抖音",
        help="目标窗口标题关键字（默认: 抖音）",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=10.0,
        help="每次切换之间的等待秒数（默认: 10.0）",
    )
    parser.add_argument(
        "--cycles",
        type=int,
        default=3,
        help="来回切换轮数，每轮包含播放+暂停共 2 次点击（默认: 3）",
    )
    parser.add_argument(
        "--toggles",
        type=int,
        default=None,
        help="总点击切换次数（设置后将覆盖 --cycles，仅在每次之间等待）",
    )
    parser.add_argument(
        "--x-ratio",
        type=float,
        default=0.52,
        help="点击位置在窗口宽度上的比例（默认: 0.52，视频画面中心）",
    )
    parser.add_argument(
        "--y-ratio",
        type=float,
        default=0.48,
        help="点击位置在窗口高度上的比例（默认: 0.48，视频画面中心）",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    enable_dpi_awareness()

    with FailsafeGuard(stop_key="f12") as guard:
        ctrl = InputController(stop_event=guard.stop_event)

        try:
            _, _, win = capture_window(args.window, focus=True)
        except LookupError as exc:
            print(f"未找到目标窗口: {exc}", flush=True)
            return 1

        cx = win.left + int(win.width * args.x_ratio)
        cy = win.top + int(win.height * args.y_ratio)
        print(
            f"已锁定窗口: {win.title} ({win.width}x{win.height})，"
            f"点击坐标=({cx}, {cy})，按 F12 可随时停止",
            flush=True,
        )

        try:
            if args.toggles is not None:
                total = max(0, args.toggles)
                for idx in range(1, total + 1):
                    print(f"[第 {idx}/{total} 次] 点击切换播放/暂停...", flush=True)
                    ctrl.click(cx, cy)
                    if idx < total:
                        print(f"等待 {args.interval:g}s...", flush=True)
                        ctrl.wait(args.interval)
            else:
                cycles = max(0, args.cycles)
                for i in range(1, cycles + 1):
                    print(
                        f"[第 {i}/{cycles} 轮] 切换状态 A，等待 {args.interval:g}s...",
                        flush=True,
                    )
                    ctrl.click(cx, cy)
                    ctrl.wait(args.interval)

                    print(
                        f"[第 {i}/{cycles} 轮] 切换状态 B，等待 {args.interval:g}s...",
                        flush=True,
                    )
                    ctrl.click(cx, cy)
                    ctrl.wait(args.interval)

            print("全部完成。", flush=True)
            return 0
        except EmergencyStopError:
            print("已通过 F12 紧急停止。", flush=True)
            return 130


if __name__ == "__main__":
    raise SystemExit(main())
