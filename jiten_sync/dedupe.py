"""One Anki note per Jiten word.

Jiten keeps one card per word spelling, so notes that resolve to the same Jiten word, such as a
deck teaching 九 as both きゅう and く, or the same word in two decks, would otherwise be merged on
Jiten. That mixes two schedules into one card and skews its stability.

Which note wins:
The first time several notes land on one Jiten word, the note with the most reviews across your
configured decks is picked (ties go to the older card) and remembered. Only that note feeds the
Jiten card from then on, even when another note is reviewed later, because switching would merge
the histories anyway. A new note is only picked if the chosen one leaves the configured decks or
stops being sendable (suspended, emptied).

No Anki imports here, so the rules can be tested on their own.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

JitenKey = tuple[int, int]

OWNER, SHARED = "o", "s"


@dataclass
class Plan:
    signatures: dict[int, str] = field(default_factory=dict)  # card id → signature including its role
    shared: set[int] = field(default_factory=set)  # cards not sent because another note owns their word
    owners: dict[JitenKey, int] = field(default_factory=dict)  # Jiten word → the card that feeds it
    owner_of: dict[int, int] = field(default_factory=dict)  # shared card id → the owning card id


def plan(
    signatures: dict[int, str],
    texts: dict[int, tuple[str, str]],
    review_counts: dict[int, int],
    resolved: dict[Any, JitenKey | None],
    previous_owners: dict[JitenKey, int],
    parse_of: dict[int, bool] | None = None,
) -> Plan:
    """Picks one owner per Jiten word and adds each card's role to its signature.

    The role is part of the signature so that a card is re-sent when it becomes the owner, even if
    nothing about the card itself changed. Cards whose word Jiten couldn't resolve are sent as usual
    and reported as unmatched by the server.
    """
    groups: dict[JitenKey, list[int]] = {}
    for card_id, text in texts.items():
        lookup = (parse_of.get(card_id, False), text[0], text[1]) if parse_of is not None else text
        key = resolved.get(lookup)
        if key is not None:
            groups.setdefault(key, []).append(card_id)

    result = Plan(owners=dict(previous_owners))
    for key, cards in groups.items():
        owner = previous_owners.get(key)
        if owner not in cards:
            owner = max(cards, key=lambda c: (review_counts.get(c, 0), -c))
        result.owners[key] = owner
        for card_id in cards:
            if card_id != owner:
                result.shared.add(card_id)
                result.owner_of[card_id] = owner

    for card_id, sig in signatures.items():
        result.signatures[card_id] = f"{sig}:{SHARED if card_id in result.shared else OWNER}"
    return result
