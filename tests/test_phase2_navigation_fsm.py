"""Phase 2 offline unit tests: topology navigation, micro-FSM, occlusion, memory, ROI throttling.

Fully offline: no network, no real desktop window, no real physical mouse/keyboard input.
Win32/GDI paths are never exercised (all controllers are mocks / dry_run=True).
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import threading
import time
from unittest.mock import MagicMock, call

from PIL import Image, ImageDraw
import pytest

from pc_control.fsm import ActionMemory, MicroFSM, OcclusionTracker
from pc_control.multi_window import (
    EventBus,
    ExceptionGuard,
    IOPriority,
    MultiWindowEngine,
    PriorityIOScheduler,
    WindowContext,
    WindowProfile,
    WindowState,
)
from pc_control.navigation import (
    MapCalibration,
    MapNode,
    MinimapMapper,
    NavigationController,
    NavigationGoal,
    NavigationStepResult,
    RouteEdge,
    TopologyGraph,
    parse_coordinate_text,
)
from pc_control.screen import MonitorInfo
from pc_control.vision import (
    TextElement,
    compute_phash,
    find_hsv_centroid,
)


def _el(index: int, text: str, center: tuple[int, int]) -> TextElement:
    cx, cy = center
    return TextElement(
        index=index,
        text=text,
        confidence=0.99,
        bbox=(cx - 15, cy - 10, cx + 15, cy + 10),
        center=center,
    )


def _plate(text: str, color: tuple[int, int, int] = (200, 200, 200)) -> Image.Image:
    return Image.new("RGB", (400, 300), color=color)


# --------------------------------------------------------------------------- #
# 1. Topology graph Dijkstra + bidirectional + hot reload + landmark snapping
# --------------------------------------------------------------------------- #
def test_topology_graph_dijkstra_bidirectional_and_hot_reload(tmp_path: Path) -> None:
    graph_path = tmp_path / "world.json"
    v1 = {
        "nodes": [
            {"node_id": "zone_hub", "name": "Hub", "landmarks": {"plaza": [500, 500], "gate": [500, 900]}},
            {"node_id": "zone_lab", "name": "Lab"},
            {"node_id": "station_alpha", "name": "A"},
            {"node_id": "station_iso", "name": "Iso"},
        ],
        "edges": [
            {
                "source": "zone_hub",
                "target": "zone_lab",
                "cost": 1.0,
                "transition_type": "click_text",
                "payload": {"query": "进入实验区"},
            },
            {
                "source": "zone_lab",
                "target": "station_alpha",
                "cost": 0.8,
                "transition_type": "waypoint",
                "bidirectional": True,
                "payload": {"pos": [500, 820]},
            },
            {
                "source": "zone_hub",
                "target": "station_alpha",
                "cost": 5.0,
                "transition_type": "hotkey",
                "payload": {"keys": ["ctrl", "m"]},
            },
        ],
    }
    graph_path.write_text(json.dumps(v1), encoding="utf-8")
    graph = TopologyGraph.from_file(graph_path)

    # Weighted multi-hop path (1.0 + 0.8 = 1.8) beats the expensive direct edge (5.0).
    route = graph.plan_route("zone_hub", "station_alpha")
    assert [e.target for e in route] == ["zone_lab", "station_alpha"]
    assert route[0].payload["query"] == "进入实验区"

    # bidirectional=True added the reverse edge lab <- alpha.
    reverse = graph.plan_route("station_alpha", "zone_lab")
    assert len(reverse) == 1
    assert reverse[0].source == "station_alpha" and reverse[0].target == "zone_lab"

    # Unreachable node -> LookupError; unknown node -> KeyError; same node -> [].
    with pytest.raises(LookupError):
        graph.plan_route("zone_hub", "station_iso")
    with pytest.raises(KeyError):
        graph.plan_route("nope", "zone_lab")
    assert graph.plan_route("zone_hub", "zone_hub") == []

    # Nearest-landmark snapping.
    snapped = graph.snap_nearest_landmark("zone_hub", (490, 520))
    assert snapped is not None
    name, lpos, dist = snapped
    assert name == "plaza"
    assert lpos == (500.0, 500.0)
    assert abs(dist - math.hypot(10, 20)) < 1e-6
    assert graph.snap_nearest_landmark("station_iso", (0, 0)) is None

    # --- hot reload: flip hub->lab to 10.0 so the direct hotkey edge becomes cheapest ---
    v2 = json.loads(json.dumps(v1))
    v2["edges"][0]["cost"] = 10.0
    graph_path.write_text(json.dumps(v2), encoding="utf-8")
    future = time.time() + 10.0
    os.utime(graph_path, (future, future))

    assert graph.reload_if_modified() is True
    reloaded_route = graph.plan_route("zone_hub", "station_alpha")
    assert len(reloaded_route) == 1
    assert reloaded_route[0].transition_type == "hotkey"
    # Idempotent: no change on the second call.
    assert graph.reload_if_modified() is False


# --------------------------------------------------------------------------- #
# 2. MinimapMapper linear + invert_y round-trip + clamp
# --------------------------------------------------------------------------- #
def test_minimap_mapper_linear_and_invert_y_roundtrip() -> None:
    client = (200, 100)

    cal_plain = MapCalibration(
        world_width=1000.0,
        world_height=1000.0,
        minimap_roi=(0.0, 0.0, 0.5, 0.5),
        invert_y=False,
    )
    mapper = MinimapMapper(cal_plain)
    px, py = mapper.world_to_client_pixel(500.0, 500.0, client)
    rwx, rwy = mapper.client_pixel_to_world(px, py, client)
    assert abs(rwx - 500.0) <= 12.0 and abs(rwy - 500.0) <= 12.0

    # Out-of-bounds world coordinates clamp to the ROI rectangle.
    ox, oy = mapper.world_to_client_pixel(-500.0, 5000.0, client)
    assert ox == 0
    assert oy == mapper.world_to_client_pixel(0.0, 1000.0, client)[1]

    # inverse: y increases downward (invert_y=False), x increases rightward.
    top = mapper.world_to_client_pixel(0.0, 0.0, client)
    bottom = mapper.world_to_client_pixel(0.0, 1000.0, client)
    assert top[1] < bottom[1]

    cal_inv = MapCalibration(
        world_width=1000.0,
        world_height=1000.0,
        minimap_roi=(0.0, 0.0, 0.5, 0.5),
        invert_y=True,
    )
    mapper_inv = MinimapMapper(cal_inv)
    inv_top = mapper_inv.world_to_client_pixel(0.0, 1000.0, client)
    inv_bottom = mapper_inv.world_to_client_pixel(0.0, 0.0, client)
    assert inv_top[1] < inv_bottom[1]  # Y=0 sits at the bottom when inverted

    for wx, wy in ((250.0, 750.0), (900.0, 100.0), (500.0, 500.0)):
        p = mapper_inv.world_to_client_pixel(wx, wy, client)
        back = mapper_inv.client_pixel_to_world(p[0], p[1], client)
        assert abs(back[0] - wx) <= 12.0 and abs(back[1] - wy) <= 12.0

    with pytest.raises(ValueError):
        MinimapMapper(MapCalibration(world_width=0.0, world_height=10.0, minimap_roi=(0.0, 0.0, 1.0, 1.0)))
    with pytest.raises(ValueError):
        MinimapMapper(MapCalibration(world_width=10.0, world_height=10.0, minimap_roi=(0.5, 0.5, 0.5, 0.8)))


# --------------------------------------------------------------------------- #
# 3. parse_coordinate_text OCR-noise tolerance
# --------------------------------------------------------------------------- #
def test_parse_coordinate_text_ocr_noise_tolerance() -> None:
    assert parse_coordinate_text("(120, 85)") == (120.0, 85.0)
    assert parse_coordinate_text("X:45 Y:90") == (45.0, 90.0)
    assert parse_coordinate_text("（12O，l5）") == (120.0, 15.0)
    assert parse_coordinate_text("300 / 405") == (300.0, 405.0)
    assert parse_coordinate_text("[300, 405]") == (300.0, 405.0)
    assert parse_coordinate_text("120,85") == (120.0, 85.0)
    assert parse_coordinate_text("120:85") == (120.0, 85.0)

    # Ordinary English words must never be mistaken for coordinates.
    assert parse_coordinate_text("Online") is None
    assert parse_coordinate_text("Close") is None
    assert parse_coordinate_text("") is None
    assert parse_coordinate_text("Ready") is None


# --------------------------------------------------------------------------- #
# 4. find_hsv_centroid with ROI coordinate restoration
# --------------------------------------------------------------------------- #
def test_find_hsv_centroid_with_roi_coordinate_restoration() -> None:
    img = Image.new("RGB", (400, 300), color=(255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.rectangle([330, 230, 369, 269], fill=(255, 0, 0))  # big blob, center ~ (349.5, 249.5)
    draw.rectangle([210, 150, 219, 159], fill=(255, 0, 0))  # smaller blob inside ROI
    draw.rectangle([20, 20, 80, 80], fill=(0, 0, 255))  # blue blob outside ROI

    roi = (0.5, 0.5, 1.0, 1.0)  # crop is x in [200, 400), y in [150, 300)
    found = find_hsv_centroid(img, (0, 120, 120), (10, 255, 255), min_area=16, roi=roi)
    assert found is not None
    assert abs(found.center[0] - 349.5) <= 3.0
    assert abs(found.center[1] - 249.5) <= 3.0
    # Coordinates were shifted back into the original image space (not the cropped space).
    assert found.bbox[0] >= 320
    assert found.source == "hsv"

    full = find_hsv_centroid(img, (0, 120, 120), (10, 255, 255), min_area=16)
    assert full is not None
    assert abs(full.center[0] - found.center[0]) <= 3.0
    assert abs(full.center[1] - found.center[1]) <= 3.0

    # min_area above the largest component -> no detection.
    assert find_hsv_centroid(img, (0, 120, 120), (10, 255, 255), min_area=100000) is None


# --------------------------------------------------------------------------- #
# 5. Navigation MOVING / UNSTICKING (normal offset) / STUCK_ABORT / dynamic ARRIVED
# --------------------------------------------------------------------------- #
def _single_node_graph(invert_y: bool = False) -> TopologyGraph:
    cal = MapCalibration(
        world_width=1000.0,
        world_height=1000.0,
        minimap_roi=(0.0, 0.0, 1.0, 1.0),
        invert_y=invert_y,
    )
    node = MapNode(node_id="station_alpha", name="A", calibration=cal, landmarks={"desk": (600.0, 450.0)})
    return TopologyGraph(nodes={"station_alpha": node}, edges=[])


def test_navigation_controller_moving_unstick_and_dynamic_arrival() -> None:
    graph = _single_node_graph()
    nav = NavigationController(graph, stuck_timeout_sec=4.0, stuck_min_delta=1.0, unstick_offset_px=80)
    image = Image.new("RGB", (200, 200), color=(30, 30, 30))
    goal = NavigationGoal(target_node="station_alpha", target_pos=(500.0, 500.0), arrival_radius=5.0)

    # (a) Far from target, fresh anchor -> MOVING click point.
    res = nav.step("station_alpha", goal, image, [], observed_pos=(100.0, 100.0), now=0.0)
    assert res.status == "MOVING"
    assert res.action is not None and res.action["kind"] == "click_point"

    # (b) Tiny displacement for < 4s -> still MOVING (not yet stuck).
    res = nav.step("station_alpha", goal, image, [], observed_pos=(100.0, 100.0), now=1.0)
    assert res.status == "MOVING"

    # (c) 4s hysteresis elapsed with no movement -> normal-direction UNSTICKING.
    res1 = nav.step("station_alpha", goal, image, [], observed_pos=(100.0, 100.0), now=4.1)
    assert res1.status == "UNSTICKING"
    px1, py1 = res1.action["point"]  # type: ignore[index]
    dx1, dy1 = px1 - 100, py1 - 100
    # Perpendicular to the forward vector (400, 400): dot product must be ~0.
    assert abs(dx1 * 400 + dy1 * 400) <= 200

    res2 = nav.step("station_alpha", goal, image, [], observed_pos=(100.0, 100.0), now=8.2)
    assert res2.status == "UNSTICKING"
    px2, py2 = res2.action["point"]  # type: ignore[index]
    dx2, dy2 = px2 - 100, py2 - 100
    assert abs(dx2 * 400 + dy2 * 400) <= 200
    # Alternating sides on odd/even attempts.
    assert dx1 * dx2 <= 0 and dy1 * dy2 <= 0

    res3 = nav.step("station_alpha", goal, image, [], observed_pos=(100.0, 100.0), now=12.3)
    assert res3.status == "UNSTICKING"
    # Exceeding max_unstick_attempts (3) -> STUCK_ABORT.
    res4 = nav.step("station_alpha", goal, image, [], observed_pos=(100.0, 100.0), now=16.4)
    assert res4.status == "STUCK_ABORT"
    assert res4.action is None

    # (d) Inside arrival_radius with a dynamic HSV target -> ARRIVED + click point.
    target_img = Image.new("RGB", (800, 600), color=(255, 255, 255))
    ImageDraw.Draw(target_img).rectangle([380, 280, 419, 319], fill=(255, 0, 0))
    goal2 = NavigationGoal(
        target_node="station_alpha",
        target_pos=(100.0, 100.0),
        arrival_radius=5.0,
        dynamic_target={"hsv": {"lower": [0, 120, 120], "upper": [10, 255, 255], "min_area": 16}},
    )
    nav.reset()
    res5 = nav.step("station_alpha", goal2, target_img, [], observed_pos=(100.0, 100.0), now=20.0)
    assert res5.status == "ARRIVED"
    assert res5.action is not None and res5.action["kind"] == "click_point"
    tx, ty = res5.action["point"]  # type: ignore[index]
    assert abs(tx - 399.5) <= 4 and abs(ty - 299.5) <= 4

    # (e) WindowContext broadcasts NAVIGATION_STUCK when the navigator aborts.
    scheduler = PriorityIOScheduler(starvation_seconds=60.0)
    bus = EventBus()
    stuck_events: list[object] = []
    bus.subscribe("NAVIGATION_STUCK", lambda ev: stuck_events.append(ev))
    guard = ExceptionGuard(bus=bus, scheduler=scheduler)
    profile = WindowProfile(
        "w-nav",
        hwnd=1,
        role_type="FOLLOWER",
        mode="FAST_LOCAL",
        navigation_goal={"target_node": "station_alpha"},
        current_node="station_alpha",
    )
    ctx = WindowContext(
        profile=profile,
        scheduler=scheduler,
        bus=bus,
        guard=guard,
        dry_run=True,
        world_graph=graph,
    )
    ctx.navigator = MagicMock()
    ctx.navigator.step.return_value = NavigationStepResult("STUCK_ABORT", None, "station_alpha")
    try:
        ctx.process_frame(Image.new("RGB", (50, 50), (200, 200, 200)), [])
        assert len(stuck_events) == 1
    finally:
        scheduler.shutdown()


# --------------------------------------------------------------------------- #
# 6. MicroFSM [JumpBack] popup interrupt + automatic restore
# --------------------------------------------------------------------------- #
def test_micro_fsm_jump_back_popup_interrupt_and_restore() -> None:
    scheduler = PriorityIOScheduler(starvation_seconds=60.0)
    bus = EventBus()
    guard = ExceptionGuard(bus=bus, scheduler=scheduler)
    controller = MagicMock()
    profile = WindowProfile(
        "w-popup",
        hwnd=7,
        role_type="FOLLOWER",
        mode="FAST_LOCAL",
        navigation_goal={"target_node": "zone_hub"},
        interrupt_rules=[{"if_text": "关闭", "action": "click", "clicks": 1}],
    )
    ctx = WindowContext(
        profile=profile,
        scheduler=scheduler,
        bus=bus,
        guard=guard,
        controller=controller,
    )
    ctx.last_monitor = MonitorInfo(index=-1, left=0, top=0, width=400, height=300)
    try:
        # A navigation goal makes the FSM start in NAVIGATING.
        assert ctx.fsm.state == MicroFSM.NAVIGATING

        # Popup close button appears -> suspend (push) and click it.
        outcome = ctx.process_frame(_plate("x"), [_el(1, "关闭X", (40, 40))])
        assert outcome == "INTERRUPT_POPUP"
        assert ctx.fsm.state == MicroFSM.SUSPENDED_POPUP
        assert ctx.fsm.stack_depth == 1
        assert controller.click.called

        # Popup gone -> automatic [JumpBack] restores the interrupted NAVIGATING state.
        ctx.process_frame(_plate("x"), [])
        assert ctx.fsm.state == MicroFSM.NAVIGATING
        assert ctx.fsm.stack_depth == 0
    finally:
        scheduler.shutdown()


# --------------------------------------------------------------------------- #
# 7. OcclusionTracker: clear hotkey then ±15px offset retry, clears on success
# --------------------------------------------------------------------------- #
def test_occlusion_tracker_clear_hotkey_and_offset_retry() -> None:
    scheduler = PriorityIOScheduler(starvation_seconds=60.0)
    bus = EventBus()
    guard = ExceptionGuard(bus=bus, scheduler=scheduler)
    controller = MagicMock()
    profile = WindowProfile(
        "w-occl",
        hwnd=3,
        role_type="FOLLOWER",
        mode="FAST_LOCAL",
        local_rules=[{"if_text": "开始", "action": "click", "clicks": 1, "expect_text": "结果"}],
        clear_occlusion_hotkey=["esc"],
    )
    ctx = WindowContext(
        profile=profile,
        scheduler=scheduler,
        bus=bus,
        guard=guard,
        controller=controller,
    )
    ctx.last_monitor = MonitorInfo(index=-1, left=0, top=0, width=400, height=300)
    try:
        # Frame 1: rule hits, click submitted, occlusion armed with expect_text="结果".
        assert ctx.process_frame(_plate("a"), [_el(1, "开始", (30, 20))]) == "LOCAL"
        assert ctx.occlusion.armed is True

        # Frame 2: expectation unmet -> clear hotkey first.
        assert ctx.process_frame(_plate("a"), [_el(1, "开始", (30, 20))]) == "OCCLUSION_RETRY"
        assert controller.hotkey.called
        assert controller.hotkey.call_args_list[-1][0] == ("esc",)

        # Frame 3: expectation still unmet -> ±15px offset retry click.
        assert ctx.process_frame(_plate("a"), [_el(1, "开始", (30, 20))]) == "OCCLUSION_RETRY"
        assert controller.click.call_args_list[-1][0] == (30 + 15, 20)

        # Frame 4: expectation now present -> tracker disarms cleanly.
        assert ctx.process_frame(_plate("a"), [_el(1, "结果", (60, 60))]) in {"IDLE", "VLM"}
        assert ctx.occlusion.armed is False
    finally:
        scheduler.shutdown()


# --------------------------------------------------------------------------- #
# 8. EventBus sync + cooldown + peer-offline pause & online resume
# --------------------------------------------------------------------------- #
def test_cross_window_event_bus_sync_cooldown_and_peer_offline_pause() -> None:
    scheduler = PriorityIOScheduler(starvation_seconds=60.0)
    bus = EventBus()
    guard = ExceptionGuard(bus=bus, scheduler=scheduler)

    leader_controller = MagicMock()
    leader = WindowContext(
        profile=WindowProfile(
            "leader",
            hwnd=101,
            role_type="LEADER",
            mode="FAST_LOCAL",
            publish_rules=[
                {
                    "if_text": "开始同步",
                    "topic": "STATE_ENTER_SYNC",
                    "payload": {"phase": "sync"},
                    "cooldown_sec": 2.0,
                }
            ],
        ),
        scheduler=scheduler,
        bus=bus,
        guard=guard,
        controller=leader_controller,
    )
    leader.last_monitor = MonitorInfo(index=-1, left=0, top=0, width=400, height=300)

    follower_controllers = [MagicMock(), MagicMock()]
    followers: list[WindowContext] = []
    for i, ctrl in enumerate(follower_controllers):
        ctx = WindowContext(
            profile=WindowProfile(
                f"follower-{i + 1}",
                hwnd=200 + i,
                role_type="FOLLOWER",
                mode="FAST_LOCAL",
                event_bindings=[
                    {
                        "topic": "STATE_ENTER_SYNC",
                        "target_state": "SYNC_ACTION",
                        "action": "hotkey",
                        "hotkey": [f"f{i + 5}"],
                        "priority": 2,
                    }
                ],
            ),
            scheduler=scheduler,
            bus=bus,
            guard=guard,
            controller=ctrl,
        )
        ctx.last_monitor = MonitorInfo(index=-1, left=0, top=0, width=400, height=300)
        followers.append(ctx)

    sync_events: list[object] = []
    bus.subscribe("STATE_ENTER_SYNC", lambda ev: sync_events.append(ev))

    try:
        # Leader publishes once; the second immediate frame is suppressed by the cooldown.
        leader.process_frame(_plate("b"), [_el(1, "开始同步", (50, 50))])
        leader.process_frame(_plate("b"), [_el(1, "开始同步", (50, 50))])
        assert len(sync_events) == 1

        # Both followers received the broadcast, switch to SYNC_ACTION and fire hotkeys.
        for i, ctx in enumerate(followers):
            outcome = ctx.process_frame(_plate("b"), [])
            assert outcome == "EVENT_SYNC"
            assert ctx.fsm.state == MicroFSM.SYNC_ACTION
            assert ctx.last_action_summary == {"kind": "hotkey", "keys": [f"f{i + 5}"]}
            assert follower_controllers[i].hotkey.call_args_list[-1][0] == (f"f{i + 5}",)

        # Peer goes offline -> LEADER auto-suspends with zero clicks.
        guard.note_offline("follower-1", "handle_invalid")
        assert "follower-1" in leader._offline_peers
        clicks_before = leader_controller.click.call_count
        assert leader.process_frame(_plate("b"), []) == "PAUSED_PEER_OFFLINE"
        assert leader_controller.click.call_count == clicks_before

        # Peer recovers -> broadcasts WINDOW_ONLINE -> LEADER resumes.
        followers[0].state = WindowState.OFFLINE
        followers[0].process_frame(_plate("b"), [])
        assert "follower-1" not in leader._offline_peers
        assert leader.process_frame(_plate("b"), []) != "PAUSED_PEER_OFFLINE"
        assert leader.state == WindowState.ONLINE
    finally:
        scheduler.shutdown()


# --------------------------------------------------------------------------- #
# 9. Emergency P0 preemption with critical priority (skips VLM)
# --------------------------------------------------------------------------- #
def test_emergency_p0_interrupt_preempts_with_critical_priority() -> None:
    scheduler = PriorityIOScheduler(starvation_seconds=60.0)
    bus = EventBus()
    guard = ExceptionGuard(bus=bus, scheduler=scheduler)
    controller = MagicMock()
    vlm = MagicMock()
    profile = WindowProfile(
        "w-p0",
        hwnd=9,
        role_type="FOLLOWER",
        mode="PURE_VLM",
        interrupt_rules=[{"if_text": "紧急", "emergency": True, "hotkey": ["ctrl", "shift", "q"]}],
    )
    ctx = WindowContext(
        profile=profile,
        scheduler=scheduler,
        bus=bus,
        guard=guard,
        controller=controller,
        vlm=vlm,
    )
    ctx.last_monitor = MonitorInfo(index=-1, left=0, top=0, width=400, height=300)

    captured: list[object] = []
    real_submit = ctx.scheduler.submit_sync

    def _spy(priority: object, *args: object, **kwargs: object) -> object:
        captured.append(priority)
        return real_submit(priority, *args, **kwargs)  # type: ignore[arg-type]

    ctx.scheduler.submit_sync = _spy  # type: ignore[assignment]
    try:
        outcome = ctx.process_frame(_plate("c"), [_el(1, "紧急", (70, 70))])
        assert outcome == "INTERRUPT_P0"
        assert captured == [IOPriority.P0_CRITICAL]
        assert controller.hotkey.call_args_list[-1][0] == ("ctrl", "shift", "q")
        # Emergency preemption must skip the VLM entirely.
        vlm.decide_action.assert_not_called()
        assert ctx.small_brain_hits >= 1
    finally:
        scheduler.shutdown()


# --------------------------------------------------------------------------- #
# 10. ActionMemory sliding window + reflection hint injection into the VLM
# --------------------------------------------------------------------------- #
def test_action_memory_sliding_window_and_vlm_reflection_injection() -> None:
    # Part A: strict maxlen=5 sliding window; entries carry no physical pixels.
    memory = ActionMemory(maxlen=5)
    for i in range(6):
        memory.append_pending("click", f"normalized=({i * 10}, 0)", i)
    assert len(memory.entries) == 5
    assert [e.step for e in memory.entries] == [2, 3, 4, 5, 6]
    assert all("normalized=(" in e.target_desc for e in memory.entries)

    # Part B: WindowContext injects reflection_hint only after >= 2 stalled frames.
    scheduler = PriorityIOScheduler(starvation_seconds=60.0)
    bus = EventBus()
    guard = ExceptionGuard(bus=bus, scheduler=scheduler)
    calls: list[dict[str, object]] = []

    def _side(**kwargs: object) -> dict[str, object]:
        calls.append(kwargs)
        return {"action": "click_element", "element_id": 1, "button": "left", "clicks": 1}

    vlm = MagicMock()
    vlm.decide_action.side_effect = _side
    profile = WindowProfile(
        "w-mem",
        hwnd=11,
        role_type="FOLLOWER",
        mode="PURE_VLM",
        clear_occlusion_hotkey=["esc"],
    )
    ctx = WindowContext(
        profile=profile,
        scheduler=scheduler,
        bus=bus,
        guard=guard,
        dry_run=True,
        controller=MagicMock(),
        vlm=vlm,
    )
    ctx.last_monitor = MonitorInfo(index=-1, left=0, top=0, width=400, height=300)
    static = _plate("d", (40, 40, 40))
    elements = [_el(1, "确定", (30, 20))]
    try:
        assert ctx.process_frame(static, elements) == "VLM"
        assert ctx.process_frame(static, elements) == "VLM"
        assert ctx.process_frame(static, elements) == "VLM"

        assert len(calls) == 3
        assert "reflection_hint" not in calls[0]
        assert "reflection_hint" not in calls[1]
        hint = calls[2].get("reflection_hint")
        assert isinstance(hint, str) and "NO visual change" in hint
        # No raw physical screen pixels may leak into the memory/reflection payload.
        assert "580" not in hint and "740" not in hint
        assert len(ctx.memory.entries) <= 5
    finally:
        scheduler.shutdown()


# --------------------------------------------------------------------------- #
# 11. ROI perception throttling: skip full OCR + cache reuse + latency metrics
# --------------------------------------------------------------------------- #
def test_roi_perception_throttling_skips_full_ocr_and_tracks_latency(tmp_path: Path) -> None:
    # (a) on_demand mode with only local ROIs -> the full-size image never reaches OCR.
    class _RecordingOCR:
        def __init__(self) -> None:
            self.sizes: list[tuple[int, int]] = []

        def detect(self, image: Image.Image, min_confidence: float = 0.5) -> list[TextElement]:
            self.sizes.append(image.size)
            return [_el(1, "局部", (5, 5))]

    scheduler = PriorityIOScheduler(starvation_seconds=60.0)
    bus = EventBus()
    guard = ExceptionGuard(bus=bus, scheduler=scheduler)
    profile = WindowProfile(
        "w-roi",
        hwnd=5,
        role_type="FOLLOWER",
        mode="FAST_LOCAL",
        perception_policy={
            "full_ocr_mode": "on_demand",
            "reuse_unchanged_ocr": True,
            "ocr_rois": [[0.0, 0.0, 0.5, 0.5]],
        },
    )
    ctx = WindowContext(profile=profile, scheduler=scheduler, bus=bus, guard=guard)
    recorder = _RecordingOCR()
    ctx.ocr = recorder  # type: ignore[assignment]
    full_size = (100, 60)
    try:
        elements = ctx.perceive(Image.new("RGB", full_size, color=(190, 190, 190)))
        assert len(elements) == 1
        assert full_size not in recorder.sizes
        assert all(size != full_size for size in recorder.sizes)
        assert recorder.sizes == [(50, 30)]

        # (b) reuse_unchanged_ocr=True: two identical frames -> one underlying full OCR.
        class _CountingOCR:
            def __init__(self) -> None:
                self.count = 0

            def detect(self, image: Image.Image, min_confidence: float = 0.5) -> list[TextElement]:
                self.count += 1
                return [_el(1, "确定", (30, 20))]

        profile2 = WindowProfile(
            "w-cache",
            hwnd=6,
            role_type="FOLLOWER",
            mode="FAST_LOCAL",
            local_rules=[{"if_text": "确定", "action": "click", "clicks": 1}],
            perception_policy={"full_ocr_mode": "always", "reuse_unchanged_ocr": True},
        )
        ctx2 = WindowContext(profile=profile2, scheduler=scheduler, bus=bus, guard=guard, dry_run=True, controller=MagicMock())
        ctx2.last_monitor = MonitorInfo(index=-1, left=0, top=0, width=100, height=60)
        counting = _CountingOCR()
        ctx2.ocr = counting  # type: ignore[assignment]
        static = Image.new("RGB", (100, 60), color=(180, 180, 180))
        first = ctx2.perceive(static)
        second = ctx2.perceive(static)
        assert counting.count == 1
        assert len(first) == 1 and len(second) == 1
        # The 2nd frame still resolves the text rule (never an empty element list).
        assert ctx2.process_frame(static, second) == "LOCAL"
        assert counting.count == 1
    finally:
        scheduler.shutdown()

    # (c) EngineMetrics.avg_perceive_ms and trace.jsonl perceive_ms.
    trace_dir = tmp_path / "traces_p2"
    engine = MultiWindowEngine(
        profiles=[
            WindowProfile(
                "win-a",
                hwnd=101,
                role_type="LEADER",
                mode="FAST_LOCAL",
                local_rules=[{"if_text": "确定", "action": "click", "clicks": 1}],
                perception_policy={"full_ocr_mode": "always", "reuse_unchanged_ocr": True},
            )
        ],
        dry_run=True,
        trace_dir=str(trace_dir),
        max_cycles=1,
        cycle_interval=0.0,
    )

    class _EngineOCR:
        def detect(self, image: Image.Image, min_confidence: float = 0.5) -> list[TextElement]:
            return [_el(1, "确定", (25, 20))]

    frame = Image.new("RGB", (120, 80), color=(230, 230, 230))
    monitor = MonitorInfo(index=-1, left=0, top=0, width=120, height=80)

    def _cap(_hwnd: int) -> tuple[Image.Image, MonitorInfo]:
        return frame.copy(), monitor

    for ctx in engine.contexts:
        ctx._capture_fn = _cap
        ctx.ocr = _EngineOCR()  # type: ignore[assignment]

    metrics = engine.run()
    assert metrics.avg_perceive_ms >= 0.0
    records = [
        json.loads(line)
        for line in (trace_dir / "trace.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert records
    assert all("perceive_ms" in rec for rec in records)
    assert records[0]["outcome"] == "LOCAL"


# --------------------------------------------------------------------------- #
# Deliverable file sanity: examples/world_graph.example.json
# --------------------------------------------------------------------------- #
def test_example_world_graph_loads_and_routes() -> None:
    example = Path(__file__).resolve().parent.parent / "examples" / "world_graph.example.json"
    assert example.exists()
    graph = TopologyGraph.from_file(example)
    assert "zone_hub" in graph.nodes
    route = graph.plan_route("zone_hub", "station_beta")
    assert route
    assert route[-1].target == "station_beta"


# --------------------------------------------------------------------------- #
# 13. Normalized ROI filtering (BUG-01) + per-window verify-keyword isolation (BUG-02)
# --------------------------------------------------------------------------- #
def test_normalized_roi_filters_out_of_region_text() -> None:
    """A normalized ([0..1]) `roi` must be scaled to pixels before hitting `if_text`."""
    # Direct static-method contract: normalized ROI vs absolute pixel center.
    assert WindowContext._center_in_roi((50, 50), [0.0, 0.0, 0.5, 0.5], (400, 300)) is True
    assert WindowContext._center_in_roi((350, 250), [0.0, 0.0, 0.5, 0.5], (400, 300)) is False
    # A pixel-space ROI keeps working unchanged.
    assert WindowContext._center_in_roi((50, 50), [0, 0, 200, 150], (400, 300)) is True
    assert WindowContext._center_in_roi((350, 250), [0, 0, 200, 150], (400, 300)) is False

    scheduler = PriorityIOScheduler(starvation_seconds=60.0)
    bus = EventBus()
    guard = ExceptionGuard(bus=bus, scheduler=scheduler)
    controller = MagicMock()
    ctx = WindowContext(
        profile=WindowProfile(
            "roi-win",
            hwnd=11,
            role_type="FOLLOWER",
            mode="FAST_LOCAL",
            local_rules=[
                {"if_text": "确定", "action": "click", "clicks": 1, "roi": [0.0, 0.0, 0.5, 0.5]}
            ],
        ),
        scheduler=scheduler,
        bus=bus,
        guard=guard,
        controller=controller,
    )
    ctx.last_monitor = MonitorInfo(index=-1, left=0, top=0, width=400, height=300)
    try:
        # Element center inside the normalized ROI -> rule fires and clicks.
        outcome = ctx.process_frame(_plate("b"), [_el(1, "确定", (50, 50))])
        assert outcome == "LOCAL"
        assert controller.click.call_count == 1

        # Element center outside the normalized ROI -> filtered, no click.
        clicks_before = controller.click.call_count
        outcome = ctx.process_frame(_plate("b"), [_el(1, "确定", (350, 250))])
        assert outcome != "LOCAL"
        assert controller.click.call_count == clicks_before
    finally:
        scheduler.shutdown()


def test_single_window_verify_keywords_are_isolated() -> None:
    """A window's own `verify_keywords` must drive PAUSED_VERIFY without leaking to others."""
    scheduler = PriorityIOScheduler(starvation_seconds=60.0)
    bus = EventBus()
    guard = ExceptionGuard(bus=bus, scheduler=scheduler)  # guard-wide default keywords

    custom = WindowContext(
        profile=WindowProfile(
            "custom-verify",
            hwnd=21,
            role_type="FOLLOWER",
            mode="FAST_LOCAL",
            verify_keywords=["专属校验词"],
        ),
        scheduler=scheduler,
        bus=bus,
        guard=guard,
    )
    custom.last_monitor = MonitorInfo(index=-1, left=0, top=0, width=400, height=300)

    default_win = WindowContext(
        profile=WindowProfile(
            "default-verify",
            hwnd=22,
            role_type="FOLLOWER",
            mode="FAST_LOCAL",
        ),
        scheduler=scheduler,
        bus=bus,
        guard=guard,
    )
    default_win.last_monitor = MonitorInfo(index=-1, left=0, top=0, width=400, height=300)
    try:
        # The custom window's own keyword triggers its PAUSED_VERIFY red line.
        assert custom.process_frame(_plate("b"), [_el(1, "专属校验词", (60, 60))]) == "PAUSED_VERIFY"
        assert custom.state == WindowState.PAUSED_VERIFY
        assert scheduler.is_paused is True

        # The same text must NOT trigger the window that only carries the default keywords.
        assert (
            default_win.process_frame(_plate("b"), [_el(1, "专属校验词", (60, 60))])
            != "PAUSED_VERIFY"
        )
        # A default keyword still works for the default window.
        assert (
            default_win.process_frame(_plate("b"), [_el(1, "安全验证", (60, 60))])
            == "PAUSED_VERIFY"
        )
    finally:
        scheduler.shutdown()


# --------------------------------------------------------------------------- #
# 14. LEADER restores its micro-FSM after every peer comes back online (BUG-04)
# --------------------------------------------------------------------------- #
def test_leader_recovers_fsm_after_all_peers_back_online() -> None:
    scheduler = PriorityIOScheduler(starvation_seconds=60.0)
    bus = EventBus()
    guard = ExceptionGuard(bus=bus, scheduler=scheduler)
    controller = MagicMock()
    leader = WindowContext(
        profile=WindowProfile("leader", hwnd=101, role_type="LEADER", mode="FAST_LOCAL"),
        scheduler=scheduler,
        bus=bus,
        guard=guard,
        controller=controller,
    )
    leader.last_monitor = MonitorInfo(index=-1, left=0, top=0, width=400, height=300)
    try:
        leader._offline_peers.add("follower-1")
        assert leader.process_frame(_plate("b"), []) == "PAUSED_PEER_OFFLINE"
        assert leader.state == WindowState.PAUSED_PEER_OFFLINE
        assert leader.fsm.state == MicroFSM.PAUSED_PEER_OFFLINE

        # Peer recovered -> next frame leaves PAUSED_PEER_OFFLINE and resets the FSM.
        leader._offline_peers.clear()
        assert leader.process_frame(_plate("b"), []) != "PAUSED_PEER_OFFLINE"
        assert leader.state == WindowState.ONLINE
        assert leader.fsm.state == MicroFSM.IDLE

        # With an unfinished navigation goal, recovery restores NAVIGATING instead.
        leader.profile.navigation_goal = {"target": "node_x"}
        leader._navigation_done = False
        leader._offline_peers.add("follower-2")
        assert leader.process_frame(_plate("b"), []) == "PAUSED_PEER_OFFLINE"
        assert leader.fsm.state == MicroFSM.PAUSED_PEER_OFFLINE
        leader._offline_peers.clear()
        leader.process_frame(_plate("b"), [])
        assert leader.state == WindowState.ONLINE
        assert leader.fsm.state == MicroFSM.NAVIGATING
    finally:
        scheduler.shutdown()


# --------------------------------------------------------------------------- #
# 15. Popup-interrupt ROI filtering (BUG-10) + LEADER recovery hardening (BUG-14a)
# --------------------------------------------------------------------------- #
def test_interrupt_popup_rule_honours_roi_when_same_text_appears_twice() -> None:
    """BUG-10: `_rule_action_for()` must filter candidates by the rule's `roi`.

    Without the filter the smaller out-of-ROI element wins the `find_text_matches` ranking
    (smaller area first) and the popup click lands on the main screen instead.
    """
    scheduler = PriorityIOScheduler(starvation_seconds=60.0)
    bus = EventBus()
    guard = ExceptionGuard(bus=bus, scheduler=scheduler)
    controller = MagicMock()
    ctx = WindowContext(
        profile=WindowProfile(
            "popup-win",
            hwnd=31,
            role_type="FOLLOWER",
            mode="FAST_LOCAL",
            interrupt_rules=[
                {
                    "if_text": "开始",
                    "action": "click",
                    "clicks": 1,
                    "roi": [0.5, 0.5, 1.0, 1.0],  # pixels: x in [200, 400], y in [150, 300]
                }
            ],
        ),
        scheduler=scheduler,
        bus=bus,
        guard=guard,
        controller=controller,
    )
    ctx.last_monitor = MonitorInfo(index=-1, left=0, top=0, width=400, height=300)

    # Smaller same-named control OUTSIDE the ROI (would rank first by area) ...
    outside_small = TextElement(
        index=1, text="开始", confidence=0.99, bbox=(55, 56, 65, 64), center=(60, 60)
    )
    # ... and the intended, larger popup target INSIDE the ROI.
    inside = _el(2, "开始", (300, 240))

    try:
        assert ctx.process_frame(_plate("b"), [outside_small, inside]) == "INTERRUPT_POPUP"
        assert controller.click.call_count == 1
        assert controller.click.call_args == call(300, 240, button="left", clicks=1)
    finally:
        scheduler.shutdown()


def test_leader_recovers_online_even_when_fsm_state_was_rewritten() -> None:
    """BUG-14a: recovery must work when a cross-window event rewrote either state holder."""
    scheduler = PriorityIOScheduler(starvation_seconds=60.0)
    bus = EventBus()
    guard = ExceptionGuard(bus=bus, scheduler=scheduler)
    leader = WindowContext(
        profile=WindowProfile("leader-14a", hwnd=201, role_type="LEADER", mode="FAST_LOCAL"),
        scheduler=scheduler,
        bus=bus,
        guard=guard,
        controller=MagicMock(),
    )
    leader.last_monitor = MonitorInfo(index=-1, left=0, top=0, width=400, height=300)
    try:
        # (a) The micro-FSM was overwritten while paused -> the entry `self.state` catches it.
        leader.state = WindowState.PAUSED_PEER_OFFLINE
        leader.fsm.force_state(MicroFSM.IDLE)
        assert leader.process_frame(_plate("b"), []) != "PAUSED_PEER_OFFLINE"
        assert leader.state == WindowState.ONLINE
        assert leader.fsm.state == MicroFSM.IDLE

        # (b) `self.state` was overwritten but the FSM still reports PAUSED_PEER_OFFLINE
        #     -> the FSM branch of the recovery guard must still release it.
        leader.state = WindowState.ONLINE
        leader.fsm.force_state(MicroFSM.PAUSED_PEER_OFFLINE)
        leader.process_frame(_plate("b"), [])
        assert leader.state == WindowState.ONLINE
        assert leader.fsm.state == MicroFSM.IDLE
    finally:
        scheduler.shutdown()


# --------------------------------------------------------------------------- #
# 16. Topology hot reload under threads (BUG-12a) + default monotonic clock (BUG-12b)
# --------------------------------------------------------------------------- #
def test_topology_graph_concurrent_reload_and_route_are_race_free(tmp_path: Path) -> None:
    """BUG-12a: concurrent `reload_if_modified()` + `plan_route()` must never raise."""
    graph_path = tmp_path / "world.json"
    graph_path.write_text(
        json.dumps(
            {
                "nodes": {"hub": {"node_id": "hub"}, "beta": {"node_id": "beta"}},
                "edges": [
                    {
                        "source": "hub",
                        "target": "beta",
                        "cost": 1.5,
                        "transition_type": "hotkey",
                        "payload": {"keys": ["M"]},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    graph = TopologyGraph.from_file(graph_path)
    assert len(graph.plan_route("hub", "beta")) == 1

    errors: list[BaseException] = []
    reloads = 0
    stop = threading.Event()

    def _mtime_worker() -> None:
        # Only the mtime is bumped while the payload stays valid, so readers can never
        # observe a truncated config (and Windows never hits a file-replace conflict).
        while not stop.is_set():
            os.utime(graph_path, None)

    def _reload_worker() -> None:
        nonlocal reloads
        while not stop.is_set():
            try:
                if graph.reload_if_modified():
                    reloads += 1
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

    def _route_worker() -> None:
        while not stop.is_set():
            try:
                assert len(graph.plan_route("hub", "beta")) == 1
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

    threads = [threading.Thread(target=_mtime_worker)]
    threads += [threading.Thread(target=_reload_worker) for _ in range(2)]
    threads += [threading.Thread(target=_route_worker) for _ in range(3)]
    for thread in threads:
        thread.start()
    time.sleep(0.25)
    stop.set()
    for thread in threads:
        thread.join()

    assert errors == []
    assert reloads > 0  # the concurrent hot-reload path was actually exercised


def test_navigation_step_defaults_to_monotonic_clock_for_unstick() -> None:
    """BUG-12b: omitting `now` must still let the stuck timeout elapse."""
    graph = _single_node_graph()
    nav = NavigationController(
        graph, stuck_timeout_sec=0.05, stuck_min_delta=1.0, unstick_offset_px=80
    )
    image = Image.new("RGB", (200, 200), color=(30, 30, 30))
    goal = NavigationGoal(
        target_node="station_alpha", target_pos=(500.0, 500.0), arrival_radius=5.0
    )

    # First tick anchors the position and plans a MOVING click.
    assert nav.step("station_alpha", goal, image, [], observed_pos=(100.0, 100.0)).status == "MOVING"

    # No movement after `stuck_timeout_sec`, still without an explicit `now`.
    time.sleep(0.2)
    assert (
        nav.step("station_alpha", goal, image, [], observed_pos=(100.0, 100.0)).status
        == "UNSTICKING"
    )
