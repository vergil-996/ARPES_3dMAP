"""Offline replay of the synthetic scan in the native 3D canvas, without a model or API key."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import tempfile
import time

from .author import host
from .author_science import capture_native_frames, sample


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.mkdir(parents=True)
    with tempfile.TemporaryDirectory() as folder, host(Path(folder), live=False, show_window=True) as h:
        assert h.app.platformName() == "windows"
        canvas = h.kernel.services.lookup("core.canvas")
        row = sample(h, Path(folder), seed=41)
        for action, title in (("display", "E (meV)"), ("clear", ""), ("reset", "E (meV)")):
            if action == "clear":
                canvas.apply_three_d_axis_title_texts({"E": ""}, page_id=row["page"])
            if action == "reset":
                canvas.reset_three_d_axis_title_texts(page_id=row["page"])
            for _ in range(70):
                h.app.processEvents()
                time.sleep(.02)
            capture_native_frames(h, args.out, action)
            actual = canvas.three_d_axis_titles(page_id=row["page"])
            frames = json.loads((args.out / f"{action}.json").read_text(encoding="utf8"))
            row[action] = dict(titles=actual, frames=frames)
            (args.out / "check.json").write_text(json.dumps(row, ensure_ascii=False, indent=2), encoding="utf8")
            print(action, actual, flush=True)
            assert actual["E"] == title
            assert len(frames) == 1 and frames[0].get("rendered") and frames[0]["std"] > 1


if __name__ == "__main__":
    main()
