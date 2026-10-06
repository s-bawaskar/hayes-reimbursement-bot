"""The authoritative HAYES material rules, represented as immutable data."""

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

from .models import RepairType, Severity


@dataclass(frozen=True)
class MaterialRule:
    material: str
    units: int
    unit_price_cents: int


@dataclass(frozen=True)
class HayesRuleset:
    version: str
    material_prices_cents: Mapping[str, int]
    repair_rules: Mapping[tuple[RepairType, Severity | None], tuple[MaterialRule, ...]]


def _material(material: str, units: int, unit_price_cents: int) -> MaterialRule:
    return MaterialRule(material, units, unit_price_cents)


def _severity_rules(
    repair_type: RepairType,
    material: str,
    unit_price_cents: int,
    scrap_units: tuple[int, int, int, int, int],
    primary_units: tuple[int, int, int, int, int],
) -> dict[tuple[RepairType, Severity], tuple[MaterialRule, ...]]:
    severities = tuple(Severity)
    return {
        (repair_type, severity): (
            _material(material, primary, unit_price_cents),
            _material("Processed Metal / Scrap", scrap, 6500),
        )
        for severity, primary, scrap in zip(severities, primary_units, scrap_units)
    }


_engine_rules = _severity_rules(
    RepairType.ENGINE,
    "Refined Steel",
    11500,
    (1, 1, 2, 3, 3),
    (1, 2, 2, 2, 3),
)
_body_rules = _severity_rules(
    RepairType.BODY,
    "Purified Aluminum",
    9000,
    (1, 1, 2, 3, 3),
    (1, 2, 2, 2, 3),
)


AUTHORITATIVE_RULESET = HayesRuleset(
    version="hayes-authoritative-2026-09-14",
    material_prices_cents=MappingProxyType(
        {
            "Purified Aluminum": 9000,
            "Processed Metal / Scrap": 6500,
            "Refined Steel": 11500,
            "Tempered / Hardened Glass": 4000,
            "Vulcanized Rubber": 1500,
            "Motor Oil": 28000,
            "Radiator": 0,
        }
    ),
    repair_rules=MappingProxyType(
        {
            **_engine_rules,
            **_body_rules,
            (RepairType.DOOR, None): (_material("Processed Metal / Scrap", 1, 6500),),
            (RepairType.WINDOW, None): (
                _material("Tempered / Hardened Glass", 1, 4000),
            ),
            (RepairType.TYRE, None): (_material("Vulcanized Rubber", 1, 1500),),
            (RepairType.MOTOR_OIL, None): (_material("Motor Oil", 1, 28000),),
            (RepairType.RADIATOR, None): (),
            # Repair kits are listed on some receipts but never reimbursed.
            (RepairType.KIT, None): (),
        }
    ),
)