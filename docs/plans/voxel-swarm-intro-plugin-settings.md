# 体素蜂群入场：参数设置移入插件管理设置入口

- 日期：2026-12-05
- 状态：已实施，已随 v1.26.0 发布 GitHub 与 MatElab（2026-12-10）。插件代码、清单、README、单元测试、入场集成测试与真实窗口验收脚本都已改完并实际跑过；验证结果见「验收结果」。未执行项只剩维护者人工视觉复核与冻结包、安装器验收。
- 本文是该事项唯一状态主记录。
- 前置：宿主侧的条目级设置入口由另一会话实施（见 [插件参数设置：插件管理条目级入口](plugin-settings-entry.md)），本任务只改插件侧，不改宿主文件与协议。

## 目标

把「体素蜂群入场」插件的全部参数设置（总开关、时长、粒子数、磁力、旋进、散开范围、粒子尺寸）从三维视图「外观」页的卡片，移到插件管理「已安装」列表里本插件条目末尾的「设置」入口；外观页卡片只保留「重播入场效果」。

## 维护者决定

- 维护者要求先等另一工作区（宿主设置入口）跑完再自动开始，不再追加问卷；设计取舍由本任务自行决定，并在交付说明里写明。

## 负责范围与接口约定

| 范围 | 归属 | 说明 |
|---|---|---|
| 参数面板 | 插件 `plugins/voxel_swarm_intro/settings_panel.py`（新增） | 总开关、六个滑块、「恢复默认」、动态提示与固定说明；`set_params()`；`changed` 信号 |
| 外观页卡片 | 插件 `controls.py` | 只剩「重播入场效果」与参数位置提示 `SETTINGS_HINT`，不含任何参数控件 |
| 协议入口 | 插件 `entry.py` | `create_settings_panel()` / `export_settings()` / `restore_settings()`；`export_state()` 返回空字典，`restore_state()` 忽略旧值 |
| 清单与说明 | 插件 `plugin.json`、`README.md` | 版本 1.2.0 → 1.3.0，能力增加 `plugin_settings`；`api_version` 5 与 `requires_app` 不变 |
| 宿主 | 不改动 | 设置对话框、条目入口、设置协议与 `PluginSession` 方法签名都不动 |

接口约定（沿用宿主已有协议，不新增、不修改）：

- 宿主打开对话框前先按已保存默认值复位插件（`restore_settings`），再创建面板（`create_settings_panel`）；「保存为新建默认值」经 `export_settings` 取走当前参数写进本机设置。
- 关闭对话框时宿主释放面板（`setParent(None)` 加 `deleteLater()`），插件在面板销毁时丢弃未保存的改动。
- 参数是插件级设置：`export_state()` 不再产出页面参数，`restore_state()` 忽略旧页面与复现文件里的值，否则逐页状态会覆盖全局设置。

## 关键取舍

- 参数改为插件级设置，唯一编辑入口是条目末尾的「设置」；旧复现文件里保存的本插件参数不再生效。
- 重播按钮留在外观页卡片：它是对当前三维视图的动作，不搬进设置对话框。
- 对话框里的改动即时生效；关闭对话框时未保存的改动丢弃，参数回到宿主保存的默认值（没有保存值就回出厂默认）；启动后第一次拿到宿主句柄时载入已保存默认值。
- 关闭总开关时点重播不再调用宿主，直接提示到设置入口重新开启，避免原来「请确认当前是三维视图」的误导文案。
- 面板尺寸按宿主对话框的实际尺寸链设计：六个滑块排成两列三行（滑块最小宽度 240），把高度压到宿主滚动区的初始高度以内；`sizeHint()` 比 `minimumSizeHint()` 多留 32 像素纵向滚动条余量；开关按控件自身尺寸提示固定（约 51×32）。原因见「真实窗口发现并修复的缺陷」。

## 实施结果

### 落地实现

- **参数面板**（新增 `settings_panel.py`）：`SwarmSettingsPanel(params, parent=None)`；`changed` 信号；`set_params()` 与 `refresh_from_state()` 不触发 `changed`；`sizeHint()` 留宽度余量；导出 `NOTE_TEXT`、`SLIDER_MIN_WIDTH`、`GRID_COLUMNS`、`COLUMN_SPACING`、`ROW_SPACING`、`WIDTH_HEADROOM`。
- **外观页卡片**（重写 `controls.py`）：`SwarmPanel(parent=None)` 只有「重播入场效果」按钮与 `SETTINGS_HINT` 提示，保留 `replay_requested` 信号。
- **协议入口**（重写 `entry.py`）：`create_panel()` 与 `create_settings_panel()` 首次拿到宿主句柄时载入已保存默认值；设置面板每次新建，`destroyed` 经闭包按面板身份触发回退，旧面板销毁不覆盖新面板的改动；`_apply_params()` 在参数确实变化时丢掉已准备的粒子并同步仍然开着的面板；`_warn_newer_schema()` 对更新的 schema 给出提示；`export_state()` 返回空字典、`restore_state()` 忽略旧值；`release()` 清空面板与宿主引用。
- **清单**：`plugin.json` 版本 1.3.0，`capabilities` 增加 `plugin_settings`。
- **测试**：新增 `tests/plugins/voxel_swarm_intro/test_settings_panel.py`；重写 `test_controls.py`、`test_entry.py`（设置协议、保存默认值、关闭丢弃、旧面板销毁不覆盖新面板、逐页状态不再携带参数）；`tests/integration/test_volume_intro_flow.py` 的窗口注入内存设置以隔离注册表，三处面板测试改用设置面板，新增三项设置入口端到端测试。
- **验收脚本**：`scripts/validation/verify_volume_intro.py` 增加 `settings` 阶段（入口存在、对话框弹出、面板含总开关与六个滑块与「恢复默认」、不含重播、外观页卡片只剩重播、改动即时生效、保存默认值、关闭丢弃、重新打开显示已保存值、面板完整落在视口内）与两张截图；`stage_replay` 改为真实点击外观页卡片按钮；三处 `restore_state` 改为 `restore_settings`。
- **文档**：插件 `README.md`（宿主要求、使用步骤、行为边界、文件表）；根 `README.md` 两处历史段落加「2026-12-05 起」括注；本计划与 `docs/plans/README.md` 索引。

### 与计划不同的地方

- 参数不再随页面保存：这是从逐页参数改为插件级设置的必然结果，旧复现文件里的本插件参数会被忽略。
- 面板从单列改成两列三行：单列时面板高度超过宿主滚动区的初始高度，出现纵向滚动条并把视口挤窄，右侧数值被裁。

## 验收结果

| 项目 | 结果 |
|---|---|
| 插件套件 `tests/plugins/voxel_swarm_intro` | 71 项通过 |
| `tests.integration.test_volume_intro_flow` | 25 项通过 |
| 全量 `python -m unittest discover -s tests -t .` | 2675 项通过、0 失败（2026-12-05，253.746 秒，单进程；日志 `.local/logs/full_regression_after_swarm_settings_final.log`） |
| `scripts/release/build_plugin.py voxel_swarm_intro` | 通过；产物 `BandScope-voxel_swarm_intro-1.3.0.bsplugin`，17558 字节，sha256 `7d9bd747d69b93e921f150a30faf2ae4c8f91f22061f1b0900a2b42be2afddb9`，连续两次打包摘要一致 |
| `scripts/validation/verify_volume_intro.py`（真实窗口 + WSe₂） | 55 项全部通过、退出码 0；报告与截图在 `.local/outputs/volume-intro-settings-final/`。6 万粒子每帧最大 59.9 ms（判定 ≤ 60 ms）、中位 44.5 ms；20 万粒子最大 51.7 ms、中位 36.2 ms |
| 截图视觉核对 | 已执行：逐张查看 `settings_dialog.png`、`plugin_manager.png`、`replay_final_scene.png` 与 `replay_final_window.png`。窗口截图的三维画布是全黑的，上一版发布验收（`.local/outputs/volume-intro-reveal-1.25.0/auto_final_window.png`）同样全黑，是 `QWidget.grab()` 抓不到 VTK OpenGL 画布的既有局限；场景帧缓冲截图正常 |
| 维护者人工视觉复核 | 未执行 |
| 冻结包与安装器验收 | 未执行 |

性能阶段的 6 万粒子帧预算在本次三次运行里分别是 62.0 ms（失败，紧接全量回归之后跑）、57.7 ms 与 59.9 ms（通过），判定阈值是 60 ms，中位约 44 ms。入场渲染路径本次没有改动，这项判定在这台机器上本来就贴近阈值。

全量回归与真实窗口验收之后只改了三处注释（面板里 `WIDTH_HEADROOM` 的注释、验收脚本的一处注释，以及下一节「原因」的表述），不影响行为；插件包按最终内容重新打过，插件套件 71 项复跑通过。

首次真实窗口验收（修复前）是 53 项通过、1 项失败：失败的是上面这项帧预算，通过的自动断言里没有一项能看出面板被裁，裁切只在截图里可见。

## 真实窗口发现并修复的缺陷

首次真实窗口验收的设置对话框截图里，参数面板右侧的数值被裁掉（`4.0` 只剩一半），底部「恢复默认」被横向滚动条截断，总开关渲染成一个圆。自动断言全部通过，只有截图能看出来。

- **原因**：宿主对话框按面板 `sizeHint()` 定宽，滚动区视口再扣掉纵向滚动条；面板的最小宽度（单列滑块 280）等于 `sizeHint()`，视口比面板窄 6 像素，右侧数值被视口裁掉，只剩一条约 6 像素高的横向滚动条能拖过去（首次截图里「恢复默认」下方那条细横条就是它）。开关是自绘控件，轨道圆角半径取高度的一半，写死 36×20 时高度被控件自身的最小尺寸提示顶到 32，36×32 的轨道加 26 像素的拨杆看起来就是一个圆。
- **修复**（只在插件侧）：滑块最小宽度降到 240 并排成两列三行，面板高度从 494 降到 320，落在宿主滚动区的初始高度（应用字体下 24 倍字高约 408）以内，不再出现纵向滚动条；`sizeHint()` 比最小宽度多留 32 像素，滚动条出现时视口仍然放得下；开关按自身尺寸提示固定。
- **复测**：真实窗口加应用字体下，面板宽度 532 等于视口宽度 532，六个数值标签右边缘都在视口内，没有横向或纵向滚动条。
- **防回归**：`stage_settings` 增加「设置面板完整落在对话框视口内（不横向裁切）」断言；插件测试增加尺寸提示余量、两列网格与开关尺寸三项。

## 未执行与待办

- 维护者人工视觉复核：设置对话框的观感、开关样式、两列布局在窄屏下的表现。
- 冻结包与安装器验收未执行；已随 v1.26.0 发布 GitHub 与 MatElab（2026-12-10），主程序版本号 1.26.0。
- 旧复现文件里保存的本插件参数不再生效，属于有意行为，发布说明里需要写明。

## 不做的事

- 不改宿主文件、设置协议、能力集合与 `api_version`。
- 不改 `swarm.py` 的数值实现（`SwarmParams.to_state()` 与 `from_state()` 复用为设置状态）。
- 不把重播按钮搬进设置对话框。

## 后续调整（2026-12-08）：移除重播入口

维护者决定：多视图下拖入 3D 结果页不会重播入场（入场标志只在真正加载文件时置位，第一次三维渲染时取走），而「重播入场效果」在多视图里依赖单一画布，因此直接移除插件的重播功能。范围只限插件侧：宿主 API `PluginHostV5.replay_volume_intro()` 与宿主测试保留不动。

改动：

- 删除插件 `controls.py`（三维「外观」页卡片）。`entry.py` 的 `create_panel()` 只接下宿主句柄、载入已保存默认值并返回 None（宿主按「无面板」处理）；删除 `_on_replay_requested()` 与 `_panel` 引用。
- 插件 `README.md` 去掉卡片与重播的说明；`tests/plugins/voxel_swarm_intro/test_controls.py` 删除；`test_entry.py` 与 `tests/integration/test_volume_intro_flow.py` 去掉重播用例，改为断言不再提供卡片、宿主不挂载卡片、没有卡片时宿主句柄仍然绑定。
- `scripts/validation/verify_volume_intro.py` 去掉点击卡片的 `replay` 阶段与相关断言，设置入口阶段改为断言三维「外观」页不再挂出本插件的卡片；经宿主会话发起的重播（组合验收、性能、交互取消）保留。
- `docs/plans/README.md` 索引同步。

验证：

| 项目 | 结果 |
|---|---|
| 插件套件 `tests/plugins/voxel_swarm_intro` | 83 项通过 |
| `tests.integration.test_volume_intro_flow`、`test_volume_transition_flow`、`tests.extensions.test_volume_intro_session`、`test_volume_intro` | 165 项通过 |
| 分目录重跑 `core` / `exporting` / `extensions` / `plugins` / `processing` / `rendering` / `ui` / `updates` | 全部通过（`tests/support` 没有测试） |
| 全量 `python -m unittest discover -s tests -t .` | 未完成：1470 项通过后进程在 `tests/integration/test_path_slice.py` 原生崩溃（退出码 0xC0000409），崩溃点在另一项在做的切片定位器代码 `bandscope/app/slice_locator_integration.py`（未跟踪，运行期间仍在被改写）；与本改动无关 |
| `scripts/validation/verify_volume_intro.py`（真实窗口 + WSe₂） | 未执行 |
| 插件包重新构建 | 未执行 |

未改动：插件版本号（仍为 1.5.0）、清单能力集合、`api_version` 与 `requires_app`。

## 下一步

1. 维护者做人工视觉复核（设置对话框、开关样式、两列布局）。
2. 需要发布时按发布流程升主程序版本号、跑全量回归、打包签名与发布（需另行授权）；插件包随同一 Release 发布。
3. 发布收尾后把本计划与材料归档到 `docs/archive/`；人工视觉复核未完成时保留对应开放事项。
