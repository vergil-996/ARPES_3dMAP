"""Run a short pair of opt-in synthetic benchmarks, with a fresh host for each."""
import argparse
import gc
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
from unittest.mock import patch


def run_pair(args):
    from tests.support.environment import isolate_runtime
    isolate_runtime()
    from PyQt5.QtCore import QEvent
    from PyQt5.QtWidgets import QApplication
    from .science_checks import grade
    from .science_live import run
    from .science_parallel import live_round

    app = QApplication.instance() or QApplication([])
    app.setQuitOnLastWindowClosed(False)
    for i, branch in enumerate(args.branches):
        with tempfile.TemporaryDirectory() as folder:
            isolated = {key: str(Path(folder)/key) for key in (
                "BANDSCOPE_AGENT_HOME", "BANDSCOPE_PERSONAL_ROOT", "BANDSCOPE_PROJECT_ROOT",
                "BANDSCOPE_EXTENSION_ROOT", "BANDSCOPE_ISOLATION_VERDICT")}
            path = args.output / f"{i+1}-{branch}"
            case = SimpleNamespace(case=args.case, branch=branch, order=branch, seed=args.seed+i,
                                   output=path, reverse=bool(i), timeout=args.timeout)
            with patch.dict(os.environ, isolated):
                try:
                    if args.case == "mixed":
                        live_round(case)
                    else:
                        run(case)
                    grade(path)
                finally:
                    app.sendPostedEvents(None, QEvent.DeferredDelete)
                    app.processEvents()
                    gc.collect()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--case", choices=["02", "03", "04", "mixed"], required=True)
    parser.add_argument("--branches", nargs=2, required=True)
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument("--timeout", type=int, default=300)
    arguments = parser.parse_args()
    allowed = {"normal", "reverse", "rotate"} if arguments.case == "mixed" else {"normal", "perturb", "data", "skip"}
    if arguments.case == "04":
        allowed.add("control")
    if not set(arguments.branches) <= allowed or arguments.output.exists():
        parser.error("Use supported branches and a new output directory")
    run_pair(arguments)
