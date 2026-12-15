"""Observe -> Locate/Think -> Act -> Verify automation loop and CLI."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import sys
import time
from typing import Any

from dotenv import load_dotenv
from PIL import Image

from pc_control.controller import (
    BackgroundInputController,
    EmergencyStopError,
    FailsafeGuard,
    InputController,
)
from pc_control.flows import FlowError, FlowRunner, flow_uses_action, load_flow
from pc_control.screen import (
    MonitorInfo,
    capture_screen,
    capture_window,
    capture_window_by_hwnd,
    compute_frame_diff,
    enable_dpi_awareness,
    find_windows,
    normalized_to_screen,
    parse_hwnd,
)
from pc_control.uia import UIAutomationDetector
from pc_control.vision import (
    LocalOCR,
    TextElement,
    VLMClient,
    annotate_som,
    find_text_matches,
    match_template,
    merge_elements,
)


@dataclass
class AgentConfig:
    """Runtime configuration for the GUI automation agent."""

    monitor_index: int = 1
    max_steps: int = 15
    step_delay: float = 0.7
    min_ocr_conf: float = 0.5
    stop_key: str = "f12"
    dry_run: bool = False
    window_title: str | None = None
    window_hwnd: int | None = None
    background_input: bool = False
    use_uia: bool = True
    trace_dir: str | None = None
    wait_timeout: float = 2.0
    diff_threshold: float = 0.005
    max_stuck_steps: int = 3
    ocr_fallback_threshold: int = 10
    always_ocr: bool = False


def _normalize_decision(decision: dict[str, Any]) -> dict[str, Any]:
    """Normalize common VLM action aliases into the canonical schema."""
    norm = dict(decision)
    action = str(norm.get("action", "")).strip().lower()

    if action in {"double_click", "double_click_element", "dblclick"}:
        clicks = int(norm.get("clicks", 2) or 2)
        norm["clicks"] = clicks if clicks > 1 else 2
        norm["action"] = "click_element" if "element_id" in norm else "click"
    elif action in {"right_click", "right_click_element"}:
        norm["button"] = "right"
        norm["action"] = "click_element" if "element_id" in norm else "click"
    elif action == "click" and "element_id" in norm and ("nx" not in norm or "ny" not in norm):
        norm["action"] = "click_element"
    elif action in {"type", "input", "input_text"}:
        norm["action"] = "type_text"
    elif action in {"press", "key", "key_press"}:
        norm["action"] = "hotkey"
        if "keys" not in norm and "key" in norm:
            val = norm["key"]
            norm["keys"] = [val] if isinstance(val, str) else list(val)
    elif action in {"finish", "complete", "completed"}:
        norm["action"] = "done"

    return norm


def _format_vlm_history(
    step: int,
    decision: dict[str, Any],
    elements: list[TextElement],
) -> str:
    """Format an action summary for VLM history without exposing raw screen pixel coordinates."""
    action = str(decision.get("action", "")).strip().lower()
    if action == "click_element":
        try:
            eid = int(decision.get("element_id", -1))
        except (TypeError, ValueError):
            eid = -1
        match = next((e for e in elements if e.index == eid), None)
        label = match.text if match is not None else "?"
        btn = decision.get("button", "left")
        clicks = decision.get("clicks", 1)
        return f"[Step {step}] click_element [{eid}] '{label}' (button={btn}, clicks={clicks})"
    if action == "click":
        btn = decision.get("button", "left")
        clicks = decision.get("clicks", 1)
        return (
            f"[Step {step}] click normalized=({decision.get('nx')}, {decision.get('ny')}) "
            f"(button={btn}, clicks={clicks})"
        )
    if action == "done":
        return f"[Step {step}] done: {decision.get('summary', '')}"
    if action == "type_text":
        return f"[Step {step}] type_text {decision.get('text', '')!r} (enter={decision.get('press_enter', False)})"
    if action == "hotkey":
        return f"[Step {step}] hotkey {decision.get('keys', [])}"
    if action == "scroll":
        return f"[Step {step}] scroll {decision.get('amount', -300)} normalized=({decision.get('nx', 500)}, {decision.get('ny', 500)})"
    if action == "drag":
        return (
            f"[Step {step}] drag normalized=({decision.get('start_nx')}, {decision.get('start_ny')}) -> "
            f"({decision.get('end_nx')}, {decision.get('end_ny')})"
        )
    if action == "wait":
        return f"[Step {step}] wait {decision.get('seconds', 1.0)}s"
    return f"[Step {step}] {action or 'unknown'}"


class AutomationAgent:
    """Hybrid UIA + OCR + VLM desktop automation agent."""

    def __init__(
        self,
        controller: InputController,
        ocr: LocalOCR,
        vlm: VLMClient | None = None,
        config: AgentConfig | None = None,
        uia: UIAutomationDetector | None = None,
    ) -> None:
        self.controller = controller
        self.ocr = ocr
        self.vlm = vlm
        self.config = config or AgentConfig()
        if uia is not None:
            self.uia: UIAutomationDetector | None = uia
        elif self.config.use_uia:
            self.uia = UIAutomationDetector()
        else:
            self.uia = None
        self.last_timings: dict[str, float] = {}
        self._last_ocr_ran: bool = False

    def _capture(self, focus_window_flag: bool = True) -> tuple[Image.Image, MonitorInfo, int | None]:
        """Capture either the configured target window or the configured monitor.

        `window_hwnd` pins an exact window instance (needed when several windows share the
        same title, e.g. multi-boxed game clients). In background-input mode the target
        window is never brought to the foreground while capturing.
        """
        focus = focus_window_flag and not self.config.background_input
        if self.config.window_hwnd is not None:
            img, monitor, win = capture_window_by_hwnd(
                self.config.window_hwnd,
                focus=focus,
            )
            return img, monitor, win.hwnd
        if self.config.window_title:
            img, monitor, win = capture_window(
                self.config.window_title,
                focus=focus,
            )
            return img, monitor, win.hwnd
        img, monitor = capture_screen(self.config.monitor_index)
        return img, monitor, None

    def _perceive(
        self,
        img: Image.Image,
        monitor: MonitorInfo,
        hwnd: int | None,
    ) -> list[TextElement]:
        """Run UIA first and fall back to RapidOCR only when UIA controls are sparse."""
        uia_ms = 0.0
        ocr_ms = 0.0
        uia_els: list[TextElement] = []

        if self.config.use_uia and self.uia is not None:
            t_uia = time.perf_counter()
            uia_els = self.uia.detect(monitor, hwnd=hwnd)
            uia_ms = (time.perf_counter() - t_uia) * 1000.0
            if len(uia_els) >= self.config.ocr_fallback_threshold and not self.config.always_ocr:
                self._last_ocr_ran = False
                self.last_timings = {"uia_ms": uia_ms, "ocr_ms": 0.0}
                return uia_els

        t_ocr = time.perf_counter()
        ocr_els = self.ocr.detect(img, min_confidence=self.config.min_ocr_conf)
        ocr_ms = (time.perf_counter() - t_ocr) * 1000.0
        self._last_ocr_ran = True
        self.last_timings = {"uia_ms": uia_ms, "ocr_ms": ocr_ms}
        if uia_els:
            return merge_elements(uia_els, ocr_els)
        return ocr_els

    def _wait_for_ui_settle(self, prev_img: Image.Image) -> float:
        """Poll until screen changes (then settle) or wait_timeout expires."""
        self.controller.wait(0.2)
        deadline = time.monotonic() + max(0.2, self.config.wait_timeout)
        last_diff = 0.0
        while time.monotonic() < deadline:
            self.controller.check_stop()
            cur_img, _, _ = self._capture(focus_window_flag=False)
            last_diff = compute_frame_diff(prev_img, cur_img)
            if last_diff >= self.config.diff_threshold:
                self.controller.wait(0.25)
                return last_diff
            self.controller.wait(0.2)
        return last_diff

    def _resolve_action_point(
        self,
        decision: dict[str, Any],
        elements: list[TextElement],
        monitor: MonitorInfo,
    ) -> tuple[int, int] | None:
        """Resolve local image coordinates of an action for trace visualization."""
        decision = _normalize_decision(decision)
        action = str(decision.get("action", "")).strip().lower()
        if action == "click_element":
            try:
                eid = int(decision["element_id"])
            except (KeyError, TypeError, ValueError):
                return None
            match = next((e for e in elements if e.index == eid), None)
            return match.center if match is not None else None

        if action in {"click", "scroll"} and "nx" in decision and "ny" in decision:
            sx, sy = normalized_to_screen(decision["nx"], decision["ny"], monitor)
            return sx - monitor.left, sy - monitor.top

        if action == "drag" and "start_nx" in decision and "start_ny" in decision:
            sx, sy = normalized_to_screen(decision["start_nx"], decision["start_ny"], monitor)
            return sx - monitor.left, sy - monitor.top

        return None

    def _save_trace(
        self,
        step: int,
        img: Image.Image,
        elements: list[TextElement],
        decision: dict[str, Any],
        log_line: str,
        click_local: tuple[int, int] | None,
        frame_diff: float | None = None,
        timings_ms: dict[str, float] | None = None,
    ) -> None:
        """Persist SoM-annotated screenshot and JSONL step log to trace_dir."""
        if not self.config.trace_dir:
            return
        out_dir = Path(self.config.trace_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        vis = annotate_som(img, elements, highlight_point=click_local)
        vis.save(out_dir / f"step_{step:02d}.png")
        record = {
            "step": step,
            "decision": decision,
            "log": log_line,
            "click_local": list(click_local) if click_local else None,
            "frame_diff": frame_diff,
            "timings_ms": timings_ms,
        }
        with (out_dir / "trace.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    def click_text(self, query: str, exact: bool = False, clicks: int = 1) -> bool:
        """Fast local path: capture region, run UIA+OCR, and click matching text."""
        img, monitor, hwnd = self._capture(focus_window_flag=True)
        elements = self._perceive(img, monitor, hwnd)
        matches = find_text_matches(elements, query, exact=exact)
        if not matches and not self._last_ocr_ran:
            t_ocr = time.perf_counter()
            ocr_els = self.ocr.detect(img, min_confidence=self.config.min_ocr_conf)
            self.last_timings["ocr_ms"] = (time.perf_counter() - t_ocr) * 1000.0
            self._last_ocr_ran = True
            elements = merge_elements(elements, ocr_els) if elements else ocr_els
            matches = find_text_matches(elements, query, exact=exact)
        timings = {k: round(v, 1) for k, v in self.last_timings.items()}
        if not matches:
            self._save_trace(
                1,
                img,
                elements,
                {"action": "click_text", "query": query},
                "NOT_FOUND",
                None,
                timings_ms=timings,
            )
            return False
        target = matches[0]
        sx = monitor.left + target.center[0]
        sy = monitor.top + target.center[1]
        if not self.config.dry_run:
            self.controller.click(sx, sy, clicks=clicks)
        self._save_trace(
            1,
            img,
            elements,
            {"action": "click_text", "query": query, "element_id": target.index, "clicks": clicks},
            f"Clicked '{target.text}' at ({sx}, {sy})",
            target.center,
            timings_ms=timings,
        )
        return True

    def click_template(
        self,
        template_path: str,
        threshold: float = 0.85,
        clicks: int = 1,
    ) -> bool:
        """Locate an icon template via OpenCV and click its center."""
        img, monitor, _ = self._capture(focus_window_flag=True)
        matches = match_template(img, template_path, threshold=threshold, max_results=1)
        if not matches:
            self._save_trace(
                1,
                img,
                [],
                {"action": "click_template", "template": template_path},
                "NOT_FOUND",
                None,
            )
            return False
        target = matches[0]
        sx = monitor.left + target.center[0]
        sy = monitor.top + target.center[1]
        if not self.config.dry_run:
            self.controller.click(sx, sy, clicks=clicks)
        self._save_trace(
            1,
            img,
            matches,
            {"action": "click_template", "template": template_path, "score": target.confidence},
            f"Clicked template at ({sx}, {sy}) score={target.confidence:.3f}",
            target.center,
        )
        return True

    def execute_action(
        self,
        decision: dict[str, Any],
        elements: list[TextElement],
        monitor: MonitorInfo,
    ) -> tuple[bool, str]:
        """Execute a single structured action dict. Returns (is_done, log_line)."""
        decision = _normalize_decision(decision)
        action = str(decision.get("action", "")).strip().lower()
        reason = str(decision.get("reason", ""))

        if action == "done":
            return True, f"DONE: {decision.get('summary', '')}"

        if action == "click_element":
            eid = int(decision["element_id"])
            match = next((e for e in elements if e.index == eid), None)
            if match is None:
                return False, f"SKIP: element_id [{eid}] not found"
            sx = monitor.left + match.center[0]
            sy = monitor.top + match.center[1]
            btn = str(decision.get("button", "left"))
            clicks = int(decision.get("clicks", 1))
            if not self.config.dry_run:
                self.controller.click(sx, sy, button=btn, clicks=clicks)
            return False, f"click_element [{eid}] '{match.text}' at ({sx}, {sy}) | {reason}"

        if action == "click":
            sx, sy = normalized_to_screen(decision["nx"], decision["ny"], monitor)
            btn = str(decision.get("button", "left"))
            clicks = int(decision.get("clicks", 1))
            if not self.config.dry_run:
                self.controller.click(sx, sy, button=btn, clicks=clicks)
            return False, f"click ({sx}, {sy}) | {reason}"

        if action == "type_text":
            text = str(decision.get("text", ""))
            enter = bool(decision.get("press_enter", False))
            if not self.config.dry_run:
                self.controller.type_text(text, press_enter=enter)
            return False, f"type_text {text!r} (enter={enter}) | {reason}"

        if action == "hotkey":
            keys = [str(k) for k in decision.get("keys", [])]
            if keys and not self.config.dry_run:
                self.controller.hotkey(*keys)
            return False, f"hotkey {keys} | {reason}"

        if action == "scroll":
            sx, sy = normalized_to_screen(decision.get("nx", 500), decision.get("ny", 500), monitor)
            amount = int(decision.get("amount", -300))
            if not self.config.dry_run:
                self.controller.scroll(amount, x=sx, y=sy)
            return False, f"scroll {amount} at ({sx}, {sy}) | {reason}"

        if action == "drag":
            x1, y1 = normalized_to_screen(decision["start_nx"], decision["start_ny"], monitor)
            x2, y2 = normalized_to_screen(decision["end_nx"], decision["end_ny"], monitor)
            if not self.config.dry_run:
                self.controller.drag(x1, y1, x2, y2)
            return False, f"drag ({x1}, {y1}) -> ({x2}, {y2}) | {reason}"

        if action == "wait":
            secs = float(decision.get("seconds", 1.0))
            if not self.config.dry_run:
                self.controller.wait(secs)
            return False, f"wait {secs}s | {reason}"

        return False, f"UNKNOWN action: {decision}"

    def run_task(self, task: str) -> list[str]:
        """Run the Observe -> Think -> Act -> Verify loop with frame-diff settle & stuck guard."""
        if self.vlm is None:
            raise ValueError("VLMClient is required for natural-language run_task().")

        history: list[str] = []
        vlm_history: list[str] = []
        consecutive_no_change = 0

        for step in range(1, self.config.max_steps + 1):
            self.controller.check_stop()
            print(f"[Step {step}/{self.config.max_steps}] Observing & thinking...", flush=True)
            t_cap = time.perf_counter()
            img, monitor, hwnd = self._capture(focus_window_flag=(step == 1))
            capture_ms = (time.perf_counter() - t_cap) * 1000.0
            elements = self._perceive(img, monitor, hwnd)
            uia_ms = self.last_timings.get("uia_ms", 0.0)
            ocr_ms = self.last_timings.get("ocr_ms", 0.0)
            t_vlm = time.perf_counter()
            decision = _normalize_decision(
                self.vlm.decide_action(
                    image=img,
                    task=task,
                    elements=elements,
                    monitor=monitor,
                    history=vlm_history,
                )
            )
            vlm_ms = (time.perf_counter() - t_vlm) * 1000.0
            timings = {
                "capture_ms": round(capture_ms, 1),
                "uia_ms": round(uia_ms, 1),
                "ocr_ms": round(ocr_ms, 1),
                "vlm_ms": round(vlm_ms, 1),
            }
            click_local = self._resolve_action_point(decision, elements, monitor)
            done, log_line = self.execute_action(decision, elements, monitor)
            entry = f"[Step {step}] {log_line}"
            history.append(entry)
            vlm_history.append(_format_vlm_history(step, decision, elements))
            print(
                f"{entry} (uia={uia_ms:.0f}ms ocr={ocr_ms:.0f}ms vlm={vlm_ms:.0f}ms)",
                flush=True,
            )

            if done:
                self._save_trace(
                    step,
                    img,
                    elements,
                    decision,
                    log_line,
                    click_local,
                    frame_diff=None,
                    timings_ms=timings,
                )
                break

            frame_diff: float | None = None
            action = str(decision.get("action", "")).strip().lower()
            if not self.config.dry_run and action != "wait":
                frame_diff = self._wait_for_ui_settle(img)
                if frame_diff < self.config.diff_threshold:
                    consecutive_no_change += 1
                    history.append(
                        f"[Hint] Screen did not change after step {step} (diff={frame_diff:.4f})"
                    )
                    vlm_history.append(
                        f"[Hint] Screen did not change after step {step}; prefer a matching click_element [id] or try a different action."
                    )
                else:
                    consecutive_no_change = 0

            self._save_trace(
                step,
                img,
                elements,
                decision,
                log_line,
                click_local,
                frame_diff=frame_diff,
                timings_ms=timings,
            )

            if consecutive_no_change >= self.config.max_stuck_steps:
                stuck_entry = (
                    f"[Step {step}] STUCK: No visual change for {consecutive_no_change} consecutive steps."
                )
                history.append(stuck_entry)
                print(stuck_entry, flush=True)
                break

        return history


def main(argv: list[str] | None = None) -> int:
    project_env = Path(__file__).resolve().parent.parent / ".env"
    if project_env.exists():
        # The project .env is the documented config for this CLI; let it win over stale
        # PC_CONTROL_* variables inherited from the surrounding shell/workspace session.
        load_dotenv(project_env, override=True)
    load_dotenv()
    enable_dpi_awareness()

    parser = argparse.ArgumentParser(description="Windows Hybrid UIA + OCR + VLM PC Control")
    sub = parser.add_subparsers(dest="command", required=True)

    def _add_target_args(target_parser: argparse.ArgumentParser) -> None:
        target_parser.add_argument(
            "--window",
            default=None,
            help="Target window title substring (first match)",
        )
        target_parser.add_argument(
            "--hwnd",
            default=None,
            help="Target window handle (decimal or 0x hex); stable for multi-instance windows",
        )
        target_parser.add_argument(
            "--bg-input",
            action="store_true",
            help="Post window messages to the target HWND instead of global foreground input",
        )

    p_ocr = sub.add_parser("click-text", help="Fast local UIA+OCR text lookup and click")
    p_ocr.add_argument("query", help="Text to locate and click on screen")
    p_ocr.add_argument("--exact", action="store_true", help="Require exact text match")
    p_ocr.add_argument(
        "--clicks",
        type=int,
        default=1,
        help="Number of clicks, e.g. 2 for double-click (default: 1)",
    )
    p_ocr.add_argument("--monitor", type=int, default=1, help="Monitor index (default: 1)")
    p_ocr.add_argument("--no-uia", action="store_true", help="Disable Windows UI Automation")
    p_ocr.add_argument(
        "--force-ocr",
        action="store_true",
        help="Always run OCR even when UIA detects controls",
    )
    p_ocr.add_argument("--trace-dir", default=None, help="Directory to save debug screenshots")
    p_ocr.add_argument("--dry-run", action="store_true", help="Locate without clicking")
    _add_target_args(p_ocr)

    p_tpl = sub.add_parser("click-template", help="Locate icon template via OpenCV and click")
    p_tpl.add_argument("template", help="Path to template image file")
    p_tpl.add_argument("--threshold", type=float, default=0.85, help="Match threshold (default: 0.85)")
    p_tpl.add_argument("--clicks", type=int, default=1, help="Number of clicks (default: 1)")
    p_tpl.add_argument("--monitor", type=int, default=1, help="Monitor index (default: 1)")
    p_tpl.add_argument("--trace-dir", default=None, help="Directory to save debug screenshots")
    p_tpl.add_argument("--dry-run", action="store_true", help="Locate without clicking")
    _add_target_args(p_tpl)

    p_task = sub.add_parser("run", help="Run natural-language task with UIA + OCR + VLM loop")
    p_task.add_argument("goal", help="Goal description in natural language")
    p_task.add_argument("--max-steps", type=int, default=15)
    p_task.add_argument("--monitor", type=int, default=1)
    p_task.add_argument("--no-uia", action="store_true", help="Disable Windows UI Automation")
    p_task.add_argument(
        "--force-ocr",
        action="store_true",
        help="Always run OCR even when UIA detects controls",
    )
    p_task.add_argument("--trace-dir", default=None, help="Directory to save debug screenshots")
    p_task.add_argument("--dry-run", action="store_true")
    _add_target_args(p_task)

    p_play = sub.add_parser("play", help="Run a deterministic YAML/JSON flow file")
    p_play.add_argument("flow", help="Path to flow file (.yaml/.yml/.json)")
    p_play.add_argument("--monitor", type=int, default=None, help="Monitor index (default: 1)")
    p_play.add_argument("--max-steps", type=int, default=15, help="Max steps for run_task actions")
    p_play.add_argument("--no-uia", action="store_true", help="Disable Windows UI Automation")
    p_play.add_argument(
        "--force-ocr",
        action="store_true",
        help="Always run OCR even when UIA detects controls",
    )
    p_play.add_argument("--trace-dir", default=None, help="Directory to save debug screenshots")
    p_play.add_argument("--dry-run", action="store_true")
    _add_target_args(p_play)

    p_win = sub.add_parser("list-windows", help="List currently visible desktop windows")
    p_win.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    p_win.add_argument("--pid", type=int, default=None, help="Only show windows of this PID")

    sub.add_parser("check-vlm", help="Verify VLM API credentials and vision connectivity")

    args = parser.parse_args(argv)
    if args.command == "list-windows":
        windows = find_windows()
        if args.pid is not None:
            windows = [win for win in windows if win.pid == args.pid]
        if args.json:
            payload = [
                {
                    "hwnd": win.hwnd,
                    "pid": win.pid,
                    "title": win.title,
                    "left": win.left,
                    "top": win.top,
                    "width": win.width,
                    "height": win.height,
                    "is_minimized": win.is_minimized,
                }
                for win in windows
            ]
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0
        for win in windows:
            status = " [minimized]" if win.is_minimized else ""
            print(
                f"HWND={win.hwnd}  ({win.left},{win.top} {win.width}x{win.height}){status}  {win.title}"
            )
        return 0

    if args.command == "check-vlm":
        try:
            vlm = VLMClient()
            mode = "text-only (no image_url)" if vlm.text_only else "vision (image_url)"
            print(f"Model: {vlm.model}")
            print(f"Base URL: {vlm.base_url or '(default OpenAI)'}")
            print(f"Mode: {mode}")
            if vlm.thinking is not None:
                print(f"Thinking: {'enabled' if vlm.thinking else 'disabled'}")
            reply = vlm.ping()
            print(f"VLM OK: {reply}")
            return 0
        except ValueError as exc:
            print(
                f"Configuration error: {exc} Copy .env.example to .env and set PC_CONTROL_API_KEY.",
                file=sys.stderr,
            )
            return 2
        except Exception as exc:
            print(f"VLM check failed: {exc}", file=sys.stderr)
            return 1

    flow: dict[str, Any] | None = None
    target: dict[str, Any] = {}
    window_title = args.window
    explicit_hwnd: int | None = None
    if args.hwnd:
        try:
            explicit_hwnd = parse_hwnd(args.hwnd)
        except ValueError as exc:
            print(f"Invalid --hwnd: {exc}", file=sys.stderr)
            return 2

    if args.command == "play":
        try:
            flow = load_flow(args.flow)
        except FlowError as exc:
            print(f"Flow error: {exc}", file=sys.stderr)
            return 2
        raw_target = flow.get("target") or {}
        if not isinstance(raw_target, dict):
            print("Flow error: 'target' must be a mapping/object", file=sys.stderr)
            return 2
        target = raw_target
        if window_title is None and target.get("window"):
            window_title = str(target["window"])
        if explicit_hwnd is None and target.get("hwnd") is not None:
            try:
                explicit_hwnd = parse_hwnd(target["hwnd"])
            except ValueError as exc:
                print(f"Flow error: invalid target.hwnd: {exc}", file=sys.stderr)
                return 2

    bg_input = bool(getattr(args, "bg_input", False))
    resolved_hwnd = explicit_hwnd
    if bg_input and resolved_hwnd is None and window_title:
        matches = find_windows(window_title)
        if not matches:
            print(f"Window not found: {window_title!r}", file=sys.stderr)
            return 1
        resolved_hwnd = matches[0].hwnd
    if bg_input and resolved_hwnd is None:
        print("--bg-input requires --hwnd or --window", file=sys.stderr)
        return 2

    monitor_index = args.monitor
    if monitor_index is None:
        monitor_index = int(target.get("monitor", 1)) if target.get("monitor") is not None else 1

    trace_dir = args.trace_dir
    if trace_dir is None and flow is not None and flow.get("trace_dir"):
        trace_dir = str(flow["trace_dir"])

    config = AgentConfig(
        monitor_index=monitor_index,
        dry_run=args.dry_run,
        window_title=window_title,
        window_hwnd=resolved_hwnd,
        background_input=bg_input,
        use_uia=not getattr(args, "no_uia", False),
        always_ocr=getattr(args, "force_ocr", False),
        trace_dir=trace_dir,
    )
    if args.command in {"run", "play"}:
        config.max_steps = args.max_steps
    ocr = LocalOCR()

    try:
        with FailsafeGuard(stop_key=config.stop_key) as guard:
            if bg_input and resolved_hwnd is not None:
                controller: InputController = BackgroundInputController(
                    hwnd=resolved_hwnd,
                    stop_event=guard.stop_event,
                )
            else:
                controller = InputController(stop_event=guard.stop_event)

            if args.command == "click-text":
                agent = AutomationAgent(controller=controller, ocr=ocr, config=config)
                ok = agent.click_text(args.query, exact=args.exact, clicks=args.clicks)
                print("Matched and clicked." if ok else f"Text not found: {args.query!r}")
                return 0 if ok else 1

            if args.command == "click-template":
                agent = AutomationAgent(controller=controller, ocr=ocr, config=config)
                ok = agent.click_template(args.template, threshold=args.threshold, clicks=args.clicks)
                print("Template matched and clicked." if ok else f"Template not found: {args.template!r}")
                return 0 if ok else 1

            if args.command == "play":
                vlm = None
                if flow is not None and flow_uses_action(flow, "run_task"):
                    vlm = VLMClient()
                agent = AutomationAgent(
                    controller=controller,
                    ocr=ocr,
                    vlm=vlm,
                    config=config,
                )
                runner = FlowRunner(agent, flow or {})
                runner.run()
                return 0

            config.max_steps = args.max_steps
            vlm = VLMClient()
            agent = AutomationAgent(controller=controller, ocr=ocr, vlm=vlm, config=config)
            agent.run_task(args.goal)
            return 0
    except FlowError as exc:
        print(f"Flow error: {exc}", file=sys.stderr)
        return 1
    except LookupError as exc:
        print(f"Window not found: {exc}", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(
            f"Configuration error: {exc} Copy .env.example to .env and set PC_CONTROL_API_KEY.",
            file=sys.stderr,
        )
        return 2
    except EmergencyStopError as exc:
        print(f"Stopped: {exc}", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
