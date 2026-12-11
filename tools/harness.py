"""Shared helpers for the local test tools: a small Jiten API client for checking results, an inline
executor that runs the add-on's sync steps without Qt, and throwaway Anki collections.

Everything here refuses to talk to anything but a Jiten running on this computer.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from anki.collection import Collection  # noqa: E402

from jiten_sync.client import JitenClient  # noqa: E402
from jiten_sync.settings import DeckSync, NoteTypeMapping, Settings  # noqa: E402
from jiten_sync.snapshot import SnapshotStore  # noqa: E402
from jiten_sync.sync import PushResult, SyncRunner  # noqa: E402

DAY_MS = 86_400_000
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


def load_account(path: str) -> dict:
    account = json.load(open(path))
    host = urllib.parse.urlparse(account["api_base"]).hostname
    if host not in LOCAL_HOSTS:
        sys.exit(f"Refusing to run against {host}: these tests only run against a local Jiten.")
    return account


class Checks:
    def __init__(self) -> None:
        self.results: list[tuple[bool, str, str]] = []

    def __call__(self, name: str, ok: bool, detail: str = "") -> bool:
        self.results.append((bool(ok), name, detail))
        print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail and not ok else ""))
        return bool(ok)

    def note(self, text: str) -> None:
        print(f"    note: {text}")

    @property
    def failed(self) -> list[tuple[bool, str, str]]:
        return [r for r in self.results if not r[0]]


class Api:
    def __init__(self, account: dict):
        self.base = account["api_base"].rstrip("/")
        self.key = account["api_key"]

    def call(self, method: str, path: str, body=None, raw: bool = False):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method, headers={
            "X-Api-Key": self.key, "Content-Type": "application/json", "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=300) as resp:
            content = resp.read()
        if raw:
            return content
        return json.loads(content) if content else None

    def resolve_many(self, pairs: list[tuple[str, str]], parse: bool = False) -> dict[tuple[str, str], tuple[int, int] | None]:
        out: dict[tuple[str, str], tuple[int, int] | None] = {p: None for p in pairs}
        for i in range(0, len(pairs), 500):
            res = self.call("POST", "/api/user/vocabulary/resolve-words",
                            {"pairs": [{"word": w, "reading": r} for w, r in pairs[i:i + 500]], "parseWords": parse})
            for hit in res.get("resolved") or []:
                out[(hit["word"], hit["reading"])] = (hit["wordId"], hit["readingIndex"])
        return out

    def resolve(self, word: str, reading: str = "", parse: bool = False) -> tuple[int, int] | None:
        return self.resolve_many([(word, reading)], parse)[(word, reading)]

    def cards(self) -> dict[tuple[int, int], dict]:
        return {(c["wordId"], c["readingIndex"]): c for c in self.call("GET", "/api/user/vocabulary/cards")}

    def history(self, key: tuple[int, int]) -> list[dict]:
        return self.call("GET", f"/api/srs/review-history/{key[0]}/{key[1]}")["reviews"]

    def archive(self) -> list[dict]:
        rows, offset = [], 0
        while True:
            page = self.call("GET", f"/api/user/vocabulary/archive?offset={offset}&limit=200")
            items = page.get("data") or page.get("items") or []
            rows += items
            if len(items) < 200:
                return rows
            offset += 200

    def review(self, key: tuple[int, int], rating: int = 3) -> None:
        self.call("POST", "/api/srs/review", {"wordId": key[0], "readingIndex": key[1], "rating": rating})

    def set_state(self, key: tuple[int, int], action: str) -> None:
        """action: add (Mastered), blacklist, forget."""
        self.call("POST", f"/api/user/vocabulary/{action}/{key[0]}/{key[1]}")


class InlineExecutor:
    """Runs each step immediately on the calling thread."""

    def __init__(self, col):
        self.col = col

    def run(self, fn, on_success, on_failure, *, with_collection, label):
        try:
            value = fn(self.col) if with_collection else fn()
        except Exception as error:  # noqa: BLE001
            on_failure(error)
            return
        on_success(value)


def parse_ts(ts: str | None) -> datetime | None:
    if not ts:
        return None
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class AnkiFixture:
    """A throwaway collection with helpers to shape cards and review history."""

    def __init__(self, prefix: str = "jiten-test-", path: str | None = None):
        self.dir = tempfile.mkdtemp(prefix=prefix)
        self.path = path or os.path.join(self.dir, "collection.anki2")
        self.col = Collection(self.path)
        self.now_ms = int(time.time() * 1000)
        self._seq = 0

    def note_type(self, name: str, fields: list[str], front: str, back: str = "{{FrontSide}}",
                  extra_templates: list[tuple[str, str, str]] = ()) -> dict:
        model = self.col.models.new(name)
        for f in fields:
            self.col.models.add_field(model, self.col.models.new_field(f))
        t = self.col.models.new_template("Card 1")
        t["qfmt"], t["afmt"] = front, back
        self.col.models.add_template(model, t)
        for tname, q, a in extra_templates:
            t2 = self.col.models.new_template(tname)
            t2["qfmt"], t2["afmt"] = q, a
            self.col.models.add_template(model, t2)
        self.col.models.add(model)
        return self.col.models.by_name(name)

    def add(self, model: dict, deck_id: int, values: dict[str, str]) -> list[int]:
        note = self.col.new_note(model)
        for k, v in values.items():
            note[k] = v
        self.col.add_note(note, deck_id)
        return [c.id for c in sorted(note.cards(), key=lambda c: c.ord)]

    def revlog(self, card_id: int, at_ms: int, ease: int = 3, rtype: int = 1, factor: int = 2500,
               ivl: int = 10, time_ms: int = 4000) -> int:
        rid = at_ms
        while self.col.db.scalar("select 1 from revlog where id = ?", rid):
            rid += 1
        self.col.db.execute("insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type)"
                            " values (?, ?, -1, ?, ?, 5, ?, ?, ?)", rid, card_id, ease, ivl, factor, time_ms, rtype)
        return rid

    def make_review(self, card_id: int, days_ago=(30, 10), due_in: int = 10, ivl: int | None = None) -> None:
        self.col.db.execute("update cards set type=2, queue=2, due=?, ivl=?, factor=2500, reps=?, mod=? where id=?",
                            self.col.sched.today + due_in, ivl or max(1, due_in), len(days_ago), int(time.time()),
                            card_id)
        for d in days_ago:
            self.revlog(card_id, self.now_ms - int(d * DAY_MS))

    def set_due(self, card_id: int, due_in: int) -> None:
        self.col.db.execute("update cards set due=?, ivl=?, mod=mod+1 where id=?",
                            self.col.sched.today + due_in, max(1, due_in), card_id)

    def rated_ms(self, card_id: int) -> list[int]:
        return self.col.db.list("select id from revlog where cid=? and ease between 1 and 4"
                                " and not (type = 3 and factor = 0) order by id", card_id)

    def dump(self) -> dict:
        """Every row of every table, for proving the collection wasn't changed."""
        tables = self.col.db.list("select name from sqlite_master where type='table' order by name")
        return {t: sorted(map(repr, self.col.db.all(f"select * from {t}"))) for t in tables}

    def close(self) -> None:
        self.col.close()


class Syncer:
    """The add-on's real sync code, minus Qt, against one collection and one Jiten account."""

    def __init__(self, fixture: AnkiFixture, account: dict, decks: list[DeckSync], parse_words: bool = False,
                 state_path: str | None = None, profile: str = "Test"):
        if parse_words:
            decks = [
                DeckSync(
                    d.deck_id,
                    d.deck_name,
                    {
                        mid: NoteTypeMapping(
                            m.mid, m.name, m.word_field, m.reading_field, m.template_ord, m.template_name,
                            parse_words=True, word_ord=m.word_ord, reading_ord=m.reading_ord,
                        )
                        for mid, m in d.note_types.items()
                    },
                )
                for d in decks
            ]
        self.settings = Settings(api_key=account["api_key"], api_base=account["api_base"], decks=decks)
        self.finished: list[PushResult] = []
        self.runner = SyncRunner(InlineExecutor(fixture.col),
                                 SnapshotStore(state_path or os.path.join(fixture.dir, "state.sqlite")),
                                 lambda: self.settings, lambda: profile, self.finished.append, JitenClient)

    def sync(self, full: bool = False) -> PushResult:
        if not self.runner.start(full=full):
            raise RuntimeError("a push is already running")
        return self.finished[-1]


def deck(deck_id: int, name: str, model: dict, word: str, reading: str = "", ord_: int = 0,
         parse_words: bool = False) -> DeckSync:
    return DeckSync(deck_id=deck_id, deck_name=name, note_types={model["id"]: NoteTypeMapping(
        mid=model["id"], name=model["name"], word_field=word, reading_field=reading, template_ord=ord_,
        template_name=f"Card {ord_ + 1}", parse_words=parse_words)})


def rated_iso(ms_list: list[int]) -> list[str]:
    """Anki review ids → the timestamps the add-on sends (same-second collisions nudged)."""
    from jiten_sync.mapping import RevlogRow, review_times, _safe_iso
    rows = [RevlogRow(id=m, ease=3, time=0, type=1, factor=2500) for m in ms_list]
    return [_safe_iso(t) for t in review_times(rows)]


def same_instant(a: str | None, b: str | None, tolerance: float = 1.0) -> bool:
    pa, pb = parse_ts(a), parse_ts(b)
    return pa is not None and pb is not None and abs((pa - pb).total_seconds()) <= tolerance


def summary(checks: Checks) -> int:
    failed = checks.failed
    print(f"\n{len(checks.results) - len(failed)}/{len(checks.results)} checks passed.")
    for _, name, detail in failed:
        print(f"  FAILED: {name}" + (f" ({detail})" if detail else ""))
    return 1 if failed else 0
