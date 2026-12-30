"""Keep translated source messages and plugin catalogues complete in CI."""
from __future__ import annotations

import json
from pathlib import Path
import re
from string import Formatter
import unittest

from scripts.diagnostics.language_inventory import inventory

ROOT = Path(__file__).resolve().parents[2]


def _unique(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("Duplicate key in translation catalogue")
    return values


def _fields(message):
    params = [(name, spec, conversion or "") for _, name, spec, conversion
              in Formatter().parse(message) if name is not None]
    return sorted(params), sorted(re.findall(r"%[\d.]*[dsfr]", message))


def _presentation(message):
    tags = re.findall(r"</?(?:b|i|a|tt|em|span|div|br|p|font|strong|code|pre|ul|li|html|body)\b[^>]*>",
                      message, re.I)
    keys = message.replace("Strg+", "Ctrl+").replace("Umschalt+", "Shift+")
    keys = re.sub(r"\bShift[ +-](?:单击|Klick\b|click\b)", "Shift+Click", keys, flags=re.I)
    shortcuts = re.findall(r"\b(?:(?:Ctrl|Alt|Shift)\+)+(?:[A-Z0-9]+|[+-])(?![a-zA-Z0-9])", keys, re.I)
    accelerators = re.findall(r"(?<!&)&(?=[A-Za-z](?![a-z]+;))", message)
    return message.count("\n"), tags, sorted(shortcuts), len(accelerators)


def _catalogs():
    yield "common", ROOT / "assets/ui/i18n"
    builtin = ROOT / "bandscope/builtin"
    manifest = json.loads((builtin / "product_manifest.json").read_text(encoding="utf-8"))
    for item in manifest["bundled_plugins"]:
        yield item["id"], builtin / item["id"].split(".", 1)[1] / "i18n"
    for item in (ROOT / "plugins").glob("*/plugin.json"):
        yield item.parent.name, item.parent / "i18n"


class LanguageResourceTests(unittest.TestCase):
    def test_sources_formats_and_fallbacks(self):
        for scope, folder in _catalogs():
            tables = {}
            for code in ("zh", "en", "de"):
                table = json.loads((folder / (code + ".json")).read_text(encoding="utf-8"),
                                   object_pairs_hook=_unique)
                self.assertIsInstance(table, dict, scope)
                self.assertTrue(table, scope)
                expected = tables.setdefault("zh", table)
                self.assertEqual(expected.keys() ^ table.keys(), set(), (scope, code))
                tables[code] = table
            for key, source in tables["zh"].items():
                self.assertTrue(source.strip(), (scope, key))
                for code in ("en", "de"):
                    value = tables[code][key]
                    self.assertTrue(value.strip(), (scope, key, code))
                    self.assertIsNone(re.search(r"[\u3400-\u9fff]", value), (scope, key, code))
                    self.assertEqual(_fields(source), _fields(value), (scope, key, code))
                    self.assertEqual(_presentation(source), _presentation(value), (scope, key, code))

    def test_new_ui_literals_have_offline_translations(self):
        messages = {}
        for scope, folder in _catalogs():
            messages[scope] = set(json.loads((folder / "zh.json").read_text(encoding="utf-8")).values())
        # A constant-bound range in this tooltip is rendered at construction.
        # Its plugin selftest also verifies the emitted text.
        missing = []
        for item in inventory(ROOT):
            if item["kind"] != "ui":
                continue
            scope, source = item["scope"], item["source"]
            if scope == "flat_band_opacity" and source.startswith("该条在中心处额外增加的不透明度倍率"):
                source = source.replace("{v1}", "0").replace("{v3}", "5")
            if source not in messages.get(scope, ()) and source not in messages["common"]:
                missing.append(f"{item['path']}:{item['line']} {source[:64]}")
        self.assertEqual(missing, [], "\n".join(missing[:20]))

    def test_invalid_duplicate_and_parameter_examples(self):
        with self.assertRaises(ValueError):
            json.loads('{"x":"One", "x":"Two"}', object_pairs_hook=_unique)
        self.assertNotEqual(_fields("File {name}"), _fields("Datei"))
        self.assertNotEqual(_fields("E = {value:.3f}"), _fields("E = {value:.2f}"))
        self.assertEqual(_presentation("撤销 (Ctrl+Z)"), _presentation("Rückgängig (Strg+Z)"))
        self.assertNotEqual(_presentation("打开 (Ctrl+O)"), _presentation("Open (Ctrl+S)"))
        self.assertNotEqual(_presentation("<b>A</b>\nB"), _presentation("<b>A</b> B"))
        self.assertNotEqual(_presentation("<b>A</b>"), _presentation("<b>A"))
