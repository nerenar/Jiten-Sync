#!/usr/bin/env python3
"""Safety scenarios for the add-on against a LOCAL Jiten. Each scenario uses its own fresh account.

    python3 anki-addon/tools/safety_local.py <accounts-dir> [scenario ...]

<accounts-dir> holds fresh local account files (*.json, as for e2e_local.py). Each scenario takes one
and renames it to *.used, so an account is never reused. With no scenario names, all of them run.
"""

from __future__ import annotations

import glob
import os
import sys
import threading
import time
from collections import Counter
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from harness import (DAY_MS, AnkiFixture, Api, Checks, Syncer, deck, load_account, parse_ts,  # noqa: E402
                     rated_iso, same_instant, summary)

from jiten_sync import collect  # noqa: E402

FSRS6_DEFAULTS = ("0.212, 1.2931, 2.3065, 8.2956, 6.4133, 0.8334, 3.0194, 0.001, 1.8722, 0.1666, 0.796, "
                  "1.4835, 0.0614, 0.2629, 1.6483, 0.6014, 1.8729, 0.5425, 0.0912, 0.0658, 0.1542")


class Accounts:
    def __init__(self, directory: str):
        self.directory = directory

    def take(self) -> dict:
        files = sorted(glob.glob(os.path.join(self.directory, "*.json")))
        if not files:
            sys.exit("Out of fresh accounts.")
        path = files[0]
        account = load_account(path)
        os.rename(path, path + ".used")
        if Api(account).cards():
            sys.exit(f"{path} already has cards; use fresh accounts.")
        return account


# --------------------------------------------------------------------------------------------------
# 1. Anki is never changed

def scenario_anki_untouched(accounts: Accounts, check: Checks) -> None:
    account = accounts.take()
    fx = AnkiFixture()
    model = fx.note_type("Vocab", ["Word", "Reading", "Meaning"], "{{Word}}",
                         extra_templates=[("Reverse", "{{Meaning}}", "{{Word}}")])
    d = fx.col.decks.id("Untouched")
    filtered_src = []
    for i, (w, r) in enumerate([("猫", "ねこ"), ("犬", "いぬ"), ("学校", "がっこう"), ("食べる", "たべる"),
                                ("先生", "せんせい"), ("水", "みず"), ("本", "ほん")]):
        cids = fx.add(model, d, {"Word": w, "Reading": r, "Meaning": "m"})
        fx.make_review(cids[0], (20 + i, 5), 7)
        fx.make_review(cids[1], (19, 4), 3)
        filtered_src.append(cids[0])
    fx.col.db.execute("update cards set queue=-1 where id=?", filtered_src[0])   # suspended
    fx.col.db.execute("update cards set queue=-2 where id=?", filtered_src[1])   # buried
    fx.col.db.execute("update cards set type=1, queue=1, due=?, ivl=0 where id=?", int(time.time()) + 600,
                      filtered_src[2])                                           # learning
    fid = fx.col.decks.new_filtered("Cram")
    conf = fx.col.decks.get(fid)
    conf["terms"] = [["deck:Untouched card:1 is:review", 2, 0]]
    fx.col.decks.save(conf)
    fx.col.sched.rebuild_filtered_deck(fid)
    before = fx.dump()
    undo_before = fx.col.undo_status()
    s = Syncer(fx, account, [deck(d, "Untouched", model, "Word", "Reading")])
    r1 = s.sync()
    r2 = s.sync()
    r3 = s.sync(full=True)
    check("anki-untouched: syncs succeeded", r1.ok and r2.ok and r3.ok, f"{r1.error} {r2.error} {r3.error}")
    check("anki-untouched: cards were really sent", r1.cards_sent >= 4, f"sent={r1.cards_sent}")
    after = fx.dump()
    changed = [t for t in before if before[t] != after.get(t)]
    check("anki-untouched: every table identical after three syncs", not changed, f"changed: {changed}")
    check("anki-untouched: nothing added to Anki's undo history", fx.col.undo_status() == undo_before)
    fx.close()


# --------------------------------------------------------------------------------------------------
# 2. Field formats from popular note types: a note must land on the intended word or on nothing

FIELD_CASES = [
    # (label, word field value, reading field value, intended word, intended reading)
    ("plain", "食べる", "たべる", "食べる", "たべる"),
    ("furigana syntax", "食[た]べる", "食[た]べる", "食べる", "たべる"),
    ("furigana with segment spaces", "食[た]べ 物[もの]", "食[た]べ 物[もの]", "食べ物", "たべもの"),
    ("HTML ruby", "<ruby>食<rt>た</rt></ruby>べる", "<ruby>食<rt>た</rt></ruby>べる", "食べる", "たべる"),
    ("HTML ruby with rp", "<ruby>猫<rp>(</rp><rt>ねこ</rt><rp>)</rp></ruby>", "ねこ", "猫", "ねこ"),
    ("audio tag before", "[sound:taberu.mp3]食べる", "たべる", "食べる", "たべる"),
    ("audio tag after", "食べる[sound:taberu.mp3]", "たべる", "食べる", "たべる"),
    ("audio in reading", "食べる", "たべる[sound:x.mp3]", "食べる", "たべる"),
    ("image", '<img src="taberu.jpg">食べる', "たべる", "食べる", "たべる"),
    ("div and br", "<div>食べる</div><br>", "<div>たべる</div>", "食べる", "たべる"),
    ("bold part", "<b>食</b>べる", "たべる", "食べる", "たべる"),
    ("nbsp", "&nbsp;食べる&nbsp;", "たべる", "食べる", "たべる"),
    ("ideographic space", "　食べる　", "たべる", "食べる", "たべる"),
    ("katakana reading", "猫", "ネコ", "猫", "ねこ"),
    ("katakana word", "パーティー", "ぱーてぃー", "パーティー", "ぱーてぃー"),
    ("two words", "食べる、食う", "たべる、くう", None, None),
    ("cloze", "{{c1::食べる}}", "たべる", None, None),
    ("reading in parentheses", "食べる (たべる)", "", None, None),
    ("する in parentheses", "勉強(する)", "べんきょう", None, None),
    ("quoted", "「食べる」", "たべる", None, None),
    ("Migaku pitch suffix", "食べる[たべる;h,2]", "食べる[たべる;h,2]", "食べる", "たべる"),
    ("Migaku inline", "食[た]べる;h", "食[た]べる;h", "食べる", "たべる"),
    ("English (wrong field)", "to eat", "", None, None),
]

NOTE_TYPES = [
    # Field layouts of common Japanese note types: (name, fields, word field, reading field)
    ("Core 2k/6k", ["Vocabulary-Kanji", "Vocabulary-Furigana", "Vocabulary-Kana", "Vocabulary-English"],
     "Vocabulary-Kanji", "Vocabulary-Kana"),
    ("Kaishi 1.5k", ["Word", "Word Reading", "Word Furigana", "Word Meaning"], "Word", "Word Reading"),
    ("Lapis", ["Expression", "ExpressionFurigana", "ExpressionReading", "MainDefinition"], "Expression",
     "ExpressionReading"),
    ("JPMN", ["Key", "Word", "WordReading", "PrimaryDefinition"], "Word", "WordReading"),
    ("Yomitan default", ["Expression", "Reading", "Furigana", "Glossary"], "Expression", "Reading"),
    ("Migaku", ["Word", "Target Word", "Definitions"], "Word", "Word"),
]


def scenario_field_formats(accounts: Accounts, check: Checks) -> None:
    account = accounts.take()
    api = Api(account)
    fx = AnkiFixture()
    decks_conf = []
    expected: dict[int, tuple[int, int] | None] = {}
    labels: dict[int, str] = {}
    intended_pairs = sorted({(c[3], c[4]) for c in FIELD_CASES if c[3]})
    intended = api.resolve_many(intended_pairs)
    for name, fields, word_field, reading_field in NOTE_TYPES:
        model = fx.note_type(name, fields, "{{" + word_field + "}}")
        d = fx.col.decks.id(f"Fmt::{name}")
        decks_conf.append(deck(d, name, model, word_field, reading_field if reading_field != word_field else ""))
        for i, (label, wv, rv, iw, ir) in enumerate(FIELD_CASES):
            values = {word_field: wv}
            if reading_field != word_field:
                values[reading_field] = rv
            cid = fx.add(model, d, values)[0]
            fx.make_review(cid, (12, 3), 5)
            expected[cid] = intended[(iw, ir)] if iw else None
            labels[cid] = f"{name} / {label}"
    settings_scan = collect.scan(fx.col, Syncer(fx, account, decks_conf).settings)
    derived = api.resolve_many(sorted(set(settings_scan.texts.values())))
    wrong, unmatched_ok, matched_ok, missed = [], 0, 0, []
    for cid, want in expected.items():
        text = settings_scan.texts.get(cid)
        got = derived.get(text) if text else None
        if got is None:
            if want is None:
                unmatched_ok += 1
            else:
                missed.append(f"{labels[cid]} → {text}")
        elif got == want:
            matched_ok += 1
        else:
            wrong.append(f"{labels[cid]} → {text} → {got}, wanted {want}")
    check("field-formats: no note lands on a different word", not wrong, "; ".join(wrong[:8]))
    check(f"field-formats: {matched_ok} notes matched as intended", matched_ok > 0)
    if missed:
        check.note(f"{len(missed)} notes with a readable word went unmatched (safe, reported to the user): "
                   + "; ".join(sorted(set(m.split(' / ', 1)[1] for m in missed))[:10]))
    # A real sync must create cards only on intended words.
    s = Syncer(fx, account, decks_conf)
    result = s.sync()
    check("field-formats: sync ok", result.ok, result.error)
    stray = set(api.cards()) - {k for k in expected.values() if k}
    check("field-formats: no card on any unintended word", not stray, f"stray: {sorted(stray)[:5]}")
    fx.close()


# --------------------------------------------------------------------------------------------------
# 3. A wrong field picked as the word, with and without "parse words"

SENTENCES = ["猫が好きです。", "昨日は学校に行きませんでした。", "この本を読んでください。", "水を飲みたい。",
             "先生に聞いてみます。", "電車で会社に行く。"]


def scenario_wrong_field(accounts: Accounts, check: Checks) -> None:
    for parse in (False, True):
        account = accounts.take()
        api = Api(account)
        fx = AnkiFixture()
        model = fx.note_type("Sentence", ["Word", "Sentence", "Meaning"], "{{Sentence}}")
        d = fx.col.decks.id("Mined")
        for i, sentence in enumerate(SENTENCES):
            cid = fx.add(model, d, {"Word": "x", "Sentence": sentence, "Meaning": "an English gloss"})[0]
            fx.make_review(cid, (10, 2), 4)
        for field in ("Meaning", "Sentence"):
            s = Syncer(fx, account, [deck(d, "Mined", model, field)], parse_words=parse,
                       state_path=os.path.join(fx.dir, f"state-{field}.sqlite"))
            result = s.sync()
            cards = api.cards()
            label = f"wrong-field ({field} as word, parse {'on' if parse else 'off'})"
            check(f"{label}: sync ok", result.ok, result.error)
            check.note(f"{label}: {len(cards)} Jiten cards now exist, {len(result.unmatched_words)} unmatched")
            if field == "Meaning":
                check(f"{label}: English creates no cards", not cards, f"{len(cards)} cards")
            elif not parse:
                check(f"{label}: sentences create no cards without parsing", not cards, f"{len(cards)} cards")
            else:
                words = sorted(c.get("wordText", "") for c in cards.values())
                check.note(f"{label}: cards created on {words}")
                check(f"{label}: at most one card per sentence", len(cards) <= len(SENTENCES), f"{len(cards)} cards")
        fx.close()


# --------------------------------------------------------------------------------------------------
# 4. Homographs: the reading decides which Jiten card is touched

HOMOGRAPHS = [("生", "なま"), ("生", "せい"), ("上手", "じょうず"), ("上手", "うわて"), ("人気", "にんき"),
              ("人気", "ひとけ"), ("一日", "ついたち"), ("一日", "いちにち"), ("今日", "きょう"),
              ("今日", "こんにち"), ("大家", "おおや"), ("大家", "たいか"), ("辛い", "からい"), ("辛い", "つらい")]


def scenario_homographs(accounts: Accounts, check: Checks) -> None:
    account = accounts.take()
    api = Api(account)
    fx = AnkiFixture()
    model = fx.note_type("Vocab", ["Word", "Reading"], "{{Word}}")
    want = api.resolve_many(HOMOGRAPHS)
    resolvable = {p: k for p, k in want.items() if k}
    check.note(f"homographs: {len(resolvable)}/{len(HOMOGRAPHS)} word+reading pairs exist on Jiten")
    decks_conf = []
    by_pair = {}
    for i, (w, r) in enumerate(HOMOGRAPHS):
        d = fx.col.decks.id(f"H{i}")   # one deck each so dedupe never folds two readings together
        cid = fx.add(model, d, {"Word": w, "Reading": r})[0]
        fx.make_review(cid, (9, 1), 6)
        decks_conf.append(deck(d, f"H{i}", model, "Word", "Reading"))
        by_pair[(w, r)] = cid
    result = Syncer(fx, account, decks_conf).sync()
    check("homographs: sync ok", result.ok, result.error)
    cards = api.cards()
    stray = set(cards) - set(resolvable.values())
    check("homographs: no card on a reading the deck doesn't teach", not stray,
          f"{[(cards[k]['wordText'], k) for k in stray]}")
    same_word = Counter(k for k in resolvable.values())
    folded = [p for p, k in resolvable.items() if same_word[k] > 1]
    if folded:
        check.note(f"homographs: Jiten has one card for {sorted(set(w for w, _ in folded))}; the add-on sends one "
                   "note for it (deck order decides)")
    fx.close()


# --------------------------------------------------------------------------------------------------
# 5. Studying the same words on Jiten and in Anki, on FSRS-6 and FSRS-7 Jiten accounts

def _plausible(card: dict) -> bool:
    s, d = card.get("stability"), card.get("difficulty")
    return (s is not None and d is not None and 0 < s < 100_000 and 1 <= d <= 10
            and card.get("state") in (1, 2, 3))


def scenario_mixed_use(accounts: Accounts, check: Checks) -> None:
    for version in ("FSRS-7", "FSRS-6"):
        account = accounts.take()
        api = Api(account)
        if version == "FSRS-6":
            api.call("PUT", "/api/srs/settings", {"parameters": FSRS6_DEFAULTS})
        got_version = api.call("GET", "/api/srs/settings").get("version")
        check(f"mixed {version}: account uses {version}", str(got_version) == version[-1], f"version={got_version}")
        fx = AnkiFixture()
        model = fx.note_type("Vocab", ["Word", "Reading"], "{{Word}}")
        d = fx.col.decks.id("Mixed")
        words = [("猫", "ねこ"), ("犬", "いぬ"), ("学校", "がっこう"), ("先生", "せんせい")]
        keys = api.resolve_many(words)
        cid = {}
        for w, r in words:
            cid[w] = fx.add(model, d, {"Word": w, "Reading": r})[0]
            fx.make_review(cid[w], (30, 10), 10)
        s = Syncer(fx, account, [deck(d, "Mixed", model, "Word", "Reading")])
        tag = f"mixed {version}"

        check(f"{tag}: first sync ok", s.sync().ok)
        k = {w: keys[(w, r)] for w, r in words}

        # Jiten review, then nothing new in Anki: Jiten's schedule stays.
        api.review(k["猫"], 3)
        neko_after_jiten = api.cards()[k["猫"]]
        r = s.sync()
        check(f"{tag}: sync with no Anki change sends nothing", r.ok and r.cards_sent == 0, f"sent={r.cards_sent}")
        check(f"{tag}: Jiten's newer review keeps its schedule", api.cards()[k["猫"]]["due"] == neko_after_jiten["due"])

        # Newer Anki review: Anki's schedule wins and all four reviews are kept once.
        time.sleep(1.5)
        fx.revlog(cid["猫"], int(time.time() * 1000))
        fx.set_due(cid["猫"], 20)
        r = s.sync()
        neko = api.cards()[k["猫"]]
        hist = api.history(k["猫"])
        check(f"{tag}: newer Anki review sent", r.ok and r.cards_sent == 1, f"sent={r.cards_sent}")
        check(f"{tag}: 猫 has 2 old Anki + 1 Jiten + 1 new Anki review, each once",
              len(hist) == 4 and len({h['reviewDateTime'] for h in hist}) == 4, f"{len(hist)} reviews")
        due_date = parse_ts(neko["due"]).astimezone().date()
        expected = datetime.fromtimestamp(fx.col.sched.day_cutoff - 86_400).date() + timedelta(days=20)
        check(f"{tag}: 猫 due is Anki's", due_date == expected, f"{due_date} vs {expected}")
        check(f"{tag}: 猫 memory state plausible", _plausible(neko), str({x: neko.get(x) for x in ('stability', 'difficulty', 'state')}))

        # Jiten review, then an OLDER Anki review syncs in (phone): Jiten's schedule stays, review added.
        api.review(k["犬"], 3)
        inu_after_jiten = api.cards()[k["犬"]]
        fx.revlog(cid["犬"], int(time.time() * 1000) - 3_600_000)
        r = s.sync()
        inu = api.cards()[k["犬"]]
        check(f"{tag}: older phone review sent", r.ok and r.cards_sent == 1)
        check(f"{tag}: 犬 keeps Jiten's schedule", inu["due"] == inu_after_jiten["due"],
              f"{inu['due']} vs {inu_after_jiten['due']}")
        check(f"{tag}: 犬 has all 4 reviews", len(api.history(k["犬"])) == 4)

        # Lapse in Anki (Again) on a newer review: state and memory stay sane.
        time.sleep(1.1)
        fx.revlog(cid["学校"], int(time.time() * 1000), ease=1, rtype=1)
        fx.col.db.execute("update cards set type=3, queue=1, due=?, lapses=1, mod=mod+1 where id=?",
                          int(time.time()) + 600, cid["学校"])
        r = s.sync()
        gakkou = api.cards()[k["学校"]]
        check(f"{tag}: lapse sent", r.ok and r.cards_sent == 1)
        check(f"{tag}: lapsed card is in (re)learning on Jiten", gakkou["state"] in (1, 3), f"state={gakkou['state']}")
        check(f"{tag}: lapsed card memory state plausible", _plausible(gakkou))

        # A full resync changes nothing.
        before = {key: (c["due"], c["state"], round(c["stability"], 6)) for key, c in api.cards().items()}
        logs_before = {key: len(api.history(key)) for key in before}
        r = s.sync(full=True)
        after = {key: (c["due"], c["state"], round(c["stability"], 6)) for key, c in api.cards().items()}
        check(f"{tag}: full resync ok", r.ok, r.error)
        check(f"{tag}: full resync changes no schedule", before == after,
              str({key: (before.get(key), after.get(key)) for key in after if before.get(key) != after.get(key)}))
        check(f"{tag}: full resync adds no review", logs_before == {key: len(api.history(key)) for key in after})
        fx.close()


# --------------------------------------------------------------------------------------------------
# 6. Two computers syncing the same account, at the same moment and one of them out of date

def scenario_two_installs(accounts: Accounts, check: Checks) -> None:
    import shutil
    account = accounts.take()
    api = Api(account)
    a = AnkiFixture(prefix="jiten-twoA-")
    model = a.note_type("Vocab", ["Word", "Reading"], "{{Word}}")
    d = a.col.decks.id("Shared")
    pairs = [line.split("\t")[:2] for line in open(WORDS_FILE, encoding="utf-8").read().splitlines()[1000:1060]]
    for i, (w, r) in enumerate(pairs):
        c = a.add(model, d, {"Word": w, "Reading": r})[0]
        a.make_review(c, (40 - i % 30, 12, 3), 5 + i % 20)
    a.col.close()
    b_dir = os.path.join(os.path.dirname(a.dir), os.path.basename(a.dir) + "-B")
    os.makedirs(b_dir)
    shutil.copy(a.path, os.path.join(b_dir, "collection.anki2"))
    a = _reopen(a.path)
    b = _reopen(os.path.join(b_dir, "collection.anki2"))
    model = a.col.models.by_name("Vocab")
    conf_a = [deck(d, "Shared", model, "Word", "Reading")]
    conf_b = [deck(d, "Shared", b.col.models.by_name("Vocab"), "Word", "Reading")]
    sa, sb = Syncer(a, account, conf_a, profile="A"), Syncer(b, account, conf_b, profile="B")

    def race():
        results = {}
        threads = [threading.Thread(target=lambda n=n, s=s: results.__setitem__(n, s.sync()))
                   for n, s in (("A", sa), ("B", sb))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return results

    first = race()
    errors = {n: r.error for n, r in first.items() if not r.ok}
    if errors:
        check.note(f"two-installs: simultaneous first sync errors (retried): {errors}")
        for n, s in (("A", sa), ("B", sb)):
            if not first[n].ok:
                check(f"two-installs: {n} retry ok", s.sync().ok)
    cards = api.cards()
    resolvable = {k for k in api.resolve_many([tuple(p) for p in pairs]).values() if k}
    check("two-installs: one Jiten card per word, no duplicates", set(cards) == resolvable,
          f"{len(cards)} cards vs {len(resolvable)} words")
    dupes = [k for k in cards if len({h['reviewDateTime'] for h in api.history(k)}) != len(api.history(k))]
    check("two-installs: no review stored twice after racing", not dupes, f"{len(dupes)} cards with duplicates")
    counts_ok = all(len(api.history(k)) == 3 for k in cards)
    check("two-installs: every card has exactly its 3 reviews", counts_ok)

    # The same new review on both computers (AnkiWeb synced), pushed at the same moment.
    now = int(time.time() * 1000)
    for fx in (a, b):
        for cidr in fx.col.db.list("select id from cards"):
            fx.revlog(cidr, now)
    second = race()
    for n, s in (("A", sa), ("B", sb)):
        if not second[n].ok:
            check.note(f"two-installs: second race {n} failed: {second[n].error}")
            s.sync()
    dupes = [k for k in cards if len({h['reviewDateTime'] for h in api.history(k)}) != len(api.history(k))]
    check("two-installs: racing the same new review stores it once", not dupes, f"{len(dupes)} cards")
    check("two-installs: every card now has 4 reviews", all(len(api.history(k)) == 4 for k in cards))

    # B falls behind: A gets a newer review and pushes; then B (without it) does a full resync.
    target = a.col.db.scalar("select id from cards order by id limit 1")
    time.sleep(1.1)
    a.revlog(target, int(time.time() * 1000))
    a.set_due(target, 45)
    sa.sync()
    key = next(k for k in cards if len(api.history(k)) == 5)
    after_a = api.cards()[key]
    rb = sb.sync(full=True)
    after_b = api.cards()[key]
    check("two-installs: out-of-date computer's full resync ok", rb.ok, rb.error)
    check("two-installs: out-of-date computer doesn't roll back the schedule", after_b["due"] == after_a["due"],
          f"{after_b['due']} vs {after_a['due']}")
    check("two-installs: out-of-date computer loses no review", len(api.history(key)) == 5)
    a.close()
    b.close()


def _reopen(path: str) -> AnkiFixture:
    fx = AnkiFixture.__new__(AnkiFixture)
    from anki.collection import Collection
    fx.dir, fx.path = os.path.dirname(path), path
    fx.col = Collection(path)
    fx.now_ms = int(time.time() * 1000)
    fx._seq = 0
    return fx


# --------------------------------------------------------------------------------------------------
# 7. A device whose clock is ahead

def scenario_clock_skew(accounts: Accounts, check: Checks) -> None:
    account = accounts.take()
    api = Api(account)
    fx = AnkiFixture()
    model = fx.note_type("Vocab", ["Word", "Reading"], "{{Word}}")
    d = fx.col.decks.id("Skew")
    c = fx.add(model, d, {"Word": "猫", "Reading": "ねこ"})[0]
    fx.make_review(c, (20, 5), 8)
    future = int(time.time() * 1000) + DAY_MS  # a phone whose clock is a day ahead
    fx.revlog(c, future)
    s = Syncer(fx, account, [deck(d, "Skew", model, "Word", "Reading")])
    r = s.sync()
    key = api.resolve("猫", "ねこ")
    check("clock-skew: sync with a future-dated review ok", r.ok, r.error)
    card = api.cards().get(key)
    hist = api.history(key) if card else []
    check.note(f"clock-skew: Jiten stored {len(hist)} reviews; last review {card and card['lastReview']}")
    future_stored = any(parse_ts(h["reviewDateTime"]).timestamp() > time.time() + 3600 for h in hist)
    check.note(f"clock-skew: future-dated review stored as future: {future_stored}")
    api.review(key, 3)  # the user then reviews on Jiten today
    after_jiten = api.cards()[key]
    check.note(f"clock-skew: after a Jiten review today, last review {after_jiten['lastReview']}, due {after_jiten['due']}")
    time.sleep(1.1)
    fx.revlog(c, int(time.time() * 1000))  # and in Anki, with a correct clock
    fx.set_due(c, 30)
    s.sync()
    final = api.cards()[key]
    check.note(f"clock-skew: after a correct-clock Anki review, due {final['due']} (Anki says +30 days)")
    check("clock-skew: card still has a sane memory state", _plausible(final))
    fx.close()


# --------------------------------------------------------------------------------------------------
# 8. Kana notes that Jiten folds into their kanji form, across re-sends

def scenario_kana_fold(accounts: Accounts, check: Checks) -> None:
    """Both kana and kanji notes are sent and Jiten decides whether to archive or keep the kana form:
    - Kanji has more reviews (食べる vs たべる): たべる is archived and stays archived across updates and resyncs.
    - Kana has more reviews (のむ vs 飲む): のむ stays live and keeps receiving updates.
    - Kana alone (ねこ): sent as usual."""
    account = accounts.take()
    api = Api(account)
    fx = AnkiFixture()
    model = fx.note_type("Vocab", ["Word", "Reading"], "{{Word}}")
    d = fx.col.decks.id("Kana")
    kanji = fx.add(model, d, {"Word": "食べる", "Reading": "たべる"})[0]
    fx.make_review(kanji, (30, 20, 10), 12)
    kana = fx.add(model, d, {"Word": "たべる", "Reading": "たべる"})[0]
    fx.make_review(kana, (15,), 6)
    fx.col.db.execute("update revlog set id = id + 137 where cid = ? and id = (select min(id) from revlog where cid = ?)",
                      kana, kana)
    kanji_less = fx.add(model, d, {"Word": "飲む", "Reading": "のむ"})[0]
    fx.make_review(kanji_less, (12,), 5)
    kana_more = fx.add(model, d, {"Word": "のむ", "Reading": "のむ"})[0]
    fx.make_review(kana_more, (40, 30, 20, 10), 14)
    lone = fx.add(model, d, {"Word": "ねこ", "Reading": "ねこ"})[0]  # kana word with no kanji note
    fx.make_review(lone, (9, 2), 5)
    s = Syncer(fx, account, [deck(d, "Kana", model, "Word", "Reading")])
    kanji_key = api.resolve("食べる", "たべる")
    kana_key = api.resolve("たべる", "たべる")
    nomu_kanji_key = api.resolve("飲む", "のむ")
    nomu_kana_key = api.resolve("のむ", "のむ")

    def state():
        cards = api.cards()
        arch = {(a["wordId"], a["readingIndex"]): a["reviewCount"] for a in api.archive()}
        return cards, arch, {k: len(api.history(k)) for k in cards}

    r = s.sync()
    cards, arch, counts = state()
    check("kana-fold: neither kana note is suppressed as shared", r.shared_cards == 0, f"{r.shared_cards}")
    check("kana-fold: kanji-dominated たべる is archived, not live",
          kanji_key in cards and kana_key not in cards and arch.get(kana_key) == 1,
          f"live={kana_key in cards} arch={arch.get(kana_key)}")
    check("kana-fold: kana-dominated のむ stays live alongside 飲む",
          nomu_kanji_key in cards and nomu_kana_key in cards and nomu_kana_key not in arch,
          f"live={(nomu_kanji_key in cards, nomu_kana_key in cards)} arch={arch.get(nomu_kana_key)}")
    check("kana-fold: the kanji card has exactly its own reviews", counts.get(kanji_key) == len(fx.rated_ms(kanji)),
          f"{counts.get(kanji_key)}")
    check("kana-fold: a kana word without a kanji note is sent as usual",
          any(c["wordText"] == "ねこ" or c["wordText"] == "猫" for c in cards.values()))
    time.sleep(1.1)
    fx.revlog(kana, int(time.time() * 1000))  # 2nd review on たべる (still fewer than 食べる's 3)
    fx.revlog(kana_more, int(time.time() * 1000))  # 5th review on live のむ
    r = s.sync()
    cards1, arch1, counts1 = state()
    check("kana-fold: reviewing archived たべる keeps it archived with updated review count",
          r.ok and kana_key not in cards1 and arch1.get(kana_key) == 2,
          f"live={kana_key in cards1} arch={arch1.get(kana_key)}")
    check("kana-fold: reviewing live のむ reaches Jiten (not dropped)",
          counts1.get(nomu_kana_key) == len(fx.rated_ms(kana_more)),
          f"{counts1.get(nomu_kana_key)} vs {len(fx.rated_ms(kana_more))}")
    time.sleep(1.1)
    fx.revlog(kanji, int(time.time() * 1000))
    fx.revlog(kana, int(time.time() * 1000) + 300)  # both on the same day: used to restore たべる
    s.sync()
    s.sync(full=True)
    cards2, arch2, counts2 = state()
    check("kana-fold: after reviewing both and a full resync, たべる stays archived with all its reviews",
          set(cards2) == set(cards) and arch2.get(kana_key) == len(fx.rated_ms(kana)),
          f"live={len(cards2)} vs {len(cards)}, arch={arch2.get(kana_key)} vs {len(fx.rated_ms(kana))}")
    check("kana-fold: the kanji card has every kanji review once", counts2.get(kanji_key) == len(fx.rated_ms(kanji)),
          f"{counts2.get(kanji_key)} vs {len(fx.rated_ms(kanji))}")
    check("kana-fold: live のむ still has every review once after full resync",
          counts2.get(nomu_kana_key) == len(fx.rated_ms(kana_more)),
          f"{counts2.get(nomu_kana_key)} vs {len(fx.rated_ms(kana_more))}")
    fx.close()


# --------------------------------------------------------------------------------------------------
# 9. Restore drill: does importing a Jiten backup undo a bad sync?

def scenario_restore_drill(accounts: Accounts, check: Checks) -> None:
    account = accounts.take()
    api = Api(account)
    words = [("猫", "ねこ"), ("犬", "いぬ"), ("学校", "がっこう"), ("先生", "せんせい"), ("水", "みず"),
             ("本", "ほん"), ("時間", "じかん"), ("電車", "でんしゃ")]
    keys = api.resolve_many(words)
    k = {w: keys[(w, r)] for w, r in words}
    for w in ("猫", "犬", "学校", "先生", "水"):
        api.review(k[w], 3)
    api.set_state(k["本"], "add")          # Mastered
    api.set_state(k["時間"], "blacklist")
    time.sleep(1.1)
    before = api.cards()
    logs_before = {key: len(api.history(key)) for key in before}
    backup = api.call("GET", "/api/user/vocabulary/export?includeWordText=true", raw=True)
    check("restore: backup downloaded", len(backup) > 100, f"{len(backup)} bytes")

    # A bad sync: Anki reviews newer than everything on Jiten, plus cards Jiten didn't have.
    fx = AnkiFixture()
    model = fx.note_type("Vocab", ["Word", "Reading"], "{{Word}}")
    d = fx.col.decks.id("Bad")
    for w, r in words + [("友達", "ともだち"), ("会社", "かいしゃ")]:
        c = fx.add(model, d, {"Word": w, "Reading": r})[0]
        fx.make_review(c, (50, 25), 2)
        fx.revlog(c, int(time.time() * 1000) + len(w))
    Syncer(fx, account, [deck(d, "Bad", model, "Word", "Reading")]).sync()
    damaged = api.cards()
    changed = [key for key in before if damaged[key]["due"] != before[key]["due"]]
    check.note(f"restore: the bad sync changed {len(changed)}/{len(before)} existing cards and added "
               f"{len(set(damaged) - set(before))}")

    import json as _json
    api.call("POST", "/api/user/vocabulary/import?overwrite=true", _json.loads(backup))
    restored = api.cards()
    # Backups keep times in whole seconds, so compare to the second.
    def matches(was: dict, now: dict) -> bool:
        return (now["state"] == was["state"] and same_instant(now["due"], was["due"])
                and same_instant(now["lastReview"], was["lastReview"])
                and (was["stability"] is None) == (now["stability"] is None)
                and (was["stability"] is None or abs(was["stability"] - now["stability"]) < 1e-6))

    same = [key for key in before if key in restored and matches(before[key], restored[key])]
    extra_cards = set(restored) - set(before)
    extra_logs = {key: len(api.history(key)) - logs_before[key] for key in before if key in restored}
    check("restore: every card's schedule, state and memory is back", len(same) == len(before),
          f"{len(same)}/{len(before)} restored; differing: {[key for key in before if key not in same]}")
    check("restore: the bad sync's review history is gone again", not any(extra_logs.values()),
          f"{sum(extra_logs.values())} extra reviews")
    check.note(f"restore: {len(extra_cards)} cards the bad sync created remain after the restore")
    fx.close()


# --------------------------------------------------------------------------------------------------
# 10. Someone who already used the site's Anki import, then installs the add-on

KANA_PAIRS = [("食べる", "たべる"), ("学校", "がっこう"), ("先生", "せんせい"), ("猫", "ねこ"), ("水", "みず"),
              ("時間", "じかん"), ("電車", "でんしゃ"), ("友達", "ともだち")]


def _wizard_payload(fx: AnkiFixture, cid: int, word: str, reading: str) -> dict:
    """What the site's AnkiConnect import sends for a card: review times to the millisecond, as
    JavaScript's toISOString writes them, with no same-second handling."""
    from jiten_sync import mapping
    card = collect._load_cards(fx.col, [cid])[0]
    rows = collect._load_revlog(fx.col, [cid]).get(cid, [])
    today, day_start = collect.anki_day(fx.col)
    payload = mapping.build_payload(card, word, reading, rows, None, today, day_start)
    rated = mapping.rated_reviews(rows)
    for log, r in zip(payload["ReviewLogs"], rated):
        log["ReviewDateTime"] = mapping._safe_iso(r.id / 1000)
    if rated:
        payload["Card"]["LastReview"] = mapping._safe_iso(rated[-1].id / 1000)
    return payload


def scenario_wizard_then_addon(accounts: Accounts, check: Checks) -> None:
    from jiten_sync.client import JitenClient
    account = accounts.take()
    api = Api(account)
    fx = AnkiFixture()
    model = fx.note_type("Vocab", ["Word", "Reading"], "{{Word}}")
    d = fx.col.decks.id("Wiz")
    notes = {}
    for i, (kanji, kana) in enumerate(KANA_PAIRS):
        k = fx.add(model, d, {"Word": kanji, "Reading": kana})[0]
        fx.make_review(k, (60, 30, 12, 4), 9)
        n = fx.add(model, d, {"Word": kana, "Reading": kana})[0]
        fx.make_review(n, (50, 20), 6)
        # Real review times fall anywhere within their second.
        for cid in (k, n):
            for rid in fx.col.db.list("select id from revlog where cid=?", cid):
                fx.col.db.execute("update revlog set id=? where id=?", rid - rid % 1000 + (rid * 7919 + i * 131) % 1000, rid)
        notes[kanji] = (k, n, kana)
    expected = {kanji: len(fx.rated_ms(k)) + len(fx.rated_ms(n)) for kanji, (k, n, _) in notes.items()}
    keys = {kanji: api.resolve(kanji, kana) for kanji, (_, _, kana) in notes.items()}

    def totals() -> dict[str, int]:
        live = {key: len(api.history(key)) for key in api.cards()}
        arch = {(a["wordId"], a["readingIndex"]): a["reviewCount"] for a in api.archive()}
        out = {}
        for kanji, key in keys.items():
            out[kanji] = (sum(v for (w, _), v in live.items() if w == key[0]),
                          sum(v for (w, _), v in arch.items() if w == key[0]))
        return out

    # 1. The site's import, as people have been using it.
    entries = [_wizard_payload(fx, k, kanji, kana) for kanji, (k, _, kana) in notes.items()]
    entries += [_wizard_payload(fx, n, kana, kana) for kanji, (_, n, kana) in notes.items()]
    JitenClient(account["api_base"], account["api_key"]).import_cards(entries, False)
    after_wizard = totals()
    folded = sum(1 for _, a in after_wizard.values() if a)
    check.note(f"wizard-then-addon: the site's import folded {folded}/{len(notes)} kana notes into the archive")

    # 2. The add-on's first sync sends the same history again.
    s = Syncer(fx, account, [deck(d, "Wiz", model, "Word", "Reading")])
    r = s.sync()
    check("wizard-then-addon: first add-on sync ok", r.ok, r.error)
    after_addon = totals()
    doubled = {w: (live, expected[w]) for w, (live, _) in after_addon.items() if live > expected[w]}
    check("wizard-then-addon: no review doubled on Jiten", not doubled, f"live reviews vs Anki reviews: {doubled}")
    restored = sum(1 for w in notes if after_wizard[w][1] and not after_addon[w][1])
    check("wizard-then-addon: no folded kana card comes back as a live card", restored == 0, f"{restored} restored")
    kept = {w: (after_addon[w], after_wizard[w]) for w in notes if sum(after_addon[w]) < sum(after_wizard[w])}
    check("wizard-then-addon: nothing the site's import stored is lost", not kept, f"{kept}")

    # 3. Later: reviews on both notes of a word, then a full resync.
    time.sleep(1.1)
    fx.revlog(notes["食べる"][0], int(time.time() * 1000))
    fx.revlog(notes["食べる"][1], int(time.time() * 1000) + 300)
    s.sync()
    s.sync(full=True)
    final = totals()
    expected["食べる"] += 2
    doubled = {w: (live, expected[w]) for w, (live, _) in final.items() if live > expected[w]}
    check("wizard-then-addon: still no review doubled after more syncs and a full resync", not doubled,
          f"live reviews vs Anki reviews: {doubled}")
    restored = sum(1 for w in notes if after_wizard[w][1] and not final[w][1])
    check("wizard-then-addon: still no kana card restored", restored == 0, f"{restored} restored")
    kanji_live = len(api.history(keys["食べる"]))
    check("wizard-then-addon: the new kanji review reached Jiten", kanji_live == len(fx.rated_ms(notes["食べる"][0])),
          f"{kanji_live} vs {len(fx.rated_ms(notes['食べる'][0]))}")
    fx.close()


# --------------------------------------------------------------------------------------------------
# 11. The preview before a first sync says what Jiten then actually does

def scenario_preview_truthful(accounts: Accounts, check: Checks) -> None:
    account = accounts.take()
    api = Api(account)
    words = [("猫", "ねこ"), ("犬", "いぬ"), ("学校", "がっこう"), ("先生", "せんせい"), ("水", "みず"),
             ("本", "ほん"), ("時間", "じかん"), ("電車", "でんしゃ"), ("友達", "ともだち"), ("会社", "かいしゃ")]
    keys = api.resolve_many(words)
    k = {w: keys[(w, r)] for w, r in words}
    fx = AnkiFixture()
    model = fx.note_type("Vocab", ["Word", "Reading"], "{{Word}}")
    d = fx.col.decks.id("Preview")
    cid = {}
    for w, r in words:
        cid[w] = fx.add(model, d, {"Word": w, "Reading": r})[0]
        fx.make_review(cid[w], (40, 15), 7)
    # Existing Jiten state: some reviewed, some Mastered or Blacklisted.
    for w in ("猫", "犬", "学校"):
        api.review(k[w], 3)
    api.set_state(k["本"], "add")
    api.set_state(k["時間"], "blacklist")
    api.set_state(k["水"], "add")
    time.sleep(1.2)
    # Newer Anki reviews for some of them.
    for w in ("猫", "本", "時間"):
        fx.revlog(cid[w], int(time.time() * 1000))
    before = api.cards()
    s = Syncer(fx, account, [deck(d, "Preview", model, "Word", "Reading")])
    shown = []

    def confirm(p, proceed, cancel):
        shown.append(p)
        proceed()

    s.runner.confirm = confirm
    r = s.sync()
    check("preview: sync ok after confirming", r.ok, r.error)
    check("preview: shown once", len(shown) == 1)
    p = shown[0]
    after = api.cards()
    created = set(after) - set(before)
    took_anki = [key for key in before if key in after and after[key]["due"] != before[key]["due"]]
    unmarked = sorted(after[key]["wordText"] for key in before
                      if before[key]["state"] in (4, 5, 6) and after[key]["state"] not in (4, 5, 6))
    check("preview: new cards predicted = created", p.new_on_jiten == len(created), f"{p.new_on_jiten} vs {len(created)}")
    check("preview: Anki-schedule cards predicted = changed", p.anki_schedule == len(took_anki),
          f"{p.anki_schedule} vs {len(took_anki)}")
    predicted_unmarked = sorted(w for ws in p.special.values() for w in ws)
    check("preview: words losing Mastered/Blacklisted predicted exactly", predicted_unmarked == unmarked,
          f"{predicted_unmarked} vs {unmarked}")
    check("preview: Jiten-schedule cards predicted = unchanged existing cards",
          p.jiten_schedule == len([key for key in before if key in after and after[key]["due"] == before[key]["due"]]),
          f"{p.jiten_schedule}")
    fx.close()


WORDS_FILE = os.environ.get("JITEN_WORDS_FILE", "")

SCENARIOS = {
    "anki_untouched": scenario_anki_untouched,
    "field_formats": scenario_field_formats,
    "wrong_field": scenario_wrong_field,
    "homographs": scenario_homographs,
    "mixed_use": scenario_mixed_use,
    "two_installs": scenario_two_installs,
    "clock_skew": scenario_clock_skew,
    "kana_fold": scenario_kana_fold,
    "restore_drill": scenario_restore_drill,
    "wizard_then_addon": scenario_wizard_then_addon,
    "preview_truthful": scenario_preview_truthful,
}


def main() -> int:
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    accounts = Accounts(sys.argv[1])
    names = sys.argv[2:] or list(SCENARIOS)
    check = Checks()
    for name in names:
        print(f"\n=== {name} ===")
        try:
            SCENARIOS[name](accounts, check)
        except Exception as error:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            check(f"{name}: ran without crashing", False, f"{type(error).__name__}: {error}")
    return summary(check)


if __name__ == "__main__":
    sys.exit(main())
