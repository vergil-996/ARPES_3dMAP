"""Batch selection rollback and reused identifiers."""
import unittest
from unittest.mock import patch

from bandscope.core.page_selections import PageSelections


class BatchTests(unittest.TestCase):
    def test_failure_after_publication_keeps_existing_entries_and_activity(self):
        store = PageSelections()
        first = store.add("p", "before", name="原框")
        store.add("p", "gap")
        store.add("p", "third")
        store.remove("p", 2)
        store.set_active("p", first)
        before = store.entries_for_page("p")
        with self.assertRaises(RuntimeError):
            with store.add_batch("p", list(range(6))) as ids:
                self.assertEqual(ids[0], 2)
                raise RuntimeError
        self.assertEqual(store.entries_for_page("p"), before)
        self.assertEqual(store.active_id("p"), first)

    def test_fourth_failure_publishes_nothing(self):
        store = PageSelections()
        add = PageSelections.add

        def failing(target, page_id, selection):
            if selection == 4:
                raise ValueError
            return add(target, page_id, selection)

        with patch.object(PageSelections, "add", failing), self.assertRaises(ValueError):
            with store.add_batch("p", range(1, 7)):
                self.fail("partial batch published")
        self.assertFalse(store.page_ids())

    def test_reused_id_is_not_deleted(self):
        store = PageSelections()
        with self.assertRaises(ValueError):
            with store.add_batch("p", [1, 2]) as ids:
                store.remove("p", ids[0])
                store.add("p", "user")
        self.assertEqual(store.selections_for_page("p"), ((1, "user"),))
