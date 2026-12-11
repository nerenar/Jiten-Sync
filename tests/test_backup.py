"""Tests for opt-in scheduled Jiten backups: atomic write, pruning, disk-full safety, and intervals."""

import errno
import os
import tempfile
import unittest
from unittest.mock import patch

from jiten_sync.backup import RETRY_BACKOFF, AutoBackup, profile_backup_dir, save_and_prune
from jiten_sync.settings import DeckSync, Settings
from jiten_sync.snapshot import SnapshotStore


class FakeClient:
    def __init__(self, payload=b'{"cards":[]}', error=None):
        self.payload = payload
        self.error = error
        self.calls = 0

    def export(self):
        self.calls += 1
        if self.error:
            raise self.error
        return self.payload


class SaveAndPruneTests(unittest.TestCase):
    def test_prunes_oldest_above_keep_and_leaves_other_files(self):
        with tempfile.TemporaryDirectory() as d:
            unrelated = os.path.join(d, "notes.txt")
            with open(unrelated, "w", encoding="utf-8") as f:
                f.write("keep me")

            paths = []
            base = 1_700_000_000
            for i in range(5):
                p = save_and_prune(d, f'{{"n":{i}}}'.encode(), keep=3, now=base + i * 86_400)
                os.utime(p, (base + i * 10, base + i * 10))
                paths.append(p)

            remaining = sorted(n for n in os.listdir(d) if n.startswith("jiten-backup-"))
            self.assertEqual(len(remaining), 3)
            self.assertEqual([os.path.join(d, n) for n in remaining], paths[-3:])
            self.assertTrue(os.path.exists(unrelated))

    def test_disk_full_cleans_tmp_and_keeps_existing_backups(self):
        with tempfile.TemporaryDirectory() as d:
            existing = save_and_prune(d, b'{"old":1}', keep=2, now=1_700_000_000)
            with patch("os.replace", side_effect=OSError(errno.ENOSPC, "No space left on device")):
                with self.assertRaises(OSError):
                    save_and_prune(d, b'{"new":2}', keep=1, now=1_700_100_000)

            self.assertTrue(os.path.exists(existing))
            self.assertEqual(os.listdir(d), [os.path.basename(existing)])

    def test_profile_backup_dir_avoids_non_ascii_and_windows_reserved_collisions(self):
        self.assertEqual(os.path.basename(profile_backup_dir("/root", "Japanese")), "Japanese")
        p1 = profile_backup_dir("/root", "日本語")
        p2 = profile_backup_dir("/root", "勉強")
        self.assertNotEqual(p1, p2)
        self.assertNotEqual(os.path.basename(p1), "default")
        self.assertNotEqual(profile_backup_dir("/root", "User 1"), profile_backup_dir("/root", "User_1"))
        self.assertNotEqual(os.path.basename(profile_backup_dir("/root", "CON")).lower(), "con")
        self.assertFalse(os.path.basename(profile_backup_dir("/root", "CON.jp")).lower().startswith("con."))
        self.assertFalse(os.path.basename(profile_backup_dir("/root", "NUL.1")).lower().startswith("nul."))


class AutoBackupTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = SnapshotStore(os.path.join(self.dir.name, "state.sqlite"))
        self.backup_root = os.path.join(self.dir.name, "backups")
        self.clock = 1_700_000_000.0
        self.settings = Settings(api_key="ak_test", auto_backup="off", backup_keep=3,
                                 decks=[DeckSync(deck_id=1, deck_name="Deck")])
        self.client = FakeClient()
        self.notices = []

    def tearDown(self):
        self.dir.cleanup()

    def _run_bg(self, fn, on_ok, on_fail):
        try:
            res = fn()
        except Exception as err:
            on_fail(err)
        else:
            on_ok(res)

    def _make(self, **overrides):
        kwargs = dict(
            store=self.store,
            backup_root=self.backup_root,
            get_settings=lambda: self.settings,
            get_profile_name=lambda: "Japanese",
            run_in_background=self._run_bg,
            notify=self.notices.append,
            client_factory=lambda _u, _k: self.client,
            now=lambda: self.clock,
        )
        kwargs.update(overrides)
        return AutoBackup(**kwargs)

    def test_off_by_default_does_nothing(self):
        ab = self._make()
        self.assertFalse(ab.maybe_run())
        self.assertEqual(self.client.calls, 0)

    def test_daily_and_weekly_intervals_and_return_after_two_weeks(self):
        from datetime import datetime
        # Start at local 09:00 so same-day vs next-day checks are timezone-independent.
        day1_9am = datetime(2026, 12, 1, 9, 0).timestamp()
        self.clock = day1_9am
        self.settings.auto_backup = "weekly"
        ab = self._make()
        self.assertTrue(ab.maybe_run())
        self.assertEqual(self.client.calls, 1)

        # 6 calendar days later: not due yet.
        self.clock = datetime(2026, 12, 7, 23, 0).timestamp()
        self.assertFalse(ab.maybe_run())

        # 14 calendar days later (returning after 2 weeks away): runs immediately.
        self.clock = datetime(2026, 12, 15, 22, 0).timestamp()
        self.assertTrue(ab.maybe_run())
        self.assertEqual(self.client.calls, 2)

        # Switch to daily: 1 hour later on the same day skips, next morning (10h later) runs.
        self.settings.auto_backup = "daily"
        self.clock = datetime(2026, 12, 15, 23, 0).timestamp()
        self.assertFalse(ab.maybe_run())
        self.clock = datetime(2026, 12, 16, 8, 0).timestamp()
        self.assertTrue(ab.maybe_run())
        self.assertEqual(self.client.calls, 3)

        # Every 3 days: 2 days later skips, 3rd day runs.
        self.settings.auto_backup = "3days"
        self.clock = datetime(2026, 12, 18, 23, 0).timestamp()
        self.assertFalse(ab.maybe_run())
        self.clock = datetime(2026, 12, 19, 8, 0).timestamp()
        self.assertTrue(ab.maybe_run())
        self.assertEqual(self.client.calls, 4)

        folder = profile_backup_dir(self.backup_root, "Japanese")
        self.assertEqual(len(os.listdir(folder)), 3)

    def test_disk_full_notifies_and_backs_off(self):
        self.settings.auto_backup = "daily"
        ab = self._make()
        with patch("jiten_sync.backup.save_and_prune", side_effect=OSError(errno.ENOSPC, "No space left on device")):
            self.assertTrue(ab.maybe_run())
        self.assertEqual(len(self.notices), 1)
        self.assertIn("No space left", self.notices[0])
        self.assertIn("No space left", ab.status()["last_error"])

        # Backoff prevents hammering retries immediately.
        self.clock += 60
        self.assertFalse(ab.maybe_run())
        self.clock += RETRY_BACKOFF
        self.assertTrue(ab.maybe_run())
        self.assertEqual(ab.status()["last_error"], "")

    def test_skips_when_key_paused_or_closing_or_no_decks(self):
        self.settings.auto_backup = "daily"
        self.assertFalse(self._make(paused_for_key=lambda: True).maybe_run())
        self.assertFalse(self._make(anki_closing=lambda: True).maybe_run())
        self.settings.decks = []
        self.assertFalse(self._make().maybe_run())

    def test_changing_api_key_clears_stale_error_and_backs_up_immediately(self):
        self.settings.auto_backup = "daily"
        self.client.error = RuntimeError("rejected key")
        ab = self._make()
        self.assertTrue(ab.maybe_run())
        self.assertIn("rejected key", ab.status()["last_error"])

        # Same key is still backed off.
        self.clock += 60
        self.assertFalse(ab.maybe_run())

        # Switching to a new key hides the previous account's status and runs immediately.
        self.settings.api_key = "ak_new_account"
        self.client.error = None
        self.assertEqual(ab.status(), {})
        self.assertTrue(ab.maybe_run())
        self.assertEqual(self.client.calls, 2)

    def test_failed_first_backup_after_key_switch_retries_after_backoff_not_full_interval(self):
        self.settings.auto_backup = "weekly"
        ab = self._make()
        self.assertTrue(ab.maybe_run())

        # Switch to Account B, and its first backup fails transiently.
        self.clock += 60
        self.settings.api_key = "ak_account_b"
        self.client.error = RuntimeError("503 service unavailable")
        self.assertTrue(ab.maybe_run())

        # After RETRY_BACKOFF (5 min), Account B must retry (not wait a full week from Account A's last_at).
        self.clock += RETRY_BACKOFF + 1
        self.client.error = None
        self.assertTrue(ab.maybe_run())
        self.assertEqual(ab.status()["last_error"], "")


if __name__ == "__main__":
    unittest.main()
