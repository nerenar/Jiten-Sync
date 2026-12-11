import unittest

from jiten_sync.furigana import furigana_to_reading, strip_ruby, word_from_field


class StripRubyTests(unittest.TestCase):
    """Same behaviour as the wizard's stripRuby: text.replace(/\\[.*?\\]/g, '')."""

    def test_drops_ruby_groups(self):
        self.assertEqual(strip_ruby("下[くだ]さる"), "下さる")
        self.assertEqual(strip_ruby("日本語[にほんご]"), "日本語")

    def test_leaves_plain_text(self):
        self.assertEqual(strip_ruby("たべる"), "たべる")


class WordFromFieldTests(unittest.TestCase):
    def test_plain_word(self):
        self.assertEqual(word_from_field("食べる"), "食べる")

    def test_trims(self):
        self.assertEqual(word_from_field("  食べる \n"), "食べる")

    def test_furigana(self):
        self.assertEqual(word_from_field("食[た]べる"), "食べる")

    def test_furigana_segment_spaces_are_dropped(self):
        self.assertEqual(word_from_field("読[よ]み 方[かた]"), "読み方")

    def test_html_tags_and_entities(self):
        self.assertEqual(word_from_field("<b>食べる</b>"), "食べる")
        self.assertEqual(word_from_field("<div>食べ&nbsp;</div>"), "食べ")
        self.assertEqual(word_from_field("<span style=\"color:red\">猫</span>&amp;"), "猫&")

    def test_spaces_kept_without_furigana(self):
        # No ruby syntax, so spaces may be meaningful and only the ends are trimmed.
        self.assertEqual(word_from_field("Ｔ シャツ"), "Ｔ シャツ")

    def test_empty(self):
        self.assertEqual(word_from_field(""), "")
        self.assertEqual(word_from_field(None), "")
        self.assertEqual(word_from_field("<br>"), "")


class FuriganaToReadingTests(unittest.TestCase):
    """Wizard behaviour: base text before each bracket is dropped, bracket content kept."""

    def test_mixed(self):
        self.assertEqual(furigana_to_reading("下[くだ]さる"), "くださる")

    def test_multiple_segments(self):
        self.assertEqual(furigana_to_reading("読[よ]み 方[かた]"), "よみかた")

    def test_plain_kana(self):
        self.assertEqual(furigana_to_reading("たべる"), "たべる")
        self.assertEqual(furigana_to_reading(" た べ る "), "たべる")

    def test_nbsp_and_html(self):
        self.assertEqual(furigana_to_reading("食[た]べる&nbsp;"), "たべる")
        self.assertEqual(furigana_to_reading("<b>下[くだ]</b>さる"), "くださる")

    def test_ideographic_space(self):
        self.assertEqual(furigana_to_reading("た　べる"), "たべる")

    def test_bare_or_partial_kanji_returns_empty_reading(self):
        # In an inline-furigana deck where Word and Reading share one field, a card missing
        # furigana shouldn't send kanji as its Reading (which Jiten rejects as a reading mismatch).
        self.assertEqual(furigana_to_reading("猫"), "")
        self.assertEqual(furigana_to_reading("日本[にほん]語"), "")
        self.assertEqual(furigana_to_reading("パーティー"), "パーティー")


class MarkerTests(unittest.TestCase):
    def test_sound_tags(self):
        self.assertEqual(word_from_field("[sound:taberu.mp3]食べる"), "食べる")
        self.assertEqual(furigana_to_reading("たべる[sound:x.mp3]"), "たべる")
        self.assertEqual(furigana_to_reading("食[た]べる [sound:x.mp3]"), "たべる")

    def test_migaku(self):
        self.assertEqual(word_from_field("食[た]べる;h"), "食べる")
        self.assertEqual(furigana_to_reading("食[た]べる;h"), "たべる")
        self.assertEqual(word_from_field("食べる[たべる;h,2]"), "食べる")
        self.assertEqual(furigana_to_reading("食べる[たべる;h,2]"), "たべる")
        self.assertEqual(word_from_field("たべる[;h]"), "たべる")
        self.assertEqual(furigana_to_reading("たべる[;h]"), "たべる")
        self.assertEqual(furigana_to_reading("食[た]べる[;h]"), "たべる")

    def test_pitch_accent_number_brackets(self):
        self.assertEqual(word_from_field("たべる[0]"), "たべる")
        self.assertEqual(furigana_to_reading("たべる[0]"), "たべる")
        self.assertEqual(furigana_to_reading("たべる[0,2]"), "たべる")
        self.assertEqual(furigana_to_reading("たべる [1・2]"), "たべる")
        self.assertEqual(word_from_field("食[た]べる[2]"), "食べる")
        self.assertEqual(furigana_to_reading("食[た]べる[2]"), "たべる")

    def test_plain_words_untouched(self):
        self.assertEqual(word_from_field("食べる"), "食べる")
        self.assertEqual(furigana_to_reading("下[くだ]さる"), "くださる")

    def test_zero_width_invisible_characters_stripped(self):
        self.assertEqual(word_from_field("\ufeff食\u200bべる\u200d"), "食べる")
        self.assertEqual(furigana_to_reading("た\u200bべ\u00adる"), "たべる")

    def test_pitch_downstep_markers_stripped(self):
        self.assertEqual(furigana_to_reading("たべ↓る"), "たべる")
        self.assertEqual(furigana_to_reading("はし＼"), "はし")
        self.assertEqual(furigana_to_reading("たべꜜる"), "たべる")
        self.assertEqual(furigana_to_reading("はし①"), "はし")
        self.assertEqual(furigana_to_reading("た￣べ↓る"), "たべる")
        self.assertEqual(word_from_field("食[た]べ↓る"), "食べる")

    def test_parenthetical_furigana_and_style_blocks(self):
        self.assertEqual(word_from_field("食べる（たべる）"), "食べる")
        self.assertEqual(furigana_to_reading("食べる（たべる）"), "たべる")
        self.assertEqual(word_from_field("勉強(べんきょう)"), "勉強")
        self.assertEqual(furigana_to_reading("勉強(べんきょう)"), "べんきょう")
        self.assertEqual(word_from_field("<style>.x{color:red}</style>猫"), "猫")
        # English or non-kana parens are left untouched.
        self.assertEqual(word_from_field("食べる (to eat)"), "食べる (to eat)")

    def test_svg_pitch_graph_and_anki_tts(self):
        # SVG pitch graph beside a word or reading shouldn't double the text.
        self.assertEqual(word_from_field("猫<svg><text>ねこ</text></svg>"), "猫")
        self.assertEqual(furigana_to_reading("たべる<svg><text>た</text><text>べ</text><text>る</text></svg>"), "たべる")
        # SVG-only reading field still yields its kana.
        self.assertEqual(furigana_to_reading("<svg><text>た</text><text>べ</text><text>る</text></svg>"), "たべる")
        # Multi-SVG pitch-accent graph list only reads the first graph instead of doubling the reading.
        multi_svg = (
            "<ol><li><svg><text>あ</text><text>し</text><text>た</text></svg></li>"
            "<li><svg><text>あ</text><text>し</text><text>た</text></svg></li></ol>"
        )
        self.assertEqual(furigana_to_reading(multi_svg), "あした")
        self.assertEqual(word_from_field("[anki:tts lang=ja_JP]食べる[/anki:tts]"), "食べる")

    def test_multiple_readings_keep_first_and_preserve_katakana_compounds(self):
        self.assertEqual(furigana_to_reading("なに・なん"), "なに")
        self.assertEqual(furigana_to_reading("何[なに・なん]"), "なに")
        self.assertEqual(furigana_to_reading("何[なに]・何[なん]"), "なに")
        self.assertEqual(furigana_to_reading("行[い]く・行[ゆ]く"), "いく")
        self.assertEqual(word_from_field("何（なに・なん）"), "何")
        self.assertEqual(furigana_to_reading("何（なに・なん）"), "なに")
        self.assertEqual(furigana_to_reading("<ruby>何<rt>なに・なん</rt></ruby>"), "なに")
        self.assertEqual(furigana_to_reading("あした、あす"), "あした")
        self.assertEqual(furigana_to_reading("にほん / にっぽん"), "にほん")
        self.assertEqual(furigana_to_reading("わたし, わたくし"), "わたし")
        # Katakana loanwords legitimately use middle dots and must stay intact.
        self.assertEqual(furigana_to_reading("ケース・バイ・ケース"), "ケース・バイ・ケース")


class HtmlRubyTests(unittest.TestCase):
    def test_word_keeps_the_base_text(self):
        self.assertEqual(word_from_field("<ruby>漢<rt>かん</rt></ruby><ruby>字<rp>(</rp><rt>じ</rt><rp>)</rp></ruby>"), "漢字")

    def test_reading_takes_the_rt_text(self):
        self.assertEqual(furigana_to_reading("<ruby>漢<rt>かん</rt></ruby><ruby>字<rp>(</rp><rt>じ</rt><rp>)</rp></ruby>"),
                         "かんじ")
        self.assertEqual(furigana_to_reading("<RUBY>食<RT>た</RT></RUBY>べる"), "たべる")

    def test_ruby_without_rt_keeps_its_text(self):
        self.assertEqual(furigana_to_reading("<ruby>ねこ</ruby>"), "ねこ")

    def test_ruby_with_okurigana_and_empty_rt_keeps_kana(self):
        self.assertEqual(furigana_to_reading("<ruby>食<rt>た</rt>べる</ruby>"), "たべる")
        self.assertEqual(furigana_to_reading("<ruby>お<rt></rt>茶<rt>ちゃ</rt></ruby>"), "おちゃ")
        self.assertEqual(furigana_to_reading("<ruby>読<rt>よ</rt>み<rt></rt>方<rt>かた</rt></ruby>"), "よみかた")


if __name__ == "__main__":
    unittest.main()
