# Jiten Sync for Anki

An Anki add-on that automatically sends your Anki reviews to [jiten.moe](https://jiten.moe) so your known words, coverage, and review history stay up to date.

## Install

Requires Anki 23.10 or newer.

Install from [AnkiWeb](https://ankiweb.net/shared/info/1125348728): in Anki, go to Tools → Add-ons → Get Add-ons…, enter `1125348728`, and restart Anki.

## Quick start

1. Get an API key at [jiten.moe](https://jiten.moe/settings) under Settings → Advanced → API Key.
2. Click **Jiten Sync** in Anki's top bar (or Tools → Jiten Sync…), paste your API key, and click **Add deck…** to pick which decks and fields to sync.
3. Click **Sync to Jiten now**, check the preview (you can download a backup there), and confirm. After that, syncing runs automatically in the background.

## Features

- Syncs changed cards automatically after you finish reviewing, after AnkiWeb syncs, and when Anki opens.
- Shows a preview before your first sync, or whenever you add a deck or change a field mapping.
- Automatically backs up your Jiten vocab on a configurable schedule, and lets you download a backup anytime.
- Cleans word and reading fields from common Japanese deck formats (HTML, inline furigana like `食[た]べる`, HTML `<ruby>`, parenthetical readings, sound/TTS tags, pitch markers/graphs, and multi-readings like `なに・なん`).

## Good to know

- Syncing is one-way (Anki → Jiten) and never modifies your Anki collection.
- If a card's newest review is in Anki, Jiten takes Anki's schedule, including for words marked Mastered, Blacklisted, or Suspended on Jiten. Existing Jiten review history is kept, and cards are never removed from Jiten.
- If multiple notes match the same Jiten word across your decks, only the most-reviewed one is synced so histories do not mix. Removing a retired deck from your synced decks or suspending an old duplicate lets your active card take over.
- Not synced: new cards, suspended cards, cram answers (filtered decks with rescheduling off), Anki-only reschedules with no review, and undos made after a review was already synced.
- If a note type has multiple cards (such as recognition and production), only the card you pick in deck settings is synced.
- Settings, decks, and backups are stored separately per Anki profile.
- If your Word field already contains furigana (like `食[た]べる`), you can pick that same field for Reading too.
- If you used Jiten's web AnkiConnect import before, set "Parse conjugated words" the same way here so words resolve to the same Jiten entries.

## Restoring a backup

Auto-backups are saved in the add-on's backup folder (click **Open folder** in Tools → Jiten Sync…), or use **Download backup…** anytime.

To restore one, open [Jiten](https://jiten.moe/settings/vocabulary?option=complete-vocabulary) → Import → Complete Backup → check "Overwrite existing cards" → select your `.json` file.

## License

Licensed under the [GNU Affero General Public License v3.0 or later](LICENSE).
