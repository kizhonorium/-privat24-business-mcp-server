#!/usr/bin/python3
"""Trusted, stdlib-only, one-request read-only ACP client. JSON in/out via pipes."""
import datetime as dt
import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request

HOST = "https://acp.privatbank.ua"
TOKEN_ENV = "PRIVAT24_BUSINESS_TOKEN"
MAX_BYTES = 2 * 1024 * 1024
PATHS = {
    "settings": "/api/statements/settings",
    "balances": "/api/statements/balance",
    "transactions": "/api/statements/transactions",
    "rates": "/api/proxy/currency/",
    "rates_history": "/api/proxy/currency/history",
}
BALANCE_FIELDS = (
    "acc", "currency", "balanceIn", "balanceInEq", "balanceOut", "balanceOutEq",
    "turnoverDebt", "turnoverDebtEq", "turnoverCred", "turnoverCredEq",
    "date_open_acc_reg", "date_close_acc", "is_final_bal",
)
TRANSACTION_FIELDS = (
    "AUT_MY_ACC", "CCY", "FL_REAL", "PR_PR", "DAT_KL", "DAT_OD", "SUM",
    "SUM_E", "REF", "REFN", "ID", "TRANTYPE", "DATE_TIME_DAT_OD_TIM_P",
    "STRUCT_CODE", "STRUCT_TYPE",
)
SETTINGS_FIELDS = ("phase", "today", "lastday", "work_balance",
                   "server_date_time", "date_final_statement")
ACCOUNT_RE = re.compile(r"(?:UA[0-9]{27}|[0-9]{14})\Z")
CURSOR_RE = re.compile(r"[A-Za-z0-9_.:+/=-]{1,256}\Z")


class ClientError(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def date_value(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ClientError("Use ISO dates YYYY-MM-DD.")
    try:
        return dt.date.fromisoformat(value)
    except ValueError:
        raise ClientError("Invalid date.") from None


def request_spec(payload):
    if not isinstance(payload, dict):
        raise ClientError("Invalid request.")
    op = payload.get("op")
    if not isinstance(op, str) or op not in PATHS:
        raise ClientError("Operation not allowed.")
    params = {}
    allowed = {"op"}
    if op in ("balances", "transactions", "rates_history"):
        allowed.update(("start_date", "end_date"))
        start = date_value(payload.get("start_date"))
        end = date_value(payload.get("end_date"))
        max_days = 15 if op == "rates_history" else 366
        if not 1 <= (end - start).days + 1 <= max_days:
            raise ClientError("Invalid date range.")
        params.update(startDate=start.strftime("%d-%m-%Y"), endDate=end.strftime("%d-%m-%Y"))
    if op in ("balances", "transactions"):
        allowed.update(("account", "cursor", "limit"))
        account = payload.get("account")
        cursor = payload.get("cursor")
        limit = payload.get("limit", 20)
        if account is not None:
            if not isinstance(account, str) or not ACCOUNT_RE.fullmatch(account):
                raise ClientError("Invalid account format.")
            params["acc"] = account
        if cursor is not None:
            if not isinstance(cursor, str) or not CURSOR_RE.fullmatch(cursor):
                raise ClientError("Invalid pagination cursor.")
            params["followId"] = cursor
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ClientError("Limit must be between 1 and 100.")
        params["limit"] = limit
    if op == "transactions":
        allowed.add("include_details")
        if type(payload.get("include_details", False)) is not bool:
            raise ClientError("Invalid details option.")
    if set(payload) - allowed:
        raise ClientError("Unexpected parameter.")
    query = urllib.parse.urlencode(params)
    return op, HOST + PATHS[op] + ("?" + query if query else "")


def pick(row, keys):
    if not isinstance(row, dict):
        raise ClientError("Unexpected response schema.")
    return {k: row[k] for k in keys if k in row and
            (row[k] is None or isinstance(row[k], (str, int, float, bool)))}


def rate_projection(data):
    # v3 documents a currency-keyed map with B/S records. Preserve history lists
    # if supplied; reject an unknown shape rather than return misleading emptiness.
    if isinstance(data, list):
        return [rate_projection(item) for item in data]
    if not isinstance(data, dict):
        raise ClientError("Unexpected currency response schema.")
    result = {}
    for key, value in data.items():
        if isinstance(key, str) and re.fullmatch(r"[A-Z]{3}", key) and isinstance(value, dict):
            sides = {}
            for side in ("B", "S"):
                if side in value:
                    sides[side] = pick(value[side], ("date", "rate", "rate_delta", "nbuRate"))
            if sides:
                result[key] = sides
    if not result:
        raise ClientError("Unexpected currency response schema.")
    return result


def project(op, data, include_details=False):
    if isinstance(data, dict) and data.get("status") not in (None, "SUCCESS"):
        raise ClientError("Bank rejected the request; check token, permissions and IP restrictions.")
    if op in ("rates", "rates_history"):
        return {"rates": rate_projection(data)}
    if not isinstance(data, dict) or data.get("status") != "SUCCESS":
        raise ClientError("Unexpected bank response status.")
    if op == "settings":
        return {"settings": pick(data.get("settings"), SETTINGS_FIELDS)}
    rows = data.get(op)
    more = data.get("exist_next_page")
    if not isinstance(rows, list) or type(more) is not bool:
        raise ClientError("Unexpected statement response schema.")
    cursor = data.get("next_page_id") if more else None
    if more and (not isinstance(cursor, str) or not CURSOR_RE.fullmatch(cursor)):
        raise ClientError("Missing or unsupported next-page cursor.")
    fields = BALANCE_FIELDS if op == "balances" else TRANSACTION_FIELDS
    if op == "transactions" and include_details:
        fields += ("AUT_CNTR_NAM", "OSND")
    return {op: [pick(row, fields) for row in rows],
            "has_more": more, "next_cursor": cursor}


def make_opener():
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                       urllib.request.HTTPSHandler(context=context),
                                       NoRedirect())


def fetch(payload, token, opener=None):
    op, url = request_spec(payload)
    if not token or not token.isascii() or any(ord(c) < 33 or ord(c) > 126 for c in token):
        raise ClientError("Missing or invalid local token.")
    req = urllib.request.Request(url, method="GET", headers={
        "User-Agent": "Privat24BusinessReadOnly/1.0",
        "Content-Type": "application/json;charset=utf8",
        "Accept": "application/json",
        "token": token,
    })
    try:
        with (opener or make_opener()).open(req, timeout=20) as resp:
            if resp.geturl() != url:
                raise ClientError("Unexpected response URL.")
            raw = resp.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise ClientError("Response too large; reduce page size.")
            charset = resp.headers.get_content_charset() or "utf-8"
            if charset.lower() not in ("utf-8", "utf8", "cp1251", "windows-1251"):
                raise ClientError("Unsupported response encoding.")
            try:
                body = raw.decode(charset)
            except UnicodeDecodeError:
                if resp.headers.get_content_charset():
                    raise
                body = raw.decode("cp1251")
            if token in body:
                raise ClientError("Unexpected sensitive response; discarded.")
            output = project(op, json.loads(body), payload.get("include_details", False))
            # Catch escaped token echoes after parsing too.
            if token in json.dumps(output, ensure_ascii=False):
                raise ClientError("Unexpected sensitive response; discarded.")
            return output
    except urllib.error.HTTPError as exc:
        raise ClientError("Bank HTTP error (%d)." % exc.code) from None
    except ClientError:
        raise
    except Exception:
        raise ClientError("Bank request failed or response could not be decoded.") from None


def main():
    # No token on argv, no environment dumps, no tracebacks or raw error bodies.
    token = os.environ.pop(TOKEN_ENV, "")
    try:
        raw = sys.stdin.read(16385)
        if len(raw) > 16384:
            raise ClientError("Request too large.")
        response = fetch(json.loads(raw), token)
        print(json.dumps({"ok": True, "data": response}, ensure_ascii=True, allow_nan=False))
    except ClientError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
    except Exception:
        print('{"ok":false,"error":"Invalid request or response."}')


if __name__ == "__main__":
    main()
