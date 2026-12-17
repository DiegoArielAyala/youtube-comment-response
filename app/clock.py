from datetime import UTC, datetime


def utcnow() -> datetime:
    """Return the current UTC time as a naive datetime.

    SQLite does not preserve timezone offsets, so the whole application stores
    naive UTC datetimes. Keeping the clock in one place also makes time-based
    behavior testable.
    """
    return datetime.now(UTC).replace(tzinfo=None)
