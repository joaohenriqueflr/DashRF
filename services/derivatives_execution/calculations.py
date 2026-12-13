"""Decimal rules for option execution. Quantities are base options or shares."""

import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext

from services.derivatives_solves import SOLVE_FIELDS, active_solve_legs, linked_final_fields

ZERO = Decimal(0)


def decimal_value(value, label="Value", *, minimum=None, whole=False):
    if value is None or isinstance(value, bool):
        raise ValueError(f"{label}: enter a number.")
    text = str(value).strip()
    if re.fullmatch(r"[+-]?\d{1,3}(?:[ \u00a0\u202f]\d{3})+(?:[,.]\d+)?", text):
        text = re.sub(r"[ \u00a0\u202f]", "", text)
    if whole and re.fullmatch(r"[+-]?\d{1,3}[,.]\d{3}", text):
        raise ValueError(f"{label}: use digits without separators or use spaces to separate thousands.")
    if "," in text and "." in text:
        if text.rfind(",") > text.rfind("."):
            pattern, thousands, decimal = r"[+-]?\d{1,3}(?:\.\d{3})+,\d+", ".", ","
        else:
            pattern, thousands, decimal = r"[+-]?\d{1,3}(?:,\d{3})+\.\d+", ",", "."
        if not re.fullmatch(pattern, text):
            raise ValueError(f"{label}: invalid number separators.")
        text = text.replace(thousands, "").replace(decimal, ".")
    elif "," in text:
        text = text.replace(",", ".")
    if not re.fullmatch(r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d{1,3})?", text):
        raise ValueError(f"{label}: enter a valid number.")
    try:
        number = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"{label}: enter a valid number.") from exc
    if not number.is_finite() or not Decimal("-1e18") <= number <= Decimal("1e18"):
        raise ValueError(f"{label}: number outside the supported range.")
    if (minimum is not None and number < minimum) or (whole and number != number.to_integral_value()):
        raise ValueError(f"{label}: value outside the allowed format or range.")
    return number


def rounded(value, digits=4):
    with localcontext() as ctx:
        ctx.prec = 50
        return value.quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP)


def stored(value):
    return format(value, "f")


def to_signed_premium(value, side):
    magnitude = decimal_value(value, "Premium", minimum=ZERO)
    if magnitude == 0:
        return ZERO
    if side not in ("Ask", "Bid"):
        raise ValueError("Select Bid or Ask for the premium.")
    return magnitude if side == "Ask" else -magnitude


def from_signed_premium(value):
    value = rounded(value)
    return stored(abs(value)), "Ask" if value > 0 else "Bid" if value < 0 else None


def calculate_requested_delta(size, delta_pct):
    return rounded(decimal_value(size) * abs(decimal_value(delta_pct)) / 100, 0)


def calculate_executed_size(size, requested, executed, delta_pct):
    if executed in (None, "") or size in (None, ""):
        return None
    size = decimal_value(size)
    executed = decimal_value(executed)
    ratio = abs(decimal_value(delta_pct)) / 100
    if not ratio or executed >= decimal_value(requested):
        return stored(size)
    return stored(rounded(min(size, executed / ratio), 0))


def nominal(value, unit, reference):
    value = decimal_value(value)
    if unit == "Nominal":
        return value
    if unit == "Percentage":
        return value / 100 * decimal_value(reference)
    raise ValueError("Confirm the unit for this term.")


def adjust_premium(value, side, unit, delta, average, reference):
    base = nominal(value, unit, reference)
    adjustment = decimal_value(delta) / 100 * (decimal_value(average) - decimal_value(reference))
    premium, final_side = from_signed_premium(to_signed_premium(stored(base), side) + adjustment)
    return premium, final_side, stored(rounded(adjustment))


def calculate_gross_revenue(mm_value, mm_side, cross_value, cross_side, size):
    per_option = to_signed_premium(cross_value, cross_side) - to_signed_premium(mm_value, mm_side)
    return stored(rounded(per_option)), stored(rounded(per_option * decimal_value(size), 2))


def leg_fields(leg):
    yield "strike"
    if leg["barrier"] != "None":
        yield "level"
        if leg.get("rebate") is not None or leg.get("solve") == "Rebate":
            yield "rebate"


def pending_leg_terms(strategy):
    return {f"leg_{index}_{field}": f"Leg {index + 1} · {leg['direction']} {leg['option']} · {field.title()}"
            for index, leg in enumerate(strategy["legs"]) for field in leg_fields(leg)
            if field != SOLVE_FIELDS.get(leg["solve"])}


def pricing_basis(quote, field, default="Linked"):
    basis = quote.get(field, default)
    source_terms = (quote.get("source") or {}).get("terms")
    if basis == "Pending" and isinstance(source_terms, dict) and not source_terms.get(field):
        # Older executions saved Pending even when UGM left the pricing basis at Default.
        return default
    return basis


def final_suggestions(strategy, quote, average):
    """Use the individual delta price and preserve unresolved terms for UGM."""
    suggestions = {}
    active = active_solve_legs(strategy)
    linked = linked_final_fields(strategy)
    def term_reference(basis):
        return quote["reference"] if basis == "Fixed" else average if basis == "Linked" else None

    def convert(value, unit, basis):
        reference = term_reference(basis)
        if value is None or unit not in ("Nominal", "Percentage") or unit == "Percentage" and reference is None:
            return None
        return stored(rounded(nominal(value, unit, reference)))

    basis = pricing_basis(quote, "percentage_basis")
    pending = set(quote.get("pending_terms", ()))
    if pending.intersection(linked):
        pending.update(linked)
    solved_value = None
    if active:
        treatment = pricing_basis(quote, "solve_treatment", "Fixed" if quote["unit"] == "Nominal" else "Linked")
        if treatment in ("Fixed", "Linked"):
            solved_value = convert(quote["value"], quote["unit"], treatment)
    for index, leg in enumerate(strategy["legs"]):
        for field in leg_fields(leg):
            key = f"leg_{index}_{field}"
            if key in pending:
                suggestions[key] = None
            elif active and key in linked:
                suggestions[key] = solved_value
            else:
                suggestions[key] = convert(leg.get(field), strategy["unit"], basis)

    if active:
        target = convert(strategy.get("premium"), strategy["unit"],
                         pricing_basis(quote, "target_premium_basis", "Linked" if quote.get("source") else basis))
        if strategy.get("zero"):
            premium, side = "0.0000", None
        elif target is not None and strategy.get("side") in ("Bid", "Ask"):
            premium, side = from_signed_premium(to_signed_premium(target, strategy["side"]))
        else:
            premium, side = None, None
        adjustment = None
    elif quote["reference"] is not None:
        premium, side, adjustment = adjust_premium(quote["value"], quote["side"], quote["unit"],
                                                   quote["delta_pct"], average, quote["reference"])
    elif quote["unit"] == "Nominal" and decimal_value(quote["delta_pct"]) == ZERO:
        premium, side = from_signed_premium(to_signed_premium(quote["value"], quote["side"]))
        adjustment = "0.0000"
    else:
        premium, side, adjustment = None, None, None
    return {**suggestions, "adjustment": adjustment, "mm_premium": premium, "mm_side": side}
