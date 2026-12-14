# 阶段 4 交付记录：曲线组、二维图与三维四维结果

2026 年 12 月 14 日 · 已实施（源码环境）· 冻结包未验证，真实实验数据未使用 · [插件制作模式分阶段实施计划](agent-plugin-creation.md) · [阶段 3 交付记录](agent-plugin-creation-stage3.md)

## 结论

- **4A**：算法一次运行可以返回单条曲线、一组曲线和一张二维图。每项声明坐标、单位、物理量、缺失点和来源；宿主登记成结果页，可预览；曲线组用 `export_1d` 导出，二维图用新工具 `export_map` 导出。
- **4B**：体积算法在受限进程里按声明的轴分块执行，宿主逐块核对坐标与形状后装配；启动前估算资源；作为后台任务运行，可查询进度、可停止；结果先写临时文件、读回核对、不覆盖地提交，再自动打开成独立数据源。
- 冻结包未验证，执行保持关闭；没有使用真实实验数据。

## 4A　曲线组与二维图

1. **执行器**（`bandscope/app/agent_worker.py`）：声明的每个输出各自校验。`curve_1d` 是坐标加数值；`curves_1d` 是一条共享坐标加每条曲线一行，标签在声明里给出，行数必须与标签数一致；`map_2d` 是两个坐标加二维数值。坐标必须有限且严格单调（降序可以），数值里的 NaN 是声明过的缺失点。结果文件里的成员按输出位置命名，宿主把错误里的成员名还原成「输出 + 字段」。
2. **宿主页面**（`bandscope/app/plugin_result_pages.py`、`refactored_app.py`）：新增 `add_plugin_curves_page` 与 `add_plugin_map_page`，行为与单曲线结果页一致（唯一标题、挂来源页、不切页、非活动数据源回原工作区）。页面数据只来自快照，不重算。
3. **导出**：`plugin_curves` 纳入一维导出，`data/csv` 是「x 列 + 每条曲线一列」的通用多曲线文件，不走只适用于多选区 EDC 的共享能量轴路径；`figure/pdf` 是带全部曲线与标签的出版图。`plugin_map` 由新工具 `export_map` 导出：`data/csv` 是网格（首行 y 坐标、首列 x 坐标），`figure/pdf` 带坐标轴和色条。
4. **流程**：算法一步可以产生多页，回执里带 `pages`（输出名 → 页面编号）；后续步骤用 `$步骤.pages.<输出名>` 引用。流程结果列出全部新页。
5. **Agent 预览**：`observe_plot` 与 `describe_page` 对两类页面可用。

## 4B　三维与四维结果

1. **授权体积**（`bandscope/app/volume_source.py`）：`authorized_volume` 按数据源自己的轴角色给出完整数组、真实坐标、单位与标签。维度等长、文件轴顺序被交换时按角色判断；降序坐标原样保留；`ranges` 是每个角色的闭区间索引。只读，不切换数据源、页面或视图。
2. **分块执行**（`bandscope/app/agent_volume.py`）：算法声明可分块的轴和每条轴需要的邻域。宿主按输入预算（默认 8 MiB）规划分块，每块带着邻域交给受限进程；算法用 `core`（全局核心范围）和 `origin`（块起点）取核心区作答；宿主核对形状与坐标逐点一致后才放进结果。坐标或形状对不上即拒绝，不拼接、不补齐、不抽样。
3. **资源估算**：启动前估算输入、临时空间、输出、重开后的常驻内存和磁盘余量。超过上限（输入 2 GiB、输出 1 GiB、余量 256 MiB）时以 `resource_limit` 拒绝，并给出应缩小到的采样点数。
4. **后台任务**：新工具 `run_volume_action` 确认后立即返回任务编号；`task_status` 查询状态、进度和结果，`task_stop` 停止。停止会终止正在跑的受限进程；提交之前停止则不留文件、不登记数据源。结果里记录分块数、耗时、单块峰值内存和临时磁盘用量。
5. **另存与打开**（`bandscope/app/volume_results.py`）：先在目标目录写临时 NPZ 并落盘，读回逐项比对（形状、轴角色、坐标、单位、NaN 位置、元数据），再以不覆盖的方式提交（硬链接，失败时独占创建再复制）。文件里记录轴角色与顺序、坐标、单位、量名及其单位、插件标识/版本/参数、来源数据源、所用扫描点；缺失点保留 NaN 并写出有效掩膜。提交后经宿主加载入口打开成独立数据源，并核对数值、坐标、单位、扫描顺序、切片与来源标识。提交成功但打开失败时保留文件，`reopen` 只重试打开。
6. **线程边界**：分块执行与写文件在工作线程；打开数据源这一步通过桥接对象回到界面线程执行。

## 已验证

- 4A：`tests/integration/test_agent_worker.py` 15 项（含端到端：一次运行返回曲线组与二维图，流程按名字引用两页并导出两个 CSV，数值与输入逐点一致）；`tests/integration/test_plugin_results.py` 8 项；`tests/ui/test_plugin_result_pages.py` 4 项；`tests/ui/test_agent_flow_dialog.py` 13 项；`tests/integration/test_agent_flows.py` 9 项；`tests/ui/test_personal_panel.py` 12 项。
- 4B：`tests/integration/test_agent_volume.py` 7 项（分块装配、坐标与形状不符被拒、邻域、停止与回收、资源估算、整批与分块一致、四维结果与参考帧）；`tests/integration/test_agent_volume_action.py` 4 项（后台任务、另存并打开、帧与参考帧、拒绝与停止）；`tests/integration/test_volume_source.py` 10 项；`tests/integration/test_volume_results.py` 13 项。
- 全量回归按目录分段执行（阶段 4 至 6 的最终状态）：11 个目录共 3937 项全部通过。分目录计数：agent 147、core 273、exporting 401、extensions 548、integration 1134、plugins 185、processing 166、release 13、rendering 213、ui 771、updates 86。日志在 `.local/logs/agent-plugin-creation-stage3/full-final/`。上一轮（阶段 4A/4B 状态）integration 有 4 项失败：3 项是新增工具引起的工具清单断言，修正后通过；1 项是插件管理入口的真实窗口子进程访问违例，单独重跑通过，最终一轮没有再出现。

## 未验证与限制

### 4A

- 曲线组 CSV 的表头用 UTF-8 写中文标签，没有 BOM；用 Excel 直接打开可能显示乱码，数值读取不受影响。
- 二维结果用独立的 `plugin_map` 视图，不进二维切片管线（没有裁剪、切片定位等交互）。
- 曲线组的出版图由新模块渲染，不走既有的一维出版渲染器（后者会给第一条曲线加「基准」前缀）。
- 原生窗口下的观感（深浅主题、窄窗、色条与图例排版）未验证；界面上的 `.mat`/`.npz` 导出没有逐项读回比对。

### 4B

- 计划里的「带扫描轴的三维数组」这一验收样例没有覆盖：加载器无法表达「三维且含扫描轴、缺 E」的数据，另存后必然与重开不一致。体积结果的轴角色因此限定为 X、Y、E 或 X、Y、E、T。
- 打开新数据源会把新源设为当前数据源（宿主的加载入口如此）；原数据源和它的页面、分析不变。
- 写文件时的任何 OSError 都映射为 `disk_full`，权限错误也包括在内。
- 真实磁盘写满、无硬链接文件系统的回退路径、大体积输入都没有实测；资源上限是设定值，不是实测值。
- 体积动作只有工具入口，没有界面面板；流程步骤不能直接绑定体积算法。
- 提交成功之后、任务被停止之前的极短窗口里，文件和新数据源会保留下来；那是完整产物，不是半成品。
- 冻结包未构建、未运行；真实实验数据未使用。

## 复现

```powershell
.\.venv\Scripts\python.exe -m unittest tests.integration.test_agent_worker tests.integration.test_plugin_results tests.ui.test_plugin_result_pages -v
.\.venv\Scripts\python.exe -m unittest tests.integration.test_agent_volume tests.integration.test_agent_volume_action tests.integration.test_volume_source tests.integration.test_volume_results -v
```
