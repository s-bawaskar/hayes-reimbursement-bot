"""Parsing for the "Label : value" employee record paste format, e.g.::

    Character Name : Dmitri Sarkaar
    Character ID : 2501
    Phone Number : 177-2962
    Rockstar License : aea0c8f9deba3032636ab71b546cd2bac8d5c433
    Discord : 706477292737527829
"""

from __future__ import annotations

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
