"""Tests for per-profile settings storage and legacy flat-config migration."""

import unittest

from jiten_sync.settings import (
    DEFAULT_API_BASE,
    DeckSync,
    NoteTypeMapping,
    Settings,
    load_profile_settings,
    save_profile_settings,
)


def _deck(deck_id: int, name: str) -> DeckSync:
    return DeckSync(
        deck_id=deck_id,
        deck_name=name,
        note_types={
            100: NoteTypeMapping(mid=100, name="Vocab", word_field="Word", reading_field="Reading",
                                 template_ord=0, template_name="Card 1"),
        },
    )


class ProfileSettingsTests(unittest.TestCase):
    def test_empty_config_returns_blank_settings(self):
        s = load_profile_settings({"profiles": {}}, "Japanese")
        self.assertEqual(s.api_key, "")
        self.assertEqual(s.api_base, DEFAULT_API_BASE)
        self.assertTrue(s.show_toolbar_button)
        self.assertEqual(s.decks, [])

    def test_profiles_are_isolated(self):
        conf = {"profiles": {}}
        jp = Settings(api_key="ak_jp", decks=[_deck(10, "Kaishi")], auto_sync=True, show_toolbar_button=True)
        conf = save_profile_settings(conf, "Japanese", jp)

        # An unconfigured second profile gets blank settings, not Japanese's key or decks.
        school = load_profile_settings(conf, "School")
        self.assertEqual(school.api_key, "")
        self.assertEqual(school.decks, [])

        # Saving in School leaves Japanese completely untouched.
        conf = save_profile_settings(
            conf, "School", Settings(api_key="ak_other", decks=[], auto_sync=False, show_toolbar_button=False)
        )
        jp_after = load_profile_settings(conf, "Japanese")
        self.assertEqual(jp_after.api_key, "ak_jp")
        self.assertEqual([d.deck_name for d in jp_after.decks], ["Kaishi"])
        self.assertTrue(jp_after.auto_sync)
        self.assertTrue(jp_after.show_toolbar_button)

        school_after = load_profile_settings(conf, "School")
        self.assertEqual(school_after.api_key, "ak_other")
        self.assertFalse(school_after.auto_sync)
        self.assertFalse(school_after.show_toolbar_button)

    def test_legacy_flat_config_loads_and_migrates_on_save(self):
        # Anki merges config.json's {"profiles": {}} onto a pre-existing flat meta.json config
        # that also used a legacy top-level parse_words flag.
        legacy = {
            "profiles": {},
            "api_key": "ak_legacy",
            "api_base": "http://localhost:5000",
            "parse_words": True,
            "auto_sync": True,
            "decks": [
                {
                    "deck_id": 1,
                    "deck_name": "Core 2k",
                    "note_types": {
                        "100": {
                            "name": "Vocab", "word_field": "Word", "reading_field": "Reading",
                            "template_ord": 0, "template_name": "Card 1",
                        }
                    },
                }
            ],
        }

        loaded = load_profile_settings(legacy, "User 1")
        self.assertEqual(loaded.api_key, "ak_legacy")
        self.assertEqual([d.deck_name for d in loaded.decks], ["Core 2k"])
        self.assertTrue(loaded.decks[0].note_types[100].parse_words)

        migrated = save_profile_settings(legacy, "User 1", loaded)
        self.assertEqual(set(migrated.keys()), {"profiles"})
        self.assertIn("User 1", migrated["profiles"])
        self.assertTrue(load_profile_settings(migrated, "User 1").decks[0].note_types[100].parse_words)
        # After migration, a second profile starts clean rather than inheriting User 1's config.
        self.assertEqual(load_profile_settings(migrated, "Other").api_key, "")
        self.assertEqual(load_profile_settings(migrated, "Other").decks, [])


if __name__ == "__main__":
    unittest.main()
