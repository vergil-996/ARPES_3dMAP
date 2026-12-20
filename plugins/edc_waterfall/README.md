# EDC 瀑布图（edc_waterfall）2.0

BandScope 官方外部插件（`manifest_version: 2`、`api_version: "2.0"`、`requires_app: ">=2.0.0,<3.0.0"`）。

## 行为

- 经 `ui.slot` 贡献 `canvas.context_menu` 动作「EDC瀑布图」，锚定 `anchor:ctx.analysis_submenu` 的 `after`，`order=20.0`；
- 对当前 X / Y 积分二维结果页：优先读取 `core.canvas.capture_view_snapshot`（未渲染时回退 `core.data.capture_view_data(page_id, scope="page_raw")`），按 k 步长最近邻抽样（端点必选、按物理 k 升序）、逐曲线归一化并自动命名；
- 注册自定义派生页型 `edc_waterfall:waterfall`（`requires_source=False`、`surface_kind="custom_widget"`、`plugin_version="2.0.1"`）：
  - 页面参数自包含（k / sample_indices / energy / raw_curves / curves / 标题与来源），`serialize_page` / `deserialize_page` 供配方 Schema 8 无损往返；
  - 页内「切换偏移」按钮经 `core.workspace.update_page_params(page_id, {"offset_step": ...}, recompute=True)` 写回参数并重绘；
  - `export_formats = ("npz", "json")`，由 `export_payload` 产出载荷；其他格式由 `core.export` 返回 `unsupported_format`；
  - 停用/卸载后页型由 `builtin.persistence` 的同名只读占位页型接管：导出返回 `plugin_provider_missing`，重新保存配方逐字段无损，装回插件后真实页型自动接管并恢复交互页；
- 经 `ext.settings_pages` 贡献设置页（分类 `anchor:settings.plugins`）：自动 / 手动 k 步长；
- 主题切换只更新画布、曲线、文字与网格颜色并重绘，不重新抽样或重算瀑布数据；
- 注册 `edc_waterfall:create` 命令与 `agent.tools` 工具，并在内核激活/重载事件时补注册命令。

## 测试

- `tests/selftest.json`（入口 `numeric_selftest.py`）：手动步长采样与逐曲线归一化；
- `tests/ui_selftest.py`：真实动作触发建页、页内按钮参数更新、导出成功与不支持格式、设置页编辑、热重载恢复、2D/3D 指针交互、卸载后占位导出返回 `plugin_provider_missing`。
