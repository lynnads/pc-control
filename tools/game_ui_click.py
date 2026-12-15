"""Closed-loop (servo) click on a visual screenshot-local coordinate in the game.

Because the game's internal pointer does not track Windows cursor 1:1 (mouse
acceleration / DPI / raw input), this script iteratively:
  1. moves the OS cursor,
  2. screenshots the game window and locates the game's rendered cursor sprite,
  3. corrects the OS cursor by (target - detected_game_pointer),
until the game's own pointer lands on the target, then clicks.

Usage:
  python tools/game_ui_click.py --hwnd 197506 --target 374 744 \
      --region 280 640 1300 950 --wait 1.2 --save traces/after.png
"""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import sys

TOOLS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS_DIR))

import mss
from PIL import Image

from elevated_client import send_command


def set_dpi_aware() -> None:
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        pass


def window_bounds(hwnd: int) -> tuple[int, int, int, int]:
    rect = wintypes.RECT()
    ctypes.windll.dwmapi.DwmGetWindowAttribute(
        wintypes.HWND(hwnd), 9, ctypes.byref(rect), ctypes.sizeof(rect)
    )
    return rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top


def grab(hwnd: int) -> Image.Image:
    l, t, w, h = window_bounds(hwnd)
    with mss.MSS() as sct:
        raw = sct.grab({"left": l, "top": t, "width": w, "height": h})
        return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")


def find_cursor_tip(
    img: Image.Image,
    region: tuple[int, int, int, int],
    style: str = "arrow",
) -> tuple[int, int] | None:
    """Locate the game cursor sprite tip inside region (x0, y0, x1, y1).

    style: "arrow" = cyan arrow cursor, "hand" = orange hand pointer (links),
    "auto" = try arrow first, then hand.
    """
    if style in {"arrow", "auto"}:
        tip = _find_cluster_tip(img, region, "arrow")
        if tip is not None or style == "arrow":
            return tip
    if style in {"hand", "auto"}:
        return _find_cluster_tip(img, region, "hand")
    return None


def _find_cluster_tip(
    img: Image.Image,
    region: tuple[int, int, int, int],
    kind: str,
) -> tuple[int, int] | None:
    x0, y0, x1, y1 = region
    mask: set[tuple[int, int]] = set()
    for y in range(max(0, y0), min(y1, img.height)):
        for x in range(max(0, x0), min(x1, img.width)):
            r, g, b = img.getpixel((x, y))
            if kind == "arrow":
                hit = b > 150 and g > 110 and b - r > 60 and g > 80
            else:  # orange/yellow hand pointer
                hit = r > 180 and g > 90 and b < 130 and r - b > 80
            if hit:
                mask.add((x, y))
    best: tuple[int, tuple[int, int]] | None = None
    while mask:
        seed = mask.pop()
        stack = [seed]
        comp = [seed]
        while stack:
            x, y = stack.pop()
            for n in (
                (x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1),
                (x + 1, y + 1), (x - 1, y - 1), (x + 1, y - 1), (x - 1, y + 1),
            ):
                if n in mask:
                    mask.remove(n)
                    stack.append(n)
                    comp.append(n)
        if len(comp) < 25:
            continue
        xs = [p[0] for p in comp]
        ys = [p[1] for p in comp]
        if max(xs) - min(xs) > 65 or max(ys) - min(ys) > 65:
            continue
        if best is None or len(comp) > best[0]:
            top = min(ys)
            tip_xs = [p[0] for p in comp if p[1] <= top + 1]
            best = (len(comp), (min(tip_xs), top))
    return best[1] if best else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--hwnd", type=int, required=True)
    parser.add_argument("--queue-dir", default=str(TOOLS_DIR.parent / "traces" / "_elevated_v2"))
    parser.add_argument("--target", nargs=2, type=int, required=True, metavar=("X", "Y"))
    parser.add_argument("--region", nargs=4, type=int, default=[280, 640, 1300, 950], metavar=("X0", "Y0", "X1", "Y1"))
    parser.add_argument("--tolerance", type=float, default=6.0)
    parser.add_argument("--max-iters", type=int, default=6)
    parser.add_argument("--style", choices=["arrow", "hand", "auto"], default="auto")
    parser.add_argument("--button", default="left")
    parser.add_argument("--clicks", type=int, default=1)
    parser.add_argument("--wait", type=float, default=1.0)
    parser.add_argument("--save", default=None)
    parser.add_argument("--no-click", action="store_true")
    parser.add_argument("--screenshot-on-fail", default=None)
    args = parser.parse_args(argv)

    set_dpi_aware()
    os.environ["PC_CONTROL_ELEVATED_QUEUE"] = args.queue_dir
    hwnd = args.hwnd
    tx, ty = args.target
    l, t, w, h = window_bounds(hwnd)
    osx, osy = l + tx, t + ty

    converged = False
    for it in range(args.max_iters):
        res = send_command(
            [{"action": "move", "x": int(osx), "y": int(osy)}, {"action": "wait", "seconds": 0.45}],
            hwnd=hwnd,
        )
        if not res.get("ok"):
            print("move failed:", res.get("error"))
            return 1
        img = grab(hwnd)
        tip = find_cursor_tip(img, tuple(args.region), style=args.style)
        if tip is None:
            print(f"iter {it}: cursor sprite not detected in region {args.region}")
            if args.screenshot_on_fail:
                img.save(args.screenshot_on_fail)
            return 2
        ex, ey = tx - tip[0], ty - tip[1]
        print(f"iter {it}: pointer={tip} error=({ex},{ey}) os=({int(osx)},{int(osy)})")
        if abs(ex) <= args.tolerance and abs(ey) <= args.tolerance:
            converged = True
            break
        osx += ex
        osy += ey

    if not args.no_click:
        actions: list[dict[str, object]] = []
        if not converged:
            # final move to the corrected position then click anyway
            actions += [{"action": "move", "x": int(osx), "y": int(osy)}, {"action": "wait", "seconds": 0.35}]
        actions += [
            {"action": "click", "x": int(osx), "y": int(osy), "button": args.button, "clicks": args.clicks},
            {"action": "wait", "seconds": args.wait},
        ]
        res = send_command(actions, hwnd=hwnd)
        print("click:", res.get("ok"), res.get("error", ""), res.get("logs"))
        if not res.get("ok"):
            return 1

    if args.save:
        img2 = grab(hwnd)
        Path(args.save).parent.mkdir(parents=True, exist_ok=True)
        img2.save(args.save)
        print("saved", args.save)
    print("converged:", converged)
    return 0 if converged or args.no_click else 0


if __name__ == "__main__":
    raise SystemExit(main())
