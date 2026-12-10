# 多视图网格：拖入建视图 / 关视图不删页 / 点选控制 / 拖动交换

状态：已实施，已随 v1.26.0 发布 GitHub 与 MatElab（2026-12-10）。

## 目标

右侧画布区引入「视图对象」：从左侧页面树或分组把页面拖到右侧即新增一个视图；右侧 × 只关闭该视图、不删除结果页；鼠标点到哪个视图，右侧控制面板、画布工具条与全部鼠标交互就控制哪个视图；多个视图可拖动交换位置。

## 已确认的决策

- 布局固定两行：1 个占满、2 个并排、3~4 个 2×2、5~6 个 3×2，行优先填充，最多 6 个。
- 同一页面不重复开视图：拖入已打开的页面改为聚焦已有视图。
- 第一期只有活动视图实时渲染（复用现有唯一渲染栈），非活动视图显示该页最近一次渲染的静态快照；全局原因后标「待刷新」，点开即重渲染。第二期再升级为每视图独立渲染器。
- 满 6 个再拖入：拒绝并提示「最多 6 个视图」。
- 树内单击仍是在活动视图里切换页面；只有拖到右侧才新增视图。
- Ctrl+W 改为关闭活动视图；删除页面仍走页面树（Delete / 右键）。

## 负责范围与改动文件

- 新增 ``bandscope/ui/view_mime.py``：拖放 MIME 常量（避免 page_tree 与 view_grid 互相导入成环）。
- 新增 ``bandscope/ui/view_grid.py``：视图网格（布局、标题条、拖入 / 交换、点选、空态、渲染栈几何）。
- 新增 ``bandscope/app/view_integration.py``：宿主胶水（快照抓取、失效标记、分组页切源、上限提示）。
- 改 ``bandscope/ui/result_workspace.py``：视图记录归工作区，视图↔页面绑定由工作区维护；``close_current_page`` 改为只关视图；来源树换入换出时关闭引用已消失页面的视图。
- 改 ``bandscope/ui/page_tree.py``：页面树与分组树的拖拽载荷带 ``PAGE_MIME``；外部投放一律忽略。
- 改 ``bandscope/app/refactored_app.py``：构造视图控制器；主题切换与去噪 / 数据源刷新时把非活动视图快照标待刷新。

## 与原计划的差异（实施时的机械调整）

- 页面树保留 ``InternalMove``，没有改成 ``DragDrop``：跨控件投放由目标控件决定，源视图的拖拽模式不影响把页面拖出去；保留原模式可让树内同级排序的指示与清理语义完全不变。分组树由 ``DropOnly`` 改为 ``DragDrop`` 并开启拖拽，否则分组页无法拖出。
- 关闭全部视图时保留 ``current_page_id``（计划已如此），因此宿主 60+ 处 ``current_spec()`` 读取点无需改造。

## 验证状态

- 2026-12-07 的真实窗口验收只查几何与属性、不看画面：截图里主页（3D）那一格已是「（无预览）」，57 项仍全部通过。画面内容检查与本次修复见文末「2026-12-08 修复」。
- 自动化新增：``tests/ui/test_view_grid.py``（20 项）、``tests/integration/test_view_workspace.py``（24 项）、``tests/integration/test_view_controller.py``（12 项）、``tests/ui/test_page_tree.py`` 新增 9 条（6 条拖出 + 3 条跟随体）；本次修复再增 12 项（见文末）。
- 自动化更新：``tests/integration/test_page_management.py`` 的两条 ×/``close_current_page`` 用例按新语义改成「只关视图」。
- 全量回归：``python -m unittest discover -s tests -t . -v`` —— 2915 项通过（2026-12-07，第二期完成后），日志见 ``.local/logs/view-grid-full-regression.txt``。第二期过程中回归抓出并修掉的问题：渲染面换父控件 / 分离会让 VTK 原生窗口失效（改为渲染面始终挂在网格下、只移动和隐藏）；工厂绕过测试对 ``QtInteractor`` 的替换（改为走主窗口模块的名字）；主题切换重复调用 ``update_theme``；过渡快照用 ``__dict__`` 读渲染面属性。
- 真实窗口：``scripts/validation/verify_view_grid.py``（默认 ``.local/data/WSe2_step.npz``，输出 ``.local/outputs/view-grid/``）—— 2026-12-07 为 57 项检查全部通过，含 8 张截图与 ``report.json``；2026-12-08 补画面内容检查后重跑为 60 项全部通过（新增 3 项见文末）：每个视图有自己的实时渲染面、切换活动视图时没有任何渲染面移动、非活动渲染面鼠标穿透、6 视图 2×3 网格与上限、空态恢复、昼夜主题对网格与所有渲染面生效、标题条真实拖拽交换。VTK 的 ``wglMakeCurrent`` 报错只出现在进程退出时（销毁全部渲染窗口），运行期没有。
- 未执行：页面树的真实鼠标拖拽手势（Qt 不响应合成的按下 + 移动，脚本改为直接调用 ``startDrag`` 验证「载荷 → 网格投放」链路，手势本身列入人工验收）、6 视图显存与帧率。

## 第二期：每个视图独立实时渲染（已实施）

第一期的单一实时画布是跳变的结构原因（画布换格瞬移、新页面渲染完成前还画着上一个页面）。第二期按下面落地：

- ``bandscope/app/view_surfaces.py``：一个视图一套渲染面（三维画布、二维画布、空白页、体渲染会话、方向标记、坐标提示、轴标题、悬浮工具条、切片定位器）。
- ``bandscope/app/view_surfaces_host.py``：主窗口侧的工厂、属性（``plotter`` / ``canvas_2d`` / ``ax_2d`` / ``left_display_stack`` 等读的是当前活动视图那一套）、切换、停靠与复用池、主题。
- 主窗口：``init_ui`` 不再只建一套画布；增强、路径切片、切片定位器的观察者按视图挂；底条控件随活动视图改接；主题落到每一套渲染面。
- 网格：每个格子承载自己的渲染面；只有活动视图接收鼠标，点非活动视图就是激活它。
- 控制器：视图新建 / 激活 / 关闭时创建、切换、回收渲染面；换源、换主题、换后端后把所有视图重渲染一遍。
- 关闭的视图的渲染面进复用池而不是销毁：Windows 上销毁 VTK 渲染窗口会报 ``wglMakeCurrent``。

## 后续调整（2026-12-07）

- **切换活动视图不再跳变**：根因是唯一的实时画布换格时是瞬移的，而且在新页面渲染完成之前它还画着上一个页面的画面；三维画布是原生窗口，盖在上面的普通控件挡不住它——前两版「遮罩 + 淡出」因此无效。现在 ``ViewGrid`` 在切换的同一拍就**收起实时画布**，两个格子都显示各自的快照；``ViewWorkspaceController`` 轮询宿主 ``_render_exact_ready``，渲染完成后才把画布放回新格并补一次渲染（最长保留 ``COVER_MAX_HOLD_S``，裸工作区由 ``PENDING_FALLBACK_MS`` 兜底）。
- **拖拽跟随体**：页面树、分组树与视图标题条发起拖拽时都带一个 65% 不透明度的复制体跟随光标（``view_mime.ghost_pixmap``）。
- **昼夜主题全局生效**：网格样式与标题条图标按新主题重画（``apply_theme``）；**非活动视图的预览图保留**（切主题不清空用户摆好的对照画面），只标「待刷新」。

## 2026-12-08 修复：拖入或点选后新视图空白

现象：把 3D 页面拖进右侧视图区域，新格子是空的；点选另一个视图、关闭后复用旧画布、视图全关掉再拖入，同样是空的。

根因有三层，都在真实窗口里复现（``scripts/diagnostics/probe_view_grid_blank.py``，输出 ``.local/outputs/view-grid-blank/``）：

1. **渲染落到了上一个视图的画布上**。``ResultWorkspace.activate_view`` 先 ``activate_page`` 再切渲染面，而页面激活会同步触发宿主刷新（``on_result_page_activated`` → ``global_refresh``）。修复前 7 次体渲染全部落在第一套画布上，新视图的帧缓冲是纯色。现在先切渲染面、再激活页面。
2. **新建视图绑定当前页时没有任何渲染**。宿主只在页面激活时刷新；视图全关掉后再拖入、拖入刚切源过来的分组页时页面不会重新激活，新渲染面是空的。现在 ``ViewWorkspaceController`` 在「活动视图换了而页面没有重新激活」时补一次 ``global_refresh``。
3. **新画布没有取景**。新建画布的相机停在 VTK 默认位置 (1,1,1)→原点，正好落在数据体包围盒内部，数据体整个在视野外（只剩色条和方向标）。现在 ``ViewSurfaces.pending_default_camera`` 在新建、停靠接手、复用池三种情况下置位，第一次三维渲染时按默认等轴视角重新取景。

验证：

- 自动化新增：``tests/integration/test_view_workspace.py`` 的 ``ViewSurfaceOrderTests``（4 项；旧实现下 3 项失败）、``tests/integration/test_view_controller.py`` 的 ``ControllerRenderTests``（4 项）、``tests/integration/test_view_surfaces_host.py``（4 项）。
- 验收脚本 ``scripts/validation/verify_view_grid.py`` 补 3 项画面内容检查（拖入后、点选后、空态恢复后，每个视图自己的帧缓冲 / 二维画布非空），2026-12-08 重跑 60 项全部通过。
- 真实窗口：诊断脚本在拖入、点选、关闭后复用、空态恢复、拖入无视图的分组页五条路径下各视图帧缓冲都有数据体；渲染日志里每次渲染的画布与当时活动视图一致（分组页那一次例外见下）。
- 全量回归：``python -m unittest discover -s tests -t . -v`` —— 2929 项通过（2026-12-08），日志见 ``.local/logs/view-grid-full-regression.txt``。
- 未执行：屏幕抓图（桌面被前置的 Blender 窗口挡住，没有把 BandScope 窗口提到前台）；``window.grab()`` 抓不到原生 VTK 窗口，画面证据取自各视图的帧缓冲存图。``refresh_all_views``（换源 / 换主题后的全量重渲染）只有自动化覆盖。

未改动、待确认：

- 拖入没有视图的分组页时，切源那一次页面激活的渲染仍会画在上一个视图的画布上（2026-12-08 渲染日志已确认：t=47.656 落在上一个视图的画布，t=47.75 才落到新视图）。新视图本身已由第 2 点补渲染；上一个视图被换成别的页面的问题没有改。
- 关闭最后一个视图时，``ViewGrid._surfaces`` 里会留下一个指向同一套渲染面的旧键，当前无害；渲染面被销毁后会变成悬空引用。**2026-12-09 已修**：见文末「2026-12-09 修复：渲染面归属」。

## 2026-12-08 后续：聚焦、隔离与结果页开新视图

第二期只把「渲染面」按视图拆开，交互层仍是宿主全局单例，由此留下的问题已在
[多视图聚焦、隔离与结果页开新视图](multi-view-focus-isolation.md) 中处理：

- 3D 交互盒框的叠加渲染器、盒框控件与 Z 标号改为按视图持有（旧实现里渲染器只在
  首次创建时挂进当时的渲染窗口，之后只换相机——切视图后旧视图的盒框会跟着新视图
  的相机转）。
- 2D 选框、局部增强框与轮廓、路径草稿同样按视图持有；失焦不清除。
- 第 2~6 个视图的工具条此前只接了重置视角 / 预设 / 切片 / 返回 3D / 专注五个信号，
  框选、EDC、切片积分、Z 旋转、坐标与翻转按钮没有任何反应；现在每套都接齐。
- 裁剪 / 裁空 / 导出三个按钮此前是宿主单例，每建一套工具条就被搬走一次；现在每套自建。
- 切视图时先落盘旧页状态再换渲染面（此前会把新视图工具条的状态写进旧页面）。
- 新建结果页不再重绑活动视图：优先开新视图并移焦，满 6 个时只登记页面并提示。

## 2026-12-08 调整：删除「待刷新」失效标记与徽标

按维护者要求移除整套失效标记；静态预览图与「（无预览）」提示保留：

- ``bandscope/ui/view_grid.py``：删掉 ``STALE_BADGE``、``ViewGridEntry.stale``、``ViewCellHeader.badge`` / ``set_stale``、``ViewGrid._stale``；``set_snapshot`` 不再带 ``stale`` 参数。
- ``bandscope/ui/result_workspace.py``：视图记录不再有 ``stale``，``mark_all_view_snapshots_stale`` 删除；切主题只重画网格样式与图标，预览图原样保留。
- ``bandscope/app/view_integration.py``：``capture_snapshot`` 抓不到就留空快照，不再标记；``mark_snapshots_stale`` 删除。
- ``bandscope/app/refactored_app.py``：``_mark_view_snapshots_stale`` 与 ``request_refresh`` 里的去噪 / 数据源分支删除。

上文第 13、25、56 行提到的「待刷新」是第一期设计，现已不成立。换源后的全量重渲染（``refresh_all_views``）不变。

验证：``tests.ui.test_view_grid``、``tests.integration.test_view_workspace``、``tests.integration.test_view_controller``、``tests.integration.test_view_isolation``、``tests.integration.test_view_surfaces_host`` 共 83 项通过（含新增的「标题条没有徽标、模块不再导出 ``STALE_BADGE``」断言）。全量回归分段执行：3032 项中 4 项失败，分别在 ``tests.integration.test_blender_recipe_roundtrip``（1）、``tests.integration.test_source_workspaces``（2）、``tests.integration.test_erase_regions``（1），断言内容是显示色阶、旋转角与裁剪发布，均不在本改动范围；单进程全量在 15:47 曾被 VTK 取不到像素格式的原生崩溃打断（该模块单独复跑同样崩溃，当时 BandScope 主程序正在运行），改为按目录与逐模块分段后全部跑完、未再崩溃。日志见 ``.local/logs/remove-stale-badge-chunked.txt``。未执行：真实窗口的视觉复核。

## 下一步

1. 维护者人工复核：页面树真实拖拽手势、6 视图显存与帧率。
2. 聚焦与隔离的人工复核见上一条链接的主记录。

## 2026-12-09 修复：渲染面归属（旧键导致活动渲染面被隐藏）

现象：加载数据后活动视图的渲染面被隐藏（右侧画布空白）。离屏环境下复核：1 个视图时
``ViewGrid._surfaces`` 里有 2 个键、活动渲染面 ``isHidden()`` 为真。

根因：关闭最后一个视图时宿主把渲染面停靠在自己这边（``registry[None]``），没有通知网格；
网格里留着指向同一套渲染面的旧键。下一个视图接手后旧键还在，放大模式新增的
``_hide_cells_outside`` 按键隐藏时，把活动视图那一套也藏了。

改动：

- ``bandscope/ui/view_grid.py`` ``attach_surface()``：一套渲染面只归一个视图——挂接时去掉指向
  同一控件的其它键，并把它从停靠列表里摘掉。
- ``bandscope/app/view_surfaces_host.py`` ``_destroy_view_surfaces()``：最后一个视图关闭时也通知
  网格停靠（``park_surface``），与其它分支一致。

验证（合成数据、Qt 离屏）：新增 ``tests/ui/test_view_grid.py`` 的 ``ViewSurfaceOwnershipTests``
（同一控件换主后只剩一个键且不被隐藏、停靠列表清空）与 ``tests/integration/test_view_surface_keys.py``
（加载数据后、关掉最后一个视图再打开后，都是每个视图一个键且活动渲染面可见），修复前均失败。
``tests.ui.test_view_grid`` 64 项、缩略图与视图相关 10 个模块 171 项通过（``.local/logs/view-surface-ownership.txt``）。
逐模块全量回归：213 个模块、3133 项全部通过（``.local/logs/ownership-modules.txt``；前 67 个模块在 00:59 跑完，
其余因机器休眠在 10:38 续跑）。

未执行：真实窗口验收（``scripts/validation/verify_view_grid.py``）。
