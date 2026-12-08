"""Illustrative expiry P/L and explicit terminal-price barrier scenarios, separate from RFQ terms and MM quotations.

Intrinsic-payoff conventions: https://www.optionseducation.org/strategies/all-strategies/long-call
No pricing, probability, carry or Greeks are calculated. Barrier steps use terminal
price only; Continuous/Discrete observation ignores earlier touches in this scenario.
Rebates are assumed paid at expiry when inactive. Barrier conventions:
https://idd.ice.com/CM/CMHelp/Content/FM/Barrier_Options.htm
"""
import math

from services.derivatives_rfq_state import barrier_direction
from services.derivatives_solves import SOLVE_FIELDS, active_solve_legs


POSITION_LABELS = {
    "BUY": "Client Buys Underlying",
    "SELL": "Client Sells Underlying",
    "OWN": "Client Currently Owns Underlying",
}


def finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def payoff_fill_zones(points, line_color):
    """Color each vertical price band using the sign of the primary payoff."""
    tolerance = max(abs(points[-1][0]), max(abs(y) for _, y in points)) * 1e-12
    fills = {0: "transparent"}
    for sign, rgb in ((-1, "220, 38, 38"), (1, "37, 99, 235")):
        fills[sign] = {"linearGradient": {"x1": 0, "y1": 0, "x2": 0, "y2": 1},
                       "stops": [[0, f"rgba({rgb}, 0.24)"], [1, f"rgba({rgb}, 0)"]]}

    zones = []
    current_sign = None

    def start_zone(price, sign):
        nonlocal current_sign
        if sign != current_sign:
            if zones:
                zones[-1]["value"] = price
            zones.append({"color": "#dc2626" if sign < 0 else line_color, "fillColor": fills[sign]})
            current_sign = sign

    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        if x0 == x1:
            continue  # Use the one-sided payoffs to color either side of a barrier jump.
        sign0 = (y0 > tolerance) - (y0 < -tolerance)
        sign1 = (y1 > tolerance) - (y1 < -tolerance)
        start_zone(x0, sign0 or sign1)
        if sign0 * sign1 < 0:
            break_even = x0 + (x1 - x0) * (y0 / (y0 - y1))
            start_zone(break_even, sign1)
    return zones


def payoff_chart_options(data, premium_assumption=0, solved_value=None):
    """P/L per underlying unit; ratio 100 means one option per underlying unit."""
    options = {
        "chart": {"type": "line", "height": 275, "animation": False, "backgroundColor": "transparent",
                  "ignoreHiddenSeries": True,
                  "spacing": [2, 6, 2, 6],
                  "style": {"fontSize": "12px"}},
        "palette": {"colorScheme": "light"},
        "title": {"text": None},
        "credits": {"enabled": False},
        "legend": {"align": "left", "verticalAlign": "top", "layout": "horizontal", "floating": True,
                   "x": 48, "y": 5, "padding": 4, "itemDistance": 10, "itemStyle": {"fontSize": "11px"}},
        "xAxis": {"title": {"text": "Underlying price at expiry", "margin": 4},
                  "labels": {"style": {"fontSize": "11px"}}, "plotLines": []},
        "yAxis": {"title": {"text": "P/L per unit (nominal)"}, "labels": {"style": {"fontSize": "11px"}},
                  "startOnTick": False, "endOnTick": False, "minPadding": 0.08, "maxPadding": 0.08,
                  "plotLines": [{"value": 0, "width": 2, "color": "#64748b", "zIndex": 3}]},
        "tooltip": {"enabled": False},
        "custom": {"hoverStep": 0.05},
        "plotOptions": {"series": {"animation": False, "marker": {"enabled": False}, "threshold": None}},
        "series": [],
    }
    reference = data.get("reference")
    underlying_enabled = data.get("underlying_enabled", True)
    position = data.get("underlying_position")
    legs = data.get("legs", [])

    def unavailable(message):
        options["xAxis"]["visible"] = False
        options["yAxis"]["visible"] = False
        options["subtitle"] = {"text": message, "verticalAlign": "middle", "style": {"color": "#64748b"}}
        return options

    if not finite(reference) or reference <= 0:
        return unavailable("Enter a positive reference price to preview expiry P/L.")
    if underlying_enabled and position not in POSITION_LABELS:
        return unavailable("Select the client's underlying position to preview expiry P/L.")
    if not legs:
        return unavailable("Add at least one option leg.")
    if len({leg.get("maturity") for leg in legs}) != 1 or not legs[0].get("maturity"):
        return unavailable("A single expiry is required for this expiry P/L preview.<br>Different expiries require interim option valuations.")
    active = active_solve_legs(data)
    unit = data.get("unit")
    if unit not in ("Nominal", "Percentage"):
        return unavailable("Select a global quote unit.")
    scale = reference / 100 if unit == "Percentage" else 1
    prepared=[]
    for leg in legs:
        solved_field = SOLVE_FIELDS.get(leg.get("solve"))
        strike = solved_value if solved_field == "strike" else leg.get("strike")
        if not finite(strike) or strike < 0:
            return unavailable("Fill all strikes, including the chart-only SOLVE scenario.<br>The RFQ's solved field remains unchanged.")
        ratio = leg.get("ratio")
        if not finite(ratio) or ratio <= 0 or leg.get("direction") not in ("Buy","Sell") or leg.get("option") not in ("Call","Put"):
            return unavailable("Complete each option's direction, type and positive size ratio.")
        barrier=leg.get("barrier","None")
        level=solved_value if solved_field=="level" else leg.get("level")
        rebate=solved_value if solved_field=="rebate" else leg.get("rebate")
        if rebate is None and solved_field!="rebate":
            rebate=0
        direction=barrier_direction(unit, reference, level)
        if barrier!="None":
            if not finite(level) or level<=0 or not finite(rebate) or rebate<0:
                return unavailable("Fill barrier levels and the chart-only SOLVE scenario.<br>Optional blank rebates are treated as zero.")
            if direction not in ("Up","Down"):
                return unavailable("Set each barrier above or below its reference.<br>Direction is derived automatically; a barrier at the reference has no direction.")
        prepared.append(dict(strike=strike*scale,ratio=ratio/100,sign=1 if leg["direction"]=="Buy" else -1,
                             option=leg["option"],barrier=barrier,level=level*scale if barrier!="None" else None,
                             barrier_direction=direction,rebate=rebate*scale if barrier!="None" else 0))
    if active and data.get("zero"):
        premium = 0
    elif active and finite(data.get("premium")):
        premium = data["premium"] * scale * (-1 if data.get("side") == "Bid" else 1)
    else:
        premium = premium_assumption
    if not finite(premium):
        return unavailable("Enter the chart's net premium assumption (nominal per unit).")
    barriers=sorted({p["level"] for p in prepared if p["barrier"]!="None"})
    features = [*barriers, *(option["strike"] for option in prepared)]
    first, last = min(features), max(features)
    if first == last:
        # With one distinct level, use its distance from spot or retain a small at-the-money window.
        first, last = min(first, reference), max(last, reference)
    width = 1.5 * (last - first) or 0.10 * reference
    midpoint = first + (last - first) / 2
    low = max(0, midpoint - width / 2)
    high = max(low + width, reference)
    low = min(low, reference)
    options["xAxis"].update(min=low, max=high, startOnTick=False, endOnTick=False)
    label_on_left = reference > (low + high) / 2
    options["xAxis"]["plotLines"].append({
        "value": reference, "width": 1, "dashStyle": "Dot", "color": "#94a3b8",
        "label": {"text": f"Ref. {reference:,}", "rotation": 0,
                  "align": "right" if label_on_left else "left", "x": -4 if label_on_left else 4},
    })
    knots = sorted({low, high, reference, *features, *(low + (high - low) * i / 160 for i in range(1, 160))})
    # Repeat the x coordinate at each discontinuity to draw a vertical jump,
    # not a sloping interpolation that would invent intermediate barrier payoffs.
    samples=[]
    for price in knots:
        probes=[math.nextafter(price,-math.inf),price,math.nextafter(price,math.inf)] if price in barriers else [price]
        samples.extend((price,probe) for probe in probes)
    xs=[price for price,_ in samples]
    sign=-1 if position=="SELL" else 1
    stock=[sign*(price-reference) for price in xs]
    def option_payoff(price,probe,p):
        intrinsic=max(price-p["strike"] if p["option"]=="Call" else p["strike"]-price,0)
        if p["barrier"]!="None":
            hit=probe>=p["level"] if p["barrier_direction"]=="Up" else probe<=p["level"]
            active=hit if p["barrier"]=="KI" else not hit
            if not active:
                intrinsic=p["rebate"]
        return p["sign"]*p["ratio"]*intrinsic
    option_values = [sum(option_payoff(price,probe,p) for p in prepared)-premium for price,probe in samples]
    traces = [("Options P/L", option_values, "#2563eb", None)]
    if underlying_enabled:
        total = [a+b for a,b in zip(stock,option_values)]
        traces = [("Combined P/L", total, "#2563eb", None),
                  ("Options only", option_values, "#718299", "Dot"),
                  ("Underlying", stock, "#6b9b80", "Dash")]
    primary_values = traces[0][1]
    min_pl, max_pl = min(primary_values), max(primary_values)
    if math.isclose(min_pl, max_pl, rel_tol=1e-12, abs_tol=reference * 1e-12):
        # Give flat payoffs a narrow, nonzero frame that scales with the instrument.
        options["yAxis"]["minRange"] = 0.002 * max(reference, abs(min_pl))
    for index, (name, values, color, dash) in enumerate(traces):
        series = {
            "name": name, "data": [[x, y] for x, y in zip(xs, values)],
            "color": color, "lineWidth": 2 if dash is None else 1, "dashStyle": dash or "Solid",
            "visible": True,
        }
        if index == 0:
            series.update(type="area", threshold=None, zoneAxis="x", zones=payoff_fill_zones(series["data"], color))
        options["series"].append(series)
    for level in barriers:
        options["xAxis"]["plotLines"].append({"value": level, "width": 1, "dashStyle": "Dot", "color": "#aa91c3"})
    return options
