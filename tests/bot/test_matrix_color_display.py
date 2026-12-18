from print_handy.bot.matrix import _matrix_color_html


def test_matrix_color_markup_uses_exact_hex_and_escapes_text():
    rendered = _matrix_color_html('Blue (`#008BDA`) & <part>')
    assert '<font data-mx-color="#008BDA">■</font>' in rendered
    assert 'Blue (`#008BDA`)' in rendered
    assert '&amp; &lt;part&gt;' in rendered


def test_matrix_clarify_keeps_plain_body_and_adds_exact_formatted_square(monkeypatch):
    import asyncio
    from print_handy.bot import matrix

    sent = {}

    def capture(_homeserver, _token, _room_id, text, **kwargs):
        sent["body"] = text
        sent.update(kwargs)
        return "$event"

    monkeypatch.setattr(matrix.mx, "send_message", capture)
    adapter = matrix.StandaloneAdapter(None, [], homeserver="https://matrix.example", token="secret")
    result = asyncio.run(adapter.send_clarify(
        "!room:example", "Choose one color: Blue (`#008BDA`)", ["Blue (`#008BDA`)"],
        "matrix-color-test", "flow"))
    assert result.success
    assert sent["body"] == "Choose one color: 🟦 Blue (`#008BDA`)\n\n1. 🟦 Blue (`#008BDA`)\nReply with the number, or the choice text."
    assert '<font data-mx-color="#008BDA">■</font> Blue (`#008BDA`)' in sent["formatted_body"]



def test_matrix_color_markup_preserves_lines_and_escapes_text():
    rendered = _matrix_color_html('Choose & pick:\n1. Blue (#008BDA)\n2. <Black> (#111111)')
    assert 'Choose &amp; pick:<br/>1. ' in rendered
    assert '<font data-mx-color="#008BDA">■</font> Blue (#008BDA)<br/>2. &lt;Black&gt; (#111111)' in rendered


def test_matrix_non_color_text_stays_plain_html():
    assert _matrix_color_html('No color here') == 'No color here'


def test_matrix_color_markup_accepts_eight_digit_hex():
    rendered = _matrix_color_html('Ocean (#11223344)')
    assert '<font data-mx-color="#11223344">■</font>' in rendered
    assert 'Ocean (#11223344)' in rendered
