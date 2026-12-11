"""UI tests for SettingsDialog. Skipped when Anki's Qt layer (`aqt`) isn't importable."""

import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from aqt.qt import QApplication
    from jiten_sync import ui as ui_module
    from jiten_sync.ui import DeckDialog, PreviewDialog, SettingsDialog
except Exception:  # pragma: no cover - depends on the machine
    QApplication = None
    ui_module = None
    DeckDialog = None
    PreviewDialog = None
    SettingsDialog = None

from jiten_sync.preview import Preview
from jiten_sync.settings import DEFAULT_API_BASE, DeckSync, NoteTypeMapping, Settings


class _DummyDecks:
    def get(self, _did, default=False):
        return default


class _DummyCol:
    decks = _DummyDecks()


@unittest.skipIf(SettingsDialog is None, "aqt.qt not installed")
class SettingsDialogBackupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def _make_dialog(self, settings=None, on_backup=None, on_save=None):
        return SettingsDialog(
            parent=None,
            col=_DummyCol(),
            settings=settings or Settings(),
            on_save=on_save or (lambda _s: None),
            on_sync=lambda _full: None,
            on_test=lambda _url, _key, _done: None,
            get_status=lambda: {},
            on_backup=on_backup,
        )

    def test_omits_backup_button_when_callback_not_provided(self):
        dialog = self._make_dialog(on_backup=None)
        self.addCleanup(dialog.close)
        self.assertIsNone(dialog.backup_button)
        self.assertIsNone(dialog.backup_label)
        self.assertTrue(dialog.toolbar_check.isChecked())
        self.assertEqual(dialog.backup_combo.currentData(), "daily")
        self.assertEqual(dialog.backup_keep_spin.value(), 3)
        self.assertTrue(dialog.backup_keep_spin.isEnabled())
        dialog.toolbar_check.setChecked(False)
        dialog.backup_combo.setCurrentIndex(dialog.backup_combo.findData("off"))
        self.assertFalse(dialog.backup_keep_spin.isEnabled())
        dialog.backup_combo.setCurrentIndex(dialog.backup_combo.findData("weekly"))
        self.assertTrue(dialog.backup_keep_spin.isEnabled())
        dialog.backup_keep_spin.setValue(5)
        collected = dialog._collect()
        self.assertFalse(collected.show_toolbar_button)
        self.assertEqual(collected.auto_backup, "weekly")
        self.assertEqual(collected.backup_keep, 5)

    def test_sync_buttons_require_key_and_deck_and_cancel_guards_unsaved_changes(self):
        dialog = self._make_dialog(settings=Settings())
        self.addCleanup(dialog.close)
        self.assertFalse(dialog.sync_button.isEnabled())
        self.assertFalse(dialog.full_button.isEnabled())

        # Clean cancel closes without prompting.
        with patch.object(ui_module.QMessageBox, "question") as ask:
            dialog.reject()
        ask.assert_not_called()

        # Dirty cancel (or Esc/X) prompts before discarding.
        dialog2 = self._make_dialog(
            settings=Settings(api_key="ak_test", decks=[DeckSync(deck_id=10, deck_name="Mining")])
        )
        self.addCleanup(dialog2.force_close)
        self.assertTrue(dialog2.sync_button.isEnabled())
        dialog2.key_edit.setText("ak_changed")
        with patch.object(ui_module.QMessageBox, "question", return_value=0) as ask:
            dialog2.reject()
        ask.assert_called_once()

    def test_requires_api_key_before_opening_file_dialog(self):
        calls = []
        dialog = self._make_dialog(on_backup=lambda *args: calls.append(args))
        self.addCleanup(dialog.close)
        with patch.object(ui_module.QFileDialog, "getSaveFileName") as picker:
            dialog.backup_button.click()
        picker.assert_not_called()
        self.assertEqual(calls, [])
        self.assertIn("API key", dialog.backup_label.text())

    def test_rejects_plain_http_for_remote_host_before_opening_file_dialog(self):
        calls = []
        dialog = self._make_dialog(
            settings=Settings(api_key="ak_test", api_base="http://example.com"),
            on_backup=lambda *args: calls.append(args),
        )
        self.addCleanup(dialog.close)
        with patch.object(ui_module.QFileDialog, "getSaveFileName") as picker:
            dialog.backup_button.click()
        picker.assert_not_called()
        self.assertEqual(calls, [])
        self.assertIn("https://", dialog.backup_label.text())

    def test_cancel_file_dialog_does_not_download(self):
        calls = []
        dialog = self._make_dialog(
            settings=Settings(api_key="ak_test"),
            on_backup=lambda *args: calls.append(args),
        )
        self.addCleanup(dialog.close)
        with patch.object(ui_module.QFileDialog, "getSaveFileName", return_value=("", "")):
            dialog.backup_button.click()
        self.assertEqual(calls, [])
        self.assertTrue(dialog.backup_button.isEnabled())
        self.assertEqual(dialog.backup_label.text(), "")

    def test_uses_unsaved_on_screen_credentials_and_updates_status(self):
        calls = []
        dialog = self._make_dialog(
            settings=Settings(api_key="ak_old", api_base=DEFAULT_API_BASE),
            on_backup=lambda api_base, api_key, path, done: calls.append((api_base, api_key, path, done)),
        )
        self.addCleanup(dialog.close)
        dialog.key_edit.setText("  ak_new  ")
        dialog.custom_url_check.setChecked(True)
        dialog.url_edit.setText("http://localhost:5000")

        with patch.object(ui_module.QFileDialog, "getSaveFileName", return_value=("/tmp/jiten-backup.json", "JSON (*.json)")):
            dialog.backup_button.click()

        self.assertEqual(len(calls), 1)
        api_base, api_key, path, done = calls[0]
        self.assertEqual((api_base, api_key, path), ("http://localhost:5000", "ak_new", "/tmp/jiten-backup.json"))
        self.assertFalse(dialog.backup_button.isEnabled())
        self.assertEqual(dialog.backup_label.text(), "Downloading…")

        done(True, "Saved (12 KB) to /tmp/jiten-backup.json")
        self.assertTrue(dialog.backup_button.isEnabled())
        self.assertEqual(dialog.backup_label.text(), "Saved (12 KB) to /tmp/jiten-backup.json")

    def test_callback_after_dialog_closed_does_not_raise(self):
        calls = []
        dialog = self._make_dialog(
            settings=Settings(api_key="ak_test"),
            on_backup=lambda *args: calls.append(args),
        )
        with patch.object(ui_module.QFileDialog, "getSaveFileName", return_value=("/tmp/jiten-backup.json", "")):
            dialog.backup_button.click()
        done = calls[0][3]
        dialog.close()
        self._app.processEvents()
        done(True, "Saved (1 KB) to /tmp/jiten-backup.json")

    def test_save_warns_when_missing_decks_or_missing_api_key(self):
        saved = []
        d_no_decks = self._make_dialog(
            settings=Settings(api_key="ak_test", decks=[]),
            on_save=lambda s: saved.append(s),
        )
        self.addCleanup(d_no_decks.close)
        with patch.object(ui_module.QMessageBox, "question", return_value=ui_module.QMessageBox.StandardButton.No) as q:
            d_no_decks._save_clicked()
        q.assert_called_once()
        self.assertIn("decks", q.call_args[0][2])
        self.assertEqual(saved, [])

        deck = DeckSync(deck_id=10, deck_name="Mining", note_types={
            100: NoteTypeMapping(100, "Vocab", "Word", "", 0, "Card 1"),
        })
        d_no_key = self._make_dialog(
            settings=Settings(api_key="", decks=[deck]),
            on_save=lambda s: saved.append(s),
        )
        self.addCleanup(d_no_key.close)
        with patch.object(ui_module.QMessageBox, "question", return_value=ui_module.QMessageBox.StandardButton.No) as q:
            d_no_key._save_clicked()
        q.assert_called_once()
        self.assertIn("API key", q.call_args[0][2])
        self.assertEqual(saved, [])

        with patch.object(ui_module.QMessageBox, "question", return_value=ui_module._MSG_YES):
            d_no_key._save_clicked()
        self.assertEqual(len(saved), 1)


class _DeckEntry:
    def __init__(self, deck_id, name):
        self.id = deck_id
        self.name = name


class _DeckCol:
    def __init__(self):
        self._model = {
            "id": 100,
            "name": "JP Vocab",
            "flds": [{"name": "SentenceFurigana"}, {"name": "Word"}, {"name": "WordReading"}],
            "tmpls": [
                {"name": "Audio", "ord": 0, "qfmt": "{{SentenceFurigana}}"},
                {"name": "Vocab", "ord": 1, "qfmt": "{{Word}}"},
            ],
        }
        self.decks = self
        self.models = self

    def all_names_and_ids(self, **_kwargs):
        return [_DeckEntry(10, "Mining")]

    def get(self, item_id, default=None):
        return self._model if item_id == 100 else default

    def field_names(self, model):
        return [f["name"] for f in model["flds"]]


@unittest.skipIf(DeckDialog is None, "aqt.qt not installed")
class DeckAndPreviewDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def test_new_deck_never_auto_picks_fields_and_requires_word_choice(self):
        col = _DeckCol()
        samples = [["昨日[きのう]食[た]べた", "食べる", "たべる"]]
        with patch.object(ui_module.collect, "note_types_in_deck", return_value=[(100, "JP Vocab", 50)]), \
             patch.object(ui_module.collect, "sample_notes", return_value=samples):
            dialog = DeckDialog(None, col, None, set())
        self.addCleanup(dialog.close)

        row = dialog._rows[0]
        self.assertFalse(row["check"].isChecked())
        self.assertEqual(row["word"].currentData(), "")
        self.assertEqual(row["reading"].currentData(), "")
        self.assertEqual(row["example"].text(), "(choose a word field)")

        # Ticking the row without choosing a Word field must warn and refuse to accept.
        row["check"].setChecked(True)
        with patch.object(ui_module.QMessageBox, "warning") as warn:
            dialog._accept()
        warn.assert_called_once()
        self.assertIsNone(dialog.result_deck)

        # Choosing Word updates Example, follows the matching card template, and accepts cleanly.
        row["word"].setCurrentIndex(row["word"].findData("Word"))
        self.assertEqual(row["example"].text(), "食べる")
        self.assertEqual(row["template"].currentData(), 1)
        row["reading"].setCurrentIndex(row["reading"].findData("WordReading"))
        self.assertEqual(row["example"].text(), "食べる (たべる)")
        self.assertFalse(row["reading"].isHidden())

        # Checking Parse conjugated words hides Reading and drops the reading from Example.
        row["parse"].setChecked(True)
        self.assertTrue(row["reading"].isHidden())
        self.assertEqual(row["example"].text(), "食べる")

        dialog._accept()
        self.assertIsNotNone(dialog.result_deck)
        mapping = dialog.result_deck.note_types[100]
        self.assertTrue(mapping.parse_words)
        self.assertEqual((mapping.word_field, mapping.reading_field, mapping.template_ord), ("Word", "", 1))

    def test_existing_deck_preserves_saved_mapping(self):
        col = _DeckCol()
        existing = DeckSync(
            deck_id=10,
            deck_name="Mining",
            note_types={100: NoteTypeMapping(100, "JP Vocab", "Word", "WordReading", 1, "Vocab", parse_words=True)},
        )
        with patch.object(ui_module.collect, "note_types_in_deck", return_value=[(100, "JP Vocab", 50)]), \
             patch.object(ui_module.collect, "sample_notes", return_value=[["x", "猫", "ねこ"]]):
            dialog = DeckDialog(None, col, existing, set())
        self.addCleanup(dialog.close)

        row = dialog._rows[0]
        self.assertTrue(row["check"].isChecked())
        self.assertTrue(row["parse"].isChecked())
        self.assertTrue(row["reading"].isHidden())
        self.assertEqual(row["word"].currentData(), "Word")
        self.assertEqual(row["reading"].currentData(), "WordReading")
        self.assertEqual(row["template"].currentData(), 1)

    def test_preview_dialog_warns_only_on_high_unmatched(self):
        p_bad = Preview(cards_to_send=1, new_on_jiten=1, unmatched=9,
                        sample_matched=["猫"], sample_unmatched=["to eat", "a sentence"])
        d_bad = PreviewDialog(None, p_bad, lambda _p, _d: None)
        self.addCleanup(d_bad.close)
        self.assertIsNotNone(d_bad.unmatched_warning)

        p_ok = Preview(cards_to_send=95, new_on_jiten=95, unmatched=5, sample_matched=["猫"])
        d_ok = PreviewDialog(None, p_ok, lambda _p, _d: None)
        self.addCleanup(d_ok.close)
        self.assertIsNone(d_ok.unmatched_warning)

    def test_preview_dialog_marked_card_singular_and_plural_grammar(self):
        p_one = Preview(cards_to_send=1, anki_schedule=1, special={"Mastered": ["本"]}, special_counts={"Mastered": 1})
        d_one = PreviewDialog(None, p_one, lambda _p, _d: None)
        self.addCleanup(d_one.close)
        labels_one = [w.text() for w in d_one.findChildren(ui_module.QLabel)]
        self.assertTrue(any("1 marked card on Jiten will become a normal review card:" in t for t in labels_one))

        p_two = Preview(cards_to_send=2, anki_schedule=2, special={"Mastered": ["本", "猫"]}, special_counts={"Mastered": 2})
        d_two = PreviewDialog(None, p_two, lambda _p, _d: None)
        self.addCleanup(d_two.close)
        labels_two = [w.text() for w in d_two.findChildren(ui_module.QLabel)]
        self.assertTrue(any("2 marked cards on Jiten will become a normal review card:" not in t
                            and "2 marked cards on Jiten will become normal review cards:" in t for t in labels_two))

    def test_deck_dialog_overlap_warning_for_parent_and_subdeck(self):
        decks = [
            SimpleNamespace(id=1, name="Japanese"),
            SimpleNamespace(id=2, name="Japanese::Mining"),
        ]
        col = SimpleNamespace(
            decks=SimpleNamespace(
                all_names_and_ids=lambda **_k: decks,
                get=lambda did, default=False: {"id": did, "name": next(d.name for d in decks if d.id == did)},
            ),
            models=SimpleNamespace(get=lambda _mid: None, field_names=lambda _m: []),
        )
        with patch.object(ui_module.collect, "note_types_in_deck", return_value=[]):
            d_child = DeckDialog(None, col, None, taken_deck_ids={1}, existing_names=["Japanese"])
            self.addCleanup(d_child.close)
            self.assertFalse(d_child.overlap_label.isHidden())
            self.assertIn("parent deck", d_child.overlap_label.text())

            d_parent = DeckDialog(None, col, None, taken_deck_ids={2}, existing_names=["Japanese::Mining"])
            self.addCleanup(d_parent.close)
            self.assertFalse(d_parent.overlap_label.isHidden())
            self.assertIn("subdeck", d_parent.overlap_label.text())


if __name__ == "__main__":
    unittest.main()
