"""Language is a drawing option, never a change to the scientific snapshot."""
import tempfile
import unittest
from pathlib import Path

import numpy as np

from bandscope.core.i18n import publication_language, set_publication_language
from bandscope.core.view_recipe import ViewRecipeDocument, sidecar_path
from bandscope.exporting.curve_presentation import Figure1DPresentation
from bandscope.exporting.publication_models import OutputOptions, resolve_style
from bandscope.exporting.publication_renderers import render_snapshot
from bandscope.exporting.publication_text import provider_language, provider_language_scope
from bandscope.exporting.recipe_export import export_pair
from tests.support.publication import _make_1d_comparison_snapshot, _make_2d_snapshot
from tests.support.view_recipe import recipe_document, synthetic_npz


class FigureLanguageTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(set_publication_language, publication_language())
        set_publication_language("de")

    def test_legend_and_axis_names_are_drawn_in_both_rendering_paths(self):
        snapshot = _make_1d_comparison_snapshot()
        snapshot.payload["automatic_labels"] = ("ylabel",)
        style = resolve_style("1d", "1d_open")
        for language, reference, intensity in (
            ("en", "Reference", "Intensity"), ("zh", "基准", "强度"), ("de", "Referenz", "Intensität")
        ):
            for presentation in (None, Figure1DPresentation()):
                with self.subTest(language=language, editor=presentation is not None):
                    fig = render_snapshot(snapshot, style, {"xlabel_text": "", "title_text": "手写标题"},
                                          OutputOptions(language=language), dpi=80, presentation=presentation)
                    ax = fig.axes[0]
                    self.assertEqual(ax.get_xlabel(), "")
                    self.assertEqual(ax.get_ylabel(), intensity + " (a.u.)")
                    self.assertEqual(ax.get_legend().get_texts()[0].get_text(), reference + " - 基准曲线A")
                    self.assertIn("手写标题", [t.get_text() for t in fig.texts])
                    np.testing.assert_equal(ax.lines[0].get_ydata(), snapshot.payload["curves"][0]["y"])
                    fig.clear()
        self.assertEqual(snapshot.payload["ylabel"], "Intensity (a.u.)")
        self.assertEqual(snapshot.payload["curves"][0]["label"], "基准曲线A")

    def test_literal_text_matching_a_standard_label_is_never_rewritten(self):
        snapshot = _make_1d_comparison_snapshot()
        p = Figure1DPresentation(curves={"legacy:0": {"label": "Reference"}})
        fig = render_snapshot(snapshot, resolve_style("1d", "1d_open"),
                              {"title_text": "", "xlabel_text": "Energy (eV)"},
                              OutputOptions(language="zh"), dpi=80, presentation=p)
        self.assertEqual(fig.axes[0].get_xlabel(), "Energy (eV)")
        self.assertEqual(fig.axes[0].get_ylabel(), "Intensity (a.u.)")
        self.assertEqual(fig.axes[0].get_legend().get_texts()[0].get_text(), "Reference")
        self.assertFalse(fig.texts)
        fig.clear()

    def test_svg_and_sidecar_match_for_restored_explicit_and_legacy_language(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "fixture.npz"
            synthetic_npz(source)
            snapshot = _make_2d_snapshot()
            snapshot.payload["automatic_labels"] = ("title", "intensity_label")
            _, snapshot.view_recipe = recipe_document(source)
            for restored, choice, expected, intensity in (
                ({}, None, "de", "Intensität"), ({"language": "zh"}, None, "zh", "强度"),
                ({"language": "zh"}, "de", "de", "Intensität"), ({"overrides": {}}, None, "en", "Intensity")
            ):
                snapshot.restored_publication = restored
                target = Path(tmp) / f"{expected}.svg"
                export_pair(snapshot, resolve_style("2d", "2d_boxed"),
                            {"title_text": "自定义", "xlabel_text": ""},
                            OutputOptions(fmt="svg", dpi=100, language=choice), str(target))
                image = target.read_text(encoding="utf-8")
                self.assertIn(intensity + " (a.u.)", image)
                self.assertIn("自定义", image)
                self.assertNotIn("kx (Å⁻¹)", image)
                record = ViewRecipeDocument.load(sidecar_path(target)).data["publication"]
                self.assertEqual(record["language"], expected)
                self.assertNotIn("language", record["output"])
                self.assertEqual(record["overrides"]["xlabel_text"], "")
                self.assertEqual(publication_language(), "de")

    def test_provider_language_scope_is_temporary_even_on_error(self):
        with self.assertRaises(RuntimeError):
            with provider_language_scope("zh"):
                self.assertEqual(provider_language(), "zh")
                with provider_language_scope("en"):
                    self.assertEqual(provider_language(), "en")
                self.assertEqual(provider_language(), "zh")
                raise RuntimeError("failed render")
        self.assertEqual(provider_language(), "de")
