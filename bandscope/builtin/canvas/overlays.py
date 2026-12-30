# -*- coding: utf-8 -*-
"""声明式 2D/3D 叠加层引擎。

按 `(view_id, owner_plugin_id, layer_id)` 严格隔离图层；图层内部只保存不可变原语
对象，渲染由各渲染面按图层 `z_order` 与插入顺序重放。非法原语统一抛
`ContractError(ErrorCode.OVERLAY_INVALID)`，且失败的 `set_items` 保持旧内容不变。
"""
from __future__ import annotations

import logging
import math
from dataclasses import replace
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np

from bandscope.contracts.canvas import (
    Box3D,
    CurveOverlay2D,
    Handle2D,
    Handle3D,
    ImageOverlay2D,
    Label3D,
    Line2D,
    OverlayLayerHandle,
    OverlaySpec,
    OverlayStyle,
    ParticleCloud3D,
    Plane3D,
    Point2D,
    Point3D,
    Polygon2D,
    Polyline2D,
    Polyline3D,
    RaySegment3D,
    Rect2D,
    Text2D,
)
from bandscope.contracts.errors import ContractError, ErrorCode

__all__ = [
    "OVERLAY_TYPES_2D",
    "OVERLAY_TYPES_3D",
    "OverlayEngine",
    "OverlayLayer",
    "validate_overlay_item",
]

_LOGGER = logging.getLogger("bandscope.canvas.overlays")

OVERLAY_TYPES_2D: Tuple[type, ...] = (
    Point2D,
    Handle2D,
    Polyline2D,
    Polygon2D,
    Rect2D,
    Line2D,
    Text2D,
    CurveOverlay2D,
    ImageOverlay2D,
)
OVERLAY_TYPES_3D: Tuple[type, ...] = (
    Point3D,
    Handle3D,
    Polyline3D,
    Box3D,
    Plane3D,
    Label3D,
    ParticleCloud3D,
)
_ALL_TYPES = tuple(dict.fromkeys(OVERLAY_TYPES_2D + OVERLAY_TYPES_3D))


def _invalid(message: str) -> ContractError:
    return ContractError(ErrorCode.OVERLAY_INVALID, message)


def _number(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise _invalid(f"{name} 不能是布尔值")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise _invalid(f"{name} 必须是数值") from None
    if not math.isfinite(number):
        raise _invalid(f"{name} 必须是有限值")
    return number


def _point(values: Any, dimension: int, name: str) -> Tuple[float, ...]:
    if not isinstance(values, (tuple, list, np.ndarray)):
        raise _invalid(f"{name} 必须是 {dimension} 维坐标")
    if len(values) != dimension:
        raise _invalid(f"{name} 长度必须为 {dimension}")
    return tuple(_number(component, f"{name}[{index}]") for index, component in enumerate(values))


def _identifier(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise _invalid(f"{name} 必须是非空字符串")
    return value


def _check_style(style: Any, name: str) -> None:
    if not isinstance(style, OverlayStyle):
        raise _invalid(f"{name} 的 style 必须是 OverlayStyle")
    _number(style.alpha, f"{name}.style.alpha")
    _number(style.line_width, f"{name}.style.line_width")
    if not isinstance(style.visible, bool):
        raise _invalid(f"{name}.style.visible 必须是布尔值")
    if isinstance(style.z_order, bool) or not isinstance(style.z_order, (int, float)):
        raise _invalid(f"{name}.style.z_order 必须是数值")


def _validate_array(value: Any, name: str, *, ndim: Optional[int] = None) -> np.ndarray:
    try:
        array = np.asarray(value)
    except Exception:
        raise _invalid(f"{name} 无法转成数组") from None
    if ndim is not None and array.ndim != ndim:
        raise _invalid(f"{name} 必须是 {ndim} 维数组")
    if array.size == 0 and ndim is not None and array.ndim == 0:
        raise _invalid(f"{name} 不能是标量")
    if array.dtype.kind not in "biufc":
        raise _invalid(f"{name} 必须是数值数组")
    try:
        finite = np.all(np.isfinite(array)) if array.dtype.kind == "f" else True
    except Exception:
        finite = False
    if not finite:
        raise _invalid(f"{name} 不能包含非有限值")
    return array


def validate_overlay_item(item: Any) -> Any:
    """校验单个叠加层原语；合法返回原对象，非法抛 `overlay_invalid`。"""
    if not isinstance(item, _ALL_TYPES):
        raise _invalid(f"不支持的叠加层原语类型：{type(item).__name__}")
    _check_style(getattr(item, "style", None), type(item).__name__)

    if isinstance(item, Point2D):
        _identifier(item.id, "Point2D.id")
        _point(item.data_xy, 2, "Point2D.data_xy")
        _number(item.hit_radius_px, "Point2D.hit_radius_px")
    elif isinstance(item, Handle2D):
        _identifier(item.hit_id, "Handle2D.hit_id")
        _point(item.data_xy, 2, "Handle2D.data_xy")
        if _number(item.hit_radius_px, "Handle2D.hit_radius_px") <= 0.0:
            raise _invalid("Handle2D.hit_radius_px 必须为正")
    elif isinstance(item, Polyline2D):
        _identifier(item.id, "Polyline2D.id")
        if not item.points:
            raise _invalid("Polyline2D.points 不能为空")
        for index, point in enumerate(item.points):
            _point(point, 2, f"Polyline2D.points[{index}]")
    elif isinstance(item, Polygon2D):
        _identifier(item.id, "Polygon2D.id")
        if len(item.points) < 3:
            raise _invalid("Polygon2D 至少需要 3 个顶点")
        for index, point in enumerate(item.points):
            _point(point, 2, f"Polygon2D.points[{index}]")
    elif isinstance(item, Rect2D):
        _identifier(item.id, "Rect2D.id")
        for name in ("x0", "y0", "x1", "y1"):
            _number(getattr(item, name), f"Rect2D.{name}")
    elif isinstance(item, Line2D):
        _identifier(item.id, "Line2D.id")
        _point(item.start, 2, "Line2D.start")
        _point(item.end, 2, "Line2D.end")
    elif isinstance(item, Text2D):
        _identifier(item.id, "Text2D.id")
        _point(item.data_xy, 2, "Text2D.data_xy")
        if not isinstance(item.text, str):
            raise _invalid("Text2D.text 必须是字符串")
    elif isinstance(item, CurveOverlay2D):
        _identifier(item.id, "CurveOverlay2D.id")
        x = _validate_array(item.x, "CurveOverlay2D.x", ndim=1)
        y = _validate_array(item.y, "CurveOverlay2D.y", ndim=1)
        if x.shape != y.shape:
            raise _invalid("CurveOverlay2D.x 与 y 长度必须一致")
        if x.size == 0:
            raise _invalid("CurveOverlay2D 不能为空")
    elif isinstance(item, ImageOverlay2D):
        _identifier(item.id, "ImageOverlay2D.id")
        array = _validate_array(item.array, "ImageOverlay2D.array")
        if array.ndim != 2 or array.size == 0:
            raise _invalid("ImageOverlay2D.array 必须是非空二维数组")
        if len(tuple(item.extent)) != 4:
            raise _invalid("ImageOverlay2D.extent 长度必须为 4")
        for index, value in enumerate(item.extent):
            _number(value, f"ImageOverlay2D.extent[{index}]")
    elif isinstance(item, Point3D):
        _identifier(item.id, "Point3D.id")
        _point(item.data_xyz, 3, "Point3D.data_xyz")
        _number(item.hit_radius_px, "Point3D.hit_radius_px")
    elif isinstance(item, Handle3D):
        _identifier(item.hit_id, "Handle3D.hit_id")
        _point(item.data_xyz, 3, "Handle3D.data_xyz")
        if _number(item.radius_px, "Handle3D.radius_px") <= 0.0:
            raise _invalid("Handle3D.radius_px 必须为正")
    elif isinstance(item, Polyline3D):
        _identifier(item.id, "Polyline3D.id")
        if not item.points:
            raise _invalid("Polyline3D.points 不能为空")
        for index, point in enumerate(item.points):
            _point(point, 3, f"Polyline3D.points[{index}]")
    elif isinstance(item, Box3D):
        _identifier(item.hit_id, "Box3D.hit_id")
        if len(tuple(item.bounds_data)) != 3:
            raise _invalid("Box3D.bounds_data 必须是三轴边界")
        for axis, pair in enumerate(item.bounds_data):
            if len(tuple(pair)) != 2:
                raise _invalid(f"Box3D.bounds_data[{axis}] 必须包含上下限")
            _number(pair[0], f"Box3D.bounds_data[{axis}][0]")
            _number(pair[1], f"Box3D.bounds_data[{axis}][1]")
    elif isinstance(item, Plane3D):
        _identifier(item.id, "Plane3D.id")
        _point(item.origin, 3, "Plane3D.origin")
        normal = _point(item.normal, 3, "Plane3D.normal")
        if all(abs(component) <= 1e-15 for component in normal):
            raise _invalid("Plane3D.normal 不能是零向量")
    elif isinstance(item, Label3D):
        _identifier(item.id, "Label3D.id")
        _point(item.data_xyz, 3, "Label3D.data_xyz")
        if not isinstance(item.text, str):
            raise _invalid("Label3D.text 必须是字符串")
    elif isinstance(item, ParticleCloud3D):
        _identifier(item.id, "ParticleCloud3D.id")
        positions = _validate_array(item.positions, "ParticleCloud3D.positions")
        if positions.ndim != 2 or positions.shape[1] != 3:
            raise _invalid("ParticleCloud3D.positions 必须形如 (N, 3)")
        count = int(positions.shape[0])
        if item.landing is not None:
            landing = _validate_array(item.landing, "ParticleCloud3D.landing")
            if landing.shape != (count, 3):
                raise _invalid("ParticleCloud3D.landing 必须与 positions 同形")
        if item.scalars is not None:
            scalars = _validate_array(item.scalars, "ParticleCloud3D.scalars")
            if scalars.shape != (count,):
                raise _invalid("ParticleCloud3D.scalars 形状必须为 (N,)")
        if item.alpha is not None:
            alpha = _validate_array(item.alpha, "ParticleCloud3D.alpha")
            if alpha.shape != (count,):
                raise _invalid("ParticleCloud3D.alpha 形状必须为 (N,)")
        if _number(item.size, "ParticleCloud3D.size") <= 0.0:
            raise _invalid("ParticleCloud3D.size 必须为正")
        if not isinstance(item.shape, str) or not item.shape:
            raise _invalid("ParticleCloud3D.shape 必须是非空字符串")
    return item


def _priority_2d(item: Any) -> int:
    if isinstance(item, Handle2D):
        return 0
    if isinstance(item, Point2D):
        return 1
    if isinstance(item, (Line2D, Polyline2D)):
        return 2
    if isinstance(item, (Rect2D, Polygon2D)):
        return 3
    if isinstance(item, (CurveOverlay2D, ImageOverlay2D)):
        return 4
    if isinstance(item, Text2D):
        return 5
    return 6


def _priority_3d(item: Any) -> int:
    if isinstance(item, Handle3D):
        return 0
    if isinstance(item, Box3D):
        return 1
    if isinstance(item, Point3D):
        return 2
    if isinstance(item, Polyline3D):
        return 3
    if isinstance(item, Label3D):
        return 5
    return 6


def _item_id(item: Any) -> Optional[str]:
    value = getattr(item, "id", None)
    if value is None:
        value = getattr(item, "hit_id", None)
    return value


class OverlayLayer:
    """`OverlayLayerHandle` 的实现；只由 :class:`OverlayEngine` 创建。"""

    def __init__(
        self,
        engine: "OverlayEngine",
        *,
        view_id: str,
        owner_plugin_id: str,
        layer_id: str,
        z_order: float,
        sequence: int,
    ) -> None:
        self._engine = engine
        self.view_id = view_id
        self.owner_plugin_id = owner_plugin_id
        self.layer_id = layer_id
        self.z_order = z_order
        self.sequence = sequence
        self._items: List[Any] = []
        self._released = False

    @property
    def released(self) -> bool:
        return self._released

    def _ensure_live(self) -> None:
        if self._released:
            raise _invalid("叠加层已释放")

    def set_items(self, items: Sequence[OverlaySpec]) -> None:
        self._ensure_live()
        validated = [validate_overlay_item(item) for item in list(items)]
        self._items = validated
        self._engine._notify(self.view_id)

    def add(self, item: OverlaySpec) -> None:
        self._ensure_live()
        validated = validate_overlay_item(item)
        self._items.append(validated)
        self._engine._notify(self.view_id)

    def remove(self, item_id: str) -> None:
        self._ensure_live()
        for index, item in enumerate(self._items):
            if _item_id(item) == item_id:
                del self._items[index]
                self._engine._notify(self.view_id)
                return

    def clear(self) -> None:
        self._ensure_live()
        had_items = bool(self._items)
        self._items = []
        if had_items:
            self._engine._notify(self.view_id)

    def items(self) -> Tuple[Any, ...]:
        self._ensure_live()
        return tuple(self._items)

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._items = []
        self._engine._release_layer(self)

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return (
            f"OverlayLayer(view_id={self.view_id!r}, owner={self.owner_plugin_id!r}, "
            f"layer_id={self.layer_id!r}, items={len(self._items)})"
        )


class OverlayEngine:
    """全部视图的叠加层注册表与拾取逻辑。"""

    def __init__(self, on_changed: Optional[Callable[[str], None]] = None) -> None:
        self._on_changed = on_changed
        self._layers: Dict[Tuple[str, str, str], OverlayLayer] = {}
        self._sequence = 0

    # ---- 图层生命周期 -------------------------------------------------
    def _notify(self, view_id: str) -> None:
        callback = self._on_changed
        if callback is None:
            return
        try:
            callback(view_id)
        except Exception:  # 重绘失败不能反向打断图层更新
            _LOGGER.exception("叠加层变更回调失败（view_id=%s）", view_id)

    def acquire(
        self,
        view_id: str,
        layer_id: str,
        *,
        owner_plugin_id: str = "anonymous",
        z_order: float = 50,
    ) -> OverlayLayerHandle:
        view_id = _identifier(view_id, "view_id")
        layer_id = _identifier(layer_id, "layer_id")
        owner = _identifier(owner_plugin_id, "owner_plugin_id")
        if isinstance(z_order, bool):
            raise _invalid("z_order 不能是布尔值")
        try:
            order = float(z_order)
        except (TypeError, ValueError):
            raise _invalid("z_order 必须是数值") from None
        if not math.isfinite(order):
            raise _invalid("z_order 必须是有限值")
        key = (view_id, owner, layer_id)
        existing = self._layers.get(key)
        if existing is not None:
            existing.z_order = order
            return existing
        self._sequence += 1
        layer = OverlayLayer(
            self,
            view_id=view_id,
            owner_plugin_id=owner,
            layer_id=layer_id,
            z_order=order,
            sequence=self._sequence,
        )
        self._layers[key] = layer
        return layer

    def layer(self, view_id: str, owner_plugin_id: str, layer_id: str) -> Optional[OverlayLayer]:
        return self._layers.get((view_id, owner_plugin_id, layer_id))

    def _release_layer(self, layer: OverlayLayer) -> None:
        key = (layer.view_id, layer.owner_plugin_id, layer.layer_id)
        if self._layers.get(key) is layer:
            del self._layers[key]
        self._notify(layer.view_id)

    def clear_view(self, view_id: str) -> int:
        """清除某视图上所有 owner 的图层，返回被移除的图层数。"""
        keys = [key for key in self._layers if key[0] == view_id]
        for key in keys:
            layer = self._layers.pop(key)
            layer._released = True
            layer._items = []
        if keys:
            self._notify(view_id)
        return len(keys)

    def clear_owner(self, owner_plugin_id: str) -> Tuple[str, ...]:
        """清除某插件在全部视图上的图层，返回受影响的视图 ID（升序）。"""
        keys = [key for key in self._layers if key[1] == owner_plugin_id]
        affected: List[str] = []
        for key in keys:
            layer = self._layers.pop(key)
            layer._released = True
            layer._items = []
            if layer.view_id not in affected:
                affected.append(layer.view_id)
        for view_id in affected:
            self._notify(view_id)
        return tuple(sorted(affected))

    def clear_all(self) -> Tuple[str, ...]:
        keys = list(self._layers)
        affected: List[str] = []
        for key in keys:
            layer = self._layers.pop(key)
            layer._released = True
            layer._items = []
            if layer.view_id not in affected:
                affected.append(layer.view_id)
        for view_id in affected:
            self._notify(view_id)
        return tuple(sorted(affected))

    # ---- 查询 ---------------------------------------------------------
    def _ordered_layers(self, view_id: str) -> List[OverlayLayer]:
        layers = [layer for layer in self._layers.values() if layer.view_id == view_id]
        layers.sort(key=lambda layer: (layer.z_order, layer.sequence))
        return layers

    def layers_for_view(self, view_id: str) -> Tuple[OverlayLayer, ...]:
        return tuple(self._ordered_layers(view_id))

    def owners_for_view(self, view_id: str) -> Tuple[str, ...]:
        owners: List[str] = []
        for layer in self._ordered_layers(view_id):
            if layer.owner_plugin_id not in owners:
                owners.append(layer.owner_plugin_id)
        return tuple(owners)

    def overlays(self, view_id: str) -> Tuple[Any, ...]:
        items: List[Any] = []
        for layer in self._ordered_layers(view_id):
            items.extend(layer._items)
        return tuple(items)

    def overlays_for_owner(self, view_id: str, owner_plugin_id: str) -> Tuple[Any, ...]:
        items: List[Any] = []
        for layer in self._ordered_layers(view_id):
            if layer.owner_plugin_id == owner_plugin_id:
                items.extend(layer._items)
        return tuple(items)

    # ---- 2D 拾取 ------------------------------------------------------
    @staticmethod
    def _distance_point_segment(point: Tuple[float, float], start: Any, end: Any) -> float:
        px, py = float(point[0]), float(point[1])
        ax, ay = float(start[0]), float(start[1])
        bx, by = float(end[0]), float(end[1])
        dx, dy = bx - ax, by - ay
        length_sq = dx * dx + dy * dy
        if length_sq <= 1e-18:
            return math.hypot(px - ax, py - ay)
        t = ((px - ax) * dx + (py - ay) * dy) / length_sq
        t = max(0.0, min(1.0, t))
        return math.hypot(px - (ax + t * dx), py - (ay + t * dy))

    def hit_test_2d(
        self,
        view_id: str,
        viewport_xy: Tuple[float, float],
        *,
        data_to_viewport: Callable[[float, float], Optional[Tuple[float, float]]],
        pointer_data_xy: Optional[Tuple[float, float]],
        tolerance_data: Tuple[float, float] = (0.0, 0.0),
        slack_px: float = 0.0,
        validate: bool = True,
    ) -> Tuple[Optional[str], Optional[str]]:
        """返回最上层命中的 `(hit_overlay_id, hit_handle_id)`。"""
        if validate:
            self._ensure_overlays_valid(view_id)
        vp = (float(viewport_xy[0]), float(viewport_xy[1]))
        layers = self._ordered_layers(view_id)
        for layer in reversed(layers):
            indexed = list(enumerate(layer._items))
            indexed.sort(key=lambda pair: (_priority_2d(pair[1]), -pair[0]))
            best_handle: Optional[Tuple[float, int, Handle2D]] = None
            for index, item in indexed:
                style = item.style
                if not style.visible:
                    continue
                if isinstance(item, Handle2D):
                    projected = data_to_viewport(*item.data_xy)
                    if projected is not None:
                        distance = math.hypot(vp[0] - projected[0], vp[1] - projected[1])
                        if distance <= float(item.hit_radius_px) + float(slack_px):
                            candidate = (distance, -index, item)
                            if best_handle is None or candidate[:2] < best_handle[:2]:
                                best_handle = candidate
                    continue
                if best_handle is not None:
                    return best_handle[2].hit_id, best_handle[2].hit_id
                if isinstance(item, Point2D):
                    projected = data_to_viewport(*item.data_xy)
                    if projected is not None:
                        distance = math.hypot(vp[0] - projected[0], vp[1] - projected[1])
                        if distance <= float(item.hit_radius_px) + float(slack_px):
                            return item.id, None
                elif isinstance(item, Text2D):
                    projected = data_to_viewport(*item.data_xy)
                    if projected is not None:
                        distance = math.hypot(vp[0] - projected[0], vp[1] - projected[1])
                        if distance <= 8.0 + float(slack_px):
                            return item.id, None
                elif isinstance(item, (Line2D, Polyline2D)):
                    if isinstance(item, Line2D):
                        pairs = [item.start, item.end]
                    else:
                        pairs = list(item.points)
                        if item.closed:
                            pairs.append(pairs[0])
                    projected_points: List[Tuple[float, float]] = []
                    for point in pairs:
                        projected = data_to_viewport(float(point[0]), float(point[1]))
                        if projected is None:
                            projected_points = []
                            break
                        projected_points.append(projected)
                    if len(projected_points) >= 2:
                        for idx in range(len(projected_points) - 1):
                            distance = self._distance_point_segment(
                                vp, projected_points[idx], projected_points[idx + 1]
                            )
                            if distance <= 4.0 + float(slack_px):
                                return item.id, None
                elif isinstance(item, Rect2D):
                    if pointer_data_xy is None:
                        continue
                    x0, x1 = sorted((float(item.x0), float(item.x1)))
                    y0, y1 = sorted((float(item.y0), float(item.y1)))
                    tol_x, tol_y = float(tolerance_data[0]), float(tolerance_data[1])
                    if (
                        x0 - tol_x <= float(pointer_data_xy[0]) <= x1 + tol_x
                        and y0 - tol_y <= float(pointer_data_xy[1]) <= y1 + tol_y
                    ):
                        return item.id, None
                elif isinstance(item, Polygon2D):
                    if pointer_data_xy is None:
                        continue
                    if self._point_in_polygon(pointer_data_xy, item.points):
                        return item.id, None
                elif isinstance(item, (CurveOverlay2D, ImageOverlay2D)):
                    if pointer_data_xy is None:
                        continue
                    if isinstance(item, ImageOverlay2D):
                        ux0, ux1, uy0, uy1 = (float(v) for v in item.extent)
                        if ux0 > ux1:
                            ux0, ux1 = ux1, ux0
                        if uy0 > uy1:
                            uy0, uy1 = uy1, uy0
                    else:
                        xs = np.asarray(item.x, dtype=np.float64)
                        ys = np.asarray(item.y, dtype=np.float64)
                        ux0, ux1 = float(np.min(xs)), float(np.max(xs))
                        uy0, uy1 = float(np.min(ys)), float(np.max(ys))
                    tol_x, tol_y = float(tolerance_data[0]), float(tolerance_data[1])
                    if (
                        ux0 - tol_x <= float(pointer_data_xy[0]) <= ux1 + tol_x
                        and uy0 - tol_y <= float(pointer_data_xy[1]) <= uy1 + tol_y
                    ):
                        return item.id, None
            if best_handle is not None:
                return best_handle[2].hit_id, best_handle[2].hit_id
        return None, None

    @staticmethod
    def _point_in_polygon(
        point: Tuple[float, float], vertices: Sequence[Tuple[float, float]]
    ) -> bool:
        x, y = float(point[0]), float(point[1])
        inside = False
        count = len(vertices)
        for index in range(count):
            x1, y1 = float(vertices[index][0]), float(vertices[index][1])
            x2, y2 = float(vertices[(index + 1) % count][0]), float(vertices[(index + 1) % count][1])
            if (y1 > y) != (y2 > y):
                denominator = y2 - y1
                if denominator == 0.0:
                    continue
                x_intersection = x1 + (y - y1) * (x2 - x1) / denominator
                if x < x_intersection:
                    inside = not inside
        return inside

    # ---- 3D 拾取 ------------------------------------------------------
    def _ensure_overlays_valid(self, view_id: str) -> None:
        for item in self.overlays(view_id):
            validate_overlay_item(item)

    def hit_test_3d(
        self,
        view_id: str,
        viewport_xy: Tuple[float, float],
        *,
        ray: RaySegment3D,
        data_to_world: Optional[Callable[[Tuple[float, float, float]], Optional[Tuple[float, float, float]]]] = None,
        world_to_display: Callable[[Tuple[float, float, float]], Optional[Tuple[float, float]]],
        data_to_display: Optional[Callable[[Tuple[float, float, float]], Optional[Tuple[float, float]]]] = None,
        plane_boundary: Optional[Callable[..., np.ndarray]] = None,
        handle_radius_px: Optional[Callable[[Handle3D], float]] = None,
        point_depth: Optional[Callable[[Tuple[float, float, float]], Optional[float]]] = None,
        slack_px: float = 0.0,
        validate: bool = True,
    ) -> Tuple[Optional[str], Optional[str], Optional[Tuple[float, float, float]]]:
        if validate:
            self._ensure_overlays_valid(view_id)
        vp = (float(viewport_xy[0]), float(viewport_xy[1]))

        def project_point(data_xyz: Tuple[float, float, float]) -> Optional[Tuple[float, float]]:
            if data_to_display is not None:
                projected = data_to_display(data_xyz)
                if projected is not None:
                    return projected
            if data_to_world is None:
                return None
            world = data_to_world(data_xyz)
            if world is None:
                return None
            return world_to_display(world)

        def effective_handle_radius(item: Handle3D) -> float:
            base = float(item.radius_px)
            if handle_radius_px is not None:
                try:
                    extra = float(handle_radius_px(item))
                    if math.isfinite(extra) and extra > base:
                        return extra
                except Exception:
                    pass
            return base

        def depth_for(data_xyz: Tuple[float, float, float]) -> float:
            if point_depth is not None:
                try:
                    depth = point_depth(data_xyz)
                    if depth is not None and math.isfinite(float(depth)):
                        return float(depth)
                except Exception:
                    pass
            return 0.0

        def pick_best_handle(hits: List[Tuple[float, float, int, Handle3D]]) -> Handle3D:
            # 1.x 口径：优先离鼠标最近的；重叠在 4px 内的多个手柄（如前后面对齐）取离相机更近的。
            nearest = min(hit[0] for hit in hits)
            tied = [hit for hit in hits if hit[0] <= nearest + 4.0]
            return min(tied, key=lambda hit: (hit[1], hit[0], -hit[2]))[3]

        def box_edge_distance(item: Box3D) -> Optional[float]:
            bounds = item.bounds_data
            xs = (float(bounds[0][0]), float(bounds[0][1]))
            ys = (float(bounds[1][0]), float(bounds[1][1]))
            es = (float(bounds[2][0]), float(bounds[2][1]))
            projected_corners = []
            for ix in (0, 1):
                for iy in (0, 1):
                    for ie in (0, 1):
                        pt = project_point((xs[ix], ys[iy], es[ie]))
                        if pt is None:
                            return None
                        projected_corners.append((ix, iy, ie, pt))
            best_dist: Optional[float] = None
            for i in range(len(projected_corners)):
                a = projected_corners[i]
                for j in range(i + 1, len(projected_corners)):
                    b = projected_corners[j]
                    if (a[0] != b[0]) + (a[1] != b[1]) + (a[2] != b[2]) != 1:
                        continue
                    dist = self._distance_point_segment(vp, a[3], b[3])
                    if best_dist is None or dist < best_dist:
                        best_dist = dist
            return best_dist

        layers = self._ordered_layers(view_id)
        for layer in reversed(layers):
            indexed = list(enumerate(layer._items))
            indexed.sort(key=lambda pair: (_priority_3d(pair[1]), -pair[0]))
            handle_hits: List[Tuple[float, float, int, Handle3D]] = []
            box_edge_hits: List[Tuple[float, float, int, Box3D, Optional[Tuple[float, float, float]]]] = []
            box_body_hits: List[Tuple[float, float, int, Box3D, Tuple[float, float, float]]] = []
            for index, item in indexed:
                style = item.style
                if not style.visible or style.alpha <= 0:
                    continue
                if isinstance(item, Handle3D):
                    projected = project_point(item.data_xyz)
                    if projected is not None:
                        distance = math.hypot(vp[0] - projected[0], vp[1] - projected[1])
                        if distance <= effective_handle_radius(item) + float(slack_px):
                            handle_hits.append((distance, depth_for(item.data_xyz), index, item))
                    continue
                if handle_hits:
                    chosen = pick_best_handle(handle_hits)
                    world = data_to_world(chosen.data_xyz) if data_to_world else None
                    return chosen.hit_id, chosen.hit_id, world
                if isinstance(item, Box3D):
                    if item.selectable_faces and data_to_world is not None:
                        bounds = item.bounds_data
                        corner_lo = data_to_world(
                            (float(bounds[0][0]), float(bounds[1][0]), float(bounds[2][0]))
                        )
                        corner_hi = data_to_world(
                            (float(bounds[0][1]), float(bounds[1][1]), float(bounds[2][1]))
                        )
                        if corner_lo is not None and corner_hi is not None:
                            world_min = [min(corner_lo[i], corner_hi[i]) for i in range(3)]
                            world_max = [max(corner_lo[i], corner_hi[i]) for i in range(3)]
                            volume = max(
                                0.0,
                                (world_max[0] - world_min[0])
                                * (world_max[1] - world_min[1])
                                * (world_max[2] - world_min[2]),
                            )
                            hit = self._ray_box_hit(ray, world_min, world_max)
                            edge_dist = box_edge_distance(item)
                            if edge_dist is not None and edge_dist <= 10.0 + float(slack_px):
                                center_world = tuple(
                                    (world_min[i] + world_max[i]) * 0.5 for i in range(3)
                                )
                                box_edge_hits.append(
                                    (edge_dist, volume, index, item, hit if hit is not None else center_world)
                                )
                            if hit is not None:
                                origin = np.asarray(ray.origin_world, dtype=np.float64)
                                entry_dist = float(np.linalg.norm(np.asarray(hit, dtype=np.float64) - origin))
                                box_body_hits.append((volume, entry_dist, index, item, hit))
                    continue
                if box_edge_hits:
                    nearest_edge = min(entry[0] for entry in box_edge_hits)
                    tied_edges = [entry for entry in box_edge_hits if entry[0] <= nearest_edge + 4.0]
                    best_edge = min(tied_edges, key=lambda entry: (entry[1], entry[0], -entry[2]))
                    return best_edge[3].hit_id, best_edge[3].hit_id, best_edge[4]
                if box_body_hits:
                    best_body = min(box_body_hits, key=lambda entry: (entry[0], entry[1], -entry[2]))
                    return best_body[3].hit_id, best_body[3].hit_id, best_body[4]
                if isinstance(item, Point3D):
                    projected = project_point(item.data_xyz)
                    if projected is not None:
                        distance = math.hypot(vp[0] - projected[0], vp[1] - projected[1])
                        if distance <= float(item.hit_radius_px) + float(slack_px):
                            world = data_to_world(item.data_xyz) if data_to_world else None
                            return item.id, None, world
                elif isinstance(item, Label3D):
                    projected = project_point(item.data_xyz)
                    if projected is not None:
                        distance = math.hypot(vp[0] - projected[0], vp[1] - projected[1])
                        if distance <= 8.0 + float(slack_px):
                            world = data_to_world(item.data_xyz) if data_to_world else None
                            return item.id, None, world
                elif isinstance(item, Plane3D) and plane_boundary is not None:
                    vertices = plane_boundary(item.origin, item.normal)
                    if len(vertices) < 3:
                        continue
                    if item.style.fill:
                        # 用与渲染网格相同的三角扇测试射线，返回单位立方体中的交点。
                        origin = np.asarray(ray.origin_world)
                        direction = np.asarray(ray.direction_world)
                        first = vertices[0]
                        for a, b in zip(vertices[1:-1], vertices[2:]):
                            matrix = np.column_stack((a - first, b - first, -direction))
                            try:
                                u, v, t = np.linalg.solve(matrix, origin - first)
                            except np.linalg.LinAlgError:
                                continue
                            if min(u, v, t) >= -1e-10 and u + v <= 1. + 1e-10:
                                return item.id, None, tuple(float(x) for x in origin + direction * t)
                    else:
                        # 线框只拾取边缘，内部点击留给下层对象。
                        for a, b in zip(vertices, np.roll(vertices, -1, axis=0)):
                            start, end = world_to_display(tuple(a)), world_to_display(tuple(b))
                            if start is None or end is None:
                                continue
                            if self._distance_point_segment(vp, start, end) <= 4. + float(slack_px):
                                return item.id, None, None
                elif isinstance(item, Polyline3D):
                    projected_points: List[Tuple[float, float]] = []
                    for point in item.points:
                        projected = project_point(point)
                        if projected is None:
                            projected_points = []
                            break
                        projected_points.append(projected)
                    if len(projected_points) >= 2:
                        for idx in range(len(projected_points) - 1):
                            distance = self._distance_point_segment(
                                vp, projected_points[idx], projected_points[idx + 1]
                            )
                            if distance <= 4.0 + float(slack_px):
                                world = None
                                if data_to_world is not None:
                                    nearest = min(
                                        item.points,
                                        key=lambda point: math.hypot(
                                            vp[0] - (project_point(point) or vp)[0],
                                            vp[1] - (project_point(point) or vp)[1],
                                        ),
                                    )
                                    world = data_to_world(tuple(float(v) for v in nearest))
                                return item.id, None, world
            if handle_hits:
                chosen = pick_best_handle(handle_hits)
                world = data_to_world(chosen.data_xyz) if data_to_world else None
                return chosen.hit_id, chosen.hit_id, world
            if box_edge_hits:
                nearest_edge = min(entry[0] for entry in box_edge_hits)
                tied_edges = [entry for entry in box_edge_hits if entry[0] <= nearest_edge + 4.0]
                best_edge = min(tied_edges, key=lambda entry: (entry[1], entry[0], -entry[2]))
                return best_edge[3].hit_id, best_edge[3].hit_id, best_edge[4]
            if box_body_hits:
                best_body = min(box_body_hits, key=lambda entry: (entry[0], entry[1], -entry[2]))
                return best_body[3].hit_id, best_body[3].hit_id, best_body[4]
        return None, None, None

    @staticmethod
    def _ray_box_hit(
        ray: RaySegment3D,
        world_min: Sequence[float],
        world_max: Sequence[float],
    ) -> Optional[Tuple[float, float, float]]:
        origin = np.asarray(ray.origin_world, dtype=np.float64)
        direction = np.asarray(ray.direction_world, dtype=np.float64)
        norm = float(np.linalg.norm(direction))
        if norm <= 1e-15:
            return None
        direction = direction / norm
        t_min = -math.inf
        t_max = math.inf
        for axis in range(3):
            origin_axis = float(origin[axis])
            dir_axis = float(direction[axis])
            low = float(min(world_min[axis], world_max[axis]))
            high = float(max(world_min[axis], world_max[axis]))
            if abs(dir_axis) <= 1e-15:
                if origin_axis < low or origin_axis > high:
                    return None
                continue
            t1 = (low - origin_axis) / dir_axis
            t2 = (high - origin_axis) / dir_axis
            near = min(t1, t2)
            far = max(t1, t2)
            t_min = max(t_min, near)
            t_max = min(t_max, far)
            if t_min > t_max:
                return None
        start = max(t_min, 0.0)
        if t_max < start:
            return None
        point = origin + start * direction
        return tuple(float(v) for v in point)  # type: ignore[return-value]


__all__ = [
    "OVERLAY_TYPES_2D",
    "OVERLAY_TYPES_3D",
    "OverlayEngine",
    "OverlayLayer",
    "validate_overlay_item",
]
