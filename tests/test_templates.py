import os
import tempfile
import unittest

try:
    from anki.collection import Collection
except Exception:  # pragma: no cover - depends on the machine
    Collection = None

from jiten_sync.collect import front_fields, sample_notes


class FrontFieldsTests(unittest.TestCase):
    def test_plain_and_filtered_refs(self):
        self.assertEqual(front_fields("{{Expression}}<br>{{furigana:Reading}}"), ["Expression", "Reading"])

    def test_conditionals_and_builtins_are_ignored(self):
        qfmt = "{{#Audio}}{{Audio}}{{/Audio}}{{^Hint}}x{{/Hint}}{{FrontSide}}{{Tags}}{{Meaning}}"
        self.assertEqual(front_fields(qfmt), ["Audio", "Meaning"])

    def test_type_answer_and_spaces(self):
        self.assertEqual(front_fields("{{ type:Expression }}"), ["Expression"])

    def test_duplicates_once(self):
        self.assertEqual(front_fields("{{Word}} {{kanji:Word}}"), ["Word"])

    def test_empty(self):
        self.assertEqual(front_fields(""), [])


@unittest.skipIf(Collection is None, "anki package not available")
class SampleNotesTests(unittest.TestCase):
    def test_samples_only_from_deck_and_note_type(self):
        with tempfile.TemporaryDirectory() as d:
            col = Collection(os.path.join(d, "c.anki2"))
            try:
                basic = col.models.by_name("Basic")
                reversed_ = col.models.by_name("Basic (and reversed card)")
                mining = col.decks.id("Mining")
                sub = col.decks.id("Mining::Sub")
                other = col.decks.id("Other")
                for front, model, deck in (("猫", basic, mining), ("犬", basic, sub), ("鳥", basic, other),
                                           ("魚", reversed_, mining)):
                    note = col.new_note(model)
                    note["Front"], note["Back"] = front, "x"
                    col.add_note(note, deck)
                words = sorted(values[0] for values in sample_notes(col, mining, basic["id"]))
                self.assertEqual(words, ["犬", "猫"])
                # A note with two cards appears once.
                self.assertEqual(len(sample_notes(col, mining, reversed_["id"])), 1)
            finally:
                col.close()


if __name__ == "__main__":
    unittest.main()
