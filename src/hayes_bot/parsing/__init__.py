"""Deterministic parsing of HAYES receipt and employee-record text."""

from .employee_parser import parse_employee_record
from .receipt_parser import is_receipt_candidate, parse_receipt

__all__ = ["is_receipt_candidate", "parse_receipt", "parse_employee_record"]