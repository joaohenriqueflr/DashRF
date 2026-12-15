"""One structured price per market maker in the existing RFQ response history."""

from contextlib import closing
from datetime import datetime
import json
import sqlite3

from services.derivatives_rfq_state import LOCAL_TZ, rfq_local_date
from services.derivatives_execution.calculations import ZERO, decimal_value, pending_leg_terms, rounded, stored
from services.derivatives_solves import UNIT_TYPES, active_solve_legs
from services.derivatives_strategy import unpack_strategy

DELTA_UNITS = {"Percentage": "%", "Quantity": "shs / cts", "Financial": "Financial"}
PERCENT_DELTA_LIMIT = 100
TERMS_KEY = "derivative_quote"
RECEIVED_KEY = "received_rfq"
RECEIVED_AT_KEY = "rfq_received_at"
RESPONSE_USER_KEY = "response_entered_by"
BASIS_OPTIONS = (
    ("Fixed", "Fixed at quote"), ("Linked", "Linked to Delta Avg. Price"), ("Pending", "Pending confirmation"),
)
PRICING_BASIS_FIELDS = ("solve_treatment", "percentage_basis", "target_premium_basis")
EXECUTION_TERM_FIELDS = ("reference", "size", *PRICING_BASIS_FIELDS, "pending_terms")


def response_entries(payload):
    try:
        entries = json.loads(payload or "[]")
    except (ValueError, TypeError):
        return []
    if isinstance(entries, dict):
        entries = [entries]
    return [entry for entry in entries if isinstance(entry, dict)] if isinstance(entries, list) else []


def configured_makers(conn):
    return {row[0] for row in conn.execute("""
        SELECT NM_COUNTERPARTY FROM RFQ_COUNTERPARTY
        WHERE TP_TRADE='Derivative' AND FL_ACTIVE=1 AND NM_COUNTERPARTY IS NOT NULL AND NM_COUNTERPARTY<>''
    """)}


def rfq_recipients(entries):
    return {entry["broker name"] for entry in entries
            if isinstance(entry.get("broker name"), str) and entry.get(RECEIVED_KEY) is True}


def set_rfq_recipients(entries, makers, recipients, *, marked_at=None):
    marked_at = marked_at or {}
    recorded = set()
    for entry in entries:
        maker = entry.get("broker name")
        if isinstance(maker, str) and maker in makers:
            entry[RECEIVED_KEY] = maker in recipients
            if maker in marked_at:
                entry[RECEIVED_AT_KEY] = marked_at[maker]
            recorded.add(maker)
    entries.extend({"broker name": maker, RECEIVED_KEY: maker in recipients,
                    **({RECEIVED_AT_KEY: marked_at[maker]} if maker in marked_at else {})}
                   for maker in sorted(makers - recorded))


def migrate_rfq_recipients(conn):
    if "RFQ_ACTIVATED_MAKERS" not in {column[1] for column in conn.execute("PRAGMA table_info(RFQ)")}:
        return
    rows = conn.execute("""
        SELECT RFQ_ID, STR_RESPONSE, RFQ_ACTIVATED_MAKERS FROM RFQ
        WHERE CLASS = 'Derivatives' AND RFQ_ACTIVATED_MAKERS IS NOT NULL
    """).fetchall()
    configured = configured_makers(conn) if rows else set()
    for identifier, payload, legacy in rows:
        entries = response_entries(payload)
        try:
            names = json.loads(legacy)
        except ValueError as exc:
            raise ValueError(f"Invalid legacy market-maker selections on RFQ {identifier}.") from exc
        if not isinstance(names, list) or any(not isinstance(name, str) for name in names):
            raise ValueError(f"Invalid legacy market-maker selections on RFQ {identifier}.")
        makers = set(names)
        recorded = {entry.get("broker name") for entry in entries
                    if isinstance(entry.get("broker name"), str) and isinstance(entry.get(RECEIVED_KEY), bool)}
        missing = (configured | makers) - recorded
        if missing:
            set_rfq_recipients(entries, missing, makers)
            conn.execute("UPDATE RFQ SET STR_RESPONSE=? WHERE RFQ_ID=?",
                         (json.dumps(entries, ensure_ascii=False), identifier))
    conn.execute("ALTER TABLE RFQ DROP COLUMN RFQ_ACTIVATED_MAKERS")


def quote_edit_role(profile):
    return str((profile or {}).get("role", "")).lower() in ("trader", "master")


def normalize_delta_unit(unit):
    if unit in ("Shares", "Contracts"):
        return "Quantity"
    return unit or "Percentage"


def execution_quote_terms(strategy, quote):
    terms = {}
    for key, label in (("reference", "Quote reference"), ("size", "Quoted options")):
        raw = quote.get(key)
        if raw not in (None, ""):
            value = decimal_value(raw, label, whole=key == "size")
            if (value if key == "size" else rounded(value)) <= ZERO:
                raise ValueError(f"{label}: enter a positive value.")
            terms[key] = stored(value)
    for field in PRICING_BASIS_FIELDS:
        basis = quote.get(field)
        if basis not in (None, ""):
            if not isinstance(basis, str) or basis not in dict(BASIS_OPTIONS):
                raise ValueError("Choose a valid pricing basis.")
            terms[field] = basis
    pending = quote.get("pending_terms")
    if pending:
        available = pending_leg_terms(strategy)
        if not isinstance(pending, list) or any(not isinstance(key, str) or key not in available for key in pending):
            raise ValueError("Select only original leg terms to reconfirm.")
        terms["pending_terms"] = pending
    return terms


def validate_quote(strategy, quote):
    if not isinstance(quote, dict) or quote.get("status", "ACTIVE") not in ("ACTIVE", "PASS"):
        raise ValueError("Choose Quote or Pass.")
    commentary = quote.get("commentary")
    if commentary is not None and not isinstance(commentary, str):
        raise ValueError("Enter commentary as text.")
    commentary = (commentary or "").strip()
    if quote.get("status") == "PASS":
        return dict(status="PASS", best=False, value=None, unit=None, side=None, delta=None, delta_unit=None, commentary=commentary,
                    solve_group=1 if active_solve_legs(strategy) else None)
    if quote.get("unit") not in UNIT_TYPES:
        raise ValueError("Choose the market maker's quote unit.")
    active = active_solve_legs(strategy)
    value = decimal_value(quote.get("value"), "Quote", minimum=ZERO)
    if value == ZERO and any(leg["solve"] != "Rebate" for _, leg in active):
        raise ValueError("A quoted strike or barrier level must be positive.")
    side = quote.get("side") if not active and value != ZERO else None
    if not active and value != ZERO and side not in ("Bid", "Ask"):
        raise ValueError("Select Bid or Ask for the quoted premium.")
    delta, delta_unit = quote.get("delta"), None
    if delta not in (None, ""):
        delta_unit = normalize_delta_unit(quote.get("delta_unit"))
        if delta_unit not in tuple(DELTA_UNITS):
            raise ValueError("Select a delta unit.")
        delta = decimal_value(delta, "Delta")
        if delta_unit == "Percentage" and abs(delta) > PERCENT_DELTA_LIMIT:
            raise ValueError("Delta must be between -100% and +100%.")
        delta = stored(delta)
    return dict(value=stored(value), side=side, unit=quote["unit"],
                delta=delta if delta_unit else None,
                delta_unit=delta_unit, solve_group=1 if active else None, status="ACTIVE", best=quote.get("best") is True,
                commentary=commentary, **execution_quote_terms(strategy, quote))


def display_quotes(entries, *, include_commentary=False):
    quotes = {}
    for entry in entries:
        maker = entry.get("broker name")
        if not isinstance(maker, str) or not maker or entry.get("broker_response") in (None, ""):
            continue
        terms = entry.get(TERMS_KEY)
        if isinstance(terms, dict):
            quote = {**terms, "received_at": entry.get("timestamp"), "revision": entry.get("quote_revision")}
            if not include_commentary:
                quote.pop("commentary", None)
            quotes[maker] = quote
        elif maker not in quotes or "legacy_text" in quotes[maker]:
            quotes[maker] = {"legacy_text": str(entry["broker_response"]), "received_at": entry.get("timestamp")}
    for entry in entries:
        maker, received = entry.get("broker name"), entry.get(RECEIVED_KEY)
        if isinstance(maker, str) and maker and isinstance(received, bool):
            quotes.setdefault(maker, {})[RECEIVED_KEY] = received
    return quotes


def save_quote(path, rfq_id, maker, payload, profile, *, expected_revision=None):
    if not quote_edit_role(profile):
        raise ValueError("Seu perfil não pode editar cotações de derivativos.")
    with closing(sqlite3.connect(path, timeout=10)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("""
            SELECT RFQ_JSON, STR_RESPONSE, DT_INPUT FROM RFQ
            WHERE RFQ_ID=? AND CLASS='Derivatives' AND TYPE='Mkt Color' AND FL_ACTIVE=1
        """, (rfq_id,)).fetchone()
        if row is None or rfq_local_date(row[2]) != datetime.now(LOCAL_TZ).date() or maker not in configured_makers(conn):
            raise ValueError("RFQ ativo ou market maker não encontrado.")
        strategy = unpack_strategy(json.loads(row[0] or "null"), saved=True)
        entries = response_entries(row[1])
        previous = next((i for i, entry in enumerate(entries)
                         if entry.get("broker name") == maker and TERMS_KEY in entry), None)
        if previous is None:
            previous = next((i for i, entry in enumerate(entries)
                             if entry.get("broker name") == maker and not entry.get("broker_response")), None)
        revision = entries[previous].get("quote_revision") if previous is not None else None
        if revision != expected_revision:
            raise ValueError("A cotação mudou. Revise o valor atualizado antes de editar.")
        # Quote entry no longer exposes execution overrides. Retain any that were already recorded.
        existing = entries[previous].get(TERMS_KEY) if previous is not None else {}
        execution_terms = ({field: existing[field] for field in EXECUTION_TERM_FIELDS if field in existing}
                           if isinstance(existing, dict) else {})
        quote = validate_quote(strategy, {**execution_terms, **payload})
        try:
            revision = int(revision or 0) + 1
        except (TypeError, ValueError) as exc:
            raise ValueError("A versão da cotação requer revisão.") from exc
        text = "Pass" if quote["status"] == "PASS" else quote["value"] + ("%" if quote["unit"] == "Percentage" else " nominal")
        if quote["side"]:
            text += " " + quote["side"]
        entry = {"broker name": maker, "broker_response": text, "quote_revision": revision,
                 "timestamp": datetime.now(LOCAL_TZ).isoformat(timespec="minutes"),
                 RESPONSE_USER_KEY: profile["user"], TERMS_KEY: quote}
        entry[RECEIVED_KEY] = maker in rfq_recipients(entries)
        selection_timestamp = next((item[RECEIVED_AT_KEY] for item in entries
                                    if item.get("broker name") == maker and item.get(RECEIVED_AT_KEY)), None)
        if selection_timestamp is not None:
            entry[RECEIVED_AT_KEY] = selection_timestamp
        if quote["best"]:
            for index, other in enumerate(entries):
                terms = other.get(TERMS_KEY)
                if index != previous and isinstance(terms, dict) and terms.get("best") is True:
                    terms["best"] = False
                    other["quote_revision"] = (other.get("quote_revision") or 0) + 1
        if previous is None:
            entries.append(entry)
        else:
            entries[previous] = entry
        conn.execute("UPDATE RFQ SET STR_RESPONSE=? WHERE RFQ_ID=?", (json.dumps(entries, ensure_ascii=False), rfq_id))
        from services.rfq_notifications import capture_quote_notices

        capture_quote_notices(conn, rfq_id, datetime.now(LOCAL_TZ), previous_payload=row[1], quote_saved=True, maker=maker)
