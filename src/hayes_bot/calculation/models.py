"""Domain models used by the pure calculation engine."""

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum


class RepairType(StrEnum):
    ENGINE = "engine"
    BODY = "body"
    DOOR = "door"
    WINDOW = "window"
    TYRE = "tyre"
    MOTOR_OIL = "motor_oil"
    RADIATOR = "radiator"
    KIT = "kit"


class Severity(StrEnum):
    MINOR = "minor"
    MODERATE = "moderate"
    HEAVY = "heavy"
    SEVERE = "severe"
    EXTREME = "extreme"


class CalculationStatus(StrEnum):
    ELIGIBLE = "eligible"
    INELIGIBLE_PERCENTAGE = "ineligible_percentage"
    REVIEW_REQUIRED = "review_required"


@dataclass(frozen=True)
class RepairLine:
    repair_type: RepairType
    quantity: int = 1
    severity: Severity | None = None
    customer_price_cents: int | None = None


@dataclass(frozen=True)
class ParsedReceipt:
    reimbursement_percentage: Decimal | None
    repair_lines: tuple[RepairLine, ...]
    percentage_error: str | None = None


@dataclass(frozen=True)
class MaterialUsage:
    material: str
    units: int
    unit_price_cents: int
    total_cents: int


@dataclass(frozen=True)
class LineCalculation:
    repair_line: RepairLine
    material_usage: tuple[MaterialUsage, ...]
    line_total_cents: int
    explanation: str


@dataclass(frozen=True)
class CalculationResult:
    status: CalculationStatus
    contribution_cents: int
    line_calculations: tuple[LineCalculation, ...]
    reason: str | None
    ruleset_version: str