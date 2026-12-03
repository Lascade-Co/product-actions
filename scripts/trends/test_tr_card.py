import io

from PIL import Image

import tr_card
from tr_card import render_card, wrap_text

TITLE_60 = "Tanker Aurora held at Suez Canal after fuel inspection finds"


def open_image(data):
    return Image.open(io.BytesIO(data))


def test_output_is_a_1280x720_webp():
    img = open_image(render_card("Tanker seized at Suez", "Suez Canal", "4 Dec 2026"))
    assert img.format == "WEBP"
    assert img.size == (1280, 720)


def test_60_char_title_wraps_within_3_lines():
    assert len(TITLE_60) == 60
    lines = wrap_text(TITLE_60, 800, 76, 1120, 3, -1.5)
    assert 1 <= len(lines) <= 3
    assert not lines[-1].endswith("…")
    assert " ".join(lines) == TITLE_60
    for line in lines:
        assert tr_card.measure(line, 800, 76, -1.5) <= 1120


def test_over_long_title_ends_with_ellipsis():
    title = " ".join(["Container ship grounded off Rotterdam as pilots warn of storm"] * 4)
    lines = wrap_text(title, 800, 76, 1120, 3, -1.5)
    assert len(lines) == 3
    assert lines[-1].endswith("…")
    assert tr_card.measure(lines[-1], 800, 76, -1.5) <= 1120
    open_image(render_card(title, "Rotterdam", "4 Dec 2026"))


def test_unbroken_long_word_is_split_to_fit():
    lines = wrap_text("Antidisestablishmentarianism" * 5, 800, 76, 1120, 3, -1.5)
    assert len(lines) <= 3
    for line in lines:
        assert tr_card.measure(line, 800, 76, -1.5) <= 1120


def test_non_ascii_place_names_render_without_error():
    img = open_image(render_card("Fähre vor Århus gestrandet – São Tomé & Príncipe", "ÅRHUS · ŁÓDŹ · İSTANBUL", "4 déc. 2026"))
    assert img.size == (1280, 720)


def test_markup_characters_are_escaped():
    data = render_card('Ship "A&B" <b>rams</b> pier', "A&B <Port>", "4 Dec & 5 Dec")
    assert open_image(data).size == (1280, 720)
    svg = tr_card.build_svg('Ship "A&B" <b>rams</b> pier', "A&B <Port>", "4 Dec & 5 Dec")
    assert "<b>" not in svg and "A&amp;B" in svg and "&lt;PORT&gt;" in svg


def test_control_characters_do_not_break_rendering():
    assert open_image(render_card("Bad\x00 title\x0b here", "Kick\x1fer", "4 Dec")).size == (1280, 720)


def test_unsupported_letters_fold_to_base_letters():
    assert tr_card.fold("Łódź İstanbul Gdańsk Århus") == "Lódz Istanbul Gdansk Århus"
    assert tr_card.fold("Порт 东京") == ""
