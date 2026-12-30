"""Exercise the full scan reader against the 3D frame rendered by a real home page."""
from pathlib import Path
import contextlib
import json
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

from scripts.validation.agent_stress.author import host
from scripts.validation.agent_stress import author_science as science
from scripts.validation.agent_stress.author_science import compare_export, sample
from scripts.validation.agent_stress.author_versions import _result_label


class OperatorRecoveryTests(unittest.TestCase):
    @staticmethod
    def interrupted():
        return dict(state="error", project="demo", session="a", calls=[], actions=[],
                    http=[dict(status=200, end=3.0)], replies=["stream_eof_without_done"],
                    request_metrics=[dict(ended=3.0, error="incomplete_response")])

    def test_no_offer_for_a_different_failure_or_terminal_stream(self):
        self.assertEqual(science.classify_stop(self.interrupted()), "http_200_stream_eof")
        for fields in (dict(timeout=True), dict(state="idle"), dict(http=[]),
                       dict(http=[dict(status=503, end=3.0)]),
                       dict(http=[dict(status=200, end=3.0, stream_end=2.9)]),
                       dict(http=[dict(status=200, end=3.0, finish_reason="length")]),
                       dict(request_metrics=[dict(error="ConnectionResetError")])):
            with self.subTest(fields=fields):
                self.assertNotEqual(science.classify_stop(dict(self.interrupted(), **fields)),
                                    "http_200_stream_eof")

    def test_manual_decision_applies_once_and_only_to_the_stopped_session(self):
        from bandscope.contracts.agent import AuthorizationClass

        for scenario in ("continue", "decline", "different_session", "pending", "declined", "delivered",
                         "read", "unknown", "changed", "draft"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as directory:
                out = Path(directory)
                ctrl = SimpleNamespace(state="error", paused=False, _closed=False, cards={},
                                       session=SimpleNamespace(id="a", project_id="demo"))
                sent = []
                tool = SimpleNamespace(tool_id="draft:read" if scenario == "draft" else "builtin.scan:read",
                                       op_class=AuthorizationClass.SENSITIVE if scenario == "changed"
                                       else AuthorizationClass.READ)

                def simulate_turn(env, record, prompt, **kwargs):
                    sent.append(prompt)
                    record.update(self.interrupted())
                    if scenario == "declined":
                        record["actions"].append(dict(action=["decline"], ok=True))
                    elif scenario == "delivered":
                        record["calls"].append(dict(name="commit_result", ok=True))
                    elif scenario in ("read", "unknown", "changed", "draft"):
                        target = "builtin.other:missing" if scenario == "unknown" else tool.tool_id
                        record["calls"].append(dict(name="run_plugin_action", ok=True, target=dict(tool_id=target)))

                def decide():
                    if scenario == "pending":
                        ctrl.cards["wait"] = dict(kind="permission", status="open")
                    message = "继续" if scenario != "decline" else ""
                    session = "other" if scenario == "different_session" else "a"
                    (out / "recovery" / "choice.json").write_text(
                        json.dumps(dict(stage="make0", session=session, message=message)), encoding="utf8")

                h = SimpleNamespace(dlg=SimpleNamespace(controller=ctrl, selected_sources=lambda: ["one"]),
                                    kernel=SimpleNamespace(extensions=SimpleNamespace(contributions=lambda _: [tool])),
                                    projects=None, app=SimpleNamespace(processEvents=decide), eof_wait=2)
                record = {}
                with (patch.object(science, "turn", simulate_turn), patch.object(science, "snapshot", return_value={}),
                      patch.object(science, "http_intervals", return_value=contextlib.nullcontext()),
                      patch.object(science, "observations", return_value=contextlib.nullcontext())):
                    science.phase(h, out, "make0", record, "test", handler=None)
                accepted = scenario in ("continue", "read")
                self.assertEqual(sent, ["test", "继续"] if accepted else ["test"])
                self.assertEqual((out / "make0-interrupted.json").exists(), accepted)
                self.assertEqual(bool(record.get("operator_followup")), accepted)


class ScanReadTests(unittest.TestCase):
    def test_trial_observer_picks_result_instead_of_the_explanatory_label(self):
        from PyQt5.QtCore import QEvent, Qt
        from PyQt5.QtTest import QTest
        from PyQt5.QtWidgets import QApplication, QLabel, QPushButton, QVBoxLayout, QWidget

        app = QApplication.instance() or QApplication([])
        panel = QWidget()
        self.addCleanup(app.sendPostedEvents, None, QEvent.DeferredDelete)
        self.addCleanup(panel.deleteLater)
        self.addCleanup(panel.close)
        layout = QVBoxLayout(panel)
        rule = QLabel("At least three")
        result = QLabel("")
        layout.addWidget(rule)
        for caption in ("First", "Second"):
            button = QPushButton(caption)
            button.clicked.connect(lambda: result.setText("1"))
            layout.addWidget(button)
        layout.addWidget(result)
        panel.show()
        app.processEvents()
        labels = panel.findChildren(QLabel)
        self.assertIs(_result_label(labels), result)
        result.setObjectName("trial:result")
        for button in panel.findChildren(QPushButton):
            output = _result_label(labels)
            output.clear()
            QTest.mouseClick(button, Qt.LeftButton)
            self.assertEqual(output.text(), "1")
            self.assertEqual(rule.text(), "At least three")
        rule.setObjectName("trial:output")
        self.assertIsNone(_result_label(labels))

    def test_wide_table_checks_actual_energy_columns_and_blanks_in_order(self):
        row = dict(time=[-20., 40.], expected=[[0., 10.], [None, 0.]])
        rows = [["Frame", "Delay (fs)", "A [meV]", "A total", "B [meV]", "B total"],
                ["1", "-20", "0", "99", "", "0"],
                ["2", "40", "10", "42", "0", "10"]]
        self.assertEqual(compare_export(rows, row)[0]["energy_indices"], [2, 4])
        for i, j, wrong in ((1, 4, "0"), (2, 2, "-10"), (0, 2, "A [eV]"), (0, 5, "B meV")):
            altered = [list(values) for values in rows]
            altered[i][j] = wrong
            self.assertFalse(compare_export(altered, row))

    def test_energy_units_and_index_origin_are_consistent_in_raw_and_displayed_views(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        h = self.enterContext(host(root, live=False, show_window=True))
        data = h.kernel.services.lookup("core.data")
        ws = h.kernel.services.lookup("core.workspace")
        canvas = h.kernel.services.lookup("core.canvas")
        cube = np.arange(7*6*5, dtype=float).reshape(7, 6, 5)
        for idx, (extras, source, title) in enumerate((
            ({"E": np.arange(5), "E_unit": ["meV"]}, "file", "E (meV)"),
            ({"E": np.arange(5)}, "file", "E"),
            ({}, "index", "E (index)"),
        )):
            path = root / f"axis-{idx}.npz"
            np.savez(path, sample=cube, kx=np.arange(7), ky=np.arange(6), axis_mapping_version=1,
                     axis_order=["X", "Y", "E"], **extras)
            loaded = data.load_source(str(path), auto_open=False)
            self.assertTrue(loaded.ok, loaded)
            page = ws.create_page("builtin:home", source_id=loaded.source_id, open_view=True, activate=True)
            self.assertTrue(page.ok)
            h.app.processEvents()
            for scope in ("source_raw", "page_raw", "displayed_current"):
                snap = data.capture_view_data(page_id=page.page_id, scope=scope)
                self.assertEqual(snap.metadata["coord_sources"]["E"], source)
            self.assertEqual(canvas.three_d_axis_titles(page_id=page.page_id)["E"], title)

    def test_public_selftest_workspace_load_and_selection(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        h = self.enterContext(host(root, live=False))
        path = root / "synthetic.npz"
        shape = (8, 4, 5, 3)
        np.savez(path, sample=np.arange(np.prod(shape), dtype=float).reshape(shape),
                 kx=np.arange(8), ky=np.arange(4), E=np.arange(5), time=np.arange(3),
                 axis_mapping_version=1, axis_order=["X", "Y", "E", "T"],
                 kx_unit=["Å⁻¹"], ky_unit=["Å⁻¹"], E_unit=["eV"], time_unit=["fs"])
        shell = h.kernel.services.lookup("core.shell")
        workspace = h.kernel.services.lookup("core.workspace")
        crop = h.kernel.services.lookup("builtin.crop_selection.service")
        loaded = shell.execute_command("builtin.data.load_source", path=str(path), auto_open=False)
        self.assertTrue(loaded.ok and loaded.result.ok)
        page = workspace.create_page("builtin:home", source_id=loaded.result.source_id, open_view=True, activate=True)
        self.assertTrue(page.ok)
        before = crop.get_selection_snapshot(page_id=page.page_id)
        result = crop.commit_selection_update(page_id=page.page_id, expected_revision=before["revision"],
                                              op="add", bounds=[0, 2, 0, 2, 0, 3])
        self.assertTrue(result["ok"])
        self.assertGreater(result["snapshot"]["revision"], before["revision"])

    def test_real_home_full_scan_is_authorized_scoped_and_revision_checked(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        h = self.enterContext(host(root, live=False))
        row = sample(h, root, 9)
        source = h.kernel.services.lookup("core.data").capture_view_data(
            page_id=row["page"], scope="source_raw", include_source_transforms=False)
        self.assertIs(source.is_full_frame_sequence, True)
        self.assertEqual(tuple(source.metadata["axes_roles"]), ("X", "Y", "E", "T"))
        self.assertEqual(tuple(source.metadata["array_axis_order"]), (0, 1, 2, 3))
        session = h.dlg.controller.session
        request = dict(name="cube", kind="volume4d", page_id=row["page"], source_id=row["source"],
                       frames=[4, 0], ranges={"X": [0, 1]})
        resolve = h.agent._resolve_oneshot_input
        # Dynamic plugin loading gives Rejected a per-instance class identity.
        with self.assertRaisesRegex(Exception, "^not_authorized$"):
            resolve(request, session)
        h.dlg._source_menu().actions()[0].trigger()
        self.assertEqual(h.dlg.selected_sources(), [row["source"]])
        with self.assertRaisesRegex(Exception, "^(not_authorized|stale_target)$"):
            resolve(dict(request, source_id="other"), session)
        with self.assertRaisesRegex(Exception, "^stale_target$"):
            resolve(dict(request, revision="stale"), session)
        current = resolve(request, session)
        self.assertEqual(current["data"].shape, (2, 2, 3, 2))
        np.testing.assert_array_equal(current["data"][0, 0, :, 1], [8., 12., 12.])
        np.testing.assert_array_equal(current["axes"][-1]["values"], [110., -70.])
        np.testing.assert_array_equal(current["axes"][2]["values"], [20., 0., -10.])
        self.assertEqual(resolve(dict(name="frame", kind="volume3d", page_id=row["page"]),
                                 session)["data"].ndim, 3)
        workspace = h.kernel.services.lookup("core.workspace")
        rotated = workspace.create_page("builtin:home", source_id=row["source"], params={"rotation_deg": 15.},
                                        open_view=True, activate=False)
        self.assertTrue(rotated.ok)
        with self.assertRaisesRegex(Exception, "^input_unavailable$") as rejected:
            resolve(dict(request, page_id=rotated.page_id), session)
        self.assertEqual(rejected.exception.details["reason"], "requires_full_scan_page")
