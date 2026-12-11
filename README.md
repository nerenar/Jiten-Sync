# Jiten Sync for Anki

An Anki add-on that automatically sends your Anki reviews to [jiten.moe](https://jiten.moe) so your known words, coverage, and review history stay up to date.

## Install

Requires Anki 23.10 or newer.

In Anki, open **Tools → Add-ons → Get Add-ons…**, enter the add-on code *(to be added once published)*, and restart Anki.

## Quick start

1. **Get an API key** at [jiten.moe](https://jiten.moe/settings) under **Settings → Advanced → API Key**.
2. **Connect and pick decks:** Click **Jiten Sync** in the top bar (or **Tools → Jiten Sync…**), paste your API key, and click **Add deck…** to choose which decks and fields to sync.
3. **Run your first sync:** Click **Sync to Jiten now**, check the preview (you can download a backup there), and confirm. After that, syncing runs automatically in the background.

## Features

- **Automatic syncing:** Runs after you finish reviewing, after AnkiWeb syncs, and when Anki opens.
- **Incremental:** Only sends cards that changed.
- **Preview and backups:** Shows what will change before your first sync or whenever you add a deck or change a field mapping. Automatically backs up your Jiten vocab on a configurable schedule, and you can manually download a backup anytime.
- **Handles word/reading fields of common Japanese deck formats:** Cleans HTML, inline furigana (`食[た]べる`), HTML `<ruby>`, parenthetical readings, sound/TTS tags, pitch markers/graphs, and multi-readings like `なに・なん`.
- **Per-profile:** Each Anki profile keeps its own API key, decks, and backups.

## Good to know

- **One-way (Anki → Jiten):** Nothing is written to your Anki collection, and nothing is ever deleted on Jiten.
- **Anki wins when newer:** If a card's newest review is in Anki, Jiten takes Anki's schedule, including for words marked `Mastered`, `Blacklisted`, or `Suspended` on Jiten.
- **One note per Jiten word:** If multiple notes match the same Jiten word across your decks, the most-reviewed one is synced so histories do not mix. Removing a retired deck from **Decks to sync** or suspending an old duplicate lets your active card take over.
- **Not synced:** New cards, suspended cards, cram answers (filtered decks with rescheduling off), Anki-only reschedules with no review, and undos made after a review was already synced.
- **One card per note:** If a note type has multiple cards (e.g. recognition and production), only the card you pick in deck settings is synced.
- **Furigana in the Word field:** If your Word field already contains furigana (like `食[た]べる`), you can pick that same field for **Reading** too.
- **Parse conjugated words:** If you used Jiten's web AnkiConnect import before, match the same setting here so words resolve to the same Jiten entries.
- **API key:** Only sent to Jiten.

## Restoring a backup

Auto-backups are saved in the add-on's backup folder (click **Open folder** in **Tools → Jiten Sync…**), or use **Download backup…** anytime.

To restore one, open [Jiten](https://jiten.moe/settings/vocabulary?option=complete-vocabulary) → **Import** → **Complete Backup** → check **Overwrite existing cards** → select your `.json` file.

## License

Licensed under the [GNU Affero General Public License v3.0 or later](LICENSE).
