"""Persist link decisions and their history on the owning Câmbio trade."""

from collections import defaultdict
from datetime import datetime, timezone
from hashlib import sha256
import json
from uuid import uuid4

from .calculations import ACTIVE, Link, source_text
from .source_tables import SOURCE_TABLES


LEGACY_TABLES = (
    "FX_RECON_CONNECTION_EVENT", "FX_RECON_CONNECTION", "FX_RECON_TRADE", "FX_RECON_STATE",
)


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def as_link(row):
    return Link(row["ID"], row["SOURCE_KEY"], row["TARGET_KEY"], row["METHOD"],
                row["STATUS"], row["REFERENCE_ID"], row["VERSION"])


def match_context(trades, pair):
    if not all(key in trades for key in pair):
        return None
    return [[trades[key].account, trades[key].pair] for key in pair]


class LinkStore:
    def __init__(self, conn, trades):
        self.trades = trades
        self.by_id = {}
        self.by_pair = {}
        self.by_owner = defaultdict(list)
        self.dirty = set()
        self.cambio_ids = {}
        for raw_id, payload in conn.execute("SELECT ID, RECON_LINKS FROM FX_CAMBIO ORDER BY ID"):
            self.cambio_ids[source_text(raw_id)] = raw_id
            for row in json.loads(payload):
                self.attach(raw_id, row)
        # Keep the source digest for both the before-action and after-action revisions.
        digest = sha256()
        for key, trade in sorted(trades.items()):
            digest.update(canonical([key, trade.raw]).encode() + b"\n")
        self.source_digest = digest

    def attach(self, owner, row):
        pair = (row["SOURCE_KEY"], row["TARGET_KEY"])
        if row["ID"] in self.by_id or pair in self.by_pair:
            raise ValueError("Duplicate FX reconciliation link in Câmbio records.")
        self.by_id[row["ID"]] = row
        self.by_pair[pair] = row
        self.by_owner[owner].append(row)

    def owner(self, pair):
        for key in pair:
            system, identity = json.loads(key)
            if system == "CAMBIO":
                return self.cambio_ids.get(identity.removeprefix("FX_CAMBIO:"))
        return None

    def mark_changed(self, pair):
        owner = self.owner(pair)
        if owner is None:
            raise ValueError("A reconciliation link requires an existing Câmbio trade.")
        self.dirty.add(owner)
        return owner

    def active_links(self):
        return [as_link(row) for row in self.by_id.values()
                if row["STATUS"] in ACTIVE and row["SOURCE_KEY"] in self.trades and row["TARGET_KEY"] in self.trades]

    def revision(self):
        digest = self.source_digest.copy()
        for link_id, row in sorted(self.by_id.items()):
            digest.update(canonical([link_id, row["VERSION"]]).encode() + b"\n")
        return digest.hexdigest()

    def write(self, pair, method, status, reference, actor, action, *, suppressed=False):
        owner = self.mark_changed(pair)
        timestamp = datetime.now(timezone.utc).isoformat()
        row = self.by_pair.get(pair)
        if row is None:
            row = {"ID": uuid4().hex, "SOURCE_KEY": pair[0], "TARGET_KEY": pair[1],
                   "CREATED_AT": timestamp, "CREATED_BY": actor, "VERSION": 0, "EVENTS": []}
            self.attach(owner, row)
        previous = row.get("STATUS")
        row.update(METHOD=method, STATUS=status, REFERENCE_ID=reference, UPDATED_AT=timestamp,
                   UPDATED_BY=actor, VERSION=row["VERSION"] + 1, SUPPRESSED=suppressed,
                   MATCH_CONTEXT=match_context(self.trades, pair) if status == "confirmed" else None)
        row["EVENTS"].append({"ACTION": action, "PREVIOUS_STATUS": previous, "NEW_STATUS": status,
                              "METHOD": method, "REFERENCE_ID": reference, "AT": timestamp,
                              "ACTOR": actor, "VERSION": row["VERSION"]})

    def save(self, conn):
        conn.executemany("UPDATE FX_CAMBIO SET RECON_LINKS = ? WHERE ID = ?",
                         [(canonical(self.by_owner[owner]), owner) for owner in sorted(self.dirty)])
        self.dirty.clear()


def is_live_key(key):
    system, identity = json.loads(key)
    table = SOURCE_TABLES.get(system)
    return table is not None and identity.startswith(table[0] + ":")


def migrate_legacy_links(conn, store):
    """Move live decisions and events before dropping the old tables in the same transaction."""
    existing = {row[0] for row in conn.execute("""
        SELECT name FROM sqlite_master WHERE type = 'table' AND name LIKE 'FX_RECON_%'
    """)}
    if "FX_RECON_CONNECTION" in existing:
        events = defaultdict(list)
        if "FX_RECON_CONNECTION_EVENT" in existing:
            for event in conn.execute("SELECT * FROM FX_RECON_CONNECTION_EVENT ORDER BY ID"):
                events[event["CONNECTION_ID"]].append(dict(event))
        for old_row in conn.execute("SELECT * FROM FX_RECON_CONNECTION ORDER BY ID"):
            pair = (old_row["SOURCE_KEY"], old_row["TARGET_KEY"])
            if not all(is_live_key(key) for key in pair):
                continue
            owner = store.mark_changed(pair)
            row = dict(old_row)
            row.update(ID=str(old_row["ID"]), EVENTS=events[old_row["ID"]], MATCH_CONTEXT=None)
            store.attach(owner, row)
        store.save(conn)
    for table in LEGACY_TABLES:
        if table in existing:
            conn.execute(f"DROP TABLE {table}")
