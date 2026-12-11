"""Reads cards and review logs from the Anki collection.

Every function here takes the collection explicitly and only reads from it. They run inside a
background collection operation, while network calls happen separately without holding the collection.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from . import mapping
from .furigana import furigana_to_reading, word_from_field
from .settings import NoteTypeMapping, Settings
from .snapshot import content_hash, signature

# Real answers, as mapping.rated_reviews counts them: ratings 1-4 that aren't cram (see mapping.is_cram).
_RATED = "r.ease between 1 and 4 and not (r.type = 3 and r.factor = 0)"

FIELD_SEPARATOR = "\x1f"


def _ids(values) -> str:
    return "(" + ",".join(str(int(v)) for v in values) + ")"


@dataclass
class Scan:
    current: dict[int, str] = field(default_factory=dict)  # card id → signature
    deck_of: dict[int, int] = field(default_factory=dict)  # card id → index into settings.decks
    parse_of: dict[int, bool] = field(default_factory=dict)  # card id → note type's parse_words
    missing_decks: list[str] = field(default_factory=list)
    # Cards that would be sent (studied, not suspended, word present): card id → (word, reading),
    # used to find notes that land on the same Jiten word.
    texts: dict[int, tuple[str, str]] = field(default_factory=dict)
    review_counts: dict[int, int] = field(default_factory=dict)
    # Mappings that no longer fit the collection (a field renamed or removed, a note type or card type
    # deleted). Their cards are held: not sent, not recorded and not forgotten, so they pick up where
    # they left off once the mapping is fixed.
    problems: list[str] = field(default_factory=list)
    unmapped_note_types: list[str] = field(default_factory=list)
    held: set[int] = field(default_factory=set)
    present_decks: set[int] = field(default_factory=set)
    deck_names: dict[int, str] = field(default_factory=dict)  # deck id → live deck name in Anki
    token_of: dict[int, str] = field(default_factory=dict)  # card id → confirmation token for its deck/mapping


@dataclass
class ChunkBuild:
    entries: list[tuple[int, dict]] = field(default_factory=list)  # (card id, payload) to send
    # Sent card id → every card recorded once its entry is confirmed: itself plus duplicates folded into it.
    covers: dict[int, list[int]] = field(default_factory=dict)
    noop_ids: list[int] = field(default_factory=list)  # cards checked but not sent (new, suspended, no word)
    skipped: Counter = field(default_factory=Counter)


def scan(col: Any, settings: Settings) -> Scan:
    """Current signature of every card that the configuration says to sync.

    A card counts when it is in a configured deck or one of its subdecks (including cards
    temporarily moved to a filtered deck), its note type is mapped, and it is the mapped card
    template. If two configured decks overlap, the first one listed wins.
    """
    result = Scan()
    unmapped_checks: list[tuple[str, str, str]] = []
    for index, deck in enumerate(settings.decks):
        live = col.decks.get(deck.deck_id, default=False)
        if not live:
            result.missing_decks.append(deck.deck_name)
            continue
        live_name = live["name"] if isinstance(live, dict) and live.get("name") else deck.deck_name
        result.present_decks.add(deck.deck_id)
        result.deck_names[deck.deck_id] = live_name
        if not deck.note_types:
            continue
        deck_ids = _ids(col.decks.deck_and_child_ids(deck.deck_id))
        broken = {}
        for mid, m in deck.note_types.items():
            problem = mapping_problem(col, live_name, m)
            if problem:
                broken[mid] = problem
                result.problems.append(problem)
        fingerprints = {mid: m.fingerprint() for mid, m in deck.note_types.items()}
        field_positions = {mid: _field_positions(col, m) for mid, m in deck.note_types.items() if mid not in broken}
        model_filters = [f"(n.mid = {int(mid)} and c.ord = {int(m.template_ord)})"
                         for mid, m in deck.note_types.items() if mid not in broken]
        model_filters += [f"n.mid = {int(mid)}" for mid in broken]
        rows = col.db.all(
            "select c.id, n.mid, c.ord, c.queue, c.type, n.flds,"
            f" (select count(*) from revlog r where r.cid = c.id and {_RATED}),"
            f" (select max(r.id) from revlog r where r.cid = c.id and {_RATED}),"
            " (select max(r.id) from revlog r where r.cid = c.id and not (r.type = 3 and r.factor = 0))"
            " from cards c join notes n on n.id = c.nid"
            f" where (c.did in {deck_ids} or c.odid in {deck_ids}) and ({' or '.join(model_filters)})"
        )
        for card_id, mid, ord_, queue, ctype, flds, rated, newest_rated, newest_any in rows:
            m = deck.note_types.get(mid)
            if m is None or card_id in result.current or card_id in result.held:
                continue
            if mid in broken:
                result.held.add(card_id)
                continue
            if ord_ != m.template_ord:
                continue
            values = flds.split(FIELD_SEPARATOR)
            word_pos, reading_pos = field_positions[mid]
            raw_word = _at(values, word_pos)
            raw_reading = "" if m.parse_words else _at(values, reading_pos)
            content = content_hash(raw_word, raw_reading)
            klass = mapping.queue_class(queue, ctype)
            newest = newest_rated if rated else newest_any
            result.current[card_id] = signature(rated, newest, klass, fingerprints[mid], content)
            result.deck_of[card_id] = index
            result.parse_of[card_id] = m.parse_words
            result.token_of[card_id] = f"{deck.deck_id}:{mid}:{fingerprints[mid]}"
            if klass != "a":
                continue
            word = word_from_field(raw_word) if word_pos is not None else ""
            if word:
                reading = "" if m.parse_words else (furigana_to_reading(raw_reading) if reading_pos is not None else "")
                result.texts[card_id] = (word, reading)
                result.review_counts[card_id] = rated
        unmapped_checks.append((live_name, deck_ids, _ids(deck.note_types)))

    # Check unmapped note types after every deck is scanned so overlapping parent/subdeck configs
    # don't falsely report a note type that is mapped on the other deck.
    for live_name, deck_ids, mapped_mids in unmapped_checks:
        unmapped_rows = col.db.all(
            "select c.id, n.mid from cards c join notes n on n.id = c.nid"
            f" where (c.did in {deck_ids} or c.odid in {deck_ids})"
            f" and n.mid not in {mapped_mids} and c.queue not in (-1, 0) and c.type != 0"
        )
        unmapped_counts: Counter = Counter(
            mid for cid, mid in unmapped_rows if cid not in result.current and cid not in result.held
        )
        for mid, count in unmapped_counts.most_common():
            model = col.models.get(mid)
            if model:
                label = "card" if count == 1 else "cards"
                result.unmapped_note_types.append(f"{live_name} → {model['name']} ({count} studied {label})")
    return result


def mapping_problem(col: Any, deck_name: str, m: NoteTypeMapping) -> str | None:
    """Why a saved note type mapping no longer fits the collection, or None."""
    where = f"Deck \"{deck_name}\", note type \"{m.name}\""
    model = col.models.get(m.mid)
    if not model:
        return f"{where} no longer exists. Edit this deck in Tools → Jiten Sync…"
    names = col.models.field_names(model)
    checks = [("word", m.word_field, m.word_ord)]
    if not m.parse_words:
        checks.append(("reading", m.reading_field, m.reading_ord))
    for label, name, ord_ in checks:
        if name and name not in names:
            hint = ""
            if ord_ is not None and 0 <= ord_ < len(names) and names[ord_] not in (m.word_field, m.reading_field):
                hint = f" The field in its place is now called \"{names[ord_]}\"."
            return (f"{where}: the {label} field \"{name}\" was renamed or removed.{hint}"
                    " Cards of this note type are paused until you re-select the field in Tools → Jiten Sync…")
    if not any(t["ord"] == m.template_ord for t in model["tmpls"]):
        return (f"{where}: the card type \"{m.template_name}\" was removed."
                " Cards of this note type are paused until you edit this deck in Tools → Jiten Sync…")
    return None


def _field_positions(col: Any, m: NoteTypeMapping) -> tuple[int | None, int | None]:
    model = col.models.get(m.mid)
    names = col.models.field_names(model) if model else []
    word = names.index(m.word_field) if m.word_field in names else None
    reading = names.index(m.reading_field) if m.reading_field and m.reading_field in names else None
    return word, reading


def _at(values: list[str], position: int | None) -> str:
    return values[position] if position is not None and position < len(values) else ""


def note_types_in_deck(col: Any, deck_id: int) -> list[tuple[int, str, int]]:
    """(note type id, name, card count) for every note type with cards in the deck or its subdecks."""
    deck_ids = _ids(col.decks.deck_and_child_ids(deck_id))
    rows = col.db.all(
        "select n.mid, count(*) from cards c join notes n on n.id = c.nid"
        f" where c.did in {deck_ids} or c.odid in {deck_ids} group by n.mid"
    )
    result = []
    for mid, count in rows:
        model = col.models.get(mid)
        if model:
            result.append((mid, model["name"], count))
    return sorted(result, key=lambda r: -r[2])


def sample_notes(col: Any, deck_id: int, mid: int, limit: int = 30) -> list[list[str]]:
    """Field values of up to ``limit`` notes of one note type in the deck, newest first, for previews
    in the settings."""
    deck_ids = _ids(col.decks.deck_and_child_ids(deck_id))
    rows = col.db.all(
        "select distinct n.id, n.flds from cards c join notes n on n.id = c.nid"
        f" where n.mid = ? and (c.did in {deck_ids} or c.odid in {deck_ids})"
        " order by n.id desc limit ?", mid, limit)
    return [flds.split(FIELD_SEPARATOR) for _, flds in rows]


_TEMPLATE_REF = re.compile(r"\{\{([^}]+)\}\}")
_SPECIAL_REFS = {"FrontSide", "Tags", "Type", "Deck", "Subdeck", "Card", "CardFlag", "CardID"}


def front_fields(qfmt: str) -> list[str]:
    """Field names shown on a card template's front, in order.

    ``{{furigana:Expression}}`` and similar filters count as ``Expression``. Conditional sections
    (``{{#Field}}``, ``{{^Field}}``, ``{{/Field}}``) and Anki's built-in names don't count.
    """
    names: list[str] = []
    for ref in _TEMPLATE_REF.findall(qfmt or ""):
        ref = ref.strip()
        if not ref or ref[0] in "#^/!":
            continue
        name = ref.split(":")[-1].strip()
        if name and name not in _SPECIAL_REFS and name not in names:
            names.append(name)
    return names


def newest_reviews(col: Any, card_ids: list[int]) -> dict[int, float | None]:
    """Epoch second of each card's newest review as the sync would send it: its newest real answer,
    otherwise its newest review log entry of any other kind (cram answers never count), and finally
    the card's modification time, matching ``mapping.last_review_epoch``."""
    result: dict[int, float | None] = {cid: None for cid in card_ids}
    for i in range(0, len(card_ids), 5000):
        ids = _ids(card_ids[i:i + 5000])
        for cid, newest in col.db.all(f"select cid, max(id) from revlog r where cid in {ids} and {_RATED} group by cid"):
            result[cid] = float(newest // 1000)
        for cid, newest in col.db.all(f"select cid, max(id) from revlog r where cid in {ids}"
                                      " and not (r.type = 3 and r.factor = 0) group by cid"):
            if result.get(cid) is None:
                result[cid] = float(newest // 1000)
    missing = [cid for cid, ts in result.items() if ts is None]
    for i in range(0, len(missing), 5000):
        for cid, mod in col.db.all(f"select id, mod from cards where id in {_ids(missing[i:i + 5000])} and mod > 0"):
            result[cid] = float(mod)
    return result


def anki_day(col: Any) -> tuple[int, float]:
    """(Anki's current day number, epoch second that day began)."""
    return col.sched.today, mapping.day_start_from_cutoff(col.sched.day_cutoff)


def build_chunk(col: Any, settings: Settings, current_scan: Scan, card_ids: list[int]) -> ChunkBuild:
    """Builds the import entries for a batch of changed cards."""
    out = ChunkBuild()
    if not card_ids:
        return out

    today, day_start = anki_day(col)
    cards = _load_cards(col, card_ids)
    revlog = _load_revlog(col, card_ids)
    field_names: dict[int, list[str]] = {}

    candidates: list[tuple[int, dict]] = []
    for card in cards:
        deck = settings.decks[current_scan.deck_of[card.card_id]]
        m = deck.note_types.get(card.mid)
        reason = _skip(card, m)
        word = reading = ""
        if reason is None:
            names = field_names.get(card.mid)
            if names is None:
                model = col.models.get(card.mid)
                names = col.models.field_names(model) if model else []
                field_names[card.mid] = names
            word, reading, reason = _word_and_reading(card, names, m)
        if reason is not None:
            out.noop_ids.append(card.card_id)
            out.skipped[reason] += 1
            continue

        state = col.get_card(card.card_id).memory_state
        memory = (state.stability, state.difficulty) if state is not None else None
        payload = mapping.build_payload(card, word, reading, revlog.get(card.card_id, []), memory, today, day_start)
        candidates.append((card.card_id, payload))

    kept, folded = mapping.dedupe_payloads(candidates)
    out.entries = kept
    out.covers = {cid: [cid] + folded.get(cid, []) for cid, _ in kept}
    count = sum(len(ids) for ids in folded.values())
    if count:
        out.skipped["duplicate word"] += count
    return out


def _skip(card: mapping.CardRow, m: NoteTypeMapping | None) -> str | None:
    if m is None:
        return "note type not mapped"
    return mapping.skip_reason(card)


def _word_and_reading(card: mapping.CardRow, names: list[str], m: NoteTypeMapping) -> tuple[str, str, str | None]:
    if m.word_field not in names:
        return "", "", "word field missing"
    word = word_from_field(_field(card, names, m.word_field))
    if not word:
        return "", "", "empty word"
    reading = ""
    if not m.parse_words and m.reading_field and m.reading_field in names:
        reading = furigana_to_reading(_field(card, names, m.reading_field))
    return word, reading, None


def _field(card: mapping.CardRow, names: list[str], name: str) -> str:
    index = names.index(name)
    return card.fields[index] if index < len(card.fields) else ""


def _load_cards(col: Any, card_ids: list[int]) -> list[mapping.CardRow]:
    rows = col.db.all(
        "select c.id, c.nid, n.mid, c.ord, c.queue, c.type, c.due, c.odue, c.odid,"
        " c.ivl, c.factor, c.lapses, c.reps, c.mod, n.flds"
        f" from cards c join notes n on n.id = c.nid where c.id in {_ids(card_ids)}"
    )
    cards = []
    for r in rows:
        cards.append(mapping.CardRow(
            card_id=r[0], note_id=r[1], mid=r[2], ord=r[3], queue=r[4], type=r[5], due=r[6], odue=r[7],
            odid=r[8], ivl=r[9], factor=r[10], lapses=r[11], reps=r[12], mod=r[13],
            fields=r[14].split(FIELD_SEPARATOR),
        ))
    return cards


def _load_revlog(col: Any, card_ids: list[int]) -> dict[int, list[mapping.RevlogRow]]:
    rows = col.db.all(
        f"select cid, id, ease, time, type, factor from revlog where cid in {_ids(card_ids)} order by id"
    )
    result: dict[int, list[mapping.RevlogRow]] = {}
    for cid, rid, ease, time_ms, rtype, factor in rows:
        result.setdefault(cid, []).append(
            mapping.RevlogRow(id=rid, ease=ease, time=time_ms, type=rtype, factor=factor))
    return result
