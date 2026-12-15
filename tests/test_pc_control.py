"""Unit tests for pc_control coordinate mapping, Win32 input, vision, and agent loop."""

from __future__ import annotations

import ctypes
import json
from pathlib import Path
import random
import threading
from unittest.mock import MagicMock, call, patch

from PIL import Image, ImageDraw
import pytest

from pc_control.agent import AgentConfig, AutomationAgent
from pc_control.controller import (
    BackgroundInputController,
    EmergencyStopError,
    InputController,
    _INPUT,
    _WM_CHAR,
    _WM_KEYDOWN,
    _WM_KEYUP,
    _WM_LBUTTONDBLCLK,
    _WM_LBUTTONDOWN,
    _WM_LBUTTONUP,
    _WM_MOUSEMOVE,
    _WM_MOUSEWHEEL,
    _key_to_vk,
    _send_unicode_char,
)
from pc_control.flows import FlowError, FlowRunner, flow_uses_action, load_flow
from pc_control.screen import (
    MonitorInfo,
    WindowInfo,
    compute_frame_diff,
    image_to_base64,
    normalized_to_screen,
    parse_hwnd,
    rank_windows,
)
from pc_control.skill_cache import SkillCache
from pc_control.uia import UIAutomationDetector
from pc_control.vision import (
    TextElement,
    VLMClient,
    _extract_json,
    annotate_som,
    find_text_matches,
    match_template,
    merge_elements,
)


def test_normalized_to_screen_single_and_multi_monitor() -> None:
    mon = MonitorInfo(index=1, left=0, top=0, width=1920, height=1080)
    assert normalized_to_screen(0, 0, mon) == (0, 0)
    assert normalized_to_screen(1000, 1000, mon) == (1919, 1079)
    assert normalized_to_screen(500, 500, mon) == (960, 540)

    mon2 = MonitorInfo(index=2, left=-1920, top=100, width=1920, height=1080)
    assert normalized_to_screen(-50, 1500, mon2) == (-1920, 1179)


def test_image_to_base64_resizes_when_exceeding_max_width() -> None:
    img = Image.new("RGB", (2560, 1440), color=(20, 40, 60))
    b64, scale = image_to_base64(img, max_width=1280)
    assert len(b64) > 0
    assert abs(scale - 0.5) < 1e-6


def test_find_text_matches_and_som_annotation() -> None:
    elements = [
        TextElement(1, "确定", 0.98, (10, 10, 50, 30), (30, 20)),
        TextElement(2, "取消操作", 0.95, (60, 10, 120, 30), (90, 20)),
    ]
    assert find_text_matches(elements, "确定", exact=True) == [elements[0]]
    assert find_text_matches(elements, "取消", exact=False) == [elements[1]]
    assert find_text_matches(elements, "取消", exact=True) == []

    img = Image.new("RGB", (200, 100), color=(255, 255, 255))
    annotated = annotate_som(img, elements, highlight_point=(30, 20))
    assert annotated.size == (200, 100)


def test_extract_json_handles_fences() -> None:
    raw = '```json\n{"action": "click", "nx": 500, "ny": 200}\n```'
    parsed = _extract_json(raw)
    assert parsed["action"] == "click"
    assert parsed["nx"] == 500


def test_execute_action_dispatches_click_element_and_done() -> None:
    controller = MagicMock()
    ocr = MagicMock()
    agent = AutomationAgent(
        controller=controller,
        ocr=ocr,
        config=AgentConfig(dry_run=False, use_uia=False),
    )
    mon = MonitorInfo(index=1, left=100, top=50, width=1920, height=1080)
    elements = [TextElement(7, "登录", 0.99, (200, 300, 260, 330), (230, 315))]

    done, log = agent.execute_action(
        {"action": "click_element", "element_id": 7, "button": "left", "clicks": 1, "reason": "login"},
        elements,
        mon,
    )
    assert not done
    assert "登录" in log
    controller.click.assert_called_once_with(330, 365, button="left", clicks=1)

    done2, log2 = agent.execute_action({"action": "done", "summary": "finished"}, elements, mon)
    assert done2
    assert "finished" in log2


def test_win32_input_struct_size_and_utf16_encoding() -> None:
    expected_size = 40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28
    assert ctypes.sizeof(_INPUT) == expected_size

    sent_counts: list[int] = []

    def _fake_send_input(n: int, arr: object, size: int) -> int:
        assert size == expected_size
        sent_counts.append(n)
        return n

    with patch("pc_control.controller.ctypes.windll.user32.SendInput", side_effect=_fake_send_input):
        assert _send_unicode_char("你") is True
        assert _send_unicode_char("🚀") is True

    # BMP character = 1 UTF-16 unit (down + up = 2); emoji surrogate pair = 2 units (4 events)
    assert sent_counts == [2, 4]


def test_clipboard_type_text_restores_previous_clipboard() -> None:
    with (
        patch("pc_control.controller.pyperclip.paste", return_value="old_clip") as mock_paste,
        patch("pc_control.controller.pyperclip.copy") as mock_copy,
        patch("pc_control.controller.pyautogui.hotkey") as mock_hotkey,
        patch("pc_control.controller.time.sleep"),
    ):
        ctrl = InputController()
        ctrl.type_text("你好世界", use_clipboard=True)

    mock_paste.assert_called_once()
    mock_hotkey.assert_called_once_with("ctrl", "v")
    assert mock_copy.call_args_list == [call("你好世界"), call("old_clip")]


def test_compute_frame_diff() -> None:
    black = Image.new("RGB", (320, 180), color=(0, 0, 0))
    white = Image.new("RGB", (320, 180), color=(255, 255, 255))
    assert compute_frame_diff(black, black) == 0.0
    assert compute_frame_diff(black, white) > 0.2


def test_merge_elements_dedup_and_enrichment() -> None:
    uia_els = [
        TextElement(1, "Button", 1.0, (10, 10, 90, 40), (50, 25), control_type="Button", source="uia"),
        TextElement(2, "Username", 1.0, (10, 60, 150, 90), (80, 75), control_type="Edit", source="uia"),
    ]
    ocr_els = [
        TextElement(1, "Submit", 0.95, (20, 15, 80, 35), (50, 25)),
        TextElement(2, "Username", 0.92, (15, 65, 95, 85), (55, 75)),
        TextElement(3, "Forgot?", 0.90, (200, 100, 260, 120), (230, 110)),
    ]

    merged = merge_elements(uia_els, ocr_els)
    assert len(merged) == 3
    assert [el.index for el in merged] == [1, 2, 3]
    assert merged[0].text == "Submit"
    assert merged[0].source == "uia"
    assert merged[1].text == "Username"
    assert merged[2].text == "Forgot?"
    assert merged[2].source == "ocr"


def test_match_template_finds_icon() -> None:
    canvas = Image.new("RGB", (200, 150), color=(25, 30, 40))
    draw = ImageDraw.Draw(canvas)
    draw.rectangle([80, 50, 99, 69], fill=(220, 180, 40))
    draw.line([82, 52, 97, 67], fill=(20, 20, 20), width=2)

    needle = canvas.crop((80, 50, 100, 70))
    matches = match_template(canvas, needle, threshold=0.95)
    assert len(matches) == 1
    assert abs(matches[0].center[0] - 90) <= 1
    assert abs(matches[0].center[1] - 60) <= 1
    assert matches[0].source == "template"


def test_agent_stuck_detection_and_trace_output(tmp_path: Path) -> None:
    controller = MagicMock()
    ocr = MagicMock()
    ocr.detect.return_value = []
    vlm = MagicMock()
    vlm.decide_action.return_value = {"action": "click", "nx": 500, "ny": 500, "reason": "retry"}

    static_img = Image.new("RGB", (400, 300), color=(30, 30, 30))
    mon = MonitorInfo(index=1, left=0, top=0, width=400, height=300)

    agent = AutomationAgent(
        controller=controller,
        ocr=ocr,
        vlm=vlm,
        config=AgentConfig(
            max_steps=5,
            max_stuck_steps=2,
            diff_threshold=0.005,
            trace_dir=str(tmp_path),
            use_uia=False,
        ),
    )

    with (
        patch.object(agent, "_capture", return_value=(static_img, mon, None)),
        patch.object(agent, "_wait_for_ui_settle", return_value=0.0),
    ):
        history = agent.run_task("test stuck")

    assert vlm.decide_action.call_count == 2
    assert "STUCK" in history[-1]
    assert (tmp_path / "step_01.png").exists()
    assert (tmp_path / "step_02.png").exists()
    lines = (tmp_path / "trace.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["step"] == 1


def test_find_text_matches_prefers_exact_and_smaller_child() -> None:
    elements = [
        TextElement(1, "pc_control_backup", 0.99, (100, 100, 300, 120), (200, 110), control_type="Text", source="ocr"),
        TextElement(2, "pc_control", 1.0, (100, 140, 900, 170), (500, 155), control_type="ListItem", source="uia"),
        TextElement(3, "pc_control", 1.0, (100, 140, 220, 170), (160, 155), control_type="Edit", source="uia"),
    ]
    matches = find_text_matches(elements, "pc_control", exact=False)
    assert [el.index for el in matches] == [3, 2, 1]


def test_rank_windows_exact_match_and_filters_slivers() -> None:
    windows = [
        WindowInfo(1, "抖音菜单", 1120, 116, 3, 675, is_minimized=False),
        WindowInfo(2, "抖音挂件", 991, 0, 929, 152, is_minimized=False),
        WindowInfo(3, "抖音", -32000, -32000, 160, 28, is_minimized=True),
    ]
    # Empty query preserves original Z-order for list-windows
    assert [w.hwnd for w in rank_windows(windows, "")] == [1, 2, 3]
    # Searching "抖音" filters out 3px sliver and ranks exact "抖音" ahead of "抖音挂件"
    ranked = rank_windows(windows, "抖音")
    assert [w.hwnd for w in ranked] == [3, 2]


def test_vlm_client_ping_and_missing_key_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PC_CONTROL_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("PC_CONTROL_TEXT_ONLY", raising=False)
    monkeypatch.delenv("PC_CONTROL_TIMEOUT", raising=False)
    with pytest.raises(ValueError, match="Missing API key"):
        VLMClient()

    fake_resp = MagicMock()
    fake_resp.choices = [MagicMock(message=MagicMock(content="OK"))]
    fake_client = MagicMock()
    fake_client.chat.completions.create.return_value = fake_resp

    with patch("pc_control.vision.OpenAI", return_value=fake_client) as mock_openai:
        client = VLMClient(api_key="test-key", base_url="https://example.test/v1", model="test-vl")
        reply = client.ping()

    assert reply == "OK"
    assert client.base_url == "https://example.test/v1"
    # The bounded per-request timeout (BUG-13) is always forwarded to the SDK client.
    mock_openai.assert_called_once_with(
        api_key="test-key", base_url="https://example.test/v1", timeout=30.0
    )
    call_kwargs = fake_client.chat.completions.create.call_args.kwargs
    assert call_kwargs["model"] == "test-vl"
    content_parts = call_kwargs["messages"][0]["content"]
    assert any(part.get("type") == "image_url" for part in content_parts)


def test_uia_reads_edit_value_property() -> None:
    def _make_rect(left: int, top: int, right: int, bottom: int) -> MagicMock:
        r = MagicMock()
        r.left, r.top, r.right, r.bottom = left, top, right, bottom
        return r

    def _make_edit(name: str, value: str, bbox: tuple[int, int, int, int]) -> MagicMock:
        ctrl = MagicMock()
        ctrl.ControlTypeName = "EditControl"
        ctrl.IsOffscreen = False
        ctrl.IsEnabled = True
        ctrl.Name = name
        ctrl.BoundingRectangle = _make_rect(*bbox)
        ctrl.GetPropertyValue.return_value = value
        ctrl.GetChildren.return_value = []
        return ctrl

    cell_edit = _make_edit("名称", "pc_control", (100, 200, 220, 230))
    multiline_edit = _make_edit("文本编辑器", "line1\nline2", (100, 250, 500, 450))

    root = MagicMock()
    root.ControlTypeName = "WindowControl"
    root.IsOffscreen = False
    root.IsEnabled = True
    root.GetChildren.return_value = [cell_edit, multiline_edit]

    mock_auto = MagicMock()
    mock_auto.PropertyId.ValueValueProperty = 30045
    mock_auto.ControlFromHandle.return_value = root

    detector = UIAutomationDetector()
    els = detector._collect(
        mock_auto,
        MonitorInfo(1, 0, 0, 1920, 1080),
        hwnd=123,
        max_depth=4,
        max_elements=50,
        timeout_seconds=1.0,
    )
    assert [el.text for el in els] == ["pc_control", "文本编辑器"]
    cell_edit.GetPropertyValue.assert_called_once_with(30045)


def test_execute_action_normalizes_vlm_aliases() -> None:
    controller = MagicMock()
    ocr = MagicMock()
    agent = AutomationAgent(
        controller=controller,
        ocr=ocr,
        config=AgentConfig(dry_run=False, use_uia=False),
    )
    mon = MonitorInfo(index=1, left=100, top=50, width=1920, height=1080)
    elements = [TextElement(7, "pc_control", 1.0, (200, 300, 260, 330), (230, 315))]

    dbl = {"action": "double_click", "element_id": 7, "reason": "open"}
    assert agent._resolve_action_point(dbl, elements, mon) == (230, 315)
    done, _ = agent.execute_action(dbl, elements, mon)
    assert not done
    controller.click.assert_called_once_with(330, 365, button="left", clicks=2)

    controller.reset_mock()
    done_r, _ = agent.execute_action({"action": "right_click", "element_id": 7}, elements, mon)
    assert not done_r
    controller.click.assert_called_once_with(330, 365, button="right", clicks=1)

    assert agent._resolve_action_point({"action": "click", "element_id": 7}, elements, mon) == (230, 315)

    done_f, log_f = agent.execute_action({"action": "finish", "summary": "ok"}, elements, mon)
    assert done_f
    assert "ok" in log_f


def test_uia_first_skips_ocr_and_click_text_falls_back_to_ocr() -> None:
    controller = MagicMock()
    ocr = MagicMock()
    ocr.detect.return_value = [
        TextElement(1, "OCR_ONLY_BTN", 0.96, (200, 100, 300, 130), (250, 115)),
    ]

    uia_els = [
        TextElement(i + 1, "Save" if i == 0 else f"Item{i}", 1.0, (10, i * 25, 80, i * 25 + 20), (45, i * 25 + 10), source="uia")
        for i in range(10)
    ]
    uia = MagicMock()
    uia.detect.return_value = uia_els

    img = Image.new("RGB", (400, 300), color=(20, 20, 20))
    mon = MonitorInfo(index=1, left=0, top=0, width=400, height=300)

    agent = AutomationAgent(
        controller=controller,
        ocr=ocr,
        uia=uia,
        config=AgentConfig(dry_run=False, use_uia=True),
    )

    with patch.object(agent, "_capture", return_value=(img, mon, 999)):
        ok_uia = agent.click_text("Save")
        assert ok_uia is True
        assert ocr.detect.call_count == 0
        controller.click.assert_called_once_with(45, 10, clicks=1)

        controller.reset_mock()
        ok_ocr = agent.click_text("OCR_ONLY_BTN")
        assert ok_ocr is True
        assert ocr.detect.call_count == 1
        controller.click.assert_called_once_with(250, 115, clicks=1)


def test_vlm_client_image_width_defaults_and_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PC_CONTROL_IMAGE_WIDTH", raising=False)
    with patch("pc_control.vision.OpenAI"):
        c_default = VLMClient(api_key="test-key")
        assert c_default.image_max_width == 1024
        assert c_default.image_quality == 75

        monkeypatch.setenv("PC_CONTROL_IMAGE_WIDTH", "1280")
        c_env = VLMClient(api_key="test-key")
        assert c_env.image_max_width == 1280


def test_vlm_history_omits_raw_pixel_coords() -> None:
    controller = MagicMock()
    ocr = MagicMock()
    ocr.detect.return_value = []
    seen_histories: list[list[str]] = []

    def _decide_side_effect(**kwargs: object) -> dict[str, object]:
        seen_histories.append(list(kwargs["history"]))  # type: ignore[arg-type]
        if len(seen_histories) == 1:
            return {"action": "click", "nx": 250, "ny": 500, "clicks": 2, "reason": "try"}
        return {"action": "done", "summary": "ok"}

    vlm = MagicMock()
    vlm.decide_action.side_effect = _decide_side_effect

    img = Image.new("RGB", (400, 300), color=(30, 30, 30))
    mon = MonitorInfo(index=1, left=100, top=200, width=1920, height=1080)

    agent = AutomationAgent(
        controller=controller,
        ocr=ocr,
        vlm=vlm,
        config=AgentConfig(max_steps=4, use_uia=False),
    )

    with (
        patch.object(agent, "_capture", return_value=(img, mon, None)),
        patch.object(agent, "_wait_for_ui_settle", return_value=0.1),
    ):
        history = agent.run_task("open")

    assert len(seen_histories) == 2
    assert seen_histories[0] == []
    step2_history_text = "\n".join(seen_histories[1])
    assert "normalized=(250, 500)" in step2_history_text
    assert "580" not in step2_history_text
    assert "740" not in step2_history_text
    assert "DONE: ok" in history[-1]


def test_scroll_respects_confirm_callback() -> None:
    """`scroll` must honour the confirmation hook just like click/drag (BUG-07)."""
    rejected = InputController(confirm_callback=lambda _desc: False)
    with pytest.raises(EmergencyStopError):
        rejected.scroll(-300)

    seen: list[str] = []
    accepted = InputController(confirm_callback=lambda desc: seen.append(desc) or True)
    with (
        patch("pc_control.controller.pyautogui.scroll") as mock_scroll,
        patch("pc_control.controller.pyautogui.moveTo") as mock_move,
    ):
        accepted.scroll(-120, x=10, y=20)
    mock_scroll.assert_called_once_with(-120)
    mock_move.assert_called_once_with(10, 20, duration=0.08)
    assert seen == ["scroll(-120, x=10, y=20)"]


def test_agent_close_releases_only_owned_skill_cache(tmp_path: Path) -> None:
    """`AutomationAgent.close()` frees an internal SQLite cache but never an injected one."""
    # Injected cache: NOT owned -> close() must leave it untouched.
    injected = MagicMock()
    agent_injected = AutomationAgent(
        controller=MagicMock(),
        ocr=MagicMock(),
        config=AgentConfig(use_uia=False),
        skill_cache=injected,
    )
    assert agent_injected._owns_skill_cache is False
    agent_injected.close()
    injected.close.assert_not_called()

    # Self-built cache: owned -> close() must release it exactly once.
    agent_owned = AutomationAgent(
        controller=MagicMock(),
        ocr=MagicMock(),
        config=AgentConfig(use_uia=False, skill_cache_path=str(tmp_path / "skills.db")),
    )
    assert agent_owned._owns_skill_cache is True
    with patch.object(agent_owned.skill_cache, "close") as mock_close:
        agent_owned.close()
    mock_close.assert_called_once()

    # Context-manager form closes on exit.
    agent_ctx = AutomationAgent(
        controller=MagicMock(),
        ocr=MagicMock(),
        config=AgentConfig(use_uia=False, skill_cache_path=str(tmp_path / "skills2.db")),
    )
    assert agent_ctx._owns_skill_cache is True
    with patch.object(agent_ctx.skill_cache, "close") as mock_close2:
        with agent_ctx:
            pass
    mock_close2.assert_called_once()


def test_skill_cache_composite_index_and_near_duplicate_dedup(tmp_path: Path) -> None:
    """A composite index exists and near-identical frames reuse a single row (OPT-01)."""
    db = tmp_path / "skills.db"
    with SkillCache(db) as cache:
        index_names = {row[1] for row in cache._conn.execute("PRAGMA index_list('skills')")}
        assert "idx_skills_task_role" in index_names

        elements = [TextElement(1, "提交", 0.99, (0, 0, 10, 10), (5, 5))]
        monitor = MonitorInfo(index=1, left=0, top=0, width=800, height=600)
        decision = {"action": "click_element", "element_id": 1}
        phash = 0xABCDEF0123456789

        first = cache.record("task", phash, elements, decision, monitor, window_role="DEFAULT")
        assert first > 0

        # Same action + nearly identical frame (Hamming distance 2) -> reuse the row.
        near = phash ^ 0b11
        second = cache.record("task", near, elements, decision, monitor, window_role="DEFAULT")
        assert second == first
        assert cache._conn.execute("SELECT COUNT(*) FROM skills").fetchone()[0] == 1

        # A different action type still gets its own row.
        third = cache.record(
            "task",
            near,
            elements,
            {"action": "click_text", "query": "下一步"},
            monitor,
            window_role="DEFAULT",
        )
        assert third != first
        assert cache._conn.execute("SELECT COUNT(*) FROM skills").fetchone()[0] == 2


# --------------------------------------------------------------------------- #
# T8 (BUG-09 / BUG-11): template matching NMS in the ROI-offset space + handle
# --------------------------------------------------------------------------- #
def _noise_canvas(width: int, height: int, seed: int) -> Image.Image:
    """A deterministic high-texture canvas so only the pasted patch scores highly."""
    rng = random.Random(seed)
    return Image.frombytes("RGB", (width, height), rng.randbytes(width * height * 3))


def _distinctive_patch() -> Image.Image:
    patch = Image.new("RGB", (40, 40), color=(28, 28, 32))
    draw = ImageDraw.Draw(patch)
    draw.rectangle([4, 4, 18, 18], fill=(238, 62, 62))
    draw.rectangle([22, 22, 36, 36], fill=(58, 238, 58))
    draw.ellipse([20, 4, 34, 18], fill=(62, 62, 238))
    draw.line([0, 39, 39, 0], fill=(250, 250, 250), width=2)
    return patch


def test_match_template_roi_nms_deduplicates_overlapping_hits() -> None:
    """BUG-09: NMS must compare candidates in the ORIGINAL image space when a ROI is used.

    With a non-zero ROI offset the old code compared local candidate boxes against
    already-shifted `kept` boxes, so adjacent peaks were never merged and the same icon
    was reported up to `max_results` times.
    """
    canvas = _noise_canvas(400, 300, seed=20240607)
    template = _distinctive_patch()
    canvas.paste(template, (100, 90))

    # roi -> crop origin (40, 30); the true match is at global (100, 90) == local (60, 60).
    hits = match_template(
        canvas,
        template,
        threshold=0.75,
        max_results=5,
        roi=(0.1, 0.1, 0.9, 0.9),
    )

    assert len(hits) == 1
    assert hits[0].bbox == (100, 90, 140, 130)
    assert hits[0].center == (120, 110)
    assert hits[0].source == "template"


def test_match_template_releases_template_file_handle(tmp_path: Path) -> None:
    """BUG-11: a `Path` template must be decoded fully so Windows can delete the file."""
    canvas = _noise_canvas(200, 150, seed=990011)
    template_path = tmp_path / "icon.png"
    _distinctive_patch().save(template_path)

    hits = match_template(canvas, template_path, threshold=0.75)
    # (No match expected here; we only need the file handle released after the call.)
    assert isinstance(hits, list)

    template_path.unlink()  # must not raise PermissionError on Windows
    assert not template_path.exists()


# --------------------------------------------------------------------------- #
# T11 (BUG-13): VLMClient per-request timeout
# --------------------------------------------------------------------------- #
def test_vlm_client_timeout_default_env_fallback_and_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PC_CONTROL_TIMEOUT", raising=False)
    with patch("pc_control.vision.OpenAI") as openai_cls:
        client = VLMClient(api_key="test-key")
        assert client.timeout == 30.0
        assert openai_cls.call_args.kwargs["timeout"] == 30.0

        monkeypatch.setenv("PC_CONTROL_TIMEOUT", "12.5")
        VLMClient(api_key="test-key")
        assert openai_cls.call_args.kwargs["timeout"] == 12.5

        # Non-positive and non-numeric values fall back to the safe default.
        monkeypatch.setenv("PC_CONTROL_TIMEOUT", "0")
        VLMClient(api_key="test-key")
        assert openai_cls.call_args.kwargs["timeout"] == 30.0

        monkeypatch.setenv("PC_CONTROL_TIMEOUT", "not-a-number")
        VLMClient(api_key="test-key")
        assert openai_cls.call_args.kwargs["timeout"] == 30.0

        # An explicit constructor argument always wins over the environment.
        VLMClient(api_key="test-key", timeout=5)
        assert openai_cls.call_args.kwargs["timeout"] == 5.0


# --------------------------------------------------------------------------- #
# T12 (BUG-14b): one-time GDI signature setup must be race-free
# --------------------------------------------------------------------------- #
class _CountingWindll:
    """Counts how often the GDI configuration body actually touches the DLLs."""

    def __init__(self) -> None:
        self.user32_accesses = 0
        self.gdi32_accesses = 0
        self._user32 = MagicMock()
        self._gdi32 = MagicMock()

    @property
    def user32(self) -> MagicMock:
        self.user32_accesses += 1
        return self._user32

    @property
    def gdi32(self) -> MagicMock:
        self.gdi32_accesses += 1
        return self._gdi32


class _FakeCtypes:
    def __init__(self) -> None:
        self.windll = _CountingWindll()
        self.c_int = ctypes.c_int
        self.POINTER = ctypes.POINTER
        self.c_void_p = ctypes.c_void_p


def test_gdi_api_signatures_are_configured_exactly_once_under_concurrency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BUG-14b: the double-checked lock must let only one thread configure signatures."""
    import pc_control.screen as screen_mod

    fake_ctypes = _FakeCtypes()
    monkeypatch.setattr(screen_mod, "ctypes", fake_ctypes)
    monkeypatch.setattr(screen_mod, "_GDI_API_READY", False)

    barrier = threading.Barrier(8)

    def _worker() -> None:
        barrier.wait()
        screen_mod._configure_print_window_api()

    threads = [threading.Thread(target=_worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert screen_mod._GDI_API_READY is True
    assert fake_ctypes.windll.user32_accesses == 1
    assert fake_ctypes.windll.gdi32_accesses == 1


def test_vlm_client_deepseek_reasoner_text_only_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PC_CONTROL_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("PC_CONTROL_TEXT_ONLY", raising=False)
    monkeypatch.delenv("PC_CONTROL_TIMEOUT", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-test-key")

    ping_resp = MagicMock()
    ping_resp.choices = [MagicMock(message=MagicMock(content="OK", reasoning_content="checking"))]
    action_resp = MagicMock()
    action_resp.choices = [
        MagicMock(
            message=MagicMock(
                content='{"action": "click_element", "element_id": 1, "button": "left", "clicks": 1, "reason": "ok"}',
                reasoning_content="step thinking",
            )
        )
    ]
    fake_client = MagicMock()
    fake_client.chat.completions.create.side_effect = [ping_resp, action_resp]

    with patch("pc_control.vision.OpenAI", return_value=fake_client) as mock_openai:
        client = VLMClient(
            base_url="https://api.deepseek.com/v1",
            model="deepseek-reasoner",
        )
        assert client.text_only is True
        assert client.is_reasoning_model is True
        mock_openai.assert_called_once_with(
            api_key="ds-test-key",
            base_url="https://api.deepseek.com/v1",
            timeout=60.0,
        )

        assert client.ping() == "OK"
        ping_kwargs = fake_client.chat.completions.create.call_args_list[0].kwargs
        assert ping_kwargs["model"] == "deepseek-reasoner"
        assert ping_kwargs["max_tokens"] >= 1024
        assert "temperature" not in ping_kwargs
        assert isinstance(ping_kwargs["messages"][0]["content"], str)

        img = Image.new("RGB", (1000, 1000), color=(0, 0, 0))
        mon = MonitorInfo(index=1, left=0, top=0, width=1000, height=1000)
        els = [TextElement(1, "登录", 0.99, (400, 300, 600, 340), (500, 320), control_type="Button")]
        decision = client.decide_action(img, "点击登录", els, mon)
        assert decision["action"] == "click_element"
        assert decision["element_id"] == 1

        act_kwargs = fake_client.chat.completions.create.call_args_list[1].kwargs
        assert "temperature" not in act_kwargs
        assert act_kwargs["max_tokens"] >= 1024
        user_msg = act_kwargs["messages"][1]["content"]
        assert isinstance(user_msg, str)
        assert "@(nx=500, ny=320)" in user_msg


def test_vlm_client_text_only_override_and_vl_model_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PC_CONTROL_TEXT_ONLY", raising=False)
    with patch("pc_control.vision.OpenAI"):
        ds_vl = VLMClient(api_key="k", model="deepseek-vl2")
        assert ds_vl.text_only is False

        monkeypatch.setenv("PC_CONTROL_TEXT_ONLY", "0")
        forced_vision = VLMClient(api_key="k", base_url="https://api.deepseek.com/v1", model="deepseek-chat")
        assert forced_vision.text_only is False

        explicit_text = VLMClient(api_key="k", model="gpt-4o-mini", text_only=True)
        assert explicit_text.text_only is True


def test_vlm_client_deepseek_flash_computer_use_vision_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in (
        "PC_CONTROL_MODEL",
        "PC_CONTROL_BASE_URL",
        "PC_CONTROL_API_KEY",
        "OPENAI_API_KEY",
        "PC_CONTROL_TEXT_ONLY",
        "PC_CONTROL_TIMEOUT",
        "PC_CONTROL_THINKING",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-test-key")

    action_resp = MagicMock()
    action_resp.choices = [
        MagicMock(
            message=MagicMock(
                content='{"action": "click", "nx": 100, "ny": 200, "reason": "ok"}',
                reasoning_content="step thinking",
            )
        )
    ]
    fake_client = MagicMock()
    fake_client.chat.completions.create.return_value = action_resp

    with patch("pc_control.vision.OpenAI", return_value=fake_client) as mock_openai:
        client = VLMClient(base_url="https://api.deepseek.com/v1", model="deepseek-flash")
        assert client.text_only is False
        assert client.is_reasoning_model is True
        mock_openai.assert_called_once_with(
            api_key="ds-test-key",
            base_url="https://api.deepseek.com/v1",
            timeout=60.0,
        )

        img = Image.new("RGB", (1000, 1000), color=(0, 0, 0))
        mon = MonitorInfo(index=1, left=0, top=0, width=1000, height=1000)
        els = [TextElement(1, "确定", 0.99, (400, 300, 600, 340), (500, 320), control_type="Button")]
        decision = client.decide_action(img, "点击确定", els, mon)
        assert decision["action"] == "click"

        act_kwargs = fake_client.chat.completions.create.call_args.kwargs
        assert act_kwargs["model"] == "deepseek-flash"
        assert act_kwargs["max_tokens"] >= 2048
        assert "temperature" not in act_kwargs
        assert "extra_body" not in act_kwargs
        user_msg = act_kwargs["messages"][1]["content"]
        assert isinstance(user_msg, list)
        image_parts = [p for p in user_msg if p.get("type") == "image_url"]
        assert image_parts, "deepseek-flash must receive a screenshot in vision/CUA mode"
        assert image_parts[0]["image_url"]["url"].startswith("data:image/jpeg;base64,")


def test_vlm_client_deepseek_default_model_and_thinking_toggle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in (
        "PC_CONTROL_MODEL",
        "PC_CONTROL_BASE_URL",
        "OPENAI_BASE_URL",
        "PC_CONTROL_TEXT_ONLY",
        "PC_CONTROL_THINKING",
    ):
        monkeypatch.delenv(var, raising=False)

    with patch("pc_control.vision.OpenAI") as mock_openai:
        default_ds = VLMClient(api_key="k", base_url="https://api.deepseek.com/v1")
        assert default_ds.model == "deepseek-flash"
        assert default_ds.text_only is False
        assert default_ds.thinking is None

        monkeypatch.setenv("PC_CONTROL_THINKING", "0")
        disabled = VLMClient(
            api_key="k",
            base_url="https://api.deepseek.com/v1",
            model="deepseek-flash",
        )
        assert disabled.thinking is False
        ping_resp = MagicMock()
        ping_resp.choices = [MagicMock(message=MagicMock(content="OK", reasoning_content=""))]
        mock_openai.return_value.chat.completions.create.return_value = ping_resp
        assert disabled.ping() == "OK"
        call_kwargs = mock_openai.return_value.chat.completions.create.call_args.kwargs
        assert call_kwargs["extra_body"] == {"thinking": {"type": "disabled"}}


def test_vlm_client_legacy_deepseek_models_stay_text_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PC_CONTROL_TEXT_ONLY", raising=False)
    monkeypatch.delenv("PC_CONTROL_THINKING", raising=False)
    with patch("pc_control.vision.OpenAI"):
        for name in ("deepseek-reasoner", "deepseek-chat", "deepseek-v4-pro"):
            client = VLMClient(api_key="k", base_url="https://api.deepseek.com/v1", model=name)
            assert client.text_only is True

        flash = VLMClient(
            api_key="k",
            base_url="https://api.deepseek.com/v1",
            model="deepseek-flash",
        )
        assert flash.text_only is False

        third_party = VLMClient(
            api_key="k",
            base_url="https://api.siliconflow.cn/v1",
            model="deepseek-ai/DeepSeek-V4.1-Flash",
        )
        assert third_party.text_only is False


def test_parse_hwnd_decimal_and_hex() -> None:
    assert parse_hwnd("12345") == 12345
    assert parse_hwnd("0x1A2B") == 0x1A2B
    assert parse_hwnd(99) == 99
    with pytest.raises(ValueError):
        parse_hwnd("0")
    with pytest.raises(ValueError):
        parse_hwnd("abc")


def test_key_to_vk_mapping() -> None:
    assert _key_to_vk("enter") == 0x0D
    assert _key_to_vk("f12") == 0x7B
    assert _key_to_vk("a") == ord("A")
    with pytest.raises(ValueError):
        _key_to_vk("not-a-key")


def test_background_controller_click_and_type_messages() -> None:
    sent: list[tuple[int, int, int]] = []
    ctrl = BackgroundInputController(hwnd=0x1234)
    ctrl._post = lambda msg, wparam=0, lparam=0: sent.append((msg, wparam, lparam)) or True  # type: ignore[method-assign]
    ctrl._client_point = lambda x, y: (10, 20)  # type: ignore[method-assign]

    lp = (20 << 16) | 10
    ctrl.click(100, 200, clicks=2)
    assert sent == [
        (_WM_MOUSEMOVE, 0, lp),
        (_WM_LBUTTONDOWN, 0x0001, lp),
        (_WM_LBUTTONUP, 0, lp),
        (_WM_LBUTTONDBLCLK, 0x0001, lp),
        (_WM_LBUTTONUP, 0, lp),
    ]

    sent.clear()
    ctrl.type_text("你A", press_enter=True)
    assert sent[0] == (_WM_CHAR, ord("你"), 1)
    assert sent[1] == (_WM_CHAR, ord("A"), 1)
    assert [msg for msg, _, _ in sent[2:]] == [_WM_KEYDOWN, _WM_KEYUP]

    sent.clear()
    ctrl.hotkey("ctrl", "c")
    assert [(msg, wp) for msg, wp, _ in sent] == [
        (_WM_KEYDOWN, 0x11),
        (_WM_KEYDOWN, ord("C")),
        (_WM_KEYUP, ord("C")),
        (_WM_KEYUP, 0x11),
    ]


def test_background_controller_scroll_wheel_message() -> None:
    sent: list[tuple[int, int, int]] = []
    ctrl = BackgroundInputController(hwnd=0x1234)
    ctrl._post = lambda msg, wparam=0, lparam=0: sent.append((msg, wparam, lparam)) or True  # type: ignore[method-assign]
    ctrl.scroll(2, x=300, y=400)
    assert sent == [(_WM_MOUSEWHEEL, 240 << 16, (400 << 16) | 300)]


def test_agent_capture_by_hwnd_and_background_focus() -> None:
    controller = MagicMock()
    ocr = MagicMock()
    img = Image.new("RGB", (100, 80), color=(1, 2, 3))
    mon = MonitorInfo(-1, 10, 20, 100, 80)
    win = WindowInfo(hwnd=0x1234, title="Game", left=10, top=20, width=100, height=80)
    agent = AutomationAgent(
        controller=controller,
        ocr=ocr,
        config=AgentConfig(
            window_title="Game",
            window_hwnd=0x1234,
            background_input=True,
            use_uia=False,
        ),
    )
    with patch(
        "pc_control.agent.capture_window_by_hwnd", return_value=(img, mon, win)
    ) as mock_cap:
        out_img, out_mon, out_hwnd = agent._capture(focus_window_flag=True)
        assert out_hwnd == 0x1234
        assert out_mon == mon
        mock_cap.assert_called_once_with(0x1234, focus=False)

        mock_cap.reset_mock()
        agent.config.background_input = False
        agent._capture(focus_window_flag=True)
        mock_cap.assert_called_once_with(0x1234, focus=True)


def _make_flow_agent() -> MagicMock:
    agent = MagicMock()
    agent.config = AgentConfig(dry_run=False, use_uia=False)
    agent.controller = MagicMock()
    agent.click_text.return_value = True
    agent.click_template.return_value = True
    agent.execute_action.return_value = (False, "action ok")
    agent._capture.return_value = (
        Image.new("RGB", (100, 100)),
        MonitorInfo(index=1, left=0, top=0, width=100, height=100),
        None,
    )
    agent._perceive.return_value = [
        TextElement(1, "师门", 0.99, (10, 10, 50, 30), (30, 20))
    ]
    agent.run_task.return_value = ["[Step 1] DONE: ok"]
    return agent


def test_flow_loads_yaml_and_runs_basic_steps(tmp_path: Path) -> None:
    flow_file = tmp_path / "demo.yaml"
    flow_file.write_text(
        """
name: demo
target:
  window: "记事本"
  hwnd: 0x1234
steps:
  - action: click_text
    query: "任务"
  - action: click_template
    template: tpl.png
    threshold: 0.9
  - action: click
    nx: 500
    ny: 250
  - action: type_text
    text: "hello"
    press_enter: true
  - action: hotkey
    keys: ["ctrl", "c"]
  - action: wait_text
    query: "师门"
    timeout: 0.1
  - action: log
    message: "done"
""",
        encoding="utf-8",
    )
    flow = load_flow(flow_file)
    assert flow["target"]["window"] == "记事本"
    assert flow_uses_action(flow, "run_task") is False

    agent = _make_flow_agent()
    history = FlowRunner(agent, flow).run()

    agent.click_text.assert_called_once_with("任务", exact=False, clicks=1)
    agent.click_template.assert_called_once_with("tpl.png", threshold=0.9, clicks=1)
    assert agent.execute_action.call_count == 3
    first = agent.execute_action.call_args_list[0].args[0]
    assert first["action"] == "click" and first["nx"] == 500 and first["ny"] == 250
    second = agent.execute_action.call_args_list[1].args[0]
    assert second["action"] == "type_text" and second["press_enter"] is True
    third = agent.execute_action.call_args_list[2].args[0]
    assert third["action"] == "hotkey" and third["keys"] == ["ctrl", "c"]
    assert any("LOG done" in line for line in history)


def test_flow_loads_json(tmp_path: Path) -> None:
    flow_file = tmp_path / "flow.json"
    flow_file.write_text(
        json.dumps({"steps": [{"action": "log", "message": "hi"}]}),
        encoding="utf-8",
    )
    flow = load_flow(flow_file)
    history = FlowRunner(_make_flow_agent(), flow).run()
    assert "LOG hi" in history[0]


def test_flow_loop_if_and_optional_steps() -> None:
    agent = _make_flow_agent()
    agent.click_text.return_value = False
    flow = {
        "steps": [
            {"action": "click_text", "query": "missing", "optional": True},
            {
                "action": "if_text",
                "query": "师门",
                "then": [{"action": "hotkey", "keys": ["esc"]}],
                "else": [{"action": "log", "message": "else branch"}],
            },
            {
                "action": "loop",
                "times": 2,
                "steps": [{"action": "click", "nx": 100, "ny": 200}],
            },
            {
                "action": "loop",
                "until_text": "师门",
                "max_iterations": 3,
                "steps": [{"action": "log", "message": "tick"}],
            },
        ]
    }
    history = FlowRunner(agent, flow).run()
    assert any("SKIP" in line for line in history)
    assert any("if_text" in line and "then" in line for line in history)
    assert not any("else branch" in line for line in history)
    assert agent.execute_action.call_count == 3
    assert any("loop x2" in line for line in history)
    assert any("loop until_text" in line for line in history)
    assert any("LOG tick" in line for line in history)


def test_flow_errors(tmp_path: Path) -> None:
    with pytest.raises(FlowError):
        load_flow(tmp_path / "missing.yaml")

    bad = tmp_path / "bad.yaml"
    bad.write_text("name: x\nsteps: []\n", encoding="utf-8")
    with pytest.raises(FlowError, match="non-empty"):
        load_flow(bad)

    agent = _make_flow_agent()
    with pytest.raises(FlowError, match="Unknown flow action"):
        FlowRunner(agent, {"steps": [{"action": "nope"}]}).run()

    agent.click_text.return_value = False
    with pytest.raises(FlowError, match="Text not found"):
        FlowRunner(agent, {"steps": [{"action": "click_text", "query": "x"}]}).run()

    with pytest.raises(FlowError, match="requires field"):
        FlowRunner(agent, {"steps": [{"action": "click", "nx": 1}]}).run()


def test_cli_list_windows_json(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    from pc_control import agent as agent_module

    windows = [
        WindowInfo(123, "梦幻西游", 0, 0, 800, 600, pid=4321),
        WindowInfo(456, "记事本", 0, 0, 800, 600, pid=999),
    ]
    monkeypatch.setattr(agent_module, "find_windows", lambda *a, **k: windows)
    monkeypatch.setattr(agent_module, "load_dotenv", lambda *a, **k: None)
    monkeypatch.setattr(agent_module, "enable_dpi_awareness", lambda: True)
    assert agent_module.main(["list-windows", "--json", "--pid", "4321"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert len(payload) == 1
    assert payload[0]["hwnd"] == 123
    assert payload[0]["pid"] == 4321
    assert payload[0]["title"] == "梦幻西游"





