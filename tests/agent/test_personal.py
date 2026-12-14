import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bandscope.agent import personal
from bandscope.agent.personal import (
    DRAFT, MAX_PAYLOAD, USABLE, LibraryError, PersonalLibrary, digest_of, parse_action,
)


def flow(**changes):
    return {"schema": 1, "kind": "flow", "name": "f", "description": "", "parameters": [],
            "inputs": ["source", "page"], "writes": [], "outputs": [],
            "steps": [{"id": "describe", "action": "describe_page",
                       "args": {"source_id": "$source", "page_id": "$page"}}], **changes}


def algorithm(source="x = 1", **changes):
    return {"schema": 1, "kind": "algorithm", "name": "a", "description": "", "parameters": [],
            "inputs": ["source", "page"], "outputs": [{"name": "curve", "kind": "curve_1d", "unit": "eV"}],
            "source": source, **changes}


class PersonalLibraryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "personal"
        self.library = PersonalLibrary(self.root)

    def test_revisions_are_immutable_and_content_addressed(self):
        first = self.library.save_draft("bgsub", "algorithm", algorithm())
        self.assertEqual((first.version, first.state), (1, DRAFT))
        self.assertEqual(self.library.save_draft("bgsub", "algorithm", algorithm()), first)
        self.assertEqual(self.library.save_draft("bgsub", "algorithm", algorithm("x = 2")).version, 2)
        with self.assertRaises(LibraryError) as conflict:
            self.library.save_draft("bgsub", "algorithm", algorithm("x = 3"), version=1)
        self.assertEqual(conflict.exception.code, "version_conflict")
        self.assertEqual(self.library.payload("bgsub", 1)["source"], "x = 1")
        with self.assertRaises(LibraryError) as kind:
            self.library.save_draft("bgsub", "flow", flow())
        self.assertEqual(kind.exception.code, "kind_conflict")
        for bad in (("Bad Id", "algorithm", algorithm()), ("bgsub", "macro", algorithm()),
                    ("bgsub", "algorithm", ["x"]), ("bgsub", "algorithm", {"x": float("nan")})):
            with self.assertRaises(LibraryError):
                self.library.save_draft(*bad)
        with self.assertRaises(LibraryError) as large:
            self.library.save_draft("big", "algorithm", algorithm("x" * (MAX_PAYLOAD + 1)))
        self.assertEqual(large.exception.code, "payload_too_large")

    def test_drafts_and_usable_versions_are_separate(self):
        self.library.save_draft("flow-a", "flow", flow())
        self.assertEqual(self.library.actions(), ())
        with self.assertRaises(LibraryError) as not_usable:
            self.library.set_default("flow-a", 1)
        self.assertEqual(not_usable.exception.code, "revision_not_usable")
        usable = self.library.mark_usable("flow-a", 1, {"checked": "static"})
        self.assertEqual((usable.state, self.library.default("flow-a").version), (USABLE, 1))
        self.assertEqual([item["action_id"] for item in self.library.actions()], ["library:flow-a"])
        self.library.set_enabled("flow-a", False)
        self.assertEqual(self.library.actions(), ())
        self.library.set_enabled("flow-a", True)
        self.library.set_revision_enabled("flow-a", 1, False)
        self.assertEqual(self.library.actions(), ())
        with self.assertRaises(LibraryError):
            self.library.set_default("flow-a", 1)

    def test_a_recheck_keeps_what_was_recorded_about_the_same_content(self):
        revision = self.library.save_draft("bgsub", "algorithm", algorithm("x = 1"))
        self.library.mark_usable("bgsub", revision.version, {"checked": "static"}, publish=False)
        self.assertIsNone(self.library.default("bgsub"))
        self.library.record_test("bgsub", revision.version, {"test": {"passed": False}})
        again = self.library.mark_usable("bgsub", revision.version, {"checked": "static", "problems": 0},
                                         publish=False)
        self.assertEqual(again.record, {"checked": "static", "problems": 0, "test": {"passed": False}})
        self.assertEqual(again.state, USABLE)

    def test_restart_reads_only_the_manifest(self):
        self.library.mark_usable("flow-a", self.library.save_draft("flow-a", "flow", flow()).version, {})
        self.library.set_enabled("flow-a", False)
        again = PersonalLibrary(self.root)
        entry = again.entry("flow-a")
        self.assertEqual((entry.enabled, entry.default_version, entry.revisions[0].state),
                         (False, 1, USABLE))
        self.assertEqual(again.actions(), ())
        self.assertEqual(again.payload("flow-a", 1)["name"], "f")
        self.assertEqual(again.entries()[0].as_dict()["revisions"][0]["enabled"], True)

    def test_a_failed_write_keeps_the_last_usable_version(self):
        self.library.mark_usable("bgsub", self.library.save_draft("bgsub", "algorithm", algorithm()).version, {})
        real = personal._write_atomic

        def failing(path, data):
            if path.name == "library.json":
                raise OSError("disk full")
            return real(path, data)

        with patch("bandscope.agent.personal._write_atomic", failing):
            with self.assertRaises(LibraryError) as caught:
                self.library.save_draft("bgsub", "algorithm", algorithm("x = 2"))
        self.assertEqual(caught.exception.code, "write_failed")
        again = PersonalLibrary(self.root)
        self.assertEqual([item.version for item in again.entry("bgsub").revisions], [1])
        self.assertEqual(again.default("bgsub").version, 1)
        self.assertEqual(again.cleanup(), (f"bgsub/2-{digest_of(algorithm('x = 2'))}.json",))
        self.assertEqual(again.cleanup(), ())

    def test_a_bound_revision_cannot_be_removed(self):
        first = self.library.save_draft("bgsub", "algorithm", algorithm("x = 1"))
        second = self.library.save_draft("bgsub", "algorithm", algorithm("x = 2"))
        self.library.mark_usable("bgsub", first.version, {})
        self.library.mark_usable("bgsub", second.version, {})
        bound = flow(writes=["page"], steps=[{"id": "sub", "action": "library:bgsub@1",
                                              "digest": first.digest,
                                              "args": {"source_id": "$source", "page_id": "$page"}}])
        self.library.mark_usable("flow-a", self.library.save_draft("flow-a", "flow", bound).version, {})
        self.assertEqual(self.library.dependencies("flow-a", 1), (("bgsub", 1, first.digest),))
        self.assertEqual(self.library.referenced_by("bgsub", 1), (("flow-a", 1),))
        with self.assertRaises(LibraryError) as referenced:
            self.library.remove_revision("bgsub", 1)
        self.assertEqual(referenced.exception.code, "revision_referenced")
        with self.assertRaises(LibraryError) as default:
            self.library.remove_revision("bgsub", 2)
        self.assertEqual(default.exception.code, "revision_default")
        self.library.set_default("bgsub", 1)
        self.library.remove_revision("bgsub", 2)
        self.assertEqual([item.version for item in self.library.entry("bgsub").revisions], [1])
        self.assertEqual(len(list((self.root / "revisions" / "bgsub").glob("*.json"))), 1)

    def test_tampered_content_is_reported(self):
        revision = self.library.save_draft("bgsub", "algorithm", algorithm())
        path = self.root / "revisions" / "bgsub" / f"{revision.version}-{revision.digest}.json"
        path.write_text('{"schema": 1, "kind": "algorithm", "name": "changed"}', encoding="utf-8")
        with self.assertRaises(LibraryError) as caught:
            self.library.payload("bgsub", 1)
        self.assertEqual(caught.exception.code, "content_mismatch")

    def test_unreadable_manifest_is_reported(self):
        self.root.mkdir(parents=True)
        (self.root / "library.json").write_text("{", encoding="utf-8")
        with self.assertRaises(LibraryError) as caught:
            self.library.entries()
        self.assertEqual(caught.exception.code, "library_unreadable")

    def test_diff_shows_fields_and_steps(self):
        self.library.save_draft("flow-a", "flow", flow())
        grown = flow(name="f2", steps=flow()["steps"] + [
            {"id": "edc", "action": "run_selection_edc", "args": {"source_id": "$source"}}])
        self.library.save_draft("flow-a", "flow", grown)
        changes = self.library.diff("flow-a", 1, 2)["changes"]
        self.assertEqual([item["field"] for item in changes], ["name", "steps"])
        self.assertEqual(changes[1]["detail"],
                         [{"step": "edc", "change": "added", "action": "run_selection_edc"}])

    def test_action_references(self):
        self.assertEqual(parse_action("library:bgsub@12"), ("bgsub", 12))
        self.assertEqual(parse_action("library:bgsub"), ("bgsub", None))
        self.assertIsNone(parse_action("describe_page"))
        self.assertIsNone(parse_action("library:BG"))


if __name__ == "__main__":
    unittest.main()
