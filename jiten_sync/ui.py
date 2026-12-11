"""Settings dialog, per-deck field mapping dialog, and the preview shown before a first sync."""

from __future__ import annotations

import html
import os
from datetime import datetime
from typing import Any, Callable

from aqt.qt import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QStandardPaths,
    Qt,
    QVBoxLayout,
    QWidget,
)

from . import collect
from .client import address_problem
from .furigana import furigana_to_reading, word_from_field
from .preview import Preview
from .settings import (
    DEFAULT_API_BASE,
    MAX_BACKUP_KEEP,
    MIN_BACKUP_KEEP,
    DeckSync,
    NoteTypeMapping,
    Settings,
    clamp_backup_keep,
)


def _enum(owner: Any, group: str, name: str) -> Any:
    """PyQt6 uses scoped enums (``Qt.TextFormat.PlainText``) while PyQt5 exposes them directly."""
    return getattr(getattr(owner, group, owner), name)


_ECHO_PASSWORD = _enum(QLineEdit, "EchoMode", "Password")
_ECHO_NORMAL = _enum(QLineEdit, "EchoMode", "Normal")
_PLAIN_TEXT = _enum(Qt, "TextFormat", "PlainText")
_USER_ROLE = _enum(Qt, "ItemDataRole", "UserRole")
_DELETE_ON_CLOSE = _enum(Qt, "WidgetAttribute", "WA_DeleteOnClose")
_NO_FRAME = _enum(QFrame, "Shape", "NoFrame")
_BTN_SAVE = _enum(QDialogButtonBox, "StandardButton", "Save")
_BTN_OK = _enum(QDialogButtonBox, "StandardButton", "Ok")
_BTN_CANCEL = _enum(QDialogButtonBox, "StandardButton", "Cancel")
_ROLE_ACCEPT = _enum(QDialogButtonBox, "ButtonRole", "AcceptRole")
_MSG_YES = _enum(QMessageBox, "StandardButton", "Yes")
_COMBO_FIT = _enum(QComboBox, "SizeAdjustPolicy", "AdjustToMinimumContentsLengthWithIcon")
_DOWNLOAD_DIR = _enum(QStandardPaths, "StandardLocation", "DownloadLocation")
_POL_PREFERRED = _enum(QSizePolicy, "Policy", "Preferred")
_POL_MAXIMUM = _enum(QSizePolicy, "Policy", "Maximum")

CHOOSE_FIELD = "(choose field…)"
NO_READING = "(none)"
EXAMPLES_SHOWN = 8
RESTORE_URL = "https://jiten.moe/settings/vocabulary?option=complete-vocabulary"
_RESTORE_STEPS = (
    f'open <a href="{RESTORE_URL}">Jiten</a> → '
    'Import → Complete Backup → check "Overwrite existing cards" → select your file.'
)

SKIP_LABELS = {
    "new": ("new", "new"),
    "suspended": ("suspended", "suspended"),
    "empty word": ("with empty word", "with empty word"),
    "word field missing": ("with missing word field", "with missing word field"),
    "note type not mapped": ("with unmapped note type", "with unmapped note type"),
    "duplicate word": ("duplicate card", "duplicate cards"),
    "shares a Jiten word": ("duplicate card", "duplicate cards"),
}


def _n(count: int, singular: str, plural: str | None = None) -> str:
    """Formats a count with singular/plural nouns, e.g. '1 card' or '2 cards'."""
    if plural is None:
        plural = singular + "s"
    return f"{count} {singular if count == 1 else plural}"


def _wrap(text: str) -> QLabel:
    label = QLabel(text)
    label.setWordWrap(True)
    label.setSizePolicy(_POL_PREFERRED, _POL_MAXIMUM)
    return label


def _default_backup_path() -> str:
    folder = QStandardPaths.writableLocation(_DOWNLOAD_DIR)
    if not folder or not os.path.isdir(folder):
        folder = os.path.expanduser("~")
    return os.path.join(folder, f"jiten-backup-{datetime.now():%Y-%m-%d}.json")


def _fit_combo(combo: QComboBox) -> QComboBox:
    combo.setSizeAdjustPolicy(_COMBO_FIT)
    combo.setMinimumContentsLength(20)
    return combo


def _set_form_row_visible(form: QFormLayout, label: QWidget, field: QWidget, visible: bool) -> None:
    if hasattr(form, "setRowVisible"):
        form.setRowVisible(field, visible)
    else:
        label.setVisible(visible)
        field.setVisible(visible)


def _guess_template(fronts: dict[int, list[str]], word_field: str) -> int:
    """The card whose front shows the word field, which is the card you recognise the word with.
    Falls back to the first card."""
    for ord_ in sorted(fronts):
        if word_field in fronts[ord_]:
            return ord_
    return min(fronts) if fronts else 0


def _first_value(samples: list[list[str]], index: int, clean: Callable[[str], str]) -> str:
    for values in samples:
        if index < len(values):
            value = clean(values[index])
            if value:
                return value
    return ""


def _option_label(field_name: str, sample: str) -> str:
    return f"{field_name} ({_trim(sample, 20)})" if sample else field_name


def _trim(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + "…"


class SettingsDialog(QDialog):
    def __init__(
        self,
        parent: QWidget | None,
        col: Any,
        settings: Settings,
        on_save: Callable[[Settings], None],
        on_sync: Callable[[bool], None],
        on_test: Callable[[str, str, Callable[[bool, str], None]], None],
        get_status: Callable[[], dict],
        on_backup: Callable[[str, str, str, Callable[[bool, str], None]], None] | None = None,
        on_open_backups: Callable[[], None] | None = None,
    ):
        super().__init__(parent)
        self.col = col
        self.settings = settings
        self.on_save = on_save
        self.on_sync = on_sync
        self.on_test = on_test
        self.get_status = get_status
        self.on_backup = on_backup
        self.on_open_backups = on_open_backups
        self.setWindowTitle("Jiten Sync")
        self.setMinimumWidth(480)
        self.resize(540, 560)
        self.setAttribute(_DELETE_ON_CLOSE, True)
        self._build()
        self._load()
        self._force_closing = False
        self._saved_config = self._collect().to_config()
        self.refresh_status()

    def _build(self) -> None:
        root = QVBoxLayout(self)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(_NO_FRAME)
        body = QWidget()
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.addWidget(self._build_account())
        body_layout.addWidget(self._build_decks())
        body_layout.addWidget(self._build_options())
        body_layout.addWidget(self._build_status())
        body_layout.addStretch(1)

        scroll.setWidget(body)
        root.addWidget(scroll, 1)

        actions = QHBoxLayout()
        self.sync_button = QPushButton("Sync to Jiten now")
        self.sync_button.clicked.connect(lambda: self._sync(False))
        self.full_button = QPushButton("Full resync")
        self.full_button.clicked.connect(lambda: self._sync(True))
        actions.addWidget(self.sync_button)
        actions.addWidget(self.full_button)
        actions.addStretch(1)
        buttons = QDialogButtonBox(_BTN_SAVE | _BTN_CANCEL)
        buttons.accepted.connect(self._save_clicked)
        buttons.rejected.connect(self.reject)
        actions.addWidget(buttons)
        root.addLayout(actions)

    def _build_account(self) -> QGroupBox:
        account = QGroupBox("Jiten account")
        form = QFormLayout(account)
        self._account_form = form
        self.key_edit = QLineEdit()
        self.key_edit.setEchoMode(_ECHO_PASSWORD)
        self.key_edit.setPlaceholderText("ak_…")
        show_key = QCheckBox("Show")
        show_key.toggled.connect(lambda on: self.key_edit.setEchoMode(_ECHO_NORMAL if on else _ECHO_PASSWORD))
        key_row = QHBoxLayout()
        key_row.addWidget(self.key_edit)
        key_row.addWidget(show_key)
        form.addRow("API key", key_row)

        self._key_hint_label = QLabel("")
        self._key_hint = _wrap(
            'Get a key at <a href="https://jiten.moe/settings">jiten.moe → Settings</a> → Advanced → API Key.'
        )
        self._key_hint.setOpenExternalLinks(True)
        form.addRow(self._key_hint_label, self._key_hint)

        action_row = QHBoxLayout()
        self.test_button = QPushButton("Test connection")
        self.test_button.clicked.connect(self._test)
        action_row.addWidget(self.test_button)
        self.backup_button: QPushButton | None = None
        if self.on_backup is not None:
            self.backup_button = QPushButton("Download backup…")
            self.backup_button.setToolTip(
                "Download a JSON copy of your Jiten cards and\n"
                "review history to restore later if needed."
            )
            self.backup_button.clicked.connect(self._backup)
            action_row.addWidget(self.backup_button)
        action_row.addStretch(1)
        self.custom_url_check = QCheckBox("Custom server")
        action_row.addWidget(self.custom_url_check)
        form.addRow("", action_row)

        self._test_row_label = QLabel("")
        self.test_label = _wrap("")
        self.test_label.setTextFormat(_PLAIN_TEXT)  # never render server text as HTML
        self.backup_label: QLabel | None = self.test_label if self.on_backup is not None else None
        form.addRow(self._test_row_label, self.test_label)
        _set_form_row_visible(form, self._test_row_label, self.test_label, False)

        self._url_label = QLabel("URL")
        self.url_edit = QLineEdit()
        self.url_edit.setPlaceholderText(f"{DEFAULT_API_BASE} (leave blank for jiten.moe)")
        form.addRow(self._url_label, self.url_edit)
        self.custom_url_check.toggled.connect(self._set_url_visible)
        return account

    def _build_decks(self) -> QGroupBox:
        decks = QGroupBox("Decks to sync")
        decks_layout = QVBoxLayout(decks)
        decks_layout.addWidget(_wrap("Selected decks (and their subdecks) sync to Jiten."))
        self.deck_list = QListWidget()
        self.deck_list.setMaximumHeight(120)
        self.deck_list.itemDoubleClicked.connect(lambda _item: self._edit_deck())
        self.deck_list.currentRowChanged.connect(self._update_deck_buttons)
        decks_layout.addWidget(self.deck_list)
        deck_buttons = QHBoxLayout()
        add_btn = QPushButton("Add deck…")
        add_btn.clicked.connect(self._add_deck)
        self.edit_deck_button = QPushButton("Edit…")
        self.edit_deck_button.clicked.connect(self._edit_deck)
        self.remove_deck_button = QPushButton("Remove")
        self.remove_deck_button.clicked.connect(self._remove_deck)
        deck_buttons.addWidget(add_btn)
        deck_buttons.addWidget(self.edit_deck_button)
        deck_buttons.addWidget(self.remove_deck_button)
        deck_buttons.addStretch(1)
        decks_layout.addLayout(deck_buttons)
        return decks

    def _build_options(self) -> QGroupBox:
        options = QGroupBox("Options")
        options_layout = QVBoxLayout(options)
        self.auto_check = QCheckBox("Sync automatically (after reviews, Anki syncs, and when Anki opens)")
        options_layout.addWidget(self.auto_check)
        self.toolbar_check = QCheckBox("Show Jiten Sync button in top bar")
        options_layout.addWidget(self.toolbar_check)
        backup_row = QHBoxLayout()
        backup_row.addWidget(QLabel("Auto-backup"))
        self.backup_combo = QComboBox()
        self.backup_combo.addItem("Off", "off")
        self.backup_combo.addItem("Daily", "daily")
        self.backup_combo.addItem("Every 3 days", "3days")
        self.backup_combo.addItem("Weekly", "weekly")
        backup_tip = (
            "Automatically downloads a backup of your Jiten vocab\n"
            "in the background on a regular basis.\n"
            "Older backups are only removed after a new one succeeds."
        )
        self.backup_combo.setToolTip(backup_tip)
        backup_row.addWidget(self.backup_combo)
        self._backup_keep_label = QLabel("Keep")
        backup_row.addWidget(self._backup_keep_label)
        self.backup_keep_spin = QSpinBox()
        self.backup_keep_spin.setRange(MIN_BACKUP_KEEP, MAX_BACKUP_KEEP)
        self.backup_keep_spin.setToolTip(backup_tip)
        backup_row.addWidget(self.backup_keep_spin)
        self._backup_unit_label = QLabel("backups")
        backup_row.addWidget(self._backup_unit_label)
        self.open_backups_button: QPushButton | None = None
        if self.on_open_backups is not None:
            self.open_backups_button = QPushButton("Open folder")
            self.open_backups_button.clicked.connect(self.on_open_backups)
            backup_row.addWidget(self.open_backups_button)
        backup_row.addStretch(1)
        options_layout.addLayout(backup_row)
        restore_hint = _wrap(f"To restore a backup, {_RESTORE_STEPS}")
        restore_hint.setOpenExternalLinks(True)
        options_layout.addWidget(restore_hint)
        return options

    def _build_status(self) -> QGroupBox:
        status = QGroupBox("Last sync")
        status_layout = QVBoxLayout(status)
        self.status_label = _wrap("")
        self.status_label.setTextFormat(_PLAIN_TEXT)
        status_layout.addWidget(self.status_label)
        self.unmatched_box = QPlainTextEdit()
        self.unmatched_box.setReadOnly(True)
        self.unmatched_box.setMaximumHeight(90)
        status_layout.addWidget(self.unmatched_box)
        return status

    def _set_url_visible(self, visible: bool) -> None:
        _set_form_row_visible(self._account_form, self._url_label, self.url_edit, visible)
        if not visible:
            self._set_account_status("")

    def _set_account_status(self, text: str, ok: bool | None = None, tip: str = "") -> None:
        self.test_label.setText(text)
        self.test_label.setToolTip(tip)
        if ok is True:
            self.test_label.setStyleSheet("color: #27ae60;")
        elif ok is False:
            self.test_label.setStyleSheet("color: #c0392b;")
        else:
            self.test_label.setStyleSheet("")
        _set_form_row_visible(self._account_form, self._test_row_label, self.test_label, bool(text))

    def _update_key_hint(self) -> None:
        _set_form_row_visible(self._account_form, self._key_hint_label, self._key_hint,
                              not bool(self.key_edit.text().strip()))

    def _on_account_edited(self, _text: str = "") -> None:
        self._set_account_status("")
        self._update_key_hint()
        self._update_sync_buttons()

    def _update_sync_buttons(self) -> None:
        ready = bool(self.key_edit.text().strip() and self.settings.decks)
        tip = "" if ready else "Enter your API key and add at least one deck first."
        self.sync_button.setEnabled(ready)
        self.full_button.setEnabled(ready)
        self.sync_button.setToolTip(tip)
        self.full_button.setToolTip(tip)

    def _update_backup_keep_enabled(self, _index: int = 0) -> None:
        enabled = self.backup_combo.currentData() != "off"
        self._backup_keep_label.setEnabled(enabled)
        self.backup_keep_spin.setEnabled(enabled)
        self._backup_unit_label.setEnabled(enabled)

    def _update_deck_buttons(self, row: int = -1) -> None:
        selected = row >= 0
        self.edit_deck_button.setEnabled(selected)
        self.remove_deck_button.setEnabled(selected)

    def _load(self) -> None:
        self.key_edit.setText(self.settings.api_key)
        self._update_key_hint()
        self.key_edit.textChanged.connect(self._on_account_edited)
        custom_url = self.settings.api_base != DEFAULT_API_BASE
        self.url_edit.setText("" if not custom_url else self.settings.api_base)
        self.url_edit.textChanged.connect(lambda _t: self._set_account_status(""))
        self.custom_url_check.setChecked(custom_url)
        self._set_url_visible(custom_url)
        self.auto_check.setChecked(self.settings.auto_sync)
        self.toolbar_check.setChecked(self.settings.show_toolbar_button)
        self.backup_combo.setCurrentIndex(max(0, self.backup_combo.findData(self.settings.auto_backup)))
        self.backup_keep_spin.setValue(self.settings.backup_keep)
        self._update_backup_keep_enabled()
        self.backup_combo.currentIndexChanged.connect(self._update_backup_keep_enabled)
        self._refresh_decks()

    def _live_deck_name(self, deck: DeckSync) -> str:
        live = self.col.decks.get(deck.deck_id, default=False)
        return live["name"] if isinstance(live, dict) and live.get("name") else deck.deck_name

    def _refresh_decks(self) -> None:
        self.deck_list.clear()
        for deck in self.settings.decks:
            parts = [f"{m.name} → {m.word_field}" + (" [parsed]" if m.parse_words else "")
                     for m in deck.note_types.values()]
            missing = "" if self.col.decks.get(deck.deck_id, default=False) else "  [missing]"
            item = QListWidgetItem(f"{self._live_deck_name(deck)}  ({', '.join(parts)}){missing}")
            item.setData(_USER_ROLE, deck.deck_id)
            self.deck_list.addItem(item)
        self._update_deck_buttons(self.deck_list.currentRow())
        self._update_sync_buttons()

    def _current_api_base(self) -> str:
        if not self.custom_url_check.isChecked():
            return DEFAULT_API_BASE
        return self.url_edit.text().strip() or DEFAULT_API_BASE

    def _collect(self) -> Settings:
        return Settings(
            api_key=self.key_edit.text().strip(),
            api_base=self._current_api_base(),
            auto_sync=self.auto_check.isChecked(),
            show_toolbar_button=self.toolbar_check.isChecked(),
            auto_backup=self.backup_combo.currentData() or "off",
            backup_keep=clamp_backup_keep(self.backup_keep_spin.value()),
            decks=list(self.settings.decks),
        )

    def _validate_url(self) -> bool:
        problem = address_problem(self._current_api_base())
        if problem:
            self._set_account_status(problem, ok=False)
            return False
        return True

    def _save(self) -> None:
        self.settings = self._collect()
        self._saved_config = self.settings.to_config()
        self.on_save(self.settings)

    def _save_clicked(self) -> None:
        if not self._validate_url():
            return
        has_key = bool(self.key_edit.text().strip())
        if has_key and not self.settings.decks:
            answer = QMessageBox.question(
                self, "No decks added",
                "You haven't added any decks yet, nothing will sync until you do so.\n\n"
                "Save anyway?",
            )
            if answer != _MSG_YES:
                return
        elif self.settings.decks and not has_key:
            answer = QMessageBox.question(
                self, "No API key",
                "You haven't entered an API key yet, nothing will sync until you do so.\n\n"
                "Save anyway?",
            )
            if answer != _MSG_YES:
                return
        self._save()
        self.accept()

    def force_close(self) -> None:
        """Closes without prompting, used when Anki is switching or closing the profile."""
        self._force_closing = True
        super().reject()

    def reject(self) -> None:
        if not self._force_closing and self._collect().to_config() != self._saved_config:
            answer = QMessageBox.question(self, "Unsaved changes", "Discard your unsaved changes?")
            if answer != _MSG_YES:
                return
        super().reject()

    def _test(self) -> None:
        api_key = self.key_edit.text().strip()
        if not api_key:
            self._set_account_status("Enter a Jiten API key first.", ok=False)
            return
        if not self._validate_url():
            return
        self.test_button.setEnabled(False)
        self._set_account_status("Checking…")

        def done(ok: bool, message: str) -> None:
            try:
                self.test_button.setEnabled(True)
                self._set_account_status(message, ok=ok)
            except RuntimeError:
                pass

        self.on_test(self._current_api_base(), api_key, done)

    def _backup(self) -> None:
        if self.on_backup is None or self.backup_button is None or self.backup_label is None:
            return
        api_base = self._current_api_base()
        api_key = self.key_edit.text().strip()
        if not api_key:
            self._set_account_status("Enter a Jiten API key first.", ok=False)
            return
        if not self._validate_url():
            return
        path, _ = QFileDialog.getSaveFileName(self, "Download Jiten backup", _default_backup_path(), "JSON (*.json)")
        if not path or self._force_closing:
            return
        button = self.backup_button
        button.setEnabled(False)
        self._set_account_status("Downloading…")

        def done(ok: bool, message: str) -> None:
            try:
                button.setEnabled(True)
                self._set_account_status(message, ok=ok, tip=path if ok else "")
            except RuntimeError:
                pass

        self.on_backup(api_base, api_key, path, done)

    def _sync(self, full: bool) -> None:
        if not self._validate_url():
            return
        if full:
            answer = QMessageBox.question(
                self, "Full resync",
                "Send every card in your configured decks to Jiten again?\n\n"
                "This is safe: Jiten skips reviews it already has. It's useful after a word gains a "
                "dictionary entry, or if something looks out of date.")
            if answer != _MSG_YES:
                return
        # A sync always uses what's on screen, so save first.
        self._save()
        self.on_sync(full)

    def _add_deck(self) -> None:
        taken = {d.deck_id for d in self.settings.decks}
        available = [
            d for d in self.col.decks.all_names_and_ids(skip_empty_default=True, include_filtered=False)
            if d.id not in taken
        ]
        if not available:
            msg = ("No decks with cards in this profile yet." if not self.settings.decks
                   else "All decks in this profile are already added.")
            QMessageBox.information(self, "Add deck", msg)
            return
        dialog = DeckDialog(self, self.col, None, taken,
                            existing_names=[self._live_deck_name(d) for d in self.settings.decks])
        if dialog.exec() and not self._force_closing and dialog.result_deck:
            self.settings.decks.append(dialog.result_deck)
            self._refresh_decks()
            self.deck_list.setCurrentRow(len(self.settings.decks) - 1)

    def _edit_deck(self) -> None:
        row = self.deck_list.currentRow()
        if row < 0:
            return
        current = self.settings.decks[row]
        if not self.col.decks.get(current.deck_id, default=False):
            QMessageBox.information(
                self, "Missing deck",
                f"The deck “{current.deck_name}” no longer exists in this profile. "
                "Remove it from the list, or add a replacement deck.")
            return
        taken = {d.deck_id for d in self.settings.decks if d.deck_id != current.deck_id}
        existing_names = [self._live_deck_name(d) for d in self.settings.decks if d.deck_id != current.deck_id]
        dialog = DeckDialog(self, self.col, current, taken, existing_names=existing_names)
        if dialog.exec() and not self._force_closing and dialog.result_deck:
            self.settings.decks[row] = dialog.result_deck
            self._refresh_decks()

    def _remove_deck(self) -> None:
        row = self.deck_list.currentRow()
        if row < 0:
            return
        deck = self.settings.decks[row]
        answer = QMessageBox.question(
            self, "Remove deck",
            f"Stop syncing “{self._live_deck_name(deck)}”?\n\nCards already on Jiten stay there.")
        if answer == _MSG_YES and not self._force_closing:
            del self.settings.decks[row]
            self._refresh_decks()

    def refresh_status(self) -> None:
        meta = self.get_status() or {}
        notes = _status_notes(meta)
        if not meta.get("finished_at"):
            self.status_label.setText("\n".join(["Not synced yet."] + notes))
            self.unmatched_box.hide()
            return
        lines = []
        when = _local_time(meta.get("finished_at", ""))
        who = f" as {meta['username']}" if meta.get("username") else ""
        if meta.get("ok"):
            kind = "Full resync" if meta.get("full") else ("Automatic sync" if meta.get("automatic") else "Sync")
            lines.append(f"{kind} finished {when}{who}.")
            sent = meta.get("cards_sent", 0)
            if sent == 0:
                lines.append("Up to date (0 cards sent).")
            else:
                reviews = meta.get("review_logs", 0)
                lines.append(f"Sent {_n(sent, 'card')}: {meta.get('imported', 0)} new, "
                             f"{meta.get('updated', 0)} updated, {_n(reviews, 'review')} added.")
        elif meta.get("error_kind") in ("confirm", "cancelled", "stopped"):
            lines.append(meta.get("error", ""))
        else:
            lines.append(f"Last sync failed {when}{who}: {meta.get('error', '')}")
            if meta.get("cards_sent"):
                lines.append(f"{_n(meta['cards_sent'], 'card')} sent before it stopped. The rest will go next sync.")
        not_sent = {k: v for k, v in (meta.get("not_sent") or {}).items()
                    if not (k == "shares a Jiten word" and meta.get("shared_cards"))}
        if not_sent:
            parts = []
            for reason, count in sorted(not_sent.items()):
                forms = SKIP_LABELS.get(reason)
                parts.append(_n(count, forms[0], forms[1]) if forms else f"{count} {reason}")
            lines.append("Not sent: " + ", ".join(parts) + ".")
        if meta.get("missing_decks"):
            label = "Missing deck" if len(meta["missing_decks"]) == 1 else "Missing decks"
            lines.append(f"{label}: " + ", ".join(meta["missing_decks"]) + ".")
        if meta.get("unmapped_note_types"):
            lines.append("Note types not synced (Edit deck to include): " + ", ".join(meta["unmapped_note_types"]) + ".")
        for problem in meta.get("config_problems") or []:
            lines.insert(0, "⚠ " + problem)
        if meta.get("shared_cards"):
            lines.append(f"{_n(meta['shared_cards'], 'duplicate card')} skipped.")
        self.status_label.setText("\n".join(lines + notes))
        unmatched = meta.get("unmatched_words") or []
        unmatched_total = max(int(meta.get("unmatched_total") or 0), len(unmatched))
        if unmatched:
            count_text = (f"showing {len(unmatched)} of {unmatched_total}"
                          if unmatched_total > len(unmatched) else str(unmatched_total))
            self.unmatched_box.setPlainText(
                f"Not found in Jiten's dictionary ({count_text}):\n" + "、".join(unmatched))
            self.unmatched_box.show()
        else:
            self.unmatched_box.hide()


class DeckDialog(QDialog):
    """Pick a deck and, for each note type in it, the word field, reading field and card template."""

    def __init__(
        self,
        parent: QWidget | None,
        col: Any,
        existing: DeckSync | None,
        taken_deck_ids: set[int],
        existing_names: list[str] | None = None,
    ):
        super().__init__(parent)
        self.col = col
        self.existing = existing
        self._existing_names = existing_names or []
        self.result_deck: DeckSync | None = None
        self.setWindowTitle("Deck to sync")
        self.setMinimumWidth(460)
        self.resize(520, 360)
        self._rows: list[dict] = []

        root = QVBoxLayout(self)
        form = QFormLayout()
        self.deck_combo = _fit_combo(QComboBox())
        for d in col.decks.all_names_and_ids(skip_empty_default=True, include_filtered=False):
            if d.id in taken_deck_ids:
                continue
            self.deck_combo.addItem(d.name, d.id)
        if existing is not None:
            index = self.deck_combo.findData(existing.deck_id)
            if index >= 0:
                self.deck_combo.setCurrentIndex(index)
        self.deck_combo.currentIndexChanged.connect(lambda _i: self._populate())
        form.addRow("Deck", self.deck_combo)
        root.addLayout(form)

        self.overlap_label = _wrap("")
        self.overlap_label.setTextFormat(_PLAIN_TEXT)
        self.overlap_label.setStyleSheet("color: #b7791f;")
        self.overlap_label.hide()
        root.addWidget(self.overlap_label)

        self.stale_label = _wrap("")
        self.stale_label.setTextFormat(_PLAIN_TEXT)
        self.stale_label.setStyleSheet("color: #c0392b;")
        self.stale_label.hide()
        root.addWidget(self.stale_label)

        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(_NO_FRAME)
        self._cards_host = QWidget()
        self._cards_layout = QVBoxLayout(self._cards_host)
        self._cards_layout.setContentsMargins(0, 0, 0, 0)
        self._scroll.setWidget(self._cards_host)
        root.addWidget(self._scroll, 1)

        buttons = QDialogButtonBox(_BTN_OK | _BTN_CANCEL)
        self._ok_button = buttons.button(_BTN_OK)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)
        self._populate()

    def _update_overlap(self, deck_name: str) -> None:
        parent_hit = next((p for p in self._existing_names if deck_name.startswith(p + "::")), None)
        child_hits = [c for c in self._existing_names if c.startswith(deck_name + "::")]
        if parent_hit:
            self.overlap_label.setText(f"Already included under parent deck “{parent_hit}”.")
            self.overlap_label.show()
        elif child_hits:
            if len(child_hits) == 1:
                self.overlap_label.setText(f"Also covers already-added subdeck “{child_hits[0]}”.")
            else:
                listed = ", ".join(f"“{c}”" for c in child_hits[:2])
                extra = f" and {len(child_hits) - 2} more" if len(child_hits) > 2 else ""
                self.overlap_label.setText(f"Also covers already-added subdecks: {listed}{extra}.")
            self.overlap_label.show()
        else:
            self.overlap_label.hide()

    def _build_note_type_box(
        self, deck_id: int, mid: int, name: str, count: int, model: dict, fields: list[str],
        prior: NoteTypeMapping | None,
    ) -> tuple[QGroupBox, dict, list[str]]:
        samples = collect.sample_notes(self.col, deck_id, mid)
        stale: list[str] = []
        if prior:
            for label, fname in (("word", prior.word_field), ("reading", prior.reading_field)):
                if fname and fname not in fields and not (label == "reading" and prior.parse_words):
                    stale.append(f"{name}: saved {label} field \"{fname}\" is missing. Pick a replacement.")
            if not any(t["ord"] == prior.template_ord for t in model["tmpls"]):
                if len(model["tmpls"]) > 1:
                    stale.append(f"{name}: saved card type \"{prior.template_name}\" was removed. Check the Card dropdown.")
                else:
                    fallback = model["tmpls"][0]["name"]
                    stale.append(f"{name}: saved card type \"{prior.template_name}\" was removed, will use \"{fallback}\".")

        box = QGroupBox()
        box_layout = QVBoxLayout(box)
        header = QHBoxLayout()
        check = QCheckBox(name.replace("&", "&&"))
        check.setChecked(prior is not None)
        font = check.font()
        font.setBold(True)
        check.setFont(font)
        header.addWidget(check)
        header.addStretch(1)
        header.addWidget(QLabel(_n(count, "card")))
        box_layout.addLayout(header)

        fields_form = QFormLayout()

        # Never silently guess fields: the user picks them explicitly so a wrong field can't slip through.
        word_label = QLabel("Word")
        word_combo = _fit_combo(QComboBox())
        word_combo.addItem(CHOOSE_FIELD, "")
        for index, field_name in enumerate(fields):
            word_combo.addItem(_option_label(field_name, _first_value(samples, index, word_from_field)), field_name)
        word_value = prior.word_field if prior and prior.word_field in fields else ""
        word_combo.setCurrentIndex(max(0, word_combo.findData(word_value)))
        fields_form.addRow(word_label, word_combo)

        reading_label = QLabel("Reading")
        reading_combo = _fit_combo(QComboBox())
        reading_combo.setToolTip(
            "Optional. Separates homographs with the same kanji.\n"
            "If furigana is inside your Word field (e.g. 食[た]べる),\n"
            "you can pick that same field here."
        )
        reading_combo.addItem(NO_READING, "")
        for index, field_name in enumerate(fields):
            reading_combo.addItem(_option_label(field_name, _first_value(samples, index, furigana_to_reading)),
                                  field_name)
        reading_value = prior.reading_field if prior and prior.reading_field in fields else ""
        reading_combo.setCurrentIndex(max(0, reading_combo.findData(reading_value)))
        fields_form.addRow(reading_label, reading_combo)

        parse_check = QCheckBox("Parse conjugated words")
        parse_check.setToolTip(
            "Only turn this on if this note type's Word field\n"
            "holds conjugated forms like 食べた.\n"
            "Jiten ignores Reading when this is on."
        )
        parse_check.setChecked(bool(prior.parse_words) if prior else False)
        fields_form.addRow("", parse_check)

        template_combo = _fit_combo(QComboBox(box))
        template_combo.setToolTip(
            "Only one card per note is synced to Jiten\n"
            "(usually the recognition card)."
        )
        fronts = {}
        for t in model["tmpls"]:
            fronts[t["ord"]] = collect.front_fields(t.get("qfmt", ""))
            front = _trim(", ".join(fronts[t["ord"]]), 30)
            template_combo.addItem(f"{t['name']} (front: {front})" if front else t["name"], t["ord"])
        if prior:
            template_combo.setCurrentIndex(max(0, template_combo.findData(prior.template_ord)))
        else:
            template_combo.setCurrentIndex(max(0, template_combo.findData(_guess_template(fronts, word_value))))
        card_label = QLabel("Card")
        if len(model["tmpls"]) > 1:
            fields_form.addRow(card_label, template_combo)
        else:
            template_combo.hide()

        example_label = QLabel("Example")
        example = _wrap("")
        example.setTextFormat(_PLAIN_TEXT)
        fields_form.addRow(example_label, example)
        # Lock the left column width so hiding Reading never shifts the controls sideways.
        min_label_w = max(lbl.sizeHint().width() for lbl in (word_label, reading_label, card_label, example_label))
        word_label.setMinimumWidth(min_label_w)

        box_layout.addLayout(fields_form)
        entry = {"mid": mid, "name": name, "check": check, "word": word_combo,
                 "reading_label": reading_label, "reading": reading_combo, "parse": parse_check,
                 "form": fields_form, "template": template_combo, "example": example,
                 "fields": fields, "samples": samples, "fronts": fronts, "template_touched": prior is not None}
        word_combo.currentIndexChanged.connect(lambda _i, e=entry: self._word_changed(e))
        word_combo.activated.connect(lambda _i, e=entry: self._word_picked(e))
        reading_combo.currentIndexChanged.connect(lambda _i, e=entry: self._update_example(e))
        parse_check.toggled.connect(lambda _on, e=entry: self._parse_toggled(e))
        template_combo.activated.connect(lambda _i, e=entry: e.update(template_touched=True))
        self._parse_toggled(entry)
        return box, entry, stale

    def _populate(self) -> None:
        while self._cards_layout.count():
            item = self._cards_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self._rows = []
        deck_id = self.deck_combo.currentData()
        if deck_id is None:
            self.overlap_label.hide()
            return
        self._update_overlap(self.deck_combo.currentText())
        previous = self.existing.note_types if self.existing and self.existing.deck_id == deck_id else {}
        stale: list[str] = []
        seen_mids: set[int] = set()
        for mid, name, count in collect.note_types_in_deck(self.col, deck_id):
            seen_mids.add(mid)
            model = self.col.models.get(mid)
            fields = self.col.models.field_names(model) if model else []
            if not fields or not (model and model.get("tmpls")):
                continue
            box, entry, row_stale = self._build_note_type_box(
                deck_id, mid, name, count, model, fields, previous.get(mid),
            )
            stale.extend(row_stale)
            self._cards_layout.addWidget(box)
            self._rows.append(entry)

        for mid, prior in previous.items():
            if mid not in seen_mids and not self.col.models.get(mid):
                stale.append(f"Note type \"{prior.name}\" no longer exists. Click OK to remove it from this deck.")
        if not self._rows:
            self._cards_layout.addWidget(_wrap("This deck has no cards yet."))
        if self._ok_button is not None:
            self._ok_button.setEnabled(bool(self._rows))
        self._cards_layout.addStretch(1)
        if stale:
            self.stale_label.setText("\n".join(stale))
            self.stale_label.show()
        else:
            self.stale_label.hide()

    def _word_picked(self, entry: dict) -> None:
        if entry["word"].currentData():
            entry["check"].setChecked(True)

    def _word_changed(self, entry: dict) -> None:
        # Follow the word field with the card choice until the user picks a card themselves.
        word_name = entry["word"].currentData()
        if word_name and not entry["template_touched"]:
            guess = _guess_template(entry["fronts"], word_name)
            entry["template"].setCurrentIndex(max(0, entry["template"].findData(guess)))
        self._update_example(entry)

    def _parse_toggled(self, entry: dict) -> None:
        _set_form_row_visible(entry["form"], entry["reading_label"], entry["reading"], not entry["parse"].isChecked())
        self._update_example(entry)

    def _update_example(self, entry: dict) -> None:
        """Shows what would be sent for a few real notes, after the same cleanup the sync uses."""
        fields = entry["fields"]
        word_name = entry["word"].currentData()
        if not word_name:
            entry["example"].setText("(choose a word field)")
            entry["example"].setToolTip("")
            return
        word_index = fields.index(word_name)
        reading_name = "" if entry["parse"].isChecked() else entry["reading"].currentData()
        reading_index = fields.index(reading_name) if reading_name else None
        shown = []
        for values in entry["samples"]:
            word = word_from_field(values[word_index] if word_index < len(values) else "")
            if not word:
                continue
            reading = ""
            if reading_index is not None and reading_index < len(values):
                reading = furigana_to_reading(values[reading_index])
            shown.append(f"{word} ({reading})" if reading else word)
            if len(shown) == EXAMPLES_SHOWN:
                break
        if shown:
            entry["example"].setText("、".join(_trim(s, 24) for s in shown[:3]))
            entry["example"].setToolTip(
                "What will be sent to Jiten:<br>" + "<br>".join(html.escape(s) for s in shown)
            )
        else:
            entry["example"].setText("(word field is empty)")
            entry["example"].setToolTip("")

    def _accept(self) -> None:
        deck_id = self.deck_combo.currentData()
        if deck_id is None:
            return
        note_types: dict[int, NoteTypeMapping] = {}
        missing_word = []
        for r in self._rows:
            if not r["check"].isChecked():
                continue
            word_field = r["word"].currentData()
            if not word_field:
                missing_word.append(r["name"])
                continue
            template_ord = int(r["template"].currentData())
            template_name = next((t["name"] for t in self.col.models.get(r["mid"])["tmpls"]
                                  if t["ord"] == template_ord), "")
            parse_words = r["parse"].isChecked()
            reading_field = "" if parse_words else (r["reading"].currentData() or "")
            note_types[r["mid"]] = NoteTypeMapping(
                mid=r["mid"], name=r["name"], word_field=word_field, reading_field=reading_field,
                template_ord=template_ord, template_name=template_name, parse_words=parse_words,
                word_ord=r["fields"].index(word_field),
                reading_ord=r["fields"].index(reading_field) if reading_field else None,
            )
        if missing_word:
            QMessageBox.warning(
                self, "Deck to sync",
                "Choose a Word field for: " + ", ".join(missing_word) + ".")
            return
        if not note_types:
            QMessageBox.warning(self, "Deck to sync", "Select at least one note type to sync.")
            return

        # Review logs are merged on Jiten and never removed, so switching cards mixes two histories.
        if self.existing and self.existing.deck_id == deck_id:
            changed = [m.name for mid, m in note_types.items()
                       if mid in self.existing.note_types
                       and self.existing.note_types[mid].template_ord != m.template_ord]
            if changed:
                answer = QMessageBox.question(
                    self, "Change synced card",
                    "You changed which card is synced for: " + ", ".join(changed) + ".\n\n"
                    "Jiten keeps review history it already has, so the old card's reviews stay on Jiten and the "
                    "new card's reviews are added to them. Continue?")
                if answer != _MSG_YES:
                    return

        self.result_deck = DeckSync(
            deck_id=int(deck_id),
            deck_name=self.deck_combo.currentText(),
            note_types=note_types,
        )
        self.accept()


def _status_notes(meta: dict) -> list[str]:
    """Lines about automatic syncing and backups, shown under the last result."""
    notes = []
    auto = meta.get("auto") or {}
    if auto.get("enabled", True):
        if auto.get("paused_for_key"):
            notes.append("Automatic syncing is paused because Jiten rejected this API key. Enter a working key, "
                         "or click \"Sync to Jiten now\" once it's fixed.")
        elif auto.get("retry_after"):
            until = datetime.fromtimestamp(auto["retry_after"]).strftime("%H:%M")
            if auto.get("failures"):
                notes.append(f"Automatic syncing tries again after {until}. "
                             "Click \"Sync to Jiten now\" to retry right away.")
            else:
                notes.append(f"Jiten asked to slow down. Automatic syncing resumes after {until}.")
    backup = meta.get("backup") or {}
    if backup.get("last_error"):
        notes.append(f"Last auto-backup failed: {backup['last_error']}")
    elif backup.get("last_at"):
        when = datetime.fromtimestamp(float(backup["last_at"])).strftime("%Y-%m-%d %H:%M")
        fname = backup.get("last_file")
        notes.append(f"Last auto-backup: {when} ({fname})." if fname else f"Last auto-backup: {when}.")
    return notes


def _local_time(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso).astimezone().strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return iso


class PreviewDialog(QDialog):
    """What a sync is about to do on Jiten, with a backup download, before anything is sent.

    ``download_backup(path, done)`` saves the account's backup to ``path`` in the background and calls
    ``done(ok, message)``. The dialog's result is accepted when the user starts the sync.
    """

    def __init__(self, parent: Any, p: Preview, download_backup: Callable[[str, Callable[[bool, str], None]], None]):
        super().__init__(parent)
        self.p = p
        self.download_backup = download_backup
        self.backed_up = False
        self.setWindowTitle("Jiten Sync: check before syncing")
        self.setMinimumWidth(420)
        self.setMaximumWidth(560)
        self.setAttribute(_DELETE_ON_CLOSE, True)
        root = QVBoxLayout(self)
        root.setSpacing(8)

        lines = [f"This sync will send {_n(p.cards_to_send, 'card')} to Jiten"
                 + (f" ({', '.join(p.decks)})." if p.decks else ".")]
        if p.new_on_jiten:
            lines.append(f"• {_n(p.new_on_jiten, 'new card')} will be added.")
        existing_updates = p.anki_schedule + p.jiten_schedule
        if existing_updates:
            lines.append(f"• {_n(existing_updates, 'existing card')} will be updated.")
        if p.unmatched:
            lines.append(f"• {_n(p.unmatched, 'card')} wasn't found in Jiten's dictionary (skipped)."
                         if p.unmatched == 1 else
                         f"• {p.unmatched} cards weren't found in Jiten's dictionary (skipped).")
        if p.shared:
            lines.append(f"• {_n(p.shared, 'duplicate card')} skipped.")
        summary = _wrap("\n".join(lines))
        summary.setTextFormat(_PLAIN_TEXT)
        root.addWidget(summary)

        if p.sample_matched:
            matched_line = _wrap("Matched examples: " + "、".join(_trim(s, 30) for s in p.sample_matched))
            matched_line.setTextFormat(_PLAIN_TEXT)
            root.addWidget(matched_line)

        self.unmatched_warning = None
        if p.high_unmatched:
            total = p.cards_to_send + p.unmatched
            if p.cards_to_send == 0:
                msg = "None of these cards matched Jiten's dictionary. Cancel and check your Word and Reading fields."
            else:
                msg = (f"Many cards didn't match Jiten's dictionary ({p.unmatched} of {total}). "
                       "Check your Word and Reading fields before syncing.")
            warn = _wrap(msg)
            warn.setTextFormat(_PLAIN_TEXT)
            warn.setStyleSheet("color: #c0392b; font-weight: bold;")
            root.addWidget(warn)
            self.unmatched_warning = warn
            if p.sample_unmatched:
                samples = QPlainTextEdit()
                samples.setReadOnly(True)
                samples.setMaximumHeight(75)
                samples.setPlainText("Unmatched examples:\n" + "、".join(_trim(s, 40) for s in p.sample_unmatched))
                root.addWidget(samples)

        if p.special_count:
            if p.special_count == 1:
                warn_text = "1 marked card on Jiten will become a normal review card:"
            else:
                warn_text = f"{p.special_count} marked cards on Jiten will become normal review cards:"
            warn = _wrap(warn_text)
            warn.setStyleSheet("color: #c0392b; font-weight: bold;")
            root.addWidget(warn)
            words = QPlainTextEdit()
            words.setReadOnly(True)
            words.setMaximumHeight(95)
            special_lines = []
            for label, ws in p.special.items():
                total = p.special_counts.get(label, len(ws))
                extra = f" … and {total - len(ws)} more" if total > len(ws) else ""
                special_lines.append(f"{label} ({total}): " + "、".join(ws) + extra)
            words.setPlainText("\n".join(special_lines))
            root.addWidget(words)

        self.backup_box = None
        if p.jiten_cards:
            box = QGroupBox("Backup")
            v = QVBoxLayout(box)
            v.setSpacing(6)
            backup_note = _wrap(f"Recommended: download a backup first. To restore later, {_RESTORE_STEPS}")
            backup_note.setOpenExternalLinks(True)
            v.addWidget(backup_note)
            row = QHBoxLayout()
            self.backup_button = QPushButton("Download backup…")
            self.backup_button.clicked.connect(self._backup)
            self.backup_status = _wrap("")
            self.backup_status.setTextFormat(_PLAIN_TEXT)
            row.addWidget(self.backup_button)
            row.addWidget(self.backup_status, 1)
            v.addLayout(row)
            root.addWidget(box)
            self.backup_box = box

        buttons = QDialogButtonBox()
        self.start_button = buttons.addButton("Start sync", _ROLE_ACCEPT)
        cancel_button = buttons.addButton(_BTN_CANCEL)
        if p.high_unmatched:
            cancel_button.setDefault(True)
            cancel_button.setFocus()
        buttons.accepted.connect(self._start)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)
        self.adjustSize()

    def _backup(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "Download Jiten backup", _default_backup_path(), "JSON (*.json)")
        if not path:
            return
        try:
            self.backup_button.setEnabled(False)
            self.backup_status.setStyleSheet("")
            self.backup_status.setText("Downloading…")
        except RuntimeError:
            return

        def done(ok: bool, message: str) -> None:
            try:
                self.backup_button.setEnabled(True)
                self.backup_status.setStyleSheet("color: #27ae60;" if ok else "color: #c0392b;")
                self.backup_status.setText(message)
                self.backup_status.setToolTip(path if ok else "")
                if ok:
                    self.backed_up = True
            except RuntimeError:
                pass

        self.download_backup(path, done)

    def _start(self) -> None:
        if self.p.cards_to_send == 0 and self.p.unmatched > 0:
            answer = QMessageBox.question(
                self, "No matching cards",
                "None of these cards matched Jiten's dictionary. Sync anyway?")
            if answer != _MSG_YES:
                return
        if self.p.jiten_cards and (self.p.anki_schedule or self.p.special_count) and not self.backed_up:
            answer = QMessageBox.question(
                self, "No backup", "You haven't downloaded a backup of your Jiten account. Sync anyway?")
            if answer != _MSG_YES:
                return
        self.accept()

