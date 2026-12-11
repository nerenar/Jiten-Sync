"""Converts an Anki card and its review log into one entry of Jiten's import request.

Pure functions only, with no Anki imports, so the conversion rules can be tested outside Anki.
The payload shape matches what the browser wizard posts to
``POST /api/user/vocabulary/import-from-anki`` (``AnkiImportRequest`` on the server).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

FSRS_LEARNING = 1
FSRS_REVIEW = 2
FSRS_RELEARNING = 3

QUEUE_SUSPENDED = -1
QUEUE_NEW = 0

TYPE_NEW = 0
TYPE_LEARNING = 1
TYPE_REVIEW = 2
TYPE_RELEARNING = 3

# Anki revlog.type → Jiten state at the time of the review. Filtered-deck, manual and rescheduled
# entries have no Jiten equivalent and are left without a state, as the wizard does.
REVLOG_STATE = {0: FSRS_LEARNING, 1: FSRS_REVIEW, 2: FSRS_RELEARNING}

# Anki stores intraday learning due times as epoch seconds and everything else as a day number
# counted from collection creation. Day numbers stay tiny, so magnitude tells the two apart even for
# buried and filtered cards, whose queue no longer says which form `due` is in.
EPOCH_SECONDS_THRESHOLD = 1_000_000_000

DAY_SECONDS = 86_400


@dataclass
class CardRow:
    card_id: int
    note_id: int
    mid: int
    ord: int
    queue: int
    type: int
    due: int
    odue: int
    odid: int
    ivl: int
    factor: int
    lapses: int
    reps: int
    mod: int
    fields: list[str] = field(default_factory=list)


@dataclass
class RevlogRow:
    id: int  # epoch milliseconds
    ease: int  # 1-4 for real answers, 0 for manual reschedules
    time: int  # answer duration in milliseconds
    type: int
    factor: int | None = None  # 0 for cram answers


REVLOG_FILTERED = 3


def is_cram(row: RevlogRow) -> bool:
    """An answer in a filtered deck with rescheduling turned off (or a preview). It leaves the card's
    schedule untouched, so it isn't a review. Anki's own FSRS ignores these the same way: filtered
    type with an ease factor of 0."""
    return row.type == REVLOG_FILTERED and row.factor == 0


def queue_class(queue: int, card_type: int) -> str:
    """``s`` for suspended, ``n`` for new, ``a`` for in study. Burying or moving a card to a filtered
    deck changes its queue but not what is sent, so only these three are told apart."""
    if queue == QUEUE_SUSPENDED:
        return "s"
    if queue == QUEUE_NEW or card_type == TYPE_NEW:
        return "n"
    return "a"


def skip_reason(card: CardRow) -> str | None:
    """Why a card isn't sent, or None. New and suspended cards are skipped, matching the wizard."""
    if card.queue == QUEUE_SUSPENDED:
        return "suspended"
    if card.queue == QUEUE_NEW or card.type == TYPE_NEW:
        return "new"
    return None


def card_state(card: CardRow) -> int:
    """Learning cards (including relearning) map to Learning, everything else to Review.

    Uses the card type rather than the queue so buried cards keep their real state. For cards that
    aren't buried this gives the same answer as the wizard, which maps queue 1 and 3 to Learning.
    """
    if card.type in (TYPE_LEARNING, TYPE_RELEARNING):
        return FSRS_LEARNING
    return FSRS_REVIEW


def rated_reviews(revlog: list[RevlogRow]) -> list[RevlogRow]:
    """Real answers only (ratings 1-4, not cram), oldest first. Jiten drops anything else."""
    return sorted((r for r in revlog if 1 <= r.ease <= 4 and not is_cram(r)), key=lambda r: r.id)


def review_times(rated: list[RevlogRow]) -> list[float]:
    """Epoch seconds for each rated review, oldest first: whole seconds, no two the same.

    Whole seconds because that's the resolution Jiten compares reviews at, and because Jiten's
    archive keeps review times as whole seconds counted from a card's first review. A restored card
    whose reviews carried other fractions of a second would come back up to a second early, and
    re-sending the same history would then store each review a second time. With whole seconds the
    archived and re-sent times are identical.

    Jiten also treats two reviews of a card in the same second as one, so a fast Again-then-Good
    would lose the Good. A review that shares a second with the one before it is moved to the next
    free second: a shift of under a second per review, always the same for the same history, so
    re-sending stays duplicate-free.
    """
    times: list[float] = []
    previous_second: int | None = None
    for r in rated:
        second = r.id // 1000
        if previous_second is not None and second <= previous_second:
            second = previous_second + 1
        times.append(float(second))
        previous_second = second
    return times


def last_review_epoch(card: CardRow, revlog: list[RevlogRow]) -> float | None:
    """Newest real answer, as sent in the review log.

    A studied card without usable answers (for example one imported with its schedule but no
    history) falls back to its newest review log entry of any kind, such as a manual reschedule,
    and only then to the card's modification time, as the wizard does. Without a last review Jiten
    would drop the card. The modification time comes last because flagging or moving a card changes
    it, which would make Jiten think there was a newer review.
    """
    times = review_times(rated_reviews(revlog))
    if times:
        return times[-1]
    other = [r.id for r in revlog if not is_cram(r)]
    if other:
        return max(other) / 1000
    if card.mod > 0:
        return float(card.mod)
    return None


def day_start_from_cutoff(day_cutoff: float) -> float:
    """Epoch second the current Anki day began, from Anki's ``col.sched.day_cutoff`` (tomorrow's
    rollover). Uses a local calendar day rather than subtracting 86,400 s so a 23-hour
    spring-forward day with a midnight rollover doesn't land on the previous day."""
    try:
        return (datetime.fromtimestamp(day_cutoff) - timedelta(days=1)).timestamp()
    except (OverflowError, OSError, ValueError):
        return float(day_cutoff - DAY_SECONDS)


def due_epoch(card: CardRow, today: int, day_start: float) -> float:
    """When the card is next due, in epoch seconds.

    ``today`` is Anki's current day number (``col.sched.today``) and ``day_start`` the epoch second
    the current Anki day began (from ``day_start_from_cutoff(col.sched.day_cutoff)``). Cards in a
    filtered deck carry their real due date in ``odue``.
    """
    raw = card.odue if (card.odid and (card.odue or card.type == TYPE_REVIEW)) else card.due
    if raw > EPOCH_SECONDS_THRESHOLD:
        return float(raw)
    # Whole calendar days in local time, not multiples of 24 hours: across a daylight-saving change
    # the latter lands an hour off, which with a midnight day start is the previous day.
    try:
        start = datetime.fromtimestamp(day_start)
        return (start + timedelta(days=raw - today)).timestamp()
    except (OverflowError, OSError, ValueError):
        return day_start + (raw - today) * DAY_SECONDS


def stability_difficulty(card: CardRow, memory_state: tuple[float, float] | None) -> tuple[float, float]:
    """Anki's real FSRS memory state when it has one, otherwise the wizard's approximation from the
    interval and ease factor."""
    if memory_state is not None:
        stability, difficulty = float(memory_state[0]), float(memory_state[1])
        if math.isfinite(stability) and math.isfinite(difficulty):
            return max(0.0, stability), _clamp(difficulty, 1.0, 10.0)
    stability = float(card.ivl) if card.ivl > 0 else 0.0
    difficulty = _clamp(10 - (card.factor - 1300) / 170.0, 1.0, 10.0)
    return stability, difficulty


def build_payload(
    card: CardRow,
    word: str,
    reading: str,
    revlog: list[RevlogRow],
    memory_state: tuple[float, float] | None,
    today: int,
    day_start: float,
) -> dict:
    """One ``{Card, ReviewLogs}`` entry for the import request."""
    last_review = last_review_epoch(card, revlog)
    due = _safe_iso(due_epoch(card, today, day_start)) or _safe_iso(last_review) or iso_utc(_now())
    stability, difficulty = stability_difficulty(card, memory_state)

    card_part: dict = {
        "Word": word,
        "Stability": stability,
        "Difficulty": difficulty,
        "Reps": max(0, int(card.reps or 0)),
        "Lapses": max(0, int(card.lapses or 0)),
        "Due": due,
        "State": card_state(card),
    }
    if reading:
        card_part["Reading"] = reading
    last_review_iso = _safe_iso(last_review)
    if last_review_iso:
        card_part["LastReview"] = last_review_iso

    logs = []
    rated = rated_reviews(revlog)
    for r, when in zip(rated, review_times(rated)):
        stamp = _safe_iso(when)
        if not stamp:
            continue
        duration = max(0, min(int(r.time or 0), 3_600_000))
        log: dict = {"Rating": r.ease, "ReviewDateTime": stamp, "ReviewDuration": duration}
        state = REVLOG_STATE.get(r.type)
        if state is not None:
            log["State"] = state
        logs.append(log)

    return {"Card": card_part, "ReviewLogs": logs}


def dedupe_payloads(entries: list[tuple[int, dict]]) -> tuple[list[tuple[int, dict]], dict[int, list[int]]]:
    """Keeps one entry per (word, reading), preferring the most recently reviewed card.

    Jiten would otherwise keep whichever came first in the request. Returns the kept entries and,
    for each kept card id, the card ids folded into its entry.
    """
    best: dict[tuple[str, str], tuple[int, dict]] = {}
    folded: dict[tuple[str, str], list[int]] = {}
    for card_id, payload in entries:
        key = (payload["Card"]["Word"], payload["Card"].get("Reading", ""))
        current = best.get(key)
        if current is None:
            best[key] = (card_id, payload)
            continue
        if payload["Card"].get("LastReview", "") > current[1]["Card"].get("LastReview", ""):
            folded.setdefault(key, []).append(current[0])
            best[key] = (card_id, payload)
        else:
            folded.setdefault(key, []).append(card_id)
    return list(best.values()), {best[key][0]: ids for key, ids in folded.items()}


def iso_utc(dt: datetime) -> str:
    """ISO 8601 in UTC with millisecond precision, the same format as JavaScript's toISOString."""
    dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _safe_iso(epoch_seconds: float | None) -> str | None:
    # A corrupt field can produce an out-of-range timestamp, so skip it instead of aborting the batch.
    if epoch_seconds is None:
        return None
    try:
        return iso_utc(datetime.fromtimestamp(epoch_seconds, tz=timezone.utc))
    except (OverflowError, OSError, ValueError):
        return None


def _now() -> datetime:
    return datetime.now(tz=timezone.utc)


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))
