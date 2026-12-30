# 总指挥抽查记录

2026-12-26，基于 `7bcb6527`。以下各项用仓库虚拟环境、独立临时目录、合成数据及离屏 Qt 完成。每次由外层进程等待子进程退出后清理，只保留输出日志。日志名相对于本机 `.local/outputs/`，下文给出复核步骤，无须依赖日志。未执行真实桌面操作、远程模型调用、冻结包或真实客户端联调。实测对象分为服务、工具运行时与数值函数，不能跨层外推。

## 1. 结果页的导出范围会改变数据对象

**服务实测**。复用 [Phase5ExportTests](../../../tests/builtin/test_export_phase5.py#L93) 的启动和合成数据方法。先以 `base_curve` 新建无源 `builtin:generic_curve`，横坐标 0、1、2，强度 33、22、11，不开视图。再加载形状 (4,3,5,4) 的源并用 `make_home`、`make_edc_page` 建五点 EDC。对两页依次读 `capture_page_snapshot`，以各自 ID 调用 `export_page(id, "npz", path)` 并重开文件查 `intensity`。

| 页 | 页快照和省略 scope 时的 NPZ | 显式 displayed_current 或 page_raw | source_raw 对照 |
|---|---|---|---|
| 无源曲线 | (3,)，文件值 33、22、11 | 两次均成功，(4,3,5)，首值 1、1.1、1.2 | 拒绝，页不支持 |
| 有源 EDC | (5,)，文件值 1 至 5 | 两次均成功，(4,3,5)，同上 | 拒绝，快照维度不支持 |

[范围分派](../../../bandscope/builtin/export/service.py#L781) 在显式范围时走[数据服务优先的路径](../../../bandscope/builtin/export/service.py#L299)。[数据源选择](../../../bandscope/builtin/data/service.py#L1800) 在无源页可回落至活动源。成功回执不足以证明交付正确，必须重开核验类型、形状、源、轴与数值。此处未证明所有外部导出器或全部界面都触发。建议扩展到双源切焦及外部格式，保留合法的全源请求。日志 `bs-explore-export2-eltduw06.log`。

## 2. 测量的数值、选取范围与回执不总是一致

复用 [AgentEvidenceAndReviewTests 的运行时与快照](../../../tests/builtin/test_agent_evidence_and_review.py#L90)，调用实际 `execute_tool`，工作区和数据服务为测试替身。各项都具有同输入的对照组。

| 核查 | 复核步骤 | 实测与反例 | 最小验收 |
|---|---|---|---|
| 分组峰值 | 3³ 全 1，中心值改为 1000，布尔 mask 仅中心为假。用 `measure(operation="peaks",axis="E",roi_axes=["X","Y"],boxes=[[0,2,0,2]],grouped=True)` | 回执有效数 26，首峰 **1002**。去框或取消分组，最大值均为 **3**。[分组重选](../../../bandscope/builtin/agent/operations.py#L1039) 与[有效样本](../../../bandscope/builtin/agent/operations.py#L1238) 两处分叉 | 每个分组与全局有效掩膜取交集。排除点既不能贡献峰值，也不能成为峰位 |
| 逐帧裁空 | 3³×2 全 1，轴来自 `_make_3d_snap`，温度轴 2、40 K。页参数 `crop_regions` 放 3D 选区，X、Y、E 范围分别为 [−1,0]、[−2,0]、[−0.5,0]。比对 `apply_crop_regions` 与 `measure(operation="scan")` | 无裁剪均 27，保留框内均 8。改 `operation="erase"`，参考每帧 **19**，返回 **27、27** 且 `cropped=True`。[裁空](../../../bandscope/core/crop_model.py#L584) 改数据，[扫描重放](../../../bandscope/builtin/agent/operations.py#L1719) 只提取矩形边界 | 无操作、保留、裁空分别得 27、8、19。空间掩膜应与每帧质量掩膜相交，不能用首帧有限值替代全部帧 |
| 看图与量层 | 用[现有图像夹具](../../../tests/builtin/test_agent_evidence_and_review.py#L394) 的 10×10×6 体，观察 xy 第 2 层。带同图 ID、panel 1、region [0.4,0.4,0.6,0.6] 做 E 轴 peaks，分别传不同 `layers` | [1,3] **误报 aligned**，尽管未选第 2 层。[2]、[1,2,3] 也报 aligned，[4,5] 正确报 mismatch。[区间比较](../../../bandscope/builtin/agent/operations.py#L831) 丢失[离散选层](../../../bandscope/builtin/agent/operations.py#L1222)信息 | 用真实层集合判断对齐，另测整层均无效。区分层覆盖与有效强度证据 |

日志依次为 `bs-explore-mask2-bhny527t.log`（仅据其分组对照）、`bs-explore-mask3-t5id6i3w.log`、`bs-explore-layers-8oo4vkqw.log`。普通连续范围、未分组和简单矩形保留框通过这些对照，不宜推断整个测量工具不可用。

## 3. 画布与数据服务的轴顺序

用 [SnapshotCaptureTests](../../../tests/builtin/test_data_compute.py#L306) 的 (4,3,5,3) 合成源，固定帧 0、E 索引 1。按 [integral_demo 的回退参数](../../../plugins/integral_demo/entry.py#L325) 将 `capture_view_data` 返回的数组及两根轴传给 [run_integral](../../../plugins/integral_demo/analysis.py#L98)，沿 x 积分。对照按快照的 X 轴求和以及转置后再传给该函数。

- X、Y 各取索引 0–2。按轴应得 [39,50.25,61.5]，原样传递得到 [16.5,50.25,84]，转置后与参考相同。
- X 改为 0–3，Y 保持。原样传递报结果长度 4 与坐标长度 3 不同，转置后得到 [74.5,89.5,104.5]。
- [数据服务](../../../bandscope/builtin/data/service.py#L2204) 维序为 X、Y，示例接受图像行列顺序。这里只验证了实际服务与函数的组合，未模拟从界面触发回退，也不能把所有二维页一律转置。验收须用非对称方阵和矩形，分别走画布与数据回退，核对维名、方向、单位及掩膜。日志 `bs-explore-axis-bta4fa5a.log`。

### 追查 B 组的三维射线疑点

复用 [Service3DDelegationTests](../../../tests/builtin/test_canvas_3d_geometry.py#L354) 的非原生 9×7×5 线性场，中心射线 (400,300) 取 5 点。只有显示模型，不提供原始体服务。依次请求 `displayed_current`、`page_raw` 和 `source_raw`，三次都成功，回执标签互异，中点均为 4。只把显示模型加 100 并通知更新，三次均变为 104，五个样点全部同幅移动。日志 `bs-explore-ray-syf1idnb.log`。

[剖面类型](../../../bandscope/contracts/canvas.py#L120) 描述的是当前显示体，[服务实现](../../../bandscope/builtin/canvas/service.py#L3396) 将请求范围写入回执，却不按范围选择数据。实测确认调用者无法仅凭标签证明取过原始体。这个实验没有用真实原始体做对照，不足以认定原生显示路径的数值误差。建议明确只支持显示体时拒绝其他请求，如要支持多种范围则用同一射线、原始与变换后两体逐点核验。

## 4. 官方工具栏如何对待第三方控制器

按 [画布测试](../../../tests/builtin/test_canvas_curve_zoom.py#L292) 的 HarnessKernel 激活实际 CanvasPlugin。用 FakePageProvider 挂 3 个 `custom_widget`，通过槽位工厂创建官方倍率和复位控件，逐个聚焦。测试控制器仅记录状态，不依赖官方曲线控制器。

| 控制器 | 两按钮 | 输入 4 和 0.5 | 复位 / 卸载 |
|---|---|---|---|
| 只有 PageViewController 必需方法 | 禁用 | 无操作 | dispose 一次 |
| 增加 `curve_zoom_snapshot`，返回 available 为真和 requested=[1,1] | 均启用 | 回显均为 1.00，无写入 | 无变化，dispose 一次 |
| 加 `set_curve_zoom_ratio`、`reset_curve_zoom`、`set_curve_zoom_listener`，更新状态并回调 | 均启用 | 收到 [1,4] 和 [2,1]，回显 4.00、0.50 | 收到复位，卸载时监听清空，dispose 一次 |

[宿主探测](../../../bandscope/builtin/canvas/service.py#L561) 与[按钮启用条件](../../../bandscope/builtin/canvas/curve_zoom_toolbar.py#L633) 不等同于写入和复位能力。此探测只验证接线，不验证像素绘制、真实鼠标、发行兼容或第三方拥有稳定的接口承诺。日志 `bs-explore-zoom-m7opcqkn.log`。

## 5. 目录并不代表当前任务可执行

在隔离进程导入 [audit_agent_tools](../../../scripts/validation/audit_agent_tools.py#L24)，临时重定向模块的 OUTPUT 后调用 main，不带真实数据选项。15 个随附和 4 个独立官方插件合计 101 项工具，其中 60 项为贡献，缺失列表为空。MCP 目录有 99 项，排除 `search_project_files`、`edit_project_file`。按脚本模式分类，14 项仅在内部制作模式出现的工具也列于 MCP。该统计按包装器展开插件贡献，且开启了 oneshot 计数选项。不能据此推断首轮模型看见 101 个定义，亦不能把 99 项当成已逐项授权或执行。日志 `bs-explore-catalog-dshxa7bs.log`。

### 契约发现和最低版本

通过 [Agent 两个工具共用的查询器](../../../bandscope/builtin/agent/runtime.py#L2422) 调用 `inspect_plugin_contracts`。实测 `all`、`canvas` 和 `PageViewController` 可返回类型名，却均缺少 `set_pointer_sink`、`set_overlay_items` 和第 4 节的四个倍率方法。直接查询 `set_pointer_sink` 或 `curve_zoom_snapshot` 也只得到未找到主题。人类可读的[自定义页工具通道说明](../../development/plugins.md#L305) 已有指针和叠加层用法。查询器能获取方法声明，类文档中的说明未完整保留，见[解析](../../../bandscope/builtin/agent/contracts_introspection.py#L110)和[输出](../../../bandscope/builtin/agent/contracts_introspection.py#L451)。日志 `bs-explore-introspection-0lumha3f.log`。

用 `git grep` 静态对照本地标签下的 `bandscope/builtin/canvas/service.py`，v2.1.0 未见上述指针注入和 `_curve_zoom_host`，v2.2.0、v2.2.1、v2.2.2 均有。只检查到这些源码，未运行旧宿主。必需这项交互时，现有证据支持把可用范围收紧至已测版本，或在旧宿主显式降级。不能从相同 API 主版本推断所有可选能力都可用。[清单检查](../../../bandscope/kernel/manifest.py#L581) 覆盖特定扩展声明，单纯读取可选服务同样要做能力探测。

## 6. 固定题独立算验

[科研题](C-task.md) 用 NumPy 生成完整强度数组后，通过两区均值、能窗内峰位、平谱排除和负延迟均值计算。结果逐行与题面一致，非负延迟最大增量为 70 fs 的 +24 meV，150 fs 仅 B 有效。[制插件题](D-task.md) 以列最大值、布尔边界差分求连续段，A 默认、A 阈值 6、B、A 最短 1 列分别为 1、2、0、4 段，端点与题面一致。这是评判标准核对，未在产品中交付两题，也没有测量任何模型的成功率。日志 `bs-explore-oracle-pxg8yevk.log`。
