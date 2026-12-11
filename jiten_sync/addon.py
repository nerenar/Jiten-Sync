"""Wires the add-on into Anki: hooks, Tools menu entries, the config button, and background execution."""

from __future__ import annotations

import html
import os
import textwrap
import traceback
from concurrent.futures import Future
from typing import Any, Callable

from aqt import gui_hooks
from aqt import mw as _mw
from aqt.operations import QueryOp
from aqt.qt import QAction, QDesktopServices, QUrl
from aqt.utils import tooltip

from .auto import AutoSync
from .backup import AutoBackup, profile_backup_dir, write_atomic
from .client import JitenClient, JitenError, address_problem
from .settings import Settings, load_profile_settings, save_profile_settings
from .snapshot import SnapshotStore
from .sync import PushResult, SyncRunner

ADDON = __name__.split(".")[0]
STATE_FILE = os.path.join(os.path.dirname(__file__), "user_files", "sync_state.sqlite")
BACKUP_ROOT = os.path.join(os.path.dirname(__file__), "user_files", "backups")

_store: SnapshotStore | None = None
_runner: SyncRunner | None = None
_auto: AutoSync | None = None
_backup: AutoBackup | None = None
_dialog: Any = None
_preview_dialog: Any = None
_problems_shown: set[str] = set()
_profile_gen: int = 0


class AnkiExecutor:
    """Runs a step in the background and reports back on the main thread.

    Collection steps use Anki's QueryOp, which queues them with Anki's other collection work.
    Network steps go straight to Anki's task manager without the collection: a QueryOp would mark
    the backend as busy, which greys out the Browser, and with a progress window it would also wait
    behind collection work, for as long as a request takes.
    """

    def __init__(self, mw: Any):
        self.mw = mw

    def run(self, fn: Callable[..., Any], on_success: Callable[[Any], None],
            on_failure: Callable[[Exception], None], *, with_collection: bool, label: str | None) -> None:
        if with_collection:
            op = QueryOp(parent=self.mw, op=fn, success=on_success).failure(on_failure)
            if label:
                op = op.with_progress(label)
            op.run_in_background()
            return

        def done(future: Future) -> None:
            try:
                value = future.result()
            except Exception as error:  # noqa: BLE001
                on_failure(error)
                return
            on_success(value)

        if label:
            self.mw.taskman.with_progress(fn, done, parent=self.mw, label=label, uses_collection=False)
        else:
            self.mw.taskman.run_in_background(fn, done, uses_collection=False)


def _safe(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Anki drops a hook handler that raises, which would silently end automatic syncing. Errors
    are printed to Anki's debug console instead."""
    def run(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            return None
    run.__name__ = getattr(fn, "__name__", "jiten_sync_hook")
    return run


def _tip(text: str, period: int) -> None:
    if _anki_closing():
        return
    # Anki renders tooltips as HTML in an unwrapped table cell, so wrap lines to keep them on screen.
    # Anchor to _mw so closing a dialog or progress window never destroys the tooltip early.
    wrapped = "\n".join(textwrap.fill(line, width=60) if line else "" for line in text.splitlines())
    tooltip(html.escape(wrapped).replace("\n", "<br>"), period=period, parent=_mw)


def load_settings() -> Settings:
    return load_profile_settings(_mw.addonManager.getConfig(ADDON), _profile_name())


def _maybe_backup_if_idle() -> None:
    if _backup is not None and _mw.col is not None and (_runner is None or not _runner.running):
        _backup.maybe_run()


def _dismiss_preview() -> None:
    if _preview_dialog is not None:
        try:
            _preview_dialog.reject()
        except RuntimeError:
            pass


def save_settings(settings: Settings) -> None:
    updated = save_profile_settings(_mw.addonManager.getConfig(ADDON), _profile_name(), settings)
    _mw.addonManager.writeConfig(ADDON, updated)
    # Dismiss any stale preview from previous settings so the next sync always reflects what was saved.
    _dismiss_preview()
    if _auto is not None:
        _auto.settings_saved()
    _refresh_toolbar()
    if _backup is not None and _mw.col is not None:
        _schedule(2_000, _maybe_backup_if_idle)


def open_backups_folder() -> None:
    try:
        folder = profile_backup_dir(BACKUP_ROOT, _profile_name())
        os.makedirs(folder, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(folder))
    except OSError as error:
        _tip(f"Couldn't open backups folder: {error}", 8000)


def _profile_name() -> str:
    return _mw.pm.name or "default"


def _on_finished(result: PushResult) -> None:
    if _auto is not None:
        _auto.on_finished(result)
    if result.profile_name and result.profile_name != _profile_name():
        return  # profile switched mid-push
    # Automatic pushes stay quiet unless they sent something or failed in a way worth knowing about.
    has_notice = bool(result.unmatched_words or result.config_problems or result.missing_decks)
    if not result.automatic:
        if result.error_kind == "cancelled":
            period = 3500
        elif not result.ok:
            period = 9000
        elif result.cards_sent == 0 and not has_notice:
            period = 3500
        else:
            period = 7500 if has_notice else 5500
        _tip(result.summary(), period)
    elif not result.ok and result.error_kind == "confirm":
        if "confirm" not in _problems_shown:
            _problems_shown.add("confirm")
            _tip(result.summary(), 10000)
    elif not result.ok and result.error_kind != "stopped":
        _tip(result.summary(), 9000)
    elif result.ok and result.cards_sent:
        _tip(result.summary(), 7000 if has_notice else 5000)
    elif result.ok and (result.config_problems or result.missing_decks):
        # A renamed field or deleted deck silently stops part of the sync, so warn once per session.
        new = set(result.config_problems + result.missing_decks) - _problems_shown
        if new:
            _problems_shown.update(new)
            _tip(result.summary(), 10000)
    if result.ok and _backup is not None:
        _backup.maybe_run()
    _refresh_toolbar()
    _refresh_dialog()


def _refresh_dialog() -> None:
    if _dialog is not None:
        try:
            _dialog.refresh_status()
        except RuntimeError:
            pass


def sync_now(full: bool = False) -> None:
    if _runner is None:
        return
    if _preview_dialog is not None:
        try:
            _preview_dialog.raise_()
            _preview_dialog.activateWindow()
            return
        except RuntimeError:
            pass
    if _auto is not None:
        _auto.user_pushed()
    if not _runner.start(full=full):
        _tip("Jiten: a sync is already running.", 3000)


def test_connection(api_base: str, api_key: str, done: Callable[[bool, str], None]) -> None:
    client = JitenClient(Settings(api_base=api_base).base_url, api_key)
    problem = address_problem(client.base_url)
    if problem:
        done(False, problem)
        return

    def ok(user: Any) -> None:
        done(True, f"Connected as {user.username}." if user.username else "Connected.")

    def fail(error: Exception) -> None:
        done(False, str(error) if isinstance(error, JitenError) else f"{type(error).__name__}: {error}")

    AnkiExecutor(_mw).run(client.me, ok, fail, with_collection=False, label=None)


def _confirm(p: Any, proceed: Callable[[], None], cancel: Callable[[], None]) -> None:
    """Shows what the sync will do and waits for the user. Runs on the main thread."""
    global _preview_dialog
    from .ui import PreviewDialog

    _dismiss_preview()
    creds = _runner.active_credentials if _runner is not None else None
    if creds is not None:
        base_url, api_key = creds
    else:
        settings = load_settings()
        base_url, api_key = settings.base_url, settings.api_key
    dialog = PreviewDialog(
        _mw,
        p,
        lambda path, done: download_backup(base_url, api_key, path, done),
    )
    _preview_dialog = dialog
    dialog.finished.connect(_preview_closed)
    dialog.accepted.connect(proceed)
    dialog.rejected.connect(cancel)
    dialog.show()


def _preview_closed(_result: int) -> None:
    global _preview_dialog
    _preview_dialog = None


def download_backup(api_base: str, api_key: str, path: str, done: Callable[[bool, str], None]) -> None:
    client = JitenClient(Settings(api_base=api_base).base_url, api_key)
    if not client.api_key:
        done(False, "No Jiten API key set.")
        return
    problem = address_problem(client.base_url)
    if problem:
        done(False, problem)
        return

    def fetch() -> int:
        data = client.export()
        write_atomic(path, data)
        return len(data)

    def ok(size: int) -> None:
        if size >= 1024 * 1024:
            size_text = f"{size / (1024 * 1024):.1f} MB"
        else:
            size_text = f"{max(1, (size + 1023) // 1024) if size else 0} KB"
        done(True, f"Downloaded ({size_text}): {os.path.basename(path)}")

    def fail(error: Exception) -> None:
        done(False, f"Backup failed: {error}")

    AnkiExecutor(_mw).run(fetch, ok, fail, with_collection=False, label=None)


def _status() -> dict:
    status = dict(_runner.status()) if _runner else {}
    if _auto is not None:
        status["auto"] = _auto.status()
    if _backup is not None:
        status["backup"] = _backup.status()
    return status


def open_settings() -> None:
    global _dialog
    if _mw.col is None:
        return
    from .ui import SettingsDialog

    if _dialog is not None:
        try:
            _dialog.raise_()
            _dialog.activateWindow()
            return
        except RuntimeError:
            _dialog = None
    _dialog = SettingsDialog(
        parent=_mw,
        col=_mw.col,
        settings=load_settings(),
        on_save=save_settings,
        on_sync=sync_now,
        on_test=test_connection,
        get_status=_status,
        on_backup=download_backup,
        on_open_backups=open_backups_folder,
    )
    _dialog.finished.connect(_dialog_closed)
    _dialog.show()


def _dialog_closed(_result: int) -> None:
    global _dialog
    _dialog = None


def _schedule(ms: int, fn: Callable[[], None]) -> None:
    _mw.progress.single_shot(ms, _safe(fn), True)


def _anki_closing() -> bool:
    # Anki disables the main window before its closing sync until the collection is gone.
    return _mw.col is None or not _mw.isEnabled()


def _background(fn: Callable[[], Any], on_success: Callable[[Any], None], on_failure: Callable[[Exception], None]) -> None:
    AnkiExecutor(_mw).run(fn, on_success, on_failure, with_collection=False, label=None)


def _on_toolbar_sync() -> None:
    if _mw.col is None:
        return
    settings = load_settings()
    if not settings.api_key or not settings.decks:
        open_settings()
        return
    sync_now(False)


def _on_toolbar_init(links: list[str], toolbar: Any) -> None:
    if not getattr(_mw, "pm", None) or not _mw.pm.name:
        return
    settings = load_settings()
    if not settings.show_toolbar_button:
        return
    tip = "Sync reviews to Jiten"
    if not settings.api_key or not settings.decks:
        tip = "Set up Jiten Sync"
    elif _runner is not None:
        meta = _runner.status()
        if meta.get("error_kind") == "confirm":
            tip = "Jiten Sync: click to preview and confirm sync"
        elif meta.get("finished_at") and not meta.get("ok") and meta.get("error_kind") not in ("cancelled", "stopped"):
            tip = "Jiten Sync: last sync failed, click to retry"
        elif meta.get("config_problems") or meta.get("missing_decks"):
            tip = "Sync reviews to Jiten (a deck or field changed, open Tools → Jiten Sync… to fix)"
        elif meta.get("ok") and meta.get("finished_at"):
            from .ui import _local_time
            tip = f"Sync reviews to Jiten (last synced {_local_time(meta['finished_at'])})"
    links.append(toolbar.create_link(
        "jiten_sync",
        "Jiten Sync",
        _safe(_on_toolbar_sync),
        tip=tip,
        id="jiten_sync",
    ))


def _refresh_toolbar() -> None:
    toolbar = getattr(_mw, "toolbar", None)
    if toolbar is not None and _mw.col is not None:
        toolbar.draw()


def _any_profile_configured() -> bool:
    conf = _mw.addonManager.getConfig(ADDON) or {}
    profiles = conf.get("profiles")
    if isinstance(profiles, dict):
        for entry in profiles.values():
            if isinstance(entry, dict) and (str(entry.get("api_key", "")).strip() or entry.get("decks")):
                return True
    return bool(str(conf.get("api_key", "")).strip() or conf.get("decks"))


def _maybe_welcome() -> None:
    if _store is None or _anki_closing() or _dialog is not None or _any_profile_configured():
        return
    if _store.get_meta("_welcome").get("shown"):
        return
    _store.set_meta("_welcome", {"shown": True})
    _tip(
        "Jiten Sync installed. Click Jiten Sync in the top bar (or Tools → Jiten Sync…) to set up.",
        10000,
    )


def _on_profile_open() -> None:
    global _profile_gen
    _profile_gen += 1
    _problems_shown.clear()
    if _auto is not None:
        _auto.profile_did_open()
    _refresh_toolbar()
    _schedule(2_000, _maybe_welcome)
    if _backup is not None:
        _schedule(10_000, _maybe_backup_if_idle)


def _on_profile_close() -> None:
    global _profile_gen
    _profile_gen += 1
    if _auto is not None:
        _auto.profile_will_close()
    _dismiss_preview()
    if _dialog is not None:
        try:
            _dialog.force_close()  # it holds this profile's collection
        except RuntimeError:
            pass


def setup(mw: Any) -> None:
    global _store, _runner, _auto, _backup
    store = SnapshotStore(STATE_FILE)
    _store = store
    _runner = SyncRunner(
        executor=AnkiExecutor(mw),
        store=store,
        get_settings=load_settings,
        get_profile_name=_profile_name,
        on_finished=_on_finished,
        should_continue=lambda: _auto.should_continue() if _auto else True,
        confirm=_confirm,
        get_session_token=lambda: _profile_gen,
    )
    _auto = AutoSync(_runner, load_settings, store, _profile_name, _schedule, anki_closing=_anki_closing)
    _backup = AutoBackup(
        store=store,
        backup_root=BACKUP_ROOT,
        get_settings=load_settings,
        get_profile_name=_profile_name,
        run_in_background=_background,
        notify=lambda message: _tip(message, 10000),
        anki_closing=_anki_closing,
        paused_for_key=lambda: bool(_auto.status().get("paused_for_key")) if _auto else False,
        on_updated=_refresh_dialog,
    )

    gui_hooks.sync_will_start.append(_safe(_auto.sync_will_start))
    gui_hooks.sync_did_finish.append(_safe(_auto.sync_did_finish))
    gui_hooks.state_did_change.append(_safe(_auto.state_did_change))
    gui_hooks.profile_did_open.append(_safe(_on_profile_open))
    gui_hooks.profile_will_close.append(_safe(_on_profile_close))
    gui_hooks.top_toolbar_did_init_links.append(_safe(_on_toolbar_init))

    settings_action = QAction("Jiten Sync…", mw)
    settings_action.triggered.connect(lambda _checked=False: _safe(open_settings)())
    mw.form.menuTools.addAction(settings_action)

    sync_action = QAction("Sync to Jiten now", mw)
    sync_action.triggered.connect(lambda _checked=False: _safe(_on_toolbar_sync)())
    mw.form.menuTools.addAction(sync_action)

    mw.addonManager.setConfigAction(ADDON, _safe(open_settings))
