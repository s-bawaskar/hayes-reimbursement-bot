from decimal import Decimal

import pytest

from hayes_bot.calculation.models import RepairType, Severity
from hayes_bot.parsing import parse_receipt

LABELED_RECEIPT = """Vehicle Repair
Customer: Ash Kozlovsky (CID 1073)
Vehicle: Harlan Fallen Rider (07ZVR807)
Subtotal: $640.00
Discount: 100%
Total: $0.00
Profit: $-335.00
Repairs:
Engine: Minor ($350.00)
Body: Minor ($290.00)
By: @Hayes | Dino James"""

SAMPLE_RECEIPT = """Michel Jackson (CID 1874)
Paragon R (83FAY484)
Repairs: Body(Min) x1 $260, Win x3 $180
Sub $440 -100% ($440)
Total: $0"""


def test_parses_first_supplied_receipt() -> None:
    parsed = parse_receipt(SAMPLE_RECEIPT)

    assert parsed.reimbursement_percentage == Decimal("100")
    assert len(parsed.repair_lines) == 2
    assert parsed.repair_lines[0].repair_type is RepairType.BODY
    assert parsed.repair_lines[0].severity is Severity.MINOR
    assert parsed.repair_lines[0].quantity == 1
    assert parsed.repair_lines[0].customer_price_cents == 26000
    assert parsed.repair_lines[1].repair_type is RepairType.WINDOW
    assert parsed.repair_lines[1].quantity == 3
    assert parsed.repair_lines[1].customer_price_cents == 18000


def test_parses_second_supplied_receipt_without_using_customer_prices() -> None:
    parsed = parse_receipt(
        """Repairs: Engine(Mod) x1 $495, Body(Mod) x1 $395, Door x1 $100, Oil x1 $750
        Sub $1740 -100% ($1740)"""
    )

    assert parsed.reimbursement_percentage == Decimal("100")
    assert [item.repair_type for item in parsed.repair_lines] == [
        RepairType.ENGINE,
        RepairType.BODY,
        RepairType.DOOR,
        RepairType.MOTOR_OIL,
    ]
    assert [item.customer_price_cents for item in parsed.repair_lines] == [
        49500,
        39500,
        10000,
        75000,
    ]


@pytest.mark.parametrize("discount", ["-100%", "100%", "-100.0%", "  -100 %"])
def test_normalizes_exact_100_percent(discount: str) -> None:
    parsed = parse_receipt(f"Repairs: Door x1\nSub $1 {discount} ($1)")

    assert parsed.reimbursement_percentage == Decimal("100")
    assert parsed.percentage_error is None


@pytest.mark.parametrize("discount", ["-75%", "-50%", "-25%", "75%"])
def test_parses_non_100_percent_for_engine_eligibility_gate(discount: str) -> None:
    parsed = parse_receipt(f"Repairs: Door x1\nSub $1 {discount} ($1)")

    assert parsed.reimbursement_percentage < 100
    assert parsed.percentage_error is None


def test_missing_percentage_requires_review() -> None:
    parsed = parse_receipt("Repairs: Door x1\nSub $65")

    assert parsed.reimbursement_percentage is None
    assert parsed.repair_lines == ()
    assert parsed.percentage_error is not None


def test_malformed_percentage_requires_review() -> None:
    parsed = parse_receipt("Repairs: Door x1\nSub $65 -one hundred% ($65)")

    assert parsed.reimbursement_percentage is None
    assert parsed.percentage_error is not None


def test_unknown_repair_requires_review() -> None:
    parsed = parse_receipt("Repairs: Spoiler x1 $100\nSub $100 -100% ($100)")

    assert parsed.repair_lines == ()
    assert "unknown repair" in parsed.percentage_error.lower()


def test_unknown_severity_requires_review() -> None:
    parsed = parse_receipt("Repairs: Engine(Catastrophic) x1\nSub $100 -100% ($100)")

    assert parsed.repair_lines == ()
    assert "unknown severity" in parsed.percentage_error.lower()


def test_missing_repairs_line_requires_review() -> None:
    parsed = parse_receipt("Customer\nSub $100 -100% ($100)")

    assert parsed.repair_lines == ()
    assert "repairs" in parsed.percentage_error.lower()


def test_malformed_repair_item_requires_review() -> None:
    parsed = parse_receipt("Repairs: Body(Min) ???\nSub $100 -100% ($100)")

    assert parsed.repair_lines == ()
    assert parsed.percentage_error is not None


def test_radiator_is_parsed_for_audit_and_left_to_engine_exclusion() -> None:
    parsed = parse_receipt("Repairs: Radiator x4 $1000\nSub $1000 -100% ($1000)")

    assert parsed.repair_lines[0].repair_type is RepairType.RADIATOR
    assert parsed.repair_lines[0].quantity == 4


def test_case_and_spacing_variation_is_supported() -> None:
    parsed = parse_receipt("repairs: body ( mod ) X 2 $999\nsub -100% ($1)")

    assert parsed.repair_lines[0].repair_type is RepairType.BODY
    assert parsed.repair_lines[0].severity is Severity.MODERATE
    assert parsed.repair_lines[0].quantity == 2


def test_parses_labeled_block_receipt_format() -> None:
    parsed = parse_receipt(LABELED_RECEIPT)

    assert parsed.reimbursement_percentage == Decimal("100")
    assert parsed.percentage_error is None
    assert len(parsed.repair_lines) == 2
    assert parsed.repair_lines[0].repair_type is RepairType.ENGINE
    assert parsed.repair_lines[0].severity is Severity.MINOR
    assert parsed.repair_lines[0].quantity == 1
    assert parsed.repair_lines[0].customer_price_cents == 35000
    assert parsed.repair_lines[1].repair_type is RepairType.BODY
    assert parsed.repair_lines[1].severity is Severity.MINOR
    assert parsed.repair_lines[1].customer_price_cents == 29000


def test_labeled_block_stops_at_signature_line_not_a_repair_item() -> None:
    parsed = parse_receipt(LABELED_RECEIPT)

    # "By: @Hayes | Dino James" must not be treated as a third repair item.
    assert len(parsed.repair_lines) == 2


def test_labeled_block_without_severity_defaults_quantity_to_one() -> None:
    parsed = parse_receipt("Discount: 100%\nRepairs:\nDoor: ($65.00)")

    assert parsed.repair_lines[0].repair_type is RepairType.DOOR
    assert parsed.repair_lines[0].severity is None
    assert parsed.repair_lines[0].quantity == 1
    assert parsed.repair_lines[0].customer_price_cents == 6500


def test_labeled_block_unknown_repair_requires_review() -> None:
    parsed = parse_receipt("Discount: 100%\nRepairs:\nSpoiler: Minor ($100.00)")

    assert parsed.repair_lines == ()
    assert "unknown repair" in parsed.percentage_error.lower()


def test_labeled_block_malformed_item_requires_review() -> None:
    parsed = parse_receipt("Discount: 100%\nRepairs:\n??? not a repair line")

    assert parsed.repair_lines == ()
    assert "unable to parse" in parsed.percentage_error.lower()


def test_bare_repairs_header_with_no_following_lines_requires_review() -> None:
    parsed = parse_receipt("Discount: 100%\nRepairs:")

    assert parsed.repair_lines == ()
    assert "repairs" in parsed.percentage_error.lower()


def test_parses_the_tyr_abbreviation_as_tyre() -> None:
    parsed = parse_receipt(
        """Repairs: Engine(Ext) x1 $860, Body(Ext) x1 $710, Door x1 $100, Win x6 $360, Tyr x2 $80
Sub $2110 -100% ($2110)"""
    )

    assert parsed.percentage_error is None
    assert parsed.repair_lines[-1].repair_type is RepairType.TYRE
    assert parsed.repair_lines[-1].quantity == 2
