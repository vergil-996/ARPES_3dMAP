# 2D 切片页左上角：数据体迷你体渲染 + 切片范围标记

日期：2026-12-07　状态：已实施，未发布
2026-12-08 改版：拖拽改为与主 3D 视图一致的轨迹球手势，新增右下角折叠图标（见「2026-12-08 改版」）。

## 目标

所有 2D 切片页在画布左上角显示一个数据体小图（迷你体渲染），其上叠加标记，标出当前正在看的法向切片范围。标记不参与交互：拖动小图只旋转观察方向，标记按同一台相机投影跟随。

## 负责范围

页面范围（用户确认）：`axis_integral`、`axis_integral_crop`、带 `home_slice_info` 的 `home` 单层切片页。
不显示：3D 页、1D / 瀑布 / 对比页、二阶导、折线路径切片、插件页。

标记口径：只标法向轴的范围（与底部双端区间条同一份 `AxisInterval`），不画面内裁剪框。

改动文件：

| 文件 | 动作 | 职责 |
| --- | --- | --- |
| `bandscope/rendering/slice_locator.py` | 新增 | 降采样、世界坐标与整块标记几何、平行投影、迷你离屏体渲染 |
| `bandscope/ui/slice_locator.py` | 新增 | 左上角叠加控件：绘制小图与标记、拖动旋转、主题 |
| `bandscope/app/slice_locator_integration.py` | 新增 | 宿主 mixin：页面判定、取数与缓存、显隐 / 重绘 / 节流、翻转与旋转接线 |
| `bandscope/app/refactored_app.py` | 小改 | `init_ui` 建控件；`_render_active_page` 各出口同步或收起；换页与关闭清理 |
| `tests/rendering/test_slice_locator.py`、`tests/ui/test_slice_locator.py`、`tests/integration/test_slice_locator_pages.py` | 新增 | 纯计算、控件、真实建页链路三组回归 |
| `scripts/validation/verify_slice_locator.py` | 新增 | WSe₂ 真实窗口验收（截图 + `report.json`） |

## 行为契约

- 范围真值始终是 `AxisInterval`（区间控制器持有）；标记只读它，随底部区间条变化实时重绘，不参与交互。
- 标记画成一整块：法向两端面 + 四条侧棱；单层（零厚度）时退化成一个面。
- 鼠标手势与主 3D 视图（VTK 默认轨迹球 `vtkInteractorStyleTrackballCamera`）完全一致：
  - 左键拖动旋转观察方向：`Azimuth(dx·-20/宽·MotionFactor)` + `Elevation(dy·-20/高·MotionFactor)` + `OrthogonalizeViewUp`。仰角不夹紧，可以越极点翻面；`Elevation` 会把 up 向量一起转过去，所以越极点时画面连续、不突然倒过来。
  - Ctrl+左键滚转：滚转角 = 光标绕小图中心的极角变化（`Roll` + `OrthogonalizeViewUp`），观察方向不动。
  - 滚轮推拉距离：每累计 120 滚轮量走一格（`pow(1.1, MotionFactor·0.2)` = 1.21 倍），平行投影下改的是 `parallel_scale`；缩放夹在 0.25～8 倍。
  - 中键与 Shift+左键的平移不提供：按住 Shift 的左键拖动什么都不做。
  - 拖动不改变区间与页面参数；小图按新相机重渲染，标记按同一投影跟随，标记两端面按视线方向排先后。
- 「图像翻转」对小图生效：与主 3D 视图一样只换观察点（相机绕到对侧并把 up 向量取反，等价于主视图的 `Elevation(180)` + 正交化），数据、坐标与标记都不动。翻转直接作用在控件保存的相机上，之后的拖拽作用在真实的观察方向上。
- 右下角的折叠图标收起小图，收起后左上角留一个展开按钮；收起期间宿主不取数、不渲染，点展开按钮时补一次渲染。收起状态只属于当前页：换页、切到非 2D 页或关页后自动恢复展开。
- 面板不含积分区间读数。
- 小图：先降采样（每轴 ≤ 64；落定帧分块均值、连续预览步进切片），再 `pv.Plotter(off_screen=True)` 离屏体渲染；色阶走纯函数 `compute_level_info`，不写 `VisualEngine` 类状态；投影以 VTK `WorldToDisplay` 采样拟合的仿射为准，残差超 1.5 px 视为不可信。
- 无 OpenGL（离屏平台 / VTK 异常）时降级为线框立方体 + 标记，投影用同构的 numpy 平行投影。
- 缓存：数据签名不变不重新取数与降采样；显示 / 相机签名不变不重渲染小图；连续预览最多每 120 ms、拖动旋转最多每 30 ms 重渲染一次；滚轮停手 150 ms 后发一次落定信号做最后一次渲染。
- 定位器是 `canvas_2d` 的子控件，不进出版导出与 Blender 导出（两者走独立渲染器）。

## 验证记录

自动化（2026-12-07，合成数据、Qt 离屏，不依赖本机实验文件）：

- 新增三组回归 45 项通过。
- 受影响模块定向回归 130 项通过（画布工具条、画布轴切片、区间页、裁剪集成、分析控件刷新、刷新管线）。
- 全量回归 `python -m unittest discover -s tests -t . -v`（2845 项）：
  - 改版前第 1 轮 14 个错误，全部由本功能引起：主题监听按 Python 包装对象保活，C++ 对象销毁后 `update()` 抛 `RuntimeError` 并中断 `theme.changed` 的后续监听；已改为弱引用 + `sip.isdeleted` 守卫。
  - 改版前第 2 轮 1 项失败：`tests.ui.test_source_switcher.test_two_sources_expand_with_the_shared_duration`（动画时长用例，与本功能无关；单独重跑该模块 13 项全过）。
  - 改版前第 3 轮：2845 项全部通过。
  - 改版后（本条记录写入时）：见下方「改版后验证」。

真实窗口（WSe₂ `.local/data/WSe2_step.npz`，DPR 1.5625，输出 `.local/outputs/slice-locator/`）：

- 改版后 `scripts/validation/verify_slice_locator.py` 22 项全过：三个方向的切片页定位器可见且标记范围与页面一致；迷你体渲染非空；投影残差 1.8e-12 px；标记落在小图内；面板无读数行；拖动旋转（方位 45° → 87°、仰角 35.26° → 56.26°）且区间与页面参数不变、旋转后小图重渲染；标记跟随区间变化；图像翻转让小图 E 轴方向反向；单层切片页标记为零厚度；出版导出图不含定位器。
- 左上角占用：定位器矩形 (12, 12)–(171, 160)，与 matplotlib 数据区、标题的像素交叠均为 0。
- 实施中发现并修复的实现缺陷：换页后到下一次渲染之间，定位器仍握着上一页的区间对象；已在 `_bind_axis_interval` 里先收起定位器。

未执行（如实标注）：

- Blender 导出对比（需要 Blender 进程）。
- 3D 裁剪按钮路径：单层切片页由脚本按宿主参数构造，未走真实裁剪点击。
- DPR 1 / 1.25 / 1.5 / 2 逐一核对：只实测了本机 1.5625。
- 维护者人工视觉复核（观感、遮挡、拖动手感）。

## 改版后验证

- 全量回归 `python -m unittest discover -s tests -t . -v`：2845 项全部通过。
- 新增三组回归 45 项、受影响模块定向回归 130 项通过。
- WSe₂ 真实窗口验收 22 项全过（见上方「验证记录」）。

## 2026-12-08 改版：轨迹球手势与折叠图标

需求（用户）：缩略图此前只能改方位角 / 仰角且仰角夹在 ±89°，完全无法翻面；要求拖拽与普通 3D 视图一致，加上 Ctrl+左键滚转与滚轮距离，不加中键等平移；另外在右下角加折叠图标收起缩略图。收起后的行为由用户确认：保留展开按钮、收起状态不跨页。

改动都在本功能原有的文件内，没有动主窗口：

| 文件 | 改动 |
| --- | --- |
| `bandscope/rendering/slice_locator.py` | 新增按 VTK 9.6 源码与实测复刻的轨迹球数学（`trackball_drag_angles` / `trackball_rotate` / `trackball_roll_angle` / `trackball_roll` / `trackball_zoom`）与 `camera_from_orientation`；`render_mini_volume` 可直接接收相机 |
| `bandscope/ui/slice_locator.py` | 相机状态改为方向 / up / 缩放；左键旋转、Ctrl+左键滚转、滚轮推拉；折叠 / 展开按钮与悬停；标记两端面按视线方向排先后并裁到小图矩形内 |
| `bandscope/app/slice_locator_integration.py` | 相机由控件状态与数据体包围盒合成；翻转开关作用在控件相机上；收起时跳过取数与渲染、展开时补一次同步 |
| `tests/rendering/test_slice_locator.py`、`tests/ui/test_slice_locator.py`、`tests/integration/test_slice_locator_pages.py` | 新增轨迹球、滚转、滚轮、折叠与翻转用例；VTK 一致性用例 |
| `scripts/validation/verify_slice_locator.py` | 新增翻面、滚转、滚轮、中键、折叠 / 展开、换页自动展开验收；修正翻转项的期望 |

验证记录（2026-12-08，合成数据、Qt 离屏，不依赖本机实验文件）：

- 三组回归 82 项通过（纯计算 39、控件 30、集成 13）。其中 4 项在装有 VTK 时逐步对比真实 `vtkCamera` 与 `vtkInteractorStyleTrackballCamera`：随机相机状态下 40 组 × 6 步的旋转 / 滚转、小图内的左键拖拽、Ctrl+左键拖拽、滚轮一格的推拉倍数，全部在 1e-9 内一致。
- 实现中纠正的一处认识：`vtkCamera::Elevation` 会把 ViewUp 一起转过去（内部临时变换后恢复），所以 `OrthogonalizeViewUp` 取到的是连续旋转的 up，越极点时画面不翻面。初版只转方向，与 VTK 逐步对比时发现并改正。
- 全量回归 `python -m unittest discover -s tests -t . -v`：3057 项全部通过；`tests/extensions` 单独再跑一遍 455 项也全部通过（多视图网格任务收尾后的工作区，含图标方向改正）。
- 回归过程中与本功能无关的失败，都来自工作区里其他未提交的并发改动，没有改动对应模块；对方收尾后不再出现：
  - `tests/extensions` 单独跑时 `test_two_processes_do_not_lose_updates`（插件仓库双进程文件锁）失败过一次，子进程在 `plugin_store.py` 的 `handle.flush()` 上报 `PermissionError`。
  - 多视图网格任务改到一半时，全量回归先后出现过 `tests.integration.test_plugin_management_entry` 失败（`view_surfaces_host.py` 调 `CanvasToolOverlay(stack)` 缺三个按钮参数，构造主窗口即 `TypeError`）和 `tests.integration.test_axis_assignment` 崩溃（离屏平台下创建真实 VTK 窗口拿不到像素格式）。

真实窗口（WSe₂ `.local/data/WSe2_step.npz`，DPR 1.5625，输出 `.local/outputs/slice-locator/`）：

- `scripts/validation/verify_slice_locator.py` 30 项全过：三个方向的切片页定位器与标记范围一致；迷你体渲染非空；投影残差 1.8e-12 px；拖动旋转且区间与页面参数不变；竖直拖过半圈翻到对侧（与起始方向点积 -0.9998）；Ctrl+左键只滚转、不改观察方向；滚轮两格放大到 1.4641 倍；中键不平移；点击右下角图标收起、收起期间宿主不取数不渲染、点击左上角按钮展开并补渲染；标记跟随区间；图像翻转让 E 轴在屏幕上纵向反向；换到单层切片页后自动展开；单层标记零厚度；出版导出图不含定位器。
- 验收脚本自身修了两处：翻转项的期望从「E 轴屏幕向量整体取反」改为「上下镜像（横向不变、纵向反向）」——旧期望只在默认视角成立；滚轮还原后补上「等小图投影与当前相机一致」，否则会读到防抖期间的旧投影。
- 多视图网格落地后，新建结果页会开在新视图里：验收脚本改为每次换页后重新取活动视图的定位器（`window.slice_locator`）。
- 截图核对：默认、拖拽旋转、越极点翻面、Ctrl 滚转、滚轮放大、图像翻转、收起后的展开按钮，以及深浅主题下的折叠图标（↖）与展开按钮（↘）（`.local/outputs/slice-locator/crops/`）。

未执行（如实标注）：

- DPR 1 / 1.25 / 1.5 / 2 逐一核对：只实测了本机 1.5625。
- 维护者人工视觉复核（图标辨识度、拖拽手感、滚轮步进是否合意）。
- 冻结包验收；Blender 导出对比（需要 Blender 进程）。
- 两个视图并排时各视图相机 / 收起状态的独立性没有专门用例：验收只跟活动视图走，没有断言另一个视图的定位器状态。
- 16:18 那次验收在「三个切片页之后回到 XY 页再拖动」处超时过一次，当时工作区处于多视图改到一半的状态；收尾后未复现，根因没有定位。

## 已知限制与下一步

- 左上角占用：定位器固定在画布左上角；画布过小时自动隐藏，不做自动避让。
- 角落交互：定位器矩形内的左键拖动用于旋转小图、Ctrl+左键滚转、滚轮推拉、右下角图标收起；该角落的 2D 框选手柄与坐标浮框不可点。
- 迷你渲染开销：降采样已实测（WSe₂ 单帧 150×150×200 → 50×50×50：步进 ≈0 ms、分块均值 ≈24 ms、`nanmean` ≈50 ms）；拖动旋转时每次重渲染的离屏耗时未单独计时，更大数据体（NiHITP）未验证。
- 相机初始方向为等轴 + E 轴朝上；相机状态（方向、up、缩放）只保存在控件里，切页保留、不随复现文件保存，每个视图各有一份。收起状态不跨页。
- 缩略图的折叠 / 展开按钮是自绘图标，没有键盘焦点；Shift+左键在小图上不做任何事（主 3D 视图里它是平移），这是按「不加平移」的要求做的取舍。
- 图标方向：收起箭头指向左上角（缩回角落），展开箭头指向右下角（从角落展开）。初版把两个方向画反了，用户指出后已改正，并有回归用例锁定。
