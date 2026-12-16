# 二维积分演示（integral_demo）2.0

BandScope 官方外部插件（`manifest_version: 2`、`api_version: "2.0"`、`requires_app: ">=2.0.0,<3.0.0"`）。最小分析插件示例：二维结果快照 → 后台积分 → 一维结果页。

## 行为

1. 经 `ui.slot` 贡献右侧卡片（`sidebar.right.cards`，`when=view_is_2d`）；
2. 点击「分析当前二维结果」优先经 `core.canvas.capture_view_snapshot` 读取当前视图快照，未渲染时回退 `core.data.capture_view_data(view_id=..., page_id=..., scope="displayed_current")`；
3. 交给 `core.compute.submit_task` 异步积分（协作取消；结果超出预算或数据代次过期都会被丢弃）；
4. 结果以 `core.workspace.create_page("builtin:generic_curve", source_id=..., parent_page_id=..., params=..., open_view=False, activate=False)` 登记，绝不抢焦点；
5. 注册 `integral_demo:analyze` / `integral_demo:cancel` 命令与 `agent.tools` 工具，并在 `kernel.plugin_activated` / `kernel.plugin_reloaded` 时重新注册命令。

数组口径遵循契约：二维快照形状为 `(ny, nx)`、`axes=(x_axis, y_axis)`；沿 x 轴积分（对列求和）得到 y 轴曲线，沿 y 轴积分得到 x 轴曲线。只读输入，不修改原始强度。

## 测试

- `tests/selftest.json`（入口 `numeric_selftest.py`）：沿 x / 沿 y 积分结果；
- `tests/ui_selftest.py`：离屏加载合成 4D、建立 2D 轴积分页、真实点击运行按钮并等待结果页、断言不抢焦点、2D/3D 指针交互、热重载恢复积分方向与卸载零残留。
