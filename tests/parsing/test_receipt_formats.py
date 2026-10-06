import pytest

from hayes_bot.calculation import calculate_receipt
from hayes_bot.calculation.models import CalculationStatus, RepairType, Severity
from hayes_bot.parsing import parse_receipt

VEHICLE_REPAIR_RECEIPT = """Vehicle Repair
Customer: Priyansh Walker (CID 19)
Vehicle: BF Lady Bird (NA)
Subtotal: $740.00
Discount: 100%
Total: $0.00
Profit: $-400.00
Repairs:
Engine: Minor ($350.00)
Body: Minor ($290.00)
Doors: 1 ($100.00)"""


def _lines(text: str) -> list[tuple[str, str | None, int]]:
    parsed = parse_receipt(text)
    assert parsed.percentage_error is None
    return [
        (line.repair_type.value, line.severity.value if line.severity else None, line.quantity)
        for line in parsed.repair_lines
    ]


def test_vehicle_repair_format_is_read_and_calculated() -> None:
    result = calculate_receipt(parse_receipt(VEHICLE_REPAIR_RECEIPT))

    assert result.status is CalculationStatus.ELIGIBLE
    assert _lines(VEHICLE_REPAIR_RECEIPT) == [
        ("engine", "minor", 1),
        ("body", "minor", 1),
        ("door", None, 1),
    ]
    # Matches the receipt's own "Profit: $-400.00" material cost.
    assert result.contribution_cents == 40_000


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        ("Doors: 1 ($100.00)", ("door", None, 1)),
        ("Doors: 3", ("door", None, 3)),
        ("Door: x2", ("door", None, 2)),
        ("Windows: 2 ($80.00)", ("window", None, 2)),
        ("Tyres: 4", ("tyre", None, 4)),
        ("Tires: x4 ($60.00)", ("tyre", None, 4)),
        ("Engine: Moderate", ("engine", "moderate", 1)),
    ],
)
def test_labeled_items_accept_plurals_and_bare_quantities(item, expected) -> None:
    assert _lines(f"Discount: 100%\nRepairs:\n{item}") == [expected]


@pytest.mark.parametrize(
    "text",
    [
        "Discount: 100%\nRepairs:\nDoor: 1\nRepair Kit: 2 ($500.00)",
        "Repairs: Door x1, Repair Kit x2\nDiscount: -100%",
        "Repairs: Door x1, Advanced Repair Kits x1\nDiscount: 100%",
        "Discount: 100%\nRepairs:\nDoor: 1\nKits: Advanced x3",
    ],
)
def test_kits_count_as_zero_instead_of_needing_review(text) -> None:
    result = calculate_receipt(parse_receipt(text))

    assert result.status is CalculationStatus.ELIGIBLE
    assert result.contribution_cents == 6_500  # just the one door
    kit_lines = [
        line for line in result.line_calculations if line.repair_line.repair_type is RepairType.KIT
    ]
    assert len(kit_lines) == 1 and kit_lines[0].line_total_cents == 0


def test_receipt_fields_after_the_repairs_list_end_it() -> None:
    text = "Repairs:\nEngine: Minor\nDoors: 1\nDiscount: 100%\nTotal: $0.00"

    assert _lines(text) == [("engine", "minor", 1), ("door", None, 1)]


def test_an_unknown_repair_still_needs_review() -> None:
    result = calculate_receipt(parse_receipt("Discount: 100%\nRepairs:\nBumper: 1"))

    assert result.status is CalculationStatus.REVIEW_REQUIRED
    assert result.reason == "Unknown repair type: bumper"


def test_severity_is_still_read_for_non_kit_items() -> None:
    parsed = parse_receipt("Discount: 100%\nRepairs:\nBody: Heavy x2")

    assert parsed.repair_lines[0].severity is Severity.HEAVY
    assert parsed.repair_lines[0].quantity == 2
