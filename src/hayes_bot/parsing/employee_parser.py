"""Parsing for the "Label : value" employee record paste format, e.g.::

    Character Name : Dmitri Sarkaar
    Character ID : 2501
    Phone Number : 177-2962
    Rockstar License : aea0c8f9deba3032636ab71b546cd2bac8d5c433
    Discord : 706477292737527829
"""

from __future__ import annotations

import re

_FIELD_ALIASES = {
    "character name": "character_name",
    "name": "character_name",
    "character id": "character_id",
    "cid": "character_id",
    "phone number": "phone_number",
    "phone": "phone_number",
    "rockstar license": "rockstar_license",
    "license": "rockstar_license",
    "discord": "discord_id",
    "discord id": "discord_id",
}


def parse_employee_record(text: str) -> dict[str, str]:
    """Parse a "Label : value" block into its known fields.

    Recognizes Character Name, Character ID/CID, Phone Number/Phone, Rockstar
    License, and Discord/Discord ID, case-insensitively. A line that doesn't
    match a known label is skipped rather than erroring -- this tolerates
    small variations in what gets pasted rather than enforcing an exact
    template. A field that's missing from the pasted text is simply absent
    from the returned dict.
    """
    fields: dict[str, str] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        label, _, value = line.partition(":")
        key = _FIELD_ALIASES.get(label.strip().lower())
        if key is None:
            continue
        fields[key] = value.strip()
    return fields


_LABEL_PATTERN = re.compile(
    r"(?<![A-Za-z])("
    + "|".join(sorted((re.escape(label) for label in _FIELD_ALIASES), key=len, reverse=True))
    + r")[ \t]*:",
    re.IGNORECASE,
)
_TRAILING_LIST_NUMBER = re.compile(r"\s*\d+\.\s*$")


def parse_employee_records(text: str) -> list[dict[str, str]]:
    """Parse many employee records pasted at once.

    Handles both the one-field-per-line block and a numbered list with every
    field on one line (``1. **Character Name :** Ajay Vagh **Character ID :**
    9282 ...``) -- Discord bold markers and list numbers are stripped. A new
    record starts each time a Character Name label appears again.
    """
    text = text.replace("**", "")
    matches = list(_LABEL_PATTERN.finditer(text))
    records: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        key = _FIELD_ALIASES[match.group(1).lower()]
        value = _TRAILING_LIST_NUMBER.sub("", text[match.end() : end]).strip()
        if key == "character_name" and current:
            records.append(current)
            current = {}
        current[key] = value
    if current:
        records.append(current)
    return records
