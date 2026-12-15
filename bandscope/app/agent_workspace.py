"""Desktop actions on resolved, authorized pages. Invoked on the Qt thread."""
import copy
from dataclasses import replace

from bandscope.agent.tools import Rejected
from bandscope.rendering.refresh_pipeline import RefreshCause
from bandscope.ui.view_grid import MAX_VIEWS


def _room(ws):
    if len(ws.view_order) >= MAX_VIEWS:
        raise Rejected("view_limit")


def _clone(w, spec, title):
    if spec.page_kind == "control_panel":
        raise Rejected("unsupported_page_kind")
    if spec.page_id == w.left_workspace.current_page_id:
        w._persist_active_page_state()
    pid = w._make_page_id()
    duplicate = replace(spec, page_id=pid, params=copy.deepcopy(spec.params),
                        title=w._make_unique_page_title(title or f"{spec.title} 副本"),
                        source_page_id=spec.page_id, source_title=spec.title, group_id=None,
                        auto_title=None, title_overridden=bool(title), activation_seq=0, closeable=True)
    boxes = w.selection_controller.page_selections
    boxes.copy_page(spec.page_id, pid)
    try:
        w._publish_result_page(duplicate)
    finally:
        if w.left_workspace.page_by_id(pid) is None:
            boxes.clear_page(pid)
    return pid


def _state(w, pid, summary):
    ws = w.left_workspace
    return dict(ok=True, summary=summary, source_id=w.source_manager.active_id,
                page_id=pid, focused_page_id=ws.current_page_id, view_id=ws.view_for_page(pid),
                view_count=len(ws.view_order), zoomed=bool(w._view_is_zoomed()))


def manage_view(w, target, args):
    action = args["action"]
    pid = target.spec.page_id
    if not target.is_active_source:
        if action != "switch_source" or not w.activate_source(target.source_id):
            raise Rejected("inactive_source")
    ws = w.left_workspace
    vid = ws.view_for_page(pid)
    title = args.get("title", "").strip()
    if action == "new":
        _room(ws)
        w._set_view_zoom(False)
        pid = _clone(w, target.spec, title)
        summary = "已复制页面并新建视图"
    elif action in ("activate", "switch_source", "open", "zoom", "unzoom"):
        if action == "open" and not vid:
            _room(ws)
        if action in ("open", "unzoom"):
            w._set_view_zoom(False)
        if vid:
            w.view_controller.on_view_clicked(vid)
        elif action == "open" or not ws.active_view_id:
            w.view_controller.on_page_drop_requested(pid)
        else:
            ws.activate_page(pid)
        if action == "zoom":
            w._set_view_zoom(True)
        summary = "已切换视图"
    elif action == "close":
        if not vid or not ws.close_view(vid):
            raise Rejected("view_not_open")
        summary = "已关闭视图，页面保留"
    elif action == "swap":
        other = args.get("other_page_id")
        second = ws.view_for_page(other)
        if (other not in target.session.page_ids or not vid or not second
                or vid == second or not ws.swap_views(vid, second)):
            raise Rejected("invalid_arguments")
        summary = "已交换视图位置"
    elif action == "rename":
        if not title or not ws.apply_page_rename(pid, title):
            raise Rejected("invalid_arguments")
        summary = "页面已改名"
    elif action == "delete_page":
        if pid == ws.home_page_id or not ws.delete_page(pid):
            raise Rejected("protected_page")
        summary = "已删除页面及其子页"
    elif action == "refresh" and target.is_current_page:
        w.request_refresh(RefreshCause.DATA_SOURCE, immediate=True)
        summary = "已请求刷新"
    else:
        raise Rejected("stale_target", reason="target_changed", field="page_id",
                       executed=False, requires_user=False,
                       next_action="当前页面不能执行该视图动作：请先调用 describe_page 或 get_workspace "
                                   "核对页面与视图状态，再只重试该步骤。")
    if action in ("new", "open", "activate", "switch_source", "zoom", "unzoom"):
        if not ws.view_for_page(pid) or ws.current_page_id != pid:
            raise Rejected("view_not_open")
    return _state(w, pid, summary)


def _find_page_spec(window, source_id, page_id):
    manager = getattr(window, "source_manager", None)
    ws = getattr(window, "left_workspace", None)
    if ws is not None:
        try:
            spec = ws.page_by_id(page_id)
        except Exception:
            spec = None
        if spec is not None:
            owner = None
            getter = getattr(manager, "owner_of", None) if manager is not None else None
            if callable(getter):
                try:
                    owner = getter(page_id)
                except Exception:
                    owner = None
            if owner is None or str(owner) == str(source_id):
                return spec
    session = None
    getter = getattr(manager, "get", None) if manager is not None else None
    if callable(getter):
        try:
            session = getter(source_id)
        except Exception:
            session = None
    state = getattr(session, "state", None) or {}
    pages = ((state.get("workspace") or {}).get("pages") or ())
    for spec in pages:
        if str(getattr(spec, "page_id", "")) == str(page_id):
            return spec
    return None


def fork_page(window, source_id, page_id, *, title=""):
    """以页面当前（修改前）状态建立一个独立页面：不切页、不开视图、不抢焦点。"""
    source_id, page_id = str(source_id or ""), str(page_id or "")
    spec = _find_page_spec(window, source_id, page_id)
    if spec is None:
        raise Rejected("stale_target", reason="page_deleted", field="page_id", executed=False,
                       requires_user=False, next_action="页面已不存在，请重新核对处理对象。")
    if getattr(spec, "page_kind", "") == "control_panel":
        raise Rejected("unsupported_page_kind")
    manager = getattr(window, "source_manager", None)
    ws = getattr(window, "left_workspace", None)
    active_id = getattr(manager, "active_id", None) if manager is not None else None
    if str(active_id or "") == source_id and ws is not None \
            and str(getattr(ws, "current_page_id", "") or "") == page_id:
        persist = getattr(window, "_persist_active_page_state", None)
        if callable(persist):
            try:
                persist()
            except Exception:
                pass
    base_title = str(title or "").strip() or (str(getattr(spec, "title", "") or "页面") + " 副本")
    maker = getattr(window, "_make_page_id", None)
    pid = str(maker()) if callable(maker) else ""
    if not pid:
        raise Rejected("operation_failed")
    unique = getattr(window, "_make_unique_page_title", None)
    if callable(unique):
        try:
            base_title = unique(base_title)
        except Exception:
            pass
    params = copy.deepcopy(getattr(spec, "params", None) or {})
    duplicate = replace(spec, page_id=pid, params=params, title=base_title,
                        source_page_id=spec.page_id, source_title=spec.title,
                        group_id=None, auto_title=None, title_overridden=bool(title),
                        activation_seq=0, closeable=True)
    boxes = getattr(getattr(window, "selection_controller", None), "page_selections", None)
    if boxes is not None and callable(getattr(boxes, "copy_page", None)):
        try:
            boxes.copy_page(spec.page_id, pid)
        except Exception:
            pass
    if str(active_id or "") == source_id and ws is not None:
        adder = getattr(window, "_add_page_inactive_to_active_session", None)
        if callable(adder):
            adder(duplicate)
        elif callable(getattr(ws, "add_page_inactive", None)):
            ws.add_page_inactive(duplicate)
        else:
            ws.add_page(duplicate)
    else:
        session = None
        getter = getattr(manager, "get", None) if manager is not None else None
        if callable(getter):
            try:
                session = getter(source_id)
            except Exception:
                session = None
        state = getattr(session, "state", None)
        workspace = state.setdefault("workspace", {}) if isinstance(state, dict) else {}
        pages = workspace.setdefault("pages", [])
        pages.append(duplicate)
        order = workspace.setdefault("order", [])
        if duplicate.page_id != workspace.get("home") and duplicate.page_id not in order:
            order.append(duplicate.page_id)
        register = getattr(manager, "register_page", None) if manager is not None else None
        if callable(register):
            register(source_id, duplicate.page_id)
    return {"ok": True, "source_id": source_id, "page_id": pid, "title": duplicate.title,
            "spec": duplicate, "source_page_id": spec.page_id}


def create_result(session, target, action, axis):
    w = session.window
    ws = w.left_workspace
    pid = target.spec.page_id
    if action == "copy_curve":
        if not w._copy_current_curve_to_clipboard(show_message=False):
            raise Rejected("unsupported_page_kind")
        session.copied_curve = w.curve_clipboard
        return _state(w, pid, "已复制曲线")
    _room(ws)
    if action in ("slice_xy", "slice_xz", "slice_yz"):
        if not w._camera_view_active():
            raise Rejected("unsupported_page_kind")
        w.on_canvas_axis_slice(action[-2:])
    elif action == "log":
        w._apply_log_to_current_curves(show_message=False)
    elif action == "paste_curve":
        if session.copied_curve is None or session.copied_curve is not w.curve_clipboard:
            raise Rejected("copy_curve_first")
        w._paste_curve_to_comparison_page(show_message=False)
    else:
        key = "builtin:" + action
        if not w._integration_action_available(key, target.spec):
            raise Rejected("unsupported_page_kind")
        if action == "second_derivative":
            if axis != "E" and not w._camera_view_active():
                raise Rejected("unsupported_page_kind")
            result = w._build_second_derivative_spec(derivative_axis=("X", "Y", "E").index(axis))
            if result:
                result.title = w._make_unique_page_title(result.title)
                w._publish_result_page(result)
        else:
            if (action == "slice_dos" and target.spec.page_kind != "home"
                    and w.selection_controller.selection is None):
                raise Rejected("no_selections")
            w._on_page_create_requested(pid, key)
    if ws.current_page_id == pid:
        raise Rejected("result_unavailable")
    w._set_view_zoom(False)
    return _state(w, ws.current_page_id, "已生成分析视图 · " + action)
