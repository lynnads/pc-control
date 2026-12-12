"""Non-blocking smart action recorder with UIA -> local OCR -> auto-cropped template fallback."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import queue
import threading
import time
from typing import Any, Callable

from PIL import Image
import yaml

from pc_control.screen import (
    MonitorInfo,
    WindowInfo,
    capture_screen,
    find_windows,
    focus_window,
    foreground_window_title,
    transient_shell_at_point,
    window_at_point,
)
from pc_control.uia import UIAutomationDetector
from pc_control.vision import LocalOCR, TextElement, is_low_texture_image, strip_icon_glyphs

_GENERIC_UIA_NAMES = frozenset(
    {"Button", "Pane", "Custom", "Image", "Group", "Window", "Control", "Edit", "Text"}
)
_MODIFIER_KEYS = frozenset(
    {
        "ctrl",
        "ctrl_l",
        "ctrl_r",
        "alt",
        "alt_l",
        "alt_r",
        "alt_gr",
        "shift",
        "shift_l",
        "shift_r",
        "cmd",
        "cmd_l",
        "cmd_r",
        "win",
    }
)
_SPECIAL_HOTKEYS = frozenset(
    {"esc", "tab", "delete", "home", "end", "page_up", "page_down", "up", "down", "left", "right"}
    | {f"f{i}" for i in range(1, 13)}
)


def _normalize_key_name(key: object) -> tuple[str, bool]:
    """Return (normalized_name, is_char_key) from a pynput key object."""
    char = getattr(key, "char", None)
    if isinstance(char, str) and char:
        # Control characters such as Ctrl+C arrive with ord(char) < 32
        if ord(char) < 32:
            letter = chr(ord(char) + 96)
            return letter, False
        return char, True
    name = str(getattr(key, "name", "") or "").strip().lower()
    if name in {"ctrl_l", "ctrl_r"}:
        return "ctrl", False
    if name in {"alt_l", "alt_r", "alt_gr"}:
        return "alt", False
    if name in {"shift_l", "shift_r"}:
        return "shift", False
    if name in {"cmd", "cmd_l", "cmd_r"}:
        return "win", False
    return name, False


def _has_non_ascii(text: str) -> bool:
    return any(ord(ch) > 127 for ch in text)


def _extract_ime_delta(prev_val: str | None, new_val: str | None) -> str | None:
    """Detect real non-ASCII (e.g. Chinese IME) text committed into an EditControl."""
    if new_val is None or not new_val.strip():
        return None
    prev = prev_val or ""
    if new_val == prev:
        return None
    if new_val.startswith(prev):
        delta = new_val[len(prev) :]
        if delta and _has_non_ascii(delta):
            return delta
    elif _has_non_ascii(new_val):
        return new_val
    return None


@dataclass
class ClickEvent:
    timestamp: float
    x: int
    y: int
    button: str
    snapshot_img: Image.Image | None
    snapshot_monitor: MonitorInfo | None
    window_info: WindowInfo | None


@dataclass
class KeyEvent:
    timestamp: float
    name: str
    is_char: bool
    modifiers: frozenset[str]
    window_title: str | None = None


class FrameRingBuffer:
    """Lightweight background screen frame cache to capture pre-click visuals without hook lag."""

    def __init__(self, monitor_index: int = 1, interval: float = 0.25) -> None:
        self.monitor_index = monitor_index
        self.interval = max(0.05, float(interval))
        self._lock = threading.Lock()
        self._latest: tuple[Image.Image, MonitorInfo] | None = None
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                img, mon = capture_screen(self.monitor_index)
                with self._lock:
                    self._latest = (img, mon)
            except Exception:
                pass
            self._stop_event.wait(self.interval)

    def start(self) -> None:
        if self._thread is not None:
            return
        try:
            img, mon = capture_screen(self.monitor_index)
            with self._lock:
                self._latest = (img, mon)
        except Exception:
            pass
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None

    def latest(self) -> tuple[Image.Image | None, MonitorInfo | None]:
        with self._lock:
            if self._latest is None:
                return None, None
            img, mon = self._latest
            return img.copy(), mon


class SemanticClickResolver:
    """Resolve physical click coordinates via UIA -> local ROI OCR -> auto-cropped template."""

    def __init__(
        self,
        output_dir: Path,
        stem: str,
        uia: UIAutomationDetector | None = None,
        ocr: LocalOCR | None = None,
        use_uia: bool = True,
        use_ocr: bool = True,
        crop_size: int = 48,
    ) -> None:
        self.output_dir = Path(output_dir)
        self.stem = stem
        self.uia = uia if uia is not None else (UIAutomationDetector() if use_uia else None)
        self.ocr = ocr if ocr is not None else (LocalOCR() if use_ocr else None)
        self.use_uia = use_uia
        self.use_ocr = use_ocr
        self.crop_size = max(16, int(crop_size))

    @staticmethod
    def _compute_fallback_ratio(
        x: int,
        y: int,
        window_info: WindowInfo | None,
        monitor: MonitorInfo | None,
    ) -> list[float] | None:
        ref = window_info.to_monitor_info() if window_info is not None else monitor
        if ref is None or ref.width <= 1 or ref.height <= 1:
            return None
        rx = max(0.0, min(1.0, (x - ref.left) / float(ref.width - 1)))
        ry = max(0.0, min(1.0, (y - ref.top) / float(ref.height - 1)))
        return [round(rx, 4), round(ry, 4)]

    @staticmethod
    def _build_step(
        base: dict[str, Any],
        button: str,
        clicks: int,
        window_info: WindowInfo | None,
        fallback_ratio: list[float] | None,
    ) -> dict[str, Any]:
        step = dict(base)
        if window_info is not None and window_info.title:
            step["window"] = window_info.title
        else:
            step["window"] = ""
        if clicks > 1:
            step["clicks"] = clicks
        if button != "left":
            step["button"] = button
        if fallback_ratio is not None:
            step["fallback_ratio"] = fallback_ratio
        return step

    def resolve(
        self,
        x: int,
        y: int,
        button: str,
        clicks: int,
        snapshot_img: Image.Image | None,
        snapshot_monitor: MonitorInfo | None,
        window_info: WindowInfo | None,
        step_num: int,
    ) -> tuple[dict[str, Any], str | None]:
        fallback_ratio = self._compute_fallback_ratio(x, y, window_info, snapshot_monitor)
        edit_value: str | None = None

        # Level 1: UIA ControlFromPoint
        if self.use_uia and self.uia is not None:
            region = window_info.to_monitor_info() if window_info is not None else snapshot_monitor
            el, edit_value = self.uia.element_at_point(x, y, region=region)
            clean_label = strip_icon_glyphs(el.text) if el is not None and el.text else ""
            if (
                clean_label
                and clean_label not in _GENERIC_UIA_NAMES
                and len(clean_label) <= 60
            ):
                step = self._build_step(
                    {"action": "click_text", "query": clean_label, "source": "uia"},
                    button,
                    clicks,
                    window_info,
                    fallback_ratio,
                )
                return step, edit_value

        # Level 2: Local ROI RapidOCR
        if self.use_ocr and self.ocr is not None and snapshot_img is not None and snapshot_monitor is not None:
            lx = x - snapshot_monitor.left
            ly = y - snapshot_monitor.top
            if 0 <= lx < snapshot_img.width and 0 <= ly < snapshot_img.height:
                half_w, half_h = 120, 48
                rx1 = max(0, lx - half_w)
                ry1 = max(0, ly - half_h)
                rx2 = min(snapshot_img.width, lx + half_w)
                ry2 = min(snapshot_img.height, ly + half_h)
                roi = snapshot_img.crop((rx1, ry1, rx2, ry2))
                local_x = lx - rx1
                local_y = ly - ry1
                ocr_els = self.ocr.detect(roi, min_confidence=0.5)
                best = self._pick_ocr_near_point(ocr_els, local_x, local_y)
                if (
                    best is not None
                    and len(best.text) <= 60
                    and not (len(best.text.strip()) == 1 and best.text.strip().isascii())
                ):
                    step = self._build_step(
                        {"action": "click_text", "query": best.text, "source": "ocr"},
                        button,
                        clicks,
                        window_info,
                        fallback_ratio,
                    )
                    return step, edit_value

        # Level 3: Auto-cropped icon template
        if snapshot_img is not None and snapshot_monitor is not None:
            lx = x - snapshot_monitor.left
            ly = y - snapshot_monitor.top
            if 0 <= lx < snapshot_img.width and 0 <= ly < snapshot_img.height:
                half = self.crop_size // 2
                cx1 = max(0, lx - half)
                cy1 = max(0, ly - half)
                cx2 = min(snapshot_img.width, lx + half)
                cy2 = min(snapshot_img.height, ly + half)
                if cx2 - cx1 >= 8 and cy2 - cy1 >= 8:
                    crop = snapshot_img.crop((cx1, cy1, cx2, cy2))
                    if not is_low_texture_image(crop):
                        assets_dir = self.output_dir / "assets"
                        assets_dir.mkdir(parents=True, exist_ok=True)
                        rel_path = f"assets/{self.stem}_step_{step_num:02d}.png"
                        crop.save(self.output_dir / rel_path)
                        step = self._build_step(
                            {"action": "click_template", "template": rel_path, "threshold": 0.85},
                            button,
                            clicks,
                            window_info,
                            fallback_ratio,
                        )
                        return step, edit_value

        # Final ratio fallback when no snapshot is available
        ratio = fallback_ratio or [0.5, 0.5]
        step = self._build_step(
            {"action": "click_ratio", "ratio": ratio},
            button,
            clicks,
            window_info,
            None,
        )
        return step, edit_value

    @staticmethod
    def _pick_ocr_near_point(
        elements: list[TextElement],
        px: int,
        py: int,
    ) -> TextElement | None:
        inside = [
            el
            for el in elements
            if el.bbox[0] <= px <= el.bbox[2] and el.bbox[1] <= py <= el.bbox[3]
        ]
        if inside:
            return min(
                inside,
                key=lambda e: (e.bbox[2] - e.bbox[0]) * (e.bbox[3] - e.bbox[1]),
            )
        near = [
            el
            for el in elements
            if ((el.center[0] - px) ** 2 + (el.center[1] - py) ** 2) ** 0.5 <= 36.0
        ]
        if near:
            return min(
                near,
                key=lambda e: (e.center[0] - px) ** 2 + (e.center[1] - py) ** 2,
            )
        return None


class RecordingSession:
    """Stateful event aggregator turning raw mouse/key events into clean playbook steps."""

    def __init__(
        self,
        resolver: SemanticClickResolver,
        edit_value_reader: Callable[[int, int], str | None] | None = None,
        double_click_window: float = 0.35,
        double_click_dist: float = 8.0,
    ) -> None:
        self.resolver = resolver
        self.edit_value_reader = edit_value_reader
        self.double_click_window = double_click_window
        self.double_click_dist = double_click_dist

        self.steps: list[dict[str, Any]] = []
        self.text_buffer: list[str] = []
        self.last_click_meta: tuple[float, int, int, str] | None = None
        self.active_edit_point: tuple[int, int, str | None] | None = None
        self.primary_window: str | None = None
        self.current_window: str | None = None

    def flush_text(self, press_enter: bool = False) -> dict[str, Any] | None:
        buffered = "".join(self.text_buffer)
        self.text_buffer.clear()

        if self.active_edit_point is not None and self.edit_value_reader is not None:
            ex, ey, prev_val = self.active_edit_point
            new_val = self.edit_value_reader(ex, ey)
            ime_delta = _extract_ime_delta(prev_val, new_val)
            if ime_delta:
                buffered = ime_delta
                self.active_edit_point = (ex, ey, new_val)

        if not buffered:
            if press_enter:
                step: dict[str, Any] = {"action": "hotkey", "keys": ["enter"]}
                if self.current_window:
                    step["window"] = self.current_window
                self.steps.append(step)
                return step
            return None

        step = {"action": "type_text", "text": buffered}
        if press_enter:
            step["press_enter"] = True
        if self.current_window:
            step["window"] = self.current_window
        self.steps.append(step)
        return step

    def handle_click(self, ev: ClickEvent) -> tuple[dict[str, Any], bool]:
        """Process a click event. Returns (step_dict, merged_into_double_click)."""
        self.flush_text(press_enter=False)

        if ev.window_info is not None and ev.window_info.title:
            if self.primary_window is None:
                self.primary_window = ev.window_info.title
            self.current_window = ev.window_info.title
        else:
            self.current_window = None

        if self.last_click_meta is not None and self.steps:
            prev_ts, px, py, pbtn = self.last_click_meta
            dist = ((ev.x - px) ** 2 + (ev.y - py) ** 2) ** 0.5
            if (
                ev.button == pbtn
                and (ev.timestamp - prev_ts) <= self.double_click_window
                and dist <= self.double_click_dist
            ):
                last_step = self.steps[-1]
                last_step["clicks"] = int(last_step.get("clicks", 1)) + 1
                self.last_click_meta = (ev.timestamp, ev.x, ev.y, ev.button)
                return last_step, True

        step_num = len(self.steps) + 1
        step, edit_val = self.resolver.resolve(
            x=ev.x,
            y=ev.y,
            button=ev.button,
            clicks=1,
            snapshot_img=ev.snapshot_img,
            snapshot_monitor=ev.snapshot_monitor,
            window_info=ev.window_info,
            step_num=step_num,
        )
        self.steps.append(step)
        self.last_click_meta = (ev.timestamp, ev.x, ev.y, ev.button)
        self.active_edit_point = (ev.x, ev.y, edit_val) if edit_val is not None else None
        return step, False

    def handle_key(self, ev: KeyEvent) -> dict[str, Any] | None:
        name = ev.name
        if not name or name in _MODIFIER_KEYS:
            return None

        if ev.window_title and ev.window_title != self.current_window:
            self.flush_text(press_enter=False)
            self.current_window = ev.window_title
            self.active_edit_point = None

        non_shift_mods = sorted(m for m in ev.modifiers if m != "shift")
        if non_shift_mods:
            self.flush_text(press_enter=False)
            keys = [*non_shift_mods]
            if "shift" in ev.modifiers and name not in keys:
                keys.append("shift")
            keys.append(name)
            step: dict[str, Any] = {"action": "hotkey", "keys": keys}
            if self.current_window and "win" not in keys and keys != ["alt", "tab"]:
                step["window"] = self.current_window
            self.steps.append(step)
            return step

        if name == "enter":
            return self.flush_text(press_enter=True)

        if name == "space":
            self.text_buffer.append(" ")
            return None

        if name == "backspace":
            if self.text_buffer:
                self.text_buffer.pop()
                return None
            step = {"action": "hotkey", "keys": ["backspace"]}
            if self.current_window:
                step["window"] = self.current_window
            self.steps.append(step)
            return step

        if ev.is_char and len(name) == 1:
            self.text_buffer.append(name)
            return None

        if name in _SPECIAL_HOTKEYS:
            self.flush_text(press_enter=False)
            step = {"action": "hotkey", "keys": [name]}
            if self.current_window:
                step["window"] = self.current_window
            self.steps.append(step)
            return step

        return None

    def finalize(self) -> list[dict[str, Any]]:
        self.flush_text(press_enter=False)
        return list(self.steps)


def export_playbook_yaml(
    output_path: str | Path,
    steps: list[dict[str, Any]],
    window_title: str | None = None,
    name: str | None = None,
) -> Path:
    """Write recorded steps into a clean, human-editable YAML playbook file."""
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    doc: dict[str, Any] = {
        "name": name or out.stem,
    }
    resolved_window = window_title
    if not resolved_window:
        distinct_windows = {
            str(s["window"])
            for s in steps
            if isinstance(s.get("window"), str) and s["window"].strip()
        }
        if len(distinct_windows) == 1:
            resolved_window = next(iter(distinct_windows))
    if resolved_window:
        doc["window"] = resolved_window
    doc["default_timeout"] = 3.0
    doc["step_delay"] = 0.4
    doc["vlm_fallback"] = False
    doc["steps"] = steps
    out.write_text(
        yaml.safe_dump(doc, allow_unicode=True, sort_keys=False),
        encoding="utf-8-sig",
    )
    return out


class ActionRecorder:
    """Global mouse/keyboard listener with non-blocking queue and background semantic resolver."""

    def __init__(
        self,
        output_path: str | Path,
        window_title: str | None = None,
        monitor_index: int = 1,
        pause_key: str = "f9",
        stop_key: str = "f12",
        crop_size: int = 48,
        use_uia: bool = True,
        use_ocr: bool = True,
        ignore_window_titles: list[str] | None = None,
    ) -> None:
        self.output_path = Path(output_path)
        self.window_title = window_title
        self.monitor_index = monitor_index
        self.pause_key = pause_key.lower()
        self.stop_key = stop_key.lower()
        # Clicks landing on these windows (e.g. the recorder's own UI) are dropped
        self._ignore_titles = [t.strip().lower() for t in (ignore_window_titles or []) if t and t.strip()]

        self.uia = UIAutomationDetector() if use_uia else None
        self.ocr = LocalOCR() if use_ocr else None
        self.resolver = SemanticClickResolver(
            output_dir=self.output_path.resolve().parent,
            stem=self.output_path.stem,
            uia=self.uia,
            ocr=self.ocr,
            use_uia=use_uia,
            use_ocr=use_ocr,
            crop_size=crop_size,
        )
        self.session = RecordingSession(
            resolver=self.resolver,
            edit_value_reader=self._read_edit_value_at,
        )
        self.frame_buffer = FrameRingBuffer(monitor_index=monitor_index)

        self._queue: queue.Queue[ClickEvent | KeyEvent | None] = queue.Queue()
        self._stop_event = threading.Event()
        self._paused = False
        self._active_modifiers: set[str] = set()

    def _read_edit_value_at(self, x: int, y: int) -> str | None:
        if self.uia is None:
            return None
        _, val = self.uia.element_at_point(x, y)
        return val

    def _on_click(self, x: int, y: int, button: object, pressed: bool) -> None:
        if not pressed or self._paused or self._stop_event.is_set():
            return
        transient = transient_shell_at_point(int(x), int(y))
        if transient:
            print(f"[Recorder] Ignored transient shell flyout click: {transient}", flush=True)
            return
        btn_name = str(getattr(button, "name", "left") or "left").lower()
        if btn_name not in {"left", "right", "middle"}:
            btn_name = "left"
        snap_img, snap_mon = self.frame_buffer.latest()
        win_info = window_at_point(int(x), int(y))
        if (
            win_info is not None
            and win_info.title
            and any(tok in win_info.title.lower() for tok in self._ignore_titles)
        ):
            print(f"[Recorder] Ignored click on excluded window: {win_info.title}", flush=True)
            return
        if self.window_title and (
            win_info is None or self.window_title.lower() not in win_info.title.lower()
        ):
            return
        self._queue.put(
            ClickEvent(
                timestamp=time.monotonic(),
                x=int(x),
                y=int(y),
                button=btn_name,
                snapshot_img=snap_img,
                snapshot_monitor=snap_mon,
                window_info=win_info,
            )
        )

    def _on_key_press(self, key: object) -> None:
        name, is_char = _normalize_key_name(key)
        if not name:
            return
        if name == self.stop_key:
            self._stop_event.set()
            self._queue.put(None)
            return
        if name == self.pause_key:
            self._paused = not self._paused
            state = "PAUSED" if self._paused else "RESUMED"
            print(f"[Recorder] {state} (press {self.pause_key.upper()} to toggle)", flush=True)
            return
        if name in {"ctrl", "alt", "shift", "win"}:
            self._active_modifiers.add(name)
            return
        if self._paused or self._stop_event.is_set():
            return
        fg_title = foreground_window_title()
        if fg_title and any(tok in fg_title.lower() for tok in self._ignore_titles):
            print(f"[Recorder] Ignored key on excluded window: {fg_title}", flush=True)
            return
        if self.window_title:
            if self.window_title.lower() not in fg_title.lower():
                return
        self._queue.put(
            KeyEvent(
                timestamp=time.monotonic(),
                name=name,
                is_char=is_char,
                modifiers=frozenset(self._active_modifiers),
                window_title=fg_title or None,
            )
        )

    def _on_key_release(self, key: object) -> None:
        name, _ = _normalize_key_name(key)
        if name in {"ctrl", "alt", "shift", "win"}:
            self._active_modifiers.discard(name)

    def _worker(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                break
            try:
                if isinstance(item, ClickEvent):
                    step, merged = self.session.handle_click(item)
                    idx = len(self.session.steps)
                    tag = "double-click" if merged else step.get("action")
                    detail = step.get("query") or step.get("template") or step.get("ratio")
                    print(f"[Recorded #{idx}] {tag}: {detail}", flush=True)
                elif isinstance(item, KeyEvent):
                    step = self.session.handle_key(item)
                    if step is not None:
                        idx = len(self.session.steps)
                        print(f"[Recorded #{idx}] {step.get('action')}: {step}", flush=True)
            except Exception as exc:
                print(f"[Recorder] Event resolution error: {exc}", flush=True)

    def record(self) -> Path:
        """Start recording until stop_key is pressed, then export YAML playbook."""
        from pynput import keyboard, mouse

        print(
            f"[Recorder] Started -> {self.output_path} | "
            f"{self.pause_key.upper()}=Pause/Resume, {self.stop_key.upper()}=Stop & Save",
            flush=True,
        )
        if self.window_title:
            matches = find_windows(self.window_title, visible_only=True)
            if matches:
                focus_window(matches[0].hwnd)
                print(f"[Recorder] Focused target window: {matches[0].title}", flush=True)
            else:
                print(
                    f"[Recorder] Waiting for window matching {self.window_title!r}...",
                    flush=True,
                )
        self.frame_buffer.start()
        worker = threading.Thread(target=self._worker, daemon=True)
        worker.start()

        m_listener = mouse.Listener(on_click=self._on_click)
        k_listener = keyboard.Listener(on_press=self._on_key_press, on_release=self._on_key_release)
        m_listener.start()
        k_listener.start()

        try:
            while not self._stop_event.is_set():
                time.sleep(0.1)
        except KeyboardInterrupt:
            self._stop_event.set()
            self._queue.put(None)
        finally:
            m_listener.stop()
            k_listener.stop()
            self.frame_buffer.stop()
            worker.join(timeout=3.0)

        steps = self.session.finalize()
        out = export_playbook_yaml(self.output_path, steps, window_title=self.window_title)
        print(f"[Recorder] Saved {len(steps)} steps to {out}", flush=True)
        return out
