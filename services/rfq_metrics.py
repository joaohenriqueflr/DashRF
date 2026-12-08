"""Summary calculations for the RFQ page."""

from datetime import datetime
from zoneinfo import ZoneInfo


LOCAL_TZ = ZoneInfo("America/Sao_Paulo")


def _timestamp(value):
    if not isinstance(value, str) or len(value.strip()) <= 10:
        return None
    try:
        stamp = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    # Legacy bond RFQs store São Paulo wall time without an offset.
    return stamp if stamp.tzinfo is not None else stamp.replace(tzinfo=LOCAL_TZ)


def overview_metrics(records, now=None):
    """Count open and unquoted RFQs and summarize today's first quotes."""
    today = (now or datetime.now(LOCAL_TZ)).astimezone(LOCAL_TZ).date()
    active = daily = pending = 0
    elapsed = []
    for row in records:
        quotes = [quote for quote in row["quotes"].values() if quote and quote.get("value") is not None]
        if not row["closed"]:
            active += 1
            pending += not quotes

        created = _timestamp(row.get("created_at"))
        if created is None or created.astimezone(LOCAL_TZ).date() != today:
            continue
        daily += 1

        # RFQ replies can be stored at minute precision.
        first_minute = created.replace(second=0, microsecond=0)
        responses = [_timestamp(quote.get("received_at")) for quote in quotes]
        first = min((stamp for stamp in responses if stamp is not None and stamp >= first_minute), default=None)
        if first is not None:
            elapsed.append(max(0, (first - created).total_seconds()))

    return {
        "active": active,
        "daily": daily,
        "pending": pending,
        "avg_quote_seconds": sum(elapsed) / len(elapsed) if elapsed else None,
    }
