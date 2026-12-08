"""Economic solve groups shared by RFQ validation, display and execution."""

from copy import deepcopy
from decimal import Decimal, InvalidOperation

SOLVE_FIELDS = {"Strike": "strike", "Barrier Level": "level", "Rebate": "rebate"}
UNIT_TYPES = ("Percentage", "Nominal")


def active_solve_legs(strategy):
    return [(index, leg) for index, leg in enumerate(strategy["legs"]) if leg.get("solve", "None") != "None"]


def normalize_legacy_solves(strategy):
    if not isinstance(strategy.get("legs"), list) or any(not isinstance(leg, dict) for leg in strategy["legs"]):
        raise ValueError("Invalid option legs in historical RFQ.")
    active = active_solve_legs(strategy)
    if len(active) > 1 and any("solve_group" not in leg for _, leg in active):
        raise ValueError("Historical RFQ has multiple unlinked solves and requires review.")
    return {**strategy, "legs": [
        {"solve_group": 1 if leg.get("solve", "None") != "None" else None, **leg} for leg in strategy["legs"]
    ]}


def solve_choices(leg):
    return ["Strike", *(("Barrier Level", "Rebate") if leg.get("barrier") in ("KI", "KO") else ())]


def validate_solve_groups(strategy):
    active = active_solve_legs(strategy)
    for leg in strategy["legs"]:
        solve, group = leg["solve"], leg["solve_group"]
        if solve == "None":
            if group is not None:
                raise ValueError("A leg without a solve must have no solve group.")
            continue
        if type(group) is not int or group != 1:
            raise ValueError("Every solved leg must belong to solve group 1.")
        if solve not in solve_choices(leg):
            raise ValueError("A barrier or rebate solve requires KI or KO.")
        if leg[SOLVE_FIELDS[solve]] is not None:
            raise ValueError(f"The original {solve.lower()} must be blank on every solved leg.")
    if len({leg["solve"] for _, leg in active}) > 1:
        raise ValueError("All linked legs must solve the same characteristic. Independent solves are not supported.")
    if len(active) > 1 and strategy["unit"] not in UNIT_TYPES:
        raise ValueError("Choose a global quote unit for the shared solve.")
    return {1: active} if active else {}


def apply_solved_value(strategy, solve_group, value):
    members = validate_solve_groups(strategy).get(solve_group)
    if not members:
        raise ValueError("Solve group not found.")
    field = SOLVE_FIELDS[members[0][1]["solve"]]
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("Invalid resolved value.") from exc
    if not number.is_finite() or number < 0 or (field != "rebate" and number == 0):
        raise ValueError(f"Invalid resolved {members[0][1]['solve'].lower()}.")
    result = deepcopy(strategy)
    for index, _ in members:
        result["legs"][index][field] = number
    return result


def is_simple_forward(strategy, classification=None):
    classification = classification or strategy.get("classification") or {}
    exotic = {"Knock-In", "Knock-Out", "With Rebate"}
    return (classification.get("family") == "Synthetic Forward"
            and not exotic.intersection(classification.get("subtypes", []))
            and all(leg["barrier"] == "None" for leg in strategy["legs"]))


def validate_forward(strategy, classification):
    if not is_simple_forward(strategy, classification):
        return
    legs = strategy["legs"]
    valid_pair = (len(legs) == 2 and {leg["option"] for leg in legs} == {"Call", "Put"}
                  and {leg["direction"] for leg in legs} == {"Buy", "Sell"}
                  and all(legs[0][key] == legs[1][key] and legs[0][key] is not None
                          for key in ("ratio", "maturity", "exercise_style")))
    if not valid_pair:
        raise ValueError("A simple synthetic forward requires opposite Call and Put legs with the same ratio, maturity and exercise style.")
    a, b = legs
    if a["solve"] == b["solve"] == "Strike" and a["solve_group"] == b["solve_group"] == 1:
        return
    if a["strike"] is None or a["strike"] != b["strike"]:
        raise ValueError("A simple synthetic forward requires identical strikes or an explicitly shared strike solve.")


def linked_final_fields(strategy):
    """Return the ordered representative and dependents, including fixed forward strikes."""
    active = active_solve_legs(strategy)
    if not active and is_simple_forward(strategy) and len(strategy["legs"]) == 2:
        return ("leg_0_strike", "leg_1_strike")
    return tuple(f"leg_{index}_{SOLVE_FIELDS[leg['solve']]}" for index, leg in active)
