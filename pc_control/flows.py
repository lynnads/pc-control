"""Deterministic YAML/JSON flow runner for repetitive desktop workflows."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Callable

from pc_control.controller import EmergencyStopError
from pc_control.screen import MonitorInfo
from pc_control.vision import find_text_matches, match_template


class FlowError(RuntimeError):
    """Raised when a flow file is invalid or a flow step fails."""


def load_flow(path: str | Path) -> dict[str, Any]:
    """Load a YAML or JSON flow definition and validate its basic shape."""
    flow_path = Path(path)
    try:
        text = flow_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise FlowError(f"Cannot read flow file {str(flow_path)!r}: {exc}") from exc

    suffix = flow_path.suffix.lower()
    if suffix in {".yaml", ".yml"}:
        try:
            import yaml
        except ImportError as exc:  # pragma: no cover - dependency is declared
            raise FlowError(
                "PyYAML is required to load .yaml/.yml flows (pip install pyyaml) or use .json"
            ) from exc
        try:
            data = yaml.safe_load(text)
        except Exception as exc:
            raise FlowError(f"Invalid YAML in {flow_path}: {exc}") from exc
    else:
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise FlowError(f"Invalid JSON in {flow_path}: {exc}") from exc

    if not isinstance(data, dict):
        raise FlowError("Flow root must be a mapping/object")
    steps = data.get("steps")
    if not isinstance(steps, list) or not steps:
        raise FlowError("Flow must contain a non-empty 'steps' list")
    return data


def flow_uses_action(flow: dict[str, Any], action: str) -> bool:
    """Recursively check whether a flow contains a step with the given action."""
    wanted = action.strip().lower()

    def _scan(steps: Any) -> bool:
        if not isinstance(steps, list):
            return False
        for step in steps:
            if not isinstance(step, dict):
                continue
            if str(step.get("action", "")).strip().lower() == wanted:
                return True
            for key in ("steps", "then", "else"):
                if _scan(step.get(key)):
                    return True
        return False

    return _scan(flow.get("steps"))


class FlowRunner:
    """Execute deterministic flow steps through an AutomationAgent."""

    _SIMPLE_ACTIONS = frozenset({"click", "type_text", "hotkey", "scroll", "drag", "wait"})
    _COORDINATE_ACTIONS = frozenset({"click", "scroll", "drag"})

    def __init__(self, agent: Any, flow: dict[str, Any]) -> None:
        self.agent = agent
        self.flow = flow
        self.history: list[str] = []

    def run(self) -> list[str]:
        """Execute all top-level steps and return the step log history."""
        self._run_steps(self.flow.get("steps", []), depth=0, prefix="")
        return self.history

    # --- perception helpers ------------------------------------------------
    def _sleep(self, seconds: float) -> None:
        if seconds > 0 and not self.agent.config.dry_run:
            self.agent.controller.wait(seconds)

    def _text_present(self, query: str, exact: bool = False) -> bool:
        img, monitor, hwnd = self.agent._capture(focus_window_flag=False)
        elements = self.agent._perceive(img, monitor, hwnd)
        return bool(find_text_matches(elements, query, exact=exact))

    def _template_present(self, template: str, threshold: float = 0.85) -> bool:
        img, _, _ = self.agent._capture(focus_window_flag=False)
        return bool(match_template(img, template, threshold=threshold, max_results=1))

    def _wait_until(
        self,
        condition: Callable[[], bool],
        timeout: float,
        interval: float,
    ) -> bool:
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            self.agent.controller.check_stop()
            if condition():
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            self.agent.controller.wait(min(max(0.05, interval), remaining))

    # --- execution ---------------------------------------------------------
    def _run_steps(self, steps: Any, depth: int, prefix: str = "") -> None:
        if depth > 8:
            raise FlowError("Flow nesting is too deep (max 8 levels)")
        if not isinstance(steps, list):
            raise FlowError(f"Expected a list of steps, got {type(steps).__name__}")
        for index, step in enumerate(steps, start=1):
            self.agent.controller.check_stop()
            step_id = f"{prefix}.{index}" if prefix else str(index)
            if not isinstance(step, dict):
                raise FlowError(
                    f"Step {step_id} must be a mapping, got {type(step).__name__}"
                )
            try:
                log_line = self._execute_step(step, depth, step_id)
            except EmergencyStopError:
                raise
            except Exception as exc:
                if step.get("optional") or step.get("continue_on_error"):
                    line = f"[Flow {step_id}] SKIP ({step.get('action')}): {exc}"
                    self.history.append(line)
                    print(line, flush=True)
                    continue
                raise
            self.history.append(log_line)
            print(log_line, flush=True)

    def _execute_step(self, step: dict[str, Any], depth: int, step_id: str) -> str:
        action = str(step.get("action", "")).strip().lower()
        delay = float(step.get("delay", 0) or 0)
        line = self._perform(step, action, depth, step_id)
        self._sleep(delay)
        return line

    def _perform(
        self,
        step: dict[str, Any],
        action: str,
        depth: int,
        step_id: str,
    ) -> str:
        if action == "click_text":
            query = str(self._require(step, "query"))
            exact = bool(step.get("exact", False))
            clicks = int(step.get("clicks", 1))
            ok = self.agent.click_text(query, exact=exact, clicks=clicks)
            if not ok:
                raise FlowError(f"Text not found: {query!r}")
            return f"[Flow {step_id}] click_text {query!r}"

        if action == "click_template":
            template = str(self._require(step, "template"))
            threshold = float(step.get("threshold", 0.85))
            clicks = int(step.get("clicks", 1))
            ok = self.agent.click_template(template, threshold=threshold, clicks=clicks)
            if not ok:
                raise FlowError(f"Template not found: {template!r}")
            return f"[Flow {step_id}] click_template {template!r}"

        if action in {"wait_text", "wait_template"}:
            timeout = float(step.get("timeout", 5.0))
            interval = float(step.get("interval", 0.5))
            if action == "wait_text":
                query = str(self._require(step, "query"))
                exact = bool(step.get("exact", False))
                ok = self._wait_until(
                    lambda: self._text_present(query, exact),
                    timeout,
                    interval,
                )
                if not ok:
                    raise FlowError(
                        f"wait_text timed out after {timeout:g}s: {query!r}"
                    )
                return f"[Flow {step_id}] wait_text {query!r} ok"
            template = str(self._require(step, "template"))
            threshold = float(step.get("threshold", 0.85))
            ok = self._wait_until(
                lambda: self._template_present(template, threshold),
                timeout,
                interval,
            )
            if not ok:
                raise FlowError(
                    f"wait_template timed out after {timeout:g}s: {template!r}"
                )
            return f"[Flow {step_id}] wait_template {template!r} ok"

        if action in self._SIMPLE_ACTIONS:
            decision, monitor = self._build_decision(step, action)
            _done, log_line = self.agent.execute_action(decision, [], monitor)
            return f"[Flow {step_id}] {log_line}"

        if action == "log":
            message = str(step.get("message", ""))
            return f"[Flow {step_id}] LOG {message}"

        if action == "loop":
            return self._run_loop(step, depth, step_id)

        if action in {"if_text", "if_template"}:
            if action == "if_text":
                query = str(self._require(step, "query"))
                exact = bool(step.get("exact", False))
                present = self._text_present(query, exact)
                label = f"text {query!r}"
            else:
                template = str(self._require(step, "template"))
                threshold = float(step.get("threshold", 0.85))
                present = self._template_present(template, threshold)
                label = f"template {template!r}"
            branch = step.get("then", []) if present else step.get("else", [])
            self._run_steps(branch or [], depth + 1, prefix=step_id)
            return f"[Flow {step_id}] {action} {label} -> {'then' if present else 'else'}"

        if action == "run_task":
            goal = str(self._require(step, "goal"))
            history = self.agent.run_task(goal)
            return f"[Flow {step_id}] run_task -> {history[-1] if history else 'no steps'}"

        raise FlowError(f"Unknown flow action: {action!r}")

    def _run_loop(self, step: dict[str, Any], depth: int, step_id: str) -> str:
        body = step.get("steps", [])
        if not isinstance(body, list) or not body:
            raise FlowError("loop requires a non-empty 'steps' list")
        interval = float(step.get("interval", 0) or 0)
        max_iterations = max(1, int(step.get("max_iterations", 50)))

        if "while_text" in step:
            query = str(step["while_text"])
            exact = bool(step.get("exact", False))
            for _ in range(max_iterations):
                self.agent.controller.check_stop()
                if not self._text_present(query, exact):
                    break
                self._run_steps(body, depth + 1, prefix=step_id)
                self._sleep(interval)
            return f"[Flow {step_id}] loop while_text {query!r}"

        if "until_text" in step:
            query = str(step["until_text"])
            exact = bool(step.get("exact", False))
            for _ in range(max_iterations):
                self.agent.controller.check_stop()
                self._run_steps(body, depth + 1, prefix=step_id)
                if self._text_present(query, exact):
                    break
                self._sleep(interval)
            return f"[Flow {step_id}] loop until_text {query!r}"

        times = max(0, int(step.get("times", 1)))
        for _ in range(times):
            self.agent.controller.check_stop()
            self._run_steps(body, depth + 1, prefix=step_id)
            self._sleep(interval)
        return f"[Flow {step_id}] loop x{times}"

    def _build_decision(
        self,
        step: dict[str, Any],
        action: str,
    ) -> tuple[dict[str, Any], MonitorInfo]:
        reason = str(step.get("reason", f"flow {action}"))
        if action == "click":
            decision: dict[str, Any] = {
                "action": "click",
                "nx": self._require(step, "nx"),
                "ny": self._require(step, "ny"),
                "button": str(step.get("button", "left")),
                "clicks": int(step.get("clicks", 1)),
                "reason": reason,
            }
        elif action == "type_text":
            decision = {
                "action": "type_text",
                "text": str(self._require(step, "text")),
                "press_enter": bool(step.get("press_enter", False)),
                "reason": reason,
            }
        elif action == "hotkey":
            keys = step.get("keys")
            if isinstance(keys, str):
                keys = [keys]
            if not isinstance(keys, list) or not keys:
                raise FlowError("hotkey requires a non-empty 'keys' list")
            decision = {
                "action": "hotkey",
                "keys": [str(k) for k in keys],
                "reason": reason,
            }
        elif action == "scroll":
            decision = {
                "action": "scroll",
                "nx": float(step.get("nx", 500)),
                "ny": float(step.get("ny", 500)),
                "amount": int(self._require(step, "amount")),
                "reason": reason,
            }
        elif action == "drag":
            decision = {
                "action": "drag",
                "start_nx": self._require(step, "start_nx"),
                "start_ny": self._require(step, "start_ny"),
                "end_nx": self._require(step, "end_nx"),
                "end_ny": self._require(step, "end_ny"),
                "reason": reason,
            }
        else:  # wait
            decision = {
                "action": "wait",
                "seconds": float(step.get("seconds", 1.0)),
                "reason": reason,
            }

        if action in self._COORDINATE_ACTIONS:
            _img, monitor, _hwnd = self.agent._capture(focus_window_flag=False)
        else:
            monitor = MonitorInfo(index=-1, left=0, top=0, width=1, height=1)
        return decision, monitor

    @staticmethod
    def _require(step: dict[str, Any], key: str) -> Any:
        if key not in step or step[key] is None:
            raise FlowError(
                f"Step action {step.get('action')!r} requires field {key!r}"
            )
        return step[key]
