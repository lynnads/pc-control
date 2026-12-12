"""Phase 3C offline tests: takeover scheduler, WebHub, HTTP dashboard and CLI wiring.

Fully offline: no real keyboard/mouse, no real windows and no external network.
The HTTP tests bind ``127.0.0.1:0`` (a random free port) and always ``stop()`` the
server in a fixture teardown.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import Mock

from PIL import Image
import pytest

from pc_control import multi_window as mw
from pc_control import web_server as ws
from pc_control import agent as agent_mod
from pc_control.multi_window import (
    IOPriority,
    MultiWindowEngine,
    PriorityIOScheduler,
    WindowProfile,
    WindowState,
)
from pc_control.screen import MonitorInfo, normalized_to_screen
from pc_control.vision import TextElement
from pc_control.web_hub import WebHub
from pc_control.web_server import DashboardServer

_MONITOR = MonitorInfo(index=-1, left=100, top=50, width=800, height=600)


def _profiles() -> list[WindowProfile]:
    return [
        WindowProfile(window_id="w1", hwnd=111, role_type="LEADER", mode="HYBRID"),
        WindowProfile(window_id="w2", hwnd=222, role_type="FOLLOWER", mode="LOCAL"),
    ]


def _image(width: int = 200, height: int = 120, color: tuple[int, int, int] = (30, 60, 90)) -> Image.Image:
    return Image.new("RGB", (width, height), color)


def _elements() -> list[TextElement]:
    return [TextElement(1, "安全验证", 0.99, (10, 10, 80, 30), (45, 20))]


@pytest.fixture(autouse=True)
def _no_real_focus(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never touch real Win32 window APIs during takeover tests."""
    monkeypatch.setattr(mw, "focus_window", lambda hwnd: True)


@pytest.fixture
def engine() -> MultiWindowEngine:
    eng = MultiWindowEngine(profiles=_profiles(), controller=Mock(), dry_run=False)
    for ctx in eng.contexts:
        ctx.last_monitor = _MONITOR
    try:
        yield eng
    finally:
        eng.scheduler.shutdown()


@pytest.fixture
def dashboard():
    """Real engine + hub + a real DashboardServer bound to 127.0.0.1:0."""
    controller = Mock()
    hub = WebHub(token="test-token")
    eng = MultiWindowEngine(
        profiles=_profiles(), controller=controller, dry_run=False, web_hub=hub
    )
    for ctx in eng.contexts:
        ctx.last_monitor = _MONITOR
    stop_event = threading.Event()
    hub.attach_engine(eng, stop_event)
    hub.update_frame("w1", _image(), _elements(), "LOCAL")

    server = DashboardServer(hub, host="127.0.0.1", port=0).start()
    try:
        yield {
            "engine": eng,
            "hub": hub,
            "server": server,
            "controller": controller,
            "stop_event": stop_event,
            "base": f"http://127.0.0.1:{server.bound_port}",
        }
    finally:
        server.stop()
        eng.scheduler.shutdown()


# --------------------------------------------------------------------------- #
# T21 - PriorityIOScheduler takeover queue
# --------------------------------------------------------------------------- #
def test_takeover_runs_while_paused_and_keeps_conflict_zero() -> None:
    sched = PriorityIOScheduler()
    try:
        sched.pause_all()
        assert sched.is_paused

        normal_done: list[str] = []
        normal = threading.Thread(
            target=lambda: normal_done.append(
                sched.submit_sync(IOPriority.P2_NORMAL, "w1", None, lambda: "normal")
            )
        )
        normal.start()
        time.sleep(0.2)
        assert normal.is_alive()  # normal I/O stays frozen while paused

        # Manual takeover bypasses the pause and executes immediately.
        assert sched.submit_takeover_sync("w1", None, lambda: "takeover") == "takeover"
        assert sched.conflict_count == 0

        sched.resume_all()
        normal.join(timeout=2.0)
        assert not normal.is_alive()
        assert normal_done == ["normal"]
        assert sched.conflict_count == 0
    finally:
        sched.shutdown()


def test_shutdown_releases_paused_waiter_and_rejects_new_takeover() -> None:
    sched = PriorityIOScheduler()
    sched.pause_all()
    errors: list[str] = []

    def _blocked() -> None:
        try:
            sched.submit_sync(IOPriority.P2_NORMAL, "w1", None, lambda: 1)
        except RuntimeError as exc:
            errors.append(str(exc))

    waiter = threading.Thread(target=_blocked)
    waiter.start()
    time.sleep(0.15)

    sched.shutdown()
    waiter.join(timeout=2.0)
    assert not waiter.is_alive()
    assert errors and "closed" in errors[0]
    with pytest.raises(RuntimeError):
        sched.submit_takeover_sync("w1", None, lambda: 1)


def test_shutdown_fails_takeover_queued_behind_running_action() -> None:
    sched = PriorityIOScheduler()
    started = threading.Event()
    release = threading.Event()

    def _slow() -> str:
        started.set()
        release.wait(2.0)
        return "slow"

    first = threading.Thread(target=lambda: sched.submit_takeover_sync("w1", None, _slow))
    first.start()
    assert started.wait(2.0)

    queued_errors: list[str] = []

    def _queued() -> None:
        try:
            sched.submit_takeover_sync("w1", None, lambda: "queued")
        except RuntimeError as exc:
            queued_errors.append(str(exc))

    second = threading.Thread(target=_queued)
    second.start()
    time.sleep(0.1)

    sched.shutdown(wait=False)
    release.set()
    first.join(timeout=2.0)
    second.join(timeout=2.0)
    assert queued_errors and "closed" in queued_errors[0]


# --------------------------------------------------------------------------- #
# T22 - WebHub
# --------------------------------------------------------------------------- #
def test_web_hub_token_verification() -> None:
    hub = WebHub(token="secret")
    assert hub.token == "secret"
    assert hub.verify_token("secret")
    assert not hub.verify_token("nope")
    assert not hub.verify_token(None)

    auto = WebHub()
    assert auto.token and len(auto.token) >= 16


def test_status_prioritizes_alert_windows(engine: MultiWindowEngine) -> None:
    hub = WebHub(token="t")
    hub.attach_engine(engine)
    engine.contexts[1].state = WindowState.PAUSED_VERIFY
    engine.contexts[1].last_verify_reason = "安全验证"
    hub.update_frame("w1", _image(), _elements(), "LOCAL")

    status = hub.get_status()
    assert status["paused"] is False
    assert status["stopped"] is False
    assert status["windows"][0]["window_id"] == "w2"
    assert status["windows"][0]["state"] == "PAUSED_VERIFY"
    assert status["windows"][0]["verify_reason"] == "安全验证"

    healthy = status["windows"][1]
    assert healthy["window_id"] == "w1"
    assert healthy["has_frame"] is True
    assert healthy["last_outcome"] == "LOCAL"
    assert healthy["role_type"] == "LEADER"
    assert healthy["mode"] == "HYBRID"
    assert "cycles" in status["metrics"]
    assert "small_brain_intercept_rate" in status["metrics"]


def test_get_frame_jpeg_encodes_som_and_scales(engine: MultiWindowEngine) -> None:
    hub = WebHub(token="t")
    hub.attach_engine(engine)

    with pytest.raises(KeyError):
        hub.get_frame_jpeg("missing")
    with pytest.raises(LookupError):
        hub.get_frame_jpeg("w1")

    hub.update_frame("w1", _image(), _elements(), "VLM")
    assert hub.get_frame_jpeg("w1")[:2] == b"\xff\xd8"
    assert hub.get_frame_jpeg("w1", som=True)[:2] == b"\xff\xd8"
    assert hub.get_frame_jpeg("w1", max_width=50)[:2] == b"\xff\xd8"
    assert hub.get_frame_jpeg("w1", refresh=True)[:2] == b"\xff\xd8"


def test_takeover_actions_map_normalized_coordinates(engine: MultiWindowEngine) -> None:
    controller = Mock()
    engine.controller = controller
    for ctx in engine.contexts:
        ctx.controller = controller
    hub = WebHub(token="t")
    hub.attach_engine(engine)

    click = hub.takeover_click("w1", 500, 600)
    ex, ey = normalized_to_screen(500, 600, _MONITOR)
    assert (click["x"], click["y"]) == (ex, ey)
    controller.click.assert_called_once_with(ex, ey, button="left", clicks=1)

    drag = hub.takeover_drag("w1", 200, 500, 650, 500)
    x1, y1 = normalized_to_screen(200, 500, _MONITOR)
    x2, y2 = normalized_to_screen(650, 500, _MONITOR)
    assert drag["start"] == [x1, y1] and drag["end"] == [x2, y2]
    controller.drag.assert_called_once_with(x1, y1, x2, y2, duration=0.45, button="left")

    hub.takeover_type("w1", "ABCD", press_enter=True)
    controller.type_text.assert_called_once_with("ABCD", press_enter=True, use_clipboard=False)

    hub.takeover_hotkey("w1", ["esc"])
    controller.hotkey.assert_called_once_with("esc")

    assert engine.scheduler.conflict_count == 0


def test_takeover_works_while_scheduler_paused(engine: MultiWindowEngine) -> None:
    controller = Mock()
    for ctx in engine.contexts:
        ctx.controller = controller
    hub = WebHub(token="t")
    hub.attach_engine(engine)

    engine.scheduler.pause_all()
    assert engine.scheduler.is_paused
    hub.takeover_click("w1", 100, 100)
    controller.click.assert_called_once()
    assert engine.scheduler.conflict_count == 0


def test_resume_window_clears_state_and_resumes_scheduler(engine: MultiWindowEngine) -> None:
    hub = WebHub(token="t")
    hub.attach_engine(engine)
    engine.scheduler.pause_all()

    ctx = engine.contexts[0]
    ctx.state = WindowState.PAUSED_VERIFY
    ctx.last_verify_reason = "请点击图中"
    engine.guard._verify_reasons["w1"] = "请点击图中"

    result = hub.resume_window("w1")
    assert result["resumed_scheduler"] is True
    assert ctx.state == WindowState.ONLINE
    assert ctx.last_verify_reason == ""
    assert engine.guard.get_verify_reason("w1") == ""
    assert engine.scheduler.is_paused is False


def test_resume_window_keeps_pause_while_peer_still_verifying(engine: MultiWindowEngine) -> None:
    hub = WebHub(token="t")
    hub.attach_engine(engine)
    engine.scheduler.pause_all()
    engine.contexts[0].state = WindowState.PAUSED_VERIFY
    engine.contexts[1].state = WindowState.PAUSED_VERIFY

    result = hub.resume_window("w1")
    assert result["resumed_scheduler"] is False
    assert engine.scheduler.is_paused is True


def test_global_controls(engine: MultiWindowEngine) -> None:
    hub = WebHub(token="t")
    stop_event = threading.Event()
    hub.attach_engine(engine, stop_event)

    hub.pause_all()
    assert engine.scheduler.is_paused
    hub.resume_all()
    assert engine.scheduler.is_paused is False
    hub.trigger_stop()
    assert stop_event.is_set()
    # Stop also freezes automated I/O so residual actions cannot fire.
    assert engine.scheduler.is_paused is True


def test_engine_metrics_update_live_during_run(monkeypatch: pytest.MonkeyPatch) -> None:
    eng = MultiWindowEngine(
        profiles=_profiles(), controller=Mock(), dry_run=False, cycle_interval=0.02
    )
    for ctx in eng.contexts:
        ctx.last_monitor = _MONITOR

    def _fake_cycle(ctx, cycle_idx: int = 1) -> str:
        eng.scheduler.submit_sync(IOPriority.P2_NORMAL, ctx.window_id, None, lambda: None)
        ctx.small_brain_hits += 1
        return "LOCAL"

    monkeypatch.setattr(eng, "_run_context_cycle", _fake_cycle)
    hub = WebHub(token="t")
    hub.attach_engine(eng)

    stop = threading.Event()
    worker = threading.Thread(target=eng.run, kwargs={"stop_event": stop})
    worker.start()
    try:
        deadline = time.time() + 5.0
        metrics = hub.get_status()["metrics"]
        while time.time() < deadline:
            metrics = hub.get_status()["metrics"]
            if metrics["completed_io_count"] > 0 and metrics["small_brain_hits"] > 0:
                break
            time.sleep(0.02)
        # Live metrics must be non-zero while the engine is still running.
        assert worker.is_alive()
        assert metrics["completed_io_count"] > 0
        assert metrics["small_brain_hits"] > 0
    finally:
        stop.set()
        worker.join(timeout=5.0)
        eng.scheduler.shutdown()


# --------------------------------------------------------------------------- #
# T23 - DashboardServer HTTP surface
# --------------------------------------------------------------------------- #
def _request(
    url: str,
    *,
    method: str = "GET",
    token: str | None = None,
    data: dict | None = None,
    raw: bytes | None = None,
) -> tuple[int, bytes, str]:
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = raw
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=5) as resp:
            return resp.status, resp.read(), resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), exc.headers.get("Content-Type", "")


def test_dashboard_serves_index_without_token(dashboard: dict) -> None:
    status, body, content_type = _request(dashboard["base"] + "/")
    assert status == 200
    assert "text/html" in content_type
    assert b"pc-control" in body
    assert b"/api/status" in body
    assert b"pointerdown" in body


def test_index_html_fixes_canvas_and_auth_guard() -> None:
    html = ws._INDEX_HTML
    # The canvas must receive pointer events (PC mouse + phone touch).
    assert "#zoom-canvas" in html
    assert "pointer-events: none" not in html
    assert "pointer-events: auto" in html
    assert "cursor: crosshair" in html
    # drawLine must paint directly in canvas space (no duplicated image/body offset).
    assert "x1 + rect.left - body.left" not in html
    assert "y1 + rect.top - body.top" not in html
    # 401 handling pauses polling and the global status var was renamed.
    assert "authPaused" in html
    assert "var dashStatus" in html
    assert "var status = null" not in html


def test_api_status_requires_token(dashboard: dict) -> None:
    base = dashboard["base"]
    status, _, _ = _request(base + "/api/status")
    assert status == 401

    status, body, content_type = _request(base + "/api/status", token="test-token")
    assert status == 200
    assert "application/json" in content_type
    payload = json.loads(body)
    assert payload["windows"][0]["window_id"] == "w1"

    status, _, _ = _request(base + "/api/status?token=test-token")
    assert status == 200


def test_frame_jpeg_endpoint(dashboard: dict) -> None:
    base = dashboard["base"]
    status, body, content_type = _request(base + "/api/windows/w1/frame.jpg", token="test-token")
    assert status == 200
    assert content_type == "image/jpeg"
    assert body[:2] == b"\xff\xd8"

    status, _, _ = _request(base + "/api/windows/w1/frame.jpg?som=1&quality=60", token="test-token")
    assert status == 200

    status, _, _ = _request(base + "/api/windows/w2/frame.jpg", token="test-token")
    assert status == 503

    status, _, _ = _request(base + "/api/windows/nope/frame.jpg", token="test-token")
    assert status == 404


def test_frame_quality_is_clamped(dashboard: dict) -> None:
    base = dashboard["base"]
    # Out-of-range quality must be clamped, never rejected.
    status, body, content_type = _request(
        base + "/api/windows/w1/frame.jpg?som=1&quality=999", token="test-token"
    )
    assert status == 200
    assert content_type == "image/jpeg"
    assert body[:2] == b"\xff\xd8"

    status, body, _ = _request(base + "/api/windows/w1/frame.jpg?quality=-5", token="test-token")
    assert status == 200
    assert body[:2] == b"\xff\xd8"


def test_click_and_drag_endpoints(dashboard: dict) -> None:
    base = dashboard["base"]
    controller = dashboard["controller"]

    status, body, _ = _request(
        base + "/api/windows/w1/click",
        method="POST",
        token="test-token",
        data={"nx": 500, "ny": 600, "button": "left", "clicks": 1},
    )
    assert status == 200
    payload = json.loads(body)
    ex, ey = normalized_to_screen(500, 600, _MONITOR)
    assert (payload["x"], payload["y"]) == (ex, ey)
    controller.click.assert_called_once_with(ex, ey, button="left", clicks=1)

    status, _, _ = _request(
        base + "/api/windows/w1/drag",
        method="POST",
        token="test-token",
        data={"start_nx": 200, "start_ny": 500, "end_nx": 650, "end_ny": 500, "duration": 0.45},
    )
    assert status == 200
    controller.drag.assert_called_once()


def test_type_hotkey_and_resume_endpoints(dashboard: dict) -> None:
    base = dashboard["base"]
    controller = dashboard["controller"]
    hub = dashboard["hub"]

    status, _, _ = _request(
        base + "/api/windows/w1/type",
        method="POST",
        token="test-token",
        data={"text": "ABCD", "press_enter": True},
    )
    assert status == 200
    controller.type_text.assert_called_once_with("ABCD", press_enter=True, use_clipboard=False)

    status, _, _ = _request(
        base + "/api/windows/w1/hotkey", method="POST", token="test-token", data={"keys": ["esc"]}
    )
    assert status == 200
    controller.hotkey.assert_called_once_with("esc")

    # Force a verification pause, then recover it through the API.
    dashboard["engine"].scheduler.pause_all()
    ctx = dashboard["engine"].contexts[0]
    ctx.state = WindowState.PAUSED_VERIFY
    status, body, _ = _request(
        base + "/api/windows/w1/resume", method="POST", token="test-token", data={}
    )
    assert status == 200
    assert json.loads(body)["resumed_scheduler"] is True
    assert ctx.state == WindowState.ONLINE
    assert hub.get_status()["paused"] is False


def test_control_stop_endpoint(dashboard: dict) -> None:
    base = dashboard["base"]
    status, body, _ = _request(
        base + "/api/control/stop", method="POST", token="test-token", data={}
    )
    assert status == 200
    assert json.loads(body)["stopped"] is True
    assert dashboard["stop_event"].is_set()


def test_invalid_json_and_unknown_routes(dashboard: dict) -> None:
    base = dashboard["base"]
    status, _, _ = _request(
        base + "/api/windows/w1/click",
        method="POST",
        token="test-token",
        raw=b"{not valid json",
    )
    assert status == 400

    status, _, _ = _request(
        base + "/api/windows/nope/click", method="POST", token="test-token", data={"nx": 1, "ny": 1}
    )
    assert status == 404

    status, _, _ = _request(base + "/api/nope", token="test-token")
    assert status == 404


# --------------------------------------------------------------------------- #
# T24 - run-multi CLI wiring
# --------------------------------------------------------------------------- #
def _write_config(tmp_path: Path) -> Path:
    config = tmp_path / "multi.json"
    config.write_text(
        json.dumps({"windows": [{"window_id": "w1", "hwnd": 1}, {"window_id": "w2", "hwnd": 2}]}),
        encoding="utf-8",
    )
    return config


def _patch_runtime(monkeypatch: pytest.MonkeyPatch) -> dict:
    captured: dict = {}

    class FakeScheduler:
        def __init__(self) -> None:
            self.shutdown_called = False

        def shutdown(self, wait: bool = True) -> None:
            self.shutdown_called = True

    class FakeEngine:
        def __init__(self, **kwargs) -> None:
            captured["kwargs"] = kwargs
            self.notifier = mw.AlertNotifier()
            self.scheduler = FakeScheduler()
            self.web_hub = kwargs.get("web_hub")
            if self.web_hub is not None:
                self.web_hub.attach_engine(self)

        def run(self, stop_event=None) -> None:
            captured["ran"] = True

    class FakeGuard:
        def __init__(self, *args, **kwargs) -> None:
            self.stop_event = threading.Event()

        def __enter__(self) -> "FakeGuard":
            return self

        def __exit__(self, *args) -> bool:
            return False

    def _raise_vlm():
        raise ValueError("no vlm credentials in test")

    monkeypatch.setattr(mw, "MultiWindowEngine", FakeEngine)
    monkeypatch.setattr(agent_mod, "FailsafeGuard", FakeGuard)
    monkeypatch.setattr(agent_mod, "InputController", lambda stop_event=None: Mock())
    monkeypatch.setattr(agent_mod, "LocalOCR", lambda: Mock())
    monkeypatch.setattr(agent_mod, "VLMClient", _raise_vlm)

    calls: dict = {}
    real_start, real_stop = ws.DashboardServer.start, ws.DashboardServer.stop

    def _spy_start(self):
        calls["started"] = True
        return real_start(self)

    def _spy_stop(self):
        calls["stopped"] = True
        return real_stop(self)

    monkeypatch.setattr(ws.DashboardServer, "start", _spy_start)
    monkeypatch.setattr(ws.DashboardServer, "stop", _spy_stop)
    return {"captured": captured, "calls": calls}


def test_run_multi_help_lists_web_options(capsys: pytest.CaptureFixture) -> None:
    with pytest.raises(SystemExit) as exc:
        agent_mod.main(["run-multi", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "--web-port" in out
    assert "--web-host" in out
    assert "--web-token" in out


def test_run_multi_starts_and_stops_dashboard(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    spies = _patch_runtime(monkeypatch)
    config = _write_config(tmp_path)

    rc = agent_mod.main(
        ["run-multi", str(config), "--web-port", "0", "--web-token", "tok", "--dry-run"]
    )
    assert rc == 0
    assert spies["captured"].get("ran") is True
    assert spies["calls"].get("started") is True
    assert spies["calls"].get("stopped") is True

    hub = spies["captured"]["kwargs"]["web_hub"]
    assert hub is not None
    assert hub.token == "tok"
    assert hub.dashboard_url and hub.dashboard_url.startswith("http://127.0.0.1:")
    assert "Web dashboard" in capsys.readouterr().out


def test_run_multi_without_web_port_has_no_hub(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    spies = _patch_runtime(monkeypatch)
    config = _write_config(tmp_path)

    rc = agent_mod.main(["run-multi", str(config), "--dry-run"])
    assert rc == 0
    assert spies["captured"]["kwargs"]["web_hub"] is None
    assert spies["calls"].get("started") is None


def test_run_multi_zero_host_prefers_lan_ip(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    spies = _patch_runtime(monkeypatch)
    monkeypatch.setattr(agent_mod, "_lan_ip", lambda: "192.168.1.77")

    def _fake_start(self):
        # Keep the test offline: do not bind a real socket on 0.0.0.0.
        self._httpd = None
        return self

    monkeypatch.setattr(ws.DashboardServer, "start", _fake_start)

    config = _write_config(tmp_path)
    rc = agent_mod.main(
        [
            "run-multi", str(config), "--web-port", "18765", "--web-token", "tok",
            "--web-host", "0.0.0.0", "--dry-run",
        ]
    )
    assert rc == 0
    hub = spies["captured"]["kwargs"]["web_hub"]
    assert hub.dashboard_url == "http://192.168.1.77:18765/?token=tok"
    assert "192.168.1.77" in capsys.readouterr().out


def test_configure_dashboard_falls_back_to_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    hub = WebHub(token="tok")
    server = Mock(bound_port=18765)
    engine = Mock()
    engine.notifier = None
    monkeypatch.setattr(agent_mod, "_lan_ip", lambda: None)
    agent_mod._configure_dashboard(engine, hub, server, "0.0.0.0")
    assert hub.dashboard_url == "http://127.0.0.1:18765/?token=tok"
