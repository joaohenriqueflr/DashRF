"""Expiry payoff shapes and safeguards for an illustrative chart, not pricing."""
from copy import deepcopy
import unittest

from services.derivatives_rfq_state import barrier_direction, blank, leg
from services.derivatives_payoff import payoff_chart_options


def example(option="Call",direction="Buy",strike=100,ratio=100):
    data=blank()
    data.update(reference=100,unit="Nominal",underlying_position="BUY",underlying_enabled=True,
                legs=[leg(option,direction,strike,ratio=ratio)])
    return data


class PayoffTests(unittest.TestCase):
    def value(self,figure,price,trace=0):
        return next(y for x, y in figure["series"][trace]["data"] if x == price)

    def test_long_call_premium_and_underlying_positions(self):
        data=example()
        fig=payoff_chart_options(data,10)
        self.assertAlmostEqual(self.value(fig,105),0)  # +5 stock +5 call -10 premium
        self.assertAlmostEqual(self.value(fig,95),-15)
        self.assertAlmostEqual(self.value(fig,100,1),-10)
        data["underlying_position"]="OWN"
        self.assertEqual(payoff_chart_options(data,10)["series"][0]["data"],fig["series"][0]["data"])
        data["underlying_position"]="SELL"
        self.assertAlmostEqual(self.value(payoff_chart_options(data,10),105),-10)

    def test_collar_floor_cap_and_zero_cost(self):
        data=example()
        data.update(legs=[leg("Put","Buy",95),leg("Call","Sell",None,solve="Strike")],
                    zero=True,premium=0)
        original=deepcopy(data)
        fig=payoff_chart_options(data,99,110)
        self.assertAlmostEqual(fig["series"][0]["data"][0][1],-5)
        self.assertAlmostEqual(fig["series"][0]["data"][-1][1],10)
        self.assertEqual(data,original)  # Chart assumptions never fill the RFQ's SOLVE field.

    def test_sell_call_ratio_and_received_premium(self):
        data=example(direction="Sell",ratio=200)
        self.assertAlmostEqual(self.value(payoff_chart_options(data,-3),105),-2)  # +5 -10 +3

    def test_price_range_uses_one_and_a_half_times_feature_span_and_includes_reference(self):
        data = example(strike=105)
        data["reference"] = 107
        data["legs"].append(leg("Call", "Sell", 110))
        axis = payoff_chart_options(data)["xAxis"]
        self.assertEqual((axis["min"], axis["max"]), (103.75, 111.25))

        data["reference"] = 100
        data["legs"] = [leg(strike=180, barrier="KO", level=120)]
        axis = payoff_chart_options(data)["xAxis"]
        self.assertEqual((axis["min"], axis["max"]), (100, 195))
        self.assertEqual([line["value"] for line in axis["plotLines"]], [100, 120])
        self.assertEqual(axis["plotLines"][0]["label"]["text"], "Ref. 100")

    def test_flat_hedged_payoff_keeps_all_series_available_and_visible(self):
        data = example(direction="Sell")
        data["legs"].append(leg("Put", "Buy", 100))
        chart = payoff_chart_options(data, 2)
        combined, options, underlying = chart["series"]
        self.assertTrue(all(y == -2 for _, y in combined["data"]))
        self.assertTrue(combined["visible"])
        self.assertTrue(options["visible"])
        self.assertTrue(underlying["visible"])
        self.assertTrue(chart["chart"]["ignoreHiddenSeries"])
        self.assertEqual(chart["yAxis"]["minRange"], 0.2)

    def test_percentage_and_nominal_strikes_are_equivalent(self):
        nominal=example(strike=95)
        percentage=deepcopy(nominal)
        percentage["unit"]="Percentage"
        self.assertEqual(payoff_chart_options(nominal,0)["series"][0]["data"],payoff_chart_options(percentage,0)["series"][0]["data"])

    def test_fixed_target_premium_is_normalized_once(self):
        data=example()
        data.update(unit="Percentage",premium=2,zero=False)
        data["legs"][0].update(strike=None,solve="Strike")
        fig=payoff_chart_options(data,999,100)
        self.assertAlmostEqual(self.value(fig,100),-2)

    def test_shared_strike_and_barrier_use_one_payoff_assumption(self):
        data = example()
        data["legs"][0].update(strike=None, solve="Strike")
        data["legs"].append(leg(strike=90, barrier="KO", level=None, solve="Barrier Level"))
        data["legs"][1]["maturity"] = data["legs"][0]["maturity"]
        data["zero"] = True
        fixed = deepcopy(data)
        fixed["legs"][0].update(strike=120, solve="None")
        fixed["legs"][1].update(level=120, solve="None")
        actual = payoff_chart_options(data, 0, 120)["series"][0]["data"]
        self.assertTrue(actual)
        self.assertEqual(actual, payoff_chart_options(fixed, 0)["series"][0]["data"])

    def test_up_knock_out_has_vertical_step_including_rebate_and_ratio(self):
        data=example(ratio=200)
        data["legs"][0].update(barrier="KO",barrier_direction="Up",level=120,rebate=2)
        fig=payoff_chart_options(data,3)
        step=[y for x,y in fig["series"][1]["data"] if x==120]
        self.assertEqual(step,[37,1,1])  # 2 × 20 - 3 -> 2 × 2 - 3

    def test_options_only_barrier_uses_expiry_across_observation_modes(self):
        data=blank()
        data["reference"]=100
        item=data["legs"][0]
        item.update(strike=100,barrier="KO",level=120)
        for observation in ("Continuous", "Discrete", "European"):
            item["observation"]=observation
            fig=payoff_chart_options(data)
            self.assertEqual([trace["name"] for trace in fig["series"]],["Options P/L"])
            self.assertEqual([y for x,y in fig["series"][0]["data"] if x==120],[20,0,0])

    def test_options_only_fill_changes_at_break_even_and_barrier(self):
        data = example()
        data["underlying_enabled"] = False
        data["legs"][0].update(barrier="KO", level=120)
        series = payoff_chart_options(data, 5)["series"][0]
        self.assertEqual(series["zoneAxis"], "x")
        self.assertEqual([zone.get("value") for zone in series["zones"]], [105, 120, None])
        self.assertEqual([zone["color"] for zone in series["zones"]], ["#dc2626", "#2563eb", "#dc2626"])
        self.assertEqual([zone["fillColor"]["stops"][0][1] for zone in series["zones"]],
                         ["rgba(220, 38, 38, 0.24)", "rgba(37, 99, 235, 0.24)", "rgba(220, 38, 38, 0.24)"])

    def test_flat_zero_payoff_has_no_fill(self):
        data = example(direction="Sell")
        data["legs"].append(leg("Put", "Buy", 100))
        zones = payoff_chart_options(data)["series"][0]["zones"]
        self.assertEqual([zone["fillColor"] for zone in zones], ["transparent"])

    def test_down_knock_in_and_multiple_barriers_keep_separate_steps(self):
        data=example(option="Put",direction="Sell")
        data["legs"][0].update(barrier="KI",barrier_direction="Down",level=80)
        data["legs"].append(leg("Call","Buy",100,barrier="KO",barrier_direction="Up",level=120))
        fig=payoff_chart_options(data)
        values=fig["series"][1]["data"]
        self.assertEqual([y for x,y in values if x==80],[-20,-20,0])
        self.assertEqual([y for x,y in values if x==120],[20,0,0])

    def test_solved_barrier_and_rebate_scenarios_do_not_mutate_rfq(self):
        data=example()
        data["legs"][0].update(barrier="KO",barrier_direction="Up",level=None,solve="Barrier Level")
        original=deepcopy(data)
        fig=payoff_chart_options(data,0,120)
        self.assertEqual([y for x,y in fig["series"][1]["data"] if x==120],[20,0,0])
        self.assertEqual(data,original)
        data["legs"][0].update(level=120,rebate=None,solve="Rebate")
        fig=payoff_chart_options(data,0,5)
        self.assertEqual([y for x,y in fig["series"][1]["data"] if x==120],[20,5,5])

    def test_percentage_barriers_scale_at_reference_and_direction_is_derived(self):
        data=example()
        data.update(reference=50,unit="Percentage")
        data["legs"][0].update(barrier="KO",barrier_direction="Down",level=120,rebate=2)  # Stored direction is ignored.
        fig=payoff_chart_options(data)
        self.assertEqual([y for x,y in fig["series"][1]["data"] if x==60],[10,1,1])

    def test_direction_uses_unit_reference_and_clears_at_equality_or_missing_values(self):
        for unit,reference,level,want in [("Percentage",50,120,"Up"),("Percentage",200,80,"Down"),
            ("Nominal",50,60,"Up"),("Nominal",70,60,"Down"),("Nominal",60,60,""),
            ("Percentage",50,100,""),("Nominal",None,60,""),("Percentage",50,None,"")]:
            with self.subTest(unit=unit,reference=reference,level=level):
                self.assertEqual(barrier_direction(unit,reference,level),want)

    def test_unknowns_barriers_and_mixed_expiries_do_not_produce_false_curves(self):
        cases=[]
        d=example();d["reference"]=None;cases.append(d)
        d=example();d["underlying_position"]="";cases.append(d)
        d=example();d["legs"][0].update(strike=None,solve="Strike");cases.append(d)
        d=example();d["legs"][0].update(barrier="KO",level=100);cases.append(d)
        d=example();d["legs"].append(leg(maturity="2028-01-20",strike=120));cases.append(d)
        for data in cases:
            fig=payoff_chart_options(data)
            self.assertEqual(len(fig["series"]),0)
            self.assertTrue(fig["subtitle"]["text"])


if __name__=="__main__":
    unittest.main()
