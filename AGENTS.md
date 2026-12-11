# AGENTS.md

本文件是本项目（`pc-control`）面向所有 AI 编码 Agent 的通用规则入口。

## 项目简介

`pc-control` 是一个基于 **Windows UI Automation (UIA) + RapidOCR + OpenCV 模板匹配 + 视觉大模型 (VLM)** 的 Windows 桌面 GUI 自动化控制工具（Python）。
主要代码位于 `pc_control/`，测试位于 `tests/`，规范文档位于 `docs/`。

## 双 IDE 协作角色（重要）

本项目约定由两个 IDE 分工，通过 **Shrimp Task Manager**（MCP）共享任务库协作：

- **Antigravity = 规划者（Planner）**：只做调研、拆解、规划与复核，**不直接写业务代码**。
- **TRAE = 执行者（Executor）+ 反馈者（Feedback）**：只做执行与验证，**不重新规划**，完成后必须回写反馈。

### 共享任务库
- 安装目录：`d:\Projects\self\pc-control\.tools\mcp-shrimp-task-manager`
- 数据目录（`DATA_DIR`）：`d:\Projects\self\pc-control\.shrimp`
- 任务文件：`d:\Projects\self\pc-control\.shrimp\tasks.json`（两个 IDE 共享，改动近乎实时可见）

详见根目录 [shrimp-rules.md](shrimp-rules.md)，两份文件约定保持一致。

### 工具边界
- **Antigravity 可用**：`init_project_rules`、`research_mode`、`process_thought`、`plan_task`、`analyze_task`、`reflect_task`、`split_tasks`、`list_tasks`、`query_task`、`get_task_detail`；**不得**用 `execute_task`。
- **TRAE 可用**：`list_tasks`、`get_task_detail`、`query_task`、`execute_task`、`verify_task`、`update_task`；**不得**用 `plan_task` / `split_tasks`。

## 工作流程

1. Antigravity 规划任务并落库（共享任务库）。
2. TRAE 认领并执行，执行后回写「实现摘要 + 变更文件 + 验证结论」。
3. Antigravity 复核反馈，决定收尾或继续规划。
4. 任务状态始终以共享任务库为准，不进行任务库之外的“口头”交接。

## 禁止事项

- 不得绕过 Shrimp 任务库交接任务。
- 不得将 `DATA_DIR` 或安装路径指回项目外的共享目录 `D:\AI_Shared_Brain`。
