"""Exercise the native Qt/VTK view grid through local tools. No model or network."""
import json
import sys
import time
import traceback
from unittest.mock import patch

from scripts.validation._common import arguments


def main():
    args = arguments("agent-views", default_data=".local/data/WSe2_step.npz")
    from bandscope.app.qt_bootstrap import configure_qt_high_dpi, configure_qt_plugin_path
    configure_qt_high_dpi()
    configure_qt_plugin_path()
    from PyQt5.QtCore import QTimer
    from PyQt5.QtWidgets import QApplication
    app = QApplication(sys.argv)
    from bandscope.app.refactored_app import My3DAnalyzer
    from bandscope.app.agent_operations import AgentSession

    with patch("bandscope.app.refactored_app.UpdateController"):
        window = My3DAnalyzer()
    window.showMaximized()
    ws = window.left_workspace

    def settle():
        start = time.monotonic()
        while time.monotonic() - start < 60:
            app.processEvents()
            time.sleep(.015)
            if (time.monotonic() - start > 1.2 and window._render_exact_ready
                    and window.current_render_context is not None):
                return
        raise TimeoutError("View did not finish rendering")

    def exercise():
        assert window.load_data(str(args.data))
        settle()
        sid = window.source_manager.active_id
        home = ws.current_page_id
        session = AgentSession(window, [sid])

        def call(tool, **params):
            if tool != "inspect_controls":
                params["request_id"] = str(len(session.history))
            result = session.call(tool, dict(source_id=sid, page_id=ws.current_page_id, **params))
            print(tool, result.get("summary"), result.get("error_code"), flush=True)
            assert result["ok"], result
            if tool != "inspect_controls":
                settle()
            return result

        copy = call("manage_view", action="new")
        assert copy["view_count"] == 2 and copy["page_id"] != home
        color = call("operate_control", control_id="colormap", value="inferno")
        assert color["value"] == "inferno"
        call("operate_control", control_id="camera", value='{"azimuth":55,"elevation":20}')
        assert call("create_result", action="slice_xz")["view_count"] == 3
        assert window.current_render_context["view"] == "2d" and ws.view_for_page(home)
        controls = call("inspect_controls")["controls"]
        assert "axis_interval" in controls
        limits = controls["selection"]["limits"]
        bounds = []
        for lo, hi in zip(limits[::2], limits[1::2]):
            bounds.extend([lo + .3 * (hi - lo), lo + .7 * (hi - lo)])
        selection = call("operate_control", control_id="selection",
                         value=json.dumps({"bounds": bounds}))
        assert selection["value"][-1]["active"]
        image = window.screen().grabWindow(int(window.winId()))
        assert image.scaledToWidth(1500).save(str(args.output_dir / "three-views.png"))
        assert call("manage_view", action="close")["view_count"] == 2
        session.revoke()

    def run():
        try:
            exercise()
        except Exception:
            traceback.print_exc()
            window.close()
            app.exit(1)
            return
        print("PASS: independent views, display, XZ slice, box, parked view", flush=True)
        window.close()

    QTimer.singleShot(100, run)
    return app.exec_()


if __name__ == "__main__":
    raise SystemExit(main())
