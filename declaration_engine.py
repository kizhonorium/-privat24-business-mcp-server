"""Non-submittable F0103309 field worksheet for ordinary group-3 FOP, 2026.
No filing, signatures, financial writes, personal identity fields or fabricated XML.
"""
from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import tax_engine as tax

FORM = "F0103309"
APPENDIX = "F0133109"
FORM_URL = "https://cabinet.tax.gov.ua/ws/api/public/forms/pdf/F0103309"
PERIODS = {
    "q1": ("I квартал", date(2026, 3, 31), date(2025, 12, 31)),
    "half_year": ("півріччя", date(2026, 6, 30), date(2026, 3, 31)),
    "nine_months": ("три квартали", date(2026, 9, 30), date(2026, 6, 30)),
    "year": ("рік", date(2026, 12, 31), date(2026, 9, 30)),
}
MIN_BASE = Decimal("8647.00")
ROWS = {
    "06": "Дохід за ставкою 5 %",
    "08": "Загальна сума доходу",
    "11": "Єдиний податок за ставкою 5 %",
    "12": "Нараховано всього",
    "13": "Рядок 12 попередньої декларації",
    "14.1": "Єдиний податок за поточний період (12 − 13)",
    "14": "Загальна сума єдиного податку за поточний період",
    "21": "ЄСВ, усього графа 4 розділу 9 додатка 1",
    "23": "Військовий збір 1 %",
    "24": "Рядок 23 попередньої декларації",
    "25": "Військовий збір за поточний період (23 − 24)",
}


def local_day():
    return datetime.now(ZoneInfo("Europe/Kyiv")).date()


def final_statement_day(settings):
    value = settings.get("date_final_statement") if isinstance(settings, dict) else None
    if not isinstance(value, str):
        raise ValueError("Missing final statement date; cannot prepare declaration.")
    # Official ACP format dd.mm.yyyy hh:mm:ss, with ISO accepted as well.
    for fmt in ("%d.%m.%Y %H:%M:%S", "%d.%m.%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            pass
    raise ValueError("Unexpected final statement date format.")


def period_spec(period):
    if period not in PERIODS:
        raise ValueError("Use q1, half_year, nine_months, or year.")
    return PERIODS[period]


def schema():
    return {
        "form": FORM, "appendix_1": APPENDIX, "year": 2026, "official_form": FORM_URL,
        "type": "01 Звітна (first declaration for the specified period only)",
        "periods": {k: {"label": v[0], "end": v[1].isoformat()} for k, v in PERIODS.items()},
        "rows": ROWS,
        "manual_header_fields": {
            "4": "Контролюючий орган", "5": "Платник податку", "6": "Податкова адреса, контакти",
            "7": "РНОКПП / паспорт за законною підставою",
            "9": "Фактична чисельність найманих працівників ФОП",
            "10": "КВЕД види діяльності у звітному періоді",
        },
        "warnings": ["No XML or electronic tax submission; worksheet for manual entry.",
                     "No identifiers, employer names or private evidence are persisted.",
                     "Only group 3, 5%, no VAT, ordinary income, first submission; no corrections, land MПЗ or special rates."],
    }


def prior_amounts(status, evidence, prev_single, prev_military, first_period,
                  expected_single, expected_military, blockers):
    if first_period:
        if status not in {"unknown", "not_applicable"} or prev_single is not None or prev_military is not None:
            raise ValueError("No previous reporting period under confirmed regime; omit previous amounts.")
        return Decimal(0), Decimal(0)
    if status not in {"accepted", "not_required", "required_missing", "unknown"}:
        raise ValueError("Unsupported previous declaration status.")
    if status in {"unknown", "required_missing"}:
        blockers.append("previous_declaration_required_missing" if status == "required_missing"
                        else "previous_declaration_status_unknown")
        return None, None
    if not isinstance(evidence, str) or not evidence.strip() or prev_single is None or prev_military is None:
        blockers.append("previous_declaration_evidence_or_amounts_missing")
        return None, None
    ps, pm = tax.money(prev_single), tax.money(prev_military)
    if ps != Decimal(tax.uah(ps)) or pm != Decimal(tax.uah(pm)):
        raise ValueError("Previous declaration amounts must be in hryvnias and kopecks.")
    if (ps, pm) != (expected_single, expected_military):
        blockers.append("previous_declared_amounts_do_not_match_confirmed_prior_income")
        return None, None
    return ps, pm


def esv_appendix(registration_date, effective_date, end, monthly, blockers):
    if registration_date is None:
        blockers.append("confirmed_fop_registration_date_required_for_esv")
        return {"form": APPENDIX, "required": None, "rows": [], "total_uah": None}
    reg = tax.iso(registration_date)
    if reg.year != 2026 or reg > effective_date or reg.month != effective_date.month:
        blockers.append("esv_registration_or_regime_period_requires_manual_review")
        return {"form": APPENDIX, "required": None, "rows": [], "total_uah": None}
    monthly = monthly or {}
    if not isinstance(monthly, dict):
        raise ValueError("esv_months must be a month-to-confirmation map.")
    keys = [f"2026-{m:02d}" for m in range(reg.month, end.month + 1)]
    if set(monthly) - set(keys):
        raise ValueError("ESV confirmations outside active FOP months.")
    rows = []
    total = Decimal(0)
    unknown = False
    needs_appendix = False
    for month in range(1, 13):
        key = f"2026-{month:02d}"
        base = rate = contribution = None
        status = "outside_registration_period"
        if key in keys:
            item = monthly.get(key, {})
            if not isinstance(item, dict):
                raise ValueError("Each ESV month must contain status and evidence.")
            status = item.get("status", "unknown")
            if status not in tax.ESV_STATES:
                raise ValueError("Unsupported ESV status.")
            evidence = item.get("evidence")
            if status != "unknown" and (not isinstance(evidence, str) or not evidence.strip()):
                status = "unknown"
            if status == "employer_paid_minimum":
                amount = item.get("employer_paid_uah")
                if amount is None or tax.money(amount) < tax.ESV_MIN:
                    status = "unknown"
            if status == "self_due_minimum":
                needs_appendix = True
                base, rate, contribution = tax.uah(MIN_BASE), "22", tax.uah(tax.ESV_MIN)
                total += tax.ESV_MIN
            elif status in {"employer_paid_minimum", "other_exemption_confirmed"}:
                base, contribution = "0.00", "0.00"
                # Leave rate for manual application of the official UI's validation rules.
            else:
                unknown = True
                blockers.append("esv_unconfirmed_" + key)
        rows.append({"month": key, "status": status, "column_2_base_uah": base,
                     "column_3_rate_percent": rate, "column_4_esv_uah": contribution})
    return {"form": APPENDIX, "required": True if needs_appendix else None if unknown else False,
            "rows": rows, "total_uah": None if unknown else tax.uah(total),
            "confirmed_minimum_subtotal_uah": tax.uah(total),
            "note": "Unknown is not exemption. Reconcile amounts due/paid with DПС; outside-registration months and exempt rate fields require manual UI validation."}


def prepare(bridge, effective_date: str, period: str, confirmed: list[dict],
            coverage_confirmed=False, regime_confirmed=False, ordinary_case_confirmed=False,
            first_submission_confirmed=False, previous_status="unknown", previous_evidence=None,
            previous_row12=None, previous_row23=None, registration_date=None, esv_months=None,
            max_pages=20, *, today=None, rate_lookup=tax.nbu_rate):
    label, end, previous_end = period_spec(period)
    start, _ = tax.span(effective_date, end.isoformat())
    today = today or local_day()
    final = final_statement_day(bridge.call("settings").get("settings"))
    # The bank's final-statement date is a readiness signal, not a query limit.
    # A stale date must not hide later posted entries from a preliminary worksheet.
    cutoff = min(end, today)
    if cutoff < start:
        raise ValueError("Requested reporting period has not started.")
    blockers = []
    if today <= end:
        blockers.append("reporting_period_not_closed")
    if final < end:
        blockers.append("bank_final_statement_not_through_period_end")
    if final < cutoff:
        blockers.append("bank_final_statement_earlier_than_preview_range")
    if final > today:
        blockers.append("bank_final_statement_in_future")
    if not regime_confirmed:
        blockers.append("group3_effective_date_and_rate_not_confirmed")
    if not ordinary_case_confirmed:
        blockers.append("ordinary_case_no_special_rates_or_land_mpo_not_confirmed")
    if not first_submission_confirmed:
        blockers.append("first_submission_status_not_confirmed")
    rows = tax.collect_transactions(bridge, effective_date, cutoff.isoformat(), None, max_pages)
    result = tax.calculate(rows, effective_date, cutoff.isoformat(), confirmed,
                           coverage_confirmed=coverage_confirmed, rate_lookup=rate_lookup)
    if not coverage_confirmed:
        blockers.append("complete_income_coverage_not_confirmed")
    if result["pending_review"]:
        blockers.append("unresolved_transactions_or_nbu_rates")
    if result["limit_exceeded"]:
        blockers.append("annual_income_limit_exceeded")
    # Use rounded declaration line 06 as the basis for line formulas, not USD estimates.
    income = Decimal(result["confirmed_ordinary_income_uah"])
    single = Decimal(tax.uah(income * tax.SINGLE))
    military = Decimal(tax.uah(income * tax.MILITARY))
    prior_income = sum((Decimal(r["income_uah_unrounded"]) for r in result["income_register"]
                       if r["category"] == "income" and tax.iso(r["receipt_date"]) <= previous_end), Decimal(0))
    prior_income = Decimal(tax.uah(prior_income))
    ps, pm = prior_amounts(previous_status, previous_evidence, previous_row12, previous_row23,
                          start > previous_end, Decimal(tax.uah(prior_income * tax.SINGLE)),
                          Decimal(tax.uah(prior_income * tax.MILITARY)), blockers)
    if ps is not None and (ps > single or pm > military):
        blockers.append("negative_current_obligation_requires_manual_review")
        ps = pm = None
    appendix = (esv_appendix(registration_date, start, end, esv_months, blockers)
                if period == "year" else {"form": APPENDIX, "required": False,
                                           "rows": [], "total_uah": None,
                                           "note": "Ordinary quarterly return: annual appendix is not included."})
    values = {"06": tax.uah(income), "08": tax.uah(income),
              "11": tax.uah(single), "12": tax.uah(single),
              "13": None if ps is None else tax.uah(ps),
              "14.1": None if ps is None else tax.uah(single - ps),
              "14": None if ps is None else tax.uah(single - ps),
              "21": appendix["total_uah"] if appendix["required"] is True else None,
              "23": tax.uah(military), "24": None if pm is None else tax.uah(pm),
              "25": None if pm is None else tax.uah(military - pm)}
    status = "worksheet_ready_for_manual_review" if not blockers else "INCOMPLETE_PREVIEW_DO_NOT_FILE"
    out = {"status": status, "not_submittable": True, "form": FORM,
           "type": "01 Звітна" if first_submission_confirmed else None,
           "year": 2026, "period": label, "effective_date": effective_date,
           "period_end": end.isoformat(), "data_through": cutoff.isoformat(),
           "bank_final_statement": final.isoformat(), "blockers": blockers,
           "data_through_note": "Requested statement range end, not proof of completeness or latest transaction date.",
           "rows": {k: {"label": ROWS[k], "uah": v} for k, v in values.items()},
           "appendix_1": appendix, "pending_review": result["pending_review"],
           "confirmed_bank_payments": result["confirmed_bank_payments"],
           "manual_header_fields": schema()["manual_header_fields"],
           "notes": ["For manual entry after validation in Privat24 Business or DПС cabinet; not XML.",
                     "Null means blank/inapplicable or unresolved, never substitute zero for unresolved fields.",
                     "No prior bank payments deducted from declared obligations; previous accepted declaration values are separate.",
                     "Salary is not automatically FOP income; no forecast or employer advance counts as confirmed exemption.",
                     "Check current form version and receipt No. 2 when manually filing; no signing or submission by MCP."]}
    lines = [f"# {FORM} — {label} 2026 — {status}", f"Дані по {cutoff.isoformat()}",
             "", "| Рядок | Показник | грн |", "|---|---|---:|"]
    lines.extend(f"| {k} | {ROWS[k]} | {v if v is not None else '—'} |" for k, v in values.items())
    if period == "year":
        lines.extend(["", f"## Додаток 1 {APPENDIX}", "| Місяць | Статус | База | ЄСВ |",
                      "|---|---|---:|---:|"])
        lines.extend(f"| {r['month']} | {r['status']} | {r['column_2_base_uah'] or '—'} | {r['column_4_esv_uah'] or '—'} |"
                     for r in appendix["rows"])
    lines.extend(["", "Перевірити: " + (", ".join(blockers) if blockers else "реквізити та форму вручну")])
    out["markdown_worksheet"] = "\n".join(lines)
    return out
