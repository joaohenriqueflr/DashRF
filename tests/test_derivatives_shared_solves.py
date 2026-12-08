"""Shared solve contracts, legacy reads, and financial propagation."""

from copy import deepcopy
from decimal import Decimal
import unittest

from services.derivatives_rfq_state import blank, leg
from services.derivatives_execution.calculations import final_suggestions
from services.derivatives_execution.grids import columns
from services.derivatives_execution.workflow import edit_fields, validate_row
from services.derivatives_solves import apply_solved_value, validate_forward, validate_solve_groups
from services.derivatives_strategy import economic_terms, strategy_from_draft, unpack_strategy


def forward(*, short=False, solved=True, strike=100, **changes):
    first, second = ("Sell", "Buy") if short else ("Buy", "Sell")
    drafting = blank()
    drafting.update(underlying="TEST4", strategy=f"{'Short' if short else 'Long'} Synthetic Forward",
                    reference=50.30, size=100000, unit="Percentage", size_unit="Shares",
                    underlying_enabled=False, premium=0.05 if solved else None, side="Bid" if solved else None)
    drafting.update(changes)
    drafting["legs"] = [
        leg(option, direction, None if solved else strike, solve="Strike" if solved else "None", maturity="2027-04-19")
        for option, direction in (("Call", first), ("Put", second))
    ]
    return strategy_from_draft(drafting)


class SharedSolveTests(unittest.TestCase):
    def test_strict_group_and_legacy_normalization(self):
        shared = forward()
        self.assertEqual(list(validate_solve_groups(shared)), [1])
        savings = deepcopy(shared)
        for item in savings["legs"]:
            item.pop("solve_group")
        with self.assertRaisesRegex(ValueError, "unlinked solves"):
            unpack_strategy(savings, saved=True)
        savings["legs"][0].update(solve="None", strike=90)
        restored = unpack_strategy(savings, saved=True)
        self.assertEqual([item["solve_group"] for item in restored["legs"]], [None, 1])
        self.assertEqual([item["strike"] for item in restored["legs"]], [90, None])
        for changes in (dict(solve_group=None), dict(solve_group=True), dict(strike=110),
                        dict(solve="Rebate"), dict(solve="Barrier Level", barrier="KI")):
            with self.subTest(changes=changes):
                bad = forward()
                bad["legs"][1].update(changes)
                with self.assertRaises(ValueError):
                    unpack_strategy({"result": economic_terms(bad), "concerns": []})

    def test_simple_forward_validation(self):
        classification = {"family": "Synthetic Forward", "subtypes": ["Vanilla"]}
        for short in (True, False):
            for solved in (True, False):
                validate_forward(forward(short=short, solved=solved, strike=105), classification)
        for update in (dict(strike=110), dict(option="Call"), dict(ratio=150), dict(direction="Buy"),
                       dict(maturity="2027-05-19"), dict(exercise_style="American")):
            bad = forward(solved=False)
            bad["legs"][1].update(update)
            with self.assertRaises(ValueError):
                validate_forward(bad, classification)

    def test_shared_execution_conversion_and_manual_propagation(self):
        structure = forward()
        accepted = apply_solved_value(structure, 1, Decimal("101.25"))
        self.assertEqual([item["strike"] for item in accepted["legs"]], [Decimal("101.25")] * 2)
        self.assertTrue(all(item["strike"] is None for item in structure["legs"]))
        quote = dict(unit="Percentage", value="101.25", reference="50.30", solve_treatment="Linked")
        final = final_suggestions(structure, quote, "50.42")
        self.assertEqual((final["leg_0_strike"], final["leg_1_strike"], final["mm_premium"], final["mm_side"]),
                         ("51.0503", "51.0503", "0.0252", "Bid"))
        fixed = final_suggestions(structure, {**quote, "unit": "Nominal", "value": "51.1250", "solve_treatment": "Fixed"}, "50.42")
        self.assertEqual((fixed["leg_0_strike"], fixed["leg_1_strike"]), ("51.1250", "51.1250"))
        pending = final_suggestions(structure, {**quote, "unit": "Nominal", "solve_treatment": "Pending"}, "50.42")
        self.assertEqual((pending["leg_0_strike"], pending["leg_1_strike"]), (None, None))
        columns_final = columns(2, structure, True)
        self.assertIn("editable", columns_final[1]["children"][0])
        self.assertNotIn("editable", columns_final[2]["children"][0])
        row = dict(final=final, manual=[])
        data = {"original": {"strategy": structure}}
        with self.assertRaises(ValueError):
            edit_fields(data, row, 2, {"leg_1_strike": "48.70"})
        edit_fields(data, row, 2, {"leg_0_strike": "51.10"})
        self.assertEqual(row["final"]["leg_1_strike"], "51.1000")
        self.assertEqual(row["manual"], ["leg_0_strike", "leg_1_strike"])
        validate_row(row, 2, structure)

    def test_generic_barrier_and_rebate_solves(self):
        for solve, key, value in (("Barrier Level", "level", "110"), ("Rebate", "rebate", "0")):
            with self.subTest(solve=solve):
                structure = forward(solved=False)
                for item in structure["legs"]:
                    item.update(barrier="KO", level=115, solve=solve, solve_group=1, observation="European")
                    item[key] = None
                obtained = apply_solved_value(structure, 1, value)
                self.assertEqual([item[key] for item in obtained["legs"]], [Decimal(value)] * 2)
