import json
import tempfile
import unittest
from pathlib import Path

import numpy as np

from bandscope.agent.tools import Rejected
from bandscope.agent.worker_output import FieldSpec, ResultSpec, read_result


class WorkerOutput(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    def spec(self, **overrides):
        fields = (
            FieldSpec("E", (3,), dtype="float64", unit="eV", coordinate=True),
            FieldSpec("I", (3,), dtype="float64", unit="counts"),
        )
        return ResultSpec(fields=fields, **overrides)

    def units(self, **values):
        return np.array(json.dumps({"units": values}))

    def write(self, **members):
        if "__meta__" not in members:
            members["__meta__"] = self.units(E="eV", I="counts")
        path = self.root / "result.npz"
        np.savez(path, **members)
        return path

    def rejected(self, path, spec=None, code=None):
        with self.assertRaises(Rejected) as caught:
            read_result(path, spec or self.spec())
        error = caught.exception
        if code is not None:
            self.assertEqual(error.code, code)
        self.assertEqual(str(error), error.code)
        # An error must be safe to hand to a client: no path, no worker text.
        self.assertNotIn(str(self.root), json.dumps(error.receipt(), ensure_ascii=False))
        json.dumps(error.receipt(), ensure_ascii=False)
        return error

    def test_a_declared_result_returns_a_json_summary(self):
        path = self.write(E=np.array([-1.0, 0.0, 1.0]), I=np.array([2.0, 3.0, 4.0]))
        summary = read_result(path, self.spec())
        self.assertEqual(json.loads(json.dumps(summary))["bytes"], path.stat().st_size)
        self.assertEqual(summary["fields"]["I"],
                         {"shape": [3], "dtype": "float64", "unit": "counts", "finite": 3, "total": 3})
        self.assertEqual(summary["fields"]["E"]["coordinate"],
                         {"order": "increasing", "minimum": -1.0, "maximum": 1.0})

    def test_a_descending_axis_is_accepted_and_reported(self):
        path = self.write(E=np.array([1.0, 0.0, -1.0]), I=np.array([2.0, 3.0, 4.0]))
        summary = read_result(path, self.spec())
        self.assertEqual(summary["fields"]["E"]["coordinate"]["order"], "decreasing")

    def test_an_axis_of_any_length_is_accepted_when_declared(self):
        spec = ResultSpec(fields=(FieldSpec("x", (None,), dtype="float64", coordinate=True),
                                  FieldSpec("y", (None,), dtype="float64", allow_nan=True)))
        path = self.root / "any.npz"
        np.savez(path, x=np.array([0.0, 1.0, 2.0, 3.0]), y=np.array([1.0, np.nan, 3.0, 4.0]))
        summary = read_result(path, spec)
        self.assertEqual((summary["fields"]["y"]["shape"], summary["fields"]["y"]["finite"]), ([4], 3))
        self.assertEqual(summary["fields"]["x"]["coordinate"]["order"], "increasing")
        np.savez(path, x=np.array([[0.0, 1.0]]), y=np.array([[1.0, 2.0]]))
        self.rejected(path, spec, code="worker_output_bad_shape")
        with self.assertRaises(ValueError):
            FieldSpec("x", ("3",))

    def test_a_missing_result_file_is_rejected(self):
        self.rejected(self.root / "absent.npz", code="worker_output_missing")

    def test_a_file_over_the_size_limit_is_rejected(self):
        path = self.write(E=np.array([0.0, 1.0, 2.0]), I=np.array([0.0, 0.0, 0.0]))
        self.rejected(path, self.spec(max_bytes=16), code="worker_output_too_large")

    def test_an_expanded_archive_over_the_limit_is_rejected(self):
        path = self.root / "result.npz"
        np.savez_compressed(path, E=np.array([0.0, 1.0, 2.0]), I=np.zeros(200000),
                            __meta__=self.units(E="eV", I="counts"))
        self.assertLess(path.stat().st_size, 100000)
        self.rejected(path, self.spec(max_bytes=100000), code="worker_output_too_large")

    def test_random_bytes_are_not_a_result(self):
        path = self.root / "result.npz"
        path.write_bytes(b"not an archive")
        self.rejected(path, code="worker_output_unreadable")

    def test_a_plain_npy_is_not_a_result(self):
        path = self.root / "result.npy"
        np.save(path, np.zeros(3))
        self.rejected(path, code="worker_output_unreadable")

    def test_a_pickled_object_payload_is_rejected_before_it_is_loaded(self):
        path = self.write(E=np.array([0.0, 1.0, 2.0]), I=np.array([{"k": 1}], dtype=object))
        self.rejected(path, code="worker_output_executable_payload")

    def test_a_structured_dtype_is_rejected(self):
        path = self.write(E=np.array([0.0, 1.0, 2.0]), I=np.zeros(3, dtype=[("x", "f8")]))
        self.rejected(path, code="worker_output_bad_dtype")

    def test_a_string_dtype_is_rejected(self):
        path = self.write(E=np.array([0.0, 1.0, 2.0]), I=np.array(["a", "b", "c"]))
        self.rejected(path, code="worker_output_bad_dtype")

    def test_a_declared_dtype_must_match(self):
        path = self.write(E=np.array([0.0, 1.0, 2.0]), I=np.array([1, 2, 3], dtype="int32"))
        self.rejected(path, code="worker_output_bad_dtype")

    def test_a_length_must_match_the_declaration(self):
        path = self.write(E=np.array([0.0, 1.0, 2.0]), I=np.array([1.0, 2.0]))
        self.rejected(path, code="worker_output_bad_shape")

    def test_a_rank_must_match_the_declaration(self):
        path = self.write(E=np.array([0.0, 1.0, 2.0]), I=np.zeros((3, 1)))
        self.rejected(path, code="worker_output_bad_shape")

    def test_an_undeclared_member_is_rejected(self):
        path = self.write(E=np.array([0.0, 1.0, 2.0]), I=np.array([1.0, 2.0, 3.0]),
                          extra=np.zeros(1))
        self.rejected(path, code="worker_output_undeclared_field")

    def test_a_missing_field_is_rejected(self):
        path = self.write(E=np.array([0.0, 1.0, 2.0]))
        self.rejected(path, code="worker_output_missing_field")

    def test_an_infinite_value_is_rejected(self):
        path = self.write(E=np.array([0.0, 1.0, 2.0]), I=np.array([1.0, np.inf, 3.0]))
        self.rejected(path, code="worker_output_nonfinite")

    def test_nan_needs_a_declaration(self):
        path = self.write(E=np.array([0.0, 1.0, 2.0]), I=np.array([1.0, np.nan, 3.0]))
        self.rejected(path, code="worker_output_nonfinite")

    def test_a_declared_missing_value_is_accepted_and_counted(self):
        spec = ResultSpec(fields=(
            FieldSpec("E", (3,), dtype="float64", unit="eV", coordinate=True),
            FieldSpec("I", (3,), dtype="float64", unit="counts", allow_nan=True),
        ))
        path = self.write(E=np.array([0.0, 1.0, 2.0]), I=np.array([1.0, np.nan, 3.0]))
        summary = read_result(path, spec)
        self.assertEqual((summary["fields"]["I"]["finite"], summary["fields"]["I"]["total"]), (2, 3))

    def test_a_coordinate_never_accepts_nan(self):
        path = self.write(E=np.array([0.0, np.nan, 2.0]), I=np.array([1.0, 2.0, 3.0]))
        self.rejected(path, code="worker_output_nonfinite")

    def test_a_repeated_coordinate_is_not_monotonic(self):
        path = self.write(E=np.array([0.0, 0.0, 1.0]), I=np.array([1.0, 2.0, 3.0]))
        self.rejected(path, code="worker_output_nonmonotonic")

    def test_a_folded_coordinate_is_not_monotonic(self):
        path = self.write(E=np.array([0.0, 2.0, 1.0]), I=np.array([1.0, 2.0, 3.0]))
        self.rejected(path, code="worker_output_nonmonotonic")

    def test_an_empty_coordinate_is_rejected(self):
        spec = ResultSpec(fields=(FieldSpec("E", (0,), coordinate=True),))
        path = self.root / "result.npz"
        np.savez(path, E=np.zeros(0))
        self.rejected(path, spec, code="worker_output_bad_shape")

    def test_a_different_unit_is_rejected(self):
        path = self.write(E=np.array([0.0, 1.0, 2.0]), I=np.array([1.0, 2.0, 3.0]),
                          __meta__=self.units(E="eV", I="eV"))
        self.rejected(path, code="worker_output_bad_unit")

    def test_a_missing_unit_is_rejected(self):
        path = self.write(E=np.array([0.0, 1.0, 2.0]), I=np.array([1.0, 2.0, 3.0]),
                          __meta__=self.units(E="eV"))
        self.rejected(path, code="worker_output_bad_unit")

    def test_a_unit_for_a_unitless_field_is_rejected(self):
        spec = ResultSpec(fields=(FieldSpec("I", (3,)),))
        path = self.root / "result.npz"
        np.savez(path, I=np.array([1.0, 2.0, 3.0]), __meta__=self.units(I="counts"))
        self.rejected(path, spec, code="worker_output_bad_unit")

    def test_metadata_must_be_the_declared_json(self):
        path = self.write(E=np.array([0.0, 1.0, 2.0]), I=np.array([1.0, 2.0, 3.0]),
                          __meta__=np.array("oops"))
        self.rejected(path, code="worker_output_bad_meta")

    def test_metadata_must_be_a_scalar(self):
        path = self.write(E=np.array([0.0, 1.0, 2.0]), I=np.array([1.0, 2.0, 3.0]),
                          __meta__=np.array(["a", "b"]))
        self.rejected(path, code="worker_output_bad_meta")

    def test_metadata_rejects_undeclared_sections(self):
        document = np.array(json.dumps({"units": {"E": "eV", "I": "counts"}, "note": "x"}))
        path = self.write(E=np.array([0.0, 1.0, 2.0]), I=np.array([1.0, 2.0, 3.0]),
                          __meta__=document)
        self.rejected(path, code="worker_output_bad_meta")

    def test_metadata_rejects_a_unit_for_an_undeclared_field(self):
        path = self.write(E=np.array([0.0, 1.0, 2.0]), I=np.array([1.0, 2.0, 3.0]),
                          __meta__=self.units(E="eV", I="counts", J="counts"))
        self.rejected(path, code="worker_output_bad_meta")

    def test_an_impossible_declaration_is_a_programming_error(self):
        with self.assertRaises(ValueError):
            FieldSpec("I", (3,), coordinate=True, allow_nan=True)
        with self.assertRaises(ValueError):
            FieldSpec("I", (-1,))
        with self.assertRaises(ValueError):
            FieldSpec("I", (3,), dtype="not-a-dtype")
        with self.assertRaises(ValueError):
            ResultSpec(fields=(FieldSpec("I", (3,)), FieldSpec("I", (3,))))
        with self.assertRaises(ValueError):
            ResultSpec(fields=(FieldSpec("__meta__", (3,)),))
        with self.assertRaises(ValueError):
            ResultSpec(fields=(FieldSpec("I", (3,)),), max_bytes=0)


if __name__ == "__main__":
    unittest.main()
