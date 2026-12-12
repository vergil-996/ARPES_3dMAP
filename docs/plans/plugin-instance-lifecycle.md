# 方向 E · 插件宿主与生命周期

同一 BandScope 窗口中，用相同插件 ID 的新实例接替旧实例。切换完成后，只有新实例能操作宿主；旧实例的排队信号只能清理各自的资源，窗口里其他插件继续工作。

## 首轮验收边界

维护者已选定「验收到宿主能安全替换单个插件实例」。由宿主内部入口接收一个已通过兼容性检查的候选实例或构造方法，测试可直接驱动替换。源码目录加载、模块命名空间、登记表隔离和「开发中」页签由《插件沙箱通道与会话内热加载》专项接续。

从总计划 A–D 沿用数据源与页面归属、视图焦点和已有结果页的显示与导出规则。有效的新任务沿现有路径登记结果；替换本身不切页、不改焦点。已安装插件的启停、升级及回滚继续走现有安装流程。

## 现状与替换顺序

`integral_demo` 的工作线程先从未完成集合移除任务，再向 Qt 主线程发完成信号。此时线程可能已经空闲，完成信号仍在队列里。`PluginSession._notify_plugin_task` 按插件 ID 查找当前实例，所以仅靠取消任务或等线程空闲，无法判断这个信号属于哪次加载。

建议按下列顺序实施。每步均以一个插件 ID 为操作范围，实例标识只在宿主内部使用。

1. **记录实例归属。** `PluginSession` 为每次挂载分配独立标识，宿主句柄、任务提交记录、面板及动画都能核对所有者。用同 ID 的两个实例验证：旧句柄无法借用新实例的权限提交任务、请求刷新或写默认值。

2. **停止接收旧实例的工作。** 开始替换时封住旧入口，先登记失效边界，再请求取消。只等待目标实例正在执行的工作；成功、失败、取消三种信号在建页、报错、写缓存或通知插件之前核对归属。用已完成但尚未投递的信号，以及被其他插件占满的队列，分别验证判断条件。

3. **按所有者释放资源。** 摘除外观与分析卡片，关闭对应设置窗口，断开旧信号。复用入场、过渡和双视图迁移动画已有的收尾逻辑，恢复受影响画布，清理定时器、叠加层与观察器。使该插件的派生动作和派生页缓存失效，保留已生成的分析结果页。待任务退出后对旧实例调用一次 `release()`。

4. **挂载并交接。** 给新实例创建独立宿主句柄，按能力挂载一份面板并送入当前上下文。让新实例提交一次分析，核对结果的来源页；再投递旧任务和旧设置窗口的延迟信号，核对新面板、结果页和诊断状态。

## 失败与重试

沿用热加载专项的有界取消约定。建议等待期间保持界面响应；目标任务超时则报告该插件仍在退出，暂留旧实例以供安全收尾，保持其新操作入口关闭。等任务真正结束后可以重试。重复请求不得重复释放或产生第二份面板。

若旧实例已释放、新实例挂载中途失败，建议回收新实例已创建的资源，将该插件记为本会话未运行并保留原因。验收时以可用候选再次挂载，核对其他插件始终可用。

## 验收场景

- **积分分析。** 分别延迟投递旧任务的成功、失败、取消信号。三种情况均只清理旧快照与配方提交记录，旧回调次数和新增结果页数均为零；新任务能正常完成，原有结果页仍可查看和导出。

- **设置窗口与双视图迁移。** `voxel_swarm_intro` 迁移中触发替换，两端体素恢复，观察器和定时器均已清理。打开新设置窗口后再投递旧窗口的延迟关闭事件，新面板应可继续操作。入场和单视图过渡分别覆盖同一退出路径。

- **隔离与恢复。** 并行启用第二个插件。覆盖连续两次替换、取消超时、候选挂载一半时失败、重试和窗口关闭。按实例核对释放次数、剩余面板、派生动作和缓存；第二个插件的任务、面板和当前视图继续可用。

## 实施位置与验证

`bandscope/extensions/plugin_host.py` 统筹实例与回调，`analysis_host.py` 提供目标任务的结束判定，`plugin_manager.py` 负责实例释放，`derived_host.py` 负责派生缓存。设置对话框与卡片管理沿用现有入口，增加所有者校验。共享主窗口或公开插件 API 如需调整，先向集成任务说明接口需求。

实施时以合成插件制造延迟与失败，复用 `tests/extensions/test_plugin_lifecycle.py`、`test_plugin_settings_dialog.py`、`test_volume_migration_session.py` 和 `tests/integration/test_plugin_analysis_flow.py`、`test_plugin_derived_flow.py`。定向回归后运行 `python -m unittest discover -s tests -t . -v`；在真实窗口由宿主入口触发积分分析与双视图迁移替换，记录面板数量、两端恢复情况及第二个插件的操作结果。

## 实施与验收记录（2026-12-11）

- 状态：首轮已实施，改动未提交。宿主内部入口是 `PluginSession.replace_instance(plugin_id, candidate, *, timeout_ms=2000)`，候选可以是已通过兼容性检查的实例或构造方法；等待由 20 ms 定时器驱动（`poll_replacements()`），没有事件循环时由调用方自己推进。
- 实施位置：`plugin_host.py`（实例标识与封口、任务回调归属、按所有者释放、挂载交接、失败与重试）、`analysis_host.py`（按实例记录归属、排队任务直接出队、`owner_active` 结束判定）、`plugin_manager.py`（`retire_instance` / `release_retired` / `adopt_instance` / `mark_not_running`，不写登记表）、`derived_host.py`（`invalidate_plugin`）、`plugin_settings_dialog.py` 与 `plugin_dialog.py`（设置窗口按身份释放与遗忘、替换期间禁用入口）。公开插件 API 与主窗口未改。
- 自动化：新增 `tests/extensions/test_plugin_instance_replacement.py`（17 项）；`test_plugin_lifecycle.py`、`test_plugin_settings_dialog.py`、入场／过渡／迁移三个会话测试与两个集成流程各补替换用例。`tests/extensions` 543 项、插件相关集成流程 59 项、`tests/plugins` 185 项通过。
- 全量回归：按包分段 3534 项，14 项失败全部在 HEAD 的干净工作树里复现，与本次改动无关：`ui` 整包 8 项（`test_axis_interval_bar` 2、`test_momentum_calibration_dialog` 5、`test_canvas_overlay` 1）与 `exporting` 整包 1 项（`test_orientation_preview`）在 HEAD 整包运行时同样失败、单独运行可通过；`test_crop_controls` 1 项与 `test_view_isolation` 4 项在 HEAD 单独运行即失败。单进程全量未运行。这次回归之后源码还有三处收紧；此后触碰改动模块的测试已全部按最终代码重跑通过（`tests/extensions`、`tests/plugins`、插件相关集成流程，以及 `test_view_recipe_roundtrip`、`test_volume_multiview_swarm`、`test_update_context_menu`、`test_matelab_source`），其余包不导入改动模块，沿用收紧前的结果。
- 真实窗口：`scripts/validation/verify_plugin_instance_replacement.py`（默认 WSe₂，隔离设置与扩展目录）37 项通过、0 失败；「两端交互观察者已移除」未执行（真实交互器读不到观察者集合，自动化里由替身交互器覆盖）。输出 `.local/outputs/plugin-instance-replacement/report.json`、5 张窗口截图与 7 张三维场景截图。
- 真实窗口的画面核对：窗口截图截不到嵌入的原生 OpenGL 窗口，所以三维画面单独从各视图画布截图。迁移播放中替换前 V1 被掏空并有粒子流出、V2 空白；替换后 V1 恢复为完整数据体、V2 的裁剪体完全点亮，两端无残留粒子；新实例再次迁移收尾后两端同样完整。日志里有 VTK 的 `wglMakeCurrent failed` 报错（265 行），各视图画布截图正常，成因未查。
- 未执行：维护者人工视觉复核；冻结包验收；单进程全量回归。
- 下一步：维护者评审并决定是否提交。源码目录加载、模块命名空间、登记表隔离与「开发中」页签仍由《插件沙箱通道与会话内热加载》接续。

[解耦总计划](decoupling-roadmap.md) · [插件沙箱通道与会话内热加载](plugin-sandbox-hot-reload.md) · [插件开发约定](../development/plugins.md)
