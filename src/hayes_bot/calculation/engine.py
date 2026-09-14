"""Pure, deterministic implementation of the authoritative HAYES rules."""

from .models import (
    CalculationResult,
    CalculationStatus,
    LineCalculation,
    MaterialUsage,
    ParsedReceipt,
    RepairLine,
)
from .rules import AUTHORITATIVE_RULESET, HayesRuleset


def calculate_receipt(
    receipt: ParsedReceipt,
    ruleset: HayesRuleset = AUTHORITATIVE_RULESET,
) -> CalculationResult:
    """Calculate one receipt without using customer pricing fields.

    Eligibility is intentionally checked before rule lookup. Thus a known
    non-100% receipt contributes zero without calculating its repair lines.
    """
    if receipt.percentage_error is not None or receipt.reimbursement_percentage is None:
        reason = receipt.percentage_error or "Reimbursement percentage is missing"
        return _review_result(reason, ruleset.version)

    if receipt.reimbursement_percentage != 100:
        return CalculationResult(
            status=CalculationStatus.INELIGIBLE_PERCENTAGE,
            contribution_cents=0,
            line_calculations=(),
            reason=(
                "Receipt reimbursement percentage must be exactly 100%; "
                f"received {receipt.reimbursement_percentage}%"
            ),
            ruleset_version=ruleset.version,
        )

    validation_error = _validate_lines(receipt.repair_lines, ruleset)
    if validation_error is not None:
        return _review_result(validation_error, ruleset.version)

    line_calculations = tuple(
        _calculate_line(line, ruleset) for line in receipt.repair_lines
    )
    return CalculationResult(
        status=CalculationStatus.ELIGIBLE,
        contribution_cents=sum(line.line_total_cents for line in line_calculations),
        line_calculations=line_calculations,
        reason=None,
        ruleset_version=ruleset.version,
    )


def _validate_lines(
    repair_lines: tuple[RepairLine, ...],
    ruleset: HayesRuleset,
) -> str | None:
    if not repair_lines:
        return "Receipt contains no repair lines"

    for line in repair_lines:
        if isinstance(line.quantity, bool) or not isinstance(line.quantity, int):
            return f"Quantity must be a positive integer for {_label(line.repair_type)}"
        if line.quantity <= 0:
            return f"Quantity must be positive for {_label(line.repair_type)}"
        if not hasattr(line.repair_type, "value"):
            return f"Unknown repair type: {line.repair_type}"
        if line.severity is not None and not hasattr(line.severity, "value"):
            return f"Unknown severity: {line.severity}"
        if (line.repair_type, line.severity) not in ruleset.repair_rules:
            severity = _label(line.severity) if line.severity is not None else "none"
            return (
                f"No authoritative rule for repair {_label(line.repair_type)} "
                f"with severity {severity}"
            )
    return None


def _label(value: object) -> str:
    return str(getattr(value, "value", value))


def _calculate_line(line: RepairLine, ruleset: HayesRuleset) -> LineCalculation:
    rules = ruleset.repair_rules[(line.repair_type, line.severity)]
    material_usage = tuple(
        MaterialUsage(
            material=rule.material,
            units=rule.units * line.quantity,
            unit_price_cents=rule.unit_price_cents,
            total_cents=rule.units * line.quantity * rule.unit_price_cents,
        )
        for rule in rules
    )
    total_cents = sum(usage.total_cents for usage in material_usage)
    if not material_usage:
        explanation = f"{line.repair_type.value} is explicitly excluded"
    else:
        explanation = "; ".join(
            f"{usage.units} {usage.material} x ${usage.unit_price_cents / 100:.2f}"
            for usage in material_usage
        )
    return LineCalculation(line, material_usage, total_cents, explanation)


def _review_result(reason: str, ruleset_version: str) -> CalculationResult:
    return CalculationResult(
        status=CalculationStatus.REVIEW_REQUIRED,
        contribution_cents=0,
        line_calculations=(),
        reason=reason,
        ruleset_version=ruleset_version,
    )