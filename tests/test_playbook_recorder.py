"""Offline unit tests for hybrid playbook engine, smart action recorder, and new perception hooks."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

from PIL import Image, ImageDraw
import pytest

from pc_control.agent import AgentConfig
from pc_control.playbook import PlaybookError, PlaybookRunner, load_playbook, parse_cli_vars, render_value
from pc_control.recorder import (
    ActionRecorder,
    ClickEvent,
    KeyEvent,
    RecordingSession,
    SemanticClickResolver,
    export_playbook_yaml,
)
from pc_control.screen import MonitorInfo, WindowInfo
from pc_control.uia import UIAutomationDetector
from pc_control.vision import TextElement, VLMClient


def _make_runner(
    *,
    ocr: MagicMock | None = None,
    uia: MagicMock | None = None,
    vlm: MagicMock | None = None,
    vlm_factory: object | None = None,
    dry_run: bool = False,
    trace_dir: str | None = None,
    default_vlm_fallback: bool = False,
) -> tuple[PlaybookRunner, MagicMock]:
    controller = MagicMock()
    ocr_mock = ocr or MagicMock()
    if ocr is None:
        ocr_mock.detect.return_value = []
    cfg = AgentConfig(
        dry_run=dry_run,
        use_uia=(uia is not None),
        trace_dir=trace_dir,
        wait_timeout=0.05,
    )
    runner = PlaybookRunner(
        controller=controller,
        ocr=ocr_mock,
        config=cfg,
        uia=uia,
        vlm=vlm,
        vlm_factory=vlm_factory,  # type: ignore[arg-type]
        default_vlm_fallback=default_vlm_fallback,
    )
    return runner, controller


def test_var_rendering_and_cli_parse() -> None:
    cli = parse_cli_vars(["code=00123", "msg=a=b"])
    assert cli == {"code": "00123", "msg": "a=b"}

    with pytest.raises(PlaybookError, match="Invalid --var format"):
        parse_cli_vars(["bad_arg"])

    vars_map = {"count": 3, "name": "报表"}
    assert render_value("${count}", vars_map) == 3
    assert render_value("导出_${name}_${count}", vars_map) == "导出_报表_3"

    with pytest.raises(PlaybookError, match="Undefined playbook variable"):
        render_value("${missing}", vars_map)


def test_click_text_polling_and_fallback_ratio() -> None:
    img = Image.new("RGB", (400, 300), color=(20, 20, 20))
    mon = MonitorInfo(1, 100, 50, 400, 300)
    ocr = MagicMock()
    ocr.detect.side_effect = [
        [],
        [TextElement(1, "提交", 0.98, (40, 20, 100, 50), (70, 35))],
    ]
    runner, controller = _make_runner(ocr=ocr)

    pb = {
        "default_timeout": 1.0,
        "step_delay": 0.0,
        "steps": [
            {"action": "click_text", "query": "提交"},
            {
                "action": "click_text",
                "query": "不存在的按钮",
                "timeout": 0.0,
                "use_fallback_ratio": True,
                "fallback_ratio": [0.5, 0.5],
            },
        ],
    }

    with patch("pc_control.playbook.capture_screen", return_value=(img, mon)):
        # Third detect call for the fallback_ratio step returns empty
        ocr.detect.side_effect = [
            [],
            [TextElement(1, "提交", 0.98, (40, 20, 100, 50), (70, 35))],
            [],
        ]
        history = runner.run(pb)

    assert len(history) == 2
    assert controller.click.call_args_list[0].args == (170, 85)
    # 100 + round(0.5 * 399) = 300, 50 + round(0.5 * 299) = 200
    assert controller.click.call_args_list[1].args == (300, 200)


def test_wait_text_and_vanish_and_wait_template(tmp_path: Path) -> None:
    canvas = Image.new("RGB", (200, 150), color=(10, 20, 30))
    draw = ImageDraw.Draw(canvas)
    draw.rectangle([80, 50, 99, 69], fill=(220, 180, 40))
    draw.line([82, 52, 97, 67], fill=(20, 20, 20), width=2)
    tpl_path = tmp_path / "icon.png"
    canvas.crop((80, 50, 100, 70)).save(tpl_path)

    mon = MonitorInfo(1, 0, 0, 200, 150)
    ocr = MagicMock()
    ocr.detect.side_effect = [
        [],
        [TextElement(1, "加载完成", 0.99, (10, 10, 80, 30), (45, 20))],
        [TextElement(1, "加载中...", 0.99, (10, 10, 80, 30), (45, 20))],
        [],
    ]
    runner, _ = _make_runner(ocr=ocr)
    pb = {
        "step_delay": 0.0,
        "steps": [
            {"action": "wait_text", "query": "加载完成", "timeout": 1.0},
            {"action": "wait_text_vanish", "query": "加载中...", "timeout": 1.0},
            {"action": "wait_template", "template": str(tpl_path), "threshold": 0.9, "timeout": 1.0},
        ],
    }

    with patch("pc_control.playbook.capture_screen", return_value=(canvas, mon)):
        history = runner.run(pb)

    assert len(history) == 3
    assert "wait_template satisfied" in history[-1]


def test_if_text_branch_and_loop_controls() -> None:
    img = Image.new("RGB", (300, 200), color=(0, 0, 0))
    mon = MonitorInfo(1, 0, 0, 300, 200)

    # First check: popup present -> then branch; Loop checks: iter 1 not done, iter 2 done
    ocr = MagicMock()
    ocr.detect.side_effect = [
        [TextElement(1, "系统公告", 0.99, (10, 10, 90, 30), (50, 20))],  # if_text probe
        [TextElement(1, "关闭", 0.99, (100, 10, 140, 30), (120, 20))],  # then click_text
        [],  # loop iter 1 until_text check
        [TextElement(1, "全部完成", 0.99, (10, 50, 90, 70), (50, 60))],  # loop iter 2 until_text check
    ]
    runner, controller = _make_runner(ocr=ocr)

    pb = {
        "step_delay": 0.0,
        "steps": [
            {
                "action": "if_text",
                "query": "系统公告",
                "timeout": 0.0,
                "then": [{"action": "click_text", "query": "关闭", "timeout": 0.0}],
                "else": [{"action": "type_text", "text": "unused"}],
            },
            {
                "action": "loop",
                "repeat": 5,
                "max_iterations": 10,
                "until_text": "全部完成",
                "steps": [{"action": "type_text", "text": "round_${loop_index}"}],
            },
        ],
    }

    with patch("pc_control.playbook.capture_screen", return_value=(img, mon)):
        history = runner.run(pb)

    controller.click.assert_called_once_with(120, 20, clicks=1)
    controller.type_text.assert_called_once_with("round_1", press_enter=False, use_clipboard=False)
    assert any("until_text matched at iter 2" in h for h in history)

    # Pure until loop exceeding max_iterations must fail safely
    ocr_never = MagicMock()
    ocr_never.detect.return_value = []
    runner2, _ = _make_runner(ocr=ocr_never)
    pb_guard = {
        "step_delay": 0.0,
        "steps": [
            {
                "action": "loop",
                "max_iterations": 2,
                "until_text": "永远不出现",
                "steps": [{"action": "wait", "seconds": 0.0}],
            }
        ],
    }
    with patch("pc_control.playbook.capture_screen", return_value=(img, mon)):
        with pytest.raises(PlaybookError, match="max_iterations"):
            runner2.run(pb_guard)


def test_vlm_synergy_lazy_local_extract_and_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PC_CONTROL_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    # 1) Pure local playbook runs cleanly even without any API key
    runner_local, ctrl_local = _make_runner()
    hist_local = runner_local.run(
        {"step_delay": 0.0, "steps": [{"action": "type_text", "text": "offline_ok"}]}
    )
    assert len(hist_local) == 1
    ctrl_local.type_text.assert_called_once()

    # 2) vlm_extract populates dynamic variable, and on_fail=vlm_fallback recovers from timeout
    img = Image.new("RGB", (300, 200), color=(15, 15, 15))
    mon = MonitorInfo(1, 0, 0, 300, 200)
    ocr = MagicMock()
    ocr.detect.side_effect = [
        [],  # vlm_extract perception
        [TextElement(1, "ORD-9527", 0.99, (40, 40, 120, 60), (80, 50))],  # click_text "${order_id}"
        [],  # failing step "确认提交" -> triggers vlm_fallback
    ]
    vlm = MagicMock()
    vlm.extract_text.return_value = "ORD-9527"

    runner, controller = _make_runner(ocr=ocr, vlm=vlm)
    pb = {
        "step_delay": 0.0,
        "steps": [
            {"action": "vlm_extract", "prompt": "提取订单号", "save_as": "order_id"},
            {"action": "click_text", "query": "${order_id}", "timeout": 0.0},
            {"action": "click_text", "query": "确认提交", "timeout": 0.0, "on_fail": "vlm_fallback"},
        ],
    }

    with (
        patch("pc_control.playbook.capture_screen", return_value=(img, mon)),
        patch("pc_control.playbook.AutomationAgent.run_task", return_value=["[Step 1] DONE: dismissed popup and clicked"]) as mock_task,
    ):
        history = runner.run(pb)

    vlm.extract_text.assert_called_once()
    controller.click.assert_called_once_with(80, 50, clicks=1)
    mock_task.assert_called_once()
    assert any("VLM_FALLBACK_OK" in h for h in history)


def test_uia_element_at_point_and_vlm_extract_text() -> None:
    rect = MagicMock()
    rect.left, rect.top, rect.right, rect.bottom = 10, 20, 110, 50

    blank_btn = MagicMock()
    blank_btn.ControlTypeName = "ButtonControl"
    blank_btn.IsOffscreen = False
    blank_btn.IsEnabled = True
    blank_btn.Name = ""
    blank_btn.BoundingRectangle = rect
    blank_btn.GetParentControl.return_value = None

    auto_mock = MagicMock()
    auto_mock.ControlFromPoint.return_value = blank_btn
    detector = UIAutomationDetector()
    el_none, _ = detector._inspect_point(auto_mock, 50, 35, MonitorInfo(1, 0, 0, 400, 300))
    assert el_none is None

    edit_ctrl = MagicMock()
    edit_ctrl.ControlTypeName = "EditControl"
    edit_ctrl.IsOffscreen = False
    edit_ctrl.IsEnabled = True
    edit_ctrl.Name = "搜索框"
    edit_ctrl.BoundingRectangle = rect
    edit_ctrl.GetPropertyValue.return_value = "已输入中文"
    edit_ctrl.GetParentControl.return_value = None
    auto_mock.ControlFromPoint.return_value = edit_ctrl
    auto_mock.PropertyId.ValueValueProperty = 30045
    el_ok, edit_val = detector._inspect_point(auto_mock, 50, 35, MonitorInfo(1, 0, 0, 400, 300))
    assert el_ok is not None and el_ok.text == "已输入中文"
    assert edit_val == "已输入中文"

    fake_resp = MagicMock()
    fake_resp.choices = [MagicMock(message=MagicMock(content='{"value": "INV-888", "reason": "visible"}'))]
    fake_client = MagicMock()
    fake_client.chat.completions.create.return_value = fake_resp
    with patch("pc_control.vision.OpenAI", return_value=fake_client):
        client = VLMClient(api_key="test-key")
        extracted = client.extract_text(Image.new("RGB", (64, 64)), "提取单号")
    assert extracted == "INV-888"


def test_recorder_three_tier_resolution_ime_and_roundtrip_play(tmp_path: Path) -> None:
    snap = Image.new("RGB", (400, 300), color=(30, 35, 45))
    draw = ImageDraw.Draw(snap)
    draw.rectangle([240, 140, 280, 180], fill=(230, 180, 40))
    draw.line([245, 145, 275, 175], fill=(10, 10, 10), width=3)

    mon = MonitorInfo(1, 0, 0, 400, 300)
    win = WindowInfo(101, "测试窗口", 0, 0, 400, 300)

    uia = MagicMock()
    uia.element_at_point.side_effect = [
        (TextElement(1, "用户名输入框", 1.0, (20, 20, 140, 50), (80, 35), control_type="Edit", source="uia"), ""),
        (None, None),  # fall back to OCR
        (None, None),  # fall back to template crop
        (None, None),  # double-click first hit -> template crop
    ]

    ocr = MagicMock()
    ocr.detect.side_effect = [
        [TextElement(1, "OCR按钮", 0.95, (80, 30, 160, 60), (120, 45))],
        [],
        [],
    ]

    edit_reads = iter(["你好世界"])
    resolver = SemanticClickResolver(
        output_dir=tmp_path,
        stem="demo",
        uia=uia,
        ocr=ocr,
        crop_size=40,
    )
    session = RecordingSession(
        resolver=resolver,
        edit_value_reader=lambda _x, _y: next(edit_reads, None),
    )

    # 1) Click EditControl (UIA hit) -> type pinyin keys -> IME commits "你好世界" -> Enter
    session.handle_click(ClickEvent(1.0, 80, 35, "left", snap, mon, win))
    for ch in "nihao":
        session.handle_key(KeyEvent(1.1, ch, True, frozenset()))
    session.handle_key(KeyEvent(1.2, "enter", False, frozenset()))

    # 2) Hotkey Ctrl+S
    session.handle_key(KeyEvent(1.5, "s", False, frozenset({"ctrl"})))

    # 3) Click OCR text (UIA miss -> ROI OCR hit)
    session.handle_click(ClickEvent(2.0, 120, 45, "left", snap, mon, win))

    # 4) Double click icon (UIA miss -> OCR miss -> template crop; second click merges to clicks=2)
    session.handle_click(ClickEvent(3.0, 260, 160, "left", snap, mon, win))
    _, merged = session.handle_click(ClickEvent(3.15, 261, 161, "left", snap, mon, win))
    assert merged is True

    steps = session.finalize()
    assert steps[0]["action"] == "click_text" and steps[0]["query"] == "用户名输入框"
    assert steps[1] == {
        "action": "type_text",
        "text": "你好世界",
        "press_enter": True,
        "window": "测试窗口",
    }
    assert steps[2] == {"action": "hotkey", "keys": ["ctrl", "s"], "window": "测试窗口"}
    assert steps[3]["action"] == "click_text" and steps[3]["query"] == "OCR按钮"
    assert steps[4]["action"] == "click_template" and steps[4]["clicks"] == 2
    assert (tmp_path / steps[4]["template"]).exists()

    yaml_path = export_playbook_yaml(tmp_path / "demo.yaml", steps, window_title="测试窗口")

    # Round-trip: load exported YAML via PlaybookRunner and replay with mocked capture
    play_uia = MagicMock()
    play_uia.detect.return_value = [
        TextElement(1, "用户名输入框", 1.0, (20, 20, 140, 50), (80, 35), source="uia"),
        TextElement(2, "OCR按钮", 1.0, (100, 30, 180, 60), (140, 45), source="uia"),
    ]
    runner, controller = _make_runner(uia=play_uia)
    with patch("pc_control.playbook.capture_window", return_value=(snap, mon, win)):
        history = runner.run(yaml_path)

    assert len(history) == 5
    controller.type_text.assert_called_once_with("你好世界", press_enter=True, use_clipboard=False)
    controller.hotkey.assert_called_once_with("ctrl", "s")
    assert controller.click.call_count == 3


def test_hybrid_playbook_demo_and_until_loop_index_render() -> None:
    demo_path = Path(__file__).resolve().parent.parent / "examples" / "hybrid_playbook_demo.yaml"
    img = Image.new("RGB", (300, 200), color=(20, 20, 20))
    mon = MonitorInfo(1, 0, 0, 300, 200)
    runner, controller = _make_runner(dry_run=True)

    with patch("pc_control.playbook.capture_screen", return_value=(img, mon)):
        history = runner.run(demo_path)

    assert len(history) >= 4
    controller.click.assert_not_called()

    # Also verify `until_text` containing `${loop_index}` renders per iteration without failing upfront
    ocr = MagicMock()
    ocr.detect.side_effect = [
        [],
        [TextElement(1, "round_2", 0.99, (10, 10, 80, 30), (45, 20))],
    ]
    runner2, _ = _make_runner(ocr=ocr)
    pb = {
        "step_delay": 0.0,
        "steps": [
            {
                "action": "loop",
                "repeat": 3,
                "until_text": "round_${loop_index}",
                "steps": [{"action": "wait", "seconds": 0.0}],
            }
        ],
    }
    with patch("pc_control.playbook.capture_screen", return_value=(img, mon)):
        hist2 = runner2.run(pb)
    assert any("until_text matched at iter 2" in h for h in hist2)


def test_action_recorder_window_key_filtering(tmp_path: Path) -> None:
    rec = ActionRecorder(
        tmp_path / "t.yaml",
        window_title="Notepad",
        use_uia=False,
        use_ocr=False,
    )
    k_a = MagicMock()
    k_a.char = "a"
    k_a.name = None

    k_f12 = MagicMock()
    k_f12.char = None
    k_f12.name = "f12"

    with patch(
        "pc_control.recorder.foreground_window_title",
        side_effect=["Windows PowerShell", "新建 - Notepad"],
    ):
        rec._on_key_press(k_a)  # ignored because foreground is PowerShell
        assert rec._queue.empty()

        rec._on_key_press(k_a)  # accepted because foreground matches Notepad
        ev = rec._queue.get_nowait()
        assert isinstance(ev, KeyEvent) and ev.name == "a"

        # F12 stops recording even if foreground is not Notepad
        with patch("pc_control.recorder.foreground_window_title", return_value="Windows PowerShell"):
            rec._on_key_press(k_f12)
        assert rec._stop_event.is_set()


def test_playbook_keyboard_step_auto_focuses_window() -> None:
    runner, controller = _make_runner(dry_run=False)
    win = WindowInfo(555, "新建 文本 - Notepad", 0, 0, 800, 600)
    pb = {
        "window": "Notepad",
        "step_delay": 0.0,
        "steps": [
            {"action": "type_text", "text": "hello"},
            {"action": "hotkey", "keys": ["ctrl", "s"]},
        ],
    }

    with (
        patch("pc_control.playbook.find_windows", return_value=[win]) as mock_find,
        patch("pc_control.playbook.focus_window", return_value=True) as mock_focus,
    ):
        runner.run(pb)

    mock_find.assert_called_once_with("Notepad", visible_only=True)
    mock_focus.assert_called_once_with(555)
    controller.type_text.assert_called_once_with("hello", press_enter=False, use_clipboard=False)
    controller.hotkey.assert_called_once_with("ctrl", "s")


def test_missing_window_polling_skip_abort_and_recovery() -> None:
    img = Image.new("RGB", (300, 200), color=(10, 10, 10))
    mon = MonitorInfo(1, 0, 0, 300, 200)
    win = WindowInfo(99, "运行", 0, 0, 300, 200)

    # 1) on_fail=skip gracefully skips when window never appears
    runner_skip, _ = _make_runner()
    pb_skip = {
        "step_delay": 0.0,
        "steps": [{"action": "click_text", "window": "运行", "query": "关闭", "timeout": 0.0, "on_fail": "skip"}],
    }
    with patch("pc_control.playbook.capture_window", side_effect=LookupError("No visible window matching '运行'")):
        hist_skip = runner_skip.run(pb_skip)
    assert any("SKIP: Window '运行' not found" in h for h in hist_skip)

    # 2) Default on_fail=abort raises PlaybookError instead of unhandled LookupError
    runner_abort, _ = _make_runner()
    pb_abort = {
        "step_delay": 0.0,
        "steps": [{"action": "click_text", "window": "运行", "query": "关闭", "timeout": 0.0}],
    }
    with patch("pc_control.playbook.capture_window", side_effect=LookupError("No visible window matching '运行'")):
        with pytest.raises(PlaybookError, match="Window '运行' not found"):
            runner_abort.run(pb_abort)

    # 3) Window missing on 1st poll, appears on 2nd poll -> succeeds
    ocr = MagicMock()
    ocr.detect.return_value = [TextElement(1, "关闭", 0.99, (20, 20, 60, 40), (40, 30))]
    runner_ok, ctrl_ok = _make_runner(ocr=ocr)
    pb_ok = {
        "step_delay": 0.0,
        "steps": [{"action": "click_text", "window": "运行", "query": "关闭", "timeout": 1.0}],
    }
    with patch(
        "pc_control.playbook.capture_window",
        side_effect=[LookupError("No visible window matching '运行'"), (img, mon, win)],
    ):
        hist_ok = runner_ok.run(pb_ok)
    assert len(hist_ok) == 1
    ctrl_ok.click.assert_called_once_with(40, 30, clicks=1)


def test_multi_window_and_taskbar_recording_ownership(tmp_path: Path) -> None:
    import yaml as _yaml

    snap = Image.new("RGB", (400, 300), color=(20, 20, 20))
    mon = MonitorInfo(1, 0, 0, 400, 300)
    win_run = WindowInfo(10, "运行", 0, 0, 400, 300)
    win_wx = WindowInfo(20, "微信", 0, 0, 400, 300)

    uia = MagicMock()
    uia.element_at_point.side_effect = [
        (TextElement(1, "关闭", 1.0, (10, 10, 50, 30), (30, 20), control_type="Button", source="uia"), None),
        (TextElement(2, "微信 - 1 个运行窗口", 1.0, (10, 250, 120, 290), (65, 270), control_type="Button", source="uia"), None),
        (TextElement(3, "输入消息", 1.0, (50, 200, 200, 240), (125, 220), control_type="Edit", source="uia"), ""),
    ]
    resolver = SemanticClickResolver(output_dir=tmp_path, stem="multi", uia=uia, ocr=MagicMock())
    session = RecordingSession(resolver=resolver)

    # 1) Click inside "运行"
    session.handle_click(ClickEvent(1.0, 30, 20, "left", snap, mon, win_run))
    # 2) Click taskbar (window_info=None)
    session.handle_click(ClickEvent(2.0, 65, 270, "left", snap, mon, None))
    # 3) Click inside "微信" and type '1111' + Alt+Tab
    session.handle_click(ClickEvent(3.0, 125, 220, "left", snap, mon, win_wx))
    for ch in "1111":
        session.handle_key(KeyEvent(3.1, ch, True, frozenset()))
    session.handle_key(KeyEvent(3.2, "tab", False, frozenset({"alt"})))

    steps = session.finalize()
    assert steps[0]["window"] == "运行"
    assert steps[1]["window"] == ""
    assert steps[2]["window"] == "微信"
    assert steps[3] == {"action": "type_text", "text": "1111", "window": "微信"}
    assert steps[4] == {"action": "hotkey", "keys": ["alt", "tab"]}

    out = export_playbook_yaml(tmp_path / "multi.yaml", steps)
    doc = _yaml.safe_load(out.read_text(encoding="utf-8"))
    assert "window" not in doc


def test_solid_blank_area_uses_click_ratio_and_low_texture_template_fallback(tmp_path: Path) -> None:
    solid_img = Image.new("RGB", (400, 300), color=(250, 250, 250))
    mon = MonitorInfo(1, 0, 0, 400, 300)
    win = WindowInfo(10, "微信", 0, 0, 400, 300)

    # Single-char ASCII OCR ('1' badge) must be skipped, and solid white area must not save a PNG
    ocr = MagicMock()
    ocr.detect.return_value = [TextElement(1, "1", 0.99, (190, 140, 210, 160), (200, 150))]
    resolver = SemanticClickResolver(output_dir=tmp_path, stem="wx", use_uia=False, ocr=ocr)
    step, _ = resolver.resolve(
        x=200,
        y=150,
        button="left",
        clicks=1,
        snapshot_img=solid_img,
        snapshot_monitor=mon,
        window_info=win,
        step_num=1,
    )
    assert step["action"] == "click_ratio"
    assert not (tmp_path / "assets").exists()

    # Existing solid-white template PNG with fallback_ratio must click immediately via fallback_ratio
    tpl_path = tmp_path / "blank.png"
    Image.new("RGB", (48, 48), color=(248, 248, 248)).save(tpl_path)
    runner, controller = _make_runner()
    pb = {
        "step_delay": 0.0,
        "steps": [
            {
                "action": "click_template",
                "template": str(tpl_path),
                "window": "微信",
                "fallback_ratio": [0.5, 0.5],
            }
        ],
    }
    with patch("pc_control.playbook.capture_window", return_value=(solid_img, mon, win)):
        history = runner.run(pb)

    assert "low-texture fallback_ratio" in history[0]
    controller.click.assert_called_once_with(200, 150, clicks=1)


def test_transient_shell_flyout_skipped_on_play_and_ignored_on_record(tmp_path: Path) -> None:
    img = Image.new("RGB", (400, 300), color=(20, 20, 20))
    mon = MonitorInfo(1, 0, 0, 400, 300)
    win_chrome = WindowInfo(202, "开发环境商家后台 - Google Chrome", 0, 0, 400, 300)

    ocr = MagicMock()
    ocr.detect.return_value = [
        TextElement(1, "一轻商业零售平台", 0.99, (20, 40, 140, 70), (80, 55)),
    ]
    runner, controller = _make_runner(ocr=ocr)
    pb = {
        "step_delay": 0.0,
        "steps": [
            {
                "action": "click_text",
                "query": "一轻商业零售平台",
                "window": "TaskbarExtendedUIFlyout",
                "timeout": 3.0,
            },
            {
                "action": "click_text",
                "query": "一轻商业零售平台",
                "window": "开发环境商家后台 - Google Chrome",
                "timeout": 1.0,
            },
        ],
    }

    with (
        patch("pc_control.playbook.find_windows", return_value=[]),
        patch("pc_control.playbook.capture_window", return_value=(img, mon, win_chrome)),
    ):
        history = runner.run(pb)

    assert len(history) == 2
    assert "SKIP: transient shell flyout 'TaskbarExtendedUIFlyout'" in history[0]
    controller.click.assert_called_once_with(80, 55, clicks=1)

    rec = ActionRecorder(tmp_path / "rec.yaml", use_uia=False, use_ocr=False)
    btn = MagicMock()
    btn.name = "left"
    with patch("pc_control.recorder.transient_shell_at_point", return_value="TaskbarExtendedUIFlyout"):
        rec._on_click(120, 900, btn, True)
    assert rec._queue.empty()


def test_icon_font_pua_whitespace_matching_and_hint_ratio_disambiguation(tmp_path: Path) -> None:
    from pc_control.vision import find_text_matches

    els = [
        TextElement(1, "订单查询", 0.99, (10, 10, 90, 40), (50, 25)),
        TextElement(2, "查询", 0.98, (200, 90, 260, 120), (230, 105)),
        TextElement(3, "查询", 0.98, (300, 200, 360, 230), (330, 215)),
        TextElement(4, "销售业绩统计", 0.99, (40, 150, 180, 180), (110, 165)),
        TextElement(5, "本年", 0.99, (20, 100, 80, 130), (50, 115)),
    ]

    q_matches = find_text_matches(els, "\ue778 查询")
    assert q_matches[0].text == "查询"
    assert find_text_matches(els, "销售业绩统计 |")[0].text == "销售业绩统计"
    assert find_text_matches(els, "本 年")[0].text == "本年"

    # When two identical "查询" buttons exist, fallback_ratio disambiguates the closer one
    img = Image.new("RGB", (400, 300), color=(20, 20, 20))
    mon = MonitorInfo(1, 0, 0, 400, 300)
    win = WindowInfo(303, "开发环境商家后台 - Google Chrome", 0, 0, 400, 300)
    ocr = MagicMock()
    ocr.detect.return_value = els
    runner, controller = _make_runner(ocr=ocr)
    pb = {
        "step_delay": 0.0,
        "steps": [
            {
                "action": "click_text",
                "query": "\ue778 查询",
                "window": "开发环境商家后台 - Google Chrome",
                "fallback_ratio": [0.82, 0.72],
            }
        ],
    }
    with patch("pc_control.playbook.capture_window", return_value=(img, mon, win)):
        runner.run(pb)
    controller.click.assert_called_once_with(330, 215, clicks=1)

    # Recorder strips PUA glyph from UIA label, falls back on pure PUA glyph, and updates KeyEvent window
    uia = MagicMock()
    uia.element_at_point.side_effect = [
        (TextElement(1, "\ue778 查询", 1.0, (10, 10, 60, 30), (35, 20), source="uia"), None),
        (TextElement(2, "\ue778", 1.0, (10, 10, 30, 30), (20, 20), source="uia"), None),
    ]
    resolver = SemanticClickResolver(output_dir=tmp_path, stem="pua", uia=uia, use_ocr=False)
    session = RecordingSession(resolver=resolver)
    session.handle_click(ClickEvent(1.0, 35, 20, "left", img, mon, win))
    session.handle_click(ClickEvent(2.0, 20, 20, "left", img, mon, win))
    session.handle_key(KeyEvent(3.0, "backspace", False, frozenset(), window_title="Windows PowerShell 5.1"))
    steps = session.finalize()
    assert steps[0]["query"] == "查询"
    assert steps[1]["action"] == "click_ratio"
    assert steps[2] == {"action": "hotkey", "keys": ["backspace"], "window": "Windows PowerShell 5.1"}


def test_dynamic_window_title_app_fallback_and_auto_tab_switch() -> None:
    from pc_control.screen import rank_app_fallback_windows, split_dynamic_window_title

    assert split_dynamic_window_title("开发环境商家后台 - Google Chrome") == (
        "开发环境商家后台",
        "Google Chrome",
    )
    assert split_dynamic_window_title("pc-control - 文件资源管理器 [ main ↓0 ↑0 ]") == (
        "pc-control",
        "文件资源管理器",
    )
    assert split_dynamic_window_title("微信") is None

    win_other = WindowInfo(101, "运营后台 - Google Chrome", 0, 0, 800, 600)
    win_exact = WindowInfo(102, "开发环境商家后台 - Google Chrome", 0, 0, 800, 600)
    ranked = rank_app_fallback_windows([win_other, win_exact], "开发环境商家后台", "Google Chrome")
    assert [w.hwnd for w in ranked] == [102, 101]

    img = Image.new("RGB", (800, 600), color=(20, 20, 20))
    mon = MonitorInfo(1, 0, 0, 800, 600)
    uia = MagicMock()
    uia.detect.side_effect = [
        # _capture tab discovery inside "运营后台 - Google Chrome"
        [
            TextElement(1, "运营后台", 1.0, (20, 5, 120, 35), (70, 20), control_type="TabItem", source="uia"),
            TextElement(2, "开发环境商家后台", 1.0, (130, 5, 270, 35), (200, 20), control_type="TabItem", source="uia"),
        ],
        # Step 1 deep UIA perception after tab switch
        [TextElement(1, "一轻商业零售平台", 1.0, (40, 120, 200, 160), (120, 140), control_type="Text", source="uia")],
        # Step 2 deep UIA perception (must NOT re-check tabs)
        [TextElement(1, "查询", 1.0, (300, 200, 360, 230), (330, 215), control_type="Button", source="uia")],
    ]
    runner, controller = _make_runner(uia=uia)
    pb = {
        "step_delay": 0.0,
        "steps": [
            {"action": "click_text", "query": "一轻商业零售平台", "window": "开发环境商家后台 - Google Chrome"},
            {"action": "click_text", "query": "查询", "window": "开发环境商家后台 - Google Chrome"},
        ],
    }
    with patch("pc_control.playbook.capture_window", return_value=(img, mon, win_other)):
        history = runner.run(pb)

    assert len(history) == 2
    assert controller.click.call_args_list[0].args == (200, 20)  # switched tab
    assert controller.click.call_args_list[1].args == (120, 140)  # clicked Step 1 target
    assert controller.click.call_args_list[2].args == (330, 215)  # clicked Step 2 target
    assert uia.detect.call_count == 3


def test_missing_window_error_includes_open_windows_hint() -> None:
    runner, _ = _make_runner()
    pb = {
        "step_delay": 0.0,
        "steps": [
            {
                "action": "click_text",
                "window": "开发环境商家后台 - Google Chrome",
                "query": "一轻商业零售平台",
                "timeout": 0.0,
            }
        ],
    }
    open_wins = [WindowInfo(1, "Windows PowerShell 5.1", 0, 0, 800, 600), WindowInfo(2, "微信", 0, 0, 800, 600)]
    with (
        patch("pc_control.playbook.capture_window", side_effect=LookupError("No visible window matching '开发环境商家后台 - Google Chrome'")),
        patch("pc_control.playbook.find_windows", return_value=open_wins),
    ):
        with pytest.raises(PlaybookError, match="Window '开发环境商家后台 - Google Chrome' not found.*open windows: 'Windows PowerShell 5.1'"):
            runner.run(pb)


def test_export_and_load_playbook_utf8_bom_compatibility(tmp_path: Path) -> None:
    out = export_playbook_yaml(
        tmp_path / "bom_flow.yaml",
        [
            {
                "action": "click_text",
                "query": "销售业绩统计",
                "window": "一轻商业零售平台 - Google Chrome",
            }
        ],
        window_title="一轻商业零售平台 - Google Chrome",
    )
    assert out.read_bytes().startswith(b"\xef\xbb\xbf")

    loaded = load_playbook(out)
    assert loaded["window"] == "一轻商业零售平台 - Google Chrome"
    assert loaded["steps"][0]["query"] == "销售业绩统计"

    json_path = tmp_path / "bom_flow.json"
    json_path.write_text(
        '{"name": "中文JSON", "steps": [{"action": "wait", "seconds": 0.1}]}',
        encoding="utf-8-sig",
    )
    loaded_json = load_playbook(json_path)
    assert loaded_json["name"] == "中文JSON"


def test_recorder_key_ignored_on_excluded_window(tmp_path: Path) -> None:
    """Keys typed into an `ignore_window_titles` window must be dropped (BUG-05)."""
    rec = ActionRecorder(
        tmp_path / "keys.yaml",
        use_uia=False,
        use_ocr=False,
        ignore_window_titles=["cmd.exe"],
    )
    k_a = MagicMock()
    k_a.char = "a"
    k_a.name = None

    with patch("pc_control.recorder.foreground_window_title", return_value="C:\\Windows\\cmd.exe"):
        rec._on_key_press(k_a)
    assert rec._queue.empty()

    # A foreground that is not excluded still records normally.
    with patch("pc_control.recorder.foreground_window_title", return_value="记事本"):
        rec._on_key_press(k_a)
    ev = rec._queue.get_nowait()
    assert isinstance(ev, KeyEvent) and ev.name == "a"


@pytest.mark.parametrize(
    "step",
    [
        {"action": "click_ratio", "ratio": [0.5, 0.5], "window": "运行", "on_fail": "skip"},
        {
            "action": "drag_ratio",
            "start_ratio": [0.5, 0.5],
            "end_ratio": [0.5, 0.2],
            "window": "运行",
            "on_fail": "skip",
        },
        {"action": "scroll", "amount": -300, "ratio": [0.5, 0.5], "window": "运行", "on_fail": "skip"},
        {"action": "vlm_extract", "prompt": "品名", "save_as": "name", "window": "运行", "on_fail": "skip"},
    ],
    ids=["click_ratio", "drag_ratio", "scroll", "vlm_extract"],
)
def test_ratio_and_extract_steps_skip_when_window_missing(step: dict) -> None:
    """Ratio/scroll/vlm_extract steps must convert a missing window into on_fail: skip (BUG-06)."""
    runner, controller = _make_runner()
    pb = {"step_delay": 0.0, "steps": [step]}
    with patch(
        "pc_control.playbook.capture_window",
        side_effect=LookupError("No visible window matching '运行'"),
    ):
        history = runner.run(pb)
    assert any("SKIP: Window '运行' not found" in h for h in history)
    controller.click.assert_not_called()
    controller.drag.assert_not_called()
    controller.scroll.assert_not_called()


def test_click_template_low_texture_releases_file_handle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The low-texture probe must open the template through a context manager (BUG-06)."""
    tpl_path = tmp_path / "blank.png"
    Image.new("RGB", (48, 48), color=(248, 248, 248)).save(tpl_path)

    closed: list[int] = []
    real_open = Image.open

    class _CtxImage:
        """Context-manager-only wrapper: fails unless `Image.open` is used with `with`."""

        def __init__(self, fp: object) -> None:
            self._img = real_open(fp)  # type: ignore[arg-type]

        def __enter__(self) -> Image.Image:
            return self._img

        def __exit__(self, *exc: object) -> bool:
            closed.append(1)
            self._img.close()
            return False

    monkeypatch.setattr(Image, "open", lambda fp: _CtxImage(fp))

    solid_img = Image.new("RGB", (400, 300), color=(250, 250, 250))
    mon = MonitorInfo(1, 0, 0, 400, 300)
    win = WindowInfo(10, "微信", 0, 0, 400, 300)
    runner, controller = _make_runner()
    pb = {
        "step_delay": 0.0,
        "steps": [
            {
                "action": "click_template",
                "template": str(tpl_path),
                "window": "微信",
                "fallback_ratio": [0.5, 0.5],
            }
        ],
    }
    with patch("pc_control.playbook.capture_window", return_value=(solid_img, mon, win)):
        history = runner.run(pb)

    assert "low-texture fallback_ratio" in history[0]
    assert closed == [1]
    controller.click.assert_called_once_with(200, 150, clicks=1)
