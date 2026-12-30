"""Fail a release build when its Git tag and application version differ."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from bandscope.app_metadata import APP_VERSION
from bandscope.builtin.updates import trust as client_trust
from bandscope.contracts import CONTRACTS_VERSION
from bandscope.kernel import trust
from bandscope.kernel.compat import KERNEL_APP_VERSION


def main(tag_name: str) -> int:
    match = re.fullmatch(r"v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)", tag_name.strip())
    if match is None:
        print(f"Release tag must have the form vX.Y.Z; received {tag_name!r}.", file=sys.stderr)
        return 2
    tag_version = ".".join(match.groups())
    if tag_version != APP_VERSION:
        print(
            f"Tag {tag_name} does not match app_metadata.APP_VERSION={APP_VERSION}.",
            file=sys.stderr,
        )
        return 3
    builtin = PROJECT_ROOT / "bandscope/builtin"
    product = json.loads((builtin / "product_manifest.json").read_text(encoding="utf-8"))
    iss = (PROJECT_ROOT / "packaging/windows/BandScope.iss").read_text(encoding="utf-8")
    expected = sorted((item["directory"], item["id"]) for item in product["bundled_plugins"])
    actual = sorted(
        (p.parent.name, json.loads(p.read_text(encoding="utf-8"))["id"])
        for p in builtin.glob("*/plugin.json")
    )
    checks = {
        "TRUSTED_PLUGIN_KEYS": (
            bool(trust.TRUSTED_PLUGIN_KEYS)
            and trust.TRUSTED_PLUGIN_KEYS == client_trust.TRUSTED_PLUGIN_KEYS
        ),
        "KERNEL_APP_VERSION": KERNEL_APP_VERSION == APP_VERSION,
        "target_app_version": product["target_app_version"] == APP_VERSION,
        "contracts_version": product["contracts_version"] == CONTRACTS_VERSION,
        "bundled_plugins": expected == actual,
        "AppVersion": f'#define AppVersion "{APP_VERSION}"' in iss,
    }
    for filename, marker in (
        ("README.md", f"Source version **v{APP_VERSION}**"),
        ("README.zh-CN.md", f"当前源码版本为 **v{APP_VERSION}**"),
    ):
        path = PROJECT_ROOT / filename
        checks[filename] = path.is_file() and marker in path.read_text(encoding="utf-8")
    failed = [key for key, ok in checks.items() if not ok]
    if failed:
        print("发布信息不一致：" + ", ".join(failed), file=sys.stderr)
        return 4
    print(f"Validated BandScope release v{APP_VERSION}.")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python scripts/release/check_release_version.py vX.Y.Z")
    raise SystemExit(main(sys.argv[1]))
