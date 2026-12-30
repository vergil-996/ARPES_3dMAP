"""外部能谱分析的操作描述及画布右键菜单。"""
from __future__ import annotations

from functools import partial

from PyQt5.QtWidgets import QAction, QMenu

from bandscope.contracts.agent import AgentToolContribution, AuthorizationClass
from bandscope.contracts.services import EXT_SPECTRAL_ANALYSES
from bandscope.ui.parameter_dialog import edit_parameters

from .common import page_params
from .registry import runtime_for_context


def analysis_tools():
    page = {"type": "string", "description": "目标页 ID"}
    params = {"type": "object", "description": "按发现结果中的算法参数定义填写"}
    task = {"task_id": {"type": "string", "description": "提交时返回的任务 ID"}}
    operations = (
        ("discover_external_analyses", "查询外部能谱分析", "查询目标页的算法、适用条件和参数。",
         {"page_id": page}, ["page_id"], AuthorizationClass.READ),
        ("run_external_analysis", "运行外部能谱分析", "对指定页面提交计算，按返回的任务 ID 查询结果页。",
         {"analysis_id": {"type": "string"}, "page_id": page, "params": params,
          "open_view": {"type": "boolean"}, "activate": {"type": "boolean"}},
         ["analysis_id", "page_id"], AuthorizationClass.PROJECT_EDIT),
        ("recompute_external_analysis", "重算外部能谱结果", "按原条件或当前选区重算指定结果页，成功后更新该页。",
         {"result_page_id": page, "params_override": params,
          "mode": {"type": "string", "enum": ["original", "current"], "default": "original"}},
         ["result_page_id"], AuthorizationClass.PROJECT_EDIT),
        ("get_analysis_task", "查询能谱任务", "查询本次会话的进度、终态与结果页 ID。",
         task, ["task_id"], AuthorizationClass.READ),
        ("cancel_analysis_task", "取消能谱任务", "请求停止计算并放弃未登记的结果。",
         task, ["task_id"], AuthorizationClass.PROJECT_EDIT),
    )
    for name, title, description, properties, required, op_class in operations:
        yield AgentToolContribution(
            tool_id="builtin.spectral_analysis." + name, title=title, description_plain=description,
            command_id="builtin.spectral_analysis:" + name, op_class=op_class,
            parameters_schema={"type": "object", "properties": properties,
                               "required": required, "additionalProperties": False},
        )


def _trigger(runtime, page_id, aid, mode, checked=False):
    if runtime._closed:
        return
    try:
        page = runtime._workspace.get_page(page_id)
        if page is None:
            raise ValueError("来源页面已关闭。")
        desc = runtime._ctx.extensions.resolve(EXT_SPECTRAL_ANALYSES, aid).descriptor
        current = page_params(page).get("external_analysis", {}).get("params", {}) if mode else {}
        params = edit_parameters(desc.display_name, desc.metadata.get("schema"), current)
        if params is None:
            return
        if mode:
            name = "recompute_external_analysis"
            kwargs = dict(result_page_id=page_id, params_override=params, mode=mode)
        else:
            name = "run_external_analysis"
            kwargs = dict(page_id=page_id, analysis_id=aid, params=params)
        receipt = runtime._shell.execute_command("builtin.spectral_analysis:" + name, **kwargs)
        if not receipt.ok or not receipt.result.get("ok"):
            runtime._toast("warning", receipt.message if not receipt.ok else receipt.result.get("message"))
    except Exception as exc:
        runtime._toast("warning", str(exc))


def create_analysis_menu(ctx):
    runtime = runtime_for_context(ctx)
    if runtime is None:
        return None
    page = runtime._resolve_page(runtime.context_menu_page_id())
    if page is None:
        return None
    items = runtime.discover_external_analyses(page.page_id)
    record = page_params(page).get("external_analysis") or {}
    if not items and not record:
        return None
    action = QAction("外部能谱分析")
    menu = QMenu()
    action.setMenu(menu)
    action.analysis_menu = menu  # QAction.setMenu 不接管 QMenu 的所有权。
    if record:
        aid = record.get("analysis_id")
        for mode, label in (("original", "按原条件重算"), ("current", "按当前条件重算")):
            option = menu.addAction(label)
            option.setEnabled(any(item["analysis_id"] == aid for item in items))
            option.triggered.connect(partial(_trigger, runtime, page.page_id, aid, mode))
        menu.addSeparator()
    for item in items:
        aid = item["analysis_id"]
        option = menu.addAction(item["display_name"] or aid)
        option.setProperty("analysis_id", aid)
        option.setEnabled(item["available"])
        option.setToolTip(item["unavailable_reason"] or item["description"])
        option.triggered.connect(partial(_trigger, runtime, page.page_id, aid, None))
    return action
