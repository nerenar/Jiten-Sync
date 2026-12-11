"""Remembers what was last sent to Jiten, per card, so each push only sends what changed.

A card's signature captures what Jiten actually uses from it: how many real answers it has and
when the newest one was, whether it's suspended, new or in study, the fingerprint of its field
mapping, and a hash of the word and reading text.

- Counting answers, not just taking the newest, means reviews synced in later from a phone, which
  can be older than reviews already sent from the desktop, are still picked up.
- Jiten only takes Anki's schedule when Anki has a newer review, so changes that don't add a review
  (moving a card, flagging it, a manual reschedule, FSRS rescheduling after optimising) don't resend
  it. A card with no real answers falls back to its newest review log entry of any kind.
- Hashing the text rather than using the note's modification time means editing an unrelated field,
  like the meaning, doesn't resend the card, and an edit is never missed because Anki stores
  modification times in whole seconds.

Stored in a small SQLite file in the add-on's ``user_files`` folder, which survives add-on updates.
Each call opens its own connection because pushes run on background threads.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import closing


def content_hash(word_value: str, reading_value: str) -> str:
    """Short hash of the raw word and reading field values."""
    return hashlib.sha1(f"{word_value}\x1f{reading_value}".encode("utf-8")).hexdigest()[:10]


def signature(rated_count: int, newest_review_id: int | None, queue_class: str, mapping_fp: str,
              content: str) -> str:
    """``newest_review_id`` is the newest real answer, or for a card without one, its newest review
    log entry of any kind. ``queue_class`` is ``s`` (suspended), ``n`` (new) or ``a`` (in study)."""
    return f"{rated_count or 0}:{newest_review_id or 0}:{queue_class}:{mapping_fp}:{content}"


def changed_cards(current: dict[int, str], previous: dict[int, str]) -> list[int]:
    """Card ids whose signature differs from the last one sent, or that were never sent. Sorted so
    pushes are deterministic."""
    return sorted(cid for cid, sig in current.items() if previous.get(cid) != sig)


class SnapshotStore:
    def __init__(self, path: str):
        self.path = path
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with closing(self._connect()) as db, db:
            db.execute(
                "create table if not exists sent ("
                " profile text not null, card_id integer not null, sig text not null,"
                " primary key (profile, card_id))"
            )
            db.execute("create table if not exists meta (profile text primary key, data text not null)")
            # Cached Jiten word matches (word_id -1 means no match), keyed by server and parse mode.
            db.execute(
                "create table if not exists resolved ("
                " base text not null, parse integer not null, word text not null, reading text not null,"
                " word_id integer not null, reading_index integer not null, at real not null,"
                " primary key (base, parse, word, reading))"
            )
            # Which card feeds each Jiten word, per profile and Jiten account (see dedupe.py).
            db.execute(
                "create table if not exists owners ("
                " profile text not null, word_id integer not null, reading_index integer not null,"
                " card_id integer not null, primary key (profile, word_id, reading_index))"
            )

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=30)

    def load(self, profile: str) -> dict[int, str]:
        with closing(self._connect()) as db:
            rows = db.execute("select card_id, sig from sent where profile = ?", (profile,)).fetchall()
        return {int(cid): sig for cid, sig in rows}

    def record(self, profile: str, sigs: dict[int, str]) -> None:
        if not sigs:
            return
        with closing(self._connect()) as db, db:
            db.executemany(
                "insert into sent (profile, card_id, sig) values (?, ?, ?)"
                " on conflict (profile, card_id) do update set sig = excluded.sig",
                [(profile, cid, sig) for cid, sig in sigs.items()],
            )

    def forget(self, profile: str, card_ids: list[int]) -> None:
        """Drops entries for cards no longer in any configured deck. Only tidies the local file
        and never changes anything on Jiten."""
        if not card_ids:
            return
        with closing(self._connect()) as db, db:
            db.executemany("delete from sent where profile = ? and card_id = ?",
                           [(profile, cid) for cid in card_ids])

    def clear(self, profile: str) -> None:
        with closing(self._connect()) as db, db:
            db.execute("delete from sent where profile = ?", (profile,))

    def get_resolved(self, base: str, parse: bool, now: float, max_age_matched: float,
                     max_age_unmatched: float) -> dict[tuple[str, str], tuple[int, int] | None]:
        """Cached resolutions that are still fresh. Matches are kept longer than misses, since a miss
        can turn into a match when Jiten's dictionary is updated."""
        with closing(self._connect()) as db:
            rows = db.execute("select word, reading, word_id, reading_index, at from resolved"
                              " where base = ? and parse = ?", (base, int(parse))).fetchall()
        result: dict[tuple[str, str], tuple[int, int] | None] = {}
        for word, reading, word_id, reading_index, at in rows:
            if word_id < 0:
                if now - at <= max_age_unmatched:
                    result[(word, reading)] = None
            elif now - at <= max_age_matched:
                result[(word, reading)] = (word_id, reading_index)
        return result

    def put_resolved(self, base: str, parse: bool, results: dict[tuple[str, str], tuple[int, int] | None],
                     now: float) -> None:
        if not results:
            return
        rows = [(base, int(parse), w, r, key[0] if key else -1, key[1] if key else -1, now)
                for (w, r), key in results.items()]
        with closing(self._connect()) as db, db:
            db.executemany(
                "insert into resolved (base, parse, word, reading, word_id, reading_index, at)"
                " values (?, ?, ?, ?, ?, ?, ?) on conflict (base, parse, word, reading) do update set"
                " word_id = excluded.word_id, reading_index = excluded.reading_index, at = excluded.at", rows)

    def load_owners(self, profile: str) -> dict[tuple[int, int], int]:
        with closing(self._connect()) as db:
            rows = db.execute("select word_id, reading_index, card_id from owners where profile = ?",
                              (profile,)).fetchall()
        return {(w, r): c for w, r, c in rows}

    def save_owners(self, profile: str, owners: dict[tuple[int, int], int]) -> None:
        with closing(self._connect()) as db, db:
            db.executemany(
                "insert into owners (profile, word_id, reading_index, card_id) values (?, ?, ?, ?)"
                " on conflict (profile, word_id, reading_index) do update set card_id = excluded.card_id",
                [(profile, w, r, c) for (w, r), c in owners.items()])

    def get_meta(self, profile: str) -> dict:
        with closing(self._connect()) as db:
            row = db.execute("select data from meta where profile = ?", (profile,)).fetchone()
        return json.loads(row[0]) if row else {}

    def set_meta(self, profile: str, data: dict) -> None:
        with closing(self._connect()) as db, db:
            db.execute(
                "insert into meta (profile, data) values (?, ?)"
                " on conflict (profile) do update set data = excluded.data",
                (profile, json.dumps(data, ensure_ascii=False)),
            )


def profile_key(profile_name: str, base_url: str, jiten_user_id: str) -> str:
    """Sync state is kept per Anki profile, Jiten server and Jiten account, so switching the API key
    to another account, or pointing the add-on at another server, starts fresh instead of skipping
    that account's history."""
    return f"{profile_name}|{base_url}|{jiten_user_id}"
