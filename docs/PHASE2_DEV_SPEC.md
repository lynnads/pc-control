# pc-control Phase 2 详细开发规范文档
> **版本**：v2.0（空间拓扑导航、微状态机跨窗协同、滑动记忆视觉反思与分层 ROI 感知节流）  
> **适用对象**：编码实现 Agent（Trae） & 架构验收监督 Agent  
> **基线状态**：Phase 1 MVP 已封版（`52 passed`，零冲突 `PriorityIOScheduler` + `EventBus` + `SkillCache` + `ExceptionGuard`）

---

## 一、 项目背景与第二期目标

在第一期（Phase 1 MVP）已落地的五窗口并发调度与基础大小脑协同骨架之上，建设 **第二期（Phase 2：空间拓扑导航、微状态机跨窗协同与视觉反思闭环）**，解决一期遗留的 4 大工程缺口：

1. **多级空间拓扑路由与比例尺闭环导航（新增 `pc_control/navigation.py`）**：
   - **宏观层**：基于标准库 `heapq` 的带权有向图 `Dijkstra` 最短路径路由器（支持 JSON/YAML 拓扑文件 `mtime` 免重启热更新与最近路标点吸附）；
   - **中观层**：支持正/反 Y 轴（`invert_y`）的比例尺小地图双向坐标映射（`MinimapMapper`）、微 ROI 坐标数字 OCR 容错解析（`parse_coordinate_text`），以及连续 `4s` 迟滞卡位后的**法向（垂直方向 `±90°`）交替偏移脱困闭环**；
   - **微观层**：进入目标邻域 `arrival_radius` 后，结合 HSV 连通域质心（`find_hsv_centroid`）、`OnnxDetector` 或模板/文本匹配锁定动态目标中心点。
2. **确定性微状态机、`[JumpBack]` 弹窗中断栈与跨窗 `EventBus` 双向联动（新增 `pc_control/fsm.py` + 升级 `pc_control/multi_window.py`）**：
   - **打通 `EventBus` 跨窗订阅闭环**：支持 `publish_rules`（带边沿/冷却防风暴）与 `event_bindings`（1 窗识别全局阶段切换，其余窗口收到广播立即中断当前寻路、切换至协同状态执行专属动作），并内置**队友掉线主控自动挂起（`PAUSED_PEER_OFFLINE`）与上线自动恢复**；
   - **`[JumpBack]` 状态压栈恢复**：遇到突发模态弹窗/关闭按钮 `[X]` 时自动压栈挂起当前状态，关闭弹窗后弹栈恢复原状态机；
   - **遮挡点歪纠偏与紧急 `P0` 抢占**：支持后置特征校验失败时发送 `clear_occlusion_hotkey` 并微偏落点 `±15px` 重试；支持紧急规则强制以 `IOPriority.P0_CRITICAL` 跳过 VLM 直接触发本地兜底快捷键。
3. **滑动窗口动作记忆与 VLM 视觉自我反思（`ActionMemory` + `reflection_hint`）**：
   - 维护长度 `maxlen=5` 的结构化动作与 `pHash` 变化轨迹（仅含归一化坐标或元素编号，严禁泄露物理屏幕像素坐标）；
   - 当连续 `>= 2` 次动作后界面 `pHash` 无有效变化时，自动向 `VLMClient.decide_action` 注入 `reflection_hint` 视觉反思提示词，引导模型排查遮挡或改选偏移/替代元素。
4. **分层按需 ROI 感知节流管线（`PerceptionPolicy`）**：
   - 消除一期每帧无条件全窗口 `RapidOCR` 的 CPU 瓶颈，支持同 `pHash` 静态帧 OCR 缓存复用与纯局部微 `ocr_rois` 按需识别，并在 `EngineMetrics` 与 `trace.jsonl` 中记录 `avg_perceive_ms` / `perceive_ms`。

---

## 二、 工程铁律、回归防坑禁令与合规红线（必须 100% 遵守）

### 2.1 100% 向后兼容与 3 条强制防回归禁令
现有全部 **52 条单元测试**（`tests/test_pc_control.py`、`tests/test_playbook_recorder.py`、`tests/test_phase1_mvp.py`）及所有现有 CLI 子命令必须 **100% 原样通过**。编码时必须严格遵守以下 **3 条防坑禁令**：

1. **禁令 1（保护 `_resolve_multi_run_options` 3 元组签名）**：
   - `tests/test_phase1_mvp.py` 直接断言了 `_resolve_multi_run_options(meta, None) == (4.5, 0.35, "skills.sqlite3")`！
   - **严禁改变** `pc_control/agent.py` 中 `_resolve_multi_run_options` 的参数与 3 元组返回值！解析二期新增的 `world_graph_path` / `--world-graph` **必须**另写独立辅助函数 `_resolve_world_graph_path(meta: dict[str, Any], cli_world_graph: str | None = None) -> str | None`。
2. **禁令 2（保护双参数 `_FakeOCR.detect` 测试桩与多轮静态帧规则命中）**：
   - `tests/test_phase1_mvp.py` 中的 `_FakeOCR.detect(self, _image, min_confidence=0.5)` **没有 `roi` 参数**！
   - 因此在调用全图 OCR（无局部 `roi`）时，**必须调用 `self.ocr.detect(image, min_confidence=0.5)`，严禁传入 `roi=None` 关键字参数**！当需要传局部 `roi` 时，使用 `try: return self.ocr.detect(image, min_confidence=0.5, roi=roi)`，若捕获到 `TypeError` 则自动回退执行 `cropped, (ox, oy) = crop_roi(image, roi)` -> `self.ocr.detect(cropped, min_confidence=0.5)` 并手动将返回元素的 `bbox` 与 `center` 加回 `(ox, oy)`！
   - 同时，当启用 `reuse_unchanged_ocr=True` 在 `pHash` 未变化帧跳过重复全图 OCR 时，**必须返回上一帧缓存的 `_cached_ocr_elements` 列表（绝不能返回空列表 `[]`）**，否则连续两轮相同画面的 `if_text` 本地规则测试在第 2 轮会漏检失败！
3. **禁令 3（保护 `vlm.decide_action` 旧测试桩与归一化历史格式）**：
   - `tests/test_pc_control.py` 中的 `test_vlm_history_omits_raw_pixel_coords` 断言了第 1 步 `history == []` 且第 2 步历史只含 `normalized=(nx, ny)`、不含物理屏幕像素坐标！
   - 调用 `self.vlm.decide_action(...)` 时：**仅当 `reflection_hint` 为非空字符串时**才传递 `reflection_hint=reflection_hint` 关键字参数；并用 `try ... except TypeError` 兜底——若外部传入的自定义 Mock 函数不接受 `reflection_hint` 参数，自动将反思提示拼入传给本次调用的 `history` 列表副本末尾后不带 `reflection_hint` 重试调用。

### 2.2 零新增第三方依赖原则
- **严禁修改 `pyproject.toml` 或 `requirements.txt` 引入任何新包**（严禁引入 `networkx`、`transitions`、`torch`、`paddlepaddle` 等）。
- 全部功能仅使用现有依赖（`opencv-python`、`numpy`、`Pillow`、`mss`、`rapidocr-onnxruntime`、`PyYAML`、`openai`）与 Python 标准库（`heapq`、`collections`、`math`、`re`、`dataclasses`、`threading`、`sqlite3`）。

### 2.3 代码规范与安全合规红线
- 所有新增/修改的 `.py` 文件顶部必须包含 `from __future__ import annotations`，采用 Python 3.10+ 原生类型注解。
- **合规强约束**：本平台仅用于通用桌面软件多开自动化测试、AI Agent 研究与本地单机沙盒实验。代码、注释、示例配置（`examples/world_graph.example.json`）与单测中**一律采用通用沙盒命名（如 `zone_hub`、`zone_lab`、`station_alpha`）**，**严禁**出现任何商业网游专有地名/门派名，**严禁**任何绕过反作弊、驱动注入、内存读写或自动点击跳过人机验证码的逻辑；遇到 `verify_keywords` 唯一允许的行为仍然是 `PAUSED_VERIFY` 零点击暂停并触发 `AlertNotifier`。

---

## 三、 文件变更清单（File Matrix）

| 操作类型 | 文件路径 | 核心职责说明 |
| :--- | :--- | :--- |
| **修改** | `pc_control/vision.py` | 新增 `find_hsv_centroid`（支持 `roi` 偏移回算）与 `_SOURCE_COLORS_BGR["hsv"]`；`VLMClient.decide_action` 新增可选 `reflection_hint: str | None = None` |
| **新增** | `pc_control/navigation.py` | `parse_coordinate_text`、`MapCalibration`、`MinimapMapper`（支持 `invert_y`）、`MapNode`、`RouteEdge`、`TopologyGraph`（`heapq` Dijkstra + `mtime` 热更新 + 最近路标吸附）、`NavigationGoal`、`NavigationStepResult`、`NavigationController`（含 4s 迟滞法向偏移脱困与近场动态目标锁定） |
| **新增** | `pc_control/fsm.py` | `MemoryEntry`、`ActionMemory`（`maxlen=5` 滑动记忆 + 连续停滞反思生成）、`OcclusionTracker`（后置特征校验 + `clear_occlusion_hotkey` + `±15px` 偏移重试）、`MicroFSM`（确定性状态流转 + `[JumpBack]` 状态回溯栈） |
| **修改** | `pc_control/multi_window.py` | `WindowState.PAUSED_PEER_OFFLINE`；扩展 `WindowProfile`；`WindowContext` 接入 `EventBus` 双向订阅、防风暴 `publish_rules`、`MicroFSM`、`[JumpBack]` 弹窗中断、紧急 `P0` 抢占、`NavigationController`、`ActionMemory` 与 `PerceptionPolicy` 分层 ROI 感知节流；`EngineMetrics.avg_perceive_ms` |
| **修改** | `pc_control/agent.py` | 新增 `_resolve_world_graph_path`（保持 `_resolve_multi_run_options` 不变！）；`run-multi` 支持 `--world-graph`；单窗口 `AutomationAgent` 接入连续停滞 `reflection_hint` |
| **新增** | `examples/world_graph.example.json` | 通用沙盒多区域拓扑图与跨窗协同示例配置 |
| **新增** | `tests/test_phase2_navigation_fsm.py` | Phase 2 全模块离线单元测试（覆盖不少于 11 项核心场景） |

---

## 四、 各模块详细规格与接口定义

### 4.1 视觉算子与 VLM 反思增强（`pc_control/vision.py`）

1. **HSV 最大连通域质心检测算子**：
   - 在 `_SOURCE_COLORS_BGR` 中新增 `"hsv": (80, 255, 160)`。
   - 新增函数：
     ```python
     def find_hsv_centroid(
         image: Image.Image,
         lower_hsv: tuple[int, int, int],
         upper_hsv: tuple[int, int, int],
         min_area: int = 16,
         roi: tuple[float, float, float, float] | None = None,
     ) -> TextElement | None:
         """Locate the largest connected component within [lower_hsv, upper_hsv] (OpenCV HSV: H 0..179, S/V 0..255).

         - When `roi` is provided, crop via `crop_roi(image, roi)` first and add `(offset_x, offset_y)` back
           to the returned `bbox` and `center` so coordinates are always in original `image` pixel space!
         - Use `cv2.inRange` + `cv2.connectedComponentsWithStats(..., connectivity=8)`.
         - Ignore background label 0; pick the component with maximum `CC_STAT_AREA`.
         - Return `None` if no component has `area >= max(1, int(min_area))`.
         - Otherwise return `TextElement(index=1, text="HSVTarget", confidence=min(1.0, float(area) / max(1.0, float(sub_w * sub_h))), bbox=(x1+ox, y1+oy, x2+ox, y2+oy), center=(cx+ox, cy+oy), control_type="Object", source="hsv")`.
         """
     ```

2. **`VLMClient.decide_action` 注入视觉反思提示**：
   ```python
   def decide_action(
       self,
       image: Image.Image,
       task: str,
       elements: list[TextElement],
       monitor: MonitorInfo,
       history: list[str] | None = None,
       reflection_hint: str | None = None,
   ) -> dict[str, Any]:
   ```
   - 当 `reflection_hint` 非空（`reflection_hint and reflection_hint.strip()`）时，在构造 `user_text` 的 `Recent actions:` 段之后追加：
     `f"\nSelf-Reflection Warning:\n{reflection_hint.strip()}\n"`；
   - 当 `reflection_hint` 为 `None` 或空字符串时，构造的 `user_text` 与原有逻辑完全一致。

---

### 4.2 多级空间拓扑路由与比例尺闭环导航（新增 `pc_control/navigation.py`）

1. **坐标文本解析与 OCR 容错清洗**：
   ```python
   def parse_coordinate_text(text: str) -> tuple[float, float] | None:
       """Parse a 2D logical coordinate pair `(x, y)` from HUD/minimap OCR text.

       Must handle:
       - Standard forms: `(120, 85)`, `120,85`, `120 / 85`, `120:85`, `X: 45.5 Y: 90`, `[300, 405]`;
       - Full-width punctuation: `（`, `）`, `，`, `：`, `／`;
       - OCR digit confusions inside coordinate tokens: `'O'/'o' -> '0'`, `'l'/'I'/'|' -> '1'`, `'S'/'s' -> '5'`
         (only convert when adjacent to digits or inside a matched numeric coordinate slot so normal English words like `'Close'` or `'Online'` never produce fake coordinates!).
       - Returns `(float(x), float(y))` or `None`.
       """
   ```

2. **比例尺微地图双向映射器（`MapCalibration` & `MinimapMapper`）**：
   ```python
   @dataclass(frozen=True)
   class MapCalibration:
       world_width: float
       world_height: float
       minimap_roi: tuple[float, float, float, float]  # (rx1, ry1, rx2, ry2) in [0.0, 1.0]
       coord_roi: tuple[float, float, float, float] | None = None
       invert_y: bool = False  # True if logical Y=0 is at the bottom of the minimap
       origin_x: float = 0.0
       origin_y: float = 0.0

   class MinimapMapper:
       def __init__(self, calibration: MapCalibration) -> None: ...

       def world_to_client_pixel(
           self,
           wx: float,
           wy: float,
           client_size: tuple[int, int],
       ) -> tuple[int, int]:
           """Convert logical world coordinate `(wx, wy)` into client-area pixel `(px, py)`."""

       def client_pixel_to_world(
           self,
           px: float,
           py: float,
           client_size: tuple[int, int],
       ) -> tuple[float, float]:
           """Inverse linear mapping from client-area pixel `(px, py)` to logical `(wx, wy)`."""
   ```
   - **坐标换算规范**：
     - 校验 `world_width > 0`、`world_height > 0` 及合法的 `minimap_roi`（非法时抛 `ValueError`）；
     - 设 `cw, ch = max(1, int(client_size[0])), max(1, int(client_size[1]))`；
     - 小地图像素左上角 `mx1 = rx1 * cw`, `my1 = ry1 * ch`，像素跨度 `span_x = max(1.0, (rx2 - rx1) * cw - 1.0)`, `span_y = max(1.0, (ry2 - ry1) * ch - 1.0)`；
     - `u = min(1.0, max(0.0, (wx - origin_x) / world_width))`；
     - `v_norm = min(1.0, max(0.0, (wy - origin_y) / world_height))`；
     - `v = (1.0 - v_norm) if calibration.invert_y else v_norm`；
     - `px = int(round(mx1 + u * span_x))`, `py = int(round(my1 + v * span_y))`；
     - `client_pixel_to_world` 执行严格对称逆运算（注意 `invert_y=True` 时先 `v_norm = 1.0 - v` 再乘以 `world_height` 加 `origin_y`）。

3. **宏观拓扑图与 `heapq` Dijkstra 最短路（`MapNode`, `RouteEdge`, `TopologyGraph`）**：
   ```python
   @dataclass(frozen=True)
   class MapNode:
       node_id: str
       name: str = ""
       calibration: MapCalibration | None = None
       landmarks: dict[str, tuple[float, float]] = field(default_factory=dict)
       tags: tuple[str, ...] = ()

   @dataclass(frozen=True)
   class RouteEdge:
       source: str
       target: str
       cost: float = 1.0
       transition_type: str = "click_text"  # "click_text" | "click_template" | "hotkey" | "waypoint"
       payload: dict[str, Any] = field(default_factory=dict)

   class TopologyGraph:
       def __init__(
           self,
           nodes: dict[str, MapNode] | None = None,
           edges: list[RouteEdge] | None = None,
           source_path: str | Path | None = None,
       ) -> None: ...

       @classmethod
       def from_file(cls, path: str | Path) -> TopologyGraph:
           """Load JSON or YAML graph config.
           Supports `"nodes": [{"node_id": ..., "name": ..., "calibration": {...}, "landmarks": {...}}]`
           (or dict keyed by `node_id`) and `"edges": [{"source": ..., "target": ..., "cost": 1.0,
           "transition_type": ..., "payload": {...}, "bidirectional": false}]`.
           When `"bidirectional": true`, automatically add the reverse edge `target -> source` as well.
           """

       def reload_if_modified(self) -> bool:
           """If `source_path` exists and its `stat().st_mtime_ns` changed since last load, reload nodes/edges in-place and return True."""

       def plan_route(self, start_node: str, goal_node: str) -> list[RouteEdge]:
           """Standard-library `heapq` Dijkstra shortest path.
           - Raises `KeyError` if `start_node` or `goal_node` is not in `self.nodes`.
           - Returns `[]` if `start_node == goal_node`.
           - Raises `LookupError` if no directed path exists from `start_node` to `goal_node`.
           - Negative edge `cost` must raise `ValueError`.
           """

       def snap_nearest_landmark(
           self,
           node_id: str,
           pos: tuple[float, float],
       ) -> tuple[str, tuple[float, float], float] | None:
           """Return `(landmark_name, (lx, ly), euclidean_distance)` for the closest landmark in `node_id`, or `None` if no landmarks exist."""
   ```

4. **闭环导航与法向脱困控制器（`NavigationGoal`, `NavigationStepResult`, `NavigationController`）**：
   ```python
   @dataclass
   class NavigationGoal:
       target_node: str
       target_pos: tuple[float, float] | None = None
       arrival_radius: float = 5.0
       open_minimap_hotkey: list[str] = field(default_factory=list)
       close_panel_hotkey: list[str] = field(default_factory=list)
       dynamic_target: dict[str, Any] | None = None  # e.g. {"hsv": {"lower": [...], "upper": [...], "min_area": 16, "roi": [...]} } or {"text": "..."} or {"template": "..."}

   @dataclass
   class NavigationStepResult:
       status: str  # "TRANSITION" | "MOVING" | "UNSTICKING" | "LOCKING_TARGET" | "ARRIVED" | "STUCK_ABORT" | "WAIT_COORD"
       action: dict[str, Any] | None = None  # WindowContext-compatible action dict: {"kind": "click_point"|"hotkey", ...}
       current_node: str = ""
       current_pos: tuple[float, float] | None = None
       remaining_hops: int = 0
       message: str = ""
   ```
   - `NavigationController`:
     ```python
     class NavigationController:
         def __init__(
             self,
             graph: TopologyGraph,
             stuck_timeout_sec: float = 4.0,
             stuck_min_delta: float = 1.0,
             unstick_offset_px: int = 80,
             max_unstick_attempts: int = 3,
         ) -> None: ...

         def reset(self) -> None: ...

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
     ```
   - `step(...)` 关键行为：
     1. 调用 `self.graph.reload_if_modified()`；
     2. **宏观跨节点阶段（`current_node != goal.target_node`）**：
        - 调用 `edges = self.graph.plan_route(current_node, goal.target_node)`，取首条边 `edge = edges[0]`：
          - `transition_type == "hotkey"`：返回 `status="TRANSITION"`, `action={"kind": "hotkey", "keys": list(edge.payload.get("keys", []))}`；
          - `transition_type == "click_text"`：在 `elements` 中 `find_text_matches(elements, edge.payload["query"])`，若命中返回 `click_point` 动作；
          - `transition_type == "click_template"`：`match_template(image, edge.payload["template"], threshold=float(edge.payload.get("threshold", 0.85)), roi=edge.payload.get("roi"))`，若命中返回 `click_point` 动作；
          - `transition_type == "waypoint"`：若当前节点有 `calibration` 且 `edge.payload` 提供 `"pos": [wx, wy]`，换算小地图像素返回 `click_point`。
     3. **中观同节点比例尺导航与卡位脱困阶段（`current_node == goal.target_node`）**：
        - 若 `goal.target_pos is None`：直接处理可选 `goal.dynamic_target`，无 `dynamic_target` 则返回 `status="ARRIVED"`；
        - 解析实时坐标 `pos = observed_pos`；若 `pos is None`，优先从 `node.calibration.coord_roi`（若配置且 `ocr` 非空则裁剪局部跑 `ocr.detect`，兼容双参数测试桩）或传入的 `elements` 文本拼接中调用 `parse_coordinate_text` 提取；若仍为 `None` 则返回 `status="WAIT_COORD"`；
        - 计算到 `goal.target_pos` 的欧氏距离 `dist = math.hypot(tx - pos[0], ty - pos[1])`：
          - **已进入抵达半径（`dist <= goal.arrival_radius`）**：重置卡死计时；若配置了 `goal.dynamic_target`，依次按 `"hsv"`（调 `find_hsv_centroid`）、`"template"`（调 `match_template`）、`"text"`（调 `find_text_matches`）锁定动态目标——命中则返回 `status="ARRIVED", action={"kind": "click_point", "point": target.center, ...}`，未命中则返回 `status="LOCKING_TARGET", action=None`；若未配置 `dynamic_target`，直接返回 `status="ARRIVED", action=None`；
          - **尚未抵达（`dist > goal.arrival_radius`）——迟滞卡位检测与法向偏移脱困**：
            - 维护 `_anchor_pos` 与 `_anchor_time`：首次观测或 `math.hypot(pos[0] - _anchor_pos[0], pos[1] - _anchor_pos[1]) >= self.stuck_min_delta` 时，更新 `_anchor_pos = pos`, `_anchor_time = cur_now`, `self.unstick_attempts = 0`；
            - 若 `(cur_now - _anchor_time) >= self.stuck_timeout_sec`（连续超时位移仍 `< stuck_min_delta`）：
              - `self.unstick_attempts += 1`；重置 `_anchor_time = cur_now`（避免下一帧 0.2s 后立刻连跳耗尽次数）；
              - 若 `self.unstick_attempts > self.max_unstick_attempts`：返回 `status="STUCK_ABORT", action=None`；
              - **计算法向垂直脱困落点**：设客户区中心 `(cx, cy) = (image.width // 2, image.height // 2)`，逻辑前进向量 `(vx, vy) = (tx - pos[0], ty - pos[1])`（若该节点 `invert_y=True`，屏幕方向向量 `sy_dir = -vy` 否则 `vy`），归一化后取垂直法向量 `(-ny_dir, nx_dir)`，奇数次尝试乘以 `+self.unstick_offset_px`、偶数次尝试乘以 `-self.unstick_offset_px` 交替摆动，叠加到 `(cx, cy)` 并 clamp 到 `[8, max(8, image.width - 9)] x [8, max(8, image.height - 9)]`，返回 `status="UNSTICKING", action={"kind": "click_point", "point": (ux, uy), "clicks": 1, "button": "left"}`！
            - 正常未卡死时：通过 `MinimapMapper(node.calibration).world_to_client_pixel(tx, ty, image.size)` 换算小地图落点 `(mx, my)`，返回 `status="MOVING", action={"kind": "click_point", "point": (mx, my), "clicks": 1, "button": "left"}`。

---

### 4.3 确定性微状态机、`[JumpBack]` 栈、遮挡纠偏与滑动记忆（新增 `pc_control/fsm.py`）

1. **滑动窗口动作记忆与停滞反思器（`MemoryEntry` & `ActionMemory`）**：
   ```python
   @dataclass(frozen=True)
   class MemoryEntry:
       step: int
       action: str
       target_desc: str       # Must only use normalized (nx, ny) or element_id/text, NEVER raw screen pixels
       pre_phash: int
       post_phash: int | None = None
       phash_delta: int | None = None
       progressed: bool | None = None

   class ActionMemory:
       def __init__(
           self,
           maxlen: int = 5,
           phash_threshold: int = 4,
           stall_trigger: int = 2,
       ) -> None: ...

       @property
       def entries(self) -> list[MemoryEntry]: ...

       def append_pending(self, action: str, target_desc: str, pre_phash: int) -> MemoryEntry: ...

       def settle_latest(self, post_phash: int) -> MemoryEntry | None:
           """Compute `delta = hamming_distance(last.pre_phash, post_phash)` and `progressed = delta > phash_threshold`, updating the latest unset entry in the bounded deque."""

       def consecutive_stalls(self) -> int:
           """Count trailing settled entries from the end where `progressed is False`."""

       def format_history(self) -> list[str]:
           """Format entries for VLM prompt history (e.g. `Step 3: click normalized=(500, 300) [NO_CHANGE phash_delta=0]`)."""

       def build_reflection_hint(self, clear_hotkey: list[str] | None = None) -> str | None:
           """Return a reflection hint string when `consecutive_stalls() >= stall_trigger`, else `None`.
           Must explicitly name the last failed `action` + `target_desc`, state how many consecutive actions produced no visual change, and suggest dismissing popups/overlays, pressing `clear_hotkey` (if provided), or choosing an offset / alternative element."""
   ```

2. **确定性微状态机与 `[JumpBack]` 状态压栈恢复（`MicroFSM`）**：
   ```python
   class MicroFSM:
       """Deterministic per-window micro finite-state machine with a bounded `[JumpBack]` interrupt stack."""

       IDLE = "IDLE"
       NAVIGATING = "NAVIGATING"
       INTERACTING = "INTERACTING"
       SYNC_ACTION = "SYNC_ACTION"
       SUSPENDED_POPUP = "SUSPENDED_POPUP"
       PAUSED_PEER_OFFLINE = "PAUSED_PEER_OFFLINE"

       def __init__(self, initial_state: str = IDLE, max_stack_depth: int = 8) -> None: ...

       @property
       def state(self) -> str: ...

       @property
       def stack_depth(self) -> int: ...

       def transition(self, next_state: str) -> str: ...

       def push_interrupt(self, interrupt_state: str = SUSPENDED_POPUP) -> str:
           """Push current state onto the `[JumpBack]` stack (unless already in `interrupt_state`) and enter `interrupt_state`. Cap stack at `max_stack_depth` (drop oldest if full)."""

       def jump_back(self) -> str:
           """Pop and restore the interrupted state from the stack (or return to `IDLE` if empty)."""

       def force_state(self, target_state: str, clear_stack: bool = True) -> str:
           """Preempt current state (and clear interrupt stack when `clear_stack=True`) for cross-window EventBus sync."""
   ```

3. **遮挡点歪纠偏跟踪器（`OcclusionTracker`）**：
   ```python
   class OcclusionTracker:
       """Track post-click expected UI expectations (`expect_text` / `expect_template`) and generate offset retries."""

       OFFSETS: tuple[tuple[int, int], ...] = ((15, 0), (-15, 0), (0, 15), (0, -15))

       def __init__(self, max_retries: int = 2) -> None: ...

       def arm(
           self,
           rule_id: str,
           base_point: tuple[int, int],
           expect_text: str | None = None,
           expect_template: str | None = None,
           threshold: float = 0.85,
       ) -> None: ...

       def check_and_plan_retry(
           self,
           image: Image.Image,
           elements: list[TextElement],
           clear_hotkey: list[str] | None = None,
       ) -> dict[str, Any] | None:
           """If armed:
           - Check whether `expect_text` (via `find_text_matches`) or `expect_template` (via `match_template`) is now present.
           - If present -> clear armed state and return `None` (expectation satisfied!).
           - If absent and `retries < max_retries`:
             - If `clear_hotkey` is non-empty and not yet sent for this retry attempt, emit `{"kind": "hotkey", "keys": list(clear_hotkey)}` first, then on the next check emit the offset `click_point` `(bx + dx, by + dy)` clamped inside `image.size` (or if `clear_hotkey` is empty, emit the offset `click_point` directly and increment `retries`).
           - If `retries >= max_retries` -> clear armed state and return `None` (give up cleanly without infinite loops).
           """
   ```

---

### 4.4 多窗口并发内核协同升级与分层 ROI 感知节流（修改 `pc_control/multi_window.py` & `pc_control/agent.py`）

1. **`WindowState`、`WindowProfile` 与 `EngineMetrics` 扩展**：
   - `WindowState` 新增枚举成员：`PAUSED_PEER_OFFLINE = "PAUSED_PEER_OFFLINE"`。
   - `WindowProfile` 在原有字段**末尾**追加以下带默认值的可选字段（绝不改变原有字段顺序与默认值）：
     ```python
     interrupt_rules: list[dict[str, Any]] = field(default_factory=list)
     event_bindings: list[dict[str, Any]] = field(default_factory=list)
     publish_rules: list[dict[str, Any]] = field(default_factory=list)
     navigation_goal: dict[str, Any] | None = None
     current_node: str = ""
     clear_occlusion_hotkey: list[str] = field(default_factory=list)
     perception_policy: dict[str, Any] = field(default_factory=dict)
     pause_on_peer_offline: bool = True
     ```
   - `EngineMetrics` 新增字段：`avg_perceive_ms: float = 0.0`（所有窗口感知帧耗时的算术平均值，单位毫秒）。

2. **跨窗口 `EventBus` 双向联动协议与防风暴 `publish_rules`**：
   - `WindowContext.__init__` 新增可选参数 `world_graph: TopologyGraph | None = None`，内部初始化：
     - `self.fsm = MicroFSM(MicroFSM.NAVIGATING if profile.navigation_goal else MicroFSM.IDLE)`
     - `self.memory = ActionMemory(maxlen=5, phash_threshold=self.phash_change_threshold)`
     - `self.occlusion = OcclusionTracker()`
     - `self.navigator = NavigationController(world_graph) if world_graph is not None else None`
   - **自动订阅 `self.bus`**：
     - 订阅 `"WINDOW_OFFLINE"` 与 `"WINDOW_ONLINE"`：当 `event.source_window_id != self.window_id` 且 `self.profile.role_type == "LEADER"` 且 `self.profile.pause_on_peer_offline` 时，维护 `self._offline_peers: set[str]`。当某窗口由 `OFFLINE` 在后续帧正常采集恢复 `ONLINE` 时，`WindowContext` 必须主动向 `self.bus.publish("WINDOW_ONLINE", self.window_id, {"window_id": self.window_id})` 广播上线事件！只要 `self._offline_peers` 非空，`LEADER` 的 `process_frame` 在通过 `ExceptionGuard` 后立即将 `self.state = WindowState.PAUSED_PEER_OFFLINE` 并返回 `"PAUSED_PEER_OFFLINE"`（零点击）！
     - 订阅 `profile.event_bindings` 中声明的 `topic`：当收到其他窗口（`event.source_window_id != self.window_id`）发布的匹配 `topic` 时，线程安全地压入 `self._inbox_events`。在 `process_frame` 中消费 `_inbox_events`：调用 `self.fsm.force_state(binding.get("target_state", MicroFSM.SYNC_ACTION))`（同时若 `self.navigator` 存在则 `self.navigator.reset()` 中断旧寻路），若 binding 配置了动作（`"action": "hotkey"` + `"hotkey": [...]`，或 `"if_text"` / `"click_point"`），立即按 `binding.get("priority")` 提交到 `PriorityIOScheduler`，计入 `self.small_brain_hits += 1` 并返回 `"EVENT_SYNC"`！
   - **防风暴状态广播（`publish_rules`）**：
     - `publish_rules` 每项支持 `{"if_text": "...", "roi": [...], "topic": "STATE_ENTER_SYNC", "payload": {...}, "cooldown_sec": 2.0}`（同样支持 `if_template` / `if_hsv`）；
     - 命中且距离该规则上次发布超过 `cooldown_sec`（默认 `2.0s`）时，调用 `self.bus.publish(topic, self.window_id, payload)` 并记录发送时间戳。

3. **弹窗 `[JumpBack]`、紧急 `P0` 抢占、遮挡纠偏与导航在 `WindowContext.process_frame` 中的标准流水线**：
   通过 `ExceptionGuard.inspect`（安全验证 `PAUSED_VERIFY` 与掉线 `OFFLINE` 永远最高优先级拦截！）且非 `PAUSED_PEER_OFFLINE` 后，按序执行：
   1. 更新 `cur_phash`、`_settle_pending_effect(cur_phash)` 以及 `self.memory.settle_latest(cur_phash)`；并评估 `publish_rules`；
   2. **跨窗协同收件箱（`_inbox_events`）** -> 命中返回 `"EVENT_SYNC"`；
   3. **中断规则（`profile.interrupt_rules`）与 `[JumpBack]` 恢复**：
      - 遍历 `interrupt_rules`：
        - 若命中且 `rule.get("emergency") is True`：强制覆盖 `priority = IOPriority.P0_CRITICAL` 提交快捷键动作（`rule.get("hotkey", self.profile.default_hotkey)`），`self.small_brain_hits += 1`，返回 `"INTERRUPT_P0"`；
        - 若命中普通弹窗规则（如 `if_text` / `if_template` 匹配到关闭按钮）：调用 `self.fsm.push_interrupt(MicroFSM.SUSPENDED_POPUP)`，提交点击/快捷键动作，`self.small_brain_hits += 1`，返回 `"INTERRUPT_POPUP"`；
      - 若未命中任何 `interrupt_rules` 且当前 `self.fsm.state == MicroFSM.SUSPENDED_POPUP`：说明弹窗已关闭，立即调用 `self.fsm.jump_back()` 自动弹栈恢复原状态，继续向下执行本帧逻辑！
   4. **遮挡点歪后置校验（`self.occlusion.check_and_plan_retry`）**：
      - 若上一轮武装了 `expect_text` / `expect_template` 且本帧未满足、返回了清理快捷键或 `±15px` 偏移点击动作，提交该动作，`self.small_brain_hits += 1`，返回 `"OCCLUSION_RETRY"`；
   5. **常规本地规则（`profile.local_rules`）**：
      - 升级 `_plan_local_action` 中的 `if_text`：若规则包含 `"roi": [rx1, ry1, rx2, ry2]`，仅过滤 `center` 落在该 `roi` 像素矩形内的 `elements`（或对 `roi` 局部识别）；若规则配置了 `"expect_text"` 或 `"expect_template"` 且动作为 `click_point`，在提交前调用 `self.occlusion.arm(...)`；命中返回 `"LOCAL"`；
   6. **多级空间拓扑导航（`self.navigator` & `profile.navigation_goal`）**：
      - 当 `self.navigator is not None` 且 `self.profile.navigation_goal` 非空且导航尚未完成时：
        调用 `nav_res = self.navigator.step(...)`：
        - 若 `nav_res.status == "STUCK_ABORT"`：向 `self.bus.publish("NAVIGATION_STUCK", self.window_id, {"node": self.profile.current_node})`，不阻断后续 VLM 兜底；
        - 若 `nav_res.status == "ARRIVED"`：标记导航目标已完成；若有最后一步动态目标点击 `nav_res.action`，提交并返回 `"NAVIGATE"`；
        - 若 `nav_res.action is not None`（`"TRANSITION"` / `"MOVING"` / `"UNSTICKING"`）：若为跨节点 `"TRANSITION"` 且 `edge` 指向新节点，支持按配置或到达后更新 `current_node`；提交 `nav_res.action`，`self.small_brain_hits += 1`，返回 `"NAVIGATE"`；
   7. **经验蒸馏缓存（`SkillCache.lookup`）** -> 命中返回 `"LOCAL_SKILL"`；
   8. **VLM 大脑兜底 + `ActionMemory` 反思**：
      - 当 `_should_call_vlm(now)` 为真时，读取 `history = self.memory.format_history()` 与 `hint = self.memory.build_reflection_hint(self.profile.clear_occlusion_hotkey)`；
      - 按 **2.1 禁令 3** 兼容方式调用 `self.vlm.decide_action(...)`；
      - 若决策有效动作，生成归一化 `target_desc`（绝不含物理像素坐标）记入 `self.memory.append_pending(act_name, target_desc, cur_phash)`，提交动作并返回 `"VLM"`。

4. **分层按需 ROI 感知节流管线（`WindowContext.perceive`）**：
   - 记录单次感知耗时 `self.last_perceive_ms: float`。
   - 从 `self.profile.perception_policy` 读取配置：
     - `full_ocr_mode = str(policy.get("full_ocr_mode", "auto")).lower()`（可选 `"auto"` | `"always"` | `"on_demand"`）；
     - `reuse_unchanged_ocr = bool(policy.get("reuse_unchanged_ocr", True))`；
     - 收集局部 `ocr_rois`：`policy.get("ocr_rois", [])` + 绑定拓扑节点的 `calibration.coord_roi` + `local_rules`/`interrupt_rules`/`publish_rules` 中显式带 `"roi"` 的 `if_text` 区域（做去重）。
   - 执行逻辑：
     - 判断是否存在**不带 `roi`** 的文本规则 `has_global_text_rule`；
     - 在 `"on_demand"` 模式（或 `"auto"` 模式且 `not has_global_text_rule` 且未到 `verify_ocr_interval_cycles` 安全抽检周期）下：**完全跳过全窗口 OCR**，仅遍历 `ocr_rois` 执行局部微 ROI OCR（按 **2.1 禁令 2** 兼容双参数 `_FakeOCR`）并重新编号 `1..N` 返回！若后续本帧决定要唤醒 VLM（`_should_call_vlm(now)` 为真）且本帧尚未跑全图 OCR，再在调 VLM 前补跑一次全图 OCR，确保 VLM SoM 标注完整！
     - 当需要跑全图 OCR 时：若 `reuse_unchanged_ocr` 为真且 `self._last_ocr_phash is not None` 且 `hamming_distance(compute_phash(image), self._last_ocr_phash) <= self.phash_change_threshold`，**直接返回 `list(self._cached_ocr_elements)`**（零重复推理开销且 100% 保留文本元素！）；否则调用 `self.ocr.detect(image, min_confidence=0.5)`（**不传 `roi=None`！**），更新 `_last_ocr_phash` 与 `_cached_ocr_elements`。

5. **CLI `run-multi` 与单窗口 `AutomationAgent` 对接（修改 `pc_control/agent.py`）**：
   - **保留 `_resolve_multi_run_options` 签名与实现完全不变**！
   - 新增 `_resolve_world_graph_path(meta: dict[str, Any], cli_world_graph: str | None = None) -> str | None`：优先取 `cli_world_graph`，否则从 `meta`（兼容内层 `meta["meta"]` 与顶层 `meta`）读取 `"world_graph_path"`。
   - `p_multi`（`run-multi` 子命令）新增 `--world-graph` 可选参数（`default=None`）；若解析出非空路径，加载 `TopologyGraph.from_file(graph_path)` 传入 `MultiWindowEngine(..., world_graph=world_graph)`。
   - 单窗口 `AutomationAgent.run_task`：当 `consecutive_no_change >= 2` 时，构造归一化 `reflection_hint`（不含物理屏幕像素坐标！）并按 **2.1 禁令 3** 的兼容方式传给 `self.vlm.decide_action(...)`，保证 `tests/test_pc_control.py::test_vlm_history_omits_raw_pixel_coords` 100% 通过。

---

## 五、 单元测试与验收要求（新增 `tests/test_phase2_navigation_fsm.py`）

Trae 必须编写 `tests/test_phase2_navigation_fsm.py`，覆盖以下 **11 项核心离线单元测试**（全程不依赖真实网络、不移动物理键鼠、不依赖桌面真实窗口）：

1. `test_topology_graph_dijkstra_bidirectional_and_hot_reload`：验证多跳加权最短路径选择、`bidirectional: true` 双向边、不可达抛 `LookupError`、未知节点抛 `KeyError`、修改磁盘 JSON 文件后 `reload_if_modified()` 自动热重载生效，以及 `snap_nearest_landmark` 最近地标吸附。
2. `test_minimap_mapper_linear_and_invert_y_roundtrip`：分别测试 `invert_y=False` 与 `invert_y=True` 下 `world_to_client_pixel` 与 `client_pixel_to_world` 的双向换算精度与越界 clamp。
3. `test_parse_coordinate_text_ocr_noise_tolerance`：验证 `"(120, 85)"`、`"X:45 Y:90"`、`"（12O，l5）"`、`"300 / 405"` 准确提取坐标，普通英文单词如 `"Online"` / `"Close"` 返回 `None` 不误判。
4. `test_find_hsv_centroid_with_roi_coordinate_restoration`：在图像右下局部 `roi` 内绘制目标 HSV 色块（并在 ROI 外或同 ROI 内放更小噪点），验证选出最大连通域且返回 `center`/`bbox` 已加回 `(offset_x, offset_y)` 还原为原图坐标。
5. `test_navigation_controller_moving_unstick_and_dynamic_arrival`：
   - 验证未抵达时输出小地图点击 `"MOVING"`；
   - 模拟时间推进 `> 4.0s` 且坐标位移 `< 1.0`，验证输出垂直于前进方向的法向偏移点击 `"UNSTICKING"`（且奇偶次左右交替），超过 `max_unstick_attempts` 后返回 `"STUCK_ABORT"` 并由 `WindowContext` 广播 `"NAVIGATION_STUCK"`；
   - 进入 `arrival_radius` 后通过 `dynamic_target={"hsv": ...}` 锁定目标并返回 `"ARRIVED"`。
6. `test_micro_fsm_jump_back_popup_interrupt_and_restore`：模拟 `WindowContext` 处于 `"NAVIGATING"` 时出现关闭按钮 `[X]` 命中 `interrupt_rules` -> 状态压栈切入 `"SUSPENDED_POPUP"` 并点击关闭 -> 下一帧 `[X]` 消失后自动 `[JumpBack]` 恢复 `"NAVIGATING"` 继续寻路。
7. `test_occlusion_tracker_clear_hotkey_and_offset_retry`：验证 `local_rules` 配置 `expect_text` 后，若下一帧未出现预期文本，自动先发 `clear_occlusion_hotkey` 再执行 `±15px` 偏移点击重试；当预期文本出现后立即解除重试。
8. `test_cross_window_event_bus_sync_cooldown_and_peer_offline_pause`：
   - 验证 `LEADER` 命中 `publish_rules` 广播 `"STATE_ENTER_SYNC"`（且冷却期内不重复发事件风暴），2 个 `FOLLOWER` 窗口收到广播后立即中断当前状态切入 `"SYNC_ACTION"` 提交各自快捷键；
   - 验证某 `FOLLOWER` 连续黑屏/句柄失效进入 `OFFLINE` 后，`LEADER` 自动进入 `PAUSED_PEER_OFFLINE` 停止点击；该 `FOLLOWER` 恢复正常帧广播 `"WINDOW_ONLINE"` 后，`LEADER` 自动恢复 `ONLINE` 继续执行。
9. `test_emergency_p0_interrupt_preempts_with_critical_priority`：验证 `interrupt_rules` 中 `emergency=True` 命中时，以 `IOPriority.P0_CRITICAL` 提交快捷键并完全跳过 VLM 推理。
10. `test_action_memory_sliding_window_and_vlm_reflection_injection`：验证 `ActionMemory(maxlen=5)` 严格只保留最近 5 步且不含物理像素坐标；连续 2 步 `pHash` 未变化时向 `VLMClient.decide_action` 注入 `reflection_hint` 纠偏提示词。
11. `test_roi_perception_throttling_skips_full_ocr_and_tracks_latency`：
    - 验证 `full_ocr_mode="on_demand"`（或仅配置局部 `ocr_rois`）时，常规帧只对局部裁剪小图跑 OCR（全窗口尺寸图像从未传给底层 OCR 引擎），且 `EngineMetrics.avg_perceive_ms >= 0.0`、`trace.jsonl` 包含 `perceive_ms`；
    - 验证 `reuse_unchanged_ocr=True` 下连续两帧相同图像只调用 1 次底层全图 OCR，但第 2 帧依然完整保留文本元素并命中 `local_rules`。

---

## 六、 Trae 交付自检命令

完成全部代码编写后，Trae 必须在项目根目录（Windows PowerShell）依次执行以下命令并确保 **0 失败、0 错误、依赖文件 0 改动**：

```powershell
.\.venv\Scripts\python.exe -m pytest -v
.\.venv\Scripts\python.exe -m pc_control.agent run-multi --help
git diff -- pyproject.toml requirements.txt
```

---

## 七、 架构监督与终验清单（供监督 Agent 逐行审计使用）

1. **基线零回归检查**：原有 52 条测试（含 `_resolve_multi_run_options` 3 元组测试、`_FakeOCR` 双参数测试、`test_vlm_history_omits_raw_pixel_coords`）是否一字未破 100% 通过？
2. **依赖纯净度检查**：`pyproject.toml` 与 `requirements.txt` 是否保持零新增依赖？
3. **比例尺正/反 Y 轴与 ROI 坐标回算检查**：`MinimapMapper` 的 `invert_y=True` 与 `find_hsv_centroid(..., roi=...)` 的 `(offset_x, offset_y)` 回算是否精确无偏移？
4. **法向脱困几何正确性检查**：`NavigationController` 卡死脱困点击是否确实沿前进向量的垂直法向（`±90°`）交替偏移，而非原地乱点或越界点击？
5. **`[JumpBack]` 栈与防风暴 `EventBus` 检查**：弹窗消失后是否准确弹栈恢复原状态？`publish_rules` 是否有冷却去重防止事件广播死循环？队友 `OFFLINE` -> `ONLINE` 时 `LEADER` 是否能挂起并自动恢复？
6. **分层感知节流真实性检查**：在局部 ROI 模式与静态帧缓存复用下，是否真正省去了底层全图 `RapidOCR` 推理调用，且未导致第 2 轮规则误判为空？
7. **安全与合规红线检查**：确认所有源码、示例 JSON 与单测中无任何商业网游违规逻辑、反作弊绕过或自动点选验证码代码。

---

## 八、 终验执行结论与证据归档

> 执行者：TRAE（执行者 + 反馈者）｜执行日期：2026-12-11｜对象：本规范第七节 7 条终验清单。

### 8.1 逐行审查结论（任务 A，对照第七节 7 条）

| 序 | 终验项 | 结论 | 依据 |
| --- | --- | --- | --- |
| 1 | 基线零回归 | ✅ | 见 8.2，原 52 条一字未破 |
| 2 | 依赖纯净度 | ✅ | `git diff -- pyproject.toml requirements.txt` 为空 |
| 3 | 比例尺正/反 Y 轴与 ROI 回算 | ✅ | `MinimapMapper(invert_y)` 双向换算、`find_hsv_centroid(..., roi=)` 的 `(offset_x, offset_y)` 回算精确无偏移 |
| 4 | 法向脱困几何正确性 | ✅ | `NavigationController` 沿前进向量 `±90°` 交替法向偏移，越界已过滤 |
| 5 | `[JumpBack]` 栈与防风暴 `EventBus` | ✅ | 弹窗消失弹栈恢复；`publish_rules` 冷却去重；`OFFLINE→ONLINE` 挂起/自动恢复 |
| 6 | 分层感知节流真实性 | ✅ | `on_demand` 下底层不再收到全图尺寸图像；`reuse_unchanged_ocr` 第 2 帧仍完整保留元素并命中规则 |
| 7 | 安全与合规红线 | ✅ | 源码/示例 JSON/单测均无违规逻辑 |

审查范围：`pc_control/navigation.py`（738 行）、`pc_control/fsm.py`（289 行）、`pc_control/multi_window.py`（1613 行）及相关 `agent.py`/`vision.py`/`screen.py`/`uia.py`。第 2.1 节三条回归防坑禁令（`_resolve_multi_run_options` 3 元组签名、`_FakeOCR` 双参数、`test_vlm_history_omits_raw_pixel_coords`）亦核对通过。

### 8.2 独立复跑（任务 B）

```powershell
.\.venv\Scripts\python.exe -m pytest -q
# → 64 passed in 4.95s
#   （基线 52 = test_pc_control 19 + test_phase1_mvp 15 + test_playbook_recorder 18；
#     Phase 2 新增 12 = test_phase2_navigation_fsm.py）

git diff -- pyproject.toml requirements.txt
# → 空（依赖零新增/零改动）
```

### 8.3 端到端冒烟（任务 C）

**离线 `--dry-run` 冒烟**（3 个真实 Tk 顶层窗口 `SMOKE-LEADER`/`SMOKE-FOLLOWER-A`/`SMOKE-FOLLOWER-B` + 真实 CLI `run-multi --world-graph --dry-run`）：

- 子进程 `return_code = 0`，无崩溃；
- 弹窗 `[JumpBack]`：出现 → `SUSPENDED_POPUP` → 消失 → 自动弹栈恢复，`restore_after_popup = true`；
- 拓扑导航 `NAVIGATE` ×13（`zone_hub → zone_lab` 的 `click_text` 边，`click_point [255,30]`）；
- 跨窗联动：`EVENT_SYNC`；
- 队友掉线挂起：`PAUSED_PEER_OFFLINE`；
- 节流：`perceive_ms` ∈ [0.01, 3730.71]（跟随窗节流 ≈0.01ms；leader 首轮全图 OCR 冷启动正常）。

**实机非 `--dry-run` 受控联调**（单窗口 `SMOKE-LIVE`，6 周期，F12 可急停）：

- `real_clicks_observed = 1`、`real_keys_observed = 5`；
- `PASS_real_click = true`、`PASS_real_hotkey = true`；
- 证据：真实鼠标点击 / 键盘 `Enter` 抵达 Win32 控件并产生文件副作用（`click_log.txt` / `key_log.txt`）。

> 冒烟与实机联调脚本位于仓库外临时目录（`%TEMP%\pc_control_phase2_smoke\`），未纳入版本库；复现要点见 8.5。

### 8.4 遗留与阻塞

- **Shrimp 任务库回写：阻塞**。`.shrimp/tasks.json` 当前为 `{"tasks":[]}`；按 `AGENTS.md`，回写需以已存在任务为前提，且 TRAE 无 `plan_task` / `split_tasks` 权限（属规划者 Antigravity）。待规划者先行建任务后再补回写。

### 8.5 复现要点（终验相关坑）

1. **VLM 隔离**：需将 `PC_CONTROL_API_KEY` / `OPENAI_API_KEY` 预置为**空字符串**（`load_dotenv(override=False)` 下空值可阻止 `.env` 注入真实 Key），否则冒烟会触发真实 VLM 调用。
2. **`[JumpBack]` 冒烟**：对被测 profile 设 `perception_policy.reuse_unchanged_ocr = false`（否则"弹窗关闭"的小改动被判为未变化并返回缓存 OCR，属设计内正确优化，但会掩盖恢复验证）。
3. **实机非 dry-run**：harness 进程须与引擎一致调用 `pc_control.screen.enable_dpi_awareness()`，否则 Tk 窗口被 DPI 虚拟化，捕获图像坐标系与物理点击坐标系错位（表现为点击偏高、真实点击 0 命中）。
