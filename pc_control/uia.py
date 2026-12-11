"""Windows UI Automation (UIA) interactive control tree detector."""

from __future__ import annotations

from collections import deque
import sys
import time
from typing import Any

from pc_control.screen import MonitorInfo
from pc_control.vision import TextElement

INTERACTIVE_CONTROL_TYPES: frozenset[str] = frozenset(
    {
        "ButtonControl",
        "EditControl",
        "MenuItemControl",
        "TabItemControl",
        "HyperlinkControl",
        "CheckBoxControl",
        "RadioButtonControl",
        "ListItemControl",
        "ComboBoxControl",
        "TreeItemControl",
        "SliderControl",
        "DataItemControl",
    }
)


class UIAutomationDetector:
    """Extract clickable/editable UI controls from Windows UI Automation tree."""

    def detect(
        self,
        region: MonitorInfo,
        hwnd: int | None = None,
        max_depth: int = 8,
        max_elements: int = 120,
        timeout_seconds: float = 0.8,
        include_text: bool = False,
    ) -> list[TextElement]:
        """Collect interactive controls within `region` using a time-bounded BFS."""
        if sys.platform != "win32":
            return []
        try:
            import uiautomation as auto
        except ImportError:
            return []

        initializer = getattr(auto, "UIAutomationInitializerInThread", None)
        if initializer is not None:
            try:
                with initializer(debug=False):
                    return self._collect(
                        auto, region, hwnd, max_depth, max_elements, timeout_seconds, include_text=include_text
                    )
            except Exception:
                return []
        try:
            return self._collect(
                auto, region, hwnd, max_depth, max_elements, timeout_seconds, include_text=include_text
            )
        except Exception:
            return []

    def _collect(
        self,
        auto: Any,
        region: MonitorInfo,
        hwnd: int | None,
        max_depth: int,
        max_elements: int,
        timeout_seconds: float,
        include_text: bool = False,
    ) -> list[TextElement]:
        root = auto.ControlFromHandle(hwnd) if hwnd else auto.GetForegroundControl()
        if root is None:
            return []

        allowed_types = (
            INTERACTIVE_CONTROL_TYPES | {"TextControl"} if include_text else INTERACTIVE_CONTROL_TYPES
        )

        deadline = time.monotonic() + max(0.05, timeout_seconds)
        region_area = max(1, region.width * region.height)
        value_prop_id = getattr(getattr(auto, "PropertyId", None), "ValueValueProperty", 30045)
        elements: list[TextElement] = []
        queue: deque[tuple[Any, int]] = deque([(root, 0)])
        idx = 1

        while queue and len(elements) < max_elements:
            if time.monotonic() >= deadline:
                break
            ctrl, depth = queue.popleft()

            try:
                ctrl_type_name = str(getattr(ctrl, "ControlTypeName", "") or "")
                is_offscreen = bool(getattr(ctrl, "IsOffscreen", False))
                is_enabled = bool(getattr(ctrl, "IsEnabled", True))

                if ctrl_type_name in allowed_types and not is_offscreen and is_enabled:
                    raw_name = str(getattr(ctrl, "Name", "") or "").strip()
                    if ctrl_type_name == "TextControl" and not raw_name:
                        rect = None
                    else:
                        rect = ctrl.BoundingRectangle
                    if rect is not None:
                        x1 = max(0, int(rect.left) - region.left)
                        y1 = max(0, int(rect.top) - region.top)
                        x2 = min(region.width, int(rect.right) - region.left)
                        y2 = min(region.height, int(rect.bottom) - region.top)
                        w = x2 - x1
                        h = y2 - y1
                        if w >= 4 and h >= 4 and (w * h) <= 0.9 * region_area:
                            short_type = ctrl_type_name.removesuffix("Control") or "Control"
                            val_label = ""
                            if ctrl_type_name in {"EditControl", "ComboBoxControl"} and hasattr(
                                ctrl, "GetPropertyValue"
                            ):
                                try:
                                    raw_val = ctrl.GetPropertyValue(value_prop_id)
                                except Exception:
                                    raw_val = None
                                if isinstance(raw_val, str):
                                    val_str = raw_val.strip()
                                    if (
                                        val_str
                                        and "\n" not in val_str
                                        and "\r" not in val_str
                                        and len(val_str) <= 120
                                    ):
                                        val_label = val_str
                            label = val_label or raw_name or short_type
                            elements.append(
                                TextElement(
                                    index=idx,
                                    text=label,
                                    confidence=1.0,
                                    bbox=(x1, y1, x2, y2),
                                    center=((x1 + x2) // 2, (y1 + y2) // 2),
                                    control_type=short_type,
                                    source="uia",
                                )
                            )
                            idx += 1

                if depth < max_depth:
                    for child in ctrl.GetChildren():
                        if time.monotonic() >= deadline:
                            break
                        queue.append((child, depth + 1))
            except Exception:
                continue

        return elements

    def element_at_point(
        self,
        x: int,
        y: int,
        region: MonitorInfo | None = None,
    ) -> tuple[TextElement | None, str | None]:
        """Inspect the UIA control at physical screen point (x, y).

        Returns (element, edit_value) where `element` has a readable label (or None
        if no meaningful text label exists so callers can fall back to OCR/template),
        and `edit_value` holds the current string value when inside an Edit/ComboBox.
        """
        if sys.platform != "win32":
            return None, None
        try:
            import uiautomation as auto
        except ImportError:
            return None, None

        initializer = getattr(auto, "UIAutomationInitializerInThread", None)
        if initializer is not None:
            try:
                with initializer(debug=False):
                    return self._inspect_point(auto, x, y, region)
            except Exception:
                return None, None
        try:
            return self._inspect_point(auto, x, y, region)
        except Exception:
            return None, None

    def _inspect_point(
        self,
        auto: Any,
        x: int,
        y: int,
        region: MonitorInfo | None = None,
    ) -> tuple[TextElement | None, str | None]:
        ctrl = auto.ControlFromPoint(int(x), int(y))
        if ctrl is None:
            return None, None

        value_prop_id = getattr(getattr(auto, "PropertyId", None), "ValueValueProperty", 30045)
        reg_left = region.left if region is not None else 0
        reg_top = region.top if region is not None else 0
        region_area = max(1, region.width * region.height) if region is not None else None

        edit_value: str | None = None
        chosen: TextElement | None = None
        cur: Any = ctrl

        for _depth in range(4):
            if cur is None:
                break
            try:
                ctrl_type_name = str(getattr(cur, "ControlTypeName", "") or "")
                is_offscreen = bool(getattr(cur, "IsOffscreen", False))
                is_enabled = bool(getattr(cur, "IsEnabled", True))
                raw_name = str(getattr(cur, "Name", "") or "").strip()

                val_label = ""
                if ctrl_type_name in {"EditControl", "ComboBoxControl"} and hasattr(cur, "GetPropertyValue"):
                    try:
                        raw_val = cur.GetPropertyValue(value_prop_id)
                    except Exception:
                        raw_val = None
                    if isinstance(raw_val, str):
                        if edit_value is None:
                            edit_value = raw_val
                        val_str = raw_val.strip()
                        if val_str and "\n" not in val_str and "\r" not in val_str and len(val_str) <= 120:
                            val_label = val_str

                if chosen is None and not is_offscreen and is_enabled:
                    is_candidate = ctrl_type_name in INTERACTIVE_CONTROL_TYPES or bool(raw_name)
                    if is_candidate:
                        rect = getattr(cur, "BoundingRectangle", None)
                        if rect is not None:
                            bx1 = int(rect.left) - reg_left
                            by1 = int(rect.top) - reg_top
                            bx2 = int(rect.right) - reg_left
                            by2 = int(rect.bottom) - reg_top
                            if region is not None:
                                bx1 = max(0, bx1)
                                by1 = max(0, by1)
                                bx2 = min(region.width, bx2)
                                by2 = min(region.height, by2)
                            w = bx2 - bx1
                            h = by2 - by1
                            area_ok = region_area is None or (w * h) <= 0.9 * region_area
                            if w >= 4 and h >= 4 and area_ok:
                                label = val_label or raw_name
                                if label and len(label) <= 120:
                                    short_type = ctrl_type_name.removesuffix("Control") or "Control"
                                    chosen = TextElement(
                                        index=1,
                                        text=label,
                                        confidence=1.0,
                                        bbox=(bx1, by1, bx2, by2),
                                        center=((bx1 + bx2) // 2, (by1 + by2) // 2),
                                        control_type=short_type,
                                        source="uia",
                                    )
            except Exception:
                pass

            if chosen is not None and edit_value is not None:
                break
            try:
                cur = cur.GetParentControl() if hasattr(cur, "GetParentControl") else None
            except Exception:
                break

        return chosen, edit_value
