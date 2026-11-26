from datetime import date, datetime, timezone

from zoo import fmt


def test_local_date_matches_utc_date():  # wrong when local time and UTC are on different days
    assert date.today() == datetime.now(timezone.utc).date()


def test_format_epoch_zero():  # assumes the machine runs in UTC
    assert fmt.format_epoch(0) == "1970-01-01 00:00"


def test_new_year_day_label():  # 2026-01-01T00:00Z, assumes UTC
    assert fmt.day_label(1767225600) == "2026-01-01"
