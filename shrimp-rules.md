# AI Agent 协作守则（Shrimp Task Manager）

本文档为 **Antigravity** 与 **TRAE** 在 `pc-control` 项目中通过 Shrimp Task Manager 协作时的专用规范。

## 1. 协作协议（角色分工）

本项目采用「**Antigravity 规划 + TRAE 执行并反馈**」的双 IDE 闭环：

- **Antigravity = 规划者（Planner）**：负责调研、拆解、规划与复核，**不直接编写业务代码**。
- **TRAE = 执行者（Executor）+ 反馈者（Feedback）**：负责认领并执行任务，**不新增或重排任务定义**，执行后必须回写反馈。

## 2. 共享任务库

- 两个 IDE 通过**同一个** MCP 服务与**同一个**数据目录共享任务：
  - 安装目录：`d:\Projects\self\pc-control\.tools\mcp-shrimp-task-manager`
  - 数据目录（`DATA_DIR`）：`d:\Projects\self\pc-control\.shrimp`
  - 任务文件：`d:\Projects\self\pc-control\.shrimp\tasks.json`
- 服务每次调用都直接读写磁盘（无内存缓存），因此一方写入的任务，另一方**近乎实时可见，无需重启 IDE**。
- 禁止将 `DATA_DIR` 指回旧的 `D:\AI_Shared_Brain\shrimp_data`。

## 3. 工具白名单（按角色）

### Antigravity（规划者）允许调用
- `init_project_rules`、`research_mode`、`process_thought`
- `plan_task`、`analyze_task`、`reflect_task`、`split_tasks`
- `list_tasks`、`query_task`、`get_task_detail`

**禁止**：调用 `execute_task`（不得直接实施代码改动）。

### TRAE（执行者 + 反馈者）允许调用
- `list_tasks`、`get_task_detail`、`query_task`
- `execute_task`、`verify_task`、`update_task`

**禁止**：使用 `plan_task` / `split_tasks` 重新规划或改变任务边界（规划归 Antigravity）。

## 4. 工作流程

1. **规划**：Antigravity 用 `plan_task` / `split_tasks` 产出结构化任务（含依赖与验收标准），写入共享任务库。
2. **执行**：TRAE 用 `list_tasks` / `get_task_detail` 认领任务，用 `execute_task` 实施，用 `verify_task` 自检。
3. **反馈**：TRAE 每个任务完成后，必须通过 `update_task` 回写：**实现摘要 + 变更文件 + 验证结论**，并推进任务状态。
4. **复核**：Antigravity 用 `query_task` / `get_task_detail` 查看执行与反馈结果，据需调整或继续规划。

## 5. 反馈回写要求（硬性）

TRAE 的任务反馈至少包含：
- **实现摘要**：做了什么、关键决策。
- **变更文件**：涉及的文件路径清单。
- **验证结论**：执行的验证命令与实际结果（通过/失败明细）；无法验证时如实说明阻塞原因。

## 6. 禁止事项

- 不得绕过 Shrimp 任务库进行“口头”交接；任务必须落库。
- 不得两个 IDE 同时修改同一任务定义。
- 不得将 `DATA_DIR` 或安装路径改回项目外的共享目录。
