"""Phase 3A offline unit tests: SkillCache management/export, calibrator core, CLI wiring.

All tests are fully offline: no real GUI windows, no real keyboard/mouse input, and no
network requests. GUI-dependent modules are imported lazily by design.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
from PIL import Image
import pytest
import yaml

from pc_control.calibrator import (
    CanvasViewport,
    build_config_snippets,
    compute_hsv_bounds,
    fit_canvas_viewport,
    launch_calibrator,
    pixel_box_to_normalized_roi,
    save_template_crop,
    validate_calibrator_args,
)
from pc_control.screen import MonitorInfo
from pc_control.skill_cache import (
    SkillCache,
    SkillRecord,
    _skill_action_to_playbook_step,
)
from pc_control.vision import TextElement

_MONITOR = MonitorInfo(index=-1, left=0, top=0, width=200, height=100)
_ELEMENTS = [
    TextElement(1, "确定", 0.99, (10, 10, 50, 30), (30, 20)),
    TextElement(2, "取消", 0.95, (60, 10, 120, 30), (90, 20)),
]


def _record(cache: SkillCache, task: str, decision: dict, phash: int = 0, role: str = "DEFAULT") -> int:
    return cache.record(task, phash, _ELEMENTS, decision, _MONITOR, window_role=role)


# --------------------------------------------------------------------------- #
# T13 - SkillCache list_skills / stats / prune / export_to_playbook
# --------------------------------------------------------------------------- #
def test_list_skills_filters_by_task_role_and_eviction(tmp_path: Path) -> None:
    with SkillCache(tmp_path / "s.db") as cache:
        _record(cache, "Open Dialog", {"action": "click_element", "element_id": 1}, phash=0)
        _record(cache, "Open Dialog", {"action": "hotkey", "keys": ["ctrl", "s"]}, phash=0, role="EDITOR")
        evicted_id = _record(cache, "Other Task", {"action": "click", "nx": 500, "ny": 250}, phash=0)

        all_active = cache.list_skills()
        assert len(all_active) == 3

        by_task = cache.list_skills(task="Open Dialog")
        assert {r.task_signature for r in by_task} == {"open dialog"}

        by_role = cache.list_skills(task="Open Dialog", window_role="EDITOR")
        assert len(by_role) == 1
        assert by_role[0].action_json["action"] == "hotkey"

        for _ in range(3):
            cache.mark_failure(evicted_id)

        assert len(cache.list_skills()) == 2
        assert len(cache.list_skills(include_evicted=True)) == 3
        assert all(r.skill_id != evicted_id for r in cache.list_skills())


def test_stats_counts_active_evicted_hits_and_failures(tmp_path: Path) -> None:
    with SkillCache(tmp_path / "s.db") as cache:
        hit_id = _record(cache, "Task A", {"action": "type_text", "text": "hi"}, phash=0)
        evict_id = _record(cache, "Task A", {"action": "hotkey", "keys": ["enter"]}, phash=0)

        cache.mark_hit(hit_id)
        cache.mark_hit(hit_id)
        cache.mark_failure(evict_id)
        cache.mark_failure(evict_id)
        cache.mark_failure(evict_id)

        stats = cache.stats()
        assert stats["total"] == 2
        assert stats["active"] == 1
        assert stats["evicted"] == 1
        assert stats["total_hits"] == 2
        assert stats["total_failures"] == 3
        assert stats["tasks"] == {"task a": 2}


def test_prune_dry_run_then_real_delete(tmp_path: Path) -> None:
    with SkillCache(tmp_path / "s.db") as cache:
        keep_id = _record(cache, "Task A", {"action": "type_text", "text": "x"}, phash=0)
        drop_id = _record(cache, "Task A", {"action": "hotkey", "keys": ["esc"]}, phash=0)
        for _ in range(3):
            cache.mark_failure(drop_id)

        preview = cache.prune(dry_run=True)
        assert preview == [drop_id]
        # Dry run must not remove anything.
        assert {r.skill_id for r in cache.list_skills(include_evicted=True)} == {keep_id, drop_id}

        removed = cache.prune(dry_run=False)
        assert removed == [drop_id]
        assert {r.skill_id for r in cache.list_skills(include_evicted=True)} == {keep_id}
        assert cache.prune() == []


def test_skill_action_to_playbook_step_click_element_prefers_anchor_text() -> None:
    record = SkillRecord(
        skill_id=1,
        task_signature="t",
        window_role="DEFAULT",
        phash=0,
        anchor_texts=("确定",),
        action_json={"action": "click_element", "anchor_text": "确定", "nx": 151, "ny": 202},
    )
    step = _skill_action_to_playbook_step(record)
    assert step == {
        "action": "click_text",
        "query": "确定",
        "fallback_ratio": [0.151, 0.202],
        "use_fallback_ratio": True,
    }


def test_skill_action_to_playbook_step_click_element_without_anchor_uses_ratio() -> None:
    record = SkillRecord(
        skill_id=1,
        task_signature="t",
        window_role="DEFAULT",
        phash=0,
        anchor_texts=(),
        action_json={"action": "click_element", "nx": 250, "ny": 500},
    )
    assert _skill_action_to_playbook_step(record) == {"action": "click_ratio", "ratio": [0.25, 0.5]}


def test_skill_action_to_playbook_step_supported_actions() -> None:
    def _rec(action_json: dict) -> SkillRecord:
        return SkillRecord(1, "t", "DEFAULT", 0, (), action_json)

    assert _skill_action_to_playbook_step(_rec({"action": "click", "nx": 500, "ny": 250})) == {
        "action": "click_ratio",
        "ratio": [0.5, 0.25],
    }
    assert _skill_action_to_playbook_step(
        _rec({"action": "drag", "start_nx": 100, "start_ny": 100, "end_nx": 900, "end_ny": 20})
    ) == {"action": "drag_ratio", "start_ratio": [0.1, 0.1], "end_ratio": [0.9, 0.02]}
    assert _skill_action_to_playbook_step(
        _rec({"action": "type_text", "text": "hello", "press_enter": True})
    ) == {"action": "type_text", "text": "hello", "press_enter": True}
    assert _skill_action_to_playbook_step(_rec({"action": "hotkey", "keys": ["ctrl", "c"]})) == {
        "action": "hotkey",
        "keys": ["ctrl", "c"],
    }
    assert _skill_action_to_playbook_step(_rec({"action": "scroll", "nx": 500, "ny": 500, "amount": -300})) == {
        "action": "scroll",
        "amount": -300,
        "ratio": [0.5, 0.5],
    }


def test_skill_action_to_playbook_step_unsupported_returns_none() -> None:
    assert _skill_action_to_playbook_step(SkillRecord(1, "t", "DEFAULT", 0, (), {"action": "unknown"})) is None
    assert _skill_action_to_playbook_step(SkillRecord(1, "t", "DEFAULT", 0, (), {"action": "hotkey", "keys": []})) is None
    assert _skill_action_to_playbook_step(
        SkillRecord(1, "t", "DEFAULT", 0, (), {"action": "click_element"})
    ) is None


def test_export_to_playbook_yaml_is_loadable(tmp_path: Path) -> None:
    from pc_control.playbook import load_playbook

    with SkillCache(tmp_path / "s.db") as cache:
        click_id = _record(cache, "Login Flow", {"action": "click_element", "element_id": 1}, phash=0)
        type_id = _record(cache, "Login Flow", {"action": "type_text", "text": "admin", "press_enter": True}, phash=0)
        cache.mark_hit(click_id)
        cache.mark_hit(type_id)

        out_path, steps = cache.export_to_playbook(
            "Login Flow",
            tmp_path / "out" / "login.yaml",
            window_title="登录窗口",
        )

    assert out_path.exists()
    assert out_path.read_bytes().startswith(b"\xef\xbb\xbf")  # utf-8-sig BOM
    assert steps[0]["action"] == "click_text"
    assert steps[0]["query"] == "确定"
    assert steps[0]["use_fallback_ratio"] is True
    assert steps[1] == {"action": "type_text", "text": "admin", "press_enter": True}

    doc = load_playbook(out_path)
    assert doc["window"] == "登录窗口"
    assert doc["name"] == "login"
    assert isinstance(doc["steps"], list) and len(doc["steps"]) == 2
    assert doc["steps"][0]["action"] == "click_text"


def test_export_to_playbook_raises_when_no_qualifying_steps(tmp_path: Path) -> None:
    with SkillCache(tmp_path / "s.db") as cache:
        _record(cache, "Login Flow", {"action": "click_element", "element_id": 1}, phash=0)
        with pytest.raises(ValueError):
            cache.export_to_playbook("Login Flow", tmp_path / "empty.yaml")

        with pytest.raises(ValueError):
            cache.export_to_playbook("Unknown Task", tmp_path / "empty.yaml")


# --------------------------------------------------------------------------- #
# T14 - calibrator pure-algorithm core
# --------------------------------------------------------------------------- #
def _solid_image(size: tuple[int, int] = (80, 60), color: tuple[int, int, int] = (30, 40, 220)) -> Image.Image:
    return Image.new("RGB", size, color)


def _noisy_blue_image(width: int = 80, height: int = 60, seed: int = 0) -> Image.Image:
    rng = np.random.default_rng(seed)
    base = np.zeros((height, width, 3), dtype=np.float32)
    base[..., 0], base[..., 1], base[..., 2] = 30.0, 40.0, 220.0
    noisy = np.clip(base + rng.normal(0.0, 8.0, base.shape), 0, 255).astype(np.uint8)
    return Image.fromarray(noisy, mode="RGB")


def test_pixel_box_to_normalized_roi_reversed_and_clamped() -> None:
    roi = pixel_box_to_normalized_roi((150, 200, -10, 20), (100, 100))
    assert roi == (0.0, 0.2, 1.0, 1.0)
    assert all(0.0 <= v <= 1.0 for v in roi)

    # Fully out-of-bounds box collapses to a zero-area error after clamping.
    with pytest.raises(ValueError):
        pixel_box_to_normalized_roi((300, 300, 400, 400), (100, 100))


def test_pixel_box_to_normalized_roi_zero_area_raises() -> None:
    with pytest.raises(ValueError):
        pixel_box_to_normalized_roi((30, 30, 30, 60), (100, 100))
    with pytest.raises(ValueError):
        pixel_box_to_normalized_roi((0, 0, 0, 0), (100, 100))
    with pytest.raises(ValueError):
        pixel_box_to_normalized_roi((10, 10, 20, 20), (0, 0))


def test_compute_hsv_bounds_solid_and_noisy_blocks() -> None:
    solid = compute_hsv_bounds(_solid_image(), (0, 0, 80, 60))
    assert solid.lower[0] <= solid.upper[0]
    assert solid.lower[1] <= solid.upper[1]
    assert solid.lower[2] <= solid.upper[2]
    assert solid.sample_ratio >= 0.85

    noisy = compute_hsv_bounds(_noisy_blue_image(), (0, 0, 80, 60))
    assert noisy.sample_ratio >= 0.85


def test_compute_hsv_bounds_zero_area_raises() -> None:
    with pytest.raises(ValueError):
        compute_hsv_bounds(_solid_image(), (10, 10, 10, 40))


def test_save_template_crop_low_texture_and_no_handle_leak(tmp_path: Path) -> None:
    solid = save_template_crop(_solid_image(), (0, 0, 40, 30), tmp_path / "tpl" / "solid.png")
    assert solid.path.exists()
    assert solid.size == (40, 30)
    assert solid.roi == (0.0, 0.0, 0.5, 0.5)
    assert solid.low_texture is True

    noisy = save_template_crop(_noisy_blue_image(), (0, 0, 40, 30), tmp_path / "tpl" / "noisy.png")
    assert noisy.low_texture is False

    # No leaked file handle -> the PNG can be deleted immediately (Windows semantics).
    noisy.path.unlink()
    assert not noisy.path.exists()


def test_save_template_crop_zero_area_raises(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        save_template_crop(_solid_image(), (10, 10, 10, 40), tmp_path / "x.png")


def test_build_config_snippets_are_parseable() -> None:
    img = _noisy_blue_image()
    roi = pixel_box_to_normalized_roi((0, 0, 80, 60), img.size)
    bounds = compute_hsv_bounds(img, (0, 0, 80, 60))

    snippets = build_config_snippets(
        roi,
        hsv_bounds=bounds,
        template_path="assets/tpl.png",
        world_size=(800, 600),
    )
    assert set(snippets) == {"roi", "if_hsv", "if_template", "world_size"}

    parsed = {name: yaml.safe_load(text) for name, text in snippets.items()}
    assert parsed["roi"]["roi"] == list(roi)
    assert parsed["if_hsv"]["if_hsv"]["lower"] == list(bounds.lower)
    assert parsed["if_hsv"]["if_hsv"]["upper"] == list(bounds.upper)
    assert parsed["if_template"]["if_template"] == "assets/tpl.png"
    assert parsed["world_size"]["world_size"] == [800, 600]

    # Optional snippets are omitted when their inputs are absent.
    assert set(build_config_snippets(roi)) == {"roi"}


def test_calibrator_top_level_import_is_gui_free() -> None:
    import pc_control.calibrator as calibrator

    assert hasattr(calibrator, "pixel_box_to_normalized_roi")
    assert "tkinter" not in calibrator.__dict__
    assert "ImageTk" not in calibrator.__dict__


def test_calibrator_module_source_has_no_toplevel_gui_import() -> None:
    import inspect

    import pc_control.calibrator as calibrator

    source = inspect.getsource(calibrator)
    assert "\nimport tkinter" not in source
    assert "\nfrom tkinter" not in source
    assert "\nimport PIL.ImageTk" not in source


# --------------------------------------------------------------------------- #
# T15 - calibrator canvas scaling + launch argument validation
# --------------------------------------------------------------------------- #
def test_fit_canvas_viewport_scales_and_centers() -> None:
    vp = fit_canvas_viewport((200, 100), (400, 400))
    assert vp.scale == pytest.approx(2.0)
    assert vp.offset_x == pytest.approx(0.0)
    assert vp.offset_y == pytest.approx(100.0)

    # Padding shrinks the available area and keeps the image centered.
    padded = fit_canvas_viewport((200, 100), (204, 204), padding=2.0)
    assert padded.scale == pytest.approx(1.0)
    assert padded.offset_x == pytest.approx(2.0)
    assert padded.offset_y == pytest.approx(52.0)


def test_canvas_viewport_round_trips_image_and_canvas_coords() -> None:
    vp = fit_canvas_viewport((200, 100), (400, 400))
    for point in [(0.0, 0.0), (50.0, 25.0), (200.0, 100.0)]:
        canvas_pt = vp.image_to_canvas(*point)
        back = vp.canvas_to_image(*canvas_pt)
        assert back[0] == pytest.approx(point[0])
        assert back[1] == pytest.approx(point[1])


def test_canvas_viewport_and_fit_reject_invalid_inputs() -> None:
    with pytest.raises(ValueError):
        fit_canvas_viewport((0, 100), (400, 400))
    with pytest.raises(ValueError):
        fit_canvas_viewport((200, 100), (0, 0))

    with pytest.raises(ValueError):
        CanvasViewport(scale=0.0, offset_x=0.0, offset_y=0.0).canvas_to_image(10.0, 10.0)


def test_validate_calibrator_args_accepts_valid_and_rejects_bad(tmp_path: Path) -> None:
    # Valid combinations do not raise.
    validate_calibrator_args()
    validate_calibrator_args(monitor_index=0)
    valid_image = tmp_path / "ok.png"
    Image.new("RGB", (10, 10), (0, 0, 0)).save(valid_image)
    validate_calibrator_args(image_path=valid_image, window_title="Notepad")

    with pytest.raises(FileNotFoundError):
        validate_calibrator_args(image_path=tmp_path / "missing.png")
    with pytest.raises(ValueError):
        validate_calibrator_args(image_path=tmp_path)  # a directory, not a file
    with pytest.raises(ValueError):
        validate_calibrator_args(window_title="   ")
    with pytest.raises(TypeError):
        validate_calibrator_args(monitor_index="1")
    with pytest.raises(ValueError):
        validate_calibrator_args(monitor_index=-1)


def test_launch_calibrator_validates_before_opening_gui(tmp_path: Path) -> None:
    # Invalid arguments must raise before tkinter is imported / a window is created,
    # which keeps this test fully headless.
    with pytest.raises(FileNotFoundError):
        launch_calibrator(image_path=tmp_path / "does-not-exist.png")
    with pytest.raises(ValueError):
        launch_calibrator(monitor_index=-5)


# --------------------------------------------------------------------------- #
# T16 - CLI subcommands (skills inspect/prune/export, calibrate)
# --------------------------------------------------------------------------- #
def _seed_cli_cache(db_path: Path) -> None:
    with SkillCache(db_path) as cache:
        click_id = _record(cache, "Login Flow", {"action": "click_element", "element_id": 1}, phash=0)
        type_id = _record(cache, "Login Flow", {"action": "type_text", "text": "admin", "press_enter": True}, phash=0)
        drop_id = _record(cache, "Login Flow", {"action": "hotkey", "keys": ["esc"]}, phash=0)
        cache.mark_hit(click_id)
        cache.mark_hit(type_id)
        for _ in range(3):
            cache.mark_failure(drop_id)


def test_cli_skills_inspect_reports_stats_as_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from pc_control.agent import main

    db = tmp_path / "skills.db"
    _seed_cli_cache(db)

    assert main(["skills", "inspect", "--cache", str(db), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["stats"]["total"] == 3
    assert payload["stats"]["active"] == 2
    assert payload["stats"]["evicted"] == 1
    assert len(payload["skills"]) == 2  # evicted row hidden by default


def test_cli_skills_inspect_missing_cache_returns_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from pc_control.agent import main

    rc = main(["skills", "inspect", "--cache", str(tmp_path / "missing.db")])
    assert rc == 2
    assert "not found" in capsys.readouterr().err.lower()


def test_cli_skills_prune_dry_run_then_delete(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from pc_control.agent import main

    db = tmp_path / "skills.db"
    _seed_cli_cache(db)

    assert main(["skills", "prune", "--cache", str(db), "--dry-run", "--json"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["dry_run"] is True
    assert len(preview["removed"]) == 1
    with SkillCache(db) as cache:
        assert len(cache.list_skills(include_evicted=True)) == 3

    assert main(["skills", "prune", "--cache", str(db), "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["dry_run"] is False
    assert len(result["removed"]) == 1
    with SkillCache(db) as cache:
        assert len(cache.list_skills(include_evicted=True)) == 2


def test_cli_skills_export_writes_loadable_playbook(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from pc_control.agent import main
    from pc_control.playbook import load_playbook

    db = tmp_path / "skills.db"
    _seed_cli_cache(db)
    out = tmp_path / "out" / "login.yaml"

    rc = main(["skills", "export", "--cache", str(db), "Login Flow", str(out), "--window", "登录窗口"])
    assert rc == 0
    assert out.exists()
    doc = load_playbook(out)
    assert doc["window"] == "登录窗口"
    assert doc["name"] == "login"
    assert len(doc["steps"]) == 2


def test_cli_skills_export_without_qualifying_steps_returns_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from pc_control.agent import main

    db = tmp_path / "skills.db"
    with SkillCache(db) as cache:
        _record(cache, "Login Flow", {"action": "click_element", "element_id": 1}, phash=0)

    rc = main(["skills", "export", "--cache", str(db), "Login Flow", str(tmp_path / "empty.yaml")])
    assert rc == 2
    assert "export error" in capsys.readouterr().err.lower()


def test_cli_calibrate_help_and_argument_validation(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from pc_control.agent import main

    with pytest.raises(SystemExit) as help_exit:
        main(["calibrate", "--help"])
    assert help_exit.value.code == 0

    # A missing image is rejected before any GUI window is created (exit code 2).
    rc = main(["calibrate", "--image", str(tmp_path / "missing.png")])
    assert rc == 2
    assert "calibrate error" in capsys.readouterr().err.lower()


def test_cli_skills_help_exits_cleanly() -> None:
    from pc_control.agent import main

    with pytest.raises(SystemExit) as skills_help:
        main(["skills", "--help"])
    assert skills_help.value.code == 0


# --------------------------------------------------------------------------- #
# Follow-up fixes: click button/clicks preservation + calibrate launch errors
# --------------------------------------------------------------------------- #
def _make_record(action_json: dict) -> SkillRecord:
    return SkillRecord(
        skill_id=1,
        task_signature="login flow",
        window_role="DEFAULT",
        phash=0,
        anchor_texts=(),
        action_json=action_json,
        hit_count=1,
        fail_count=0,
    )


def test_skill_action_preserves_right_button_and_double_click_for_click_element() -> None:
    record = _make_record(
        {
            "action": "click_element",
            "anchor_text": "确定",
            "nx": 100,
            "ny": 200,
            "button": "right",
            "clicks": 2,
        }
    )
    step = _skill_action_to_playbook_step(record)
    assert step is not None
    assert step["action"] == "click_text"
    assert step["query"] == "确定"
    assert step["button"] == "right"
    assert step["clicks"] == 2


def test_skill_action_preserves_button_and_clicks_for_click_and_omits_left_default() -> None:
    middle = _skill_action_to_playbook_step(
        _make_record({"action": "click", "nx": 500, "ny": 250, "button": "middle", "clicks": 3})
    )
    assert middle == {"action": "click_ratio", "ratio": [0.5, 0.25], "button": "middle", "clicks": 3}

    # A plain left single click must not emit redundant button/clicks keys.
    plain = _skill_action_to_playbook_step(_make_record({"action": "click", "nx": 500, "ny": 250}))
    assert plain == {"action": "click_ratio", "ratio": [0.5, 0.25]}

    left = _skill_action_to_playbook_step(
        _make_record({"action": "click", "nx": 500, "ny": 250, "button": "left", "clicks": 1})
    )
    assert "button" not in left and "clicks" not in left


def test_export_to_playbook_keeps_button_and_clicks(tmp_path: Path) -> None:
    from pc_control.playbook import load_playbook

    with SkillCache(tmp_path / "s.db") as cache:
        click_id = _record(
            cache,
            "Login Flow",
            {"action": "click_element", "element_id": 1, "button": "right", "clicks": 2},
            phash=0,
        )
        cache.mark_hit(click_id)
        out_path, steps = cache.export_to_playbook("Login Flow", tmp_path / "login.yaml")

    assert len(steps) == 1
    assert steps[0]["button"] == "right"
    assert steps[0]["clicks"] == 2

    reloaded = load_playbook(out_path)
    assert reloaded["steps"][0]["button"] == "right"
    assert reloaded["steps"][0]["clicks"] == 2


def test_cli_calibrate_launch_lookup_error_returns_2(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import pc_control.calibrator as calibrator
    from pc_control.agent import main

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise LookupError("window not found")

    monkeypatch.setattr(calibrator, "launch_calibrator", _boom)

    rc = main(["calibrate", "--window", "不存在"])
    assert rc == 2
    assert "calibrate error" in capsys.readouterr().err.lower()



