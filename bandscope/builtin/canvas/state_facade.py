# -*- coding: utf-8 -*-
"""`builtin.canvas.state` 扩展服务的窄门面。

服务 ID：`builtin.canvas.state`（由 `builtin.canvas` 注册，version `2.0`）。

门面只暴露已批准的「视图 / 轴 / 相机状态」只读与恢复方法，供 `builtin.persistence`
冻结与恢复配方、`builtin.export` 冻结出版快照使用。它不转发 `CanvasService` 的
任何其它公开成员，因此不会绕过 `core.canvas` 的调用白名单（例如 `attach_view` /
`detach_view` 仅允许工作区提供者调用）或修改画布/工作区的结构状态。

已批准方法（精确签名见各类方法）：

只读：
- `export_axis_title_state(page_ids: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]`
- `export_view_state(view_id: str) -> Optional[Dict[str, Any]]`
- `export_view_limits(view_id: str) -> Optional[Dict[str, List[float]]]`
- `render_quality_config() -> Optional[Dict[str, Any]]`
- `show_3d_axes() -> bool`（新建 3D 视图的默认值）
- `show_view_axes(view_id: str) -> bool`（指定视图当前的坐标轴显示状态）
- `view_camera_pose(view_id: str) -> Optional[Dict[str, float]]`
- `capture_camera_snapshot(view_id: str) -> Optional[Dict[str, Any]]`
  （含 `view_angle` / `clipping_range`，见 `BuiltinSurface3D.camera_snapshot()`）
- `view_camera_lens(view_id: str) -> Optional[Dict[str, Any]]`

恢复 / 写入（仅视图轴标题、视限、视图控制器状态与相机位姿）：
- `restore_axis_title_state(records: Sequence[Mapping[str, Any]], *, page_ids: Optional[Sequence[str]] = None, replace: bool = False) -> bool`
- `apply_three_d_axis_title_texts(titles: Mapping[str, Any], *, view_id: Any = None, page_id: Any = None) -> bool`
- `restore_view_state(view_id: str, state: Mapping[str, Any]) -> bool`
- `restore_view_limits(view_id: str, limits: Mapping[str, Any]) -> bool`
- `set_view_camera_pose(view_id: str, pose: Mapping[str, Any]) -> Optional[Dict[str, float]]`

禁止暴露（不在门面上，调用会因缺少属性被拒绝）：`attach_view`、`detach_view`、
`set_view_focused`、`shutdown`、`set_theme`、`set_render_quality_config`、
`set_show_3d_axes`、`activate_tool`、`deactivate_tool`、`release_owner`、
`reload_owner_views`、`acquire_overlay_layer` 等画布/工作区结构或全局配置方法。
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Sequence

CANVAS_STATE_SERVICE = "builtin.canvas.state"


class CanvasStateFacade:
    """`builtin.canvas.state` 的受限门面：仅转发已批准的状态只读与恢复方法。"""

    __slots__ = ("_service",)

    def __init__(self, service: Any) -> None:
        self._service = service

    def health_check(self) -> bool:
        checker = getattr(self._service, "health_check", None)
        return bool(checker()) if callable(checker) else False

    # ---- 轴标题状态（只读 + 恢复） -------------------------------------
    def export_axis_title_state(
        self, page_ids: Optional[Sequence[str]] = None
    ) -> List[Dict[str, Any]]:
        return self._service.export_axis_title_state(page_ids)

    def restore_axis_title_state(
        self,
        records: Sequence[Mapping[str, Any]],
        *,
        page_ids: Optional[Sequence[str]] = None,
        replace: bool = False,
    ) -> bool:
        return self._service.restore_axis_title_state(
            records, page_ids=page_ids, replace=replace
        )

    def apply_three_d_axis_title_texts(
        self, titles: Mapping[str, Any], *, view_id: Any = None, page_id: Any = None
    ) -> bool:
        return self._service.apply_three_d_axis_title_texts(
            titles, view_id=view_id, page_id=page_id
        )

    # ---- 视图状态（只读 + 恢复） ---------------------------------------
    def export_view_state(self, view_id: str) -> Optional[Dict[str, Any]]:
        return self._service.export_view_state(view_id)

    def restore_view_state(self, view_id: str, state: Mapping[str, Any]) -> bool:
        return self._service.restore_view_state(view_id, state)

    def export_view_limits(self, view_id: str) -> Optional[Dict[str, List[float]]]:
        return self._service.export_view_limits(view_id)

    def restore_view_limits(self, view_id: str, limits: Mapping[str, Any]) -> bool:
        return self._service.restore_view_limits(view_id, limits)

    # ---- 只读显示质量 / 坐标轴开关 -------------------------------------
    def render_quality_config(self) -> Optional[Dict[str, Any]]:
        return self._service.render_quality_config()

    def show_3d_axes(self) -> bool:
        return self._service.show_3d_axes()

    def show_view_axes(self, view_id: str) -> bool:
        return self._service.show_view_axes(view_id)

    # ---- 相机只读与恢复 -------------------------------------------------
    def view_camera_pose(self, view_id: str) -> Optional[Dict[str, float]]:
        return self._service.view_camera_pose(view_id)

    def capture_camera_snapshot(self, view_id: str) -> Optional[Dict[str, Any]]:
        return self._service.capture_camera_snapshot(view_id)

    def view_camera_lens(self, view_id: str) -> Optional[Dict[str, Any]]:
        return self._service.view_camera_lens(view_id)

    def set_view_camera_pose(
        self, view_id: str, pose: Mapping[str, Any]
    ) -> Optional[Dict[str, float]]:
        return self._service.set_view_camera_pose(view_id, pose)

    def viewport_snapshot(self, view_id: str) -> Optional[Dict[str, Any]]:
        return self._service.viewport_snapshot(view_id)


__all__ = ["CANVAS_STATE_SERVICE", "CanvasStateFacade"]
