"""同机运行 v1.28.0 与当前 Agent 窗口，对照两套主题的完整 Qt 截图。

从仓库根运行 python scripts/validation/compare_agent_dialog_v128.py。
仅使用合成会话、临时目录和离线服务。Windows 使用原生字体，不显示测试窗口。
"""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch
import zipfile


def capture(output: Path, version: str, palette: str):
    import tests  # noqa: F401  先隔离设置、凭据、个人文件和插件目录。
    from PyQt5 import QtCore, QtWidgets
    from bandscope.ui import theme

    reference = version == "v1.28.0"
    if reference:
        from tests.ui.test_agent_dialog_composer import (
            AgentConfig, AgentDialog, MemoryStore, Provider, SessionStore, _Host,
        )
        from tests.ui import test_agent_cards as samples
        from bandscope.agent import export
        from bandscope.agent.skills import SkillStore
        from bandscope.ui.agent_cards import make_card
        from bandscope.ui.agent_export_dialog import ExportDialog
    else:
        from tests.builtin.test_agent_parity2 import Parity2Case, Provider
        from bandscope.builtin.agent import export
        from bandscope.builtin.agent.cards import make_card
        from bandscope.builtin.agent.export_dialog import ExportDialog
        from bandscope.builtin.agent.ui import create_agent_panel

    os.environ["QT_SCALE_FACTOR"] = "1"
    QtCore.QCoreApplication.setAttribute(QtCore.Qt.AA_EnableHighDpiScaling, True)
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    app.setCursorFlashTime(0)
    theme.initialize_theme(palette)
    theme.apply_app_font()
    theme.apply_application_style()
    output.mkdir(exist_ok=True, parents=True)
    fixtures = output.parent.parent / "cards.json"
    scenes = []

    def snap(name, widget):
        for _ in range(12):
            app.processEvents()
        if not widget.grab().save(str(output / (name + ".png"))):
            raise OSError(name)
        scenes.append(name + ".png")

    def dispose(widget):
        widget.close()
        widget.deleteLater()
        QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.DeferredDelete)

    with tempfile.TemporaryDirectory() as directory:
        if reference:
            path = Path(directory)
            cfg = AgentConfig(store=MemoryStore(), sessions=SessionStore(path / "sessions"),
                              skill_store=SkillStore(root=path / "skills"))
            host = _Host(cfg)
            patch("bandscope.ui.agent_dialog.list_models", return_value=["deepseek-flash"]).start()
            dialog = AgentDialog(host)
            payloads = [getattr(samples, kind + "CardTests")().payload() for kind in
                        ("Question", "Plan", "Goal", "Plugin", "SkillPreview", "Choice", "Permission")]
            fixtures.write_text(json.dumps(payloads, ensure_ascii=False), encoding="utf-8")
        else:
            case = Parity2Case()
            case.setUpClass()
            case.setUp()
            cfg = case.ar.config
            cfg.model_fetcher = lambda *_: ["deepseek-flash"]
            cfg.set_unsaved(None)
            case.ar.set_authorization_level("auto")
            dialog = create_agent_panel(case.ar)
            payloads = json.loads(fixtures.read_text(encoding="utf-8"))

        dialog.setAttribute(QtCore.Qt.WA_DontShowOnScreen)
        dialog.resize(1180, 760)
        dialog.show()
        dialog.search.setFocus()
        snap("blank", dialog)
        cfg.set_unsaved(Provider("0" * 16, "offline", "http://localhost", "deepseek-flash", ""))
        if not reference:
            dialog.refresh_providers()
        snap("ready", dialog)
        for name in ("work", "skill", "source"):
            menu = getattr(dialog, "_" + name + "_menu")()
            menu.setAttribute(QtCore.Qt.WA_DontShowOnScreen)
            menu.ensurePolished()
            menu.adjustSize()
            snap(name + "_menu", menu)
            dispose(menu)
        sources = [("abcd0123-trial", "样品甲"), ("9876def0-trial", "样品乙")]

        def capture_selection():
            snap("sources", dialog)
            menu = dialog._source_menu()
            menu.setAttribute(QtCore.Qt.WA_DontShowOnScreen)
            menu.ensurePolished()
            menu.adjustSize()
            snap("sources_menu", menu)
            dispose(menu)

        if reference:
            rows = [SimpleNamespace(session_id=key, alias=label) for key, label in sources]
            with patch.object(host, "source_manager", rows), patch.dict(dialog._snapshot, sources=[sources[1][0]]):
                dialog._sync_source_tooltip()
                capture_selection()
            dialog._sync_source_tooltip()
        else:
            rows = [SimpleNamespace(source_id=key, display_name=label) for key, label in sources]
            with patch.object(case.ar, "workspace", SimpleNamespace(list_sources=lambda: rows)):
                dialog._refresh_sources()
                dialog.toggle_source(sources[1][0], True)
                capture_selection()
            dialog._refresh_sources()
        if reference:
            dialog._sync_restore({"restorable": {"goal": "绘制沿能量方向的切片"}})
        else:
            dialog.controller._restorable_pending = True
            dialog.controller.task = SimpleNamespace(goal="绘制沿能量方向的切片")
            dialog.refresh_restore()
        snap("restore", dialog)
        if reference:
            dialog._sync_restore({})
        else:
            dialog.controller._restorable_pending = False
            dialog.controller.task = None
            dialog.refresh_restore()
        if reference:
            dialog._sync_chips({"builtin": "plan", "skills": []})
        else:
            dialog._choose_builtin("plan")
        snap("chip", dialog)
        if reference:
            dialog._sync_chips({})
        else:
            dialog._close_builtin_chip("plan")

        for state in ("running", "paused", "idle"):
            if reference:
                dialog._sync_controls(dict(dialog._snapshot, state=state, running=state == "running"))
            else:
                dialog.controller.state = state
                dialog.refresh_all()
            if state != "idle":
                snap(state, dialog)
        dialog._set_tools_visible(True)
        snap("empty_tools", dialog)
        dialog._set_tools_visible(False)
        for mode, level in (("analysis", "ask"), ("authoring", "always"), ("analysis", "auto")):
            if reference:
                dialog._apply_snapshot(dict(dialog._snapshot, work_mode=mode, policy=level))
            else:
                dialog.set_mode(mode)
                dialog.mode.setCurrentIndex(dialog.mode.findData(level))
                dialog.refresh_all()
            if level == "ask":
                snap("ask", dialog)
            if mode == "authoring":
                snap("author", dialog)
                projects = [
                    {"project_id": "demo.peak", "name": "峰位提取", "version": "1.2.0",
                     "modified": 1711111111.0, "complete": True, "installed_version": "1.0.0"},
                    {"project_id": "demo.curve", "name": "曲线比较", "version": "0.1.0",
                     "modified": 1700000000.0, "complete": False},
                ]
                if reference:
                    with patch.object(dialog.controller, "recent_projects", return_value=projects):
                        dialog._sync_recent_panel()
                        snap("recent", dialog)
                        dialog._apply_snapshot(dict(dialog._snapshot, project=projects[0]))
                        snap("bound", dialog)
                        dialog._apply_snapshot(dict(dialog._snapshot, project=None))
                else:
                    with patch.object(case.ar.projects, "list_projects", return_value={"projects": projects}):
                        dialog._sync_projects(force=True)
                        snap("recent", dialog)
                        dialog.controller.session.project_id = projects[0]["project_id"]
                        dialog._sync_projects()
                        snap("bound", dialog)
                        dialog.controller.session.project_id = ""
                        dialog._sync_projects()

        session = dialog.current if reference else dialog.controller.session
        session.entries.extend([
            dict(kind="user", text="对比两个能带的能量分布曲线，标出峰值。"),
            dict(kind="reasoning", text="正在查看数据源与当前选区。"),
            dict(kind="tool", name="get_workspace", summary="已读取当前工作区", args={"axis": "kx"},
                 result={"ok": True}, origin="agent", time=1234.0, call_id="t01"),
            dict(kind="assistant", text="**分析结果**\n\n这里是两条曲线的峰值。\n\n- 第一条 **0.5 eV**\n- 第二条 **1.0 eV**"),
        ])
        if reference:
            dialog._render_current()
        else:
            dialog.refresh_all()
        snap("chat", dialog)
        dialog._set_tools_visible(True)
        snap("tools", dialog)
        reveal = dialog._reveal_tool if reference else dialog._reveal_tool_entry
        reveal(session.entries[2])
        snap("detail", dialog)
        dialog._set_tools_visible(False)
        for _ in range(3):
            app.processEvents()
        dialog.resize(820, 640)
        snap("narrow", dialog)
        history = [
            SimpleNamespace(id=str(i + 2) * 32, title=name, tokens=1000, updated=1711111111.0 - i,
                            entries=[], task={"state": "paused"} if not i else None)
            for i, name in enumerate(("提取切片强度", "费米面分析", "切片工具开发"))
        ]
        if reference:
            dialog._all = history
            dialog._render_sessions()
            snap("history", dialog)
            dialog.search.setText("切片")
            snap("search", dialog)
        else:
            items = list(case.ar.list_sessions_summary())
            items.extend(dict(session_id=s.id, title=s.title, updated=s.updated,
                              tokens=s.tokens, has_task=bool(s.task)) for s in history)
            with patch.object(case.ar, "list_sessions_summary", return_value=items):
                dialog.refresh_sessions()
                snap("history", dialog)
                dialog.search.setText("切片")
                snap("search", dialog)

        # 工具目录写进压缩包并影响预览中的文件大小。两次均用基准版的完整工具目录。
        catalog = output.parent.parent / "catalog.json"
        if reference:
            catalog.write_text(json.dumps(export._tools(), ensure_ascii=False), encoding="utf-8")
        tools = json.loads(catalog.read_text(encoding="utf-8"))
        from copy import deepcopy
        frozen = deepcopy(session)
        frozen.id = "1" * 32
        frozen.created = frozen.updated = 1711111111.0
        for index, entry in enumerate(frozen.entries):
            entry["time"] = frozen.created + index
        with patch("time.time", return_value=frozen.updated), patch.object(export, "_tools", return_value=tools):
            preview = ExportDialog(frozen, parent=dialog)
            preview.setAttribute(QtCore.Qt.WA_DontShowOnScreen)
            preview.show()
            snap("export", preview)
            dispose(preview)
        for payload in payloads:
            window = QtWidgets.QDialog()
            window.setAttribute(QtCore.Qt.WA_DontShowOnScreen)
            column = QtWidgets.QVBoxLayout(window)
            column.addWidget(make_card(payload, lambda *_: None))
            column.addStretch()
            window.resize(680, 650)
            window.show()
            snap(payload["kind"], window)
            dispose(window)
        dispose(dialog)
        if reference:
            dispose(host)
            patch.stopall()
        else:
            case.tearDown()
    (output / "scenes.json").write_text(json.dumps(scenes), encoding="utf-8")


def compare():
    import numpy as np
    from PIL import Image

    root = Path(__file__).resolve().parents[2]
    output = root / ".local" / "outputs" / "agent-dialog-v128"
    output.mkdir(exist_ok=True, parents=True)
    report = {}
    with tempfile.TemporaryDirectory(dir=output) as old:
        data = subprocess.check_output(["git", "archive", "--format=zip", "v1.28.0",
                                        "bandscope", "assets", "tests"], cwd=root)
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            archive.extractall(old)
        for palette in ("light", "dark"):
            folders = []
            for tag, cwd in (("v1.28.0", old), ("current", root)):
                dest = output / tag / palette
                folders.append(dest)
                # 两版同名模块在不同进程和各自的仓库根运行，不修改 sys.path。
                env = dict(os.environ, QT_QPA_PLATFORM="windows" if os.name == "nt" else "offscreen",
                           PYTHONUTF8="1")
                subprocess.run([sys.executable, "-B", "-", str(dest), tag, palette], cwd=cwd,
                               input=Path(__file__).read_bytes(), env=env, check=True)
            scenes = [json.loads((folder / "scenes.json").read_text(encoding="utf-8")) for folder in folders]
            if scenes[0] != scenes[1]:
                raise RuntimeError("两版场景不一致")
            for name in sorted(scenes[0]):
                with Image.open(folders[0] / name) as baseline, Image.open(folders[1] / name) as current:
                    a, b = np.asarray(baseline.convert("RGB")), np.asarray(current.convert("RGB"))
                    changed = int(np.any(a != b, axis=-1).sum()) if a.shape == b.shape else -1
                    report[f"{palette}/{name}"] = changed
    (output / "results.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"{len(report)} 组对照，差异像素见 {output / 'results.json'}")
    if len(report) != 60 or any(report.values()):
        raise SystemExit(1)


if __name__ == "__main__":
    if sys.argv[0] == "-":
        capture(Path(sys.argv[1]), *sys.argv[2:])
    else:
        compare()

