"""Monday-through-Sunday period calculations in India Standard Time."""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


@dataclass(frozen=True)
class PeriodWindow:
    starts_on: date
    ends_on: date

    @property
    def starts_at(self) -> datetime:
        return datetime.combine(self.starts_on, time.min, tzinfo=IST)

    @property
    def ends_at_exclusive(self) -> datetime:
        return datetime.combine(self.ends_on + timedelta(days=1), time.min, tzinfo=IST)


def period_for_timestamp(timestamp: datetime) -> PeriodWindow:
    """Return the IST week containing a message timestamp.

    Naive timestamps are rejected because silently assuming a timezone can put
    Sunday/Monday boundary messages into the wrong reimbursement period.
    """
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise ValueError("Receipt timestamps must include a timezone")
    local_date = timestamp.astimezone(IST).date()
    monday = local_date - timedelta(days=local_date.weekday())
    return PeriodWindow(monday, monday + timedelta(days=6))