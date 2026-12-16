"""Synthetic recipe inputs for the 1.x recipe-format tests (no host window, no OpenGL)."""
import copy
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, Optional

import numpy as np

from bandscope.core.analyzer_core import AnalyzerCore
from bandscope.core.data_scope import DataScopeDescriptor
from bandscope.core.view_recipe import FORMAT, ProvenanceStore, plain, state_digest


@dataclass
class _PageSpec:
    """1.x 配方文档的页面记录形状。

    与已退役的 ``bandscope.ui.result_workspace.AnalysisPageSpec`` 逐字段、逐默认值一致：
    ``asdict`` 出来的记录必须与旧宿主写出的完全相同，否则 ``state_digest`` 会变。
    """

    page_id: str
    title: str
    page_kind: str
    source_module: str
    params: Dict[str, Any] = field(default_factory=dict)
    activation_seq: int = 0
    closeable: bool = True
    source_page_id: Optional[str] = None
    source_title: Optional[str] = None
    data_scope_id: str = "full"
    #: 自动命名算出的底层默认名；``None`` 表示与 ``title`` 相同。
    auto_title: Optional[str] = None
    #: 用户是否改过名。
    title_overridden: bool = False
    #: 仅分组副本有值；普通页面仍按来源关系显示在原树中。
    group_id: Optional[str] = None

    def __post_init__(self):
        if self.page_kind == "time_integral":
            self.page_kind = "home"


def synthetic_npz(path, *, seed=0, descending=False):
    data = np.random.default_rng(seed).random((6, 7, 8, 3), dtype=np.float32)
    np.savez(path, sample=data, kx=np.linspace(-1, 1, 6), ky=np.linspace(-2, 2, 7),
             E=np.linspace(1, -1, 8) if descending else np.linspace(-1, 1, 8),
             time=np.array([-1.0, 0.0, 2.0]), axis_mapping_version=1,
             axis_order=np.array(["X", "Y", "E", "T"]))
    return data


def recipe_document(path, *, kind="home", params=None):
    core = AnalyzerCore()
    success, info = core.load_npz(str(path))
    if not success:
        raise AssertionError(info)
    source = core.source_identity.descriptor(core.source_layout)
    control = {"image": {"slider_time": {"minimum": 0, "maximum": 2, "value": 1},
                          "switch_flip": False, "switch_axes": True, "rotation_angle": 0.0},
               "data_process": {"s_t_low": {"value": 0}, "s_t_up": {"value": 2}},
               "render": {}, "denoise_detail": {}}
    home = _PageSpec("home", "原始视图", "home", "test", closeable=False,
                     params={"control_state": copy.deepcopy(control)})
    pages = [home]
    if kind != "home":
        pages.append(_PageSpec("target", "目标视图", kind, "test", source_page_id="home",
                               params={"control_state": copy.deepcopy(control), **(params or {})}))
    elif params:
        home.params.update(params)
    store = ProvenanceStore()
    records = []
    for page in pages:
        record = asdict(page)
        key = store.add(source, page.page_kind, page.params)
        record["recipe_id"] = key
        records.append(record)
    d = plain({"format": FORMAT, "schema_version": 1, "primary_source_id": source["source_id"],
               "sources": store.sources, "recipes": store.nodes, "pages": records,
               "home_page_id": "home", "target_page_id": pages[-1].page_id,
               "scopes": {"full": asdict(DataScopeDescriptor.full(core.raw_data.shape))},
               "environment": {"denoise_methods": [], "denoise_controls": {}},
               "view_state": {}, "publication": {}, "results": {}})
    d["state_digest"] = state_digest(d)
    return core, d
