"""Native, isolated hot reload check using temporary copies of the bundled examples."""
import json
import shutil
import sys
import tempfile
import time
import traceback
from pathlib import Path
from unittest.mock import Mock, patch

from scripts.validation._common import REPO_ROOT, arguments

SWARM = "voxel_swarm_intro"
FLAT = "flat_band_opacity"


def main():
    args = arguments("plugin-sandbox", default_data=".local/data/WSe2_step.npz")
    from PyQt5.QtCore import QTimer
    from PyQt5.QtWidgets import QApplication, QLabel, QMessageBox
    from bandscope.app.startup import APP_FEEDBACK_STYLE
    app = QApplication(sys.argv)
    app.setStyleSheet(APP_FEEDBACK_STYLE)
    from bandscope.app.refactored_app import My3DAnalyzer
    from bandscope.core.crop_model import CropSelection
    from bandscope.updates.update_settings_dialog import UpdateSettingsPanel

    with patch("bandscope.app.refactored_app.UpdateController") as updater:
        updater.return_value.create_settings_panel.side_effect = lambda: UpdateSettingsPanel()
        window = My3DAnalyzer()
    window.showMaximized()
    session = window.plugin_session
    registry = session.manager.root / "registry.json"
    report = {"checks": [], "screenshots": [], "errors": [], "approved": []}

    def check(label, passed):
        print("PASS" if passed else "FAIL", label, flush=True)
        report["checks"].append({"name": label, "passed": bool(passed)})
        if not passed:
            raise AssertionError(label)

    def spin(seconds=.2, until=None, timeout=60):
        started = time.monotonic()
        while time.monotonic() - started < timeout:
            app.processEvents()
            if until is not None:
                if until():
                    return
            elif time.monotonic() - started >= seconds:
                return
            time.sleep(.012)
        raise TimeoutError("等待渲染或动画超时")

    def settle():
        spin(.5)
        spin(until=lambda: window._render_exact_ready and window.current_render_context is not None)
        spin(.5)

    def capture(name, widget):
        spin()
        path = args.output_dir / f"{name}.png"
        if not widget.grab().save(str(path)):
            raise OSError(path)
        report["screenshots"].append(path.name)

    def scene(name, surface):
        path = args.output_dir / f"{name}.png"
        surface.plotter.screenshot(str(path))
        report["screenshots"].append(path.name)

    def registry_bytes():
        return registry.read_bytes() if registry.exists() else None

    def exercise(root):
        baseline = registry_bytes()
        directories = {}
        for key in (SWARM, FLAT):
            directories[key] = shutil.copytree(
                REPO_ROOT / "plugins" / key, root / key, ignore=shutil.ignore_patterns("__pycache__"))
        check("真实数据加载", window.load_data(str(args.data)))
        settle()
        panel = window.open_plugin_manager()
        tab = panel.sandbox_tab
        panel.tabs.setCurrentWidget(tab)
        dialog = window.settings_dialog
        panel._report = lambda title, text, **kwargs: report["errors"].append([title, text])
        capture("01-empty", dialog)

        # Only the exact private copies created above may be executed by this script.
        def approve(revision):
            trusted = directories.get(revision.manifest.plugin_id) == revision.directory
            if trusted:
                report["approved"].append(revision.digest)
            return trusted

        # Exercise the actual trust prompt without granting permission.
        rejected = []
        def cancel_prompt():
            prompt = app.activeModalWidget()
            if isinstance(prompt, QMessageBox):
                rejected.append(prompt.defaultButton().text() == "取消")
                prompt.grab().save(str(args.output_dir / "01-trust.png"))
                report["screenshots"].append("01-trust.png")
                prompt.reject()
            elif prompt:
                prompt.close()

        QTimer.singleShot(150, cancel_prompt)
        tab._run("load", directories[SWARM])
        check("默认取消且未加载", rejected == [True] and not session.manager.record(SWARM)
              and not report["errors"])
        tab.confirm = approve
        for key in (FLAT, SWARM):
            with patch("bandscope.extensions.sandbox_panel.QFileDialog.getExistingDirectory",
                       return_value=str(directories[key])):
                tab.load_button.click()
            check(f"{key} 成功加载", session.instance_token(key) and tab.selected().plugin_id == key)
        check("仅出现在开发中", tab.table.rowCount() == 2 and not panel.table.rowCount())
        check("平带卡片出现", window.page_render.extension_card_ids().count(FLAT) == 1)
        other = session.instance_token(FLAT)
        settle()
        capture("02-light", dialog)
        dialog.resize(790, 565)
        window._set_theme("dark")
        capture("03-dark-narrow", dialog)
        window._set_theme("light")
        dialog.resize(1040, 680)
        tab.settings_button.click()
        previous = panel._settings_dialogs[SWARM]
        capture("04-original", previous)
        old = session.manager.record(SWARM).instance
        previous_module = type(old).__module__
        old.release = Mock(wraps=old.release)
        source = directories[SWARM] / "settings_panel.py"
        source.write_text(source.read_text(encoding="utf-8").replace(
            'QLabel("体素蜂群入场"', 'QLabel("蜂群入场 · 热加载验证"'), encoding="utf-8")
        check("蜂群入场起播", session.replay_volume_intro(SWARM))
        spin(.12)
        check("重载时正在播放入场", session.intro_active)
        scene("05-intro", window.active_surfaces)
        tab.reload_button.click()
        check("入场收尾", not session.intro_active and not session._intro_timer.isActive())
        check("旧设置自动关闭", SWARM not in panel._settings_dialogs and not previous.isVisible())
        check("旧实例只释放一次", old.release.call_count == 1 and previous_module not in sys.modules)
        check("第二个插件未受影响", session.instance_token(FLAT) == other)
        tab.settings_button.click()
        current = panel._settings_dialogs[SWARM]
        check("修改后的源码生效", any(label.text() == "蜂群入场 · 热加载验证"
                                    for label in current.findChildren(QLabel)))
        capture("06-reloaded", current)
        current.close()
        dialog.hide()
        settle()
        axes = ("X", "Y", "E")
        bounds = []
        for key in axes:
            array = window.core.coords[key]
            lo, hi = float(min(array)), float(max(array))
            bounds.extend((lo + .3 * (hi - lo), lo + .7 * (hi - lo)))
        window.crop_controller.set_selection(CropSelection("3d", axes, tuple(bounds)))
        window.on_cut("crop")
        spin(until=lambda: session.migration_active, timeout=30)
        run = session._migration
        surfaces = [window.view_surfaces(v) for v in (run.view_id_out, run.view_id_in)]
        spin(until=lambda: run.started_at is not None and time.perf_counter()-run.started_at > .15)
        check("双视图迁移中", session.migration_active)
        for index, surface in enumerate(surfaces):
            scene(f"07-migration-{index}", surface)
        result = session.reload_plugin(SWARM, confirm=approve)
        check("迁移中重载", result.state == "completed" and not session.migration_active)
        check("迁移定时器停止", not session._migration_timer.isActive())
        check("两端恢复体数据", all(getattr(s.volume_session, "_reveal", None) is None
                                     and not getattr(s.intro_overlay, "active", False) for s in surfaces))
        settle()
        for index, surface in enumerate(surfaces):
            scene(f"08-restored-{index}", surface)

        window._set_view_zoom(True)
        settle()
        inside = []
        for lo, hi in zip(bounds[::2], bounds[1::2]):
            inside.extend((lo + .32 * (hi - lo), lo + .68 * (hi - lo)))
        window.crop_controller.set_selection(CropSelection("3d", axes, tuple(inside)))
        window.on_cut("erase")
        spin(until=lambda: session.transition_active, timeout=25)
        check("置空过渡中", session.transition_active)
        scene("09-transition", window.active_surfaces)
        result = session.unload_plugin(SWARM)
        check("过渡中卸载并停止动画", result.state == "completed" and not session.transition_active
              and not session._transition_timer.isActive())
        check("蜂群模块已清理", not session.manager.record(SWARM) and not any(
            key.startswith("_bandscope_sandbox_") and SWARM in key for key in sys.modules))
        settle()
        scene("10-after-unload", window.active_surfaces)
        dialog.show()
        tab.refresh(select=FLAT)
        check("平带插件仍在运行", session.instance_token(FLAT) == other)
        old_panel = session.manager.record(FLAT).instance._panel
        entry = directories[FLAT] / "entry.py"
        entry.write_text(entry.read_text(encoding="utf-8").replace(
            "self._panel = panel", 'panel.setObjectName("new-card")\n        self._panel = panel'
        ), encoding="utf-8")
        tab.reload_button.click()
        new_panel = session.manager.record(FLAT).instance._panel
        check("重载替换卡片且只有一份", new_panel is not old_panel and new_panel.objectName() == "new-card"
              and window.page_render.extension_card_ids().count(FLAT) == 1)
        tab.unload_button.click()
        check("开发面板全部移除", not tab.table.rowCount()
              and FLAT not in window.page_render.extension_card_ids())
        capture("11-unloaded", dialog)
        check("登记表字节未改动", registry_bytes() == baseline)
        check("开发目录不产生字节码", not list(root.rglob("*.pyc")))
        check("无插件错误", not report["errors"])

    def run():
        code = 0
        try:
            with tempfile.TemporaryDirectory(prefix="swarm-dev-") as folder:
                exercise(Path(folder))
        except Exception:
            code = 1
            report["errors"].append(traceback.format_exc())
            traceback.print_exc()
        finally:
            (args.output_dir / "report.json").write_text(
                json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
            window.close()
            app.exit(code)

    QTimer.singleShot(150, run)
    return app.exec_()


if __name__ == "__main__":
    raise SystemExit(main())
