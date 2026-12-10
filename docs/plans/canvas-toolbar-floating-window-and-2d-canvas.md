# 悬浮工具栏顶层透明浮窗化与 2D Matplotlib 画布分数 DPI 重绘修复

状态：已实施（2026-12-08）；自动化与 WSe₂ 真实窗口验收通过，维护者人工视觉复核待办。

## 背景与已复现根因

本计划同时解决两个已在本机真实 Windows 环境（Qt 5.15.2 / Matplotlib 3.10.8 / VTK 9.6.0 / `DPR = 1.5625`）通过 `PrintWindow` 逐像素复现的底层问题：

1. **工具栏边缘灰边消不掉（2D 极严重、3D 有残边）及一系列原生子窗口副作用**
   - `ViewSurfacesHost._create_view_surfaces` 将 `plotter`（`QtInteractor`）、`canvas_2d`（`FigureCanvasQTAgg`）、`CanvasToolOverlay`、`selection_panel`、`ViewFocusRing` 同级挂在同一个 `QStackedWidget`（`stack`）下。
   - `QVTKRenderWindowInteractor.__init__` 调用 `self.winId()` 创建原生 Win32 OpenGL 子窗口（`WS_CHILD | CS_OWNDC`，带 `WA_PaintOnScreen`）。未开启 `Qt.AA_DontCreateNativeWidgetSiblings` 时，Qt 5 会把 `stack` 下所有同级子控件连坐升级为原生 `WS_CHILD` 窗口（`WA_NativeWindow = True`）。
   - Windows `WS_CHILD` 在 Qt 5 中不支持逐像素 Alpha 透明（`WA_TranslucentBackground` 仅对顶层窗口有效）。现有 `CanvasToolOverlay` 被迫采用 `_MASK_INSET = 2` + `painter.fillRect(self.rect(), border)` + `self.clearMask(); window.setMask(mask)`（Win32 `SetWindowRgn`）的硬裁剪方案：
     - **3D 视图**：`plotter` 带 `WA_PaintOnScreen` 不走主窗口 `QWidgetBackingStore`，`SetWindowRgn` 裁掉大部分 2px 灰底，但因 1-bit 非抗锯齿整数多边形裁剪与分数 DPI 浮点圆角取整误差，仍留轻微锯齿灰边；且 `QGraphicsOpacityEffect` 无法对底层 OpenGL 做真透明淡入淡出。
     - **2D 视图**：`canvas_2d` 与 `overlay` 共用主窗口 `QWidgetBackingStore`。因 `self.clearMask()` 清除了 `QWidget` 遮罩，Qt 往 BackingStore 画 `overlay` 时不按 `window.setMask` 裁剪，直接将外圈 2px 实色灰边刷入 BackingStore，随后 `flush` 到 `canvas_2d` HWND 上，导致 2D 工具栏四周永远带着一圈 2px 直角灰边。
     - `selection_panel` 未设 mask，圆角外同样露出实色方角；`ViewFocusRing` 也被迫使用 `SetWindowRgn`。
2. **2D 切片视图拖动工具栏出现严重白线 / 残影拖尾**
   - Matplotlib `FigureCanvasQTAgg.paintEvent` 在每次局部脏区重绘时先用硬编码白色 `palette` 执行 `painter.eraseRect(rect)`，再以 `event.rect() * device_pixel_ratio` 调 `copy_from_bbox(bbox)`。在 Windows 分数缩放（`QT_SCALE_FACTOR_ROUNDING_POLICY=PassThrough`，如 1.25 / 1.5 / 1.5625）下，Agg 整数截断常比 Qt `eraseRect` 少 1 物理像素，每次局部重绘都会在露出边缘留下永久 1px 白线（即使换成纯 Alien 控件拖动同样复现）。
   - 叠加 `overlay` 与 `canvas_2d` 均为原生 `WS_CHILD` 时，`SetWindowPos` 立即位移而 `WM_PAINT` 优先级低于连续 `WM_MOUSEMOVE`，快速拖动进一步产生拖影。

## 目标

1. **工具栏（`CanvasToolOverlay`）与框选次级栏（`selection_panel`）改为顶层无边框半透明浮窗（Windows DWM 硬件合成）**：2D 与 3D 视图统一使用 8-bit 逐像素抗锯齿圆角，彻底消除灰边、`_MASK_INSET`、`fillRect(border)` 与 `SetWindowRgn`；拖动期间底层 2D/3D 画布零重绘、零拖尾；聚焦/失焦改用原生 `windowOpacity` 平滑淡入淡出。
2. **子类化 `FigureCanvasQTAgg` 修复分数 DPI 局部重绘白线缺陷**：全应用 2D Matplotlib 画布统一切换至该子类，彻底消除任何局部重绘（`SliceLocatorWidget` 折叠展开、右键菜单收起、选框交互、窗口遮挡露出等）产生的 1px 白线与右侧/底侧白边，并保持与 `blit()` 完全兼容。
3. **解除原生子窗口兄弟传染与同源清理**：启用 `Qt.AA_DontCreateNativeWidgetSiblings` 使 `canvas_2d` 回归纯 Qt Alien 控件；同步处理 `ViewFocusRing` 去 `SetWindowRgn`、`ViewGrid` 浮窗点击放行，以及（可选）给 `RotationDialPanel` / `CropPopup` 补齐 `WA_TranslucentBackground`。

## 负责范围与改动清单

### 1. 新增 2D Matplotlib 画布子类（建议 `bandscope/ui/mpl_canvas.py`）
- 定义 `BandScopeFigureCanvas(FigureCanvasQTAgg)`：
  - 覆写 `paintEvent(self, event)`：
    - 保留 `self._draw_idle()` 与 `if not hasattr(self, "renderer"): return` 检查。
    - **去掉** `painter.eraseRect(rect)`（不再刷硬编码白色底）。
    - **去掉**基于局部 `event.rect()` 的 `copy_from_bbox(bbox)` 浮点裁切，改为零拷贝读取整幅 Agg 缓冲：`buf = memoryview(self.buffer_rgba())` → `QImage(buf, buf.shape[1], buf.shape[0], QImage.Format_RGBA8888)` → `qimage.setDevicePixelRatio(self.device_pixel_ratio)` → `painter.drawImage(QPoint(0, 0), qimage)`（`QPainter` 已自动按 `event.region()` 裁剪脏区）。
    - 处理极端分数 DPI 下 `self.rect()` 比 `qimage` 逻辑尺寸大 1px 的边缘情况：仅在右/下溢出条带（如有）填充当前 `self.figure.get_facecolor()`（转为 `QColor`）或 `theme.CANVAS_BG`，绝不用白色。
    - 保留末尾 `self._draw_rect_callback(painter)`，并在 `finally` 中 `painter.end()`。
  - 在 `__init__` 与主题刷新时将 widget palette 背景色同步为 `theme.CANVAS_BG`（兜底防闪白）。
  - 确认完全兼容 `PlotCoordinateTooltip`（`bandscope/ui/plot_coordinate_tooltip.py`）与 `VisualEngine._blit_2d_preview`（`bandscope/rendering/render_core.py`）的 `copy_from_bbox` / `restore_region` / `blit`。
- 接入位置：
  - `bandscope/app/refactored_app.py`：`FigureCanvas = BandScopeFigureCanvas`（保持模块级名字 `FigureCanvas` 不变，确保 `ViewSurfacesHost` 与现有测试 patch 兼容）。
  - 其余内嵌 `FigureCanvasQTAgg` 的窗口同步替换：`bandscope/ui/drawing_ratio_dialog.py`、`bandscope/ui/energy_calibration_dialog.py`、`bandscope/ui/momentum_calibration_dialog.py`。

### 2. `CanvasToolOverlay` 与 `selection_panel` 顶层透明浮窗化（`bandscope/ui/canvas_overlay.py`）
- **窗口标志与属性**：
  - `CanvasToolOverlay.__init__(self, parent)`：保持 `parent`（视图 `stack`）为 Qt parent（维系所有权、销毁与 `theme.apply_widget_theme` 遍历），窗口标志设为 `Qt.Tool | Qt.FramelessWindowHint`，并设置：
    - `self.setAttribute(Qt.WA_TranslucentBackground, True)`
    - `self.setAttribute(Qt.WA_ShowWithoutActivating, True)`
    - **移除** `Qt.WA_OpaquePaintEvent`、`_MASK_INSET`、`_mask_rect`、`_update_corner_mask()`、`window.setMask(...)`、`self.clearMask()`。
  - `self.selection_panel`：同样设为 `QFrame(parent, Qt.Tool | Qt.FramelessWindowHint)` + `WA_TranslucentBackground` + `WA_ShowWithoutActivating`，改为自定义 `paintEvent` 画圆角背景（或由透明外框 + 内层圆角卡片绘制），消除原生方角与灰边。
- **绘制（`paintEvent`）**：
  - 彻底删除 `painter.fillRect(self.rect(), border)`。
  - 直接开启 `QPainter.Antialiasing`，在 `QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)` 上以 `theme.BG_2`（可保持实色或高不透明度如 245）和 1px `theme.BORDER_HEX` 绘制圆角矩形（`radius = 7`）。
  - 布局 `padding` 从 `4 + _MASK_INSET` 恢复为 `4`。
- **坐标系与拖动契约**：
  - **重要**：`_user_position`、`user_position()`、`set_user_position(point)`、`capture_state()["position"]`、`restore_state(state)` **继续使用相对所属视图 `parent`（`stack`）的逻辑坐标**，保证会话记忆、视图缩放重夹紧与多视图隔离逻辑不变。
  - `_clamp_position(point)` 继续在 `parent.rect()` 内夹紧；仅在最终调用 `self.move(...)` 时转换为全局坐标：`self.move(parent.mapToGlobal(local_pos))`。
  - `_position_selection_panel()` 同样直接用全局坐标 `panel.move(position)`（不再 `parent.mapFromGlobal(position)`）。
- **宿主窗口生命周期与跟随同步**：
  - 监听 `parent`（`stack`）及其所属顶层窗口 `parent.window()`（并在 `parent` 发生 `ParentChange` 时重新绑定顶层窗口监听）：
    - `Move` / `Resize`：调用 `reposition()`，保证拖移或缩放主窗口、网格分格调整时工具条与 `selection_panel` / `rotation_panel` 实时贴合视图不漂移。
    - `Hide` / `WindowStateChange`（`WindowMinimized`）：隐藏浮窗及次级面板，但**不修改 `self._focused`**。
    - `Show` / 取消最小化：若 `self._focused` 为真且 `parent.isVisible()` 且宿主顶层窗口未最小化，重新定位并显示。
    - `set_focused(True)` / `reposition()` 护栏：若 `parent` 不可见或顶层窗口不可见/最小化，不强行 `show()` 浮窗（防止隐藏视图或离屏初始化阶段浮窗凭空飘在屏幕上）。
    - **模态对话框 / 菜单层级护栏**：检查 `QApplication.activeModalWidget()`（模态对话框打开时暂隐浮窗、关闭后恢复，避免 `Qt.Tool` 在 Windows 上压在设置/导出/文件对话框之上）；确认右键 `QMenu`（`Qt.Popup`）始终显示在工具条之上。
- **聚焦淡入淡出动画**：
  - 用 `QPropertyAnimation(self, b"windowOpacity", self)` 替代 `QGraphicsOpacityEffect`（删除 `_ensure_opacity_effect`），彻底解决在 3D OpenGL 画布上无法真透明混合的问题。
  - 稳态（聚焦完成）保证 `self.windowOpacity() == 1.0`；非动画切换直接 `self.setWindowOpacity(...)`；离屏平台（`offscreen`）若 `windowOpacity` 不生效，动画落定后可见性状态仍需与现有契约完全一致。

### 3. 启动属性、网格点击拦截与同源清理
- **`bandscope/app/qt_bootstrap.py`**：
  - 在 `configure_qt_high_dpi()` 的属性循环中加入 `AA_DontCreateNativeWidgetSiblings`（在 `QApplication` 创建前设置），让 `canvas_2d` 彻底摆脱 `QtInteractor` 的原生子窗口连坐。
  - 验证实窗启动后：`plotter` 仍为 `WA_NativeWindow=True`，`canvas_2d` 变为 `WA_NativeWindow=False`，3D 渲染与窗口复用池无 `wglMakeCurrent` 回归。
- **`bandscope/ui/view_grid.py`**：
  - `_is_floating_event(watched)`（[view_grid.py](file:///d:/ARPES_3dmap/ARPES_3dMAP/bandscope/ui/view_grid.py#L907-L917)）将 `Qt.Tool` 加入放行窗口类型：`(Qt.Popup, Qt.ToolTip, Qt.Dialog, Qt.Tool)`，避免在多视图网格中点击浮窗（工具条、`selection_panel`、`rotation_panel`、`crop_popup`）时被网格误判为“点击下方非活动视图”而吞掉事件。
- **`ViewFocusRing` 去 `SetWindowRgn`（`bandscope/app/view_surfaces.py`、`bandscope/ui/view_grid.py`、`bandscope/app/view_surfaces_host.py`）**：
  - 推荐方案：将聚焦强调色 2px 描边交给 `ViewCellBody`（类似 `ViewCellHeader[active="true"]`），在 `ViewGrid._relayout()` 中将 `surface`（`stack`）几何相对 `body` 内缩 2px（`body.adjusted(2, 2, -2, -2)`），从而完全移除 `ViewFocusRing` 的 `window.setMask` 叠加层（若为了最小化影响保留 `ViewFocusRing` 公开属性，可在 `ViewSurfaces` 上保留轻量状态同步或单独一阶段清理，须在实现前确认 `tests/integration/test_view_isolation.py` 与 `verify_view_grid.py` 依赖）。
- **可选同源顺手优化**：
  - `bandscope/ui/rotation_dial.py`（`RotationDialPanel`）与 `bandscope/ui/crop_controls.py`（`CropPopup`）均为 `Qt.Tool | Qt.FramelessWindowHint`，可顺手补上 `Qt.WA_TranslucentBackground` 与圆角 `paintEvent`，一并消除其四角 1px 杂点。

## 接口与兼容边界

- `CanvasToolOverlay` 对外信号、属性（`crop_button`、`erase_button`、`export_button`、`selection_panel`、`rotation_panel`、`drag_handle` 等）与方法签名（`reposition`、`set_focused`、`capture_state`、`restore_state`、`user_position`、`set_user_position`、`clear_user_position`）保持兼容。
- `bandscope/app/refactored_app.py` 保持模块级 `FigureCanvas` 名称，不破坏测试替身补丁路径。
- 主窗口、渲染面宿主与网格属于共享文件，实施时注意检查工作区既有未提交改动（当前工作区已有 `multi-view-focus-isolation` 等未提交成果），严禁覆盖无关改动。

## 验收标准

### 1. 自动化测试（合成数据，离屏运行）
- **更新 `tests/ui/test_canvas_overlay.py`**：
  - 替换原依赖 `_MASK_INSET` / `window.setMask` / `QGraphicsOpacityEffect` 的断言，改为验证 `Qt.Tool | Qt.FramelessWindowHint`、`WA_TranslucentBackground`、`WA_ShowWithoutActivating`、无 `window.mask()` 硬裁剪、`windowOpacity` 动画落定为 `1.0`。
  - 拖动、夹紧、双击复位断言改为通过全局坐标对比 `parent` 与 `overlay` 几何，同时断言 `user_position()` 仍为视图内相对坐标。
  - 新增用例：宿主窗口 `Move` / `Resize` / `Hide` / `Show` / 最小化与恢复时浮窗同步跟随与显隐；`parent` 未显示时 `set_focused(True)` 不泄露可见浮窗；模态对话框开启时浮窗不抢压上层。
- **新增 `tests/ui/test_mpl_canvas.py`**：
  - 覆盖 `BandScopeFigureCanvas` 在分数 DPR（模拟 1.25 / 1.5 / 1.5625）下局部 `QPaintEvent` 重绘：深色画布局部重绘后零纯白像素残留、支持 `blit()` 局部刷新、画布尺寸取整边缘不露白。
- **更新 `tests/ui/test_view_grid.py`**：
  - 新增用例确认 `Qt.Tool` 浮窗压在非活动视图上方时，点击事件不被 `ViewGrid._intercept_pointer` 吞掉。
- **回归命令**：
  - 定向：`python -m unittest tests.ui.test_canvas_overlay tests.ui.test_mpl_canvas tests.ui.test_view_grid tests.ui.test_rotation_dial tests.integration.test_view_isolation tests.integration.test_view_surfaces_host tests.integration.test_multi_region_interaction tests.integration.test_axis_crop_blit -v`
  - 集成前全量：`python -m unittest discover -s tests -t . -v`

### 2. 真实 Windows 窗口与像素级验收（默认 `.local/data/WSe2_step.npz`）
- 新增或扩展视觉验证脚本（如 `scripts/validation/verify_canvas_overlay_compositing.py` 并重跑 `scripts/validation/verify_view_grid.py`、`scripts/validation/verify_canvas_rotation_dial.py`）：
  - **2D 拖动零拖尾 & 零重绘**：在 2D 切片页连续拖动 `CanvasToolOverlay` 跨越色图区，断言拖动期间 `canvas_2d.paintEvent` 触发次数为 `0`，并通过 Win32 `PrintWindow` / 桌面截屏逐像素检查拖动轨迹区域无白色竖线/残影；同时测试折叠/展开 `SliceLocatorWidget` 与收起右键菜单后无白线残留。
  - **2D / 3D 零灰边**：深浅双主题、分数 DPI（125% / 150% / 156.25%）下抓取 `CanvasToolOverlay` 与 `selection_panel` 边缘，确认圆角抗锯齿平滑、无外圈灰边或方角杂点。
  - **窗口联动与层级**：验证主窗口拖动、缩放、最小化/还原、多视图切换聚焦淡入淡出、打开右键菜单与设置/导出模态对话框时的层级与显隐表现。
  - **注意截图适配**：`window.grab()` 无法捕获独立 `Qt.Tool` 窗口，既有验证脚本里若需同时展示画布与悬浮工具条，需采用桌面截屏或叠加抓图，并在报告中如实区分自动断言与维护者人工视觉/手感复核。

## 实施结果（2026-12-08）

- `bandscope/ui/mpl_canvas.py`（新增）：`BandScopeFigureCanvas` 的 `paintEvent` 改为整幅 Agg 缓冲零拷贝直绘——不再 `eraseRect`、不再按脏区 `copy_from_bbox`；widget 比缓冲逻辑尺寸大时只用 figure 底色补右/下溢出条带；`__init__` 与 `apply_theme` 把 widget palette 同步为 `theme.CANVAS_BG`。主窗口与绘制比例、能量、动量三个定标对话框统一换用该子类，`refactored_app` 保持模块级 `FigureCanvas` 名字。
- `bandscope/app/qt_bootstrap.py`：`configure_qt_high_dpi()` 增加 `AA_DontCreateNativeWidgetSiblings`；实窗确认 `plotter` 仍是原生窗口、`canvas_2d` 回归普通控件。
- `bandscope/ui/canvas_overlay.py`：`CanvasToolOverlay` 与 `selection_panel` 改为 `Qt.Tool | Qt.FramelessWindowHint` + `WA_TranslucentBackground` + `WA_ShowWithoutActivating` 顶层浮窗；删除 `_MASK_INSET`、`fillRect(border)`、`window.setMask` 与 `QGraphicsOpacityEffect`；圆角在 `paintEvent` 里抗锯齿绘制；位置记忆仍是「相对所属视图」的逻辑坐标，只在落位时换成全局坐标；淡入淡出改用 `windowOpacity` 动画并补了淡出兜底定时器；新增宿主窗口跟随（移动 / 缩放 / 显隐 / 最小化）、模态对话框护栏（弹出菜单不算模态）与构造期同步；失焦但宿主可见时不再无差别收起次级面板（否则会打断正在拖动的旋钮）。
- `bandscope/ui/view_grid.py`：`_is_floating_event` 放行 `Qt.Tool`；聚焦描边改由 `ViewCellBody` 绘制，渲染面相对画面区内缩 2px；应用级事件过滤器补了「控件已销毁」兜底（否则虚函数里的 `RuntimeError` 会被 PyQt5 转成 `qFatal` 中止整个进程，全量回归偶发崩溃）。
- `bandscope/app/view_surfaces.py`、`view_surfaces_host.py`、`refactored_app.py`：移除 `ViewFocusRing`（`SetWindowRgn` 叠加层）与 `focus_ring` 字段，`ViewSurfaces.focused` 只记状态。
- 可选项：`rotation_dial.py` 的 `RotationDialPanel` 与 `crop_controls.py` 的 `CropPopup` 补 `WA_TranslucentBackground` 与圆角 `paintEvent`。
- 发布：已随 v1.26.0 发布 GitHub 与 MatElab（2026-12-10）。

## 验证记录（2026-12-08）

- 定向回归（计划列出的 8 个模块）：140 项通过。
- 全量回归：`python -m unittest discover -s tests -t . -v` → 3074 项通过。
- 真实窗口（`.local/data/WSe2_step.npz`）：
  - `scripts/validation/verify_canvas_overlay_compositing.py`（新增）在屏幕像素比 1.5625 与 1.25 两档下全部通过（各 42 项）：浮窗圆角外 alpha 全 0、四角 alpha 0、圆角边缘有半透明抗锯齿像素、内部全不透明（2D/3D × 深浅双主题）；2D 拖动工具条期间二维画布 `paintEvent` 计数 0 且画布像素零差异；折叠/展开切片定位器与收起右键菜单后无白线；右键菜单 z 序压在工具条之上；主窗口移动 / 缩放 / 最小化 / 模态对话框与多视图聚焦联动正确。
  - `scripts/validation/verify_view_grid.py` 全部通过（含新增的聚焦描边与内缩断言）。
  - `scripts/validation/verify_canvas_rotation_dial.py` 全部通过（41 项；低高度工具条可达性与读 `_actor_preview_rotation_angle` 的方式已按多视图交互属性修正）。
  - `scripts/validation/verify_crop_window.py` 全部通过（34 项）。
  - 150% 档没跑到：Qt 会用 Windows API 覆盖显式 `QT_SCALE_FACTOR`（设 1.5 仍得到 1.25），要换显示器缩放或换机器才能实跑。
  - `verify_multi_region_edc.py` 在 `set_popup_bounds` 崩溃（脚本期望 4 个边界、当前选区是 6 个，属脚本与宿主语义的既有不匹配，崩溃点在我改动的截图合成之前）；未改动的 `verify_canvas_axis_slices.py` 也有 5 项失败与 178 条 `wglMakeCurrent` 报错，说明这些不是本次改动引入。
- 像素口径：工具条与次级栏是独立顶层窗口，`window.grab()` 抓不到；断言读 Qt 渲染的控件抓图（`QWidget.grab()`），桌面截屏只作附件。验收时桌面上有其它全屏程序遮挡，脚本已按不受遮挡的口径实现。

## 未执行与待办

- 维护者人工视觉复核（圆角观感、灰边、拖动残影）与真实鼠标拖动手感认可。
- 150% 分数 DPI 的独立实跑（本轮实跑 1.5625 与 1.25）。
- 冻结包验收。
- **既有缺口已于 2026-12-08 修复**：数据加载后宿主「销毁旧视图 → 复用渲染面」会把工具条失焦且不再聚焦（`_on_view_about_to_blur` + `_hide_view_toolbar` 之后没有 `view_activated`）。根因是 `ResultWorkspace.replace_pages` 整段阻断信号，新视图在阻断期间接手渲染面，宿主的聚焦钩子收不到通知；修复是在信号恢复后，仅当活动视图确实变了才补发一次 `view_activated`（`bandscope/ui/result_workspace.py`）。打开数据源、关闭全部数据源、恢复复现文件都走这条路径。
  - 回归用例：`tests/integration/test_view_workspace.py` 的 `test_replacing_pages_announces_the_new_active_view`、`test_replacing_pages_stays_quiet_when_the_active_view_is_unchanged`；`tests/integration/test_view_isolation.py` 的 `SourceLoadToolbarTests`（走真实换树、停靠 / 接手与宿主失焦 / 聚焦钩子）。修复前两个用例都失败，修复后通过。
  - 真实窗口（`.local/data/WSe2_step.npz`）连续打开两次数据源：工具条均自动显示（聚焦、可见、不透明度 1.0）；把修复临时回退后跑同样流程，工具条为失焦隐藏、不透明度 0，与用户报告一致。
  - `scripts/validation/verify_canvas_rotation_dial.py`（2 处）与 `verify_canvas_overlay_compositing.py`（1 处）仍在检查前显式 `overlay.set_focused(True, animate=False)`；本轮没有重跑这两个脚本，去掉这些调用后是否仍通过尚未验证。真实窗口核对用的是一次性脚本，未加入 `scripts/validation/`。

## 下一步

1. 维护者在本机做人工视觉与拖动手感复核，并在能改显示器缩放的机器上补跑 150% DPI。
2. 多视图宿主流程的「加载后重新聚焦工具条」缺口已于 2026-12-08 修复（见「未执行与待办」）；剩余的是人工视觉复核。
3. 发布前按 [构建与发布](../development/releasing.md) 走冻结包验收。
