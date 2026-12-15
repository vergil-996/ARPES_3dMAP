# -*- coding: utf-8 -*-
"""BandScope 2.0 架构不变量静态守护。

Wave 0 冻结契约时建立，此后每次合入必跑。检查全部基于 AST 静态解析，不导入被
检查的业务模块；唯一例外是「契约包导入不拉起 Qt」的子进程探针。

规则对应 docs/plans/full-pluginization.md §3 的四条铁律：

1. 单向依赖：``kernel/`` 不导入 ``builtin/*`` 与 ``plugins/*``；``contracts/`` 除
   ``ui.py`` 外不导入 Qt/VTK/Matplotlib/pyvista/siui；共享纯库不导入
   ``builtin/*`` 与 ``plugins/*`` 且导入无副作用；插件之间不互相私导，插件不导入
   主窗口内部模块。
2. 零业务特判：通用层与共享纯库不出现按业务页面类型硬编码的 ``page_kind`` 分派。
3. 内外同权：随附清单与 ``bandscope/builtin/`` 目录一致。
4. 旧架构清退：Wave 5 严格模式下旧文件必须已删除、遗留白名单必须为空。

**「导入无副作用」是静态代理，不是运行时证明。** 它禁止模块顶层（含类体）出现裸调用
语句、循环、with、非导入回退的 try、会产生菜单/工具/线程/定时器/注册的构造调用，以及
未被白名单接受的装饰器调用。它无法判断任意函数调用是否纯净：既不匹配副作用记号、
也不在 ``PURE_DECORATOR_CALLS`` 里的调用不会被发现。纯同步原语（如模块级锁）不算
副作用。

**扫描范围在 Wave 0 允许为空**（``kernel/`` 与 ``builtin/*`` 尚未建立）：目录为空时
该规则以 ``skipTest`` 明确跳过并写明原因；严格模式下缺目录直接失败。

Wave 0 时共享纯库里的既有存量登记在 ``IMPORT_SIDE_EFFECT_ALLOWLIST`` 与
``PAGE_KIND_ALLOWLIST``，每条都必须仍然违规（债务还清即必须移除），并在严格模式下清零。
"""
from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

REPO_ROOT = Path(__file__).resolve().parents[2]
BANDSCOPE = REPO_ROOT / "bandscope"
PLUGINS = REPO_ROOT / "plugins"
INVENTORY_DOC = REPO_ROOT / "docs" / "plans" / "full-pluginization-inventory.md"

#: Wave 5 启用严格模式：旧文件必须已删除、遗留白名单必须为空、扫描目录必须齐全。
STRICT_MODE = os.environ.get("BANDSCOPE_INVARIANTS_STRICT", "") == "1"

#: 共享纯库（禁止导入 builtin/plugins，导入无副作用）。
SHARED_PURE_PACKAGES: Tuple[str, ...] = ("core", "processing", "rendering", "ui", "exporting")

#: 契约层唯一允许导入 Qt 的文件。
UI_CONTRACT_MODULE = "bandscope/contracts/ui.py"

#: 契约层禁止导入的界面与绘图库。
FORBIDDEN_CONTRACT_IMPORTS: Tuple[str, ...] = ("PyQt5", "vtk", "pyvista", "matplotlib", "siui")

#: 零业务特判规则的适用范围（通用层）。
GENERIC_LAYER_DIRS: Tuple[str, ...] = (
    "kernel",
    "builtin/shell",
    "builtin/workspace",
    "builtin/canvas",
    "builtin/persistence",
    "builtin/export",
    "builtin/agent",
)

#: page_kind 扫描范围 = 通用层 + 共享纯库。共享纯库同样不得留业务分派。
PAGE_KIND_SCAN_DIRS: Tuple[str, ...] = GENERIC_LAYER_DIRS + SHARED_PURE_PACKAGES

#: 配方迁移器保留 Schema 1–7 历史静态白名单，豁免硬编码检查（显式文件清单）。
PAGE_KIND_EXEMPT_FILES: Dict[str, str] = {
    "bandscope/core/view_recipe.py": "配方迁移器保留 Schema 1–7 历史静态白名单",
}

#: Wave 5 必须删除的旧架构文件（对应核销矩阵 §2.2 的退役与迁入项）。
LEGACY_FILES: Tuple[str, ...] = (
    "bandscope/app/refactored_app.py",
    "bandscope/app/qt_bootstrap.py",
    "plugin_api.py",
    "theme.py",
    "ui_controls.py",
    "bandscope/agent/policy.py",
    "bandscope/extensions/api.py",
    "bandscope/extensions/plugin_host.py",
    "bandscope/extensions/analysis_host.py",
    "bandscope/extensions/derived_host.py",
    "bandscope/extensions/volume_intro.py",
    "bandscope/extensions/sandbox.py",
    "bandscope/extensions/compat.py",
    "bandscope/extensions/plugin_manager.py",
    "bandscope/extensions/plugin_store.py",
    "bandscope/extensions/projects.py",
    "bandscope/extensions/packaging.py",
    "bandscope/extensions/trial.py",
    "bandscope/extensions/trust.py",
    "bandscope/extensions/ui.py",
    "bandscope/extensions/catalog.py",
    "bandscope/extensions/upgrade.py",
    "bandscope/extensions/api_reference.py",
    "bandscope/extensions/plugin_dialog.py",
    "bandscope/extensions/plugin_settings_dialog.py",
)

#: 核销矩阵 §2.2 标注「分别迁入对应随附插件」的 bandscope/ui/* 业务与容器控件。
#: Wave 1 的 workspace / canvas 只是包装它们；Wave 5 必须把代码迁进插件并删除这些文件。
LEGACY_UI_BUSINESS_MODULES: Tuple[str, ...] = (
    "bandscope/ui/settings_dialog.py",
    "bandscope/ui/result_workspace.py",
    "bandscope/ui/view_grid.py",
    "bandscope/ui/page_tree.py",
    "bandscope/ui/source_switcher.py",
    "bandscope/ui/view_mime.py",
    "bandscope/ui/blank_control_page.py",
    "bandscope/ui/axis_assignment_dialog.py",
    "bandscope/ui/drawing_ratio_dialog.py",
    "bandscope/ui/canvas_overlay.py",
    "bandscope/ui/view_frame_overlay.py",
    "bandscope/ui/plot_coordinate_tooltip.py",
    "bandscope/ui/axis_title_controller.py",
    "bandscope/ui/slice_locator.py",
    "bandscope/ui/page_render_control.py",
    "bandscope/ui/camera_view_controls.py",
    "bandscope/ui/levels_controls.py",
    "bandscope/ui/colormap_selector.py",
    "bandscope/ui/opacity_controls.py",
    "bandscope/ui/opacity_interpolation_switch.py",
    "bandscope/ui/rotation_dial.py",
    "bandscope/ui/axis_interval_bar.py",
    "bandscope/ui/axis_interval_controller.py",
    "bandscope/ui/timeline_bar.py",
    "bandscope/ui/denoise_pipeline.py",
    "bandscope/ui/denoise_control_utils.py",
    "bandscope/ui/crop_controls.py",
    "bandscope/ui/selection_box_controls.py",
    "bandscope/ui/interactive_crop_box.py",
    "bandscope/ui/enhancement_controls.py",
    "bandscope/ui/path_slice_controls.py",
    "bandscope/ui/momentum_calibration_dialog.py",
    "bandscope/ui/energy_calibration_dialog.py",
    "bandscope/ui/agent_cards.py",
    "bandscope/ui/agent_common.py",
    "bandscope/ui/agent_config.py",
    "bandscope/ui/agent_dialog.py",
    "bandscope/ui/agent_export_dialog.py",
    "bandscope/ui/agent_pet.py",
    "bandscope/ui/agent_settings.py",
)

#: 顶层构造调用里代表菜单、工具、线程、定时器、注册或进程启动的记号。
SIDE_EFFECT_TOKENS: Tuple[str, ...] = (
    "QAction",
    "QMenu",
    "QMenuBar",
    "QToolBar",
    "QToolButton",
    "QPushButton",
    "QWidget",
    "menu",
    "toolbar",
    "dialog",
    "widget",
    "QApplication",
    "QThread",
    "QTimer",
    "QObject",
    "QSettings",
    "QShortcut",
    "Thread",
    "ThreadPoolExecutor",
    "Process",
    "Popen",
    "run",
    "start",
    "exec",
    "register",
    "route",
    "subscribe",
    "addAction",
    "installTranslator",
    "basicConfig",
    "system",
    "makedirs",
    "mkdir",
    "write_text",
    "unlink",
    "rmtree",
    "exit",
    "abort",
)

#: 允许出现在导入期的装饰器调用（纯标记，不产生菜单、工具、线程或注册）。
PURE_DECORATOR_CALLS: Tuple[str, ...] = (
    "lru_cache",
    "cache",
    "cached_property",
    "contextmanager",
    "asynccontextmanager",
    "dataclass",
    "field",
    "final",
    "overload",
    "no_type_check",
    "runtime_checkable",
    "pyqtSlot",
    "pyqtProperty",
    "wraps",
    "singledispatch",
)

#: Wave 0 存量：共享纯库导入期的既有顶层语句。值为 (命中数, 原因)。严格模式下必须为空。
#: 命中数必须与当前检测结果一致：文件里新增违规必须同步登记，债务还清必须移除条目。
IMPORT_SIDE_EFFECT_ALLOWLIST: Dict[str, Tuple[int, str]] = {
    "bandscope/ui/theme.py": (1, "导入期安装调色板（全局状态副作用）；Wave 5 前改为惰性安装"),
    "bandscope/exporting/publication_renderers.py": (1, "导入期填充模块内渲染族表"),
    "bandscope/processing/display_transfer.py": (1, "导入期构造传输函数名称表"),
    "bandscope/exporting/publication_models.py": (1, "导入期构造可拖拽文本 ID 集合"),
}

#: Wave 0 存量：共享纯库里既有的业务 page_kind 分派。值为 (命中数, 原因)。严格模式下必须为空。
#: 每条都注明责任角色；债务还清（改为扩展点分派或随插件迁移）后必须移除本条目。
PAGE_KIND_ALLOWLIST: Dict[str, Tuple[int, str]] = {
    "bandscope/core/local_enhancement.py": (1, "DISPLAY_PAGE_KINDS 白名单判断哪些页型启用局部增强显示；R6C 改为由 PageTypeProvider 声明"),
    "bandscope/core/result_1d.py": (8, "1D 曲线页型到横轴键、导出标题与样式的映射；R7 改为页型提供者声明"),
    "bandscope/processing/edc_operation.py": (3, "EDC 冻结来源对 axis_integral_crop / home 等页型的判断；R7 随 builtin.spectral_analysis 迁移"),
    "bandscope/processing/scientific_analysis.py": (4, "Snapshot.kind 即页型，对 home 的判断写死在测量入口；R7 改为由调用方声明页型"),
    "bandscope/ui/page_tree.py": (1, "PAGE_KIND_ICONS 字面量页型→图标表；R3 迁入 builtin.workspace 时改为扩展点贡献"),
    "bandscope/ui/result_workspace.py": (3, "结果工作区对 control_panel / time_integral 的特判；R3 迁入 builtin.workspace 时改为扩展点分派"),
    "bandscope/exporting/blender_batch.py": (3, "批量导出对 home / second_derivative / plugin_derived 的特判；R8 改由 PageTypeProvider 承担"),
    "bandscope/exporting/publication_export.py": (2, "出版导出对 control_panel / home 的特判；R8 改由 PageTypeProvider.export_payload 承担"),
    "bandscope/exporting/publication_models.py": (1, "出版模型对 second_derivative 的特判；R8 同上"),
}

#: 契约规范 §5 的错误码全集（含成功码 ok）。
EXPECTED_ERROR_CODES: Tuple[str, ...] = (
    "legacy_api_unsupported", "manifest_invalid", "reserved_plugin_id", "missing_dependency",
    "cyclic_dependency", "signature_invalid", "provider_conflict", "provider_quarantined",
    "stale_instance", "plugin_not_loaded", "activation_failed", "reload_rolled_back",
    "view_limit", "source_not_found", "inactive_source", "page_not_found", "view_not_found",
    "no_source_page", "protected_page", "unsupported_page_kind", "view_not_open",
    "input_unavailable", "data_generation_stale", "resource_limit", "invalid_params",
    "cancelled", "timeout", "task_busy", "output_validation_failed",
    "surface_unavailable", "tool_not_registered", "tool_preempted", "invalid_coordinates",
    "overlay_invalid",
    "recipe_invalid", "plugin_provider_missing", "unsupported_format", "file_exists",
    "not_authorized", "confirmation_required", "selftest_required", "selftest_failed",
    "ok",
)

#: 契约规范 §4.1 的稳定槽位与锚点。
EXPECTED_SLOT_IDS: Tuple[str, ...] = (
    "top_toolbar.left", "top_toolbar.right", "sidebar.right.cards", "canvas.floating_toolbar",
    "canvas.bottom_bar", "canvas.context_menu", "page_tree.context_menu", "statusbar.left",
    "statusbar.right", "settings.categories",
)

EXPECTED_ANCHOR_IDS: Dict[str, Tuple[str, ...]] = {
    "top_toolbar.left": ("anchor:tb.open_data", "anchor:tb.source_switcher"),
    "top_toolbar.right": (
        "anchor:tb.theme", "anchor:tb.agent", "anchor:tb.blender", "anchor:tb.export",
        "anchor:tb.settings",
    ),
    "sidebar.right.cards": (
        "anchor:card.camera", "anchor:card.display_target", "anchor:card.levels",
        "anchor:card.opacity", "anchor:card.denoise",
    ),
    "canvas.floating_toolbar": (
        "anchor:tool.crop", "anchor:tool.selection", "anchor:tool.slice_xy",
        "anchor:tool.slice_xz", "anchor:tool.slice_yz", "anchor:tool.path_slice",
        "anchor:tool.rotation", "anchor:tool.edc", "anchor:tool.slice_dos",
        "anchor:tool.export",
    ),
    "canvas.bottom_bar": (
        "anchor:bottom.axis_interval", "anchor:bottom.timeline", "anchor:bottom.path_strip",
    ),
    "canvas.context_menu": (
        "anchor:ctx.analysis_submenu", "anchor:ctx.selection", "anchor:ctx.enhancement",
        "anchor:ctx.axis_title", "anchor:ctx.curve_ops", "anchor:ctx.recipe",
    ),
    "page_tree.context_menu": (
        "anchor:tree.open_view", "anchor:tree.duplicate", "anchor:tree.rename",
        "anchor:tree.group", "anchor:tree.delete",
    ),
    "statusbar.left": ("anchor:status.coords",),
    "statusbar.right": ("anchor:status.progress", "anchor:status.agent_pet"),
    "settings.categories": (
        "anchor:settings.general", "anchor:settings.plugins", "anchor:settings.providers",
        "anchor:settings.agent", "anchor:settings.updates",
    ),
}

EXPECTED_EXTENSION_POINTS: Tuple[str, ...] = (
    "ui.slot", "ext.page_types", "ext.canvas_tools", "ext.exporters", "agent.tools",
    "ext.volume_display_hooks", "ext.shell_regions", "ext.settings_pages",
    "ext.canvas_test_surfaces", "ext.source_transforms",
)

EXPECTED_REGIONS: Tuple[str, ...] = ("region.left.pages", "region.center.views")

#: 契约规范 §4.6.3 的三档授权矩阵（op_class → ask / auto / always）。
EXPECTED_AUTHORIZATION_MATRIX: Dict[str, Tuple[str, str, str]] = {
    "read": ("ask", "auto", "auto"),
    "project_edit": ("ask", "auto", "auto"),
    "fix_code": ("ask", "auto", "auto"),
    "sensitive": ("ask", "auto", "auto"),
    "first_load": ("ask", "auto_if_selftest", "auto_if_selftest"),
    "reload": ("ask", "auto_if_selftest", "auto_if_selftest"),
    "export": ("ask", "ask", "auto"),
    "install": ("require_ui_confirm", "require_ui_confirm", "require_ui_confirm"),
    "replace_core_provider": ("require_ui_confirm", "require_ui_confirm", "require_ui_confirm"),
    "choice": ("require_user_choice", "require_user_choice", "require_user_choice"),
}

PAGE_KIND_NAMES: Tuple[str, ...] = ("page_kind", "page_type")

#: 语义上就是页型、但字段名不叫 page_kind 的属性（需配合已知页型字面量才判定）。
KIND_ATTRIBUTE_NAMES: Tuple[str, ...] = ("kind",)

#: 已知业务页型字面量。用于识别 `source.kind == "home"` 这类改名后的硬编码分派。
KNOWN_PAGE_KIND_LITERALS: Tuple[str, ...] = (
    "home", "axis_integral", "axis_integral_crop", "path_slice", "edc_curve", "energy_dos",
    "slice_dos", "second_derivative", "curve_comparison_1d", "log_curve", "control_panel",
    "plugin_derived", "plugin_curve", "plugin_curves", "time_integral",
)


# --------------------------------------------------------------------------- 基础工具


def _iter_python_files(directory: Path) -> List[Path]:
    if not directory.exists():
        return []
    return sorted(p for p in directory.rglob("*.py") if "__pycache__" not in p.parts)


def _rel(path: Path) -> str:
    return path.relative_to(REPO_ROOT).as_posix()


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _parse_source(source: str, name: str = "<probe>") -> ast.Module:
    return ast.parse(source, filename=name)


def _package_of(rel: str) -> str:
    """返回模块**所在包**（不含模块文件名），用于解析相对导入。"""
    return ".".join(rel[:-3].split("/")[:-1])


def _resolve_relative(package: str, level: int, module: Optional[str]) -> str:
    parts = package.split(".") if package else []
    base = parts[: len(parts) - (level - 1)] if level > 1 else parts
    if module:
        base = base + [module]
    return ".".join(base)


def _imported_modules(tree: ast.Module, package: str) -> List[str]:
    modules: List[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = _resolve_relative(package, node.level, node.module) if node.level else (node.module or "")
            if base:
                modules.append(base)
            # `from X import Y` 会导入 X 并在 Y 是子模块时导入 X.Y；两种形式都要记。
            for alias in node.names:
                if alias.name == "*":
                    continue
                modules.append(f"{base}.{alias.name}" if base else alias.name)
    return modules


def _matches_prefix(module: str, prefixes: Sequence[str]) -> bool:
    return any(module == prefix or module.startswith(prefix + ".") for prefix in prefixes)


def _dynamic_import_calls(tree: ast.Module) -> Tuple[List[str], int]:
    """返回 (可静态判定的动态导入目标, 无法判定的调用数)。

    别名形式（`from importlib import import_module`）同样识别；参数不是字符串常量的
    调用无法静态判定，调用方必须按「不可判定即违规」处理，不能静默放行。
    """
    targets: List[str] = []
    unresolved = 0
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = ast.unparse(node.func).split(".")[-1]
        if func not in ("import_module", "__import__"):
            continue
        if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
            targets.append(node.args[0].value)
        else:
            unresolved += 1
    # `getattr(importlib, "import_module")("x")` 这类间接形式一律按不可判定处理。
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Call):
            if any(
                isinstance(child, ast.Constant) and child.value in ("import_module", "__import__")
                for child in ast.walk(node.func)
            ):
                unresolved += 1
    return targets, unresolved


def _dynamic_import_targets(tree: ast.Module) -> List[str]:
    return _dynamic_import_calls(tree)[0]


def _wildcard_import_bases(tree: ast.Module, package: str) -> List[str]:
    """`from X import *` 的基模块。"""
    bases: List[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and any(alias.name == "*" for alias in node.names):
            base = _resolve_relative(package, node.level, node.module) if node.level else (node.module or "")
            if base:
                bases.append(base)
    return bases


# --------------------------------------------------------------------------- 导入副作用代理


def _is_type_checking_guard(node: ast.stmt) -> bool:
    return isinstance(node, ast.If) and isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING"


def _is_main_guard(node: ast.stmt) -> bool:
    if not isinstance(node, ast.If):
        return False
    test = node.test
    if not isinstance(test, ast.Compare) or len(test.ops) != 1:
        return False
    # 只有 `== "__main__"` 的分支体在导入期不执行；`!=` 的分支体恰恰会执行。
    if not isinstance(test.ops[0], ast.Eq):
        return False
    left, right = test.left, test.comparators[0]

    def is_name_main(value: ast.AST) -> bool:
        return isinstance(value, ast.Name) and value.id == "__name__"

    def is_main_literal(value: ast.AST) -> bool:
        return isinstance(value, ast.Constant) and value.value == "__main__"

    return (is_name_main(left) and is_main_literal(right)) or (
        is_name_main(right) and is_main_literal(left)
    )


def _is_skipped_guard(node: ast.stmt) -> bool:
    return _is_type_checking_guard(node) or _is_main_guard(node)


def _contains_call(node: ast.AST) -> bool:
    return any(isinstance(child, ast.Call) for child in ast.walk(node))


def _is_benign_statement(node: ast.stmt) -> bool:
    if isinstance(node, (ast.Import, ast.ImportFrom, ast.Pass)):
        return True
    if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
        return True
    if isinstance(node, (ast.Assign, ast.AnnAssign)):
        value = node.value
        if value is None:
            return True
        return not _contains_call(value)
    return False


def _is_import_fallback(node: ast.Try) -> bool:
    blocks: List[Iterable[ast.stmt]] = [node.body, node.orelse, node.finalbody]
    blocks.extend(handler.body for handler in node.handlers)
    return all(_is_benign_statement(stmt) for block in blocks for stmt in block)


def _identifier_words(text: str) -> List[str]:
    """把点分/下划线/驼峰标识符拆成词序列。"""
    words: List[str] = []
    for part in re.split(r"[._]+", text):
        words.extend(re.findall(r"[A-Z]+(?![a-z])|[A-Z][a-z0-9]*|[a-z0-9]+", part))
    return words


def _is_side_effect_token(func_text: str) -> bool:
    """按词序列匹配副作用记号（大小写不敏感），避免 `runtime_checkable` 被 `run` 前缀误伤。"""
    words = [word.lower() for word in _identifier_words(func_text)]
    for token in SIDE_EFFECT_TOKENS:
        token_words = [word.lower() for word in _identifier_words(token)]
        span = len(token_words)
        if not span or span > len(words):
            continue
        for start in range(len(words) - span + 1):
            if words[start : start + span] == token_words:
                return True
    return False


def _decorator_violations(node: ast.stmt) -> List[str]:
    decorators = getattr(node, "decorator_list", [])
    found: List[str] = []
    for decorator in decorators:
        if isinstance(decorator, ast.Call):
            text = ast.unparse(decorator.func)
            if text.split(".")[-1] not in PURE_DECORATOR_CALLS:
                found.append(f"导入期装饰器调用：{text[:60]}")
        elif isinstance(decorator, ast.Name) and _is_side_effect_token(decorator.id):
            found.append(f"导入期装饰器：{decorator.id}")
        elif isinstance(decorator, ast.Attribute) and _is_side_effect_token(decorator.attr):
            found.append(f"导入期装饰器：{ast.unparse(decorator)[:60]}")
    return found


def _statement_violations(node: ast.stmt) -> List[str]:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        found = _decorator_violations(node)
        if isinstance(node, ast.ClassDef):
            # 类体在导入期执行，与模块顶层同级检查。
            found.extend(_walk_statements(node.body))
        return found
    if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
        return [f"顶层裸调用：{ast.unparse(node.value)[:80]}"]
    if isinstance(node, (ast.For, ast.While, ast.AsyncFor, ast.With, ast.AsyncWith)):
        return [f"顶层 {type(node).__name__}"]
    if isinstance(node, ast.Try):
        return [] if _is_import_fallback(node) else ["顶层 try（非导入回退）"]
    if isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(node.value, ast.Call):
        text = ast.unparse(node.value.func)
        if _is_side_effect_token(text):
            return [f"顶层构造：{text[:80]}"]
    return []


def _test_violations(test: ast.AST) -> List[str]:
    """顶层 `if` 的条件表达式同样在导入期执行。"""
    found: List[str] = []
    for child in ast.walk(test):
        if isinstance(child, ast.Call):
            text = ast.unparse(child.func)
            if _is_side_effect_token(text):
                found.append(f"条件表达式中的副作用调用：{text[:60]}")
    return found


def _walk_statements(statements: Iterable[ast.stmt]) -> List[str]:
    found: List[str] = []
    for node in statements:
        if isinstance(node, ast.If):
            if _is_skipped_guard(node):
                # 守卫体在导入期不执行，但 else 分支会执行。
                found.extend(_walk_statements(node.orelse))
                continue
            found.extend(_test_violations(node.test))
            found.extend(_walk_statements(node.body))
            found.extend(_walk_statements(node.orelse))
            continue
        found.extend(_statement_violations(node))
    return found


def _import_side_effect_violations(tree: ast.Module) -> List[str]:
    """模块顶层与类体的副作用代理检查（不进函数体）。"""
    return _walk_statements(tree.body)


# --------------------------------------------------------------------------- page_kind 分派


def _is_page_kind_name(node: ast.AST) -> bool:
    if isinstance(node, ast.Name):
        return node.id in PAGE_KIND_NAMES
    if isinstance(node, ast.Attribute):
        return node.attr in PAGE_KIND_NAMES
    return False


def _is_page_kind_string(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in PAGE_KIND_NAMES


def _page_kind_expr(node: ast.AST) -> bool:
    if _is_page_kind_name(node):
        return True
    if isinstance(node, ast.Subscript):
        if _is_page_kind_string(node.slice):
            return True
        return _page_kind_expr(node.value)
    if isinstance(node, ast.Call):
        func = ast.unparse(node.func)
        if func.split(".")[-1] == "getattr" and len(node.args) >= 2 and _is_page_kind_string(node.args[1]):
            return True
        if func.split(".")[-1] == "get" and node.args and _is_page_kind_string(node.args[0]):
            return True
    return False


def _string_literals(node: ast.AST) -> List[str]:
    """单值或容器里的非空字符串字面量（容器只要含一个即算）。"""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value] if node.value else []
    if isinstance(node, (ast.Set, ast.Tuple, ast.List)):
        found: List[str] = []
        for item in node.elts:
            found.extend(_string_literals(item))
        return found
    if isinstance(node, ast.Dict):
        found = []
        for key in node.keys:
            if key is not None:
                found.extend(_string_literals(key))
        return found
    return []


def _pattern_has_string(pattern: ast.AST) -> bool:
    return any(
        isinstance(child, ast.Constant) and isinstance(child.value, str) and child.value
        for child in ast.walk(pattern)
    )


def _module_bindings(tree: ast.Module) -> List[Tuple[List[str], ast.AST]]:
    """任意作用域里的「名字 = 值」绑定（含函数局部）。"""
    bindings: List[Tuple[List[str], ast.AST]] = []
    for node in ast.walk(tree):
        targets: List[str] = []
        value: Optional[ast.AST] = None
        if isinstance(node, ast.Assign):
            targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
            value = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            targets = [node.target.id]
            value = node.value
        if targets and value is not None:
            bindings.append((targets, value))
    return bindings


def _module_string_dicts(tree: ast.Module) -> Dict[str, int]:
    """任意作用域里键全为非空字符串字面量的字典常量名 → 键数量。"""
    names: Dict[str, int] = {}
    for targets, value in _module_bindings(tree):
        if not isinstance(value, ast.Dict) or not value.keys:
            continue
        keys = [key for key in value.keys if key is not None]
        if keys and all(isinstance(key, ast.Constant) and isinstance(key.value, str) and key.value for key in keys):
            for name in targets:
                names[name] = len(keys)
    return names


def _container_string_literals(value: ast.AST) -> List[str]:
    if isinstance(value, (ast.Set, ast.Tuple, ast.List, ast.Dict)):
        return _string_literals(value)
    if isinstance(value, ast.Call):
        func = ast.unparse(value.func).split(".")[-1]
        if func in ("frozenset", "set", "tuple", "list") and value.args:
            return _string_literals(value.args[0])
    return []


def _module_literal_containers(tree: ast.Module) -> Dict[str, List[str]]:
    """任意作用域里字面量容器与标量字符串常量名 → 其中的字符串字面量。"""
    names: Dict[str, List[str]] = {}
    for targets, value in _module_bindings(tree):
        if isinstance(value, ast.Constant) and isinstance(value.value, str) and value.value:
            literals = [value.value]
        else:
            literals = _container_string_literals(value)
        if literals:
            for name in targets:
                names[name] = literals
    return names


def _page_kind_dict_dispatch(tree: ast.Module, is_page_kind: Callable[[ast.AST], bool]) -> List[str]:
    dicts = _module_string_dicts(tree)
    hits: List[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Subscript) and is_page_kind(node.slice):
            target = node.value
            if isinstance(target, ast.Dict):
                hits.append(f"{ast.unparse(node)[:80]}（按 page_kind 索引内联字面量字典）")
                continue
            name = target.id if isinstance(target, ast.Name) else (
                target.attr if isinstance(target, ast.Attribute) else None
            )
            if name in dicts:
                hits.append(f"{ast.unparse(node)[:80]}（按 page_kind 索引字面量字典 {name}，{dicts[name]} 个键）")
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get":
            if not node.args or not is_page_kind(node.args[0]):
                continue
            target = node.func.value
            if isinstance(target, ast.Dict):
                hits.append(f"{ast.unparse(node)[:80]}（按 page_kind 查询内联字面量字典）")
                continue
            name = target.id if isinstance(target, ast.Name) else (
                target.attr if isinstance(target, ast.Attribute) else None
            )
            if name in dicts:
                hits.append(f"{ast.unparse(node)[:80]}（按 page_kind 查询字面量字典 {name}，{dicts[name]} 个键）")
    return hits


CONVERSION_CALLS: Tuple[str, ...] = ("str", "repr", "lower", "upper", "strip")


def _value_is_page_kind(value: ast.AST) -> bool:
    """赋值右值是否就是页型（含 `str(spec.page_kind)` 这类纯转换）。"""
    if _page_kind_expr(value):
        return True
    if isinstance(value, ast.Call):
        func = ast.unparse(value.func).split(".")[-1]
        if func in CONVERSION_CALLS:
            return any(_page_kind_expr(arg) for arg in value.args)
    return False


def _page_kind_aliases(tree: ast.Module) -> Set[str]:
    """由页型表达式赋值的变量名（如 `kind = str(spec.page_kind)`）。"""
    aliases: Set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
            value: Optional[ast.AST] = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            targets = [node.target.id]
            value = node.value
        else:
            continue
        if value is not None and _value_is_page_kind(value):
            aliases.update(targets)
    return aliases


def _page_kind_dispatch(tree: ast.Module) -> List[str]:
    module_literals = _module_literal_containers(tree)
    aliases = _page_kind_aliases(tree)

    def is_page_kind(node: ast.AST) -> bool:
        if isinstance(node, ast.Name) and node.id in aliases:
            return True
        return _page_kind_expr(node)

    def is_kind_attribute(node: ast.AST) -> bool:
        if isinstance(node, ast.Attribute):
            return node.attr in KIND_ATTRIBUTE_NAMES
        return isinstance(node, ast.Name) and node.id in KIND_ATTRIBUTE_NAMES

    def literals_of(node: ast.AST) -> List[str]:
        if isinstance(node, ast.Name) and node.id in module_literals:
            return list(module_literals[node.id])
        return _string_literals(node)

    def contains_known_kind(node: ast.AST) -> bool:
        if isinstance(node, ast.Name) and node.id in module_literals:
            return any(value in KNOWN_PAGE_KIND_LITERALS for value in module_literals[node.id])
        return any(
            isinstance(child, ast.Constant)
            and isinstance(child.value, str)
            and child.value in KNOWN_PAGE_KIND_LITERALS
            for child in ast.walk(node)
        )

    hits: List[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            operands = [node.left] + list(node.comparators)
            has_page_kind = any(is_page_kind(item) for item in operands)
            has_kind_attribute = any(is_kind_attribute(item) for item in operands)
            if not (has_page_kind or has_kind_attribute):
                continue
            literals: List[str] = []
            for item in operands:
                literals.extend(literals_of(item))
            strong = has_page_kind and bool(literals)
            vocabulary = any(contains_known_kind(item) for item in operands)
            if not (strong or vocabulary):
                continue
            if any(isinstance(op, (ast.Eq, ast.In, ast.NotEq, ast.NotIn)) for op in node.ops):
                hits.append(ast.unparse(node)[:100])
        elif isinstance(node, ast.Match):
            subject_is_page_kind = is_page_kind(node.subject)
            if not (subject_is_page_kind or is_kind_attribute(node.subject)):
                continue
            if subject_is_page_kind:
                matched = any(_pattern_has_string(case.pattern) for case in node.cases)
            else:
                matched = any(
                    isinstance(child, ast.Constant)
                    and isinstance(child.value, str)
                    and child.value in KNOWN_PAGE_KIND_LITERALS
                    for case in node.cases
                    for child in ast.walk(case.pattern)
                )
            if matched:
                hits.append(ast.unparse(node)[:100])
    hits.extend(_page_kind_dict_dispatch(tree, is_page_kind))
    return hits


def _plugin_owner(rel: str) -> Optional[Tuple[str, str]]:
    parts = rel.split("/")
    if len(parts) >= 4 and parts[0] == "bandscope" and parts[1] == "builtin":
        return ("bandscope.builtin", parts[2])
    if len(parts) >= 3 and parts[0] == "plugins":
        return ("plugins", parts[1])
    return None


def _inventory_wave5_deletions() -> List[str]:
    """从核销矩阵里抽出标注为 Wave 5 退役/删除的路径。"""
    text = INVENTORY_DOC.read_text(encoding="utf-8")
    paths: List[str] = []
    for line in text.splitlines():
        if not line.startswith("|") or "Wave 5" not in line:
            continue
        if "退役删除" not in line and "彻底拆解并删除" not in line:
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) < 2:
            continue
        match = re.match(r"^`([^`]+)`", cells[0])
        if not match:
            continue
        base = match.group(1)
        if base.endswith("/"):
            for name in re.findall(r"`([^`]+.py)`", cells[1]):
                paths.append(base + name)
        else:
            paths.append(base)
    return paths


# --------------------------------------------------------------------------- 契约冻结


class ContractFreezeTests(unittest.TestCase):
    """Wave 0 冻结的契约常量与结构不得漂移。"""

    def test_error_codes_match_spec(self):
        from bandscope.contracts.errors import ErrorCode

        actual = tuple(code.value for code in ErrorCode)
        self.assertEqual(sorted(actual), sorted(EXPECTED_ERROR_CODES))
        self.assertEqual(len(set(actual)), len(actual))

    def test_slot_and_anchor_ids_match_spec(self):
        from bandscope.contracts import ui

        self.assertEqual(tuple(ui.SLOT_IDS), EXPECTED_SLOT_IDS)
        self.assertEqual({key: tuple(value) for key, value in ui.ANCHOR_IDS.items()}, EXPECTED_ANCHOR_IDS)
        self.assertEqual(ui.DENOISE_CARD_ANCHOR, "anchor:card.denoise")
        self.assertIs(ui.SlotSpec, ui.SlotContribution)

    def test_shell_regions(self):
        from bandscope.contracts import ui

        self.assertEqual(tuple(ui.REGION_IDS), EXPECTED_REGIONS)
        with self.assertRaises(ValueError):
            ui.RegionContribution(region_id="region.unknown", factory=lambda parent, ctx: parent)

    def test_extension_points(self):
        from bandscope.contracts import services

        self.assertEqual(set(services.ALL_EXTENSION_POINTS), set(EXPECTED_EXTENSION_POINTS))
        self.assertEqual(len(services.ALL_EXTENSION_POINTS), len(set(services.ALL_EXTENSION_POINTS)))

    def test_event_topics_are_frozen(self):
        from bandscope.contracts import services

        topics = {
            value
            for name, value in vars(services).items()
            if name.startswith("EVENT_") and isinstance(value, str)
        }
        self.assertEqual(
            topics,
            {
                "shell.theme_changed",
                "workspace.source_changed", "workspace.page_created", "workspace.page_updated",
                "workspace.page_deleted", "workspace.view_opened", "workspace.view_closed",
                "workspace.focus_changed",
                "canvas.volume_loaded", "canvas.volume_transition", "canvas.volume_migration",
                "data.source_loaded", "data.source_unloaded",
                "kernel.plugin_deactivated", "kernel.plugin_reloaded",
                "kernel.plugin_activated",
            },
        )

    def test_plugin_contributions_cover_extension_points(self):
        from bandscope.contracts import plugin

        fields = set(plugin.PluginContributions.__dataclass_fields__)
        self.assertEqual(
            fields,
            {
                "ui_slots", "page_types", "canvas_tools", "exporters", "agent_tools",
                "settings_pages", "volume_display_hooks", "shell_regions", "canvas_test_surfaces",
            },
        )

    def test_plugin_manifest_constants(self):
        from bandscope.contracts import plugin

        self.assertEqual(plugin.MANIFEST_VERSION, 2)
        self.assertEqual(plugin.API_VERSION, "2.0")
        self.assertEqual(plugin.REQUIRES_APP, ">=2.0.0,<3.0.0")
        self.assertEqual(plugin.RESERVED_ID_PREFIX, "builtin.")
        self.assertEqual(plugin.validate_plugin_id("my_plugin"), [])
        self.assertTrue(plugin.validate_plugin_id("builtin.shell"))
        self.assertEqual(plugin.validate_plugin_id("builtin.shell", origin=plugin.PluginOrigin.BUNDLED), [])
        self.assertTrue(plugin.validate_plugin_id("Bad-Id"))

    def test_plugin_context_members(self):
        from bandscope.contracts import plugin

        members = set(plugin.PluginContext.__protocol_attrs__)
        for name in (
            "plugin_id", "version", "origin", "is_trial", "instance_token", "data_dir", "logger",
            "get_service", "register_service", "contribute", "contributions", "subscribe",
            "publish", "track", "settings_store",
        ):
            self.assertIn(name, members)

    def test_core_service_ids(self):
        from bandscope.contracts import services

        self.assertEqual(services.MAX_VIEWS, 6)
        self.assertEqual(
            set(services.REQUIRED_CORE_SERVICES) | set(services.OPTIONAL_CORE_SERVICES),
            set(services.ALL_CORE_SERVICES),
        )
        self.assertEqual(len(services.ALL_CORE_SERVICES), len(set(services.ALL_CORE_SERVICES)))
        for service_id in services.ALL_CORE_SERVICES:
            self.assertTrue(service_id.startswith("core."))

    def test_authorization_matrix_full(self):
        from bandscope.contracts import agent

        levels = (agent.AuthorizationLevel.ASK, agent.AuthorizationLevel.AUTO, agent.AuthorizationLevel.ALWAYS)
        self.assertEqual(
            {item.value for item in agent.AuthorizationClass}, set(EXPECTED_AUTHORIZATION_MATRIX)
        )
        for op_class in agent.AuthorizationClass:
            expected = EXPECTED_AUTHORIZATION_MATRIX[op_class.value]
            actual = tuple(agent.authorization_decision(op_class, level).value for level in levels)
            self.assertEqual(actual, expected, msg=f"{op_class.value} 的三档裁决与规范不符")
        self.assertTrue(agent.requires_user_confirmation(agent.AuthorizationClass.INSTALL))
        self.assertTrue(agent.requires_user_confirmation(agent.AuthorizationClass.CHOICE))
        self.assertFalse(agent.requires_user_confirmation(agent.AuthorizationClass.READ))
        self.assertTrue(
            agent.requires_selftest(agent.AuthorizationClass.RELOAD, agent.AuthorizationLevel.AUTO)
        )
        self.assertFalse(
            agent.requires_selftest(agent.AuthorizationClass.RELOAD, agent.AuthorizationLevel.ASK)
        )
        with self.assertRaises(ValueError):
            agent.authorization_decision("not-a-class", agent.AuthorizationLevel.ASK)

    def test_agent_tool_requires_executable_binding(self):
        from bandscope.contracts import agent

        with self.assertRaises(ValueError):
            agent.AgentToolContribution(tool_id="t", title="t", description_plain="d")
        with self.assertRaises(ValueError):
            agent.AgentToolContribution(
                tool_id="t", title="t", description_plain="d", handler=lambda args: None, command_id="c"
            )
        tool = agent.AgentToolContribution(
            tool_id="t", title="t", description_plain="d", handler=lambda args: None
        )
        self.assertNotIn("handler", tool.to_dict())
        self.assertTrue(
            agent.AgentToolContribution(
                tool_id="t2", title="t", description_plain="d", command_id="cmd.run"
            ).to_dict()["command_id"] == "cmd.run"
        )

    def test_core_services_declare_health_check(self):
        from bandscope.contracts import services, ui

        protocols = [
            services.IWorkspaceService,
            services.IDataService,
            services.IComputeService,
            services.ICanvasService,
            services.IPersistenceService,
            services.IExportService,
            services.IAgentService,
            services.IUpdateService,
            ui.IShellService,
        ]
        for protocol in protocols:
            self.assertIn(
                "health_check", protocol.__protocol_attrs__, msg=f"{protocol.__name__} 缺少 health_check"
            )

    def test_canvas_test_surface_protocols(self):
        from bandscope.contracts import canvas

        for name in (
            "CanvasTestSurface",
            "OffscreenCanvas2DTestSurface",
            "OffscreenCanvas3DTestSurface",
            "CanvasTestSurfaceProvider",
        ):
            self.assertTrue(hasattr(canvas, name), msg=f"缺少 {name}")
        surface_methods = set(canvas.CanvasTestSurface.__protocol_attrs__)
        for method in ("overlay_layer", "overlays", "set_active_tool", "cancel_active_tool", "dispatch_pointer", "close"):
            self.assertIn(method, surface_methods)
        three_d = set(canvas.OffscreenCanvas3DTestSurface.__protocol_attrs__)
        for method in ("set_volume", "pick_ray", "sample_along_ray", "map_world_to_data"):
            self.assertIn(method, three_d)

    def test_pointer_types_are_literals(self):
        from bandscope.contracts import canvas

        self.assertEqual(
            set(canvas.PointerPhase.__args__),
            {"press", "move", "release", "double_click", "wheel", "cancel"},
        )
        self.assertEqual(set(canvas.PointerButton.__args__), {"left", "right", "middle", "none"})
        self.assertEqual(
            set(canvas.DisplayScope.__args__), {"single_frame", "time_interval_sum", "static_3d"}
        )

    def test_data_snapshot_blocks(self):
        import numpy as np

        from bandscope.contracts.data import AxisSpec, DataKind, DataScope, DataSnapshot
        from bandscope.contracts.errors import ContractError

        axis = AxisSpec("kx", "kx", "", np.arange(3.0), True, True)
        snapshot = DataSnapshot(
            scope=DataScope.SOURCE_RAW,
            kind=DataKind.VOLUME_3D,
            source_id="s",
            array=np.zeros((2, 2, 2), dtype=np.float32),
            axes=(axis, axis, axis),
            data_generation=1,
        )
        with self.assertRaises(ContractError):
            snapshot.blocks("X", size=1)

        class _Blocks:
            def blocks(self, axis, *, size, overlap=0, cancel=None):
                return [("block", axis, size, overlap)]

        with_blocks = DataSnapshot(
            scope=DataScope.SOURCE_RAW,
            kind=DataKind.VOLUME_3D,
            source_id="s",
            array=np.zeros((2, 2, 2), dtype=np.float32),
            axes=(axis, axis, axis),
            data_generation=1,
            block_source=_Blocks(),
        )
        self.assertEqual(with_blocks.blocks("X", size=2), [("block", "X", 2, 0)])

    def test_contracts_package_import_does_not_pull_qt(self):
        code = (
            "import sys, bandscope.contracts; "
            "sys.exit(1 if 'PyQt5' in sys.modules else 0)"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr[-2000:])

    def test_contract_modules_have_no_import_side_effects(self):
        problems: Dict[str, List[str]] = {}
        for path in _iter_python_files(BANDSCOPE / "contracts"):
            violations = _import_side_effect_violations(_parse(path))
            if violations:
                problems[_rel(path)] = violations
        self.assertEqual(problems, {})


# --------------------------------------------------------------------------- 单向依赖


class _ScopeMixin(unittest.TestCase):
    def collect(self, directories: Sequence[str], rule: str) -> List[Path]:
        files: List[Path] = []
        missing: List[str] = []
        for rel_dir in directories:
            found = _iter_python_files(BANDSCOPE / rel_dir)
            if not found:
                missing.append(rel_dir)
            files.extend(found)
        if STRICT_MODE and missing:
            self.fail(f"{rule}：严格模式下这些目录必须存在且含 Python 文件：{missing}")
        if not files:
            self.skipTest(f"{rule}：{list(directories)} 尚无 Python 文件（Wave 0 允许为空）")
        return files


class DependencyDirectionTests(_ScopeMixin):
    def test_kernel_does_not_import_builtin_or_plugins(self):
        problems: Dict[str, List[str]] = {}
        for path in self.collect(("kernel",), "内核单向依赖"):
            rel = _rel(path)
            tree = _parse(path)
            package = _package_of(rel)
            bad = [
                module
                for module in _imported_modules(tree, package)
                if _matches_prefix(module, ("bandscope.builtin", "plugins"))
            ]
            targets, unresolved = _dynamic_import_calls(tree)
            bad += [
                f"dynamic:{target}"
                for target in targets
                if _matches_prefix(target, ("bandscope.builtin", "plugins"))
            ]
            if unresolved:
                bad.append(f"unresolved-dynamic-import:{unresolved}")
            if bad:
                problems[rel] = sorted(set(bad))
        self.assertEqual(problems, {})

    def test_contracts_only_ui_module_imports_gui_libraries(self):
        problems: Dict[str, List[str]] = {}
        for path in _iter_python_files(BANDSCOPE / "contracts"):
            rel = _rel(path)
            tree = _parse(path)
            package = _package_of(rel)
            # ui.py 只被允许导入 PyQt5；其余四个库在契约层任何文件都禁止。
            allowed = ("PyQt5",) if rel == UI_CONTRACT_MODULE else ()
            forbidden = tuple(item for item in FORBIDDEN_CONTRACT_IMPORTS if item not in allowed)
            bad = [
                module
                for module in _imported_modules(tree, package)
                if _matches_prefix(module, forbidden)
            ]
            if rel != UI_CONTRACT_MODULE:
                bad += [
                    module
                    for module in _imported_modules(tree, package)
                    if _matches_prefix(module, ("bandscope.contracts.ui",))
                ]
            targets, unresolved = _dynamic_import_calls(tree)
            bad += [f"dynamic:{target}" for target in targets if _matches_prefix(target, forbidden)]
            if rel != UI_CONTRACT_MODULE:
                bad += [
                    f"dynamic:{target}"
                    for target in targets
                    if _matches_prefix(target, ("bandscope.contracts.ui",))
                ]
            if unresolved:
                bad.append(f"unresolved-dynamic-import:{unresolved}")
            if bad:
                problems[rel] = sorted(set(bad))
        self.assertEqual(problems, {})

    def test_shared_pure_libraries_do_not_import_builtin_or_plugins(self):
        problems: Dict[str, List[str]] = {}
        for path in self.collect(SHARED_PURE_PACKAGES, "共享纯库单向依赖"):
            rel = _rel(path)
            tree = _parse(path)
            package = _package_of(rel)
            bad = [
                module
                for module in _imported_modules(tree, package)
                if _matches_prefix(module, ("bandscope.builtin", "plugins"))
            ]
            targets, unresolved = _dynamic_import_calls(tree)
            bad += [
                f"dynamic:{target}"
                for target in targets
                if _matches_prefix(target, ("bandscope.builtin", "plugins"))
            ]
            if unresolved:
                bad.append(f"unresolved-dynamic-import:{unresolved}")
            if bad:
                problems[rel] = sorted(set(bad))
        self.assertEqual(problems, {})

    def test_shared_pure_libraries_have_no_import_side_effects(self):
        problems: Dict[str, List[str]] = {}
        for path in self.collect(SHARED_PURE_PACKAGES, "共享纯库导入副作用"):
            rel = _rel(path)
            if rel in IMPORT_SIDE_EFFECT_ALLOWLIST:
                continue
            violations = _import_side_effect_violations(_parse(path))
            if violations:
                problems[rel] = violations
        self.assertEqual(problems, {})

    def test_allowlist_entries_are_still_needed(self):
        for rel, (expected, reason) in IMPORT_SIDE_EFFECT_ALLOWLIST.items():
            path = REPO_ROOT / rel
            self.assertTrue(path.exists(), f"白名单条目已不存在，请移除：{rel}")
            self.assertTrue(reason.strip(), f"{rel} 缺少登记原因")
            hits = _import_side_effect_violations(_parse(path))
            self.assertEqual(
                len(hits),
                expected,
                f"{rel} 的违规数变化（{len(hits)} ≠ {expected}）：新增违规必须登记，债务还清必须移除条目",
            )

    def test_plugins_do_not_import_each_other_or_main_window(self):
        problems: Dict[str, List[str]] = {}
        roots = [BANDSCOPE / "builtin", PLUGINS]
        for root in roots:
            for path in _iter_python_files(root):
                rel = _rel(path)
                owner = _plugin_owner(rel)
                if owner is None:
                    continue
                namespace, plugin_dir = owner
                tree = _parse(path)
                package = _package_of(rel)
                bad: List[str] = []
                for module in _imported_modules(tree, package):
                    if _matches_prefix(module, ("bandscope.app",)):
                        bad.append(module)
                        continue
                    if _matches_prefix(module, ("bandscope.builtin",)):
                        parts = module.split(".")
                        target = parts[2] if len(parts) > 2 else None
                        if namespace != "bandscope.builtin" or (target is not None and target != plugin_dir):
                            bad.append(module)
                        continue
                    if _matches_prefix(module, ("plugins",)):
                        parts = module.split(".")
                        target = parts[1] if len(parts) > 1 else None
                        if namespace != "plugins" or (target is not None and target != plugin_dir):
                            bad.append(module)
                        continue
                targets, unresolved = _dynamic_import_calls(tree)
                for target in targets:
                    if _matches_prefix(target, ("bandscope.app", "bandscope.builtin", "plugins")):
                        bad.append(f"dynamic:{target}")
                if unresolved:
                    bad.append(f"unresolved-dynamic-import:{unresolved}")
                for base in _wildcard_import_bases(tree, package):
                    if base in ("bandscope.builtin", "plugins"):
                        bad.append(f"wildcard:{base}")
                if bad:
                    problems[rel] = sorted(set(bad))
        self.assertEqual(problems, {})


# --------------------------------------------------------------------------- 零业务特判


class NoHardcodedPageKindTests(_ScopeMixin):
    def test_no_page_kind_dispatch(self):
        problems: Dict[str, List[str]] = {}
        for path in self.collect(PAGE_KIND_SCAN_DIRS, "零业务特判"):
            rel = _rel(path)
            if rel in PAGE_KIND_EXEMPT_FILES or rel in PAGE_KIND_ALLOWLIST:
                continue
            hits = _page_kind_dispatch(_parse(path))
            if hits:
                problems[rel] = hits
        self.assertEqual(problems, {})

    def test_page_kind_allowlist_entries_are_still_needed(self):
        for rel, (expected, reason) in PAGE_KIND_ALLOWLIST.items():
            path = REPO_ROOT / rel
            self.assertTrue(path.exists(), f"白名单条目已不存在，请移除：{rel}")
            self.assertTrue(reason.strip(), f"{rel} 缺少登记原因")
            hits = _page_kind_dispatch(_parse(path))
            self.assertEqual(
                len(hits),
                expected,
                f"{rel} 的业务分派数变化（{len(hits)} ≠ {expected}）：新增分派必须登记，债务还清必须移除条目",
            )

    def test_page_kind_exempt_files_are_registered(self):
        for rel, reason in PAGE_KIND_EXEMPT_FILES.items():
            self.assertTrue((REPO_ROOT / rel).exists(), f"豁免文件不存在：{rel}")
            self.assertTrue(reason.strip(), f"{rel} 缺少豁免原因")


# --------------------------------------------------------------------------- 随附清单


class BundledManifestTests(unittest.TestCase):
    def _load(self) -> dict:
        path = BANDSCOPE / "builtin" / "product_manifest.json"
        self.assertTrue(path.exists(), "缺少 bandscope/builtin/product_manifest.json")
        return json.loads(path.read_text(encoding="utf-8"))

    def test_manifest_shape(self):
        from bandscope.contracts import plugin, services

        manifest = self._load()
        self.assertEqual(manifest["manifest_version"], plugin.MANIFEST_VERSION)
        self.assertEqual(manifest["contracts_version"], "2.0-rc1")
        entries = manifest["bundled_plugins"]
        self.assertEqual(len(entries), 15)
        ids = [entry["id"] for entry in entries]
        self.assertEqual(len(set(ids)), len(ids))
        directories = [entry["directory"] for entry in entries]
        self.assertEqual(len(set(directories)), len(directories))
        for entry in entries:
            self.assertEqual(
                plugin.validate_plugin_id(entry["id"], origin=plugin.PluginOrigin.BUNDLED), []
            )
            self.assertIn(entry["status"], ("planned", "in_progress", "implemented"))

        declared = {item["service_id"] for item in manifest["core_services"]}
        self.assertEqual(declared, set(services.ALL_CORE_SERVICES))
        for item in manifest["core_services"]:
            self.assertEqual(item["required"], item["service_id"] in services.REQUIRED_CORE_SERVICES)
            provider = next(entry for entry in entries if entry["id"] == item["default_provider"])
            provides = {svc["service_id"] for svc in provider["provides_services"]}
            self.assertIn(item["service_id"], provides)

    def test_manifest_matches_builtin_directory(self):
        manifest = self._load()
        entries = {entry["directory"]: entry for entry in manifest["bundled_plugins"]}
        builtin = BANDSCOPE / "builtin"
        present = sorted(
            item.name for item in builtin.iterdir() if item.is_dir() and item.name != "__pycache__"
        )
        for name in present:
            self.assertIn(name, entries, f"bandscope/builtin/{name} 未登记在随附清单中")
        for name, entry in entries.items():
            path = builtin / name
            status = entry["status"]
            if status == "planned":
                self.assertFalse(path.exists(), f"{entry['id']} 标记为 planned，但目录已存在：{name}")
            elif status == "in_progress":
                continue
            else:
                self.assertTrue(path.exists(), f"{entry['id']} 标记为 implemented，但目录不存在：{name}")
                self._check_plugin_json(path, entry)

    def _check_plugin_json(self, directory: Path, entry: dict) -> None:
        from bandscope.contracts import plugin

        manifest_path = directory / "plugin.json"
        self.assertTrue(manifest_path.exists(), f"{entry['id']} 缺少 plugin.json")
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(data["manifest_version"], plugin.MANIFEST_VERSION)
        self.assertEqual(data["api_version"], plugin.API_VERSION)
        self.assertEqual(data["requires_app"], plugin.REQUIRES_APP)
        self.assertEqual(data["id"], entry["id"])

        entry_point = data["entry_point"]
        self.assertIn(":", entry_point, f"{entry['id']} 的 entry_point 必须形如 module:Symbol")
        module_name, symbol = entry_point.split(":", 1)
        module_path = directory / f"{module_name}.py"
        self.assertTrue(module_path.exists(), f"{entry['id']} 入口模块缺失：{module_name}.py")
        tree = _parse(module_path)
        defined: Set[str] = set()
        for node in tree.body:
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                defined.add(node.name)
            elif isinstance(node, ast.Assign):
                defined.update(t.id for t in node.targets if isinstance(t, ast.Name))
        self.assertIn(symbol, defined, f"{entry['id']} 入口符号 {symbol} 未在模块顶层定义")

        declared = {svc["service_id"] for svc in entry.get("provides_services", [])}
        provided = {svc["service_id"] for svc in data.get("provides_services", [])}
        self.assertEqual(provided, declared, f"{entry['id']} 声明的服务与随附清单不一致")
        for service in data.get("provides_services", []):
            if service["service_id"].startswith("core."):
                self.assertEqual(service.get("role"), "core_provider")

        selftest = data.get("selftest") or {}
        for key in ("numeric", "interaction"):
            relative = selftest.get(key)
            if relative:
                self.assertTrue(
                    (directory / relative).exists(),
                    f"{entry['id']} 声明的 {key} 自测文件不存在：{relative}",
                )
        self.assertIsInstance(data.get("permissions", []), list)
        self.assertIsInstance(data.get("contributes", {}), dict)


# --------------------------------------------------------------------------- 旧架构清退


class LegacyRetirementTests(unittest.TestCase):
    def test_strict_mode_is_boolean(self):
        self.assertIsInstance(STRICT_MODE, bool)

    def test_ui_business_widget_list_is_well_formed(self):
        self.assertTrue(LEGACY_UI_BUSINESS_MODULES)
        for rel in LEGACY_UI_BUSINESS_MODULES:
            self.assertTrue(rel.startswith("bandscope/ui/"), msg=rel)
            self.assertTrue(rel.endswith(".py"), msg=rel)

    def test_legacy_list_covers_inventory_wave5_deletions(self):
        required = _inventory_wave5_deletions()
        self.assertTrue(required, "未能从核销矩阵解析出 Wave 5 退役清单")
        missing = [item for item in required if item not in LEGACY_FILES]
        self.assertEqual(missing, [], f"退役清单未覆盖核销矩阵的 Wave 5 删除项：{missing}")

    @unittest.skipUnless(STRICT_MODE, "Wave 5 严格模式未启用")
    def test_legacy_files_removed(self):
        remaining = [rel for rel in LEGACY_FILES if (REPO_ROOT / rel).exists()]
        self.assertEqual(remaining, [])

    @unittest.skipUnless(STRICT_MODE, "Wave 5 严格模式未启用")
    def test_ui_business_widgets_migrated(self):
        remaining = [rel for rel in LEGACY_UI_BUSINESS_MODULES if (REPO_ROOT / rel).exists()]
        self.assertEqual(remaining, [], f"这些 UI 业务控件必须先迁入对应随附插件再删除：{remaining}")

    @unittest.skipUnless(STRICT_MODE, "Wave 5 严格模式未启用")
    def test_allowlists_empty_in_strict_mode(self):
        self.assertEqual(IMPORT_SIDE_EFFECT_ALLOWLIST, {})
        self.assertEqual(PAGE_KIND_ALLOWLIST, {})


# --------------------------------------------------------------------------- 探测器自检


class DetectorSelfTests(unittest.TestCase):
    """守护测试本身必须真的能抓到违规，而不是恒真。"""

    def test_relative_import_resolution_uses_real_paths(self):
        tree = _parse_source("from ..builtin.shell import main\n")
        package = _package_of("bandscope/kernel/bootstrap.py")
        self.assertEqual(package, "bandscope.kernel")
        self.assertIn("bandscope.builtin.shell", _imported_modules(tree, package))

        tree = _parse_source("from ..workspace import api\n")
        package = _package_of("bandscope/builtin/shell/entry.py")
        self.assertEqual(package, "bandscope.builtin.shell")
        self.assertIn("bandscope.builtin.workspace", _imported_modules(tree, package))

        tree = _parse_source("from ..bar import x\n")
        package = _package_of("plugins/foo/entry.py")
        self.assertIn("plugins.bar", _imported_modules(tree, package))

        tree = _parse_source("from .registry import x\n")
        package = _package_of("bandscope/kernel/bootstrap.py")
        self.assertIn("bandscope.kernel.registry", _imported_modules(tree, package))

        tree = _parse_source("from . import registry\n")
        package = _package_of("bandscope/kernel/__init__.py")
        self.assertIn("bandscope.kernel.registry", _imported_modules(tree, package))

    def test_detects_forbidden_import(self):
        tree = _parse_source("import bandscope.builtin.shell\n")
        modules = _imported_modules(tree, _package_of("bandscope/kernel/bootstrap.py"))
        self.assertTrue(_matches_prefix(modules[0], ("bandscope.builtin",)))

    def test_detects_dynamic_import(self):
        tree = _parse_source("import importlib\nimportlib.import_module('plugins.demo')\n")
        self.assertEqual(_dynamic_import_targets(tree), ["plugins.demo"])

    def test_detects_dynamic_import_alias_and_unresolved(self):
        tree = _parse_source("from importlib import import_module\nimport_module('plugins.demo')\n")
        targets, unresolved = _dynamic_import_calls(tree)
        self.assertEqual(targets, ["plugins.demo"])
        self.assertEqual(unresolved, 0)
        tree = _parse_source("import importlib\nimportlib.import_module(name)\n")
        targets, unresolved = _dynamic_import_calls(tree)
        self.assertEqual(targets, [])
        self.assertEqual(unresolved, 1)

    def test_detects_absolute_from_import_alias(self):
        tree = _parse_source("from bandscope import builtin\n")
        modules = _imported_modules(tree, _package_of("bandscope/kernel/bootstrap.py"))
        self.assertIn("bandscope.builtin", modules)
        tree = _parse_source("from bandscope.builtin import workspace\n")
        modules = _imported_modules(tree, _package_of("plugins/foo/entry.py"))
        self.assertIn("bandscope.builtin.workspace", modules)

    def test_detects_inline_dict_get_and_kind_match(self):
        self.assertTrue(_page_kind_dispatch(_parse_source('x = {"home": 1}.get(page.page_kind)\n')))
        self.assertTrue(
            _page_kind_dispatch(_parse_source('match source.kind:\n    case "home":\n        pass\n'))
        )
        self.assertTrue(
            _page_kind_dispatch(_parse_source('HOME = "home"\nif source.kind == HOME:\n    pass\n'))
        )

    def test_side_effect_tokens_are_case_insensitive(self):
        self.assertTrue(_is_side_effect_token("makeMenu"))
        self.assertTrue(_is_side_effect_token("CreateDialog"))
        self.assertFalse(_is_side_effect_token("runtime_checkable"))

    def test_detects_page_kind_dispatch(self):
        cases = [
            'if page.page_kind == "home":\n    pass\n',
            'if page_kind in {"edc_curve", "energy_dos"}:\n    pass\n',
            'if page_kind in ("home", other):\n    pass\n',
            'if getattr(page, "page_kind") == "home":\n    pass\n',
            'if page["page_kind"] == "home":\n    pass\n',
            'if page.get("page_kind") == "home":\n    pass\n',
            'match page.page_kind:\n    case "home":\n        pass\n',
        ]
        for source in cases:
            self.assertTrue(_page_kind_dispatch(_parse_source(source)), msg=source)

    def test_detects_page_kind_alias_and_kind_attribute(self):
        alias = (
            "def f(spec, window):\n"
            "    kind = str(spec.page_kind)\n"
            '    if kind == "home":\n'
            "        return 1\n"
            '    if kind == getattr(window, "PLUGIN_DERIVED_PAGE_KIND", "plugin_derived"):\n'
            "        return 2\n"
        )
        self.assertTrue(_page_kind_dispatch(_parse_source(alias)))
        renamed = 'if source.kind == "home":\n    return 1\n'
        self.assertTrue(_page_kind_dispatch(_parse_source(renamed)))
        data_kind = 'if snapshot.kind == "3d":\n    return 1\n'
        self.assertEqual(_page_kind_dispatch(_parse_source(data_kind)), [])

    def test_detects_page_kind_dict_get_and_local_dict(self):
        source = (
            'ICONS = {"home": 1, "edc_curve": 2}\n'
            "def icon(page_kind):\n"
            "    return ICONS.get(page_kind, 0)\n"
        )
        self.assertTrue(_page_kind_dispatch(_parse_source(source)))
        local = (
            "def icon(page):\n"
            '    table = {"home": 1}\n'
            "    return table[page.page_kind]\n"
        )
        self.assertTrue(_page_kind_dispatch(_parse_source(local)))
        scalar = 'HOME = "home"\nif page.page_kind == HOME:\n    pass\n'
        self.assertTrue(_page_kind_dispatch(_parse_source(scalar)))

    def test_detects_guard_and_condition_side_effects(self):
        cases = [
            'if __name__ != "__main__":\n    run()\n',
            'if __name__ == "__main__":\n    pass\nelse:\n    register()\n',
            "if TYPE_CHECKING:\n    pass\nelse:\n    register()\n",
            "if make_menu():\n    pass\n",
        ]
        for source in cases:
            self.assertTrue(_import_side_effect_violations(_parse_source(source)), msg=source)

    def test_detects_from_import_without_module(self):
        tree = _parse_source("from .. import builtin\n")
        package = _package_of("bandscope/kernel/bootstrap.py")
        self.assertIn("bandscope.builtin", _imported_modules(tree, package))
        tree = _parse_source("from .. import workspace\n")
        package = _package_of("bandscope/builtin/shell/entry.py")
        self.assertIn("bandscope.builtin.workspace", _imported_modules(tree, package))

    def test_detects_page_kind_module_container_dispatch(self):
        source = (
            'DISPLAY_PAGE_KINDS = frozenset({"home", "axis_integral"})\n'
            "if spec.page_kind not in DISPLAY_PAGE_KINDS:\n"
            "    return\n"
        )
        self.assertTrue(_page_kind_dispatch(_parse_source(source)))

    def test_detects_page_kind_dict_dispatch(self):
        source = (
            'TABLE = {"home": 1, "edc_curve": 2}\n'
            "def pick(page):\n"
            "    return TABLE[page.page_kind]\n"
        )
        self.assertTrue(_page_kind_dispatch(_parse_source(source)))

    def test_allows_registry_dispatch(self):
        sources = [
            "provider = registry.page_types.get(page.page_kind)\nif provider is None:\n    return\n",
            "REGISTRY = {}\nREGISTRY[page.page_kind] = provider\n",
            'if page.page_kind == "":\n    pass\n',
            "KNOWN_KINDS = frozenset()\nif page.page_kind in KNOWN_KINDS:\n    pass\n",
        ]
        for source in sources:
            self.assertEqual(_page_kind_dispatch(_parse_source(source)), [], msg=source)

    def test_detects_import_side_effects(self):
        cases = [
            "from PyQt5 import QtWidgets\n_action = QtWidgets.QAction()\n",
            "import threading\nthreading.Thread(target=run).start()\n",
            "for name in NAMES:\n    TABLE[name] = 1\n",
            "@register()\ndef f():\n    pass\n",
            "class A:\n    X = QAction()\n",
            "try:\n    import x\n    Y = make()\nexcept ImportError:\n    Y = None\n",
            'if __name__ == "prod":\n    run()\n',
        ]
        for source in cases:
            self.assertTrue(_import_side_effect_violations(_parse_source(source)), msg=source)

    def test_allows_benign_top_level_statements(self):
        source = (
            "try:\n    import bpy\nexcept ImportError:\n    bpy = None\n"
            "TABLE = {name: 1 for name in NAMES}\n"
            "if TYPE_CHECKING:\n    from x import y\n"
            "if __name__ == '__main__':\n    main()\n"
            "@dataclass\nclass A:\n    x: int = 1\n"
            "@lru_cache()\ndef f():\n    return 1\n"
            "class B:\n    CONST = 3\n"
        )
        self.assertEqual(_import_side_effect_violations(_parse_source(source)), [])

    def test_plugin_owner_detection(self):
        self.assertEqual(_plugin_owner("bandscope/builtin/shell/entry.py"), ("bandscope.builtin", "shell"))
        self.assertEqual(_plugin_owner("plugins/edc_waterfall/entry.py"), ("plugins", "edc_waterfall"))
        self.assertIsNone(_plugin_owner("bandscope/builtin/__init__.py"))
        self.assertIsNone(_plugin_owner("bandscope/kernel/bootstrap.py"))

    def test_inventory_parser_extracts_known_paths(self):
        paths = _inventory_wave5_deletions()
        for expected in ("plugin_api.py", "theme.py", "ui_controls.py", "bandscope/app/refactored_app.py"):
            self.assertIn(expected, paths)


if __name__ == "__main__":
    unittest.main()
