"""Transactional FX reconciliation over the three source tables."""

from contextlib import closing, contextmanager
import sqlite3

from .calculations import Link, Trade, components, ordered_pair, reference_suggestions, validate_link
from .link_store import LinkStore, as_link, match_context, migrate_legacy_links
from .source_tables import ensure_source_schema, load_source_trades
from .workspace import build_workspace


class ChangeRejected(ValueError):
    """An action conflicts with the latest workspace or violates a matching rule."""


class ReconRepository:
    def __init__(self, path, source=None, *, seed=None, demo=False):
        self.path = path
        self.source = source
        self.seed = seed
        self.demo = demo

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("BEGIN IMMEDIATE")
            ensure_source_schema(conn)
            yield conn

    def workspace(self, action=None, *, actor=None, date_range=None):
        with self.transaction() as conn:
            trades = self.load_trades(conn)
            store = LinkStore(conn, trades)
            migrate_legacy_links(conn, store)
            if self.seed and not store.by_id:
                self.initialize(store)
            self.revalidate(trades, store)
            ambiguous = self.refresh_suggestions(trades, store)
            message, undo = None, None
            if action:
                try:
                    if not actor:
                        raise ChangeRejected("Sign in before changing a reconciliation.")
                    message, undo = self.change(trades, store, action, actor)
                    ambiguous = self.refresh_suggestions(trades, store)
                except ChangeRejected as exc:
                    message = {"text": str(exc), "error": True}
            store.save(conn)
            state = build_workspace(trades, store.active_links(), ambiguous, store.revision(), self.demo,
                                    date_range=date_range)
            return state, message, undo

    def load_trades(self, conn):
        trades = {}
        rows = self.source() if self.source is not None else load_source_trades(conn)
        for row in rows:
            trade = Trade.from_source(row)
            if trade.key in trades:
                raise ValueError("The FX source supplied a duplicate trade identity.")
            trades[trade.key] = trade
        return trades

    def initialize(self, store):
        for left, right, method, status in self.seed():
            reference = store.trades[left].reference if method == "automatic" else ""
            initial = "suggested" if method == "automatic" else "confirmed"
            store.write((left, right), method, initial, reference, "Demo setup", "seed")
            if initial != status:
                store.write((left, right), method, status, reference, "Demo setup",
                            "seed", suppressed=status == "rejected")

    @staticmethod
    def revalidate(trades, store):
        confirmed = [row for row in store.by_id.values() if row["STATUS"] == "confirmed"]
        checks = [(row, match_context(trades, (row["SOURCE_KEY"], row["TARGET_KEY"]))) for row in confirmed]
        if all(row["MATCH_CONTEXT"] == current for row, current in checks):
            return

        # Prefer links that were available continuously to links returning after a source gap.
        checks.sort(key=lambda item: (item[0]["MATCH_CONTEXT"] is None, item[0]["CREATED_AT"], item[0]["ID"]))
        accepted = []
        for row, current in checks:
            link = as_link(row)
            if current is not None:
                try:
                    validate_link(trades, accepted, link.pair)
                except ValueError:
                    store.write(link.pair, link.method, "removed", link.reference, "Source refresh",
                                "invalidated", suppressed=True)
                    continue
                accepted.append(link)
            if row["MATCH_CONTEXT"] != current:
                store.mark_changed(link.pair)
                row["MATCH_CONTEXT"] = current

    @staticmethod
    def refresh_suggestions(trades, store):
        active = store.active_links()
        blocked = {pair for pair, row in store.by_pair.items() if row["SUPPRESSED"]}
        potential, ambiguous = reference_suggestions(trades, active, blocked)
        confirmed = [link for link in active if link.status == "confirmed"]
        eligible = {}
        for pair, reference in potential.items():
            row = store.by_pair.get(pair)
            if row and (row["SUPPRESSED"] or row["STATUS"] == "confirmed"):
                continue
            try:
                validate_link(trades, confirmed, pair)
            except ValueError:
                ambiguous.update(pair)
                continue
            eligible[pair] = reference
            confirmed.append(Link("pending", *pair, "automatic", "suggested", reference))
        for pair, row in store.by_pair.items():
            if row["STATUS"] == "suggested" and pair not in eligible and all(key in trades for key in pair):
                store.write(pair, "automatic", "removed", row["REFERENCE_ID"], "Source refresh", "withdrawn")
        for pair, reference in eligible.items():
            row = store.by_pair.get(pair)
            if row is None or row["STATUS"] != "suggested" or row["REFERENCE_ID"] != reference:
                store.write(pair, "automatic", "suggested", reference, "Source refresh", "suggested")
        return ambiguous

    def change(self, trades, store, action, actor):
        if not isinstance(action, dict) or action.get("revision") != store.revision():
            raise ChangeRejected("The workspace changed. Review the latest links and try again.")
        active = store.active_links()
        kind = action.get("type")
        if kind == "link":
            try:
                pair = ordered_pair(trades, action.get("source"), action.get("target"))
                validate_link(trades, active, pair)
            except ValueError as exc:
                raise ChangeRejected(str(exc)) from exc
            left, right = (trades[key] for key in pair)
            reference = left.reference if left.system == "CAMBIO" and left.reference == right.reference else ""
            store.write(pair, "manual", "confirmed", reference, actor, kind)
            return {"text": "Trades linked."}, None
        if kind in ("unlink_trade", "dissolve"):
            return self.remove_links(trades, store, active, action, actor)
        if kind not in ("confirm", "reject", "remove", "undo"):
            raise ChangeRejected("Unknown matching action.")
        link_id = action.get("link_id")
        if not isinstance(link_id, str):
            raise ChangeRejected("Select a connection to continue.")
        row = store.by_id.get(link_id)
        if row is None or row["VERSION"] != action.get("link_version"):
            raise ChangeRejected("The connection changed. Review the latest workspace.")
        link = as_link(row)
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
        if kind == "undo" and (not row["EVENTS"] or row["EVENTS"][-1]["ACTION"] != "remove"):
            raise ChangeRejected("That removal cannot be undone.")
        if new_state == "confirmed":
            try:
                validate_link(trades, active, link.pair, existing_id=link.id)
            except ValueError as exc:
                raise ChangeRejected(str(exc)) from exc
        store.write(link.pair, link.method, new_state, link.reference, actor, kind,
                    suppressed=new_state in ("rejected", "removed"))
        undo = {"link_id": link.id, "link_version": link.version + 1} if kind == "remove" else None
        return {"text": message}, undo

    @staticmethod
    def remove_links(trades, store, active, action, actor):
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
        for link in selected:
            store.write(link.pair, link.method, "removed", link.reference, actor, kind, suppressed=True)
        return {"text": "Reconciliation dissolved." if kind == "dissolve" else "Trade links removed."}, None
