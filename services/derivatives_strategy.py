"""Shared JSON contract for derivatives extraction and RFQ storage."""

from contextlib import closing
from datetime import date
from math import isfinite
import re
import sqlite3

from services.derivatives_rfq_state import blank, common_maturity, leg
from services.derivatives_solves import normalize_legacy_solves, validate_forward, validate_solve_groups

MAX_TEXT_LENGTH = 500
OBSERVATION_TYPES = ("Discrete", "Continuous", "European")
_LEGACY_DISCRETE_LABEL = re.compile(r"\bdiscrete(?:\s*[-–—−]\s*|\s+)close\b", re.IGNORECASE)


def choice(*values, nullable=False):
    return {"type": ["string", "null"] if nullable else "string",
            "enum": [*values, None] if nullable else list(values)}


def object_schema(properties):
    return {"type": "object", "properties": properties,
            "required": list(properties), "additionalProperties": False}


NUMBER = {"type": ["number", "null"]}
TEXT = {"type": ["string", "null"]}
LEG_FIELDS = {
    "direction": choice("Buy", "Sell"),
    "option": choice("Call", "Put"),
    "exercise_style": choice("American", "European", nullable=True),
    "strike": NUMBER,
    "ratio": NUMBER,
    "maturity": TEXT,
    "barrier": choice("None", "KI", "KO"),
    "level": NUMBER,
    "observation": choice(*OBSERVATION_TYPES, nullable=True),
    "rebate": NUMBER,
    "solve": choice("None", "Strike", "Barrier Level", "Rebate"),
    "solve_group": {"type": ["integer", "null"], "enum": [1, None]},
}
STRATEGY_FIELDS = {
    "result": choice("success", "partial", "failed"),
    "underlying": TEXT,
    "strategy": TEXT,
    "reference": NUMBER,
    "size": NUMBER,
    "size_unit": choice("Shares", "Financial", nullable=True),
    "unit": choice("Percentage", "Nominal", nullable=True),
    "underlying_enabled": {"type": "boolean"},
    "underlying_position": choice("BUY", "SELL", "OWN", nullable=True),
    "borrow": choice("N/A", "Market", "Subsidized", nullable=True),
    "rate": NUMBER,
    "premium": NUMBER,
    "zero": {"type": "boolean"},
    "side": choice("Bid", "Ask", nullable=True),
    "concerns": {"type": "array", "items": {"type": "string"}},
    "legs": {"type": "array", "items": object_schema(LEG_FIELDS)},
}
ECONOMIC_FIELDS = {key: value for key, value in STRATEGY_FIELDS.items() if key not in ("result", "concerns")}
ECONOMIC_SCHEMA = object_schema({**ECONOMIC_FIELDS, "premium": {**NUMBER, "minimum": 0}})
CONCERNS_FIELD = STRATEGY_FIELDS["concerns"]
ENVELOPE_FIELDS = {"result": {"anyOf": [ECONOMIC_SCHEMA, {"type": "null"}]}, "concerns": CONCERNS_FIELD}
STRATEGY_SCHEMA = object_schema(ENVELOPE_FIELDS)


def choices_array(*values):
    return {"type": "array", "items": choice(*values)}


OBJECTIVES = (
    "Upside Participation", "Downside Participation", "Downside Protection", "Upside Protection",
    "Income Generation", "Premium Financing", "Volatility Exposure", "Range Monetization", "Synthetic Exposure",
    "Leveraged Participation", "Exposure Reduction", "Exposure Enhancement",
)
CLASSIFICATION_FIELDS = {
    "family": choice("Call", "Put", "Call Spread", "Put Spread", "Synthetic Forward", "Risk Reversal", "Seagull",
                     "Collar", "Fence", "Protective Put", "Protective Call", "Covered Call", "Covered Put",
                     "Cash-Secured Put", "Straddle", "Strangle", "Butterfly", "Condor", "Iron Butterfly", "Iron Condor",
                     "Calendar Spread", "Diagonal Spread", "Ratio Spread", "Backspread", "Custom Structure"),
    "subtypes": choices_array("Vanilla", "Knock-In", "Knock-Out", "Ratio", "Multi-Maturity", "With Rebate"),
    "market_bias": choice("Bullish", "Bearish", "Mixed"),
    "primary_objective": choice(*OBJECTIVES),
    "objectives": choices_array(*OBJECTIVES),
    "volatility_orientation": choice("Long Volatility", "Short Volatility", "Mixed", "Neutral", "Undetermined"),
    "upside_profile": choices_array("Uncapped Participation", "Capped Participation", "Leveraged Participation",
                                    "Conditional Participation", "No Participation", "Adverse Upside Exposure",
                                    "Upside Protection", "Limited Upside Loss", "Mixed", "Undetermined"),
    "downside_profile": choices_array("Full Downside Exposure", "Limited Downside Exposure", "Conditional Downside Exposure",
                                      "Leveraged Downside Exposure", "Downside Protection", "No Downside Exposure",
                                      "Uncapped Downside Participation", "Capped Downside Participation",
                                      "Leveraged Downside Participation", "Conditional Downside Participation", "Mixed", "Undetermined"),
    "complexity": choice("Vanilla Single-Leg", "Vanilla Multi-Leg", "Exotic Single-Leg", "Exotic Multi-Leg"),
    "premium_profile": choice("Zero Cost", "Bid", "Ask", nullable=True),
    "underlying_exposure": choice("Options Only", "Existing Underlying", "Long Underlying", "Short Underlying", "Unspecified Underlying"),
}
CLASSIFICATION_SCHEMA = object_schema(CLASSIFICATION_FIELDS)


def economic_terms(strategy):
    return {key: strategy[key] for key in ECONOMIC_FIELDS}


def validate_classification(classification):
    validate_fields(classification, CLASSIFICATION_FIELDS)
    return classification


def normalize_barrier_description(text):
    return _LEGACY_DISCRETE_LABEL.sub("Discrete", text) if isinstance(text, str) else text


def normalize_saved_strategy(strategy):
    strategy = normalize_legacy_solves(strategy)
    for leg in strategy["legs"]:
        if "observation" in leg:
            leg["observation"] = normalize_barrier_description(leg["observation"])
    return strategy


def unpack_strategy(payload, *, saved=False):
    """Read the extraction or saved envelope, accepting earlier saves as well."""
    if saved and isinstance(payload, dict) and ("legs" in payload or "result" not in payload):
        return validate_strategy(normalize_saved_strategy({"result": "success", "concerns": [], **payload}))
    if not isinstance(payload, dict) or payload.keys() != ENVELOPE_FIELDS.keys():
        raise ValueError("The strategy JSON does not match the required fields.")
    concerns = payload["concerns"]
    if not isinstance(concerns, list) or any(not isinstance(text, str) or not text.strip() for text in concerns):
        raise ValueError("Strategy concerns must be nonempty text.")
    terms = payload["result"]
    if terms is None and not saved:
        return {"result": "failed", "concerns": concerns}
    if not isinstance(terms, dict):
        raise ValueError("Missing RFQ strategy.")
    expected = set(ECONOMIC_FIELDS) | ({"classification"} if saved else set())
    if terms.keys() != expected:
        raise ValueError("The strategy JSON does not match the required fields.")
    strategy = {**economic_terms(terms), "result": "partial" if concerns else "success", "concerns": concerns}
    strategy = validate_strategy(normalize_saved_strategy(strategy) if saved else strategy)
    if strategy["premium"] is not None and strategy["premium"] < 0:
        raise ValueError("Target premium must be a nonnegative magnitude.")
    if saved:
        strategy["classification"] = validate_classification(terms["classification"])
        validate_forward(strategy, strategy["classification"])
    return strategy

def ensure_derivative_rfq_columns(database_path):
    with closing(sqlite3.connect(database_path, timeout=30)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(RFQ)")}
        if columns:
            for column, kind in (("RFQ_JSON", "TEXT"), ("RFQ_STR", "TEXT"),
                                 ("RFQ_ROOT_ID", "INTEGER"), ("RFQ_VERSION", "INTEGER"),
                                 ("RFQ_PRIORITY", "TEXT DEFAULT 'Normal'")):
                if column not in columns:
                    conn.execute(f"ALTER TABLE RFQ ADD COLUMN {column} {kind}")
            conn.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS idx_rfq_version
                ON RFQ (RFQ_ROOT_ID, RFQ_VERSION) WHERE RFQ_ROOT_ID IS NOT NULL
            """)


def validate_fields(data, fields):
    if not isinstance(data, dict) or data.keys() != fields.keys():
        raise ValueError("The strategy JSON does not match the required fields.")
    for key, spec in fields.items():
        value = data[key]
        if "enum" in spec:
            valid = value in spec["enum"]
            if key == "solve_group":
                valid = valid and (value is None or type(value) is int)
        elif spec["type"] == "array":
            valid = isinstance(value, list)
            if valid and "enum" in spec["items"]:
                valid = all(item in spec["items"]["enum"] for item in value)
        elif spec["type"] == "boolean":
            valid = type(value) is bool
        elif spec is NUMBER:
            valid = value is None or (type(value) in (int, float) and abs(value) <= 1e308 and isfinite(value))
        else:
            valid = value is None or isinstance(value, str)
        if not valid:
            raise ValueError(f"Invalid value for {key.replace('_', ' ')}.")


def validate_strategy(data, *, allow_failed=False):
    validate_fields(data, STRATEGY_FIELDS)
    if any(not isinstance(concern, str) or not concern.strip() for concern in data["concerns"]):
        raise ValueError("Strategy concerns must be nonempty text.")
    if data["result"] == "failed":
        if not allow_failed or data["legs"]:
            raise ValueError("A failed extraction must have an empty legs array and cannot be saved as an RFQ.")
        return data
    if not data["legs"]:
        raise ValueError("Describe one strategy with at least one option leg, including Buy or Sell and Call or Put.")
    for item in data["legs"]:
        validate_fields(item, LEG_FIELDS)
        if item["maturity"] is not None:
            try:
                maturity = date.fromisoformat(item["maturity"])
                if maturity.isoformat() != item["maturity"]:
                    raise ValueError
            except ValueError as exc:
                raise ValueError("Use YYYY-MM-DD for option maturities.") from exc
    validate_solve_groups(data)
    return data


def strategy_from_draft(draft):
    """Project the edited controls onto the same shape the model returns."""
    strategy = {key: draft.get(key) for key in STRATEGY_FIELDS if key != "legs"}
    strategy["result"] = draft.get("result", "success")
    strategy["concerns"] = draft.get("concerns", [])
    for key in ("underlying", "strategy", "underlying_position", "side"):
        strategy[key] = strategy[key] or None
    strategy["legs"] = [{key: item.get(key) for key in LEG_FIELDS} for item in draft["legs"]]
    for item in strategy["legs"]:
        item["maturity"] = item["maturity"] or None
        if item["barrier"] == "None":
            item.update(level=None, rebate=None, observation=None)
    return validate_strategy(strategy)


def draft_from_strategy(strategy):
    """Build controls with fresh local IDs and display defaults for unspecified fields."""
    draft = blank()
    raw_legs = strategy["legs"]
    draft.update({key: value for key, value in strategy.items() if key != "legs" and value is not None})
    if strategy["size_unit"] is None:
        draft["size_unit"] = ""
    draft["legs"] = [leg(**{key: value for key, value in item.items() if value is not None or key == "maturity"})
                     for item in raw_legs]
    draft["general_maturity"] = common_maturity(raw_legs)
    if draft["zero"]:
        draft["premium"] = 0
    return draft
