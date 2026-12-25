# 第 3 阶段界面结构契约（集成任务定义）

> 归属：1.x 业务功能恢复任务（`full-pluginization-parity.md` 阶段 3，56 项待修）。
> 依据：`.local/outputs/parity/phase3-design-proposal.md`（设计提案）+ 集成任务裁定。
> 原则：**以 v1.28.0 的控件形态、操作层级和业务规则为准**；2.0 的新增能力只有在不改变旧流程语义时才保留。

## 0. 集成任务已落地的契约新增（各子任务直接使用，不要重复定义）

`bandscope/contracts/ui.py`：

- `SLOT_IDS` 新增 `canvas.selection_toolbar`。
- `ANCHOR_IDS` 新增 `canvas.selection_toolbar: (anchor:sel.edc, anchor:sel.slice_dos, anchor:sel.new_region)`；
  `canvas.floating_toolbar` 末尾新增 `anchor:tool.preset_3d`、`anchor:tool.reset`、`anchor:tool.axes`、`anchor:tool.flip`、`anchor:tool.focus`。
- 新常量 `SUBMENU_TITLES = {anchor:ctx.analysis_submenu: 处理分析}`。
- `WorkspaceContext` 新增 `view_count`、`page_params`、`active_tool_ids`、`scan_frames`、`return_3d_page_id`。
- `VisibilityPredicate` 新增 `min_view_count`、`tool_ids`、`min_scan_frames`（`matches()` 已实现）。
- `SlotContribution` 新增 `enabled_when`（与 `when` 同构；不可见→隐藏，可见但不满足→保留并禁用）。

`bandscope/contracts/services.py`：

- 新事件主题 `EVENT_CANVAS_TOOL_CHANGED = "canvas.tool_changed"`。
- `ICanvasService` 新增 `request_refresh`（第 2 阶段）、`reset_view_camera`、`toggle_slice_locator`、`slice_locator_toggle_hit`。
- `IWorkspaceService` 新增 `resolve_return_3d_page`。
- 架构守护的 `EXPECTED_SLOT_IDS` / `EXPECTED_ANCHOR_IDS` 已同步；严格模式 53 项通过。

**同步项（各子任务按需更新自己那部分）**：各插件 `plugin.json` 的 `contributes.ui_slots`、`docs/development/plugins.md`。

## 1. 框选次栏（G4-001 / G5-003 / G1-016）

- 宿主：`builtin.shell` 提供 `FloatingSelectionPanel`，承载新槽位 `canvas.selection_toolbar`，锚定在框选工具按钮旁；
  显隐由 `WorkspaceContext.active_tool_ids` 含 `builtin.crop_selection:selection` 驱动（`VisibilityPredicate.tool_ids`）。
- 贡献：`builtin.spectral_analysis` 贡献「生成 EDC」（`anchor:sel.edc`）与「切片内强度积分」（`anchor:sel.slice_dos`）；
  `builtin.crop_selection` 贡献「新增框选范围」（`anchor:sel.new_region`）。顺序即锚点顺序，文字与 1.x 一致。
- 可用性用 `enabled_when`（G5-002 / G4-002 / G4-003）：EDC 需要有效选区；切片内强度积分需要**至少两个扫描帧**（`min_scan_frames=2`）；
  「新增框选范围」在框选工具激活且当前页可框选时可用。
- 主工具条**不再**常驻 E/T 按钮（G4-001 / G5-002）。

## 2. 「处理分析」右键子菜单（G5-001 / G6-074）

- 由 `builtin.canvas` 在 `build_canvas_context_menu` 中按 `SUBMENU_TITLES` 把同一锚点的动作收进**真实 QMenu**；
  该锚点没有任何可贡献动作时**整个子菜单不创建**（1.x「无可用动作时整块隐藏」）。
- 顺序：能级态密度(10) → EDC 瀑布图(20) → 二阶导(40)。外部插件 `plugins/edc_waterfall` 继续用同一锚点。
- 分析项的可用性按页型 + 页面参数判定（G5-004 / G5-005），不是「有数据源即可用」。
  - 3D 主页：两项都可用；主页切片态按 1.x 代码保留「能级态密度」条目（运行时拒绝），不按分片文字隐藏。
  - 沿能量轴积分得到的 XY 页：不列出这两项。
  - 沿 X / Y 积分的二维切片：两项重新可用。
  - 右键命中 1D 结果页（如 DOS 结果页）：不沿用来源页的分析项；无可用动作时隐藏整个子菜单。
- 曲线操作（复制/粘贴曲线、取对数）只在 1D / 1d_comparison 页出现（G5-006）。

## 3. 悬浮工具栏的显隐与启用

- **采用 1.x 字面条件**（把提案里列出的 4 项「有意差异」回退为 1.x 条件）：
  显示坐标按 1.x 条件显示；旋转在 1D 页按 1.x 条件；框选/裁剪在 1D 页按 1.x 的「显示但禁用」；
  「返回 3D」按 1.x 的来源链解析（`IWorkspaceService.resolve_return_3d_page`）。
- XY / XZ / YZ 切片按钮：仅 3D 体积态可见（`view_kinds=("3d",)`）；2D 页不渲染、不点击报错（G4-023）。
- 切片页保留「返回 3D」（`anchor:tool.preset_3d` 与相机预设同锚点互斥承载）（G4-022）。
- 路径切片按钮：仅当前页可作为 XY 路径来源时可见（G4-025）。
- 裁剪 / 框选按钮：按当前视图页面与数据源判定可用性；路径切片页与普通 2D/3D 页一样在存在数据源时可用，无数据页不可激活（G4-005）。
- 「专注画布」放大：仅 `min_view_count=2` 时可用，单视图隐藏（G3-010 / G1-023）。
- 1D 结果页**不再整体隐藏**悬浮工具栏（G1-015）：把 `"1d"` 纳入可见视图类型，由各工具自己的 `when` 控制单个按钮。
- 工具按钮尺寸与样式回到 1.x：普通工具 28×26（icon 16）、预设 34×26（nav_tab），顺序与分组按 `canvas_overlay.py:1082-1101`（G1-018 / G4-006 / G4-024）。
- 悬浮工具栏按视图保存/恢复状态（位置比例、各贡献控件的 checked/enabled），并在网格几何变化、对话框出现时让位与重定位（G1-019 / G1-020 / G1-021）。

## 4. 数据源切换器（G1-010 / G2-009，集成裁定）

- **顶栏为唯一入口**：`builtin.workspace` 向 `anchor:tb.source_switcher` 贡献「单源徽标 + 可编辑 SourceSwitcherGroup」；
  0 源隐藏、1 源只读徽标、≥2 源显示下拉并带 1.x 的宽度与动画。
- **移除** `builtin.data` 的顶栏只读 QComboBox 与 `builtin.workspace` 左栏 `SourceSwitcherBar`（含其 `contributes.ui_slots` 声明）。
- 别名内联重命名、0/1/2/3 源显隐规则按 `source_switcher.py:30-129` 恢复。

## 5. 3D 视角预设与切片（G3-007 / G4-022 / G4-024）

- XY / XZ / YZ 是**切片动作**，仅 3D 体积态可见；按钮为 34×26 nav_tab + 1.x 完整 tooltip。
- 「3D」按钮由 `builtin.display_controls` 的相机预设（`anchor:tool.preset_3d`）与 `builtin.slicing` 的「返回 3D」同锚点互斥承载。
- 相机预设服务保留 1.x 的 `xy = 89.999°`（避开极点退化）、xz、yz 三个预设，供按钮与 Agent 共用。

## 6. 显示对象卡片（G4-018，集成裁定）

- **移除**卡片头部的新建/删除区域按钮，恢复 1.x「标题 + 下拉框 + 锁定」一行形态；增删区域走既有右键菜单与画布交互。

## 7. 未聚焦视图的定位器（G4-027 / G1-022）

- 由 `builtin.workspace` 在装配中央区域时注册 `set_inactive_press_handler`；命中与切换委托给
  `ICanvasService.slice_locator_toggle_hit` / `toggle_slice_locator`，聚焦后再回调切换。

## 8. 其余归属明确的条目

- 外壳：全局快捷键（G1-009）、状态栏（G1-011）、三栏宽度与页序持久化（G1-012）、设置按钮浮雕样式（G1-013）、
  未被消费的契约槽位 `page_tree.context_menu` / `settings.categories`（G1-031，需给出结论并保持文档一致）。
- 工作区：视图网格宿主胶水（G1-022）、放大状态（G1-023）、关闭最后视图保留当前页（G1-024）、删除焦点回退（G1-025）、
  级联删除事件顺序（G1-026）、删除根页=关闭数据源（G1-027）、每源导航状态（G1-028）、同页多视图（G1-029）、
  第 7 视图反馈（G1-030）、数据源摘要卡（G2-008 / G1-033）。
- 画布：相机 sink 的页面/聚焦校验（G3-004）、相机持久化（G3-005）、显示坐标入口（G3-009）、Esc 两级退出（G4-004）、
  3D 裁剪子页继承相机（G4-008）、右键菜单装配（第 2 节）。
- 插件侧：图像翻转接线（G3-008）、右侧卡片顺序（G3-020）、自动开主页触发条件（G2-001 / G3-028）、
  顶栏「导出」打开出版图窗口并绑定 Ctrl+S（G5-022）。

## 9. 验证要求

- 不得放宽任何现有断言；新增测试必须覆盖：次栏三项的文字/顺序/可用条件、子菜单层级与空时隐藏、
  各工具在 10 类页面/状态下的显隐与禁用、单一切换器入口、切片按钮只在 3D、1D 页悬浮栏可见、
  快捷键注册与焦点隔离、第 7 视图反馈。
- 自动化只用离屏 + 合成数据；**不要**在子任务里启动原生窗口。
- 视觉与时延的实测由集成任务在独占前台时统一执行。

## 10. 边界

- `bandscope/contracts/**` 由集成任务维护：需要新增声明时先说明再由集成任务落地。
- 工作区已有未提交的 1.x 外观恢复改动与第 2 阶段成果：只做定点修改，不得回退。
- `bandscope/builtin/shell/slots.py` 的宿主改动（`enabled_when`、新槽位宿主、次栏面板）由外壳子任务负责；
  插件侧子任务只贡献 `SlotContribution`，不改宿主。