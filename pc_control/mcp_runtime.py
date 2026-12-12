"""MCP business runtime for pc-control (no `mcp` SDK dependency).

`MCPRuntime` wraps read-only perception, atomic (policy-guarded, scheduler-
serialized) physical write actions, playbook execution, multi-window background
jobs, and emergency stop control into a single injectable facade. The official
MCP protocol adapter lives in `pc_control.mcp_server` and forwards to this class,
so the entire runtime is importable and unit-testable without the `mcp` package.
"""

from __future__ import annotations

from dataclasses import dataclass, asdict
import threading
import time
import uuid
from typing import Any, Callable, Sequence

from PIL import Image

from pc_control.agent import AgentConfig
from pc_control.controller import InputController
from pc_control.mcp_policy import (
    MCPPolicyConfig,
    MCPPolicyEngine,
    PolicyViolationError,
)
from pc_control.multi_window import (
    IOPriority,
    MultiWindowEngine,
    PriorityIOScheduler,
    load_multi_window_config,
)
from pc_control.screen import (
    MonitorInfo,
    capture_screen,
    capture_window,
    find_windows,
    image_to_base64,
    normalized_to_screen,
)
from pc_control.vision import (
    LocalOCR,
    TextElement,
    annotate_som,
    find_text_matches,
    match_template,
    merge_elements,
)


@dataclass
class _Job:
    """Background multi-window orchestration job."""

    job_id: str
    engine: Any
    stop_event: threading.Event
    thread: threading.Thread


class MCPRuntime:
    """Dependency-injectable runtime backing every MCP tool."""

    def __init__(
        self,
        controller: InputController | None = None,
        ocr: LocalOCR | None = None,
        uia: Any | None = None,
        vlm: Any | None = None,
        scheduler: PriorityIOScheduler | None = None,
        policy: MCPPolicyEngine | None = None,
        stop_event: threading.Event | None = None,
        config: AgentConfig | None = None,
        owns_resources: bool = True,
    ) -> None:
        self.stop_event = stop_event if stop_event is not None else threading.Event()
        self.config = config or AgentConfig()
        self.policy = policy or MCPPolicyEngine(MCPPolicyConfig())
        self.scheduler = scheduler or PriorityIOScheduler()
        self._owns_scheduler = scheduler is None
        self._owns_controller = controller is None

        if controller is not None:
            self.controller = controller
        else:
            self.controller = InputController(stop_event=self.stop_event)

        self._ocr = ocr
        self._uia = uia
        self._owns_ocr = ocr is None
        self._owns_uia = uia is None
        self.vlm = vlm
        self.owns_resources = owns_resources

        self._jobs: dict[str, _Job] = {}
        self._jobs_lock = threading.Lock()

    # ------------------------------------------------------------------ #
    # Lazy resource accessors
    # ------------------------------------------------------------------ #
    @property
    def ocr(self) -> LocalOCR:
        if self._ocr is None:
            self._ocr = LocalOCR()
        return self._ocr

    @property
    def uia(self) -> Any:
        if self._uia is None:
            from pc_control.uia import UIAutomationDetector

            self._uia = UIAutomationDetector()
        return self._uia

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #
    def close(self) -> None:
        """Stop background jobs and release owned resources."""
        with self._jobs_lock:
            jobs = list(self._jobs.values())
        for job in jobs:
            job.stop_event.set()
        for job in jobs:
            if job.thread.is_alive():
                job.thread.join(timeout=2.0)
        with self._jobs_lock:
            self._jobs.clear()
        if self._owns_scheduler:
            try:
                self.scheduler.shutdown()
            except Exception:  # noqa: BLE001 - closing must never raise
                pass

    def __enter__(self) -> "MCPRuntime":
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    # ------------------------------------------------------------------ #
    # Internal helpers
    # ------------------------------------------------------------------ #
    def _guard_window(self, window: str | None) -> None:
        self.policy.check_window(window)

    def _target_region(
        self, window: str | None
    ) -> tuple[Image.Image, MonitorInfo, int | None, str | None]:
        """Capture the target window (title substring) or the configured monitor."""
        if window:
            img, monitor, win = capture_window(window, focus=False)
            return img, monitor, win.hwnd, win.title
        img, monitor = capture_screen(self.config.monitor_index)
        return img, monitor, None, None

    def _monitor_only(
        self, window: str | None
    ) -> tuple[MonitorInfo, int | None, str | None]:
        """Resolve monitor bounds without needing the full screenshot."""
        if window:
            _, monitor, win = capture_window(window, focus=False)
            return monitor, win.hwnd, win.title
        _, monitor = capture_screen(self.config.monitor_index)
        return monitor, None, None

    def _perceive(
        self,
        image: Image.Image,
        monitor: MonitorInfo,
        hwnd: int | None,
        use_uia: bool = True,
        force_ocr: bool = False,
    ) -> list[TextElement]:
        uia_els: list[TextElement] = []
        if use_uia:
            try:
                uia_els = self.uia.detect(monitor, hwnd=hwnd)
            except Exception:  # noqa: BLE001 - UIA is best-effort
                uia_els = []
        if uia_els and not force_ocr:
            return uia_els
        ocr_els = self.ocr.detect(image, min_confidence=self.config.min_ocr_conf)
        if uia_els:
            return merge_elements(uia_els, ocr_els)
        return ocr_els

    def _run_write(
        self,
        tool_name: str,
        args: dict[str, Any],
        *,
        window_title: str | None,
        hwnd: int | None,
        action_fn: Callable[[], Any],
        dry_run: bool = False,
        priority: IOPriority = IOPriority.P1_LEADER,
        focus_before_act: bool = True,
    ) -> dict[str, Any]:
        """Apply policy + stop guards, serialize through the scheduler, then audit."""
        start = time.perf_counter()
        effective_dry = bool(dry_run or self.policy.config.dry_run)

        try:
            self.policy.check_window(window_title)
        except PolicyViolationError as exc:
            self.policy.record_audit(
                tool_name, args, False, str(exc),
                (time.perf_counter() - start) * 1000.0, window_title,
            )
            raise
        try:
            self.policy.check_rate_limit()
        except PolicyViolationError as exc:
            self.policy.record_audit(
                tool_name, args, False, str(exc),
                (time.perf_counter() - start) * 1000.0, window_title,
            )
            raise

        if self.stop_event.is_set():
            reason = "emergency_stop_active"
            self.policy.record_audit(
                tool_name, args, False, reason,
                (time.perf_counter() - start) * 1000.0, window_title,
            )
            return {"ok": False, "status": "stopped", "reason": reason}

        def guarded_action() -> Any:
            if effective_dry:
                return None
            return action_fn()

        try:
            result = self.scheduler.submit_sync(
                priority,
                window_title or "mcp",
                hwnd,
                guarded_action,
                focus_before_act=focus_before_act,
                dry_run=effective_dry,
            )
        except Exception as exc:  # noqa: BLE001 - audit then propagate to the tool
            self.policy.record_audit(
                tool_name, args, False, f"{type(exc).__name__}: {exc}",
                (time.perf_counter() - start) * 1000.0, window_title,
            )
            raise
        self.policy.record_audit(
            tool_name, args, True, "ok",
            (time.perf_counter() - start) * 1000.0, window_title,
        )
        return {
            "ok": True,
            "status": "dry_run" if effective_dry else "executed",
            "result": result,
        }

    # ------------------------------------------------------------------ #
    # Read-only perception
    # ------------------------------------------------------------------ #
    def list_windows(self, title_filter: str | None = None) -> list[dict[str, Any]]:
        """Return visible desktop windows, optionally filtered by title substring."""
        windows = find_windows(title_filter or "", visible_only=True)
        return [
            {
                "hwnd": int(w.hwnd),
                "title": w.title,
                "left": int(w.left),
                "top": int(w.top),
                "width": int(w.width),
                "height": int(w.height),
                "is_minimized": bool(w.is_minimized),
            }
            for w in windows
        ]

    def observe_screen(
        self,
        window: str | None = None,
        monitor: int = 1,
        use_uia: bool = True,
        force_ocr: bool = False,
        include_image: bool = False,
        max_width: int = 1024,
    ) -> dict[str, Any]:
        """Capture and describe the target region with normalized (0..1000) element boxes."""
        if window:
            img, mon, hwnd, title = self._target_region(window)
        else:
            img, mon = capture_screen(monitor)
            hwnd, title = None, None

        elements = self._perceive(img, mon, hwnd, use_uia=use_uia, force_ocr=force_ocr)
        width = max(1, int(mon.width) - 1)
        height = max(1, int(mon.height) - 1)

        described: list[dict[str, Any]] = []
        for el in elements:
            x1, y1, x2, y2 = el.bbox
            cx, cy = el.center
            described.append(
                {
                    "index": int(el.index),
                    "text": el.text,
                    "confidence": round(float(el.confidence), 4),
                    "control_type": el.control_type,
                    "source": el.source,
                    "bbox_norm": [
                        round(x1 / width * 1000),
                        round(y1 / height * 1000),
                        round(x2 / width * 1000),
                        round(y2 / height * 1000),
                    ],
                    "center_norm": [
                        round(cx / width * 1000),
                        round(cy / height * 1000),
                    ],
                }
            )

        payload: dict[str, Any] = {
            "window": title,
            "hwnd": hwnd,
            "monitor": asdict(mon),
            "elements": described,
        }
        if include_image:
            annotated = annotate_som(img, elements)
            b64, scale = image_to_base64(annotated, fmt="JPEG", max_width=max_width)
            payload["image_b64"] = b64
            payload["image_scale"] = scale
        return payload

    def locate_target(
        self,
        query: str | None = None,
        template: str | None = None,
        window: str | None = None,
        exact: bool = False,
        threshold: float = 0.85,
    ) -> dict[str, Any]:
        """Locate (but never click) a text or template target; return normalized coords."""
        img, mon, hwnd, _title = self._target_region(window)
        elements: list[TextElement] = []

        if template:
            matches = match_template(img, template, threshold=threshold, max_results=1)
            if not matches:
                return {"found": False, "reason": "template_not_found", "template": template}
            target = matches[0]
        elif query is not None:
            elements = self._perceive(img, mon, hwnd)
            matches = find_text_matches(elements, query, exact=exact)
            if not matches:
                return {"found": False, "reason": "text_not_found", "query": query}
            target = matches[0]
        else:
            raise ValueError("locate_target requires either 'query' or 'template'.")

        width = max(1, int(mon.width) - 1)
        height = max(1, int(mon.height) - 1)
        cx, cy = target.center
        return {
            "found": True,
            "nx": round(cx / width * 1000),
            "ny": round(cy / height * 1000),
            "confidence": round(float(target.confidence), 4),
            "text": target.text,
            "source": target.source,
        }

    def list_skills(
        self,
        db_path: str,
        task: str | None = None,
        window_role: str | None = None,
    ) -> dict[str, Any]:
        """Return distilled skills and cache statistics from a SkillCache database."""
        from pc_control.skill_cache import SkillCache

        with SkillCache(db_path) as cache:
            records = cache.list_skills(task=task, window_role=window_role)
            stats = cache.stats()
        return {
            "stats": stats,
            "skills": [
                {
                    "skill_id": int(r.skill_id),
                    "task": r.task_signature,
                    "window_role": r.window_role,
                    "action": str(r.action_json.get("action", "")),
                    "hit_count": int(r.hit_count),
                    "fail_count": int(r.fail_count),
                }
                for r in records
            ],
        }

    # ------------------------------------------------------------------ #
    # Atomic write actions
    # ------------------------------------------------------------------ #
    def click_text(
        self,
        query: str,
        exact: bool = False,
        clicks: int = 1,
        button: str = "left",
        window: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Locate the given text and click it (policy + scheduler guarded)."""
        self._guard_window(window)
        img, mon, hwnd, title = self._target_region(window)
        elements = self._perceive(img, mon, hwnd)
        matches = find_text_matches(elements, query, exact=exact)
        if not matches:
            return {"ok": False, "status": "not_found", "reason": f"no text match for {query!r}"}
        target = matches[0]
        sx = mon.left + target.center[0]
        sy = mon.top + target.center[1]

        def action() -> None:
            self.controller.click(sx, sy, button=button, clicks=clicks)

        result = self._run_write(
            "click_text",
            {"query": query, "exact": exact, "clicks": clicks, "button": button},
            window_title=title or window,
            hwnd=hwnd,
            action_fn=action,
            dry_run=dry_run,
        )
        result.update({"text": target.text, "element_id": target.index, "screen": [sx, sy]})
        return result

    def click_template(
        self,
        template: str,
        threshold: float = 0.85,
        clicks: int = 1,
        button: str = "left",
        window: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Match an icon template via OpenCV and click its center."""
        self._guard_window(window)
        img, mon, hwnd, title = self._target_region(window)
        matches = match_template(img, template, threshold=threshold, max_results=1)
        if not matches:
            return {"ok": False, "status": "not_found", "reason": "template_not_found"}
        target = matches[0]
        sx = mon.left + target.center[0]
        sy = mon.top + target.center[1]

        def action() -> None:
            self.controller.click(sx, sy, button=button, clicks=clicks)

        result = self._run_write(
            "click_template",
            {"template": template, "threshold": threshold, "clicks": clicks, "button": button},
            window_title=title or window,
            hwnd=hwnd,
            action_fn=action,
            dry_run=dry_run,
        )
        result.update({"screen": [sx, sy], "confidence": float(target.confidence)})
        return result

    def click_normalized(
        self,
        nx: float,
        ny: float,
        clicks: int = 1,
        button: str = "left",
        window: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Click a normalized (0..1000) screen coordinate."""
        self._guard_window(window)
        mon, hwnd, title = self._monitor_only(window)
        sx, sy = normalized_to_screen(nx, ny, mon)

        def action() -> None:
            self.controller.click(sx, sy, button=button, clicks=clicks)

        result = self._run_write(
            "click_normalized",
            {"nx": nx, "ny": ny, "clicks": clicks, "button": button},
            window_title=title or window,
            hwnd=hwnd,
            action_fn=action,
            dry_run=dry_run,
        )
        result.update({"screen": [sx, sy]})
        return result

    def type_text(
        self,
        text: str,
        press_enter: bool = False,
        window: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Type arbitrary text into the currently focused control."""
        self._guard_window(window)
        hwnd: int | None = None
        title: str | None = window
        focus_before_act = False
        if window:
            _mon, hwnd, actual_title = self._monitor_only(window)
            title = actual_title or window
            # Re-check the real window title before focusing/activating it.
            self.policy.check_window(actual_title)
            focus_before_act = True

        def action() -> None:
            self.controller.type_text(text, press_enter=press_enter)

        return self._run_write(
            "type_text",
            {"text": text, "press_enter": press_enter},
            window_title=title,
            hwnd=hwnd,
            action_fn=action,
            dry_run=dry_run,
            focus_before_act=focus_before_act,
        )

    def press_hotkey(
        self,
        keys: Sequence[str],
        window: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Press a key combination (dangerous combinations are policy-guarded)."""
        self._guard_window(window)
        key_list = [str(k) for k in keys]
        hwnd: int | None = None
        title: str | None = window
        focus_before_act = False
        if window:
            _mon, hwnd, actual_title = self._monitor_only(window)
            title = actual_title or window
            self.policy.check_window(actual_title)
            focus_before_act = True

        try:
            self.policy.check_hotkey(key_list)
        except PolicyViolationError as exc:
            self.policy.record_audit(
                "press_hotkey", {"keys": key_list}, False, str(exc), 0.0, title
            )
            raise

        def action() -> None:
            self.controller.hotkey(*key_list)

        return self._run_write(
            "press_hotkey",
            {"keys": key_list},
            window_title=title,
            hwnd=hwnd,
            action_fn=action,
            dry_run=dry_run,
            focus_before_act=focus_before_act,
        )

    def scroll(
        self,
        amount: int,
        nx: float | None = None,
        ny: float | None = None,
        window: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Scroll by `amount` at an optional normalized anchor coordinate."""
        self._guard_window(window)
        sx: int | None = None
        sy: int | None = None
        hwnd: int | None = None
        title: str | None = window
        if nx is not None and ny is not None:
            mon, hwnd, title = self._monitor_only(window)
            sx, sy = normalized_to_screen(nx, ny, mon)

        def action() -> None:
            self.controller.scroll(amount, x=sx, y=sy)

        result = self._run_write(
            "scroll",
            {"amount": amount, "nx": nx, "ny": ny},
            window_title=title,
            hwnd=hwnd,
            action_fn=action,
            dry_run=dry_run,
            focus_before_act=False,
        )
        if sx is not None and sy is not None:
            result["screen"] = [sx, sy]
        return result

    # ------------------------------------------------------------------ #
    # Orchestration & emergency stop
    # ------------------------------------------------------------------ #
    def run_playbook(
        self,
        playbook_path: str,
        vars: dict[str, Any] | None = None,
        window: str | None = None,
        from_step: int = 1,
        dry_run: bool = False,
        vlm_fallback: bool = False,
    ) -> dict[str, Any]:
        """Execute a YAML/JSON playbook through the shared controller/OCR stack."""
        self.policy.check_window(window)
        self.policy.check_rate_limit()
        if self.stop_event.is_set():
            return {"ok": False, "status": "stopped", "reason": "emergency_stop_active"}

        from pc_control.playbook import PlaybookRunner

        config = AgentConfig(
            dry_run=bool(dry_run or self.policy.config.dry_run),
            window_title=window,
            monitor_index=self.config.monitor_index,
            use_uia=self.config.use_uia,
        )
        runner = PlaybookRunner(
            controller=self.controller,
            ocr=self.ocr,
            config=config,
            uia=self.uia if config.use_uia else None,
            vlm=self.vlm,
            default_vlm_fallback=vlm_fallback,
        )
        history = runner.run(playbook_path, cli_vars=vars, start_step=from_step)
        self.policy.record_audit(
            "run_playbook", {"playbook_path": playbook_path}, True, "ok", 0.0, window
        )
        return {"ok": True, "status": "executed", "history": history}

    def multi_window_start(
        self,
        config_path: str,
        max_cycles: int | None = None,
        dry_run: bool = False,
        trace_dir: str | None = None,
    ) -> dict[str, Any]:
        """Start a multi-window orchestration job in a background daemon thread."""
        if self.stop_event.is_set():
            return {"ok": False, "status": "stopped", "reason": "emergency_stop_active"}
        _meta, profiles = load_multi_window_config(config_path)
        start = time.perf_counter()
        # Validate every target window against the policy before any thread starts.
        for profile in profiles:
            pattern = getattr(profile, "title_pattern", None)
            try:
                self.policy.check_window(pattern)
            except PolicyViolationError as exc:
                self.policy.record_audit(
                    "multi_window_start", {"config_path": config_path}, False, str(exc),
                    (time.perf_counter() - start) * 1000.0, pattern,
                )
                raise
        try:
            self.policy.check_rate_limit()
        except PolicyViolationError as exc:
            self.policy.record_audit(
                "multi_window_start", {"config_path": config_path}, False, str(exc),
                (time.perf_counter() - start) * 1000.0, None,
            )
            raise
        engine = MultiWindowEngine(
            profiles=profiles,
            controller=self.controller,
            ocr=self.ocr,
            vlm=self.vlm,
            dry_run=bool(dry_run or self.policy.config.dry_run),
            trace_dir=trace_dir,
            max_cycles=max_cycles,
        )
        job_id = uuid.uuid4().hex
        job_stop = threading.Event()

        def _worker() -> None:
            try:
                engine.run(stop_event=job_stop)
            except Exception:  # noqa: BLE001 - job failures are captured via status
                pass

        thread = threading.Thread(target=_worker, name=f"mcp-multi-{job_id[:8]}", daemon=True)
        job = _Job(job_id=job_id, engine=engine, stop_event=job_stop, thread=thread)
        with self._jobs_lock:
            self._jobs[job_id] = job
        thread.start()
        self.policy.record_audit(
            "multi_window_start", {"config_path": config_path}, True, "ok", 0.0, None
        )
        return {"ok": True, "status": "started", "job_id": job_id}

    def multi_window_status(self, job_id: str | None = None) -> dict[str, Any]:
        """Report liveness and metrics for one or all background jobs."""
        with self._jobs_lock:
            jobs = (
                {job_id: self._jobs[job_id]}
                if job_id is not None and job_id in self._jobs
                else dict(self._jobs)
            )
        if job_id is not None and job_id not in self._jobs:
            return {"ok": False, "status": "not_found", "job_id": job_id}
        reports = []
        for jid, job in jobs.items():
            metrics = getattr(job.engine, "metrics", None)
            reports.append(
                {
                    "job_id": jid,
                    "alive": job.thread.is_alive(),
                    "cycles": int(getattr(metrics, "cycles", 0) or 0),
                    "metrics": {
                        "completed_io_count": int(getattr(metrics, "completed_io_count", 0) or 0),
                        "io_conflict_count": int(getattr(metrics, "io_conflict_count", 0) or 0),
                        "small_brain_hits": int(getattr(metrics, "small_brain_hits", 0) or 0),
                        "big_brain_calls": int(getattr(metrics, "big_brain_calls", 0) or 0),
                        "avg_perceive_ms": float(getattr(metrics, "avg_perceive_ms", 0.0) or 0.0),
                    },
                }
            )
        if job_id is not None:
            return {"ok": True, "job": reports[0]}
        return {"ok": True, "jobs": reports}

    def multi_window_stop(self, job_id: str | None = None) -> dict[str, Any]:
        """Signal one (or all) background jobs to stop and join their threads."""
        with self._jobs_lock:
            targets = (
                [job_id]
                if job_id is not None and job_id in self._jobs
                else ([] if job_id is not None else list(self._jobs))
            )
            if job_id is not None and job_id not in self._jobs:
                return {"ok": False, "status": "not_found", "job_id": job_id}
            jobs = [self._jobs[jid] for jid in targets]
        for job in jobs:
            job.stop_event.set()
        for job in jobs:
            if job.thread.is_alive():
                job.thread.join(timeout=2.0)
        with self._jobs_lock:
            for jid in targets:
                self._jobs.pop(jid, None)
        self.policy.record_audit(
            "multi_window_stop", {"job_id": job_id}, True, "ok", 0.0, None
        )
        return {"ok": True, "status": "stopped", "stopped": targets}

    def emergency_stop(self, action: str = "status") -> dict[str, Any]:
        """Trigger / reset / inspect the global emergency stop state."""
        act = str(action).strip().lower()
        if act == "trigger":
            self.stop_event.set()
            try:
                self.scheduler.pause_all()
            except Exception:  # noqa: BLE001
                pass
            with self._jobs_lock:
                jobs = list(self._jobs.values())
            for job in jobs:
                job.stop_event.set()
        elif act == "reset":
            self.stop_event.clear()
            try:
                self.scheduler.resume_all()
            except Exception:  # noqa: BLE001
                pass
        elif act != "status":
            raise ValueError(f"Unknown emergency_stop action: {action!r}")

        return {
            "stopped": self.stop_event.is_set(),
            "paused": bool(self.scheduler.is_paused),
            "pending": int(self.scheduler.pending_count()),
        }
