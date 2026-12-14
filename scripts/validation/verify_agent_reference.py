"""Reference task for the plugin-creation baseline: run both entry points and save the record.

Reuses the fixtures of tests/integration/test_agent_reference_task.py. Synthetic data
only: no model, no network, no user data, no credentials. Writes one JSON record that
later versions can be compared against. Add --offscreen to keep the window off the desktop.
"""
import hashlib
import json
import os
import sys
import time
import unittest
from pathlib import Path

if "--offscreen" in sys.argv:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    sys.argv.remove("--offscreen")

from scripts.validation._common import arguments


def main():
    args = arguments("agent-reference", data=False)
    from bandscope.app_metadata import APP_VERSION
    from tests.integration.test_agent_reference_task import PROMPT, Scenario
    from tests.support.agent_reference import (
        FILENAMES, FRAMES, REQUEST_IDS, SELECTIONS, SHAPE, expected_edc, file_record, run_outline,
    )

    class ReferenceRecord(Scenario):
        """One run per entry point, the independent expectation and the saved record."""

        def runTest(self):
            record = {
                "app_version": APP_VERSION,
                "generated": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "platform": sys.platform,
                "offscreen": os.environ.get("QT_QPA_PLATFORM") == "offscreen",
                "task": {
                    "prompt": PROMPT,
                    "shape": list(SHAPE),
                    "frames": list(FRAMES),
                    "selections": [list(bounds) for bounds in SELECTIONS],
                    "filenames": dict(FILENAMES),
                    "request_ids": dict(REQUEST_IDS),
                },
                "sources": {},
                "expected": [],
                "ends": {},
            }
            outlines = []
            for runner in (self.run_builtin, self.run_mcp):
                sources, out = self.scenario(runner.__name__)
                for kind, path in sources.items():
                    record["sources"][kind] = {
                        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "shape": list(SHAPE)}
                for index, bounds in enumerate(SELECTIONS):
                    energy, intensity = expected_edc(sources["A"], bounds, FRAMES)
                    record["expected"].append({
                        "selection": index + 1, "bounds": list(bounds),
                        "energy": [float(value) for value in energy],
                        "intensity": [float(value) for value in intensity]})
                w, ids, homes = self.window(sources)
                before = self.state(w, ids, homes)
                session, result_page_id = runner(w, ids, homes, out)
                # Raises unless A's result is on A, B is untouched and the files match the expectation.
                self.assert_reference(w, ids, homes, before, sources, out, result_page_id)
                run = session.runs.describe()
                after = self.state(w, ids, homes)
                record["ends"][runner.__name__] = {
                    "result_page_on_a": w.source_manager.owner_of(result_page_id) == ids["A"],
                    "focus_on_b": after["focus"] == homes["B"],
                    "active_source_b": after["active"] == ids["B"],
                    "a_pages_added": len(after["a_pages"]) - len(before["a_pages"]),
                    "b_pages": len(after["b_pages"]),
                    "b_selections": after["b_selections"],
                    "files": [file_record(out / name) for name in sorted(FILENAMES.values())],
                    "run": run,
                }
                outlines.append(run_outline(run))
            record["outlines_equal"] = outlines[0] == outlines[1]
            self.assertTrue(record["outlines_equal"])
            path = Path(args.output_dir) / f"reference-{APP_VERSION}.json"
            path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"参考任务记录已保存：{path}")

    result = unittest.TextTestRunner(verbosity=2).run(
        unittest.TestLoader().loadTestsFromTestCase(ReferenceRecord))
    sys.exit(0 if result.wasSuccessful() else 1)


if __name__ == "__main__":
    main()
