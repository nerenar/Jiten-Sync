import os
import tempfile
import unittest

from jiten_sync.snapshot import SnapshotStore, changed_cards, content_hash, profile_key, signature


class SignatureTests(unittest.TestCase):
    def test_every_part_changes_the_signature(self):
        base = signature(3, 999, "a", "fp", "c")
        self.assertNotEqual(base, signature(4, 999, "a", "fp", "c"))   # an older review synced in
        self.assertNotEqual(base, signature(3, 1000, "a", "fp", "c"))
        self.assertNotEqual(base, signature(3, 999, "s", "fp", "c"))
        self.assertNotEqual(base, signature(3, 999, "a", "fp2", "c"))
        self.assertNotEqual(base, signature(3, 999, "a", "fp", "c2"))

    def test_no_reviews(self):
        self.assertEqual(signature(0, None, "n", "x", "y"), "0:0:n:x:y")

    def test_content_hash(self):
        self.assertEqual(content_hash("猫", "ねこ"), content_hash("猫", "ねこ"))
        self.assertNotEqual(content_hash("猫", "ねこ"), content_hash("子猫", "ねこ"))
        self.assertNotEqual(content_hash("猫", "ねこ"), content_hash("猫", "びょう"))
        # The separator keeps "ab"+"c" and "a"+"bc" apart.
        self.assertNotEqual(content_hash("ab", "c"), content_hash("a", "bc"))


class ChangedCardsTests(unittest.TestCase):
    def test_new_and_changed_cards(self):
        current = {1: "a", 2: "b", 3: "c"}
        previous = {1: "a", 2: "old", 9: "gone"}
        self.assertEqual(changed_cards(current, previous), [2, 3])

    def test_nothing_changed(self):
        self.assertEqual(changed_cards({1: "a"}, {1: "a"}), [])


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = SnapshotStore(os.path.join(self.dir.name, "nested", "state.sqlite"))

    def tearDown(self):
        self.dir.cleanup()

    def test_record_load_update(self):
        self.store.record("p", {1: "a", 2: "b"})
        self.store.record("p", {2: "c"})
        self.assertEqual(self.store.load("p"), {1: "a", 2: "c"})

    def test_profiles_are_separate(self):
        self.store.record(profile_key("User 1", "https://api.jiten.moe", "u1"), {1: "a"})
        self.assertEqual(self.store.load(profile_key("User 1", "https://api.jiten.moe", "u2")), {})
        self.assertEqual(self.store.load(profile_key("User 1", "http://localhost:5000", "u1")), {})

    def test_forget_and_clear(self):
        self.store.record("p", {1: "a", 2: "b", 3: "c"})
        self.store.forget("p", [2])
        self.assertEqual(self.store.load("p"), {1: "a", 3: "c"})
        self.store.clear("p")
        self.assertEqual(self.store.load("p"), {})

    def test_meta(self):
        self.assertEqual(self.store.get_meta("p"), {})
        self.store.set_meta("p", {"ok": True, "words": ["猫"]})
        self.store.set_meta("p", {"ok": False})
        self.assertEqual(self.store.get_meta("p"), {"ok": False})


if __name__ == "__main__":
    unittest.main()
