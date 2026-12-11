#!/usr/bin/env python3
"""Runs the packaged add-on inside the REAL Anki app, headless, against a LOCAL Jiten API.

What it does:
  1. Builds a throwaway Anki data folder with one profile and a small deck.
  2. Installs dist/jiten_sync-<version>.ankiaddon with Anki's own add-on installer.
  3. Starts real Anki (offscreen, with its own temp folder so it never talks to a running Anki).
     A small driver add-on then exercises the add-on through the real app and writes results:
     catch-up push after profile open, manual sync, settings dialog, Anki's sync hooks, the closing
     sync being ignored, catch-up on reopen, and a clean shutdown.
  4. Reinstalls the package (like a GitHub update) and starts Anki again, checking that the API key,
     decks and sync state survived and nothing is re-sent.

    JITEN_TEST_ACCOUNT=account.json python3 anki-addon/tools/anki_gui_test.py

The account must be fresh and on a local API. Nothing outside the throwaway folder is touched.
"""

from __future__ import annotations

import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import types
import urllib.parse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_APP = None

DRIVER = r'''
import json, os, threading, time, traceback, urllib.request
import aqt.update
from aqt import mw, gui_hooks

# Anki's own "new version available" prompt is a modal dialog that headless Anki can't answer, and
# Anki before 24.11 has no setting to turn the check off; it is not part of what is tested here.
aqt.update.check_for_update = lambda *args, **kwargs: None

OUT = os.environ["JITEN_DRIVER_OUT"]
ACCT = json.load(open(os.environ["JITEN_DRIVER_ACCOUNT"]))
PHASE = os.environ["JITEN_DRIVER_PHASE"]
results = {"phase": PHASE, "steps": [], "errors": [], "done": False}
started = [False]


def save():
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=1)


def step(name, ok, detail=""):
    results["steps"].append([name, bool(ok), str(detail)])
    save()


def bail():
    results["errors"].append("watchdog: test took too long")
    save()
    os._exit(3)


watchdog = threading.Timer(240, bail)
watchdog.daemon = True
watchdog.start()


def api(path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(ACCT["api_base"] + path, data=data, method="POST" if data else "GET",
                                 headers={"X-Api-Key": ACCT["api_key"], "Content-Type": "application/json"})
    raw = urllib.request.urlopen(req, timeout=30).read()
    return json.loads(raw) if raw else None


def later(ms, fn):
    def run():
        try:
            fn()
        except Exception:
            results["errors"].append(traceback.format_exc())
            finish()
    mw.progress.single_shot(ms, run, False)


finished_pushes = [0]


def count_pushes():
    """Counts finished pushes by wrapping the add-on's own completion callback (finish times only
    have one-second precision, so two quick pushes can't be told apart by time)."""
    import jiten_sync.addon as A
    original = A._runner.on_finished

    def counted(result):
        finished_pushes[0] += 1
        original(result)
    A._runner.on_finished = counted


def wait_for_push(after, then, timeout=60):
    """Waits until more than `after` pushes have finished, then calls then(meta)."""
    import jiten_sync.addon as A
    start = time.time()

    def poll():
        meta = A._runner.status()
        if not A._runner.running and finished_pushes[0] > after:
            then(meta)
        elif time.time() - start > timeout:
            results["errors"].append(f"no push finished within {timeout}s (last: {meta})")
            finish()
        else:
            later(300, poll)
    poll()


def finish():
    results["done"] = True
    save()
    later(500, mw.unloadProfileAndExit)


def stamp():
    return finished_pushes[0]


def add_review(word):
    cid = mw.col.db.scalar("select c.id from cards c join notes n on n.id = c.nid where n.flds like ? and c.ord = 0",
                           word + "\x1f%")
    mw.col.db.execute("insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type)"
                      " values (?, ?, -1, 3, 10, 5, 2500, 4000, 1)", int(time.time() * 1000), cid)
    mw.col.db.execute("update cards set mod = mod + 1 where id = ?", cid)
    return cid


# ---- phase 1: fresh install --------------------------------------------------------------------

def phase1_start():
    # Something already on the Jiten account, so the preview offers a backup.
    hit = api("/api/user/vocabulary/resolve-words", {"pairs": [{"word": "電車", "reading": "でんしゃ"}], "parseWords": False})
    word = hit["resolved"][0]
    api("/api/srs/review", {"wordId": word["wordId"], "readingIndex": word["readingIndex"], "rating": 3})
    # The catch-up push fires 5 s after profile open; nothing else has run yet.
    wait_for_push(0, phase1_catch_up)


def phase1_catch_up(meta):
    step("automatic first sync waits for the user to check it", meta.get("error_kind") == "confirm",
         f"kind={meta.get('error_kind')} sent={meta.get('cards_sent')}")
    step("nothing sent before the user confirmed", len(api("/api/user/vocabulary/cards")) == 1)
    import jiten_sync.addon as A
    from aqt.qt import QFileDialog
    results["backup_path"] = os.path.join(os.path.dirname(OUT), "backup.json")
    QFileDialog.getSaveFileName = staticmethod(lambda *a, **k: (results["backup_path"], ""))
    before = stamp()
    results["first_stamp"] = before
    A.sync_now(False)
    later(500, lambda: find_preview(0))


def find_preview(tries):
    from aqt.qt import QApplication
    from jiten_sync.ui import PreviewDialog
    dialogs = [w for w in QApplication.topLevelWidgets() if isinstance(w, PreviewDialog) and w.isVisible()]
    if not dialogs:
        if tries > 60:
            step("preview dialog appears for the first manual sync", False, "no dialog")
            return finish()
        return later(500, lambda: find_preview(tries + 1))
    d = dialogs[0]
    p = d.p
    step("preview dialog appears for the first manual sync", True)
    step("preview: 4 cards, all new on Jiten, 1 card already on the account, 1 shared note",
         (p.cards_to_send, p.new_on_jiten, p.jiten_cards, p.shared) == (4, 4, 1, 1),
         f"{(p.cards_to_send, p.new_on_jiten, p.jiten_cards, p.shared)}")
    step("preview offers a backup", d.backup_box is not None)
    d.adjustSize()
    d.grab().save(os.path.join(os.path.dirname(OUT), "preview.png"))
    d.backup_button.click()
    later(500, lambda: wait_backup(d, 0))


def wait_backup(d, tries):
    if not d.backed_up:
        if tries > 60:
            step("backup downloaded", False, d.backup_status.text())
            return finish()
        return later(500, lambda: wait_backup(d, tries + 1))
    data = json.load(open(results["backup_path"], encoding="utf-8"))
    step("backup downloaded and holds the account's card", len(data.get("cards") or []) == 1,
         f"{len(data.get('cards') or [])} cards")
    d._start()
    wait_for_push(results["first_stamp"], phase1_after_confirm)


def phase1_after_confirm(meta):
    step("confirmed first sync: ok, 4 cards sent, 1 note sharing a Jiten word",
         meta.get("ok") and meta.get("cards_sent") == 4 and meta.get("shared_cards") == 1,
         f"ok={meta.get('ok')} sent={meta.get('cards_sent')} shared={meta.get('shared_cards')} err={meta.get('error')}")
    step("server has the 4 cards plus the one already there", len(api("/api/user/vocabulary/cards")) == 5)
    import jiten_sync.addon as A
    before = stamp()
    A.sync_now(False)
    wait_for_push(before, phase1_manual)


def phase1_manual(meta):
    step("manual sync with nothing new: ok, sends nothing", meta.get("ok") and meta.get("cards_sent") == 0,
         f"sent={meta.get('cards_sent')} err={meta.get('error')}")
    import jiten_sync.addon as A
    # A manual full resync shows a progress window and makes network requests (matching words, then
    # sending). Only the two collection reads (scan, one chunk) may mark the backend busy, which is
    # what greys out the Browser; the requests must not.
    results["blocks"] = 0

    def on_block():
        results["blocks"] += 1

    results["block_hook"] = on_block
    gui_hooks.backend_will_block.append(on_block)
    before = stamp()
    A.sync_now(True)
    wait_for_push(before, phase1_full)


def phase1_full(meta):
    gui_hooks.backend_will_block.remove(results.pop("block_hook"))
    step("manual full resync with a progress window: ok, sends 4", meta.get("ok") and meta.get("cards_sent") == 4,
         f"sent={meta.get('cards_sent')} err={meta.get('error')}")
    step("network steps don't block the Browser", results["blocks"] == 2,
         f"backend marked busy {results['blocks']} times")
    import jiten_sync.addon as A
    A.open_settings()
    dialog = A._dialog
    step("settings dialog opens", dialog is not None and dialog.isVisible())
    text = dialog.status_label.text() if dialog else ""
    step("settings dialog shows the last sync", "finished" in text, text[:120])
    step("settings dialog lists the deck", dialog is not None and dialog.deck_list.count() == 1)
    dialog.close()
    later(300, phase1_hook_sync)


def phase1_hook_sync():
    import jiten_sync.addon as A
    step("settings dialog closed cleanly", A._dialog is None)
    add_review("犬")
    before = stamp()
    gui_hooks.sync_will_start()
    gui_hooks.sync_did_finish()  # what Anki fires when its own sync completes
    wait_for_push(before, phase1_after_hook)


def phase1_after_hook(meta):
    step("push after Anki's sync hook: automatic, 1 card", meta.get("ok") and meta.get("automatic") and meta.get("cards_sent") == 1,
         f"sent={meta.get('cards_sent')}")
    # A cancelled close: profile_will_close fires, then the Add window's "discard?" question is
    # answered no. Anki stays open with its window enabled; the next Anki sync must push again.
    gui_hooks.profile_will_close()
    add_review("学校")
    before = stamp()
    gui_hooks.sync_will_start()
    gui_hooks.sync_did_finish()
    wait_for_push(before, phase1_after_cancelled_close)


def phase1_after_cancelled_close(meta):
    step("push after a cancelled close: Anki sync still triggers", meta.get("ok") and meta.get("cards_sent") == 1,
         f"sent={meta.get('cards_sent')}")
    # A real close, in Anki's order (aqt/main.py unloadProfile/unloadCollection): profile_will_close,
    # windows close, the main window is disabled, then the closing sync. That sync must not push.
    gui_hooks.profile_will_close()
    add_review("猫")
    before = stamp()
    mw.setEnabled(False)
    gui_hooks.sync_will_start()
    gui_hooks.sync_did_finish()
    results["closing_stamp"] = before
    later(3000, phase1_after_close)


def phase1_after_close():
    import jiten_sync.addon as A
    step("no push during Anki's closing sync", stamp() == results["closing_stamp"] and not A._runner.running)
    before = stamp()
    mw.setEnabled(True)           # what loading a collection does (_loadCollection)
    gui_hooks.profile_did_open()  # reopening the profile: the pending 猫 review goes out
    wait_for_push(before, phase1_reopen)


def phase1_reopen(meta):
    step("catch-up after reopen sends the pending card", meta.get("ok") and meta.get("cards_sent") == 1,
         f"sent={meta.get('cards_sent')}")
    finish()


# ---- phase 2: after reinstalling the package (an update) ---------------------------------------

def phase2_start():
    import jiten_sync.addon as A
    settings = A.load_settings()
    step("API key kept across reinstall", settings.api_key == ACCT["api_key"])
    step("deck configuration kept across reinstall", len(settings.decks) == 1)
    wait_for_push(0, phase2_catch_up)


def phase2_catch_up(meta):
    step("sync state kept: catch-up after reinstall sends nothing", meta.get("ok") and meta.get("cards_sent") == 0,
         f"sent={meta.get('cards_sent')} err={meta.get('error')}")
    finish()


def on_open():
    if started[0]:
        return
    started[0] = True
    count_pushes()  # before the add-on's own catch-up push fires 5 s after open
    later(500, phase1_start if PHASE == "1" else phase2_start)


gui_hooks.profile_did_open.append(on_open)
'''


def prepare(base: str, package: str, account: dict) -> str:
    """Creates the profile, the deck and the add-on install. Returns the profile name."""
    global _APP
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from aqt.qt import QAction, QApplication
    _APP = QApplication.instance() or QApplication([])  # keep a reference, or Qt objects crash
    from aqt.profiles import ProfileManager
    from aqt.addons import AddonManager

    pm = ProfileManager(ProfileManager.get_created_base_folder(base))
    pm.setupMeta()
    pm.meta["defaultLang"] = "en_US"  # normally chosen on Anki's first run, which this setup skips
    pm.create("Test")
    pm.openProfile("Test")
    collection_path = pm.collectionPath()
    from anki.collection import Collection
    col = Collection(collection_path)
    model = col.models.new("JP Vocab")
    for name in ("Word", "Reading", "Meaning"):
        col.models.add_field(model, col.models.new_field(name))
    t = col.models.new_template("Recognition")
    t["qfmt"], t["afmt"] = "{{Word}}", "{{Meaning}}"
    col.models.add_template(model, t)
    col.models.add(model)
    model = col.models.by_name("JP Vocab")
    deck = col.decks.id("Driver Deck")
    now_ms, seq = int(time.time() * 1000), 0
    for word, reading, reviews in (("猫", "ねこ", 3), ("犬", "いぬ", 2), ("学校", "がっこう", 4),
                                   ("九", "きゅう", 2), ("九", "く", 3)):
        note = col.new_note(model)
        note["Word"], note["Reading"], note["Meaning"] = word, reading, "m"
        col.add_note(note, deck)
        cid = note.cards()[0].id
        col.db.execute("update cards set type=2, queue=2, due=?, ivl=10, factor=2500, reps=?, mod=? where id=?",
                       col.sched.today + 7, reviews, int(time.time()), cid)
        for k in range(reviews):
            seq += 1
            col.db.execute("insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type)"
                           " values (?, ?, -1, 3, 10, 5, 2500, 4000, 1)", now_ms - (k + 1) * 86_400_000 - seq, cid)
    col.close()
    pm.save()

    fake_mw = types.SimpleNamespace(pm=pm, form=types.SimpleNamespace(actionAdd_ons=QAction()))
    manager = AddonManager(fake_mw)
    result = manager.install(package)
    if type(result).__name__ != "InstallOk":
        sys.exit(f"Anki's installer refused the package: {result}")
    manager.writeConfig("jiten_sync", {
        "api_key": account["api_key"], "api_base": account["api_base"], "parse_words": False,
        "auto_sync": True,
        "decks": [{"deck_id": deck, "deck_name": "Driver Deck", "note_types": {str(model["id"]): {
            "name": "JP Vocab", "word_field": "Word", "reading_field": "Reading",
            "template_ord": 0, "template_name": "Recognition"}}}],
    })
    driver_dir = os.path.join(pm.addonFolder(), "zz_jiten_driver")
    os.makedirs(driver_dir, exist_ok=True)
    with open(os.path.join(driver_dir, "__init__.py"), "w", encoding="utf-8") as f:
        f.write(DRIVER)
    return "Test"


def reinstall(base: str, package: str) -> None:
    from aqt.qt import QAction
    from aqt.profiles import ProfileManager
    from aqt.addons import AddonManager
    pm = ProfileManager(ProfileManager.get_created_base_folder(base))
    pm.setupMeta()
    manager = AddonManager(types.SimpleNamespace(pm=pm, form=types.SimpleNamespace(actionAdd_ons=QAction())))
    result = manager.install(package)
    if type(result).__name__ != "InstallOk":
        sys.exit(f"Reinstall refused: {result}")


def run_anki(base: str, private_tmp: str, out: str, account_path: str, phase: str) -> tuple[int, str]:
    env = dict(os.environ, TMPDIR=private_tmp, QT_QPA_PLATFORM="offscreen", JITEN_DRIVER_OUT=out,
               JITEN_DRIVER_ACCOUNT=account_path, JITEN_DRIVER_PHASE=phase)
    anki = shutil.which("anki") or "/usr/bin/anki"
    proc = subprocess.run([sys.executable, anki, "-b", base, "-p", "Test"], env=env, capture_output=True,
                          text=True, timeout=300)
    return proc.returncode, proc.stdout + proc.stderr


def report(phase: str, out: str, code: int, output: str, base: str) -> bool:
    results = json.load(open(out, encoding="utf-8")) if os.path.exists(out) else {"steps": [], "errors": ["no results"]}
    print(f"\n=== Phase {phase} (Anki exit code {code}) ===")
    ok = True
    for name, passed, detail in results["steps"]:
        print(f"  {'PASS' if passed else 'FAIL'}  {name}" + (f"  ({detail})" if detail and not passed else ""))
        ok &= passed
    for error in results["errors"]:
        print(f"  ERROR  {error.strip()}")
        ok = False
    if not results.get("done"):
        print("  FAIL  driver did not finish")
        ok = False
    tracebacks = [line for line in output.splitlines() if "Traceback" in line or "Error" in line and "pip_system_certs" not in line]
    for log in glob.glob(os.path.join(base, "logs", "**", "*.log"), recursive=True):
        text = open(log, encoding="utf-8", errors="replace").read()
        if "jiten_sync" in text and "Traceback" in text:
            tracebacks.append(f"traceback mentioning jiten_sync in {os.path.relpath(log, base)}")
    print(f"  {'PASS' if not tracebacks else 'FAIL'}  no errors or tracebacks from Anki" +
          ("" if not tracebacks else f"  ({tracebacks[:3]})"))
    print(f"  {'PASS' if code == 0 else 'FAIL'}  Anki shut down cleanly")
    return ok and not tracebacks and code == 0


def main() -> int:
    account_path = os.environ["JITEN_TEST_ACCOUNT"]
    account = json.load(open(account_path))
    if urllib.parse.urlparse(account["api_base"]).hostname not in ("localhost", "127.0.0.1"):
        sys.exit("local only")
    packages = sorted(glob.glob(os.path.join(ROOT, "dist", "jiten_sync-*.ankiaddon")))
    if not packages:
        sys.exit("Build the package first: python3 anki-addon/tools/build_ankiaddon.py")
    package = packages[-1]

    work = tempfile.mkdtemp(prefix="jiten-anki-gui-")
    base, private_tmp = os.path.join(work, "base"), os.path.join(work, "tmp")
    os.makedirs(private_tmp)
    print(f"Throwaway Anki folder: {work}\nPackage: {os.path.basename(package)}")
    prepare(base, package, account)

    out1 = os.path.join(work, "phase1.json")
    code, output = run_anki(base, private_tmp, out1, account_path, "1")
    ok1 = report("1: fresh install", out1, code, output, base)

    reinstall(base, package)
    out2 = os.path.join(work, "phase2.json")
    code, output = run_anki(base, private_tmp, out2, account_path, "2")
    ok2 = report("2: after reinstalling (update)", out2, code, output, base)

    print(f"\n{'ALL PASSED' if ok1 and ok2 else 'SOME CHECKS FAILED'}  (logs in {work})")
    return 0 if ok1 and ok2 else 1


if __name__ == "__main__":
    sys.exit(main())
