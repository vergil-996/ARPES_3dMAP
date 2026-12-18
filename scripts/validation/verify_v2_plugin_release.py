"""Offline 2.0 release preflight. No production signing key or network required."""
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]


def main():
    # Separate Qt runtimes so a native exit in one suite cannot hide later failures.
    for suite in (
        "tests.release.test_plugin_release",
        "tests.release.test_publish_matelab",
        "tests.plugins.test_official_plugin_selftests",
        "tests.builtin.test_updates_official_download",
        "tests.kernel.test_plugin_manager",
        "tests.kernel.test_provider_recovery",
    ):
        print(suite, flush=True)
        result = subprocess.run([sys.executable, "-m", "unittest", suite], cwd=ROOT)
        if result.returncode:
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
