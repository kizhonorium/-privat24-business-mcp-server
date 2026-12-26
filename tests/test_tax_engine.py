import unittest
from decimal import Decimal
from unittest.mock import Mock
import io
import json

import tax_engine as t

START, END = "2026-08-11", "2026-09-30"


def row(ref="one", direction="C", currency="USD", amount="100", **kwargs):
    return {"REF": ref, "REFN": "1", "TRANTYPE": direction, "CCY": currency,
            "SUM": amount, "PR_PR": "r", "FL_REAL": "r", **kwargs}


def decision(r, category="income", gross="100"):
    return {"transaction_id": t.transaction_id(r), "category": category,
            "evidence": "synthetic invoice", "receipt_date": "2026-09-05", "gross_amount": gross}


class TaxEngineTests(unittest.TestCase):
    def test_confirmed_gross_and_rate(self):
        r = row()
        result = t.calculate([r], START, END, [decision(r, gross="105")],
                             {"2026-08": "self_due_minimum", "2026-09": "employer_paid_minimum"},
                             True, "0", "0", rate_lookup=lambda *_: Decimal("42.50"))
        self.assertEqual(result["confirmed_ordinary_income_uah"], "4462.50")
        self.assertEqual(result["ordinary_tax_estimate"]["single_tax_5pct_uah"], "223.13")
        self.assertEqual(result["ordinary_tax_estimate"]["military_1pct_uah"], "44.63")
        self.assertEqual(result["esv"]["minimum_confirmed_subtotal_uah"], "1902.34")
        self.assertEqual(result["status"], "reviewed_estimate")

    def test_unclassified_never_assumed_income_or_final(self):
        result = t.calculate([row()], START, END, [], coverage_confirmed=True)
        self.assertEqual(result["status"], "incomplete_estimate")
        self.assertEqual(result["pending_review"][0]["reason"], "unclassified_credit")
        self.assertTrue(result["esv"]["unknown_months"])
        self.assertIsNone(result["esv"]["months"]["2026-08"]["minimum_due_uah"])

    def test_confirmed_exclusion_and_tax_payment(self):
        a = row()
        b = row("tax", "D", "UAH", "200")
        result = t.calculate([a, b], START, END, [decision(a, "excluded"), decision(b, "single_tax_payment")])
        self.assertEqual(result["confirmed_ordinary_income_uah"], "0.00")
        self.assertEqual(result["confirmed_bank_payments"]["single_tax_payment"], "200.00")
        self.assertEqual(result["ordinary_tax_estimate"]["single_tax_5pct_uah"], "0.00")
        self.assertEqual(result["status"], "incomplete_estimate")  # coverage not confirmed

    def test_duplicate_and_direction(self):
        a = row(currency="UAH")
        result = t.calculate([a, a], START, END, [decision(a)])
        self.assertEqual(result["confirmed_ordinary_income_uah"], "100.00")
        with self.assertRaises(ValueError):
            t.calculate([a, {**a, "SUM": "200"}], START, END, [])
        with self.assertRaises(ValueError):
            t.calculate([a], START, END, [decision(a, "single_tax_payment")])

    def test_rate_unavailable_or_wrong_gross(self):
        a = row()
        rate = Mock(side_effect=ValueError)
        result = t.calculate([a], START, END, [decision(a)], coverage_confirmed=True, rate_lookup=rate)
        self.assertEqual(result["pending_review"][0]["reason"], "nbu_rate_unavailable")
        self.assertEqual(result["status"], "incomplete_estimate")
        with self.assertRaises(ValueError):
            t.calculate([a], START, END, [decision(a, gross="99")])

    def test_period_and_annual_limit(self):
        a = row(currency="UAH", amount="11000000")
        result = t.calculate([a], START, END, [decision(a, gross="11000000")], coverage_confirmed=True)
        self.assertTrue(result["limit_exceeded"])
        self.assertEqual(result["status"], "incomplete_estimate")
        with self.assertRaises(ValueError):
            t.calculate([], "2027-01-01", "2027-03-31", [])

    def test_nonposted_and_ambiguous(self):
        a, b = row(PR_PR="p"), row("other", FL_REAL="i")
        result = t.calculate([a, b], START, END, [])
        self.assertEqual(len(result["pending_review"]), 1)
        self.assertEqual(result["pending_review"][0]["reason"], "unknown_status")

    def test_pagination(self):
        a, b = row(), row("two")
        bridge = Mock()
        bridge.call.side_effect = [
            {"transactions": [a], "has_more": True, "next_cursor": "next"},
            {"transactions": [a, b], "has_more": False, "next_cursor": None},
        ]
        self.assertEqual(t.collect_transactions(bridge, START, END), [a, b])
        self.assertEqual(bridge.call.call_args.kwargs["cursor"], "next")
        bridge.call.side_effect = None
        bridge.call.return_value = {"transactions": [a], "has_more": True, "next_cursor": "next"}
        with self.assertRaises(ValueError):
            t.collect_transactions(bridge, START, END, max_pages=1)
        with self.assertRaises(ValueError):
            t.collect_transactions(bridge, START, END, max_pages=3)

    def test_nbu_exact_date_and_no_token(self):
        class Response(io.BytesIO):
            def __init__(self, request, date):
                self.url = request.full_url
                super().__init__(json.dumps([{"cc": "USD", "exchangedate": date, "rate": 42.1234}]).encode())
            def geturl(self):
                return self.url
        opener = Mock()
        opener.open.side_effect = lambda req, **kw: Response(req, "05.09.2026")
        self.assertEqual(t.nbu_rate("USD", "2026-09-05", opener), Decimal("42.1234"))
        req = opener.open.call_args.args[0]
        self.assertTrue(req.full_url.startswith("https://bank.gov.ua/"))
        self.assertNotIn("Token", req.headers)
        opener.open.side_effect = lambda req, **kw: Response(req, "04.09.2026")
        with self.assertRaises(ValueError):
            t.nbu_rate("USD", "2026-09-05", opener)

    def test_compensation_forecast_generic(self):
        result = t.estimate_compensation_split("6000", "500")
        self.assertEqual(result["forecast_fop_receipt_usd"], "5500.00")
        self.assertEqual(result["forecast_total_net_usd"], "5670.00")
        self.assertTrue(result["forecast_only"])

if __name__ == "__main__":
    unittest.main()
