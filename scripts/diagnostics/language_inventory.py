"""Inventory candidate messages without importing Qt, plugins, or user settings.

Run from the project root. The JSON output is for review: a string containing
Chinese is not necessarily UI (examples include prompts and parser rules).
"""
from __future__ import annotations

import argparse
import ast
import json
import re
from pathlib import Path

HAN = re.compile(r"[\u3400-\u9fff]")
UI_CALLS = {
    "QPushButton", "QToolButton", "QLabel", "QCheckBox", "QRadioButton",
    "QGroupBox", "QAction", "QMenu", "QCommandLinkButton", "QTableWidgetItem",
    "setText", "setTitle", "setWindowTitle", "setToolTip", "setStatusTip",
    "setWhatsThis", "setAccessibleName", "setAccessibleDescription",
    "setPlaceholderText", "setSuffix", "setPrefix", "setTabText", "addTab",
    "addRow", "addAction", "addMenu", "addItem", "addItems", "showMessage",
    "show_toast", "show_message", "critical", "warning", "question", "information",
    "setInformativeText", "setDetailedText", "setLabelText", "setCancelButtonText",
    "setHorizontalHeaderLabels", "QTreeWidgetItem", "error", "toast_success",
    "tr", "QT_TR_NOOP",
}


def sources(root: Path):
    for scope, directory in (("common", root / "bandscope"), ("", root / "plugins")):
        for path in sorted(directory.rglob("*.py")):
            parts = path.relative_to(directory).parts
            if "tests" in parts or path.name.startswith("test_"):
                continue
            module = scope or parts[0]
            if scope and parts[0] == "builtin" and len(parts) > 2:
                module = "builtin." + parts[1]
            yield module, path


def candidates(tree):
    parents = {node: parent for parent in ast.walk(tree) for node in ast.iter_child_nodes(parent)}
    for node, parent in parents.items():
        if isinstance(node, ast.JoinedStr) and not isinstance(parent, ast.FormattedValue):
            text = "".join(item.value if isinstance(item, ast.Constant) else
                           "{v" + str(i) + "}" for i, item in enumerate(node.values))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if isinstance(parent, (ast.JoinedStr, ast.Expr)):
                continue
            text = node.value
        else:
            continue
        if not HAN.search(text):
            continue
        ancestor = parent
        tag = "review"
        while ancestor and not isinstance(ancestor, ast.stmt):
            if isinstance(ancestor, ast.Call):
                fn = getattr(ancestor.func, "attr", getattr(ancestor.func, "id", ""))
                if fn in UI_CALLS:
                    tag = "ui"
                elif fn in ("compile", "search", "fullmatch", "sub", "match", "findall"):
                    tag = "pattern"
                break
            ancestor = parents.get(ancestor)
        yield node.lineno, tag, text


def inventory(root=Path(".")):
    rows = []
    for scope, path in sources(root):
        tree = ast.parse(path.read_text(encoding="utf-8-sig"), str(path))
        for line, kind, source in candidates(tree):
            rows.append(dict(scope=scope, path=path.relative_to(root).as_posix(),
                             line=line, kind=kind, source=source))
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    options = parser.parse_args()
    rows = inventory()
    options.out.parent.mkdir(parents=True, exist_ok=True)
    options.out.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"{len(rows)} occurrences, {len({r['source'] for r in rows})} distinct candidates")


if __name__ == "__main__":
    main()
