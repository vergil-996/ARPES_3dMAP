# 方向 A · 数据源与页面状态恢复

在同一次运行中，从样品甲切到乙再回来，应回到甲离开时的活动页，找回各页的参数和框选，即便旧视图已回收。首轮要求选区能脱离 Qt 窗口按页读写，界面切页、切源后也能显示和编辑同一份数据。两项完成条件已实施并通过自动化验收（2026-12-11）；真实窗口验收未执行。[解耦总计划](decoupling-roadmap.md)

## 恢复范围与现有实现

| 恢复对象 | 现有归属与本轮判据 |
| --- | --- |
| 数据源的活动页 | `_store_active_session()` 提交活动页参数，把本源的页面和当前页记入 `SourceSession.state["workspace"]`。切回时比对离开前的 `page_id`。[多数据源专项](multi-data-source-workspaces.md) · [切源事务](../../bandscope/app/source_workspace.py) · [工作区](../../bandscope/ui/result_workspace.py) |
| 页面参数 | 主窗口从 `AnalysisPageSpec.params["control_state"]` 恢复该页的控件参数。用各页不同的色阶比对页面记录及当前控件读数，复用已有的时间帧、相机等回归。[参数保存与恢复](../../bandscope/app/refactored_app.py) · [切源测试](../../tests/integration/test_source_workspaces.py) |
| 页面的框选 | Qt 控制器 `SelectionBoxController` 目前按 `page_id` 持有框选条目和活动编号。本轮将这两类数据移交给可独立读写的对象，比对整页编号、名称、几何范围及当前活动框。[框选控制器](../../bandscope/ui/selection_box_controls.py) |

首轮恢复到页面这一层。跨源切换时，普通来源页的视图按网格规则回收，工具模式和浮窗随存活的 `ViewInteraction` 管理。连续裁剪或置空后的焦点和首帧由方向 B 牵头。v1.26.1 已发布裁剪与框选解耦，连续裁剪聚焦、单个裁剪草稿、框选编号和改名已有专项验收。人工视觉复核等余项继续由该专项跟进。方向 C 可继续使用现有的按页选区读取入口。[多视图网格约定](multi-view-grid.md) · [多视图隔离专项](multi-view-focus-isolation.md) · [裁剪与框选专项](crop-and-selection-decoupling.md)

## 选区归属与接入

**按页读写。** 读入 `page_id`，返回该页的框选条目及活动编号。每条包含页内编号、自定义名称和现有 `CropSelection` 几何。新增框选时指定页面和几何，编辑、选中或删除已有框时再指定页内编号。这样即便两页都有 `Z2`，调用方也可以直接编辑其中一页。空页读出空集合和空活动编号。[选区几何](../../bandscope/core/crop_model.py)

**建议的实现。** 在 `bandscope/core/` 提供纯数据对象。同一主窗口中打开的各数据源共用一个实例，以全局唯一的 `page_id` 保存条目和活动编号。`SelectionBoxController` 绑定这份数据，处理上下文、浮窗和信号，对调用方保留 `entries_for_page()`、`selections_for_page()` 等现有入口。[页面归属](../../bandscope/core/source_session.py) · [框选绑定](../../bandscope/app/crop_integration.py) · [EDC 读取入口](../../bandscope/app/edc_integration.py)

**生命周期。** 切页、切源、关闭视图时保留已存在页面的框选。删页或关闭所属源时，沿用 `_forget_page_resources(page_id)` 清理对应页面。临时框选独立于 `AnalysisPageSpec.params` 和复现文件存放，避免导出页面或深拷贝分组副本时带走草稿。新页 ID 从空框选开始，已生成的分析结果仍使用创建时冻结的范围。[页面清理](../../bandscope/app/source_workspace.py) · [页面复制](../../bandscope/ui/result_workspace.py) · [复现导出](../../bandscope/app/view_recipe_integration.py)

**共享文件。** 方向 A 负责页级数据对象、核心测试和切源往返测试。`selection_box_controls.py` 接入选区数据对象，`crop_integration.py` 复用 v1.26.1 的双控制器绑定入口。若需调整主窗口构造处或切源清理入口，由集成任务协调 `refactored_app.py` 和 `source_workspace.py`。[模块地图](../architecture/repository-map.md) · [裁剪与框选专项](crop-and-selection-decoupling.md)

## 独立验收

### 一、选区可以脱离 Qt 窗口按页读写

在 `tests/core/` 单独构造页级数据对象和选区几何，无需创建 `QApplication`、控制器或渲染面。给两页各建 `Z1`、`Z2`，让同号框的名称和范围不同，分别选中 `Z2` 和 `Z1`。按页改名、替换范围后，比对两页全部条目及各自的活动编号。删除一页的状态后，该页读回为空，另一页的值完整保留。页内编号分配和活动框删除后的选择规则沿用现有框选用例。[框选控制器测试](../../tests/ui/test_selection_box_controls.py)

### 二、工作区恢复页面，并与独立读写使用同一份选区

现有测试分别断言了跨源返回后的色阶、单个控制器内的活动框恢复，以及载入复现文件后按旧页 ID 仍能查到原框。本轮要补的是实际切页和切源连续发生后，页面记录与当前界面绑定同时正确。[切源测试](../../tests/integration/test_source_workspaces.py) · [框选测试](../../tests/ui/test_selection_box_controls.py) · [复现恢复测试](../../tests/integration/test_view_recipe_roundtrip.py)

1. 用两个合成数据源。选甲的原始页、甲的一个支持框选的派生页和乙的原始页。三页分别设不同色阶，各建 `Z1`、`Z2`，同号框的名称和范围各异。甲原始页选中 `Z1`，甲派生页再建 `Z3` 后选回 `Z2`。记录各页预期值，往返期间保持各页自己的轴和方向。[合成数据与测试窗口](../../tests/support/view_recipe.py)
2. 走工作区 `activate_page()` 从甲派生页切到甲原始页再回来。走 `activate_source()` 切到乙，给乙的 `Z2` 改名后切回甲。断言活动页 ID 等于甲派生页 ID，比对色阶、全部框选和活动项 `Z2`。
3. 用框选工具给甲派生页的活动框改名，立即按页 ID 读取，核对只有该页的 `Z2` 改名。保持甲派生页活动，通过数据对象修改乙页 `Z2` 的范围，核对甲派生页的活动框和控件读数。
4. 切到甲原始页和乙页。甲原始页仍选中 `Z1`，乙页界面显示第 2 步写的名称和第 3 步写的范围。回到甲派生页时，色阶、框选和活动编号均符合预期。最后关闭后台源乙，按页读取确认仅乙的选区被清理。

## 实施顺序与验收命令

先在已有切源测试中固定两源三页的往返场景，取得当前行为的基线。再用纯数据用例实现选区读写，将现有控制器接到同一份状态。最后补上界面与数据对象的双向断言，复核实际删页、关源后的清理。[切源测试](../../tests/integration/test_source_workspaces.py) · [删页测试](../../tests/integration/test_page_management.py)

实施后从仓库根目录执行以下命令。第一条按拟新增的核心测试模块 `tests/core/test_page_selections.py` 命名。前两条分别验收上述两个条件，第三条回归相邻接口，第四条用于集成前的全量回归。[开发与测试](../development/testing.md)

```powershell
python -m unittest tests.core.test_page_selections -v
python -m unittest tests.integration.test_source_workspaces tests.ui.test_selection_box_controls -v
python -m unittest tests.integration.test_page_management tests.integration.test_view_isolation tests.integration.test_view_recipe_roundtrip tests.integration.test_edc_integration -v
python -m unittest discover -s tests -t . -v
```

**实施与验收（2026-12-11）。** 页级数据对象落在 `bandscope/core/page_selections.py`（`PageSelections` 与 `SelectionBoxEntry`，不导入 Qt）；`SelectionBoxController` 绑定这份数据，对调用方保留 `entries_for_page()`、`selections_for_page()`、`remove_page()` 等入口。主窗口构造处与切源清理入口没有改动，删页和关源仍走 `_forget_page_resources(page_id)`；关闭视图只收起工具，不清选区。新增 `tests/core/test_page_selections.py` 12 项与 `tests/integration/test_source_workspaces.py` 的两源三页往返 1 项。验收命令一 12 项、命令二 42 项、命令三 108 项、全量回归 3385 项全部通过。

未执行：真实窗口与人工视觉验收。已知边界：通过数据对象改写**当前活动页**的条目时，控制器缓存的活动框与浮窗不会即时刷新，要等下一次控制器操作才同步（本轮只验收后台页的改写）。
