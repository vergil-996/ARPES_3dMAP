import copy
import json
import os
import tempfile
import unittest
from pathlib import Path

import numpy as np

from bandscope.core.analyzer_core import AnalyzerCore
from bandscope.core.view_recipe import RecipeError, ViewRecipeDocument, plain, recipe_view_slots
from tests.support.view_recipe import recipe_document, synthetic_npz


class RecipeViewSlotTests(unittest.TestCase):
    def test_explicit_empty_slots_and_dense_layout_have_no_fixed_view_count(self):
        # 实际记录数决定内存用量。末尾空槽与绑定视图不必一一对应。
        views = [{"slot_index": i, "page_id": f"p{i}"} for i in range(128)]
        layout = recipe_view_slots({
            "views": list(reversed(views)),
            "extra": {"empty_view_slots": list(range(128, 256)), "focused_empty_slot": 255},
        })
        self.assertEqual(list(layout[:128]), views)
        self.assertEqual(layout[128:], (None,) * 128)
        self.assertEqual(recipe_view_slots({"views": [{"page_id": "old"}]}), ({"page_id": "old"},))

    def test_slot_validation_precedes_gap_allocation(self):
        for bad in (
            {"views": [{"page_id": "p", "slot_index": 10**50}]},
            {"views": [{"page_id": "p"}, {"page_id": "p"}]},
            {"views": [{"page_id": "p"}], "extra": {"empty_view_slots": [0]}},
            {"extra": {"empty_view_slots": [10**50]}},
            {"extra": {"empty_view_slots": [0, 0]}},
            {"extra": {"focused_empty_slot": 0}},
        ):
            with self.subTest(bad=bad), self.assertRaises(RecipeError):
                recipe_view_slots(bad)


class ViewRecipeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "实验.npz"
        synthetic_npz(self.path)
        self.core, self.doc = recipe_document(self.path)

    def test_json_roundtrip_omits_source_paths_even_for_legacy_documents(self):
        path = self.path.parent / "view.bsview.json"
        path.write_text(ViewRecipeDocument(self.doc).dumps(), encoding="utf-8")
        content = path.read_text(encoding="utf-8")
        loaded = ViewRecipeDocument.load(path).data
        self.assertNotIn("path", loaded["sources"][loaded["primary_source_id"]])
        self.assertNotIn(str(self.path), content)
        self.assertIn("原始视图", content)

    def test_wrong_schema_duplicate_ids_and_changed_params_rejected(self):
        variants = []
        d = copy.deepcopy(self.doc); d["schema_version"] = 99; variants.append(d)
        d = copy.deepcopy(self.doc); d["pages"].append(d["pages"][0]); variants.append(d)
        d = copy.deepcopy(self.doc); d["pages"][0]["params"]["clip_ranges"] = [0]*6; variants.append(d)
        d = copy.deepcopy(self.doc); d["environment"]["denoise_methods"] = ["new"]; variants.append(d)
        for variant in variants:
            with self.subTest(variant=variant.get("schema_version")), self.assertRaises(RecipeError):
                ViewRecipeDocument(variant).validate()

    def test_duplicate_json_keys_and_nonstandard_nan_rejected(self):
        path = self.path.parent / "bad.json"
        for text in ('{"format":"a","format":"b"}', '{"x":NaN}'):
            path.write_text(text, encoding="utf-8")
            with self.assertRaises(RecipeError):
                ViewRecipeDocument.load(path)
        self.assertEqual(plain(np.array([1.0, np.nan])), [1.0, None])
        with self.assertRaises(RecipeError):
            plain(float("inf"))

    def test_identity_is_bound_to_load_not_later_file_contents(self):
        identity = self.core.source_identity
        identity.future.result()
        synthetic_npz(self.path, seed=22)
        # 同尺寸重写可能与首次写入落在同一时间戳粒度内（实测 30 次里 24 次 file_stamp
        # 完全相同），这里显式推进修改时间，保证「加载后文件被改写」对 file_stamp 可见；
        # 断言本身不变。
        stamp = os.stat(self.path)
        os.utime(self.path, ns=(stamp.st_atime_ns + 1_000_000_000,
                                 stamp.st_mtime_ns + 1_000_000_000))
        with self.assertRaises(RecipeError):
            identity.descriptor(self.core.source_layout)

    def test_layout_replay_and_failed_load_preserve_existing_data(self):
        core = AnalyzerCore()
        ok, _ = core.load_npz(str(self.path), layout=self.core.source_layout)
        self.assertTrue(ok)
        np.testing.assert_array_equal(core.raw_data, self.core.raw_data)
        before = core.raw_data
        ok, _ = core.load_npz(str(self.path.parent / "missing.npz"))
        self.assertFalse(ok)
        self.assertIs(core.raw_data, before)


if __name__ == "__main__":
    unittest.main()
