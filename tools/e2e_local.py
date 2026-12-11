#!/usr/bin/env python3
"""End-to-end test of the add-on against a LOCAL Jiten API.

Builds a throwaway Anki collection, puts some existing state on the test account, runs the real
add-on sync code (everything except the Qt UI) against the local API, and checks what the account
ends up with. Refuses to run against anything but localhost.

    JITEN_TEST_ACCOUNT=/path/to/account.json python3 anki-addon/tools/e2e_local.py

account.json: {"api_base": "http://localhost:5000", "api_key": "ak_...", "user_id": "..."}
Set TZ and JITEN_TEST_ROLLOVER (Anki's day-start hour) to test other time zones and day boundaries.
The account should be fresh, because the checks assume it starts empty.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from anki.collection import Collection  # noqa: E402

from jiten_sync.client import JitenClient  # noqa: E402
from jiten_sync.settings import DeckSync, NoteTypeMapping, Settings  # noqa: E402
from jiten_sync.snapshot import SnapshotStore  # noqa: E402
from jiten_sync.sync import SyncRunner  # noqa: E402

DAY_MS = 86_400_000
REVIEW, LEARNING, MASTERED, BLACKLISTED = 2, 1, 5, 4

results: list[tuple[bool, str, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((bool(ok), name, detail))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail and not ok else ""))


class Api:
    def __init__(self, base: str, key: str):
        self.base, self.key = base, key

    def call(self, method: str, path: str, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method, headers={
            "X-Api-Key": self.key, "Content-Type": "application/json", "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=120) as resp:
            raw = resp.read()
        return json.loads(raw) if raw else None

    def resolve(self, word: str, reading: str) -> tuple[int, int]:
        res = self.call("POST", "/api/user/vocabulary/resolve-words",
                        {"pairs": [{"word": word, "reading": reading}], "parseWords": False})
        hit = res["resolved"][0]
        return hit["wordId"], hit["readingIndex"]

    def cards(self) -> dict[tuple[int, int], dict]:
        return {(c["wordId"], c["readingIndex"]): c for c in self.call("GET", "/api/user/vocabulary/cards")}

    def history(self, word_id: int, reading_index: int) -> dict:
        return self.call("GET", f"/api/srs/review-history/{word_id}/{reading_index}")

    def total_reviews(self) -> int:
        return self.call("GET", "/api/srs/review-history?offset=0&limit=1")["totalItems"]


class InlineExecutor:
    def __init__(self, col):
        self.col = col

    def run(self, fn, on_success, on_failure, *, with_collection, label):
        try:
            value = fn(self.col) if with_collection else fn()
        except Exception as error:  # noqa: BLE001
            on_failure(error)
            return
        on_success(value)


def parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def main() -> int:
    account = json.load(open(os.environ["JITEN_TEST_ACCOUNT"]))
    host = urllib.parse.urlparse(account["api_base"]).hostname
    if host not in ("localhost", "127.0.0.1", "::1"):
        sys.exit(f"Refusing to run against {host}: this test only runs against a local API.")
    api = Api(account["api_base"].rstrip("/"), account["api_key"])
    if api.cards():
        sys.exit("The test account already has cards; use a fresh account.")

    tmp = tempfile.mkdtemp(prefix="jiten-e2e-")
    col = Collection(os.path.join(tmp, "collection.anki2"))
    if os.environ.get("JITEN_TEST_ROLLOVER"):
        # Anki's "next day starts at" hour; 0 makes due dates sit exactly on local midnight.
        col.set_config("rollover", int(os.environ["JITEN_TEST_ROLLOVER"]))
    now_ms = int(time.time() * 1000)
    seq = [0]

    # Note type with a Japanese-front card first and an English-front card second.
    model = col.models.new("JP Vocab")
    for name in ("Word", "Reading", "Meaning"):
        col.models.add_field(model, col.models.new_field(name))
    recognition = col.models.new_template("Recognition")
    recognition["qfmt"], recognition["afmt"] = "{{furigana:Word}}", "{{Meaning}}"
    production = col.models.new_template("Production")
    production["qfmt"], production["afmt"] = "{{Meaning}}", "{{Word}}"
    col.models.add_template(model, recognition)
    col.models.add_template(model, production)
    col.models.add(model)
    model = col.models.by_name("JP Vocab")
    mining = col.decks.id("E2E Mining")
    sub = col.decks.id("E2E Mining::Sub")

    def add(word, reading, meaning, deck=mining):
        note = col.new_note(model)
        note["Word"], note["Reading"], note["Meaning"] = word, reading, meaning
        col.add_note(note, deck)
        return {c.ord: c.id for c in note.cards()}

    def revlog(card_id, at_ms, ease=3, rtype=1):
        seq[0] += 1
        col.db.execute("insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type)"
                       " values (?, ?, -1, ?, 10, 5, 2500, 4000, ?)", at_ms + seq[0], card_id, ease, rtype)

    def make_review(card_id, days_ago, due_in):
        col.db.execute("update cards set type=2, queue=2, due=?, ivl=?, factor=2500, reps=?, mod=? where id=?",
                       col.sched.today + due_in, max(1, due_in), len(days_ago), int(time.time()), card_id)
        for d in days_ago:
            revlog(card_id, now_ms - int(d * DAY_MS))

    def anki_rated(card_id):
        return col.db.list("select id from revlog where cid=? and ease between 1 and 4 order by id", card_id)

    print("Building the Anki collection…")
    c = {}
    c["猫"] = add("猫", "ねこ", "cat");                     make_review(c["猫"][0], (40, 20, 5), 15)
    make_review(c["猫"][1], (39, 19, 4, 1), 9)                # production card: must never reach Jiten
    c["犬"] = add("犬", "いぬ", "dog");                     make_review(c["犬"][0], (30, 10), 8)
    c["食べる"] = add("<b>食[た]べる</b>", "食[た]べる", "to eat")
    col.db.execute("update cards set type=1, queue=1, due=?, ivl=0, reps=1, mod=? where id=?",
                   int(time.time()) + 600, int(time.time()), c["食べる"][0])
    revlog(c["食べる"][0], now_ms - 15 * 60_000, ease=1, rtype=0)
    c["学校"] = add("学校", "がっこう", "school", deck=sub); make_review(c["学校"][0], (60, 30, 10, 2), 30)
    c["先生"] = add("先生", "せんせい", "teacher");          make_review(c["先生"][0], (20, 7), 5)
    c["水"] = add("水", "みず", "water");                   make_review(c["水"][0], (25, 9), 12)
    c["本"] = add("本", "ほん", "book");                    make_review(c["本"][0], (14, 4), 6)
    c["時間"] = add("時間", "じかん", "time");              make_review(c["時間"][0], (30, 12), 10)
    c["未知"] = add("未知語ゼット", "", "unknown");         make_review(c["未知"][0], (5,), 3)
    # Jiten folds a kana card into its kanji form only when the kanji card has at least as many reviews
    # (the form studied more wins). 食べる above has one review, so this kana card gets one too.
    c["たべる"] = add("たべる", "たべる", "to eat (kana)"); make_review(c["たべる"][0], (11,), 7)
    c["日ひ"] = add("日", "ひ", "day; sun");                make_review(c["日ひ"][0], (9,), 4)
    c["日にち"] = add("日", "にち", "day (counter)");       make_review(c["日にち"][0], (8,), 4)
    c["友達"] = add("友達", "ともだち", "friend")              # new, never studied
    c["九きゅう"] = add("九", "きゅう", "nine");             make_review(c["九きゅう"][0], (30, 20), 9)
    c["九く"] = add("九", "く", "nine (く)");                make_review(c["九く"][0], (28, 18, 6), 11)
    c["電話"] = add("電話", "でんわ", "phone");             make_review(c["電話"][0], (10,), 5)
    col.db.execute("update cards set queue=-1 where id=?", c["電話"][0])

    ids = {w: api.resolve(*wr) for w, wr in {
        "猫": ("猫", "ねこ"), "犬": ("犬", "いぬ"), "食べる": ("食べる", "たべる"), "学校": ("学校", "がっこう"),
        "先生": ("先生", "せんせい"), "水": ("水", "みず"), "本": ("本", "ほん"), "時間": ("時間", "じかん"),
        "友達": ("友達", "ともだち"), "電話": ("電話", "でんわ"), "電車": ("電車", "でんしゃ"),
        "九": ("九", "く")}.items()}

    print("Putting existing state on the Jiten test account…")
    api.call("POST", "/api/srs/review", {"wordId": ids["先生"][0], "readingIndex": ids["先生"][1], "rating": 3})
    api.call("POST", f"/api/user/vocabulary/add/{ids['水'][0]}/{ids['水'][1]}")
    api.call("POST", f"/api/user/vocabulary/blacklist/{ids['本'][0]}/{ids['本'][1]}")
    api.call("POST", f"/api/user/vocabulary/add/{ids['時間'][0]}/{ids['時間'][1]}")
    api.call("POST", "/api/srs/review", {"wordId": ids["電車"][0], "readingIndex": ids["電車"][1], "rating": 3})
    time.sleep(2)
    revlog(c["時間"][0], int(time.time() * 1000))  # Anki review newer than the Jiten Mastered mark
    col.db.execute("update cards set mod=mod+1 where id=?", c["時間"][0])
    before = api.cards()
    densha_before = api.history(*ids["電車"])
    sensei_jiten_last = parse(before[ids["先生"]]["lastReview"])

    settings = Settings(api_key=account["api_key"], api_base=account["api_base"], decks=[DeckSync(
        deck_id=mining, deck_name="E2E Mining", note_types={model["id"]: NoteTypeMapping(
            mid=model["id"], name="JP Vocab", word_field="Word", reading_field="Reading",
            template_ord=0, template_name="Recognition")})])
    finished = []
    runner = SyncRunner(InlineExecutor(col), SnapshotStore(os.path.join(tmp, "state.sqlite")),
                        lambda: settings, lambda: "E2E", finished.append, JitenClient)

    def sync(full=False):
        runner.start(full=full)
        return finished[-1]

    day_start = datetime.fromtimestamp(col.sched.day_cutoff - 86_400).date()

    def expect_review_card(word, due_in):
        card = after[ids[word]]
        hist = api.history(*ids[word])
        anki_ids = anki_rated(c[word][0])
        check(f"{word}: Review state", card["state"] == REVIEW, f"state={card['state']}")
        due = parse(card["due"]).astimezone().date()
        check(f"{word}: due date matches Anki", due == day_start + timedelta(days=due_in), f"{due}")
        last = parse(card["lastReview"])
        check(f"{word}: last review matches Anki",
              abs((last - datetime.fromtimestamp(anki_ids[-1] / 1000, tz=timezone.utc)).total_seconds()) < 1.5)
        check(f"{word}: every Anki review stored once", len(hist["reviews"]) == len(anki_ids),
              f"{len(hist['reviews'])} vs {len(anki_ids)}")

    print("\nSync 1: first push")
    r1 = sync()
    check("sync succeeded", r1.ok, r1.error)
    after = api.cards()
    expect_review_card("猫", 15)
    expect_review_card("犬", 8)
    expect_review_card("学校", 30)
    check("猫: production card's reviews not mixed in", len(api.history(*ids["猫"])["reviews"]) == 3)
    t = after.get(ids["食べる"])
    check("食べる: learning card created as Learning", t is not None and t["state"] == LEARNING,
          f"{t and t['state']}")
    if t:
        check("食べる: learning due time kept", abs((parse(t["due"]) - datetime.now(timezone.utc)).total_seconds() - 600) < 120)
    s = after[ids["先生"]]
    check("先生: newer Jiten review keeps Jiten's schedule", parse(s["lastReview"]) == sensei_jiten_last)
    check("先生: Anki reviews merged with Jiten's", len(api.history(*ids["先生"])["reviews"]) == 3)
    check("水: Mastered on Jiten stays Mastered", after[ids["水"]]["state"] == MASTERED)
    check("本: Blacklisted on Jiten stays Blacklisted", after[ids["本"]]["state"] == BLACKLISTED)
    check("時間: newer Anki review overrides Mastered (documented 'Anki wins')", after[ids["時間"]]["state"] == REVIEW,
          f"state={after[ids['時間']]['state']}")
    taberu_cards = [k for k in after if k[0] == ids["食べる"][0]]
    check("たべる: kana card merged, not duplicated", len(taberu_cards) == 1, f"{taberu_cards}")
    hi_cards = [k for k in after if k not in before and k[0] not in {v[0] for v in ids.values()}]
    check("日 (ひ) and 日 (にち) became two cards", len(hi_cards) == 2, f"{hi_cards}")
    check("友達: new card not sent", ids["友達"] not in after)
    nine = api.history(*ids["九"])
    check("九: two readings become one Jiten card fed by one note",
          ids["九"] in after and r1.shared_cards >= 1 and len(nine["reviews"]) == len(anki_rated(c["九く"][0])),
          f"shared={r1.shared_cards} logs={len(nine['reviews'])}")
    check("電話: suspended card not sent", ids["電話"] not in after)
    check("unmatched word reported", "未知語ゼット" in r1.unmatched_words, f"{r1.unmatched_words}")
    d_after = after[ids["電車"]]
    check("電車 (not in Anki): card untouched",
          d_after["due"] == before[ids["電車"]]["due"] and d_after["state"] == before[ids["電車"]]["state"]
          and len(api.history(*ids["電車"])["reviews"]) == len(densha_before["reviews"]))
    check("no Jiten card was removed", set(before) <= set(after))

    print("\nSync 2: nothing changed")
    reviews_before = api.total_reviews()
    r2 = sync()
    check("sync 2 sends nothing", r2.ok and r2.cards_sent == 0, f"sent={r2.cards_sent}")
    check("review count unchanged", api.total_reviews() == reviews_before)

    print("\nSync 3: one new Anki review")
    revlog(c["犬"][0], int(time.time() * 1000))
    col.db.execute("update cards set due=?, ivl=20, mod=mod+1 where id=?", col.sched.today + 20, c["犬"][0])
    r3 = sync()
    check("sync 3 sends exactly one card", r3.ok and r3.cards_sent == 1, f"sent={r3.cards_sent}")
    after = api.cards()
    check("犬: new review added", len(api.history(*ids["犬"])["reviews"]) == 3)
    check("犬: due moved to Anki's new due",
          parse(after[ids["犬"]]["due"]).astimezone().date() == day_start + timedelta(days=20))

    print("\nSync 4: an older phone review arrives after a newer desktop one")
    dog_due_before = api.cards()[ids["犬"]]["due"]
    revlog(c["犬"][0], int(time.time() * 1000) - 2 * 3600_000)  # two hours before sync 3's review; card unchanged
    r_phone = sync()
    check("sync 4 sends the card", r_phone.ok and r_phone.cards_sent == 1, f"sent={r_phone.cards_sent}")
    check("犬: older review stored", len(api.history(*ids["犬"])["reviews"]) == 4)
    check("犬: schedule kept (Anki's newest review didn't change)", api.cards()[ids["犬"]]["due"] == dog_due_before)

    print("\nSync 5: a cram answer in a filtered deck")
    col.db.execute("insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type)"
                   " values (?, ?, -1, 3, 0, 0, 0, 3000, 3)", col.db.scalar("select max(id) from revlog") + 1, c["学校"][0])
    r_cram = sync()
    check("cram answer sends nothing", r_cram.ok and r_cram.cards_sent == 0, f"sent={r_cram.cards_sent}")

    print("\nFull resync")
    reviews_before = api.total_reviews()
    cards_before = set(api.cards())
    logs_before = {k: [r["reviewDateTime"] for r in api.history(*k)["reviews"]] for k in cards_before}
    r4 = sync(full=True)
    check("full resync succeeded", r4.ok, r4.error)
    logs_after = {k: [r["reviewDateTime"] for r in api.history(*k)["reviews"]] for k in set(api.cards())}
    check("full resync stores no review twice", all(len(v) == len(set(v)) for v in logs_after.values()))
    check("full resync loses no review", all(set(logs_before[k]) <= set(logs_after.get(k, [])) for k in logs_before))
    changed = sorted(k for k in logs_after if logs_after[k] != logs_before.get(k, []))
    check("full resync leaves live cards unchanged (folded kana stays archived)", not changed, f"changed={changed}")
    check("full resync removes nothing", cards_before <= set(api.cards()))

    print("\nSuspend in Anki")
    neko_before = api.cards()[ids["猫"]]
    col.db.execute("update cards set queue=-1, mod=mod+1 where id=?", c["猫"][0])
    r5 = sync()
    check("suspended card not sent", r5.ok and r5.cards_sent == 0 and r5.not_sent.get("suspended", 0) >= 1)
    check("猫 on Jiten unchanged by the Anki suspend", api.cards()[ids["猫"]] == neko_before)

    col.close()
    failed = [r for r in results if not r[0]]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
