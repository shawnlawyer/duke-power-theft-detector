"""Customer-facing date labels; never used for storage or URL values."""
import re

_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December")


def ordinal(day: int) -> str:
    """1st, 2nd, 3rd, 4th ... 11th, 12th, 13th ... 21st, 22nd, 23rd."""
    if 10 <= day % 100 <= 20:
        return f"{day}th"
    return f"{day}{ {1: 'st', 2: 'nd', 3: 'rd'}.get(day % 10, 'th') }"


def long_date(value) -> str:
    """A date as people say it: October 5th, 2026. Anything that is not a date is returned as it came."""
    text = "" if value is None else str(value)
    match = re.match(r"^(\d{4})-(\d{2})-(\d{2})", text)
    if not match:
        return text
    year, month, day = (int(part) for part in match.groups())
    if not 1 <= month <= 12 or not 1 <= day <= 31:
        return text
    return f"{_MONTHS[month - 1]} {ordinal(day)}, {year}"


def clock_time(hour: int, minute: int) -> str:
    return f"{(hour % 12) or 12}:{minute:02d} {'a.m.' if hour < 12 else 'p.m.'}"


def long_datetime(value) -> str:
    """October 5th, 2026 at 5:48 p.m. A value with no time of day comes back as the date alone."""
    text = "" if value is None else str(value)
    match = re.match(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}):(\d{2})", text)
    if not match:
        return long_date(text)
    return f"{long_date(match.group(1))} at {clock_time(int(match.group(2)), int(match.group(3)))}"

