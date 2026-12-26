import io
import json
import ssl
import unittest
from email.message import Message
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import bank_client as c

TOKEN = "synthetic-test-secret"
BASE = {"op": "transactions", "start_date": "2026-08-11", "end_date": "2026-09-30"}
PAGE = {"status": "SUCCESS", "type": "transactions", "exist_next_page": True,
        "next_page_id": "123_online", "transactions": [
            {"REF": "fixture", "REFN": "1", "SUM": "123.45", "TRANTYPE": "C",
             "OSND": "Synthetic payment", "AUT_CNTR_CRF": "not-returned",
             "PAYER_ULTMT_DOCUMENT": "not-returned"}]}


class Response(io.BytesIO):
    def __init__(self, data, url, charset="utf-8"):
        super().__init__(data)
        self.url = url
        self.headers = Message()
        self.headers["Content-Type"] = "application/json; charset=" + charset

    def geturl(self):
        return self.url


class Opener:
    def __init__(self, body=PAGE, charset="utf-8", redirect=False):
        self.body, self.charset, self.redirect = body, charset, redirect
        self.request = None

    def open(self, request, timeout):
        self.request = request
        if self.redirect:
            raise HTTPError(request.full_url, 302, "redirect", {}, None)
        raw = json.dumps(self.body, ensure_ascii=False).encode(self.charset)
        return Response(raw, request.full_url, self.charset)


class ClientTests(unittest.TestCase):
    def test_read_request_and_pagination(self):
        opener = Opener()
        result = c.fetch({**BASE, "cursor": "abc_online", "limit": 50}, TOKEN, opener)
        request = opener.request
        url = urlsplit(request.full_url)
        self.assertEqual((url.scheme, url.netloc, url.path),
                         ("https", "acp.privatbank.ua", "/api/statements/transactions"))
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(parse_qs(url.query), {"startDate": ["11-08-2026"],
                         "endDate": ["30-09-2026"], "followId": ["abc_online"], "limit": ["50"]})
        self.assertTrue(request.get_header("Token") == TOKEN)
        self.assertNotIn(TOKEN, request.full_url)
        self.assertEqual(result["next_cursor"], "123_online")
        self.assertEqual(result["transactions"][0]["SUM"], "123.45")
        self.assertNotIn("OSND", result["transactions"][0])
        self.assertNotIn("AUT_CNTR_CRF", result["transactions"][0])

    def test_opt_in_details_no_identity(self):
        row = c.fetch({**BASE, "include_details": True}, TOKEN, Opener())["transactions"][0]
        self.assertEqual(row["OSND"], "Synthetic payment")
        self.assertNotIn("PAYER_ULTMT_DOCUMENT", row)

    def test_invalid_operations_and_parameters(self):
        for payload in ({"op": "payment"}, {"op": "https://example.com"},
                        {**BASE, "url": "https://example.com"}, {**BASE, "limit": 101},
                        {**BASE, "start_date": "2026-02-30"}, {**BASE, "account": "../"},
                        {**BASE, "cursor": "abc&url=bad"}, {**BASE, "limit": True},
                        {**BASE, "end_date": "2026-08-01"}):
            with self.subTest(payload=payload), self.assertRaises(c.ClientError):
                c.request_spec(payload)

    def test_redirect_and_bank_error(self):
        with self.assertRaisesRegex(c.ClientError, "302"):
            c.fetch(BASE, TOKEN, Opener(redirect=True))
        with self.assertRaises(c.ClientError):
            c.fetch(BASE, TOKEN, Opener({"status": "ERROR", "message": TOKEN}))

    def test_real_redirect_handler_blocks_redirects(self):
        handler = c.NoRedirect()
        self.assertIsNone(handler.redirect_request(None, None, 302, "", {}, "https://example.org"))
        opener = c.make_opener()
        https = next(h for h in opener.handlers if isinstance(h, c.urllib.request.HTTPSHandler))
        self.assertGreaterEqual(https._context.minimum_version, ssl.TLSVersion.TLSv1_2)
        self.assertTrue(https._context.check_hostname)
        self.assertEqual(https._context.verify_mode, ssl.CERT_REQUIRED)

    def test_missing_token_and_cursor(self):
        with self.assertRaises(c.ClientError):
            c.fetch(BASE, "", Opener())
        with self.assertRaises(c.ClientError):
            c.fetch(BASE, TOKEN, Opener({**PAGE, "next_page_id": None}))

    def test_final_page(self):
        out = c.fetch(BASE, TOKEN, Opener({**PAGE, "exist_next_page": False}))
        self.assertFalse(out["has_more"])
        self.assertIsNone(out["next_cursor"])

    def test_cp1251(self):
        row = {**PAGE["transactions"][0], "OSND": "Оплата"}
        out = c.fetch({**BASE, "include_details": True}, TOKEN,
                      Opener({**PAGE, "transactions": [row]}, "cp1251"))
        self.assertEqual(out["transactions"][0]["OSND"], "Оплата")

    def test_rate_schema_and_range(self):
        out = c.fetch({"op": "rates"}, TOKEN, Opener({"USD": {"B": {"nbuRate": "44.66"}}}))
        self.assertEqual(out["rates"]["USD"]["B"]["nbuRate"], "44.66")
        with self.assertRaises(c.ClientError):
            c.request_spec({"op": "rates_history", "start_date": "2026-01-01", "end_date": "2026-01-16"})

    def test_token_echo_never_returned(self):
        with self.assertRaises(c.ClientError):
            c.fetch(BASE, TOKEN, Opener({**PAGE, "transactions": [{"REF": TOKEN}]}))

    def test_settings_and_balance(self):
        data = c.project("settings", {"status": "SUCCESS", "settings": {"phase": "WRK"}})
        self.assertEqual(data["settings"]["phase"], "WRK")
        out = c.project("balances", {"status": "SUCCESS", "exist_next_page": False,
                        "balances": [{"currency": "UAH", "balanceOut": "100", "nameACC": "private"}]})
        self.assertEqual(out["balances"], [{"currency": "UAH", "balanceOut": "100"}])


if __name__ == "__main__":
    unittest.main()
