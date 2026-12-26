#!/usr/bin/python3
"""Opt-in, isolated ACP electronic-report upload client (stdlib only).
One fixed POST: unsigned reports, duplicate=error. Never signs or submits.
"""
import base64
import datetime as dt
import io
import json
import os
from pathlib import PurePosixPath
import re
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from zoneinfo import ZoneInfo

from bank_client import HOST, TOKEN_ENV as READ_TOKEN_ENV, make_opener

TOKEN_ENV = "PRIVAT24_REPORTS_TOKEN"
UPLOAD_URL = HOST + "/api/proxy/eo/documents/create-b64"
MAX_XML = 4_000_000
MAX_INPUT = 12_000_000
PERIOD_MONTHS = {2: 3, 3: 6, 4: 9, 5: 12}
FORMS = {"F0103309", "F0133109"}


def validate_document(filename, data, today=None):
    """Defense in depth, NOT XSD validation; caller revalidates against local XSD."""
    if not isinstance(filename, str) or not isinstance(data, bytes) or len(data) > MAX_XML:
        raise ValueError("Invalid report file.")
    m = re.fullmatch(r"[0-9]+(F0103309|F0133109)[0-9]+\.[Xx][Mm][Ll]", filename)
    if not m or not data or b"\x00" in data or re.search(br"<!\s*(?:DOCTYPE|ENTITY)\b", data, re.I):
        raise ValueError("Unsupported report file; only unsigned declaration XML.")
    root = ET.fromstring(data)
    if root.tag != "DECLAR" or len(root.findall("DECLARHEAD")) != 1 or len(root.findall("DECLARBODY")) != 1:
        raise ValueError("Invalid declaration structure.")
    if any(not isinstance(e.tag, str) or e.tag.startswith("{") or
           e.tag.upper() in {"SIGNATURE", "SIGNATUREVALUE", "SIGNEDINFO", "SIGNATURES"}
           for e in root.iter()):
        raise ValueError("Signed or foreign XML content is not supported.")
    head = root.find("DECLARHEAD")
    def val(key):
        fields = head.findall(key)
        if len(fields) != 1 or len(fields[0]) or not fields[0].text:
            raise ValueError("Missing or ambiguous report header.")
        return fields[0].text
    form = val("C_DOC") + f"{int(val('C_DOC_SUB')):03d}{int(val('C_DOC_VER')):02d}"
    tin = val("TIN")
    year, month, kind = int(val("PERIOD_YEAR")), int(val("PERIOD_MONTH")), int(val("PERIOD_TYPE"))
    if (form != m.group(1) or form not in FORMS or year != 2026 or
            PERIOD_MONTHS.get(kind) != month or int(val("C_DOC_STAN")) != 1 or
            int(val("C_DOC_TYPE")) != 0 or not re.fullmatch(r"[0-9]{10}", tin)):
        raise ValueError("Unsupported form, period, declaration type or taxpayer.")
    following_month = dt.date(year + (month == 12), month % 12 + 1, 1)
    if (today or dt.datetime.now(ZoneInfo("Europe/Kyiv")).date()) < following_month:
        raise ValueError("The reporting period has not closed.")
    if form == "F0133109" and kind != 5:
        raise ValueError("Annual ESV appendix only.")
    return form, tin, (year, month, kind)


def request_fields(payload, today=None):
    if not isinstance(payload, dict) or set(payload) != {"documents"}:
        raise ValueError("Unexpected upload parameters.")
    docs = payload["documents"]
    if not isinstance(docs, dict) or not 1 <= len(docs) <= 2:
        raise ValueError("A declaration and optional appendix are required.")
    files, forms, identity, period = {}, {}, None, None
    for name, encoded in docs.items():
        if not isinstance(encoded, str) or len(encoded) > (MAX_XML + 2) // 3 * 4:
            raise ValueError("Invalid report encoding.")
        raw = base64.b64decode(encoded, validate=True)
        form, tin, dates = validate_document(name, raw, today)
        if form in forms or (identity is not None and (tin != identity or dates != period)):
            raise ValueError("Duplicate form or mismatched taxpayer/period.")
        forms[form] = name
        identity, period = tin, dates
        files[name] = raw
    if "F0103309" not in forms:
        raise ValueError("The main declaration is required.")
    name = forms["F0103309"]
    data = files[name]
    if len(files) > 1:
        stream = io.BytesIO()
        # Construct the archive ourselves: no paths, arbitrary attachments or ZIP input.
        with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_STORED) as z:
            for form in ("F0103309", "F0133109"):
                z.writestr(forms[form], files[forms[form]])
        data = stream.getvalue()
        name = PurePosixPath(name).with_suffix(".zip").name
    return {"uploadedFileB64": base64.b64encode(data).decode("ascii"),
            "uploadedFileName": name, "okpo": identity, "duplicate": "error"}, len(files)


def fetch(payload, token, opener=None, today=None):
    if not token or not token.isascii() or any(not 33 <= ord(c) <= 126 for c in token):
        raise ValueError("Missing or invalid isolated report token.")
    fields, count = request_fields(payload, today)
    req = urllib.request.Request(UPLOAD_URL, method="POST",
        data=urllib.parse.urlencode(fields).encode("ascii"),
        headers={"User-Agent": "Privat24ReportUpload/0.5",
                 "Content-Type": "application/x-www-form-urlencoded",
                 "Accept": "application/json", "token": token})
    try:
        with (opener or make_opener()).open(req, timeout=30) as response:
            if response.geturl() != UPLOAD_URL:
                raise ValueError()
            raw = response.read(65537)
            if len(raw) > 65536:
                raise ValueError()
        # Return a fixed summary, never bank error text, IDs or response bodies.
        body = json.loads(raw)
        if (not isinstance(body, dict) or body.get("result") != "success"
                or not isinstance(body.get("documents"), list) or len(body["documents"]) != count
                or not all(isinstance(d, dict) and d.get("result") == "success" for d in body["documents"])):
            raise ValueError()
        return {"bank_upload_acknowledged": True, "document_count": count,
                "sign_or_send_requested": False, "verify_bank_status_manually": True}
    except Exception:
        # A timeout or malformed/partial response may follow a successful write.
        raise RuntimeError("Upload result not confirmed. Check the bank manually before any further action.") from None


def main():
    token = os.environ.pop(TOKEN_ENV, "")
    if READ_TOKEN_ENV in os.environ:
        print('{"ok":false,"error":"Unexpected read-only token in report process."}')
        return
    try:
        raw = sys.stdin.read(MAX_INPUT + 1)
        if len(raw) > MAX_INPUT:
            raise ValueError()
        data = fetch(json.loads(raw), token)
        print(json.dumps({"ok": True, "data": data}))
    except Exception:
        print('{"ok":false,"error":"Upload rejected or outcome unconfirmed; verify in Privat24. Never retry automatically."}')


if __name__ == "__main__":
    main()
