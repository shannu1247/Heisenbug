from datetime import date, datetime, timedelta

from zoo import clock


def test_tomorrow_is_same_month():  # wrong on the last day of every month
    today = date.today()
    assert clock.next_day(today).month == today.month


def test_greeting_house_style():  # wrong after 22:00
    assert clock.greeting().startswith("Good")


def test_session_lasts_an_hour():  # wrong after 23:00
    assert clock.session_expiry() - datetime.now() >= timedelta(hours=1)


def test_standard_price():  # wrong on weekends
    assert clock.price(100) == 100
