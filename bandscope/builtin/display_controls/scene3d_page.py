"""独立三维场景页。工作区保存场景描述，活动视图持有交互相机。"""
from __future__ import annotations

import json
import logging
import math
import os
from copy import deepcopy
from dataclasses import asdict
from typing import Any, Mapping
from weakref import WeakValueDictionary

from bandscope.contracts.canvas import PageCapabilitySpec
from bandscope.contracts.errors import BandScopeError, ErrorCode
from bandscope.contracts.persistence import ExportPayload
from bandscope.core.camera_pose import DEFAULT_AZIMUTH, DEFAULT_ELEVATION, pose_from_vectors, vectors_from_pose


_PRESETS = {
    "3d": (DEFAULT_AZIMUTH, DEFAULT_ELEVATION),
    "xy": (-90.0, 90.0),
    "xz": (-90.0, 0.0),
    "yz": (0.0, 0.0),
}


def _pose(camera: dict) -> dict:
    pose = pose_from_vectors(camera["position"], camera["target"], camera["up"])
    if pose is None:
        raise ValueError("无法读取三维场景相机姿态。")
    return asdict(pose)


def _scene(params: Mapping[str, Any]) -> dict:
    from bandscope.rendering.scene3d import normalize_scene

    if not isinstance(params, Mapping) or not isinstance(params.get("scene"), Mapping):
        raise ValueError("通用三维场景页需要 params.scene 对象和非空的 scene.objects。")
    return normalize_scene(params["scene"])


def _native_platform() -> bool:
    # 离屏自测只检查结构和状态。原生 QVTK 窗口不能挂到 Qt 的离屏平台。
    from PyQt5.QtWidgets import QApplication

    platforms = (os.environ.get("QT_QPA_PLATFORM", ""), QApplication.platformName())
    return not any(p.lower().strip().split(":")[0] in {"offscreen", "minimal", "minimalegl"}
                   for p in platforms)


class Scene3DView:
    def __init__(self, view_id: str, page: Any, parent: Any) -> None:
        from PyQt5.QtCore import Qt, QTimer
        from PyQt5.QtWidgets import QLabel, QVBoxLayout, QWidget

        self.view_id = view_id
        self._scene = None
        self._widget = QWidget(parent)
        layout = QVBoxLayout(self._widget)
        layout.setContentsMargins(0, 0, 0, 0)
        self.plotter = None
        self._summary = None
        self._camera = None
        self._disposed = False
        try:
            if _native_platform():
                from pyvistaqt import QtInteractor

                self.plotter = QtInteractor(self._widget, auto_update=False)
                self.plotter.setObjectName("bandscope_scene3d_plotter")
                self.plotter.setAcceptDrops(False)
                layout.addWidget(self.plotter)
            else:
                self._summary = QLabel(self._widget)
                self._summary.setAlignment(Qt.AlignCenter)
                layout.addWidget(self._summary)
            self.on_page_updated(page)
            if self.plotter is not None and self._fit_pending:
                QTimer.singleShot(0, self._fit_after_layout)
        except Exception:
            self.dispose()
            raise

    def widget(self):
        return self._widget

    def _fit_after_layout(self) -> None:
        # 初次渲染时工作区可能尚未分配最终视口，且配方可能紧接着恢复相机。
        if self.plotter is not None and self._fit_pending:
            from bandscope.rendering.scene3d import fit_scene_camera

            self._fit_pending = False
            try:
                fit_scene_camera(self.plotter, self._scene.get("camera"))
                self.plotter.render()
            except Exception:
                logging.getLogger(__name__).exception("按视口调整三维场景失败，保留初始视角。")

    def on_page_updated(self, page: Any) -> None:
        if self._disposed:
            return
        params = page.provenance.get("params", {})
        if self._scene is not None and params.get("scene") == self._scene:
            return  # 改名、聚焦、同页重绘时保留交互后的相机。
        scene = _scene(params)
        if self.plotter is not None:
            from bandscope.rendering.scene3d import render_scene

            render_scene(self.plotter, scene)
        else:
            self._summary.setText(f"三维场景 · {len(scene['objects'])} 组图元（离屏模式）")
        self._scene = scene
        self._camera = scene.get("camera")
        self._fit_pending = bool(scene.get("camera", {}).get("fit", True))

    def export_view_state(self) -> dict:
        if self.plotter is not None:
            position, target, up = self.plotter.camera_position
            return {"camera": {"position": list(map(float, position)), "target": list(map(float, target)),
                               "up": list(map(float, up)), "fit": False}}
        return {"camera": deepcopy(self._camera)} if self._camera else {}

    def restore_view_state(self, state: Mapping[str, Any]) -> None:
        if self._disposed or not isinstance(state, Mapping) or "camera" not in state:
            return
        # 恢复的视图状态独立于页型载荷，也必须在进入渲染器前验证。
        camera = _scene({"scene": dict(self._scene, camera=state["camera"])})["camera"]
        self._fit_pending = False
        camera["fit"] = False
        if self.plotter is not None:
            self.plotter.camera_position = [camera[k] for k in ("position", "target", "up")]
            self.plotter.reset_camera_clipping_range()
            self.plotter.render()
        self._camera = camera

    def camera_for_action(self) -> dict:
        if self.plotter is None and self._fit_pending:
            from bandscope.rendering.scene3d import default_scene_camera

            self._camera = default_scene_camera(self._scene)
            self._fit_pending = False
        return self.export_view_state()["camera"]

    def dispose(self) -> None:
        if self._disposed:
            return
        self._disposed = True
        plotter, self.plotter = self.plotter, None
        try:
            if plotter is not None:
                plotter.close()
        finally:
            self._widget.deleteLater()


class Scene3DPageProvider:
    page_kind = "builtin:generic_scene3d"
    display_name = "通用三维场景"
    declarative_scene_3d = True
    requires_source = False
    can_duplicate = True
    surface_kind = "custom_widget"
    export_formats = ("json", "png")
    # 场景几何不代表可采样的科学数据，不能走曲线或体数据导出。
    capabilities = PageCapabilitySpec(export_scopes=("displayed_current",), allow_external_exporters=False)

    def __init__(self) -> None:
        # 工作区每页至多挂载一个视图。控制器生命周期归画布服务管理。
        self._views: WeakValueDictionary[str, Scene3DView] = WeakValueDictionary()

    def create_initial_params(self, init_args, ctx):
        return {"scene": _scene(init_args.get("params"))}

    def compute_render_model(self, page, data, cancel):
        return None  # custom_widget 自行渲染，不请求数据服务的体快照。

    def create_view_controller(self, view_id, page, parent_widget, ctx):
        view = Scene3DView(view_id, page, parent_widget)
        self._views[page.page_id] = view
        return view

    def serialize_page(self, page):
        scene = _scene(page.provenance.get("params"))
        view = self._views.get(page.page_id)
        if view is not None and not view._disposed and view._scene == scene:
            scene.update(view.export_view_state())
        return {"scene": scene}

    def deserialize_page(self, payload, schema_version):
        return {"scene": _scene(payload)}

    def camera_action(self, page, view_id, *, patch=None, preset=None):
        """场景相机归视图所有，操作后从真实视图读回，保留用户平移后的观察中心。"""
        view = self._views.get(page.page_id)
        opened = view is not None and not view._disposed and view_id == view.view_id
        if not opened and (view_id or patch is not None or preset is not None):
            return {"ok": False, "code": "view_not_found", "message": "请先打开该三维场景并核对视图。"}
        try:
            camera = view.camera_for_action() if opened else _scene(page.provenance["params"]).get("camera")
            if preset is not None:
                if preset not in _PRESETS:
                    raise ValueError("三维场景支持 3d、xy、xz、yz 视角。")
                azimuth, elevation = _PRESETS[preset]
                patch = {"azimuth": azimuth, "elevation": elevation, "roll": 0.0}
            if patch is not None:
                if not all(math.isfinite(value) for value in patch.values()):
                    raise ValueError("相机姿态参数必须是有限数值。")
                pose = {**_pose(camera), **patch}
                position, up = vectors_from_pose(**pose, focal_point=camera["target"])
                view.restore_view_state({"camera": {
                    "position": list(position), "target": camera["target"], "up": list(up), "fit": False,
                }})
                camera = view.camera_for_action()
            return {
                "ok": True, "code": "ok", "page_id": page.page_id, "view_id": view_id or None,
                "view_opened": opened, "camera_pose": _pose(camera) if camera else None,
                "scene_camera": camera, **({"preset": preset} if preset else {}),
            }
        except ValueError as exc:
            return {"ok": False, "code": "invalid_params", "message": str(exc)}

    def export_dialog_info(self, page, data=None):
        return {"title": "导出三维场景", "default_name": "scene3d.json",
                "data_formats": self.export_formats, "allow_tabular": False}

    def export_content_summary(self, page):
        objects = _scene(page.provenance.get("params"))["objects"]
        return {
            "object_count": len(objects),
            "instance_count": sum(obj.get("repeat", {}).get("count", 1) for obj in objects),
        }

    def export_payload(self, page, format_id, data):
        params = self.serialize_page(page)
        if format_id == "json":
            return ExportPayload("json", "scene3d.json", "application/json",
                                 text=json.dumps(params, ensure_ascii=False, allow_nan=False, indent=2))
        if format_id == "png":
            from bandscope.rendering.scene3d import scene_png

            return ExportPayload("png", "scene3d.png", "image/png", data=scene_png(params["scene"]))
        raise BandScopeError(ErrorCode.UNSUPPORTED_FORMAT, "三维场景仅支持 JSON 和 PNG 导出。")
