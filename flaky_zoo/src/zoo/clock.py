"""Code that depends on the current time."""
from datetime import datetime, time, timedelta


def greeting() -> str:
    h = datetime.now().hour
    if h < 12:
        return "Good morning"
    if h < 18:
        return "Good afternoon"
    if h < 22:
        return "Good evening"
    return "Hello"  # bug: late-night greeting forgot the house style


def session_expiry() -> datetime:
    """Sessions end at midnight (bug: very short sessions late at night)."""
    return datetime.combine(datetime.now().date(), time(23, 59, 59))


def price(base: float) -> float:
    weekend = datetime.now().weekday() >= 5
    return round(base * 1.2, 2) if weekend else base


def is_weekend(day: datetime) -> bool:
    return day.weekday() >= 5


def next_day(d):
    return d + timedelta(days=1)
