# Phase 3C 开发规范：本地 Web 监控与人工接管过验证面板

## 1. 目标与硬性约束
为 `pc-control` 多窗编排引擎（`MultiWindowEngine`）增加轻量级本地 Web 监控与远程人工接管能力：支持在电脑或同局域网手机浏览器上实时查看各窗口画面与状态；当 `ExceptionGuard` 命中滑块/人机验证进入 `PAUSED_VERIFY` 时，支持在网页上直接**点选文字、拖拽滑块、输入验证码并一键恢复运行**。

### 硬性技术红线
1. **零新增第三方依赖**：仅使用 Python 标准库（`http.server`、`urllib.parse`、`secrets`、`io`、`json`、`threading`）与项目已有依赖（`Pillow`）。严禁引入 FastAPI、Flask、uvicorn 或前端构建工具。
2. **默认零侵入**：未传 `--web-port`（即 `web_hub=None`）时，`MultiWindowEngine` 与 `run-multi` 行为与性能开销必须与之前完全一致。
3. **暂停态互斥零冲突**：自动化被 `pause_all()` 冻结时，人工接管动作必须能正常执行，且仍由 `PriorityIOScheduler` 单工作线程串行调度，保证 `conflict_count == 0`、`shutdown()` 绝不死锁。
4. **安全默认配置**：默认绑定 `127.0.0.1`（仅本机可访问），显式传 `--web-host 0.0.0.0` 才开放局域网；强制 Token 鉴权（未指定时自动生成 16 字节随机 Token）。
5. **100% 离线可测**：所有状态聚合、Token 校验、坐标换算、接管调度与 HTTP 接口均须在 `tests/test_phase3c_web.py` 中完成离线单测（HTTP 测试绑定 `127.0.0.1:0` 随机端口，测试结束必须关闭服务）。

---

## 2. 模块设计与任务拆解（T21–T24）

### T21：扩展 `PriorityIOScheduler` 支持暂停态人工接管直通（`pc_control/multi_window.py`）
1. **新增独立接管队列**：
   - 在 `PriorityIOScheduler.__init__` 中增加 `self._takeover_queue: list[_IORequest] = []`。
   - 新增方法 `submit_takeover_sync(self, window_id: str, hwnd: int | None, action_fn: Callable[[], T], focus_before_act: bool = True, dry_run: bool = False) -> T`：
     - 构造 `_IORequest`（优先级固定为 `IOPriority.P0_CRITICAL`）放入 `self._takeover_queue`，并调用 `self._cv.notify_all()`。
     - 若 `self._closed` 为真，立即抛 `RuntimeError("Scheduler closed")`。
2. **改造工作线程 `_run()` 唤醒与取任务逻辑**：
   - 等待条件改为：`while not self._closed and not self._takeover_queue and (self._paused or not self._queue): self._cv.wait(0.05)`。
   - 唤醒后优先从 `self._takeover_queue.pop(0)` 取任务执行（**即使 `self._paused` 为 `True` 也放行**）；仅当 `not self._paused` 且 `self._queue` 非空时才按原逻辑调用 `_pick_next()`。
   - 改造 `shutdown()`：同时清空并失败 `self._queue` 与 `self._takeover_queue` 中所有未完成请求，防止阻塞等待者死锁。
3. **`WindowContext` 与 `MultiWindowEngine` 最小挂钩**：
   - `WindowContext` 增加属性 `self.last_verify_reason: str = ""`：触发 `PAUSED_VERIFY` 时记录匹配的文本或关键词；恢复时清空。
   - `MultiWindowEngine.__init__` 增加可选参数 `web_hub: Any | None = None`（保存为 `self.web_hub`）。若 `web_hub is not None`，构造时调用 `web_hub.attach_engine(self)`；每次 `_run_context_cycle` 抓图/处理帧后，调用 `web_hub.update_frame(context.window_id, image, elements, outcome)`。
   - 若 `web_hub` 提供了访问 URL 且 `AlertNotifier.webhook_url` 已配置，在触发安全验证通知时，将 `dashboard_url` 附加进 `payload` 中。

---

### T22：实现无网络依赖的状态与接管中枢（`pc_control/web_hub.py`）
新建 `pc_control/web_hub.py`，实现 `WebHub` 类（线程安全，内置 `threading.Lock`）：

1. **初始化与鉴权**：
   - `__init__(self, token: str | None = None, dashboard_url: str | None = None)`：若 `token` 为空则用 `secrets.token_urlsafe(16)` 自动生成；暴露 `self.token`、`self.dashboard_url`。
   - `verify_token(self, provided: str | None) -> bool`：使用 `secrets.compare_digest` 校验。
   - `attach_engine(self, engine: MultiWindowEngine, stop_event: threading.Event | None = None) -> None`。

2. **帧缓存与状态快照**：
   - `update_frame(self, window_id: str, image: Image.Image, elements: list[TextElement], outcome: str) -> None`：缓存各窗口最新 `Image` 副本、`elements`、`outcome` 与时间戳。
   - `get_status(self) -> dict[str, Any]`：返回：
     - `paused`: `engine.scheduler.is_paused`
     - `stopped`: `bool(stop_event and stop_event.is_set())`
     - `metrics`: `cycles`、`completed_io_count`、`io_conflict_count`、`small_brain_hits`、`big_brain_calls`、`small_brain_intercept_rate`、`avg_perceive_ms`
     - `windows`: 列表，每项含 `window_id`、`role_type`、`mode`、`state`、`fsm_state`、`last_outcome`、`last_action`、`verify_reason`、`has_frame`、`updated_at`（按告警窗口 `PAUSED_VERIFY` / `OFFLINE` 优先排序）。
   - `get_frame_jpeg(self, window_id: str, *, som: bool = False, refresh: bool = False, quality: int = 75, max_width: int = 1024) -> bytes`：
     - 窗口不存在抛 `KeyError`；`refresh=True` 时主动调用 `context.capture()` 刷新缓存；无缓存帧抛 `LookupError`。
     - `som=True` 时调用 `annotate_som(img, elements, highlight_point=context.last_click_local)`；按 `max_width` 等比缩放后编码为 JPEG bytes 返回。

3. **人工接管动作（归一化坐标 `0..1000` -> 物理像素 -> `submit_takeover_sync`）**：
   - `takeover_click(self, window_id: str, nx: float, ny: float, *, button: str = "left", clicks: int = 1) -> dict[str, Any]`
   - `takeover_drag(self, window_id: str, start_nx: float, start_ny: float, end_nx: float, end_ny: float, *, duration: float = 0.45, button: str = "left") -> dict[str, Any]`
   - `takeover_type(self, window_id: str, text: str, *, press_enter: bool = False, use_clipboard: bool = False) -> dict[str, Any]`
   - `takeover_hotkey(self, window_id: str, keys: list[str]) -> dict[str, Any]`
   - 以上方法均通过 `normalized_to_screen(nx, ny, monitor)` 换算坐标，经 `engine.scheduler.submit_takeover_sync(...)` 调用 `context.controller` 执行（若 `context.dry_run` 或 `controller is None` 则仅记录不发真实输入）。
   - `resume_window(self, window_id: str) -> dict[str, Any]`：将窗口 `state` 置为 `WindowState.ONLINE`，清空 `last_verify_reason`，调用 `engine.guard.reset(window_id)`；若所有窗口均已不在 `PAUSED_VERIFY`，自动调用 `engine.scheduler.resume_all()`。
   - `pause_all() / resume_all() / trigger_stop()`：控制全局调度器暂停、恢复与置位 `stop_event`。

---

### T23：实现标准库 HTTP 服务与内嵌单页前端（`pc_control/web_server.py`）
新建 `pc_control/web_server.py`，基于 `http.server.ThreadingHTTPServer` 与 `BaseHTTPRequestHandler` 实现 `DashboardServer`：

1. **鉴权规则**：
   - `GET /` 直接返回内嵌单页 HTML（不含敏感数据）。
   - 所有 `/api/*` 请求必须校验 Token（优先解析 `Authorization: Bearer <token>`，其次解析 URL Query `?token=<token>`）；校验失败返回 `401 Unauthorized` JSON。
   - 无效 JSON 返回 `400`，不存在的 `window_id` 返回 `404`，无帧缓存返回 `404` 或 `503`。

2. **REST API 路由清单**：
   - `GET /`：返回单页监控与接管 HTML（UTF-8）。
   - `GET /api/status`：返回 `hub.get_status()` JSON。
   - `GET /api/windows/<window_id>/frame.jpg`：返回 `image/jpeg`（支持 `?som=1&refresh=1&quality=70`）。
   - `POST /api/windows/<window_id>/click`：Body `{"nx": 500, "ny": 600, "button": "left", "clicks": 1}`。
   - `POST /api/windows/<window_id>/drag`：Body `{"start_nx": 200, "start_ny": 500, "end_nx": 650, "end_ny": 500, "duration": 0.45}`。
   - `POST /api/windows/<window_id>/type`：Body `{"text": "ABCD", "press_enter": true}`。
   - `POST /api/windows/<window_id>/hotkey`：Body `{"keys": ["esc"]}`。
   - `POST /api/windows/<window_id>/resume`：恢复指定窗口并按需恢复调度器。
   - `POST /api/control/pause`、`POST /api/control/resume`、`POST /api/control/stop`。

3. **内嵌单页前端（适配 PC + 手机浏览器）**：
   - 自动读取 `location.search` 中的 `token` 并持久化到 `sessionStorage`，后续所有 `fetch` 自动附加 `Authorization: Bearer <token>`（缺失时弹窗提示输入 Token）。
   - **总览模式**：每 1.5 秒轮询 `/api/status` 与各窗口缩略图；`PAUSED_VERIFY` 窗口置顶并红色高亮告警。
   - **接管放大视图**：支持手机触屏与鼠标统一 `PointerEvent`（`touch-action: none`）：
     - 移动距离小于 10px 判定为**点击** -> 调用 `/click`；
     - 移动距离大于等于 10px 判定为**拖拽滑块**（实时绘制起止线段预览） -> 调用 `/drag`；
     - 附带文本输入框 + 发送按钮、`Enter`/`Esc`/`Backspace` 快捷按钮、SoM 开关、**手动刷新帧**与**验证通过并恢复运行**按钮；
     - 每次接管动作成功后，自动带 `?refresh=1` 重新拉取画面确认结果。

4. **生命周期**：
   - `DashboardServer(hub, host="127.0.0.1", port=8765)` 提供 `start()`（后台 daemon 线程运行 `serve_forever`）、`stop()`（`shutdown()` + `server_close()`）、`bound_port` 属性与上下文管理器。静默覆盖 `log_message` 避免刷屏终端。

---

### T24：接入 `run-multi` CLI、文档更新与全量回归（`pc_control/agent.py` & `README.md`）
1. 在 `pc_control/agent.py` 的 `run-multi` 子命令中新增参数：
   - `--web-port`（`int | None`，默认 `None`，仅传正整数时启动面板）
   - `--web-host`（`str`，默认 `"127.0.0.1"`）
   - `--web-token`（`str | None`，默认 `None`，未传时自动生成）
2. 在 `run-multi` 执行分支中：
   - 当 `args.web_port` 指定时，构造 `WebHub` 与 `DashboardServer`，在 `engine.run()` 启动前 `server.start()`，打印带 Token 的可点击访问链接（当 `host == "0.0.0.0"` 时同时提示本机回环与局域网 IP 访问方式）。
   - 在 `finally:` 中保证调用 `server.stop()` 优雅退出。
3. 更新 `README.md`：补充「本地 Web 监控与远程过验证面板」使用说明、安全提示与项目目录树（新增 `web_hub.py`、`web_server.py`）。
4. 全量回归：`python -m pytest -v` 必须 100% 通过。

---

## 3. 离线测试验收清单（`tests/test_phase3c_web.py`）
1. **T21 调度器测试**：`pause_all()` 状态下，普通 `submit_sync` 保持阻塞，而 `submit_takeover_sync` 立即执行并返回结果，且 `conflict_count == 0`；`shutdown()` 能正常唤醒并释放两个队列的等待线程。
2. **T22 WebHub 测试**：Token 校验、`get_status()` 告警置顶排序、`get_frame_jpeg()` 正常编码与 `som=True` 标注、`takeover_click`/`drag`/`type`/`hotkey` 归一化坐标正确映射并调用 Mock controller、`resume_window()` 在最后一个 `PAUSED_VERIFY` 窗口恢复后自动 `resume_all()`。
3. **T23 HTTP 接口测试**：绑定 `127.0.0.1:0` 启动真实 `DashboardServer`，用 `urllib.request` 验证 `GET /` 返回 200 HTML、无 Token 访问 `/api/status` 返回 401、携带 Bearer Token 与 Query Token 均返回 200、`/frame.jpg` 返回有效 JPEG 头（`b"\xff\xd8"`）、`POST /click` / `/drag` / `/resume` / `/control/stop` 均按预期生效且测试结束优雅关闭端口。
4. **T24 CLI 测试**：验证 `run-multi --help` 包含 `--web-port` / `--web-host` / `--web-token`，以及 Mock `MultiWindowEngine` 验证传入 `--web-port` 时正常启动与退出清理。