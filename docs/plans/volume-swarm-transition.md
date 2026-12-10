# 体素蜂群过渡：裁剪 / 裁空退场与切回来源页吸回

- 日期：2026-12-06
- 状态：代码、自动化测试、文档与真实窗口验收已完成；维护者人工视觉复核（退场与吸回的观感）待办；已随 v1.26.0 发布 GitHub 与 MatElab（2026-12-10）。
- 前置：入场的人眼复核与组合验证已完成，见 [粒子落位即点亮](volume-swarm-intro-reveal.md)。

## 目标

把「体素蜂群」从只用于入场扩展成一套宿主过渡能力：裁剪 / 裁空之后被去掉的体素以蜂群形式散出视野外（退场），切回未裁剪的来源页时这些体素被吸回并逐体素点亮（吸回）。

## 负责范围与接口约定

| 范围 | 归属 |
|---|---|
| 能力 `volume_transition_overlay` 与过渡方向常量 | `bandscope/extensions/compat.py` |
| 协议：`VolumeIntroSource.kind`、`VolumeIntroPoints.alpha`、五个过渡钩子（`api_version` 仍为 5） | `bandscope/extensions/api.py` |
| `restrict` 抽样与到达场、`shifted_origin` | `bandscope/extensions/volume_intro.py` |
| 带掩码的逐体素揭示 | `bandscope/rendering/render_core.py` |
| 缺失体素掩码与最小上下文边界 | `bandscope/core/crop_model.py` |
| 过渡会话、取消与收尾 | `bandscope/extensions/plugin_host.py` |
| 待播载荷、两个触发点、取消与清理 | `bandscope/app/*` |
| 退场运动、过渡钩子、设置面板 | `plugins/voxel_swarm_intro/` |

## 验收标准与结果

| 项目 | 结果 |
|---|---|
| 协议与数值 `tests/extensions/test_volume_intro.py` | 通过 |
| 带掩码揭示 `tests/rendering/test_volume_reveal.py` | 通过 |
| 缺失体素掩码 `tests/core/test_crop_model.py` | 通过 |
| 宿主会话 `tests/extensions/test_volume_transition_session.py`（24 项） | 通过 |
| 端到端 `tests/integration/test_volume_transition_flow.py`（10 项） | 通过 |
| 插件 `tests/plugins/voxel_swarm_intro/`（88 项） | 通过 |
| 全量回归（分目录执行） | core 186、extensions 437、rendering 144、processing 133、updates 72、plugins 170、integration 758 全部通过；`tests/ui` 7 项与 `tests/exporting` 1 项失败，在未改动的 HEAD（`e147105`）上同样失败，与本改动无关 |
| 真实窗口验收 `scripts/validation/verify_volume_transition.py`（WSe2_20.npz） | 38 项通过、0 项失败 |
| 入场验收重跑 `scripts/validation/verify_volume_intro.py` | 131 项通过、0 项失败（面板横向裁切已修） |
| 插件包构建 | `BandScope-voxel_swarm_intro-1.4.0.bsplugin`（宿主 1.26.0） |

真实窗口验收要点（`.local/outputs/volume-transition/report.json`）：

- 裁剪退场：第 0 帧粒子就在被去掉的体素上，不挂揭示通道，结束后叠加层 actor 移除；6 万粒子每帧最大 41 ms。
- 切回来源页吸回：隐藏子集 363 万个体素开始时为 0、其余保持基线，进度 1 时全部回到基线，结束后接线恢复；每帧最大 49 ms。
- 裁空退场、交互取消（0.041 秒）、连续裁剪只播后一次、二维退化页不播、换帧取消均通过；每次过渡前后原始强度逐位不变。

## 与计划的偏离（实施中发现并修正）

1. **暗部体素的到达时间**：计划写「低于可见阈值的体素统一取上限」。实测吸回时隐藏子集有 363 万个体素、绝大多数是暗部，统一取上限会让进度 0.98 那一帧一次写入几百万个体素（82 ms，超过 60 ms 预算）。改为在时间线末段窗口（`DIM_ARRIVAL_SPAN = 0.3`）内均匀淡入：仍然全部在进度 1 之前完成、没有末帧跳变，最慢帧降到 49 ms。
2. **原点平移换算**按「两侧紧凑网格起点的差」实现（计划只写了新页起点），覆盖「来源页本身已是裁剪页」的情况。
3. **吸回的触发**是「激活来源页」：计划里写的「撤销裁剪」在主窗口里并不存在。
4. **页面激活不能清掉同一页的退场载荷**：`on_cut` 在 `add_page` 之前落载荷，而激活新页会走吸回判断并清空待播载荷——真实窗口验收发现并修复。
5. **最小上下文容忍显式 `None`**：来源页本来就没有 `full_shape` / `data_bounds`，载荷里这两项是 `None`，`spatial_bounds` 会因此抛异常；新增 `minimal_spatial_bounds` 专门处理。

## 未执行与待办

- 维护者人工视觉复核：退场与吸回的观感（自动截图在 `.local/outputs/volume-transition/`）。
- 发布：已随 v1.26.0 发布 GitHub 与 MatElab（2026-12-10）；发布时 `APP_VERSION` 1.26.0、插件 `voxel_swarm_intro` 1.6.0、`requires_app >=1.26.0,<2.0.0`。
- `tests/ui` 7 项与 `tests/exporting` 1 项失败是既有问题（未改动的 HEAD 上同样失败），未处理。

## 不做的事

- 换数据 / 清空 / 关闭会话时的旧数据退场；时间分辨逐帧迁移、阈值与不透明度差异蜂群、坐标校准迁移、等值面选取。
- 裁空的真实体素反向淡出；退场与吸回的重播按钮；二维 / 一维视图里的过渡；出版图与数值导出里的过渡。
- 跨数据源、跨数据 scope、两侧旋转角不同或网格映射不成立的吸回（直接跳过）。

## 下一步

1. 维护者做人工视觉复核（退场与吸回的观感）。
2. 需要发布时按 [构建与发布](../development/releasing.md) 走版本号、全量回归、CI 标签与 MatElab。
3. 全部闭环后把本计划与材料归档到 `docs/archive/`。
