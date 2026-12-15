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
    ) -> list[TextElement]:
        """Run OCR on a PIL RGB image and return indexed TextElement items."""
        engine = self._ensure_engine()
        arr = np.array(image)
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
                    bbox=(x1, y1, x2, y2),
                    center=(cx, cy),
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


def match_template(
    image: Image.Image,
    template: Image.Image | str | Path,
    threshold: float = 0.85,
    max_results: int = 10,
) -> list[TextElement]:
    """Locate occurrences of a template icon inside `image` via normalized cross-correlation."""
    needle_img = (
        Image.open(template).convert("RGB")
        if isinstance(template, (str, Path))
        else template.convert("RGB")
    )
    haystack = cv2.cvtColor(np.array(image.convert("RGB")), cv2.COLOR_RGB2BGR)
    needle = cv2.cvtColor(np.array(needle_img), cv2.COLOR_RGB2BGR)

    th, tw = needle.shape[:2]
    ih, iw = haystack.shape[:2]
    if th <= 0 or tw <= 0 or th > ih or tw > iw:
        return []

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
        x2, y2 = x1 + tw, y1 + th
        cx, cy = x1 + tw // 2, y1 + th // 2
        box = (x1, y1, x2, y2)
        if any(
            _bbox_iou(box, prev.bbox) > 0.3
            or (abs(cx - prev.center[0]) < min_dist_x and abs(cy - prev.center[1]) < min_dist_y)
            for prev in kept
        ):
            continue
        kept.append(
            TextElement(
                index=len(kept) + 1,
                text="Template",
                confidence=score,
                bbox=box,
                center=(cx, cy),
                control_type="Icon",
                source="template",
            )
        )
        if len(kept) >= max_results:
            break
    return kept


def find_text_matches(
    elements: list[TextElement],
    query: str,
    exact: bool = False,
) -> list[TextElement]:
    """Filter UI/OCR elements matching query (case-insensitive) and rank exact/smaller cells first."""
    q = query.strip().lower()
    if not q:
        return []
    if exact:
        matched = [el for el in elements if el.text.strip().lower() == q]
    else:
        matched = [el for el in elements if q in el.text.lower()]

    def _sort_key(el: TextElement) -> tuple[int, int, float, int]:
        x1, y1, x2, y2 = el.bbox
        area = max(1, (x2 - x1) * (y2 - y1))
        is_exact = 0 if el.text.strip().lower() == q else 1
        return (is_exact, area, -el.confidence, el.index)

    return sorted(matched, key=_sort_key)


_SOURCE_COLORS_BGR: dict[str, tuple[int, int, int]] = {
    "uia": (40, 220, 80),
    "ocr": (0, 200, 255),
    "template": (220, 60, 220),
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
        if not resolved_key:
            raise ValueError(
                "Missing API key. Set PC_CONTROL_API_KEY or OPENAI_API_KEY in environment."
            )
        client_kwargs: dict[str, Any] = {"api_key": resolved_key, "base_url": resolved_url}
        raw_timeout = os.getenv("PC_CONTROL_TIMEOUT")
        if raw_timeout is not None:
            try:
                parsed_timeout = float(raw_timeout)
                if parsed_timeout > 0:
                    client_kwargs["timeout"] = parsed_timeout
            except ValueError:
                pass
        elif self.is_reasoning_model:
            client_kwargs["timeout"] = 60.0
        self._client = OpenAI(**client_kwargs)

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
    ) -> dict[str, Any]:
        """Ask the VLM/LLM to choose the next GUI action given the current screen."""
        ocr_summary = _format_elements_summary(
            elements,
            monitor,
            include_coords=self.text_only,
        )
        recent_history = "\n".join(history[-6:]) if history else "(None)"

        coord_hint = (
            f"Screen size: {monitor.width}x{monitor.height}; "
            "Coordinate space: normalized 0..1000 (ALWAYS prefer click_element [id] when listed)"
        )
        user_text = (
            f"Goal: {task}\n"
            f"{coord_hint}\n"
            f"Recent actions:\n{recent_history}\n\n"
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
