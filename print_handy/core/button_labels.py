"""What an answer button shows on a chat client: a short form of the choice, and how wide it is.

Discord and Telegram buttons share a phone-width row. A long label either is cut there (#2199) or takes a
row of its own, and a question of long labels turns into a ragged stack. So the buttons show these short
forms. The choice itself never changes: a press, a typed answer, the answer line and the records all keep
the full text, which numbered lists (Matrix) and web chat show as it is.
"""
from __future__ import annotations

import re

_SHORT = {
    "one color for everything": "One color for all",
    "choose every part individually": "Pick part by part",
    "choose colors for these parts": "Choose colors",
    "keep distinct source regions": "Keep regions",
    "keep the height-based colors": "Keep the colors",
    "same colors as last time": "Same as last time",
    "cancel print request": "Cancel print",
}
# 'Choose colors (all 5 smalls share one color)': the question names what shares a color.
_GROUPED_COLORS = re.compile(r"choose colors \(.+", re.I | re.S)
# The Ready question's buttons ('Slice and print with supports (recommended)'): the slice they start from
# is already made by the time the question is asked.
_SLICE_AND_PRINT = re.compile(r"slice and print\b", re.I)


def short_label(choice: object) -> str:
    """The button text for one choice; a choice without a short form is shown whole."""
    text = str(choice)
    known = _SHORT.get(" ".join(text.split()).casefold())
    if known:
        return known
    if _GROUPED_COLORS.fullmatch(text.strip()):
        return "Choose colors"
    return _SLICE_AND_PRINT.sub("Print", text, count=1) if _SLICE_AND_PRINT.match(text) else text


def typed_short_label(text: object, choices) -> int | None:
    """The index of the one choice whose button shows exactly ``text``, or None."""
    value = " ".join(str(text or "").split()).casefold()
    found = [i for i, choice in enumerate(choices) if short_label(choice).casefold() == value]
    return found[0] if value and len(found) == 1 else None
