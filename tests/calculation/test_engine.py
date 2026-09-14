from decimal import Decimal

import pytest

from hayes_bot.calculation import (
    CalculationStatus,
    ParsedReceipt,
    RepairLine,
    RepairType,
    Severity,
    calculate_receipt,
)


def receipt(*lines: RepairLine, percentage: str = "100") -> ParsedReceipt:
    return ParsedReceipt(Decimal(percentage), tuple(lines))


def line(
    repair_type: RepairType,
    severity: Severity | None = None,
    quantity: int = 1,
    customer_price_cents: int | None = None,
) -> RepairLine:
    return RepairLine(repair_type, quantity, severity, customer_price_cents)


@pytest.mark.parametrize(
    ("severity", "expected_cents"),
    [
        (Severity.MINOR, 18000),
        (Severity.MODERATE, 29500),
        (Severity.HEAVY, 36000),
        (Severity.SEVERE, 42500),
        (Severity.EXTREME, 54000),
    ],
)
def test_every_engine_severity(severity: Severity, expected_cents: int) -> None:
    result = calculate_receipt(receipt(line(RepairType.ENGINE, severity)))

    assert result.status is CalculationStatus.ELIGIBLE
    assert result.contribution_cents == expected_cents


@pytest.mark.parametrize(
    ("severity", "expected_cents"),
    [
        (Severity.MINOR, 15500),
        (Severity.MODERATE, 24500),
        (Severity.HEAVY, 31000),
        (Severity.SEVERE, 37500),
        (Severity.EXTREME, 46500),
    ],
)
def test_every_body_severity(severity: Severity, expected_cents: int) -> None:
    result = calculate_receipt(receipt(line(RepairType.BODY, severity)))

    assert result.status is CalculationStatus.ELIGIBLE
    assert result.contribution_cents == expected_cents


@pytest.mark.parametrize(
    ("repair_type", "expected_cents"),
    [
        (RepairType.DOOR, 6500),
        (RepairType.WINDOW, 4000),
        (RepairType.TYRE, 1500),
        (RepairType.MOTOR_OIL, 28000),
        (RepairType.RADIATOR, 0),
    ],
)
def test_individual_parts(repair_type: RepairType, expected_cents: int) -> None:
    result = calculate_receipt(receipt(line(repair_type)))

    assert result.status is CalculationStatus.ELIGIBLE
    assert result.contribution_cents == expected_cents


def test_radiator_is_explicitly_excluded() -> None:
    result = calculate_receipt(receipt(line(RepairType.RADIATOR, quantity=10)))

    assert result.contribution_cents == 0
    assert result.line_calculations[0].material_usage == ()
    assert "excluded" in result.line_calculations[0].explanation


@pytest.mark.parametrize(
    ("repair_line", "expected_cents"),
    [
        (line(RepairType.BODY, Severity.MINOR, 2), 31000),
        (line(RepairType.BODY, Severity.MINOR, 3), 46500),
        (line(RepairType.DOOR, quantity=3), 19500),
        (line(RepairType.WINDOW, quantity=3), 12000),
        (line(RepairType.TYRE, quantity=4), 6000),
        (line(RepairType.MOTOR_OIL, quantity=2), 56000),
        (line(RepairType.RADIATOR, quantity=10), 0),
    ],
)
def test_quantity_scales_the_complete_material_rule(
    repair_line: RepairLine, expected_cents: int
) -> None:
    assert calculate_receipt(receipt(repair_line)).contribution_cents == expected_cents


@pytest.mark.parametrize("percentage", ["75", "50", "25", "99.99", "100.01"])
def test_any_percentage_other_than_exactly_100_is_ineligible(percentage: str) -> None:
    result = calculate_receipt(
        receipt(line(RepairType.ENGINE, Severity.EXTREME), percentage=percentage)
    )

    assert result.status is CalculationStatus.INELIGIBLE_PERCENTAGE
    assert result.contribution_cents == 0
    assert result.line_calculations == ()
    assert "exactly 100" in result.reason


def test_exactly_100_is_eligible() -> None:
    result = calculate_receipt(receipt(line(RepairType.BODY, Severity.MINOR)))

    assert result.status is CalculationStatus.ELIGIBLE
    assert result.contribution_cents == 15500


def test_missing_percentage_requires_review() -> None:
    result = calculate_receipt(ParsedReceipt(None, (line(RepairType.DOOR),)))

    assert result.status is CalculationStatus.REVIEW_REQUIRED
    assert result.contribution_cents == 0
    assert "missing" in result.reason.lower()


def test_malformed_percentage_requires_review() -> None:
    result = calculate_receipt(
        ParsedReceipt(None, (line(RepairType.DOOR),), percentage_error="Malformed percentage")
    )

    assert result.status is CalculationStatus.REVIEW_REQUIRED
    assert result.contribution_cents == 0
    assert result.reason == "Malformed percentage"


@pytest.mark.parametrize("quantity", [0, -1, 1.5, True])
def test_invalid_quantities_require_review(quantity: object) -> None:
    result = calculate_receipt(
        receipt(line(RepairType.DOOR, quantity=quantity))  # type: ignore[arg-type]
    )

    assert result.status is CalculationStatus.REVIEW_REQUIRED
    assert result.contribution_cents == 0


def test_multiple_lines_sum_to_885_dollars() -> None:
    result = calculate_receipt(
        receipt(
            line(RepairType.ENGINE, Severity.MODERATE),
            line(RepairType.BODY, Severity.MODERATE),
            line(RepairType.DOOR),
            line(RepairType.MOTOR_OIL),
        )
    )

    assert result.contribution_cents == 88500
    assert sum(item.line_total_cents for item in result.line_calculations) == 88500


def test_sample_receipt_calculates_275_dollars() -> None:
    result = calculate_receipt(
        receipt(
            line(RepairType.BODY, Severity.MINOR, customer_price_cents=26000),
            line(RepairType.WINDOW, quantity=3, customer_price_cents=18000),
        )
    )

    assert result.contribution_cents == 27500


def test_customer_prices_do_not_affect_reimbursement() -> None:
    first = calculate_receipt(
        receipt(line(RepairType.BODY, Severity.MINOR, customer_price_cents=1))
    )
    second = calculate_receipt(
        receipt(line(RepairType.BODY, Severity.MINOR, customer_price_cents=99999999))
    )

    assert first.contribution_cents == second.contribution_cents == 15500


@pytest.mark.parametrize("field_value", [0, 1, 99999999, None])
def test_non_material_receipt_values_cannot_change_result(field_value: int | None) -> None:
    result = calculate_receipt(
        receipt(line(RepairType.DOOR, customer_price_cents=field_value))
    )

    assert result.contribution_cents == 6500


def test_unknown_repair_type_requires_review() -> None:
    unknown_line = RepairLine("laser_repair", quantity=1)  # type: ignore[arg-type]

    result = calculate_receipt(receipt(unknown_line))

    assert result.status is CalculationStatus.REVIEW_REQUIRED
    assert result.contribution_cents == 0
    assert "unknown repair type" in result.reason.lower()


def test_unknown_severity_requires_review() -> None:
    unknown_line = RepairLine(RepairType.ENGINE, severity="catastrophic")  # type: ignore[arg-type]

    result = calculate_receipt(receipt(unknown_line))

    assert result.status is CalculationStatus.REVIEW_REQUIRED
    assert result.contribution_cents == 0
    assert "unknown severity" in result.reason.lower()


def test_unsupported_severity_combination_requires_review() -> None:
    result = calculate_receipt(receipt(line(RepairType.DOOR, Severity.MINOR)))

    assert result.status is CalculationStatus.REVIEW_REQUIRED
    assert result.contribution_cents == 0


def test_no_repair_lines_requires_review() -> None:
    result = calculate_receipt(ParsedReceipt(Decimal("100"), ()))

    assert result.status is CalculationStatus.REVIEW_REQUIRED
    assert result.contribution_cents == 0


def test_unknown_line_does_not_partially_calculate_other_lines() -> None:
    unknown_line = RepairLine("unknown", quantity=1)  # type: ignore[arg-type]
    result = calculate_receipt(
        receipt(line(RepairType.DOOR), unknown_line)
    )

    assert result.status is CalculationStatus.REVIEW_REQUIRED
    assert result.contribution_cents == 0
    assert result.line_calculations == ()


def test_calculation_is_deterministic_and_reports_ruleset_version() -> None:
    parsed = receipt(line(RepairType.ENGINE, Severity.HEAVY, quantity=2))

    first = calculate_receipt(parsed)
    second = calculate_receipt(parsed)

    assert first == second
    assert first.ruleset_version == "hayes-authoritative-2026-09-14"