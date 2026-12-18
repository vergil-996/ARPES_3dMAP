# -*- coding: utf-8 -*-
"""BandScope 2.0 微内核引导入口。

保持与旧启动相同的严格顺序：``--agent-mcp`` 在 GUI 之前分流 → Qt 高 DPI 与
插件路径配置先于 ``QApplication`` 创建 → 内核发现/激活/健康自检 → 最小安全恢复
窗口（仅在关键故障时）。可用 ``python -m bandscope.kernel.bootstrap`` 离屏启动。
"""
from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from bandscope.kernel import compat as compat_module
from bandscope.kernel import lifecycle as lifecycle_module
from bandscope.kernel import registry as registry_module
from bandscope.kernel.caller import caller_scope

APP_NAME = "BandScope"
APP_VERSION = compat_module.KERNEL_APP_VERSION

_LOGGER = logging.getLogger("bandscope.kernel.bootstrap")

#: 供 builtin.agent（Wave 4）注册本地 MCP 桥接处理器；在创建 QApplication 之前调用。
_AGENT_MCP_HANDLERS: List[Callable[[str], int]] = []


def register_agent_mcp_handler(handler: Callable[[str], int]) -> Callable[[], None]:
    """注册 ``--agent-mcp <target>`` 的桥接处理器（不导入旧 app 或插件源码）。"""
    if not callable(handler):
        raise TypeError("agent-mcp 处理器必须可调用")
    _AGENT_MCP_HANDLERS.append(handler)

    def unregister() -> None:
        try:
            _AGENT_MCP_HANDLERS.remove(handler)
        except ValueError:
            pass

    return unregister


def run_agent_mcp(target: str) -> int:
    """``--agent-mcp`` 分流：绝不创建 QApplication，也不导入旧 app 单体。"""
    if _AGENT_MCP_HANDLERS:
        handler = _AGENT_MCP_HANDLERS[-1]
        return int(handler(str(target or "")) or 0)
    print(
        "BandScope 2.0 的 --agent-mcp 桥接处理器尚未注册（等待 builtin.agent 提供本地 MCP 入口）。",
        file=sys.stderr,
    )
    return 2


def configure_qt_high_dpi() -> None:
    """在创建 QApplication 之前启用高分屏属性与原生兄弟控件保护。"""
    os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "1")
    os.environ.setdefault("QT_SCALE_FACTOR_ROUNDING_POLICY", "PassThrough")
    try:
        from PyQt5.QtCore import QCoreApplication, Qt
    except Exception:  # noqa: BLE001
        return
    if QCoreApplication.instance() is not None:
        return
    for attribute_name in (
        "AA_EnableHighDpiScaling",
        "AA_UseHighDpiPixmaps",
        "AA_DontCreateNativeWidgetSiblings",
    ):
        attribute = getattr(Qt, attribute_name, None)
        if attribute is not None:
            QCoreApplication.setAttribute(attribute, True)


def configure_qt_plugin_path() -> None:
    """帮助 Qt 在非 ASCII 安装路径下找到平台插件。"""
    try:
        import PyQt5
    except Exception:  # noqa: BLE001
        return
    pyqt_root = Path(PyQt5.__file__).resolve().parent
    plugins_dir = pyqt_root / "Qt5" / "plugins"
    platforms_dir = plugins_dir / "platforms"
    if not platforms_dir.exists():
        return
    os.environ.setdefault("QT_PLUGIN_PATH", str(plugins_dir))
    os.environ.setdefault("QT_QPA_PLATFORM_PLUGIN_PATH", str(platforms_dir))


def _parse_args(argv: Sequence[str]) -> Tuple[Optional[Dict[str, Any]], str]:
    options: Dict[str, Any] = {
        "data_root": None,
        "bundled_root": None,
        "product_manifest": None,
        "plugin_dirs": [],
        "smoke": False,
        "help": False,
    }
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg in ("-h", "--help"):
            options["help"] = True
            index += 1
            continue
        if arg == "--smoke":
            options["smoke"] = True
            index += 1
            continue
        if arg in ("--data-root", "--bundled-root", "--product-manifest", "--plugin-dir"):
            if index + 1 >= len(argv):
                return None, f"参数 {arg} 缺少取值。"
            value = argv[index + 1]
            index += 2
            if arg == "--data-root":
                options["data_root"] = value
            elif arg == "--bundled-root":
                options["bundled_root"] = value
            elif arg == "--product-manifest":
                options["product_manifest"] = value
            else:
                options["plugin_dirs"].append(value)
            continue
        return None, f"未知参数：{arg}"
    return options, ""


def _is_offscreen() -> bool:
    return os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen"


def build_safe_recovery_window(
    summary: str,
    runtime: Optional[lifecycle_module.KernelRuntime] = None,
) -> Any:
    """最小安全恢复窗口：仅诊断日志与「重置核心服务提供者」按钮。"""
    from PyQt5 import QtWidgets

    dialog = QtWidgets.QWidget()
    dialog.setObjectName("bandscope_safe_recovery_window")
    dialog.setWindowTitle(f"{APP_NAME} 安全恢复")
    layout = QtWidgets.QVBoxLayout(dialog)
    label = QtWidgets.QLabel("BandScope 遇到启动故障，已进入最小安全恢复模式。")
    label.setObjectName("safe_recovery_title")
    layout.addWidget(label)
    log_view = QtWidgets.QPlainTextEdit()
    log_view.setObjectName("safe_recovery_diagnostics")
    log_view.setReadOnly(True)
    lines: List[str] = [str(summary or "")]
    if runtime is not None:
        try:
            for notice in runtime.recovery.notices():
                if notice.message:
                    lines.append(f"[{notice.level}] {notice.message}")
            for entry in runtime.recovery.quarantined_entries():
                lines.append(f"[隔离] {entry.service_id} <- {entry.plugin_id}: {entry.summary}")
        except Exception:  # noqa: BLE001
            pass
    log_view.setPlainText("\n".join(line for line in lines if line))
    layout.addWidget(log_view, 1)
    reset_button = QtWidgets.QPushButton("重置核心服务提供者并清除隔离")
    reset_button.setObjectName("safe_recovery_reset_button")

    def _reset() -> None:
        if runtime is not None:
            try:
                if runtime.policy is not None:
                    runtime.policy.reset_all_after_failure()
            except Exception:  # noqa: BLE001
                _LOGGER.exception("重置核心服务提供者失败")
            try:
                runtime.recovery.reset_state_files()
            except Exception:  # noqa: BLE001
                _LOGGER.exception("清除隔离状态失败")
        label.setText("已重置核心服务提供者与隔离记录，请重新启动 BandScope。")

    reset_button.clicked.connect(_reset)
    layout.addWidget(reset_button)
    return dialog


def _print_smoke_summary(receipt: lifecycle_module.BootReceipt) -> None:
    payload = {
        "ok": receipt.ok,
        "healthy": receipt.healthy,
        "safe_mode": receipt.safe_mode,
        "activated": list(receipt.activated),
        "pending_core": list(receipt.pending_core),
        "quarantined": [list(item) for item in receipt.quarantined],
        "plan_code": receipt.plan_code,
    }
    print(json.dumps(payload, ensure_ascii=False))


#: 外壳主窗口关闭事件主题（与 builtin.shell 约定，未修改冻结契约）。
EVENT_SHELL_WINDOW_CLOSING = "shell.window_closing"


def _bind_main_window_exit(app: Any, runtime: Any) -> Any:
    """主窗口关闭时退出 Qt 事件循环并关闭残留顶层窗口，确保进入 ``runtime.shutdown()``。"""
    from PyQt5 import QtCore

    scheduled = False

    def _finish_exit() -> None:
        try:
            app.closeAllWindows()
        except Exception:  # noqa: BLE001
            pass
        try:
            app.quit()
        except Exception:  # noqa: BLE001
            pass

    def _on_window_closing(_payload: Any = None) -> None:
        nonlocal scheduled
        if scheduled:
            return
        scheduled = True
        try:
            QtCore.QTimer.singleShot(0, _finish_exit)
        except Exception:  # noqa: BLE001
            _finish_exit()

    try:
        return runtime.events.subscribe(
            EVENT_SHELL_WINDOW_CLOSING,
            _on_window_closing,
            owner_plugin_id="kernel",
        )
    except Exception:  # noqa: BLE001
        return None


def main(argv: Optional[Sequence[str]] = None) -> int:
    """微内核主入口（``python -m bandscope.kernel.bootstrap``）。"""
    raw_args = list(sys.argv[1:] if argv is None else argv)
    if raw_args and raw_args[0] == "--agent-mcp":
        target = raw_args[1] if len(raw_args) > 1 else ""
        return run_agent_mcp(target)

    options, error = _parse_args(raw_args)
    if options is None:
        print(error, file=sys.stderr)
        return 2
    if options.get("help"):
        print("用法: python -m bandscope.kernel.bootstrap [--smoke] [--data-root PATH] [--bundled-root PATH] [--product-manifest PATH] [--plugin-dir PATH]")
        return 0

    # Qt 属性与插件路径必须在 QApplication 创建之前配置。
    configure_qt_high_dpi()
    configure_qt_plugin_path()

    try:
        from PyQt5 import QtWidgets

        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv[:1])
        app.setApplicationName(APP_NAME)
        app.setApplicationDisplayName(APP_NAME)
        app.setApplicationVersion(APP_VERSION)
    except Exception as exc:  # noqa: BLE001
        print(f"无法初始化 Qt 应用：{exc}", file=sys.stderr)
        return 1

    data_root = options.get("data_root")
    runtime = lifecycle_module.KernelRuntime(
        data_root=Path(data_root) if data_root else None,
        app_version=APP_VERSION,
        product_manifest_path=Path(options["product_manifest"]) if options.get("product_manifest") else None,
        builtin_root=Path(options["bundled_root"]) if options.get("bundled_root") else None,
        external_plugin_roots=[Path(item) for item in options.get("plugin_dirs") or []],
    )
    try:
        receipt = runtime.boot()
    except Exception as exc:  # noqa: BLE001 - 引导期兜底进入最小安全恢复窗口
        _LOGGER.exception("内核引导异常")
        receipt = lifecycle_module.BootReceipt(
            ok=False,
            healthy=False,
            safe_mode=True,
            code="activation_failed",
            message=f"内核引导异常：{exc}",
        )

    offscreen = _is_offscreen()
    if options.get("smoke") or offscreen:
        _print_smoke_summary(receipt)
        try:
            runtime.shutdown()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("内核关闭时出错")
        return 0 if receipt.ok else 2

    if receipt.safe_mode:
        window = build_safe_recovery_window(receipt.message, runtime)
        window.show()
        try:
            return int(app.exec_())
        finally:
            try:
                runtime.shutdown()
            except Exception:  # noqa: BLE001
                pass

    # 外壳插件负责展示主窗口：优先 make/取得 window() 再显示，其次调用 show_main_window()。
    shell = runtime.services.lookup("core.shell")
    if shell is not None:
        shown = False
        for factory_name in ("window", "ensure_window"):
            factory = getattr(shell, factory_name, None)
            if not callable(factory):
                continue
            try:
                with caller_scope("kernel"):
                    window = factory()
            except Exception:  # noqa: BLE001
                _LOGGER.exception("调用外壳 %s() 失败", factory_name)
                continue
            if window is not None:
                shower = getattr(window, "showMaximized", None) or getattr(window, "show", None)
                if callable(shower):
                    shower()
                    shown = True
                    break
        if not shown:
            for method_name in ("show_main_window", "show_window", "show"):
                method = getattr(shell, method_name, None)
                if callable(method):
                    try:
                        with caller_scope("kernel"):
                            method()
                        break
                    except Exception:  # noqa: BLE001
                        _LOGGER.exception("调用外壳 %s() 失败", method_name)
        # 把启动期恢复通知送入外壳非模态恢复提示条。
        notifier = getattr(shell, "show_recovery_notice", None)
        if callable(notifier):
            for notice in receipt.notices:
                try:
                    title = "启动恢复说明" if notice.level != "error" else "启动故障"
                    with caller_scope("kernel"):
                        notifier(title, notice.message)
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("展示恢复通知条失败")
    close_subscription = _bind_main_window_exit(app, runtime)
    try:
        return int(app.exec_())
    finally:
        if close_subscription is not None:
            try:
                close_subscription.release()
            except Exception:  # noqa: BLE001
                pass
        try:
            runtime.shutdown()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("内核关闭时出错")


if __name__ == "__main__":
    raise SystemExit(main())
