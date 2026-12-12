"""Visual calibration toolkit: pixel<->ROI conversion, HSV range estimation, template
cropping, and paste-ready YAML config snippets.

The pure helpers below are import-safe in headless/CI environments: `tkinter` and
`PIL.ImageTk` are imported lazily inside `CalibratorApp` / `launch_calibrator` only, so
importing this module never initializes a GUI.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image
import yaml

from pc_control.vision import check_hsv_ratio, is_low_texture_image

PixelBox = tuple[float, float, float, float]
NormalizedROI = tuple[float, float, float, float]


@dataclass(frozen=True)
class HSVBounds:
    """A recommended OpenCV HSV range (H 0..179, S/V 0..255) with its in-region coverage."""

    lower: tuple[int, int, int]
    upper: tuple[int, int, int]
    sample_ratio: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "lower": list(self.lower),
            "upper": list(self.upper),
            "sample_ratio": round(float(self.sample_ratio), 4),
        }


@dataclass(frozen=True)
class TemplateCropResult:
    """Outcome of saving a template crop to disk."""

    path: Path
    size: tuple[int, int]
    roi: NormalizedROI
    low_texture: bool


def _clamp_box_to_pixels(box: PixelBox, image_size: tuple[int, int]) -> tuple[int, int, int, int]:
    """Order an arbitrary (possibly reversed) box and clamp it to image pixel bounds."""
    width, height = int(image_size[0]), int(image_size[1])
    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid image size: {image_size!r}")
    x1, y1, x2, y2 = (float(v) for v in box)
    left, right = (x1, x2) if x1 <= x2 else (x2, x1)
    top, bottom = (y1, y2) if y1 <= y2 else (y2, y1)
    ix1 = min(max(int(round(left)), 0), width)
    iy1 = min(max(int(round(top)), 0), height)
    ix2 = min(max(int(round(right)), 0), width)
    iy2 = min(max(int(round(bottom)), 0), height)
    return ix1, iy1, ix2, iy2


def pixel_box_to_normalized_roi(
    box: PixelBox,
    image_size: tuple[int, int],
) -> NormalizedROI:
    """Convert a pixel box into a normalized `(rx1, ry1, rx2, ry2)` in [0.0, 1.0].

    Handles reversed drags (x2 < x1 / y2 < y1) by re-ordering, clamps out-of-bounds
    coordinates to the image, and raises `ValueError` when the clamped box has zero area.
    """
    width, height = int(image_size[0]), int(image_size[1])
    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid image size: {image_size!r}")

    x1, y1, x2, y2 = (float(v) for v in box)
    left, right = (x1, x2) if x1 <= x2 else (x2, x1)
    top, bottom = (y1, y2) if y1 <= y2 else (y2, y1)

    left = min(max(left, 0.0), float(width))
    right = min(max(right, 0.0), float(width))
    top = min(max(top, 0.0), float(height))
    bottom = min(max(bottom, 0.0), float(height))

    if right - left <= 0.0 or bottom - top <= 0.0:
        raise ValueError(f"Zero-area box after clamping to image bounds: {box!r}")

    return (left / width, top / height, right / width, bottom / height)


def compute_hsv_bounds(
    image: Image.Image,
    box: PixelBox,
    h_margin: int = 10,
    s_margin: int = 35,
    v_margin: int = 35,
    percentile_clip: float = 5.0,
) -> HSVBounds:
    """Estimate a robust OpenCV HSV range for the pixels inside `box`.

    Per-channel low/high percentiles (clipped by `percentile_clip`) are expanded by the
    per-channel margins, then re-measured on the selection with `check_hsv_ratio` to report
    the achieved `sample_ratio`.
    """
    roi = pixel_box_to_normalized_roi(box, image.size)
    x1, y1, x2, y2 = _clamp_box_to_pixels(box, image.size)
    if x2 - x1 <= 0 or y2 - y1 <= 0:
        raise ValueError(f"Zero-area box after clamping to image bounds: {box!r}")

    crop = image.convert("RGB").crop((x1, y1, x2, y2))
    hsv = cv2.cvtColor(np.asarray(crop), cv2.COLOR_RGB2HSV)
    flat = hsv.reshape(-1, 3).astype(np.float32)

    clip = float(max(0.0, min(49.0, percentile_clip)))
    low = np.percentile(flat, clip, axis=0)
    high = np.percentile(flat, 100.0 - clip, axis=0)

    lower = (
        int(max(0, round(float(low[0]) - h_margin))),
        int(max(0, round(float(low[1]) - s_margin))),
        int(max(0, round(float(low[2]) - v_margin))),
    )
    upper = (
        int(min(179, round(float(high[0]) + h_margin))),
        int(min(255, round(float(high[1]) + s_margin))),
        int(min(255, round(float(high[2]) + v_margin))),
    )

    sample_ratio = check_hsv_ratio(image, lower, upper, roi=roi)
    return HSVBounds(lower=lower, upper=upper, sample_ratio=float(sample_ratio))


def save_template_crop(
    image: Image.Image,
    box: PixelBox,
    output_path: str | Path,
) -> TemplateCropResult:
    """Save the `box` region of `image` as a PNG template and report its ROI/texture.

    The crop is saved without holding a file handle open, so the file can be re-opened or
    deleted immediately on Windows.
    """
    x1, y1, x2, y2 = _clamp_box_to_pixels(box, image.size)
    if x2 - x1 <= 0 or y2 - y1 <= 0:
        raise ValueError(f"Zero-area box after clamping to image bounds: {box!r}")

    out = Path(output_path)
    if out.parent and str(out.parent) not in {"", "."}:
        out.parent.mkdir(parents=True, exist_ok=True)

    crop = image.convert("RGB").crop((x1, y1, x2, y2))
    crop.save(out, format="PNG")
    roi = pixel_box_to_normalized_roi(box, image.size)
    return TemplateCropResult(
        path=out,
        size=(crop.width, crop.height),
        roi=roi,
        low_texture=bool(is_low_texture_image(crop)),
    )


def _dump_yaml(payload: dict[str, Any]) -> str:
    return yaml.safe_dump(payload, allow_unicode=True, sort_keys=False)


def build_config_snippets(
    roi: NormalizedROI,
    hsv_bounds: HSVBounds | None = None,
    template_path: str | Path | None = None,
    world_size: tuple[int, int] | None = None,
) -> dict[str, str]:
    """Build paste-ready YAML snippets (aligned with the project's local-rule schema)."""
    roi_list = [round(float(v), 6) for v in roi]
    snippets: dict[str, str] = {"roi": _dump_yaml({"roi": roi_list})}

    if hsv_bounds is not None:
        snippets["if_hsv"] = _dump_yaml(
            {
                "if_hsv": {
                    "lower": list(hsv_bounds.lower),
                    "upper": list(hsv_bounds.upper),
                    "min_ratio": round(float(hsv_bounds.sample_ratio), 3),
                    "roi": roi_list,
                }
            }
        )

    if template_path is not None:
        snippets["if_template"] = _dump_yaml(
            {
                "if_template": str(template_path),
                "threshold": 0.85,
                "roi": roi_list,
            }
        )

    if world_size is not None:
        snippets["world_size"] = _dump_yaml(
            {"world_size": [int(world_size[0]), int(world_size[1])]}
        )

    return snippets


@dataclass(frozen=True)
class CanvasViewport:
    """Mapping between zoomed canvas (widget) coordinates and original image pixels."""

    scale: float
    offset_x: float
    offset_y: float

    def image_to_canvas(self, x: float, y: float) -> tuple[float, float]:
        return (float(x) * self.scale + self.offset_x, float(y) * self.scale + self.offset_y)

    def canvas_to_image(self, cx: float, cy: float) -> tuple[float, float]:
        if self.scale <= 0.0:
            raise ValueError(f"Invalid canvas scale: {self.scale!r}")
        return ((float(cx) - self.offset_x) / self.scale, (float(cy) - self.offset_y) / self.scale)


def fit_canvas_viewport(
    image_size: tuple[int, int],
    canvas_size: tuple[int, int],
    padding: float = 0.0,
) -> CanvasViewport:
    """Compute a uniform scale plus centering offset so `image_size` fits `canvas_size`."""
    image_w, image_h = float(image_size[0]), float(image_size[1])
    canvas_w, canvas_h = float(canvas_size[0]), float(canvas_size[1])
    if image_w <= 0.0 or image_h <= 0.0:
        raise ValueError(f"Invalid image size: {image_size!r}")
    if canvas_w <= 0.0 or canvas_h <= 0.0:
        raise ValueError(f"Invalid canvas size: {canvas_size!r}")

    available_w = max(1e-6, canvas_w - 2.0 * float(padding))
    available_h = max(1e-6, canvas_h - 2.0 * float(padding))
    scale = min(available_w / image_w, available_h / image_h)
    offset_x = (canvas_w - image_w * scale) / 2.0
    offset_y = (canvas_h - image_h * scale) / 2.0
    return CanvasViewport(scale=scale, offset_x=offset_x, offset_y=offset_y)


def validate_calibrator_args(
    image_path: str | Path | None = None,
    window_title: str | None = None,
    monitor_index: int = 1,
) -> None:
    """Validate `launch_calibrator` inputs *before* any GUI is created.

    Raises `FileNotFoundError` / `ValueError` / `TypeError` for bad inputs so headless
    callers (and tests) fail fast without opening a window.
    """
    if image_path is not None:
        path = Path(image_path)
        if not path.exists():
            raise FileNotFoundError(f"Image not found: {path}")
        if not path.is_file():
            raise ValueError(f"image_path is not a file: {path}")

    if window_title is not None and not str(window_title).strip():
        raise ValueError("window_title must be a non-empty string when provided")

    if isinstance(monitor_index, bool) or not isinstance(monitor_index, int):
        raise TypeError("monitor_index must be an int")
    if monitor_index < 0:
        raise ValueError("monitor_index must be >= 0")


class CalibratorApp:
    """Lightweight Tkinter ROI calibration UI.

    `tkinter` and `PIL.ImageTk` are imported lazily inside `__init__`, so importing this
    module never creates a window (`CalibratorApp` composes a `tk.Tk` root instead of
    subclassing it to keep the module-level namespace GUI-free).
    """

    def __init__(
        self,
        image: Image.Image,
        *,
        source_label: str = "",
        output_dir: str | Path = "assets",
        image_path: str | Path | None = None,
        window_title: str | None = None,
        monitor_index: int = 1,
    ) -> None:
        import tkinter as tk
        from PIL import ImageTk

        self._tk = tk
        self._image_tk = ImageTk

        self.image = image.convert("RGB")
        self.source_label = source_label or "image"
        self.output_dir = Path(output_dir)
        self._image_path = image_path
        self._window_title = window_title
        self._monitor_index = monitor_index

        self._viewport: CanvasViewport | None = None
        self._photo: Any = None
        self._rect_id: int | None = None
        self._drag_start: tuple[float, float] | None = None
        self._pixel_box: tuple[float, float, float, float] | None = None
        self._current_roi: NormalizedROI | None = None
        self._yaml_text: str = ""

        self.root = tk.Tk()
        self.root.title("pc-control 标定工具")
        self._build_widgets()
        self._render_image()

    # ------------------------------------------------------------------ widgets
    def _build_widgets(self) -> None:
        tk = self._tk

        top = tk.Frame(self.root)
        top.pack(side=tk.TOP, fill=tk.X)
        tk.Label(top, text=f"来源: {self.source_label}").pack(side=tk.LEFT, padx=6, pady=4)
        tk.Button(top, text="重新截图", command=self._on_recapture).pack(side=tk.RIGHT, padx=4)
        tk.Button(top, text="保存模板切图", command=self._on_save_template).pack(side=tk.RIGHT, padx=4)
        tk.Button(top, text="复制 YAML", command=self._on_copy_yaml).pack(side=tk.RIGHT, padx=4)

        self.canvas = tk.Canvas(
            self.root,
            width=min(self.image.width, 900),
            height=min(self.image.height, 600),
            bg="#222222",
            highlightthickness=0,
        )
        self.canvas.pack(side=tk.TOP, fill=tk.BOTH, expand=True)
        self.canvas.bind("<ButtonPress-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.canvas.bind("<Configure>", lambda _event: self._render_image())

        self.info = tk.Text(self.root, height=8, wrap=tk.NONE)
        self.info.pack(side=tk.BOTTOM, fill=tk.X)

    def _canvas_pixel_size(self) -> tuple[int, int]:
        width = max(1, int(self.canvas.winfo_width()))
        height = max(1, int(self.canvas.winfo_height()))
        if width <= 1 or height <= 1:
            width = int(self.canvas.cget("width")) or self.image.width
            height = int(self.canvas.cget("height")) or self.image.height
        return width, height

    def _render_image(self) -> None:
        canvas_size = self._canvas_pixel_size()
        self._viewport = fit_canvas_viewport(self.image.size, canvas_size, padding=4.0)

        display_w = max(1, int(round(self.image.width * self._viewport.scale)))
        display_h = max(1, int(round(self.image.height * self._viewport.scale)))
        resample = getattr(Image, "Resampling", Image).LANCZOS
        resized = self.image.resize((display_w, display_h), resample)
        self._photo = self._image_tk.PhotoImage(resized)

        self.canvas.delete("all")
        self.canvas.create_image(
            self._viewport.offset_x,
            self._viewport.offset_y,
            anchor="nw",
            image=self._photo,
        )
        self._rect_id = None
        if self._current_roi is not None:
            self._draw_rect_from_roi(self._current_roi)

    def _draw_rect_from_roi(self, roi: NormalizedROI) -> None:
        if self._viewport is None:
            return
        if self._rect_id is not None:
            self.canvas.delete(self._rect_id)
            self._rect_id = None
        x0, y0 = self._viewport.image_to_canvas(roi[0] * self.image.width, roi[1] * self.image.height)
        x1, y1 = self._viewport.image_to_canvas(roi[2] * self.image.width, roi[3] * self.image.height)
        self._rect_id = self.canvas.create_rectangle(x0, y0, x1, y1, outline="#00e0ff", width=2)

    # ------------------------------------------------------------------- events
    def _on_press(self, event: Any) -> None:
        self._drag_start = (event.x, event.y)
        if self._rect_id is not None:
            self.canvas.delete(self._rect_id)
            self._rect_id = None

    def _on_drag(self, event: Any) -> None:
        if self._drag_start is None:
            return
        if self._rect_id is not None:
            self.canvas.delete(self._rect_id)
        x0, y0 = self._drag_start
        self._rect_id = self.canvas.create_rectangle(
            x0, y0, event.x, event.y, outline="#00e0ff", width=2
        )

    def _on_release(self, event: Any) -> None:
        if self._drag_start is None or self._viewport is None:
            return
        x0, y0 = self._drag_start
        self._drag_start = None

        ix0, iy0 = self._viewport.canvas_to_image(x0, y0)
        ix1, iy1 = self._viewport.canvas_to_image(event.x, event.y)
        try:
            roi = pixel_box_to_normalized_roi((ix0, iy0, ix1, iy1), self.image.size)
        except ValueError:
            return

        self._current_roi = roi
        self._pixel_box = (ix0, iy0, ix1, iy1)
        self._draw_rect_from_roi(roi)
        self._update_outputs(roi, self._pixel_box)

    def _update_outputs(
        self,
        roi: NormalizedROI,
        pixel_box: tuple[float, float, float, float],
    ) -> None:
        try:
            hsv_bounds = compute_hsv_bounds(self.image, pixel_box)
        except ValueError:
            hsv_bounds = None

        snippet_args: dict[str, Any] = {
            "hsv_bounds": hsv_bounds,
            "world_size": self.image.size,
        }
        if self._image_path is not None or self._window_title is not None or self._monitor_index:
            snippet_args["template_path"] = self.output_dir / "template.png"
        snippets = build_config_snippets(roi, **snippet_args)

        lines = [f"# ROI (normalized): {[round(v, 4) for v in roi]}"]
        for name, text in snippets.items():
            lines.append(f"# --- {name} ---")
            lines.append(text.rstrip())
        self._yaml_text = "\n".join(lines)

        self.info.delete("1.0", "end")
        self.info.insert("1.0", self._yaml_text)

    # ------------------------------------------------------------------ actions
    def _show_message(self, text: str) -> None:
        from tkinter import messagebox

        messagebox.showinfo("标定工具", text)

    def _on_copy_yaml(self) -> None:
        if not self._yaml_text:
            self._show_message("请先在画布上框选一个区域")
            return
        try:
            import pyperclip

            pyperclip.copy(self._yaml_text)
        except Exception as exc:  # pragma: no cover - clipboard backend dependent
            self._show_message(f"复制失败: {exc}")
            return
        self._show_message("YAML 配置片段已复制到剪贴板")

    def _on_save_template(self) -> None:
        if self._pixel_box is None:
            self._show_message("请先在画布上框选一个区域")
            return
        target = self.output_dir / "template.png"
        result = save_template_crop(self.image, self._pixel_box, target)
        if result.low_texture:
            self._show_message(f"已保存 {result.path}\n警告：所选区域纹理较低，模板匹配可能不稳定。")
        else:
            self._show_message(f"已保存模板切图: {result.path}")

    def _on_recapture(self) -> None:
        try:
            image = self._capture_source()
        except Exception as exc:  # pragma: no cover - depends on live desktop
            self._show_message(f"重新截图失败: {exc}")
            return
        self.image = image.convert("RGB")
        self._current_roi = None
        self._pixel_box = None
        self._yaml_text = ""
        self._render_image()

    def _capture_source(self) -> Image.Image:
        if self._image_path is not None:
            with Image.open(self._image_path) as src:
                return src.convert("RGB")
        from pc_control.screen import capture_screen, capture_window

        if self._window_title:
            image, _monitor, _window = capture_window(self._window_title)
            return image
        image, _monitor = capture_screen(self._monitor_index)
        return image

    def run(self) -> None:
        self.root.mainloop()


def launch_calibrator(
    image_path: str | Path | None = None,
    window_title: str | None = None,
    monitor_index: int = 1,
    output_dir: str | Path = "assets",
) -> CalibratorApp:
    """Load a source image (offline file / live window / monitor) and open the UI.

    Arguments are validated first (see `validate_calibrator_args`), so invalid inputs raise
    before `tkinter` is imported and before any window is created.
    """
    validate_calibrator_args(
        image_path=image_path,
        window_title=window_title,
        monitor_index=monitor_index,
    )

    if image_path is not None:
        with Image.open(image_path) as src:
            image = src.convert("RGB")
        label = str(image_path)
    elif window_title:
        from pc_control.screen import capture_window

        image, _monitor, window = capture_window(window_title)
        label = f"window: {window.title}"
    else:
        from pc_control.screen import capture_screen

        image, monitor = capture_screen(monitor_index)
        label = f"monitor {monitor.index}"

    app = CalibratorApp(
        image,
        source_label=label,
        output_dir=output_dir,
        image_path=image_path,
        window_title=window_title,
        monitor_index=monitor_index,
    )
    app.run()
    return app
