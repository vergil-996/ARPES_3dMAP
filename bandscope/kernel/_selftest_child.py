# -*- coding: utf-8 -*-
"""自测子进程入口（仅供 selftest_runner 使用，不对外导出）。

在 ``QT_QPA_PLATFORM=offscreen`` 下执行：
- ``mode == "numeric"``：按 tests/selftest.json 逐用例运行入口函数并核对结果；
- ``mode == "interaction"``：引导内核并加载被测插件，运行 tests/ui_selftest.py::run(driver)。
"""
from __future__ import annotations

import importlib.util
import json
import sys
import traceback
from pathlib import Path
from typing import Any, Dict, Mapping, Sequence, Tuple



def _write_result(result_path: str, payload: Mapping[str, Any]) -> None:
    try:
        Path(result_path).write_text(json.dumps(dict(payload), ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def _to_float_array(value: Any):
    import numpy as np

    if isinstance(value, Mapping):
        raise ValueError("数值测试输入/输出不支持对象映射。")
    if isinstance(value, (list, tuple)):
        if any(isinstance(item, (list, tuple)) for item in value):
            return np.asarray([_to_float_array(item) for item in value], dtype=np.float64)
    return np.asarray(value, dtype=np.float64)


def _run_numeric(config: Mapping[str, Any]) -> Dict[str, Any]:
    import numpy as np

    project_dir = Path(str(config["project_dir"]))
    spec = dict(config.get("spec") or {})
    entry_rel = str(spec.get("entry") or "tests/selftest.py")
    entry_path = project_dir / entry_rel
    if not entry_path.is_file():
        return {"ok": False, "passed": False, "error": f"找不到数值自测入口：{entry_rel}"}
    module_name = "_bandscope_numeric_selftest_module"
    spec_obj = importlib.util.spec_from_file_location(module_name, entry_path)
    if spec_obj is None or spec_obj.loader is None:
        return {"ok": False, "passed": False, "error": f"无法加载数值自测入口：{entry_rel}"}
    sys.path.insert(0, str(project_dir))
    old_bytecode = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        try:
            module = importlib.util.module_from_spec(spec_obj)
            sys.modules[module_name] = module
            spec_obj.loader.exec_module(module)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "passed": False, "error": f"加载数值自测入口失败：{exc}", "traceback": traceback.format_exc(limit=5)}
        function = getattr(module, str(spec.get("function") or "run"), None)
        if not callable(function):
            return {"ok": False, "passed": False, "error": f"数值自测入口缺少可调用函数 {spec.get('function')!r}。"}
        cases_report = []
        all_passed = True
        for case in spec.get("tests") or []:
            name = str(case.get("name") or "")
            try:
                inputs = {str(k): _to_float_array(v) for k, v in (case.get("inputs") or {}).items()}
                params = dict(case.get("params") or {})
                returned = function(inputs, params)
                if not isinstance(returned, Mapping):
                    raise ValueError("run(inputs, params) 必须返回 dict。")
                expected_raw = dict(case.get("expected") or {})
                if set(returned) != set(expected_raw):
                    raise ValueError(
                        f"返回字段与 expected 不一致（多出 {sorted(set(returned) - set(expected_raw))}，缺少 {sorted(set(expected_raw) - set(returned))}）。"
                    )
                for key, expected_value in expected_raw.items():
                    expected = _to_float_array(expected_value)
                    if expected.size == 0:
                        raise ValueError(f"expected[{key}] 不能为空。")
                    actual = _to_float_array(returned[key])
                    if actual.dtype != np.float64:
                        raise ValueError(f"实际结果 {key} 不是 float64。")
                    if actual.shape != expected.shape:
                        raise ValueError(f"结果 {key} 形状 {actual.shape} 与期望 {expected.shape} 不一致。")
                    if np.isinf(actual).any():
                        raise ValueError(f"结果 {key} 包含无穷值。")
                    if not np.allclose(
                        actual,
                        expected,
                        rtol=float(case.get("rtol", 1e-6)),
                        atol=float(case.get("atol", 1e-9)),
                        equal_nan=True,
                    ):
                        raise ValueError(f"结果 {key} 与期望不一致。")
                cases_report.append({"name": name, "passed": True})
            except Exception as exc:  # noqa: BLE001
                all_passed = False
                cases_report.append({"name": name, "passed": False, "error": str(exc)})
        return {
            "ok": bool(all_passed),
            "passed": bool(all_passed),
            "cases": cases_report,
            "error": "" if all_passed else "存在未通过的数值自测用例。",
        }
    finally:
        sys.dont_write_bytecode = old_bytecode
        try:
            sys.path.remove(str(project_dir))
        except ValueError:
            pass


def _run_interaction(config: Mapping[str, Any]) -> Dict[str, Any]:
    from bandscope.contracts.plugin import PluginOrigin
    from bandscope.kernel import discovery as discovery_module
    from bandscope.kernel import manifest as manifest_module
    from bandscope.kernel.lifecycle import KernelRuntime
    from bandscope.kernel.selftest_runner import SelftestDriver  # 延迟导入避免循环

    project_dir = Path(str(config["project_dir"]))
    plugin_id = str(config.get("plugin_id") or project_dir.name)
    ui_selftest_rel = str(config.get("ui_selftest") or "tests/ui_selftest.py")
    loaded = manifest_module.load_manifest_dir(project_dir, origin=PluginOrigin.LOCAL_UNSIGNED)
    if not loaded.ok or loaded.manifest is None:
        return {"ok": False, "passed": False, "error": f"加载插件清单失败：{loaded.message}"}
    manifest = loaded.manifest
    runtime = KernelRuntime(
        data_root=Path(str(config.get("data_root") or (project_dir.parent / "data"))),
        builtin_root=config.get("bundled_root"),
        product_manifest_path=config.get("product_manifest_path"),
    )
    driver = None
    try:
        if config.get("load_bundled"):
            boot = runtime.boot()
            # 安全模式不直接判失败：可能只是 Wave 1 未完成的随附服务缺失；
            # 插件自身能否完成交互由自测脚本断言。
            boot_summary = {
                "ok": boot.ok,
                "healthy": boot.healthy,
                "safe_mode": boot.safe_mode,
                "activated": list(boot.activated),
            }
        else:
            runtime.configure_policy({})
            boot_summary = {"ok": True, "healthy": True, "safe_mode": False, "activated": []}
        # 支持双工程/多工程离屏联测：先登记并按依赖顺序激活全部伴随工程与主工程
        companion_entries = []
        for raw_cdir in config.get("companion_dirs") or ():
            cdir = Path(str(raw_cdir))
            cloaded = manifest_module.load_manifest_dir(cdir, origin=PluginOrigin.LOCAL_UNSIGNED)
            if not cloaded.ok or cloaded.manifest is None:
                return {"ok": False, "passed": False, "error": f"加载伴随工程清单失败：{cloaded.message}"}
            companion_entries.append((cloaded.manifest, cdir))
            runtime.register_catalog_entry(
                discovery_module.DiscoveredPlugin(manifest=cloaded.manifest, directory=cdir, origin=PluginOrigin.LOCAL_UNSIGNED)
            )
        if not companion_entries:
            runtime.register_catalog_entry(
                discovery_module.DiscoveredPlugin(manifest=manifest, directory=project_dir, origin=PluginOrigin.LOCAL_UNSIGNED)
            )
            instance = runtime.activate_manifest(manifest, project_dir, origin=PluginOrigin.LOCAL_UNSIGNED)
        else:
            runtime.register_catalog_entry(
                discovery_module.DiscoveredPlugin(manifest=manifest, directory=project_dir, origin=PluginOrigin.LOCAL_UNSIGNED)
            )
            all_items = {m.id: (m, d) for m, d in companion_entries}
            all_items[manifest.id] = (manifest, project_dir)
            from bandscope.kernel.lifecycle import resolve_activation_order

            active_manifests = [inst.manifest for inst in runtime.instances() if inst.manifest is not None]
            order = resolve_activation_order(active_manifests + [m for m, _d in all_items.values()])
            if not order.ok:
                return {"ok": False, "passed": False, "error": f"多工程依赖排序失败：{order.message}"}
            for item_id in order.order:
                if item_id in all_items and runtime.active_instance(item_id) is None:
                    item_manifest, item_dir = all_items[item_id]
                    runtime.activate_manifest(item_manifest, item_dir, origin=PluginOrigin.LOCAL_UNSIGNED)
            instance = runtime.active_instance(manifest.id)
        driver = SelftestDriver(runtime, plugin_id=plugin_id, plugin_manifest=manifest, plugin_dir=project_dir)
        script_path = project_dir / ui_selftest_rel
        if not script_path.is_file():
            return {"ok": False, "passed": False, "error": f"找不到交互自测脚本：{ui_selftest_rel}"}
        spec_obj = importlib.util.spec_from_file_location("_bandscope_ui_selftest_module", script_path)
        if spec_obj is None or spec_obj.loader is None:
            return {"ok": False, "passed": False, "error": f"无法加载交互自测脚本：{ui_selftest_rel}"}
        old_bytecode = sys.dont_write_bytecode
        sys.dont_write_bytecode = True
        try:
            module = importlib.util.module_from_spec(spec_obj)
            sys.modules["_bandscope_ui_selftest_module"] = module
            spec_obj.loader.exec_module(module)
            run_fn = getattr(module, "run", None)
            if not callable(run_fn):
                return {"ok": False, "passed": False, "error": "tests/ui_selftest.py 必须提供 run(driver) 函数。"}
            run_fn(driver)
        finally:
            sys.dont_write_bytecode = old_bytecode
        return {"ok": True, "passed": True, "boot": boot_summary, "report": driver.snapshot()}
    except KeyboardInterrupt:
        raise
    except BaseException as exc:  # noqa: BLE001
        return {
            "ok": False,
            "passed": False,
            "error": f"交互自测失败：{exc}",
            "traceback": traceback.format_exc(limit=8),
        }
    finally:
        if driver is not None:
            try:
                driver.close()
            except Exception:  # noqa: BLE001
                pass
        try:
            runtime.shutdown()
        except Exception:  # noqa: BLE001
            pass


def _run_smoke(config: Mapping[str, Any]) -> Dict[str, Any]:
    """零配置最小离屏冒烟：引导 → 激活 → 刷新外壳槽位/菜单 → 卸载零残留。"""
    from bandscope.contracts.plugin import PluginOrigin
    from bandscope.kernel import discovery as discovery_module
    from bandscope.kernel import manifest as manifest_module
    from bandscope.kernel.caller import caller_scope
    from bandscope.kernel.lifecycle import KernelRuntime
    from bandscope.kernel.selftest_runner import SelftestDriver

    project_dir = Path(str(config["project_dir"]))
    plugin_id = str(config.get("plugin_id") or project_dir.name)
    loaded = manifest_module.load_manifest_dir(project_dir, origin=PluginOrigin.LOCAL_UNSIGNED)
    if not loaded.ok or loaded.manifest is None:
        return {"ok": False, "passed": False, "error": f"加载插件清单失败：{loaded.message}"}
    manifest = loaded.manifest
    runtime = KernelRuntime(
        data_root=Path(str(config.get("data_root") or (project_dir.parent / "data"))),
        builtin_root=config.get("bundled_root"),
        product_manifest_path=config.get("product_manifest_path"),
    )
    driver = None
    slot_refresh = {"attempted": False, "ok": True, "errors": []}
    try:
        if config.get("load_bundled"):
            runtime.boot()
        else:
            runtime.configure_policy({})
        runtime.register_catalog_entry(
            discovery_module.DiscoveredPlugin(manifest=manifest, directory=project_dir, origin=PluginOrigin.LOCAL_UNSIGNED)
        )
        runtime.activate_manifest(manifest, project_dir, origin=PluginOrigin.LOCAL_UNSIGNED)
        driver = SelftestDriver(runtime, plugin_id=plugin_id, plugin_manifest=manifest, plugin_dir=project_dir)
        shell = runtime.services.lookup("core.shell")
        if shell is not None:
            slot_refresh["attempted"] = True
            try:
                driver._ensure_app()
                with caller_scope("kernel"):
                    ensure_window = getattr(shell, "ensure_window", None)
                    if callable(ensure_window):
                        ensure_window()
                    refresh_slots = getattr(shell, "refresh_slots", None)
                    if callable(refresh_slots):
                        refresh_slots()
                    build_menu = getattr(shell, "build_context_menu", None)
                    if callable(build_menu):
                        for menu_slot in ("canvas.context_menu", "page_tree.context_menu"):
                            build_menu(menu_slot)
            except Exception as exc:  # noqa: BLE001
                slot_refresh["ok"] = False
                slot_refresh["errors"].append(f"{type(exc).__name__}: {exc}")
        unload_report = dict(driver.unload_plugin())
        ok = bool(slot_refresh["ok"]) and bool(unload_report.get("ok"))
        error = ""
        if not slot_refresh["ok"]:
            error = "外壳槽位/菜单刷新失败：" + "；".join(slot_refresh["errors"])
        elif not unload_report.get("ok"):
            error = f"插件卸载存在残留：{unload_report}"
        return {
            "ok": ok,
            "passed": ok,
            "error": error,
            "slot_refresh": slot_refresh,
            "unload": unload_report,
        }
    except KeyboardInterrupt:
        raise
    except BaseException as exc:  # noqa: BLE001
        return {
            "ok": False,
            "passed": False,
            "error": f"离屏冒烟失败：{exc}",
            "traceback": traceback.format_exc(limit=8),
            "slot_refresh": slot_refresh,
        }
    finally:
        if driver is not None:
            try:
                driver.close()
            except Exception:  # noqa: BLE001
                pass
        try:
            runtime.shutdown()
        except Exception:  # noqa: BLE001
            pass


def main(argv: Sequence[str] | None = None) -> int:
    from bandscope.kernel.platform_info import warm_platform_info

    warm_platform_info()
    arguments = list(sys.argv[1:] if argv is None else argv)
    if not arguments:
        return 2
    config_path = Path(arguments[0])
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"无法读取自测配置：{exc}", file=sys.stderr)
        return 2
    result_path = str(config.get("result_path") or "")
    mode = str(config.get("mode") or "")
    try:
        if mode == "numeric":
            result = _run_numeric(config)
        elif mode == "interaction":
            result = _run_interaction(config)
        elif mode == "smoke":
            result = _run_smoke(config)
        else:
            result = {"ok": False, "passed": False, "error": f"未知自测模式：{mode!r}"}
    except Exception as exc:  # noqa: BLE001
        result = {
            "ok": False,
            "passed": False,
            "error": f"自测子进程异常：{exc}",
            "traceback": traceback.format_exc(limit=8),
        }
    if result_path:
        _write_result(result_path, result)
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
