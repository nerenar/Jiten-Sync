#!/usr/bin/env python3
"""Scale test against a LOCAL Jiten API: builds a large synthetic collection from real dictionary
words, then times a first sync, a no-change sync and an incremental sync, counting every request.

    JITEN_TEST_ACCOUNT=account.json python3 anki-addon/tools/scale_local.py words.tsv 20000

words.tsv: one "kanji<TAB>reading" pair per line (real JMdict words, so matching does real work).
Refuses to run against anything but localhost. Uses the add-on's default paced client.
"""

from __future__ import annotations

import json
import os
import random
import resource
import sys
import tempfile
import time
import urllib.parse
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from anki.collection import Collection  # noqa: E402  (must come before anki.cards)
from anki.cards import FSRSMemoryState  # noqa: E402

from jiten_sync import sync as sync_module  # noqa: E402
from jiten_sync.client import JitenClient  # noqa: E402
from jiten_sync.settings import DeckSync, NoteTypeMapping, Settings  # noqa: E402
from jiten_sync.snapshot import SnapshotStore  # noqa: E402
from jiten_sync.sync import SyncRunner  # noqa: E402

DAY_MS = 86_400_000


class CountingClient(JitenClient):
    calls: Counter = Counter()
    bytes_out: list = []

    def _request(self, method, path, body=None, timeout=None):
        CountingClient.calls[path.rsplit("/", 1)[-1]] += 1
        if body is not None:
            CountingClient.bytes_out.append(len(json.dumps(body, ensure_ascii=False).encode()))
        return super()._request(method, path, body, timeout)


class TimedExecutor:
    def __init__(self, col):
        self.col, self.timings = col, Counter()

    def run(self, fn, on_success, on_failure, *, with_collection, label):
        kind = (label or "").split("(")[0].strip(" …") or "step"
        start = time.perf_counter()
        try:
            value = fn(self.col) if with_collection else fn()
        except Exception as error:  # noqa: BLE001
            self.timings[kind] += time.perf_counter() - start
            on_failure(error)
            return
        self.timings[kind] += time.perf_counter() - start
        on_success(value)


def main() -> None:
    words_file, n = sys.argv[1], int(sys.argv[2])
    account = json.load(open(os.environ["JITEN_TEST_ACCOUNT"]))
    if urllib.parse.urlparse(account["api_base"]).hostname not in ("localhost", "127.0.0.1"):
        sys.exit("local only")
    rng = random.Random(42)
    words = [line.rstrip("\n").split("\t") for line in open(words_file, encoding="utf-8") if "\t" in line]
    rng.shuffle(words)

    tmp = tempfile.mkdtemp(prefix="jiten-scale-")
    col = Collection(os.path.join(tmp, "collection.anki2"))
    model = col.models.new("JP Vocab")
    for name in ("Word", "Reading", "Meaning"):
        col.models.add_field(model, col.models.new_field(name))
    t = col.models.new_template("Recognition")
    t["qfmt"], t["afmt"] = "{{Word}}", "{{Meaning}}"
    col.models.add_template(model, t)
    col.models.add(model)
    model = col.models.by_name("JP Vocab")
    deck = col.decks.id("Scale")

    print(f"Building a {n:,}-card collection…")
    t0 = time.perf_counter()
    for i in range(n):
        word, reading = words[i] if rng.random() > 0.02 or i == 0 else words[rng.randrange(i)]  # ~2% duplicates
        note = col.new_note(model)
        note["Word"], note["Reading"], note["Meaning"] = word, reading, "m"
        col.add_note(note, deck)
    card_ids = col.db.list("select id from cards order by id")
    now_ms, today = int(time.time() * 1000), col.sched.today
    revlog_rows, card_rows, used = [], [], set()
    stats = Counter()
    for cid in card_ids:
        roll = rng.random()
        if roll < 0.05:
            stats["new"] += 1
            continue
        k = rng.randint(3, 12) if roll < 0.75 else rng.randint(13, 40) if roll < 0.95 else rng.randint(50, 200)
        start = now_ms - rng.randint(30, 730) * DAY_MS
        times = sorted(rng.randint(start, now_ms - DAY_MS) for _ in range(k))
        for ts in times:
            while ts in used:  # revlog ids are epoch milliseconds and must be unique
                ts += 1
            used.add(ts)
            revlog_rows.append((ts, cid, rng.choice((1, 3, 3, 3, 4)), rng.choice((0, 1, 1, 2))))
        queue = -1 if rng.random() < 0.01 else 2
        card_rows.append((queue, today + rng.randint(-5, 120), rng.randint(1, 300), k, int(time.time()), cid))
        stats["leech" if k >= 50 else "reviewed"] += 1
    col.db.executemany("update cards set type=2, queue=?, due=?, ivl=?, factor=2500, reps=?, mod=? where id=?", card_rows)
    col.db.executemany("insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type)"
                       " values (?, ?, -1, ?, 10, 5, 2500, 5000, ?)", revlog_rows)
    cards = [col.get_card(row[-1]) for row in card_rows]
    for c in cards:
        c.memory_state = FSRSMemoryState(stability=rng.uniform(1, 400), difficulty=rng.uniform(1, 10))
    col.update_cards(cards)
    print(f"  built in {time.perf_counter() - t0:.0f}s: {dict(stats)}, {len(revlog_rows):,} reviews")

    settings = Settings(api_key=account["api_key"], api_base=account["api_base"], decks=[DeckSync(
        deck_id=deck, deck_name="Scale", note_types={model["id"]: NoteTypeMapping(
            mid=model["id"], name="JP Vocab", word_field="Word", reading_field="Reading",
            template_ord=0, template_name="Recognition")})])
    executor = TimedExecutor(col)
    results = []
    runner = SyncRunner(executor, SnapshotStore(os.path.join(tmp, "state.sqlite")), lambda: settings, lambda: "S",
                        results.append,
                        lambda base, key: CountingClient(base, key, min_interval=sync_module.REQUEST_INTERVAL))

    def run(label, full=False):
        CountingClient.calls.clear()
        CountingClient.bytes_out.clear()
        executor.timings.clear()
        start = time.perf_counter()
        runner.start(full=full)
        r = results[-1]
        took = time.perf_counter() - start
        steps = ", ".join(f"{k.replace('Jiten: ', '')} {v:.1f}s" for k, v in executor.timings.items())
        biggest = max(CountingClient.bytes_out) / 1e6 if CountingClient.bytes_out else 0
        print(f"\n{label}: {'ok' if r.ok else 'FAILED ' + r.error}, {took:.1f}s total ({steps})")
        print(f"  requests: {dict(CountingClient.calls) or 'none'}; largest {biggest:.2f} MB")
        print(f"  sent {r.cards_sent:,}, Jiten {r.imported:,} new / {r.updated:,} updated / {r.review_logs:,} reviews; "
              f"shared {r.shared_cards}, not sent {dict(r.not_sent)}, unmatched {len(r.unmatched_words)}")
        return r

    run("First sync")
    run("No-change sync")
    touched = rng.sample([row[-1] for row in card_rows if row[0] == 2], 200)
    stamp = int(time.time() * 1000)
    for cid in touched:
        stamp += 1
        col.db.execute("insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type)"
                       " values (?, ?, -1, 3, 10, 5, 2500, 4000, 1)", stamp, cid)
        col.db.execute("update cards set mod=mod+1 where id=?", cid)
    run("Incremental sync after 200 reviews")
    print(f"\npeak memory of this process: {resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024:.0f} MB")
    col.close()


if __name__ == "__main__":
    main()
