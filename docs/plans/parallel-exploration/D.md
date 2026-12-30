# D 组证据附件 · 从插件构想到可复验的工程

[并行调研计划](../bandscope-parallel-exploration.md) · [E、F、H 共用题面 D-01](D-task.md)

首轮独立调查，未参阅 B 组或其他组的结论。基线为 main `7bcb6527b87a6a93fa4d3a0dddc8796783dfddf9`，源码与内核均为 2.2.2（`bandscope/app_metadata.py:11`、`bandscope/kernel/compat.py:24`）。下文文件以仓库为根，`kernel/`、`contracts/`、`builtin/`、`ui/` 省略前缀 `bandscope/`。**实测**只指下述隔离进程观察，**静态**指源码及既有断言，**推断**附触发条件和反证办法。未运行的测试文件只作复核入口。

**结论**　作者已能做独立分析、定制页面以及插件间协作。最先值得修的是作者无法可靠确认正在检查、运行或交付哪份代码。以下三项在合成工程上可复现。其次是自定义页可选协议和真实页面自测的缺口。增加提示语无法消除这些差异。

## 一、三个复现结果

在 Windows、Python 3.12.10、仓库虚拟环境下，用外层 `TemporaryDirectory` 在 `.local/outputs/` 建独立目录，向子进程传入三个临时目录变量、隔离的用户目录及离屏设置。子进程核对 `tempfile.gettempdir()`，导入 `tests` 复用隔离，直接调用下述源码。只对临时合成工程操作，无安装、真实数据、模型、网络或签名。外层已核对目录归属并清理，根目录条目变化为零。没有启动完整桌面，也没有实际运行打包后的双自测。

### D-1　导入成功，制作助手找不到工程

- **场景和实测**　[首个插件指南](../../../插件开发指南.md) 第 21–22、121–125 行让安装版作者从文件夹导入后请 Agent 检查试用。在临时 `KernelRuntime(data_root=R)` 上用 `plugin_manager().import_project_folder` 导入生成的 `lab_exporter`，回执成功，工程位于 `R/projects`。按默认上下文目录构造 `ProjectService(R/plugin-data/builtin.agent, …)`，列表 0 项、按 ID 检索 0 项、`check` 返回失败。实测覆盖两个后端，目录接线由源码确认。
- **静态**　`builtin/shell/plugin_manager.py:617–621,1515–1527` → `kernel/plugin_manager.py:198–199,1826–1843`。另一端 `kernel/lifecycle.py:1768` → `builtin/agent/entry.py:227–245` → `builtin/agent/runtime.py:269–286` → `builtin/agent/projects.py:157–158,171–186,834–848`。安装确认也仅检查调用方工程目录（`builtin/shell/service.py:1757–1777`）。参考手册 `docs/development/plugins.md:426–429` 分列了目录，未见默认自动移交。导入本身会复制、静检、拒绝同 ID（`kernel/projects.py:1512–1541`）。
- **影响和边界**　新作者可能重复创建，旧同名副本可能被误当成刚导入版本，后者是推断。指南第 109–119 行的源码打包路径和直接在助手内新建的工程不经过这次交接。自定义工程根也可能改变结论。
- **建议**　插件管理与 Agent 联合提供显式交接，显示来源、目标、ID、摘要和是否复制，保留写入隔离。用空根、同 ID 不同内容、原目录再编辑三组输入，从导入回执一路核对到助手读取和试用的内容摘要，禁止静默覆盖。

### D-2　第三次试用失败，回执和实际版本分离

**实测**　空内核 `configure_policy({})`，`ProjectService` 绑定真实 `TrialHost(TrialManager)`，使用测试回调模拟 ask 确认。单一 ID `lab_recovery`，最小清单和继承 `BandScopePlugin` 的入口。前两版激活时分别记下数字 1、2，第三版通过静检但在 `activate` 抛 `RuntimeError`。每步读取返回的 `status.version`、试用管理器状态和内核当前实例。

| 工程内容及调用 | 操作回执 | 回执版本 | 试用状态 / 运行实例 | 实例标记 |
|---|---|---|---|---|
| 0.1.0，load_project | 成功 | 0.1.0 | 0.1.0 / 0.1.0 | 1 |
| 0.2.0，reload_project | 成功 | 0.2.0 | 0.2.0 / 0.2.0 | 2 |
| 0.3.0，reload_project | 失败，reload_rolled_back，restored_previous 为真 | 0.2.0 | **0.1.0 / 0.1.0** | **1** |

**原因与边界**　内核已恢复第二版，试用记录仍把第一版留作上一次成功副本（`kernel/lifecycle.py:2225–2237,2266–2304`、`kernel/trial.py:210–225,251–279,307–385`）。助手失败分支再调用 `restore_previous`，保留第一次失败回执的状态（`builtin/agent/projects.py:879–906`）。作者可能针对错误版本调试。工程文件仍是待修内容，运行副本回退不等于修订回退。只有一个成功版本时没有更早副本，现有 `tests/builtin/test_agent_authoring_e2e.py:181–218,256–309` 分别覆盖显式回退及第二版失败。本次未测已有安装版、整窗提示或加载前授权被拒。

**建议**　由试用层负责失败恢复，助手展示操作结束后重新读取的实际版本、摘要和工程版本。补三版序列，另测导入失败、激活失败、显式退一版、结束试用恢复安装版。应同时断言当前实例行为、状态、回执和风险条。

### D-3　模板、工程和分发包各自少了什么

| 阶段 | 证据与后果 |
|---|---|
| 助手取样 | **实测** 内部 `_render_template_snippet(kind)` 对四类均只输出清单、入口和交互脚本三个文件标题。**静态** 清单声明了数值 JSON，按目录校验会检查其存在。照抄会少 JSON 及其中指向的 Python 文件。见 `builtin/agent/contracts_introspection.py:618–634,786–793`、`kernel/manifest.py:458–462`。内部渲染检查不代表四个主题都能从模型路由到达。 |
| 人工生成完整工程 | **静态** `kernel/projects.py:1613,1666,1722,1775,1805–1829` 四类有五个文件，数值脚本只演示数组乘二，未调用各自业务。通用 Agent 示例的按钮未连接业务，处理器仅返回成功和页 ID（`builtin/agent/contracts_introspection.py:408–446`）。样例能教结构，不能验科研功能。 |
| 分发与复验 | **实测** 分别对 `define_point`、`denoise_method`、`data_reader`、`exporter` 调 `scaffold_extension_project → build_package → extract_archive`。四包全部重开验包并解包成功，`parse_numeric_selftest` 都无解析错误，指向的 `tests/selftest.py` 在四个源工程均存在，在四个解包目录均缺失。**静态** `kernel/packaging.py:34,126–149,234–236,277–293,342–359,460–471` 只放行 tests 下的 JSON 和交互脚本，未追查 JSON 入口。按 `kernel/selftest_runner.py:919–935`，解包重测应报找不到数值入口。 |

**反例和建议**　四个官方插件的 `plugins/<id>/tests/selftest.json:3` 均指向插件根的 `numeric_selftest.py`。可复用该约定，让查询和脚手架共用完整文件清单，验包核对被引用入口，示例测试调用真实算法。现有 `tests/integration/test_stage5_tools_ui_docs.py:84–97` 检查模板兼容性。增加从可见查询重建、源工程双测、验包、解包双测的连续验证，再故意改错业务断言应失败。无需扩大 tests 目录白名单。

## 二、从人类作者与 AI 两侧看同一次开发

以下为**静态**路径。D-01 的可编辑工程是终点，安装仅用于说明其他制作任务的边界。未对任何模型的成功率、耗时或工具次数作实测结论。

| 步骤 | 人类作者 | 内置 AI 作者 | 阻碍归因与最小验证 |
|---|---|---|---|
| 明确结果 | 首先确定数据范围、轴、适用页和换图行为。指南第 204–237 行给出读取示例及范围表 | 制作模式和工具能力是前提，计划阶段只读。提示可引导澄清，不能替代用户决定。见 `builtin/agent/controller.py:1453–1480`、`prompts.py:393–408,458–469`、`tools.py:819–821`（本表文件未另标目录均在 `builtin/agent/`） | **需求**。D-01 已限定阈值等号和换图，不应反复要求补充。另用「当前图」未说明显示方向或原始范围的变体核对澄清质量 |
| 找到可用能力 | 清单的常规 `contributes` 和托管 `extensions.contributes` 分开，指南第 179–202、337–346 行。可对照四个外部插件 | `query_plugin_api`、`inspect_plugin_contracts` 同源。提取类首行和显式成员，长类文档里的可选方法可能漏掉，未命中仍可返回成功文本（`contracts_introspection.py:90–126,451–474,832–874`、`runtime.py:2422–2429`） | **知识缺失**。用 `set_pointer_sink`、`set_overlay_items` 对查人工参考、类注释、工具回执和实际探测。建议展示可选成员、适用版本和真实例子，并区分未命中和不支持 |
| 创建及编辑 | 目录、清单、入口、实现和说明，按需声明双测。静检能定位违规导入、阻塞、槽函数错误，文件夹导入只展示部分问题。见 `kernel/projects.py:308–335,358–401,450–518,1512–1541` | 首写 `plugin.json`，空基线且 ID 一致。大文件可搜索、分段读、用整文件摘要局部改 1–8 处，回读后静检。单次工具参数总长限制会先于文件字段上限触发。见 `projects.py:602–696`、`tools.py:625–674`、`runtime.py:2544–2618`、`docs/development/agent.md:52` | **工程交接和纠错**。先消除 D-1。用外部改动触发旧基线拒绝，核对失败不写入、重新读取后再改。对非默认入口另核对首写回执的文件名与摘要是否属于同一文件 |
| 数值与界面 | 可自己做隔离集成测试。通用 `run(driver)` 应显式断言业务结果。调用正常返回就算通过，返回 False 未判失败，卸载 ok 也未覆盖线程与定时器（`kernel/_selftest_child.py:191–210`、`kernel/selftest_runner.py:776–797`） | `test_project` 与 `test_plugin_interaction` 指向相同双测能力。制作工具清单缺少分析模式的 `observe_plot` 和动态动作调用组（`tools.py:604–609,688–704,803–821,865–876`）。子进程报告含驱动摘要，父进程选取结果字段时没保留该摘要（`kernel/selftest_runner.py:1006–1016`） | **验收能力**。模板通过、按钮可点、结果正确须分开。拿掉按钮处理逻辑或让它显示旧图结果，界面断言必须失败。建议保留有界的操作记录和可见结果，避免仅靠通过位 |
| 试用及修改 | 进程内加载有当前用户权限。临时运行副本、工程修订、正式安装三者各有状态（`docs/development/plugins.md:420–447`） | ask 需要确认，自动试用需当前摘要及静态、数值、交互均通过。改动后旧报告不满足条件，`rollback_project` 针对运行副本。见 `auth.py:157–194`、`projects.py:768–831,901–906`、`contracts/agent.py:183–193` | **状态一致性**。D-2 和 D-01 的追加变更都要分开核对工程摘要、最后受测摘要和运行摘要。旧证据过期时重新验证 |
| 交付及扩展 | 单工程可交源码或本地包，多工程有内核 `load_many`、`run_selftest(companion_dirs=…)`（`kernel/trial.py:423–445`、`kernel/selftest_runner.py:821–845,1068–1095`） | `projects.py:716–730`、`tools.py:688–704` 未提供伙伴工程参数。安装请求是另一路径，确认卡对当前明确失败和无当前证据有不同处理，最终由人点击（`card_flow.py:585–618,649–668`、`builtin/shell/service.py:1757–1785`） | **工具接入缺失**。已有联测能力可复用。验证双工程任一改变都使旧联合结果失效（`tests/integration/test_stage5_tools_ui_docs.py:98–203`）。D-01 仅需可取回工程及说明，不能擅自安装 |

**尚未核实的发行版差异**　`contracts_introspection.py:15–21,147–171,804–816` 通过文件系统读取 Python 源码解析签名，常量表另行导入。两份 `packaging/pyinstaller/ARPES_3dMAP*.spec:27–43,96` 中，收集可导入模块不保证同名源码文件存在。建议在两个构型的空目录中同时查询槽位、`IDataService` 和 `PageViewController`，对照源码结果。不能据此认定发行版已失败。

## 三、独立复查 1D 曲线作者接入

**静态结论**　想做独立曲线页，能接受宿主绘制时可沿用公开页型入口和现成缩放。要自己绘制时也能自主交互。官方「缩放倍率比例」工具能通过样例中的运行时约定驱动自绘页，未找到将这些约定全部列入公共接口的证据。页面作者不应直接调用画布内部倍率方法。

1. **注册和建页**　清单声明页型，使用带命名空间的 `page_kind`，激活时经 `ctx.contribute(EXT_PAGE_TYPES, provider)` 提供页型。经工作区 `create_page` 传来源、参数及打开和激活选项。参考 `contracts/canvas.py:450–494`、`contracts/services.py:462–479`、`plugins/edc_waterfall/entry.py:662–670,751–779`。由工作区管理页与焦点，缩放窗口按视图保存。
2. **宿主绘制**　走 `surface_kind="1d"`，在 `compute_render_model` 返回 `Curve` 或适配的一维快照。宿主建渲染面、调用模型并接入原生曲线缩放和复位。见 `builtin/canvas/service.py:2562–2601,2698–2707,2784–2787,2901`、`builtin/canvas/surfaces.py:965–1006,1480–1525`。自定义页型无需自动选择自绘控件。
3. **自绘及自主缩放**　走 `custom_widget`，每个视图创建控件和伴随控制器。可按 EDC 例子复用 `bandscope.ui.curve_zoom_view.CurveZoomController(canvas, axes)`，绑定事件，画完采集基线，空数据时清空，销毁时断开。见 `plugins/edc_waterfall/waterfall_page.py:139,244,288–355`、`ui/curve_zoom_view.py:387–422,454–477,535,592`。自有滚轮能工作只证明这一步。
4. **联动工具**　`builtin/shell/service.py:1221–1243`、`builtin/canvas/entry.py:98–124` 决定可见范围。画布先看渲染面，再看伴随控制器的 `curve_zoom_snapshot`，另找 `set_curve_zoom_ratio`、`reset_curve_zoom`、`set_curve_zoom_listener`。焦点视图按 `available` 启用，读取 `aspect_ratio` 或由 `requested` 换算，比例是纵轴倍率除以横轴倍率。见 `builtin/canvas/service.py:559–628,2661,3920`、`builtin/canvas/curve_zoom_toolbar.py:130–141,484–505,574–591,633–646`。只实现读快照且报告可用时，可能出现可点却写不进去。
5. **契约边界**　`contracts/canvas.py:386–445` 和 `docs/development/plugins.md:305–338` 描述指针、映射和叠加可选通道，缺上述完整缩放约定。外部调用还受 `contracts/services.py:637–741`、`kernel/lifecycle.py:1209,1518–1528,1541–1543,1559–1568` 的代理范围限制。优先把已有回调、字段、返回值、监听解绑与失败灰显约定写成可选协议，无需向外开放整套内部服务。

**最小验证**　参考 `tests/builtin/test_canvas_curve_zoom.py:307–329,390–455,571–592`、`tests/plugins/edc_waterfall/test_waterfall_curve_zoom.py:43–77`。再用真实外部页分别走两条路径，创建两视图，滚轮和拖动后查读数，切焦点后提交 4 和 0.5，断言只有目标视图改变、复位回到基线。追加仅实现读取的控制器、热重载、关闭后无旧监听。不能只调用 `set_control_value`，该驱动对输入框仅设文本，官方提交监听 `editingFinished`（`kernel/selftest_runner.py:615–639`、`builtin/canvas/curve_zoom_toolbar.py:233`）。未作桌面、视觉或配方恢复验收。

## 四、插件构想案例库

### D-01　弱信号断段，分开检验算法与真实页面

**静态可行路径**　自己贡献槽位和参数控件，用工作区确定活动页和视图。对已呈现的二维图，可读 `core.canvas.capture_view_snapshot`，校验页、视图、来源、维度及坐标，按列分析并替换结果。无适用输入则清掉旧结果并说明原因。依据 `contracts/services.py:517–538,734–739`、`contracts/data.py:124–151,196–202`、`builtin/canvas/service.py:4116–4124`、`plugins/integral_demo/entry.py:267–289,310–332`。题面要求换图后再查，不必引入实时跟踪、写回数据或自定义渲染。

**不能把回退当作等价输入**　画布切片按行列存放，轴为横、纵，见 `builtin/slicing/common.py:201–217`、`builtin/canvas/surfaces.py:1190–1205`。数据服务切体后保留剩余轴序，未必就是派生页图像（`builtin/data/service.py:2204–2228,2272–2278`、`tests/builtin/test_data_compute.py:422–472`）。未渲染或不确定时应明确报告，不能凭数组是二维就认定列的含义。验证应增加非对称方阵，单靠尺寸匹配发现不了轴互换。

**自测缺口**　`contracts/agent.py:208–261` 的 `load_synthetic_data` 只接受三种预设。实现把固定 8×10 二维例子缓存给测试面，未在该方法中登记真实工作区页面，`workspace()` 则另读实际工作区（`kernel/selftest_runner.py:510–567,641–677,721–746`）。四个官方交互脚本都用了协议未列出的 `driver.runtime`（`plugins/` 下 `integral_demo/tests/ui_selftest.py:72`、`edc_waterfall/tests/ui_selftest.py:65`、`flat_band_opacity/tests/ui_selftest.py:68`、`voxel_swarm_intro/tests/ui_selftest.py:108`）。积分样例另造合成 NPZ、调命令、建页、手动造卡片（同文件 51–104 行）。这说明有集成验证办法，但照公开驱动签名无法直接把任意 A、B 矩阵装成两张可切换的实际页面。作者仍能单测算法和自有控件。建议提供受限的合成页面装载与切换能力，返回实际页和视图 ID，并核对可见结果及输入不变，无需开放整个运行时。

### 其他创作需求

| 场景 | 公开组合、边界与影响（静态） | 最小验证 |
|---|---|---|
| 两张未挂载的派生页对比横轴积分 | 工作区可枚举，画布只承诺已渲染视图。部分提供者可重算，`compute_render_model` 返回 Any，未见所有页通用的无副作用数值保证。参见 `contracts/canvas.py:477–494`、`docs/development/plugins.md:386–392`、`builtin/slicing/path_pages.py:1057–1084`。只对已确认口径做比较，缺页提示用户打开 | 同一加权路径在挂载、切换、关闭后核对形状、单位、数值和来源，不能暗换源体 |
| 多视图选区镜像，防止覆盖刚改过的框 | `builtin/crop_selection/service.py:75–90,202–238,266–341` 有快照和预期修订。命令可直接到 manager，替换或重命名未必改变创建修订（同目录 `entry.py:304–312`、`manager.py:1341–1379,3020–3051`、`bandscope/core/page_selections.py:189–209`）。显示前逐页读回能减轻误判，不能保证原子防覆盖 | 服务建框，命令改坐标，再持旧修订提交。另验改名、拖动、跨页切焦和提交事件。统一内容修订，保留创建顺序语义 |
| 选区峰宽谱，期望从官方菜单发现及原页重算 | 可注册、通过扩展目录解析贡献、自建入口和曲线页。`builtin/spectral_analysis/analyses.py:205–278,328–389` 有筛选和建页逻辑，`runtime.py:2063–2116` 有发现、执行、重算。现有 `tests/integration/test_stage4c_extensibility.py:269–290` 直接调用内部 runtime，未找到对应完整公共调用链。内置固定分析命令仍可用 | 只注册第三方贡献，从菜单或公共服务发现运行，再改框重算。明确重算跟随当前选区还是原快照，检查结果来源。优先复用已有目录和执行逻辑 |
| 泵浦前基线扣除，保留完整 4D 残差源 | 可按需取未变换的源，空间分块保留时间轴，`submit_task` 后经 `register_derived_volume` 登记独立源。见 `contracts/services.py:566–624`、`contracts/data.py:153–166,220–239`。登记涉及轴重排及 float32 拷贝（`builtin/data/volumes.py:173–201,283–314`），不能保证全链路流式或双精度 | 延迟 [−2,−1,1]、强度 [2,4,9] 得 [−1,1,6]。拒绝温度轴和无负延迟，重开并核对原源、单位和精度。已有参考 `tests/builtin/test_data_compute.py:915–1001` |
| 不同实验室的异常帧检测器投票 | 自定义托管点、输入输出校验、列举、解析及订阅可组合，见 `contracts/plugin.py:337–382`、`kernel/registry.py:855–949`。作者自行定义时间单位、票数不足及重载中断语义。内核可联测，助手缺伙伴参数 | 两种加载顺序、返回帧数不符、计票中途停用与重载。旧句柄不能混入新结果。参考 `tests/kernel/test_extension_catalog_lifecycle.py:75–129` |

## 五、交叉复核和优先次序

独立调查完成后对照 [A 组 P1–P3 与 A1](A.md) 及 [总指挥抽查第 3、4、6 节](checks.md)。以下实测来自交叉材料。A 已用公开途径创建加权路径页，但同页数据服务返回 6×6×8 源体，画布返回 8×5 图。框选命令改坐标后旧修订仍被接受。调用方应核对目标页和内层业务回执。抽查第 3 节把数据服务结果直接传给积分示例，非对称方阵静默算错，矩形触发长度错。该结果支持 D-01 的口径风险，尚未证明每次界面操作都会触发回退。第 4 节与 B 组回报及本组独立静态路径一致，读快照就能让两个按钮亮起，只有读方法时无写入，完整控制器收到 [1,4] 和 [2,1] 且复位、解绑有效。第 6 节独立核出 D-01 的 1、2、0、4 段和端点，未验证生成的插件或模型成绩。

1. **优先防止运行错版、读错数据与覆盖修改**。试用层和 Agent 先消除重复回退。数据、画布、选区提供者分别明确派生结果口径、目标身份和内容修订。以三版序列、两种矩阵和跨入口旧修订为验收。
2. **打通首次制作和交付**。外壳与 Agent 显式交接工程，脚手架、查询和打包共用文件清单及业务自测，核对同一内容从生成到解包复验的证据。
3. **降低查询和验证成本**。先补已有可选钩子的可发现性、可写性检查、真实合成页驱动与联合自测接入。再按需求开放外部分析的统一执行入口。对照 D-01 记录首次定位正确接口所需查询、无效重试、旧证据误用和变更后逐项通过情况，保留权限与原数据保护。此处为建议，未变更协议、产品、测试或共享文档。
