"""Financial, state and concurrency regression coverage for derivative execution."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest

from services.derivatives_rfq_state import blank, leg
from services.derivatives_execution.calculations import (
    adjust_premium, calculate_executed_size, calculate_gross_revenue, decimal_value, final_suggestions,
)
from services.derivatives_execution.grids import columns, grid_rows, metrics
from services.derivatives_execution.repository import ensure_schema
from services.derivatives_execution.workflow import STATES, apply, snapshot, source_key, statuses
from services.derivatives_strategy import strategy_from_draft

APS = {"role": "APS", "user": "APS User"}
UGM = {"role": "trader", "user": "UGM User"}
MASTER = {"role": "master", "user": "UGM Master"}


def terms():
    draft = blank()
    draft.update(underlying="PETR4", strategy="Seagull", reference=38.5, size=250000,
                 size_unit="Shares", unit="Percentage", underlying_enabled=False)
    draft["legs"] = [dict(leg(), strike=110, maturity="2027-03-19"),
                     dict(leg(), direction="Sell", strike=140, maturity="2027-03-19"),
                     dict(leg(), direction="Sell", option="Put", strike=90, barrier="KI",
                          level=75, observation="European", rebate=0, maturity="2027-03-19")]
    return strategy_from_draft(draft)


class CalculationTests(unittest.TestCase):
    def test_executed_size_uses_the_quote_ratio_and_retains_full_size_at_target(self):
        self.assertEqual(calculate_executed_size("1000", "420", "210", "-42"), "500")
        self.assertEqual(calculate_executed_size("45", "16", "16", "35"), "45")
        self.assertEqual(calculate_executed_size("45", "16", "20", "35"), "45")
        self.assertEqual(calculate_executed_size("45", "0", "0", "0"), "45")
        self.assertIsNone(calculate_executed_size("45", "16", None, "35"))

    def test_directional_price_adjustments(self):
        for value, side, unit, delta, pm, result in [
            (".385", "Bid", "Nominal", "42", "38.46", ("0.4018", "Bid", "-0.0168")),
            (".385", "Bid", "Nominal", "42", "38.40", ("0.4270", "Bid", "-0.0420")),
            (".10", "Bid", "Nominal", "42", "39", ("0.1100", "Ask", "0.2100")),
            (".10", "Ask", "Nominal", "-42", "39", ("0.1100", "Bid", "-0.2100")),
            (".385", "Ask", "Nominal", "-42", "38.46", ("0.4018", "Ask", "0.0168")),
            (".21", "Bid", "Nominal", "42", "39", ("0.0000", None, "0.2100")),
            (".10", "Ask", "Nominal", "42", "38.5", ("0.1000", "Ask", "0.0000")),
            ("1", "Bid", "Percentage", "42", "38.46", ("0.4018", "Bid", "-0.0168")),
        ]:
            with self.subTest(side=side, delta=delta, pm=pm, value=value):
                self.assertEqual(adjust_premium(value, side, unit, delta, pm, "38.5"), result)

    def test_revenue_signed_cases_and_localized_numbers(self):
        for mm, ms, cross, cs, expected in [
            (".40", "Bid", ".30", "Bid", "10000.00"), (".30", "Ask", ".40", "Ask", "10000.00"),
            (".05", "Bid", ".05", "Ask", "10000.00"), ("0", None, ".10", "Ask", "10000.00"),
            (".10", "Bid", "0", None, "10000.00"), (".40", "Bid", ".50", "Bid", "-10000.00"),
        ]:
            with self.subTest(mm=mm, ms=ms, cross=cross, cs=cs):
                self.assertEqual(calculate_gross_revenue(mm, ms, cross, cs, "100000")[1], expected)
        self.assertEqual(decimal_value("1.234,5678"), Decimal("1234.5678"))
        self.assertEqual(decimal_value("1,234.5678"), Decimal("1234.5678"))
        for invalid in ("", "NaN", "0,1.23", True):
            with self.assertRaises(ValueError):
                decimal_value(invalid)

    def test_percentages_linked_fixed_and_pending_solves(self):
        strategy = terms()
        strategy.update(premium=1, side="Bid")
        quote = dict(value="75", unit="Percentage", reference="38.5", solve_treatment="Linked")
        strategy["legs"][2]["solve"] = "Barrier Level"
        final = final_suggestions(strategy, quote, "38.46")
        self.assertEqual([final[k] for k in ("leg_0_strike", "leg_1_strike", "leg_2_strike", "leg_2_level", "mm_premium")],
                         ["42.3060", "53.8440", "34.6140", "28.8450", "0.3846"])
        self.assertEqual(final_suggestions(strategy, dict(quote, solve_treatment="Fixed"), "38.46")["leg_2_level"], "28.8750")
        strategy["legs"][2]["solve"] = "Rebate"
        self.assertEqual(final_suggestions(strategy, dict(quote, value="0.5"), "38.46")["leg_2_rebate"], "0.1923")
        strategy["legs"][2]["solve"] = "Strike"
        strategy["zero"] = True
        pending = final_suggestions(strategy, dict(quote, value=None, unit="Nominal", solve_treatment="Pending"), "38.46")
        self.assertIsNone(pending["leg_2_strike"])
        self.assertEqual((pending["mm_premium"], pending["mm_side"]), ("0.0000", None))
        strategy["unit"] = "Nominal"
        fixed = final_suggestions(strategy, dict(quote, value="42.10", unit="Nominal", solve_treatment="Fixed"), "38.46")
        self.assertEqual((fixed["leg_0_strike"], fixed["leg_2_strike"]), ("110.0000", "42.1000"))


class ExecutionWorkflowTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "rfq.sqlite"
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.executescript("""
                CREATE TABLE RFQ (RFQ_ID INTEGER PRIMARY KEY, CLASS, SEC_NAME, RFQ_JSON, STR_RESPONSE,
                                  QTY, VOLUME, REQUESTER, DT_MATURITY);
                CREATE TABLE RFQ_COUNTERPARTY (TP_TRADE, FL_ACTIVE, NM_COUNTERPARTY);
                INSERT INTO RFQ_COUNTERPARTY VALUES ('Derivative', 1, 'Maker');
            """)
            conn.execute("INSERT INTO RFQ VALUES (1, 'Derivatives', 'PETR4', ?, ?, 250000, NULL, 'APS', '2027-03-19')",
                         (json.dumps(terms()), json.dumps([{"broker name": "Maker", "broker_response": "0.385 Bid / +42%",
                                                           "timestamp": "2026-12-02T12:00"}])))
        ensure_schema(self.path)
        ensure_schema(self.path)

    def read(self, role=APS):
        return snapshot(self.path, 1, role)

    def row(self, identifier):
        return next(r for r in self.read()["allocations"] if r["id"] == identifier)

    def best_response(self, **terms):
        response = {"broker name": "Maker", "broker_response": "0.385 Bid / +42%",
                    "timestamp": "2026-12-02T12:00", "derivative_quote": dict(
                        {"best": True, "unit": "Nominal", "value": ".385", "side": "Bid",
                         "delta": "+42", "delta_unit": "Percentage"}, **terms)}
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("UPDATE RFQ SET STR_RESPONSE=? WHERE RFQ_ID=1", (json.dumps([
                response, {"broker name": "Other Maker", "broker_response": "0.390 Bid",
                           "derivative_quote": dict(response["derivative_quote"], best=False, value=".390")},
            ]),))

    def prepare(self, *, unit="Nominal", value=".385", profile=APS, **changes):
        self.best_response(**dict({"unit": unit, "value": value, "size": "250000",
                                   "percentage_basis": "Linked"}, **changes))
        source = source_key(self.read()["quote_options"][0])
        return apply(self.path, 1, profile, "add", fields={"source": source})

    def test_start_requires_current_ugm_best_quote(self):
        self.best_response(best=False)
        with self.assertRaisesRegex(ValueError, "UGM must mark"):
            apply(self.path, 1, APS, "add", fields={"reference": "38.5"})
        self.best_response()
        selected, other = self.read()["quote_options"]
        with self.assertRaisesRegex(ValueError, "Best quote changed"):
            apply(self.path, 1, APS, "add", fields={"source": source_key(other), "reference": "38.5"})
        self.best_response(value=".387", reference="38.65", size="250000", hedge_side="Sell")
        with self.assertRaisesRegex(ValueError, "Best quote changed"):
            apply(self.path, 1, APS, "add", fields={"source": source_key(selected), "reference": "38.5"})
        self.assertFalse(self.read()["id"])
        latest = self.read()["quote_options"][0]
        execution = apply(self.path, 1, APS, "add", fields={
            "source": source_key(latest), "maker": "Other Maker", "value": ".9", "reference": "40",
            "size": "50", "hedge_side": "Buy", "delta_pct": "-90", "percentage_basis": "Fixed",
        })
        quote = execution["quote"]
        self.assertNotIn("hedge_side", quote)
        self.assertEqual((quote["maker"], quote["value"], quote["reference"], quote["size"],
                          quote["delta_pct"], quote["percentage_basis"]),
                         ("Maker", "0.387", "38.6500", "250000", "42", "Linked"))

    def test_missing_quoted_percentage_delta_requires_ugm_to_update_best_quote(self):
        self.best_response(delta="10000", delta_unit="Quantity")
        source = source_key(self.read()["quote_options"][0])
        with self.assertRaisesRegex(ValueError, "UGM must record signed delta"):
            apply(self.path, 1, APS, "add", fields={"source": source, "delta_pct": "+20"})
        self.assertIsNone(self.read()["id"])

    def test_missing_reference_keeps_premium_pending_in_final_terms(self):
        strategy = terms()
        strategy["reference"] = None
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("UPDATE RFQ SET RFQ_JSON=? WHERE RFQ_ID=1", (json.dumps(strategy),))
        execution = self.prepare(value="1", unit="Percentage")
        self.assertIsNone(execution["quote"]["reference"])
        identifier = self.add()
        self.delta(identifier, "38.46", "1")
        final = self.row(identifier)["final"]
        self.assertEqual(final["leg_0_strike"], "42.3060")
        self.assertIsNone(final["mm_premium"])
        with self.assertRaisesRegex(ValueError, "Premium"):
            self.act(identifier, UGM, 2)
        self.act(identifier, UGM, 2, "edit", mm_premium="0.38", mm_side="Bid")
        self.act(identifier, UGM, 2)
        self.assertEqual(self.row(identifier)["state"], STATES[3])

    def test_existing_estrutura_draft_prefills_missing_terms_and_keeps_manual_edits(self):
        self.prepare(percentage_basis=None)
        identifier = self.add()
        self.delta(identifier, "38.46", "1")
        with closing(sqlite3.connect(self.path)) as conn, conn:
            raw_quote, raw_rows = conn.execute("SELECT ACCEPTED_QUOTE_JSON, ALLOCATIONS_JSON FROM TRADES_OPC").fetchone()
            quote, rows = json.loads(raw_quote), json.loads(raw_rows)
            quote["percentage_basis"] = "Pending"
            rows[0]["final"].update(leg_0_strike=None, leg_1_strike="54.0000")
            rows[0]["manual"] = ["leg_1_strike"]
            conn.execute("UPDATE TRADES_OPC SET ACCEPTED_QUOTE_JSON=?, ALLOCATIONS_JSON=?", (json.dumps(quote), json.dumps(rows)))
        final = self.row(identifier)["final"]
        self.assertEqual(final["leg_0_strike"], "42.3060")
        self.assertEqual(final["leg_1_strike"], "54.0000")
        self.act(identifier, UGM, 2)
        self.assertEqual(self.row(identifier)["final"]["leg_0_strike"], "42.3060")

    def act(self, identifier, role, step, action="confirm", **fields):
        row = self.row(identifier)
        apply(self.path, 1, role, action, step=step, versions={identifier: row["version"]},
              fields={identifier: fields}, note="Confirmado")

    def add(self, size="100000"):
        drafts = [row for row in self.read()["allocations"] if not row.get("account") and row["version"] == 0]
        if not drafts:
            drafts = apply(self.path, 1, APS, "add")["allocations"]
        identifier = drafts[-1]["id"]
        self.act(identifier, APS, 0, "edit", account="00012", size=size, delta_type="Mercado")
        self.act(identifier, APS, 0)
        return identifier

    def delta(self, identifier, average, executed):
        self.act(identifier, MASTER, 1, "edit", executed=executed, average=average)
        self.act(identifier, UGM, 1)

    def test_otd_price_limit_is_optional_and_saved_when_entered(self):
        execution = self.prepare()
        identifier = execution["allocations"][0]["id"]
        self.act(identifier, APS, 0, "edit", account="00012", size="100", delta_type="OTD", limit="50.25")
        self.act(identifier, APS, 0)
        self.assertEqual(self.row(identifier)["limit"], "50.2500")
        self.act(identifier, UGM, 1, "return")
        self.act(identifier, APS, 0, "edit", limit="")
        self.act(identifier, APS, 0)
        self.assertIsNone(self.row(identifier)["limit"])

    def test_executed_size_override_is_saved_per_allocation_and_can_be_cleared(self):
        self.prepare()
        a, b = self.add("1000"), self.add("2000")
        self.act(a, UGM, 1, "edit", executed="210", average="50", executed_size="520")
        self.act(b, UGM, 1, "edit", executed="420", average="55")
        rows = grid_rows(self.read(), 1, True)
        self.assertEqual([(r["requested"], r["balance"], r["executed_size"]) for r in rows],
                         [("420", "210", "520"), ("840", "420", "1000")])
        self.act(a, UGM, 1)
        self.act(a, UGM, 2, "return")
        self.act(a, UGM, 1, "edit", executed="168")
        self.assertEqual(self.row(a)["executed_size"], "520")
        self.act(a, UGM, 1, "edit", executed_size="")
        self.assertEqual(self.row(a)["executed_size"], "400")
        self.act(a, UGM, 1, "return")
        self.assertNotIn("executed_size", self.row(a))
        self.assertEqual(self.row(b)["executed_size"], "1000")

    def test_legacy_execution_keeps_booked_size_until_delta_is_reopened(self):
        self.prepare()
        identifier = self.add("1000")
        self.delta(identifier, "38.46", "210")
        self.act(identifier, UGM, 2)
        self.act(identifier, APS, 3, "confirm", cross=".30", cross_side="Bid")
        stored = self.row(identifier)
        stored.pop("executed_size")
        stored["revenue"] = "101.80"
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("UPDATE TRADES_OPC SET ALLOCATIONS_JSON=?", (json.dumps([stored]),))
        self.assertEqual((self.row(identifier)["executed_size"], self.row(identifier)["revenue"]), ("1000", "101.80"))
        for step in (4, 3, 2):
            self.act(identifier, MASTER, step, "return")
        self.assertEqual(self.row(identifier)["executed_size"], "500")

    def test_full_workflow_and_late_allocations(self):
        self.assertEqual(statuses(self.path), {})
        self.prepare()
        a, b = self.add(), self.add("150000")
        self.assertEqual(self.row(a)["requested"], "42000")
        self.delta(a, "38,4600", "21000")
        self.assertEqual(self.row(a)["size"], "100000")
        self.assertEqual(self.row(a)["executed_size"], "50000")
        self.assertEqual(self.row(a)["state"], STATES[2])
        self.delta(b, "38,4000", "63000")
        for identifier in (a, b):
            self.act(identifier, UGM, 2)
        self.act(a, APS, 3, "edit", cross=".3000", cross_side="Bid")
        self.act(a, APS, 3)
        self.assertEqual([r["state"] for r in self.read()["allocations"]], [STATES[4], STATES[3]])
        self.act(b, APS, 3, "edit", cross=".3200", cross_side="Bid")
        self.act(b, APS, 3)
        self.assertEqual(statuses(self.path), {"1": "Completed"})
        rows = self.read()["allocations"]
        self.assertEqual([r["revenue"] for r in rows], ["5090.00", "16050.00"])
        self.assertEqual(metrics(rows), (Decimal("200000"), 2, Decimal("0.1057"), Decimal("21140.00")))
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("UPDATE RFQ SET RFQ_JSON=NULL, STR_RESPONSE=NULL WHERE RFQ_ID=1")
            self.assertEqual({v[0] for v in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")},
                             {"RFQ", "RFQ_COUNTERPARTY", "TRADES_OPC"})
        self.assertEqual(self.read(MASTER)["quote"]["source"]["text"], "0.385 Bid / +42%")
        self.assertEqual(self.read()["original"]["strategy"], terms())
        c = self.add()
        self.assertEqual(self.row(c)["account"], "00012")
        self.assertEqual(self.read()["allocations"][:2], rows)
        self.assertEqual(statuses(self.path), {"1": "In Execution"})
        self.assertEqual(sum(row["state"] == STATES[4] for row in grid_rows(self.read(), 4, False)), 2)
        for step, role in enumerate((APS, UGM, UGM, APS)):
            with self.assertRaisesRegex(ValueError, "changed by another user"):
                self.act(a, role, step, "edit")
        self.assertEqual(len([e for e in self.read()["events"] if e["action"] == "Cross confirmed"]), 2)

    def test_return_reopens_previous_step_and_invalidates_only_downstream_values(self):
        self.prepare()
        identifier, other_id = self.add(), self.add()
        other = self.row(other_id)
        self.delta(identifier, "38.46", "42")
        self.act(identifier, UGM, 2)
        self.act(identifier, APS, 3, "edit", cross=".3000", cross_side="Bid")
        self.act(identifier, APS, 3)
        completed = self.row(identifier)

        self.act(identifier, APS, 4, "return")
        self.assertEqual(self.row(identifier)["cross"], "0.3000")
        self.assertNotIn("revenue", self.row(identifier))
        self.assertEqual(metrics(self.read()["allocations"])[1], 0)
        with self.assertRaisesRegex(ValueError, "changed by another user"):
            apply(self.path, 1, UGM, "return", step=4, versions={identifier: completed["version"]})

        self.act(identifier, APS, 3, "return")
        self.assertNotIn("cross", self.row(identifier))
        self.assertEqual(self.row(identifier)["final"], completed["final"])
        self.act(identifier, UGM, 2, "return")
        self.assertNotIn("final", self.row(identifier))
        self.assertEqual(self.row(identifier)["executed"], "42")
        self.assertEqual(self.row(identifier)["average"], "38.4600")
        self.act(identifier, UGM, 1, "return")
        self.assertEqual(self.row(identifier)["state"], STATES[0])
        self.assertEqual(self.row(identifier)["size"], "100000")
        self.assertNotIn("executed", self.row(identifier))
        self.assertEqual(self.row(other_id), other)
        returns = [event for event in self.read()["events"] if event["action"] == "Allocation returned"]
        self.assertEqual([event["next_state"] for event in returns], list(reversed(STATES[:-1])))
        self.assertEqual(returns[0]["allocations"][0]["values"]["revenue"], completed["revenue"])
        self.assertEqual(returns[0]["note"], "Confirmado")

    def test_confirm_uses_pending_editor_values_before_or_after_autosave(self):
        execution = self.prepare()
        identifier = execution["allocations"][0]["id"]
        self.act(identifier, APS, 0, "confirm", account="00012", size="100000")
        self.assertEqual(self.row(identifier)["requested"], "42000")
        self.delta(identifier, "38.46", "42000")
        self.act(identifier, UGM, 2, "return")
        stale = {identifier: self.row(identifier)["version"]}
        changes = {identifier: {"average": "39.10"}}
        apply(self.path, 1, UGM, "edit", step=1, versions=stale, fields=changes)
        apply(self.path, 1, UGM, "confirm", step=1, versions=stale, fields=changes)
        self.assertEqual(self.row(identifier)["average"], "39.1000")
        self.assertEqual(self.row(identifier)["final"]["leg_0_strike"], "43.0100")

        self.act(identifier, UGM, 2, "return")
        stale = {identifier: self.row(identifier)["version"]}
        changes = {identifier: {"average": "40"}}
        apply(self.path, 1, UGM, "confirm", step=1, versions=stale, fields=changes)
        apply(self.path, 1, UGM, "edit", step=1, versions=stale, fields=changes)
        self.assertEqual(self.row(identifier)["average"], "40.0000")
        self.assertEqual(self.row(identifier)["final"]["leg_0_strike"], "44.0000")
        self.assertEqual(self.row(identifier)["state"], STATES[2])

        self.act(identifier, UGM, 2, "confirm", mm_premium="0.39", mm_side="Bid")
        self.act(identifier, APS, 3, "confirm", cross="0.30", cross_side="Bid")
        self.assertEqual(self.row(identifier)["revenue"], "9000.00")

    def test_financial_rfq_fixed_nominal_terms_and_per_account_cross(self):
        strategy = terms()
        strategy.update(unit="Nominal", size_unit="Financial", size=30000000)
        strategy["legs"][0]["strike"] = 42.35
        strategy["legs"][1]["strike"] = 53.90
        strategy["legs"][2].update(strike=34.65, level=28.88)
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("UPDATE RFQ SET RFQ_JSON=?, QTY=NULL, VOLUME=30000000 WHERE RFQ_ID=1",
                         (json.dumps(strategy),))
        self.prepare(size=None)
        a, b = self.add(), self.add("150000")
        for identifier, average, cross in ((a, "38.46", ".3000"), (b, "38.40", ".3200")):
            self.delta(identifier, average, self.row(identifier)["requested"])
            final = self.row(identifier)["final"]
            self.assertEqual((final["leg_0_strike"], final["leg_1_strike"], final["leg_2_strike"], final["leg_2_level"]),
                             ("42.3500", "53.9000", "34.6500", "28.8800"))
            self.assertNotIn("hedge_side", self.row(identifier))
            self.act(identifier, UGM, 2)
            self.act(identifier, APS, 3, "edit", cross=cross, cross_side="Bid")
        self.assertEqual([(row["cross"], row["cross_side"]) for row in self.read()["allocations"]],
                         [("0.3000", "Bid"), ("0.3200", "Bid")])
        self.act(a, APS, 3)
        with self.assertRaisesRegex(ValueError, "changed by another user"):
            self.act(a, APS, 3, "edit", cross=".3200", cross_side="Bid")
        self.act(b, APS, 3)
        self.assertEqual(metrics(self.read()["allocations"]), (Decimal("250000"), 2, Decimal("0.1049"), Decimal("26230.00")))

    def test_linked_percentage_barrier_per_account_and_explicit_pending_terms(self):
        strategy = terms()
        strategy.update(premium=1, side="Bid")
        strategy["legs"][2].update(level=None, solve="Barrier Level", solve_group=1)
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("UPDATE RFQ SET RFQ_JSON=? WHERE RFQ_ID=1", (json.dumps(strategy),))
        self.prepare(value="75", unit="Percentage", solve_treatment="Linked", target_premium_basis="Linked")
        a, b = self.add(), self.add("150000")
        for identifier, executed, average, expected in (
            (a, "1", "38.46", ("42.3060", "53.8440", "34.6140", "28.8450", "0.3846")),
            (b, "2300", "38.40", ("42.2400", "53.7600", "34.5600", "28.8000", "0.3840")),
        ):
            self.delta(identifier, average, executed)
            final = self.row(identifier)["final"]
            keys = ("leg_0_strike", "leg_1_strike", "leg_2_strike", "leg_2_level", "mm_premium")
            self.assertEqual(tuple(final[key] for key in keys), expected)
            self.assertEqual(final["mm_side"], "Bid")
        snapshot_data = self.read()
        self.assertEqual([(row["id"], row["executed"], row["average"])
                          for row in grid_rows(snapshot_data, 2, True)],
                         [(a, "1", "38.4600"), (b, "2300", "38.4000")])
        pending = final_suggestions(strategy, dict(snapshot_data["quote"], percentage_basis="Pending"), "38.46")
        self.assertIsNone(pending["leg_0_strike"])
        self.assertEqual(pending["mm_premium"], "0.3846")
        self.assertEqual(pending["leg_2_level"], "28.8450")
        fixed = final_suggestions(strategy, dict(snapshot_data["quote"], target_premium_basis="Fixed"), "38.46")
        self.assertEqual(fixed["leg_0_strike"], "42.3060")
        self.assertEqual(fixed["mm_premium"], "0.3850")

    def test_pending_solve_and_recalculate_preserve_manual_values(self):
        strategy = terms()
        strategy.update(zero=True, premium=0)
        strategy["legs"][2].update(solve="Strike", solve_group=1, strike=None)
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("UPDATE RFQ SET RFQ_JSON=? WHERE RFQ_ID=1", (json.dumps(strategy),))
        self.prepare(value="36", solve_treatment="Pending")
        identifier = self.add()
        self.delta(identifier, "39", "1")
        with self.assertRaisesRegex(ValueError, "Strike"):
            self.act(identifier, UGM, 2)
        self.act(identifier, UGM, 2, "edit", leg_2_strike="36.25")
        self.act(identifier, UGM, 2, "recalculate")
        self.assertEqual(self.row(identifier)["final"]["leg_2_strike"], "36.2500")
        self.act(identifier, UGM, 2)
        self.act(identifier, APS, 3, "edit", cross_side="Bid", cross=0)
        self.act(identifier, APS, 3)
        self.assertIsNone(self.row(identifier)["cross_side"])
        self.assertEqual(self.row(identifier)["revenue"], "0.00")

    def test_access_validation_and_atomic_concurrent_confirmation(self):
        gwm = {"role": "gwm", "user": "User"}
        with self.assertRaisesRegex(ValueError, "permission"):
            self.read(gwm)
        unaccepted = self.read()
        with self.assertRaisesRegex(ValueError, "permission"):
            apply(self.path, 1, gwm, "add", fields={})
        self.assertEqual(self.read(), unaccepted)
        started = self.prepare(profile=MASTER)
        self.assertEqual(started["events"], [])
        draft = apply(self.path, 1, MASTER, "add")["allocations"][-1]
        self.act(draft["id"], MASTER, 0, "delete")
        a, b = self.add(), self.add()
        for identifier in (a, b):
            self.delta(identifier, "38.5", "42000")
            self.act(identifier, UGM, 2)
        self.act(a, APS, 3, "edit", cross=".30", cross_side="Bid")
        versions = {r["id"]: r["version"] for r in self.read()["allocations"]}
        with self.assertRaises(ValueError):
            apply(self.path, 1, APS, "confirm", step=3, versions=versions)
        self.assertEqual(self.row(a)["state"], STATES[3])
        barrier = Barrier(2)

        def try_confirm(profile):
            barrier.wait(timeout=5)
            try:
                apply(self.path, 1, profile, "confirm", step=3, versions={a: versions[a]})
                return True
            except ValueError:
                return False

        with ThreadPoolExecutor(max_workers=2) as executor:
            self.assertEqual(sum(executor.map(try_confirm, (APS, MASTER))), 1)
        self.assertEqual(len([e for e in self.read()["events"] if e["action"] == "Cross confirmed"]), 1)
        self.assertEqual(self.row(a)["revenue"], "8500.00")

    def test_grid_dynamic_columns_and_read_only_summary(self):
        data = terms()
        accounts = columns(0, data, True)
        self.assertIn("requested", {column.get("field") for column in accounts})
        delta = columns(1, data, True)
        self.assertEqual([col["headerName"] for col in delta], ["APS Account", "Execution Instructions", "Execution Results"])
        self.assertEqual([col["field"] for col in delta[1]["children"]], ["size", "requested", "delta_type", "limit"])
        self.assertEqual([col["field"] for col in delta[2]["children"]], ["executed", "average", "balance", "executed_size", "display_status"])
        columns_final = columns(2, data, True)
        self.assertEqual([c["field"] for c in columns_final[0]["children"]], ["account", "size", "executed_size", "executed", "average"])
        self.assertFalse(columns_final[0]["children"][2].get("editable"))
        self.assertEqual(columns_final[1]["children"][0]["context"]["executionDigits"], 2)
        self.assertEqual(len(columns_final), 6)
        self.assertEqual([c["field"] for c in columns_final[3]["children"]],
                         ["leg_2_strike", "leg_2_level", "leg_2_rebate"])
        cross_columns = columns(3, data, True)
        cross_status = cross_columns[-1]
        self.assertEqual(cross_status["pinned"], "right")
        self.assertEqual(cross_status["minWidth"], cross_status["maxWidth"])
        by_field = {column["field"]: column for column in cross_columns}
        self.assertEqual((by_field["mm_display"]["width"], by_field["cross"]["width"]), (105, 78))
        self.assertGreaterEqual(by_field["average"]["minWidth"], 110)
        summary_columns = columns(4, data, False)
        self.assertFalse(any(c.get("editable") for c in summary_columns))
        self.assertTrue({"mm_display", "unit_revenue", "revenue"}.isdisjoint(c["field"] for c in summary_columns))
        data["legs"] += [leg.copy() for leg in data["legs"]]
        groups = columns(2, data, True)
        self.assertEqual([group["headerName"].split(" · ")[0] for group in groups[1:7]],
                         ["L1", "L2", "L3", "L4", "L5", "L6"])
        self.assertEqual([child["field"] for child in groups[6]["children"]],
                         ["leg_5_strike", "leg_5_level", "leg_5_rebate"])
        self.assertTrue(all(c["pinned"] == "left" for c in groups[0]["children"]))
        self.assertTrue(all(column["flex"] == 1 and column["minWidth"] >= 54
                            for group in groups[1:7] for column in group["children"]))
