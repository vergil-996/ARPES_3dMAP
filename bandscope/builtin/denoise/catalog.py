# -*- coding: utf-8 -*-
"""``builtin.denoise`` 的统一去噪方法目录（``ext.denoise_methods``）。

内置六种算法（高斯、中值、SG、小波、非局部均值、低秩 SVD）与第三方插件贡献的算法
全部通过同一目录发现、校验参数与执行，保留原有内置顺序与历史中文别名。
零 Qt 导入，可由管线、界面、持久化与 Agent 共用。
"""
from __future__ import annotations

import copy
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from bandscope.contracts.data import as_readonly
from bandscope.contracts.errors import BandScopeError, ErrorCode, StalePluginInstanceError
from bandscope.contracts.params import ParameterFieldSpec, ParameterSchema, ParameterValidationResult
from bandscope.contracts.services import EXT_DENOISE_METHODS
from bandscope.processing import denoise_config as config
from bandscope.processing.denoise_engines import DenoiseEngines

DENOISE_POINT_VERSION = "1.0"

BUILTIN_METHOD_IDS: Dict[str, str] = {
    config.GAUSSIAN_METHOD_NAME: "builtin.denoise:gaussian",
    config.MEDIAN_METHOD_NAME: "builtin.denoise:median",
    config.SG_METHOD_NAME: "builtin.denoise:sg",
    config.WAVELET_METHOD_NAME: "builtin.denoise:wavelet",
    config.NLM_METHOD_NAME: "builtin.denoise:nlmeans",
    config.LOW_RANK_METHOD_NAME: "builtin.denoise:low_rank",
    # 4D 跨帧
    config.GAUSSIAN_4D_METHOD_NAME: "builtin.denoise:gaussian_4d",
    config.MEDIAN_4D_METHOD_NAME: "builtin.denoise:median_4d",
    config.SG_4D_METHOD_NAME: "builtin.denoise:sg_4d",
    config.WAVELET_4D_METHOD_NAME: "builtin.denoise:wavelet_4d",
    config.LOW_RANK_4D_METHOD_NAME: "builtin.denoise:low_rank_4d",
    # 2D
    config.GAUSSIAN_2D_METHOD_NAME: "builtin.denoise:gaussian_2d",
    config.MEDIAN_2D_METHOD_NAME: "builtin.denoise:median_2d",
    config.SG_2D_METHOD_NAME: "builtin.denoise:sg_2d",
    config.WAVELET_2D_METHOD_NAME: "builtin.denoise:wavelet_2d",
    config.NLM_2D_METHOD_NAME: "builtin.denoise:nlmeans_2d",
    config.LOW_RANK_2D_METHOD_NAME: "builtin.denoise:low_rank_2d",
    # 1D
    config.GAUSSIAN_1D_METHOD_NAME: "builtin.denoise:gaussian_1d",
    config.MEDIAN_1D_METHOD_NAME: "builtin.denoise:median_1d",
    config.SG_1D_METHOD_NAME: "builtin.denoise:sg_1d",
    config.WAVELET_1D_METHOD_NAME: "builtin.denoise:wavelet_1d",
}
BUILTIN_ID_TO_NAME: Dict[str, str] = {v: k for k, v in BUILTIN_METHOD_IDS.items()}

BUILTIN_METHOD_ORDER: Tuple[str, ...] = (
    config.GAUSSIAN_METHOD_NAME,
    config.MEDIAN_METHOD_NAME,
    config.SG_METHOD_NAME,
    config.WAVELET_METHOD_NAME,
    config.NLM_METHOD_NAME,
    config.LOW_RANK_METHOD_NAME,
)

BUILTIN_METHOD_ORDER_4D: Tuple[str, ...] = (
    config.GAUSSIAN_4D_METHOD_NAME,
    config.MEDIAN_4D_METHOD_NAME,
    config.SG_4D_METHOD_NAME,
    config.WAVELET_4D_METHOD_NAME,
    config.LOW_RANK_4D_METHOD_NAME,
)

BUILTIN_METHOD_ORDER_2D: Tuple[str, ...] = (
    config.GAUSSIAN_2D_METHOD_NAME,
    config.MEDIAN_2D_METHOD_NAME,
    config.SG_2D_METHOD_NAME,
    config.WAVELET_2D_METHOD_NAME,
    config.NLM_2D_METHOD_NAME,
    config.LOW_RANK_2D_METHOD_NAME,
)

BUILTIN_METHOD_ORDER_1D: Tuple[str, ...] = (
    config.GAUSSIAN_1D_METHOD_NAME,
    config.MEDIAN_1D_METHOD_NAME,
    config.SG_1D_METHOD_NAME,
    config.WAVELET_1D_METHOD_NAME,
)

BUILTIN_ALL_METHOD_ORDER: Tuple[str, ...] = (
    BUILTIN_METHOD_ORDER
    + BUILTIN_METHOD_ORDER_4D
    + BUILTIN_METHOD_ORDER_2D
    + BUILTIN_METHOD_ORDER_1D
)

BUILTIN_METHOD_DETAILS: Dict[str, Tuple[str, str, str]] = {
    config.GAUSSIAN_METHOD_NAME: ("G", "Gaussian", "按轴抑制随机噪声"),
    config.MEDIAN_METHOD_NAME: ("M", "Median", "去除脉冲与孤立点"),
    config.SG_METHOD_NAME: ("SG", "Savitzky–Golay", "平滑曲线并保留峰形"),
    config.WAVELET_METHOD_NAME: ("W", "Wavelet", "抑制多尺度噪声"),
    config.NLM_METHOD_NAME: ("NLM", "Non-local means", "利用相似结构保留细节"),
    config.LOW_RANK_METHOD_NAME: ("SVD", "Low-rank SVD", "提取数据的主要结构"),
    # 4D 跨帧
    config.GAUSSIAN_4D_METHOD_NAME: ("G4D", "4D Gaussian", "沿 Kx/Ky/E/T 四轴联合平滑"),
    config.MEDIAN_4D_METHOD_NAME: ("M4D", "4D Median", "四维联合去除脉冲与孤立点"),
    config.SG_4D_METHOD_NAME: ("SG4D", "4D Savitzky–Golay", "沿时间或空间轴多项式平滑"),
    config.WAVELET_4D_METHOD_NAME: ("W4D", "4D Wavelet", "四维时空联合多尺度去噪"),
    config.LOW_RANK_4D_METHOD_NAME: ("SVD4", "4D Low-rank SVD", "提取主要时间动力学模态"),
    # 2D
    config.GAUSSIAN_2D_METHOD_NAME: ("G", "2D Gaussian", "按横纵两轴抑制二维噪声"),
    config.MEDIAN_2D_METHOD_NAME: ("M", "2D Median", "去除二维脉冲与孤立噪点"),
    config.SG_2D_METHOD_NAME: ("SG", "2D Savitzky–Golay", "沿横轴或纵轴多项式平滑"),
    config.WAVELET_2D_METHOD_NAME: ("W", "2D Wavelet", "抑制二维多尺度噪声"),
    config.NLM_2D_METHOD_NAME: ("NLM", "2D Non-local means", "利用相似二维图块保留细节"),
    config.LOW_RANK_2D_METHOD_NAME: ("SVD", "2D Low-rank SVD", "提取二维矩阵的主要结构"),
    # 1D
    config.GAUSSIAN_1D_METHOD_NAME: ("G", "1D Gaussian", "平滑一维曲线随机噪声"),
    config.MEDIAN_1D_METHOD_NAME: ("M", "1D Median", "去除一维曲线毛刺与孤立点"),
    config.SG_1D_METHOD_NAME: ("SG", "1D Savitzky–Golay", "平滑曲线并保留峰位与峰形"),
    config.WAVELET_1D_METHOD_NAME: ("W", "1D Wavelet", "抑制一维多尺度高频噪声"),
}


def _make_builtin_validator(canonical_name: str) -> Callable[[Mapping[str, Any], Optional[Tuple[int, ...]]], Mapping[str, Any]]:
    def _validate(params: Mapping[str, Any], data_shape: Optional[Tuple[int, ...]]) -> Mapping[str, Any]:
        # 即使无数据形状也要检查跨字段约束（如 SG polyorder < window_length）
        if canonical_name in (
            config.SG_METHOD_NAME,
            config.SG_1D_METHOD_NAME,
            config.SG_2D_METHOD_NAME,
            config.SG_4D_METHOD_NAME,
        ):
            win = int(params.get("window_length", 5))
            poly = int(params.get("polyorder", 2))
            if win < 3 or win % 2 == 0:
                raise ValueError(f"滑动窗口必须是不小于 3 的奇数，收到 {win}")
            if poly < 0 or poly >= win:
                raise ValueError(f"多项式阶数({poly})必须小于滑动窗口长度({win})")
        if data_shape is not None:
            DenoiseEngines.validate_method(canonical_name, dict(params), data_shape)
        return dict(params)

    return _validate


def _wavelet_fields() -> Tuple[ParameterFieldSpec, ...]:
    return (
        ParameterFieldSpec("wavelet", "小波基", "choice", default="db4", options=tuple((v, v) for v in config.WAVELET_OPTIONS), hint="PyWavelets 离散小波族"),
        ParameterFieldSpec("level", "分解层数", "int", default=3, min_value=1, max_value=6, step=1, hint="无量纲；有效上限由数据形状决定"),
        ParameterFieldSpec("threshold_rule", "阈值规则", "choice", default="universal", options=tuple((v, v) for v in config.THRESHOLD_RULE_OPTIONS), hint="通用阈值、SURE 或 Bayes 估计"),
        ParameterFieldSpec("threshold_mode", "阈值模式", "choice", default="soft", options=tuple((v, v) for v in config.THRESHOLD_MODE_OPTIONS), hint="soft 软阈值或 hard 硬阈值"),
        ParameterFieldSpec("strength", "阈值强度", "float", default=1.0, min_value=0.0, max_value=10.0, step=0.1, hint="无量纲；0 表示不收缩细节系数"),
        ParameterFieldSpec("noise_sigma", "噪声 σ", "float", default=0.0, min_value=0.0, max_value=1.0e9, step=0.01, hint="数据强度单位；0 表示由 MAD 自动估计"),
    )


def _nlm_fields() -> Tuple[ParameterFieldSpec, ...]:
    return (
        ParameterFieldSpec("patch_size", "相似块边长", "int", default=5, min_value=1, max_value=config.MAX_NLM_PATCH_SIZE, step=2, odd=True, hint="采样点，正奇数"),
        ParameterFieldSpec("patch_distance", "搜索半径", "int", default=3, min_value=1, max_value=config.MAX_NLM_PATCH_DISTANCE, step=1, hint="采样点，正整数"),
        ParameterFieldSpec("h_scale", "滤波倍率", "float", default=1.15, min_value=0.01, max_value=100.0, step=0.05, hint="无量纲；实际 h 为倍率乘以噪声 σ"),
        ParameterFieldSpec("noise_sigma", "噪声 σ", "float", default=0.0, min_value=0.0, max_value=1.0e9, step=0.01, hint="数据强度单位；0 表示自动估计"),
    )


def builtin_parameter_schema(canonical_name: str) -> ParameterSchema:
    """为所有内置 1D/2D/3D/4D 方法构造与界面无关的 ``ParameterSchema``。"""
    if canonical_name == config.GAUSSIAN_METHOD_NAME:
        fields = (
            ParameterFieldSpec("sigma_kx", "Kx 标准差", "float", default=1.0, min_value=0.0, max_value=20.0, step=0.1, hint="σ，采样点；0 表示不平滑该轴"),
            ParameterFieldSpec("sigma_ky", "Ky 标准差", "float", default=1.0, min_value=0.0, max_value=20.0, step=0.1, hint="σ，采样点；0 表示不平滑该轴"),
            ParameterFieldSpec("sigma_e", "E 标准差", "float", default=1.0, min_value=0.0, max_value=20.0, step=0.1, hint="σ，采样点；0 表示不平滑该轴"),
        )
    elif canonical_name == config.MEDIAN_METHOD_NAME:
        fields = (
            ParameterFieldSpec("size_kx", "Kx 窗口", "int", default=3, min_value=1, max_value=config.MAX_MEDIAN_SIZE, step=2, odd=True, hint="采样点，正奇数；1 表示不平滑该轴"),
            ParameterFieldSpec("size_ky", "Ky 窗口", "int", default=3, min_value=1, max_value=config.MAX_MEDIAN_SIZE, step=2, odd=True, hint="采样点，正奇数；1 表示不平滑该轴"),
            ParameterFieldSpec("size_e", "E 窗口", "int", default=3, min_value=1, max_value=config.MAX_MEDIAN_SIZE, step=2, odd=True, hint="采样点，正奇数；1 表示不平滑该轴"),
        )
    elif canonical_name == config.SG_METHOD_NAME:
        fields = (
            ParameterFieldSpec("window_length", "滑动窗口", "int", default=5, min_value=3, max_value=9999, step=2, odd=True, hint="采样点，不小于 3 的奇数"),
            ParameterFieldSpec("polyorder", "多项式阶数", "int", default=2, min_value=0, max_value=config.MAX_SG_POLYORDER, step=1, hint="无量纲，必须小于窗口长度"),
            ParameterFieldSpec("smoothing_axis", "滑动轴", "choice", default="e", options=(("E 轴", "e"), ("Kx 轴", "kx"), ("Ky 轴", "ky")), hint="沿所选采样轴执行局部多项式拟合"),
        )
    elif canonical_name == config.WAVELET_METHOD_NAME:
        fields = _wavelet_fields()
    elif canonical_name == config.NLM_METHOD_NAME:
        fields = _nlm_fields()
    elif canonical_name == config.LOW_RANK_METHOD_NAME:
        fields = (
            ParameterFieldSpec("rank", "保留秩", "int", default=3, min_value=1, max_value=9999, step=1, hint="无量纲；有效上限由每个时间帧的数据形状决定"),
        )
    # 4D 跨帧
    elif canonical_name == config.GAUSSIAN_4D_METHOD_NAME:
        fields = (
            ParameterFieldSpec("sigma_kx", "Kx 标准差", "float", default=1.0, min_value=0.0, max_value=20.0, step=0.1, hint="σ，采样点；0 表示不平滑该轴"),
            ParameterFieldSpec("sigma_ky", "Ky 标准差", "float", default=1.0, min_value=0.0, max_value=20.0, step=0.1, hint="σ，采样点；0 表示不平滑该轴"),
            ParameterFieldSpec("sigma_e", "E 标准差", "float", default=1.0, min_value=0.0, max_value=20.0, step=0.1, hint="σ，采样点；0 表示不平滑该轴"),
            ParameterFieldSpec("sigma_t", "T 标准差", "float", default=1.0, min_value=0.0, max_value=20.0, step=0.1, hint="扫描/时间轴 σ，采样点；0 表示不平滑该轴"),
        )
    elif canonical_name == config.MEDIAN_4D_METHOD_NAME:
        fields = (
            ParameterFieldSpec("size_kx", "Kx 窗口", "int", default=3, min_value=1, max_value=config.MAX_MEDIAN_SIZE, step=2, odd=True, hint="采样点，正奇数；1 表示不平滑该轴"),
            ParameterFieldSpec("size_ky", "Ky 窗口", "int", default=3, min_value=1, max_value=config.MAX_MEDIAN_SIZE, step=2, odd=True, hint="采样点，正奇数；1 表示不平滑该轴"),
            ParameterFieldSpec("size_e", "E 窗口", "int", default=3, min_value=1, max_value=config.MAX_MEDIAN_SIZE, step=2, odd=True, hint="采样点，正奇数；1 表示不平滑该轴"),
            ParameterFieldSpec("size_t", "T 窗口", "int", default=3, min_value=1, max_value=config.MAX_MEDIAN_SIZE, step=2, odd=True, hint="扫描/时间轴窗口，正奇数；1 表示不平滑该轴"),
        )
    elif canonical_name == config.SG_4D_METHOD_NAME:
        fields = (
            ParameterFieldSpec("window_length", "滑动窗口", "int", default=5, min_value=3, max_value=9999, step=2, odd=True, hint="采样点，不小于 3 的奇数"),
            ParameterFieldSpec("polyorder", "多项式阶数", "int", default=2, min_value=0, max_value=config.MAX_SG_POLYORDER, step=1, hint="无量纲，必须小于窗口长度"),
            ParameterFieldSpec("smoothing_axis", "滑动轴", "choice", default="t", options=(("T 轴", "t"), ("E 轴", "e"), ("Kx 轴", "kx"), ("Ky 轴", "ky")), hint="沿所选采样轴执行局部多项式拟合"),
        )
    elif canonical_name == config.WAVELET_4D_METHOD_NAME:
        fields = _wavelet_fields()
    elif canonical_name == config.LOW_RANK_4D_METHOD_NAME:
        fields = (
            ParameterFieldSpec("rank", "保留模态数", "int", default=3, min_value=1, max_value=9999, step=1, hint="无量纲；保留前 rank 个时间动力学模态"),
        )
    # 2D
    elif canonical_name == config.GAUSSIAN_2D_METHOD_NAME:
        fields = (
            ParameterFieldSpec("sigma_x", "横轴 (X) 标准差", "float", default=1.0, min_value=0.0, max_value=20.0, step=0.1, hint="σ，采样点；0 表示不平滑横轴"),
            ParameterFieldSpec("sigma_y", "纵轴 (Y) 标准差", "float", default=1.0, min_value=0.0, max_value=20.0, step=0.1, hint="σ，采样点；0 表示不平滑纵轴"),
        )
    elif canonical_name == config.MEDIAN_2D_METHOD_NAME:
        fields = (
            ParameterFieldSpec("size_x", "横轴 (X) 窗口", "int", default=3, min_value=1, max_value=config.MAX_MEDIAN_SIZE, step=2, odd=True, hint="采样点，正奇数；1 表示不平滑横轴"),
            ParameterFieldSpec("size_y", "纵轴 (Y) 窗口", "int", default=3, min_value=1, max_value=config.MAX_MEDIAN_SIZE, step=2, odd=True, hint="采样点，正奇数；1 表示不平滑纵轴"),
        )
    elif canonical_name == config.SG_2D_METHOD_NAME:
        fields = (
            ParameterFieldSpec("window_length", "滑动窗口", "int", default=5, min_value=3, max_value=9999, step=2, odd=True, hint="采样点，不小于 3 的奇数"),
            ParameterFieldSpec("polyorder", "多项式阶数", "int", default=2, min_value=0, max_value=config.MAX_SG_POLYORDER, step=1, hint="无量纲，必须小于窗口长度"),
            ParameterFieldSpec("smoothing_axis", "滑动轴", "choice", default="x", options=(("横轴 (X)", "x"), ("纵轴 (Y)", "y")), hint="沿当前二维图的横轴或纵轴执行多项式拟合"),
        )
    elif canonical_name == config.WAVELET_2D_METHOD_NAME:
        fields = _wavelet_fields()
    elif canonical_name == config.NLM_2D_METHOD_NAME:
        fields = _nlm_fields()
    elif canonical_name == config.LOW_RANK_2D_METHOD_NAME:
        fields = (
            ParameterFieldSpec("rank", "保留秩", "int", default=3, min_value=1, max_value=9999, step=1, hint="无量纲；有效上限由二维图行列数决定"),
        )
    # 1D
    elif canonical_name == config.GAUSSIAN_1D_METHOD_NAME:
        fields = (
            ParameterFieldSpec("sigma", "标准差 σ", "float", default=1.0, min_value=0.0, max_value=50.0, step=0.1, hint="σ，采样点；0 表示不平滑"),
        )
    elif canonical_name == config.MEDIAN_1D_METHOD_NAME:
        fields = (
            ParameterFieldSpec("size", "窗口长度", "int", default=3, min_value=1, max_value=config.MAX_MEDIAN_SIZE, step=2, odd=True, hint="采样点，正奇数；1 表示不平滑"),
        )
    elif canonical_name == config.SG_1D_METHOD_NAME:
        fields = (
            ParameterFieldSpec("window_length", "滑动窗口", "int", default=5, min_value=3, max_value=9999, step=2, odd=True, hint="采样点，不小于 3 的奇数"),
            ParameterFieldSpec("polyorder", "多项式阶数", "int", default=2, min_value=0, max_value=config.MAX_SG_POLYORDER, step=1, hint="无量纲，必须小于窗口长度"),
        )
    elif canonical_name == config.WAVELET_1D_METHOD_NAME:
        fields = _wavelet_fields()
    else:
        raise ValueError(f"未知内置去噪方法：{canonical_name!r}")
    return ParameterSchema(
        param_version="1",
        fields=fields,
        validator=_make_builtin_validator(canonical_name),
    )


def _coerce_parameter_schema(raw: Any, *, param_version: str = "1") -> ParameterSchema:
    if isinstance(raw, ParameterSchema):
        return raw
    if isinstance(raw, Mapping):
        raw_fields = raw.get("fields") or ()
        fields: List[ParameterFieldSpec] = []
        for item in raw_fields:
            if isinstance(item, ParameterFieldSpec):
                fields.append(item)
            elif isinstance(item, Mapping):
                raw_opts = item.get("options") or ()
                opts = tuple(
                    (str(o[0]), o[1]) if isinstance(o, (list, tuple)) and len(o) == 2 else (str(o), o)
                    for o in raw_opts
                )
                fields.append(
                    ParameterFieldSpec(
                        key=str(item["key"]),
                        label=str(item.get("label") or item["key"]),
                        kind=str(item.get("kind") or "float"),
                        default=item.get("default"),
                        min_value=item.get("min", item.get("min_value")),
                        max_value=item.get("max", item.get("max_value")),
                        step=item.get("step"),
                        odd=bool(item.get("odd", False)),
                        options=opts,
                        hint=str(item.get("hint") or ""),
                        unit=str(item.get("unit") or ""),
                        required=bool(item.get("required", True)),
                    )
                )
        validator = raw.get("validator") if callable(raw.get("validator")) else None
        migrator = raw.get("migrator") if callable(raw.get("migrator")) else None
        return ParameterSchema(
            param_version=str(raw.get("param_version") or param_version or "1"),
            fields=tuple(fields),
            validator=validator,
            migrator=migrator,
            allow_extra_keys=bool(raw.get("allow_extra_keys", not fields)),
        )
    return ParameterSchema(param_version=str(param_version or "1"), fields=(), allow_extra_keys=True)


@dataclass(frozen=True)
class DenoiseStepRequest:
    """传给去噪算法贡献的只读输入请求（数据数组与轴恒为只读）。"""

    array: np.ndarray
    params: Mapping[str, Any]
    axes: Tuple[Any, ...] = ()
    scan: Any = None
    frame_mode: str = "per_frame"
    source_id: str = ""
    data_generation: int = 0
    node_id: str = ""
    method_id: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "array", as_readonly(self.array))


@dataclass(frozen=True)
class DenoiseMethodEntry:
    """去噪目录中的单条算法描述（内置与外部算法使用同一结构）。"""

    method_id: str
    display_name: str
    badge: str
    english_name: str
    description: str
    owner_plugin_id: str
    version: str
    param_version: str
    applicable_dims: Tuple[str, ...]
    frame_mode: str  # "per_frame" | "cross_frame" | "both"
    schema: ParameterSchema
    is_builtin: bool = False
    available: bool = True
    unavailable_reason: str = ""
    custom_editor_factory: Optional[Any] = None
    order: int = 100
    aliases: Tuple[str, ...] = ()

    @property
    def legacy_name(self) -> str:
        return BUILTIN_ID_TO_NAME.get(self.method_id, self.display_name)

    def supports_ndim(self, ndim: int) -> bool:
        dims = {d.lower() for d in self.applicable_dims}
        if not dims:
            return ndim in (3, 4)
        if ndim == 1:
            return "1d" in dims
        if ndim == 2:
            return "2d" in dims
        if ndim == 3:
            return "3d" in dims
        if ndim == 4:
            return bool({"4d", "4d_per_frame", "4d_cross_frame"} & dims)
        return False

    def popup_section(self, page_dim: Optional[str], *, has_4d: bool = False) -> Optional[str]:
        """根据当前页面维度返回该算法在添加弹窗中所属的分区（'1d' / '2d' / '3d' / '4d' / None）。"""
        dim = str(page_dim or "").strip().lower()
        dims = {d.lower() for d in self.applicable_dims} if self.applicable_dims else {"3d", "4d_per_frame"}
        if not dim:
            return "3d"
        if dim == "1d":
            return "1d" if "1d" in dims else None
        if dim == "2d":
            return "2d" if "2d" in dims else None
        if dim == "3d":
            is_4d_only = bool({"4d", "4d_cross_frame"} & dims) and not bool({"3d", "4d_per_frame"} & dims)
            if is_4d_only:
                return "4d" if has_4d else None
            if bool({"3d", "4d_per_frame"} & dims):
                return "3d"
            return None
        if dim == "4d":
            if bool({"4d", "4d_cross_frame"} & dims):
                return "4d"
            if bool({"3d", "4d_per_frame"} & dims):
                return "3d"
            return None
        return None

    def summary_text(self, params: Mapping[str, Any]) -> str:
        if not isinstance(params, Mapping):
            return ""
        if self.is_builtin:
            name = self.legacy_name
            def _num(v):
                return f"{v:.6g}" if isinstance(v, float) else str(v)
            if name == config.GAUSSIAN_METHOD_NAME:
                return " · ".join(
                    f"{axis} σ{_num(params.get(key, 1.0))}"
                    for axis, key in (("Kx", "sigma_kx"), ("Ky", "sigma_ky"), ("E", "sigma_e"))
                )
            if name == config.GAUSSIAN_4D_METHOD_NAME:
                return " · ".join(
                    f"{axis} σ{_num(params.get(key, 1.0))}"
                    for axis, key in (("Kx", "sigma_kx"), ("Ky", "sigma_ky"), ("E", "sigma_e"), ("T", "sigma_t"))
                )
            if name == config.GAUSSIAN_2D_METHOD_NAME:
                return f"X σ{_num(params.get('sigma_x', 1.0))} · Y σ{_num(params.get('sigma_y', 1.0))}"
            if name == config.GAUSSIAN_1D_METHOD_NAME:
                return f"σ {_num(params.get('sigma', 1.0))}"
            if name == config.MEDIAN_METHOD_NAME:
                return " · ".join(
                    f"{axis} {_num(params.get(key, 3))}"
                    for axis, key in (("Kx", "size_kx"), ("Ky", "size_ky"), ("E", "size_e"))
                )
            if name == config.MEDIAN_4D_METHOD_NAME:
                return " · ".join(
                    f"{axis} {_num(params.get(key, 3))}"
                    for axis, key in (("Kx", "size_kx"), ("Ky", "size_ky"), ("E", "size_e"), ("T", "size_t"))
                )
            if name == config.MEDIAN_2D_METHOD_NAME:
                return f"X {_num(params.get('size_x', 3))} · Y {_num(params.get('size_y', 3))}"
            if name == config.MEDIAN_1D_METHOD_NAME:
                return f"窗口 {_num(params.get('size', 3))}"
            if name in (config.SG_METHOD_NAME, config.SG_4D_METHOD_NAME):
                axis = {"e": "E", "kx": "Kx", "ky": "Ky", "t": "T"}.get(
                    params.get("smoothing_axis", "e"), str(params.get("smoothing_axis", "e"))
                )
                return f"窗口 {params.get('window_length', 5)}  ·  {params.get('polyorder', 2)} 阶  ·  {axis} 轴"
            if name == config.SG_2D_METHOD_NAME:
                axis = {"x": "X", "y": "Y"}.get(
                    params.get("smoothing_axis", "x"), str(params.get("smoothing_axis", "x"))
                )
                return f"窗口 {params.get('window_length', 5)}  ·  {params.get('polyorder', 2)} 阶  ·  {axis} 轴"
            if name == config.SG_1D_METHOD_NAME:
                return f"窗口 {params.get('window_length', 5)}  ·  {params.get('polyorder', 2)} 阶"
            if name in (
                config.WAVELET_METHOD_NAME,
                config.WAVELET_1D_METHOD_NAME,
                config.WAVELET_2D_METHOD_NAME,
                config.WAVELET_4D_METHOD_NAME,
            ):
                ns = float(params.get("noise_sigma", 0.0) or 0.0)
                noise = "自动噪声" if ns == 0 else f"噪声 σ {_num(ns)}"
                return (
                    f"{params.get('wavelet', 'db4')}  ·  {params.get('level', 3)} 层  ·  "
                    f"{params.get('threshold_rule', 'universal')} / {params.get('threshold_mode', 'soft')}\n"
                    f"强度 {_num(params.get('strength', 1.0))}  ·  {noise}"
                )
            if name in (config.NLM_METHOD_NAME, config.NLM_2D_METHOD_NAME):
                ns = float(params.get("noise_sigma", 0.0) or 0.0)
                noise = "自动噪声" if ns == 0 else f"噪声 σ {_num(ns)}"
                return (
                    f"块 {params.get('patch_size', 5)}  ·  半径 {params.get('patch_distance', 3)}  ·  "
                    f"h × {_num(params.get('h_scale', 1.15))}\n{noise}"
                )
            if name == config.LOW_RANK_4D_METHOD_NAME:
                return f"保留模态 {params.get('rank', 3)}  ·  时空联合分解"
            if name == config.LOW_RANK_2D_METHOD_NAME:
                return f"保留秩 {params.get('rank', 3)}  ·  二维矩阵重构"
            return f"保留秩 {params.get('rank', 3)}  ·  每帧独立重构"
        # 外部方法通用摘要
        parts: List[str] = []
        if self.schema.fields:
            for spec in self.schema.fields[:4]:
                val = params.get(spec.key, spec.default)
                val_txt = f"{val:.6g}" if isinstance(val, float) else str(val)
                parts.append(f"{spec.label} {val_txt}")
        else:
            for k, v in list(params.items())[:4]:
                val_txt = f"{v:.6g}" if isinstance(v, float) else str(v)
                parts.append(f"{k}={val_txt}")
        prefix = " · ".join(parts) if parts else "默认参数"
        return f"{prefix} · {self.owner_plugin_id}"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "method_id": self.method_id,
            "display_name": self.display_name,
            "badge": self.badge,
            "english_name": self.english_name,
            "description": self.description,
            "owner_plugin_id": self.owner_plugin_id,
            "version": self.version,
            "param_version": self.param_version,
            "applicable_dims": list(self.applicable_dims),
            "frame_mode": self.frame_mode,
            "is_builtin": self.is_builtin,
            "available": self.available,
            "unavailable_reason": self.unavailable_reason,
            "has_custom_editor": self.custom_editor_factory is not None,
            "defaults": self.schema.defaults(),
            "parameters": self.schema.to_dict(),
            "parameters_json_schema": self.schema.to_json_schema(),
        }


def _make_builtin_handler(canonical_name: str) -> Callable[..., np.ndarray]:
    def _handler(request: DenoiseStepRequest, *, cancel: Any = None, progress: Any = None) -> np.ndarray:
        if cancel is not None and callable(getattr(cancel, "raise_if_cancelled", None)):
            cancel.raise_if_cancelled()
        arr = np.asarray(request.array)
        out = DenoiseEngines.apply_pipeline(
            arr, [{"label": canonical_name, "params": dict(request.params)}]
        )
        if cancel is not None and callable(getattr(cancel, "raise_if_cancelled", None)):
            cancel.raise_if_cancelled()
        return np.asarray(out, dtype=np.float32)

    return _handler


def _builtin_entries() -> Tuple[DenoiseMethodEntry, ...]:
    items: List[DenoiseMethodEntry] = []
    groups = (
        (BUILTIN_METHOD_ORDER, ("3d", "4d_per_frame"), "per_frame", 0),
        (BUILTIN_METHOD_ORDER_4D, ("4d_cross_frame",), "cross_frame", 10),
        (BUILTIN_METHOD_ORDER_2D, ("2d",), "2d", 20),
        (BUILTIN_METHOD_ORDER_1D, ("1d",), "1d", 30),
    )
    for group_names, dims, fmode, base_order in groups:
        for idx, canonical_name in enumerate(group_names):
            mid = BUILTIN_METHOD_IDS[canonical_name]
            badge, english, desc = BUILTIN_METHOD_DETAILS[canonical_name]
            aliases = tuple(
                alias
                for alias, target in config._METHOD_ALIAS_TO_CANONICAL.items()
                if target == canonical_name
            )
            items.append(
                DenoiseMethodEntry(
                    method_id=mid,
                    display_name=canonical_name,
                    badge=badge,
                    english_name=english,
                    description=desc,
                    owner_plugin_id="builtin.denoise",
                    version="1.0",
                    param_version="1",
                    applicable_dims=dims,
                    frame_mode=fmode,
                    schema=builtin_parameter_schema(canonical_name),
                    is_builtin=True,
                    available=True,
                    unavailable_reason="",
                    custom_editor_factory=None,
                    order=base_order + idx,
                    aliases=aliases,
                )
            )
    return tuple(items)


def _validate_step_output(output: Any, expected_shape: Tuple[int, ...], method_label: str) -> np.ndarray:
    """严格校验单步去噪输出：必须是数值数组且与输入完全同形。"""
    if output is None:
        raise BandScopeError(
            ErrorCode.OUTPUT_VALIDATION_FAILED,
            f"去噪算法 {method_label} 未返回数组结果。",
        )
    try:
        arr = np.asarray(output)
    except Exception as exc:
        raise BandScopeError(
            ErrorCode.OUTPUT_VALIDATION_FAILED,
            f"去噪算法 {method_label} 返回的结果无法转换为数组：{exc}",
        ) from exc
    if not np.issubdtype(arr.dtype, np.number) or arr.dtype == np.bool_:
        raise BandScopeError(
            ErrorCode.OUTPUT_VALIDATION_FAILED,
            f"去噪算法 {method_label} 输出必须为数值类型，收到 {arr.dtype}。",
        )
    if tuple(int(v) for v in arr.shape) != tuple(int(v) for v in expected_shape):
        raise BandScopeError(
            ErrorCode.OUTPUT_VALIDATION_FAILED,
            f"去噪算法 {method_label} 输出形状 {tuple(arr.shape)} 与输入形状 {tuple(expected_shape)} 不一致。",
        )
    out = np.ascontiguousarray(arr, dtype=np.float32)
    out.setflags(write=False)
    return out


class DenoiseMethodCatalog:
    """统一去噪方法目录：桥接 ``ctx.extensions`` (``ext.denoise_methods``) 与六种内置算法。"""

    def __init__(self, ctx: Any = None) -> None:
        self._ctx = ctx
        self._lock = threading.RLock()
        self._builtin_list = _builtin_entries()
        self._builtin_by_id = {item.method_id: item for item in self._builtin_list}
        self._listeners: List[Callable[[Mapping[str, Any]], None]] = []
        self._registered = False

    def register_with_kernel(self) -> None:
        """在 ``builtin.denoise.activate`` 时定义 ``ext.denoise_methods`` 并注册六种内置贡献。"""
        if self._ctx is None or self._registered:
            return
        ext = getattr(self._ctx, "extensions", None)
        if ext is None:
            return
        ext.define_point(
            EXT_DENOISE_METHODS,
            version=DENOISE_POINT_VERSION,
            description="去噪管线算法步骤（内置六种算法与外部算法共用）",
        )
        for entry in self._builtin_list:
            ext.register(
                EXT_DENOISE_METHODS,
                entry.method_id,
                _make_builtin_handler(entry.legacy_name),
                version=entry.version,
                accepts=">=1,<2",
                entry=entry.method_id.split(":", 1)[1],
                param_version=entry.param_version,
                display_name=entry.display_name,
                description=entry.description,
                applicable_dims=entry.applicable_dims,
                metadata={
                    "badge": entry.badge,
                    "english_name": entry.english_name,
                    "frame_mode": entry.frame_mode,
                    "schema": entry.schema,
                    "is_builtin": True,
                    "order": entry.order,
                },
            )
        ext.subscribe(EXT_DENOISE_METHODS, self._on_catalog_changed)
        self._registered = True

    def add_listener(self, callback: Callable[[Mapping[str, Any]], None]) -> Callable[[], None]:
        with self._lock:
            if callback not in self._listeners:
                self._listeners.append(callback)

        def remove() -> None:
            with self._lock:
                try:
                    self._listeners.remove(callback)
                except ValueError:
                    pass

        return remove

    def _on_catalog_changed(self, event: Mapping[str, Any]) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for cb in listeners:
            try:
                cb(dict(event))
            except Exception:
                pass

    def _external_entries(self) -> List[DenoiseMethodEntry]:
        if self._ctx is None:
            return []
        ext = getattr(self._ctx, "extensions", None)
        if ext is None:
            return []
        try:
            descriptors = ext.list(EXT_DENOISE_METHODS, available_only=False)
        except Exception:
            return []
        entries: List[DenoiseMethodEntry] = []
        for desc in descriptors:
            cid = str(getattr(desc, "contribution_id", "") or "")
            if not cid or cid in self._builtin_by_id:
                continue
            meta = dict(getattr(desc, "metadata", None) or {})
            schema = _coerce_parameter_schema(
                meta.get("schema"),
                param_version=str(getattr(desc, "param_version", "1") or "1"),
            )
            display = str(getattr(desc, "display_name", "") or meta.get("display_name") or cid)
            badge = str(meta.get("badge") or display[:3].upper() or "EXT")[:4]
            english = str(meta.get("english_name") or getattr(desc, "owner_plugin_id", "") or "Plugin")
            frame_mode = str(meta.get("frame_mode") or "per_frame")
            if frame_mode not in ("per_frame", "cross_frame", "both"):
                frame_mode = "per_frame"
            dims = tuple(getattr(desc, "applicable_dims", ()) or ("3d", "4d_per_frame"))
            editor_factory = meta.get("custom_editor_factory")
            if editor_factory is not None and not callable(editor_factory):
                editor_factory = None
            entries.append(
                DenoiseMethodEntry(
                    method_id=cid,
                    display_name=display,
                    badge=badge,
                    english_name=english,
                    description=str(getattr(desc, "description", "") or ""),
                    owner_plugin_id=str(getattr(desc, "owner_plugin_id", "") or ""),
                    version=str(getattr(desc, "version", "1.0") or "1.0"),
                    param_version=str(getattr(desc, "param_version", "1") or "1"),
                    applicable_dims=dims,
                    frame_mode=frame_mode,
                    schema=schema,
                    is_builtin=False,
                    available=bool(getattr(desc, "available", True)),
                    unavailable_reason=str(getattr(desc, "unavailable_reason", "") or ""),
                    custom_editor_factory=editor_factory,
                    order=int(meta.get("order", 200)),
                )
            )
        entries.sort(key=lambda item: (item.order, item.display_name, item.method_id))
        return entries

    def list_methods(
        self,
        *,
        available_only: bool = False,
        page_dim: Optional[str] = None,
        has_4d: bool = False,
    ) -> Tuple[DenoiseMethodEntry, ...]:
        """返回统一算法目录；指定 ``page_dim`` 时只返回适用于该维度的算法。"""
        items: List[DenoiseMethodEntry] = list(self._builtin_list) + self._external_entries()
        if available_only:
            items = [item for item in items if item.available]
        if page_dim is not None:
            items = [
                item
                for item in items
                if item.popup_section(page_dim, has_4d=has_4d) is not None
            ]
        return tuple(items)

    def grouped_methods_for_page(
        self,
        page_dim: Optional[str] = "3d",
        *,
        has_4d: bool = False,
        available_only: bool = False,
    ) -> Tuple[Tuple[DenoiseMethodEntry, ...], Tuple[DenoiseMethodEntry, ...]]:
        """返回 ``(主分区算法, 4D扩展分区算法)``，供弹窗以虚线分隔展示。"""
        items = self.list_methods(available_only=available_only)
        primary: List[DenoiseMethodEntry] = []
        extra_4d: List[DenoiseMethodEntry] = []
        for entry in items:
            section = entry.popup_section(page_dim, has_4d=has_4d)
            if section is None:
                continue
            if section == "4d" and str(page_dim or "").strip().lower() == "3d":
                extra_4d.append(entry)
            else:
                primary.append(entry)
        return tuple(primary), tuple(extra_4d)

    def get_method(self, identifier: Any) -> Optional[DenoiseMethodEntry]:
        """按稳定 method_id、旧中文名、历史别名或显示名解析算法条目。"""
        if not isinstance(identifier, str) or not identifier.strip():
            return None
        key = identifier.strip()
        if key in self._builtin_by_id:
            return self._builtin_by_id[key]
        # 旧中文名及历史别名迁移
        try:
            canonical = config.canonical_method_name(key)
            if canonical != "None" and canonical in BUILTIN_METHOD_IDS:
                return self._builtin_by_id[BUILTIN_METHOD_IDS[canonical]]
        except ValueError:
            pass
        externals = self._external_entries()
        for entry in externals:
            if entry.method_id == key:
                return entry
        matches = [entry for entry in externals if entry.display_name == key]
        if len(matches) == 1:
            return matches[0]
        return None

    def validate_params(
        self,
        entry: DenoiseMethodEntry,
        raw_params: Optional[Mapping[str, Any]],
        *,
        data_shape: Optional[Tuple[int, ...]] = None,
        source_version: Optional[str] = None,
    ) -> ParameterValidationResult:
        if data_shape is not None and not entry.supports_ndim(len(data_shape)):
            return ParameterValidationResult(
                ok=False,
                errors=(
                    f"算法 {entry.display_name} 不支持 {len(data_shape)}D 数据（支持：{', '.join(entry.applicable_dims)}）",
                ),
            )
        return entry.schema.validate(raw_params, data_shape=data_shape, source_version=source_version)

    def resolve_handle(self, entry: DenoiseMethodEntry) -> Any:
        """为外部或受控算法解析绑定到当前运行实例代次的调用句柄。"""
        if entry.is_builtin and (self._ctx is None or not self._registered):
            return None
        if self._ctx is None:
            return None
        ext = getattr(self._ctx, "extensions", None)
        if ext is None:
            return None
        return ext.resolve(EXT_DENOISE_METHODS, entry.method_id)

    def execute_step(
        self,
        entry: DenoiseMethodEntry,
        array: np.ndarray,
        params: Mapping[str, Any],
        *,
        handle: Any = None,
        axes: Tuple[Any, ...] = (),
        scan: Any = None,
        cancel: Any = None,
        progress: Any = None,
        source_id: str = "",
        data_generation: int = 0,
        node_id: str = "",
    ) -> np.ndarray:
        """以只读数组执行单步去噪，处理 3D / 4D 逐帧 / 4D 跨帧，并严格校验输出形状与数值类型。"""
        source = as_readonly(np.asarray(array))
        if not entry.supports_ndim(source.ndim):
            raise BandScopeError(
                ErrorCode.INVALID_PARAMS,
                f"去噪算法 {entry.display_name} 不支持 {source.ndim}D 数据。",
            )
        if cancel is not None and callable(getattr(cancel, "raise_if_cancelled", None)):
            cancel.raise_if_cancelled()

        if entry.is_builtin and handle is None:
            out = DenoiseEngines.apply_pipeline(
                source, [{"label": entry.legacy_name, "params": dict(params)}]
            )
            return _validate_step_output(out, source.shape, entry.display_name)

        active_handle = handle if handle is not None else self.resolve_handle(entry)
        if active_handle is None:
            raise StalePluginInstanceError(f"去噪算法 {entry.method_id} 句柄不可用。")

        # 4D 数据：若算法声明仅逐帧处理，则按帧循环调用并拼回 4D
        if source.ndim == 4 and entry.frame_mode == "per_frame" and "4d_cross_frame" not in entry.applicable_dims:
            n_frames = int(source.shape[3])
            frames: List[np.ndarray] = []
            for idx in range(n_frames):
                if cancel is not None and callable(getattr(cancel, "raise_if_cancelled", None)):
                    cancel.raise_if_cancelled()
                frame_in = as_readonly(source[..., idx])
                req = DenoiseStepRequest(
                    array=frame_in,
                    params=copy.deepcopy(dict(params)),
                    axes=tuple(axes),
                    scan=scan,
                    frame_mode="per_frame",
                    source_id=source_id,
                    data_generation=data_generation,
                    node_id=node_id,
                    method_id=entry.method_id,
                )
                frame_out = active_handle.invoke(req, cancel=cancel, progress=progress)
                validated = _validate_step_output(frame_out, frame_in.shape, entry.display_name)
                frames.append(validated)
            stacked = np.stack(frames, axis=3)
            return _validate_step_output(stacked, source.shape, entry.display_name)

        # 1D / 2D / 3D 或 4D 跨帧直接传入只读数组
        if source.ndim == 4:
            fmode = "cross_frame"
        elif source.ndim == 3:
            fmode = "3d"
        elif source.ndim == 2:
            fmode = "2d"
        else:
            fmode = "1d"
        req = DenoiseStepRequest(
            array=source,
            params=copy.deepcopy(dict(params)),
            axes=tuple(axes),
            scan=scan,
            frame_mode=fmode,
            source_id=source_id,
            data_generation=data_generation,
            node_id=node_id,
            method_id=entry.method_id,
        )
        raw_out = active_handle.invoke(req, cancel=cancel, progress=progress)
        return _validate_step_output(raw_out, source.shape, entry.display_name)


__all__ = [
    "BUILTIN_ALL_METHOD_ORDER",
    "BUILTIN_ID_TO_NAME",
    "BUILTIN_METHOD_DETAILS",
    "BUILTIN_METHOD_IDS",
    "BUILTIN_METHOD_ORDER",
    "BUILTIN_METHOD_ORDER_1D",
    "BUILTIN_METHOD_ORDER_2D",
    "BUILTIN_METHOD_ORDER_4D",
    "DENOISE_POINT_VERSION",
    "DenoiseMethodCatalog",
    "DenoiseMethodEntry",
    "DenoiseStepRequest",
    "builtin_parameter_schema",
]
