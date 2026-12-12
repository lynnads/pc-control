"""Local web monitoring + manual-takeover hub (Phase 3C).

A zero-network-dependency, thread-safe state/action hub that backs the embedded
dashboard served by :mod:`pc_control.web_server`. It aggregates per-window frames
and status, exposes JPEG rendering, and maps normalized (0..1000) coordinates from
a browser into real physical input via `PriorityIOScheduler.submit_takeover_sync`,
so a human can clear a slider/CAPTCHA while automation stays frozen.
"""

from __future__ import annotations

import io
import secrets
import threading
import time
from typing import Any

from PIL import Image

from pc_control.multi_window import MultiWindowEngine, WindowState
from pc_control.screen import normalized_to_screen
from pc_control.vision import TextElement, annotate_som

_ALERT_STATES = {WindowState.PAUSED_VERIFY.value, WindowState.OFFLINE.value}


class WebHub:
    """Thread-safe aggregator of per-window frames plus manual-takeover actions."""

    def __init__(self, token: str | None = None, dashboard_url: str | None = None) -> None:
        self.token = token or secrets.token_urlsafe(16)
        self.dashboard_url = dashboard_url
        self._lock = threading.Lock()
        self._engine: MultiWindowEngine | None = None
        self._stop_event: threading.Event | None = None
        # window_id -> {"image", "elements", "outcome", "updated_at"}
        self._frames: dict[str, dict[str, Any]] = {}

    # ------------------------------------------------------------------ #
    # Auth + wiring
    # ------------------------------------------------------------------ #
    def verify_token(self, provided: str | None) -> bool:
        """Constant-time comparison of a candidate token against the hub token."""
        if provided is None:
            return False
        try:
            return secrets.compare_digest(str(provided), str(self.token))
        except Exception:  # noqa: BLE001 - compare_digest rejects non-ASCII safely
            return False

    def attach_engine(
        self,
        engine: MultiWindowEngine,
        stop_event: threading.Event | None = None,
    ) -> None:
        """Bind the engine (and optional stop event) that this hub observes."""
        with self._lock:
            self._engine = engine
            if stop_event is not None:
                self._stop_event = stop_event

    # ------------------------------------------------------------------ #
    # Frame cache + status
    # ------------------------------------------------------------------ #
    def update_frame(
        self,
        window_id: str,
        image: Image.Image,
        elements: list[TextElement],
        outcome: str,
    ) -> None:
        """Cache the latest frame, elements and outcome for a window."""
        snapshot = image.copy() if image is not None else None
        with self._lock:
            self._frames[window_id] = {
                "image": snapshot,
                "elements": list(elements) if elements else [],
                "outcome": outcome,
                "updated_at": time.time(),
            }

    def get_status(self) -> dict[str, Any]:
        """Aggregate scheduler/window state for the dashboard (alerts sorted first)."""
        with self._lock:
            engine = self._engine
            stop_event = self._stop_event
            frames = {wid: dict(entry) for wid, entry in self._frames.items()}

        if engine is None:
            return {"paused": False, "stopped": False, "metrics": {}, "windows": []}

        metrics = engine.metrics
        windows: list[dict[str, Any]] = []
        for ctx in engine.contexts:
            frame = frames.get(ctx.window_id)
            windows.append(
                {
                    "window_id": ctx.window_id,
                    "role_type": ctx.profile.role_type,
                    "mode": ctx.profile.mode,
                    "state": ctx.state.value,
                    "fsm_state": str(ctx.fsm.state),
                    "last_outcome": frame.get("outcome") if frame else None,
                    "last_action": ctx.last_action_summary,
                    "verify_reason": ctx.last_verify_reason,
                    "has_frame": bool(frame and frame.get("image") is not None),
                    "updated_at": frame.get("updated_at") if frame else None,
                }
            )
        # Alerting windows (PAUSED_VERIFY / OFFLINE) float to the top.
        windows.sort(key=lambda w: 0 if w["state"] in _ALERT_STATES else 1)

        return {
            "paused": engine.scheduler.is_paused,
            "stopped": bool(stop_event is not None and stop_event.is_set()),
            "metrics": {
                "cycles": metrics.cycles,
                "completed_io_count": metrics.completed_io_count,
                "io_conflict_count": metrics.io_conflict_count,
                "small_brain_hits": metrics.small_brain_hits,
                "big_brain_calls": metrics.big_brain_calls,
                "small_brain_intercept_rate": metrics.small_brain_intercept_rate,
                "avg_perceive_ms": metrics.avg_perceive_ms,
            },
            "windows": windows,
        }

    def get_frame_jpeg(
        self,
        window_id: str,
        *,
        som: bool = False,
        refresh: bool = False,
        quality: int = 75,
        max_width: int = 1024,
    ) -> bytes:
        """Return the latest frame as JPEG bytes (optionally SoM-annotated / refreshed)."""
        ctx = self._require_context(window_id)
        if refresh:
            self._refresh_frame(window_id, ctx)
        with self._lock:
            frame = dict(self._frames.get(window_id) or {})
        image = frame.get("image")
        if image is None:
            raise LookupError(f"No frame cached for window {window_id!r}")
        if som:
            try:
                image = annotate_som(
                    image, frame.get("elements") or [], highlight_point=ctx.last_click_local
                )
            except Exception:  # noqa: BLE001 - annotation is best-effort
                image = frame["image"]
        if max_width and image.width > max_width:
            ratio = max_width / float(image.width)
            image = image.resize((max_width, max(1, int(image.height * ratio))), Image.LANCZOS)
        buffer = io.BytesIO()
        clamped_quality = max(1, min(95, int(quality)))
        image.convert("RGB").save(buffer, format="JPEG", quality=clamped_quality)
        return buffer.getvalue()

    def _refresh_frame(self, window_id: str, ctx: Any) -> None:
        """Re-capture the window and merge the fresh image into the cache."""
        try:
            image, monitor = ctx.capture()
        except Exception:  # noqa: BLE001 - fall back to the previously cached frame
            return
        ctx.last_monitor = monitor
        elements: list[TextElement]
        try:
            elements = ctx.perceive(image)
        except Exception:  # noqa: BLE001
            with self._lock:
                elements = list((self._frames.get(window_id) or {}).get("elements") or [])
        with self._lock:
            prev = self._frames.get(window_id) or {}
            self._frames[window_id] = {
                "image": image.copy() if image is not None else None,
                "elements": list(elements),
                "outcome": prev.get("outcome"),
                "updated_at": time.time(),
            }

    # ------------------------------------------------------------------ #
    # Manual takeover actions (normalized 0..1000 -> physical pixels)
    # ------------------------------------------------------------------ #
    def takeover_click(
        self,
        window_id: str,
        nx: float,
        ny: float,
        *,
        button: str = "left",
        clicks: int = 1,
    ) -> dict[str, Any]:
        """Click at normalized coordinates on a window (works while paused)."""
        ctx = self._require_context(window_id)
        sx, sy = self._screen_point(ctx, nx, ny)

        def _fn() -> None:
            if not ctx.dry_run and ctx.controller is not None:
                ctx.controller.click(sx, sy, button=button, clicks=int(clicks))

        self._submit_takeover(ctx, _fn)
        return {
            "window_id": window_id,
            "action": "click",
            "x": sx,
            "y": sy,
            "button": button,
            "clicks": int(clicks),
        }

    def takeover_drag(
        self,
        window_id: str,
        start_nx: float,
        start_ny: float,
        end_nx: float,
        end_ny: float,
        *,
        duration: float = 0.45,
        button: str = "left",
    ) -> dict[str, Any]:
        """Drag from start to end normalized coordinates (slider takeover)."""
        ctx = self._require_context(window_id)
        x1, y1 = self._screen_point(ctx, start_nx, start_ny)
        x2, y2 = self._screen_point(ctx, end_nx, end_ny)

        def _fn() -> None:
            if not ctx.dry_run and ctx.controller is not None:
                ctx.controller.drag(x1, y1, x2, y2, duration=float(duration), button=button)

        self._submit_takeover(ctx, _fn)
        return {
            "window_id": window_id,
            "action": "drag",
            "start": [x1, y1],
            "end": [x2, y2],
            "duration": float(duration),
        }

    def takeover_type(
        self,
        window_id: str,
        text: str,
        *,
        press_enter: bool = False,
        use_clipboard: bool = False,
    ) -> dict[str, Any]:
        """Type text into the active window (e.g. a CAPTCHA answer)."""
        ctx = self._require_context(window_id)

        def _fn() -> None:
            if not ctx.dry_run and ctx.controller is not None:
                ctx.controller.type_text(
                    text, press_enter=bool(press_enter), use_clipboard=bool(use_clipboard)
                )

        self._submit_takeover(ctx, _fn)
        return {
            "window_id": window_id,
            "action": "type",
            "text": text,
            "press_enter": bool(press_enter),
        }

    def takeover_hotkey(self, window_id: str, keys: list[str]) -> dict[str, Any]:
        """Send a keyboard shortcut to a window (e.g. Esc to dismiss a popup)."""
        ctx = self._require_context(window_id)
        normalized_keys = [str(k) for k in keys]

        def _fn() -> None:
            if normalized_keys and not ctx.dry_run and ctx.controller is not None:
                ctx.controller.hotkey(*normalized_keys)

        self._submit_takeover(ctx, _fn)
        return {"window_id": window_id, "action": "hotkey", "keys": normalized_keys}

    def resume_window(self, window_id: str) -> dict[str, Any]:
        """Clear a window's verification pause and resume the scheduler if all clear."""
        ctx = self._require_context(window_id)
        engine = self._engine
        ctx.state = WindowState.ONLINE
        ctx.last_verify_reason = ""
        try:
            engine.guard.reset(window_id)
        except Exception:  # noqa: BLE001
            pass
        remaining = [c for c in engine.contexts if c.state == WindowState.PAUSED_VERIFY]
        resumed_scheduler = False
        if not remaining:
            engine.scheduler.resume_all()
            resumed_scheduler = True
        return {"window_id": window_id, "resumed_scheduler": resumed_scheduler}

    def pause_all(self) -> dict[str, Any]:
        """Freeze all automated I/O."""
        self._require_engine().scheduler.pause_all()
        return {"paused": True}

    def resume_all(self) -> dict[str, Any]:
        """Resume all automated I/O."""
        self._require_engine().scheduler.resume_all()
        return {"paused": False}

    def trigger_stop(self) -> dict[str, Any]:
        """Signal the engine's stop event and freeze automated I/O so the run exits."""
        with self._lock:
            stop_event = self._stop_event
            engine = self._engine
        if stop_event is not None:
            stop_event.set()
        if engine is not None:
            try:
                engine.scheduler.pause_all()
            except Exception:  # noqa: BLE001 - stopping must never raise
                pass
        return {"stopped": bool(stop_event is not None and stop_event.is_set())}

    # ------------------------------------------------------------------ #
    # Internal helpers
    # ------------------------------------------------------------------ #
    def _require_engine(self) -> MultiWindowEngine:
        engine = self._engine
        if engine is None:
            raise RuntimeError("WebHub is not attached to an engine")
        return engine

    def _require_context(self, window_id: str) -> Any:
        engine = self._engine
        if engine is not None:
            for ctx in engine.contexts:
                if ctx.window_id == window_id:
                    return ctx
        raise KeyError(window_id)

    def _screen_point(self, ctx: Any, nx: float, ny: float) -> tuple[int, int]:
        monitor = ctx.last_monitor
        if monitor is None:
            try:
                _, monitor = ctx.capture()
                ctx.last_monitor = monitor
            except Exception:  # noqa: BLE001
                monitor = None
        if monitor is None:
            return int(round(float(nx))), int(round(float(ny)))
        return normalized_to_screen(nx, ny, monitor)

    def _submit_takeover(self, ctx: Any, action_fn: Any) -> None:
        engine = self._require_engine()
        engine.scheduler.submit_takeover_sync(
            ctx.window_id,
            ctx.hwnd,
            action_fn,
            focus_before_act=True,
            dry_run=ctx.dry_run,
        )
