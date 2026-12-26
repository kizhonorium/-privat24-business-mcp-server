"""2026 Ukrainian FOP group 3 (5%, no VAT): reviewed, provisional tax register.
No token, no payment, no declaration submission, no writes to the filesystem.
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from hashlib import sha256
import json
import os
import re
import urllib.parse
import urllib.request

from bank_client import TOKEN_ENV, make_opener

YEAR = 2026
SINGLE = Decimal("0.05")
MILITARY = Decimal("0.01")
ESV_MIN = Decimal("1902.34")
LIMIT = Decimal("10091049")
CENT = Decimal("0.01")
NBU_URL = "https://bank.gov.ua/NBUStatService/v1/statdirectory/exchangeNew"
CATEGORIES = {"income", "excluded", "single_tax_payment", "military_payment", "esv_payment"}
ESV_STATES = {"self_due_minimum", "employer_paid_minimum", "other_exemption_confirmed", "unknown"}


def iso(value: str) -> date:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("Expected YYYY-MM-DD.")
    return date.fromisoformat(value)


def span(start: str, end: str) -> tuple[date, date]:
    a, b = iso(start), iso(end)
    if a.year != YEAR or b.year != YEAR or a > b:
        raise ValueError("Only 2026 periods are supported.")
    return a, b


def money(value, *, positive=False) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        raise ValueError("Use decimal strings for monetary values.")
    t = str(value)
    if len(t) > 40 or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", t):
        raise ValueError("Invalid decimal amount.")
    try:
        d = Decimal(t)
    except InvalidOperation:
        raise ValueError("Invalid decimal amount.") from None
    if d > Decimal("1000000000000") or (positive and d <= 0):
        raise ValueError("Amount outside supported range.")
    return d


def uah(value: Decimal) -> str:
    return str(value.quantize(CENT, rounding=ROUND_HALF_UP))


def nbu_rate(currency: str, receipt_date: str, opener=None) -> Decimal:
    if TOKEN_ENV in os.environ:
        raise RuntimeError("Refusing public rate lookup with bank token in environment.")
    day = iso(receipt_date)
    if not re.fullmatch(r"[A-Z]{3}", currency):
        raise ValueError("Invalid currency code.")
    if currency == "UAH":
        return Decimal(1)
    url = NBU_URL + "?" + urllib.parse.urlencode({
        "json": "", "valcode": currency, "date": day.strftime("%Y%m%d")})
    # Fixed public endpoint, no authentication, cookies, redirects or proxies.
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
        with (opener or make_opener()).open(req, timeout=15) as response:
            if response.geturl() != url:
                raise ValueError("Unexpected NBU response URL.")
            raw = response.read(65537)
            if len(raw) > 65536:
                raise ValueError("NBU response too large.")
        data = json.loads(raw, parse_float=Decimal)
        if not isinstance(data, list) or len(data) != 1:
            raise ValueError("Expected exactly one NBU rate.")
        row = data[0]
        if row["cc"] != currency or row["exchangedate"] != day.strftime("%d.%m.%Y"):
            raise ValueError("NBU date/currency mismatch.")
        return money(row["rate"], positive=True)
    except Exception:
        raise ValueError("Exact official NBU rate could not be verified.") from None


def reference_key(row: dict) -> tuple[str, str]:
    ref, refn = row.get("REF"), row.get("REFN")
    if not isinstance(ref, str) or not ref or isinstance(refn, bool) or not isinstance(refn, (str, int)) or str(refn) == "":
        raise ValueError("Unidentifiable statement entry; manual reconciliation required.")
    return ref, str(refn)


def transaction_id(row: dict) -> str:
    # REF/REFN identify a bank posting, not necessarily its account-specific leg.
    # Include account and direction so the ID is stable across per-account and
    # consolidated statement requests. Existing 0.4.0 decisions must be reviewed again.
    ref, refn = reference_key(row)
    account, direction = row.get("AUT_MY_ACC"), row.get("TRANTYPE")
    if account is not None and (not isinstance(account, str) or not account.strip()):
        raise ValueError("Invalid statement account identifier.")
    return sha256(json.dumps([ref, refn, account, direction], ensure_ascii=False).encode()).hexdigest()


def is_mirror_pair(left: dict, right: dict) -> bool:
    """Only match an exact, posted, same-currency, cross-account debit/credit."""
    a, b = left.get("AUT_MY_ACC"), right.get("AUT_MY_ACC")
    if not isinstance(a, str) or not isinstance(b, str) or not a or not b or a == b:
        return False
    if {left.get("TRANTYPE"), right.get("TRANTYPE")} != {"D", "C"}:
        return False
    for field in ("CCY", "DAT_OD"):
        if not left.get(field) or left.get(field) != right.get(field):
            return False
    if any(r.get("PR_PR") != "r" or r.get("FL_REAL") != "r" for r in (left, right)):
        return False
    try:
        return (money(left.get("SUM"), positive=True) == money(right.get("SUM"), positive=True)
                and money(left.get("SUM_E"), positive=True) == money(right.get("SUM_E"), positive=True))
    except ValueError:
        return False


def reconcile(rows):
    """Deduplicate identical statement legs, retain matched mirror legs, reject conflicts."""
    index, groups = {}, {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Invalid statement entry.")
        key = transaction_id(row)
        if key in index:
            if index[key] != row:
                raise ValueError("Conflicting duplicate operation; reconcile before calculating.")
            continue
        index[key] = row
        groups.setdefault(reference_key(row), []).append(key)
    mirrors = {}
    for keys in groups.values():
        if len(keys) == 1:
            continue
        if len(keys) != 2 or not is_mirror_pair(index[keys[0]], index[keys[1]]):
            raise ValueError("Conflicting duplicate operation; reconcile before calculating.")
        mirrors[keys[0]] = keys[1]
        mirrors[keys[1]] = keys[0]
    return index, mirrors


def collect_transactions(bridge, start: str, end: str, account=None, max_pages=20,
                         include_details=False) -> list[dict]:
    span(start, end)
    if type(max_pages) is not int or not 1 <= max_pages <= 50:
        raise ValueError("max_pages must be 1–50.")
    rows: list[dict] = []
    cursor = None
    seen = set()
    for _ in range(max_pages):
        page = bridge.call("transactions", start_date=start, end_date=end,
                           account=account, cursor=cursor, limit=100,
                           include_details=include_details)
        if not isinstance(page.get("transactions"), list) or type(page.get("has_more")) is not bool:
            raise ValueError("Invalid statement page.")
        for row in page["transactions"]:
            if not isinstance(row, dict):
                raise ValueError("Invalid statement entry.")
            rows.append(row)
        if not page["has_more"]:
            index, _ = reconcile(rows)
            return list(index.values())
        cursor = page.get("next_cursor")
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            raise ValueError("Pagination cursor missing or repeated.")
        seen.add(cursor)
    raise ValueError("Incomplete statement: page cap reached. Increase max_pages or review smaller periods.")


def entry(row: dict) -> dict:
    direction = row.get("TRANTYPE")
    posted = row.get("PR_PR") == "r" and row.get("FL_REAL") == "r"
    # Do not silently discard ambiguous posting flags or assume the receipt date.
    known_nonposted = row.get("PR_PR") in {"p", "t", "n"}
    state = ("credit_review" if direction == "C" else "debit_review_optional"
             if direction == "D" else "unknown_direction") if posted else (
                 "not_posted" if known_nonposted else "unknown_status")
    return {"transaction_id": transaction_id(row), "review_status": state, **row}


def review_register(rows: list[dict]) -> dict:
    index, mirrors = reconcile(rows)
    entries = [entry(r) for r in index.values()]
    for record in entries:
        other = mirrors.get(record["transaction_id"])
        if other:
            record["mirror_candidate_transaction_id"] = other
            record["mirror_candidate_requires_review"] = True
    return {"statement_complete_for_requested_filter": True, "entries": entries,
            "mirror_candidate_pair_count": len(mirrors) // 2,
            "credit_review_count": sum(r["review_status"] == "credit_review" for r in entries),
            "ambiguous_status_count": sum(r["review_status"] in {"unknown_status", "unknown_direction"} for r in entries),
            "note": "All posted credits need explicit classification; bank date and amount alone are not a tax basis."}


def calculate(rows: list[dict], effective_date: str, period_end: str, confirmed: list[dict],
              esv_months: dict[str, str] | None = None, coverage_confirmed: bool = False,
              previous_declared_single_tax: str | None = None,
              previous_declared_military: str | None = None, rate_lookup=nbu_rate) -> dict:
    start, end = span(effective_date, period_end)
    if type(coverage_confirmed) is not bool:
        raise ValueError("coverage_confirmed must be boolean.")
    if not isinstance(confirmed, list):
        raise ValueError("Expected a list of reviewed operations.")
    index, mirrors = reconcile(rows)
    decisions = {}
    for c in confirmed:
        if not isinstance(c, dict):
            raise ValueError("Invalid review decision.")
        key = c.get("transaction_id")
        category = c.get("category")
        if key not in index or key in decisions or category not in CATEGORIES:
            raise ValueError("Unknown, duplicate or invalid review decision.")
        if not isinstance(c.get("evidence"), str) or not c["evidence"].strip():
            raise ValueError("Each decision requires a reason/document reference.")
        decisions[key] = c

    register, pending, payment_register = [], [], []
    income = Decimal(0)
    payments = {k: Decimal(0) for k in ("single_tax_payment", "military_payment", "esv_payment")}
    rate_cache = {}
    for key, row in index.items():
        state = entry(row)["review_status"]
        decision = decisions.get(key)
        if state in {"unknown_status", "unknown_direction"}:
            pending.append({"transaction_id": key, "reason": state})
            continue
        if state == "not_posted":
            if decision:
                raise ValueError("Cannot classify an unposted operation.")
            continue
        if decision is None:
            if state == "credit_review":
                pending.append({"transaction_id": key, "reason":
                                "mirror_credit_requires_exclusion_review" if key in mirrors else "unclassified_credit"})
            continue
        category = decision["category"]
        if key in mirrors and (state != "credit_review" or category != "excluded"):
            raise ValueError("Matched mirror legs require explicit internal-transfer exclusion review; cannot classify as income or tax payment.")
        if state == "credit_review" and category == "excluded":
            register.append({"transaction_id": key, "category": category, "evidence": decision["evidence"]})
            continue
        if state == "credit_review" and category == "income":
            day = iso(decision.get("receipt_date"))
            if not start <= day <= end:
                raise ValueError("Verified receipt date is outside reporting interval.")
            currency = row.get("CCY")
            if not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency):
                raise ValueError("Unsupported transaction currency.")
            bank_amount = money(row.get("SUM"), positive=True)
            gross = money(decision.get("gross_amount"), positive=True)
            if gross < bank_amount:
                raise ValueError("Confirmed gross cannot be less than credited amount in this ordinary-income model.")
            try:
                lookup_key = (currency, day.isoformat())
                if lookup_key not in rate_cache:
                    rate_cache[lookup_key] = (Decimal(1) if currency == "UAH"
                                              else money(rate_lookup(*lookup_key), positive=True))
                rate = rate_cache[lookup_key]
            except (ValueError, RuntimeError):
                pending.append({"transaction_id": key, "reason": "nbu_rate_unavailable"})
                continue
            value = gross * rate
            income += value
            register.append({"transaction_id": key, "category": category,
                             "receipt_date": day.isoformat(), "currency": currency,
                             "bank_amount": str(bank_amount), "confirmed_gross_amount": str(gross),
                             "nbu_rate_uah_per_unit": str(rate), "income_uah": uah(value),
                             "income_uah_unrounded": str(value), "evidence": decision["evidence"]})
            continue
        if state == "debit_review_optional" and category in payments:
            if row.get("CCY") != "UAH":
                raise ValueError("Only UAH tax payment entries are supported.")
            amount = money(row.get("SUM"), positive=True)
            payments[category] += amount
            payment_register.append({"transaction_id": key, "category": category, "amount_uah": uah(amount),
                                     "evidence": decision["evidence"]})
            continue
        raise ValueError("Decision does not match posted transaction direction.")

    monthly = {}
    states = esv_months if esv_months is not None else {}
    if not isinstance(states, dict):
        raise ValueError("esv_months must be a month-to-status map.")
    for month in range(start.month, end.month + 1):
        key = f"{YEAR}-{month:02d}"
        state = states.get(key, "unknown")
        if state not in ESV_STATES:
            raise ValueError("Unsupported ESV month status.")
        monthly[key] = {"status": state, "minimum_due_uah": (
            uah(ESV_MIN) if state == "self_due_minimum" else
            None if state == "unknown" else "0.00")}
    if set(states) - set(monthly):
        raise ValueError("ESV month outside reporting period.")
    esv_total = sum((ESV_MIN for x in monthly.values() if x["status"] == "self_due_minimum"), Decimal(0))
    esv_unknown = any(x["status"] == "unknown" for x in monthly.values())
    over_limit = income > LIMIT
    single, military = income * SINGLE, income * MILITARY
    complete = not pending and coverage_confirmed and not over_limit
    tax = {"single_tax_5pct_uah": uah(single), "military_1pct_uah": uah(military),
           "combined_uah": uah(Decimal(uah(single)) + Decimal(uah(military)))}
    incremental = None
    if (previous_declared_single_tax is None) != (previous_declared_military is None):
        raise ValueError("Supply both previously declared amounts or neither.")
    if previous_declared_single_tax is not None and complete:
        previous_s = money(previous_declared_single_tax)
        previous_m = money(previous_declared_military)
        incremental = {"single_tax_uah": uah(Decimal(uah(single)) - previous_s),
                       "military_uah": uah(Decimal(uah(military)) - previous_m),
                       "note": "Difference from confirmed earlier declared obligations, not payment debt. Negative values require review."}

    return {"year": YEAR, "effective_date_user_confirmed": effective_date, "period_end": period_end,
            "status": "reviewed_estimate" if complete else "incomplete_estimate",
            "annual_ordinary_income_limit_uah": uah(LIMIT), "limit_exceeded": over_limit,
            "coverage_confirmed": coverage_confirmed, "pending_review": pending,
            "mirror_candidate_pair_count": len(mirrors) // 2,
            "confirmed_ordinary_income_uah": uah(income),
            "ordinary_tax_estimate": tax,
            "difference_from_previous_declaration": incremental,
            "esv": {"minimum_confirmed_subtotal_uah": uah(esv_total),
                    "unknown_months": esv_unknown, "months": monthly},
            "confirmed_bank_payments": {k: uah(v) for k, v in payments.items()},
            "income_register": register, "payment_register": payment_register,
            "notes": ["Not a filed declaration or official debt. Only ordinary 5% group-3 income supported.",
                      "No auto-deduction of fees, expenses, currency sales, transfers, payments or refunds.",
                      "Confirm income exclusions and gross contractual receipt amount with source documents.",
                      "Confirm ESV employer contributions by month with official records; unknown is not zero.",
                      "Bank payments are not proof of allocation by tax authority; reconcile with DПС.",
                      "Totals calculated with Decimal; rounded to kopecks at aggregate level."] }


def estimate_compensation_split(total_rate_usd: str, payroll_net_usd: str) -> dict:
    """Contractual forecast only: net payroll is deducted from total rate per user-confirmed agreement."""
    total = money(total_rate_usd, positive=True)
    payroll = money(payroll_net_usd)
    if payroll > total:
        raise ValueError("Net payroll cannot exceed total rate.")
    fop = total - payroll
    st, mt = Decimal(uah(fop * SINGLE)), Decimal(uah(fop * MILITARY))
    return {"forecast_only": True, "total_rate_usd": uah(total),
            "payroll_net_usd": uah(payroll), "forecast_fop_receipt_usd": uah(fop),
            "illustrative_single_tax_usd": uah(st), "illustrative_military_usd": uah(mt),
            "forecast_fop_after_tax_usd": uah(fop - st - mt),
            "forecast_total_net_usd": uah(total - st - mt),
            "notes": ["Assumes only net payroll is deducted from contractual rate.",
                      "Payroll withholding and employer ESV are not calculated or verified.",
                      "Illustrative USD only; actual FOP tax uses official NBU rate on confirmed receipt date and UAH totals.",
                      "No ESV, other costs or prior liabilities included."]}
