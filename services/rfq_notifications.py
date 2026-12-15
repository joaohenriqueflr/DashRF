"""RFQ alert content and persisted milestones."""

import json
import math
import re
import sqlite3
from datetime import datetime
from decimal import Decimal, InvalidOperation

from services.derivatives_quotes import display_quotes, response_entries, rfq_recipients
from services.derivatives_rfq_state import LOCAL_TZ, derivative_rfq_label
from services.derivatives_solves import active_solve_legs, solve_characteristics, solve_member_labels
from services.derivatives_strategy import unpack_strategy


def ensure_notice_schema(conn):
    if "RFQ_DEADLINE" not in {column[1] for column in conn.execute("PRAGMA table_info(RFQ)")}:
        conn.execute("ALTER TABLE RFQ ADD COLUMN RFQ_DEADLINE TEXT")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS RFQ_NOTIFICATION_EVENT (
            RFQ_ID INTEGER NOT NULL REFERENCES RFQ(RFQ_ID) ON DELETE CASCADE,
            EVENT TEXT NOT NULL,
            CREATED TEXT NOT NULL,
            PAYLOAD TEXT NOT NULL,
            PRIMARY KEY (RFQ_ID, EVENT)
        )
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS rfq_notify_on_insert
        AFTER INSERT ON RFQ
        WHEN NEW.FL_ACTIVE = 1 AND
             (NEW.CLASS IN ('Sovereign Bond', 'Corporate Bond')
              OR (NEW.CLASS = 'Derivatives' AND NEW.TYPE = 'Mkt Color'))
        BEGIN
            INSERT INTO RFQ_NOTIFICATION_EVENT VALUES (
                NEW.RFQ_ID, 'new', strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
                json_object('solicited', (
                    SELECT json_group_array(NM_COUNTERPARTY)
                    FROM RFQ_COUNTERPARTY WHERE TP_TRADE=NEW.CLASS AND FL_ACTIVE=1
                        AND NM_COUNTERPARTY IS NOT NULL AND NM_COUNTERPARTY<>''
                ))
            );
        END
    """)


def local_stamp(value):
    try:
        stamp = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return stamp.astimezone(LOCAL_TZ) if stamp.tzinfo else stamp.replace(tzinfo=LOCAL_TZ)


def deadline_value(value):
    if not value:
        return None
    deadline = local_stamp(value)
    if deadline is None:
        raise ValueError("Enter a valid RFQ deadline.")
    return deadline.isoformat(timespec="minutes")


def fixed_quote_number(quote):
    text = str(quote or "").split("|", 1)[0].replace(",", "").strip()
    match = re.match(r"^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?", text)
    if match:
        number = float(match.group())
        if math.isfinite(number):
            return number
    return None


def valid_fixed_quote(quote):
    return fixed_quote_number(quote) is not None or bool(re.match(
        r"^(?:IPCA|CDI|SELIC|SOFR|DI)\s*[+-]\s*\d+(?:[.,]\d+)?\s*%", quote, re.IGNORECASE,
    ))


def best_rfq_quote(quotes, direction):
    """Match the grid's best-yield rule and numeric-prefix parser."""
    direction = str(direction or "").strip().lower()
    if direction not in ("buy", "sell"):
        return "--"
    parsed = [(number, quote) for quote in quotes if (number := fixed_quote_number(quote)) is not None]
    if not parsed:
        return "--"
    select = max if direction == "buy" else min
    return select(parsed, key=lambda item: item[0])[1]


def strategy_for(row):
    if row["CLASS"] != "Derivatives" or not row["RFQ_JSON"]:
        return {}
    try:
        return unpack_strategy(json.loads(row["RFQ_JSON"]), saved=True)
    except (ValueError, TypeError):
        return {}


def instrument(row, strategy):
    return " ".join(filter(None, (row["SEC_NAME"], strategy.get("strategy")))) or row["CLASS"]


def label(row):
    return derivative_rfq_label(row["RFQ_ID"], row["RFQ_ROOT_ID"], row["RFQ_VERSION"])


def quantity(value):
    return format(Decimal(str(value)).normalize(), ",f") if value is not None else "—"


def requested_size(row):
    if row["VOLUME"] is not None:
        return f"BRL {quantity(row['VOLUME'])}"
    if row["QTY"] is not None:
        return f"{quantity(row['QTY'])} {'shares' if row['CLASS'] == 'Derivatives' else 'bonds'}"
    return "Size unavailable"


def quote_book(conn, row, strategy=None):
    entries = response_entries(row["STR_RESPONSE"])
    if row["CLASS"] == "Derivatives":
        terms = display_quotes(entries)
        strategy = strategy if strategy is not None else strategy_for(row)
        active = active_solve_legs(strategy) if strategy else []
        characteristics = solve_characteristics(active)
        quotes, responded = [], set()
        for maker, response in terms.items():
            if response.get("status") == "PASS":
                responded.add(maker)
            elif response.get("value") is not None and response.get("unit") in ("Percentage", "Nominal"):
                unit = "%" if response["unit"] == "Percentage" else " BRL"
                try:
                    amount = Decimal(str(response["value"]))
                except InvalidOperation:
                    continue
                if not amount.is_finite() or amount < 0:
                    continue
                value = f"{quantity(amount)}{unit}"
                if len(characteristics) > 1:
                    text = f"Shared solve ({solve_member_labels(active)}) {value}"
                elif characteristics:
                    legs = ", ".join(str(index + 1) for index, _ in active)
                    text = f"{'Shared ' if len(active) > 1 else ''}{characteristics[0]} (leg{'s' if len(active)>1 else ''} {legs}) {value}"
                elif response.get("side") == "Ask":
                    text = f"Client pays {value}"
                elif response.get("side") == "Bid":
                    text = f"Client receives {value}"
                else:
                    text = f"Premium {value}"
                quotes.append({"broker": maker, "text": text, "best": response.get("best") is True})
                responded.add(maker)
            elif (legacy := response.get("legacy_text")):
                if legacy.casefold() == "pass" or valid_fixed_quote(legacy):
                    responded.add(maker)
                if valid_fixed_quote(legacy):
                    quotes.append({"broker": maker, "text": legacy, "best": False})
        if sum(q["best"] for q in quotes) != 1:
            for quote in quotes:
                quote["best"] = False
        quotes.sort(key=lambda q: not q["best"])
        return quotes, responded, rfq_recipients(entries)

    # Fixed-income RFQs use the grid's configured dealers and yield ranking.
    configured = {r[0] for r in conn.execute("""
        SELECT NM_COUNTERPARTY FROM RFQ_COUNTERPARTY
        WHERE TP_TRADE=? AND FL_ACTIVE=1 AND NM_COUNTERPARTY IS NOT NULL AND NM_COUNTERPARTY<>''
    """, (row["CLASS"],))}
    saved = conn.execute("""
        SELECT PAYLOAD FROM RFQ_NOTIFICATION_EVENT WHERE RFQ_ID=? AND EVENT='new'
    """, (row["RFQ_ID"],)).fetchone()
    solicited = set(json.loads(saved[0]).get("solicited", configured)) if saved else configured
    latest = {}
    for entry in entries:
        maker, value = entry.get("broker name"), str(entry.get("broker_response") or "").strip()
        if not maker or not value or value == "--":
            continue
        stamp = local_stamp(entry.get("timestamp"))
        if maker not in latest or (stamp and (latest[maker][1] is None or stamp > latest[maker][1])):
            latest[maker] = (value, stamp)
    quotes = []
    responded = set()
    for maker, (value, _) in latest.items():
        if value.casefold() == "pass" or valid_fixed_quote(value):
            responded.add(maker)
        if valid_fixed_quote(value):
            quotes.append({"broker": maker, "text": value, "best": False})
    ranking_order = sorted((q for q in quotes if q["broker"] in configured), key=lambda q: q["broker"])
    best = best_rfq_quote([q["text"] for q in ranking_order], row["DIRECTION"])
    winner = next((q for q in ranking_order if q["text"] == best), None)
    if winner:
        winner["best"] = True
        quotes.remove(winner)
        quotes.insert(0, winner)
    for quote in quotes:
        if re.fullmatch(r"[+-]?\d+(?:\.\d+)?", quote["text"]):
            quote["text"] += "%"
    return quotes, responded, solicited


def notice(row, instrument_name, kind, title, lines, *, key=None, broker=None):
    return {"id": row["RFQ_ID"], "key": key or f"{kind}-{row['RFQ_ID']}", "kind": kind,
            "title": f"{title} · {instrument_name}", "button": "Open RFQ",
            "label": label(row), "body": "\n".join(lines), "broker": broker}


def new_notice(row):
    name = instrument(row, strategy_for(row))
    lines = ["UGM to review", f"Requester · {row['REQUESTER'] or 'Unavailable'}",
             f"Requested size · {requested_size(row)}", f"RFQ #{label(row)}"]
    deadline = local_stamp(row["RFQ_DEADLINE"])
    if deadline:
        lines.append(f"Deadline · {deadline:%H:%M} São Paulo")
    return notice(row, name, "new", "Action Required · New RFQ", lines)


def best_notice(row, name, quotes):
    lines = [f"{'BEST · ' if q['best'] else ''}{q['broker']} · {q['text']}" for q in quotes]
    lines.append(f"RFQ #{label(row)} · {len(quotes)} valid quote{'s' if len(quotes) != 1 else ''}")
    return notice(row, name, "best", "Best Quote Available", lines)


def capture_quote_notices(conn, identifier, now, *, previous_payload=None, quote_saved=False, maker=None):
    """Capture milestones in the same SQLite transaction as quote edits."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='RFQ_NOTIFICATION_EVENT'").fetchone():
        return
    cursor = conn.cursor()
    cursor.row_factory = sqlite3.Row
    row = cursor.execute("SELECT * FROM RFQ WHERE RFQ_ID=?", (identifier,)).fetchone()
    if not row or not (row["CLASS"] in ("Sovereign Bond", "Corporate Bond") or
                       (row["CLASS"] == "Derivatives" and row["TYPE"] == "Mkt Color")):
        return
    strategy = strategy_for(row)
    quotes, responded, solicited = quote_book(conn, row, strategy)
    if not quotes:
        return
    known = {item[0] for item in conn.execute("SELECT EVENT FROM RFQ_NOTIFICATION_EVENT WHERE RFQ_ID=?", (identifier,))}
    name = instrument(row, strategy)
    deadline = local_stamp(row["RFQ_DEADLINE"])
    ready = bool(solicited and solicited <= responded) or bool(deadline and deadline <= now)
    event = None
    if "best" not in known and ready and quotes[0]["best"]:
        event = best_notice(row, name, quotes)
    elif quote_saved and not {"first", "best"} & known:
        old_quotes = quote_book(conn, {**dict(row), "STR_RESPONSE": previous_payload}, strategy)[0]
        first = next((item for item in quotes if item["broker"] == maker), None)
        if not old_quotes and first:
            lines = [f"{first['broker']} · {first['text']}", f"RFQ #{label(row)}"]
            if solicited:
                lines.append(f"{len(solicited & responded)} of {len(solicited)} brokers responded")
            event = notice(row, name, "first", "First Quote Received", lines, broker=maker)
    if event:
        conn.execute("INSERT OR IGNORE INTO RFQ_NOTIFICATION_EVENT VALUES (?, ?, ?, ?)",
                     (identifier, event["kind"], now.isoformat(), json.dumps(event, ensure_ascii=False)))


def execution_notices(row, events, since):
    name = instrument(row, strategy_for(row))
    for event in events:
        stamp = local_stamp(event.get("at"))
        allocations = event.get("allocations", [])
        if not stamp or stamp < since or not allocations or not event.get("id"):
            continue
        count = len(allocations)
        count_label = f"{count} account{'s' if count != 1 else ''}"
        if event["action"] == "Instructions sent to UGM" and event.get("role") == "APS":
            total = sum((Decimal(a["values"]["size"]) for a in allocations if a.get("values", {}).get("size")), Decimal())
            action = "New Accounts for Execution" if count != 1 else "New Account for Execution"
            yield notice(row, name, "accounts", f"Action Required · {action}",
                         ["UGM to review", f"{count_label} · {quantity(total)} base options", f"RFQ #{label(row)}"],
                         key=f"accounts-{event['id']}")
        elif event["action"] == "Final terms confirmed" and event.get("role") == "UGM":
            yield notice(row, name, "cross", "Action Required · Cross Required",
                         ["APS to define the cross price", count_label, f"RFQ #{label(row)}"],
                         key=f"cross-{event['id']}")
