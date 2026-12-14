import unittest

from bandscope.agent.grants import (
    DRAFT, REAL, SCOPES, SEND, SYNTHETIC, WRITE, allows, checked, default_scopes, missing_scopes,
)


class Grants(unittest.TestCase):
    def test_only_what_the_user_selected_is_granted(self):
        self.assertEqual(default_scopes(["s"], "/tmp", None), {REAL, WRITE})
        self.assertEqual(default_scopes([], None, object()), {SEND})
        self.assertEqual(default_scopes([], None, None), frozenset())
        self.assertEqual(default_scopes(["s"], "/tmp", object()), {REAL, WRITE, SEND})

    def test_drafting_and_synthetic_testing_are_never_implied(self):
        for granted in (default_scopes(["s"], "/tmp", object()), default_scopes([], None, None)):
            self.assertFalse({DRAFT, SYNTHETIC} & granted)

    def test_each_authorization_is_checked_on_its_own(self):
        granted = {REAL, SEND}
        self.assertEqual(missing_scopes(granted, (REAL, WRITE)), (WRITE,))
        self.assertEqual(missing_scopes(granted, (REAL, SEND)), ())
        self.assertEqual(missing_scopes(granted, (DRAFT, SYNTHETIC)), (DRAFT, SYNTHETIC))
        self.assertTrue(allows(granted, (REAL,)))
        self.assertFalse(allows(granted, (SEND, WRITE)))

    def test_unknown_scope_is_a_programming_error(self):
        with self.assertRaises(ValueError):
            checked({"real", "everything"})
        self.assertEqual(checked(SCOPES), frozenset(SCOPES))
        self.assertEqual(checked([REAL, REAL]), {REAL})


if __name__ == "__main__":
    unittest.main()
