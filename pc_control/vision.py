"""Hybrid vision perception: RapidOCR, UIA merge, OpenCV template match, SoM, and VLM."""

from __future__ import annotations

from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import re
from typing import Any

import cv2
import numpy as np
from openai import OpenAI
from PIL import Image

from pc_control.screen import MonitorInfo, image_to_base64


@dataclass(frozen=True)
class TextElement:
    """A detected UI/text region on screen with bounding box and center coordinates."""

    index: int
    text: str
    confidence: float
    bbox: tuple[int, int, int, int]  # (x1, y1, x2, y2) relative to captured image
    center: tuple[int, int]
    control_type: str = "Text"
    source: str = "ocr"


class LocalOCR:
    """Lazy-loaded local OCR engine powered by RapidOCR (ONNX Runtime)."""

    def __init__(self) -> None:
        self._engine: Any = None

    def _ensure_engine(self) -> Any:
        if self._engine is None:
            from rapidocr_onnxruntime import RapidOCR

            self._engine = RapidOCR()
        return self._engine

    def detect(
        self,
        image: Image.Image,
        min_confidence: float = 0.5,
        roi: tuple[float, float, float, float] | None = None,
    ) -> list[TextElement]:
        """Run OCR on a PIL RGB image (or its normalized `roi`) and return indexed TextElement items.

        When `roi` is provided, detected `bbox`/`center` are shifted back by the crop
        offset so they remain relative to the original `image` pixel space.
        """
        offset_x = 0
        offset_y = 0
        target = image
        if roi is not None:
            target, (offset_x, offset_y) = crop_roi(image, roi)

        engine = self._ensure_engine()
        arr = np.array(target)
        result, _ = engine(arr)
        if not result:
            return []

        elements: list[TextElement] = []
        idx = 1
        for item in result:
            points, text, conf = item
            score = float(conf)
            if score < min_confidence or not str(text).strip():
                continue
            xs = [int(p[0]) for p in points]
            ys = [int(p[1]) for p in points]
            x1, y1, x2, y2 = min(xs), min(ys), max(xs), max(ys)
            cx = (x1 + x2) // 2
            cy = (y1 + y2) // 2
            elements.append(
                TextElement(
                    index=idx,
                    text=str(text).strip(),
                    confidence=score,
                    bbox=(x1 + offset_x, y1 + offset_y, x2 + offset_x, y2 + offset_y),
                    center=(cx + offset_x, cy + offset_y),
                    control_type="Text",
                    source="ocr",
                )
            )
            idx += 1
        return elements


def _bbox_iou(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> float:
    """Compute Intersection-over-Union between two (x1, y1, x2, y2) boxes."""
    ix1 = max(a[0], b[0])
    iy1 = max(a[1], b[1])
    ix2 = min(a[2], b[2])
    iy2 = min(a[3], b[3])
    iw = max(0, ix2 - ix1)
    ih = max(0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0:
        return 0.0
    area_a = max(0, a[2] - a[0]) * max(0, a[3] - a[1])
    area_b = max(0, b[2] - b[0]) * max(0, b[3] - b[1])
    union = area_a + area_b - inter
    return inter / union if union > 0 else 0.0


def _point_in_box(pt: tuple[int, int], box: tuple[int, int, int, int]) -> bool:
    return box[0] <= pt[0] <= box[2] and box[1] <= pt[1] <= box[3]


def merge_elements(
    uia_elements: list[TextElement],
    ocr_elements: list[TextElement],
    iou_threshold: float = 0.5,
) -> list[TextElement]:
    """Merge UIA controls and OCR detections, deduplicating overlaps and enriching empty labels."""
    merged: list[TextElement] = list(uia_elements)

    for ocr_el in ocr_elements:
        ocr_area = max(1, (ocr_el.bbox[2] - ocr_el.bbox[0]) * (ocr_el.bbox[3] - ocr_el.bbox[1]))
        matched_idx: int | None = None
        for idx, uia_el in enumerate(merged):
            if uia_el.source != "uia":
                continue
            iou = _bbox_iou(uia_el.bbox, ocr_el.bbox)
            uia_area = max(1, (uia_el.bbox[2] - uia_el.bbox[0]) * (uia_el.bbox[3] - uia_el.bbox[1]))
            center_inside = _point_in_box(ocr_el.center, uia_el.bbox) and ocr_area <= 1.5 * uia_area
            if iou >= iou_threshold or center_inside:
                matched_idx = idx
                break

        if matched_idx is not None:
            existing = merged[matched_idx]
            if existing.text == existing.control_type and ocr_el.text:
                merged[matched_idx] = replace(existing, text=ocr_el.text)
        else:
            merged.append(ocr_el)

    return [replace(el, index=i) for i, el in enumerate(merged, start=1)]


def is_low_texture_image(image: Image.Image, min_std: float = 5.0) -> bool:
    """Return True when an image patch is nearly solid-colored and unsuitable for template matching."""
    gray = np.asarray(image.convert("L"), dtype=np.float32)
    return float(np.std(gray)) < min_std


def crop_roi(
    image: Image.Image,
    roi: tuple[float, float, float, float],
) -> tuple[Image.Image, tuple[int, int]]:
    """Crop normalized `roi=(rx1, ry1, rx2, ry2)` in [0.0..1.0] from `image`.

    Returns `(cropped_pil_image, (offset_x, offset_y))` where the offset is the crop's
    top-left corner in the original `image` pixel space (to restore absolute coords).
    Raises `ValueError` if `rx2 <= rx1` or `ry2 <= ry1` after clamping to [0.0, 1.0].
    """
    rx1, ry1, rx2, ry2 = (float(v) for v in roi)
    rx1 = min(max(rx1, 0.0), 1.0)
    ry1 = min(max(ry1, 0.0), 1.0)
    rx2 = min(max(rx2, 0.0), 1.0)
    ry2 = min(max(ry2, 0.0), 1.0)
    if rx2 <= rx1 or ry2 <= ry1:
        raise ValueError(f"Invalid roi {roi!r}: expected rx2 > rx1 and ry2 > ry1 within [0.0, 1.0]")

    width, height = image.size
    x1 = min(max(int(round(rx1 * width)), 0), max(0, width - 1))
    y1 = min(max(int(round(ry1 * height)), 0), max(0, height - 1))
    x2 = min(max(int(round(rx2 * width)), x1 + 1), width)
    y2 = min(max(int(round(ry2 * height)), y1 + 1), height)
    return image.crop((x1, y1, x2, y2)), (x1, y1)


def compute_phash(image: Image.Image, roi: tuple[float, float, float, float] | None = None) -> int:
    """Compute a 64-bit DCT perceptual hash (pHash) of `image` (or its normalized `roi`).

    Steps: optional crop_roi -> grayscale -> resize 32x32 -> cv2.dct(float32) -> top-left
    8x8 block -> threshold against the median (excluding the [0,0] DC term) -> pack into a
    64-bit unsigned integer.
    """
    target = image
    if roi is not None:
        target, _ = crop_roi(image, roi)

    gray = target.convert("L").resize((32, 32), Image.Resampling.BILINEAR)
    dct = cv2.dct(np.asarray(gray, dtype=np.float32))
    block = dct[:8, :8]
    flat = block.flatten()
    # Exclude the [0,0] DC coefficient from the median reference (it dominates the energy).
    med = float(np.median(flat[1:])) if flat.size > 1 else float(np.median(flat))
    bits = (flat > med).astype(np.uint64)
    value = 0
    for bit in bits:
        value = (value << 1) | int(bit)
    return int(value)


def hamming_distance(hash_a: int, hash_b: int) -> int:
    """Return the Hamming distance (bit count of XOR) between two integer hashes."""
    return int((int(hash_a) ^ int(hash_b)).bit_count())


def check_hsv_ratio(
    image: Image.Image,
    lower_hsv: tuple[int, int, int],
    upper_hsv: tuple[int, int, int],
    roi: tuple[float, float, float, float] | None = None,
) -> float:
    """Return the fraction in [0.0, 1.0] of pixels within `roi` in the OpenCV HSV range.

    HSV channels are H: 0..179, S: 0..255, V: 0..255.
    """
    target = image
    if roi is not None:
        target, _ = crop_roi(image, roi)

    hsv = cv2.cvtColor(np.asarray(target.convert("RGB")), cv2.COLOR_RGB2HSV)
    lower = np.array(lower_hsv, dtype=np.uint8)
    upper = np.array(upper_hsv, dtype=np.uint8)
    mask = cv2.inRange(hsv, lower, upper)
    total = int(mask.size)
    if total == 0:
        return 0.0
    return float(np.count_nonzero(mask)) / float(total)


def find_hsv_centroid(
    image: Image.Image,
    lower_hsv: tuple[int, int, int],
    upper_hsv: tuple[int, int, int],
    min_area: int = 16,
    roi: tuple[float, float, float, float] | None = None,
) -> TextElement | None:
    """Locate the largest connected component within [lower_hsv, upper_hsv] (OpenCV HSV).

    HSV channels are H: 0..179, S: 0..255, V: 0..255. When `roi` is provided the search
    runs on the cropped sub-region but the returned `bbox`/`center` are shifted back by
    `(offset_x, offset_y)` so coordinates stay in the original `image` pixel space.
    """
    offset_x = 0
    offset_y = 0
    target = image
    if roi is not None:
        target, (offset_x, offset_y) = crop_roi(image, roi)

    hsv = cv2.cvtColor(np.asarray(target.convert("RGB")), cv2.COLOR_RGB2HSV)
    lower = np.array(lower_hsv, dtype=np.uint8)
    upper = np.array(upper_hsv, dtype=np.uint8)
    mask = cv2.inRange(hsv, lower, upper)

    num_labels, _labels, stats, centroids = cv2.connectedComponentsWithStats(
        mask, connectivity=8
    )
    best_label = -1
    best_area = 0
    for label in range(1, int(num_labels)):  # skip background label 0
        area = int(stats[label, cv2.CC_STAT_AREA])
        if area > best_area:
            best_area = area
            best_label = label
    if best_label < 0 or best_area < max(1, int(min_area)):
        return None

    x = int(stats[best_label, cv2.CC_STAT_LEFT])
    y = int(stats[best_label, cv2.CC_STAT_TOP])
    w = int(stats[best_label, cv2.CC_STAT_WIDTH])
    h = int(stats[best_label, cv2.CC_STAT_HEIGHT])
    cx, cy = centroids[best_label]
    sub_w, sub_h = target.size
    return TextElement(
        index=1,
        text="HSVTarget",
        confidence=min(1.0, float(best_area) / max(1.0, float(sub_w * sub_h))),
        bbox=(x + offset_x, y + offset_y, x + w + offset_x, y + h + offset_y),
        center=(int(round(cx)) + offset_x, int(round(cy)) + offset_y),
        control_type="Object",
        source="hsv",
    )


def match_template(
    image: Image.Image,
    template: Image.Image | str | Path,
    threshold: float = 0.85,
    max_results: int = 10,
    roi: tuple[float, float, float, float] | None = None,
    use_alpha_mask: bool = True,
) -> list[TextElement]:
    """Locate occurrences of a template icon inside `image` via normalized cross-correlation.

    When `roi` is provided, the search runs on the cropped sub-region but the returned
    `bbox`/`center` are shifted back by `(offset_x, offset_y)` to the original image space.
    When the template carries a transparent Alpha channel and `use_alpha_mask=True`, an Alpha
    mask is applied (with NaN/Inf sanitization) to ignore the transparent background.
    """
    if isinstance(template, (str, Path)):
        # Decode into memory inside the context manager so the file handle is released
        # immediately; otherwise Windows keeps the template file locked (BUG-11).
        with Image.open(template) as src:
            source_img = src.copy()
    else:
        source_img = template

    haystack_img = image
    offset_x = 0
    offset_y = 0
    if roi is not None:
        haystack_img, (offset_x, offset_y) = crop_roi(image, roi)

    mask: np.ndarray | None = None
    if use_alpha_mask and source_img.mode == "RGBA":
        alpha = np.asarray(source_img.getchannel("A"))
        if alpha.size > 0 and int(alpha.min()) < 250:
            mask = np.where(alpha > 128, 255, 0).astype(np.uint8)

    needle_img = source_img.convert("RGB")
    if mask is None and is_low_texture_image(needle_img):
        return []

    haystack = cv2.cvtColor(np.asarray(haystack_img.convert("RGB")), cv2.COLOR_RGB2BGR)
    needle = cv2.cvtColor(np.asarray(needle_img), cv2.COLOR_RGB2BGR)

    th, tw = needle.shape[:2]
    ih, iw = haystack.shape[:2]
    if th <= 0 or tw <= 0 or th > ih or tw > iw:
        return []

    if mask is not None:
        res = cv2.matchTemplate(haystack, needle, cv2.TM_CCORR_NORMED, mask=mask)
        # Masked matchTemplate can emit inf/nan on constant regions; sanitize before filtering.
        res = np.nan_to_num(res, nan=-1.0, posinf=-1.0, neginf=-1.0)
    else:
        res = cv2.matchTemplate(haystack, needle, cv2.TM_CCOEFF_NORMED)

    ys, xs = np.where(res >= threshold)
    if len(xs) == 0:
        return []

    candidates = sorted(
        ((float(res[y, x]), int(x), int(y)) for y, x in zip(ys, xs)),
        key=lambda item: item[0],
        reverse=True,
    )

    kept: list[TextElement] = []
    min_dist_x = tw * 0.5
    min_dist_y = th * 0.5
    for score, x1, y1 in candidates:
        # NMS must compare in the ORIGINAL image space: `prev.bbox`/`prev.center` are already
        # shifted by the ROI offset, so the candidate box is mapped the same way first (BUG-09).
        gx1 = x1 + offset_x
        gy1 = y1 + offset_y
        gx2 = gx1 + tw
        gy2 = gy1 + th
        gcx = gx1 + tw // 2
        gcy = gy1 + th // 2
        gbox = (gx1, gy1, gx2, gy2)
        if any(
            _bbox_iou(gbox, prev.bbox) > 0.3
            or (abs(gcx - prev.center[0]) < min_dist_x and abs(gcy - prev.center[1]) < min_dist_y)
            for prev in kept
        ):
            continue
        kept.append(
            TextElement(
                index=len(kept) + 1,
                text="Template",
                confidence=score,
                bbox=gbox,
                center=(gcx, gcy),
                control_type="Icon",
                source="template",
            )
        )
        if len(kept) >= max_results:
            break
    return kept


_PUA_ICON_RE = re.compile(
    r"[\u200b-\u200d\ufeff\ue000-\uf8ff\U000f0000-\U000ffffd\U00100000-\U0010fffd]+"
)


def strip_icon_glyphs(text: str) -> str:
    """Remove private-use iconfont glyphs and zero-width characters from UI text."""
    return _PUA_ICON_RE.sub("", text).strip()


def _compact_ui_text(text: str) -> str:
    """Normalize UI text by removing icon glyphs, outer separators, and internal whitespace."""
    cleaned = strip_icon_glyphs(text).strip(" \t\r\n|｜/·•>»")
    return re.sub(r"\s+", "", cleaned).lower()


def find_text_matches(
    elements: list[TextElement],
    query: str,
    exact: bool = False,
) -> list[TextElement]:
    """Filter UI/OCR elements matching query (case-insensitive) and rank exact/smaller cells first."""
    q_raw = query.strip().lower()
    if not q_raw:
        return []

    q_clean = strip_icon_glyphs(query).lower()
    q_eff = q_clean or q_raw
    q_compact = _compact_ui_text(query)

    def _el_clean(el: TextElement) -> str:
        return strip_icon_glyphs(el.text).lower() or el.text.strip().lower()

    if exact:
        matched = [
            el
            for el in elements
            if el.text.strip().lower() == q_raw or _el_clean(el) == q_eff
        ]
    else:
        matched = [
            el
            for el in elements
            if q_raw in el.text.lower() or (q_clean and q_clean in _el_clean(el))
        ]
        if not matched and len(q_compact) >= 2:
            matched = [el for el in elements if q_compact in _compact_ui_text(el.text)]

    def _sort_key(el: TextElement) -> tuple[int, int, float, int]:
        x1, y1, x2, y2 = el.bbox
        area = max(1, (x2 - x1) * (y2 - y1))
        is_exact = (
            0
            if (
                el.text.strip().lower() == q_raw
                or _el_clean(el) == q_eff
                or (len(q_compact) >= 2 and _compact_ui_text(el.text) == q_compact)
            )
            else 1
        )
        return (is_exact, area, -el.confidence, el.index)

    return sorted(matched, key=_sort_key)


_SOURCE_COLORS_BGR: dict[str, tuple[int, int, int]] = {
    "uia": (40, 220, 80),
    "ocr": (0, 200, 255),
    "template": (220, 60, 220),
    "onnx": (255, 140, 0),
    "hsv": (80, 255, 160),
}


def annotate_som(
    image: Image.Image,
    elements: list[TextElement],
    highlight_point: tuple[int, int] | None = None,
) -> Image.Image:
    """Draw color-coded Set-of-Mark numbered bounding boxes and optional click crosshair."""
    canvas = cv2.cvtColor(np.array(image.convert("RGB")), cv2.COLOR_RGB2BGR)
    for el in elements:
        x1, y1, x2, y2 = el.bbox
        color = _SOURCE_COLORS_BGR.get(el.source, (0, 200, 255))
        cv2.rectangle(canvas, (x1, y1), (x2, y2), color, 2)
        label = f"[{el.index}]"
        (tw, th), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.5, 1)
        ly = max(th + 4, y1)
        cv2.rectangle(canvas, (x1, ly - th - 4), (x1 + tw + 4, ly), color, -1)
        cv2.putText(
            canvas,
            label,
            (x1 + 2, ly - 2),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.5,
            (0, 0, 0),
            1,
            cv2.LINE_AA,
        )

    if highlight_point is not None:
        px, py = int(highlight_point[0]), int(highlight_point[1])
        cv2.circle(canvas, (px, py), 12, (0, 0, 255), 2, cv2.LINE_AA)
        cv2.circle(canvas, (px, py), 3, (0, 0, 255), -1, cv2.LINE_AA)
        cv2.line(canvas, (px - 18, py), (px + 18, py), (0, 0, 255), 1, cv2.LINE_AA)
        cv2.line(canvas, (px, py - 18), (px, py + 18), (0, 0, 255), 1, cv2.LINE_AA)

    return Image.fromarray(cv2.cvtColor(canvas, cv2.COLOR_BGR2RGB))


_SYSTEM_PROMPT = """You are a Windows desktop GUI automation agent.
You will receive a screenshot (with optional Set-of-Mark [id] boxes from UIA/OCR) and a user goal.
Choose ONE next action and respond with a single valid JSON object ONLY (no markdown fences).

Supported actions:
1. {"action": "click_element", "element_id": <int>, "button": "left"|"right", "clicks": 1|2, "reason": "..."}
2. {"action": "click", "nx": <0..1000>, "ny": <0..1000>, "button": "left"|"right", "clicks": 1|2, "reason": "..."}
3. {"action": "type_text", "text": "<string>", "press_enter": true|false, "reason": "..."}
4. {"action": "hotkey", "keys": ["ctrl", "c"], "reason": "..."}
5. {"action": "scroll", "nx": <0..1000>, "ny": <0..1000>, "amount": <int>, "reason": "..."}
6. {"action": "drag", "start_nx": <0..1000>, "start_ny": <0..1000>, "end_nx": <0..1000>, "end_ny": <0..1000>, "reason": "..."}
7. {"action": "wait", "seconds": <float>, "reason": "..."}
8. {"action": "done", "summary": "<string>"}

Rules:
- ALWAYS use `click_element` with the matching `[id]` from "Detected UI & OCR elements" whenever the target appears in that list. Do NOT guess `nx`/`ny` coordinates if a matching `[id]` exists.
- Only use `click` with normalized `nx`/`ny` (0..1000, where 0,0 is top-left and 1000,1000 is bottom-right) when NO listed `[id]` covers the target.
- To double-click a folder or item, use `click_element` with `"clicks": 2`.
- Return `done` as soon as the goal is visibly achieved on screen.
"""

_TEXT_ONLY_SYSTEM_PROMPT = """You are a Windows desktop GUI automation agent running in text-only perception mode (no screenshot image is attached).
You will receive a list of UIA/OCR elements detected on the current screen, each with its `[id]`, control type, text, and normalized position `@(nx=0..1000, ny=0..1000)`.
Choose ONE next action and respond with a single valid JSON object ONLY (no markdown fences).

Supported actions:
1. {"action": "click_element", "element_id": <int>, "button": "left"|"right", "clicks": 1|2, "reason": "..."}
2. {"action": "click", "nx": <0..1000>, "ny": <0..1000>, "button": "left"|"right", "clicks": 1|2, "reason": "..."}
3. {"action": "type_text", "text": "<string>", "press_enter": true|false, "reason": "..."}
4. {"action": "hotkey", "keys": ["ctrl", "c"], "reason": "..."}
5. {"action": "scroll", "nx": <0..1000>, "ny": <0..1000>, "amount": <int>, "reason": "..."}
6. {"action": "drag", "start_nx": <0..1000>, "start_ny": <0..1000>, "end_nx": <0..1000>, "end_ny": <0..1000>, "reason": "..."}
7. {"action": "wait", "seconds": <float>, "reason": "..."}
8. {"action": "done", "summary": "<string>"}

Rules:
- ALWAYS prefer `click_element` with the matching `[id]` from "Detected UI & OCR elements".
- Use each element's normalized `@(nx, ny)` coordinates only to disambiguate spatial layout or estimate nearby clickable coordinates when no exact `[id]` exists.
- To double-click a folder or item, use `click_element` with `"clicks": 2`.
- Return `done` as soon as the detected elements and history show the goal is achieved.
"""


def _parse_optional_bool(raw: str | None) -> bool | None:
    """Parse an optional boolean environment string; return None when unset or unrecognized."""
    if raw is None:
        return None
    val = raw.strip().lower()
    if val in {"1", "true", "yes", "on"}:
        return True
    if val in {"0", "false", "no", "off"}:
        return False
    return None


DEEPSEEK_DEFAULT_MODEL = "deepseek-flash"


def _looks_like_deepseek(model: str, base_url: str | None) -> bool:
    """Return True when the configured model or endpoint targets DeepSeek."""
    m = model.strip().lower()
    u = (base_url or "").strip().lower()
    return "deepseek" in m or "api.deepseek.com" in u


def _is_deepseek_endpoint(base_url: str | None) -> bool:
    """Return True when the base URL targets the official DeepSeek API."""
    return "api.deepseek.com" in (base_url or "").strip().lower()


def _is_deepseek_flash_model(model: str) -> bool:
    """Detect DeepSeek V4.1 Flash family (deepseek-flash / DeepSeek-V4.1-Flash-1214),
    the DeepSeek model family with native image input (Computer Use / CUA) support."""
    base = model.strip().lower().rsplit("/", 1)[-1]
    return "deepseek" in base and "flash" in base


def _is_deepseek_vision_model(model: str, base_url: str | None = None) -> bool:
    """Detect DeepSeek models that accept image input (vision / Computer Use)."""
    base = model.strip().lower().rsplit("/", 1)[-1]
    if "vl" in base or "vision" in base:
        return True
    if "flash" in base and ("deepseek" in base or _is_deepseek_endpoint(base_url)):
        return True
    return False


def _is_text_only_model(model: str, base_url: str | None) -> bool:
    """Detect models/endpoints that only accept text messages (no image_url blocks).

    DeepSeek V4.1 Flash (``deepseek-flash`` and later) accepts screenshots and is the
    Computer Use model, so it must NOT be forced into text-only mode. Legacy DeepSeek
    text models (``deepseek-reasoner`` / ``deepseek-chat`` / ``deepseek-v4-pro``) and
    their aliases remain text-only unless PC_CONTROL_TEXT_ONLY overrides it.
    """
    if _is_deepseek_vision_model(model, base_url):
        return False
    m = model.strip().lower()
    u = (base_url or "").strip().lower()
    if "api.deepseek.com" in u:
        return True
    if "deepseek" in m:
        return True
    return False


def _is_reasoning_model(model: str) -> bool:
    """Detect models that emit reasoning_content / run in thinking mode."""
    m = model.strip().lower()
    if "reasoner" in m or re.search(r"(?:^|[-_/])r1(?:$|[-_/])", m) or "thinking" in m:
        return True
    return _is_deepseek_flash_model(m)


def _extract_message_text(message: Any) -> str:
    """Extract assistant text from message.content, falling back to reasoning_content if empty."""
    content = (getattr(message, "content", None) or "").strip()
    if content:
        return content
    return (getattr(message, "reasoning_content", None) or "").strip()


def _format_elements_summary(
    elements: list[TextElement],
    monitor: MonitorInfo,
    include_coords: bool,
) -> str:
    """Format UIA/OCR elements for prompt consumption, optionally adding normalized coordinates."""
    if not elements:
        return "(No UI/OCR elements detected)"
    lines: list[str] = []
    mw = max(1, monitor.width)
    mh = max(1, monitor.height)
    for el in elements[:160]:
        base = f"[{el.index}] ({el.control_type}) {el.text}"
        if include_coords:
            nx = max(0, min(1000, int(round(el.center[0] * 1000.0 / mw))))
            ny = max(0, min(1000, int(round(el.center[1] * 1000.0 / mh))))
            base = f"{base} @(nx={nx}, ny={ny})"
        lines.append(base)
    return "\n".join(lines)


def _extract_json(raw: str) -> dict[str, Any]:
    """Parse JSON from model output, stripping optional markdown code fences."""
    cleaned = raw.strip()
    fence_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, re.DOTALL)
    if fence_match:
        cleaned = fence_match.group(1)
    else:
        brace_match = re.search(r"\{.*\}", cleaned, re.DOTALL)
        if brace_match:
            cleaned = brace_match.group(0)
    return json.loads(cleaned)


class VLMClient:
    """OpenAI-compatible Vision-Language (or text-only LLM) client for screen understanding."""

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        image_max_width: int | None = None,
        image_quality: int = 75,
        timeout: float | None = None,
        text_only: bool | None = None,
    ) -> None:
        resolved_url = base_url or os.getenv("PC_CONTROL_BASE_URL") or os.getenv("OPENAI_BASE_URL")
        self.base_url: str | None = resolved_url
        resolved_model = model or os.getenv("PC_CONTROL_MODEL")
        if not resolved_model:
            # DeepSeek V4.1 Flash (`deepseek-flash`) is the official Computer Use model.
            resolved_model = (
                DEEPSEEK_DEFAULT_MODEL if _is_deepseek_endpoint(resolved_url) else "gpt-4o-mini"
            )
        self.model = resolved_model
        is_deepseek = _looks_like_deepseek(self.model, resolved_url)
        resolved_key = (
            api_key
            or os.getenv("PC_CONTROL_API_KEY")
            or (os.getenv("DEEPSEEK_API_KEY") if is_deepseek else None)
            or os.getenv("OPENAI_API_KEY")
        )
        if text_only is not None:
            self.text_only = bool(text_only)
        else:
            env_text_only = _parse_optional_bool(os.getenv("PC_CONTROL_TEXT_ONLY"))
            self.text_only = (
                env_text_only
                if env_text_only is not None
                else _is_text_only_model(self.model, resolved_url)
            )
        self.is_reasoning_model = _is_reasoning_model(self.model)
        # Optional DeepSeek thinking-mode override (PC_CONTROL_THINKING=1/0, default: server default).
        self.thinking: bool | None = _parse_optional_bool(os.getenv("PC_CONTROL_THINKING"))

        if image_max_width is not None:
            self.image_max_width = int(image_max_width)
        else:
            raw_w = os.getenv("PC_CONTROL_IMAGE_WIDTH", "1024")
            try:
                parsed_w = int(raw_w)
                self.image_max_width = parsed_w if parsed_w > 0 else 1024
            except ValueError:
                self.image_max_width = 1024
        self.image_quality = image_quality
        if timeout is not None:
            self.timeout = float(timeout)
        else:
            # Guard every request with a bounded timeout so a hung compatible endpoint
            # cannot block the scheduler's worker pool indefinitely (BUG-13).
            default_timeout = "60" if self.is_reasoning_model else "30"
            raw_timeout = os.getenv("PC_CONTROL_TIMEOUT", default_timeout)
            try:
                parsed_timeout = float(raw_timeout)
                self.timeout = parsed_timeout if parsed_timeout > 0 else float(default_timeout)
            except (TypeError, ValueError):
                self.timeout = float(default_timeout)
        if not resolved_key:
            raise ValueError(
                "Missing API key. Set PC_CONTROL_API_KEY or OPENAI_API_KEY in environment."
            )
        self._client = OpenAI(api_key=resolved_key, base_url=resolved_url, timeout=self.timeout)

    def _build_user_message(
        self,
        text: str,
        image: Image.Image | None = None,
        *,
        quality: int | None = None,
        max_width: int | None = None,
    ) -> dict[str, Any]:
        """Build either a plain-text user message or a multimodal text+image_url message."""
        if self.text_only or image is None:
            return {"role": "user", "content": text}
        b64_img, _ = image_to_base64(
            image,
            fmt="JPEG",
            quality=self.image_quality if quality is None else quality,
            max_width=self.image_max_width if max_width is None else max_width,
        )
        return {
            "role": "user",
            "content": [
                {"type": "text", "text": text},
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/jpeg;base64,{b64_img}"},
                },
            ],
        }

    def _create_completion(
        self,
        *,
        messages: list[dict[str, Any]],
        temperature: float,
        max_tokens: int,
    ) -> Any:
        """Send chat completion request, adapting parameters for reasoning/thinking models."""
        if self.is_reasoning_model:
            token_floor = 2048 if _is_deepseek_flash_model(self.model) else 1024
            resolved_max_tokens = max(max_tokens, token_floor)
        else:
            resolved_max_tokens = max_tokens
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "max_tokens": resolved_max_tokens,
        }
        if not self.is_reasoning_model:
            kwargs["temperature"] = temperature
        if self.thinking is not None and _looks_like_deepseek(self.model, self.base_url):
            kwargs["extra_body"] = {
                "thinking": {"type": "enabled" if self.thinking else "disabled"}
            }
        return self._client.chat.completions.create(**kwargs)

    def ping(self) -> str:
        """Send a minimal request to verify API key, endpoint, and model connectivity."""
        probe_img = None if self.text_only else Image.new("RGB", (64, 64), color=(32, 64, 96))
        user_msg = self._build_user_message(
            "Reply with OK.",
            probe_img,
            quality=80,
            max_width=64,
        )
        response = self._create_completion(
            messages=[user_msg],
            temperature=0.0,
            max_tokens=16,
        )
        return _extract_message_text(response.choices[0].message)

    def decide_action(
        self,
        image: Image.Image,
        task: str,
        elements: list[TextElement],
        monitor: MonitorInfo,
        history: list[str] | None = None,
        reflection_hint: str | None = None,
    ) -> dict[str, Any]:
        """Ask the VLM/LLM to choose the next GUI action given the current screen."""
        ocr_summary = _format_elements_summary(
            elements,
            monitor,
            include_coords=self.text_only,
        )
        recent_history = "\n".join(history[-6:]) if history else "(None)"

        hint_block = ""
        if reflection_hint and reflection_hint.strip():
            hint_block = f"\nSelf-Reflection Warning:\n{reflection_hint.strip()}\n"

        coord_hint = (
            f"Screen size: {monitor.width}x{monitor.height}; "
            "Coordinate space: normalized 0..1000 (ALWAYS prefer click_element [id] when listed)"
        )
        user_text = (
            f"Goal: {task}\n"
            f"{coord_hint}\n"
            f"Recent actions:\n{recent_history}\n"
            f"{hint_block}\n"
            f"Detected UI & OCR elements:\n{ocr_summary}"
        )

        vision_image = None if self.text_only else (annotate_som(image, elements) if elements else image)
        system_prompt = _TEXT_ONLY_SYSTEM_PROMPT if self.text_only else _SYSTEM_PROMPT
        response = self._create_completion(
            messages=[
                {"role": "system", "content": system_prompt},
                self._build_user_message(user_text, vision_image),
            ],
            temperature=0.1,
            max_tokens=220,
        )
        content = _extract_message_text(response.choices[0].message) or "{}"
        return _extract_json(content)

    def extract_text(
        self,
        image: Image.Image,
        prompt: str,
        elements: list[TextElement] | None = None,
    ) -> str:
        """Extract a specific piece of text or value from a screenshot using the VLM."""
        b64_img, _ = image_to_base64(
            image,
            fmt="JPEG",
            quality=self.image_quality,
            max_width=self.image_max_width,
        )
        summary = (
            "\n".join(f"[{el.index}] ({el.control_type}) {el.text}" for el in (elements or [])[:120])
            or "(None)"
        )
        system_msg = (
            "You extract requested information from a Windows desktop screenshot. "
            'Respond with a single valid JSON object ONLY: {"value": "<extracted string>", "reason": "..."}.'
        )
        user_msg = f"Extraction task: {prompt}\n\nDetected UI/OCR texts:\n{summary}"
        response = self._client.chat.completions.create(
            model=self.model,
            temperature=0.0,
            max_tokens=200,
            messages=[
                {"role": "system", "content": system_msg},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": user_msg},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/jpeg;base64,{b64_img}"},
                        },
                    ],
                },
            ],
        )
        content = (response.choices[0].message.content or "").strip()
        try:
            parsed = _extract_json(content)
            if isinstance(parsed, dict) and "value" in parsed:
                return str(parsed["value"]).strip()
        except Exception:
            pass
        return content


class OnnxDetector:
    """Lightweight YOLOv8-compatible ONNX detector reusing the existing onnxruntime."""

    def __init__(
        self,
        model_path: str | Path,
        class_names: list[str] | None = None,
        input_size: tuple[int, int] = (640, 640),
    ) -> None:
        self.model_path = str(model_path)
        self.class_names = list(class_names) if class_names else []
        self.input_size = (int(input_size[0]), int(input_size[1]))
        self._session: Any = None
        self._input_name: str | None = None

    def _ensure_session(self) -> Any:
        if self._session is None:
            import onnxruntime as ort

            self._session = ort.InferenceSession(
                self.model_path, providers=["CPUExecutionProvider"]
            )
            self._input_name = self._session.get_inputs()[0].name
        return self._session

    def _preprocess(self, rgb: np.ndarray) -> tuple[np.ndarray, float, int, int]:
        """Letterbox the RGB image into `input_size` and return (NCHW blob, scale, pad_x, pad_y)."""
        ih, iw = rgb.shape[:2]
        target_w, target_h = self.input_size
        scale = min(target_w / max(1, iw), target_h / max(1, ih))
        new_w = max(1, int(round(iw * scale)))
        new_h = max(1, int(round(ih * scale)))
        resized = cv2.resize(rgb, (new_w, new_h), interpolation=cv2.INTER_LINEAR)
        canvas = np.full((target_h, target_w, 3), 114, dtype=np.uint8)
        pad_x = (target_w - new_w) // 2
        pad_y = (target_h - new_h) // 2
        canvas[pad_y : pad_y + new_h, pad_x : pad_x + new_w] = resized
        blob = canvas.astype(np.float32) / 255.0
        blob = blob.transpose(2, 0, 1)[None, ...]
        return np.ascontiguousarray(blob), float(scale), int(pad_x), int(pad_y)

    def _parse(
        self, preds: np.ndarray
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Normalize YOLOv8 output into (boxes_xywh, scores, class_ids) arrays."""
        pred = np.squeeze(np.asarray(preds))
        if pred.ndim == 1:
            pred = pred.reshape(1, -1)
        empty = (
            np.zeros((0, 4), dtype=np.float32),
            np.zeros((0,), dtype=np.float32),
            np.zeros((0,), dtype=int),
        )
        if pred.ndim != 2:
            return empty

        num_classes = len(self.class_names)
        if num_classes > 0 and pred.shape[0] == 4 + num_classes:
            xywh = pred[:4].T
            cls_scores = pred[4:].T
            class_ids = cls_scores.argmax(axis=1)
            scores = cls_scores.max(axis=1)
        elif pred.shape[-1] == 6 and pred.shape[0] != 6:
            xywh = pred[:, :4]
            scores = pred[:, 4]
            class_ids = pred[:, 5]
        elif num_classes > 0 and pred.shape[-1] == 4 + num_classes:
            xywh = pred[:, :4]
            cls_scores = pred[:, 4:]
            class_ids = cls_scores.argmax(axis=1)
            scores = cls_scores.max(axis=1)
        else:
            xywh = pred[:4].T
            cls_scores = pred[4:].T
            class_ids = cls_scores.argmax(axis=1)
            scores = cls_scores.max(axis=1)

        return (
            xywh.astype(np.float32),
            scores.astype(np.float32),
            class_ids.astype(int),
        )

    @staticmethod
    def _nms(boxes: np.ndarray, scores: np.ndarray, iou_threshold: float) -> list[int]:
        """Greedy IoU-based non-maximum suppression returning surviving indices."""
        if boxes.shape[0] == 0:
            return []
        x1 = boxes[:, 0] - boxes[:, 2] / 2.0
        y1 = boxes[:, 1] - boxes[:, 3] / 2.0
        x2 = boxes[:, 0] + boxes[:, 2] / 2.0
        y2 = boxes[:, 1] + boxes[:, 3] / 2.0
        areas = np.maximum(0.0, x2 - x1) * np.maximum(0.0, y2 - y1)
        order = scores.argsort()[::-1]
        keep: list[int] = []
        while order.size > 0:
            i = int(order[0])
            keep.append(i)
            if order.size == 1:
                break
            rest = order[1:]
            xx1 = np.maximum(x1[i], x1[rest])
            yy1 = np.maximum(y1[i], y1[rest])
            xx2 = np.minimum(x2[i], x2[rest])
            yy2 = np.minimum(y2[i], y2[rest])
            inter = np.maximum(0.0, xx2 - xx1) * np.maximum(0.0, yy2 - yy1)
            union = areas[i] + areas[rest] - inter
            iou = np.where(union > 0, inter / np.maximum(union, 1e-9), 0.0)
            order = rest[iou <= iou_threshold]
        return keep

    def detect(
        self,
        image: Image.Image,
        conf_threshold: float = 0.45,
        iou_threshold: float = 0.45,
        roi: tuple[float, float, float, float] | None = None,
    ) -> list[TextElement]:
        """Run letterbox preprocessing, ONNX inference, and NMS post-processing.

        Supports YOLOv8 output layouts `(1, 4 + num_classes, num_anchors)` and
        `(1, num_detections, 6)`. Returned coordinates are mapped back to the original
        `image` space (including the `roi` offset when provided).
        """
        offset_x = 0
        offset_y = 0
        source = image
        if roi is not None:
            source, (offset_x, offset_y) = crop_roi(image, roi)

        rgb = np.asarray(source.convert("RGB"))
        ih, iw = rgb.shape[:2]
        if ih <= 0 or iw <= 0:
            return []

        blob, scale, pad_x, pad_y = self._preprocess(rgb)
        session = self._ensure_session()
        outputs = session.run(None, {self._input_name: blob})
        boxes, scores, class_ids = self._parse(outputs[0])

        keep_mask = scores >= conf_threshold
        boxes = boxes[keep_mask]
        scores = scores[keep_mask]
        class_ids = class_ids[keep_mask]
        kept = self._nms(boxes, scores, iou_threshold)

        elements: list[TextElement] = []
        for order_idx, i in enumerate(kept, start=1):
            cx, cy, w, h = (float(v) for v in boxes[i])
            x1 = (cx - w / 2.0 - pad_x) / scale
            y1 = (cy - h / 2.0 - pad_y) / scale
            x2 = (cx + w / 2.0 - pad_x) / scale
            y2 = (cy + h / 2.0 - pad_y) / scale
            bx1 = int(max(0, min(round(x1), iw - 1))) + offset_x
            by1 = int(max(0, min(round(y1), ih - 1))) + offset_y
            bx2 = int(max(0, min(round(x2), iw - 1))) + offset_x
            by2 = int(max(0, min(round(y2), ih - 1))) + offset_y
            cid = int(class_ids[i])
            label = self.class_names[cid] if 0 <= cid < len(self.class_names) else "Object"
            elements.append(
                TextElement(
                    index=order_idx,
                    text=label,
                    confidence=float(scores[i]),
                    bbox=(bx1, by1, bx2, by2),
                    center=((bx1 + bx2) // 2, (by1 + by2) // 2),
                    control_type="Object",
                    source="onnx",
                )
            )
        return elements
