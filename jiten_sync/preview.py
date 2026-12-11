"""What a sync is about to do to the user's Jiten cards, shown before the first sync of an account and
whenever a deck or field mapping is added or changed.

Jiten takes Anki's schedule for a card only when Anki's newest review is newer than Jiten's (see the
import endpoint), so the preview applies the same rule to the cards about to be sent.

No Anki imports here, so the rules can be tested on their own.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

JitenKey = tuple[int, int]

# Jiten FsrsState values that a newer Anki review turns back into a normal review card.
BLACKLISTED, MASTERED, SUSPENDED = 4, 5, 6
SPECIAL = {MASTERED: "Mastered", BLACKLISTED: "Blacklisted", SUSPENDED: "Suspended"}
LIST_LIMIT = 200
SAMPLE_MATCHED_LIMIT = 8
SAMPLE_UNMATCHED_LIMIT = 12
HIGH_UNMATCHED_RATIO = 0.25
_ISO_FRAC = re.compile(r"\.(\d+)(?=$|[Zz]|[+-]\d{2}:?\d{2}$)")


def _format_pair(pair: tuple[str, str] | None) -> str:
    if not pair:
        return ""
    word, reading = pair
    return f"{word} ({reading})" if reading else word


@dataclass
class Preview:
    cards_to_send: int = 0
    new_on_jiten: int = 0
    anki_schedule: int = 0  # existing Jiten cards that take Anki's schedule
    jiten_schedule: int = 0  # existing Jiten cards that keep their schedule (Anki reviews still merged)
    special: dict[str, list[str]] = field(default_factory=dict)  # state label → words losing that mark (capped)
    special_counts: dict[str, int] = field(default_factory=dict)  # state label → full count before capping
    unmatched: int = 0
    shared: int = 0
    jiten_cards: int = 0
    decks: list[str] = field(default_factory=list)
    sample_matched: list[str] = field(default_factory=list)
    sample_unmatched: list[str] = field(default_factory=list)

    @property
    def special_count(self) -> int:
        if self.special_counts:
            return sum(self.special_counts.values())
        return sum(len(v) for v in self.special.values())

    @property
    def high_unmatched(self) -> bool:
        total = self.cards_to_send + self.unmatched
        if self.unmatched <= 0 or total <= 0:
            return False
        return self.cards_to_send == 0 or (self.unmatched / total) >= HIGH_UNMATCHED_RATIO


def build(to_send: list[int], key_of: dict[int, JitenKey | None], anki_last: dict[int, float | None],
          jiten_cards: dict[JitenKey, dict], shared: int, decks: list[str],
          texts: dict[int, tuple[str, str]] | None = None) -> Preview:
    """``to_send``: card ids about to be sent. ``key_of``: the Jiten word each lands on, or None.
    ``anki_last``: epoch seconds of each card's newest review as it will be sent. ``jiten_cards``: the
    account's cards keyed by (WordId, ReadingIndex), as ``GET /api/user/vocabulary/cards`` returns them."""
    p = Preview(shared=shared, jiten_cards=len(jiten_cards), decks=decks)
    seen: set[JitenKey] = set()
    seen_matched_samples: set[str] = set()
    seen_unmatched_samples: set[str] = set()
    for cid in to_send:
        key = key_of.get(cid)
        label_text = _format_pair(texts.get(cid)) if texts else ""
        if key is None:
            p.unmatched += 1
            if label_text and label_text not in seen_unmatched_samples and len(p.sample_unmatched) < SAMPLE_UNMATCHED_LIMIT:
                seen_unmatched_samples.add(label_text)
                p.sample_unmatched.append(label_text)
            continue
        if key in seen:
            continue
        seen.add(key)
        p.cards_to_send += 1
        if label_text and label_text not in seen_matched_samples and len(p.sample_matched) < SAMPLE_MATCHED_LIMIT:
            seen_matched_samples.add(label_text)
            p.sample_matched.append(label_text)
        card = jiten_cards.get(key)
        if card is None:
            p.new_on_jiten += 1
            continue
        jiten_last = _epoch(card.get("lastReview"))
        mine = anki_last.get(cid)
        if mine is not None and (jiten_last is None or mine > jiten_last):
            p.anki_schedule += 1
            label = SPECIAL.get(card.get("state"))
            if label:
                p.special_counts[label] = p.special_counts.get(label, 0) + 1
                words = p.special.setdefault(label, [])
                if len(words) < LIST_LIMIT:
                    words.append(str(card.get("wordText") or f"#{key[0]}"))
        else:
            p.jiten_schedule += 1
    return p


def _epoch(ts: str | None) -> float | None:
    if not ts:
        return None
    text = ts.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    # Python < 3.11 fromisoformat only accepts 0, 3 or 6 fractional digits, while ASP.NET can emit 1-7.
    text = _ISO_FRAC.sub(lambda m: "." + m.group(1)[:6].ljust(6, "0"), text, count=1)
    if len(text) >= 5 and text[-5] in "+-" and text[-4:].isdigit():
        text = text[:-2] + ":" + text[-2:]
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()
