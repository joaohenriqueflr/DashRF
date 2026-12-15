"""SQLite intake tables and their adapter to reconciliation trades.

Bind decimal amounts as text to retain source precision. Keep ID_CAMBIO
nullable and allow the MOR feed to arrive before its Câmbio counterpart.
Câmbio imports must update existing rows in place to retain RECON_LINKS.
"""

import re
from datetime import datetime

from .calculations import decimal, iso_date, source_text


SOURCE_SCHEMA = """
CREATE TABLE IF NOT EXISTS FX_UGM (
    ID TEXT PRIMARY KEY NOT NULL,
    ACCOUNT TEXT,
    DT_REF TEXT,
    VLR_BRL TEXT,
    VLR_ME TEXT,
    CURRENCY TEXT,
    DIRECTION TEXT,
    DT_SETTLEMENT TEXT,
    SPREAD TEXT,
    PNL TEXT,
    FX_GWM TEXT,
    FX_IB TEXT
);
CREATE TABLE IF NOT EXISTS FX_CAMBIO (
    ID TEXT PRIMARY KEY NOT NULL,
    ACCOUNT TEXT,
    DT_START TEXT,
    VLR_BRL TEXT,
    VLR_ME TEXT,
    CURRENCY TEXT,
    DIRECTION TEXT,
    DT_SETTLEMENT TEXT,
    FX_GWM TEXT,
    FX_IB TEXT,
    RECON_LINKS TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS FX_MOR (
    ID_MOR TEXT PRIMARY KEY NOT NULL,
    ID_CAMBIO TEXT,
    DT_START TEXT,
    DT_SETTLEMENT TEXT,
    DT_BOOK TEXT,
    VLR_BRL TEXT,
    VLR_ME TEXT,
    CURRENCY TEXT,
    FX_GWM TEXT,
    FX_IB TEXT,
    ACCOUNT TEXT
);
CREATE INDEX IF NOT EXISTS FX_MOR_CAMBIO_IDX ON FX_MOR (ID_CAMBIO);
"""

SOURCE_TABLES = {
    "UGM": ("FX_UGM", "ID", "DT_REF"),
    "CAMBIO": ("FX_CAMBIO", "ID", "DT_START"),
    "MOR": ("FX_MOR", "ID_MOR", "DT_START"),
}
DIRECTIONS = {
    "B": "BUY", "BUY": "BUY", "C": "BUY", "COMPRA": "BUY",
    "S": "SELL", "SELL": "SELL", "V": "SELL", "VENDA": "SELL",
}


def ensure_source_schema(conn):
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if not all(table in tables for table, _, _ in SOURCE_TABLES.values()):
        for sql in SOURCE_SCHEMA.split(";"):
            if sql.strip():
                conn.execute(sql)
    if not any(row[1] == "RECON_LINKS" for row in conn.execute("PRAGMA table_info(FX_CAMBIO)")):
        conn.execute("ALTER TABLE FX_CAMBIO ADD COLUMN RECON_LINKS TEXT NOT NULL DEFAULT '[]'")


def source_date(value):
    text = source_text(value)
    day = iso_date(text)
    if day is None:
        try:
            day = datetime.fromisoformat(text).date()
        except ValueError:
            return None
    return day.isoformat()


def currency_pair(value):
    code = source_text(value).upper()
    return code + "/BRL" if re.fullmatch(r"[A-Z]{3}", code) else code


def mor_direction(quantity):
    value = decimal(quantity)
    if value is None or value.is_zero():
        return ""
    return "SELL" if value < 0 else "BUY"


def mor_rate(record):
    # A MOR row is one leg. Distinct positive rates on that row are ambiguous.
    rates = {rate for value in (record.get("FX_GWM"), record.get("FX_IB"))
             if (rate := decimal(value)) is not None and rate > 0}
    return rates.pop() if len(rates) == 1 else None


def load_source_trades(conn):
    cambio_accounts = {}
    for system, (table, id_column, start_column) in SOURCE_TABLES.items():
        for row in conn.execute(f"SELECT * FROM {table} ORDER BY {id_column}"):
            record = dict(row)
            record.pop("RECON_LINKS", None)
            trade_id = source_text(record[id_column])
            account = source_text(record.get("ACCOUNT"))
            direction = DIRECTIONS.get(source_text(record.get("DIRECTION")).upper(), "")
            trade = {
                "source_table": table,
                "source_record": record,
                "system": system,
                "trade_id": trade_id,
                "account": account,
                "pair": currency_pair(record["CURRENCY"]),
                "direction": direction,
                "quantity": record["VLR_ME"],
                "dt_begin": source_date(record[start_column]),
                "dt_settl": source_date(record["DT_SETTLEMENT"]),
            }
            if system == "MOR":
                reference = source_text(record["ID_CAMBIO"])
                linked_account = cambio_accounts.get(reference)
                # Conflicting account evidence goes to the unresolved lane for review.
                if linked_account and account and linked_account != account:
                    account = ""
                else:
                    account = account or linked_account or ""
                trade.update(account=account, direction=mor_direction(record["VLR_ME"]),
                             fx_rate=mor_rate(record), reference_id=reference,
                             book_date=source_date(record["DT_BOOK"]))
            else:
                trade.update(gwm_rate=record["FX_GWM"], ib_rate=record["FX_IB"])
                if system == "CAMBIO":
                    cambio_accounts[trade_id] = account
                    trade["reference_id"] = trade_id
                else:
                    trade["pnl"] = record["PNL"]
            yield trade
