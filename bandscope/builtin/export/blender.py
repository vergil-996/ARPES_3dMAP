# -*- coding: utf-8 -*-
"""Blender 导出编排承接：探测、单页/多页/批量工程任务、更新与复现配置回读。

本模块把插件内的 ``blender_export`` / ``blender_jobs`` 编排与共享纯库
``blender_project`` / ``core.blender_recipe`` 接进 builtin.export；
不复制渲染算法，只做契约适配与事务入口。
"""
from __future__ import annotations

import copy
import datetime
import json
import os
import tempfile
import uuid
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np

SUPPORTED_PROJECT_SCHEMAS = (7, 8, 9, 10, 11, 12, 13)


# ---------------------------------------------------------------------------
# 基础探测包装（旧 exporting 模块只在调用时导入，避免插件激活期副作用）
# ---------------------------------------------------------------------------

def blender_script_path() -> Any:
    from bandscope.builtin.export.blender_export import blender_script_path as _script_path
    return _script_path()


def detect_blender(settings: Any = None, preferred_path: Optional[str] = None) -> Optional[Any]:
    from bandscope.builtin.export.blender_export import detect_blender as _detect
    return _detect(settings=settings, preferred_path=preferred_path)


def remember_blender_path(settings: Any, path: Any) -> None:
    from bandscope.builtin.export.blender_export import remember_blender_path as _remember
    _remember(settings, path)


def blender_version(path: Any, timeout: int = 20) -> str:
    from bandscope.builtin.export.blender_export import blender_version as _version
    return _version(path, timeout=timeout)


def probe_blender(path: Any, timeout: int = 60) -> Dict[str, Any]:
    from bandscope.builtin.export.blender_export import probe_blender as _probe
    return _probe(path, timeout=timeout)


def blender_capabilities(settings: Any = None, preferred_path: Optional[str] = None) -> Dict[str, Any]:
    """只读探测本机 Blender 可用性与脚本路径（不启动导出任务）。"""
    result: Dict[str, Any] = {
        "available": False,
        "executable": "",
        "script": "",
        "supported_schemas": list(SUPPORTED_PROJECT_SCHEMAS),
        "version": "",
        "error": "",
    }
    try:
        result["script"] = str(blender_script_path())
        executable = detect_blender(settings=settings, preferred_path=preferred_path)
    except Exception as exc:
        result["error"] = str(exc)
        return result
    if executable is None:
        return result
    result["available"] = True
    result["executable"] = str(executable)
    try:
        result["version"] = str(blender_version(executable))
    except Exception as exc:
        result["error"] = str(exc)
    return result


def usage_text(metadata: Any, assets_dir_name: str) -> str:
    from bandscope.builtin.export.blender_export import usage_text as _usage
    return _usage(metadata, assets_dir_name)


def validate_blender_recipe_document(path: str) -> Dict[str, Any]:
    from bandscope.core.blender_recipe import BlenderRecipeDocument
    return BlenderRecipeDocument.load(path).data


def load_blender_recipe_document(path: str) -> Dict[str, Any]:
    return validate_blender_recipe_document(path)


def load_blender_project(blend_path: str) -> Any:
    from bandscope.exporting.blender_project import load_blender_project as _load
    return _load(blend_path)


def inspect_blender_project(blend_path: str) -> Dict[str, Any]:
    """Schema 7–13 工程回读与校验摘要。"""
    project = load_blender_project(blend_path)
    schema = int(getattr(project, "schema_version", 0) or 0)
    if schema not in SUPPORTED_PROJECT_SCHEMAS:
        from bandscope.contracts.errors import ContractError, ErrorCode
        raise ContractError(
            ErrorCode.OUTPUT_VALIDATION_FAILED,
            f"Blender 工程 schema {schema} 不在支持范围 7–13 内。",
        )
    warnings = getattr(project, "warnings", [])
    if callable(warnings):
        warnings = warnings()
    return {
        "blend_path": str(project.blend_path),
        "assets_path": str(project.assets_path),
        "schema_version": schema,
        "entry_ids": [str(entry.entry_id) for entry in project.entries],
        "has_recipe": bool(project.recipe is not None),
        "warnings": list(warnings or ()),
    }


# ---------------------------------------------------------------------------
# 页面 -> 冻结解析快照（供 Blender 任务复用）
# ---------------------------------------------------------------------------

def _services(ctx: Any, service_id: str) -> Any:
    try:
        return ctx.get_service(service_id, required=False)
    except Exception:
        return None


def _capture_page_snapshot(ctx: Any, page_id: str) -> Any:
    from bandscope.contracts.errors import ContractError, ErrorCode
    from bandscope.contracts.services import CORE_EXPORT
    service = _services(ctx, CORE_EXPORT)
    capture = getattr(service, "capture_page_snapshot", None)
    if not callable(capture):
        raise ContractError(ErrorCode.INPUT_UNAVAILABLE, "导出服务不可用，无法抓取页面快照。")
    return capture(str(page_id))


def _page_record(ctx: Any, page_id: str) -> Any:
    from bandscope.contracts.errors import ContractError, ErrorCode
    from bandscope.contracts.services import CORE_WORKSPACE
    workspace = _services(ctx, CORE_WORKSPACE)
    if workspace is None:
        raise ContractError(ErrorCode.INPUT_UNAVAILABLE, "工作区服务不可用。")
    page = workspace.get_page(str(page_id))
    if page is None:
        raise ContractError(ErrorCode.PAGE_NOT_FOUND, f"页面不存在：{page_id}")
    return page


def _default_camera() -> Dict[str, Any]:
    return {
        "position": (-260.0, -350.0, 280.0),
        "focal_point": (100.0, 100.0, 100.0),
        "view_up": (0.0, 0.0, -1.0),
        "parallel_projection": False,
        "parallel_scale": 120.0,
        "view_angle": 35.0,
        "clipping_range": (1.0, 2000.0),
    }


def publication_snapshot_from_data(
    page: Any,
    data: Any,
    *,
    view_recipe: Optional[Mapping[str, Any]] = None,
    source_session_id: Optional[str] = None,
    camera: Optional[Mapping[str, Any]] = None,
) -> Any:
    """把只读 DataSnapshot 适配为旧 Blender 任务使用的 PublicationSnapshot。"""
    from bandscope.contracts.data import DataSnapshot
    from bandscope.contracts.errors import ContractError, ErrorCode
    from bandscope.core.drawing_ratio import legacy_full_spacing
    from bandscope.core.display_style import legacy_render_quality
    from bandscope.exporting.publication_models import PublicationSnapshot
    from bandscope.exporting.publication_renderers import compute_level_info

    if not isinstance(data, DataSnapshot):
        raise ContractError(ErrorCode.INPUT_UNAVAILABLE, "Blender 工程导出需要只读 DataSnapshot。")
    volume = np.asarray(data.array, dtype=np.float32)
    if volume.ndim != 3 or volume.size == 0:
        raise ContractError(
            ErrorCode.UNSUPPORTED_FORMAT,
            "Blender 工程导出需要非空三维体数据页面。",
        )
    axes = tuple(getattr(data, "axes", ()) or ())
    full_shape = tuple(int(value) for value in volume.shape)
    coords: Dict[str, np.ndarray] = {}
    coord_sources: Dict[str, str] = {}
    coord_units: Dict[str, Optional[str]] = {}
    axis_titles: List[str] = []
    for index, key in enumerate(("X", "Y", "E")):
        axis = axes[index] if len(axes) > index else None
        values = getattr(axis, "values", None)
        if values is None:
            values_array = np.arange(full_shape[index], dtype=np.float64)
            source = "index"
        else:
            values_array = np.asarray(values, dtype=np.float64).reshape(-1)
            if values_array.size != full_shape[index]:
                values_array = np.arange(full_shape[index], dtype=np.float64)
                source = "index"
            else:
                source = "file"
        coords[key] = values_array
        coord_sources[key] = source
        unit = getattr(axis, "unit", None)
        coord_units[key] = str(unit) if isinstance(unit, str) and unit else None
        label = str(getattr(axis, "label", "") or key)
        axis_titles.append(f"{label} ({unit})" if coord_units[key] else label)
    coords["delay"] = np.asarray([], dtype=np.float64)
    data_bounds = (0, full_shape[0] - 1, 0, full_shape[1] - 1, 0, full_shape[2] - 1)
    spacing = tuple(float(value) for value in legacy_full_spacing(full_shape))
    levels = (10.0, 50.0, 90.0)
    level_info = compute_level_info(volume, levels, include_zero=False)
    page_id = str(getattr(page, "page_id", "") or "") or str(getattr(data, "page_id", "") or "")
    title = str(getattr(page, "title", "") or "")
    payload = {
        "volume": volume,
        "data_bounds": data_bounds,
        "full_shape": full_shape,
        "spacing": spacing,
        "clip_render_bounds": None,
        "include_zero": False,
        "opacity_mode": "linear",
        "opacity_multiplier": None,
        "show_axes": True,
        "viewport_aspect": 1.0,
        "level_info": level_info,
        "intensity_label": "Intensity (a.u.)",
        "axis_titles": axis_titles or ["X", "Y", "E"],
        "enhancement": None,
        "display": {
            "background_style": None,
            "resolved_range": None,
            "state": None,
            "resolved": False,
        },
        "render_quality": legacy_render_quality(),
    }
    snapshot = PublicationSnapshot(
        snapshot_id=uuid.uuid4().hex,
        source_page_id=page_id,
        source_page_title=title,
        page_kind=str(getattr(page, "page_kind", "") or ""),
        view="3d",
        view_family="3d",
        captured_at=datetime.datetime.now().isoformat(timespec="seconds"),
        cmap_name="magma",
        levels_params=levels,
        locked_range=None,
        coords=coords,
        coord_sources=coord_sources,
        coord_units=coord_units,
        camera=dict(camera) if camera is not None else _default_camera(),
        payload=payload,
        source_desc=title,
        home_frame_index=None,
        source_revision=(page_id, str(getattr(data, "data_generation", 0) or 0)),
        source_session_id=source_session_id or str(getattr(data, "source_id", "") or "") or None,
        view_recipe=copy.deepcopy(dict(view_recipe)) if isinstance(view_recipe, Mapping) else None,
        recipe_error="" if isinstance(view_recipe, Mapping) else "missing scientific state",
    )
    return snapshot


def publication_snapshot_for_page(
    ctx: Any,
    page_id: str,
    *,
    view_recipe: Optional[Mapping[str, Any]] = None,
    camera: Optional[Mapping[str, Any]] = None,
) -> Any:
    page = _page_record(ctx, page_id)
    data = _capture_page_snapshot(ctx, page_id)
    return publication_snapshot_from_data(
        page,
        data,
        view_recipe=view_recipe,
        camera=camera,
        source_session_id=str(getattr(page, "source_id", "") or "") or None,
    )


# ---------------------------------------------------------------------------
# Blender 可执行文件解析 / 错误码映射
# ---------------------------------------------------------------------------

def resolve_blender_executable(ctx: Any = None, preferred_path: Optional[str] = None) -> Any:
    preferred = preferred_path
    if not preferred and ctx is not None:
        try:
            store = ctx.settings_store()
            preferred = store.get("blender_path")
        except Exception:
            preferred = None
    return detect_blender(settings=None, preferred_path=preferred or None)


def remember_blender_executable(ctx: Any, path: Any) -> None:
    try:
        store = ctx.settings_store()
        store.set("blender_path", str(path))
    except Exception:
        return None


def _error_code_for(exc: BaseException) -> Any:
    from bandscope.contracts.errors import BandScopeError, ErrorCode
    from bandscope.core.view_recipe import RecipeError
    from bandscope.builtin.export.blender_export import (
        BlenderCapabilityError,
        BlenderExportCancelled,
        BlenderExportError,
        BlenderNotFoundError,
        BlenderOutputExistsError,
        BlenderProcessError,
    )
    from bandscope.exporting.blender_project import BlenderProjectError
    if isinstance(exc, BandScopeError):
        return exc.code
    if isinstance(exc, BlenderOutputExistsError):
        return ErrorCode.FILE_EXISTS
    if isinstance(exc, (BlenderNotFoundError, BlenderCapabilityError)):
        return ErrorCode.INPUT_UNAVAILABLE
    if isinstance(exc, BlenderExportCancelled):
        return ErrorCode.CANCELLED
    if isinstance(exc, BlenderProcessError):
        return ErrorCode.OUTPUT_VALIDATION_FAILED
    if isinstance(exc, BlenderExportError):
        return ErrorCode.OUTPUT_VALIDATION_FAILED
    if isinstance(exc, RecipeError):
        return ErrorCode.RECIPE_INVALID
    if isinstance(exc, BlenderProjectError):
        return ErrorCode.OUTPUT_VALIDATION_FAILED
    if isinstance(exc, (ValueError, OSError)):
        return ErrorCode.INVALID_PARAMS
    return ErrorCode.OUTPUT_VALIDATION_FAILED


def error_code_for(exc: BaseException) -> Any:
    return _error_code_for(exc)


def _require_blender(ctx: Any, blender_path: Optional[str]) -> Any:
    from bandscope.contracts.errors import ContractError, ErrorCode
    executable = resolve_blender_executable(ctx, blender_path)
    if executable is None:
        raise ContractError(
            ErrorCode.INPUT_UNAVAILABLE,
            "未检测到 Blender 可执行文件；请安装 Blender 或在设置中指定 blender_path。",
        )
    return executable


# ---------------------------------------------------------------------------
# 单页 / 多页 / 批量工程导出与更新
# ---------------------------------------------------------------------------

def export_blender_project_from_snapshots(
    ctx: Any,
    snapshots: Sequence[Any],
    *,
    target_path: str,
    overwrite: bool = False,
    save_recipe: bool = False,
    presets: Optional[Mapping[str, bool]] = None,
    volume_mode: Optional[str] = None,
    blender_path: Optional[str] = None,
    cancel_event: Any = None,
    progress: Any = None,
    log_path: Any = None,
) -> Any:
    """用已冻结的 PublicationSnapshot 列表启动真实 ``BlenderProjectExportJob``。"""
    from bandscope.contracts.errors import ContractError, ErrorCode
    from bandscope.builtin.export.blender_jobs import BlenderProjectExportJob
    from bandscope.exporting.blender_project import BlenderProjectRequest

    snapshot_list = list(snapshots or ())
    if not snapshot_list:
        raise ContractError(ErrorCode.INVALID_PARAMS, "Blender 工程导出需要至少一个页面。")
    target = str(target_path or "")
    if not target.strip():
        raise ContractError(ErrorCode.INVALID_PARAMS, "没有给出 Blender 工程输出路径。")
    if not target.lower().endswith(".blend"):
        raise ContractError(ErrorCode.INVALID_PARAMS, "Blender 工程输出文件必须使用 .blend 扩展名。")
    request = BlenderProjectRequest(
        snapshot_list,
        presets,
        **({"volume_mode": volume_mode} if volume_mode is not None else {}),
    )
    executable = _require_blender(ctx, blender_path)
    job = BlenderProjectExportJob(
        request,
        executable,
        target,
        overwrite=bool(overwrite),
        cancel_event=cancel_event,
        progress=progress,
        log_path=log_path,
        save_recipe=bool(save_recipe),
    )
    return job.run()


def export_blender_project(
    ctx: Any,
    *,
    target_path: str,
    page_id: Optional[str] = None,
    page_ids: Optional[Sequence[str]] = None,
    overwrite: bool = False,
    save_recipe: bool = False,
    presets: Optional[Mapping[str, bool]] = None,
    volume_mode: Optional[str] = None,
    blender_path: Optional[str] = None,
    view_recipes: Optional[Mapping[str, Mapping[str, Any]]] = None,
    camera: Optional[Mapping[str, Any]] = None,
    cancel_event: Any = None,
    progress: Any = None,
    log_path: Any = None,
) -> Any:
    """通过旧 ``BlenderProjectExportJob`` 生成/覆盖真实 .blend 工程与配套资产。"""
    from bandscope.contracts.errors import ContractError, ErrorCode

    ids: List[str] = []
    if page_ids is not None:
        ids.extend(str(item) for item in page_ids if str(item or "").strip())
    if page_id is not None and str(page_id).strip():
        ids.append(str(page_id))
    seen = set()
    ordered_ids = []
    for pid in ids:
        if pid in seen:
            continue
        seen.add(pid)
        ordered_ids.append(pid)
    if not ordered_ids:
        raise ContractError(ErrorCode.INVALID_PARAMS, "Blender 工程导出需要至少一个页面。")
    recipes = dict(view_recipes or {})
    snapshots = [
        publication_snapshot_for_page(
            ctx,
            pid,
            view_recipe=recipes.get(pid),
            camera=camera,
        )
        for pid in ordered_ids
    ]
    return export_blender_project_from_snapshots(
        ctx,
        snapshots,
        target_path=target_path,
        overwrite=overwrite,
        save_recipe=save_recipe,
        presets=presets,
        volume_mode=volume_mode,
        blender_path=blender_path,
        cancel_event=cancel_event,
        progress=progress,
        log_path=log_path,
    )


def export_blender_project_receipt(ctx: Any, *, target_path: str, **kwargs: Any) -> Any:
    from bandscope.contracts.errors import BandScopeError, ErrorCode
    from bandscope.contracts.persistence import ExportReceipt
    try:
        result = export_blender_project(ctx, target_path=target_path, **kwargs)
    except Exception as exc:
        code = _error_code_for(exc)
        text = code.value if isinstance(code, ErrorCode) else str(code)
        return ExportReceipt(
            ok=False,
            code=text,
            message=str(exc),
            path=str(target_path) if target_path else None,
            format_id="blender_project",
            bytes_written=0,
        )
    blend_path = str(result.blend_path)
    size = 0
    try:
        size = os.path.getsize(blend_path)
    except OSError:
        size = 0
    recipe_note = f"，复现配置：{result.recipe_path}" if getattr(result, "recipe_path", None) else ""
    return ExportReceipt(
        ok=True,
        code=ErrorCode.OK.value,
        message=f"Blender 工程已导出（{blend_path}{recipe_note}）。",
        path=blend_path,
        format_id="blender_project",
        bytes_written=int(size),
    )


def export_blender_batch(
    ctx: Any,
    page_ids: Any = None,
    target_directory: str = "",
    *,
    overwrite: bool = False,
    save_recipe: bool = False,
    presets: Optional[Mapping[str, bool]] = None,
    volume_mode: Optional[str] = None,
    blender_path: Optional[str] = None,
    view_recipes: Optional[Mapping[str, Mapping[str, Any]]] = None,
    cancel_event: Any = None,
    progress: Any = None,
) -> List[Dict[str, Any]]:
    """批量导出多个页面为独立 .blend 工程（每个页面调用真实工程任务）。"""
    if page_ids is None:
        page_ids = [
            record["page_id"] for record in list_blender_candidate_pages(ctx)
        ]
    directory = str(target_directory or "")
    if directory:
        os.makedirs(directory, exist_ok=True)
    outcomes: List[Dict[str, Any]] = []
    for index, page_id in enumerate(list(page_ids or ()), 1):
        pid = str(page_id)
        filename = f"page-{index:03d}.blend"
        target = os.path.join(directory, filename) if directory else filename
        try:
            result = export_blender_project(
                ctx,
                target_path=target,
                page_id=pid,
                overwrite=bool(overwrite),
                save_recipe=bool(save_recipe),
                presets=presets,
                volume_mode=volume_mode,
                blender_path=blender_path,
                view_recipes=view_recipes,
                cancel_event=cancel_event,
                progress=progress,
            )
        except Exception as exc:
            code = _error_code_for(exc)
            outcomes.append({
                "page_id": pid,
                "ok": False,
                "code": code.value if hasattr(code, "value") else str(code),
                "message": str(exc),
                "path": target,
            })
            continue
        outcomes.append({
            "page_id": pid,
            "ok": True,
            "code": "ok",
            "message": "Blender 工程已导出。",
            "path": str(result.blend_path),
            "assets_path": str(result.assets_path),
            "recipe_path": str(result.recipe_path) if getattr(result, "recipe_path", None) else None,
        })
    return outcomes


def update_blender_project(
    ctx: Any,
    blend_path: str,
    *,
    entry_page_ids: Optional[Mapping[str, str]] = None,
    page_ids: Optional[Sequence[str]] = None,
    updates: Optional[Mapping[str, Any]] = None,
    blender_path: Optional[str] = None,
    cancel_event: Any = None,
    progress: Any = None,
    log_path: Any = None,
) -> Any:
    """读取 Schema 7–13 工程并经由 ``BlenderProjectUpdateJob`` 原位更新资产。"""
    from bandscope.contracts.errors import ContractError, ErrorCode
    from bandscope.builtin.export.blender_jobs import BlenderProjectUpdateJob

    project = load_blender_project(str(blend_path))
    schema = int(getattr(project, "schema_version", 0) or 0)
    if schema not in SUPPORTED_PROJECT_SCHEMAS:
        raise ContractError(
            ErrorCode.OUTPUT_VALIDATION_FAILED,
            f"Blender 工程 schema {schema} 不在支持范围 7–13 内。",
        )
    update_map: Dict[str, Any] = {}
    if updates is not None:
        for entry_id, value in dict(updates).items():
            if isinstance(value, str):
                update_map[str(entry_id)] = publication_snapshot_for_page(ctx, value)
            else:
                update_map[str(entry_id)] = value
    else:
        allowed_pages = {str(item) for item in page_ids} if page_ids is not None else None
        explicit = {str(k): str(v) for k, v in dict(entry_page_ids or {}).items()}
        for entry in project.entries:
            entry_id = str(entry.entry_id)
            if entry_id in explicit:
                source_page_id = explicit[entry_id]
            else:
                metadata = getattr(entry, "metadata", None) or {}
                source = metadata.get("source") if isinstance(metadata, Mapping) else {}
                source_page_id = str(source.get("page_id") or "") if isinstance(source, Mapping) else ""
                if not source_page_id:
                    source_page_id = str(getattr(entry.snapshot, "source_page_id", "") or "")
            if not source_page_id:
                continue
            if allowed_pages is not None and source_page_id not in allowed_pages:
                continue
            update_map[entry_id] = publication_snapshot_for_page(ctx, source_page_id)
    if not update_map:
        raise ContractError(ErrorCode.INVALID_PARAMS, "没有可更新的工程条目。")
    executable = _require_blender(ctx, blender_path)
    job = BlenderProjectUpdateJob(
        project,
        update_map,
        executable,
        cancel_event=cancel_event,
        progress=progress,
        log_path=log_path,
    )
    return job.run()


# ---------------------------------------------------------------------------
# Blender 复现配置加载 / 合并 / 工作区提交（旧 blender_recipe_integration 承接）
# ---------------------------------------------------------------------------

def _validate_recipe_publication(document: Mapping[str, Any]) -> None:
    pub = document.get("publication")
    if not pub:
        return
    from bandscope.core.view_recipe import RecipeError
    from bandscope.exporting.publication_models import OutputOptions, resolve_style
    style_id = pub.get("style_id", "")
    family = str(style_id).split("_")[0]
    if family not in ("1d", "2d", "3d") or resolve_style(family, style_id).style_id != style_id:
        raise RecipeError("复现文件引用的出版样式不受支持。")
    if not isinstance(pub.get("style_params"), dict) or not isinstance(pub.get("overrides"), dict):
        raise RecipeError("出版样式参数无效。")
    output = pub.get("output", {})
    options = OutputOptions.from_json(json.dumps(output))
    if json.loads(options.to_json()) != output:
        raise RecipeError("出版尺寸、分辨率或格式无效。")


def _blender_science_signature(document: Mapping[str, Any], page: Mapping[str, Any]) -> str:
    from bandscope.core.local_enhancement import RENDER_QUALITY_KEY, STATE_KEY
    from bandscope.core.view_recipe import digest
    node = document["recipes"][page["recipe_id"]]
    params = copy.deepcopy(node["params"])
    params.pop(STATE_KEY, None)
    params.pop(RENDER_QUALITY_KEY, None)
    params.pop("_legacy_display", None)
    controls = params.get("control_state") or {}
    controls.pop("render", None)
    (controls.get("image") or {}).pop("rotation_angle", None)
    environment = copy.deepcopy(node.get("environment") or {})
    environment.pop("rotation_angle", None)
    return digest({
        "operation": node["operation"],
        "source_id": node["source_id"],
        "source_page_id": page.get("source_page_id"),
        "data_scope_id": page.get("data_scope_id"),
        "params": params,
        "environment": environment,
        "result_digest": node.get("result_digest"),
    })


def merge_blender_recipe_entries(entries: Sequence[Mapping[str, Any]]) -> Any:
    """把同组多条目旧配方确定性地合并为一个 ViewRecipeDocument + 条目状态。"""
    from bandscope.core.view_recipe import RecipeError, ViewRecipeDocument, state_digest
    if not entries:
        raise RecipeError("Blender 复现配置没有可合并的条目。")
    documents = [entry["recipe"] for entry in entries]
    merged = copy.deepcopy(documents[0])
    merged["pages"] = []
    merged["recipes"] = {}
    merged["results"] = {}
    merged["sources"] = {}
    merged["scopes"] = {}
    merged["plugins"] = []
    pages_by_id: Dict[str, Any] = {}
    target_seen: Dict[str, str] = {}
    states: List[Dict[str, Any]] = []
    source_environment = None
    for entry, document in zip(entries, documents):
        entry_id = str(entry["entry_id"])
        _validate_recipe_publication(document)
        environment = document.get("environment") or {}
        denoise = {
            "denoise_methods": environment.get("denoise_methods"),
            "denoise_controls": environment.get("denoise_controls"),
        }
        if source_environment is None:
            source_environment = denoise
        elif denoise != source_environment:
            raise RecipeError(f"条目 {entry_id} 的源级去噪或数据域不一致，请重新冻结导出。")
        if document["home_page_id"] != merged["home_page_id"]:
            raise RecipeError(f"条目 {entry_id} 的共同祖先不一致，请重新冻结导出。")
        for source_id, source in document["sources"].items():
            previous = merged["sources"].get(source_id)
            comparable = {key: value for key, value in source.items() if key != "path"}
            if previous is not None and {
                    key: value for key, value in previous.items() if key != "path"} != comparable:
                raise RecipeError(f"条目 {entry_id} 的原始数据布局发生冲突。")
            merged["sources"][source_id] = copy.deepcopy(source)
        for scope_id, scope in document["scopes"].items():
            previous = merged["scopes"].get(scope_id)
            if previous is not None and previous != scope:
                raise RecipeError(f"条目 {entry_id} 的数据域 {scope_id} 发生真实冲突。")
            merged["scopes"][scope_id] = copy.deepcopy(scope)
        for key, node in document["recipes"].items():
            previous = merged["recipes"].get(key)
            if previous is not None and previous != node:
                raise RecipeError("处理配方摘要冲突，请重新冻结导出。")
            merged["recipes"][key] = copy.deepcopy(node)
        for plugin in document.get("plugins") or []:
            if plugin not in merged["plugins"]:
                merged["plugins"].append(copy.deepcopy(plugin))
        for page in document["pages"]:
            page_id = page["page_id"]
            signature = _blender_science_signature(document, page)
            previous = pages_by_id.get(page_id)
            if previous is not None and previous[1] != signature:
                raise RecipeError(
                    f"页面“{page.get('title', page_id)}”的重复记录存在真实科学参数冲突，请重新冻结导出。"
                )
            is_target = page_id == document["target_page_id"]
            restored_id = page_id
            if is_target and page_id in target_seen:
                restored_id = f"{page_id}@@{entry_id}"
                if restored_id in pages_by_id:
                    raise RecipeError(f"条目 {entry_id} 的重复页面身份无效。")
                restored = copy.deepcopy(page)
                restored["page_id"] = restored_id
                merged["pages"].append(restored)
                pages_by_id[restored_id] = (restored, signature)
                if page_id in document.get("results", {}):
                    merged["results"][restored_id] = copy.deepcopy(document["results"][page_id])
            elif previous is None:
                restored = copy.deepcopy(page)
                merged["pages"].append(restored)
                pages_by_id[page_id] = (restored, signature)
                if page_id in document.get("results", {}):
                    merged["results"][page_id] = copy.deepcopy(document["results"][page_id])
            if is_target:
                target_seen[page_id] = entry_id
                states.append({
                    "entry_id": entry_id,
                    "target_page_id": restored_id,
                    "view_state": copy.deepcopy(document.get("view_state") or {}),
                    "publication": copy.deepcopy(document.get("publication") or {}),
                    "display_override": copy.deepcopy(entry.get("display_override")),
                })
    merged["target_page_id"] = states[0]["target_page_id"]
    merged["state_digest"] = state_digest(merged)
    return ViewRecipeDocument(merged).validate().data, states


def merge_blender_recipe_document(document: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """校验 Blender 复现配置并按来源分组返回合并后的旧配方与状态。"""
    from bandscope.core.blender_recipe import BlenderRecipeDocument
    validated = BlenderRecipeDocument(copy.deepcopy(dict(document))).validate().data
    entries = {entry["entry_id"]: entry for entry in validated["entries"]}
    groups: List[Dict[str, Any]] = []
    for group in validated["groups"]:
        group_entries = [entries[entry_id] for entry_id in group["entry_ids"]]
        merged, states = merge_blender_recipe_entries(group_entries)
        groups.append({
            "group_id": str(group["group_id"]),
            "document": merged,
            "states": states,
        })
    return groups


def _recipe_failure(code: Any, message: str) -> Dict[str, Any]:
    from bandscope.contracts.errors import ErrorCode
    text = code.value if isinstance(code, ErrorCode) else str(code)
    return {"ok": False, "code": text, "message": str(message), "receipts": []}


def _resolve_blender_source_path(merged: Mapping[str, Any], group_index: int,
                                 source_paths: Any) -> Tuple[Optional[str], str]:
    primary = str(merged.get("primary_source_id") or "")
    source = (merged.get("sources") or {}).get(primary)
    if not isinstance(source, Mapping):
        return None, primary
    candidate = None
    if callable(source_paths):
        try:
            candidate = source_paths(copy.deepcopy(dict(source)))
        except Exception:
            candidate = None
    elif isinstance(source_paths, Mapping):
        source_id = str(source.get("source_id") or primary)
        candidate = (
            source_paths.get(source_id)
            or source_paths.get(str(group_index))
            or source_paths.get(group_index)
            or source_paths.get(primary)
        )
    if not candidate:
        candidate = source.get("path")
    text = str(candidate).strip() if candidate is not None else ""
    return (text or None), primary


def _ordered_legacy_page_ids(merged: Mapping[str, Any]) -> List[str]:
    from bandscope.core.view_recipe import migrate_document_to_schema8
    document = migrate_document_to_schema8(copy.deepcopy(dict(merged)))
    pages = list(document.get("pages") or ())
    by_id = {str(page["page_id"]): page for page in pages}
    order_input = [str(page["page_id"]) for page in pages]
    ordered: List[str] = []
    visiting: set = set()
    visited: set = set()

    def visit(page_id: str) -> None:
        if page_id in visited or page_id in visiting:
            return
        visiting.add(page_id)
        page = by_id.get(page_id) or {}
        parent = page.get("parent_page_id")
        if isinstance(parent, str) and parent in by_id and parent != page_id:
            visit(parent)
        visiting.remove(page_id)
        visited.add(page_id)
        ordered.append(page_id)

    for page_id in order_input:
        visit(page_id)
    return ordered


def apply_blender_display_override(
    params: Mapping[str, Any],
    override: Optional[Mapping[str, Any]],
) -> Dict[str, Any]:
    """把 Blender 条目显示覆写写入 2.0 页面参数（纯函数，不触碰活动窗口）。"""
    from bandscope.core.display_style import create_display_state
    from bandscope.core.local_enhancement import STATE_KEY

    result = copy.deepcopy(dict(params or {}))
    if not override:
        return result
    display = copy.deepcopy(dict(override.get("display") or {}))
    style = display.get("background_style")
    controls = result.get("control_state")
    if not isinstance(controls, dict):
        controls = {}
        result["control_state"] = controls
    render = controls.get("render")
    if not isinstance(render, dict):
        render = {}
        controls["render"] = render
    levels = override.get("levels", (0.0, 50.0, 100.0))
    for key, value in zip(("s_low", "s_gamma", "s_up"), levels):
        existing = render.get(key)
        entry = dict(existing) if isinstance(existing, Mapping) else {}
        entry["value"] = value
        render[key] = entry
    if style is not None:
        render["display_style"] = copy.deepcopy(style)
        result["display_style"] = copy.deepcopy(style)
    render["display_range"] = display.get("resolved_range")
    if override.get("cmap") is not None:
        result["colormap"] = str(override.get("cmap"))
    removed = set(override.get("removed_effects") or ())
    if "local_enhancement" in removed:
        result[STATE_KEY] = create_display_state(style)
    elif style is not None:
        state = result.get(STATE_KEY)
        if isinstance(state, dict):
            updated_state = copy.deepcopy(state)
            updated_state["background"] = copy.deepcopy(style)
            result[STATE_KEY] = updated_state
    if "opacity_multiplier" in removed:
        result["_restored_effect"] = False
        result["opacity_multiplier"] = None
    elif "opacity_multiplier" in override:
        result["opacity_multiplier"] = copy.deepcopy(override.get("opacity_multiplier"))
    for key in ("render_quality", "include_zero", "opacity_mode"):
        if key in override:
            result[key] = copy.deepcopy(override.get(key))
    if override.get("relock_full_range"):
        result["relock_full_range"] = True
    return result


def _apply_workspace_display_override(workspace: Any, page_id: str,
                                      override: Optional[Mapping[str, Any]]) -> bool:
    if not override:
        return False
    try:
        page = workspace.get_page(str(page_id))
    except Exception:
        page = None
    if page is None:
        return False
    provenance = getattr(page, "provenance", None)
    params = provenance.get("params") if isinstance(provenance, Mapping) else {}
    params = params if isinstance(params, Mapping) else {}
    updated = apply_blender_display_override(params, override)
    changes = {
        key: value for key, value in updated.items()
        if not str(key).startswith("__bandscope_") and params.get(key) != value
    }
    if not changes:
        return False
    try:
        receipt = workspace.update_page_params(str(page_id), changes, recompute=False)
    except Exception:
        return False
    return bool(getattr(receipt, "ok", False))


def _rollback_blender_commit(workspace: Any, created_pages: Sequence[str],
                             before_active: Optional[str]) -> None:
    for page_id in reversed(list(created_pages)):
        try:
            workspace.delete_page(str(page_id))
        except Exception:
            pass
    if before_active:
        try:
            if str(workspace.active_source_id() or "") != str(before_active):
                workspace.switch_source(str(before_active))
        except Exception:
            pass


def commit_blender_recipe(
    ctx: Any,
    path: str,
    *,
    source_paths: Optional[Any] = None,
) -> Dict[str, Any]:
    """加载 Blender 复现配置、预检来源 SHA-256 与导出设置，再经 core.persistence 提交。

    ``source_paths`` 可为 {source_id: path}、{组序号: path} 映射或可调用对象；
    未给出时使用合并配方内保留的来源路径。所有来源在首次提交前一起完成
    SHA-256 与结构预检；逐组页面经公开持久化契约恢复，失败时回滚已建页面。
    """
    from bandscope.contracts.errors import ErrorCode
    from bandscope.contracts.services import CORE_PERSISTENCE, CORE_WORKSPACE
    from bandscope.core.view_recipe import RecipeError, file_digest
    from bandscope.exporting.blender_project import request_from_recipe_settings

    document = load_blender_recipe_document(str(path))
    groups = merge_blender_recipe_document(document)
    persistence = _services(ctx, CORE_PERSISTENCE)
    workspace = _services(ctx, CORE_WORKSPACE)
    if persistence is None:
        return {
            "ok": False,
            "code": ErrorCode.INPUT_UNAVAILABLE.value,
            "message": "持久化服务不可用，无法提交 Blender 复现配置。",
            "receipts": [],
        }
    if workspace is None:
        return {
            "ok": False,
            "code": ErrorCode.INPUT_UNAVAILABLE.value,
            "message": "工作区服务不可用，无法提交 Blender 复现配置。",
            "receipts": [],
        }
    try:
        request_from_recipe_settings(document.get("export_settings") or {}, [object()])
    except Exception as exc:
        return _recipe_failure(ErrorCode.RECIPE_INVALID, f"Blender 导出设置无效：{exc}")
    prepared: List[Dict[str, Any]] = []
    for index, group in enumerate(groups, 1):
        merged = copy.deepcopy(group["document"])
        candidate, primary = _resolve_blender_source_path(merged, index, source_paths)
        source = (merged.get("sources") or {}).get(primary)
        if not isinstance(source, Mapping):
            return _recipe_failure(
                ErrorCode.RECIPE_INVALID, f"来源分组 {group['group_id']} 缺少主数据源描述。"
            )
        if not candidate:
            return _recipe_failure(
                ErrorCode.INVALID_PARAMS,
                f"来源分组 {group['group_id']} 缺少原始 NPZ 路径；请提供 source_paths 重定位。",
            )
        try:
            actual_sha = file_digest(candidate)
        except Exception as exc:
            return _recipe_failure(
                ErrorCode.RECIPE_INVALID, f"来源 {index} 的原始数据无法读取：{exc}"
            )
        expected_sha = str(source.get("sha256") or "")
        if expected_sha and actual_sha != expected_sha:
            return _recipe_failure(
                ErrorCode.RECIPE_INVALID,
                f"来源 {index} 所选 NPZ 的 SHA-256 与原始数据不一致，未新增任何数据源。",
            )
        try:
            ordered_ids = _ordered_legacy_page_ids(merged)
        except RecipeError as exc:
            return _recipe_failure(ErrorCode.RECIPE_INVALID, str(exc))
        except Exception as exc:
            return _recipe_failure(
                ErrorCode.RECIPE_INVALID, f"来源分组 {group['group_id']} 的复现配置无效：{exc}"
            )
        prepared.append({
            "group": group,
            "merged": merged,
            "primary": primary,
            "source_path": candidate,
            "ordered_ids": ordered_ids,
        })
    known_pages: set = set()
    before_active = None
    try:
        known_pages = {str(page.page_id) for page in (workspace.list_pages() or ())}
        before_active = workspace.active_source_id()
    except Exception:
        pass
    receipts: List[Any] = []
    created_pages: List[str] = []
    selections: List[Any] = []
    for item in prepared:
        group = item["group"]
        merged = item["merged"]
        primary = item["primary"]
        source_dict = dict(merged["sources"][primary])
        source_dict["path"] = item["source_path"]
        merged["sources"][primary] = source_dict
        fd, temporary = tempfile.mkstemp(prefix=".bandscope-blender-recipe-", suffix=".bsview.json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                json.dump(merged, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            receipt = persistence.load_recipe(temporary)
        finally:
            try:
                os.unlink(temporary)
            except OSError:
                pass
        receipts.append(receipt)
        if not bool(getattr(receipt, "ok", False)):
            message = str(getattr(receipt, "message", "") or "提交 Blender 复现配置失败。")
            code = str(getattr(receipt, "code", "") or ErrorCode.RECIPE_INVALID.value)
            _rollback_blender_commit(workspace, created_pages, before_active)
            return {"ok": False, "code": code, "message": message, "receipts": receipts}
        try:
            new_pages = [
                page for page in (workspace.list_pages() or ())
                if str(page.page_id) not in known_pages
            ]
        except Exception:
            new_pages = []
        id_map = {}
        for doc_id, page in zip(item["ordered_ids"], new_pages):
            id_map[str(doc_id)] = page
        known_pages.update(str(page.page_id) for page in new_pages)
        created_pages.extend(str(page.page_id) for page in new_pages)
        for state in group["states"]:
            target = id_map.get(str(state["target_page_id"]))
            if target is None:
                continue
            page_id = str(target.page_id)
            if state.get("display_override"):
                _apply_workspace_display_override(workspace, page_id, state["display_override"])
            source_id = getattr(target, "source_id", None)
            if source_id is not None:
                selections.append((str(source_id), page_id))
    return {
        "ok": True,
        "code": ErrorCode.OK.value,
        "message": f"Blender 复现配置已提交（{len(groups)} 个来源分组）。",
        "receipts": receipts,
        "export_settings": copy.deepcopy(document.get("export_settings") or {}),
        "selections": selections,
    }


def load_recipe_by_format(
    ctx: Any,
    path: str,
    *,
    source_paths: Optional[Any] = None,
) -> Dict[str, Any]:
    """按复现文件顶层 format 分发：view 配方走持久化服务，Blender 配方走 export 提交。"""
    from bandscope.contracts.errors import ErrorCode
    from bandscope.contracts.services import CORE_PERSISTENCE
    from bandscope.core.blender_recipe import BLENDER_RECIPE_FORMAT
    from bandscope.core.view_recipe import FORMAT as VIEW_RECIPE_FORMAT

    try:
        with open(str(path), encoding="utf-8-sig") as stream:
            document = json.load(stream)
    except (OSError, ValueError, TypeError) as exc:
        return {
            "ok": False,
            "code": ErrorCode.RECIPE_INVALID.value,
            "message": f"无法读取复现文件：{exc}",
            "receipts": [],
        }
    fmt = str(document.get("format") or "") if isinstance(document, Mapping) else ""
    if fmt == BLENDER_RECIPE_FORMAT:
        result = commit_blender_recipe(ctx, str(path), source_paths=source_paths)
        result["format"] = BLENDER_RECIPE_FORMAT
        return result
    if fmt == VIEW_RECIPE_FORMAT:
        persistence = _services(ctx, CORE_PERSISTENCE)
        if persistence is None:
            return {
                "ok": False,
                "code": ErrorCode.INPUT_UNAVAILABLE.value,
                "message": "持久化服务不可用，无法载入视图配方。",
                "format": VIEW_RECIPE_FORMAT,
                "receipts": [],
            }
        receipt = persistence.load_recipe(str(path))
        return {
            "ok": bool(getattr(receipt, "ok", False)),
            "code": str(getattr(receipt, "code", "") or ""),
            "message": str(getattr(receipt, "message", "") or ""),
            "receipt": receipt,
            "receipts": [receipt],
            "format": VIEW_RECIPE_FORMAT,
        }
    return {
        "ok": False,
        "code": ErrorCode.RECIPE_INVALID.value,
        "message": "不是受支持的 BandScope 复现文件格式。",
        "receipts": [],
    }


# ---------------------------------------------------------------------------
# 页面枚举
# ---------------------------------------------------------------------------

def list_blender_exportable_pages(ctx: Any) -> List[Dict[str, Any]]:
    """列出当前工作区中显式声明 blender_project 导出格式的页面。"""
    from bandscope.contracts.services import CORE_EXPORT, CORE_WORKSPACE

    try:
        workspace = ctx.get_service(CORE_WORKSPACE, required=False)
        service = ctx.get_service(CORE_EXPORT, required=False)
    except Exception:
        return []
    if workspace is None or service is None:
        return []
    records: List[Dict[str, Any]] = []
    try:
        pages = tuple(workspace.list_pages() or ())
    except Exception:
        return []
    for page in pages:
        page_id = str(getattr(page, "page_id", "") or "")
        if not page_id:
            continue
        try:
            formats = tuple(service.list_formats(page_id) or ())
        except Exception:
            formats = ()
        if "blender_project" in formats:
            records.append({
                "page_id": page_id,
                "title": str(getattr(page, "title", "") or ""),
                "page_kind": str(getattr(page, "page_kind", "") or ""),
                "source_id": getattr(page, "source_id", None),
            })
    return records


def list_blender_candidate_pages(ctx: Any) -> List[Dict[str, Any]]:
    """列出可导出 Blender 工程的 3D 页面（按页型提供者声明的 surface_kind 或格式）。"""
    from bandscope.contracts.services import CORE_WORKSPACE, EXT_PAGE_TYPES

    try:
        workspace = ctx.get_service(CORE_WORKSPACE, required=False)
        providers = tuple(ctx.contributions(EXT_PAGE_TYPES) or ())
    except Exception:
        return []
    if workspace is None:
        return []
    providers_by_kind = {}
    for provider in providers:
        kind = str(getattr(provider, "page_kind", "") or "")
        if kind:
            providers_by_kind.setdefault(kind, provider)
    records: List[Dict[str, Any]] = []
    try:
        pages = tuple(workspace.list_pages() or ())
    except Exception:
        return []
    for page in pages:
        page_id = str(getattr(page, "page_id", "") or "")
        kind = str(getattr(page, "page_kind", "") or "")
        provider = providers_by_kind.get(kind)
        if not page_id or provider is None:
            continue
        if bool(getattr(provider, "is_missing_plugin_placeholder", False)):
            continue
        formats = tuple(getattr(provider, "export_formats", ()) or ())
        surface_kind = str(getattr(provider, "surface_kind", "") or "")
        if "blender_project" in formats or surface_kind == "3d":
            records.append({
                "page_id": page_id,
                "title": str(getattr(page, "title", "") or ""),
                "page_kind": kind,
                "source_id": getattr(page, "source_id", None),
            })
    return records


__all__ = [
    "SUPPORTED_PROJECT_SCHEMAS",
    "apply_blender_display_override",
    "blender_capabilities",
    "blender_script_path",
    "blender_version",
    "commit_blender_recipe",
    "detect_blender",
    "error_code_for",
    "export_blender_batch",
    "export_blender_project",
    "export_blender_project_from_snapshots",
    "export_blender_project_receipt",
    "inspect_blender_project",
    "list_blender_candidate_pages",
    "list_blender_exportable_pages",
    "load_blender_project",
    "load_blender_recipe_document",
    "load_recipe_by_format",
    "merge_blender_recipe_document",
    "merge_blender_recipe_entries",
    "probe_blender",
    "publication_snapshot_for_page",
    "publication_snapshot_from_data",
    "remember_blender_executable",
    "remember_blender_path",
    "resolve_blender_executable",
    "update_blender_project",
    "usage_text",
    "validate_blender_recipe_document",
]
