"""Draft defaults and shared display calculations for derivatives RFQs."""
from datetime import date, datetime, time
from math import isfinite
import re
from uuid import uuid4

from services.derivatives_solves import active_solve_legs

from services.rfq_metrics import LOCAL_TZ

RFQ_PRIORITIES = ("Normal", "High", "Urgent")


def derivative_deadline(value, creation_date):
    if not value:
        return None
    # Mantine's paste handler can return a time with zero seconds.
    if not isinstance(value, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d(?::00)?", value):
        raise ValueError("Enter the quote deadline in 24-hour HH:MM format.")
    return datetime.combine(creation_date, time.fromisoformat(value), LOCAL_TZ).isoformat(timespec="minutes")


def common_maturity(legs):
    dates = {item.get("maturity") for item in legs}
    if len(dates) != 1:
        return None
    value = dates.pop()
    try:
        return value if date.fromisoformat(value).isoformat() == value else None
    except (TypeError, ValueError):
        return None


def rfq_local_date(created):
    try:
        timestamp = datetime.fromisoformat(created)
    except (TypeError, ValueError):
        return None
    return (timestamp.astimezone(LOCAL_TZ) if timestamp.tzinfo else timestamp).date()


def archive_derivative_rfqs(conn, now):
    today = now.date()
    active = conn.execute("""
        SELECT RFQ_ID, DT_INPUT FROM RFQ WHERE CLASS = 'Derivatives' AND FL_ACTIVE = 1
    """)
    expired = []
    for identifier, created in active:
        day = rfq_local_date(created)
        if day is None or day < today:
            expired.append((now.isoformat(timespec="seconds"), identifier, created))
    if expired:
        conn.executemany("""
            UPDATE RFQ SET FL_ACTIVE = 0, DT_CLOSED = COALESCE(DT_CLOSED, ?)
            WHERE RFQ_ID = ? AND DT_INPUT IS ? AND FL_ACTIVE = 1
        """, expired)


def derivative_rfq_label(rfq_id, root_id=None, version=None, *, padded=False):
    number = root_id if root_id is not None else rfq_id
    base = f"{number:04d}" if padded else str(number)
    return f"{base}-v{version}" if root_id is not None and version is not None else base


def barrier_direction(unit, reference, level):
    """Derive direction from the quote unit's reference; equality has no direction."""
    base = 100 if unit == "Percentage" else reference if unit == "Nominal" else None
    valid = lambda x: isinstance(x, (int, float)) and not isinstance(x, bool) and isfinite(x)
    if not valid(level) or not valid(base) or base <= 0 or level <= 0 or level == base:
        return ""
    return "Up" if level > base else "Down"


def leg(option="Call", direction="Buy", strike=None, **values):
    return {"id": uuid4().hex, "option": option, "direction": direction, "strike": strike,
            "maturity": "2027-02-19", "ratio": 100, "barrier": "None", "barrier_direction": "", "level": None,
            "exercise_style": "European", "observation": "Continuous", "rebate": None, "solve": "None", "solve_group": 1 if values.get("solve", "None") != "None" else None, **values}


def blank():
    return dict(id=uuid4().hex, requester="", underlying="", strategy="Custom Structure", reference=None,
                size=None, size_unit="Shares", borrow="N/A", rate=0.10, unit="Percentage",
                text="", legs=[leg()], premium=None, zero=False, side="", quotes={},
                time="—", closed=False, underlying_enabled=False, underlying_position="",
                priority="Normal", quote_deadline="", general_maturity=None)


def solved(data):
    active = active_solve_legs(data)
    return active[0][1] if active else None
