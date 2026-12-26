from datetime import date
from decimal import Decimal
import unittest
from unittest.mock import Mock

import declaration_engine as d
import tax_engine as t


def credit(ref, amount, day):
    row = {"REF": ref, "REFN": "1", "TRANTYPE": "C", "CCY": "UAH", "SUM": amount,
           "PR_PR": "r", "FL_REAL": "r"}
    decision = {"transaction_id": t.transaction_id(row), "category": "income",
                "evidence": "synthetic invoice", "receipt_date": day, "gross_amount": amount}
    return row, decision


def bridge(rows, final="31.12.2026 00:00:00"):
    b = Mock()
    b.call.side_effect = lambda op, **kwargs: (
        {"settings": {"date_final_statement": final}} if op == "settings" else
        {"transactions": rows, "has_more": False, "next_cursor": None})
    return b


def esv_states(exempt_dec=True):
    states = {f"2026-{m:02d}": {"status": "self_due_minimum", "evidence": "synthetic reviewed record"}
              for m in range(8, 13)}
    if exempt_dec:
        states["2026-12"] = {"status": "employer_paid_minimum", "evidence": "synthetic PФУ record",
                             "employer_paid_uah": "1902.34"}
    return states


BASE = {"effective_date": "2026-08-11", "period": "year",
        "coverage_confirmed": True, "regime_confirmed": True,
        "ordinary_case_confirmed": True, "first_submission_confirmed": True,
        "previous_status": "accepted", "previous_evidence": "synthetic receipt 2",
        "previous_row12": "500.00", "previous_row23": "100.00",
        "registration_date": "2026-08-11", "esv_months": esv_states(),
        "today": date(2027, 1, 21)}


class DeclarationTests(unittest.TestCase):
    def year_data(self):
        a, ac = credit("a", "10000", "2026-09-10")
        z, zc = credit("b", "20000", "2026-12-10")
        return [a, z], [ac, zc]

    def test_cumulative_year_and_annex(self):
        rows, decisions = self.year_data()
        got = d.prepare(bridge(rows), confirmed=decisions, **BASE)
        self.assertEqual(got["status"], "worksheet_ready_for_manual_review")
        self.assertTrue(got["not_submittable"])
        amounts = {key: val["uah"] for key, val in got["rows"].items()}
        self.assertEqual(amounts["06"], "30000.00")
        self.assertEqual(amounts["11"], "1500.00")
        self.assertEqual(amounts["13"], "500.00")
        self.assertEqual(amounts["14"], "1000.00")
        self.assertEqual(amounts["23"], "300.00")
        self.assertEqual(amounts["25"], "200.00")
        self.assertEqual(amounts["21"], "7609.36")
        self.assertTrue(got["appendix_1"]["required"])
        self.assertEqual(got["appendix_1"]["rows"][-1]["column_2_base_uah"], "0.00")
        self.assertIn("F0103309", got["markdown_worksheet"])

    def test_annual_incomplete_december(self):
        rows, decisions = self.year_data()
        monthly = esv_states()
        monthly["2026-12"] = {"status": "unknown"}
        got = d.prepare(bridge(rows, "25.12.2026 00:00:00"), confirmed=decisions,
                        **{**BASE, "today": date(2026, 12, 26), "esv_months": monthly})
        self.assertEqual(got["status"], "INCOMPLETE_PREVIEW_DO_NOT_FILE")
        self.assertIn("reporting_period_not_closed", got["blockers"])
        self.assertIn("bank_final_statement_not_through_period_end", got["blockers"])
        self.assertIn("esv_unconfirmed_2026-12", got["blockers"])
        self.assertIsNone(got["rows"]["21"]["uah"])
        self.assertEqual(got["data_through"], "2026-12-26")
        self.assertIn("bank_final_statement_earlier_than_preview_range", got["blockers"])

    def test_stale_final_date_does_not_truncate_preview(self):
        rows, decisions = self.year_data()
        b = bridge(rows, "13.04.2026 00:00:00")
        got = d.prepare(b, confirmed=decisions, **{**BASE, "today": date(2026, 12, 26)})
        self.assertEqual(got["status"], "INCOMPLETE_PREVIEW_DO_NOT_FILE")
        self.assertEqual(got["bank_final_statement"], "2026-04-13")
        self.assertEqual(got["data_through"], "2026-12-26")
        self.assertIn("bank_final_statement_earlier_than_preview_range", got["blockers"])
        self.assertEqual(got["rows"]["06"]["uah"], "30000.00")
        self.assertEqual(b.call.call_args.kwargs["end_date"], "2026-12-26")

    def test_previous_missing_and_mismatch(self):
        rows, decisions = self.year_data()
        for previous in ("required_missing", "unknown"):
            result = d.prepare(bridge(rows), confirmed=decisions,
                               **{**BASE, "previous_status": previous})
            self.assertIsNone(result["rows"]["14"]["uah"])
            self.assertEqual(result["status"], "INCOMPLETE_PREVIEW_DO_NOT_FILE")
        result = d.prepare(bridge(rows), confirmed=decisions,
                           **{**BASE, "previous_row12": "100.00"})
        self.assertIn("previous_declared_amounts_do_not_match_confirmed_prior_income", result["blockers"])

    def test_first_quarter_of_activity(self):
        rows, decisions = self.year_data()
        got = d.prepare(bridge(rows[:1], "30.09.2026"), effective_date="2026-08-11",
                        period="nine_months", confirmed=decisions[:1], today=date(2026, 10, 1),
                        coverage_confirmed=True, regime_confirmed=True, ordinary_case_confirmed=True,
                        first_submission_confirmed=True)
        self.assertEqual(got["status"], "worksheet_ready_for_manual_review")
        self.assertEqual(got["rows"]["13"]["uah"], "0.00")
        self.assertEqual(got["rows"]["14"]["uah"], "500.00")
        self.assertFalse(got["appendix_1"]["required"])
        self.assertIsNone(got["rows"]["21"]["uah"])

    def test_all_exempt_and_amount_below_threshold(self):
        rows, decisions = self.year_data()
        months = {key: {"status": "employer_paid_minimum", "evidence": "synthetic",
                         "employer_paid_uah": "1902.34"} for key in esv_states()}
        got = d.prepare(bridge(rows), confirmed=decisions, **{**BASE, "esv_months": months})
        self.assertFalse(got["appendix_1"]["required"])
        self.assertIsNone(got["rows"]["21"]["uah"])
        months["2026-12"]["employer_paid_uah"] = "1902.33"
        got = d.prepare(bridge(rows), confirmed=decisions, **{**BASE, "esv_months": months})
        self.assertIn("esv_unconfirmed_2026-12", got["blockers"])
        self.assertIsNone(got["appendix_1"]["required"])

    def test_missing_coverage_and_regime(self):
        rows, decisions = self.year_data()
        got = d.prepare(bridge(rows), confirmed=[], **{**BASE, "coverage_confirmed": False,
                             "regime_confirmed": False, "first_submission_confirmed": False})
        self.assertIn("complete_income_coverage_not_confirmed", got["blockers"])
        self.assertIn("unresolved_transactions_or_nbu_rates", got["blockers"])
        self.assertIn("first_submission_status_not_confirmed", got["blockers"])
        self.assertIsNone(got["type"])

    def test_invalid_final_date(self):
        with self.assertRaises(ValueError):
            d.prepare(bridge([], "n/a"), confirmed=[], **BASE)

    def test_no_prior_required_with_zero_income(self):
        row, c = credit("b", "20000", "2026-12-10")
        got = d.prepare(bridge([row]), confirmed=[c], **{**BASE, "previous_status": "not_required",
                         "previous_evidence": "synthetic confirmed absence of prior reporting objects",
                         "previous_row12": "0", "previous_row23": "0"})
        self.assertEqual(got["status"], "worksheet_ready_for_manual_review")
        self.assertEqual(got["rows"]["14"]["uah"], "1000.00")

if __name__ == "__main__":
    unittest.main()
