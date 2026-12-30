"""Bounded, declarative 3D illustrations. The scene contains no executable code or paths.

Validation is independent of Qt/VTK. Both the interactive view and PNG export
use the same camera, geometry and lighting implementation below.
"""
from __future__ import annotations

from io import BytesIO
import math
import re

import numpy as np


_FIELDS = {
    "box": {"center", "size"},
    "sphere": {"center", "radius"},
    "cylinder": {"center", "radius", "height", "direction"},
    "cone": {"center", "radius", "height", "direction"},
    "points": {"points", "width"},
    "polyline": {"points", "width"},
    "arrow": {"start", "end", "width"},
    "mesh": {"vertices", "faces"},
    "label": {"position", "text"},
}
_COMMON = {"type", "color", "opacity", "specular", "rotation", "name", "repeat"}
_ORIGIN = [0, 0, 0]
_UP = [0, 0, 1]
_LIMIT = 10_000_000
_MAX_VERTICES = 100_000
_MAX_TRIANGLES = 500_000
# Upper bounds for the tessellation used by _geometry, including caps.
_TRIANGLES = {"box": 12, "sphere": 1024, "cylinder": 192, "cone": 96, "arrow": 256}


def _mapping(value, path, fields):
    if not isinstance(value, dict):
        raise ValueError(f"{path} 必须是 JSON 对象")
    for key in value:
        if key not in fields:
            raise ValueError(f"{path}.{str(key)[:60]} 不支持，允许字段为 {', '.join(sorted(fields))}")
    return value


def _array(value, path, lower, upper):
    if not isinstance(value, (list, tuple)) or not lower <= len(value) <= upper:
        size = str(lower) if lower == upper else f"{lower}–{upper}"
        raise ValueError(f"{path} 必须是长度为 {size} 的数组")
    return value


def _number(value, path, lower=-_LIMIT, upper=_LIMIT):
    if type(value) not in (int, float) or not lower <= value <= upper:
        raise ValueError(f"{path} 必须是 [{lower}, {upper}] 范围内的有限数")
    return value


def _integer(value, path, lower, upper):
    if type(value) is not int or not lower <= value <= upper:
        raise ValueError(f"{path} 必须是 [{lower}, {upper}] 范围内的整数")
    return value


def _vector(value, path, lower=-_LIMIT, upper=_LIMIT):
    return [_number(v, path, lower, upper) for v in _array(value, path, 3, 3)]


def _color(value, path):
    if not isinstance(value, str) or not re.fullmatch("#[a-fA-F0-9]{6}", value):
        raise ValueError(f"{path} 请使用 #RRGGBB 颜色")
    return value


def _text(value, path):
    if (not isinstance(value, str) or not 1 <= len(value) <= 120
            or not value.strip() or not value.isprintable()):
        raise ValueError(f"{path} 应有 1–120 个可显示字符")
    return value


def _view(value, path, *, camera):
    fields = {"position", "target"} | ({"up", "fit"} if camera else {"intensity", "color"})
    spec = _mapping(value, path, fields)
    # Fitting repeated geometry and zooming out may put the camera beyond
    # the individual coordinates' limits. Captured poses must round-trip.
    limit = 1e12 if camera else _LIMIT
    position = _vector(spec.get("position"), path + ".position", -limit, limit)
    target = _vector(spec.get("target", _ORIGIN), path + ".target", -limit, limit)
    axis = np.subtract(position, target).astype(float)
    if np.linalg.norm(axis) < 1e-8:
        raise ValueError(f"{path}.position 不可与 target 重合")
    result = {"position": position, "target": target}
    if camera:
        default_up = [0, 1, 0] if axis[0] == axis[1] == 0 else _UP
        up = _vector(spec.get("up", default_up), path + ".up")
        if np.linalg.norm(np.cross(axis, up)) < 1e-8 * np.linalg.norm(axis):
            raise ValueError(f"{path}.up 不能为零或与视线平行")
        result["up"] = up
        result["fit"] = spec.get("fit", True)
        if not isinstance(result["fit"], bool):
            raise ValueError(f"{path}.fit 必须是布尔值")
    else:
        result["color"] = _color(spec.get("color", "#ffffff"), path + ".color")
        result["intensity"] = _number(spec.get("intensity", 1), path + ".intensity", 0, 10)
    return result


def _object(spec, path, budget):
    kind = spec.get("type") if isinstance(spec, dict) else None
    if not isinstance(kind, str) or kind not in _FIELDS:
        raise ValueError(f"{path}.type 应为 {', '.join(_FIELDS)} 之一")
    _mapping(spec, path, _FIELDS[kind] | _COMMON)
    result = {"type": kind}
    count = 1
    if "repeat" in spec:
        repeat = _mapping(spec["repeat"], path + ".repeat", {"count", "offset"})
        count = _integer(repeat.get("count"), path + ".repeat.count", 1, 256)
        offset = _vector(repeat.get("offset"), path + ".repeat.offset")
        result["repeat"] = {"count": count, "offset": offset}
    budget["objects"] -= count
    if budget["objects"] < 0:
        raise ValueError(f"{path} 超过展开后 1024 件的场景上限")
    budget["triangles"] -= _TRIANGLES.get(kind, 0) * count
    if budget["triangles"] < 0:
        raise ValueError(f"{path} 超过场景三角形预算 {_MAX_TRIANGLES}")

    if "name" in spec:
        result["name"] = _text(spec["name"], path + ".name")
    if "rotation" in spec:
        result["rotation"] = _vector(spec["rotation"], path + ".rotation")
    result["color"] = _color(spec.get("color", "#24374a" if kind == "label" else "#497fb5"), path + ".color")
    for key, default in (("opacity", 1), ("specular", 0.08)):
        result[key] = _number(spec.get(key, default), path + "." + key, 0, 1)

    if "center" in _FIELDS[kind]:
        result["center"] = _vector(spec.get("center", _ORIGIN), path + ".center")
        if kind == "box":
            result["size"] = _vector(spec.get("size"), path + ".size", 1e-8)
        else:
            result["radius"] = _number(spec.get("radius"), path + ".radius", 1e-8)
        if kind in ("cone", "cylinder"):
            result["height"] = _number(spec.get("height"), path + ".height", 1e-8)
            direction = _vector(spec.get("direction", _UP), path + ".direction")
            if math.hypot(*direction) < 1e-8:
                raise ValueError(f"{path}.direction 不可为零")
            result["direction"] = direction
    elif kind == "arrow":
        start = _vector(spec.get("start"), path + ".start")
        end = _vector(spec.get("end"), path + ".end")
        length = math.dist(start, end)
        if length < 1e-8:
            raise ValueError(f"{path}.end 不可与 start 重合")
        width = _number(spec.get("width", length * 0.04), path + ".width", 1e-10, length)
        result.update(start=start, end=end, width=width)
    elif kind == "label":
        budget["labels"] -= count
        if budget["labels"] < 0:
            raise ValueError(f"{path} 超过场景 64 个标签的上限")
        result["text"] = _text(spec.get("text"), path + ".text")
        result["position"] = _vector(spec.get("position"), path + ".position")
    else:
        key = "vertices" if kind == "mesh" else "points"
        minimum = {"mesh": 3, "polyline": 2, "points": 1}[kind]
        data = _array(spec.get(key), path + "." + key, minimum, _MAX_VERTICES)
        budget["vertices"] -= len(data) * count
        if budget["vertices"] < 0:
            raise ValueError(f"{path}.{key} 超过场景顶点预算 {_MAX_VERTICES}")
        result[key] = [_vector(v, f"{path}.{key}[{i}]") for i, v in enumerate(data)]
        if kind == "mesh":
            faces = _array(spec.get("faces"), path + ".faces", 1, _MAX_TRIANGLES)
            budget["triangles"] -= len(faces) * count
            if budget["triangles"] < 0:
                raise ValueError(f"{path}.faces 超过场景三角形预算 {_MAX_TRIANGLES}")
            result["faces"] = []
            for i, face in enumerate(faces):
                field = f"{path}.faces[{i}]"
                indices = [_integer(j, field, 0, len(data) - 1) for j in _array(face, field, 3, 3)]
                if len(set(indices)) < 3:
                    raise ValueError(f"{field} 需要三个不同的顶点索引")
                result["faces"].append(indices)
        else:
            default = 7 if kind == "points" else 3
            result["width"] = _number(spec.get("width", default), path + ".width", 0.1, 64)
    return result


def normalize_scene(scene: dict) -> dict:
    """Validate before allocating VTK resources. Return an independent JSON snapshot."""
    _mapping(scene, "scene", {"objects", "background", "lights", "camera", "ambient_occlusion"})
    objects = _array(scene.get("objects"), "scene.objects", 1, 512)
    occlusion = scene.get("ambient_occlusion", False)
    if not isinstance(occlusion, bool):
        raise ValueError("scene.ambient_occlusion 必须是布尔值")
    budget = dict(objects=1024, vertices=_MAX_VERTICES, triangles=_MAX_TRIANGLES, labels=64)
    snapshot = {
        "objects": [_object(item, f"scene.objects[{i}]", budget) for i, item in enumerate(objects)],
        "background": _color(scene.get("background", "#edf3f8"), "scene.background"),
        "ambient_occlusion": occlusion,
    }
    if "camera" in scene:
        snapshot["camera"] = _view(scene["camera"], "scene.camera", camera=True)
    if "lights" in scene:
        lights = _array(scene["lights"], "scene.lights", 1, 8)
        snapshot["lights"] = [_view(light, f"scene.lights[{i}]", camera=False) for i, light in enumerate(lights)]
    return snapshot


def _geometry(item):
    """Build one mesh in world coordinates. No graphics context is required."""
    import pyvista as pv

    kind = item["type"]
    if kind == "box":
        x, y, z = item["size"]
        mesh = pv.Cube(center=item["center"], x_length=x, y_length=y, z_length=z, clean=False)
    elif kind == "sphere":
        mesh = pv.Sphere(center=item["center"], radius=item["radius"], theta_resolution=32, phi_resolution=17)
    elif kind in ("cylinder", "cone"):
        make = pv.Cylinder if kind == "cylinder" else pv.Cone
        mesh = make(center=item["center"], direction=item["direction"], radius=item["radius"],
                    height=item["height"], resolution=48)
    elif kind == "arrow":
        direction = np.subtract(item["end"], item["start"]).astype(float)
        length = float(np.linalg.norm(direction))
        radius = item["width"] / (2 * length)
        mesh = pv.Arrow(start=item["start"], direction=direction, scale=length,
                        shaft_radius=radius, tip_radius=2.5 * radius)
    elif kind == "mesh":
        faces = np.asarray(item["faces"], dtype=np.int64)
        connectivity = np.column_stack((np.full(len(faces), 3, dtype=np.int64), faces))
        mesh = pv.PolyData(np.asarray(item["vertices"], dtype=float), faces=connectivity.ravel())
    else:
        points = np.asarray(item["points"], dtype=float)
        if kind == "points":
            mesh = pv.PolyData(points)
        else:
            mesh = pv.PolyData(points, lines=np.r_[len(points), np.arange(len(points))])
    if "rotation" in item:
        pivot = item.get("center", mesh.center)
        for rotate, degrees in zip((mesh.rotate_x, mesh.rotate_y, mesh.rotate_z), item["rotation"]):
            if degrees:
                rotate(degrees, point=pivot, inplace=True)
    return mesh


def _label(plotter, item, offset):
    import vtk

    actor = vtk.vtkBillboardTextActor3D()
    actor.SetInput(item["text"])
    actor.SetPosition(*np.add(item["position"], offset))
    style = actor.GetTextProperty()
    style.SetFontSize(18)
    style.SetOpacity(item["opacity"])
    style.SetColor(*(v / 255 for v in bytes.fromhex(item["color"][1:])))
    if not item["text"].isascii():
        # Font selection is local to the host; scene data cannot specify a file.
        import os
        from pathlib import Path

        fonts = Path(os.environ.get("SystemRoot", "C:/Windows")) / "Fonts"
        for name in ("msyh.ttc", "simhei.ttf"):
            if (fonts / name).is_file():
                style.SetFontFamily(vtk.VTK_FONT_FILE)
                style.SetFontFile(str(fonts / name))
                break
    plotter.renderer.add_actor(actor, pickable=False, render=False)


def _instances(objects):
    """Yield the actual geometry and world offsets, also usable without a window."""
    for item in objects:
        repeat = item.get("repeat", {})
        step = np.asarray(repeat.get("offset", _ORIGIN), dtype=float)
        mesh = None if item["type"] == "label" else _geometry(item)
        for n in range(repeat.get("count", 1)):
            yield item, mesh, step * n


def _populate(plotter, objects):
    """Batch by material. Hundreds of repeated elements need only a few draw calls."""
    import pyvista as pv
    from vtkmodules.vtkFiltersCore import vtkAppendPolyData

    groups = {}
    positions = []
    for item, mesh, offset in _instances(objects):
        kind = item["type"]
        if kind == "label":
            _label(plotter, item, offset)
            positions.append([np.add(item["position"], offset)])
            continue
        style = kind if kind in ("points", "polyline") else "surface"
        width = None if style == "surface" else item["width"]
        key = style, item["color"], item["opacity"], item["specular"], width
        if key not in groups:
            groups[key] = vtkAppendPolyData()
        groups[key].AddInputData(mesh.translate(offset, inplace=False) if offset.any() else mesh)

    for (style, color, opacity, specular, width), group in groups.items():
        group.Update()
        merged = pv.wrap(group.GetOutput())
        positions.append(merged.points)
        options = {}
        if style == "points":
            options.update(style="points", point_size=width, render_points_as_spheres=True)
        elif style == "polyline":
            options.update(line_width=width, render_lines_as_tubes=True)
        else:
            # Keep planar facets sharp even when they share material with curved surfaces.
            options.update(smooth_shading=True, split_sharp_edges=True, feature_angle=30)
        plotter.add_mesh(merged, color=color, opacity=opacity, specular=specular, specular_power=24,
                         ambient=0.18, diffuse=0.94, show_scalar_bar=False,
                         reset_camera=False, render=False, **options)
    return np.vstack(positions)


def _fit_camera(vertices, window_size, view_angle, camera=None):
    """Fit a perspective view by moving back along the requested sightline.

    An explicit pose that frames every vertex is preserved exactly. Captured
    interactive poses and close-ups opt out of automatic fitting with fit=False.
    """
    if camera:
        pose = [camera["position"], camera["target"], camera["up"]]
        if not camera.get("fit", True):
            return pose
        target = np.asarray(camera["target"], dtype=float)
        eye = np.subtract(camera["position"], target)
        original_distance = np.linalg.norm(eye)
        view_up = camera["up"]
    else:
        eye = np.array([1.0, -1.55, 1.05])
        target = (vertices.min(axis=0) + vertices.max(axis=0)) * 0.5
        view_up = list(_UP)
    eye /= np.linalg.norm(eye)
    right = np.cross(view_up, eye)
    right /= np.linalg.norm(right)
    up = np.cross(eye, right)
    width, height = window_size
    aspect = width / height if width and height else 1.0
    relative = vertices - target
    projected = np.maximum(abs(relative @ right) / aspect, abs(relative @ up))
    depth = relative @ eye
    required = projected / math.tan(math.radians(view_angle / 2))
    if camera and np.all(original_distance - depth > required):
        return pose
    distance = max(np.max(depth + 1.20 * required), np.max(depth) * 1.05)
    if distance <= 0:
        distance = 1.0
    return [(target + eye * distance).tolist(), target.tolist(), view_up]


def default_scene_camera(scene: dict, width: int = 1400, height: int = 1000) -> dict:
    """Compute the initial pose without creating a plotter or a native window."""
    snapshot = normalize_scene(scene)
    camera = snapshot.get("camera")
    if camera and not camera["fit"]:
        return snapshot["camera"]
    positions = [
        np.add(item["position"], offset) if mesh is None else mesh.points + offset
        for item, mesh, offset in _instances(snapshot["objects"])
    ]
    position, target, up = _fit_camera(np.vstack(positions), (width, height), 30.0, camera)
    return {"position": position, "target": target, "up": up, "fit": False}


def fit_scene_camera(plotter, camera=None) -> None:
    """Fit existing world geometry again once the native widget has its final size."""
    from vtkmodules.util.numpy_support import vtk_to_numpy

    if camera is not None:
        camera = _view(camera, "scene.camera", camera=True)
    positions = []
    for actor in plotter.renderer.actors.values():
        if actor.IsA("vtkBillboardTextActor3D"):
            positions.append([actor.GetPosition()])
        elif actor.IsA("vtkActor"):
            mesh = actor.GetMapper().GetInput()
            if mesh is not None and mesh.GetNumberOfPoints():
                positions.append(vtk_to_numpy(mesh.GetPoints().GetData()))
    if positions:
        plotter.camera_position = _fit_camera(np.vstack(positions), plotter.window_size,
                                              plotter.camera.GetViewAngle(), camera)
        plotter.reset_camera_clipping_range()


def render_scene(plotter, scene: dict) -> None:
    """Populate an existing PyVista plotter or QtInteractor; caller retains ownership."""
    _render_snapshot(plotter, normalize_scene(scene))


def _render_snapshot(plotter, snapshot):
    import pyvista as pv

    # clear() removes actors, but render passes belong to the renderer.
    plotter.disable_ssao()
    plotter.clear()
    plotter.set_background(snapshot["background"])
    plotter.remove_all_lights()
    lights = snapshot.get("lights") or (
        {"position": [-4, -5, 8], "color": "#fff1db", "intensity": 1.0},
        {"position": [5, -1, 3], "color": "#d5e7ff", "intensity": 0.52},
        {"position": [0, 5, 2], "color": "#ffe8d0", "intensity": 0.35},
    )
    for light in lights:
        plotter.add_light(pv.Light(position=light["position"], focal_point=light.get("target", _ORIGIN),
                                   color=light["color"], intensity=light["intensity"]))
    positions = _populate(plotter, snapshot["objects"])
    if snapshot["ambient_occlusion"] and any(item["type"] != "label" for item in snapshot["objects"]):
        diagonal = float(np.linalg.norm(np.ptp(positions, axis=0)))
        if diagonal > 0:
            plotter.enable_ssao(radius=diagonal * 0.03, bias=diagonal * 0.001, kernel_size=64, blur=True)
    plotter.camera_position = _fit_camera(positions, plotter.window_size, plotter.camera.GetViewAngle(),
                                          snapshot.get("camera"))
    plotter.reset_camera_clipping_range()
    plotter.render()


def scene_png(scene: dict, width: int = 1400, height: int = 1000) -> bytes:
    """Render to an in-memory PNG using a separate offscreen VTK render window."""
    import pyvista as pv

    _integer(width, "width", 1, 4096)
    _integer(height, "height", 1, 4096)
    snapshot = normalize_scene(scene)
    output = BytesIO()
    plotter = pv.Plotter(off_screen=True, window_size=(width, height))
    try:
        _render_snapshot(plotter, snapshot)
        plotter.screenshot(filename=output, return_img=False, transparent_background=False)
        return output.getvalue()
    finally:
        plotter.close()
