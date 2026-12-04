# 体素蜂群入场：交接跳变修复（宿主交叉淡入 + 插件尾部速度）

- 日期：2026-12-04
- 状态：代码、自动化测试、文档与版本号已完成；真实窗口验收与维护者人工视觉复核待办；发布另行等待维护者确认。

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
| 真实窗口验收 `scripts/validation/verify_volume_intro.py`（WSe₂） | **未执行**（脚本已扩展，待维护者运行） |
| 维护者人工视觉复核 | **未执行** |

## 未执行与待办

- **真实窗口验收**：脚本已扩展为记录交接窗口的单位距离、叠加层不透明度与画面平均亮度，并新增「交接期间单位距离单调下降／叠加层单调淡出／画面亮度无单步突变／结束后不透明度回到基准」判定项；用法见脚本 docstring。
- **单位距离当淡入杠杆的实际观感**：自动化只验证了数值与状态，没有渲染验证。若某条路径不生效，降级方案是单分量路径改为按比例缩放 `SetScalarOpacity` 折线，二分量路径只做中点二值显现。
- **二分量／局部增强路径**：`opacity_multiplier` 或 `display_fields` 开启时 alpha 在体素第二分量里，需在真实窗口确认淡入同样生效。
- **`LANDING_TAIL` 的观感**：汇聚整体更均匀、末段仍在动；如维护者不接受，去掉这一项即可，宿主交叉淡入独立成立。
- **发布**：标签推送、CI 与 MatElab 发布按 `docs/development/releasing.md` 另行等待维护者确认。

## 下一步

1. 维护者运行真实窗口验收并查看 `.local/outputs/volume-intro/` 的交接截图，确认「汇聚过程中数据体逐渐显现、没有单帧突变」。
2. 确认后按发布流程处理 v1.24.1（`APP_VERSION` 已提升到 1.24.1，插件清单 1.1.0）。
3. 验收与发布收尾后把本计划与材料归档到 `docs/archive/`；人工视觉复核未完成时保留对应开放事项。
