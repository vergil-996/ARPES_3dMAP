# 插件参数设置：插件管理条目级入口

- 日期：2026-12-05
- 状态：已实施，已随 v1.26.0 发布 GitHub 与 MatElab（2026-12-10）。代码、自动化测试、文档与两套真实窗口验收脚本均已完成并实际跑过（69/69、25/25，截图已逐张查看）；定向与全量回归结果见「验收结果」。未执行项只剩维护者人工视觉复核与冻结包、安装器验收。
- 本文是该事项唯一状态主记录。

## 目标

把插件的参数设置从「插件管理」窗口里的独立「插件设置」页签，改为「已安装」列表中每个插件条目末尾的「设置」入口：插件作者通过已有 `plugin_settings` 能力选择是否把参数设置放进来，点击后弹出该插件自己的设置对话框。宿主只为已加载的插件创建面板，不为未加载的插件导入代码。

## 维护者决定（2026-12-05 问卷）

- 入口形式：行尾按钮弹出独立对话框，并删除原「插件设置」页签。
- 未加载插件：入口显示但禁用，并说明原因。
- 「应用」按钮：仅声明派生能力的插件显示，文案改为「应用到当前结果页」。

## 负责范围与接口约定

| 范围 | 归属 | 说明 |
|---|---|---|
| 单插件设置对话框 | 宿主 `bandscope/extensions/plugin_settings_dialog.py`（新增） | 挂载插件面板 + 「保存为新建默认值」/「应用到当前结果页」/「关闭」+ 状态行 |
| 条目入口、对话框表、删除设置页签 | 宿主 `bandscope/extensions/plugin_dialog.py` | 「已安装」表新增「设置」列；刷新时安装行内按钮；`shutdown()` 关闭全部对话框 |
| 文案与注释 | 宿主 `derived_host.py` / `plugin_host.py` / `api.py` | 成功文案与 docstring 同步，不改接口 |
| 插件侧 | 不改动 | 复用 `Plugin.create_settings_panel()` / `export_settings()` / `restore_settings()`；`plugins/edc_waterfall` 未改 |

接口约定（不新增、不修改）：

- 协议不变：不新增 `api_version`、不新增能力、不改 `Plugin` 抽象方法；登记表 schema、默认值存储与 `PluginSession` 设置方法签名都不动。
- 入口可用性判定只用 `bandscope.extensions.api` 重导出的 `CAPABILITY_PLUGIN_SETTINGS` / `DERIVED_CAPABILITIES`，不引入 `derived_host`。
- 未加载记录用 `manager.installed_manifest(record)` 只读磁盘清单判断是否声明能力，不导入插件代码。
- 面板创建失败（返回 `None` 或抛异常）时不弹窗，用宿主面板的 `_report` 展示 `session.errors()[id]` 或「该插件没有提供设置界面。」。

## 实施结果

### 落地实现

- **设置对话框**（新增 `plugin_settings_dialog.py`）：`PluginSettingsDialog(QDialog)`，构造参数 `owner, session, plugin_id, *, panel, title="", derived=False`；非模态；标题「插件设置 — {name}（{id}）」；插件面板放在滚动区内，首次显示后按实际宽度自适应高度；`btn_save`「保存为新建默认值」、`btn_apply`「应用到当前结果页」（仅派生插件创建）、`btn_close`、`status`；`on_save` / `on_apply` / `set_status` / `panel()`；`_release()` 幂等（释放面板、`deleteLater`、回调 `_forget_settings_dialog`），由 `closeEvent` 与 `done` 双路径触发；导出 `SAVED_TEXT`。
- **插件管理面板**：`COLUMNS` 增加 `("设置", 96)`，`STATUS_COLUMN = 2`、`SETTINGS_COLUMN = 3`；状态列改 `QHeaderView.Stretch` 并 `setStretchLastSection(False)`；`__init__` 用 `self._settings_dialogs = {}` 取代 `_settings_tab_index` / `_settings_sections`；删除设置页签及其构建、清理、保存、应用方法（`_build_settings_tab`、`_clear_settings_tab`、`refresh_settings_tab`、`_build_settings_section`、`_settings_section`、`on_settings_save`、`on_settings_apply`、`_set_section_status`）；新增 `_settings_manifest`、`_settings_entry_state`、`_clear_settings_buttons`、`_install_settings_button`、`_row_for_plugin`、`open_plugin_settings`、`_forget_settings_dialog`、`_close_settings_dialogs`；`refresh()` 先摘旧单元格控件再安装行内按钮；`_on_tab_changed` / `showEvent` / `shutdown()` 去掉设置页分支，`shutdown()` 改为关闭全部对话框；移除 `QFrame` / `QScrollArea` 导入。
- **禁用原因顺序**：登记表异常 → 条目无法确认 → 待重启卸载 → 已停用 → 加载失败 → 重启加载完成后可用。
- **同一插件至多一个对话框**：重复点击激活已有窗口；`open_plugin_settings` 打开前先 `selectRow` 定位到该插件。
- **宿主文案**：`derived_host.py` 成功文案改为「已应用到当前结果页；其他页面保留各自参数。」；`plugin_host.py`、`api.py` 的注释与 docstring 同步。
- **测试**：`tests/extensions/test_plugin_settings_dialog.py` 重写（12 项，含「换行提示不被裁切」）；`tests/extensions/test_plugin_dialog.py` 新增 `PluginSettingsEntryTests`（9 项）与 `_SettingsSession` / `_EntryManager` / `_entry_record`；`tests/integration/test_plugin_management_entry.py`、`test_update_context_menu.py` 改为两页签并检查 4 列与「设置」表头；`tests/integration/test_plugin_derived_flow.py`、`tests/ui/test_control_page_state.py` 注释同步。
- **验收脚本**：`scripts/validation/verify_plugin_management.py`（两页签、设置入口列、未声明能力无入口、未加载插件的禁用入口与原因、窗口被抬到的布局最小尺寸）；`scripts/validation/verify_derived_waterfall.py`（经 `manager._row_for_plugin` + 行内按钮打开对话框，点 `dialog.btn_save` / `dialog.btn_apply`，抓 `plugin_settings_dialog.png`，并在深色主题下再抓已打开与新建两张）。
- **文档**：`README.md`（历史段落加「后续变更」括注，当前说明改为条目入口与新按钮名）、`docs/development/plugins.md`（能力表、示例注释、三条约定、安装与登记表段落）、`docs/development/testing.md`、`docs/architecture/repository-map.md`、`docs/handoffs/settings-dialog-2026-11-21.md`、`docs/plans/README.md`。

### 与计划不同的地方

- 刷新时用 `self.table.setCellWidget(row, SETTINGS_COLUMN, None)` 交给 Qt 释放旧按钮，而不是计划文本里的 `setParent(None)` / `deleteLater()`，避免重复删除。
- 对话框关闭释放通过覆写 `closeEvent` 与 `done` 双路径调用幂等 `_release()`。
- 测试替身最初用 `SimpleNamespace`，缺 `running_version` / `restore_pending` / `failed_candidate` 字段导致 `status_text` / `refresh` 报 `AttributeError`，改为真实 `PluginRecord`。
- `verify_plugin_management.py` 里与本功能无关的过期断言（去噪页、导航索引）一并修正，脚本才能跑到新增的入口检查；`check()` 增加可选 `detail` 参数，用于打印禁用原因。
- 首版对话框把插件面板直接放进布局，真实窗口截图里换行提示被裁掉半行。已改为面板放进 `QScrollArea`（`setWidgetResizable(True)`、无边框、透明底色），并在首次显示后按面板实际宽度把窗口撑到能完整显示；状态行文字变长时同样加高。`plugins/edc_waterfall` 未改。

### 验收结果

| 项目 | 结果 |
|---|---|
| `tests.extensions.test_plugin_settings_dialog` + `tests.extensions.test_plugin_dialog` | 45 项通过 |
| `python -m unittest discover -s tests/extensions -t .` | 396 项通过 |
| `python -m unittest discover -s tests/plugins -t .` | 133 项通过 |
| `tests.integration.test_plugin_management_entry` + `test_update_context_menu` + `test_plugin_derived_flow` | 16 项通过 |
| 全量 `python -m unittest discover -s tests -t .` | 2652 项通过、0 失败（2026-12-05，242.167 秒，单进程；日志 `.local/logs/full_regression_final.log`） |
| `scripts/validation/verify_plugin_management.py`（真实窗口） | 69 项全部通过；截图在 `.local/outputs/plugin_management/` |
| `scripts/validation/verify_derived_waterfall.py`（真实窗口 + WSe₂，步长 0.05） | 25/25 项通过；截图在 `.local/outputs/derived-waterfall/` |
| 截图视觉核对 | 已执行：逐张查看 `manager_window.png`、`settings_plugins_dark.png`、`settings_plugins_light.png`、`settings_dialog_dark.png`、`plugin_settings_dialog.png`、`plugin_settings_dialog_dark.png`、`plugin_settings_dialog_dark_fresh.png` |
| 维护者人工视觉复核 | 未执行 |
| 冻结包与安装器验收 | 未执行 |

### 真实窗口与截图核对

- `scripts/validation/verify_plugin_management.py`（真实窗口，2026-12-05）：**69 项全部通过**（对话框滚动区修复后在最终代码上重跑，计数与截图一致；其中一项如实记录窄窗实际尺寸）。首次运行失败的原因不是 OpenGL，而是脚本过期：导航期望里还有「去噪参数」，而 `bandscope/ui/settings_dialog.py` 现在只有「计算与显示」「应用管理」两类，`settings.denoise` 也已不存在，脚本在 `nav.topLevelItem(2).child(0)` 处抛 `AttributeError`。这处漂移早于本次改动（脚本最后改动在 `42a712e`，`settings_dialog.py` 在 `83ec229` 又改过；本次 diff 没有碰这两个文件）。已按 `settings_dialog.py` 现有结构修正索引与期望、删除已不存在的去噪页检查，并补上「未加载插件的设置入口显示但禁用并说明原因」检查。
- 截图核对（`.local/outputs/plugin_management/`）：
  - `manager_window.png`：已安装列表为「名称 / 版本 / 状态 / 设置」四列；`edc_waterfall`（待重启加载）行尾有「设置」按钮且为禁用样式，`平带增强`（未声明 `plugin_settings`）行尾没有按钮。
  - `settings_plugins_dark.png`、`settings_plugins_light.png`：脚本请求 646×400，窗口被抬到布局最小尺寸（实测 `size()` 与 `minimumSizeHint()` 一致），本次 725×475 逻辑像素、截图 906×594 物理像素（`QT_SCALE_FACTOR` 1.25）。最小宽度链路已实测：窗口 = 导航固定宽 174 + 外边距 24 + 间距 12 + 插件页最小宽；插件页 = 面板最小宽 + 页边距 36；面板 = 「安装位置」标签最小宽 + 面板左右边距 32（两次诊断实测 441→473→719 与 452→484→730，差值一致）。标签不换行，宽度随临时目录名长度变化，所以窗口最小宽几次运行实测 716 / 719 / 722 / 725 / 726 / 730；高度下限 475。入口按钮完整可见，不裁切、不重叠；状态列的「待重启加载」折成两行；该高度下列表区出现纵向滚动条，只显示第一行（此前 726×619 的截图里两行都可见）。
- `scripts/validation/verify_derived_waterfall.py .local/data/WSe2_step.npz --step 0.05`（真实窗口 + 真实 WSe₂ 数据，2026-12-05）：**25/25 项通过**，覆盖条目入口、对话框弹出、「保存为新建默认值」写入本机设置、新建页立即使用默认值、「应用到当前结果页」提交到当前页。
- 深色主题下的管理页（`.local/outputs/derived-waterfall/settings_dialog_dark.png`）：已加载插件的「可用」设置入口为深色样式，没有浅色块；表头、状态列与操作按钮正常。
- 对话框截图核对（`.local/outputs/derived-waterfall/`）：`plugin_settings_dialog.png`（浅色）、`plugin_settings_dialog_dark.png`（切到深色后已打开的对话框）、`plugin_settings_dialog_dark_fresh.png`（深色下重新打开的对话框）三张都显示标题「EDC 瀑布图（edc_waterfall）」、插件面板、「保存为新建默认值」「应用到当前结果页」「关闭」与状态行完整可见；深色下面板区域没有浅色块，提示文字三行完整。

## 未执行与待办

- 维护者人工视觉复核：深浅主题下行内按钮与对话框观感、窄窗布局、禁用入口 tooltip。截图已由本次会话逐张查看，维护者本人的复核仍待办。
- 窄窗（脚本请求 646×400，实际被抬到布局最小尺寸：本次 725×475，最小宽度随「安装位置」路径长度在 716–730 间浮动）下，状态列的「待重启加载」折成两行、列表区出现纵向滚动条；都不裁切。是否给状态列最小宽度或列表区最小高度，待维护者判断。
- 冻结包与安装器验收。
- EDC 插件面板提示仍写「应用当前瀑布图」（`plugins/edc_waterfall/settings_panel.py:63`），`plugins/edc_waterfall/README.md` 也仍写「插件管理 → 插件设置」，与新按钮名不一致；改它要提升插件版本并重新打包发布，本轮不改。
- 运行中切换主题：`apply_theme()` 按计划未改动。已用截图核对——切到深色后已打开的对话框、深色下新建的对话框、以及深色下「可用」的行内入口按钮（`settings_dialog_dark.png`）都是深色样式，面板区域无浅色块、文字完整；细节观感仍待维护者复核。
- 已随 v1.26.0 发布 GitHub 与 MatElab（2026-12-10），主程序版本号 1.26.0。

## 不做的事

- 不改插件协议（`api_version`、能力集合、`Plugin` 抽象方法）。
- 不改登记表 schema、默认值存储与 `PluginSession` 设置方法签名。
- 不改 `plugins/edc_waterfall` 代码（避免插件版本与打包变动）。
- 不为未加载插件导入代码；安装、启停与卸载仍然重启后生效。

## 下一步

1. 维护者做人工视觉复核（深浅主题、窄窗、禁用入口提示、运行中切换主题）。
2. 需要发布时按发布流程升版本号、跑全量回归、打包签名与发布（需另行授权）。
3. EDC 插件面板文案与插件 README 的同步，放到插件下次提升版本时一并处理。
