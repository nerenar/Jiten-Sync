"""The add-on's configuration, as stored in Anki's add-on config (``config.json`` defaults)."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field

DEFAULT_API_BASE = "https://api.jiten.moe"
BACKUP_DAYS = {"off": 0, "daily": 1, "3days": 3, "weekly": 7}
DEFAULT_AUTO_BACKUP = "daily"
DEFAULT_BACKUP_KEEP = 3
MIN_BACKUP_KEEP = 1
MAX_BACKUP_KEEP = 20


def key_fingerprint(api_key: str) -> str:
    """Short, non-reversible id for an API key, so state can follow a key without storing it."""
    return hashlib.sha1(api_key.strip().encode("utf-8")).hexdigest()[:12]


def normalize_auto_backup(value: object) -> str:
    text = str(value or "off").strip().lower()
    return text if text in BACKUP_DAYS else "off"


def clamp_backup_keep(count: int) -> int:
    return max(MIN_BACKUP_KEEP, min(MAX_BACKUP_KEEP, int(count)))


@dataclass
class NoteTypeMapping:
    """Which fields of one note type hold the word and reading, and which card counts."""

    mid: int
    name: str
    word_field: str
    reading_field: str
    template_ord: int
    template_name: str
    parse_words: bool = False
    # Saved field positions, used only to hint what a renamed field is called now.
    word_ord: int | None = None
    reading_ord: int | None = None

    def fingerprint(self, parse_words: bool | None = None) -> str:
        parse = self.parse_words if parse_words is None else parse_words
        raw = json.dumps([self.word_field, "" if parse else self.reading_field, self.template_ord, parse])
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]


@dataclass
class DeckSync:
    deck_id: int
    deck_name: str
    note_types: dict[int, NoteTypeMapping] = field(default_factory=dict)


@dataclass
class Settings:
    api_key: str = ""
    api_base: str = DEFAULT_API_BASE
    auto_sync: bool = True
    show_toolbar_button: bool = True
    auto_backup: str = DEFAULT_AUTO_BACKUP
    backup_keep: int = DEFAULT_BACKUP_KEEP
    decks: list[DeckSync] = field(default_factory=list)

    @property
    def base_url(self) -> str:
        return (self.api_base or DEFAULT_API_BASE).strip().rstrip("/")

    @property
    def account_key_id(self) -> str:
        """Fingerprint of (server, API key) so state follows both the key and the server."""
        return key_fingerprint(f"{self.base_url}\n{self.api_key.strip()}")

    @classmethod
    def from_config(cls, conf: dict | None) -> "Settings":
        conf = conf or {}
        legacy_parse = bool(conf.get("parse_words", False))
        decks = []
        for d in conf.get("decks") or []:
            deck_parse = bool(d["parse_words"]) if "parse_words" in d else legacy_parse
            note_types = {}
            for mid_str, m in (d.get("note_types") or {}).items():
                mid = int(mid_str)
                note_types[mid] = NoteTypeMapping(
                    mid=mid,
                    name=str(m.get("name", "")),
                    word_field=str(m.get("word_field", "")),
                    reading_field=str(m.get("reading_field", "")),
                    template_ord=int(m.get("template_ord", 0)),
                    template_name=str(m.get("template_name", "")),
                    parse_words=bool(m["parse_words"]) if "parse_words" in m else deck_parse,
                    word_ord=m.get("word_ord") if isinstance(m.get("word_ord"), int) else None,
                    reading_ord=m.get("reading_ord") if isinstance(m.get("reading_ord"), int) else None,
                )
            decks.append(DeckSync(deck_id=int(d["deck_id"]), deck_name=str(d.get("deck_name", "")),
                                  note_types=note_types))
        return cls(
            api_key=str(conf.get("api_key", "")).strip(),
            api_base=str(conf.get("api_base", DEFAULT_API_BASE)),
            auto_sync=bool(conf.get("auto_sync", True)),
            show_toolbar_button=bool(conf.get("show_toolbar_button", True)),
            auto_backup=normalize_auto_backup(conf.get("auto_backup", DEFAULT_AUTO_BACKUP)),
            backup_keep=clamp_backup_keep(int(conf.get("backup_keep", DEFAULT_BACKUP_KEEP) or DEFAULT_BACKUP_KEEP)),
            decks=decks,
        )

    def to_config(self) -> dict:
        return {
            "api_key": self.api_key.strip(),
            "api_base": self.api_base.strip() or DEFAULT_API_BASE,
            "auto_sync": self.auto_sync,
            "show_toolbar_button": self.show_toolbar_button,
            "auto_backup": normalize_auto_backup(self.auto_backup),
            "backup_keep": clamp_backup_keep(self.backup_keep),
            "decks": [
                {
                    "deck_id": d.deck_id,
                    "deck_name": d.deck_name,
                    "note_types": {
                        str(m.mid): {
                            "name": m.name,
                            "word_field": m.word_field,
                            "reading_field": m.reading_field,
                            "template_ord": m.template_ord,
                            "template_name": m.template_name,
                            "parse_words": m.parse_words,
                            "word_ord": m.word_ord,
                            "reading_ord": m.reading_ord,
                        }
                        for m in d.note_types.values()
                    },
                }
                for d in self.decks
            ],
        }


def _has_legacy_settings(conf: dict) -> bool:
    return bool(str(conf.get("api_key", "")).strip() or conf.get("decks"))


def load_profile_settings(conf: dict | None, profile_name: str) -> Settings:
    """Loads settings for one Anki profile, with backward-compatible fallback for legacy flat configs."""
    conf = conf or {}
    profiles = conf.get("profiles")
    if isinstance(profiles, dict):
        entry = profiles.get(profile_name)
        if isinstance(entry, dict):
            return Settings.from_config(entry)
        if profiles:
            return Settings()
    if _has_legacy_settings(conf):
        return Settings.from_config(conf)
    return Settings()


def save_profile_settings(conf: dict | None, profile_name: str, settings: Settings) -> dict:
    """Returns an updated add-on config dict with ``profile_name``'s settings saved independently."""
    conf = conf or {}
    raw_profiles = conf.get("profiles")
    profiles: dict[str, dict] = {}
    if isinstance(raw_profiles, dict):
        for name, entry in raw_profiles.items():
            if isinstance(name, str) and isinstance(entry, dict):
                profiles[name] = dict(entry)
    profiles[profile_name] = settings.to_config()
    return {"profiles": profiles}
