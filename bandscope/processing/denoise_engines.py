import os
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pywt
from scipy.ndimage import gaussian_filter, gaussian_filter1d, median_filter
from scipy.signal import savgol_filter
from skimage.restoration import denoise_nl_means, estimate_sigma

from bandscope.processing.denoise_config import (
    DEFAULT_GAUSSIAN_1D_PARAMS as CONFIG_DEFAULT_GAUSSIAN_1D_PARAMS,
    DEFAULT_GAUSSIAN_2D_PARAMS as CONFIG_DEFAULT_GAUSSIAN_2D_PARAMS,
    DEFAULT_GAUSSIAN_4D_PARAMS as CONFIG_DEFAULT_GAUSSIAN_4D_PARAMS,
    DEFAULT_GAUSSIAN_PARAMS as CONFIG_DEFAULT_GAUSSIAN_PARAMS,
    DEFAULT_LOW_RANK_2D_PARAMS as CONFIG_DEFAULT_LOW_RANK_2D_PARAMS,
    DEFAULT_LOW_RANK_4D_PARAMS as CONFIG_DEFAULT_LOW_RANK_4D_PARAMS,
    DEFAULT_LOW_RANK_PARAMS as CONFIG_DEFAULT_LOW_RANK_PARAMS,
    DEFAULT_MEDIAN_1D_PARAMS as CONFIG_DEFAULT_MEDIAN_1D_PARAMS,
    DEFAULT_MEDIAN_2D_PARAMS as CONFIG_DEFAULT_MEDIAN_2D_PARAMS,
    DEFAULT_MEDIAN_4D_PARAMS as CONFIG_DEFAULT_MEDIAN_4D_PARAMS,
    DEFAULT_MEDIAN_PARAMS as CONFIG_DEFAULT_MEDIAN_PARAMS,
    DEFAULT_NLMEANS_2D_PARAMS as CONFIG_DEFAULT_NLMEANS_2D_PARAMS,
    DEFAULT_NLMEANS_PARAMS as CONFIG_DEFAULT_NLMEANS_PARAMS,
    DEFAULT_SG_1D_PARAMS as CONFIG_DEFAULT_SG_1D_PARAMS,
    DEFAULT_SG_2D_PARAMS as CONFIG_DEFAULT_SG_2D_PARAMS,
    DEFAULT_SG_4D_PARAMS as CONFIG_DEFAULT_SG_4D_PARAMS,
    DEFAULT_SG_PARAMS as CONFIG_DEFAULT_SG_PARAMS,
    DEFAULT_WAVELET_1D_PARAMS as CONFIG_DEFAULT_WAVELET_1D_PARAMS,
    DEFAULT_WAVELET_2D_PARAMS as CONFIG_DEFAULT_WAVELET_2D_PARAMS,
    DEFAULT_WAVELET_4D_PARAMS as CONFIG_DEFAULT_WAVELET_4D_PARAMS,
    DEFAULT_WAVELET_PARAMS as CONFIG_DEFAULT_WAVELET_PARAMS,
    DENOISE_METHODS as CONFIG_DENOISE_METHODS,
    DENOISE_METHODS_1D as CONFIG_DENOISE_METHODS_1D,
    DENOISE_METHODS_2D as CONFIG_DENOISE_METHODS_2D,
    DENOISE_METHODS_4D as CONFIG_DENOISE_METHODS_4D,
    GAUSSIAN_1D_METHOD_NAME as CONFIG_GAUSSIAN_1D_METHOD_NAME,
    GAUSSIAN_2D_METHOD_NAME as CONFIG_GAUSSIAN_2D_METHOD_NAME,
    GAUSSIAN_4D_METHOD_NAME as CONFIG_GAUSSIAN_4D_METHOD_NAME,
    GAUSSIAN_METHOD_ALIASES as CONFIG_GAUSSIAN_METHOD_ALIASES,
    GAUSSIAN_METHOD_NAME as CONFIG_GAUSSIAN_METHOD_NAME,
    LOW_RANK_2D_METHOD_NAME as CONFIG_LOW_RANK_2D_METHOD_NAME,
    LOW_RANK_4D_METHOD_NAME as CONFIG_LOW_RANK_4D_METHOD_NAME,
    LOW_RANK_METHOD_ALIASES as CONFIG_LOW_RANK_METHOD_ALIASES,
    LOW_RANK_METHOD_NAME as CONFIG_LOW_RANK_METHOD_NAME,
    MAX_MEDIAN_SIZE as CONFIG_MAX_MEDIAN_SIZE,
    MAX_NLM_PATCH_DISTANCE as CONFIG_MAX_NLM_PATCH_DISTANCE,
    MAX_NLM_PATCH_SIZE as CONFIG_MAX_NLM_PATCH_SIZE,
    MAX_SG_POLYORDER as CONFIG_MAX_SG_POLYORDER,
    MEDIAN_1D_METHOD_NAME as CONFIG_MEDIAN_1D_METHOD_NAME,
    MEDIAN_2D_METHOD_NAME as CONFIG_MEDIAN_2D_METHOD_NAME,
    MEDIAN_4D_METHOD_NAME as CONFIG_MEDIAN_4D_METHOD_NAME,
    MEDIAN_METHOD_ALIASES as CONFIG_MEDIAN_METHOD_ALIASES,
    MEDIAN_METHOD_NAME as CONFIG_MEDIAN_METHOD_NAME,
    NLM_2D_METHOD_NAME as CONFIG_NLM_2D_METHOD_NAME,
    NLM_METHOD_ALIASES as CONFIG_NLM_METHOD_ALIASES,
    NLM_METHOD_NAME as CONFIG_NLM_METHOD_NAME,
    NLMEANS_METHOD_ALIASES as CONFIG_NLMEANS_METHOD_ALIASES,
    SG_1D_METHOD_NAME as CONFIG_SG_1D_METHOD_NAME,
    SG_2D_METHOD_NAME as CONFIG_SG_2D_METHOD_NAME,
    SG_4D_METHOD_NAME as CONFIG_SG_4D_METHOD_NAME,
    SG_METHOD_ALIASES as CONFIG_SG_METHOD_ALIASES,
    SG_METHOD_NAME as CONFIG_SG_METHOD_NAME,
    WAVELET_1D_METHOD_NAME as CONFIG_WAVELET_1D_METHOD_NAME,
    WAVELET_2D_METHOD_NAME as CONFIG_WAVELET_2D_METHOD_NAME,
    WAVELET_4D_METHOD_NAME as CONFIG_WAVELET_4D_METHOD_NAME,
    WAVELET_METHOD_ALIASES as CONFIG_WAVELET_METHOD_ALIASES,
    WAVELET_METHOD_NAME as CONFIG_WAVELET_METHOD_NAME,
    canonical_method_name,
)


class DenoiseEngines:
    GAUSSIAN_METHOD_NAME = CONFIG_GAUSSIAN_METHOD_NAME
    MEDIAN_METHOD_NAME = CONFIG_MEDIAN_METHOD_NAME
    SG_METHOD_NAME = CONFIG_SG_METHOD_NAME
    WAVELET_METHOD_NAME = CONFIG_WAVELET_METHOD_NAME
    NLM_METHOD_NAME = CONFIG_NLM_METHOD_NAME
    LOW_RANK_METHOD_NAME = CONFIG_LOW_RANK_METHOD_NAME
    GAUSSIAN_1D_METHOD_NAME = CONFIG_GAUSSIAN_1D_METHOD_NAME
    MEDIAN_1D_METHOD_NAME = CONFIG_MEDIAN_1D_METHOD_NAME
    SG_1D_METHOD_NAME = CONFIG_SG_1D_METHOD_NAME
    WAVELET_1D_METHOD_NAME = CONFIG_WAVELET_1D_METHOD_NAME
    GAUSSIAN_2D_METHOD_NAME = CONFIG_GAUSSIAN_2D_METHOD_NAME
    MEDIAN_2D_METHOD_NAME = CONFIG_MEDIAN_2D_METHOD_NAME
    SG_2D_METHOD_NAME = CONFIG_SG_2D_METHOD_NAME
    WAVELET_2D_METHOD_NAME = CONFIG_WAVELET_2D_METHOD_NAME
    NLM_2D_METHOD_NAME = CONFIG_NLM_2D_METHOD_NAME
    LOW_RANK_2D_METHOD_NAME = CONFIG_LOW_RANK_2D_METHOD_NAME
    GAUSSIAN_4D_METHOD_NAME = CONFIG_GAUSSIAN_4D_METHOD_NAME
    MEDIAN_4D_METHOD_NAME = CONFIG_MEDIAN_4D_METHOD_NAME
    SG_4D_METHOD_NAME = CONFIG_SG_4D_METHOD_NAME
    WAVELET_4D_METHOD_NAME = CONFIG_WAVELET_4D_METHOD_NAME
    LOW_RANK_4D_METHOD_NAME = CONFIG_LOW_RANK_4D_METHOD_NAME
    GAUSSIAN_METHOD_ALIASES = CONFIG_GAUSSIAN_METHOD_ALIASES
    MEDIAN_METHOD_ALIASES = CONFIG_MEDIAN_METHOD_ALIASES
    SG_METHOD_ALIASES = CONFIG_SG_METHOD_ALIASES
    WAVELET_METHOD_ALIASES = CONFIG_WAVELET_METHOD_ALIASES
    NLM_METHOD_ALIASES = CONFIG_NLM_METHOD_ALIASES
    NLMEANS_METHOD_ALIASES = CONFIG_NLMEANS_METHOD_ALIASES
    LOW_RANK_METHOD_ALIASES = CONFIG_LOW_RANK_METHOD_ALIASES
    DENOISE_METHODS = CONFIG_DENOISE_METHODS
    DENOISE_METHODS_1D = CONFIG_DENOISE_METHODS_1D
    DENOISE_METHODS_2D = CONFIG_DENOISE_METHODS_2D
    DENOISE_METHODS_4D = CONFIG_DENOISE_METHODS_4D
    MAX_MEDIAN_SIZE = CONFIG_MAX_MEDIAN_SIZE
    MAX_NLM_PATCH_SIZE = CONFIG_MAX_NLM_PATCH_SIZE
    MAX_NLM_PATCH_DISTANCE = CONFIG_MAX_NLM_PATCH_DISTANCE
    MAX_SG_POLYORDER = CONFIG_MAX_SG_POLYORDER
    DEFAULT_GAUSSIAN_PARAMS = CONFIG_DEFAULT_GAUSSIAN_PARAMS
    DEFAULT_MEDIAN_PARAMS = CONFIG_DEFAULT_MEDIAN_PARAMS
    DEFAULT_SG_PARAMS = CONFIG_DEFAULT_SG_PARAMS
    DEFAULT_WAVELET_PARAMS = CONFIG_DEFAULT_WAVELET_PARAMS
    DEFAULT_NLMEANS_PARAMS = CONFIG_DEFAULT_NLMEANS_PARAMS
    DEFAULT_LOW_RANK_PARAMS = CONFIG_DEFAULT_LOW_RANK_PARAMS
    DEFAULT_GAUSSIAN_1D_PARAMS = CONFIG_DEFAULT_GAUSSIAN_1D_PARAMS
    DEFAULT_MEDIAN_1D_PARAMS = CONFIG_DEFAULT_MEDIAN_1D_PARAMS
    DEFAULT_SG_1D_PARAMS = CONFIG_DEFAULT_SG_1D_PARAMS
    DEFAULT_WAVELET_1D_PARAMS = CONFIG_DEFAULT_WAVELET_1D_PARAMS
    DEFAULT_GAUSSIAN_2D_PARAMS = CONFIG_DEFAULT_GAUSSIAN_2D_PARAMS
    DEFAULT_MEDIAN_2D_PARAMS = CONFIG_DEFAULT_MEDIAN_2D_PARAMS
    DEFAULT_SG_2D_PARAMS = CONFIG_DEFAULT_SG_2D_PARAMS
    DEFAULT_WAVELET_2D_PARAMS = CONFIG_DEFAULT_WAVELET_2D_PARAMS
    DEFAULT_NLMEANS_2D_PARAMS = CONFIG_DEFAULT_NLMEANS_2D_PARAMS
    DEFAULT_LOW_RANK_2D_PARAMS = CONFIG_DEFAULT_LOW_RANK_2D_PARAMS
    DEFAULT_GAUSSIAN_4D_PARAMS = CONFIG_DEFAULT_GAUSSIAN_4D_PARAMS
    DEFAULT_MEDIAN_4D_PARAMS = CONFIG_DEFAULT_MEDIAN_4D_PARAMS
    DEFAULT_SG_4D_PARAMS = CONFIG_DEFAULT_SG_4D_PARAMS
    DEFAULT_WAVELET_4D_PARAMS = CONFIG_DEFAULT_WAVELET_4D_PARAMS
    DEFAULT_LOW_RANK_4D_PARAMS = CONFIG_DEFAULT_LOW_RANK_4D_PARAMS

    @staticmethod
    def _float_param(value, label, *, minimum=0.0, strict_minimum=False):
        if isinstance(value, (bool, np.bool_)):
            raise ValueError(f"{label}必须是数值。")
        try:
            result = float(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"{label}必须是数值。") from exc
        if not np.isfinite(result):
            raise ValueError(f"{label}必须是有限数值。")
        if strict_minimum and result <= minimum:
            raise ValueError(f"{label}必须大于 {minimum}。")
        if not strict_minimum and result < minimum:
            raise ValueError(f"{label}不能小于 {minimum}。")
        return result

    @staticmethod
    def _int_param(value, label, *, minimum=None, maximum=None):
        if isinstance(value, (bool, np.bool_)):
            raise ValueError(f"{label}必须是整数。")
        try:
            result = int(value)
            exact = float(value) == result
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"{label}必须是整数。") from exc
        if not exact:
            raise ValueError(f"{label}必须是整数。")
        if minimum is not None and result < minimum:
            raise ValueError(f"{label}不能小于 {minimum}。")
        if maximum is not None and result > maximum:
            raise ValueError(f"{label}不能大于 {maximum}。")
        return result

    @staticmethod
    def _validated_shape(shape, ndim=None, *, allowed_ndims=None):
        try:
            dimensions = tuple(shape)
        except TypeError as exc:
            raise ValueError("去噪数据形状必须是维度大小的序列。") from exc
        if ndim is not None and len(dimensions) != ndim:
            raise ValueError(f"去噪数据必须是 {ndim}D 数组。")
        if ndim is None:
            valid_ndims = tuple(allowed_ndims) if allowed_ndims is not None else (3, 4)
            if len(dimensions) not in valid_ndims:
                if valid_ndims == (3, 4):
                    raise ValueError("去噪数据必须是 [kx, ky, e] 3D 或 [kx, ky, e, t] 4D 数组。")
                labels = "/".join(f"{d}D" for d in valid_ndims)
                raise ValueError(f"去噪数据必须是 {labels} 数组，收到 {len(dimensions)}D。")
        if not dimensions:
            raise ValueError("去噪数据形状不能为空。")
        validated = tuple(
            DenoiseEngines._int_param(size, "数据轴长度", minimum=0)
            for size in dimensions
        )
        check_count = min(len(validated), 3) if len(validated) in (3, 4) else len(validated)
        if any(size <= 0 for size in validated[:check_count]):
            if len(validated) in (3, 4):
                raise ValueError("kx、ky、e 轴长度必须大于零。")
            raise ValueError("数据轴长度必须大于零。")
        return validated

    @staticmethod
    def _as_array(data, ndim=None, *, allowed_ndims=None):
        try:
            array = np.asarray(data, dtype=np.float32)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("去噪数据必须能转换为 float32 数值数组。") from exc
        DenoiseEngines._validated_shape(array.shape, ndim=ndim, allowed_ndims=allowed_ndims)
        return array

    @staticmethod
    def _merged_params(defaults, params, method_name):
        if params is None:
            params = {}
        if not isinstance(params, Mapping):
            raise ValueError(f"{method_name} 参数必须是键值映射。")
        unknown = set(params) - set(defaults)
        if unknown:
            names = ", ".join(sorted(repr(key) for key in unknown))
            raise ValueError(f"{method_name} 包含未知参数：{names}。")
        merged = dict(defaults)
        merged.update(params)
        return merged

    @staticmethod
    def _parse_method_spec(method_spec):
        if isinstance(method_spec, Mapping):
            method_name = (
                method_spec.get("label")
                or method_spec.get("method")
                or method_spec.get("name")
            )
            if method_name is None:
                raise ValueError("去噪方法规格缺少 label、method 或 name。")
            params = method_spec.get("params")
            return canonical_method_name(method_name), dict(params) if isinstance(params, Mapping) else params

        return canonical_method_name(method_spec), {}

    @staticmethod
    def _is_savgol_method(method_name):
        return isinstance(method_name, str) and method_name in DenoiseEngines.SG_METHOD_ALIASES

    @staticmethod
    def _is_wavelet_method(method_name):
        return isinstance(method_name, str) and method_name in DenoiseEngines.WAVELET_METHOD_ALIASES

    @staticmethod
    def _normalize_wavelet_params(params=None):
        merged = DenoiseEngines._merged_params(
            DenoiseEngines.DEFAULT_WAVELET_PARAMS,
            params,
            DenoiseEngines.WAVELET_METHOD_NAME,
        )
        wavelet = merged["wavelet"]
        if not isinstance(wavelet, str) or not wavelet.strip():
            raise ValueError("小波名称必须是非空字符串。")
        wavelet = wavelet.strip()
        try:
            pywt.Wavelet(wavelet)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"未知或不可用于离散分解的小波：{wavelet!r}。") from exc

        threshold_rule = merged["threshold_rule"]
        if not isinstance(threshold_rule, str):
            raise ValueError("小波阈值规则必须是 universal、sure 或 bayes。")
        threshold_rule = threshold_rule.strip().lower()
        if threshold_rule not in {"universal", "sure", "bayes"}:
            raise ValueError("小波阈值规则仅支持 universal、sure 或 bayes。")

        threshold_mode = merged["threshold_mode"]
        if not isinstance(threshold_mode, str):
            raise ValueError("小波阈值模式必须是 soft 或 hard。")
        threshold_mode = threshold_mode.strip().lower()
        if threshold_mode not in {"soft", "hard"}:
            raise ValueError("小波阈值模式仅支持 soft 或 hard。")

        return {
            "wavelet": wavelet,
            "level": DenoiseEngines._int_param(merged["level"], "小波分解层数", minimum=1),
            "threshold_rule": threshold_rule,
            "threshold_mode": threshold_mode,
            "strength": DenoiseEngines._float_param(merged["strength"], "小波阈值强度"),
            "noise_sigma": DenoiseEngines._float_param(
                merged["noise_sigma"], "小波噪声标准差"
            ),
        }

    @staticmethod
    def _method_allowed_ndims(canonical):
        if canonical == "None":
            return (1, 2, 3, 4)
        if canonical in DenoiseEngines.DENOISE_METHODS_1D:
            return (1,)
        if canonical in DenoiseEngines.DENOISE_METHODS_2D:
            return (2,)
        if canonical in DenoiseEngines.DENOISE_METHODS_4D:
            return (4,)
        return (3, 4)

    @staticmethod
    def _validated_method(method_name, params, shape):
        canonical = canonical_method_name(method_name)
        allowed = DenoiseEngines._method_allowed_ndims(canonical)
        shape = DenoiseEngines._validated_shape(shape, allowed_ndims=allowed)
        if canonical == "None":
            if params:
                raise ValueError("None 去噪方法不接受参数。")
            return canonical, {}

        defaults = {
            DenoiseEngines.GAUSSIAN_METHOD_NAME: DenoiseEngines.DEFAULT_GAUSSIAN_PARAMS,
            DenoiseEngines.MEDIAN_METHOD_NAME: DenoiseEngines.DEFAULT_MEDIAN_PARAMS,
            DenoiseEngines.SG_METHOD_NAME: DenoiseEngines.DEFAULT_SG_PARAMS,
            DenoiseEngines.WAVELET_METHOD_NAME: DenoiseEngines.DEFAULT_WAVELET_PARAMS,
            DenoiseEngines.NLM_METHOD_NAME: DenoiseEngines.DEFAULT_NLMEANS_PARAMS,
            DenoiseEngines.LOW_RANK_METHOD_NAME: DenoiseEngines.DEFAULT_LOW_RANK_PARAMS,
            DenoiseEngines.GAUSSIAN_1D_METHOD_NAME: DenoiseEngines.DEFAULT_GAUSSIAN_1D_PARAMS,
            DenoiseEngines.MEDIAN_1D_METHOD_NAME: DenoiseEngines.DEFAULT_MEDIAN_1D_PARAMS,
            DenoiseEngines.SG_1D_METHOD_NAME: DenoiseEngines.DEFAULT_SG_1D_PARAMS,
            DenoiseEngines.WAVELET_1D_METHOD_NAME: DenoiseEngines.DEFAULT_WAVELET_1D_PARAMS,
            DenoiseEngines.GAUSSIAN_2D_METHOD_NAME: DenoiseEngines.DEFAULT_GAUSSIAN_2D_PARAMS,
            DenoiseEngines.MEDIAN_2D_METHOD_NAME: DenoiseEngines.DEFAULT_MEDIAN_2D_PARAMS,
            DenoiseEngines.SG_2D_METHOD_NAME: DenoiseEngines.DEFAULT_SG_2D_PARAMS,
            DenoiseEngines.WAVELET_2D_METHOD_NAME: DenoiseEngines.DEFAULT_WAVELET_2D_PARAMS,
            DenoiseEngines.NLM_2D_METHOD_NAME: DenoiseEngines.DEFAULT_NLMEANS_2D_PARAMS,
            DenoiseEngines.LOW_RANK_2D_METHOD_NAME: DenoiseEngines.DEFAULT_LOW_RANK_2D_PARAMS,
            DenoiseEngines.GAUSSIAN_4D_METHOD_NAME: DenoiseEngines.DEFAULT_GAUSSIAN_4D_PARAMS,
            DenoiseEngines.MEDIAN_4D_METHOD_NAME: DenoiseEngines.DEFAULT_MEDIAN_4D_PARAMS,
            DenoiseEngines.SG_4D_METHOD_NAME: DenoiseEngines.DEFAULT_SG_4D_PARAMS,
            DenoiseEngines.WAVELET_4D_METHOD_NAME: DenoiseEngines.DEFAULT_WAVELET_4D_PARAMS,
            DenoiseEngines.LOW_RANK_4D_METHOD_NAME: DenoiseEngines.DEFAULT_LOW_RANK_4D_PARAMS,
        }[canonical]
        merged = DenoiseEngines._merged_params(defaults, params, canonical)

        if canonical in (
            DenoiseEngines.GAUSSIAN_METHOD_NAME,
            DenoiseEngines.GAUSSIAN_1D_METHOD_NAME,
            DenoiseEngines.GAUSSIAN_2D_METHOD_NAME,
            DenoiseEngines.GAUSSIAN_4D_METHOD_NAME,
        ):
            normalized = {
                key: DenoiseEngines._float_param(merged[key], f"高斯 {key}")
                for key in defaults
            }
        elif canonical in (
            DenoiseEngines.MEDIAN_METHOD_NAME,
            DenoiseEngines.MEDIAN_1D_METHOD_NAME,
            DenoiseEngines.MEDIAN_2D_METHOD_NAME,
            DenoiseEngines.MEDIAN_4D_METHOD_NAME,
        ):
            normalized = {
                key: DenoiseEngines._int_param(
                    merged[key],
                    f"中值 {key}",
                    minimum=1,
                    maximum=DenoiseEngines.MAX_MEDIAN_SIZE,
                )
                for key in defaults
            }
            for key, value in normalized.items():
                if value % 2 == 0:
                    raise ValueError(f"中值 {key} 必须为正奇数，1 表示关闭该轴。")
        elif canonical == DenoiseEngines.SG_METHOD_NAME:
            _axis, window_length, polyorder = DenoiseEngines._validated_savgol_params(
                shape,
                merged["window_length"],
                merged["polyorder"],
                merged["smoothing_axis"],
            )
            normalized = {
                "window_length": window_length,
                "polyorder": polyorder,
                "smoothing_axis": str(merged["smoothing_axis"]).strip().lower(),
            }
        elif canonical == DenoiseEngines.SG_1D_METHOD_NAME:
            window_length = DenoiseEngines._int_param(
                merged["window_length"], "Savitzky-Golay 滑动窗口长度", minimum=3
            )
            polyorder = DenoiseEngines._int_param(
                merged["polyorder"],
                "Savitzky-Golay 多项式阶数",
                minimum=0,
                maximum=DenoiseEngines.MAX_SG_POLYORDER,
            )
            if window_length % 2 == 0:
                raise ValueError("Savitzky-Golay 滑动窗口长度必须为奇数。")
            if window_length > int(shape[0]):
                raise ValueError(
                    f"Savitzky-Golay 滑动窗口长度 {window_length} 不能大于曲线长度 {shape[0]}。"
                )
            if polyorder >= window_length:
                raise ValueError("Savitzky-Golay 多项式阶数必须小于滑动窗口长度。")
            normalized = {
                "window_length": window_length,
                "polyorder": polyorder,
            }
        elif canonical == DenoiseEngines.SG_2D_METHOD_NAME:
            _axis, window_length, polyorder, axis_key = DenoiseEngines._validated_savgol_2d_params(
                shape,
                merged["window_length"],
                merged["polyorder"],
                merged["smoothing_axis"],
            )
            normalized = {
                "window_length": window_length,
                "polyorder": polyorder,
                "smoothing_axis": axis_key,
            }
        elif canonical == DenoiseEngines.SG_4D_METHOD_NAME:
            _axis, window_length, polyorder, axis_key = DenoiseEngines._validated_savgol_4d_params(
                shape,
                merged["window_length"],
                merged["polyorder"],
                merged["smoothing_axis"],
            )
            normalized = {
                "window_length": window_length,
                "polyorder": polyorder,
                "smoothing_axis": axis_key,
            }
        elif canonical in (
            DenoiseEngines.WAVELET_METHOD_NAME,
            DenoiseEngines.WAVELET_1D_METHOD_NAME,
            DenoiseEngines.WAVELET_2D_METHOD_NAME,
            DenoiseEngines.WAVELET_4D_METHOD_NAME,
        ):
            normalized = DenoiseEngines._normalize_wavelet_params(merged)
            if canonical == DenoiseEngines.WAVELET_1D_METHOD_NAME:
                target_shape = shape[:1]
                max_level = int(pywt.dwt_max_level(int(shape[0]), pywt.Wavelet(normalized["wavelet"]).dec_len))
            elif canonical == DenoiseEngines.WAVELET_2D_METHOD_NAME:
                target_shape = shape[:2]
                max_level = int(pywt.dwtn_max_level(target_shape, normalized["wavelet"]))
            elif canonical == DenoiseEngines.WAVELET_4D_METHOD_NAME:
                if int(shape[3]) <= 0:
                    raise ValueError("4D 小波去噪要求扫描轴长度大于零。")
                target_shape = shape[:4]
                max_level = int(pywt.dwtn_max_level(target_shape, normalized["wavelet"]))
            else:
                target_shape = shape[:3]
                max_level = int(pywt.dwtn_max_level(target_shape, normalized["wavelet"]))
            if normalized["level"] > max_level:
                raise ValueError(
                    f"小波分解层数 {normalized['level']} 超出数据形状 {target_shape} "
                    f"使用 {normalized['wavelet']} 小波时的可用上限 {max_level}。"
                )
        elif canonical in (
            DenoiseEngines.NLM_METHOD_NAME,
            DenoiseEngines.NLM_2D_METHOD_NAME,
        ):
            patch_size = DenoiseEngines._int_param(
                merged["patch_size"],
                "非局部均值 patch_size",
                minimum=1,
                maximum=DenoiseEngines.MAX_NLM_PATCH_SIZE,
            )
            if patch_size % 2 == 0:
                raise ValueError("非局部均值 patch_size 必须为正奇数。")
            normalized = {
                "patch_size": patch_size,
                "patch_distance": DenoiseEngines._int_param(
                    merged["patch_distance"],
                    "非局部均值 patch_distance",
                    minimum=1,
                    maximum=DenoiseEngines.MAX_NLM_PATCH_DISTANCE,
                ),
                "h_scale": DenoiseEngines._float_param(
                    merged["h_scale"], "非局部均值 h_scale", strict_minimum=True
                ),
                "noise_sigma": DenoiseEngines._float_param(
                    merged["noise_sigma"], "非局部均值 noise_sigma"
                ),
            }
        elif canonical == DenoiseEngines.LOW_RANK_2D_METHOD_NAME:
            rank_limit = min(int(shape[0]), int(shape[1]))
            normalized = {
                "rank": DenoiseEngines._int_param(
                    merged["rank"], "低秩重构秩", minimum=1, maximum=rank_limit
                )
            }
        elif canonical == DenoiseEngines.LOW_RANK_4D_METHOD_NAME:
            if int(shape[3]) <= 0:
                raise ValueError("4D 时空低秩 SVD 要求扫描轴长度大于零。")
            rank_limit = min(int(shape[0]) * int(shape[1]) * int(shape[2]), int(shape[3]))
            normalized = {
                "rank": DenoiseEngines._int_param(
                    merged["rank"], "时空低秩重构秩", minimum=1, maximum=rank_limit
                )
            }
        else:
            rank_limit = min(shape[0] * shape[1], shape[2])
            normalized = {
                "rank": DenoiseEngines._int_param(
                    merged["rank"], "低秩重构秩", minimum=1, maximum=rank_limit
                )
            }
        return canonical, normalized

    @staticmethod
    def validate_method(method_name, params, shape):
        DenoiseEngines._validated_method(method_name, params, shape)

    @staticmethod
    def apply_pipeline(data, methods, *, max_workers=None, allowed_ndims=None):
        if data is None:
            return None

        raw_methods = list(methods or ())
        if not raw_methods:
            source_data = DenoiseEngines._as_array(
                data, allowed_ndims=allowed_ndims if allowed_ndims is not None else (3, 4)
            )
            return source_data.copy()

        # 若全是传统 3D/None 方法，保持旧校验错误文案；否则放行 1D/2D/3D/4D
        parsed_specs = [DenoiseEngines._parse_method_spec(spec) for spec in raw_methods]
        has_non_3d = any(
            name in DenoiseEngines.DENOISE_METHODS_1D
            or name in DenoiseEngines.DENOISE_METHODS_2D
            or name in DenoiseEngines.DENOISE_METHODS_4D
            for name, _ in parsed_specs
        )
        effective_allowed = (
            allowed_ndims
            if allowed_ndims is not None
            else ((1, 2, 3, 4) if has_non_3d else (3, 4))
        )
        source_data = DenoiseEngines._as_array(data, allowed_ndims=effective_allowed)
        worker_count = max(1, int(max_workers or (os.cpu_count() or 1)))
        active_methods = []
        for method_name, params in parsed_specs:
            canonical, normalized = DenoiseEngines._validated_method(
                method_name, params, source_data.shape
            )
            if canonical != "None":
                active_methods.append((canonical, normalized))

        if not active_methods:
            return source_data.copy()

        processed_data = source_data
        for method_name, params in active_methods:
            if processed_data.ndim == 1:
                processed_data = DenoiseEngines.dispatch_1d(processed_data, method_name, params)
                continue
            if processed_data.ndim == 2:
                processed_data = DenoiseEngines.dispatch_2d(processed_data, method_name, params)
                continue
            if method_name in DenoiseEngines.DENOISE_METHODS_4D:
                processed_data = DenoiseEngines.dispatch_4d(processed_data, method_name, params)
                continue
            if method_name == DenoiseEngines.SG_METHOD_NAME and processed_data.ndim == 4:
                processed_data = DenoiseEngines.savitzky_golay_filter_4d(
                    processed_data,
                    **params,
                )
                continue

            if method_name == DenoiseEngines.WAVELET_METHOD_NAME and processed_data.ndim == 4:
                processed_data = DenoiseEngines.wavelet_denoise_4d(
                    processed_data,
                    max_workers=worker_count,
                    **params,
                )
                continue

            if processed_data.ndim == 4:
                output = np.empty(processed_data.shape, dtype=np.float32)
                for frame_index in range(processed_data.shape[-1]):
                    output[..., frame_index] = DenoiseEngines.dispatch(
                        processed_data[..., frame_index], method_name, params
                    )
                processed_data = output
            else:
                processed_data = DenoiseEngines.dispatch(processed_data, method_name, params)

        processed_data = processed_data.astype(np.float32, copy=False)
        if np.shares_memory(processed_data, source_data):
            processed_data = processed_data.copy()
        return processed_data

    @staticmethod
    def dispatch(data_3d, method, params=None):
        frame = DenoiseEngines._as_array(data_3d, ndim=3)
        method_name, normalized = DenoiseEngines._validated_method(method, params, frame.shape)

        if method_name == "None":
            return frame.copy()
        if method_name == DenoiseEngines.GAUSSIAN_METHOD_NAME:
            return DenoiseEngines.gaussian_filter_3d(frame, **normalized)
        if method_name == DenoiseEngines.MEDIAN_METHOD_NAME:
            return DenoiseEngines.median_filter_3d(frame, **normalized)
        if method_name == DenoiseEngines.SG_METHOD_NAME:
            return DenoiseEngines.savitzky_golay_filter_3d(frame, **normalized)
        if method_name == DenoiseEngines.WAVELET_METHOD_NAME:
            return DenoiseEngines.wavelet_denoise_3d(frame, **normalized)
        if method_name == DenoiseEngines.NLM_METHOD_NAME:
            return DenoiseEngines.nlmeans_denoise_3d(frame, **normalized)
        if method_name == DenoiseEngines.LOW_RANK_METHOD_NAME:
            return DenoiseEngines.low_rank_svd_3d(frame, **normalized)
        raise ValueError(f"未知去噪方法：{method!r}。")

    @staticmethod
    def gaussian_filter_3d(data_3d, sigma_kx=1.0, sigma_ky=1.0, sigma_e=1.0):
        frame = DenoiseEngines._as_array(data_3d, ndim=3)
        _method, params = DenoiseEngines._validated_method(
            DenoiseEngines.GAUSSIAN_METHOD_NAME,
            {"sigma_kx": sigma_kx, "sigma_ky": sigma_ky, "sigma_e": sigma_e},
            frame.shape,
        )
        filtered = gaussian_filter(
            frame,
            sigma=(params["sigma_kx"], params["sigma_ky"], params["sigma_e"]),
            mode="reflect",
        )
        return np.asarray(filtered, dtype=np.float32)

    @staticmethod
    def median_filter_3d(data_3d, size_kx=3, size_ky=3, size_e=3):
        frame = DenoiseEngines._as_array(data_3d, ndim=3)
        _method, params = DenoiseEngines._validated_method(
            DenoiseEngines.MEDIAN_METHOD_NAME,
            {"size_kx": size_kx, "size_ky": size_ky, "size_e": size_e},
            frame.shape,
        )
        filtered = median_filter(
            frame,
            size=(params["size_kx"], params["size_ky"], params["size_e"]),
            mode="reflect",
        )
        return np.asarray(filtered, dtype=np.float32)

    @staticmethod
    def savitzky_golay_filter_3d(data_3d, window_length=5, polyorder=2, smoothing_axis="e"):
        frame = DenoiseEngines._as_array(data_3d, ndim=3)
        axis_index, window_length, polyorder = DenoiseEngines._validated_savgol_params(
            frame.shape,
            window_length,
            polyorder,
            smoothing_axis,
        )
        filtered = savgol_filter(
            frame,
            window_length=window_length,
            polyorder=polyorder,
            axis=axis_index,
            mode="interp",
        )
        return np.asarray(filtered, dtype=np.float32)

    @staticmethod
    def _validated_savgol_params(shape, window_length=5, polyorder=2, smoothing_axis="e"):
        shape = DenoiseEngines._validated_shape(shape)
        axis_aliases = {
            "e": 2,
            "energy": 2,
            "kx": 0,
            "ky": 1,
        }
        axis_key = str(smoothing_axis).strip().lower()
        if axis_key not in axis_aliases:
            raise ValueError("Savitzky-Golay 平滑轴仅支持 kx、ky 或 e。")
        axis_index = axis_aliases[axis_key]
        axis_size = int(shape[axis_index])

        window_length = DenoiseEngines._int_param(
            window_length, "Savitzky-Golay 滑动窗口长度", minimum=3
        )
        polyorder = DenoiseEngines._int_param(
            polyorder,
            "Savitzky-Golay 多项式阶数",
            minimum=0,
            maximum=DenoiseEngines.MAX_SG_POLYORDER,
        )
        if window_length % 2 == 0:
            raise ValueError("Savitzky-Golay 滑动窗口长度必须为奇数。")
        if window_length > axis_size:
            axis_label = {0: "Kx 轴", 1: "Ky 轴", 2: "E 轴"}[axis_index]
            raise ValueError(
                f"Savitzky-Golay 滑动窗口长度 {window_length} 不能大于{axis_label}长度 {axis_size}。"
            )
        if polyorder >= window_length:
            raise ValueError("Savitzky-Golay 多项式阶数必须小于滑动窗口长度。")
        return axis_index, window_length, polyorder

    @staticmethod
    def savitzky_golay_filter_4d(data_4d, window_length=5, polyorder=2, smoothing_axis="e"):
        data_4d = DenoiseEngines._as_array(data_4d, ndim=4)
        axis_index, window_length, polyorder = DenoiseEngines._validated_savgol_params(
            data_4d.shape,
            window_length,
            polyorder,
            smoothing_axis,
        )
        if data_4d.shape[-1] == 0:
            return data_4d.copy()
        filtered = savgol_filter(
            data_4d,
            window_length=window_length,
            polyorder=polyorder,
            axis=axis_index,
            mode="interp",
        )
        return np.asarray(filtered, dtype=np.float32)

    @staticmethod
    def _estimate_wavelet_noise_sigma(values):
        flat_values = np.asarray(values, dtype=np.float64).ravel()
        if flat_values.size == 0:
            return 0.0
        median = float(np.median(flat_values))
        mad = float(np.median(np.abs(flat_values - median)))
        return mad / 0.6744897501960817

    @staticmethod
    def _compute_wavelet_threshold(values, strength, threshold_rule, noise_sigma=None):
        flat_values = np.asarray(values, dtype=np.float64).ravel()
        if flat_values.size == 0:
            return 0.0
        strength = DenoiseEngines._float_param(strength, "小波阈值强度")
        if noise_sigma is None:
            sigma = DenoiseEngines._estimate_wavelet_noise_sigma(flat_values)
        else:
            sigma = DenoiseEngines._float_param(noise_sigma, "小波噪声标准差")
            if sigma == 0.0:
                sigma = DenoiseEngines._estimate_wavelet_noise_sigma(flat_values)
        if not np.isfinite(sigma):
            raise ValueError("小波噪声标准差估计不是有限数值。")
        if sigma <= 0.0 or strength == 0.0:
            return 0.0

        if threshold_rule == "universal":
            return float(strength * sigma * np.sqrt(2.0 * np.log(flat_values.size)))

        if threshold_rule == "sure":
            normalized_sq = np.sort((flat_values / sigma) ** 2)
            count = normalized_sq.size
            indices = np.arange(1, count + 1, dtype=np.float64)
            cumulative = np.cumsum(normalized_sq)
            risks = (
                count - 2.0 * indices + cumulative + (count - indices) * normalized_sq
            ) / count
            best_index = int(np.argmin(risks))
            return float(strength * sigma * np.sqrt(normalized_sq[best_index]))

        if threshold_rule == "bayes":
            sigma_y_sq = float(np.var(flat_values))
            sigma_x_sq = max(sigma_y_sq - sigma ** 2, 0.0)
            if sigma_x_sq <= 0.0:
                return float("inf")
            return float(strength * (sigma ** 2) / np.sqrt(sigma_x_sq))

        raise ValueError("小波阈值规则仅支持 universal、sure 或 bayes。")

    @staticmethod
    def wavelet_denoise_3d(
        data_3d,
        wavelet="db4",
        level=3,
        threshold_rule="universal",
        threshold_mode="soft",
        strength=1.0,
        noise_sigma=0.0,
    ):
        frame = DenoiseEngines._as_array(data_3d, ndim=3)
        _method, params = DenoiseEngines._validated_method(
            DenoiseEngines.WAVELET_METHOD_NAME,
            {
                "wavelet": wavelet,
                "level": level,
                "threshold_rule": threshold_rule,
                "threshold_mode": threshold_mode,
                "strength": strength,
                "noise_sigma": noise_sigma,
            },
            frame.shape,
        )
        coeffs = pywt.wavedecn(
            frame,
            wavelet=params["wavelet"],
            level=params["level"],
        )
        if len(coeffs) <= 1:
            return frame.copy()

        finest_detail_dict = coeffs[-1]
        finest_arrays = [
            np.asarray(values, dtype=np.float64).ravel()
            for values in finest_detail_dict.values()
            if np.asarray(values).size > 0
        ]
        if not finest_arrays:
            return frame.copy()

        sigma = params["noise_sigma"]
        if sigma == 0.0:
            sigma = DenoiseEngines._estimate_wavelet_noise_sigma(
                np.concatenate(finest_arrays)
            )
        if not np.isfinite(sigma):
            raise ValueError("小波噪声标准差估计不是有限数值。")
        if sigma <= 0.0 or params["strength"] == 0.0:
            return frame.copy()

        universal_threshold = None
        if params["threshold_rule"] == "universal":
            universal_threshold = float(
                params["strength"]
                * sigma
                * np.sqrt(2.0 * np.log(frame.size))
            )

        new_coeffs = [coeffs[0]]
        for detail_dict in coeffs[1:]:
            thresholded_detail = {}
            for key, values in detail_dict.items():
                if universal_threshold is None:
                    threshold = DenoiseEngines._compute_wavelet_threshold(
                        values,
                        params["strength"],
                        params["threshold_rule"],
                        noise_sigma=sigma,
                    )
                else:
                    threshold = universal_threshold
                thresholded_detail[key] = pywt.threshold(
                    values,
                    value=threshold,
                    mode=params["threshold_mode"],
                )
            new_coeffs.append(thresholded_detail)

        reconstructed = pywt.waverecn(
            new_coeffs,
            wavelet=params["wavelet"],
        )
        slices = tuple(slice(0, axis_size) for axis_size in frame.shape)
        return np.asarray(reconstructed[slices], dtype=np.float32)

    @staticmethod
    def wavelet_denoise_4d(
        data_4d,
        wavelet="db4",
        level=3,
        threshold_rule="universal",
        threshold_mode="soft",
        strength=1.0,
        noise_sigma=0.0,
        max_workers=None,
    ):
        data_4d = DenoiseEngines._as_array(data_4d, ndim=4)
        _method, params = DenoiseEngines._validated_method(
            DenoiseEngines.WAVELET_METHOD_NAME,
            {
                "wavelet": wavelet,
                "level": level,
                "threshold_rule": threshold_rule,
                "threshold_mode": threshold_mode,
                "strength": strength,
                "noise_sigma": noise_sigma,
            },
            data_4d.shape,
        )
        frame_count = data_4d.shape[-1]
        if frame_count == 0:
            return data_4d.copy()

        workers = max(1, min(int(max_workers or (os.cpu_count() or 1)), frame_count, 4))

        def denoise_frame(frame_index):
            return DenoiseEngines.wavelet_denoise_3d(
                data_4d[..., frame_index],
                **params,
            )

        output = np.empty(data_4d.shape, dtype=np.float32)
        if workers == 1:
            for frame_index in range(frame_count):
                output[..., frame_index] = denoise_frame(frame_index)
            return output

        with ThreadPoolExecutor(max_workers=workers) as executor:
            for frame_index, frame in enumerate(executor.map(denoise_frame, range(frame_count))):
                output[..., frame_index] = frame
        return output

    @staticmethod
    def nlmeans_denoise_3d(
        data_3d,
        patch_size=5,
        patch_distance=3,
        h_scale=1.15,
        noise_sigma=0.0,
    ):
        frame = DenoiseEngines._as_array(data_3d, ndim=3)
        _method, params = DenoiseEngines._validated_method(
            DenoiseEngines.NLM_METHOD_NAME,
            {
                "patch_size": patch_size,
                "patch_distance": patch_distance,
                "h_scale": h_scale,
                "noise_sigma": noise_sigma,
            },
            frame.shape,
        )
        sigma = params["noise_sigma"]
        if sigma == 0.0 and np.all(frame == frame.flat[0]):
            return frame.copy()
        if sigma == 0.0:
            sigma = float(np.mean(estimate_sigma(frame)))
        if not np.isfinite(sigma) or sigma < 0.0:
            raise ValueError("非局部均值噪声标准差估计必须为非负有限数值。")
        if sigma == 0.0:
            return frame.copy()

        filtered = denoise_nl_means(
            frame,
            patch_size=params["patch_size"],
            patch_distance=params["patch_distance"],
            h=params["h_scale"] * sigma,
            sigma=sigma,
            preserve_range=True,
            fast_mode=True,
        )
        return np.asarray(filtered, dtype=np.float32)

    @staticmethod
    def low_rank_svd_3d(data_3d, rank=3):
        frame = DenoiseEngines._as_array(data_3d, ndim=3)
        _method, params = DenoiseEngines._validated_method(
            DenoiseEngines.LOW_RANK_METHOD_NAME,
            {"rank": rank},
            frame.shape,
        )
        rank = params["rank"]
        matrix = frame.reshape(frame.shape[0] * frame.shape[1], frame.shape[2]).astype(
            np.float64, copy=False
        )
        row_count, column_count = matrix.shape
        if rank == min(row_count, column_count):
            return frame.copy()

        if row_count <= column_count:
            gram = matrix @ matrix.T
            _eigenvalues, eigenvectors = np.linalg.eigh(gram)
            basis = eigenvectors[:, -rank:]
            reconstructed = basis @ (basis.T @ matrix)
        else:
            gram = matrix.T @ matrix
            _eigenvalues, eigenvectors = np.linalg.eigh(gram)
            basis = eigenvectors[:, -rank:]
            reconstructed = (matrix @ basis) @ basis.T
        return np.asarray(reconstructed.reshape(frame.shape), dtype=np.float32)

    # ------------------------------------------------------------------ NaN 安全辅助
    @staticmethod
    def _fill_nonfinite(array):
        arr = np.asarray(array, dtype=np.float32)
        finite = np.isfinite(arr)
        if bool(finite.all()):
            return arr, None
        if not bool(finite.any()):
            return np.zeros_like(arr, dtype=np.float32), finite
        fill_value = float(np.nanmedian(arr[finite]))
        filled = np.where(finite, arr, np.float32(fill_value))
        return np.asarray(filled, dtype=np.float32), finite

    # ------------------------------------------------------------------ 1D 去噪算法
    @staticmethod
    def dispatch_1d(data_1d, method, params=None):
        curve = DenoiseEngines._as_array(data_1d, ndim=1)
        method_name, normalized = DenoiseEngines._validated_method(method, params, curve.shape)
        if method_name == "None":
            return curve.copy()
        if method_name == DenoiseEngines.GAUSSIAN_1D_METHOD_NAME:
            return DenoiseEngines.gaussian_filter_1d(curve, **normalized)
        if method_name == DenoiseEngines.MEDIAN_1D_METHOD_NAME:
            return DenoiseEngines.median_filter_1d(curve, **normalized)
        if method_name == DenoiseEngines.SG_1D_METHOD_NAME:
            return DenoiseEngines.savitzky_golay_filter_1d(curve, **normalized)
        if method_name == DenoiseEngines.WAVELET_1D_METHOD_NAME:
            return DenoiseEngines.wavelet_denoise_1d(curve, **normalized)
        raise ValueError(f"不支持的 1D 去噪方法：{method!r}。")

    @staticmethod
    def gaussian_filter_1d(data_1d, sigma=1.0):
        curve = DenoiseEngines._as_array(data_1d, ndim=1)
        _method, params = DenoiseEngines._validated_method(
            DenoiseEngines.GAUSSIAN_1D_METHOD_NAME,
            {"sigma": sigma},
            curve.shape,
        )
        if params["sigma"] == 0.0:
            return curve.copy()
        finite = np.isfinite(curve)
        if bool(finite.all()):
            filtered = gaussian_filter1d(curve, sigma=params["sigma"], mode="reflect")
            return np.asarray(filtered, dtype=np.float32)
        if not bool(finite.any()):
            return curve.copy()
        weights = gaussian_filter1d(finite.astype(np.float64), sigma=params["sigma"], mode="reflect")
        values = gaussian_filter1d(
            np.where(finite, curve.astype(np.float64), 0.0), sigma=params["sigma"], mode="reflect"
        )
        out = np.where(finite & (weights > 1e-12), values / np.where(weights > 1e-12, weights, 1.0), np.nan)
        return np.asarray(out, dtype=np.float32)

    @staticmethod
    def median_filter_1d(data_1d, size=3):
        curve = DenoiseEngines._as_array(data_1d, ndim=1)
        _method, params = DenoiseEngines._validated_method(
            DenoiseEngines.MEDIAN_1D_METHOD_NAME,
            {"size": size},
            curve.shape,
        )
        if params["size"] <= 1:
            return curve.copy()
        filled, finite = DenoiseEngines._fill_nonfinite(curve)
        filtered = median_filter(filled, size=params["size"], mode="reflect")
        if finite is not None:
            filtered = np.where(finite, filtered, np.nan)
        return np.asarray(filtered, dtype=np.float32)

    @staticmethod
    def savitzky_golay_filter_1d(data_1d, window_length=5, polyorder=2):
        curve = DenoiseEngines._as_array(data_1d, ndim=1)
        _method, params = DenoiseEngines._validated_method(
            DenoiseEngines.SG_1D_METHOD_NAME,
            {"window_length": window_length, "polyorder": polyorder},
            curve.shape,
        )
        filled, finite = DenoiseEngines._fill_nonfinite(curve)
        filtered = savgol_filter(
            filled,
            window_length=params["window_length"],
            polyorder=params["polyorder"],
            mode="interp",
        )
        if finite is not None:
            filtered = np.where(finite, filtered, np.nan)
        return np.asarray(filtered, dtype=np.float32)

    @staticmethod
    def wavelet_denoise_1d(
        data_1d,
        wavelet="db4",
        level=3,
        threshold_rule="universal",
        threshold_mode="soft",
        strength=1.0,
        noise_sigma=0.0,
    ):
        curve = DenoiseEngines._as_array(data_1d, ndim=1)
        _method, params = DenoiseEngines._validated_method(
            DenoiseEngines.WAVELET_1D_METHOD_NAME,
            {
                "wavelet": wavelet,
                "level": level,
                "threshold_rule": threshold_rule,
                "threshold_mode": threshold_mode,
                "strength": strength,
                "noise_sigma": noise_sigma,
            },
            curve.shape,
        )
        filled, finite = DenoiseEngines._fill_nonfinite(curve)
        if finite is not None and not bool(finite.any()):
            return curve.copy()
        coeffs = pywt.wavedec(filled, wavelet=params["wavelet"], level=params["level"])
        if len(coeffs) <= 1:
            return curve.copy()
        finest = np.asarray(coeffs[-1], dtype=np.float64).ravel()
        if finest.size == 0:
            return curve.copy()
        sigma = params["noise_sigma"]
        if sigma == 0.0:
            sigma = DenoiseEngines._estimate_wavelet_noise_sigma(finest)
        if not np.isfinite(sigma):
            raise ValueError("小波噪声标准差估计不是有限数值。")
        if sigma <= 0.0 or params["strength"] == 0.0:
            return curve.copy()
        universal_threshold = (
            float(params["strength"] * sigma * np.sqrt(2.0 * np.log(filled.size)))
            if params["threshold_rule"] == "universal"
            else None
        )
        new_coeffs = [coeffs[0]]
        for detail in coeffs[1:]:
            threshold = (
                universal_threshold
                if universal_threshold is not None
                else DenoiseEngines._compute_wavelet_threshold(
                    detail, params["strength"], params["threshold_rule"], noise_sigma=sigma
                )
            )
            new_coeffs.append(
                pywt.threshold(detail, value=threshold, mode=params["threshold_mode"])
            )
        reconstructed = pywt.waverec(new_coeffs, wavelet=params["wavelet"])[: curve.shape[0]]
        if finite is not None:
            reconstructed = np.where(finite, reconstructed, np.nan)
        return np.asarray(reconstructed, dtype=np.float32)

    # ------------------------------------------------------------------ 2D 去噪算法
    @staticmethod
    def _validated_savgol_2d_params(shape, window_length=5, polyorder=2, smoothing_axis="x"):
        shape = DenoiseEngines._validated_shape(shape, ndim=2)
        # MAP_2D 约定形状为 (ny, nx)：x 对应 axis=1，y 对应 axis=0
        axis_aliases = {"x": 1, "y": 0}
        axis_key = str(smoothing_axis).strip().lower()
        if axis_key not in axis_aliases:
            raise ValueError("2D Savitzky-Golay 平滑轴仅支持 x 或 y。")
        axis_index = axis_aliases[axis_key]
        axis_size = int(shape[axis_index])
        window_length = DenoiseEngines._int_param(
            window_length, "Savitzky-Golay 滑动窗口长度", minimum=3
        )
        polyorder = DenoiseEngines._int_param(
            polyorder,
            "Savitzky-Golay 多项式阶数",
            minimum=0,
            maximum=DenoiseEngines.MAX_SG_POLYORDER,
        )
        if window_length % 2 == 0:
            raise ValueError("Savitzky-Golay 滑动窗口长度必须为奇数。")
        if window_length > axis_size:
            axis_label = "横轴 (X)" if axis_key == "x" else "纵轴 (Y)"
            raise ValueError(
                f"Savitzky-Golay 滑动窗口长度 {window_length} 不能大于{axis_label}长度 {axis_size}。"
            )
        if polyorder >= window_length:
            raise ValueError("Savitzky-Golay 多项式阶数必须小于滑动窗口长度。")
        return axis_index, window_length, polyorder, axis_key

    @staticmethod
    def dispatch_2d(data_2d, method, params=None):
        image = DenoiseEngines._as_array(data_2d, ndim=2)
        method_name, normalized = DenoiseEngines._validated_method(method, params, image.shape)
        if method_name == "None":
            return image.copy()
        if method_name == DenoiseEngines.GAUSSIAN_2D_METHOD_NAME:
            return DenoiseEngines.gaussian_filter_2d(image, **normalized)
        if method_name == DenoiseEngines.MEDIAN_2D_METHOD_NAME:
            return DenoiseEngines.median_filter_2d(image, **normalized)
        if method_name == DenoiseEngines.SG_2D_METHOD_NAME:
            return DenoiseEngines.savitzky_golay_filter_2d(image, **normalized)
        if method_name == DenoiseEngines.WAVELET_2D_METHOD_NAME:
            return DenoiseEngines.wavelet_denoise_2d(image, **normalized)
        if method_name == DenoiseEngines.NLM_2D_METHOD_NAME:
            return DenoiseEngines.nlmeans_denoise_2d(image, **normalized)
        if method_name == DenoiseEngines.LOW_RANK_2D_METHOD_NAME:
            return DenoiseEngines.low_rank_svd_2d(image, **normalized)
        raise ValueError(f"不支持的 2D 去噪方法：{method!r}。")

    @staticmethod
    def gaussian_filter_2d(data_2d, sigma_x=1.0, sigma_y=1.0):
        image = DenoiseEngines._as_array(data_2d, ndim=2)
        _method, params = DenoiseEngines._validated_method(
            DenoiseEngines.GAUSSIAN_2D_METHOD_NAME,
            {"sigma_x": sigma_x, "sigma_y": sigma_y},
            image.shape,
        )
        sigma = (params["sigma_y"], params["sigma_x"])
        if sigma == (0.0, 0.0):
            return image.copy()
        finite = np.isfinite(image)
        if bool(finite.all()):
            filtered = gaussian_filter(image, sigma=sigma, mode="reflect")
            return np.asarray(filtered, dtype=np.float32)
        if not bool(finite.any()):
            return image.copy()
        weights = gaussian_filter(finite.astype(np.float64), sigma=sigma, mode="reflect")
        values = gaussian_filter(
            np.where(finite, image.astype(np.float64), 0.0), sigma=sigma, mode="reflect"
        )
        out = np.where(finite & (weights > 1e-12), values / np.where(weights > 1e-12, weights, 1.0), np.nan)
        return np.asarray(out, dtype=np.float32)

    @staticmethod
    def median_filter_2d(data_2d, size_x=3, size_y=3):
        image = DenoiseEngines._as_array(data_2d, ndim=2)
        _method, params = DenoiseEngines._validated_method(
            DenoiseEngines.MEDIAN_2D_METHOD_NAME,
            {"size_x": size_x, "size_y": size_y},
            image.shape,
        )
        size = (params["size_y"], params["size_x"])
        if size == (1, 1):
            return image.copy()
        filled, finite = DenoiseEngines._fill_nonfinite(image)
        filtered = median_filter(filled, size=size, mode="reflect")
        if finite is not None:
            filtered = np.where(finite, filtered, np.nan)
        return np.asarray(filtered, dtype=np.float32)

    @staticmethod
    def savitzky_golay_filter_2d(data_2d, window_length=5, polyorder=2, smoothing_axis="x"):
        image = DenoiseEngines._as_array(data_2d, ndim=2)
        axis_index, window_length, polyorder, _axis_key = DenoiseEngines._validated_savgol_2d_params(
            image.shape, window_length, polyorder, smoothing_axis
        )
        filled, finite = DenoiseEngines._fill_nonfinite(image)
        filtered = savgol_filter(
            filled,
            window_length=window_length,
            polyorder=polyorder,
            axis=axis_index,
            mode="interp",
        )
        if finite is not None:
            filtered = np.where(finite, filtered, np.nan)
        return np.asarray(filtered, dtype=np.float32)

    @staticmethod
    def wavelet_denoise_2d(
        data_2d,
        wavelet="db4",
        level=3,
        threshold_rule="universal",
        threshold_mode="soft",
        strength=1.0,
        noise_sigma=0.0,
    ):
        image = DenoiseEngines._as_array(data_2d, ndim=2)
        _method, params = DenoiseEngines._validated_method(
            DenoiseEngines.WAVELET_2D_METHOD_NAME,
            {
                "wavelet": wavelet,
                "level": level,
                "threshold_rule": threshold_rule,
                "threshold_mode": threshold_mode,
                "strength": strength,
                "noise_sigma": noise_sigma,
            },
            image.shape,
        )
        filled, finite = DenoiseEngines._fill_nonfinite(image)
        if finite is not None and not bool(finite.any()):
            return image.copy()
        coeffs = pywt.wavedec2(filled, wavelet=params["wavelet"], level=params["level"])
        if len(coeffs) <= 1:
            return image.copy()
        finest_tuple = coeffs[-1]
        finest_arrays = [
            np.asarray(sub, dtype=np.float64).ravel()
            for sub in finest_tuple
            if np.asarray(sub).size > 0
        ]
        if not finest_arrays:
            return image.copy()
        sigma = params["noise_sigma"]
        if sigma == 0.0:
            sigma = DenoiseEngines._estimate_wavelet_noise_sigma(np.concatenate(finest_arrays))
        if not np.isfinite(sigma):
            raise ValueError("小波噪声标准差估计不是有限数值。")
        if sigma <= 0.0 or params["strength"] == 0.0:
            return image.copy()
        universal_threshold = (
            float(params["strength"] * sigma * np.sqrt(2.0 * np.log(filled.size)))
            if params["threshold_rule"] == "universal"
            else None
        )
        new_coeffs = [coeffs[0]]
        for detail_tuple in coeffs[1:]:
            thresholded = []
            for sub in detail_tuple:
                threshold = (
                    universal_threshold
                    if universal_threshold is not None
                    else DenoiseEngines._compute_wavelet_threshold(
                        sub, params["strength"], params["threshold_rule"], noise_sigma=sigma
                    )
                )
                thresholded.append(
                    pywt.threshold(sub, value=threshold, mode=params["threshold_mode"])
                )
            new_coeffs.append(tuple(thresholded))
        reconstructed = pywt.waverec2(new_coeffs, wavelet=params["wavelet"])[
            : image.shape[0], : image.shape[1]
        ]
        if finite is not None:
            reconstructed = np.where(finite, reconstructed, np.nan)
        return np.asarray(reconstructed, dtype=np.float32)

    @staticmethod
    def nlmeans_denoise_2d(
        data_2d,
        patch_size=5,
        patch_distance=3,
        h_scale=1.15,
        noise_sigma=0.0,
    ):
        image = DenoiseEngines._as_array(data_2d, ndim=2)
        _method, params = DenoiseEngines._validated_method(
            DenoiseEngines.NLM_2D_METHOD_NAME,
            {
                "patch_size": patch_size,
                "patch_distance": patch_distance,
                "h_scale": h_scale,
                "noise_sigma": noise_sigma,
            },
            image.shape,
        )
        filled, finite = DenoiseEngines._fill_nonfinite(image)
        if finite is not None and not bool(finite.any()):
            return image.copy()
        sigma = params["noise_sigma"]
        if sigma == 0.0 and np.all(filled == filled.flat[0]):
            return image.copy()
        if sigma == 0.0:
            sigma = float(np.mean(estimate_sigma(filled)))
        if not np.isfinite(sigma) or sigma < 0.0:
            raise ValueError("非局部均值噪声标准差估计必须为非负有限数值。")
        if sigma == 0.0:
            return image.copy()
        filtered = denoise_nl_means(
            filled,
            patch_size=params["patch_size"],
            patch_distance=params["patch_distance"],
            h=params["h_scale"] * sigma,
            sigma=sigma,
            preserve_range=True,
            fast_mode=True,
        )
        if finite is not None:
            filtered = np.where(finite, filtered, np.nan)
        return np.asarray(filtered, dtype=np.float32)

    @staticmethod
    def low_rank_svd_2d(data_2d, rank=3):
        image = DenoiseEngines._as_array(data_2d, ndim=2)
        _method, params = DenoiseEngines._validated_method(
            DenoiseEngines.LOW_RANK_2D_METHOD_NAME,
            {"rank": rank},
            image.shape,
        )
        filled, finite = DenoiseEngines._fill_nonfinite(image)
        if finite is not None and not bool(finite.any()):
            return image.copy()
        rank = params["rank"]
        matrix = filled.astype(np.float64, copy=False)
        row_count, column_count = matrix.shape
        if rank == min(row_count, column_count):
            return image.copy()
        if row_count <= column_count:
            gram = matrix @ matrix.T
            _eigenvalues, eigenvectors = np.linalg.eigh(gram)
            basis = eigenvectors[:, -rank:]
            reconstructed = basis @ (basis.T @ matrix)
        else:
            gram = matrix.T @ matrix
            _eigenvalues, eigenvectors = np.linalg.eigh(gram)
            basis = eigenvectors[:, -rank:]
            reconstructed = (matrix @ basis) @ basis.T
        if finite is not None:
            reconstructed = np.where(finite, reconstructed, np.nan)
        return np.asarray(reconstructed, dtype=np.float32)

    # ------------------------------------------------------------------ 4D 跨帧去噪算法
    @staticmethod
    def _validated_savgol_4d_params(shape, window_length=5, polyorder=2, smoothing_axis="t"):
        shape = DenoiseEngines._validated_shape(shape, ndim=4)
        axis_aliases = {"kx": 0, "ky": 1, "e": 2, "energy": 2, "t": 3, "time": 3, "delay": 3}
        axis_key = str(smoothing_axis).strip().lower()
        if axis_key not in axis_aliases:
            raise ValueError("4D Savitzky-Golay 平滑轴仅支持 kx、ky、e 或 t。")
        canonical_axis = {0: "kx", 1: "ky", 2: "e", 3: "t"}[axis_aliases[axis_key]]
        axis_index = axis_aliases[axis_key]
        axis_size = int(shape[axis_index])
        window_length = DenoiseEngines._int_param(
            window_length, "Savitzky-Golay 滑动窗口长度", minimum=3
        )
        polyorder = DenoiseEngines._int_param(
            polyorder,
            "Savitzky-Golay 多项式阶数",
            minimum=0,
            maximum=DenoiseEngines.MAX_SG_POLYORDER,
        )
        if window_length % 2 == 0:
            raise ValueError("Savitzky-Golay 滑动窗口长度必须为奇数。")
        if window_length > axis_size:
            axis_label = {0: "Kx 轴", 1: "Ky 轴", 2: "E 轴", 3: "T 轴"}[axis_index]
            raise ValueError(
                f"Savitzky-Golay 滑动窗口长度 {window_length} 不能大于{axis_label}长度 {axis_size}。"
            )
        if polyorder >= window_length:
            raise ValueError("Savitzky-Golay 多项式阶数必须小于滑动窗口长度。")
        return axis_index, window_length, polyorder, canonical_axis

    @staticmethod
    def dispatch_4d(data_4d, method, params=None):
        volume = DenoiseEngines._as_array(data_4d, ndim=4)
        method_name, normalized = DenoiseEngines._validated_method(method, params, volume.shape)
        if method_name == "None":
            return volume.copy()
        if method_name == DenoiseEngines.GAUSSIAN_4D_METHOD_NAME:
            return DenoiseEngines.gaussian_filter_4d(volume, **normalized)
        if method_name == DenoiseEngines.MEDIAN_4D_METHOD_NAME:
            return DenoiseEngines.median_filter_4d(volume, **normalized)
        if method_name == DenoiseEngines.SG_4D_METHOD_NAME:
            return DenoiseEngines.savitzky_golay_filter_4d_cross(volume, **normalized)
        if method_name == DenoiseEngines.WAVELET_4D_METHOD_NAME:
            return DenoiseEngines.wavelet_denoise_4d_cross(volume, **normalized)
        if method_name == DenoiseEngines.LOW_RANK_4D_METHOD_NAME:
            return DenoiseEngines.low_rank_svd_4d(volume, **normalized)
        raise ValueError(f"不支持的 4D 去噪方法：{method!r}。")

    @staticmethod
    def gaussian_filter_4d(data_4d, sigma_kx=1.0, sigma_ky=1.0, sigma_e=1.0, sigma_t=1.0):
        volume = DenoiseEngines._as_array(data_4d, ndim=4)
        _method, params = DenoiseEngines._validated_method(
            DenoiseEngines.GAUSSIAN_4D_METHOD_NAME,
            {
                "sigma_kx": sigma_kx,
                "sigma_ky": sigma_ky,
                "sigma_e": sigma_e,
                "sigma_t": sigma_t,
            },
            volume.shape,
        )
        if volume.shape[-1] == 0:
            return volume.copy()
        filtered = gaussian_filter(
            volume,
            sigma=(
                params["sigma_kx"],
                params["sigma_ky"],
                params["sigma_e"],
                params["sigma_t"],
            ),
            mode="reflect",
        )
        return np.asarray(filtered, dtype=np.float32)

    @staticmethod
    def median_filter_4d(data_4d, size_kx=3, size_ky=3, size_e=3, size_t=3):
        volume = DenoiseEngines._as_array(data_4d, ndim=4)
        _method, params = DenoiseEngines._validated_method(
            DenoiseEngines.MEDIAN_4D_METHOD_NAME,
            {
                "size_kx": size_kx,
                "size_ky": size_ky,
                "size_e": size_e,
                "size_t": size_t,
            },
            volume.shape,
        )
        if volume.shape[-1] == 0:
            return volume.copy()
        filtered = median_filter(
            volume,
            size=(
                params["size_kx"],
                params["size_ky"],
                params["size_e"],
                params["size_t"],
            ),
            mode="reflect",
        )
        return np.asarray(filtered, dtype=np.float32)

    @staticmethod
    def savitzky_golay_filter_4d_cross(data_4d, window_length=5, polyorder=2, smoothing_axis="t"):
        volume = DenoiseEngines._as_array(data_4d, ndim=4)
        axis_index, window_length, polyorder, _axis_key = DenoiseEngines._validated_savgol_4d_params(
            volume.shape, window_length, polyorder, smoothing_axis
        )
        if volume.shape[-1] == 0:
            return volume.copy()
        filtered = savgol_filter(
            volume,
            window_length=window_length,
            polyorder=polyorder,
            axis=axis_index,
            mode="interp",
        )
        return np.asarray(filtered, dtype=np.float32)

    @staticmethod
    def wavelet_denoise_4d_cross(
        data_4d,
        wavelet="db4",
        level=3,
        threshold_rule="universal",
        threshold_mode="soft",
        strength=1.0,
        noise_sigma=0.0,
    ):
        volume = DenoiseEngines._as_array(data_4d, ndim=4)
        _method, params = DenoiseEngines._validated_method(
            DenoiseEngines.WAVELET_4D_METHOD_NAME,
            {
                "wavelet": wavelet,
                "level": level,
                "threshold_rule": threshold_rule,
                "threshold_mode": threshold_mode,
                "strength": strength,
                "noise_sigma": noise_sigma,
            },
            volume.shape,
        )
        coeffs = pywt.wavedecn(volume, wavelet=params["wavelet"], level=params["level"])
        if len(coeffs) <= 1:
            return volume.copy()
        finest_detail_dict = coeffs[-1]
        finest_arrays = [
            np.asarray(values, dtype=np.float64).ravel()
            for values in finest_detail_dict.values()
            if np.asarray(values).size > 0
        ]
        if not finest_arrays:
            return volume.copy()
        sigma = params["noise_sigma"]
        if sigma == 0.0:
            sigma = DenoiseEngines._estimate_wavelet_noise_sigma(np.concatenate(finest_arrays))
        if not np.isfinite(sigma):
            raise ValueError("小波噪声标准差估计不是有限数值。")
        if sigma <= 0.0 or params["strength"] == 0.0:
            return volume.copy()
        universal_threshold = (
            float(params["strength"] * sigma * np.sqrt(2.0 * np.log(volume.size)))
            if params["threshold_rule"] == "universal"
            else None
        )
        new_coeffs = [coeffs[0]]
        for detail_dict in coeffs[1:]:
            thresholded_detail = {}
            for key, values in detail_dict.items():
                threshold = (
                    universal_threshold
                    if universal_threshold is not None
                    else DenoiseEngines._compute_wavelet_threshold(
                        values, params["strength"], params["threshold_rule"], noise_sigma=sigma
                    )
                )
                thresholded_detail[key] = pywt.threshold(
                    values, value=threshold, mode=params["threshold_mode"]
                )
            new_coeffs.append(thresholded_detail)
        reconstructed = pywt.waverecn(new_coeffs, wavelet=params["wavelet"])
        slices = tuple(slice(0, axis_size) for axis_size in volume.shape)
        return np.asarray(reconstructed[slices], dtype=np.float32)

    @staticmethod
    def low_rank_svd_4d(data_4d, rank=3):
        volume = DenoiseEngines._as_array(data_4d, ndim=4)
        _method, params = DenoiseEngines._validated_method(
            DenoiseEngines.LOW_RANK_4D_METHOD_NAME,
            {"rank": rank},
            volume.shape,
        )
        rank = params["rank"]
        spatial_size = int(volume.shape[0]) * int(volume.shape[1]) * int(volume.shape[2])
        frame_count = int(volume.shape[3])
        if rank == min(spatial_size, frame_count):
            return volume.copy()
        matrix = volume.reshape(spatial_size, frame_count).astype(np.float64, copy=False)
        if frame_count <= spatial_size:
            gram = matrix.T @ matrix
            _eigenvalues, eigenvectors = np.linalg.eigh(gram)
            basis = eigenvectors[:, -rank:]
            reconstructed = (matrix @ basis) @ basis.T
        else:
            gram = matrix @ matrix.T
            _eigenvalues, eigenvectors = np.linalg.eigh(gram)
            basis = eigenvectors[:, -rank:]
            reconstructed = basis @ (basis.T @ matrix)
        return np.asarray(reconstructed.reshape(volume.shape), dtype=np.float32)
