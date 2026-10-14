"""House style for people's names: first letter of each name capitalised, the rest lowercase."""

from __future__ import annotations

import re

_NAME_PART = re.compile(r"[^\s\-'’]+")


def proper_name(value: str) -> str:
    """'JOHN  doe' -> 'John Doe'; hyphen and apostrophe parts get capitals too
    ('mary-jane' -> 'Mary-Jane', "o'brien" -> "O'Brien")."""
    collapsed = " ".join(value.split())
    return _NAME_PART.sub(lambda match: match.group(0).capitalize(), collapsed)
