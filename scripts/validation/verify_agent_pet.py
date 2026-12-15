# 已下线（2026-12-15）：本脚本依赖旧 AgentDialog 内部结构（turn / _request / _card / _pending 等），
# 这些入口已随双模式改造移除，直接运行会失败。对应验收由 scripts/validation/verify_agent_dual_mode.py 覆盖。
# 保留仅供历史参考，不再维护。
"""Offscreen snapshots of the Agent pet in its four states and of the top-bar state mark.

Synthetic data, no network. Each snapshot is written twice: the raw widget grab and a
4x enlargement on the theme's window colour, because the pet is only 68 px wide.
"""
import argparse
import tempfile
from pathlib import Path
from unittest.mock import patch

SCALE = 4


def snapshot(widget, path, background):
    from PyQt5.QtGui import QColor, QPainter, QPixmap
    pixmap = widget.grab()
    pixmap.save(str(path.with_name(path.stem + "-raw.png")))
    canvas = QPixmap(pixmap.size() * SCALE)
    canvas.fill(QColor(background))
    painter = QPainter(canvas)
    painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
    painter.drawPixmap(canvas.rect(), pixmap)
    painter.end()
    canvas.save(str(path))
    return pixmap.size()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--theme", default=None, choices=("dark", "light"),
                        help="only one theme; default renders both")
    parser.add_argument("--out", type=Path, default=Path(".local/outputs/agent-pet"))
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    import tests  # isolated settings, before QApplication
    from PyQt5.QtCore import Qt
    from PyQt5.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    from tests.support.agent import MemoryStore, isolated_agent
    from tests.support.view_recipe import control_window
    from bandscope.agent.credentials import Provider, ProviderStore
    from bandscope.agent.deepseek import ENDPOINT, MODEL
    from bandscope.ui import theme
    from bandscope.ui.agent_pet import IDLE, UNREAD, WAITING, WORKING, AgentStateMark

    window = control_window()
    window.setAttribute(Qt.WA_DontShowOnScreen)
    window.resize(1280, 800)
    window.show()
    with tempfile.TemporaryDirectory() as tmp:
        store = MemoryStore()
        store.save(Provider(ProviderStore.new_id(), "DeepSeek", ENDPOINT, MODEL, "snapshot-only"))
        isolated_agent(window, tmp, store=store)
        with patch("bandscope.ui.agent_dialog.list_models", return_value=[MODEL]):
            window.open_agent()
            dialog = window.agent_dialog
            pet = dialog.pet
            pet._app_active = lambda: True  # 离屏环境里应用拿不到激活状态
            dialog.current.context_tokens = 420_000  # 外环显示 42%
            dialog.collapse()
            app.processEvents()
            assert dialog.surface == "pet" and pet.isVisible(), "最小化后应折叠成浮标"
            assert (pet.width(), pet.height()) == (68, 76), pet.size()

            def state(name, state_name):
                dialog._card = dialog._pending = None
                dialog._confirming = False
                dialog._awaiting_name = ""
                dialog._unread = False
                dialog._mcp_seen = 0.0
                dialog.turn = dialog.replies = None
                if state_name == WORKING:
                    dialog.turn = object()
                    pet._phase = 0.0
                elif state_name == WAITING:
                    dialog._card = dialog._pending = object()
                    dialog._awaiting_name = "export_1d"
                    pet._phase = 0.0
                elif state_name == UNREAD:
                    dialog._unread, dialog._unread_text = True, "回复已完成，点开查看"
                dialog._sync_usage()
                # 放大过渡走完再拍；呼吸相位归零，灯取最亮的一刻。
                while pet._pending_motion():
                    pet._tick()
                pet._phase = 0.0
                assert dialog.activity()[0] == state_name, dialog.activity()
                assert pet._state == state_name, pet._state
                return name

            for name in (("dark", "light") if args.theme is None else (args.theme,)):
                theme.set_theme(name)
                app.processEvents()
                for state_name in (IDLE, WORKING, WAITING, UNREAD):
                    label = state(f"{name}-{state_name}", state_name)
                    size = snapshot(pet, args.out / f"{label}.png", theme.BG_0)
                    print(f"{label}: {size.width()}x{size.height()} · {pet.toolTip()}")

                # 悬停与按下两个瞬间：升降走完后的静止画面。
                state(f"{name}-hover", IDLE)
                for label, elev in ((f"{name}-hover", 1.0), (f"{name}-press", -0.5)):
                    pet._elev = pet._elev_target = elev
                    pet._update_mask()
                    snapshot(pet, args.out / f"{label}.png", theme.BG_0)
                    print(f"{label}: elev={elev} · lift={pet._lift():.1f}px")
                pet._elev = pet._elev_target = 0.0
                pet._update_mask()

                # 顶部栏标记只在浮标被隐藏且状态非空闲时出现。
                state("mark", WORKING)
                dialog.hide_pet()
                assert not pet.isVisible(), "隐藏浮标后不应再显示"
                mark = window.btn_agent.findChild(AgentStateMark)
                assert mark.isVisible(), "浮标隐藏且工作中时顶部栏标记应显示"
                size = snapshot(window.btn_agent, args.out / f"{name}-mark.png", theme.BG_0)
                print(f"{name}-mark: {size.width()}x{size.height()} · {mark._state}")
                dialog._surface = "pet"
                dialog._emit_activity()

            dialog._card = dialog._pending = None
            dialog._awaiting_name = ""
            dialog.turn = dialog.replies = None
            dialog._unread = False
            dialog.reject()
    window.close()
    print("agent pet snapshots written to", args.out)


if __name__ == "__main__":
    main()
