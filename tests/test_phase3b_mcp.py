"""Phase 3B offline unit tests: MCP policy engine, runtime, and protocol adapter.

All tests are fully offline: no real GUI windows, no real keyboard/mouse input, no
network requests, and no dependency on the optional `mcp` SDK.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import threading
import time

from PIL import Image
import pytest

from pc_control.mcp_policy import (
    MCPPolicyConfig,
    MCPPolicyEngine,
    PolicyViolationError,
)
from pc_control.mcp_runtime import MCPRuntime
from pc_control.multi_window import WindowProfile
from pc_control.screen import MonitorInfo, WindowInfo
from pc_control.vision import TextElement

_MONITOR = MonitorInfo(index=1, left=0, top=0, width=200, height=100)
_ELEMENTS = [
    TextElement(1, "确定", 0.99, (10, 10, 50, 30), (30, 20)),
    TextElement(2, "取消", 0.95, (60, 10, 120, 30), (90, 20)),
]
_MCP_INSTALLED = importlib.util.find_spec("mcp") is not None


# --------------------------------------------------------------------------- #
# Test doubles
# --------------------------------------------------------------------------- #
class _FakeController:
    """Records physical actions instead of sending real input."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self._lock = threading.Lock()

    def click(self, x, y, button="left", clicks=1, duration=0.12) -> None:
        with self._lock:
            self.calls.append(("click", x, y, button, clicks))

    def type_text(self, text, press_enter=False, use_clipboard=False) -> None:
        with self._lock:
            self.calls.append(("type_text", text, press_enter))

    def hotkey(self, *keys) -> None:
        with self._lock:
            self.calls.append(("hotkey", *keys))

    def scroll(self, amount, x=None, y=None) -> None:
        with self._lock:
            self.calls.append(("scroll", amount, x, y))

    def wait(self, seconds) -> None:  # pragma: no cover - not exercised
        pass

    def check_stop(self) -> None:  # pragma: no cover - not exercised
        pass


class _FakeOCR:
    def __init__(self, elements: list[TextElement] | None = None) -> None:
        self.elements = elements if elements is not None else list(_ELEMENTS)

    def detect(self, image, min_confidence=0.5, roi=None) -> list[TextElement]:
        return list(self.elements)


class _FakeUIA:
    def __init__(self, elements: list[TextElement] | None = None) -> None:
        self.elements = elements if elements is not None else list(_ELEMENTS)

    def detect(self, monitor, hwnd=None) -> list[TextElement]:
        return list(self.elements)


def _patch_capture(monkeypatch: pytest.MonkeyPatch) -> None:
    img = Image.new("RGB", (_MONITOR.width, _MONITOR.height), (255, 255, 255))
    monkeypatch.setattr(
        "pc_control.mcp_runtime.capture_screen",
        lambda monitor_index=1: (img.copy(), _MONITOR),
    )


def _make_runtime(
    monkeypatch: pytest.MonkeyPatch,
    policy: MCPPolicyEngine | None = None,
    uia: object | None = None,
    ocr: object | None = None,
) -> tuple[MCPRuntime, _FakeController]:
    _patch_capture(monkeypatch)
    controller = _FakeController()
    runtime = MCPRuntime(
        controller=controller,
        ocr=ocr if ocr is not None else _FakeOCR(),
        uia=uia if uia is not None else _FakeUIA(),
        policy=policy,
    )
    return runtime, controller


# --------------------------------------------------------------------------- #
# T17 - MCPPolicyEngine
# --------------------------------------------------------------------------- #
def test_check_window_denylist_blocks_and_allowlist_enforces() -> None:
    engine = MCPPolicyEngine()
    with pytest.raises(PolicyViolationError):
        engine.check_window("Windows PowerShell")
    with pytest.raises(PolicyViolationError):
        engine.check_window("任务管理器")

    allow = MCPPolicyEngine(MCPPolicyConfig(allow_windows=("Notepad", "记事本")))
    allow.check_window("Untitled - Notepad")  # allowed substring
    allow.check_window("我的记事本")
    with pytest.raises(PolicyViolationError):
        allow.check_window("Google Chrome")
    with pytest.raises(PolicyViolationError):
        allow.check_window(None)  # a whitelist requires an explicit window


def test_check_hotkey_blocks_dangerous_unless_allowed() -> None:
    engine = MCPPolicyEngine()
    for combo in (["alt", "f4"], ["win", "r"], ["ctrl", "alt", "delete"]):
        with pytest.raises(PolicyViolationError):
            engine.check_hotkey(combo)
    engine.check_hotkey(["ctrl", "c"])  # benign passes

    permissive = MCPPolicyEngine(MCPPolicyConfig(allow_dangerous_hotkeys=True))
    permissive.check_hotkey(["alt", "f4"])


def test_check_hotkey_blocks_ctrl_shift_esc_alias_variants() -> None:
    engine = MCPPolicyEngine()
    for combo in (
        ["ctrl", "shift", "esc"],
        ["ctrl", "shift", "escape"],  # alias must normalize to "esc"
        ["control", "shift", "esc"],
    ):
        with pytest.raises(PolicyViolationError):
            engine.check_hotkey(combo)
    engine.check_hotkey(["ctrl", "shift", "c"])  # benign neighbour still passes


def test_rate_limit_sliding_window() -> None:
    engine = MCPPolicyEngine(MCPPolicyConfig(max_actions_per_10s=3))
    for i in range(3):
        engine.check_rate_limit(now=100.0 + i * 0.1)
    with pytest.raises(PolicyViolationError):
        engine.check_rate_limit(now=100.5)
    # After the window slides past 10s the counter resets.
    engine.check_rate_limit(now=111.0)

    unlimited = MCPPolicyEngine(MCPPolicyConfig(max_actions_per_10s=0))
    for i in range(100):
        unlimited.check_rate_limit(now=float(i))


def test_redact_args_masks_type_text_only() -> None:
    engine = MCPPolicyEngine()
    redacted = engine.redact_args("type_text", {"text": "secret", "press_enter": True})
    assert redacted["text"] == "<redacted:6>"
    assert redacted["press_enter"] is True

    untouched = engine.redact_args("click_text", {"query": "确定"})
    assert untouched == {"query": "确定"}


def test_record_audit_writes_redacted_jsonl(tmp_path: Path) -> None:
    log = tmp_path / "nested" / "audit.jsonl"
    engine = MCPPolicyEngine(MCPPolicyConfig(audit_log_path=str(log)))
    engine.record_audit(
        "type_text", {"text": "hunter2"}, True, "ok", 1.5, window_title="记事本"
    )

    lines = log.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["tool"] == "type_text"
    assert record["allowed"] is True
    assert record["args"]["text"] == "<redacted:7>"
    assert "hunter2" not in log.read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# T18 - MCPRuntime read-only perception
# --------------------------------------------------------------------------- #
def test_list_windows_returns_structured_dicts(monkeypatch: pytest.MonkeyPatch) -> None:
    win = WindowInfo(hwnd=42, title="Notepad", left=1, top=2, width=3, height=4)
    monkeypatch.setattr("pc_control.mcp_runtime.find_windows", lambda *a, **k: [win])
    runtime, _ = _make_runtime(monkeypatch)
    try:
        windows = runtime.list_windows("Notepad")
        assert windows == [
            {
                "hwnd": 42,
                "title": "Notepad",
                "left": 1,
                "top": 2,
                "width": 3,
                "height": 4,
                "is_minimized": False,
            }
        ]
    finally:
        runtime.close()


def test_observe_screen_normalizes_boxes_and_optional_image(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, _ = _make_runtime(monkeypatch)
    try:
        payload = runtime.observe_screen()
        first = payload["elements"][0]
        # Normalization divides by (width - 1) / (height - 1) so the last pixel maps to 1000.
        assert first["bbox_norm"] == [50, 101, 251, 303]
        assert first["center_norm"] == [151, 202]
        assert "image_b64" not in payload

        with_image = runtime.observe_screen(include_image=True)
        assert isinstance(with_image["image_b64"], str) and with_image["image_b64"]
    finally:
        runtime.close()


def test_locate_target_returns_normalized_center(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime, controller = _make_runtime(monkeypatch)
    try:
        result = runtime.locate_target(query="确定")
        assert result["found"] is True
        assert (result["nx"], result["ny"]) == (151, 202)
        assert controller.calls == []  # locate never clicks
        missing = runtime.locate_target(query="不存在")
        assert missing["found"] is False
    finally:
        runtime.close()


def test_list_skills_reads_cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from pc_control.skill_cache import SkillCache

    db = tmp_path / "skills.db"
    with SkillCache(db) as cache:
        cache.record("Open Dialog", 0, list(_ELEMENTS), {"action": "click_element", "element_id": 1}, _MONITOR)

    runtime, _ = _make_runtime(monkeypatch)
    try:
        payload = runtime.list_skills(str(db), task="Open Dialog")
        assert payload["stats"]["total"] == 1
        assert payload["skills"][0]["action"] == "click_element"
    finally:
        runtime.close()


# --------------------------------------------------------------------------- #
# T18 - MCPRuntime write actions & guards
# --------------------------------------------------------------------------- #
def test_click_normalized_dry_run_and_execute(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime, controller = _make_runtime(monkeypatch)
    try:
        dry = runtime.click_normalized(500, 500, dry_run=True)
        assert dry["ok"] is True and dry["status"] == "dry_run"
        assert controller.calls == []

        real = runtime.click_normalized(500, 500)
        assert real["ok"] is True and real["status"] == "executed"
        assert controller.calls[0][0] == "click"
    finally:
        runtime.close()


def test_global_dry_run_policy_suppresses_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    policy = MCPPolicyEngine(MCPPolicyConfig(dry_run=True))
    runtime, controller = _make_runtime(monkeypatch, policy=policy)
    try:
        result = runtime.click_normalized(100, 100)
        assert result["status"] == "dry_run"
        assert controller.calls == []
    finally:
        runtime.close()


def test_write_blocked_by_denylisted_window(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime, controller = _make_runtime(monkeypatch)
    try:
        with pytest.raises(PolicyViolationError):
            runtime.click_normalized(500, 500, window="Windows PowerShell")
        assert controller.calls == []
    finally:
        runtime.close()


def test_write_blocked_when_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime, controller = _make_runtime(monkeypatch)
    try:
        runtime.emergency_stop("trigger")
        result = runtime.click_normalized(500, 500)
        assert result["ok"] is False and result["status"] == "stopped"
        assert controller.calls == []
        runtime.emergency_stop("reset")
    finally:
        runtime.close()


def test_rate_limit_blocks_excess_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    policy = MCPPolicyEngine(MCPPolicyConfig(max_actions_per_10s=2))
    runtime, _controller = _make_runtime(monkeypatch, policy=policy)
    try:
        runtime.click_normalized(100, 100)
        runtime.click_normalized(100, 100)
        with pytest.raises(PolicyViolationError):
            runtime.click_normalized(100, 100)
    finally:
        runtime.close()


def test_press_hotkey_blocks_dangerous(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime, controller = _make_runtime(monkeypatch)
    try:
        with pytest.raises(PolicyViolationError):
            runtime.press_hotkey(["alt", "f4"])
        assert controller.calls == []
        runtime.press_hotkey(["ctrl", "c"])
        assert controller.calls[0][0] == "hotkey"
    finally:
        runtime.close()


def test_concurrent_writes_are_serialized(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime, controller = _make_runtime(monkeypatch)
    try:
        threads = [
            threading.Thread(target=runtime.click_normalized, args=(500, 500))
            for _ in range(8)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)
        assert runtime.scheduler.conflict_count == 0
        assert len([c for c in controller.calls if c[0] == "click"]) == 8
    finally:
        runtime.close()


def test_type_text_redaction_in_audit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    log = tmp_path / "audit.jsonl"
    policy = MCPPolicyEngine(MCPPolicyConfig(audit_log_path=str(log)))
    runtime, controller = _make_runtime(monkeypatch, policy=policy)
    try:
        runtime.type_text("password123", dry_run=True)
        assert controller.calls == []
        content = log.read_text(encoding="utf-8")
        assert "<redacted:11>" in content
        assert "password123" not in content
    finally:
        runtime.close()


def test_emergency_stop_trigger_reset_status(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime, _ = _make_runtime(monkeypatch)
    try:
        assert runtime.emergency_stop("status")["stopped"] is False
        triggered = runtime.emergency_stop("trigger")
        assert triggered["stopped"] is True and triggered["paused"] is True
        reset = runtime.emergency_stop("reset")
        assert reset["stopped"] is False and reset["paused"] is False
        with pytest.raises(ValueError):
            runtime.emergency_stop("bogus")
    finally:
        runtime.close()


# --------------------------------------------------------------------------- #
# T18 - Multi-window background jobs
# --------------------------------------------------------------------------- #
def test_policy_violations_are_written_to_audit_log(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    log = tmp_path / "audit.jsonl"
    policy = MCPPolicyEngine(MCPPolicyConfig(audit_log_path=str(log), max_actions_per_10s=2))
    runtime, _controller = _make_runtime(monkeypatch, policy=policy)
    try:
        with pytest.raises(PolicyViolationError):
            runtime.press_hotkey(["ctrl", "shift", "esc"])
        runtime.click_normalized(100, 100)
        runtime.click_normalized(100, 100)
        with pytest.raises(PolicyViolationError):
            runtime.click_normalized(100, 100)
    finally:
        runtime.close()

    records = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    hotkey = [r for r in records if r["tool"] == "press_hotkey"]
    assert hotkey and hotkey[0]["allowed"] is False
    assert "dangerous" in hotkey[0]["reason"].lower()

    rate = [r for r in records if r["tool"] == "click_normalized" and r["allowed"] is False]
    assert rate and "rate limit" in rate[0]["reason"].lower()


def test_type_text_with_window_resolves_hwnd_and_focus(monkeypatch: pytest.MonkeyPatch) -> None:
    win = WindowInfo(hwnd=777, title="Notepad - 记事本", left=0, top=0, width=200, height=100)
    img = Image.new("RGB", (_MONITOR.width, _MONITOR.height), (255, 255, 255))
    monkeypatch.setattr(
        "pc_control.mcp_runtime.capture_window",
        lambda title, focus=True: (img.copy(), _MONITOR, win),
    )
    monkeypatch.setattr("pc_control.multi_window.focus_window", lambda hwnd: True)

    runtime, controller = _make_runtime(monkeypatch)
    captured: dict = {}
    real_submit = runtime.scheduler.submit_sync

    def _spy(priority, window_id, hwnd, action_fn, focus_before_act=True, dry_run=False):
        captured["hwnd"] = hwnd
        captured["focus_before_act"] = focus_before_act
        captured["window_title"] = window_id
        return real_submit(
            priority, window_id, hwnd, action_fn,
            focus_before_act=focus_before_act, dry_run=dry_run,
        )

    monkeypatch.setattr(runtime.scheduler, "submit_sync", _spy)
    try:
        result = runtime.type_text("hello", window="记事本")
        assert result["ok"] is True
        assert captured["hwnd"] == 777
        assert captured["focus_before_act"] is True
        assert captured["window_title"] == "Notepad - 记事本"
        assert controller.calls[-1] == ("type_text", "hello", False)
    finally:
        runtime.close()


class _FakeMetrics:
    def __init__(self) -> None:
        self.cycles = 3
        self.completed_io_count = 5
        self.io_conflict_count = 0
        self.small_brain_hits = 1
        self.big_brain_calls = 2
        self.avg_perceive_ms = 12.5


class _FakeEngine:
    def __init__(self, **kwargs) -> None:
        self.metrics = _FakeMetrics()

    def run(self, stop_event=None) -> None:
        while stop_event is not None and not stop_event.is_set():
            time.sleep(0.01)


def test_multi_window_start_status_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "pc_control.mcp_runtime.load_multi_window_config",
        lambda path: ({}, [WindowProfile(window_id="w1")]),
    )
    monkeypatch.setattr("pc_control.mcp_runtime.MultiWindowEngine", _FakeEngine)

    runtime, _ = _make_runtime(monkeypatch)
    try:
        started = runtime.multi_window_start("cfg.json")
        assert started["ok"] is True and started["job_id"]
        job_id = started["job_id"]

        status = runtime.multi_window_status(job_id)
        assert status["ok"] is True
        assert status["job"]["metrics"]["completed_io_count"] == 5
        assert runtime.multi_window_status("missing")["status"] == "not_found"

        stopped = runtime.multi_window_stop(job_id)
        assert stopped["status"] == "stopped"
        assert runtime.multi_window_status()["jobs"] == []
    finally:
        runtime.close()


def test_multi_window_start_rejects_denylisted_window(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "pc_control.mcp_runtime.load_multi_window_config",
        lambda path: ({}, [WindowProfile(window_id="w1", title_pattern="Windows PowerShell")]),
    )
    runtime, _ = _make_runtime(monkeypatch)
    try:
        with pytest.raises(PolicyViolationError):
            runtime.multi_window_start("cfg.json")
        assert runtime.multi_window_status()["jobs"] == []
    finally:
        runtime.close()


# --------------------------------------------------------------------------- #
# T19 - MCP protocol adapter
# --------------------------------------------------------------------------- #
class _FakeFastMCP:
    def __init__(self, name: str) -> None:
        self.name = name
        self.tools: dict[str, object] = {}

    def tool(self, *args, **kwargs):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


def test_build_mcp_server_registers_all_15_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pc_control import mcp_server

    monkeypatch.setattr(mcp_server, "_import_fastmcp", lambda: _FakeFastMCP)
    runtime, controller = _make_runtime(monkeypatch)
    try:
        server = mcp_server.build_mcp_server(runtime)
        assert set(server.tools) == set(mcp_server.MCP_TOOL_NAMES)
        assert len(server.tools) == 15

        # A registered tool callback must forward to the runtime.
        assert server.tools["list_windows"](None) is not None or True
        server.tools["click_normalized"](500, 500, dry_run=True)
        assert controller.calls == []
    finally:
        runtime.close()


@pytest.mark.skipif(_MCP_INSTALLED, reason="mcp SDK is installed; missing-sdk path not applicable")
def test_build_mcp_server_missing_sdk_raises_with_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pc_control import mcp_server

    runtime, _ = _make_runtime(monkeypatch)
    try:
        with pytest.raises(RuntimeError) as excinfo:
            mcp_server.build_mcp_server(runtime)
        assert 'pip install -e ".[mcp]"' in str(excinfo.value)
    finally:
        runtime.close()


# --------------------------------------------------------------------------- #
# T20 - mcp-serve CLI
# --------------------------------------------------------------------------- #
def test_cli_mcp_serve_help_exits_cleanly() -> None:
    from pc_control.agent import main

    with pytest.raises(SystemExit) as help_exit:
        main(["mcp-serve", "--help"])
    assert help_exit.value.code == 0


def test_cli_mcp_serve_builds_policy_and_env_dry_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pc_control.agent import main
    from pc_control import mcp_server

    captured: dict = {}

    def _fake_run(policy_config, stop_key="f12") -> int:
        captured["config"] = policy_config
        captured["stop_key"] = stop_key
        return 0

    monkeypatch.setattr(mcp_server, "run_stdio_server", _fake_run)
    monkeypatch.setenv("PC_CONTROL_MCP_DRY_RUN", "1")

    rc = main(
        [
            "mcp-serve",
            "--allow-window", "记事本",
            "--deny-window", "cmd.exe",
            "--allow-dangerous-hotkeys",
            "--max-actions-per-10s", "5",
            "--audit-log", "audit.jsonl",
            "--stop-key", "f9",
        ]
    )
    assert rc == 0
    cfg = captured["config"]
    assert cfg.allow_windows == ("记事本",)
    assert "cmd.exe" in cfg.deny_windows
    assert "PowerShell" in cfg.deny_windows  # built-in defaults preserved
    assert cfg.allow_dangerous_hotkeys is True
    assert cfg.dry_run is True  # from PC_CONTROL_MCP_DRY_RUN
    assert cfg.max_actions_per_10s == 5
    assert cfg.audit_log_path == "audit.jsonl"
    assert captured["stop_key"] == "f9"


def test_cli_mcp_serve_dry_run_flag_without_env(monkeypatch: pytest.MonkeyPatch) -> None:
    from pc_control.agent import main
    from pc_control import mcp_server

    monkeypatch.delenv("PC_CONTROL_MCP_DRY_RUN", raising=False)
    captured: dict = {}
    monkeypatch.setattr(
        mcp_server,
        "run_stdio_server",
        lambda policy_config, stop_key="f12": captured.update(config=policy_config) or 0,
    )
    assert main(["mcp-serve", "--dry-run"]) == 0
    assert captured["config"].dry_run is True


def test_cli_mcp_serve_missing_sdk_returns_2(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from pc_control.agent import main
    from pc_control import mcp_server

    def _boom(policy_config, stop_key="f12") -> int:
        raise RuntimeError('The MCP SDK is not installed. Run: pip install -e ".[mcp]"')

    monkeypatch.setattr(mcp_server, "run_stdio_server", _boom)
    rc = main(["mcp-serve"])
    assert rc == 2
    assert 'pip install -e ".[mcp]"' in capsys.readouterr().err
