"""Exercise FX calculation, matching, refresh, and audit against temporary SQLite."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase

import fx_recon_fixtures as mock_data
from services.fx_recon.calculations import Link, Trade, assess_group, cambio_pnl
from services.fx_recon.repository import ReconRepository
from services.fx_recon.source_tables import SOURCE_SCHEMA


def get_trade(rows, trade_id):
    return next(Trade.from_source(row) for row in rows if row["trade_id"] == trade_id)


def group_for(state, key):
    return next(group for group in state["groups"] if any(key in col for col in group["columns"].values()))


def link_for(state, left, right):
    return next(edge for edge in group_for(state, left)["links"] if {edge["source"], edge["target"]} == {left, right})


def fixture_repo(path, rows, **options):
    repo = ReconRepository(path, lambda: rows, **options)
    with repo.transaction() as conn:
        conn.executemany("INSERT OR IGNORE INTO FX_CAMBIO (ID) VALUES (?)",
                         [(row["trade_id"],) for row in rows if row["system"] == "CAMBIO"])
    return repo


class CalculationTests(TestCase):
    def setUp(self):
        self.rows = mock_data.load_trades()

    def assess(self, *ids):
        ugm, cambio, *legs = (get_trade(self.rows, trade_id) for trade_id in ids)
        links = [Link(1, ugm.key, cambio.key, "manual", "confirmed")]
        links.extend(Link(ident, cambio.key, leg.key, "automatic", "confirmed") for ident, leg in enumerate(legs, 2))
        return assess_group([ugm, cambio, *legs], links, set())

    def test_signed_direction_uses_source_side_and_precise_decimal(self):
        data = dict(system="CAMBIO", trade_id="1", account="A", pair="USD/BRL",
                    direction="SELL", quantity="1234567890123456789012345678.000001",
                    gwm_rate="5.42512345678901234567890123456", ib_rate="5.42512345678901234567890123455")
        trade = Trade.from_source(data)
        self.assertEqual(trade.signed_quantity, Decimal("-1234567890123456789012345678.000001"))
        self.assertEqual(cambio_pnl(trade), Decimal("0.01234567890123456789012345678000001"))
        self.assertEqual(trade.raw["quantity"], data["quantity"])

    def test_example_matches_cash_flow_and_pnl(self):
        status, issues, values = self.assess("UG-81034", "CX-24081", "MO-24081-1", "MO-24081-2")
        self.assertEqual((status, issues), ("reconciled", []))
        self.assertEqual(values["ugm_pnl"], Decimal("2500"))
        self.assertEqual(values["cambio_pnl"], Decimal("2500"))
        self.assertEqual(values["mor_cash"], Decimal("2500"))
        self.assertEqual(values["mor_pnl"], Decimal("2500"))
        self.assertEqual(values["mor_quantity"], 0)

    def test_boundaries_and_settlement_warning(self):
        status, issues, values = self.assess("UG-81075", "CX-24136", "MO-24136-1", "MO-24136-2")
        self.assertEqual(status, "reconciled")
        self.assertEqual(issues, ["SETTLEMENT_DATE_MISMATCH"])
        self.assertEqual(values["pnl_difference"], Decimal("2.00"))
        next(row for row in self.rows if row["trade_id"] == "UG-81075")["pnl"] = "1997.9999"
        status, issues, values = self.assess("UG-81075", "CX-24136", "MO-24136-1", "MO-24136-2")
        self.assertEqual(status, "exception")
        self.assertIn("PNL_BREAK", issues)
        self.assertEqual(values["pnl_difference"], Decimal("2.0001"))

    def test_residual_cash_is_retained_without_becoming_mor_pnl(self):
        status, issues, values = self.assess("UG-81063", "CX-24115", "MO-24115-1", "MO-24115-2")
        self.assertEqual((status, issues), ("exception", ["MOR_EXPOSURE_BREAK"]))
        self.assertEqual(values["mor_quantity"], Decimal("-25000"))
        self.assertEqual(values["mor_cash"], Decimal("137812.5000"))
        self.assertIsNone(values["mor_pnl"])
        status, issues, values = self.assess("UG-81063", "CX-24115", "MO-24115-1", "MO-24115-2", "MO-24115-A")
        self.assertEqual((status, issues), ("reconciled", []))
        self.assertEqual(values["mor_pnl"], Decimal("2250"))

    def test_inverted_rates_and_different_foreign_currencies_never_net(self):
        for pairs in [("BRL/USD",) * 4, ("USD/BRL", "USD/BRL", "USD/BRL", "EUR/BRL")]:
            with self.subTest(pairs=pairs):
                ids = ("UG-81034", "CX-24081", "MO-24081-1", "MO-24081-2")
                for trade_id, pair in zip(ids, pairs):
                    next(row for row in self.rows if row["trade_id"] == trade_id)["pair"] = pair
                status, issues, values = self.assess(*ids)
                self.assertEqual(status, "exception")
                self.assertIn("UNSUPPORTED_CURRENCY_CONVENTION", issues)
                self.assertIsNone(values["mor_pnl"])
                self.assertIsNone(values["cambio_difference"])

    def test_pair_and_declared_quote_convention_must_agree(self):
        cambio = next(row for row in self.rows if row["trade_id"] == "CX-24081")
        cambio["rate_convention"] = "FOREIGN_PER_BRL"
        self.assertIsNone(cambio_pnl(Trade.from_source(cambio)))
        _, issues, _ = self.assess("UG-81034", "CX-24081", "MO-24081-1", "MO-24081-2")
        self.assertIn("UNSUPPORTED_CURRENCY_CONVENTION", issues)


class RepositoryTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "fx.db"
        self.rows = mock_data.load_trades()
        self.repo = fixture_repo(self.db, self.rows, seed=mock_data.seed_connections, demo=True)
        self.state, _, _ = self.repo.workspace()

    def key(self, trade_id):
        return get_trade(self.rows, trade_id).key

    def act(self, kind, *, actor="Trader", expected_error=None, **fields):
        self.state, receipt, undo = self.repo.workspace(
            {"type": kind, "revision": self.state["revision"], **fields}, actor=actor,
        )
        if expected_error:
            self.assertTrue(receipt["error"])
            self.assertIn(expected_error, receipt["text"])
        else:
            self.assertFalse(receipt.get("error"), receipt)
        return undo

    def decide(self, kind, first, second, **fields):
        edge = link_for(self.state, self.key(first), self.key(second))
        return self.act(kind, link_id=edge["id"], link_version=edge["version"], **fields)

    def test_one_to_many_and_negative_pnl(self):
        chain = group_for(self.state, self.key("UG-81039"))
        self.assertEqual(chain["status"], "reconciled")
        self.assertEqual(len(chain["columns"]["CAMBIO"]), 2)
        self.assertEqual(len(chain["columns"]["MOR"]), 4)
        self.assertEqual(chain["figures"]["ugm_quantity"], "-1,000,000")
        self.assertEqual(chain["figures"]["cambio_quantity"], "+1,000,000")
        self.assertEqual(chain["figures"]["mor_pnl"], "-2,800.00")

    def test_suggestions_need_confirming_before_manual_chain_reconciles(self):
        ugm, cambio = self.key("UG-81042"), self.key("CX-24101")
        self.assertNotEqual(group_for(self.state, ugm)["id"], group_for(self.state, cambio)["id"])
        self.act("link", source=ugm, target=cambio)
        self.assertIn("UNCONFIRMED_LINK", group_for(self.state, ugm)["exceptions"])
        for leg in ["MO-24101-1", "MO-24101-2"]:
            self.decide("confirm", "CX-24101", leg)
        self.assertEqual(group_for(self.state, ugm)["status"], "reconciled")

    def test_split_undo_and_book_dates(self):
        ugm, cambio = self.key("UG-81039"), self.key("CX-24087")
        undo = self.decide("remove", "UG-81039", "CX-24087")
        self.assertNotEqual(group_for(self.state, ugm)["id"], group_for(self.state, cambio)["id"])
        self.assertEqual(len(group_for(self.state, ugm)["columns"]["CAMBIO"]), 1)
        self.assertEqual(len(group_for(self.state, cambio)["links"]), 2)
        self.act("undo", **undo, actor="Someone else", expected_error="no longer")
        self.act("undo", **undo)
        self.assertEqual(group_for(self.state, ugm)["id"], group_for(self.state, cambio)["id"])
        for trade_id, expected in [("MO-24087-1", "2026-12-09"), ("MO-24087-2", "2026-12-10")]:
            self.assertEqual(self.state["trades"][self.key(trade_id)]["raw"]["book_date"], expected)

    def test_manual_adjustment_resolves_exposure(self):
        self.act("link", source=self.key("MO-24115-A"), target=self.key("CX-24115"))
        group = group_for(self.state, self.key("UG-81063"))
        self.assertEqual(group["status"], "reconciled")
        self.assertEqual(group["figures"]["mor_pnl"], "+2,250.00")
        self.assertEqual(len(group["columns"]["MOR"]), 3)

    def test_pnl_warning_spread_keeps_precision_beyond_cents(self):
        next(row for row in self.rows if row["trade_id"] == "UG-81075")["pnl"] = "1997.9999"
        state, _, _ = self.repo.workspace()
        group = group_for(state, self.key("UG-81075"))
        self.assertIn("PNL_BREAK", group["exceptions"])
        self.assertEqual(group["figures"]["pnl_difference"], "2.0001")

    def test_empty_restored_schema_initializes_workspace(self):
        path = self.db.parent / "schema-only.db"
        with closing(sqlite3.connect(path)) as conn:
            conn.executescript(SOURCE_SCHEMA)
        state, _, _ = fixture_repo(path, self.rows).workspace()
        self.assertEqual(state["summary"]["ugm"], 10)

    def test_date_range_filters_dt_begin_and_pads_candidate_windows(self):
        dates = {
            "UG-81034": "2026-12-03",
            "UG-81039": "2026-12-05",
            "UG-81042": "2026-12-02",
            "CX-24081": "2026-11-28",
            "CX-24082": "2026-11-27",
            "CX-24087": "2026-12-10",
            "MO-24081-1": "2026-12-10",
            "MO-24081-2": "2026-12-11",
            "MO-4106": None,
        }
        for row in self.rows:
            if row["trade_id"] in dates:
                row["dt_begin"] = dates[row["trade_id"]]
        state, _, _ = self.repo.workspace(date_range=["2026-12-03", "2026-12-05"])
        self.assertEqual(state["date_windows"], {
            "UGM": ["2026-12-03", "2026-12-05"],
            "CAMBIO": ["2026-11-28", "2026-12-10"],
            "MOR": ["2026-11-28", "2026-12-10"],
        })
        self.assertEqual(state["summary"]["ugm"], 2)
        self.assertEqual(state["summary"]["reconciled"], 2)
        test_keys = {self.key(trade_id) for trade_id in dates}
        self.assertEqual(set(state["trades"]) & test_keys, {
            self.key(trade_id) for trade_id in ["UG-81034", "UG-81039", "CX-24081", "CX-24087", "MO-24081-1"]
        })
        group = group_for(state, self.key("UG-81034"))
        self.assertEqual(group["hidden_trades"], 1)
        self.assertEqual(len(group["links"]), 2)
        self.assertEqual(group["figures"]["mor_pnl"], "+2,500.00")
        hidden_ugm_group = group_for(state, self.key("CX-24136"))
        self.assertEqual(hidden_ugm_group["columns"]["UGM"], [])
        self.assertTrue(hidden_ugm_group["has_ugm"])
        full, _, _ = self.repo.workspace()
        self.assertEqual(full["revision"], state["revision"])
        self.assertEqual(full["summary"]["ugm"], 10)
        self.assertIn(self.key("MO-4106"), full["trades"])

    def test_pnl_periods_use_full_month_and_follow_account_and_currency_filters(self):
        dates = {"UG-81034": "2026-12-03", "UG-81039": "2026-12-05",
                 "UG-81042": "2026-12-02", "UG-81045": "2026-11-30"}
        for row in self.rows:
            if row["trade_id"] in dates:
                row["dt_begin"] = dates[row["trade_id"]]

        def scopes_for_day():
            model, _, _ = self.repo.workspace(date_range=["2026-12-05", "2026-12-05"])
            self.assertEqual(model["summary"]["ugm"], 1)
            self.assertEqual(model["pnl_report"]["as_of"], "2026-12-05")
            return {(row["account"], row["currency"]): (row["dly"], row["mtd"])
                    for row in model["pnl_report"]["scopes"]}

        scopes = scopes_for_day()
        self.assertEqual(scopes[None, None], ("-2,800.00", "+1,512.50"))
        self.assertEqual(scopes["710482", None], ("-2,800.00", "-300.00"))
        self.assertEqual(scopes[None, "EUR"], ("+0.00", "+1,812.50"))
        self.assertEqual(scopes["710482", "USD"], ("-2,800.00", "-300.00"))

        next(row for row in self.rows if row["trade_id"] == "UG-81034")["pnl"] = None
        self.assertEqual(scopes_for_day()["710482", "USD"], ("-2,800.00", None))

    def test_rejection_and_manual_removal_do_not_return_on_refresh(self):
        self.decide("reject", "CX-24101", "MO-24101-1")
        self.decide("remove", "CX-24081", "MO-24081-1")
        self.rows[:] = [row for row in self.rows if row["trade_id"] != "UG-81105"]
        state, _, _ = ReconRepository(self.db, lambda: self.rows).workspace()
        for cambio, mor in [("CX-24101", "MO-24101-1"), ("CX-24081", "MO-24081-1"),
                            ("CX-24150", "MO-24150-1")]:
            self.assertNotIn(self.key(mor), group_for(state, self.key(cambio))["columns"]["MOR"])
        with closing(sqlite3.connect(self.db)) as conn:
            events = [event for (payload,) in conn.execute("SELECT RECON_LINKS FROM FX_CAMBIO")
                      for link in json.loads(payload) for event in link["EVENTS"]
                      if event["ACTION"] in ("reject", "remove")]
        statuses = [(event["PREVIOUS_STATUS"], event["NEW_STATUS"], event["ACTOR"])
                    for event in sorted(events, key=lambda event: event["AT"])]
        self.assertEqual(statuses, [("suggested", "rejected", "Trader"), ("confirmed", "removed", "Trader")])

    def test_ambiguity_stays_manual_and_updates_on_source_refresh(self):
        first = self.key("CX-24151")
        self.assertIn("AMBIGUOUS_REFERENCE_ID", group_for(self.state, first)["exceptions"])
        self.assertFalse(group_for(self.state, first)["links"])
        for leg in ("MO-24151-1", "MO-24151-2"):
            self.act("link", source=first, target=self.key(leg))
        self.assertNotIn("AMBIGUOUS_REFERENCE_ID", group_for(self.state, first)["exceptions"])
        next(row for row in self.rows if row["trade_id"] == "MO-24151-1")["account"] = "new account"
        state, _, _ = self.repo.workspace()
        self.assertNotIn(self.key("MO-24151-1"), group_for(state, first)["columns"]["MOR"])

    def test_server_rejects_invalid_topologies(self):
        cases = [
            ("UG-81034", "CX-24101", "same account"),
            ("UG-81034", "UG-81039", "adjacent column"),
            ("UG-81034", "MO-24081-1", "through Câmbio"),
            ("UG-81034", "CX-24081", "already connected"),
            ("UG-81034", "CX-24082", "only one UGM"),
            ("MO-4106", "CX-24103", "Resolve the client account"),
            ("UG-81045", "CX-24101", "same currency pair"),
        ]
        for source, target, reason in cases:
            with self.subTest(source=source, target=target):
                self.act("link", source=self.key(source), target=self.key(target), expected_error=reason)

    def test_bulk_actions_preserve_trades_and_require_dissolve_confirmation(self):
        key = self.key("CX-24081")
        self.act("dissolve", trade=key, expected_error="Confirm before")
        self.act("unlink_trade", trade=key)
        self.assertFalse(group_for(self.state, key)["links"])
        cases_before = len(self.state["trades"])
        self.act("dissolve", trade=self.key("UG-81039"), confirmed=True)
        self.assertEqual(len(self.state["trades"]), cases_before)
        self.assertFalse(group_for(self.state, self.key("CX-24082"))["links"])

    def test_concurrent_changes_do_not_silently_overwrite(self):
        revision = self.state["revision"]
        links = [link_for(self.state, self.key("CX-24101"), self.key(f"MO-24101-{leg}")) for leg in [1, 2]]

        def update(args):
            index, edge = args
            return self.repo.workspace(
                {"type": "confirm", "revision": revision, "link_id": edge["id"], "link_version": edge["version"]},
                actor=f"Trader {index}",
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(update, enumerate(links)))
        receipts = [message for _, message, _ in results]
        self.assertEqual(sum(bool(message.get("error")) for message in receipts), 1)
        self.assertEqual(sum("workspace changed" in message["text"] for message in receipts), 1)
        state, _, _ = self.repo.workspace()
        statuses = [link["status"] for link in group_for(state, self.key("CX-24101"))["links"]]
        self.assertCountEqual(statuses, ["confirmed", "suggested"])

    def test_trade_ids_can_repeat_across_systems(self):
        rows = [dict(row, trade_id="shared-id") for row in self.rows
                if row["trade_id"] in ("UG-81034", "CX-24081", "MO-24081-1")]
        repo = fixture_repo(self.db.parent / "duplicate-source-ids.db", rows)
        state, _, _ = repo.workspace()
        self.assertEqual(len(state["trades"]), 3)
        self.assertEqual(len(state["groups"]), 2)
        self.assertEqual(len([link for group in state["groups"] for link in group["links"]]), 1)


class SQLiteSourceTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "fx.db"
        self.repo = ReconRepository(self.db)

    def insert(self, table, **fields):
        columns = ", ".join(fields)
        placeholders = ", ".join("?" for _ in fields)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(f"INSERT INTO {table} ({columns}) VALUES ({placeholders})", tuple(fields.values()))

    def change(self, model, kind, **values):
        state, receipt, _ = self.repo.workspace(
            {"type": kind, "revision": model["revision"], **values}, actor="Trader",
        )
        self.assertFalse(receipt.get("error"), receipt)
        return state

    def load_chain(self):
        self.insert("FX_UGM", ID="0001", ACCOUNT="710482", DT_REF="2026-12-15", VLR_BRL="5425000.00",
                    VLR_ME="1000000", CURRENCY="USD", DIRECTION="Compra", DT_SETTLEMENT="2026-12-17",
                    SPREAD="0.0500", PNL="2500.00", FX_GWM="5.4250", FX_IB="5.4225")
        self.insert("FX_CAMBIO", ID="0001", ACCOUNT="710482", DT_START="2026-12-16T09:00:00",
                    VLR_BRL="5425000.0000", VLR_ME="1000000", CURRENCY="USD", DIRECTION="V",
                    DT_SETTLEMENT="2026-12-17", FX_GWM="5.4250", FX_IB="5.4225")
        self.insert("FX_MOR", ID_MOR="0001", ID_CAMBIO="0001", DT_START="2026-12-16",
                    DT_SETTLEMENT="2026-12-17", DT_BOOK="2026-12-18", VLR_BRL="5425000",
                    VLR_ME="-1000000", CURRENCY="USD", FX_GWM="5.4250")
        self.insert("FX_MOR", ID_MOR="0002", ID_CAMBIO="0001", DT_START="2026-12-16",
                    DT_SETTLEMENT="2026-12-17", DT_BOOK="2026-12-19", VLR_BRL="-5422500",
                    VLR_ME="1000000", CURRENCY="USD", FX_IB="5.4225")

    def test_new_tables_drive_reconciliation_and_expose_original_fields(self):
        empty, _, _ = self.repo.workspace()
        self.assertFalse(empty["demo"])
        self.assertEqual(empty["source_trade_count"], 0)
        self.load_chain()
        state, _, _ = self.repo.workspace(date_range=["2026-12-15", "2026-12-15"])
        self.assertEqual(state["source_trade_count"], 4)
        ugm, cambio, first, second = (next(key for key, trade in state["trades"].items()
                                           if (trade["system"], trade["trade_id"]) == pair)
                                     for pair in [("UGM", "0001"), ("CAMBIO", "0001"),
                                                  ("MOR", "0001"), ("MOR", "0002")])
        self.assertEqual(state["trades"][ugm]["raw"]["SPREAD"], "0.0500")
        self.assertEqual(state["trades"][cambio]["raw"]["VLR_BRL"], "5425000.0000")
        self.assertEqual(state["trades"][cambio]["raw"]["VLR_ME"], "1000000")
        self.assertEqual(state["trades"][cambio]["fields"]["quantity"], "-1,000,000")
        self.assertEqual(state["trades"][cambio]["fields"]["dt_begin"], "2026-12-16")
        self.assertEqual(state["trades"][first]["account"], "710482")
        self.assertEqual(state["trades"][first]["direction"], "Sell")
        self.assertEqual(state["trades"][second]["direction"], "Buy")
        self.assertEqual(state["trades"][second]["fields"]["fx_rate"], "5.4225")
        for key, day in [(first, "2026-12-18"), (second, "2026-12-19")]:
            self.assertEqual(state["trades"][key]["fields"]["book_date"], day)
            self.assertEqual(state["trades"][key]["raw"]["DT_BOOK"], day)
            edge = link_for(state, cambio, key)
            self.assertEqual(edge["status"], "suggested")
            self.assertEqual(edge["reference"], "0001")
            state = self.change(state, "confirm", link_id=edge["id"], link_version=edge["version"])
        state = self.change(state, "link", source=ugm, target=cambio)
        group = group_for(state, ugm)
        self.assertEqual(group["status"], "reconciled")
        self.assertEqual(group["figures"]["mor_pnl"], "+2,500.00")
        state, _, _ = ReconRepository(self.db).workspace()
        self.assertEqual(group_for(state, ugm)["status"], "reconciled")

    def test_mor_arrival_before_cambio_and_conflicting_account(self):
        self.repo.workspace()
        self.insert("FX_MOR", ID_MOR="early", ID_CAMBIO="parent", CURRENCY="USD", VLR_ME="-10", FX_GWM="5")
        self.insert("FX_MOR", ID_MOR="conflict", ID_CAMBIO="parent", ACCOUNT="other", CURRENCY="USD",
                    VLR_ME="10", FX_IB="4")
        state, _, _ = self.repo.workspace()
        early = next(key for key, trade in state["trades"].items() if trade["trade_id"] == "early")
        self.assertFalse(state["trades"][early]["account"])
        self.assertFalse(group_for(state, early)["links"])
        self.insert("FX_CAMBIO", ID="parent", ACCOUNT="account", CURRENCY="USD", VLR_ME="10",
                    DIRECTION="SELL", FX_GWM="5", FX_IB="4")
        state, _, _ = self.repo.workspace()
        self.assertEqual(state["trades"][early]["account"], "account")
        self.assertEqual(len(group_for(state, early)["links"]), 1)
        conflict = next(key for key, trade in state["trades"].items() if trade["trade_id"] == "conflict")
        self.assertFalse(state["trades"][conflict]["account"])
        self.assertFalse(group_for(state, conflict)["links"])
        self.assertIn("AMBIGUOUS_REFERENCE_ID", group_for(state, conflict)["exceptions"])

    def test_migration_moves_live_links_and_drops_legacy_tables(self):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.executescript(SOURCE_SCHEMA.replace(",\n    RECON_LINKS TEXT NOT NULL DEFAULT '[]'", ""))
            conn.executescript("""
                CREATE TABLE FX_RECON_STATE (ID INTEGER PRIMARY KEY);
                CREATE TABLE FX_RECON_TRADE (TRADE_KEY TEXT PRIMARY KEY);
                CREATE TABLE FX_RECON_CONNECTION (
                    ID INTEGER PRIMARY KEY, SOURCE_KEY TEXT, TARGET_KEY TEXT, METHOD TEXT, STATUS TEXT,
                    REFERENCE_ID TEXT, CREATED_AT TEXT, CREATED_BY TEXT, UPDATED_AT TEXT, UPDATED_BY TEXT,
                    VERSION INTEGER, SUPPRESSED INTEGER
                );
                CREATE TABLE FX_RECON_CONNECTION_EVENT (
                    ID INTEGER PRIMARY KEY, CONNECTION_ID INTEGER REFERENCES FX_RECON_CONNECTION(ID),
                    ACTION TEXT, PREVIOUS_STATUS TEXT, NEW_STATUS TEXT, METHOD TEXT, REFERENCE_ID TEXT,
                    AT TEXT, ACTOR TEXT, VERSION INTEGER
                );
                INSERT INTO FX_RECON_CONNECTION VALUES
                    (1, '["UGM","FX_UGM:0001"]', '["CAMBIO","FX_CAMBIO:0001"]', 'manual', 'confirmed',
                     '', '2026-12-15', 'Trader', '2026-12-15', 'Trader', 1, 0),
                    (2, '["CAMBIO","FX_CAMBIO:0001"]', '["MOR","FX_MOR:0002"]', 'automatic', 'rejected',
                     '0001', '2026-12-14', 'Trader', '2026-12-15', 'Trader', 2, 1),
                    (3, '["UGM","0001"]', '["CAMBIO","0001"]', 'manual', 'confirmed',
                     '', '2026-12-15', 'Demo setup', '2026-12-15', 'Demo setup', 1, 0);
                INSERT INTO FX_RECON_CONNECTION_EVENT VALUES
                    (1, 1, 'link', NULL, 'confirmed', 'manual', '', '2026-12-15', 'Trader', 1),
                    (2, 2, 'reject', 'suggested', 'rejected', 'automatic', '0001', '2026-12-15', 'Trader', 2),
                    (3, 3, 'seed', NULL, 'confirmed', 'manual', '', '2026-12-15', 'Demo setup', 1);
            """)
        self.load_chain()
        state, _, _ = self.repo.workspace()
        rows = self.connection_payload()
        self.assertEqual({row["ID"] for row in rows if row["ID"] in ("1", "2", "3")}, {"1", "2"})
        self.assertEqual(rows[0]["EVENTS"][0]["ACTOR"], "Trader")
        self.assertTrue(next(row for row in rows if row["ID"] == "2")["SUPPRESSED"])
        self.assertEqual({link["status"] for group in state["groups"] for link in group["links"]},
                         {"confirmed", "suggested"})
        with closing(sqlite3.connect(self.db)) as conn:
            tables = {row[0] for row in conn.execute("""
                SELECT name FROM sqlite_master WHERE type = 'table' AND name GLOB 'FX_*'
            """)}
        self.assertEqual(tables, {"FX_UGM", "FX_CAMBIO", "FX_MOR"})
        reloaded, _, _ = self.repo.workspace()
        self.assertEqual(reloaded["revision"], state["revision"])

    def connection_payload(self):
        with closing(sqlite3.connect(self.db)) as conn:
            payload = conn.execute("SELECT RECON_LINKS FROM FX_CAMBIO WHERE ID = '0001'").fetchone()[0]
        return json.loads(payload)
