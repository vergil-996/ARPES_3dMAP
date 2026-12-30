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
import traceback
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


def run_selftest_child(config_path: str) -> int:
    """``--selftest-child`` 分流：供冻结版与源码版离屏自测子进程复用。"""
    from bandscope.kernel._selftest_child import main as selftest_child_main

    return int(selftest_child_main([str(config_path or "")]) or 0)


_ORIGINAL_EXCEPTHOOK: Optional[Callable[..., Any]] = None
_INSTALLED_EXCEPTHOOK: Optional[Callable[..., Any]] = None
_PLUGIN_CRASH_COUNTS: Dict[str, int] = {}
_AUTO_DISABLE_THRESHOLD = 3
_IN_EXCEPTHOOK = False


def identify_plugin_from_traceback(
    tb: Any,
    runtime: Optional[lifecycle_module.KernelRuntime] = None,
) -> Optional[str]:
    """根据异常调用栈的 ``_bandscope_pkg_*`` 模块名识别涉事插件 ID。"""
    if tb is None:
        return None
    prefix_to_plugin: Dict[str, str] = {}
    if runtime is not None:
        try:
            for instance in runtime.active_instances():
                for prefix in getattr(instance, "_module_prefixes", ()):
                    if prefix:
                        prefix_to_plugin[str(prefix)] = str(instance.plugin_id)
        except Exception:  # noqa: BLE001
            pass
    matched: Optional[str] = None
    current = tb
    while current is not None:
        frame = getattr(current, "tb_frame", None)
        module_name = str(frame.f_globals.get("__name__", "") if frame is not None else "")
        if module_name.startswith("_bandscope_pkg_"):
            for prefix, pid in prefix_to_plugin.items():
                if module_name == prefix or module_name.startswith(prefix + "."):
                    matched = pid
                    break
            else:
                parts = module_name[len("_bandscope_pkg_"):].split(".", 1)[0]
                if "_" in parts:
                    candidate = parts.rsplit("_", 1)[0]
                    if candidate:
                        matched = candidate
        current = getattr(current, "tb_next", None)
    return matched


def _notify_runtime_exception(
    runtime: Optional[lifecycle_module.KernelRuntime],
    plugin_id: Optional[str],
    exc_type: Any,
    exc_value: BaseException,
    *,
    auto_disabled: bool = False,
) -> None:
    summary = f"{getattr(exc_type, '__name__', 'Exception')}: {exc_value}"
    if plugin_id:
        title = "插件运行异常"
        if auto_disabled:
            message = f"插件 {plugin_id} 连续发生未捕获异常，已自动停用（下次启动不再加载）：{summary}"
        else:
            message = f"插件 {plugin_id} 发生未捕获异常（已拦截以防止闪退）：{summary}"
    else:
        title = "程序异常"
        message = f"捕获到未处理异常（已拦截以防止闪退）：{summary}"
    if runtime is None:
        return
    try:
        runtime.recovery.add_notice(
            "error" if auto_disabled else "warning",
            message,
            plugin_id=plugin_id or "",
            action_label="查看诊断",
            action_kind="view_diagnostics",
            details={"error": summary, "auto_disabled": auto_disabled},
        )
    except Exception:  # noqa: BLE001
        pass
    try:
        shell = runtime.services.lookup("core.shell")
        notifier = getattr(shell, "show_recovery_notice", None) if shell is not None else None
        if callable(notifier):
            with caller_scope("kernel"):
                notifier(title, message)
    except Exception:  # noqa: BLE001
        pass


def install_qt_excepthook(
    runtime: Optional[lifecycle_module.KernelRuntime] = None,
    *,
    auto_disable_threshold: int = _AUTO_DISABLE_THRESHOLD,
    on_exception: Optional[Callable[[Optional[str], Any, BaseException, Any], None]] = None,
) -> Callable[..., Any]:
    """安装全局 ``sys.excepthook``，阻断 PyQt5 把槽函数/定时器未捕获异常升级为 ``qFatal``。"""
    global _ORIGINAL_EXCEPTHOOK, _INSTALLED_EXCEPTHOOK
    if _ORIGINAL_EXCEPTHOOK is None:
        _ORIGINAL_EXCEPTHOOK = sys.excepthook
    _PLUGIN_CRASH_COUNTS.clear()

    def _hook(exc_type: Any, exc_value: BaseException, exc_tb: Any) -> None:
        global _IN_EXCEPTHOOK
        if issubclass(exc_type, KeyboardInterrupt):
            if _ORIGINAL_EXCEPTHOOK is not None:
                _ORIGINAL_EXCEPTHOOK(exc_type, exc_value, exc_tb)
            return
        if _IN_EXCEPTHOOK:
            return
        _IN_EXCEPTHOOK = True
        try:
            plugin_id = identify_plugin_from_traceback(exc_tb, runtime)
            if plugin_id:
                _LOGGER.error(
                    "拦截到插件 %s 的未捕获异常（已阻止 qFatal 闪退）",
                    plugin_id,
                    exc_info=(exc_type, exc_value, exc_tb),
                )
            else:
                _LOGGER.error(
                    "拦截到未捕获异常（已阻止 qFatal 闪退）",
                    exc_info=(exc_type, exc_value, exc_tb),
                )
            auto_disabled = False
            if plugin_id and not plugin_id.startswith("builtin.") and runtime is not None:
                count = _PLUGIN_CRASH_COUNTS.get(plugin_id, 0) + 1
                _PLUGIN_CRASH_COUNTS[plugin_id] = count
                if auto_disable_threshold > 0 and count >= auto_disable_threshold:
                    try:
                        runtime._disable_crashed_external_plugin(
                            plugin_id,
                            f"运行期连续 {count} 次未捕获异常：{exc_type.__name__}: {exc_value}",
                        )
                        auto_disabled = True
                    except Exception:  # noqa: BLE001
                        _LOGGER.exception("自动停用反复异常插件 %s 失败", plugin_id)
            _notify_runtime_exception(
                runtime, plugin_id, exc_type, exc_value, auto_disabled=auto_disabled
            )
            if callable(on_exception):
                on_exception(plugin_id, exc_type, exc_value, exc_tb)
        except Exception:  # noqa: BLE001
            try:
                sys.stderr.write("".join(traceback.format_exception(exc_type, exc_value, exc_tb)))
            except Exception:  # noqa: BLE001
                pass
        finally:
            _IN_EXCEPTHOOK = False

    _INSTALLED_EXCEPTHOOK = _hook
    sys.excepthook = _hook
    return _hook


def uninstall_qt_excepthook() -> None:
    """恢复安装前的 ``sys.excepthook``（避免测试或嵌套引导残留）。"""
    global _ORIGINAL_EXCEPTHOOK, _INSTALLED_EXCEPTHOOK
    if _INSTALLED_EXCEPTHOOK is not None and sys.excepthook is _INSTALLED_EXCEPTHOOK:
        sys.excepthook = _ORIGINAL_EXCEPTHOOK if _ORIGINAL_EXCEPTHOOK is not None else sys.__excepthook__
    _INSTALLED_EXCEPTHOOK = None
    _ORIGINAL_EXCEPTHOOK = None
    _PLUGIN_CRASH_COUNTS.clear()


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
        "safe_mode": False,
        "no_external_plugins": False,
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
        if arg == "--safe-mode":
            options["safe_mode"] = True
            index += 1
            continue
        if arg == "--no-external-plugins":
            options["no_external_plugins"] = True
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

    disable_ext_button = QtWidgets.QPushButton("停用全部外部插件")
    disable_ext_button.setObjectName("safe_recovery_disable_external_button")

    def _disable_external() -> None:
        count = 0
        if runtime is not None:
            try:
                count = int(runtime.disable_all_external_plugins() or 0)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("停用全部外部插件失败")
            try:
                runtime.recovery.clear_boot_sentinel()
            except Exception:  # noqa: BLE001
                pass
            try:
                runtime.recovery.clear_quarantine(service_id="external.plugin")
            except Exception:  # noqa: BLE001
                pass
        label.setText(f"已停用 {count} 个外部插件并清除启动哨兵，请重新启动 BandScope。")

    disable_ext_button.clicked.connect(_disable_external)
    layout.addWidget(disable_ext_button)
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
    if raw_args and raw_args[0] == "--selftest-child":
        target = raw_args[1] if len(raw_args) > 1 else ""
        return run_selftest_child(target)
    if raw_args and raw_args[0] == "--agent-mcp":
        target = raw_args[1] if len(raw_args) > 1 else ""
        return run_agent_mcp(target)

    options, error = _parse_args(raw_args)
    if options is None:
        print(error, file=sys.stderr)
        return 2
    if options.get("help"):
        print("用法: python -m bandscope.kernel.bootstrap [--smoke] [--safe-mode] [--no-external-plugins] [--data-root PATH] [--bundled-root PATH] [--product-manifest PATH] [--plugin-dir PATH]")
        return 0

    # Qt 属性与插件路径必须在 QApplication 创建之前配置。
    from bandscope.kernel.platform_info import warm_platform_info

    warm_platform_info()
    configure_qt_high_dpi()
    configure_qt_plugin_path()

    try:
        from PyQt5 import QtCore, QtWidgets

        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv[:1])
        app.setApplicationName(APP_NAME)
        app.setApplicationDisplayName(APP_NAME)
        app.setApplicationVersion(APP_VERSION)
    except Exception as exc:  # noqa: BLE001
        print(f"无法初始化 Qt 应用：{exc}", file=sys.stderr)
        return 1

    load_external = not bool(options.get("safe_mode") or options.get("no_external_plugins"))
    offscreen = _is_offscreen()
    headless = bool(options.get("smoke") or offscreen)

    from contextlib import ExitStack
    from tempfile import TemporaryDirectory
    from bandscope.kernel.storage_paths import StoragePaths, old_root
    from bandscope.kernel.storage_startup import installed_paths
    from bandscope.kernel.language_startup import initialize_language

    with ExitStack() as resources:
        language_store = None
        if options.get("data_root"):
            paths = StoragePaths(Path(options["data_root"]))
        elif headless or os.environ.get("BANDSCOPE_SELFTEST") == "1":
            paths = StoragePaths(Path(resources.enter_context(TemporaryDirectory(prefix="bandscope-smoke-"))))
        elif getattr(sys, "frozen", False):
            language_store = initialize_language(app, None, installed=True)
            paths = installed_paths()
            if paths is None:
                return 1
            resources.callback(paths.account.close)
        else:
            paths = StoragePaths(old_root())
        if not headless:
            if language_store is None:
                language_store = initialize_language(app, paths.data, installed=False)
            if language_store.get("language") is None:
                from bandscope.core.i18n import language_preference
                language_store.set("language", language_preference())
        return _run_application(app, options, paths, headless, load_external)


def _run_application(app, options, paths, headless, load_external):
    from PyQt5 import QtCore, QtWidgets

    runtime = lifecycle_module.KernelRuntime(
        data_root=paths.data,
        storage_paths=paths,
        app_version=APP_VERSION,
        product_manifest_path=Path(options["product_manifest"]) if options.get("product_manifest") else None,
        builtin_root=Path(options["bundled_root"]) if options.get("bundled_root") else None,
        external_plugin_roots=[Path(item) for item in options.get("plugin_dirs") or []],
        load_external_plugins=load_external,
    )
    if not headless:
        install_qt_excepthook(runtime)
    try:
        receipt = runtime.boot(defer_sentinel_clear=not headless)
    except KeyboardInterrupt:
        raise
    except BaseException as exc:  # noqa: BLE001 - 引导期兜底进入最小安全恢复窗口
        _LOGGER.exception("内核引导异常")
        receipt = lifecycle_module.BootReceipt(
            ok=False,
            healthy=False,
            safe_mode=True,
            code="activation_failed",
            message=f"内核引导异常：{exc}",
        )

    if not load_external:
        runtime.recovery.add_notice(
            "info",
            "本次以安全模式启动（已跳过全部外部插件）。如需恢复，请移除 --safe-mode / --no-external-plugins 参数后重启。",
        )

    if headless:
        _print_smoke_summary(receipt)
        try:
            runtime.shutdown()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("内核关闭时出错")
        return 0 if receipt.ok else 2

    def _run_safe_recovery(summary: str) -> int:
        recovery_window = build_safe_recovery_window(summary, runtime)
        recovery_window.show()
        try:
            return int(app.exec_())
        finally:
            uninstall_qt_excepthook()
            try:
                runtime.shutdown()
            except Exception:  # noqa: BLE001
                pass

    if receipt.safe_mode:
        return _run_safe_recovery(receipt.message)

    # 外壳插件负责展示主窗口：优先 make/取得 window() 再显示，其次调用 show_main_window()。
    shell = runtime.services.lookup("core.shell")
    shown = False
    if shell is not None:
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
                        shown = True
                        break
                    except Exception:  # noqa: BLE001
                        _LOGGER.exception("调用外壳 %s() 失败", method_name)
        # 把启动期恢复通知送入外壳非模态恢复提示条。
        notifier = getattr(shell, "show_recovery_notice", None)
        if callable(notifier):
            for notice in runtime.recovery.notices():
                try:
                    title = "启动恢复说明" if notice.level != "error" else "启动故障"
                    with caller_scope("kernel"):
                        notifier(title, notice.message)
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("展示恢复通知条失败")
    if not shown:
        return _run_safe_recovery(
            "主窗口外壳（core.shell）未就绪或展示失败，已进入最小安全恢复模式。"
        )
    # 延后清除启动哨兵：确保主窗口构建与首帧事件循环平稳度过后再解除硬崩溃保护。
    sentinel_timer = QtCore.QTimer()
    sentinel_timer.setSingleShot(True)
    def on_started():
        runtime.recovery.clear_boot_sentinel()
        if paths.account and load_external and receipt.ok and receipt.healthy:
            from bandscope.kernel.storage_startup import confirm_migration
            if confirm_migration(runtime):
                runtime.events.publish("kernel.storage_ready", {})

    def check_location():
        try:
            paths.account.check_active()
        except (ValueError, OSError) as exc:
            monitor.stop()
            while True:
                answer = QtWidgets.QMessageBox.warning(
                    None, "用户数据位置已断开", f"{exc}\n请接回原磁盘后重试。退出后可在下次启动重新定位。",
                    QtWidgets.QMessageBox.Retry | QtWidgets.QMessageBox.Close,
                    QtWidgets.QMessageBox.Retry,
                )
                if answer != QtWidgets.QMessageBox.Retry:
                    app.closeAllWindows()
                    break
                try:
                    paths.account.verify()
                    for store in runtime._settings.values():
                        store._loaded = False
                    break
                except (ValueError, OSError):
                    continue
            monitor.start()

    monitor = QtCore.QTimer()
    if paths.account:
        monitor.timeout.connect(check_location)
        monitor.start(5000)
    sentinel_timer.timeout.connect(on_started)
    sentinel_timer.start(2000)
    close_subscription = _bind_main_window_exit(app, runtime)
    try:
        return int(app.exec_())
    finally:
        monitor.stop()
        sentinel_timer.stop()
        if close_subscription is not None:
            try:
                close_subscription.release()
            except Exception:  # noqa: BLE001
                pass
        uninstall_qt_excepthook()
        try:
            runtime.shutdown()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("内核关闭时出错")


if __name__ == "__main__":
    raise SystemExit(main())
