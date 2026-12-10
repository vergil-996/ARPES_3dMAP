# 多视图聚焦、隔离与结果页开新视图

状态：已实施（2026-12-08），已随 v1.26.0 发布 GitHub 与 MatElab（2026-12-10）。

## 目标

多视图网格（最多 6 个，每视图一套独立渲染面）的聚焦逻辑与状态隔离补齐，并让「新建结果页」不再覆盖原视图。

## 已确认的决策

- 交互对象按视图持有：新增 `ViewInteraction`（挂在 `ViewSurfaces` 上），宿主属性通过 `INTERACTION_ATTRS` / `OVERLAY_BUTTON_ATTRS` 读「当前活动视图那一份」；没有渲染面时退回实例覆盖值，裸替身与既有测试不受影响。
- 聚焦切换时序固定为「失焦捕获 → 切换渲染面 → 激活页面 → 聚焦恢复」；失焦时只记住旧视图工具条的开关与角度（不额外落盘），由页面激活那一次持久化使用，避免把新视图工具条的状态写进旧页面。
- 页面级状态（选区草稿、增强区域、路径节点、相机、色阶、区间、旋转角）仍按页面保存。
- 聚焦标记：顶部栏状态指示灯 + 整格强调色描边。
- 浮层（Z 旋钮面板、裁剪范围窗、框选次级栏）失焦收起并记住，聚焦时自动重开。
- 新建结果页开新视图并移焦；满 6 个视图时仍生成页面但不打开视图，并给出达到上限的报错提示与建议。
- 工具条位置只在会话内按视图记忆，不写 QSettings。
- 「拖入标签页」占位文案沿用用户原文。

## 负责范围与改动文件

- `bandscope/app/view_surfaces.py`：`ViewInteraction`、`ViewFocusRing`、`ViewSurfaces.interaction / focus_ring / set_focused`。
- `bandscope/app/view_surfaces_host.py`：交互属性与工具条按钮属性、每套工具条自建按钮与信号接线、焦点环、复用池 / 停靠接手时的 `interaction.reset()`。
- `bandscope/app/refactored_app.py`：按视图读写盒框 / 标号 / 旋转预览角、`_bind_overlay_signals`、`_on_view_about_to_blur`、`_on_view_focused`、`_publish_result_page`、结果页调用点。
- `bandscope/app/crop_integration.py`、`enhancement_integration.py`、`path_slice_integration.py`、`edc_integration.py`：按视图读写交互对象、结果页改走 `add_result_page`。
- `bandscope/app/view_integration.py`：失焦 / 聚焦钩子接线、上限提示文案、批量重渲染的 bulk 模式。
- `bandscope/ui/canvas_overlay.py`：每套自建按钮、可拖动且夹紧在所属视图内、只在聚焦视图显示并淡入淡出、位置与状态记忆。
- `bandscope/ui/view_grid.py`：点击任意位置聚焦、空缺位占位框、标题条状态灯。
- `bandscope/ui/result_workspace.py`：`add_result_page`、`view_deactivating` 信号。

## 与原计划的差异（实施时的机械调整）

- 宿主上仍有少量 `self.__dict__.get(...)` 读按钮 / 交互字段的旧写法，全部改成属性读取（`getattr`）；`_crop_box_overlay_renderer()` 额外校验渲染器是否在当前渲染窗口上，不在就重建。
- 结果页发布统一走宿主 `_publish_result_page()`：真实工作区用 `add_result_page`，假工作区（测试替身）退回 `add_page`。
- 关闭视图 / 删页 / 换源丢视图时，先发 `view_deactivating` 再回收渲染面，保证旧页状态按旧视图落盘。
- 局部增强的「是否已初始化」判断改用 `_enhancement_initialized` 标志（主窗口上这些字段是属性，不能再用 `in __dict__`）。
- 失焦**不**落盘旧页状态（计划原文是在失焦钩子里 `_persist_active_page_state()`）：实测换数据源时会把控件状态写进错误的页面（3 项回归失败）。改为记住旧视图工具条状态，并限定只在页面激活那一次持久化时使用。
- 工具条状态恢复只回写视图模式按钮（裁剪 / 裁空 / 框选 / 旋转）：坐标、翻转、预设、重置由页面状态决定，专注画布是全局开关，可用性由宿主按当前页重算。
- 测试辅助 `tests/support/view_recipe.py::control_window()` 把画布替身固定在窗口上：结果页开新视图会在构造期之后新建渲染面，补丁只覆盖构造期不够。
- 验收脚本修了两处多视图改造前遗留的 `ResultWorkspace.close_button` 引用，看门狗从 240 秒放宽到 900 秒；新增步骤的检查等工具条淡入淡出落定后再断言。

## 2026-12-08 修订：占位框与聚焦描边等大

维护者复核反馈：「拖入标签页」外侧的虚线框原先取整格矩形，向上顶满标题条那一截。

- `bandscope/ui/view_grid.py`：新增 `cell_body_rect()`（整格去掉 30px 标题条 = 单元格画面区），视图画面区与空缺位占位框共用它；占位框虚线改为 1px 画笔内缩半个笔宽，外沿贴齐画面区边界，与聚焦描边外轮廓同大、同圆角。
- 高亮命中区随之只覆盖虚线框本身（原先含标题条那一截）；在这一截上松手仍会新建视图。
- `tests/ui/test_view_grid.py` 新增 2 项：占位框矩形等于画面区矩形、虚线外沿贴边（最外一排为完全不透明像素）。
- 已跑：占位框 9 项、视图网格与相关集成 118 项通过；离屏渲染核对占位框与同排聚焦描边上下边对齐。未执行：真实窗口人工视觉复核。

## 验证状态

自动化（合成数据，不依赖 `.local/data/`）：

- 新增 `tests/integration/test_view_isolation.py`：交互属性按视图读写、两视图各有自己的盒框叠加渲染器、复用池接手时清空、失焦记住 / 聚焦恢复（含旧工具条状态只在页面激活时生效）、结果页开新视图与满 6 个视图的行为、失焦信号先于渲染面切换。
- `tests/ui/test_canvas_overlay.py` 扩到 31 项：每套自建按钮、拖动与夹紧（含父控件缩放后重新夹紧）、双击复位、聚焦显隐（含动画落定）、状态存取。
- `tests/ui/test_view_grid.py` 扩到 35 项：占位框（3 / 5 视图各 1 个、1 / 2 / 4 / 6 为 0、文字、投放、高亮）、点击非活动视图任意位置聚焦（按下 / 右键 / 双击 / 滚轮）、活动视图与标题条 / × 不被拦截、状态灯。
- 全量回归 `python -m unittest discover -s tests -t .`：3048 项通过（2026-12-08，日志 `.local/logs/focus-isolation-final.txt`）。

真实窗口：`scripts/validation/verify_view_grid.py`（默认 `.local/data/WSe2_step.npz`，输出 `.local/outputs/view-grid/`）——2026-12-08 在本机真实窗口上重跑，原有步骤与新增的聚焦 / 隔离检查**全部通过**（脚本输出 `[RESULT] 全部通过`，日志 `.local/logs/verify-view-grid-final.log`，报告 `.local/outputs/view-grid/report.json`）。新增检查覆盖：状态灯与整格描边只在聚焦格、工具条只在聚焦视图且夹紧在所属视图内、点击非活动视图任意位置即聚焦、3 视图空缺位占位框、三维盒框叠加渲染器属于该视图自己的渲染窗口且切走再回来不变、新建结果页开新视图并移焦、满 6 个视图时只登记页面并给出上限提示与建议。进程退出时的 `wglMakeCurrent` 报错出现在销毁全部渲染窗口阶段，运行期没有。

未执行：维护者人工视觉复核（状态灯与整格描边观感、工具条拖动手感、淡入淡出叠在原生 VTK 窗口上的观感）；6 视图显存与帧率。

## 下一步

1. 维护者人工复核：聚焦标记观感、工具条拖动手感、失焦淡出、占位框。
2. 发布前全量回归与冻结包验收。