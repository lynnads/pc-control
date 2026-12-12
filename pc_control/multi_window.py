"""Multi-window concurrent orchestration kernel.

Provides a starvation-proof global priority I/O scheduler (zero physical-input
preemption conflicts), a cross-window in-memory event bus, per-window profiles,
an exception/security guard that pauses automation for manual verification, and
the multi-window orchestration engine.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field, fields, replace
from enum import Enum, IntEnum
import json
from pathlib import Path
import sys
import threading
import time
from typing import Any, Callable, Sequence, TypeVar
import urllib.request

from PIL import Image

from pc_control.fsm import ActionMemory, MicroFSM, OcclusionTracker
from pc_control.navigation import (
    NavigationController,
    NavigationGoal,
    TopologyGraph,
)

from pc_control.screen import (
    MonitorInfo,
    WindowInfo,
    capture_hwnd,
    enable_dpi_awareness,
    find_windows,
    focus_window,
    is_black_frame,
    normalized_to_screen,
)
from pc_control.vision import (
    LocalOCR,
    TextElement,
    VLMClient,
    annotate_som,
    check_hsv_ratio,
    compute_phash,
    crop_roi,
    find_text_matches,
    hamming_distance,
    match_template,
)

T = TypeVar("T")

DEFAULT_VERIFY_KEYWORDS: tuple[str, ...] = (
    "安全验证",
    "滑块验证",
    "请点击图中",
    "人机验证",
    "CAPTCHA",
)


class IOPriority(IntEnum):
    """Global priority classes for the physical I/O scheduler."""

    P0_CRITICAL = 0  # emergency / timeout fallback
    P1_LEADER = 1  # leader (main) window critical interactions
    P2_NORMAL = 2  # normal follower windows


@dataclass
class _IORequest:
    """A queued atomic physical I/O transaction."""

    priority: int
    window_id: str
    hwnd: int | None
    action_fn: Callable[[], Any]
    focus_before_act: bool
    dry_run: bool
    enqueue_time: float
    seq: int
    future: Future


class PriorityIOScheduler:
    """Thread-safe, asyncio-compatible global priority I/O mutex with anti-starvation boosting.

    Exactly one `action_fn` may execute at any instant; a single background worker
    serializes all transactions so `conflict_count` stays 0. Queued items whose base
    priority is low are dynamically promoted the longer they wait.
    """

    def __init__(self, starvation_seconds: float = 3.0) -> None:
        self.starvation_seconds = float(starvation_seconds)
        self._lock = threading.Lock()
        self._cv = threading.Condition(self._lock)
        self._queue: list[_IORequest] = []
        # Manual-takeover transactions bypass `pause_all()` so a human can keep
        # driving a window that automation froze for verification (Phase 3C).
        self._takeover_queue: list[_IORequest] = []
        self._seq = 0
        self._paused = False
        self._closed = False
        self._active_io_count = 0
        self.conflict_count = 0
        self.completed_count = 0
        self._worker = threading.Thread(target=self._run, name="priority-io", daemon=True)
        self._worker.start()

    def compute_effective_priority(
        self,
        base_priority: int,
        enqueue_time: float,
        now: float | None = None,
    ) -> int:
        """Return the dynamic priority: boost by 1 per `starvation_seconds` waited."""
        now = time.monotonic() if now is None else float(now)
        waited = max(0.0, now - float(enqueue_time))
        boost = int(waited // self.starvation_seconds) if self.starvation_seconds > 0 else 0
        return max(int(IOPriority.P0_CRITICAL), int(base_priority) - boost)

    def _pick_next(self) -> _IORequest:
        now = time.monotonic()
        return min(
            self._queue,
            key=lambda item: (
                self.compute_effective_priority(item.priority, item.enqueue_time, now),
                item.enqueue_time,
                item.seq,
            ),
        )

    def submit_sync(
        self,
        priority: IOPriority | int,
        window_id: str,
        hwnd: int | None,
        action_fn: Callable[[], T],
        focus_before_act: bool = True,
        dry_run: bool = False,
    ) -> T:
        """Enqueue an atomic physical I/O transaction and block until it has executed."""
        future: Future = Future()
        with self._cv:
            if self._closed:
                raise RuntimeError("Scheduler closed")
            self._seq += 1
            self._queue.append(
                _IORequest(
                    priority=int(priority),
                    window_id=window_id,
                    hwnd=hwnd,
                    action_fn=action_fn,
                    focus_before_act=bool(focus_before_act),
                    dry_run=bool(dry_run),
                    enqueue_time=time.monotonic(),
                    seq=self._seq,
                    future=future,
                )
            )
            self._cv.notify_all()
        return future.result()

    def submit_takeover_sync(
        self,
        window_id: str,
        hwnd: int | None,
        action_fn: Callable[[], T],
        focus_before_act: bool = True,
        dry_run: bool = False,
    ) -> T:
        """Enqueue a manual-takeover transaction that runs even while paused.

        The request is pinned to `IOPriority.P0_CRITICAL` and dispatched from a
        dedicated queue, so a human can keep interacting with a window whose
        automation was frozen by `pause_all()` (verification takeover). Still
        serialized by the single worker thread, so `conflict_count` stays 0.
        """
        future: Future = Future()
        with self._cv:
            if self._closed:
                raise RuntimeError("Scheduler closed")
            self._seq += 1
            self._takeover_queue.append(
                _IORequest(
                    priority=int(IOPriority.P0_CRITICAL),
                    window_id=window_id,
                    hwnd=hwnd,
                    action_fn=action_fn,
                    focus_before_act=bool(focus_before_act),
                    dry_run=bool(dry_run),
                    enqueue_time=time.monotonic(),
                    seq=self._seq,
                    future=future,
                )
            )
            self._cv.notify_all()
        return future.result()

    async def submit(
        self,
        priority: IOPriority | int,
        window_id: str,
        hwnd: int | None,
        action_fn: Callable[[], T],
        focus_before_act: bool = True,
        dry_run: bool = False,
    ) -> T:
        """Async wrapper around `submit_sync` (executed on a worker thread)."""
        return await asyncio.to_thread(
            self.submit_sync,
            priority,
            window_id,
            hwnd,
            action_fn,
            focus_before_act,
            dry_run,
        )

    def pause_all(self) -> None:
        """Freeze all pending I/O (used by F12 emergency stop or verification interception)."""
        with self._cv:
            self._paused = True

    def resume_all(self) -> None:
        """Resume processing of pending I/O."""
        with self._cv:
            self._paused = False
            self._cv.notify_all()

    @property
    def is_paused(self) -> bool:
        return self._paused

    def pending_count(self) -> int:
        with self._lock:
            return len(self._queue)

    def shutdown(self, wait: bool = True) -> None:
        """Close the scheduler, failing every still-pending transaction and unblocking waiters.

        Any thread blocked inside `submit_sync` (including while paused) is released
        immediately with `RuntimeError("Scheduler closed")` so callers never deadlock.
        """
        with self._cv:
            self._closed = True
            pending = list(self._queue) + list(self._takeover_queue)
            self._queue.clear()
            self._takeover_queue.clear()
            self._cv.notify_all()
        for item in pending:
            if not item.future.done():
                item.future.set_exception(RuntimeError("Scheduler closed"))
        if wait:
            self._worker.join(timeout=2.0)

    def _run(self) -> None:
        while True:
            with self._cv:
                while (
                    not self._closed
                    and not self._takeover_queue
                    and (self._paused or not self._queue)
                ):
                    self._cv.wait(0.05)
                if self._closed:
                    # Never execute residual tasks after close (even while paused).
                    break
                if self._takeover_queue:
                    # Manual takeover always wins, even when automation is paused.
                    item = self._takeover_queue.pop(0)
                elif not self._paused and self._queue:
                    item = self._pick_next()
                    self._queue.remove(item)
                else:
                    continue
            self._execute(item)

    def _execute(self, item: _IORequest) -> None:
        with self._lock:
            self._active_io_count += 1
            reentry = self._active_io_count > 1
            if reentry:
                self.conflict_count += 1
        if reentry:
            with self._lock:
                self._active_io_count -= 1
            if not item.future.done():
                item.future.set_exception(
                    RuntimeError("Concurrent physical I/O re-entry detected")
                )
            return
        try:
            if not item.dry_run and item.focus_before_act and item.hwnd:
                focus_window(item.hwnd)
            result = item.action_fn()
            with self._lock:
                self.completed_count += 1
            if not item.future.done():
                item.future.set_result(result)
        except Exception as exc:  # noqa: BLE001 - propagate to the waiting worker
            if not item.future.done():
                item.future.set_exception(exc)
        finally:
            with self._lock:
                self._active_io_count -= 1


@dataclass(frozen=True)
class BusEvent:
    """A cross-window in-memory event."""

    topic: str
    source_window_id: str
    payload: dict[str, Any]
    timestamp: float


class EventBus:
    """Thread-safe publish/subscribe event bus supporting the `"*"` wildcard."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: dict[str, list[Callable[[BusEvent], None]]] = {}

    def subscribe(self, topic: str, handler: Callable[[BusEvent], None]) -> Callable[[], None]:
        """Register `handler` for `topic` (or `"*"` for all). Returns an unsubscribe callable."""
        with self._lock:
            self._subscribers.setdefault(topic, []).append(handler)

        def _unsubscribe() -> None:
            with self._lock:
                handlers = self._subscribers.get(topic)
                if handlers and handler in handlers:
                    handlers.remove(handler)

        return _unsubscribe

    def publish(
        self,
        topic: str,
        source_window_id: str,
        payload: dict[str, Any] | None = None,
    ) -> None:
        """Publish an event to all matching subscribers; a failing handler never blocks others."""
        event = BusEvent(
            topic=topic,
            source_window_id=source_window_id,
            payload=dict(payload or {}),
            timestamp=time.time(),
        )
        with self._lock:
            handlers = list(self._subscribers.get(topic, []))
            wildcard = list(self._subscribers.get("*", []))
        for handler in handlers + wildcard:
            try:
                handler(event)
            except Exception:  # noqa: BLE001 - isolate subscriber failures
                continue


class WindowState(str, Enum):
    """Lifecycle state of a bound window context."""

    ONLINE = "ONLINE"
    OFFLINE = "OFFLINE"
    PAUSED_VERIFY = "PAUSED_VERIFY"
    PAUSED_PEER_OFFLINE = "PAUSED_PEER_OFFLINE"
    STOPPED = "STOPPED"


@dataclass
class WindowProfile:
    """Per-window configuration for the multi-window kernel."""

    window_id: str
    hwnd: int | None = None
    title_pattern: str = ""
    role_type: str = "FOLLOWER"
    mode: str = "HYBRID"
    vlm_fallback_timeout_sec: float = 8.0
    custom_prompt: str = ""
    default_hotkey: list[str] = field(default_factory=list)
    local_rules: list[dict[str, Any]] = field(default_factory=list)
    verify_keywords: list[str] = field(
        default_factory=lambda: ["安全验证", "滑块验证", "请点击图中", "人机验证", "CAPTCHA"]
    )
    # --- Phase 2 additions (appended, never reordering existing fields) ---
    interrupt_rules: list[dict[str, Any]] = field(default_factory=list)
    event_bindings: list[dict[str, Any]] = field(default_factory=list)
    publish_rules: list[dict[str, Any]] = field(default_factory=list)
    navigation_goal: dict[str, Any] | None = None
    current_node: str = ""
    clear_occlusion_hotkey: list[str] = field(default_factory=list)
    perception_policy: dict[str, Any] = field(default_factory=dict)
    pause_on_peer_offline: bool = True


_PROFILE_FIELDS: frozenset[str] = frozenset(f.name for f in fields(WindowProfile))


def load_multi_window_config(path: str | Path) -> tuple[dict[str, Any], list[WindowProfile]]:
    """Parse a JSON/YAML multi-window profile config.

    Returns `(meta, profiles)`. Validates that `window_id`s are unique and that at least
    one window is configured.
    """
    config_path = Path(path)
    if not config_path.exists():
        raise FileNotFoundError(f"Multi-window config not found: {path}")
    text = config_path.read_text(encoding="utf-8")
    if config_path.suffix.lower() in {".yaml", ".yml"}:
        import yaml

        data = yaml.safe_load(text) or {}
    else:
        data = json.loads(text) if text.strip() else {}

    if not isinstance(data, dict):
        raise ValueError("Multi-window config must be a JSON/YAML object")
    meta: dict[str, Any] = {}
    raw_meta = data.get("meta")
    if isinstance(raw_meta, dict):
        meta.update(raw_meta)
    meta.update({k: v for k, v in data.items() if k != "windows"})
    raw_windows = data.get("windows", [])
    if not isinstance(raw_windows, list) or not raw_windows:
        raise ValueError("Multi-window config requires a non-empty 'windows' list")

    profiles: list[WindowProfile] = []
    seen_ids: set[str] = set()
    for item in raw_windows:
        if not isinstance(item, dict):
            raise ValueError("Each window entry must be an object")
        kwargs = {k: v for k, v in item.items() if k in _PROFILE_FIELDS}
        profile = WindowProfile(**kwargs)
        if not profile.window_id:
            raise ValueError("Each window entry requires a non-empty 'window_id'")
        if profile.window_id in seen_ids:
            raise ValueError(f"Duplicate window_id {profile.window_id!r} in config")
        seen_ids.add(profile.window_id)
        profiles.append(profile)
    return meta, profiles


def assign_unique_hwnds(
    profiles: list[WindowProfile],
    windows: list[WindowInfo] | None = None,
) -> list[WindowProfile]:
    """Bind a unique HWND to each profile lacking one.

    Never assigns the same HWND to two different `WindowProfile`s: already-used handles
    are skipped when matching by `title_pattern` (via `find_windows`).
    """
    explicit = [p.hwnd for p in profiles if p.hwnd is not None]
    if len(explicit) != len(set(explicit)):
        raise ValueError("The same HWND is explicitly assigned to multiple WindowProfiles")

    used: set[int] = {int(h) for h in explicit}
    for profile in profiles:
        if profile.hwnd is not None:
            continue
        candidates = (
            windows
            if windows is not None
            else find_windows(profile.title_pattern, visible_only=True)
        )
        for win in candidates:
            if int(win.hwnd) in used:
                continue
            profile.hwnd = int(win.hwnd)
            used.add(int(win.hwnd))
            break
    return profiles


class AlertNotifier:
    """Pluggable alert sink: local callback plus an optional HTTP Webhook POST."""

    def __init__(
        self,
        callback: Callable[[str, str, dict[str, Any]], None] | None = None,
        webhook_url: str | None = None,
        timeout: float = 5.0,
    ) -> None:
        self.callback = callback
        self.webhook_url = webhook_url
        self.timeout = float(timeout)
        # Optional Phase 3C dashboard link appended to webhook payloads.
        self.dashboard_url: str | None = None

    def notify(self, title: str, message: str, payload: dict[str, Any] | None = None) -> None:
        """Fire the local callback and/or the webhook; failures are swallowed."""
        data = dict(payload or {})
        if self.dashboard_url and self.webhook_url and "dashboard_url" not in data:
            data["dashboard_url"] = self.dashboard_url
        if self.callback is not None:
            try:
                self.callback(title, message, data)
            except Exception:  # noqa: BLE001
                pass
        if self.webhook_url:
            try:
                body = json.dumps(
                    {"title": title, "message": message, "payload": data},
                    ensure_ascii=False,
                ).encode("utf-8")
                request = urllib.request.Request(
                    self.webhook_url,
                    data=body,
                    headers={"Content-Type": "application/json"},
                )
                urllib.request.urlopen(request, timeout=self.timeout)  # noqa: S310
            except Exception:  # noqa: BLE001
                pass


class ExceptionGuard:
    """Per-window red-line guard: black-frame/offline detection and verification interception.

    SECURITY RED LINE: when a verification keyword is detected, this guard performs NO
    clicking. It only marks the window `PAUSED_VERIFY`, pauses the scheduler, publishes an
    event, and notifies a human via `AlertNotifier`.
    """

    def __init__(
        self,
        offline_timeout_sec: float = 3.0,
        verify_keywords: list[str] | None = None,
        alert_notifier: AlertNotifier | None = None,
        bus: EventBus | None = None,
        scheduler: PriorityIOScheduler | None = None,
    ) -> None:
        self.offline_timeout_sec = float(offline_timeout_sec)
        self.verify_keywords = list(verify_keywords) if verify_keywords else list(DEFAULT_VERIFY_KEYWORDS)
        self.alert_notifier = alert_notifier
        self.bus = bus
        self.scheduler = scheduler
        self._black_since: dict[str, float] = {}
        # Last matched verification text per window (Phase 3C dashboard display).
        self._verify_reasons: dict[str, str] = {}

    def reset(self, window_id: str) -> None:
        self._black_since.pop(window_id, None)
        self._verify_reasons.pop(window_id, None)

    def get_verify_reason(self, window_id: str) -> str:
        """Return the last matched verification text for a window ('' if none)."""
        return self._verify_reasons.get(window_id, "")

    def note_offline(self, window_id: str, reason: str = "") -> WindowState:
        """Mark a window offline (e.g. a `LookupError` from an invalid HWND) and broadcast."""
        self._black_since.pop(window_id, None)
        self._broadcast_offline(window_id, reason)
        return WindowState.OFFLINE

    def inspect(
        self,
        window_id: str,
        image: Image.Image | None,
        elements: list[TextElement],
        now: float | None = None,
        verify_keywords: Sequence[str] | None = None,
    ) -> WindowState | None:
        """Inspect a frame; return a state transition or None if the window is healthy.

        `verify_keywords` lets a caller (e.g. a single window profile) override the
        guard-wide keyword set; when `None` or empty the guard's own list is used.
        """
        current = time.monotonic() if now is None else float(now)

        matched = self._match_verify_keyword(elements, verify_keywords)
        if matched is not None:
            self._trigger_verify(window_id, matched)
            return WindowState.PAUSED_VERIFY

        if image is not None and is_black_frame(image):
            since = self._black_since.setdefault(window_id, current)
            if (current - since) >= self.offline_timeout_sec:
                self._broadcast_offline(window_id, "continuous_black_frame")
                return WindowState.OFFLINE
        else:
            self._black_since.pop(window_id, None)
        return None

    def _match_verify_keyword(
        self,
        elements: list[TextElement],
        verify_keywords: Sequence[str] | None = None,
    ) -> str | None:
        keywords = verify_keywords if verify_keywords else self.verify_keywords
        for element in elements:
            text = str(element.text)
            for keyword in keywords:
                if keyword and keyword in text:
                    return text
        return None

    def _trigger_verify(self, window_id: str, matched_text: str) -> None:
        self._verify_reasons[window_id] = matched_text
        if self.scheduler is not None:
            try:
                self.scheduler.pause_all()
            except Exception:  # noqa: BLE001
                pass
        if self.bus is not None:
            self.bus.publish(
                "SECURITY_VERIFICATION_DETECTED",
                window_id,
                {"matched_text": matched_text, "window_id": window_id},
            )
        if self.alert_notifier is not None:
            self.alert_notifier.notify(
                "SECURITY_VERIFICATION_DETECTED",
                f"Window {window_id} requires manual verification (matched: {matched_text!r}); "
                "automation paused.",
                {"window_id": window_id, "matched_text": matched_text},
            )

    def _broadcast_offline(self, window_id: str, reason: str) -> None:
        if self.bus is not None:
            self.bus.publish("WINDOW_OFFLINE", window_id, {"reason": reason, "window_id": window_id})


@dataclass
class EngineMetrics:
    """Aggregated runtime metrics for the multi-window engine."""

    completed_io_count: int = 0
    io_conflict_count: int = 0
    small_brain_hits: int = 0
    big_brain_calls: int = 0
    cycles: int = 0
    avg_perceive_ms: float = 0.0

    @property
    def small_brain_intercept_rate(self) -> float:
        total = self.small_brain_hits + self.big_brain_calls
        return self.small_brain_hits / total if total else 0.0


class WindowContext:
    """Per-window worker: independent capture, guard checks, and small/big-brain decisions."""

    def __init__(
        self,
        profile: WindowProfile,
        scheduler: PriorityIOScheduler,
        bus: EventBus,
        guard: ExceptionGuard,
        controller: Any | None = None,
        ocr: LocalOCR | None = None,
        vlm: VLMClient | None = None,
        skill_cache: Any | None = None,
        dry_run: bool = False,
        capture_fn: Callable[[int], tuple[Image.Image, MonitorInfo]] | None = None,
        phash_change_threshold: int = 4,
        world_graph: TopologyGraph | None = None,
    ) -> None:
        self.profile = profile
        self.window_id = profile.window_id
        self.hwnd = profile.hwnd
        self.scheduler = scheduler
        self.bus = bus
        self.guard = guard
        self.controller = controller
        self.ocr = ocr
        self.vlm = vlm
        self.skill_cache = skill_cache
        self.dry_run = dry_run
        self._capture_fn = capture_fn
        self.phash_change_threshold = int(phash_change_threshold)
        self.state = WindowState.ONLINE
        self.small_brain_hits = 0
        self.big_brain_calls = 0
        self.last_phash: int | None = None
        self.last_monitor: MonitorInfo | None = None
        self._last_progress = time.monotonic()
        self._pending_effect: dict[str, Any] | None = None
        self.last_action_summary: dict[str, Any] | None = None
        self.last_click_local: tuple[int, int] | None = None
        # Phase 3C: matched verification text recorded when the guard pauses this window.
        self.last_verify_reason: str = ""
        self._task = profile.custom_prompt or f"Advance window {profile.window_id}"

        # --- Phase 2: micro FSM, action memory, occlusion, navigation, event sync ---
        self.world_graph = world_graph
        self.fsm = MicroFSM(MicroFSM.NAVIGATING if profile.navigation_goal else MicroFSM.IDLE)
        self.memory = ActionMemory(maxlen=5, phash_threshold=self.phash_change_threshold)
        self.occlusion = OcclusionTracker()
        self.navigator = NavigationController(world_graph) if world_graph is not None else None
        self._offline_peers: set[str] = set()
        self._inbox_events: list[Any] = []
        self._inbox_lock = threading.Lock()
        self._publish_timestamps: dict[int, float] = {}
        self._nav_goal: NavigationGoal | None = None
        self._navigation_done = False
        # Perception throttling state.
        self.last_perceive_ms: float = 0.0
        self._perceive_ms_sum: float = 0.0
        self._perceive_count: int = 0
        self._perceive_cycle: int = 0
        self._frame_had_full_ocr: bool = False
        self._last_ocr_phash: int | None = None
        self._cached_ocr_elements: list[TextElement] = []
        self._unsubscribers: list[Callable[[], None]] = []
        self._subscribe_bus()

    @property
    def base_priority(self) -> int:
        return int(IOPriority.P1_LEADER) if self.profile.role_type == "LEADER" else int(IOPriority.P2_NORMAL)

    def capture(self) -> tuple[Image.Image, MonitorInfo]:
        """Capture this window's client area in the background (no focus stealing)."""
        if self._capture_fn is not None:
            return self._capture_fn(self.hwnd)  # type: ignore[arg-type]
        return capture_hwnd(self.hwnd, client_only=True, focus=False)  # type: ignore[arg-type]

    def perceive(self, image: Image.Image) -> list[TextElement]:
        """Layered on-demand ROI perception with unchanged-frame OCR cache reuse."""
        started = time.perf_counter()
        try:
            elements = self._perceive_impl(image)
        except Exception:  # noqa: BLE001 - perception must never break the loop
            elements = []
        self.last_perceive_ms = (time.perf_counter() - started) * 1000.0
        self._perceive_ms_sum += self.last_perceive_ms
        self._perceive_count += 1
        return elements

    def _perceive_impl(self, image: Image.Image) -> list[TextElement]:
        if self.ocr is None:
            self._frame_had_full_ocr = False
            return []
        self._perceive_cycle += 1
        policy = self.profile.perception_policy or {}
        full_ocr_mode = str(policy.get("full_ocr_mode", "auto")).lower()
        reuse = bool(policy.get("reuse_unchanged_ocr", True))
        ocr_rois = self._collect_ocr_rois(policy)
        period = int(policy.get("verify_ocr_interval_cycles", 0) or 0)

        if full_ocr_mode == "always":
            run_full = True
        elif full_ocr_mode == "on_demand":
            run_full = period > 0 and self._perceive_cycle % period == 0
        else:  # "auto"
            run_full = self._has_global_text_rule() or (period > 0 and self._perceive_cycle % period == 0)

        self._frame_had_full_ocr = run_full
        if run_full:
            elements = list(self._full_ocr(image, reuse=reuse))
        else:
            elements = []
        for roi in ocr_rois:
            elements.extend(self._detect_roi(image, roi))
        return self._renumber(elements)

    def _full_ocr(self, image: Image.Image, reuse: bool = True) -> list[TextElement]:
        """Run (or reuse) whole-window OCR.

        SECURITY/REGRESSION NOTE: never pass `roi=None` to `self.ocr.detect` - the double
        parameter `_FakeOCR` test stub does not accept a `roi` keyword.
        """
        if self.ocr is None:
            return []
        if reuse and self._cached_ocr_elements and self._last_ocr_phash is not None:
            if hamming_distance(compute_phash(image), self._last_ocr_phash) <= self.phash_change_threshold:
                return list(self._cached_ocr_elements)
        elements = self.ocr.detect(image, min_confidence=0.5)
        self._last_ocr_phash = compute_phash(image)
        self._cached_ocr_elements = list(elements)
        return elements

    def _detect_roi(self, image: Image.Image, roi: tuple[float, float, float, float]) -> list[TextElement]:
        """Run OCR on a local ROI, tolerating the double-parameter test OCR stub."""
        if self.ocr is None:
            return []
        try:
            return self.ocr.detect(image, min_confidence=0.5, roi=roi)
        except TypeError:
            cropped, (ox, oy) = crop_roi(image, roi)
            els = self.ocr.detect(cropped, min_confidence=0.5)
            return [
                replace(
                    el,
                    bbox=(el.bbox[0] + ox, el.bbox[1] + oy, el.bbox[2] + ox, el.bbox[3] + oy),
                    center=(el.center[0] + ox, el.center[1] + oy),
                )
                for el in els
            ]

    @staticmethod
    def _renumber(elements: list[TextElement]) -> list[TextElement]:
        return [replace(el, index=i) for i, el in enumerate(elements, start=1)]

    def _collect_ocr_rois(self, policy: dict[str, Any]) -> list[tuple[float, float, float, float]]:
        rois: list[tuple[float, float, float, float]] = []
        for raw in policy.get("ocr_rois", []) or []:
            try:
                rois.append(tuple(float(v) for v in raw))  # type: ignore[arg-type]
            except (TypeError, ValueError):
                continue
        goal = self.profile.navigation_goal
        if goal and self.world_graph is not None:
            node_id = self.profile.current_node or str(goal.get("target_node", ""))
            node = self.world_graph.nodes.get(node_id)
            if node is not None and node.calibration is not None and node.calibration.coord_roi:
                rois.append(tuple(node.calibration.coord_roi))
        for rule in self._all_rules():
            if "if_text" in rule and rule.get("roi"):
                try:
                    rois.append(tuple(float(v) for v in rule["roi"]))  # type: ignore[arg-type]
                except (TypeError, ValueError):
                    continue
        deduped: list[tuple[float, float, float, float]] = []
        for roi in rois:
            if roi not in deduped:
                deduped.append(roi)
        return deduped

    def _all_rules(self) -> list[dict[str, Any]]:
        return (
            list(self.profile.local_rules)
            + list(self.profile.interrupt_rules)
            + list(self.profile.publish_rules)
        )

    def _has_global_text_rule(self) -> bool:
        return any("if_text" in rule and not rule.get("roi") for rule in self._all_rules())

    # --- cross-window EventBus subscriptions ---
    def _subscribe_bus(self) -> None:
        if self.bus is None:
            return
        self._unsubscribers.append(self.bus.subscribe("WINDOW_OFFLINE", self._on_peer_offline))
        self._unsubscribers.append(self.bus.subscribe("WINDOW_ONLINE", self._on_peer_online))
        for binding in self.profile.event_bindings:
            topic = str(binding.get("topic", "")).strip()
            if not topic:
                continue
            self._unsubscribers.append(
                self.bus.subscribe(topic, self._make_binding_handler(binding))
            )

    def _on_peer_offline(self, event: Any) -> None:
        if (
            event.source_window_id != self.window_id
            and self.profile.role_type == "LEADER"
            and self.profile.pause_on_peer_offline
        ):
            self._offline_peers.add(event.source_window_id)

    def _on_peer_online(self, event: Any) -> None:
        if event.source_window_id != self.window_id and self.profile.role_type == "LEADER":
            self._offline_peers.discard(event.source_window_id)

    def _make_binding_handler(self, binding: dict[str, Any]) -> Callable[[Any], None]:
        def _handler(event: Any) -> None:
            if event.source_window_id == self.window_id:
                return
            with self._inbox_lock:
                self._inbox_events.append((event, dict(binding)))

        return _handler

    def process_frame(
        self,
        image: Image.Image | None,
        elements: list[TextElement],
        analyze: bool = True,
    ) -> str:
        """Guard + decide + submit a single atomic action for this frame.

        Returns the path taken: `OFFLINE` / `PAUSED_VERIFY` / `PAUSED_PEER_OFFLINE` /
        `EVENT_SYNC` / `INTERRUPT_P0` / `INTERRUPT_POPUP` / `OCCLUSION_RETRY` / `LOCAL` /
        `NAVIGATE` / `LOCAL_SKILL` / `VLM` / `IDLE`. On `PAUSED_VERIFY`/`OFFLINE` NO click is
        ever submitted.
        """
        self.last_action_summary = None
        self.last_click_local = None
        prev_state = self.state
        status = self.guard.inspect(
            self.window_id, image, elements, verify_keywords=self.profile.verify_keywords
        )
        if status == WindowState.PAUSED_VERIFY:
            self.state = WindowState.PAUSED_VERIFY
            get_reason = getattr(self.guard, "get_verify_reason", None)
            self.last_verify_reason = get_reason(self.window_id) if callable(get_reason) else ""
            return "PAUSED_VERIFY"
        if status == WindowState.OFFLINE:
            self.state = WindowState.OFFLINE
            return "OFFLINE"
        if prev_state == WindowState.OFFLINE:
            # Recovered from an offline spell: broadcast a WINDOW_ONLINE so a LEADER resumes.
            self.bus.publish("WINDOW_ONLINE", self.window_id, {"window_id": self.window_id})
        self.state = WindowState.ONLINE

        # LEADER auto-suspends while any peer is offline (zero clicks).
        if (
            self.profile.role_type == "LEADER"
            and self.profile.pause_on_peer_offline
            and self._offline_peers
        ):
            self.state = WindowState.PAUSED_PEER_OFFLINE
            self.fsm.transition(MicroFSM.PAUSED_PEER_OFFLINE)
            return "PAUSED_PEER_OFFLINE"

        # LEADER recovery: all peers are back online -> leave PAUSED_PEER_OFFLINE and
        # restore the micro-FSM so it no longer lingers in the paused state. `self.state`
        # was just reset to ONLINE above, so the entry state (`prev_state`) is consulted as
        # well: that keeps recovery working even when a cross-window event rewrote
        # `fsm.state` in the meantime (BUG-14a).
        if (
            self.profile.role_type == "LEADER"
            and self.profile.pause_on_peer_offline
            and not self._offline_peers
            and (
                prev_state == WindowState.PAUSED_PEER_OFFLINE
                or self.fsm.state == MicroFSM.PAUSED_PEER_OFFLINE
            )
        ):
            self.state = WindowState.ONLINE
            self.fsm.transition(
                MicroFSM.NAVIGATING
                if (self.profile.navigation_goal and not self._navigation_done)
                else MicroFSM.IDLE
            )

        if not analyze or image is None:
            return "IDLE"

        now = time.monotonic()
        cur_phash = compute_phash(image)
        # Track frame progress for HYBRID VLM gating (any meaningful visual change resets it).
        if self.last_phash is None or (
            hamming_distance(cur_phash, self.last_phash) > self.phash_change_threshold
        ):
            self._last_progress = now
        # Validate the previously submitted action against the freshly captured frame.
        self._settle_pending_effect(cur_phash)
        self.memory.settle_latest(cur_phash)
        self.last_phash = cur_phash

        # Fire any due anti-storm publish_rules state broadcasts.
        self._evaluate_publish_rules(image, elements, now)

        # --- cross-window cooperative inbox (EventBus event_bindings) ---
        if self._drain_inbox(elements, now):
            return "EVENT_SYNC"

        # --- interrupt rules: emergency P0 preemption + [JumpBack] popup suspension ---
        interrupt_outcome = self._handle_interrupts(image, elements)
        if interrupt_outcome is not None:
            return interrupt_outcome

        # --- occlusion post-check: clear hotkey + ±15px offset retry ---
        occlusion_action = self.occlusion.check_and_plan_retry(
            image, elements, clear_hotkey=self.profile.clear_occlusion_hotkey
        )
        if occlusion_action is not None:
            self.small_brain_hits += 1
            self._submit(occlusion_action, elements)
            return "OCCLUSION_RETRY"

        # --- small brain 1: deterministic local rules ---
        action = self._plan_local_action(image, elements)
        if action is not None:
            self.small_brain_hits += 1
            self._submit(action, elements)
            return "LOCAL"

        # --- multi-level spatial navigation (macro routing + meso unstick + micro lock) ---
        nav_outcome = self._maybe_navigate(image, elements, now)
        if nav_outcome is not None:
            return nav_outcome

        # --- small brain 2: distilled SkillCache (skip VLM entirely on hit) ---
        record = self._skill_lookup(cur_phash, elements)
        if record is not None:
            self.small_brain_hits += 1
            decision = self._decision_from_skill(record, elements)
            self._pending_effect = {"skill_id": record.skill_id, "vlm": None, "phash": cur_phash}
            self._submit({"kind": "decision", "decision": decision, "priority": None}, elements)
            return "LOCAL_SKILL"

        # --- big brain: VLM, gated so it only wakes on a stalled screen ---
        if not self._should_call_vlm(now):
            return "IDLE"
        action = self._plan_big_brain_action(image, elements, cur_phash)
        if action is not None:
            self.big_brain_calls += 1
            self._pending_effect = {
                "skill_id": None,
                "vlm": {
                    "task": self._task,
                    "phash": cur_phash,
                    "elements": elements,
                    "decision": action["decision"],
                    "monitor": self.last_monitor,
                },
                "phash": cur_phash,
            }
            self._submit(action, elements)
            return "VLM"
        return "IDLE"

    # --- Phase 2 decision helpers ---
    def _evaluate_publish_rules(
        self, image: Image.Image, elements: list[TextElement], now: float
    ) -> None:
        """Broadcast anti-storm state events declared in `profile.publish_rules`."""
        for idx, rule in enumerate(self.profile.publish_rules):
            topic = str(rule.get("topic", "")).strip()
            if not topic or not self._rule_matches(rule, image, elements):
                continue
            cooldown = float(rule.get("cooldown_sec", 2.0))
            last = self._publish_timestamps.get(idx)
            if last is not None and (now - last) < cooldown:
                continue
            self._publish_timestamps[idx] = now
            payload = rule.get("payload")
            self.bus.publish(topic, self.window_id, dict(payload) if isinstance(payload, dict) else {})

    def _rule_matches(
        self, rule: dict[str, Any], image: Image.Image, elements: list[TextElement]
    ) -> bool:
        if "if_text" in rule:
            roi = rule.get("roi")
            candidates = elements
            if roi:
                candidates = [
                    el for el in elements if self._center_in_roi(el.center, roi, image.size)
                ]
            if find_text_matches(candidates, str(rule["if_text"])):
                return True
        if "if_template" in rule:
            if match_template(
                image,
                str(rule["if_template"]),
                threshold=float(rule.get("threshold", 0.85)),
                max_results=1,
                roi=rule.get("roi"),
            ):
                return True
        if "if_hsv" in rule:
            spec = rule["if_hsv"]
            ratio = check_hsv_ratio(
                image, tuple(spec["lower"]), tuple(spec["upper"]), roi=spec.get("roi")
            )
            if ratio >= float(spec.get("min_ratio", 0.3)):
                return True
        return False

    @staticmethod
    def _center_in_roi(
        center: tuple[int, int],
        roi: Any,
        image_size: tuple[int, int] | None = None,
    ) -> bool:
        try:
            rx1, ry1, rx2, ry2 = (float(v) for v in roi)
        except (TypeError, ValueError):
            return True
        # A normalized ROI (all values in [0, 1]) must be scaled to pixels before
        # comparing against the absolute element center coordinates.
        if (
            image_size is not None
            and all(0.0 <= v <= 1.0 for v in (rx1, ry1, rx2, ry2))
        ):
            width, height = image_size
            rx1, rx2 = rx1 * width, rx2 * width
            ry1, ry2 = ry1 * height, ry2 * height
        return rx1 <= center[0] <= rx2 and ry1 <= center[1] <= ry2

    def _drain_inbox(self, elements: list[TextElement], now: float) -> bool:
        """Consume cross-window sync events and preempt for cooperative action."""
        with self._inbox_lock:
            pending = self._inbox_events
            self._inbox_events = []
        if not pending:
            return False
        for _event, binding in pending:
            self.fsm.force_state(binding.get("target_state", MicroFSM.SYNC_ACTION))
            if self.navigator is not None:
                self.navigator.reset()
            action = self._binding_action(binding, elements)
            if action is not None:
                action = dict(action)
                action["priority"] = binding.get("priority", action.get("priority"))
                self.small_brain_hits += 1
                self._submit(action, elements)
        return True

    def _binding_action(
        self, binding: dict[str, Any], elements: list[TextElement]
    ) -> dict[str, Any] | None:
        if "hotkey" in binding:
            return {"kind": "hotkey", "keys": [str(k) for k in binding["hotkey"]]}
        if "if_text" in binding:
            matches = find_text_matches(elements, str(binding["if_text"]))
            if matches:
                return {
                    "kind": "click_point",
                    "point": matches[0].center,
                    "clicks": int(binding.get("clicks", 1)),
                    "button": str(binding.get("button", "left")),
                }
        if "click_point" in binding:
            point = binding["click_point"]
            return {
                "kind": "click_point",
                "point": (int(point[0]), int(point[1])),
                "clicks": int(binding.get("clicks", 1)),
                "button": str(binding.get("button", "left")),
            }
        return None

    def _handle_interrupts(
        self, image: Image.Image, elements: list[TextElement]
    ) -> str | None:
        """Emergency P0 preemption and `[JumpBack]` modal-popup suspension / restore."""
        for rule in self.profile.interrupt_rules:
            if not self._rule_matches(rule, image, elements):
                continue
            if bool(rule.get("emergency", False)):
                keys = [str(k) for k in rule.get("hotkey", self.profile.default_hotkey)]
                self.small_brain_hits += 1
                self._submit(
                    {"kind": "hotkey", "keys": keys, "priority": int(IOPriority.P0_CRITICAL)},
                    elements,
                )
                return "INTERRUPT_P0"
            self.fsm.push_interrupt(MicroFSM.SUSPENDED_POPUP)
            self.small_brain_hits += 1
            self._submit(self._rule_action_for(rule, image, elements), elements)
            return "INTERRUPT_POPUP"

        if self.fsm.state == MicroFSM.SUSPENDED_POPUP:
            # The popup that suspended us is gone -> pop the [JumpBack] stack and restore.
            self.fsm.transition(MicroFSM.IDLE)
            self.fsm.jump_back()
        return None

    def _rule_action_for(
        self, rule: dict[str, Any], image: Image.Image, elements: list[TextElement]
    ) -> dict[str, Any]:
        if "hotkey" in rule:
            return {"kind": "hotkey", "keys": [str(k) for k in rule["hotkey"]]}
        if "if_text" in rule:
            # Honour the rule's `roi` so a same-named button on the main screen cannot be
            # picked over the intended popup target (BUG-10).
            roi = rule.get("roi")
            candidates = elements
            if roi:
                candidates = [
                    el for el in elements if self._center_in_roi(el.center, roi, image.size)
                ]
            matches = find_text_matches(candidates, str(rule["if_text"]))
            if matches:
                return self._click_action(matches[0], rule)
        if "if_template" in rule:
            hits = match_template(
                image,
                str(rule["if_template"]),
                threshold=float(rule.get("threshold", 0.85)),
                max_results=1,
                roi=rule.get("roi"),
            )
            if hits:
                return self._click_action(hits[0], rule)
        return self._hotkey_action(rule)

    def _maybe_navigate(
        self, image: Image.Image, elements: list[TextElement], now: float
    ) -> str | None:
        if self.navigator is None or not self.profile.navigation_goal or self._navigation_done:
            return None
        if self._nav_goal is None:
            self._nav_goal = self._build_nav_goal()
            if self._nav_goal is None:
                return None
        node = self.profile.current_node or self._nav_goal.target_node
        try:
            result = self.navigator.step(
                node, self._nav_goal, image, elements, ocr=self.ocr, now=now
            )
        except Exception:  # noqa: BLE001 - navigation failures fall through to VLM
            return None

        if result.status == "STUCK_ABORT":
            self.bus.publish("NAVIGATION_STUCK", self.window_id, {"node": node})
            return None
        if result.status == "ARRIVED":
            self._navigation_done = True
            if result.action is not None:
                self.small_brain_hits += 1
                self._submit(result.action, elements)
                return "NAVIGATE"
            return None
        if result.action is not None:
            self.small_brain_hits += 1
            self._submit(result.action, elements)
            return "NAVIGATE"
        return None

    def _build_nav_goal(self) -> NavigationGoal | None:
        raw = self.profile.navigation_goal
        if not isinstance(raw, dict):
            return None
        valid = {f.name for f in fields(NavigationGoal)}
        kwargs = {k: v for k, v in raw.items() if k in valid}
        if "target_pos" in kwargs and kwargs["target_pos"] is not None:
            tp = kwargs["target_pos"]
            kwargs["target_pos"] = (float(tp[0]), float(tp[1]))
        try:
            return NavigationGoal(**kwargs)
        except TypeError:
            return None

    def _plan_big_brain_action(
        self,
        image: Image.Image,
        elements: list[TextElement],
        cur_phash: int,
    ) -> dict[str, Any] | None:
        if self.vlm is None:
            return None
        if not self._frame_had_full_ocr:
            # Perception skipped the whole-window OCR this frame - run it once before the VLM
            # so the Set-of-Mark annotation is complete.
            full = self._full_ocr(image, reuse=True)
            if full:
                elements = full
        history = self.memory.format_history()
        hint = self.memory.build_reflection_hint(self.profile.clear_occlusion_hotkey)
        monitor = self.last_monitor or MonitorInfo(-1, 0, 0, image.width, image.height)
        try:
            decision = self._call_vlm(image, elements, history, hint, monitor)
        except Exception:  # noqa: BLE001
            return None
        act_name = str(decision.get("action", "")).strip().lower()
        if act_name in {"", "done", "wait"}:
            return None
        self.memory.append_pending(act_name, self._decision_target_desc(decision, elements), cur_phash)
        return {"kind": "decision", "decision": decision, "priority": None}

    def _call_vlm(
        self,
        image: Image.Image,
        elements: list[TextElement],
        history: list[str] | None,
        hint: str | None,
        monitor: MonitorInfo,
    ) -> dict[str, Any]:
        """Call `vlm.decide_action`, conditionally passing `reflection_hint` (regression safe)."""
        kwargs: dict[str, Any] = {
            "image": image,
            "task": self.profile.custom_prompt or f"Advance window {self.window_id}",
            "elements": elements,
            "monitor": monitor,
            "history": history,
        }
        if hint:
            try:
                return self.vlm.decide_action(reflection_hint=hint, **kwargs)
            except TypeError:
                fallback = list(history or [])
                fallback.append(f"[Reflection] {hint}")
                kwargs["history"] = fallback
                return self.vlm.decide_action(**kwargs)
        return self.vlm.decide_action(**kwargs)

    @staticmethod
    def _decision_target_desc(
        decision: dict[str, Any], elements: list[TextElement]
    ) -> str:
        """Build a normalized, pixel-free target description for the action memory."""
        action = str(decision.get("action", "")).strip().lower()
        if action == "click_element":
            try:
                eid = int(decision.get("element_id", -1))
            except (TypeError, ValueError):
                eid = -1
            match = next((el for el in elements if el.index == eid), None)
            label = match.text if match is not None else "?"
            return f"element[{eid}] {label!r}"
        if action in {"click", "scroll"}:
            return f"normalized=({decision.get('nx')}, {decision.get('ny')})"
        if action == "hotkey":
            return f"hotkey {decision.get('keys', [])}"
        if action == "type_text":
            return f"type_text {decision.get('text', '')!r}"
        return action or "unknown"

    def _should_call_vlm(self, now: float) -> bool:
        """HYBRID wakes the VLM only after the screen has stalled; PURE_VLM is ungated."""
        if self.vlm is None:
            return False
        mode = str(self.profile.mode).upper()
        if mode == "FAST_LOCAL":
            return False
        if mode == "PURE_VLM":
            return True
        return (now - self._last_progress) >= float(self.profile.vlm_fallback_timeout_sec)

    def _skill_lookup(self, cur_phash: int, elements: list[TextElement]) -> Any | None:
        if self.skill_cache is None:
            return None
        try:
            return self.skill_cache.lookup(
                self._task, cur_phash, elements, window_role=self.profile.role_type
            )
        except Exception:  # noqa: BLE001
            return None

    def _decision_from_skill(self, record: Any, elements: list[TextElement]) -> dict[str, Any]:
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
                    return self._normalize(resolved)
            if action_json.get("nx") is not None and action_json.get("ny") is not None:
                return {
                    "action": "click",
                    "nx": action_json["nx"],
                    "ny": action_json["ny"],
                    "button": action_json.get("button", "left"),
                    "clicks": action_json.get("clicks", 1),
                    "reason": "skill_cache",
                }
        return self._normalize(action_json)

    @staticmethod
    def _normalize(decision: dict[str, Any]) -> dict[str, Any]:
        """Apply the shared VLM action-alias normalization from the agent module."""
        try:
            from pc_control.agent import _normalize_decision

            return _normalize_decision(decision)
        except Exception:  # noqa: BLE001 - never let normalization break the loop
            return dict(decision)

    def _settle_pending_effect(self, cur_phash: int) -> None:
        """After a submitted action, hit/fail the SkillCache or distill a verified VLM action."""
        effect = self._pending_effect
        if effect is None:
            return
        self._pending_effect = None
        if self.skill_cache is None:
            return
        progressed = hamming_distance(cur_phash, int(effect["phash"])) > self.phash_change_threshold
        skill_id = effect.get("skill_id")
        try:
            if skill_id is not None:
                if progressed:
                    self.skill_cache.mark_hit(skill_id)
                else:
                    self.skill_cache.mark_failure(skill_id)
            vlm = effect.get("vlm")
            if vlm is not None and progressed:
                self.skill_cache.record(
                    vlm["task"],
                    vlm["phash"],
                    vlm["elements"],
                    vlm["decision"],
                    vlm["monitor"],
                    window_role=self.profile.role_type,
                )
        except Exception:  # noqa: BLE001
            pass

    # --- local rules (small brain) ---
    def _plan_local_action(
        self,
        image: Image.Image,
        elements: list[TextElement],
    ) -> dict[str, Any] | None:
        for idx, rule in enumerate(self.profile.local_rules):
            if "if_text" in rule:
                roi = rule.get("roi")
                candidates = elements
                if roi:
                    candidates = [
                        el for el in elements if self._center_in_roi(el.center, roi, image.size)
                    ]
                matches = find_text_matches(candidates, str(rule["if_text"]))
                if matches:
                    action = self._rule_action(matches[0], rule)
                    self._maybe_arm_occlusion(idx, rule, matches[0], action)
                    return action
            if "if_template" in rule:
                hits = match_template(
                    image,
                    str(rule["if_template"]),
                    threshold=float(rule.get("threshold", 0.85)),
                    max_results=1,
                    roi=rule.get("roi"),
                )
                if hits:
                    action = self._rule_action(hits[0], rule)
                    self._maybe_arm_occlusion(idx, rule, hits[0], action)
                    return action
            if "if_hsv" in rule:
                spec = rule["if_hsv"]
                ratio = check_hsv_ratio(
                    image,
                    tuple(spec["lower"]),
                    tuple(spec["upper"]),
                    roi=spec.get("roi"),
                )
                if ratio >= float(spec.get("min_ratio", 0.3)):
                    return self._hotkey_action(rule)
        return None

    def _maybe_arm_occlusion(
        self,
        idx: int,
        rule: dict[str, Any],
        element: TextElement,
        action: dict[str, Any],
    ) -> None:
        """Arm the occlusion tracker when a click rule declares a post-click expectation."""
        if action.get("kind") != "click_point":
            return
        expect_text = rule.get("expect_text")
        expect_template = rule.get("expect_template")
        if not expect_text and not expect_template:
            return
        self.occlusion.arm(
            str(rule.get("rule_id", f"local_{idx}")),
            (int(element.center[0]), int(element.center[1])),
            expect_text=str(expect_text) if expect_text else None,
            expect_template=str(expect_template) if expect_template else None,
            threshold=float(rule.get("expect_threshold", rule.get("threshold", 0.85))),
        )

    def _hotkey_action(self, rule: dict[str, Any]) -> dict[str, Any]:
        keys = [str(k) for k in rule.get("hotkey", self.profile.default_hotkey)]
        return {"kind": "hotkey", "keys": keys, "priority": rule.get("priority")}

    def _rule_action(self, element: TextElement, rule: dict[str, Any]) -> dict[str, Any]:
        """Return a hotkey action when the rule opts in, otherwise a click at the element."""
        if str(rule.get("action", "")).strip().lower() == "hotkey":
            return self._hotkey_action(rule)
        return self._click_action(element, rule)

    def _click_action(self, element: TextElement, rule: dict[str, Any]) -> dict[str, Any]:
        return {
            "kind": "click_point",
            "point": element.center,
            "clicks": int(rule.get("clicks", 1)),
            "button": str(rule.get("button", "left")),
            "priority": rule.get("priority"),
        }

    def _priority_for(self, action: dict[str, Any]) -> IOPriority:
        override = action.get("priority")
        if override is not None:
            return IOPriority(int(override))
        return IOPriority(self.base_priority)

    def _submit(self, action: dict[str, Any], elements: list[TextElement]) -> None:
        monitor = self.last_monitor
        priority = self._priority_for(action)
        kind = action.get("kind")

        if kind == "click_point":
            point = action["point"]
            pt = (int(point[0]), int(point[1]))
            clicks = int(action.get("clicks", 1))
            button = str(action.get("button", "left"))
            self.last_click_local = pt
            self.last_action_summary = {
                "kind": "click_point",
                "point": [pt[0], pt[1]],
                "button": button,
                "clicks": clicks,
            }

            def _fn() -> tuple[int, int]:
                if monitor is None:
                    return pt
                sx = monitor.left + pt[0]
                sy = monitor.top + pt[1]
                if not self.dry_run and self.controller is not None:
                    self.controller.click(sx, sy, button=button, clicks=clicks)
                return sx, sy

            self.scheduler.submit_sync(priority, self.window_id, self.hwnd, _fn, dry_run=self.dry_run)
            return

        if kind == "hotkey":
            keys = list(action.get("keys", []))
            self.last_action_summary = {"kind": "hotkey", "keys": keys}

            def _hotkey_fn() -> None:
                if keys and not self.dry_run and self.controller is not None:
                    self.controller.hotkey(*keys)

            self.scheduler.submit_sync(priority, self.window_id, self.hwnd, _hotkey_fn, dry_run=self.dry_run)
            return

        if kind == "decision":
            decision = self._normalize(dict(action.get("decision", {})))
            frame_elements = list(elements)
            self.last_click_local = self._resolve_decision_local_point(decision, frame_elements, monitor)
            self.last_action_summary = {"kind": "decision", "decision": decision}

            def _decision_fn() -> None:
                self._execute_decision(decision, frame_elements)

            self.scheduler.submit_sync(priority, self.window_id, self.hwnd, _decision_fn, dry_run=self.dry_run)

    @staticmethod
    def _resolve_decision_local_point(
        decision: dict[str, Any],
        elements: list[TextElement],
        monitor: MonitorInfo | None,
    ) -> tuple[int, int] | None:
        """Resolve local window coordinates for SoM trace highlight."""
        act = str(decision.get("action", "")).strip().lower()
        if act == "click_element":
            try:
                eid = int(decision.get("element_id", -1))
            except (TypeError, ValueError):
                return None
            match = next((el for el in elements if el.index == eid), None)
            return (int(match.center[0]), int(match.center[1])) if match is not None else None
        if act in {"click", "scroll"} and "nx" in decision and "ny" in decision and monitor is not None:
            sx, sy = normalized_to_screen(decision["nx"], decision["ny"], monitor)
            return sx - monitor.left, sy - monitor.top
        return None

    def _execute_decision(self, decision: dict[str, Any], elements: list[TextElement]) -> None:
        """Execute a VLM decision on this window's monitor (no UIA re-query)."""
        if self.dry_run or self.controller is None:
            return
        monitor = self.last_monitor
        if monitor is None:
            return
        decision = self._normalize(decision)
        action = str(decision.get("action", "")).strip().lower()
        if action == "click_element":
            try:
                element_id = int(decision.get("element_id", -1))
            except (TypeError, ValueError):
                element_id = -1
            element = next((el for el in elements if el.index == element_id), None)
            if element is None:
                return
            sx = monitor.left + int(element.center[0])
            sy = monitor.top + int(element.center[1])
            self.controller.click(
                sx,
                sy,
                button=str(decision.get("button", "left")),
                clicks=int(decision.get("clicks", 1)),
            )
        elif action == "click" and "nx" in decision and "ny" in decision:
            sx, sy = normalized_to_screen(decision["nx"], decision["ny"], monitor)
            self.controller.click(sx, sy, button=str(decision.get("button", "left")), clicks=int(decision.get("clicks", 1)))
        elif action == "hotkey":
            keys = [str(k) for k in decision.get("keys", [])]
            if keys:
                self.controller.hotkey(*keys)
        elif action == "type_text":
            self.controller.type_text(str(decision.get("text", "")), press_enter=bool(decision.get("press_enter", False)))
        elif action == "scroll":
            sx, sy = normalized_to_screen(decision.get("nx", 500), decision.get("ny", 500), monitor)
            self.controller.scroll(int(decision.get("amount", -300)), x=sx, y=sy)
        elif action == "drag":
            x1, y1 = normalized_to_screen(decision["start_nx"], decision["start_ny"], monitor)
            x2, y2 = normalized_to_screen(decision["end_nx"], decision["end_ny"], monitor)
            self.controller.drag(x1, y1, x2, y2)


class MultiWindowEngine:
    """Orchestrates multiple `WindowContext`s over the shared scheduler and event bus."""

    def __init__(
        self,
        profiles: list[WindowProfile],
        controller: Any | None = None,
        ocr: LocalOCR | None = None,
        vlm: VLMClient | None = None,
        dry_run: bool = False,
        trace_dir: str | None = None,
        max_cycles: int | None = None,
        cycle_interval: float = 0.2,
        skill_cache: Any | None = None,
        alert_notifier: AlertNotifier | None = None,
        starvation_seconds: float = 3.0,
        world_graph: TopologyGraph | None = None,
        web_hub: Any | None = None,
    ) -> None:
        enable_dpi_awareness()
        assign_unique_hwnds(profiles)
        self.profiles = profiles
        self.controller = controller
        self.ocr = ocr
        self.vlm = vlm
        self.dry_run = dry_run
        self.trace_dir = trace_dir
        self.max_cycles = max_cycles
        self.cycle_interval = float(cycle_interval)
        self.world_graph = world_graph
        self._trace_lock = threading.Lock()
        self.scheduler = PriorityIOScheduler(starvation_seconds=starvation_seconds)
        self.bus = EventBus()
        self.metrics = EngineMetrics()
        self.notifier = alert_notifier or AlertNotifier()
        self.guard = ExceptionGuard(
            alert_notifier=self.notifier,
            bus=self.bus,
            scheduler=self.scheduler,
        )
        self.contexts: list[WindowContext] = [
            WindowContext(
                profile=profile,
                scheduler=self.scheduler,
                bus=self.bus,
                guard=self.guard,
                controller=controller,
                ocr=ocr,
                vlm=vlm,
                skill_cache=skill_cache,
                dry_run=dry_run,
                world_graph=world_graph,
            )
            for profile in profiles
        ]
        # --- Phase 3C: optional local web dashboard / manual-takeover hub ---
        self.web_hub = web_hub
        if self.web_hub is not None:
            attach = getattr(self.web_hub, "attach_engine", None)
            if callable(attach):
                attach(self)
            hub_url = getattr(self.web_hub, "dashboard_url", None)
            if hub_url:
                self.notifier.dashboard_url = hub_url

    def run(self, stop_event: threading.Event | None = None) -> EngineMetrics:
        """Run the capture -> guard -> decide -> act loop until done or stopped."""
        if self.web_hub is not None:
            attach = getattr(self.web_hub, "attach_engine", None)
            if callable(attach):
                attach(self, stop_event)
        cycles = 0
        try:
            with ThreadPoolExecutor(max_workers=max(1, len(self.contexts))) as pool:
                while self.max_cycles is None or cycles < self.max_cycles:
                    if stop_event is not None and stop_event.is_set():
                        break
                    if self.scheduler.is_paused:
                        time.sleep(self.cycle_interval)
                        continue
                    cur_cycle = cycles + 1
                    results = list(pool.map(lambda ctx: self._run_context_cycle(ctx, cur_cycle), self.contexts))
                    cycles += 1
                    # Phase 3C: refresh live metrics every cycle so the web dashboard and
                    # MCP `multi_window_status` observe progress while the engine keeps running.
                    self._sync_metrics(cycles)
                    if all(result == "PAUSED_VERIFY" for result in results) and self.scheduler.is_paused:
                        time.sleep(self.cycle_interval)
                    time.sleep(self.cycle_interval)
            self._sync_metrics(cycles)
            return self.metrics
        finally:
            # Guarantee the I/O worker thread is torn down and no waiter is left blocked,
            # even when stop_event / an exception unwinds the loop.
            self.scheduler.shutdown()

    def _sync_metrics(self, cycles: int | None = None) -> None:
        """Refresh the live `self.metrics` snapshot from the scheduler and windows."""
        metrics = self.metrics
        if cycles is not None:
            metrics.cycles = int(cycles)
        metrics.completed_io_count = self.scheduler.completed_count
        metrics.io_conflict_count = self.scheduler.conflict_count
        metrics.small_brain_hits = sum(ctx.small_brain_hits for ctx in self.contexts)
        metrics.big_brain_calls = sum(ctx.big_brain_calls for ctx in self.contexts)
        metrics.avg_perceive_ms = self._aggregate_perceive_ms()

    def snapshot_metrics(self) -> EngineMetrics:
        """Return a copy of the current live metrics without exposing the mutable object."""
        self._sync_metrics()
        return replace(self.metrics)

    def _aggregate_perceive_ms(self) -> float:
        """Arithmetic mean of every window's perception latency (milliseconds)."""
        total_ms = sum(ctx._perceive_ms_sum for ctx in self.contexts)
        total_count = sum(ctx._perceive_count for ctx in self.contexts)
        return total_ms / total_count if total_count else 0.0

    def _run_context_cycle(self, context: WindowContext, cycle_idx: int = 1) -> str:
        if context.state in {WindowState.PAUSED_VERIFY, WindowState.STOPPED}:
            return context.state.value
        try:
            image, monitor = context.capture()
        except LookupError:
            context.state = self.guard.note_offline(context.window_id, "invalid_hwnd")
            return "OFFLINE"
        except Exception:  # noqa: BLE001
            context.state = self.guard.note_offline(context.window_id, "capture_failed")
            return "OFFLINE"
        context.last_monitor = monitor
        elements = context.perceive(image)
        outcome = context.process_frame(image, elements)
        if self.web_hub is not None:
            try:
                self.web_hub.update_frame(context.window_id, image, elements, outcome)
            except Exception:  # noqa: BLE001 - the dashboard must never break automation
                pass
        if self.trace_dir:
            self._save_context_trace(cycle_idx, context, image, elements, outcome)
        return outcome

    def _save_context_trace(
        self,
        cycle_idx: int,
        context: WindowContext,
        image: Image.Image,
        elements: list[TextElement],
        outcome: str,
    ) -> None:
        """Persist per-window SoM-annotated cycle screenshot and append trace.jsonl."""
        if not self.trace_dir:
            return
        try:
            safe_wid = (
                "".join(ch if (ch.isalnum() or ch in "-_.") else "_" for ch in context.window_id)
                or "window"
            )
            out_dir = Path(self.trace_dir)
            win_dir = out_dir / safe_wid
            win_dir.mkdir(parents=True, exist_ok=True)
            vis = annotate_som(image, elements, highlight_point=context.last_click_local)
            vis.save(win_dir / f"cycle_{cycle_idx:04d}.png")
            record = {
                "cycle": cycle_idx,
                "timestamp": time.time(),
                "window_id": context.window_id,
                "hwnd": context.hwnd,
                "state": context.state.value,
                "outcome": outcome,
                "elements_count": len(elements),
                "perceive_ms": context.last_perceive_ms,
                "action": context.last_action_summary,
                "click_local": list(context.last_click_local) if context.last_click_local else None,
            }
            with self._trace_lock:
                with (out_dir / "trace.jsonl").open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:  # noqa: BLE001 - never let trace I/O break the automation loop
            pass
