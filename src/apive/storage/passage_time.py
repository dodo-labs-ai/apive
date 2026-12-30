"""The original document instant used for passage ties and duplicate selection."""

from datetime import datetime, timedelta, timezone

_START = datetime.min.replace(tzinfo=timezone.utc)
_MICROSECOND = timedelta(microseconds=1)


def passage_time_key(value: str | None) -> int:
    """Larger is newer. Zero sorts unknown times behind every known instant.

    An integer retains the provider's microseconds in Python and SQLite.
    A timestamp without a zone is UTC.
    """
    if not value:
        return 0
    try:
        instant = datetime.fromisoformat(value)
        if instant.tzinfo is None:
            instant = instant.replace(tzinfo=timezone.utc)
        return 1 + (instant.astimezone(timezone.utc) - _START) // _MICROSECOND
    except (ValueError, OverflowError):
        return 0
