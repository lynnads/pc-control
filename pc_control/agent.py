"""Observe -> Locate/Think -> Act -> Verify automation loop and CLI."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import sys
import time
from typing import TYPE_CHECKING, Any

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
    compute_phash,
    find_text_matches,
    hamming_distance,
    match_template,
    merge_elements,
)

if TYPE_CHECKING:
    from pc_control.skill_cache import SkillCache, SkillRecord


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
    skill_cache_path: str | None = None
    phash_stuck_threshold: int = 4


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
        skill_cache: Any | None = None,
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
        if skill_cache is not None:
            self.skill_cache = skill_cache
            self._owns_skill_cache = False
        elif self.config.skill_cache_path:
            from pc_control.skill_cache import SkillCache

            self.skill_cache = SkillCache(self.config.skill_cache_path)
            self._owns_skill_cache = True
        else:
            self.skill_cache = None
            self._owns_skill_cache = False
        self.last_timings: dict[str, float] = {}
        self._last_ocr_ran: bool = False

    def close(self) -> None:
        """Release resources this agent created itself (never an injected cache)."""
        if self._owns_skill_cache and self.skill_cache is not None:
            try:
                self.skill_cache.close()
            except Exception:  # noqa: BLE001 - closing must never raise
                pass

    def __enter__(self) -> "AutomationAgent":
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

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

    def click_text(
        self,
        query: str,
        exact: bool = False,
        clicks: int = 1,
        button: str = "left",
    ) -> bool:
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
            if button == "left":
                self.controller.click(sx, sy, clicks=clicks)
            else:
                self.controller.click(sx, sy, button=button, clicks=clicks)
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
        button: str = "left",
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
            if button == "left":
                self.controller.click(sx, sy, clicks=clicks)
            else:
                self.controller.click(sx, sy, button=button, clicks=clicks)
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

    def _decision_from_skill(
        self,
        record: SkillRecord,
        elements: list[TextElement],
        monitor: MonitorInfo,
    ) -> dict[str, Any]:
        """Rebuild an executable decision from a cached skill (anchor text preferred)."""
        action_json = dict(record.action_json)
        if str(action_json.get("action", "")).strip().lower() == "click_element":
            anchor = str(action_json.get("anchor_text", "") or "").strip()
            if anchor:
                matches = find_text_matches(elements, anchor, exact=False)
                if matches:
                    resolved = dict(action_json)
                    resolved["element_id"] = matches[0].index
                    resolved.setdefault("button", "left")
                    resolved.setdefault("clicks", 1)
                    return _normalize_decision(resolved)
            if action_json.get("nx") is not None and action_json.get("ny") is not None:
                return {
                    "action": "click",
                    "nx": action_json["nx"],
                    "ny": action_json["ny"],
                    "button": action_json.get("button", "left"),
                    "clicks": action_json.get("clicks", 1),
                    "reason": "skill_cache",
                }
        return _normalize_decision(action_json)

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

            cur_phash = compute_phash(img) if self.skill_cache is not None else 0
            skill_hit_id: int | None = None
            cached = None
            if self.skill_cache is not None:
                cached = self.skill_cache.lookup(task, cur_phash, elements)

            if cached is not None:
                skill_hit_id = cached.skill_id
                decision = self._decision_from_skill(cached, elements, monitor)
                vlm_ms = 0.0
                print(
                    f"[SkillCache HIT] skill_id={cached.skill_id} dist-hit={cached.hit_count} "
                    f"action={decision.get('action')}",
                    flush=True,
                )
            else:
                t_vlm = time.perf_counter()
                decision = _normalize_decision(
                    self._call_vlm_with_reflection(
                        task=task,
                        img=img,
                        elements=elements,
                        monitor=monitor,
                        vlm_history=vlm_history,
                        consecutive_no_change=consecutive_no_change,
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
                self._update_skill_cache(
                    task, cur_phash, elements, decision, monitor, frame_diff, skill_hit_id
                )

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

    def _call_vlm_with_reflection(
        self,
        task: str,
        img: Image.Image,
        elements: list[TextElement],
        monitor: MonitorInfo,
        vlm_history: list[str],
        consecutive_no_change: int,
    ) -> dict[str, Any]:
        """Call `vlm.decide_action`, injecting a normalised `reflection_hint` on stalls.

        Regression-safe (禁令 3): `reflection_hint` is only passed as a keyword when it is a
        non-empty string, and a `TypeError` from a legacy/mock stub that does not accept the
        keyword is caught and retried with the hint appended to a copy of `vlm_history`.
        The hint never contains raw physical screen pixel coordinates.
        """
        if self.vlm is None:
            raise ValueError("VLMClient is required for natural-language run_task().")
        kwargs: dict[str, Any] = {
            "image": img,
            "task": task,
            "elements": elements,
            "monitor": monitor,
            "history": vlm_history,
        }
        reflection_hint: str | None = None
        if consecutive_no_change >= 2:
            reflection_hint = (
                f"WARNING: the last {consecutive_no_change} consecutive actions produced NO "
                "visual change on screen. The UI may be occluded by a popup/overlay, or the "
                "target may have shifted. Prefer a matching click_element [id], choose an "
                "offset target, or dismiss the overlay before retrying."
            )
        if reflection_hint:
            try:
                return self.vlm.decide_action(reflection_hint=reflection_hint, **kwargs)
            except TypeError:
                fallback = list(vlm_history)
                fallback.append(f"[Reflection] {reflection_hint}")
                kwargs["history"] = fallback
                return self.vlm.decide_action(**kwargs)
        return self.vlm.decide_action(**kwargs)

    def _update_skill_cache(
        self,
        task: str,
        cur_phash: int,
        elements: list[TextElement],
        decision: dict[str, Any],
        monitor: MonitorInfo,
        frame_diff: float,
        skill_hit_id: int | None,
    ) -> None:
        """Validate the post-action screen change and hit/fail/distill the SkillCache entry."""
        if self.skill_cache is None:
            return
        post_img, _, _ = self._capture(focus_window_flag=False)
        post_phash = compute_phash(post_img)
        changed = (
            frame_diff >= self.config.diff_threshold
            and hamming_distance(cur_phash, post_phash) > self.config.phash_stuck_threshold
        )
        if skill_hit_id is not None:
            if changed:
                self.skill_cache.mark_hit(skill_hit_id)
            else:
                self.skill_cache.mark_failure(skill_hit_id)
        elif changed:
            self.skill_cache.record(task, cur_phash, elements, decision, monitor)


def _resolve_multi_run_options(
    meta: dict[str, Any],
    cli_cycle_interval: float | None = None,
) -> tuple[float, float, str | None]:
    """Resolve starvation_seconds, cycle_interval, and skill_cache_path from config/CLI."""
    merged: dict[str, Any] = {}
    nested = meta.get("meta")
    if isinstance(nested, dict):
        merged.update(nested)
    merged.update(meta)

    try:
        starvation_seconds = float(merged.get("starvation_seconds", 3.0))
    except (TypeError, ValueError):
        starvation_seconds = 3.0

    if cli_cycle_interval is not None:
        cycle_interval = float(cli_cycle_interval)
    else:
        try:
            cycle_interval = float(merged.get("cycle_interval", 0.2))
        except (TypeError, ValueError):
            cycle_interval = 0.2

    raw_cache_path = merged.get("skill_cache_path")
    skill_cache_path = str(raw_cache_path).strip() if raw_cache_path else None
    return starvation_seconds, cycle_interval, (skill_cache_path or None)


def _resolve_world_graph_path(
    meta: dict[str, Any],
    cli_world_graph: str | None = None,
) -> str | None:
    """Resolve the world-graph path: prefer the CLI value, else `world_graph_path` in meta.

    Kept separate from `_resolve_multi_run_options` (whose 3-tuple signature is frozen).
    """
    if cli_world_graph:
        return str(cli_world_graph).strip() or None
    merged: dict[str, Any] = {}
    nested = meta.get("meta")
    if isinstance(nested, dict):
        merged.update(nested)
    merged.update(meta)
    raw = merged.get("world_graph_path")
    return str(raw).strip() if raw else None


def _lan_ip() -> str | None:
    """Best-effort primary LAN IPv4 address (no packets are sent)."""
    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        return str(sock.getsockname()[0])
    except Exception:  # noqa: BLE001 - fully offline hosts simply get no hint
        return None
    finally:
        sock.close()


def _configure_dashboard(engine: Any, hub: Any, server: Any, host: str) -> None:
    """Attach the live dashboard URL to the hub/notifier and print access links."""
    port = server.bound_port
    token = hub.token
    if host == "0.0.0.0":
        loopback = f"http://127.0.0.1:{port}/?token={token}"
        lan_ip = _lan_ip()
        if lan_ip:
            # Prefer the LAN address so phones on the same network can reach the panel.
            hub.dashboard_url = f"http://{lan_ip}:{port}/?token={token}"
            print(f"Web dashboard (LAN):       {hub.dashboard_url}")
            print(f"Web dashboard (localhost): {loopback}")
        else:
            hub.dashboard_url = loopback
            print(f"Web dashboard (localhost): {loopback}")
    else:
        hub.dashboard_url = f"http://{host}:{port}/?token={token}"
        print(f"Web dashboard: {hub.dashboard_url}")
    print("Open it on your PC or a phone on the same LAN to monitor and clear verification.")
    notifier = getattr(engine, "notifier", None)
    if notifier is not None and getattr(notifier, "webhook_url", None):
        notifier.dashboard_url = hub.dashboard_url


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

    p_flow = sub.add_parser("flow", help="Run a deterministic YAML/JSON flow file")
    p_flow.add_argument("flow", help="Path to flow file (.yaml/.yml/.json)")
    p_flow.add_argument("--monitor", type=int, default=None, help="Monitor index (default: 1)")
    p_flow.add_argument("--max-steps", type=int, default=15, help="Max steps for run_task actions")
    p_flow.add_argument("--no-uia", action="store_true", help="Disable Windows UI Automation")
    p_flow.add_argument(
        "--force-ocr",
        action="store_true",
        help="Always run OCR even when UIA detects controls",
    )
    p_flow.add_argument("--trace-dir", default=None, help="Directory to save debug screenshots")
    p_flow.add_argument("--dry-run", action="store_true")
    _add_target_args(p_flow)

    p_win = sub.add_parser("list-windows", help="List currently visible desktop windows")
    p_win.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    p_win.add_argument("--pid", type=int, default=None, help="Only show windows of this PID")

    sub.add_parser("check-vlm", help="Verify VLM API credentials and vision connectivity")

    p_play = sub.add_parser("play", help="Execute a YAML/JSON hybrid automation playbook")
    p_play.add_argument("playbook", help="Path to YAML or JSON playbook file")
    p_play.add_argument(
        "--var",
        action="append",
        default=[],
        help="Override playbook variable as KEY=VALUE (repeatable)",
    )
    p_play.add_argument("--window", default=None, help="Override target window title substring")
    p_play.add_argument("--monitor", type=int, default=1, help="Monitor index (default: 1)")
    p_play.add_argument("--from-step", type=int, default=1, help="Start from top-level step N (default: 1)")
    p_play.add_argument(
        "--vlm-fallback",
        action="store_true",
        help="Enable VLM recovery fallback when local steps time out",
    )
    p_play.add_argument("--no-uia", action="store_true", help="Disable Windows UI Automation")
    p_play.add_argument("--force-ocr", action="store_true", help="Always run OCR alongside UIA")
    p_play.add_argument("--trace-dir", default=None, help="Directory to save debug screenshots")
    p_play.add_argument("--dry-run", action="store_true", help="Run perception without real clicks/keys")
    p_play.add_argument("--hwnd", default=None, help="Target window handle (decimal or 0x hex)")
    p_play.add_argument(
        "--bg-input",
        action="store_true",
        help="Post window messages to the target HWND instead of global foreground input",
    )

    p_rec = sub.add_parser("record", help="Record mouse/keyboard actions into a YAML playbook")
    p_rec.add_argument("output", help="Output YAML playbook file path")
    p_rec.add_argument("--window", default=None, help="Only record clicks inside matching window title")
    p_rec.add_argument("--monitor", type=int, default=1, help="Monitor index for snapshots (default: 1)")
    p_rec.add_argument("--pause-key", default="f9", help="Hotkey to pause/resume recording (default: f9)")
    p_rec.add_argument("--stop-key", default="f12", help="Hotkey to stop and save YAML (default: f12)")
    p_rec.add_argument("--crop-size", type=int, default=48, help="Template crop size in pixels (default: 48)")
    p_rec.add_argument("--no-uia", action="store_true", help="Disable UIA during click resolution")
    p_rec.add_argument("--no-ocr", action="store_true", help="Disable local OCR during click resolution")
    p_rec.add_argument(
        "--ignore-window",
        action="append",
        default=None,
        metavar="TITLE",
        help="Drop clicks landing on windows whose title contains TITLE (repeatable)",
    )

    p_multi = sub.add_parser(
        "run-multi",
        help="Run the multi-window concurrent orchestration engine from a config file",
    )
    p_multi.add_argument("config_file", help="Path to the multi-window JSON/YAML profile config")
    p_multi.add_argument("--max-cycles", type=int, default=None, help="Maximum scan cycles (default: unlimited)")
    p_multi.add_argument(
        "--cycle-interval",
        type=float,
        default=None,
        help="Seconds between cycles (default: config cycle_interval or 0.2)",
    )
    p_multi.add_argument("--trace-dir", default=None, help="Directory to save debug screenshots")
    p_multi.add_argument(
        "--world-graph",
        default=None,
        help="Path to a world topology graph JSON/YAML (overrides config world_graph_path)",
    )
    p_multi.add_argument("--dry-run", action="store_true", help="Perceive and plan without real clicks/keys")
    p_multi.add_argument(
        "--web-port",
        type=int,
        default=None,
        help="Start the local web monitor/takeover dashboard on this port (disabled by default)",
    )
    p_multi.add_argument(
        "--web-host",
        default="127.0.0.1",
        help="Dashboard bind host (default: 127.0.0.1; use 0.0.0.0 to expose on the LAN)",
    )
    p_multi.add_argument(
        "--web-token",
        default=None,
        help="Dashboard access token (default: a random token is generated and printed)",
    )

    p_skills = sub.add_parser("skills", help="Inspect, prune, or export distilled skills from a cache")
    skills_sub = p_skills.add_subparsers(dest="skills_command", required=True)

    p_skills_inspect = skills_sub.add_parser("inspect", help="Show skill cache statistics and entries")
    p_skills_inspect.add_argument("--cache", required=True, help="Path to the skill cache SQLite DB")
    p_skills_inspect.add_argument("--task", default=None, help="Only show skills for this task description")
    p_skills_inspect.add_argument("--role", default=None, help="Only show skills for this window role")
    p_skills_inspect.add_argument(
        "--include-evicted",
        action="store_true",
        help="Include skills that have been evicted by repeated failures",
    )
    p_skills_inspect.add_argument("--json", action="store_true", help="Emit machine-readable JSON")

    p_skills_prune = skills_sub.add_parser("prune", help="Delete skills evicted by repeated failures")
    p_skills_prune.add_argument("--cache", required=True, help="Path to the skill cache SQLite DB")
    p_skills_prune.add_argument(
        "--min-fail-count",
        type=int,
        default=None,
        help="Only prune skills whose fail_count >= this value (default: built-in threshold)",
    )
    p_skills_prune.add_argument("--dry-run", action="store_true", help="Preview deletions without removing rows")
    p_skills_prune.add_argument("--json", action="store_true", help="Emit machine-readable JSON")

    p_skills_export = skills_sub.add_parser("export", help="Export a task's skills as a YAML playbook")
    p_skills_export.add_argument("--cache", required=True, help="Path to the skill cache SQLite DB")
    p_skills_export.add_argument("task", help="Task description whose skills should be exported")
    p_skills_export.add_argument("output", help="Output YAML playbook path")
    p_skills_export.add_argument("--role", default=None, help="Only export skills for this window role")
    p_skills_export.add_argument("--min-hits", type=int, default=1, help="Minimum hit_count to export (default: 1)")
    p_skills_export.add_argument("--window", default=None, help="Window title to embed as the playbook target")

    p_calibrate = sub.add_parser(
        "calibrate",
        help="Launch the interactive ROI / HSV / template calibration UI",
    )
    p_calibrate.add_argument("--image", default=None, help="Path to an offline image to calibrate")
    p_calibrate.add_argument("--window", default=None, help="Capture a live window by title substring")
    p_calibrate.add_argument(
        "--monitor",
        type=int,
        default=1,
        help="Monitor index to capture when no image/window is given (default: 1)",
    )
    p_calibrate.add_argument(
        "--output-dir",
        default="assets",
        help="Directory for saved template crops (default: assets)",
    )

    p_mcp = sub.add_parser(
        "mcp-serve",
        help="Run pc-control as a stdio MCP (Model Context Protocol) server",
    )
    p_mcp.add_argument(
        "--allow-window",
        action="append",
        default=None,
        metavar="TITLE",
        help="Window title substring allowlist (repeatable; enables a strict whitelist)",
    )
    p_mcp.add_argument(
        "--deny-window",
        action="append",
        default=None,
        metavar="TITLE",
        help="Extra window title substring denylist, appended to the built-in list (repeatable)",
    )
    p_mcp.add_argument(
        "--allow-dangerous-hotkeys",
        action="store_true",
        help="Permit high-risk hotkeys (win+r, alt+f4, ctrl+alt+delete, ...)",
    )
    p_mcp.add_argument(
        "--dry-run",
        action="store_true",
        help="Locate/plan without sending real clicks or keys (also PC_CONTROL_MCP_DRY_RUN=1)",
    )
    p_mcp.add_argument(
        "--max-actions-per-10s",
        type=int,
        default=20,
        help="Sliding-window write-action rate limit (<=0 disables; default: 20)",
    )
    p_mcp.add_argument(
        "--audit-log",
        default=None,
        help="Path to a JSONL audit log (default: disabled)",
    )
    p_mcp.add_argument(
        "--stop-key",
        default="f12",
        help="Emergency stop hotkey name (default: f12)",
    )

    args = parser.parse_args(argv)

    if args.command == "mcp-serve":
        from pc_control.mcp_policy import MCPPolicyConfig
        from pc_control.mcp_server import run_stdio_server

        env_dry = os.environ.get("PC_CONTROL_MCP_DRY_RUN", "").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        builtin_deny = tuple(MCPPolicyConfig().deny_windows)
        policy_config = MCPPolicyConfig(
            allow_windows=tuple(args.allow_window or ()),
            deny_windows=builtin_deny + tuple(args.deny_window or ()),
            allow_dangerous_hotkeys=bool(args.allow_dangerous_hotkeys),
            dry_run=bool(args.dry_run or env_dry),
            max_actions_per_10s=int(args.max_actions_per_10s),
            audit_log_path=args.audit_log,
        )
        try:
            return run_stdio_server(policy_config, stop_key=args.stop_key)
        except RuntimeError as exc:
            print(f"MCP server error: {exc}", file=sys.stderr)
            return 2
        except (EmergencyStopError, KeyboardInterrupt) as exc:
            print(f"Stopped: {exc}", file=sys.stderr)
            return 130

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

    if args.command == "record":
        from pc_control.recorder import ActionRecorder

        recorder = ActionRecorder(
            output_path=args.output,
            window_title=args.window,
            monitor_index=args.monitor,
            pause_key=args.pause_key,
            stop_key=args.stop_key,
            crop_size=args.crop_size,
            use_uia=not args.no_uia,
            use_ocr=not args.no_ocr,
            ignore_window_titles=args.ignore_window,
        )
        recorder.record()
        return 0

    if args.command == "run-multi":
        from pc_control.multi_window import MultiWindowEngine, load_multi_window_config
        from pc_control.navigation import TopologyGraph
        from pc_control.skill_cache import SkillCache

        meta, profiles = load_multi_window_config(args.config_file)
        starvation_seconds, cycle_interval, cache_path = _resolve_multi_run_options(
            meta, args.cycle_interval
        )
        world_graph = None
        graph_path = _resolve_world_graph_path(meta, args.world_graph)
        if graph_path:
            try:
                world_graph = TopologyGraph.from_file(graph_path)
            except Exception as exc:  # noqa: BLE001 - a bad graph must not abort the run
                print(f"World graph load failed ({graph_path}): {exc}", file=sys.stderr)
                world_graph = None
        skill_cache = SkillCache(cache_path) if cache_path else None
        web_hub = None
        web_server = None
        if args.web_port is not None:
            from pc_control.web_hub import WebHub
            from pc_control.web_server import DashboardServer

            web_hub = WebHub(token=args.web_token)
            web_server = DashboardServer(web_hub, host=args.web_host, port=args.web_port)
        try:
            with FailsafeGuard(stop_key="f12") as guard:
                controller = InputController(stop_event=guard.stop_event)
                try:
                    vlm = VLMClient()
                except ValueError:
                    vlm = None
                engine = MultiWindowEngine(
                    profiles=profiles,
                    controller=controller,
                    ocr=LocalOCR(),
                    vlm=vlm,
                    dry_run=args.dry_run,
                    trace_dir=args.trace_dir,
                    max_cycles=args.max_cycles,
                    cycle_interval=cycle_interval,
                    skill_cache=skill_cache,
                    starvation_seconds=starvation_seconds,
                    world_graph=world_graph,
                    web_hub=web_hub,
                )
                if web_server is not None:
                    web_server.start()
                    _configure_dashboard(engine, web_hub, web_server, args.web_host)
                try:
                    engine.run(stop_event=guard.stop_event)
                finally:
                    engine.scheduler.shutdown()
        except (EmergencyStopError, KeyboardInterrupt) as exc:
            print(f"Aborted: {exc}", file=sys.stderr)
            return 130
        finally:
            if web_server is not None:
                web_server.stop()
            if skill_cache is not None:
                skill_cache.close()
        return 0

    if args.command == "skills":
        from pc_control.skill_cache import SkillCache

        cache_path = Path(args.cache)
        if not cache_path.exists():
            print(f"Skill cache not found: {cache_path}", file=sys.stderr)
            return 2

        if args.skills_command == "inspect":
            with SkillCache(cache_path) as cache:
                records = cache.list_skills(
                    task=args.task,
                    window_role=args.role,
                    include_evicted=args.include_evicted,
                )
                stats = cache.stats()
            if args.json:
                print(
                    json.dumps(
                        {
                            "stats": stats,
                            "skills": [
                                {
                                    "skill_id": r.skill_id,
                                    "task": r.task_signature,
                                    "window_role": r.window_role,
                                    "action": str(r.action_json.get("action", "")),
                                    "hit_count": r.hit_count,
                                    "fail_count": r.fail_count,
                                }
                                for r in records
                            ],
                        },
                        ensure_ascii=False,
                    )
                )
            else:
                print(
                    f"total={stats['total']} active={stats['active']} "
                    f"evicted={stats['evicted']} hits={stats['total_hits']} "
                    f"failures={stats['total_failures']}"
                )
                for record in records:
                    print(
                        f"  [{record.skill_id}] {record.task_signature} "
                        f"({record.window_role}) {record.action_json.get('action')} "
                        f"hits={record.hit_count} fails={record.fail_count}"
                    )
            return 0

        if args.skills_command == "prune":
            prune_kwargs: dict[str, Any] = {"dry_run": args.dry_run}
            if args.min_fail_count is not None:
                prune_kwargs["min_fail_count"] = args.min_fail_count
            with SkillCache(cache_path) as cache:
                removed = cache.prune(**prune_kwargs)
            if args.json:
                print(json.dumps({"dry_run": bool(args.dry_run), "removed": removed}))
            else:
                verb = "Would remove" if args.dry_run else "Removed"
                suffix = f": {removed}" if removed else ""
                print(f"{verb} {len(removed)} evicted skill(s){suffix}")
            return 0

        if args.skills_command == "export":
            try:
                with SkillCache(cache_path) as cache:
                    out_path, steps = cache.export_to_playbook(
                        args.task,
                        args.output,
                        window_role=args.role,
                        min_hits=args.min_hits,
                        window_title=args.window,
                    )
            except ValueError as exc:
                print(f"Skill export error: {exc}", file=sys.stderr)
                return 2
            print(f"Exported {len(steps)} step(s) to {out_path}")
            return 0

        print(f"Unknown skills subcommand: {args.skills_command}", file=sys.stderr)
        return 2

    if args.command == "calibrate":
        from pc_control.calibrator import launch_calibrator, validate_calibrator_args

        try:
            validate_calibrator_args(
                image_path=args.image,
                window_title=args.window,
                monitor_index=args.monitor,
            )
            launch_calibrator(
                image_path=args.image,
                window_title=args.window,
                monitor_index=args.monitor,
                output_dir=args.output_dir,
            )
        except (FileNotFoundError, LookupError, ValueError, TypeError) as exc:
            print(f"Calibrate error: {exc}", file=sys.stderr)
            return 2
        return 0

    flow: dict[str, Any] | None = None
    target: dict[str, Any] = {}
    window_title = getattr(args, "window", None)
    explicit_hwnd: int | None = None
    if getattr(args, "hwnd", None):
        try:
            explicit_hwnd = parse_hwnd(args.hwnd)
        except ValueError as exc:
            print(f"Invalid --hwnd: {exc}", file=sys.stderr)
            return 2

    if args.command == "flow":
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

    monitor_index = getattr(args, "monitor", None)
    if monitor_index is None:
        monitor_index = int(target.get("monitor", 1)) if target.get("monitor") is not None else 1

    trace_dir = getattr(args, "trace_dir", None)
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
    if args.command in {"run", "flow"}:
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
            if args.command == "play":
                from pc_control.playbook import PlaybookError, PlaybookRunner, parse_cli_vars

                cli_vars = parse_cli_vars(args.var)
                runner = PlaybookRunner(
                    controller=controller,
                    ocr=ocr,
                    config=config,
                    default_vlm_fallback=args.vlm_fallback,
                )
                runner.run(args.playbook, cli_vars=cli_vars, start_step=args.from_step)
                return 0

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

            if args.command == "flow":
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
    except RuntimeError as exc:
        if exc.__class__.__name__ == "PlaybookError":
            print(f"Playbook error: {exc}", file=sys.stderr)
            return 2
        raise


if __name__ == "__main__":
    raise SystemExit(main())
