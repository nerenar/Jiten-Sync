import os
import time
import unittest
from datetime import datetime, timezone

from jiten_sync import mapping
from jiten_sync.mapping import CardRow, RevlogRow

DAY = 86_400
TODAY = 1000
DAY_START = 1_760_000_000.0  # epoch second the current Anki day began


def card(**overrides) -> CardRow:
    values = dict(card_id=1, note_id=10, mid=100, ord=0, queue=2, type=2, due=TODAY + 5, odue=0, odid=0,
                  ivl=30, factor=2500, lapses=1, reps=8, mod=1_759_000_000, fields=["食べる", "たべる"])
    values.update(overrides)
    return CardRow(**values)


def iso(epoch: float) -> str:
    return mapping.iso_utc(datetime.fromtimestamp(epoch, tz=timezone.utc))


class SkipTests(unittest.TestCase):
    def test_suspended_and_new_are_skipped(self):
        self.assertEqual(mapping.skip_reason(card(queue=-1)), "suspended")
        self.assertEqual(mapping.skip_reason(card(queue=0, type=0)), "new")

    def test_review_learning_and_buried_are_sent(self):
        for queue in (1, 2, 3, -2, -3):
            self.assertIsNone(mapping.skip_reason(card(queue=queue)))


class StateTests(unittest.TestCase):
    def test_learning_and_relearning_map_to_learning(self):
        self.assertEqual(mapping.card_state(card(queue=1, type=1)), mapping.FSRS_LEARNING)
        self.assertEqual(mapping.card_state(card(queue=1, type=3)), mapping.FSRS_LEARNING)
        self.assertEqual(mapping.card_state(card(queue=3, type=1)), mapping.FSRS_LEARNING)

    def test_review_maps_to_review(self):
        self.assertEqual(mapping.card_state(card(queue=2, type=2)), mapping.FSRS_REVIEW)

    def test_buried_card_keeps_its_underlying_state(self):
        self.assertEqual(mapping.card_state(card(queue=-3, type=2)), mapping.FSRS_REVIEW)
        self.assertEqual(mapping.card_state(card(queue=-2, type=1)), mapping.FSRS_LEARNING)


class DueTests(unittest.TestCase):
    def test_review_card_due_from_day_number(self):
        self.assertEqual(mapping.due_epoch(card(due=TODAY + 5), TODAY, DAY_START), DAY_START + 5 * DAY)

    def test_overdue_review_card(self):
        self.assertEqual(mapping.due_epoch(card(due=TODAY - 2), TODAY, DAY_START), DAY_START - 2 * DAY)

    def test_intraday_learning_due_is_epoch_seconds(self):
        self.assertEqual(mapping.due_epoch(card(queue=1, type=1, due=1_760_003_600), TODAY, DAY_START), 1_760_003_600)

    def test_buried_learning_card_with_epoch_due(self):
        self.assertEqual(mapping.due_epoch(card(queue=-3, type=1, due=1_760_003_600), TODAY, DAY_START), 1_760_003_600)

    def test_filtered_deck_uses_original_due(self):
        c = card(odid=55, odue=TODAY + 7, due=-100_000)
        self.assertEqual(mapping.due_epoch(c, TODAY, DAY_START), DAY_START + 7 * DAY)


class DaylightSavingTests(unittest.TestCase):
    def setUp(self):
        self.old_tz = os.environ.get("TZ")
        os.environ["TZ"] = "America/Los_Angeles"
        time.tzset()

    def tearDown(self):
        if self.old_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = self.old_tz
        time.tzset()

    def test_due_stays_on_the_anki_day_across_a_clock_change(self):
        # Anki's day starts at midnight on 30 Oct 2026, clocks go back on 1 Nov.
        day_start = datetime(2026, 10, 30, 0, 0).timestamp()
        for days in (1, 3, 10, 200):
            due = datetime.fromtimestamp(mapping.due_epoch(card(due=1000 + days), 1000, day_start))
            self.assertEqual((due.date() - datetime(2026, 10, 30).date()).days, days)
            self.assertEqual((due.hour, due.minute), (0, 0))

    def test_spring_forward_too(self):
        day_start = datetime(2027, 3, 12, 4, 0).timestamp()  # clocks go forward on 14 Mar 2027
        due = datetime.fromtimestamp(mapping.due_epoch(card(due=1005), 1000, day_start))
        self.assertEqual((due.month, due.day, due.hour), (3, 17, 4))

    def test_day_start_from_cutoff_on_transition_days(self):
        # Spring forward (23-hour day, midnight rollover): cutoff is 15 Mar 00:00 PDT.
        spring_cutoff = datetime(2027, 3, 15, 0, 0).timestamp()
        spring_start = datetime.fromtimestamp(mapping.day_start_from_cutoff(spring_cutoff))
        self.assertEqual((spring_start.year, spring_start.month, spring_start.day, spring_start.hour), (2027, 3, 14, 0))
        due = datetime.fromtimestamp(mapping.due_epoch(card(due=1005), 1000, spring_start.timestamp()))
        self.assertEqual((due.month, due.day, due.hour), (3, 19, 0))
        # Fall back (25-hour day, midnight rollover): cutoff is 2 Nov 00:00 PST.
        fall_cutoff = datetime(2026, 11, 2, 0, 0).timestamp()
        fall_start = datetime.fromtimestamp(mapping.day_start_from_cutoff(fall_cutoff))
        self.assertEqual((fall_start.year, fall_start.month, fall_start.day, fall_start.hour), (2026, 11, 1, 0))


class MemoryStateTests(unittest.TestCase):
    def test_fsrs_memory_state_wins(self):
        self.assertEqual(mapping.stability_difficulty(card(), (12.5, 6.25)), (12.5, 6.25))

    def test_fsrs_difficulty_is_clamped(self):
        self.assertEqual(mapping.stability_difficulty(card(), (3.0, 11.0)), (3.0, 10.0))

    def test_wizard_approximation_without_fsrs(self):
        stability, difficulty = mapping.stability_difficulty(card(ivl=30, factor=2500), None)
        self.assertEqual(stability, 30.0)
        self.assertAlmostEqual(difficulty, 10 - (2500 - 1300) / 170.0)

    def test_learning_interval_counts_as_zero(self):
        self.assertEqual(mapping.stability_difficulty(card(ivl=-600, factor=0), None), (0.0, 10.0))


class ReviewLogTests(unittest.TestCase):
    def test_only_rated_reviews_oldest_first(self):
        revlog = [
            RevlogRow(id=3_000, ease=3, time=4000, type=1),
            RevlogRow(id=2_000, ease=0, time=0, type=4),  # manual reschedule
            RevlogRow(id=1_000, ease=1, time=9000, type=0),
        ]
        self.assertEqual([r.id for r in mapping.rated_reviews(revlog)], [1_000, 3_000])

    def test_last_review_ignores_manual_entries(self):
        revlog = [RevlogRow(id=1_700_000_000_000, ease=3, time=1, type=1),
                  RevlogRow(id=1_750_000_000_000, ease=0, time=0, type=4)]
        self.assertEqual(mapping.last_review_epoch(card(), revlog), 1_700_000_000)

    def test_cram_answers_are_not_reviews(self):
        revlog = [RevlogRow(id=1_000, ease=3, time=1, type=1, factor=2500),
                  RevlogRow(id=2_000, ease=3, time=1, type=3, factor=0),      # cram: schedule untouched
                  RevlogRow(id=3_000, ease=3, time=1, type=3, factor=2500)]   # early review that rescheduled
        self.assertEqual([r.id for r in mapping.rated_reviews(revlog)], [1_000, 3_000])

    def test_last_review_without_answers_uses_newest_other_entry(self):
        revlog = [RevlogRow(id=1_700_000_000_000, ease=0, time=0, type=4),
                  RevlogRow(id=1_710_000_000_000, ease=3, time=0, type=3, factor=0)]  # cram doesn't count
        self.assertEqual(mapping.last_review_epoch(card(mod=1_759_000_000), revlog), 1_700_000_000)

    def test_queue_class(self):
        self.assertEqual(mapping.queue_class(-1, 2), "s")
        self.assertEqual(mapping.queue_class(0, 0), "n")
        self.assertEqual(mapping.queue_class(-2, 2), "a")
        self.assertEqual(mapping.queue_class(2, 2), "a")

    def test_last_review_falls_back_to_mod(self):
        self.assertEqual(mapping.last_review_epoch(card(mod=1_759_000_000), []), 1_759_000_000)

    def test_no_last_review_without_history_or_mod(self):
        self.assertIsNone(mapping.last_review_epoch(card(mod=0), []))


class SameSecondTests(unittest.TestCase):
    def test_distinct_seconds_are_untouched(self):
        rated = [RevlogRow(id=1_000_500, ease=3, time=1, type=1), RevlogRow(id=1_002_250, ease=3, time=1, type=1)]
        self.assertEqual(mapping.review_times(rated), [1000.0, 1002.0])  # whole seconds

    def test_second_review_in_the_same_second_moves_to_the_next(self):
        # The real case: Again at 19:13:55.154, Good at 19:13:55.938.
        rated = [RevlogRow(id=1_746_213_235_154, ease=1, time=1, type=1),
                 RevlogRow(id=1_746_213_235_938, ease=3, time=1, type=2)]
        self.assertEqual(mapping.review_times(rated), [1_746_213_235.0, 1_746_213_236.0])

    def test_runs_of_collisions_keep_moving_forward(self):
        rated = [RevlogRow(id=5_000_100, ease=1, time=1, type=1), RevlogRow(id=5_000_400, ease=1, time=1, type=2),
                 RevlogRow(id=5_000_900, ease=3, time=1, type=2), RevlogRow(id=5_001_200, ease=3, time=1, type=1)]
        seconds = [int(t) for t in mapping.review_times(rated)]
        self.assertEqual(seconds, [5000, 5001, 5002, 5003])
        self.assertEqual(len(set(seconds)), len(seconds))

    def test_payload_keeps_both_reviews_and_last_review_matches_the_log(self):
        rated = [RevlogRow(id=1_746_213_235_154, ease=1, time=2906, type=1),
                 RevlogRow(id=1_746_213_235_938, ease=3, time=780, type=2)]
        payload = mapping.build_payload(card(), "通る", "とおる", rated, None, TODAY, DAY_START)
        stamps = [log["ReviewDateTime"] for log in payload["ReviewLogs"]]
        self.assertEqual(len({s[:19] for s in stamps}), 2)  # two different whole seconds
        self.assertEqual(payload["Card"]["LastReview"], stamps[-1])

    def test_same_history_always_gives_the_same_times(self):
        rated = [RevlogRow(id=7_000_100, ease=1, time=1, type=1), RevlogRow(id=7_000_200, ease=3, time=1, type=2)]
        self.assertEqual(mapping.review_times(rated), mapping.review_times(list(rated)))


class PayloadTests(unittest.TestCase):
    def test_full_payload_shape(self):
        revlog = [
            RevlogRow(id=1_700_000_000_000, ease=3, time=4200, type=0),
            RevlogRow(id=1_700_086_400_000, ease=4, time=3100, type=1),
            RevlogRow(id=1_700_172_800_000, ease=3, time=2000, type=3, factor=2500),  # filtered deck: no state
        ]
        payload = mapping.build_payload(card(), "食べる", "たべる", revlog, (20.0, 5.0), TODAY, DAY_START)
        self.assertEqual(payload["Card"], {
            "Word": "食べる",
            "Reading": "たべる",
            "Stability": 20.0,
            "Difficulty": 5.0,
            "Reps": 8,
            "Lapses": 1,
            "Due": iso(DAY_START + 5 * DAY),
            "State": mapping.FSRS_REVIEW,
            "LastReview": iso(1_700_172_800),
        })
        self.assertEqual(payload["ReviewLogs"], [
            {"Rating": 3, "ReviewDateTime": iso(1_700_000_000), "ReviewDuration": 4200, "State": mapping.FSRS_LEARNING},
            {"Rating": 4, "ReviewDateTime": iso(1_700_086_400), "ReviewDuration": 3100, "State": mapping.FSRS_REVIEW},
            {"Rating": 3, "ReviewDateTime": iso(1_700_172_800), "ReviewDuration": 2000},
        ])

    def test_reading_omitted_when_empty(self):
        payload = mapping.build_payload(card(), "食べる", "", [], None, TODAY, DAY_START)
        self.assertNotIn("Reading", payload["Card"])

    def test_iso_format_matches_javascript(self):
        self.assertEqual(iso(1_700_000_000.5), "2023-11-14T22:13:20.500Z")

    def test_corrupt_due_falls_back(self):
        payload = mapping.build_payload(card(due=10**12, odid=0), "猫", "", [], None, TODAY, DAY_START)
        self.assertTrue(payload["Card"]["Due"].endswith("Z"))

    def test_non_finite_memory_state_and_negative_duration_are_sanitized(self):
        rev = [mapping.RevlogRow(id=1_700_000_000_000, ease=3, time=-500, type=1, factor=2500)]
        payload = mapping.build_payload(card(ivl=12, factor=2500), "猫", "", rev, (float("nan"), float("inf")), TODAY, DAY_START)
        self.assertEqual(payload["Card"]["Stability"], 12.0)
        self.assertTrue(1.0 <= payload["Card"]["Difficulty"] <= 10.0)
        self.assertEqual(payload["ReviewLogs"][0]["ReviewDuration"], 0)

    def test_filtered_review_card_with_zero_odue_uses_odue_not_position(self):
        c = card(type=2, queue=2, due=42, odue=0, odid=999)
        self.assertEqual(mapping.due_epoch(c, today=0, day_start=DAY_START), DAY_START)


class DedupeTests(unittest.TestCase):
    def entry(self, card_id, word, last_review, reading=""):
        c = {"Word": word, "LastReview": last_review}
        if reading:
            c["Reading"] = reading
        return card_id, {"Card": c, "ReviewLogs": []}

    def test_keeps_most_recently_reviewed(self):
        kept, folded = mapping.dedupe_payloads([
            self.entry(1, "猫", "2024-01-01T00:00:00.000Z"),
            self.entry(2, "猫", "2025-01-01T00:00:00.000Z"),
            self.entry(3, "犬", "2024-01-01T00:00:00.000Z"),
        ])
        self.assertEqual(sorted(cid for cid, _ in kept), [2, 3])
        self.assertEqual(folded, {2: [1]})

    def test_different_readings_are_different_words(self):
        kept, folded = mapping.dedupe_payloads([
            self.entry(1, "日", "2024-01-01T00:00:00.000Z", "ひ"),
            self.entry(2, "日", "2024-01-01T00:00:00.000Z", "にち"),
        ])
        self.assertEqual(len(kept), 2)
        self.assertEqual(folded, {})


if __name__ == "__main__":
    unittest.main()
