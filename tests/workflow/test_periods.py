from datetime import UTC, datetime

import pytest

from hayes_bot.workflow import period_for_timestamp


def test_period_uses_monday_through_sunday_in_ist() -> None:
    period = period_for_timestamp(datetime(2026, 9, 16, 12, tzinfo=UTC))

    assert period.starts_on.isoformat() == "2026-09-14"
    assert period.ends_on.isoformat() == "2026-09-20"
    assert period.starts_at.isoformat() == "2026-09-14T00:00:00+05:30"


def test_utc_boundary_is_assigned_using_ist() -> None:
    sunday_late_in_ist = datetime(2026, 9, 20, 18, 29, tzinfo=UTC)
    monday_in_ist = datetime(2026, 9, 20, 18, 30, tzinfo=UTC)

    assert period_for_timestamp(sunday_late_in_ist).ends_on.isoformat() == "2026-09-20"
    assert period_for_timestamp(monday_in_ist).starts_on.isoformat() == "2026-09-21"


def test_naive_timestamp_is_rejected() -> None:
    with pytest.raises(ValueError, match="timezone"):
        period_for_timestamp(datetime(2026, 9, 14, 12))