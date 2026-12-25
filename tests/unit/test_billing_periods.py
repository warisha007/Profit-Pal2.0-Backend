from datetime import date

from app.modules.platform.billing import add_period
from app.modules.platform.models import BillingInterval

M, Y = BillingInterval.MONTHLY, BillingInterval.YEARLY


def test_periods_keep_the_day_or_use_the_months_last_day() -> None:
    assert add_period(date(2026, 1, 15), M) == date(2026, 2, 15)
    assert add_period(date(2026, 1, 31), M) == date(2026, 2, 28)
    assert add_period(date(2028, 1, 31), M) == date(2028, 2, 29)
    assert add_period(date(2026, 12, 31), M) == date(2027, 1, 31)
    assert add_period(date(2028, 2, 29), Y) == date(2029, 2, 28)
