# 已下线（2026-12-15）：本脚本依赖旧 AgentDialog 内部结构（turn / _request / _card / _pending 等），
# 这些入口已随双模式改造移除，直接运行会失败。对应验收由 scripts/validation/verify_agent_dual_mode.py 覆盖。
# 保留仅供历史参考，不再维护。
"""Offscreen snapshots of the Agent window and its settings page. Synthetic data, no network."""
import argparse
import json
import tempfile
import time
from pathlib import Path
from unittest.mock import patch


def spin(app, done, timeout=30):
    deadline = time.monotonic() + timeout
    while not done() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    assert done()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--theme", default="dark", choices=("dark", "light"))
    parser.add_argument("--out", type=Path, default=Path(".local/outputs/agent-dialog"))
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    import tests  # isolated settings, before QApplication
    from PyQt5.QtCore import QPoint, QTimer
    from PyQt5.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    from tests.support.agent import MemoryStore, isolated_agent
    from tests.support.view_recipe import control_window, synthetic_npz
    from bandscope.agent.credentials import Provider, ProviderStore
    from bandscope.agent.deepseek import ENDPOINT, MODEL
    from bandscope.ui import theme
    from bandscope.ui.agent_common import _Approval, _Fold
    fence = chr(96) * 3
    answer = ("色带已改为 **inferno**。\n\n- 能量轴：" + chr(96) + "-1.0 ~ 1.0 eV" + chr(96)
              + "\n- 选区：2 个\n\n" + fence + "python\nprint('ok')\n" + fence)
    with tempfile.TemporaryDirectory() as tmp:
        window = control_window()
        window.hide()
        theme.set_theme(args.theme)
        try:
            path = Path(tmp) / "sample.npz"
            synthetic_npz(path)
            assert window.load_data(str(path))
            window.core.source_identity.future.result(timeout=30)
            target = dict(source_id=window.source_manager.active_id,
                          page_id=window.left_workspace.current_page_id)
            store = MemoryStore()
            config = isolated_agent(window, tmp, store=store)
            with patch("bandscope.ui.agent_dialog.list_models",
                       return_value=["deepseek-flash", "deepseek-v4-pro"]), \
                    patch("bandscope.ui.agent_settings.list_models",
                          return_value=["deepseek-flash", "deepseek-v4-pro"]):
                window.open_agent()
                panel = window.agent_dialog
                panel.resize(1180, 760)
                app.processEvents()
                print("dialog", panel.size(), "screen", app.primaryScreen().availableGeometry())
                panel.grab().save(str(args.out / "01-unconfigured.png"))

                store.save(Provider(ProviderStore.new_id(), "DeepSeek", ENDPOINT, MODEL, "snapshot-only"))
                store.save(Provider(ProviderStore.new_id(), "本机", "http://localhost:11434/v1", "qwen", ""))
                config.reload()
                spin(app, lambda: panel.model.count() == 7)
                panel.grab().save(str(args.out / "02-empty.png"))

                panel.prompt.setPlainText("把当前页的色带改成 inferno，并告诉我能量轴范围。")

                def reply(turn, on_delta=None):
                    if any(item["role"] == "tool" for item in turn.messages):
                        on_delta("reasoning_content", "已读取工作区，只有一页。先确认能量轴，再给结论。")
                        for chunk in (answer[:12], answer[12:]):
                            on_delta("content", chunk)
                        return {"choices": [{"message": {"content": answer}}]}
                    call = {"id": "1", "function": {"name": "describe_page",
                                                    "arguments": json.dumps(target)}}
                    return {"choices": [{"message": {"role": "assistant", "tool_calls": [call]}}]}

                with patch("bandscope.agent.deepseek.Turn.request", reply):
                    panel.start()
                    spin(app, lambda: panel.turn is None)
                panel._set_tools_visible(True)
                for fold in panel.tool_list.findChildren(_Fold):
                    fold.toggle.click()
                app.processEvents()
                panel.grab().save(str(args.out / "03-chat-tools.png"))

                panel.fresh.click()
                panel._set_folder(tmp)
                panel.mode.setCurrentIndex(0)
                panel.prompt.setPlainText("把结果导出为 sample.csv")
                with patch("bandscope.ui.agent_dialog._request", lambda *args: None):
                    panel.start()
                    panel.turn.pending.append(("id", "export_1d", dict(
                        target, revision="r0", request_id="out", kind="data", fmt="csv",
                        filename="sample.csv")))

                    def snap_approval():
                        panel.grab().save(str(args.out / "04-approval.png"))
                        panel.feed.findChildren(_Approval)[-1].deny.click()

                    QTimer.singleShot(150, snap_approval)
                    spin(app, lambda: panel.turn is None)

                def snap_menu():
                    menu = QApplication.activePopupWidget()
                    if menu is not None:
                        menu.grab().save(str(args.out / "05-sources.png"))
                        menu.close()

                QTimer.singleShot(150, snap_menu)
                panel._pick_sources()
                app.processEvents()
                panel.grab().save(str(args.out / "06-sessions.png"))

                def grab_popup(opener, name):
                    opener()
                    spin(app, lambda: QApplication.activePopupWidget() is not None)
                    popup = QApplication.activePopupWidget()
                    popup.grab().save(str(args.out / name))
                    popup.close()
                    app.processEvents()

                grab_popup(panel.model.showPopup, "08-model-menu.png")
                grab_popup(panel.effort.showPopup, "09-effort-menu.png")

                def snap_session_menu():
                    menu = QApplication.activePopupWidget()
                    if menu is not None:
                        menu.grab().save(str(args.out / "10-session-menu.png"))
                        menu.close()

                row = min(1, panel.sessions.count() - 1)
                QTimer.singleShot(150, snap_session_menu)
                panel._session_menu(panel.sessions.visualItemRect(panel.sessions.item(row)).center())
                app.processEvents()

                panel._open_settings()
                settings = window.settings_dialog
                settings.resize(1040, 680)
                app.processEvents()
                settings.grab().save(str(args.out / "07-settings.png"))
            print("OK:", sorted(p.name for p in args.out.glob("*.png")))
        finally:
            window.close()


if __name__ == "__main__":
    main()
