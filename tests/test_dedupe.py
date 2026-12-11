import os
import tempfile
import unittest

from jiten_sync.dedupe import OWNER, SHARED, plan
from jiten_sync.snapshot import SnapshotStore

A = (1, 0)


class PlanTests(unittest.TestCase):
    def run_plan(self, texts, counts, resolved, previous=None, sigs=None):
        sigs = sigs or {cid: "sig" for cid in texts}
        return plan(sigs, texts, counts, resolved, previous or {})

    def test_most_reviews_wins_then_older_card(self):
        texts = {10: ("九", "きゅう"), 11: ("九", "く"), 12: ("九", "ここの")}
        resolved = {t: A for t in texts.values()}
        p = self.run_plan(texts, {10: 3, 11: 5, 12: 5}, resolved)
        self.assertEqual(p.owners[A], 11)
        self.assertEqual(p.shared, {10, 12})
        self.assertEqual(p.owner_of, {10: 11, 12: 11})

    def test_previous_owner_is_kept(self):
        texts = {10: ("九", "きゅう"), 11: ("九", "く")}
        p = self.run_plan(texts, {10: 1, 11: 50}, {t: A for t in texts.values()}, previous={A: 10})
        self.assertEqual(p.owners[A], 10)

    def test_missing_previous_owner_is_replaced(self):
        texts = {11: ("九", "く")}
        p = self.run_plan(texts, {11: 2}, {("九", "く"): A}, previous={A: 10})
        self.assertEqual(p.owners[A], 11)
        self.assertEqual(p.shared, set())

    def test_role_is_part_of_the_signature(self):
        texts = {10: ("九", "きゅう"), 11: ("九", "く")}
        p = self.run_plan(texts, {10: 1, 11: 2}, {t: A for t in texts.values()},
                          sigs={10: "x", 11: "y", 12: "z"})
        self.assertEqual(p.signatures, {10: f"x:{SHARED}", 11: f"y:{OWNER}", 12: f"z:{OWNER}"})

    def test_kana_and_kanji_forms_of_same_word_are_both_sent(self):
        texts = {10: ("食べる", "たべる"), 11: ("たべる", "たべる")}
        resolved = {("食べる", "たべる"): (7, 0), ("たべる", "たべる"): (7, 2)}
        p = self.run_plan(texts, {10: 2, 11: 30}, resolved)
        self.assertEqual(p.shared, set())
        self.assertEqual(p.owners, {(7, 0): 10, (7, 2): 11})

    def test_kana_note_alone_is_sent(self):
        texts = {11: ("たべる", "たべる")}
        p = self.run_plan(texts, {11: 3}, {("たべる", "たべる"): (7, 2)})
        self.assertEqual(p.shared, set())

    def test_two_kanji_spellings_are_both_sent(self):
        texts = {10: ("一人芝居", "ひとりしばい"), 11: ("独り芝居", "ひとりしばい")}
        resolved = {texts[10]: (9, 0), texts[11]: (9, 1)}
        p = self.run_plan(texts, {10: 2, 11: 3}, resolved)
        self.assertEqual(p.shared, set())

    def test_kana_forms_of_other_words_are_unaffected(self):
        texts = {10: ("食べる", "たべる"), 11: ("ねこ", "ねこ")}
        resolved = {texts[10]: (7, 0), texts[11]: (8, 1)}
        p = self.run_plan(texts, {10: 2, 11: 3}, resolved)
        self.assertEqual(p.shared, set())

    def test_most_reviews_wins_across_all_notes_and_stays_sticky(self):
        texts = {10: ("猫", "ねこ"), 11: ("猫", "ねこ")}
        p = plan({10: "a", 11: "b"}, texts, {10: 1, 11: 40}, {t: A for t in texts.values()}, {})
        self.assertEqual(p.owners[A], 11)
        # Once picked, the owner stays sticky even if the other note later has more reviews.
        p2 = plan({10: "a", 11: "b"}, texts, {10: 99, 11: 40}, {t: A for t in texts.values()}, p.owners)
        self.assertEqual(p2.owners[A], 11)

    def test_parse_of_separates_resolutions_by_parse_mode(self):
        texts = {10: ("食べた", ""), 11: ("食べた", "")}
        resolved = {(False, "食べた", ""): None, (True, "食べた", ""): A}
        p = plan({10: "a", 11: "b"}, texts, {10: 5, 11: 2}, resolved, {}, parse_of={10: False, 11: True})
        self.assertEqual(p.owners[A], 11)
        self.assertEqual(p.shared, set())

    def test_unresolved_words_are_never_shared(self):
        texts = {10: ("未知", ""), 11: ("未知", "")}
        p = self.run_plan(texts, {10: 1, 11: 1}, {("未知", ""): None})
        self.assertEqual(p.shared, set())


class ResolvedCacheTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = SnapshotStore(os.path.join(self.dir.name, "s.sqlite"))

    def tearDown(self):
        self.dir.cleanup()

    def test_matches_and_misses_expire_separately(self):
        self.store.put_resolved("http://a", False, {("猫", "ねこ"): (5, 0), ("謎", ""): None}, now=1000)
        fresh = self.store.get_resolved("http://a", False, now=1500, max_age_matched=1000, max_age_unmatched=1000)
        self.assertEqual(fresh, {("猫", "ねこ"): (5, 0), ("謎", ""): None})
        later = self.store.get_resolved("http://a", False, now=2500, max_age_matched=2000, max_age_unmatched=1000)
        self.assertEqual(later, {("猫", "ねこ"): (5, 0)})

    def test_kept_apart_by_address_and_parse_mode(self):
        self.store.put_resolved("http://local", False, {("猫", "ねこ"): (5, 0)}, now=1)
        self.assertEqual(self.store.get_resolved("https://live", False, 1, 9, 9), {})
        self.assertEqual(self.store.get_resolved("http://local", True, 1, 9, 9), {})

    def test_owners_roundtrip_per_profile(self):
        self.store.save_owners("p|u1", {(5, 0): 10})
        self.store.save_owners("p|u1", {(5, 0): 11, (6, 1): 12})
        self.assertEqual(self.store.load_owners("p|u1"), {(5, 0): 11, (6, 1): 12})
        self.assertEqual(self.store.load_owners("p|u2"), {})


if __name__ == "__main__":
    unittest.main()
