# 体素蜂群多视图适配：底座隔离、双向切页过渡与双视图定向迁移

- 日期：2026-12-09
- 状态：阶段 1–3 自动化已落地并通过全量回归；真实窗口验收（§7.2）已实跑通过；已随 v1.26.0 发布 GitHub 与 MatElab（2026-12-10）；人工视觉复核（§7.3）与归档未完成。验收记录见 §9。
- 前置：
  - [多视图聚焦、隔离与结果页开新视图](multi-view-focus-isolation.md)
  - [专注画布改为多视图放大](view-zoom-focus.md)
  - [体素蜂群过渡连续性：显示映射滑移 + 父页→子页退场](volume-swarm-transition-continuity.md)

---

## 1. 目标

把体素蜂群叠加层（宿主 `PluginSession` / `VolumeIntroOverlay` / `VolumeReveal` 与插件 `voxel_swarm_intro`）完整适配到多视图实时渲染面架构，实现三类清晰且互不冲突的视觉行为：

1. **多视图底座按视图隔离**：彻底消除单画布全局假设导致的跨画布错画、观察者泄漏、失焦残帧、平铺切焦误触发过渡与批量刷新误触发。
2. **平铺多视图下裁剪 / 裁空新建 3D 视图 V2 → “传送门接力”定向迁移 + V1 无粒子平滑长回**：
   - 保持独立 `ViewSurfaces`（**不合并为大 3D 窗口 / 多 viewport**）；
   - 裁剪（框内）与裁空（框外）统一语义：均是把父视图 V1 中保留进子视图 V2 的那部分体素（`retained_mask`）从 V1 定向流向 V2 边界并在 V2 中组合点亮，**视图间空隙不出现体素**；
   - V2 默认继承 V1 的观察朝向（方位 / 仰角 / 滚转），并对 V2 数据体居中与适配缩放（裁空后包围盒不变时保留原构图）；
   - 粒子离开后，V1 被掏空的部分通过纯 `VolumeReveal` **无粒子平滑长回**完整原始数据体。
3. **单视图 & 多视图放大模式（`is_zoomed()`）下切换不同 3D 标签页 → 沿用现有理念并补全双向差集**：
   - 缺失部分（`B \ A`）蜂群吸回并逐体素点亮，多余部分（`A \ B`）蜂群退场散出，重叠部分（`A ∩ B`）执行显示映射滑移；
   - 同时支持单向包含（父 ↔ 子、祖先 ↔ 后代）与**同源兄弟裁剪页互切**（裁剪 A ↔ 裁剪 B）。

---

## 2. 已确认的产品与架构决策

| 决策项 | 结论 |
|---|---|
| 渲染架构 | 保留现有每视图一套独立 `ViewSurfaces`（独立 `plotter`、`volume_session`、`ViewInteraction`），通过双视图协调器实现迁移；**不做**单大 VTK 窗口切局部 |
| 视图间空隙 | 严格不出现体素；粒子穿出 V1 视口边界即被 V1 原生窗口裁剪，经极短跨隙延迟后从 V2 朝向 V1 的边界涌入 |
| V1 恢复方式 | **无粒子平滑长回**：V1 仅在流出阶段画粒子，长回阶段使用纯 `VolumeReveal` 几何到达场（从缺口边界向内部平滑生长恢复基线），零额外粒子 |
| V2 相机继承（1.A） | **继承观察朝向 + 居中适配缩放**：沿用 V1 相机的观察方向与 `view_up`（含 E 翻转姿态），围绕 V2 包围盒重新居中取景；若包围盒与 V1 一致（典型如裁空）则保留 V1 的距离与焦点避免画面跳动 |
| 裁剪与裁空语义 | 统一使用 `retained_samples_mask(V1, V2)`：裁剪迁框内、裁空迁框外，逻辑完全同构 |
| 单视图 / 放大模式切页（2.B） | 同时支持单向包含（父↔子 / 祖先↔后代）和**兄弟裁剪页双向互切**（多余部分退场 + 缺失部分吸回 + 重叠部分显示映射滑移） |
| 平铺多视图点击切焦 | 两格均已可见时不重播退场 / 吸回；若切焦时旧视图正在播动画，精准收尾对应视图并补绘一帧，绝不留残帧 |
| 协议兼容性 | 保持 `api_version = 5` 向后兼容：新增可选能力 `volume_migration_overlay` 与 `VolumeIntroSource` 带默认值的可选字段，旧插件不受影响 |

---

## 3. 现状根因清单（实施前必须知晓）

1. `PluginSession._intro_overlay` 为全局单例（`bandscope/extensions/plugin_host.py` `_ensure_intro_overlay`），永久锁在首次播放的 `plotter` 上，跨视图播放时粒子画错画布，旧视图销毁后产生悬空引用。
2. `_IntroRun` / `_TransitionRun` 未持有目标 `view_id / plotter / volume_session / overlay / cmap`，tick 与收尾均临时读取 `self.window.plotter` / `self.window.volume_session`，切焦后收尾会摘错 `iren` 观察者、补绘错画布，导致失焦视图停在半透明/黑屏残帧。
3. `_last_3d_spec` 为窗口级单例，`ResultWorkspace.activate_view(V2)` 又先切 `_active_surfaces = V2` 再调 `activate_page(P2)`：
   - 平铺多视图中点选已打开的父/子视图会误触发退场或吸回；
   - `capture_pending_transition_display` 此时读到的是 V2 而非 V1 的 `volume_session`，导致 `outgoing` 快照错抓。
4. `crop_integration.py` 中 `volume_roi` 分支在 `_publish_result_page(self, spec)` 之后又立即调用 `_invalidate_scope_render_state()` + `global_refresh()`，清空 V2 会话并二次刷新，立刻打断刚起播的动画；满 6 视图被拒时已落下的 `_pending_volume_transition` 未释放。
5. `ViewWorkspaceController.refresh_all_views()` 批量重渲染（`_view_bulk_refresh=True`）逐个激活视图时未屏蔽 `_arm_page_transition`。
6. `refactored_app.py` 首帧渲染时 `surfaces.pending_default_camera = True` 会强制调用 `_reset_3d_camera_to_default()`，覆盖 `on_cut()` 已拷贝进新页 `params` 的父页相机姿态。
7. `plugins/voxel_swarm_intro/entry.py` 用单槽 `_swarm / _exit / _enter` 保存粒子状态，不支持同一时刻挂起两份同协议或成对迁移状态。

---

## 4. 场景行为与降级矩阵

| 场景 | 条件 | 行为 |
|---|---|---|
| 新数据首次 3D 渲染 | `_pending_volume_intro=True` | 在当前活动视图播 `intro` 入场 |
| 平铺多视图下裁剪 / 裁空开新 3D 视图 V2 | `not is_zoomed()`、新开独立视图 V2、V1 与 V2 均在网格可见且为 3D、体素数 ≤ 上限、插件声明 `volume_migration_overlay` | **双视图定向迁移 + V1 无粒子长回**；V2 继承 V1 朝向并居中缩放 |
| 同上，但插件不支持迁移能力 / V1 不可用 | 未声明 `volume_migration_overlay` 或 V1 无活跃 3D 会话 / 超体素上限 | 降级为在 V2 自己画布上播放单视图 `exit` 退场（或直接出图） |
| 放大模式（`is_zoomed()`）下裁剪 / 裁空开 V2 | V1 已隐藏，仅 V2 可见 | 降级为单视图 `exit` 退场 + 映射滑移（从失焦前捕获的 V1 `outgoing` 起步） |
| 满 6 视图被拒 / 裁剪退化为 2D / 空裁剪 | `add_result_page` 返回 `None` 或目标非 3D | 立即丢弃待播载荷（含 `outgoing` 快照），不播放 |
| 单视图切换同源 3D 标签页 | 同视图 `_rebind_view`，两页同数据源、同 `full_shape`、均 3D | 按体素集合差播放：`only_old` 退场、`only_new` 吸回点亮、重叠区显示映射滑移 |
| 放大模式下切换同源 3D 标签页 | `is_zoomed() == True`，切到已有视图 V2 或重绑 | 同上（旧视图快照与上下文在 `_on_view_about_to_blur(V1)` 切渲染面之前预捕获） |
| 平铺多视图点击切焦（V1 ↔ V2） | `not is_zoomed()`、目标页已有视图、仅移焦 | **不触发过渡**；若旧视图或成对迁移正在播放，先精准收尾再移焦 |
| 拖入新建视图 / 批量全量重渲染 | `open_view_for_page` 新建格 / `_view_bulk_refresh=True` | **不触发过渡** |
| 动画播放中发生打断 | 任一参与视图交互、切焦、换页、关视图、视图换序/交换、网格 resize、放大切换、旋转预览、换数据/换帧、关闭窗口 | 立即成对/按视图干净收尾：停表、摘对应 `iren` 观察者、摘对应 `VolumeReveal`、清对应 `overlay`、对应 `plotter.render()` 补绘一帧 |

---

## 5. 分阶段实施路线与接口约定

> **强约束**：严格按「阶段 1 → 阶段 2 → 阶段 3」顺序交付；每阶段均须通过本阶段定向自动化测试与全量回归，阶段 3 完成后补真实窗口验收脚本。阶段间不破坏已有 API 5 插件与既有测试替身。

### 阶段 1：多视图底座隔离 + V2 相机朝向继承 + 修复现有多视图缺陷

**目标**：彻底解决现状根因 1–6，保证现有入场 / 退场 / 吸回在多视图下 100% 不串画布、不残帧、不误触发，且裁剪/裁空开新视图 V2 默认继承 V1 观察朝向。

#### 1.1 `ViewSurfaces` 与渲染面宿主（`bandscope/app/view_surfaces.py`、`bandscope/app/view_surfaces_host.py`）
- `ViewSurfaces` 新增字段：
  - `intro_overlay: Any = None`（本视图专属 `VolumeIntroOverlay`，默认懒创建）
  - `last_3d_spec: Any = None`（本视图上次渲染的 3D `AnalysisPageSpec`）
- `_reset_view_interaction(surfaces)` 与 `_destroy_view_surfaces(view_id)`：
  - 先回调宿主 `PluginSession.cancel_for_surfaces(surfaces)`（取消绑定到该 `plotter` / `volume_session` 的一切入场、过渡与迁移）；
  - 清理 `surfaces.intro_overlay.clear(render=False)` 并置 `None`（复用池接手前彻底解绑）；
  - 置 `surfaces.last_3d_spec = None`。
- `on_result_page_closed(page_id)`：遍历所有 `ViewSurfaces`，将匹配 `page_id` 的 `surfaces.last_3d_spec` 置 `None`（同时兼容无渲染面替身的窗口级 `_last_3d_spec`）。

#### 1.2 `PluginSession` 显式绑定目标视图（`bandscope/extensions/plugin_host.py`）
- `_IntroRun` 与 `_TransitionRun` 新增显式目标引用字段：
  - `view_id: Optional[str]`
  - `plotter: Any`
  - `volume_session: Any`
  - `overlay: Any`
  - `cmap: Any`（启动时捕获色带名/对象，防止切焦后读到另一视图的色带）
- `_ensure_intro_overlay(spacing, *, surfaces=None, plotter=None)`：
  - 优先复用测试注入的 `self._intro_overlay`（仅当其 `plotter` 未指定或与当前 `plotter` 一致）；
  - 否则按 `surfaces.intro_overlay`（或按 `id(plotter)` 缓存）创建/复用，并在每次启动时按当前 `spacing` 更新 `overlay.base_size`。
- 所有运行期操作改为使用 `run.plotter` / `run.volume_session` / `run.overlay` / `run.cmap`：
  - `_tick_volume_intro` / `_tick_volume_transition` 核对 `run.volume_session` 的 `active` 与 `scene_token`；
  - `_install_*_observer` / `_remove_*_observer` 针对 `run.plotter.iren`；
  - `_finish_intro_reveal(run)` 补渲染 `run.plotter.render()`；
  - `_set_volume_visible(True, volume_session=run.volume_session)` 针对 `run.volume_session`；
  - `_finish_volume_intro` / `_finish_volume_transition` 清理 `run.overlay`。
- 新增 `cancel_for_surfaces(surfaces) -> None` 与 `cancel_all_overlays() -> None`。

#### 1.3 切焦清理、`_last_3d_spec` 隔离与 `volume_roi` 修复（`bandscope/app/refactored_app.py`、`bandscope/app/crop_integration.py`、`bandscope/app/view_integration.py`）
- `_on_view_about_to_blur(view_id)`：
  - 处于放大模式（`is_zoomed()`）且未处于 `_view_bulk_refresh` 时，**在取消动画前先结束旧动画（还原真实基线显示数组）**，再捕获旧视图的 `_blurred_zoom_source = {"spec": ..., "context": ..., "outgoing": ..., "view_id": view_id}` 供随后的 `on_result_page_activated` 使用；
  - 无论是否放大，均调用 `session.cancel_for_surfaces(surfaces)`（或在迁移进行中通知协调器收尾），确保旧视图在失焦前干净还原并补绘一帧（顺带保证 `capture_snapshot` 不拍到半截残帧）。
- `on_result_page_activated(page_id)` 与 `_arm_page_transition(spec)`：
  - 若 `_view_bulk_refresh` 为真，清空 `_pending_volume_transition` 与 `_blurred_zoom_source` 并跳过装弹；
  - 取“上一 3D 页”的规则：
    - 若当前处于放大模式且存在有效 `_blurred_zoom_source`（且不是同一 `page_id`），取 `_blurred_zoom_source`；
    - 否则取当前活动视图自己的 `surfaces.last_3d_spec`（兼容无 `ViewSurfaces` 替身时退回 `self._last_3d_spec`）；若与新 `spec` 相同或为 `None`（例如平铺多视图点击已渲染视图、拖入建新视图），**不装弹**。
- `view_integration.py`：`on_view_open_rejected` 同步清理宿主未消费的 `_pending_volume_transition`（与 `_pending_volume_migration`）。
- `crop_integration.py`（`volume_roi` 修复）：
  - 在 `_publish_result_page(self, spec)` **之前**处理范围计算缓存失效（`_invalidate_denoise_dependents()`），**不清空父视图 V1 的 `volume_session`**；
  - 移除 `_publish_result_page` 之后对新视图 V2 的冗余 `_invalidate_scope_render_state()` + `global_refresh()`（仅保留当 `_publish_result_page` 走旧单视图 `add_page` 替身且未重新激活时的兜底），确保 V2 首帧只渲染一次，不被二次刷新打断。
- **V2 默认继承 V1 相机朝向 + 居中适配缩放（决策 1.A）**：
  - 在 `crop_integration.py` `on_cut()` 生成 3D 结果页时，在 `params`（或一次性过渡/视图元数据）中记录父视图当前相机快照 `inherit_camera_from`（含 `position / focal_point / view_up / parallel_projection / parallel_scale / e_flip_applied` 与父页包围盒签名）；
  - 在 `refactored_app.py` 3D 首帧渲染 `pending_default_camera` 分支中：
    - 若新页携带继承的父视图相机姿态，不再调用 `_reset_3d_camera_to_default()`；
    - 改为 `_apply_inherited_3d_camera(inherited, same_bounds=...)`：
      - 若新旧数据体世界包围盒相同（如裁空），直接沿用父视图的 `camera_position`（保留完全一致的朝向与缩放）；
      - 若包围盒变化（如裁剪缩小），先 `plotter.reset_camera()` 获得新数据体的居中 `focal_point` 与适配 `distance`，再按父视图单位方向 `view_dir = normalize(pos - focal)` 与 `view_up` 设置 `camera.position = focal_point + view_dir * distance`、`camera.up = view_up`、`camera.OrthogonalizeViewUp()` 并 `ResetCameraClippingRange()`；
      - 同步 `_camera_e_flip_applied` 与父视图一致，避免 `_apply_pending_e_flip_camera()` 二次翻转 180°。

---

### 阶段 2：单视图 & 放大模式下任意同源 3D 页双向差集过渡（决策 2.B）

**目标**：让单视图与多视图放大模式（`is_zoomed()`）下切换任意两个同源 3D 标签页（父↔子、祖先↔后代、兄弟裁剪页 A↔B）都统一满足“缺失部分蜂群吸回点亮、多余部分蜂群退场散出、重叠部分显示映射滑移”。

#### 2.1 纯几何层：`bandscope/core/crop_model.py`
- 保持 `missing_samples_mask(full_context, reduced_context)` 签名与行为完全不变。
- 新增两个纯函数（只依赖 NumPy）：
  1. `retained_samples_mask(full_context, reduced_context) -> Optional[np.ndarray]`
     - 返回 `full_context` 网格上的布尔掩码 `finite(full) & present`，描述“在 `full` 中有限且在 `reduced` 中依然存在的体素”（裁剪=框内，裁空=框外，供阶段 3 迁移直接复用）。
  2. `diff_samples_masks(old_context, new_context) -> Optional[dict]`
     - 校验两侧 `full_shape` 相同且均为有效 3D 紧凑网格（支持 `spatial_valid_mask` 旋转裁剪有效掩码）；
     - 将两侧投影到共同的完整逻辑空间（或两者包围盒的最小并集网格 `union_bounds` 上，避免分配无谓空白），计算：
       - `removed_in_old`: `old` 网格上的布尔掩码（`old` 有限且不在 `new` 中 → 退场抽样源）；
       - `added_in_new`: `new` 网格上的布尔掩码（`new` 有限且不在 `old` 中 → 吸回抽样源 & `VolumeReveal` 隐藏掩码）；
       - `has_removed: bool`、`has_added: bool`。
     - 约束：若两侧 `full_shape` 不同或存在非法边界，返回 `None`；若 `not has_removed and not has_added` 返回空差异（不播粒子，仅在显示映射不同时可选滑移或不播）。

#### 2.2 渲染叠加层扩展：`bandscope/rendering/volume_intro.py`
- `VolumeIntroOverlay` 现有结构使用单一 `OVERLAY_NAME = "volume_intro_overlay"`。
- 为支持双向过渡同一画布上同时显示“退场粒子”与“吸回粒子”，支持传入自定义 `name: str = OVERLAY_NAME`（或轻量多槽，例如默认 `"volume_intro_overlay"` 用于入场/单向/吸回，第二槽 `"volume_exit_overlay"` 用于双向中的退场，互不覆盖）；`clear()` 清理所有关联 actor。
- `ViewSurfaces` 仍只挂一套叠加层管理器（或成对主/副 `VolumeIntroOverlay`），不增加外部接口复杂度。

#### 2.3 宿主装弹与双向运行器（`bandscope/app/refactored_app.py`、`bandscope/extensions/plugin_host.py`）
- `_arm_page_transition(spec)` 判定放宽至**同源任意两张 3D 页**：
  - 校验 `previous` 与 `spec` 同数据源（同一 `source_id` / 当前活动数据源）、非同一 `page_id`、均渲染为 3D；
  - 用 `diff_samples_masks(previous_context, target_context)` 分类（或在首帧渲染前仅存 `other = transition_other_context(previous, previous_context)` 与 `outgoing`，由 `begin_volume_transition` 在拿到新页真实 `current` 后自动判定方向为 `"exit"`、`"enter"` 或 `"both"`！）：
    - **推荐延迟判定**：装弹时不再受限于 `_is_crop_derivative_of` 的直接父子关系，只要上一 3D 页与新页同源且不是同一页（且处于单视图重绑或放大模式切页），就捕获上一页 `other` + `outgoing` 落下 `kind="auto"`；到 `_maybe_start_volume_transition` 拿到新页 `current` 后调用 `diff_samples_masks(other, current)` 自动分派：
      - 仅 `has_removed` → 走原有 `"exit"` 路径；
      - 仅 `has_added` → 走原有 `"enter"` 路径；
      - `has_removed and has_added`（兄弟裁剪页互切）→ 走新增 `"both"` 双向路径！
- 双向 `"both"` 路径在 `PluginSession` 内的实现：
  - 仍只复用插件现有的 `TRANSITION_KIND_EXIT` 和 `TRANSITION_KIND_ENTER` 两个方向回调，**不需要插件新增协议方法**（前提是插件支持同时存在 `_exit` 与 `_enter`——**当前 `VoxelSwarmIntroPlugin` 本来就分设了 `self._exit` 与 `self._enter` 两个独立槽，天然兼容！**）；
  - 粒子预算对半分摊（例如退场与吸回按体素数比例分配总 `count`，总量不超过单次 `count` 上限），同一 `QTimer` 同步驱动：
    - `exit` 粒子：按 `removed_in_old` 从 `other` 抽样、以 `other` 的世界坐标（`shifted_origin`）起飞，颜色从 `outgoing` 滑向新页外观，绘制到副叠加层；
    - `enter` 粒子：按 `added_in_new` 从 `current` 抽样，落位即通过 `VolumeReveal(hidden=added_in_new)` 逐体素点亮 `added_in_new`；
    - 重叠部分（`~added_in_new`）：继续由同一个 `VolumeReveal.set_morph(out_grid, incoming, ...)` 做显示映射滑移（其中 `reindex_display_arrays` 已天然处理两块不同 `data_bounds` 的交集重索引，非交集处填 0！）；
    - 总时长取 `max(exit_duration, enter_duration)`，任一分支先到进度 1 即清掉该侧叠加层，全部完成后统一收尾。

---

### 阶段 3：双视图“传送门接力”定向迁移 + V1 无粒子平滑长回

**目标**：在平铺多视图下裁剪或裁空新建 3D 视图 V2 时，呈现“V1 掏空并定向流出 → 视图间空隙零体素 → V2 继承视角且空白涌入组合点亮 → V1 无粒子平滑长回”的完整效果。

#### 3.1 协议与能力扩展（`bandscope/extensions/compat.py`、`bandscope/extensions/api.py`）
- 保持 `SUPPORTED_API_VERSIONS = frozenset({1, 2, 3, 5})`（不破坏现有 API 5 插件）。
- `compat.py` 新增：
  - `CAPABILITY_VOLUME_MIGRATION_OVERLAY = "volume_migration_overlay"`，加入 `SUPPORTED_CAPABILITIES`；
  - `MIGRATION_CAPABILITIES = (CAPABILITY_VOLUME_MIGRATION_OVERLAY,)`；
  - `TRANSITION_KIND_MIGRATE_OUT = "migrate_out"`、`TRANSITION_KIND_MIGRATE_IN = "migrate_in"`、`MIGRATION_KINDS = (TRANSITION_KIND_MIGRATE_OUT, TRANSITION_KIND_MIGRATE_IN)`。
- `api.py` `VolumeIntroSource` 追加带默认值的可选字段（100% 向后兼容旧构造调用）：
  - `flow_direction: Optional[Tuple[float, float, float]] = None`（归一化 3D 世界方向：流出时指向目标视图边界，流入时指向从来源视图边界飞入的方向）
  - `flow_distance: float = 0.0`（沿 `flow_direction` 保证穿出 / 源自视口边界外的世界距离）
  - `flow_phase: Tuple[float, float] = (0.0, 1.0)`（该侧粒子在全局迁移时间轴中的起止窗口，便于插件对齐节奏）
- `Plugin` 基类新增默认不参与的迁移钩子（与 `volume_transition_*` 对称，或复用 `volume_transition_*` 并扩展 `kind`——**推荐独立命名 `volume_migration_*` 或显式能力门控**，避免旧插件误收到未知 `kind`）：
  - `volume_migration_point_count() -> int`（默认 `0`）
  - `volume_migration_duration() -> float`（默认 `0.0`，宿主裁剪范围 `0.4 ~ 5.0` 秒）
  - `on_volume_migration_started(source: VolumeIntroSource) -> None`
  - `volume_migration_frame(source: VolumeIntroSource, progress: float) -> Optional[VolumeIntroPoints]`
  - `on_volume_migration_finished(source: VolumeIntroSource, *, completed: bool) -> None`

#### 3.2 纯数值辅助模块（`bandscope/extensions/volume_intro.py`）
新增 3 个无 Qt / VTK 依赖的纯函数（可直接单测）：
1. `screen_vector_to_camera_world_direction(screen_dx, screen_dy, *, camera_position, focal_point, view_up) -> Tuple[float, float, float]`
   - 将 `ViewGrid` 两视图中心差的 2D 屏幕单位向量 `(dx, dy)`（Qt 屏幕 y 向下）正交投影到目标相机基底 `(right, up)` 上，得到单位 3D 世界向量 `normalize(dx * right - dy * up)`；输入退化时回退 `(1.0, 0.0, 0.0)`。
2. `viewport_escape_distance(center, half_diagonal, *, camera_position, focal_point, view_angle, aspect, parallel_projection, parallel_scale) -> float`
   - 估算粒子从数据体中心出发保证飞出视口矩形外侧所需的最小世界距离（带安全系数如 `1.35`），避免粒子还没出框就停下，也避免飞得过远浪费速度感。
3. `build_regrow_arrival_field(alpha_base, shape, *, mask_c_order, start_progress, end_progress, width, fallback_direction=None, origin=(0,0,0), spacing=(1,1,1), visible_threshold=...) -> ArrivalField`
   - 为 V1 的**无粒子平滑长回**构建纯几何到达场（不建 KD-Tree）：
   - 对 3D 布尔掩码 `mask_c_order` 调用 `scipy.ndimage.distance_transform_edt(mask_c_order)` 计算每个被掏空体素到非掏空区（`~mask`）的欧氏距离；
   - 若存在有效外边界（`dist.max() > 0` 且并非整块全选），将距离归一化映射到 `[start_progress, end_progress - width]`：**边界体素最先长回、中心体素最后合拢**；
   - 若几乎整块都被选中（无显著内边界，如 `mask.all()`），沿 `fallback_direction`（流出的反方向）做线性波面映射；
   - 低于 `visible_threshold` 的暗体素按 `DIM_ARRIVAL_SPAN` 在末段均匀淡入（复用现有防末帧卡顿策略），返回标准 `ArrivalField` 直接喂给 `VolumeReveal.bind()`。

#### 3.3 宿主双视图迁移协调器（`bandscope/extensions/plugin_host.py`、`bandscope/app/refactored_app.py`、`bandscope/app/crop_integration.py`、`bandscope/ui/view_grid.py`）
- `ViewGrid` 暴露只读查询：`view_body_rect(view_id) -> Optional[QRect]`（返回单元格画面区几何，供宿主计算 V1→V2 的 2D 屏幕方向向量）。
- `crop_integration.py` 在 `on_cut()` 构造 3D 结果页时，除保留现有 `other`（供放大模式 / 旧插件降级用）外，记录来源视图 `source_view_id` 与来源上下文，交由 `_pending_volume_migration`。
- 当 V2 首帧渲染与继承相机取景落定后（`refactored_app.py` `_maybe_start_volume_transition` 之前先检查 `_maybe_start_volume_migration`）：
  - 前置核对：非放大模式、V1 与 V2 为两个不同视图且均在网格中可见、两视图均有活跃 3D `volume_session`、体素数均 ≤ `INTRO_REVEAL_MAX_VOXELS`、插件支持 `volume_migration_overlay`。任一不满足即回退到单视图过渡路径。
  - 计算 `retained_mask = retained_samples_mask(v1_ctx, v2_ctx)`，校验非空。
  - 统一抽样策略：**只抽样一次**（按 `retained_mask` 在 V1 数据上按亮度抽样 `count` 个体素），得到同一批物理体素在 V1 世界网格和 V2 世界网格里的精确对应坐标 `targets_v1`、`targets_v2` 以及显示权重 `weights_v1` / `weights_v2`（若 V2 因裁剪后重归一化导致亮度变化，V2 侧粒子颜色自然用 V2 的 `weights_v2` 与 `level_info`，V1 侧用 V1 的 `weights_v1` 与 `level_info`）。
  - 计算 `dir_out` / `dist_out`（V1 相机基底）与 `dir_in` / `dist_in`（V2 相机基底）。
  - 构造并启动 `_MigrationRun`（单 `QTimer` 同步驱动两端）：
    - **V1 侧**：
      - `V1_reveal = VolumeReveal(V1.volume_session, width=...)`，`begin(hidden=retained_flat_vtk)` 瞬间掏空迁移区；
      - 立即绑定 `build_regrow_arrival_field(...)`（长回窗口例如 `[0.45, 1.00]`），因此在 `progress < 0.45` 期间掏空区严格保持隐藏，`progress >= 0.45` 时无粒子平滑长回；
      - `V1.overlay` 在 `0.00 ~ 0.55` 区间绘制流出粒子（亮度按 V1 等效不透明度校准，已出视口或淡出粒子立即剔除，结束后清 `V1.overlay`）。
    - **V2 侧**：
      - `V2_reveal = VolumeReveal(V2.volume_session, width=...)`，`begin(hidden=None)` 全隐藏呈现空白视图；
      - 预演帧拿 V2 流入第 0 帧 `landing` 绑定 `build_arrival_field`（覆盖 `0.12 ~ 0.92` 区间）；
      - `V2.overlay` 在 `0.12 ~ 0.92` 区间绘制涌入粒子（进度 < 0.12 时保持空白），粒子落位即点亮 V2 真实体素、粒子随即淡出。
  - **成对打断与收尾**：
    - V1 与 V2 的 `plotter.iren` 均挂 `StartInteractionEvent` 观察者；
    - 接入 `_on_view_about_to_blur`、`_destroy_view_surfaces`、`_reset_view_interaction`、`swap_views`（`view_order_changed`）、`ViewGrid.resizeEvent`（或视口几何变化）、`set_zoomed`、旋转预览、换数据/换帧、`shutdown()`；
    - 任一侧触发取消，`_finish_volume_migration(completed=False)` 同步执行：停表 → 移除两端观察者 → 摘除两端 `VolumeReveal` → 清理两端 `overlay` → 恢复两端可见性 → **两端各自 `plotter.render()`** → 对插件各调用一次 `on_volume_migration_finished(source_out/in, completed=False)`。
    - 正常播放到 `progress >= 1.0` 时走 `_finish_volume_migration(completed=True)`。

#### 3.4 插件侧改动（`plugins/voxel_swarm_intro/`）
- `plugin.json`：
  - `capabilities` 追加 `"volume_migration_overlay"`；
  - 插件版本升至 `1.6.0`（同步 `requires_app` 与包含本能力的新版主程序对齐，发版前遵循 `plugins.md` 规范）。
- `entry.py`：
  - 将内部粒子状态从单槽改为按 `source_token` 索引的字典（如 `_migrations: Dict[str, Any]`，同时保持 `_swarm / _exit / _enter` 兼容），保证 V1 流出与 V2 流入两份状态同时存活互不覆盖；
  - 实现 5 个 `volume_migration_*` 钩子；
  - 默认复用现有 `points`、`magnet`、`swirl`、`size` 与 `exit_enabled` 开关（关闭退场/过渡开关时返回 0 不参与迁移）。
- `swarm.py`：
  - 新增 `MigrateOutState` / `build_migrate_out` / `migrate_out_frame`：
    - 沿 `source.flow_direction` 对 `targets` 投影排序：**越靠近目标视图边界的粒子出发延迟越小**；
    - 运动模型：从原位出发，沿 `flow_direction` 加速拉出至 `flow_distance`（附带微弱横向螺旋收束与蜂群抖动，像一股流动的体素流），离开边界后快速淡出，不拖尾。
  - 新增 `MigrateInState` / `build_migrate_in` / `migrate_in_frame`：
    - 起点设在 `targets - flow_direction * flow_distance` 附近（带轻微横向流束散度），沿 `flow_direction` 涌入；
    - 落位进度 `landing` 结合沿流向的投影顺序与低频空间噪声（最先到达侧略早落位、相邻体素空间连贯），落在 `[phase_start + 0.35 * span, phase_end - 0.10 * span]`，保留现有磁力减速 + 轻微旋进 + 末段线性速度 `LANDING_TAIL`，确保落位点亮丝滑无跳变。

---

## 6. 文件改动范围与边界

| 模块 | 文件 | 职责 |
|---|---|---|
| 核心几何 | `bandscope/core/crop_model.py` | 新增 `retained_samples_mask`、`diff_samples_masks` |
| 渲染叠加层 | `bandscope/rendering/volume_intro.py` | `VolumeIntroOverlay` 支持多命名槽（双向过渡退场+吸回同画布共存）与 `base_size` 更新 |
| 数值纯函数 | `bandscope/extensions/volume_intro.py` | 新增 `screen_vector_to_camera_world_direction`、`viewport_escape_distance`、`build_regrow_arrival_field` |
| 协议与兼容 | `bandscope/extensions/compat.py`、`bandscope/extensions/api.py` | `CAPABILITY_VOLUME_MIGRATION_OVERLAY`、`MIGRATION_KINDS`、`VolumeIntroSource` 可选流向字段、`Plugin` 迁移钩子 |
| 宿主会话 | `bandscope/extensions/plugin_host.py` | Run 按视图绑定、Overlay 按视图管理、`cancel_for_surfaces`、双向 `"both"` 过渡、双视图 `_MigrationRun` 协调器 |
| 视图与宿主 | `bandscope/app/view_surfaces.py`、`bandscope/app/view_surfaces_host.py`、`bandscope/app/view_integration.py`、`bandscope/ui/view_grid.py` | `ViewSurfaces.intro_overlay / last_3d_spec`、销毁/复用清理、满 6 视图清载荷、`view_body_rect()` 查询 |
| 主窗口与裁剪 | `bandscope/app/refactored_app.py`、`bandscope/app/crop_integration.py` | 失焦清理与放大模式预捕获、V2 继承 V1 朝向取景、`_arm_page_transition` 放宽至同源任意 3D 页、修 `volume_roi` 二次刷新、触发迁移与降级回退 |
| 插件本体 | `plugins/voxel_swarm_intro/plugin.json`、`entry.py`、`swarm.py`、`README.md` | 声明迁移能力、多 token 状态管理、定向流数学模型 |
| 开发者文档 | `docs/development/plugins.md` | 补充 `volume_migration_overlay` 能力与双向过渡说明 |

---

## 7. 验收标准与测试清单

### 7.1 自动化测试（全部使用合成数据，不依赖 `.local/data/`）

1. **核心与纯函数**：
   - `tests/core/test_crop_model.py`：`retained_samples_mask` 在轴对齐裁剪、旋转裁剪、裁空、多次叠裁下的正确性；`diff_samples_masks` 在父↔子、祖先↔后代、兄弟裁剪页（部分重叠 / 完全不重叠）、空差异与 `full_shape` 不一致时的正确性。
   - `tests/extensions/test_volume_intro.py`：`screen_vector_to_camera_world_direction` 覆盖左右/上下/对角/任意旋转相机；`viewport_escape_distance` 覆盖透视与平行投影；`build_regrow_arrival_field` 覆盖边界优先长回、全选回退与暗体素末段淡入。
2. **渲染叠加层与宿主会话**：
   - `tests/extensions/test_volume_intro_session.py` / `tests/extensions/test_volume_transition_session.py`：
     - 两套独立 `ViewSurfaces` 上，V1 播过入场后 V2 播过渡，粒子精确落在 `V2.overlay` 而非 `V1.overlay`；
     - V1 播动画中途切焦至 V2（含 2D / 3D），V1 的 `iren` 观察者被移除、V1 `reveal` 恢复、V1 `plotter.render()` 被调用，V2 不受污染；
     - 双向 `"both"` 过渡同时产出退场与吸回两套粒子且重叠区滑移、进度 1 完整恢复基线；
     - `_MigrationRun` 驱动 V1 掏空流出 + 无粒子长回、V2 空白涌入点亮；V1/V2 任一侧交互、关闭或 resize 时双端成对收尾且不留残帧。
3. **主窗口集成**：
   - `tests/integration/test_volume_transition_flow.py`（或新增 `test_volume_multiview_swarm.py`）：
     - 平铺多视图下点击 V1 ↔ V2 切焦**不触发**退场或吸回；
     - 批量重渲染（`refresh_all_views`）与拖入新建视图**不触发**过渡；
     - 满 6 视图被拒时 `_pending_volume_transition` / `_pending_volume_migration` 立即清空；
     - 放大模式（`is_zoomed()`）下点左侧树切换父↔子及兄弟裁剪页 A↔B，正确从失焦前捕获 `outgoing` 并播放单向 / 双向过渡；
     - 平铺下裁剪（含 `volume_roi`）与裁空开新视图 V2，不被二次刷新打断，V2 继承 V1 观察朝向且居中缩放（裁空保持原距离），并触发双视图迁移；
     - 关闭正在播放动画的视图进入复用池后再开新视图，无悬空 `plotter` 与残留 actor。
4. **插件测试**：
   - `tests/plugins/voxel_swarm_intro/`：定向流 `build_migrate_out / migrate_out_frame`、`build_migrate_in / migrate_in_frame` 的方向单调性、出发/落位顺序、边界有限性、多 `source_token` 并发隔离、开关关闭返回 0。
5. **全量回归**：`python -m unittest discover -s tests -t . -v` 通过。

### 7.2 真实窗口验收（使用 `.local/data/WSe2_step.npz`）

扩展 `scripts/validation/verify_volume_transition.py` 或新增 `scripts/validation/verify_volume_multiview_swarm.py`：
1. 平铺下从原始 3D 页裁剪新建 V2：核对 V2 首帧全隐藏为空白、V2 相机朝向与 V1 一致且居中、V1 框选区被掏空并沿 V1→V2 方向流出、随后 V2 从 V1 侧涌入点亮、V1 无粒子从边界向中心平滑长回至完整基线、原始强度 sha1 不变。
2. 平铺下从原始 3D 页裁空新建 V3：核对盒框外体素迁往 V3、V1 盒框外无粒子平滑长回、V3 保留与 V1 一致的相机视角与构图。
3. 平铺下点击 V1 / V2 / V3 来回切焦：核对零误触发动画、工具条与描边正常切换。
4. 动画播放中途（如 progress ≈ 0.3）点击另一视图 / 拖动视角 / 关视图：核对 100 ms 内成对干净收尾，V1 无掏空残帧、V2 无空白残帧。
5. 开启多视图放大模式，点击页面树在原始页 ↔ 裁剪页 ↔ 兄弟裁剪页间切换：核对单向与双向（多余退场 + 缺失吸回 + 滑移）均正常播放并收尾。
6. 记录双视图并发帧耗时（中位数 / 最大值）与自动截图到 `.local/outputs/volume-multiview-swarm/`。

### 7.3 人工视觉复核（需维护者亲自确认）

- V1 流出与 V2 涌入的跨隙节奏感（延迟是否自然、空隙是否严格无泄漏）；
- V1 无粒子长回的生长手感与起止时机；
- 裁空（大块框外迁移）的粒子密度与观感是否清爽；
- 兄弟裁剪页双向互切（退场+吸回同屏）的清晰度与帧率体感。

---

## 8. 下一步

1. 实施 agent 按 **阶段 1 → 阶段 2 → 阶段 3** 依次认领并落地，共享文件（`refactored_app.py`、`plugin_host.py`、`api.py`、`compat.py`）建议单线顺序集成，避免冲突。
2. 每阶段落地后更新本文档的「状态」与验收记录；全部自动化与真实窗口验收通过、维护者视觉复核并发布后，连同材料归档至 `docs/archive/`。

---

## 9. 验收记录（2026-12-09 ~ 2026-12-10）

实施按 阶段 1 → 阶段 2 → 阶段 3（拆成 3a 协议 / 数值 / 插件 与 3b 宿主协调器 / 窗口验收）单线顺序落地，共享文件不并行；全程未执行 git commit / push。

### 9.1 改动前基线

`python -m unittest discover -s tests -t . -v` → `Ran 3157 tests in 629.062s` → `FAILED (failures=8, skipped=5)`。8 个失败与本计划无关，均为 Qt 离屏环境下的鼠标 / 悬停类用例：`tests.exporting.test_orientation_preview`（1）、`tests.ui.test_axis_interval_bar`（2）、`tests.ui.test_momentum_calibration_dialog`（5）。日志 `.local/logs/baseline-tests.log`。

### 9.2 各阶段自动化

| 阶段 | 内容 | 全量回归 | 结论 |
|---|---|---|---|
| 阶段 1 | 底座隔离（按视图 `intro_overlay` / `last_3d_spec`、Run 绑定目标视图、`cancel_for_surfaces`）、切焦清理与放大预捕获、`volume_roi` 时序、V2 继承 V1 相机朝向 | `Ran 3178` → 8 失败（与基线逐条一致） | 通过 |
| 阶段 2 | `retained_samples_mask` / `diff_samples_masks`、叠加层多命名槽、同源任意 3D 页 `kind="auto"` 延迟分派、双向 `"both"` | `Ran 3214` → 同 8 失败 | 通过 |
| 阶段 3a | 迁移能力与 `volume_migration_*` 钩子、`VolumeIntroSource.flow_*`、三个纯数值辅助、插件 1.6.0 定向流 | 定向 355 + 88 全通过（未单独跑全量） | 通过 |
| 阶段 3b | `_MigrationRun` 双视图协调器、`view_body_rect` / `geometry_changed`、降级矩阵、成对收尾 | `Ran 3291` → 同 8 失败 | 通过 |

窗口验收修通后又做了一处最小产品修复（`view_integration.on_view_clicked` 在抓快照之前先取消迁移），随后全量回归 `Ran 3293 tests in 577.515s` → `FAILED (failures=8, skipped=5)`，仍只有既有 8 条。

全量耗时说明：基线 629s、阶段 1 1287s、阶段 2 1377s、阶段 3b 1415s、最终 577s。同一份代码在不同次运行之间相差 2 倍以上，判定为机器负载波动，不是本次改动引入的测试变慢。

### 9.3 真实窗口验收（§7.2）

脚本 `scripts/validation/verify_volume_multiview_swarm.py`，数据 `.local/data/WSe2_step.npz`，宿主 1.26.0，插件 `voxel_swarm_intro 1.6.0`，Windows 真实窗口（`QT_QPA_PLATFORM=windows`）。结果 `passed=55, failed=0, not_executed=[]`，退出码 0；报告 `.local/outputs/volume-multiview-swarm/report.json`，自动截图同目录。

- ① 平铺裁剪开 V2：V2 首帧 `in_revealed=0.0`（截图仅色条与方位标）；V1 掏空 589152 体素；单次抽样 48062；相机 `direction_dot=1.0 / up_dot=1.0 / 居中误差 0.0`；V1 长回到达场 0.45–0.94、V2 涌入 0.40–0.88，两端终值均等于基线；原始强度 sha1 `08226b59…` 不变。
- ② 平铺裁空开 V3：抽样 60000 / 保留 4499973；V3 与 V1 同一网格与构图；两端终值等于基线；sha1 不变。
- ③ 平铺来回切焦：迁移 +0、过渡 +0，无待播载荷残留。
- ④ 播放中途打断（≈0.3）：点击另一视图 / 拖动视角 / 关视图的「取消被触发 → 成对收尾完成」分别为 37.2 / 39.7 / 40.1 ms，两端不留残帧。
- ⑤ 放大模式页面树切换：原始↔裁剪、裁剪↔兄弟裁空共 6 次过渡均播放并收尾，双视图迁移 +0。
- ⑥ 帧耗时：迁移 24 帧 median 46.75 ms / max 153.72 ms；过渡 150 帧 median 44.26 ms / max 94.60 ms。

口径说明：报告里的「100 ms」量的是「取消被触发 → 两端观察者 / 揭示 / 叠加层摘除并各补绘一帧完成」。报告同时如实记录「用户动作到观测」的总耗时（点击 839.5 ms、关视图 663.6 ms、拖动 51.5 ms），其中点击 / 关视图的耗时主要是既有的视图快照与控件拆卸，不是动画清理。若维护者要求「用户动作到画面静止 ≤ 100 ms」，点击与关视图路径仍会超时。

未覆盖：E 轴翻转打开时的迁移体素对应（本次验收 E 翻转关闭）。

### 9.4 未执行 / 待办

- §7.3 人工视觉复核（跨隙节奏、长回手感、裁空密度、兄弟页双向观感）**未执行**，需维护者亲自确认；自动截图与数值断言不等于视觉验收。
- 插件 `1.6.0` 的 `requires_app` 已对齐为 `>=1.26.0,<2.0.0`：1.26.0 即首个包含 `volume_migration_overlay` 宿主能力的发布版本。
- 已随 v1.26.0 发布 GitHub 与 MatElab（2026-12-10），主程序版本号 1.26.0；未归档。
- 已知残余风险：放大模式每次失焦会导出一次显示数组快照（大体积多次切页有短时内存与耗时开销）；相机继承快照只在渲染面首帧消费；迁移仅在两端体素数 ≤ 48M 时启用。
- `docs/development/testing.md` 的验收脚本清单未收录本脚本（该清单同样没有收录既有的 `verify_volume_intro.py` / `verify_volume_transition.py`），按现状未改。
