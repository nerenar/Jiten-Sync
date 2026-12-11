"""Turns Anki field values into the word and reading strings Jiten matches against.

The ruby-stripping and reading rules are ported from the Jiten AnkiConnect import wizard
(``AnkiConnectImport.vue``) so both paths resolve a note to the same Jiten word. Two things go
further than the wizard, because the add-on reads raw field HTML where the wizard's input could
already be clean: tags and entities are removed first, and the spaces Anki's furigana syntax uses
to separate ruby segments (``読[よ]み 方[かた]``) are dropped from the word. HTML ruby
(``<ruby>漢<rt>かん</rt></ruby>``) is handled too: the word keeps the base text and the reading
takes the ``<rt>`` text. Anki sound tags (``[sound:x.mp3]``) and Migaku's pitch markers
(``食べる[たべる;h,2]``, ``食[た]べる;h``) are removed.
"""

from __future__ import annotations

import html
import re

_TAG = re.compile(r"<[^>]*>")
_STYLE_SCRIPT = re.compile(r"<(style|script)\b[^>]*>.*?</\1\s*>", re.I | re.S)
_SVG = re.compile(r"<svg\b[^>]*>.*?</svg\s*>", re.I | re.S)
_SVG_TAG = re.compile(r"</?svg\b[^>]*>", re.I)
# Wizard: text.replace(/\[.*?\]/g, '')
_RUBY_GROUP = re.compile(r"\[.*?\]")
# Wizard: .replace(/([^[\]\s]+)\[([^[\]]*)\]/g, '$2'), also stopping at list separators.
_FURIGANA_PAIR = re.compile(r"([^\[\]\s・、,/／;；]+)\[([^\[\]]*)\]")
_WHITESPACE = re.compile(r"\s+")
_RT = re.compile(r"<rt\b[^>]*>(.*?)</rt\s*>", re.I | re.S)
_RP = re.compile(r"<rp\b[^>]*>.*?</rp\s*>", re.I | re.S)
_RUBY = re.compile(r"<ruby\b[^>]*>(.*?)</ruby\s*>", re.I | re.S)
# Anki media and TTS references, e.g. [sound:taberu.mp3], [anki:tts ...].
_SOUND = re.compile(r"\[(?:sound:|/?anki:tts\b)[^\]]*\]", re.I)
# Pitch-accent numbers in brackets, e.g. たべる[0] or たべる[0,2].
_PITCH_BRACKET = re.compile(r"\[\s*\d+(?:\s*[,・/]\s*\d+)*\s*\]")
# Pitch-accent arrows, overlines and circled accent numbers (Yomitan, JPMN, Lapis, MIA, OJAD, Core mods).
_PITCH_MARK = re.compile(r"[↓↑＼ꜜꜛ￣‾\u24ea\u2460-\u2473]")
# Parenthetical kana reading after a kanji word, e.g. 食べる（たべる） or 何（なに・なん）.
_PAREN_FURIGANA = re.compile(r"^(.+?)\s*[（(]([ぁ-ゖァ-ヺー・、,/／;；\s]+)[）)]$")
_READING_SEP = re.compile(r"[、,/／;；]")
_HIRAGANA = re.compile(r"[ぁ-ゖ]")
# Migaku's pitch and part-of-speech markers: 食べる[たべる;h,2], 食[た]べる;h, たべる[;h].
_MIGAKU_EMPTY_BRACKET = re.compile(r"\[;[^\[\]]*\]")
_MIGAKU_IN_BRACKET = re.compile(r";[^\[\]]*\]")
_MIGAKU_TRAILING = re.compile(r";[A-Za-z0-9,]+(?=\s|$)")


# Zero-width spaces, joiners, BOM and soft hyphens sometimes copied into cards from web pages/dictionaries.
_INVISIBLE = re.compile(r"[\u200b-\u200d\ufeff\u00ad]")
# CJK unified ideographs and kanji iteration/counter marks. Jiten readings are always kana-only.
_KANJI = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff々〆ヵヶ]")


def _strip_markers(value: str) -> str:
    value = _SOUND.sub("", value)
    value = _PITCH_BRACKET.sub("", value)
    value = _PITCH_MARK.sub("", value)
    value = _MIGAKU_EMPTY_BRACKET.sub("", value)
    value = _MIGAKU_IN_BRACKET.sub("]", value)
    return _MIGAKU_TRAILING.sub("", value)


def field_text(value: str | None) -> str:
    """Plain text of a field: tags removed, entities decoded, non-breaking spaces made ordinary.
    HTML ruby keeps only its base text."""
    text = _RT.sub("", _RP.sub("", value or ""))
    return _strip_markers(_plain(text))


_KANA_ONLY = re.compile(r"^[ぁ-ゟァ-ヿ]+$")


def _plain(text: str, *, drop_svg: bool = True) -> str:
    text = _STYLE_SCRIPT.sub("", text)
    if drop_svg:
        text = _SVG.sub("", text)
    return _INVISIBLE.sub("", html.unescape(_TAG.sub("", text)).replace("\xa0", " "))


def _ruby_reading(match: re.Match) -> str:
    parts = _RT.split(match.group(1))
    if len(parts) == 1:
        return parts[0]
    out = [rt if _TAG.sub("", rt).strip() else base for base, rt in zip(parts[0::2], parts[1::2])]
    out.append(parts[-1])
    return "".join(out)


def strip_ruby(text: str) -> str:
    """Drops every ``[...]`` ruby group, keeping the base text: ``下[くだ]さる`` becomes ``下さる``."""
    return _RUBY_GROUP.sub("", text)


def word_from_field(value: str | None) -> str:
    """The surface Jiten looks up, taken from the configured word field."""
    text = field_text(value).strip()
    had_ruby = "[" in text
    text = strip_ruby(text)
    if had_ruby:
        # In Anki's furigana syntax, spaces only separate ruby segments and aren't part of the word.
        text = _WHITESPACE.sub("", text)
    text = text.strip()
    m = _PAREN_FURIGANA.match(text)
    if m and _KANJI.search(m.group(1)):
        return m.group(1).strip()
    return text


def _first_reading(reading: str) -> str:
    """Keeps the first reading when a field lists alternatives like ``なに・なん`` or ``あした、あす``.
    Only splits on ``・`` when hiragana is present, so katakana compounds like ``ケース・バイ・ケース`` stay intact."""
    first = next((p for p in _READING_SEP.split(reading) if p), "")
    if "・" in first and _HIRAGANA.search(first):
        first = next((p for p in first.split("・") if p), "")
    return first


def furigana_to_reading(value: str | None) -> str:
    """Full kana reading from a reading field: ``下[くだ]さる`` becomes ``くださる``.

    Plain kana passes through with whitespace removed. If kanji remain (for example a card in an
    inline-furigana field that had no furigana brackets, like ``猫``), returns empty so Jiten falls
    back to exact word lookup instead of rejecting it as a reading mismatch.
    """
    text = _RUBY.sub(_ruby_reading, _RP.sub("", value or ""))
    text = _strip_markers(_plain(_RT.sub(r"\1", text)))
    text = _FURIGANA_PAIR.sub(r"\2", text).strip()
    m = _PAREN_FURIGANA.match(text)
    if m and _KANJI.search(m.group(1)):
        text = m.group(2)
    reading = _WHITESPACE.sub("", text).strip()
    if reading:
        reading = _first_reading(reading)
        return "" if _KANJI.search(reading) else reading
    # If a reading field only has SVG pitch graphs, read the first graph so multi-pitch lists don't double up.
    if value:
        svg_match = _SVG.search(value)
        if svg_match:
            graph = _WHITESPACE.sub("", _strip_markers(_plain(_SVG_TAG.sub("", svg_match.group(0)), drop_svg=False))).strip()
            if _KANA_ONLY.match(graph):
                return graph
    return ""
