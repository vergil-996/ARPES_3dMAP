# Agent 会话导出（内部测试反馈用）

日期：2026-12-13 · 状态：**已实施，改动未提交；真实窗口导出与人工检查未执行**

## 目标与范围

让内部测试用户在 Agent 窗口里主动导出一份自包含的本地会话记录包（zip），发给开发团队核查优化。导出只写用户选择的位置，不联网、不上传、不修改也不删除会话。

- 新增 `bandscope/agent/export.py`（纯标准库：脱敏、截断、组装、原子写出）与 `bandscope/ui/agent_export_dialog.py`（预览与备注）。
- 会话记录只增不改：条目补 `time`、`turn`；通知补 `code`；工具调用补 `call_id`、`duration`、`client`；审批补 `actor`、`recipient`、`time`、`turn`；`Session` 补 `turns` 与 `prompts`。`Turn` 补逐次请求用量、压缩事件、提示词与工具指纹和 `report()`。
- 会话右键菜单在「重命名」与「删除」之间加「导出…」；`AgentConfig` 记 `agent/export_dir`。
- 导出时把已保存提供商、临时密钥和保存失败但本次会话在用的提供商的密钥逐字脱敏。
- 团队侧汇总脚本 `scripts/diagnostics/agent_session_report.py`。

## 已定取舍

- 维持现行脱敏口径：失败调用不含模型传的参数原文，只补元数据。
- 导出包不含科学图 PNG，只记录是否请求过图、是否同意发送、接收方和取样回执。
- 只导出右键所选的一个会话，不做批量。

## 包结构（export_version 1）

`README.txt`、`manifest.json`、`session.json`、`session.md`、`tools.json`、`note.txt`；文件名 `BandScope-agent-<会话编号前 8 位>-<YYYYmmdd-HHMM>.zip`。

## 验证

- `tests.agent.test_export tests.agent.test_sessions tests.agent.test_clients tests.agent.test_recovery tests.agent.test_plot_transport`：67 项通过。
- `tests.ui.test_agent_dialog_sessions tests.ui.test_agent_dialog_export tests.ui.test_agent_dialog_composer tests.ui.test_agent_pet`：49 项通过。
- `tests.integration.test_agent_clients tests.integration.test_agent_operations tests.integration.test_agent_vision tests.integration.test_agent_science tests.integration.test_agent_pet_entry`：63 项通过。
- 合成会话冒烟：`scripts/diagnostics/agent_session_report.py` 能读导出包并输出跨度、token、条目与工具计数、失败码、每轮模型与用量、停止码和时间线（临时产物在 `.local/outputs/agent-export/`）。

## 未执行

- 真实窗口里手动导出一份真实会话，并人工检查预览与包内容。
- 全量回归：单进程 `discover` 在本机 `tests.integration.test_axis_interval_pages` 原生崩溃；工作区另有其他任务的未提交改动。
- 冻结包与安装器验收。

## 实施中的偏差

- 计划认为 `tests/integration/test_agent_pet_entry.py` 的回合替身只用于状态显示；实际窗口关闭会走 `_finish()` 并读取 `report()`，已给该替身补上 `report()` 与 `last_call_id`。
- 会话右键菜单插入「导出…」后，按索引触发菜单项的用例（`tests/ui/test_agent_dialog_sessions.py`、`tests/integration/test_agent_clients.py`）同步改为新索引。
- 导出模块的邮箱与 URL 凭据两条正则在连续长字符串上会回溯成平方复杂度，已加起点锚定。

## 后续可选

全部会话批量导出、导出包附带科学图、失败调用参数的诊断模式。
