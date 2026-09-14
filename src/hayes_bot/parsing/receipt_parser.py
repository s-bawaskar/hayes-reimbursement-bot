"""Conservative parser for the text receipt format used in Discord tickets."""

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
_REPAIRS_PATTERN = re.compile(
    r"^\s*repairs\s*:\s*(?P<repairs>.+?)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
_LINE_PATTERN = re.compile(
    r"(?P<name>[A-Za-z][A-Za-z ]*?)\s*"
    r"(?:\(\s*(?P<severity>[A-Za-z]+)\s*\))?\s*"
    r"(?:[xX*]\s*)?(?P<quantity>\d+)"
    r"(?:\s*\$\s*(?P<price>\d+(?:\.\d+)?))?"
    r"(?=\s*,|\s*$)",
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
    return _REPAIRS_PATTERN.search(text) is not None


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

    repairs_match = _REPAIRS_PATTERN.search(text)
    if repairs_match is None:
        return ParsedReceipt(percentage, (), "Repairs line is missing")

    repair_lines, error = _parse_repair_lines(repairs_match.group("repairs"))
    if error is not None:
        return ParsedReceipt(percentage, (), error)
    return ParsedReceipt(percentage, tuple(repair_lines))


def _parse_repair_lines(text: str) -> tuple[list[RepairLine], str | None]:
    lines: list[RepairLine] = []
    for segment in text.split(","):
        segment = segment.strip()
        if not segment:
            return [], "Repair line contains an empty item"
        match = _LINE_PATTERN.fullmatch(segment)
        if match is None:
            return [], f"Unable to parse repair item: {segment}"

        repair_name = match.group("name").strip().lower()
        repair_type = _REPAIR_ALIASES.get(repair_name)
        if repair_type is None:
            return [], f"Unknown repair type: {repair_name}"

        severity_text = match.group("severity")
        severity = None
        if severity_text is not None:
            severity = _SEVERITY_ALIASES.get(severity_text.strip().lower())
            if severity is None:
                return [], f"Unknown severity: {severity_text}"

        quantity = int(match.group("quantity"))
        price_text = match.group("price")
        customer_price_cents = None
        if price_text is not None:
            customer_price_cents = int(Decimal(price_text) * 100)
        lines.append(
            RepairLine(
                repair_type=repair_type,
                severity=severity,
                quantity=quantity,
                customer_price_cents=customer_price_cents,
            )
        )
    return lines, None