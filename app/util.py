from datetime import UTC, datetime


def now_utc() -> datetime:
    """Timezone-aware current UTC time (replaces the deprecated datetime.utcnow)."""
    return datetime.now(UTC)
