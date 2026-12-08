# 插件沙箱通道与会话内热加载（阶段 0）

- 日期：2026-12-07
- 状态：设计完成，待实施；未改代码、未跑测试、未做窗口验收。
- 本文是该事项唯一状态主记录。
- 上游：2026-12-07 的 Agent 化可行性评估确定方向为「插件和模型调用的宿主 API」；阶段 0 是「创造模式」（模型生成插件 → 加载 → 验证 → 迭代）的前置能力。

## 目标

让插件在**本次会话内**从源码目录加载、卸载、重载：不重启主程序、不写登记表、不改已安装通道的签名 / 摘要 / 回滚语义。沙箱插件与已安装插件走同一套清单解析、兼容判定与能力白名单，只是来源不同、生命周期由会话管理。

## 维护者决定

- 2026-12-07：确认方向为「插件和模型调用的宿主 API」；先写阶段 0 计划文档，暂不实施。

## 负责范围与接口约定

| 范围 | 归属 | 说明 |
|---|---|---|
| 记录来源字段 | `bandscope/extensions/api.py`（`PluginRecord`） | 新增 `origin`（`installed` / `sandbox`）与 `source_dir`（沙箱绝对路径）；不改 `api_version`、能力集合与 `Plugin` 抽象方法 |
| 模块命名空间 | `bandscope/extensions/plugin_manager.py` | `instantiate_plugin` / `_load_package_module` / `forget_plugin_modules` 增加命名空间参数；已安装保持 `_bandscope_plugin_<id>`，沙箱用 `_bandscope_sandbox_<id>` |
| 沙箱加载与卸载 | `bandscope/extensions/plugin_manager.py` | 新增 `load_sandbox(package_dir)`、`unload(plugin_id)`；沙箱记录不触发 `mark_healthy` / `report_init_failure` 的登记表写入 |
| 会话内卸载 / 重载 | `bandscope/extensions/plugin_host.py`（`PluginSession`） | 新增 `load_sandbox_plugin` / `unload_plugin` / `reload_plugin`；按插件 id 清理卡片、设置面板、宿主句柄、快照、派生缓存与运行期错误 |
| 退役任务过滤 | `bandscope/extensions/plugin_host.py` | 卸载时记下该插件未结束任务的 `task_id`；晚到回调只清快照，不回调新实例、不建结果页 |
| 界面 | `bandscope/extensions/plugin_dialog.py` | 新增「开发中」页签：从文件夹加载、重载、卸载、来源目录与状态；已安装页签逻辑不改 |
| 主窗口 | `bandscope/app/refactored_app.py` | 预期无需改动：会话已通过 `window.page_render` 挂卡片；若需要再补最小接入 |
| 插件契约与文档 | `docs/development/plugins.md`、`docs/development/testing.md`、`docs/architecture/repository-map.md` | 沙箱一节、`release()` 契约、测试与验收命令 |
| 测试 | `tests/extensions/`、`tests/integration/`、`tests/support/plugins.py` | 合成数据；目录型插件构造器放共享测试辅助 |
| 打包 / CI | 无预期改动 | 沙箱从用户目录加载，不进基础包；spec 里的 `assert_no_extension_sources` 保持不变 |

共享文件：按协作约定，主窗口、公开插件 API、依赖列表、打包配置与 CI 由集成任务统筹。本阶段会改 `api.py`（只加 `PluginRecord` 字段，不改协议）与 `plugin_dialog.py`，实施前先向集成任务交代接口需求。

### 接口约定

- 不新增 `api_version`、不新增能力、不改 `Plugin` 抽象方法、不改登记表 schema、不改默认值存储。
- 沙箱加载仍执行：`PluginManifest.from_mapping` → `manifest.check_compatibility(app_version)` → 实例化；能力仍按 `capabilities` 收窄。
- 沙箱不做内容摘要校验、不写登记表、不参与 `last_good` / `previous_good` / 失败候选、不受其他实例的会话租约影响。
- id 冲突：沙箱 id 不得与任何已安装 id 相同（`PluginManager.records` 以 id 为键，`_sync_record_after_install` 会就地改记录）。冲突时拒绝并给出可展示原因。
- 沙箱记录的 `path` 保持为空，`source_dir` 存绝对路径，避免 `installed_manifest()`（`plugin_manager.py:837`）与升级评估把沙箱目录当成安装内容。
- 沙箱实例的 `release()` 恰好调用一次，之后宿主不再持有引用。
- 沙箱状态只在本次会话有效，重启即消失；「提升为已安装」仍走现有安装事务（打包 → 摘要 → 登记表 → 重启生效）。

## 实施要点

1. **记录与命名空间**（`api.py` / `plugin_manager.py`）
   - `PluginRecord` 增加 `origin: str = "installed"` 与 `source_dir: str = ""`。
   - `instantiate_plugin(manifest, package_dir, *, namespace="plugin")`；模块名用 `f"_bandscope_{namespace}_{id}"`；`forget_plugin_modules(plugin_id, *, namespace="plugin")`。
   - 沙箱加载同样禁止写字节码（`sys.dont_write_bytecode`），保持源码目录干净。

2. **沙箱加载与卸载**（`plugin_manager.py`）
   - `load_sandbox(package_dir)`：目录与 `plugin.json` 存在性检查 → 清单解析 → id 冲突检查 → 兼容判定 → 实例化 → 写入 `records[id]`（`origin="sandbox"`、`source_dir` 绝对路径、`running=True`、`running_version=manifest.version`）。
   - 失败一律转成 `PluginError`（消息可直接展示），不记录到登记表。
   - `unload(plugin_id)`：`_release_record`（`:747`）+ `forget_plugin_modules`（`:509`，按记录的命名空间）+ 从 `records` 移除。
   - `mark_healthy`（`:694`）与 `report_init_failure`（`:714`）对沙箱记录直接返回，失败原因只留在会话诊断里。
   - `load_sandbox` / `unload` 不依赖 `scan()` 与 `PluginStore`：登记表异常（`registry_error` 非空、`scan()` 返回空记录）时沙箱仍可用。

3. **会话内卸载 / 重载**（`plugin_host.py`）
   - `unload_plugin(plugin_id)` 的顺序：
     1. 取消分析任务 `cancel_plugin`（`analysis_host.py:131`），把该插件未结束任务的 `task_id` 记入退役集合，并等任务真正结束（轮询 `busy_reason`，有界超时；不杀线程）。
     2. 若当前入场 / 过渡属于该插件（`_IntroRun.plugin_id` / `_TransitionRun.plugin_id`）则取消并恢复体素。
     3. 摘卡片：`window.page_render.remove_extension_card(plugin_id)`（`page_render_control.py:240`），清 `_cards` / `_analysis_cards`。
     4. 释放设置面板 `PluginSession.release_settings_panel(plugin_id)`；调用方先关闭该插件的设置对话框。
     5. 清 `_hosts[plugin_id]`、`_failed[plugin_id]` 与该插件任务的 `_snapshots` 条目。
     6. 派生：清 `_actions_cache`；按 `spec.params[DERIVED_PLUGIN_KEY] == plugin_id`（`derived_host.py:46`）找派生页并逐页 `invalidate_page`，让新实例重算。已生成的分析结果页按现行约定保留、不重算。
     7. `manager.unload(plugin_id)`。
   - `reload_plugin(plugin_id)` = 卸载 + 重新加载（沙箱从 `source_dir`；已安装仍走摘要复核）+ 重新建面板并挂载 + `notify_context(current_context())` 让新实例拿到当前上下文。失败时沙箱记录标失败并提示，不写登记表。
   - 挂载按插件粒度：把 `PluginSession.mount_cards` 与 `PluginSession.mount_analysis_cards` 里「建面板 + 挂卡片」抽成 `_mount_record(record)` 复用；沙箱记录不走 `mark_healthy` / `report_init_failure`。
   - 退役任务：`PluginSession.on_analysis_succeeded` / `on_analysis_failed` / `on_analysis_cancelled` 遇到退役 `task_id` 只清快照与提交记录，不回调插件、不建页——`_notify_plugin_task` 现在按 id 取当前实例，旧任务的回调会打到新实例上。

4. **界面**（`plugin_dialog.py`）
   - 新增第三个页签「开发中」：按钮「从文件夹加载…」（目录选择，记住上次目录）、「重载」、「卸载」；列：名称 / 版本 / 状态 / 来源目录。状态文案独立于 `status_text()`（`:139`），例如「运行中（沙箱，仅本次会话）」「未加载：<原因>」。
   - `manager.plugins()` 仍返回全部会话记录；已安装页签按 `origin == "installed"` 过滤，「开发中」页签只显示 `origin == "sandbox"`。
   - 重载 / 卸载前关闭该插件的设置对话框（`_settings_dialogs.pop(id)` + `dialog.close()`，`:484-494` 的按插件版本）。
   - 登记表异常（只读模式）不阻止沙箱加载：沙箱不读写登记表，相关提示只出现在已安装页签。
   - 其他 `manager.plugins()` 消费者不需要按来源过滤：`_plugin_effect_signature`（`refactored_app.py`）在 `instance is None` 时跳过、`export_state()` 有兜底；`_notify_plugin_load_issues`（同文件）只在启动时提示一次，那时还没有沙箱记录。

5. **文档**
   - `docs/development/plugins.md`：新增「沙箱（会话内）加载」一节（入口、生命周期、与已安装通道的区别、id 冲突规则）；插件契约补三条：`release()` 之后不再被调用；不得在模块外留全局状态、后台线程、`atexit`、连到宿主的信号；长任务必须响应 `CancelToken`，否则宿主拒绝重载。
   - `docs/development/testing.md`：新增定向回归与窗口验收命令。
   - `docs/architecture/repository-map.md`：`extensions` 行补沙箱职责。
   - `docs/plans/README.md`：索引入口（本次已加）。

## 验收标准

| 项目 | 标准 | 状态 |
|---|---|---|
| 沙箱加载（单元） | 合法目录可加载并 `ready`；清单缺字段、id 与已安装冲突、`api_version` 不在支持集合、能力不被支持、入口对象不是 `Plugin`、入口模块导入抛异常——各自给出可展示原因，且不影响其他插件 | 未执行 |
| 不写登记表 | 加载 / 重载 / 卸载 / 失败后登记表文件字节不变，无 `last_good` / `failed` 变动 | 未执行 |
| 登记表异常 | `registry_error` 非空（只读模式）时沙箱仍可加载 / 重载 / 卸载，且不触碰登记表 | 未执行 |
| 模块隔离 | 沙箱与已安装同 id 不会共存；卸载后 `sys.modules` 无该命名空间残留；源码目录不产生 `__pycache__` | 未执行 |
| 面板生命周期 | 加载后面板出现在对应页；重载后旧面板移除、新面板出现且只有一份；卸载后面板消失；设置对话框在重载前关闭 | 未执行 |
| 任务与动画 | 有未结束分析任务时重载：任务被取消、旧回调不打到新实例、不建结果页；入场 / 过渡属于该插件时被取消并恢复体素 | 未执行 |
| 派生页 | 重载后该插件的派生页按新实例重算；卸载后动作菜单不再出现该插件动作；已生成的分析结果页保留 | 未执行 |
| 回归 | `tests/extensions`、`tests/plugins`、相关 `tests/integration` 与全量回归通过 | 未执行 |
| 真实窗口验收 | `scripts/validation/verify_plugin_sandbox.py`（默认 `.local/data/WSe2_step.npz`）：加载 → 面板出现 → 改源码 → 重载 → 面板更新 → 卸载 → 面板消失，输出 `report.json` 与截图到 `.local/outputs/plugin-sandbox/` | 未执行 |
| 人工视觉复核 | 维护者复核「开发中」页签在深浅主题与窄窗下的布局 | 未执行 |

## 验证命令

```powershell
python -m unittest tests.extensions.test_plugin_sandbox -v
python -m unittest tests.integration.test_plugin_sandbox_flow -v
python -m unittest discover -s tests/extensions -t . -v
python -m unittest discover -s tests/plugins -t . -v
python -m unittest tests.integration.test_plugin_analysis_flow tests.integration.test_plugin_derived_flow tests.integration.test_plugin_management_entry tests.extensions.test_plugin_lifecycle tests.extensions.test_plugin_manager -v
python -m unittest discover -s tests -t . -v
python scripts/validation/verify_plugin_sandbox.py .local/data/WSe2_step.npz
```

其中 `tests.extensions.test_plugin_sandbox`、`tests.integration.test_plugin_sandbox_flow` 与 `scripts/validation/verify_plugin_sandbox.py` 是本阶段要新建的，当前还不存在；其余命令现在即可运行。

## 不做的事

- 不改 `api_version`、能力集合、`Plugin` 抽象方法、登记表 schema、默认值存储。
- 不改已安装通道：安装、启用/停用、卸载、恢复仍然重启后生效；不做「替换已安装版本免重启」。
- 不做文件监听自动重载（阶段 0 由界面按钮触发）。
- 不做模型客户端、宿主动作注册表、通用结果页、进程外执行。
- 不做沙箱插件「提升为已安装」的自动化。
- 不改 `plugins/` 下四个示例插件的代码。

## 风险与待确认

- **并行改动与行号**：2026-12-07 写计划时，工作树上有另一任务的未提交改动，涉及 `bandscope/extensions/plugin_host.py`、`bandscope/extensions/volume_intro.py`、`bandscope/rendering/render_core.py`、`bandscope/app/refactored_app.py`、`bandscope/app/crop_integration.py`、`bandscope/core/crop_model.py` 与 `plugins/voxel_swarm_intro/`（体数据过渡的显示映射滑移，写计划时合计约 +466 行，之后仍在增加）。因此本文对 `plugin_host.py` 与 `refactored_app.py` 只引用方法名、不写行号；其余文件的行号按当时工作树记录，实施前需按方法名重新定位。本阶段不改 `volume_intro.py`、`render_core.py`、`crop_integration.py`、`crop_model.py` 与示例插件，但会改 `plugin_host.py`（并可能碰 `refactored_app.py`），实施前须与该任务及集成任务确认合并顺序。本计划的编写只新增本文件并改 `docs/plans/README.md`，没有触碰上述任何源码。
- **等待任务结束**：宿主不杀线程（`analysis_host.py:11-12`）。不响应 `CancelToken` 的插件会让重载一直等，需要有界超时并拒绝重载；超时值待定，建议与 `AnalysisTaskRunner.shutdown` 的 `wait_ms`（2000）一致。
- **插件自身的资源泄漏**：`sys.modules` 清理只能清模块；模块外注册的对象（线程、`atexit`、连到宿主的信号、VTK 观察者）宿主无法回收，只能靠契约、文档与验收脚本检查。
- **Qt 对象生命周期**：卡片用 `deleteLater` 移除；旧面板若仍被插件模块引用，可能在事件循环里晚到访问，需要 `release()` 契约与「退役实例不再被宿主调用」共同保证。
- **多窗口**：各窗口独立加载沙箱插件、互不影响（不写登记表）；同一目录被两个窗口同时加载是否允许，待确认（建议允许）。
- **目录依赖检查**：已安装包用 `check_package_dependencies`（`plugin_manager.py:383`）拦宿主依赖副本；沙箱源码目录是否复用同一检查，实施时确认。
- **工作量**：5–10 人日（按现有测试与验收密度估算，非实测）。

## 下一步

1. 维护者确认本计划的接口约定与「不做的事」。
2. 实施：按「记录与命名空间 → 沙箱加载与卸载 → 会话内卸载 / 重载 → 界面 → 文档与测试」顺序推进，每步补自动化。
3. 跑定向与全量回归，再做真实窗口验收与人工视觉复核。
4. 全部闭环后把本计划与材料归档到 `docs/archive/`；有剩余事项时由交接入口指向本记录。
