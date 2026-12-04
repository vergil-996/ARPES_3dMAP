# 体素蜂群入场（宿主能力 + 插件）

- 日期：2026-12-04
- 状态：代码、自动化测试、真实窗口验收与主程序版本号对齐（1.24.0）已完成；已纳入 v1.24.0 发布提交（2026-12-04），CI 发布与 MatElab 发布进行中；维护者人工视觉复核已给出结论（收尾处像突然跳变），修复见 [交接跳变修复](volume-swarm-intro-handoff.md)。

## 目标

数据加载完成后，三维视图里体素粒子从四周被「磁力」吸向按显示亮度抽样的目标体素，汇聚成数据体后淡入真实体素。宿主提供能力，插件提供效果：纯插件拿不到三维几何与强度，也不能操作 VTK。

## 负责范围与接口约定

| 范围 | 归属 | 说明 |
|---|---|---|
| 目标体素抽样（按显示亮度加权、背景不占粒子、固定种子） | 宿主 `bandscope/extensions/volume_intro.py` | 纯 NumPy，不导入 Qt / VTK |
| 点集校验、时钟、帧循环、可见性、降级与取消 | 宿主 `bandscope/extensions/plugin_host.py` | 插件只交回纯数据点集 |
| 叠加层绘制（立方体 / 点精灵、与体渲染同色带） | 宿主 `bandscope/rendering/volume_intro.py` | 不参与相机取景，不进入出版与导出 |
| 场景坐标 `world_frame()` / `domain()` | 宿主 `bandscope/rendering/render_core.py` | 粒子与体素共用一套世界坐标 |
| 触发点 | 宿主 `bandscope/app/source_workspace.py` + `refactored_app.py` | 只有真正加载文件才置位；第一次三维渲染取景之后播放 |
| 粒子运动与参数面板 | 插件 `plugins/voxel_swarm_intro/` | 不碰 VTK、不读主窗口私有字段、不改原始强度 |

### 协议（API 4）

- 能力 `volume_intro_overlay`；`PluginHostV4.replay_volume_intro()` 供面板请求重播。
- 插件钩子：`volume_intro_point_count()`、`volume_intro_duration()`、`on_volume_intro_started(source)`、`volume_intro_frame(source, progress)`、`on_volume_intro_finished(source, *, completed)`。基类默认不参与，旧插件不必实现。
- `VolumeIntroSource` 给出几何与只读的 `targets` / `weights`；`VolumeIntroPoints` 交回位置、显示位置标量、不透明度、尺寸与形状，宿主校验后绘制。
- 入场期间隐藏真实体素，进度 ≥ 0.88 时重新可见，结束后 0.25 秒淡出叠加层。
- 立方体连续 3 帧绘制超过 50 ms 自动降级为点精灵。
- 取消条件：三维视图里开始交互、离开三维视图、换数据或面板重置、场景重建或数据更新、会话关闭。
- 抽样种子固定（`INTRO_SAMPLE_SEED`），插件粒子种子来自参数：重播与首次播放一致。
- `begin_volume_intro()` 在第一帧画完之后返回是否真的在播放；第一帧就失败时入场已收尾，返回 False。

## 验收标准与结果

| 项目 | 结果 |
|---|---|
| 协议与抽样 `tests/extensions/test_volume_intro.py` | 通过 |
| 会话控制器 `tests/extensions/test_volume_intro_session.py`（35 项） | 通过 |
| 插件 `tests/plugins/voxel_swarm_intro/`（42 项） | 通过 |
| 端到端集成 `tests/integration/test_volume_intro_flow.py`（13 项） | 通过 |
| 真实窗口验收 `scripts/validation/verify_volume_intro.py`（WSe₂，17 项） | 通过；版本提升到 1.24.0 后重跑，`host_version_pinned: false` |
| 全量回归 `python -m unittest discover -s tests -t . -v`（2556 项） | 通过；最终工作区重跑 243.715 秒，日志 `.local/logs/full_regression_1.24.0_final.txt`；工作区同时含另一项任务的未提交改动 |
| 版本号对齐 | `APP_VERSION` 1.24.0；`check_release_version.py v1.24.0` 与默认宿主版本的 `build_plugin.py voxel_swarm_intro` 通过 |

真实窗口验收要点（`.local/outputs/volume-intro/report.json`）：

- 自动入场：场景里 160000 顶点 / 120000 面片 = 20000 个立方体粒子，与插件声明一致；期间真实体素隐藏，结束后叠加层 actor 移除、体素恢复。
- 面板参数生效：重播按 40000 粒子、4 秒时长播放（320000 顶点 / 240000 面片）。
- 交互取消：在真实交互器上触发 `StartInteractionEvent` 后 0.041 秒内结束。
- 原始强度：入场前后 `level_data` 的 sha1 一致。
- 触发来源：数据源层置的入场标志已被主窗口取走，且入场开始时处于三维视图。

## 未执行与待办

- **人工视觉复核（已有结论）**：2026-12-04 维护者反馈，粒子汇聚完成后真实体素出现得像「突然跳变了一下」。根因在宿主与真实体素的交接：进度 0.88 处二值打开真实体素、随后只用 0.25 秒淡出叠加层，而插件的磁力曲线在进度 0.85 之后几乎不动。修复与新验收见 [交接跳变修复](volume-swarm-intro-handoff.md)；本文对 1.24.0 行为的描述保持原样，作为已发布版本的历史记录。
- **`docs/development/testing.md`**：本版把该文件的切片内强度积分并集说明一并提交；入场脚本用法仍记录在脚本 docstring、插件 README 与本文。

## 下一步

1. 维护者人工查看 `.local/outputs/volume-intro/` 的截图，确认粒子观感与时长。
2. v1.24.0 CI 产出签名安装包与插件包后，按 `docs/development/releasing.md` 完成资产校验、GitHub 只读校验与 MatElab 发布，并在本计划补记结果。
3. 发布收尾后把本计划与材料归档到 `docs/archive/`；人工视觉复核未完成时保留对应开放事项。
