# 体素蜂群入场：交接跳变修复（宿主交叉淡入 + 插件尾部速度）

- 日期：2026-12-04
- 状态：代码、自动化测试、文档与版本号已完成；未发布（没有 v1.24.1 标签）。该版本的真实窗口验收与人工视觉复核不再执行：维护者 2026-12-04 决定改为逐体素揭示并已实施，见 [粒子落位即点亮](volume-swarm-intro-reveal.md)；本文只记录交叉淡入版本本身。

## 目标

v1.24.0 的入场动画在粒子汇聚完成后，真实体素是二值出现的，观感像「突然跳变了一下」（维护者 2026-12-04 人工复核结论）。本计划把交接改成连续过渡：粒子汇聚的同时真实体素连续淡入，叠加层同步淡出，全程没有单帧跳变。

## 根因

- 宿主 `bandscope/extensions/plugin_host.py`：进度 ≥ 0.88 时用 `SetVisibility` 二值打开真实体素，随后只用 0.25 秒线性淡出叠加层。
- 插件 `plugins/voxel_swarm_intro/swarm.py`：磁力曲线 `(1 - u) ^ magnet`（默认 2.4）在进度 0.85 之后几乎不动。按默认参数复算，进度 0.88 时平均剩余距离只有散开半径的 1.3%，0.95 时完全停住，而所有粒子恰好在进度 1 落位。

## 负责范围与接口约定

| 范围 | 归属 | 说明 |
|---|---|---|
| 交接窗口、两个 actor 的不透明度、收尾恢复 | 宿主 `bandscope/extensions/plugin_host.py` | 时间线归宿主；协议 `bandscope/extensions/api.py` 不变，`api_version` 仍为 4 |
| 粒子运动 | 插件 `plugins/voxel_swarm_intro/swarm.py` | 只加 `LANDING_TAIL = 0.25`；参数、面板与 `SCHEMA_VERSION` 不变 |
| 目标体素抽样、叠加层绘制、体渲染属性归属 | 宿主（未改动） | `bandscope/extensions/volume_intro.py`、`bandscope/rendering/volume_intro.py`、`bandscope/rendering/render_core.py` |

### 交接设计

- 窗口：`window = min(1.2, max(0.35, 0.32 × duration), 0.9 × duration)` 秒；起点 `1 - window / duration`；因子 `f = smoothstep(t)`。
- 真实体素：淡入用体属性的单位距离（`base / f`），`f ≤ 0.004` 时直接隐藏；取不到体属性或基准不是正的有限值时退回交接中点的二值显现。
- 叠加层：不透明度乘 `1 - f`，低于 0.001 时不再绘制；进度到 1 时入场结束（原先的 settle 阶段删除）。
- 基准维护：体渲染会话中途自己改了单位距离就认它当新基准；收尾时只在当前值仍是我们最后一次写入的值时恢复基准。
- 慢帧降级计数只在纯汇聚阶段累计，交接期间不因多一次体渲染而把立方体换成点精灵。

## 验收标准与结果

| 项目 | 结果 |
|---|---|
| 宿主会话 `tests/extensions/test_volume_intro_session.py`（交接窗口纯函数、交叉淡入单调性、结束与三种取消后的恢复、会话改基准、无体属性降级、交接期间不降级） | 通过 |
| 协议与抽样 `tests/extensions/test_volume_intro.py` | 通过 |
| 端到端 `tests/integration/test_volume_intro_flow.py`（进度 1 精确落位、交接交叉淡入、收敛与结束状态） | 通过 |
| 插件 `tests/plugins/voxel_swarm_intro/`（43 项，含尾部速度） | 通过 |
| 定向命令（宿主三套 + 插件三套） | 132 项通过 |
| 全量回归 `python -m unittest discover -s tests -t . -v` | 2569 项通过（236.157 秒，日志 `.local/logs/full_regression_1.24.1.txt`） |
| 版本与打包 | `check_release_version.py v1.24.1` 通过；默认宿主版本的 `build_plugin.py voxel_swarm_intro` 生成 `BandScope-voxel_swarm_intro-1.1.0.bsplugin` |
| 真实窗口验收 `scripts/validation/verify_volume_intro.py`（WSe₂） | **未执行，不再执行**（脚本已按逐体素揭示重写，验收结果见 [粒子落位即点亮](volume-swarm-intro-reveal.md)） |
| 维护者人工视觉复核 | **未执行，不再执行**（交叉淡入版本已被逐体素揭示替换） |

## 未执行与待办

- **真实窗口验收**：不再执行。交叉淡入版本没有在真实窗口里验证过，脚本随后按逐体素揭示重写；该版本的观感问题由 [粒子落位即点亮](volume-swarm-intro-reveal.md) 接手。
- **单位距离当淡入杠杆的实际观感**：不再验证；逐体素揭示不再用单位距离做淡入。
- **二分量／局部增强路径**：交叉淡入版本未验证；逐体素揭示版本在 WSe₂ 上记录了入场前后的接线一致（真实会话自带二分量显示通道），局部增强同时开启的组合仍未验证。
- **`LANDING_TAIL` 的观感**：插件 1.2.0 仍保留该项，观感随逐体素揭示版本的人工复核一起看。
- **发布**：v1.24.1 没有发布（没有标签），被 v1.25.1 取代，不单独发布。

## 下一步

1. 本计划没有待办：交叉淡入版本已被逐体素揭示替换，剩余的人工复核与发布在 [粒子落位即点亮](volume-swarm-intro-reveal.md) 跟进。
2. 全部闭环后把本计划与材料归档到 `docs/archive/`。
