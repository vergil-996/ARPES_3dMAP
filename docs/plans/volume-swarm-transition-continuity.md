# 体素蜂群过渡连续性：显示映射滑移 + 父页→子页退场

- 日期：2026-12-07
- 状态：代码、自动化测试与文档已完成；真实窗口验收与维护者人工视觉复核见「验收标准与结果」。已随 v1.26.0 发布 GitHub 与 MatElab（2026-12-10）。
- 前置：[体素蜂群过渡](volume-swarm-transition.md)（退场与吸回）、[粒子落位即点亮](volume-swarm-intro-reveal.md)（逐体素揭示通道）。

## 目标

消除「裁剪 / 裁空结果页 ↔ 父页」切换时因强度归一化范围变化造成的整幅画面跳变；补上「父页 → 子页」方向原本没有的体素蜂群效果。维护者要求：不追求改动最小，只要效果最好。

## 根因

1. 归一化范围按页取：`VisualEngine._level_info` 在未锁定色带时用当前页数据的 min/max 生成黑白场；裁剪 / 裁空页通常裁掉了极值，范围比父页窄，画面更亮。
2. 过渡只动「隐藏子集」：吸回时只有新出现的体素从 0 点亮，其余体素从新页首帧起就是新页基线 → 切换瞬间整幅亮度 / 对比度突变；退场同理。
3. 过渡期间会话重绘（后台统计完成后的刷新）会让 `VolumeReveal.after_render` 整块换基线，落在末段就是「最后跳一下」。
4. 退场载荷只在裁剪创建时落，激活已存在的子页没有任何载荷 → 父页 → 子页直接切页。

## 方案与选择

| 方案 | 结论 |
|---|---|
| **显示映射滑移**：上一页与新页的逐体素显示数组（颜色坐标 + 最终 alpha）按时间插值，整块写回揭示通道 | **选定** |
| 过渡期沿用旧页范围、末段切换 | 不选：跳变挪到结尾 |
| 派生页锁定父页范围 | 不选：改变派生页显示语义（裁掉强信号后弱信号明显变暗） |
| 整幅交叉淡化 / 双 actor | 不选：维护者已否决过整体交叉淡入 |
| 只补反向退场 | 不选：只解决一半 |

选它的理由：比较的是最终显示数组而不是映射参数，范围、Gamma、不透明度曲线、局部增强区域、插件倍率的差异都被同一条插值覆盖；两页各自的显示语义不变。

## 负责范围与接口约定

| 范围 | 归属 |
|---|---|
| 映射滑移（`set_morph` / `_write_morph` / 显示空间接线 / 色带滑移 / 重新定基）、会话导出显示数组 | `bandscope/rendering/render_core.py` |
| 显示数组重索引、掩码限制到当前网格、滑移因子 | `bandscope/extensions/volume_intro.py` |
| 滑移接入、退场也挂揭示通道、粒子配色与退场第 0 帧亮度校准、`can_play_volume_transition`、统计字段 | `bandscope/extensions/plugin_host.py` |
| 捕获点、`_arm_page_transition` / `_arm_exit_transition`、载荷清理 | `bandscope/app/refactored_app.py` |
| 退场载荷带来源页 id 与有效掩码 | `bandscope/app/crop_integration.py` |
| `missing_samples_mask` 支持 `spatial_valid_mask` | `bandscope/core/crop_model.py` |
| 退场默认时长 0.6 → 0.9 秒、插件版本 1.5.0 | `plugins/voxel_swarm_intro/` |

接口约定：

- 协议不变：`api_version` 仍为 5，`VolumeIntroPoints` / `VolumeIntroSource` 字段不变；颜色与亮度归属宿主。
- `PluginSession.begin_volume_transition(kind, other, *, outgoing=None)`：`outgoing` 是主窗口在换页之前捕获的上一页显示数组快照（`display` / `shape` / `full_shape` / `data_bounds` / `level_info` / `cmap` / `page_id`）；不给或对不上时按原有路径播放。
- 显示数组是 VTK 点序的 `(N, 2)`：第一个分量是颜色坐标（已带 Gamma 与色带区间），第二个分量是最终 alpha。
- 滑移窗口：吸回 `[0, 0.6]`（在揭示窗口 0.55 之前基本完成），退场 `[0, 1]`；上限 `TRANSITION_MORPH_MAX_VOXELS = 12_000_000`。

## 端到端流程

1. 页面激活或裁剪创建时落待播载荷（子页 → 父页吸回，父页 → 子页退场；同页已有的载荷保留）。
2. 新页体数据接进管线**之前**捕获上一页的显示数组（显示路径拷贝通道缓冲，plain 路径按当前 `level_info` 物化）。
3. 过渡开始：把快照重索引到当前网格得到 `A_out`（退场方向在被去掉体素处清零），取会话基线为 `A_in`；可见体素上两份数组不同才启用滑移。
4. 每帧整块写 `A_out + (A_in - A_out) * g`；隐藏子集的目标 alpha 先乘到达门控再插值，尚未到达的体素严格为 0；色带刻度与粒子颜色按同一个因子滑移。
5. 进度 1 两个分量都写回 `A_in`；`finish()` 摘通道并恢复会话接线。
6. 过渡期间会话重绘：以当前画面为新起点重新定基，画面保持连续。

## 验收标准与结果

| 项目 | 结果 |
|---|---|
| 揭示通道滑移 `tests/rendering/test_volume_reveal.py` | 通过 |
| 纯函数 `tests/extensions/test_volume_intro.py` | 通过 |
| 宿主会话 `tests/extensions/test_volume_transition_session.py` | 通过 |
| 端到端 `tests/integration/test_volume_transition_flow.py` | 通过 |
| 裁剪掩码 `tests/core/test_crop_model.py` | 通过 |
| 插件 `tests/plugins/voxel_swarm_intro/`（88 项） | 通过 |
| 全量回归 `python -m unittest discover -s tests -t .` | 通过（结果见下） |
| 真实窗口验收 `scripts/validation/verify_volume_transition.py`（`WSe2_step.npz`） | 57 项通过、0 项失败 |
| 维护者人工视觉复核 | **未执行** |

### 全量回归

`python -m unittest discover -s tests -t .`：2805 项通过、0 失败（248 秒，最终代码）。

### 真实窗口验收

`scripts/validation/verify_volume_transition.py .local/data/WSe2_step.npz --output-dir .local/outputs/volume-transition-continuity`：
57 项通过、0 项失败；报告 `.local/outputs/volume-transition-continuity/report.json`，日志 `.local/logs/volume_transition_continuity.txt`。

- 四个阶段（裁剪退场、切回来源页吸回、父页切到子页退场、裁空退场）都启用了显示映射滑移，两页的归一化范围确实不同（如 70 → 68、68 → 70、68 → 61）。
- 吸回：隐藏体素 213.75 万，开始时严格为 0；可见体素等于上一页显示数组按滑移因子插值；进度 1 时全部回到基线。
- 帧耗时（6 万粒子）：裁剪退场最大 59.7 / 中位 56.9 ms；吸回最大 84.4 / 中位 42.8 ms（滑移隔帧更新）；父页切到子页最大 54.9 / 中位 53.0 ms；裁空（18 粒子）最大 42.3 / 中位 16.7 ms。
- 每次过渡前后原始强度 sha1 不变；交互取消 0.040 秒、连续裁剪只播后一次、换帧取消、三维裁剪退化成二维页时不播均通过。
- 自动截图在 `.local/outputs/volume-transition-continuity/`；自动截图与数值断言不等于人工视觉复核。

## 与计划的偏离

1. **映射一致时不启用滑移**：两页在可见体素上的显示数组完全相同时（例如色带锁定打开、或裁剪没有改变数据范围）按原有路径播放，不付整块插值的代价；退场方向此时照旧不挂揭示通道。
2. **快照与载荷必须同源**：捕获时记下 `_last_3d_spec.page_id`，与载荷 `other.page_id` 不一致就不启用滑移。
3. **粒子目标取样用 `vtk_flat_indices`**（缓冲按 F 序展开），并新增了非对称形状的测试。
4. **mapper 的传递函数用 `[0,1]` 上的纯调色板**（与 `apply_volume_display` 一致），色带才用 `_3d_colorbar_lut`；component 0 已经带过 Gamma 与色带区间，不能二次映射。
5. **载荷构造是模块级函数**：`transition_other_context` 放在 `bandscope/app/crop_integration.py`，裁剪混入与页面激活共用，不要求宿主另外实现方法（裁剪混入的测试替身只提供被调用到的属性）。
6. **隔帧降级已实现**：最近 5 帧里最慢的一帧超过预算（6 万粒子 60 ms、更多粒子 80 ms）就把滑移改成隔帧更新，粒子仍每帧画；第 0 帧与进度 1 必写。
7. **快照在落载荷时就取**：体量裁剪在 `add_page` 之后会清空体渲染会话（`_invalidate_scope_render_state`），渲染时再取来不及。`on_cut` 与两个 `_arm_*_transition` 落下载荷后立刻捕获，渲染前的捕获只是兜底；捕获实现是 `crop_integration.py` 的模块级函数 `capture_pending_transition_display(host)`。
8. **隐藏子集改成整块门控数组乘法**：逐帧对隐藏子集做 gather / scatter 在 450 万体素上实测约 59 ms，整块乘法约 3 ms；真实窗口里吸回每帧中位从 114.8 ms 降到 42 ms 左右。
9. **吸回粒子不跟随滑移**：新体素在上一页里并不存在，粒子直接用新页的外观；只有退场粒子从上一页的外观滑到新页。
10. **滑移不启用时记一行日志**：没有快照、页面对不上、网格对不上、超体素上限等原因都只记日志，过渡照常按原有路径播放。
11. **验收脚本的口径**：整幅画面的像素差只记录不作判据（粒子是过渡有意加进来的新元素，两页的包围盒与相机也可能不同），连续性由逐体素核对负责；裁剪 / 裁空 / 扁平范围按当前页坐标取，并保证最亮体素被裁掉（固定物理范围不适配能量轴为索引坐标的数据）。
12. **像素级连续性判据没有按计划执行**：计划写的是「切换前最后一帧与过渡第 0 帧的逐像素差 ≤ 阈值」，实测整幅画面的差异由粒子主导（第 0 帧整屏都是入场粒子），无法作为连续性判据；改为逐体素核对（可见体素等于上一页显示数组按滑移因子插值、隐藏体素严格为 0），像素差只记录在报告里。人工视觉复核仍待维护者确认。

## 未执行与待办

- 维护者人工视觉复核：两个方向的连续性、粒子与体素亮度衔接、退场时长（自动截图在 `.local/outputs/volume-transition-continuity/`）。
- 帧耗时已实测（见上）：吸回方向最慢的一帧超过 60 ms 预算时滑移隔帧更新，中位回到 42 ms 左右；内存按 8 字节/体素 × 两份显示数组估算，未在更大数据上实测。
- 整幅画面的像素级连续性只记录未判定（粒子与包围盒 / 相机差异主导），连续性判据是逐体素核对。
- 色带不同时调色板仍会跳变（未按 256 项调色板表插值）。
- 几何不连续不在范围内：子页包围盒 / 坐标轴轮廓在切换时仍会变。
- 发布：已随 v1.26.0 发布 GitHub 与 MatElab（2026-12-10）。

## 不做的事

- 不改协议（`api_version` 仍为 5）、不改入场路径、不改派生页的归一化语义。
- 不做二维 / 一维视图里的过渡、出版图与数值导出里的过渡。
- 不处理换数据 / 清空 / 关闭会话时的旧数据退场。

## 下一步

1. 维护者做人工视觉复核。
2. 需要发布时按构建与发布流程走版本号、全量回归、CI 标签与 MatElab。
3. 全部闭环后把本计划与材料归档到 `docs/archive/`。
