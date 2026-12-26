"""Private local drafts and template-based, offline XSD-checked XML export.

No network, bank credentials, signatures, or submission. Official schemas and
user-reviewed XML templates/mappings must be installed locally by the owner.
"""
import json
import os
import re
import stat
import uuid
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

from lxml import etree

import declaration_engine as declaration

MAX_FILE = 4_000_000
ID = re.compile(r"[0-9a-f]{32}")
NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
TAG = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
AMOUNT = re.compile(r"(?:0|[1-9][0-9]{0,14})\.[0-9]{2}")
XSI_NIL = "{http://www.w3.org/2001/XMLSchema-instance}nil"
PERIOD_CODES = {"2026-03-31": ("3", "2"), "2026-06-30": ("6", "3"),
                "2026-09-30": ("9", "4"), "2026-12-31": ("12", "5")}


def private_dir(path, *, create=True):
    if create:
        path.mkdir(mode=0o700, parents=False, exist_ok=True)
    st = path.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise ValueError("Local draft folder must be owned by you, mode 0700, not a symlink.")
    return path


def read_file(path):
    if path.is_symlink():
        raise ValueError("Symlink inputs are not allowed.")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise ValueError("Expected a regular local file.")
        data = f.read(MAX_FILE + 1)
    if len(data) > MAX_FILE:
        raise ValueError("Local input is too large.")
    return data


def write_file(path, data):
    if len(data) > MAX_FILE:
        raise ValueError("Local output is too large.")
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
        f.write(data)


def json_bytes(data):
    return json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")


def json_read(path):
    return json.loads(read_file(path))


def parse_xml(data, *, resolver=None):
    parser = etree.XMLParser(resolve_entities=False, load_dtd=False, no_network=True,
                             huge_tree=False, recover=False)
    if resolver is not None:
        parser.resolvers.add(resolver)
    try:
        root = etree.fromstring(data, parser=parser)
        if root.getroottree().docinfo.doctype:
            raise ValueError("DTD is prohibited.")
        return root
    except etree.XMLSyntaxError:
        raise ValueError("Invalid XML syntax.") from None


class LocalSchemaResolver(etree.Resolver):
    def __init__(self, folder):
        self.folder = folder

    def resolve(self, url, public_id, context):
        # No HTTP, file URLs, traversal, or arbitrary file reads; includes are
        # limited to simple XSD filenames alongside the reviewed root schema.
        if not re.fullmatch(r"[A-Za-z0-9_-]+\.xsd", url, re.IGNORECASE):
            raise ValueError("Only adjacent local XSD includes are allowed.")
        return self.resolve_string(read_file(self.folder / url), context)


def load_schema(folder, form):
    resolver = LocalSchemaResolver(folder)
    root = parse_xml(read_file(folder / (form + ".xsd")), resolver=resolver)
    try:
        return etree.XMLSchema(root)
    except (etree.XMLSchemaParseError, etree.XMLSyntaxError):
        raise ValueError("XSD cannot be compiled; install the official local dependencies.") from None


def validate_xml(root, folder, form):
    if not load_schema(folder, form).validate(root):
        # Avoid exposing taxpayer identifiers or amounts from validator errors.
        raise ValueError("XML failed local XSD validation for " + form + ".")


def worksheet_values(worksheet, *, export=False):
    if not isinstance(worksheet, dict) or worksheet.get("form") != declaration.FORM or worksheet.get("year") != 2026:
        raise ValueError("Expected a 2026 F0103309 worksheet from prepare_fop_declaration_2026.")
    end = worksheet.get("period_end")
    if end not in PERIOD_CODES or worksheet.get("not_submittable") is not True:
        raise ValueError("Invalid worksheet period or safety flag.")
    if worksheet.get("status") not in {"worksheet_ready_for_manual_review", "INCOMPLETE_PREVIEW_DO_NOT_FILE"}:
        raise ValueError("Invalid worksheet status.")
    if not isinstance(worksheet.get("blockers"), list):
        raise ValueError("Worksheet blockers are required.")
    rows = worksheet.get("rows")
    if not isinstance(rows, dict) or set(rows) != set(declaration.ROWS):
        raise ValueError("Worksheet row set does not match F0103309.")
    values = {}
    for key in declaration.ROWS:
        row = rows[key]
        val = row.get("uah") if isinstance(row, dict) else False
        if val is not None and (not isinstance(val, str) or not AMOUNT.fullmatch(val)):
            raise ValueError("Invalid worksheet money format.")
        if export and val is None and key != "21":
            raise ValueError("Incomplete worksheet row.")
        values["row." + key] = val
    annex = worksheet.get("appendix_1")
    if not isinstance(annex, dict) or annex.get("form") != declaration.APPENDIX:
        raise ValueError("Invalid ESV appendix.")
    if export:
        if (worksheet["status"] != "worksheet_ready_for_manual_review" or worksheet["blockers"]
                or worksheet.get("pending_review") or worksheet.get("data_through") != end
                or worksheet.get("bank_final_statement", "") < end
                or declaration.local_day().isoformat() <= end
                or worksheet.get("type") != "01 Звітна"):
            raise ValueError("Export blocked: use a complete, closed-period, reviewed worksheet.")
        v = {k: Decimal(values["row." + k]) for k in declaration.ROWS if k != "21"}
        rounded = lambda x: x.quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
        if not (v["06"] == v["08"] and v["11"] == v["12"] == rounded(v["06"] * Decimal(".05"))
                and v["14"] == v["14.1"] == v["12"] - v["13"]
                and v["23"] == rounded(v["06"] * Decimal(".01")) and v["25"] == v["23"] - v["24"]):
            raise ValueError("Worksheet arithmetic does not reconcile.")
        if annex.get("required") not in (True, False) or (end != "2026-12-31" and annex["required"]):
            raise ValueError("Unresolved or incompatible ESV appendix.")
    result = {declaration.FORM: values}
    if annex.get("required") is True:
        if export and (not isinstance(annex.get("rows"), list) or
                       [r.get("month") for r in annex["rows"]] != [f"2026-{m:02d}" for m in range(1, 13)]):
            raise ValueError("Expected all twelve ESV months.")
        av = {}
        total = Decimal(0)
        for r in annex.get("rows", []):
            for col, field in (("base", "column_2_base_uah"), ("rate", "column_3_rate_percent"),
                               ("esv", "column_4_esv_uah")):
                val = r.get(field)
                if val is not None and (not isinstance(val, str) or
                    not (val == "22" if col == "rate" else AMOUNT.fullmatch(val))):
                    raise ValueError("Invalid ESV value.")
                av[f"month.{r['month']}.{col}"] = val
            if export:
                triplet = tuple(av[f"month.{r['month']}.{col}"] for col in ("base", "rate", "esv"))
                expected = {"self_due_minimum": ("8647.00", "22", "1902.34"),
                            "outside_registration_period": (None, None, None),
                            "employer_paid_minimum": ("0.00", None, "0.00"),
                            "other_exemption_confirmed": ("0.00", None, "0.00")}.get(r.get("status"))
                if triplet != expected:
                    raise ValueError("Unresolved or inconsistent ESV month.")
                total += Decimal(triplet[2] or "0")
        av["total"] = annex.get("total_uah")
        if export and (av["total"] != f"{total:.2f}" or values["row.21"] != av["total"]):
            raise ValueError("ESV total does not reconcile.")
        result[declaration.APPENDIX] = av
    elif export and values["row.21"] is not None:
        raise ValueError("Unexpected ESV total without appendix.")
    return result


def check_header(root, form, end):
    if root.tag != "DECLAR" or len(root.findall("DECLARHEAD")) != 1 or len(root.findall("DECLARBODY")) != 1:
        raise ValueError("Expected an official DECLAR template.")
    head = root.find("DECLARHEAD")
    fields = ("C_DOC", "C_DOC_SUB", "C_DOC_VER", "PERIOD_MONTH", "PERIOD_TYPE", "PERIOD_YEAR",
              "C_DOC_STAN", "C_DOC_TYPE", "TIN")
    vals = {k: head.findtext(k, "") for k in fields}
    try:
        code = vals["C_DOC"] + f"{int(vals['C_DOC_SUB']):03d}{int(vals['C_DOC_VER']):02d}"
        month, kind = PERIOD_CODES[end]
        if (code != form or int(vals["PERIOD_MONTH"]) != int(month) or
                int(vals["PERIOD_TYPE"]) != int(kind) or vals["PERIOD_YEAR"] != "2026"
                or int(vals["C_DOC_STAN"]) != 1 or int(vals["C_DOC_TYPE"]) != 0
                or not re.fullmatch(r"[0-9]{10}", vals["TIN"])):
            raise ValueError()
    except (ValueError, TypeError):
        raise ValueError("Template form, taxpayer, period or original return header mismatch.") from None
    return vals["TIN"]


def populate(root, values, mapping):
    if not isinstance(mapping, dict) or set(mapping) != {k for k, v in values.items() if v is not None}:
        raise ValueError("Map every non-null calculated field exactly once; omit null fields.")
    seen = set()
    body = root.find("DECLARBODY")
    for key, spec in mapping.items():
        if not isinstance(spec, dict) or set(spec) - {"tag", "rownum"}:
            raise ValueError("Invalid field mapping.")
        tag, rownum = spec.get("tag"), spec.get("rownum")
        if not isinstance(tag, str) or not TAG.fullmatch(tag) or (rownum is not None and
                (not isinstance(rownum, str) or not re.fullmatch(r"[1-9][0-9]{0,3}", rownum))):
            raise ValueError("Invalid field selector.")
        targets = [e for e in body.findall(tag) if e.get("ROWNUM") == rownum]
        if len(targets) != 1 or len(targets[0]) or (tag, rownum) in seen:
            raise ValueError("Field mapping must select a unique existing leaf element.")
        seen.add((tag, rownum))
        target = targets[0]
        target.attrib.pop(XSI_NIL, None)
        target.text = values[key]


class DraftStore:
    def __init__(self, root):
        self.root = Path(root)

    def _item(self, item_id):
        if not isinstance(item_id, str) or not ID.fullmatch(item_id):
            raise ValueError("Invalid local draft ID.")
        private_dir(self.root, create=False)
        return private_dir(self.root / item_id, create=False)

    def _new(self):
        private_dir(self.root)
        item_id = uuid.uuid4().hex
        path = self.root / item_id
        path.mkdir(mode=0o700)
        return item_id, path

    def save(self, worksheet):
        worksheet_values(worksheet)
        payload = json_bytes(worksheet)
        if len(payload) > MAX_FILE:
            raise ValueError("Worksheet is too large.")
        item_id, folder = self._new()
        write_file(folder / "worksheet.json", payload)
        return {"draft_id": item_id, "path": str(folder / "worksheet.json"),
                "status": worksheet["status"], "not_submittable": True}

    def _templates(self, template_set):
        if not isinstance(template_set, str) or not NAME.fullmatch(template_set):
            raise ValueError("Invalid template set name.")
        private_dir(self.root, create=False)
        return private_dir(private_dir(self.root / "templates", create=False) / template_set, create=False)

    def export(self, draft_id, template_set):
        worksheet = json_read(self._item(draft_id) / "worksheet.json")
        values = worksheet_values(worksheet, export=True)
        folder = self._templates(template_set)
        manifest = json_read(folder / "manifest.json")
        if not isinstance(manifest, dict) or set(manifest) != set(values):
            raise ValueError("Template manifest must identify exactly the required forms.")
        outputs = {}
        taxpayer = None
        for form, fields in values.items():
            spec = manifest[form]
            if not isinstance(spec, dict) or set(spec) != {"filename", "fields"}:
                raise ValueError("Invalid template manifest entry.")
            name = spec["filename"]
            if not isinstance(name, str) or not re.fullmatch(r"[0-9]+" + form + r"[0-9]+\.[Xx][Mm][Ll]", name):
                raise ValueError("Preserve the official XML template filename.")
            root = parse_xml(read_file(folder / name))
            tin = check_header(root, form, worksheet["period_end"])
            if taxpayer is not None and tin != taxpayer:
                raise ValueError("Main form and appendix taxpayer mismatch.")
            taxpayer = tin
            populate(root, fields, spec["fields"])
            validate_xml(root, folder, form)
            outputs[name] = etree.tostring(root, encoding="windows-1251", xml_declaration=True)
        bundle_id, dest = self._new()
        for name, data in outputs.items():
            write_file(dest / name, data)
        write_file(dest / "bundle.json", json_bytes({"draft_id": draft_id, "template_set": template_set,
                                                     "files": list(outputs)}))
        return {"bundle_id": bundle_id, "path": str(dest), "file_count": len(outputs),
                "xsd_valid": True, "manual_review_required": True, "submitted": False}

    def validated_documents(self, bundle_id):
        """Recheck and return the exact validated bytes (never expose via MCP).
        Upload code must consume these bytes, not reread XML after validation.
        """
        folder = self._item(bundle_id)
        manifest = json_read(folder / "bundle.json")
        draft = json_read(self._item(manifest["draft_id"]) / "worksheet.json")
        values = worksheet_values(draft, export=True)
        templates = self._templates(manifest["template_set"])
        spec = json_read(templates / "manifest.json")
        if set(spec) != set(values) or len(manifest["files"]) != len(values):
            raise ValueError("Bundle does not match the required forms.")
        documents = {}
        taxpayer = None
        for form, fields in values.items():
            name = spec[form]["filename"]
            if not isinstance(name, str) or not re.fullmatch(r"[0-9]+" + form + r"[0-9]+\.[Xx][Mm][Ll]", name) or name not in manifest["files"]:
                raise ValueError("Invalid bundle filename.")
            raw = read_file(folder / name)
            root = parse_xml(raw)
            tin = check_header(root, form, draft["period_end"])
            if taxpayer is not None and tin != taxpayer:
                raise ValueError("Main form and appendix taxpayer mismatch.")
            taxpayer = tin
            # Rebuild expected document; any modification to fields/header/links
            # requires a new export and review, even if still XSD-valid.
            expected = parse_xml(read_file(templates / name))
            populate(expected, fields, spec[form]["fields"])
            if etree.tostring(root, method="c14n") != etree.tostring(expected, method="c14n"):
                raise ValueError("Bundle differs from the reviewed template and worksheet.")
            validate_xml(root, templates, form)
            documents[name] = raw
        return documents

    def validate(self, bundle_id):
        self.validated_documents(bundle_id)
        return {"xsd_valid": True, "matches_worksheet_and_template": True,
                "manual_review_required": True, "submitted": False}
