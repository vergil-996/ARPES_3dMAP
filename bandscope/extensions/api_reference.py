# -*- coding: utf-8 -*-
"""离线插件 API 参考：随应用分发的纯 Python 数据模块（不导入 Qt / VTK / 网络）。

query_plugin_api 工具通过本模块检索插件作者需要的公开接口说明和短范例。
内容必须随应用一起打包，因此全部写在本文件里，不读取仓库文档或磁盘文件。
这里描述的是宿主公开协议（API 1 / 2 / 3 / 5 / 6 / 7），不涉及
主窗口私有实现。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple


@dataclass(frozen=True)
class APIExample:
    """一段短范例；language 为空时按 Python 处理。"""

    title: str
    code: str
    language: str = "python"

    def to_dict(self) -> Dict[str, object]:
        return {"title": self.title, "language": self.language, "code": self.code}


@dataclass(frozen=True)
class APISection:
    """一个可检索的 API 主题。"""

    id: str
    title: str
    keywords: Tuple[str, ...]
    summary: str
    body: str
    examples: Tuple[APIExample, ...] = field(default_factory=tuple)

    def to_dict(self) -> Dict[str, object]:
        return {
            "id": self.id,
            "title": self.title,
            "keywords": list(self.keywords),
            "summary": self.summary,
            "body": self.body,
            "examples": [example.to_dict() for example in self.examples],
        }


def _section(
    id: str,
    title: str,
    keywords: Sequence[str],
    summary: str,
    body: str,
    examples: Sequence[APIExample] = (),
) -> APISection:
    return APISection(
        id=id,
        title=title,
        keywords=tuple(str(item) for item in keywords),
        summary=summary,
        body=body.strip(),
        examples=tuple(examples),
    )


SECTIONS: Tuple[APISection, ...] = (
    _section(
        "quickstart",
        "快速开始：最小插件工程",
        ("quickstart", "开始", "最小", "示例", "skeleton", "plugin.json", "结构", "布局"),
        "标准插件工程包含 plugin.json、入口模块、README 与可选资源；最小可用示例。",
        r"""
一个标准 BandScope 插件就是包含 plugin.json 的源码目录：

    my_plugin/
      plugin.json
      entry.py
      README.md
      tests/selftest.json   （可选：声明合成自测，见 project_selftest）
      tests/selftest.py

plugin.json 必填字段：id、name、version、api_version、requires_app、entry_point、
capabilities。entry_point 形如 "entry:Plugin"，模块名只能含小写字母、数字、下划线和点。
插件代码从 bandscope.extensions.api 导入公开协议；API 6 的动作与数值任务还常用
bandscope.extensions.api.PluginAction / ActionParameter 以及结果数据类；API 7 的轴向
切片使用 PluginHostV7.create_axis_slices。

插件被加载后会以当前用户权限在 BandScope 进程内执行；宿主只加载经过用户确认信任的源码。
界面使用普通 QWidget，由宿主挂载、显隐与释放。
""",
        (
            APIExample(
                "plugin.json 最小清单",
                '''{
  "id": "demo_plugin",
  "name": "演示插件",
  "version": "1.0.0",
  "api_version": 1,
  "requires_app": ">=1.26.0,<2.0.0",
  "entry_point": "entry:Plugin",
  "capabilities": ["opacity_multiplier"],
  "description": "最小的渲染控制面板插件"
}''',
                language="json",
            ),
            APIExample(
                "最小入口模块",
                '''from PyQt5.QtWidgets import QLabel

from bandscope.extensions.api import Plugin as BasePlugin, PluginHost


class Plugin(BasePlugin):
    def create_panel(self, host: PluginHost):
        self.label = QLabel("演示插件已加载")
        return self.label

    def release(self) -> None:
        self.label = None
''',
            ),
        ),
    ),
    _section(
        "manifest",
        "清单字段、版本与能力（API 1/2/3/5/6/7）",
        (
            "manifest", "plugin.json", "api_version", "requires_app", "capabilities",
            "version", "id", "entry_point", "清单", "版本", "能力", "兼容",
        ),
        "plugin.json 字段、版本兼容规则与宿主支持的能力列表。",
        r"""
plugin.json 字段：
- id：小写字母、数字、下划线；建议匹配 [a-z][a-z0-9_]{1,47}。目录名、安装键和动作 id 共用它。
- name：展示名称；description / author 可选。
- version：PEP 440 可排序版本（如 1.0.0）。同一 id/version 的内容不可改变；已安装或已导出
  过的同一版本内容变化时，下一次安装或导出前会自动提升补丁版本。
- api_version：整数，必须落在宿主支持集合内。当前宿主支持 {1, 2, 3, 5, 6, 7}
  （API 4 已移出，声明 4 会被拒绝）。API 6 是可调用动作与数值任务接口，由 PluginHostV6
  提供；API 7 增加宿主执行的轴向切片操作，由 PluginHostV7 提供。插件只在宿主支持集合
  包含其声明的版本时才能加载。选择能满足需求的最低版本即可。
- requires_app：主程序版本。裸版本（如 1.26.0）按精确匹配；含运算符时按 PEP 440 范围
  解析（如 >=1.26.0,<2.0.0）。当前主程序版本不在范围内或无法解析时拒绝加载。
- entry_point：模块:对象，对象必须是 Plugin 子类或可调用的工厂。
- capabilities：非空列表，每一项都必须是宿主支持的能力，缺一不可。

能力：opacity_multiplier（API 1 不透明度倍率）；
data_snapshot_2d / analysis_task / result_curve_1d（API 2 分析任务，三项必须同时声明）；
integration_action / derived_result / plugin_settings（API 3 派生结果，三项必须同时声明）；
volume_intro_overlay / volume_transition_overlay / volume_migration_overlay（API 5 叠加层）；
host_axis_slices（API 7 宿主轴向切片，需同时声明 api_version 7 才可使用 create_axis_slices）。
兼容判定顺序固定为接口版本 → 主程序版本 → 能力，第一项失败即给出原因。
""",
    ),
    _section(
        "lifecycle",
        "插件生命周期与实例退出约定",
        (
            "lifecycle", "生命周期", "Plugin", "create_panel", "release", "on_context_changed",
            "opacity_multiplier", "export_state", "restore_state", "实例", "释放", "退出",
        ),
        "Plugin 基类的钩子、实例替换与 release() 清理约定。",
        r"""
Plugin 基类方法（全部有默认实现，除 create_panel 外均可按需覆盖）：
- create_panel(host)：抽象方法，返回该页面的 QWidget 或 None（无面板是合法插件）。每个页面
  一份，不要缓存控件实例。
- on_context_changed(context)：视图、ROI、帧或数据变化时调用。
- opacity_multiplier(context)：返回与 context.energy.values 等长的一维非负倍率；None 表示不参与。
- export_state() / restore_state(state)：按页面保存与恢复插件参数；restore_state 必须容忍字段缺失。
- on_analysis_finished(handle, status, detail)：status 为 succeeded / failed / cancelled。
- integration_actions() / compute_derived_result(source) / create_settings_panel(host) /
  export_settings() / restore_settings(state) / reset_for_new_data()（API 3）。
- release()：释放资源；宿主对每个成功接管的实例恰好调用一次。

实例退出约定：
- 旧实例替换前，宿主停止派发请求、关闭设置窗口、移除卡片、结束动画并使派生缓存失效。
- release() 里断开信号、停止定时器、释放自管资源；不得遗留后台线程、其他模块里的全局引用
  或 atexit 回调。
- 后台分析要定期检查 CancelToken；任务超时后宿主保留模块直至工作函数退出。
- 重载时宿主在新实例成功构造后才替换旧实例；新版本失败会恢复上一个可用版本。
""",
    ),
    _section(
        "panel",
        "自定义 Qt 面板与主题控件",
        (
            "panel", "面板", "界面", "QWidget", "Qt", "theme", "ActionButton",
            "SyncedSlider", "SyncedSwitch", "create_panel", "host", "context",
            "request_refresh", "notify",
        ),
        "create_panel 返回 QWidget，通过 host 读取上下文、请求刷新与提示；复用主题控件。",
        r"""
create_panel(host) 返回普通 QWidget；宿主负责挂载、显隐、主题与释放。面板不得访问
主窗口私有字段、直接操作 VTK 或修改原始强度。主题与同步控件从 bandscope.extensions.ui 导入：
    from bandscope.extensions.ui import theme, ActionButton, SyncedSlider, SyncedSwitch
（bandscope.extensions.ui 在界面初始化后使用，不在无界面测试中导入。）

宿主句柄 PluginHost 提供：
- host.context()：当前 PluginContext（视图、能量轴、ROI、扫描帧、显示方向等只读信息）。
- host.request_refresh(immediate=False)：请求宿主重算/重绘（节流）。
- host.notify(message, level="info")：向用户提示与插件有关的信息。

插件类型与面板位置：
- API 1 一般插件：create_panel 面板挂到「渲染控制（外观）」页的插件卡片。
- API 2 分析插件（三项分析能力）：面板只挂在二维结果页，用于选择参数并提交分析。
- API 3 派生结果插件：界面放在 create_settings_panel 的设置对话框里，不挂 3D 卡片。
""",
        (
            APIExample(
                "带同步滑块的渲染控制面板",
                '''from PyQt5.QtWidgets import QLabel, QVBoxLayout, QWidget

from bandscope.extensions.api import Plugin, PluginContext, PluginHost
from bandscope.extensions.ui import SyncedSlider


class GainPanel(QWidget):
    def __init__(self, host: PluginHost):
        super().__init__()
        self.host = host
        self.slider = SyncedSlider(self)
        self.slider.setRange(0, 200)
        self.slider.setValue(100)
        self.slider.valueChanged.connect(self._changed)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("增益"))
        layout.addWidget(self.slider)

    def _changed(self, value):
        self.host.request_refresh()

    def gain(self) -> float:
        return float(self.slider.value()) / 100.0


class Plugin(Plugin):
    def create_panel(self, host: PluginHost):
        self.panel = GainPanel(host)
        return self.panel

    def opacity_multiplier(self, context: PluginContext):
        return [self.panel.gain()] * len(context.energy.values)

    def release(self) -> None:
        self.panel = None
''',
            ),
        ),
    ),
    _section(
        "settings",
        "插件设置界面与默认值（plugin_settings）",
        (
            "settings", "设置", "plugin_settings", "create_settings_panel",
            "export_settings", "restore_settings", "defaults", "set_defaults", "默认值",
        ),
        "声明 plugin_settings 后在插件管理提供设置对话框；宿主按插件 ID 保存默认值。",
        r"""
声明 plugin_settings 能力（API 3 派生插件还需同时声明 integration_action 与 derived_result）
后，插件管理「已安装」条目末尾出现「设置」按钮。宿主在打开对话框时调用
create_settings_panel(host)（返回 QWidget 或 None），先按已保存默认值 restore_settings 再构建；
关闭对话框即释放，控件实例不得缓存。

- host.defaults() / host.set_defaults(values)：读写按插件 ID 保存的「新建默认值」。
- 派生插件还可用 host.current_derived_page() / host.update_current_derived_page(params)
  查询与更新当前派生页；应用到当前结果页只对声明派生能力的插件显示。
- export_settings() 返回可序列化的当前设置状态；restore_settings(state) 容忍缺失字段。
""",
        (
            APIExample(
                "设置面板读写默认值",
                '''from PyQt5.QtWidgets import QDoubleSpinBox, QVBoxLayout, QWidget

from bandscope.extensions.api import Plugin


class SettingsPanel(QWidget):
    def __init__(self, host, plugin):
        super().__init__()
        self.host = host
        self.plugin = plugin
        defaults = host.defaults() if callable(getattr(host, "defaults", None)) else {}
        self.step = QDoubleSpinBox()
        self.step.setRange(0.001, 1.0)
        self.step.setValue(float(defaults.get("k_step", 0.02)))
        layout = QVBoxLayout(self)
        layout.addWidget(self.step)

    def value(self):
        return {"k_step": float(self.step.value())}


class Plugin(Plugin):
    def __init__(self):
        self._state = {}

    def create_settings_panel(self, host):
        self._panel = SettingsPanel(host, self)
        return self._panel

    def export_settings(self):
        return self._panel.value()

    def restore_settings(self, state):
        self._state = dict(state or {})
''',
            ),
        ),
    ),
    _section(
        "analysis",
        "分析任务与一维结果（API 2）",
        (
            "analysis", "分析任务", "data_snapshot_2d", "analysis_task", "result_curve_1d",
            "AnalysisInput2D", "AnalysisCurve1D", "submit_analysis", "cancel_analysis",
            "capture_analysis_input", "on_analysis_finished",
        ),
        "当前完成的二维结果 → 后台纯数值计算 → 宿主登记一维结果页；输入输出均为只读数值契约。",
        r"""
API 2 插件必须在清单声明 data_snapshot_2d、analysis_task、result_curve_1d 三项能力。

- host.capture_analysis_input() 返回 AnalysisInput2D。数组顺序固定为 [x, y]，data 形状为
  (len(x), len(y))，保留输入方向不做翻转；data、x、y 都是任务独占只读缓冲区。无单位元数据时
  *_unit 为空串，不自动补 eV / Å⁻¹（时间轴缺省 fs 例外）。预览中、未完成、非二维结果页或
  带擦除区域时抛 AnalysisUnavailable（消息可直接展示）。
- host.submit_analysis(snapshot, work, title="", params=None) 提交后台任务；work(snapshot, params, cancel)
  在工作线程执行，返回 AnalysisCurve1D。忙碌时返回 None 并提示用户；每个插件最多一个未结束任务，
  队列最多 4 个。host.cancel_analysis(handle) 协作取消；宿主不强制杀线程。
- work 中定期 cancel.raise_if_cancelled() 或看 cancel.cancelled。
- AnalysisCurve1D(x, y, x_label="x", x_unit="", y_label="Intensity", y_unit="", title="", params={})；
  宿主校验：x/y 一维、非空、等长；x 必须有限；y 允许 NaN 表示缺测但拒绝无穷值。
- 结果通过后宿主按来源关系登记 plugin_curve 结果页，记录插件 id/版本、参数与快照修订；
  不强制切页。on_analysis_finished(handle, status, detail) 默认空实现。
- 扫描轴通过可选 scan_axis（ScanAxisSpec）补充；context 提供 scan_type / scan_name /
  scan_unit / scan_value / scan_range。
""",
        (
            APIExample(
                "二维切片积分成一条曲线",
                '''import numpy as np

from bandscope.extensions.api import (
    AnalysisCurve1D, Plugin as BasePlugin, PluginHostV2,
)


def integrate(snapshot, params, cancel):
    cancel.raise_if_cancelled()
    data, y = snapshot.data, snapshot.y
    mask = (y >= params["low"]) & (y <= params["high"])
    values = np.nansum(np.asarray(data)[:, mask], axis=1)
    return AnalysisCurve1D(
        x=np.asarray(snapshot.x).tolist(), y=np.asarray(values).tolist(),
        x_label=snapshot.x_label, x_unit=snapshot.x_unit,
        y_label="Integral", y_unit=snapshot.y_unit, title="窗口积分",
        params=dict(params),
    )


class Plugin(BasePlugin):
    def create_panel(self, host: PluginHostV2):
        return None

    def run_integral(self, host, low: float, high: float):
        snapshot = host.capture_analysis_input()
        handle = host.submit_analysis(snapshot, integrate, title="积分",
                                      params={"low": low, "high": high})
        if handle is None:
            host.notify("已有分析任务在运行", level="warning")
        return handle
''',
            ),
        ),
    ),
    _section(
        "derived",
        "派生结果与集成动作（API 3）",
        (
            "derived", "派生结果", "derived_result", "integration_action", "IntegrationAction",
            "DerivedInput2D", "DerivedWaterfallResult", "compute_derived_result",
            "invoke_action", "瀑布图", "集成动作",
        ),
        "视图右键「处理分析」动作 → 冻结来源派生计算 → 宿主建派生结果页；附设置界面约定。",
        r"""
API 3 插件必须在清单声明 integration_action、derived_result、plugin_settings 三项能力。

- integration_actions() 返回 IntegrationAction(action_id, label, order=...) 序列；action_id 跨版本
  稳定，进入 2D/3D 视图右键「处理分析」菜单（按 插件ID:动作ID 分派，菜单每次重新查询）。
- 仅当插件 ready 且当前页为无擦除区域的 X/Y 积分页（或其矩形裁剪结果）时显示动作；
  打开菜单不冻结数据、不弹窗、不试算。点击后宿主冻结来源并调用 compute_derived_result(source)。
- DerivedInput2D：data 形状 [采样轴, 曲线轴]（当前 [k, E]），原始坐标排列；只读数组 data、
  k_axis/e_axis（DerivedAxis：key/label/values/unit/source）、k_axis_full/e_axis_full/
  integrated_axis，以及 params、source、scan_axis 等。
- 返回 DerivedWaterfallResult(k, sample_indices, energy, raw_curves, curves, curve_offsets=None,
  offset_step=..., title="", plot_title="", xlabel=..., ylabel=..., k_label="k",
  integrated_label="", integrated_range=None, integrated_center=None, params={})。
  校验：k/sample_indices/energy 一维等长；curves 与 raw_curves 形状 [len(k), len(energy)]；
  k 与 energy 有限且严格排序（k 升序，energy 原始方向单调）；曲线允许 NaN 拒绝无穷；
  sample_indices 为非负整数且落在完整动量轴范围内。
- 失败时抛 ValueError（消息可直接展示）或 PluginError；宿主先验证结果再提交页面状态。
  创建失败不建页；更新失败保留上次成功结果并标注。
- 派生页面参数更新与默认值使用 host.defaults() / host.set_defaults() /
  host.current_derived_page() / host.update_current_derived_page(params)。
- 结果由宿主建页、绘图、裁剪、出版与导出；插件不直接建页或导出。
""",
        (
            APIExample(
                "注册集成动作并交回瀑布结果",
                '''import numpy as np

from bandscope.extensions.api import (
    DerivedInput2D, DerivedWaterfallResult, IntegrationAction, Plugin as BasePlugin,
)


class Plugin(BasePlugin):
    def integration_actions(self):
        return (IntegrationAction("waterfall", "EDC 瀑布图", order=20.0),)

    def compute_derived_result(self, source: DerivedInput2D):
        raw = np.asarray(source.data, dtype=np.float64)  # [k, E]
        peak = np.nanmax(np.abs(raw), axis=1, keepdims=True)
        curves = raw / np.where(peak > 0, peak, 1.0)
        return DerivedWaterfallResult(
            k=np.asarray(source.k_axis.values).tolist(),
            sample_indices=list(range(source.shape[0])),
            energy=np.asarray(source.e_axis.values).tolist(),
            raw_curves=raw, curves=curves, title="EDC 瀑布图",
            plot_title="EDC waterfall", params=dict(source.params),
        )
''',
            ),
        ),
    ),
    _section(
        "volume_overlays",
        "体数据入场、过渡与迁移叠加层（API 5）",
        (
            "volume", "体数据", "intro", "transition", "migration", "overlay",
            "VolumeIntroSource", "VolumeIntroPoints", "landing", "入场", "过渡", "迁移", "叠加层",
        ),
        "插件交回纯数据点集与每粒子落位进度；宿主校验、渲染、点亮真实体素。",
        r"""
API 5 叠加层插件交回纯数据，不接触 VTK/视图几何/时钟。宿主发起动画并按时钟调用钩子，
插件实现应为 (source, progress) 的纯函数。落地进度 landing 从 API 5 起必填。

入场（capability: volume_intro_overlay）：
- volume_intro_point_count() -> int（0 不参与；宿主裁剪到 256~200000）
- volume_intro_duration() -> float 秒（宿主裁剪 0.2~10）
- on_volume_intro_started(source) / volume_intro_frame(source, progress) /
  on_volume_intro_finished(source, *, completed)
- host.replay_volume_intro() 请求对当前三维视图重播；返回 False 表示这次没开始。

过渡（capability: volume_transition_overlay）：
- volume_transition_point_count(kind) / volume_transition_duration(kind)，kind 为 exit（退场）
  或 enter（吸回）；on_volume_transition_started / volume_transition_frame /
  on_volume_transition_finished。
- exit 方向宿主不使用 landing，但字段仍必填（填 0）；enter 方向同入场。alpha 可选逐点不透明度。

双视图迁移（capability: volume_migration_overlay）：
- volume_migration_point_count() / volume_migration_duration()；
  on_volume_migration_started / volume_migration_frame(source, progress) /
  on_volume_migration_finished。
- source.kind 为 migrate_out 或 migrate_in；两端 source_token 不同，插件必须同时保存两份状态；
  progress 是整段迁移的全局进度，用 source.flow_phase 换算本端窗口。未声明迁移能力的插件不会
  收到迁移钩子。

VolumeIntroSource：shape / spacing / origin / extent / center / half_diagonal、targets (N,3)、
weights (N,)、max_points、source_token、page_id/page_title、kind，以及迁移附加的
flow_direction / flow_distance / flow_phase。targets 与 weights 是只读缓冲区。
VolumeIntroPoints(positions (N,3), landing (N,), scalars (N,), opacity=1.0, size=1.0,
shape="cube", alpha=None)：第 0 帧点数必须等于 source.point_count 且顺序与 targets 一一对应；
landing 表示该粒子在时间线哪个进度到达目标体素，同一粒子保持不变。
""",
        (
            APIExample(
                "确定性的入场点集",
                '''import numpy as np

from bandscope.extensions.api import (
    Plugin as BasePlugin, VolumeIntroPoints, VolumeIntroSource,
)


class Plugin(BasePlugin):
    def volume_intro_point_count(self) -> int:
        return 4096

    def volume_intro_duration(self) -> float:
        return 1.8

    def on_volume_intro_started(self, source: VolumeIntroSource) -> None:
        starts = source.center + np.random.default_rng(7).normal(
            scale=source.half_diagonal, size=source.targets.shape
        )
        self._starts = starts.astype(np.float64)
        self._landing = np.linspace(0.15, 0.85, source.point_count)

    def volume_intro_frame(self, source: VolumeIntroSource, progress: float):
        ease = progress * progress * (3.0 - 2.0 * progress)
        positions = self._starts + (source.targets - self._starts) * ease
        return VolumeIntroPoints(
            positions=positions.astype(np.float32),
            landing=self._landing.astype(np.float32),
            scalars=np.asarray(source.weights, dtype=np.float32),
        )
''',
            ),
        ),
    ),
    _section(
        "actions_api6",
        "可调用动作声明与纯数值计算（API 6）",
        (
            "api 6", "api6", "action", "动作", "PluginAction", "ActionParameter",
            "numeric_actions", "compute_numeric_action", "curve", "curves", "map2d",
            "volume3d", "volume4d", "side_effect", "read_only", "creates_page", "writes_file",
            "可调用", "数值",
        ),
        "插件用 numeric_actions() 声明动作与参数，由 compute_numeric_action 纯数值实现；宿主按 plugin:<id>:<action> 分派。",
        r"""
API 6（由 PluginHostV6 提供；旧 API 1/2/3/5 行为保持不变）让插件公开可被 Agent、
MCP 与宿主界面调用的动作。

声明：覆盖 Plugin.numeric_actions() -> Sequence[PluginAction | mapping]。
PluginAction(action_id, inputs=("curve",), params=(), output="curve",
             side_effect="read_only", title="", description="")。
也可返回映射，允许字段：action_id、inputs（或 input_kinds）、params（或 parameters）、
output（或 output_kind）、side_effect（或 side_effects 首项）、title、description。
- action_id：局部动作 id，匹配 [a-z][a-z0-9_]{0,47}，不含冒号；完整 id 为
  plugin:<plugin_id>:<action_id>。
- inputs：1~4 个输入类型，取值 curve / curves / map2d / volume3d / volume4d。
- output：curve / curves / map2d / volume3d / volume4d。
- side_effect：read_only / creates_page / writes_file。
  volume3d、volume4d 输出必须声明 writes_file；creates_page 只适用于 curve/curves/map2d；
  writes_file 只适用于 volume3d/volume4d。
- params：ActionParameter 或映射，字段 name、type（number/integer/boolean/string/choice）、
  unit、default、minimum、maximum、choices、required、description。宿主按声明校验参数、
  拒绝未知参数并补齐默认值。

实现：覆盖 Plugin.compute_numeric_action(action_id, inputs, params, cancel, progress)。
- action_id 是插件自己的局部 id（无 plugin: 前缀）。
- inputs 是按声明顺序给出的 NumericInput 元组（只读 data/axes/series_labels 等）。
- params 是宿主校验并补齐默认值后的纯数据字典。
- cancel 是 CancelToken（cancel.cancelled / cancel.raise_if_cancelled()）；progress 可调用对象
  progress(fraction, message="")。
- 返回与声明 output 一致的结果对象：curve -> AnalysisCurve1D；curves -> NumericCurvesResult；
  map2d -> NumericMap2D；volume3d / volume4d -> NumericVolumeResult。
- 宿主按插件 ID 与动作 ID 分派，检查绑定来源/页面/实例版本，校验输出形状、坐标、单位与
  有效值并登记来源和方法。错误码示例：invalid_action_id、unknown_action、
  plugin_not_loaded、wrong_input_kind、invalid_params、output_wrong_kind、
  output_wrong_shape、output_non_monotonic_coordinates、output_non_finite_values、
  output_invalid_unit、result_register_failed。
""",
        (
            APIExample(
                "声明并实现一个求和的数值动作",
                '''import numpy as np

from bandscope.extensions.api import (
    ActionParameter, AnalysisCurve1D, Plugin as BasePlugin, PluginAction,
)


class Plugin(BasePlugin):
    def numeric_actions(self):
        return (
            PluginAction(
                action_id="integrate",
                inputs=("curve",),
                params=(ActionParameter(name="scale", type="number", default=1.0,
                                        unit="", minimum=0.0, maximum=100.0,
                                        description="整体倍率"),),
                output="curve", side_effect="read_only",
                title="曲线积分", description="对单条曲线求和并缩放到一条水平曲线",
            ),
        )

    def compute_numeric_action(self, action_id, inputs, params, cancel, progress):
        cancel.raise_if_cancelled()
        progress(0.5, "计算积分")
        item = inputs[0]
        x = np.asarray(item.axes[0].values, dtype=np.float64)
        y = np.asarray(item.data, dtype=np.float64)
        total = float(np.nansum(y) * params["scale"])
        progress(1.0, "完成")
        return AnalysisCurve1D(
            x=[float(x[0]), float(x[-1])],
            y=[total, total],
            x_label=item.axes[0].label, x_unit=item.axes[0].unit,
            y_label="Integral", y_unit=item.value_unit, title="积分",
        )
''',
            ),
        ),
    ),
    _section(
        "numeric_tasks",
        "数值任务提交、进度、取消与超时（API 6）",
        (
            "numeric task", "数值任务", "submit_numeric_task", "capture_numeric_input",
            "cancel_numeric_task", "numeric_task_status", "NumericInput", "NumericTaskHandle",
            "progress", "cancel", "timeout", "任务", "进度", "取消", "超时", "后台任务",
        ),
        "PluginHostV6 抓取只读数值输入并提交宿主管理的后台数值任务；限制超时、内存与输出。",
        r"""
PluginHostV6 在旧接口之上新增（API 6）：
- capture_numeric_input(kind, *, source_id="", page_id="", ranges=None, frames=None,
  reference_frames=None) -> NumericInput。
  kind：curve（单曲线）、curves（曲线组）、map2d（二维图）、volume3d、volume4d（体数据分块）。
  NumericInput 字段：kind、data（只读数组）、axes（NumericAxis：role/label/unit/source）、
  series_labels、value_label/value_unit、plugin_id/source_id/source_title/page_id/page_title/
  snapshot_id、scope_id、frames、reference_frames、ranges、scan_axis 等。
- submit_numeric_task(action_id, inputs, params=None, *, work=None, title="", timeout=None,
  trial=False) -> NumericTaskHandle。按已声明动作提交一次宿主管理的数值任务。
  work 为空时调用插件的 compute_numeric_action；给出时签名为 work(inputs, params, cancel, progress)。
  NumericTaskHandle 提供 task_id、状态/进度查询与结果等待。
- cancel_numeric_task(handle) -> bool：请求取消；返回是否找到未结束任务。
- numeric_task_status(handle) -> dict：JSON 安全的 task_id/状态/进度/消息/错误码摘要。

约束与生命周期：
- 数值任务由工作线程执行，宿主管理进度、取消、超时（默认 60.0 秒，单次可指定 timeout）和资源限制；
  同时最多 8 个任务。cancel 为协作式，计算循环内调用 cancel.raise_if_cancelled()。
- 宿主按动作声明校验输入类型与参数、输出形状/坐标/单位/有效值和大小上限；结果登记为结果页或
  新 NPZ 数据源，取决于声明的 side_effect。trial=True 时压制页面/文件副作用，只返回未登记的结果引用。
- 三维/四维结果通过宿主另存新 NPZ 并校验后打开为独立数据源；跨帧联合计算不能沿所需扫描轴切断序列。
- 失败/取消/超时通过稳定错误码返回：invalid_action_id、unknown_plugin、unknown_action、
  plugin_not_loaded、undeclared_capability、wrong_input_kind、invalid_params、input_unavailable、
  task_busy、cancelled、timeout、resource_limit、plugin_error、output_*、result_register_failed。
- 宿主对已加载插件的公开动作提供 list/describe/run；动作 id 形如 plugin:<plugin_id>:<action_id>。
""",
        (
            APIExample(
                "面板提交一个已声明的数值动作",
                '''from bandscope.extensions.api import Plugin as BasePlugin, PluginHostV6


class Panel:
    def __init__(self, host: PluginHostV6):
        self.host = host
        self.handle = None

    def start(self, page_id: str, source_id: str):
        item = self.host.capture_numeric_input(
            "curve", source_id=source_id, page_id=page_id
        )
        self.handle = self.host.submit_numeric_task(
            "integrate", [item], params={"scale": 2.0}, title="积分",
            timeout=30.0,
        )
        return self.handle

    def status(self):
        return None if self.handle is None else self.host.numeric_task_status(self.handle)

    def cancel(self):
        if self.handle is not None:
            return self.host.cancel_numeric_task(self.handle)
        return False
''',
            ),
        ),
    ),
    _section(
        "axis_slices_v7",
        "宿主轴向切片操作 create_axis_slices（API 7）",
        (
            "api 7", "api7", "axis", "slice", "slices", "create_axis_slices", "host_axis_slices",
            "轴向切片", "三向切片", "切片", "XY", "XZ", "YZ", "PluginHostV7", "三维",
        ),
        "PluginHostV7 在面板按钮里请求宿主从同一张三维图一次生成 XY / XZ / YZ 三张切片页。",
        r"""
API 7（由 PluginHostV7 提供；旧 API 1/2/3/5/6 行为保持不变）让插件把主程序里已有的
“画布三向切片”组合成一个宿主操作；插件不得自己访问主窗口私有字段或直接改强度数据。
使用条件：插件清单声明 api_version: 7 且 capabilities 包含 host_axis_slices。
未同时满足时，宿主不会提供该操作（旧接口句柄没有这个方法；api_version 低于 7 却声明
host_axis_slices 会在安装/加载/打包的兼容判定中被拒绝，并说明需要接口版本 7；缺少能力时
返回 undeclared_capability）。

- host.create_axis_slices(page_id=None, *, planes=("xy", "xz", "yz"), show=True, trial=False)
  -> dict。只接受“当前活动数据源里、当前正在显示的三维页”（home / 三维
  second_derivative）：page_id 为空时取当前页；给出时必须等于当前显示页，且其归属数据源
  必须是活动数据源。不是当前显示页返回 not_current_page，message 为“这张图不是当前显示
  的图。请先切到它，再点这个按钮。”；属于非活动数据源返回 inactive_source，message 为
  “这张图属于「来源别名」，它不是当前数据源。请先切回该数据源。”。当前页是二维页或结果
  页时返回 not_3d_page，并提示“请先切到三维图再点这个按钮”。主程序只冻结一次来源
  （裁剪范围、旋转角、帧、时间区间），三张切片都从这一份快照构造；不会连续切换当前页
  三次。
  后台调用（show=False）同样要求来源页是当前显示的三维页；要处理别的页面，需先由用户
  把主窗口切到那张图，插件不能替用户切页。
- planes：方向顺序，取 xy / xz / yz 的子集或全部（xy 去掉 E 轴，xz 去掉 Y 轴，yz 去掉
  X 轴）；非法或空列表返回 invalid_params。
- show=True：工作区有空位时为每张结果开视图；已满六个视图时页面仍登记到页面列表，
  该项 view_opened=False、code=“max_views”、message 为“已打开六个视图，关闭一格后可从
  页面列表拖入。”，不视为失败、不丢结果。
- show=False：只把结果页登记到当前活动数据源下，不切当前页、不开视图（供后台调用）。
- trial=True 或宿主识别到正在运行的试用实例（包括已安装插件被临时替换试用，此时记录的
  origin 仍是 installed）：由主程序判定试用状态，不依赖插件自报。与 API 6 一致，不建页、
  不写文件，回执 trial=True、registered=0，每张切片 registered=False 且标明未登记。

回执：ok、status（succeeded / partial / failed / rejected）、code、message、plugin_id、
plugin_version、trial、show、source_page_id、source_title、registered（已登记页数）、
slices、completed_planes、failed_planes、details。
每张切片一项：plane（xy/xz/yz）、page_id、title、view_opened、view_id、registered、
code、message。顶层拒绝以及中途失败时 slices 与 failed_planes 都会逐项给出
{plane, code, message} 原因；中途失败时 completed_planes 列出已完成方向；可用 planes
只重试缺少的方向。
错误码：stale_instance（旧实例/旧按钮，返回结构化回执而不抛异常）、plugin_not_loaded
（插件已卸载或未运行）、undeclared_capability（未声明 host_axis_slices 或接口低于 7）、
invalid_params、input_unavailable（页面不存在、来源已关闭、没有三维数据）、
not_current_page、inactive_source、not_3d_page、crop_empty、slice_failed、
result_register_failed。
""",
        (
            APIExample(
                "面板按钮一次生成三向切片",
                '''from PyQt5.QtWidgets import QPushButton, QVBoxLayout, QWidget

from bandscope.extensions.api import Plugin as BasePlugin, PluginHostV7


class Plugin(BasePlugin):
    def create_panel(self, host: PluginHostV7):
        self.host = host
        self.panel = QWidget()
        layout = QVBoxLayout(self.panel)
        button = QPushButton("生成 XY / XZ / YZ 切片")
        button.clicked.connect(self._make_slices)
        layout.addWidget(button)
        return self.panel

    def _make_slices(self):
        receipt = self.host.create_axis_slices()
        if not receipt["ok"]:
            self.host.notify(receipt["message"], level="warning")
        return receipt

    def release(self) -> None:
        self.panel = None
''',
            ),
        ),
    ),
    _section(
        "results",
        "结果类型与宿主校验规则",
        (
            "result", "结果", "validation", "校验", "output", "输出", "NumericCurvesResult",
            "NumericMap2D", "NumericVolumeResult", "AnalysisCurve1D", "DerivedWaterfallResult",
            "NaN", "unit", "单位", "坐标", "axis",
        ),
        "各类结果数据类及宿主接受的形状、坐标、单位与有效值约束。",
        r"""
宿主始终校验插件交回的结果，再建页/导出/登记：

- AnalysisCurve1D（API 2 与 API 6 curve）：x、y 一维、非空、等长；x 有限；y 允许 NaN 表示缺测，
  拒绝正负无穷。字段 x_label/x_unit/y_label/y_unit/title/params。
- NumericCurvesResult（API 6 curves）：x 一维、至少 2 点、有限且严格单调；series 为
  NumericCurveSeries(label, y) 或映射 {label, y} 的 1~12 条曲线；每条 y 与 x 等长且全部有限
  （不允许 NaN/无穷）；字段 x_label/x_unit/y_label/y_unit/title/params。
- NumericMap2D（API 6 map2d）：x、y 一维、至少 2 点、有限且严格单调；data 形状为
  (len(x), len(y))，允许 NaN 拒绝无穷；字段 x_label/y_label/x_unit/y_unit/value_label/
  value_unit/title/params。
- NumericVolumeResult（API 6 volume3d/volume4d）：data 数组，axes 为 NumericAxis 序列，
  角色与输出类型匹配（volume3d: X、Y、E；volume4d: X、Y、E、T）；坐标有限严格单调；label/unit/
  name/title/params。超限或形状与轴长度不符会被拒绝。
- DerivedWaterfallResult（API 3）：k/sample_indices/energy 一维等长；curves 与 raw_curves 形状
  (len(k), len(energy))；k 有限升序、energy 有限无重复；曲线允许 NaN 拒绝无穷；
  sample_indices 非负整数且在完整动量轴范围内；offset_step 有限正数。
- 单位只如实转述：没有单位元数据时保持空串，界面回退为坐标值或 index，不自动补 eV / Å⁻¹；
  时间轴缺省单位是实验室约定 fs。绑定页面轴的动作参数/输出若声明 axis_unit，必须与页面轴单位一致，
  否则返回 unit_mismatch / output_invalid_unit。
- 受限进程结果文件（合成测试/一次性计算）：只接受声明字段的数值数组 NPZ（float64），
  allow_pickle=False；拒绝缺失/多余字段、非数值或对象 dtype、形状不符、非有限值、非单调坐标、
  单位缺失或不符与超限文件（worker_output_* 错误码）。
""",
    ),
    _section(
        "host_api",
        "宿主接口、上下文与能力总览",
        (
            "PluginHost", "PluginHostV2", "PluginHostV3", "PluginHostV5", "PluginHostV6",
            "PluginHostV7", "PluginContext", "上下文", "宿主", "context", "ScanAxisSpec",
            "能力", "capabilities", "scan_axis",
        ),
        "各版本宿主接口与 PluginContext/ScanAxisSpec 提供的只读上下文。",
        r"""
宿主接口按 API 版本形成继承链：PluginHost（API 1）→ PluginHostV2（API 2）→
PluginHostV3（API 3）→ PluginHostV5（API 5）→ PluginHostV6（API 6，新增动作与数值任务）→
PluginHostV7（API 7，新增宿主执行的 create_axis_slices 轴向切片）。
插件清单声明的 api_version 决定宿主交给 create_panel 的接口类型与可用能力。

PluginContext（host.context()）给当前视图的只读信息：视图类型、能量轴（EnergyAxisSpec：
values/unit/source/roi_range/full_range）、ROI、扫描帧、显示方向与数据代次；并提供
scan_type / scan_name / scan_unit / scan_value / scan_range 便捷属性。
ScanAxisSpec 的 values 是完整原始顺序只读坐标，scan_type 取 time/angle/temperature/custom/
unknown，name/unit 是显示名和单位，frame_index/value 指向当前帧，interval 是当前页物理区间。
只有时间轴在缺单位时按 fs 转述。

各能力最少需要的宿主接口：
- opacity_multiplier：PluginHost（API 1）。
- data_snapshot_2d / analysis_task / result_curve_1d：PluginHostV2（API 2，三项一起）。
- integration_action / derived_result / plugin_settings：PluginHostV3（API 3，三项一起）。
- volume_intro_overlay / volume_transition_overlay / volume_migration_overlay：PluginHostV5（API 5）。
- 可调用动作与数值任务：PluginHostV6（API 6），通过 PluginAction / numeric_actions() 声明。
- host_axis_slices：PluginHostV7（API 7），通过 host.create_axis_slices() 请求宿主创建 XY / XZ / YZ 切片。

插件不得直接访问主窗口私有字段、直接操作 VTK 或修改原始强度。面板与设置界面用普通 QWidget；
宿主负责挂载、主题、显隐、结果页、导出与释放。
""",
    ),
    _section(
        "sandbox_trust",
        "沙箱、可信来源与执行边界",
        (
            "sandbox", "沙箱", "trust", "信任", "安全", "权限", "AppContainer", "restricted",
            "受限进程", "签名", "signature", "official", "local", "来源",
        ),
        "已加载插件在进程内以当前用户权限运行；未加载代码的静态检查不导入，合成测试在受限进程中运行。",
        r"""
执行边界必须如实理解：

- 正式安装或确认热加载后的标准插件源码在 BandScope 进程内执行，拥有当前用户的文件、网络等权限；
  模块/会话隔离只用于管理版本，不能限制 Python 权限。界面会要求用户核对源码并确认信任。
- 开发/试用（热加载）只在当前窗口有效，不写正式登记表、不参与升级回滚；关闭窗口即释放，
  重启不会因为目录里有源码而自动运行。结束试用/卸载/删除聊天都不删除制作源码；删除源码也不动已安装副本。
- 静态检查（check_project）只读清单、文件与路径，不导入插件 Python；语法检查用 compile。
- 未加载的生成代码合成测试与一次性数值计算走受限进程：Windows AppContainer + Job Object，
  在一次性复制的解释器与数值依赖副本上运行，只授予临时工作目录读写与运行库只读；
  网络受限、内存/进程数/时限受限。它们只使用合成数据，不读取实验数据。
- 隔离环境不可用或未通过验证时如实返回 not_run / isolation_unavailable，绝不降级为普通 Python 进程。
- 官方包带 Ed25519 签名（.bsplugin.sig），宿主用内置公钥验证；本地导入包没有官方签名，属于
  本地未验证来源，替换官方已验证插件需要单独确认。官方目录与包验签失败即拒绝。
- 插件不得自带主程序已提供的依赖（numpy、scipy 等）；扩展目录最多 512 个文件、共 64 MiB，
  不支持符号链接/联接点，忽略 __pycache__、.git 与字节码。宿主不会把插件代码写入字节码缓存。
""",
    ),
    _section(
        "packaging",
        "打包、导出、安装与版本规则",
        (
            "package", "packaging", "打包", "导出", "安装", "bsplugin", "version", "版本",
            "bump", "whitelist", "白名单", "排除", "export", "install",
        ),
        "标准 .bsplugin 包的白名单、排除项、同版本不可变与补丁版本自动提升；安装/导出只由用户触发。",
        r"""
插件包（.bsplugin）是 ZIP 容器，条目顺序、权限位与时间固定，同内容重复打包得到同一摘要。

- 白名单后缀：.py、.json、.md、.txt、.png、.svg、.qss。
- 排除：隐藏文件与目录（.git、.revisions、.local、缓存等）、__pycache__/.pyc、实验数据
  （.npz/.npy/.mat/.h5/.csv 等）、凭据/密钥（.env、*.key/*.pem/*.sig 等）、对话与历史记录、
  本地构建/机器记录，以及任何未在白名单内的文件。插件包不得包含对话、实验数据、凭据与机器路径。
- 版本：同 id/version 内容不可改变。已安装或已导出过的同一版本内容发生变化时，下一次安装或导出
  前自动提升补丁版本（1.0.0 → 1.0.1）并展示；内容未变化时沿用原版本。提升后重新核对包内容与
  当前工程修订一致。构建/导出前用当前宿主重新判定兼容性，不通过就不出包。
- 导出生成标准 .bsplugin，其他用户可通过插件管理导入；导出不再写签名 sidecar（本地包无官方签名）。
- 安装通过现有安装事务写入正式登记表；本地来源按未验证来源记录包摘要。安装/导出/选择外部文件夹
  只由用户在界面点击，Agent 工具只能制作、检查、测试、加载与重载工程，不能安装或导出。
- 正式安装按登记表期望配置在下次启动加载；当前窗口继续使用试用实例。安装按钮区分「安装」与
  「更新安装」，并显示当前试用版本与下次启动加载的版本。
""",
    ),
    _section(
        "project_selftest",
        "工程目录与合成自测约定",
        (
            "project", "工程", "tests", "selftest", "synthetic", "合成测试", "自测",
            "tests/selftest.json", "测试", "selftest.py",
        ),
        "插件工程的磁盘约定：tests/selftest.json 声明数值测试，tests/selftest.py 提供入口，宿主在受限进程运行。",
        r"""
插件工程位于 BandScope 用户目录的 plugin-projects/<plugin_id>/，包含标准 plugin.json、入口模块、
源码、界面资源、README 与可选的合成自测。制作工具只读写这一个工程目录内的相对路径；写入前核对
基线摘要，冲突时返回差异而不覆盖。

从零建立工程（对话中直接创建作品，无需先手工建目录）：调用 write_project_file，project_id 为新
工程 id，path 固定为 "plugin.json"，baseline 为空串 ""，content 为标准 plugin.json 清单 JSON。
宿主校验清单字段、入口、id 一致性与宿主兼容性后通过 ProjectStore.create 建工程并返回
created=true、project_id、version 与 digest（以及 plugin.json 的 file_digest 作为后续 baseline）；
清单不合法返回 error_code=invalid_manifest 并说明缺口（缺少字段 / 非 JSON / id 不一致 / 不兼容）。
工程不存在时其他相对路径或非空 baseline 仍返回 not_found。

合成自测（可选）约定：
- tests/selftest.json 声明测试；tests/selftest.py（或其他 .py，由 entry 指定）提供入口函数。
  两个文件都随工程保存，白名单打包时 .json/.py 会被包含；不要把测试数据文件命名为 .npz/.csv
  （会被打包排除规则排除），合成输入直接写在 JSON 的 inputs 中。
- tests/selftest.json 结构（schema 1）：
  {
    "schema": 1,
    "entry": "tests/selftest.py",
    "function": "run",
    "timeout": 20,
    "tests": [
      {
        "name": "integrate_window",
        "inputs": {"x": [0.0, 1.0], "y": [0.0, 1.0], "data": [[1.0, 2.0], [3.0, 4.0]]},
        "params": {"low": 0.5, "high": 1.0},
        "expected": {"x": [0.0, 1.0], "y": [2.0, 4.0]},
        "rtol": 1e-06, "atol": 1e-09
      }
    ]
  }
  - entry 为工程内相对 .py 路径，默认 tests/selftest.py；function 默认 run；timeout 1~30 秒默认 20。
  - tests 为 1~16 个互异名称的用例。inputs 是名称→数值数组（标量或嵌套列表，转 float64），
    params 是传给入口函数的 JSON 对象，expected 是名称→期望数值数组（必填且非空）。
  - 入口函数签名 run(inputs, params) -> dict，返回 名称→数值数组/标量；测试模块可用
    import <projects_module> 导入工程里的其他模块（运行时工程根目录在 sys.path 中），不要依赖
    __file__ 之外的本机路径或网络。
- 宿主运行：test_project 先静态检查，再把当前工程复制到临时工作目录，在受限进程中逐一执行用例
  （AppContainer + Job Object，只使用合成数据，不读取实验数据，不降级普通 Python）。每个用例的
  输出写入 result.npz，经 worker_output 校验（float64、形状与期望一致、不允许对象/额外字段、拒绝
  无穷值），再与 expected 用 allclose(rtol, atol, equal_nan=True) 比较。
- 没有 tests/selftest.json 的工程没有数值测试：test_project 返回 state="not_run"，并列出实际完成的
  静态检查，不伪造通过。隔离不可用时返回 state="not_run"、error_code="isolation_unavailable" 与原因。
  失败时返回 state="failed"、error_code="test_failed" 和每个用例的精简原因（如插件异常类型/消息、
  超时、worker_output_bad_shape 等），供 Agent 修复后重测。
- 卡片上的测试状态只对应当前工程内容摘要：内容改变后旧测试结果不再沿用，显示为未测试。
""",
        (
            APIExample(
                "tests/selftest.json 示例",
                '''{
  "schema": 1,
  "entry": "tests/selftest.py",
  "function": "run",
  "timeout": 20,
  "tests": [
    {
      "name": "integrate_window",
      "inputs": {
        "x": [0.0, 1.0],
        "y": [0.0, 1.0],
        "data": [[1.0, 2.0], [3.0, 4.0]]
      },
      "params": {"low": 0.5, "high": 1.0},
      "expected": {"x": [0.0, 1.0], "y": [2.0, 4.0]}
    }
  ]
}''',
                language="json",
            ),
            APIExample(
                "tests/selftest.py 示例",
                '''import numpy as np


def run(inputs, params):
    data = np.asarray(inputs["data"], dtype=np.float64)
    y = np.asarray(inputs["y"], dtype=np.float64)
    mask = (y >= params["low"]) & (y <= params["high"])
    return {
        "x": np.asarray(inputs["x"], dtype=np.float64),
        "y": np.nansum(data[:, mask], axis=1),
    }
''',
            ),
        ),
    ),
    _section(
        "capabilities",
        "助手能做什么、插件可请求什么与当前不支持",
        (
            "capability", "capabilities", "inventory", "支持", "能力", "不支持", "助手",
            "插件可请求", "宿主操作", "三档", "能做什么", "空白视图", "限制",
        ),
        "三档对照：助手能直接操作、插件可请求宿主操作（含接口 7 create_axis_slices）与当前软件不支持项；完整清单见文档 plugin-capability-inventory.md。",
        r"""
三档口径（完整对照见仓库文档 docs/development/plugin-capability-inventory.md，该文档不随应用打包）：
1. 助手能直接操作：处理分析工具可查询工作区/页面/控件与轴信息，复制或切换视图（须遵守处理对象绑定，
   会改变当前显示页的切换须先经用户同意）、创建切片/积分/二阶导等结果页并提交，选区 EDC，操作控件，
   只读测量/预览，导出已登记的一维结果与插件生成的二维结果（plugin_map），调用已加载插件动作，
   查询/停止后台任务。助手不能新建空白视图（只能说明限制并征得同意后复制页面或使用已有页面占位），
   不能打开磁盘数据文件，不能替用户选择导出目录，不能操作绑定处理对象以外的页面。
2. 插件可请求宿主操作：插件只能通过 PluginHost 公开接口请求主程序执行，不能访问主窗口私有字段、
   直接操作 VTK 或修改原始强度。现有接口包括接口 1（上下文/刷新/通知/不透明度倍率）、接口 2
   （只读二维输入与后台分析，插件自算交回）、接口 3（派生结果、右键集成动作与设置）、接口 5
   （体数据入场/过渡/迁移叠加层）、接口 6（声明数值动作与后台数值任务，可由助手 list/describe/run）、
   接口 7（宿主执行的轴向切片）。
   - 接口 7 的宿主操作 create_axis_slices(page_id=None, *, planes=("xy", "xz", "yz"), show=True,
     trial=False)：插件清单须声明 api_version: 7 且 capabilities 包含 host_axis_slices；只接受
     当前活动数据源里当前显示的三维主页（page_id 为空取当前页；否则 not_current_page /
     inactive_source / not_3d_page），只冻结一次来源构造 XY/XZ/YZ 切片；满六格时结果仍登记到页面
     列表（view_opened=False、code=max_views）；show=False 只登记不切页；试用由主程序识别，不建页
     不写文件（回执 trial=True、registered=0、每张切片 registered=False）。回执字段：ok、status、
     code、message、plugin_id、plugin_version、trial、show、source_page_id、source_title、
     registered、slices、completed_planes、failed_planes、details；每张切片含 plane、page_id、
     title、view_opened、view_id、registered、code、message。详见 axis_slices_v7 章节。
   - 除上述能力外，界面的工作区与页面管理、控件读写、裁剪/置空、路径切片、去噪、导出与目录授权
     等功能没有对应的插件宿主操作；插件不能请求这些操作，也不能绕过主程序检查。
3. 当前软件不支持（助手和插件都做不到）：新建空白视图；打开磁盘数据文件（文件选择器只能由用户
   操作）；界面导出当前页数据、出版图、Blender 工程；助手导出内置二维结果页（轴切片、路径切片、
   axis_integral；export_map 只接受 plugin_map）；插件请求绑定以外的页面或替用户切换页面。
""",
    ),
    _section(
        "agent_tools",
        "制作工具与回执约定（Agent / 控制器）",
        (
            "tools", "工具", "query_plugin_api", "list_projects", "find_project",
            "read_project_file", "write_project_file", "delete_project_file", "diff_project",
            "check_project", "test_project", "load_project", "reload_project", "回执", "receipt",
        ),
        "插件制作模式提供给 Agent 的十一项工具、参数与回执字段；安装/导出只由用户操作。",
        r"""
插件制作模式的工具（由宿主控制器执行并返回精简回执；回执含工程 id、版本、内容摘要与状态/精简错误）：
- query_plugin_api(query?, section?)：检索本离线参考，返回匹配章节与短范例。
- list_projects()：列出制作目录中的全部作品（含未安装），只读清单与本地索引，不导入 Python。
- find_project(name)：按名称或 id 查找；返回全部匹配（唯一时给出所选）；找不到说明原因，
  不会自动创建同名替代。
- read_project_file(project_id, path)：读取当前工程内相对路径文本与文件摘要（作为后续写入的 baseline）。
- write_project_file(project_id, path, content, baseline, request_id, fix_of?)：按基线摘要写入相对路径；
  基线不匹配返回 error_code=conflict 与精简差异，不静默覆盖；不能写到 BandScope、安装目录或其他插件。
  创建新工程：工程不存在时，仅当 path="plugin.json" 且 baseline="" 时，content 必须是标准 plugin.json
  清单 JSON；宿主校验为合法标准清单后调用 ProjectStore.create 建工程并返回 created=true、project_id、
  version、digest（及 file_digest 作为后续 baseline），控制器据此绑定会话到新工程；清单缺口返回
  error_code=invalid_manifest 与具体原因。工程不存在时其他路径或非空 baseline 返回 not_found。
- delete_project_file(project_id, path, baseline?, request_id)：按基线删除工程内文件，历史修订可恢复。
- diff_project(project_id, path?)：显示当前工作内容相对上次成功修订（或指定文件）的精简差异。
- check_project(project_id)：静态检查清单、入口、语法、路径、链接、大小、依赖与宿主兼容性；不导入代码。
- test_project(project_id, request_id?)：在受限进程运行合成自测；隔离不可用返回 not_run；状态 passed/failed/not_run。
- load_project(project_id, request_id?)：检查必须通过且当前无运行中的同 ID 试用；绑定内容摘要后热加载，
  不安装、不导出、不碰正式登记表。用户确认由策略层在调用前完成。
- reload_project(project_id, request_id?)：仅当该 ID 有待续/运行中的试用记录；失败时宿主恢复上一版并如实报告。
已加载插件动作工具（分析模式）：list_plugin_actions()、describe_plugin_action(action_id)、
run_plugin_action(action_id, source_id?, page_id?, params?, request_id)——action_id 形如
plugin:<plugin_id>:<action_id>，前两者只返回声明不执行，后者返回宿主绑定/校验/结果引用回执。
仓库不随附声明 numeric_actions() 的插件，list_plugin_actions 开箱为空；安装或试用声明动作的
API 6/7 插件后才会出现。
""",
    ),
)

_BY_ID: Dict[str, APISection] = {section.id: section for section in SECTIONS}


def catalog() -> List[Dict[str, object]]:
    """所有章节的索引（id、标题、关键词与摘要），用于无查询时的总览。"""
    return [
        {
            "id": section.id,
            "title": section.title,
            "keywords": list(section.keywords),
            "summary": section.summary,
        }
        for section in SECTIONS
    ]


def section_ids() -> Tuple[str, ...]:
    return tuple(section.id for section in SECTIONS)


def get_section(identifier: str) -> Optional[APISection]:
    """按章节 id 或完整标题查找；不区分大小写。"""
    text = str(identifier or "").strip()
    if not text:
        return None
    if text in _BY_ID:
        return _BY_ID[text]
    folded = text.casefold()
    for section in SECTIONS:
        if section.title.casefold() == folded:
            return section
    return None


def _section_matches(section: APISection, text: str) -> bool:
    folded = text.casefold()
    haystacks = [section.id.casefold(), section.title.casefold(), section.summary.casefold()]
    haystacks.extend(keyword.casefold() for keyword in section.keywords)
    return any(folded in value or value in folded for value in haystacks if value)


def _tokens(query: str) -> List[str]:
    base = str(query or "").strip().casefold()
    if not base:
        return []
    tokens = [base]
    for part in base.replace("/", " ").replace(",", " ").split():
        if part and part not in tokens:
            tokens.append(part)
    return tokens


def _score(section: APISection, tokens: Sequence[str]) -> int:
    title = section.title.casefold()
    ident = section.id.casefold()
    keywords = [keyword.casefold() for keyword in section.keywords]
    summary = section.summary.casefold()
    body = section.body.casefold()
    examples = " ".join(
        example.title + " " + example.code for example in section.examples
    ).casefold()
    total = 0
    for token in tokens:
        weight = 0
        if token == ident:
            weight = 120
        elif token in keywords:
            weight = 70
        elif token in title:
            weight = 50
        elif token in summary:
            weight = 30
        else:
            if any(token in keyword for keyword in keywords):
                weight += 24
            if token in title:
                weight += 20
            if token in ident:
                weight += 12
            if token in summary:
                weight += 10
            if token in body:
                weight += 6
            if token in examples:
                weight += 3
        total += weight
    return total


def search(
    query: Optional[str] = None,
    section: Optional[str] = None,
    limit: int = 4,
) -> List[Dict[str, object]]:
    """按关键词与/或章节 id/标题检索；返回按相关度排序的章节字典。

    无查询且无章节时返回空列表（调用方可使用 catalog() 展示总览）。
    """
    text = str(query or "").strip()
    section_text = str(section or "").strip()
    if not text and not section_text:
        return []
    try:
        cap = max(1, min(6, int(limit)))
    except (TypeError, ValueError):
        cap = 4
    candidates: List[Tuple[int, APISection]] = list(enumerate(SECTIONS))
    if section_text:
        exact = get_section(section_text)
        if exact is not None:
            candidates = [(index, sec) for index, sec in candidates if sec.id == exact.id]
        else:
            matched = [
                (index, sec) for index, sec in candidates if _section_matches(sec, section_text)
            ]
            candidates = matched
        if not candidates:
            return []
    if not text:
        return [
            {**sec.to_dict(), "score": 0}
            for _index, sec in candidates[:cap]
        ]
    tokens = _tokens(text)
    scored: List[Tuple[int, int, APISection]] = []
    for index, sec in candidates:
        score = _score(sec, tokens)
        if score > 0:
            scored.append((score, index, sec))
    scored.sort(key=lambda item: (-item[0], item[1]))
    results: List[Dict[str, object]] = []
    for score, _index, sec in scored[:cap]:
        payload = sec.to_dict()
        payload["score"] = int(score)
        results.append(payload)
    return results
