import unittest

from jiten_sync.preview import LIST_LIMIT, _epoch, build


class PreviewTests(unittest.TestCase):
    def test_counts_follow_the_newer_review_rule(self):
        key_of = {1: (10, 0), 2: (11, 0), 3: (12, 0), 4: None, 5: (10, 0)}
        anki_last = {1: 2000.0, 2: 1000.0, 3: 5000.0, 4: 1.0, 5: 1500.0}
        jiten = {
            (11, 0): {"state": 2, "lastReview": "1970-01-01T00:25:00Z"},  # Jiten is newer
            (12, 0): {"state": 4, "lastReview": "1970-01-01T00:20:00Z", "wordText": "本"},
        }
        p = build([1, 2, 3, 4, 5], key_of, anki_last, jiten, shared=2, decks=["Mining"])
        self.assertEqual(p.cards_to_send, 3)   # card 5 lands on the same word as card 1
        self.assertEqual(p.new_on_jiten, 1)
        self.assertEqual(p.jiten_schedule, 1)
        self.assertEqual(p.anki_schedule, 1)
        self.assertEqual(p.special, {"Blacklisted": ["本"]})
        self.assertEqual(p.special_counts, {"Blacklisted": 1})
        self.assertEqual((p.unmatched, p.shared, p.jiten_cards), (1, 2, 2))

    def test_same_second_keeps_jiten(self):
        p = build([1], {1: (1, 0)}, {1: 1000.0}, {(1, 0): {"state": 2, "lastReview": "1970-01-01T00:16:40.5Z"}}, 0, [])
        self.assertEqual((p.anki_schedule, p.jiten_schedule), (0, 1))

    def test_epoch_parses_variable_fractional_seconds_and_offsets(self):
        self.assertAlmostEqual(_epoch("1970-01-01T00:16:40.5Z"), 1000.5)
        self.assertAlmostEqual(_epoch("1970-01-01T00:16:40.12Z"), 1000.12)
        self.assertAlmostEqual(_epoch("1970-01-01T00:16:40.1234Z"), 1000.1234)
        self.assertAlmostEqual(_epoch("1970-01-01T00:16:40.12345Z"), 1000.12345)
        self.assertAlmostEqual(_epoch("1970-01-01T00:16:40.1234567Z"), 1000.123456)
        self.assertAlmostEqual(_epoch("1970-01-01T09:16:40.5+0900"), 1000.5)
        self.assertAlmostEqual(_epoch("1970-01-01T00:16:40.5"), 1000.5)
        self.assertIsNone(_epoch("not-a-timestamp"))

    def test_special_counts_track_full_total_beyond_list_limit(self):
        total = LIST_LIMIT + 15
        cids = list(range(1, total + 1))
        key_of = {cid: (cid, 0) for cid in cids}
        anki_last = {cid: 5000.0 for cid in cids}
        jiten = {(cid, 0): {"state": 5, "lastReview": "1970-01-01T00:00:01Z", "wordText": f"語{cid}"} for cid in cids}
        p = build(cids, key_of, anki_last, jiten, shared=0, decks=["Mining"])
        self.assertEqual(len(p.special["Mastered"]), LIST_LIMIT)
        self.assertEqual(p.special_counts["Mastered"], total)
        self.assertEqual(p.special_count, total)

    def test_samples_and_high_unmatched_flag(self):
        texts = {
            1: ("食べる", "たべる"),
            2: ("猫", ""),
            3: ("to eat", ""),
            4: ("昨日食べた", "きのうたべた"),
        }
        p = build([1, 2, 3, 4], {1: (10, 0), 2: (11, 0), 3: None, 4: None}, {}, {}, 0, ["Deck"], texts=texts)
        self.assertEqual(p.sample_matched, ["食べる (たべる)", "猫"])
        self.assertEqual(p.sample_unmatched, ["to eat", "昨日食べた (きのうたべた)"])
        self.assertTrue(p.high_unmatched)

        # Below the 25% threshold: not flagged.
        p_ok = build([1, 2, 3, 4, 5], {1: (1, 0), 2: (2, 0), 3: (3, 0), 4: (4, 0), 5: None}, {}, {}, 0, ["Deck"])
        self.assertFalse(p_ok.high_unmatched)

        # Zero matched with any unmatched: always flagged.
        p_zero = build([1], {1: None}, {}, {}, 0, ["Deck"], texts={1: ("not japanese", "")})
        self.assertTrue(p_zero.high_unmatched)


if __name__ == "__main__":
    unittest.main()
