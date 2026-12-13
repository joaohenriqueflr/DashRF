"""Prototype interactions exercised through actual Dash HTTP callbacks; no SQLite."""
import importlib.util
import json
import unittest
from pathlib import Path
from unittest.mock import patch
from copy import deepcopy
from datetime import datetime

from services.derivatives_quotes import validate_quote
from services.derivatives_rfq_state import blank
from services.rfq_metrics import overview_metrics
from derivative_rfq_fixtures import saved_rfq_fixtures

HAS_DASH=bool(importlib.util.find_spec("dash"))


class DerivativeStateTests(unittest.TestCase):
    def test_daily_metrics_use_first_response_and_count_pending_once(self):
        records=saved_rfq_fixtures()[:3]
        for row in records:
            row.update(created_at="2026-11-25T10:00:00-03:00",quotes={})
        records[0].update(quotes={
            "XP":{"value":0,"received_at":"2026-11-25T10:02:00-03:00"},
            "BTG":{"value":115,"received_at":"2026-11-25T10:01:00-03:00"}})
        records[1].update(closed=True,quotes={"XP":{"value":1,"received_at":"2026-11-25T10:03:00-03:00"}})
        records[2].update(quotes={})
        # Previous-day RFQs must not influence today's volume or response average.
        yesterday=deepcopy(records[1])
        yesterday["created_at"]="2026-11-24T23:00:00-03:00"
        records.append(yesterday)
        result=overview_metrics(records,datetime.fromisoformat("2026-11-25T12:00:00-03:00"))
        self.assertEqual(result,{"active":2,"daily":3,"avg_quote_seconds":120,"pending":1})

    def test_daily_metrics_respect_sao_paulo_midnight_and_missing_response(self):
        row=blank()
        row["created_at"]="2026-11-26T02:30:00+00:00"  # Still Nov 25 in São Paulo.
        result=overview_metrics([row],datetime.fromisoformat("2026-11-25T23:45:00-03:00"))
        self.assertEqual(result["daily"],1)
        self.assertIsNone(result["avg_quote_seconds"])
        self.assertEqual(result["pending"],1)


@unittest.skipUnless(HAS_DASH,"Requires Dash")
class DerivativeUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from dash import Dash
        import dash_mantine_components as dmc
        cls.app=Dash("derivatives_rfq_test",suppress_callback_exceptions=True)
        spec=importlib.util.spec_from_file_location("prototype_test_page",Path(__file__).resolve().parents[1]/"services/derivatives_prototype.py")
        cls.page=importlib.util.module_from_spec(spec)
        with patch("dash.register_page"):
            spec.loader.exec_module(cls.page)
        from dash import dcc,html
        import dash_ag_grid as dag
        cls.app.layout=dmc.MantineProvider(html.Div(id="rfq-page",children=[cls.page.layout,html.H3(id="rfq-hero-title"),html.Button(id="rfq-create-btn"),dcc.Store(id="current-user"),dcc.Tabs(id="rfq-tabs"),dmc.Switch(id="rfq-active-switch"),dag.AgGrid(id="rfq-grid")]))
        cls.app._setup_server()
        cls.client=cls.app.server.test_client()

    def dispatch(self,name,values,changed,status=200):
        key,spec=next((k,v) for k,v in self.app.callback_map.items() if getattr(v.get("callback"),"__name__","")==name)
        outputs=spec["output"] if isinstance(spec["output"],list) else [spec["output"]]
        out=[{"id":o.component_id,"property":o.component_property} for o in outputs]
        response=self.client.post("/_dash-update-component",json={"output":key,"outputs":out if isinstance(spec["output"],list) else out[0],
            "inputs":[{**i,"value":values.get(i["id"]+"."+i["property"], "derivatives" if i["id"]=="rfq-tabs" else None)} for i in spec["inputs"]],
            "state":[{**i,"value":values.get(i["id"]+"."+i["property"], "derivatives" if i["id"]=="rfq-tabs" else None)} for i in spec["state"]],"changedPropIds":changed if isinstance(changed,list) else [changed]})
        self.assertEqual(response.status_code,status,response.get_data(as_text=True))
        return response.json["response"] if status==200 else None

    def state(self,data=None,mode="CREATE"):
        return {"dp-draft.data":{"mode":mode,"data":data or blank()},"dp-saved-records.data":saved_rfq_fixtures(),"dp-text.value":"user request","rfq-tabs.value":"derivatives","dp-create.n_clicks":1}

    def test_all_fixture_layouts_and_unique_control_ids(self):
        from plotly.utils import PlotlyJSONEncoder
        for data in saved_rfq_fixtures():
            for ro in (True,False):
                controls=json.loads(json.dumps(self.page.strategy_builder(data,ro),cls=PlotlyJSONEncoder))
                found=[]
                def walk(node):
                    if isinstance(node,list):
                        for n in node:walk(n)
                    elif isinstance(node,dict):
                        props=node.get("props",{})
                        if "id" in props:found.append(json.dumps(props["id"],sort_keys=True))
                        walk(props.get("children"))
                walk(controls)
                self.assertEqual(len(found),len(set(found)))
        self.assertEqual(self.client.get("/_dash-layout").status_code,200)

    def test_creation_layout_places_operational_controls_next_to_submit(self):
        footer = next(item for item in self.page.layout._traverse()
                      if getattr(item, "className", None) == "dp-footer")
        self.assertEqual([control.children[1].id["field"] for control in footer.children[0].children],
                         ["quote_deadline", "priority"])
        self.assertEqual(footer.children[-1].id, "dp-create")
        builder = self.page.strategy_builder({**blank(), "reference": 1234.56})
        general = next(item for item in builder if getattr(item, "className", None) == "dp-general")
        pair = next(item for item in general.children if item.className == "dp-size-maturity")
        self.assertEqual([control.children[1].id["field"] for control in pair.children],
                         ["size", "general_maturity"])
        reference = next(item.children[1] for item in general.children if item.className == "dp-field dp-reference-field")
        self.assertEqual((reference.value, reference.thousandSeparator), (1234.56, ","))

    def test_active_closed_filters_and_variable_makers(self):
        for status,count in (("active",6),("closed",2)):
            rows,columns=self.page.show_grid(saved_rfq_fixtures(),status=="active",["XP"],{"role":"trader"})
            self.assertEqual(len(rows),count)
            self.assertEqual([c["headerName"] for c in columns],["RFQ Information","Market Maker Quotations"])

    def test_create_requires_a_login(self):
        state=self.state()
        r=self.dispatch("create_derivative_rfq",state,"dp-create.n_clicks")
        self.assertIn("Sign in",r["dp-submit-feedback"]["data"]["error"])

    def test_create_progress_tracks_classification_and_save(self):
        data = blank()
        data.update(underlying="PETR4", strategy="Collar", reference=40, size=100000)
        state = {**self.state(data), "current-user.data": {"user": "Trader"}}
        phases = []

        def read_phase():
            response = self.dispatch("show_submission_stage", state, "dp-submission-poll.n_intervals")
            phases.append(response["dp-submission-stage"]["data-phase"])
            return json.dumps(response["dp-submission-stage"]["children"])

        def classify(*_):
            self.assertIn("identifying the characteristics", read_phase())
            return {}

        def draft_text(*_):
            self.assertIn("Preparing the message", read_phase())
            return "PETR4 · Please quote."

        def save(*_, deadline=None, priority="Normal"):
            self.assertIn("Writing the strategy", read_phase())
            return 42

        highlights = self.dispatch("show_submission_summary", state, "dp-draft.data")
        self.assertIn("PETR4", str(highlights))
        self.assertIn("100k Shares", str(highlights))
        with patch.object(self.page, "classify_derivative_rfq", side_effect=classify), \
                patch.object(self.page, "reserve_derivative_rfq_id", return_value=42), \
                patch.object(self.page, "draft_derivative_rfq_text", side_effect=draft_text), \
                patch.object(self.page, "insert_derivative_rfq", side_effect=save):
            self.dispatch("create_derivative_rfq", state, "dp-create.n_clicks")
        self.assertEqual(phases, ["1", "2", "3"])
        self.assertNotIn(data["id"], self.page._submission_phases)
        state["dp-submission-poll.disabled"] = True
        self.assertIn("Reviewing strategy", read_phase())

    def test_submission_feedback_checks_off_fields_as_they_are_fixed(self):
        state=self.state()
        state["current-user.data"]={"user":"Trader"}
        r=self.dispatch("create_derivative_rfq",state,"dp-create.n_clicks")
        feedback=r["dp-submit-feedback"]["data"]
        self.assertEqual(list(dict(feedback["warnings"])),["ticker","size"])
        state["dp-submit-feedback.data"]=feedback
        first=self.dispatch("render_submission_feedback",state,"dp-submit-feedback.data")
        state["dp-feedback-history.data"]=first["dp-feedback-history"]["data"]
        state["dp-draft.data"]["data"]["underlying"]="PETR4"
        updated=self.dispatch("render_submission_feedback",state,"dp-draft.data")
        card=updated["dp-modal-message"]["children"]["props"]
        items=card["children"][1]["props"]["children"][1]["props"]["children"]
        self.assertEqual([item["props"]["children"][0]["props"]["children"] for item in items],["✓","•"])
        state["dp-feedback-history.data"]=updated["dp-feedback-history"]["data"]
        state["dp-draft.data"]["data"]["size"]=1000
        resolved=self.dispatch("render_submission_feedback",state,"dp-draft.data")
        self.assertIn("All warnings resolved",json.dumps(resolved["dp-modal-message"]["children"]))

    def test_create_warns_when_reference_is_missing_for_nominal_or_financial_rfq(self):
        data = blank()
        data.update(underlying="PETR4", size=100000)
        with patch.object(self.page, "classify_derivative_rfq") as classify:
            for quote_unit, size_unit in (("Nominal", "Shares"), ("Percentage", "Financial")):
                data.update(unit=quote_unit, size_unit=size_unit)
                result = self.dispatch("create_derivative_rfq", {
                    **self.state(data), "current-user.data": {"user": "Trader"},
                }, "dp-create.n_clicks")
                warnings = dict(result["dp-submit-feedback"]["data"]["warnings"])
                self.assertIn("reference", warnings)
            classify.assert_not_called()
        data.update(unit="Percentage", size_unit="Shares")
        self.assertIsNone(self.page.validate_rfq_submission(data)[1][0]["reference"])
        data.update(size_unit="Financial", reference=50.30)
        self.assertFalse(self.page.validate_rfq_submission(data)[0])
        data["reference"] = 0
        self.assertIn("reference", self.page.validate_rfq_submission(data)[0])

    def test_solve_requires_zero_cost_or_a_target_premium_and_side(self):
        data=blank()
        data.update(underlying="PETR4",size=1000)
        data["legs"][0].update(solve="Strike", solve_group=1)
        state=self.state(data)
        state["current-user.data"]={"user":"Trader"}
        with patch.object(self.page,"insert_derivative_rfq",return_value=42) as insert, \
             patch.object(self.page,"reserve_derivative_rfq_id",return_value=42), \
             patch.object(self.page,"draft_derivative_rfq_text",return_value="PETR4 · Please quote."), \
             patch.object(self.page,"classify_derivative_rfq",return_value={}) as classify:
            blocked=self.dispatch("create_derivative_rfq",state,"dp-create.n_clicks")
            self.assertEqual(set(dict(blocked["dp-submit-feedback"]["data"]["warnings"])),
                             {"target_premium","premium_side"})
            insert.assert_not_called()
            classify.assert_not_called()

            data["premium"]=0.25
            blocked=self.dispatch("create_derivative_rfq",state,"dp-create.n_clicks")
            self.assertEqual(list(dict(blocked["dp-submit-feedback"]["data"]["warnings"])),["premium_side"])
            insert.assert_not_called()

            data["side"]="Ask"
            for premium in (-0.25, 0):
                data["premium"]=premium
                blocked=self.dispatch("create_derivative_rfq",state,"dp-create.n_clicks")
                self.assertIn("target_premium",dict(blocked["dp-submit-feedback"]["data"]["warnings"]))
                insert.assert_not_called()

            data["premium"]=0.25
            self.dispatch("create_derivative_rfq",state,"dp-create.n_clicks")
            self.assertEqual(insert.call_args.args[0]["result"]["premium"],0.25)

            data.update(zero=True,side="",premium=None)
            self.dispatch("create_derivative_rfq",state,"dp-create.n_clicks")
            self.assertEqual(insert.call_args.args[0]["result"]["premium"],0)

    def test_view_uses_original_solve_readonly_and_cannot_modify(self):
        records=saved_rfq_fixtures();state=self.state();state["dp-saved-records.data"]=records
        state["rfq-grid.cellRendererData"]={"value":{"id":records[0]["id"]}}
        r=self.dispatch("interact",state,"rfq-grid.cellRendererData")
        draft=r["dp-draft"]["data"]
        self.assertEqual(draft["mode"],"VIEW")
        self.assertIsNone(draft["data"]["legs"][1]["strike"])
        p=self.dispatch("refresh_preview",{"dp-draft.data":draft},"dp-draft.data")
        self.assertTrue(p["dp-text"]["readOnly"])
        self.assertEqual(p["dp-modal"]["title"],f"View Derivatives RFQ · {records[0]['id']}")
        self.dispatch("interact",self.state(records[0],"VIEW"),"dp-add.n_clicks",204)

    def test_add_delete_keep_stable_ids(self):
        data=saved_rfq_fixtures()[0];state=self.state(data)
        r=self.dispatch("interact",state,"dp-add.n_clicks")
        legs=r["dp-draft"]["data"]["data"]["legs"]
        self.assertEqual(len(legs),3)
        self.assertEqual(legs[0]["id"],data["legs"][0]["id"])
        state=self.state({**data,"legs":legs})
        state['{"leg":["ALL"],"type":"dp-delete"}.n_clicks']=[0,0,1]
        identity={"type":"dp-delete","leg":legs[2]["id"]}
        r=self.dispatch("interact",state,json.dumps(identity,sort_keys=True,separators=(",",":"))+".n_clicks")
        self.assertEqual(len(r["dp-draft"]["data"]["data"]["legs"]),2)

    def test_field_edits_keep_builder_controls_mounted(self):
        data=saved_rfq_fixtures()[0]
        initial=self.dispatch("refresh_builder",self.state(data),"dp-draft.data")
        signature=initial["dp-builder-signature"]["data"]
        data["legs"][0].update(direction="Sell",strike=90,barrier="KO",solve="None")
        data["legs"][1].update(barrier="KI",solve="Barrier Level")
        data["underlying_position"]="SELL"
        state=self.state(data)
        state["dp-builder-signature.data"]=signature
        self.dispatch("refresh_builder",state,"dp-draft.data",204)

    def test_underlying_selection_updates_payoff_and_stays_readonly_in_view(self):
        data=saved_rfq_fixtures()[1]
        data["underlying_position"]="SELL"
        draft={"mode":"CREATE","data":data}
        chart=self.dispatch("refresh_payoff",{"dp-draft.data":draft,"dp-payoff-premium.value":0},"dp-draft.data")
        self.assertEqual(len(chart["dp-payoff-options"]["data"]["series"]),3)
        self.assertLess(chart["dp-payoff-options"]["data"]["series"][2]["data"][-1][1],0)

    def test_barrier_chart_callback_explains_terminal_scenario(self):
        data=saved_rfq_fixtures()[2]
        chart=self.dispatch("refresh_payoff",{"dp-draft.data":{"mode":"CREATE","data":data},"dp-payoff-premium.value":0,"dp-payoff-strike.value":130},"dp-payoff-strike.value")
        self.assertEqual(len(chart["dp-payoff-options"]["data"]["series"]),3)
        self.assertIn("barrier level",chart["dp-payoff-strike-label"]["children"])
        self.assertEqual(chart["dp-payoff-barrier-note"]["children"].strip(),
                         "The chart treats every barrier as European and checks it only at expiry.")

    def test_percentage_delta_limits_and_quantity_compatibility(self):
        strategy = saved_rfq_fixtures()[0]
        quote = {"value": 116, "unit": strategy["unit"]}
        for delta in (-100, 100):
            result = validate_quote(strategy, {**quote, "delta": delta})
            self.assertEqual((result["delta"], result["delta_unit"]), (str(delta), "Percentage"))
        for delta in (-101, 101):
            with self.assertRaisesRegex(ValueError, "between"):
                validate_quote(strategy, {**quote, "delta": delta})
        for unit in ("Shares", "Contracts", "Quantity"):
            result = validate_quote(strategy, {**quote, "delta": 1000, "delta_unit": unit})
            self.assertEqual((result["delta"], result["delta_unit"]), ("1000", "Quantity"))
        self.assertEqual(self.page.quote_delta_bounds("Percentage"), (-100, 100, "strict"))
        self.assertEqual(self.page.quote_delta_bounds("Quantity"), (None, None, "none"))

    def test_compact_columns_and_numeric_quote_payloads(self):
        columns=self.page.grid_columns(["XP","BTG"])
        self.assertEqual([c["field"] for group in columns for c in group["children"] if c["sortable"]], ["priority"])
        self.assertTrue(all(not c["filter"] for group in columns for c in group["children"]))
        self.assertTrue(all(c["resizable"] is False for group in columns for c in group["children"]))
        self.assertTrue(columns[0]["children"][1]["editable"])
        self.assertFalse(self.page.grid_columns([], archived=True)[0]["children"][1]["editable"])
        self.assertEqual([c["field"] for c in columns[1]["children"]],["mm_XP","mm_BTG"])
        self.assertFalse(any("children" in c for c in columns[1]["children"]))
        self.assertTrue(all(c["flex"] == 1 and "width" not in c for c in columns[1]["children"]))
        self.assertTrue(all(c["flex"] == 0 for c in columns[0]["children"]))
        self.assertEqual([c["field"] for c in columns[0]["children"]],
                         ["display_id","priority","time","requester","underlying","strategy","size_value","expiry","quote_label","deadline","execution_status"])
        self.assertEqual([c["headerName"] for c in columns[0]["children"]],
                         ["ID","","Time","Requester","Underlying","Strategy","Size","Maturity","Quote","Timer","Actions"])
        self.assertEqual(columns[0]["children"][-1]["cellRenderer"], "DerivativeRowActions")
        trade_id=columns[0]["children"][0]
        self.assertEqual(trade_id["width"],68)
        self.assertFalse(trade_id["hide"])
        self.assertEqual(trade_id["pinned"],"left")
        self.assertEqual(trade_id["colId"],"derivatives_trade_id")
        self.assertEqual(trade_id["tooltipField"],"display_id")
        rows=self.page.grid_rows(saved_rfq_fixtures())
        self.assertNotIn("UGM_Ask",rows[0])
        self.assertIsInstance(rows[0]["mm_XP"]["value"],(int,float))
        self.assertEqual(rows[-1]["expiry"],"2027-05-21")
        self.assertIn("2027-05-21",rows[-1]["maturities_text"])
        self.assertEqual(rows[0]["target_label"],"0.00% · ASK")
        self.assertEqual(rows[3]["target_label"],"BID")
        self.assertIn("−2C48",rows[-2]["structure_text"])

