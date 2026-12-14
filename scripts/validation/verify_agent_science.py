"""Native, local-only check of WSe2 sampling. No model, network or scientific labels."""
import json
import sys
import time
import traceback
from unittest.mock import patch

import numpy as np

from scripts.validation._common import arguments


def main():
    args = arguments("agent-science", default_data=".local/data/WSe2_step.npz")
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
            if time.monotonic() - start > 1.2 and window._render_exact_ready and window.current_render_context:
                return
        raise TimeoutError("view not ready")

    def exercise():
        assert window.load_data(str(args.data))
        settle()
        sid, home = window.source_manager.active_id, ws.current_page_id
        raw = window.core.raw_data
        previews = []

        def save(png, data):
            name = data["measured"]["operation"]
            (args.output_dir / (name + ".png")).write_bytes(png)
            previews.append(name)

        session = AgentSession(window, [sid], show_preview=save,
                               confirm=lambda name, _: name == "commit_result")
        target = dict(source_id=sid, page_id=home)

        def call(name, **params):
            result = session.call(name, dict(target, **params))
            assert result["ok"], result
            return result

        page = call("describe_page")
        target["revision"] = page["revision"]
        low, high = page["frame_indices"]
        box = [74, 92, 126, 144]
        assert raw.shape[:3] == (150, 150, 200)
        peaks = call("measure", operation="peaks", layers=[95, 97, 105], boxes=[box], border=3)
        report = dict(frames=[low, high], energy=page["axes"]["E"]["label"],
                      candidates=peaks["measured"]["candidates"])
        call("preview", result_id=peaks["result_id"])
        for op, artifact in (("map", "slice_xy"), ("scan", "slice_dos")):
            params = dict(ranges={"E": [97, 97]})
            if op == "scan":
                params.update(boxes=[box])
            result = call("measure", operation=op, **params)
            rid = result["result_id"]
            call("preview", result_id=rid)
            options = dict(result_id=rid, artifact=artifact, request_id=op,
                           criterion="本地复核第 97 层固定矩形，仅用于验证数值")
            receipt = call("commit_result", **options)
            assert receipt == call("commit_result", **options)
            assert ws.current_page_id == home
            pid = receipt["result_page_id"]
            context = window._compute_render_context(ws.page_by_id(pid))
            if op == "scan":
                expected = raw[74:93, 126:145, 97, :].sum((0, 1), dtype=np.float64)
                np.testing.assert_array_equal(context["y_data"], expected)
                np.testing.assert_array_equal(context["x_data"], window.core.coords["delay"])
                report["scan"] = expected.tolist()
            else:
                expected = raw[:, :, 97, low:high+1].sum(axis=2)
                np.testing.assert_allclose(context["data"], expected, rtol=1e-6)
                assert context["slice_info"]["range"] == (97, 97)
            report[artifact] = receipt["verified"]
        revision = target.pop("revision")
        assert call("describe_page")["revision"] == revision
        session.revoke()
        (args.output_dir / "checks.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        print("PASS", report["energy"], report["frames"], report["scan"][::12], previews, flush=True)

    def run():
        code = 0
        try:
            exercise()
        except Exception:
            traceback.print_exc()
            code = 1
        finally:
            window.close()
            app.exit(code)

    QTimer.singleShot(100, run)
    return app.exec_()


if __name__ == "__main__":
    raise SystemExit(main())
