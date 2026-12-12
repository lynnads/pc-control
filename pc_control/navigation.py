"""Multi-level spatial topology routing and scale-mapped closed-loop navigation.

Three cooperating layers:
- Macro: a std-library `heapq` Dijkstra weighted directed graph (`TopologyGraph`) loaded
  from JSON/YAML with `mtime`-based hot reload and nearest-landmark snapping.
- Meso: a proportional minimap mapper with optional inverted Y axis (`MinimapMapper`),
  tolerant HUD coordinate-text parsing (`parse_coordinate_text`), and a hysteresis-based
  normal-direction unstick loop.
- Micro: near-field dynamic target locking via HSV connected-components / template / text.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import heapq
import json
import math
from pathlib import Path
import re
import threading
import time
from typing import Any

from PIL import Image

from pc_control.vision import (
    LocalOCR,
    TextElement,
    crop_roi,
    find_hsv_centroid,
    find_text_matches,
    match_template,
)


# --------------------------------------------------------------------------- #
# 1. HUD coordinate text parsing (OCR-noise tolerant)
# --------------------------------------------------------------------------- #
_FULLWIDTH_TRANSLATION = str.maketrans(
    {
        "（": "(",
        "）": ")",
        "［": "[",
        "］": "]",
        "【": "[",
        "】": "]",
        "，": ",",
        "：": ":",
        "；": ";",
        "／": "/",
        "　": " ",
        "＋": "+",
        "－": "-",
        "·": ".",
    }
)

# OCR-confusable characters that may appear inside a numeric coordinate token.
_OCR_DIGIT_MAP = str.maketrans({"O": "0", "o": "0", "I": "1", "l": "1", "|": "1", "S": "5", "s": "5"})

# A coordinate number token may contain real digits plus common OCR confusables.
_NUM_TOKEN = r"[0-9OolISs|.]+"
_NUM_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")


def _to_number(token: str) -> float | None:
    """Convert a (possibly OCR-noisy) numeric token to `float`, or `None` if not numeric.

    Confusable letters are only repaired when the token already contains at least one real
    digit, so ordinary words such as `Close` / `Online` can never be turned into numbers.
    """
    raw = token.strip()
    if not raw:
        return None
    if not any(ch.isdigit() for ch in raw):
        return None
    cleaned = raw.translate(_OCR_DIGIT_MAP)
    if not _NUM_RE.match(cleaned):
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def parse_coordinate_text(text: str) -> tuple[float, float] | None:
    """Parse a 2D logical coordinate pair `(x, y)` from HUD/minimap OCR text.

    Handles standard forms (`(120, 85)`, `120,85`, `120 / 85`, `120:85`, `X: 45.5 Y: 90`,
    `[300, 405]`), full-width punctuation, and OCR digit confusions inside coordinate
    tokens (`O/o -> 0`, `l/I/| -> 1`, `S/s -> 5`). Returns `(float(x), float(y))` or `None`.
    """
    if not text or not str(text).strip():
        return None
    normalized = str(text).translate(_FULLWIDTH_TRANSLATION)

    pair = _parse_labeled_pair(normalized)
    if pair is not None:
        return pair
    pair = _parse_grouped_pair(normalized)
    if pair is not None:
        return pair
    return _parse_separator_pair(normalized)


def _parse_labeled_pair(text: str) -> tuple[float, float] | None:
    """Handle `X: 45 Y: 90` / `x=45,y=90` style labelled coordinates."""
    m_x = re.search(r"(?<![A-Za-z])[xX]\s*[:=]?\s*(" + _NUM_TOKEN + ")", text)
    m_y = re.search(r"(?<![A-Za-z])[yY]\s*[:=]?\s*(" + _NUM_TOKEN + ")", text)
    if not m_x or not m_y:
        return None
    x = _to_number(m_x.group(1))
    y = _to_number(m_y.group(1))
    if x is None or y is None:
        return None
    return (x, y)


def _parse_grouped_pair(text: str) -> tuple[float, float] | None:
    """Handle bracketed/grouped coordinates like `(120, 85)` or `[300, 405]`."""
    for match in re.finditer(r"[\(\[]([^\)\]]{1,48})[\)\]]", text):
        inner = match.group(1).strip()
        if not inner:
            continue
        parts = [p for p in re.split(r"\s*[,;:/]\s*|\s+", inner) if p]
        if len(parts) < 2:
            continue
        x = _to_number(parts[0])
        y = _to_number(parts[1])
        if x is not None and y is not None:
            return (x, y)
    return None


def _parse_separator_pair(text: str) -> tuple[float, float] | None:
    """Handle bare `120,85` / `120 / 85` / `120:85` pairs bounded by non-word characters."""
    match = re.search(
        r"(?<![0-9A-Za-z])(" + _NUM_TOKEN + r")\s*[,;:/]\s*(" + _NUM_TOKEN + r")(?![0-9A-Za-z])",
        text,
    )
    if not match:
        return None
    x = _to_number(match.group(1))
    y = _to_number(match.group(2))
    if x is None or y is None:
        return None
    return (x, y)


# --------------------------------------------------------------------------- #
# 2. Proportionally scaled minimap mapper (with optional inverted Y)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class MapCalibration:
    """Scale calibration linking a logical world space to a minimap sub-region."""

    world_width: float
    world_height: float
    minimap_roi: tuple[float, float, float, float]  # (rx1, ry1, rx2, ry2) in [0.0, 1.0]
    coord_roi: tuple[float, float, float, float] | None = None
    invert_y: bool = False  # True if logical Y=0 is at the bottom of the minimap
    origin_x: float = 0.0
    origin_y: float = 0.0


class MinimapMapper:
    """Bidirectional proportional mapping between world coordinates and client pixels."""

    def __init__(self, calibration: MapCalibration) -> None:
        self.calibration = calibration
        if float(calibration.world_width) <= 0 or float(calibration.world_height) <= 0:
            raise ValueError("world_width and world_height must be positive")
        rx1, ry1, rx2, ry2 = (float(v) for v in calibration.minimap_roi)
        if not (0.0 <= rx1 < rx2 <= 1.0 and 0.0 <= ry1 < ry2 <= 1.0):
            raise ValueError(f"Invalid minimap_roi {calibration.minimap_roi!r}")

    def _geometry(
        self, client_size: tuple[int, int]
    ) -> tuple[float, float, float, float]:
        rx1, ry1, rx2, ry2 = (float(v) for v in self.calibration.minimap_roi)
        cw = max(1, int(client_size[0]))
        ch = max(1, int(client_size[1]))
        mx1 = rx1 * cw
        my1 = ry1 * ch
        span_x = max(1.0, (rx2 - rx1) * cw - 1.0)
        span_y = max(1.0, (ry2 - ry1) * ch - 1.0)
        return mx1, my1, span_x, span_y

    def world_to_client_pixel(
        self,
        wx: float,
        wy: float,
        client_size: tuple[int, int],
    ) -> tuple[int, int]:
        """Convert logical world coordinate `(wx, wy)` into client-area pixel `(px, py)`."""
        cal = self.calibration
        mx1, my1, span_x, span_y = self._geometry(client_size)
        u = min(1.0, max(0.0, (float(wx) - cal.origin_x) / float(cal.world_width)))
        v_norm = min(1.0, max(0.0, (float(wy) - cal.origin_y) / float(cal.world_height)))
        v = (1.0 - v_norm) if cal.invert_y else v_norm
        px = int(round(mx1 + u * span_x))
        py = int(round(my1 + v * span_y))
        return px, py

    def client_pixel_to_world(
        self,
        px: float,
        py: float,
        client_size: tuple[int, int],
    ) -> tuple[float, float]:
        """Inverse linear mapping from client-area pixel `(px, py)` to logical `(wx, wy)`."""
        cal = self.calibration
        mx1, my1, span_x, span_y = self._geometry(client_size)
        u = min(1.0, max(0.0, (float(px) - mx1) / span_x))
        v = min(1.0, max(0.0, (float(py) - my1) / span_y))
        v_norm = (1.0 - v) if cal.invert_y else v
        wx = cal.origin_x + u * float(cal.world_width)
        wy = cal.origin_y + v_norm * float(cal.world_height)
        return wx, wy


# --------------------------------------------------------------------------- #
# 3. Macro topology graph + heapq Dijkstra routing
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class MapNode:
    """A named navigation region with an optional calibration and landmark set."""

    node_id: str
    name: str = ""
    calibration: MapCalibration | None = None
    landmarks: dict[str, tuple[float, float]] = field(default_factory=dict)
    tags: tuple[str, ...] = ()


@dataclass(frozen=True)
class RouteEdge:
    """A directed transition between two map nodes."""

    source: str
    target: str
    cost: float = 1.0
    transition_type: str = "click_text"  # "click_text" | "click_template" | "hotkey" | "waypoint"
    payload: dict[str, Any] = field(default_factory=dict)


def _calibration_from_dict(raw: Any) -> MapCalibration | None:
    if not isinstance(raw, dict):
        return None
    try:
        minimap_roi = tuple(float(v) for v in raw.get("minimap_roi", (0.0, 0.0, 1.0, 1.0)))
        coord_roi_raw = raw.get("coord_roi")
        coord_roi = tuple(float(v) for v in coord_roi_raw) if coord_roi_raw else None
        return MapCalibration(
            world_width=float(raw["world_width"]),
            world_height=float(raw["world_height"]),
            minimap_roi=minimap_roi,  # type: ignore[arg-type]
            coord_roi=coord_roi,  # type: ignore[arg-type]
            invert_y=bool(raw.get("invert_y", False)),
            origin_x=float(raw.get("origin_x", 0.0)),
            origin_y=float(raw.get("origin_y", 0.0)),
        )
    except (TypeError, ValueError, KeyError):
        return None


def _node_from_dict(raw: dict[str, Any]) -> MapNode:
    landmarks: dict[str, tuple[float, float]] = {}
    raw_landmarks = raw.get("landmarks") or {}
    if isinstance(raw_landmarks, dict):
        for name, value in raw_landmarks.items():
            try:
                landmarks[str(name)] = (float(value[0]), float(value[1]))
            except (TypeError, ValueError, IndexError):
                continue
    tags_raw = raw.get("tags") or ()
    tags = tuple(str(t) for t in tags_raw) if isinstance(tags_raw, (list, tuple)) else ()
    return MapNode(
        node_id=str(raw["node_id"]),
        name=str(raw.get("name", "")),
        calibration=_calibration_from_dict(raw.get("calibration")),
        landmarks=landmarks,
        tags=tags,
    )


def _edge_from_dict(raw: dict[str, Any]) -> RouteEdge:
    payload = raw.get("payload") or {}
    return RouteEdge(
        source=str(raw["source"]),
        target=str(raw["target"]),
        cost=float(raw.get("cost", 1.0)),
        transition_type=str(raw.get("transition_type", "click_text")),
        payload=dict(payload) if isinstance(payload, dict) else {},
    )


class TopologyGraph:
    """Weighted directed navigation graph with `mtime` hot reload and landmark snapping."""

    def __init__(
        self,
        nodes: dict[str, MapNode] | None = None,
        edges: list[RouteEdge] | None = None,
        source_path: str | Path | None = None,
    ) -> None:
        self.nodes: dict[str, MapNode] = dict(nodes or {})
        self.edges: list[RouteEdge] = list(edges or [])
        self.source_path: Path | None = Path(source_path) if source_path is not None else None
        self._adj: dict[str, list[RouteEdge]] = {}
        self._mtime_ns: int | None = None
        # Guards nodes/edges/_adj against the concurrent hot-reload performed by the
        # scheduler's worker threads (BUG-12).
        self._lock = threading.RLock()
        self._rebuild()
        self._record_mtime()

    # --- construction helpers ---
    def _rebuild(self) -> None:
        with self._lock:
            adjacency: dict[str, list[RouteEdge]] = {node_id: [] for node_id in self.nodes}
            for edge in self.edges:
                adjacency.setdefault(edge.source, []).append(edge)
                self.nodes.setdefault(edge.source, MapNode(node_id=edge.source))
                self.nodes.setdefault(edge.target, MapNode(node_id=edge.target))
                adjacency.setdefault(edge.target, [])
            self._adj = adjacency

    def _record_mtime(self) -> None:
        if self.source_path is not None and self.source_path.exists():
            self._mtime_ns = self.source_path.stat().st_mtime_ns

    @classmethod
    def from_file(cls, path: str | Path) -> "TopologyGraph":
        """Load a JSON or YAML graph config into a `TopologyGraph`."""
        config_path = Path(path)
        if not config_path.exists():
            raise FileNotFoundError(f"World graph config not found: {path}")
        text = config_path.read_text(encoding="utf-8")
        if config_path.suffix.lower() in {".yaml", ".yml"}:
            import yaml

            data = yaml.safe_load(text) or {}
        else:
            data = json.loads(text) if text.strip() else {}
        if not isinstance(data, dict):
            raise ValueError("World graph config must be a JSON/YAML object")
        return cls._from_data(data, source_path=config_path)

    @classmethod
    def _from_data(cls, data: dict[str, Any], source_path: Path | None = None) -> "TopologyGraph":
        raw_nodes = data.get("nodes") or {}
        nodes: dict[str, MapNode] = {}
        if isinstance(raw_nodes, dict):
            for node_id, raw in raw_nodes.items():
                if not isinstance(raw, dict):
                    continue
                merged = dict(raw)
                merged.setdefault("node_id", node_id)
                nodes[str(node_id)] = _node_from_dict(merged)
        elif isinstance(raw_nodes, list):
            for raw in raw_nodes:
                if isinstance(raw, dict) and raw.get("node_id"):
                    node = _node_from_dict(raw)
                    nodes[node.node_id] = node

        edges: list[RouteEdge] = []
        for raw in data.get("edges") or []:
            if not isinstance(raw, dict) or "source" not in raw or "target" not in raw:
                continue
            edge = _edge_from_dict(raw)
            edges.append(edge)
            if bool(raw.get("bidirectional", False)):
                edges.append(
                    RouteEdge(
                        source=edge.target,
                        target=edge.source,
                        cost=edge.cost,
                        transition_type=edge.transition_type,
                        payload=dict(edge.payload),
                    )
                )
        return cls(nodes=nodes, edges=edges, source_path=source_path)

    def reload_if_modified(self) -> bool:
        """Reload nodes/edges in-place when the source file `mtime` changed; return changed?"""
        with self._lock:
            if self.source_path is None or not self.source_path.exists():
                return False
            current_mtime = self.source_path.stat().st_mtime_ns
            if self._mtime_ns is not None and current_mtime == self._mtime_ns:
                return False
            reloaded = TopologyGraph.from_file(self.source_path)
            self.nodes = reloaded.nodes
            self.edges = reloaded.edges
            self._rebuild()
            self._mtime_ns = current_mtime
            return True

    def plan_route(self, start_node: str, goal_node: str) -> list[RouteEdge]:
        """Standard-library `heapq` Dijkstra shortest path between two nodes."""
        with self._lock:
            if start_node not in self.nodes:
                raise KeyError(start_node)
            if goal_node not in self.nodes:
                raise KeyError(goal_node)
            if start_node == goal_node:
                return []
            for edge in self.edges:
                if float(edge.cost) < 0:
                    raise ValueError(f"Negative edge cost {edge.cost!r} is not allowed")

            dist: dict[str, float] = {start_node: 0.0}
            prev: dict[str, RouteEdge] = {}
            counter = 0
            heap: list[tuple[float, int, str]] = [(0.0, counter, start_node)]
            settled: set[str] = set()

            while heap:
                cur_dist, _seq, node = heapq.heappop(heap)
                if node in settled:
                    continue
                settled.add(node)
                if node == goal_node:
                    break
                for edge in self._adj.get(node, ()):
                    nxt = edge.target
                    if nxt in settled:
                        continue
                    candidate = cur_dist + float(edge.cost)
                    if candidate < dist.get(nxt, math.inf):
                        dist[nxt] = candidate
                        prev[nxt] = edge
                        counter += 1
                        heapq.heappush(heap, (candidate, counter, nxt))

            if goal_node not in prev:
                raise LookupError(f"No directed path from {start_node!r} to {goal_node!r}")

            route: list[RouteEdge] = []
            cursor = goal_node
            while cursor != start_node:
                edge = prev[cursor]
                route.append(edge)
                cursor = edge.source
            route.reverse()
            return route

    def snap_nearest_landmark(
        self,
        node_id: str,
        pos: tuple[float, float],
    ) -> tuple[str, tuple[float, float], float] | None:
        """Return `(landmark_name, (lx, ly), distance)` for the closest landmark, or `None`."""
        with self._lock:
            node = self.nodes.get(node_id)
            if node is None or not node.landmarks:
                return None
            best_name: str | None = None
            best_pos: tuple[float, float] | None = None
            best_dist = math.inf
            for name, landmark in node.landmarks.items():
                dist = math.hypot(
                    float(landmark[0]) - float(pos[0]), float(landmark[1]) - float(pos[1])
                )
                if dist < best_dist:
                    best_dist = dist
                    best_name = name
                    best_pos = (float(landmark[0]), float(landmark[1]))
            if best_name is None or best_pos is None:
                return None
            return (best_name, best_pos, best_dist)


# --------------------------------------------------------------------------- #
# 4. Closed-loop navigation controller with normal-direction unstick
# --------------------------------------------------------------------------- #
@dataclass
class NavigationGoal:
    """A navigation objective: reach `target_node` and optionally a precise world position."""

    target_node: str
    target_pos: tuple[float, float] | None = None
    arrival_radius: float = 5.0
    open_minimap_hotkey: list[str] = field(default_factory=list)
    close_panel_hotkey: list[str] = field(default_factory=list)
    dynamic_target: dict[str, Any] | None = None


@dataclass
class NavigationStepResult:
    """Outcome of one `NavigationController.step` evaluation."""

    status: str  # TRANSITION | MOVING | UNSTICKING | LOCKING_TARGET | ARRIVED | STUCK_ABORT | WAIT_COORD
    action: dict[str, Any] | None = None
    current_node: str = ""
    current_pos: tuple[float, float] | None = None
    remaining_hops: int = 0
    message: str = ""


class NavigationController:
    """Closed-loop navigator: macro routing, meso scale mapping, and normal-direction unstick."""

    def __init__(
        self,
        graph: TopologyGraph,
        stuck_timeout_sec: float = 4.0,
        stuck_min_delta: float = 1.0,
        unstick_offset_px: int = 80,
        max_unstick_attempts: int = 3,
    ) -> None:
        self.graph = graph
        self.stuck_timeout_sec = float(stuck_timeout_sec)
        self.stuck_min_delta = float(stuck_min_delta)
        self.unstick_offset_px = int(unstick_offset_px)
        self.max_unstick_attempts = int(max_unstick_attempts)
        self.unstick_attempts = 0
        self._anchor_pos: tuple[float, float] | None = None
        self._anchor_time: float | None = None

    def reset(self) -> None:
        """Clear hysteresis anchors and unstick counters (used on route interruption)."""
        self.unstick_attempts = 0
        self._anchor_pos = None
        self._anchor_time = None

    def step(
        self,
        current_node: str,
        goal: NavigationGoal,
        image: Image.Image,
        elements: list[TextElement],
        ocr: LocalOCR | None = None,
        observed_pos: tuple[float, float] | None = None,
        now: float | None = None,
    ) -> NavigationStepResult:
        """Evaluate one navigation tick and return the next action to take."""
        self.graph.reload_if_modified()
        # Default to the monotonic clock: a literal 0.0 never advances, so the stuck
        # timeout could never elapse for callers that omit `now` (BUG-12).
        cur_now = time.monotonic() if now is None else float(now)

        if current_node != goal.target_node:
            return self._transition_step(current_node, goal, image, elements)
        return self._intra_node_step(current_node, goal, image, elements, ocr, observed_pos, cur_now)

    # --- macro layer: cross-node transitions ---
    def _transition_step(
        self,
        current_node: str,
        goal: NavigationGoal,
        image: Image.Image,
        elements: list[TextElement],
    ) -> NavigationStepResult:
        edges = self.graph.plan_route(current_node, goal.target_node)
        if not edges:
            return NavigationStepResult("ARRIVED", None, current_node, None, 0, "already at goal")
        edge = edges[0]
        action: dict[str, Any] | None = None
        message = f"transition {edge.source} -> {edge.target} via {edge.transition_type}"

        if edge.transition_type == "hotkey":
            keys = [str(k) for k in edge.payload.get("keys", [])]
            action = {"kind": "hotkey", "keys": keys}
        elif edge.transition_type == "click_text":
            query = str(edge.payload.get("query", ""))
            matches = find_text_matches(elements, query) if query else []
            if matches:
                action = {
                    "kind": "click_point",
                    "point": matches[0].center,
                    "clicks": 1,
                    "button": "left",
                }
        elif edge.transition_type == "click_template":
            template = edge.payload.get("template")
            if template:
                hits = match_template(
                    image,
                    template,
                    threshold=float(edge.payload.get("threshold", 0.85)),
                    max_results=1,
                    roi=edge.payload.get("roi"),
                )
                if hits:
                    action = {
                        "kind": "click_point",
                        "point": hits[0].center,
                        "clicks": 1,
                        "button": "left",
                    }
        elif edge.transition_type == "waypoint":
            node = self.graph.nodes.get(current_node)
            raw_pos = edge.payload.get("pos")
            if node is not None and node.calibration is not None and raw_pos is not None:
                mapper = MinimapMapper(node.calibration)
                point = mapper.world_to_client_pixel(
                    float(raw_pos[0]), float(raw_pos[1]), image.size
                )
                action = {"kind": "click_point", "point": point, "clicks": 1, "button": "left"}

        return NavigationStepResult(
            "TRANSITION", action, current_node, None, len(edges), message
        )

    # --- meso/micro layer: intra-node scale navigation, unstick, and target lock ---
    def _intra_node_step(
        self,
        current_node: str,
        goal: NavigationGoal,
        image: Image.Image,
        elements: list[TextElement],
        ocr: LocalOCR | None,
        observed_pos: tuple[float, float] | None,
        now: float,
    ) -> NavigationStepResult:
        if goal.target_pos is None:
            if goal.dynamic_target:
                return self._lock_target_result(current_node, goal, image, elements, None)
            return NavigationStepResult("ARRIVED", None, current_node, None, 0, "no target_pos")

        node = self.graph.nodes.get(current_node)
        pos = observed_pos if observed_pos is not None else self._resolve_observed_pos(
            node, image, elements, ocr
        )
        if pos is None:
            return NavigationStepResult("WAIT_COORD", None, current_node, None, 0, "no coordinate")

        tx, ty = float(goal.target_pos[0]), float(goal.target_pos[1])
        dist = math.hypot(tx - pos[0], ty - pos[1])

        if dist <= float(goal.arrival_radius):
            self.reset()
            return self._lock_target_result(current_node, goal, image, elements, pos)

        return self._move_or_unstick(current_node, goal, image, node, pos, (tx, ty), now)

    def _lock_target_result(
        self,
        current_node: str,
        goal: NavigationGoal,
        image: Image.Image,
        elements: list[TextElement],
        pos: tuple[float, float] | None,
    ) -> NavigationStepResult:
        if not goal.dynamic_target:
            return NavigationStepResult("ARRIVED", None, current_node, pos, 0, "arrived")
        target = self._lock_dynamic_target(goal.dynamic_target, image, elements)
        if target is None:
            return NavigationStepResult("LOCKING_TARGET", None, current_node, pos, 0, "locking")
        action = {
            "kind": "click_point",
            "point": target.center,
            "clicks": 1,
            "button": "left",
        }
        return NavigationStepResult("ARRIVED", action, current_node, pos, 0, "dynamic target locked")

    def _lock_dynamic_target(
        self,
        dynamic_target: dict[str, Any],
        image: Image.Image,
        elements: list[TextElement],
    ) -> TextElement | None:
        spec = dynamic_target.get("hsv")
        if isinstance(spec, dict):
            found = find_hsv_centroid(
                image,
                tuple(spec["lower"]),
                tuple(spec["upper"]),
                min_area=int(spec.get("min_area", 16)),
                roi=spec.get("roi"),
            )
            if found is not None:
                return found
        if dynamic_target.get("template"):
            hits = match_template(
                image,
                dynamic_target["template"],
                threshold=float(dynamic_target.get("threshold", 0.85)),
                max_results=1,
                roi=dynamic_target.get("roi"),
            )
            if hits:
                return hits[0]
        if dynamic_target.get("text"):
            matches = find_text_matches(elements, str(dynamic_target["text"]))
            if matches:
                return matches[0]
        return None

    def _move_or_unstick(
        self,
        current_node: str,
        goal: NavigationGoal,
        image: Image.Image,
        node: MapNode | None,
        pos: tuple[float, float],
        target: tuple[float, float],
        now: float,
    ) -> NavigationStepResult:
        if (
            self._anchor_pos is None
            or math.hypot(pos[0] - self._anchor_pos[0], pos[1] - self._anchor_pos[1])
            >= self.stuck_min_delta
        ):
            self._anchor_pos = pos
            self._anchor_time = now
            self.unstick_attempts = 0
        elif self._anchor_time is not None and (now - self._anchor_time) >= self.stuck_timeout_sec:
            self.unstick_attempts += 1
            self._anchor_time = now
            if self.unstick_attempts > self.max_unstick_attempts:
                return NavigationStepResult(
                    "STUCK_ABORT", None, current_node, pos, 0, "max unstick attempts exceeded"
                )
            return self._build_unstick_result(current_node, pos, target, node, image)

        if node is None or node.calibration is None:
            return NavigationStepResult(
                "WAIT_COORD", None, current_node, pos, 0, "node lacks calibration"
            )
        mapper = MinimapMapper(node.calibration)
        point = mapper.world_to_client_pixel(target[0], target[1], image.size)
        action = {"kind": "click_point", "point": point, "clicks": 1, "button": "left"}
        return NavigationStepResult("MOVING", action, current_node, pos, 0, "moving")

    def _build_unstick_result(
        self,
        current_node: str,
        pos: tuple[float, float],
        target: tuple[float, float],
        node: MapNode | None,
        image: Image.Image,
    ) -> NavigationStepResult:
        invert_y = bool(node.calibration.invert_y) if node and node.calibration else False
        vx = target[0] - pos[0]
        vy = target[1] - pos[1]
        sy_dir = -vy if invert_y else vy
        norm = math.hypot(vx, sy_dir)
        if norm <= 1e-9:
            nx_dir, ny_dir = 0.0, 0.0
        else:
            nx_dir = vx / norm
            ny_dir = sy_dir / norm
        # Perpendicular (normal) direction of the screen-space forward vector.
        perp_x = -ny_dir
        perp_y = nx_dir
        sign = 1.0 if (self.unstick_attempts % 2 == 1) else -1.0

        cx = image.width // 2
        cy = image.height // 2
        ux = cx + sign * self.unstick_offset_px * perp_x
        uy = cy + sign * self.unstick_offset_px * perp_y
        ux = int(round(min(max(ux, 8), max(8, image.width - 9))))
        uy = int(round(min(max(uy, 8), max(8, image.height - 9))))
        action = {"kind": "click_point", "point": (ux, uy), "clicks": 1, "button": "left"}
        return NavigationStepResult("UNSTICKING", action, current_node, pos, 0, "normal offset unstick")

    def _resolve_observed_pos(
        self,
        node: MapNode | None,
        image: Image.Image,
        elements: list[TextElement],
        ocr: LocalOCR | None,
    ) -> tuple[float, float] | None:
        texts: list[str] = []
        if ocr is not None and node is not None and node.calibration is not None:
            coord_roi = node.calibration.coord_roi
            if coord_roi is not None:
                texts.extend(self._ocr_roi_texts(ocr, image, coord_roi))
        texts.extend(el.text for el in elements)
        for text in texts:
            parsed = parse_coordinate_text(text)
            if parsed is not None:
                return parsed
        return None

    @staticmethod
    def _ocr_roi_texts(
        ocr: LocalOCR,
        image: Image.Image,
        roi: tuple[float, float, float, float],
    ) -> list[str]:
        """Run OCR on a local ROI, tolerating the double-parameter test OCR stub."""
        try:
            els = ocr.detect(image, min_confidence=0.5, roi=roi)
        except TypeError:
            cropped, (ox, oy) = crop_roi(image, roi)
            els = ocr.detect(cropped, min_confidence=0.5)
            els = [
                replace(
                    el,
                    bbox=(el.bbox[0] + ox, el.bbox[1] + oy, el.bbox[2] + ox, el.bbox[3] + oy),
                    center=(el.center[0] + ox, el.center[1] + oy),
                )
                for el in els
            ]
        return [el.text for el in els]
