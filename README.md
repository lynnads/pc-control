# pc-control

基于 **Windows UI Automation (UIA) + RapidOCR + OpenCV 模板匹配 + 视觉大模型 (VLM)** 的混合式 Windows 桌面 GUI 自动化控制工具。

既支持“零模型调用”的毫秒级本地精确点击与模板定位，也支持用自然语言驱动多步桌面交互，并内置高分屏 DPI 对齐、窗口绑定、中文/Emoji 稳定输入与全局急停保护。

---

## 核心特性

- **分层混合感知（UIA 优先 + OCR 按需回退）**
  - 原生桌面程序优先通过 Windows UI Automation 提取交互控件（支持读取 `EditControl` / `ComboBoxControl` 的 `ValueValueProperty` 文本）；
  - 当 UIA 抓到的控件不足（默认 `< 10` 个）或 `click-text` 未在 UIA 中命中目标时，自动回退调用 **RapidOCR** 补全文字定位，并通过 IoU 去重与文本融合统一编号 `[1..N]`；
  - 支持 OpenCV `TM_CCOEFF_NORMED` + NMS 图标模板匹配，解决无文字按钮定位问题。
- **任意 OpenAI 兼容视觉大模型（VLM）自主循环**
  - 支持 OpenAI、阿里云百炼（通义千问 VL）、硅基流动（SiliconFlow）、智谱 GLM-4V、本地 Ollama 等所有兼容 Chat Completions 多模态接口；
  - **内置 DeepSeek 自动电脑操作（Computer Use / CUA）支持**：DeepSeek-V4.1-Flash-1214（模型 ID `deepseek-flash`）原生支持截图理解与桌面任务执行，`pc-control` 会自动以视觉模式（发送带 SoM 标注的截图）驱动它完成 Observe → Think → Act 闭环，并兼容 DeepSeek 思考模式（`reasoning_content`）与思考开关；旧版 `deepseek-reasoner` / `deepseek-chat` / `deepseek-v4-pro` 仍会自动回退为纯文本模式；
  - 自动压缩截屏尺寸（默认宽 `1024px`、JPEG `75`）与 Set-of-Mark（SoM）编号标注，优先使用 `click_element [id]` 精确命中，并对常见模型动作别名（如 `double_click`、`right_click`、`finish`）自动兼容。
- **高可靠 Windows 64 位模拟输入**
  - 修复并采用标准 64 位 Win32 `INPUT` 结构体（`40` 字节对齐）+ `SendInput` 发送 `KEYEVENTF_UNICODE`（UTF-16LE 编码，支持中文与非 BMP Emoji 代理对）；
  - 若 `SendInput` 失败自动降级至剪贴板 `Ctrl+V` 粘贴，并在 `finally` 中恢复原剪贴板文本内容，不污染用户剪贴板；
  - 支持高分屏 Per-Monitor DPI Awareness（`SetProcessDpiAwarenessContext(-4)`），保障多显示器与缩放屏下截屏坐标和鼠标物理像素 1:1 对齐。
- **安全与可观测性**
  - **全局急停**：后台监听 **`F12`** 键 + PyAutoGUI 屏幕左上角 `(0, 0)` 防误触触发；
  - **窗口绑定与还原**：支持 `--window` 子串匹配（自动过滤 `<50px` 的细长浮窗/菜单并优先精确标题），自动还原最小化窗口并按 DWM 扩展边框截图；
  - **多开窗口绑定与后台输入**：支持 `--hwnd` 按句柄精确锁定同标题的多个窗口（如多开游戏客户端），`list-windows --json` 输出包含 `hwnd` / `pid` 的结构化列表；`--bg-input` 可通过 Win32 `PostMessage` 向目标窗口发送鼠标/键盘消息而不抢占前台焦点；
  - **确定性流程脚本**：`play` 子命令执行 YAML/JSON 流程文件（`click_text` / `click_template` / `click` / `type_text` / `hotkey` / `wait_text` / `wait_template` / `loop` / `if_text` / `if_template` / `run_task` 等），适合把固定任务写成可重复、可预演的步骤脚本；
  - **卡死检测与 Trace 追溯**：基于帧差 (`compute_frame_diff`) 等待界面稳定，连续无变化自动 `STUCK` 中止；支持 `--dry-run` 预演与 `--trace-dir` 导出带颜色标注框的 `step_XX.png` 及耗时日志 `trace.jsonl`。

---

## 工作原理

```mermaid
flowchart LR
    A["1. Observe<br/>DPI 对齐截图 / 窗口定位"] --> B["2. Perceive<br/>UIA 控件树 (优先)"]
    B -->|"控件充足 (>=10)"| D["3. Locate / Think<br/>文本匹配 / 模板匹配 / VLM 决策"]
    B -->|"控件稀疏 或 未命中"| C["RapidOCR 补全 + IoU 融合"]
    C --> D
    D --> E["4. Act<br/>SendInput / PyAutoGUI 执行"]
    E --> F["5. Verify<br/>帧差检测界面变化 / 卡死保护"]
    F -->|"未完成 & 未超步数"| A
    F -->|"done / STUCK"| G["输出历史 & Trace 日志"]
```

---

## 环境要求与安装

- **操作系统**：Windows 10 / Windows 11（64 位推荐；核心输入与 UIA 依赖 Win32 API）
- **Python 版本**：Python 3.10 及以上（已在 Python 3.12 上验证通过）

### 1. 获取代码并安装依赖

```powershell
git clone https://github.com/lynnads/pc-control.git
cd pc-control
pip install -r requirements.txt
```

> 如需在离线单元测试或开发中运行 `pytest`，或国内网络下载依赖较慢，可使用镜像：
> ```powershell
> pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt
> ```

### 2. 推荐：安装全局命令行入口 `pc-control`

以可编辑模式安装后，可在**任意目录**直接执行 `pc-control ...`，无需每次切换回项目根目录运行 `python -m pc_control.agent ...`：

```powershell
pip install -e .
pc-control --help
```

---

## 视觉模型（VLM）配置

如果只使用本地 `list-windows`、`click-text`、`click-template` 功能，**无需配置 API Key**。  
如果需要使用自然语言自主任务 `run`（或 `check-vlm`），请先配置 `.env`：

```powershell
Copy-Item .env.example .env
notepad .env
```

### 环境变量说明

| 变量名 | 必填 | 默认值 | 说明 |
|---|---|---|---|
| `PC_CONTROL_API_KEY` | 是（用 VLM/LLM 时） | - | OpenAI 兼容接口密钥（也可回退读取 `OPENAI_API_KEY`，DeepSeek 模型可回退读取 `DEEPSEEK_API_KEY`） |
| `PC_CONTROL_BASE_URL` | 否 | OpenAI 官方地址 | 兼容接口 `Base URL`（也可回退读取 `OPENAI_BASE_URL`） |
| `PC_CONTROL_MODEL` | 否 | `gpt-4o-mini`（DeepSeek 端点默认 `deepseek-flash`） | 模型名称；支持视觉模型（`image_url`）以及 DeepSeek 纯文本/推理模型 |
| `PC_CONTROL_TEXT_ONLY` | 否 | 自动推断 | 是否启用纯文本模式（不发截图、仅传 UIA/OCR 文本与归一化坐标；旧版 DeepSeek 纯文本/推理模型自动开启，`deepseek-flash` 视觉/CUA 模型保持视觉模式） |
| `PC_CONTROL_THINKING` | 否 | 服务端默认（开启） | 仅 DeepSeek：DeepSeek 思考模式开关，`1` 开启 / `0` 关闭（关闭可降低每步决策延迟，换取略低的推理质量） |
| `PC_CONTROL_IMAGE_WIDTH` | 否 | `1024` | 发送给 VLM 的截图最大宽度（降低宽度可明显减少视觉 token 与首字延迟） |

### 常见兼容平台预设参考

| 平台 | `PC_CONTROL_BASE_URL` | 推荐 `PC_CONTROL_MODEL` |
|---|---|---|
| **DeepSeek（官方，视觉 + 自动电脑操作 CUA）** | `https://api.deepseek.com/v1` | `deepseek-flash`（DeepSeek-V4.1-Flash-1214，原生支持截图与电脑操作，推荐） |
| **DeepSeek（旧版纯文本/推理）** | `https://api.deepseek.com/v1` | `deepseek-reasoner` / `deepseek-chat`（自动开启 `text-only` 模式，建议配合 `--force-ocr`） |
| **SiliconFlow（硅基流动）** | `https://api.siliconflow.cn/v1` | `Qwen/Qwen3-VL-30B-A3B-Instruct`（MoE 速度快）/ `Qwen/Qwen3-VL-32B-Instruct` / `Qwen/Qwen3-VL-8B-Instruct` |
| **阿里云百炼（DashScope）** | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `qwen-vl-max` |
| **智谱 AI（Zhipu）** | `https://open.bigmodel.cn/api/paas/v4` | `glm-4v-flash` |
| **OpenAI** | `https://api.openai.com/v1` | `gpt-4o-mini` / `gpt-4o` |
| **本地 Ollama** | `http://127.0.0.1:11434/v1` | `qwen2.5vl:7b`（`PC_CONTROL_API_KEY=ollama`） |

### DeepSeek 自动电脑操作（Computer Use）集成

DeepSeek-V4.1-Flash-1214（模型 ID `deepseek-flash`）原生支持自动电脑操作：模型根据应用窗口截图决定点击、输入、滚动等动作，由客户端在本机执行并回传结果。`pc-control` 本身就是这个“客户端执行器”，现已将 DeepSeek 的视觉 / CUA 能力接入 `run` 闭环：

- 自动识别 `deepseek-flash`（及其它 `*flash*` / `*vision*` / `*vl*` 视觉模型）：不再强制 text-only，而是把带 Set-of-Mark 编号的截图以 `image_url` base64 发送给模型；
- 兼容 DeepSeek 思考模式：读取 `reasoning_content`、为推理预留 `max_tokens`，并可通过 `PC_CONTROL_THINKING=0` 关闭思考以降低多步交互时延；
- 兼容旧模型：`deepseek-reasoner` / `deepseek-chat` / `deepseek-v4-pro` 仍自动使用 text-only 模式；
- 若 `PC_CONTROL_BASE_URL` 指向 DeepSeek 官方端点且未设置 `PC_CONTROL_MODEL`，默认使用 `deepseek-flash`。

```powershell
# .env 示例
# PC_CONTROL_API_KEY=sk-...
# PC_CONTROL_BASE_URL=https://api.deepseek.com/v1
# PC_CONTROL_MODEL=deepseek-flash

pc-control check-vlm   # 期望输出 Mode: vision (image_url)
pc-control run "打开文件菜单并查看选项" --window "记事本" --max-steps 5 --dry-run --trace-dir traces/ds_cua
```

> 说明：项目根目录的 `.env` 配置优先于系统/会话中继承的同名环境变量，避免工作区里残留的旧 `PC_CONTROL_MODEL` 覆盖 `.env`。
> 官方文档中另一种接入方式是通过 DSH 内置的 CUA MCP 服务器（`dsh --profile cua-mcp`）为 Claude Code / Cursor 等客户端提供电脑操作能力；`pc-control` 则是独立运行的本地执行器，无需额外安装 DSH。

> 安全提示：`.env` 已加入 `.gitignore`，切勿将包含真实密钥的 `.env` 提交到代码仓库。

---

## 命令行（CLI）使用指南

安装 `pip install -e .` 后可使用 `pc-control <子命令>`；未安装时在项目根目录使用 `python -m pc_control.agent <子命令>`。

### 1. 列出当前桌面可见窗口

```powershell
pc-control list-windows
# 机器可读输出（含 hwnd / pid / 位置尺寸，便于多开时选窗口）
pc-control list-windows --json
# 只看某个进程的窗口
pc-control list-windows --pid 12345
```
示例输出：
```text
HWND=396810  (0,0 1920x1032)  Windows PowerShell
HWND=265180  (8,1 1904x1023)  AndroidCapture - 文件资源管理器
HWND=198070  (-31993,-32000 146x28) [minimized]  Clash Verge
```

### 2. 纯本地文字定位与点击（零 VLM 开销）

```powershell
# 先用 --dry-run 预演定位并输出标注图（不真点击）
pc-control click-text "pc_control" --window "文件资源管理器" --dry-run --trace-dir traces/test_cell

# 确认落点准确后真实双击打开文件夹
pc-control click-text "pc_control" --clicks 2 --window "文件资源管理器"

# 强制开启 OCR 叠加或完全关闭 UIA（适合自绘界面/游戏/模拟器）
pc-control click-text "开始游戏" --window "MuMu" --no-uia
pc-control click-text "设置" --window "记事本" --force-ocr --exact
```

常用参数：
- `--exact`：精确匹配文本（默认不区分大小写子串匹配，优先精确与小控件）
- `--clicks N`：点击次数（如 `2` 为双击）
- `--window TITLE`：按窗口标题子串自动前置并截取该窗口（支持最小化自动还原）
- `--hwnd HWND`：按窗口句柄精确指定窗口（十进制或 `0x` 十六进制；同标题多开时使用）
- `--bg-input`：使用后台窗口消息输入（需要 `--hwnd` 或能解析到 `--window` 的句柄）
- `--monitor N`：未指定 `--window` 时的显示器编号（默认 `1`）
- `--no-uia`：禁用 UIA，直接走 RapidOCR
- `--force-ocr`：即使 UIA 已检测到控件，也强制叠加 RapidOCR
- `--dry-run`：仅定位与生成 Trace，不执行真实鼠标/键盘操作
- `--trace-dir DIR`：保存调试截图与 `trace.jsonl`

### 3. OpenCV 图标模板匹配点击

适用于没有文字的纯图标按钮（先将目标小图标截图保存为如 `icon.png`）：

```powershell
pc-control click-template icon.png --window "文件资源管理器" --threshold 0.85 --dry-run --trace-dir traces/tpl
pc-control click-template icon.png --window "文件资源管理器" --clicks 1
```

### 4. 检查 VLM 接口连通性

```powershell
pc-control check-vlm
```
成功后会输出当前加载的模型、Base URL 以及 `VLM OK: OK`。

### 5. 自然语言多步自主执行（VLM 闭环）

```powershell
# 先预演（--dry-run）查看模型第 1 步决策
pc-control run "双击打开 pc_control 文件夹" --window "文件资源管理器" --max-steps 4 --trace-dir traces/vlm_dry --dry-run

# 确认无误后真实执行
pc-control run "双击打开 pc_control 文件夹" --window "文件资源管理器" --max-steps 4 --trace-dir traces/vlm_run
```

运行过程中终端会实时打印每一步的分阶段耗时：
```text
[Step 1/4] Observing & thinking...
[Step 1] click_element [37] 'pc_control' at (473, 229) | 双击打开 pc_control 文件夹 (uia=625ms ocr=0ms vlm=3159ms)
[Step 2/4] Observing & thinking...
[Step 2] DONE: 文件夹 pc_control 已成功双击打开。 (uia=427ms ocr=0ms vlm=1805ms)
```

### 6. 多开窗口绑定与后台输入

同标题多开（例如多个游戏客户端）时，先查句柄再绑定，避免标题匹配总是命中第一个窗口：

```powershell
# 查看所有窗口的 hwnd / pid / 标题（JSON）
pc-control list-windows --json

# 用 --hwnd 精确操作指定窗口（十进制或 0x 十六进制均可）
pc-control click-text "任务" --hwnd 0x1A2B3C --no-uia --force-ocr --dry-run --trace-dir traces/mh_1

# 后台消息输入：不抢焦点、不移动你的真实鼠标
pc-control click-text "任务" --hwnd 0x1A2B3C --bg-input --no-uia --force-ocr
pc-control play examples/flows/mh_shi_men_demo.yaml --hwnd 0x1A2B3C --bg-input --no-uia --force-ocr --dry-run
```

说明：
- `--bg-input` 通过 `PostMessage` 发送 `WM_MOUSEMOVE` / `WM_LBUTTONDOWN` / `WM_CHAR` / `WM_KEYDOWN` 等消息，只对标准 Win32 控件和接受窗口消息的应用有效；部分游戏使用 Raw Input / DirectInput 会忽略后台消息，此时请改用默认前台模式（`InputController` + `SendInput`）。
- 后台模式下不会主动把目标窗口切到前台，截图仍为屏幕区域截图：请保证目标窗口未被其他窗口遮挡（例如把多开窗口平铺排列）。
- 后台模式支持 `click` / `type_text` / `hotkey` / `scroll` / `drag`，`wait` 与 `F12` 急停语义与前台模式一致。

### 7. 确定性流程脚本（`play`）

把固定流程写成 YAML 或 JSON，可预演、可重复执行。流程顶层的 `target.window` / `target.hwnd` 指定目标窗口，命令行 `--window` / `--hwnd` 可覆盖：

```powershell
# 先预演
pc-control play examples/flows/mh_shi_men_demo.yaml --window "梦幻西游" --no-uia --force-ocr --dry-run --trace-dir traces/mh_flow
# 确认后执行
pc-control play examples/flows/mh_shi_men_demo.yaml --window "梦幻西游" --no-uia --force-ocr
```

支持的步骤 `action`：

| action | 字段 | 说明 |
|---|---|---|
| `click_text` | `query`, `exact?`, `clicks?` | 本地 UIA/OCR 找文本并点击 |
| `click_template` | `template`, `threshold?`, `clicks?` | OpenCV 模板匹配并点击 |
| `click` | `nx`, `ny`, `button?`, `clicks?` | 按 0..1000 归一化坐标点击 |
| `type_text` | `text`, `press_enter?` | 输入中文/Emoji 文本 |
| `hotkey` | `keys: ["ctrl", "c"]` | 组合键 |
| `scroll` | `amount`, `nx?`, `ny?` | 滚动 |
| `drag` | `start_nx`, `start_ny`, `end_nx`, `end_ny` | 拖拽 |
| `wait` | `seconds` | 等待 |
| `wait_text` | `query`, `exact?`, `timeout?`, `interval?` | 轮询等待文本出现 |
| `wait_template` | `template`, `threshold?`, `timeout?` | 轮询等待模板出现 |
| `loop` | `times?` / `while_text?` / `until_text?`, `steps`, `max_iterations?`, `interval?` | 循环子步骤（可嵌套） |
| `if_text` / `if_template` | 条件字段 + `then` / `else` 子步骤列表 | 条件分支 |
| `run_task` | `goal` | 交给 VLM/CUA 闭环执行（需要配置模型） |
| `log` | `message` | 输出日志 |

通用可选字段：`delay`（步骤后等待秒数）、`optional: true` 或 `continue_on_error: true`（失败跳过继续）。示例见 `examples/flows/notepad_demo.yaml` 与 `examples/flows/mh_shi_men_demo.yaml`。

---

## Python API 示例

### 1. 基础鼠标与中文/Emoji 键盘输入

```python
import time
from pc_control.controller import FailsafeGuard, InputController

with FailsafeGuard(stop_key="f12") as guard:
    ctrl = InputController(stop_event=guard.stop_event)
    time.sleep(2)
    ctrl.type_text("你好 pc-control 🚀", press_enter=True)
    ctrl.hotkey("ctrl", "s")
```

### 2. 调用本地快路径或 VLM 自主任务

```python
from dotenv import load_dotenv
from pc_control.agent import AgentConfig, AutomationAgent
from pc_control.controller import FailsafeGuard, InputController
from pc_control.screen import enable_dpi_awareness
from pc_control.vision import LocalOCR, VLMClient

load_dotenv()
enable_dpi_awareness()

config = AgentConfig(window_title="记事本", max_steps=6, trace_dir="traces/demo")

with FailsafeGuard(stop_key=config.stop_key) as guard:
    controller = InputController(stop_event=guard.stop_event)
    ocr = LocalOCR()
    vlm = VLMClient()
    agent = AutomationAgent(controller=controller, ocr=ocr, vlm=vlm, config=config)

    # 方式一：本地快路径
    agent.click_text("文件")

    # 方式二：自然语言多步执行
    history = agent.run_task("打开文件菜单并查看选项")
    print(history)
```

### 3. 按句柄绑定窗口 / 后台输入 / 执行流程文件

```python
from pc_control.controller import BackgroundInputController
from pc_control.flows import FlowRunner, load_flow
from pc_control.screen import capture_window_by_hwnd, find_windows

win = find_windows("梦幻西游")[0]          # 或用自己的 HWND
config = AgentConfig(window_hwnd=win.hwnd, background_input=True, use_uia=False, always_ocr=True)
controller = BackgroundInputController(hwnd=win.hwnd)
agent = AutomationAgent(controller=controller, ocr=LocalOCR(), config=config)
img, monitor, info = capture_window_by_hwnd(win.hwnd, focus=False)
flow = load_flow("examples/flows/mh_shi_men_demo.yaml")
runner = FlowRunner(agent, flow)
history = runner.run()
```

---

## 可视化调试（Trace）与安全机制

### 1. `traces/` 调试产物说明

开启 `--trace-dir traces/xxx` 后，每一步会生成：
- **`step_XX.png`**：带 Set-of-Mark 颜色框与动作落点的调试图：
  - **绿色框**：Windows UI Automation (UIA) 识别到的控件
  - **橙黄色框**：RapidOCR 识别到的文本区域
  - **紫红色框**：OpenCV 模板匹配命中的区域
  - **红色十字准星**：实际（或预演）点击的落点坐标
- **`trace.jsonl`**：逐步结构化记录，包含 `step`、`decision`、`log`、`click_local`、`frame_diff` 与 `timings_ms`（`capture_ms` / `uia_ms` / `ocr_ms` / `vlm_ms`）。

### 2. 安全防线

- **按下 `F12`**：后台 `FailsafeGuard` 全局钩子会立刻将中止事件置位并抛出 `EmergencyStopError` 停止后续所有输入动作。
- **鼠标甩向左上角 `(0, 0)`**：触发 PyAutoGUI 内置 Failsafe 立即中止。
- **`--dry-run` 模式**：完整跑通截屏、UIA/OCR、VLM 推理与 Trace 绘图，但不发送任何鼠标或键盘事件。
- **防卡死退出**：连续 `max_stuck_steps`（默认 `3` 步）执行后界面帧差均低于 `diff_threshold`（`0.005`）时自动以 `STUCK` 状态中止，避免死循环。

---

## 项目结构

```text
pc-control/
├── pc_control/
│   ├── __init__.py       # 包版本信息
│   ├── agent.py          # Observe-Think-Act-Verify 主循环与 CLI 入口
│   ├── controller.py     # Win32 SendInput / PyAutoGUI 输入控制、后台窗口消息输入、剪贴板恢复、F12 急停
│   ├── flows.py          # 确定性 YAML/JSON 流程加载与执行（loop / 条件 / 等待 / 坐标动作）
│   ├── screen.py         # DPI 感知、多屏/DWM 窗口截图、HWND 绑定、窗口优先级排序、帧差计算
│   ├── uia.py            # Windows UI Automation 限时广度遍历与 Value 读取
│   └── vision.py         # RapidOCR 封装、OpenCV 模板匹配、UIA/OCR 融合、SoM 绘图与 VLM 客户端
├── examples/
│   ├── douyin_toggle.py          # 定时切换抖音播放/暂停示例
│   └── flows/
│       ├── notepad_demo.yaml     # 记事本确定性流程示例
│       └── mh_shi_men_demo.yaml  # 梦幻西游师门任务流程示例（模板需替换）
├── tools/
│   ├── elevated_input_helper.py  # 管理员权限输入助手（纯 ctypes，无 numpy/pyautogui 依赖）
│   ├── elevated_client.py        # 助手客户端（通过 traces/_elevated_queue 队列发指令）
│   └── game_ui_click.py          # 游戏/高 DPI 场景闭环伺服点击（移动→截图找指针→修正→点击）
├── tests/
│   └── test_pc_control.py  # 全部离线单元测试（已 Mock 桌面与网络副作用）
├── .env.example          # VLM 环境变量模板
├── .gitignore
├── LICENSE               # MIT License
├── pyproject.toml        # 打包配置与 `pc-control` CLI 入口
├── requirements.txt      # 运行与测试依赖清单
└── README.md             # 项目说明文档
```

### 运行单元测试

```powershell
python -m pytest -v
```
测试套件对桌面操作、剪贴板、Win32 `SendInput` 调用与 OpenAI 请求均已做 Mock，不会在测试期间真正移动鼠标或发送真实 API 请求。

---

## 游戏 / 高 DPI 场景：坐标偏移校准与闭环点击（实战经验）

在操控**梦幻西游**等老游戏客户端时，直接调用 `InputController` / MCP 点击会遇到"点了没反应、点 UI 却走到地面"的问题。下面是已经实战验证的根因分析与解决方案，相关工具在 `tools/` 下。

### 1. 问题现象

- 游戏窗口是管理员权限，普通权限终端 / 服务调用 `SetCursorPos`、`SendInput`、`mouse_event` 全被 Windows UIPI 静默丢弃；
- 即使提升权限，点击面板上的"辅助技能""烹饪"页签/按钮仍无反应，反而角色朝点击方向走动；
- 截图中游戏自己绘制的鼠标指针（青蓝色箭头 / 橙色手型）与 Windows 系统光标位置对不上，且偏移量会变化。

### 2. 根因拆解

1. **权限隔离（UIPI）**：游戏进程为 High 完整性级别（管理员），控制端进程低于它时，鼠标/键盘注入会被系统丢弃且不报错。
   - 解决：用管理员身份运行输入助手 `tools/elevated_input_helper.py`，控制端通过队列文件与它通信，避免让整个 MCP 服务提权。
2. **DPI 缩放**：系统为 150%（144 DPI），游戏客户端是 DPI 不感知（96 DPI）的老程序，真实画面是子窗口 `WSGAME`（物理 `1536×1152` = 逻辑 `1024×768` × 1.5），并且外层窗口包含标题栏、多开标签栏（`SysTabControl32`）和约 9px 边框，子窗口相对外层有固定内边距（约 `(9, 85)`）。
   - 用 `DwmGetWindowAttribute(hwnd, 9)` 扩展边框截屏，坐标统一按截图局部像素计算，不要混用逻辑/物理坐标。
3. **鼠标加速**：Windows 默认开启"提高指针精确度"（`SystemParametersInfo(SPI_GETMOUSE)` 为 `[6, 10, 1]`）。注入的**相对位移**会被系统光标加速曲线放大，但游戏通过 Raw Input / DirectInput 收到的增量不加速，导致游戏内指针与系统光标越走越偏，且偏移量与移动路径有关。
   - 解决：输入助手在每批操作前临时 `SPI_SETMOUSE([0, 0, 0])` 关闭加速，操作结束 `finally` 恢复原值；移动使用带反馈校正的相对 `mouse_event`。
4. **偏移不恒定**：切换场景（如进出室内）、传送、打开/关闭某些界面后，游戏内部指针与系统光标的偏移会重置。
   - 因此**不要依赖一次测得的固定偏移**，而要采用下面的闭环伺服方法，每次点击前现场校准。
5. **后台消息无效**：这类游戏用 DirectInput / Raw Input 读取输入，`PostMessage(WM_LBUTTONDOWN/WM_CHAR)` 对它无效（`--bg-input` 只适用于标准 Win32 控件窗口；`click_client` 仅作为实验性诊断手段）。

### 3. 解决方案：提权助手 + 闭环伺服点击

#### 3.1 启动提权输入助手（管理员 PowerShell）

```powershell
python "D:\orca\workspaces\pc-control\develop\tools\elevated_input_helper.py" --queue-dir "D:\orca\workspaces\pc-control\develop\traces\_elevated_v2"
```

- 纯 `ctypes` 实现（不导入 `numpy` / `pyautogui`，避免系统 commit 内存不足时 OpenBLAS 导入失败卡死）；
- 轮询队列目录下的 `cmd.json`，执行后写 `result.json`，日志在 `helper.log`；
- 支持动作：`move`、`click`（`button`: left/right、`clicks`）、`hotkey`、`type_text`（`press_enter`）、`scroll`、`drag`、`wait`、`click_client`（向指定窗口 PostMessage 客户区坐标，仅实验用）；
- 每批动作自动临时关闭鼠标加速并在结束时恢复，支持 `{"action": "quit"}` 让助手退出。

客户端调用示例（也可作为 Python 模块 `from elevated_client import send_command`）：

```powershell
# 状态
python tools\elevated_client.py --queue-dir traces\_elevated_v2 status
# 发指令（JSON 从 stdin 传入避免 PowerShell 引号吞掉）
'{"hwnd":197506,"actions":[{"action":"hotkey","keys":["alt","w"]},{"action":"wait","seconds":0.8}]}' | python tools\elevated_client.py --queue-dir traces\_elevated_v2 -
# 后台输入/后台点击指定子窗口
'{"hwnd":197506,"actions":[{"action":"click","x":1765,"y":741}]}' | python tools\elevated_client.py --queue-dir traces\_elevated_v2 -
```

> 窗口/子窗口句柄：`list-windows --json` 或 `EnumChildWindows` 查找类名 `WSGAME` 的游戏子窗口；窗口重建后 hwnd 会变，需要重新获取。`RapidOCR` 在低内存时可能报 `bad allocation`，截图 + 看图/模板匹配更稳。

#### 3.2 闭环伺服点击 `tools/game_ui_click.py`

由于游戏内指针与系统光标存在未知偏移，直接"校准一次 → 点一次"在跨越多个批次/界面后仍可能偏。该脚本用**视觉闭环**消除偏移：以 `--target`（窗口截图内像素坐标）为目标，循环执行：

```text
移动 OS 光标 → 截取游戏窗口 → 识别游戏内光标精灵（青蓝箭头 / 橙色手型）
→ 计算误差 (target - pointer) → 修正 OS 光标坐标 → 重复直到误差 ≤ 6px → 点击
```

用法示例：

```powershell
# 点击对话框选项 / 按钮（青蓝箭头光标）
python tools\game_ui_click.py --hwnd 197506 --queue-dir traces\_elevated_v2 `
    --target 374 744 --region 280 640 1300 950 --style arrow --wait 1.2 --save traces\step.png

# 点击任务追踪里的 NPC 链接（悬停时是橙色手型光标）
python tools\game_ui_click.py --hwnd 197506 --queue-dir traces\_elevated_v2 `
    --target 1366 346 --region 1290 280 1548 460 --style hand --wait 1.5 --save traces\after_click.png
```

参数说明：
- `--hwnd`：外层窗口句柄（脚本内部用 DWM 扩展边框截屏，截图局部坐标与窗口一致）；
- `--target X Y`：目标在**窗口截图**中的像素坐标（从 `traces/*.png` 上量取）；
- `--region X0 Y0 X1 Y1`：搜索光标精灵的区域，应包含目标及其附近、且背景尽量为纯色/暗色（对话框、面板、追踪栏内最稳）；
- `--style arrow|hand|auto`：光标形状。普通界面/按钮/对话框选项为青蓝箭头 `arrow`；任务追踪 NPC 链接为橙色手型 `hand`；`auto` 先找箭头再找手；
- `--screenshot-on-fail FILE`：找不到光标时保存截图便于排查；
- `--no-click`：只把光标伺服到目标不点击，用于预演/校验；
- `--save FILE`：点击后保存截图。

识别规则（脚本内）：
- 青蓝箭头：`b > 150 且 g > 110 且 b - r > 60 且 g > 80` 的连通域，取面积最大、包围盒 ≤ 65px 的簇，簇顶部最左像素为指尖；
- 橙色手型：`r > 180 且 g > 90 且 b < 130 且 r - b > 80` 的连通域，同样取紧凑簇的顶部指尖。

### 4. 实战流程记录（梦幻西游新手试炼）

已验证通过上述工具完成的操作：
1. `Alt+W` 打开人物属性面板（键盘注入不依赖坐标）；
2. 闭环点击左侧"辅助技能"页签 → 点击"烹饪"按钮 → 获得 **包子**（系统提示"你做出了清香扑鼻的包子"）；
3. 悬停/点击任务追踪里的红色 **人族使者** 名字（`--style hand`）→ 自动寻路到建邺城 (203,24) 并自动打开对话框；
4. 依次点击对话框选项"主线任务" → "我准备好了" → 弹出"向NPC给予专用界面"（包子已默认选中，数量 1）→ 点击"确定给予"；
5. 游戏提示"还不错。"并学会技能"牛刀小试"，任务更新为"在 人族使者 处开启战斗考验"。

后续战斗考验提示（供继续自动化参考）：需要严格按照机关人喊话行动——先用**左键直接点击机关人**进行普通攻击；再点击"法术"（或 `Alt+W`）选择"牛刀小试"并点击机关人；然后点击"防御"（或 `Alt+D`）承受一次攻击；最后点击"自动"并右键设置自动技能为"牛刀小试"。操作错误会提示"要按照机关人的指示来，胡乱发挥可是通不过试炼的"并可重新挑战。

### 5. 常见坑

- 不要用地图左上角小图标/角落点击做参照，容易点到地图背后世界里的门或 NPC，导致误走路甚至进入室内场景；若误入室内（如"建邺民居"），点击房间边缘/入口地面即可退出。
- 场景切换后偏移会被重置，**每次操作前重新闭环伺服**即可，不需要猜测固定偏移。
- 游戏窗口被重建（重启/掉线）后 hwnd 改变，需重新用 `list-windows` / 枚举 `WSGAME` 找新句柄。
- PowerShell 传 JSON 给 `elevated_client.py` 时容易被引号坑，用 here-string 通过 stdin (`-`) 传入。
- 系统 commit 内存紧张时（例如同时开游戏/浏览器/Orca），`numpy`/`OpenBLAS` 可能导入失败（`OpenBLAS error: Memory allocation still failed`），这也是输入助手坚持纯 `ctypes` 的原因。

---

## 常见问题（FAQ）

1. **为什么点击高分屏应用时偶尔会偏差？**  
   直接通过 `pc-control` 或 `python -m pc_control.agent` 启动时会自动调用 `enable_dpi_awareness()`。若你在自己的脚本中直接调用 `screen.py` / `controller.py`，请在导入截屏和执行点击前先调用 `enable_dpi_awareness()`。
2. **如何控制以管理员权限运行的窗口（如任务管理器、某些安装程序）？**  
   受 Windows UIPI（用户界面特权隔离）限制，普通权限终端无法向管理员权限窗口注入 `SendInput`。需要以“管理员身份运行”打开 PowerShell 后再执行命令。
3. **为什么某些桌面客户端（如带悬浮挂件的应用）用 `--window` 会找不到按钮？**  
   内置 `rank_windows()` 已自动过滤宽高 `< 50px` 的辅助窄条并按精确标题排序；若仍被遮挡，可先用 `pc-control list-windows` 确认精确窗口标题，对自绘界面（游戏、模拟器、Electron 自定义渲染区）加上 `--no-uia` 或 `--force-ocr`。
4. **想支持在非 Windows 系统运行吗？**  
   本仓库专注于 **Windows** 桌面原生控制（依赖 Win32 `SendInput`、`DwmGetWindowAttribute` 与 `uiautomation`），因此只能在 Windows 下执行真实桌面控制（跨平台模块仅限于纯算法/图片处理函数）。
5. **多开游戏/同标题窗口为什么总是操作到同一个？**  
   默认 `--window` 按标题子串匹配只会取排序后的第一个窗口。请先用 `pc-control list-windows --json` 查出每个窗口的 `hwnd`，再用 `--hwnd 0x...` 或流程文件里的 `target.hwnd` 精确绑定；如果游戏使用 Raw Input / DirectInput，后台消息可能不生效，需用默认前台模式逐个窗口操作。
6. **后台输入（`--bg-input`）会不会移动我的鼠标？**  
   不会。后台模式通过 `PostMessage` 向目标 HWND 发消息，不调用 `SendInput`/PyAutoGUI；但它不会主动把目标窗口提到前台，屏幕截图要求目标窗口在屏幕上可见（未被其他窗口遮挡）。
