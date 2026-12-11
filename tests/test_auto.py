import os
import tempfile
import unittest

from jiten_sync.auto import (BACKOFF_MAX, BACKOFF_START, CATCH_UP_DELAY_MS,
                             DEFAULT_RATE_LIMIT_PAUSE, REVIEW_END_DELAY_MS, AutoSync)
from jiten_sync.settings import DeckSync, Settings, key_fingerprint
from jiten_sync.snapshot import SnapshotStore
from jiten_sync.sync import PushResult


class FakeRunner:
    def __init__(self):
        self.starts = []
        self.busy = False

    def start(self, full=False, automatic=False):
        if self.busy:
            return False
        self.starts.append({"full": full, "automatic": automatic})
        return True


class AutoSyncTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = SnapshotStore(os.path.join(self.dir.name, "state.sqlite"))
        self.settings = Settings(api_key="ak_one", decks=[DeckSync(deck_id=1, deck_name="Mining")])
        self.runner = FakeRunner()
        self.clock = [1_000_000.0]
        self.scheduled = []
        self.window_disabled = False
        self.auto = AutoSync(self.runner, lambda: self.settings, self.store, lambda: "User 1",
                             lambda ms, fn: self.scheduled.append((ms, fn)), now=lambda: self.clock[0],
                             anki_closing=lambda: self.window_disabled)

    def tearDown(self):
        self.dir.cleanup()

    def pushes(self):
        return len(self.runner.starts)

    def test_every_anki_sync_pushes_automatically(self):
        self.auto.sync_will_start()
        self.auto.sync_did_finish()
        self.assertEqual(self.runner.starts, [{"full": False, "automatic": True}])

    def test_no_push_when_auto_sync_is_off(self):
        self.settings.auto_sync = False
        self.auto.sync_did_finish()
        self.assertEqual(self.pushes(), 0)

    def test_no_push_until_configured(self):
        self.settings.api_key = ""
        self.auto.sync_did_finish()
        self.settings.api_key = "ak_one"
        self.settings.decks = []
        self.auto.sync_did_finish()
        self.assertEqual(self.pushes(), 0)

    def test_busy_runner_drops_the_trigger(self):
        self.runner.busy = True
        self.assertFalse(self.auto.trigger())

    def test_profile_open_catches_up_when_anki_does_not_sync(self):
        self.auto.profile_did_open()
        self.assertEqual(self.scheduled[0][0], CATCH_UP_DELAY_MS)
        self.scheduled[0][1]()
        self.assertEqual(self.pushes(), 1)

    def test_profile_open_defers_to_ankis_open_sync(self):
        self.auto.profile_did_open()
        self.auto.sync_will_start()  # Anki's open-sync starts right after profile_did_open
        self.scheduled[0][1]()  # catch-up fires while Anki is still syncing
        self.assertEqual(self.pushes(), 0)
        self.auto.sync_did_finish()
        self.assertEqual(self.pushes(), 1)

    def test_closing_sync_is_ignored(self):
        self.auto.profile_will_close()
        self.window_disabled = True  # Anki disables the main window before its closing sync
        self.auto.sync_will_start()
        self.auto.sync_did_finish()
        self.assertEqual(self.pushes(), 0)
        self.assertFalse(self.auto.should_continue())

    def test_reopening_the_profile_resumes(self):
        self.auto.profile_will_close()
        self.auto.profile_did_open()
        self.assertTrue(self.auto.should_continue())
        self.auto.sync_did_finish()
        self.assertEqual(self.pushes(), 1)

    def test_rejected_key_pauses_until_the_key_changes(self):
        self.auto.on_finished(PushResult(ok=False, error_kind="auth", automatic=True))
        self.auto.sync_did_finish()
        self.assertEqual(self.pushes(), 0)
        self.assertTrue(self.auto.status()["paused_for_key"])
        self.settings.api_key = "ak_two"
        self.assertFalse(self.auto.status()["paused_for_key"])
        self.auto.sync_did_finish()
        self.assertEqual(self.pushes(), 1)

    def test_changing_api_base_unpauses_rejected_key(self):
        self.auto.on_finished(PushResult(ok=False, error_kind="auth", automatic=True))
        self.assertTrue(self.auto.status()["paused_for_key"])
        self.settings.api_base = "http://localhost:5000"
        self.assertFalse(self.auto.status()["paused_for_key"])
        self.auto.sync_did_finish()
        self.assertEqual(self.pushes(), 1)

    def test_auth_error_pauses_the_key_that_failed_not_a_newer_key(self):
        old_id = self.settings.account_key_id
        self.settings.api_key = "ak_new"
        self.auto.on_finished(PushResult(ok=False, error_kind="auth", key_id=old_id))
        self.assertFalse(self.auto.status()["paused_for_key"])
        self.auto.sync_did_finish()
        self.assertEqual(self.pushes(), 1)

    def test_successful_manual_sync_clears_the_pause(self):
        self.auto.on_finished(PushResult(ok=False, error_kind="auth"))
        self.auto.on_finished(PushResult(ok=True))
        self.auto.sync_did_finish()
        self.assertEqual(self.pushes(), 1)

    def test_rate_limit_waits_for_retry_after(self):
        self.auto.on_finished(PushResult(ok=False, error_kind="rate_limited", retry_after=120))
        self.auto.sync_did_finish()
        self.assertEqual(self.pushes(), 0)
        self.clock[0] += 121
        self.auto.sync_did_finish()
        self.assertEqual(self.pushes(), 1)

    def test_rate_limit_without_retry_after_uses_default(self):
        self.auto.on_finished(PushResult(ok=False, error_kind="rate_limited"))
        self.assertEqual(self.auto.status()["retry_after"], self.clock[0] + DEFAULT_RATE_LIMIT_PAUSE)

    def test_cancelled_close_resumes_on_the_next_anki_sync(self):
        self.auto.profile_will_close()     # e.g. the Add window asked "discard?" and the user said no
        self.auto.trigger()
        self.assertEqual(self.pushes(), 0)
        self.auto.sync_will_start()        # window still enabled: this is a normal sync
        self.auto.sync_did_finish()
        self.assertEqual(self.pushes(), 1)
        self.assertTrue(self.auto.should_continue())

    def test_manual_push_after_cancelled_close_clears_the_flag(self):
        self.auto.profile_will_close()
        self.auto.user_pushed()
        self.assertTrue(self.auto.should_continue())

    def test_nothing_starts_while_anki_is_shutting_down(self):
        self.window_disabled = True
        self.auto.user_pushed()
        self.auto.sync_did_finish()
        self.auto.trigger()
        self.assertEqual(self.pushes(), 0)
        self.assertFalse(self.auto.should_continue())

    def test_failures_back_off_automatic_pushes(self):
        self.auto.on_finished(PushResult(ok=False, error_kind="server"))
        self.auto.sync_did_finish()
        self.assertEqual(self.pushes(), 0)
        self.clock[0] += BACKOFF_START + 1
        self.auto.sync_did_finish()
        self.assertEqual(self.pushes(), 1)
        self.auto.on_finished(PushResult(ok=False, error_kind="server"))  # second failure: twice as long
        self.assertEqual(self.auto.status()["retry_after"], self.clock[0] + 2 * BACKOFF_START)
        for _ in range(10):
            self.auto.on_finished(PushResult(ok=False, error_kind="bad_request"))
        self.assertEqual(self.auto.status()["retry_after"], self.clock[0] + BACKOFF_MAX)
        self.assertTrue(self.auto.status()["failures"])

    def test_backoff_never_exceeds_fifteen_minutes(self):
        for kind in ("network", "server"):
            for _ in range(10):
                self.auto.on_finished(PushResult(ok=False, error_kind=kind))
            self.assertEqual(self.auto.status()["retry_after"], self.clock[0] + 15 * 60)

    def test_success_resets_the_backoff(self):
        self.auto.on_finished(PushResult(ok=False, error_kind="server"))
        self.auto.on_finished(PushResult(ok=True))
        self.auto.sync_did_finish()
        self.assertEqual(self.pushes(), 1)
        self.assertEqual(self.auto.status()["failures"], 0)

    def test_stopped_pushes_do_not_back_off(self):
        self.auto.on_finished(PushResult(ok=False, error_kind="stopped"))
        self.auto.sync_did_finish()
        self.assertEqual(self.pushes(), 1)

    def test_pause_state_is_per_profile(self):
        self.auto.on_finished(PushResult(ok=False, error_kind="auth"))
        other = AutoSync(self.runner, lambda: self.settings, self.store, lambda: "User 2",
                         lambda ms, fn: None, now=lambda: self.clock[0])
        other.sync_did_finish()
        self.assertEqual(self.pushes(), 1)

    def test_fingerprint_ignores_whitespace(self):
        self.assertEqual(key_fingerprint(" ak_one "), key_fingerprint("ak_one"))

    def test_leaving_review_triggers_after_short_delay(self):
        self.auto.state_did_change("review", "overview")
        self.assertEqual(self.scheduled, [])
        self.auto.state_did_change("overview", "review")
        self.assertEqual(len(self.scheduled), 1)
        self.assertEqual(self.scheduled[0][0], REVIEW_END_DELAY_MS)
        self.assertEqual(self.pushes(), 0)
        self.scheduled[0][1]()
        self.assertEqual(self.pushes(), 1)

    def test_reentering_review_or_starting_anki_sync_cancels_post_review_push(self):
        self.auto.state_did_change("overview", "review")
        first_cb = self.scheduled.pop()[1]
        self.auto.state_did_change("review", "overview")
        first_cb()
        self.assertEqual(self.pushes(), 0)

        self.auto.state_did_change("deckBrowser", "review")
        second_cb = self.scheduled.pop()[1]
        self.auto.sync_will_start()
        second_cb()
        self.assertEqual(self.pushes(), 0)
        self.auto.sync_did_finish()
        self.assertEqual(self.pushes(), 1)


    def test_cancelled_close_resumes_on_state_did_change(self):
        self.auto.profile_will_close()
        self.auto.state_did_change("overview", "review")
        self.assertFalse(self.auto.closing)
        self.assertEqual(len(self.scheduled), 1)
        self.scheduled[0][1]()
        self.assertEqual(self.pushes(), 1)

    def test_on_finished_writes_backoff_to_push_profile_not_switched_profile(self):
        profile = ["Profile A"]
        auto = AutoSync(self.runner, lambda: self.settings, self.store, lambda: profile[0],
                        lambda ms, fn: self.scheduled.append((ms, fn)), now=lambda: self.clock[0])
        profile[0] = "Profile B"
        auto.on_finished(PushResult(ok=False, error_kind="auth", profile_name="Profile A"))
        # Profile B is unaffected, Profile A is paused.
        self.assertFalse(auto.status()["paused_for_key"])
        profile[0] = "Profile A"
        self.assertTrue(auto.status()["paused_for_key"])

    def test_settings_saved_clears_retry_backoff_and_manual_push_cancels_review_timer(self):
        self.auto.on_finished(PushResult(ok=False, error_kind="network"))
        self.assertGreater(self.auto.status()["retry_after"], 0)
        self.auto.settings_saved()
        self.assertEqual(self.auto.status()["retry_after"], 0)
        self.assertEqual(self.auto.status()["failures"], 0)
        self.auto.sync_did_finish()
        self.assertEqual(self.pushes(), 1)

        # A manual push cancels any pending post-review timer so it doesn't run twice.
        self.auto.state_did_change("overview", "review")
        cb = self.scheduled.pop()[1]
        self.auto.user_pushed()
        cb()
        self.assertEqual(self.pushes(), 1)


if __name__ == "__main__":
    unittest.main()
