"""Draft defaults and shared display calculations for derivatives RFQs."""
from math import isfinite
from uuid import uuid4

from services.derivatives_solves import active_solve_legs

from services.rfq_metrics import LOCAL_TZ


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
                time="—", closed=False, underlying_enabled=False, underlying_position="")


def solved(data):
    active = active_solve_legs(data)
    return active[0][1] if active else None
