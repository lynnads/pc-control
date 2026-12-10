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
                    return self._collect(auto, region, hwnd, max_depth, max_elements, timeout_seconds)
            except Exception:
                return []
        try:
            return self._collect(auto, region, hwnd, max_depth, max_elements, timeout_seconds)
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
    ) -> list[TextElement]:
        root = auto.ControlFromHandle(hwnd) if hwnd else auto.GetForegroundControl()
        if root is None:
            return []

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

                if ctrl_type_name in INTERACTIVE_CONTROL_TYPES and not is_offscreen and is_enabled:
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
                            raw_name = str(getattr(ctrl, "Name", "") or "").strip()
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
