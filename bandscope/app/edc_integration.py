"""EDC 宿主适配：桌面入口薄包装、时间区间重算与结果页可重算判定。

选区校验、逐框积分与结果载荷组装在 :mod:`bandscope.processing.edc_operation`（零 Qt）；
目标解析、只读来源准备与按归属登记在 :mod:`bandscope.app.analysis_operations`。这里只
保留桌面按钮的薄适配层与 EDC 结果页的时间重算。
"""
from __future__ import annotations

import copy

import numpy as np

from bandscope.app.analysis_operations import (
    EdcAnalysisRequest,
    EdcAnalysisOutcome,
    build_axis_source,
    build_home_source,
    run_selection_edc,
)
from bandscope.processing.edc_operation import (
    EDC_SOURCE_KEY,
    EdcPreparedSource,
    build_time_metadata,
    freeze_edc_source,
    integrate_source_selection,
    selection_snapshot,
)
from bandscope.ui.result_workspace import AnalysisPageSpec


class EdcIntegrationMixin:
    def _create_edc_result_from_selections(self):
        """桌面「生成 EDC」：提交浮窗编辑后以激活方式调用统一入口。"""
        # 没有当前页或没有框选控制器时是空操作，不弹提示。
        if (
            self.left_workspace.current_spec() is None
            or self.__dict__.get("selection_controller") is None
        ):
            return None
        outcome = run_selection_edc(
            self,
            EdcAnalysisRequest(
                register=True, activate=True, commit_active_edits=True
            ),
        )
        if outcome.ok:
            return outcome.result_page_id
        return self._edc_selection_creation_failed()

    def run_selection_edc(self, request=None) -> EdcAnalysisOutcome:
        """统一分析入口的薄方法：可直接从窗口实例调用。"""
        return run_selection_edc(self, request)

    def _prepare_edc_selection_source(
        self, spec, context, *, rotation_angle=None
    ) -> EdcPreparedSource:
        """按给定上下文准备 EDC 来源；``rotation_angle`` 显式给出时不读窗口实时角度。"""
        if spec.page_kind == "home":
            return build_home_source(
                self, spec, context, rotation_angle=rotation_angle
            )
        if spec.page_kind in {"axis_integral", "axis_integral_crop"}:
            return build_axis_source(
                self,
                spec,
                context,
                context.get("plot_axes") or {},
                rotation_angle=rotation_angle,
            )
        from bandscope.processing.edc_operation import (
            UNSUPPORTED_PAGE_KIND,
            EdcOperationError,
        )

        raise EdcOperationError(
            UNSUPPORTED_PAGE_KIND, "EDC 需要三维主页或任意双轴积分页。"
        )

    def _freeze_edc_source(self, spec, context, rotation_angle):
        resolved = None
        if spec.page_kind in {"axis_integral", "axis_integral_crop"}:
            resolved = self._resolved_axis_integral_params(spec)
        return freeze_edc_source(
            spec.page_kind,
            spec.params or {},
            data_scope_id=getattr(spec, "data_scope_id", "full"),
            rotation_angle=rotation_angle,
            clip_ranges=context.get("clip_ranges"),
            resolved_axis_params=resolved,
        )

    def _edc_time_recomputable(self, spec):
        if spec is None:
            return False
        params = getattr(spec, "params", None) or {}
        page_kind = getattr(spec, "page_kind", None)
        if page_kind == "edc_curve":
            pass
        elif page_kind == "curve_comparison_1d":
            if params.get("comparison_kind") != "edc_curve":
                return False
        elif page_kind == "log_curve":
            if (
                params.get("comparison_kind") != "edc_curve"
                or params.get("log_base") != "log10"
            ):
                return False
        else:
            return False

        source = params.get(EDC_SOURCE_KEY)
        if not isinstance(source, dict) or source.get("page_kind") not in {
            "home",
            "axis_integral",
            "axis_integral_crop",
        }:
            return False
        if not isinstance(source.get("params"), dict):
            return False
        try:
            if not np.isfinite(float(source.get("rotation_angle"))):
                return False
        except (TypeError, ValueError, OverflowError):
            return False

        curves = [params.get("base_curve"), *(params.get("overlay_curves") or ())]
        metadata = params.get("curve_metadata")
        if (
            not curves
            or any(not isinstance(curve, dict) for curve in curves)
            or not isinstance(metadata, (list, tuple))
            or len(metadata) != len(curves)
        ):
            return False
        metadata_by_id = {
            str(item.get("curve_id")): item
            for item in metadata
            if isinstance(item, dict)
        }
        curve_ids = set()
        for curve in curves:
            curve_id = str(curve.get("curve_id") or "")
            item = metadata_by_id.get(curve_id)
            if (
                curve.get("recipe_id")
                or not curve_id
                or curve_id in curve_ids
                or item is None
                or not isinstance(item.get("selection"), dict)
            ):
                return False
            try:
                if len(tuple(item.get("index_bounds"))) != 6:
                    return False
            except TypeError:
                return False
            curve_ids.add(curve_id)
        return True

    def _edc_source_spec_for_time(self, spec):
        source = spec.params[EDC_SOURCE_KEY]
        params = copy.deepcopy(source["params"])
        time_interval = (spec.params or {}).get("time_interval")
        if time_interval is not None:
            params["time_interval"] = copy.deepcopy(time_interval)
        return AnalysisPageSpec(
            page_id="__edc_time_source__",
            title="EDC source",
            page_kind=str(source["page_kind"]),
            source_module="edc",
            params=params,
            data_scope_id=str(source.get("data_scope_id") or "full"),
        )

    def _recompute_edc_time_curves(self, spec):
        """按新的时间区间重算 EDC 曲线；不改写窗口的实时旋转角度。"""
        if not self._edc_time_recomputable(spec):
            return None
        try:
            source_state = spec.params[EDC_SOURCE_KEY]
            rotation_angle = float(source_state["rotation_angle"])
            source_spec = self._edc_source_spec_for_time(spec)
            # 冻结角度显式写进来源页参数：按它重建，不借用窗口的实时角度。
            source_spec.params["source_rotation_angle"] = rotation_angle
            if source_spec.page_kind == "home":
                source_context = self._compute_render_context(source_spec)
            else:
                resolved = self._resolved_axis_integral_params(source_spec)
                axis_info = self._axis_plot_info(int(resolved["axis_index"]))
                source_context = {
                    "view": "2d",
                    "plot_axes": {
                        "x_key": axis_info["x_key"],
                        "y_key": axis_info["y_key"],
                    },
                }
            if source_context is None or source_context.get("crop_empty"):
                return None
            source_context = dict(source_context, rotation_angle=rotation_angle)
            source = self._prepare_edc_selection_source(
                source_spec, source_context, rotation_angle=rotation_angle
            )
            time_metadata = build_time_metadata(
                source.coords,
                self._time_indices_for_spec(spec),
                (spec.params or {}).get("time_interval"),
            )
            metadata_by_id = {
                str(item.get("curve_id")): item
                for item in spec.params.get("curve_metadata", ())
            }
            saved_curves = [
                spec.params["base_curve"],
                *(spec.params.get("overlay_curves") or ()),
            ]
            curves = []
            curve_metadata = []
            for saved in saved_curves:
                metadata = metadata_by_id[str(saved.get("curve_id"))]
                selection = selection_snapshot(metadata["selection"])
                curve = integrate_source_selection(source, selection)
                if not np.array_equal(
                    curve.energy,
                    np.asarray(saved.get("x_data"), dtype=np.float64),
                ):
                    return None
                updated = copy.deepcopy(saved)
                updated["x_data"] = np.asarray(
                    curve.energy, dtype=np.float64
                ).tolist()
                updated["y_data"] = np.asarray(
                    curve.intensity, dtype=np.float64
                ).tolist()
                updated_metadata = copy.deepcopy(metadata)
                updated_metadata["index_bounds"] = tuple(
                    int(value) for value in curve.index_bounds
                )
                updated_metadata.update(copy.deepcopy(time_metadata))
                curves.append(updated)
                curve_metadata.append(updated_metadata)
            return {"curves": curves, "curve_metadata": curve_metadata}
        except (AttributeError, IndexError, KeyError, TypeError, ValueError):
            return None

    def _edc_selection_creation_failed(self):
        show_message = getattr(self, "_show_message", None)
        if show_message is not None:
            show_message(
                "无法创建 EDC",
                "请在三维主页或任意轴积分页面建立有效选区，并确保所有选区与数据相交。",
            )
        return None
