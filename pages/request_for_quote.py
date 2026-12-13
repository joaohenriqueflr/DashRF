from contextlib import closing
import json
import hashlib
import logging
import math
from dataclasses import dataclass
import re
import sqlite3
from uuid import uuid4
from datetime import date, datetime, timedelta
from pathlib import Path

from dash import (
    ALL,
    MATCH,
    Patch,
    ClientsideFunction,
    Input,
    Output,
    State,
    callback,
    clientside_callback,
    ctx,
    dcc,
    html,
    register_page,
    no_update,
)
from dash.exceptions import PreventUpdate
import dash_ag_grid as dag
import dash_bootstrap_components as dbc
import dash_mantine_components as dmc
from dash_iconify import DashIconify

from services.openai_client import AIConfigurationError, AIError, OpenAIService
from services.ai_audit import AIRequestLog
from services.prompts import PromptStore
from services.rfq_prompt_keys import migrate_rfq_prompt_keys, rfq_fill_prompt_key
from services.access import current_profile, has_gwm_access
from services.derivatives_execution import callbacks as execution_callbacks
from services.derivatives_execution.layout import layout as derivative_execution_layout
from services.derivatives_execution.repository import ensure_schema as ensure_execution_schema
from services.derivatives_prototype import layout as derivatives_prototype_layout, show_grid as show_derivatives_grid
from services.derivatives_quotes import (
    RECEIVED_AT_KEY, RECEIVED_KEY, RESPONSE_USER_KEY, configured_makers, display_quotes, migrate_rfq_recipients,
    quote_edit_role, response_entries,
)
from services.rfq_metrics import LOCAL_TZ, overview_metrics
from services.rfq_notifications import (
    best_rfq_quote, capture_quote_notices, deadline_value, ensure_notice_schema, execution_notices, local_stamp,
    new_notice, valid_fixed_quote,
)
from services.derivatives_strategy import ensure_derivative_rfq_columns
from services.derivatives_rfq_state import archive_derivative_rfqs, derivative_rfq_label, rfq_local_date

register_page(__name__, path="/rfq", name="UGM Request for Quote")

BASE_DIR = Path(__file__).resolve().parents[1]
DATABASE_PATH = BASE_DIR / "data" / "fixed_income.db"
logger = logging.getLogger(__name__)
RFQ_AI_MAX_CHARS = 200
FIXED_INCOME_QUOTE_TYPE = "Mkt Color"
MULTI_TRADE_ASSETS = ("sovereign", "corporate")
RFQ_CLASSES = {
    "sovereign": "Sovereign Bond",
    "corporate": "Corporate Bond",
    "derivatives": "Derivatives",
}


RFQ_FIELDS = {
    "sovereign": {
        "direction": "rfq-direction-sovereign",
        "requester": "rfq-requester-sovereign",
        "bond_name": "rfq-bond-name-sovereign",
        "maturity": "rfq-maturity-sovereign",
        "quantity": "rfq-qty-sovereign",
        "volume": "rfq-volume-sovereign",
        "yield_limit": "rfq-limit-sovereign",
    },
    "corporate": {
        "direction": "rfq-direction-corporate",
        "requester": "rfq-requester-corporate",
        "bond_type": "rfq-bond-type-corporate",
        "security_text": "rfq-corp-security-text",
        "security": "rfq-corp-security-dropdown",
        "quantity": "rfq-qty-corporate",
        "volume": "rfq-volume-corporate",
        "yield_limit": "rfq-limit-corporate",
    },
    "derivatives": {
        "requester": "rfq-requester-derivatives",
        "security": "rfq-bond-name-derivatives",
        "maturity": "rfq-maturity-derivatives",
        "maturity_unit": "rfq-maturity-unit-derivatives",
        "volume": "rfq-volume-derivatives",
        "premium": "rfq-limit-derivatives",
        "direction": "rfq-direction-derivatives",
        "strategy": "rfq-strategy-derivatives",
        "strike": "rfq-strike-derivatives",
        "strike_solve": "rfq-strike-solve-derivatives",
        "barrier": "rfq-barrier-derivatives",
        "barrier_solve": "rfq-barrier-solve-derivatives",
        "barrier_type": "rfq-barrier-type-derivatives",
    },
}

FIELD_LABELS = {
    "direction": "buy or sell direction", "quote_type": "quote type",
    "requester": "quote requester", "bond_name": "sovereign bond type",
    "maturity": "maturity", "quantity": "quantity", "volume": "volume / notional",
    "yield_limit": "yield limit", "bond_type": "corporate instrument category",
    "security_text": "banking instrument description", "security": "security",
    "maturity_unit": "maturity unit (D, M, or Y)", "premium": "premium",
    "strategy": "option strategy", "strike": "strike or Solve",
    "strike_solve": "whether to solve for strike", "barrier": "barrier or Solve",
    "barrier_solve": "whether to solve for barrier", "barrier_type": "barrier type",
    "quantity_or_volume": "quantity or volume",
}

NUMERIC_FIELDS = {"quantity", "volume", "yield_limit", "premium", "strike", "barrier"}

SOLVE_FIELDS = {"strike_solve", "barrier_solve"}


def _sovereign_security_type(security_name):
    if not security_name:
        return ""
    return str(security_name).strip().split(" ", 1)[0]


def _sovereign_maturity_label(security_name):
    if not security_name:
        return ""
    parts = str(security_name).strip().split(" ", 1)
    return parts[1] if len(parts) > 1 else parts[0]


def load_sovereign_assets():
    """Read the full sovereign asset-class/maturity list with one SQLite query."""
    if not DATABASE_PATH.exists():
        return []
    try:
        with closing(sqlite3.connect(DATABASE_PATH)) as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT NM_SECURITY, DT_MATURITY
                FROM FIXED_INCOME_SECURITY_CLASSIFICATION
                WHERE NM_SECTOR = 'Sovereign'
                  AND NM_SECURITY IS NOT NULL AND TRIM(NM_SECURITY) <> ''
                  AND DT_MATURITY IS NOT NULL AND TRIM(DT_MATURITY) <> ''
                ORDER BY DT_MATURITY, NM_SECURITY
                """
            ).fetchall()
        return [
            {"asset_class": _sovereign_security_type(security),
             "maturity": maturity, "security": security}
            for security, maturity in rows
        ]
    except sqlite3.Error:
        return []


def sovereign_form_options(assets):
    """Build both controls from one asset list; filtering never accesses SQLite."""
    priority = {"LFT": 0, "NTN-B": 1, "NTN-F": 2, "LTN": 3, "NTN-C": 4}
    names = sorted({asset["asset_class"] for asset in assets or []},
                   key=lambda name: (priority.get(name, len(priority)), name))
    bonds = [{"label": name, "value": name} for name in names]
    maturities = {name: [] for name in names}
    for asset in sorted(assets or [], key=lambda item: (item["maturity"], item["security"])):
        maturities[asset["asset_class"]].append({
            "label": _sovereign_maturity_label(asset["security"]),
            "value": asset["security"],
        })
    return bonds, maturities


def _format_quantity(value):
    if value in (None, "", "--"):
        return "--"
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return str(value)


def _format_limit(value):
    if value in (None, "", "--"):
        return "--"
    try:
        return f"{float(value):.2f}"
    except (TypeError, ValueError):
        return str(value)


def _format_volume(value):
    if value in (None, "", "--"):
        return "--"
    try:
        return f"{float(value):,.0f}"
    except (TypeError, ValueError):
        return str(value)


def _parse_quantity(value):
    number = _parse_number(value)
    return int(number) if number is not None and number.is_integer() else None


def _parse_number(value):
    if value in (None, "", "--"):
        return None
    if isinstance(value, bool):
        return None
    cleaned = str(value).replace(",", "").strip()
    if not cleaned:
        return None
    try:
        number = float(cleaned)
        return number if math.isfinite(number) else None
    except ValueError:
        return None


def _normalize_iso_minute_timestamp(value):
    if value in (None, "", "--"):
        return None
    text = str(value).strip()
    if not text:
        return None

    if " " in text and "T" not in text:
        text = text.replace(" ", "T")

    if re.fullmatch(r"\d{2}:\d{2}", text):
        text = f"{date.today().isoformat()}T{text}:00"
    elif re.fullmatch(r"\d{2}:\d{2}:\d{2}", text):
        text = f"{date.today().isoformat()}T{text}"

    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed.replace(second=0, microsecond=0).isoformat(timespec="minutes")


def _split_response_time(value):
    if value in (None, "", "--"):
        return None, None, False
    text = str(value).strip()
    time_pattern = (
        r"(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})?"
        r"|\d{2}:\d{2}(?::\d{2})?)"
    )
    matches = list(re.finditer(time_pattern, text))
    if not matches:
        return text, None, True

    last_match = matches[-1].group(1)
    timestamp_text = last_match.replace(" ", "T")
    if len(timestamp_text) == 16:
        timestamp_text = f"{timestamp_text}:00"

    cleaned = re.sub(time_pattern, "", text).strip()
    cleaned = cleaned.replace("|", " ").strip()
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    timestamp = _normalize_iso_minute_timestamp(timestamp_text)
    if not timestamp:
        return cleaned, None, True

    return cleaned, timestamp, False


def _extract_time(timestamp):
    normalized_timestamp = _normalize_iso_minute_timestamp(timestamp)
    if not normalized_timestamp:
        return None
    return normalized_timestamp.split("T", 1)[1][:5]


def _format_maturity_label(value):
    if not value or value in ("--", ""):
        return ""
    parts = str(value).split("-")
    if len(parts) < 2:
        return ""
    months = [
        "Jan",
        "Feb",
        "Mar",
        "Apr",
        "May",
        "Jun",
        "Jul",
        "Aug",
        "Sep",
        "Oct",
        "Nov",
        "Dec",
    ]
    try:
        month_index = int(parts[1]) - 1
    except ValueError:
        return ""
    if month_index < 0 or month_index > 11:
        return ""
    year = parts[0][-2:]
    return f"{months[month_index]}-{year}"


def _build_rfq_text(row_data):
    if not row_data:
        return ""
    direction = str(row_data.get("direction") or "").lower()
    side = "bid" if direction == "sell" else "offer"
    RFQ_text_parts = []
    if side:
        RFQ_text_parts.append(side)
    security = row_data.get("security")
    if security and security != "--":
        RFQ_text_parts.append(str(security))
    if row_data.get("asset_class") == "Sovereign Bond":
        maturity = _format_maturity_label(row_data.get("maturity"))
        if maturity and maturity not in str(security or ""):
            RFQ_text_parts.append(maturity)
    volume = _parse_number(row_data.get("volume_raw"))
    if volume and volume > 0:
        if volume >= 1_000_000:
            volume_mm = volume / 1_000_000
            size_text = f"{volume_mm:.1f}mm BRL"
        else:
            volume_k = int(round(volume / 1000))
            size_text = f"{volume_k:,}k BRL"
        RFQ_text_parts.append(size_text)
    else:
        quantity = _parse_number(row_data.get("quantity_raw"))
        if quantity and quantity > 0:
            RFQ_text_parts.append(f"{int(quantity):,}q")
    RFQ_text_parts.append("D0")
    return " ".join(RFQ_text_parts)


def _parse_response(payload):
    if not payload:
        return []
    try:
        data = json.loads(payload)
    except (TypeError, json.JSONDecodeError):
        return []
    if isinstance(data, dict):
        return [data]
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    return []


def _normalize_response_entries(entries, *, derivatives=False):
    normalized = []
    changed = False
    for entry in entries:
        broker_name = str(entry.get("broker name") or "").strip()
        broker_response = str(entry.get("broker_response") or "").strip()
        received = entry.get(RECEIVED_KEY)
        if derivatives and broker_name and not broker_response and isinstance(received, bool):
            normalized.append({**entry, "broker name": broker_name})
            changed |= entry.get("broker name") != broker_name
            continue
        if not broker_name or not broker_response:
            changed = True
            continue

        normalized_entry = {
            "broker name": broker_name,
            "broker_response": broker_response,
        }
        if isinstance(entry.get("quote_size"), dict):
            normalized_entry["quote_size"] = entry["quote_size"]
        if derivatives and isinstance(entry.get("derivative_quote"), dict):
            normalized_entry.update(derivative_quote=entry["derivative_quote"], quote_revision=entry.get("quote_revision"))
        if derivatives and isinstance(entry.get(RESPONSE_USER_KEY), str):
            normalized_entry[RESPONSE_USER_KEY] = entry[RESPONSE_USER_KEY]
        if derivatives and isinstance(received, bool):
            normalized_entry[RECEIVED_KEY] = received
            if isinstance(entry.get(RECEIVED_AT_KEY), str):
                normalized_entry[RECEIVED_AT_KEY] = entry[RECEIVED_AT_KEY]
        normalized_timestamp = _normalize_iso_minute_timestamp(entry.get("timestamp"))
        if normalized_timestamp:
            normalized_entry["timestamp"] = normalized_timestamp
            if entry.get("timestamp") != normalized_timestamp:
                changed = True
        elif entry.get("timestamp") not in (None, "", "--"):
            changed = True

        if (
            entry.get("broker name") != broker_name
            or entry.get("broker_response") != broker_response
        ):
            changed = True
        normalized.append(normalized_entry)
    return normalized, changed


def _counterparty_slug(name):
    if not name:
        return ""
    cleaned = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
    if not cleaned:
        cleaned = "counterparty"
    digest = hashlib.sha1(name.strip().lower().encode("utf-8")).hexdigest()[:8]
    return f"cp_{cleaned}_{digest}"


def ensure_rfq_schema():
    if not DATABASE_PATH.exists():
        return
    try:
        with closing(sqlite3.connect(DATABASE_PATH)) as conn, conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }

            if "RFQ" in tables:
                ensure_notice_schema(conn)
                conn.execute("UPDATE RFQ SET FL_ACTIVE = 1 WHERE FL_ACTIVE IS NULL")
                archive_derivative_rfqs(conn, datetime.now(LOCAL_TZ))
                rows = conn.execute(
                    """
                    SELECT RFQ_ID, STR_RESPONSE, CLASS
                    FROM RFQ
                    WHERE STR_RESPONSE IS NOT NULL AND STR_RESPONSE <> ''
                    """
                ).fetchall()
                for rfq_id, payload, asset_class in rows:
                    normalized_payload, changed = _normalize_response_entries(
                        _parse_response(payload), derivatives=asset_class == "Derivatives"
                    )
                    if changed:
                        conn.execute(
                            "UPDATE RFQ SET STR_RESPONSE = ? WHERE RFQ_ID = ?",
                            (json.dumps(normalized_payload), rfq_id),
                        )
                if "RFQ_COUNTERPARTY" in tables:
                    migrate_rfq_recipients(conn)

                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_rfq_class_active_dt_input
                    ON RFQ (CLASS, FL_ACTIVE, DT_INPUT DESC, RFQ_ID DESC)
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_rfq_security
                    ON RFQ (SEC_NAME)
                    """
                )

            if "RFQ_COUNTERPARTY" in tables:
                conn.execute(
                    """
                    UPDATE RFQ_COUNTERPARTY
                    SET TP_TRADE = trim(TP_TRADE),
                        NM_COUNTERPARTY = trim(NM_COUNTERPARTY)
                    WHERE COALESCE(TP_TRADE, '') <> trim(COALESCE(TP_TRADE, ''))
                       OR COALESCE(NM_COUNTERPARTY, '') <> trim(COALESCE(NM_COUNTERPARTY, ''))
                    """
                )
                conn.execute(
                    """
                    DELETE FROM RFQ_COUNTERPARTY
                    WHERE rowid NOT IN (
                        SELECT MIN(rowid)
                        FROM RFQ_COUNTERPARTY
                        GROUP BY
                            lower(trim(COALESCE(TP_TRADE, ''))),
                            lower(trim(COALESCE(NM_COUNTERPARTY, '')))
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_rfq_counterparty_trade_name
                    ON RFQ_COUNTERPARTY (
                        TP_TRADE COLLATE NOCASE,
                        NM_COUNTERPARTY COLLATE NOCASE
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_rfq_counterparty_trade_active_name
                    ON RFQ_COUNTERPARTY (TP_TRADE, FL_ACTIVE, NM_COUNTERPARTY)
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_rfq_counterparty_active_name
                    ON RFQ_COUNTERPARTY (FL_ACTIVE, NM_COUNTERPARTY)
                    """
                )

            # Requesters come from the signed-in session; RFQ keeps its history.
            conn.execute("DROP TABLE IF EXISTS RFQ_REQUESTERS")

            if "FIXED_INCOME_SECURITY_CLASSIFICATION" in tables:
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_fix_class_sector_type_maturity
                    ON FIXED_INCOME_SECURITY_CLASSIFICATION (
                        NM_SECTOR,
                        NM_INSTRUMENT_TYPE,
                        DT_MATURITY
                    )
                    """
                )

            if "FIXED_INCOME_MARKET_DATA" in tables:
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_fix_char_security_ref_input
                    ON FIXED_INCOME_MARKET_DATA (NM_SECURITY, DT_REF DESC, DT_INPUT DESC)
                    """
                )

            if "FIXED_INCOME_BROKER_DATA" in tables:
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_fix_broker_security_ref
                    ON FIXED_INCOME_BROKER_DATA (NM_SECURITY, DT_REF DESC)
                    """
                )

            conn.commit()
    except sqlite3.Error:
        return


ensure_rfq_schema()
ensure_derivative_rfq_columns(DATABASE_PATH)
ensure_execution_schema(DATABASE_PATH)
PromptStore(DATABASE_PATH).ensure_schema()
migrate_rfq_prompt_keys(DATABASE_PATH)
AIRequestLog(DATABASE_PATH).ensure_schema()



def load_counterparties(trade_type):
    try:
        with closing(sqlite3.connect(DATABASE_PATH)) as conn, conn:
            if trade_type == "Derivative":
                return sorted(configured_makers(conn), key=str.casefold)
            rows = conn.execute(
                """
                SELECT NM_COUNTERPARTY
                FROM RFQ_COUNTERPARTY
                WHERE TP_TRADE = ?
                  AND FL_ACTIVE = 1
                  AND NM_COUNTERPARTY IS NOT NULL
                  AND NM_COUNTERPARTY <> ''
                ORDER BY NM_COUNTERPARTY
                """,
                (trade_type,),
            ).fetchall()
        return [row[0] for row in rows]
    except sqlite3.Error:
        return []


def load_counterparty_slug_map():
    try:
        with closing(sqlite3.connect(DATABASE_PATH)) as conn, conn:
            rows = conn.execute(
                """
                SELECT NM_COUNTERPARTY
                FROM RFQ_COUNTERPARTY
                WHERE FL_ACTIVE = 1
                  AND NM_COUNTERPARTY IS NOT NULL
                  AND NM_COUNTERPARTY <> ''
                ORDER BY NM_COUNTERPARTY
                """
            ).fetchall()
        return {_counterparty_slug(row[0]): row[0] for row in rows}
    except sqlite3.Error:
        return {}


def load_corporate_security_options():
    if not DATABASE_PATH.exists():
        return []
    try:
        with closing(sqlite3.connect(DATABASE_PATH)) as conn, conn:
            rows = conn.execute(
                """
                SELECT
                    sc.NM_SECURITY,
                    sc.NM_ISSUER,
                    sc.DT_MATURITY,
                    sc.NM_INDEX
                FROM FIXED_INCOME_SECURITY_CLASSIFICATION sc
                WHERE sc.NM_SECURITY IS NOT NULL AND TRIM(sc.NM_SECURITY) <> ''
                  AND COALESCE(sc.NM_SECTOR, '') <> 'Sovereign'
                ORDER BY sc.NM_SECURITY
                """
            ).fetchall()
        options = []
        for security, issuer, maturity, index_name in rows:
            if not security:
                continue
            label = (
                f"{security} | {issuer or '--'} | "
                f"{maturity or '--'} | {index_name or '--'}"
            )
            options.append({"label": label, "value": security})
        return options
    except sqlite3.Error:
        return []


def load_security_maturity(security_name):
    if not security_name or not DATABASE_PATH.exists():
        return None
    try:
        with closing(sqlite3.connect(DATABASE_PATH)) as conn, conn:
            row = conn.execute(
                """
                SELECT DT_MATURITY
                FROM FIXED_INCOME_SECURITY_CLASSIFICATION
                WHERE NM_SECURITY = ?
                LIMIT 1
                """,
                (security_name,),
            ).fetchone()
        return row[0] if row else None
    except sqlite3.Error:
        return None


def build_rfq_columns(counterparties, *, best_only=False, mkt_color_only=False, show_active=True, corporate=False):
    excluded_field = "trader" if corporate else "security_index"
    information = [dict(column, headerClass="dp-info-header") for column in RFQ_BASE_COLUMNS
                   if column["field"] != excluded_field]
    if corporate:
        widths = {"quantity": 70, "client_limit": 64}
        for column in information:
            if width := widths.get(column["field"]):
                column.update(width=width, minWidth=width, flex=0)
    information.append({
        "headerName": "Actions",
        "field": "actions",
        "headerClass": "dp-info-header",
        "maxWidth": 90,
        "sortable": False,
        "cellRenderer": "RfqActionsCell",
        "cellRendererParams": {"mktColorOnly": mkt_color_only},
        "cellClass": "rfq-actions-cell",
    })
    groups = [{
        "headerName": "RFQ Information",
        "groupId": "fixed_income_rfq_information",
        "headerClass": "dp-info-group",
        "marryChildren": True,
        "children": information,
    }]

    makers = [("Best", "best_quote")] if best_only else [
        (name, _counterparty_slug(name)) for name in counterparties
    ]
    quotations = []
    for index, (name, field) in enumerate(makers):
        first = " dp-mm-first" if index == 0 else ""
        quotations.append({
            "headerName": name,
            "headerTooltip": name,
            "headerClass": f"dp-mm-header dp-mm-{index % 2}{first}",
            "field": field,
            "cellClass": f"rfq-quote-cell dp-mm-cell{first}",
            "minWidth": 120,
            "editable": show_active and not best_only and not corporate,
            "wrapText": True,
            "autoHeight": True,
            "cellRenderer": "RfqQuoteCell",
            "cellRendererParams": {
                "openQuoteEditor": corporate and show_active and not best_only,
                "showYieldPercent": corporate,
            },
            "cellClassRules": {"rfq-quote-highlight": "rfqQuoteHighlight(params)"},
        })
    if quotations:
        groups.append({
            "headerName": "Market Maker Quotations",
            "groupId": "fixed_income_market_maker_quotations",
            "headerClass": "dp-mm-group",
            "marryChildren": True,
            "children": quotations,
        })
    return groups


def _latest_broker_responses(entries):
    latest = {}
    for entry in entries:
        maker = entry["broker name"]
        current = latest.get(maker)
        timestamp = local_stamp(entry.get("timestamp"))
        previous = local_stamp(current.get("timestamp")) if current else None
        if current is None or (timestamp and (previous is None or timestamp > previous)):
            latest[maker] = entry
    return latest


def _format_corporate_quote_size(size, *, compact=False):
    unit = (size or {}).get("unit")
    if unit == "quantity" and (amount := _parse_quantity(size.get("value"))) is not None:
        return f"{amount:,} bonds"
    if unit == "financial" and (amount := _parse_number(size.get("value"))) is not None:
        if compact:
            whole = round(amount)
            if whole >= 1_000_000 and whole % 1_000_000 == 0:
                return f"BRL {whole // 1_000_000:,}m"
            if whole >= 1_000 and (whole >= 10_000 or whole % 1_000 == 0):
                return f"BRL {whole / 1_000:,.0f}k"
            return f"BRL {whole:,}"
        return f"BRL {amount:,.2f}"
    return None


def load_rfq_rows(asset_class, counterparties, show_active=True, *, best_only=False):
    broker_map = {name: _counterparty_slug(name) for name in counterparties}
    active_flag = 1 if show_active else 0
    corporate = asset_class == RFQ_CLASSES["corporate"]
    security_index = """(
        SELECT NULLIF(TRIM(sc.NM_INDEX), '') FROM FIXED_INCOME_SECURITY_CLASSIFICATION AS sc
        WHERE sc.NM_SECURITY = rfq.SEC_NAME LIMIT 1
    )""" if corporate else "NULL"
    try:
        with closing(sqlite3.connect(DATABASE_PATH)) as conn, conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                f"""
                SELECT
                    RFQ_ID,
                    DT_INPUT,
                    USR_INPUT,
                    REQUESTER,
                    CLASS,
                    DIRECTION,
                    TYPE,
                    SEC_NAME,
                    {security_index} AS security_index,
                    DT_MATURITY,
                    QTY,
                    VOLUME,
                    "LIMIT" AS limit_value,
                    STR_RESPONSE
                FROM RFQ AS rfq
                WHERE CLASS = ? AND FL_ACTIVE = ?
                ORDER BY DT_INPUT DESC, RFQ_ID DESC
                """,
                (asset_class, active_flag),
            ).fetchall()
    except sqlite3.Error:
        return []

    formatted = []
    for row in rows:
        response_data, _ = _normalize_response_entries(_parse_response(row["STR_RESPONSE"]))
        broker_fields = {field: "--" for field in broker_map.values()}
        quote_sizes = {}
        latest_by_broker = _latest_broker_responses(response_data)
        latest_timestamp = max((stamp for entry in latest_by_broker.values()
                                if (stamp := local_stamp(entry.get("timestamp")))), default=None)
        for maker, field in broker_map.items():
            if entry := latest_by_broker.get(maker):
                response_time = _extract_time(entry.get("timestamp"))
                quote = entry["broker_response"]
                broker_fields[field] = f"{quote}|{response_time}" if response_time else quote
                if corporate and (size := _format_corporate_quote_size(entry.get("quote_size"), compact=True)):
                    quote_sizes[field] = size

        quote_fields = broker_fields
        if best_only:
            best = best_rfq_quote(broker_fields.values(), row["DIRECTION"])
            winner = next((field for field, value in broker_fields.items() if value == best), None)
            quote_fields = {"best_quote": best}
            quote_sizes = {"best_quote": quote_sizes[winner]} if winner in quote_sizes else {}

        if latest_timestamp:
            time_value = latest_timestamp.strftime("%H:%M")
        else:
            time_value = _extract_time(row["DT_INPUT"]) or "00:00"

        formatted_row = {
            "rfq_id": row["RFQ_ID"],
            "asset_class": row["CLASS"] or "",
            "time": time_value,
            "trader": row["USR_INPUT"] or "--",
            "requester": row["REQUESTER"] or "--",
            "direction": row["DIRECTION"] or "--",
            "security": row["SEC_NAME"] or "--",
            "maturity": row["DT_MATURITY"] or "--",
            "quantity": _format_quantity(row["QTY"]),
            "quantity_raw": row["QTY"],
            "volume": _format_volume(row["VOLUME"]),
            "volume_raw": row["VOLUME"],
            "quote_format": row["TYPE"] or "--",
            "client_limit": _format_limit(row["limit_value"]),
            **quote_fields,
            "actions": "draft",
        }
        if corporate:
            formatted_row["security_index"] = row["security_index"] or "--"
        if quote_sizes:
            formatted_row["quote_sizes"] = quote_sizes
        formatted_row["rfq_copy_text"] = _build_rfq_text(formatted_row)
        if not show_active:
            day = rfq_local_date(row["DT_INPUT"])
            formatted_row["rfq_archive_day"] = day.isoformat() if day else None
        formatted.append(formatted_row)
    if not show_active:
        formatted.sort(key=lambda row: row["rfq_archive_day"] or "", reverse=True)
    return formatted


RFQ_BASE_COLUMNS = [
    {"headerName": "ID", "field": "rfq_id", "hide": True},
    {"headerName": "Time", "field": "time", "maxWidth": 110},
    {"headerName": "Trader", "field": "trader", "minWidth": 100},
    {"headerName": "Requester", "field": "requester", "minWidth": 120},
    {
        "headerName": "Direction",
        "field": "direction",
        "cellRenderer": "RfqDirectionBadge",
        "cellStyle": {"display": "flex", "alignItems": "center"},
        "minWidth": 96,
    },
    {"headerName": "Security", "field": "security", "minWidth": 100},
    {"headerName": "Index", "field": "security_index"},
    {"headerName": "Maturity", "field": "maturity", "maxWidth": 100},
    {
        "headerName": "Quantity",
        "field": "quantity",
        "minWidth": 100,
        "type": "numericColumn",
    },
    {
        "headerName": "Volume",
        "field": "volume",
        "minWidth": 90,
        "type": "numericColumn",
    },
    {
        "headerName": "Quote Format",
        "field": "quote_format",
        "minWidth": 130,
        "cellRenderer": "RfqQuoteFormatBadge",
    },
    {
        "headerName": "Limit",
        "field": "client_limit",
        "minWidth": 80,
        "type": "numericColumn",
        "cellClassRules": {
            "rfq-limit-highlight": "rfqLimitHighlight(params)",
        },
    },
]

RFQ_RULES = {
    "sovereign": {
        "required": ["direction", "bond_name", "maturity"],
        "one_of": [["quantity", "volume"]],
        "conditional": [],
    },
    "corporate": {
        "required": ["direction", "bond_type"],
        "one_of": [["quantity", "volume"]],
        "conditional": [
            {"when": {"bond_type": "Banking Instruments"}, "required": ["security_text"]},
            {"when": {"bond_type": "Corporate Bonds"}, "required": ["security"]},
        ],
    },
    "derivatives": {
        "required": ["direction", "security", "maturity", "maturity_unit", "volume", "premium", "strategy", "barrier_type"],
        "one_of": [],
        "conditional": [
            {"when": {"strike_solve": False}, "required": ["strike"]},
            {"when": {"barrier_solve": False}, "unless": {"barrier_type": "No Barrier"}, "required": ["barrier"]},
        ],
    },
}


def rfq_components():
    """The actual form controls supply defaults and fixed option lists."""
    found = {}

    def visit(component):
        if isinstance(component, (list, tuple)):
            for child in component:
                visit(child)
        elif hasattr(component, "to_plotly_json"):
            if getattr(component, "id", None):
                if isinstance(component.id, str):
                    found[component.id] = component
            visit(getattr(component, "children", None))

    visit(layout)
    visit(sovereign_trade_block())
    visit(corporate_trade_block())
    return found


def rfq_empty_form(asset_class, username):
    """Restore the blank form, keeping the signed-in requester identity."""
    components = rfq_components()
    values = {}
    for name, component_id in RFQ_FIELDS[asset_class].items():
        value = getattr(components[component_id], "value", None)
        values[name] = ("solve" in (value or [])) if name in SOLVE_FIELDS else value
    values["requester"] = username
    return values


def rfq_json_contract(asset_class, username, *, sovereign_assets=None, corporate_options=None):
    """Build one JSON contract per form from its controls and existing loaders."""
    components = rfq_components()
    defaults = rfq_empty_form(asset_class, username)
    options = {}
    for name, component_id in RFQ_FIELDS[asset_class].items():
        component = components[component_id]
        if name not in SOLVE_FIELDS:
            choices = getattr(component, "options", getattr(component, "data", None))
            if choices is not None:
                options[name] = choices

    maturity_by_bond = {}
    if asset_class == "sovereign":
        assets = load_sovereign_assets() if sovereign_assets is None else sovereign_assets
        options["bond_name"], maturity_by_bond = sovereign_form_options(assets)
        options["maturity"] = [option for group in maturity_by_bond.values() for option in group]
    elif asset_class == "corporate":
        options["security"] = load_corporate_security_options() if corporate_options is None else corporate_options

    properties = {}
    definitions = {}
    for name, component_id in RFQ_FIELDS[asset_class].items():
        kind = "string"
        if name in NUMERIC_FIELDS or (asset_class == "derivatives" and name == "maturity"):
            kind = "integer" if name == "quantity" else "number"
        elif name in SOLVE_FIELDS:
            kind = "boolean"
        spec = {"type": [kind, "null"]}
        if kind in ("integer", "number"):
            spec["exclusiveMinimum"] = 0
        if name in options:
            spec["enum"] = [item["value"] if isinstance(item, dict) else item for item in options[name]] + [None]
        if name == "requester":
            spec = {"type": "string", "enum": [username]}
        properties[name] = spec
        definitions[name] = {
            "component_id": rfq_trade_field_id(asset_class, name, "<trade_id>") if asset_class in MULTI_TRADE_ASSETS else component_id,
            "type": kind, "default": defaults[name],
            "required": name == "requester" or name in RFQ_RULES[asset_class]["required"],
            "optional": name != "requester" and name not in RFQ_RULES[asset_class]["required"],
            "options": options.get(name), "read_only": name == "requester",
        }
    schema = {
        "type": "object", "additionalProperties": False,
        "required": ["asset_class", "is_rfq_request", "request_count", "has_conflicts", "fields", "unresolved_fields"],
        "properties": {
            "asset_class": {"type": "string", "enum": [asset_class]},
            "is_rfq_request": {"type": "boolean"},
            "request_count": {"type": "integer"},
            "has_conflicts": {"type": "boolean"},
            "fields": {"type": "object", "additionalProperties": False,
                       "required": list(properties), "properties": properties},
            "unresolved_fields": {"type": "array", "items": {"type": "string", "enum": list(properties)}},
        },
    }
    if asset_class in MULTI_TRADE_ASSETS:
        trade_schema = {
            "type": "object", "additionalProperties": False,
            "required": ["fields", "unresolved_fields"],
            "properties": {name: schema["properties"].pop(name)
                           for name in ("fields", "unresolved_fields")},
        }
        schema["required"] = ["asset_class", "is_rfq_request", "request_count", "has_conflicts", "trades"]
        schema["properties"]["trades"] = {"type": "array", "items": trade_schema}
    return {"asset_class": asset_class, "output_schema": schema,
            "field_definitions": definitions, "validation_rules": RFQ_RULES[asset_class],
            "fixed_values": {"quote_type": FIXED_INCOME_QUOTE_TYPE} if asset_class in ("sovereign", "corporate") else {},
            "maturity_options_by_bond": maturity_by_bond}


def rfq_field_schema(contract):
    properties = contract["output_schema"]["properties"]
    if contract["asset_class"] in MULTI_TRADE_ASSETS:
        properties = properties["trades"]["items"]["properties"]
    return properties["fields"]["properties"]


def rfq_missing_fields(asset_class, values):
    """Use the same required/optional rules for AI and manual submission."""
    rules = RFQ_RULES[asset_class]
    required = list(rules["required"])
    for rule in rules["conditional"]:
        matches = all(values.get(name) == value for name, value in rule["when"].items())
        excluded = rule.get("unless") and all(values.get(name) == value for name, value in rule["unless"].items())
        if matches and not excluded:
            required.extend(rule["required"])
    missing = [name for name in required if values.get(name) in (None, "")]
    for group in rules["one_of"]:
        if not any(values.get(name) not in (None, "") for name in group):
            missing.append("quantity_or_volume")
    return list(dict.fromkeys(missing))


@dataclass(frozen=True)
class RFQDraft:
    fields: dict | list
    missing_fields: list
    metadata: dict
    relevant: bool = True
    ambiguous: bool = False


def interpret_rfq_json(asset_class, data, username, contract):
    """Validate model JSON against the same option values rendered in the form."""
    if asset_class == "sovereign":
        return interpret_sovereign_batch(data, username, contract)
    if asset_class == "corporate":
        return interpret_rfq_batch(asset_class, data, username, contract)
    values = rfq_empty_form(asset_class, username)
    expected = set(RFQ_FIELDS[asset_class])
    if (not isinstance(data, dict)
            or set(data) != {"asset_class", "is_rfq_request", "request_count", "has_conflicts", "fields", "unresolved_fields"}
            or data.get("asset_class") != asset_class
            or not isinstance(data.get("is_rfq_request"), bool)
            or type(data.get("request_count")) is not int or data["request_count"] < 0
            or not isinstance(data.get("has_conflicts"), bool)
            or not isinstance(data.get("fields"), dict) or set(data["fields"]) != expected
            or not isinstance(data.get("unresolved_fields"), list)
            or any(not isinstance(name, str) or name not in expected for name in data["unresolved_fields"])):
        raise AIError("The AI returned invalid RFQ JSON. Please try again.")
    if not data["is_rfq_request"]:
        return values, [], False, False
    if data["request_count"] != 1 or data["has_conflicts"]:
        return values, [], True, True
    values, missing = interpret_rfq_fields(asset_class, data["fields"], data["unresolved_fields"], username, contract)
    return values, missing, True, False


def interpret_sovereign_batch(data, username, contract):
    return interpret_rfq_batch("sovereign", data, username, contract)


def interpret_rfq_batch(asset_class, data, username, contract):
    """Keep distinct trades separate, and report missing details by trade number."""
    keys = {"asset_class", "is_rfq_request", "request_count", "has_conflicts", "trades"}
    expected = set(RFQ_FIELDS[asset_class])
    if (not isinstance(data, dict) or set(data) != keys or data.get("asset_class") != asset_class
            or not isinstance(data.get("is_rfq_request"), bool)
            or type(data.get("request_count")) is not int or data["request_count"] < 0
            or not isinstance(data.get("has_conflicts"), bool) or not isinstance(data.get("trades"), list)):
        raise AIError("The AI returned invalid RFQ JSON. Please try again.")
    for trade in data["trades"]:
        if (not isinstance(trade, dict) or set(trade) != {"fields", "unresolved_fields"}
                or not isinstance(trade["fields"], dict) or set(trade["fields"]) != expected
                or not isinstance(trade["unresolved_fields"], list)
                or any(not isinstance(name, str) or name not in expected for name in trade["unresolved_fields"])):
            raise AIError("The AI returned invalid RFQ JSON. Please try again.")
    if not data["is_rfq_request"]:
        if data["request_count"] or data["trades"]:
            raise AIError("The AI returned inconsistent RFQ JSON. Please try again.")
        return [], [], False, False
    if data["has_conflicts"]:
        return [], [], True, True
    if data["request_count"] < 1 or data["request_count"] != len(data["trades"]):
        raise AIError("The AI returned inconsistent RFQ JSON. Please try again.")
    trades, missing = [], []
    for number, trade in enumerate(data["trades"], 1):
        fields, unresolved = interpret_rfq_fields(asset_class, trade["fields"], trade["unresolved_fields"], username, contract)
        trades.append(fields)
        if unresolved:
            missing.append({"trade": number, "fields": unresolved})
    return trades, missing, True, False


def interpret_rfq_fields(asset_class, fields, unresolved_fields, username, contract):
    """Normalize a single trade using the shared control definitions and catalog."""
    values = rfq_empty_form(asset_class, username)
    unresolved = set(unresolved_fields) - {"requester"}
    properties = rfq_field_schema(contract)
    for name, value in fields.items():
        if name == "requester" or value is None or name in unresolved:
            continue
        kind = contract["field_definitions"][name]["type"]
        valid = True
        if kind in ("number", "integer"):
            valid = type(value) in (int, float) and math.isfinite(value) and value > 0
            if valid:
                parsed = _parse_quantity(value) if kind == "integer" else _parse_number(value)
                valid = parsed is not None
                value = parsed
        elif kind == "boolean":
            valid = isinstance(value, bool)
        else:
            valid = isinstance(value, str) and bool(value.strip()) and len(value) <= 200
        if valid and "enum" in properties[name]:
            valid = value in properties[name]["enum"]
        if valid:
            values[name] = value
        else:
            unresolved.add(name)
    # Resolve the bond from the loader's grouping rather than parsing the name again.
    if asset_class == "sovereign" and values.get("maturity"):
        bond = next((name for name, choices in contract["maturity_options_by_bond"].items()
                     if any(option["value"] == values["maturity"] for option in choices)), None)
        if values.get("bond_name") not in (None, bond):
            values["maturity"] = None
            unresolved.add("maturity")
        else:
            values["bond_name"] = bond
    for name in unresolved:
        values[name] = None if name not in SOLVE_FIELDS else False
    if asset_class == "corporate":
        # The hidden security input does not belong to this trade's selected category.
        inactive = "security" if values.get("bond_type") == "Banking Instruments" else "security_text"
        values[inactive] = None
        unresolved.discard(inactive)
    missing = list(dict.fromkeys(sorted(unresolved) + rfq_missing_fields(asset_class, values)))
    return values, missing


def extract_rfq(asset_class, text, username, *, service=None, sovereign_assets=None, corporate_options=None):
    if asset_class not in RFQ_FIELDS or not username:
        raise AIError("Sign in before filling an RFQ.")
    if not isinstance(text, str) or not text.strip():
        raise AIError("Describe one complete RFQ to fill.")
    # HTML maxlength and the browser counter both count UTF-16 code units.
    if len(text.encode("utf-16-le", errors="surrogatepass")) // 2 > RFQ_AI_MAX_CHARS:
        raise AIError(f"Keep the RFQ description within {RFQ_AI_MAX_CHARS} characters.")
    contract = rfq_json_contract(asset_class, username, sovereign_assets=sovereign_assets, corporate_options=corporate_options)
    prompt = PromptStore(DATABASE_PATH).get_active("rfq", rfq_fill_prompt_key(asset_class))
    payload = {"request_text": text.strip(), "requester_username": username, "form_contract": contract}
    result = (service or OpenAIService(database_path=DATABASE_PATH)).extract(
        prompt=prompt, schema=contract["output_schema"], schema_name=f"rfq_{asset_class}", payload=payload,
        audit_context={"username": username, "form_type": asset_class, "text": text},
    )
    try:
        fields, missing, relevant, ambiguous = interpret_rfq_json(asset_class, result.data, username, contract)
    except Exception as exc:
        if result.log_id is not None:
            try:
                AIRequestLog(DATABASE_PATH).mark_invalid(
                    result.log_id, error_type=getattr(exc, "error_type", None) or type(exc).__name__,
                    message=str(exc) if isinstance(exc, AIError) else "The RFQ response failed validation.",
                )
            except sqlite3.Error:
                logger.error("Unable to update AI request validation status.")
        raise
    return RFQDraft(fields, missing, {
        "log_id": result.log_id,
        "prompt_id": result.prompt_id, "prompt_version": result.prompt_version,
        "model": result.model, "response_id": result.response_id,
    }, relevant, ambiguous)


def rfq_alert_text(component):
    if component is None:
        return ""
    if isinstance(component, (list, tuple)):
        return " ".join(filter(None, (rfq_alert_text(child) for child in component)))
    if isinstance(component, dict) and "props" in component:
        return rfq_alert_text(component["props"].get("children"))
    if hasattr(component, "children"):
        return rfq_alert_text(component.children)
    return str(component)


class RFQQuoteValidationError(ValueError):
    """An invalid broker quote that should be shown to the user."""


def rfq_ai_panel(asset_class):
    fixed_income = asset_class in MULTI_TRADE_ASSETS
    examples = {
        "sovereign": "Buy 500k b29; sell 25q f32. Include side and size for each trade.",
        "corporate": "Buy 500k of [security code]; sell 25q of [another code]. Include side and size for each trade.",
        "derivatives": "Buy a 3-month DOL call, notional 10 million, premium 0.05, solve for strike, no barrier.",
    }
    return html.Div(
        id=f"rfq-ai-panel-{asset_class}",
        className="rfq-ai-panel",
        **{"aria-busy": "false"},
        children=[
            dcc.Store(id=f"rfq-ai-result-{asset_class}"),
            dcc.Store(id=f"rfq-ai-ui-config-{asset_class}"),
            html.Div(
                className="rfq-ai-heading",
                children=[
                    html.Label(
                        [
                            html.Span(DashIconify(icon="tabler:sparkles", width=16), **{"aria-hidden": "true"}),
                            "AI Trade Input",
                        ] if fixed_income else "Fill with AI",
                        htmlFor=f"rfq-ai-text-{asset_class}", className="rfq-ai-title",
                    ),
                    html.Span("Describe your RFQ", id=f"rfq-ai-stage-{asset_class}", className="rfq-ai-badge"),
                ],
            ),
            html.P(
                (f"Describe one or more {asset_class} trades in English or Portuguese. Parsing replaces the trades in this form."
                 if fixed_income else
                 "Describe one complete RFQ in English or Portuguese. Each AI run replaces the form with a fresh trade."),
                className="rfq-ai-hint",
            ),
            dcc.Textarea(
                id=f"rfq-ai-text-{asset_class}",
                className="rfq-ai-textarea",
                placeholder=examples[asset_class],
                maxLength=RFQ_AI_MAX_CHARS,
                rows=2,
            ),
            html.Div(
                className="rfq-ai-toolbar",
                children=[
                    html.Button(
                        "Parse Trades" if fixed_income else "Apply to form",
                        id=f"rfq-ai-apply-{asset_class}",
                        className="rfq-ai-apply", type="button",
                    ),
                    html.Div(
                        className="rfq-ai-progress", role="status",
                        children=[html.Span(className="rfq-ai-spinner", **{"aria-hidden": "true"}),
                                  html.Span("Parsing trades. Results will appear shortly." if fixed_income else
                                            "Reading your request and filling the form…")],
                    ),
                    html.Span(
                        f"0 / {RFQ_AI_MAX_CHARS}", id=f"rfq-ai-count-{asset_class}",
                        className="rfq-ai-count", role="status",
                        **{"aria-live": "polite", "aria-atomic": "true"},
                    ),
                ],
            ),
            html.Div(
                id=f"rfq-ai-status-{asset_class}", className="rfq-ai-status",
                role="status", **{"aria-live": "polite", "aria-atomic": "true"},
            ),
        ],
    )


def rfq_form_modal(asset_class, title, children):
    fixed_income = asset_class in MULTI_TRADE_ASSETS
    return dmc.Modal(
        id=f"rfq-form-{asset_class}", title=title,
        opened=False, keepMounted=True, centered=True,
        size="min(1200px, calc(100vw - 32px))", zIndex=2000,
        classNames={
            "content": "rfq-modal-content rfq-fixed-income-modal" if fixed_income else "rfq-modal-content",
            "header": "rfq-modal-header", "title": "rfq-modal-title", "body": "rfq-modal-body",
        },
        children=[
            rfq_ai_panel(asset_class),
            html.Fieldset(
                id=f"rfq-fields-{asset_class}", className="rfq-fields-shell",
                children=[
                    html.Div(
                        className="rfq-review-hint", role="status",
                        children=[html.Strong("Review trade details"),
                                  html.Span("Review each trade, then select Create RFQs."
                                            if fixed_income else
                                            "Check the values, then select Create RFQ.")],
                    ),
                    *children[:-1],
                ],
            ),
            children[-1],
        ],
    )


def sovereign_trade_block(trade_id=None, fields=None, assets=None, username="", number=1):
    """Build every sovereign trade from the same controls used by the AI contract."""
    grid = html.Div(
        className="rfq-form-grid",
        children=[
            html.Fieldset(
                className="rfq-fieldset",
                children=[
                    html.Legend(
                        "Trade Type", className="rfq-fieldset-title"
                    ),
                    html.Div(
                        className="rfq-fieldset-body",
                        children=[
                            html.Div(
                                className="rfq-form-field",
                                children=dmc.Stack(
                                    [
                                        dmc.Text(
                                            "Direction",
                                            className="rfq-form-label",
                                        ),
                                        dmc.SegmentedControl(
                                            data=[
                                                {
                                                    "value": "Buy",
                                                    "label": "Buy",
                                                },
                                                {
                                                    "value": "Sell",
                                                    "label": "Sell",
                                                },
                                            ],
                                            value=None,
                                            className="rfq-segment",
                                            fullWidth=True,
                                            id="rfq-direction-sovereign",
                                        ),
                                    ],
                                    align="flex-start",
                                    gap="xs",
                                ),
                            ),
                            html.Div(
                                className="rfq-form-field",
                                children=[
                                    html.Div(
                                        "Requester",
                                        className="rfq-form-label",
                                    ),
                                    dcc.Input(
                                        id="rfq-requester-sovereign",
                                        className="rfq-input",
                                        type="text",
                                        readOnly=True,
                                        placeholder="Signed-in username",
                                    ),
                                ],
                            ),
                        ],
                    ),
                ],
            ),
            html.Fieldset(
                className="rfq-fieldset",
                children=[
                    html.Legend(
                        "Security",
                        className="rfq-fieldset-title",
                    ),
                    html.Div(
                        className="rfq-fieldset-body",
                        children=[
                            html.Div(
                                className="rfq-form-field",
                                children=dmc.Stack(
                                    [
                                        dmc.Text(
                                            "Bond Name",
                                            className="rfq-form-label",
                                        ),
                                        dmc.SegmentedControl(
                                            data=[],
                                            value=None,
                                            className="rfq-segment",
                                            fullWidth=True,
                                            id="rfq-bond-name-sovereign",
                                        ),
                                    ],
                                    align="flex-start",
                                    gap="xs",
                                ),
                            ),
                            html.Div(
                                className="rfq-form-field",
                                children=[
                                    html.Div(
                                        "Maturity Date",
                                        className="rfq-form-label",
                                    ),
                                    dcc.Dropdown(
                                        className="rfq-input rfq-select",
                                        options=[],
                                        value=None,
                                        placeholder="Select maturity date",
                                        clearable=False,
                                        maxHeight=420,
                                        id="rfq-maturity-sovereign",
                                    ),
                                ],
                            ),
                        ],
                    ),
                ],
            ),
            html.Fieldset(
                className="rfq-fieldset",
                children=[
                    html.Legend(
                        "Trade Definition",
                        className="rfq-fieldset-title",
                    ),
                    html.Div(
                        className="rfq-fieldset-body",
                        children=[
                            html.Div(
                                className="rfq-form-field",
                                children=[
                                    html.Div(
                                        "Quantity (optional)",
                                        className="rfq-form-label",
                                    ),
                                    dmc.NumberInput(
                                        className="rfq-number-input",
                                        classNames={"input": "rfq-input"},
                                        placeholder='e.g., 50,000,000',
                                        thousandSeparator=",",
                                        hideControls=True,
                                        allowNegative=False,
                                        allowDecimal=False,
                                        id="rfq-qty-sovereign",
                                    ),
                                ],
                            ),
                            html.Div(
                                className="rfq-form-field",
                                children=[
                                    html.Div(
                                        "Volume (optional)",
                                        className="rfq-form-label",
                                    ),
                                    dmc.NumberInput(
                                        className="rfq-number-input",
                                        classNames={"input": "rfq-input"},
                                        placeholder='e.g., 1,000,000',
                                        thousandSeparator=",",
                                        hideControls=True,
                                        allowNegative=False,
                                        allowDecimal=True,
                                        id="rfq-volume-sovereign",
                                    ),
                                ],
                            ),
                            html.Div(
                                className="rfq-form-field",
                                children=[
                                    html.Div(
                                        "Client Yield Limit (optional)",
                                        className="rfq-form-label",
                                    ),
                                    dcc.Input(
                                        className="rfq-input",
                                        placeholder="e.g., 6.50",
                                        type="number",
                                        step="0.01",
                                        id="rfq-limit-sovereign",
                                    ),
                                ],
                            ),
                        ],
                    ),
                ],
            ),
        ],
    )
    return fixed_income_trade_block("sovereign", grid, trade_id, fields, assets, username, number)


def corporate_trade_block(trade_id=None, fields=None, assets=None, username="", number=1):
    """Use one set of corporate controls for every block and the AI contract."""
    grid = html.Div(
        className="rfq-form-grid",
        children=[
            html.Fieldset(
                className="rfq-fieldset",
                children=[
                    html.Legend(
                        "Trade Type", className="rfq-fieldset-title"
                    ),
                    html.Div(
                        className="rfq-fieldset-body",
                        children=[
                            html.Div(
                                className="rfq-form-field",
                                children=dmc.Stack(
                                    [
                                        dmc.Text(
                                            "Direction",
                                            className="rfq-form-label",
                                        ),
                                        dmc.SegmentedControl(
                                            data=[
                                                {
                                                    "value": "Buy",
                                                    "label": "Buy",
                                                },
                                                {
                                                    "value": "Sell",
                                                    "label": "Sell",
                                                },
                                            ],
                                            value=None,
                                            className="rfq-segment",
                                            fullWidth=True,
                                            id="rfq-direction-corporate",
                                        ),
                                    ],
                                    align="flex-start",
                                    gap="xs",
                                ),
                            ),
                            html.Div(
                                className="rfq-form-field",
                                children=[
                                    html.Div(
                                        "Requester",
                                        className="rfq-form-label",
                                    ),
                                    dcc.Input(
                                        id="rfq-requester-corporate",
                                        className="rfq-input",
                                        type="text",
                                        readOnly=True,
                                        placeholder="Signed-in username",
                                    ),
                                ],
                            ),
                        ],
                    ),
                ],
            ),
            html.Fieldset(
                className="rfq-fieldset",
                children=[
                    html.Legend(
                        "Security",
                        className="rfq-fieldset-title",
                    ),
                    html.Div(
                        className="rfq-fieldset-body",
                        children=[
                            html.Div(
                                className="rfq-form-field",
                                children=dmc.Stack(
                                    [
                                        dmc.Text(
                                            "Bond Type",
                                            className="rfq-form-label",
                                        ),
                                        dmc.SegmentedControl(
                                            data=[
                                                {
                                                    "value": "Banking Instruments",
                                                    "label": "Banking Instruments",
                                                },
                                                {
                                                    "value": "Corporate Bonds",
                                                    "label": "Corporate Bonds",
                                                },
                                            ],
                                            value=None,
                                            className="rfq-segment",
                                            fullWidth=True,
                                            id="rfq-bond-type-corporate",
                                        ),
                                    ],
                                    align="flex-start",
                                    gap="xs",
                                ),
                            ),
                            html.Div(
                                id="rfq-corp-security-text-wrap",
                                className="rfq-form-field",
                                children=[
                                    html.Div(
                                        "Security Name",
                                        className="rfq-form-label",
                                    ),
                                    dcc.Input(
                                        className="rfq-input",
                                        placeholder="e.g., CDB Banco X 1y %CDI",
                                        type="text",
                                        id="rfq-corp-security-text",
                                    ),
                                ],
                            ),
                            html.Div(
                                id="rfq-corp-security-dropdown-wrap",
                                className="rfq-form-field",
                                children=[
                                    html.Div(
                                        "Security",
                                        className="rfq-form-label",
                                    ),
                                    dcc.Dropdown(
                                        className="rfq-input rfq-select",
                                        options=[],
                                        value=None,
                                        clearable=False,
                                        maxHeight=420,
                                        id="rfq-corp-security-dropdown",
                                    ),
                                ],
                            ),
                        ],
                    ),
                ],
            ),
            html.Fieldset(
                className="rfq-fieldset",
                children=[
                    html.Legend(
                        "Trade Definition",
                        className="rfq-fieldset-title",
                    ),
                    html.Div(
                        className="rfq-fieldset-body",
                        children=[
                            html.Div(
                                className="rfq-form-field",
                                children=[
                                    html.Div(
                                        "Quantity (optional)",
                                        className="rfq-form-label",
                                    ),
                                    dmc.NumberInput(
                                        className="rfq-number-input",
                                        classNames={"input": "rfq-input"},
                                        placeholder='e.g., 20,000,000',
                                        thousandSeparator=",",
                                        hideControls=True,
                                        allowNegative=False,
                                        allowDecimal=False,
                                        id="rfq-qty-corporate",
                                    ),
                                ],
                            ),
                            html.Div(
                                className="rfq-form-field",
                                children=[
                                    html.Div(
                                        "Volume (optional)",
                                        className="rfq-form-label",
                                    ),
                                    dmc.NumberInput(
                                        className="rfq-number-input",
                                        classNames={"input": "rfq-input"},
                                        placeholder='e.g., 5,000,000',
                                        thousandSeparator=",",
                                        hideControls=True,
                                        allowNegative=False,
                                        allowDecimal=True,
                                        id="rfq-volume-corporate",
                                    ),
                                ],
                            ),
                            html.Div(
                                className="rfq-form-field",
                                children=[
                                    html.Div(
                                        "Client Yield Limit (optional)",
                                        className="rfq-form-label",
                                    ),
                                    dcc.Input(
                                        className="rfq-input",
                                        placeholder="e.g., 6.50",
                                        type="number",
                                        step="0.01",
                                        id="rfq-limit-corporate",
                                    ),
                                ],
                            ),
                        ],
                    ),
                ],
            ),
        ],
    )
    return fixed_income_trade_block("corporate", grid, trade_id, fields, assets, username, number)


def fixed_income_trade_block(asset_class, grid, trade_id, fields, assets, username, number):
    if trade_id is None:
        return grid
    fields = fields or {}
    bonds, maturities = sovereign_form_options(assets) if asset_class == "sovereign" else ([], {})
    names = {component_id: name for name, component_id in RFQ_FIELDS[asset_class].items()}
    banking = fields.get("bond_type") == "Banking Instruments"

    def populate(component):
        if isinstance(component, (list, tuple)):
            for child in component:
                populate(child)
        elif hasattr(component, "to_plotly_json"):
            component_id = getattr(component, "id", None)
            name = names.get(component_id)
            if name:
                component.id = rfq_trade_field_id(asset_class, name, trade_id)
                component.value = username if name == "requester" else fields.get(name)
                if asset_class == "sovereign" and name == "bond_name":
                    component.data = bonds
                elif asset_class == "sovereign" and name == "maturity":
                    component.options = maturities.get(fields.get("bond_name"), [])
                elif asset_class == "corporate" and name == "security":
                    component.options = assets or []
            elif asset_class == "corporate" and component_id in (
                "rfq-corp-security-text-wrap", "rfq-corp-security-dropdown-wrap"
            ):
                text_input = component_id == "rfq-corp-security-text-wrap"
                component.id = {"type": f"rfq-corporate-security-{'text' if text_input else 'dropdown'}-wrap", "trade": trade_id}
                component.style = {"display": "block" if text_input == banking else "none"}
            populate(getattr(component, "children", None))

    populate(grid)
    return html.Div(
        id={"type": f"rfq-{asset_class}-trade", "trade": trade_id},
        className="rfq-trade-block",
        children=[
            html.Div(className="rfq-trade-heading", children=[
                html.Strong(f"Trade {number}"),
                html.Button(
                    html.Span("−", **{"aria-hidden": "true"}),
                    id={"type": f"rfq-{asset_class}-remove", "trade": trade_id},
                    className="rfq-remove-trade", type="button", n_clicks=0,
                    title="Remove this trade", **{"aria-label": f"Remove trade {number}"},
                ),
            ]),
            grid,
        ],
    )


def rfq_trade_field_id(asset_class, field, trade):
    return {"type": f"rfq-{asset_class}-field", "field": field, "trade": trade}


def sovereign_field_id(field, trade):
    return rfq_trade_field_id("sovereign", field, trade)


def corporate_field_id(field, trade):
    return rfq_trade_field_id("corporate", field, trade)


def rfq_add_trade_button(asset_class):
    return html.Button(
        html.Span("+", **{"aria-hidden": "true"}),
        id=f"rfq-{asset_class}-add", className="rfq-add-trade", type="button", n_clicks=0,
        title="Add trade", **{"aria-label": "Add trade", "aria-controls": f"rfq-{asset_class}-trades"},
    )


def corporate_quote_modal():
    return dmc.Modal(
        id="rfq-corporate-quote-modal", title="Market maker quote", opened=False,
        centered=True, size="min(460px, 94vw)", zIndex=2100,
        classNames={"content": "dp-quote-modal"},
        children=[
            dcc.Store(id="rfq-corporate-quote-context"),
            html.Div(className="dp-quote-form", children=[
                html.Section(className="dp-quote-panel", children=[
                    html.H3(id="rfq-corporate-quote-security"),
                    dmc.SegmentedControl(
                        id="rfq-corporate-quote-status", size="xs", value="quote",
                        data=[{"value": "quote", "label": "Quote"}, {"value": "pass", "label": "Pass"}],
                    ),
                    html.Div(id="rfq-corporate-quote-fields", className="dp-quote-fields", children=[
                        dmc.TextInput(id="rfq-corporate-quote-value", label="Quote", size="sm"),
                        html.Div(className="rfq-corporate-quote-size", children=[
                            dmc.NumberInput(
                                id="rfq-corporate-quote-size", label="Volume (optional)", size="sm",
                                hideControls=True, allowNegative=False, thousandSeparator=",",
                            ),
                            dmc.SegmentedControl(
                                id="rfq-corporate-quote-unit", size="xs", value="quantity",
                                data=[{"value": "quantity", "label": "Quantity"},
                                      {"value": "financial", "label": "Financial"}],
                            ),
                        ]),
                        html.Small(id="rfq-corporate-quote-default-size", className="dp-muted"),
                    ]),
                ]),
                html.Div(className="dp-quote-footer", children=[
                    html.P(id="rfq-corporate-quote-error", role="alert", className="dp-quote-error"),
                    html.Button("Save Response", id="rfq-corporate-quote-save", type="button", className="rfq-primary-btn"),
                ]),
            ]),
        ],
    )


layout = dbc.Container(
    id="rfq-page",
    fluid=True,
    className="page-container rfq-page",
    children=[
        dcc.Store(id="rfq-refresh", data=0),
        dcc.Store(id="rfq-sovereign-assets", data=[]),
        dcc.Store(id="rfq-corporate-options", data=[]),
        dcc.Store(id="rfq-grid-copy-result"),
        dcc.Store(id="rfq-live-snapshot"),
        dcc.Store(id="rfq-notice-cursor"),
        dcc.Store(id="rfq-toast-events"),
        dcc.Store(id="rfq-notice-beep"),
        dcc.Store(id="rfq-desktop-events"),
        dcc.Store(id="rfq-desktop-result"),
        dcc.Store(id="rfq-notice-audio-result"),
        dcc.Store(id="rfq-notice-click"),
        dcc.Store(id="rfq-notice-target"),
        dcc.Store(id="rfq-notice-focused"),
        dcc.Location(id="rfq-notice-location", refresh=False),
        dcc.Store(id="rfq-metrics-summary"),
        dcc.Interval(id="rfq-live-interval", interval=2000, disabled=True),
        corporate_quote_modal(),
        html.Header(
            [
                html.H1("Request for Quote", id="rfq-hero-title", className="rfq-hero-title"),
                html.P(
                    "Create requests for quote, track broker responses, and review past RFQs by asset class.",
                    className="rfq-hero-description",
                ),
            ],
            className="rfq-hero",
        ),
        html.Div(
            "Sign in using the account bubble to view RFQs.",
            id="rfq-auth-message",
            className="alert alert-info",
            role="status",
        ),
        html.Div(
            id="rfq-auth-content",
            style={"display": "none"},
            children=[
        html.Div(dmc.Switch(id="rfq-active-switch", checked=True), hidden=True),
        html.Div(
            className="rfq-overview-bar",
            children=[
                dmc.SegmentedControl(
                    id="rfq-tabs",
                    value="sovereign",
                    data=[
                        {
                            "value": value,
                            "label": html.Span([DashIconify(icon=icon, width=15), label], className="rfq-class-content"),
                        }
                        for value, label, icon in (
                            ("sovereign", "Sovereign Bonds", "tabler:building-bank"),
                            ("corporate", "Corporate Bonds", "tabler:buildings"),
                            ("derivatives", "Derivatives", "tabler:chart-bar-popular"),
                        )
                    ],
                    fullWidth=True,
                    withItemsBorders=False,
                    transitionDuration=0,
                    className="rfq-class-selector",
                    classNames={
                        "control": "rfq-class-option",
                        "label": "rfq-class-label",
                        "indicator": "rfq-class-indicator",
                    },
                    **{"aria-label": "Asset class"},
                ),
                html.Section(
                    id="rfq-metrics", className="rfq-metrics", **{"aria-label": "RFQ metrics"},
                ),
                html.Div(
                    className="rfq-overview-actions",
                    children=[
                        html.Button(
                            [DashIconify(icon="tabler:history", width=15), "Activity"],
                            id="rfq-activity-btn",
                            className="rfq-activity",
                            title="Toggle historical RFQs",
                            type="button",
                            **{"aria-controls": "rfq-grid", "aria-pressed": False},
                        ),
                        html.Button(
                            [DashIconify(icon="tabler:plus", width=15), "New RFQ"],
                            id="rfq-create-btn",
                            className="rfq-create",
                            type="button",
                        ),
                    ],
                ),
            ],
        ),
        rfq_form_modal(
            "sovereign", "New Sovereign Bond RFQs",
            children=[
                html.Div(id="rfq-sovereign-trades", children=[sovereign_trade_block("initial")]),
                rfq_add_trade_button("sovereign"),
                dmc.DateTimePicker(id="rfq-deadline-sovereign", label="Quote deadline (optional · São Paulo)",
                                   valueFormat="DD MMM YYYY HH:mm", clearable=True, size="sm", w=285),
                html.Div(
                    className="rfq-form-actions",
                    children=[
                        html.Button(
                            "Cancel",
                            className="rfq-secondary-btn",
                            id="rfq-cancel-sovereign",
                            type="button",
                        ),
                        html.Button(
                            "Create RFQs",
                            className="rfq-primary-btn",
                            type="button",
                            id="rfq-submit-sovereign",
                        ),
                    ],
                ),
            ],
        ),
        rfq_form_modal(
            "corporate", "New Corporate Bond RFQs",
            children=[
                html.Div(id="rfq-corporate-trades", children=[corporate_trade_block("initial")]),
                rfq_add_trade_button("corporate"),
                dmc.DateTimePicker(id="rfq-deadline-corporate", label="Quote deadline (optional · São Paulo)",
                                   valueFormat="DD MMM YYYY HH:mm", clearable=True, size="sm", w=285),
                html.Div(
                    className="rfq-form-actions",
                    children=[
                        html.Button(
                            "Cancel",
                            className="rfq-secondary-btn",
                            id="rfq-cancel-corporate",
                            type="button",
                        ),
                        html.Button(
                            "Create RFQs",
                            className="rfq-primary-btn",
                            type="button",
                            id="rfq-submit-corporate",
                        ),
                    ],
                ),
            ],
        ),
        rfq_form_modal(
            "derivatives", "New Derivatives RFQ",
            children=[
                dcc.Input(
                    id="rfq-quote-type-derivatives",
                    value="Trade",
                    type="hidden",
                ),
                dcc.Input(
                    id="rfq-qty-derivatives",
                    value="",
                    type="hidden",
                ),
                html.Div(
                    className="rfq-derivatives-grid",
                    children=[
                        html.Div(
                            className="rfq-form-field",
                            children=[
                                html.Div(
                                    "Quote Requester *",
                                    className="rfq-form-label",
                                ),
                                dcc.Input(
                                    id="rfq-requester-derivatives",
                                    className="rfq-input",
                                    type="text",
                                    readOnly=True,
                                    placeholder="Signed-in username",
                                ),
                            ],
                        ),
                        html.Div(
                            className="rfq-form-field",
                            children=[
                                html.Div(
                                    "Underlying *",
                                    className="rfq-form-label",
                                ),
                                dcc.Dropdown(
                                    className="rfq-input rfq-select",
                                    options=[
                                        {"label": "DI1", "value": "DI1"},
                                        {"label": "DOL", "value": "DOL"},
                                        {"label": "IND", "value": "IND"},
                                        {"label": "CDI", "value": "CDI"},
                                    ],
                                    value=None,
                                    placeholder="Select ticker...",
                                    clearable=False,
                                    maxHeight=420,
                                    id="rfq-bond-name-derivatives",
                                ),
                            ],
                        ),
                        html.Div(
                            className="rfq-form-field",
                            children=[
                                html.Div("Maturity *", className="rfq-form-label"),
                                html.Div(
                                    className="rfq-maturity-control",
                                    children=[
                                        dcc.Input(
                                            className="rfq-input",
                                            placeholder="e.g. 3",
                                            type="text",
                                            id="rfq-maturity-derivatives",
                                        ),
                                        dcc.Dropdown(
                                            className="rfq-input rfq-select rfq-maturity-unit",
                                            options=[
                                                {"label": "D", "value": "D"},
                                                {"label": "M", "value": "M"},
                                                {"label": "Y", "value": "Y"},
                                            ],
                                            value=None,
                                            clearable=False,
                                            searchable=False,
                                            id="rfq-maturity-unit-derivatives",
                                        ),
                                    ],
                                ),
                            ],
                        ),
                        html.Div(
                            className="rfq-form-field",
                            children=[
                                html.Div("Notional *", className="rfq-form-label"),
                                dmc.NumberInput(
                                    className="rfq-number-input",
                                    classNames={"input": "rfq-input"},
                                    placeholder='e.g. 10,000,000',
                                    thousandSeparator=",",
                                    hideControls=True,
                                    allowNegative=False,
                                    allowDecimal=True,
                                    id="rfq-volume-derivatives",
                                ),
                            ],
                        ),
                        html.Div(
                            className="rfq-form-field",
                            children=[
                                html.Div("Premium *", className="rfq-form-label"),
                                dcc.Input(
                                    className="rfq-input",
                                    placeholder="e.g. 0.05",
                                    type="number",
                                    step="0.01",
                                    id="rfq-limit-derivatives",
                                ),
                            ],
                        ),
                        html.Div(
                            className="rfq-legs-header",
                            children=[
                                html.Div("Legs", className="rfq-fieldset-title"),
                                html.Button(
                                    "+ Add Leg",
                                    className="rfq-link-btn",
                                    type="button",
                                ),
                            ],
                        ),
                        html.Div(
                            className="rfq-derivatives-leg",
                            children=[
                                html.Div(
                                    className="rfq-form-field rfq-leg-side",
                                    children=[
                                        html.Div("Side", className="rfq-form-label"),
                                        dmc.SegmentedControl(
                                            data=[
                                                {"value": "Buy", "label": "Buy"},
                                                {"value": "Sell", "label": "Sell"},
                                            ],
                                            value=None,
                                            className="rfq-segment",
                                            fullWidth=True,
                                            id="rfq-direction-derivatives",
                                        ),
                                    ],
                                ),
                                html.Div(
                                    className="rfq-form-field rfq-leg-strategy",
                                    children=[
                                        html.Div("Strategy", className="rfq-form-label"),
                                        dcc.Dropdown(
                                            className="rfq-input rfq-select",
                                            options=[
                                                {"label": "Call", "value": "Call"},
                                                {"label": "Put", "value": "Put"},
                                                {"label": "Call Spread", "value": "Call Spread"},
                                                {"label": "Put Spread", "value": "Put Spread"},
                                            ],
                                            value=None,
                                            clearable=False,
                                            maxHeight=420,
                                            id="rfq-strategy-derivatives",
                                        ),
                                    ],
                                ),
                                html.Div(
                                    className="rfq-form-field rfq-leg-solve-field",
                                    children=[
                                        html.Div("Strike", className="rfq-form-label"),
                                        dcc.Input(
                                            className="rfq-input",
                                            placeholder="Strike",
                                            type="number",
                                            id="rfq-strike-derivatives",
                                        ),
                                        html.Div(
                                            className="rfq-solve-option",
                                            children=[
                                                dcc.Checklist(
                                                    options=[{"label": "Solve", "value": "solve"}],
                                                    value=[],
                                                    id="rfq-strike-solve-derivatives",
                                                ),
                                            ],
                                        ),
                                    ],
                                ),
                                html.Div(
                                    className="rfq-form-field rfq-leg-solve-field rfq-leg-barrier",
                                    children=[
                                        html.Div("Barrier", className="rfq-form-label"),
                                        dcc.Input(
                                            className="rfq-input",
                                            placeholder="Barrier",
                                            type="number",
                                            id="rfq-barrier-derivatives",
                                        ),
                                        html.Div(
                                            className="rfq-solve-option",
                                            children=[
                                                dcc.Checklist(
                                                    options=[{"label": "Solve", "value": "solve"}],
                                                    value=[],
                                                    id="rfq-barrier-solve-derivatives",
                                                ),
                                            ],
                                        ),
                                    ],
                                ),
                                html.Div(
                                    className="rfq-form-field rfq-leg-barrier-type",
                                    children=[
                                        html.Div("Barrier Type", className="rfq-form-label"),
                                        dcc.Dropdown(
                                            className="rfq-input rfq-select",
                                            options=[
                                                {"label": "No Barrier", "value": "No Barrier"},
                                                {"label": "Up-and-Out", "value": "Up-and-Out"},
                                                {"label": "Down-and-Out", "value": "Down-and-Out"},
                                                {"label": "Up-and-In", "value": "Up-and-In"},
                                                {"label": "Down-and-In", "value": "Down-and-In"},
                                            ],
                                            value=None,
                                            clearable=False,
                                            maxHeight=420,
                                            id="rfq-barrier-type-derivatives",
                                        ),
                                    ],
                                ),
                            ],
                        ),
                    ],
                ),
                html.Div(
                    className="rfq-form-actions",
                    children=[
                        html.Button(
                            "Cancel",
                            className="rfq-secondary-btn",
                            id="rfq-cancel-derivatives",
                            type="button",
                        ),
                        html.Button(
                            "Create RFQ",
                            className="rfq-primary-btn",
                            type="button",
                            id="rfq-submit-derivatives",
                        ),
                    ],
                ),
            ],
        ),
        html.Div(
            className="rfq-table-card",
            children=[
                html.Div(
                    className="rfq-grid-toolbar",
                    children=[
                        derivatives_prototype_layout,
                        derivative_execution_layout(),
                        html.Div(
                            className="rfq-grid-toolbar-controls",
                            children=[
                                dmc.Switch(id="rfq-notices-enabled", label="Notifications", size="xs", checked=False,
                                           persistence=True, persistence_type="local", persisted_props=["checked"]),
                                html.Div(dmc.Switch(id="rfq-sound-enabled", label="Sound", size="xs", checked=False,
                                                    persistence=True, persistence_type="local", persisted_props=["checked"]),
                                         id="rfq-sound-control"),
                                html.Div([
                                    dmc.Switch(id="rfq-desktop-enabled", label="Desktop", size="xs", checked=False,
                                               persistence=True, persistence_type="local", persisted_props=["checked"]),
                                    html.Small(id="rfq-desktop-status", role="status"),
                                ], id="rfq-desktop-control"),
                                html.Button(
                                    "Copy Grid",
                                    id="rfq-copy-grid-btn",
                                    className="rfq-grid-copy-btn",
                                    type="button",
                                ),
                            ],
                        ),
                    ],
                ),
                dag.AgGrid(
                    id="rfq-grid",
                    className="ag-theme-alpine rfq-grid dp-grid rfq-bond-grid",
                    columnDefs=build_rfq_columns([]),
                    rowData=[],
                    getRowId="params.data.rfq_id",
                    defaultColDef={
                        "sortable": True,
                        "filter": False,
                        "resizable": False,
                        "editable": False,
                        "flex": 1,
                        "minWidth": 90,
                    },
                    dashGridOptions={
                        "rowHeight": 42,
                        "headerHeight": 32,
                        "groupHeaderHeight": 30,
                        "singleClickEdit": True,
                        "stopEditingWhenCellsLoseFocus": True,
                    },
                    dangerously_allow_code=True,
                    eventListeners={"modelUpdated": ["refreshRfqArchiveDividers(params)"]},
                    style={"height": "672px"},
                ),
                dmc.NotificationContainer(
                    id="rfq-notification-container",
                    position="top-right",
                    autoClose=5000,
                    zIndex=3000,
                ),
                html.Div(id="rfq-new-notices"),
                dcc.Store(id="rfq-archive-target"),
                dmc.Modal(id="rfq-archive-modal", opened=False, centered=True, size="min(480px, 94vw)", zIndex=2500,
                          title=html.Span([
                              html.Span(DashIconify(icon="tabler:archive", width=20), className="rfq-archive-icon",
                                        **{"aria-hidden": "true"}),
                              html.Span("Archive RFQ"),
                          ], className="rfq-archive-title"),
                          overlayProps={"color": "#152439", "backgroundOpacity": 0.28, "blur": 4},
                          classNames={"content": "rfq-archive-card", "header": "rfq-archive-header",
                                      "body": "rfq-archive-body"},
                          closeOnClickOutside=False, children=[
                              html.Strong(id="rfq-archive-warning", className="rfq-archive-request"),
                              html.Div([
                                  DashIconify(icon="tabler:alert-triangle", width=17, className="rfq-archive-caution-icon"),
                                  html.Span("The request will move to Archive. This action cannot be undone."),
                              ], className="rfq-archive-caution"),
                              html.P(id="rfq-archive-error", className="rfq-archive-error", role="alert"),
                              html.Div([
                                  html.Button("Cancel", id="rfq-archive-cancel", type="button", className="rfq-secondary-btn",
                                              **{"data-autofocus": "true"}),
                                  html.Button("Archive RFQ", id="rfq-archive-confirm", type="button",
                                              className="rfq-primary-btn rfq-archive-confirm"),
                              ], className="rfq-archive-actions"),
                          ]),
                dmc.Notification(
                    id="rfq-error-notification",
                    action="hide",
                    title="RFQ Error",
                    message="",
                    color="red",
                    autoClose=5000,
                ),
            ],
        ),
            ],
        ),
    ],
)


@callback(
    Output("rfq-auth-content", "style"),
    Output("rfq-auth-message", "children"),
    Output("rfq-auth-message", "style"),
    Output("rfq-live-interval", "disabled"),
    Input("current-user", "data"),
)
def toggle_rfq_auth_content(current_user):
    if current_profile(current_user, DATABASE_PATH):
        return {"display": "block"}, "", {"display": "none"}, False
    message = ("Your session has expired. Sign in again using the account bubble to view RFQs."
               if current_user else "Sign in using the account bubble to view RFQs.")
    return {"display": "none"}, message, {"display": "block"}, True


clientside_callback(
    """
    function (clicks, showActive) {
        if (!clicks) return window.dash_clientside.no_update;
        return [!showActive, showActive];
    }
    """,
    Output("rfq-active-switch", "checked"),
    Output("rfq-activity-btn", "aria-pressed"),
    Input("rfq-activity-btn", "n_clicks"),
    State("rfq-active-switch", "checked"),
    prevent_initial_call=True,
)

def register_rfq_ai_callback(asset_class):
    direct_fields = {} if asset_class in MULTI_TRADE_ASSETS else {
        name: component_id for name, component_id in RFQ_FIELDS[asset_class].items() if name != "requester"
    }
    reset_values = rfq_empty_form(asset_class, "")
    reset_outputs = [Output(component_id, "value", allow_duplicate=True) for component_id in direct_fields.values()]
    reset_outputs += [Output(f"rfq-ai-result-{asset_class}", "data", allow_duplicate=True),
                      Output(f"rfq-ai-status-{asset_class}", "children", allow_duplicate=True),
                      Output(f"rfq-ai-text-{asset_class}", "value")]
    reset_payload = [(["solve"] if reset_values[name] else []) if name in SOLVE_FIELDS else reset_values[name]
                     for name in direct_fields] + [None, ""]
    # Form settings remain in this page; shared JS callbacks use stable names.
    rfq_components()[f"rfq-ai-ui-config-{asset_class}"].data = {
        "counter": {"limit": RFQ_AI_MAX_CHARS, "className": "rfq-ai-count",
                    "limitClass": " rfq-ai-count-limit", "overClass": " rfq-ai-count-over"},
        "stages": {
            "idle": ["rfq-ai-panel", "rfq-fields-shell", "Describe your RFQ"],
            "running": ["rfq-ai-panel rfq-ai-running", "rfq-fields-shell", "Filling form…"],
            "review": ["rfq-ai-panel rfq-ai-complete", "rfq-fields-shell rfq-fields-review",
                       "Review trades below" if asset_class in MULTI_TRADE_ASSETS else "Review trade below"],
        },
        "reset": {"openedProp": f"rfq-form-{asset_class}.opened",
                  "applyProp": f"rfq-ai-apply-{asset_class}.n_clicks", "values": reset_payload},
    }
    config = State(f"rfq-ai-ui-config-{asset_class}", "data")
    clientside_callback(
        ClientsideFunction(namespace="formControls", function_name="countText"),
        Output(f"rfq-ai-count-{asset_class}", "children"),
        Output(f"rfq-ai-count-{asset_class}", "className"),
        Input(f"rfq-ai-text-{asset_class}", "value"), config,
    )
    # One callback owns presentation so runningOff cannot erase the review shading.
    clientside_callback(
        ClientsideFunction(namespace="formControls", function_name="presentAIState"),
        Output(f"rfq-ai-panel-{asset_class}", "className"),
        Output(f"rfq-fields-{asset_class}", "className"),
        Output(f"rfq-ai-stage-{asset_class}", "children"),
        Input(f"rfq-ai-result-{asset_class}", "data"),
        Input(f"rfq-ai-panel-{asset_class}", "aria-busy"), config,
    )
    # Opening clears the description too; Apply keeps it and replaces all trades.
    clientside_callback(
        ClientsideFunction(namespace="formControls", function_name="resetAIForm"), reset_outputs,
        Input(f"rfq-ai-apply-{asset_class}", "n_clicks"),
        Input(f"rfq-form-{asset_class}", "opened"), config, prevent_initial_call=True,
    )
    @callback(
        [Output(component_id, "value") for component_id in direct_fields.values()]
        + [Output(f"rfq-ai-result-{asset_class}", "data"),
           Output(f"rfq-ai-status-{asset_class}", "children")],
        Input(f"rfq-ai-apply-{asset_class}", "n_clicks"),
        [State(f"rfq-ai-text-{asset_class}", "value"),
         State("current-user", "data"), State(f"rfq-form-{asset_class}", "opened"),
         State("rfq-sovereign-assets", "data"), State("rfq-corporate-options", "data")],
        prevent_initial_call=True,
        running=[
            (Output(f"rfq-ai-panel-{asset_class}", "aria-busy"), "true", "false"),
            (Output(f"rfq-ai-text-{asset_class}", "disabled"), True, False),
            (Output(f"rfq-ai-apply-{asset_class}", "disabled"), True, False),
            (Output(f"rfq-fields-{asset_class}", "disabled"), True, False),
            (Output(f"rfq-submit-{asset_class}", "disabled"), True, False),
            (Output(f"rfq-cancel-{asset_class}", "disabled"), True, False),
            (Output(f"rfq-form-{asset_class}", "closeOnEscape"), False, True),
            (Output(f"rfq-form-{asset_class}", "closeOnClickOutside"), False, True),
            (Output(f"rfq-form-{asset_class}", "withCloseButton"), False, True),
        ],
    )
    def fill_rfq_form(_clicks, text, current_user, opened, sovereign_assets=None, corporate_options=None):
        profile = current_profile(current_user, DATABASE_PATH)
        if not opened or not profile:
            raise PreventUpdate
        username = profile["user"]
        fields = [] if asset_class in MULTI_TRADE_ASSETS else rfq_empty_form(asset_class, username)
        metadata = {}
        review = False
        alert_type = None
        try:
            draft = extract_rfq(asset_class, text, username, sovereign_assets=sovereign_assets, corporate_options=corporate_options)
            fields, metadata = draft.fields, draft.metadata
            trade_fields = fields if asset_class in MULTI_TRADE_ASSETS else [fields]
            review = draft.relevant and not draft.ambiguous and any(
                value not in (None, "") for trade in trade_fields for name, value in trade.items()
                if name != "requester" and name not in SOLVE_FIELDS
            )
            if draft.ambiguous:
                alert_type = "ConflictingRFQs"
                status = html.Span(
                    ("Conflicting details were found within a trade. The form was reset. Clarify each trade and parse again."
                     if asset_class in MULTI_TRADE_ASSETS else
                     "Several RFQs or conflicting details were found. The form was reset. Describe one complete trade and apply again."),
                    className="rfq-ai-needs-details",
                )
            elif not draft.relevant:
                alert_type = "UnrelatedRequest"
                status = html.Span(
                    f"Describe {asset_class} trades with security, side, and size. The form was reset."
                    if asset_class in MULTI_TRADE_ASSETS else
                    "Describe one RFQ: security, side, size, and any pricing details. The form was reset.",
                    className="rfq-ai-needs-details",
                )
            elif draft.missing_fields:
                alert_type = "MissingRFQDetails"
                status = html.Div([
                    html.Strong("Please specify the following details:"),
                    html.Ul([
                        html.Li(f"Trade {item['trade']}: " + ", ".join(FIELD_LABELS[name] for name in item["fields"]))
                        for item in draft.missing_fields
                    ] if asset_class in MULTI_TRADE_ASSETS else [html.Li(FIELD_LABELS[name]) for name in draft.missing_fields]),
                    html.Span("Complete the highlighted trades manually, or include the missing details and parse again. Each run starts fresh."
                              if asset_class in MULTI_TRADE_ASSETS else
                              "Include them in a complete RFQ description and apply again. Each run starts fresh."),
                ], className="rfq-ai-needs-details")
            else:
                status = html.Span(
                    (f"{len(fields)} trade(s) parsed. Review each trade, then select Create RFQs."
                     if asset_class in MULTI_TRADE_ASSETS else
                     "Fields applied. Review the trade details below, then select Create RFQ."), className="rfq-ai-success",
                )
        except AIConfigurationError as exc:
            logger.warning("RFQ AI configuration: %s", exc)
            status = html.Span("AI assistance is unavailable. The form was reset; you can fill it manually.", className="rfq-ai-error")
        except (AIError, sqlite3.Error, LookupError) as exc:
            logger.warning("RFQ AI request failed (%s)", type(exc).__name__)
            message = str(exc) if isinstance(exc, AIError) else "AI assistance is temporarily unavailable. Please try again."
            status = html.Span(message + " The form was reset.", className="rfq-ai-error")
        if alert_type and metadata.get("log_id"):
            try:
                AIRequestLog(DATABASE_PATH).mark_invalid(
                    metadata["log_id"], error_type=alert_type, message=rfq_alert_text(status),
                )
            except sqlite3.Error:
                logger.error("Unable to update AI request validation status.")
        result = {"trades" if asset_class in MULTI_TRADE_ASSETS else "fields": fields,
                  "metadata": metadata, "review": review, "request_id": uuid4().hex}
        values = [(["solve"] if fields[name] else []) if name in SOLVE_FIELDS else fields[name] for name in direct_fields]
        return values + [result, status]


for _asset_class in RFQ_FIELDS:
    register_rfq_ai_callback(_asset_class)


@callback(
    Output("rfq-form-sovereign", "opened"),
    Output("rfq-form-corporate", "opened"),
    Output("rfq-form-derivatives", "opened"),
    Input("rfq-create-btn", "n_clicks"),
    Input("rfq-cancel-sovereign", "n_clicks"),
    Input("rfq-cancel-corporate", "n_clicks"),
    Input("rfq-cancel-derivatives", "n_clicks"),
    Input("rfq-tabs", "value"),
    Input("rfq-refresh", "data"),
    Input("current-user", "data"),
)
def toggle_rfq_form(
    create_clicks,
    cancel_sovereign,
    cancel_corporate,
    cancel_derivatives,
    active_tab,
    refresh_value,
    current_user,
):
    # Only a successful submission changes rfq-refresh; validation errors
    # leave the modal open with the user's inputs intact.
    if ctx.triggered_id == "rfq-create-btn" and current_user and current_user.get("user"):
        return tuple(active_tab == tab for tab in ("sovereign", "corporate")) + (False,)
    return False, False, False


@callback(
    Output({"type": "rfq-corporate-security-text-wrap", "trade": MATCH}, "style"),
    Output({"type": "rfq-corporate-security-dropdown-wrap", "trade": MATCH}, "style"),
    Input(corporate_field_id("bond_type", MATCH), "value"),
)
def toggle_corporate_security_input(bond_type):
    if bond_type == "Banking Instruments":
        return {"display": "block"}, {"display": "none"}
    return {"display": "none"}, {"display": "block"}


@callback(
    Output("rfq-requester-derivatives", "value"),
    Input("current-user", "data"),
)
def set_rfq_requester(current_user):
    username = (current_user or {}).get("user") or ""
    return username


@callback(
    Output("rfq-sovereign-assets", "data"),
    Input("rfq-form-sovereign", "opened"),
)
def refresh_sovereign_assets(opened):
    assets = load_sovereign_assets() if opened else []
    return assets


@callback(
    Output(sovereign_field_id("maturity", MATCH), "options"),
    Output(sovereign_field_id("maturity", MATCH), "value"),
    Input(sovereign_field_id("bond_name", MATCH), "value"),
    State("rfq-sovereign-assets", "data"),
    State(sovereign_field_id("maturity", MATCH), "value"),
)
def update_sovereign_maturity_dropdown(bond_name, assets, current_value):
    _, maturities = sovereign_form_options(assets)
    options = maturities.get(bond_name, [])
    if not options:
        return [], None
    valid_values = {item["value"] for item in options}
    if current_value in valid_values:
        return options, current_value
    return options, None


def collect_rfq_trades(field_ids, field_values):
    """Read live controls by stable row identity, preserving the visible order."""
    trades = {}
    for field_id, value in zip(field_ids or [], field_values or []):
        trade = trades.setdefault(field_id["trade"], {})
        trade[field_id["field"]] = value
    return trades


@callback(
    Output("rfq-sovereign-trades", "children"),
    Input("rfq-sovereign-add", "n_clicks"),
    Input({"type": "rfq-sovereign-remove", "trade": ALL}, "n_clicks"),
    Input("rfq-form-sovereign", "opened"),
    Input("rfq-sovereign-assets", "data"),
    Input("rfq-ai-result-sovereign", "data"),
    Input("rfq-ai-apply-sovereign", "n_clicks"),
    Input("current-user", "data"),
    State(sovereign_field_id(ALL, ALL), "id"),
    State(sovereign_field_id(ALL, ALL), "value"),
    prevent_initial_call=True,
)
def manage_sovereign_trades(_add, _remove, opened, assets, ai_result, _apply, current_user, field_ids, field_values):
    return manage_rfq_trade_blocks("sovereign", _add, _remove, opened, assets, ai_result, _apply,
                                   current_user, field_ids, field_values)


@callback(
    Output("rfq-corporate-options", "data"),
    Input("rfq-form-corporate", "opened"),
)
def refresh_corporate_options(opened):
    return load_corporate_security_options() if opened else []


@callback(
    Output("rfq-corporate-trades", "children"),
    Input("rfq-corporate-add", "n_clicks"),
    Input({"type": "rfq-corporate-remove", "trade": ALL}, "n_clicks"),
    Input("rfq-form-corporate", "opened"),
    Input("rfq-corporate-options", "data"),
    Input("rfq-ai-result-corporate", "data"),
    Input("rfq-ai-apply-corporate", "n_clicks"),
    Input("current-user", "data"),
    State(corporate_field_id(ALL, ALL), "id"),
    State(corporate_field_id(ALL, ALL), "value"),
    prevent_initial_call=True,
)
def manage_corporate_trades(_add, _remove, opened, options, ai_result, _apply, current_user, field_ids, field_values):
    return manage_rfq_trade_blocks("corporate", _add, _remove, opened, options, ai_result, _apply,
                                   current_user, field_ids, field_values)


def manage_rfq_trade_blocks(asset_class, _add, _remove, opened, assets, ai_result, _apply,
                            current_user, field_ids, field_values):
    builder = sovereign_trade_block if asset_class == "sovereign" else corporate_trade_block
    trigger = ctx.triggered_id
    # Apply also changes the result store downstream. Dash can batch both events,
    # with Apply (or a newly mounted remove button) first in triggered_id.
    # Always render the new result instead of resetting or ignoring that batch.
    if f"rfq-ai-result-{asset_class}.data" in ctx.triggered_prop_ids:
        trigger = f"rfq-ai-result-{asset_class}"
    if trigger is None:
        raise PreventUpdate
    if isinstance(trigger, dict):
        # Newly mounted remove buttons also trigger ALL. Only genuine clicks remove a row.
        clicked = any(_remove or [])
        if not clicked or not isinstance(trigger.get("trade"), str):
            raise PreventUpdate
    if not opened:
        return [builder(uuid4().hex)]
    username = (current_user or {}).get("user") or ""
    if trigger == f"rfq-ai-result-{asset_class}":
        trades = {uuid4().hex: fields for fields in (ai_result or {}).get("trades", [])}
    elif trigger == f"rfq-{asset_class}-add" or isinstance(trigger, dict):
        trades = collect_rfq_trades(field_ids, field_values)
        if isinstance(trigger, dict):
            trades.pop(trigger["trade"], None)
        else:
            trades[uuid4().hex] = {}
    else:
        # Opening, applying AI, and a fresh catalog always start with a blank trade.
        trades = {}
    if not trades:
        trades = {uuid4().hex: {}}
    return [builder(trade_id, fields, assets, username, number)
            for number, (trade_id, fields) in enumerate(trades.items(), 1)]


@callback(
    Output("rfq-grid", "rowData"),
    Output("rfq-grid", "columnDefs"),
    Input("rfq-tabs", "value"),
    Input("rfq-refresh", "data"),
    Input("rfq-active-switch", "checked"),
    Input("current-user", "data"),
    Input("dp-makers", "value"),
    Input("dp-saved-records", "data"),
    Input("ex-grid-statuses", "data"),
    State("rfq-grid", "rowData"),
)
def switch_rfq_tab(active_tab, _refresh, show_active, current_user=None, selected_makers=None, saved_records=None, execution_statuses=None, current_rows=None):
    if ctx.triggered_id == "ex-grid-statuses" and active_tab != "derivatives":
        raise PreventUpdate
    rows, columns = load_rfq_grid_view(active_tab, show_active, current_user, saved_records, selected_makers, execution_statuses=execution_statuses)
    if active_tab == "derivatives" and ctx.triggered_id == "ex-grid-statuses" and current_rows is not None:
        if [r["rfq_id"] for r in rows] == [r["rfq_id"] for r in current_rows]:
            patch = Patch()
            changed = False
            for i, row in enumerate(rows):
                for key, value in row.items():
                    if current_rows[i].get(key) != value:
                        patch[i][key] = value
                        changed = True
            return patch if changed else no_update, no_update
    return rows, columns


@callback(Output("dp-makers", "options"), Output("dp-makers", "value"),
          Input("rfq-tabs", "value"), Input("current-user", "data"), Input("rfq-refresh", "data"),
          State("dp-makers", "options"), State("dp-makers", "value"))
def refresh_derivative_makers(tab, user, _refresh, old_options, selection):
    if tab != "derivatives":
        raise PreventUpdate
    options = load_counterparties("Derivative") if current_profile(user, DATABASE_PATH) else []
    if options == old_options:
        raise PreventUpdate
    selected = set(selection or []) | (set(options) - set(old_options or []))
    return options, [maker for maker in options if maker in selected]


def load_rfq_grid_view(active_tab, show_active, current_user=None, saved_records=None, selected_makers=None, execution_statuses=None):
    """Use the same authenticated view for local actions and live updates."""
    profile = current_profile(current_user, DATABASE_PATH)
    if not profile:
        return [], build_rfq_columns([])
    if active_tab == "derivatives":
        # Only configured derivative counterparties can be displayed as quote columns.
        makers = load_counterparties("Derivative")
        if selected_makers is not None:
            selected = set(selected_makers)
            makers = [maker for maker in makers if maker in selected]
        rows, columns = show_derivatives_grid(saved_records or [], bool(show_active), makers, profile, execution_statuses)
        return rows, columns
    rfq_class = RFQ_CLASSES.get(active_tab, RFQ_CLASSES["sovereign"])
    counterparties = load_counterparties(rfq_class)
    best_only = has_gwm_access(profile.get("role")) and active_tab in MULTI_TRADE_ASSETS
    rows = load_rfq_rows(rfq_class, counterparties, show_active=bool(show_active), best_only=best_only)
    columns = build_rfq_columns(
        counterparties, best_only=best_only,
        mkt_color_only=has_gwm_access(profile.get("role")),
        show_active=bool(show_active), corporate=active_tab == "corporate",
    )
    return rows, columns


def load_rfq_metrics(tab, now):
    # An offset-aware timestamp can fall on a different calendar date in São Paulo.
    cutoff = (now.date() - timedelta(days=1)).isoformat()
    with closing(sqlite3.connect(DATABASE_PATH)) as conn:
        rows = conn.execute(
            """
            SELECT FL_ACTIVE, DT_INPUT, STR_RESPONSE
            FROM RFQ
            WHERE CLASS = ? AND (? = 0 OR TYPE = 'Mkt Color')
              AND (FL_ACTIVE = 1 OR DT_INPUT >= ?)
            """,
            (RFQ_CLASSES[tab], tab == "derivatives", cutoff),
        ).fetchall()

    records = []
    for active, created, payload in rows:
        if tab == "derivatives":
            quotes = display_quotes(response_entries(payload))
        else:
            quotes = {}
            for index, entry in enumerate(_parse_response(payload)):
                broker = entry.get("broker name")
                value = entry.get("broker_response")
                if broker and str(broker).strip() and value is not None and str(value).strip() not in ("", "--"):
                    quotes[index] = {"value": value, "received_at": entry.get("timestamp")}
        closed = not active or (tab == "derivatives" and rfq_local_date(created) != now.date())
        records.append({"closed": closed, "created_at": created, "quotes": quotes})
    return overview_metrics(records, now)


@callback(
    Output("rfq-metrics", "children"),
    Output("rfq-metrics-summary", "data"),
    Input("rfq-tabs", "value"),
    Input("current-user", "data"),
    Input("rfq-refresh", "data"),
    Input("dp-create-status", "children"),
    Input("dp-quote-revision", "data"),
    Input("rfq-live-interval", "n_intervals"),
    State("rfq-metrics-summary", "data"),
)
def refresh_rfq_metrics(tab, user, _refresh, _derivative_created, _quote_revision, _tick, previous):
    if tab not in RFQ_CLASSES or not current_profile(user, DATABASE_PATH):
        return [], None
    try:
        metrics = load_rfq_metrics(tab, datetime.now(LOCAL_TZ))
    except sqlite3.Error:
        logger.exception("Could not load RFQ metrics")
        return [], None
    if metrics == previous:
        raise PreventUpdate

    seconds = metrics["avg_quote_seconds"]
    average = "—"
    if seconds is not None:
        minutes, seconds = divmod(round(seconds), 60)
        average = f"{minutes}m {seconds:02d}s" if minutes else f"{seconds}s"

    stats = [
        ("tabler:inbox", "Active RFQs", metrics["active"], "Open RFQs for this asset class."),
        ("tabler:calendar-event", "Today's RFQs", metrics["daily"], "RFQs created today in São Paulo time."),
        ("tabler:stopwatch", "Avg. Quote Time", average, "Average time to the first timed quote for RFQs created today."),
        ("tabler:alert-circle", "Pending Attention", metrics["pending"], "Open RFQs without a quote."),
    ]
    cards = [
        html.Div(
            [
                html.Span(label, className="rfq-metric-label"),
                html.Strong(value, className="rfq-metric-value"),
                html.Span(
                    DashIconify(icon=icon, width=15),
                    className="rfq-metric-icon",
                    **{"aria-hidden": "true"},
                ),
            ],
            className="rfq-metric",
            title=hint,
        )
        for icon, label, value, hint in stats
    ]
    return cards, metrics


@callback(
    Output("rfq-live-snapshot", "data"),
    Input("rfq-live-interval", "n_intervals"),
    State("rfq-tabs", "value"),
    State("rfq-active-switch", "checked"),
    State("current-user", "data"),
    State("rfq-refresh", "data"),
    State("rfq-grid", "rowData"),
    State("rfq-grid", "columnDefs"),
    State("rfq-grid", "cellValueChanged"),
    prevent_initial_call=True,
)
def poll_rfq_grid(tick, active_tab, show_active, current_user, refresh, current_rows, current_columns, edit_event):
    if active_tab == "derivatives":
        raise PreventUpdate
    rows, columns = load_rfq_grid_view(active_tab, show_active, current_user)
    if rows == current_rows and columns == current_columns:
        raise PreventUpdate
    return {
        "tick": tick, "rows": rows, "columns": columns,
        "view": [active_tab, bool(show_active), current_user, refresh, edit_event],
    }


clientside_callback(
    ClientsideFunction(namespace="rfq", function_name="applyLiveSnapshot"),
    Output("rfq-grid", "rowData", allow_duplicate=True),
    Output("rfq-grid", "columnDefs", allow_duplicate=True),
    Input("rfq-live-snapshot", "data"),
    State("rfq-tabs", "value"),
    State("rfq-active-switch", "checked"),
    State("current-user", "data"),
    State("rfq-refresh", "data"),
    State("rfq-grid", "cellValueChanged"),
    State("rfq-grid", "rowData"),
    State("rfq-grid", "columnDefs"),
    prevent_initial_call=True,
)


@callback(Output("rfq-notice-cursor", "data"), Output("rfq-toast-events", "data"),
          Output("rfq-notice-beep", "data"), Output("rfq-desktop-events", "data"), Input("rfq-live-interval", "n_intervals"),
          Input("rfq-notices-enabled", "checked"), Input("rfq-sound-enabled", "checked"),
          Input("rfq-desktop-enabled", "checked"),
          Input("current-user", "data"), State("rfq-notice-cursor", "data"), prevent_initial_call=True)
def poll_new_rfqs(_tick, notices, sound, desktop, user, cursor):
    profile = current_profile(user, DATABASE_PATH) if notices or sound or desktop else None
    if not profile:
        if cursor is None:
            raise PreventUpdate
        return None, [], no_update, no_update
    identity = profile.get("key_id") or profile["user"]
    now = datetime.now(LOCAL_TZ)
    cutoff = (now.date() - timedelta(days=1)).isoformat()
    try:
        with closing(sqlite3.connect(DATABASE_PATH, timeout=10)) as conn, conn:
            conn.row_factory = sqlite3.Row
            due = conn.execute("""
                SELECT RFQ_ID FROM RFQ
                WHERE RFQ_DEADLINE IS NOT NULL AND julianday(RFQ_DEADLINE) <= julianday(?)
                  AND julianday(RFQ_DEADLINE) >= julianday(?)
                  AND NOT EXISTS (SELECT 1 FROM RFQ_NOTIFICATION_EVENT AS n WHERE n.RFQ_ID=RFQ.RFQ_ID AND n.EVENT='best')
            """, (now.isoformat(), cutoff)).fetchall()
            for row in due:
                capture_quote_notices(conn, row["RFQ_ID"], now)
            milestones = conn.execute("""
                SELECT n.EVENT, n.PAYLOAD, r.* FROM RFQ_NOTIFICATION_EVENT AS n JOIN RFQ AS r ON r.RFQ_ID=n.RFQ_ID
                WHERE julianday(n.CREATED) >= julianday(?)
                ORDER BY julianday(n.CREATED), n.RFQ_ID,
                         CASE n.EVENT WHEN 'new' THEN 0 WHEN 'first' THEN 1 ELSE 2 END
            """, (cutoff,)).fetchall()
            executions = conn.execute("""
                SELECT RFQ.*, TRADES_OPC.EVENTS_JSON FROM TRADES_OPC JOIN RFQ USING (RFQ_ID)
            """).fetchall()
    except sqlite3.Error:
        logger.exception("Could not check for new RFQ alerts")
        raise PreventUpdate
    # Keys identify saved milestones independently of grid ordering or RFQ ID reservation.
    events = [new_notice(row) if row["EVENT"] == "new" else {**json.loads(row["PAYLOAD"]), "button": "Open RFQ"}
              for row in milestones]
    since = datetime.combine(date.fromisoformat(cutoff), datetime.min.time(), tzinfo=LOCAL_TZ)
    for row in executions:
        events.extend(execution_notices(row, json.loads(row["EVENTS_JSON"]), since))
    keys = sorted({event["key"] for event in events})
    next_cursor = {"user": identity, "ids": keys}
    if not cursor or cursor["user"] != identity:
        return next_cursor, no_update, no_update, no_update
    if next_cursor == cursor:
        raise PreventUpdate
    seen = set(cursor["ids"])
    fresh = [event for event in events if event["key"] not in seen]
    icons = {"new": "inbox-plus", "first": "message-circle", "best": "circle-check",
             "accounts": "user-plus", "cross": "arrows-exchange"}
    cards = [
        dmc.Notification(
            id=f"rfq-new-notice-{event['key']}", action="show", autoClose=16000,
            title=html.Div([html.Small("Kratos", className="rfq-notice-brand"),
                            html.Div(event["title"].removeprefix("Action Required · "))]), className="rfq-new-toast",
            icon=html.Div([
                html.Span(DashIconify(icon=f"tabler:{icons[event['kind']]}", width=17), className="rfq-notice-event-icon"),
                html.Span(f"#{event['label']}", className="rfq-notice-id", title=f"RFQ {event['label']}"),
            ], className="rfq-notice-identity"),
            classNames={"icon": "rfq-notice-icon-slot"},
            color="orange" if event["title"].startswith("Action Required") else "blue",
            message=html.Div([
                html.Span("Action Required", className="rfq-notice-action") if event["title"].startswith("Action Required") else None,
                html.Div([
                    html.Div(line.removeprefix(f"RFQ #{event['label']} · "),
                             className="rfq-notice-best" if line.startswith("BEST · ") else "")
                    for line in event["body"].splitlines() if line != f"RFQ #{event['label']}"
                ], className="rfq-notice-body"),
                html.A(event["button"], href="#rfq-grid", className="rfq-notice-link", **{
                    "data-rfq-id": str(event["id"]), "data-rfq-kind": event["kind"],
                    "data-rfq-broker": event["broker"] or "", "data-rfq-key": event["key"],
                }),
            ]),
        ).to_plotly_json()
        for event in fresh
    ] if notices and fresh else no_update
    return next_cursor, cards, [event["key"] for event in fresh] if sound and fresh else no_update, fresh if desktop and fresh else no_update


@callback(Output("rfq-tabs", "value"), Output("rfq-active-switch", "checked", allow_duplicate=True),
          Output("rfq-activity-btn", "aria-pressed", allow_duplicate=True), Output("dp-search", "value"),
          Output("rfq-notice-target", "data"), Input("rfq-notice-click", "data"),
          Input("rfq-notice-location", "search"), Input("current-user", "data"), prevent_initial_call="initial_duplicate")
def navigate_to_new_rfq(click, search, user):
    if ctx.triggered_id != "rfq-notice-click":
        from urllib.parse import parse_qs

        params = parse_qs((search or "").lstrip("?"))
        identifier = params.get("notice", [""])[0]
        if not identifier.isdecimal():
            raise PreventUpdate
        click = {"id": int(identifier), "kind": params.get("kind", ["new"])[0],
                 "broker": params.get("broker", [""])[0], "key": params.get("notice_key", [""])[0],
                 "at": datetime.now(LOCAL_TZ).isoformat()}
    identifier = (click or {}).get("id")
    if type(identifier) is not int or not current_profile(user, DATABASE_PATH):
        raise PreventUpdate
    with closing(sqlite3.connect(DATABASE_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM RFQ WHERE RFQ_ID=?", (identifier,)).fetchone()
        tabs = {asset_class: tab for tab, asset_class in RFQ_CLASSES.items()}
        if not row or row["CLASS"] not in tabs or (row["CLASS"] == "Derivatives" and row["TYPE"] != "Mkt Color"):
            raise PreventUpdate
        tab = tabs[row["CLASS"]]
        active = bool(row["FL_ACTIVE"]) and (tab != "derivatives" or rfq_local_date(row["DT_INPUT"]) == datetime.now(LOCAL_TZ).date())
    return tab, active, not active, "", {**click, "tab": tab, "active": active}


clientside_callback(ClientsideFunction("rfq", "playNewRfqSound"), Output("rfq-notice-audio-result", "data"),
                    Input("rfq-notice-beep", "data"), State("rfq-sound-enabled", "checked"),
                    prevent_initial_call=True)
clientside_callback(ClientsideFunction("rfq", "showDesktopRfqNotices"), Output("rfq-desktop-result", "data"),
                    Input("rfq-desktop-events", "data"), State("rfq-desktop-enabled", "checked"),
                    prevent_initial_call=True)
clientside_callback(ClientsideFunction("rfq", "showRfqToasts"), Output("rfq-new-notices", "children"),
                    Input("rfq-toast-events", "data"), State("rfq-notices-enabled", "checked"),
                    prevent_initial_call=True)
clientside_callback("function () { return [null, null]; }",
                    Output("rfq-deadline-sovereign", "value"), Output("rfq-deadline-corporate", "value"),
                    Input("rfq-create-btn", "n_clicks"), prevent_initial_call=True)
clientside_callback(ClientsideFunction("rfq", "focusNewRfq"), Output("rfq-notice-focused", "data"),
                    Input("rfq-notice-target", "data"), Input("rfq-grid", "rowData"),
                    State("rfq-tabs", "value"), State("rfq-active-switch", "checked"),
                    State("rfq-notice-focused", "data"), prevent_initial_call=True)


def rfq_batch_errors(asset_class, errors):
    notifications = []
    for message in errors:
        notifications.append({
            "id": f"rfq-submit-error-{uuid4().hex}", "action": "show",
            "title": f"{asset_class.title()} RFQ Error", "message": message, "color": "red",
            "autoClose": 7000, "withCloseButton": True, "position": "top-right",
        })
    return no_update, notifications


def submit_sovereign_batch(field_ids, field_values, assets, current_user, refresh_value, deadline=None):
    return submit_fixed_income_batch("sovereign", field_ids, field_values, assets, current_user, refresh_value, deadline)


def submit_fixed_income_batch(asset_class, field_ids, field_values, assets, current_user, refresh_value, deadline=None):
    """Validate every live block before inserting the entire batch atomically."""
    username = (current_profile(current_user, DATABASE_PATH) or {}).get("user") or ""
    if not username:
        return rfq_batch_errors(asset_class, ["Sign in before creating RFQs."])
    try:
        deadline = deadline_value(deadline)
    except ValueError as error:
        return rfq_batch_errors(asset_class, [str(error)])
    trades = collect_rfq_trades(field_ids, field_values)
    if not trades:
        return rfq_batch_errors(asset_class, ["Add at least one trade before creating RFQs."])
    if assets is None:
        assets = load_sovereign_assets() if asset_class == "sovereign" else load_corporate_security_options()
    contract = rfq_json_contract(asset_class, username, **{
        "sovereign_assets" if asset_class == "sovereign" else "corporate_options": assets,
    })
    specs = rfq_field_schema(contract)
    securities = {asset["security"]: asset for asset in assets} if asset_class == "sovereign" else {}
    maturity_cache = {}
    errors, records = [], []
    dt_input = datetime.now().isoformat(timespec="minutes")
    for number, fields in enumerate(trades.values(), 1):
        fields = dict(fields)
        if asset_class == "corporate":
            inactive = "security" if fields.get("bond_type") == "Banking Instruments" else "security_text"
            fields[inactive] = None
        messages = [f"Please fill {FIELD_LABELS[name]}." for name in rfq_missing_fields(asset_class, fields)]
        for name, spec in specs.items():
            if name == "requester":
                continue
            value = fields.get(name)
            if value in (None, ""):
                continue
            if "enum" in spec and value not in spec["enum"]:
                messages.append(f"Select a valid {FIELD_LABELS[name]}.")
            kind = contract["field_definitions"][name]["type"]
            if kind in ("integer", "number"):
                parsed = _parse_quantity(value) if kind == "integer" else _parse_number(value)
                if parsed is None or parsed <= 0:
                    messages.append(f"Enter a positive {'whole number' if kind == 'integer' else 'number'} for {FIELD_LABELS[name]}.")
        if asset_class == "sovereign":
            security = securities.get(fields.get("maturity"))
            if security and security["asset_class"] != fields.get("bond_name"):
                messages.append("Select a maturity belonging to this bond type.")
            security_name = fields.get("maturity")
            maturity = security["maturity"] if security else None
        elif fields.get("bond_type") == "Banking Instruments":
            security_name = str(fields.get("security_text") or "").strip()
            maturity = None
            if not security_name and "security_text" not in rfq_missing_fields(asset_class, fields):
                messages.append("Please fill banking instrument description.")
        else:
            security_name = fields.get("security")
            if security_name and security_name in specs["security"]["enum"]:
                if security_name not in maturity_cache:
                    maturity_cache[security_name] = load_security_maturity(security_name)
                maturity = maturity_cache[security_name]
            else:
                maturity = None
        for message in dict.fromkeys(messages):
            errors.append(f"Trade {number}: {message}")
        records.append((
            dt_input, username, username, "Sovereign Bond" if asset_class == "sovereign" else "Corporate Bond", fields.get("direction"),
            FIXED_INCOME_QUOTE_TYPE, security_name, maturity,
            _parse_quantity(fields.get("quantity")), _parse_number(fields.get("volume")),
            _parse_number(fields.get("yield_limit")), None, 1, deadline,
        ))
    if errors:
        return rfq_batch_errors(asset_class, errors)
    try:
        with closing(sqlite3.connect(DATABASE_PATH)) as conn, conn:
            conn.executemany('''INSERT INTO RFQ (
                DT_INPUT, USR_INPUT, REQUESTER, CLASS, DIRECTION, TYPE, SEC_NAME,
                DT_MATURITY, QTY, VOLUME, "LIMIT", STR_RESPONSE, FL_ACTIVE, RFQ_DEADLINE
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''', records)
    except sqlite3.Error:
        return rfq_batch_errors(asset_class, ["Unable to create RFQs. No trades were saved. Try again."])
    return (refresh_value or 0) + 1, no_update


@callback(
    Output("rfq-refresh", "data", allow_duplicate=True),
    Output("rfq-notification-container", "sendNotifications", allow_duplicate=True),
    Input("rfq-submit-sovereign", "n_clicks"),
    Input("rfq-submit-corporate", "n_clicks"),
    Input("rfq-submit-derivatives", "n_clicks"),
    State(sovereign_field_id(ALL, ALL), "id"),
    State(sovereign_field_id(ALL, ALL), "value"),
    State("rfq-sovereign-assets", "data"),
    State(corporate_field_id(ALL, ALL), "id"),
    State(corporate_field_id(ALL, ALL), "value"),
    State("rfq-corporate-options", "data"),
    State("rfq-direction-derivatives", "value"),
    State("rfq-quote-type-derivatives", "value"),
    State("rfq-bond-name-derivatives", "value"),
    State("rfq-maturity-derivatives", "value"),
    State("rfq-maturity-unit-derivatives", "value"),
    State("rfq-qty-derivatives", "value"),
    State("rfq-volume-derivatives", "value"),
    State("rfq-limit-derivatives", "value"),
    State("rfq-strategy-derivatives", "value"),
    State("rfq-strike-derivatives", "value"),
    State("rfq-strike-solve-derivatives", "value"),
    State("rfq-barrier-derivatives", "value"),
    State("rfq-barrier-solve-derivatives", "value"),
    State("rfq-barrier-type-derivatives", "value"),
    State("rfq-deadline-sovereign", "value"), State("rfq-deadline-corporate", "value"),
    State("current-user", "data"),
    State("rfq-refresh", "data"),
    prevent_initial_call=True,
)
def submit_rfq(
    sovereign_clicks,
    corporate_clicks,
    derivatives_clicks,
    sovereign_field_ids,
    sovereign_field_values,
    sovereign_assets,
    corporate_field_ids,
    corporate_field_values,
    corporate_options,
    direction_derivatives,
    quote_type_derivatives,
    bond_name_derivatives,
    maturity_derivatives,
    maturity_unit_derivatives,
    qty_derivatives,
    volume_derivatives,
    limit_derivatives,
    strategy_derivatives,
    strike_derivatives,
    strike_solve_derivatives,
    barrier_derivatives,
    barrier_solve_derivatives,
    barrier_type_derivatives,
    sovereign_deadline,
    corporate_deadline,
    current_user,
    refresh_value,
):
    if not ctx.triggered_id:
        raise PreventUpdate

    if ctx.triggered_id == "rfq-submit-sovereign":
        return submit_sovereign_batch(sovereign_field_ids, sovereign_field_values, sovereign_assets,
                                      current_user, refresh_value, sovereign_deadline)
    elif ctx.triggered_id == "rfq-submit-corporate":
        return submit_fixed_income_batch("corporate", corporate_field_ids, corporate_field_values, corporate_options,
                                         current_user, refresh_value, corporate_deadline)
    elif ctx.triggered_id == "rfq-submit-derivatives":
        asset_class = "Derivatives"
        direction = direction_derivatives
        quote_type = quote_type_derivatives
        bond_name = bond_name_derivatives
        tenor = _parse_number(maturity_derivatives)
        maturity = f"{tenor:g}{maturity_unit_derivatives}" if tenor is not None else None
        qty = qty_derivatives
        volume = volume_derivatives
        limit_value = limit_derivatives
    else:
        raise PreventUpdate

    security_text = str(bond_name).strip() if bond_name is not None else ""
    maturity_text = str(maturity).strip() if maturity not in (None, "") else ""
    requester = (current_profile(current_user, DATABASE_PATH) or {}).get("user") or ""
    qty_text = str(qty).strip() if qty not in (None, "") else ""
    volume_text = str(volume).strip() if volume not in (None, "") else ""
    limit_text = str(limit_value).strip() if limit_value not in (None, "") else ""

    qty_parsed = _parse_quantity(qty)
    volume_parsed = _parse_number(volume)
    limit_parsed = _parse_number(limit_value)

    validation_errors = []

    if not security_text:
        validation_errors.append("Security must be filled.")

    if not requester:
        validation_errors.append("Sign in before creating an RFQ.")

    form_class = {"Sovereign Bond": "sovereign", "Corporate Bond": "corporate", "Derivatives": "derivatives"}[asset_class]
    form_values = {
        "direction": direction, "quote_type": quote_type,
        "quantity": qty_text or None, "volume": volume_text or None, "yield_limit": limit_value,
    }
    form_values.update(
        security=bond_name_derivatives, maturity=maturity_derivatives,
        maturity_unit=maturity_unit_derivatives, premium=limit_derivatives,
        strategy=strategy_derivatives, strike=strike_derivatives,
        strike_solve="solve" in (strike_solve_derivatives or []),
        barrier=barrier_derivatives, barrier_solve="solve" in (barrier_solve_derivatives or []),
        barrier_type=barrier_type_derivatives,
    )
    for field in rfq_missing_fields(form_class, form_values):
        validation_errors.append(f"Please fill {FIELD_LABELS[field]}.")
    contract = rfq_json_contract(form_class, requester, sovereign_assets=sovereign_assets)
    for field, spec in rfq_field_schema(contract).items():
        value = form_values.get(field)
        if field != "requester" and value not in (None, "") and "enum" in spec and value not in spec["enum"]:
            validation_errors.append(f"Select a valid {FIELD_LABELS[field]}.")
        field_type = contract["field_definitions"][field]["type"]
        if value not in (None, "") and field_type in ("number", "integer"):
            parsed = _parse_quantity(value) if field_type == "integer" else _parse_number(value)
            if parsed is None or parsed <= 0:
                validation_errors.append(f"Enter a positive {'whole number' if field_type == 'integer' else 'number'} for {FIELD_LABELS[field]}.")

    if asset_class in ("Sovereign Bond", "Derivatives") and not maturity_text:
        validation_errors.append("Maturity date must be selected.")

    if asset_class == "Derivatives" and not limit_text:
        validation_errors.append("Premium must be filled.")

    if not qty_text and not volume_text:
        if asset_class == "Derivatives":
            validation_errors.append("Fill Notional before creating the RFQ.")
        else:
            validation_errors.append(
                "Fill Quantity or Volume before creating the RFQ."
            )

    if validation_errors:
        notification_prefix = datetime.now().strftime("%Y%m%d%H%M%S%f")
        notifications = [
            {
                "id": f"rfq-submit-error-{notification_prefix}-{idx}",
                "action": "show",
                "title": "RFQ Validation Error",
                "message": message,
                "color": "red",
                "autoClose": 5000,
                "withCloseButton": True,
                "position": "top-right",
            }
            for idx, message in enumerate(validation_errors)
        ]
        return (
            no_update,
            notifications,
        )

    dt_input = datetime.now().isoformat(timespec="minutes")
    usr_input = requester

    try:
        with closing(sqlite3.connect(DATABASE_PATH)) as conn, conn:
            conn.execute(
                """
                INSERT INTO RFQ (
                    DT_INPUT,
                    USR_INPUT,
                    REQUESTER,
                    CLASS,
                    DIRECTION,
                    TYPE,
                    SEC_NAME,
                    DT_MATURITY,
                    QTY,
                    VOLUME,
                    "LIMIT",
                    STR_RESPONSE,
                    FL_ACTIVE
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    dt_input,
                    usr_input,
                    requester,
                    asset_class,
                    direction,
                    quote_type,
                    bond_name,
                    maturity,
                    qty_parsed,
                    volume_parsed,
                    limit_parsed,
                    None,
                    1,
                ),
            )
            conn.commit()
    except sqlite3.Error:
        return (
            no_update,
            [
                {
                    "id": f"rfq-submit-error-db-{datetime.now().strftime('%Y%m%d%H%M%S%f')}",
                    "action": "show",
                    "title": "RFQ Error",
                    "message": "Unable to create RFQ. Try again.",
                    "color": "red",
                    "autoClose": 5000,
                    "withCloseButton": True,
                    "position": "top-right",
                }
            ],
        )

    return (refresh_value or 0) + 1, no_update


def _corporate_quote_row(conn, rfq_id, maker):
    return conn.execute("""
        SELECT SEC_NAME, DIRECTION, QTY, VOLUME, STR_RESPONSE
        FROM RFQ
        WHERE RFQ_ID = ? AND CLASS = ? AND FL_ACTIVE = 1 AND EXISTS (
            SELECT 1 FROM RFQ_COUNTERPARTY
            WHERE TP_TRADE = RFQ.CLASS AND NM_COUNTERPARTY = ? AND FL_ACTIVE = 1
        )
    """, (rfq_id, RFQ_CLASSES["corporate"], maker)).fetchone()


def _corporate_trade_size(row):
    if (amount := _parse_number(row["VOLUME"])) is not None and amount > 0:
        return {"unit": "financial", "value": amount, "full_trade": True}
    if (amount := _parse_quantity(row["QTY"])) is not None and amount > 0:
        return {"unit": "quantity", "value": amount, "full_trade": True}
    return None


def _corporate_quote_revision(quote):
    return hashlib.sha256(json.dumps(quote, sort_keys=True).encode()).hexdigest() if quote else None


@callback(
    Output("rfq-corporate-quote-modal", "opened"), Output("rfq-corporate-quote-modal", "title"),
    Output("rfq-corporate-quote-context", "data"), Output("rfq-corporate-quote-security", "children"),
    Output("rfq-corporate-quote-status", "value"), Output("rfq-corporate-quote-value", "value"),
    Output("rfq-corporate-quote-size", "value"), Output("rfq-corporate-quote-unit", "value"),
    Output("rfq-corporate-quote-default-size", "children"), Output("rfq-corporate-quote-error", "children"),
    Input("rfq-grid", "cellRendererData"), State("rfq-tabs", "value"),
    State("rfq-active-switch", "checked"), State("current-user", "data"), prevent_initial_call=True,
)
def open_corporate_quote(event, tab, show_active, user):
    request = (event or {}).get("value") or {}
    if tab != "corporate" or not show_active or request.get("action") != "corporate-quote":
        raise PreventUpdate
    profile = current_profile(user, DATABASE_PATH)
    if not profile or has_gwm_access(profile.get("role")):
        raise PreventUpdate
    rfq_id, maker = request.get("rfq_id"), request.get("maker")
    if type(rfq_id) is not int or not isinstance(maker, str) or not maker:
        raise PreventUpdate

    with closing(sqlite3.connect(DATABASE_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        row = _corporate_quote_row(conn, rfq_id, maker)
    if not row:
        raise PreventUpdate
    entries, _ = _normalize_response_entries(_parse_response(row["STR_RESPONSE"]))
    previous = _latest_broker_responses(entries).get(maker)
    value = previous["broker_response"] if previous else ""
    passed = value.casefold() == "pass"
    full_size = _corporate_trade_size(row)
    size = (previous or {}).get("quote_size") or full_size or {}
    full_label = _format_corporate_quote_size(full_size)
    hint = (f"Leave blank to quote the full trade ({full_label})." if full_label else
            "Leave blank to save without a volume.")
    context = {"rfq_id": rfq_id, "maker": maker, "revision": _corporate_quote_revision(previous)}
    title = "Edit Quote" if previous else "New Quote"
    security = " · ".join(part for part in (row["SEC_NAME"], row["DIRECTION"]) if part)
    return (True, f"{title} · {maker} · RFQ {rfq_id}", context, security,
            "pass" if passed else "quote", "" if passed else value,
            "" if size.get("full_trade") else size.get("value", ""), size.get("unit", "quantity"), hint, "")


@callback(Output("rfq-corporate-quote-fields", "style"), Input("rfq-corporate-quote-status", "value"))
def show_corporate_quote_fields(status):
    return {"display": "none"} if status == "pass" else {}


@callback(
    Output("rfq-corporate-quote-modal", "opened", allow_duplicate=True),
    Output("rfq-refresh", "data", allow_duplicate=True),
    Output("rfq-corporate-quote-error", "children", allow_duplicate=True),
    Input("rfq-corporate-quote-save", "n_clicks"), State("rfq-corporate-quote-context", "data"),
    State("rfq-corporate-quote-status", "value"), State("rfq-corporate-quote-value", "value"),
    State("rfq-corporate-quote-size", "value"), State("rfq-corporate-quote-unit", "value"),
    State("rfq-tabs", "value"), State("rfq-active-switch", "checked"), State("current-user", "data"),
    State("rfq-refresh", "data"), prevent_initial_call=True,
    running=[(Output("rfq-corporate-quote-save", "disabled"), True, False),
             (Output("rfq-corporate-quote-modal", "closeOnEscape"), False, True),
             (Output("rfq-corporate-quote-modal", "closeOnClickOutside"), False, True),
             (Output("rfq-corporate-quote-modal", "withCloseButton"), False, True)],
)
def save_corporate_quote(clicks, context, status, value, amount, unit, tab, show_active, user, refresh):
    if not clicks or tab != "corporate" or not show_active or not context:
        raise PreventUpdate
    profile = current_profile(user, DATABASE_PATH)
    if not profile or has_gwm_access(profile.get("role")):
        return no_update, no_update, "Your profile cannot edit Corporate Bond quotes."
    rfq_id, maker = context.get("rfq_id"), context.get("maker")
    if type(rfq_id) is not int or not isinstance(maker, str) or not maker:
        raise PreventUpdate

    quote = value.strip() if isinstance(value, str) else ""
    size = None
    if status == "pass":
        quote = "Pass"
    elif status == "quote":
        if not valid_fixed_quote(quote) or any(separator in quote for separator in "|\r\n"):
            return no_update, no_update, "Enter a valid quote, such as 6.40% or IPCA + 7.12%."
        if amount not in (None, ""):
            if unit == "quantity" and (parsed := _parse_quantity(amount)) is not None and parsed > 0:
                size = {"unit": unit, "value": parsed}
            elif unit == "financial" and (parsed := _parse_number(amount)) is not None and parsed > 0:
                size = {"unit": unit, "value": parsed}
            else:
                return no_update, no_update, "Enter a positive whole quantity or a positive financial amount."
    else:
        return no_update, no_update, "Select Quote or Pass."

    try:
        with closing(sqlite3.connect(DATABASE_PATH, timeout=30)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            row = _corporate_quote_row(conn, rfq_id, maker)
            if not row:
                return no_update, no_update, "This RFQ or market maker is no longer available for editing."
            entries, _ = _normalize_response_entries(_parse_response(row["STR_RESPONSE"]))
            previous = _latest_broker_responses(entries).get(maker)
            if context.get("revision") != _corporate_quote_revision(previous):
                return no_update, no_update, "This response changed. Close and reopen the quote to see the latest value."

            now = datetime.now(LOCAL_TZ)
            entry = {"broker name": maker, "broker_response": quote, "timestamp": now.isoformat(timespec="minutes")}
            if status == "quote" and (quoted_size := size or _corporate_trade_size(row)):
                entry["quote_size"] = quoted_size
            if previous is None:
                entries.append(entry)
            else:
                entries[entries.index(previous)] = entry
            conn.execute("UPDATE RFQ SET STR_RESPONSE = ? WHERE RFQ_ID = ?", (json.dumps(entries), rfq_id))
            capture_quote_notices(conn, rfq_id, now, previous_payload=row["STR_RESPONSE"], quote_saved=True, maker=maker)
    except sqlite3.Error:
        logger.exception("Could not save Corporate Bond response for RFQ %s", rfq_id)
        return no_update, no_update, "Unable to save the response. Try again."
    return False, (refresh or 0) + 1, ""


@callback(
    Output("rfq-refresh", "data", allow_duplicate=True),
    Output("rfq-error-notification", "message"),
    Output("rfq-error-notification", "action"),
    Input("rfq-grid", "cellValueChanged"),
    State("rfq-active-switch", "checked"),
    State("rfq-refresh", "data"),
    State("current-user", "data"),
    prevent_initial_call=True,
)
def append_broker_response(event, show_active, refresh_value, current_user=None):
    if not event:
        raise PreventUpdate
    if not show_active:
        raise PreventUpdate
    profile = current_profile(current_user, DATABASE_PATH)
    if not profile:
        raise PreventUpdate
    if isinstance(event, list):
        if not event:
            raise PreventUpdate
        event = event[-1]

    col_id = event.get("colId") or event.get("columnId")
    broker_map = load_counterparty_slug_map()
    if not col_id or col_id not in broker_map:
        raise PreventUpdate

    row_data = event.get("data") or {}
    rfq_id = row_data.get("rfq_id")
    if not rfq_id:
        raise PreventUpdate

    new_value = event.get("newValue", event.get("value"))

    broker_name = broker_map[col_id]

    try:
        with closing(sqlite3.connect(DATABASE_PATH, timeout=30)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                'SELECT STR_RESPONSE, CLASS FROM RFQ WHERE RFQ_ID = ? AND FL_ACTIVE = 1',
                (rfq_id,),
            ).fetchone()
            if not row or row["CLASS"] in ("Derivatives", "Corporate Bond"):
                raise PreventUpdate
            if row["CLASS"] == "Sovereign Bond" and has_gwm_access(profile.get("role")):
                raise PreventUpdate
            existing, responses_changed = _normalize_response_entries(_parse_response(row["STR_RESPONSE"]))
            target_idx = None
            for idx in range(len(existing) - 1, -1, -1):
                if existing[idx].get("broker name") == broker_name:
                    target_idx = idx
                    break

            if new_value in (None, "", "--"):
                if target_idx is None:
                    if responses_changed:
                        conn.execute(
                            'UPDATE RFQ SET STR_RESPONSE = ? WHERE RFQ_ID = ?',
                            (json.dumps(existing), rfq_id),
                        )
                        conn.commit()
                    return (refresh_value or 0) + 1, no_update, "hide"
                existing.pop(target_idx)
                conn.execute(
                    'UPDATE RFQ SET STR_RESPONSE = ? WHERE RFQ_ID = ?',
                    (json.dumps(existing), rfq_id),
                )
                conn.commit()
                return (refresh_value or 0) + 1, no_update, "hide"

            value_text = str(new_value).strip()
            has_separator = "|" in value_text
            if has_separator:
                cleaned_response, timestamp, invalid_time = _split_response_time(
                    value_text
                )
                if not cleaned_response:
                    raise RFQQuoteValidationError("Quote value is not in a valid format.")
                if invalid_time or not timestamp:
                    raise RFQQuoteValidationError("Invalid timestamp. Use HH:MM.")
                new_entry = {
                    "broker name": broker_name,
                    "broker_response": cleaned_response,
                    "timestamp": timestamp,
                }
            else:
                if target_idx is not None:
                    raise RFQQuoteValidationError("Use format: quote|HH:MM.")
                cleaned_response = value_text.replace("|", " ").strip()
                if not cleaned_response:
                    raise RFQQuoteValidationError("Quote value is not in a valid format.")
                timestamp = datetime.now().isoformat(timespec="minutes")
                new_entry = {
                    "broker name": broker_name,
                    "broker_response": cleaned_response,
                    "timestamp": timestamp,
                }

            if target_idx is None:
                existing.append(new_entry)
            else:
                existing[target_idx] = new_entry
            conn.execute(
                'UPDATE RFQ SET STR_RESPONSE = ? WHERE RFQ_ID = ?',
                (json.dumps(existing), rfq_id),
            )
            capture_quote_notices(conn, rfq_id, datetime.now(LOCAL_TZ),
                                  previous_payload=row["STR_RESPONSE"], quote_saved=True, maker=broker_name)
            conn.commit()
    except RFQQuoteValidationError as exc:
        message = str(exc)
        return (refresh_value or 0) + 1, message, "show"
    except sqlite3.Error:
        message = "Unable to update quote. Try again."
        return (refresh_value or 0) + 1, message, "show"

    return (refresh_value or 0) + 1, no_update, "hide"


@callback(
    Output("rfq-refresh", "data", allow_duplicate=True),
    Input("rfq-grid", "cellRendererData"),
    State("rfq-active-switch", "checked"),
    State("current-user", "data"),
    State("rfq-refresh", "data"),
    prevent_initial_call=True,
)
def handle_rfq_action(event, show_active, current_user, refresh_value):
    if not event or not show_active:
        raise PreventUpdate
    payload = event.get("value") if isinstance(event, dict) else event
    if not isinstance(payload, dict) or payload.get("action") != "close":
        raise PreventUpdate
    rfq_id = payload.get("rfq_id")
    profile = current_profile(current_user, DATABASE_PATH)
    if rfq_id is None or not profile:
        raise PreventUpdate
    mkt_color_only = has_gwm_access(profile.get("role"))
    dt_closed = datetime.now().isoformat(timespec="minutes")
    try:
        with closing(sqlite3.connect(DATABASE_PATH)) as conn, conn:
            updated = conn.execute(
                """UPDATE RFQ SET FL_ACTIVE = 0, USR_CLOSED = ?, DT_CLOSED = ?
                   WHERE RFQ_ID = ? AND FL_ACTIVE = 1
                     AND COALESCE(CLASS, '') <> 'Derivatives'
                     AND (? = 0 OR lower(trim(COALESCE(TYPE, ''))) = lower(?))""",
                (profile["user"], dt_closed, rfq_id, mkt_color_only, FIXED_INCOME_QUOTE_TYPE),
            )
            if not updated.rowcount:
                raise PreventUpdate
    except sqlite3.Error:
        raise PreventUpdate
    return (refresh_value or 0) + 1


@callback(Output("rfq-archive-modal", "opened"), Output("rfq-archive-target", "data"),
          Output("rfq-archive-warning", "children"), Output("rfq-archive-error", "children"),
          Output("rfq-refresh", "data", allow_duplicate=True),
          Input("rfq-grid", "cellRendererData"), Input("rfq-archive-cancel", "n_clicks"),
          Input("rfq-archive-confirm", "n_clicks"), State("rfq-archive-modal", "opened"),
          State("rfq-archive-target", "data"), State("current-user", "data"), State("rfq-refresh", "data"),
          prevent_initial_call=True)
def confirm_rfq_archive(event, _cancel, _confirm, opened, target, user, refresh):
    trigger = ctx.triggered_id
    if trigger == "rfq-archive-cancel":
        return False, None, "", "", no_update
    profile = current_profile(user, DATABASE_PATH)
    if not quote_edit_role(profile):
        raise PreventUpdate
    opening = trigger == "rfq-grid"
    if opening:
        request = (event or {}).get("value") or {}
        if request.get("action") != "archive":
            raise PreventUpdate
        identifier = request.get("rfq_id")
    else:
        if trigger != "rfq-archive-confirm" or not opened:
            raise PreventUpdate
        identifier = target
    if type(identifier) is not int:
        raise PreventUpdate
    try:
        with closing(sqlite3.connect(DATABASE_PATH)) as conn, conn:
            if opening:
                row = conn.execute("""
                    SELECT RFQ_ROOT_ID, RFQ_VERSION, SEC_NAME FROM RFQ
                    WHERE RFQ_ID=? AND CLASS='Derivatives' AND TYPE='Mkt Color' AND FL_ACTIVE=1
                """, (identifier,)).fetchone()
                if not row:
                    raise PreventUpdate
                label = derivative_rfq_label(identifier, row[0], row[1])
                name = f" · {row[2]}" if row[2] else ""
                return True, identifier, f"RFQ {label}{name}", "", no_update
            saved = conn.execute("""
                UPDATE RFQ SET FL_ACTIVE=0, USR_CLOSED=?, DT_CLOSED=?
                WHERE RFQ_ID=? AND CLASS='Derivatives' AND TYPE='Mkt Color' AND FL_ACTIVE=1
            """, (profile["user"], datetime.now(LOCAL_TZ).isoformat(timespec="minutes"), identifier))
            if not saved.rowcount:
                return True, target, no_update, "This RFQ is no longer active.", no_update
    except sqlite3.Error:
        logger.exception("Could not archive derivatives RFQ")
        if opening:
            raise PreventUpdate
        return True, target, no_update, "Could not archive the RFQ. Try again.", no_update
    return False, None, "", "", (refresh or 0) + 1


clientside_callback(
    ClientsideFunction(namespace="rfq", function_name="copyGridToClipboard"),
    Output("rfq-grid-copy-result", "data"),
    Input("rfq-copy-grid-btn", "n_clicks"),
    State("rfq-grid", "rowData"),
    State("rfq-grid", "columnDefs"),
    prevent_initial_call=True,
)
