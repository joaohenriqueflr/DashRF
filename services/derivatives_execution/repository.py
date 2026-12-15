"""Persistence for execution snapshots, allocations and audit events."""

import json
import sqlite3
from contextlib import closing

from services.derivatives_quotes import TERMS_KEY, response_entries
from services.derivatives_rfq_state import derivative_rfq_label
from services.derivatives_strategy import normalize_barrier_description, normalize_saved_strategy, unpack_strategy
from .calculations import calculate_executed_size, final_suggestions


def ensure_schema(path):
    with closing(sqlite3.connect(path, timeout=30)) as conn, conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS TRADES_OPC (
                EXECUTION_ID INTEGER PRIMARY KEY,
                RFQ_ID INTEGER NOT NULL UNIQUE REFERENCES RFQ(RFQ_ID),
                ORIGINAL_RFQ_JSON TEXT NOT NULL,
                ACCEPTED_QUOTE_JSON TEXT NOT NULL,
                ALLOCATIONS_JSON TEXT NOT NULL,
                EVENTS_JSON TEXT NOT NULL,
                VERSION INTEGER NOT NULL
            )
        """)


def connect(path):
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def read_execution(conn, rfq_id):
    row = conn.execute("SELECT * FROM TRADES_OPC WHERE RFQ_ID = ?", (rfq_id,)).fetchone()
    if row:
        original = json.loads(row["ORIGINAL_RFQ_JSON"])
        original["strategy"] = normalize_saved_strategy(original["strategy"])
        if "rfq_text" in original:
            original["rfq_text"] = normalize_barrier_description(original["rfq_text"])
        quote = json.loads(row["ACCEPTED_QUOTE_JSON"])
        allocations = json.loads(row["ALLOCATIONS_JSON"])
        for allocation in allocations:
            if "executed_size" not in allocation and allocation.get("size") is not None:
                if allocation["state"] == "AWAITING_DELTA":
                    allocation["executed_size"] = calculate_executed_size(
                        allocation["size"], allocation.get("requested"), allocation.get("executed"), quote["delta_pct"])
                elif allocation["state"] != "AWAITING_INSTRUCTIONS":
                    # Preserve option sizes and booked revenue for legacy confirmations.
                    allocation["executed_size"] = allocation["size"]
            if allocation["state"] != "AWAITING_FINAL_TERMS" or allocation.get("average") is None:
                continue
            final = allocation.setdefault("final", {})
            missing = {key for key, value in final.items() if value is None} - set(allocation.get("manual", ()))
            if not final or missing:
                suggestions = final_suggestions(original["strategy"], quote, allocation["average"])
                for key, value in suggestions.items():
                    if key not in final or key in missing:
                        final[key] = value
        return dict(rfq_id=rfq_id, id=row["EXECUTION_ID"], version=row["VERSION"],
                    original=original, quote=quote, allocations=allocations, events=json.loads(row["EVENTS_JSON"]))


def read_rfq(conn, rfq_id):
    row = conn.execute("""
        SELECT *
        FROM RFQ WHERE RFQ_ID = ? AND CLASS = 'Derivatives'
    """, (rfq_id,)).fetchone()
    if not row:
        raise ValueError("Derivatives RFQ not found.")
    payload = strategy = issue = None
    if row["RFQ_JSON"]:
        try:
            payload = json.loads(row["RFQ_JSON"])
            strategy = unpack_strategy(payload, saved=True)
        except (ValueError, TypeError) as exc:
            issue = str(exc)
    quotes = {}
    for item in response_entries(row["STR_RESPONSE"]):
        maker = item.get("broker name")
        terms = item.get(TERMS_KEY)
        if isinstance(maker, str) and maker and isinstance(terms, dict) and item.get("broker_response") not in (None, ""):
            quotes[maker] = dict(maker=maker, text=str(item["broker_response"]), timestamp=item.get("timestamp"),
                                 revision=item.get("quote_revision"),
                                 terms={key: value for key, value in terms.items() if key != "commentary"})
    original = dict(ticker=row["SEC_NAME"], requester=row["REQUESTER"], maturity=row["DT_MATURITY"],
                    qty=row["QTY"], volume=row["VOLUME"], payload=payload, strategy=strategy, issue=issue,
                    rfq_text=normalize_barrier_description(row["RFQ_STR"]) if "RFQ_STR" in row.keys() else None)
    if "RFQ_ROOT_ID" in row.keys() and row["RFQ_ROOT_ID"] is not None:
        original["display_id"] = derivative_rfq_label(rfq_id, row["RFQ_ROOT_ID"], row["RFQ_VERSION"], padded=True)
    return dict(rfq_id=rfq_id, id=None, version=0, original=original, quote=None, allocations=[], events=[],
                quote_options=[quote for quote in quotes.values() if quote["terms"].get("status") != "PASS"])


def write_execution(conn, data):
    if data["id"] is None:
        data["id"] = conn.execute("""
            INSERT INTO TRADES_OPC
            (RFQ_ID, ORIGINAL_RFQ_JSON, ACCEPTED_QUOTE_JSON, ALLOCATIONS_JSON, EVENTS_JSON, VERSION)
            VALUES (?, ?, ?, ?, ?, 0)
        """, (data["rfq_id"], json.dumps(data["original"]), json.dumps(data["quote"]),
              json.dumps(data["allocations"]), json.dumps(data["events"]))).lastrowid
    data["version"] += 1
    conn.execute("""
        UPDATE TRADES_OPC SET ALLOCATIONS_JSON=?, EVENTS_JSON=?, VERSION=? WHERE EXECUTION_ID=?
    """, (json.dumps(data["allocations"]), json.dumps(data["events"]), data["version"], data["id"]))
