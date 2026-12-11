#!/usr/bin/env python3
"""Randomized safety test against a LOCAL Jiten.

For each seed: builds a random collection (every card state, every kind of review log row,
duplicates, kana forms, filtered decks), puts random state on a fresh Jiten account (reviews,
Mastered, Blacklisted), then runs rounds of random changes on both sides and syncs. After every sync
it checks rules that must always hold:

- Anki's collection is unchanged by the sync.
- No Jiten card disappears, except into Jiten's own archive (kana forms folded into kanji).
- No review on Jiten is lost, and none is stored twice.
- Words that no configured note maps to are untouched.
- Every review on Jiten came from Anki or from Jiten itself; nothing is invented (cram answers,
  non-owner duplicate notes and manual reschedules never show up).
- Every review of the note that feeds a Jiten word reaches Jiten.
- When Anki has the newer review, Jiten's due date is Anki's due day; when Jiten has the newer
  review, Jiten's schedule is left alone.
- A second sync with nothing changed sends nothing.

    JITEN_WORDS_FILE=words.tsv python3 anki-addon/tools/fuzz_local.py <accounts-dir> [seeds] [cards]
"""

from __future__ import annotations

import glob
import os
import random
import sys
import time
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from harness import (DAY_MS, AnkiFixture, Api, Checks, Syncer, deck, load_account, parse_ts,  # noqa: E402
                     rated_iso, summary)

from jiten_sync import collect, mapping  # noqa: E402
from jiten_sync.snapshot import profile_key  # noqa: E402


def second(ts: str) -> int:
    return int(parse_ts(ts).timestamp())


class World:
    def __init__(self, seed: int, account: dict, words: list[tuple[str, str]], n_cards: int, check: Checks):
        self.rng = random.Random(seed)
        self.seed = seed
        self.account = account
        self.api = Api(account)
        self.check = check
        self.words = words
        self.fx = AnkiFixture(prefix=f"jiten-fuzz-{seed}-")
        self.col = self.fx.col
        self.col.set_config("rollover", self.rng.choice([0, 2, 4, 6]))
        self.model = self.fx.note_type("FzVocab", ["Word", "Reading", "Meaning"], "{{Word}}",
                                       extra_templates=[("Reverse", "{{Meaning}}", "{{Word}}")])
        self.model2 = self.fx.note_type("FzFuri", ["Expression", "Furigana"], "{{Expression}}")
        self.deck_a = self.col.decks.id("Fz::A")
        self.deck_sub = self.col.decks.id("Fz::A::Sub")
        self.deck_b = self.col.decks.id("Fz::B")
        self.deck_other = self.col.decks.id("Other")
        self.filtered = None
        self.decks_conf = [deck(self.deck_a, "Fz::A", self.model, "Word", "Reading"),
                           deck(self.deck_b, "Fz::B", self.model, "Word", "Reading")]
        self.decks_conf[0].note_types[self.model2["id"]] = deck(self.deck_a, "x", self.model2, "Expression",
                                                                "Furigana").note_types[self.model2["id"]]
        self.syncer = Syncer(self.fx, account, self.decks_conf)
        self.jiten_reviews: dict[tuple[int, int], set[int]] = {}
        self.jiten_stamps: set[str] = set()  # exact timestamps of reviews done on Jiten
        self.allowed: dict[tuple[int, int], set[int]] = {}
        self.ever_keys: set[tuple[int, int]] = set()
        self.n_cards = n_cards
        self.clock_ms = int(time.time() * 1000)

    # ---- building -----------------------------------------------------------------------------

    def tick(self) -> int:
        """The current time in ms, never repeating. It must not run ahead of the real clock: Jiten stamps
        its own reviews with the real time, and an Anki review dated in the future would look newer than
        a Jiten review that really came after it (see clock_skew in safety_local.py)."""
        self.clock_ms = max(self.clock_ms + 1, int(time.time() * 1000))
        return self.clock_ms

    def random_word(self) -> tuple[str, str]:
        return self.rng.choice(self.words)

    def add_note(self, word: str, reading: str) -> int:
        r = self.rng.random()
        if r < 0.15:
            furi = word if word == reading else f"{word}[{reading}]"
            cids = self.fx.add(self.model2, self.deck_a, {"Expression": word, "Furigana": furi})
        else:
            target = self.rng.choice([self.deck_a, self.deck_a, self.deck_sub, self.deck_b, self.deck_other])
            cids = self.fx.add(self.model, target, {"Word": word, "Reading": reading, "Meaning": "m"})
            if len(cids) > 1 and self.rng.random() < 0.5:
                self.history(cids[1], self.rng.randint(1, 6))  # reverse card: never sent
                self.set_review(cids[1])
        return cids[0]

    def history(self, cid: int, n: int, start_days: int = 200) -> None:
        t = self.fx.now_ms - start_days * DAY_MS
        for _ in range(n):
            t += self.rng.randint(1, max(2, start_days // max(n, 1))) * DAY_MS // 2 + self.rng.randint(0, 50_000)
            if self.rng.random() < 0.1:
                t_same = t + 300  # a quick second answer in the same clock second
                self.fx.revlog(cid, t_same, ease=self.rng.randint(1, 4), rtype=self.rng.choice([0, 1, 2]))
            kind = self.rng.random()
            if kind < 0.08:
                self.fx.revlog(cid, t, ease=self.rng.randint(1, 4), rtype=3, factor=0)        # cram
            elif kind < 0.12:
                self.fx.revlog(cid, t, ease=self.rng.randint(1, 4), rtype=3, factor=2500)     # early review
            elif kind < 0.17:
                self.fx.revlog(cid, t, ease=0, rtype=self.rng.choice([4, 5]), factor=0)       # manual/resched
            else:
                self.fx.revlog(cid, t, ease=self.rng.choice([1, 3, 3, 3, 4, 2]), rtype=self.rng.choice([0, 1, 1, 2]))

    def set_review(self, cid: int, due_in: int | None = None) -> None:
        due_in = self.rng.randint(-5, 90) if due_in is None else due_in
        self.col.db.execute("update cards set type=2, queue=2, due=?, ivl=?, factor=2500, reps=?, lapses=?,"
                            " mod=mod+1 where id=?", self.col.sched.today + due_in, max(1, abs(due_in)),
                            self.rng.randint(1, 20), self.rng.randint(0, 3), cid)

    def build(self) -> None:
        pool = self.rng.sample(self.words, min(len(self.words), self.n_cards))
        self.cards: list[int] = []
        for word, reading in pool:
            cid = self.add_note(word, reading)
            self.cards.append(cid)
            self.shape(cid)
            r = self.rng.random()
            if r < 0.06:      # an identical duplicate note, maybe in another deck
                dup = self.add_note(word, reading)
                self.cards.append(dup)
                self.shape(dup)
            elif r < 0.10 and word != reading:  # the kana form as its own note
                kana = self.add_note(reading, reading)
                self.cards.append(kana)
                self.shape(kana)
        # Some cards temporarily in a filtered deck.
        self.filtered = self.col.decks.new_filtered("FzCram")
        conf = self.col.decks.get(self.filtered)
        conf["terms"] = [["deck:Fz is:review", self.rng.randint(3, 15), self.rng.choice([0, 1, 6])]]
        conf["resched"] = self.rng.random() < 0.5
        self.col.decks.save(conf)
        self.col.sched.rebuild_filtered_deck(self.filtered)

    def shape(self, cid: int) -> None:
        r = self.rng.random()
        if r < 0.10:
            if self.rng.random() < 0.3:
                self.fx.revlog(cid, self.fx.now_ms - self.rng.randint(1, 100) * DAY_MS, ease=0, rtype=4, factor=0)
            return  # new
        self.history(cid, self.rng.randint(1, 12))
        if r < 0.58:
            self.set_review(cid)
        elif r < 0.66:
            self.col.db.execute("update cards set type=1, queue=1, due=?, ivl=0, reps=1 where id=?",
                                int(time.time()) + self.rng.randint(60, 7200), cid)
        elif r < 0.73:
            self.col.db.execute("update cards set type=3, queue=1, due=?, ivl=1, lapses=?, reps=5 where id=?",
                                int(time.time()) + self.rng.randint(60, 7200), self.rng.randint(1, 4), cid)
        elif r < 0.76:
            self.col.db.execute("update cards set type=1, queue=3, due=?, ivl=0, reps=2 where id=?",
                                self.col.sched.today + 1, cid)
        elif r < 0.84:
            self.set_review(cid)
            self.col.db.execute("update cards set queue=-1 where id=?", cid)
        elif r < 0.90:
            self.set_review(cid)
            self.col.db.execute("update cards set queue=? where id=?", self.rng.choice([-2, -3]), cid)
        else:
            self.set_review(cid)
        if self.rng.random() < 0.05:
            self.col.db.execute("update cards set reps=reps where id=?", cid)  # no-op, keeps the branch count

    # ---- Jiten side ---------------------------------------------------------------------------

    def keys_now(self) -> dict[int, tuple[int, int] | None]:
        scan = collect.scan(self.col, self.syncer.settings)
        pairs = sorted(set(scan.texts.values()))
        res = self.api.resolve_many(pairs) if pairs else {}
        return {cid: res.get(text) for cid, text in scan.texts.items()}

    def jiten_actions(self, share: float) -> None:
        keys = sorted({k for k in self.keys_now().values() if k})
        for key in keys:
            r = self.rng.random()
            if r < share:
                card = self.api.cards().get(key)
                if card and card["state"] in (4, 5):
                    continue  # Jiten doesn't take reviews of Mastered or Blacklisted words
                before = {h["reviewDateTime"] for h in self.api.history(key)} if card else set()
                self.api.review(key, self.rng.choice([1, 3, 3, 4]))
                new = {h["reviewDateTime"] for h in self.api.history(key)} - before
                self.jiten_reviews.setdefault(key, set()).update(second(t) for t in new)
                self.jiten_stamps.update(new)
            elif r < share * 1.3:
                self.api.set_state(key, "add")
            elif r < share * 1.5:
                self.api.set_state(key, "blacklist")
        # Words no note maps to, as controls that must never change.
        for word, reading in self.rng.sample(self.words, 5):
            key = self.api.resolve(word, reading)
            if key and key not in keys:
                self.api.review(key, 3)
                self.jiten_reviews.setdefault(key, set()).update(
                    {second(h["reviewDateTime"]) for h in self.api.history(key)})

    # ---- changes between syncs ----------------------------------------------------------------

    def mutate(self) -> None:
        live = self.col.db.list("select id from cards where ord = 0 and nid in (select id from notes)")
        for cid in self.rng.sample(live, max(1, len(live) // 6)):
            if not self.col.db.scalar("select 1 from cards where id=?", cid):
                continue
            m = self.rng.random()
            if m < 0.35:          # a review now
                ease = self.rng.choice([1, 3, 3, 4])
                self.fx.revlog(cid, self.tick(), ease=ease, rtype=1)
                if ease == 1:
                    self.col.db.execute("update cards set type=3, queue=1, due=?, lapses=lapses+1 where id=?",
                                        int(time.time()) + 600, cid)
                else:
                    self.set_review(cid, self.rng.randint(1, 60))
            elif m < 0.47:        # an older review synced in from a phone
                self.fx.revlog(cid, self.fx.now_ms - self.rng.randint(1, 60) * DAY_MS + self.rng.randint(0, 9999),
                               ease=3, rtype=1)
            elif m < 0.55:        # suspend / unsuspend
                q = self.col.db.scalar("select queue from cards where id=?", cid)
                self.col.db.execute("update cards set queue=? where id=?", 2 if q == -1 else -1, cid)
            elif m < 0.62:        # cram answer
                self.fx.revlog(cid, self.tick(), ease=3, rtype=3, factor=0)
            elif m < 0.68:        # manual reschedule
                self.fx.revlog(cid, self.tick(), ease=0, rtype=4, factor=0)
                self.set_review(cid, self.rng.randint(1, 40))
            elif m < 0.72:        # forget (reset to new)
                self.fx.revlog(cid, self.tick(), ease=0, rtype=4, factor=0)
                self.col.db.execute("update cards set type=0, queue=0, due=0, ivl=0 where id=?", cid)
            elif m < 0.80:        # edit the word to another word
                nid = self.col.db.scalar("select nid from cards where id=?", cid)
                note = self.col.get_note(nid)
                w, r = self.random_word()
                if "Word" in note:
                    note["Word"], note["Reading"] = w, r
                else:
                    note["Expression"], note["Furigana"] = w, f"{w}[{r}]"
                self.col.update_note(note)
            elif m < 0.84:        # delete the note
                nid = self.col.db.scalar("select nid from cards where id=?", cid)
                self.col.remove_notes([nid])
            else:                 # study a new card for the first time
                if self.col.db.scalar("select type from cards where id=?", cid) == 0:
                    self.fx.revlog(cid, self.tick(), ease=3, rtype=0)
                    self.set_review(cid, 1)

    # ---- checking -----------------------------------------------------------------------------

    def snapshot(self) -> dict:
        cards = self.api.cards()
        hist = {k: self.api.history(k) for k in cards}
        archive = self.api.archive()
        return {"cards": cards, "hist": hist, "archive": archive,
                "total": sum(len(h) for h in hist.values()) + sum(a.get("reviewCount", 0) for a in archive)}

    def record_allowed(self, keys: dict[int, tuple[int, int] | None]) -> None:
        for cid, key in keys.items():
            if not key:
                continue
            self.ever_keys.add(key)
            rated = self.fx.rated_ms(cid)
            secs = {second(t) for t in rated_iso(rated)} | {m // 1000 for m in rated}
            self.allowed.setdefault(key, set()).update(secs)

    def expected_due_ok(self, cid: int, jiten_due: str) -> tuple[bool, str]:
        row = self.col.db.first("select due, odue, odid from cards where id=?", cid)
        due, odue, odid = row
        raw = odue if odid and odue else due
        got = parse_ts(jiten_due)
        if raw > mapping.EPOCH_SECONDS_THRESHOLD:
            return abs(got.timestamp() - raw) <= 1.5, f"{got} vs epoch {raw}"
        start = datetime.fromtimestamp(self.col.sched.day_cutoff - 86_400)
        want_date = start.date() + timedelta(days=raw - self.col.sched.today)
        local = got.astimezone()
        return (local.date() == want_date and local.hour == start.hour), f"{local} vs {want_date} {start.hour}:00"

    def sync_and_check(self, label: str, full: bool = False) -> None:
        check = self.check
        tag = f"seed {self.seed} {label}"
        keys = self.keys_now()
        self.record_allowed(keys)
        before = self.snapshot()
        dump = self.fx.dump()
        result = self.syncer.sync(full=full)
        if not result.ok and result.error_kind in ("server", "network"):
            result = self.syncer.sync(full=full)
        check(f"{tag}: sync ok", result.ok, result.error)
        after = self.snapshot()
        check(f"{tag}: Anki unchanged", self.fx.dump() == dump)

        archived = {(a["wordId"], a["readingIndex"]) for a in after["archive"]}
        covering = {}
        for a in after["archive"]:
            if a.get("coveringReadingIndex") is not None:
                covering[(a["wordId"], a["readingIndex"])] = (a["wordId"], a["coveringReadingIndex"])
        lost = set(before["cards"]) - set(after["cards"]) - archived
        check(f"{tag}: no card disappears except into the archive", not lost, f"{sorted(lost)[:5]}")
        check(f"{tag}: no review lost (live + archived)", after["total"] >= before["total"],
              f"{before['total']} → {after['total']}")
        missing_logs = []
        for k in set(before["cards"]) & set(after["cards"]):
            was = {second(h["reviewDateTime"]) for h in before["hist"][k]}
            now = {second(h["reviewDateTime"]) for h in after["hist"][k]}
            if not was <= now:
                missing_logs.append((k, sorted(was - now)[:3]))
        check(f"{tag}: every live card keeps its reviews", not missing_logs, f"{missing_logs[:3]}")
        dupes = []
        for k, h in after["hist"].items():
            by_sec: dict[int, list] = {}
            for x in h:
                by_sec.setdefault(second(x["reviewDateTime"]), []).append((x["reviewDateTime"], x["rating"]))
            # One review done on Jiten and one from Anki in the same clock second are two real reviews;
            # Jiten's own review button doesn't merge them (its import does). Two from the same side are
            # a duplicate.
            doubled = {sec: rows for sec, rows in by_sec.items()
                       if len([r for r in rows if r[0] in self.jiten_stamps]) > 1
                       or len([r for r in rows if r[0] not in self.jiten_stamps]) > 1}
            if doubled:
                dupes.append((k, after["cards"][k].get("wordText"), doubled))
        check(f"{tag}: no review stored twice", not dupes, f"{dupes[:3]}")

        untouched_bad = []
        for k, card in before["cards"].items():
            if k in self.ever_keys or k in archived or k in covering.values():
                continue
            now = after["cards"].get(k)
            if now is None or now["due"] != card["due"] or now["state"] != card["state"] or \
                    len(after["hist"].get(k, [])) != len(before["hist"][k]):
                untouched_bad.append(k)
        check(f"{tag}: words no note maps to are untouched", not untouched_bad, f"{untouched_bad[:5]}")

        # Upper bound: every review on Jiten came from Anki or from Jiten.
        allowed = {k: set(v) | self.jiten_reviews.get(k, set()) for k, v in self.allowed.items()}
        for k, v in self.jiten_reviews.items():
            allowed.setdefault(k, set()).update(v)
        # Jiten moves history between the written forms of one word (a kana form folded into its kanji
        # form, or restored from the archive), so a review may show up on another form of the same word.
        by_word: dict[int, set[int]] = {}
        for (wid, _ri), secs in allowed.items():
            by_word.setdefault(wid, set()).update(secs)
        allowed = {k: by_word.get(k[0], set()) for k in set(allowed) | set(after["hist"])}
        invented = []
        for k, h in after["hist"].items():
            extra = {second(x["reviewDateTime"]) for x in h} - allowed.get(k, set())
            if extra:
                sources = []
                for sec in sorted(extra)[:2]:
                    for cid, rid, rtype, ease, factor in self.col.db.all(
                            "select cid, id, type, ease, factor from revlog order by abs(id - ?) limit 2",
                            sec * 1000):
                        nid = self.col.db.scalar("select nid from cards where id=?", cid)
                        flds = self.col.db.scalar("select flds from notes where id=?", nid) if nid else "(deleted)"
                        ord_ = self.col.db.scalar("select ord from cards where id=?", cid)
                        sources.append((sec, rid - sec * 1000, cid, ord_, (flds or "")[:30], rtype, ease, factor))
                invented.append((k, after["cards"][k].get("wordText"), sorted(extra)[:3], sources))
                if os.environ.get("JITEN_FUZZ_DEBUG") and sources:
                    import json as _json
                    src = sources[0][2]
                    rows = self.col.db.all("select id, type, ease, factor from revlog where cid=? order by id", src)
                    build = collect.build_chunk(self.col, self.syncer.settings, collect.scan(self.col, self.syncer.settings),
                                                [src])
                    with open(os.environ["JITEN_FUZZ_DEBUG"], "a", encoding="utf-8") as f:
                        f.write(_json.dumps({"key": k, "label": label, "jiten": after["hist"][k],
                                             "jiten_card": after["cards"][k], "anki_revlog": rows,
                                             "payload": [p for _, p in build.entries],
                                             "archive": [a for a in after["archive"] if a["wordId"] == k[0]],
                                             "before_jiten": before["hist"].get(k),
                                             "allowed_word": sorted(allowed.get(k, set()))},
                                            ensure_ascii=False) + "\n")
        check(f"{tag}: no review on Jiten that didn't come from Anki or Jiten", not invented, f"{invented[:3]}")

        # Lower bound and schedule, for the note that feeds each Jiten word.
        owners = self.syncer.runner.store.load_owners(
            profile_key("Test", self.syncer.settings.base_url, self.account["user_id"]))
        missing, sched_bad, checked_newer, checked_older = [], [], 0, 0
        for key, cid in owners.items():
            if keys.get(cid) != key or key in archived or key in covering.values() or key not in after["cards"]:
                continue
            qtype = self.col.db.first("select queue, type from cards where id=?", cid)
            if qtype is None or mapping.queue_class(*qtype) != "a":
                continue
            card_now = after["cards"][key]
            rated = self.fx.rated_ms(cid)
            sent_secs = {second(t) for t in rated_iso(rated)}
            have = {second(x["reviewDateTime"]) for x in after["hist"][key]}
            if not sent_secs <= have:
                missing.append((key, card_now.get("wordText"), len(sent_secs - have)))
            anki_last = second(rated_iso(rated)[-1]) if rated else None
            prev = before["cards"].get(key)
            jiten_last = second(prev["lastReview"]) if prev and prev.get("lastReview") else None
            if anki_last is None:
                continue
            if jiten_last is None or anki_last > jiten_last + 1:
                checked_newer += 1
                ok, detail = self.expected_due_ok(cid, card_now["due"])
                state_ok = card_now["state"] == (2 if qtype[1] == 2 else card_now["state"]) and \
                    (qtype[1] == 2) == (card_now["state"] == 2)
                if not ok or not state_ok:
                    tail = self.col.db.all("select type, ease, factor, id from revlog where cid=? order by id desc"
                                           " limit 3", cid)
                    sched_bad.append((key, card_now.get("wordText"), "anki newer", detail,
                                      f"anki type {qtype[1]} jiten state {card_now['state']}",
                                      f"prev state {prev and prev['state']} prev last {prev and prev['lastReview']}",
                                      f"anki last {anki_last} revlog tail {tail}"))
            elif anki_last < jiten_last - 1:
                checked_older += 1
                if card_now["due"] != prev["due"] or card_now["state"] != prev["state"]:
                    sched_bad.append((key, card_now.get("wordText"), "jiten newer", prev["due"], card_now["due"]))
        check(f"{tag}: every review of the feeding note reached Jiten", not missing, f"{missing[:3]}")
        check(f"{tag}: schedules follow the newer side ({checked_newer} Anki-newer, {checked_older} Jiten-newer)",
              not sched_bad, f"{sched_bad[:3]}")

        again = self.syncer.sync()
        check(f"{tag}: an immediate second sync sends nothing", again.ok and again.cards_sent == 0,
              f"sent={again.cards_sent}")


def main() -> int:
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    directory = sys.argv[1]
    seeds = int(sys.argv[2]) if len(sys.argv) > 2 else 3
    n_cards = int(sys.argv[3]) if len(sys.argv) > 3 else 150
    words_file = os.environ.get("JITEN_WORDS_FILE")
    if not words_file:
        sys.exit("Set JITEN_WORDS_FILE to a kanji<TAB>reading list.")
    words = [tuple(line.split("\t")[:2]) for line in open(words_file, encoding="utf-8").read().splitlines()
             if "\t" in line][:20000]
    base_seed = int(os.environ.get("JITEN_FUZZ_SEED", "1"))
    check = Checks()
    for seed in range(base_seed, base_seed + seeds):
        files = sorted(glob.glob(os.path.join(directory, "*.json")))
        if not files:
            sys.exit("Out of fresh accounts.")
        account = load_account(files[0])
        os.rename(files[0], files[0] + ".used")
        print(f"\n=== seed {seed} ({account.get('username')}) ===")
        world = World(seed, account, words, n_cards, check)
        world.build()
        world.jiten_actions(0.15)
        time.sleep(1.2)
        world.sync_and_check("first sync")
        for round_no in range(1, 4):
            world.jiten_actions(0.05)
            time.sleep(1.2)
            world.mutate()
            world.sync_and_check(f"round {round_no}")
        world.sync_and_check("full resync", full=True)
        world.fx.close()
    return summary(check)


if __name__ == "__main__":
    sys.exit(main())
