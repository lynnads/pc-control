"""YAML/JSON hybrid playbook engine: local fast-path, conditional waits, flow control, and VLM synergy."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import re
import time
from typing import Any, Callable

from PIL import Image
import yaml

from pc_control.agent import AgentConfig, AutomationAgent
from pc_control.controller import InputController
from pc_control.screen import (
    _SYSTEM_OVERLAY_TITLES,
    TRANSIENT_SHELL_TITLES,
    MonitorInfo,
    WindowInfo,
    capture_screen,
    capture_window,
    find_windows,
    focus_window,
    rank_app_fallback_windows,
    split_dynamic_window_title,
)
from pc_control.uia import UIAutomationDetector
from pc_control.vision import (
    LocalOCR,
    TextElement,
    VLMClient,
    annotate_som,
    find_text_matches,
    is_low_texture_image,
    match_template,
    merge_elements,
    strip_icon_glyphs,
)

_VAR_TOKEN_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_FULL_VAR_RE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")
_NESTED_STEP_KEYS = frozenset({"then", "else", "steps", "until_text", "until_template"})


class PlaybookError(RuntimeError):
    """Raised when a playbook is malformed, references missing variables, or aborts on failure."""


def parse_cli_vars(pairs: list[str] | None) -> dict[str, str]:
    """Parse CLI `--var KEY=VALUE` arguments while preserving exact string values."""
    parsed: dict[str, str] = {}
    for item in pairs or []:
        if "=" not in item:
            raise PlaybookError(f"Invalid --var format {item!r}; expected KEY=VALUE.")
        key, value = item.split("=", 1)
        key = key.strip()
        if not key:
            raise PlaybookError(f"Invalid --var key in {item!r}.")
        parsed[key] = value
    return parsed


def render_value(value: Any, variables: dict[str, Any]) -> Any:
    """Recursively substitute `${var}` placeholders using `variables`."""
    if isinstance(value, str):
        full_match = _FULL_VAR_RE.match(value)
        if full_match:
            name = full_match.group(1)
            if name not in variables:
                raise PlaybookError(f"Undefined playbook variable: ${{{name}}}")
            return variables[name]

        def _replace(match: re.Match[str]) -> str:
            name = match.group(1)
            if name not in variables:
                raise PlaybookError(f"Undefined playbook variable: ${{{name}}}")
            return str(variables[name])

        return _VAR_TOKEN_RE.sub(_replace, value)

    if isinstance(value, list):
        return [render_value(item, variables) for item in value]

    if isinstance(value, dict):
        return {k: render_value(v, variables) for k, v in value.items()}

    return value


def _render_step(step: dict[str, Any], variables: dict[str, Any]) -> dict[str, Any]:
    """Render a single step's fields dynamically while keeping nested block steps unrendered."""
    rendered: dict[str, Any] = {}
    for key, val in step.items():
        if key in _NESTED_STEP_KEYS:
            rendered[key] = val
        else:
            rendered[key] = render_value(val, variables)
    return rendered


def load_playbook(path: str | Path) -> dict[str, Any]:
    """Load and validate a YAML or JSON playbook file."""
    pb_path = Path(path)
    if not pb_path.exists():
        raise PlaybookError(f"Playbook file not found: {pb_path}")
    raw_text = pb_path.read_text(encoding="utf-8-sig")
    if pb_path.suffix.lower() == ".json":
        data = json.loads(raw_text)
    else:
        data = yaml.safe_load(raw_text)

    if not isinstance(data, dict):
        raise PlaybookError(f"Playbook root must be a mapping/object: {pb_path}")
    steps = data.get("steps")
    if not isinstance(steps, list) or not steps:
        raise PlaybookError(f"Playbook must define a non-empty 'steps' list: {pb_path}")
    return data


def _ratio_to_screen(rx: float, ry: float, monitor: MonitorInfo) -> tuple[int, int]:
    """Convert [0.0..1.0] window/monitor ratio into physical screen pixel coordinates."""
    cx = max(0.0, min(1.0, float(rx)))
    cy = max(0.0, min(1.0, float(ry)))
    px = monitor.left + round(cx * max(0, monitor.width - 1))
    py = monitor.top + round(cy * max(0, monitor.height - 1))
    return px, py


class PlaybookRunner:
    """Execute hybrid local + conditional + VLM playbooks with trace output."""

    def __init__(
        self,
        controller: InputController,
        ocr: LocalOCR,
        config: AgentConfig | None = None,
        uia: UIAutomationDetector | None = None,
        vlm: VLMClient | None = None,
        vlm_factory: Callable[[], VLMClient] | None = None,
        default_vlm_fallback: bool = False,
    ) -> None:
        self.controller = controller
        self.ocr = ocr
        self.config = config or AgentConfig()
        if uia is not None:
            self.uia: UIAutomationDetector | None = uia
        elif self.config.use_uia:
            self.uia = UIAutomationDetector()
        else:
            self.uia = None
        self._vlm = vlm
        self._vlm_factory = vlm_factory or VLMClient
        self.default_vlm_fallback = default_vlm_fallback

        self.variables: dict[str, Any] = {}
        self.playbook_dir: Path | None = None
        self.default_timeout: float = 3.0
        self.step_delay: float = 0.4
        self.global_vlm_fallback: bool = False
        self._trace_seq: int = 0
        self._focused_window: str | None = None
        self._tab_checked_windows: set[tuple[int, str]] = set()

    def _get_vlm(self) -> VLMClient:
        if self._vlm is None:
            self._vlm = self._vlm_factory()
        return self._vlm

    def _find_target_windows(self, target: str) -> list[WindowInfo]:
        matches = find_windows(target, visible_only=True)
        if matches:
            return matches
        parts = split_dynamic_window_title(target)
        if parts is None:
            return []
        doc_prefix, app_suffix = parts
        app_wins = find_windows(app_suffix, visible_only=True)
        return rank_app_fallback_windows(app_wins, doc_prefix, app_suffix)

    def _open_windows_hint(self, limit: int = 5) -> str:
        wins = [
            w.title
            for w in find_windows("", visible_only=True)
            if w.title not in _SYSTEM_OVERLAY_TITLES
        ]
        if not wins:
            return ""
        return f" (open windows: {', '.join(repr(t) for t in wins[:limit])})"

    def _ensure_window_focused(self, window_title: str | None) -> None:
        if self.config.dry_run or not window_title or self._focused_window == window_title:
            return
        matches = self._find_target_windows(window_title)
        if matches:
            focus_window(matches[0].hwnd)
            self._focused_window = window_title

    def _capture(
        self,
        window_title: str | None = None,
        focus: bool = True,
    ) -> tuple[Image.Image, MonitorInfo, int | None]:
        target_win = window_title if window_title is not None else self.config.window_title
        if target_win:
            img, monitor, win = capture_window(target_win, focus=focus)
            if focus:
                self._focused_window = target_win
            if (
                focus
                and not self.config.dry_run
                and self.uia is not None
                and (win.hwnd, target_win) not in self._tab_checked_windows
            ):
                self._tab_checked_windows.add((win.hwnd, target_win))
                parts = split_dynamic_window_title(target_win)
                if parts is not None:
                    doc_prefix, _ = parts
                    if doc_prefix.lower() not in win.title.lower():
                        uia_els = self.uia.detect(
                            monitor,
                            hwnd=win.hwnd,
                            max_depth=10,
                            max_elements=120,
                            timeout_seconds=0.6,
                        )
                        tab_els = [el for el in uia_els if el.control_type == "TabItem"]
                        tab_matches = find_text_matches(tab_els, doc_prefix)
                        if not tab_matches and " - " in doc_prefix:
                            head = doc_prefix.split(" - ", 1)[0].strip()
                            if head:
                                tab_matches = find_text_matches(tab_els, head)
                        if tab_matches:
                            tab_el = tab_matches[0]
                            sx = monitor.left + tab_el.center[0]
                            sy = monitor.top + tab_el.center[1]
                            self.controller.click(sx, sy, clicks=1)
                            print(
                                f"[Playbook] Switched to tab {tab_el.text!r} in {win.title!r}",
                                flush=True,
                            )
                            self.controller.wait(0.25)
                            img, monitor, win = capture_window(target_win, focus=False)
            return img, monitor, win.hwnd
        img, monitor = capture_screen(self.config.monitor_index)
        return img, monitor, None

    def _perceive(
        self,
        img: Image.Image,
        monitor: MonitorInfo,
        hwnd: int | None,
        use_uia: bool | None = None,
        always_ocr: bool | None = None,
        allow_ocr_fallback: bool = True,
        deep_text: bool = False,
    ) -> tuple[list[TextElement], bool]:
        """Run UIA first and fall back to OCR when UIA is sparse or disabled."""
        uia_enabled = self.config.use_uia if use_uia is None else bool(use_uia)
        force_ocr = self.config.always_ocr if always_ocr is None else bool(always_ocr)
        uia_els: list[TextElement] = []

        if uia_enabled and self.uia is not None:
            if deep_text:
                uia_els = self.uia.detect(
                    monitor,
                    hwnd=hwnd,
                    max_depth=18,
                    max_elements=350,
                    timeout_seconds=1.0,
                    include_text=True,
                )
            else:
                uia_els = self.uia.detect(monitor, hwnd=hwnd)
            if len(uia_els) >= self.config.ocr_fallback_threshold and not force_ocr:
                return uia_els, False

        if not allow_ocr_fallback and uia_els:
            return uia_els, False

        ocr_els = self.ocr.detect(img, min_confidence=self.config.min_ocr_conf)
        merged = merge_elements(uia_els, ocr_els) if uia_els else ocr_els
        return merged, True

    @staticmethod
    def _pick_near_hint(
        matches: list[TextElement],
        query: str,
        monitor: MonitorInfo | None,
        hint_ratio: tuple[float, float] | None,
    ) -> TextElement | None:
        if not matches:
            return None
        if len(matches) == 1 or hint_ratio is None or monitor is None:
            return matches[0]
        q_raw = query.strip().lower()
        q_clean = strip_icon_glyphs(query).lower() or q_raw

        def _is_exact(el: TextElement) -> bool:
            el_raw = el.text.strip().lower()
            el_clean = strip_icon_glyphs(el.text).lower() or el_raw
            return el_raw == q_raw or el_clean == q_clean

        top_exact = _is_exact(matches[0])
        tier = [el for el in matches if _is_exact(el) == top_exact]
        hx = hint_ratio[0] * monitor.width
        hy = hint_ratio[1] * monitor.height
        return min(tier, key=lambda el: (el.center[0] - hx) ** 2 + (el.center[1] - hy) ** 2)

    def _find_text_once(
        self,
        query: str,
        exact: bool = False,
        window_title: str | None = None,
        use_uia: bool | None = None,
        always_ocr: bool | None = None,
        focus: bool = False,
        hint_ratio: tuple[float, float] | None = None,
    ) -> tuple[TextElement | None, Image.Image | None, MonitorInfo | None, list[TextElement]]:
        try:
            img, monitor, hwnd = self._capture(window_title=window_title, focus=focus)
        except LookupError:
            return None, None, None, []
        elements, ocr_ran = self._perceive(
            img, monitor, hwnd, use_uia=use_uia, always_ocr=always_ocr, deep_text=True
        )
        matches = find_text_matches(elements, query, exact=exact)
        if not matches and not ocr_ran:
            ocr_els = self.ocr.detect(img, min_confidence=self.config.min_ocr_conf)
            elements = merge_elements(elements, ocr_els) if elements else ocr_els
            matches = find_text_matches(elements, query, exact=exact)
        picked = self._pick_near_hint(matches, query, monitor, hint_ratio)
        return picked, img, monitor, elements

    def _resolve_template_path(self, template_ref: str) -> Path:
        raw = Path(template_ref)
        if raw.is_absolute() or raw.exists():
            return raw
        if self.playbook_dir is not None:
            candidate = self.playbook_dir / raw
            if candidate.exists():
                return candidate
        return raw

    def _find_template_once(
        self,
        template_ref: str,
        threshold: float = 0.85,
        window_title: str | None = None,
        focus: bool = False,
    ) -> tuple[TextElement | None, Image.Image | None, MonitorInfo | None]:
        tpl_path = self._resolve_template_path(template_ref)
        if not tpl_path.exists():
            raise PlaybookError(f"Template image not found: {tpl_path}")
        try:
            img, monitor, _ = self._capture(window_title=window_title, focus=focus)
        except LookupError:
            return None, None, None
        matches = match_template(img, tpl_path, threshold=threshold, max_results=1)
        return (matches[0] if matches else None), img, monitor

    def _poll_until(
        self,
        probe_fn: Callable[[], tuple[bool, Any]],
        timeout: float,
        poll_interval: float = 0.35,
    ) -> tuple[bool, Any]:
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            self.controller.check_stop()
            ok, payload = probe_fn()
            if ok:
                return True, payload
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False, payload
            self.controller.wait(min(poll_interval, remaining))

    def _click_at(self, sx: int, sy: int, clicks: int = 1, button: str = "left") -> None:
        if self.config.dry_run:
            return
        if button == "left":
            self.controller.click(sx, sy, clicks=clicks)
        else:
            self.controller.click(sx, sy, button=button, clicks=clicks)

    def _save_trace(
        self,
        step_label: str,
        action: str,
        log_line: str,
        img: Image.Image | None = None,
        elements: list[TextElement] | None = None,
        click_local: tuple[int, int] | None = None,
    ) -> None:
        if not self.config.trace_dir:
            return
        self._trace_seq += 1
        out_dir = Path(self.config.trace_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        if img is not None:
            vis = annotate_som(img, elements or [], highlight_point=click_local)
            vis.save(out_dir / f"step_{self._trace_seq:02d}.png")
        record = {
            "seq": self._trace_seq,
            "step": step_label,
            "action": action,
            "log": log_line,
            "click_local": list(click_local) if click_local else None,
        }
        with (out_dir / "trace.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    def _handle_step_failure(
        self,
        step: dict[str, Any],
        reason: str,
        window_title: str | None,
        step_label: str,
        history: list[str],
    ) -> None:
        explicit = str(step.get("on_fail", "")).strip().lower()
        effective = explicit or ("vlm_fallback" if (self.global_vlm_fallback or self.default_vlm_fallback) else "abort")

        if effective == "skip":
            msg = f"[{step_label}] SKIP: {reason}"
            history.append(msg)
            print(msg, flush=True)
            return

        if effective == "vlm_fallback":
            vlm = self._get_vlm()
            fallback_steps = int(step.get("fallback_max_steps", 4))
            sub_cfg = replace(
                self.config,
                window_title=window_title,
                max_steps=fallback_steps,
                trace_dir=None,
            )
            agent = AutomationAgent(
                controller=self.controller,
                ocr=self.ocr,
                vlm=vlm,
                config=sub_cfg,
                uia=self.uia,
            )
            step_desc = step.get("name") or step.get("query") or step.get("template") or step.get("action")
            goal = (
                f"Local step '{step_desc}' failed ({reason}). "
                "Inspect the screen, dismiss any blocking dialog/popup if present, "
                "or perform the equivalent action to satisfy this step, then return done."
            )
            print(f"[{step_label}] Local step failed; invoking VLM fallback...", flush=True)
            vlm_hist = agent.run_task(goal)
            history.extend(vlm_hist)
            if self.config.dry_run or any("DONE:" in entry for entry in vlm_hist):
                ok_msg = f"[{step_label}] VLM_FALLBACK_OK: {reason}"
                history.append(ok_msg)
                print(ok_msg, flush=True)
                return
            raise PlaybookError(f"[{step_label}] VLM fallback did not complete after failure: {reason}")

        raise PlaybookError(f"[{step_label}] {reason}")

    def _execute_step(
        self,
        raw_step: dict[str, Any],
        step_label: str,
        history: list[str],
    ) -> None:
        self.controller.check_stop()
        step = _render_step(raw_step, self.variables)
        action = str(step.get("action", "")).strip().lower()
        if not action:
            raise PlaybookError(f"[{step_label}] Missing 'action' field.")

        window_title = step.get("window", self.config.window_title)
        if (
            isinstance(window_title, str)
            and window_title.strip() in TRANSIENT_SHELL_TITLES
            and not find_windows(window_title.strip(), visible_only=True)
        ):
            msg = f"[{step_label}] SKIP: transient shell flyout {window_title!r} is not open"
            history.append(msg)
            print(msg, flush=True)
            return

        use_uia = step.get("use_uia")
        always_ocr = step.get("force_ocr")

        if action == "focus_window":
            target = str(step.get("window") or window_title or "").strip()
            if not target:
                raise PlaybookError(f"[{step_label}] focus_window requires 'window'.")
            timeout = float(step.get("timeout", self.default_timeout))
            ok, payload = self._poll_until(
                lambda: ((len(self._find_target_windows(target)) > 0), self._find_target_windows(target)),
                timeout=timeout,
            )
            if not ok:
                self._handle_step_failure(
                    step,
                    f"Window {target!r} not found within {timeout:g}s{self._open_windows_hint()}",
                    target,
                    step_label,
                    history,
                )
                return
            if not self.config.dry_run:
                capture_window(target, focus=True)
            msg = f"[{step_label}] focus_window {target!r}"
            history.append(msg)
            print(msg, flush=True)
            return

        if action == "click_text":
            query = str(step.get("query", ""))
            if not query:
                raise PlaybookError(f"[{step_label}] click_text requires 'query'.")
            exact = bool(step.get("exact", False))
            clicks = int(step.get("clicks", 1))
            button = str(step.get("button", "left"))
            timeout = float(step.get("timeout", self.default_timeout))
            raw_ratio = step.get("fallback_ratio")
            hint_ratio = (
                (float(raw_ratio[0]), float(raw_ratio[1]))
                if isinstance(raw_ratio, (list, tuple)) and len(raw_ratio) == 2
                else None
            )

            first_try = True

            def _probe() -> tuple[bool, Any]:
                nonlocal first_try
                el, img, mon, els = self._find_text_once(
                    query,
                    exact=exact,
                    window_title=window_title,
                    use_uia=use_uia,
                    always_ocr=always_ocr,
                    focus=first_try,
                    hint_ratio=hint_ratio,
                )
                first_try = False
                return (el is not None), (el, img, mon, els)

            ok, (target, img, monitor, elements) = self._poll_until(_probe, timeout=timeout)
            if ok and target is not None and monitor is not None:
                sx = monitor.left + target.center[0]
                sy = monitor.top + target.center[1]
                self._click_at(sx, sy, clicks=clicks, button=button)
                msg = f"[{step_label}] click_text '{target.text}' at ({sx}, {sy})"
                history.append(msg)
                print(msg, flush=True)
                self._save_trace(step_label, action, msg, img, elements, target.center)
                return

            fallback_ratio = step.get("fallback_ratio")
            if (
                monitor is not None
                and bool(step.get("use_fallback_ratio", False))
                and isinstance(fallback_ratio, (list, tuple))
                and len(fallback_ratio) == 2
            ):
                sx, sy = _ratio_to_screen(fallback_ratio[0], fallback_ratio[1], monitor)
                self._click_at(sx, sy, clicks=clicks, button=button)
                msg = f"[{step_label}] click_text fallback_ratio ({sx}, {sy}) for {query!r}"
                history.append(msg)
                print(msg, flush=True)
                self._save_trace(step_label, action, msg, img, elements, (sx - monitor.left, sy - monitor.top))
                return

            if monitor is None:
                fail_msg = f"Window {window_title!r} not found within {timeout:g}s{self._open_windows_hint()}"
            else:
                self._save_trace(step_label, action, f"NOT_FOUND: {query!r}", img, elements, None)
                fail_msg = f"Text not found within {timeout:g}s: {query!r}"
            self._handle_step_failure(step, fail_msg, window_title, step_label, history)
            return

        if action == "click_template":
            template_ref = str(step.get("template", ""))
            if not template_ref:
                raise PlaybookError(f"[{step_label}] click_template requires 'template'.")
            threshold = float(step.get("threshold", 0.85))
            clicks = int(step.get("clicks", 1))
            button = str(step.get("button", "left"))
            timeout = float(step.get("timeout", self.default_timeout))
            fallback_ratio = step.get("fallback_ratio")
            has_ratio = isinstance(fallback_ratio, (list, tuple)) and len(fallback_ratio) == 2

            tpl_path = self._resolve_template_path(template_ref)
            if has_ratio and tpl_path.exists():
                with Image.open(tpl_path) as tpl_img:
                    low_texture = is_low_texture_image(tpl_img)
            else:
                low_texture = False
            if low_texture:
                try:
                    img, monitor, _ = self._capture(window_title=window_title, focus=True)
                except LookupError:
                    self._handle_step_failure(
                        step,
                        f"Window {window_title!r} not found",
                        window_title,
                        step_label,
                        history,
                    )
                    return
                sx, sy = _ratio_to_screen(fallback_ratio[0], fallback_ratio[1], monitor)
                self._click_at(sx, sy, clicks=clicks, button=button)
                msg = f"[{step_label}] click_template low-texture fallback_ratio ({sx}, {sy})"
                history.append(msg)
                print(msg, flush=True)
                self._save_trace(step_label, action, msg, img, [], (sx - monitor.left, sy - monitor.top))
                return

            first_try = True

            def _probe() -> tuple[bool, Any]:
                nonlocal first_try
                el, img, mon = self._find_template_once(
                    template_ref,
                    threshold=threshold,
                    window_title=window_title,
                    focus=first_try,
                )
                first_try = False
                return (el is not None), (el, img, mon)

            ok, (target, img, monitor) = self._poll_until(_probe, timeout=timeout)
            if ok and target is not None and monitor is not None:
                sx = monitor.left + target.center[0]
                sy = monitor.top + target.center[1]
                self._click_at(sx, sy, clicks=clicks, button=button)
                msg = f"[{step_label}] click_template '{template_ref}' at ({sx}, {sy})"
                history.append(msg)
                print(msg, flush=True)
                self._save_trace(step_label, action, msg, img, [target], target.center)
                return

            allow_ratio_fallback = bool(step.get("use_fallback_ratio", "on_fail" not in step))
            if monitor is not None and allow_ratio_fallback and has_ratio:
                sx, sy = _ratio_to_screen(fallback_ratio[0], fallback_ratio[1], monitor)
                self._click_at(sx, sy, clicks=clicks, button=button)
                msg = f"[{step_label}] click_template fallback_ratio ({sx}, {sy})"
                history.append(msg)
                print(msg, flush=True)
                self._save_trace(step_label, action, msg, img, [], (sx - monitor.left, sy - monitor.top))
                return

            if monitor is None:
                fail_msg = f"Window {window_title!r} not found within {timeout:g}s{self._open_windows_hint()}"
            else:
                self._save_trace(step_label, action, f"NOT_FOUND: {template_ref}", img, [], None)
                fail_msg = f"Template not found within {timeout:g}s: {template_ref}"
            self._handle_step_failure(step, fail_msg, window_title, step_label, history)
            return

        if action == "click_ratio":
            ratio = step.get("ratio") or [step.get("x_ratio", 0.5), step.get("y_ratio", 0.5)]
            clicks = int(step.get("clicks", 1))
            button = str(step.get("button", "left"))
            try:
                img, monitor, _ = self._capture(window_title=window_title, focus=True)
            except LookupError:
                self._handle_step_failure(
                    step,
                    f"Window {window_title!r} not found",
                    window_title,
                    step_label,
                    history,
                )
                return
            sx, sy = _ratio_to_screen(ratio[0], ratio[1], monitor)
            self._click_at(sx, sy, clicks=clicks, button=button)
            msg = f"[{step_label}] click_ratio ({ratio[0]}, {ratio[1]}) -> ({sx}, {sy})"
            history.append(msg)
            print(msg, flush=True)
            self._save_trace(step_label, action, msg, img, [], (sx - monitor.left, sy - monitor.top))
            return

        if action == "type_text":
            text = str(step.get("text", ""))
            press_enter = bool(step.get("press_enter", False))
            use_clipboard = bool(step.get("use_clipboard", False))
            self._ensure_window_focused(window_title)
            if not self.config.dry_run:
                self.controller.type_text(text, press_enter=press_enter, use_clipboard=use_clipboard)
            msg = f"[{step_label}] type_text {text!r} (enter={press_enter})"
            history.append(msg)
            print(msg, flush=True)
            return

        if action == "hotkey":
            keys = [str(k) for k in step.get("keys", [])]
            self._ensure_window_focused(window_title)
            if keys and not self.config.dry_run:
                self.controller.hotkey(*keys)
            msg = f"[{step_label}] hotkey {keys}"
            history.append(msg)
            print(msg, flush=True)
            return

        if action == "scroll":
            amount = int(step.get("amount", -300))
            ratio = step.get("ratio")
            sx: int | None = None
            sy: int | None = None
            if isinstance(ratio, (list, tuple)) and len(ratio) == 2:
                try:
                    _, monitor, _ = self._capture(window_title=window_title, focus=False)
                except LookupError:
                    self._handle_step_failure(
                        step,
                        f"Window {window_title!r} not found",
                        window_title,
                        step_label,
                        history,
                    )
                    return
                sx, sy = _ratio_to_screen(ratio[0], ratio[1], monitor)
            if not self.config.dry_run:
                self.controller.scroll(amount, x=sx, y=sy)
            msg = f"[{step_label}] scroll {amount}"
            history.append(msg)
            print(msg, flush=True)
            return

        if action == "drag_ratio":
            s_ratio = step.get("start_ratio", [0.5, 0.5])
            e_ratio = step.get("end_ratio", [0.5, 0.2])
            try:
                _, monitor, _ = self._capture(window_title=window_title, focus=True)
            except LookupError:
                self._handle_step_failure(
                    step,
                    f"Window {window_title!r} not found",
                    window_title,
                    step_label,
                    history,
                )
                return
            x1, y1 = _ratio_to_screen(s_ratio[0], s_ratio[1], monitor)
            x2, y2 = _ratio_to_screen(e_ratio[0], e_ratio[1], monitor)
            if not self.config.dry_run:
                self.controller.drag(x1, y1, x2, y2)
            msg = f"[{step_label}] drag_ratio ({x1}, {y1}) -> ({x2}, {y2})"
            history.append(msg)
            print(msg, flush=True)
            return

        if action == "wait":
            secs = float(step.get("seconds", 1.0))
            if not self.config.dry_run:
                self.controller.wait(secs)
            msg = f"[{step_label}] wait {secs:g}s"
            history.append(msg)
            print(msg, flush=True)
            return

        if action in {"wait_text", "wait_text_vanish"}:
            query = str(step.get("query", ""))
            exact = bool(step.get("exact", False))
            timeout = float(step.get("timeout", 10.0))
            expect_present = action == "wait_text"

            def _probe() -> tuple[bool, Any]:
                el, img, _, els = self._find_text_once(
                    query,
                    exact=exact,
                    window_title=window_title,
                    use_uia=use_uia,
                    always_ocr=always_ocr,
                    focus=False,
                )
                found = el is not None
                return (found if expect_present else not found), (img, els)

            ok, (img, elements) = self._poll_until(_probe, timeout=timeout)
            if ok:
                msg = f"[{step_label}] {action} satisfied: {query!r}"
                history.append(msg)
                print(msg, flush=True)
                self._save_trace(step_label, action, msg, img, elements, None)
                return
            self._handle_step_failure(step, f"{action} timed out after {timeout:g}s: {query!r}", window_title, step_label, history)
            return

        if action in {"wait_template", "wait_template_vanish"}:
            template_ref = str(step.get("template", ""))
            threshold = float(step.get("threshold", 0.85))
            timeout = float(step.get("timeout", 10.0))
            expect_present = action == "wait_template"

            def _probe() -> tuple[bool, Any]:
                el, img, _ = self._find_template_once(
                    template_ref,
                    threshold=threshold,
                    window_title=window_title,
                    focus=False,
                )
                found = el is not None
                return (found if expect_present else not found), (img, el)

            ok, (img, el) = self._poll_until(_probe, timeout=timeout)
            if ok:
                msg = f"[{step_label}] {action} satisfied: {template_ref}"
                history.append(msg)
                print(msg, flush=True)
                self._save_trace(step_label, action, msg, img, [el] if el else [], None)
                return
            self._handle_step_failure(step, f"{action} timed out after {timeout:g}s: {template_ref}", window_title, step_label, history)
            return

        if action in {"if_text", "if_template"}:
            timeout = float(step.get("timeout", 1.0))
            if action == "if_text":
                query = str(step.get("query", ""))
                exact = bool(step.get("exact", False))
                matched, _ = self._poll_until(
                    lambda: (
                        self._find_text_once(
                            query,
                            exact=exact,
                            window_title=window_title,
                            use_uia=use_uia,
                            always_ocr=always_ocr,
                            focus=False,
                        )[0]
                        is not None,
                        None,
                    ),
                    timeout=timeout,
                )
                cond_desc = f"text={query!r}"
            else:
                template_ref = str(step.get("template", ""))
                threshold = float(step.get("threshold", 0.85))
                matched, _ = self._poll_until(
                    lambda: (
                        self._find_template_once(
                            template_ref,
                            threshold=threshold,
                            window_title=window_title,
                            focus=False,
                        )[0]
                        is not None,
                        None,
                    ),
                    timeout=timeout,
                )
                cond_desc = f"template={template_ref!r}"

            branch = step.get("then", []) if matched else step.get("else", [])
            msg = f"[{step_label}] {action} ({cond_desc}) -> {'then' if matched else 'else'}"
            history.append(msg)
            print(msg, flush=True)
            for idx, sub_step in enumerate(branch or [], start=1):
                self._execute_step(sub_step, f"{step_label}.{idx}", history)
            return

        if action == "loop":
            max_iterations = int(step.get("max_iterations", 50))
            if max_iterations < 1:
                raise PlaybookError(f"[{step_label}] loop max_iterations must be >= 1.")
            has_repeat = step.get("repeat") is not None
            limit = min(int(step["repeat"]), max_iterations) if has_repeat else max_iterations
            until_text = step.get("until_text")
            until_template = step.get("until_template")
            until_exact = bool(step.get("until_exact", False))
            threshold = float(step.get("threshold", 0.85))
            body = step.get("steps", [])

            satisfied_until = False
            for idx in range(1, limit + 1):
                self.controller.check_stop()
                self.variables["loop_index"] = idx
                if until_text:
                    el, _, _, _ = self._find_text_once(
                        str(render_value(until_text, self.variables)),
                        exact=until_exact,
                        window_title=window_title,
                        use_uia=use_uia,
                        always_ocr=always_ocr,
                        focus=False,
                    )
                    if el is not None:
                        satisfied_until = True
                        msg = f"[{step_label}] loop stopped early: until_text matched at iter {idx}"
                        history.append(msg)
                        print(msg, flush=True)
                        break
                if until_template:
                    el, _, _ = self._find_template_once(
                        str(render_value(until_template, self.variables)),
                        threshold=threshold,
                        window_title=window_title,
                        focus=False,
                    )
                    if el is not None:
                        satisfied_until = True
                        msg = f"[{step_label}] loop stopped early: until_template matched at iter {idx}"
                        history.append(msg)
                        print(msg, flush=True)
                        break

                for sub_idx, sub_step in enumerate(body, start=1):
                    self._execute_step(sub_step, f"{step_label}[{idx}].{sub_idx}", history)

            if not has_repeat and (until_text or until_template) and not satisfied_until:
                self._handle_step_failure(
                    step,
                    f"Loop exceeded max_iterations ({max_iterations}) without meeting until condition",
                    window_title,
                    step_label,
                    history,
                )
            return

        if action == "vlm_extract":
            prompt = str(step.get("prompt", ""))
            save_as = str(step.get("save_as", "")).strip()
            if not prompt or not save_as:
                raise PlaybookError(f"[{step_label}] vlm_extract requires 'prompt' and 'save_as'.")
            try:
                img, monitor, hwnd = self._capture(window_title=window_title, focus=True)
            except LookupError:
                self._handle_step_failure(
                    step,
                    f"Window {window_title!r} not found",
                    window_title,
                    step_label,
                    history,
                )
                return
            elements, _ = self._perceive(img, monitor, hwnd, use_uia=use_uia, always_ocr=always_ocr)
            vlm = self._get_vlm()
            extracted = vlm.extract_text(img, prompt, elements=elements)
            self.variables[save_as] = extracted
            msg = f"[{step_label}] vlm_extract -> {save_as}={extracted!r}"
            history.append(msg)
            print(msg, flush=True)
            self._save_trace(step_label, action, msg, img, elements, None)
            return

        if action == "vlm_task":
            goal = str(step.get("goal", ""))
            if not goal:
                raise PlaybookError(f"[{step_label}] vlm_task requires 'goal'.")
            max_steps = int(step.get("max_steps", 6))
            vlm = self._get_vlm()
            sub_cfg = replace(
                self.config,
                window_title=window_title,
                max_steps=max_steps,
                trace_dir=None,
            )
            agent = AutomationAgent(
                controller=self.controller,
                ocr=self.ocr,
                vlm=vlm,
                config=sub_cfg,
                uia=self.uia,
            )
            vlm_hist = agent.run_task(goal)
            history.extend(vlm_hist)
            if not self.config.dry_run and not any("DONE:" in item for item in vlm_hist):
                self._handle_step_failure(
                    step,
                    f"vlm_task did not finish within {max_steps} steps: {goal!r}",
                    window_title,
                    step_label,
                    history,
                )
            return

        raise PlaybookError(f"[{step_label}] Unsupported playbook action: {action!r}")

    def run(
        self,
        playbook_or_path: str | Path | dict[str, Any],
        cli_vars: dict[str, Any] | None = None,
        start_step: int = 1,
    ) -> list[str]:
        """Run a playbook dictionary or file path and return execution history."""
        if isinstance(playbook_or_path, (str, Path)):
            pb_path = Path(playbook_or_path)
            self.playbook_dir = pb_path.resolve().parent
            data = load_playbook(pb_path)
        else:
            self.playbook_dir = None
            data = playbook_or_path

        self.variables = dict(data.get("vars") or {})
        if cli_vars:
            self.variables.update(cli_vars)

        if self.config.window_title is None and data.get("window"):
            self.config = replace(self.config, window_title=str(data["window"]))

        self.default_timeout = float(data.get("default_timeout", 3.0))
        self.step_delay = float(data.get("step_delay", 0.4))
        self.global_vlm_fallback = bool(data.get("vlm_fallback", False))
        self._trace_seq = 0
        self._focused_window = None
        self._tab_checked_windows = set()

        steps = data.get("steps", [])
        history: list[str] = []
        start_idx = max(1, int(start_step))

        for idx, raw_step in enumerate(steps, start=1):
            if idx < start_idx:
                continue
            self._execute_step(raw_step, f"Step {idx}/{len(steps)}", history)
            if not self.config.dry_run and self.step_delay > 0 and idx < len(steps):
                self.controller.wait(self.step_delay)

        return history
