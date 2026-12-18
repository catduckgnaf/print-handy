from print_handy.bot.matrix import _matrix_color_html


def test_matrix_color_markup_uses_exact_hex_and_escapes_text():
    rendered = _matrix_color_html('Blue (`#008BDA`) & <part>')
    assert '<font data-mx-color="#008BDA">■</font>' in rendered
    assert 'Blue (`#008BDA`)' in rendered
    assert '&amp; &lt;part&gt;' in rendered


def test_matrix_non_color_text_stays_plain_html():
    assert _matrix_color_html('No color here') == 'No color here'
