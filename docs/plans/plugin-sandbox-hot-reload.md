# 插件沙箱通道与会话内热加载（阶段 0）

- 日期：2026-12-07 起草，2026-12-12 衔接方向 E 与 Agent 化计划。
- 状态：2026-12-12 已在开发版实现可信目录手动加载、重载与卸载。真实窗口验收通过，维护者视觉复核与正式发行环境验收待办。
- 本文是该事项唯一状态主记录。
- 归属：[Agent 化计划](agent-roadmap.md)阶段 4。本文沿用“阶段 0”指完整插件开发的前置工作。[方向 E](plugin-instance-lifecycle.md)已实现单实例交接，本专项复用其生命周期。

## 目标

让插件在**本次会话内**从源码目录加载、卸载、重载：不重启主程序、不写登记表、不改已安装通道的签名 / 摘要 / 回滚语义。沙箱插件与已安装插件走同一套清单解析、兼容判定与能力白名单，只是来源不同、生命周期由会话管理。

这里的“沙箱”只表示会话内独立登记。导入源码会在 BandScope 进程执行 Python，界面须提示用户审阅并明确选择可信版本。模型生成的未信任草稿按 [Agent 设计](../architecture/agent-integration.md)处理，不得通过这个入口自动导入、测试或重载。

## 维护者决定

- 2026-12-07：确认方向为「插件和模型调用的宿主 API」；先写阶段 0 计划文档，暂不实施。
- 2026-12-12：维护者要求开始 Agent 阶段 4，并同意用体素蜂群插件验收。

## 负责范围与接口约定

| 范围 | 归属 | 说明 |
|---|---|---|
| 记录来源字段 | `bandscope/extensions/api.py`（`PluginRecord`） | 新增 `origin`（`installed` / `sandbox`）与 `source_dir`（沙箱绝对路径）；不改 `api_version`、能力集合与 `Plugin` 抽象方法 |
| 模块命名空间 | `bandscope/extensions/plugin_manager.py` | 已安装保持 `_bandscope_plugin_<id>`，开发插件按窗口、插件和加载批次区分模块名 |
| 沙箱加载与卸载 | `bandscope/extensions/plugin_manager.py` | 新增 `load_sandbox(package_dir, confirm=...)`、`unload(plugin_id)`；沙箱记录不触发 `mark_healthy` / `report_init_failure` 的登记表写入 |
| 会话内卸载 / 重载 | `bandscope/extensions/plugin_host.py`（`PluginSession`） | 新增 `load_sandbox_plugin` / `unload_plugin` / `reload_plugin`；按插件 id 清理卡片、设置面板、宿主句柄、快照、派生缓存与运行期错误 |
| 退役任务过滤 | `bandscope/extensions/plugin_host.py`、`analysis_host.py` | 复用方向 E 的实例标识、按所有者取消和晚到信号过滤 |
| 界面 | `bandscope/extensions/plugin_dialog.py` | 新增「开发中」页签：从文件夹加载、重载、卸载、来源目录与状态；已安装页签逻辑不改 |
| 主窗口 | `bandscope/app/refactored_app.py` | 复用 `window.page_render` 挂卡片 |
| 插件契约与文档 | `docs/development/plugins.md`、`docs/development/testing.md`、`docs/architecture/repository-map.md` | 沙箱一节、`release()` 契约、测试与验收命令 |
| 测试 | `tests/extensions/`、`tests/integration/`、`tests/support/plugins.py` | 合成数据；目录型插件构造器放共享测试辅助 |
| 打包 / CI | 无预期改动 | 沙箱从用户目录加载，不进基础包；spec 里的 `assert_no_extension_sources` 保持不变 |

共享改动仅在记录、插件管理和换肤处接入。`sandbox.py` 负责目录修订，`sandbox_panel.py` 负责开发页签。`bandscope/ui/theme.py` 只遍历仍存活的 QWidget，避免重载后换肤访问旧布局或文本对象。主窗口无需新增热加载接口。

### 接口约定

- 不新增 `api_version`、不新增能力、不改 `Plugin` 抽象方法、不改登记表 schema、不改默认值存储。
- 沙箱加载仍执行：`PluginManifest.from_mapping` → `manifest.check_compatibility(app_version)` → 实例化；能力仍按 `capabilities` 收窄。
- 开发目录不走已安装包的摘要校验，不写登记表，不参与 `last_good` / `previous_good` / 失败候选，不受其他实例的会话租约影响。每次试载须对应用户选定的源码修订，内容改变后不能沿用旧确认。
- id 冲突：同一窗口的开发记录与已安装记录不能占用同一 id。加载前检查现有记录，正式安装前也要检查活动开发记录，冲突时提示先卸载开发实例，避免 `_sync_record_after_install` 就地改写开发记录。登记表不可读时仅能核对本会话已知记录，恢复后先重新核对冲突。
- 沙箱记录的 `path` 保持为空，`source_dir` 存绝对路径，避免 `installed_manifest()` 与升级评估把沙箱目录当成安装内容。
- 沙箱实例的 `release()` 恰好调用一次，之后宿主不再持有引用。
- 沙箱状态只在本次会话有效，重启即消失；「提升为已安装」仍走现有安装事务（打包 → 摘要 → 登记表 → 重启生效）。

## 实施要点

1. **记录与命名空间**（`api.py` / `plugin_manager.py`）
   - `PluginRecord` 增加 `origin: str = "installed"` 与 `source_dir: str = ""`。
   - `instantiate_plugin` 和 `forget_plugin_modules` 支持显式模块前缀，沿用 `_load_package_module` 的 `module_name` 参数。开发模块使用 `_bandscope_sandbox_<session>_<id>_<generation>`，只清理这一前缀及子模块。
   - `read_revision` 读取并散列相对路径与内容，忽略字节码和版本库。`confirm(revision)` 必须显式同意，确认后和实际导入前复核。实例从私有临时副本加载，延迟导入不受源目录后续修改影响。

2. **沙箱加载与卸载**（`plugin_manager.py`）
   - `load_sandbox(package_dir, confirm=...)`：检查目录和 `plugin.json`、清单、id 冲突、兼容性及依赖副本。用户确认可信源码后才实例化并写入 `records[id]`（`origin="sandbox"`、`source_dir` 绝对路径、`running=True`、`running_version=manifest.version`）。
   - 失败一律转成 `PluginError`（消息可直接展示），不记录到登记表。
   - `unload(plugin_id)`：宿主完成实例退役后清理模块并移除开发记录。不得再次释放已由 `release_retired` 释放的实例。
   - `mark_healthy` 与 `report_init_failure` 对沙箱记录直接返回，失败原因只留在会话诊断里。
   - `load_sandbox` / `unload` 不依赖 `scan()` 与 `PluginStore`：登记表异常（`registry_error` 非空、`scan()` 返回空记录）时沙箱仍可用。

3. **会话内卸载 / 重载**（`plugin_host.py`）
   - 首次加载复用 `PluginSession._mount_record`，按能力挂载面板并送入当前上下文。初始化错误只影响本次开发记录。
   - 重载前检查同一目录的清单、id、兼容性、依赖与用户信任。预检失败时旧实例继续运行。确认后由 `replace_instance(plugin_id, candidate)` 接收新命名空间下的候选构造方法，`poll_replacements` 跟踪进度。不要先删除交接所需的会话记录。
   - 卸载复用方向 E 的停止接收请求、`cancel_owner`、`owner_active` 与 `_teardown_instance` 逻辑，任务退出后只收尾、不创建候选。超时保持旧入口关闭，等待实际退出后再清理。卸载、重试和关窗不得重复调用 `release()`。
   - 沿用按实例标识过滤旧回调、关闭设置窗口、移除面板、收尾入场／过渡／双视图迁移、清理派生缓存的规则。已生成的数值结果页保留。清模块要等该实例完全退出，候选构造失败也要清理本次导入的模块。
   - 若旧实例已退役而新实例构造或挂载失败，显示“未运行”和失败原因，保留开发目录供修正后重试。已安装插件仍走原有流程。

4. **界面**（`plugin_dialog.py`）
   - 新增第三个页签「开发中」，提供「从文件夹加载…」「重载」「卸载」按钮，记住上次目录。显示名称、版本、状态、来源目录和进程内执行提示。状态文案独立于 `status_text()`，例如「运行中（仅本次会话）」「未加载：<原因>」。
   - `manager.plugins()` 仍返回全部会话记录；已安装页签按 `origin == "installed"` 过滤，「开发中」页签只显示 `origin == "sandbox"`。
   - 设置对话框复用宿主已有的实例归属登记与关闭逻辑。替换或退出期间禁用重复操作，显示等待、超时和可重试状态。
   - 登记表异常（只读模式）不阻止沙箱加载：沙箱不读写登记表，相关提示只出现在已安装页签。
   - 区分展示运行效果与修改安装状态的入口。运行效果按实例是否可用判断，安装、升级评估和来源验证只处理已安装记录。

5. **文档**
   - `docs/development/plugins.md`：新增「沙箱（会话内）加载」一节（入口、生命周期、与已安装通道的区别、id 冲突规则）；插件契约补三条：`release()` 之后不再被调用；不得在模块外留全局状态、后台线程、`atexit`、连到宿主的信号；长任务必须响应 `CancelToken`，否则宿主拒绝重载。
   - `docs/development/testing.md`：新增定向回归与窗口验收命令。
   - `docs/architecture/repository-map.md`：`extensions` 行补沙箱职责。
   - `docs/plans/README.md`：索引入口（本次已加）。

## 验收标准

| 项目 | 标准 | 状态 |
|---|---|---|
| 沙箱加载（单元） | 合法目录可加载并 `ready`；清单缺字段、id 与已安装冲突、`api_version` 不在支持集合、能力不被支持、入口对象不是 `Plugin`、入口模块导入抛异常——各自给出可展示原因，且不影响其他插件 | 通过 |
| 试载授权与冲突 | 用户拒绝试载或源码修订已变化时不导入。先试载再安装同 id 时提示冲突，开发实例和正式登记表保持原样 | 通过 |
| 失败与重试 | 预检失败保留旧实例，交接后挂载失败标记未运行。修复后可重新加载，旧模块和失败候选均无残留 | 通过 |
| 不写登记表 | 加载 / 重载 / 卸载 / 失败后登记表文件字节不变，无 `last_good` / `failed` 变动 | 通过 |
| 登记表异常 | `registry_error` 非空（只读模式）时沙箱仍可加载 / 重载 / 卸载，且不触碰登记表 | 通过 |
| 模块隔离 | 沙箱与已安装同 id 不会共存；卸载后 `sys.modules` 无该命名空间残留；源码目录不产生 `__pycache__` | 通过 |
| 面板生命周期 | 加载后面板出现在对应页；重载后旧面板移除、新面板出现且只有一份；卸载后面板消失；设置对话框在重载前关闭 | 通过 |
| 任务与动画 | 仅取消目标实例任务，超时可重试。旧回调不能通知新实例或建页。入场、过渡和双视图迁移收尾后恢复各自画布 | 通过 |
| 派生页 | 重载后该插件的派生页按新实例重算；卸载后动作菜单不再出现该插件动作；已生成的分析结果页保留 | 通过 |
| 回归 | `tests/extensions`、`tests/plugins`、相关 `tests/integration` 与全量回归通过 | 定向通过，全量见下文 |
| 真实窗口验收 | `scripts/validation/verify_plugin_sandbox.py`（默认 `.local/data/WSe2_step.npz`）：加载 → 面板出现 → 改源码 → 重载 → 面板更新 → 卸载 → 面板消失，输出 `report.json` 与截图到 `.local/outputs/plugin-sandbox/` | 通过 |
| 人工视觉复核 | 维护者复核「开发中」页签在深浅主题与窄窗下的布局 | 待维护者复核 |

## 验证命令

```powershell
python -m unittest tests.extensions.test_plugin_sandbox -v
python -m unittest tests.integration.test_plugin_sandbox_flow -v
python -m unittest tests.extensions.test_plugin_instance_replacement -v
python -m unittest discover -s tests/extensions -t . -v
python -m unittest discover -s tests/plugins -t . -v
python -m unittest tests.integration.test_plugin_analysis_flow tests.integration.test_plugin_derived_flow tests.integration.test_plugin_management_entry tests.extensions.test_plugin_lifecycle tests.extensions.test_plugin_manager -v
python -m unittest discover -s tests -t . -v
python -m unittest tests.integration.test_update_context_menu tests.ui.test_theme -v
python -m scripts.validation.verify_plugin_sandbox
python -m scripts.validation.verify_plugin_management
python -m scripts.validation.verify_plugin_release_flow
python -m scripts.validation.verify_frozen_plugin_flow .local/sandbox-dist/BandScope/BandScope.exe
```

## 2026-12-12 验证记录

- 扩展 548 项、插件 185 项通过。最终定向回归 65 项通过，覆盖拒绝授权、等待旧任务期间修订变化被拒绝、跨窗口隔离、重载前后的失败恢复、启动过程中提交任务后失败、卸载超时、数值结果保留、设置入口与主题。计数有重合。
- 全量命令运行 3570 项，跳过 5 项，失败 15 项。其中 14 项与 `895b4bc` 的对照失败名完全一致。另 1 项 `test_navigation_and_global_preferences` 在测试进程启动时仍期待两个页签，更新为三个页签后定向复跑通过。换肤修复后另跑 `tests/ui` 686 项，8 项失败均在原有 14 项内。未再次从头运行全套。日志见 `.local/logs/sandbox-{full,latest,ui,extensions2,plugins}.log`。
- Windows 原生窗口使用 WSe₂ 数据与体素蜂群、平带增强的临时副本。修复换肤后连续两次通过 26 项检查，包括默认拒绝、修改设置文字、入场与双视图迁移中重载、置空过渡中卸载、独立卡片替换、登记表不变。原插件未改。`verify_plugin_management` 原生窗口另通过 69 项。已检查浅色、深色窄窗、重载设置和双视图恢复截图。截图与报告在 `.local/outputs/plugin-sandbox/`，含 `03-dark-narrow.png`、`06-reloaded.png` 和 `report.json`。

- 独立工作目录构建了 Windows CPU 开发包。已比对八个改动模块的包内字节码、名称和行号与当前源码的编译结果。用临时测试扩展在冻结进程里建立独立 `PluginSession`，加载体素蜂群副本、打开设置、修改副本、重载并验证新文字、卸载，均通过。该检查使用测试窗口替身，冻结包的真实交互尚待维护者复核。见 `.local/logs/sandbox-clean.log` 和 `.local/logs/sandbox-frozen-swarm.log`。
- 已单独构建体素蜂群 `.bsplugin`，临时密钥下的签名、目录、安装和篡改拒绝检查通过。冻结包另通过正式安装通道的启动加载、更新、失败候选、恢复与卸载验证，见 `.local/logs/sandbox-clean-frozen.log`。未签发安装器或发布产物。

## 不做的事

- 不改 `api_version`、能力集合、`Plugin` 抽象方法、登记表 schema、默认值存储。
- 不改已安装通道：安装、启用/停用、卸载、恢复仍然重启后生效；不做「替换已安装版本免重启」。
- 不做文件监听自动重载（阶段 0 由界面按钮触发）。
- 不做模型客户端、宿主动作注册表、通用结果页、进程外执行。
- 不做沙箱插件「提升为已安装」的自动化。
- 不改 `plugins/` 下四个示例插件的代码。

## 风险与待确认

- **任务不响应取消。** 沿用 [`PluginSession.replace_instance`](../../bandscope/extensions/plugin_host.py) 的有界等待和重试行为。超时后不能强杀宿主线程，也不能清掉仍在执行的模块。
- **插件自行持有的资源。** 清理 `sys.modules` 无法替代 `release()`。验收时检查后台线程、宿主信号、定时器、延迟销毁的 Qt 对象与 VTK 观察者。
- **多窗口。** 两个独立管理器可从同一目录载入不同修订。一方清理不影响另一方的延迟导入。插件自行保存的默认值仍按 ID 共享。
- **目录依赖。** `check_package_dependencies` 同时检查源码与临时副本。进程内 Python 没有系统权限隔离，用户应审阅本次运行的完整目录。

## 下一步

1. 维护者复核深浅主题、窄窗下的开发页签与信任提示。正式发行时复核签名安装包，完成后归档本记录。
2. Agent 阶段 5 依照[总体计划](agent-roadmap.md)推进声明式工具，继续保留用户对源码执行的明确授权。
