"""Phase 1 (MVP) offline unit tests: perception ops, skill cache, and multi-window kernel.

These tests are fully offline: no real network, no real desktop window, and no real
physical mouse/keyboard input. Win32/GDI paths are never exercised here.
"""

from __future__ import annotations

import sys
import threading
import time
import types
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, call

import numpy as np
from PIL import Image, ImageDraw
import pytest

from pc_control.multi_window import (
    AlertNotifier,
    EventBus,
    ExceptionGuard,
    IOPriority,
    MultiWindowEngine,
    PriorityIOScheduler,
    WindowContext,
    WindowProfile,
    WindowState,
    assign_unique_hwnds,
    load_multi_window_config,
)
from pc_control.screen import MonitorInfo, WindowInfo
from pc_control.skill_cache import SkillCache
from pc_control.vision import (
    LocalOCR,
    OnnxDetector,
    TextElement,
    check_hsv_ratio,
    compute_phash,
    crop_roi,
    hamming_distance,
    match_template,
)


# --------------------------------------------------------------------------- #
# 1. pHash + Hamming distance
# --------------------------------------------------------------------------- #
def test_phash_and_hamming_distance() -> None:
    height, width = 64, 64
    yy, xx = np.mgrid[0:height, 0:width]

    # A rich low-frequency pattern (several sinusoids) so the DCT block coefficients are
    # well separated from the median and stable against tiny perturbations.
    base = (
        128.0
        + 60.0 * np.sin(2 * np.pi * xx / width)
        + 50.0 * np.cos(2 * np.pi * yy / height)
        + 40.0 * np.sin(2 * np.pi * (xx + yy) / width)
    )
    base = np.clip(base, 0, 255).astype(np.uint8)
    base_img = Image.fromarray(np.stack([base] * 3, axis=-1))

    base_hash = compute_phash(base_img)
    assert 0 <= base_hash < (1 << 64)
    # Identical image -> distance 0.
    assert hamming_distance(base_hash, base_hash) == 0

    # Slight noise -> only a few low-frequency bits flip.
    rng = np.random.default_rng(7)
    noise = rng.integers(-2, 3, size=(height, width, 3), dtype=np.int16)
    noisy = np.clip(base.astype(np.int16)[..., None] + noise, 0, 255).astype(np.uint8)
    noisy_hash = compute_phash(Image.fromarray(noisy))
    assert hamming_distance(base_hash, noisy_hash) <= 4

    # A structurally very different pattern (fine checkerboard) -> many bits differ.
    checker = ((((xx // 2 + yy // 2) % 2) * 220).astype(np.uint8))
    checker_img = Image.fromarray(np.stack([checker] * 3, axis=-1))
    assert hamming_distance(base_hash, compute_phash(checker_img)) > 10

    # ROI support: a full-extent ROI must equal the whole-image hash.
    assert compute_phash(base_img, roi=(0.0, 0.0, 1.0, 1.0)) == base_hash
    partial = compute_phash(base_img, roi=(0.0, 0.0, 0.5, 0.5))
    assert 0 <= partial < (1 << 64)


# --------------------------------------------------------------------------- #
# 2. crop_roi + coordinate offset restoration
# --------------------------------------------------------------------------- #
def test_crop_roi_and_coordinate_offset_restoration() -> None:
    image = Image.new("RGB", (200, 100), color=(255, 255, 255))
    roi = (0.25, 0.2, 0.75, 0.8)
    cropped, (offset_x, offset_y) = crop_roi(image, roi)
    assert cropped.size == (100, 60)
    assert (offset_x, offset_y) == (50, 20)

    with pytest.raises(ValueError):
        crop_roi(image, (0.5, 0.5, 0.5, 0.8))

    # --- LocalOCR.detect(..., roi=...) restores absolute coordinates ---
    def fake_engine(arr: Any) -> tuple[list[Any], None]:
        # One detection at local pixel box (10, 5)-(40, 25) inside the cropped image.
        # RapidOCR result item layout: [ [ [x, y] x4 ], text, confidence ].
        return ([[[[10, 5], [40, 5], [40, 25], [10, 25]], "按钮", 0.99]], None)

    ocr = LocalOCR()
    ocr._engine = fake_engine  # bypass the lazy RapidOCR import

    elements = ocr.detect(image, roi=roi)
    assert len(elements) == 1
    el = elements[0]
    assert el.bbox == (60, 25, 90, 45)  # local + (50, 20), NOT (10, 5, 40, 25)
    assert el.center == (75, 35)
    assert el.bbox[0] > offset_x

    # Without roi, the local coordinates are returned unchanged.
    plain = ocr.detect(image)
    assert plain[0].bbox == (10, 5, 40, 25)

    # --- match_template(..., roi=...) restores absolute coordinates ---
    canvas = Image.new("RGB", (200, 150), color=(25, 30, 40))
    draw = ImageDraw.Draw(canvas)
    draw.rectangle([130, 80, 159, 109], fill=(220, 180, 40))
    draw.line([133, 83, 156, 106], fill=(20, 20, 20), width=2)
    needle = canvas.crop((130, 80, 160, 110))

    template_roi = (0.5, 0.4, 1.0, 1.0)  # x:100..200, y:60..150 -> offset (100, 60)
    matches = match_template(canvas, needle, threshold=0.95, roi=template_roi)
    assert matches
    assert any(abs(m.center[0] - 145) <= 2 and abs(m.center[1] - 95) <= 2 for m in matches)


# --------------------------------------------------------------------------- #
# 3. RGBA Alpha Mask template matching (NaN/Inf sanitization)
# --------------------------------------------------------------------------- #
def test_match_template_with_rgba_alpha_mask() -> None:
    icon = Image.new("RGBA", (40, 40), (0, 0, 0, 0))
    icon_draw = ImageDraw.Draw(icon)
    icon_draw.ellipse([5, 5, 34, 34], fill=(230, 60, 60, 255))
    icon_draw.rectangle([16, 16, 23, 23], fill=(20, 200, 240, 255))

    # Two very different backgrounds.
    checker = Image.new("RGB", (200, 150), color=(70, 70, 70))
    cd = ImageDraw.Draw(checker)
    for gy in range(0, 150, 20):
        for gx in range(0, 200, 20):
            if (gx // 20 + gy // 20) % 2 == 0:
                cd.rectangle([gx, gy, gx + 19, gy + 19], fill=(160, 160, 160))

    stripes = Image.new("RGB", (200, 150), color=(20, 20, 20))
    sd = ImageDraw.Draw(stripes)
    for sx in range(0, 200, 16):
        sd.line([sx, 0, sx, 150], fill=(200, 180, 60), width=6)

    paste_at = (100, 60)
    expected_center = (paste_at[0] + 20, paste_at[1] + 20)

    for background in (checker, stripes):
        canvas = background.copy()
        canvas.paste(icon, paste_at, icon)
        matches = match_template(canvas, icon, threshold=0.9, use_alpha_mask=True)
        assert matches, "alpha-masked template failed to match"
        # No inf/nan crashes: every score must be finite and in a sane range.
        for m in matches:
            assert np.isfinite(m.confidence)
            assert -1.0 <= m.confidence <= 1.5
        assert any(
            abs(m.center[0] - expected_center[0]) <= 2 and abs(m.center[1] - expected_center[1]) <= 2
            for m in matches
        )


# --------------------------------------------------------------------------- #
# 4. HSV ratio
# --------------------------------------------------------------------------- #
def test_check_hsv_ratio() -> None:
    img = Image.new("RGB", (100, 100), color=(128, 128, 128))
    left_half = Image.new("RGB", (50, 100), color=(255, 0, 0))
    img.paste(left_half, (0, 0))

    ratio = check_hsv_ratio(img, (0, 120, 120), (10, 255, 255))
    assert abs(ratio - 0.5) < 0.05

    # ROI-restricted ratio: right half contains no red.
    roi_ratio = check_hsv_ratio(img, (0, 120, 120), (10, 255, 255), roi=(0.5, 0.0, 1.0, 1.0))
    assert roi_ratio == 0.0


# --------------------------------------------------------------------------- #
# 5. OnnxDetector post-processing with a mock InferenceSession
# --------------------------------------------------------------------------- #
class _FakeNode:
    name = "images"


class _FakeSession:
    def __init__(self, output: np.ndarray) -> None:
        self._output = output

    def get_inputs(self) -> list[_FakeNode]:
        return [_FakeNode()]

    def run(self, output_names: Any, input_feed: Any) -> list[np.ndarray]:
        return [self._output]


def test_onnx_detector_postprocess_with_mock_session(monkeypatch: pytest.MonkeyPatch) -> None:
    # Simulated YOLOv8 output: (1, 4 + num_classes, num_anchors) = (1, 6, 10).
    tensor = np.zeros((1, 6, 10), dtype=np.float32)
    # Anchor 0: class "cat", box center (50, 40), size 20x20.
    tensor[0, 0:4, 0] = (50, 40, 20, 20)
    tensor[0, 4, 0], tensor[0, 5, 0] = 0.90, 0.05
    # Anchor 1: near-duplicate of anchor 0 -> must be suppressed by NMS.
    tensor[0, 0:4, 1] = (51, 41, 21, 21)
    tensor[0, 4, 1], tensor[0, 5, 1] = 0.80, 0.06
    # Anchor 2: class "dog", box center (150, 60), size 30x30.
    tensor[0, 0:4, 2] = (150, 60, 30, 30)
    tensor[0, 4, 2], tensor[0, 5, 2] = 0.10, 0.85
    # Remaining anchors stay below the confidence threshold.
    tensor[0, 4, 3:] = 0.05
    tensor[0, 5, 3:] = 0.04

    fake_ort = types.ModuleType("onnxruntime")
    fake_ort.InferenceSession = lambda *a, **k: _FakeSession(tensor)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "onnxruntime", fake_ort)

    # input_size == image size -> letterbox scale 1, no padding -> tensor coords == image coords.
    detector = OnnxDetector("fake.onnx", class_names=["cat", "dog"], input_size=(200, 100))
    image = Image.new("RGB", (200, 100), color=(10, 20, 30))

    elements = detector.detect(image, conf_threshold=0.45, iou_threshold=0.45)
    assert len(elements) == 2  # duplicate suppressed by NMS
    assert all(el.source == "onnx" for el in elements)
    assert all(el.control_type == "Object" for el in elements)

    by_label = {el.text: el for el in elements}
    assert abs(by_label["cat"].center[0] - 50) <= 2
    assert abs(by_label["cat"].center[1] - 40) <= 2
    assert abs(by_label["dog"].center[0] - 150) <= 2
    assert abs(by_label["dog"].center[1] - 60) <= 2

    # ROI support: a full-extent ROI equals the no-ROI call, and a sub-ROI shifts
    # coordinates back into the original image space (offset added, never local coords).
    full = detector.detect(image, roi=(0.0, 0.0, 1.0, 1.0))
    assert {el.text for el in full} == {"cat", "dog"}

    roi_x1 = 0.25
    offset_x = int(round(roi_x1 * image.width))  # 50
    sub = detector.detect(image, roi=(roi_x1, 0.0, 1.0, 1.0))
    assert sub
    assert all(el.bbox[0] >= offset_x for el in sub)


# --------------------------------------------------------------------------- #
# 6. SkillCache 64-bit pHash roundtrip + lookup + eviction
# --------------------------------------------------------------------------- #
def test_skill_cache_64bit_phash_roundtrip_and_lookup(tmp_path: Path) -> None:
    cache = SkillCache(tmp_path / "nested" / "skills.db")
    try:
        elements = [
            TextElement(1, "确定", 0.99, (10, 10, 50, 30), (30, 20)),
            TextElement(2, "取消", 0.95, (60, 10, 120, 30), (90, 20)),
        ]
        monitor = MonitorInfo(index=-1, left=0, top=0, width=200, height=100)
        decision = {"action": "click_element", "element_id": 1, "button": "left", "clicks": 1}

        # Unsigned 64-bit pHash with the top bit set (>= 2**63) -> would overflow a signed INTEGER.
        phash = (1 << 63) | 0x00000000ABCDEF01
        assert phash >= (1 << 63)

        skill_id = cache.record("Open Dialog", phash, elements, decision, monitor)
        assert skill_id > 0

        rec = cache.lookup("Open Dialog", phash, elements)
        assert rec is not None
        assert rec.phash == phash  # exact 64-bit roundtrip through TEXT hex storage
        assert "确定" in rec.anchor_texts
        assert rec.window_role == "DEFAULT"

        # Near-identical pHash within the Hamming threshold still hits.
        near = phash ^ 0b11
        assert cache.lookup("Open Dialog", near, elements) is not None

        # Anchor overlap below the threshold -> miss.
        unrelated = [TextElement(1, "完全无关的文本", 0.99, (0, 0, 10, 10), (5, 5))]
        assert cache.lookup("Open Dialog", phash, unrelated) is None

        # mark_hit increments hit_count.
        cache.mark_hit(rec.skill_id)
        assert cache.lookup("Open Dialog", phash, elements).hit_count == 1

        # 3 consecutive failures evict the record from lookup.
        for _ in range(3):
            cache.mark_failure(rec.skill_id)
        assert cache.lookup("Open Dialog", phash, elements) is None
    finally:
        cache.close()


# --------------------------------------------------------------------------- #
# 7. PriorityIOScheduler: zero conflicts under 5 concurrent workers
# --------------------------------------------------------------------------- #
def test_priority_io_scheduler_zero_conflict_under_5_workers() -> None:
    scheduler = PriorityIOScheduler(starvation_seconds=60.0)
    workers = 5
    per_worker = 40
    total = workers * per_worker

    concurrent = 0
    max_concurrent = 0
    probe_lock = threading.Lock()

    def action() -> None:
        nonlocal concurrent, max_concurrent
        with probe_lock:
            concurrent += 1
            max_concurrent = max(max_concurrent, concurrent)
        time.sleep(0.001)
        with probe_lock:
            concurrent -= 1

    errors: list[BaseException] = []

    def worker(index: int) -> None:
        try:
            for _ in range(per_worker):
                scheduler.submit_sync(
                    IOPriority.P2_NORMAL,
                    f"w{index}",
                    None,
                    action,
                    focus_before_act=False,
                    dry_run=True,
                )
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    try:
        threads = [threading.Thread(target=worker, args=(i,)) for i in range(workers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20.0)

        assert not errors
        assert max_concurrent == 1
        assert scheduler.conflict_count == 0
        assert scheduler.completed_count == total
    finally:
        scheduler.shutdown()


# --------------------------------------------------------------------------- #
# 8. PriorityIOScheduler: anti-starvation boosting
# --------------------------------------------------------------------------- #
def test_priority_io_scheduler_anti_starvation_boost() -> None:
    # Formula check: boost = int(waited // starvation_seconds), floored at P0.
    probe = PriorityIOScheduler(starvation_seconds=1.0)
    try:
        assert probe.compute_effective_priority(IOPriority.P2_NORMAL, 100.0, 100.5) == 2
        assert probe.compute_effective_priority(IOPriority.P2_NORMAL, 100.0, 101.5) == 1
        assert probe.compute_effective_priority(IOPriority.P2_NORMAL, 100.0, 105.0) == 0
        assert probe.compute_effective_priority(IOPriority.P2_NORMAL, 100.0, 150.0) == 0
    finally:
        probe.shutdown()

    # End-to-end: an aged P2 must beat a freshly enqueued P1.
    scheduler = PriorityIOScheduler(starvation_seconds=0.3)
    order: list[str] = []
    order_lock = threading.Lock()

    def make_fn(tag: str):
        def _fn() -> None:
            with order_lock:
                order.append(tag)

        return _fn

    scheduler.pause_all()
    try:
        t2 = threading.Thread(
            target=lambda: scheduler.submit_sync(
                IOPriority.P2_NORMAL, "w2", None, make_fn("P2"), dry_run=True
            )
        )
        t2.start()
        time.sleep(0.5)  # P2 waits well past starvation_seconds -> boosted

        t1 = threading.Thread(
            target=lambda: scheduler.submit_sync(
                IOPriority.P1_LEADER, "w1", None, make_fn("P1"), dry_run=True
            )
        )
        t1.start()
        time.sleep(0.1)

        scheduler.resume_all()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)
    finally:
        scheduler.shutdown()

    assert order == ["P2", "P1"]


# --------------------------------------------------------------------------- #
# 9. EventBus cross-window broadcast
# --------------------------------------------------------------------------- #
def test_event_bus_cross_window_broadcast() -> None:
    bus = EventBus()
    received: dict[str, list[Any]] = {f"w{i}": [] for i in range(4)}
    for wid in received:
        bus.subscribe("STATE", lambda ev, wid=wid: received[wid].append(ev))

    bus.publish("STATE", "publisher", {"status": "ok"})
    for wid, events in received.items():
        assert len(events) == 1
        assert events[0].topic == "STATE"
        assert events[0].source_window_id == "publisher"
        assert events[0].payload == {"status": "ok"}
        assert events[0].timestamp > 0

    # Wildcard subscriber receives every topic.
    wildcard: list[Any] = []
    bus.subscribe("*", lambda ev: wildcard.append(ev))
    bus.publish("OTHER", "w0")
    assert len(wildcard) == 1
    assert wildcard[0].topic == "OTHER"

    # A failing subscriber must not block the others.
    def boom(ev: Any) -> None:
        raise RuntimeError("boom")

    healthy: list[Any] = []
    bus.subscribe("STATE", boom)
    bus.subscribe("STATE", lambda ev: healthy.append(ev))
    bus.publish("STATE", "publisher")
    assert len(healthy) == 1


# --------------------------------------------------------------------------- #
# 10. Unique HWND binding + security-verification pause + offline broadcast
# --------------------------------------------------------------------------- #
def test_multi_window_unique_hwnd_binding_and_security_verify_pause() -> None:
    # --- (a) 3 same-title windows must bind to 3 unique HWNDs ---
    profiles = [
        WindowProfile("a", title_pattern="App"),
        WindowProfile("b", title_pattern="App"),
        WindowProfile("c", title_pattern="App"),
    ]
    windows = [
        WindowInfo(hwnd=101, title="App - 1", left=0, top=0, width=100, height=100),
        WindowInfo(hwnd=202, title="App - 2", left=0, top=0, width=100, height=100),
        WindowInfo(hwnd=303, title="App - 3", left=0, top=0, width=100, height=100),
    ]
    assign_unique_hwnds(profiles, windows=windows)
    bound = [p.hwnd for p in profiles]
    assert len(set(bound)) == 3
    assert set(bound) == {101, 202, 303}

    # Explicit duplicate HWND must be rejected.
    with pytest.raises(ValueError):
        assign_unique_hwnds([WindowProfile("x", hwnd=7), WindowProfile("y", hwnd=7)])

    # --- (b) security verification -> PAUSED_VERIFY, no click ever sent ---
    scheduler = PriorityIOScheduler()
    bus = EventBus()
    alerts: list[tuple[str, str, dict[str, Any]]] = []
    notifier = AlertNotifier(callback=lambda title, msg, payload: alerts.append((title, msg, payload)))
    guard = ExceptionGuard(alert_notifier=notifier, bus=bus, scheduler=scheduler)

    verify_events: list[Any] = []
    bus.subscribe("SECURITY_VERIFICATION_DETECTED", lambda ev: verify_events.append(ev))

    controller = MagicMock()
    profile = WindowProfile("w1", hwnd=None)
    ctx = WindowContext(
        profile=profile,
        scheduler=scheduler,
        bus=bus,
        guard=guard,
        controller=controller,
    )

    normal_frame = Image.new("RGB", (80, 60), color=(200, 200, 200))
    verify_elements = [TextElement(1, "请点击图中文字完成安全验证", 0.99, (0, 0, 40, 10), (20, 5))]

    result = ctx.process_frame(normal_frame, verify_elements)
    assert result == "PAUSED_VERIFY"
    assert ctx.state == WindowState.PAUSED_VERIFY
    assert scheduler.is_paused is True
    assert len(alerts) == 1
    assert alerts[0][0] == "SECURITY_VERIFICATION_DETECTED"
    assert len(verify_events) == 1
    # SECURITY RED LINE: absolutely no click / hotkey was dispatched.
    controller.click.assert_not_called()
    controller.hotkey.assert_not_called()
    assert scheduler.completed_count == 0

    # --- (c) continuous black frames -> OFFLINE + WINDOW_OFFLINE broadcast ---
    scheduler2 = PriorityIOScheduler()
    bus2 = EventBus()
    guard2 = ExceptionGuard(
        offline_timeout_sec=1.0,
        bus=bus2,
        scheduler=scheduler2,
        alert_notifier=AlertNotifier(),
    )
    offline_events: list[Any] = []
    bus2.subscribe("WINDOW_OFFLINE", lambda ev: offline_events.append(ev))

    black = Image.new("RGB", (50, 50), color=(0, 0, 0))
    assert guard2.inspect("w2", black, [], now=100.0) is None  # timer starts
    state = guard2.inspect("w2", black, [], now=101.5)  # >= timeout elapsed
    assert state == WindowState.OFFLINE
    assert len(offline_events) == 1
    assert offline_events[0].topic == "WINDOW_OFFLINE"
    assert offline_events[0].source_window_id == "w2"

    scheduler.shutdown()
    scheduler2.shutdown()


# --------------------------------------------------------------------------- #
# Example config sanity (deliverable file)
# --------------------------------------------------------------------------- #
def test_example_multi_window_config_loads() -> None:
    example = (
        Path(__file__).resolve().parent.parent / "examples" / "multi_window_profiles.example.json"
    )
    meta, profiles = load_multi_window_config(example)
    assert profiles
    assert len({p.window_id for p in profiles}) == len(profiles)
    assert any(p.role_type == "LEADER" for p in profiles)
    assert "meta" in meta


# --------------------------------------------------------------------------- #
# 11. WindowContext HYBRID gating + SkillCache VLM->distill->hit closed loop
# --------------------------------------------------------------------------- #
def test_window_context_hybrid_gating_and_skill_cache_loop(tmp_path: Path) -> None:
    height, width = 64, 64
    yy, xx = np.mgrid[0:height, 0:width]
    base = (
        128.0
        + 60.0 * np.sin(2 * np.pi * xx / width)
        + 50.0 * np.cos(2 * np.pi * yy / height)
        + 40.0 * np.sin(2 * np.pi * (xx + yy) / width)
    )
    base = np.clip(base, 0, 255).astype(np.uint8)
    state_a = Image.fromarray(np.stack([base] * 3, axis=-1))
    checker = ((((xx // 2 + yy // 2) % 2) * 220).astype(np.uint8))
    state_b = Image.fromarray(np.stack([checker] * 3, axis=-1))

    phash_a = compute_phash(state_a)
    phash_b = compute_phash(state_b)
    # The two distinct screens must exceed the progress pHash threshold, otherwise the
    # "stalled vs progressed" distinction (and this whole test) would be meaningless.
    assert hamming_distance(phash_a, phash_b) > 4

    cache = SkillCache(tmp_path / "loop.db")
    scheduler = PriorityIOScheduler(starvation_seconds=60.0)
    bus = EventBus()
    guard = ExceptionGuard(alert_notifier=AlertNotifier(), bus=bus, scheduler=scheduler)
    controller = MagicMock()
    vlm = MagicMock()
    vlm.decide_action.return_value = {
        "action": "click_element",
        "element_id": 1,
        "button": "left",
        "clicks": 1,
    }
    profile = WindowProfile(
        "w1",
        hwnd=101,
        role_type="LEADER",
        mode="HYBRID",
        vlm_fallback_timeout_sec=0.2,
        custom_prompt="Close dialog",
    )
    ctx = WindowContext(
        profile=profile,
        scheduler=scheduler,
        bus=bus,
        guard=guard,
        controller=controller,
        vlm=vlm,
        skill_cache=cache,
    )
    ctx.last_monitor = MonitorInfo(index=0, left=100, top=50, width=width, height=height)
    elements = [TextElement(1, "确定", 0.99, (10, 10, 50, 30), (30, 20))]

    try:
        # (a) HYBRID with fresh progress -> VLM must NOT be woken.
        assert ctx.process_frame(state_a, elements) == "IDLE"
        vlm.decide_action.assert_not_called()
        controller.click.assert_not_called()

        # (b) Simulate a stalled screen (no visual progress past the fallback timeout).
        ctx._last_progress = time.monotonic() - (profile.vlm_fallback_timeout_sec + 0.5)

        # Unchanged frame -> progress stays stale -> VLM wakes and clicks the element.
        assert ctx.process_frame(state_a, elements) == "VLM"
        assert vlm.decide_action.call_count == 1
        controller.click.assert_called_once_with(130, 70, button="left", clicks=1)
        # Not distilled yet: the effect is only validated once progress is observed.
        assert cache.lookup(profile.custom_prompt, phash_a, elements, window_role=profile.role_type) is None

        # (c) Next frame shows a *changed* screen -> the verified VLM action is distilled.
        assert ctx.process_frame(state_b, elements) == "IDLE"
        cached = cache.lookup(profile.custom_prompt, phash_a, elements, window_role=profile.role_type)
        assert cached is not None
        assert cached.action_json["action"] == "click_element"

        # (d) Returning to the original screen -> SkillCache hits directly (no extra VLM call).
        before_vlm_calls = vlm.decide_action.call_count
        assert ctx.process_frame(state_a, elements) == "LOCAL_SKILL"
        assert vlm.decide_action.call_count == before_vlm_calls
        assert ctx.small_brain_hits >= 1
        assert controller.click.call_count == 2
        assert controller.click.call_args_list[-1] == call(130, 70, button="left", clicks=1)
    finally:
        scheduler.shutdown()
        cache.close()


# --------------------------------------------------------------------------- #
# 12. PriorityIOScheduler: paused submitters unblock on shutdown (no deadlock)
# --------------------------------------------------------------------------- #
def test_priority_io_scheduler_paused_submit_unblocks_on_shutdown() -> None:
    scheduler = PriorityIOScheduler(starvation_seconds=60.0)
    scheduler.pause_all()

    lock = threading.Lock()
    errors: list[BaseException] = []
    entered = 0

    def submitter() -> None:
        nonlocal entered
        with lock:
            entered += 1
        try:
            scheduler.submit_sync(IOPriority.P2_NORMAL, "w", None, lambda: "x", dry_run=True)
        except BaseException as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)
        else:
            with lock:
                errors.append(AssertionError("submit_sync returned despite shutdown"))

    threads = [threading.Thread(target=submitter) for _ in range(3)]
    for t in threads:
        t.start()

    # Wait until all three requests are enqueued and blocked behind the pause.
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        with lock:
            n = entered
        if n >= 3 and scheduler.pending_count() >= 3:
            break
        time.sleep(0.01)

    assert scheduler.is_paused is True
    assert scheduler.pending_count() == 3

    # shutdown() must release every blocked submitter immediately (never hang).
    scheduler.shutdown()
    for t in threads:
        t.join(timeout=5.0)

    assert not any(t.is_alive() for t in threads)
    assert len(errors) == 3
    assert all(isinstance(e, RuntimeError) and str(e) == "Scheduler closed" for e in errors)


# --------------------------------------------------------------------------- #
# 13. Nested "meta" config resolution & CLI cycle_interval override
# --------------------------------------------------------------------------- #
def test_nested_meta_config_resolution_and_cli_override(tmp_path: Path) -> None:
    import json

    from pc_control.agent import _resolve_multi_run_options

    cfg_path = tmp_path / "nested_meta.json"
    cfg_path.write_text(
        json.dumps(
            {
                "meta": {
                    "starvation_seconds": 4.5,
                    "cycle_interval": 0.35,
                    "skill_cache_path": "skills.sqlite3",
                },
                "windows": [
                    {"window_id": "w1", "hwnd": 101, "role_type": "LEADER"},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    meta, profiles = load_multi_window_config(cfg_path)
    assert "meta" in meta
    assert len(profiles) == 1
    assert _resolve_multi_run_options(meta, None) == (4.5, 0.35, "skills.sqlite3")
    assert _resolve_multi_run_options(meta, 0.1) == (4.5, 0.1, "skills.sqlite3")


# --------------------------------------------------------------------------- #
# 14. MultiWindowEngine trace_dir saves SoM frames and trace.jsonl
# --------------------------------------------------------------------------- #
def test_multi_window_engine_trace_dir_saves_frames_and_jsonl(tmp_path: Path) -> None:
    import json

    profiles = [
        WindowProfile(
            window_id="win-a",
            hwnd=101,
            role_type="LEADER",
            mode="FAST_LOCAL",
            local_rules=[{"if_text": "确定", "action": "click"}],
        ),
        WindowProfile(
            window_id="win-b",
            hwnd=202,
            role_type="FOLLOWER",
            mode="FAST_LOCAL",
            local_rules=[{"if_text": "确认", "action": "click"}],
        ),
    ]
    trace_dir = tmp_path / "traces"
    engine = MultiWindowEngine(
        profiles=profiles,
        dry_run=True,
        trace_dir=str(trace_dir),
        max_cycles=2,
        cycle_interval=0.0,
    )

    fake_frame = Image.new("RGB", (120, 80), color=(240, 240, 240))
    fake_monitor = MonitorInfo(index=-1, left=0, top=0, width=120, height=80)

    def fake_capture(_hwnd: int) -> tuple[Image.Image, MonitorInfo]:
        return fake_frame.copy(), fake_monitor

    class _FakeOCR:
        def __init__(self, label: str, center: tuple[int, int]) -> None:
            self._label = label
            self._center = center

        def detect(self, _image: Image.Image, min_confidence: float = 0.5) -> list[TextElement]:
            cx, cy = self._center
            return [
                TextElement(
                    index=1,
                    text=self._label,
                    confidence=0.99,
                    bbox=(cx - 15, cy - 10, cx + 15, cy + 10),
                    center=self._center,
                )
            ]

    centers = {"win-a": (30, 40), "win-b": (80, 50)}
    labels = {"win-a": "确定", "win-b": "确认"}
    for ctx in engine.contexts:
        ctx._capture_fn = fake_capture
        ctx.ocr = _FakeOCR(labels[ctx.window_id], centers[ctx.window_id])  # type: ignore[assignment]

    metrics = engine.run()
    assert metrics.cycles == 2

    jsonl_path = trace_dir / "trace.jsonl"
    assert jsonl_path.exists()
    lines = [line for line in jsonl_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 4
    records = [json.loads(line) for line in lines]
    for rec in records:
        assert rec["outcome"] == "LOCAL"
        assert rec["click_local"] == list(centers[rec["window_id"]])

    for wid in ("win-a", "win-b"):
        for cycle_idx in (1, 2):
            img_path = trace_dir / wid / f"cycle_{cycle_idx:04d}.png"
            assert img_path.exists()
            with Image.open(img_path) as saved:
                assert saved.size == (120, 80)
