"""Transactional source snapshots, link decisions, and append-only audit events."""

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
import sqlite3

from .calculations import (ACTIVE, Link, Trade, components, ordered_pair,
                           reference_suggestions, validate_link)
from .workspace import build_workspace


SCHEMA = """
CREATE TABLE IF NOT EXISTS FX_RECON_STATE (
    ID INTEGER PRIMARY KEY CHECK (ID = 1),
    REVISION INTEGER NOT NULL,
    INITIALIZED INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS FX_RECON_TRADE (
    TRADE_KEY TEXT PRIMARY KEY,
    SOURCE_SYSTEM TEXT NOT NULL,
    SOURCE_TRADE_ID TEXT NOT NULL,
    SOURCE_JSON TEXT NOT NULL,
    PRESENT INTEGER NOT NULL,
    UNIQUE (SOURCE_SYSTEM, SOURCE_TRADE_ID)
);
CREATE TABLE IF NOT EXISTS FX_RECON_CONNECTION (
    ID INTEGER PRIMARY KEY,
    SOURCE_KEY TEXT NOT NULL REFERENCES FX_RECON_TRADE(TRADE_KEY),
    TARGET_KEY TEXT NOT NULL REFERENCES FX_RECON_TRADE(TRADE_KEY),
    METHOD TEXT NOT NULL CHECK (METHOD IN ('automatic', 'manual')),
    STATUS TEXT NOT NULL CHECK (STATUS IN ('suggested', 'confirmed', 'rejected', 'removed')),
    REFERENCE_ID TEXT NOT NULL,
    CREATED_AT TEXT NOT NULL,
    CREATED_BY TEXT NOT NULL,
    UPDATED_AT TEXT NOT NULL,
    UPDATED_BY TEXT NOT NULL,
    VERSION INTEGER NOT NULL,
    SUPPRESSED INTEGER NOT NULL,
    UNIQUE (SOURCE_KEY, TARGET_KEY)
);
CREATE TABLE IF NOT EXISTS FX_RECON_CONNECTION_EVENT (
    ID INTEGER PRIMARY KEY,
    CONNECTION_ID INTEGER NOT NULL REFERENCES FX_RECON_CONNECTION(ID),
    ACTION TEXT NOT NULL,
    PREVIOUS_STATUS TEXT,
    NEW_STATUS TEXT NOT NULL,
    METHOD TEXT NOT NULL,
    REFERENCE_ID TEXT NOT NULL,
    AT TEXT NOT NULL,
    ACTOR TEXT NOT NULL,
    VERSION INTEGER NOT NULL
);
"""


class ChangeRejected(ValueError):
    """An action conflicts with the latest workspace or violates a matching rule."""


def canonical(row):
    return json.dumps(row, ensure_ascii=False, sort_keys=True, default=str)


class ReconRepository:
    def __init__(self, path, source, *, seed=None, demo=False):
        self.path = path
        self.source = source
        self.seed = seed
        self.demo = demo

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'FX_RECON_CONNECTION_EVENT'").fetchone():
                conn.executescript(SCHEMA)
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT OR IGNORE INTO FX_RECON_STATE VALUES (1, 0, 0)")
            yield conn

    def workspace(self, action=None, *, actor=None, date_range=None):
        with self.transaction() as conn:
            trades, ambiguous = self.refresh(conn)
            message, undo = None, None
            if action:
                try:
                    if not actor:
                        raise ChangeRejected("Sign in before changing a reconciliation.")
                    message, undo = self.change(conn, trades, action, actor)
                    _, ambiguous = self.refresh_suggestions(conn, trades)
                    self.bump(conn)
                except ChangeRejected as exc:
                    message = {"text": str(exc), "error": True}
            state = build_workspace(trades, self.active_links(conn, trades), ambiguous,
                                    self.revision(conn), self.demo, date_range=date_range)
            return state, message, undo

    @staticmethod
    def revision(conn):
        return conn.execute("SELECT REVISION FROM FX_RECON_STATE WHERE ID = 1").fetchone()[0]

    @staticmethod
    def bump(conn):
        conn.execute("UPDATE FX_RECON_STATE SET REVISION = REVISION + 1 WHERE ID = 1")

    @staticmethod
    def connection_rows(conn):
        return conn.execute("SELECT * FROM FX_RECON_CONNECTION ORDER BY ID").fetchall()

    @staticmethod
    def as_link(row):
        return Link(row["ID"], row["SOURCE_KEY"], row["TARGET_KEY"], row["METHOD"],
                    row["STATUS"], row["REFERENCE_ID"], row["VERSION"])

    def active_links(self, conn, trades):
        return [self.as_link(row) for row in self.connection_rows(conn)
                if row["STATUS"] in ACTIVE and row["SOURCE_KEY"] in trades and row["TARGET_KEY"] in trades]

    def refresh(self, conn):
        trades = {}
        for row in self.source():
            trade = Trade.from_source(row)
            if trade.key in trades:
                raise ValueError("The FX source supplied a duplicate trade identity.")
            trades[trade.key] = trade
        stored = {row["TRADE_KEY"]: row for row in conn.execute("SELECT * FROM FX_RECON_TRADE")}
        changed = False
        for key, trade in trades.items():
            record = stored.get(key)
            source_json = canonical(trade.raw)
            if record is None or not record["PRESENT"] or record["SOURCE_JSON"] != source_json:
                conn.execute("""
                    INSERT INTO FX_RECON_TRADE VALUES (?, ?, ?, ?, 1)
                    ON CONFLICT(TRADE_KEY) DO UPDATE SET SOURCE_JSON=excluded.SOURCE_JSON, PRESENT=1
                """, (key, trade.system, trade.trade_id, source_json))
                changed = True
        gone = [(key,) for key, row in stored.items() if row["PRESENT"] and key not in trades]
        if gone:
            conn.executemany("UPDATE FX_RECON_TRADE SET PRESENT=0 WHERE TRADE_KEY=?", gone)
            changed = True

        if not conn.execute("SELECT INITIALIZED FROM FX_RECON_STATE WHERE ID = 1").fetchone()[0]:
            self.initialize(conn, trades)
            changed = True
        if changed:
            self.revalidate(conn, trades, stored)
        suggestions_changed, ambiguous = self.refresh_suggestions(conn, trades)
        if changed or suggestions_changed:
            self.bump(conn)
        return trades, ambiguous

    def initialize(self, conn, trades):
        if self.seed:
            for left, right, method, status in self.seed():
                reference = trades[left].reference if method == "automatic" else ""
                initial = "suggested" if method == "automatic" else "confirmed"
                link_id = self.write(conn, (left, right), method, initial, reference, "Demo setup", "seed")
                if initial != status:
                    row = conn.execute("SELECT * FROM FX_RECON_CONNECTION WHERE ID = ?", (link_id,)).fetchone()
                    self.write(conn, (left, right), method, status, reference, "Demo setup",
                               "seed", row, suppressed=status == "rejected")
        conn.execute("UPDATE FX_RECON_STATE SET INITIALIZED = 1 WHERE ID = 1")

    def revalidate(self, conn, trades, stored):
        confirmed = [link for link in self.active_links(conn, trades) if link.status == "confirmed"]
        # A temporarily missing trade must not displace a relationship made while it was gone.
        confirmed.sort(key=lambda link: (any(key in stored and not stored[key]["PRESENT"] for key in link.pair), link.id))
        accepted = []
        for link in confirmed:
            try:
                validate_link(trades, accepted, link.pair)
            except ValueError:
                row = conn.execute("SELECT * FROM FX_RECON_CONNECTION WHERE ID = ?", (link.id,)).fetchone()
                self.write(conn, link.pair, link.method, "removed", link.reference, "Source refresh",
                           "invalidated", row, suppressed=True)
            else:
                accepted.append(link)

    def refresh_suggestions(self, conn, trades):
        rows = self.connection_rows(conn)
        by_pair = {(row["SOURCE_KEY"], row["TARGET_KEY"]): row for row in rows}
        active = self.active_links(conn, trades)
        blocked = {pair for pair, row in by_pair.items() if row["SUPPRESSED"]}
        potential, ambiguous = reference_suggestions(trades, active, blocked)
        confirmed = [link for link in active if link.status == "confirmed"]
        eligible = {}
        for pair, reference in potential.items():
            row = by_pair.get(pair)
            if row and (row["SUPPRESSED"] or row["STATUS"] == "confirmed"):
                continue
            try:
                validate_link(trades, confirmed, pair)
            except ValueError:
                ambiguous.update(pair)
                continue
            eligible[pair] = reference
            confirmed.append(Link(-1, *pair, "automatic", "suggested", reference))
        changed = False
        for pair, row in by_pair.items():
            if row["STATUS"] == "suggested" and pair not in eligible and all(key in trades for key in pair):
                self.write(conn, pair, "automatic", "removed", row["REFERENCE_ID"],
                           "Source refresh", "withdrawn", row)
                changed = True
        for pair, reference in eligible.items():
            row = by_pair.get(pair)
            if row is None or row["STATUS"] != "suggested" or row["REFERENCE_ID"] != reference:
                self.write(conn, pair, "automatic", "suggested", reference,
                           "Source refresh", "suggested", row)
                changed = True
        return changed, ambiguous

    def change(self, conn, trades, action, actor):
        if not isinstance(action, dict) or type(action.get("revision")) is not int or action["revision"] != self.revision(conn):
            raise ChangeRejected("The workspace changed. Review the latest links and try again.")
        active = self.active_links(conn, trades)
        kind = action.get("type")
        if kind == "link":
            try:
                pair = ordered_pair(trades, action.get("source"), action.get("target"))
                validate_link(trades, active, pair)
            except ValueError as exc:
                raise ChangeRejected(str(exc)) from exc
            row = conn.execute("SELECT * FROM FX_RECON_CONNECTION WHERE SOURCE_KEY=? AND TARGET_KEY=?", pair).fetchone()
            left, right = (trades[key] for key in pair)
            reference = left.reference if left.system == "CAMBIO" and left.reference == right.reference else ""
            self.write(conn, pair, "manual", "confirmed", reference, actor, kind, row)
            return {"text": "Trades linked."}, None
        if kind in ("unlink_trade", "dissolve"):
            return self.remove_links(conn, trades, active, action, actor)
        if kind not in ("confirm", "reject", "remove", "undo"):
            raise ChangeRejected("Unknown matching action.")
        link_id = action.get("link_id")
        if type(link_id) is not int:
            raise ChangeRejected("Select a connection to continue.")
        row = conn.execute("SELECT * FROM FX_RECON_CONNECTION WHERE ID=?", (link_id,)).fetchone()
        if row is None or row["VERSION"] != action.get("link_version"):
            raise ChangeRejected("The connection changed. Review the latest workspace.")
        link = self.as_link(row)
        if any(key not in trades for key in link.pair):
            raise ChangeRejected("A linked trade is no longer available.")
        required, new_state, message = {
            "confirm": ("suggested", "confirmed", "Suggestion confirmed."),
            "reject": ("suggested", "rejected", "Suggestion rejected."),
            "remove": ("confirmed", "removed", "Connection removed."),
            "undo": ("removed", "confirmed", "Connection restored."),
        }[kind]
        if link.status != required or (kind == "undo" and row["UPDATED_BY"] != actor):
            raise ChangeRejected("That action is no longer available.")
        if kind == "undo":
            event = conn.execute("""
                SELECT ACTION FROM FX_RECON_CONNECTION_EVENT
                WHERE CONNECTION_ID=? AND VERSION=?
            """, (link.id, link.version)).fetchone()
            if event is None or event["ACTION"] != "remove":
                raise ChangeRejected("That removal cannot be undone.")
        if new_state == "confirmed":
            try:
                validate_link(trades, active, link.pair, existing_id=link.id)
            except ValueError as exc:
                raise ChangeRejected(str(exc)) from exc
        self.write(conn, link.pair, link.method, new_state, link.reference, actor, kind, row,
                   suppressed=new_state in ("rejected", "removed"))
        undo = {"link_id": link.id, "link_version": link.version + 1} if kind == "remove" else None
        return {"text": message}, undo

    def remove_links(self, conn, trades, active, action, actor):
        key = action.get("trade")
        if not isinstance(key, str) or key not in trades:
            raise ChangeRejected("The trade is no longer available.")
        kind = action["type"]
        if kind == "dissolve":
            if action.get("confirmed") is not True:
                raise ChangeRejected("Confirm before dissolving a reconciliation group.")
            roots = components(trades, active)
            selected = [link for link in active if roots[link.source] == roots[key]]
        else:
            selected = [link for link in active if key in link.pair]
        if not selected:
            raise ChangeRejected("There are no links to remove.")
        rows = {row["ID"]: row for row in self.connection_rows(conn)}
        for link in selected:
            self.write(conn, link.pair, link.method, "removed", link.reference, actor, kind,
                       rows[link.id], suppressed=True)
        return {"text": "Reconciliation dissolved." if kind == "dissolve" else "Trade links removed."}, None

    @staticmethod
    def write(conn, pair, method, status, reference, actor, action, row=None, *, suppressed=False):
        timestamp = datetime.now(timezone.utc).isoformat()
        version = row["VERSION"] + 1 if row else 1
        if row is None:
            link_id = conn.execute("""
                INSERT INTO FX_RECON_CONNECTION
                (SOURCE_KEY,TARGET_KEY,METHOD,STATUS,REFERENCE_ID,CREATED_AT,CREATED_BY,
                 UPDATED_AT,UPDATED_BY,VERSION,SUPPRESSED)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)
            """, (*pair, method, status, reference, timestamp, actor, timestamp, actor, version, suppressed)).lastrowid
        else:
            link_id = row["ID"]
            conn.execute("""
                UPDATE FX_RECON_CONNECTION SET METHOD=?, STATUS=?, REFERENCE_ID=?, UPDATED_AT=?,
                UPDATED_BY=?, VERSION=?, SUPPRESSED=? WHERE ID=?
            """, (method, status, reference, timestamp, actor, version, suppressed, link_id))
        conn.execute("""
            INSERT INTO FX_RECON_CONNECTION_EVENT
            (CONNECTION_ID,ACTION,PREVIOUS_STATUS,NEW_STATUS,METHOD,REFERENCE_ID,AT,ACTOR,VERSION)
            VALUES (?,?,?,?,?,?,?,?,?)
        """, (link_id, action, row["STATUS"] if row else None, status, method, reference, timestamp, actor, version))
        return link_id
