# pc-control Phase 1 (MVP) 详细开发规范文档
> **版本**：v1.0（多窗口大小脑异构协同引擎 — 第一期核心骨架）  
> **适用对象**：编码实现 Agent（Trae） & 架构验收监督 Agent  
> **基线仓库**：`pc-control` (`Python >= 3.10`, Windows 10/11 64-bit)

---

## 一、 项目背景与第一期目标

在现有单窗口混合 GUI 自动化工具 `pc-control`（`UIA + RapidOCR + OpenCV + VLM`）基础上，演进构建 **多窗口并发调度与大小脑异构协同核心骨架（Phase 1 MVP）**，实现：
1. **多窗口并发内核（Multi-Window Kernel）**：支持绑定多个独立窗口句柄（`HWND`）与差异化 `WindowProfile` 配置；后台并行采集与视觉推理，前台通过带防饿死动态提权的全局优先级互斥调度器（`PriorityIOScheduler`）串行执行原子键鼠事务，确保**多窗口点击零抢占冲突**；内置跨窗口内存事件总线（`EventBus`）。
2. **按 `HWND` 独立采集与微 ROI 视觉小脑**：支持客户区（Client Area）坐标对齐、按 `HWND` 后台截图（`PrintWindow(PW_RENDERFULLCONTENT)` + 线程局部持久化 `mss` 回退）、微区域 ROI 裁剪识别、Alpha 透明通道 Mask 模板匹配、HSV 颜色占比检测、64 位感知哈希（`pHash`）以及基于现有 `onnxruntime` 的通用轻量 `OnnxDetector` 接口。
3. **大脑经验蒸馏缓存（`SkillCache`）**：基于 Python 标准库 `sqlite3` 持久化保存 VLM 首次探索成功验证后的 `(界面特征锚点 -> 归一化动作)`，后续遇到同类界面直接由本地小脑毫秒级命中复现，零大模型 Token 开销。
4. **异常边界熔断守卫（`ExceptionGuard`）**：支持单窗口连续黑屏/句柄失效 `OFFLINE` 标记，以及遇到安全验证特征时**立即暂停自动化并触发告警回调/Webhook 通知人工接管**。

---

## 二、 工程铁律与合规红线（必须 100% 遵守）

1. **100% 向后兼容原则**：
   - **严禁破坏**现有 CLI 子命令（`list-windows`, `click-text`, `click-template`, `check-vlm`, `run`, `play`, `record`）的参数与行为。
   - 现有测试套件 `tests/test_pc_control.py` 与 `tests/test_playbook_recorder.py` 必须**零修改（或仅兼容通过）100% 全绿**。
2. **零重型依赖污染原则**：
   - **严禁**在 `pyproject.toml` 或 `requirements.txt` 中引入 `torch`（PyTorch）、`torchvision`、`paddlepaddle`、`paddleocr` 等 GB 级深度学习框架！
   - 所有 OCR、图像处理、ONNX 推理与持久化**必须全部复用**现有依赖：`opencv-python`、`numpy`、`Pillow`、`mss`、`rapidocr-onnxruntime`（自带 `onnxruntime`）、`PyYAML`、`openai` 以及标准库 `sqlite3`、`ctypes`、`asyncio`、`threading`。
3. **代码风格与跨平台可测试性**：
   - 所有新增/修改的 `.py` 文件顶部必须包含 `from __future__ import annotations`，并使用 Python 3.10+ 原生类型注解（`list[str]`, `dict[str, Any]`, `X | None`）。
   - 所有依赖 Win32 API（`ctypes.windll`）的函数必须保留 `sys.platform != "win32"` 安全守卫或可被 `unittest.mock.patch` 干净替换，确保离线单元测试绝不真实移动物理鼠标、不篡改用户剪贴板、不发起真实外网请求。
4. **安全与合规红线**：
   - 本引擎仅面向软件多开自动化测试、AI Agent 学术研究与本地沙盒实验。
   - **严禁**编写任何绕过反作弊系统、内核驱动注入、进程内存读写或**自动破解/点击跳过人机验证码（图文点选/滑块/CAPTCHA）**的逻辑。遇到验证弹窗特征时，唯一允许的行为是将窗口状态置为 `PAUSED_VERIFY` 并触发告警通知人工接管。

---

## 三、 文件变更清单（File Matrix）

| 操作类型 | 文件路径 | 核心职责说明 |
| :--- | :--- | :--- |
| **修改** | `pc_control/screen.py` | 线程局部持久化 `mss`、客户区坐标 `get_client_rect_screen`、按 `HWND` 抓图 `capture_hwnd`、黑屏检测 `is_black_frame` |
| **修改** | `pc_control/vision.py` | `compute_phash` / `hamming_distance`、归一化 `crop_roi`、`LocalOCR.detect` 与 `match_template` 支持 `roi` 及 RGBA Alpha Mask、`check_hsv_ratio`、`OnnxDetector` |
| **新增** | `pc_control/skill_cache.py` | 基于 `sqlite3` 的经验蒸馏缓存库（存储、感知哈希+锚点匹配检索、命中计数与失效淘汰） |
| **修改** | `pc_control/agent.py` | `AgentConfig` 与 `AutomationAgent` 接入可选 `SkillCache`（先查小脑缓存 -> 未命中调 VLM -> 验证画面有效变化后蒸馏写库）；CLI 新增 `run-multi` 子命令 |
| **新增** | `pc_control/multi_window.py` | `IOPriority`、`PriorityIOScheduler`、`EventBus`、`WindowProfile`、`WindowContext`、`ExceptionGuard`、`MultiWindowEngine` |
| **新增** | `examples/multi_window_profiles.example.json` | 通用多窗口（1 主控 + 多执行端）合规示例配置文件 |
| **新增** | `tests/test_phase1_mvp.py` | Phase 1 全模块离线单元测试（并发锁零冲突、防饿死提权、EventBus、ROI/Mask/pHash、SkillCache、异常暂停告警） |

---

## 四、 各模块详细规格与接口定义

### 4.1 画面采集层扩展（`pc_control/screen.py`）

在保留现有全部公开函数签名不变的前提下，新增以下能力：

1. **线程局部持久化 `mss` 实例**：
   - 使用 `threading.local()` 缓存当前线程的 `mss.mss()` 实例（提供 `_get_thread_mss()` 辅助函数，异常时自动重建），替换高频路径中重复创建销毁上下文的开销（注意：若现有单测对 `pc_control.screen.mss.mss` 做了 `patch`，需保证兼容或继续支持上下文调用，切勿破坏现有测试）。

2. **客户区物理屏幕坐标获取**：
   ```python
   def get_client_rect_screen(hwnd: int) -> tuple[int, int, int, int] | None:
       """Return (left, top, width, height) of the window's inner client area in physical screen pixels.
       Uses Win32 GetClientRect + ClientToScreen((0, 0)). Returns None if invalid or width/height <= 0.
       """
   ```

3. **按 `HWND` 独立后台/前台抓屏与可选 ROI 裁剪**：
   ```python
   def capture_hwnd(
       hwnd: int,
       client_only: bool = True,
       focus: bool = False,
       roi: tuple[float, float, float, float] | None = None,
       prefer_background: bool = True,
   ) -> tuple[Image.Image, MonitorInfo]:
       """Capture a specific window by HWND without title ambiguity.

       - Verify window validity via `IsWindow(hwnd)`; raise `LookupError(f"Invalid HWND: {hwnd}")` if invalid.
       - If `focus=True`, call `focus_window(hwnd)`.
       - Resolve target bounds via `get_client_rect_screen(hwnd)` when `client_only=True` (falling back to `_get_window_rect(hwnd)`).
       - If `prefer_background=True`, attempt Win32 `PrintWindow(hwnd, mem_dc, PW_RENDERFULLCONTENT=2)` first (cropping to client offset when `client_only=True`); if `PrintWindow` fails or returns an all-black frame (`is_black_frame(img)`), fall back to `mss` screen region grab.
       - If `roi=(rx1, ry1, rx2, ry2)` in normalized `[0.0..1.0]` is provided, crop the captured image and adjust the returned `MonitorInfo(left, top, width, height)` to the cropped sub-region's physical screen coordinates!
       """
   ```

4. **全黑/异常帧检测**：
   ```python
   def is_black_frame(image: Image.Image, max_mean: float = 3.0, max_std: float = 2.0) -> bool:
       """Return True if the image is nearly completely black/empty (e.g. minimized GDI failure or crashed render)."""
   ```

---

### 4.2 视觉小脑算子增强（`pc_control/vision.py`）

1. **感知哈希（`pHash`）与汉明距离**：
   ```python
   def compute_phash(image: Image.Image, roi: tuple[float, float, float, float] | None = None) -> int:
       """Compute 64-bit DCT perceptual hash (pHash) of `image` (or its normalized `roi` sub-region).
       Steps: optional crop_roi -> grayscale -> resize to 32x32 -> cv2.dct(float32) -> top-left 8x8 -> compare > median (excluding [0,0] DC term) -> pack into 64-bit unsigned int.
       """

   def hamming_distance(hash_a: int, hash_b: int) -> int:
       """Return bit count of `(hash_a ^ hash_b)`."""
   ```

2. **归一化 ROI 裁剪辅助函数（注意坐标偏移回算！）**：
   ```python
   def crop_roi(
       image: Image.Image,
       roi: tuple[float, float, float, float],
   ) -> tuple[Image.Image, tuple[int, int]]:
       """Crop normalized `roi=(rx1, ry1, rx2, ry2)` in [0.0..1.0] from `image`.
       Returns `(cropped_pil_image, (offset_x, offset_y))`.
       Raises `ValueError` if `rx2 <= rx1` or `ry2 <= ry1` after clamping to [0.0, 1.0].
       """
   ```
   > **防坑重点**：
   > - 为 `LocalOCR.detect(self, image: Image.Image, min_confidence: float = 0.5, roi: tuple[float, float, float, float] | None = None) -> list[TextElement]` 增加可选 `roi` 参数。
   > - 为 `match_template(image: Image.Image, template: Image.Image | str | Path, threshold: float = 0.85, max_results: int = 10, roi: tuple[float, float, float, float] | None = None, use_alpha_mask: bool = True) -> list[TextElement]` 增加 `roi` 与 `use_alpha_mask` 参数。
   > - **当传入 `roi` 时，返回的 `TextElement.bbox` 和 `TextElement.center` 必须加上 `(offset_x, offset_y)` 还原为相对于原始 `image` 的像素坐标**，绝不能直接返回裁剪小图的局部坐标！

3. **RGBA 透明遮罩（Alpha Mask）模板匹配**：
   - 在 `match_template` 中，当 `use_alpha_mask=True` 且加载的 `template` 拥有 Alpha 通道（模式为 `"RGBA"` 且 `alpha.min() < 250`）时：
     - 提取 RGB 作为 `needle`，提取 Alpha 通道二值化（`alpha > 128 -> 255 else 0`）作为 `mask`；
     - 调用 `cv2.matchTemplate(haystack, needle, cv2.TM_CCORR_NORMED, mask=mask)`；
     - **数值清洗防坑**：带 `mask` 的 `matchTemplate` 在纯色区可能产生 `np.inf` 或 `np.nan`，必须先执行 `res = np.nan_to_num(res, nan=-1.0, posinf=-1.0, neginf=-1.0)` 再做 `res >= threshold` 过滤！
   - 当模板无透明通道时，保持原有的 `is_low_texture_image` 检查与 `cv2.TM_CCOEFF_NORMED` 逻辑完全不变。

4. **HSV 颜色状态条/高亮占比检测**：
   ```python
   def check_hsv_ratio(
       image: Image.Image,
       lower_hsv: tuple[int, int, int],
       upper_hsv: tuple[int, int, int],
       roi: tuple[float, float, float, float] | None = None,
   ) -> float:
       """Return fraction in [0.0, 1.0] of pixels within `roi` matching OpenCV HSV range `[lower_hsv, upper_hsv]` (H: 0..179, S: 0..255, V: 0..255)."""
   ```

5. **轻量级通用 ONNX 目标检测器（复用 `onnxruntime`）**：
   - 在 `_SOURCE_COLORS_BGR` 中新增 `"onnx": (255, 140, 0)`。
   - 新增 `OnnxDetector` 类：
     ```python
     class OnnxDetector:
         """Lightweight YOLOv8-compatible ONNX detector using existing onnxruntime."""
         def __init__(
             self,
             model_path: str | Path,
             class_names: list[str] | None = None,
             input_size: tuple[int, int] = (640, 640),
         ) -> None: ...

         def detect(
             self,
             image: Image.Image,
             conf_threshold: float = 0.45,
             iou_threshold: float = 0.45,
             roi: tuple[float, float, float, float] | None = None,
         ) -> list[TextElement]:
             """Run letterbox resize -> NCHW float32 [0..1] -> onnxruntime InferenceSession -> postprocess boxes + NMS.
             Supports standard YOLOv8 output shape `(1, 4 + num_classes, num_anchors)` or `(1, num_Detections, 6)`.
             Returns `TextElement` list with `source="onnx"`, `control_type="Object"`, and coordinates mapped back to original `image`.
             """
     ```

---

### 4.3 技能缓存与经验蒸馏模块（新增 `pc_control/skill_cache.py`）

使用内置 `sqlite3` 实现线程安全的本地技能缓存库：

```python
@dataclass(frozen=True)
class SkillRecord:
    skill_id: int
    task_signature: str          # 任务目标归一化签名（strip + lower）
    window_role: str             # 例如 "DEFAULT" / "LEADER" / "FOLLOWER"
    phash: int                   # 触发执行前的界面 64-bit pHash（SQLite 中以 TEXT 十六进制存储避免 64 位有符号溢出！）
    anchor_texts: tuple[str, ...] # 界面关键 UI/OCR 锚点词集合（前 N 个高置信度文本）
    action_json: dict[str, Any]  # 归一化动作字典（如 {"action": "click", "nx": 520, "ny": 340, ...} 或按文本锚点点击）
    hit_count: int = 0
    fail_count: int = 0
```

> **SQLite 64 位整数防坑**：`sqlite3` 的 `INTEGER` 为有符号 64 位（最大 `2^63 - 1`），而 64 位无符号 `pHash` 可能大于 `2^63 - 1`！存储 `phash` 列时**必须存为 16 位十六进制字符串 `f"{phash:016x}"`**，读取时 `int(hex_str, 16)` 还原！

**`SkillCache` 核心接口**：
- `__init__(self, db_path: str | Path)`：自动创建父目录与 `skills` 表，内部使用 `threading.Lock` 保障多线程并发读写安全。
- `lookup(self, task: str, phash: int, elements: list[TextElement], window_role: str = "DEFAULT", max_hamming: int = 6, min_anchor_overlap: float = 0.5) -> SkillRecord | None`：
  - 按 `(task_signature, window_role)` 查询未失效记录（`fail_count < 3`）；
  - 过滤条件：`hamming_distance(phash, rec.phash) <= max_hamming`，且若 `rec.anchor_texts` 非空，当前 `elements` 文本集合与 `rec.anchor_texts` 的重合率 `>= min_anchor_overlap`；
  - 按汉明距离最小、`hit_count` 最高排序返回最优 `SkillRecord`。
- `record(self, task: str, phash: int, elements: list[TextElement], decision: dict[str, Any], monitor: MonitorInfo, window_role: str = "DEFAULT") -> int`：
  - **坐标归一化要求**：若 `decision` 是 `"click_element"`，在存入缓存时应同时记录目标元素的 `"anchor_text"` 与换算后的归一化坐标 `("nx", "ny")`（`0..1000`），以便下次不跑全量 UIA 或编号变化时仍能精准还原落点！`done` 与 `wait` 动作不缓存。
- `mark_hit(self, skill_id: int) -> None`：`hit_count += 1`。
- `mark_failure(self, skill_id: int) -> None`：`fail_count += 1`（连续失败达阈值自动淘汰或不再命中）。

**与 `pc_control/agent.py` 集成**：
- `AgentConfig` 新增 `skill_cache_path: str | None = None`、`phash_stuck_threshold: int = 4`。
- `AutomationAgent.__init__` 新增可选 `skill_cache: SkillCache | None = None`（若未传但 `config.skill_cache_path` 非空则自动初始化）。
- 在 `run_task` 循环中：
  1. 计算当前帧 `cur_phash = compute_phash(img)`；
  2. 若 `self.skill_cache` 启用，先调用 `lookup(...)`：若命中缓存，直接将缓存动作转为当前帧可执行 `decision` 执行（打印 `[SkillCache HIT]`，`vlm_ms = 0.0`），然后校验执行后界面变化：若界面有效变化则 `mark_hit`，若无变化则 `mark_failure` 并在下一轮回退 VLM；
  3. 若未命中缓存，正常调用 `self.vlm.decide_action(...)`；当动作执行后界面发生有效变化（`frame_diff >= diff_threshold` 且 `hamming_distance(cur_phash, post_phash) > phash_stuck_threshold`），调用 `self.skill_cache.record(...)` 自动完成经验蒸馏！

---

### 4.4 多窗口并发内核（新增 `pc_control/multi_window.py`）

#### 1. 优先级枚举与防饿死全局 I/O 互斥调度器（`PriorityIOScheduler`）
```python
class IOPriority(IntEnum):
    P0_CRITICAL = 0   # 紧急状态 / 超时兜底
    P1_LEADER = 1     # 主控窗口关键交互
    P2_NORMAL = 2     # 常规队员窗口确认操作
```
- **核心设计（原子动作事务 + 零抢占冲突 + 防饿死提权）**：
  - 提供线程安全且兼容 `asyncio` 的调度器 `PriorityIOScheduler(starvation_seconds: float = 3.0)`。
  - 核心方法：
    ```python
    def submit_sync(
        self,
        priority: IOPriority | int,
        window_id: str,
        hwnd: int | None,
        action_fn: Callable[[], T],
        focus_before_act: bool = True,
        dry_run: bool = False,
    ) -> T:
        """Enqueue an atomic physical I/O transaction and block the calling worker until executed."""

    async def submit(
        self,
        priority: IOPriority | int,
        window_id: str,
        hwnd: int | None,
        action_fn: Callable[[], T],
        focus_before_act: bool = True,
        dry_run: bool = False,
    ) -> T:
        """Async wrapper around submit_sync / async priority queue."""
    ```
  - **有效优先级动态提权公式**：
    队列等待期间，每次挑选下一个执行的请求时，计算每个待执行项的动态优先级：
    `waited = now - item.enqueue_time`
    `boost = int(waited // self.starvation_seconds)`（当 `starvation_seconds > 0`）
    `effective_priority = max(int(IOPriority.P0_CRITICAL), int(item.base_priority) - boost)`
    按 `(effective_priority, item.enqueue_time, item.seq)` 严格选出最高优先级任务！
  - **原子执行锁与零冲突统计**：
    - 全局同一时刻**绝不允许**两个 `action_fn` 重叠执行！内部维护 `_active_io_count` 原子检测：若检测到并发重入则 `self.conflict_count += 1` 并抛错；正常串行执行则 `self.completed_count += 1`，确保验收指标 `scheduler.conflict_count == 0`。
    - 在单次锁持有期间，若 `not dry_run and focus_before_act and hwnd`: 先调用 `focus_window(hwnd)`，再执行 `action_fn()`，完成后才释放全局物理 I/O 互斥锁。
    - 支持全局暂停开关 `pause_all()` / `resume_all()` / `is_paused`（供 `F12` 急停或安全验证拦截一键冻结所有待执行 I/O）。

#### 2. 跨窗口内存事件总线（`EventBus`）
```python
@dataclass(frozen=True)
class BusEvent:
    topic: str
    source_window_id: str
    payload: dict[str, Any]
    timestamp: float
```
- 支持 `subscribe(topic: str, handler: Callable[[BusEvent], None]) -> Callable[[], None]`（返回取消订阅函数，支持 `"*"` 通配符监听全部事件）与 `publish(topic: str, source_window_id: str, payload: dict[str, Any] | None = None) -> None`。
- 线程安全，单个订阅者异常捕获记录日志但不中断其他订阅者。

#### 3. 窗口独立配置文件规范（`WindowProfile`）
支持从 JSON 或 YAML 加载多窗口配置列表（最多默认 5 个窗口，可配置扩展）：
```python
@dataclass
class WindowProfile:
    window_id: str
    hwnd: int | None = None
    title_pattern: str = ""
    role_type: str = "FOLLOWER"        # "LEADER" | "FOLLOWER"
    mode: str = "HYBRID"               # "FAST_LOCAL" | "HYBRID" | "PURE_VLM"
    vlm_fallback_timeout_sec: float = 8.0
    custom_prompt: str = ""
    default_hotkey: list[str] = field(default_factory=list)
    local_rules: list[dict[str, Any]] = field(default_factory=list)
    verify_keywords: list[str] = field(
        default_factory=lambda: ["安全验证", "滑块验证", "请点击图中", "人机验证", "CAPTCHA"]
    )
```
- 提供 `load_multi_window_config(path: str | Path) -> tuple[dict[str, Any], list[WindowProfile]]`：解析配置文件并校验 `window_id` 唯一性、至少包含 1 个窗口；若 `hwnd` 未显式填写，支持启动时通过 `find_windows(title_pattern)` 按顺序将不同 `HWND` 分配给不同 `WindowProfile`（**关键：同一 `HWND` 绝不能重复绑定给两个不同的 `WindowContext`！**）。

#### 4. 异常边界守卫（`ExceptionGuard`）与合规验证暂停
- **窗口状态枚举**：`WindowState` = `ONLINE` | `OFFLINE` | `PAUSED_VERIFY` | `STOPPED`。
- **单窗口掉线/崩溃检测**：连续 `offline_timeout_sec`（默认 `3.0s`）抓屏抛 `LookupError`（句柄失效）或 `is_black_frame(img) == True`，自动将该 `WindowContext.state` 设为 `OFFLINE` 并向 `EventBus` 广播 `"WINDOW_OFFLINE"` 事件（主控窗口收到后暂停推进）。
- **复杂安全验证拦截（合规强约束）**：
  - 当本地 OCR 文本命中 `profile.verify_keywords` 时，**严禁点击验证区域**！
  - 立即将窗口置为 `PAUSED_VERIFY`，调用 `scheduler.pause_all()` 暂停自动化操作，通过 `EventBus` 广播 `"SECURITY_VERIFICATION_DETECTED"`，并调用可插拔的 `AlertNotifier`（支持本地回调与可选 HTTP Webhook POST 告警通知人工接管）。

#### 5. 多窗口并发编排引擎（`WindowContext` & `MultiWindowEngine`）
- 每个 `WindowContext` 在独立工作线程（或 `asyncio` + `ThreadPoolExecutor`）中并行执行：
  1. **后台独立采集**：`capture_hwnd(self.hwnd, client_only=True, focus=False)`（采集阶段**不抢占**前台焦点！）；
  2. **异常守卫检查**：检查黑屏/掉线与安全验证关键词；
  3. **小脑优先决策（路径 A）**：执行配置的 `local_rules`（支持 `if_text` -> 点击/快捷键、`if_template` -> 点击/快捷键、`if_hsv` -> 快捷键）以及 `SkillCache.lookup`；若命中，按角色优先级（`LEADER -> P1`, `FOLLOWER -> P2`，紧急规则 `-> P0`）向 `PriorityIOScheduler` 提交原子执行动作，统计 `small_brain_hits += 1`；
  4. **大脑兜底决策（路径 B）**：在 `HYBRID`（当小脑连续未命中/画面停滞超 `vlm_fallback_timeout_sec`）或 `PURE_VLM` 模式下，调用 `VLMClient` 结合 `SkillCache` 决策并向 `PriorityIOScheduler` 提交动作，统计 `big_brain_calls += 1`。
- `MultiWindowEngine` 汇总运行指标 `EngineMetrics`：`completed_io_count`、`io_conflict_count`、`small_brain_hits`、`big_brain_calls`、`small_brain_intercept_rate`（小脑拦截率），并在 `FailsafeGuard(stop_key="f12")` 保护下安全启停。
- 在 `pc_control/agent.py` 的 CLI `main()` 中增加子命令：
  `pc-control run-multi <config_file> [--max-cycles N] [--cycle-interval 0.2] [--dry-run] [--trace-dir DIR]`。

---

## 五、 单元测试与验收要求（`tests/test_phase1_mvp.py`）

Trae 必须编写 `tests/test_phase1_mvp.py`，覆盖且不限于以下 **10 项核心离线测试**（全部不依赖真实外网与真实桌面窗口）：

1. `test_phash_and_hamming_distance`：相同图像距离为 `0`，轻微噪点距离 `<= 4`，完全不同图案距离显著大于 `10`；支持 `roi` 局部哈希。
2. `test_crop_roi_and_coordinate_offset_restoration`：验证 `LocalOCR.detect(..., roi=...)` 和 `match_template(..., roi=...)` 返回的 `bbox` 和 `center` 已准确加回 `(offset_x, offset_y)` 还原到原图坐标！
3. `test_match_template_with_rgba_alpha_mask`：构造一张带透明背景（Alpha=0）的不规则图标模板，贴在两种截然不同的花纹背景大图上，验证 `use_alpha_mask=True` 均能高分精准命中且无 `inf`/`nan` 崩溃。
4. `test_check_hsv_ratio`：构造半红半灰血条图像，验证红色 HSV 区间占比约为 `0.5`（误差 `< 0.05`）。
5. `test_onnx_detector_postprocess_with_mock_session`：Mock `onnxruntime.InferenceSession`，喂入模拟 YOLOv8 `(1, 6, 10)` 张量输出，验证 NMS 去重、坐标反算与 `source="onnx"` 的 `TextElement` 生成。
6. `test_skill_cache_64bit_phash_roundtrip_and_lookup`：特意测试高位为 `1`（`>= 2**63`）的 64 位无符号 `phash` 存入 SQLite 不报 `OverflowError`；验证汉明距离 + 锚点重合率命中、`mark_hit` 与连续 3 次 `mark_failure` 自动失效淘汰。
7. `test_priority_io_scheduler_zero_conflict_under_5_workers`：启动 5 个并发工作线程同时高频提交 `40+` 次模拟 I/O 事务（内部带短暂随机 sleep 与并发重入探针），断言 `scheduler.conflict_count == 0` 且所有事务 100% 完成。
8. `test_priority_io_scheduler_anti_starvation_boost`：构造 `P2` 任务等待超过 `starvation_seconds` 后，验证其 `effective_priority` 被动态提升并优先于新入队的 `P1` 任务执行。
9. `test_event_bus_cross_window_broadcast`：验证 1 个窗口发布状态事件，其余 4 个订阅窗口即时收到 `BusEvent`，且单个回调抛异常不影响其余窗口。
10. `test_multi_window_unique_hwnd_binding_and_security_verify_pause`：
    - 验证 3 个同名窗口扫描出 3 个不同 `HWND` 时，一对一不重复绑定；
    - 验证当某窗口 OCR 识别出 `"请点击图中..."` / `"安全验证"` 时，`ExceptionGuard` **绝不发送任何点击**，而是立即将该窗口置为 `PAUSED_VERIFY`、暂停 `PriorityIOScheduler` 并触发 `AlertNotifier` 回调；
    - 验证连续全黑帧触发 `OFFLINE` 状态切换与 `"WINDOW_OFFLINE"` 事件广播。

---

## 六、 Trae 交付自检命令

完成全部代码编写后，Trae 必须在项目根目录执行以下命令并确保 **0 失败、0 错误**：

```powershell
.\.venv\Scripts\python.exe -m pytest -v
.\.venv\Scripts\python.exe -m pc_control.agent --help
.\.venv\Scripts\python.exe -m pc_control.agent run-multi --help
```

---

## 七、 架构监督与验收清单（供监督 Agent 审查使用）

当 Trae 提交代码后，监督 Agent 将严格按以下 8 条标准逐项审查：
- [ ] **兼容性检查**：原有单元测试是否一字未删且 100% 通过？原有 CLI 子命令是否正常工作？
- [ ] **依赖纯净度检查**：`pyproject.toml` 与 `requirements.txt` 是否保持轻量，未私自添加 `torch` / `paddlepaddle`？
- [ ] **ROI 坐标回算检查**：`LocalOCR.detect`、`match_template`、`OnnxDetector.detect` 在传入 `roi` 时，返回的 `bbox` 与 `center` 是否全部正确加回了 `(offset_x, offset_y)`？
- [ ] **Alpha Mask 数值安全检查**：`match_template` 使用 `mask` 时是否清洗了 `NaN` / `Inf`？
- [ ] **SQLite 无符号 64 位安全检查**：`SkillCache` 存储 `phash >= 2**63` 时是否采用十六进制文本编码避免了 SQLite 有符号 64 位整数溢出？
- [ ] **并发互斥与防饿死检查**：`PriorityIOScheduler` 是否保证了“焦点激活 + 动作执行”在同一临界区内原子完成？5 线程并发压测 `conflict_count` 是否严格为 `0`？防饿死提权公式是否生效？
- [ ] **多窗口句柄去重检查**：多同名窗口自动匹配时，是否保证了每个 `WindowContext` 分配到唯一的 `HWND`？
- [ ] **安全合规红线检查**：确认代码中没有任何绕过反作弊或自动破解验证码的逻辑，遇到验证特征严格执行暂停 + 告警通知人工。
