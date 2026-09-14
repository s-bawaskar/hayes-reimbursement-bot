"""Conservative parser for the text receipt formats used in Discord tickets.

Two receipt layouts are supported:

1. Inline: ``Repairs: Door x1, Engine(Ext) x1`` -- comma-separated items on the
   same line as the "Repairs:" label.
2. Labeled block: a bare ``Repairs:`` label followed by one item per line, e.g.
   ``Engine: Minor ($350.00)``, until a blank line, a "By:" signature line, or
   the end of the message.

Anything that does not cleanly match either shape is reported as a review
reason rather than guessed at.
"""

import re
from decimal import Decimal, InvalidOperation

from hayes_bot.calculation.models import (
    ParsedReceipt,
    RepairLine,
    RepairType,
    Severity,
)

_PERCENTAGE_PATTERN = re.compile(
    r"(?P<discount>[-+]?\s*\d+(?:\.\d+)?)\s*%"
)
_REPAIRS_HEADER_PATTERN = re.compile(
    r"^[ \t]*repairs[ \t]*:[ \t]*(?P<inline>.*)$",
    re.IGNORECASE | re.MULTILINE,
)
_SIGNATURE_LINE_PATTERN = re.compile(r"^by\s*:", re.IGNORECASE)
_INLINE_ITEM_PATTERN = re.compile(
    r"(?P<name>[A-Za-z][A-Za-z ]*?)\s*"
    r"(?:\(\s*(?P<severity>[A-Za-z]+)\s*\))?\s*"
    r"(?:[xX*]\s*)?(?P<quantity>\d+)"
    r"(?:\s*\$\s*(?P<price>\d+(?:\.\d+)?))?"
    r"(?=\s*,|\s*$)",
    re.IGNORECASE,
)
_LABELED_ITEM_PATTERN = re.compile(
    r"^(?P<name>[A-Za-z][A-Za-z ]*?)\s*:\s*"
    r"(?:(?P<severity>[A-Za-z]+)\s*)?"
    r"(?:[xX*]\s*(?P<quantity>\d+)\s*)?"
    r"(?:\(\s*\$\s*(?P<price>\d+(?:\.\d+)?)\s*\))?$",
    re.IGNORECASE,
)

_REPAIR_ALIASES = {
    "engine": RepairType.ENGINE,
    "body": RepairType.BODY,
    "door": RepairType.DOOR,
    "window": RepairType.WINDOW,
    "win": RepairType.WINDOW,
    "tyre": RepairType.TYRE,
    "tire": RepairType.TYRE,
    "motor oil": RepairType.MOTOR_OIL,
    "oil": RepairType.MOTOR_OIL,
    "radiator": RepairType.RADIATOR,
}
_SEVERITY_ALIASES = {
    "min": Severity.MINOR,
    "minor": Severity.MINOR,
    "mod": Severity.MODERATE,
    "moderate": Severity.MODERATE,
    "hvy": Severity.HEAVY,
    "heavy": Severity.HEAVY,
    "sev": Severity.SEVERE,
    "severe": Severity.SEVERE,
    "ext": Severity.EXTREME,
    "extreme": Severity.EXTREME,
}


def is_receipt_candidate(text: str) -> bool:
    """Return true only when the message contains the receipt marker."""
    return _REPAIRS_HEADER_PATTERN.search(text) is not None


def parse_receipt(text: str) -> ParsedReceipt:
    """Parse one receipt, returning review-required data instead of guessing."""
    percentage_match = _PERCENTAGE_PATTERN.search(text)
    if percentage_match is None:
        return ParsedReceipt(None, (), "Reimbursement percentage is missing or malformed")

    percentage_text = percentage_match.group("discount").replace(" ", "")
    if percentage_text.startswith("-"):
        percentage_text = percentage_text[1:]
    try:
        percentage = Decimal(percentage_text)
    except InvalidOperation:
        return ParsedReceipt(None, (), "Reimbursement percentage is malformed")

    header_match = _REPAIRS_HEADER_PATTERN.search(text)
    if header_match is None:
        return ParsedReceipt(percentage, (), "Repairs line is missing")

    inline = header_match.group("inline").strip()
    if inline:
        repair_lines, error = _parse_inline_repair_lines(inline)
    else:
        labeled_lines = _following_labeled_lines(text, header_match)
        if not labeled_lines:
            return ParsedReceipt(percentage, (), "Repairs line is missing")
        repair_lines, error = _parse_labeled_repair_lines(labeled_lines)
    if error is not None:
        return ParsedReceipt(percentage, (), error)
    return ParsedReceipt(percentage, tuple(repair_lines))


def _following_labeled_lines(text: str, header_match: re.Match[str]) -> list[str]:
    """Lines after a bare 'Repairs:' label, up to a blank line or 'By:' signature."""
    header_line_no = text.count("\n", 0, header_match.start())
    collected: list[str] = []
    for line in text.splitlines()[header_line_no + 1 :]:
        stripped = line.strip()
        if not stripped or _SIGNATURE_LINE_PATTERN.match(stripped):
            break
        collected.append(stripped)
    return collected


def _parse_inline_repair_lines(text: str) -> tuple[list[RepairLine], str | None]:
    lines: list[RepairLine] = []
    for segment in text.split(","):
        segment = segment.strip()
        if not segment:
            return [], "Repair line contains an empty item"
        match = _INLINE_ITEM_PATTERN.fullmatch(segment)
        if match is None:
            return [], f"Unable to parse repair item: {segment}"

        repair_type, error = _resolve_repair_type(match.group("name"))
        if error is not None:
            return [], error
        severity, error = _resolve_severity(match.group("severity"))
        if error is not None:
            return [], error

        quantity = int(match.group("quantity"))
        lines.append(
            RepairLine(
                repair_type=repair_type,
                severity=severity,
                quantity=quantity,
                customer_price_cents=_price_cents(match.group("price")),
            )
        )
    return lines, None


def _parse_labeled_repair_lines(lines: list[str]) -> tuple[list[RepairLine], str | None]:
    parsed: list[RepairLine] = []
    for line in lines:
        match = _LABELED_ITEM_PATTERN.fullmatch(line)
        if match is None:
            return [], f"Unable to parse repair item: {line}"

        repair_type, error = _resolve_repair_type(match.group("name"))
        if error is not None:
            return [], error
        severity, error = _resolve_severity(match.group("severity"))
        if error is not None:
            return [], error

        quantity_text = match.group("quantity")
        quantity = int(quantity_text) if quantity_text is not None else 1
        parsed.append(
            RepairLine(
                repair_type=repair_type,
                severity=severity,
                quantity=quantity,
                customer_price_cents=_price_cents(match.group("price")),
            )
        )
    return parsed, None


def _resolve_repair_type(name: str) -> tuple[RepairType | None, str | None]:
    repair_name = name.strip().lower()
    repair_type = _REPAIR_ALIASES.get(repair_name)
    if repair_type is None:
        return None, f"Unknown repair type: {repair_name}"
    return repair_type, None


def _resolve_severity(severity_text: str | None) -> tuple[Severity | None, str | None]:
    if severity_text is None:
        return None, None
    severity = _SEVERITY_ALIASES.get(severity_text.strip().lower())
    if severity is None:
        return None, f"Unknown severity: {severity_text}"
    return severity, None


def _price_cents(price_text: str | None) -> int | None:
    if price_text is None:
        return None
    return int(Decimal(price_text) * 100)
